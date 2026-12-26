#!/usr/bin/env python3
"""Rerun a failed Tests run whose only problem is a macOS job with no runner.

GitHub cancels a hosted-runner job it cannot place after about 15 minutes,
whatever the job's own timeout-minutes says. The required `test (3.12)` check
counts that cancellation as a failure, correctly: the macOS identity-proof
tests did not run. This script leaves that check strict and asks GitHub to run
the missing job again. It never reports a result of its own.

It reruns only when every one of these holds; anything else is left red:

- every job passed or was skipped, except the macOS job and the aggregate
  check, which stops at the missing macOS result before its own checks run;
- the macOS job was cancelled with no runner and no steps, and carries
  GitHub's "not acquired by Runner" annotation;
- the run came from a push or a pull request; the merge queue has already
  dropped the entry behind a failed merge_group run;
- the run is still the newest for its branch and event, because rerunning an
  older one would cancel the newer run through the concurrency group. Forks
  that share a branch name look like one branch here, so the older of two
  such runs is left red;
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
MACOS_JOB = "macos platform tests"
EVENTS = ("push", "pull_request")
UNASSIGNED_TEXT = "was not acquired by Runner"
# One immediate fast retry for a transient 15-minute macOS placement hiccup
# (covering push/master and unqueued PRs); spaced backoff retries for queued and
# declared PRs belong to scripts/ops/pr-babysitter.sh so bursts do not hammer a
# congested runner pool back-to-back.
MAX_ATTEMPTS = 2


def left_red(why: str) -> int:
    summary(f"**{GUARD}: not rerun.** {why}")
    return 0


def never_got_a_runner(job: dict) -> bool:
    if job["conclusion"] != "cancelled" or job.get("runner_id") or job.get("steps"):
        return False
    notes = gh_json("api", f"{job['check_run_url']}/annotations")
    return any(UNASSIGNED_TEXT in (note.get("message") or "") for note in notes)


def evaluate(repo: str, run_id: str) -> int:
    run = gh_json("api", f"repos/{repo}/actions/runs/{run_id}")
    if run["status"] != "completed" or run["conclusion"] != "failure":
        return left_red(f"Run {run_id} is {run['status']}/{run['conclusion']}, not a finished failure.")
    if run["event"] not in EVENTS:
        return left_red(f"Run {run_id} came from {run['event']}.")
    if run["run_attempt"] >= MAX_ATTEMPTS:
        return left_red(f"Run {run_id} already had {run['run_attempt']} attempts.")

    page = gh_json("api", f"repos/{repo}/actions/runs/{run_id}/jobs?filter=latest&per_page=100")
    jobs = page["jobs"]
    if len(jobs) != page["total_count"]:
        return degraded(GUARD, f"read {len(jobs)} of {page['total_count']} jobs")

    for job in jobs:
        if job["name"] in (MACOS_JOB, AGGREGATE_JOB) or job["conclusion"] in ("success", "skipped"):
            continue
        return left_red(f"`{job['name']}` ended {job['conclusion']}.")
    macos = [job for job in jobs if job["name"] == MACOS_JOB]
    if len(macos) != 1 or not never_got_a_runner(macos[0]):
        return left_red(f"`{MACOS_JOB}` was not left without a runner.")

    query = urlencode({"branch": run["head_branch"], "event": run["event"], "per_page": 1})
    newest = gh_json("api", f"repos/{repo}/actions/workflows/{run['workflow_id']}/runs?{query}")
    if [item["id"] for item in newest["workflow_runs"]] != [run["id"]]:
        return left_red("A newer run exists for this branch.")

    gh("api", "--method", "POST", f"repos/{repo}/actions/runs/{run_id}/rerun-failed-jobs")
    summary(
        f"**{GUARD}: rerun requested** for run {run_id} after attempt {run['run_attempt']} "
        f"of at most {MAX_ATTEMPTS}. No runner was assigned to `{MACOS_JOB}`."
    )
    return 0


def main() -> int:
    try:
        return evaluate(os.environ["GITHUB_REPOSITORY"], os.environ["RUN_ID"])
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, json.JSONDecodeError) as exc:
        return degraded(GUARD, f"GitHub API call failed ({type(exc).__name__})")


if __name__ == "__main__":
    raise SystemExit(main())
