"""Identity-bound host observations (legacy ``runtime`` API namespace).

This module stores factual host evidence such as a completed-tool rollup or a
hook-parent-process heartbeat.  These observations are deliberately written to
the audit plane, never ``core.agent_state``: neither a hook receipt nor a live
shared host PID proves that a Codex agent is continuously running.  They must
not synthesize EISV, progress, intent, or a check-in whose text the agent
process did not compose.

⛔Note the ceiling on what ANY class here can establish: ``epistemic_class``
records who composed a row's text, never whether the row was chosen.  See
``build_runtime_activity`` for the measured split.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import uuid
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from typing import Any

_logger = logging.getLogger(__name__)


RUNTIME_EVENT_PREFIX = "runtime_observation."
# Kinds the activity read model summarizes. A context compaction is a host
# lifecycle event, not activity: it is recorded on the same identity-bound
# path but read by ``src/identity/compaction_outcomes.py``, never here.
ACTIVITY_KINDS = ("activity_rollup", "heartbeat")
COMPACTION_KIND = "context_compaction"
# The agent's own answer, after a compaction, to whether it is the same
# running process. Read beside the compaction's outcome, never as evidence of
# what the process is (docs/ontology/identity.md, *Compaction*).
PROBE_KIND = "context_compaction_probe"
PROBE_ANSWERS = ("same_process", "new_process", "cannot_tell", "no_answer")
# What a host's own record says happened to an agent's tool calls over one
# window: how many completed, how many the host marked as errors, how many of
# those never ran, and how many repeated an earlier failing call. Stored on the
# same identity-bound path and deliberately NOT an activity kind: the activity
# read model summarizes timed windows, and these windows follow the host's
# transcript instead, so summing the two together would mix two quantities.
# Read unscored by ``tool_outcome_reading`` (the timeline's ``tools`` kind) and
# ``read_tool_outcomes`` (an agent's own view through ``observe``).
TOOL_OUTCOME_KIND = "tool_outcome_rollup"
TOOL_OUTCOME_EVENT_TYPE = RUNTIME_EVENT_PREFIX + TOOL_OUTCOME_KIND
TOOL_OUTCOME_WINDOW_BASES = ("transcript_cursor",)
HOST_EXECUTION_TRACE_SCHEMA = "host_execution_trace.v1"
TOOL_OUTCOME_NOTE = (
    "Counts from the host's own record of tool calls, one entry per turn. "
    "marked_errors can include a search that found nothing or a test meant to "
    "fail, and a command that fails but reports success is not counted. "
    "Not a score, and not an input to EISV or any verdict."
)
VALID_KINDS = {*ACTIVITY_KINDS, COMPACTION_KIND, PROBE_KIND, TOOL_OUTCOME_KIND}
RUNTIME_EVENT_TYPES = tuple(RUNTIME_EVENT_PREFIX + kind for kind in ACTIVITY_KINDS)
COMPACTION_EVENT_TYPE = RUNTIME_EVENT_PREFIX + COMPACTION_KIND
PROBE_EVENT_TYPE = RUNTIME_EVENT_PREFIX + PROBE_KIND
RUNTIME_RECENT_SECONDS = 3600.0
EXECUTION_MODES = {"interactive", "automation", "ephemeral", "unknown"}
EXECUTION_MODE_SOURCES = {
    "explicit_env",
    "hook_payload",
    "session_metadata",
    "unspecified",
}
RESTORATION_CONTEXT_KEYS = (
    "task_label",
    "task_outcome",
    "comparison_key",
    "memory_context",
    "harness_type",
    "model_provider",
    "model",
    "transport",
    "tool_surface",
)
_SLOT_HASH_RE = re.compile(r"^[0-9a-f]{12,64}$")
_HOST_RE = re.compile(r"^[a-z0-9_.-]{1,32}$")
_PROBE_VERSION_RE = re.compile(r"^[a-z0-9_.-]{1,32}$")
_EVENT_NAMESPACE = uuid.UUID("d4bb38de-7a45-4f5a-82df-4864eac82e9d")


class RuntimeObservationError(ValueError):
    """A caller-visible runtime observation validation error."""

    def __init__(
        self, message: str, *, status_code: int = 400, code: str = "invalid_observation"
    ):
        super().__init__(message)
        self.status_code = status_code
        self.code = code


def _row_value(row: Any, key: str, default: Any = None) -> Any:
    if isinstance(row, dict):
        return row.get(key, default)
    try:
        return row[key]
    except (KeyError, TypeError):
        return default


def _as_utc(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _as_mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return {}
        return dict(parsed) if isinstance(parsed, Mapping) else {}
    return {}


def _bounded_reflection_context(value: Any) -> dict[str, Any]:
    """Return only compact, explicitly persisted restoration context."""
    state = _as_mapping(value)
    context = _as_mapping(state.get("provenance_context"))
    bounded: dict[str, Any] = {}
    for key in RESTORATION_CONTEXT_KEYS:
        item = context.get(key)
        if isinstance(item, str) and item.strip():
            bounded[key] = item.strip()[:240]
        elif isinstance(item, (list, tuple)):
            values = [str(part).strip()[:80] for part in item if str(part).strip()]
            if values:
                bounded[key] = values[:10]
    action = state.get("action")
    if isinstance(action, str) and action.strip():
        bounded["governance_action"] = action.strip()[:40]
    return bounded


def _restoration_capsule(
    process: dict[str, Any],
    reflection: dict[str, Any],
    *,
    last_host_observation: datetime,
    last_tool_activity: datetime | None,
    last_heartbeat: datetime | None,
) -> dict[str, Any]:
    """Cross-link bounded facts without collapsing their provenance."""
    last_reflection = reflection.get("last_reflection")
    reflection_context = _bounded_reflection_context(
        reflection.get("last_reflection_state")
    )
    missing: list[str] = []
    if last_reflection is None:
        missing.append("agent_authored_checkin")
    if not reflection_context:
        missing.append("authored_task_context")
    if not process.get("latest_event_id"):
        missing.append("host_observation_reference")

    if last_reflection is None:
        relationship = "host_observation_only"
    elif last_tool_activity and last_tool_activity > last_reflection:
        relationship = "tool_events_after_agent_report"
    elif last_host_observation > last_reflection:
        relationship = "host_observation_after_agent_report"
    else:
        relationship = "agent_report_current"

    return {
        "schema": "unitares.restoration_capsule.v2",
        "process_id": f"{process['agent_id']}:{process['slot_hash']}",
        "generated_from": "bounded_host_observation_and_state_update_evidence",
        "execution": {
            "mode": process["execution_mode"],
            "mode_source": process["execution_mode_source"],
            "host_family": process["host_family"],
            "model": process["model"],
            "slot_hash": process["slot_hash"],
            "plugin_version": process["plugin_version"],
        },
        "host_observation": {
            "last_observed_at": _iso(last_host_observation),
            "last_tool_activity_at": _iso(last_tool_activity),
            "last_heartbeat_at": _iso(last_heartbeat),
            "latest_kind": process["latest_kind"],
            "event_id": process["latest_event_id"],
            "observation_count": process["observation_count"],
            "tool_count": process["tool_count"],
            "tools_in_window": process["tools_in_window"],
            "hook_parent_process_observed_alive": process[
                "hook_parent_process_observed_alive"
            ],
            "host_process_scope": "hook_parent",
        },
        "reflection": {
            "last_authored_at": _iso(last_reflection),
            "count": reflection.get("reflection_count", 0),
            "context": reflection_context,
        },
        "interpretation": {
            "last_at": _iso(reflection.get("last_interpretation")),
            "count": reflection.get("interpretation_count", 0),
            "agent_authored": False,
        },
        "initialization": {
            "last_at": _iso(reflection.get("last_bootstrap")),
            "count": reflection.get("bootstrap_count", 0),
            "agent_authored": False,
        },
        "continuity": {
            "relationship": relationship,
            "missing": missing,
            "restore_basis": (
                "host_observation_and_authored_context"
                if last_reflection and reflection_context
                else "host_observation_only"
            ),
        },
    }


def summarize_runtime_activity(
    events: list[dict[str, Any]],
    reflection_rows: list[Any],
    *,
    now: datetime | None = None,
    window_hours: float = 24.0,
) -> dict[str, Any]:
    """Build the dashboard's host-evidence/check-in read model honestly.

    Host observations remain audit evidence.  ``agent_report`` rows are the
    check-ins whose TEXT WAS COMPOSED BY THE AGENT PROCESS; substrate
    interpretations, initialization rows, and historical unclassified check-ins
    remain separately exposed.  In particular, a heartbeat can prove only that
    the hook's parent PID was alive.  Codex desktop may share that PID across
    chats, so it never promotes a slot into "active agent" state.

    ⛔``agent_report`` IS NOT "the agent chose to check in".  It says who
    composed the text, not what caused the row to exist, and those two come
    apart almost completely.  Measured over the 30 days to 2026-08-19:

        producer              agent_report   substrate_interpretation
        scheduled residents         22057                          0
        session agents                341                       3791

    So 98.5% of ``agent_report`` is a timer firing into a script that composes
    its own status line, and ~92% of live reasoning-agent activity is NOT in
    it, because a session's check-in is composed by the plugin's post-stop
    hook.  Both classifications are correct on their own terms.  What is wrong
    is reading this class as agent ACTIVITY or as volition: filtering on it to
    answer "what did the agents do" returns almost exclusively cron output and
    excludes almost all of the work.

    The prior wording here ("the only agent-authored check-ins") invited that
    reading.  The axis consumers usually want — was this row's existence
    scheduled or chosen — is not recorded anywhere yet; do not infer it from
    this field.  ``reflection_*`` locals below name the epistemic class, not an
    act of reflecting.

    (The cold-start authority guard in ``cold_start_risk_confirmation`` uses the
    same class correctly: it asks whether the SUBSTRATE composed the content,
    which is exactly what the class means, and fails closed on unknowns.)
    """
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    reflections: dict[str, dict[str, Any]] = {}
    for row in reflection_rows:
        agent_id = str(_row_value(row, "agent_id") or "").strip()
        if not agent_id:
            continue
        reflections[agent_id] = {
            "label": _row_value(row, "label"),
            "last_reflection": _as_utc(_row_value(row, "last_reflection_at")),
            "reflection_count": int(_row_value(row, "reflection_count", 0) or 0),
            "last_interpretation": _as_utc(_row_value(row, "last_interpretation_at")),
            "interpretation_count": int(
                _row_value(row, "interpretation_count", 0) or 0
            ),
            "last_bootstrap": _as_utc(_row_value(row, "last_bootstrap_at")),
            "bootstrap_count": int(_row_value(row, "bootstrap_count", 0) or 0),
            "last_unclassified": _as_utc(_row_value(row, "last_unclassified_at")),
            "last_reflection_state": _row_value(row, "last_reflection_state"),
        }

    processes: dict[tuple[str, str], dict[str, Any]] = {}
    for event in events:
        details = event.get("details") if isinstance(event.get("details"), dict) else {}
        agent_id = str(event.get("agent_id") or "").strip()
        slot_hash = str(details.get("slot_hash") or "unknown").strip()
        if not agent_id:
            continue
        observed = _as_utc(details.get("observed_at") or event.get("timestamp"))
        if observed is None:
            continue
        key = (agent_id, slot_hash)
        process = processes.setdefault(
            key,
            {
                "agent_id": agent_id,
                "slot_hash": slot_hash,
                "host_family": str(details.get("host_family") or "unknown"),
                "plugin_version": str(details.get("plugin_version") or ""),
                "execution_mode": "unknown",
                "execution_mode_source": "unspecified",
                "model": "",
                "observation_count": 0,
                "tool_count": 0,
                "tools_in_window": 0,
                "last_host_observation": None,
                "last_tool_activity": None,
                "last_heartbeat": None,
                "latest_kind": None,
                "latest_event_id": None,
                "hook_parent_process_observed_alive": False,
                "seconds_since_last_tool": None,
            },
        )
        process["observation_count"] += 1
        process["tool_count"] = max(
            process["tool_count"],
            _bounded_int(details.get("tool_count"), maximum=10_000_000),
        )
        kind = str(details.get("observation_kind") or "")
        if kind == "activity_rollup":
            process["tools_in_window"] += _bounded_int(
                details.get("tool_delta"), maximum=1_000_000
            )
            if (
                process["last_tool_activity"] is None
                or observed > process["last_tool_activity"]
            ):
                process["last_tool_activity"] = observed
        if (
            process["last_host_observation"] is None
            or observed > process["last_host_observation"]
        ):
            process["last_host_observation"] = observed
            process["latest_kind"] = kind or None
            process["host_family"] = str(details.get("host_family") or "unknown")
            process["plugin_version"] = str(details.get("plugin_version") or "")
            mode = str(details.get("execution_mode") or "unknown").strip().lower()
            process["execution_mode"] = mode if mode in EXECUTION_MODES else "unknown"
            source = (
                str(details.get("execution_mode_source") or "unspecified")
                .strip()
                .lower()
            )
            process["execution_mode_source"] = (
                source if source in EXECUTION_MODE_SOURCES else "unspecified"
            )
            process["model"] = str(details.get("model") or "")[:80]
            process["latest_event_id"] = (
                str(event.get("event_id")) if event.get("event_id") else None
            )
            process["seconds_since_last_tool"] = _optional_bounded_float(
                details.get("seconds_since_last_tool"), maximum=31_536_000.0
            )
        if kind == "heartbeat" and (
            process["last_heartbeat"] is None or observed > process["last_heartbeat"]
        ):
            process["last_heartbeat"] = observed
            process["hook_parent_process_observed_alive"] = (
                details.get("host_process_alive") is True
            )

    rows: list[dict[str, Any]] = []
    for process in processes.values():
        reflection = reflections.get(process["agent_id"], {})
        last_host_observation = process.pop("last_host_observation")
        last_tool_activity = process.pop("last_tool_activity")
        last_heartbeat = process.pop("last_heartbeat")
        last_reflection = reflection.get("last_reflection")
        host_observation_age = max(
            0.0, (current - last_host_observation).total_seconds()
        )
        tool_activity_age = (
            max(0.0, (current - last_tool_activity).total_seconds())
            if last_tool_activity
            else None
        )
        heartbeat_age = (
            max(0.0, (current - last_heartbeat).total_seconds())
            if last_heartbeat
            else None
        )
        reflection_age = (
            max(0.0, (current - last_reflection).total_seconds())
            if last_reflection
            else None
        )
        capsule = _restoration_capsule(
            process,
            reflection,
            last_host_observation=last_host_observation,
            last_tool_activity=last_tool_activity,
            last_heartbeat=last_heartbeat,
        )
        reflection_count = int(reflection.get("reflection_count", 0) or 0)
        interpretation_count = int(reflection.get("interpretation_count", 0) or 0)
        bootstrap_count = int(reflection.get("bootstrap_count", 0) or 0)
        if reflection_count:
            state_update_profile = "agent_report_present"
        elif interpretation_count:
            state_update_profile = "substrate_only"
        elif bootstrap_count:
            state_update_profile = "initialization_only"
        else:
            state_update_profile = "no_state_updates"
        tool_activity_after_report = bool(
            last_tool_activity
            and last_reflection
            and last_tool_activity > last_reflection
        )
        host_observation_after_report = bool(
            last_reflection and last_host_observation > last_reflection
        )
        heartbeat_recent = bool(
            heartbeat_age is not None and heartbeat_age <= RUNTIME_RECENT_SECONDS
        )
        rows.append(
            {
                **process,
                "process_id": f"{process['agent_id']}:{process['slot_hash']}",
                "agent_label": reflection.get("label"),
                "last_host_observation_at": _iso(last_host_observation),
                "last_tool_activity_at": _iso(last_tool_activity),
                "last_heartbeat_at": _iso(last_heartbeat),
                "host_observation_age_seconds": host_observation_age,
                "tool_activity_age_seconds": tool_activity_age,
                "heartbeat_age_seconds": heartbeat_age,
                "tool_activity_recent": bool(
                    tool_activity_age is not None
                    and tool_activity_age <= RUNTIME_RECENT_SECONDS
                ),
                "host_heartbeat_recent": heartbeat_recent,
                "host_process_scope": "hook_parent" if last_heartbeat else None,
                # Backward-compatible keys now use the conservative meaning:
                # only completed-tool evidence can mark a slot operational.
                "last_operational_at": _iso(last_tool_activity),
                "operational_age_seconds": tool_activity_age,
                "operational_recent": bool(
                    tool_activity_age is not None
                    and tool_activity_age <= RUNTIME_RECENT_SECONDS
                ),
                # Deprecated, intentionally conservative: the observer only
                # knows about a hook-parent PID, never a per-agent process.
                "host_process_alive": False,
                "last_reflection_at": _iso(last_reflection),
                "last_agent_report_at": _iso(last_reflection),
                "reflection_age_seconds": reflection_age,
                "reflection_count": reflection_count,
                "agent_report_count": reflection_count,
                "last_interpretation_at": _iso(reflection.get("last_interpretation")),
                "substrate_interpretation_count": interpretation_count,
                "last_bootstrap_at": _iso(reflection.get("last_bootstrap")),
                "bootstrap_count": bootstrap_count,
                "state_update_profile": state_update_profile,
                "last_unclassified_at": _iso(reflection.get("last_unclassified")),
                "restoration_capsule": capsule,
                "tool_activity_after_agent_report": tool_activity_after_report,
                "host_observation_after_agent_report": host_observation_after_report,
                "operational_after_reflection": tool_activity_after_report,
            }
        )

    rows.sort(key=lambda row: row["last_host_observation_at"] or "", reverse=True)
    host_observation_times = [
        parsed
        for row in rows
        if (parsed := _as_utc(row["last_host_observation_at"])) is not None
    ]
    tool_activity_times = [
        parsed
        for row in rows
        if (parsed := _as_utc(row["last_tool_activity_at"])) is not None
    ]
    last_host_observation = max(host_observation_times, default=None)
    last_tool_activity = max(tool_activity_times, default=None)
    last_reflection = max(
        (r["last_reflection"] for r in reflections.values() if r["last_reflection"]),
        default=None,
    )
    return {
        "success": True,
        "window_hours": window_hours,
        "generated_at": current.isoformat(),
        "summary": {
            "processes": len(rows),
            "observed_slots": len(rows),
            "agents": len({row["agent_id"] for row in rows}),
            "recent_processes": sum(1 for row in rows if row["operational_recent"]),
            "recent_tool_activity_slots": sum(
                1 for row in rows if row["tool_activity_recent"]
            ),
            "recent_host_heartbeat_slots": sum(
                1 for row in rows if row["host_heartbeat_recent"]
            ),
            "observations": sum(row["observation_count"] for row in rows),
            "processes_after_reflection": sum(
                1 for row in rows if row["operational_after_reflection"]
            ),
            "host_observations_after_agent_report": sum(
                1 for row in rows if row["host_observation_after_agent_report"]
            ),
            "slots_without_agent_report": sum(
                1 for row in rows if row["agent_report_count"] == 0
            ),
            "last_operational_at": _iso(last_tool_activity),
            "last_host_observation_at": _iso(last_host_observation),
            "last_reflection_at": _iso(last_reflection),
            "last_agent_report_at": _iso(last_reflection),
            "execution_modes": {
                mode: sum(1 for row in rows if row["execution_mode"] == mode)
                for mode in sorted(EXECUTION_MODES)
                if any(row["execution_mode"] == mode for row in rows)
            },
        },
        "processes": rows,
        "semantics": {
            "host_observation": (
                "identity-bound hook receipts or hook-parent PID heartbeats; "
                "never proof of continuous agent runtime and never EISV"
            ),
            "agent_checkin": "agent_state rows explicitly labeled agent_report",
            "turn_summary": (
                "substrate_interpretation rows, commonly Codex Stop summaries, "
                "remain non-agent-authored"
            ),
            "initialization": "synthetic bootstrap rows are not real check-ins",
            "compatibility": (
                "the /v1/runtime namespace and process/operational keys are legacy; "
                "host_process_alive is deliberately false; prefer scoped "
                "hook-parent-observed and tool-activity fields"
            ),
        },
    }


async def read_runtime_activity(
    *, window_hours: float = 24.0, limit: int = 1000
) -> dict[str, Any]:
    """Read recent runtime evidence plus authored-reflection clocks."""
    now = datetime.now(timezone.utc)
    start_time = (now - timedelta(hours=window_hours)).isoformat()
    from src.audit_db import query_audit_events_async

    events = await query_audit_events_async(
        event_types=list(RUNTIME_EVENT_TYPES),
        start_time=start_time,
        limit=limit,
        order="desc",
    )
    agent_ids = sorted(
        {str(event.get("agent_id")) for event in events if event.get("agent_id")}
    )
    reflection_rows: list[Any] = []
    if agent_ids:
        from src.db import get_db
        from src.db.mixins.identity import fetch_agent_identities_for_ids
        from src.db.mixins.state import fetch_runtime_reflection_summary_by_identity

        db = get_db()
        async with db.acquire() as conn:
            agent_rows = await fetch_agent_identities_for_ids(conn, agent_ids)
            identity_ids = [
                int(row["identity_id"])
                for row in agent_rows
                if row["identity_id"] is not None
            ]
            state_rows = await fetch_runtime_reflection_summary_by_identity(
                conn, identity_ids
            )
        state_by_identity = {int(row["identity_id"]): row for row in state_rows}
        grouped: dict[tuple[str, Any], dict[str, Any]] = {}
        for agent_row in agent_rows:
            key = (agent_row["agent_id"], agent_row["label"])
            entry = grouped.setdefault(
                key,
                {
                    "agent_id": agent_row["agent_id"],
                    "label": agent_row["label"],
                    "last_reflection_at": None,
                    "reflection_count": 0,
                    "last_interpretation_at": None,
                    "interpretation_count": 0,
                    "last_bootstrap_at": None,
                    "bootstrap_count": 0,
                    "last_unclassified_at": None,
                    "last_reflection_state": None,
                },
            )
            identity_id = agent_row["identity_id"]
            if identity_id is None:
                continue
            state = state_by_identity.get(int(identity_id))
            if state is None:
                continue
            entry["reflection_count"] += int(state["reflection_count"] or 0)
            entry["interpretation_count"] += int(state["interpretation_count"] or 0)
            entry["bootstrap_count"] += int(state["bootstrap_count"] or 0)
            for field_name in (
                "last_interpretation_at",
                "last_bootstrap_at",
                "last_unclassified_at",
            ):
                candidate = state[field_name]
                if candidate is not None and (
                    entry[field_name] is None or candidate > entry[field_name]
                ):
                    entry[field_name] = candidate
            candidate_refl = state["last_reflection_at"]
            if candidate_refl is not None and (
                entry["last_reflection_at"] is None
                or candidate_refl > entry["last_reflection_at"]
            ):
                entry["last_reflection_at"] = candidate_refl
                entry["last_reflection_state"] = state["last_reflection_state"]
        reflection_rows = list(grouped.values())
    return summarize_runtime_activity(
        events, reflection_rows, now=now, window_hours=window_hours
    )


def _bounded_int(value: Any, *, default: int = 0, maximum: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    return max(0, min(maximum, parsed))


def _bounded_float(value: Any, *, default: float = 0.0, maximum: float) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        parsed = default
    return max(0.0, min(maximum, parsed))


def _optional_bounded_float(value: Any, *, maximum: float) -> float | None:
    if value in (None, ""):
        return None
    return _bounded_float(value, maximum=maximum)


def _parse_observed_at(value: Any, field: str = "observed_at") -> datetime:
    if value in (None, ""):
        return datetime.now(timezone.utc)
    if not isinstance(value, str):
        raise RuntimeObservationError(f"'{field}' must be an ISO 8601 string")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise RuntimeObservationError(
            f"'{field}' must be an ISO 8601 string"
        ) from exc
    if parsed.tzinfo is None:
        raise RuntimeObservationError(f"'{field}' must include a timezone")
    return parsed.astimezone(timezone.utc)


def _session_is_live(session: Any, now: datetime) -> bool:
    if not bool(getattr(session, "is_active", False)):
        return False
    expires_at = getattr(session, "expires_at", None)
    if expires_at is None:
        return False
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    return expires_at > now


def _required_count(payload: dict[str, Any], field: str, *, maximum: int) -> int:
    """A count the caller must state: an int in range, never a bool or a default.

    ``bool`` is a subclass of ``int`` in Python, so ``True`` would otherwise be
    stored as 1. A missing count is refused rather than read as zero, because
    for this kind "not reported" and "none" are different facts.
    """
    value = payload.get(field)
    if isinstance(value, bool) or not isinstance(value, int):
        raise RuntimeObservationError(f"'{field}' must be an integer")
    if value < 0 or value > maximum:
        raise RuntimeObservationError(f"'{field}' must be between 0 and {maximum}")
    return value


def _normalize_tool_outcomes(payload: dict[str, Any]) -> dict[str, Any]:
    """Validate the counts of one tool-outcome window.

    ``tool_delta`` counts tool calls whose result landed in the window.
    ``tool_error_delta`` counts those the host marked as errors.
    ``tool_not_executed_delta`` counts the errors the host's record shows never
    ran (refused, blocked or interrupted), as far as the sender could
    recognize them. ``repeat_failure_delta`` counts executed errors identical
    to an earlier failing call. Each is a subset of the one before it or of
    the errors, and a payload that says otherwise is refused, not stored.
    """
    tool_delta = _required_count(payload, "tool_delta", maximum=1_000_000)
    errors = _required_count(payload, "tool_error_delta", maximum=1_000_000)
    not_executed = _required_count(payload, "tool_not_executed_delta", maximum=1_000_000)
    repeats = _required_count(payload, "repeat_failure_delta", maximum=1_000_000)
    unknown = None
    if "tool_unknown_status_delta" in payload:
        unknown = _required_count(payload, "tool_unknown_status_delta", maximum=1_000_000)
        if errors + unknown > tool_delta:
            raise RuntimeObservationError(
                "errors plus unknown statuses cannot exceed 'tool_delta'"
            )
    if errors > tool_delta:
        raise RuntimeObservationError("'tool_error_delta' cannot exceed 'tool_delta'")
    if not_executed > errors:
        raise RuntimeObservationError(
            "'tool_not_executed_delta' cannot exceed 'tool_error_delta'"
        )
    if repeats > errors - not_executed:
        raise RuntimeObservationError(
            "'repeat_failure_delta' cannot exceed the executed errors"
        )
    truncated = payload.get("window_truncated")
    if not isinstance(truncated, bool):
        raise RuntimeObservationError("'window_truncated' must be true or false")
    basis = str(payload.get("window_basis") or "").strip().lower()
    if basis not in TOOL_OUTCOME_WINDOW_BASES:
        raise RuntimeObservationError(
            f"'window_basis' must be one of {sorted(TOOL_OUTCOME_WINDOW_BASES)}"
        )
    result = {
        "tool_delta": tool_delta,
        "tool_error_delta": errors,
        "tool_not_executed_delta": not_executed,
        "repeat_failure_delta": repeats,
        # True when the window is known to be incomplete, so every count in it
        # is a lower bound.
        "window_truncated": truncated,
        "window_basis": basis,
    }
    # Omission by older producers means unreported coverage, not zero unknowns.
    if unknown is not None:
        result["tool_unknown_status_delta"] = unknown
    return result


def _reported_count(payload: Mapping[str, Any], field: str) -> int | None:
    """A stored count, or None when the row did not report one."""
    value = payload.get(field)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def classify_tool_outcome_window(
    *,
    tool_calls: int | None,
    marked_errors: int | None,
    not_executed: int | None,
    repeated_failures: int | None,
    unknown_status: int | None = None,
    unknown_status_lower_bound: int = 0,
    lower_bound: bool = False,
    turns_recorded: int | None = None,
    window_hours: int | float | None = None,
    availability: str = "recorded",
) -> dict[str, Any]:
    """Partition host tool-outcome counts into measurement-only execution regimes.

    Separates three qualitatively different host error counts that raw
    ``tool_error_rate`` collapses together:
    1. ``invocation_faults`` (``not_executed``): refused, blocked, or interrupted
       calls that never ran.
    2. ``repeat_failure_thrash`` (``repeated_failures``): executed errors
       identical to an earlier failing call (which may precede this window).
    3. ``first_occurrence_executed_errors`` (``(marked_errors - not_executed) -
       repeated_failures``): executed errors not marked as repeats of an
       earlier failing call (including single-pass diagnostic probes as well
       as the first failure of a series that later repeated).

    Measurement-only: never blended into ``E_base``, risk, or policy actions.
    """
    valid_unknown = (
        unknown_status
        if isinstance(unknown_status, int)
        and not isinstance(unknown_status, bool)
        and unknown_status >= 0
        else None
    )
    known_unknown_min = (
        max(0, int(unknown_status_lower_bound))
        if isinstance(unknown_status_lower_bound, int)
        and not isinstance(unknown_status_lower_bound, bool)
        else 0
    )
    if valid_unknown is not None and valid_unknown > known_unknown_min:
        known_unknown_min = valid_unknown

    counts_valid = (
        availability == "recorded"
        and (turns_recorded is None or turns_recorded > 0)
        and all(
            isinstance(v, int) and not isinstance(v, bool) and v >= 0
            for v in (tool_calls, marked_errors, not_executed, repeated_failures)
        )
        and not_executed <= marked_errors <= tool_calls  # type: ignore[operator]
        and repeated_failures <= (marked_errors - not_executed)  # type: ignore[operator]
    )
    is_lower_bound = bool(lower_bound)
    complete = counts_valid and not is_lower_bound
    base: dict[str, Any] = {
        "schema": HOST_EXECUTION_TRACE_SCHEMA,
        "mode": "measurement_only",
        "policy_applied": False,
        "blended_into_eisv": False,
        "availability": availability,
        "complete": complete,
        "lower_bound": is_lower_bound,
    }
    if turns_recorded is not None:
        base["turns_recorded"] = int(turns_recorded)
    if window_hours is not None:
        base["window_hours"] = window_hours

    if not counts_valid:
        if availability.startswith("unavailable"):
            regime = "unavailable"
        elif turns_recorded == 0 or availability == "empty_window":
            regime = "unobserved"
        else:
            regime = "incomplete"
        base.update(
            {
                "tool_calls": tool_calls if isinstance(tool_calls, int) and not isinstance(tool_calls, bool) else None,
                "executed_calls": None,
                "marked_errors": marked_errors if isinstance(marked_errors, int) and not isinstance(marked_errors, bool) else None,
                "executed_errors": None,
                "invocation_faults": None,
                "first_occurrence_executed_errors": None,
                "repeat_failure_thrash": None,
                "unknown_status": valid_unknown,
                "unknown_status_lower_bound": known_unknown_min,
                "thrash_share_of_executed_errors": None,
                "invocation_fault_share_of_errors": None,
                "dominant_regime": regime,
            }
        )
        return base

    assert tool_calls is not None
    assert marked_errors is not None
    assert not_executed is not None
    assert repeated_failures is not None

    executed_calls = tool_calls - not_executed
    executed_errors = marked_errors - not_executed
    invocation_faults = not_executed
    repeat_thrash = repeated_failures
    first_occurrence_errors = executed_errors - repeat_thrash

    thrash_share = (
        round(repeat_thrash / executed_errors, 4) if executed_errors > 0 else None
    )
    fault_share = (
        round(invocation_faults / marked_errors, 4) if marked_errors > 0 else None
    )

    if tool_calls == 0:
        dominant = "truncated_lower_bound" if is_lower_bound else "idle"
    elif marked_errors == 0:
        if known_unknown_min > 0:
            dominant = "unknown_status_present"
        elif is_lower_bound:
            dominant = "truncated_lower_bound"
        elif valid_unknown == 0:
            dominant = "clean_execution"
        else:
            dominant = "unverified_status_coverage"
    elif (
        repeat_thrash > 0
        and repeat_thrash >= invocation_faults
        and repeat_thrash >= first_occurrence_errors
    ):
        dominant = "repeat_failure_thrash"
    elif (
        invocation_faults > first_occurrence_errors
        and invocation_faults > repeat_thrash
    ):
        dominant = "invocation_fault"
    elif repeat_thrash > 0:
        dominant = "mixed_executed_errors"
    else:
        dominant = "first_occurrence_errors"

    base.update(
        {
            "tool_calls": tool_calls,
            "executed_calls": executed_calls,
            "marked_errors": marked_errors,
            "executed_errors": executed_errors,
            "invocation_faults": invocation_faults,
            "first_occurrence_executed_errors": first_occurrence_errors,
            "repeat_failure_thrash": repeat_thrash,
            "unknown_status": valid_unknown,
            "unknown_status_lower_bound": known_unknown_min,
            "thrash_share_of_executed_errors": thrash_share,
            "invocation_fault_share_of_errors": fault_share,
            "dominant_regime": dominant,
        }
    )
    return base


def tool_outcome_reading(payload: Mapping[str, Any]) -> dict[str, Any]:
    """The counts of one stored tool-outcome row, under reader-facing names.

    A count the row did not carry is None, never 0. ``lower_bound`` is True
    when the window is known to be incomplete, so its counts are minimums.
    """
    tool_calls = _reported_count(payload, "tool_delta")
    marked_errors = _reported_count(payload, "tool_error_delta")
    not_executed = _reported_count(payload, "tool_not_executed_delta")
    repeated_failures = _reported_count(payload, "repeat_failure_delta")
    unknown_status = _reported_count(payload, "tool_unknown_status_delta")
    lower_bound = payload.get("window_truncated") is True
    return {
        "tool_calls": tool_calls,
        "marked_errors": marked_errors,
        "not_executed": not_executed,
        "repeated_failures": repeated_failures,
        "unknown_status": unknown_status,
        "lower_bound": lower_bound,
        "host": str(payload.get("host_family") or "") or None,
        "execution_trace": classify_tool_outcome_window(
            tool_calls=tool_calls,
            marked_errors=marked_errors,
            not_executed=not_executed,
            repeated_failures=repeated_failures,
            unknown_status=unknown_status,
            lower_bound=lower_bound,
        ),
    }


async def read_tool_outcomes(
    agent_id: str, *, hours: int = 24, limit: int = 500, recent: int = 10,
) -> dict[str, Any]:
    """One agent's tool-outcome counts over the last ``hours``, unscored.

    ``turns_recorded`` 0 means no record in the window, which is not the same
    as no tool calls: a host without the hook sends nothing.
    """
    from src.audit_db import query_audit_events_async

    start = datetime.now(timezone.utc) - timedelta(hours=hours)
    rows = await query_audit_events_async(
        agent_id=agent_id, event_type=TOOL_OUTCOME_EVENT_TYPE,
        start_time=start.isoformat(), limit=limit + 1, order="desc",
    )
    more = len(rows) > limit
    turns = [
        {"ts": row.get("timestamp"), **tool_outcome_reading(_as_mapping(row.get("details")))}
        for row in rows[:limit]
    ]

    def total(field: str) -> int | None:
        # One turn without the count makes the total unknown: summing the rest
        # would read the missing one as zero.
        values = [turn[field] for turn in turns]
        return sum(values) if values and None not in values else None

    tool_calls = total("tool_calls")
    marked_errors = total("marked_errors")
    not_executed = total("not_executed")
    repeated_failures = total("repeated_failures")
    unknown_status = total("unknown_status")
    known_unknown_min = sum(
        t["unknown_status"]
        for t in turns
        if isinstance(t["unknown_status"], int) and not isinstance(t["unknown_status"], bool)
    )
    lower_bound = more or any(turn["lower_bound"] for turn in turns)

    return {
        "window_hours": hours,
        "turns_recorded": len(turns),
        "tool_calls": tool_calls,
        "marked_errors": marked_errors,
        "not_executed": not_executed,
        "repeated_failures": repeated_failures,
        "unknown_status": unknown_status,
        "lower_bound": lower_bound,
        "execution_trace": classify_tool_outcome_window(
            tool_calls=tool_calls,
            marked_errors=marked_errors,
            not_executed=not_executed,
            repeated_failures=repeated_failures,
            unknown_status=unknown_status,
            unknown_status_lower_bound=known_unknown_min,
            lower_bound=lower_bound,
            turns_recorded=len(turns),
            window_hours=hours,
            availability="recorded" if turns_recorded_positive(len(turns)) else "empty_window",
        ),
        "recent_turns": list(reversed(turns[:recent])) if recent > 0 else [],
        "note": TOOL_OUTCOME_NOTE,
    }


def turns_recorded_positive(count: int) -> bool:
    return count > 0


HOST_EXECUTION_FETCH_TIMEOUT_S = 0.25
MAX_INFLIGHT_HOST_TRACE_TASKS = 4
_inflight_host_trace_tasks: set[asyncio.Task[Any]] = set()


def _discard_host_trace_task(task: asyncio.Task[Any]) -> None:
    _inflight_host_trace_tasks.discard(task)
    if not task.cancelled():
        try:
            task.exception()
        except BaseException:
            pass


async def ensure_host_execution_sibling_trace_async(
    agent_id: str | None,
    agent_state: dict[str, Any] | None,
    *,
    window_hours: int = 1,
    timeout_seconds: float = HOST_EXECUTION_FETCH_TIMEOUT_S,
) -> dict[str, Any]:
    """Bounded unlocked fetch of the recent host-execution sibling trace.

    Runs ``read_tool_outcomes`` in a shielded background task (with an in-flight
    concurrency cap) so the caller never waits past ``timeout_seconds`` even if
    connection release stalls, and late DB pool checkouts always finish their
    ``acquire()`` cleanup rather than leaking a connection on cancellation.
    """
    if isinstance(agent_state, dict) and isinstance(
        agent_state.get("_host_execution_sibling_trace"), dict
    ):
        return agent_state["_host_execution_sibling_trace"]
    for finished_task in list(_inflight_host_trace_tasks):
        if finished_task.done():
            _discard_host_trace_task(finished_task)

    if not agent_id or agent_id == "_simulation_temp_":
        availability = "unavailable:no_agent_id" if not agent_id else "unavailable:simulation_temp"
        trace = classify_tool_outcome_window(
            tool_calls=None,
            marked_errors=None,
            not_executed=None,
            repeated_failures=None,
            turns_recorded=None,
            window_hours=window_hours,
            availability=availability,
        )
    elif len(_inflight_host_trace_tasks) >= MAX_INFLIGHT_HOST_TRACE_TASKS:
        trace = classify_tool_outcome_window(
            tool_calls=None,
            marked_errors=None,
            not_executed=None,
            repeated_failures=None,
            turns_recorded=None,
            window_hours=window_hours,
            availability="unavailable:backpressure",
        )
    else:
        task: asyncio.Task[Any] | None = None
        try:
            task = asyncio.create_task(
                read_tool_outcomes(agent_id, hours=window_hours, limit=50, recent=0)
            )
            _inflight_host_trace_tasks.add(task)
            task.add_done_callback(_discard_host_trace_task)
            window = await asyncio.wait_for(
                asyncio.shield(task),
                timeout=timeout_seconds,
            )
            if isinstance(window, dict) and isinstance(window.get("execution_trace"), dict):
                trace = dict(window["execution_trace"])
            else:
                trace = classify_tool_outcome_window(
                    tool_calls=None,
                    marked_errors=None,
                    not_executed=None,
                    repeated_failures=None,
                    turns_recorded=None,
                    window_hours=window_hours,
                    availability="unavailable:db_unavailable",
                )
        except asyncio.TimeoutError:
            _logger.debug(
                "Host-execution sibling trace timed out after %.2fs for %s",
                timeout_seconds,
                agent_id,
            )
            trace = classify_tool_outcome_window(
                tool_calls=None,
                marked_errors=None,
                not_executed=None,
                repeated_failures=None,
                turns_recorded=None,
                window_hours=window_hours,
                availability="unavailable:timeout",
            )
        except Exception as exc:
            _logger.debug(
                "Host-execution sibling trace query failed for %s: %s",
                agent_id,
                exc,
            )
            trace = classify_tool_outcome_window(
                tool_calls=None,
                marked_errors=None,
                not_executed=None,
                repeated_failures=None,
                turns_recorded=None,
                window_hours=window_hours,
                availability=f"unavailable:query_error:{type(exc).__name__}",
            )
        finally:
            if task is not None and task.done():
                _discard_host_trace_task(task)
    if isinstance(agent_state, dict):
        agent_state["_host_execution_sibling_trace"] = trace
    return trace


def _normalize_probe(payload: dict[str, Any]) -> dict[str, Any]:
    """Validate a continuity-probe answer and the compaction it answers.

    The answer is the agent's (``agent_report``); ``no_answer`` is the hook
    noting that the agent gave none, so it stays a substrate observation.
    ``compaction_agent_uuid`` names the identity the compaction was recorded
    on. It may differ from the posting identity when the agent minted in
    between, which is itself part of what the probe is read beside.
    """
    answer = str(payload.get("probe_answer") or "").strip().lower()
    if answer not in PROBE_ANSWERS:
        raise RuntimeObservationError(
            f"'probe_answer' must be one of {list(PROBE_ANSWERS)}"
        )
    version = str(payload.get("probe_version") or "").strip().lower()
    if not _PROBE_VERSION_RE.fullmatch(version):
        raise RuntimeObservationError("missing or invalid 'probe_version'")
    raw_compacted = str(payload.get("compaction_agent_uuid") or "").strip()
    try:
        compaction_agent_uuid = str(uuid.UUID(raw_compacted))
    except (ValueError, AttributeError) as exc:
        raise RuntimeObservationError("'compaction_agent_uuid' must be a UUID") from exc
    if payload.get("compaction_observed_at") in (None, ""):
        raise RuntimeObservationError("missing 'compaction_observed_at'")
    compaction_observed_at = _parse_observed_at(
        payload.get("compaction_observed_at"), "compaction_observed_at"
    )
    guidance_present = payload.get("guidance_present")
    if not isinstance(guidance_present, bool):
        raise RuntimeObservationError("'guidance_present' must be a boolean")
    authored = answer != "no_answer"
    return {
        "probe_answer": answer,
        "probe_version": version,
        "compaction_agent_uuid": compaction_agent_uuid,
        "compaction_observed_at": compaction_observed_at.isoformat(),
        "guidance_present": guidance_present,
        "epistemic_class": "agent_report" if authored else "substrate_observation",
        "agent_authored": authored,
    }


def _normalize(
    payload: dict[str, Any],
) -> tuple[str, str, str, datetime, dict[str, Any]]:
    raw_agent = str(payload.get("agent_uuid") or "").strip()
    try:
        agent_uuid = str(uuid.UUID(raw_agent))
    except (ValueError, AttributeError) as exc:
        raise RuntimeObservationError("'agent_uuid' must be a UUID") from exc

    client_session_id = str(payload.get("client_session_id") or "").strip()
    if not client_session_id or len(client_session_id) > 256:
        raise RuntimeObservationError("missing or invalid 'client_session_id'")

    kind = str(payload.get("observation_kind") or "").strip().lower()
    if kind not in VALID_KINDS:
        raise RuntimeObservationError(
            f"'observation_kind' must be one of {sorted(VALID_KINDS)}"
        )

    host_family = str(payload.get("host_family") or "codex").strip().lower()
    if not _HOST_RE.fullmatch(host_family):
        raise RuntimeObservationError("missing or invalid 'host_family'")

    execution_mode = str(payload.get("execution_mode") or "unknown").strip().lower()
    if execution_mode not in EXECUTION_MODES:
        raise RuntimeObservationError(
            f"'execution_mode' must be one of {sorted(EXECUTION_MODES)}"
        )
    execution_mode_source = (
        str(payload.get("execution_mode_source") or "unspecified").strip().lower()
    )
    if execution_mode_source not in EXECUTION_MODE_SOURCES:
        raise RuntimeObservationError(
            f"'execution_mode_source' must be one of {sorted(EXECUTION_MODE_SOURCES)}"
        )
    if (execution_mode == "unknown") != (execution_mode_source == "unspecified"):
        raise RuntimeObservationError(
            "'execution_mode' and 'execution_mode_source' must either both be "
            "unknown/unspecified or both describe explicit provenance"
        )

    slot_hash = str(payload.get("slot_hash") or "").strip().lower()
    if not _SLOT_HASH_RE.fullmatch(slot_hash):
        raise RuntimeObservationError("missing or invalid 'slot_hash'")

    observed_at = _parse_observed_at(payload.get("observed_at"))
    from src.model_harness_provenance import build_runtime_provenance_from_values

    runtime_provenance = build_runtime_provenance_from_values(
        model_identifier=payload.get("model"),
        model_provider=payload.get("model_provider"),
        model_source=(
            str(payload.get("model_source") or "harness_reported")
            if payload.get("model")
            else "unavailable"
        ),
        model_exact=bool(payload.get("model")),
        model_channel="host_hook_payload",
        harness_type=host_family,
        harness_type_source="harness_reported",
        harness_version=payload.get("harness_version"),
        harness_version_source=(
            "harness_reported" if payload.get("harness_version") else "unavailable"
        ),
        adapter_type="unitares-governance-plugin",
        adapter_version=payload.get("plugin_version"),
        adapter_source="harness_reported",
    )
    normalized: dict[str, Any] = {
        "schema_version": 1,
        "observation_kind": kind,
        "host_family": host_family,
        "execution_mode": execution_mode,
        "execution_mode_source": execution_mode_source,
        "model": runtime_provenance["model"]["identifier"] or "",
        "runtime_provenance": runtime_provenance,
        "slot_hash": slot_hash,
        "observed_at": observed_at.isoformat(),
        "received_at": datetime.now(timezone.utc).isoformat(),
        "tool_count": _bounded_int(payload.get("tool_count"), maximum=10_000_000),
        "tool_delta": _bounded_int(payload.get("tool_delta"), maximum=1_000_000),
        "window_seconds": _bounded_float(
            payload.get("window_seconds"), maximum=31_536_000.0
        ),
        "seconds_since_last_tool": _optional_bounded_float(
            payload.get("seconds_since_last_tool"), maximum=31_536_000.0
        ),
        "plugin_version": str(payload.get("plugin_version") or "")[:64],
        "epistemic_class": "substrate_observation",
        "measurement_scope": {
            "heartbeat": "hook_parent_process_liveness",
            COMPACTION_KIND: "host_reported_context_compaction",
            PROBE_KIND: "agent_reported_continuity_belief",
            TOOL_OUTCOME_KIND: "host_transcript_tool_results",
        }.get(kind, "completed_tool_event_receipts"),
        "host_process_scope": "hook_parent" if kind == "heartbeat" else None,
        "session_activity_evidence": False,
        "agent_runtime_evidence": False,
        "agent_authored": False,
        "eisv_written": False,
    }
    if kind == "heartbeat":
        if payload.get("host_process_alive") is not True:
            raise RuntimeObservationError(
                "heartbeat requires 'host_process_alive': true"
            )
        normalized["host_process_alive"] = True
    elif kind == COMPACTION_KIND:
        # The host replaced this session's context with a summary and kept
        # running. That is not tool activity and must not extend the session.
        normalized["tool_delta"] = 0
    elif kind == PROBE_KIND:
        normalized["tool_delta"] = 0
        normalized.update(_normalize_probe(payload))
    elif kind == TOOL_OUTCOME_KIND:
        # Counts of what already happened. They are not evidence that the
        # session is running now, so they never extend it.
        normalized.update(_normalize_tool_outcomes(payload))
    else:
        normalized["session_activity_evidence"] = normalized["tool_delta"] > 0

    raw_event_id = str(payload.get("event_id") or "").strip()
    if raw_event_id:
        try:
            event_id = str(uuid.UUID(raw_event_id))
        except ValueError as exc:
            raise RuntimeObservationError("'event_id' must be a UUID") from exc
    else:
        stable_key_parts = [
            agent_uuid,
            client_session_id,
            kind,
            normalized["observed_at"],
        ]
        if kind == "activity_rollup":
            stable_key_parts.append(str(normalized["tool_count"]))
        stable_key = "|".join(stable_key_parts)
        event_id = str(uuid.uuid5(_EVENT_NAMESPACE, stable_key))
    return agent_uuid, client_session_id, event_id, observed_at, normalized


async def record_runtime_observation(payload: dict[str, Any]) -> dict[str, Any]:
    """Validate, identity-bind, and persist one host observation."""
    if not isinstance(payload, dict):
        raise RuntimeObservationError("body must be a JSON object")

    agent_uuid, session_id, event_id, observed_at, normalized = _normalize(payload)

    from src.db import get_db

    db = get_db()
    # A keyed stable session id authenticates itself and need not have a live
    # stored session row (a resident that resumed by token or UDS
    # attestation, or one whose row expired): accept it when it verifies for
    # this agent, whatever the row says (src/mcp_handlers/identity/
    # stable_session.py). Other ids still need a live row bound to the agent.
    from src.mcp_handlers.identity.stable_session import classify, legacy_refused, resolve_keyed

    if legacy_refused(session_id):
        # A legacy agent-{uuid12} id is computable from the public UUID; the
        # legacy policy applies here as at resolution.
        raise RuntimeObservationError(
            "legacy client session id is not accepted",
            status_code=409,
            code="legacy_session_id",
        )
    keyed_ok = False
    if classify(session_id) == "keyed":
        keyed_uuid, _refused = await resolve_keyed(session_id)
        keyed_ok = keyed_uuid is not None and keyed_uuid == agent_uuid
        if not keyed_ok:
            # A keyed id that does not verify for this agent is refused here,
            # never looked up as a stored row.
            raise RuntimeObservationError(
                "client session is not valid for this identity",
                status_code=409,
                code="identity_session_mismatch",
            )
    session = None if keyed_ok else await db.get_session(session_id)
    if session is None:
        if not keyed_ok:
            raise RuntimeObservationError(
                "client session is not bound",
                status_code=409,
                code="session_unbound",
            )
    if not keyed_ok and getattr(session, "agent_id", None) != agent_uuid:
        raise RuntimeObservationError(
            "client session is bound to a different identity",
            status_code=409,
            code="identity_session_mismatch",
        )
    if not keyed_ok and not _session_is_live(session, datetime.now(timezone.utc)):
        raise RuntimeObservationError(
            "client session is inactive or expired",
            status_code=409,
            code="session_inactive",
        )

    canonical = json.dumps(
        {
            "agent_uuid": agent_uuid,
            "client_session_id": session_id,
            **normalized,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    raw_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    from src.audit_db import append_audit_event_async

    persisted = await append_audit_event_async(
        {
            "timestamp": observed_at,
            "event_id": event_id,
            "event_type": RUNTIME_EVENT_PREFIX + normalized["observation_kind"],
            "agent_id": agent_uuid,
            "session_id": session_id,
            # Keep host evidence out of audit confidence fallbacks used by
            # outcome calibration. Measurement certainty is encoded by the
            # explicit event type/scope, not the confidence column.
            "confidence": 0.0,
            "details": normalized,
        },
        raw_hash=raw_hash,
    )
    if not persisted:
        raise RuntimeObservationError(
            "runtime observation could not be persisted",
            status_code=503,
            code="persistence_failed",
        )

    # Only a non-empty completed-tool rollup is evidence that this Codex slot
    # did work. A heartbeat may observe a shared app-server parent long after a
    # chat/worktree ended, so it must never prolong the identity session.
    session_activity_refreshed = False
    if normalized["session_activity_evidence"]:
        try:
            session_activity_refreshed = bool(
                await db.update_session_activity(session_id)
            )
        except Exception:
            pass

    return {
        "success": True,
        "event_id": event_id,
        "event_type": RUNTIME_EVENT_PREFIX + normalized["observation_kind"],
        "agent_uuid": agent_uuid,
        "client_session_id": session_id,
        "epistemic_class": normalized["epistemic_class"],
        "measurement_scope": normalized["measurement_scope"],
        # The stored time, which a probe answer names as its compaction's
        # compaction_observed_at; the server stamps it when the post omits it.
        "observed_at": normalized["observed_at"],
        "session_activity_refreshed": session_activity_refreshed,
        "agent_runtime_evidence": False,
        "eisv_written": False,
    }
