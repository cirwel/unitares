"""Exercise the actual CLI with separate producer and successor processes."""

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import pytest

from scripts.dev import test_handoff

pytestmark = pytest.mark.skipif(os.name != "posix", reason="requires POSIX file locks")


@pytest.fixture
def command(tmp_path):
    (tmp_path / "input").write_text("ok")
    (tmp_path / "check.py").write_text(
        "from pathlib import Path\n"
        "with open('calls', 'a') as f: f.write('x')\n"
        "print('private test output')\n"
        "raise SystemExit(0 if Path('input').read_text() == 'ok' else 7)\n"
    )
    return ["--id", "C1", "--file", "input", "--file", "check.py",
            "--", sys.executable, "-I", "check.py", "private argument"]


def invoke(root, mode, args):
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1]))
    return subprocess.run(
        [sys.executable, "-m", "scripts.dev.test_handoff", mode, *args],
        cwd=root, env=env, capture_output=True, text=True, timeout=30,
    )


def test_successor_checks_files_without_rerunning(tmp_path, command):
    assert invoke(tmp_path, "check", command).returncode == 2
    assert not (tmp_path / ".unitares").exists()
    run = invoke(tmp_path, "run", command)
    assert run.returncode == 0 and "private test output" in run.stdout
    path, = (tmp_path / ".unitares/test-results").glob("*.json")
    assert "private" not in path.read_text()
    assert not path.stat().st_mode & 0o077
    current = invoke(tmp_path, "check", command)
    assert current.returncode == 0 and json.loads(current.stdout)["status"] == "met"
    for args in (command + ["-q"], command):
        if args is command:
            (tmp_path / "input").write_text("changed")
        stale = invoke(tmp_path, "check", args)
        assert stale.returncode == 1 and json.loads(stale.stdout)["status"] == "stale"
    assert (tmp_path / "calls").read_text() == "x"
    assert invoke(tmp_path, "run", command).returncode == 7
    (tmp_path / "input").write_text("ok")
    failed = invoke(tmp_path, "check", command)
    assert failed.returncode == 1 and json.loads(failed.stdout)["status"] == "failing"
    assert invoke(tmp_path, "run", command).returncode == 0
    assert invoke(tmp_path, "check", command).returncode == 0


def test_interruption_invalidates_previous_pass(tmp_path, command, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert test_handoff.main(["run", *command]) == 0

    def interrupted(*args, **kwargs):
        assert invoke(tmp_path, "check", command).returncode == 2
        assert invoke(tmp_path, "run", command).returncode == 2
        raise KeyboardInterrupt

    monkeypatch.setattr(test_handoff.LocalTest, "run", interrupted)
    with pytest.raises(KeyboardInterrupt):
        test_handoff.main(["run", *command])
    assert invoke(tmp_path, "check", command).returncode == 2
    assert (tmp_path / "calls").read_text() == "x"


def test_unusable_record_is_never_a_pass(tmp_path, command, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert test_handoff.main(["run", *command]) == 0
    path, = (tmp_path / ".unitares/test-results").glob("*.json")
    item = json.loads(path.read_text())
    for data in ("{", "null", " " * 5000, json.dumps(dict(item, exit_code=False)),
                 json.dumps(dict(item, argv=["untrusted"]))):
        path.write_text(data)
        assert test_handoff.main(["check", *command]) == 2
    path.unlink()
    path.symlink_to(tmp_path / "input")
    assert test_handoff.main(["run", *command]) == 2
    assert (tmp_path / "input").read_text() == "ok"


def test_killed_process_group_leaves_result_incomplete(tmp_path, command):
    (tmp_path / "check.py").write_text(
        "from pathlib import Path\nimport time\n"
        "if Path('pause').exists():\n"
        "    Path('running').touch()\n"
        "    time.sleep(60)\n"
    )
    assert invoke(tmp_path, "run", command).returncode == 0
    (tmp_path / "pause").touch()
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1]))
    worker = subprocess.Popen(
        [sys.executable, "-m", "scripts.dev.test_handoff", "run", *command],
        cwd=tmp_path, env=env, start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 15
        while not (tmp_path / "running").exists():
            assert worker.poll() is None and time.monotonic() < deadline
            time.sleep(0.05)
    finally:
        if worker.poll() is None:
            os.killpg(worker.pid, signal.SIGKILL)
        worker.wait(timeout=10)
    check = invoke(tmp_path, "check", command)
    assert check.returncode == 2 and "incomplete" in check.stderr


def test_completion_profile_interoperates_with_explicit_results(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    profile = ["--profile", "completion"]
    explicit = ["--id", "completion"]
    files = ["scripts/eval/completion_check.py", "src/outcome_corroboration.py",
             "pyproject.toml", "tests/conftest.py", "tests/test_completion_check.py",
             "tests/completion_check/synthetic-task-v0.json"]
    for name in files:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("original")
        explicit.extend(["--file", name])
    argv = ("python3", "-m", "pytest", "tests/test_completion_check.py", "-q", "--no-cov")
    explicit.extend(["--", *argv])
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", run)
    for producer, successor in ((explicit, profile), (profile, explicit)):
        assert test_handoff.main(["run", *producer]) == 0
        assert test_handoff.main(["check", *successor]) == 0
    for name in files:
        path = tmp_path / name
        path.write_text("modified")
        assert test_handoff.main(["check", *profile]) == 1
        path.write_text("original")
    assert calls == [argv, argv]


@pytest.mark.parametrize("args", [
    ["--profile", "unknown"], ["--id", "completion"],
    ["--id", "other", "--", "true"], ["--id", "other", "--file", "input"],
    *[["--profile", "completion", *extra] for extra in (
        ["--file", "input"], ["--id", "other"], ["--"], ["--", "true"],
    )],
])
def test_invalid_selection_never_opens_receipt(tmp_path, monkeypatch, args):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as error:
        test_handoff.main(["run", *args])
    assert error.value.code == 2
    assert not (tmp_path / ".unitares").exists()
