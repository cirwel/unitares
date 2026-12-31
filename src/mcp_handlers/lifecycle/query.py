"""
Lifecycle query handlers — read-only agent listing and metadata retrieval.

Extracted from handlers.py for maintainability.
"""

import asyncio
import hashlib
import uuid
from dataclasses import dataclass
from typing import Any, Optional, Sequence
from mcp.types import TextContent
from datetime import datetime, timedelta, timezone

from src.agent_metadata_persistence import cache_current_metadata, observe_metadata_fill
from src.mcp_handlers.shared import lazy_mcp_server as mcp_server
from ..types import ToolArgumentsDict
from ..utils import (
    require_registered_agent,
    success_response,
    error_response,
)
from ..error_helpers import (
    system_error as system_error_helper,
)
from ..decorators import mcp_tool
from ..support.coerce import safe_float
from ..support.naming_helpers import disambiguate_public_handle
from src.logging_utils import get_logger

from .helpers import _is_test_agent

logger = get_logger(__name__)


def _is_uuid_like_agent_id(value: Any) -> bool:
    """Return True for identifiers that could be used as UUID credentials."""
    if not isinstance(value, str) or not value:
        return False
    try:
        uuid.UUID(value)
        return True
    except (TypeError, ValueError, AttributeError):
        pass

    if value.startswith("agent-"):
        suffix = value[6:]
        return (
            len(suffix) >= 12
            and all(ch in "0123456789abcdefABCDEF" for ch in suffix[:12])
        )
    return False


def _public_agent_identifier(agent_id: str, meta: Any) -> str:
    # Disambiguate the bucket-form public_agent_id ({Model}_{date}) with the
    # agent's uuid8 fragment so distinct agents minted same-model/same-day do
    # not render as identical "duplicate" rows. agent_id is the registry UUID
    # in the primary call path, so it backstops a missing meta.agent_uuid.
    handle = disambiguate_public_handle(
        getattr(meta, "public_agent_id", None),
        getattr(meta, "structured_id", None),
        getattr(meta, "agent_uuid", None) or agent_id,
    )
    if handle:
        return handle
    for attr in ("label", "display_name"):
        value = getattr(meta, attr, None)
        if value:
            return str(value)
    digest = hashlib.sha256(str(agent_id).encode("utf-8")).hexdigest()[:12]
    return f"agent-redacted-{digest}"


def _can_disclose_agent_uuid(
    agent_id: Optional[str],
    *,
    caller_uuid: Optional[str],
    operator_caller: bool,
) -> bool:
    if not agent_id:
        return True
    if operator_caller or agent_id == caller_uuid:
        return True
    return not _is_uuid_like_agent_id(agent_id)


def _visible_agent_identifier(
    agent_id: str,
    meta: Any,
    *,
    caller_uuid: Optional[str],
    operator_caller: bool,
) -> tuple[str, bool]:
    if _can_disclose_agent_uuid(
        agent_id,
        caller_uuid=caller_uuid,
        operator_caller=operator_caller,
    ):
        return agent_id, False
    return _public_agent_identifier(agent_id, meta), True


def _visible_related_agent_identifier(
    agent_id: Optional[str],
    *,
    caller_uuid: Optional[str],
    operator_caller: bool,
) -> tuple[Optional[str], bool]:
    if not agent_id:
        return None, False
    if _can_disclose_agent_uuid(
        agent_id,
        caller_uuid=caller_uuid,
        operator_caller=operator_caller,
    ):
        return agent_id, False

    related_meta = mcp_server.agent_metadata.get(agent_id)
    if related_meta:
        return _public_agent_identifier(agent_id, related_meta), True

    digest = hashlib.sha256(str(agent_id).encode("utf-8")).hexdigest()[:12]
    return f"agent-redacted-{digest}", True


def _latest_lifecycle_event(meta: Any) -> Optional[dict[str, Any]]:
    events = getattr(meta, "lifecycle_events", None) or []
    for event in reversed(events):
        if isinstance(event, dict):
            return event
    return None


def _is_lineage_supersession(event: Optional[dict[str, Any]]) -> bool:
    if not event:
        return False
    return (
        event.get("event") == "archived"
        and event.get("reason") == "lineage_succession"
    )


def _compact_lifecycle_fields(meta: Any) -> dict[str, Any]:
    event = _latest_lifecycle_event(meta)
    if not event:
        return {}

    fields = {
        "last_lifecycle_event": event.get("event"),
        "last_lifecycle_reason": event.get("reason"),
    }
    timestamp = event.get("timestamp") or event.get("ts")
    if timestamp:
        fields["last_lifecycle_at"] = timestamp

    if _is_lineage_supersession(event):
        fields["superseded"] = True
        fields["superseded_reason"] = event.get("reason")

    return fields


def _identity_view(
    agent_id: str,
    meta: Any,
    *,
    caller_uuid: Optional[str],
    operator_caller: bool,
) -> dict[str, Any]:
    visible_id, id_redacted = _visible_agent_identifier(
        agent_id,
        meta,
        caller_uuid=caller_uuid,
        operator_caller=operator_caller,
    )
    parent_agent_id = getattr(meta, "parent_agent_id", None)
    visible_parent_id, parent_redacted = _visible_related_agent_identifier(
        parent_agent_id,
        caller_uuid=caller_uuid,
        operator_caller=operator_caller,
    )
    lifecycle_event = _latest_lifecycle_event(meta)
    lifecycle_timestamp = None
    if lifecycle_event:
        lifecycle_timestamp = lifecycle_event.get("timestamp") or lifecycle_event.get("ts")

    current = {
        "id": visible_id,
        "id_redacted": id_redacted,
        "label": getattr(meta, "label", None),
        "display_name": getattr(meta, "display_name", None),
        "public_handle": disambiguate_public_handle(
            getattr(meta, "public_agent_id", None),
            getattr(meta, "structured_id", None),
            getattr(meta, "agent_uuid", None) or agent_id,
        ),
    }
    if (
        (operator_caller or agent_id == caller_uuid)
        and getattr(meta, "active_session_key", None)
    ):
        current["session_key"] = getattr(meta, "active_session_key")

    superseded = _is_lineage_supersession(lifecycle_event)
    lifecycle = {
        "status": getattr(meta, "status", None),
        "latest_event": lifecycle_event.get("event") if lifecycle_event else None,
        "latest_reason": lifecycle_event.get("reason") if lifecycle_event else None,
        "latest_at": lifecycle_timestamp,
        "superseded": superseded,
    }
    if superseded:
        lifecycle["superseded_reason"] = lifecycle_event.get("reason")

    return {
        "schema_version": "identity_view.v1",
        "current": current,
        "lineage": {
            "parent_agent_id": visible_parent_id,
            "parent_agent_id_redacted": parent_redacted,
            "spawn_reason": getattr(meta, "spawn_reason", None),
            "lineage_state": "declared" if parent_agent_id else "no_lineage_declared",
            "lineage_state_source": "derived",
        },
        "lifecycle": lifecycle,
    }


