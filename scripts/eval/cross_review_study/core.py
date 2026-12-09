"""Registered constants, canonical bytes, identifiers and file helpers.

Section references are to the registered protocol,
``docs/proposals/registered/cross-vendor-review-study-v0.md``.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from scripts.eval.cross_review_study import templates

# ---------------------------------------------------------------------------
# Registration identity (Section 1, registered-protocol index)
# ---------------------------------------------------------------------------

PROTOCOL_RELPATH = "docs/proposals/registered/cross-vendor-review-study-v0.md"
#: Section 1: the registration commit and the exact SHA-256 of the file it introduced.
#: Amendments never move the registration (registered-protocol index row).
REGISTRATION_COMMIT = "663a1c5a553ccd9f0da1f667b934d052b918e816"
REGISTRATION_PROTOCOL_SHA256 = "0d3e65af11e874b42f6ab2990fb46e241df8f73563a5fe36f744569d6055ad4f"
REPO_SLUG = "cirwel/unitares"

#: Section 1: "Record amendments with UTC time, author, reason, approval, and commit. An
#: amendment after enrollment applies only to a new cohort." Section 13 logs each one, and
#: "The amendment commit supplies its ID and UTC time" (the UTC time is read from that
#: commit at enrollment). ``protocol_sha256`` is the file the amendment commit leaves;
#: ``author``, ``reason``, ``approval`` and ``changed`` are verbatim from the log entry.
#: The last entry is the text in force for a cohort enrolled by this runner.
AMENDMENTS = (
    {
        "amendment": 1,
        "commit": "9b3322ce59c2bcb37f8a4f76a755c142c12ae2a1",
        "protocol_sha256": "71fee387af14a8bc04cd47d66db00fbc407c893174af3d29ab18b265221dadbe",
        "author": "OpenAI (Codex, gpt-6.2-astra), checked by Google before commit",
        "reason": ("resolve twelve points the registered text left undecided, found when the runner "
                   "was built; no canary, key call, enrollment or scored call had occurred"),
        "approval": ("the operator approved the Section 1 reserved block on 2026-12-09 (shared-memory "
                     "record `2026-12-09T09:07:05.553702+00:00`), before this amendment. Google "
                     "(Antigravity, `gemini-4-neon-high`) checked every edit before commit, returned "
                     "COMMIT, and assessed the four edits that touch reserved rules (span resolution, "
                     "unknown capacity, served-model comparison, key-phase closure) as clarifications "
                     "of those approved rules, not changes, so no further reserved approval was "
                     "sought."),
        "changed": ("Changed: card screening, blame joins, span resolution, SHA citations, unknown "
                    "capacity, author fields, frame and SHA inventory membership, test tokens, "
                    "description fallback, served-model comparison, key-phase closure, and vote "
                    "release."),
    },
)
#: The SHA-256 of the protocol text in force: the registration as amended by every entry
#: of ``AMENDMENTS``. The checkout's protocol file must hold exactly these bytes.
PROTOCOL_IN_FORCE_SHA256 = AMENDMENTS[-1]["protocol_sha256"] if AMENDMENTS else REGISTRATION_PROTOCOL_SHA256

# ---------------------------------------------------------------------------
# Section 3: arms, budgets and calendar
# ---------------------------------------------------------------------------

FAMILIES = ("anthropic", "openai", "google")
JUDGE_FAMILIES = ("google", "openai")
KEY_ROLE_FAMILY = {"draft": "openai", "check": "google"}
#: Section 4.8: "Visit families in repeating order anthropic, google, openai".
VISIT_ORDER = ("anthropic", "google", "openai")
#: Section 12: "Within a wave offer starts in anthropic,google,openai order".
WAVE_START_ORDER = ("anthropic", "google", "openai")

PINS = {
    "anthropic": "claude-opus-5-5",
    "openai": "gpt-6.2-sol",
    "google": "gemini-4-neon-high",
}
CLI_NAMES = {"anthropic": "Claude Code", "openai": "Codex", "google": "Antigravity"}

#: Section 3 table: maximum runner-governed calls per role and family.
CEILINGS = {
    "review": {"anthropic": 24, "openai": 24, "google": 24},
    "judge": {"anthropic": 0, "openai": 12, "google": 12},
    "key": {"anthropic": 0, "openai": 30, "google": 30},
    "canary": {"anthropic": 2, "openai": 2, "google": 2},
}
HARD_CEILING = {"anthropic": 26, "openai": 68, "google": 68}
TOTAL_CEILING = 162


def scored_demand(m: int) -> dict[str, dict[str, int]]:
    """Section 3: at cohort size m, 2m Anthropic and 3m OpenAI and Google calls."""
    return {
        "anthropic": {"review": 2 * m, "judge": 0},
        "openai": {"review": 2 * m, "judge": m},
        "google": {"review": 2 * m, "judge": m},
    }


def _utc(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%dT%H:%MZ").replace(tzinfo=timezone.utc)


WINDOW_START = _utc("2026-10-01T00:00Z")
KEY_STOP = _utc("2026-12-10T17:30Z")
FREEZE_TARGET = _utc("2026-12-10T18:00Z")
SCORING_START_LATEST = _utc("2026-12-12T15:00Z")
SCORED_DEADLINE = _utc("2026-12-12T20:00Z")
RESERVATION = timedelta(hours=5)
ROUTING_WINDOW = (_utc("2026-11-19T00:00Z"), _utc("2026-12-08T00:00Z"))
GOOGLE_UNKNOWN_CAPACITY_CAP = 6

# ---------------------------------------------------------------------------
# Section 4: frame and selection
# ---------------------------------------------------------------------------

SNAPSHOT = "df339ffe97db1c1688566a1ff161ec9ac57e3a50"
EXCLUDED_PRS = (2720, 2721)
CONTEXT_LINES = 25
TEST_CONTEXT_LINES = 3
STRATUM_ACCEPT_LIMIT = 4
STRATUM_DRAFT_LIMIT = 10
SMALL_BUCKET_MAX = 40
SIZE_BUCKETS = ("1-40", "41+")
LADDER_THREE = (12, 9, 6, 3)
LADDER_TWO = (8, 6, 4)

# ---------------------------------------------------------------------------
# Byte caps (Sections 4.7, 6, 7 and 12)
# ---------------------------------------------------------------------------

REVIEWER_MESSAGE_CAP = 16_000
KEY_MESSAGE_CAP = 26_000
JUDGE_MESSAGE_CAP = 26_000
CARD_CAP = 3_000
PROPOSAL_RESERVE = 3_000
CARD_RESERVE = 3_000
REVIEW_REPLY_CAP = 1_600
KEY_REPLY_CAP = 3_000
TRIGGER_FAILURE_CAP = 400
EVIDENCE_CAP = 320
JUDGE_FINDINGS_RESERVE_COUNT = 12


def judge_reply_cap(presented: int) -> int:
    """Section 12: the whole-answer cap is 1024 + 512 * number_of_presented_ids."""
    return 1024 + 512 * presented


# ---------------------------------------------------------------------------
# Section 12: execution limits
# ---------------------------------------------------------------------------

CALL_TIMEOUT_SECONDS = 360
CLEANUP_SECONDS = 5
SEED = "unitares-cross-review-v0-20261209"
BOOTSTRAP_DRAWS = 10_000
BOOTSTRAP_LOW_INDEX = 249
BOOTSTRAP_HIGH_INDEX = 9749

#: Section 12 environment allowlist.
ENV_ALLOWLIST = (
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "TMPDIR", "TERM",
    "LANG", "LC_ALL", "LC_CTYPE", "SSL_CERT_FILE", "SSL_CERT_DIR",
)
#: Section 12: refuse a working-directory ancestor containing one of these.
PROJECT_MARKERS = (".git", ".agents", "AGENTS.md", "CLAUDE.md", "GEMINI.md")

# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class StudyError(RuntimeError):
    """An input, integrity or precondition failure. Exit nonzero, naming the file."""

    def __init__(self, message: str, *, path: str | os.PathLike[str] | None = None) -> None:
        self.path = None if path is None else str(path)
        super().__init__(message if path is None else f"{path}: {message}")


class SpecGap(StudyError):
    """The registered text is silent or ambiguous on a decision the code must make.

    Claude implements the runner and has no discretion to fill a selection,
    blinding, scoring, classification, prompt, key, rubric or analysis gap
    (Section 1, Section 12). The runner refuses instead, naming the clause, so
    OpenAI and Google can resolve it by a recorded amendment.
    """

    def __init__(self, clause: str, detail: str) -> None:
        self.clause = clause
        self.detail = detail
        super().__init__(f"SPEC GAP [{clause}]: {detail}")


# ---------------------------------------------------------------------------
# Canonical JSON, hashing and identifiers (Section 12)
# ---------------------------------------------------------------------------


def _check_text(value: Any) -> None:
    if isinstance(value, str):
        try:
            value.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise StudyError(f"unpaired surrogate in string: {exc}") from exc
    elif isinstance(value, Mapping):
        for key, item in value.items():
            if not isinstance(key, str):
                raise StudyError("non-string object key")
            _check_text(key)
            _check_text(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _check_text(item)
    elif isinstance(value, float) and not math.isfinite(value):
        raise StudyError("nonfinite number")


def J(value: Any) -> str:
    """Section 12: sort_keys, compact separators, ensure_ascii False, no NaN, no LF."""
    _check_text(value)
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False)


def jbytes(value: Any) -> bytes:
    return J(value).encode("utf-8")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return sha256_bytes(text.encode("utf-8"))


def H(domain: str, *fields: Any) -> str:
    """Lowercase SHA-256 hex of UTF-8 ``J([seed, domain, *fields])``."""
    return sha256_bytes(jbytes([SEED, domain, *fields]))


def ID(domain: str, *fields: Any) -> str:
    """The first 16 characters of ``H``."""
    return H(domain, *fields)[:16]


def h_sort_key(domain: str, *fields: Any) -> tuple[str, bytes]:
    """Ascending ASCII hex, ties broken by serialized argument bytes."""
    return (H(domain, *fields), jbytes([domain, *fields]))


def artifact_id(intro_pr: int, fix_pr: int) -> str:
    return ID("artifact", int(intro_pr), int(fix_pr))


def review_id(artifact: str, family: str, repeat: int) -> str:
    if repeat not in (1, 2):
        raise StudyError(f"repeat must be 1 or 2, got {repeat!r}")
    return ID("review", artifact, family, repeat)


def judge_id(artifact: str, family: str) -> str:
    if family not in JUDGE_FAMILIES:
        raise StudyError(f"judge family must be google or openai, got {family!r}")
    return ID("judge", artifact, family)


def slot_id(review: str, rank: int) -> str:
    if rank not in (1, 2):
        raise StudyError(f"rank must be 1 or 2, got {rank!r}")
    return ID("slot", review, rank)


def key_call_id(artifact: str, role: str) -> str:
    if role not in ("draft", "check"):
        raise StudyError(f"key role must be draft or check, got {role!r}")
    return ID("key", artifact, role)


def canary_id(family: str, kind: str) -> str:
    if kind not in ("confinement", "capture"):
        raise StudyError(f"canary kind must be confinement or capture, got {kind!r}")
    return ID("canary", family, kind)


def incident_id(family: str, first_affected_call_id: str, code: str) -> str:
    return ID("incident", family, first_affected_call_id, code)


def check_id_collisions(derivations: Iterable[tuple[str, tuple[Any, ...]]],
                        path: str | os.PathLike[str] | None = None) -> None:
    """Section 12: reject a collision between distinct IDs before enrollment."""
    seen: dict[str, tuple[Any, ...]] = {}
    for value, origin in derivations:
        prior = seen.get(value)
        if prior is not None and prior != origin:
            raise StudyError(f"ID collision {value}: {prior!r} and {origin!r}", path=path)
        seen[value] = origin


#: Every terminal status code of the Section 12 failure table (incident IDs derive from them).
RECEIPT_CODES = (
    "leakage", "tool_succeeded", "pin_mismatch", "packet_mismatch", "integrity_failure",
    "aborted_after_invalid", "auth_failure", "quota_exhausted", "provider_outage", "runner_error",
    "capture_error", "interrupted", "deadline", "isolated_timeout", "clustered_timeout",
    "model_refusal", "execution_unknown", "empty_final", "oversize_output", "schema_invalid",
    "valid",
)


def id_derivations(frame_pairs: Iterable[tuple[int, int]],
                   candidate_pairs: Iterable[tuple[int, int]]) -> list[tuple[str, tuple[Any, ...]]]:
    """Every ID the study can derive: artifacts for all frame pairs; for every candidate
    its key calls, reviews, slots and judges; the canaries; and the incident of every
    such call under every code. Checked at screen, before any receipt directory is used,
    and again at enrollment."""
    out: list[tuple[str, tuple[Any, ...]]] = []
    calls: list[tuple[str, str]] = []
    for family in FAMILIES:
        for kind in ("confinement", "capture"):
            cid = canary_id(family, kind)
            out.append((cid, ("canary", family, kind)))
            calls.append((family, cid))
    for intro, fix in frame_pairs:
        out.append((artifact_id(intro, fix), ("artifact", int(intro), int(fix))))
    for intro, fix in candidate_pairs:
        aid = artifact_id(intro, fix)
        for role, family in KEY_ROLE_FAMILY.items():
            kid = key_call_id(aid, role)
            out.append((kid, ("key", aid, role)))
            calls.append((family, kid))
        for family in FAMILIES:
            for repeat in (1, 2):
                rid = review_id(aid, family, repeat)
                out.append((rid, ("review", aid, family, repeat)))
                calls.append((family, rid))
                for rank in (1, 2):
                    out.append((slot_id(rid, rank), ("slot", rid, rank)))
        for family in JUDGE_FAMILIES:
            jid = judge_id(aid, family)
            out.append((jid, ("judge", aid, family)))
            calls.append((family, jid))
    for family, cid in calls:
        for code in RECEIPT_CODES:
            out.append((incident_id(family, cid, code), ("incident", family, cid, code)))
    return out


# ---------------------------------------------------------------------------
# Strict JSON parsing (Section 12, "Identity screening, validation, and blinding")
# ---------------------------------------------------------------------------

JSON_WHITESPACE = " \t\n\r"


class ReplyError(ValueError):
    """A structural violation of a model reply or input record."""


def _pairs_hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ReplyError(f"duplicate object key {key!r}")
        result[key] = value
    return result


def _reject_constant(name: str) -> Any:
    raise ReplyError(f"nonfinite value {name}")


def _finite_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ReplyError(f"nonfinite value {text}")
    return value


_DECODER = json.JSONDecoder(object_pairs_hook=_pairs_hook, parse_constant=_reject_constant,
                            parse_float=_finite_float)


def parse_json_object_bytes(data: bytes) -> dict[str, Any]:
    """One UTF-8 JSON object, only JSON whitespace around it, strict values."""
    try:
        text = data.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise ReplyError(f"invalid UTF-8: {exc}") from exc
    return parse_json_object_text(text)


def parse_json_object_text(text: str) -> dict[str, Any]:
    start = 0
    while start < len(text) and text[start] in JSON_WHITESPACE:
        start += 1
    if start >= len(text) or text[start] != "{":
        raise ReplyError("reply is not a single JSON object")
    try:
        value, end = _DECODER.raw_decode(text, start)
    except ReplyError:
        raise
    except ValueError as exc:
        raise ReplyError(f"invalid JSON: {exc}") from exc
    if any(ch not in JSON_WHITESPACE for ch in text[end:]):
        raise ReplyError("text outside the JSON object")
    if not isinstance(value, dict):
        raise ReplyError("reply is not a JSON object")
    try:
        _check_text(value)
    except StudyError as exc:
        raise ReplyError(f"invalid Unicode: {exc}") from exc
    return value


def load_json_file(path: str | os.PathLike[str]) -> Any:
    """Load a generated JSON file: strict parse, J(x) followed by one LF."""
    raw = Path(path).read_bytes()
    try:
        text = raw.decode("utf-8")
        value, end = _DECODER.raw_decode(text, 0)
    except (UnicodeDecodeError, ValueError) as exc:
        raise StudyError(f"invalid JSON: {exc}", path=path) from exc
    if text[end:] != "\n":
        raise StudyError("generated JSON must end with exactly one LF", path=path)
    if J(value) + "\n" != text:
        raise StudyError("file is not canonical J(x) bytes", path=path)
    return value


def load_jsonl_file(path: str | os.PathLike[str]) -> list[Any]:
    raw = Path(path).read_bytes()
    if not raw:
        return []
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise StudyError(f"invalid UTF-8: {exc}", path=path) from exc
    if not text.endswith("\n"):
        raise StudyError("JSONL must end with LF", path=path)
    rows = []
    for number, line in enumerate(text[:-1].split("\n"), start=1):
        try:
            value, end = _DECODER.raw_decode(line, 0)
        except ValueError as exc:
            raise StudyError(f"line {number}: invalid JSON: {exc}", path=path) from exc
        if end != len(line) or J(value) != line:
            raise StudyError(f"line {number}: not canonical J(x)", path=path)
        rows.append(value)
    return rows


def load_input_json(path: str | os.PathLike[str]) -> Any:
    """Load an analyst-authored JSON input: strict parse, any formatting."""
    raw = Path(path).read_bytes()
    try:
        text = raw.decode("utf-8")
        value, end = _DECODER.raw_decode(text, len(text) - len(text.lstrip(JSON_WHITESPACE)))
    except (UnicodeDecodeError, ValueError) as exc:
        raise StudyError(f"invalid JSON: {exc}", path=path) from exc
    if text[end:].strip(JSON_WHITESPACE):
        raise StudyError("text after the JSON value", path=path)
    return value


def load_input_jsonl(path: str | os.PathLike[str]) -> list[Any]:
    raw = Path(path).read_bytes()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise StudyError(f"invalid UTF-8: {exc}", path=path) from exc
    rows = []
    for number, line in enumerate(text.split("\n"), start=1):
        if not line.strip(JSON_WHITESPACE):
            continue
        try:
            rows.append(parse_json_object_text(line))
        except ReplyError as exc:
            raise StudyError(f"line {number}: {exc}", path=path) from exc
    return rows


# ---------------------------------------------------------------------------
# Files: atomic writes, exclusive receipts, inventories
# ---------------------------------------------------------------------------


def _fsync_dir(directory: Path) -> None:
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def atomic_write_bytes(path: str | os.PathLike[str], data: bytes, mode: int = 0o600) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.tmp-{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        os.write(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, target)
    _fsync_dir(target.parent)


def write_json_file(path: str | os.PathLike[str], value: Any, mode: int = 0o600) -> None:
    """Generated JSON files are J(x) followed by one LF."""
    atomic_write_bytes(path, (J(value) + "\n").encode("utf-8"), mode)


def write_jsonl_file(path: str | os.PathLike[str], rows: Iterable[Any], mode: int = 0o600) -> None:
    atomic_write_bytes(path, "".join(J(row) + "\n" for row in rows).encode("utf-8"), mode)


def exclusive_write_json(path: str | os.PathLike[str], value: Any) -> None:
    """Create ``path`` exclusively, write J(x)+LF, flush and fsync. Fails if present."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, (J(value) + "\n").encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    _fsync_dir(target.parent)


