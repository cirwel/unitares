"""Unit and subprocess tests for scripts/ci/run_shard_parallel.py."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from scripts.ci import run_shard_parallel as runner


ROOT = Path(__file__).resolve().parents[1]


def test_expand_targets_handles_files_dirs_empty_dirs_and_rejects_errors(tmp_path: Path):
    (tmp_path / "tests" / "nested").mkdir(parents=True)
    (tmp_path / "tests" / "fixtures").mkdir(parents=True)
    (tmp_path / "tests" / "__pycache__").mkdir(parents=True)
    (tmp_path / "agents" / "sdk").mkdir(parents=True)

    (tmp_path / "tests" / "test_alpha.py").write_text("def test_a(): pass\n")
    (tmp_path / "tests" / "smoke_test.py").write_text("def test_s(): pass\n")
    (tmp_path / "tests" / "helper.py").write_text("X = 1\n")
    (tmp_path / "tests" / "nested" / "test_beta.py").write_text("def test_b(): pass\n")
    (tmp_path / "tests" / "__pycache__" / "test_cached.py").write_text("def test_c(): pass\n")
    (tmp_path / "agents" / "sdk" / "sdk_test.py").write_text("def test_sdk(): pass\n")

    expanded = runner.expand_targets(
        ["tests/test_alpha.py", "tests/smoke_test.py", "tests/nested", "tests/fixtures", "agents"],
        cwd=tmp_path,
    )
    assert expanded == [
        "tests/test_alpha.py",
        "tests/smoke_test.py",
        "tests/nested/test_beta.py",
        "agents/sdk/sdk_test.py",
    ]

    with pytest.raises(ValueError, match="does not exist"):
        runner.expand_targets(["tests/missing.py"], cwd=tmp_path)

    with pytest.raises(ValueError, match="duplicate"):
        runner.expand_targets(["tests/test_alpha.py", "tests/test_alpha.py"], cwd=tmp_path)

    with pytest.raises(ValueError, match="duplicate"):
        runner.expand_targets(["tests/nested/test_beta.py", "tests/nested"], cwd=tmp_path)

    with pytest.raises(ValueError, match="no test files"):
        runner.expand_targets(["tests/fixtures"], cwd=tmp_path)


def test_resolve_worker_count_bounds_and_validation():
    assert runner.resolve_worker_count("auto", 4, 100, cpu_count=8) == 4
    assert runner.resolve_worker_count("auto", 4, 100, cpu_count=2) == 2
    assert runner.resolve_worker_count("auto", 4, 2, cpu_count=8) == 2
    assert runner.resolve_worker_count("3", 4, 10) == 3
    assert runner.resolve_worker_count("3", 4, 1) == 1

    with pytest.raises(ValueError):
        runner.resolve_worker_count("0", 4, 10)
    with pytest.raises(ValueError):
        runner.resolve_worker_count("bogus", 4, 10)
    with pytest.raises(ValueError):
        runner.resolve_worker_count("auto", 0, 10)


def test_partition_files_is_complete_disjoint_and_balances_heavy_files():
    files = [
        "tests/test_heavy.py",
        "tests/test_med_a.py",
        "tests/test_med_b.py",
        "tests/test_small_1.py",
        "tests/test_small_2.py",
        "tests/test_small_3.py",
    ]
    weights = {
        "tests/test_heavy.py": 100.0,
        "tests/test_med_a.py": 45.0,
        "tests/test_med_b.py": 45.0,
    }
    buckets = runner.partition_files(files, workers=2, weights=weights)
    assert len(buckets) == 2
    flattened = [f for b in buckets for f in b]
    assert sorted(flattened) == sorted(files)
    # Heavy file should sit opposite the two medium files.
    heavy_bucket = next(b for b in buckets if "tests/test_heavy.py" in b)
    other_bucket = next(b for b in buckets if "tests/test_heavy.py" not in b)
    assert "tests/test_med_a.py" in other_bucket
    assert "tests/test_med_b.py" in other_bucket
    assert len(heavy_bucket) <= len(other_bucket) + 1


def _run_cli(cwd: Path, args: list[str], extra_env: dict[str, str] | None = None):
    env = {
        **os.environ,
        "PYTHONPATH": str(ROOT),
        "PYTEST_ADDOPTS": "",
    }
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "ci" / "run_shard_parallel.py"), *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize("workers", ["1", "2"])
def test_parallel_runner_combines_coverage_and_timings_and_isolates_sentinel(
    tmp_path: Path, workers: str
):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text("")
    (tmp_path / "pkg" / "mod.py").write_text(
        "def add(a, b):\n    return a + b\n\ndef mul(a, b):\n    return a * b\n"
    )
    sentinel_log = tmp_path / "observed_sentinels.txt"
    parent_sentinel = str(tmp_path / "parent-sentinel.log")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_one.py").write_text(
        "import os\nfrom pathlib import Path\nfrom pkg.mod import add\n"
        "def test_add():\n"
        "    assert add(1, 2) == 3\n"
        "    sent = os.environ.get('SENTINEL_LOG_FILE', '')\n"
        "    assert sent.endswith('.log')\n"
        f"    with open({str(sentinel_log)!r}, 'a', encoding='utf-8') as fh:\n"
        "        fh.write(sent + '\\n')\n"
        "    state_root = os.environ.get('UNITARES_TEST_AGENT_STATE_ROOT', '')\n"
        "    assert state_root and Path(state_root).is_dir()\n"
        "    (Path(state_root) / 'marker_one').write_text(state_root)\n"
    )
    (tmp_path / "tests" / "test_two.py").write_text(
        "import os\nfrom pathlib import Path\nfrom pkg.mod import mul\n"
        "def test_mul():\n"
        "    assert mul(2, 3) == 6\n"
        "    sent = os.environ.get('SENTINEL_LOG_FILE', '')\n"
        "    assert sent.endswith('.log')\n"
        f"    with open({str(sentinel_log)!r}, 'a', encoding='utf-8') as fh:\n"
        "        fh.write(sent + '\\n')\n"
        "    state_root = os.environ.get('UNITARES_TEST_AGENT_STATE_ROOT', '')\n"
        "    assert state_root and Path(state_root).is_dir()\n"
        "    (Path(state_root) / 'marker_two').write_text(state_root)\n"
    )

    cov_path = tmp_path / ".coverage.shard"
    timings_path = tmp_path / "shard-timing.json"
    proc = _run_cli(
        tmp_path,
        [
            "--workers",
            workers,
            "--shard-timings",
            str(timings_path),
            "--coverage-file",
            str(cov_path),
            "--targets",
            "tests",
            "--",
            "-q",
            "--cov=pkg",
            "--cov-report=",
        ],
        extra_env={
            "PYTHONPATH": f"{ROOT}{os.pathsep}{tmp_path}",
            "SENTINEL_LOG_FILE": parent_sentinel,
        },
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert cov_path.is_file()
    observed = [line.strip() for line in sentinel_log.read_text().splitlines() if line.strip()]
    assert len(observed) == 2
    assert all(p != parent_sentinel for p in observed)
    if workers == "2":
        assert len(set(observed)) == 2

    # Verify combined coverage covers both functions in pkg/mod.py (100%).
    rep = subprocess.run(
        [sys.executable, "-m", "coverage", "report", "--fail-under=100"],
        cwd=tmp_path,
        env={**os.environ, "COVERAGE_FILE": str(cov_path)},
        capture_output=True,
        text=True,
    )
    assert rep.returncode == 0, rep.stdout + rep.stderr

    # Verify merged shard-timing.json preserves exact shard_timing.py schema.
    timings = json.loads(timings_path.read_text(encoding="utf-8"))
    assert set(timings) == {"python", "session_seconds", "seconds"}
    assert timings["python"] == f"{sys.version_info.major}.{sys.version_info.minor}"
    assert timings["session_seconds"] > 0
    assert set(timings["seconds"]) == {"tests/test_one.py", "tests/test_two.py"}
    assert all(v > 0 for v in timings["seconds"].values())


def test_parallel_runner_propagates_failure_dumps_log_and_omits_timings(tmp_path: Path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_pass.py").write_text("def test_ok(): assert True\n")
    (tmp_path / "tests" / "test_fail.py").write_text(
        "def test_boom(): assert 1 == 2, 'expected_failure_marker'\n"
    )
    timings_path = tmp_path / "shard-timing.json"
    proc = _run_cli(
        tmp_path,
        [
            "--workers",
            "2",
            "--shard-timings",
            str(timings_path),
            "--targets",
            "tests",
            "--",
            "-q",
        ],
    )
    assert proc.returncode == 1
    assert "expected_failure_marker" in proc.stdout
    assert "FAILED" in proc.stdout
    assert not timings_path.exists()


def test_combine_coverage_fails_closed_when_worker_data_missing(tmp_path: Path):
    cov_a = tmp_path / ".coverage.w0"
    cov_b = tmp_path / ".coverage.w1"
    cov_a.write_bytes(b"placeholder")
    target = tmp_path / ".coverage.out"
    with pytest.raises(RuntimeError, match="missing worker coverage"):
        runner._combine_coverage([cov_a, cov_b], target, require_all=True, cwd=tmp_path)


def test_parallel_workers_receive_distinct_agent_state_roots(tmp_path: Path):
    roots_file = tmp_path / "roots.txt"
    (tmp_path / "tests").mkdir()
    for name in ("a", "b"):
        (tmp_path / "tests" / f"test_{name}.py").write_text(
            "import os\nfrom pathlib import Path\n"
            f"def test_{name}():\n"
            "    root = os.environ['UNITARES_TEST_AGENT_STATE_ROOT']\n"
            f"    with open({str(roots_file)!r}, 'a', encoding='utf-8') as fh:\n"
            "        fh.write(root + '\\n')\n"
        )
    proc = _run_cli(tmp_path, ["--workers", "2", "--targets", "tests", "--", "-q"])
    assert proc.returncode == 0, proc.stdout + proc.stderr
    roots = [line.strip() for line in roots_file.read_text().splitlines() if line.strip()]
    assert len(roots) == 2
    assert len(set(roots)) == 2


def test_conftest_isolates_agent_state_from_shared_repo_data():
    from src.agent_state import get_state_file
    from src.governance_monitor import UNITARESMonitor

    repo_agents_dir = (ROOT / "data" / "agents").resolve()
    state_file = get_state_file("test_isolation_check").resolve()
    assert not state_file.is_relative_to(repo_agents_dir)

    mon = UNITARESMonitor("test_isolation_monitor_check", load_state=False)
    mon.save_persisted_state()
    assert not (repo_agents_dir / "test_isolation_monitor_check_state.json").exists()
    assert (state_file.parent / "test_isolation_monitor_check_state.json").is_file()


def test_subprocess_agent_state_isolation_keeps_save_and_load_aligned(tmp_path: Path):
    """Both get_state_file and UNITARESMonitor.{load,save}_persisted_state
    must resolve to the same isolated directory in a fresh subprocess."""
    probe = (
        "import json, sys; from pathlib import Path; "
        "from tests.helpers.agent_state_isolation import install_agent_state_isolation; "
        "root = install_agent_state_isolation(Path(sys.argv[1])); "
        "from src.agent_monitor_state import get_state_file, save_monitor_state; "
        "from src.governance_monitor import UNITARESMonitor; "
        "aid = 'subproc_roundtrip_iso'; "
        "m = UNITARESMonitor(aid, load_state=False); "
        "m.process_update({'response_text': 'iso check', 'complexity': 0.3, 'confidence': 0.8}); "
        "save_monitor_state(aid, m); "
        "saved = get_state_file(aid); "
        "reloaded = UNITARESMonitor(aid, load_state=True); "
        "print(json.dumps({'saved': str(saved), 'exists': saved.is_file(), 'updates': reloaded.state.update_count}))"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe, str(tmp_path)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    expected = tmp_path / "data" / "agents" / "subproc_roundtrip_iso_state.json"
    assert Path(out["saved"]).resolve() == expected.resolve()
    assert out["exists"] is True
    assert out["updates"] == 1
    assert not (ROOT / "data" / "agents" / "subproc_roundtrip_iso_state.json").exists()


def test_agent_state_isolation_does_not_leak_temp_root_into_sys_path(tmp_path: Path):
    probe = (
        "import json, sys; from pathlib import Path; "
        "from tests.helpers.agent_state_isolation import install_agent_state_isolation; "
        "root = install_agent_state_isolation(Path(sys.argv[1])); "
        "from src.governance_monitor import UNITARESMonitor; "
        "m = UNITARESMonitor('syspath_leak_check', load_state=False); "
        "m.save_persisted_state(); "
        "m.load_persisted_state(); "
        "print(json.dumps({'leaked': str(root) in sys.path}))"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe, str(tmp_path)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out["leaked"] is False


def test_coverage_enabled_detects_pytest_addopts_pyproject_and_no_cov(tmp_path: Path):
    assert runner.coverage_enabled(["--cov=src"], env={}) is True
    assert runner.coverage_enabled(["-q"], env={"PYTEST_ADDOPTS": "--cov=src --cov-report="}) is True
    assert runner.coverage_enabled(["--no-cov"], env={"PYTEST_ADDOPTS": "--cov=src"}) is False
    assert runner.coverage_enabled(["-o", "addopts=--cov=src"], env={}) is True

    (tmp_path / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\naddopts = ["--cov=pkg"]\n', encoding="utf-8"
    )
    assert runner.coverage_enabled(["-q"], env={}, cwd=tmp_path) is True
    assert runner.coverage_enabled(["-o", "addopts="], env={}, cwd=tmp_path) is False
    assert runner.coverage_enabled(["--no-cov"], env={}, cwd=tmp_path) is False


def test_parallel_runner_isolates_coverage_when_enabled_via_pytest_addopts(tmp_path: Path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text("")
    (tmp_path / "pkg" / "mod.py").write_text("def a(): return 1\ndef b(): return 2\n")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_a.py").write_text("from pkg.mod import a\ndef test_a(): assert a() == 1\n")
    (tmp_path / "tests" / "test_b.py").write_text("from pkg.mod import b\ndef test_b(): assert b() == 2\n")
    cov_path = tmp_path / ".coverage.addopts"
    proc = _run_cli(
        tmp_path,
        ["--workers", "2", "--coverage-file", str(cov_path), "--targets", "tests", "--", "-q"],
        extra_env={
            "PYTHONPATH": f"{ROOT}{os.pathsep}{tmp_path}",
            "PYTEST_ADDOPTS": "--cov=pkg --cov-report=",
        },
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert cov_path.is_file()
    rep = subprocess.run(
        [sys.executable, "-m", "coverage", "report", "--fail-under=100"],
        cwd=tmp_path,
        env={**os.environ, "COVERAGE_FILE": str(cov_path)},
        capture_output=True,
        text=True,
    )
    assert rep.returncode == 0, rep.stdout + rep.stderr


def test_stale_timings_unlinked_on_missing_worker_file_or_failure(tmp_path: Path):
    stale = tmp_path / "shard-timing.json"
    stale.write_text('{"stale": true}\n', encoding="utf-8")
    runner._merge_timings([tmp_path / "missing.json"], stale, 1.0)
    assert not stale.exists()

    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_fail.py").write_text("def test_fail(): assert False\n")
    stale.write_text('{"stale": true}\n', encoding="utf-8")
    proc = _run_cli(
        tmp_path,
        ["--workers", "1", "--shard-timings", str(stale), "--targets", "tests", "--", "-q"],
    )
    assert proc.returncode == 1
    assert not stale.exists()


def test_sigterm_escalates_to_sigkill_and_does_not_hang(tmp_path: Path):
    ready_file = tmp_path / "worker_ready"
    child_pid_file = tmp_path / "child.pid"
    stale_timings = tmp_path / "shard-timing.json"
    stale_timings.write_text('{"stale": true}\n', encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_stubborn.py").write_text(
        "import signal, subprocess, sys, time\nfrom pathlib import Path\n"
        "def test_ignore_sigterm():\n"
        "    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "    child = subprocess.Popen([sys.executable, '-c', 'import signal, time; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)'])\n"
        f"    Path({str(child_pid_file)!r}).write_text(str(child.pid))\n"
        f"    Path({str(ready_file)!r}).write_text('ready')\n"
        "    time.sleep(30)\n"
    )
    wrapper = (
        "import sys; from pathlib import Path; "
        "from scripts.ci import run_shard_parallel as r; "
        "r.INTERRUPT_GRACE_SECONDS = 0.3; "
        "sys.exit(r.run_parallel(['tests'], ['-q'], workers='1', "
        "shard_timings=Path(sys.argv[1]), cwd=Path(sys.argv[2])))"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", wrapper, str(stale_timings), str(tmp_path)],
        cwd=ROOT,
        env={**os.environ, "PYTHONPATH": str(ROOT), "PYTEST_ADDOPTS": ""},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    child_pid: int | None = None
    try:
        deadline = time.monotonic() + 10.0
        while not ready_file.exists() and proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        assert ready_file.exists(), "worker did not start"
        child_pid = int(child_pid_file.read_text().strip())
        t0 = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        rc = proc.wait(timeout=8.0)
        elapsed = time.monotonic() - t0
        assert rc == 130
        assert elapsed < 5.0
        assert not stale_timings.exists()
        # Descendant spawned inside the worker's process group must also be gone.
        reap_deadline = time.monotonic() + 2.0
        while True:
            try:
                os.kill(child_pid, 0)
            except ProcessLookupError:
                break
            if time.monotonic() >= reap_deadline:
                pytest.fail(f"worker descendant pid {child_pid} survived cancellation")
            time.sleep(0.025)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        if child_pid is not None:
            try:
                os.kill(child_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


def test_startup_interrupt_stops_remaining_buckets_from_spawning(tmp_path: Path, monkeypatch):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_a.py").write_text("def test_a(): pass\n")
    (tmp_path / "tests" / "test_b.py").write_text("def test_b(): pass\n")

    spawned = 0
    real_popen = runner.subprocess.Popen

    def interrupting_popen(*args, **kwargs):
        nonlocal spawned
        spawned += 1
        proc = real_popen(*args, **kwargs)
        if spawned == 1:
            os.kill(os.getpid(), signal.SIGTERM)
        return proc

    monkeypatch.setattr(runner.subprocess, "Popen", interrupting_popen)
    monkeypatch.setattr(runner, "INTERRUPT_GRACE_SECONDS", 0.3)
    rc = runner.run_parallel(["tests"], ["-q"], workers="2", cwd=tmp_path)
    assert rc == 130
    assert spawned == 1



