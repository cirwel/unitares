"""
Agent persistence, caching, and label management.

Houses _get_redis, _cache_session, ensure_agent_persisted, set_agent_label,
and DB helper functions for identity resolution.
"""

from __future__ import annotations

import asyncio
from typing import Optional, Dict, Any
from datetime import datetime, timedelta, timezone
import inspect
import json
import os

from src.logging_utils import get_logger
from src.db import get_db
from src.identity.onboard_provenance import (
    OnboardOrigin,
    OnboardOriginBasis,
    normalize_onboard_origin,
    normalize_onboard_origin_basis,
)

from config.governance_config import GovernanceConfig

logger = get_logger(__name__)
from src.mcp_handlers.shared import lazy_mcp_server as mcp_server
# =============================================================================
# CACHE LAYER (Redis)
# =============================================================================

_redis_cache = None

# Tight timeout for Redis writes from inside MCP handler paths. The MCP SDK's
# anyio task group can deadlock against asyncpg/Redis async calls (see
# CLAUDE.md "Known Issue: anyio-asyncio Conflict"); on deadlock we bail out
# and leave the in-memory session cache as the source of truth rather than
# hanging the request. Matches `_REDIS_RECOVERY_TIMEOUT` in
# src/mcp_handlers/middleware/identity_step.py.
#
# S21-a (2026-04-27): bumped from 0.5s -> 1.0s to cover two serial awaits
# (mint_guard `redis.get` + `redis.setex`) instead of one. Sized so each
# leg has the same headroom as before; under Redis pressure the guard
# read times out cleanly rather than silently no-opping the write.
_REDIS_WRITE_TIMEOUT = 1.0
_PG_WRITE_TIMEOUT = 2.0


def _redis_enabled() -> bool:
    """Whether optional Redis caching is configured and enabled."""
    try:
        from src.cache.redis_client import is_redis_enabled
        return bool(is_redis_enabled())
    except Exception:
        return False


def _nx_fail_closed_enabled() -> bool:
    return os.getenv("UNITARES_NX_FAIL_CLOSED", "").strip().lower() in {
        "1", "true", "yes", "on",
    }


def _metadata_public_agent_id(metadata: Optional[Dict[str, Any]]) -> Optional[str]:
    """Return the canonical public agent handle from identity metadata."""
    if not isinstance(metadata, dict):
        return None
    return (
        metadata.get("public_agent_id")
        or metadata.get("agent_id")
        or metadata.get("structured_id")
    )

def _get_redis():
    """Lazy load Redis connection."""
    global _redis_cache
    if _redis_cache is None:
        try:
            from src.cache import get_session_cache
            _redis_cache = get_session_cache()
        except Exception as e:
            logger.debug(f"Redis not available: {e}")
            _redis_cache = False  # Mark as unavailable
    return _redis_cache if _redis_cache else None

# =============================================================================
# CACHE HELPERS
# =============================================================================