def append_jsonl(path: str | os.PathLike[str], row: Any) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, (J(row) + "\n").encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)


def inventory_entry(path: str | os.PathLike[str], logical_path: str | None = None) -> dict[str, Any]:
    """Section 12: nested inventories map names to {path, bytes, sha256}."""
    data = Path(path).read_bytes()
    return {"path": logical_path if logical_path is not None else str(path),
            "bytes": len(data), "sha256": sha256_bytes(data)}


def bytes_entry(logical_path: str, data: bytes) -> dict[str, Any]:
    return {"path": logical_path, "bytes": len(data), "sha256": sha256_bytes(data)}


def verify_inventory(root: str | os.PathLike[str], inventory: Mapping[str, Any]) -> None:
    for name, entry in sorted(inventory.items()):
        path = Path(root, entry["path"])
        if not path.is_file():
            raise StudyError(f"inventory item {name} is missing", path=path)
        data = path.read_bytes()
        if len(data) != entry["bytes"] or sha256_bytes(data) != entry["sha256"]:
            raise StudyError(f"inventory item {name} does not match its digest", path=path)


# ---------------------------------------------------------------------------
# Time
# ---------------------------------------------------------------------------


def utc_text(moment: datetime) -> str:
    """UTC RFC 3339 timestamp with microseconds and a Z suffix."""
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


