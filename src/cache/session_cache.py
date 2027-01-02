"""
Session cache: session_id -> agent_id bindings.

Provides persistent session binding that survives server restarts.
Falls back to in-memory cache if Redis is unavailable.

Redis keys:
- session:{session_id} -> JSON {agent_id, bound_at, api_key_hash, bind_count}
"""

from __future__ import annotations

import asyncio
import inspect
import json
from datetime import datetime, timedelta, timezone
from typing import Optional, Dict, Any

from .redis_client import get_redis, is_redis_enabled
from src.logging_utils import get_logger

logger = get_logger(__name__)

_SESSION_UNBOUND_TOMBSTONE_UUID = "00000000-0000-0000-0000-000000000000"
_REDIS_TOMBSTONE_SCRUB_TIMEOUT = 0.25
_REDIS_OP_TIMEOUT = 1.0
_REDIS_SCAN_TIMEOUT = 2.0

_PG_SESSION_OP_TIMEOUT = 2.0
# Callers such as src/mcp_handlers/identity/handlers.py:729 wrap
# SessionCache.get() in a 1.0s _REDIS_WRITE_TIMEOUT. Bound SessionCache.get()'s
# PostgreSQL read + conditional heal inside a 0.75s total budget so it returns
# cleanly before the outer 1.0s caller timeout cancels it.
_PG_SESSION_CACHE_GET_TIMEOUT = 0.75


def _pg_session_read_enabled() -> bool:
    try:
        from config.governance_config import session_mirror_apply_enabled

        return bool(session_mirror_apply_enabled())
    except Exception:
        return True


def _pg_session_write_enabled() -> bool:
    try:
        from config.governance_config import (
            session_mirror_apply_enabled,
            session_mirror_shadow_enabled,
        )

        return bool(session_mirror_shadow_enabled() or session_mirror_apply_enabled())
    except Exception:
        return True


def is_session_tombstone(row: Optional[Dict[str, Any]]) -> bool:
    """Return True iff ``row`` represents a live PG unbind tombstone."""
    if not isinstance(row, dict):
        return False
    if row.get("tombstone") is True:
        return True
    uuid_val = str(row.get("agent_uuid") or row.get("agent_id") or "")
    return uuid_val == _SESSION_UNBOUND_TOMBSTONE_UUID


def fn_accepts_kwarg(fn: Any, kwarg: str) -> bool:
    """Return True iff callable ``fn`` accepts keyword argument ``kwarg`` (or **kwargs).

    Inspects underlying ``side_effect`` callables on ``unittest.mock`` doubles
    so ``AsyncMock(side_effect=lambda sk: ...)`` is not misidentified as
    accepting arbitrary kwargs, and avoids passing optional kwargs to plain
    unconfigured ``MagicMock``/``AsyncMock`` doubles.
    """
    try:
        side_effect = getattr(fn, "side_effect", None)
        if callable(side_effect):
            fn = side_effect
        elif hasattr(fn, "_mock_name") or hasattr(fn, "assert_awaited"):
            spec = getattr(fn, "_spec_class", None)
            if spec is None:
                return False
        params = inspect.signature(fn).parameters
        return kwarg in params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
    except Exception:
        return False


def _db_supports_cas_delete() -> bool:
    """Return True iff the active DB's delete_session_binding accepts CAS kwargs."""
    try:
        from src.db import get_db

        db = get_db()
        del_fn = getattr(db, "delete_session_binding", None)
        if not callable(del_fn):
            return False
        return fn_accepts_kwarg(del_fn, "expected_agent_uuid") and fn_accepts_kwarg(
            del_fn, "expected_bound_at"
        )
    except Exception:
        return False


def _db_supports_tombstone_delete() -> bool:
    """Return True iff the active DB's delete_session_binding accepts tombstone_ttl_seconds."""
    try:
        from src.db import get_db

        db = get_db()
        del_fn = getattr(db, "delete_session_binding", None)
        return callable(del_fn) and fn_accepts_kwarg(del_fn, "tombstone_ttl_seconds")
    except Exception:
        return False


async def scrub_stale_redis_session_key(session_id: str) -> None:
    """Best-effort bounded scrub of a stale Redis key shadowed by a PG tombstone."""
    if not is_redis_enabled():
        return
    try:
        redis = await asyncio.wait_for(get_redis(), timeout=_REDIS_TOMBSTONE_SCRUB_TIMEOUT)
        if redis is not None:
            await asyncio.wait_for(
                redis.delete(f"{SESSION_PREFIX}{session_id}"),
                timeout=_REDIS_TOMBSTONE_SCRUB_TIMEOUT,
            )
    except Exception:
        pass


async def _pg_delete_session_binding_status(
    session_id: str,
    *,
    expected_agent_uuid: Optional[str] = None,
    expected_bound_at: Optional[datetime] = None,
    tombstone_ttl_seconds: Optional[int] = None,
) -> str:
    """Delete (or tombstone when Redis is enabled) a session binding in PostgreSQL.

    Returns:
      - ``"deleted"``: PG deleted or tombstoned the binding row.
      - ``"absent"``: PG was reachable and confirmed no matching row existed.
      - ``"error"``: PG deletion failed, timed out, or backend lacked delete_session_binding.
    """
    try:
        from src.db import get_db

        db = get_db()
        del_fn = getattr(db, "delete_session_binding", None)
        if not callable(del_fn):
            return "error"
        kwargs: Dict[str, Any] = {}
        if expected_agent_uuid is not None and expected_bound_at is not None:
            kwargs["expected_agent_uuid"] = expected_agent_uuid
            kwargs["expected_bound_at"] = expected_bound_at
        if tombstone_ttl_seconds is not None and fn_accepts_kwarg(del_fn, "tombstone_ttl_seconds"):
            kwargs["tombstone_ttl_seconds"] = int(tombstone_ttl_seconds)
        res = del_fn(session_id, **kwargs)
        deleted = (
            await asyncio.wait_for(res, timeout=_PG_SESSION_OP_TIMEOUT)
            if inspect.isawaitable(res)
            else res
        )
        return "deleted" if bool(deleted) else "absent"
    except Exception as e:
        logger.debug(f"PostgreSQL session binding delete skipped ({type(e).__name__})")
        return "error"


