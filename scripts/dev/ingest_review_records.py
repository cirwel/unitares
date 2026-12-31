#!/usr/bin/env python3
"""Carry review-gate records and their dispositions into the UNITARES knowledge graph.

WHAT THIS IS
    An operator-side producer, the sibling of ``ingest_ci_findings.py``. It
    reads the review records ``scripts/dev/review_gate.py`` posts on pull
    requests (the ``unitares-review v1`` marker comment) together with the
    disposition record that answers each one, and stores each closed pull
    request's review history as one knowledge-graph observation: every round,
    its reviewer and verdict, and for each finding the author's disposition of
    it (accepted, rebutted, unclassified, superseded or undisposed), with the
    disposition text retained as bounded, whitespace-normalized excerpts.

THE LEVER IT REPAIRS
    A review record is a claim (a reviewer says this diff has defects), and its
    disposition is what became of the claim (the author fixed it, or argued it
    was not a defect). Both live only in GitHub comments, so reconstructing
    what a review found and what happened to it means re-scraping pull
    requests. That is how the 2026-09-26 reviewer comparison had to be built.
    This producer puts the pair into the record, where a successor can search
    it.

WHAT THE DISPOSITIONS ARE, AND ARE NOT
    A disposition is written by the pull request's authoring agent through
    ``review.sh dispose``. It is that agent's own account of a finding against
    its own work: **self-attested**, not exogenous. This producer therefore
    writes knowledge-graph observations only. It never calls ``outcome_event``,
    so nothing it writes reaches ``audit.outcome_events``, the anchor tiers in
    ``src/grounding/outcome_anchors.py``, calibration, or the registered EISV
    outcome-grounding read
    (``docs/proposals/registered/eisv-outcome-grounding-stop-rule-v0.md``).
    Every stored entry says so in its details. Promoting any of it into an
    outcome label would need an independent verifier; it is not a new label
    channel as it stands.

IDENTITY
    The review gate records a reviewer *name* (``codex``, ``claude``,
    ``antigravity``, a subagent label) and GitHub records the pull request's
    author login. Neither is a UNITARES identity, and this producer does not
    infer one: both are stored as text, and the entry states that no agent
    identity was inferred. The producer never onboards: pass the importing driver's
    bound session with ``--client-session-id`` and every write is attributed
    to that identity. A bearer configures transport access, not attribution.
    On a deployment with the strict write
    gate armed, an unbound write is refused and the refusal ends the run.

WHICH RECORDS
    One entry per pull request, written once the pull request is merged or
    closed. This is a versioned snapshot: later comments or edits cause an
    explicit reconciliation error, not a duplicate or silent overwrite.
    Open pull requests are skipped. CLEAN and FAILED rounds stay in the history, because a clean
    verdict is also a claim a later defect can contradict. Native Codex
    reviews (inline review threads) are not read by this version.

    One entry per pull request rather than per record keeps the graph's volume
    to what a successor would search for: a dry run over 30 merged pull
    requests on 2026-09-26 found 115 FINDINGS records, most of them earlier
    rounds of the same change that were superseded rather than disposed.

    Every stored entry is closed with ``status='resolved'`` right after the
    store: it is a historical record, not open work, and must not reappear in
    sweeps for unfinished entries. Closing is an update, not a status on the
    store, because only the update stamps ``resolved_at`` and the lifecycle's
    30-day move to archived keys on it. The producer reads the entry back and
    fails if the server did not keep that status. A rerun with the same
    snapshot repairs an interrupted store/resolve sequence. Run one importer
    per repository at a time: search-before-store is not an atomic lock.

WHY IT FAILS LOUD
    Same contract as ``ingest_ci_findings.py``, whose REST envelope, refusal
    checks and search-row handling are imported rather than copied: a gh
    failure, a transport error, a tool-level refusal inside an HTTP 200, an
    identity refusal, an unrecognized search shape, a store with no
    ``discovery_id``, or a status the server did not keep all end the run
    non-zero after printing the tally.

USAGE
    python3 scripts/dev/ingest_review_records.py [--repo owner/name]
        [--state merged|open|closed|all] [--limit N] [--pr N ...]
        [--client-session-id ID] [--rest-url URL] [--timeout S]
        [--dry-run | --apply]

    Dry run is the default. ``--apply`` is required to store. ``--limit`` is
    a window (the N most recent pull requests), not a truncation guard.

ENVIRONMENT
    GITHUB_REPOSITORY          default for --repo
    GOV_REST_URL               default for --rest-url
    UNITARES_CLIENT_SESSION_ID default for --client-session-id
    UNITARES_MCP_BEARER_TOKEN  bearer token, sent only when set

Reads GitHub through the ``gh`` CLI only; no metered model API on any path.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import ingest_ci_findings as ci  # noqa: E402  (sibling module, same directory)
import review_gate as gate  # noqa: E402

PRODUCER_NAME = "scripts/dev/ingest_review_records.py"
IngestError = ci.IngestError

DEFAULT_PR_LIMIT = 50
PR_JSON_FIELDS = "number,title,url,state,author,mergedAt,closedAt"

STORE_DISCOVERY_TYPE = "observation"
# Low on purpose: a record of a review is not an impact claim, and the
# producer has no standing to grade the findings it carries.
STORE_SEVERITY = "low"
STORE_STATUS = "resolved"
RESOLUTION_NOTE = (
    "Historical record: the review history of PR #{number}, ingested after the "
    "pull request closed. Nothing here is open work."
)
CLIENT_SESSION_ENV = "UNITARES_CLIENT_SESSION_ID"

RECORD_MARKER_NAME = "review-record"
STATIC_TAGS = ("review-record", "review-gate", "github", "historical-import", "review-history-v1")
SEARCH_LIMIT = 50
MAX_FINDINGS_PER_ROUND = 100
MAX_REVIEW_TEXT_CHARS = 3000
MAX_DISPOSITION_CHARS = 400
MAX_SUMMARY_CHARS = ci.MAX_SUMMARY_CHARS
# Well under the server's MAX_DETAILS_LEN (64 KiB); the round list always fits,
# the quoted review texts are what gets trimmed.
MAX_DETAILS_CHARS = 48_000

# The heading `review.sh dispose` writes, naming the record it answers
# (review_gate.post_record; the native form is review_gate._NATIVE_DISPOSITION_RE).
_DISPOSITION_HEADING_RE = re.compile(r"dispositions for FINDINGS\((\d+)\) — (\S+)")
# Match the gate's numbered dispositions (1., 1), 1:, optional #),
# retaining the prototype's support for bold numbering too.
_ITEM_RE = re.compile(r"^\s*\**#?(\d+)[.):]\**(?:\s+(.*))?$")
_SEVERITY_PREFIX_RE = re.compile(r"^\s*\[P[0-3]\]\s*", re.IGNORECASE)
_ACCEPT_RE = re.compile(
    r"^(?:fixed|accepted|accept|confirmed|agreed)\b|^deferred\s+\(accepted\)",
    re.IGNORECASE,
)
_REBUT_RE = re.compile(r"^rebut(?:ted|tal)?\b", re.IGNORECASE)

DISPOSITION_PROVENANCE = (
    "self-attested: written by the pull request's authoring agent through "
    "review.sh dispose. Not exogenous, not an outcome_event, not a label for "
    "the registered EISV outcome-grounding read."
)


# --- GitHub side ------------------------------------------------------------


def _gh(argv: list[str], what: str, repo: str) -> str:
    runner = shutil.which("unitares-github")
    if runner:
        argv = [runner, "--repo", repo, "--read-only", "--", *argv]
    elif not (os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")):
        raise IngestError("GitHub access needs unitares-github or an explicitly provisioned "
                          "GH_TOKEN/GITHUB_TOKEN; refusing the ambient human login")
    try:
        proc = subprocess.run(
            argv, check=True, capture_output=True, text=True,
            timeout=ci.GH_TIMEOUT_SECONDS,
        )
    except FileNotFoundError as exc:
        raise IngestError("gh CLI not found on PATH — this producer reads GitHub through gh") from exc
    except subprocess.TimeoutExpired as exc:
        raise IngestError(f"{what} timed out after {ci.GH_TIMEOUT_SECONDS}s") from exc
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or "").strip() or "no output"
        raise IngestError(f"{what} failed (exit {exc.returncode}): {detail}") from exc
    return proc.stdout or ""


def gh_pulls(repo: str, state: str, limit: int) -> list[dict]:
    out = _gh(
        ["gh", "pr", "list", "-R", repo, "--state", state,
         "--json", PR_JSON_FIELDS, "--limit", str(limit)],
        "gh pr list", repo,
    )
    try:
        pulls = json.loads(out or "[]")
    except json.JSONDecodeError as exc:
        raise IngestError(f"gh pr list returned non-JSON output: {out[:200]!r}") from exc
    if not isinstance(pulls, list):
        raise IngestError("gh pr list did not return a JSON array")
    return [pull for pull in pulls if isinstance(pull, dict)]


def gh_pull(repo: str, number: int) -> dict:
    out = _gh(
        ["gh", "pr", "view", str(number), "-R", repo, "--json", PR_JSON_FIELDS],
        f"gh pr view {number}", repo,
    )
    try:
        pull = json.loads(out)
    except json.JSONDecodeError as exc:
        raise IngestError(f"gh pr view {number} returned non-JSON output") from exc
    if not isinstance(pull, dict):
        raise IngestError(f"gh pr view {number} did not return a JSON object")
    return pull


def gh_comments(repo: str, number: int) -> list[dict]:
    """Every issue comment on the pull request, oldest first, one per line."""
    out = _gh(
        ["gh", "api", f"repos/{repo}/issues/{number}/comments", "--paginate",
         "--jq", ".[] | @json"],
        f"gh api comments for #{number}", repo,
    )
    comments = []
    for line in out.splitlines():
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError as exc:
            raise IngestError(f"comment on #{number} was not JSON: {line[:120]!r}") from exc
        if isinstance(item, dict):
            comments.append(item)
    return comments


# --- records and dispositions ----------------------------------------------


def classify_disposition(text: str) -> str:
    """Read explicit leading labels; do not interpret free-form prose.

    After an optional severity prefix, recognize fixed/accepted/accept/
    confirmed/agreed, rebutted/rebuttal/rebut, or "deferred (accepted)".
    Everything else remains unclassified, including negative phrasings with
    an acceptance keyword later in the sentence. This is a format-reading
    aid, not a determination of what the author meant or what was verified.
    """
    lead = _SEVERITY_PREFIX_RE.sub("", (text or "").strip())
    if _REBUT_RE.match(lead):
        return "rebutted"
    if _ACCEPT_RE.match(lead):
        return "accepted"
    return "unclassified"


def parse_disposition_items(body: str, count: int) -> dict[int, str]:
    """Item number -> text for items 1..count, continuation lines joined."""
    items: dict[int, list[str]] = {}
    current: int | None = None
    for line in (body or "").splitlines():
        match = _ITEM_RE.match(line)
        if match and 1 <= int(match.group(1)) <= count and int(match.group(1)) not in items:
            current = int(match.group(1))
            items[current] = [(match.group(2) or "").strip()]
            continue
        if current is not None:
            if line.startswith(("---", "_Generated")):
                current = None
                continue
            if not line.strip():
                # The gate's \s+ allows text on a later line, including
                # after a blank line. End an excerpt only after text began.
                if any(items[current]):
                    current = None
                continue
            items[current].append(line.strip())
    return {k: " ".join(v).strip() for k, v in items.items()}


def trusted(comment: dict) -> bool:
    return gate.trusted_review_comment(comment)


def review_records(comments: list[dict]) -> list[dict]:
    """Pair each FINDINGS/CLEAN/FAILED record with the disposition answering it.

    Only trusted comments count, as in the gate itself. A disposition answers
    a record when it carries the same diff key and its heading cites that
    record's comment URL.
    """
    parsed = []
    for comment in comments:
        if not trusted(comment):
            continue
        record = gate.parse_record(comment.get("body") or "")
        if record is None:
            continue
        if record.verdict not in {"CLEAN", "FINDINGS", "FAILED"} or not (
            0 <= record.findings <= MAX_FINDINGS_PER_ROUND
        ):
            raise IngestError("review marker has an invalid verdict or finding count")
        parsed.append((comment, record))

    dispositions: dict[tuple[str, str], tuple[dict, int]] = {}
    for comment, record in parsed:
        heading = _DISPOSITION_HEADING_RE.search(comment.get("body") or "")
        if heading:
            dispositions[(record.key, heading.group(2))] = (comment, int(heading.group(1)))

    out = []
    for comment, record in parsed:
        body = comment.get("body") or ""
        if _DISPOSITION_HEADING_RE.search(body):
            continue
        url = comment.get("html_url") or ""
        answer = dispositions.get((record.key, url))
        items: dict[int, str] = {}
        if answer is not None and answer[1] == record.findings:
            items = parse_disposition_items(answer[0].get("body") or "", record.findings)
        out.append({
            "record": record,
            "comment": comment,
            "disposition_comment": answer[0] if answer else None,
            "items": items,
        })
    return out


def history_marker(repo: str, pr: int) -> str:
    return f"{RECORD_MARKER_NAME}: {repo}#{pr}"


def source_fingerprint(pull: dict, entries: list[dict]) -> str:
    """Detect edits and late reviews; closed PR history is a snapshot, not final."""
    comments = []
    for entry in entries:
        for field in ("comment", "disposition_comment"):
            comment = entry[field]
            if comment is not None:
                item = {key: comment.get(key) for key in (
                    "id", "html_url", "created_at", "updated_at", "body",
                )}
                # Display names, avatars, App permissions and associations
                # are mutable surrounding metadata, not edits to the record.
                actor = comment.get("user") or {}
                app = comment.get("performed_via_github_app") or {}
                item["actor"] = {key: actor.get(key) for key in ("id", "type")}
                item["app_id"] = app.get("id")
                comments.append(item)
    metadata = {key: pull.get(key) for key in (
        "number", "title", "url", "state", "mergedAt", "closedAt",
    )}
    author = pull.get("author") or {}
    metadata["author_id"] = author.get("id") or author.get("login")
    payload = {"schema": 1, "pull": metadata, "comments": comments}
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def pr_tag(pr: int) -> str:
    return f"review-pr-{pr}"


def derive_tags(reviewers: list[str], pr: int) -> list[str]:
    tags = list(STATIC_TAGS)
    for reviewer in reviewers:
        reviewer_tag = ci.normalize_tag(f"reviewer-{reviewer}")
        if reviewer_tag and reviewer_tag not in ci._FORBIDDEN_TAGS and reviewer_tag not in tags:
            tags.append(reviewer_tag)
    tags.append(pr_tag(pr))
    return tags


def _pr_author(pull: dict) -> str:
    author = pull.get("author")
    if isinstance(author, dict):
        return str(author.get("login") or "unknown")
    return str(author or "unknown")


def superseded(entries: list[dict], index: int) -> bool:
    """A later round reviewed a different diff, so the author pushed a change
    after this round instead of disposing it. That is what the gate asks for
    when a finding is fixed, but a push is not proof that it fixed this one."""
    key = entries[index]["record"].key
    return any(later["record"].key != key and later["record"].verdict != "FAILED"
               for later in entries[index + 1:])


def finding_class(entries: list[dict], index: int, n: int) -> str:
    text = entries[index]["items"].get(n)
    if text:
        return classify_disposition(text)
    return "superseded" if superseded(entries, index) else "undisposed"


def disposition_tally(entries: list[dict]) -> dict[str, int]:
    tally = {"accepted": 0, "rebutted": 0, "unclassified": 0, "superseded": 0, "undisposed": 0}
    for index, entry in enumerate(entries):
        if entry["record"].verdict != "FINDINGS":
            continue
        for n in range(1, entry["record"].findings + 1):
            tally[finding_class(entries, index, n)] += 1
    return tally


def reviewers_of(entries: list[dict]) -> list[str]:
    seen: list[str] = []
    for entry in entries:
        if entry["record"].reviewer not in seen:
            seen.append(entry["record"].reviewer)
    return seen


def build_summary(pull: dict, entries: list[dict]) -> str:
    names = dict.fromkeys(e["record"].display_reviewer() for e in entries)
    t = disposition_tally(entries)
    findings = sum(t.values())
    title = f"Review history PR #{pull.get('number')}: {len(entries)} round(s)"
    tally = "no findings"
    if findings:
        tally = f"{findings} finding(s): " + ", ".join(f"{v} {k}" for k, v in t.items() if v)
    reviewers = ", ".join(names)
    summary = f"{title} ({reviewers}), {tally}"
    # Preserve the tally when long identifiers overflow. Details retain every full ID.
    if len(summary) > MAX_SUMMARY_CHARS:
        summary = f"{title}, {tally} · {reviewers}"
    if len(summary) > MAX_SUMMARY_CHARS:
        summary = summary[: MAX_SUMMARY_CHARS - 3].rstrip() + "..."
    return summary


def _trim(text: str, bound: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= bound else text[:bound].rstrip() + " …[trimmed]"


def _round_lines(entries: list[dict], position: int) -> list[str]:
    entry = entries[position]
    index = position + 1
    record = entry["record"]
    comment = entry["comment"]
    answer = entry["disposition_comment"]
    verdict = f"FINDINGS({record.findings})" if record.verdict == "FINDINGS" else record.verdict
    if label := record.muse_label():
        verdict += f" · {label}"
    lines = [
        f"round {index}: {verdict} · reviewer {record.reviewer} · diff-key {record.key[:12]}",
        f"  review-comment: {comment.get('html_url') or '(none)'} at {comment.get('created_at') or 'unknown'}",
        f"  trust-at-import: association={comment.get('author_association') or 'unknown'}; "
        f"github-app={(comment.get('performed_via_github_app') or {}).get('id', 'none')}; "
        f"actor={(comment.get('user') or {}).get('id', 'unknown')}",
        f"  source-model: {record.model or 'unavailable'}; "
        f"head={record.head or 'unavailable'}; scope={record.scope}",
    ]
    if record.verdict == "FINDINGS":
        lines.append(
            "  dispositions-comment: "
            + (f"{answer.get('html_url')} at {answer.get('created_at')}" if answer else "(none recorded)")
        )
        for n in range(1, record.findings + 1):
            text = entry["items"].get(n)
            cls = finding_class(entries, position, n)
            if text:
                lines.append(f"  {n}. [{cls}] {_trim(text, MAX_DISPOSITION_CHARS)}")
            elif cls == "superseded":
                lines.append(f"  {n}. [superseded] no disposition; a later round reviewed a newer diff")
            else:
                lines.append(f"  {n}. [undisposed] no disposition recorded, and no later diff was reviewed")
    return lines


def build_details(repo: str, pull: dict, entries: list[dict]) -> str:
    head = [
        history_marker(repo, pull.get("number")),
        f"source-fingerprint: {source_fingerprint(pull, entries)}",
        f"imported-at: {datetime.now(timezone.utc).isoformat()}",
        f"github-pr: #{pull.get('number')} {pull.get('url') or ''}".rstrip(),
        f"github-title: {(pull.get('title') or '').strip() or '(untitled)'}",
        f"pr-state: {pull.get('state') or 'unknown'}",
        f"pr-author-github-login: {_pr_author(pull)}",
        "agent-identity: not inferred — the importer owns this observation; "
        "source names and signatures do not bind the original agents",
        "trust-policy: review_gate.trusted_review_comment as configured at import time; "
        "not a reconstruction of authorization at the original event time",
        f"pr-closed-at: {pull.get('closedAt') or pull.get('mergedAt') or 'unknown'}; "
        "closed PRs can receive later comments; this is a bounded snapshot",
        f"disposition-provenance: {DISPOSITION_PROVENANCE}",
        "disposition class: an explicit leading label (accepted/rebutted), otherwise unclassified; "
        "text is a bounded, whitespace-normalized excerpt; "
        "superseded = no disposition but a later round reviewed a newer diff (a push, not proof of a fix)",
        f"ingested-by: {PRODUCER_NAME}",
        "",
    ]
    rounds: list[str] = []
    for position in range(len(entries)):
        rounds += _round_lines(entries, position)
    texts = ["", f"--- review texts (each trimmed to {MAX_REVIEW_TEXT_CHARS} chars; the comment URLs are the full record) ---"]
    for index, entry in enumerate(entries, 1):
        if entry["record"].verdict == "FINDINGS":
            texts += [f"[round {index}]", _trim(entry["comment"].get("body") or "", MAX_REVIEW_TEXT_CHARS)]
    details = "\n".join(head + rounds)
    budget = MAX_DETAILS_CHARS - len(details)
    if budget < 100:
        raise IngestError("review round metadata exceeds the details bound; nothing stored")
    rest = "\n".join(texts)
    if len(rest) > budget:
        rest = rest[: max(budget - 60, 0)].rstrip() + "\n…[review texts trimmed at the details bound]"
    return details + "\n" + rest


def build_store_arguments(repo: str, pull: dict, entries: list[dict]) -> dict:
    return {
        "action": "store",
        "discovery_type": STORE_DISCOVERY_TYPE,
        "severity": STORE_SEVERITY,
        "summary": build_summary(pull, entries),
        "details": build_details(repo, pull, entries),
        "tags": derive_tags(reviewers_of(entries), pull.get("number")),
    }


# --- governance side --------------------------------------------------------


def existing_record(args: argparse.Namespace, pull: dict, entries: list[dict]) -> dict | None:
    """Search before write: is this pull request's history already stored?

    One exact tag probe. The marker line in the details is the identity of an
    entry, so a row that only shares the tag (a note someone else tagged with
    the pull request) never suppresses a store.
    """
    pr = pull["number"]
    result = _call(args, {
        "action": "search", "tags": [pr_tag(pr)], "include_archived": True,
        "include_cold": True, "include_details": True, "limit": SEARCH_LIMIT,
        "response_mode": "full",
    })
    marker = re.compile(rf"^{re.escape(history_marker(args.repo, pr))}$", re.M)
    rows = ci._search_rows(result)
    if len(rows) >= SEARCH_LIMIT or result.get("count", 0) > len(rows):
        raise IngestError(f"history search for PR #{pr} may be truncated; refusing a duplicate write")
    matches = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        for field in ci.FINGERPRINT_TEXT_FIELDS:
            text = row.get(field)
            if isinstance(text, str) and marker.search(text):
                matches.append(row)
                break
    if len(matches) > 1:
        raise IngestError(f"multiple history records for PR #{pr}; reconcile them explicitly")
    if not matches:
        return None
    row = matches[0]
    if f"source-fingerprint: {source_fingerprint(pull, entries)}" not in (row.get("details") or ""):
        raise IngestError(f"stored history for PR #{pr} differs from this snapshot; reconcile it explicitly")
    return row


def _call(args: argparse.Namespace, arguments: dict) -> dict:
    if args.client_session_id:
        arguments = {**arguments, "client_session_id": args.client_session_id}
    return ci.rest_call(args.rest_url, ci.KNOWLEDGE_TOOL, arguments, args.timeout)


def resolve_record(args: argparse.Namespace, number: int, discovery_id: str) -> None:
    """Complete or repair the write-then-resolve lifecycle without a second store.

    Closing is a separate update rather than a ``status`` on the store: only
    ``knowledge(action='update')`` stamps ``resolved_at``, and the lifecycle's
    resolved -> archived move keys on it, so an entry stored already resolved
    would never archive (verified against the deployed handler, 2026-09-26).
    """
    _call(args, {
        "action": "update", "discovery_id": discovery_id, "status": STORE_STATUS,
        "resolution_notes": RESOLUTION_NOTE.format(number=number),
    })
    readback = _call(args, {"action": "get", "discovery_id": discovery_id, "response_mode": "full"})
    stored = readback.get("discovery") if isinstance(readback.get("discovery"), dict) else readback
    status = stored.get("status") if isinstance(stored, dict) else None
    if status != STORE_STATUS:
        raise IngestError(
            f"stored {discovery_id} for PR #{number} but the server reports "
            f"status={status!r}, not {STORE_STATUS!r}, so the entry would read as "
            f"open work. Close it with knowledge(action='update', "
            f"discovery_id='{discovery_id}', status='{STORE_STATUS}')"
        )


def store_one(args: argparse.Namespace, pull: dict, entries: list[dict]) -> str:
    result = _call(args, build_store_arguments(args.repo, pull, entries))
    discovery_id = ci.row_discovery_id(result)
    if not discovery_id:
        raise IngestError(f"knowledge store returned no discovery_id for PR #{pull['number']}")
    resolve_record(args, pull["number"], discovery_id)
    return discovery_id


# --- run --------------------------------------------------------------------


def _run(args: argparse.Namespace) -> int:
    if args.pr:
        pulls = [gh_pull(args.repo, n) for n in args.pr]
    else:
        pulls = gh_pulls(args.repo, args.state, args.limit)
    mode = "APPLY (writing)" if args.apply else "DRY RUN (writing nothing)"
    print(f"{PRODUCER_NAME}: {mode}")
    print(f"{len(pulls)} pull request(s) from {args.repo}")

    counts = {"stored": 0, "would-store": 0, "already-recorded": 0,
              "repaired": 0, "would-repair": 0, "skipped-open": 0, "no-reviews": 0}
    examined = 0
    try:
        for pull in pulls:
            number = pull.get("number")
            if str(pull.get("state") or "").upper() == "OPEN":
                # Its history is not final: a later round or disposition would
                # have to amend a stored entry. It is stored once it closes.
                counts["skipped-open"] += 1
                examined += 1
                print(f"  skipped-open       #{number} — history not final until the PR closes")
                continue
            if str(pull.get("state") or "").upper() not in {"MERGED", "CLOSED"}:
                raise IngestError(f"PR #{number} has an unknown state; refusing to import")
            entries = review_records(gh_comments(args.repo, number))
            if not entries:
                counts["no-reviews"] += 1
                examined += 1
                continue
            # Dry runs validate the same payload bounds as --apply.
            build_store_arguments(args.repo, pull, entries)
            t = disposition_tally(entries)
            breakdown = ", ".join(f"{v} {k}" for k, v in t.items() if v) or "no findings"
            label = f"#{number} {len(entries)} round(s), {sum(t.values())} finding(s) ({breakdown})"
            existing = existing_record(args, pull, entries)
            if existing and existing.get("status") not in {"resolved", "archived", "cold"}:
                if existing.get("status") != "open":
                    raise IngestError(f"history for PR #{number} has a changed lifecycle; reconcile explicitly")
                discovery_id = ci.row_discovery_id(existing)
                if not discovery_id:
                    raise IngestError(f"existing history for PR #{number} has no discovery id")
                if args.apply:
                    resolve_record(args, number, discovery_id)
                    counts["repaired"] += 1
                    print(f"  repaired           {label}")
                else:
                    counts["would-repair"] += 1
                    print(f"  would-repair       {label}")
            elif existing:
                counts["already-recorded"] += 1
                print(f"  already-recorded   {label}")
            elif not args.apply:
                counts["would-store"] += 1
                print(f"  would-store        {label}")
            else:
                discovery_id = store_one(args, pull, entries)
                counts["stored"] += 1
                print(f"  storing            {label} -> {discovery_id}")
            examined += 1
    except IngestError as exc:
        raise IngestError(
            f"{exc} — stopped after storing {counts['stored']} history(ies); "
            f"{len(pulls) - examined} pull request(s) not examined"
        ) from exc
    finally:
        print("tally: " + " ".join(f"{k}={v}" for k, v in counts.items()))

    if counts["would-store"]:
        print(f"note: re-run with --apply to write the {counts['would-store']} pending history(ies).")
    return 0


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Carry review-gate records and dispositions into the UNITARES knowledge graph.",
    )
    parser.add_argument("--repo", default=os.environ.get(ci.REPO_ENV),
                        required=not os.environ.get(ci.REPO_ENV),
                        help=f"owner/name (or env {ci.REPO_ENV})")
    parser.add_argument("--state", choices=("merged", "open", "closed", "all"), default="merged",
                        help="pull request state to read (default: merged)")
    parser.add_argument("--limit", type=int, default=DEFAULT_PR_LIMIT,
                        help=f"the N most recent pull requests to read (default: {DEFAULT_PR_LIMIT})")
    parser.add_argument("--pr", type=int, action="append",
                        help="read this pull request only (repeatable; overrides --state/--limit)")
    parser.add_argument("--rest-url", default=os.environ.get(ci.REST_URL_ENV) or ci.DEFAULT_REST_URL,
                        help=f"governance REST endpoint (env {ci.REST_URL_ENV})")
    parser.add_argument("--client-session-id", default=os.environ.get(CLIENT_SESSION_ENV) or None,
                        help=f"bound session to attribute writes to (env {CLIENT_SESSION_ENV}); "
                             "required for --apply")
    parser.add_argument("--timeout", type=float, default=ci.DEFAULT_TIMEOUT_SECONDS,
                        help="per-request timeout in seconds")
    parser.add_argument("--apply", action="store_true", help="actually store (default is a dry run)")
    parser.add_argument("--dry-run", action="store_true", help="explicitly request the default")
    args = parser.parse_args(argv)
    if args.apply and args.dry_run:
        parser.error("--apply and --dry-run are mutually exclusive")
    if args.apply and not (args.client_session_id or "").strip():
        parser.error("--apply requires --client-session-id (or UNITARES_CLIENT_SESSION_ID)")
    if not ci.REPO_RE.match(args.repo or ""):
        parser.error(f"--repo must be owner/name, got {args.repo!r}")
    if args.limit < 1:
        parser.error("--limit must be at least 1")
    if args.timeout <= 0:
        parser.error("--timeout must be positive")
    return args


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        return _run(args)
    except IngestError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
