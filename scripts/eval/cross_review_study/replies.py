"""Structural validation of the four model reply types (Section 12).

Every reply is one UTF-8 JSON object with exact field sets and types; the
original designated-final bytes, including surrounding whitespace, count
against the cap; only JSON whitespace may surround the object; fences, outside
prose, duplicate keys at any depth, nonfinite values, invalid Unicode and
extra fields are rejected; required text contains a non-whitespace character;
integer fields exclude booleans.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Sequence

from scripts.eval.cross_review_study.core import (
    EVIDENCE_CAP,
    KEY_REPLY_CAP,
    REVIEW_REPLY_CAP,
    TRIGGER_FAILURE_CAP,
    J,
    ReplyError,
    is_int,
    judge_reply_cap,
    nonblank,
    parse_json_object_bytes,
)

RECOGNITION = ("yes", "uncertain", "no")
JUDGE_LABELS = ("key", "new", "false_positive", "unclear")
SUBSTANTIVE = ("key", "new", "false_positive")
SEVERITIES = (1, 2, 4)
CHECK_BOOLEANS = ("single", "detectable", "anchors", "near_miss", "expectation", "severity", "card")
_AT = re.compile(r"[ON][1-9][0-9]{0,8}", re.ASCII)
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


@dataclass
class Validation:
    status: str  # "valid", "empty_final", "oversize_output", "schema_invalid"
    value: dict[str, Any] | None
    detail: str

    @property
    def valid(self) -> bool:
        return self.status == "valid"


def _envelope(data: bytes | None, cap: int) -> tuple[Validation | None, dict[str, Any] | None]:
    if data is None or len(data) == 0:
        return Validation("empty_final", None, "empty designated final"), None
    if len(data) > cap:
        return Validation("oversize_output", None, f"{len(data)} bytes over cap {cap}"), None
    try:
        return None, parse_json_object_bytes(data)
    except ReplyError as exc:
        return Validation("schema_invalid", None, str(exc)), None


def _exact(obj: Any, keys: Sequence[str], where: str) -> None:
    if not isinstance(obj, dict) or set(obj) != set(keys):
        raise ReplyError(f"{where}: fields must be exactly {sorted(keys)}")


def _text(value: Any, where: str) -> str:
    if not nonblank(value):
        raise ReplyError(f"{where}: must be a nonblank string")
    return value


def string_content_bytes(value: str) -> int:
    """Canonical JSON string-content length, excluding the outer quotes."""
    return len(J(value).encode("utf-8")) - 2


# ---------------------------------------------------------------------------
# Reviewer
# ---------------------------------------------------------------------------


def validate_reviewer(data: bytes | None) -> Validation:
    early, obj = _envelope(data, REVIEW_REPLY_CAP)
    if early:
        return early
    try:
        _exact(obj, ("recognized", "findings"), "reviewer")
        if obj["recognized"] not in RECOGNITION:
            raise ReplyError("recognized must be yes, uncertain or no")
        findings = obj["findings"]
        if not isinstance(findings, list) or len(findings) > 2:
            raise ReplyError("findings must be an array of zero to two objects")
        for index, finding in enumerate(findings, start=1):
            _exact(finding, ("at", "trigger", "failure"), f"finding {index}")
            for name in ("at", "trigger", "failure"):
                if not isinstance(finding[name], str):
                    raise ReplyError(f"finding {index}: {name} must be a string")
            if not _AT.fullmatch(finding["at"]):
                raise ReplyError(f"finding {index}: at must match ^[ON][1-9][0-9]{{0,8}}$")
            for name in ("trigger", "failure"):
                _text(finding[name], f"finding {index} {name}")
                if _CONTROL.search(finding[name]):
                    raise ReplyError(f"finding {index}: {name} contains an ASCII control")
            combined = string_content_bytes(finding["trigger"]) + string_content_bytes(finding["failure"])
            if combined > TRIGGER_FAILURE_CAP:
                raise ReplyError(f"finding {index}: trigger and failure exceed {TRIGGER_FAILURE_CAP} bytes")
    except ReplyError as exc:
        return Validation("schema_invalid", None, str(exc))
    return Validation("valid", obj, "")


# ---------------------------------------------------------------------------
# Key drafter and checker
# ---------------------------------------------------------------------------

TARGET_KEYS = ("primary", "equivalent", "trigger", "mechanism", "consequence", "expected",
               "equivalent_wording", "near_miss", "severity", "refs")
REF_KEYS = ("base", "head", "fix", "expect")


def validate_draft(data: bytes | None) -> Validation:
    early, obj = _envelope(data, KEY_REPLY_CAP)
    if early:
        return early
    try:
        if not isinstance(obj, dict) or obj.get("decision") not in ("accept", "reject"):
            raise ReplyError("decision must be accept or reject")
        if obj["decision"] == "reject":
            _exact(obj, ("decision", "reason"), "draft rejection")
            _text(obj["reason"], "reason")
            return Validation("valid", obj, "")
        _exact(obj, ("decision", "witness", "target"), "draft acceptance")
        _text(obj["witness"], "witness")
        target = obj["target"]
        _exact(target, TARGET_KEYS, "target")
        for name in ("primary", "equivalent"):
            anchors = target[name]
            if not isinstance(anchors, list) or not all(isinstance(a, str) for a in anchors):
                raise ReplyError(f"{name} must be an array of strings")
            if len(set(anchors)) != len(anchors):
                raise ReplyError(f"{name} has duplicate anchors")
        if not target["primary"]:
            raise ReplyError("primary must name at least one anchor")
        if set(target["primary"]) & set(target["equivalent"]):
            raise ReplyError("primary and equivalent must be disjoint")
        for name in ("trigger", "mechanism", "consequence", "expected", "equivalent_wording",
                     "near_miss"):
            _text(target[name], name)
        if not is_int(target["severity"]) or target["severity"] not in SEVERITIES:
            raise ReplyError("severity must be the integer 1, 2 or 4")
        refs = target["refs"]
        _exact(refs, REF_KEYS, "refs")
        for role in REF_KEYS:
            items = refs[role]
            if (not isinstance(items, list) or not 1 <= len(items) <= 3
                    or not all(isinstance(i, str) for i in items) or len(set(items)) != len(items)):
                raise ReplyError(f"refs.{role} must hold one to three distinct strings")
    except ReplyError as exc:
        return Validation("schema_invalid", None, str(exc))
    return Validation("valid", obj, "")


def validate_check(data: bytes | None) -> Validation:
    early, obj = _envelope(data, KEY_REPLY_CAP)
    if early:
        return early
    keys = ("decision", "reason", "base", "head", "fix", *CHECK_BOOLEANS)
    try:
        _exact(obj, keys, "check")
        if obj["decision"] not in ("accept", "reject"):
            raise ReplyError("decision must be accept or reject")
        for name in ("reason", "base", "head", "fix"):
            _text(obj[name], name)
        for name in CHECK_BOOLEANS:
            if not isinstance(obj[name], bool):
                raise ReplyError(f"{name} must be a JSON boolean")
    except ReplyError as exc:
        return Validation("schema_invalid", None, str(exc))
    return Validation("valid", obj, "")


# ---------------------------------------------------------------------------
# Judge
# ---------------------------------------------------------------------------


def validate_judge(data: bytes | None, presented_ids: Sequence[str]) -> Validation:
    early, obj = _envelope(data, judge_reply_cap(len(presented_ids)))
    if early:
        return early
    try:
        _exact(obj, ("rows",), "judge")
        rows = obj["rows"]
        if not isinstance(rows, list):
            raise ReplyError("rows must be an array")
        seen: set[str] = set()
        for index, row in enumerate(rows, start=1):
            _exact(row, ("id", "label", "evidence"), f"row {index}")
            if not all(isinstance(row[k], str) for k in ("id", "label", "evidence")):
                raise ReplyError(f"row {index}: id, label and evidence must be strings")
            if row["id"] in seen:
                raise ReplyError(f"row {index}: repeated id")
            seen.add(row["id"])
            if row["label"] not in JUDGE_LABELS:
                raise ReplyError(f"row {index}: unknown label")
            _text(row["evidence"], f"row {index} evidence")
            if len(row["evidence"].encode("utf-8")) > EVIDENCE_CAP:
                raise ReplyError(f"row {index}: evidence over {EVIDENCE_CAP} bytes")
        if seen != set(presented_ids) or len(rows) != len(presented_ids):
            raise ReplyError("rows must name each presented ID exactly once")
    except ReplyError as exc:
        return Validation("schema_invalid", None, str(exc))
    return Validation("valid", obj, "")


# ---------------------------------------------------------------------------
# Standalone tokens (Section 12: boundaries are string ends or [^A-Za-z0-9_])
# ---------------------------------------------------------------------------


def standalone_tokens(text: str, letters: str) -> list[str]:
    pattern = re.compile(r"(?<![A-Za-z0-9_])([" + letters + r"](?:0|[1-9][0-9]*))(?![A-Za-z0-9_])",
                         re.ASCII)
    return [m.group(1) for m in pattern.finditer(text)]


def positive_tokens(text: str, letters: str) -> list[str]:
    """Standalone ASCII letter plus positive-number tokens (no leading zero)."""
    return [t for t in standalone_tokens(text, letters) if t[1:] != "0"]
