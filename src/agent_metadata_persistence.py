"""
Agent metadata persistence.

Loading/saving metadata from PostgreSQL, JSON snapshots, cache management.
"""

from __future__ import annotations

import os
import json
import time
import fcntl
import asyncio
from dataclasses import dataclass, field
from pathlib import Path
from datetime import datetime, timezone

from src.logging_utils import get_logger
from src.loop_rules import to_utc
from src.agent_metadata_model import (
    project_root,
    AgentMetadata,
    agent_metadata,
    _metadata_loading_lock,
    _metadata_cache_state,
    _metadata_loaded_event,
)
# Use module import for patchable access to loading flags
from src import agent_metadata_model as _model

logger = get_logger(__name__)

# Path to metadata file
METADATA_FILE = Path(project_root) / "data" / "agent_metadata.json"

# Metadata backend configuration
UNITARES_METADATA_BACKEND = os.getenv("UNITARES_METADATA_BACKEND", "postgres").strip().lower()
UNITARES_METADATA_WRITE_JSON_SNAPSHOT = os.getenv("UNITARES_METADATA_WRITE_JSON_SNAPSHOT", "0").strip().lower() in (
    "1", "true", "yes",
)

_metadata_backend_resolved: str | None = None

# Prevent fire-and-forget tasks from being GC'd (P001). See
# src/agent_loop_detection.py:40 for the canonical pattern.
_background_tasks: set[asyncio.Task] = set()


def _track_background_task(task: asyncio.Task) -> None:
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


def _resolve_metadata_backend() -> str:
    """
    Resolve metadata backend.

    - json: always use METADATA_FILE (legacy)
    - postgres: use PostgreSQL (default)
    - auto: use PostgreSQL
    """
    global _metadata_backend_resolved
    if _metadata_backend_resolved:
        return _metadata_backend_resolved

    backend = UNITARES_METADATA_BACKEND
    if backend == "json":
        _metadata_backend_resolved = backend
        return backend

    _metadata_backend_resolved = "postgres"
    return _metadata_backend_resolved


def _write_metadata_snapshot_json_sync() -> None:
    """Write JSON snapshot of in-memory agent_metadata for backward compatibility."""
    if not UNITARES_METADATA_WRITE_JSON_SNAPSHOT:
        return
    METADATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    metadata_lock_file = METADATA_FILE.parent / ".metadata.lock"
    lock_fd = os.open(str(metadata_lock_file), os.O_CREAT | os.O_RDWR)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        snapshot = {aid: meta.to_dict() for aid, meta in agent_metadata.items() if isinstance(meta, AgentMetadata)}
        with open(METADATA_FILE, "w", encoding="utf-8") as f:
            json.dump(snapshot, f, indent=2, ensure_ascii=False)
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        except Exception:
            pass
        os.close(lock_fd)


# Rows per read when filling the cache. A page size, not a ceiling.
_LOAD_PAGE_SIZE = 5000


def _event_time(event: object) -> datetime | None:
    return _time(event.get("timestamp")) if isinstance(event, dict) else None


def _resets_detector(event: object) -> bool:
    if not isinstance(event, dict):
        return False
    # Dialectic and response resumes share the name "resumed", but only
    # response transitions clear history. Safety-net releases predate the flag.
    return event.get("detector_reset") is True or event.get("event") in (
        "safety_net_resumed", "unstuck", "quick_resumed", "operator_resumed",
    )


def _trim_detector_window(meta: AgentMetadata) -> None:
    """Apply one reset boundary to stored, refreshed and newly committed windows."""
    timestamps = getattr(meta, "recent_update_timestamps", None)
    if not timestamps:
        return
    reset = max((at for event in (getattr(meta, "lifecycle_events", None) or ())
                 if _resets_detector(event) and (at := _event_time(event))), default=None)
    if reset is None:
        return
    keep = [i for i, stamp in enumerate(timestamps) if (at := _time(stamp)) is None or at > reset]
    if len(keep) != len(timestamps):
        meta.recent_update_timestamps = [timestamps[i] for i in keep]
        decisions = meta.recent_decisions or []
        meta.recent_decisions = [decisions[i] for i in keep if i < len(decisions)]


def _metadata_from_agent_record(agent, now: str) -> AgentMetadata:
    """Build the in-memory ``AgentMetadata`` for one ``AgentRecord``.

    Shared by the bulk cold-start loader and the single-agent loader so the
    two cannot disagree about which persisted fields reach the cache.
    """
    meta = AgentMetadata(
        agent_id=agent.agent_id,
        status=agent.status or "active",
        created_at=agent.created_at.isoformat() if agent.created_at else now,
        last_update=(agent.last_activity_at or agent.updated_at).isoformat() if (agent.last_activity_at or agent.updated_at) else now,
        tags=agent.tags or [],
        notes=agent.notes or "",
        purpose=agent.purpose,
        parent_agent_id=agent.parent_agent_id,
        spawn_reason=agent.spawn_reason,
        health_status=agent.health_status or "unknown",
        api_key=agent.metadata.get("api_key", ""),
        agent_uuid=agent.metadata.get("agent_uuid"),
        public_agent_id=agent.metadata.get("public_agent_id"),
        label=agent.metadata.get("label"),
        auto_label=agent.metadata.get("auto_label"),
        structured_id=agent.metadata.get("structured_id"),
        preferences=agent.metadata.get("preferences", {}),
        active_session_key=agent.metadata.get("active_session_key"),
        session_bound_at=agent.metadata.get("session_bound_at"),
        thread_id=agent.metadata.get("thread_id", None),
        node_index=agent.metadata.get("node_index", 1),
        dialectic_conditions=agent.metadata.get("dialectic_conditions", []),
        lifecycle_events=agent.metadata.get("lifecycle_events", [])[-AgentMetadata.MAX_LIFECYCLE_EVENTS:],
        recent_update_timestamps=agent.metadata.get("recent_update_timestamps", []),
        recent_decisions=agent.metadata.get("recent_decisions", []),
        total_updates=agent.metadata.get("total_updates", 0),
        # Runtime state fields — see agent_storage.persist_runtime_state().
        # Without these, the in-memory mutations in lifecycle/operations.py
        # are clobbered on every force-reload (Watcher P011).
        paused_at=agent.metadata.get("paused_at"),
        last_response_at=agent.metadata.get("last_response_at"),
        response_completed=agent.metadata.get("response_completed", False),
        recovery_attempt_at=agent.metadata.get("recovery_attempt_at"),
        loop_detected_at=agent.metadata.get("loop_detected_at"),
        loop_cooldown_until=agent.metadata.get("loop_cooldown_until"),
    )
    _trim_detector_window(meta)
    return meta