async def _cache_session(
    session_key: str,
    agent_uuid: str,
    display_agent_id: str = None,
    trajectory_required: bool = False,
    label: str = None,
    spawn_reason: Optional[str] = None,
    *,
    mint_guard: bool = False,
    respect_tombstone: bool = False,
) -> Optional[str]:
    """Cache session->UUID mapping in Redis, with optional display agent_id.

    Args:
        trajectory_required: If True, indicates this identity has a stored
            trajectory genesis. Lets PATH 1 skip the get_trajectory_status()
            call on subsequent hits (optimization hint).
        label: Auto-generated or user-set label to store alongside the binding.
        spawn_reason: Lineage reason for this binding, if the session was
            created by an explicit fork/mint path.
        mint_guard: Set True at PATH 3 mint sites only. When True, this
            function refuses to overwrite an existing in-memory or Redis
            binding for the same session_key whose agent_uuid differs from
            the one being written (S21-a, 2026-04-27 — see
 ).
            PATH 2 / PATH 2.8 / set_agent_label callers leave it False —
            they are corrective writes from authoritative sources and may
            overwrite a stale Redis ghost.
    """
    # Capture prior PG coordinates BEFORE any await so concurrent commits or
    # observations during this write can never become this rebind's CAS baseline.
    prior_pg_snapshot: Any = None
    try:
        from src.cache.session_cache import snapshot_prior_pg_coords
        prior_pg_snapshot = snapshot_prior_pg_coords(session_key)
    except Exception:
        prior_pg_snapshot = None

    in_memory_blocked = False
    had_prior_in_memory = False
    prior_in_memory_binding = None
    try:
        from .shared import _session_identities

        had_prior_in_memory = session_key in _session_identities
        prior_in_memory_binding = _session_identities.get(session_key)
        binding = prior_in_memory_binding or {}

        # S21-a in-memory guard: refuse to ratify a different UUID over an
        # existing live binding when the caller is a PATH 3 mint site. This
        # is the load-bearing fix — PATH 3 ghost-mints used to silently
        # ratify themselves into _session_identities (and via the redis
        # write below, into the Redis slot), producing the 95% fleet-wide
        # ghost-fork rate documented in the S21 incident report.
        existing_uuid = binding.get("bound_agent_id") or binding.get("agent_uuid")
        if mint_guard and existing_uuid and existing_uuid != agent_uuid:
            logger.warning(
                "[S21A_OVERWRITE_BLOCKED] in-memory session collision — "
                "refusing PATH 3 overwrite"
            )
            in_memory_blocked = True
        else:
            bind_count = binding.get("bind_count", 0)
            new_binding = {
                "bound_agent_id": agent_uuid,
                "agent_uuid": agent_uuid,
                "public_agent_id": display_agent_id or agent_uuid,
                "display_agent_id": display_agent_id,
                "agent_label": label or binding.get("agent_label"),
                "spawn_reason": spawn_reason or binding.get("spawn_reason"),
                "created_at": binding.get("created_at") or datetime.now(timezone.utc).isoformat(),
                "bound_at": datetime.now(timezone.utc).isoformat(),
                "bind_count": bind_count,
                "trajectory_required": trajectory_required,
            }
            if label:
                new_binding["label"] = label
            _session_identities[session_key] = new_binding
    except Exception as e:
        logger.debug(f"In-memory session cache update failed: {e}")

    # If the in-memory guard fired, skip PG and Redis writes too — the slot for
    # this session_key already maps to a different live UUID.
    if in_memory_blocked:
        return "blocked"

    # Capture binding-time fingerprint for PATH 1 cross-check.
    # Council follow-up to identity-honesty (KG 2026-04-20T00:57:45): session
    # IDs of shape `agent-{uuid[:12]}` are UUID-derivable, so PATH 1 resume
    # by session_id alone has no ownership proof. Writing the bind fingerprint
    # here lets the PATH 1 lookup site compare against the resume-time
    # fingerprint and emit `identity_hijack_suspected` when they diverge.
    bind_ip_ua = None
    try:
        from ..context import get_session_signals
        _sig = get_session_signals()
        if _sig is not None:
            bind_ip_ua = getattr(_sig, "ip_ua_fingerprint", None)
    except Exception:
        bind_ip_ua = None

    # Mirror the bind fingerprint into the in-memory parallel dict consumed
    # by the sync PATH 1 check in shared.py:_check_path1_fingerprint_sync.
    # Only write on first bind so re-binds (legitimate or not) don't
    # silently overwrite the original owner's fingerprint. Track whether THIS
    # call wrote it so mint_guard rollbacks below never leave an attacker/ghost
    # fingerprint behind.
    wrote_bind_fingerprint = False
    if bind_ip_ua:
        try:
            from .shared import _bind_fingerprints
            if session_key not in _bind_fingerprints:
                _bind_fingerprints[session_key] = bind_ip_ua
                wrote_bind_fingerprint = True
        except Exception as e:
            logger.debug(f"_bind_fingerprints update failed: {e}")

    # Rolling-upgrade S21-a guard: when mint_guard=True and optional Redis is
    # enabled, verify Redis does not already hold a live binding for a different
    # agent BEFORE writing PostgreSQL. Otherwise an empty PG slot during
    # cutover would accept the ghost while Redis rejected it, and subsequent
    # PG-first reads would displace the live Redis-only owner.
    if mint_guard and _redis_enabled():
        session_cache = _get_redis()
        redis_preblocked = False
        try:
            redis_preblocked = await asyncio.wait_for(
                _check_redis_mint_guard(session_cache, session_key, agent_uuid),
                timeout=_REDIS_WRITE_TIMEOUT,
            )
        except asyncio.TimeoutError:
            redis_preblocked = _nx_fail_closed_enabled()
            logger.warning(
                "[S21A_REDIS_GUARD_READ_FAILED] redis pre-PG guard timed out after %ss; "
                "fail_closed=%s",
                _REDIS_WRITE_TIMEOUT,
                redis_preblocked,
            )
        except Exception as e:
            redis_preblocked = _nx_fail_closed_enabled()
            logger.warning(
                "[S21A_REDIS_GUARD_READ_FAILED] redis pre-PG guard failed; "
                "fail_closed=%s error=%s",
                redis_preblocked,
                e,
            )
        if redis_preblocked:
            try:
                from .shared import _bind_fingerprints, _session_identities
                if had_prior_in_memory:
                    _session_identities[session_key] = prior_in_memory_binding
                else:
                    _session_identities.pop(session_key, None)
                if wrote_bind_fingerprint:
                    _bind_fingerprints.pop(session_key, None)
            except Exception:
                pass
            return "blocked"

    # PostgreSQL primary binding write (core.session_bindings) when
    # session_mirror_shadow_enabled() is True (default ON). Runs BEFORE optional
    # Redis caching so S21-a mint_guard collisions detected in PostgreSQL refuse
    # overwriting Redis as well. Latency-bounded with asyncio.wait_for so pool
    # bootstrap or saturation can never hang MCP handlers.
    pg_is_primary = False
    try:
        from config.governance_config import session_mirror_apply_enabled
        pg_is_primary = bool(session_mirror_apply_enabled())
    except Exception:
        pg_is_primary = False

    pg_outcome: Optional[str] = None
    try:
        pg_outcome = await asyncio.wait_for(
            _shadow_mirror_session_binding(
                session_key,
                agent_uuid,
                display_agent_id=display_agent_id,
                spawn_reason=spawn_reason,
                bind_ip_ua=bind_ip_ua,
                trajectory_required=trajectory_required,
                mint_guard=mint_guard,
                respect_tombstone=respect_tombstone,
                agent_label=label,
            ),
            timeout=_PG_WRITE_TIMEOUT,
        )
    except asyncio.TimeoutError:
        pg_outcome = "error"
        if pg_is_primary or mint_guard:
            logger.warning(
                "[IDENTITY] PG session-binding write timed out after %ss "
                "(primary=%s, mint_guard=%s)",
                _PG_WRITE_TIMEOUT,
                pg_is_primary,
                mint_guard,
            )
        else:
            logger.debug(
                "[IDENTITY] PG session-binding write timed out after %ss — skipped",
                _PG_WRITE_TIMEOUT,
            )

    if pg_is_primary and pg_outcome == "error" and mint_guard and _nx_fail_closed_enabled():
        logger.warning(
            "[S21A_PG_GUARD_FAIL_CLOSED] PG mint_guard write failed with "
            "UNITARES_NX_FAIL_CLOSED=1 — refusing bind and rolling back in-memory slot",
        )
        pg_outcome = "blocked"

    if pg_outcome == "blocked":
        if pg_is_primary:
            # S21-a: PostgreSQL already holds a live binding for a different UUID.
            # Undo any fresh in-memory insertion (including bind fingerprint) and
            # do NOT overwrite Redis.
            try:
                from .shared import _bind_fingerprints, _session_identities
                if had_prior_in_memory:
                    _session_identities[session_key] = prior_in_memory_binding
                else:
                    _session_identities.pop(session_key, None)
                if wrote_bind_fingerprint:
                    _bind_fingerprints.pop(session_key, None)
            except Exception:
                pass
            return "blocked"
        # Rollback mode (UNITARES_SESSION_MIRROR_APPLY=0): Redis is authoritative
        # and PostgreSQL is shadow-only, so a stale PG shadow row must never veto
        # the authoritative Redis write.
        logger.warning(
            "[S21A_PG_SHADOW_BLOCKED] PG shadow mint_guard conflicted while "
            "UNITARES_SESSION_MIRROR_APPLY=0 (Redis-authoritative rollback) — "
            "proceeding with authoritative Redis write",
        )
        pg_outcome = "shadow_blocked"

    # Clear any prior failed-rebind fallback entry once PostgreSQL confirms a
    # durable write (inserted/updated).
    if pg_outcome in ("inserted", "updated"):
        try:
            from src.cache.session_cache import clear_in_memory_fallback
            clear_in_memory_fallback(session_key)
        except Exception:
            pass

    # When a primary PG binding write fails or times out (non-blocked), record
    # the binding in SessionCache's in-memory fallback (never OAuth).
    # - For non-mint_guard rebinds (pg_write_failed=True), bind_in_memory_fallback
    #   captures the last observed PG row coordinates (prior_pg_agent_uuid,
    #   prior_pg_bound_at). The next read in THIS process reconciles via
    #   zero-clock exact-row CAS: if PG still holds that exact prior row, it
    #   heals PG with upsert_session_binding(mint_guard=False, expected_agent_uuid=...,
    #   expected_bound_at=...); if another writer changed the row, PG wins and
    #   clears the fallback; if prior PG coordinates were unknown (cold process),
    #   reconciliation fails closed rather than overwriting PG or resuming stale state.
    #   Cross-process limit: other server processes still read PG's last
    #   committed row until this process heals PG or the client rebinds there.
    # - For mint_guard=True writes when Redis is disabled, record fallback with
    #   pg_write_failed=False so clean PG misses survive a transient PG blip
    #   without ever overriding a pre-existing live PG owner (S21-a).
    rebind_failed = (
        pg_is_primary
        and pg_outcome == "error"
        and not mint_guard
        and not session_key.startswith("oauth:")
    )
    if pg_outcome == "error" and not session_key.startswith("oauth:"):
        if rebind_failed or not _redis_enabled():
            try:
                from src.cache.session_cache import bind_in_memory_fallback
                fb_extra = (
                    {"prior_pg_snapshot": prior_pg_snapshot}
                    if isinstance(prior_pg_snapshot, tuple)
                    else {}
                )
                bind_in_memory_fallback(
                    session_key,
                    agent_uuid,
                    display_agent_id=display_agent_id,
                    label=label,
                    spawn_reason=spawn_reason,
                    bind_ip_ua=bind_ip_ua,
                    trajectory_required=trajectory_required,
                    pg_write_failed=rebind_failed,
                    **fb_extra,
                )
            except Exception as _fb_err:
                logger.debug(f"In-memory session fallback bind skipped: {_fb_err}")

    # Optional Redis acceleration cache write — skipped completely (zero Redis
    # calls) when Redis is not configured/enabled.
    if _redis_enabled():
        session_cache = _get_redis()
        if session_cache:
            try:
                await asyncio.wait_for(
                    _cache_session_redis_write(
                        session_cache,
                        session_key,
                        agent_uuid,
                        display_agent_id,
                        trajectory_required,
                        label,
                        spawn_reason,
                        bind_ip_ua,
                        mint_guard=mint_guard,
                        pg_write_failed=rebind_failed,
                        prior_pg_snapshot=prior_pg_snapshot,
                    ),
                    timeout=_REDIS_WRITE_TIMEOUT,
                )
            except asyncio.TimeoutError:
                # Likely the anyio-asyncio deadlock described in CLAUDE.md.
                # Bail out — PostgreSQL and in-memory _session_identities above
                # remain intact.
                logger.warning(
                    f"[IDENTITY] Redis cache write timed out after "
                    f"{_REDIS_WRITE_TIMEOUT}s "
                    f"— PostgreSQL/in-memory only (anyio-asyncio guard)"
                )
            except Exception as e:
                # WARNING level (v2.5.7): Cache failures should remain visible
                logger.warning(f"Redis cache write failed for session binding: {e}")
    return pg_outcome


