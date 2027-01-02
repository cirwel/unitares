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
``POST /v1/harness/outcome`` (``outcomes.py``). With ``--check-claims`` (also
off by default) it reads agent check-ins from ``GET /v1/timeline`` and posts
``github.claim_checked`` events.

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
from collections.abc import Callable, Collection, Iterable, Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Protocol, TextIO

from agents.github_observer.events import (
    DEFAULT_CLAIM_PATTERN,
    DEFAULT_CLAIM_WINDOW,
    DEFAULT_CORRECTION_PATTERN,
    DEFAULT_SKIPPED_CHECKS,
    EVENT_TYPES,
    agent_uuid_from_body_html,
    checkin_applies_to_pr,
    scoped_excerpt_for_pr,
    ci_events,
    ci_fingerprint,
    claim_checked_events,
    claim_fingerprint,
    claim_key,
    execution_start_times,
    head_start_times,
    is_agent_authored_checkin,
    is_claim_correction,
    is_success_claim,
    parse_iso_utc,
    pending_ci_runs_by_head,
    pr_state_events,
    pr_summary_for_scoping,
    repo_key,
    review_events,
    run_belongs_to_pr,
    slot_start_times_by_head,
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
    read_only_open_claims,
    read_only_pending,
    read_only_settled_claims,
)

