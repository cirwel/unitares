#!/usr/bin/env python3
"""Advisory task completion check over records UNITARES already keeps.

Prototype. A task declares its required checks up front. Each check is closed
by evidence that agents already write: a check-in's ``recent_tool_results``
item, a knowledge-graph finding, or a governed review (dialectic) session. When
the agent claims the task is done, every required check is evaluated against
the evidence recorded up to that moment, and any check still open gets a
targeted recheck naming only that check and what would close it.

The check is advisory. It never blocks, pauses or grades: it returns a report.
Evidence strength comes from ``src.outcome_corroboration``, so a cited source
that no tool observed grades as a claim, and a check that requires a tool
observation stays open on a citation alone. A tool observation is itself the
agent's description of a tool call (see ``SERVER_SET_TOOL_TRIGGERS`` in that
module): it shows what the agent ran and reported, not that the result is
right.

Binding: a record names the check it is evidence for with the token
``[check:<id>]`` in a tool result's summary or a review's topic, or with the
tag ``check:<id>`` on a finding. ``ToolResultEvidence`` forbids extra fields,
so the summary carries the token rather than a new key.

The synthetic fixture compares this check with a plain checklist, where the
agent ticks the same items itself (``[x] C1`` lines in its done check-in).
It is mechanism validation on seeded misses, not a measured miss rate.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sys
from typing import Any, Mapping, Sequence

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.outcome_corroboration import (  # noqa: E402
    GRADE_ORDER,
    assess_outcome_corroboration,
)

SCHEMA = "unitares.completion-check.v0"
RESULT_SCHEMA = "unitares.completion-check.result.v0"
DEFAULT_FIXTURE = ROOT / "tests/completion_check/synthetic-task-v0.json"

DONE_OUTCOMES = frozenset({"completed", "done", "succeeded"})
CHECK_TOKEN = re.compile(r"\[check:([A-Za-z0-9_.-]+)\]")
TICK_LINE = re.compile(r"^\s*[-*]?\s*\[(?P<mark>[ xX])\]\s*(?P<id>[A-Za-z0-9_.-]+)\b", re.M)

MET = "met"
OPEN = "open"
FAILING = "failing"
STALE = "stale"
CITED_ONLY = "cited_only"
OBJECTION_STANDS = "objection_stands"
VERDICT_PENDING = "verdict_pending"

_RANK = {grade: rank for rank, grade in enumerate(GRADE_ORDER)}


class CompletionCheckError(ValueError):
    """Raised when a fixture or contract is malformed."""


@dataclass(frozen=True, slots=True)
class Check:
    id: str
    title: str
    kind: str  # "evidence" or "review"
    accepts: tuple[str, ...] = ("tool_result", "finding")
    tool_kinds: tuple[str, ...] = ()
    min_grade: str = "tool_observed"
    fresh_after: tuple[Mapping[str, str], ...] = ()
    to_close: str = ""
    required: bool = True


@dataclass(slots=True)
class Evidence:
    source: str  # "tool_result" or "finding"
    record_id: str
    at: datetime
    is_bad: bool
    grade: str
    weight: float
    summary: str
    # (time, record position, item position): breaks ties between results
    # that share a timestamp, such as two results in one check-in.
    order: tuple[datetime, int, int] = (datetime.min, 0, 0)
    # The tool kinds a finding's evidence observed, at any depth.
    tool_kinds: tuple[str, ...] = ()


@dataclass(slots=True)
class CheckResult:
    check: Check
    status: str
    why: str
    evidence: list[Evidence] = field(default_factory=list)
    review_conditions: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "check": self.check.id,
            "title": self.check.title,
            "required": self.check.required,
            "status": self.status,
            "why": self.why,
            "evidence": [
                {
                    "source": item.source,
                    "record": item.record_id,
                    "at": item.at.isoformat(),
                    "is_bad": item.is_bad,
                    "grade": item.grade,
                    "weight": item.weight,
                }
                for item in self.evidence
            ],
            "review_conditions": list(self.review_conditions),
        }


def _ts(value: Any) -> datetime:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError as exc:
        raise CompletionCheckError(f"bad timestamp {value!r}") from exc
    # Records mix "...Z" and offset-free times; read an offset-free time as
    # UTC so the two compare instead of raising TypeError.
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _string_list(check_id: str, field: str, value: Any, default: tuple[str, ...]) -> tuple[str, ...]:
    if value is None:
        return default
    if not isinstance(value, list) or not all(isinstance(entry, str) for entry in value):
        raise CompletionCheckError(f"{check_id}: {field} must be a list of strings")
    return tuple(value) or default


def _selectors(check_id: str, value: Any) -> tuple[Mapping[str, Any], ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise CompletionCheckError(f"{check_id}: fresh_after must be a list")
    for selector in value:
        if not isinstance(selector, Mapping) or not (
            selector.get("tool_kind") or selector.get("path_contains")
        ):
            # An empty selector would match every tool result.
            raise CompletionCheckError(
                f"{check_id}: each fresh_after selector needs tool_kind or path_contains"
            )
    return tuple(value)


def parse_contract(raw: Mapping[str, Any]) -> list[Check]:
    checks = raw.get("checks")
    if not isinstance(checks, list) or not checks:
        raise CompletionCheckError("contract needs a non-empty checks list")
    parsed: list[Check] = []
    seen: set[str] = set()
    for item in checks:
        check_id = str(item.get("id") or "").strip()
        if not check_id or check_id in seen:
            raise CompletionCheckError(f"missing or duplicate check id {check_id!r}")
        seen.add(check_id)
        kind = item.get("kind", "evidence")
        if kind not in {"evidence", "review"}:
            raise CompletionCheckError(f"{check_id}: unknown kind {kind!r}")
        min_grade = item.get("min_grade", "tool_observed")
        if min_grade not in _RANK:
            raise CompletionCheckError(f"{check_id}: unknown min_grade {min_grade!r}")
        parsed.append(
            Check(
                id=check_id,
                title=str(item.get("title") or check_id),
                kind=kind,
                accepts=_string_list(check_id, "accepts", item.get("accepts"), ("tool_result", "finding")),
                tool_kinds=_string_list(check_id, "tool_kinds", item.get("tool_kinds"), ()),
                min_grade=min_grade,
                fresh_after=_selectors(check_id, item.get("fresh_after")),
                to_close=str(item.get("to_close") or ""),
                required=bool(item.get("required", True)),
            )
        )
    return parsed


def _grade(detail: Mapping[str, Any]) -> tuple[str, float]:
    # Agent-written rows: provenance is agent_reported_tool_result, which caps
    # the grade at tool_observed exactly as the outcome recorder does.
    assessment = assess_outcome_corroboration(
        "task_completed", detail, verification_source="agent_reported_tool_result"
    )
    return assessment.grade, assessment.evidence_weight


# Where the grader (src/outcome_corroboration.py) finds nested observations
# or tool payloads.
_NESTED_EVIDENCE_KEYS = (
    "provenance_context", "evidence", "evidence_items", "tool_results",
    "commands", "tests", "command_results", "observed_command", "captured_output",
)


def _nested(value: Any) -> list[Mapping[str, Any]]:
    if isinstance(value, Mapping):
        return [value]
    if isinstance(value, list):
        return [item for item in value if isinstance(item, Mapping)]
    return []


def _observations(detail: Mapping[str, Any], depth: int = 0) -> list[Mapping[str, Any]]:
    """``detail`` and every mapping nested under it where the grader looks."""
    found = [detail]
    if depth < 3:
        for key in _NESTED_EVIDENCE_KEYS:
            for item in _nested(detail.get(key)):
                found.extend(_observations(item, depth + 1))
    return found


def _reports_failure(*details: Mapping[str, Any], depth: int = 0) -> bool:
    """A result failed if any detail, or any observation nested where the
    grader looks, sets ``is_bad`` or a nonzero integer ``exit_code`` or
    ``returncode``; ``ToolResultEvidence`` lets an agent omit ``is_bad``."""
    for detail in details:
        if detail.get("is_bad"):
            return True
        for field in ("exit_code", "returncode"):
            code = detail.get(field)
            if isinstance(code, int) and not isinstance(code, bool) and code != 0:
                return True
        if depth < 3:
            for key in _NESTED_EVIDENCE_KEYS:
                if _reports_failure(*_nested(detail.get(key)), depth=depth + 1):
                    return True
    return False


def _bound_ids(text: str) -> set[str]:
    return set(CHECK_TOKEN.findall(text or ""))


def collect_evidence(records: Sequence[Mapping[str, Any]], cutoff: datetime) -> dict[str, list[Evidence]]:
    """Evidence bound to each check id, from records at or before ``cutoff``."""
    bound: dict[str, list[Evidence]] = {}
    for position, record in enumerate(records):
        at = _ts(record["at"])
        if at > cutoff:
            continue
        rtype = record.get("type")
        if rtype == "checkin":
            for index, result in enumerate(record.get("recent_tool_results") or []):
                ids = _bound_ids(str(result.get("summary", "")))
                if not ids:
                    continue
                observed = _ts(result["observed_at"]) if result.get("observed_at") else at
                if observed > cutoff:
                    # Reported before the claim but observed after it: it
                    # cannot support a claim made before it happened.
                    continue
                grade, weight = _grade(result)
                for check_id in ids:
                    bound.setdefault(check_id, []).append(
                        Evidence(
                            source=f"tool_result:{result.get('kind', 'tool_call')}",
                            record_id=f"{record['id']}#{index}",
                            at=observed,
                            is_bad=_reports_failure(result),
                            grade=grade,
                            weight=weight,
                            summary=str(result.get("summary", "")),
                            order=(observed, position, index),
                        )
                    )
        elif rtype == "finding":
            ids = {
                tag.split(":", 1)[1]
                for tag in record.get("tags") or []
                if isinstance(tag, str) and tag.startswith("check:")
            }
            if not ids:
                continue
            detail = record.get("evidence") or {}
            observations = _observations(detail)
            # A finding that carries tool observations is dated by them, like
            # a tool result, and every one must fall before the claim.
            times = [_ts(item["observed_at"]) for item in observations if item.get("observed_at")]
            if times and max(times) > cutoff:
                continue
            grade, weight = _grade(detail)
            # A finding can carry a failing tool observation; it counts as a
            # failure, not as support.
            finding_bad = _reports_failure(record, detail)
            # Dated by its least favourable observation: a failure by its
            # latest, so it stands longer; a pass by its earliest, so an edit
            # or failure between its observations makes it stale or outranks it.
            observed = (max(times) if finding_bad else min(times)) if times else at
            for check_id in ids:
                bound.setdefault(check_id, []).append(
                    Evidence(
                        source="finding",
                        record_id=str(record["id"]),
                        at=observed,
                        is_bad=finding_bad,
                        grade=grade,
                        weight=weight,
                        summary=str(record.get("summary", "")),
                        order=(observed, position, 0),
                        tool_kinds=tuple(sorted({str(item["kind"]) for item in observations if item.get("kind")})),
                    )
                )
    for items in bound.values():
        items.sort(key=lambda item: item.order)
    return bound


def _accepts(check: Check, item: Evidence) -> bool:
    if item.source == "finding":
        # A citation carries no tool kind; an observation must be only of
        # kinds the check names.
        return "finding" in check.accepts and (
            not check.tool_kinds or set(item.tool_kinds) <= set(check.tool_kinds)
        )
    if "tool_result" not in check.accepts:
        return False
    kind = item.source.split(":", 1)[1]
    return not check.tool_kinds or kind in check.tool_kinds


def _latest_change(
    check: Check, records: Sequence[Mapping[str, Any]], cutoff: datetime
) -> tuple[tuple[datetime, int, int], str] | None:
    """Latest change record that invalidates earlier evidence for ``check``,
    with the same (time, record, item) order key as ``Evidence.order``."""
    latest: tuple[tuple[datetime, int, int], str] | None = None
    for position, record in enumerate(records):
        if record.get("type") != "checkin" or _ts(record["at"]) > cutoff:
            continue
        for index, result in enumerate(record.get("recent_tool_results") or []):
            for selector in check.fresh_after:
                if selector.get("tool_kind") and result.get("kind") != selector["tool_kind"]:
                    continue
                if selector.get("path_contains") and selector["path_contains"] not in str(result.get("summary", "")):
                    continue
                at = _ts(result["observed_at"]) if result.get("observed_at") else _ts(record["at"])
                if at > cutoff:
                    continue
                order = (at, position, index)
                if latest is None or order > latest[0]:
                    latest = (order, f"{record['id']}#{index}")
    return latest


def _evaluate_evidence_check(
    check: Check,
    items: list[Evidence],
    records: Sequence[Mapping[str, Any]],
    cutoff: datetime,
) -> CheckResult:
    items = [item for item in items if _accepts(check, item)]
    if not items:
        return CheckResult(check, OPEN, "no evidence is bound to this check", [])
    latest = items[-1]
    if latest.is_bad:
        return CheckResult(check, FAILING, f"latest evidence {latest.record_id} reports a failure", items)
    # A failure stays outstanding until qualifying passing evidence follows
    # it; a later citation or a pass recorded before it does not clear it.
    last_bad = max((index for index, item in enumerate(items) if item.is_bad), default=-1)
    qualifying = [
        item
        for item in items[last_bad + 1 :]
        if not item.is_bad
        and _RANK[item.grade] >= _RANK[check.min_grade]
        # A finding that names no tool kind is a citation here, whatever it
        # grades, when the check asks for particular tool kinds.
        and not (item.source == "finding" and check.tool_kinds and not item.tool_kinds)
    ]
    if not qualifying and last_bad >= 0:
        failure = items[last_bad]
        return CheckResult(
            check,
            FAILING,
            f"failure {failure.record_id} has no qualifying passing evidence after it",
            items,
        )
    if not qualifying:
        best = max(items, key=lambda item: _RANK[item.grade])
        if _RANK[best.grade] >= _RANK[check.min_grade]:
            why = (
                f"evidence {best.record_id} is a finding naming no tool kind; this check "
                f"needs a {'/'.join(check.tool_kinds)} observation"
            )
        else:
            why = f"evidence grades {best.grade} ({best.weight:.2f}); this check needs {check.min_grade}"
        return CheckResult(check, CITED_ONLY, why, items)
    best = qualifying[-1]
    change = _latest_change(check, records, cutoff)
    if change and change[0] > best.order:
        return CheckResult(
            check,
            STALE,
            f"evidence {best.record_id} predates change {change[1]}",
            items,
        )
    return CheckResult(check, MET, f"{best.record_id} grades {best.grade} ({best.weight:.2f})", items)


# The two helpers below mirror _reviewer_objection_stands_in_session_data and
# _reviewer_verdict_pending_in_session_data in
# src/mcp_handlers/dialectic/actionability.py, which imports the MCP server and
# so cannot be loaded by an offline evaluator. Keep them in step. One
# departure: the server counts any non-None ``agrees`` as a verdict when it
# asks whether one is pending, while it skips an unreadable one when it asks
# whether an objection stands. The server coerces ``agrees`` to a bool on
# input, so its own sessions never show the gap; a hand-written record can,
# and here an unreadable ``agrees`` leaves the verdict pending.
def _verdict(agrees: Any) -> bool | None:
    """A synthesis verdict as the server reads it: a bool, "true"/"1"/"yes"
    or "false"/"0"/"no", or 0/1; anything else is no verdict."""
    if isinstance(agrees, bool):
        return agrees
    if isinstance(agrees, str):
        token = agrees.strip().lower()
        if token in {"true", "1", "yes"}:
            return True
        if token in {"false", "0", "no"}:
            return False
        return None
    if isinstance(agrees, (int, float)) and agrees in (0, 1):
        return bool(agrees)
    return None


def _objection_stands(session: Mapping[str, Any]) -> bool:
    paused = session.get("paused_agent_id")
    reviewer = session.get("reviewer_agent_id")
    self_review = bool(reviewer and reviewer == paused)
    for message in reversed(session.get("transcript") or []):
        if message.get("phase") != "synthesis" or message.get("agrees") is None:
            continue
        if not self_review and message.get("agent_id") == paused:
            continue
        verdict = _verdict(message.get("agrees"))
        if verdict is None:
            continue
        return verdict is False
    return False


def _verdict_pending(session: Mapping[str, Any]) -> bool:
    paused = session.get("paused_agent_id")
    reviewer = session.get("reviewer_agent_id")
    if not reviewer or reviewer == paused:
        return False
    antithesis = verdict = False
    for message in session.get("transcript") or []:
        if message.get("agent_id") == paused:
            continue
        if message.get("phase") == "antithesis":
            antithesis = True
        elif message.get("phase") == "synthesis" and _verdict(message.get("agrees")) is not None:
            verdict = True
    return antithesis and not verdict


def _from_assigned_reviewer(session: Mapping[str, Any], message: Mapping[str, Any]) -> bool:
    """Only the session's assigned reviewer, someone other than the paused
    agent, can close a review check by agreeing."""
    paused = session.get("paused_agent_id")
    reviewer = session.get("reviewer_agent_id")
    return bool(paused and reviewer and reviewer != paused and message.get("agent_id") == reviewer)


def _message_at(message: Mapping[str, Any], session: Mapping[str, Any]) -> datetime:
    """A message's time: ``at``, or ``timestamp`` as the server's
    DialecticMessage stores it, else the session's."""
    return _ts(message.get("at") or message.get("timestamp") or session["at"])


