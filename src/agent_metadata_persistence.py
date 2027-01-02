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
from copy import copy
from dataclasses import dataclass, replace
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


def _latest_detector_reset(meta: AgentMetadata) -> datetime | None:
    events = getattr(meta, "lifecycle_events", None) or ()
    return max((at for event in events if _resets_detector(event) and (at := _event_time(event))), default=None)


def _trim_detector_window(meta: AgentMetadata) -> None:
    """Apply one reset boundary to stored, refreshed and newly committed windows."""
    timestamps = getattr(meta, "recent_update_timestamps", None)
    if not timestamps:
        return
    reset = _latest_detector_reset(meta)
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
        api_key_hash=getattr(agent, "api_key_hash", "") or "",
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
        archived_at=(agent.disabled_at.isoformat() if agent.status == "archived"
                     and getattr(agent, "disabled_at", None) else None),
        paused_at=agent.metadata.get("paused_at"),
        last_response_at=agent.metadata.get("last_response_at"),
        response_completed=agent.metadata.get("response_completed", False),
        recovery_attempt_at=agent.metadata.get("recovery_attempt_at"),
        loop_detected_at=agent.metadata.get("loop_detected_at"),
        loop_cooldown_until=agent.metadata.get("loop_cooldown_until"),
    )
    # Both loaders read this in the same SELECT as status and metadata.
    # Keep ordering evidence outside public AgentMetadata serialization.
    meta._registry_version = getattr(agent, "registry_version", 0)
    meta._loop_clear_id = agent.metadata.get("loop_clear_id")
    _trim_detector_window(meta)
    return meta


async def load_agent_lifecycle_from_postgres(agent_id: str) -> Optional[AgentMetadata]:
    """Read detached lifecycle metadata without hydrating live process state.

    The shared-memory pause gate needs durable status and pause details, not
    display labels, trust tier, or a replacement of the live agent profile.
    Registry errors propagate so that gate can refuse a write.
    """
    from src import agent_storage

    started = generation(agent_id)
    agent = await agent_storage.get_agent(agent_id)
    if agent is None:
        return None
    if agent.status == "deleted" and generation(agent_id) == started:
        evict(agent_id, deletion=True)
        return None
    return _metadata_from_agent_record(agent, datetime.now(timezone.utc).isoformat())


async def _read_agent_metadata(agent_id: str) -> Optional[AgentMetadata]:
    """Read one agent's metadata from PostgreSQL, or None if it is not registered.

    ``agent_metadata`` is a cache of the registry, not the registry. An agent
    can be registered and absent from it while the bulk load has not finished
    (the first moments after a server start). A caller about to act on "not registered" asks here
    first. One indexed read on ``core.identities`` plus the latest state row,
    then the same label, profile and trust-tier steps the bulk loader applies.

    Deleted rows carry their version to the installer. Database errors propagate.
    """
    from src import agent_storage

    agent = await agent_storage.get_agent(agent_id)
    if agent is None:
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
    return meta


