"""
PostgreSQL-Only Agent Storage

Single source of truth for agent data. PostgreSQL-only.

Usage:
    from src.agent_storage import (
        get_agent, create_agent, update_agent, list_agents,
        archive_agent, delete_agent, record_agent_state
    )

    # Create new agent
    agent = await create_agent(
        agent_id="my-agent-id",
        api_key="generated-key",
        status="active",
        tags=["cli", "claude-code"]
    )

    # Get agent
    agent = await get_agent("my-agent-id")

    # Update agent
    await update_agent("my-agent-id", notes="Updated notes", tags=["new-tag"])

    # Record EISV state
    await record_agent_state(
        agent_id="my-agent-id",
        E=0.7, I=0.8, S=0.15, V=-0.01,
        regime="EXPLORATION",
        coherence=0.5,
        health_status="healthy"
    )
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional

from src.db import get_db
from src.db.base import AgentStateRecord
from src.logging_utils import get_logger

logger = get_logger(__name__)

# Distinct regime values already warned about, so a value the detector emits on
# the mainline path (notably TRANSITION) logs once per process instead of once
# per check-in. See the coercion block in record_agent_state.
_WARNED_REGIMES: set[str] = set()
_WARNED_REGIMES_MAX = 64


# _sync_cache_entry removed - PostgreSQL is the persistence layer.
# mcp_server.agent_metadata is the active runtime cache (not deprecated).

# Database initialization cache (ensures init() is called before operations)
_db_ready_cache: Dict[int, bool] = {}


async def _ensure_db_ready() -> None:
    """Ensure database is initialized before operations."""
    try:
        db = get_db()
        key = id(db)
        if _db_ready_cache.get(key):
            return
        if hasattr(db, "init"):
            await db.init()
        _db_ready_cache[key] = True
    except Exception as e:
        logger.warning(f"DB init in agent_storage: {e}")
        raise


@dataclass
class AgentRecord:
    """
    Unified agent record combining data from core.agents and core.identities.

    This replaces the old AgentMetadata dataclass from mcp_server_std.py.
    """
    agent_id: str
    api_key: str  # Stored hashed in DB, but we may need plaintext for new agents
    api_key_hash: str
    status: str = "active"  # active, paused, archived, deleted, waiting_input
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    last_activity_at: Optional[datetime] = None

    # Metadata
    tags: List[str] = field(default_factory=list)
    notes: Optional[str] = None
    purpose: Optional[str] = None

    # Lineage
    parent_agent_id: Optional[str] = None
    spawn_reason: Optional[str] = None

    # Latest state (from core.agent_state, if available)
    health_status: str = "unknown"
    identity_id: Optional[int] = None

    # Extra metadata (from core.identities.metadata JSONB)
    metadata: Dict[str, Any] = field(default_factory=dict)
    disabled_at: Optional[datetime] = None
    registry_version: int = 0


async def get_agent(agent_id: str) -> Optional[AgentRecord]:
    """
    Get agent by ID.

    Returns AgentRecord combining data from core.agents and core.identities.
    Returns None if agent doesn't exist.
    """
    await _ensure_db_ready()
    db = get_db()

    identity = await db.get_identity(agent_id)
    if not identity:
        return None

    # Get latest state for health_status (gracefully handle schema differences)
    health_status = "unknown"
    if identity.identity_id:
        try:
            state = await db.get_latest_agent_state(identity.identity_id)
            if state and state.state_json:
                health_status = state.state_json.get("health_status", "unknown")
        except Exception as e:
            # Schema mismatch between old/new agent_state tables - use metadata instead
            health_status = identity.metadata.get("health_status", "unknown")
            logger.debug(f"Could not get agent state (schema mismatch?): {e}")

    return AgentRecord(
        agent_id=identity.agent_id,
        api_key="",  # Never return plaintext
        api_key_hash=identity.api_key_hash,
        status=identity.status,
        created_at=identity.created_at,
        updated_at=identity.updated_at,
        registry_version=getattr(identity, "registry_version", 0),
        disabled_at=getattr(identity, "disabled_at", None),
        last_activity_at=identity.last_activity_at,
        tags=identity.metadata.get("tags", []),
        notes=identity.metadata.get("notes"),
        purpose=identity.metadata.get("purpose"),
        parent_agent_id=identity.parent_agent_id,
        spawn_reason=identity.spawn_reason,
        health_status=health_status,
        identity_id=identity.identity_id,
        metadata=identity.metadata,
    )


async def create_agent(
    agent_id: str,
    api_key: str,
    *,
    status: str = "active",
    tags: Optional[List[str]] = None,
    notes: Optional[str] = None,
    purpose: Optional[str] = None,
    parent_agent_id: Optional[str] = None,
    spawn_reason: Optional[str] = None,
    created_at: Optional[datetime] = None,
) -> AgentRecord:
    """
    Create a new agent.

    Creates entries in both core.agents and core.identities tables.
    Returns the created AgentRecord.

    Raises ValueError if agent already exists.
    """
    await _ensure_db_ready()
    db = get_db()

    # Check if agent exists
    existing = await db.get_identity(agent_id)
    if existing:
        raise ValueError(f"Agent '{agent_id}' already exists")

    # Hash API key for storage
    api_key_hash = hashlib.sha256(api_key.encode()).hexdigest() if api_key else ""

    created_at = created_at or datetime.now(timezone.utc)

    from src.agent_metadata_persistence import evict
    # Create in core.agents first (FK constraint)
    if hasattr(db, "upsert_agent"):
        if not await db.upsert_agent(
            agent_id=agent_id,
            api_key=api_key,
            status=status,
            purpose=purpose,
            notes=notes,
            tags=tags,
            created_at=created_at,
            parent_agent_id=parent_agent_id,
            spawn_reason=spawn_reason,
        ):
            raise RuntimeError("Agent creation failed")
        evict(agent_id)

    # Create in core.identities
    identity_id = await db.upsert_identity(
        agent_id=agent_id,
        api_key_hash=api_key_hash,
        metadata={
            "tags": tags or [],
            "notes": notes,
            "purpose": purpose,
            "source": "agent_storage.create_agent",
            "total_updates": 0,  # Initialize counter for persistence
        },
    )
    if not identity_id:
        raise RuntimeError("Agent identity creation failed")
    evict(agent_id)

    logger.info(f"Created agent: {agent_id}")

    return AgentRecord(
        agent_id=agent_id,
        api_key=api_key,  # Return plaintext for new agent (caller may need it)
        api_key_hash=api_key_hash,
        status=status,
        created_at=created_at,
        updated_at=created_at,
        tags=tags or [],
        notes=notes,
        purpose=purpose,
        parent_agent_id=parent_agent_id,
        spawn_reason=spawn_reason,
        health_status="unknown",
    )


async def get_or_create_agent(
    agent_id: str,
    api_key: str,
    **kwargs,
) -> tuple[AgentRecord, bool]:
    """
    Get existing agent or create new one.

    Returns (AgentRecord, is_new) tuple.
    """
    existing = await get_agent(agent_id)
    if existing:
        # Update api_key field for the returned record (if caller generated a new key)
        existing.api_key = api_key
        return existing, False

    agent = await create_agent(agent_id, api_key, **kwargs)
    return agent, True


async def update_agent(
    agent_id: str,
    *,
    status: Optional[str] = None,
    tags: Optional[List[str]] = None,
    notes: Optional[str] = None,
    purpose: Optional[str] = None,
    parent_agent_id: Optional[str] = None,
    spawn_reason: Optional[str] = None,
    preferences: Any = ...,
    dialectic_conditions: Any = ...,
) -> bool:
    """
    Update agent metadata.

    Only updates fields that are explicitly provided (non-None).
    Returns True if update succeeded, False if agent doesn't exist.
    """
    await _ensure_db_ready()
    db = get_db()

    from src.agent_metadata_persistence import evict
    # Update core.agents
    if hasattr(db, "update_agent_fields"):
        if not await db.update_agent_fields(
            agent_id=agent_id,
            status=status,
            purpose=purpose,
            notes=notes,
            tags=tags,
            parent_agent_id=parent_agent_id,
            spawn_reason=spawn_reason,
        ):
            return False
        evict(agent_id)

    # Update core.identities metadata
    metadata_updates = {}
    if preferences is not ...:
        metadata_updates["preferences"] = preferences
    if dialectic_conditions is not ...:
        metadata_updates["dialectic_conditions"] = dialectic_conditions
    if tags is not None:
        metadata_updates["tags"] = tags
    if notes is not None:
        metadata_updates["notes"] = notes
    if purpose is not None:
        metadata_updates["purpose"] = purpose
    metadata_updates["updated_at"] = datetime.now(timezone.utc).isoformat()

    if metadata_updates:
        if not await db.update_identity_metadata(agent_id, metadata_updates, merge=True):
            return False
        evict(agent_id)

    # Update status if provided
    if status is not None:
        disabled_at = datetime.now(timezone.utc) if status in ("archived", "deleted") else None
        if not await db.update_identity_status(agent_id, status, disabled_at):
            return False
        evict(agent_id, deletion=status == "deleted")

    return True


async def _transition_label(agent_id: str, db) -> str:
    """Capture the broadcast filter before a write can evict the registry row."""
    from src.agent_metadata_model import agent_metadata

    row = agent_metadata.get(agent_id)
    if row is not None:
        return getattr(row, "label", None) or ""
    try:
        label = await db.get_agent_label(agent_id)
        return label if isinstance(label, str) else ""
    except Exception as exc:
        # An unavailable display label must not prevent a lifecycle write.
        logger.debug("Transition label unavailable: %s", type(exc).__name__)
        return ""


def notify_transition(agent_id: str, event: dict[str, Any], *, label: str) -> None:
    """Emit the existing audit/broadcast without mutating a detached registry entry."""
    from src.agent_metadata_model import _emit_lifecycle_event

    _emit_lifecycle_event(
        agent_id, event.get("event", ""), event.get("reason"),
        event.get("timestamp") or datetime.now(timezone.utc).isoformat(),
        label=label or "", actuation_id=event.get("actuation_id"),
    )


async def transition_response_state(
    agent_id: str, *, transition: str, lifecycle_event: dict[str, Any],
    expected_pause_token: str | None = None,
) -> str | None:
    """Persist one guarded transition and return its previous status, or None if refused."""
    await _ensure_db_ready()
    from src.agent_metadata_persistence import evict, local_hold
    observed = local_hold(agent_id)
    db = get_db()
    label = await _transition_label(agent_id, db)
    result = await db.transition_response_state(
        agent_id, transition=transition, lifecycle_event=lifecycle_event,
        expected_pause_token=expected_pause_token,
    )
    if result:
        notify_transition(agent_id, lifecycle_event, label=label)
        evict(agent_id, release=observed if transition != "complete" else None)
    return result


_RUNTIME_STATE_UNSET = object()


async def persist_runtime_state(
    agent_id: str,
    *,
    paused_at: Any = _RUNTIME_STATE_UNSET,
    last_response_at: Any = _RUNTIME_STATE_UNSET,
    response_completed: Any = _RUNTIME_STATE_UNSET,
    recovery_attempt_at: Any = _RUNTIME_STATE_UNSET,
    loop_detected_at: Any = _RUNTIME_STATE_UNSET,
    loop_cooldown_until: Any = _RUNTIME_STATE_UNSET,
    append_lifecycle_event: Optional[Dict[str, Any]] = None,
) -> bool:
    """Persist transient runtime state to the identity metadata JSON blob.

    These fields have no dedicated columns in core.agents. Without this
    helper, handlers that mutate them only in memory (meta.paused_at = None,
    meta.response_completed = True, meta.recovery_attempt_at, ...) lose
    the mutation on the next load_metadata_async(force=True) (Watcher P011).

    Fields left as the _UNSET sentinel are not written, so callers can
    target exactly the mutated subset. append_lifecycle_event is merged
    into the lifecycle_events list via a read-modify-write (JSONB append
    semantics do not support bounded trailing-window on the server side).
    """
    await _ensure_db_ready()
    db = get_db()

    updates: Dict[str, Any] = {}
    for name, value in (
        ("paused_at", paused_at),
        ("last_response_at", last_response_at),
        ("response_completed", response_completed),
        ("recovery_attempt_at", recovery_attempt_at),
        ("loop_detected_at", loop_detected_at),
        ("loop_cooldown_until", loop_cooldown_until),
    ):
        if value is not _RUNTIME_STATE_UNSET:
            updates[name] = value

    if loop_cooldown_until is None:
        updates["loop_clear_id"] = (
            (append_lifecycle_event or {}).get("timestamp") or datetime.now(timezone.utc).isoformat()
        )

    if append_lifecycle_event is not None:
        identity = None
        try:
            identity = await db.get_identity(agent_id)
        except Exception as e:
            logger.debug(
                "persist_runtime_state: get_identity failed: %s",
                type(e).__name__,
            )
        existing_events: List[Dict[str, Any]] = []
        if identity is not None and getattr(identity, "metadata", None):
            existing_events = list(identity.metadata.get("lifecycle_events") or [])
        existing_events.append(append_lifecycle_event)
        # Bounded window — mirrors AgentMetadata.MAX_LIFECYCLE_EVENTS semantics.
        try:
            from src.agent_metadata_model import AgentMetadata
            max_events = AgentMetadata.MAX_LIFECYCLE_EVENTS
        except Exception:
            max_events = 50
        updates["lifecycle_events"] = existing_events[-max_events:]

    if not updates:
        return True

    persisted = await db.update_identity_metadata(agent_id, updates, merge=True)
    if persisted:
        from src.agent_metadata_persistence import evict
        evict(agent_id)
    return persisted


async def pause_agent_with_token(
    agent_id: str,
    *,
    pause_token: str,
    lifecycle_event: Dict[str, Any],
) -> Dict[str, Any]:
    """Atomically publish a circuit-breaker pause to both durable copies.

    Dialectic sessions bind to this exact ``pause_token``.  Writing only the
    identity metadata would leave both status columns ``active`` and make a
    real pause indistinguishable from a reflection session; writing either
    status separately would expose a disagreement window.  One row-locking
    transaction therefore owns the status transition, token and audit event.
    """
    await _ensure_db_ready()
    from src.agent_metadata_persistence import evict, local_hold
    observed = local_hold(agent_id)
    result = await get_db().pause_agent_with_token(
        agent_id,
        pause_token=pause_token,
        lifecycle_event=lifecycle_event,
    )
    if result.get("applied"):
        evict(agent_id, release=observed)
    return result


async def resume_agent_if_pause_token(
    agent_id: str,
    *,
    expected_pause_token: str,
    dialectic_condition_additions: List[Dict[str, Any]],
    lifecycle_event: Dict[str, Any],
) -> Dict[str, Any]:
    """Atomically consume one exact pause generation and persist its effects.

    ``paused_at`` is the monotonic token already stored in identity metadata
    whenever the runtime enters ``paused``.  A delayed dialectic decision may
    resume only that generation: a newer pause, an already-resumed agent, or a
    status/metadata disagreement is refused without mutation.  Conditions,
    the resume lifecycle event, and both durable status copies land in the same
    PostgreSQL transaction.
    """
    await _ensure_db_ready()
    from src.agent_metadata_persistence import evict, local_hold
    observed = local_hold(agent_id)
    db = get_db()
    label = await _transition_label(agent_id, db)
    result = await db.resume_agent_if_pause_token(
        agent_id,
        expected_pause_token=expected_pause_token,
        dialectic_condition_additions=dialectic_condition_additions,
        lifecycle_event=lifecycle_event,
    )
    if result.get("applied"):
        if not (result.get("already_active") or result.get("repaired_stale_pause_token")):
            notify_transition(agent_id, lifecycle_event, label=label)
        evict(agent_id, release=observed)
    return result


async def expire_pause_if_token(
    agent_id: str,
    *,
    expected_pause_token: str,
    lifecycle_event: Dict[str, Any],
) -> Dict[str, Any]:
    """Expire one stale generation with TTL-specific split-state repair.

    This deliberately does not carry dialectic conditions. Matching active
    status copies are authoritative, and an exact-token active/paused split may
    be normalized under row locks. Other disagreement remains fail-closed for
    operator repair.
    """
    await _ensure_db_ready()
    from src.agent_metadata_persistence import evict, local_hold
    observed = local_hold(agent_id)
    db = get_db()
    label = await _transition_label(agent_id, db)
    result = await db.expire_pause_if_token(
        agent_id,
        expected_pause_token=expected_pause_token,
        lifecycle_event=lifecycle_event,
    )
    if result.get("applied"):
        if not (result.get("already_active") or result.get("repaired_stale_pause_token")):
            notify_transition(agent_id, lifecycle_event, label=label)
        evict(agent_id, release=observed)
    return result


async def read_authoritative_pause_binding(agent_id: str) -> Dict[str, Any]:
    """Read the session-open pause generation from both durable status copies.

    A cache that still says ``active`` after another process paused the agent
    must never mint a no-op resolution. Status disagreement, a paused row with
    no token, or a missing identity therefore fails closed instead of guessing.
    """
    await _ensure_db_ready()
    return await get_db().read_authoritative_pause_binding(agent_id)


async def archive_agent(
    agent_id: str,
    *,
    archived_at: str | None = None,
    lifecycle_event: str | None = None,
) -> bool:
    """
    Archive an agent.

    Sets status to 'archived' and records disabled_at timestamp.
    Returns True if successful.
    """
    await _ensure_db_ready()
    db = get_db()

    disabled_at = (
        datetime.fromisoformat(archived_at) if archived_at
        else datetime.now(timezone.utc)
    )
    from src.agent_metadata_persistence import evict
    label = await _transition_label(agent_id, db)
    if not await db.archive_agent(agent_id, disabled_at):
        return False
    notify_transition(agent_id, {
        "event": "archived", "reason": lifecycle_event, "timestamp": disabled_at.isoformat(),
    }, label=label)
    evict(agent_id)

    logger.info("Archived agent")
    return True


async def delete_agent(agent_id: str) -> bool:
    """
    Mark agent as deleted.

    Sets status to 'deleted' and records disabled_at timestamp.
    Does NOT physically delete the data (soft delete).
    Returns True if both durable writes succeed. They use separate database
    calls. The committed identity deletion fences reads even on partial failure.
    """
    await _ensure_db_ready()
    db = get_db()

    from src.agent_metadata_persistence import evict
    label = await _transition_label(agent_id, db)
    persisted = await db.update_identity_status(
        agent_id=agent_id,
        status="deleted",
        disabled_at=datetime.now(timezone.utc),
    )
    if not persisted:
        return False
    evict(agent_id, deletion=True)
    if hasattr(db, "update_agent_fields"):
        if not await db.update_agent_fields(agent_id=agent_id, status="deleted"):
            return False
        evict(agent_id, deletion=True)

    notify_transition(agent_id, {"event": "deleted", "reason": "Manual deletion"}, label=label)
    logger.info("Deleted agent")
    return True


async def list_agents(
    status: Optional[str] = None,
    limit: int = 100,
    offset: int = 0,
    include_archived: bool = False,
    include_deleted: bool = False,
    include_unparticipated: bool = False,
) -> List[AgentRecord]:
    """
    List agents with optional filtering.

    By default excludes archived and deleted agents unless explicitly included.

    By default also excludes "never participated" identities — rows that
    exist from an ``onboard()`` but whose process never recorded a real
    (``synthetic = false``) check-in. ~48% of ``core.identities`` are this
    class and they pollute listings and counts. Pass
    ``include_unparticipated=True`` to restore the historic show-everything
    behavior (operator audit / orphan classification / the cold-start
    metadata cache load all opt in). This is **view-only**: it filters what
    is returned and never archives, deletes, or mutates any identity.
    """
    await _ensure_db_ready()
    db = get_db()

    identities = await db.list_identities(
        status=status,
        limit=limit,
        offset=offset,
        participated_only=(not include_unparticipated),
    )

    # Fetch labels from core.agents in one batch query
    agent_labels = {}
    try:
        async with db.acquire() as conn:
            rows = await conn.fetch("SELECT id, label FROM core.agents WHERE label IS NOT NULL AND label != ''")
            agent_labels = {row['id']: row['label'] for row in rows}
    except Exception as e:
        import logging
        logging.getLogger(__name__).debug(f"Could not fetch labels from core.agents: {e}")

    agents = []
    for identity in identities:
        # Filter out archived/deleted unless requested
        if identity.status == "archived" and not include_archived:
            continue
        if identity.status == "deleted" and not include_deleted:
            continue

        # Get latest state for health_status (gracefully handle schema differences)
        health_status = "unknown"
        if identity.identity_id:
            try:
                state = await db.get_latest_agent_state(identity.identity_id)
                if state and state.state_json:
                    health_status = state.state_json.get("health_status", "unknown")
            except Exception:
                # Schema mismatch - use metadata instead
                health_status = identity.metadata.get("health_status", "unknown")

        # Merge label from core.agents if available
        merged_metadata = dict(identity.metadata)
        if identity.agent_id in agent_labels:
            merged_metadata["label"] = agent_labels[identity.agent_id]

        agents.append(AgentRecord(
            agent_id=identity.agent_id,
            api_key="",
            api_key_hash=identity.api_key_hash,
            status=identity.status,
            created_at=identity.created_at,
            updated_at=identity.updated_at,
            registry_version=getattr(identity, "registry_version", 0),
            disabled_at=getattr(identity, "disabled_at", None),
            last_activity_at=identity.last_activity_at,
            tags=identity.metadata.get("tags", []),
            notes=identity.metadata.get("notes"),
            purpose=identity.metadata.get("purpose"),
            parent_agent_id=identity.parent_agent_id,
            spawn_reason=identity.spawn_reason,
            health_status=health_status,
            identity_id=identity.identity_id,
            metadata=merged_metadata,
        ))

    return agents


async def record_agent_state(
    agent_id: str,
    *,
    E: float,
    I: float,
    S: float,
    V: float,
    regime: str,
    coherence: float,
    health_status: str = "unknown",
    risk_score: Optional[float] = None,
    phi: Optional[float] = None,
    verdict: Optional[str] = None,
    action: Optional[str] = None,
    provenance_context: Optional[Mapping[str, Any]] = None,
    epistemic_class: Optional[str] = "agent_report",
    behavioral_eisv: Optional[Mapping[str, Any]] = None,
    sensor_eisv_source: Optional[str] = None,
    eisv_telemetry: Optional[Mapping[str, Any]] = None,
    coherence_form: Optional[str] = None,
    eisv_instrument: Optional[Mapping[str, Any]] = None,
    report_excerpt: Optional[str] = None,
    stated_confidence: Optional[Mapping[str, Any]] = None,
) -> int:
    """
    Record agent EISV state to PostgreSQL.

    `action` is the governance decision sub_action / action vocabulary
    ('proceed' | 'pause' | 'approve' | 'reflect' | 'revise' | 'reject') —
    distinct from `verdict` ('safe' | 'caution' | 'high-risk') which is the
    EISV verdict tier. Both are persisted into state_json; hydrate_from_db
    uses `action` to reconstruct decision_history so observe summary's
    decision_distribution survives a JSON-snapshot loss.

    Returns the state_id of the created record.
    """
    await _ensure_db_ready()
    db = get_db()

    # Get identity_id
    identity = await db.get_identity(agent_id)
    if not identity:
        raise ValueError(f"Agent '{agent_id}' not found")

    # Map regime to allowed DB values.
    #
    # This set mirrors the CHECK constraint on core.agent_state.regime
    # (schema.sql / migration 063) — the coercion below exists because an
    # out-of-set value would otherwise fail the INSERT and take the check-in
    # down with it. Widening this set therefore REQUIRES the matching migration
    # to be applied first; see 063's ORDERING note.
    #
    # As of 063 the set includes all five basins the live detector
    # (src/monitor_regime.py) can emit — TRANSITION ("S falling while I
    # rising", i.e. recovering) was silently collapsed into 'nominal' for the
    # entire pre-063 history of the table — plus 'unknown', the explicit
    # coercion sink. 'nominal' was the old sink, and since it is also a
    # legitimate bootstrap value, coerced rows were unrecognizable; 'unknown'
    # has no other producer, so a row carrying it is a coercion event by
    # construction. Pre-063 casualties remain identifiable as
    # regime='nominal' AND synthetic IS NOT TRUE.
    #
    # The health-vocabulary fossils (warning/critical/recovery — zero rows
    # ever) stay in the set until their retirement gets its own migration.
    #
    # Coercion is logged ONCE PER DISTINCT VALUE per process, not per
    # check-in, and the raw value is preserved in state_json.regime_raw.
    allowed_regimes = {
        'nominal', 'warning', 'critical', 'recovery',
        'EXPLORATION', 'CONVERGENCE', 'DIVERGENCE', 'STABLE',
        'TRANSITION', 'unknown'
    }
    db_regime = regime if regime in allowed_regimes else 'unknown'
    regime_was_coerced = db_regime != regime
    if regime_was_coerced and regime not in _WARNED_REGIMES:
        # Bounded so a pathological caller emitting unique strings cannot grow
        # this without limit; past the cap we simply stop warning.
        if len(_WARNED_REGIMES) < _WARNED_REGIMES_MAX:
            _WARNED_REGIMES.add(regime)
        logger.warning(
            "regime %r not in allowed set (schema CHECK), coerced to %r; "
            "raw value preserved at state_json.regime_raw. "
            "Further occurrences of this value are not logged. "
            "First seen for agent %s.",
            regime,
            db_regime,
            agent_id[:8],
        )

    # Build state_json
    state_json = {
        "E": E,
        "health_status": health_status,
    }
    if regime_was_coerced:
        # Keep the original so a coerced row stays distinguishable from a row
        # whose regime genuinely was 'nominal'.
        state_json["regime_raw"] = regime
    if risk_score is not None:
        state_json["risk_score"] = risk_score
        # This is the final risk paired with the persisted verdict/action, not
        # the Φ-derived rolling telemetry kept in monitor.risk_history.
        state_json["risk_score_source"] = "resolved"
    if phi is not None:
        state_json["phi"] = phi
    if verdict is not None:
        state_json["verdict"] = verdict
    if action is not None:
        state_json["action"] = action
    if provenance_context:
        state_json["provenance_context"] = dict(provenance_context)
    if epistemic_class is not None:
        state_json["epistemic_class"] = epistemic_class
    # Persist the behavioral baseline alongside the ODE state so a JSON-snapshot
    # loss + DB-hydrate restart restores baseline maturity instead of resetting
    # it to update_count=0. Symmetric with the JSON path (PR #545); closes the
    # hydrate gap that left the fleet permanently is_baselined=false (2026-06-03).
    if behavioral_eisv:
        state_json["behavioral_eisv"] = dict(behavioral_eisv)
    # The agent's own stated-confidence history (src/stated_confidence.py), so
    # the trace survives a restart. Display only: nothing computed reads it.
    if stated_confidence:
        state_json["stated_confidence"] = dict(stated_confidence)
    # Which instrument produced this row's EISV: "physical" (caller published
    # sensor_data["eisv"], e.g. Lumen's Pi) or "behavioral" (computed here from
    # governance observables). phases.py gates the behavioral sensor on the
    # absence of a caller-published reading, so the two are mutually exclusive
    # per row — but the tag was set in-request and never persisted, leaving the
    # branch unrecoverable from stored data. That made mixed-instrument cohorts
    # indistinguishable from single-instrument ones in downstream analysis.
    # Provenance only: nothing computed here reads this field.
    if sensor_eisv_source is not None:
        state_json["sensor_eisv_source"] = sensor_eisv_source
    # Which coherence FORM produced the `coherence` column on this row:
    # "legacy_tanh_v" (C(V)=0.5(1+tanh(C1*V)), the deployed default) or the
    # grounded source ("manifold") when UNITARES_GROUNDING_APPLY is on. The two
    # occupy different ranges — legacy is pinned near 0.49 by V's damping, the
    # manifold form spans [0, ~0.91] — so an untagged history cannot tell them
    # apart, and any threshold derived from mixed rows is derived from two
    # different instruments. Provenance only: nothing computed here reads it.
    # Absent on rows written before this shipped or on malformed paths where no
    # coherence metric reached the grounding stage. Both grounding flags being
    # off now correctly records "legacy_tanh_v" rather than omitting provenance.
    if coherence_form is not None:
        state_json["coherence_form"] = coherence_form
    # Versioned measurement -> derivation -> policy -> enforcement provenance.
    # Stored in append-only JSONB so rollout needs no migration and old rows
    # remain explicitly identifiable by the key's absence.
    if eisv_telemetry:
        state_json["eisv_telemetry"] = dict(eisv_telemetry)
    # Which instrument produced this row and how many of the monitor's
    # check-ins have run under it (src/eisv_instrument.py). Analyses partition
    # on it instead of on deploy times; absent on rows written before it shipped.
    if eisv_instrument:
        state_json["eisv_instrument"] = dict(eisv_instrument)
    # A bounded, credential-scrubbed excerpt of the check-in's report text
    # (src/report_excerpt.py), so the row keeps what the agent said beside the
    # state it was given. The agent's own words, not a verified
    # claim. Absent when retention is off or the check-in carried no text.
    if report_excerpt:
        state_json["report_excerpt"] = report_excerpt

    state_id = await db.record_agent_state(
        identity_id=identity.identity_id,
        entropy=S,
        integrity=I,
        void=V,
        regime=db_regime,
        coherence=coherence,
        state_json=state_json,
        risk_score=risk_score,
        epistemic_class=epistemic_class,
    )

    return state_id


def extract_actions_verdicts(rows) -> "tuple[list[str], list[str]]":
    """Pull the governance action + verdict vocabularies out of state_json rows.

    `action` ('proceed'|'pause'|'approve'|'reflect'|'revise'|'reject') and
    `verdict` ('safe'|'caution'|'high-risk') are persisted into state_json by
    record_agent_state. This is the single extractor shared by
    hydrate_from_db_if_fresh (cold-monitor rebuild) and handle_observe_agent's
    Postgres-truth override, so both reconstruct identical histories. Input
    order is preserved; callers that need chronological order pass rows in that
    order (counts are order-independent). Rows lacking an action/verdict key are
    skipped — pre-`action`-write rows replay partially rather than padding.
    """
    actions: list[str] = []
    verdicts: list[str] = []
    for r in rows:
        sj = getattr(r, "state_json", None) or {}
        if isinstance(sj, dict):
            action = sj.get("action")
            if isinstance(action, str) and action:
                actions.append(action)
            verdict = sj.get("verdict")
            if isinstance(verdict, str) and verdict:
                verdicts.append(verdict)
    return actions, verdicts


async def get_agent_state_history(
    agent_id: str,
    limit: int = 100,
    exclude_synthetic: bool = False,
) -> List[AgentStateRecord]:
    """Get agent state history (most-recent-first).

    `exclude_synthetic=True` drops synthetic bootstrap rows — pass it when the
    history feeds measured-trajectory consumers (decision/verdict reconstruction)
    so a bootstrap row never inflates the counts.
    """
    await _ensure_db_ready()
    db = get_db()

    identity = await db.get_identity(agent_id)
    if not identity:
        return []

    # Pass exclude_synthetic only when set, so the default call shape stays
    # `(identity_id, limit=...)` — matches the abstract backend signature and
    # avoids forcing every backend to accept the (newer) measured-only kwarg.
    if exclude_synthetic:
        return await db.get_agent_state_history(
            identity.identity_id, limit=limit, exclude_synthetic=True
        )
    return await db.get_agent_state_history(identity.identity_id, limit=limit)


async def get_latest_state_json_block(agent_id: str, key: str) -> Optional[Any]:
    """``state_json[key]`` from the newest measured row that carries it, or None."""
    await _ensure_db_ready()
    db = get_db()

    identity = await db.get_identity(agent_id)
    if not identity:
        return None

    return await db.get_latest_state_json_block(identity.identity_id, key)


async def get_latest_agent_state(agent_id: str) -> Optional[AgentStateRecord]:
    """Get latest agent state."""
    await _ensure_db_ready()
    db = get_db()

    identity = await db.get_identity(agent_id)
    if not identity:
        return None

    return await db.get_latest_agent_state(identity.identity_id)