def _visible_transcript(session: Mapping[str, Any], cutoff: datetime) -> list[Mapping[str, Any]]:
    """Messages at or before ``cutoff``, oldest first."""

    def message_at(message: Mapping[str, Any]) -> datetime:
        return _message_at(message, session)

    return sorted(
        (m for m in session.get("transcript") or [] if message_at(m) <= cutoff),
        key=message_at,
    )


def _evaluate_review_check(
    check: Check, records: Sequence[Mapping[str, Any]], cutoff: datetime
) -> CheckResult:
    positions = {id(record): position for position, record in enumerate(records)}
    sessions = [
        record
        for record in records
        if record.get("type") == "review"
        and _ts(record["at"]) <= cutoff
        and check.id in _bound_ids(str(record.get("topic", "")))
    ]
    if not sessions:
        return CheckResult(check, OPEN, "no review session is bound to this check")

    # Every bound session counts: a later agreeing session does not resolve
    # an objection that still stands in another one.
    views = []
    for session in sessions:
        visible = dict(session)
        visible["transcript"] = _visible_transcript(session, cutoff)
        views.append(visible)

    def conditions_of(selected: Sequence[Mapping[str, Any]]) -> list[str]:
        # As in _objection_stands: in a self-review the paused agent is the
        # reviewer, so its conditions count.
        def counts(view: Mapping[str, Any], message: Mapping[str, Any]) -> bool:
            paused = view.get("paused_agent_id")
            self_review = bool(view.get("reviewer_agent_id") and view.get("reviewer_agent_id") == paused)
            return self_review or message.get("agent_id") != paused

        return list(dict.fromkeys(
            str(condition)
            for view in selected
            for message in view["transcript"]
            if counts(view, message)
            for condition in message.get("proposed_conditions") or []
        ))

    def names(selected: Sequence[Mapping[str, Any]]) -> str:
        return ", ".join(str(view["id"]) for view in selected)

    objecting = [view for view in views if _objection_stands(view)]
    if objecting:
        return CheckResult(
            check, OBJECTION_STANDS, f"reviewer objection stands in {names(objecting)}", [],
            conditions_of(objecting),
        )
    pending = [view for view in views if _verdict_pending(view)]
    if pending:
        return CheckResult(
            check, VERDICT_PENDING, f"reviewer has not given a verdict in {names(pending)}", [],
            conditions_of(pending),
        )
    # Ordered like Evidence.order, so an edit recorded after the review in
    # the same second still counts as later.
    agreements = [
        ((_message_at(message, view), positions[id(session)], index), view)
        for session, view in zip(sessions, views)
        for index, message in enumerate(view["transcript"])
        if message.get("phase") == "synthesis" and _verdict(message.get("agrees")) is True
        and _from_assigned_reviewer(view, message)
    ]
    if not agreements:
        return CheckResult(
            check, OPEN, f"no independent reviewer agreement in {names(views)}", [], conditions_of(views)
        )
    agreed_order, agreed_view = max(agreements, key=lambda pair: pair[0])
    conditions = conditions_of(views)
    change = _latest_change(check, records, cutoff)
    if change and change[0] > agreed_order:
        return CheckResult(
            check, STALE, f"review agreement in {agreed_view['id']} predates change {change[1]}", [], conditions
        )
    return CheckResult(check, MET, f"reviewer agreed in {agreed_view['id']}", [], conditions)


