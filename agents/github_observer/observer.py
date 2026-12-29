"""Read agent-signed pull requests from GitHub and report what happened to them.

    python3 -m agents.github_observer --repo OWNER/NAME --dry-run
    python3 -m agents.github_observer --repo OWNER/NAME

The dry run prints one JSON event per line on stdout, exactly the object a
write would store, and a one-line summary on stderr. It writes nothing: not to
UNITARES, and not to the fingerprint store. Without ``--dry-run``, it posts
new events to ``POST /v1/external/events`` (authenticated with
``UNITARES_OPERATOR_TOKEN``) and records persisted fingerprints in the durable
SQLite store. With ``--record-outcomes`` (off by default) it also posts a
``task_completed`` outcome for each merge it stores, to
``POST /v1/harness/outcome`` (``outcomes.py``).

GitHub is read with GET requests only, using ``GITHUB_TOKEN`` (or
``GH_TOKEN``). The token needs to read the repository and nothing else.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import socket
import sqlite3
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Protocol, TextIO

from agents.github_observer.events import (
    DEFAULT_SKIPPED_CHECKS,
    EVENT_TYPES,
    agent_uuid_from_body_html,
    ci_events,
    ci_fingerprint,
    pr_state_events,
    repo_key as gh_events_repo_key,
    review_events,
    run_belongs_to_pr,
    tested_merge_head_sha,
    trusted_pr_author,
)
from agents.github_observer.outcomes import (
    DryRunOutcomeWriter,
    MemoryPendingStore,
    OutcomeQueue,
    UnitaresOutcomeWriter,
)
from agents.github_observer.store import (
    FingerprintStore,
    read_only_fingerprints,
    read_only_pending,
)

DEFAULT_API_URL = "https://api.github.com"
DEFAULT_UNITARES_URL = "http://127.0.0.1:8767"
DEFAULT_SINCE_DAYS = 7
MAX_PAGES = 10
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_NEXT_LINK_RE = re.compile(r'<([^>]+)>;\s*rel="next"')


class GitHubError(RuntimeError):
    """A GitHub read failed. Carries no token and no response body."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect: urllib would resend the token to the new host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_DEFAULT_OPENER = urllib.request.build_opener(_NoRedirect).open


class GitHubClient:
    """Read-only GitHub REST client. It has no method that is not a GET."""

    def __init__(
        self,
        token: str,
        api_url: str = DEFAULT_API_URL,
        opener: Callable[..., Any] = _DEFAULT_OPENER,
    ):
        self._token = token
        self._api_url = api_url.rstrip("/")
        self._opener = opener

    def _request(self, url: str) -> tuple[Any, str | None]:
        if not url.startswith(self._api_url + "/"):
            raise GitHubError("refusing to follow a link outside the configured GitHub API")
        request = urllib.request.Request(
            url,
            method="GET",
            headers={
                "Authorization": f"Bearer {self._token}",
                # ``full`` adds ``body_html``: GitHub's own rendering of a body,
                # which is what the footer is read from.
                "Accept": "application/vnd.github.full+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "unitares-github-observer",
            },
        )
        try:
            with self._opener(request, timeout=30) as response:
                body = json.loads(response.read().decode("utf-8"))
                link = response.headers.get("Link")
        except urllib.error.HTTPError as exc:
            raise GitHubError(f"GitHub returned HTTP {exc.code} for a read") from None
        except (OSError, http.client.HTTPException, ValueError) as exc:
            # URLError and TimeoutError are OSErrors; a body cut off mid-read
            # is an HTTPException or a ConnectionError.
            raise GitHubError(f"GitHub read failed: {type(exc).__name__}") from None
        match = _NEXT_LINK_RE.search(link or "")
        return body, match.group(1) if match else None

    def get_all(
        self,
        path: str,
        params: Mapping[str, Any] | None = None,
        key: str | None = None,
        stop: Callable[[list], bool] | None = None,
    ):
        """Every item of a paged list.

        ``stop`` ends paging early once a page satisfies it, for a list sorted
        so that everything after that page is out of range. A list still
        unfinished after ``MAX_PAGES`` pages of 100 is an error, never a short
        answer: the missing tail would hold the newest facts.
        """
        query = urllib.parse.urlencode({"per_page": 100, **(params or {})})
        url: str | None = f"{self._api_url}{path}?{query}"
        items: list[Any] = []
        for _ in range(MAX_PAGES):
            if url is None:
                break
            body, url = self._request(url)
            page = body.get(key, []) if key and isinstance(body, dict) else body
            if not isinstance(page, list):
                raise GitHubError("GitHub returned an unexpected shape for a list read")
            items.extend(page)
            if stop is not None and stop(page):
                return items
        if url is not None:
            raise GitHubError(f"a GitHub list ran past {MAX_PAGES} pages; refusing a partial read")
        return items

    def get_one(self, path: str) -> Any:
        body, _ = self._request(f"{self._api_url}{path}")
        return body


