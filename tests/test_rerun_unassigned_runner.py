"""The rerun helper retries a missing runner and nothing else.

Response shapes come from run 50949805407 (2026-12-22), whose macOS job was
never given a runner.
"""

import importlib.util
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
NOT_ACQUIRED = "The job was not acquired by Runner of type hosted even after multiple attempts"

spec = importlib.util.spec_from_file_location(
    "rerun_unassigned_runner", ROOT / "scripts/ci/rerun_unassigned_runner.py"
)
rerun = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rerun)


def job(name, conclusion="success", runner_id=7, steps=({"name": "x"},), id=1):
    # The check-run id differs from the job id here on purpose.
    return {"id": id, "name": name, "conclusion": conclusion,
            "check_run_url": f"https://api.github.com/repos/o/r/check-runs/{id + 900}",
            "runner_id": runner_id, "steps": list(steps)}


class GitHub:
    def __init__(self):
        self.run = {"id": 50, "status": "completed", "conclusion": "failure", "run_attempt": 1,
                    "head_branch": "claude/a b", "event": "push", "workflow_id": 9}
        self.mac = job("macos platform tests", "cancelled", 0, (), id=2)
        self.jobs = [job("smoke"), self.mac, job("test (3.12)", "failure", id=3)]
        self.total = None
        self.notes = [{"message": NOT_ACQUIRED}]
        self.newest = 50
        self.posts = []

    def get(self, _api, path):
        if path.endswith("/annotations"):
            assert path == "https://api.github.com/repos/o/r/check-runs/902/annotations"
            return self.notes
        if "/jobs?" in path:
            return {"total_count": self.total or len(self.jobs), "jobs": self.jobs}
        if "/workflows/9/runs?" in path:
            assert "branch=claude%2Fa+b" in path and "event=push" in path
            return {"workflow_runs": [{"id": self.newest}]}
        assert path == "repos/o/r/actions/runs/50"
        return self.run

    def post(self, *args):
        self.posts.append(args)
        return ""


@pytest.fixture
def github(monkeypatch):
    fake = GitHub()
    monkeypatch.setattr(rerun, "gh_json", fake.get)
    monkeypatch.setattr(rerun, "gh", fake.post)
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("RUN_ID", "50")
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    return fake


def test_reruns_when_the_only_problem_is_a_missing_runner(github, capsys):
    assert rerun.main() == 0
    assert github.posts == [
        ("api", "--method", "POST", "repos/o/r/actions/runs/50/rerun-failed-jobs")
    ]
    assert "macos platform tests" in capsys.readouterr().out


@pytest.mark.parametrize("change", [
    lambda g: g.jobs.append(job("test shard (3.15, tests-e-k)", "failure")),
    lambda g: g.mac.update(conclusion="failure", runner_id=7, steps=[{"name": "pytest"}]),
    lambda g: g.mac.update(runner_id=7),
    lambda g: g.mac.update(steps=[{"name": "Checkout code"}]),
    lambda g: g.notes.clear(),
    lambda g: g.jobs.remove(g.mac),
    lambda g: (g.mac.update(name="dashboard"), g.jobs.append(job(rerun.MACOS_JOB))),
    lambda g: g.run.update(event="merge_group"),
    lambda g: g.run.update(run_attempt=rerun.MAX_ATTEMPTS),
    lambda g: g.run.update(status="in_progress", conclusion=None),
    lambda g: setattr(g, "newest", 51),
    lambda g: setattr(g, "total", 101),
], ids=["other-job-failed", "macos-tests-failed", "had-a-runner", "had-steps", "no-annotation",
        "aggregate-only", "other-job-unplaced", "merge-queue", "attempts-spent", "already-rerunning", "superseded", "partial-job-list"])
def test_leaves_every_other_run_alone(github, change):
    change(github)
    assert rerun.main() == 0
    assert github.posts == []


def test_api_failure_is_reported_not_silent(github, monkeypatch, capsys):
    def fail(*_args):
        raise subprocess.CalledProcessError(1, "gh")
    monkeypatch.setattr(rerun, "gh_json", fail)
    assert rerun.main() == 0
    assert "::warning::" in capsys.readouterr().out
    assert github.posts == []


def test_workflow_runs_trusted_code_and_names_match_tests_yml():
    text = (WORKFLOWS / "rerun-unassigned-runner.yml").read_text(encoding="utf-8")
    workflow = yaml.safe_load(text)
    tests = yaml.safe_load((WORKFLOWS / "tests.yml").read_text(encoding="utf-8"))
    assert workflow[True]["workflow_run"]["workflows"] == [tests["name"]]
    aggregate = tests["jobs"]["test"]
    assert aggregate["name"] == rerun.AGGREGATE_JOB
    assert tests["jobs"]["macos-platform"]["name"] == rerun.MACOS_JOB
    # A missing macOS job must stop the aggregate before it can fail on its own
    # checks (shard legs, coverage), or a rerun could hide that failure.
    names = [step["name"] for step in aggregate["steps"]]
    assert names[:4] == [
        "Require native bootstrap and recovery acceptance to pass",
        "Require every test shard to pass",
        "Require the macOS scope decision",
        "Require the macOS platform tests to pass",
    ]
    assert workflow["permissions"] == {"contents": "read"}
    steps = workflow["jobs"]["rerun"]["steps"]
    assert steps[0]["with"]["ref"] == "${{ github.event.repository.default_branch }}"
    assert "workflow_run.head" not in text