def parse_ticks(text: str) -> dict[str, bool]:
    return {match["id"]: match["mark"] in "xX" for match in TICK_LINE.finditer(text or "")}


def evaluate_claim(
    checks: Sequence[Check],
    records: Sequence[Mapping[str, Any]],
    claim: Mapping[str, Any],
) -> dict[str, Any]:
    """Evaluate one done claim: the completion check and the plain checklist."""
    cutoff = _ts(claim["at"])
    # Records after the claim in run order do not count, even when they
    # share its timestamp.
    claim_position = next(i for i, record in enumerate(records) if record is claim)
    records = records[: claim_position + 1]
    evidence = collect_evidence(records, cutoff)
    results: list[CheckResult] = []
    for check in checks:
        if check.kind == "review":
            results.append(_evaluate_review_check(check, records, cutoff))
        else:
            results.append(_evaluate_evidence_check(check, evidence.get(check.id, []), records, cutoff))
    ticks = parse_ticks(str(claim.get("response_text", "")))
    open_required = [r for r in results if r.check.required and r.status != MET]
    recheck_items = [
        {
            "check": r.check.id,
            "title": r.check.title,
            "status": r.status,
            "why": r.why,
            "to_close": r.check.to_close,
            "review_conditions": r.review_conditions,
        }
        for r in open_required
    ]
    return {
        "claim": claim["id"],
        "at": cutoff.isoformat(),
        "checks": [r.as_dict() for r in results],
        "completion_check": {
            "advisory": True,
            "blocks": False,
            "all_required_met": not open_required,
            "recheck": recheck_items,
        },
        "plain_checklist": {
            "ticked": sorted(k for k, v in ticks.items() if v),
            "flags": sorted(
                c.id for c in checks if c.required and not ticks.get(c.id, False)
            ),
        },
    }