async def _shadow_mirror_session_binding(
    session_key: str,
    agent_uuid: str,
    *,
    display_agent_id: Optional[str] = None,
    spawn_reason: Optional[str] = None,
    bind_ip_ua: Optional[str] = None,
    trajectory_required: bool = False,
    mint_guard: bool = False,
    respect_tombstone: bool = False,
    agent_label: Optional[str] = None,
) -> Optional[str]:
    """Write a durable session binding to PostgreSQL core.session_bindings.

    Gated on session_mirror_shadow_enabled() (default ON); no-op when explicitly
    disabled. Returns the upsert outcome ("inserted", "updated", "blocked"),
    "error" on PG write failure, or None when disabled/unsupported. Failures
    log at WARNING when PostgreSQL is the primary session store (or under
    mint_guard) so primary write failures stay visible. Uses get_db()
    (ExecutorPool-wrapped; the caller bounds latency with asyncio.wait_for).
    """
    pg_is_primary = False
    try:
        from config.governance_config import (
            session_mirror_apply_enabled,
            session_mirror_shadow_enabled,
        )
        if not session_mirror_shadow_enabled():
            return None
        pg_is_primary = bool(session_mirror_apply_enabled())
    except Exception:
        return None
    try:
        db = get_db()
        expires_at = datetime.now(timezone.utc) + timedelta(
            seconds=GovernanceConfig.SESSION_TTL_SECONDS
        )
        upsert_fn = getattr(db, "upsert_session_binding", None)
        if not callable(upsert_fn):
            return None
        upsert_kwargs: dict[str, Any] = {
            "public_agent_id": display_agent_id,
            "display_agent_id": display_agent_id,
            "spawn_reason": spawn_reason,
            "bind_ip_ua": bind_ip_ua,
            "trajectory_required": trajectory_required,
            "expires_at": expires_at,
            "mint_guard": mint_guard,
            "agent_label": agent_label,
        }
        if respect_tombstone:
            from src.cache.session_cache import fn_accepts_kwarg

            if fn_accepts_kwarg(upsert_fn, "respect_tombstone"):
                upsert_kwargs["respect_tombstone"] = True
        outcome_res = upsert_fn(
            session_key,
            agent_uuid,
            **upsert_kwargs,
        )
        outcome = await outcome_res if inspect.isawaitable(outcome_res) else outcome_res
        if outcome == "blocked":
            logger.warning(
                "[S21A_PG_BINDING_BLOCKED] session mirror refused overwrite of a "
                "different agent_uuid",
            )
            return "blocked"
        return outcome if isinstance(outcome, str) else None
    except Exception as e:
        if pg_is_primary or mint_guard:
            logger.warning(
                "[IDENTITY] PG session-binding write failed (primary=%s, mint_guard=%s): %s",
                pg_is_primary,
                mint_guard,
                e,
            )
        else:
            logger.debug(f"session-binding PG write skipped: {e}")
        return "error"


def schedule_attested_bind_fingerprint_refresh(session_key: str, agent_uuid: str) -> None:
    """Re-record the bind fingerprint after a substrate-attested PATH 0 resume.

    The PATH 1 hijack check compares a session's binding-time fingerprint with
    the caller's. A resident that moves from HTTP to the UDS socket keeps its
    ``agent-{uuid12}`` session, whose binding still carries the HTTP
    fingerprint (``127.0.0.1:…``), while every UDS call reports ``unknown:…``.
    Without this, each later call in the run raises a false
    ``identity_hijack_suspected``, and nothing refreshes the binding, since the
    monitor-cache fast path never rebinds.

    Kernel peer attestation is stronger proof than the original bind, so the
    binding takes the attested caller's fingerprint. Only the fingerprint
    changes, and only on bindings that already map to ``agent_uuid``. The
    in-memory map (read by the sync check) is updated inline; the Redis slot
    and the PG mirror are updated off the request path. Never raises.
    """
    try:
        from ..context import get_session_signals
        _sig = get_session_signals()
        fp = getattr(_sig, "ip_ua_fingerprint", None) if _sig else None
        if not fp:
            return
        from .shared import _bind_fingerprints, _session_identities
        bound = _session_identities.get(session_key) or {}
        bound_uuid = bound.get("bound_agent_id") or bound.get("agent_uuid")
        if bound_uuid in (None, agent_uuid):
            _bind_fingerprints[session_key] = fp
        # The degraded local-only cache, refreshed whether or not Redis is up.
        try:
            from src.cache import session_cache as _session_cache_mod
            cached = _session_cache_mod._fallback_cache.get(session_key)
            if isinstance(cached, dict) and cached.get("agent_id") == agent_uuid:
                cached["bind_ip_ua"] = fp
        except Exception:
            pass
        from src.background_tasks import create_tracked_task
        create_tracked_task(
            _refresh_bind_fingerprint_stores(session_key, agent_uuid, fp),
            name="attested_bind_fingerprint_refresh",
        )
    except Exception as e:
        logger.debug(f"[IDENTITY] attested bind-fingerprint refresh skipped: {e}")


async def _refresh_bind_fingerprint_stores(session_key: str, agent_uuid: str, fp: str) -> None:
    """PG primary and optional Redis slot half of schedule_attested_bind_fingerprint_refresh."""
    try:
        await asyncio.wait_for(
            get_db().refresh_session_binding_fingerprint(session_key, agent_uuid, fp),
            timeout=_PG_WRITE_TIMEOUT,
        )
    except Exception as e:
        logger.debug(f"[IDENTITY] PG bind-fingerprint refresh skipped: {e}")
    if _redis_enabled():
        try:
            await asyncio.wait_for(
                _refresh_redis_bind_fingerprint(session_key, agent_uuid, fp),
                timeout=_REDIS_WRITE_TIMEOUT,
            )
        except Exception as e:
            logger.debug(f"[IDENTITY] redis bind-fingerprint refresh skipped: {e}")
    if isinstance(session_key, str) and session_key.startswith("oauth:"):
        try:
            from .session import maybe_refresh_oauth_bind_ip_ua
            db = get_db()
            ident = await asyncio.wait_for(db.get_identity(agent_uuid), timeout=_PG_WRITE_TIMEOUT)
            if ident:
                await asyncio.wait_for(
                    maybe_refresh_oauth_bind_ip_ua(
                        db, session_key, ident.identity_id, {"bind_ip_ua": fp}
                    ),
                    timeout=_PG_WRITE_TIMEOUT,
                )
        except Exception as e:
            logger.debug(f"[IDENTITY] PG session client_info bind-fingerprint refresh skipped: {e}")


async def _refresh_redis_bind_fingerprint(session_key: str, agent_uuid: str, fp: str) -> None:
    """Compare-and-set the slot's bind_ip_ua under WATCH.

    This runs off the request path, so a bind can land between the read and
    the write; WATCH turns that into a no-op instead of writing the stale
    snapshot back over it.
    """
    from redis.exceptions import WatchError
    from src.cache.redis_client import get_redis
    redis = await get_redis()
    if not redis:
        return
    slot = f"session:{session_key}"
    async with redis.pipeline(transaction=True) as pipe:
        await pipe.watch(slot)
        raw = await pipe.get(slot)
        if not raw:
            return
        data = json.loads(raw)
        if not isinstance(data, dict) or data.get("agent_id") != agent_uuid:
            return
        if data.get("bind_ip_ua") == fp:
            return
        data["bind_ip_ua"] = fp
        pipe.multi()
        pipe.set(slot, json.dumps(data), keepttl=True)
        try:
            await pipe.execute()
        except WatchError:
            logger.debug("[IDENTITY] bind slot changed during fingerprint refresh; left as written")