def _metadata_dict_for_response(
    agent_id: str,
    meta: Any,
    *,
    caller_uuid: Optional[str],
    operator_caller: bool,
) -> dict[str, Any]:
    metadata = dict(meta.to_dict())
    sensitive_identity_allowed = operator_caller or agent_id == caller_uuid

    visible_agent_id, uuid_redacted = _visible_agent_identifier(
        agent_id,
        meta,
        caller_uuid=caller_uuid,
        operator_caller=operator_caller,
    )
    if "agent_id" in metadata or uuid_redacted:
        metadata["agent_id"] = visible_agent_id
    if uuid_redacted:
        metadata["agent_id_redacted"] = True
        if "agent_uuid" in metadata:
            metadata.pop("agent_uuid", None)
            metadata["agent_uuid_redacted"] = True

    parent_agent_id = getattr(meta, "parent_agent_id", None) or metadata.get("parent_agent_id")
    visible_parent_id, parent_redacted = _visible_related_agent_identifier(
        parent_agent_id,
        caller_uuid=caller_uuid,
        operator_caller=operator_caller,
    )
    if parent_agent_id or "parent_agent_id" in metadata:
        metadata["parent_agent_id"] = visible_parent_id
    if parent_redacted:
        metadata["parent_agent_id_redacted"] = True

    if not sensitive_identity_allowed:
        if metadata.get("active_session_key"):
            metadata["active_session_key_redacted"] = True
        metadata.pop("active_session_key", None)
        if metadata.get("api_key"):
            metadata["api_key_redacted"] = True
        metadata.pop("api_key", None)

    return metadata


def _context_agent_id() -> Optional[str]:
    try:
        from ..context import get_context_agent_id
        return get_context_agent_id()
    except Exception:
        return None


def _is_operator_request() -> bool:
    try:
        from src.mcp_handlers.identity.operator import is_operator_caller
        return is_operator_caller()
    except Exception:
        return False


def _principal_rollup(agents_list: Sequence[dict], meta_lookup=None) -> dict:
    """Roll the listed identities up into PRINCIPALS (logical workers) — the
    octopus to the per-process-instance tentacle.

    A principal is a connected component over only agent-DECLARED edges:
    shared ``thread_id`` and declared lineage (``parent_agent_id``). Spoofable
    or coarse keys (IP:UA fingerprint, the ``<harness>_<date>`` label) are
    excluded by construction — the ontology names both performative. This is the
    first-class form of identity.md research-agenda #3 ("identity as integral,
    not point-value"); see docs/proposals/active/principal-rollup-v0.md.

    Reads the REAL ``thread_id``/``parent_agent_id`` from agent metadata (the
    output dicts may carry a redacted parent/id), over exactly the population in
    ``agents_list``. Returns counts only — additive to the existing summary,
    never a behavioral change.
    """
    if meta_lookup is None:
        meta_lookup = mcp_server.agent_metadata.get

    parent: dict[str, str] = {}

    def find(x: str) -> str:
        parent.setdefault(x, x)
        root = x
        while parent[root] != root:
            root = parent[root]
        while parent[x] != root:  # path compression
            parent[x], x = root, parent[x]
        return root

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb

    uuids: set[str] = set()
    by_thread: dict[str, list[str]] = {}
    parents: dict[str, str] = {}
    participated: set[str] = set()
    for a in agents_list:
        uid = a.get("_agent_uuid") or a.get("id")
        if not uid:
            continue
        uuids.add(uid)
        find(uid)
        meta = meta_lookup(uid)
        thread = getattr(meta, "thread_id", None) if meta else None
        par = getattr(meta, "parent_agent_id", None) if meta else None
        if thread:
            by_thread.setdefault(thread, []).append(uid)
        if par:
            parents[uid] = par
        if (a.get("total_updates") or 0) >= 1:
            participated.add(uid)

    for members in by_thread.values():
        for m in members[1:]:
            union(members[0], m)
    for uid, par in parents.items():
        if par in uuids:  # only chain to a parent in this population
            union(uid, par)

    comps: dict[str, list[str]] = {}
    for uid in uuids:
        comps.setdefault(find(uid), []).append(uid)

    return {
        "principals": len(comps),
        "participated_principals": sum(
            1 for ms in comps.values() if any(m in participated for m in ms)
        ),
        "multi_instance_principals": sum(1 for ms in comps.values() if len(ms) > 1),
    }


_KNOWN_LIFECYCLE_STATUSES = {
    "active", "waiting_input", "paused", "archived", "deleted",
}


@dataclass(frozen=True)
class AgentListFilters:
    status: str = "active"
    include_test_agents: bool = False
    min_updates: int = 0
    recent_days: Optional[int] = None
    loaded_only: bool = False
    named_only: Optional[bool] = False

    @property
    def cutoff(self) -> Optional[datetime]:
        if not self.recent_days or self.recent_days <= 0:
            return None
        return datetime.now(timezone.utc) - timedelta(days=self.recent_days)

    def matches(self, agent_id: str, meta: Any, *, server: Any, auto_hide_ghosts: bool) -> bool:
        if self.status != "all" and meta.status != self.status:
            return False
        if self.min_updates and meta.total_updates < self.min_updates:
            return False
        if not self.include_test_agents and _is_test_agent(agent_id, getattr(meta, "label", None)):
            return False
        if self.named_only is True and not getattr(meta, "label", None):
            return False
        if auto_hide_ghosts and self.named_only is None and _is_ghost_agent(meta):
            return False
        if self.loaded_only and agent_id not in server.monitors:
            return False
        return _is_recent_enough(meta.last_update, self.cutoff)


def _is_ghost_agent(meta: Any) -> bool:
    return (
        meta.total_updates < 1
        and not getattr(meta, "label", None)
        and not getattr(meta, "purpose", None)
    )


def _parse_last_update(last_update: Optional[str]) -> Optional[datetime]:
    if not last_update:
        return None
    try:
        parsed = datetime.fromisoformat(last_update.replace("Z", "+00:00"))
        return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed
    except (TypeError, ValueError):
        return None


def _is_recent_enough(last_update: Optional[str], cutoff: Optional[datetime]) -> bool:
    if cutoff is None or not last_update:
        return True
    parsed = _parse_last_update(last_update)
    return parsed is None or parsed >= cutoff


def _infer_lifecycle_status(meta: Any) -> str:
    if meta.status in _KNOWN_LIFECYCLE_STATUSES:
        return meta.status
    last_update = _parse_last_update(meta.last_update)
    if meta.total_updates <= 0 or last_update is None:
        return "archived"
    return "active" if datetime.now(timezone.utc) - last_update < timedelta(days=7) else "archived"


def _should_use_lite_mode(arguments: ToolArgumentsDict) -> bool:
    if "lite" in arguments:
        return arguments.get("lite", True)
    return not (
        arguments.get("include_metrics") is True
        or arguments.get("limit") is not None
        or arguments.get("offset") is not None
        or arguments.get("status_filter") not in (None, "active")
        or arguments.get("include_test_agents") is True
        or arguments.get("summary_only") is True
        or arguments.get("grouped") is False
    )


