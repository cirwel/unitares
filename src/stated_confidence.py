"""The agent's own stated confidence, kept as a trace and shown back.

A check-in may carry a ``confidence``. This module records each one the agent
stated and restates it beside the agent's own recent level: the value, where
it came from, the median of the agent's previous statements, and the signed
distance between the two.

It is a readout beside E, I, S and V, not an input to them. Nothing that
computes an axis, risk, a verdict, a regime, a basin, coherence, drift,
calibration or a prediction reads this module or the history it keeps; the
check-in path writes to it and the response surfaces display it. What a
stated confidence does elsewhere in the check-in is unchanged by it.

``source`` says where the check-in's confidence came from:

- ``stated``: the caller supplied it.
- ``capped``: the caller supplied it and the weak-identity cap changed the
  value the check-in used. The trace keeps what the agent said (``value`` and
  ``stated_value``) and records the value used as ``capped_to``.
- ``defaulted``: a server component filled it in on the caller's behalf (the
  gateway's default). Reported for that check-in with no value, never stored.
- ``not_stated``: the check-in carried no confidence.
"""

from __future__ import annotations

import math
from statistics import median
from typing import Any, Mapping

HISTORY_ATTR = "_stated_confidence_history"
NEEDS_RESTORE_ATTR = "_needs_stated_confidence"
STATE_KEY = "stated_confidence"

HISTORY_MAX = 50
REFERENCE_WINDOW = 20
REFERENCE_MIN_STATEMENTS = 3
RECENT_SHOWN = 8
CONSTANT_MIN_STATEMENTS = 5

# ``confidence_source`` values a relay sends when it, not the caller, supplied
# the confidence.
DEFAULTED_SOURCES = frozenset({"gateway_default"})
GATEWAY_DEFAULT = "gateway_default"

_STORED_SOURCES = ("stated", "capped")

NOTE = (
    "Your own stated confidence, shown against your own recent level. "
    "Nothing scores it; it does not affect risk or any axis."
)
NOTE_DEFAULTED = (
    "This check-in's confidence was filled in by a relay default, not stated "
    "by you, so it is not added to your trace."
)
NOTE_NOT_STATED = (
    "No confidence was stated on this check-in. The reference is the level of "
    "your own earlier statements; nothing scores it."
)