async def load_agent_lifecycle_from_postgres(agent_id: str) -> Optional[AgentMetadata]:
    """Read detached lifecycle metadata without hydrating live process state.

    The shared-memory pause gate needs durable status and pause details, not
    display labels, trust tier, or a replacement of the live agent profile.
    Registry errors propagate so that gate can refuse a write.
    """
    from src import agent_storage

    agent = await agent_storage.get_agent(agent_id)
    if agent is None or agent.status == "deleted":
        return None
    return _metadata_from_agent_record(agent, datetime.now(timezone.utc).isoformat())


async def load_agent_metadata_from_postgres(agent_id: str) -> Optional[AgentMetadata]:
    """Read one agent's metadata from PostgreSQL, or None if it is not registered.

    ``agent_metadata`` is a cache of the registry, not the registry. An agent
    can be registered and absent from it while the bulk load has not finished
    (the first moments after a server start). A caller about to act on "not registered" asks here
    first. One indexed read on ``core.identities`` plus the latest state row,
    then the same label, profile and trust-tier steps the bulk loader applies.

    Does not write the cache; the caller decides where the entry goes. A
    ``deleted`` identity is reported as not registered, matching the bulk
    loader. Database errors propagate so the caller can fail closed.
    """
    from src import agent_storage

    agent = await agent_storage.get_agent(agent_id)
    if agent is None or agent.status == "deleted":
        return None
    meta = _metadata_from_agent_record(agent, datetime.now(timezone.utc).isoformat())
    # The display label's home is core.agents; the bulk loader merges it over
    # the copy in identity metadata (agent_storage.list_agents), so do the same.
    try:
        from src.db import get_db
        label = await get_db().get_agent_label(agent_id)
        if label:
            meta.label = label
    except Exception as e:
        logger.debug(f"Label read skipped for {agent_id[:8]}...: {e}")
    try:
        if agent.metadata and "profile" in agent.metadata:
            from src.agent_profile import hydrate_profile
            hydrate_profile(agent_id, agent.metadata["profile"])
    except Exception as e:
        logger.debug(f"Profile hydration skipped for {agent_id[:8]}...: {e}")
    try:
        if agent.metadata and "trajectory_current" in agent.metadata:
            from src.identity.trust_tier_routing import resolve_trust_tier
            tier_info = await resolve_trust_tier(
                agent_id,
                agent.metadata,
                prefetched_tags=meta.tags,
                prefetched_label=meta.label,
            )
            if tier_info:
                meta.trust_tier = tier_info.get("name", "unknown")
                meta.trust_tier_num = tier_info.get("tier", 0)
    except Exception as e:
        logger.debug(f"Trust tier load skipped for {agent_id[:8]}...: {e}")
    observe_metadata_fill(agent_id, meta)
    return meta