async def _cache_session_redis_write(
    session_cache,
    session_key: str,
    agent_uuid: str,
    display_agent_id: Optional[str],
    trajectory_required: bool,
    label: Optional[str],
    spawn_reason: Optional[str],
    bind_ip_ua: Optional[str],
    *,
    mint_guard: bool = False,
    pg_write_failed: bool = False,
    prior_pg_snapshot: Any = None,
) -> None:
    """Inner: Redis writes for _cache_session, wrapped by asyncio.wait_for.

    Separated so the caller can bound execution time with a tight timeout
    to avoid hanging MCP handlers when the anyio-asyncio deadlock triggers.

    When ``mint_guard`` is True (set by PATH 3 mint sites), this function
    refuses to overwrite an existing Redis slot for the same session_key
    whose agent_id differs from the one being written. See S21-a for the
    incident this guards against.
    """
    from src.cache import session_cache as _session_cache_mod

    # Direct callers that omit prior_pg_snapshot (default None) omit the kwarg
    # so session_cache uses its own _UNSET default, while _cache_session passes
    # an explicit 2-tuple (e.g. (None, None) or (uuid, dt)).
    snapshot_kwargs: dict[str, Any] = (
        {"prior_pg_snapshot": prior_pg_snapshot}
        if isinstance(prior_pg_snapshot, tuple)
        else {}
    )

    def _bind_kwargs() -> dict[str, Any]:
        if not pg_write_failed:
            return {}
        kwargs: dict[str, Any] = {"pg_write_failed": True}
        if snapshot_kwargs:
            try:
                params = inspect.signature(session_cache.bind).parameters
                if (
                    "prior_pg_snapshot" in params
                    or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
                ):
                    kwargs.update(snapshot_kwargs)
            except (TypeError, ValueError):
                pass
        return kwargs

    # Store a richer payload whenever the binding carries metadata that
    # SessionCache.bind() cannot represent. S21-b: spawn_reason must survive
    # across cache hydration or lazy persistence writes NULL lineage.
    needs_rich_payload = bool(
        (display_agent_id and display_agent_id != agent_uuid)
        or label
        or spawn_reason
        or bind_ip_ua
        or trajectory_required
    )
    if needs_rich_payload:
        # Get raw Redis client for custom write
        from src.cache.redis_client import get_redis
        redis = await get_redis()
        if redis:
            redis_slot = f"session:{session_key}"

            # S21-a guard: refuse to overwrite a different live binding.
            if mint_guard and await _redis_slot_blocks_overwrite(redis, redis_slot, agent_uuid):
                return

            data = {
                "agent_id": agent_uuid,
                "bound_at": datetime.now(timezone.utc).isoformat(),
                "trajectory_required": trajectory_required,
            }
            if display_agent_id:
                data["display_agent_id"] = display_agent_id
                data["public_agent_id"] = display_agent_id
            if label:
                data["label"] = label
            if spawn_reason:
                data["spawn_reason"] = spawn_reason
            if bind_ip_ua:
                data["bind_ip_ua"] = bind_ip_ua
            await redis.setex(redis_slot, GovernanceConfig.SESSION_TTL_SECONDS, json.dumps(data))
            # Keep SessionCache's in-memory fallback coherent with the richer
            # raw Redis payload while preserving any armed failed-PG-rebind
            # recovery metadata (pg_write_failed / written_at / prior snapshot).
            try:
                _session_cache_mod._fallback_cache[session_key] = (
                    _session_cache_mod._merge_pg_write_failed_meta(
                        session_key,
                        data,
                        pg_write_failed=pg_write_failed,
                        **snapshot_kwargs,
                    )
                )
            except Exception:
                pass
        else:
            # Raw Redis unavailable but degraded-local cache is still usable.
            if mint_guard and await _session_cache_blocks_overwrite(session_cache, session_key, agent_uuid):
                return
            await session_cache.bind(session_key, agent_uuid, **_bind_kwargs())
            try:
                existing = _session_cache_mod._fallback_cache.get(session_key, {})
                data = {
                    "agent_id": agent_uuid,
                    "bound_at": existing.get("bound_at") or datetime.now(timezone.utc).isoformat(),
                    "bind_count": existing.get("bind_count", 0),
                    "spawn_reason": spawn_reason or existing.get("spawn_reason"),
                }
                if display_agent_id:
                    data["display_agent_id"] = display_agent_id
                    data["public_agent_id"] = display_agent_id
                if trajectory_required:
                    data["trajectory_required"] = trajectory_required
                if bind_ip_ua:
                    data["bind_ip_ua"] = bind_ip_ua
                if label:
                    data["label"] = label
                _session_cache_mod._fallback_cache[session_key] = (
                    _session_cache_mod._merge_pg_write_failed_meta(
                        session_key,
                        data,
                        pg_write_failed=pg_write_failed,
                        **snapshot_kwargs,
                    )
                )
            except Exception:
                pass
    else:
        if mint_guard and await _session_cache_blocks_overwrite(session_cache, session_key, agent_uuid):
            return
        await session_cache.bind(session_key, agent_uuid, **_bind_kwargs())


async def _check_redis_mint_guard(
    session_cache,
    session_key: str,
    agent_uuid: str,
) -> bool:
    """Pre-PG S21-a check: return True if legacy Redis already holds a live
    binding for ``session_key`` belonging to a *different* agent_uuid."""
    from src.cache.redis_client import get_redis

    raw_redis = await get_redis()
    if raw_redis is not None:
        return await _redis_slot_blocks_overwrite(
            raw_redis, f"session:{session_key}", agent_uuid
        )
    if session_cache is not None:
        return await _session_cache_blocks_overwrite(
            session_cache, session_key, agent_uuid
        )
    return False


async def _redis_slot_blocks_overwrite(redis, redis_slot: str, agent_uuid: str) -> bool:
    """Return True iff the raw-Redis slot already binds a *different*
    agent_uuid. Used by the S21-a guard inside _cache_session_redis_write —
    PATH 3 mint sites must not silently ratify a fresh ghost over a legitimate
    session binding.

    Redis read errors are warning-visible. By default they remain fail-open so
    a transient Redis hiccup doesn't break minting on truly empty slots. Set
    UNITARES_NX_FAIL_CLOSED=1 for deployments that prefer refusing PATH 3 cache
    writes when the guard cannot inspect the existing Redis slot.
    """
    try:
        existing_raw = await redis.get(redis_slot)
        if not existing_raw:
            return False
        if isinstance(existing_raw, bytes):
            try:
                existing_raw = existing_raw.decode()
            except Exception:
                return False
        if isinstance(existing_raw, dict):
            existing_data = existing_raw
        else:
            try:
                existing_data = json.loads(existing_raw)
            except (json.JSONDecodeError, TypeError):
                return False
        existing_id = existing_data.get("agent_id") if isinstance(existing_data, dict) else None
        if existing_id and existing_id != agent_uuid:
            logger.warning(
                "[S21A_OVERWRITE_BLOCKED] redis session collision — "
                "refusing PATH 3 overwrite"
            )
            return True
    except Exception as e:
        fail_closed = _nx_fail_closed_enabled()
        logger.warning(
            "[S21A_REDIS_GUARD_READ_FAILED] redis guard read failed; "
            "fail_closed=%s error=%s",
            fail_closed,
            e,
        )
        return fail_closed
    return False


async def _session_cache_blocks_overwrite(session_cache, session_slot: str, agent_uuid: str) -> bool:
    """Return True iff the SessionCache view of the session slot binds a different
    agent_uuid. Used by the S21-a guard for the bare-bind path (raw Redis
    unavailable, falling back through session_cache.bind).

    When PostgreSQL is primary (``session_mirror_apply_enabled()``), passes
    ``raise_on_pg_error=True`` when supported so a PostgreSQL lookup failure
    honors ``UNITARES_NX_FAIL_CLOSED`` instead of treating the error as an empty slot.
    """
    pg_is_primary = False
    try:
        from config.governance_config import session_mirror_apply_enabled
        pg_is_primary = bool(session_mirror_apply_enabled())
    except Exception:
        pg_is_primary = False

    try:
        get_fn = session_cache.get
        if pg_is_primary:
            try:
                params = inspect.signature(get_fn).parameters
                supports_raise = (
                    "raise_on_pg_error" in params
                    or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
                )
            except (TypeError, ValueError):
                supports_raise = False
            existing = (
                await get_fn(session_slot, raise_on_pg_error=True)
                if supports_raise
                else await get_fn(session_slot)
            )
        else:
            existing = await get_fn(session_slot)
        if isinstance(existing, dict):
            existing_id = existing.get("agent_id")
            if existing_id and existing_id != agent_uuid:
                logger.warning(
                    "[S21A_OVERWRITE_BLOCKED] session_cache collision — "
                    "refusing PATH 3 overwrite"
                )
                return True
    except Exception as e:
        if pg_is_primary:
            fail_closed = _nx_fail_closed_enabled()
            logger.warning(
                "[S21A_SESSION_CACHE_GUARD_READ_FAILED] session_cache guard read failed; "
                "fail_closed=%s error=%s",
                fail_closed,
                type(e).__name__,
            )
            return fail_closed
        logger.debug(f"S21-a session_cache guard read failed: {type(e).__name__}")
    return False

