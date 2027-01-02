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
import hashlib
import json
from pathlib import Path, PureWindowsPath
import re
import subprocess
import sys
from typing import Any, Mapping, Sequence

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.outcome_corroboration import (  # noqa: E402
    GRADE_ORDER,
    TOOL_OBSERVED,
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


def _valid_local_id(check_id: str) -> bool:
    token = f"[check:{check_id}]"
    return len(token) <= 400 and CHECK_TOKEN.fullmatch(token) is not None


@dataclass(frozen=True, slots=True)
class LocalTest:
    """Trusted local configuration, never loaded from a fixture or a check-in."""

    root: Path
    argv: tuple[str, ...]
    files: tuple[str, ...]

    def __post_init__(self) -> None:
        if isinstance(self.files, str) or isinstance(self.argv, str):
            raise CompletionCheckError("provide separate arguments and input paths")
        names = tuple(Path(name).as_posix() for name in self.files)
        object.__setattr__(self, "argv", tuple(self.argv))
        object.__setattr__(self, "files", names)
        if not self.argv or not names or len(set(names)) != len(names):
            raise CompletionCheckError("expected a command and distinct test inputs")
        for name in self.files:
            path = Path(name)
            if (
                not path.parts or path.anchor or ".." in path.parts
                or any(PureWindowsPath(part).anchor for part in path.parts)
            ):
                raise CompletionCheckError("expected a relative input path under the test root")

    def _summary(self, check_id: str) -> str:
        token = f"[check:{check_id}]"
        if not _valid_local_id(check_id):
            raise CompletionCheckError("invalid local test check ID")
        inputs = []
        for name in sorted(self.files):
            path = self.root
            for part in Path(name).parts:
                path = path / part
                if path.is_symlink() or path.is_junction():
                    raise OSError("symlink in local test inputs")
            if not path.is_file():
                raise FileNotFoundError(name)
            with path.open("rb") as stream:
                inputs.append((name, hashlib.file_digest(stream, "sha256").hexdigest()))
        payload = json.dumps([check_id, self.argv, inputs], separators=(",", ":"))
        return f"{token} local-test-v1 {hashlib.sha256(payload.encode()).hexdigest()}"

    def run(self, check_id: str) -> dict[str, Any]:
        """Return a tool result. Reject passes if the endpoint snapshots differ."""
        before = self._summary(check_id)
        code = subprocess.run(self.argv, cwd=self.root, check=False).returncode
        observed_at = datetime.now(timezone.utc).isoformat()
        if code == 0 and before != self._summary(check_id):
            raise CompletionCheckError("inputs changed during the test, rerun on stable files")
        summary = before if code == 0 else f"[check:{check_id}] local test failed"
        return {
            "kind": "test", "tool": "local-test", "summary": summary,
            "exit_code": code, "observed_at": observed_at,
        }

    def latest_pass(self, check_id: str, candidates: Sequence[Evidence]) -> Evidence | None:
        """Find the newest qualifying local pass using one snapshot of the files."""
        try:
            expected = self._summary(check_id)
        except OSError:
            return None
        for item in reversed(candidates):
            if (
                item.source == "tool_result:test"
                and item.tool == "local-test"
                and item.passed
                and not item.is_bad
                and item.summary == expected
            ):
                return item
        return None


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
    # The evidence says it passed: an exit code of 0, or is_bad false. A
    # result with no outcome is not a pass.
    passed: bool = False
    tool: str = ""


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
            selector.get("tool_kind") or selector.get("path_contains") or selector.get("tools")
        ):
            # An empty selector would match every tool result.
            raise CompletionCheckError(
                f"{check_id}: each fresh_after selector needs tool_kind, tools or path_contains"
            )
        tools = selector.get("tools")
        if tools is not None and (
            not isinstance(tools, list) or not tools or not all(isinstance(t, str) and t for t in tools)
        ):
            raise CompletionCheckError(f"{check_id}: fresh_after tools must be a non-empty list of tool names")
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
    # Agent-written rows: provenance is agent_reported_tool_result, whose
    # provenance ceiling is tool_observed. The outcome recorder caps public
    # rows lower (SELF_ATTESTED_CEILING) because it decides calibration
    # admission; this advisory check grades what the agent reported running,
    # so it keeps the provenance ceiling.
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


def _observations(
    detail: Mapping[str, Any], inherited: datetime | None = None, depth: int = 0
) -> list[tuple[Mapping[str, Any], datetime | None]]:
    """``detail`` and every mapping nested under it where the grader looks,
    each with its ``observed_at``, or the nearest enclosing one."""
    observed = _ts(detail["observed_at"]) if detail.get("observed_at") else inherited
    found = [(detail, observed)]
    if depth < 3:
        for key in _NESTED_EVIDENCE_KEYS:
            for item in _nested(detail.get(key)):
                found.extend(_observations(item, observed, depth + 1))
    return found