async def _load_metadata_from_postgres_async() -> dict:
    """
    Load agent metadata from PostgreSQL into AgentMetadata dict.

    Cold-start path: shaped to avoid per-agent awaits. With ~3000 agents
    the prior per-agent provisional-lineage fetch + per-agent
    `metadata_cache.set` produced a ~17s first-call tax on observe (see
 `` v0.2 RESOLUTION). Now:
    bulk PG reads up front (list_agents, get_identities_batch,
    get_provisional_lineage_set), per-agent computation is sync
    (compute_trust_tier with prefetched_provisional), and redis
    hydration is fire-and-forget after the in-memory dict is ready.
    """
    from src import agent_storage

    # Page until a short page: the registry has no row ceiling, and a single
    # capped read silently dropped the oldest identities once it grew past the
    # cap (#3246). Deleted rows are requested and filtered here rather than in
    # list_agents, so a page's length is the number of rows PostgreSQL
    # returned and "short" reliably means "last". Offset paging over
    # created_at DESC can repeat a row if an identity is minted mid-load; the
    # dict below is keyed by agent_id, so a repeat is harmless.
    agents = []
    offset = 0
    while True:
        page = await agent_storage.list_agents(
            limit=_LOAD_PAGE_SIZE,
            offset=offset,
            include_archived=True,
            include_deleted=True,
            # This is the cold-start loader for the in-memory agent_metadata
            # cache, which backs operator audit / orphan classification
            # (lifecycle/operations.py) and onboarding-bug visibility. It MUST
            # see every onboarded identity, including never-participated ones —
            # filtering them here would silently hide the orphan population the
            # operator tools exist to surface. The participated-only default is
            # applied at user/dashboard-facing listing surfaces, not here.
            include_unparticipated=True,
        )
        agents.extend(a for a in page if a.status != "deleted")
        if len(page) < _LOAD_PAGE_SIZE:
            break
        offset += _LOAD_PAGE_SIZE

    result = {}
    now = datetime.now(timezone.utc).isoformat()

    for agent in agents:
        meta = _metadata_from_agent_record(agent, now)
        # Use the registry row time to order archival writes. last_update
        # can refer to the last check-in instead. Keep this out of to_dict().
        meta._registry_updated_at = agent.updated_at
        result[agent.agent_id] = meta

    agent_ids = list(result.keys())

    # Single batch identity read shared by profile hydration + trust-tier
    # resolution. Replaces two get_identities_batch calls and removes the
    # per-agent provisional fetchrow that was the dominant cold-start cost.
    identities: dict = {}
    provisional_set: set = set()
    try:
        from src.db import get_db
        db = get_db()
        identities = await db.get_identities_batch(agent_ids) or {}
        if not isinstance(identities, dict):
            logger.debug(
                "get_identities_batch expected dict, got %s",
                type(identities).__name__,
            )
            identities = {}
        provisional_set = await db.get_provisional_lineage_set(agent_ids)
    except Exception as e:
        logger.debug(f"Identity batch read skipped: {e}")

    # Profile hydration (sync in-memory writes once identities are fetched)
    try:
        from src.agent_profile import hydrate_profile
        hydrated = 0
        for aid, identity in identities.items():
            if identity and identity.metadata and "profile" in identity.metadata:
                hydrate_profile(aid, identity.metadata["profile"])
                hydrated += 1
        if hydrated:
            logger.debug(f"Hydrated {hydrated} agent profiles from PostgreSQL")
    except Exception as e:
        logger.debug(f"Agent profile hydration skipped: {e}")

    # Trust-tier resolution. With prefetched_provisional + prefetched_tags
    # the resolve_trust_tier hot path is sync (compute_trust_tier or
    # evaluate_substrate_earned), so the per-agent await yields one event
    # loop tick each — no I/O blocking the cold-start.
    try:
        from src.identity.trust_tier_routing import resolve_trust_tier
        for aid, identity in identities.items():
            if identity and identity.metadata and "trajectory_current" in identity.metadata:
                _meta = result.get(aid)
                tier_info = await resolve_trust_tier(
                    aid,
                    identity.metadata,
                    prefetched_tags=getattr(_meta, "tags", None) if _meta else None,
                    prefetched_label=getattr(_meta, "label", None) if _meta else None,
                    prefetched_provisional=(aid in provisional_set),
                )
                result[aid].trust_tier = tier_info.get("name", "unknown")
                result[aid].trust_tier_num = tier_info.get("tier", 0)
    except Exception as e:
        logger.debug(f"Batch trust tier load skipped: {e}")

    return result


async def cache_current_metadata(cache, registry, agent_id: str, meta: AgentMetadata) -> bool:
    """Fill Redis only while this record is current, including across the SET."""
    if registry.get(agent_id) is not meta or meta.status == "deleted":
        return False
    payload = meta.to_dict()
    try:
        written = await asyncio.wait_for(cache.set(agent_id, payload, ttl=300), timeout=1.0)
    finally:
        # A delayed SET can land after a transition's invalidation.
        stale = registry.get(agent_id) is not meta or any(
            getattr(meta, key) != value for key, value in payload.items()
        )
        if stale:
            await asyncio.wait_for(cache.invalidate(agent_id), timeout=1.0)
    return written and not stale


async def _hydrate_metadata_cache_async(snapshot: dict) -> None:
    """Fire-and-forget redis cache hydration after the in-memory dict is
    populated. Sequential `await metadata_cache.set` for ~3000 agents was
    the dominant cold-start cost; doing it after `_metadata_loaded=True`
    means observe handlers don't block on it. Errors are swallowed —
    redis is a cross-process optimization, not the source of truth.
    """
    try:
        from src.cache import get_metadata_cache
        metadata_cache = get_metadata_cache()
    except Exception:
        return
    if metadata_cache is None:
        return
    set_count = 0
    for agent_id, meta in snapshot.items():
        try:
            if await cache_current_metadata(metadata_cache, agent_metadata, agent_id, meta):
                set_count += 1
        except Exception as e:
            logger.debug(f"Failed to cache metadata for {agent_id[:8]}...: {e}")
    if set_count:
        logger.debug(f"Hydrated metadata cache for {set_count} agents (deferred)")


def _parse_metadata_dict(data: dict) -> dict:
    """
    Helper function to parse metadata dictionary and create AgentMetadata objects.
    Handles missing fields and validation.
    """
    from dataclasses import fields as dataclass_fields
    allowed_fields = {f.name for f in dataclass_fields(AgentMetadata)}

    parsed_metadata = {}
    for agent_id, meta in data.items():
        if not isinstance(meta, dict):
            logger.warning(f"Metadata for {agent_id} is not a dict (type: {type(meta).__name__}), skipping")
            continue

        meta = {k: v for k, v in meta.items() if k in allowed_fields}

        defaults = {
            "parent_agent_id": None,
            "spawn_reason": None,
            "thread_id": None,
            "node_index": 1,
            "recent_update_timestamps": None,
            "recent_decisions": None,
            "loop_detected_at": None,
            "loop_cooldown_until": None,
            "recovery_attempt_at": None,
            "last_response_at": None,
            "response_completed": False,
            "health_status": "unknown",
            "dialectic_conditions": None,
        }
        for key, default_value in defaults.items():
            if key not in meta:
                meta[key] = default_value

        try:
            parsed_metadata[agent_id] = AgentMetadata(**meta)
        except (TypeError, KeyError) as e:
            logger.warning(f"Could not create AgentMetadata for {agent_id}: {e}", exc_info=True)
            continue

    return parsed_metadata