# =============================================================================
# DB HELPERS
# =============================================================================

async def _agent_exists_in_postgres(agent_uuid: str) -> bool:
    """Check if agent exists in PostgreSQL."""
    try:
        db = get_db()
        identity = await db.get_identity(agent_uuid)
        return identity is not None
    except Exception:
        return False

async def _get_agent_status(agent_uuid: str) -> Optional[str]:
    """Fetch agent's status from PostgreSQL (e.g., 'active', 'archived', 'deleted').

    Returns None if agent not found or on error.
    """
    try:
        db = get_db()
        identity = await db.get_identity(agent_uuid)
        if identity and hasattr(identity, "status"):
            return identity.status
        return None
    except Exception:
        return None

async def _get_agent_label(agent_uuid: str) -> Optional[str]:
    """Fetch agent's label from PostgreSQL."""
    try:
        db = get_db()
        return await db.get_agent_label(agent_uuid)
    except Exception:
        return None

async def _get_agent_id_from_metadata(agent_uuid: str) -> Optional[str]:
    """Fetch the public/human-facing agent ID from identity metadata."""
    try:
        db = get_db()
        identity = await db.get_identity(agent_uuid)
        if identity and identity.metadata:
            metadata = identity.metadata
            return (
                metadata.get("public_agent_id")
                or metadata.get("agent_id")
                or metadata.get("structured_id")
            )
    except Exception:
        pass
    return None

async def _find_agent_by_label(label: str) -> Optional[str]:
    """Find agent UUID by label (for collision detection)."""
    try:
        db = get_db()
        return await db.find_agent_by_label(label)
    except Exception:
        return None


def _recorded_auto_labels(
    agent_uuid: str, identity_metadata: Optional[Dict[str, Any]]
) -> set:
    """Every name the server derived for this agent, which a claim must not become.

    ``label_source_for`` reads a label as ``auto`` when it equals any of
    these, so a collision rename that happened to reproduce one would report
    a claimed name as server-assigned:

    - ``auto_label``, kept in two places. The mint writes it once to
      ``core.identities.metadata`` and to the in-memory entry; a knowledge
      write's ``Agent_<uuid8>`` name sets it in memory only. A claim can clear
      the in-memory copy (``drop_stale_display_name``) while the persisted one
      stands, and the cold-start loader restores the persisted one, so both
      are read here.
    - ``structured_id`` and ``public_agent_id``. The structured id is
      ``{interface}_{model}_{date}_{uuid8}``, the same ``<stem>_<uuid8>``
      shape as a collision rename, so claiming its date-stamped stem while
      another agent holds it would otherwise reproduce it. A fresh mint has
      no structured id yet; ``_ensure_structured_id`` generates it (or, for
      a lazily minted agent with no in-memory entry, predicts it) before the
      rename is chosen, and the rename avoids it.
    """
    recorded: set = set()
    keys = ("auto_label", "structured_id", "public_agent_id")
    if isinstance(identity_metadata, dict):
        for key in keys:
            value = identity_metadata.get(key)
            if isinstance(value, str) and value.strip():
                recorded.add(value.strip())
    try:
        meta_map = getattr(mcp_server, "agent_metadata", None)
        meta = meta_map.get(agent_uuid) if meta_map else None
        for key in keys:
            value = getattr(meta, key, None) if meta is not None else None
            if isinstance(value, str) and value.strip():
                recorded.add(value.strip())
    except Exception:
        pass
    return recorded


def _ensure_structured_id(agent_uuid: str) -> Optional[str]:
    """The structured id this agent has, or is about to be given.

    A fresh mint registers the agent without one and the label setter
    generates it, so the collision rename must see it first: the structured
    id is ``{interface}_{model}_{date}_{uuid8}``, the rename's own shape, and
    ``label_source_for`` reads a label equal to it as ``auto``. With an
    in-memory entry, the id is generated onto it now (the setter then finds
    it set). A lazily minted agent has no entry yet, and the setter builds
    one after the rename, so the id it will generate is predicted instead:
    with the uuid given, ``generate_structured_id`` is deterministic.
    """
    try:
        # Inside the try: the lazy server can fail to load, and a label
        # write must not fail over a structured id.
        meta_map = getattr(mcp_server, "agent_metadata", None)
        meta = meta_map.get(agent_uuid) if meta_map else None
        current = getattr(meta, "structured_id", None) if meta is not None else None
        if current:
            return current
        from ..support.naming_helpers import detect_interface_context, generate_structured_id
        from ..context import get_context_client_hint
        existing_ids = [
            getattr(m, "structured_id", None)
            for m in (meta_map or {}).values()
            if getattr(m, "structured_id", None)
        ]
        generated = generate_structured_id(
            context=detect_interface_context(),
            existing_ids=existing_ids,
            client_hint=get_context_client_hint(),
            agent_uuid=agent_uuid,
        )
        if meta is not None:
            meta.structured_id = generated
            logger.info(f"Generated structured_id: {generated}")
        return generated
    except Exception as e:
        logger.debug(f"Could not generate structured_id: {e}")
        return None


async def _collision_label(
    label: str,
    agent_uuid: str,
    identity_metadata: Optional[Dict[str, Any]],
    also_avoid: Optional[str] = None,
) -> str:
    """The label a claim becomes when another agent already holds ``label``.

    Ordinarily ``{label}_{uuid8}``. That is also how the server builds the
    labels it assigns (the mint's ``<stem>_<uuid8>``, a knowledge write's
    ``Agent_<uuid8>``), so a claim of the bare stem -- ``claude_code-opus``
    while another agent holds it -- would become this agent's own
    ``claude_code-opus_<uuid8>``, byte-identical to the label the server
    recorded for it, and ``label_source_for`` would read ``auto`` for a name
    the caller claimed. In that case the suffix is the first two groups of
    the uuid instead. It ends in ``-`` and four hex digits, and every
    recorded label ends in eight hex digits, so it cannot equal one. If
    another agent holds even that, the whole uuid is used.
    """
    candidate = f"{label}_{agent_uuid[:8]}"
    recorded = _recorded_auto_labels(agent_uuid, identity_metadata)
    if also_avoid:
        recorded.add(also_avoid.strip())
    if candidate.strip() not in recorded:
        return candidate
    longer = f"{label}_{agent_uuid[:13]}"
    if longer.strip() not in recorded:
        holder = await _find_agent_by_label(longer)
        if not holder or holder == agent_uuid:
            return longer
    return f"{label}_{agent_uuid}"


class _ScheduledBroadcaster:
    """What the identity accessors hand out: ``broadcast_event`` schedules the
    real broadcast as a tracked background task and returns at once.

    ``EISVBroadcaster.broadcast_event`` awaits the WebSocket fan-out, up to 2 s
    per stalled client plus 2 s to close it, and identity resolution runs
    inside tight budgets (the REST csid corroboration lookup allows 0.5 s). An
    awaited telemetry event could time that lookup out, and the cancelled
    fan-out would never cull the stalled client, so every later lookup would
    stall on it too. Identity events are telemetry: they must never decide
    whether a resolution finishes."""

    def __init__(self, target):
        self._target = target

    async def broadcast_event(self, event_type, agent_id=None, payload=None):
        from src.background_tasks import create_tracked_task
        create_tracked_task(
            self._target.broadcast_event(
                event_type=event_type, agent_id=agent_id, payload=payload
            ),
            name=f"identity_broadcast:{event_type}",
        )


def _broadcaster():
    """Lazy accessor for the process-wide broadcaster (``broadcaster_instance``),
    wrapped so the caller never waits on the fan-out (``_ScheduledBroadcaster``).
    Returns None only when src.broadcaster fails to import. Kept as a
    module-level function so tests can patch persistence._broadcaster. The
    import name is held by tests/test_identity_broadcaster_accessor.py."""
    try:
        from src.broadcaster import broadcaster_instance as _b
    except Exception:
        return None
    return _ScheduledBroadcaster(_b)

# =============================================================================
# LAZY CREATION HELPERS (v2.4.1+)
# =============================================================================