def _monitor_metrics(agent_id: str, meta: Any) -> tuple[str, Optional[dict]]:
    if agent_id not in mcp_server.monitors:
        return getattr(meta, "health_status", None) or "unknown", None
    try:
        monitor = mcp_server.monitors[agent_id]
        metrics = monitor.get_metrics()
        risk_score = _optional_float(metrics.get("risk_score"))
        coherence = float(monitor.state.coherence) if monitor.state else None
        void_active = bool(monitor.state.void_active) if monitor.state else False
        health_status, _ = mcp_server.health_checker.get_health_status(
            risk_score=risk_score, coherence=coherence, void_active=void_active
        )
        state = monitor.state
        E, I, S, V = map(safe_float, (state.E, state.I, state.S, state.V))
        coherence_value = safe_float(state.coherence)
        risk = _optional_float(metrics.get("risk_score"))
        try:
            from config.governance_config import classify_basin
            basin = classify_basin(E=E, I=I, S=S, V=V, coherence=coherence_value, risk_score=risk)
        except Exception:
            basin = None
        lineage_status = getattr(
            monitor, "_cold_start_confirmation_lineage_status", None
        )
        restored_without_local_update = (
            getattr(monitor, "_process_local_updates", 0) == 0
            and lineage_status in {"restored_snapshot", "db_hydrated_restart"}
        )
        return health_status.value, {
            "E": E, "I": I, "S": S, "V": V,
            # These are the raw legacy-estimator state, not the primary
            # vector; ``source`` below says live or restored, not this.
            "eisv_source": "ode_state",
            "coherence": coherence_value,
            "coherence_source": metrics.get("coherence_source", "legacy_tanh_v"),
            "coherence_role": metrics.get("coherence_role", "ode_control_feedback"),
            "coherence_health_evidence": False,
            "current_risk": metrics.get("current_risk"),
            "phi_risk_latest": metrics.get("phi_risk_latest"),
            "phi_risk_current": metrics.get("phi_risk_current"),
            "phi_risk_mean": metrics.get("phi_risk_mean"),
            "risk_score": risk,
            "risk_score_source": metrics.get("risk_score_source"),
            "phi": metrics.get("phi"),
            "verdict": metrics.get("verdict"),
            "verdict_source": metrics.get("verdict_source"),
            "verdict_resolution_source": metrics.get("verdict_resolution_source"),
            "basin": basin,
            "mean_risk": _optional_float(metrics.get("mean_risk")),
            "lambda1": safe_float(state.lambda1),
            "void_active": bool(state.void_active) if state.void_active is not None else False,
            "source": (
                "restored_monitor" if restored_without_local_update
                else "live_monitor"
            ),
            "recorded_at": getattr(meta, "last_update", None),
            "rolling_metrics_available": True,
        }
    except Exception as exc:
        logger.warning("Error getting metrics for %s: %s", agent_id, exc)
        return "error", None


def _optional_float(value: Any) -> Optional[float]:
    """Convert a persisted scalar without turning missing data into zero."""
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _persisted_state_metrics(state: Any) -> tuple[str, dict[str, Any]]:
    """Project one durable state row into the list-agents metrics shape.

    This is deliberately a read projection, not monitor hydration.  The agent
    list used to return ``metrics=null`` for every process whose monitor was not
    loaded in the current server process, even when PostgreSQL held a measured
    state row.  A single batch read can expose that last observation honestly
    while ``source``/``recorded_at`` keep it distinct from an in-memory monitor.
    """
    state_json = state.state_json if isinstance(state.state_json, dict) else {}
    E = _optional_float(state.energy)
    I = _optional_float(state.integrity)
    S = _optional_float(state.entropy)
    V = _optional_float(state.void)
    coherence = _optional_float(state.coherence)
    risk = _optional_float(state_json.get("risk_score"))

    from src.reading_coverage import axis_readings_for_stored_state

    eisv_source, readings = axis_readings_for_stored_state(state_json)
    unscored_axes: set[str] = set()
    if eisv_source == "behavioral" and isinstance(readings, dict):
        axes_map = readings.get("axes") if isinstance(readings.get("axes"), dict) else {}
        unscored_axes = {
            axis
            for axis, info in axes_map.items()
            if isinstance(info, dict) and info.get("status") in {"never_read", "stale"}
        }

    telemetry = state_json.get("eisv_telemetry")
    measurement = telemetry.get("measurement") if isinstance(telemetry, dict) else None
    ode_block = measurement.get("ode") if isinstance(measurement, dict) else None
    ode_values = ode_block.get("values") if isinstance(ode_block, dict) else None
    ode_map = ode_values if isinstance(ode_values, dict) else {}

    def _basin_axis(axis: str, persisted_val: Optional[float], fallback_default: float) -> Optional[float]:
        if axis not in unscored_axes:
            return persisted_val
        ode_val = _optional_float(ode_map.get(axis))
        return ode_val if ode_val is not None else fallback_default

    bE = _basin_axis("E", E, 0.7)
    bI = _basin_axis("I", I, 0.8)
    bS = _basin_axis("S", S, 0.1)
    bV = _basin_axis("V", V, 0.0)

    basin = None
    if None not in (bE, bI, bS, bV, coherence):
        try:
            from config.governance_config import classify_basin
            basin = classify_basin(
                E=bE, I=bI, S=bS, V=bV, coherence=coherence, risk_score=risk,
            )
        except Exception:
            basin = None

    stored_health = state_json.get("health_status")
    if stored_health in {"healthy", "moderate", "critical"}:
        health_status = stored_health
    else:
        health, _ = mcp_server.health_checker.get_health_status(
            risk_score=risk,
            coherence=coherence,
            void_active=bool(state_json.get("void_active", False)),
        )
        health_status = health.value

    recorded_at = getattr(state, "recorded_at", None)
    if hasattr(recorded_at, "isoformat"):
        recorded_at = recorded_at.isoformat()

    projected_metrics: dict[str, Any] = {
        "E": E,
        "I": I,
        "S": S,
        "V": V,
        "coherence": coherence,
        "coherence_source": state_json.get("coherence_source", "legacy_tanh_v"),
        "coherence_role": state_json.get("coherence_role", "ode_control_feedback"),
        "coherence_health_evidence": False,
        # A single durable row has no process-local Φ rolling window.  Do not
        # alias the resolved decision risk into telemetry fields.
        "current_risk": None,
        "phi_risk_latest": None,
        "phi_risk_current": None,
        "phi_risk_mean": None,
        "risk_score": risk,
        "risk_score_source": (
            state_json.get("risk_score_source")
            or ("resolved" if risk is not None else None)
        ),
        "phi": _optional_float(state_json.get("phi")),
        "verdict": state_json.get("verdict"),
        "verdict_resolution_source": (
            "resolved" if state_json.get("verdict") else None
        ),
        "basin": basin,
        "mean_risk": None,
        "lambda1": _optional_float(state_json.get("lambda1")),
        "void_active": bool(state_json.get("void_active", False)),
        "source": "persisted_state",
        "recorded_at": recorded_at,
        # Rolling aggregates live only in the process-local monitor.  A durable
        # state row can restore the point observation, but must not imply that
        # monitor history survived a restart.
        "rolling_metrics_available": False,
    }
    if eisv_source is not None:
        projected_metrics["eisv_source"] = eisv_source
    if readings is not None:
        projected_metrics["axis_readings"] = readings
    return health_status, projected_metrics