def _unit(value: Any) -> float | None:
    """A finite float in [0, 1], or None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or not 0.0 <= number <= 1.0:
        return None
    return number


def classify_statement(
    stated: Any,
    applied: Any,
    *,
    capped: bool,
    confidence_source: Any,
    at: str,
) -> dict[str, Any] | None:
    """The record for one check-in's confidence, or None when none was carried.

    ``stated`` is the value as the caller sent it, ``applied`` the value the
    check-in went on to use, ``capped`` whether the weak-identity cap changed
    it, and ``confidence_source`` the relay's marker, if any.
    """
    value = _unit(stated)
    if value is None:
        return None
    if isinstance(confidence_source, str) and confidence_source in DEFAULTED_SOURCES:
        return {"source": "defaulted"}
    record: dict[str, Any] = {"value": value, "at": at, "source": "stated"}
    if capped:
        record["source"] = "capped"
        record["stated_value"] = value
        applied_value = _unit(applied)
        if applied_value is not None:
            record["capped_to"] = applied_value
    return record


def _clean_record(record: Any) -> dict[str, Any] | None:
    if not isinstance(record, Mapping) or record.get("source") not in _STORED_SOURCES:
        return None
    value = _unit(record.get("value"))
    if value is None:
        return None
    at = record.get("at")
    cleaned: dict[str, Any] = {
        "value": value,
        "at": at if isinstance(at, str) else None,
        "source": record["source"],
    }
    if cleaned["source"] == "capped":
        cleaned["stated_value"] = value
        capped_to = _unit(record.get("capped_to"))
        if capped_to is not None:
            cleaned["capped_to"] = capped_to
    return cleaned


def clean_history(records: Any) -> list[dict[str, Any]]:
    """The valid stored records of ``records``, oldest first, at most HISTORY_MAX."""
    if not isinstance(records, (list, tuple)):
        return []
    cleaned = [c for c in (_clean_record(r) for r in records) if c is not None]
    return cleaned[-HISTORY_MAX:]


def history_of(monitor: Any) -> list[dict[str, Any]]:
    """The statements kept on a monitor, oldest first. Empty when there are none."""
    history = getattr(monitor, HISTORY_ATTR, None)
    return list(history) if isinstance(history, list) else []


def record_statement(monitor: Any, record: Any) -> bool:
    """Append a ``stated`` or ``capped`` record to the monitor's history.

    A ``defaulted`` record, None, or an invalid record is not stored. Returns
    whether the record was stored.
    """
    cleaned = _clean_record(record)
    if cleaned is None or monitor is None:
        return False
    history = history_of(monitor)
    history.append(cleaned)
    setattr(monitor, HISTORY_ATTR, history[-HISTORY_MAX:])
    return True


def reference_level(previous: Any) -> float | None:
    """Median of the most recent REFERENCE_WINDOW previous statements.

    None until REFERENCE_MIN_STATEMENTS previous statements exist.
    """
    values = [r["value"] for r in clean_history(previous)]
    if len(values) < REFERENCE_MIN_STATEMENTS:
        return None
    return round(float(median(values[-REFERENCE_WINDOW:])), 4)


def build_trace(previous: Any, statement: Any) -> dict[str, Any] | None:
    """The agent-facing trace for one check-in.

    ``previous`` is the history before this check-in; ``statement`` is this
    check-in's ``classify_statement`` record or None. None when the agent has
    never stated a confidence and carried none now.
    """
    history = clean_history(previous)
    reference = reference_level(history)
    source = statement.get("source") if isinstance(statement, Mapping) else None

    if source in _STORED_SOURCES:
        current = _clean_record(statement)
        if current is None:
            return None
        values = [r["value"] for r in history] + [current["value"]]
        values = values[-HISTORY_MAX:]
        trace: dict[str, Any] = {"value": current["value"], "source": source}
        if source == "capped":
            trace["stated_value"] = current["stated_value"]
            if "capped_to" in current:
                trace["capped_to"] = current["capped_to"]
        trace["reference"] = reference
        trace["deviation"] = (
            None if reference is None else round(current["value"] - reference, 4)
        )
        trace["statements"] = len(values)
        trace["recent"] = values[-RECENT_SHOWN:]
        trace["note"] = NOTE
        if len(values) >= CONSTANT_MIN_STATEMENTS and len(set(values)) == 1:
            trace["constant"] = True
        return trace

    if source == "defaulted":
        return {
            "value": None,
            "source": "defaulted",
            "reference": reference,
            "statements": len(history),
            "last_stated_at": history[-1]["at"] if history else None,
            "note": NOTE_DEFAULTED,
        }

    if not history:
        return None
    values = [r["value"] for r in history]
    trace = {
        "value": None,
        "source": "not_stated",
        "reference": reference,
        "statements": len(values),
        "last_stated_at": history[-1]["at"],
        "note": NOTE_NOT_STATED,
    }
    if len(values) >= CONSTANT_MIN_STATEMENTS and len(set(values)) == 1:
        trace["constant"] = True
    return trace


def trace_for_monitor(monitor: Any) -> dict[str, Any] | None:
    """The trace for a read of a monitor outside a check-in (no statement now)."""
    return build_trace(history_of(monitor), None)


def compact_trace(trace: Any) -> dict[str, Any] | None:
    """The trace without ``recent``, for the bounded envelope."""
    if not isinstance(trace, Mapping) or not trace:
        return None
    return {key: value for key, value in trace.items() if key != "recent"}


def snapshot_for_persistence(monitor: Any) -> dict[str, Any] | None:
    """The block written under ``state_json.stated_confidence``, or None when empty."""
    # While a restore is still owed (the stored history has not been read back
    # yet), write no block: a row carrying only the statements made since the
    # restart would otherwise stand in for the full history on the next read.
    if getattr(monitor, NEEDS_RESTORE_ATTR, False) is True:
        return None
    history = history_of(monitor)
    if not history:
        return None
    return {"history": history}


def has_stored_history(state_json: Any) -> bool:
    """Whether a stored row's ``state_json`` carries a stated-confidence block."""
    block = state_json.get(STATE_KEY) if isinstance(state_json, Mapping) else None
    return isinstance(block, Mapping) and bool(clean_history(block.get("history")))


def restore_from_state(monitor: Any, state_json: Any) -> bool:
    """Restore a monitor's history from a stored row's ``state_json``.

    Merges with any history already on the monitor instead of replacing or
    skipping it. A check-in can append a statement while a restore is still
    waiting on the database; the stored statements are older, so they are put
    back in front of it. Records are matched on time and value, so restoring
    the same row twice adds nothing. Returns whether anything was added.
    """
    if monitor is None:
        return False
    block = state_json.get(STATE_KEY) if isinstance(state_json, Mapping) else None
    stored = clean_history(block.get("history") if isinstance(block, Mapping) else None)
    if not stored:
        return False
    current = getattr(monitor, HISTORY_ATTR, None)
    current = list(current) if isinstance(current, list) else []
    seen = {(r.get("at"), r.get("value")) for r in current}
    missing = [r for r in stored if (r.get("at"), r.get("value")) not in seen]
    if not missing:
        return False
    merged = sorted(missing + current, key=lambda r: str(r.get("at") or ""))
    setattr(monitor, HISTORY_ATTR, merged[-HISTORY_MAX:])
    return True


def mirror_line(trace: Any) -> str | None:
    """One mirror sentence for a statement that has a reference, or None."""
    if not isinstance(trace, Mapping) or trace.get("source") not in _STORED_SOURCES:
        return None
    value = trace.get("value")
    reference = trace.get("reference")
    deviation = trace.get("deviation")
    if not all(isinstance(x, (int, float)) for x in (value, reference, deviation)):
        return None
    return (
        f"You stated confidence {value:.2f}; your recent level is "
        f"{reference:.2f} ({deviation:+.2f})."
    )
