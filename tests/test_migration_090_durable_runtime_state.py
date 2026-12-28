"""Static, wiring, and live PostgreSQL tests for migration 090 (durable runtime state)."""

from __future__ import annotations

from contextlib import asynccontextmanager
import re
import time
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from src import local_install

ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "db/postgres/migrations/090_durable_runtime_state.sql"
SCHEMA = ROOT / "db/postgres/schema.sql"
MCP_SERVER = ROOT / "src/mcp_server.py"


def _cleanup_fn_body(sql: str) -> str:
    start = sql.index("CREATE OR REPLACE FUNCTION core.cleanup_expired_sessions()")
    end = sql.index("$$ LANGUAGE plpgsql;", start)
    return sql[start:end]


# ---------------------------------------------------------------------------
# Static contract checks (always run without DB)
# ---------------------------------------------------------------------------


def test_migration_090_is_transactional_and_registered():
    sql = MIGRATION.read_text(encoding="utf-8")
    assert sql.index("BEGIN;") < sql.index("CREATE TABLE IF NOT EXISTS core.oauth_state")
    assert sql.index("INSERT INTO core.schema_migrations") < sql.index("COMMIT;")
    assert "VALUES (90, 'durable_runtime_state'" in sql
    assert "ON CONFLICT (version) DO NOTHING" in sql


def test_migration_090_uses_zero_postgres_extensions():
    """Plain SQL only so embedded local_install databases run 090 without extensions."""
    bundled = local_install._bundled_sql(MIGRATION)
    code_only = "\n".join(line.split("--")[0] for line in bundled.splitlines())
    needs = re.findall(
        r"CREATE EXTENSION[^;]*|\bvector\(|\bhnsw\b|\bivfflat\b|vector_\w+_ops|::vector\b|<=>",
        code_only,
        re.IGNORECASE,
    )
    assert not needs, f"090 unexpectedly references extensions: {needs}"


@pytest.mark.parametrize(
    "snippet",
    [
        "CREATE TABLE IF NOT EXISTS core.oauth_state",
        "idx_oauth_state_expires",
        "CREATE TABLE IF NOT EXISTS core.provider_cooldowns",
        "retry_after_source TEXT NOT NULL CHECK (retry_after_source IN ('provider', 'backoff'))",
        "idx_provider_cooldowns_expires",
    ],
)
def test_migration_090_and_schema_sql_mirror_both_tables(snippet):
    mig_sql = MIGRATION.read_text(encoding="utf-8")
    schema_sql = SCHEMA.read_text(encoding="utf-8")
    assert snippet in mig_sql
    assert snippet in schema_sql


def test_migration_090_defers_unwired_identity_anchors_table():
    """Migration 090 itself did not create core.identity_anchors (that moved to migration 091)."""
    assert "identity_anchors" not in MIGRATION.read_text(encoding="utf-8")


def test_migration_090_and_schema_sql_cleanup_guard_optional_tables():
    mig_body = _cleanup_fn_body(MIGRATION.read_text(encoding="utf-8"))
    schema_body = _cleanup_fn_body(SCHEMA.read_text(encoding="utf-8"))
    for body in (mig_body, schema_body):
        assert "DELETE FROM core.sessions" in body
        for table in (
            "core.session_bindings",
            "core.onboard_pins",
            "core.oauth_state",
            "core.provider_cooldowns",
        ):
            assert f"to_regclass('{table}') IS NOT NULL" in body
            assert f"DELETE FROM {table}" in body
        # Permanent session_bindings rows (expires_at IS NULL) must never be reaped.
        assert "expires_at IS NOT NULL AND expires_at < now()" in body


def test_mcp_server_wires_postgres_oauth_store_with_redis_fallback():
    source = MCP_SERVER.read_text(encoding="utf-8")
    assert "store=PostgresOAuthStore(fallback_redis=_oauth_fallback_redis)" in source
    assert "store=RedisOAuthStore()" not in source


@pytest.mark.asyncio
async def test_restore_host_cooldowns_uses_load_from_store():
    from src import background_maintenance_tasks
    from src.mcp_handlers.support import host_availability

    with patch.object(host_availability, "load_from_store", new=AsyncMock(return_value=1)) as mock_load:
        await background_maintenance_tasks.restore_host_cooldowns()
    mock_load.assert_awaited_once_with()