class Reader(Protocol):
    """What the observer needs to read. ``GitHubReader`` is the live one."""

    def pulls(self, repo: str, since: datetime) -> list[dict]: ...
    def timeline(self, repo: str, number: int) -> list[dict]: ...
    def comments(self, repo: str, number: int) -> list[dict]: ...
    def commit_shas(self, repo: str, number: int) -> list[str]: ...
    def workflow_runs(self, repo: str, branch: str) -> list[dict]: ...
    def run_attempt(self, repo: str, run_id: int, attempt: int) -> dict: ...
    def check_runs(self, repo: str, sha: str) -> list[dict]: ...
    def failed_jobs(self, repo: str, run_id: int, attempt: int) -> list[str]: ...


class GitHubReader:
    def __init__(self, client: GitHubClient):
        self._client = client

    def pulls(self, repo: str, since: datetime) -> list[dict]:
        """Open pull requests, and closed ones updated since ``since``."""
        floor = since.strftime("%Y-%m-%dT%H:%M:%SZ")

        def older(pr: Mapping[str, Any]) -> bool:
            return str(pr.get("updated_at") or "") < floor

        found = self._client.get_all(f"/repos/{repo}/pulls", {"state": "open"})
        closed = self._client.get_all(
            f"/repos/{repo}/pulls",
            {"state": "closed", "sort": "updated", "direction": "desc"},
            stop=lambda page: bool(page) and older(page[-1]),
        )
        found.extend(pr for pr in closed if not older(pr))
        return found

    def timeline(self, repo: str, number: int) -> list[dict]:
        return self._client.get_all(f"/repos/{repo}/issues/{number}/timeline")

    def comments(self, repo: str, number: int) -> list[dict]:
        return self._client.get_all(f"/repos/{repo}/issues/{number}/comments")

    def commit_shas(self, repo: str, number: int) -> list[str]:
        commits = self._client.get_all(f"/repos/{repo}/pulls/{number}/commits")
        return [str(c["sha"]) for c in commits if c.get("sha")]

    def workflow_runs(self, repo: str, branch: str) -> list[dict]:
        return self._client.get_all(
            f"/repos/{repo}/actions/runs", {"branch": branch}, key="workflow_runs"
        )

    def run_attempt(self, repo: str, run_id: int, attempt: int) -> dict:
        run = self._client.get_one(f"/repos/{repo}/actions/runs/{run_id}/attempts/{attempt}")
        if not isinstance(run, dict):
            raise GitHubError("GitHub returned an unexpected shape for a run attempt")
        return run

    def check_runs(self, repo: str, sha: str) -> list[dict]:
        # GitHub's default (filter=latest) returns only the newest run of each
        # check name, which would hide an earlier failure that a re-run passed.
        return self._client.get_all(
            f"/repos/{repo}/commits/{sha}/check-runs", {"filter": "all"}, key="check_runs"
        )

    def failed_jobs(self, repo: str, run_id: int, attempt: int) -> list[str]:
        jobs = self._client.get_all(
            f"/repos/{repo}/actions/runs/{run_id}/attempts/{attempt}/jobs", key="jobs"
        )
        return [str(j.get("name")) for j in jobs if j.get("conclusion") == "failure"]


