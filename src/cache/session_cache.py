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

from .redis_client import get_redis
from src.logging_utils import get_logger

logger = get_logger(__name__)

_PG_SESSION_OP_TIMEOUT = 2.0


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


async def _pg_get_session_binding(session_id: str) -> Optional[Dict[str, Any]]:
    """Read a live session binding from PostgreSQL core.session_bindings."""
    try:
        from src.db import get_db

        db = get_db()
        get_fn = getattr(db, "get_session_binding", None)
        if not callable(get_fn):
            return None
        res = get_fn(session_id)
        row = (
            await asyncio.wait_for(res, timeout=_PG_SESSION_OP_TIMEOUT)
            if inspect.isawaitable(res)
            else res
        )
        if not isinstance(row, dict) or not row.get("agent_uuid"):
            return None
        bound_at = row.get("bound_at")
        if hasattr(bound_at, "isoformat"):
            bound_at = bound_at.isoformat()
        payload: Dict[str, Any] = {
            "agent_id": str(row["agent_uuid"]),
            "bound_at": bound_at or "",
        }
        if row.get("display_agent_id"):
            payload["display_agent_id"] = row["display_agent_id"]
        if row.get("public_agent_id"):
            payload["public_agent_id"] = row["public_agent_id"]
        if row.get("bind_ip_ua"):
            payload["bind_ip_ua"] = row["bind_ip_ua"]
        if row.get("spawn_reason"):
            payload["spawn_reason"] = row["spawn_reason"]
        if row.get("agent_label"):
            payload["label"] = row["agent_label"]
            payload["agent_label"] = row["agent_label"]
        return payload
    except Exception as e:
        logger.debug(f"PostgreSQL session binding read skipped: {e}")
        return None


async def _pg_delete_session_binding(session_id: str) -> bool:
    """Delete a session binding from PostgreSQL core.session_bindings."""
    try:
        from src.db import get_db

        db = get_db()
        del_fn = getattr(db, "delete_session_binding", None)
        if not callable(del_fn):
            return False
        res = del_fn(session_id)
        deleted = (
            await asyncio.wait_for(res, timeout=_PG_SESSION_OP_TIMEOUT)
            if inspect.isawaitable(res)
            else res
        )
        return bool(deleted)
    except Exception as e:
        logger.debug(f"PostgreSQL session binding delete skipped: {e}")
        return False

# Key prefix for session bindings
SESSION_PREFIX = "session:"

# In-memory fallback cache
_fallback_cache: Dict[str, Dict[str, Any]] = {}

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
    data: Dict[str, Any] = {
        "agent_id": agent_id,
        "bound_at": now.isoformat(),
        "expires_at": (now + timedelta(seconds=max(1, int(ttl)))).isoformat(),
        "api_key_hash": "",
        "bind_count": bind_count,
    }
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
    ) -> bool:
        """
        Bind session to agent.

        Args:
            session_id: Session identifier
            agent_id: Agent UUID to bind
            api_key_hash: Optional API key hash for validation

        Returns:
            True if binding succeeded
        """
        data = {
            "agent_id": agent_id,
            "bound_at": datetime.now(timezone.utc).isoformat(),
            "api_key_hash": api_key_hash or "",
            "bind_count": 1,
        }

        # Try Redis first
        redis = await get_redis()
        if redis is not None:
            try:
                key = f"{SESSION_PREFIX}{session_id}"
                # Check if already bound (increment bind_count)
                existing = await redis.get(key)
                if existing:
                    try:
                        existing_data = json.loads(existing)
                        data["bind_count"] = existing_data.get("bind_count", 0) + 1
                    except (json.JSONDecodeError, TypeError):
                        pass
                from config.governance_config import GovernanceConfig
                await redis.setex(key, GovernanceConfig.SESSION_TTL_SECONDS, json.dumps(data))
                # Also update in-memory cache to prevent stale data
                _fallback_cache[session_id] = data
                logger.debug("Session bound in Redis")
                return True
            except Exception as e:
                logger.warning(f"Redis bind failed: {e}")

        # Fallback to in-memory (already handles fallback if Redis fails or is None)
        _prune_fallback_cache()
        existing = _fallback_cache.get(session_id)
        if existing:
            data["bind_count"] = existing.get("bind_count", 0) + 1
        _fallback_cache[session_id] = data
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
        )

    def get_in_memory_fallback(self, session_id: str) -> Optional[Dict[str, Any]]:
        """Pure in-memory fallback lookup (zero Redis/PG I/O), enforcing TTL."""
        return get_in_memory_fallback(session_id)

    async def get(self, session_id: str) -> Optional[Dict[str, Any]]:
        """
        Get session binding.

        When PostgreSQL session-binding primary reads are enabled (default ON),
        queries authoritative PostgreSQL first so a stale Redis mirror entry
        never shadows a live PostgreSQL rebind, falling through to Redis only
        on a PostgreSQL miss or unavailability (preserving pre-cutover
        Redis-only keys), then to the TTL-checked in-memory fallback.

        Args:
            session_id: Session identifier

        Returns:
            Binding data dict if found, None otherwise.
            Keys: agent_id, bound_at, api_key_hash, bind_count
        """
        if _pg_session_read_enabled():
            pg_binding = await _pg_get_session_binding(session_id)
            if pg_binding is not None:
                return pg_binding

        # Try Redis (primary in rollback mode; rolling-upgrade read-through when PG is primary)
        redis = await get_redis()
        if redis is not None:
            try:
                key = f"{SESSION_PREFIX}{session_id}"
                data = await redis.get(key)
                if data:
                    result = json.loads(data)
                    # Sync in-memory cache with Redis
                    _fallback_cache[session_id] = result
                    return result
                else:
                    # Key expired or deleted in Redis — evict stale fallback
                    _fallback_cache.pop(session_id, None)
                    return None
            except Exception as e:
                logger.warning(f"Redis get failed: {e}")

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

    async def unbind(self, session_id: str) -> bool:
        """
        Remove session binding.

        Args:
            session_id: Session identifier

        Returns:
            True if binding was removed
        """
        removed = False

        # Try Redis first
        redis = await get_redis()
        if redis is not None:
            try:
                key = f"{SESSION_PREFIX}{session_id}"
                result = await redis.delete(key)
                removed = result > 0
            except Exception as e:
                logger.warning(f"Redis unbind failed: {e}")

        # Also remove from fallback
        if session_id in _fallback_cache:
            del _fallback_cache[session_id]
            removed = True

        # Remove durable PostgreSQL binding when PG session mirror/primary is active
        if _pg_session_write_enabled():
            if await _pg_delete_session_binding(session_id):
                removed = True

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
        # Try Redis first (using SCAN to avoid blocking)
        redis = await get_redis()
        if redis is not None:
            try:
                cursor = 0
                while True:
                    cursor, keys = await redis.scan(
                        cursor, match=f"{SESSION_PREFIX}*", count=100
                    )
                    for key in keys:
                        data = await redis.get(key)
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
        redis = await get_redis()
        if redis is not None:
            try:
                await redis.ping()
                # Count session keys
                cursor = 0
                count = 0
                while True:
                    cursor, keys = await redis.scan(
                        cursor, match=f"{SESSION_PREFIX}*", count=100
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