async def ensure_agent_persisted(
    agent_uuid: str,
    session_key: str,
    *,
    parent_agent_id: Optional[str] = None,
    spawn_reason: Optional[str] = None,
    thread_id: Optional[str] = None,
    thread_position: Optional[int] = None,
    onboard_origin: Optional[OnboardOrigin] = None,
    onboard_origin_basis: Optional[OnboardOriginBasis] = None,
) -> bool:
    """
    Persist agent to PostgreSQL if not already persisted.

    Call this from write operations (process_agent_update, identity(name=...))
    to ensure the agent exists before recording state.

    Args:
        agent_uuid: The agent's UUID (from resolve_session_identity)
        session_key: The session key for session binding
        parent_agent_id: UUID of parent agent (for thread/fork lineage)
        spawn_reason: Why this fork was created
        thread_id: Thread this agent belongs to
        thread_position: Node position within thread
        onboard_origin: Descriptive onboard entry path. Written only when this
            call creates the identity row; never used as identity proof.
        onboard_origin_basis: Whether the origin was explicitly supplied by
            the adapter or inferred from an unmarked ordinary call.

    Returns:
        True if newly persisted, False if already existed
    """
    try:
        db = get_db()
        # Note: db.init() is called once at startup (mcp_server.py:1306).
        # Do NOT call it here — it was creating a new connection pool on every request.

        identity = await db.get_identity(agent_uuid)
        agent_record = await db.get_agent(agent_uuid)
        fresh_agent = identity is None and agent_record is None

        public_agent_id = None
        structured_id = None
        label = None
        model_type = None
        client_hint = None
        try:
            meta = mcp_server.agent_metadata.get(agent_uuid)
            if meta:
                structured_id = getattr(meta, "structured_id", None)
                public_agent_id = getattr(meta, "public_agent_id", None) or structured_id
                label = getattr(meta, "label", None) or getattr(meta, "display_name", None)
        except Exception:
            pass

        _candidate_keys = [session_key]
        try:
            from .shared import make_client_session_id

            _own_session_key = make_client_session_id(agent_uuid)
            if _own_session_key and _own_session_key not in _candidate_keys:
                _candidate_keys.append(_own_session_key)
        except Exception:
            pass

        if not public_agent_id or not label or not spawn_reason:
            session_cache = _get_redis()
            if session_cache:
                for _cand_key in _candidate_keys:
                    if public_agent_id and label and spawn_reason:
                        break
                    try:
                        cached = await asyncio.wait_for(
                            session_cache.get(_cand_key),
                            timeout=_REDIS_WRITE_TIMEOUT,
                        )
                        if isinstance(cached, dict):
                            cached_owner = (
                                cached.get("agent_uuid")
                                or cached.get("bound_agent_id")
                                or cached.get("agent_id")
                            )
                            if not cached_owner or cached_owner == agent_uuid:
                                display_agent_id = cached.get("display_agent_id")
                                if not public_agent_id and display_agent_id and display_agent_id != agent_uuid:
                                    public_agent_id = display_agent_id
                                if not label:
                                    label = cached.get("label")
                                if not spawn_reason:
                                    spawn_reason = cached.get("spawn_reason")
                    except Exception as e:
                        logger.debug(f"Could not hydrate identity handles from session cache: {e}")
        if not public_agent_id or not label or not spawn_reason or not model_type or not client_hint:
            try:
                from .shared import _session_identities

                for _cand_key in _candidate_keys:
                    if public_agent_id and label and spawn_reason and model_type and client_hint:
                        break
                    cached = _session_identities.get(_cand_key)
                    if isinstance(cached, dict):
                        cached_owner = (
                            cached.get("agent_uuid")
                            or cached.get("bound_agent_id")
                            or cached.get("agent_id")
                        )
                        if not cached_owner or cached_owner == agent_uuid:
                            display_agent_id = cached.get("display_agent_id") or cached.get("public_agent_id")
                            if not public_agent_id and display_agent_id and display_agent_id != agent_uuid:
                                public_agent_id = display_agent_id
                            if not label:
                                label = cached.get("agent_label") or cached.get("label")
                            if not spawn_reason:
                                spawn_reason = cached.get("spawn_reason")
                            if not model_type:
                                model_type = cached.get("model_type")
                            if not client_hint:
                                client_hint = cached.get("client_hint")
            except Exception as e:
                logger.debug(f"Could not hydrate identity handles from in-memory session cache: {e}")

        if identity and agent_record:
            if public_agent_id and public_agent_id != agent_uuid:
                existing_public_id = None
                if getattr(identity, "metadata", None):
                    existing_public_id = _metadata_public_agent_id(identity.metadata)
                if not existing_public_id:
                    metadata_patch = {
                        "public_agent_id": public_agent_id,
                        "agent_id": public_agent_id,
                    }
                    if structured_id:
                        metadata_patch["structured_id"] = structured_id
                    if label:
                        metadata_patch["label"] = label
                    await db.upsert_identity(
                        agent_id=agent_uuid,
                        api_key_hash="",
                        parent_agent_id=parent_agent_id,
                        metadata=metadata_patch,
                    )
            return False  # Already fully persisted

        if not agent_record:
            await db.upsert_agent(
                agent_id=agent_uuid,
                api_key="",
                status="active",
                label=label,
                parent_agent_id=parent_agent_id,
                spawn_reason=spawn_reason,
                thread_id=thread_id,
                thread_position=thread_position,
            )

        if not identity:
            identity_metadata = {
                "source": "lazy_creation",
                "created_at": datetime.now(timezone.utc).isoformat(),
                "total_updates": 0,  # Initialize counter for persistence
                "thread_id": thread_id,
                "thread_position": thread_position,
                "node_index": thread_position,  # AgentMetadata uses node_index
            }
            if onboard_origin is not None:
                identity_metadata["onboard_origin"] = normalize_onboard_origin(
                    onboard_origin
                )
                if onboard_origin_basis is not None:
                    identity_metadata["onboard_origin_basis"] = (
                        normalize_onboard_origin_basis(onboard_origin_basis)
                    )
            if public_agent_id and public_agent_id != agent_uuid:
                identity_metadata["public_agent_id"] = public_agent_id
                identity_metadata["agent_id"] = public_agent_id
            if structured_id:
                identity_metadata["structured_id"] = structured_id
            if label:
                identity_metadata["label"] = label
            if model_type:
                identity_metadata["model_type"] = model_type
            if client_hint:
                identity_metadata["client_hint"] = client_hint
            await db.upsert_identity(
                agent_id=agent_uuid,
                api_key_hash="",
                parent_agent_id=parent_agent_id,
                spawn_reason=spawn_reason,
                metadata=identity_metadata,
            )
            identity = await db.get_identity(agent_uuid)

            # Match resolution.py's fresh-mint registration: durable rows
            # alone do not make a nameless identity visible to the runtime
            # registry used by metrics and strict check-ins. Register before
            # the next await, and never overwrite an existing cache entry.
            # Do NOT hydrate older/partial or nonactive rows here: check-ins
            # have already run their lifecycle gate before calling us.
            if fresh_agent and getattr(identity, "status", None) == "active":
                from src.agent_metadata_persistence import register_minted_agent_in_dict

                register_minted_agent_in_dict(
                    agent_uuid,
                    status="active",
                    label=label,
                    public_agent_id=public_agent_id,
                    structured_id=structured_id,
                    parent_agent_id=parent_agent_id,
                    spawn_reason=spawn_reason,
                    thread_id=thread_id,
                    node_index=thread_position or 1,
                )

        # Create session binding once we have a durable identity row.
        if identity:
            from .session import attach_oauth_bind_ip_ua, oauth_bare_key_disallowed
            from .shared import make_client_session_id
            _persist_session_id = (
                make_client_session_id(agent_uuid)
                if oauth_bare_key_disallowed(session_key)
                else session_key
            )
            client_info = attach_oauth_bind_ip_ua(
                _persist_session_id,
                {"agent_id": agent_uuid, "agent_uuid": agent_uuid, "lazy_created": True},
            )
            if public_agent_id and public_agent_id != agent_uuid:
                client_info["public_agent_id"] = public_agent_id
            created = await db.create_session(
                session_id=_persist_session_id,
                identity_id=identity.identity_id,
                expires_at=datetime.now() + timedelta(hours=GovernanceConfig.SESSION_TTL_HOURS),
                client_type="mcp",
                client_info=client_info,
            )
            # create_session uses conditional ON CONFLICT (session_id) DO UPDATE
            # (reclaiming only inactive or expired rows), so a False return means
            # an active, unexpired row for _persist_session_id already existed.
            # That is benign when it maps to the same identity (a re-persist),
            # but a divergent identity is a PG-layer session collision — the
            # S21-a ghost-fork shape at the durable layer. The Redis guard
            # (_redis_slot_blocks_overwrite) caught this for the cache; the PG
            # path was silent. Surface it (observability only — the agent_uuid
            # was already decided upstream, so we do not change control flow here;
            # the atomic guard in the Phase 1 session-binding mirror is where the
            # block is enforced). See redis-retirement-phase-1-plan.md.
            if not created:
                try:
                    existing = await db.get_session(_persist_session_id)
                    existing_uuid = getattr(existing, "agent_id", None) if existing else None
                    if existing_uuid and existing_uuid != agent_uuid:
                        # The identifying UUIDs go to the structured broadcast
                        # event (durable audit channel), NOT the clear-text log:
                        # logging a DB-sourced identity value trips CodeQL
                        # py/clear-text-logging-sensitive-data. The log stays
                        # identifier-free; the detail rides the
                        # pg_session_collision event, same pattern as
                        # resident_fork_detected / identity_hijack_suspected.
                        logger.warning(
                            "[S21A_PG_SESSION_COLLISION] session_key already bound "
                            "to a different identity at the PG layer — refusing to "
                            "overwrite (detail in pg_session_collision event)"
                        )
                        b = _broadcaster()
                        if b is not None:
                            try:
                                await b.broadcast_event(
                                    event_type="pg_session_collision",
                                    agent_id=agent_uuid,
                                    payload={
                                        "existing_agent_id": existing_uuid,
                                        "incoming_agent_id": agent_uuid,
                                    },
                                )
                            except Exception as _be:
                                logger.debug(f"pg_session_collision broadcast failed: {_be}")
                except Exception as _e:
                    logger.debug(f"PG session collision check skipped: {_e}")

        logger.info(f"Lazy-persisted agent on first work: {agent_uuid[:8]}...")
        return True

    except Exception as e:
        logger.warning(f"Failed to persist agent: {e}")
        return False

