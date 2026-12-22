#!/usr/bin/env python3
"""Rerun a failed Tests run whose only problem is a job that got no runner.

GitHub cancels a hosted-runner job it cannot place after about 15 minutes,
whatever the job's own timeout-minutes says. The required `test (3.12)` check
counts that cancellation as a failure, correctly: the macOS identity-proof
tests did not run. This script leaves that check strict and asks GitHub to run
the missing job again. It never reports a result of its own.

It reruns only when every one of these holds; anything else is left red:

- every job passed or was skipped, except the aggregate check and the
  unplaced job or jobs;
- each unplaced job was cancelled with no runner and no steps, and carries
  GitHub's "not acquired by Runner" annotation;
- the run is still the newest for its branch and event, because rerunning an
  older one would cancel the newer run through the concurrency group;
- fewer than MAX_ATTEMPTS attempts have been made.

GITHUB_TOKEN-only, no metered APIs (execution-cost policy).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parent))
from merge_loss_common import degraded, gh, gh_json, summary  # noqa: E402

GUARD = "rerun-unassigned-runner"
AGGREGATE_JOB = "test (3.12)"
UNASSIGNED_TEXT = "was not acquired by Runner"
MAX_ATTEMPTS = 3


def left_red(why: str) -> int:
    summary(f"**{GUARD}: not rerun.** {why}")
    return 0


def never_got_a_runner(repo: str, job: dict) -> bool:
    if job["conclusion"] != "cancelled" or job.get("runner_id") or job.get("steps"):
        return False
    notes = gh_json("api", f"repos/{repo}/check-runs/{job['id']}/annotations")
    return any(UNASSIGNED_TEXT in (note.get("message") or "") for note in notes)


def evaluate(repo: str, run_id: str) -> int:
    run = gh_json("api", f"repos/{repo}/actions/runs/{run_id}")
    if run["status"] != "completed" or run["conclusion"] != "failure":
        return left_red(f"Run {run_id} is {run['status']}/{run['conclusion']}, not a finished failure.")
    if run["run_attempt"] >= MAX_ATTEMPTS:
        return left_red(f"Run {run_id} already had {run['run_attempt']} attempts.")

    page = gh_json("api", f"repos/{repo}/actions/runs/{run_id}/jobs?filter=latest&per_page=100")
    jobs = page["jobs"]
    if len(jobs) != page["total_count"]:
        return degraded(GUARD, f"read {len(jobs)} of {page['total_count']} jobs")

    unplaced = []
    for job in jobs:
        if job["conclusion"] in ("success", "skipped") or job["name"] == AGGREGATE_JOB:
            continue
        if not never_got_a_runner(repo, job):
            return left_red(f"`{job['name']}` ended {job['conclusion']}, and not for want of a runner.")
        unplaced.append(job["name"])
    if not unplaced:
        return left_red("Every job got a runner.")

    query = urlencode({"branch": run["head_branch"], "event": run["event"], "per_page": 1})
    newest = gh_json("api", f"repos/{repo}/actions/workflows/{run['workflow_id']}/runs?{query}")
    if [item["id"] for item in newest["workflow_runs"]] != [run["id"]]:
        return left_red("A newer run exists for this branch.")

    gh("api", "--method", "POST", f"repos/{repo}/actions/runs/{run_id}/rerun-failed-jobs")
    summary(
        f"**{GUARD}: rerun requested** for run {run_id} after attempt {run['run_attempt']} "
        f"of at most {MAX_ATTEMPTS}. No runner was assigned to: {', '.join(unplaced)}."
    )
    return 0


def main() -> int:
    try:
        return evaluate(os.environ["GITHUB_REPOSITORY"], os.environ["RUN_ID"])
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, json.JSONDecodeError) as exc:
        return degraded(GUARD, f"GitHub API call failed ({type(exc).__name__})")


if __name__ == "__main__":
    raise SystemExit(main())
