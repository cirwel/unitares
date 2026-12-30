"""Unit and subprocess tests for scripts/ci/run_shard_parallel.py."""

from __future__ import annotations

import json
import os
import subprocess
import sys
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
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_one.py").write_text(
        "import os\nfrom pathlib import Path\nfrom pkg.mod import add\n"
        "def test_add():\n"
        "    assert add(1, 2) == 3\n"
        "    assert os.environ.get('SENTINEL_LOG_FILE', '').endswith('.log')\n"
        "    state_root = os.environ.get('UNITARES_TEST_AGENT_STATE_ROOT', '')\n"
        "    assert state_root and Path(state_root).is_dir()\n"
        "    (Path(state_root) / 'marker_one').write_text(state_root)\n"
    )
    (tmp_path / "tests" / "test_two.py").write_text(
        "import os\nfrom pathlib import Path\nfrom pkg.mod import mul\n"
        "def test_mul():\n"
        "    assert mul(2, 3) == 6\n"
        "    assert os.environ.get('SENTINEL_LOG_FILE', '').endswith('.log')\n"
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
        extra_env={"PYTHONPATH": f"{ROOT}{os.pathsep}{tmp_path}"},
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert cov_path.is_file()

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