async def _load_persisted_metrics(
    agent_ids: Optional[Sequence[str]] = None,
) -> dict[str, tuple[str, dict[str, Any]]]:
    """Batch-load latest measured state projections, keyed by registry UUID."""
    import inspect
    from src.db import get_db

    db = get_db()
    get_summaries = getattr(db, "get_latest_agent_list_summaries", None)
    if inspect.iscoroutinefunction(get_summaries):
        states = await get_summaries(agent_ids)
    else:
        states = await db.get_all_latest_agent_states()
    projected: dict[str, tuple[str, dict[str, Any]]] = {}
    for state in states:
        try:
            projected[state.agent_id] = _persisted_state_metrics(state)
        except Exception as exc:
            logger.debug(
                "Could not project persisted metrics for %s: %s",
                getattr(state, "agent_id", "unknown"),
                exc,
            )
    return projected


def _isoformat_or_none(value: Any) -> Optional[str]:
    """Serialize a database timestamp without inventing one for missing data."""
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


async def _load_presence_profiles(
    agent_ids: Sequence[str],
) -> dict[str, dict[str, Any]]:
    """Batch-read explicit runtime-presence evidence for fleet list rows.

    Registry lifecycle status and ``last_update`` are not liveness signals.  A
    process binding or an unexpired lease is positive evidence that a process is
    live; absence of both remains ``unknown`` rather than being promoted to a
    claim that the process is offline.  The query is fleet-batched so the agent
    list never performs one liveness lookup per identity.
    """
    ids = list(dict.fromkeys(str(agent_id) for agent_id in agent_ids if agent_id))
    if not ids:
        return {}

    from src.db import get_db
    from src.mcp_handlers.identity.process_binding import LIVE_WINDOW_SECONDS

    def _row_to_presence_profile(row: Any) -> dict[str, Any]:
        signals: list[str] = []
        if row["binding_last_seen"] is not None:
            signals.append("process_binding")
        if row["has_resident_lease"]:
            signals.append("resident_lease")
        if row["has_agent_lease"]:
            signals.append("agent_presence_lease")
        if row["lease_expires_at"] is not None and not (
            row["has_resident_lease"] or row["has_agent_lease"]
        ):
            signals.append("surface_lease")
        return {
            "status": "live" if signals else "unknown",
            "signals": signals,
            "binding_last_seen": _isoformat_or_none(row["binding_last_seen"]),
            "lease_expires_at": _isoformat_or_none(row["lease_expires_at"]),
        }

    def _live_leases_cte(holder_filter_sql: str = "") -> str:
        return f"""
                SELECT holder_agent_uuid::text AS agent_id,
                       max(expires_at) AS expires_at,
                       bool_or(surface_id LIKE 'agent:/%') AS has_agent_lease,
                       bool_or(surface_id LIKE 'resident:/%') AS has_resident_lease
                FROM lease_plane.surface_leases
                WHERE released_at IS NULL
                  AND expires_at > NOW(){holder_filter_sql}
                GROUP BY holder_agent_uuid
        """

    if len(ids) > 200:
        async with get_db().acquire() as conn:
            rows = await conn.fetch(
                f"""
                WITH live_bindings AS (
                    SELECT agent_id, max(last_seen) AS last_seen
                    FROM core.agent_process_bindings
                    WHERE stale_at IS NULL
                      AND last_seen > NOW() - make_interval(secs => $1)
                    GROUP BY agent_id
                ), live_leases AS ({_live_leases_cte()})
                SELECT COALESCE(b.agent_id, l.agent_id) AS agent_id,
                       b.last_seen AS binding_last_seen,
                       l.expires_at AS lease_expires_at,
                       coalesce(l.has_agent_lease, false) AS has_agent_lease,
                       coalesce(l.has_resident_lease, false) AS has_resident_lease
                FROM live_bindings b
                FULL OUTER JOIN live_leases l USING (agent_id)
                """,
                float(LIVE_WINDOW_SECONDS),
            )

        profiles: dict[str, dict[str, Any]] = {
            aid: {
                "status": "unknown",
                "signals": [],
                "binding_last_seen": None,
                "lease_expires_at": None,
            }
            for aid in ids
        }
        for row in rows:
            aid = row["agent_id"]
            if aid in profiles:
                profiles[aid] = _row_to_presence_profile(row)
        return profiles

    async with get_db().acquire() as conn:
        rows = await conn.fetch(
            f"""
            WITH requested AS (
                SELECT unnest($1::text[]) AS agent_id
            ), live_bindings AS (
                SELECT agent_id, max(last_seen) AS last_seen
                FROM core.agent_process_bindings
                WHERE agent_id = ANY($1::text[])
                  AND stale_at IS NULL
                  AND last_seen > NOW() - INTERVAL '{LIVE_WINDOW_SECONDS} seconds'
                GROUP BY agent_id
            ), live_leases AS ({_live_leases_cte(" AND holder_agent_uuid::text = ANY($1::text[])")})
            SELECT r.agent_id,
                   b.last_seen AS binding_last_seen,
                   l.expires_at AS lease_expires_at,
                   coalesce(l.has_agent_lease, false) AS has_agent_lease,
                   coalesce(l.has_resident_lease, false) AS has_resident_lease
            FROM requested r
            LEFT JOIN live_bindings b USING (agent_id)
            LEFT JOIN live_leases l USING (agent_id)
            """,
            ids,
        )

    profiles = {}
    for row in rows:
        profiles[row["agent_id"]] = _row_to_presence_profile(row)
    return profiles


#: Most rows one list response can carry intact. The response serializer
#: (serialization._make_json_serializable) silently cuts any list longer than
#: this to 100 items plus an in-band "... (N more items)" string, so a page
#: above it would report counts for rows the caller never receives.
_LIST_PAGE_CAP = 100
#: The lite list's documented defaults. The schema declares limit and
#: recent_days as Optional[...] = None and the params step passes those None
#: values through, so `arguments.get("limit", 20)` never saw a missing key and
#: the defaults were dead: every default call built the whole roster (3,974
#: agents on 2026-09-25), was cut to 100 arbitrary rows, and still reported
#: shown=3974.
_LITE_DEFAULT_LIMIT = 20
_LITE_DEFAULT_RECENT_DAYS = 7


