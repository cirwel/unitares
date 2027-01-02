"""
Tests for src/cache/session_cache.py - SessionCache with fakeredis.

Tests bind/get/unbind/exists/get_by_agent_id/health_check using
real Redis protocol via fakeredis (no mocks).
"""

import pytest
import json
import sys
from pathlib import Path
from unittest.mock import patch, AsyncMock

project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

fakeredis = pytest.importorskip("fakeredis")
import fakeredis.aioredis

from src.cache.session_cache import SessionCache, SESSION_PREFIX, _fallback_cache


# ============================================================================
# Fixtures
# ============================================================================

@pytest.fixture
def fake_redis():
    """Create a fakeredis async client."""
    return fakeredis.aioredis.FakeRedis(decode_responses=True)


@pytest.fixture
def cache(fake_redis):
    """SessionCache with fakeredis injected via get_redis patch."""
    _fallback_cache.clear()

    async def _get_fake_redis():
        return fake_redis

    with patch("src.cache.session_cache.get_redis", new=_get_fake_redis):
        yield SessionCache()

    _fallback_cache.clear()


@pytest.fixture
def cache_no_redis():
    """SessionCache with Redis unavailable (memory-only fallback)."""
    _fallback_cache.clear()

    async def _get_none():
        return None

    with patch("src.cache.session_cache.get_redis", new=_get_none):
        yield SessionCache()

    _fallback_cache.clear()


# ============================================================================
# bind
# ============================================================================

class TestBind:

    @pytest.mark.asyncio
    async def test_bind_stores_in_redis(self, cache, fake_redis):
        result = await cache.bind("sess-1", "agent-uuid-1234")
        assert result is True

        # Verify Redis has the data
        raw = await fake_redis.get(f"{SESSION_PREFIX}sess-1")
        assert raw is not None
        data = json.loads(raw)
        assert data["agent_id"] == "agent-uuid-1234"
        assert data["bind_count"] == 1
        assert "bound_at" in data

    @pytest.mark.asyncio
    async def test_bind_increments_bind_count(self, cache, fake_redis):
        await cache.bind("sess-1", "agent-1")
        await cache.bind("sess-1", "agent-1")

        raw = await fake_redis.get(f"{SESSION_PREFIX}sess-1")
        data = json.loads(raw)
        assert data["bind_count"] == 2

    @pytest.mark.asyncio
    async def test_bind_with_api_key_hash(self, cache, fake_redis):
        await cache.bind("sess-1", "agent-1", api_key_hash="hash123")

        raw = await fake_redis.get(f"{SESSION_PREFIX}sess-1")
        data = json.loads(raw)
        assert data["api_key_hash"] == "hash123"

    @pytest.mark.asyncio
    async def test_bind_also_populates_fallback(self, cache):
        await cache.bind("sess-1", "agent-1")
        assert "sess-1" in _fallback_cache
        assert _fallback_cache["sess-1"]["agent_id"] == "agent-1"

    @pytest.mark.asyncio
    async def test_bind_memory_fallback_when_no_redis(self, cache_no_redis):
        result = await cache_no_redis.bind("sess-1", "agent-1")
        assert result is True
        assert _fallback_cache["sess-1"]["agent_id"] == "agent-1"

    @pytest.mark.asyncio
    async def test_bind_memory_fallback_increments(self, cache_no_redis):
        await cache_no_redis.bind("sess-1", "agent-1")
        await cache_no_redis.bind("sess-1", "agent-1")
        assert _fallback_cache["sess-1"]["bind_count"] == 2


# ============================================================================
# get
# ============================================================================