# =============================================================================
# LABEL MANAGEMENT
# =============================================================================

def drop_stale_display_name(meta, label: str) -> None:
    """Make a newly set label the name every reader displays.

    ``display_name`` is not an AgentMetadata field and is never persisted.
    Its one writer is the ``Agent_<uuid8>`` name a knowledge write gives an
    agent with no meaningful label
    (knowledge/handlers._check_display_name_required), which sets
    display_name, label and auto_label together, in memory. Readers prefer
    display_name to label (support/agent_auth.compute_agent_signature, the
    knowledge display payload, services/runtime_queries), so after that
    auto-name a claim that updated only the label went on displaying
    ``Agent_<uuid8>``, and label_source went on reading ``auto`` because the
    displayed name still equalled auto_label. Clearing it leaves the agent
    as one that was never auto-named: the claimed label is displayed and
    label_source reads ``claimed``. The cold-start loader never restores
    display_name, so a restart already had this effect.

    Any non-``None`` ``display_name`` here means "auto-named" -- it has
    exactly one writer, above -- so its call site (``set_agent_label_resolved``,
    after the collision-rename already picked the label actually applied)
    always represents a real claim and must always clear it. The ``label``
    parameter used to gate that: skip clearing when ``display_name`` already
    equalled the incoming ``label``. That is reachable, not just theoretical
    -- a collision rename appends this agent's OWN uuid8
    (``f"{label}_{agent_uuid[:8]}"``), which is exactly how the auto-name was
    built, so claiming a taken name can resolve to a string identical to the
    stale auto-name (e.g. claim ``"Agent"``, collide, land on
    ``"Agent_<uuid8>"`` -- the same string ``_check_display_name_required``
    already wrote). The old guard read that coincidence as "nothing to
    clear" and left ``label_source`` reading ``auto`` for a name the caller
    just claimed (2026-09-27 review finding 2 -- fixed 2026-09-27). A
    collision rename no longer lands on that string (``_collision_label``
    takes a longer suffix when ``{label}_{uuid8}`` equals a recorded auto
    label), but a claim of the exact string ``Agent_<uuid8>`` still does, so
    the clear stays unconditional.

    ``auto_label`` is cleared in the same branch, for the same reason.
    ``label_source_for`` (services/identity_payloads.py) reads ``auto``
    whenever the displayed label still equals ``auto_label``, and the
    knowledge write that sets this in-memory ``display_name`` sets
    ``auto_label`` in the exact same call (knowledge/handlers.
    _check_display_name_required) -- they are one event's two fields, not
    two independent facts. Clearing only ``display_name`` left
    ``compute_agent_signature``'s fallback (``display_name or label``) read
    the just-applied ``label`` instead, which in the same collision
    coincidence above still equals the stale ``auto_label`` --
    ``label_source`` kept reading ``auto`` even after the ``display_name``
    fix. A mint-time ``auto_label`` (persisted to ``core.identities.metadata``,
    "written once ... and never updated" -- agent_metadata_model.py) is never
    reachable here: it does not set ``display_name``, so this function is a
    no-op for it and it is untouched, exactly as documented.
    """
    if getattr(meta, "display_name", None) is not None:
        meta.display_name = None
        meta.auto_label = None


async def set_agent_label(agent_uuid: str, label: str, session_key: Optional[str] = None) -> bool:
    """Set display name for an agent. ``True`` iff the write succeeded.

    ⛔The label written may DIFFER from the one requested: a collision with
    another active agent renames this one, ordinarily to ``{label}_{uuid8}``
    and sometimes to a longer uuid suffix (``_collision_label``). A bool cannot
    express that, and callers that read "success" as "I got the name I asked
    for" reported the requested label back to the agent while the database
    held the renamed one. Use ``set_agent_label_resolved`` when the answer
    feeds a response.
    """
    return await set_agent_label_resolved(agent_uuid, label, session_key) is not None