# ---------------------------------------------------------------------------
# Live PostgreSQL integration tests (against governance_test)
# ---------------------------------------------------------------------------


class _DirectAsyncpgBackend:
    """Thin acquire()-compatible wrapper around a live asyncpg connection."""

    def __init__(self, conn):
        self._conn = conn

    @asynccontextmanager
    async def acquire(self, *, timeout=None):
        yield self._conn


@asynccontextmanager
async def _live_test_db_conn():
    """Hold ``test_db_lock()`` for the full live-DB test lifecycle (schema
    ensure, queries, DDL, and cleanup) so concurrent pytest workers never
    collide on DDL or database-wide cleanup calls."""
    try:
        import asyncpg
    except ImportError:
        pytest.skip("asyncpg not installed")

    from tests.test_db_utils import (
        TEST_DB_URL,
        can_connect_to_test_db,
        ensure_test_database_schema,
        test_db_lock,
    )

    if not can_connect_to_test_db():
        pytest.skip("governance_test database not available")

    with test_db_lock():
        await ensure_test_database_schema()
        conn = await asyncpg.connect(TEST_DB_URL)
        try:
            yield conn
        finally:
            await conn.close()


@pytest.mark.asyncio
async def test_live_pg_migration_090_idempotent_and_tables_exist():
    """Apply migration 090 idempotently and confirm tables + registry row exist."""
    async with _live_test_db_conn() as conn:
        await conn.execute(MIGRATION.read_text(encoding="utf-8"))
        assert await conn.fetchval("SELECT to_regclass('core.oauth_state')") is not None
        assert await conn.fetchval("SELECT to_regclass('core.provider_cooldowns')") is not None
        name = await conn.fetchval(
            "SELECT name FROM core.schema_migrations WHERE version = 90"
        )
        assert name == "durable_runtime_state"


@pytest.mark.asyncio
async def test_live_pg_postgres_oauth_store_roundtrip_and_expiry(monkeypatch):
    """Exercise PostgresOAuthStore set/get/upsert/expiry/delete (RETURNING key) against real Postgres."""
    from src.oauth_provider import PostgresOAuthStore

    prefix = f"m090_test_{uuid.uuid4().hex[:8]}:"
    k1 = f"{prefix}at:one"
    k2 = f"{prefix}at:two"
    async with _live_test_db_conn() as conn:
        try:
            backend = _DirectAsyncpgBackend(conn)
            monkeypatch.setattr("src.db.get_db", lambda: backend)
            store = PostgresOAuthStore()

            assert await store.set(k1, "value-1", 120) is True
            assert await store.get(k1) == "value-1"

            # Upsert updates value cleanly.
            assert await store.set(k1, "value-2", 120) is True
            assert await store.get(k1) == "value-2"

            # Expired row is invisible to get().
            await conn.execute(
                "UPDATE core.oauth_state SET expires_at = now() - INTERVAL '5 seconds' WHERE key = $1",
                k1,
            )
            assert await store.get(k1) is None

            # Multi-key delete (RETURNING key) removes rows physically.
            assert await store.set(k2, "value-k2", 120) is True
            assert await store.delete(k1, k2) is True
            remaining = await conn.fetchval(
                "SELECT count(*) FROM core.oauth_state WHERE key = ANY($1::text[])",
                [k1, k2],
            )
            assert remaining == 0
        finally:
            await conn.execute(
                "DELETE FROM core.oauth_state WHERE key = ANY($1::text[])",
                [k1, k2],
            )