DEFAULT_API_URL = "https://api.github.com"
DEFAULT_UNITARES_URL = "http://127.0.0.1:8767"
DEFAULT_SINCE_DAYS = 7
DEFAULT_CLAIM_WINDOW_MINUTES = int(DEFAULT_CLAIM_WINDOW.total_seconds() // 60)
MAX_TIMELINE_HOURS = 168
MAX_TIMELINE_BYTES = 4 * 1024 * 1024
MAX_PAGES = 10
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_NEXT_LINK_RE = re.compile(r'<([^>]+)>;\s*rel="next"')


class GitHubError(RuntimeError):
    """A GitHub read failed. Carries no token and no response body."""


class TimelineError(RuntimeError):
    """A UNITARES /v1/timeline read failed. Carries no token and no response body."""


class TimelineUnavailableError(TimelineError):
    """UNITARES /v1/timeline could not be connected to (connection refused)."""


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


class TimelineReader(Protocol):
    """Read-only HTTP reader for agent check-ins on ``GET /v1/timeline``."""

    def checkins(self, agent_uuid: str, *, hours: int = MAX_TIMELINE_HOURS) -> list[dict]: ...


class ClaimStore(Protocol):
    """Durable or in-memory tracking of currently-open ``claim_checked`` records."""

    def open_claims_for_pr(self, repo_id: str, pr: int) -> dict[int, dict[str, Any]]: ...
    def put_open_claim(
        self,
        claim_key: str,
        repo_id: str,
        pr: int,
        checkin_state_id: int,
        payload: dict[str, Any],
    ) -> None: ...
    def drop_open_claim(self, claim_key: str) -> None: ...
    def has_settled_claim(self, claim_key: str) -> bool: ...
    def put_settled_claim(self, claim_key: str) -> None: ...


class MemoryClaimStore:
    """In-memory open-claim store for ``--dry-run`` and tests."""

    def __init__(
        self,
        seeded: Mapping[tuple[str, int], Mapping[int, Mapping[str, Any]]] | None = None,
        settled: Iterable[str] = (),
    ):
        self._by_key: dict[str, tuple[str, int, int, dict[str, Any]]] = {}
        self._settled: set[str] = set(settled)
        for (rid, pr_num), claims in (seeded or {}).items():
            for sid, payload in claims.items():
                ckey = f"{rid}#{int(pr_num)}:claim:{int(sid)}"
                self._by_key[ckey] = (str(rid), int(pr_num), int(sid), dict(payload))

    def open_claims_for_pr(self, repo_id: str, pr: int) -> dict[int, dict[str, Any]]:
        want = (str(repo_id), int(pr))
        return {
            sid: dict(payload)
            for _ckey, (rid, pr_num, sid, payload) in sorted(self._by_key.items())
            if (rid, pr_num) == want
        }

    def put_open_claim(
        self,
        claim_key: str,
        repo_id: str,
        pr: int,
        checkin_state_id: int,
        payload: dict[str, Any],
    ) -> None:
        self._by_key[claim_key] = (
            str(repo_id),
            int(pr),
            int(checkin_state_id),
            dict(payload),
        )

    def drop_open_claim(self, claim_key: str) -> None:
        self._by_key.pop(claim_key, None)

    def has_settled_claim(self, claim_key: str) -> bool:
        return claim_key in self._settled

    def put_settled_claim(self, claim_key: str) -> None:
        self._settled.add(claim_key)


def _timeline_bearer_candidates(base_url: str, explicit_token: str | None = None) -> list[str]:
    """Ordered bearer candidates for ``GET /v1/timeline``.

    A configured read-only key is the only candidate: a rejected one is a
    misconfiguration to report, not a reason to send a write-capable token.
    Without one, the write-capable tokens are tried, but never over plain HTTP
    to another host.
    """
    if explicit_token is not None:
        tok = explicit_token.strip()
        return [tok] if tok else []
    dedicated = (
        os.environ.get("UNITARES_READ_ONLY_TOKEN", "").strip()
        or os.environ.get("UNITARES_TIMELINE_TOKEN", "").strip()
    )
    if dedicated:
        return [dedicated]
    mcp_tok = os.environ.get("UNITARES_MCP_BEARER_TOKEN", "").strip()
    http_tok = os.environ.get("UNITARES_HTTP_API_TOKEN", "").strip()
    parts = urllib.parse.urlsplit(base_url)
    host = (parts.hostname or "").lower()
    is_loopback = host in {"", "localhost", "127.0.0.1", "::1"}
    if not is_loopback and parts.scheme != "https":
        return []
    strict = os.environ.get("UNITARES_REST_STRICT", "").strip().lower() in {"1", "true", "yes", "on"}
    ordered = (
        [mcp_tok, http_tok]
        if (strict or not is_loopback)
        else [http_tok, mcp_tok]
    )
    out: list[str] = []
    for candidate in ordered:
        if candidate and candidate not in out:
            out.append(candidate)
    return out


class UnitaresTimelineReader:
    """Fetch agent-authored check-ins from ``GET /v1/timeline`` over HTTP (never SQL)."""

    def __init__(
        self,
        base_url: str,
        read_token: str | None = None,
        *,
        opener: Callable[..., Any] = _DEFAULT_OPENER,
    ):
        self._base_url = _validate_http_url(base_url)
        self._tokens = _timeline_bearer_candidates(self._base_url, read_token)
        self._opener = opener

    def _get(self, url: str, token: str | None) -> Any:
        headers = {
            "Accept": "application/json",
            "User-Agent": "unitares-github-observer",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        request = urllib.request.Request(url, method="GET", headers=headers)
        try:
            with self._opener(request, timeout=30) as response:
                status = getattr(response, "status", None)
                if status is None and hasattr(response, "getcode"):
                    status = response.getcode()
                if status != 200:
                    raise TimelineError(f"UNITARES timeline returned HTTP {status}")
                raw = response.read(MAX_TIMELINE_BYTES + 1)
                if len(raw) > MAX_TIMELINE_BYTES:
                    raise TimelineError("UNITARES timeline response exceeded size limit")
                return json.loads(raw.decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise TimelineError(f"UNITARES timeline returned HTTP {exc.code}") from None
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, ConnectionRefusedError):
                raise TimelineUnavailableError("UNITARES timeline connection refused") from None
            raise TimelineError(f"UNITARES timeline read failed: {type(exc.reason).__name__}") from None
        except ConnectionRefusedError:
            raise TimelineUnavailableError("UNITARES timeline connection refused") from None
        except (OSError, http.client.HTTPException, UnicodeDecodeError, ValueError) as exc:
            raise TimelineError(f"UNITARES timeline read failed: {type(exc).__name__}") from None

    def checkins(self, agent_uuid: str, *, hours: int = MAX_TIMELINE_HOURS) -> list[dict]:
        clamped_hours = max(1, min(MAX_TIMELINE_HOURS, int(hours)))
        query = urllib.parse.urlencode(
            {
                "agent_id": agent_uuid,
                "kinds": "checkin",
                "include_substrate": "false",
                "hours": clamped_hours,
                "limit": 2000,
            }
        )
        url = f"{self._base_url}/v1/timeline?{query}"
        tokens: list[str | None] = list(self._tokens) if self._tokens else [None]
        body: Any = None
        for idx, tok in enumerate(tokens):
            try:
                body = self._get(url, tok)
                break
            except TimelineError as exc:
                if "HTTP 401" in str(exc) and idx + 1 < len(tokens):
                    continue
                raise
        if not isinstance(body, dict) or body.get("success") is not True or not isinstance(body.get("events"), list):
            raise TimelineError("UNITARES timeline returned an unexpected shape")
        truncated = body.get("truncated")
        if truncated is True or (isinstance(truncated, list) and len(truncated) > 0):
            raise TimelineError("UNITARES timeline truncated checkin list")
        return [e for e in body["events"] if isinstance(e, dict)]


def _event_sort_key(event: Mapping[str, Any]) -> tuple[int, datetime, int, str]:
    dt = parse_iso_utc(event.get("observed_at"))
    # ``:open`` must precede ``:closed`` when both share an exact timestamp
    # (in ASCII ``:closed`` would sort before ``:open``).
    phase = 1 if event.get("type") == "github.claim_checked" and event.get("status") == "closed" else 0
    if dt is None:
        return (0, datetime.min.replace(tzinfo=timezone.utc), phase, str(event.get("fingerprint") or ""))
    return (1, dt, phase, str(event.get("fingerprint") or ""))


def collect_pr_events(
    reader: Reader,
    repo: str,
    pr: Mapping[str, Any],
    agent_uuid: str,
    *,
    trusted_apps: Mapping[int, int],
    skipped_checks: Iterable[str] = DEFAULT_SKIPPED_CHECKS,
    seen: Callable[[str], bool] = lambda fingerprint: False,
    checkins: Iterable[Mapping[str, Any]] | None = None,
    prior_claims: Mapping[int, Mapping[str, Any]] | None = None,
    other_agent_prs: Collection[int] = (),
    agent_prs: Collection[Mapping[str, Any]] = (),
    extra_checkins_by_agent: Mapping[str, Iterable[Mapping[str, Any]]] | None = None,
    extra_agent_prs: Mapping[str, Collection[Mapping[str, Any]]] | None = None,
    peer_prs_complete: bool = True,
    pr_number_unique: bool | None = None,
    settled_claim: Callable[[str], bool] = lambda ckey: False,
    settled_out: set[str] | None = None,
    on_claim_read_error: Callable[[], None] = lambda: None,
    now: datetime | None = None,
    claim_window: timedelta = DEFAULT_CLAIM_WINDOW,
    claim_pattern: re.Pattern[str] = DEFAULT_CLAIM_PATTERN,
    correction_pattern: re.Pattern[str] = DEFAULT_CORRECTION_PATTERN,
) -> tuple[list[dict], int, dict[str, dict[str, Any]]]:
    """Every event for one signed pull request, oldest first.

    ``seen`` keeps the extra reads (an earlier attempt of a re-run, the failed
    jobs of a failed attempt) to facts not yet written, while also re-reading
    earlier attempts needed to pair an unopened agent success claim.
    """
    number = int(pr["number"])
    head = pr.get("head") or {}
    ordered_commits = [str(s) for s in reader.commit_shas(repo, number) if s]
    ordered_commit_set = set(ordered_commits)
    merged_tip_sha = ordered_commits[-1] if ordered_commits else None
    pr_timeline = list(reader.timeline(repo, number))
    merged_changes = [
        e for e in pr_timeline if e.get("event") == "merged" and e.get("id") is not None
    ]
    merged_ts = (
        str(merged_changes[-1].get("created_at"))
        if merged_changes and merged_changes[-1].get("created_at")
        else pr.get("merged_at")
    )
    prefix = f"{repo_key(pr)}#{number}"
    has_unseen_merge = any(not seen(f"{prefix}:state:{e['id']}") for e in merged_changes)
    shas = {*ordered_commit_set, *filter(None, [head.get("sha")])}
    listed = reader.workflow_runs(repo, str(head.get("ref") or "")) if head.get("ref") else []
    closed_state_events = [
        str(e.get("created_at"))
        for e in pr_timeline
        if e.get("event") == "closed"
        and e.get("id") is not None
        and isinstance(e.get("created_at"), str)
    ]
    closed_ts = (
        (pr.get("closed_at") or (closed_state_events[-1] if closed_state_events else None))
        if pr.get("state") == "closed" and merged_ts is None
        else None
    )

    checkin_list = list(checkins) if checkins is not None else None
    current_pr_summary = pr_summary_for_scoping(repo, pr, closed_at=merged_ts or closed_ts)
    current_head_ref = head.get("ref") if isinstance(head.get("ref"), str) else None
    merged_hint_dt = parse_iso_utc(merged_ts)
    scoped_checkins: list[tuple[int, datetime, str]] = []
    if checkin_list:
        for item in checkin_list:
            if not is_agent_authored_checkin(item, agent_uuid):
                continue
            c_dt = parse_iso_utc(item.get("ts"))
            excerpt = item.get("report_excerpt")
            if c_dt is None or not isinstance(excerpt, str) or not excerpt.strip():
                continue
            clean_excerpt = excerpt.strip()
            if not checkin_applies_to_pr(
                clean_excerpt,
                c_dt,
                repo,
                number,
                current_head_ref,
                agent_prs=agent_prs,
                other_agent_prs=other_agent_prs,
                claim_window=claim_window,
                peer_prs_complete=peer_prs_complete,
                pr_number_unique=pr_number_unique,
                require_explicit_pr=False,
                pr_created_at=current_pr_summary.get("created_at"),
                pr_end_at=current_pr_summary.get("end_at"),
            ):
                continue
            scoped_excerpt = scoped_excerpt_for_pr(
                clean_excerpt,
                repo,
                number,
                current_head_ref,
                agent_prs=agent_prs,
                other_agent_prs=other_agent_prs,
            )
            if not scoped_excerpt:
                continue
            scoped_checkins.append((int(item["state_id"]), c_dt, scoped_excerpt))
        scoped_checkins.sort(key=lambda row: (row[1], row[0]))

    unopened_windows: list[tuple[datetime, datetime]] = []
    for idx, (state_id, c_dt, clean_excerpt) in enumerate(scoped_checkins):
        if merged_hint_dt is not None and c_dt > merged_hint_dt:
            continue
        if not is_success_claim(clean_excerpt, claim_pattern=claim_pattern):
            continue
        if seen(claim_fingerprint(pr, state_id, "open")) or settled_claim(claim_key(pr, state_id)):
            continue
        eff_end = c_dt + claim_window
        for _later_sid, later_dt, later_excerpt in scoped_checkins[idx + 1 :]:
            if is_success_claim(later_excerpt, claim_pattern=claim_pattern) or (
                is_claim_correction(later_excerpt, correction_pattern=correction_pattern)
                and not is_success_claim(
                    later_excerpt, claim_pattern=claim_pattern, allow_truncated=True
                )
            ):
                if later_dt < eff_end:
                    eff_end = later_dt
                break
        if merged_hint_dt is not None and merged_hint_dt < eff_end:
            eff_end = merged_hint_dt
        if eff_end >= c_dt:
            unopened_windows.append((c_dt, eff_end))

    prior_open_timestamps = [
        ts
        for saved in (prior_claims or {}).values()
        if (ts := parse_iso_utc(saved.get("open_ci_ts") or saved.get("checkin_ts"))) is not None
    ]
    runs: list[Mapping[str, Any]] = []
    unreadable_shas: set[str] = set()
    for run in listed:
        if run.get("id") is None or not run_belongs_to_pr(run, pr, shas):
            continue
        runs.append(run)
        latest_pre_merge_completed = (
            run.get("status") == "completed"
            and isinstance(run.get("updated_at"), str)
            and bool(run["updated_at"])
            and isinstance(merged_ts, str)
            and bool(merged_ts)
            and run["updated_at"] <= merged_ts
        )
        need_tip_history_for_merge = (
            has_unseen_merge
            and merged_tip_sha is not None
            and run.get("head_sha") == merged_tip_sha
            and not latest_pre_merge_completed
        )
        run_dt = parse_iso_utc(run.get("updated_at"))
        run_created = parse_iso_utc(run.get("created_at") or run.get("run_started_at"))
        need_for_unopened_claim = any(
            (run_dt is None or run_dt >= w_start)
            and (run_created is None or run_created <= w_end)
            for w_start, w_end in unopened_windows
        ) or any(run_dt is None or run_dt >= p_ts for p_ts in prior_open_timestamps)
        # The run list carries only each run's latest attempt. An earlier
        # attempt that failed before a re-run passed is the "caught by CI"
        # fact, so read each one not yet written — and also re-read earlier
        # attempts on the merged tip when an unseen merge landed while the
        # latest attempt was still in-progress or post-merge, or when still
        # needed to pair an unopened success claim whose earlier poll could not
        # write it.
        for earlier in range(1, int(run.get("run_attempt") or 1)):
            unseen_stage1 = not seen(ci_fingerprint(pr, run["id"], earlier))
            if unseen_stage1 or need_tip_history_for_merge:
                runs.append(reader.run_attempt(repo, int(run["id"]), earlier))
            elif need_for_unopened_claim:
                try:
                    runs.append(reader.run_attempt(repo, int(run["id"]), earlier))
                except GitHubError:
                    on_claim_read_error()
                    r_sha = run.get("head_sha")
                    if isinstance(r_sha, str) and r_sha:
                        unreadable_shas.add(r_sha)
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
    checked_head_shas: set[str] = set()
    current_checks: list[Mapping[str, Any]] = []
    all_checks: list[Mapping[str, Any]] = []
    seen_check_keys: set[tuple[Any, Any, Any]] = set()
    current_head_str = str(head["sha"]) if head.get("sha") else ""

    def _load_checks_for_sha(sha: str, *, filter_to_sha: bool, optional: bool) -> None:
        if not sha or sha in checked_head_shas:
            return
        try:
            fetched = reader.check_runs(repo, sha)
        except GitHubError as exc:
            if optional:
                msg = str(exc)
                if (
                    sha != current_head_str
                    and sha not in ordered_commit_set
                    and ("404" in msg or "422" in msg)
                ):
                    # GitHub garbage-collected a discarded force-pushed commit
                    # object: leave ``sha`` out of ``checked_head_shas`` so it
                    # cannot close claims, without failing every poll forever.
                    return
                # Keep Stage 1 events intact, count the incomplete claim read,
                # record ``sha`` as unreadable so dependent claims defer opening,
                # and leave ``sha`` out of ``checked_head_shas``.
                unreadable_shas.add(sha)
                on_claim_read_error()
                return
            raise
        checked_head_shas.add(sha)
        for chk in fetched:
            if filter_to_sha and chk.get("head_sha") != sha:
                continue
            dedup = (chk.get("id"), chk.get("status"), chk.get("conclusion"))
            if dedup not in seen_check_keys:
                seen_check_keys.add(dedup)
                if not optional:
                    current_checks.append(chk)
                all_checks.append(chk)

    if current_head_str:
        _load_checks_for_sha(current_head_str, filter_to_sha=False, optional=False)
    if merged_tip_sha and merged_tip_sha != current_head_str:
        _load_checks_for_sha(merged_tip_sha, filter_to_sha=True, optional=False)
    if prior_claims or unopened_windows:
        extra_shas: list[str] = []
        prelim_starts = head_start_times(pr, runs, (), pr_commit_shas=shas)
        prelim_rank: dict[str, int] = {}
        for c_sha in ordered_commits:
            if c_sha and c_sha not in prelim_rank:
                prelim_rank[c_sha] = len(prelim_rank)
        cur_sha = head.get("sha")
        if isinstance(cur_sha, str) and cur_sha and cur_sha not in prelim_rank:
            prelim_rank[cur_sha] = len(prelim_rank)

        def _prelim_superseded(sha: str, at_ts: datetime) -> bool:
            own_ts = prelim_starts.get(sha)
            if sha in prelim_rank:
                rk = prelim_rank[sha]
                if any(
                    other_rk > rk
                    and prelim_starts.get(other_sha) is not None
                    and prelim_starts[other_sha] <= at_ts
                    for other_sha, other_rk in prelim_rank.items()
                ):
                    return True
                return own_ts is not None and any(
                    other_sha not in prelim_rank and own_ts < other_ts <= at_ts
                    for other_sha, other_ts in prelim_starts.items()
                )
            return own_ts is not None and any(
                other_sha != sha and own_ts < other_ts <= at_ts
                for other_sha, other_ts in prelim_starts.items()
            )

        max_run_ts_by_sha: dict[str, datetime] = {}
        for r in runs:
            r_sha = r.get("head_sha")
            r_ts = parse_iso_utc(r.get("updated_at"))
            if isinstance(r_sha, str) and r_sha and r_ts is not None:
                if r_sha not in max_run_ts_by_sha or r_ts > max_run_ts_by_sha[r_sha]:
                    max_run_ts_by_sha[r_sha] = r_ts

        earliest_prior_ts: datetime | None = None
        for saved in (prior_claims or {}).values():
            s_head = saved.get("head_sha")
            if isinstance(s_head, str) and s_head:
                extra_shas.append(s_head)
                if s_head in ordered_commits:
                    extra_shas.extend(ordered_commits[ordered_commits.index(s_head) :])
            s_ts = parse_iso_utc(saved.get("open_ci_ts") or saved.get("checkin_ts"))
            if s_ts is not None and (earliest_prior_ts is None or s_ts < earliest_prior_ts):
                earliest_prior_ts = s_ts
        if prior_claims:
            for r in runs:
                r_sha = r.get("head_sha")
                r_ts = parse_iso_utc(r.get("updated_at"))
                if isinstance(r_sha, str) and r_sha and (
                    earliest_prior_ts is None or r_ts is None or r_ts >= earliest_prior_ts
                ):
                    extra_shas.append(r_sha)
        if unopened_windows:
            candidate_unopened_shas = list(
                dict.fromkeys([*ordered_commits, *(str(r["head_sha"]) for r in runs if r.get("head_sha"))])
            )
            for cand_sha in candidate_unopened_shas:
                first_ts = prelim_starts.get(cand_sha)
                last_ts = max_run_ts_by_sha.get(cand_sha)
                if any(
                    not _prelim_superseded(cand_sha, w_start)
                    and (first_ts is None or first_ts <= w_end)
                    and (last_ts is None or last_ts >= w_start)
                    for w_start, w_end in unopened_windows
                ):
                    extra_shas.append(cand_sha)
        for extra_sha in extra_shas:
            _load_checks_for_sha(extra_sha, filter_to_sha=True, optional=True)
    run_events_by_id = {
        int(r["id"]): str(r.get("event") or "") for r in runs if r.get("id") is not None
    }
    run_workflow_ids_by_id = {
        int(r["id"]): int(r["workflow_id"])
        for r in runs
        if r.get("id") is not None and r.get("workflow_id") is not None
    }
    reviews, untrusted = review_events(
        repo, pr, reader.comments(repo, number), agent_uuid, trusted_apps=trusted_apps
    )
    # Stage 1 ``ci_result`` events depend strictly on ``current_checks`` (the
    # observed head and PR tip check runs, §6a), never on whether check-ins exist.
    ci_ev = ci_events(
        repo,
        pr,
        runs,
        current_checks,
        agent_uuid,
        pr_commit_shas=shas,
        failed_jobs=failed,
        skipped_checks=skipped_checks,
    )
    # Only the PR's own ordered commit list (never mutable branch refs or
    # post-merge orphan pushes) qualifies as a tested PR revision.
    tested_sha = tested_merge_head_sha(
        pr,
        ci_ev,
        reviews,
        pr_commit_shas=ordered_commits,
        merged_at=merged_ts,
    )
    state_ev = pr_state_events(
        repo,
        pr,
        pr_timeline,
        agent_uuid,
        tested_head_sha=tested_sha,
    )
    claim_ev: list[dict] = []
    claim_records: dict[str, dict[str, Any]] = {}
    if checkin_list is not None or prior_claims:
        claim_ci_ev = (
            ci_ev
            if len(all_checks) == len(current_checks)
            else ci_events(
                repo,
                pr,
                runs,
                all_checks,
                agent_uuid,
                pr_commit_shas=shas,
                failed_jobs=failed,
                skipped_checks=skipped_checks,
            )
        )
        pending_by_head = pending_ci_runs_by_head(
            pr, runs, all_checks, pr_commit_shas=shas, skipped_checks=skipped_checks
        )
        pending_shas = frozenset(pending_by_head)
        starts = head_start_times(pr, runs, all_checks, pr_commit_shas=shas)
        slot_starts = slot_start_times_by_head(
            pr, runs, all_checks, pr_commit_shas=shas, skipped_checks=skipped_checks
        )
        exec_starts = execution_start_times(
            pr, runs, all_checks, pr_commit_shas=shas, skipped_checks=skipped_checks
        )
        claim_ev, claim_records = claim_checked_events(
            repo,
            pr,
            claim_ci_ev,
            checkin_list or (),
            agent_uuid,
            prior_claims=prior_claims,
            pr_commit_shas=ordered_commits,
            pending_head_shas=pending_shas,
            pending_runs_by_head=pending_by_head,
            checked_head_shas=checked_head_shas - unreadable_shas,
            unreadable_head_shas=unreadable_shas,
            run_events_by_id=run_events_by_id,
            run_workflow_ids_by_id=run_workflow_ids_by_id,
            head_first_seen=starts,
            slot_started_by_head=slot_starts,
            execution_started_at=exec_starts,
            settled_claim=lambda ckey: settled_claim(ckey) or seen(f"{ckey}:open"),
            settled_claim_keys=settled_out,
            now=now,
            merged_at=merged_ts,
            closed_at=closed_ts,
            other_agent_prs=other_agent_prs,
            agent_prs=agent_prs,
            extra_checkins_by_agent=extra_checkins_by_agent,
            extra_agent_prs=extra_agent_prs,
            peer_prs_complete=peer_prs_complete,
            pr_number_unique=pr_number_unique,
            claim_window=claim_window,
            claim_pattern=claim_pattern,
            correction_pattern=correction_pattern,
        )
        if (
            merged_ts is not None
            and not unreadable_shas
            and not pending_shas
            and prior_claims
            and settled_out is not None
        ):
            closed_fps = {
                e["fingerprint"]
                for e in claim_ev
                if e.get("type") == "github.claim_checked" and e.get("status") == "closed"
            }
            for prior_sid in prior_claims:
                p_ckey = claim_key(pr, int(prior_sid))
                if f"{p_ckey}:closed" not in closed_fps:
                    # A merged PR cannot be reopened and post-merge activity
                    # cannot close an uncorrected claim (§2, §4); finalize it.
                    settled_out.add(p_ckey)
    events = [*state_ev, *ci_ev, *reviews, *claim_ev]
    events.sort(key=_event_sort_key)
    return events, untrusted, claim_records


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
    "timelines_failed",
    "claim_reads_failed",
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
    timeline_reader: TimelineReader | None = None,
    claim_store: ClaimStore | None = None,
    timeline_hours: int = MAX_TIMELINE_HOURS,
    ignore_timeline_unavailable: bool = False,
    claim_window: timedelta = DEFAULT_CLAIM_WINDOW,
    claim_pattern: re.Pattern[str] = DEFAULT_CLAIM_PATTERN,
    correction_pattern: re.Pattern[str] = DEFAULT_CORRECTION_PATTERN,
    now: datetime | None = None,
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
    cycle_now = now if now is not None else datetime.now(timezone.utc)
    this_cycle: set[str] = set()
    persisted_this_cycle: set[str] = set()
    claims_state: ClaimStore = claim_store if claim_store is not None else MemoryClaimStore()
    checkins_cache: dict[str, list[dict] | None] = {}
    timeline_offline = False

    def _agent_checkins(subject_uuid: str) -> tuple[list[dict] | None, bool]:
        """Return ``(checkins, ok)``. ``(None, True)`` means timeline disabled/offline."""
        nonlocal timeline_offline
        if timeline_reader is None or timeline_offline:
            return None, True
        if subject_uuid in checkins_cache:
            cached = checkins_cache[subject_uuid]
            return cached, cached is not None
        try:
            rows = timeline_reader.checkins(subject_uuid, hours=timeline_hours)
        except TimelineUnavailableError:
            if ignore_timeline_unavailable:
                timeline_offline = True
                return None, True
            checkins_cache[subject_uuid] = None
            counts["timelines_failed"] += 1
            return None, False
        except TimelineError:
            checkins_cache[subject_uuid] = None
            counts["timelines_failed"] += 1
            return None, False
        checkins_cache[subject_uuid] = rows
        return rows, True

    try:
        repo_pulls: list[tuple[str, list[dict]]] = []
        prs_by_agent: dict[str, list[dict[str, Any]]] = {}
        seen_agent_pr_keys: set[tuple[str, str, int]] = set()
        malformed_pr_entries: list[tuple[str, int | None]] = []
        for repo in repos:
            try:
                pulls = reader.pulls(repo, since)
            except GitHubError:
                counts["repos_failed"] += 1
                continue
            repo_pulls.append((repo, pulls))
            # Pre-scan trusted signed PRs per agent across ALL polled repositories
            # so check-ins are never guessed across concurrently active PRs.
            for candidate_pr in pulls:
                try:
                    cand_uuid = agent_uuid_from_body_html(candidate_pr["body_html"])
                    if cand_uuid is None or not trusted_pr_author(candidate_pr, trusted_apps):
                        continue
                    summary = pr_summary_for_scoping(repo, candidate_pr)
                    dedup_key = (cand_uuid, repo.lower(), int(summary["pr"]))
                    if dedup_key not in seen_agent_pr_keys:
                        seen_agent_pr_keys.add(dedup_key)
                        prs_by_agent.setdefault(cand_uuid, []).append(summary)
                except _PR_ERRORS:
                    bad_num = (
                        candidate_pr.get("number")
                        if isinstance(candidate_pr, Mapping)
                        and type(candidate_pr.get("number")) is int
                        else None
                    )
                    malformed_pr_entries.append((repo.lower(), bad_num))
                    continue

        for repo, pulls in repo_pulls:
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
                    rid = repo_key(pr)
                    pr_number = int(pr["number"])
                    prior_claims = claims_state.open_claims_for_pr(rid, pr_number)
                    agent_rows, timeline_ok = _agent_checkins(agent_uuid)
                    extra_by_agent: dict[str, list[dict]] = {}
                    extra_prs_by_agent: dict[str, list[dict[str, Any]]] = {}
                    for saved in prior_claims.values():
                        saved_subj = saved.get("agent_uuid")
                        if isinstance(saved_subj, str) and saved_subj and saved_subj != agent_uuid:
                            subj_rows, subj_ok = _agent_checkins(saved_subj)
                            timeline_ok = timeline_ok and subj_ok
                            if subj_rows is not None:
                                extra_by_agent[saved_subj] = subj_rows
                                extra_prs_by_agent[saved_subj] = prs_by_agent.get(saved_subj, [])
                    agent_pr_list = prs_by_agent.get(agent_uuid, [])
                    other_prs = {
                        int(p["pr"])
                        for p in agent_pr_list
                        if not (str(p["repo"]).lower() == repo.lower() and int(p["pr"]) == pr_number)
                    }
                    settled_this_pr: set[str] = set()

                    def _count_claim_read_error() -> None:
                        counts["claim_reads_failed"] += 1

                    events, untrusted, claim_records = collect_pr_events(
                        reader,
                        repo,
                        pr,
                        agent_uuid,
                        trusted_apps=trusted_apps,
                        skipped_checks=skipped_checks,
                        seen=seen,
                        checkins=agent_rows if timeline_ok else None,
                        prior_claims=prior_claims if (timeline_ok and (timeline_reader is not None or prior_claims)) else None,
                        other_agent_prs=other_prs,
                        agent_prs=agent_pr_list,
                        extra_checkins_by_agent=extra_by_agent or None,
                        extra_agent_prs=extra_prs_by_agent or None,
                        peer_prs_complete=(
                            counts["repos_failed"] == 0 and not malformed_pr_entries
                        ),
                        pr_number_unique=(
                            counts["repos_failed"] == 0
                            and not any(
                                m_repo != repo.lower() and (m_num is None or m_num == pr_number)
                                for m_repo, m_num in malformed_pr_entries
                            )
                        ),
                        settled_claim=claims_state.has_settled_claim,
                        settled_out=settled_this_pr,
                        on_claim_read_error=_count_claim_read_error,
                        now=cycle_now,
                        claim_window=claim_window,
                        claim_pattern=claim_pattern,
                        correction_pattern=correction_pattern,
                    )
                except _PR_ERRORS:
                    counts["prs_failed"] += 1
                    continue
                counts["prs_read"] += 1
                counts["markers_untrusted"] += untrusted
                for settled_key in sorted(settled_this_pr):
                    claims_state.put_settled_claim(settled_key)
                    claims_state.drop_open_claim(settled_key)
                for event in events:
                    if event["type"] not in EVENT_TYPES:
                        raise AssertionError(f"unexpected event type {event['type']!r}")
                    fingerprint = event["fingerprint"]
                    if fingerprint in this_cycle or seen(fingerprint):
                        counts["events_known"] += 1
                        continue
                    if event["type"] == "github.claim_checked" and event.get("status") == "closed":
                        ckey = fingerprint.rsplit(":", 1)[0]
                        open_fp = f"{ckey}:open"
                        if (
                            open_fp not in persisted_this_cycle
                            and int(event["checkin_state_id"]) not in prior_claims
                        ):
                            # Never post ``:closed`` unless its ``:open`` was actually
                            # accepted and persisted (not rejected or unsent).
                            continue
                    this_cycle.add(fingerprint)
                    ticket = outcomes.before_event(event) if outcomes is not None else None
                    outcome = writer.write(event)
                    if outcomes is not None:
                        outcomes.after_event(ticket, outcome)
                    if outcome is True or outcome == "written":
                        if event["type"] == "github.claim_checked":
                            ckey = fingerprint.rsplit(":", 1)[0]
                            if event.get("status") == "open" and not seen(f"{ckey}:closed"):
                                rec = claim_records.get(ckey)
                                if rec is not None:
                                    claims_state.put_open_claim(
                                        ckey,
                                        str(rec["repo_id"]),
                                        int(event["pr"]),
                                        int(event["checkin_state_id"]),
                                        rec,
                                    )
                            elif event.get("status") == "closed":
                                claims_state.drop_open_claim(ckey)
                        mark(fingerprint, event["type"])
                        persisted_this_cycle.add(fingerprint)
                        counts["events_new"] += 1
                    elif outcome == "duplicate":
                        if event["type"] == "github.claim_checked":
                            ckey = fingerprint.rsplit(":", 1)[0]
                            if event.get("status") == "open" and not seen(f"{ckey}:closed"):
                                rec = claim_records.get(ckey)
                                if rec is not None:
                                    claims_state.put_open_claim(
                                        ckey,
                                        str(rec["repo_id"]),
                                        int(event["pr"]),
                                        int(event["checkin_state_id"]),
                                        rec,
                                    )
                            elif event.get("status") == "closed":
                                claims_state.drop_open_claim(ckey)
                        mark(fingerprint, event["type"])
                        persisted_this_cycle.add(fingerprint)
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
                        if event["type"] == "github.claim_checked" and event.get("status") == "closed":
                            claims_state.drop_open_claim(fingerprint.rsplit(":", 1)[0])
                    else:
                        counts["writes_failed"] += 1
                if prior_claims:
                    for prior_sid, prior_rec in prior_claims.items():
                        ckey = claim_key(pr, int(prior_sid))
                        updated_rec = claim_records.get(ckey)
                        if (
                            updated_rec is not None
                            and not seen(f"{ckey}:closed")
                            and ckey not in settled_this_pr
                            and not claims_state.has_settled_claim(ckey)
                            and (
                                updated_rec.get("failing_slots") != prior_rec.get("failing_slots")
                                or updated_rec.get("observed_queued_checks")
                                != prior_rec.get("observed_queued_checks")
                            )
                        ):
                            claims_state.put_open_claim(
                                ckey,
                                str(updated_rec["repo_id"]),
                                int(pr["number"]),
                                int(prior_sid),
                                updated_rec,
                            )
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
    parser.add_argument(
        "--check-claims",
        action="store_true",
        help="also read agent check-ins from /v1/timeline and post github.claim_checked events "
        "(stage 2); off by default. Needs a credential that may read /v1/timeline wherever the "
        "server asks for one (docs/proposals/active/github-outcome-observer-v0.md section 6c)",
    )
    parser.add_argument(
        "--claim-window-minutes",
        type=int,
        default=None,
        help="pairing window in minutes between an agent check-in claim and the next PR CI result "
        f"(default: GITHUB_OBSERVER_CLAIM_WINDOW_MINUTES or {DEFAULT_CLAIM_WINDOW_MINUTES})",
    )
    parser.add_argument(
        "--claim-pattern",
        default=None,
        help="custom regex matching success-claim check-in excerpts "
        "(default: GITHUB_OBSERVER_CLAIM_PATTERN or built-in telemetry pattern)",
    )
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    explicit_unitares_url = any(
        arg == "--unitares-url" or arg.startswith("--unitares-url=") for arg in raw_argv
    ) or bool(os.environ.get("UNITARES_URL"))
    args = parser.parse_args(raw_argv)

    for repo in args.repo:
        if not _REPO_RE.match(repo):
            parser.error(f"--repo must be OWNER/NAME, got {repo!r}")
    if args.since_days < 1:
        parser.error("--since-days must be at least 1")

    raw_window_min = args.claim_window_minutes
    if raw_window_min is None:
        env_win = os.environ.get("GITHUB_OBSERVER_CLAIM_WINDOW_MINUTES", "").strip()
        if env_win:
            try:
                raw_window_min = int(env_win)
            except ValueError:
                parser.error(f"GITHUB_OBSERVER_CLAIM_WINDOW_MINUTES must be an integer, got {env_win!r}")
        else:
            raw_window_min = DEFAULT_CLAIM_WINDOW_MINUTES
    if raw_window_min < 1:
        parser.error("--claim-window-minutes must be at least 1")
    claim_window = timedelta(minutes=raw_window_min)

    raw_pattern = (
        args.claim_pattern
        if args.claim_pattern is not None
        else os.environ.get("GITHUB_OBSERVER_CLAIM_PATTERN")
    )
    if raw_pattern is not None and raw_pattern != "":
        try:
            claim_pattern = re.compile(raw_pattern, re.IGNORECASE)
        except re.error as exc:
            parser.error(f"--claim-pattern invalid regex: {exc}")
    else:
        claim_pattern = DEFAULT_CLAIM_PATTERN

    unitares_url = ""
    timeline_url_valid = False
    try:
        unitares_url = _validate_http_url(args.unitares_url)
        timeline_url_valid = True
    except ValueError as exc:
        if not args.dry_run:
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
    claim_store: ClaimStore | None = None
    try:
        if args.dry_run:
            known = read_only_fingerprints(state_path)
            seen_fn = known.__contains__
            mark_fn = lambda fingerprint, event_type: None
            writer: Writer = DryRunWriter(sys.stdout)
            if args.check_claims:
                claim_store = MemoryClaimStore(
                    read_only_open_claims(state_path),
                    read_only_settled_claims(state_path),
                )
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
            if args.check_claims:
                claim_store = store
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
    timeline_reader: TimelineReader | None = (
        UnitaresTimelineReader(unitares_url) if args.check_claims and timeline_url_valid else None
    )
    timeline_hours = max(1, min(MAX_TIMELINE_HOURS, args.since_days * 24))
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
            timeline_reader=timeline_reader,
            claim_store=claim_store,
            timeline_hours=timeline_hours,
            ignore_timeline_unavailable=bool(args.dry_run and not explicit_unitares_url),
            claim_window=claim_window,
            claim_pattern=claim_pattern,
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
        or counts["timelines_failed"]
        or counts["claim_reads_failed"]
        or counts["writes_failed"]
        or counts["outcomes_failed"]
        or counts["outcomes_rejected"]
        or counts["outcomes_ambiguous"]
        or counts["events_unknown_agent"]
        or counts["events_untrusted_author"]
        or counts["events_future"]
    ) else 0