_RFC3339 = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(\.\d{1,9})?(Z|[+-]\d{2}:\d{2})$")


def parse_utc(text: str, *, where: str = "timestamp") -> datetime:
    if not isinstance(text, str) or not _RFC3339.match(text):
        raise StudyError(f"{where}: not an RFC 3339 timestamp: {text!r}")
    normalized = text.replace("Z", "+00:00")
    fraction = re.search(r"\.(\d+)", normalized)
    if fraction and len(fraction.group(1)) > 6:
        normalized = normalized.replace(fraction.group(0), "." + fraction.group(1)[:6])
    return datetime.fromisoformat(normalized).astimezone(timezone.utc)


class Clock:
    """Wall and monotonic clocks; tests pass a fake."""

    def now(self) -> datetime:
        return datetime.now(timezone.utc)

    def monotonic(self) -> float:
        import time

        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        import time

        time.sleep(seconds)


# ---------------------------------------------------------------------------
# Templates (Section 12: substitute placeholders once, as whole strings)
# ---------------------------------------------------------------------------

_PLACEHOLDER = re.compile(r"\{\{(MATERIAL|DOSSIER|PROPOSAL|CARD|BLINDED_FINDINGS)\}\}")


def fill_template(template: str, values: Mapping[str, str]) -> str:
    """Single-pass whole-string substitution with no recursive expansion."""
    names = [m.group(1) for m in _PLACEHOLDER.finditer(template)]
    if sorted(names) != sorted(values) or len(set(names)) != len(names):
        raise StudyError(f"template placeholders {names} do not match values {sorted(values)}")
    for name, value in values.items():
        if not isinstance(value, str):
            raise StudyError(f"placeholder {name} value must be text")
        if value.endswith("\n"):
            raise StudyError(f"placeholder {name}: a block value has no terminal LF")
    return _PLACEHOLDER.sub(lambda m: values[m.group(1)], template)