@pytest.mark.asyncio
async def test_live_pg_host_availability_crud_and_stale_upsert_guard(monkeypatch):
    """Exercise host_availability against real Postgres including the SQL
    ON CONFLICT ... WHERE window rules and expired-row failure reset."""
    from src.mcp_handlers.support import host_availability as ha

    host_id = f"m090-test-host-{uuid.uuid4().hex[:8]}"
    async with _live_test_db_conn() as conn:
        try:
            backend = _DirectAsyncpgBackend(conn)
            monkeypatch.setattr(ha, "_get_db", lambda: backend)
            monkeypatch.setattr(ha, "_redis_configured", lambda: False)
            ha._reset_for_tests()

            now = time.time()
            await ha.record_unavailable_async(
                host_id,
                {"reason": "quota", "stated_reset": now + 600},
                detail="newer-limit",
                now=now + 20,
            )

            # Simulate a second process restarting and loading from Postgres.
            ha._reset_for_tests()
            adopted = await ha.load_from_store(now=now + 21)
            assert adopted >= 1
            restored = ha.cooldown(host_id, now=now + 21)
            assert restored is not None
            assert restored["detail"] == "newer-limit"
            assert restored["retry_after_source"] == "provider"

            # Stale backoff writer must NOT overwrite a live provider row.
            ha._state[host_id] = {
                "reason": "auth",
                "retry_after": now + 1800,
                "retry_after_source": "backoff",
                "failures": 1,
                "detail": "stale-writer",
                "recorded_at": now + 50,
            }
            await ha._sync_pg(host_id, now + 22)
            row = await conn.fetchrow(
                "SELECT reason, retry_after_source, detail, recorded_at, failures "
                "FROM core.provider_cooldowns WHERE host_id = $1",
                host_id,
            )
            assert row is not None
            assert row["detail"] == "newer-limit"
            assert row["retry_after_source"] == "provider"
            assert row["recorded_at"] == pytest.approx(now + 20)

            # (a) Claude #4: a live backoff row at t=now+100 IS overwritten by a
            # provider-stated reset observed earlier at t=now+90.
            await conn.execute(
                "DELETE FROM core.provider_cooldowns WHERE host_id = $1",
                host_id,
            )
            ha._state[host_id] = {
                "reason": "auth",
                "retry_after": now + 1900,
                "retry_after_source": "backoff",
                "failures": 2,
                "detail": "backoff-t100",
                "recorded_at": now + 100,
            }
            await ha._sync_pg(host_id, now + 100)
            ha._state[host_id] = {
                "reason": "quota",
                "retry_after": now + 500,
                "retry_after_source": "provider",
                "failures": 1,
                "detail": "provider-t90",
                "recorded_at": now + 90,
            }
            await ha._sync_pg(host_id, now + 101)
            row = await conn.fetchrow(
                "SELECT retry_after_source, detail, recorded_at, failures "
                "FROM core.provider_cooldowns WHERE host_id = $1",
                host_id,
            )
            assert row["retry_after_source"] == "provider"
            assert row["detail"] == "provider-t90"
            assert row["recorded_at"] == pytest.approx(now + 90)
            assert row["failures"] == 2  # GREATEST(2, 1) while live

            # (b) Claude #4: an expired row with failures=5 overwritten by a fresh
            # failure must store failures=1 (not 5).
            await conn.execute(
                "UPDATE core.provider_cooldowns "
                "SET failures = 5, expires_at = now() - INTERVAL '5 seconds' "
                "WHERE host_id = $1",
                host_id,
            )
            ha._state[host_id] = {
                "reason": "quota",
                "retry_after": now + 2000,
                "retry_after_source": "backoff",
                "failures": 1,
                "detail": "fresh-after-expiry",
                "recorded_at": now + 200,
            }
            await ha._sync_pg(host_id, now + 200)
            row = await conn.fetchrow(
                "SELECT retry_after_source, detail, failures "
                "FROM core.provider_cooldowns WHERE host_id = $1",
                host_id,
            )
            assert row["retry_after_source"] == "backoff"
            assert row["detail"] == "fresh-after-expiry"
            assert row["failures"] == 1

            # clear_async deletes the row physically from Postgres.
            await ha.clear_async(host_id)
            gone = await conn.fetchrow(
                "SELECT 1 FROM core.provider_cooldowns WHERE host_id = $1",
                host_id,
            )
            assert gone is None
        finally:
            ha._reset_for_tests()
            await conn.execute(
                "DELETE FROM core.provider_cooldowns WHERE host_id = $1",
                host_id,
            )