class TestGet:

    @pytest.mark.asyncio
    async def test_get_returns_binding(self, cache):
        await cache.bind("sess-1", "agent-1")
        result = await cache.get("sess-1")
        assert result is not None
        assert result["agent_id"] == "agent-1"

    @pytest.mark.asyncio
    async def test_get_returns_none_for_missing(self, cache):
        result = await cache.get("nonexistent")
        assert result is None

    @pytest.mark.asyncio
    async def test_get_populates_fallback(self, cache, fake_redis):
        # Write directly to Redis (bypassing cache.bind)
        data = json.dumps({"agent_id": "direct-agent", "bound_at": "t", "bind_count": 1})
        await fake_redis.set(f"{SESSION_PREFIX}sess-direct", data)

        result = await cache.get("sess-direct")
        assert result["agent_id"] == "direct-agent"
        # Should have populated fallback
        assert _fallback_cache.get("sess-direct", {}).get("agent_id") == "direct-agent"

    @pytest.mark.asyncio
    async def test_get_falls_back_to_memory(self, cache_no_redis):
        await cache_no_redis.bind("sess-1", "agent-1")
        result = await cache_no_redis.get("sess-1")
        assert result["agent_id"] == "agent-1"

    @pytest.mark.asyncio
    async def test_get_evicts_expired_fallback_entry(self, cache_no_redis):
        from datetime import datetime, timedelta, timezone

        _fallback_cache["sess-expired"] = {
            "agent_id": "stale-agent",
            "bound_at": (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat(),
            "expires_at": (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat(),
        }
        result = await cache_no_redis.get("sess-expired")
        assert result is None
        assert "sess-expired" not in _fallback_cache

    @pytest.mark.asyncio
    async def test_get_prefers_authoritative_pg_over_stale_fallback_when_redis_off(
        self, cache_no_redis, monkeypatch
    ):
        monkeypatch.delenv("UNITARES_SESSION_MIRROR_APPLY", raising=False)
        cache_no_redis.bind_in_memory_fallback("sess-pg-wins", "stale-memory-uuid")
        pg_row = {"agent_id": "authoritative-pg-uuid", "bound_at": "2026-12-28T00:00:00+00:00"}
        with patch(
            "src.cache.session_cache._pg_get_session_binding_raw",
            AsyncMock(return_value=(pg_row, True)),
        ):
            result = await cache_no_redis.get("sess-pg-wins")
        assert result == pg_row

    @pytest.mark.asyncio
    async def test_get_prefers_authoritative_pg_over_stale_redis_when_redis_enabled(
        self, cache, fake_redis, monkeypatch
    ):
        """Round-17 Codex #1: when PG is primary (default ON) and optional Redis
        is enabled but holds a stale owner from a failed Redis mirror write,
        SessionCache.get() must return the authoritative PostgreSQL binding."""
        monkeypatch.delenv("UNITARES_SESSION_MIRROR_APPLY", raising=False)
        stale_redis_data = json.dumps({
            "agent_id": "stale-redis-owner-A",
            "bound_at": "2026-12-28T00:00:00+00:00",
            "bind_count": 1,
        })
        await fake_redis.set(f"{SESSION_PREFIX}sess-rebind", stale_redis_data)
        pg_row = {
            "agent_id": "authoritative-pg-owner-B",
            "bound_at": "2026-12-28T00:05:00+00:00",
        }
        with patch(
            "src.cache.session_cache._pg_get_session_binding_raw",
            AsyncMock(return_value=(pg_row, True)),
        ):
            result = await cache.get("sess-rebind")
        assert result == pg_row

        # Under rollback mode (UNITARES_SESSION_MIRROR_APPLY=0), Redis wins.
        monkeypatch.setenv("UNITARES_SESSION_MIRROR_APPLY", "0")
        with patch(
            "src.cache.session_cache._pg_get_session_binding_raw",
            AsyncMock(return_value=(pg_row, True)),
        ) as pg_mock:
            rollback_result = await cache.get("sess-rebind")
        pg_mock.assert_not_awaited()
        assert rollback_result["agent_id"] == "stale-redis-owner-A"

    @pytest.mark.asyncio
    async def test_get_fails_closed_on_pg_error_never_serving_stale_redis(
        self, cache, fake_redis, monkeypatch
    ):
        """Round-35/37 Claude [P2]/[P3]: with APPLY=1 and optional Redis enabled
        holding stale owner A, a PG read error/timeout MUST fail closed — raising
        RuntimeError by default (raise_on_pg_error=True) or returning None with
        raise_on_pg_error=False — instead of falling through to stale Redis A,
        while a confirmed clean PG miss DOES read through to Redis A."""
        monkeypatch.delenv("UNITARES_SESSION_MIRROR_APPLY", raising=False)
        stale_redis_data = json.dumps({
            "agent_id": "stale-redis-owner-A",
            "bound_at": "2026-12-28T00:00:00+00:00",
            "bind_count": 1,
        })
        await fake_redis.set(f"{SESSION_PREFIX}sess-pg-err", stale_redis_data)

        # 1. PG read error -> raises RuntimeError by default; returns None with raise_on_pg_error=False.
        with patch(
            "src.cache.session_cache._pg_get_session_binding_raw",
            AsyncMock(return_value=(None, False)),
        ):
            with pytest.raises(RuntimeError, match="PostgreSQL session binding lookup failed"):
                await cache.get("sess-pg-err")
            assert await cache.get("sess-pg-err", raise_on_pg_error=False) is None

        # 2. Confirmed clean PG miss -> rolling-upgrade read-through to Redis A works.
        with patch(
            "src.cache.session_cache._pg_get_session_binding_raw",
            AsyncMock(return_value=(None, True)),
        ):
            res = await cache.get("sess-pg-err")
            assert res is not None
            assert res["agent_id"] == "stale-redis-owner-A"


# ============================================================================
# get_agent_id
# ============================================================================

class TestGetAgentId:

    @pytest.mark.asyncio
    async def test_returns_agent_id(self, cache):
        await cache.bind("sess-1", "agent-uuid")
        result = await cache.get_agent_id("sess-1")
        assert result == "agent-uuid"

    @pytest.mark.asyncio
    async def test_returns_none_for_missing(self, cache):
        result = await cache.get_agent_id("missing")
        assert result is None


# ============================================================================
# unbind
# ============================================================================

class TestUnbind:

    @pytest.mark.asyncio
    async def test_unbind_removes_from_redis(self, cache, fake_redis):
        await cache.bind("sess-1", "agent-1")
        result = await cache.unbind("sess-1")
        assert result is True

        raw = await fake_redis.get(f"{SESSION_PREFIX}sess-1")
        assert raw is None

    @pytest.mark.asyncio
    async def test_unbind_removes_from_fallback(self, cache):
        await cache.bind("sess-1", "agent-1")
        await cache.unbind("sess-1")
        assert "sess-1" not in _fallback_cache

    @pytest.mark.asyncio
    async def test_unbind_nonexistent_returns_false(self, cache):
        result = await cache.unbind("nonexistent")
        assert result is False

    @pytest.mark.asyncio
    async def test_unbind_memory_only(self, cache_no_redis):
        await cache_no_redis.bind("sess-1", "agent-1")
        result = await cache_no_redis.unbind("sess-1")
        assert result is True
        assert "sess-1" not in _fallback_cache


# ============================================================================
# exists
# ============================================================================

class TestExists:

    @pytest.mark.asyncio
    async def test_exists_true(self, cache):
        await cache.bind("sess-1", "agent-1")
        assert await cache.exists("sess-1") is True

    @pytest.mark.asyncio
    async def test_exists_false(self, cache):
        assert await cache.exists("nonexistent") is False


# ============================================================================
# get_by_agent_id (reverse lookup)
# ============================================================================

class TestGetByAgentId:

    @pytest.mark.asyncio
    async def test_reverse_lookup_redis(self, cache):
        await cache.bind("sess-A", "agent-1")
        await cache.bind("sess-B", "agent-2")

        result = await cache.get_by_agent_id("agent-1")
        assert result == "sess-A"

    @pytest.mark.asyncio
    async def test_reverse_lookup_not_found(self, cache):
        result = await cache.get_by_agent_id("nonexistent")
        assert result is None

    @pytest.mark.asyncio
    async def test_reverse_lookup_memory_fallback(self, cache_no_redis):
        await cache_no_redis.bind("sess-A", "agent-1")
        result = await cache_no_redis.get_by_agent_id("agent-1")
        assert result == "sess-A"


# ============================================================================
# health_check
# ============================================================================

class TestHealthCheck:

    @pytest.mark.asyncio
    async def test_healthy_with_redis(self, cache):
        await cache.bind("sess-1", "agent-1")
        result = await cache.health_check()
        assert result["backend"] == "redis"
        assert result["status"] == "healthy"
        assert result["session_count"] >= 1

    @pytest.mark.asyncio
    async def test_healthy_memory_fallback(self, cache_no_redis):
        await cache_no_redis.bind("sess-1", "agent-1")
        result = await cache_no_redis.health_check()
        assert result["backend"] == "memory"
        assert result["status"] == "healthy"
        assert result["session_count"] == 1

    @pytest.mark.asyncio
    async def test_health_includes_fallback_count(self, cache):
        await cache.bind("sess-1", "agent-1")
        result = await cache.health_check()
        assert "fallback_count" in result


# ============================================================================
# Cache Coherency Tests
# ============================================================================

class TestCacheCoherency:
    """Verify fallback cache stays consistent with Redis as source of truth."""

    @pytest.fixture
    def fake_redis(self):
        return fakeredis.aioredis.FakeRedis(decode_responses=True)

    @pytest.fixture
    def cache(self, fake_redis):
        _fallback_cache.clear()

        async def _get_redis():
            return fake_redis

        with patch("src.cache.session_cache.get_redis", side_effect=_get_redis):
            yield SessionCache()
        _fallback_cache.clear()

    @pytest.mark.asyncio
    async def test_expired_redis_key_evicts_fallback(self, cache, fake_redis):
        """When Redis key expires, get() must NOT return stale fallback data."""
        with patch("src.cache.session_cache.get_redis", return_value=fake_redis):
            await cache.bind("sess-exp", "agent-exp")

            # Verify it's in both Redis and fallback
            assert "sess-exp" in _fallback_cache
            key = f"{SESSION_PREFIX}sess-exp"
            assert await fake_redis.get(key) is not None

            # Simulate Redis TTL expiry
            await fake_redis.delete(key)

            # get() should return None and evict from fallback
            result = await cache.get("sess-exp")
            assert result is None, "Expired Redis key returned stale fallback data"
            assert "sess-exp" not in _fallback_cache, "Stale fallback entry not evicted"

    @pytest.mark.asyncio
    async def test_redis_miss_preserves_pg_write_failed_fallback(self, cache, fake_redis):
        """Round-28 Claude [P3]: on a Redis key miss (or stale Redis owner),
        SessionCache.get() must NOT evict an armed pg_write_failed=True fallback
        entry — it must behave identically whether optional Redis is enabled or off."""
        from src.cache.session_cache import bind_in_memory_fallback

        bind_in_memory_fallback(
            "sess-pg-fail",
            "agent-rebound-b",
            pg_write_failed=True,
            prior_pg_agent_uuid="agent-old-a",
            prior_pg_bound_at="2026-04-07T00:00:00+00:00",
        )
        with patch("src.cache.session_cache.get_redis", return_value=fake_redis):
            # Redis has no key for sess-pg-fail (miss): fallback must stay armed and be returned!
            result = await cache.get("sess-pg-fail")
            assert result is not None
            assert result["agent_id"] == "agent-rebound-b"
            assert _fallback_cache["sess-pg-fail"]["pg_write_failed"] is True
            assert _fallback_cache["sess-pg-fail"]["prior_pg_agent_uuid"] == "agent-old-a"

            # Even if Redis holds stale old owner A while PG is unreachable,
            # armed pg_write_failed=True for B must not be clobbered!
            await fake_redis.set(
                f"{SESSION_PREFIX}sess-pg-fail",
                json.dumps({"agent_id": "agent-old-a", "bound_at": "2026-04-07T00:00:00+00:00"}),
            )
            result_stale = await cache.get("sess-pg-fail")
            assert result_stale is not None
            assert result_stale["agent_id"] == "agent-rebound-b"
            assert _fallback_cache["sess-pg-fail"]["pg_write_failed"] is True

    @pytest.mark.asyncio
    async def test_rollback_mode_apply_0_never_arms_or_consults_pg_write_failed(
        self, cache, fake_redis, monkeypatch
    ):
        """Round-33 Claude [P2] #2: in rollback mode (UNITARES_SESSION_MIRROR_APPLY=0,
        SHADOW=1), a PG write failure on rebind MUST NOT arm pg_write_failed=True,
        and SessionCache.get() MUST always honor authoritative Redis (both on a
        different Redis owner and on Redis key expiry/miss)."""
        import asyncio
        from unittest.mock import AsyncMock, MagicMock
        from src.cache.session_cache import bind_in_memory_fallback
        from src.mcp_handlers.identity import persistence, shared

        monkeypatch.setenv("UNITARES_SESSION_MIRROR_APPLY", "0")
        monkeypatch.setenv("UNITARES_SESSION_MIRROR_SHADOW", "1")
        monkeypatch.setenv("REDIS_ENABLED", "1")

        sk = "sess-rollback-apply0"
        slow_db = MagicMock()

        async def _timeout_upsert(*_a, **_kw):
            raise asyncio.TimeoutError()

        slow_db.upsert_session_binding = AsyncMock(side_effect=_timeout_upsert)

        with patch.object(persistence, "get_db", return_value=slow_db), \
             patch("src.db.get_db", return_value=slow_db), \
             patch.object(persistence, "_get_redis", return_value=cache), \
             patch("src.cache.redis_client.get_redis", AsyncMock(return_value=fake_redis)), \
             patch("src.cache.session_cache.get_redis", AsyncMock(return_value=fake_redis)), \
             patch.object(shared, "_session_identities", {}):
            # Rebind with PG write timeout in APPLY=0 rollback mode must NOT arm pg_write_failed!
            await persistence._cache_session(sk, "agent-b", mint_guard=False)
            assert _fallback_cache.get(sk, {}).get("pg_write_failed") is not True

            # Even if an armed pg_write_failed=True entry pre-existed before switching
            # to APPLY=0, SessionCache.get() MUST trust authoritative Redis!
            bind_in_memory_fallback(sk, "agent-b", pg_write_failed=True)
            await fake_redis.set(
                f"{SESSION_PREFIX}{sk}",
                json.dumps({"agent_id": "agent-redis-auth", "bound_at": "2026-04-07T00:00:00+00:00"}),
            )
            hit = await cache.get(sk)
            assert hit is not None
            assert hit["agent_id"] == "agent-redis-auth"
            assert _fallback_cache[sk].get("pg_write_failed") is not True

            # On Redis miss/expiry in APPLY=0, evict fallback and return None!
            bind_in_memory_fallback(sk, "agent-b", pg_write_failed=True)
            await fake_redis.delete(f"{SESSION_PREFIX}{sk}")
            miss = await cache.get(sk)
            assert miss is None
            assert sk not in _fallback_cache

    @pytest.mark.asyncio
    async def test_redis_update_syncs_to_fallback(self, cache, fake_redis):
        """When Redis has newer data, fallback should be updated on read."""
        with patch("src.cache.session_cache.get_redis", return_value=fake_redis):
            await cache.bind("sess-sync", "agent-old")

            # Directly update Redis (simulating another process)
            key = f"{SESSION_PREFIX}sess-sync"
            new_data = json.dumps({"agent_id": "agent-new", "bound_at": "2026-04-07T00:00:00+00:00", "bind_count": 5})
            await fake_redis.set(key, new_data)

            # get() should return the Redis version and sync fallback
            result = await cache.get("sess-sync")
            assert result["agent_id"] == "agent-new"
            assert _fallback_cache["sess-sync"]["agent_id"] == "agent-new"


@pytest.mark.asyncio
async def test_unbind_shields_pg_delete_against_outer_timeout(monkeypatch):
    """Claude [P3] #2 + Round-37 Codex [P1]: an outer wait_for timeout (like
    handlers.py's 1.0s _REDIS_WRITE_TIMEOUT) cancelling SessionCache.unbind()
    must NOT cancel an in-flight exact-row CAS PostgreSQL delete_session_binding()
    before it completes."""
    import asyncio
    from datetime import datetime, timezone
    from src.cache.session_cache import (
        clear_observed_pg_binding,
        record_observed_pg_binding,
    )

    monkeypatch.delenv("UNITARES_SESSION_MIRROR_APPLY", raising=False)
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_SHADOW", raising=False)

    completed = {"deleted": False, "cancelled": False}
    finished_evt = asyncio.Event()

    async def _slow_pg_delete(
        _session_id,
        *,
        expected_agent_uuid=None,
        expected_bound_at=None,
    ):
        try:
            await asyncio.sleep(0.15)
            completed["deleted"] = True
            return True
        except asyncio.CancelledError:
            completed["cancelled"] = True
            raise
        finally:
            finished_evt.set()

    fake_db = type("FakeDB", (), {"delete_session_binding": staticmethod(_slow_pg_delete)})()
    cache = SessionCache()
    record_observed_pg_binding("sess-shield", "agent-A", datetime.now(timezone.utc))
    try:
        with patch("src.cache.session_cache.get_redis", return_value=None), \
             patch("src.db.get_db", return_value=fake_db):
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(cache.unbind("sess-shield"), timeout=0.05)

            await asyncio.wait_for(finished_evt.wait(), timeout=1.0)
    finally:
        clear_observed_pg_binding("sess-shield")

    assert completed["deleted"] is True
    assert completed["cancelled"] is False


@pytest.mark.asyncio
async def test_session_cache_get_stays_within_outer_1s_budget(monkeypatch):
    """Round-26 Claude [P3] #5: SessionCache.get() bounds PG read within
    _PG_SESSION_CACHE_GET_TIMEOUT (< 1.0s) so callers wrapping get() in a 1.0s
    _REDIS_WRITE_TIMEOUT (handlers.py:729) receive a clean result rather than
    outer cancellation."""
    import asyncio
    import time
    from src.cache import session_cache as sc_mod

    monkeypatch.delenv("UNITARES_SESSION_MIRROR_APPLY", raising=False)
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_SHADOW", raising=False)
    assert sc_mod._PG_SESSION_CACHE_GET_TIMEOUT < 1.0

    async def _slow_pg_get(_session_id):
        await asyncio.sleep(2.0)
        return None

    fake_db = type("SlowDB", (), {"get_session_binding": staticmethod(_slow_pg_get)})()
    cache = SessionCache()
    _fallback_cache.clear()

    started = time.monotonic()
    with patch("src.cache.session_cache.get_redis", return_value=None), \
         patch("src.db.get_db", return_value=fake_db):
        with pytest.raises(RuntimeError, match="PostgreSQL session binding lookup failed"):
            await asyncio.wait_for(cache.get("sess-slow-pg"), timeout=1.0)
        elapsed = time.monotonic() - started
        assert elapsed < 1.0

        res = await asyncio.wait_for(
            cache.get("sess-slow-pg", raise_on_pg_error=False), timeout=1.0
        )
    assert res is None


@pytest.mark.asyncio
async def test_unbind_schedules_pg_delete_before_stalled_redis_under_outer_timeout(monkeypatch):
    """Round-27 Codex [P2]: SessionCache.unbind() schedules the shielded
    authoritative PG delete task BEFORE awaiting optional Redis, so even if
    Redis stalls for 2.0s and an outer 0.1s wait_for cancels unbind(), the
    PostgreSQL delete still executes and completes cleanly."""
    import asyncio

    monkeypatch.delenv("UNITARES_SESSION_MIRROR_APPLY", raising=False)
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_SHADOW", raising=False)

    pg_done = asyncio.Event()
    state = {"pg_deleted": False}

    class _StalledRedis:
        async def delete(self, _key):
            await asyncio.sleep(2.0)
            return 1

    async def _fast_pg_delete(_session_id):
        await asyncio.sleep(0.05)
        state["pg_deleted"] = True
        pg_done.set()
        return True

    fake_db = type("FastPGDB", (), {"delete_session_binding": staticmethod(_fast_pg_delete)})()
    cache = SessionCache()

    with patch("src.cache.session_cache.get_redis", return_value=_StalledRedis()), \
         patch("src.db.get_db", return_value=fake_db):
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(cache.unbind("sess-redis-stall"), timeout=0.1)

        await asyncio.wait_for(pg_done.wait(), timeout=1.0)

    assert state["pg_deleted"] is True


@pytest.mark.asyncio
async def test_get_enforces_shared_deadline_across_rejected_heal_and_reread(monkeypatch):
    """Round-30 Codex [P2]: reconcile_pg_binding_with_fallback shares a single
    monotonic deadline across heal + rejected-heal reread so a 0.40s read +
    0.30s rejected heal + 0.30s reread stays strictly inside SessionCache.get()'s
    0.75s budget instead of exceeding a caller's 1.0s wait_for timeout."""
    import asyncio
    from datetime import datetime, timezone
    import time

    monkeypatch.delenv("UNITARES_SESSION_MIRROR_APPLY", raising=False)
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_SHADOW", raising=False)
    monkeypatch.setenv("REDIS_ENABLED", "0")

    sid = "sess-shared-deadline"
    bound_a = datetime(2026, 12, 29, 0, 0, 0, tzinfo=timezone.utc)
    pg_row_a = {"agent_uuid": "agent-A", "agent_id": "agent-A", "bound_at": bound_a}

    calls = {"read": 0}
    reread_timeouts = []

    async def _slow_raw_read(_session_id, timeout=0.75, include_tombstone=False):
        calls["read"] += 1
        if calls["read"] == 1:
            await asyncio.sleep(0.40)
            return pg_row_a, True
        reread_timeouts.append(timeout)
        try:
            await asyncio.wait_for(asyncio.sleep(0.30), timeout=timeout)
        except asyncio.TimeoutError:
            return None, False
        return {"agent_uuid": "agent-C", "agent_id": "agent-C", "bound_at": bound_a}, True

    async def _slow_rejected_heal(*_args, **_kwargs):
        await asyncio.sleep(0.30)
        return "rejected"

    from src.cache.session_cache import (
        bind_in_memory_fallback,
        clear_observed_pg_binding,
        record_observed_pg_binding,
        _fallback_cache,
    )

    _fallback_cache.pop(sid, None)
    clear_observed_pg_binding(sid)
    record_observed_pg_binding(sid, "agent-A", bound_a)
    bind_in_memory_fallback(sid, "agent-B", pg_write_failed=True)

    cache = SessionCache()
    t0 = time.monotonic()
    with patch("src.cache.session_cache._pg_heal_session_binding", side_effect=_slow_rejected_heal), \
         patch("src.cache.session_cache._pg_get_session_binding_raw", side_effect=_slow_raw_read), \
         patch("src.cache.session_cache.get_redis", return_value=None):
        try:
            res = await asyncio.wait_for(
                cache.get(sid, raise_on_pg_error=False), timeout=1.0
            )
        except asyncio.TimeoutError:
            pytest.fail("SessionCache.get() exceeded 1.0s caller timeout across heal + reread")
    elapsed = time.monotonic() - t0
    _fallback_cache.pop(sid, None)
    clear_observed_pg_binding(sid)

    assert res is None
    assert elapsed < 0.90
    if reread_timeouts:
        assert reread_timeouts[0] < 0.15


@pytest.mark.asyncio
async def test_unbind_observed_row_cas_preserves_replacement_binding_after_timeout(monkeypatch):
    """Round-37 Codex [P1] Case A: when observed PG coordinates for owner A are
    known and DB supports exact-row CAS delete, a shielded background delete
    that stalls past caller's timeout uses CAS (agent_uuid=A, bound_at=t_A)
    and CANNOT erase a newer replacement binding B committed before delete completes."""
    import asyncio
    from datetime import datetime, timedelta, timezone
    from src.cache.session_cache import (
        clear_observed_pg_binding,
        record_observed_pg_binding,
    )

    monkeypatch.delenv("UNITARES_SESSION_MIRROR_APPLY", raising=False)
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_SHADOW", raising=False)

    sid = "sess-cas-unbind"
    t_a = datetime.now(timezone.utc) - timedelta(seconds=30)
    t_b = datetime.now(timezone.utc)
    pg_rows = {sid: {"agent_uuid": "agent-A", "bound_at": t_a}}
    release_delete = asyncio.Event()
    delete_finished = asyncio.Event()
    seen_cas = []

    async def _slow_cas_delete(session_key, *, expected_agent_uuid=None, expected_bound_at=None):
        seen_cas.append((session_key, expected_agent_uuid, expected_bound_at))
        await release_delete.wait()
        row = pg_rows.get(session_key)
        try:
            if row is None:
                return False
            if expected_agent_uuid is not None and expected_bound_at is not None:
                if row["agent_uuid"] != expected_agent_uuid or row["bound_at"] != expected_bound_at:
                    return False
            pg_rows.pop(session_key, None)
            return True
        finally:
            delete_finished.set()

    fake_db = type("CasDB", (), {"delete_session_binding": staticmethod(_slow_cas_delete)})()
    cache = SessionCache()
    clear_observed_pg_binding(sid)
    record_observed_pg_binding(sid, "agent-A", t_a)
    try:
        with patch("src.cache.session_cache.get_redis", return_value=None), \
             patch("src.db.get_db", return_value=fake_db):
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(cache.unbind(sid), timeout=0.05)

            # Replacement owner B commits before the stalled CAS delete finishes!
            pg_rows[sid] = {"agent_uuid": "agent-B", "bound_at": t_b}
            release_delete.set()
            await asyncio.wait_for(delete_finished.wait(), timeout=1.0)

        assert seen_cas == [(sid, "agent-A", t_a)]
        assert pg_rows[sid]["agent_uuid"] == "agent-B"
    finally:
        clear_observed_pg_binding(sid)


@pytest.mark.asyncio
async def test_unbind_unknown_coords_runs_inline_and_cancels_without_erasing_replacement(monkeypatch):
    """Round-37 Codex [P1] Case B: when prior PG coordinates are UNKNOWN (cold
    caller), SessionCache.unbind() MUST NOT spawn a shielded background
    unfenced delete that survives caller timeout — the inline delete cancels
    with the caller and can never linger to erase replacement binding B."""
    import asyncio
    from src.cache.session_cache import clear_observed_pg_binding

    monkeypatch.delenv("UNITARES_SESSION_MIRROR_APPLY", raising=False)
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_SHADOW", raising=False)

    sid = "sess-cold-unbind"
    pg_rows = {sid: {"agent_uuid": "agent-A"}}
    delete_cancelled = asyncio.Event()

    async def _slow_unfenced_delete(session_key, *, expected_agent_uuid=None, expected_bound_at=None):
        try:
            await asyncio.sleep(0.5)
        except asyncio.CancelledError:
            delete_cancelled.set()
            raise
        pg_rows.pop(session_key, None)
        return True

    fake_db = type("ColdDB", (), {"delete_session_binding": staticmethod(_slow_unfenced_delete)})()
    cache = SessionCache()
    clear_observed_pg_binding(sid)
    with patch("src.cache.session_cache.get_redis", return_value=None), \
         patch("src.db.get_db", return_value=fake_db):
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(cache.unbind(sid), timeout=0.05)

    # The inline unfenced delete MUST have been cancelled cleanly with the caller!
    assert delete_cancelled.is_set()
    pg_rows[sid] = {"agent_uuid": "agent-B"}
    await asyncio.sleep(0.1)
    assert pg_rows[sid]["agent_uuid"] == "agent-B"


@pytest.mark.asyncio
async def test_unbind_skips_tombstone_in_apply0_rollback_mode(monkeypatch):
    """Round-42 Claude [P3] #1: SessionCache.unbind() passes tombstone_ttl_seconds
    ONLY when BOTH is_redis_enabled() AND UNITARES_SESSION_MIRROR_APPLY=1 are
    active. Under APPLY=0 rollback (Redis authoritative), unbind() executes
    plain PG DELETE without writing a 24h tombstone."""
    seen_calls = []

    async def _rec_delete(
        session_key,
        *,
        expected_agent_uuid=None,
        expected_bound_at=None,
        tombstone_ttl_seconds=None,
    ):
        seen_calls.append((session_key, tombstone_ttl_seconds))
        return True

    fake_db = type("TombDB", (), {"delete_session_binding": staticmethod(_rec_delete)})()
    cache = SessionCache()

    # 1. APPLY=0 + REDIS_ENABLED=1 -> plain DELETE (no tombstone_ttl_seconds)!
    monkeypatch.setenv("REDIS_ENABLED", "1")
    monkeypatch.setenv("UNITARES_SESSION_MIRROR_APPLY", "0")
    monkeypatch.setenv("UNITARES_SESSION_MIRROR_SHADOW", "1")
    with patch("src.cache.session_cache.get_redis", return_value=None), \
         patch("src.db.get_db", return_value=fake_db):
        await cache.unbind("sess-rollback-unbind")
    assert seen_calls == [("sess-rollback-unbind", None)]

    # 2. APPLY=1 + REDIS_ENABLED=1 -> writes TTL-bounded tombstone!
    seen_calls.clear()
    monkeypatch.setenv("UNITARES_SESSION_MIRROR_APPLY", "1")
    with patch("src.cache.session_cache.get_redis", return_value=None), \
         patch("src.db.get_db", return_value=fake_db):
        await cache.unbind("sess-pg-primary-unbind")
    assert len(seen_calls) == 1
    assert seen_calls[0][0] == "sess-pg-primary-unbind"
    assert isinstance(seen_calls[0][1], int) and seen_calls[0][1] > 0


@pytest.mark.asyncio
async def test_unbind_returns_false_in_pg_primary_mode_when_pg_delete_fails(
    cache, fake_redis, monkeypatch
):
    """Round-52 Codex [P2] #2: in PG-primary mode (UNITARES_SESSION_MIRROR_APPLY=1),
    SessionCache.unbind() MUST return False whenever authoritative PostgreSQL
    deletion errors or times out (both unfenced and CAS-shielded paths), even if
    in-memory fallback and optional Redis deletion succeeded. Under APPLY=0
    rollback mode (Redis authoritative), Redis/fallback removal still returns True."""
    from datetime import datetime, timezone
    from src.cache.session_cache import (
        bind_in_memory_fallback,
        clear_observed_pg_binding,
        record_observed_pg_binding,
    )

    async def _failing_pg_delete(
        _session_key,
        *,
        expected_agent_uuid=None,
        expected_bound_at=None,
        tombstone_ttl_seconds=None,
    ):
        raise RuntimeError("pg down")

    fake_db = type("FailingPGDB", (), {"delete_session_binding": staticmethod(_failing_pg_delete)})()

    # 1. APPLY=1 unfenced path: local fallback + Redis both delete, but PG raises -> False!
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_APPLY", raising=False)
    monkeypatch.setenv("REDIS_ENABLED", "1")
    sid_unfenced = "sess-pg-fail-unfenced"
    clear_observed_pg_binding(sid_unfenced)
    bind_in_memory_fallback(sid_unfenced, "agent-A")
    await fake_redis.set(f"{SESSION_PREFIX}{sid_unfenced}", json.dumps({"agent_id": "agent-A"}))
    with patch("src.db.get_db", return_value=fake_db):
        res_unfenced = await cache.unbind(sid_unfenced)
    assert res_unfenced is False
    assert sid_unfenced not in _fallback_cache
    assert await fake_redis.get(f"{SESSION_PREFIX}{sid_unfenced}") is None

    # 2. APPLY=1 CAS-shielded path: observed PG coords present, PG raises -> False!
    sid_cas = "sess-pg-fail-cas"
    clear_observed_pg_binding(sid_cas)
    record_observed_pg_binding(sid_cas, "agent-A", datetime.now(timezone.utc))
    bind_in_memory_fallback(sid_cas, "agent-A")
    await fake_redis.set(f"{SESSION_PREFIX}{sid_cas}", json.dumps({"agent_id": "agent-A"}))
    try:
        with patch("src.db.get_db", return_value=fake_db):
            res_cas = await cache.unbind(sid_cas)
        assert res_cas is False
    finally:
        clear_observed_pg_binding(sid_cas)

    # 3. APPLY=0 rollback mode (Redis authoritative): PG shadow delete raises,
    #    Redis + fallback delete succeeds -> True!
    monkeypatch.setenv("UNITARES_SESSION_MIRROR_APPLY", "0")
    monkeypatch.setenv("UNITARES_SESSION_MIRROR_SHADOW", "1")
    sid_rollback = "sess-pg-fail-apply0"
    clear_observed_pg_binding(sid_rollback)
    bind_in_memory_fallback(sid_rollback, "agent-A")
    await fake_redis.set(f"{SESSION_PREFIX}{sid_rollback}", json.dumps({"agent_id": "agent-A"}))
    with patch("src.db.get_db", return_value=fake_db):
        res_rollback = await cache.unbind(sid_rollback)
    assert res_rollback is True

    # 4. Round-53 Grok [P2] #2: in APPLY=0 rollback mode, authoritative Redis
    #    delete failure (or configured Redis unreachable) MUST return False even
    #    when local fallback eviction succeeded.
    class _FailingRedis:
        async def delete(self, _key):
            raise RuntimeError("redis down")

    sid_redis_err = "sess-redis-fail-apply0"
    bind_in_memory_fallback(sid_redis_err, "agent-A")
    with patch("src.cache.session_cache.get_redis", AsyncMock(return_value=_FailingRedis())), \
         patch("src.db.get_db", return_value=fake_db):
        assert await cache.unbind(sid_redis_err) is False

    sid_redis_none = "sess-redis-none-apply0"
    bind_in_memory_fallback(sid_redis_none, "agent-A")
    with patch("src.cache.session_cache.get_redis", AsyncMock(return_value=None)), \
         patch("src.db.get_db", return_value=fake_db):
        assert await cache.unbind(sid_redis_none) is False