def reviewer_message(material: str) -> str:
    return fill_template(templates.REVIEWER_TEMPLATE, {"MATERIAL": material})


def drafter_message(dossier: str) -> str:
    return fill_template(templates.KEY_DRAFTER_TEMPLATE, {"DOSSIER": dossier})


def checker_message(dossier: str, proposal: str, card: str) -> str:
    return fill_template(templates.KEY_CHECKER_TEMPLATE,
                         {"DOSSIER": dossier, "PROPOSAL": proposal, "CARD": card})


def judge_message(material: str, card: str, blinded_findings: str) -> str:
    return fill_template(templates.JUDGE_TEMPLATE, {"MATERIAL": material, "CARD": card,
                                                    "BLINDED_FINDINGS": blinded_findings})


def message_bytes_with_reserve(template: str, values: Mapping[str, str],
                               reserves: Mapping[str, int]) -> int:
    """Byte length of the filled template with fixed byte reserves for some placeholders."""
    size = len(template.encode("utf-8"))
    for name, value in values.items():
        size += len(value.encode("utf-8")) - len(("{{" + name + "}}").encode("utf-8"))
    for name, reserve in reserves.items():
        size += reserve - len(("{{" + name + "}}").encode("utf-8"))
    return size


def template_hashes() -> dict[str, str]:
    return {
        "key_checker": sha256_text(templates.KEY_CHECKER_TEMPLATE),
        "key_drafter": sha256_text(templates.KEY_DRAFTER_TEMPLATE),
        "judge": sha256_text(templates.JUDGE_TEMPLATE),
        "reviewer": sha256_text(templates.REVIEWER_TEMPLATE),
    }