@pytest.mark.asyncio
async def test_live_pg_cleanup_expired_sessions_reaps_and_handles_missing_tables():
    """Verify real core.cleanup_expired_sessions() reaps expired rows across all
    tables while preserving live/permanent rows, AND succeeds when optional
    tables do not yet exist (fresh-DB bootstrap ordering)."""
    tag = uuid.uuid4().hex[:8]
    uid = str(uuid.uuid4())
    oauth_exp = f"m090_exp_{tag}"
    oauth_live = f"m090_live_{tag}"
    cool_exp = f"m090_cool_exp_{tag}"
    cool_live = f"m090_cool_live_{tag}"
    pin_exp = f"m090_pin_exp_{tag}"
    pin_live = f"m090_pin_live_{tag}"
    bind_exp = f"m090_bind_exp_{tag}"
    bind_live = f"m090_bind_live_{tag}"
    bind_perm = f"m090_bind_perm_{tag}"

    async with _live_test_db_conn() as conn:
        try:
            # Re-apply migration 090 so governance_test has the latest function definition.
            await conn.execute(MIGRATION.read_text(encoding="utf-8"))

            # Seed expired + live rows across all 4 tables + permanent session_binding.
            await conn.execute(
                "INSERT INTO core.oauth_state (key, value, expires_at) VALUES "
                "($1, 'e', now() - INTERVAL '1 minute'), ($2, 'l', now() + INTERVAL '1 hour')",
                oauth_exp, oauth_live,
            )
            await conn.execute(
                "INSERT INTO core.provider_cooldowns "
                "(host_id, reason, retry_after, retry_after_source, failures, detail, recorded_at, expires_at) "
                "VALUES "
                "($1, 'quota', 1.0, 'backoff', 1, '', 0.0, now() - INTERVAL '1 minute'), "
                "($2, 'quota', 9999999999.0, 'provider', 1, '', 0.0, now() + INTERVAL '1 hour')",
                cool_exp, cool_live,
            )
            await conn.execute(
                "INSERT INTO core.onboard_pins (fingerprint, agent_uuid, client_session_id, expires_at) VALUES "
                "($1, $3, 's1', now() - INTERVAL '1 minute'), ($2, $3, 's2', now() + INTERVAL '1 hour')",
                pin_exp, pin_live, uid,
            )
            await conn.execute(
                "INSERT INTO core.session_bindings (session_key, agent_uuid, expires_at) VALUES "
                "($1, $4, now() - INTERVAL '1 minute'), "
                "($2, $4, now() + INTERVAL '1 hour'), "
                "($3, $4, NULL)",
                bind_exp, bind_live, bind_perm, uid,
            )

            deleted = await conn.fetchval("SELECT core.cleanup_expired_sessions()")
            assert deleted >= 4

            # Expired rows are physically gone.
            assert await conn.fetchval("SELECT count(*) FROM core.oauth_state WHERE key = $1", oauth_exp) == 0
            assert await conn.fetchval("SELECT count(*) FROM core.provider_cooldowns WHERE host_id = $1", cool_exp) == 0
            assert await conn.fetchval("SELECT count(*) FROM core.onboard_pins WHERE fingerprint = $1", pin_exp) == 0
            assert await conn.fetchval("SELECT count(*) FROM core.session_bindings WHERE session_key = $1", bind_exp) == 0

            # Live rows and permanent session_bindings (expires_at IS NULL) survive.
            assert await conn.fetchval("SELECT count(*) FROM core.oauth_state WHERE key = $1", oauth_live) == 1
            assert await conn.fetchval("SELECT count(*) FROM core.provider_cooldowns WHERE host_id = $1", cool_live) == 1
            assert await conn.fetchval("SELECT count(*) FROM core.onboard_pins WHERE fingerprint = $1", pin_live) == 1
            assert await conn.fetchval("SELECT count(*) FROM core.session_bindings WHERE session_key = $1", bind_live) == 1
            assert await conn.fetchval("SELECT count(*) FROM core.session_bindings WHERE session_key = $1", bind_perm) == 1

            # Fresh-DB bootstrap ordering check: cleanup_expired_sessions() succeeds
            # even when core.session_bindings and core.onboard_pins do not exist yet
            # (reproduces docker-initdb.sh migration 045 running before migration 051).
            tr = conn.transaction()
            await tr.start()
            try:
                await conn.execute(f"ALTER TABLE core.session_bindings RENAME TO _m090_absent_sb_{tag}")
                await conn.execute(f"ALTER TABLE core.onboard_pins RENAME TO _m090_absent_op_{tag}")
                reaped_partial = await conn.fetchval("SELECT core.cleanup_expired_sessions()")
                assert isinstance(reaped_partial, int) and reaped_partial >= 0
            finally:
                await tr.rollback()
        finally:
            await conn.execute("DELETE FROM core.oauth_state WHERE key = ANY($1::text[])", [oauth_exp, oauth_live])
            await conn.execute("DELETE FROM core.provider_cooldowns WHERE host_id = ANY($1::text[])", [cool_exp, cool_live])
            await conn.execute("DELETE FROM core.onboard_pins WHERE fingerprint = ANY($1::text[])", [pin_exp, pin_live])
            await conn.execute(
                "DELETE FROM core.session_bindings WHERE session_key = ANY($1::text[])",
                [bind_exp, bind_live, bind_perm],
            )