async def _pg_delete_session_binding(
    session_id: str,
    *,
    expected_agent_uuid: Optional[str] = None,
    expected_bound_at: Optional[datetime] = None,
    tombstone_ttl_seconds: Optional[int] = None,
) -> bool:
    """Delete (or tombstone when Redis is enabled) a session binding in PostgreSQL."""
    return (
        await _pg_delete_session_binding_status(
            session_id,
            expected_agent_uuid=expected_agent_uuid,
            expected_bound_at=expected_bound_at,
            tombstone_ttl_seconds=tombstone_ttl_seconds,
        )
    ) == "deleted"

# Key prefix for session bindings
SESSION_PREFIX = "session:"

# In-memory fallback cache
_fallback_cache: Dict[str, Dict[str, Any]] = {}

# Process-local last-observed PostgreSQL row coordinates per session_key:
# (agent_uuid, bound_at_utc). Used exclusively for zero-clock exact-row CAS
# (expected_agent_uuid, expected_bound_at) when healing a failed non-mint_guard
# rebind after a transient PostgreSQL write error.
_observed_pg_rows: Dict[str, tuple[str, datetime]] = {}
_MAX_OBSERVED_PG_ROWS = 4096

# Prune fallback cache every N operations to prevent unbounded growth
_FALLBACK_PRUNE_INTERVAL = 50
_FALLBACK_MAX_AGE_SECONDS = 86400  # 24 hours
_fallback_op_counter = 0


def _prune_fallback_cache() -> None:
    """Remove stale entries from in-memory fallback cache."""
    global _fallback_op_counter
    _fallback_op_counter += 1
    if _fallback_op_counter < _FALLBACK_PRUNE_INTERVAL:
        return
    _fallback_op_counter = 0

    now = datetime.now(timezone.utc)
    stale = []
    for sid, data in _fallback_cache.items():
        expires_at = data.get("expires_at")
        if expires_at:
            try:
                if datetime.fromisoformat(expires_at) <= now:
                    stale.append(sid)
                continue
            except (ValueError, TypeError):
                stale.append(sid)
                continue
        bound_at = data.get("bound_at")
        if bound_at:
            try:
                age = (now - datetime.fromisoformat(bound_at)).total_seconds()
                if age > _FALLBACK_MAX_AGE_SECONDS:
                    stale.append(sid)
            except (ValueError, TypeError):
                stale.append(sid)
        else:
            stale.append(sid)
    for sid in stale:
        del _fallback_cache[sid]
    if stale:
        logger.debug(f"Pruned {len(stale)} stale sessions from fallback cache")