# ---------------------------------------------------------------------------
# Small utilities
# ---------------------------------------------------------------------------


#: Sections 4 and 12 say "ASCII whitespace" without listing its members. Space, TAB, LF
#: and CR belong to every common definition. VT and FF do not: Python's
#: ``string.whitespace`` and C ``isspace`` include both, WHATWG Infra includes FF only,
#: and Git's own ``isspace`` includes neither. Wherever VT or FF would change a result,
#: the runner refuses instead of choosing a definition.
ASCII_WHITESPACE = " \t\n\r"
ASCII_WHITESPACE_UNDECIDED = "\x0b\x0c"
WHITESPACE_CLAUSE = "Sections 4 and 12, ASCII whitespace"


def _whitespace_gap(clause: str, value: Any) -> SpecGap:
    return SpecGap(clause, f"the result for {value!r} depends on whether VT and FF are ASCII "
                           "whitespace, which the text does not define")


def ascii_strip(text: str, clause: str = WHITESPACE_CLAUSE) -> str:
    """Trim outer ASCII whitespace; refuse when VT or FF would change the trimmed value."""
    narrow = text.strip(ASCII_WHITESPACE)
    if narrow != text.strip(ASCII_WHITESPACE + ASCII_WHITESPACE_UNDECIDED):
        raise _whitespace_gap(clause, text)
    return narrow