async def _load_metadata_from_postgres_async() -> dict:
    """
    Load agent metadata from PostgreSQL into AgentMetadata dict.

    Fetch the profile and trust inputs in batches, including on cold start.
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
        agents.extend(page)
        if len(page) < _LOAD_PAGE_SIZE:
            break
        offset += _LOAD_PAGE_SIZE

    result = {}
    now = datetime.now(timezone.utc).isoformat()

    for agent in agents:
        meta = _metadata_from_agent_record(agent, now)
        result[agent.agent_id] = meta

    agent_ids = [key for key, meta in result.items() if meta.status != "deleted"]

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


def _positive_version(version: object) -> int:
    """Zero denotes an occupied slot without usable ordering evidence."""
    return version if type(version) is int and version > 0 else 0


def _registry_version(meta: AgentMetadata | None) -> int | None:
    """Reserve None exclusively for a cold slot."""
    return None if meta is None else _positive_version(getattr(meta, "_registry_version", None))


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

    def publish(self, agent_id: str, started: int) -> None:
        unchanged = started == generation(agent_id)
        mark_registry_change(agent_id)
        current = agent_metadata.get(agent_id)
        if unchanged and current is not None:
            self.apply(current)


# These clocks belong to the process, never to a disposable metadata object.
_generations: dict[str, int] = {}
_tombstones: dict[str, int] = {}


def generation(key: str) -> int:
    return _generations.get(key, 0)


def deleted(key: str) -> bool:
    return key in _tombstones


def mark_registry_change(key: str) -> None:
    _generations[key] = generation(key) + 1


@dataclass(frozen=True)
class LocalHold:
    pause: str | None = None
    cooldown: str | None = None
    attempt: str | None = None


_holds: dict[str, LocalHold] = {}


def local_hold(key: str) -> LocalHold:
    return _holds.get(key, LocalHold())


def hold_pause(key: str, token: str) -> None:
    mark_registry_change(key)
    _holds[key] = replace(local_hold(key), pause=token)


def hold_cooldown(key: str, until: str | None) -> None:
    _holds[key] = replace(local_hold(key), cooldown=until)


def record_attempt(key: str, stamp: str) -> None:
    current = local_hold(key)
    if not current.attempt or stamp > current.attempt:
        _holds[key] = replace(current, attempt=stamp)


def effective_metadata(key: str, meta: AgentMetadata | None) -> AgentMetadata | None:
    """Overlay local admission state without writing it into a registry row."""
    hold = _holds.get(key)
    if not hold or meta is None:
        return meta
    view = copy(meta)
    if hold.pause and meta.status in ("active", "waiting_input"):
        view.status, view.paused_at = "paused", hold.pause
        view._local_pause = True
    if hold.cooldown and (not getattr(meta, "loop_cooldown_until", None) or hold.cooldown > meta.loop_cooldown_until):
        view.loop_cooldown_until = hold.cooldown
    keep_recovery_attempt(view, hold.attempt)
    return view


def evict(key: str, *, deletion: bool = False, release: LocalHold | None = None) -> None:
    """Invalidate even an empty slot. A delayed release cannot clear a later hold."""
    mark_registry_change(key)
    agent_metadata.pop(key, None)
    if deletion:
        _tombstones[key] = generation(key)
    if release is not None and _holds.get(key) is release:
        _holds.pop(key, None)


def _install(key: str, row: AgentMetadata, started: int, cache: dict) -> None:
    # No await between checking both clocks and installing or evicting.
    if deleted(key) or generation(key) != started:
        return
    if (_registry_version(row) or 0) < (_registry_version(cache.get(key)) or 0):
        return
    if row.status == "deleted":
        evict(key, deletion=True)
        cache.pop(key, None)
        return
    cache[key] = row
    if row.status == "paused" and getattr(row, "paused_at", None) and local_hold(key).pause:
        _holds[key] = replace(_holds[key], pause=None)


async def fill_registry(key: str, *, force: bool = False, cache=None) -> AgentMetadata | None:
    cache = agent_metadata if cache is None else cache
    if deleted(key):
        return None
    if not force and (current := cache.get(key)) is not None:
        return current
    # A committed write can empty the slot during a read. Retry once against
    # the new generation. Persistent churn is a lookup failure, not absence.
    for _ in range(2):
        started = generation(key)
        row = await _read_agent_metadata(key)
        if deleted(key):
            return None
        if started != generation(key):
            if key in cache:
                return cache[key]
            continue
        if row is not None:
            _install(key, row, started, cache)
        elif force and key in cache:
            evict(key, deletion=True)
            cache.pop(key, None)
        return cache.get(key)
    raise RuntimeError("Agent registry changed repeatedly during lookup")


async def load_agent_metadata_from_postgres(agent_id: str) -> AgentMetadata | None:
    return await fill_registry(agent_id, force=True)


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


async def read_metadata(key: str, *, cache=None) -> AgentMetadata | None:
    """Read a lifecycle view. Missing identities return None, failed reads raise."""
    return effective_metadata(key, await fill_registry(key, cache=cache))


async def registry_snapshot(cache: dict, *, omitted: set[str] | None = None) -> dict[str, AgentMetadata]:
    """Refill invalidated identities, then overlay holds in one synchronous pass."""
    pending = _generations.keys() - cache.keys() - _tombstones.keys()
    failed = set()
    if pending:
        # Leave pool capacity for check-ins during large archive sweeps.
        slots = asyncio.Semaphore(8)

        async def refill(key):
            async with slots:
                try:
                    await fill_registry(key, cache=cache)
                except Exception as exc:
                    failed.add(key)
                    logger.warning("Skipping unavailable registry row %s: %s", key[:8], type(exc).__name__)

        await asyncio.gather(*(refill(key) for key in pending))
    if omitted is not None:
        omitted.update(failed)
    return {
        key: effective_metadata(key, meta) for key, meta in cache.items()
        if key not in failed and not deleted(key)
    }


async def load_metadata_async(force: bool = False) -> None:
    """Merge each row independently, including explicit soft-delete records.

    A missing key in offset-paged results is not proof of deletion.
    """
    if _model._metadata_loaded and not force:
        return
    try:
        started = _generations.copy()
        result = await _load_metadata_from_postgres_async()
        for key, row in result.items():
            _install(key, row, started.get(key, 0), agent_metadata)
        _metadata_cache_state["last_load_time"] = time.time()
        _metadata_cache_state["dirty"] = False
        _model._metadata_loaded = True
        _metadata_loaded_event.set()
        logger.debug(f"Loaded {len(agent_metadata)} agents from PostgreSQL (async)")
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

    if agent_id not in agent_metadata and generation(agent_id):
        raise ValueError("Evicted agent requires a PostgreSQL lookup")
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
    if deleted(agent_uuid):
        return False
    mark_registry_change(agent_uuid)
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
    return True