def _acquire_metadata_read_lock(timeout: float = 2.0) -> tuple[int, bool]:
    """
    Helper function to acquire shared lock for metadata reads.

    Returns:
        Tuple of (lock_fd, lock_acquired)
    """
    metadata_lock_file = METADATA_FILE.parent / ".metadata.lock"
    lock_fd = os.open(str(metadata_lock_file), os.O_CREAT | os.O_RDWR)
    lock_acquired = False
    start_time = time.time()

    try:
        while time.time() - start_time < timeout:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                lock_acquired = True
                break
            except IOError:
                time.sleep(0.05)

        if not lock_acquired:
            logger.warning(f"Metadata lock timeout ({timeout}s) for read, reading without lock")
    except Exception:
        lock_acquired = False

    return lock_fd, lock_acquired


_Transition = tuple[str, str | None]
_Change = tuple[dict, _Transition]


@dataclass(frozen=True)
class _Lifecycle:
    """Value snapshot of the mutable fields a registry read can race."""

    status: str
    paused_at: str | None
    archived_at: str | None
    cooldown: tuple
    window: tuple
    last_event: object

    def rebase(self, previous: _Lifecycle, installed: _Lifecycle) -> _Lifecycle:
        """Only fields carried over from the live object can still be local changes."""
        status = (installed.status, installed.paused_at, installed.archived_at)
        if status == (previous.status, previous.paused_at, previous.archived_at):
            status = (self.status, self.paused_at, self.archived_at)
        return _Lifecycle(
            *status,
            self.cooldown if previous.cooldown == installed.cooldown else installed.cooldown,
            self.window if previous.window == installed.window else installed.window,
            self.last_event if previous.last_event == installed.last_event else installed.last_event,
        )

    @classmethod
    def capture(cls, meta: AgentMetadata) -> _Lifecycle:
        events = getattr(meta, "lifecycle_events", None)
        return cls(
            getattr(meta, "status", "active"), getattr(meta, "paused_at", None),
            getattr(meta, "archived_at", None),
            (
                getattr(meta, "loop_detected_at", None), getattr(meta, "loop_cooldown_until", None),
            ),
            (
                tuple(getattr(meta, "recent_update_timestamps", None) or ()),
                tuple(getattr(meta, "recent_decisions", None) or ()),
            ),
            events[-1] if events else None,
        )


@dataclass(frozen=True)
class CommittedUpdate:
    """The bounded detector window sent with one atomic count increment."""

    count: int
    timestamp: str
    timestamps: tuple[str, ...]
    decisions: tuple[str, ...]

    def apply(self, target: AgentMetadata) -> None:
        if target.total_updates >= self.count:
            return
        target.total_updates = self.count
        stamp = _time(self.timestamp)
        recent = target.recent_update_timestamps
        if not stamp or (recent and (_time(recent[-1]) or stamp) > stamp):
            return
        if (_time(target.last_update) or stamp) <= stamp:
            target.last_update = self.timestamp
        target.recent_update_timestamps = list(self.timestamps)
        target.recent_decisions = list(self.decisions)
        _trim_detector_window(target)

    def publish(self, agent_id: str, current: AgentMetadata) -> None:
        for refresh in list(_refresh_changes.values()):
            previous = refresh.updates.get(agent_id)
            if previous is None or previous.count < self.count:
                refresh.updates[agent_id] = self
        self.apply(current)


def cached_lifecycle(meta: AgentMetadata | None) -> tuple:
    """Snapshot the hold before awaiting a write, including its generation."""
    return (
        getattr(meta, "status", None), getattr(meta, "paused_at", None),
        getattr(meta, "last_response_at", None), getattr(meta, "archived_at", None),
    )


@dataclass(frozen=True)
class _StatusMirror:
    status: str
    at: datetime
    reactivated: bool = False
    observed: tuple | None = None

    def supersedes(self, loaded: AgentMetadata) -> bool:
        row_time = _time(getattr(loaded, "_registry_updated_at", None))
        if row_time is not None and self.at <= row_time:
            return False
        if self.reactivated:
            if loaded.status in ("paused", "waiting_input"):
                # Never infer release of an unfamiliar hold from row time alone.
                return cached_lifecycle(loaded) == self.observed
            return loaded.status in ("archived", "active")
        return self.status in ("archived", "deleted") or (
            self.status == "active" and loaded.status == "archived" and loaded.paused_at is None
        )


def _reactivate(meta: AgentMetadata) -> None:
    meta.status = "active"
    meta.paused_at = meta.archived_at = None
    meta.response_completed = False


@dataclass
class _Refresh:
    before: dict[str, _Lifecycle]
    updates: dict[str, CommittedUpdate] = field(default_factory=dict)
    transitions: dict[str, list[_Change]] = field(default_factory=dict)
    mirrored: dict[str, _StatusMirror] = field(default_factory=dict)
    # A committed release can precede even the first usable cache entry.
    # Index by the consumed generation so a different hold cannot be lifted.
    reconciled: dict[tuple[str, str], tuple[dict, list] | None] = field(default_factory=dict)
    superseded: bool = False


_refresh_changes: dict[object, _Refresh] = {}


def observe_metadata_fill(agent_id: str, meta: AgentMetadata) -> None:
    """An individual cache fill during a cold load is a baseline, not a mutation."""
    for refresh in list(_refresh_changes.values()):
        if agent_id not in refresh.before:
            mirror = refresh.mirrored.get(agent_id)
            if mirror and mirror.reactivated and mirror.supersedes(meta):
                _reactivate(meta)
            refresh.before[agent_id] = _Lifecycle.capture(meta)


def _time(value: str | datetime | None) -> datetime | None:
    try:
        return to_utc(value) if value else None
    except (TypeError, ValueError, OverflowError, OSError):
        return None  # Legacy events can lack a comparable timestamp.


def keep_recovery_attempt(target: AgentMetadata, attempt: str | None) -> None:
    """Recovery grace starts at the most recent attempt, independently of resume."""
    if attempt and attempt != getattr(target, "recovery_attempt_at", None):
        old, new = _time(getattr(target, "recovery_attempt_at", None)), _time(attempt)
        if new and (not old or new > old):
            target.recovery_attempt_at = attempt