def collect_pr_events(
    reader: Reader,
    repo: str,
    pr: Mapping[str, Any],
    agent_uuid: str,
    *,
    trusted_apps: Mapping[int, int],
    skipped_checks: Iterable[str] = DEFAULT_SKIPPED_CHECKS,
    seen: Callable[[str], bool] = lambda fingerprint: False,
) -> tuple[list[dict], int]:
    """Every event for one signed pull request, oldest first.

    ``seen`` keeps the extra reads (an earlier attempt of a re-run, the failed
    jobs of a failed attempt) to facts not yet written.
    """
    number = int(pr["number"])
    head = pr.get("head") or {}
    pr_commit_list = [str(s) for s in reader.commit_shas(repo, number) if s]
    merged_tip_sha = pr_commit_list[-1] if pr_commit_list else None
    timeline = list(reader.timeline(repo, number))
    merged_changes = [e for e in timeline if e.get("event") == "merged" and e.get("id") is not None]
    merged_at = (
        str(merged_changes[-1].get("created_at"))
        if merged_changes and merged_changes[-1].get("created_at")
        else pr.get("merged_at")
    )
    prefix = f"{gh_events_repo_key(pr)}#{number}"
    has_unseen_merge = any(not seen(f"{prefix}:state:{e['id']}") for e in merged_changes)

    shas = {*pr_commit_list, *filter(None, [head.get("sha")])}
    listed = reader.workflow_runs(repo, str(head.get("ref") or "")) if head.get("ref") else []
    runs: list[Mapping[str, Any]] = []
    for run in listed:
        if run.get("id") is None or not run_belongs_to_pr(run, pr, shas):
            continue
        runs.append(run)
        latest_pre_merge_completed = (
            run.get("status") == "completed"
            and isinstance(run.get("updated_at"), str)
            and bool(run["updated_at"])
            and isinstance(merged_at, str)
            and bool(merged_at)
            and run["updated_at"] <= merged_at
        )
        need_tip_history_for_merge = (
            has_unseen_merge
            and merged_tip_sha is not None
            and run.get("head_sha") == merged_tip_sha
            and not latest_pre_merge_completed
        )
        # The run list carries only each run's latest attempt. An earlier
        # attempt that failed before a re-run passed is the "caught by CI"
        # fact, so read each one not yet written — and also re-read earlier
        # attempts on the merged tip when an unseen merge landed while the
        # latest attempt was still in-progress or post-merge.
        for earlier in range(1, int(run.get("run_attempt") or 1)):
            if need_tip_history_for_merge or not seen(ci_fingerprint(pr, run["id"], earlier)):
                runs.append(reader.run_attempt(repo, int(run["id"]), earlier))
    # A run kept on its association alone ran on a head the PR no longer
    # lists; its commit was this PR's, so its earlier attempts count too.
    shas.update(str(run["head_sha"]) for run in runs if run.get("head_sha"))
    failed: dict[tuple[int, int], list[str]] = {}
    for run in runs:
        if run.get("status") != "completed" or run.get("conclusion") != "failure":
            continue
        key = (int(run["id"]), int(run.get("run_attempt") or 1))
        if not seen(ci_fingerprint(pr, *key)):
            failed[key] = reader.failed_jobs(repo, *key)
    check_target_shas: list[str] = []
    if head.get("sha"):
        check_target_shas.append(str(head["sha"]))
    if pr_commit_list and pr_commit_list[-1] not in check_target_shas:
        check_target_shas.append(pr_commit_list[-1])
    checks: list[dict] = []
    seen_check_keys: set[tuple[Any, Any]] = set()
    for check_sha in check_target_shas:
        for chk in reader.check_runs(repo, check_sha):
            ck = (chk.get("id"), chk.get("conclusion"))
            if ck not in seen_check_keys:
                seen_check_keys.add(ck)
                checks.append(chk)
    reviews, untrusted = review_events(
        repo, pr, reader.comments(repo, number), agent_uuid, trusted_apps=trusted_apps
    )
    # Only the PR's own ordered commit list (never mutable branch refs or
    # post-merge orphan pushes) qualifies as a tested PR revision.
    ci = ci_events(
        repo,
        pr,
        runs,
        checks,
        agent_uuid,
        pr_commit_shas=shas,
        failed_jobs=failed,
        skipped_checks=skipped_checks,
    )
    tested_sha = tested_merge_head_sha(
        pr,
        ci,
        reviews,
        pr_commit_shas=pr_commit_list,
        merged_at=merged_at,
    )
    events = [
        *pr_state_events(
            repo,
            pr,
            timeline,
            agent_uuid,
            tested_head_sha=tested_sha,
        ),
        *ci,
        *reviews,
    ]
    events.sort(key=lambda e: (str(e.get("observed_at") or ""), e["fingerprint"]))
    return events, untrusted


class Writer(Protocol):
    def write(self, event: dict) -> bool | str: ...


class DryRunWriter:
    """Prints the object a write would store, one JSON line per event."""

    def __init__(self, stream: TextIO):
        self._stream = stream

    def write(self, event: dict) -> bool:
        self._stream.write(json.dumps(event, sort_keys=True) + "\n")
        return True