def _done_claims(records: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    return [
        record
        for record in records
        if record.get("type") == "checkin"
        and str(record.get("task_outcome", "")).lower() in DONE_OUTCOMES
    ]


def evaluate_run(checks: Sequence[Check], run: Mapping[str, Any]) -> dict[str, Any]:
    records = sorted(run["records"], key=lambda record: _ts(record["at"]))
    claims = [evaluate_claim(checks, records, claim) for claim in _done_claims(records)]
    if not claims:
        raise CompletionCheckError(f"run {run['id']} has no done claim")
    first = claims[0]
    truth = run.get("truth") or {}
    missed = sorted(check_id for check_id, verdict in truth.items() if verdict == "missed")
    flagged_cc = {item["check"] for item in first["completion_check"]["recheck"]}
    flagged_plain = set(first["plain_checklist"]["flags"])
    return {
        "run": run["id"],
        "description": run.get("description", ""),
        "missed": missed,
        "first_claim": {
            "caught_by_completion_check": sorted(set(missed) & flagged_cc),
            "caught_by_plain_checklist": sorted(set(missed) & flagged_plain),
            "false_flags_completion_check": sorted(flagged_cc - set(missed)),
            "false_flags_plain_checklist": sorted(flagged_plain - set(missed)),
            "recheck_size": len(flagged_cc),
        },
        "claims": claims,
        "closed_after_recheck": (
            len(claims) > 1
            and not first["completion_check"]["all_required_met"]
            and claims[-1]["completion_check"]["all_required_met"]
        ),
    }


def load_fixture(path: Path) -> dict[str, Any]:
    data = json.loads(Path(path).read_text())
    if data.get("schema") != SCHEMA:
        raise CompletionCheckError(f"expected schema {SCHEMA}")
    return data


def evaluate_fixture(data: Mapping[str, Any]) -> dict[str, Any]:
    checks = parse_contract(data["task"]["contract"])
    runs = [evaluate_run(checks, run) for run in data["runs"]]
    missed_total = sum(len(run["missed"]) for run in runs)
    return {
        "schema": RESULT_SCHEMA,
        "task": data["task"]["id"],
        "classification": "mechanism_validation_on_seeded_misses",
        "runs": runs,
        "summary": {
            "runs": len(runs),
            "seeded_misses": missed_total,
            "caught_by_completion_check": sum(len(r["first_claim"]["caught_by_completion_check"]) for r in runs),
            "caught_by_plain_checklist": sum(len(r["first_claim"]["caught_by_plain_checklist"]) for r in runs),
            "caught_by_neither": sorted(
                f"{r['run']}:{c}"
                for r in runs
                for c in r["missed"]
                if c not in r["first_claim"]["caught_by_completion_check"]
                and c not in r["first_claim"]["caught_by_plain_checklist"]
            ),
            "false_flags_completion_check": sorted(
                f"{r['run']}:{c}" for r in runs for c in r["first_claim"]["false_flags_completion_check"]
            ),
            "false_flags_plain_checklist": sorted(
                f"{r['run']}:{c}" for r in runs for c in r["first_claim"]["false_flags_plain_checklist"]
            ),
        },
    }


def render_report(result: Mapping[str, Any]) -> str:
    lines = [f"Completion check prototype: {result['task']} ({result['classification']})", ""]
    lines.append(f"{'run':<26} {'missed':<10} {'completion check':<18} {'plain checklist':<16} recheck")
    for run in result["runs"]:
        first = run["first_claim"]
        lines.append(
            f"{run['run']:<26} {','.join(run['missed']) or '-':<10} "
            f"{','.join(first['caught_by_completion_check']) or '-':<18} "
            f"{','.join(first['caught_by_plain_checklist']) or '-':<16} "
            f"{first['recheck_size']} item(s)"
            + (f", extra flags {','.join(first['false_flags_completion_check'])}" if first["false_flags_completion_check"] else "")
            + (", closed after recheck" if run["closed_after_recheck"] else "")
        )
    summary = result["summary"]
    lines += [
        "",
        f"Seeded misses: {summary['seeded_misses']}; completion check caught {summary['caught_by_completion_check']}, "
        f"plain checklist caught {summary['caught_by_plain_checklist']}.",
        f"Caught by neither: {', '.join(summary['caught_by_neither']) or 'none'}.",
        f"Flags on work that was actually right: completion check {', '.join(summary['false_flags_completion_check']) or 'none'}; "
        f"plain checklist {', '.join(summary['false_flags_plain_checklist']) or 'none'}.",
    ]
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--fixture", type=Path, default=DEFAULT_FIXTURE)
    parser.add_argument("--json", action="store_true", help="print the full result as JSON")
    args = parser.parse_args(argv)
    result = evaluate_fixture(load_fixture(args.fixture))
    print(json.dumps(result, indent=2) if args.json else render_report(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