def _predates_response(meta: AgentMetadata, changes: list[_Change]) -> bool:
    """Never supersede a recorded commit or a hold the transition did not consume."""
    event, (kind, token) = changes[-1]
    if event in meta.lifecycle_events:
        return False
    if kind == "pause":
        # Only a committed, strictly newer generation may displace a
        # different hold. Never replay a pause already followed by release.
        if meta.status not in ("active", "waiting_input", "paused"):
            return False
        stamp = _time(token)
        if meta.status == "paused" or meta.paused_at is not None:
            held = _time(meta.paused_at)
            return bool(stamp and held and stamp > held)
        if meta.lifecycle_events:
            latest = _event_time(meta.lifecycle_events[-1])
            return bool(stamp and latest and stamp > latest)
        return True
    if meta.status == "paused" or (meta.status == "active" and meta.paused_at is not None):
        return any(
            kind in ("resume_paused", "release_pause") and token == meta.paused_at
            for _, (kind, token) in changes
        )
    return meta.status in ("active", "waiting_input") and meta.paused_at is None


def _note_transition(agent_id: str, meta: AgentMetadata, change: _Change) -> None:
    observe_metadata_fill(agent_id, meta)
    for refresh in list(_refresh_changes.values()):
        refresh.transitions.setdefault(agent_id, []).append(change)


def accept_committed_pause(agent_id: str, meta: AgentMetadata, event: dict) -> bool:
    """Order a new circuit-breaker generation against completed and pending reads."""
    token = event["timestamp"]
    change = (event, ("pause", token))
    if meta.paused_at not in (None, token) and not _predates_response(meta, [change]):
        return False
    _note_transition(agent_id, meta, change)
    return True


def _clear_pause(meta: AgentMetadata) -> None:
    meta.status = "active"
    meta.paused_at = None
    meta.loop_detected_at = meta.loop_cooldown_until = None


def publish_dialectic_release(
    agent_id: str, original: AgentMetadata | None, token: str, event: dict, conditions: list,
) -> None:
    """Publish the locked condition tail even when the local cache missed the pause."""
    for refresh in list(_refresh_changes.values()):
        refresh.reconciled[agent_id, token] = (event, conditions)

    current = agent_metadata.get(agent_id, original)
    if current is None or current.status not in ("active", "paused"):
        return
    # A successful token CAS can repair a legacy tokenless paused cache.
    # A different non-empty token can belong to a later generation.
    if current.paused_at and current.paused_at != token:
        return
    if event in (getattr(current, "lifecycle_events", None) or []):
        return
    current.dialectic_conditions = conditions
    if original is not None and original is not current and original.paused_at == token:
        original.dialectic_conditions = conditions
    publish_pause_release(agent_id, current, token, event)


def publish_pause_release(
    agent_id: str, meta: AgentMetadata, token: str | None, event: dict | None,
    *, status_mirrored: bool = False,
) -> bool:
    """Publish the committed event only to the generation the caller released."""
    current = agent_metadata.get(agent_id, meta)
    # A status mirror or a split durable row can show active with the
    # consumed token still attached. Match the token before clearing it.
    releasing = current.status == "paused" or (
        current.status == "active" and (status_mirrored or token is not None)
    )
    if current is not meta and (not releasing or current.paused_at != token):
        return current.status == "active" and current.paused_at is None
    if event is None:
        # TTL reconciliation observed an already-active identity. Drop only
        # that stale token without inventing a new expiry event or audit.
        if token:
            for refresh in list(_refresh_changes.values()):
                refresh.reconciled.setdefault((agent_id, token), None)
        _clear_pause(current)
        return True
    _note_transition(agent_id, current, (event, ("release_pause", token)))
    _clear_pause(current)
    if event["event"] == "safety_net_resumed":
        current.recent_update_timestamps = []
        current.recent_decisions = []
    elif event["event"] == "resumed" and current is not meta:
        current.dialectic_conditions = meta.dialectic_conditions
    if status_mirrored and event in (getattr(current, "lifecycle_events", None) or []):
        return True
    extra = {"pause_token": token} if "pause_token" in event else {}
    current.add_lifecycle_event(
        event["event"], event["reason"], timestamp=event["timestamp"], **extra,
    )
    return True


def response_cache_target(
    agent_id: str, original: AgentMetadata, event: dict, transition: _Transition,
    *, observed: tuple | None = None,
) -> AgentMetadata | None:
    """Only accepted publications enter the ordered history of in-flight reads."""
    if observed is not None and cached_lifecycle(original) != observed:
        return None
    change = (event, transition)
    current = agent_metadata.get(agent_id, original)
    if current is not original:
        keep_recovery_attempt(current, getattr(original, "recovery_attempt_at", None))
        if not _predates_response(current, [change]):
            return None
    _note_transition(agent_id, current, change)
    return current


def _after(events: list[dict], marker: dict | None) -> list[dict]:
    """A bounded log can roll over. Match the exact event, including its timestamp."""
    for i in range(len(events) - 1, -1, -1):
        if events[i] == marker:
            return events[i + 1:]
    return events