def _fails(detail: Mapping[str, Any]) -> bool:
    """This mapping itself sets ``is_bad`` or a nonzero integer ``exit_code``
    or ``returncode``; ``ToolResultEvidence`` lets an agent omit ``is_bad``."""
    if detail.get("is_bad"):
        return True
    for field in ("exit_code", "returncode"):
        code = detail.get(field)
        if isinstance(code, int) and not isinstance(code, bool) and code != 0:
            return True
    return False


def _passes(detail: Mapping[str, Any]) -> bool:
    """This mapping itself says it passed: ``is_bad`` false, or an
    ``exit_code`` or ``returncode`` of 0."""
    if detail.get("is_bad") is False:
        return True
    for field in ("exit_code", "returncode"):
        code = detail.get(field)
        if isinstance(code, int) and not isinstance(code, bool) and code == 0:
            return True
    return False


def _read_observations(
    detail: Mapping[str, Any], at: datetime, cutoff: datetime, record_failed: bool = False
) -> tuple[datetime, bool, bool, tuple[str, ...]] | None:
    """Read a tool result or a finding's evidence as of ``cutoff``: its date,
    whether it failed, whether it says it passed, and the tool kinds it
    observed. None when part of it was observed after the claim and nothing
    observed by then failed: a later observation cannot support an earlier
    claim, but it cannot hide a failure already observed either.

    Each failure is dated when it was observed or, with no time of its own,
    at ``at``, when its record was written. The whole is dated by its least
    favourable observation: a failure by its latest failure, so it stands
    longer; a pass by its earliest observation, so an edit or a failure
    between its observations makes it stale or outranks it."""
    everything = _observations(detail)
    seen = [(item, when) for item, when in everything if when is None or when <= cutoff]
    failed_at = [when or at for item, when in seen if _fails(item)]
    if record_failed:
        failed_at.append(at)
    if len(seen) < len(everything) and not failed_at:
        return None
    times = [when for _, when in seen if when is not None]
    observed = max(failed_at) if failed_at else (min(times) if times else at)
    kinds = tuple(sorted({str(item["kind"]) for item, _ in seen if item.get("kind")}))
    return observed, bool(failed_at), any(_passes(item) for item, _ in seen), kinds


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
                reading = _read_observations(result, at, cutoff)
                if reading is None:
                    continue
                observed, is_bad, passed, _ = reading
                grade, weight = _grade(result)
                for check_id in ids:
                    bound.setdefault(check_id, []).append(
                        Evidence(
                            source=f"tool_result:{result.get('kind', 'tool_call')}",
                            record_id=f"{record['id']}#{index}",
                            at=observed,
                            is_bad=is_bad,
                            passed=passed,
                            tool=str(result.get("tool", "")),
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
            # A finding that carries tool observations is dated by them, like
            # a tool result; one that fails counts as a failure, not support.
            reading = _read_observations(detail, at, cutoff, record_failed=_fails(record))
            if reading is None:
                continue
            observed, finding_bad, passed, kinds = reading
            grade, weight = _grade(detail)
            for check_id in ids:
                bound.setdefault(check_id, []).append(
                    Evidence(
                        source="finding",
                        record_id=str(record["id"]),
                        at=observed,
                        is_bad=finding_bad,
                        passed=passed,
                        grade=grade,
                        weight=weight,
                        summary=str(record.get("summary", "")),
                        order=(observed, position, 0),
                        tool_kinds=kinds,
                    )
                )
    for items in bound.values():
        items.sort(key=lambda item: item.order)
    return bound


def _accepts(check: Check, item: Evidence) -> bool:
    if item.source == "finding":
        if "finding" not in check.accepts:
            return False
        # A citation carries no tool kind; support must observe only kinds
        # the check names. A failure counts against the check when it
        # observed any kind the check names.
        if not check.tool_kinds or set(item.tool_kinds) <= set(check.tool_kinds):
            return True
        return item.is_bad and bool(set(item.tool_kinds) & set(check.tool_kinds))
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
                # A file_op covers reads as well as edits; naming the tools
                # that change files keeps a read from staling the evidence.
                if selector.get("tools") and result.get("tool") not in selector["tools"]:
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
    local_test: LocalTest | None = None,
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
        # A check that needs a tool observation needs one that says it
        # passed; a citation-level check has no outcome to read.
        and (item.passed or _RANK[check.min_grade] < _RANK[TOOL_OBSERVED])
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
        graded = [item for item in items if _RANK[item.grade] >= _RANK[check.min_grade]]
        if not graded:
            best = max(items, key=lambda item: _RANK[item.grade])
            why = f"evidence grades {best.grade} ({best.weight:.2f}); this check needs {check.min_grade}"
        elif not graded[-1].passed and _RANK[check.min_grade] >= _RANK[TOOL_OBSERVED]:
            why = (
                f"evidence {graded[-1].record_id} reports no outcome: neither an exit code "
                "of 0 nor is_bad false"
            )
        else:
            why = (
                f"evidence {graded[-1].record_id} is a finding naming no tool kind; this check "
                f"needs a {'/'.join(check.tool_kinds)} observation"
            )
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
    if local_test is not None:
        eligible = [item for item in qualifying if not change or item.order > change[0]]
        match = local_test.latest_pass(check.id, eligible)
        if match is None:
            return CheckResult(
                check, STALE,
                "no qualifying pass confirms the current command and files, rerun the test",
                items,
            )
        best = match
    return CheckResult(check, MET, f"{best.record_id} grades {best.grade} ({best.weight:.2f})", items)


# Review sessions are read as the server reads them in
# DialecticSession._reviewer_objection_stands (src/dialectic_protocol.py) and
# the actionability helpers in src/mcp_handlers/dialectic/actionability.py,
# which import the MCP server and so cannot be loaded by an offline
# evaluator. The reviewers' messages are every message not from the paused
# agent (in a self-review, the paused agent's too), so a reassignment cannot
# erase an earlier reviewer's objection. Two rules are stricter than the
# server's: the reviewers' latest word decides, so an antithesis after an
# agreement reopens the review, and only the assigned reviewer's agreement
# closes a check. A synthesis whose ``agrees`` is not a verdict changes
# nothing; the server coerces ``agrees`` to a bool on input.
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


OBJECTION, PENDING, AGREED, NO_WORD = "objection", "pending", "agreed", "no_word"


def _self_review(session: Mapping[str, Any]) -> bool:
    reviewer = session.get("reviewer_agent_id")
    return bool(reviewer and reviewer == session.get("paused_agent_id"))


def _reviewer_messages(session: Mapping[str, Any]) -> list[tuple[int, Mapping[str, Any]]]:
    """The reviewers' messages, with their transcript positions: every
    message not known to be the paused agent's, and in a self-review the
    paused agent's as well. With no paused agent recorded, no message is
    known to be its, so all of them count."""
    paused = session.get("paused_agent_id")
    self_review = _self_review(session)
    return [
        (index, message)
        for index, message in enumerate(session.get("transcript") or [])
        if self_review or not paused or message.get("agent_id") != paused
    ]


def _review_state(session: Mapping[str, Any]) -> tuple[str, int | None]:
    """The session's standing word, and for an agreement the position of the
    message that gave it. Three questions, asked in this order:

    - An objection stands when the reviewers' latest verdict is a rejection,
      as on the server: a later antithesis does not withdraw it, and a later
      agreement from any reviewer does.
    - A verdict is pending when an assigned reviewer, someone other than the
      paused agent, owes one: an antithesis came after that reviewer's last
      verdict, or the reviewer has given none since it. Another agent's
      agreement does not answer it.
    - The check is agreed when that reviewer's latest verdict agrees and the
      paused agent is recorded, so the agreement is known to be independent.
    """
    paused = session.get("paused_agent_id")
    reviewer = session.get("reviewer_agent_id")
    owes_verdict = bool(reviewer) and not _self_review(session)
    latest_verdict: bool | None = None
    assigned_verdict: tuple[int, bool] | None = None
    last_antithesis: int | None = None
    for index, message in _reviewer_messages(session):
        if message.get("phase") == "antithesis":
            last_antithesis = index
        elif message.get("phase") == "synthesis":
            verdict = _verdict(message.get("agrees"))
            if verdict is None:
                continue
            latest_verdict = verdict
            if message.get("agent_id") == reviewer:
                assigned_verdict = (index, verdict)
    if latest_verdict is False:
        return OBJECTION, None
    if owes_verdict and last_antithesis is not None and (
        assigned_verdict is None or assigned_verdict[0] < last_antithesis
    ):
        return PENDING, None
    if owes_verdict and paused and assigned_verdict is not None and assigned_verdict[1]:
        return AGREED, assigned_verdict[0]
    return NO_WORD, None


def _visible_transcript(session: Mapping[str, Any], cutoff: datetime) -> list[Mapping[str, Any]]:
    """Messages at or before ``cutoff``, in stored order, each with its time
    in ``at``. The server appends messages and reads its verdicts in that
    order, so a time out of step with its neighbours does not reorder them;
    times only decide what the claim could see. A message stored without a
    time takes the time of the message stored before it (the session's, if
    it is first)."""
    visible = []
    previous = _ts(session["at"])
    for message in session.get("transcript") or []:
        stored = message.get("at") or message.get("timestamp")
        previous = _ts(stored) if stored else previous
        if previous <= cutoff:
            visible.append(dict(message, at=previous.isoformat()))
    return visible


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
        # The reviewer's conditions: in a self-review, the paused agent's.
        return list(dict.fromkeys(
            str(condition)
            for view in selected
            for _, message in _reviewer_messages(view)
            for condition in message.get("proposed_conditions") or []
        ))

    def names(selected: Sequence[Mapping[str, Any]]) -> str:
        return ", ".join(str(view["id"]) for view in selected)

    states = [_review_state(view) for view in views]
    objecting = [view for view, (state, _) in zip(views, states) if state == OBJECTION]
    if objecting:
        return CheckResult(
            check, OBJECTION_STANDS, f"reviewer objection stands in {names(objecting)}", [],
            conditions_of(objecting),
        )
    pending = [view for view, (state, _) in zip(views, states) if state == PENDING]
    if pending:
        return CheckResult(
            check, VERDICT_PENDING, f"reviewer has not given a verdict in {names(pending)}", [],
            conditions_of(pending),
        )
    # Ordered like Evidence.order, so an edit recorded after the review in
    # the same second still counts as later.
    agreements = [
        ((_ts(view["transcript"][index]["at"]), positions[id(session)], index), view)
        for session, view, (state, index) in zip(sessions, views, states)
        if state == AGREED and index is not None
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
    *,
    local_tests: Mapping[str, LocalTest] | None = None,
) -> dict[str, Any]:
    """Evaluate a claim. Supply trusted local tests only for current recovery.

    Historical replay uses the original record alone. Recovery compares inputs
    without running the command or taking any paths from the recorded claim.
    """
    bindings = local_tests or {}
    evidence_ids = {
        check.id for check in checks
        if check.kind == "evidence"
        and "tool_result" in check.accepts
        and (not check.tool_kinds or "test" in check.tool_kinds)
        and _RANK[check.min_grade] <= _RANK[TOOL_OBSERVED]
        and _valid_local_id(check.id)
    }
    for key, test in bindings.items():
        if key not in evidence_ids or not isinstance(test, LocalTest):
            raise CompletionCheckError(f"invalid local test binding for {key}")
    cutoff = _ts(claim["at"])
    # Records after the claim in run order do not count, even when they
    # share its timestamp.
    claim_position = next(i for i, record in enumerate(records) if record is claim)
    records = records[: claim_position + 1]
    if bindings:
        _check_tool_results(records)
    evidence = collect_evidence(records, cutoff)
    results: list[CheckResult] = []
    for check in checks:
        if check.kind == "review":
            results.append(_evaluate_review_check(check, records, cutoff))
        else:
            results.append(_evaluate_evidence_check(
                check, evidence.get(check.id, []), records, cutoff, bindings.get(check.id)
            ))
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


# The fields ToolResultEvidence (src/mcp_handlers/schemas/core.py) allows;
# it forbids any other, so a check-in tool result has no nested observations.
_TOOL_RESULT_FIELDS = frozenset({"kind", "tool", "summary", "exit_code", "is_bad", "prediction_id", "observed_at"})


def _check_tool_results(records: Sequence[Mapping[str, Any]]) -> None:
    for record in records:
        if record.get("type") != "checkin":
            continue
        for index, result in enumerate(record.get("recent_tool_results") or []):
            extra = sorted(set(result) - _TOOL_RESULT_FIELDS) if isinstance(result, Mapping) else ["<not an object>"]
            if extra:
                raise CompletionCheckError(
                    f"{record.get('id')}#{index}: a check-in tool result cannot carry {', '.join(extra)}; "
                    "ToolResultEvidence forbids fields beyond its own"
                )


def evaluate_run(checks: Sequence[Check], run: Mapping[str, Any]) -> dict[str, Any]:
    stored = list(run["records"])
    _check_tool_results(stored)
    claims = []
    for claim in _done_claims(stored):
        # Records stored after the claim do not count, whatever time they
        # carry: a record written later cannot have backed the claim. Those
        # before it are read in time order; the sort is stable, so records
        # that share a time keep their stored order.
        position = next(i for i, record in enumerate(stored) if record is claim)
        seen = sorted(stored[: position + 1], key=lambda record: _ts(record["at"]))
        claims.append(evaluate_claim(checks, seen, claim))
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