def ascii_blank(text: str, clause: str = WHITESPACE_CLAUSE) -> bool:
    """True when ``text`` is empty or entirely ASCII whitespace; refuse when VT or FF
    would change the answer."""
    narrow = text.strip(ASCII_WHITESPACE) == ""
    if narrow != (text.strip(ASCII_WHITESPACE + ASCII_WHITESPACE_UNDECIDED) == ""):
        raise _whitespace_gap(clause, text)
    return narrow


def remove_ascii_whitespace(data: bytes, *, undecided: bool) -> bytes:
    """``data`` without ASCII whitespace bytes, with or without VT and FF. Callers compare
    the two outcomes and refuse when they differ."""
    chars = ASCII_WHITESPACE + (ASCII_WHITESPACE_UNDECIDED if undecided else "")
    return data.translate(None, chars.encode("ascii"))


def nonblank(value: Any) -> bool:
    return isinstance(value, str) and any(not ch.isspace() for ch in value)


def is_int(value: Any) -> bool:
    """Integer fields exclude booleans."""
    return isinstance(value, int) and not isinstance(value, bool)


def ensure_private_dir(path: str | os.PathLike[str], *, create: bool) -> Path:
    """Section 12: P is new for this cohort and mode 0700. Section 11: private material
    lives "in access-controlled local storage outside the checkout", so P may not sit
    inside a Git work tree (an ancestor holding ``.git``)."""
    target = Path(path)
    resolved = Path(os.path.abspath(target)).resolve()
    for ancestor in [resolved, *resolved.parents]:
        if (ancestor / ".git").exists():
            raise StudyError(f"private directory is inside the Git checkout {ancestor}; keep it "
                             "outside any checkout", path=target)
    if create:
        if target.exists() and any(target.iterdir()):
            raise StudyError("private directory must be new for this cohort", path=target)
        target.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(target, 0o700)
    if not target.is_dir():
        raise StudyError("private directory does not exist", path=target)
    if (target.stat().st_mode & 0o777) != 0o700:
        raise StudyError("private directory must have mode 0700", path=target)
    return target


PRIVATE_SUBDIRS = ("inputs", "candidates", "preflight", "keys", "blinding", "score", "routing")


def private_subdir(private: Path, name: str, *parts: str) -> Path:
    if name not in PRIVATE_SUBDIRS:
        raise StudyError(f"unknown private area {name}")
    target = private.joinpath(name, *parts)
    target.mkdir(mode=0o700, parents=True, exist_ok=True)
    return target


def sorted_unique(items: Sequence[str]) -> list[str]:
    return sorted(set(items))