def _merge_lifecycle(
    loaded: AgentMetadata, live: AgentMetadata, before: _Lifecycle, changes: list[_Change],
    *, mirrored: _StatusMirror | None = None,
) -> None:
    keep_recovery_attempt(loaded, getattr(live, "recovery_attempt_at", None))
    now = _Lifecycle.capture(live)
    incidents = getattr(live, "loop_incidents", None)
    if not changes and now == before and not mirrored and not (incidents and now.cooldown[1]):
        return

    # PostgreSQL may already include a prefix of the commits. A later durable
    # resume takes precedence over earlier local holds and detector updates.
    pending = changes
    marker = before.last_event
    for i in range(len(changes) - 1, -1, -1):
        if changes[i][0] in loaded.lifecycle_events:
            marker = changes[i][0]
            pending = changes[i + 1:]
            break
    # Archive and delete writes have no response event. Only use a
    # confirmed mirror, never an optimistic status edit, to lift an archive.
    mirrored_after_read = (
        mirrored is not None and mirrored.supersedes(loaded)
        and (mirrored.status == now.status or (
            mirrored.status == "active" and now.status in ("waiting_input", "paused")
        ))
    )
    if not mirrored_after_read:
        if pending and not _predates_response(loaded, pending):
            return
        if not pending and (loaded.status not in ("active", "waiting_input") or loaded.paused_at is not None):
            return

    durable = _after(loaded.lifecycle_events, marker)
    cutoff = _event_time(durable[-1]) if durable else None
    local = _after(live.lifecycle_events, marker)
    if not pending and durable:
        # A shared event establishes ordering without relying on wall clocks.
        for event in reversed(durable):
            if event in local:
                local = _after(local, event)
                break
        # Without a comparable durable timestamp there is no evidence that
        # an unmatched local event postdates the registry page. Committed
        # status mirrors are independently ordered by the registry row.
        if cutoff is None:
            if mirrored_after_read:
                loaded.status = live.status
                loaded.paused_at = live.paused_at
                loaded.archived_at = live.archived_at
            return
        local = [e for e in local if (_event_time(e) or cutoff) > cutoff]

    # Order each field by its own evidence. A newer informational event
    # (e.g. stuck_detected) says nothing about the age of a pause or cooldown.
    status_changed = (now.status, now.paused_at, now.archived_at) != (
        before.status, before.paused_at, before.archived_at,
    )
    hold = _time({"paused": now.paused_at, "archived": now.archived_at}.get(now.status))
    newer_hold = hold and cutoff and hold > cutoff
    # Deletion records its time on the event alone.
    deleted = now.status == "deleted" and any(isinstance(e, dict) and e.get("event") == "deleted" for e in local)
    if pending or mirrored_after_read or (status_changed and (not durable or newer_hold or deleted)):
        loaded.status = live.status
        loaded.paused_at = live.paused_at
        loaded.archived_at = live.archived_at
        if any(kind not in ("release_pause", "pause") for _, (kind, _) in pending):
            loaded.response_completed = live.response_completed
        if any(kind == "release_pause" and event["event"] == "resumed"
               for event, (kind, _) in pending):
            loaded.dialectic_conditions = live.dialectic_conditions

    reset = any(
        kind not in ("complete", "release_pause", "pause") or _resets_detector(event)
        for event, (kind, _) in pending
    )
    # Accepted check-ins and refused admissions are independent. A refusal
    # records its incident only in this process, never in the registry page.
    timestamps, decisions = now.window
    updates = getattr(loaded, "recent_update_timestamps", None)
    latest = _time(updates[-1]) if updates else None
    if reset or now.window != before.window:
        local_update = _time(timestamps[-1]) if timestamps else None
        if reset or (not durable and not latest) or (
            local_update and all(not t or local_update > t for t in (cutoff, latest))
        ):
            loaded.recent_update_timestamps = list(timestamps)
            loaded.recent_decisions = list(decisions)

    detected, cooldown = now.cooldown
    if reset or any(kind == "release_pause" for _, (kind, _) in pending):
        loaded.loop_detected_at, loaded.loop_cooldown_until = detected, cooldown
    elif cooldown and (incidents or now.cooldown != before.cooldown):
        at = _time(incidents[-1].get("detected_at")) if incidents else _time(detected)
        prior = _time(getattr(loaded, "loop_detected_at", None))
        if (not durable and not latest and not prior) or (
            at and all(not t or at > t for t in (cutoff, latest, prior))
        ):
            loaded.loop_detected_at, loaded.loop_cooldown_until = detected, cooldown
    if incidents and cooldown and loaded.loop_cooldown_until == cooldown:
        loaded.loop_incidents = list(incidents)

    for event, target in pending:
        if target[0] == "complete":
            loaded.last_response_at = event["timestamp"]
        if event not in local:
            loaded.lifecycle_events.append(event)
    for event in local:
        if event not in loaded.lifecycle_events:
            loaded.lifecycle_events.append(event)
    loaded.lifecycle_events = loaded.lifecycle_events[-AgentMetadata.MAX_LIFECYCLE_EVENTS:]
    _trim_detector_window(loaded)