async def _list_agents_lite(
    arguments: ToolArgumentsDict,
    *,
    caller_uuid: Optional[str],
    operator_caller: bool,
) -> Sequence[TextContent]:
    # Ultra-compact response - only real agents
    limit = arguments.get("limit")
    limit = _LITE_DEFAULT_LIMIT if limit is None else min(int(limit), _LIST_PAGE_CAP)
    status_filter = arguments.get("status_filter", "active")
    include_test_agents = arguments.get("include_test_agents", False)
    # Default: include zero-update agents so newly created agents are discoverable.
    # Callers can still pass min_updates=1 to hide ghost agents.
    min_updates = arguments.get("min_updates", 0)
    # Smart default: show labeled agents first; if none, show active unlabeled ones
    named_only = arguments.get("named_only")  # None = auto, True/False = explicit
    # NEW: Filter by recency - default 7 days to reduce noise from stale agents
    recent_days = arguments.get("recent_days")
    if recent_days is None:
        recent_days = _LITE_DEFAULT_RECENT_DAYS
    filters = AgentListFilters(
        status=status_filter,
        include_test_agents=include_test_agents,
        min_updates=min_updates,
        recent_days=recent_days,
        named_only=named_only,
    )

    agents = []
    total_all = 0  # Count all agents before filtering
    ghost_count = 0
    ephemeral_count = 0
    test_count = 0
    for agent_id, meta in list(mcp_server.agent_metadata.items()):
        total_all += 1
        # Ghost: no label, no purpose, zero state observations — session artifact
        has_label = bool(getattr(meta, 'label', None))
        is_ghost = _is_ghost_agent(meta)
        if is_ghost:
            ghost_count += 1
        elif _is_test_agent(agent_id, getattr(meta, 'label', None)):
            # Test agents (pytest/itest suites) get their own health
            # bucket — they carry labels, so without this they'd
            # inflate "real". Buckets are mutually exclusive; ghost
            # classification wins for unlabeled test-pattern ids.
            test_count += 1
        elif meta.total_updates <= 2 and not has_label:
            # Short-lived but did some work — legitimate ephemeral
            ephemeral_count += 1

        if not filters.matches(
            agent_id, meta, server=mcp_server, auto_hide_ghosts=True
        ):
            continue

        label = getattr(meta, 'label', None)
        public_id = disambiguate_public_handle(
            getattr(meta, 'public_agent_id', None),
            getattr(meta, 'structured_id', None),
            getattr(meta, 'agent_uuid', None) or agent_id,
        )
        from src.resident_progress.registry import is_event_driven_label
        visible_id, uuid_redacted = _visible_agent_identifier(
            agent_id,
            meta,
            caller_uuid=caller_uuid,
            operator_caller=operator_caller,
        )
        parent_id, parent_redacted = _visible_related_agent_identifier(
            getattr(meta, 'parent_agent_id', None),
            caller_uuid=caller_uuid,
            operator_caller=operator_caller,
        )
        agent_entry = {
            "id": visible_id,
            # display_name (user-chosen) takes precedence; agent_id is fallback
            "label": label or public_id,
            "status": meta.status,
            "purpose": getattr(meta, 'purpose', None),
            "updates": meta.total_updates,
            "last": meta.last_update[:10] if meta.last_update else None,
            "last_update": meta.last_update,
            "trust_tier": getattr(meta, 'trust_tier', None),
            "parent_agent_id": parent_id,
            "spawn_reason": getattr(meta, 'spawn_reason', None),
            "event_driven": is_event_driven_label(label),
        }
        agent_entry.update(_compact_lifecycle_fields(meta))
        if uuid_redacted:
            agent_entry["uuid_redacted"] = True
        if parent_redacted:
            agent_entry["parent_agent_id_redacted"] = True
        agents.append(agent_entry)
    # Sort: labeled first, then by most recent activity
    agents.sort(key=lambda x: (0 if x.get("label") else 1, -(x.get("updates") or 0), x.get("last_update", "") or ""), reverse=False)

    # Always include the requesting agent even if filtered out
    caller_in_list = caller_uuid and any(a["id"] == caller_uuid for a in agents)
    if caller_uuid and not caller_in_list:
        caller_meta = mcp_server.agent_metadata.get(caller_uuid)
        if caller_meta:
            caller_label = getattr(caller_meta, 'label', None)
            caller_public = disambiguate_public_handle(
                getattr(caller_meta, 'public_agent_id', None),
                getattr(caller_meta, 'structured_id', None),
                getattr(caller_meta, 'agent_uuid', None) or caller_uuid,
            )
            parent_id, parent_redacted = _visible_related_agent_identifier(
                getattr(caller_meta, 'parent_agent_id', None),
                caller_uuid=caller_uuid,
                operator_caller=operator_caller,
            )
            caller_entry = {
                "id": caller_uuid,
                "label": caller_label or caller_public,
                "status": caller_meta.status,
                "purpose": getattr(caller_meta, 'purpose', None),
                "updates": caller_meta.total_updates,
                "last": caller_meta.last_update[:10] if caller_meta.last_update else None,
                "last_update": caller_meta.last_update,
                "trust_tier": getattr(caller_meta, 'trust_tier', None),
                "parent_agent_id": parent_id,
                "spawn_reason": getattr(caller_meta, 'spawn_reason', None),
                "you": True,
            }
            caller_entry.update(_compact_lifecycle_fields(caller_meta))
            agents.append(caller_entry)
            if parent_redacted:
                agents[-1]["parent_agent_id_redacted"] = True

    for a in agents:
        # Mark the requesting agent
        if caller_uuid and a["id"] == caller_uuid and "you" not in a:
            a["you"] = True
        a.pop("last_update", None)
    # "Always include the requesting agent" has to survive the page slice
    # below. A fresh caller sorts last (few updates) or was appended last, so
    # once the limit applies it would be cut; lead with it instead.
    own = next((i for i, a in enumerate(agents) if a.get("you")), None)
    if own:
        agents.insert(0, agents.pop(own))

    result = {
        "agents": agents[: max(0, limit)],
        "shown": min(len(agents), max(0, limit)),
        "matching": len(agents),  # How many matched filters
        "total_all": total_all,  # Total agents in system
        "identity_health": {
            "ghosts": ghost_count,
            "ephemeral": ephemeral_count,
            "test": test_count,
            "real": total_all - ghost_count - test_count,
        },
    }

    # Add helpful hints.
    if len(agents) > limit:
        if limit >= _LIST_PAGE_CAP:
            result["more"] = (
                f"Showing {limit} of {len(agents)}; a lite page stops at {_LIST_PAGE_CAP}. "
                "Narrow recent_days or min_updates, or page with lite=false plus "
                f"limit (at most {_LIST_PAGE_CAP}; a larger page is cut in transit), "
                f"offset and recent_days={recent_days} (full mode applies no recency "
                "window unless given one, and does not hide ghost agents)."
            )
        else:
            # lite=true must ride along: a bare `limit` makes the schema
            # switch the call to full mode (coerce_list_options).
            result["more"] = (
                f"Showing {limit} of {len(agents)} recent. Pass lite=true with "
                f"limit up to {_LIST_PAGE_CAP} to see more."
            )
    if recent_days:
        result["filter"] = f"Active in last {recent_days} days. Use recent_days=0 for all."

    return success_response(result)