async def set_agent_label_resolved(
    agent_uuid: str, label: str, session_key: Optional[str] = None
) -> Optional[str]:
    """Set the display name and return the label ACTUALLY applied, or ``None``.

    Identical to ``set_agent_label`` except that a collision rename is
    observable. The rename is silent by construction -- the caller asks for
    ``Doctor`` and the row becomes ``Doctor_7dea7dcb`` -- and every resident
    surface resolves by exact label, so a renamed resident drops out of the
    dashboard and the tag audit while the row that took its name is presented
    in its place. Returning the applied label is what lets the mint response
    say so instead of echoing the request back.

    This is a simple UPDATE, not identity resolution.
    Label uniqueness is NOT enforced - duplicates get UUID suffix.

    If agent is not yet persisted (lazy creation), this will persist it first.
    """
    if not agent_uuid or not label:
        return None

    try:
        # Ensure agent is persisted before setting label (lazy creation support)
        if session_key:
            await ensure_agent_persisted(agent_uuid, session_key)

        db = get_db()
        identity_record = await db.get_identity(agent_uuid)
        existing_metadata = getattr(identity_record, "metadata", None) or {}
        existing_public_agent_id = _metadata_public_agent_id(existing_metadata)

        # Check for duplicate labels.
        # Resident-fork detector (ontology plan.md §S5 — inverted 2026-04-23):
        # Under ontology v2 a resident restart is expected to declare
        # parent_agent_id=<existing_uuid>. The event fires only when a
        # persistent-tagged collision occurs *without* that lineage
        # declaration — i.e., a silent/unlineaged fork. Lineage-declared
        # restarts log at INFO and rename silently. The rename still happens
 # (can't block onboard). "Pattern —
        # Substrate-Earned Identity".
        structured: Optional[str] = None
        existing = await _find_agent_by_label(label)
        if existing and existing != agent_uuid:
            # The structured id is generated below when missing (a fresh mint
            # has none yet); settle it first, so the rename can avoid it.
            structured = _ensure_structured_id(agent_uuid)
            # {label}_{uuid8}, unless that reproduces a label the server
            # recorded for this agent (then a longer suffix).
            new_label = await _collision_label(
                label, agent_uuid, existing_metadata, also_avoid=structured
            )
            existing_is_resident = await db.agent_has_tag(existing, "persistent")

            # Resolve new agent's declared lineage. existing_metadata above
            # is the new-agent's own identity metadata (keyed by agent_uuid
            # at line 452), despite the misleading "existing_" prefix.
            declared_parent: Optional[str] = None
            if isinstance(existing_metadata, dict):
                dp = existing_metadata.get("parent_agent_id")
                if isinstance(dp, str) and dp:
                    declared_parent = dp
            if declared_parent is None:
                try:
                    meta_map = getattr(mcp_server, "agent_metadata", None)
                    meta = meta_map.get(agent_uuid) if meta_map else None
                    dp = getattr(meta, "parent_agent_id", None) if meta else None
                    if isinstance(dp, str) and dp:
                        declared_parent = dp
                except Exception:
                    pass
            lineage_declared = declared_parent == existing

            if existing_is_resident and not lineage_declared:
                logger.warning(
                    "[RESIDENT_FORK] unlineaged collision on persistent agent %s: "
                    "fresh onboard minted %s with label %r and parent_agent_id=%r "
                    "(expected %s). Renaming to %r. Under v2 ontology a resident "
                    "restart declares parent_agent_id=<existing_uuid>; missing "
                    "lineage suggests rotation wipe, anchor corruption, or "
 "misconfigured bootstrap. "
                    "§'Pattern — Substrate-Earned Identity'.",
                    existing[:8], agent_uuid[:8], label, declared_parent,
                    existing[:8], new_label,
                )
                b = _broadcaster()
                if b is not None:
                    try:
                        await b.broadcast_event(
                            event_type="resident_fork_detected",
                            agent_id=agent_uuid,
                            payload={
                                "existing_agent_id": existing,
                                "label": label,
                                "new_label": new_label,
                                "declared_parent": declared_parent,
                            },
                        )
                    except Exception as e:
                        logger.warning(
                            f"[RESIDENT_FORK] broadcast_event failed: {e}"
                        )
            elif existing_is_resident and lineage_declared:
                logger.info(
                    "[RESIDENT_LINEAGE] restart of persistent agent %s by %s "
                    "with declared parent — expected. Renaming to %r.",
                    existing[:8], agent_uuid[:8], new_label,
                )
            else:
                # The incumbent is NOT a resident. Ordinarily unremarkable --
                # 199 of the 201 suffixed resident-prefixed labels measured on
                # 2026-08-26 are duplicates correctly taking the suffix.
                #
                # But when the requested label is on the deployment's roster,
                # the operator has declared that name reserved for a resident,
                # and the row being renamed is very likely the resident itself:
                # this is what a registration collides with when a name is
                # added to the roster AFTER something else already took it.
                # Renaming here is still the right local move -- the incumbent
                # may be a legitimate agent a human deliberately named, and
                # mutating it as a side effect of someone else's onboard would
                # be worse -- but it must not be an INFO line nobody reads.
                try:
                    from src.grounding.class_indicator import KNOWN_RESIDENT_LABELS
                    roster_reserved = label in KNOWN_RESIDENT_LABELS
                except Exception:
                    roster_reserved = False
                if roster_reserved:
                    logger.warning(
                        "[RESIDENT_LABEL_TAKEN] %r is on this deployment's "
                        "UNITARES_RESIDENTS roster but is already held by "
                        "active agent %s, which is not a resident. Minting %s "
                        "as %r instead. If %s is the resident, it will not "
                        "match the roster label. Remedy: archive or rename the "
                        "incumbent to free the name, then bootstrap again.",
                        label, existing[:8], agent_uuid[:8], new_label,
                        agent_uuid[:8],
                    )
                else:
                    logger.info(f"Label collision, using: {new_label}")
            label = new_label

        # Update agent label using the proper backend method
        success = await db.update_agent_fields(agent_uuid, label=label)

        if success:
            # Sync label to runtime cache so compute_agent_signature can find it
            structured_id = None
            public_agent_id = existing_public_agent_id
            try:
                if agent_uuid in mcp_server.agent_metadata:
                    meta = mcp_server.agent_metadata[agent_uuid]
                    meta.label = label
                    drop_stale_display_name(meta, label)

                    _ensure_structured_id(agent_uuid)

                    structured_id = getattr(meta, "structured_id", None)
                    if not public_agent_id:
                        public_agent_id = getattr(meta, "public_agent_id", None)
                    if not public_agent_id:
                        public_agent_id = existing_public_agent_id or structured_id
                    if public_agent_id and getattr(meta, "public_agent_id", None) != public_agent_id:
                        meta.public_agent_id = public_agent_id
                    logger.info(f"Synced label '{label}' to existing cache entry for {agent_uuid[:8]}")
                else:
                    # Agent not in cache yet - create proper AgentMetadata entry
                    # Import the real AgentMetadata class to avoid missing attribute errors
                    from src.agent_state import AgentMetadata
                    now = datetime.now(timezone.utc).isoformat()
                    meta = AgentMetadata(
                        agent_id=agent_uuid,
                        status='active',
                        created_at=now,
                        last_update=now,
                        public_agent_id=public_agent_id,
                    )
                    meta.label = label  # Set label after creation
                    meta.agent_uuid = agent_uuid  # Set UUID attribute

                    # Generate structured_id (three-tier identity model v2.5.0+)
                    try:
                        from ..support.naming_helpers import detect_interface_context, generate_structured_id
                        from ..context import get_context_client_hint
                        context = detect_interface_context()
                        existing_ids = [
                            getattr(m, 'structured_id', None)
                            for m in mcp_server.agent_metadata.values()
                            if getattr(m, 'structured_id', None)
                        ]
                        # Reuse the id the rename avoided, if one was
                        # predicted: the generator reads the date, so a
                        # second call can differ across midnight.
                        meta.structured_id = structured or generate_structured_id(
                            context=context,
                            existing_ids=existing_ids,
                            client_hint=get_context_client_hint(),
                            agent_uuid=agent_uuid
                        )
                        logger.info(f"Generated structured_id: {meta.structured_id}")
                    except Exception as e:
                        logger.debug(f"Could not generate structured_id: {e}")

                    structured_id = getattr(meta, "structured_id", None)
                    if not public_agent_id:
                        public_agent_id = existing_public_agent_id or structured_id
                    if public_agent_id:
                        meta.public_agent_id = public_agent_id
                    mcp_server.agent_metadata[agent_uuid] = meta
                    logger.info(f"Created cache entry with label '{label}' for {agent_uuid[:8]}")

                # Also update session binding cache so get_or_create_session_identity returns correct label
                try:
                    from .shared import _session_identities
                    for session_key, binding in _session_identities.items():
                        if binding.get("bound_agent_id") == agent_uuid or binding.get("agent_uuid") == agent_uuid:
                            binding["agent_label"] = label
                            if public_agent_id:
                                binding["public_agent_id"] = public_agent_id
                                binding["display_agent_id"] = binding.get("display_agent_id") or public_agent_id
                            logger.debug("Updated session binding label")
                except Exception as e:
                    logger.debug(f"Could not update session binding cache: {e}")
            except Exception as e:
                logger.warning(f"Runtime cache sync failed: {e}")

            # Sync label + public identity handles into core.identities.metadata
            try:
                if identity_record:
                    identity_metadata = {"label": label}
                    if structured_id:
                        identity_metadata["structured_id"] = structured_id
                    public_to_persist = public_agent_id or existing_public_agent_id
                    if public_to_persist:
                        identity_metadata["public_agent_id"] = public_to_persist
                        identity_metadata["agent_id"] = public_to_persist
                    await db.upsert_identity(
                        agent_id=agent_uuid,
                        api_key_hash="",
                        metadata=identity_metadata,
                    )
            except Exception as e:
                logger.debug(f"Could not sync identity metadata after label update: {e}")

            # Invalidate any other cached data
            redis = _get_redis()
            if redis:
                try:
                    from src.cache import get_metadata_cache
                    await get_metadata_cache().invalidate(agent_uuid)
                except Exception:
                    pass

        return label if success else None

    except Exception as e:
        logger.warning(f"Failed to set label: {e}")
        return None
