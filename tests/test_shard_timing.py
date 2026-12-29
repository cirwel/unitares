"""The scheduling data is advisory and contains only file-level timings."""

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import yaml

from scripts.ci.shard_timing import Timings


ROOT = Path(__file__).resolve().parents[1]


def test_plugin_handles_both_test_roots_and_does_not_publish_test_ids(tmp_path):
    for directory in ("tests", "agents"):
        (tmp_path / directory).mkdir()
        (tmp_path / directory / f"test_{directory}.py").write_text(
            'import pytest\n@pytest.mark.parametrize("value", ["private-parameter"])\n'
            'def test_public(value): print("captured output")\n'
        )
    path = tmp_path / "durations.json"
    subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "scripts.ci.shard_timing",
         "--shard-timings", str(path), "tests", "agents", "-q"],
        cwd=tmp_path, check=True, capture_output=True,
        env={**os.environ, "PYTHONPATH": str(ROOT), "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
             "PYTEST_ADDOPTS": ""},
    )
    data = json.loads(path.read_text())
    assert set(data) == {"seconds", "python", "session_seconds"}
    assert data["python"] == f"{sys.version_info.major}.{sys.version_info.minor}"
    assert data["session_seconds"] > 0
    assert set(data["seconds"]) == {"tests/test_tests.py", "agents/test_agents.py"}
    assert all(duration > 0 for duration in data["seconds"].values())


def test_counts_all_phases_and_omits_failed_sessions(tmp_path, capsys):
    path = tmp_path / "times.json"
    timings = Timings(path)
    for name, value in [("one", 1), ("one", 3), ("one", 2), ("skipped", 4)]:
        timings.pytest_runtest_logreport(
            SimpleNamespace(nodeid=f"tests/test_a.py::{name}", duration=value)
        )
    timings.pytest_sessionfinish(None, 1)
    assert not path.exists()
    timings.pytest_sessionfinish(None, 0)
    assert json.loads(path.read_text())["seconds"] == {"tests/test_a.py": 10}
    Timings(tmp_path).pytest_sessionfinish(None, 0)
    assert "Could not save" in capsys.readouterr().err


def test_timing_artifacts_are_separate_from_the_required_coverage_inputs():
    workflow = yaml.safe_load((ROOT / ".github/workflows/tests.yml").read_text())
    steps = workflow["jobs"]["test_shard"]["steps"]
    run = next(s["run"] for s in steps if 'pytest "${targets[@]}"' in s.get("run", ""))
    assert '-p scripts.ci.shard_timing --shard-timings="$RUNNER_TEMP/shard-timing.json"' in run
    upload = next(s for s in steps if s["name"] == "Upload file timings")
    assert upload.get("if") is None
    assert upload["continue-on-error"] is True
    assert upload["with"]["name"] == "timings-${{ matrix.python-version }}-${{ matrix.shard }}"
    assert upload["with"]["path"] == "${{ runner.temp }}/shard-timing.json"