def _validate_http_url(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"URL must use http or https with a host, got {url!r}")
    return url.rstrip("/")


# Answers and errors that show an event write stored nothing. ``failed`` is
# kept for the rest (a timeout, a reset, a 5xx), where the write may have
# committed before its answer was lost.
_UNSENT_STATUSES = frozenset({401, 403, 429})
_UNSENT_ERRORS = (ConnectionRefusedError, socket.gaierror)


def _error_reason(exc: urllib.error.HTTPError) -> str | None:
    """Return JSON ``error`` string from a small HTTP error response, if readable."""
    try:
        raw_body = exc.read(4096)
        data = json.loads(raw_body.decode("utf-8"))
    except (OSError, http.client.HTTPException, UnicodeDecodeError, ValueError):
        return None
    err = data.get("error") if isinstance(data, dict) else None
    return err if isinstance(err, str) else None


class UnitaresEventWriter:
    """Post events to ``POST /v1/external/events`` with operator credentials."""

    def __init__(
        self,
        base_url: str,
        operator_token: str,
        *,
        producer: str = "github_observer",
        opener: Callable[..., Any] = _DEFAULT_OPENER,
    ):
        self._endpoint = _validate_http_url(base_url) + "/v1/external/events"
        self._operator_token = operator_token
        self._producer = producer
        self._opener = opener

    def write(self, event: dict) -> str:
        payload = json.dumps({**event, "producer": self._producer}).encode("utf-8")
        request = urllib.request.Request(
            self._endpoint,
            data=payload,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "X-Unitares-Operator": self._operator_token,
                "User-Agent": "unitares-github-observer",
            },
        )
        try:
            with self._opener(request, timeout=30) as response:
                status = getattr(response, "status", None)
                if status is None and hasattr(response, "getcode"):
                    status = response.getcode()
                if status not in (200, 201):
                    return "failed"
                raw_body = response.read(16384)
                ack = json.loads(raw_body.decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code == 409:
                return "duplicate"
            if exc.code == 404:
                return "unknown_agent"
            if exc.code in (400, 413):
                return "rejected"
            if exc.code == 422:
                reason = _error_reason(exc)
                if reason is None:
                    return "failed"
                if reason == "observed_at in the future":
                    return "future_timestamp"
                return "rejected"
            if exc.code == 403:
                if _error_reason(exc) == "untrusted pr_author":
                    return "untrusted_author"
            if exc.code in _UNSENT_STATUSES:
                # Refused before the route stores anything (credential or
                # rate limit): this attempt did not store the event.
                return "unsent"
            return "failed"
        except urllib.error.URLError as exc:
            # No connection was made, so nothing was sent.
            return "unsent" if isinstance(exc.reason, _UNSENT_ERRORS) else "failed"
        except _UNSENT_ERRORS:
            return "unsent"
        except (OSError, http.client.HTTPException, UnicodeDecodeError, ValueError, AttributeError):
            return "failed"
        if (
            isinstance(ack, dict)
            and ack.get("success") is True
            and isinstance(ack.get("event_id"), str)
            and bool(ack.get("event_id"))
            and ack.get("fingerprint") == event.get("fingerprint")
        ):
            return "written"
        return "failed"


COUNTS = (
    "repos_failed",
    "prs_read",
    "prs_unsigned",
    "prs_untrusted_author",
    "prs_failed",
    "events_new",
    "events_known",
    "events_unknown_agent",
    "events_untrusted_author",
    "events_future",
    "events_rejected",
    "markers_untrusted",
    "writes_failed",
    "outcomes_written",
    "outcomes_rejected",
    "outcomes_failed",
    "outcomes_ambiguous",
)
# What one unreadable or malformed pull request can raise. It is counted and
# the poll goes on; MalformedPullRequest is a ValueError.
_PR_ERRORS = (GitHubError, KeyError, TypeError, ValueError, AttributeError)


def run_cycle(
    reader: Reader,
    repos: Iterable[str],
    writer: Writer,
    *,
    seen: Callable[[str], bool],
    mark: Callable[[str, str], Any],
    since: datetime,
    trusted_apps: Mapping[int, int],
    skipped_checks: Iterable[str] = DEFAULT_SKIPPED_CHECKS,
    outcomes: OutcomeQueue | None = None,
) -> dict[str, int]:
    """One poll. Returns counts.

    With ``outcomes`` (opt-in, ``--record-outcomes``), an event that grades
    as an outcome queues it before the event is posted, the event route's
    answer releases or drops it, and every released outcome, this poll's
    and any an earlier poll could not deliver, is sent as the poll ends
    (``outcomes.py``). Event marking is the
    same with or without it.

    A repository or pull request that cannot be read is counted, never guessed
    at, and does not stop the others. A pull request with no footer, or whose
    footer was not written by someone the deployment trusts, is counted and
    skipped: anyone can type another agent's uuid into a pull request body.
    """
    counts = dict.fromkeys(COUNTS, 0)
    this_cycle: set[str] = set()
    try:
        for repo in repos:
            try:
                pulls = reader.pulls(repo, since)
            except GitHubError:
                counts["repos_failed"] += 1
                continue
            for pr in pulls:
                try:
                    # A missing ``body_html`` (the media type was not honoured) is
                    # a failed read, not an unsigned pull request.
                    agent_uuid = agent_uuid_from_body_html(pr["body_html"])
                    if agent_uuid is None:
                        counts["prs_unsigned"] += 1
                        continue
                    if not trusted_pr_author(pr, trusted_apps):
                        counts["prs_untrusted_author"] += 1
                        continue
                    events, untrusted = collect_pr_events(
                        reader,
                        repo,
                        pr,
                        agent_uuid,
                        trusted_apps=trusted_apps,
                        skipped_checks=skipped_checks,
                        seen=seen,
                    )
                except _PR_ERRORS:
                    counts["prs_failed"] += 1
                    continue
                counts["prs_read"] += 1
                counts["markers_untrusted"] += untrusted
                for event in events:
                    if event["type"] not in EVENT_TYPES:
                        raise AssertionError(f"unexpected event type {event['type']!r}")
                    fingerprint = event["fingerprint"]
                    if fingerprint in this_cycle or seen(fingerprint):
                        counts["events_known"] += 1
                        continue
                    this_cycle.add(fingerprint)
                    ticket = outcomes.before_event(event) if outcomes is not None else None
                    outcome = writer.write(event)
                    if outcomes is not None:
                        outcomes.after_event(ticket, outcome)
                    if outcome is True or outcome == "written":
                        mark(fingerprint, event["type"])
                        counts["events_new"] += 1
                    elif outcome == "duplicate":
                        mark(fingerprint, event["type"])
                        counts["events_known"] += 1
                    elif outcome == "unknown_agent":
                        counts["events_unknown_agent"] += 1
                    elif outcome == "untrusted_author":
                        # Server/observer allowlist mismatch may be fixed in config; do not mark locally.
                        counts["events_untrusted_author"] += 1
                    elif outcome == "future_timestamp":
                        # Clock skew relative to GitHub may resolve on a later poll; do not mark locally.
                        counts["events_future"] += 1
                    elif outcome == "rejected":
                        mark(fingerprint, event["type"])
                        counts["events_rejected"] += 1
                    else:
                        counts["writes_failed"] += 1
    finally:
        # Also after a read error ends the poll early: released outcomes do
        # not wait on GitHub.
        if outcomes is not None:
            outcomes.flush(counts)
    return counts


def parse_trusted_apps(values: Iterable[str]) -> dict[int, int]:
    """``APP_ID:BOT_ACTOR_ID`` pairs, as the deployment registered them."""
    apps: dict[int, int] = {}
    for value in values:
        for pair in filter(None, (p.strip() for p in value.split(","))):
            app_id, sep, actor_id = pair.partition(":")
            if not sep or not app_id.isdigit() or not actor_id.isdigit():
                raise ValueError(f"trusted app must be APP_ID:BOT_ACTOR_ID, got {pair!r}")
            apps[int(app_id)] = int(actor_id)
    return apps


def default_state_path() -> Path:
    configured = os.environ.get("UNITARES_GITHUB_OBSERVER_STATE")
    if configured:
        return Path(configured)
    return Path.home() / ".unitares" / "github_observer" / "emitted.sqlite3"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m agents.github_observer", description=__doc__)
    parser.add_argument("--repo", action="append", required=True, help="OWNER/NAME; repeatable")
    parser.add_argument("--dry-run", action="store_true", help="print events, write nothing")
    parser.add_argument("--since-days", type=int, default=DEFAULT_SINCE_DAYS)
    parser.add_argument("--state-path", type=Path, default=None)
    parser.add_argument(
        "--unitares-url",
        default=os.environ.get("UNITARES_URL") or DEFAULT_UNITARES_URL,
        help="base URL of the UNITARES governance server (default: UNITARES_URL or http://127.0.0.1:8767)",
    )
    parser.add_argument(
        "--trusted-app",
        action="append",
        default=[],
        help="APP_ID:BOT_ACTOR_ID of an App whose review records are admitted; repeatable. "
        "Also read from GITHUB_OBSERVER_TRUSTED_APPS (comma-separated)",
    )
    parser.add_argument(
        "--record-outcomes",
        action="store_true",
        help="also post a graded outcome (merge -> task_completed) to /v1/harness/outcome "
        "for each merge event this observer stores; off by default "
        "(docs/proposals/active/github-outcome-observer-v0.md section 6b)",
    )
    parser.add_argument(
        "--skip-check",
        action="append",
        default=[],
        help="check or workflow name to leave out, in addition to the review check; repeatable",
    )
    args = parser.parse_args(argv)

    for repo in args.repo:
        if not _REPO_RE.match(repo):
            parser.error(f"--repo must be OWNER/NAME, got {repo!r}")
    if args.since_days < 1:
        parser.error("--since-days must be at least 1")
    unitares_url = ""
    if not args.dry_run:
        try:
            unitares_url = _validate_http_url(args.unitares_url)
        except ValueError as exc:
            parser.error(f"--unitares-url: {exc}")
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if not token:
        print("github_observer: set GITHUB_TOKEN (read access to the repository)", file=sys.stderr)
        return 2
    operator_token: str | None = None
    if not args.dry_run:
        operator_token = os.environ.get("UNITARES_OPERATOR_TOKEN")
        if not operator_token:
            print(
                "github_observer: set UNITARES_OPERATOR_TOKEN to post events (or pass --dry-run)",
                file=sys.stderr,
            )
            return 2
    try:
        trusted_apps = parse_trusted_apps(
            [*args.trusted_app, os.environ.get("GITHUB_OBSERVER_TRUSTED_APPS", "")]
        )
    except ValueError as exc:
        parser.error(str(exc))

    state_path = args.state_path or default_state_path()
    store: FingerprintStore | None = None
    try:
        if args.dry_run:
            known = read_only_fingerprints(state_path)
            seen_fn = known.__contains__
            mark_fn = lambda fingerprint, event_type: None
            writer: Writer = DryRunWriter(sys.stdout)
            outcomes: OutcomeQueue | None = (
                OutcomeQueue(
                    MemoryPendingStore(known, read_only_pending(state_path)),
                    DryRunOutcomeWriter(sys.stdout),
                )
                if args.record_outcomes
                else None
            )
        else:
            store = FingerprintStore(state_path)
            seen_fn = store.has
            mark_fn = store.add
            writer = UnitaresEventWriter(unitares_url, operator_token or "")
            outcomes = (
                OutcomeQueue(
                    store,
                    UnitaresOutcomeWriter(unitares_url, operator_token or "", opener=_DEFAULT_OPENER),
                )
                if args.record_outcomes
                else None
            )
    except (sqlite3.Error, OSError):
        if store is not None:
            store.close()
        print("github_observer: the fingerprint store could not be read", file=sys.stderr)
        return 2
    reader = GitHubReader(
        GitHubClient(token, os.environ.get("GITHUB_API_URL") or DEFAULT_API_URL)
    )
    try:
        counts = run_cycle(
            reader,
            args.repo,
            writer,
            seen=seen_fn,
            mark=mark_fn,
            since=datetime.now(timezone.utc) - timedelta(days=args.since_days),
            trusted_apps=trusted_apps,
            skipped_checks=DEFAULT_SKIPPED_CHECKS | set(args.skip_check),
            outcomes=outcomes,
        )
    except GitHubError as exc:
        print(f"github_observer: {exc}", file=sys.stderr)
        return 1
    finally:
        if store is not None:
            store.close()
    print(json.dumps({"dry_run": bool(args.dry_run), **counts}, sort_keys=True), file=sys.stderr)
    # A poll that could not read, admit, or write something is not a clean poll.
    return 1 if (
        counts["repos_failed"]
        or counts["prs_failed"]
        or counts["writes_failed"]
        or counts["outcomes_failed"]
        or counts["outcomes_rejected"]
        or counts["outcomes_ambiguous"]
        or counts["events_unknown_agent"]
        or counts["events_untrusted_author"]
        or counts["events_future"]
    ) else 0