async def load_metadata_async(force: bool = False) -> None:
    """
    Async version of load_metadata() for use in async contexts.

    Directly calls the async PostgreSQL loader without sync wrappers.
    Set force=True to reload from DB even if already loaded.
    """
    # Fast path: already loaded (unless forced)
    if _model._metadata_loaded and not force:
        return

    try:
        refresh = _Refresh({key: _Lifecycle.capture(meta) for key, meta in list(agent_metadata.items())})
        cached_before = set(refresh.before)
        token = object()
        older = tuple(_refresh_changes)
        _refresh_changes[token] = refresh
        try:
            result = await _load_metadata_from_postgres_async()
        finally:
            del _refresh_changes[token]
        # A later read already published an entire generation, including
        # response flags and timestamps. Do not splice it into an older page.
        if refresh.superseded:
            return
        # Merge once, before publishing to both the process and Redis.
        for agent_id, mirror in refresh.mirrored.items():
            # A committed write can precede even the first cache entry.
            loaded = result.get(agent_id)
            if loaded is None or not mirror.supersedes(loaded):
                continue
            if mirror.reactivated:
                _reactivate(loaded)
            elif agent_id not in agent_metadata:
                loaded.status = mirror.status
                if loaded.status == "active":
                    loaded.archived_at = None
        # Apply an exact-token repair before merging changes that followed it.
        for (agent_id, consumed), release in refresh.reconciled.items():
            loaded = result.get(agent_id)
            if not loaded or loaded.status not in ("active", "paused"):
                continue
            if release is None:
                if loaded.paused_at == consumed:
                    _clear_pause(loaded)
                continue
            # Both caches can predate the pause. Apply the entire release
            # once, preserving a later hold or post-release cooldown.
            event, conditions = release
            missed_pause = loaded.status == "active" and loaded.paused_at is None
            if event in loaded.lifecycle_events or (not missed_pause and loaded.paused_at != consumed):
                continue
            _clear_pause(loaded)
            loaded.dialectic_conditions = conditions
            # Hydration must not broadcast a second lifecycle event.
            loaded.lifecycle_events.append(event)
            loaded.lifecycle_events = loaded.lifecycle_events[-AgentMetadata.MAX_LIFECYCLE_EVENTS:]
        for agent_id, before in list(refresh.before.items()):
            live, loaded = agent_metadata.get(agent_id), result.get(agent_id)
            if live is not None and loaded is not None:
                _merge_lifecycle(
                    loaded, live, before, refresh.transitions.get(agent_id, []),
                    mirrored=refresh.mirrored.get(agent_id),
                )
        for agent_id, update in refresh.updates.items():
            if agent_id in result:
                update.apply(result[agent_id])
        # An entry that appeared while the read was in flight and is absent
        # from its result is newer than the snapshot: an identity minted
        # meanwhile, or one a check-in read individually on a cache miss.
        # Dropping it would make a registered agent look unregistered until
        # the next load. Entries cached before the read and absent from the
        # result are still dropped, which is how a deletion leaves the cache.
        added_during_load = {
            agent_id: meta
            # list(): other threads insert into the cache (get_or_create_metadata
            # runs in an executor), and iterating the live dict could raise.
            for agent_id, meta in list(agent_metadata.items())
            if agent_id not in cached_before and agent_id not in result
        }
        for other_id, other in list(_refresh_changes.items()):
            if other_id in older:
                other.superseded = True
                continue
            # A registry fill is not a local transition for a later read.
            for key, meta in result.items():
                previous = agent_metadata.get(key)
                baseline = other.before.get(key)
                installed = _Lifecycle.capture(meta)
                other.before[key] = (
                    baseline.rebase(_Lifecycle.capture(previous), installed)
                    if previous is not None and baseline is not None else installed
                )
        # CRITICAL: Use .clear()/.update() to preserve the dict reference
        # across all modules that imported agent_metadata. No await separates
        # the three calls, so no reader sees a partial cache.
        agent_metadata.clear()
        agent_metadata.update(result)
        agent_metadata.update(added_during_load)
        _metadata_cache_state["last_load_time"] = time.time()
        _metadata_cache_state["dirty"] = False
        _model._metadata_loaded = True
        _metadata_loaded_event.set()
        logger.debug(f"Loaded {len(agent_metadata)} agents from PostgreSQL (async)")
        # Redis cache hydration is fire-and-forget — happens after the
        # in-memory dict is ready and the loaded event is set, so cold-
        # start observe calls don't block on it. Snapshot the dict so
        # later mutations don't race the hydration loop.
        try:
            _track_background_task(
                asyncio.create_task(_hydrate_metadata_cache_async(dict(result)))
            )
        except RuntimeError:
            pass
    except Exception as e:
        logger.error(f"Could not load metadata from PostgreSQL: {e}", exc_info=True)
        _metadata_loaded_event.set()
        raise
    finally:
        _model._metadata_loading = False


def ensure_metadata_loaded() -> None:
    """
    Ensure metadata is loaded (lazy load if needed).

    When invoked on a running asyncio event loop thread, schedules async load
    without blocking the event loop (calling ``_metadata_loaded_event.wait()``
    on the event loop thread would deadlock the very loop scheduled to run
    ``load_metadata_async()`` for the full timeout). Off the event loop, waits
    up to 5s for an in-flight async load to complete.
    """
    if _model._metadata_loaded:
        return

    try:
        running_loop = asyncio.get_running_loop()
        on_event_loop = True
    except RuntimeError:
        running_loop = None
        on_event_loop = False

    with _metadata_loading_lock:
        if _model._metadata_loaded:
            return

        if not _model._metadata_loading:
            if running_loop is not None:
                _model._metadata_loading = True
                _metadata_loaded_event.clear()
                asyncio.run_coroutine_threadsafe(load_metadata_async(), running_loop)
                logger.info("Scheduled async metadata load from ensure_metadata_loaded()")
            else:
                logger.warning(
                    "No running event loop for metadata load — metadata will be empty until async load completes"
                )
                return

    if on_event_loop:
        return

    if not _model._metadata_loaded:
        if _metadata_loaded_event.wait(timeout=5.0):
            logger.debug("ensure_metadata_loaded: async load completed")
        else:
            logger.warning("ensure_metadata_loaded: timed out waiting for async metadata load (5s)")
            _model._metadata_loading = False


def load_metadata() -> None:
    """
    Load agent metadata from storage with caching.

    PostgreSQL is the single source of truth.
    WARNING: PostgreSQL backend requires async loading. This sync version
    uses in-memory cache if available; use load_metadata_async() in async functions.
    """
    if agent_metadata:
        logger.debug(f"Using in-memory metadata cache ({len(agent_metadata)} agents)")
        return
    raise RuntimeError("PostgreSQL backend requires async load_metadata_async(). Sync load_metadata() is not supported.")