@pytest.mark.asyncio
async def test_postgres_oauth_store_durable_tombstone_prevents_resurrection_across_restart():
    """Round-2 Codex #3 + Round-12 Codex #1: When fallback_redis.delete() fails,
    PostgresOAuthStore.delete() upserts a durable PG tombstone (_OAUTH_TOMBSTONE)
    for BOTH live PG-owned keys AND legacy Redis-only keys absent from PG so
    that even across a fresh process restart and Redis recovery, get() still
    returns None (never resurrecting the deleted/consumed token), while set()
    later overwrites the tombstone cleanly. Legacy Redis-only keys still return
    False so callers keep fail-closed alerting."""
    from src.oauth_provider import OAuthStateStore, PostgresOAuthStore, _OAUTH_TOMBSTONE

    class _FlakyRedisStore(OAuthStateStore):
        def __init__(self):
            self.data: dict[str, str] = {}
            self.fail_delete = False

        async def get(self, key: str) -> str | None:
            return self.data.get(key)

        async def set(self, key: str, value: str, ttl: int) -> bool:
            self.data[key] = value
            return True

        async def delete(self, *keys: str) -> bool:
            if self.fail_delete:
                return False
            for k in keys:
                self.data.pop(k, None)
            return True

    pg_rows: dict[str, tuple[str, float]] = {}

    class _FakeConn:
        async def execute(self, sql, *args, timeout=None):
            pg_rows[args[0]] = (args[1], time.monotonic() + int(args[2]))
            return "INSERT 0 1"

        async def fetchval(self, sql, *args, timeout=None):
            entry = pg_rows.get(args[0])
            if entry is None or entry[1] <= time.monotonic():
                return None
            return entry[0]

        async def fetch(self, sql, *args, timeout=None):
            now = time.monotonic()
            sql_upper = sql.lstrip().upper()
            if sql_upper.startswith("WITH PRIOR") or sql_upper.startswith("INSERT"):
                keys, tombstone, ttl_seconds = args[0], args[1], int(args[2])
                out = []
                for k in keys:
                    entry = pg_rows.get(k)
                    existed_live = (
                        entry is not None and entry[1] > now and entry[0] != tombstone
                    )
                    new_exp = max(entry[1], now + ttl_seconds) if entry is not None else now + ttl_seconds
                    pg_rows[k] = (tombstone, new_exp)
                    out.append({"key": k, "existed_live": existed_live})
                return out
            deleted = []
            for k in args[0]:
                if k in pg_rows:
                    pg_rows.pop(k)
                    deleted.append({"key": k})
            return deleted

    class _FakeDB:
        @asynccontextmanager
        async def acquire(self, timeout=None):
            yield _FakeConn()

    fallback = _FlakyRedisStore()
    fallback.data["refresh:dual"] = '{"old":"redis"}'
    fallback.data["refresh:redis_only"] = '{"legacy":"only"}'
    store = PostgresOAuthStore(fallback_redis=fallback)
    store._db = lambda: _FakeDB()

    # 1. Dual-stored key written to PG while Redis cleanup fails -> old copy survives in Redis.
    fallback.fail_delete = True
    assert await store.set("refresh:dual", '{"new":"pg"}', 300) is True
    assert fallback.data["refresh:dual"] == '{"old":"redis"}'

    # 2. delete() during Redis outage converts PG row into durable tombstone and returns True.
    assert await store.delete("refresh:dual") is True
    assert pg_rows["refresh:dual"][0] == _OAUTH_TOMBSTONE
    assert await store.get("refresh:dual") is None

    # 3. Simulate full server restart (brand-new PostgresOAuthStore instance) + Redis recovery:
    #    stale Redis copy is STILL there, yet get() MUST return None (zero resurrection)!
    fallback.fail_delete = False
    restarted_store = PostgresOAuthStore(fallback_redis=fallback)
    restarted_store._db = lambda: _FakeDB()
    assert await restarted_store.get("refresh:dual") is None

    # 4. A subsequent set() cleanly overwrites the tombstone.
    assert await restarted_store.set("refresh:dual", '{"reissued":"pg"}', 300) is True
    assert await restarted_store.get("refresh:dual") == '{"reissued":"pg"}'

    # 5. Round-12 Codex #1: legacy Redis-only key absent from PG still returns
    #    False when Redis delete fails, AND persists a durable PG tombstone so a
    #    brand-new PostgresOAuthStore after restart cannot resurrect it!
    assert "refresh:redis_only" not in pg_rows
    fallback.fail_delete = True
    assert await restarted_store.delete("refresh:redis_only") is False
    assert pg_rows["refresh:redis_only"][0] == _OAUTH_TOMBSTONE

    fallback.fail_delete = False
    post_restart_store = PostgresOAuthStore(fallback_redis=fallback)
    post_restart_store._db = lambda: _FakeDB()
    assert await post_restart_store.get("refresh:redis_only") is None