def _parse_utc_timestamp(value: Any) -> Optional[datetime]:
    """Parse a datetime or ISO-8601 string into an aware UTC datetime."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
        except (ValueError, TypeError):
            return None
    return None


def record_observed_pg_binding(
    session_id: str,
    agent_uuid: Optional[str],
    bound_at: Any,
) -> None:
    """Record the exact PostgreSQL (agent_uuid, bound_at) last observed in this process."""
    if not session_id or not agent_uuid:
        return
    parsed_bound_at = _parse_utc_timestamp(bound_at)
    if parsed_bound_at is None:
        return
    _observed_pg_rows[session_id] = (str(agent_uuid), parsed_bound_at)
    while len(_observed_pg_rows) > _MAX_OBSERVED_PG_ROWS:
        _observed_pg_rows.pop(next(iter(_observed_pg_rows)), None)


def get_observed_pg_binding(session_id: str) -> Optional[tuple[str, datetime]]:
    """Return the last observed PostgreSQL (agent_uuid, bound_at) for session_id."""
    return _observed_pg_rows.get(session_id)


def clear_observed_pg_binding(session_id: str) -> None:
    """Forget any observed PostgreSQL row coordinates for session_id."""
    _observed_pg_rows.pop(session_id, None)


_UNSET: Any = object()


def snapshot_prior_pg_coords(session_id: str) -> tuple[Optional[str], Optional[datetime]]:
    """Capture exact prior PostgreSQL (agent_uuid, bound_at) BEFORE a write awaits PG.

    If an armed failed-rebind fallback already exists for ``session_id``, return its
    recorded prior coordinates verbatim (or ``(None, None)`` if unknown — never
    falling through to ``_observed_pg_rows``). Otherwise return the last observed
    PostgreSQL row coordinates or ``(None, None)``.
    """
    existing = _fallback_cache.get(session_id)
    if isinstance(existing, dict) and existing.get("pg_write_failed"):
        fb_prior_uuid = existing.get("prior_pg_agent_uuid")
        fb_prior_bound_at = _parse_utc_timestamp(existing.get("prior_pg_bound_at"))
        if fb_prior_uuid and fb_prior_bound_at is not None:
            return str(fb_prior_uuid), fb_prior_bound_at
        return None, None
    obs = _observed_pg_rows.get(session_id)
    if obs is not None:
        return obs
    return None, None


def _resolve_prior_pg_coords(
    session_id: str,
    *,
    prior_pg_agent_uuid: Optional[str] = None,
    prior_pg_bound_at: Optional[Any] = None,
    existing_fallback: Optional[Dict[str, Any]] = None,
    prior_pg_snapshot: Any = _UNSET,
) -> tuple[Optional[str], Optional[datetime]]:
    """Resolve prior PostgreSQL row coordinates for exact-row CAS heal."""
    if prior_pg_snapshot is not _UNSET:
        if (
            isinstance(prior_pg_snapshot, tuple)
            and len(prior_pg_snapshot) == 2
            and prior_pg_snapshot[0]
            and prior_pg_snapshot[1] is not None
        ):
            parsed = _parse_utc_timestamp(prior_pg_snapshot[1])
            if parsed is not None:
                return str(prior_pg_snapshot[0]), parsed
        return None, None
    if prior_pg_agent_uuid and prior_pg_bound_at is not None:
        parsed = _parse_utc_timestamp(prior_pg_bound_at)
        if parsed is not None:
            return str(prior_pg_agent_uuid), parsed
    if isinstance(existing_fallback, dict) and existing_fallback.get("pg_write_failed"):
        fb_prior_uuid = existing_fallback.get("prior_pg_agent_uuid")
        fb_prior_bound_at = _parse_utc_timestamp(existing_fallback.get("prior_pg_bound_at"))
        if fb_prior_uuid and fb_prior_bound_at is not None:
            return str(fb_prior_uuid), fb_prior_bound_at
        return None, None
    obs = _observed_pg_rows.get(session_id)
    if obs is not None:
        return obs
    return None, None


def bind_in_memory_fallback(
    session_id: str,
    agent_id: str,
    *,
    display_agent_id: Optional[str] = None,
    label: Optional[str] = None,
    spawn_reason: Optional[str] = None,
    bind_ip_ua: Optional[str] = None,
    trajectory_required: bool = False,
    ttl: Optional[int] = None,
    pg_write_failed: bool = False,
    prior_pg_agent_uuid: Optional[str] = None,
    prior_pg_bound_at: Optional[Any] = None,
    prior_pg_snapshot: Any = _UNSET,
) -> None:
    """Pure in-memory fallback bind (zero Redis/PG I/O) for transient PG write failures."""
    _prune_fallback_cache()
    now = datetime.now(timezone.utc)
    if ttl is None:
        try:
            from config.governance_config import GovernanceConfig
            ttl = int(GovernanceConfig.SESSION_TTL_SECONDS)
        except Exception:
            ttl = _FALLBACK_MAX_AGE_SECONDS
    existing = _fallback_cache.get(session_id)
    bind_count = (existing.get("bind_count", 0) + 1) if isinstance(existing, dict) else 1
    now_iso = now.isoformat()
    data: Dict[str, Any] = {
        "agent_id": agent_id,
        "bound_at": now_iso,
        "written_at": now_iso,
        "expires_at": (now + timedelta(seconds=max(1, int(ttl)))).isoformat(),
        "api_key_hash": "",
        "bind_count": bind_count,
        "pg_write_failed": bool(pg_write_failed),
    }
    if pg_write_failed:
        resolved_uuid, resolved_bound_at = _resolve_prior_pg_coords(
            session_id,
            prior_pg_agent_uuid=prior_pg_agent_uuid,
            prior_pg_bound_at=prior_pg_bound_at,
            existing_fallback=existing if isinstance(existing, dict) else None,
            prior_pg_snapshot=prior_pg_snapshot,
        )
        if resolved_uuid and resolved_bound_at is not None:
            data["prior_pg_agent_uuid"] = resolved_uuid
            data["prior_pg_bound_at"] = resolved_bound_at.isoformat()
    if display_agent_id:
        data["display_agent_id"] = display_agent_id
    if label:
        data["label"] = label
    if spawn_reason:
        data["spawn_reason"] = spawn_reason
    if bind_ip_ua:
        data["bind_ip_ua"] = bind_ip_ua
    if trajectory_required:
        data["trajectory_required"] = True
    _fallback_cache[session_id] = data


def _merge_pg_write_failed_meta(
    session_id: str,
    data: Dict[str, Any],
    *,
    pg_write_failed: bool = False,
    prior_pg_snapshot: Any = _UNSET,
) -> Dict[str, Any]:
    """Copy ``data`` for ``_fallback_cache`` while preserving failed-PG-rebind
    recovery metadata (``pg_write_failed``, ``written_at``, ``expires_at``,
    ``prior_pg_agent_uuid``, ``prior_pg_bound_at``).

    Never mutates ``data`` (which may be serialized to Redis), and never lets
    an optional Redis mirror write erase an armed ``pg_write_failed`` marker
    for the same ``(session_id, agent_id)``.
    """
    merged = dict(data)
    prior = _fallback_cache.get(session_id)
    same_prior = (
        isinstance(prior, dict)
        and prior.get("agent_id") == merged.get("agent_id")
    )
    if pg_write_failed or (same_prior and prior.get("pg_write_failed")):
        merged["pg_write_failed"] = True
        merged["written_at"] = (
            (prior.get("written_at") if same_prior else None)
            or (prior.get("bound_at") if same_prior else None)
            or merged.get("written_at")
            or merged.get("bound_at")
            or datetime.now(timezone.utc).isoformat()
        )
        resolved_uuid, resolved_bound_at = _resolve_prior_pg_coords(
            session_id,
            prior_pg_agent_uuid=merged.get("prior_pg_agent_uuid"),
            prior_pg_bound_at=merged.get("prior_pg_bound_at"),
            existing_fallback=prior if isinstance(prior, dict) else None,
            prior_pg_snapshot=prior_pg_snapshot,
        )
        if resolved_uuid and resolved_bound_at is not None:
            merged["prior_pg_agent_uuid"] = resolved_uuid
            merged["prior_pg_bound_at"] = resolved_bound_at.isoformat()
        else:
            merged.pop("prior_pg_agent_uuid", None)
            merged.pop("prior_pg_bound_at", None)
        if "expires_at" not in merged and same_prior and prior.get("expires_at"):
            merged["expires_at"] = prior["expires_at"]
    return merged


def clear_in_memory_fallback(session_id: str) -> None:
    """Clear any in-memory fallback entry once a PG write or unbind succeeds."""
    _fallback_cache.pop(session_id, None)


async def _pg_get_session_binding_raw(
    session_id: str,
    *,
    timeout: float = _PG_SESSION_OP_TIMEOUT,
    include_tombstone: bool = False,
) -> tuple[Optional[Dict[str, Any]], bool]:
    """Read a live PG binding normalized with BOTH ``agent_uuid`` and ``agent_id``.

    Returns ``(binding_or_none, ok)`` so callers can distinguish a clean miss
    ``(None, True)`` from a lookup error/timeout ``(None, False)`` and fail
    closed rather than falling back to a superseded binding. When
    ``include_tombstone=True`` and PG holds a live unbind tombstone, returns
    ``({"session_key": ..., "agent_uuid": NIL_UUID, "tombstone": True, ...}, True)``.
    """
    try:
        from src.db import get_db

        db = get_db()
        get_fn = getattr(db, "get_session_binding", None)
        if not callable(get_fn):
            return None, False
        if include_tombstone and fn_accepts_kwarg(get_fn, "include_tombstone"):
            res = get_fn(session_id, include_tombstone=True)
        else:
            res = get_fn(session_id)
        row = (
            await asyncio.wait_for(res, timeout=timeout)
            if inspect.isawaitable(res)
            else res
        )
        if not isinstance(row, dict) or not row.get("agent_uuid"):
            return None, True
        if is_session_tombstone(row):
            if include_tombstone:
                return {
                    "session_key": row.get("session_key", session_id),
                    "agent_uuid": _SESSION_UNBOUND_TOMBSTONE_UUID,
                    "tombstone": True,
                    "bound_at": row.get("bound_at"),
                    "expires_at": row.get("expires_at"),
                }, True
            return None, True
        normalized = dict(row)
        normalized["agent_id"] = str(row["agent_uuid"])
        if row.get("agent_label") and not normalized.get("label"):
            normalized["label"] = row["agent_label"]
        return normalized, True
    except Exception as e:
        logger.warning(f"[SESSION_HEAL] PostgreSQL binding read failed ({type(e).__name__})")
        return None, False


def _format_pg_binding_for_cache(binding: Dict[str, Any]) -> Dict[str, Any]:
    """Normalize a PostgreSQL binding row for SessionCache.get() callers."""
    out = dict(binding)
    bound_at = out.get("bound_at")
    if hasattr(bound_at, "isoformat"):
        out["bound_at"] = bound_at.isoformat()
    elif bound_at is None:
        out["bound_at"] = ""
    if "agent_id" not in out and out.get("agent_uuid"):
        out["agent_id"] = str(out["agent_uuid"])
    if out.get("agent_label") and not out.get("label"):
        out["label"] = out["agent_label"]
    return out


async def _pg_heal_session_binding(
    session_id: str,
    mem: Dict[str, Any],
    *,
    expected_agent_uuid: str,
    expected_bound_at: datetime,
    timeout: float = _PG_SESSION_OP_TIMEOUT,
) -> str:
    """Atomically heal PostgreSQL ``core.session_bindings`` from an in-process
    failed-rebind fallback entry (``mint_guard=False``) using zero-clock exact
    row-state CAS (``expected_agent_uuid``, ``expected_bound_at``).

    Returns:
      - ``"written"``: PG atomically accepted the exact-row CAS update.
      - ``"rejected"``: PG was reachable and atomically rejected the update
        because an intervening writer already changed the row.
      - ``"error"``: PG write errored or timed out (fallback stays armed).
    """
    try:
        from src.db import get_db

        db = get_db()
        upsert_fn = getattr(db, "upsert_session_binding", None)
        if not callable(upsert_fn):
            return "error"
        init_fn = getattr(db, "init", None)
        if callable(init_fn):
            init_res = init_fn()
            if inspect.isawaitable(init_res):
                await asyncio.wait_for(init_res, timeout=timeout)
        expires_at = _parse_utc_timestamp(mem.get("expires_at"))
        if expires_at is None:
            try:
                from config.governance_config import GovernanceConfig
                ttl = int(GovernanceConfig.SESSION_TTL_SECONDS)
            except Exception:
                ttl = _FALLBACK_MAX_AGE_SECONDS
            expires_at = datetime.now(timezone.utc) + timedelta(seconds=max(1, ttl))
        res = upsert_fn(
            session_id,
            str(mem["agent_id"]),
            display_agent_id=mem.get("display_agent_id"),
            spawn_reason=mem.get("spawn_reason"),
            bind_ip_ua=mem.get("bind_ip_ua"),
            trajectory_required=bool(mem.get("trajectory_required", False)),
            expires_at=expires_at,
            mint_guard=False,
            agent_label=mem.get("label") or mem.get("agent_label"),
            expected_agent_uuid=expected_agent_uuid,
            expected_bound_at=expected_bound_at,
        )
        outcome = (
            await asyncio.wait_for(res, timeout=timeout)
            if inspect.isawaitable(res)
            else res
        )
        if outcome in ("inserted", "updated"):
            return "written"
        if outcome is None or outcome in ("blocked", "stale", False):
            return "rejected"
        return "error"
    except Exception as e:
        logger.warning(f"[SESSION_HEAL] PG rebind heal failed ({type(e).__name__})")
        return "error"


def _fallback_to_binding_dict(session_id: str, mem: Dict[str, Any]) -> Dict[str, Any]:
    """Shape an in-memory fallback entry uniformly for both resolution.py and SessionCache.get()."""
    fb_uuid = str(mem["agent_id"])
    bound_at = mem.get("written_at") or mem.get("bound_at") or ""
    payload: Dict[str, Any] = {
        "session_key": session_id,
        "agent_uuid": fb_uuid,
        "agent_id": fb_uuid,
        "bound_at": bound_at,
        "trajectory_required": bool(mem.get("trajectory_required", False)),
    }
    if mem.get("display_agent_id"):
        payload["display_agent_id"] = mem["display_agent_id"]
        payload["public_agent_id"] = mem["display_agent_id"]
    if mem.get("bind_ip_ua"):
        payload["bind_ip_ua"] = mem["bind_ip_ua"]
    if mem.get("spawn_reason"):
        payload["spawn_reason"] = mem["spawn_reason"]
    label = mem.get("label") or mem.get("agent_label")
    if label:
        payload["label"] = label
        payload["agent_label"] = label
    return payload


async def reconcile_pg_binding_with_fallback(
    session_id: str,
    pg_binding: Dict[str, Any],
    *,
    timeout: float = _PG_SESSION_OP_TIMEOUT,
    heal: bool = True,
    allow_evict_unhealable: bool = True,
) -> tuple[Optional[Dict[str, Any]], str]:
    """Reconcile a live PostgreSQL binding against a failed in-process rebind.

    Uses zero-clock exact row-state CAS (``prior_pg_agent_uuid``,
    ``prior_pg_bound_at``) captured from this process's last observed PG row
    before the failed non-mint_guard rebind — invariant to arbitrary await
    delays and cross-host clock skew:
      1. If no armed ``pg_write_failed`` fallback exists (or PG already matches
         the fallback owner), record the observed PG row coordinates (when
         ``heal=True``) and return ``(pg_binding, "postgres")``.
      2. If ``pg_write_failed`` is armed for a different owner:
         - If prior PG row coordinates are unknown (cold process failed rebind
           without ever observing the prior PG row), fail closed on this read
           with ``(None, "pg_lookup_exception")``, evicting the un-healable
           fallback and recording PG's live ``(pg_uuid, pg_bound_at)`` when
           ``allow_evict_unhealable=True`` so the next retry cleanly resolves
           PostgreSQL without a 24h lockout.
         - If PG already differs from ``(prior_pg_agent_uuid, prior_pg_bound_at)``,
           another writer already committed a newer owner C -> clear stale
           fallback (when ``heal=True``), record C, and return ``(pg_binding, "postgres")``.
         - If PG still matches ``(prior_pg_agent_uuid, prior_pg_bound_at)``:
           * When ``heal=False``, perform NO PostgreSQL writes and return
             ``(binding, "memory_fallback_pending_heal")`` so callers can run
             fingerprint checks and caller-proof admission before mutating PG.
           * When ``heal=True``, run exact CAS ``_pg_heal_session_binding``:
             - ``"written"`` -> clear fallback, return ``(binding, "postgres")``.
             - ``"rejected"`` -> concurrent writer committed C between read and
               heal -> reread PG: live row returns ``(fresh_pg, "postgres")``;
               clean miss returns ``(None, "miss")``; reread error/timeout fails
               closed with ``(None, "pg_lookup_exception")``.
             - ``"error"`` -> PG still unavailable -> honor local fallback
               ``(binding, "memory_fallback")``.
    """
    if session_id.startswith("oauth:"):
        return pg_binding, "postgres"

    pg_uuid = str(pg_binding.get("agent_uuid") or pg_binding.get("agent_id") or "")
    pg_bound_at = _parse_utc_timestamp(pg_binding.get("bound_at"))

    mem = get_in_memory_fallback(session_id)
    if not mem or not mem.get("pg_write_failed"):
        if heal:
            record_observed_pg_binding(session_id, pg_uuid, pg_bound_at)
        return pg_binding, "postgres"

    fb_uuid = str(mem.get("agent_id") or "")
    if not fb_uuid or pg_uuid == fb_uuid:
        if heal:
            _fallback_cache.pop(session_id, None)
            record_observed_pg_binding(session_id, pg_uuid, pg_bound_at)
        return pg_binding, "postgres"

    prior_uuid = mem.get("prior_pg_agent_uuid")
    prior_bound_at = _parse_utc_timestamp(mem.get("prior_pg_bound_at"))
    if not prior_uuid or prior_bound_at is None:
        # Cold process had a failed rebind without prior PG row coordinates and
        # PG now holds a different live owner — fail closed on this read; evict
        # the un-healable fallback when allowed so the next retry resolves PG
        # cleanly instead of locking out for SESSION_TTL.
        if allow_evict_unhealable:
            _fallback_cache.pop(session_id, None)
            record_observed_pg_binding(session_id, pg_uuid, pg_bound_at)
        return None, "pg_lookup_exception"

    if pg_uuid != str(prior_uuid) or pg_bound_at != prior_bound_at:
        # Intervening writer already committed a newer binding (C) in PG.
        if heal:
            _fallback_cache.pop(session_id, None)
            record_observed_pg_binding(session_id, pg_uuid, pg_bound_at)
        return pg_binding, "postgres"

    if not heal:
        return _fallback_to_binding_dict(session_id, mem), "memory_fallback_pending_heal"

    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(0.0, timeout)
    heal_remaining = deadline - loop.time()
    if heal_remaining <= 0:
        return None, "pg_lookup_exception"

    heal_status = await _pg_heal_session_binding(
        session_id,
        mem,
        expected_agent_uuid=str(prior_uuid),
        expected_bound_at=prior_bound_at,
        timeout=heal_remaining,
    )
    if heal_status == "written":
        _fallback_cache.pop(session_id, None)
        if _observed_pg_rows.get(session_id) == (str(prior_uuid), prior_bound_at):
            _observed_pg_rows.pop(session_id, None)
        return _fallback_to_binding_dict(session_id, mem), "postgres"
    if heal_status == "rejected":
        reread_remaining = deadline - loop.time()
        if reread_remaining <= 0:
            return None, "pg_lookup_exception"
        fresh_pg, reread_ok = await _pg_get_session_binding_raw(
            session_id, timeout=reread_remaining,
        )
        if not reread_ok:
            return None, "pg_lookup_exception"
        _fallback_cache.pop(session_id, None)
        if fresh_pg is not None:
            record_observed_pg_binding(
                session_id,
                str(fresh_pg.get("agent_uuid") or fresh_pg.get("agent_id") or ""),
                fresh_pg.get("bound_at"),
            )
            return fresh_pg, "postgres"
        clear_observed_pg_binding(session_id)
        return None, "miss"
    return _fallback_to_binding_dict(session_id, mem), "memory_fallback"


def get_in_memory_fallback(session_id: str) -> Optional[Dict[str, Any]]:
    """Pure in-memory fallback lookup (zero Redis/PG I/O), enforcing TTL."""
    cached = _fallback_cache.get(session_id)
    if not isinstance(cached, dict) or not cached.get("agent_id"):
        return None
    now = datetime.now(timezone.utc)
    expires_at = cached.get("expires_at")
    if expires_at:
        try:
            if datetime.fromisoformat(expires_at) <= now:
                _fallback_cache.pop(session_id, None)
                return None
        except (ValueError, TypeError):
            _fallback_cache.pop(session_id, None)
            return None
    elif cached.get("bound_at"):
        try:
            age = (now - datetime.fromisoformat(cached["bound_at"])).total_seconds()
            if age > _FALLBACK_MAX_AGE_SECONDS:
                _fallback_cache.pop(session_id, None)
                return None
        except (ValueError, TypeError):
            _fallback_cache.pop(session_id, None)
            return None
    return dict(cached)


class SessionCache:
    """
    Session cache with Redis backend and in-memory fallback.

    Thread-safe: All operations are atomic Redis commands or
    protected by GIL (fallback dict).
    """

    async def bind(
        self,
        session_id: str,
        agent_id: str,
        *,
        api_key_hash: Optional[str] = None,
        pg_write_failed: bool = False,
        prior_pg_snapshot: Any = _UNSET,
    ) -> bool:
        """
        Bind session to agent.

        Args:
            session_id: Session identifier
            agent_id: Agent UUID to bind
            api_key_hash: Optional API key hash for validation
            pg_write_failed: When True, preserve failed-PG-rebind recovery
                metadata in the in-memory fallback cache.
            prior_pg_snapshot: Optional pre-write ``(agent_uuid, bound_at)``
                snapshot captured before awaiting PostgreSQL.

        Returns:
            True if binding succeeded
        """
        data = {
            "agent_id": agent_id,
            "bound_at": datetime.now(timezone.utc).isoformat(),
            "api_key_hash": api_key_hash or "",
            "bind_count": 1,
        }

        # Try Redis first (guard every Redis await with asyncio.wait_for)
        try:
            redis = await asyncio.wait_for(get_redis(), timeout=_REDIS_OP_TIMEOUT)
        except Exception as e:
            logger.warning(f"Redis bind connection failed ({type(e).__name__})")
            redis = None
        if redis is not None:
            try:
                key = f"{SESSION_PREFIX}{session_id}"
                # Check if already bound (increment bind_count)
                existing = await asyncio.wait_for(redis.get(key), timeout=_REDIS_OP_TIMEOUT)
                if existing:
                    try:
                        existing_data = json.loads(existing)
                        data["bind_count"] = existing_data.get("bind_count", 0) + 1
                    except (json.JSONDecodeError, TypeError):
                        pass
                from config.governance_config import GovernanceConfig
                await asyncio.wait_for(
                    redis.setex(key, GovernanceConfig.SESSION_TTL_SECONDS, json.dumps(data)),
                    timeout=_REDIS_OP_TIMEOUT,
                )
                # Also update in-memory cache without erasing failed-PG-rebind metadata
                _fallback_cache[session_id] = _merge_pg_write_failed_meta(
                    session_id,
                    data,
                    pg_write_failed=pg_write_failed,
                    prior_pg_snapshot=prior_pg_snapshot,
                )
                logger.debug("Session bound in Redis")
                return True
            except Exception as e:
                logger.warning(f"Redis bind failed: {type(e).__name__}")

        # Fallback to in-memory (already handles fallback if Redis fails or is None)
        _prune_fallback_cache()
        existing = _fallback_cache.get(session_id)
        if existing:
            data["bind_count"] = existing.get("bind_count", 0) + 1
        _fallback_cache[session_id] = _merge_pg_write_failed_meta(
            session_id,
            data,
            pg_write_failed=pg_write_failed,
            prior_pg_snapshot=prior_pg_snapshot,
        )
        logger.debug("Session bound in memory")
        return True

    def bind_in_memory_fallback(
        self,
        session_id: str,
        agent_id: str,
        *,
        display_agent_id: Optional[str] = None,
        label: Optional[str] = None,
        spawn_reason: Optional[str] = None,
        bind_ip_ua: Optional[str] = None,
        trajectory_required: bool = False,
        ttl: Optional[int] = None,
        pg_write_failed: bool = False,
        prior_pg_agent_uuid: Optional[str] = None,
        prior_pg_bound_at: Optional[Any] = None,
        prior_pg_snapshot: Any = _UNSET,
    ) -> None:
        """Pure in-memory fallback bind (zero Redis/PG I/O) for transient PG write failures."""
        bind_in_memory_fallback(
            session_id,
            agent_id,
            display_agent_id=display_agent_id,
            label=label,
            spawn_reason=spawn_reason,
            bind_ip_ua=bind_ip_ua,
            trajectory_required=trajectory_required,
            ttl=ttl,
            pg_write_failed=pg_write_failed,
            prior_pg_agent_uuid=prior_pg_agent_uuid,
            prior_pg_bound_at=prior_pg_bound_at,
            prior_pg_snapshot=prior_pg_snapshot,
        )

    def get_in_memory_fallback(self, session_id: str) -> Optional[Dict[str, Any]]:
        """Pure in-memory fallback lookup (zero Redis/PG I/O), enforcing TTL."""
        return get_in_memory_fallback(session_id)

    async def get_redis_only(
        self,
        session_id: str,
        *,
        timeout: float = 2.0,
    ) -> Optional[Dict[str, Any]]:
        """Read ONLY optional Redis (zero PostgreSQL I/O, never raises PG errors).

        Used by callers such as ``resolution.py`` that already confirmed a clean
        non-tombstoned PostgreSQL miss and need transitional Redis read-through
        without issuing a redundant second PostgreSQL query. Every Redis await
        is guarded with ``asyncio.wait_for`` (AGENTS.md).
        """
        try:
            redis = await asyncio.wait_for(get_redis(), timeout=timeout)
        except Exception as e:
            logger.warning(f"Redis get failed ({type(e).__name__})")
            return None
        if redis is None:
            return None
        try:
            key = f"{SESSION_PREFIX}{session_id}"
            data = await asyncio.wait_for(redis.get(key), timeout=timeout)
            if not data:
                return None
            parsed = json.loads(data)
            return parsed if isinstance(parsed, dict) else None
        except Exception as e:
            logger.warning(f"Redis get failed ({type(e).__name__})")
            return None

    async def get(
        self,
        session_id: str,
        *,
        raise_on_pg_error: bool = True,
    ) -> Optional[Dict[str, Any]]:
        """
        Get session binding.

        When PostgreSQL session-binding primary reads are enabled (default ON),
        queries authoritative PostgreSQL first so a stale Redis mirror entry
        never shadows a live PostgreSQL rebind. On a PostgreSQL lookup error,
        timeout, or reconciliation failure, fails closed (never falls through
        to stale Redis; raises ``RuntimeError`` by default when
        ``raise_on_pg_error=True`` so callers such as declined-identity cleanup
        and S21-a overwrite guards log/honor fail-closed rather than treating an
        outage as a clean miss, or returns ``None`` when
        ``raise_on_pg_error=False``). Live PostgreSQL unbind tombstones return
        ``None`` immediately (scrubbing stale Redis keys best-effort) so a
        failed Redis cleanup during ``unbind()`` cannot resurrect an unbound
        session. Only a confirmed clean non-tombstoned PostgreSQL miss falls
        through to optional Redis (preserving pre-cutover Redis-only keys) and
        then to the TTL-checked in-memory fallback.

        Args:
            session_id: Session identifier
            raise_on_pg_error: When True (default) and PostgreSQL is primary,
                raise ``RuntimeError`` on PostgreSQL lookup/reconciliation
                failure instead of returning ``None``.

        Returns:
            Binding data dict if found, None otherwise.
            PostgreSQL-primary path keys: ``agent_id``, ``bound_at``, and
            optional ``display_agent_id``, ``public_agent_id``, ``bind_ip_ua``,
            ``spawn_reason``, ``label``, ``agent_label``.
            Legacy Redis / in-memory fallback-only keys: ``api_key_hash``,
            ``bind_count``, ``trajectory_required`` (present only when served
            from legacy Redis or in-memory fallback).
        """
        pg_primary = _pg_session_read_enabled()
        if pg_primary:
            # Keep total PG read + conditional heal inside _PG_SESSION_CACHE_GET_TIMEOUT
            # (0.75s) so callers bounding SessionCache.get() at 1.0s (handlers.py:729)
            # receive a clean result rather than outer wait_for cancellation.
            loop = asyncio.get_running_loop()
            budget_deadline = loop.time() + _PG_SESSION_CACHE_GET_TIMEOUT
            has_pending_heal = bool(
                isinstance(_fallback_cache.get(session_id), dict)
                and _fallback_cache[session_id].get("pg_write_failed")
            )
            read_timeout = (
                min(0.45, _PG_SESSION_CACHE_GET_TIMEOUT)
                if has_pending_heal
                else _PG_SESSION_CACHE_GET_TIMEOUT
            )
            pg_binding, pg_ok = await _pg_get_session_binding_raw(
                session_id, timeout=read_timeout, include_tombstone=True,
            )
            if not pg_ok:
                logger.warning(
                    "[SESSION_CACHE] PostgreSQL session binding lookup failed — "
                    "failing closed without stale Redis fallback"
                )
                if raise_on_pg_error:
                    raise RuntimeError("PostgreSQL session binding lookup failed")
                return None
            if is_session_tombstone(pg_binding):
                _fallback_cache.pop(session_id, None)
                clear_observed_pg_binding(session_id)
                await scrub_stale_redis_session_key(session_id)
                return None
            if pg_binding is not None:
                remaining = budget_deadline - loop.time()
                if remaining <= 0:
                    logger.warning(
                        "[SESSION_CACHE] PostgreSQL session binding reconciliation "
                        "budget exhausted — failing closed without stale Redis fallback"
                    )
                    if raise_on_pg_error:
                        raise RuntimeError("PostgreSQL session binding lookup failed")
                    return None
                effective, source = await reconcile_pg_binding_with_fallback(
                    session_id, pg_binding, timeout=remaining,
                )
                if source == "pg_lookup_exception":
                    logger.warning(
                        "[SESSION_CACHE] PostgreSQL session binding reconciliation "
                        "failed — failing closed without stale Redis fallback"
                    )
                    if raise_on_pg_error:
                        raise RuntimeError("PostgreSQL session binding lookup failed")
                    return None
                if source == "miss" or effective is None:
                    return None
                return _format_pg_binding_for_cache(effective)

        # Try Redis (primary in rollback mode; rolling-upgrade read-through when PG is primary;
        # guard every Redis await with asyncio.wait_for)
        try:
            redis = await asyncio.wait_for(get_redis(), timeout=_REDIS_OP_TIMEOUT)
        except Exception as e:
            logger.warning(f"Redis get connection failed ({type(e).__name__})")
            redis = None
        if redis is not None:
            try:
                key = f"{SESSION_PREFIX}{session_id}"
                data = await asyncio.wait_for(redis.get(key), timeout=_REDIS_OP_TIMEOUT)
                if data:
                    result = json.loads(data)
                    if pg_primary:
                        existing_fb = _fallback_cache.get(session_id)
                        if (
                            isinstance(existing_fb, dict)
                            and existing_fb.get("pg_write_failed")
                            and result.get("agent_id") != existing_fb.get("agent_id")
                        ):
                            # Armed failed-PG-rebind fallback must not be clobbered
                            # by a stale Redis mirror entry while PG is unreachable.
                            return get_in_memory_fallback(session_id)
                        # Sync in-memory cache with Redis without erasing armed PG recovery metadata
                        _fallback_cache[session_id] = _merge_pg_write_failed_meta(session_id, result)
                    else:
                        # Rollback mode (APPLY=0): Redis is authoritative.
                        _fallback_cache[session_id] = dict(result)
                    return result
                else:
                    # Key expired or deleted in Redis — evict stale fallback.
                    # Only preserve an armed failed-PG-rebind recovery marker when
                    # PostgreSQL is primary (never in APPLY=0 rollback mode).
                    existing_fb = _fallback_cache.get(session_id)
                    if pg_primary and isinstance(existing_fb, dict) and existing_fb.get("pg_write_failed"):
                        return get_in_memory_fallback(session_id)
                    _fallback_cache.pop(session_id, None)
                    return None
            except Exception as e:
                logger.warning(f"Redis get failed ({type(e).__name__})")

        return get_in_memory_fallback(session_id)

    async def get_agent_id(self, session_id: str) -> Optional[str]:
        """
        Get just the agent_id for a session (convenience method).

        Args:
            session_id: Session identifier

        Returns:
            Agent ID if bound, None otherwise
        """
        data = await self.get(session_id)
        return data.get("agent_id") if data else None

    async def unbind(
        self,
        session_id: str,
        *,
        expected_agent_uuid: Optional[str] = None,
        expected_bound_at: Optional[Any] = None,
    ) -> bool:
        """
        Remove session binding.

        Performs authoritative PostgreSQL deletion BEFORE awaiting optional
        Redis so a slow Redis call cannot starve PG deletion:

        - When exact-row CAS coordinates ``(agent_uuid, bound_at)`` are known
          (supplied explicitly or snapshotted from ``_observed_pg_rows`` before
          eviction) and the active DB supports CAS delete, runs the CAS delete
          in a shielded background task so an outer caller timeout cannot cancel
          it while CAS guarantees it can never erase a replacement binding.
        - When CAS coordinates are unknown (or the DB double lacks CAS kwargs),
          awaits the unfenced PG delete inline before optional Redis so caller
          cancellation cancels it cleanly rather than letting an unfenced delete
          linger and erase a later replacement binding.

        Args:
            session_id: Session identifier
            expected_agent_uuid: Optional expected owner UUID for exact-row CAS
            expected_bound_at: Optional expected ``bound_at`` timestamp for CAS

        Returns:
            True if binding was removed
        """
        removed = False

        # Snapshot observed PG row coordinates BEFORE clearing process-local state
        observed = get_observed_pg_binding(session_id)
        cas_uuid: Optional[str] = None
        cas_bound_at: Optional[datetime] = None
        if expected_agent_uuid is not None and expected_bound_at is not None:
            parsed_bt = _parse_utc_timestamp(expected_bound_at)
            if parsed_bt is not None:
                cas_uuid = str(expected_agent_uuid)
                cas_bound_at = parsed_bt
        elif observed is not None:
            cas_uuid, cas_bound_at = observed

        # Evict process-local fallback and observed PG coordinates immediately (zero I/O)
        clear_observed_pg_binding(session_id)
        if session_id in _fallback_cache:
            del _fallback_cache[session_id]
            removed = True

        # Authoritative PG deletion (or TTL tombstone when both optional Redis
        # and PG-primary APPLY=1 are enabled so a failed Redis delete cannot
        # resurrect the unbound session; APPLY=0 rollback runs plain DELETE)
        # BEFORE awaiting optional Redis.
        pg_primary = _pg_session_read_enabled()
        tombstone_ttl: Optional[int] = None
        if is_redis_enabled() and pg_primary:
            try:
                from config.governance_config import GovernanceConfig
                tombstone_ttl = int(GovernanceConfig.SESSION_TTL_SECONDS)
            except Exception:
                tombstone_ttl = _FALLBACK_MAX_AGE_SECONDS

        pg_delete_task: Optional[asyncio.Task] = None
        pg_delete_status: Optional[str] = None
        if _pg_session_write_enabled():
            if cas_uuid is not None and cas_bound_at is not None and _db_supports_cas_delete():
                pg_delete_task = asyncio.create_task(
                    _pg_delete_session_binding_status(
                        session_id,
                        expected_agent_uuid=cas_uuid,
                        expected_bound_at=cas_bound_at,
                        tombstone_ttl_seconds=tombstone_ttl,
                    )
                )

                def _consume_pg_delete_result(task: asyncio.Task) -> None:
                    if task.cancelled():
                        return
                    exc = task.exception()
                    if exc is not None:
                        logger.debug(
                            f"Shielded PostgreSQL session binding delete failed ({type(exc).__name__})"
                        )

                pg_delete_task.add_done_callback(_consume_pg_delete_result)
            else:
                pg_delete_status = await _pg_delete_session_binding_status(
                    session_id, tombstone_ttl_seconds=tombstone_ttl,
                )
                if pg_delete_status == "deleted":
                    removed = True

        # Best-effort remove from optional Redis cache (bounded by asyncio.wait_for);
        # in APPLY=0 rollback mode Redis is authoritative, so track connection/delete
        # failures and avoid reporting True from local fallback eviction alone.
        redis_delete_failed = False
        try:
            redis = await asyncio.wait_for(get_redis(), timeout=_REDIS_OP_TIMEOUT)
        except Exception as e:
            logger.warning(f"Redis unbind connection failed ({type(e).__name__})")
            redis = None
            redis_delete_failed = True
        if redis is not None:
            try:
                key = f"{SESSION_PREFIX}{session_id}"
                result = await asyncio.wait_for(redis.delete(key), timeout=_REDIS_OP_TIMEOUT)
                if result > 0:
                    removed = True
            except Exception as e:
                logger.warning(f"Redis unbind failed ({type(e).__name__})")
                redis_delete_failed = True
        elif not pg_primary and is_redis_enabled():
            redis_delete_failed = True

        if pg_delete_task is not None:
            pg_delete_status = await asyncio.shield(pg_delete_task)
            if pg_delete_status == "deleted":
                removed = True

        # In PostgreSQL-primary mode, never report success when the authoritative
        # PostgreSQL deletion failed (even if local fallback or optional Redis
        # deleted a copy): PG still retains the binding and subsequent resolution
        # can resume it.
        if pg_primary and pg_delete_status == "error":
            return False

        # In Redis-primary rollback mode (APPLY=0), never report success when
        # authoritative Redis deletion failed (or Redis is configured but
        # unreachable), even if local fallback evicted a copy: Redis still
        # retains the binding and subsequent get() can resume it.
        if not pg_primary and redis_delete_failed:
            return False

        return removed

    async def exists(self, session_id: str) -> bool:
        """Check if session is bound."""
        return await self.get_agent_id(session_id) is not None

    async def get_by_agent_id(self, agent_id: str) -> Optional[str]:
        """
        Reverse lookup: find session_id for an agent_id.

        Note: This is O(n) in Redis (SCAN) and should be used sparingly.
        For production, consider maintaining a reverse index.

        Args:
            agent_id: Agent UUID

        Returns:
            Session ID if found, None otherwise
        """
        # Try Redis first (using SCAN to avoid blocking; bounded by asyncio.wait_for)
        try:
            redis = await asyncio.wait_for(get_redis(), timeout=_REDIS_OP_TIMEOUT)
        except Exception as e:
            logger.warning(f"Redis reverse lookup connection failed ({type(e).__name__})")
            redis = None
        if redis is not None:
            try:
                cursor = 0
                while True:
                    cursor, keys = await asyncio.wait_for(
                        redis.scan(cursor, match=f"{SESSION_PREFIX}*", count=100),
                        timeout=_REDIS_SCAN_TIMEOUT,
                    )
                    for key in keys:
                        data = await asyncio.wait_for(
                            redis.get(key), timeout=_REDIS_OP_TIMEOUT
                        )
                        if data:
                            try:
                                parsed = json.loads(data)
                                if parsed.get("agent_id") == agent_id:
                                    return key[len(SESSION_PREFIX):]  # Remove prefix
                            except (json.JSONDecodeError, TypeError):
                                pass
                    if cursor == 0:
                        break
            except Exception as e:
                logger.warning(f"Redis reverse lookup failed: {e}")

        # Fallback to in-memory
        for session_id, data in _fallback_cache.items():
            if data.get("agent_id") == agent_id:
                return session_id

        return None

    async def health_check(self) -> Dict[str, Any]:
        """
        Get cache health status.

        Returns:
            Dict with backend, status, and stats
        """
        try:
            redis = await asyncio.wait_for(get_redis(), timeout=_REDIS_OP_TIMEOUT)
        except Exception as e:
            logger.warning(f"Redis health check connection failed ({type(e).__name__})")
            redis = None
        if redis is not None:
            try:
                await asyncio.wait_for(redis.ping(), timeout=_REDIS_OP_TIMEOUT)
                # Count session keys
                cursor = 0
                count = 0
                while True:
                    cursor, keys = await asyncio.wait_for(
                        redis.scan(cursor, match=f"{SESSION_PREFIX}*", count=100),
                        timeout=_REDIS_SCAN_TIMEOUT,
                    )
                    count += len(keys)
                    if cursor == 0:
                        break
                return {
                    "backend": "redis",
                    "status": "healthy",
                    "session_count": count,
                    "fallback_count": len(_fallback_cache),
                }
            except Exception as e:
                return {
                    "backend": "redis",
                    "status": "error",
                    "error": str(e),
                    "fallback_count": len(_fallback_cache),
                }

        return {
            "backend": "memory",
            "status": "healthy",
            "session_count": len(_fallback_cache),
        }


# Singleton instance
_session_cache: Optional[SessionCache] = None


def get_session_cache() -> SessionCache:
    """Get singleton session cache instance."""
    global _session_cache
    if _session_cache is None:
        _session_cache = SessionCache()
    return _session_cache