async def _list_agents_full(
    arguments: ToolArgumentsDict,
    *,
    caller_uuid: Optional[str],
    operator_caller: bool,
) -> Sequence[TextContent]:
    grouped = arguments.get("grouped", True)
    include_metrics = arguments.get("include_metrics", True)
    status_filter = arguments.get("status_filter", "active")  # Changed: default to active only
    loaded_only = arguments.get("loaded_only", False)
    summary_only = arguments.get("summary_only", False)
    standardized = arguments.get("standardized", True)
    include_test_agents = arguments.get("include_test_agents", False)  # Default: filter out test agents
    # Default: include zero-update agents so newly created agents are discoverable.
    # Callers can still pass min_updates=2 to hide one-shot / placeholder agents.
    min_updates = arguments.get("min_updates", 0)
    recent_days = arguments.get("recent_days")  # Optional recency filter

    # Pagination support (optimization)
    offset = arguments.get("offset", 0)
    # None used to mean "no limit", but the response serializer cut each list
    # past _LIST_PAGE_CAP while summary.returned counted the uncut page. With
    # grouped=False that was the whole page; with grouped=True (the default)
    # each status group was cut separately, so up to 100 rows per group went
    # out. Default to one honest page of _LIST_PAGE_CAP rows in total, taken
    # before grouping, so returned is true. This narrows grouped no-limit
    # calls; an explicit limit is honoured as before.
    limit = arguments.get("limit")
    # summary_only returns no rows, so a default page would only make its
    # returned/limit fields describe a page that is never sent.
    if limit is None and not summary_only:
        limit = _LIST_PAGE_CAP
    filters = AgentListFilters(
        status=status_filter,
        include_test_agents=include_test_agents,
        min_updates=min_updates,
        recent_days=recent_days,
        loaded_only=loaded_only,
    )

    agents_list = []

    # First pass: collect all matching agents (without loading monitors)
    for agent_id, meta in list(mcp_server.agent_metadata.items()):
        if not filters.matches(
            agent_id, meta, server=mcp_server, auto_hide_ghosts=False
        ):
            continue

        inferred_status = _infer_lifecycle_status(meta)

        from src.resident_progress.registry import is_event_driven_label
        visible_agent_id, uuid_redacted = _visible_agent_identifier(
            agent_id,
            meta,
            caller_uuid=caller_uuid,
            operator_caller=operator_caller,
        )
        parent_id, parent_redacted = _visible_related_agent_identifier(
            getattr(meta, 'parent_agent_id', None),
            caller_uuid=caller_uuid,
            operator_caller=operator_caller,
        )
        agent_info = {
            "agent_id": visible_agent_id,
            "label": getattr(meta, 'label', None),
            "purpose": getattr(meta, 'purpose', None),
            "lifecycle_status": inferred_status,
            "created": meta.created_at,
            "last_update": meta.last_update,
            "total_updates": meta.total_updates,
            # Additive honest name for consumers migrating away from the old
            # "updates == authored activity" interpretation.  This counter is
            # state observations and may include automatic substrate rows.
            "observation_count": meta.total_updates,
            "tags": meta.tags.copy() if meta.tags else [],
            "notes": meta.notes if meta.notes else "",
            "parent_agent_id": parent_id,
            "spawn_reason": getattr(meta, 'spawn_reason', None),
            "event_driven": is_event_driven_label(getattr(meta, 'label', None)),
        }
        agent_info.update(_compact_lifecycle_fields(meta))
        if uuid_redacted:
            agent_info["agent_id_redacted"] = True
        if parent_redacted:
            agent_info["parent_agent_id_redacted"] = True

        # Lazy load metrics only if requested (optimization)
        if include_metrics:
            health_status, metrics = _monitor_metrics(agent_id, meta)
            agent_info["health_status"] = health_status
            agent_info["metrics"] = metrics
        else:
            # No metrics requested — use the cached health_status only; never
            # hydrate a monitor from the DB in the list path (same reason as
            # the include_metrics branch above).
            agent_info["health_status"] = getattr(meta, 'health_status', None) or "unknown"
            agent_info["metrics"] = None

        # Add standardized fields if requested
        if standardized:
            agent_info.setdefault("health_status", "unknown")
            agent_info.setdefault("metrics", None)

        # Trust tier from cached trajectory data (DB fallback done in batch below)
        cached_tier = getattr(meta, 'trust_tier', None)
        agent_info["trust_tier"] = cached_tier
        agent_info["_agent_uuid"] = agent_id

        agents_list.append(agent_info)

    # Registry ``active`` is a lifecycle label, not process liveness.  Attach
    # positive runtime evidence from one batch query.  A successful lookup with
    # no evidence is ``unknown``; a failed lookup is ``unavailable``.  Neither is
    # silently converted into "offline".
    try:
        presence_profiles = await _load_presence_profiles(
            [a["_agent_uuid"] for a in agents_list]
        )
    except Exception as exc:
        logger.debug("Batch presence lookup failed: %s", exc)
        presence_profiles = None
    for agent_info in agents_list:
        if presence_profiles is None:
            agent_info["presence"] = {
                "status": "unavailable",
                "signals": [],
            }
        else:
            agent_info["presence"] = presence_profiles.get(
                agent_info["_agent_uuid"],
                {"status": "unknown", "signals": []},
            )

    # Sort observed agents (>=1 state row) ahead of never-observed ghosts, then
    # by recency (most recent first) within each group. Never-observed agents
    # carry last_update == created (onboard time),
    # so a burst of freshly-onboarded ghost sessions — the dashboard's own
    # read sweep, anima/connector traffic minting fresh identities — would
    # otherwise outrank genuinely-observed agents on a pure recency sort
    # and crowd them out of the paginated `limit` window. That left only the
    # always-on residents (which check in continuously) visible, with every
    # other real participant pushed below the cutoff. #826 folds the ghosts
    # client-side, but they must not starve real participants out of the
    # limit first. The lite path already orders participated-first (line ~427
    # via the -updates key); this brings the full path in line.
    #
    # Sorting depends only on total_updates and last_update (never on persisted
    # metrics), so agents_list can be ordered ahead of the persisted-state
    # summary lookup and pre-pagination rollup counts below.
    agents_list.sort(
        key=lambda x: (
            1 if (x.get("total_updates") or 0) >= 1 else 0,
            x.get("last_update", "") or "",
        ),
        reverse=True,
    )

    # The in-memory monitor map is process-local and intentionally sparse after
    # a server restart. Fill absent-monitor gaps AND legacy snapshots whose
    # resolved pair was never persisted from ONE durable batch read; never
    # hydrate/create monitors per agent (the old N+1 path exceeded the timeout).
    # A loaded-but-broken monitor keeps its error rather than being masked.
    # Every unloaded agent in agents_list is included (both on-page and off-page,
    # including summary_only=True) so pre-pagination summary.by_health always
    # reflects authoritative persisted health_status even when meta.health_status
    # is stale.
    if include_metrics:
        def _has_unresolved_monitor_metrics(a: dict[str, Any]) -> bool:
            return (
                a.get("metrics") is not None
                and (a.get("total_updates") or 0) > 0
                and (
                    a["metrics"].get("risk_score_source") != "resolved"
                    or a["metrics"].get("verdict_resolution_source") != "resolved"
                )
            )

        def _needs_persisted_state(a: dict[str, Any]) -> bool:
            aid = a["_agent_uuid"]
            if _has_unresolved_monitor_metrics(a):
                return True
            return a.get("metrics") is None and aid not in mcp_server.monitors

        target_persisted_ids = [
            a["_agent_uuid"] for a in agents_list if _needs_persisted_state(a)
        ]
        if target_persisted_ids:
            try:
                persisted_metrics = await _load_persisted_metrics(target_persisted_ids)
            except Exception as exc:
                logger.debug("Batch persisted-metrics lookup failed: %s", exc)
                persisted_metrics = {}
            for agent_info in agents_list:
                aid = agent_info["_agent_uuid"]
                fallback = persisted_metrics.get(aid)
                if (
                    fallback is not None
                    and (
                        (
                            agent_info.get("metrics") is None
                            and aid not in mcp_server.monitors
                        )
                        or _has_unresolved_monitor_metrics(agent_info)
                    )
                ):
                    health_status, metrics = fallback
                    agent_info["health_status"] = health_status
                    agent_info["metrics"] = metrics

    # Calculate status counts BEFORE pagination (for accurate totals)
    total_count = len(agents_list)
    status_counts = {
        "active": sum(1 for a in agents_list if a.get("lifecycle_status") == "active"),
        "waiting_input": sum(1 for a in agents_list if a.get("lifecycle_status") == "waiting_input"),
        "paused": sum(1 for a in agents_list if a.get("lifecycle_status") == "paused"),
        "archived": sum(1 for a in agents_list if a.get("lifecycle_status") == "archived"),
        "deleted": sum(1 for a in agents_list if a.get("lifecycle_status") == "deleted"),
        "unknown": sum(1 for a in agents_list if a.get("lifecycle_status") not in ["active", "waiting_input", "paused", "archived", "deleted"])
    }
    presence_counts = {
        key: sum(
            1 for a in agents_list
            if (a.get("presence") or {}).get("status") == key
        )
        for key in ("live", "unknown", "unavailable")
    }
    # Observation split (before pagination).  Keep the historical
    # participated aliases for wire compatibility, but do not call a measured
    # state row authored activity: automatic substrate rows count here too.
    participated = sum(1 for a in agents_list if (a.get("total_updates") or 0) >= 1)
    never_participated = total_count - participated
    # Principal (octopus) rollup over the same pre-pagination population:
    # how many LOGICAL workers these process-instances represent. Additive —
    # `total`/`participated` are unchanged. See _principal_rollup.
    principal_counts = _principal_rollup(agents_list)
    # Health split over the same pre-pagination population as total and
    # by_status. It used to be counted over the returned page, which only
    # agreed with the other counts while a call without a limit was never
    # paged; with a default page it would sum to 100 beside a total of
    # thousands.
    health_counts = {"healthy": 0, "moderate": 0, "critical": 0, "unknown": 0, "error": 0}
    for agent in agents_list:
        health = agent.get("health_status", "unknown")
        health_counts[health] = health_counts.get(health, 0) + 1

    # Apply pagination (optimization)
    if limit is not None:
        agents_list = agents_list[offset:offset + limit]
    elif offset > 0:
        agents_list = agents_list[offset:]

    # Batch-load trust tiers for returned agents missing cached values
    # (S6 Option B: substrate-earned routing). Run AFTER pagination (and skip
    # on summary_only) with a single batch provisional-lineage lookup so
    # resolve_trust_tier never triggers per-agent is_lineage_provisional N+1
    # queries across the whole fleet.
    if not summary_only:
        agents_needing_tiers = [a for a in agents_list if a["trust_tier"] is None]
        if agents_needing_tiers:
            try:
                from src.identity.trust_tier_routing import resolve_trust_tier
                from src.db import get_db as _get_db
                db = _get_db()
                ids_to_fetch = [a["_agent_uuid"] for a in agents_needing_tiers]
                identities = await db.get_identities_batch(ids_to_fetch) or {}
                eligible_ids = [
                    a["_agent_uuid"]
                    for a in agents_needing_tiers
                    if (identity := identities.get(a["_agent_uuid"])) and identity.metadata
                ]
                provisional_set: set[str] | None = None
                if eligible_ids:
                    get_provisional = getattr(db, "get_provisional_lineage_set", None)
                    if callable(get_provisional):
                        fetched = await get_provisional(eligible_ids)
                        if isinstance(fetched, (set, frozenset, list, tuple)):
                            provisional_set = set(fetched)
                for agent_info in agents_needing_tiers:
                    aid = agent_info["_agent_uuid"]
                    identity = identities.get(aid)
                    if identity and identity.metadata:
                        meta_obj = mcp_server.agent_metadata.get(aid)
                        tier_info = await resolve_trust_tier(
                            aid,
                            identity.metadata,
                            prefetched_tags=getattr(meta_obj, "tags", None) if meta_obj else None,
                            prefetched_label=getattr(meta_obj, "label", None) if meta_obj else None,
                            prefetched_provisional=(
                                (aid in provisional_set)
                                if provisional_set is not None
                                else None
                            ),
                        )
                        agent_info["trust_tier"] = tier_info.get("name", "unknown")
                        # Cache for next time
                        if meta_obj:
                            meta_obj.trust_tier = agent_info["trust_tier"]
                            meta_obj.trust_tier_num = tier_info.get("tier", 0)
            except Exception as e:
                logger.debug(f"Batch trust tier lookup failed: {e}")

    for agent_info in agents_list:
        agent_info.pop("_agent_uuid", None)

    # Group by status if requested (for returned agents only)
    if grouped and not summary_only:
        grouped_agents = {
            "active": [a for a in agents_list if a.get("lifecycle_status") == "active"],
            "waiting_input": [a for a in agents_list if a.get("lifecycle_status") == "waiting_input"],
            "paused": [a for a in agents_list if a.get("lifecycle_status") == "paused"],
            "archived": [a for a in agents_list if a.get("lifecycle_status") == "archived"],
            "deleted": [a for a in agents_list if a.get("lifecycle_status") == "deleted"],
            "unknown": [a for a in agents_list if a.get("lifecycle_status") not in ["active", "waiting_input", "paused", "archived", "deleted"]]
        }

        response_data = {
            "success": True,
            "agents": grouped_agents,
            "summary": {
                "total": total_count,  # Use total_count (before pagination)
                "returned": len(agents_list),  # Number actually returned (after pagination)
                "offset": offset,
                "limit": limit,
                "by_status": status_counts,  # Use counts from BEFORE pagination
                "by_presence": presence_counts,
                "observed": participated,
                "unobserved": never_participated,
                "participated": participated,  # compatibility alias: >=1 state row
                "never_participated": never_participated,  # compatibility alias
                "principals": principal_counts["principals"],  # distinct logical workers (octopi)
                "participated_principals": principal_counts["participated_principals"],  # compatibility alias: principal with >=1 observed instance
                "multi_instance_principals": principal_counts["multi_instance_principals"],  # principals spanning >1 process-instance
            }
        }

        # Add health breakdown if include_metrics
        if include_metrics:
            response_data["summary"]["by_health"] = dict(health_counts)
    else:
        response_data = {
            "success": True,
            "agents": agents_list,
            "summary": {
                "total": total_count,  # Use total_count (before pagination)
                "returned": len(agents_list),  # Number actually returned (after pagination)
                "offset": offset,
                "limit": limit,
                "by_status": status_counts,  # Use counts from BEFORE pagination
                "by_presence": presence_counts,
                "observed": participated,
                "unobserved": never_participated,
                "participated": participated,  # compatibility alias: >=1 state row
                "never_participated": never_participated,  # compatibility alias
                "principals": principal_counts["principals"],  # distinct logical workers (octopi)
                "participated_principals": principal_counts["participated_principals"],  # compatibility alias: principal with >=1 observed instance
                "multi_instance_principals": principal_counts["multi_instance_principals"],  # principals spanning >1 process-instance
            }
        }

        if include_metrics:
            response_data["summary"]["by_health"] = dict(health_counts)

    if summary_only:
        return success_response(response_data["summary"])

    # Add EISV labels for API documentation (only if metrics are included)
    if include_metrics:
        response_data["eisv_labels"] = __import__('src.governance_monitor', fromlist=['UNITARESMonitor']).UNITARESMonitor.get_eisv_labels()

    return success_response(response_data)


