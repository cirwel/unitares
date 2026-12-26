#!/usr/bin/env python3
"""Classify whether a failed Actions workflow run is strictly unassigned-runner starvation.

Mirrors the strict positive-evidence guard in scripts/ci/rerun_unassigned_runner.py:
returns exit 0 ONLY when every job except `macos platform tests` and the aggregate
`test (3.12)` check concluded `success` or `skipped`, `macos platform tests` was
cancelled with no runner assigned, zero steps executed, and GitHub's exact
"was not acquired by Runner" annotation, and the run is still the newest for its
branch and event on `head`.

Exit codes:
  0  Positively verified unassigned-runner starvation (prints failure epoch on stdout)
  1  Definitively not an unassigned-runner failure (fail closed)
  2  Retry already in flight (attempt >= 2 active, or attempt 1 within CI fast-retry grace)
  3  Transient API/tool error or timeout (caller should defer without falling through)
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlencode

AGGREGATE_JOB = "test (3.12)"
MACOS_JOB = "macos platform tests"
UNASSIGNED_TEXT = "was not acquired by Runner"
EVENTS = ("push", "pull_request")
ACTIVE_STATUSES = frozenset({"queued", "in_progress", "waiting", "pending", "requested"})
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_RUN_ID_RE = re.compile(r"^[0-9]+$")
_CHECK_RUN_URL_RE = re.compile(r"^https://api\.github\.com/repos/([^/]+/[^/]+)/check-runs/([0-9]+)$")


class TransientClassifyError(Exception):
    """Transient gh API, network, JSON, or timeout error (exit 3)."""


def _gh_json(*args: str) -> Any:
    try:
        proc = subprocess.run(
            ["gh", *args],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise TransientClassifyError(f"gh {args[0]} failed to run: {exc}") from exc
    if proc.returncode != 0:
        raise TransientClassifyError(f"gh {args[0]} failed (exit {proc.returncode})")
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise TransientClassifyError(f"gh {args[0]} returned invalid JSON") from exc


def _parse_iso_epoch(raw: Any) -> int:
    if not isinstance(raw, str) or not raw:
        return 0
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return 0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return max(0, int(dt.timestamp()))


def classify(
    repo: str,
    run_id: str,
    head: str,
    *,
    ci_grace_sec: int = 120,
    now_epoch: float | None = None,
) -> tuple[int, int]:
    """Return `(exit_code, failed_epoch)` where `failed_epoch` is populated for exit 0."""
    if not _REPO_RE.fullmatch(repo) or not _RUN_ID_RE.fullmatch(run_id) or not head:
        return (1, 0)

    expected_run_id = int(run_id)
    run = _gh_json("api", f"repos/{repo}/actions/runs/{run_id}")
    if not isinstance(run, dict):
        return (1, 0)
    if type(run.get("id")) is not int or run["id"] != expected_run_id:
        return (1, 0)
    if run.get("head_sha") != head:
        return (1, 0)
    if run.get("event") not in EVENTS:
        return (1, 0)

    status = run.get("status")
    run_attempt = run.get("run_attempt")
    if status in ACTIVE_STATUSES:
        if type(run_attempt) is int and run_attempt >= 2:
            return (2, 0)
        return (1, 0)
    if status != "completed" or run.get("conclusion") != "failure":
        return (1, 0)

    page = _gh_json("api", f"repos/{repo}/actions/runs/{run_id}/jobs?filter=latest&per_page=100")
    if not isinstance(page, dict):
        return (1, 0)
    jobs = page.get("jobs")
    total_count = page.get("total_count")
    if not isinstance(jobs, list) or type(total_count) is not int or len(jobs) != total_count:
        return (1, 0)

    macos_jobs = []
    for job in jobs:
        if not isinstance(job, dict):
            return (1, 0)
        name = job.get("name")
        if name == MACOS_JOB:
            macos_jobs.append(job)
            continue
        if name == AGGREGATE_JOB:
            continue
        if job.get("conclusion") in ("success", "skipped"):
            continue
        return (1, 0)

    if len(macos_jobs) != 1:
        return (1, 0)
    macos = macos_jobs[0]
    steps = macos.get("steps")
    if (
        macos.get("conclusion") != "cancelled"
        or macos.get("runner_id")
        or not isinstance(steps, list)
        or len(steps) != 0
    ):
        return (1, 0)

    check_run_url = macos.get("check_run_url")
    if not isinstance(check_run_url, str):
        return (1, 0)
    m_cr = _CHECK_RUN_URL_RE.fullmatch(check_run_url)
    if not m_cr or m_cr.group(1).lower() != repo.lower():
        return (1, 0)
    check_run_id = m_cr.group(2)
    notes = _gh_json("api", f"repos/{repo}/check-runs/{check_run_id}/annotations?per_page=100")
    if not isinstance(notes, list):
        return (1, 0)
    if not any(
        isinstance(note, dict) and UNASSIGNED_TEXT in (note.get("message") or "")
        for note in notes
    ):
        return (1, 0)

    # Ensure no newer workflow run supersedes this one on the same branch/event.
    workflow_id = run.get("workflow_id")
    head_branch = run.get("head_branch")
    if type(workflow_id) is not int or workflow_id <= 0 or not isinstance(head_branch, str) or not head_branch:
        return (1, 0)
    query = urlencode({"branch": head_branch, "event": run["event"], "per_page": 1})
    newest = _gh_json("api", f"repos/{repo}/actions/workflows/{workflow_id}/runs?{query}")
    runs = newest.get("workflow_runs") if isinstance(newest, dict) else None
    if not isinstance(runs, list) or [item.get("id") for item in runs if isinstance(item, dict)] != [expected_run_id]:
        return (1, 0)

    failed_epoch = _parse_iso_epoch(run.get("updated_at"))
    # Give rerun-unassigned-runner.yml a brief window to fire its fast attempt-2 retry
    # before the queue consumes a lineage retry slot.
    if ci_grace_sec > 0 and run_attempt == 1 and failed_epoch > 0:
        cur = time.time() if now_epoch is None else now_epoch
        if cur - failed_epoch < ci_grace_sec:
            return (2, 0)

    return (0, failed_epoch)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Classify unassigned macOS runner starvation on a failed run.")
    parser.add_argument("--repo", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--head", required=True)
    parser.add_argument("--ci-grace-sec", type=int, default=120)
    args = parser.parse_args(argv)
    try:
        rc, failed_epoch = classify(args.repo, args.run_id, args.head, ci_grace_sec=args.ci_grace_sec)
        if rc == 0:
            print(failed_epoch)
        return rc
    except TransientClassifyError as exc:
        if os.environ.get("PR_QUEUE_INFRA_CLASSIFY_VERBOSE") == "1":
            print(f"[infra-classify] transient: {exc}", file=sys.stderr)
        return 3
    except Exception as exc:
        if os.environ.get("PR_QUEUE_INFRA_CLASSIFY_VERBOSE") == "1":
            print(f"[infra-classify] error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