@pytest.mark.asyncio
async def test_postgres_oauth_store_live_pg_tombstone_blocks_redis_only_resurrection():
    """Execute the real PostgreSQL tombstone upsert CTE against governance_test
    for both a PG-owned key and a Redis-only key absent from PG, then confirm a
    fresh PostgresOAuthStore cannot resurrect the Redis-only key after restart."""
    from src.oauth_provider import OAuthStateStore, PostgresOAuthStore, _OAUTH_TOMBSTONE

    tag = uuid.uuid4().hex[:12]
    pg_key = f"rt:tomb-pg-{tag}"
    redis_only_key = f"rt:tomb-redis-only-{tag}"

    class _FlakyRedis(OAuthStateStore):
        def __init__(self):
            self.data = {
                pg_key: '{"stale":"redis"}',
                redis_only_key: '{"legacy":"redis-only"}',
            }
            self.fail_delete = True

        async def get(self, key: str) -> str | None:
            return self.data.get(key)

        async def set(self, key: str, value: str, ttl: int) -> bool:
            self.data[key] = value
            return True

        async def delete(self, *keys: str) -> bool:
            if self.fail_delete:
                return False
            for k in keys:
                self.data.pop(k, None)
            return True

    fallback = _FlakyRedis()

    async with _live_test_db_conn() as conn:
        try:
            backend = _DirectAsyncpgBackend(conn)
            store = PostgresOAuthStore(fallback_redis=fallback)
            store._db = lambda: backend

            assert await store.set(pg_key, '{"live":"pg"}', 300) is True
            # Live PG key tombstoned cleanly -> True
            assert await store.delete(pg_key) is True
            # Legacy Redis-only key absent from PG -> False AND durable tombstone persisted!
            assert await store.delete(redis_only_key) is False

            pg_val = await conn.fetchval(
                "SELECT value FROM core.oauth_state WHERE key = $1 AND expires_at > now()",
                pg_key,
            )
            ro_val = await conn.fetchval(
                "SELECT value FROM core.oauth_state WHERE key = $1 AND expires_at > now()",
                redis_only_key,
            )
            assert pg_val == _OAUTH_TOMBSTONE
            assert ro_val == _OAUTH_TOMBSTONE

            # Fresh PostgresOAuthStore (simulated restart) + Redis recovery -> zero resurrection!
            fallback.fail_delete = False
            restarted = PostgresOAuthStore(fallback_redis=fallback)
            restarted._db = lambda: backend
            assert await restarted.get(pg_key) is None
            assert await restarted.get(redis_only_key) is None
        finally:
            await conn.execute(
                "DELETE FROM core.oauth_state WHERE key = ANY($1::text[])",
                [pg_key, redis_only_key],
            )