def get_or_create_metadata(
    agent_id: str,
    *,
    emit_lifecycle_created: bool = False,
    **kwargs,
) -> AgentMetadata:
    """
    Get metadata for agent, creating if needed.

    In-memory cache helper only — PostgreSQL persistence is the caller's
    responsibility (via agent_storage). Do not add DB writes here; callers
    like onboard/register_agent write to PG first and then populate this
    cache.

    Args:
        agent_id: Agent identifier (human-readable label, can be renamed)
        **kwargs: Optional fields to set on creation (e.g., purpose, notes, tags)
    """
    ensure_metadata_loaded()

    if agent_id not in agent_metadata:
        from src.agent_identity_auth import generate_api_key
        now = datetime.now(timezone.utc).isoformat()
        api_key = generate_api_key()
        import uuid
        import re
        UUID4_PATTERN = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$', re.I)
        if UUID4_PATTERN.match(agent_id):
            agent_uuid = agent_id
        else:
            agent_uuid = str(uuid.uuid4())
        metadata = AgentMetadata(
            agent_id=agent_id,
            status="active",
            created_at=now,
            last_update=now,
            api_key=api_key,
            agent_uuid=agent_uuid
        )

        if agent_id == "default_agent":
            metadata.tags.append("pioneer")
            metadata.notes = "First agent - pioneer of the governance system"

        for key, value in kwargs.items():
            if hasattr(metadata, key) and value is not None:
                setattr(metadata, key, value)

        if emit_lifecycle_created:
            metadata.add_lifecycle_event("created")

        observe_metadata_fill(agent_id, metadata)
        agent_metadata[agent_id] = metadata

        if emit_lifecycle_created:
            logger.info(f"Created new agent metadata '{agent_id}'")
        else:
            logger.debug(f"Hydrated in-memory metadata for '{agent_id}'")
    return agent_metadata[agent_id]


# Alias for cleaner naming (backward compatible)
register_agent = get_or_create_metadata


def register_minted_agent_in_dict(
    agent_uuid: str,
    *,
    status: str = "active",
    label: str | None = None,
    public_agent_id: str | None = None,
    structured_id: str | None = None,
    parent_agent_id: str | None = None,
    spawn_reason: str | None = None,
    thread_id: str | None = None,
    node_index: int = 1,
    api_key: str = "",
    auto_label: str | None = None,
) -> bool:
    """Hydrate `agent_metadata` immediately after a fresh `core.identities` mint.

    S21-b §1: closes the H14 axiom-#3 gap where freshly-minted identities
    were invisible to `require_registered_agent` until the next bulk reload.
    Any path that performs `db.upsert_identity` for a new UUID should call
    this so the auth check sees the row in the same request that created it.

    Returns True if a new entry was added, False if the UUID was already
    present (no overwrite — `_load_metadata_from_postgres_async` and
    label-update paths own existing entries).

    Keying note: pass whatever string was used as the `agent_id` in the
    preceding `db.upsert_agent` / `db.upsert_identity` call — that string
    becomes the `core.agents.id` PK and is what `_load_metadata_from_postgres_async`
    will key the dict by. Most call sites pass a UUID; the phases.py
    self-healing path may pass a label. Consistency is per-callsite, not
    enforced here.
    """
    if agent_uuid in agent_metadata:
        # Existing entry — typically from an auto-mint path that ran with
        # thread_id=None default. Backfill thread_id / node_index when this
        # call has them and the existing entry doesn't, otherwise the
        # in-memory cache stays desynced from PG and `process_agent_update`
        # will mint a fresh thread_id (see #424). Strict fill-only — never
        # overwrites a non-None value.
        existing = agent_metadata[agent_uuid]
        backfilled = False
        if thread_id is not None and getattr(existing, "thread_id", None) is None:
            existing.thread_id = thread_id
            backfilled = True
        if node_index is not None and not getattr(existing, "node_index", None):
            existing.node_index = node_index
            backfilled = True
        if auto_label is not None and getattr(existing, "auto_label", None) is None:
            existing.auto_label = auto_label
            backfilled = True
        if backfilled:
            logger.debug(
                f"Backfilled thread_id/node_index on existing dict entry for "
                f"{agent_uuid[:8]}... (was registered by an earlier path "
                f"without thread context)"
            )
        return False
    now = datetime.now(timezone.utc).isoformat()
    agent_metadata[agent_uuid] = AgentMetadata(
        agent_id=public_agent_id or label or agent_uuid,
        status=status,
        created_at=now,
        last_update=now,
        label=label,
        auto_label=auto_label,
        public_agent_id=public_agent_id,
        structured_id=structured_id,
        agent_uuid=agent_uuid,
        parent_agent_id=parent_agent_id,
        spawn_reason=spawn_reason,
        thread_id=thread_id,
        node_index=node_index,
        api_key=api_key,
    )
    observe_metadata_fill(agent_uuid, agent_metadata[agent_uuid])
    return True


def mirror_status_to_dict(
    agent_uuid: str, status: str, *, reactivated: bool = False, observed: tuple | None = None,
) -> bool:
    """Mirror a `core.identities.status` write into the in-memory dict.

    S21-b §3: `db.update_identity_status` writes only PG. Without this
    mirror, the in-memory copy stays at the prior status and
    `require_registered_agent` returns stale-positive (live verification
    observed 67 active/archived inversions).

    Returns True if the in-memory entry was updated, False if the UUID
    is not currently in the dict. In-flight reads still see the write.
    """
    now = datetime.now(timezone.utc)
    # The refresh may have started after an optimistic in-memory status
    # edit. The committed write, not that baseline, proves reactivation.
    meta = agent_metadata.get(agent_uuid)
    if observed is None:
        observed = cached_lifecycle(meta)
    mirror = _StatusMirror(status, now, reactivated, observed)
    if status in ("archived", "deleted", "active"):
        for refresh in list(_refresh_changes.values()):
            refresh.mirrored[agent_uuid] = mirror
    if meta is None:
        return False
    if reactivated:
        if not mirror.supersedes(meta):
            return False
        _reactivate(meta)
    else:
        meta.status = status
        if status == "active":
            meta.archived_at = None
    meta.last_update = now.isoformat()
    return True
