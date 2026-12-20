#!/usr/bin/env python3
"""Offline, read-only export of the UNITARES record in two standard shapes.

    unitares export --agent <uuid> --out DIR
    unitares export --all --since 2026-12-01T00:00:00Z --out DIR
    unitares export verify DIR

The export reads PostgreSQL directly through ``psql`` inside read-only
transactions, so it works while the server is stopped, and writes a bundle:

    aat/<agent>.jsonl       one hash-chained audit trail per identity, in the
                            shape of draft-sharif-agent-audit-trail-11 (an
                            individual Internet-Draft, not a standard)
    content.jsonl           the scrubbed text the records only hash, keyed by
                            record_id (omitted with --no-content)
    otel/traces.jsonl       OTLP/JSON TracesData lines (OpenTelemetry GenAI
    otel/logs.jsonl         semantic conventions v0.1.0, status Development)
    otel/collector-replay.yaml
    MANIFEST.json           scope, spec pins, file digests, row counts, the
                            rows and event types not mapped, declared
                            deviations

Both shapes are for legibility: they let someone read the record without this
server's tooling. Neither adds a mechanism. The hash chains and digests show
only that the files match MANIFEST.json and that each chain is internally
consistent. Nothing is signed, so anyone can edit a file and recompute every
hash: an edit made after export shows only against a copy of the MANIFEST.json
sha256 (printed at the end of each export) or of a chain's session_hash kept
elsewhere. The records do not show that the database rows were complete or
accurate.

What is read, per identity (an identity is one process instance; one AAT
session per identity):

- identity and declared lineage from allowlisted columns of core.agents and
  core.identities. Credential columns (api_key, api_key_hash) and the identity
  metadata blob (which holds session keys) are never selected.
- neutral check-ins (core.checkpoints), findings the agent authored
  (knowledge.discoveries, with supersession from knowledge.discovery_edges),
  outcome events (audit.outcome_events, with verification_source; detail is
  read only for its prediction_id), review sessions the agent asked for and
  the review messages it wrote (core.dialectic_*), and tool usage
  (audit.tool_usage: name, time, latency, success, error type; arguments are
  never stored there). Lease-plane rows in audit.tool_usage are substrate
  heartbeats, not tool calls; they are counted, not mapped.
- estimator (EISV) values are never selected: no eisv_* column, no outcome
  detail beyond prediction_id, no paused-agent state snapshot. The export works
  with the estimator off.
- trajectory_validated and cirs_resonance outcomes are the server scoring its
  own estimate; they are excluded unless --include-self-referential-outcomes,
  and labelled when included.

Free text goes through the repository's scrub_credentials
(src/report_excerpt.py), loaded by file path so no server dependency is
imported. Session ids are reduced to 'csid:' + sha256[:24] references, as
audit_reference does for keyed ids (src/mcp_handlers/identity/stable_session.py).

Stdlib only. JCS (RFC 8785) is implemented here, including ECMAScript number
serialization and UTF-16 key ordering.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Tuple
from urllib.parse import quote, unquote, urlsplit

REPO_ROOT = Path(__file__).resolve().parents[2]

EXPORTER_NAME = "unitares-record-export"
EXPORTER_VERSION = "1.0.0"
MANIFEST_SCHEMA = "unitares.record-export.manifest.v1"
AAT_PROFILE = "aat-11"
DEFAULT_PRINCIPAL_ID = "urn:unitares:operator"
DEFAULT_DSN = "postgresql://postgres:postgres@localhost:5432/governance"

SPEC_PINS = {
    "aat": {
        "name": "draft-sharif-agent-audit-trail-11",
        "date": "2026-11-21",
        "status": (
            "Individual Internet-Draft. It has not been adopted by an IETF working "
            "group and is not a standard; the export follows its record shape."
        ),
        "url": "https://www.ietf.org/archive/id/draft-sharif-agent-audit-trail-11.txt",
    },
    "otel_genai": {
        "name": "open-telemetry/semantic-conventions-genai",
        "version": "0.1.0",
        "status": "Development",
        "url": "https://github.com/open-telemetry/semantic-conventions-genai/releases/tag/v0.1.0",
        "core_semconv_version": "1.45.0",
        "schema_url": (
            "omitted: the GenAI schema URL for v0.1.0 is not published, and the "
            "core 1.45.0 schema does not define the gen_ai.* attributes"
        ),
    },
    "otlp_json": {
        "name": "OTLP/JSON file (JSON Lines, one TracesData or LogsData per line)",
        "url": "https://opentelemetry.io/docs/specs/otel/protocol/file-exporter/",
    },
    "jcs": {"name": "RFC 8785 JSON Canonicalization Scheme", "url": "https://www.rfc-editor.org/rfc/rfc8785"},
}

INTEGRITY_STATEMENT = (
    "The hash chains and the sha256 values in MANIFEST.json show only that the "
    "bundle's files match MANIFEST.json and that each chain is internally "
    "consistent. Nothing in this bundle is signed, so anyone who edits a file can "
    "recompute every hash and digest. An edit made after export shows only when "
    "the sha256 of MANIFEST.json, or a chain's session_hash, is compared with a "
    "copy kept elsewhere since the export. The hashes do not show that the "
    "database rows were complete or accurate."
)
COMPLETENESS_STATEMENT = (
    "export-time snapshot of rows present in the database; the server's audit "
    "writes are best effort; this record does not assert completeness"
)
CONTENT_STATEMENT = (
    "Audit records carry hashes and metadata only (Section 12.1 of the draft). "
    "Text such as check-in excerpts, finding summaries and details, review "
    "messages and identity labels is written, after credential scrubbing, to "
    "content.jsonl keyed by record_id. unitares_content_sha256 in a record is "
    "the SHA-256 of the JCS form of that record's content object."
)

DECLARED_DEVIATIONS = (
    "record_id and session_id are UUIDv4-shaped values derived from SHA-256 of the "
    "source row (or of the identity), not freshly generated as Section 3.1 requires, "
    "so re-exporting unchanged rows gives byte-identical files.",
    "Records are reconstructed from stored rows after the fact: record_phase is "
    "post_execution for every record except the genesis, which Section 8.1 fixes "
    "as concurrent.",
    "The export time is kept in MANIFEST.json only; the genesis states the "
    "export scope and the close states the snapshot bound, so the chains stay "
    "byte-stable across re-exports.",
    "recording_mode 'self' is declared as the weaker evidentiary class and "
    "recording_component is omitted. The rows were written by the UNITARES "
    "server and these records by the exporter; neither is an independent "
    "recorder in the sense of Section 5.2 (no recorder key, and the server may "
    "run under the same operating-system account as the agents).",
    "trust_level is L0 on every record: a UNITARES identity is an attribution "
    "record, not a credential, and no record is signed.",
    "Section 5.3 classification uses only the stored tool name and action, "
    "through the fixed policy named in trust_assignment. A tool_call whose stored "
    "action deletes data carries trust_assignment with downgraded true. Tool "
    "arguments and call destinations are not stored, so other consequential "
    "actions (for example data egress through a model-calling tool) cannot be "
    "recognized; those records are L0 without trust_assignment.",
    "One call can appear as two records. Each call the server dispatches "
    "normally writes an audit.tool_usage row, exported as a tool_call with "
    "unitares_record_kind 'invocation'. A call that stores something (a check-in, "
    "finding, outcome, review request or review message) also leaves that stored "
    "row, exported as its own record with unitares_record_kind 'stored_row'. The "
    "two are not linked, because audit.tool_usage keeps no reference to the row a "
    "call stored; count invocations from the 'invocation' records only.",
    "principal.authority_ref is null: no authorization artifact is recorded. "
    "The basis of authority is stated in the genesis action_detail.",
    "agent_version is '0.0.0' with unitares_agent_version_source 'unknown' when "
    "no valid SemVer harness version was recorded; no version is invented.",
    "tool_call records from tool usage carry parameters_hash = SHA-256 of a "
    "fixed marker, because UNITARES does not store tool arguments "
    "(unitares_parameters_hash_basis 'arguments_not_stored').",
    "parameters_hash for check-ins, findings and outcomes is computed over the "
    "stored fields as exported, not over the original request bytes "
    "(unitares_parameters_hash_basis 'stored_fields').",
    "Findings and review sessions are updated in place; their state fields are "
    "an export-time snapshot (unitares_state_basis), not a history.",
    "An outcome whose verification_source is not agent_reported_tool_result is "
    "a recording attributed to this agent by the server or an external channel, "
    "not a call the agent made; unitares_outcome.recorded_by says which.",
    "A windowed export omits rows outside the window. No Section 8.2 recovery "
    "records are synthesized for the omitted spans.",
    "The close record (session_end, trigger 'export') is synthesized at export "
    "time; it marks the end of the export, not the end of the process.",
    "Identities whose id is not a UUID use agent_id 'urn:unitares:agent:<id>' "
    "and a derived session_id.",
)

OTEL_NOTES = (
    "Spans and events are derived from the stored record, not observed; every "
    "span carries org.cirwel.unitares.provenance = reconstructed_from_record.",
    "The INTERNAL invoke_agent span represents one UNITARES identity. UNITARES "
    "does not run the agent, so this is a reconstruction, not an in-process "
    "observation.",
    "Tool spans end at the audit.tool_usage timestamp, which the server writes "
    "after the call returns (an insert at or after the call's end), and start "
    "latency_ms earlier; a span with no recorded latency has zero length.",
    "gen_ai.conversation.id is never set: UNITARES session ids are governance "
    "bindings, not conversation ids. jsonrpc.request.id and mcp.session.id are "
    "not stored and are omitted.",
    "Failed tool calls are marked as errors with error.type = the stored "
    "error_type; JSON-RPC codes are not stored, so the MCP server-span "
    "exemptions for protocol errors cannot be applied.",
    "Evaluation results are written as gen_ai.evaluation.result LogRecords and "
    "copied as span events on the identity's root span, capped per span by count "
    "and by size; droppedEventsCount says how many copies were left to "
    "logs.jsonl only.",
    "A review evaluation is timed at the review session's last update and "
    "carries its state at export time, so in a windowed export it can fall after "
    "--until; the root span is widened to cover it.",
    "gen_ai.agent.name is not set. The recorded harness type is a product or "
    "framework type name, which the GenAI conventions advise against for this "
    "attribute, so it goes in org.cirwel.unitares.harness.type and the root span "
    "is named invoke_agent.",
    "No content attributes are written unless --otel-content is given; an "
    "explanation is then cut to a bounded length.",
)

SELF_REFERENTIAL_OUTCOMES = ("trajectory_validated", "cirs_resonance")
AGENT_REPORTED = "agent_reported_tool_result"
# The statuses after which a review session has ended, as the server's
# classifier (src/dialectic_outcomes.py TERMINAL_STATUSES) reads them. An
# escalated session is still open: it waits on the operator. timeout and
# abandoned cannot be stored today and are kept as the classifier keeps them.
REVIEW_TERMINAL_STATUSES = ("resolved", "failed", "timeout", "abandoned")
ARGUMENTS_NOT_STORED_MARKER = b"unitares.tool_arguments_not_stored.v1"
RECORD_SOFT_LIMIT = 64 * 1024
RECORD_HARD_LIMIT = 256 * 1024
OTLP_MAX_ITEMS_PER_LINE = 256
OTLP_MAX_LINE_BYTES = 512 * 1024
OTLP_MAX_ROOT_EVENTS = 128
OTLP_MAX_ROOT_EVENT_BYTES = 128 * 1024
OTLP_MAX_EXPLANATION_CHARS = 4096
# src/report_excerpt.py (the credential scrubber) uses possessive quantifiers,
# which the re module accepts from Python 3.11. verify needs no scrubber.
MIN_EXPORT_PYTHON = (3, 11)

# Section 5.3: a tool_call or decision whose action_detail indicates deletion
# of data, payment, production deployment, delegation or egress MUST default to
# L2 or above unless trust_assignment records a downgrade. Only the stored tool
# name and action are known here, so the policy lists the pairs that delete
# data; an action of None matches a single-purpose tool.
TRUST_POLICY = {
    "policy": "unitares.record-export.trust-policy",
    "version": "1",
    "default_trust_level": "L0",
    "consequential": [
        {"tool_name": "agent", "action": "delete", "category": "deletion_of_data"},
        {"tool_name": "delete_agent", "action": None, "category": "deletion_of_data"},
    ],
    "not_classifiable": (
        "Tool arguments and call destinations are not stored, so egress, payment, "
        "deployment and delegation cannot be recognized from a stored row."
    ),
}
TRUST_CLASSIFIER_ID = "urn:unitares:record-export"
RECORD_KIND_INVOCATION = "invocation"
RECORD_KIND_STORED_ROW = "stored_row"
STORED_ROW_NOTE = (
    "This record is a stored row, not a call. When a call the agent made wrote "
    "the row, that call appears as a separate tool_call with unitares_record_kind "
    "'invocation' if its audit.tool_usage row was recorded; the two are not linked."
)

ACTION_TYPES = ("tool_call", "tool_response", "decision", "delegation", "escalation", "error", "lifecycle")
OUTCOMES = ("success", "failure", "timeout", "denied", "escalated")
TRUST_LEVELS = ("L0", "L1", "L2", "L3", "L4")
RECORD_PHASES = ("pre_execution", "post_execution", "concurrent")
PRINCIPAL_TYPES = ("human", "organization", "service", "agent")
LIFECYCLE_EVENTS = (
    "session_start", "session_end", "pause", "resume", "configuration_change",
    "key_rotation", "trust_level_change", "heartbeat", "completeness_statement",
)
ERROR_CATEGORIES = ("transport", "authentication", "authorization", "validation", "timeout", "internal", "external")
DETAIL_REQUIRED = {
    "tool_call": ("tool_name", "parameters_hash"),
    "tool_response": ("tool_name", "response_hash", "parent_call_id"),
    "decision": ("decision_type",),
    "delegation": ("delegate_agent_id", "delegate_trust_level", "task_description_hash"),
    "escalation": ("escalation_reason", "escalation_target"),
    "error": ("error_code", "error_message", "error_category", "recoverable"),
    "lifecycle": ("event",),
}
MANDATORY_FIELDS = (
    "record_id", "timestamp", "agent_id", "principal", "agent_version", "session_id",
    "action_type", "action_detail", "outcome", "trust_level", "parent_record_id",
    "prev_hash", "record_phase",
)

UUID4_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\Z")
UUID_ANY_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\Z")
SEMVER_RE = re.compile(
    r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-((?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*)(?:\.(?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*))*))?"
    r"(?:\+([0-9a-zA-Z-]+(?:\.[0-9a-zA-Z-]+)*))?\Z",
    re.ASCII,
)
HEX64_RE = re.compile(r"^[0-9a-f]{64}\Z")
URI_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:\S+\Z")
TIMESTAMP_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})[Tt ](\d{2}):(\d{2}):(\d{2})(?:\.(\d{1,9}))?"
    r"(Z|z|[+-]\d{2}(?::?\d{2})?)\Z",
    re.ASCII,
)
AGENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@-]{0,199}\Z")
IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,79}\Z")
LOW_CARDINALITY_NAME_RE = re.compile(r"^[a-z][a-z0-9._-]{0,39}\Z")


class ExportError(RuntimeError):
    """A refusal or failure the CLI reports as a message, without a traceback."""


# --- JCS (RFC 8785) -----------------------------------------------------------

_JSON_SHORT_ESCAPES = {0x08: "\\b", 0x09: "\\t", 0x0A: "\\n", 0x0C: "\\f", 0x0D: "\\r", 0x22: '\\"', 0x5C: "\\\\"}


def es_number(value: Any) -> str:
    """ECMAScript Number.prototype.toString for a JSON number (RFC 8785 §3.2.2.3).

    Integers within +/-2**53 print as integers. Anything else is the IEEE 754
    double the value parses to, printed with the shortest round-trip digits
    (Python's repr gives the same digits) under the ECMAScript exponent rules.
    """
    if isinstance(value, bool):
        raise TypeError("a boolean is not a JSON number")
    if isinstance(value, int):
        if abs(value) <= 2 ** 53:
            return str(value)
        try:
            value = float(value)
        except OverflowError:
            raise ValueError("number out of IEEE 754 double range (RFC 8785 §3.2.2.3)") from None
    if not isinstance(value, float):
        raise TypeError(f"not a JSON number: {type(value).__name__}")
    if math.isnan(value) or math.isinf(value):
        raise ValueError("NaN and Infinity are not valid JSON numbers (RFC 8785 §3.2.2.3)")
    if value == 0:
        return "0"
    if value < 0:
        return "-" + es_number(-value)
    text = repr(value)
    mantissa, _, exponent = text.partition("e")
    whole, _, fraction = mantissa.partition(".")
    digits = whole + fraction
    point = len(whole) + (int(exponent) if exponent else 0)
    stripped = digits.lstrip("0")
    point -= len(digits) - len(stripped)
    digits = stripped.rstrip("0")
    k, n = len(digits), point
    if k <= n <= 21:
        return digits + "0" * (n - k)
    if 0 < n <= 21:
        return digits[:n] + "." + digits[n:]
    if -6 < n <= 0:
        return "0." + "0" * (-n) + digits
    e = n - 1
    sign = "+" if e >= 0 else "-"
    head = digits if k == 1 else digits[0] + "." + digits[1:]
    return f"{head}e{sign}{abs(e)}"


def _jcs_string(text: str) -> str:
    out = ['"']
    for ch in text:
        code = ord(ch)
        if 0xD800 <= code <= 0xDFFF:
            raise ValueError("lone surrogate in string (RFC 8785 §3.2.2.2)")
        if code in _JSON_SHORT_ESCAPES:
            out.append(_JSON_SHORT_ESCAPES[code])
        elif code < 0x20:
            out.append(f"\\u{code:04x}")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def _utf16_key(key: str) -> bytes:
    return key.encode("utf-16-be", "surrogatepass")


def _jcs_text(value: Any) -> str:
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, str):
        return _jcs_string(value)
    if isinstance(value, (int, float)):
        return es_number(value)
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(_jcs_text(item) for item in value) + "]"
    if isinstance(value, dict):
        for key in value:
            if not isinstance(key, str):
                raise TypeError("JSON object keys must be strings")
        keys = sorted(value, key=_utf16_key)
        return "{" + ",".join(_jcs_string(k) + ":" + _jcs_text(value[k]) for k in keys) + "}"
    raise TypeError(f"not a JSON value: {type(value).__name__}")


def jcs(value: Any) -> bytes:
    """The RFC 8785 canonical form of a JSON value, as UTF-8 bytes."""
    return _jcs_text(value).encode("utf-8")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def jcs_sha256(value: Any) -> str:
    return sha256_hex(jcs(value))


def trust_policy_digest() -> str:
    return jcs_sha256(TRUST_POLICY)


def consequential_category(tool_name: Any, action: Any) -> Optional[str]:
    """The Section 5.3 category of a stored tool name and action, if the policy lists it."""
    for entry in TRUST_POLICY["consequential"]:
        if tool_name == entry["tool_name"] and (entry["action"] is None or action == entry["action"]):
            return entry["category"]
    return None


def trust_assignment() -> Dict[str, Any]:
    """Section 3.2 trust_assignment for a consequential action kept at L0."""
    return {
        "classifier_id": TRUST_CLASSIFIER_ID,
        "policy_version": f"{TRUST_POLICY['policy']}/{TRUST_POLICY['version']}",
        "policy_digest": trust_policy_digest(),
        "downgraded": True,
    }


# --- identifiers and time -------------------------------------------------------


def derived_uuid4(*parts: str) -> str:
    """A UUIDv4-shaped id derived from SHA-256 of the parts (declared deviation)."""
    digest = bytearray(hashlib.sha256("\x00".join(("unitares.aat.id.v1",) + parts).encode("utf-8")).digest()[:16])
    digest[6] = (digest[6] & 0x0F) | 0x40
    digest[8] = (digest[8] & 0x3F) | 0x80
    h = digest.hex()
    return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}"


def is_uuid(text: Any) -> bool:
    return isinstance(text, str) and bool(UUID_ANY_RE.match(text))


def agent_urn(agent_id: str) -> str:
    if is_uuid(agent_id):
        return "urn:uuid:" + agent_id.lower()
    return "urn:unitares:agent:" + quote(agent_id, safe="")


def session_ref(session_id: Any) -> Optional[str]:
    """A session id as an audit reference: 'csid:' + sha256[:24].

    audit_reference digests keyed ids only; an offline export digests every id
    that is not already a reference, so no raw session id leaves the database.
    """
    if not isinstance(session_id, str) or not session_id:
        return None
    if session_id.startswith("csid:"):
        return session_id
    return "csid:" + hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:24]


def parse_ts(text: Any) -> int:
    """An RFC 3339 timestamp as integer microseconds since the Unix epoch (UTC)."""
    if not isinstance(text, str):
        raise ValueError(f"not a timestamp: {text!r}")
    m = TIMESTAMP_RE.match(text)
    if not m:
        raise ValueError(f"not an RFC 3339 timestamp: {text!r}")
    year, month, day, hour, minute, second, frac, offset = m.groups()
    base = datetime(int(year), int(month), int(day), int(hour), int(minute), int(second), tzinfo=timezone.utc)
    micros = int((frac or "0")[:6].ljust(6, "0"))
    offset_seconds = 0
    if offset not in ("Z", "z"):
        sign = 1 if offset[0] == "+" else -1
        digits = offset[1:].replace(":", "")
        hours, minutes = int(digits[:2]), int(digits[2:4] or 0)
        if hours > 23 or minutes > 59:
            raise ValueError(f"not an RFC 3339 timestamp (offset out of range): {text!r}")
        offset_seconds = sign * (hours * 3600 + minutes * 60)
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    seconds = int((base - epoch).total_seconds()) - offset_seconds
    return seconds * 1_000_000 + micros


def format_ts(micros: int) -> str:
    """UTC RFC 3339 with microseconds and a 'Z' suffix."""
    seconds, rem = divmod(micros, 1_000_000)
    dt = datetime.fromtimestamp(seconds, tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S") + f".{rem:06d}Z"


def unix_nanos(micros: int) -> str:
    return str(micros * 1000)


def utc_now_text() -> str:
    return format_ts(int(datetime.now(timezone.utc).timestamp() * 1_000_000))


# --- credential scrubbing -------------------------------------------------------

_SCRUBBER: Optional[Callable[[str], str]] = None
_SECRET_KEY: Optional["re.Pattern[str]"] = None
REDACTED = "[REDACTED]"  # the scrubber's own placeholder (src/report_excerpt.py)


def scrubber() -> Callable[[str], str]:
    """scrub_credentials from src/report_excerpt.py, loaded by path.

    That module is stdlib only; loading it by file keeps the server's package
    and its dependencies out of this process. Text is hashed after scrubbing
    whether or not content.jsonl is written, so without the scrubber the
    export refuses rather than hash or write unscrubbed text.
    """
    global _SCRUBBER, _SECRET_KEY
    if _SCRUBBER is None:
        problem = python_too_old()
        if problem:
            raise ExportError(problem)
        path = REPO_ROOT / "src" / "report_excerpt.py"
        try:
            spec = importlib.util.spec_from_file_location("unitares_report_excerpt", path)
            if spec is None or spec.loader is None:
                raise ImportError(str(path))
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            # The scrubber's own name rule, anchored at the end of a key, so a
            # structured value is judged by the same words its text form is.
            secret_key = re.compile(r"(?i)" + module._SECRET_NAME + r"\Z")
            _SECRET_KEY = secret_key
            _SCRUBBER = module.scrub_credentials
        except Exception as exc:  # pragma: no cover - depends on install shape
            raise ExportError(
                f"cannot load the credential scrubber from {path} under Python "
                f"{sys.version_info[0]}.{sys.version_info[1]} ({exc}); this checkout "
                "or install may be incomplete"
            ) from exc
    return _SCRUBBER


def python_too_old(version: Tuple[int, ...] = tuple(sys.version_info[:2])) -> Optional[str]:
    """A refusal message when this Python cannot load the scrubber, else None."""
    if tuple(version[:2]) >= MIN_EXPORT_PYTHON:
        return None
    return (
        f"export needs Python {MIN_EXPORT_PYTHON[0]}.{MIN_EXPORT_PYTHON[1]} or later "
        f"(this is {version[0]}.{version[1]}): the credential scrubber in "
        "src/report_excerpt.py uses regular-expression syntax older versions reject. "
        "Run it with a newer python3; 'export verify' works on this version."
    )


def is_secret_key(key: Any) -> bool:
    """True for a mapping key whose name ends in a secret word (the scrubber's rule)."""
    scrubber()
    assert _SECRET_KEY is not None
    return isinstance(key, str) and _SECRET_KEY.search(key) is not None


def scrub_value(value: Any) -> Any:
    """Scrub every string leaf of a JSON value.

    A leaf's text alone loses its key, so `{"password": "hunter2"}` would pass
    the text scrubber untouched. A value under a key whose name ends in a
    secret word (`password`, `api_key`, `token`, ...) is therefore replaced
    whole, whatever its type, unless it is null, a boolean or empty.
    """
    if isinstance(value, str):
        return scrubber()(value)
    if isinstance(value, list):
        return [scrub_value(item) for item in value]
    if isinstance(value, dict):
        out: Dict[Any, Any] = {}
        for key, item in value.items():
            if is_secret_key(key) and not (item is None or isinstance(item, bool) or item in ("", [], {})):
                out[key] = REDACTED
            else:
                out[key] = scrub_value(item)
        return out
    return value


def _content(**fields: Any) -> Dict[str, Any]:
    """Non-empty text fields, scrubbed."""
    out: Dict[str, Any] = {}
    for key, value in fields.items():
        if value is None or value == "" or value == [] or value == {}:
            continue
        out[key] = scrub_value(value)
    return out


# --- what is read ---------------------------------------------------------------

# Allowlists: only these columns are ever selected, and only those present in
# the database (an older schema simply yields fewer fields). Expressions over
# JSON columns name the single key they read.
IDENTITY_COLUMNS = {
    "core.agents": ("id", "label", "status", "created_at", "archived_at", "parent_agent_id", "spawn_reason"),
    "core.identities": (
        "identity_id", "created_at", "status", "parent_agent_id", "spawn_reason",
        "lineage_declared_at", "provisional_lineage", "disabled_at",
    ),
}
STREAM_COLUMNS = {
    "core.checkpoints": ("checkpoint_id", "seq", "prev_checkpoint_id", "recorded_at", "report_excerpt", "provenance"),
    "knowledge.discoveries": (
        "id", "type", "severity", "status", "summary", "details", "tags", "response_to_id",
        "response_type", "closure_class", "closure_evidence", "created_at", "updated_at", "resolved_at",
    ),
    "audit.outcome_events": ("ts", "outcome_id", "session_id", "outcome_type", "outcome_score", "is_bad", "verification_source"),
    "audit.tool_usage": ("ts", "usage_id", "session_id", "tool_name", "latency_ms", "success", "error_type"),
    "core.dialectic_sessions": (
        "session_id", "paused_agent_id", "reviewer_agent_id", "created_at", "updated_at", "status",
        "phase", "session_type", "trigger_source", "dispute_type", "discovery_id", "reason", "topic",
    ),
    "core.dialectic_messages": (
        "message_id", "session_id", "message_type", "timestamp", "agrees", "root_cause",
        "reasoning", "proposed_conditions", "concerns",
    ),
}
# Never selected, whatever the schema holds. tests/test_export_record.py checks
# the generated SQL against this list.
FORBIDDEN_COLUMNS = frozenset({
    "api_key", "api_key_hash", "metadata", "metadata_tsv", "active_session_key", "host_session",
    "client_hint", "signature", "paused_agent_state_json", "observed_metrics",
    "idempotency_key_digest", "request_digest", "accepted_attempt_id", "provenance_chain",
    "search_vector", "eisv_e", "eisv_i", "eisv_s", "eisv_v", "eisv_phi", "eisv_verdict",
    "eisv_coherence", "eisv_regime", "quorum_result", "notes", "purpose",
})
SOURCE_TABLES = tuple(IDENTITY_COLUMNS) + tuple(STREAM_COLUMNS) + ("knowledge.discovery_edges", "audit.events")

SOURCE_KINDS = (
    "checkpoint", "finding", "outcome", "tool_usage", "review_request", "review_message",
)


def sql_literal(value: str) -> str:
    if "\x00" in value:
        raise ExportError("NUL byte in a query value")
    return "'" + value.replace("'", "''") + "'"


def _cols(alias: str, table: str, present: Dict[str, frozenset], wanted: Iterable[str]) -> List[str]:
    have = present.get(table, frozenset())
    out = []
    for column in wanted:
        if column in FORBIDDEN_COLUMNS:  # defensive: allowlists never name these
            raise ExportError(f"refusing to select {table}.{column}")
        if column in have:
            out.append(f"{alias}.{column}")
    return out


def _window(column: str, since: Optional[str], until: Optional[str]) -> str:
    parts = []
    if since:
        parts.append(f"{column} >= {sql_literal(since)}::timestamptz")
    if until:
        parts.append(f"{column} < {sql_literal(until)}::timestamptz")
    return (" AND " + " AND ".join(parts)) if parts else ""


# FETCH_COUNT makes psql read each SELECT through a cursor, 1000 rows at a time,
# and print as it goes, instead of holding the whole result in its own memory.
SESSION_PREAMBLE = """\\set QUIET on
\\set FETCH_COUNT 1000
SET client_encoding = 'UTF8';
SET TimeZone = 'UTC';
SET default_transaction_read_only = on;
SET statement_timeout = '15min';
SET lock_timeout = '15s';
SET application_name = 'unitares-record-export';
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
"""
SESSION_END = "COMMIT;\n"


def present_columns_sql() -> str:
    tables = ", ".join(sql_literal(t) for t in SOURCE_TABLES)
    return (
        SESSION_PREAMBLE
        + "SELECT table_schema || '.' || table_name || E'\\t' || column_name "
        "FROM information_schema.columns "
        f"WHERE table_schema || '.' || table_name IN ({tables}) "
        "ORDER BY 1;\n"
        + SESSION_END
    )


def identity_select(present: Dict[str, frozenset]) -> str:
    """Allowlisted identity columns; the agents row is the anchor."""
    cols = ["a.id AS agent_id"]
    for column in IDENTITY_COLUMNS["core.agents"]:
        if column == "id":
            continue
        if column in present.get("core.agents", frozenset()):
            cols.append(f"a.{column} AS agent_{column}")
    join = ""
    if "core.identities" in present:
        join = " LEFT JOIN core.identities i ON i.agent_id = a.id"
        for column in IDENTITY_COLUMNS["core.identities"]:
            if column in present["core.identities"]:
                cols.append(f"i.{column} AS identity_{column}")
    return f"SELECT {', '.join(cols)} FROM core.agents a{join}"


def identities_sql(present: Dict[str, frozenset], agent_ids: List[str]) -> str:
    ids = ", ".join(sql_literal(a) for a in agent_ids)
    return (
        SESSION_PREAMBLE
        + "SELECT 'identity' || E'\\t' || row_to_json(x)::text FROM ("
        + identity_select(present)
        + f" WHERE a.id IN ({ids})) x ORDER BY x.agent_id COLLATE \"C\";\n"
        + SESSION_END
    )


def activity_sql(present: Dict[str, frozenset], since: str, until: Optional[str], include_self_ref: bool) -> str:
    """Identities with rows in the window, for --all."""
    branches = []
    if "audit.tool_usage" in present:
        branches.append(
            "SELECT agent_id AS agent_id FROM audit.tool_usage WHERE agent_id IS NOT NULL "
            "AND tool_name NOT LIKE 'lease.%'" + _window("ts", since, until)
        )
    if "audit.outcome_events" in present:
        excl = "" if include_self_ref else (
            " AND outcome_type NOT IN (" + ", ".join(sql_literal(t) for t in SELF_REFERENTIAL_OUTCOMES) + ")"
        )
        branches.append(
            "SELECT agent_id AS agent_id FROM audit.outcome_events WHERE true" + excl + _window("ts", since, until)
        )
    if "core.checkpoints" in present and "core.identities" in present:
        branches.append(
            "SELECT i.agent_id AS agent_id FROM core.checkpoints c "
            "JOIN core.identities i ON i.identity_id = c.identity_id WHERE true"
            + _window("c.recorded_at", since, until)
        )
    if "knowledge.discoveries" in present:
        branches.append(
            "SELECT agent_id AS agent_id FROM knowledge.discoveries WHERE true" + _window("created_at", since, until)
        )
    if "core.dialectic_messages" in present:
        branches.append(
            "SELECT agent_id AS agent_id FROM core.dialectic_messages WHERE true"
            + _window('"timestamp"', since, until)
        )
    if "core.dialectic_sessions" in present:
        branches.append(
            "SELECT paused_agent_id AS agent_id FROM core.dialectic_sessions WHERE true"
            + _window("created_at", since, until)
        )
    branches.append("SELECT id AS agent_id FROM core.agents WHERE true" + _window("created_at", since, until))
    activity = " UNION ".join(branches)
    return (
        SESSION_PREAMBLE
        + "SELECT 'identity' || E'\\t' || row_to_json(x)::text FROM ("
        + identity_select(present)
        + f" WHERE a.id IN ({activity})) x ORDER BY x.agent_id COLLATE \"C\";\n"
        + "SELECT 'orphans' || E'\\t' || json_build_object('n', count(*))::text FROM ("
        + activity
        + ") act WHERE act.agent_id IS NOT NULL AND act.agent_id NOT IN (SELECT id FROM core.agents);\n"
        + SESSION_END
    )


def harness_sql(present: Dict[str, frozenset], agent_ids: List[str], until: Optional[str]) -> Optional[str]:
    """Best effort: the latest recorded runtime harness per identity.

    Reads only payload->'runtime_provenance'->'harness' of runtime_observation
    events (s22.runtime_provenance.v1), one row per identity.
    """
    if "audit.events" not in present or not agent_ids:
        return None
    ids = ", ".join(sql_literal(a) for a in agent_ids)
    harness = "e.payload->'runtime_provenance'->'harness'"
    return (
        SESSION_PREAMBLE
        + "SELECT 'harness' || E'\\t' || row_to_json(x)::text FROM ("
        f"SELECT DISTINCT ON (e.agent_id) e.agent_id, {harness}->>'type' AS harness_type, "
        f"{harness}->>'version' AS harness_version, {harness}->>'type_source' AS type_source, "
        f"{harness}->>'version_source' AS version_source "
        f"FROM audit.events e WHERE e.agent_id IN ({ids}) AND e.event_type LIKE 'runtime\\_observation.%' "
        f"AND jsonb_typeof({harness}) = 'object'"
        + _window("e.ts", None, until)
        + " ORDER BY e.agent_id, e.ts DESC) x;\n"
        + SESSION_END
    )


def stream_sql(
    present: Dict[str, frozenset],
    agent_id: str,
    identity_id: Optional[int],
    since: Optional[str],
    until: Optional[str],
    include_self_ref: bool,
) -> str:
    """One identity's rows from every source, in one read-only snapshot.

    Rows come out ordered by (timestamp, source, id) with C collation, the
    order the chain is built in. Counts of what is not mapped come first.
    """
    aid = sql_literal(agent_id)
    branches: List[str] = []
    counts: List[str] = []

    def branch(kind: str, ts: str, rid: str, select: str) -> None:
        branches.append(
            f"SELECT {sql_literal(kind)}::text AS src, x.{ts} AS ts, x.{rid}::text AS id, row_to_json(x)::text AS j "
            f"FROM ({select}) x"
        )

    if "core.checkpoints" in present and identity_id is not None:
        cols = _cols("c", "core.checkpoints", present, STREAM_COLUMNS["core.checkpoints"])
        if {"c.checkpoint_id", "c.recorded_at"} <= set(cols):
            branch(
                "checkpoint", "recorded_at", "checkpoint_id",
                f"SELECT {', '.join(cols)} FROM core.checkpoints c WHERE c.identity_id = {int(identity_id)}"
                + _window("c.recorded_at", since, until),
            )
    if "knowledge.discoveries" in present:
        cols = _cols("d", "knowledge.discoveries", present, STREAM_COLUMNS["knowledge.discoveries"])
        if "knowledge.discovery_edges" in present:
            for name, mine, other in (("superseded_by", "dst_id", "src_id"), ("supersedes", "src_id", "dst_id")):
                cols.append(
                    f"(SELECT coalesce(json_agg(e.{other} ORDER BY e.{other} COLLATE \"C\"), '[]'::json) "
                    f"FROM knowledge.discovery_edges e WHERE e.{mine} = d.id AND e.edge_type = 'supersedes') AS {name}"
                )
        if {"d.id", "d.created_at"} <= set(cols):
            branch(
                "finding", "created_at", "id",
                f"SELECT {', '.join(cols)} FROM knowledge.discoveries d WHERE d.agent_id = {aid}"
                + _window("d.created_at", since, until),
            )
    if "audit.outcome_events" in present:
        cols = _cols("o", "audit.outcome_events", present, STREAM_COLUMNS["audit.outcome_events"])
        if "detail" in present["audit.outcome_events"]:
            cols.append("o.detail->>'prediction_id' AS prediction_id")
        self_ref = "(" + ", ".join(sql_literal(t) for t in SELF_REFERENTIAL_OUTCOMES) + ")"
        excl = "" if include_self_ref else f" AND o.outcome_type NOT IN {self_ref}"
        if {"o.ts", "o.outcome_id"} <= set(cols):
            branch(
                "outcome", "ts", "outcome_id",
                f"SELECT {', '.join(cols)} FROM audit.outcome_events o WHERE o.agent_id = {aid}"
                + excl + _window("o.ts", since, until),
            )
            if not include_self_ref:
                counts.append(
                    "SELECT 'count' || E'\\t' || json_build_object('kind', 'audit.outcome_events.self_referential', "
                    f"'n', count(*))::text FROM audit.outcome_events o WHERE o.agent_id = {aid} "
                    f"AND o.outcome_type IN {self_ref}" + _window("o.ts", since, until) + ";"
                )
    if "audit.tool_usage" in present:
        cols = _cols("t", "audit.tool_usage", present, STREAM_COLUMNS["audit.tool_usage"])
        if "payload" in present["audit.tool_usage"]:
            cols.append("t.payload->>'action' AS action")
        if {"t.ts", "t.usage_id", "t.tool_name"} <= set(cols):
            branch(
                "tool_usage", "ts", "usage_id",
                f"SELECT {', '.join(cols)} FROM audit.tool_usage t WHERE t.agent_id = {aid} "
                "AND t.tool_name NOT LIKE 'lease.%'" + _window("t.ts", since, until),
            )
            counts.append(
                "SELECT 'count' || E'\\t' || json_build_object('kind', 'audit.tool_usage.lease_plane', "
                f"'n', count(*))::text FROM audit.tool_usage t WHERE t.agent_id = {aid} "
                "AND t.tool_name LIKE 'lease.%'" + _window("t.ts", since, until) + ";"
            )
    if "core.dialectic_sessions" in present:
        cols = _cols("s", "core.dialectic_sessions", present, STREAM_COLUMNS["core.dialectic_sessions"])
        has_resolution = "resolution_json" in present["core.dialectic_sessions"]
        if has_resolution:
            cols.append("s.resolution_json->>'action' AS resolution_action")
            # Read for the OTLP evaluation explanation, written only with --otel-content.
            cols.append("s.resolution_json->>'root_cause' AS resolution_root_cause")
            cols.append("s.resolution_json->>'reasoning' AS resolution_reasoning")
        # A session's resolution is not mapped as anyone's decision: the server
        # writes resolution_json (from converged review positions, or when its
        # sweeper or timeout closes the session), so it appears as the state of
        # the subject's review request. Reviewers' own positions are their
        # review messages.
        if {"s.session_id", "s.created_at"} <= set(cols):
            branch(
                "review_request", "created_at", "session_id",
                f"SELECT {', '.join(cols)} FROM core.dialectic_sessions s WHERE s.paused_agent_id = {aid}"
                + _window("s.created_at", since, until),
            )
    if "core.dialectic_messages" in present:
        cols = _cols("m", "core.dialectic_messages", present, STREAM_COLUMNS["core.dialectic_messages"])
        if {"m.message_id", "m.timestamp"} <= set(cols):
            branch(
                "review_message", "timestamp", "message_id",
                f"SELECT {', '.join(cols)} FROM core.dialectic_messages m WHERE m.agent_id = {aid}"
                + _window("m.timestamp", since, until),
            )
    if "audit.events" in present:
        counts.append(
            "SELECT 'events' || E'\\t' || json_build_object('event_type', e.event_type, 'n', count(*))::text "
            f"FROM audit.events e WHERE e.agent_id = {aid}" + _window("e.ts", since, until)
            + " GROUP BY e.event_type ORDER BY e.event_type COLLATE \"C\";"
        )
    script = SESSION_PREAMBLE + "\n".join(counts) + "\n"
    if branches:
        script += (
            "SELECT u.src || E'\\t' || u.j FROM ("
            + " UNION ALL ".join(branches)
            + ") u ORDER BY u.ts, u.src COLLATE \"C\", u.id COLLATE \"C\";\n"
        )
    return script + SESSION_END


# --- reading PostgreSQL through psql --------------------------------------------


class Psql:
    """Runs read-only scripts through psql and yields its output lines.

    The script goes to psql's standard input (no -f), so a wrapper such as the
    Compose shim in scripts/unitares can forward it into a container.
    """

    def __init__(self, psql: str, dsn: str, env: Dict[str, str]):
        self.psql = psql
        self.dsn = dsn
        self.env = env

    def lines(self, script: str) -> Iterator[str]:
        argv = [self.psql, "-X", "-q", "-A", "-t", "-v", "ON_ERROR_STOP=1", "-d", self.dsn]
        try:
            proc = subprocess.Popen(
                argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=self.env,
            )
        except OSError as exc:
            raise ExportError(f"cannot run psql ({self.psql}): {exc}; install a PostgreSQL client or pass --psql") from exc
        errors: List[bytes] = []

        def feed() -> None:
            try:
                assert proc.stdin is not None
                proc.stdin.write(script.encode("utf-8"))
                proc.stdin.close()
            except (BrokenPipeError, OSError):
                pass

        def drain() -> None:
            assert proc.stderr is not None
            errors.append(proc.stderr.read())

        writer = threading.Thread(target=feed, daemon=True)
        reader = threading.Thread(target=drain, daemon=True)
        writer.start()
        reader.start()
        finished = False
        try:
            assert proc.stdout is not None
            for raw in proc.stdout:
                line = raw.decode("utf-8").rstrip("\n")
                if line:
                    yield line
            finished = True
        finally:
            if not finished:
                proc.kill()
            proc.wait()
            writer.join(timeout=5)
            reader.join(timeout=5)
        if proc.returncode != 0:
            detail = b"".join(errors).decode("utf-8", "replace").strip().splitlines()
            tail = " / ".join(detail[-3:]) if detail else f"exit {proc.returncode}"
            raise ExportError(f"psql failed: {tail}")

    def tagged(self, script: str) -> Iterator[Tuple[str, Any]]:
        for line in self.lines(script):
            tag, sep, payload = line.partition("\t")
            if not sep:
                raise ExportError(f"unexpected psql output line: {line[:80]!r}")
            yield tag, json.loads(payload)


def _strip_password(dsn: str) -> Tuple[str, Optional[str]]:
    """The DSN without its password, and the password, which goes in PGPASSWORD.

    A postgresql:// URI's userinfo password and its password query parameter
    are both taken out; the rest of the URI is kept as written. A DSN that
    still names a password afterwards (a key=value string, or an sslpassword
    parameter) is refused: psql's command line is readable by other local
    users through the process list, so no password is put there. URI query
    keys are compared percent-decoded, as libpq reads them.
    """
    refusal = ExportError(
        "the DSN names a password that psql would get on its command line; give it as a "
        "postgresql:// URI, or put the password in PGPASSWORD or a ~/.pgpass file"
    )
    password: Optional[str] = None
    parts = urlsplit(dsn)
    if parts.scheme in ("postgresql", "postgres") and "#" in dsn:
        # urlsplit would cut the URI at '#', leaving the rest (perhaps part of
        # the password) on psql's command line. libpq has no fragments either.
        raise ExportError("the DSN contains '#'; percent-encode it as %23")
    if parts.scheme not in ("postgresql", "postgres"):
        if re.search(r"password\s*=", dsn, re.IGNORECASE):
            raise refusal
        return dsn, None
    userinfo, at, hosts = parts.netloc.rpartition("@")
    if at and ":" in userinfo:
        user, _, secret = userinfo.partition(":")
        parts = parts._replace(netloc=(user + "@" if user else "") + hosts)
        password = unquote(secret)
    kept = []
    for segment in parts.query.split("&") if parts.query else []:
        key, _, value = segment.partition("=")
        name = unquote(key)
        if name == "password":
            password = unquote(value)
        elif "password" in name.lower():
            raise refusal
        else:
            kept.append(segment)
    # Rebuilt by hand: urlunsplit drops the '//' of a URI with an empty
    # authority (postgresql:///governance), which libpq then reads as a
    # database name. A '#' was refused above, so there is no fragment.
    query = "&".join(kept)
    return f"{parts.scheme}://{parts.netloc}{parts.path}" + (f"?{query}" if query else ""), password


def _brew_prefix() -> Path:
    brew = shutil.which("brew") or next(
        (p for p in ("/opt/homebrew/bin/brew", "/usr/local/bin/brew") if os.access(p, os.X_OK)), None
    )
    if not brew:
        raise ExportError("Homebrew is not installed or available on PATH; pass --dsn instead")
    result = subprocess.run(
        [brew, "--prefix"], capture_output=True, text=True, timeout=30,
        env=dict(os.environ, HOMEBREW_NO_AUTO_UPDATE="1", HOMEBREW_NO_ANALYTICS="1"),
    )
    prefix = result.stdout.strip()
    if result.returncode or not prefix.startswith("/") or "\n" in prefix:
        raise ExportError("brew --prefix failed; pass --dsn instead")
    return Path(prefix)


def _homebrew_dsn(prefix: Path) -> str:
    """DB_POSTGRES_URL from the Homebrew native.env, validated as homebrew_services does."""
    path = REPO_ROOT / "scripts" / "install" / "homebrew_services.py"
    spec = importlib.util.spec_from_file_location("unitares_homebrew_services", path)
    if spec is None or spec.loader is None:
        raise ExportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    try:
        config = module.read_config(prefix / "etc" / "unitares" / "native.env")
    except module.Refusal as exc:
        raise ExportError(str(exc)) from exc
    dsn = config.get("DB_POSTGRES_URL")
    if not dsn:
        raise ExportError("native.env has no DB_POSTGRES_URL; pass --dsn instead")
    return dsn


def connect(args: argparse.Namespace) -> Tuple[Psql, str]:
    """psql runner and a description of where the DSN came from (no secrets)."""
    env = dict(os.environ)
    env.setdefault("PGCONNECT_TIMEOUT", "10")
    psql = args.psql
    if args.dsn:
        dsn, source = args.dsn, "--dsn"
    elif args.homebrew:
        prefix = _brew_prefix()
        dsn, source = _homebrew_dsn(prefix), "Homebrew native.env"
        psql = psql or str(prefix / "opt" / "postgresql@17" / "bin" / "psql")
    elif os.environ.get("DB_POSTGRES_URL"):
        dsn, source = os.environ["DB_POSTGRES_URL"], "DB_POSTGRES_URL"
    elif os.environ.get("GOVERNANCE_DATABASE_URL"):
        dsn, source = os.environ["GOVERNANCE_DATABASE_URL"], "GOVERNANCE_DATABASE_URL"
    else:
        dsn, source = DEFAULT_DSN, "default DSN"
    # The password goes to psql's environment, never its argv, for a wrapper
    # named by --psql as well: the Compose shim in scripts/unitares forwards
    # PGPASSWORD into the container by name.
    dsn, password = _strip_password(dsn)
    if password is not None:
        env["PGPASSWORD"] = password
    psql = psql or shutil.which("psql") or "psql"
    return Psql(psql, dsn, env), source


def read_present_columns(db: Psql) -> Dict[str, frozenset]:
    found: Dict[str, set] = {}
    for line in db.lines(present_columns_sql()):
        table, _, column = line.partition("\t")
        found.setdefault(table, set()).add(column)
    return {table: frozenset(columns) for table, columns in found.items()}


class DatabaseSource:
    """The record as read from PostgreSQL, one read-only snapshot per identity."""

    def __init__(self, db: Psql, scope: "Scope"):
        self.db = db
        self.scope = scope
        self.present = read_present_columns(db)
        if "core.agents" not in self.present:
            raise ExportError("core.agents is not readable in this database; is this a UNITARES database?")
        self.notes: List[str] = [
            f"source table not present: {table}" for table in SOURCE_TABLES if table not in self.present
        ]
        self.orphan_agent_ids = 0
        self._harness: Dict[str, Dict[str, Any]] = {}

    def agents(self) -> List[Dict[str, Any]]:
        scope = self.scope
        rows: List[Dict[str, Any]] = []
        if scope.agent_ids:
            for tag, payload in self.db.tagged(identities_sql(self.present, scope.agent_ids)):
                if tag == "identity":
                    rows.append(payload)
            missing = sorted(set(scope.agent_ids) - {r["agent_id"] for r in rows})
            if missing:
                raise ExportError("no identity row for: " + ", ".join(missing))
        else:
            assert scope.since is not None
            for tag, payload in self.db.tagged(
                activity_sql(self.present, scope.since, scope.until, scope.include_self_referential)
            ):
                if tag == "identity":
                    rows.append(payload)
                elif tag == "orphans":
                    self.orphan_agent_ids = int(payload["n"])
        ids = [r["agent_id"] for r in rows]
        for start in range(0, len(ids), 500):
            sql = harness_sql(self.present, ids[start:start + 500], scope.until)
            if sql is None:
                break
            try:
                for tag, payload in self.db.tagged(sql):
                    if tag == "harness":
                        self._harness[payload["agent_id"]] = payload
            except ExportError as exc:
                self.notes.append(f"runtime harness lookup failed; agent_version is 0.0.0 ({exc})")
                break
        return rows

    def harness(self, agent_id: str) -> Optional[Dict[str, Any]]:
        return self._harness.get(agent_id)

    def rows(self, identity: Dict[str, Any], counts: Dict[str, Any]) -> Iterator[Tuple[str, Dict[str, Any]]]:
        scope = self.scope
        identity_id = identity.get("identity_identity_id")
        sql = stream_sql(
            self.present, identity["agent_id"], identity_id, scope.since, scope.until,
            scope.include_self_referential,
        )
        for tag, payload in self.db.tagged(sql):
            if tag == "count":
                counts[payload["kind"]] = counts.get(payload["kind"], 0) + int(payload["n"])
            elif tag == "events":
                by_type = counts.setdefault("audit.events", {})
                by_type[payload["event_type"]] = by_type.get(payload["event_type"], 0) + int(payload["n"])
            else:
                yield tag, payload


# --- building AAT records --------------------------------------------------------


class Scope:
    def __init__(
        self,
        agent_ids: List[str],
        since: Optional[str],
        until: Optional[str],
        include_self_referential: bool = False,
        content: bool = True,
        otel_content: bool = False,
        principal_id: str = DEFAULT_PRINCIPAL_ID,
        deployment: Optional[str] = None,
    ):
        self.agent_ids = agent_ids
        self.since = since
        self.until = until
        self.include_self_referential = include_self_referential
        self.content = content
        self.otel_content = otel_content
        self.principal_id = principal_id
        self.deployment = deployment

    def as_dict(self) -> Dict[str, Any]:
        return {
            "agents": list(self.agent_ids) if self.agent_ids else "all with rows in the window",
            "since": self.since,
            "until": self.until,
            "include_self_referential_outcomes": self.include_self_referential,
            "content_written": self.content,
            "otel_content": self.otel_content,
            "principal_id": self.principal_id,
        }


def unitares_version() -> str:
    try:
        return (REPO_ROOT / "VERSION").read_text().strip() or "unknown"
    except OSError:
        return "unknown"


def _text(value: Any) -> Optional[str]:
    return value if isinstance(value, str) and value != "" else None


def _ident(value: Any) -> Optional[str]:
    return value if isinstance(value, str) and IDENTIFIER_RE.match(value) else None


def _ts_text(value: Any) -> Optional[str]:
    return format_ts(parse_ts(value)) if isinstance(value, str) and value else None


def _source(table: str, row_id: Any) -> Dict[str, str]:
    return {"table": table, "id": str(row_id)}


def _mapped(
    ts: int, table: str, row_id: Any, action_type: str, outcome: str, detail: Dict[str, Any],
    content: Optional[Dict[str, Any]] = None, extra: Optional[Dict[str, Any]] = None,
    otel: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    return {
        "ts": ts, "table": table, "row_id": str(row_id), "action_type": action_type, "outcome": outcome,
        "detail": detail, "content": content or {}, "extra": extra or {}, "otel": otel or {},
    }


def _stored_row() -> Dict[str, str]:
    return {"unitares_record_kind": RECORD_KIND_STORED_ROW, "unitares_record_kind_note": STORED_ROW_NOTE}


_CHECKPOINT_PROVENANCE_KEYS = ("producer", "producer_version", "epistemic_class", "identity_tier", "proof_origin", "transport")


def map_checkpoint(row: Dict[str, Any]) -> Dict[str, Any]:
    provenance = row.get("provenance") if isinstance(row.get("provenance"), dict) else {}
    provenance = {k: provenance[k] for k in _CHECKPOINT_PROVENANCE_KEYS if isinstance(provenance.get(k), str)}
    content = _content(report_excerpt=row.get("report_excerpt"))
    checkpoint = {
        "checkpoint_id": row.get("checkpoint_id"),
        "seq": row.get("seq"),
        "prev_checkpoint_id": row.get("prev_checkpoint_id"),
        "recorded_at": _ts_text(row.get("recorded_at")),
        "provenance": provenance,
    }
    basis = dict(checkpoint, report_excerpt=content.get("report_excerpt"))
    detail = {
        "tool_name": _ident(provenance.get("producer")) or "process_agent_update",
        "parameters_hash": jcs_sha256(basis),
        "unitares_parameters_hash_basis": "stored_fields",
        **_stored_row(),
        "unitares_source": _source("core.checkpoints", row["checkpoint_id"]),
        "unitares_checkpoint": checkpoint,
        "unitares_claim": "check-in text is the agent's own report, not a verified claim",
    }
    return _mapped(parse_ts(row["recorded_at"]), "core.checkpoints", row["checkpoint_id"], "tool_call", "success", detail, content)


def map_finding(row: Dict[str, Any]) -> Dict[str, Any]:
    content = _content(summary=row.get("summary"), details=row.get("details"), closure_evidence=row.get("closure_evidence"))
    finding = {
        "id": row.get("id"),
        "type": row.get("type"),
        "severity": row.get("severity"),
        # Tags are free text the agent supplies, so they are scrubbed too.
        "tags": scrub_value(row.get("tags")) if isinstance(row.get("tags"), list) else [],
        "response_to_id": row.get("response_to_id"),
        "response_type": row.get("response_type"),
        "created_at": _ts_text(row.get("created_at")),
    }
    basis = dict(finding, summary=content.get("summary"), details=content.get("details"))
    state = {
        "status": row.get("status"),
        "closure_class": row.get("closure_class"),
        "updated_at": _ts_text(row.get("updated_at")),
        "resolved_at": _ts_text(row.get("resolved_at")),
        "superseded_by": row.get("superseded_by") if isinstance(row.get("superseded_by"), list) else [],
        "supersedes": row.get("supersedes") if isinstance(row.get("supersedes"), list) else [],
    }
    detail = {
        "tool_name": "store_finding",
        "parameters_hash": jcs_sha256(basis),
        "unitares_parameters_hash_basis": "stored_fields",
        **_stored_row(),
        "unitares_source": _source("knowledge.discoveries", row["id"]),
        "unitares_finding": finding,
        "unitares_finding_state": state,
        "unitares_state_basis": "export_time_snapshot",
    }
    return _mapped(parse_ts(row["created_at"]), "knowledge.discoveries", row["id"], "tool_call", "success", detail, content)


_RECORDED_BY = {AGENT_REPORTED: "agent", "server_observation": "server", "external_signal": "external_channel"}
_EVIDENCE_CLASS = {
    AGENT_REPORTED: "agent_claim",
    "server_observation": "server_observation",
    "external_signal": "external_signal",
}


def map_outcome(row: Dict[str, Any]) -> Dict[str, Any]:
    source = row.get("verification_source")
    outcome_type = row.get("outcome_type")
    score = row.get("outcome_score")
    if isinstance(score, float) and (math.isnan(score) or math.isinf(score)):
        score = None
    work = {
        "outcome_type": outcome_type,
        "is_bad": row.get("is_bad"),
        "score": score,
        "verification_source": source,
        "evidence_class": _EVIDENCE_CLASS.get(source, "unrecorded"),
        "recorded_by": _RECORDED_BY.get(source, "unrecorded"),
    }
    if _text(row.get("prediction_id")):
        work["prediction_id"] = row["prediction_id"]
    if outcome_type in SELF_REFERENTIAL_OUTCOMES:
        work["self_referential"] = True
        work["self_referential_note"] = "the server scoring its own estimate; not a work outcome"
    ref = session_ref(row.get("session_id"))
    basis = {"outcome_id": row.get("outcome_id"), "ts": _ts_text(row.get("ts")), "session_ref": ref, **work}
    detail = {
        "tool_name": "record_result" if source == AGENT_REPORTED else "outcome_event",
        "parameters_hash": jcs_sha256(basis),
        "unitares_parameters_hash_basis": "stored_fields",
        **_stored_row(),
        "unitares_source": _source("audit.outcome_events", row["outcome_id"]),
        "unitares_outcome": work,
    }
    if ref:
        detail["unitares_session_ref"] = ref
    otel = {
        "evaluation": {
            "name": "unitares.outcome",
            "label": outcome_type,
            "score": score,
            "ts": parse_ts(row["ts"]),
            "attributes": {
                "org.cirwel.unitares.verification_source": source or "unrecorded",
                "org.cirwel.unitares.outcome.is_bad": bool(row.get("is_bad")),
                "org.cirwel.unitares.outcome.recorded_by": work["recorded_by"],
            },
        }
    }
    if work.get("self_referential"):
        otel["evaluation"]["attributes"]["org.cirwel.unitares.outcome.self_referential"] = True
    return _mapped(parse_ts(row["ts"]), "audit.outcome_events", row["outcome_id"], "tool_call", "success", detail, otel=otel)


def map_tool_usage(row: Dict[str, Any]) -> Dict[str, Any]:
    latency = row.get("latency_ms")
    latency = latency if isinstance(latency, int) and not isinstance(latency, bool) and latency >= 0 else None
    success = row.get("success") is not False
    ref = session_ref(row.get("session_id"))
    usage = {
        "action": _ident(row.get("action")),
        "success": success,
        "error_type": _text(row.get("error_type")),
        "latency_ms": latency,
        "ts_basis": "database insert time, written after the call returned",
    }
    detail = {
        "tool_name": row.get("tool_name"),
        "parameters_hash": sha256_hex(ARGUMENTS_NOT_STORED_MARKER),
        "unitares_parameters_hash_basis": "arguments_not_stored",
        "unitares_record_kind": RECORD_KIND_INVOCATION,
        "unitares_source": _source("audit.tool_usage", row["usage_id"]),
        "unitares_tool_usage": usage,
    }
    if ref:
        detail["unitares_session_ref"] = ref
    extra: Dict[str, Any] = {"latency_ms": latency} if latency is not None else {}
    category = consequential_category(row.get("tool_name"), usage["action"])
    if category:
        # Kept at L0 (see DECLARED_DEVIATIONS); Section 5.3 then requires the
        # downgrade to be recorded.
        detail["unitares_consequential_category"] = category
        extra["trust_assignment"] = trust_assignment()
    end = parse_ts(row["ts"])
    otel = {
        "span": {
            "tool": row.get("tool_name"),
            "start": end - (latency or 0) * 1000,
            "end": end,
            "error_type": None if success else (usage["error_type"] or "_OTHER"),
            "session_ref": ref,
            "action": usage["action"],
            "latency_recorded": latency is not None,
        }
    }
    return _mapped(end, "audit.tool_usage", row["usage_id"], "tool_call", "success" if success else "failure", detail, extra=extra, otel=otel)


def _review_target(session_id: str) -> str:
    return "urn:unitares:dialectic:" + quote(str(session_id), safe="")


def map_review_request(row: Dict[str, Any]) -> Dict[str, Any]:
    trigger = row.get("trigger_source")
    content = _content(reason=row.get("reason"), topic=row.get("topic"))
    review = {
        "session_id": row.get("session_id"),
        "session_type": row.get("session_type"),
        "trigger_source": trigger,
        "dispute_type": row.get("dispute_type"),
        "discovery_id": row.get("discovery_id"),
        "reviewer_agent_id": agent_urn(row["reviewer_agent_id"]) if _text(row.get("reviewer_agent_id")) else None,
        "status": row.get("status"),
        "phase": row.get("phase"),
        "resolution_action": row.get("resolution_action"),
        "updated_at": _ts_text(row.get("updated_at")),
    }
    terminal = row.get("status") in REVIEW_TERMINAL_STATUSES
    if terminal:
        # resolution_json is written by the server, from converged review
        # positions or when its sweeper or timeout closes the session.
        review["resolution_recorded_by"] = "server"
    detail = {
        "escalation_reason": "review_requested" if trigger in (None, "", "manual") else "review_triggered",
        "escalation_target": _review_target(row["session_id"]),
        **_stored_row(),
        "unitares_source": _source("core.dialectic_sessions", row["session_id"]),
        "unitares_review": review,
        "unitares_state_basis": "export_time_snapshot",
    }
    otel: Dict[str, Any] = {}
    if terminal and _text(row.get("updated_at")):
        label = row.get("resolution_action") if _ident(row.get("resolution_action")) else row.get("status")
        explanation = "\n".join(
            scrubber()(row[k]) for k in ("resolution_root_cause", "resolution_reasoning") if _text(row.get(k))
        )
        if len(explanation) > OTLP_MAX_EXPLANATION_CHARS:
            explanation = explanation[:OTLP_MAX_EXPLANATION_CHARS] + " [truncated]"
        otel["evaluation"] = {
            "name": "unitares.review",
            "label": label,
            "score": None,
            "ts": parse_ts(row["updated_at"]),
            "attributes": {
                "org.cirwel.unitares.review.session_id": str(row["session_id"]),
                "org.cirwel.unitares.review.status": str(row["status"]),
                "org.cirwel.unitares.review.recorded_by": "server",
                "org.cirwel.unitares.state_basis": "export_time_snapshot",
            },
            "explanation": explanation or None,
        }
    return _mapped(parse_ts(row["created_at"]), "core.dialectic_sessions", row["session_id"], "escalation", "success", detail, content, otel=otel)


def map_review_message(row: Dict[str, Any]) -> Dict[str, Any]:
    content = _content(
        root_cause=row.get("root_cause"), reasoning=row.get("reasoning"),
        proposed_conditions=row.get("proposed_conditions"), concerns=row.get("concerns"),
    )
    detail = {
        "decision_type": "review_position",
        **_stored_row(),
        "unitares_source": _source("core.dialectic_messages", row["message_id"]),
        "unitares_review_message": {
            "session_id": row.get("session_id"),
            "message_id": row.get("message_id"),
            "message_type": row.get("message_type"),
            "agrees": row.get("agrees"),
        },
    }
    return _mapped(parse_ts(row["timestamp"]), "core.dialectic_messages", row["message_id"], "decision", "success", detail, content)


MAPPERS: Dict[str, Callable[[Dict[str, Any]], Dict[str, Any]]] = {
    "checkpoint": map_checkpoint,
    "finding": map_finding,
    "outcome": map_outcome,
    "tool_usage": map_tool_usage,
    "review_request": map_review_request,
    "review_message": map_review_message,
}


# verify reads these as they are (the content digest is matched against
# content.jsonl, the source names the table), so truncation must leave them.
_NEVER_TRUNCATED = frozenset({"unitares_truncated_fields", "unitares_content_sha256", "unitares_source"})


def _fit_record(record: Dict[str, Any]) -> bytes:
    """JCS bytes of a record, with unitares_* detail fields truncated past 64 KB."""
    data = jcs(record)
    if len(data) <= RECORD_SOFT_LIMIT:
        return data
    detail = record["action_detail"]
    truncated: List[str] = []
    candidates = sorted(
        (k for k in detail if k.startswith("unitares_") and k not in _NEVER_TRUNCATED),
        key=lambda k: -len(jcs(detail[k])),
    )
    for key in candidates:
        body = jcs(detail[key])
        stub = {"unitares_truncated": True, "sha256": sha256_hex(body), "bytes": len(body)}
        if len(jcs(stub)) >= len(body):
            continue  # replacing it would not make the record smaller
        detail[key] = {"unitares_truncated": True, "sha256": sha256_hex(body), "bytes": len(body)}
        truncated.append(key)
        detail["unitares_truncated_fields"] = sorted(truncated)
        data = jcs(record)
        if len(data) <= RECORD_SOFT_LIMIT:
            return data
    if len(data) > RECORD_HARD_LIMIT:
        raise ExportError(f"record {record['record_id']} exceeds 256 KB after truncation")
    return data


class ChainWriter:
    """One identity's AAT session: genesis, mapped records, close."""

    def __init__(self, identity: Dict[str, Any], harness: Optional[Dict[str, Any]], scope: Scope):
        self.identity = identity
        self.scope = scope
        agent_id = identity["agent_id"]
        self.agent_id = agent_id
        self.agent_urn = agent_urn(agent_id)
        lowered = agent_id.lower()
        self.session_id = lowered if UUID4_RE.match(lowered) else derived_uuid4("session", agent_id)
        version = harness.get("harness_version") if harness else None
        if isinstance(version, str) and SEMVER_RE.match(version):
            self.agent_version = version
            self.version_source = str((harness or {}).get("version_source") or "recorded")
        else:
            self.agent_version = "0.0.0"
            self.version_source = "unknown"
        self.harness = harness
        self.principal = {
            "principal_type": "human",
            "principal_id": scope.principal_id,
            "authority_ref": None,
        }
        self.lines: List[bytes] = []
        self.prev_hash: Optional[str] = None
        self.prev_record_id: Optional[str] = None
        self.last_ts: Optional[int] = None
        self.first_ts: Optional[int] = None
        self.session_digest = hashlib.sha256()
        self.count = 0
        self.scope_key = json.dumps([scope.since, scope.until, scope.include_self_referential])

    def _base(self, record_id: str, ts: int, action_type: str, detail: Dict[str, Any], outcome: str, phase: str) -> Dict[str, Any]:
        if self.last_ts is not None and ts < self.last_ts:
            raise ExportError(f"timestamps went backwards in the chain for {self.agent_id}")
        record = {
            "record_id": record_id,
            "timestamp": format_ts(ts),
            "agent_id": self.agent_urn,
            "principal": dict(self.principal),
            "agent_version": self.agent_version,
            "session_id": self.session_id,
            "action_type": action_type,
            "action_detail": detail,
            "outcome": outcome,
            "trust_level": "L0",
            "parent_record_id": self.prev_record_id,
            "prev_hash": self.prev_hash,
            "record_phase": phase,
        }
        return record

    def _append(self, record: Dict[str, Any], ts: int) -> bytes:
        data = _fit_record(record)
        if self.prev_hash is not None:
            self.session_digest.update(bytes.fromhex(self.prev_hash))
        self.prev_hash = sha256_hex(data)
        self.prev_record_id = record["record_id"]
        self.last_ts = ts
        if self.first_ts is None:
            self.first_ts = ts
        self.count += 1
        return data

    def genesis(self, first_row_ts: Optional[int]) -> Tuple[bytes, str, Dict[str, Any]]:
        ident = self.identity
        created = ident.get("identity_created_at") or ident.get("agent_created_at")
        candidates = [parse_ts(created)] if _text(created) else []
        if first_row_ts is not None:
            candidates.append(first_row_ts)
        if not candidates and self.scope.until:
            candidates.append(parse_ts(self.scope.until))
        if not candidates:
            raise ExportError(f"no timestamp is known for identity {self.agent_id}")
        ts = min(candidates)
        parent = ident.get("identity_parent_agent_id") or ident.get("agent_parent_agent_id")
        record_id = derived_uuid4("genesis", self.agent_id, self.scope_key)
        harness = None
        if self.harness:
            harness = {
                "type": self.harness.get("harness_type"),
                "version": self.harness.get("harness_version"),
                "type_source": self.harness.get("type_source"),
                "version_source": self.harness.get("version_source"),
            }
        detail = {
            "event": "session_start",
            "trigger": "export_reconstruction",
            "recording_mode": "self",
            "unitares_profile": AAT_PROFILE,
            "unitares_export": {
                "exporter": EXPORTER_NAME,
                "exporter_version": EXPORTER_VERSION,
                "unitares_version": unitares_version(),
                "scope": {
                    "since": self.scope.since,
                    "until": self.scope.until,
                    "include_self_referential_outcomes": self.scope.include_self_referential,
                },
                "spec": SPEC_PINS["aat"]["name"],
            },
            "unitares_identity": {
                "agent_id": self.agent_id,
                "created_at": _ts_text(created),
                "status": ident.get("identity_status") or ident.get("agent_status"),
                "archived_at": _ts_text(ident.get("agent_archived_at")),
                "disabled_at": _ts_text(ident.get("identity_disabled_at")),
                "spawn_reason": ident.get("identity_spawn_reason") or ident.get("agent_spawn_reason"),
                "lineage_declared_at": _ts_text(ident.get("identity_lineage_declared_at")),
                "provisional_lineage": ident.get("identity_provisional_lineage"),
            },
            "unitares_parent_agent_id": agent_urn(parent) if _text(parent) else None,
            "unitares_lineage_note": (
                "Lineage is declared by the agent or its harness. It names a predecessor "
                "process; it grants no authority and is not a delegation record."
            ),
            "unitares_agent_version_source": self.version_source,
            "unitares_harness": harness,
            "unitares_authority_basis": (
                "The agent acted within a UNITARES deployment run by the principal named "
                "here. No authorization artifact is recorded, so authority_ref is null."
            ),
            "unitares_recorder": (
                "The UNITARES server wrote the source rows and this exporter wrote these "
                "records from them. Neither holds a recorder key; recording_mode 'self' is "
                "the weaker evidentiary class (Section 5.1), not a claim that the agent "
                "process wrote these records."
            ),
            "unitares_trust_level_basis": (
                "L0: a UNITARES identity is an attribution record, not a credential; no "
                "key is bound to it and these records are unsigned. A consequential "
                "action recognized by unitares_trust_policy (Section 5.3) carries "
                "trust_assignment with downgraded true; its policy_digest is the "
                "SHA-256 of the JCS form of that policy."
            ),
            "unitares_trust_policy": json.loads(json.dumps(TRUST_POLICY)),
            "unitares_content_split": CONTENT_STATEMENT,
            "unitares_declared_deviations": list(DECLARED_DEVIATIONS),
        }
        content = _content(label=ident.get("agent_label"))
        if content:
            detail["unitares_content_sha256"] = jcs_sha256(content)
        record = self._base(record_id, ts, "lifecycle", detail, "success", "concurrent")
        return self._append(record, ts), record_id, content

    def add(self, mapped: Dict[str, Any]) -> Tuple[bytes, str]:
        record_id = derived_uuid4("row", mapped["table"], mapped["row_id"])
        detail = dict(mapped["detail"])
        content = mapped["content"]
        if content:
            digest = jcs_sha256(content)
            detail["unitares_content_sha256"] = digest
            if mapped["action_type"] == "decision":
                detail["reasoning_hash"] = digest
            elif mapped["action_type"] == "escalation":
                detail["context_hash"] = digest
        record = self._base(record_id, mapped["ts"], mapped["action_type"], detail, mapped["outcome"], "post_execution")
        record.update(mapped["extra"])
        return self._append(record, mapped["ts"]), record_id

    def close(self) -> Tuple[bytes, str]:
        assert self.last_ts is not None and self.prev_hash is not None
        as_of = parse_ts(self.scope.until) if self.scope.until else self.last_ts
        ts = max(as_of, self.last_ts)
        record_id = derived_uuid4("close", self.agent_id, self.scope_key)
        self.session_digest.update(bytes.fromhex(self.prev_hash))
        detail = {
            "event": "session_end",
            "trigger": "export",
            "session_outcome": "unknown",
            "session_hash": self.session_digest.hexdigest(),
            "record_count": self.count + 1,
            "duration_ms": (ts - (self.first_ts or ts)) // 1000,
            "unitares_snapshot_as_of": format_ts(ts),
            "unitares_completeness": COMPLETENESS_STATEMENT,
            "unitares_close_note": "This close record marks the end of the export, not the end of the process.",
        }
        record = self._base(record_id, ts, "lifecycle", detail, "success", "post_execution")
        # Section 8.3: session_hash covers prev_hash(1)..prev_hash(N), the close's own
        # included, so the digest is updated before _append (which would add it again).
        data = jcs(record)
        if len(data) > RECORD_SOFT_LIMIT:
            raise ExportError("close record exceeds 64 KB")
        self.prev_hash = sha256_hex(data)
        self.prev_record_id = record_id
        self.last_ts = ts
        self.count += 1
        return data, record_id


# --- OTLP/JSON -------------------------------------------------------------------


def _hex_id(prefix: str, key: str, size: int) -> str:
    raw = bytearray(hashlib.sha256(f"unitares.otel.{prefix}.v1\x00{key}".encode("utf-8")).digest()[:size])
    if not any(raw):
        raw[-1] = 1
    return raw.hex()


def trace_id_for(agent_id: str) -> str:
    return _hex_id("trace", agent_id, 16)


def span_id_for(record_id: str) -> str:
    return _hex_id("span", record_id, 8)


def any_value(value: Any) -> Dict[str, Any]:
    if isinstance(value, bool):
        return {"boolValue": value}
    if isinstance(value, int):
        return {"intValue": str(value)}
    if isinstance(value, float):
        return {"doubleValue": value}
    return {"stringValue": str(value)}


def attributes(pairs: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [{"key": k, "value": any_value(v)} for k, v in pairs.items() if v is not None]


def otel_resource(scope: Scope) -> Dict[str, Any]:
    attrs: Dict[str, Any] = {"service.name": EXPORTER_NAME}
    if scope.deployment:
        attrs["org.cirwel.unitares.deployment"] = scope.deployment
    return {"attributes": attributes(attrs)}


def otel_scope() -> Dict[str, Any]:
    return {
        "name": "unitares.export",
        "version": unitares_version(),
        "attributes": attributes({
            "org.cirwel.unitares.semconv_genai_version": SPEC_PINS["otel_genai"]["version"],
            "org.cirwel.unitares.semconv_core_version": SPEC_PINS["otel_genai"]["core_semconv_version"],
        }),
    }


class OtelWriter:
    """One identity's trace: an INTERNAL invoke_agent root and SERVER tool spans."""

    def __init__(self, identity: Dict[str, Any], harness: Optional[Dict[str, Any]], scope: Scope,
                 emit_traces: Callable[[bytes], None], emit_logs: Callable[[bytes], None]):
        self.scope = scope
        self.agent_id = identity["agent_id"]
        self.trace_id = trace_id_for(self.agent_id)
        self.root_span_id = ""
        self.root_record_id = ""
        self.parent = identity.get("identity_parent_agent_id") or identity.get("agent_parent_agent_id")
        # The harness type ('claude', 'codex', ...) is a product or framework
        # type name, which the GenAI registry says not to use as
        # gen_ai.agent.name, so it is kept in a UNITARES attribute instead.
        name = (harness or {}).get("harness_type")
        self.harness_type = name if isinstance(name, str) and LOW_CARDINALITY_NAME_RE.match(name) else None
        self.emit_traces = emit_traces
        self.emit_logs = emit_logs
        self.spans: List[Dict[str, Any]] = []
        self.logs: List[Dict[str, Any]] = []
        self.root_events: List[Dict[str, Any]] = []
        self.root_event_bytes = 0
        self.dropped_events = 0
        self.start: Optional[int] = None
        self.end: Optional[int] = None
        self.counts = {"spans": 0, "log_records": 0}

    def _widen(self, start: int, end: int) -> None:
        self.start = start if self.start is None else min(self.start, start)
        self.end = end if self.end is None else max(self.end, end)

    def root(self, record_id: str, ts: int) -> None:
        self.root_record_id = record_id
        self.root_span_id = span_id_for(record_id)
        self._widen(ts, ts)

    def _line(self, items: List[Dict[str, Any]], signal: str) -> bytes:
        if signal == "traces":
            body = {"resourceSpans": [{"resource": otel_resource(self.scope), "scopeSpans": [{"scope": otel_scope(), "spans": items}]}]}
        else:
            body = {"resourceLogs": [{"resource": otel_resource(self.scope), "scopeLogs": [{"scope": otel_scope(), "logRecords": items}]}]}
        return jcs(body)

    def _flush(self, signal: str, force: bool = False) -> None:
        items = self.spans if signal == "traces" else self.logs
        emit = self.emit_traces if signal == "traces" else self.emit_logs
        while items and (force or len(items) >= OTLP_MAX_ITEMS_PER_LINE):
            take = min(len(items), OTLP_MAX_ITEMS_PER_LINE)
            line = self._line(items[:take], signal)
            while len(line) > OTLP_MAX_LINE_BYTES and take > 1:
                take = max(1, take // 2)
                line = self._line(items[:take], signal)
            if len(line) > OTLP_MAX_LINE_BYTES:
                raise ExportError("an OTLP item exceeds the line size limit")
            emit(line)
            del items[:take]

    def _common(self, record_id: str) -> Dict[str, Any]:
        return {
            "org.cirwel.unitares.provenance": "reconstructed_from_record",
            "org.cirwel.unitares.aat.record_id": record_id,
        }

    def add(self, record_id: str, mapped: Dict[str, Any], content: Dict[str, Any]) -> None:
        span = mapped["otel"].get("span")
        if span:
            attrs = {
                "mcp.method.name": "tools/call",
                "gen_ai.operation.name": "execute_tool",
                "gen_ai.tool.name": span["tool"],
                "error.type": span["error_type"],
                "org.cirwel.unitares.tool.action": span["action"],
                "org.cirwel.unitares.session_ref": span["session_ref"],
                "org.cirwel.unitares.latency_recorded": span["latency_recorded"],
                **self._common(record_id),
            }
            item = {
                "traceId": self.trace_id,
                "spanId": span_id_for(record_id),
                "parentSpanId": self.root_span_id,
                "name": f"tools/call {span['tool']}",
                "kind": 2,
                "startTimeUnixNano": unix_nanos(span["start"]),
                "endTimeUnixNano": unix_nanos(span["end"]),
                "attributes": attributes(attrs),
            }
            if span["error_type"]:
                item["status"] = {"code": 2, "message": str(span["error_type"])}
            self.spans.append(item)
            self.counts["spans"] += 1
            self._widen(span["start"], span["end"])
            self._flush("traces")
        else:
            self._widen(mapped["ts"], mapped["ts"])
        evaluation = mapped["otel"].get("evaluation")
        if evaluation:
            attrs = {
                "gen_ai.evaluation.name": evaluation["name"],
                "gen_ai.evaluation.score.label": evaluation["label"],
                "gen_ai.evaluation.score.value": float(evaluation["score"]) if isinstance(evaluation["score"], (int, float)) and not isinstance(evaluation["score"], bool) else None,
                **evaluation["attributes"],
                **self._common(record_id),
            }
            if self.scope.otel_content and evaluation.get("explanation"):
                attrs["gen_ai.evaluation.explanation"] = evaluation["explanation"]
            encoded = attributes(attrs)
            when = unix_nanos(evaluation["ts"])
            # A review is timed at its session's last update, which can be later
            # than every row of the identity; the root span must still cover it.
            self._widen(evaluation["ts"], evaluation["ts"])
            self.logs.append({
                "timeUnixNano": when,
                "severityNumber": 9,
                "eventName": "gen_ai.evaluation.result",
                "traceId": self.trace_id,
                "spanId": self.root_span_id,
                "attributes": encoded,
            })
            self.counts["log_records"] += 1
            self._flush("logs")
            event = {"timeUnixNano": when, "name": "gen_ai.evaluation.result", "attributes": encoded}
            size = len(jcs(event))
            if (len(self.root_events) < OTLP_MAX_ROOT_EVENTS
                    and self.root_event_bytes + size <= OTLP_MAX_ROOT_EVENT_BYTES):
                self.root_events.append(event)
                self.root_event_bytes += size
            else:
                self.dropped_events += 1

    def finish(self) -> None:
        assert self.start is not None and self.end is not None
        attrs = {
            "gen_ai.operation.name": "invoke_agent",
            "org.cirwel.unitares.agent.uuid": self.agent_id,
            "org.cirwel.unitares.parent_agent_uuid": self.parent if _text(self.parent) else None,
            "org.cirwel.unitares.harness.type": self.harness_type,
            **self._common(self.root_record_id),
        }
        root = {
            "traceId": self.trace_id,
            "spanId": self.root_span_id,
            "name": "invoke_agent",
            "kind": 1,
            "startTimeUnixNano": unix_nanos(self.start),
            "endTimeUnixNano": unix_nanos(self.end),
            "attributes": attributes(attrs),
        }
        if self.root_events:
            root["events"] = self.root_events
        if self.dropped_events:
            root["droppedEventsCount"] = self.dropped_events
        self.spans.append(root)
        self.counts["spans"] += 1
        self._flush("traces", force=True)
        self._flush("logs", force=True)


# --- the bundle ------------------------------------------------------------------

COLLECTOR_REPLAY_YAML = """\
# Sample OpenTelemetry Collector configuration that replays this bundle's
# OTLP/JSON files into a tracing backend. Run the Collector from the bundle
# directory, or replace the include paths with absolute ones.
#
# - otlp_json_file is an alpha receiver; older Collector releases name it
#   otlpjsonfile. Its defaults would skip a file written before start
#   (start_at: end), split long lines (max_log_size: 1MiB), and stamp
#   log.file.name on every span (include_file_name: true); all three are set
#   here.
# - The endpoint below is a placeholder. Jaeger, Tempo and Phoenix take OTLP
#   gRPC on 4317. Langfuse takes OTLP over HTTP only; use an otlphttp exporter
#   for it. Backends that store traces only drop the logs pipeline; the
#   evaluation results are also copied as span events on each root span.
receivers:
  otlp_json_file/traces:
    include: ["./otel/traces.jsonl"]
    start_at: beginning
    include_file_name: false
    max_log_size: 16MiB
  otlp_json_file/logs:
    include: ["./otel/logs.jsonl"]
    start_at: beginning
    include_file_name: false
    max_log_size: 16MiB
exporters:
  otlp:
    endpoint: "localhost:4317"
    tls:
      insecure: true
service:
  pipelines:
    traces:
      receivers: [otlp_json_file/traces]
      exporters: [otlp]
    logs:
      receivers: [otlp_json_file/logs]
      exporters: [otlp]
"""


class PrivateFile:
    """A new 0600 file written once, with a running digest and line count."""

    def __init__(self, path: Path):
        if path.is_symlink():
            raise ExportError(f"refusing to write through a symlink: {path}")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(path, flags, 0o600)
        except FileExistsError as exc:
            raise ExportError(f"refusing to overwrite {path}") from exc
        os.fchmod(fd, 0o600)
        self.handle = os.fdopen(fd, "wb")
        self.digest = hashlib.sha256()
        self.bytes = 0
        self.lines = 0

    def line(self, data: bytes) -> None:
        payload = data + b"\n"
        self.handle.write(payload)
        self.digest.update(payload)
        self.bytes += len(payload)
        self.lines += 1

    def write(self, data: bytes) -> None:
        self.handle.write(data)
        self.digest.update(data)
        self.bytes += len(data)
        self.lines += data.count(b"\n")

    def close(self) -> Dict[str, Any]:
        self.handle.flush()
        os.fsync(self.handle.fileno())
        self.handle.close()
        return {"sha256": self.digest.hexdigest(), "bytes": self.bytes, "lines": self.lines}


def _private_dir(path: Path) -> None:
    if path.is_symlink():
        raise ExportError(f"refusing a symlinked directory: {path}")
    if path.exists() and not path.is_dir():
        raise ExportError(f"not a directory: {path}")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path, 0o700)


_BUNDLE_FILES = ("MANIFEST.json", "content.jsonl", "otel/traces.jsonl", "otel/logs.jsonl", "otel/collector-replay.yaml")


def _previous_export_files(out: Path) -> List[Path]:
    """The files a previous export in ``out`` wrote, as its MANIFEST.json lists them.

    The manifest itself is included. Only paths this exporter writes are
    accepted, so a manifest cannot direct the cleanup outside the bundle. A
    MANIFEST.json this exporter did not write is refused, not replaced.
    """
    path = out / "MANIFEST.json"
    if not path.exists() and not path.is_symlink():
        return []
    advice = "remove it or choose a new directory"
    try:
        manifest = json.loads(_read_regular(path))
    except (OSError, ValueError, RecursionError, ExportError) as exc:
        raise ExportError(f"cannot read the previous export's manifest {path}: {exc}; {advice}") from exc
    files = manifest.get("files") if isinstance(manifest, dict) else None
    if not isinstance(manifest, dict) or manifest.get("schema") != MANIFEST_SCHEMA or not isinstance(files, dict):
        raise ExportError(f"{path} is not a manifest this exporter wrote; {advice}")
    for rel in files:
        if not _bundle_path_ok(rel):
            raise ExportError(f"{path} lists a path this exporter does not write: {str(rel)[:120]!r}; {advice}")
    return [path] + [out / rel for rel in sorted(files)]


def prepare_out_dir(out: Path, force: bool, planned: Iterable[str] = ()) -> None:
    """Make ``out`` ready for a bundle whose files are ``planned`` (paths relative to it).

    With ``force``, the files the previous export's MANIFEST.json lists are
    removed and nothing else. Every check runs before the first removal, so a
    refusal leaves the directory as it was.
    """
    if out.is_symlink():
        raise ExportError(f"refusing a symlinked output directory: {out}")
    if out.exists():
        if not out.is_dir():
            raise ExportError(f"{out} exists and is not a directory")
        if any(out.iterdir()):
            if not force:
                raise ExportError(f"{out} is not empty; choose a new directory or pass --force")
            for sub in ("aat", "otel"):
                if (out / sub).is_symlink():
                    raise ExportError(f"refusing a symlinked directory: {out / sub}")
                # Checked here, before any removal: _private_dir would refuse
                # it only after the previous export's files were gone.
                if (out / sub).exists() and not (out / sub).is_dir():
                    raise ExportError(f"not a directory: {out / sub}")
            previous = _previous_export_files(out)
            for target in previous:
                if target.is_symlink():
                    raise ExportError(f"refusing to replace a symlink: {target}")
                if target.exists() and not target.is_file():
                    raise ExportError(f"refusing to replace {target}: it is not a regular file")
            owned = set(previous)
            for rel in planned:
                target = out / rel
                if target not in owned and (target.exists() or target.is_symlink()):
                    raise ExportError(
                        f"{target} exists and is not listed in the previous export's MANIFEST.json; "
                        "remove it or choose a new directory"
                    )
            for target in previous:
                if target.is_file():
                    target.unlink()
    _private_dir(out)
    _private_dir(out / "aat")
    _private_dir(out / "otel")


def _exportable_agent_id(agent_id: Any) -> bool:
    """False for an id that is empty, too long, or has control characters; such an identity is skipped."""
    return bool(agent_id) and len(agent_id) <= 200 and not any(ord(c) < 0x20 or ord(c) == 0x7F for c in agent_id)


def _agent_file(agent_id: str) -> str:
    if is_uuid(agent_id):
        return f"aat/{agent_id.lower()}.jsonl"
    return f"aat/agent-{hashlib.sha256(agent_id.encode('utf-8')).hexdigest()[:24]}.jsonl"


def export_bundle(source: Any, scope: Scope, out: Path, force: bool = False,
                  exported_at: Optional[str] = None, dsn_source: Optional[str] = None,
                  progress: Optional[Callable[[str], None]] = None) -> Dict[str, Any]:
    """Write the bundle from a record source and return the manifest.

    ``source`` provides agents(), harness(agent_id), rows(identity, counts)
    and notes; DatabaseSource reads PostgreSQL, and the tests pass fixtures.
    """
    identities = sorted(source.agents(), key=lambda r: r["agent_id"])
    if not identities:
        raise ExportError("no identity matches this scope; nothing to export")
    # content.jsonl is reserved even with --no-content: one this exporter did
    # not write, left beside the bundle, would read as part of it.
    planned = list(_BUNDLE_FILES)
    planned += [_agent_file(i["agent_id"]) for i in identities if _exportable_agent_id(i["agent_id"])]
    prepare_out_dir(out, force, planned)
    files: Dict[str, Dict[str, Any]] = {}
    content_file = PrivateFile(out / "content.jsonl") if scope.content else None
    traces = PrivateFile(out / "otel" / "traces.jsonl")
    logs = PrivateFile(out / "otel" / "logs.jsonl")
    mapped_counts = {kind: 0 for kind in SOURCE_KINDS}
    not_mapped: Dict[str, Any] = {}
    events_by_type: Dict[str, int] = {}
    agents_summary: List[Dict[str, Any]] = []
    otel_counts = {"spans": 0, "log_records": 0}

    def write_content(record_id: str, table: str, row_id: str, content: Dict[str, Any]) -> None:
        if content_file is not None and content:
            content_file.line(jcs({
                "record_id": record_id,
                "agent_id": agent_urn(identity["agent_id"]),
                "source": _source(table, row_id),
                "content": content,
                "content_sha256": jcs_sha256(content),
            }))

    skipped: List[str] = []
    for identity in identities:
        agent_id = identity["agent_id"]
        if not _exportable_agent_id(agent_id):
            skipped.append(json.dumps(agent_id))
            continue
        if progress:
            progress(agent_id)
        harness = source.harness(agent_id)
        chain = ChainWriter(identity, harness, scope)
        otel = OtelWriter(identity, harness, scope, traces.line, logs.line)
        rel = _agent_file(agent_id)
        chain_file = PrivateFile(out / rel)
        counts: Dict[str, Any] = {}
        rows = source.rows(identity, counts)
        first = next(rows, None)
        first_mapped = MAPPERS[first[0]](first[1]) if first is not None else None
        data, genesis_id, label_content = chain.genesis(first_mapped["ts"] if first_mapped else None)
        chain_file.line(data)
        write_content(genesis_id, "core.agents", agent_id, label_content)
        otel.root(genesis_id, parse_ts(json.loads(data)["timestamp"]))

        def handle(mapped: Dict[str, Any], kind: str) -> None:
            line, record_id = chain.add(mapped)
            chain_file.line(line)
            write_content(record_id, mapped["table"], mapped["row_id"], mapped["content"])
            otel.add(record_id, mapped, mapped["content"])
            mapped_counts[kind] += 1

        if first_mapped is not None:
            handle(first_mapped, first[0])
        for kind, row in rows:
            if kind not in MAPPERS:
                raise ExportError(f"unknown source kind {kind!r}")
            handle(MAPPERS[kind](row), kind)
        data, close_id = chain.close()
        chain_file.line(data)
        otel.finish()
        files[rel] = chain_file.close()
        for key, value in counts.items():
            if key == "audit.events":
                for event_type, n in value.items():
                    events_by_type[event_type] = events_by_type.get(event_type, 0) + n
            else:
                not_mapped[key] = not_mapped.get(key, 0) + value
        for key in otel_counts:
            otel_counts[key] += otel.counts[key]
        agents_summary.append({
            "agent_id": agent_urn(agent_id),
            "unitares_agent_id": agent_id,
            "file": rel,
            "session_id": chain.session_id,
            "record_count": chain.count,
            "genesis_record_id": genesis_id,
            "close_record_id": close_id,
            "session_hash": json.loads(data)["action_detail"]["session_hash"],
            "trace_id": otel.trace_id,
        })

    if content_file is not None:
        files["content.jsonl"] = content_file.close()
    files["otel/traces.jsonl"] = traces.close()
    files["otel/logs.jsonl"] = logs.close()
    replay = PrivateFile(out / "otel" / "collector-replay.yaml")
    replay.write(COLLECTOR_REPLAY_YAML.encode("utf-8"))
    files["otel/collector-replay.yaml"] = replay.close()

    if events_by_type:
        not_mapped["audit.events"] = {
            "total": sum(events_by_type.values()),
            "by_event_type": dict(sorted(events_by_type.items())),
            "note": "audit.events rows are not mapped; only runtime harness names are read from them",
        }
    if getattr(source, "orphan_agent_ids", 0):
        not_mapped["agent_ids_with_rows_but_no_identity_row"] = source.orphan_agent_ids
    if "audit.tool_usage.lease_plane" in not_mapped:
        not_mapped["audit.tool_usage.lease_plane_note"] = (
            "lease-plane rows are substrate heartbeats projected into audit.tool_usage, not tool calls"
        )
    manifest = {
        "schema": MANIFEST_SCHEMA,
        "exporter": {"name": EXPORTER_NAME, "version": EXPORTER_VERSION, "unitares_version": unitares_version()},
        "exported_at": exported_at or utc_now_text(),
        "database": dsn_source,
        "scope": scope.as_dict(),
        "specs": SPEC_PINS,
        "files": dict(sorted(files.items())),
        "agents": agents_summary,
        "rows": {
            "mapped_by_source": mapped_counts,
            "not_mapped": dict(sorted(not_mapped.items())),
            "notes": list(getattr(source, "notes", []))
            + [f"identity skipped (id is empty, too long, or has control characters): {s}" for s in skipped],
        },
        "otel": {"counts": otel_counts, "notes": list(OTEL_NOTES)},
        "declared_deviations": list(DECLARED_DEVIATIONS),
        "trust_policy": {"policy": TRUST_POLICY, "sha256": trust_policy_digest()},
        "content": CONTENT_STATEMENT if scope.content else "content.jsonl was not written (--no-content).",
        "integrity_statement": INTEGRITY_STATEMENT,
        "completeness_statement": COMPLETENESS_STATEMENT,
    }
    manifest_file = PrivateFile(out / "MANIFEST.json")
    manifest_file.write((json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8"))
    manifest_file.close()
    return manifest


# --- verify ----------------------------------------------------------------------


class Report:
    def __init__(self) -> None:
        self.errors: List[Dict[str, Any]] = []
        self.warnings: List[Dict[str, Any]] = []
        self.checked: Dict[str, Any] = {}

    def error(self, file: str, message: str, index: Optional[int] = None, record_id: Optional[str] = None) -> None:
        self.errors.append({"file": file, "record_index": index, "record_id": record_id, "message": message})

    def warn(self, file: str, message: str, index: Optional[int] = None, record_id: Optional[str] = None) -> None:
        self.warnings.append({"file": file, "record_index": index, "record_id": record_id, "message": message})


def _read_regular(path: Path) -> bytes:
    """A regular file's bytes.

    The file type is checked before open, and open does not block, so a FIFO
    or device placed in an untrusted bundle cannot hang the read.
    """
    info = os.lstat(path)
    if stat.S_ISLNK(info.st_mode):
        raise ExportError(f"refusing a symlink: {path}")
    if not stat.S_ISREG(info.st_mode):
        raise ExportError(f"not a regular file: {path}")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ExportError(f"not a regular file: {path}")
        return handle.read()


def manifest_sha256(directory: Path) -> str:
    return sha256_hex(_read_regular(directory / "MANIFEST.json"))


_CHAIN_PATH_RE = re.compile(
    r"^aat/(?:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|agent-[0-9a-f]{24})\.jsonl\Z"
)


def _bundle_path_ok(rel: Any) -> bool:
    """Only paths this exporter writes; an untrusted manifest cannot point outside the bundle."""
    if not isinstance(rel, str):
        return False
    return (rel in _BUNDLE_FILES and rel != "MANIFEST.json") or bool(_CHAIN_PATH_RE.match(rel))


def _usage_action(detail: Dict[str, Any]) -> Any:
    usage = detail.get("unitares_tool_usage")
    return usage.get("action") if isinstance(usage, dict) else None


def verify_chain(records: List[Any], rel: str, report: Report, raw_lines: Optional[List[bytes]] = None) -> Dict[str, Any]:
    """Recompute one AAT session: fields, vocabularies, chain, genesis and close."""
    summary: Dict[str, Any] = {"records": len(records)}
    if not records:
        report.error(rel, "empty chain")
        return summary
    prev_hash: Optional[str] = None
    prev_id: Optional[str] = None
    prev_ts: Optional[int] = None
    session_id = None
    seen: set = set()
    digest = hashlib.sha256()
    policy_digest: Optional[str] = None
    for index, record in enumerate(records):
        if not isinstance(record, dict):
            report.error(rel, "line is not a JSON object", index)
            return summary
        rid = record.get("record_id") if isinstance(record.get("record_id"), str) else None
        missing = [f for f in MANDATORY_FIELDS if f not in record]
        if missing:
            report.error(rel, "missing mandatory fields: " + ", ".join(missing), index, rid)
        try:
            data = jcs(record)
        except (TypeError, ValueError, RecursionError) as exc:
            report.error(rel, f"not canonicalizable: {exc}", index, rid)
            return summary
        if raw_lines is not None and raw_lines[index] != data:
            report.warn(rel, "line is not in JCS form (the chain hash uses JCS either way)", index, rid)
        if len(data) > RECORD_HARD_LIMIT:
            report.error(rel, "record exceeds 256 KB (Section 3.3)", index, rid)
        elif len(data) > RECORD_SOFT_LIMIT:
            report.warn(rel, "record exceeds 64 KB (Section 3.3 SHOULD)", index, rid)
        if not (isinstance(rid, str) and UUID4_RE.match(rid)):
            report.error(rel, "record_id is not a canonical lowercase UUIDv4", index, rid)
        elif rid in seen:
            report.error(rel, "duplicate record_id", index, rid)
        seen.add(rid)
        sid = record.get("session_id")
        if not (isinstance(sid, str) and UUID4_RE.match(sid)):
            report.error(rel, "session_id is not a canonical lowercase UUIDv4", index, rid)
        if session_id is None:
            session_id = sid
        elif sid != session_id:
            report.error(rel, "session_id differs within the session", index, rid)
        if not (isinstance(record.get("agent_id"), str) and URI_RE.match(record["agent_id"])):
            report.error(rel, "agent_id is not a URI", index, rid)
        if not (isinstance(record.get("agent_version"), str) and SEMVER_RE.match(record["agent_version"])):
            report.error(rel, "agent_version is not SemVer", index, rid)
        principal = record.get("principal")
        if not isinstance(principal, dict):
            report.error(rel, "principal is not an object", index, rid)
        else:
            if principal.get("principal_type") not in PRINCIPAL_TYPES:
                report.error(rel, "principal.principal_type is not in the vocabulary", index, rid)
            if not (isinstance(principal.get("principal_id"), str) and URI_RE.match(principal["principal_id"])):
                report.error(rel, "principal.principal_id is not a URI", index, rid)
            if "authority_ref" not in principal or not (principal["authority_ref"] is None or isinstance(principal["authority_ref"], str)):
                report.error(rel, "principal.authority_ref must be a string or null", index, rid)
        action_type = record.get("action_type")
        if action_type not in ACTION_TYPES:
            report.error(rel, f"action_type {action_type!r} is not registered", index, rid)
        if record.get("outcome") not in OUTCOMES:
            report.error(rel, f"outcome {record.get('outcome')!r} is not registered", index, rid)
        trust = record.get("trust_level")
        if trust not in TRUST_LEVELS:
            report.error(rel, "trust_level is not L0-L4", index, rid)
        phase = record.get("record_phase")
        if phase not in RECORD_PHASES:
            report.error(rel, "record_phase is not in the vocabulary", index, rid)
        if action_type in ("decision",) and record.get("outcome") in ("denied", "escalated") and phase != "pre_execution":
            report.error(rel, "decision denied/escalated must be pre_execution (Section 4.2)", index, rid)
        if action_type == "delegation" and record.get("outcome") == "denied" and phase != "pre_execution":
            report.error(rel, "delegation denied must be pre_execution (Section 4.2)", index, rid)
        if isinstance(trust, str) and trust in ("L2", "L3", "L4") and isinstance(principal, dict) and principal.get("authority_ref") is None:
            report.error(rel, "authority_ref must be non-null at L2 and above", index, rid)
        if "signature" in record and "signer_kid" not in record:
            report.error(rel, "signature present without signer_kid", index, rid)
        detail = record.get("action_detail")
        if not isinstance(detail, dict) or not detail:
            report.error(rel, "action_detail is not a non-empty object", index, rid)
            detail = {}
        for field in DETAIL_REQUIRED.get(action_type, ()) if isinstance(action_type, str) else ():
            if field not in detail:
                report.error(rel, f"action_detail lacks REQUIRED {field} for {action_type} (Section 7)", index, rid)
        if any(isinstance(k, str) and k.startswith("aat_") for k in detail):
            report.error(rel, "action_detail uses the reserved aat_ prefix", index, rid)
        if action_type == "lifecycle" and detail.get("event") not in LIFECYCLE_EVENTS:
            report.error(rel, f"lifecycle event {detail.get('event')!r} is not in Section 7.7", index, rid)
        if action_type == "error" and detail.get("error_category") not in ERROR_CATEGORIES:
            report.error(rel, "error_category is not in the vocabulary", index, rid)
        for key in ("parameters_hash", "reasoning_hash", "context_hash", "response_hash", "unitares_content_sha256"):
            if key in detail and not (isinstance(detail[key], str) and HEX64_RE.match(detail[key])):
                report.error(rel, f"action_detail.{key} is not 64 lowercase hex", index, rid)
        if index == 0 and isinstance(detail.get("unitares_trust_policy"), dict):
            policy_digest = jcs_sha256(detail["unitares_trust_policy"])
        assignment = record.get("trust_assignment")
        if "trust_assignment" in record:
            if not isinstance(assignment, dict):
                report.error(rel, "trust_assignment is not an object (Section 3.2)", index, rid)
            else:
                if not (isinstance(assignment.get("classifier_id"), str) and URI_RE.match(assignment["classifier_id"])):
                    report.error(rel, "trust_assignment.classifier_id is not a URI (Section 3.2)", index, rid)
                if not (isinstance(assignment.get("policy_version"), str) and assignment["policy_version"]):
                    report.error(rel, "trust_assignment.policy_version is not a string (Section 3.2)", index, rid)
                if not isinstance(assignment.get("downgraded"), bool):
                    report.error(rel, "trust_assignment.downgraded is not a boolean (Section 3.2)", index, rid)
                if "policy_digest" in assignment:
                    if not (isinstance(assignment["policy_digest"], str) and HEX64_RE.match(assignment["policy_digest"])):
                        report.error(rel, "trust_assignment.policy_digest is not 64 lowercase hex", index, rid)
                    elif policy_digest is not None and assignment["policy_digest"] != policy_digest:
                        report.error(rel, "trust_assignment.policy_digest does not match the genesis unitares_trust_policy", index, rid)
        if action_type in ("tool_call", "decision") and trust in ("L0", "L1"):
            category = consequential_category(detail.get("tool_name"), _usage_action(detail))
            if category and not (isinstance(assignment, dict) and assignment.get("downgraded") is True):
                report.warn(
                    rel, f"{category} action at {trust} without a trust_assignment downgrade (Section 5.3)", index, rid,
                )
        try:
            ts = parse_ts(record.get("timestamp"))
        except ValueError:
            report.error(rel, "timestamp is not RFC 3339", index, rid)
            ts = prev_ts
        if ts is not None and prev_ts is not None and ts < prev_ts:
            report.error(rel, "timestamp decreases (Section 3.3)", index, rid)
        if index == 0:
            if record.get("prev_hash") is not None or record.get("parent_record_id") is not None:
                report.error(rel, "genesis must have prev_hash and parent_record_id null (Section 8.1)", index, rid)
            if action_type != "lifecycle" or detail.get("event") != "session_start" or phase != "concurrent":
                report.error(rel, "genesis must be lifecycle/session_start with record_phase concurrent (Section 8.1)", index, rid)
        else:
            if record.get("prev_hash") != prev_hash:
                report.error(
                    rel, f"chain broken at record {index}: prev_hash does not match record {index - 1}", index, rid,
                )
            if record.get("parent_record_id") != prev_id:
                report.error(rel, f"parent_record_id does not name record {index - 1}", index, rid)
            if isinstance(record.get("prev_hash"), str) and HEX64_RE.match(record["prev_hash"]):
                digest.update(bytes.fromhex(record["prev_hash"]))
        recomputed = dict(record)
        recomputed.pop("batch", None)
        prev_hash = sha256_hex(jcs(recomputed))
        prev_id = rid
        prev_ts = ts
    last = records[-1]
    last_detail = last.get("action_detail") if isinstance(last.get("action_detail"), dict) else {}
    if last.get("action_type") == "lifecycle" and last_detail.get("event") == "session_end":
        if last.get("record_phase") != "post_execution":
            report.error(rel, "close record must be post_execution (Section 8.3)", len(records) - 1, last.get("record_id"))
        if last_detail.get("session_hash") != digest.hexdigest():
            report.error(rel, "session_hash does not match the chain (Section 8.3)", len(records) - 1, last.get("record_id"))
        if "record_count" in last_detail and last_detail.get("record_count") != len(records):
            report.error(rel, "record_count does not match the number of records", len(records) - 1, last.get("record_id"))
        summary["tail"] = f"closed by session_end (trigger {last_detail.get('trigger')!r}); completeness is not asserted by this export"
    else:
        summary["tail"] = "inconclusive: the last record is not a session close (Section 6.3 step 10)"
        report.warn(rel, "completeness inconclusive: no session_end close record")
    summary["session_id"] = session_id
    return summary


_HEX32 = re.compile(r"[0-9a-fA-F]{32}")
_HEX16 = re.compile(r"[0-9a-fA-F]{16}")
_DECIMAL = re.compile(r"0|[1-9][0-9]*")
_SIGNED_DECIMAL = re.compile(r"-?[0-9]+")


def _uint64(text: Any) -> Optional[int]:
    """An OTLP fixed64 field (a *TimeUnixNano) as its value, or None when it is not one.

    proto3 JSON writes 64-bit integers as decimal strings. The length is
    checked before int(): a longer digit string is out of range anyway, and
    one past Python's int-string conversion limit would raise.
    """
    if not (isinstance(text, str) and len(text) <= 20 and _DECIMAL.fullmatch(text)):
        return None
    value = int(text)
    return value if value < 2 ** 64 else None


def _int64(text: Any) -> Optional[int]:
    """An OTLP intValue (a decimal string of a signed 64-bit integer) as its value, or None.

    Only the significant digits are converted, after their length is
    checked, so leading zeros cannot carry a string past the int() limit.
    """
    if not (isinstance(text, str) and _SIGNED_DECIMAL.fullmatch(text)):
        return None
    digits = text.lstrip("-").lstrip("0") or "0"
    if len(digits) > 19:
        return None
    value = -int(digits) if text.startswith("-") else int(digits)
    return value if -(2 ** 63) <= value < 2 ** 63 else None


_ANY_VALUE_MAX_DEPTH = 32
_BASE64 = re.compile(r"(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?")


def _finite_double(value: Any) -> bool:
    """A JSON number that is a finite IEEE 754 double: an integer must fit too."""
    try:
        return math.isfinite(float(value))
    except OverflowError:
        return False


def _no_constant(name: str) -> Any:
    raise ValueError(f"{name} is not JSON (RFC 8259)")


def strict_json(text: Any) -> Any:
    """json.loads without Python's NaN/Infinity extensions, which RFC 8259 and OTLP/JSON decoders refuse."""
    return json.loads(text, parse_constant=_no_constant)


def _check_any_value(value: Any, depth: int = 0) -> Optional[str]:
    if depth > _ANY_VALUE_MAX_DEPTH:
        return f"AnyValue nested deeper than {_ANY_VALUE_MAX_DEPTH} levels"
    if not isinstance(value, dict) or len(value) != 1:
        return "attribute value must be one AnyValue field"
    (kind, inner), = value.items()
    if kind == "bytesValue":
        # OTLP/JSON carries bytes as standard base64 text.
        return None if isinstance(inner, str) and _BASE64.fullmatch(inner) else "bytesValue must be a base64 string"
    if kind in ("arrayValue", "kvlistValue"):
        if not isinstance(inner, dict) or set(inner) - {"values"}:
            return f"{kind} must be an object with only a 'values' list"
        items = inner.get("values", [])
        if not isinstance(items, list):
            return f"{kind}.values must be a list"
        seen = set()
        for index, item in enumerate(items):
            if kind == "kvlistValue":
                if not isinstance(item, dict) or set(item) - {"key", "value"} or not isinstance(item.get("key"), str):
                    return f"kvlistValue.values[{index}] must be a key/value pair with a string key"
                if item["key"] in seen:
                    return f"kvlistValue.values[{index}]: duplicate key {item['key']!r}"
                seen.add(item["key"])
                item = item.get("value")
            problem = _check_any_value(item, depth + 1)
            if problem:
                return f"{kind}.values[{index}]: {problem}"
        return None
    if kind == "intValue":
        return None if _int64(inner) is not None else "intValue must be a decimal string of a signed 64-bit integer"
    if kind == "stringValue":
        return None if isinstance(inner, str) else "stringValue must be a string"
    if kind == "boolValue":
        return None if isinstance(inner, bool) else "boolValue must be a boolean"
    if kind == "doubleValue":
        return None if isinstance(inner, (int, float)) and not isinstance(inner, bool) and _finite_double(inner) else "doubleValue must be a finite number"
    return f"unknown AnyValue field {kind!r}"


def _check_attributes(items: Any, where: str, rel: str, line: int, report: Report) -> None:
    if items is None:
        return
    if not isinstance(items, list):
        report.error(rel, f"{where}: attributes must be a list", line)
        return
    keys = set()
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("key"), str):
            report.error(rel, f"{where}: attribute without a string key", line)
            continue
        if item["key"] in keys:
            report.error(rel, f"{where}: duplicate attribute key {item['key']!r}", line)
        keys.add(item["key"])
        problem = _check_any_value(item.get("value"))
        if problem:
            report.error(rel, f"{where}: {item['key']}: {problem}", line)


def _objects(value: Any, what: str, where: str, rel: str, line: int, report: Report) -> List[Dict[str, Any]]:
    """The objects of an OTLP list field; a wrong shape is reported, not raised."""
    prefix = f"{where}: " if where else ""
    if value is None:
        return []
    if not isinstance(value, list):
        report.error(rel, f"{prefix}{what} must be a list", line)
        return []
    out = []
    for entry in value:
        if isinstance(entry, dict):
            out.append(entry)
        else:
            report.error(rel, f"{prefix}each {what} entry must be an object", line)
    return out


def _sub_object(value: Any, what: str, where: str, rel: str, line: int, report: Report) -> Dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        report.error(rel, f"{where}: {what} must be an object", line)
        return {}
    return value


def verify_otlp(lines: List[bytes], rel: str, signal: str, report: Report,
                collect: Optional[List[Tuple[str, int, str, Dict[str, Any], str]]] = None) -> Dict[str, int]:
    """Structural checks of the OTLP/JSON encoding rules (not a protobuf parse).

    Items that parse are appended to ``collect`` as (file, line, kind, item,
    traceId), kind being 'span', 'log' or 'event', for the cross-check with
    the chains.
    """
    counts = {"lines": len(lines), "items": 0}
    top = "resourceSpans" if signal == "traces" else "resourceLogs"
    scope_key = "scopeSpans" if signal == "traces" else "scopeLogs"
    item_key = "spans" if signal == "traces" else "logRecords"
    for number, raw in enumerate(lines):
        if len(raw) >= 1024 * 1024:
            report.error(rel, "line is 1 MiB or longer (the Collector replay default would split it)", number)
        try:
            body = strict_json(raw)
        except (ValueError, RecursionError):
            report.error(rel, "line is not JSON", number)
            continue
        if not isinstance(body, dict) or set(body) != {top}:
            report.error(rel, f"each line must hold exactly one {top} signal", number)
            continue
        for resource in _objects(body[top], top, "", rel, number, report):
            res = _sub_object(resource.get("resource"), "resource", top, rel, number, report)
            _check_attributes(res.get("attributes"), "resource", rel, number, report)
            for scope in _objects(resource.get(scope_key), scope_key, "resource", rel, number, report):
                sc = _sub_object(scope.get("scope"), "scope", scope_key, rel, number, report)
                _check_attributes(sc.get("attributes"), "scope", rel, number, report)
                for item in _objects(scope.get(item_key), item_key, "scope", rel, number, report):
                    counts["items"] += 1
                    label = item.get("spanId") or item.get("timeUnixNano")
                    where = f"{item_key}[{str(label)[:40]}]"
                    _check_attributes(item.get("attributes"), where, rel, number, report)
                    trace_id = item.get("traceId", "")
                    span_id = item.get("spanId", "")
                    if signal == "traces" or trace_id != "":
                        if not (isinstance(trace_id, str) and _HEX32.fullmatch(trace_id) and int(trace_id, 16)):
                            report.error(rel, f"{where}: traceId must be 32 hex digits, not all zero", number)
                    if signal == "traces" or span_id != "":
                        if not (isinstance(span_id, str) and _HEX16.fullmatch(span_id) and int(span_id, 16)):
                            report.error(rel, f"{where}: spanId must be 16 hex digits, not all zero", number)
                    if signal == "traces":
                        parent = item.get("parentSpanId", "")
                        if parent != "" and not (isinstance(parent, str) and _HEX16.fullmatch(parent) and int(parent, 16)):
                            report.error(rel, f"{where}: parentSpanId must be 16 hex digits, not all zero, or empty", number)
                        start, end = _uint64(item.get("startTimeUnixNano")), _uint64(item.get("endTimeUnixNano"))
                        if start is None or end is None:
                            report.error(rel, f"{where}: *TimeUnixNano must be decimal strings of unsigned 64-bit integers", number)
                        elif end < start:
                            report.error(rel, f"{where}: endTimeUnixNano precedes startTimeUnixNano", number)
                        if not isinstance(item.get("kind"), int) or isinstance(item.get("kind"), bool):
                            report.error(rel, f"{where}: kind must be an integer enum", number)
                        status = _sub_object(item.get("status"), "status", where, rel, number, report)
                        if not isinstance(status.get("code", 0), int) or isinstance(status.get("code"), bool):
                            report.error(rel, f"{where}: status.code must be an integer enum", number)
                        for event in _objects(item.get("events"), "events", where, rel, number, report):
                            if _uint64(event.get("timeUnixNano")) is None:
                                report.error(rel, f"{where}: event timeUnixNano must be a decimal string of an unsigned 64-bit integer", number)
                            _check_attributes(event.get("attributes"), where + ".event", rel, number, report)
                            if collect is not None:
                                collect.append((rel, number, "event", event, trace_id if isinstance(trace_id, str) else ""))
                        if collect is not None:
                            collect.append((rel, number, "span", item, trace_id if isinstance(trace_id, str) else ""))
                    else:
                        if _uint64(item.get("timeUnixNano")) is None:
                            report.error(rel, f"{where}: timeUnixNano must be a decimal string of an unsigned 64-bit integer", number)
                        if "severityNumber" in item and (not isinstance(item["severityNumber"], int) or isinstance(item["severityNumber"], bool)):
                            report.error(rel, f"{where}: severityNumber must be an integer enum", number)
                        if collect is not None:
                            collect.append((rel, number, "log", item, trace_id if isinstance(trace_id, str) else ""))
    return counts


def _attr_values(items: Any) -> Dict[str, Any]:
    """An OTLP attribute list as key -> inner value, skipping malformed entries."""
    out: Dict[str, Any] = {}
    if isinstance(items, list):
        for entry in items:
            if (isinstance(entry, dict) and isinstance(entry.get("key"), str)
                    and isinstance(entry.get("value"), dict) and len(entry["value"]) == 1):
                out[entry["key"]] = next(iter(entry["value"].values()))
    return out


def _untruncated(detail: Dict[str, Any], key: str) -> Optional[Dict[str, Any]]:
    value = detail.get(key)
    if isinstance(value, dict) and not value.get("unitares_truncated"):
        return value
    return None


def _truncated(detail: Dict[str, Any], key: str) -> bool:
    """True when the exporter replaced this field by a digest to keep the record under 64 KB."""
    value = detail.get(key)
    return isinstance(value, dict) and value.get("unitares_truncated") is True


_SCORE_VALUE = "gen_ai.evaluation.score.value"


def _score_number(value: Any) -> Optional[float]:
    """A score as the exporter writes it: a number becomes a double, anything else is left out.

    An integer too large for a double gives NaN, which matches nothing.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return float(value)
    except OverflowError:
        return math.nan


def _score_matches(attrs: Dict[str, Any], stored: Any) -> bool:
    """True when score.value is absent for a record without a score, or equals the record's score."""
    expected = _score_number(stored)
    if _SCORE_VALUE not in attrs:
        return expected is None
    return expected is not None and _score_number(attrs[_SCORE_VALUE]) == expected


def cross_check_otlp(entries: List[Tuple[str, int, str, Dict[str, Any], str]],
                     records: Dict[str, Tuple[str, Dict[str, Any]]],
                     traces: Dict[str, str], report: Report) -> Dict[str, int]:
    """Check that the OTLP items agree with the chain records they name.

    Every span, log record and span event names its audit record in
    org.cirwel.unitares.aat.record_id. The record must exist in a chain whose
    trace id (from MANIFEST.json) is the item's; a tool span must carry the
    record's tool name and fail exactly when the record's outcome is failure;
    an evaluation must carry the outcome type, verification source, is_bad and
    score (or no score.value when the record has none) of an outcome record,
    or the label and status, and no score.value, of a review request. In the
    other direction, every tool-usage record needs its span, every outcome
    record and ended review its log record, and every chain its root span.
    A root span has no parent; a tool span's parent and an evaluation log
    record's span are the root span of their trace.
    """
    seen: Dict[str, set] = {"tool_span": set(), "log": set(), "root": set()}
    untraced: set = set()
    roots: Dict[str, set] = {}
    for _, _, kind, item, trace_id in entries:
        if kind == "span" and item.get("kind") == 1 and isinstance(item.get("spanId"), str):
            roots.setdefault(trace_id.lower(), set()).add(item["spanId"].lower())

    def names_root(span_id: Any, trace_id: str) -> bool:
        return isinstance(span_id, str) and span_id.lower() in roots.get(trace_id.lower(), set())

    for rel, line, kind, item, trace_id in entries:
        attrs = _attr_values(item.get("attributes"))
        rid = attrs.get("org.cirwel.unitares.aat.record_id")
        where = f"{kind} for record {rid}" if isinstance(rid, str) else kind
        if not isinstance(rid, str) or rid not in records:
            report.error(rel, f"{where}: names no record in any chain", line)
            continue
        chain_rel, record = records[rid]
        expected_trace = traces.get(chain_rel)
        if expected_trace is None:
            if chain_rel not in untraced:
                untraced.add(chain_rel)
                report.error(rel, f"{where}: MANIFEST.json gives no trace id for {chain_rel}, so its traceId cannot be checked", line)
        elif trace_id.lower() != expected_trace.lower():
            report.error(rel, f"{where}: traceId is not the trace MANIFEST.json gives for {chain_rel}", line)
        detail = record.get("action_detail") if isinstance(record.get("action_detail"), dict) else {}
        if kind == "span":
            if item.get("kind") == 1:
                seen["root"].add(rid)
                if not (record.get("action_type") == "lifecycle" and detail.get("event") == "session_start"):
                    report.error(rel, f"{where}: a root span must name its chain's genesis record", line)
                if item.get("parentSpanId"):
                    report.error(rel, f"{where}: a root span has a parentSpanId", line)
                continue
            seen["tool_span"].add(rid)
            if not names_root(item.get("parentSpanId"), trace_id):
                report.error(rel, f"{where}: parentSpanId is not the root span of its trace", line)
            source = detail.get("unitares_source") if isinstance(detail.get("unitares_source"), dict) else {}
            if source.get("table") != "audit.tool_usage":
                report.error(rel, f"{where}: a span that is not a root span must name a tool-usage record", line)
            tool_name = attrs.get("gen_ai.tool.name")
            if not isinstance(tool_name, str) or tool_name != detail.get("tool_name"):
                report.error(rel, f"{where}: gen_ai.tool.name differs from the record's tool_name", line)
            status = item.get("status") if isinstance(item.get("status"), dict) else {}
            if (status.get("code") == 2) != (record.get("outcome") == "failure"):
                report.error(rel, f"{where}: span error status differs from the record's outcome", line)
            continue
        if kind == "log":
            seen["log"].add(rid)
            if not names_root(item.get("spanId"), trace_id):
                report.error(rel, f"{where}: spanId is not the root span of its trace", line)
        name = attrs.get("gen_ai.evaluation.name")
        if _truncated(detail, "unitares_outcome") or _truncated(detail, "unitares_review"):
            continue  # the fields to compare were replaced by a digest; nothing to compare
        if name == "unitares.outcome":
            work = _untruncated(detail, "unitares_outcome")
            if work is None:
                report.error(rel, f"{where}: an outcome evaluation names a record with no unitares_outcome", line)
                continue
            if attrs.get("gen_ai.evaluation.score.label") != work.get("outcome_type"):
                report.error(rel, f"{where}: evaluation label differs from the record's outcome_type", line)
            if attrs.get("org.cirwel.unitares.verification_source") != (work.get("verification_source") or "unrecorded"):
                report.error(rel, f"{where}: verification_source differs from the record's", line)
            is_bad = attrs.get("org.cirwel.unitares.outcome.is_bad")
            if not isinstance(is_bad, bool) or is_bad != bool(work.get("is_bad")):
                report.error(rel, f"{where}: is_bad differs from the record's", line)
            if not _score_matches(attrs, work.get("score")):
                report.error(rel, f"{where}: evaluation score.value differs from the record's score", line)
        elif name == "unitares.review":
            review = _untruncated(detail, "unitares_review")
            if review is None:
                report.error(rel, f"{where}: a review evaluation names a record with no unitares_review", line)
                continue
            if _SCORE_VALUE in attrs:
                report.error(rel, f"{where}: a review evaluation carries a score.value its record does not have", line)
            action = review.get("resolution_action")
            label = action if isinstance(action, str) and IDENTIFIER_RE.match(action) else review.get("status")
            if attrs.get("gen_ai.evaluation.score.label") != label:
                report.error(rel, f"{where}: evaluation label differs from the record's review state", line)
            if attrs.get("org.cirwel.unitares.review.status") != str(review.get("status")):
                report.error(rel, f"{where}: review status differs from the record's", line)
        else:
            report.error(rel, f"{where}: unknown gen_ai.evaluation.name {name!r}", line)
    missing = {"tool_span": 0, "log": 0, "root": 0}
    for rid, (chain_rel, record) in records.items():
        detail = record.get("action_detail") if isinstance(record.get("action_detail"), dict) else {}
        source = detail.get("unitares_source") if isinstance(detail.get("unitares_source"), dict) else {}
        review = _untruncated(detail, "unitares_review") or {}
        needs = []
        if record.get("action_type") == "lifecycle" and detail.get("event") == "session_start":
            needs.append(("root", "root span"))
        if source.get("table") == "audit.tool_usage":
            needs.append(("tool_span", "tool span"))
        if _untruncated(detail, "unitares_outcome") is not None or _truncated(detail, "unitares_outcome") or (
            review.get("resolution_recorded_by") and review.get("updated_at")
        ):
            needs.append(("log", "evaluation log record"))
        for key, what in needs:
            if rid not in seen[key]:
                missing[key] += 1
                report.error(chain_rel, f"no {what} in the OTLP files for this record", None, rid)
    return {"items_checked": len(entries), "missing": sum(missing.values())}


def _json_int(value: Any) -> bool:
    """A JSON integer: Python's bool is an int subclass, and False == 0, True == 1."""
    return isinstance(value, int) and not isinstance(value, bool)


def _split_lines(data: bytes, rel: str, report: Report) -> List[bytes]:
    if data and not data.endswith(b"\n"):
        report.error(rel, "file does not end with a newline")
    if data.startswith(b"\xef\xbb\xbf"):
        report.error(rel, "file starts with a byte order mark")
    # Only the final newline ends the last line; any other empty line stays,
    # so it is reported as not JSON and later indices match the file's lines.
    lines = data.split(b"\n")
    if lines and lines[-1] == b"":
        lines.pop()
    return lines


def verify_bundle(directory: Path) -> Report:
    """Check a bundle. Every input is untrusted: a wrong shape is reported, never raised."""
    report = Report()
    if directory.is_symlink() or not directory.is_dir():
        report.error(".", f"{directory} is not a directory")
        return report
    try:
        manifest_bytes = _read_regular(directory / "MANIFEST.json")
        manifest = strict_json(manifest_bytes)
    except (OSError, ValueError, RecursionError, ExportError) as exc:
        report.error("MANIFEST.json", f"cannot read the manifest: {exc}")
        return report
    report.checked["MANIFEST.json"] = {"sha256": sha256_hex(manifest_bytes)}
    files = manifest.get("files") if isinstance(manifest, dict) else None
    if not isinstance(files, dict):
        report.error("MANIFEST.json", "manifest has no files table")
        return report
    # O_NOFOLLOW guards only the last path component, so a symlinked aat/ or
    # otel/ would be read through, and its unlisted files never seen.
    for sub in ("aat", "otel"):
        folder = directory / sub
        if folder.is_symlink():
            report.error(sub, "is a symlink; a bundle's subdirectories must be real directories")
            return report
        if folder.exists() and not folder.is_dir():
            report.error(sub, "is not a directory")
            return report
    contents: Dict[str, bytes] = {}
    for rel, expect in sorted(files.items()):
        if not _bundle_path_ok(rel):
            report.error("MANIFEST.json", f"files lists a path this exporter does not write: {str(rel)[:120]!r}")
            continue
        if not isinstance(expect, dict):
            report.error(rel, "MANIFEST.json files entry is not an object")
            continue
        path = directory / rel
        try:
            data = _read_regular(path)
        except (OSError, ExportError) as exc:
            report.error(rel, f"cannot read: {exc}")
            continue
        contents[rel] = data
        if sha256_hex(data) != expect.get("sha256"):
            report.error(rel, "sha256 does not match MANIFEST.json")
        if not _json_int(expect.get("bytes")) or len(data) != expect.get("bytes"):
            report.error(rel, "byte count does not match MANIFEST.json")
        if not _json_int(expect.get("lines")) or data.count(b"\n") != expect.get("lines"):
            report.error(rel, "line count does not match MANIFEST.json")
    for sub in ("aat", "otel"):
        folder = directory / sub
        if folder.is_dir():
            try:
                names = sorted(path.name for path in folder.iterdir())
            except OSError as exc:
                report.error(sub, f"cannot list the directory: {exc}")
                continue
            for name in names:
                rel = f"{sub}/{name}"
                if rel not in files:
                    report.error(rel, "file is not listed in MANIFEST.json")
    # A bundle file name at the top level that the manifest does not list must
    # not be on disk: a --no-content bundle has no content.jsonl.
    for rel in _BUNDLE_FILES:
        if "/" not in rel and rel != "MANIFEST.json" and rel not in files:
            path = directory / rel
            if path.exists() or path.is_symlink():
                report.error(rel, "file is not listed in MANIFEST.json")
    record_hashes: Dict[str, Optional[str]] = {}
    records_by_id: Dict[str, Tuple[str, Dict[str, Any]]] = {}
    for rel in sorted(k for k in contents if k.startswith("aat/")):
        raw = _split_lines(contents[rel], rel, report)
        records = []
        for number, line in enumerate(raw):
            try:
                records.append(strict_json(line))
            except (ValueError, RecursionError):
                report.error(rel, "line is not JSON", number)
                records.append(None)
        summary = verify_chain(records, rel, report, raw_lines=raw)
        report.checked[rel] = summary
        for number, record in enumerate(records):
            if isinstance(record, dict) and isinstance(record.get("action_detail"), dict):
                rid = str(record.get("record_id"))
                if rid in records_by_id:
                    # verify_chain sees one chain; a record_id reused across
                    # chains would otherwise replace the earlier record here.
                    report.error(rel, f"record_id also appears in {records_by_id[rid][0]}", number, rid)
                    continue
                record_hashes[rid] = record["action_detail"].get("unitares_content_sha256")
                records_by_id[rid] = (rel, record)
    agents = manifest.get("agents")
    if not isinstance(agents, list):
        report.error("MANIFEST.json", "agents is not a list")
        agents = []
    traces: Dict[str, str] = {}
    listed: set = set()
    for entry in agents:
        if not isinstance(entry, dict) or not isinstance(entry.get("file"), str):
            report.error("MANIFEST.json", "agents entry without a file")
            continue
        chain_file = entry["file"]
        if not _CHAIN_PATH_RE.match(chain_file):
            report.error("MANIFEST.json", f"agents entry names {chain_file[:120]!r}, which is not a chain file")
            continue
        if chain_file in listed:
            report.error("MANIFEST.json", f"agents lists {chain_file[:120]!r} more than once")
            continue
        listed.add(chain_file)
        if chain_file not in contents:
            report.error(chain_file[:120], "agent chain listed in MANIFEST.json is missing")
        trace_id = entry.get("trace_id")
        if isinstance(trace_id, str) and _HEX32.fullmatch(trace_id) and int(trace_id, 16):
            traces[chain_file] = trace_id
        else:
            report.error("MANIFEST.json", f"agents entry for {chain_file[:120]!r} has no trace_id of 32 hex digits, not all zero")
    for rel in sorted(k for k in contents if k.startswith("aat/")):
        if rel not in listed:
            report.error(rel, "chain file has no agents entry in MANIFEST.json")
    # With content written, every record that carries unitares_content_sha256
    # has exactly one content.jsonl entry; --no-content writes no sidecar.
    scope = manifest.get("scope")
    content_written = scope.get("content_written") if isinstance(scope, dict) else None
    if not isinstance(content_written, bool):
        report.error("MANIFEST.json", "scope.content_written is not true or false")
    elif content_written and "content.jsonl" not in files:
        report.error("content.jsonl", "MANIFEST.json says content was written (scope.content_written) but lists no content.jsonl")
    elif not content_written and "content.jsonl" in files:
        report.error("content.jsonl", "MANIFEST.json lists content.jsonl but says content was not written (scope.content_written)")
    if "content.jsonl" in contents:
        raw = _split_lines(contents["content.jsonl"], "content.jsonl", report)
        seen_content: set = set()
        for number, line in enumerate(raw):
            try:
                item = strict_json(line)
            except (ValueError, RecursionError):
                report.error("content.jsonl", "line is not JSON", number)
                continue
            if not isinstance(item, dict) or not isinstance(item.get("record_id"), str):
                report.error("content.jsonl", "line is not an object with a string record_id", number)
                continue
            rid = item["record_id"]
            if rid in seen_content:
                report.error("content.jsonl", "record_id appears more than once", number, rid)
                continue
            seen_content.add(rid)
            try:
                digest = jcs_sha256(item.get("content"))
            except (TypeError, ValueError, RecursionError) as exc:
                report.error("content.jsonl", f"content is not canonicalizable: {exc}", number, rid)
                continue
            if rid not in record_hashes:
                report.error("content.jsonl", "record_id is not in any chain", number, rid)
            elif record_hashes[rid] != digest:
                report.error("content.jsonl", "content does not match the record's unitares_content_sha256", number, rid)
        if content_written is True:
            for rid, expected in record_hashes.items():
                if isinstance(expected, str) and rid not in seen_content:
                    report.error("content.jsonl", f"no entry for a record in {records_by_id[rid][0]} that carries "
                                 "unitares_content_sha256", None, rid)
        report.checked["content.jsonl"] = {"lines": len(raw)}
    otlp_items: List[Tuple[str, int, str, Dict[str, Any], str]] = []
    for rel, signal in (("otel/traces.jsonl", "traces"), ("otel/logs.jsonl", "logs")):
        if rel in contents:
            report.checked[rel] = verify_otlp(_split_lines(contents[rel], rel, report), rel, signal, report, otlp_items)
        else:
            report.error(rel, "missing")
    report.checked["otel cross-check"] = cross_check_otlp(otlp_items, records_by_id, traces, report)
    return report


def _printable(text: str) -> str:
    """Text the output stream can encode.

    Untrusted bundle strings reach the report, and strict JSON decodes a lone
    surrogate escape such as \\ud800 to a str no encoding accepts. Escape
    whatever the stream cannot encode instead of raising.
    """
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    try:
        return text.encode(encoding, "backslashreplace").decode(encoding)
    except LookupError:
        return text.encode("utf-8", "backslashreplace").decode("utf-8")


def _print(text: str) -> None:
    print(_printable(text))


def print_report(report: Report, directory: Path, as_json: bool) -> None:
    if as_json:
        print(json.dumps({
            "ok": not report.errors, "errors": report.errors, "warnings": report.warnings, "checked": report.checked,
            "integrity_statement": INTEGRITY_STATEMENT,
        }, indent=2, sort_keys=True))
        return
    _print(f"Verifying {directory}")
    for rel, summary in sorted(report.checked.items()):
        bits = ", ".join(f"{k}={v}" for k, v in sorted(summary.items()) if k != "tail")
        _print(f"  {rel}: {bits}")
        if summary.get("tail"):
            _print(f"    tail: {summary['tail']}")
    def where(item: Dict[str, Any]) -> str:
        if item["record_index"] is None:
            return ""
        unit = "record" if str(item["file"]).startswith("aat/") else "line"
        return f" {unit} {item['record_index']}"

    for item in report.warnings:
        _print(f"  warning: {item['file']}{where(item)}: {item['message']}")
    for item in report.errors:
        rid = f" ({item['record_id']})" if item.get("record_id") else ""
        _print(f"  ERROR: {item['file']}{where(item)}{rid}: {item['message']}")
    if report.errors:
        _print(f"FAILED: {len(report.errors)} error(s).")
    else:
        _print(
            "OK: the files match MANIFEST.json, every chain is internally consistent, "
            "and the OTLP files agree with the chains."
        )
        manifest = report.checked.get("MANIFEST.json", {}).get("sha256")
        if manifest:
            _print(f"MANIFEST.json sha256: {manifest} (compare it with the value kept at export time)")
        _print(INTEGRITY_STATEMENT)


# --- CLI -------------------------------------------------------------------------


def _utc_arg(text: str) -> str:
    """--since/--until as UTC RFC 3339. A bare date means midnight UTC."""
    value = text.strip()
    if re.match(r"^\d{4}-\d{2}-\d{2}\Z", value, re.ASCII):
        value += "T00:00:00Z"
    try:
        return format_ts(parse_ts(value))
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"{text!r} is not a UTC time; use e.g. 2026-12-01 or 2026-12-01T00:00:00Z"
        ) from None


def build_export_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="unitares export",
        description=(
            "Export the UNITARES record offline, read-only, as AAT-shaped audit chains "
            "(draft-sharif-agent-audit-trail-11, an individual Internet-Draft) and "
            "OTLP/JSON traces (OpenTelemetry GenAI conventions v0.1.0, Development). "
            "Run 'unitares export verify DIR' to check a bundle."
        ),
    )
    parser.add_argument("--agent", action="append", default=[], metavar="UUID",
                        help="identity to export (repeatable)")
    parser.add_argument("--all", action="store_true",
                        help="every identity with rows in the --since/--until window")
    parser.add_argument("--since", type=_utc_arg, help="window start, UTC, inclusive (required with --all)")
    parser.add_argument("--until", type=_utc_arg, help="window end, UTC, exclusive")
    parser.add_argument("--out", metavar="DIR", help="bundle directory, new or empty (required)")
    parser.add_argument("--force", action="store_true",
                        help="write into a non-empty directory, replacing a previous export's files")
    parser.add_argument("--no-content", action="store_true",
                        help="do not write content.jsonl (records still carry the content hashes)")
    parser.add_argument("--otel-content", action="store_true",
                        help="add scrubbed review explanations to OTLP evaluation events (off by default)")
    parser.add_argument("--include-self-referential-outcomes", action="store_true",
                        help="include trajectory_validated and cirs_resonance outcomes, labelled")
    parser.add_argument("--principal-id", default=DEFAULT_PRINCIPAL_ID, metavar="URI",
                        help=f"principal_id for every record (default {DEFAULT_PRINCIPAL_ID})")
    parser.add_argument("--deployment", metavar="NAME", help="optional org.cirwel.unitares.deployment resource attribute")
    parser.add_argument("--dsn", help="PostgreSQL URL (default: DB_POSTGRES_URL, GOVERNANCE_DATABASE_URL, or the local default)")
    parser.add_argument("--psql", help="psql executable or wrapper; it gets the DSN without its password, "
                                       "and the password in PGPASSWORD")
    parser.add_argument("--homebrew", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--quiet", action="store_true", help="do not print progress")
    return parser


def build_verify_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="unitares export verify",
        description=(
            "Recompute every chain, digest and OTLP encoding rule of an export bundle. "
            "A reading tool: it reports, and exits 0 when everything checks out, 1 otherwise."
        ),
    )
    parser.add_argument("directory", metavar="DIR")
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    return parser


def scope_from_args(args: argparse.Namespace, parser: argparse.ArgumentParser) -> Scope:
    agents = []
    for value in args.agent:
        value = value.strip()
        if not AGENT_ID_RE.match(value):
            parser.error(f"--agent {value!r} is not an identity id")
        agents.append(value.lower() if is_uuid(value) else value)
    if args.all and agents:
        parser.error("use either --agent or --all, not both")
    if not args.all and not agents:
        parser.error(
            "no scope given: name identities with --agent UUID (repeatable), or export "
            "a window with --all --since 2026-12-01 [--until 2026-12-08]"
        )
    if args.all and not args.since:
        parser.error("--all needs --since: an unbounded fleet export is refused")
    if not args.out:
        parser.error("--out DIR is required: the bundle is written to a new or empty directory")
    if args.since and args.until and parse_ts(args.until) <= parse_ts(args.since):
        parser.error("--until must be later than --since")
    if args.until and parse_ts(args.until) > parse_ts(utc_now_text()):
        parser.error("--until is in the future; the close record would claim a snapshot not yet taken")
    if not URI_RE.match(args.principal_id):
        parser.error("--principal-id must be a URI, e.g. urn:unitares:operator")
    if args.deployment is not None and not args.deployment.strip():
        parser.error("--deployment must not be empty")
    return Scope(
        agent_ids=sorted(set(agents)),
        since=args.since,
        until=args.until,
        include_self_referential=args.include_self_referential_outcomes,
        content=not args.no_content,
        otel_content=args.otel_content,
        principal_id=args.principal_id,
        deployment=args.deployment,
    )


def main(argv: Optional[List[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "verify":
        parser = build_verify_parser()
        args = parser.parse_args(argv[1:])
        report = verify_bundle(Path(args.directory))
        print_report(report, Path(args.directory), args.json)
        return 0 if not report.errors else 1
    parser = build_export_parser()
    args = parser.parse_args(argv)
    scope = scope_from_args(args, parser)
    out = Path(args.out).expanduser()
    try:
        scrubber()
        db, dsn_source = connect(args)
        source = DatabaseSource(db, scope)
        progress = None if args.quiet else (lambda agent: print(f"exporting {agent}", file=sys.stderr))
        manifest = export_bundle(source, scope, out, force=args.force, dsn_source=dsn_source, progress=progress)
    except ExportError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    agents = len(manifest["agents"])
    records = sum(a["record_count"] for a in manifest["agents"])
    print(f"Wrote {agents} chain(s), {records} record(s), to {out}")
    print(f"Check it with: unitares export verify {out}")
    print(f"MANIFEST.json sha256: {manifest_sha256(out)}")
    print("Keep this value somewhere other than the bundle: it is what shows a later edit.")
    print(INTEGRITY_STATEMENT)
    return 0


if __name__ == "__main__":
    sys.exit(main())