@mcp_tool("list_agents", timeout=15.0, register=False)
async def handle_list_agents(arguments: ToolArgumentsDict) -> Sequence[TextContent]:
    """List monitored agents through the compact or detailed projection."""
    try:
        caller_uuid = _context_agent_id()
        operator_caller = _is_operator_request()
        if _should_use_lite_mode(arguments):
            return await _list_agents_lite(
                arguments,
                caller_uuid=caller_uuid,
                operator_caller=operator_caller,
            )
        return await _list_agents_full(
            arguments,
            caller_uuid=caller_uuid,
            operator_caller=operator_caller,
        )
    except Exception as exc:
        return system_error_helper("list_agents", exc)


@mcp_tool("get_agent_metadata", timeout=10.0, register=False)
async def handle_get_agent_metadata(arguments: Sequence[TextContent]) -> list:
    """Get complete metadata for an agent including lifecycle events, current state, and computed fields.

    Args:
        target_agent: Optional UUID or label of agent to look up.
                      If not provided, returns calling agent's metadata.
    """
    # Check for target_agent parameter (allows looking up other agents by UUID or label)
    target_agent = arguments.get("target_agent") or arguments.get("agent_id")
    caller_uuid = _context_agent_id()
    operator_caller = _is_operator_request()

    if target_agent:
        # FAST PATH: Redis cache (by UUID), only for an agent this process does
        # not hold. A live in-memory record is newer than any cached copy: a
        # check-in updates it but never touches the cache, so a snapshot cached
        # before the check-in stayed readable for its whole TTL. Reading it
        # here also wrote it back over the live record below, so the stale
        # counters outlived the cache entry too.
        try:
            from src.cache import get_metadata_cache
            metadata_cache = get_metadata_cache()
            cached_meta = (
                None
                if target_agent in mcp_server.agent_metadata
                else await asyncio.wait_for(metadata_cache.get(target_agent), timeout=1.0)
            )
            # Check again after the await: onboarding or a check-in can install
            # a live record while the cache read is in flight, and that record
            # is newer than the snapshot just read. Fall through to it.
            if cached_meta and target_agent in mcp_server.agent_metadata:
                cached_meta = None
            if cached_meta:
                # Found in Redis cache - use it directly
                logger.debug(f"Metadata cache hit: {target_agent[:8]}...")
                agent_id = target_agent
                # Convert cached dict back to AgentMetadata for consistency
                from src.agent_state import AgentMetadata
                meta = AgentMetadata(**cached_meta)
                # Fill the in-memory cache. Both membership checks above ran
                # with no await between the second one and this write, so it
                # never replaces a live record.
                observe_metadata_fill(agent_id, meta)
                mcp_server.agent_metadata[agent_id] = meta
                # Skip to response building (meta already loaded)
                monitor = mcp_server.monitors.get(agent_id)
                metadata_response = _metadata_dict_for_response(
                    agent_id,
                    meta,
                    caller_uuid=caller_uuid,
                    operator_caller=operator_caller,
                )
                # Add computed fields
                if monitor:
                    metadata_response["current_state"] = {
                        "lambda1": float(monitor.state.lambda1),
                        "coherence": float(monitor.state.coherence),
                        "void_active": bool(monitor.state.void_active),
                        "E": float(monitor.state.E),
                        "I": float(monitor.state.I),
                        "S": float(monitor.state.S),
                        "V": float(monitor.state.V),
                    }
                else:
                    metadata_response["current_state"] = None
                metadata_response["identity_view"] = _identity_view(
                    agent_id,
                    meta,
                    caller_uuid=caller_uuid,
                    operator_caller=operator_caller,
                )
                # Add EISV labels (__import__('src.governance_monitor', fromlist=['UNITARESMonitor']).UNITARESMonitor imported at module level)
                metadata_response["eisv_labels"] = __import__('src.governance_monitor', fromlist=['UNITARESMonitor']).UNITARESMonitor.get_eisv_labels()
                return success_response(metadata_response)
        except Exception as e:
            logger.debug(f"Metadata cache check failed: {e}")

        # Look up by UUID first (in-memory cache)
        if target_agent in mcp_server.agent_metadata:
            agent_id = target_agent
        else:
            # Try label lookup in cache
            agent_id = None
            for uuid_key, m in list(mcp_server.agent_metadata.items()):
                if getattr(m, 'label', None) == target_agent:
                    agent_id = uuid_key
                    break

            # In-memory metadata is kept current by onboard/process_agent_update.
            # Do NOT reload from DB here — asyncpg awaits inside MCP handlers
            # deadlock under the anyio task group (same bug as list_agents had).
            if not agent_id:
                from ..identity_bootstrap import SET_DISPLAY_NAME_CALL

                # Provide helpful error message
                return [error_response(
                    f"Agent not found: '{target_agent}'. Use UUID or label.",
                    recovery={
                        "action": "Use agent(action='list') to find valid agent IDs",
                        "tip": "Labels are case-sensitive. Use agent(action='list', named_only=true) to see agents with labels.",
                        "note": f"If you just set a label with {SET_DISPLAY_NAME_CALL}, it may take a moment to persist. Try again in a few seconds."
                    },
                    details={
                        "searched_in": "in-memory cache (Redis + live metadata)",
                        "suggestion": "Use UUID from agent(action='list') output, or wait a moment if you just set a label"
                    }
                )]
    else:
        # Default: get calling agent's metadata
        agent_id, error = require_registered_agent(arguments)
        if error:
            return [error]  # Returns onboarding guidance if not registered
        caller_uuid = caller_uuid or agent_id

    meta = mcp_server.agent_metadata[agent_id]
    monitor = mcp_server.monitors.get(agent_id)

    # Populate Redis cache for future lookups (best effort, non-blocking)
    try:
        from src.cache import get_metadata_cache
        await cache_current_metadata(get_metadata_cache(), mcp_server.agent_metadata, agent_id, meta)
    except Exception as e:
        logger.debug(f"Failed to cache metadata: {e}")

    metadata_response = _metadata_dict_for_response(
        agent_id,
        meta,
        caller_uuid=caller_uuid,
        operator_caller=operator_caller,
    )
    metadata_response["identity_view"] = _identity_view(
        agent_id,
        meta,
        caller_uuid=caller_uuid,
        operator_caller=operator_caller,
    )

    # Add computed fields
    if monitor:
        metadata_response["current_state"] = {
            "lambda1": float(monitor.state.lambda1),
            "coherence": float(monitor.state.coherence),
            "void_active": bool(monitor.state.void_active),
            "E": float(monitor.state.E),
            "I": float(monitor.state.I),
            "S": float(monitor.state.S),
            "V": float(monitor.state.V)
        }

    # Days since update
    try:
        if meta.last_update:
            # Handle various datetime formats
            last_update_str = meta.last_update.replace('Z', '+00:00')
            last_update_dt = datetime.fromisoformat(last_update_str)
            if last_update_dt.tzinfo is None:
                last_update_dt = last_update_dt.replace(tzinfo=timezone.utc)
            now_dt = datetime.now(timezone.utc)
            days_since = (now_dt - last_update_dt).days
            metadata_response["days_since_update"] = days_since
        else:
            metadata_response["days_since_update"] = None
    except Exception as e:
        logger.debug(f"Could not calculate days_since_update: {e}")
        metadata_response["days_since_update"] = None

    # Add EISV labels for API documentation (only if current_state exists)
    if "current_state" in metadata_response:
        metadata_response["eisv_labels"] = __import__('src.governance_monitor', fromlist=['UNITARESMonitor']).UNITARESMonitor.get_eisv_labels()

    return success_response(metadata_response)
