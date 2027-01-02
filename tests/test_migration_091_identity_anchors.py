"""Static, unit, and live PostgreSQL tests for migration 091 and PR 3B
(PostgreSQL-primary sessions, onboard pins, identity anchors, and optional Redis)."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import re
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src import local_install
from src.db.mixins.session import SessionMixin

ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "db/postgres/migrations/091_identity_anchors.sql"
SCHEMA = ROOT / "db/postgres/schema.sql"


def _cleanup_fn_body(sql: str) -> str:
    start = sql.index("CREATE OR REPLACE FUNCTION core.cleanup_expired_sessions()")
    end = sql.index("$$ LANGUAGE plpgsql;", start)
    return sql[start:end]


# ---------------------------------------------------------------------------
# Static SQL & wiring contract checks (always run without DB)
# ---------------------------------------------------------------------------


def test_migration_091_is_transactional_and_registered():
    sql = MIGRATION.read_text(encoding="utf-8")
    assert sql.index("BEGIN;") < sql.index("CREATE TABLE IF NOT EXISTS core.identity_anchors")
    assert sql.index("INSERT INTO core.schema_migrations") < sql.index("COMMIT;")
    assert "VALUES (91, 'identity_anchors'" in sql
    assert "ON CONFLICT (version) DO NOTHING" in sql
    assert "ADD COLUMN IF NOT EXISTS agent_label TEXT NULL" in sql


def test_migration_091_uses_zero_postgres_extensions_and_no_fks():
    """Plain SQL only so embedded local_install databases run 091 without extensions."""
    bundled = local_install._bundled_sql(MIGRATION)
    code_only = "\n".join(line.split("--")[0] for line in bundled.splitlines())
    needs = re.findall(
        r"CREATE EXTENSION[^;]*|\bvector\(|\bhnsw\b|\bivfflat\b|vector_\w+_ops|::vector\b|<=>|\bREFERENCES\b",
        code_only,
        re.IGNORECASE,
    )
    assert not needs, f"091 unexpectedly references extensions or FKs: {needs}"


@pytest.mark.parametrize(
    "snippet",
    [
        "CREATE TABLE IF NOT EXISTS core.identity_anchors",
        "fingerprint       TEXT PRIMARY KEY",
        "agent_uuid        TEXT NOT NULL",
        "session_key       TEXT NOT NULL",
        "client_session_id TEXT",
        "expires_at        TIMESTAMPTZ NOT NULL",
        "updated_at        TIMESTAMPTZ NOT NULL DEFAULT now()",
        "idx_identity_anchors_expires",
    ],
)
def test_migration_091_and_schema_sql_mirror_identity_anchors_table(snippet):
    mig_sql = MIGRATION.read_text(encoding="utf-8")
    schema_sql = SCHEMA.read_text(encoding="utf-8")
    assert snippet in mig_sql
    assert snippet in schema_sql


def test_migration_091_and_schema_sql_cleanup_match_and_guard_all_6_tables():
    mig_body = _cleanup_fn_body(MIGRATION.read_text(encoding="utf-8"))
    schema_body = _cleanup_fn_body(SCHEMA.read_text(encoding="utf-8"))
    assert schema_body == mig_body
    assert "DELETE FROM core.sessions" in mig_body
    for table in (
        "core.session_bindings",
        "core.onboard_pins",
        "core.oauth_state",
        "core.provider_cooldowns",
        "core.identity_anchors",
    ):
        assert f"to_regclass('{table}') IS NOT NULL" in mig_body
        assert f"DELETE FROM {table}" in mig_body
    # Permanent session_bindings rows (expires_at IS NULL) must never be reaped.
    assert "expires_at IS NOT NULL AND expires_at < now()" in mig_body


def test_reaper_and_truncate_tables_include_identity_anchors():
    from src import background_maintenance_tasks as bmt
    from tests.test_db_utils import TRUNCATE_TABLES

    assert (
        "core.identity_anchors",
        "DELETE FROM core.identity_anchors WHERE expires_at < now()",
    ) in bmt._DURABLE_STATE_REAP_STATEMENTS
    assert "core.identity_anchors" in TRUNCATE_TABLES


# ---------------------------------------------------------------------------
# Unit tests: PG-primary semantics, fail-closed on PG error, rollback mode
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pg_error_fails_closed_without_consulting_redis(monkeypatch):
    """When PG raises/times out, resolution MUST fail closed and NEVER read Redis."""
    from src.mcp_handlers.identity.resolution import resolve_session_identity

    monkeypatch.delenv("UNITARES_SESSION_MIRROR_APPLY", raising=False)
    db = AsyncMock()
    db.init = AsyncMock()
    db.get_session_binding = AsyncMock(side_effect=RuntimeError("pg down"))
    db.get_session = AsyncMock(return_value=None)

    redis_cache = AsyncMock()
    redis_cache.get = AsyncMock(
        return_value={"agent_id": str(uuid.uuid4()), "display_agent_id": "ShouldNeverRead"}
    )

    with patch("src.mcp_handlers.identity.resolution.get_db", return_value=db), \
         patch("src.mcp_handlers.identity.resolution._redis_enabled", return_value=True), \
         patch("src.mcp_handlers.identity.resolution._get_redis", return_value=redis_cache):
        res = await resolve_session_identity("pg-error-no-redis", resume=True)

    assert res.get("resume_failed") is True
    assert res.get("error") == "session_resolve_miss"
    assert res.get("reason") == "pg_lookup_exception"
    redis_cache.get.assert_not_awaited()


@pytest.mark.asyncio
async def test_clean_pg_miss_performs_transitional_redis_read_through(monkeypatch):
    """On a clean PG miss with Redis enabled, transitional Redis read-through succeeds."""
    from src.mcp_handlers.identity.resolution import resolve_session_identity

    monkeypatch.delenv("UNITARES_SESSION_MIRROR_APPLY", raising=False)
    agent_uuid = str(uuid.uuid4())
    db = AsyncMock()
    db.init = AsyncMock()
    db.get_session_binding = AsyncMock(return_value=None)
    db.get_session = AsyncMock(return_value=None)
    db.get_identity = AsyncMock(return_value=SimpleNamespace(identity_id=1, status="active", metadata={"agent_id": "Legacy_Agent"}))
    db.get_agent_label = AsyncMock(return_value="legacy")
    db.upsert_session_binding = AsyncMock(return_value="inserted")
    db.refresh_session_binding_ttl = AsyncMock(return_value=True)

    redis_cache = AsyncMock()
    redis_cache.get = AsyncMock(
        return_value={"agent_id": agent_uuid, "display_agent_id": "Legacy_Agent"}
    )

    with patch("src.mcp_handlers.identity.resolution.get_db", return_value=db), \
         patch("src.mcp_handlers.identity.persistence.get_db", return_value=db), \
         patch("src.mcp_handlers.identity.resolution._redis_enabled", return_value=True), \
         patch("src.mcp_handlers.identity.resolution._get_redis", return_value=redis_cache), \
         patch("src.substrate.verification.fetch_substrate_claim", AsyncMock(return_value=None)), \
         patch("src.mcp_handlers.identity.resolution._soft_verify_trajectory", AsyncMock(return_value={"verified": True, "checked": False, "warning": None})):
        res = await resolve_session_identity("transitional-redis-key", resume=True)

    assert res["source"] == "redis"
    assert res["agent_uuid"] == agent_uuid
    db.upsert_session_binding.assert_awaited_once()


@pytest.mark.asyncio
async def test_pg_mint_guard_blocked_prevents_redis_overwrite(monkeypatch):
    """If PG upsert_session_binding returns 'blocked', _cache_session must NOT overwrite Redis."""
    from src.mcp_handlers.identity.persistence import _cache_session

    monkeypatch.delenv("UNITARES_SESSION_MIRROR_SHADOW", raising=False)
    db = AsyncMock()
    db.upsert_session_binding = AsyncMock(return_value="blocked")

    redis_cache = AsyncMock()
    redis_cache.bind = AsyncMock()
    raw_redis = AsyncMock()
    raw_redis.setex = AsyncMock()
    in_memory: dict = {}

    with patch("src.mcp_handlers.identity.persistence.get_db", return_value=db), \
         patch("src.mcp_handlers.identity.persistence._redis_enabled", return_value=True), \
         patch("src.mcp_handlers.identity.persistence._redis_cache", redis_cache), \
         patch("src.cache.redis_client.get_redis", AsyncMock(return_value=raw_redis)), \
         patch("src.mcp_handlers.identity.shared._session_identities", in_memory):
        await _cache_session(
            "collision-slot",
            str(uuid.uuid4()),
            display_agent_id="Ghost_Agent",
            mint_guard=True,
        )

    raw_redis.setex.assert_not_awaited()
    redis_cache.bind.assert_not_awaited()
    assert "collision-slot" not in in_memory


@pytest.mark.asyncio
async def test_rollback_flag_restores_legacy_redis_first_resolution(monkeypatch):
    """Setting UNITARES_SESSION_MIRROR_APPLY=0 restores legacy Redis-first behavior."""
    from src.mcp_handlers.identity.resolution import resolve_session_identity

    monkeypatch.setenv("UNITARES_SESSION_MIRROR_APPLY", "0")
    agent_uuid = str(uuid.uuid4())
    db = AsyncMock()
    db.init = AsyncMock()
    db.get_session_binding = AsyncMock(return_value={"agent_uuid": str(uuid.uuid4())})
    db.get_session = AsyncMock(return_value=None)
    db.get_identity = AsyncMock(return_value=SimpleNamespace(identity_id=1, status="active", metadata={"agent_id": "Redis_Agent"}))
    db.get_agent_label = AsyncMock(return_value="redis-first")

    redis_cache = AsyncMock()
    redis_cache.get = AsyncMock(
        return_value={"agent_id": agent_uuid, "display_agent_id": "Redis_Agent"}
    )

    with patch("src.mcp_handlers.identity.resolution.get_db", return_value=db), \
         patch("src.mcp_handlers.identity.persistence.get_db", return_value=db), \
         patch("src.mcp_handlers.identity.resolution._redis_enabled", return_value=True), \
         patch("src.mcp_handlers.identity.resolution._get_redis", return_value=redis_cache), \
         patch("src.substrate.verification.fetch_substrate_claim", AsyncMock(return_value=None)), \
         patch("src.mcp_handlers.identity.resolution._soft_verify_trajectory", AsyncMock(return_value={"verified": True, "checked": False, "warning": None})):
        res = await resolve_session_identity("rollback-redis-key", resume=True)

    assert res["source"] == "redis"
    assert res["agent_uuid"] == agent_uuid
    db.get_session_binding.assert_not_awaited()


# ---------------------------------------------------------------------------
# Live PostgreSQL integration tests (against governance_test)
# ---------------------------------------------------------------------------


class _DirectSessionBackend(SessionMixin):
    """SessionMixin bound directly to a live asyncpg connection."""

    def __init__(self, conn):
        self._conn = conn

    async def init(self):
        return None

    async def get_identity(self, agent_id: str):
        return None

    async def get_agent_label(self, agent_id: str):
        return None

    @asynccontextmanager
    async def acquire(self, *, timeout=None):
        yield self._conn


@asynccontextmanager
async def _live_test_db_conn():
    """Hold ``test_db_lock()`` for the full live-DB test lifecycle."""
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
async def test_live_pg_migration_091_idempotent_and_table_exists():
    """Apply migration 091 idempotently and confirm table, index, and registry row exist."""
    async with _live_test_db_conn() as conn:
        await conn.execute(MIGRATION.read_text(encoding="utf-8"))
        await conn.execute(MIGRATION.read_text(encoding="utf-8"))
        assert await conn.fetchval("SELECT to_regclass('core.identity_anchors')") is not None
        assert await conn.fetchval("SELECT to_regclass('core.idx_identity_anchors_expires')") is not None
        name = await conn.fetchval(
            "SELECT name FROM core.schema_migrations WHERE version = 91"
        )
        assert name == "identity_anchors"


@pytest.mark.asyncio
async def test_live_pg_identity_anchor_roundtrip_and_expiry():
    """Exercise real set_identity_anchor_pg and lookup_identity_anchor_pg including expiry."""
    fp = f"ua:m091_{uuid.uuid4().hex[:8]}"
    u1 = str(uuid.uuid4())
    u2 = str(uuid.uuid4())
    async with _live_test_db_conn() as conn:
        try:
            backend = _DirectSessionBackend(conn)
            assert await backend.set_identity_anchor_pg(
                fp, u1, "sess-1", client_session_id="csid-1", ttl_seconds=600
            ) is True
            rec = await backend.lookup_identity_anchor_pg(fp)
            assert rec == {
                "agent_uuid": u1,
                "session_key": "sess-1",
                "client_session_id": "csid-1",
            }

            # Upsert replaces values cleanly.
            assert await backend.set_identity_anchor_pg(
                fp, u2, "sess-2", client_session_id="csid-2", ttl_seconds=600
            ) is True
            rec2 = await backend.lookup_identity_anchor_pg(fp)
            assert rec2 == {
                "agent_uuid": u2,
                "session_key": "sess-2",
                "client_session_id": "csid-2",
            }

            # Expired row is invisible.
            await conn.execute(
                "UPDATE core.identity_anchors SET expires_at = now() - INTERVAL '5 seconds' WHERE fingerprint = $1",
                fp,
            )
            assert await backend.lookup_identity_anchor_pg(fp) is None
        finally:
            await conn.execute(
                "DELETE FROM core.identity_anchors WHERE fingerprint = $1", fp
            )


@pytest.mark.asyncio
async def test_live_pg_lookup_onboard_pin_record_and_refresh_ttl():
    """Exercise lookup_onboard_pin_record_pg (agent_uuid + client_session_id + refresh_ttl)."""
    fp = f"ua:pin_{uuid.uuid4().hex[:8]}"
    au = str(uuid.uuid4())
    csid = f"agent-{au[:12]}"
    async with _live_test_db_conn() as conn:
        try:
            backend = _DirectSessionBackend(conn)
            assert await backend.set_onboard_pin_pg(fp, au, csid, ttl_seconds=60) is True
            rec1 = await backend.lookup_onboard_pin_record_pg(fp, refresh_ttl=False)
            assert rec1 is not None
            assert rec1["agent_uuid"] == au
            assert rec1["client_session_id"] == csid
            assert isinstance(rec1["expires_at"], datetime)

            rec2 = await backend.lookup_onboard_pin_record_pg(
                fp, refresh_ttl=True, ttl_seconds=1800
            )
            assert rec2 is not None
            assert rec2["expires_at"] > rec1["expires_at"]
            assert await backend.lookup_onboard_pin_pg(fp) == csid

            await conn.execute(
                "UPDATE core.onboard_pins SET expires_at = now() - INTERVAL '5 seconds' WHERE fingerprint = $1",
                fp,
            )
            assert await backend.lookup_onboard_pin_record_pg(fp) is None
            assert await backend.lookup_onboard_pin_pg(fp) is None
        finally:
            await conn.execute(
                "DELETE FROM core.onboard_pins WHERE fingerprint = $1", fp
            )


@pytest.mark.asyncio
async def test_live_pg_refresh_session_binding_ttl():
    """refresh_session_binding_ttl slides live non-permanent rows and preserves permanent/expired rows."""
    tag = uuid.uuid4().hex[:8]
    au = str(uuid.uuid4())
    live_sk = f"m091-live-{tag}"
    perm_sk = f"m091-perm-{tag}"
    exp_sk = f"m091-exp-{tag}"
    async with _live_test_db_conn() as conn:
        try:
            backend = _DirectSessionBackend(conn)
            now = datetime.now(timezone.utc)
            await backend.upsert_session_binding(
                live_sk, au, expires_at=now + timedelta(seconds=60)
            )
            await backend.upsert_session_binding(perm_sk, au, expires_at=None)
            await backend.upsert_session_binding(
                exp_sk, au, expires_at=now - timedelta(seconds=60)
            )

            before_live = await backend.get_session_binding(live_sk)
            assert before_live is not None
            assert await backend.refresh_session_binding_ttl(live_sk, ttl_seconds=3600) is True
            after_live = await backend.get_session_binding(live_sk)
            assert after_live is not None
            assert after_live["expires_at"] > before_live["expires_at"]

            # Permanent (expires_at IS NULL) row is untouched.
            assert await backend.refresh_session_binding_ttl(perm_sk, ttl_seconds=3600) is False
            perm_row = await backend.get_session_binding(perm_sk)
            assert perm_row is not None and perm_row["expires_at"] is None

            # Expired row is NOT resurrected.
            assert await backend.refresh_session_binding_ttl(exp_sk, ttl_seconds=3600) is False
            assert await backend.get_session_binding(exp_sk) is None
        finally:
            await conn.execute(
                "DELETE FROM core.session_bindings WHERE session_key = ANY($1::text[])",
                [live_sk, perm_sk, exp_sk],
            )


@pytest.mark.asyncio
async def test_live_pg_cleanup_expired_sessions_all_6_tables_and_missing_table_guard():
    """Verify real core.cleanup_expired_sessions() reaps expired rows across all 6
    tables (including core.identity_anchors) while preserving live/permanent rows,
    AND succeeds when optional tables are absent."""
    tag = uuid.uuid4().hex[:8]
    uid = str(uuid.uuid4())
    oauth_exp, oauth_live = f"m091_oauth_e_{tag}", f"m091_oauth_l_{tag}"
    cool_exp, cool_live = f"m091_cool_e_{tag}", f"m091_cool_l_{tag}"
    pin_exp, pin_live = f"m091_pin_e_{tag}", f"m091_pin_l_{tag}"
    bind_exp, bind_live, bind_perm = (
        f"m091_bind_e_{tag}",
        f"m091_bind_l_{tag}",
        f"m091_bind_p_{tag}",
    )
    anchor_exp, anchor_live = f"m091_anc_e_{tag}", f"m091_anc_l_{tag}"

    async with _live_test_db_conn() as conn:
        try:
            await conn.execute(MIGRATION.read_text(encoding="utf-8"))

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
            await conn.execute(
                "INSERT INTO core.identity_anchors (fingerprint, agent_uuid, session_key, client_session_id, expires_at) VALUES "
                "($1, $3, 'sk1', 'cs1', now() - INTERVAL '1 minute'), "
                "($2, $3, 'sk2', 'cs2', now() + INTERVAL '1 hour')",
                anchor_exp, anchor_live, uid,
            )

            deleted = await conn.fetchval("SELECT core.cleanup_expired_sessions()")
            assert deleted >= 5

            assert await conn.fetchval("SELECT count(*) FROM core.oauth_state WHERE key = $1", oauth_exp) == 0
            assert await conn.fetchval("SELECT count(*) FROM core.provider_cooldowns WHERE host_id = $1", cool_exp) == 0
            assert await conn.fetchval("SELECT count(*) FROM core.onboard_pins WHERE fingerprint = $1", pin_exp) == 0
            assert await conn.fetchval("SELECT count(*) FROM core.session_bindings WHERE session_key = $1", bind_exp) == 0
            assert await conn.fetchval("SELECT count(*) FROM core.identity_anchors WHERE fingerprint = $1", anchor_exp) == 0

            assert await conn.fetchval("SELECT count(*) FROM core.oauth_state WHERE key = $1", oauth_live) == 1
            assert await conn.fetchval("SELECT count(*) FROM core.provider_cooldowns WHERE host_id = $1", cool_live) == 1
            assert await conn.fetchval("SELECT count(*) FROM core.onboard_pins WHERE fingerprint = $1", pin_live) == 1
            assert await conn.fetchval("SELECT count(*) FROM core.session_bindings WHERE session_key = $1", bind_live) == 1
            assert await conn.fetchval("SELECT count(*) FROM core.session_bindings WHERE session_key = $1", bind_perm) == 1
            assert await conn.fetchval("SELECT count(*) FROM core.identity_anchors WHERE fingerprint = $1", anchor_live) == 1

            # Verify to_regclass() guard when core.identity_anchors does not exist yet.
            tr = conn.transaction()
            await tr.start()
            try:
                await conn.execute(f"ALTER TABLE core.identity_anchors RENAME TO _m091_absent_ia_{tag}")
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
            await conn.execute(
                "DELETE FROM core.identity_anchors WHERE fingerprint = ANY($1::text[])",
                [anchor_exp, anchor_live],
            )


@pytest.mark.asyncio
async def test_live_pg_e2e_session_pin_anchor_recovery_zero_redis_calls(monkeypatch):
    """End-to-end PG-primary session binding, onboard pin, and identity anchor
    recovery with REDIS_ENABLED=0 — proving ZERO Redis calls."""
    from src.mcp_handlers.context import (
        SessionSignals,
        get_shadow_pin_observation,
        set_shadow_pin_observation,
    )
    from src.mcp_handlers.identity import persistence, resolution, session as session_mod

    monkeypatch.setenv("REDIS_ENABLED", "0")
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_SHADOW", raising=False)
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_APPLY", raising=False)

    tag = uuid.uuid4().hex[:8]
    driver_uuid = str(uuid.uuid4())
    subagent_uuid = str(uuid.uuid4())
    sk = f"m091-e2e-{tag}"
    csid = f"m091-csid-{tag}"
    base_fp = f"ua:e2e{tag[:6]}"
    full_fp = f"10.0.0.9:e2e{tag[:6]}"

    redis_calls: list[str] = []

    async def _forbid_get_redis():
        redis_calls.append("get_redis")
        raise AssertionError("get_redis() must not be called when REDIS_ENABLED=0")

    def _forbid_get_session_cache():
        redis_calls.append("get_session_cache")
        raise AssertionError("get_session_cache() must not be called when REDIS_ENABLED=0")

    async with _live_test_db_conn() as conn:
        try:
            backend = _DirectSessionBackend(conn)
            in_memory: dict = {}

            with patch("src.db.get_db", return_value=backend), \
                 patch("src.mcp_handlers.identity.persistence.get_db", return_value=backend), \
                 patch("src.mcp_handlers.identity.resolution.get_db", return_value=backend), \
                 patch("src.cache.redis_client.get_redis", new=_forbid_get_redis), \
                 patch("src.cache.get_session_cache", side_effect=_forbid_get_session_cache), \
                 patch("src.mcp_handlers.identity.persistence._redis_cache", None), \
                 patch("src.mcp_handlers.identity.shared._session_identities", in_memory), \
                 patch("src.substrate.verification.fetch_substrate_claim", AsyncMock(return_value=None)), \
                 patch("src.mcp_handlers.identity.resolution._soft_verify_trajectory", AsyncMock(return_value={"verified": True, "checked": False, "warning": None})):

                # 1. Session binding write + S21-a mint_guard collision protection + PG resume
                await persistence._cache_session(
                    sk, driver_uuid, display_agent_id="Driver_20261228", mint_guard=True
                )
                in_memory.clear()  # Simulate fresh server process after restart!
                await persistence._cache_session(
                    sk, subagent_uuid, display_agent_id="Ghost_20261228", mint_guard=True
                )
                resumed = await resolution.resolve_session_identity(sk, resume=True)
                assert resumed["source"] == "postgres"
                assert resumed["agent_uuid"] == driver_uuid
                assert resumed["agent_id"] == "Driver_20261228"

                # 2. Onboard pin write + NX subagent guard + lookup + shadow observation
                assert await session_mod.set_onboard_pin(base_fp, driver_uuid, csid) is True
                assert await session_mod.set_onboard_pin(
                    base_fp, subagent_uuid, "subagent-csid", if_absent=True
                ) is False
                assert await session_mod.lookup_onboard_pin(base_fp) == csid
                rec = await session_mod.lookup_onboard_pin_record(base_fp)
                assert rec is not None and rec["agent_uuid"] == driver_uuid

                set_shadow_pin_observation(present=None, match=None, age_seconds=None)
                signals = SessionSignals(ip_ua_fingerprint=full_fp, user_agent="test-ua/1")
                await session_mod._shadow_pin_observe(signals, {}, csid)
                obs = get_shadow_pin_observation()
                assert obs["pin_entry_present"] is True
                assert obs["pin_fingerprint_match"] is True
                assert obs["pin_entry_age_seconds"] is not None

                # 3. Identity anchor write + pre-mint recovery after pin expires
                assert await session_mod.set_identity_anchor(
                    base_fp, driver_uuid, sk, client_session_id=csid
                ) is True
                await conn.execute(
                    "UPDATE core.onboard_pins SET expires_at = now() - INTERVAL '5 seconds' WHERE fingerprint = $1",
                    base_fp,
                )
                assert await session_mod.lookup_onboard_pin(base_fp) is None
                anchor = await session_mod.lookup_identity_anchor(base_fp)
                assert anchor is not None and anchor["agent_uuid"] == driver_uuid

                with patch("src.mcp_handlers.identity.resolution._agent_exists_in_postgres", AsyncMock(return_value=True)), \
                     patch("src.mcp_handlers.identity.resolution._get_agent_status", AsyncMock(return_value="active")), \
                     patch("src.mcp_handlers.identity.resolution._get_agent_id_from_metadata", AsyncMock(return_value="Driver_20261228")), \
                     patch("src.mcp_handlers.identity.resolution._get_agent_label", AsyncMock(return_value="driver")):
                    recovered = await resolution.recover_identity_before_mint(
                        f"rotated-{tag}", signals=signals
                    )
                assert recovered is not None
                assert recovered["agent_uuid"] == driver_uuid
                assert recovered["recovered_via"] == "identity_anchor"

            assert redis_calls == [], f"Unexpected Redis calls with REDIS_ENABLED=0: {redis_calls}"
        finally:
            await conn.execute(
                "DELETE FROM core.session_bindings WHERE session_key = ANY($1::text[])",
                [sk, f"rotated-{tag}"],
            )
            await conn.execute(
                "DELETE FROM core.onboard_pins WHERE fingerprint = $1", base_fp
            )
            await conn.execute(
                "DELETE FROM core.identity_anchors WHERE fingerprint = $1", base_fp
            )


# =============================================================================
# Council follow-up regressions (Findings #1-#5)
# =============================================================================


@pytest.mark.asyncio
async def test_keyed_bind_fingerprint_pg_error_fails_closed_without_redis(monkeypatch):
    """Finding #1: PG error in _keyed_bind_fingerprint must NOT consult Redis or
    return None silently under strict fingerprint enforcement."""
    from src.mcp_handlers.identity import resolution, stable_session as ss

    monkeypatch.setenv("REDIS_ENABLED", "1")
    monkeypatch.setenv("UNITARES_SESSION_FINGERPRINT_CHECK", "strict")
    monkeypatch.setenv("UNITARES_CONTINUITY_TOKEN_SECRET", "council-test-secret-keyed")
    ss.forget_verified()

    victim = str(uuid.uuid4())
    csid = ss.keyed_session_id(victim)
    assert csid is not None

    fake_db = MagicMock()
    fake_db.get_session_binding = AsyncMock(side_effect=RuntimeError("pg timeout"))
    fake_redis = MagicMock()
    fake_redis.get = AsyncMock(return_value={"agent_id": victim, "bind_ip_ua": "1.2.3.4:abc"})

    with patch.object(resolution, "get_db", return_value=fake_db), \
         patch.object(resolution, "_get_redis", return_value=fake_redis):
        with pytest.raises(resolution._KeyedBindFingerprintLookupError):
            await resolution._keyed_bind_fingerprint(csid, victim)
    fake_redis.get.assert_not_awaited()

    with patch.object(ss, "resolve_keyed", AsyncMock(return_value=(victim, None))), \
         patch.object(resolution, "_substrate_http_reject", AsyncMock(return_value=None)), \
         patch.object(resolution, "get_db", return_value=fake_db), \
         patch.object(resolution, "_get_redis", return_value=fake_redis):
        res = await resolution.resolve_session_identity(csid, resume=True)

    assert res.get("resume_failed") is True
    assert res.get("reason") == "lookup_unavailable"
    fake_redis.get.assert_not_awaited()


@pytest.mark.asyncio
async def test_keyed_resolution_outage_skips_redis_when_disabled(monkeypatch):
    """Finding #1: When REDIS_ENABLED=0 and _resolve_keyed raises, keyed
    resolution must not invoke _keyed_redis_binding."""
    from src.mcp_handlers.identity import resolution, stable_session as ss

    monkeypatch.setenv("REDIS_ENABLED", "0")
    monkeypatch.setenv("UNITARES_CONTINUITY_TOKEN_SECRET", "council-test-secret-keyed")
    ss.forget_verified()

    victim = str(uuid.uuid4())
    csid = ss.keyed_session_id(victim)
    assert csid is not None

    redis_binding_mock = AsyncMock(return_value=(victim, "1.2.3.4:abc"))
    with patch.object(ss, "resolve_keyed", AsyncMock(side_effect=ConnectionError("pg down"))), \
         patch.object(resolution, "_keyed_redis_binding", redis_binding_mock):
        res = await resolution.resolve_session_identity(csid, resume=True)

    assert res.get("resume_failed") is True
    assert res.get("reason") == "lookup_unavailable"
    redis_binding_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_rolling_upgrade_if_absent_pin_does_not_displace_redis_only_driver(monkeypatch):
    """Finding #2a: During rolling upgrade when Redis holds a pre-cutover driver
    pin and PG is empty, set_onboard_pin(..., if_absent=True) must NOT write to PG."""
    import json
    from src.mcp_handlers.identity import session as session_mod

    monkeypatch.setenv("REDIS_ENABLED", "1")
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_SHADOW", raising=False)

    fp = "ua:rolling-driver-123"
    redis_store = {
        f"recent_onboard:{fp}": json.dumps({
            "agent_uuid": "driver-uuid-1111",
            "client_session_id": "agent-driver-1111",
        }),
    }

    fake_raw_redis = MagicMock()
    fake_raw_redis.get = AsyncMock(side_effect=lambda k: redis_store.get(k))
    fake_raw_redis.set = AsyncMock(return_value=None)

    fake_db = MagicMock()
    fake_db.set_onboard_pin_pg = AsyncMock(return_value=True)
    fake_db.set_onboard_pins_pg = AsyncMock(return_value=(True, set()))

    with patch("src.cache.redis_client.get_redis", AsyncMock(return_value=fake_raw_redis)), \
         patch("src.db.get_db", return_value=fake_db):
        claimed = await session_mod.set_onboard_pin(
            fp, "child-uuid-2222", "agent-child-2222", if_absent=True,
        )

    assert claimed is False
    fake_db.set_onboard_pins_pg.assert_not_awaited()
    fake_db.set_onboard_pin_pg.assert_not_awaited()


@pytest.mark.asyncio
async def test_rolling_upgrade_mint_guard_does_not_displace_redis_only_binding(monkeypatch):
    """Finding #2b: During rolling upgrade when Redis holds a pre-cutover session
    binding for owner_A and PG is empty, _cache_session(..., mint_guard=True)
    for ghost_B must abort BEFORE writing PostgreSQL."""
    import json
    from src.mcp_handlers.identity import persistence

    monkeypatch.setenv("REDIS_ENABLED", "1")
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_SHADOW", raising=False)

    sk = "agent-rolling-s21a-123"
    owner_a = str(uuid.uuid4())
    ghost_b = str(uuid.uuid4())
    redis_store = {f"session:{sk}": json.dumps({"agent_id": owner_a})}

    fake_raw_redis = MagicMock()
    fake_raw_redis.get = AsyncMock(side_effect=lambda k: redis_store.get(k))
    fake_raw_redis.setex = AsyncMock()

    fake_db = MagicMock()
    fake_db.upsert_session_binding = AsyncMock(return_value="inserted")
    in_memory: dict = {}

    with patch("src.cache.redis_client.get_redis", AsyncMock(return_value=fake_raw_redis)), \
         patch.object(persistence, "get_db", return_value=fake_db), \
         patch("src.mcp_handlers.identity.shared._session_identities", in_memory):
        await persistence._cache_session(
            sk, ghost_b, display_agent_id="Ghost_20261228", mint_guard=True,
        )

    fake_db.upsert_session_binding.assert_not_awaited()
    fake_raw_redis.setex.assert_not_awaited()
    assert sk not in in_memory


@pytest.mark.asyncio
async def test_path2_pg_session_enforces_802_prefix_fingerprint_guard(monkeypatch):
    """Finding #3: A non-OAuth agent- prefix key arriving via PATH 2 (core.sessions
    without core.session_bindings) must still fail closed under #802 strict mode
    and never call _cache_session."""
    from types import SimpleNamespace
    from src.mcp_handlers.context import SessionSignals
    from src.mcp_handlers.identity import resolution

    monkeypatch.setenv("REDIS_ENABLED", "0")
    monkeypatch.setenv("UNITARES_SESSION_FINGERPRINT_CHECK", "off")
    monkeypatch.setenv("UNITARES_PREFIX_BIND_FINGERPRINT", "strict")

    victim = "77777777-8888-9999-aaaa-bbbbbbbbbbbb"
    sk = f"agent-{victim[:12]}"
    pg_session = SimpleNamespace(
        agent_id=victim,
        is_active=True,
        expires_at=None,
        client_info={},  # No bind_ip_ua recorded -> #802 strict must reject
    )
    fake_db = MagicMock()
    fake_db.init = AsyncMock(return_value=None)
    fake_db.get_session_binding = AsyncMock(return_value=None)
    fake_db.get_session = AsyncMock(return_value=pg_session)

    cache_mock = AsyncMock()
    captured = []
    broadcaster = MagicMock()
    broadcaster.broadcast_event = AsyncMock(side_effect=lambda **kw: captured.append(kw))

    with patch.object(resolution, "get_db", return_value=fake_db), \
         patch.object(resolution, "_cache_session", cache_mock), \
         patch.object(resolution, "_substrate_http_reject", AsyncMock(return_value=None)), \
         patch("src.mcp_handlers.context.get_session_signals", return_value=SessionSignals(ip_ua_fingerprint="10.0.0.2:evil")), \
         patch("src.mcp_handlers.identity.handlers._broadcaster", return_value=broadcaster):
        res = await resolution.resolve_session_identity(sk, resume=True, persist=False)

    assert res.get("agent_uuid") != victim
    assert res.get("resume_failed") is True
    assert res.get("error") == "resume_rejected_hijack_guard"
    assert res.get("reason") == "fingerprint_mismatch"
    cache_mock.assert_not_awaited()
    assert any(e.get("event_type") == "identity_hijack_suspected" for e in captured)


@pytest.mark.asyncio
async def test_pg_lookup_exception_strict_write_returns_retryable_resolution_failed(monkeypatch):
    """Under default STRICT_IDENTITY_REQUIRED=true, a PG lookup outage on a write
    tool returns error='session_resolve_miss' + reason='pg_lookup_exception' and
    maps via identity_bootstrap.unbound_cause to retryable resolution_failed
    (NEVER auto-mint)."""
    import json
    from src.mcp_handlers.context import SessionSignals, reset_session_signals, set_session_signals
    from src.mcp_handlers.identity import resolution
    from src.mcp_handlers.middleware import DispatchContext, resolve_identity

    monkeypatch.setenv("STRICT_IDENTITY_REQUIRED", "true")
    monkeypatch.setenv("REDIS_ENABLED", "0")

    fake_db = MagicMock()
    fake_db.init = AsyncMock(return_value=None)
    fake_db.get_session_binding = AsyncMock(side_effect=RuntimeError("pg down"))
    fake_db.get_session = AsyncMock(side_effect=RuntimeError("pg down"))

    recover_mock = AsyncMock(return_value=None)
    real_resolve = resolution.resolve_session_identity
    calls = []

    async def _spy_resolve(*args, **kwargs):
        calls.append(kwargs)
        return await real_resolve(*args, **kwargs)

    token = set_session_signals(SessionSignals(ip_ua_fingerprint="127.0.0.1:abc123", user_agent="test/1", transport="mcp"))
    try:
        with patch.object(resolution, "get_db", return_value=fake_db), \
             patch("src.db.get_db", return_value=fake_db), \
             patch.object(resolution, "recover_identity_before_mint", recover_mock), \
             patch("src.mcp_handlers.identity.handlers.resolve_session_identity", side_effect=_spy_resolve), \
             patch.object(resolution, "resolve_session_identity", side_effect=_spy_resolve), \
             patch("src.mcp_handlers.identity.session.lookup_onboard_pin", AsyncMock(return_value=None)), \
             patch("src.mcp_handlers.middleware.identity_step._load_binding_from_redis", AsyncMock(return_value=None)), \
             patch("src.mcp_handlers.middleware.identity_step._transport_identity_cache", {}), \
             patch("src.mcp_handlers.identity.operator.resolve_operator_identity", AsyncMock(return_value=None)):
            result = await resolve_identity(
                "sync_state",
                {"client_session_id": "agent-123456789abc"},
                DispatchContext(),
            )
    finally:
        reset_session_signals(token)

    assert isinstance(result, list)
    payload = json.loads(result[0].text)
    assert payload.get("refused") is True
    assert payload["safe_options"][0]["action"] == "retry"
    assert payload["surface_context"]["identity_resolution"] == "failed"
    assert payload["surface_context"]["identity_resolution_failure"] == "pg_lookup_exception"
    assert not any(c.get("spawn_reason") == "dispatch_auto_mint" for c in calls)
    recover_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_pg_lookup_exception_pre_onboard_tool_continues_unbound(monkeypatch):
    """Pre-onboard tools (health_check, list_tools, identity, onboard) must NOT
    be hard-refused during a PG lookup blip; they continue unbound with
    unbound_cause='resolution_failed'."""
    from src.mcp_handlers.context import SessionSignals, reset_session_signals, set_session_signals
    from src.mcp_handlers.identity import resolution
    from src.mcp_handlers.identity_bootstrap import unbound_cause
    from src.mcp_handlers.middleware import DispatchContext, resolve_identity

    monkeypatch.setenv("STRICT_IDENTITY_REQUIRED", "true")
    monkeypatch.setenv("REDIS_ENABLED", "0")

    fake_db = MagicMock()
    fake_db.init = AsyncMock(return_value=None)
    fake_db.get_session_binding = AsyncMock(side_effect=RuntimeError("pg down"))
    fake_db.get_session = AsyncMock(side_effect=RuntimeError("pg down"))

    token = set_session_signals(SessionSignals(ip_ua_fingerprint="127.0.0.1:abc123", user_agent="test/1", transport="mcp"))
    try:
        with patch.object(resolution, "get_db", return_value=fake_db), \
             patch("src.db.get_db", return_value=fake_db), \
             patch("src.mcp_handlers.identity.session.lookup_onboard_pin", AsyncMock(return_value=None)), \
             patch("src.mcp_handlers.middleware.identity_step._load_binding_from_redis", AsyncMock(return_value=None)), \
             patch("src.mcp_handlers.middleware.identity_step._transport_identity_cache", {}), \
             patch("src.mcp_handlers.identity.operator.resolve_operator_identity", AsyncMock(return_value=None)):
            ctx = DispatchContext()
            result = await resolve_identity(
                "health_check",
                {"client_session_id": "agent-123456789abc"},
                ctx,
            )
    finally:
        reset_session_signals(token)

    # Pre-onboard tool proceeds unbound (returns tuple, NOT a hard-refusal list!)
    assert isinstance(result, tuple)
    assert ctx.identity_result is not None
    assert ctx.identity_result.get("error") == "session_resolve_miss"
    assert ctx.identity_result.get("reason") == "pg_lookup_exception"
    assert unbound_cause(ctx.identity_result) == "resolution_failed"


@pytest.mark.asyncio
async def test_pg_primary_write_failure_logs_warning_and_honors_nx_fail_closed(monkeypatch, caplog):
    """Claude #2: When PG is primary (APPLY=1), PG binding write exceptions and
    timeouts must log at WARNING level, and mint_guard=True with
    UNITARES_NX_FAIL_CLOSED=1 must roll back _session_identities on PG failure."""
    import asyncio
    import logging
    from src.mcp_handlers.identity import persistence
    from src.mcp_handlers.identity.shared import _session_identities

    monkeypatch.setenv("REDIS_ENABLED", "0")
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_APPLY", raising=False)
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_SHADOW", raising=False)
    monkeypatch.setenv("UNITARES_NX_FAIL_CLOSED", "1")

    sk = f"pg-fail-closed-{uuid.uuid4().hex[:8]}"
    u_ghost = str(uuid.uuid4())
    _session_identities.pop(sk, None)

    failing_db = MagicMock()
    failing_db.upsert_session_binding = AsyncMock(side_effect=RuntimeError("pg write boom"))

    with caplog.at_level(logging.WARNING, logger="src.mcp_handlers.identity.persistence"), \
         patch.object(persistence, "get_db", return_value=failing_db):
        await persistence._cache_session(sk, u_ghost, mint_guard=True)

    assert sk not in _session_identities, "UNITARES_NX_FAIL_CLOSED=1 must roll back in-memory slot on PG error"
    assert any("PG session-binding write failed" in rec.message for rec in caplog.records)
    assert any("S21A_PG_GUARD_FAIL_CLOSED" in rec.message for rec in caplog.records)

    # Timeout path also logs WARNING and rolls back under UNITARES_NX_FAIL_CLOSED=1.
    caplog.clear()
    sk_to = f"pg-timeout-closed-{uuid.uuid4().hex[:8]}"
    _session_identities.pop(sk_to, None)

    async def _slow_upsert(*_a, **_kw):
        await asyncio.sleep(5)
        return "inserted"

    slow_db = MagicMock()
    slow_db.upsert_session_binding = AsyncMock(side_effect=_slow_upsert)
    orig_timeout = persistence._PG_WRITE_TIMEOUT
    try:
        persistence._PG_WRITE_TIMEOUT = 0.05
        with caplog.at_level(logging.WARNING, logger="src.mcp_handlers.identity.persistence"), \
             patch.object(persistence, "get_db", return_value=slow_db):
            await persistence._cache_session(sk_to, u_ghost, mint_guard=True)
    finally:
        persistence._PG_WRITE_TIMEOUT = orig_timeout

    assert sk_to not in _session_identities, "UNITARES_NX_FAIL_CLOSED=1 must roll back in-memory slot on PG timeout"
    assert any("PG session-binding write timed out" in rec.message for rec in caplog.records)
    assert any("S21A_PG_GUARD_FAIL_CLOSED" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_pg_write_timeout_preserves_in_memory_fallback_and_honors_unbind_and_802(monkeypatch, caplog):
    """Claude #3: With REDIS_ENABLED=0, a non-blocked primary PG write timeout
    logs WARNING AND populates SessionCache's in-memory fallback so the caller's
    next call resolves cleanly (zero Redis calls), while enforcing #802
    fingerprint checks and clearing cleanly on unbind()."""
    import asyncio
    import logging
    from src.cache.session_cache import _fallback_cache, get_session_cache
    from src.mcp_handlers.context import SessionSignals, reset_session_signals, set_session_signals
    from src.mcp_handlers.identity import persistence, resolution
    from src.mcp_handlers.identity.shared import _session_identities

    monkeypatch.setenv("REDIS_ENABLED", "0")
    monkeypatch.setenv("UNITARES_PREFIX_BIND_FINGERPRINT", "strict")
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_APPLY", raising=False)
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_SHADOW", raising=False)
    monkeypatch.delenv("UNITARES_NX_FAIL_CLOSED", raising=False)

    sk = f"agent-{uuid.uuid4().hex[:12]}"
    agent_uuid = str(uuid.uuid4())
    _session_identities.pop(sk, None)
    _fallback_cache.pop(sk, None)

    async def _slow_upsert(*_a, **_kw):
        await asyncio.sleep(5)
        return "inserted"

    slow_db = MagicMock()
    slow_db.upsert_session_binding = AsyncMock(side_effect=_slow_upsert)
    orig_timeout = persistence._PG_WRITE_TIMEOUT
    tok_bind = set_session_signals(SessionSignals(ip_ua_fingerprint="127.0.0.1:fp_good", user_agent="test/1", transport="mcp"))
    try:
        persistence._PG_WRITE_TIMEOUT = 0.05
        with caplog.at_level(logging.WARNING, logger="src.mcp_handlers.identity.persistence"), \
             patch.object(persistence, "get_db", return_value=slow_db):
            await persistence._cache_session(
                sk,
                agent_uuid,
                display_agent_id="FallbackAgent",
                mint_guard=False,
            )
    finally:
        reset_session_signals(tok_bind)
        persistence._PG_WRITE_TIMEOUT = orig_timeout

    assert any("PG session-binding write timed out" in rec.message for rec in caplog.records)
    assert get_session_cache().get_in_memory_fallback(sk) is not None

    # Next call: PG is reachable again and returns clean miss -> resolves from in-memory fallback!
    pg_rows: dict[str, dict] = {}

    async def _miss_get_binding(key):
        row = pg_rows.get(key)
        return dict(row) if row else None

    async def _miss_upsert_binding(key, au, **kwargs):
        pg_rows[key] = {
            "session_key": key,
            "agent_uuid": au,
            "display_agent_id": kwargs.get("display_agent_id"),
            "bind_ip_ua": kwargs.get("bind_ip_ua"),
            "bound_at": datetime.now(timezone.utc),
            "expires_at": kwargs.get("expires_at"),
            "agent_label": kwargs.get("agent_label"),
        }
        return "inserted"

    async def _miss_delete_binding(key):
        return pg_rows.pop(key, None) is not None

    miss_db = MagicMock()
    miss_db.init = AsyncMock(return_value=None)
    miss_db.get_session_binding = AsyncMock(side_effect=_miss_get_binding)
    miss_db.get_session = AsyncMock(return_value=None)
    miss_db.get_substrate_claim = AsyncMock(return_value=None)
    miss_db.get_identity = AsyncMock(return_value=SimpleNamespace(identity_id=1, status="active", metadata={"agent_id": "FallbackAgent"}))
    miss_db.get_agent_label = AsyncMock(return_value="FallbackLabel")
    miss_db.upsert_session_binding = AsyncMock(side_effect=_miss_upsert_binding)
    miss_db.delete_session_binding = AsyncMock(side_effect=_miss_delete_binding)

    redis_forbid = AsyncMock(side_effect=AssertionError("Redis must not be called when REDIS_ENABLED=0"))

    # #802 strict fingerprint mismatch MUST reject fallback resume BEFORE promotion!
    tok_bad = set_session_signals(SessionSignals(ip_ua_fingerprint="10.0.0.9:fp_attacker", user_agent="evil/1", transport="mcp"))
    try:
        with patch.object(resolution, "get_db", return_value=miss_db), \
             patch.object(persistence, "get_db", return_value=miss_db), \
             patch("src.db.get_db", return_value=miss_db), \
             patch("src.substrate.verification.fetch_substrate_claim", AsyncMock(return_value=None)), \
             patch("src.cache.redis_client.get_redis", redis_forbid):
            rejected = await resolution.resolve_session_identity(sk, resume=True)
    finally:
        reset_session_signals(tok_bad)

    assert rejected.get("resume_failed") is True
    assert rejected.get("error") == "resume_rejected_hijack_guard"
    assert rejected.get("reason") == "fingerprint_mismatch"

    # Matching fingerprint resolves from in-memory fallback, promotes into PG, and clears local fallback!
    tok_ok = set_session_signals(SessionSignals(ip_ua_fingerprint="127.0.0.1:fp_good", user_agent="test/1", transport="mcp"))
    try:
        with patch.object(resolution, "get_db", return_value=miss_db), \
             patch.object(persistence, "get_db", return_value=miss_db), \
             patch("src.db.get_db", return_value=miss_db), \
             patch("src.substrate.verification.fetch_substrate_claim", AsyncMock(return_value=None)), \
             patch("src.cache.redis_client.get_redis", redis_forbid):
            res = await resolution.resolve_session_identity(sk, resume=True)
    finally:
        reset_session_signals(tok_ok)

    assert res["agent_uuid"] == agent_uuid
    assert res["source"] == "memory_fallback"
    assert res["created"] is False
    assert get_session_cache().get_in_memory_fallback(sk) is None
    assert sk in pg_rows

    # unbind() removes the promoted PG row (and any fallback) -> next call returns session_resolve_miss.
    with patch("src.db.get_db", return_value=miss_db):
        assert await get_session_cache().unbind(sk) is True
    assert get_session_cache().get_in_memory_fallback(sk) is None
    assert sk not in pg_rows

    tok_after = set_session_signals(SessionSignals(ip_ua_fingerprint="127.0.0.1:fp_good", user_agent="test/1", transport="mcp"))
    try:
        with patch.object(resolution, "get_db", return_value=miss_db), \
             patch.object(persistence, "get_db", return_value=miss_db), \
             patch("src.db.get_db", return_value=miss_db), \
             patch("src.substrate.verification.fetch_substrate_claim", AsyncMock(return_value=None)):
            after = await resolution.resolve_session_identity(sk, resume=True)
    finally:
        reset_session_signals(tok_after)

    assert after.get("resume_failed") is True
    assert after.get("error") == "session_resolve_miss"
    _session_identities.pop(sk, None)
    _fallback_cache.pop(sk, None)


@pytest.mark.asyncio
async def test_mint_guard_block_rolls_back_fresh_bind_fingerprint_but_preserves_existing(monkeypatch):
    """Round-7 Opus guard: when mint_guard blocks _cache_session, a bind
    fingerprint written during that blocked call is rolled back, while a
    pre-existing owner's bind fingerprint is never removed."""
    from src.mcp_handlers.context import SessionSignals, reset_session_signals, set_session_signals
    from src.mcp_handlers.identity import persistence
    from src.mcp_handlers.identity.shared import _bind_fingerprints, _session_identities

    monkeypatch.setenv("REDIS_ENABLED", "0")
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_SHADOW", raising=False)

    blocked_db = MagicMock()
    blocked_db.upsert_session_binding = AsyncMock(return_value="blocked")

    # Case 1: Empty _bind_fingerprints slot -> blocked call must clean it up!
    sk_fresh = f"agent-fp-rb-{uuid.uuid4().hex[:8]}"
    _session_identities.pop(sk_fresh, None)
    _bind_fingerprints.pop(sk_fresh, None)
    tok1 = set_session_signals(SessionSignals(ip_ua_fingerprint="10.0.0.9:attacker", user_agent="evil/1", transport="mcp"))
    try:
        with patch.object(persistence, "get_db", return_value=blocked_db):
            await persistence._cache_session(sk_fresh, str(uuid.uuid4()), mint_guard=True)
    finally:
        reset_session_signals(tok1)
    assert sk_fresh not in _session_identities
    assert sk_fresh not in _bind_fingerprints

    # Case 2: Pre-existing owner fingerprint -> blocked call must preserve it!
    sk_owned = f"agent-fp-own-{uuid.uuid4().hex[:8]}"
    _session_identities.pop(sk_owned, None)
    _bind_fingerprints[sk_owned] = "127.0.0.1:legit_owner"
    tok2 = set_session_signals(SessionSignals(ip_ua_fingerprint="10.0.0.9:attacker", user_agent="evil/1", transport="mcp"))
    try:
        with patch.object(persistence, "get_db", return_value=blocked_db):
            await persistence._cache_session(sk_owned, str(uuid.uuid4()), mint_guard=True)
    finally:
        reset_session_signals(tok2)
    assert _bind_fingerprints.get(sk_owned) == "127.0.0.1:legit_owner"
    _bind_fingerprints.pop(sk_owned, None)


@pytest.mark.asyncio
async def test_health_check_surfaces_actionable_first_action_for_degraded_postgres(monkeypatch, tmp_path):
    """Round-7 Opus #4: runtime_queries.get_health_check_data surfaces an
    actionable first_action when identity_continuity_mode == 'degraded-postgres'."""
    from src.services import runtime_queries

    monkeypatch.setenv("REDIS_ENABLED", "0")
    monkeypatch.setenv("UNITARES_SESSION_MIRROR_APPLY", "1")
    monkeypatch.setenv("UNITARES_SESSION_MIRROR_SHADOW", "0")

    mock_audit = MagicMock()
    mock_audit.log_file = tmp_path / "audit_log.jsonl"
    mock_audit.log_file.write_text("{}\n")

    fake_db = AsyncMock()
    fake_db.health_check = AsyncMock(return_value={"status": "healthy", "backend": "postgres"})
    fake_db.init = AsyncMock()
    fake_cal = MagicMock()
    fake_cal.get_pending_updates.return_value = 0
    fake_kg = AsyncMock()
    fake_kg.health_check = AsyncMock(return_value={"status": "healthy"})

    fake_server = MagicMock()
    fake_server.SERVER_VERSION = "5.2.0"
    fake_server.agent_metadata = {}
    fake_server.monitors = {}

    with patch("src.calibration.calibration_checker", fake_cal), \
         patch("src.telemetry.telemetry_collector", MagicMock()), \
         patch("src.audit_log.audit_logger", mock_audit), \
         patch("src.db.get_db", return_value=fake_db), \
         patch("src.embeddings.embeddings_available", return_value=True), \
         patch("src.knowledge_graph.backend_supports_semantic_search", return_value=True), \
         patch("src.calibration_db.calibration_health_check_async", AsyncMock(return_value={"status": "healthy", "backend": "postgres"})), \
         patch("src.audit_db.audit_health_check_async", AsyncMock(return_value={"status": "healthy", "backend": "postgres"})), \
         patch("src.knowledge_graph.get_knowledge_graph", AsyncMock(return_value=fake_kg)), \
         patch("src.cache.is_redis_available", return_value=False), \
         patch("src.cache.is_redis_enabled", return_value=False), \
         patch("src.services.runtime_queries._probe_lease_plane_boundary", AsyncMock(return_value={"status": "not_configured"})), \
         patch("src.background_task_health.health_check", return_value={"status": "healthy"}):
        data = await runtime_queries.get_health_check_data({"lite": True}, server=fake_server)

    assert data["identity_continuity_mode"] == "degraded-postgres"
    assert data["operator_summary"]["failing_checks"] == []
    assert "identity_continuity" in data["operator_summary"]["degraded_checks"]
    assert "UNITARES_SESSION_MIRROR_SHADOW=1" in data["operator_summary"]["first_action"]


@pytest.mark.asyncio
@pytest.mark.parametrize("redis_enabled", ["0", "1"])
async def test_forget_unpersisted_identity_deletes_pg_binding(monkeypatch, redis_enabled):
    """Finding #5: _forget_unpersisted_identity must delete declined lazy
    bindings from PostgreSQL core.session_bindings via SessionCache both when
    Redis is disabled and when Redis is enabled."""
    from src.cache.session_cache import SessionCache, _fallback_cache
    from src.mcp_handlers.identity.handlers import _forget_unpersisted_identity

    monkeypatch.setenv("REDIS_ENABLED", redis_enabled)
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_APPLY", raising=False)
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_SHADOW", raising=False)
    _fallback_cache.clear()

    agent_uuid = str(uuid.uuid4())
    sk = f"agent-{agent_uuid[:12]}"
    pg_bindings = {sk: {"agent_uuid": agent_uuid, "display_agent_id": "Declined_20261228"}}
    redis_store = {}
    if redis_enabled == "1":
        import json
        redis_store[f"session:{sk}"] = json.dumps({"agent_id": agent_uuid})

    fake_raw_redis = None
    if redis_enabled == "1":
        fake_raw_redis = MagicMock()
        fake_raw_redis.get = AsyncMock(side_effect=lambda k: redis_store.get(k))
        fake_raw_redis.delete = AsyncMock(side_effect=lambda k: 1 if redis_store.pop(k, None) is not None else 0)

    fake_db = MagicMock()
    fake_db.get_session_binding = AsyncMock(side_effect=lambda k: pg_bindings.get(k))
    fake_db.delete_session_binding = AsyncMock(side_effect=lambda k: pg_bindings.pop(k, None) is not None)

    cache = SessionCache()
    with patch("src.cache.get_session_cache", return_value=cache), \
         patch("src.cache.session_cache.get_redis", AsyncMock(return_value=fake_raw_redis)), \
         patch("src.db.get_db", return_value=fake_db):
        await _forget_unpersisted_identity(agent_uuid, sk)

    assert sk not in pg_bindings
    assert fake_db.delete_session_binding.await_count >= 1
    assert f"session:{sk}" not in redis_store
    _fallback_cache.clear()


@pytest.mark.asyncio
async def test_shadow_pin_observe_preserves_contextvars_across_asyncio_wait_for(monkeypatch):
    """Codex #2: ContextVar mutations inside asyncio.wait_for run in a copied
    Context on a child Task and are discarded on return. _shadow_pin_observe
    must apply set_shadow_pin_observation in the calling task after wait_for."""
    import asyncio
    from datetime import datetime, timedelta, timezone
    from src.mcp_handlers.context import (
        SessionSignals,
        get_shadow_pin_observation,
        set_shadow_pin_observation,
    )
    from src.mcp_handlers.identity import session as session_mod

    monkeypatch.setenv("REDIS_ENABLED", "0")
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_APPLY", raising=False)

    csid = "agent-ctxvar-123456"
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=1700)

    async def _slow_pg_lookup(fp, *, refresh_ttl=False):
        # Yield to ensure asyncio.wait_for executes inside its child Task
        # with a copied contextvars.Context.
        await asyncio.sleep(0)
        return {
            "agent_uuid": str(uuid.uuid4()),
            "client_session_id": csid,
            "expires_at": expires_at,
        }

    fake_db = MagicMock()
    fake_db.lookup_onboard_pin_record_pg = _slow_pg_lookup

    set_shadow_pin_observation(present=None, match=None, age_seconds=None)
    signals = SessionSignals(
        ip_ua_fingerprint="127.0.0.1:ctxvar12",
        user_agent="test-ctxvar/1",
    )
    with patch("src.db.get_db", return_value=fake_db):
        await session_mod._shadow_pin_observe(signals, {}, csid)

    obs = get_shadow_pin_observation()
    assert obs["pin_entry_present"] is True
    assert obs["pin_fingerprint_match"] is True
    assert isinstance(obs["pin_entry_age_seconds"], int)
    assert obs["pin_entry_age_seconds"] >= 0


@pytest.mark.asyncio
async def test_set_onboard_pin_multi_alias_pg_failure_returns_false_and_skips_redis_mirror(
    monkeypatch, caplog
):
    """Round-16 Codex #1: when transactional PG multi-alias pin write fails,
    set_onboard_pin() must return False, log WARNING, and NOT mirror the new
    session into Redis (preventing split-brain between PG and Redis)."""
    from src.mcp_handlers.identity import session as session_mod

    monkeypatch.setenv("REDIS_ENABLED", "1")
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_APPLY", raising=False)
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_SHADOW", raising=False)

    base_fp = "ua:atomic-unit-123"
    extra_fp = f"{base_fp}|alias-2"
    au_b = str(uuid.uuid4())
    csid_b = f"agent-{au_b[:12]}"

    fake_db = MagicMock()
    fake_db.set_onboard_pins_pg = AsyncMock(side_effect=RuntimeError("simulated mid-batch PG failure"))
    fake_redis = MagicMock()
    fake_redis.setex = AsyncMock()
    fake_redis.pipeline = MagicMock()

    with patch("src.db.get_db", return_value=fake_db), \
         patch("src.cache.redis_client.get_redis", AsyncMock(return_value=fake_redis)), \
         caplog.at_level("WARNING"):
        ok = await session_mod.set_onboard_pin(
            base_fp,
            au_b,
            csid_b,
            extra_candidates=[extra_fp],
        )

    assert ok is False
    fake_db.set_onboard_pins_pg.assert_awaited_once()
    fake_redis.setex.assert_not_awaited()
    fake_redis.pipeline.assert_not_called()
    assert any("PG pin-set failed" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_live_pg_set_onboard_pins_atomic_rebind_and_rollback(monkeypatch):
    """Round-16 Codex #1 (live PostgreSQL): updating multiple connector pin
    aliases from session A to session B executes inside one PG transaction —
    if the 2nd alias fails mid-batch, BOTH aliases roll back to session A and
    set_onboard_pin() returns False; once clear, both aliases update to B
    atomically, and if_absent=True preserves live pins while claiming empty ones."""
    from src.mcp_handlers.identity import session as session_mod

    monkeypatch.setenv("REDIS_ENABLED", "0")
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_APPLY", raising=False)
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_SHADOW", raising=False)

    tag = uuid.uuid4().hex[:10]
    base_fp = f"ua:atomic-{tag}"
    alias2 = f"{base_fp}|alias2"
    alias3 = f"{base_fp}|alias3"
    au_a = str(uuid.uuid4())
    csid_a = f"agent-{au_a[:12]}"
    au_b = str(uuid.uuid4())
    csid_b = f"agent-{au_b[:12]}"
    au_c = str(uuid.uuid4())
    csid_c = f"agent-{au_c[:12]}"
    trig_fn = f"core._test_fail_pin_{tag}"
    trig_name = f"trg_test_fail_pin_{tag}"

    async with _live_test_db_conn() as conn:
        backend = _DirectSessionBackend(conn)
        try:
            with patch("src.db.get_db", return_value=backend):
                # 1. Seed [base_fp, alias2] pointing to session A.
                assert await session_mod.set_onboard_pin(
                    base_fp, au_a, csid_a, extra_candidates=[alias2],
                ) is True
                assert await backend.lookup_onboard_pin_pg(base_fp) == csid_a
                assert await backend.lookup_onboard_pin_pg(alias2) == csid_a

                # 2. Inject a BEFORE UPDATE failure on alias2 -> session B;
                #    PostgreSQL MUST roll back base_fp too so BOTH remain on A!
                await conn.execute(
                    f"""
                    CREATE OR REPLACE FUNCTION {trig_fn}() RETURNS trigger AS $$
                    BEGIN
                        IF NEW.fingerprint = '{alias2}' AND NEW.client_session_id = '{csid_b}' THEN
                            RAISE EXCEPTION 'simulated mid-batch alias2 failure';
                        END IF;
                        RETURN NEW;
                    END;
                    $$ LANGUAGE plpgsql;
                    CREATE TRIGGER {trig_name}
                        BEFORE UPDATE ON core.onboard_pins
                        FOR EACH ROW EXECUTE FUNCTION {trig_fn}();
                    """
                )
                assert await session_mod.set_onboard_pin(
                    base_fp, au_b, csid_b, extra_candidates=[alias2],
                ) is False
                assert await backend.lookup_onboard_pin_pg(base_fp) == csid_a
                assert await backend.lookup_onboard_pin_pg(alias2) == csid_a

                # 3. Drop failure trigger -> normal multi-alias rebind updates BOTH to B.
                await conn.execute(f"DROP TRIGGER IF EXISTS {trig_name} ON core.onboard_pins")
                await conn.execute(f"DROP FUNCTION IF EXISTS {trig_fn}()")
                assert await session_mod.set_onboard_pin(
                    base_fp, au_b, csid_b, extra_candidates=[alias2],
                ) is True
                assert await backend.lookup_onboard_pin_pg(base_fp) == csid_b
                assert await backend.lookup_onboard_pin_pg(alias2) == csid_b

                # 4. Atomic if_absent=True across [base_fp (live B), alias3 (empty)]:
                #    preserves live base_fp on B while claiming empty alias3 for C!
                wrote_any, nx_blocked = await backend.set_onboard_pins_pg(
                    [base_fp, alias3], au_c, csid_c, ttl_seconds=60, if_absent=True,
                )
                assert wrote_any is True
                assert nx_blocked == {base_fp}
                assert await backend.lookup_onboard_pin_pg(base_fp) == csid_b
                assert await backend.lookup_onboard_pin_pg(alias3) == csid_c
        finally:
            await conn.execute(f"DROP TRIGGER IF EXISTS {trig_name} ON core.onboard_pins")
            await conn.execute(f"DROP FUNCTION IF EXISTS {trig_fn}()")
            await conn.execute(
                "DELETE FROM core.onboard_pins WHERE fingerprint = ANY($1::text[])",
                [base_fp, alias2, alias3],
            )


@pytest.mark.asyncio
async def test_live_pg_lazy_identity_preserves_label_across_restart_without_redis(monkeypatch):
    """Round-19 Codex #1: a lazy (persist=False) session minted with a label
    must persist agent_label in core.session_bindings, survive clearing
    _session_identities (restart) with Redis disabled, and resolve with its
    label intact — while rebinding the same session_key to a different UUID
    with label=None must NOT leak the prior agent's label."""
    from src.cache.session_cache import SessionCache, _fallback_cache
    from src.mcp_handlers.context import SessionSignals
    from src.mcp_handlers.identity import persistence, resolution, shared

    monkeypatch.setenv("REDIS_ENABLED", "0")
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_APPLY", raising=False)
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_SHADOW", raising=False)
    monkeypatch.setenv("UNITARES_SESSION_FINGERPRINT_CHECK", "off")
    monkeypatch.setenv("UNITARES_PREFIX_BIND_FINGERPRINT", "strict")

    au1 = str(uuid.uuid4())
    au2 = str(uuid.uuid4())
    sk = f"agent-{au1[:12]}"
    fp = "127.0.0.1:lazybot1"
    sig = SessionSignals(ip_ua_fingerprint=fp, user_agent="test-lazy/1")

    async with _live_test_db_conn() as conn:
        await conn.execute(MIGRATION.read_text(encoding="utf-8"))
        backend = _DirectSessionBackend(conn)
        try:
            in_memory: dict = {}
            bind_fps: dict = {}
            _fallback_cache.clear()
            with patch.object(persistence, "get_db", return_value=backend), \
                 patch.object(resolution, "get_db", return_value=backend), \
                 patch("src.db.get_db", return_value=backend), \
                 patch.object(shared, "_session_identities", in_memory), \
                 patch.object(shared, "_bind_fingerprints", bind_fps), \
                 patch("src.mcp_handlers.context.get_session_signals", return_value=sig), \
                 patch.object(resolution, "_agent_exists_in_postgres", AsyncMock(return_value=False)), \
                 patch.object(resolution, "_substrate_http_reject", AsyncMock(return_value=None)), \
                 patch.object(resolution, "_soft_verify_trajectory", AsyncMock(return_value={})), \
                 patch("src.cache.session_cache.get_redis", AsyncMock(return_value=None)):
                # 1. Cache lazy session with label="LazyBot" (persist=False).
                await persistence._cache_session(
                    sk, au1, display_agent_id="LazyDisplay", label="LazyBot", mint_guard=True,
                )

                # 2. Simulate full server restart: wipe in-memory caches completely.
                in_memory.clear()
                bind_fps.clear()
                _fallback_cache.clear()

                # 3. Resolve via PG-primary path -> label="LazyBot" survives restart!
                res = await resolution.resolve_session_identity(sk, resume=True, persist=False)
                assert res.get("agent_uuid") == au1
                assert res.get("persisted") is False
                assert res.get("source") == "postgres"
                assert res.get("label") == "LazyBot"

                # SessionCache.get() also exposes the label from core.session_bindings.
                sc_row = await SessionCache().get(sk)
                assert sc_row is not None
                assert sc_row["label"] == "LazyBot"
                assert sc_row["agent_label"] == "LazyBot"

                # 4. Same-agent refresh with agent_label=None preserves "LazyBot".
                await backend.upsert_session_binding(
                    sk, au1, display_agent_id="LazyDisplay", expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
                )
                row_same = await backend.get_session_binding(sk)
                assert row_same["agent_label"] == "LazyBot"

                # 5. Rebind to DIFFERENT agent_uuid with agent_label=None must NOT leak "LazyBot".
                await backend.upsert_session_binding(
                    sk, au2, display_agent_id="OtherDisplay", expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
                )
                row_other = await backend.get_session_binding(sk)
                assert row_other["agent_uuid"] == au2
                assert row_other["agent_label"] is None
        finally:
            _fallback_cache.clear()
            await conn.execute(
                "DELETE FROM core.session_bindings WHERE session_key = $1", sk
            )


@pytest.mark.asyncio
async def test_failed_pg_rebind_heals_on_next_read_or_honors_fallback_and_yields_to_newer_pg(
    monkeypatch,
):
    """Claude [P2] #1: when _cache_session(..., mint_guard=False) fails on PG
    while PG still holds an older owner A:
    1. Next read heals PG via upsert_session_binding(mint_guard=False) and returns B (source='postgres').
    2. If PG still fails during heal, next read returns B (source='memory_fallback') and keeps pg_write_failed armed.
    3. If another writer updates PG with bound_at >= fallback.written_at, PG wins and clears fallback."""
    from src.cache.session_cache import (
        SessionCache,
        _fallback_cache,
        _observed_pg_rows,
        record_observed_pg_binding,
    )
    from src.mcp_handlers.identity import persistence, resolution, shared

    monkeypatch.setenv("REDIS_ENABLED", "0")
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_APPLY", raising=False)
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_SHADOW", raising=False)
    monkeypatch.setenv("UNITARES_SESSION_FINGERPRINT_CHECK", "off")
    monkeypatch.setenv("UNITARES_PREFIX_BIND_FINGERPRINT", "off")

    au_a = str(uuid.uuid4())
    au_b = str(uuid.uuid4())
    au_c = str(uuid.uuid4())
    sk = f"agent-{au_a[:12]}"
    t_old = datetime.now(timezone.utc) - timedelta(seconds=60)
    t_future = datetime.now(timezone.utc) + timedelta(seconds=60)

    pg_store: dict[str, dict] = {
        sk: {
            "session_key": sk,
            "agent_uuid": au_a,
            "display_agent_id": "OldA",
            "bound_at": t_old,
            "expires_at": datetime.now(timezone.utc) + timedelta(hours=1),
            "agent_label": "OldA",
        }
    }
    fail_upsert = {"on": True}
    upsert_calls: list[dict] = []

    fake_db = MagicMock()

    async def _get_binding(key):
        row = pg_store.get(key)
        return dict(row) if row else None

    async def _upsert_binding(session_key, agent_uuid, **kwargs):
        upsert_calls.append({"session_key": session_key, "agent_uuid": agent_uuid, **kwargs})
        if fail_upsert["on"]:
            raise RuntimeError("transient PG blip")
        exp_uuid = kwargs.get("expected_agent_uuid")
        exp_bound_at = kwargs.get("expected_bound_at")
        existing = pg_store.get(session_key)
        if exp_uuid is not None and existing is not None:
            if existing["agent_uuid"] != exp_uuid or existing["bound_at"] != exp_bound_at:
                return None  # PostgreSQL exact row CAS rejected stale overwrite
        new_bound_at = datetime.now(timezone.utc)
        pg_store[session_key] = {
            "session_key": session_key,
            "agent_uuid": agent_uuid,
            "display_agent_id": kwargs.get("display_agent_id"),
            "bound_at": new_bound_at,
            "expires_at": kwargs.get("expires_at"),
            "agent_label": kwargs.get("agent_label"),
        }
        record_observed_pg_binding(session_key, agent_uuid, new_bound_at)
        return "updated"

    fake_db.get_session_binding = AsyncMock(side_effect=_get_binding)
    fake_db.upsert_session_binding = AsyncMock(side_effect=_upsert_binding)
    fake_db.get_session = AsyncMock(return_value=None)
    fake_db.refresh_session_binding_ttl = AsyncMock(return_value=True)

    _fallback_cache.clear()
    _observed_pg_rows.clear()
    in_memory: dict = {}
    try:
        with patch.object(persistence, "get_db", return_value=fake_db), \
             patch.object(resolution, "get_db", return_value=fake_db), \
             patch("src.db.get_db", return_value=fake_db), \
             patch.object(shared, "_session_identities", in_memory), \
             patch.object(resolution, "_agent_exists_in_postgres", AsyncMock(return_value=False)), \
             patch.object(resolution, "_substrate_http_reject", AsyncMock(return_value=None)), \
             patch.object(resolution, "_soft_verify_trajectory", AsyncMock(return_value={})), \
             patch("src.cache.session_cache.get_redis", AsyncMock(return_value=None)):
            # Step 0: Process observes initial PG binding (au_a, t_old).
            res_init = await resolution.resolve_session_identity(sk, resume=True, persist=False)
            assert res_init["agent_uuid"] == au_a
            assert res_init["source"] == "postgres"

            # Step 1: Authoritative rebind (mint_guard=False) fails on PG; captures prior (au_a, t_old).
            await persistence._cache_session(
                sk, au_b, display_agent_id="NewB", label="NewB", mint_guard=False,
            )
            assert _fallback_cache[sk]["agent_id"] == au_b
            assert _fallback_cache[sk]["pg_write_failed"] is True
            assert _fallback_cache[sk]["prior_pg_agent_uuid"] == au_a
            assert pg_store[sk]["agent_uuid"] == au_a

            # Step 2: PG STILL fails on heal -> resolution.py AND SessionCache.get() honor B!
            res_still_down = await resolution.resolve_session_identity(sk, resume=True, persist=False)
            assert res_still_down["agent_uuid"] == au_b
            assert res_still_down["source"] == "memory_fallback"
            assert _fallback_cache[sk]["pg_write_failed"] is True

            sc_still_down = await SessionCache().get(sk)
            assert sc_still_down is not None
            assert sc_still_down["agent_id"] == au_b

            # Step 3: PG recovers -> next read heals PG via exact row CAS (au_a, t_old), clears fallback, returns B!
            fail_upsert["on"] = False
            res_healed = await resolution.resolve_session_identity(sk, resume=True, persist=False)
            assert res_healed["agent_uuid"] == au_b
            assert res_healed["source"] == "postgres"
            assert pg_store[sk]["agent_uuid"] == au_b
            assert sk not in _fallback_cache
            assert upsert_calls[-1]["mint_guard"] is False
            assert upsert_calls[-1]["expected_agent_uuid"] == au_a
            assert upsert_calls[-1]["expected_bound_at"] == t_old

            # Step 4: Another failed rebind to A, then external writer updates PG to C -> PG already differs from observed B -> C wins without writing!
            fail_upsert["on"] = True
            await persistence._cache_session(
                sk, au_a, display_agent_id="StaleRetryA", mint_guard=False,
            )
            assert _fallback_cache[sk]["pg_write_failed"] is True
            assert _fallback_cache[sk]["prior_pg_agent_uuid"] == au_b
            fail_upsert["on"] = False
            pg_store[sk] = {
                "session_key": sk,
                "agent_uuid": au_c,
                "display_agent_id": "ExternalNewerC",
                "bound_at": t_future,
                "expires_at": datetime.now(timezone.utc) + timedelta(hours=1),
                "agent_label": "ExternalNewerC",
            }
            upserts_before_ext = len(upsert_calls)
            res_ext = await resolution.resolve_session_identity(sk, resume=True, persist=False)
            assert res_ext["agent_uuid"] == au_c
            assert res_ext["source"] == "postgres"
            assert pg_store[sk]["agent_uuid"] == au_c
            assert sk not in _fallback_cache
            assert len(upsert_calls) == upserts_before_ext
    finally:
        _fallback_cache.clear()
        _observed_pg_rows.clear()


@pytest.mark.asyncio
async def test_live_pg_upsert_session_binding_does_not_carry_spawn_reason_or_fingerprint_across_owner_or_expiry():
    """Claude [P3] #4 (live PostgreSQL): same-UUID live refresh preserves
    spawn_reason and bind_ip_ua when omitted, while rebinding to a different
    UUID OR reclaiming an expired row clears both instead of leaking prior
    owner/expired values."""
    au1 = str(uuid.uuid4())
    au2 = str(uuid.uuid4())
    sk = f"agent-carry-{uuid.uuid4().hex[:10]}"
    future = datetime.now(timezone.utc) + timedelta(hours=1)

    async with _live_test_db_conn() as conn:
        backend = _DirectSessionBackend(conn)
        try:
            # 1. Initial bind for au1 with spawn_reason and bind_ip_ua.
            assert await backend.upsert_session_binding(
                sk, au1, spawn_reason="explicit", bind_ip_ua="10.0.0.1:fp1", expires_at=future,
            ) == "inserted"
            row1 = await backend.get_session_binding(sk)
            assert row1["spawn_reason"] == "explicit"
            assert row1["bind_ip_ua"] == "10.0.0.1:fp1"
            t_initial = row1["bound_at"]

            # 2. Same-UUID live refresh with spawn_reason=None, bind_ip_ua=None preserves both.
            assert await backend.upsert_session_binding(
                sk, au1, spawn_reason=None, bind_ip_ua=None, expires_at=future,
            ) == "updated"
            row_same = await backend.get_session_binding(sk)
            assert row_same["spawn_reason"] == "explicit"
            assert row_same["bind_ip_ua"] == "10.0.0.1:fp1"
            assert row_same["bound_at"] == t_initial

            # 3. Rebind to DIFFERENT UUID au2 with None -> clears BOTH & advances bound_at!
            assert await backend.upsert_session_binding(
                sk, au2, spawn_reason=None, bind_ip_ua=None, expires_at=future,
            ) == "updated"
            row_other = await backend.get_session_binding(sk)
            assert row_other["agent_uuid"] == au2
            assert row_other["spawn_reason"] is None
            assert row_other["bind_ip_ua"] is None
            assert row_other["bound_at"] >= t_initial

            # 4. Reclaim an EXPIRED row (even for same UUID au2) with None -> clears stale values!
            await backend.upsert_session_binding(
                sk, au2, spawn_reason="old-reason", bind_ip_ua="10.0.0.2:oldfp", expires_at=future,
            )
            await conn.execute(
                "UPDATE core.session_bindings SET expires_at = now() - INTERVAL '5 minutes' WHERE session_key = $1",
                sk,
            )
            assert await backend.upsert_session_binding(
                sk, au2, spawn_reason=None, bind_ip_ua=None, expires_at=future,
            ) == "updated"
            row_reclaimed = await backend.get_session_binding(sk)
            assert row_reclaimed["spawn_reason"] is None
            assert row_reclaimed["bind_ip_ua"] is None
        finally:
            await conn.execute("DELETE FROM core.session_bindings WHERE session_key = $1", sk)


@pytest.mark.asyncio
@pytest.mark.parametrize("rich_payload", [False, True])
async def test_failed_pg_rebind_preserves_recovery_state_with_optional_redis_enabled(
    monkeypatch, rich_payload
):
    """Codex [P1] #1: when optional Redis IS enabled and a PG rebind fails
    (pg_outcome == 'error'), mirroring into Redis via SessionCache.bind() or
    raw redis.setex() MUST preserve pg_write_failed=True and written_at in
    _fallback_cache so the next read heals PG instead of reverting to old owner A."""
    import fakeredis.aioredis
    from src.cache.session_cache import (
        SessionCache,
        _fallback_cache,
        _observed_pg_rows,
        record_observed_pg_binding,
    )
    from src.mcp_handlers.identity import persistence, resolution, shared

    monkeypatch.setenv("REDIS_ENABLED", "1")
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_APPLY", raising=False)
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_SHADOW", raising=False)
    monkeypatch.setenv("UNITARES_SESSION_FINGERPRINT_CHECK", "off")
    monkeypatch.setenv("UNITARES_PREFIX_BIND_FINGERPRINT", "off")

    au_a = str(uuid.uuid4())
    au_b = str(uuid.uuid4())
    sk = f"agent-{au_a[:12]}"
    t_old = datetime.now(timezone.utc) - timedelta(seconds=60)

    pg_store: dict[str, dict] = {
        sk: {
            "session_key": sk,
            "agent_uuid": au_a,
            "display_agent_id": "OldA",
            "bound_at": t_old,
            "expires_at": datetime.now(timezone.utc) + timedelta(hours=1),
            "agent_label": "OldA",
        }
    }
    fail_upsert = {"on": True}
    fake_redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    session_cache_inst = SessionCache()

    fake_db = MagicMock()

    async def _get_binding(key):
        row = pg_store.get(key)
        return dict(row) if row else None

    async def _upsert_binding(session_key, agent_uuid, **kwargs):
        if fail_upsert["on"]:
            raise RuntimeError("transient PG blip")
        pg_store[session_key] = {
            "session_key": session_key,
            "agent_uuid": agent_uuid,
            "display_agent_id": kwargs.get("display_agent_id"),
            "bound_at": datetime.now(timezone.utc),
            "expires_at": kwargs.get("expires_at"),
            "agent_label": kwargs.get("agent_label"),
        }
        return "updated"

    fake_db.get_session_binding = AsyncMock(side_effect=_get_binding)
    fake_db.upsert_session_binding = AsyncMock(side_effect=_upsert_binding)
    fake_db.get_session = AsyncMock(return_value=None)
    fake_db.refresh_session_binding_ttl = AsyncMock(return_value=True)

    _fallback_cache.clear()
    _observed_pg_rows.clear()
    in_memory: dict = {}
    try:
        record_observed_pg_binding(sk, au_a, t_old)
        with patch.object(persistence, "get_db", return_value=fake_db), \
             patch.object(resolution, "get_db", return_value=fake_db), \
             patch("src.db.get_db", return_value=fake_db), \
             patch.object(persistence, "_get_redis", return_value=session_cache_inst), \
             patch("src.cache.redis_client.get_redis", AsyncMock(return_value=fake_redis)), \
             patch("src.cache.session_cache.get_redis", AsyncMock(return_value=fake_redis)), \
             patch.object(shared, "_session_identities", in_memory), \
             patch.object(resolution, "_agent_exists_in_postgres", AsyncMock(return_value=False)), \
             patch.object(resolution, "_substrate_http_reject", AsyncMock(return_value=None)), \
             patch.object(resolution, "_soft_verify_trajectory", AsyncMock(return_value={})):
            # Failed PG rebind continues into optional Redis mirror write.
            await persistence._cache_session(
                sk,
                au_b,
                display_agent_id=("NewB" if rich_payload else None),
                label=("NewBLabel" if rich_payload else None),
                mint_guard=False,
            )
            assert _fallback_cache[sk]["agent_id"] == au_b
            assert _fallback_cache[sk]["pg_write_failed"] is True
            assert _fallback_cache[sk].get("written_at")
            assert _fallback_cache[sk].get("prior_pg_agent_uuid") == au_a
            assert pg_store[sk]["agent_uuid"] == au_a

            # PG recovers -> next read heals PG atomically and returns B!
            fail_upsert["on"] = False
            res = await resolution.resolve_session_identity(sk, resume=True, persist=False)
            assert res["agent_uuid"] == au_b
            assert res["source"] == "postgres"
            assert pg_store[sk]["agent_uuid"] == au_b
            assert sk not in _fallback_cache
    finally:
        _fallback_cache.clear()
        _observed_pg_rows.clear()
        await fake_redis.aclose()


@pytest.mark.asyncio
async def test_atomic_conditional_heal_does_not_overwrite_concurrent_owner_c(monkeypatch):
    """Round-28 Codex [P1]: exact zero-clock row CAS (expected_agent_uuid,
    expected_bound_at) rejects overwriting a concurrent owner C committed
    between PG read and heal even across an arbitrary await delay and
    regardless of C's wall-clock timestamp; re-reads PG, clears fallback, and
    returns C."""
    import asyncio
    from src.cache.session_cache import (
        SessionCache,
        _fallback_cache,
        _observed_pg_rows,
        bind_in_memory_fallback,
    )
    from src.mcp_handlers.identity import resolution, shared

    monkeypatch.setenv("REDIS_ENABLED", "0")
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_APPLY", raising=False)
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_SHADOW", raising=False)
    monkeypatch.setenv("UNITARES_SESSION_FINGERPRINT_CHECK", "off")
    monkeypatch.setenv("UNITARES_PREFIX_BIND_FINGERPRINT", "off")

    au_a = str(uuid.uuid4())
    au_b = str(uuid.uuid4())
    au_c = str(uuid.uuid4())
    sk = f"agent-{au_a[:12]}"
    t_old = datetime.now(timezone.utc) - timedelta(seconds=60)
    # Even if C's timestamp were older than wall clock (e.g. arbitrary await
    # delay), exact row CAS rejects because (au_c, t_c) != (au_a, t_old)!
    t_c = t_old + timedelta(seconds=1)

    pg_store: dict[str, dict] = {
        sk: {
            "session_key": sk,
            "agent_uuid": au_a,
            "display_agent_id": "OldA",
            "bound_at": t_old,
            "expires_at": datetime.now(timezone.utc) + timedelta(hours=1),
            "agent_label": "OldA",
        }
    }
    seen_cas: list[tuple] = []

    fake_db = MagicMock()

    async def _get_binding(key):
        row = pg_store.get(key)
        return dict(row) if row else None

    async def _upsert_binding(session_key, agent_uuid, **kwargs):
        exp_uuid = kwargs.get("expected_agent_uuid")
        exp_bound_at = kwargs.get("expected_bound_at")
        seen_cas.append((exp_uuid, exp_bound_at))
        # Simulate arbitrary delay + concurrent writer committing owner C!
        await asyncio.sleep(0.02)
        pg_store[session_key] = {
            "session_key": session_key,
            "agent_uuid": au_c,
            "display_agent_id": "ConcurrentC",
            "bound_at": t_c,
            "expires_at": datetime.now(timezone.utc) + timedelta(hours=1),
            "agent_label": "ConcurrentC",
        }
        if exp_uuid is not None:
            if (
                pg_store[session_key]["agent_uuid"] != exp_uuid
                or pg_store[session_key]["bound_at"] != exp_bound_at
            ):
                return None  # exact row CAS rejected stale overwrite!
        pg_store[session_key]["agent_uuid"] = agent_uuid
        return "updated"

    fake_db.get_session_binding = AsyncMock(side_effect=_get_binding)
    fake_db.upsert_session_binding = AsyncMock(side_effect=_upsert_binding)
    fake_db.get_session = AsyncMock(return_value=None)
    fake_db.refresh_session_binding_ttl = AsyncMock(return_value=True)

    _fallback_cache.clear()
    _observed_pg_rows.clear()
    try:
        bind_in_memory_fallback(
            sk,
            au_b,
            display_agent_id="FailedRebindB",
            pg_write_failed=True,
            prior_pg_agent_uuid=au_a,
            prior_pg_bound_at=t_old,
        )
        with patch.object(resolution, "get_db", return_value=fake_db), \
             patch("src.db.get_db", return_value=fake_db), \
             patch.object(shared, "_session_identities", {}), \
             patch.object(resolution, "_agent_exists_in_postgres", AsyncMock(return_value=False)), \
             patch.object(resolution, "_substrate_http_reject", AsyncMock(return_value=None)), \
             patch.object(resolution, "_soft_verify_trajectory", AsyncMock(return_value={})), \
             patch("src.cache.session_cache.get_redis", AsyncMock(return_value=None)):
            res = await resolution.resolve_session_identity(sk, resume=True, persist=False)
            assert res["agent_uuid"] == au_c
            assert res["source"] == "postgres"
            assert pg_store[sk]["agent_uuid"] == au_c
            assert sk not in _fallback_cache
            assert seen_cas == [(au_a, t_old)]

            # Verify SessionCache.get() also honors concurrent owner C when CAS rejects.
            pg_store[sk]["agent_uuid"] = au_a
            pg_store[sk]["bound_at"] = t_old
            bind_in_memory_fallback(
                sk,
                au_b,
                display_agent_id="FailedRebindB",
                pg_write_failed=True,
                prior_pg_agent_uuid=au_a,
                prior_pg_bound_at=t_old,
            )
            sc_res = await SessionCache().get(sk)
            assert sc_res is not None
            assert sc_res["agent_id"] == au_c
            assert sk not in _fallback_cache
    finally:
        _fallback_cache.clear()
        _observed_pg_rows.clear()


@pytest.mark.asyncio
async def test_cold_process_failed_rebind_conflict_fails_closed(monkeypatch):
    """Round-28 Codex [P1]: if a cold process (never observed prior PG row)
    fails a non-mint_guard rebind to B and PG now holds a different live owner
    A, reconciliation cannot tell whether A is older than B or a newer
    concurrent owner C — it MUST fail closed (pg_lookup_exception / None),
    never overwriting PG and never silently resuming A."""
    from src.cache.session_cache import (
        SessionCache,
        _fallback_cache,
        _observed_pg_rows,
        bind_in_memory_fallback,
    )
    from src.mcp_handlers.identity import resolution, shared

    monkeypatch.setenv("REDIS_ENABLED", "0")
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_APPLY", raising=False)
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_SHADOW", raising=False)
    monkeypatch.setenv("UNITARES_SESSION_FINGERPRINT_CHECK", "off")
    monkeypatch.setenv("UNITARES_PREFIX_BIND_FINGERPRINT", "off")

    au_a = str(uuid.uuid4())
    au_b = str(uuid.uuid4())
    sk = f"agent-{au_a[:12]}"
    t_old = datetime.now(timezone.utc) - timedelta(seconds=60)
    pg_row = {
        "session_key": sk,
        "agent_uuid": au_a,
        "display_agent_id": "UnknownOwnerA",
        "bound_at": t_old,
        "expires_at": datetime.now(timezone.utc) + timedelta(hours=1),
        "agent_label": "UnknownOwnerA",
    }

    fake_db = MagicMock()
    fake_db.get_session_binding = AsyncMock(return_value=dict(pg_row))
    fake_db.upsert_session_binding = AsyncMock(return_value="updated")
    fake_db.get_session = AsyncMock(return_value=None)

    _fallback_cache.clear()
    _observed_pg_rows.clear()
    try:
        # Cold process: no prior_pg_agent_uuid / prior_pg_bound_at observed!
        bind_in_memory_fallback(sk, au_b, display_agent_id="ColdFailedB", pg_write_failed=True)
        assert "prior_pg_agent_uuid" not in _fallback_cache[sk]

        with patch.object(resolution, "get_db", return_value=fake_db), \
             patch("src.db.get_db", return_value=fake_db), \
             patch.object(shared, "_session_identities", {}), \
             patch.object(resolution, "_agent_exists_in_postgres", AsyncMock(return_value=False)), \
             patch.object(resolution, "_substrate_http_reject", AsyncMock(return_value=None)), \
             patch.object(resolution, "_soft_verify_trajectory", AsyncMock(return_value={})), \
             patch("src.cache.session_cache.get_redis", AsyncMock(return_value=None)):
            # Read 1 fails closed without overwriting PG, evicts un-healable
            # fallback, and records PG's live owner so retries do not lock out!
            res = await resolution.resolve_session_identity(sk, resume=True, persist=False)
            assert res.get("resume_failed") is True
            assert res.get("error") == "session_resolve_miss"
            assert res.get("reason") == "pg_lookup_exception"
            assert res.get("agent_uuid") != au_a
            fake_db.upsert_session_binding.assert_not_awaited()
            assert sk not in _fallback_cache

            # Direct SessionCache.get() with an armed cold-process fallback also
            # fails closed on Read 1 (raise_on_pg_error=True vs False).
            bind_in_memory_fallback(sk, au_b, display_agent_id="ColdFailedB", pg_write_failed=True, prior_pg_snapshot=(None, None))
            with pytest.raises(RuntimeError, match="PostgreSQL session binding lookup failed"):
                await SessionCache().get(sk)
            assert sk not in _fallback_cache

            bind_in_memory_fallback(sk, au_b, display_agent_id="ColdFailedB", pg_write_failed=True, prior_pg_snapshot=(None, None))
            sc_res = await SessionCache().get(sk, raise_on_pg_error=False)
            assert sc_res is None
            assert sk not in _fallback_cache
            fake_db.upsert_session_binding.assert_not_awaited()

            # Retry after eviction cleanly resolves PG's live owner A!
            retry_res = await SessionCache().get(sk)
            assert retry_res is not None
            assert retry_res["agent_id"] == au_a
    finally:
        _fallback_cache.clear()
        _observed_pg_rows.clear()


@pytest.mark.asyncio
async def test_live_pg_upsert_session_binding_exact_row_cas_atomic_guard():
    """Round-28 Codex [P1] (live PostgreSQL): exact zero-clock row CAS
    (expected_agent_uuid, expected_bound_at) accepts ONLY when PG still holds
    that exact (agent_uuid, bound_at) or the row is expired, rejects any
    intervening owner or bound_at change regardless of elapsed time or clock
    skew, validates partial CAS arguments, populates observed PG coordinates via
    RETURNING bound_at, and confirms migration 091 drops DEFAULT '' on
    core.identity_anchors.session_key."""
    from src.cache.session_cache import _observed_pg_rows, get_observed_pg_binding

    au_a = str(uuid.uuid4())
    au_b = str(uuid.uuid4())
    au_c = str(uuid.uuid4())
    sk = f"agent-cas-{uuid.uuid4().hex[:10]}"
    future = datetime.now(timezone.utc) + timedelta(hours=1)

    _observed_pg_rows.clear()
    async with _live_test_db_conn() as conn:
        await conn.execute(MIGRATION.read_text(encoding="utf-8"))
        # Round-27 Claude [P3] #5: session_key must have NO default after migration 091.
        col_default = await conn.fetchval(
            """
            SELECT column_default FROM information_schema.columns
            WHERE table_schema = 'core'
              AND table_name = 'identity_anchors'
              AND column_name = 'session_key'
            """
        )
        assert col_default is None

        backend = _DirectSessionBackend(conn)
        try:
            assert await backend.upsert_session_binding(
                sk, au_a, expires_at=future,
            ) == "inserted"
            row_a = await backend.get_session_binding(sk)
            assert get_observed_pg_binding(sk) == (au_a, row_a["bound_at"])

            # Partial CAS arguments must be rejected loudly.
            with pytest.raises(ValueError, match="must both be set"):
                await backend.upsert_session_binding(
                    sk, au_b, expires_at=future, expected_agent_uuid=au_a,
                )

            # Wrong expected_agent_uuid -> rejected atomically!
            assert await backend.upsert_session_binding(
                sk,
                au_b,
                expires_at=future,
                mint_guard=False,
                expected_agent_uuid=au_c,
                expected_bound_at=row_a["bound_at"],
            ) is None
            assert (await backend.get_session_binding(sk))["agent_uuid"] == au_a

            # Wrong expected_bound_at -> rejected atomically!
            assert await backend.upsert_session_binding(
                sk,
                au_b,
                expires_at=future,
                mint_guard=False,
                expected_agent_uuid=au_a,
                expected_bound_at=row_a["bound_at"] - timedelta(seconds=1),
            ) is None
            assert (await backend.get_session_binding(sk))["agent_uuid"] == au_a

            # Exact (au_a, row_a["bound_at"]) match -> accepted atomically!
            assert await backend.upsert_session_binding(
                sk,
                au_b,
                expires_at=future,
                mint_guard=False,
                expected_agent_uuid=au_a,
                expected_bound_at=row_a["bound_at"],
            ) == "updated"
            row_b = await backend.get_session_binding(sk)
            assert row_b["agent_uuid"] == au_b
            assert get_observed_pg_binding(sk) == (au_b, row_b["bound_at"])

            # Re-running stale CAS with old (au_a, row_a["bound_at"]) fails!
            assert await backend.upsert_session_binding(
                sk,
                au_c,
                expires_at=future,
                mint_guard=False,
                expected_agent_uuid=au_a,
                expected_bound_at=row_a["bound_at"],
            ) is None
            assert (await backend.get_session_binding(sk))["agent_uuid"] == au_b

            # Expired row with stale CAS coords is rejected (consistent with a
            # deleted/reaped row — CAS UPDATE never resurrects expired/deleted
            # bindings), while a normal non-CAS upsert reclaims the expired row.
            await conn.execute(
                "UPDATE core.session_bindings SET expires_at = now() - INTERVAL '5 minutes' WHERE session_key = $1",
                sk,
            )
            assert await backend.upsert_session_binding(
                sk,
                au_c,
                expires_at=future,
                mint_guard=False,
                expected_agent_uuid=au_a,
                expected_bound_at=row_a["bound_at"],
            ) is None
            assert await backend.get_session_binding(sk) is None

            assert await backend.upsert_session_binding(
                sk,
                au_c,
                expires_at=future,
                mint_guard=True,
            ) == "updated"
            assert (await backend.get_session_binding(sk))["agent_uuid"] == au_c
        finally:
            _observed_pg_rows.clear()
            await conn.execute("DELETE FROM core.session_bindings WHERE session_key = $1", sk)


@pytest.mark.asyncio
async def test_onboard_pin_read_and_shadow_observe_honor_half_second_budget(monkeypatch):
    """Round-27 Claude [P2] #3: onboard-pin PG read timeout is 0.5s (separate
    from 2.0s write timeout) and _shadow_pin_observe caps total wall budget at 0.5s."""
    import asyncio
    import time
    from src.mcp_handlers.context import SessionSignals
    from src.mcp_handlers.identity import session as session_mod

    assert session_mod._ONBOARD_PIN_PG_READ_TIMEOUT == 0.5
    assert session_mod._ONBOARD_PIN_PG_WRITE_TIMEOUT == 2.0

    monkeypatch.setenv("REDIS_ENABLED", "0")
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_APPLY", raising=False)
    monkeypatch.setattr(session_mod, "_ONBOARD_PIN_PG_READ_TIMEOUT", 0.1)

    async def _stalled_lookup(_fp, **_kw):
        await asyncio.sleep(2.0)
        return None

    fake_db = MagicMock()
    fake_db.lookup_onboard_pin_record_pg = AsyncMock(side_effect=_stalled_lookup)

    with patch("src.db.get_db", return_value=fake_db):
        t0 = time.monotonic()
        rec = await session_mod.lookup_onboard_pin_record("ua:stalled")
        elapsed_lookup = time.monotonic() - t0
        assert rec is None
        assert elapsed_lookup < 0.5

        t1 = time.monotonic()
        sig = SessionSignals(ip_ua_fingerprint="127.0.0.1:stalled", user_agent="test/1")
        await session_mod._shadow_pin_observe(sig, {}, "agent-123456789012")
        elapsed_obs = time.monotonic() - t1
        assert elapsed_obs < 0.5


@pytest.mark.asyncio
async def test_session_mixin_pre_091_fallback_without_agent_label_or_anchors(monkeypatch, caplog):
    """Claude [P2] #3: on a pre-091 DB lacking core.session_bindings.agent_label
    and core.identity_anchors, SessionMixin warns once per process and falls
    back cleanly to pre-091 SQL without failing resumes."""
    import logging
    from contextlib import asynccontextmanager
    from src.db.mixins import session as session_mixin_mod

    monkeypatch.setattr(session_mixin_mod, "_WARNED_MISSING_091_AGENT_LABEL", False)
    monkeypatch.setattr(session_mixin_mod, "_WARNED_MISSING_091_IDENTITY_ANCHORS", False)

    class _FakeUndefinedCol(Exception):
        sqlstate = "42703"

    class _FakeUndefinedTable(Exception):
        sqlstate = "42P01"

    class _Pre091Conn:
        def __init__(self):
            self.queries: list[str] = []

        async def fetchrow(self, sql, *args):
            self.queries.append(sql)
            if "core.identity_anchors" in sql:
                raise _FakeUndefinedTable('relation "core.identity_anchors" does not exist')
            if "agent_label" in sql and "NULL::text AS agent_label" not in sql:
                raise _FakeUndefinedCol('column "agent_label" does not exist')
            if "INSERT INTO core.session_bindings" in sql:
                return {"inserted": True}
            return {
                "session_key": args[0],
                "agent_uuid": "11111111-1111-1111-1111-111111111111",
                "public_agent_id": None,
                "display_agent_id": "Pre091Agent",
                "api_key_hash": None,
                "spawn_reason": None,
                "bind_ip_ua": None,
                "trajectory_required": False,
                "bind_count": 1,
                "bound_at": datetime.now(timezone.utc),
                "expires_at": None,
                "agent_label": None,
            }

        async def execute(self, sql, *args):
            self.queries.append(sql)
            if "core.identity_anchors" in sql:
                raise _FakeUndefinedTable('relation "core.identity_anchors" does not exist')
            return "INSERT 0 1"

    class _Pre091Backend(session_mixin_mod.SessionMixin):
        def __init__(self):
            self.conn = _Pre091Conn()

        @asynccontextmanager
        async def acquire(self):
            yield self.conn

    backend = _Pre091Backend()
    with caplog.at_level(logging.WARNING, logger="src.db.mixins.session"):
        # First get_session_binding hits UndefinedColumnError -> warns once -> falls back cleanly!
        row1 = await backend.get_session_binding("agent-pre091")
        assert row1 is not None and row1["display_agent_id"] == "Pre091Agent" and row1["agent_label"] is None
        assert backend._has_session_binding_agent_label is False

        # Subsequent upsert & get go straight to pre-091 SQL (no extra error query!).
        q_before = len(backend.conn.queries)
        assert await backend.upsert_session_binding(
            "agent-pre091", "11111111-1111-1111-1111-111111111111", agent_label="IgnoredPre091",
        ) == "inserted"
        row2 = await backend.get_session_binding("agent-pre091")
        assert row2 is not None
        assert len(backend.conn.queries) == q_before + 2

        # Missing core.identity_anchors fails soft with once-per-process warning!
        assert await backend.set_identity_anchor_pg("ua:fp", "uuid-1", "agent-1") is False
        assert await backend.lookup_identity_anchor_pg("ua:fp") is None

    label_warns = [r for r in caplog.records if "agent_label column is absent" in r.message]
    anchor_warns = [r for r in caplog.records if "core.identity_anchors table is absent" in r.message]
    assert len(label_warns) == 1
    assert len(anchor_warns) == 1


@pytest.mark.asyncio
async def test_health_check_tailored_first_action_for_unreachable_optional_redis_in_postgres_mode(
    monkeypatch, tmp_path
):
    """Claude [P3] #4: when identity_continuity_mode == 'postgres' and
    configured optional Redis is unreachable (redis_cache.status == 'unavailable'
    in degraded_checks), first_action must surface the tailored optional-Redis
    guidance instead of generic 'Review the first degraded component: ...'."""
    from src.services import runtime_queries

    monkeypatch.setenv("REDIS_ENABLED", "1")
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_APPLY", raising=False)
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_SHADOW", raising=False)

    mock_audit = MagicMock()
    mock_audit.log_file = tmp_path / "audit_log.jsonl"
    mock_audit.log_file.write_text("{}\n")

    fake_db = AsyncMock()
    fake_db.health_check = AsyncMock(return_value={"status": "healthy", "backend": "postgres"})
    fake_db.init = AsyncMock()
    fake_cal = MagicMock()
    fake_cal.get_pending_updates.return_value = 0
    fake_kg = AsyncMock()
    fake_kg.health_check = AsyncMock(return_value={"status": "healthy"})

    fake_server = MagicMock()
    fake_server.SERVER_VERSION = "5.3.0"
    fake_server.agent_metadata = {}
    fake_server.monitors = {}

    with patch("src.calibration.calibration_checker", fake_cal), \
         patch("src.telemetry.telemetry_collector", MagicMock()), \
         patch("src.audit_log.audit_logger", mock_audit), \
         patch("src.db.get_db", return_value=fake_db), \
         patch("src.embeddings.embeddings_available", return_value=True), \
         patch("src.knowledge_graph.backend_supports_semantic_search", return_value=True), \
         patch("src.calibration_db.calibration_health_check_async", AsyncMock(return_value={"status": "healthy", "backend": "postgres"})), \
         patch("src.audit_db.audit_health_check_async", AsyncMock(return_value={"status": "healthy", "backend": "postgres"})), \
         patch("src.knowledge_graph.get_knowledge_graph", AsyncMock(return_value=fake_kg)), \
         patch("src.cache.is_redis_enabled", return_value=True), \
         patch("src.cache.is_redis_available", return_value=False), \
         patch("src.cache.get_redis", AsyncMock(return_value=None)), \
         patch("src.services.runtime_queries._probe_lease_plane_boundary", AsyncMock(return_value={"status": "not_configured"})), \
         patch("src.background_task_health.health_check", return_value={"status": "healthy"}):
        data = await runtime_queries.get_health_check_data({"lite": True}, server=fake_server)

    assert data["identity_continuity_mode"] == "postgres"
    assert data["checks"]["redis_cache"]["status"] == "unavailable"
    assert data["checks"]["identity_continuity"]["status"] == "warning"
    assert "redis_cache" in data["operator_summary"]["degraded_checks"]
    assert "identity_continuity" in data["operator_summary"]["degraded_checks"]
    assert data["operator_summary"]["failing_checks"] == []
    assert "Check optional Redis cache connectivity" in data["operator_summary"]["first_action"]
    assert "PostgreSQL remains authoritative" in data["operator_summary"]["first_action"]

    # Round-26 Claude [P3] #3: lite=False also reports configured_but_unavailable
    # (never claiming "not configured" when Redis is enabled and unreachable).
    with patch("src.calibration.calibration_checker", fake_cal), \
         patch("src.telemetry.telemetry_collector", MagicMock()), \
         patch("src.audit_log.audit_logger", mock_audit), \
         patch("src.db.get_db", return_value=fake_db), \
         patch("src.embeddings.embeddings_available", return_value=True), \
         patch("src.knowledge_graph.backend_supports_semantic_search", return_value=True), \
         patch("src.calibration_db.calibration_health_check_async", AsyncMock(return_value={"status": "healthy", "backend": "postgres"})), \
         patch("src.audit_db.audit_health_check_async", AsyncMock(return_value={"status": "healthy", "backend": "postgres"})), \
         patch("src.knowledge_graph.get_knowledge_graph", AsyncMock(return_value=fake_kg)), \
         patch("src.cache.is_redis_enabled", return_value=True), \
         patch("src.cache.is_redis_available", return_value=False), \
         patch("src.cache.get_redis", AsyncMock(return_value=None)), \
         patch("src.services.runtime_queries._probe_lease_plane_boundary", AsyncMock(return_value={"status": "not_configured"})), \
         patch("src.background_task_health.health_check", return_value={"status": "healthy"}):
        full_data = await runtime_queries.get_health_check_data({"lite": False}, server=fake_server)

    full_ic = full_data["checks"]["identity_continuity"]
    assert full_ic["status"] == "warning"
    assert full_ic["configured_but_unavailable"] is True
    assert "not configured" not in full_ic["note"].lower()
    assert "not configured" not in full_ic["capabilities"]["metadata_cache"].lower()


@pytest.mark.asyncio
async def test_health_check_deep_probes_missing_migration_091(monkeypatch, tmp_path):
    """Round-25 Codex [P2]: get_health_check_data() probes PostgreSQL migration
    091 schema when continuity mode is 'postgres' and surfaces status='warning',
    migration_091_missing, and actionable first_action naming 091_identity_anchors.sql."""
    from contextlib import asynccontextmanager
    from src.services import runtime_queries

    monkeypatch.setenv("REDIS_ENABLED", "0")
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_APPLY", raising=False)
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_SHADOW", raising=False)

    mock_audit = MagicMock()
    mock_audit.log_file = tmp_path / "audit_log.jsonl"
    mock_audit.log_file.write_text("{}\n")

    class _Pre091HealthConn:
        async def fetchrow(self, _sql):
            return {
                "has_session_bindings": True,
                "has_agent_label": False,
                "has_identity_anchors": False,
            }

    class _Pre091HealthDB:
        async def init(self):
            return None

        async def health_check(self):
            return {"status": "healthy", "backend": "postgres"}

        @asynccontextmanager
        async def acquire(self):
            yield _Pre091HealthConn()

    fake_cal = MagicMock()
    fake_cal.get_pending_updates.return_value = 0
    fake_kg = AsyncMock()
    fake_kg.health_check = AsyncMock(return_value={"status": "healthy"})

    fake_server = MagicMock()
    fake_server.SERVER_VERSION = "5.3.0"
    fake_server.agent_metadata = {}
    fake_server.monitors = {}

    with patch("src.calibration.calibration_checker", fake_cal), \
         patch("src.telemetry.telemetry_collector", MagicMock()), \
         patch("src.audit_log.audit_logger", mock_audit), \
         patch("src.db.get_db", return_value=_Pre091HealthDB()), \
         patch("src.embeddings.embeddings_available", return_value=True), \
         patch("src.knowledge_graph.backend_supports_semantic_search", return_value=True), \
         patch("src.calibration_db.calibration_health_check_async", AsyncMock(return_value={"status": "healthy", "backend": "postgres"})), \
         patch("src.audit_db.audit_health_check_async", AsyncMock(return_value={"status": "healthy", "backend": "postgres"})), \
         patch("src.knowledge_graph.get_knowledge_graph", AsyncMock(return_value=fake_kg)), \
         patch("src.cache.is_redis_enabled", return_value=False), \
         patch("src.cache.is_redis_available", return_value=False), \
         patch("src.services.runtime_queries._probe_lease_plane_boundary", AsyncMock(return_value={"status": "not_configured"})), \
         patch("src.background_task_health.health_check", return_value={"status": "healthy"}):
        data = await runtime_queries.get_health_check_data({"lite": True}, server=fake_server)

    ic = data["checks"]["identity_continuity"]
    assert ic["mode"] == "postgres"
    assert ic["status"] == "warning"
    assert ic["migration_091_missing"] == [
        "core.session_bindings.agent_label",
        "core.identity_anchors",
    ]
    assert "identity_continuity" in data["operator_summary"]["degraded_checks"]
    assert "091_identity_anchors.sql" in data["operator_summary"]["first_action"]


@pytest.mark.asyncio
@pytest.mark.parametrize("reread_mode", ["error", "timeout", "miss"])
async def test_rejected_conditional_heal_reread_failure_never_returns_stale_owner_a(
    monkeypatch, reread_mode
):
    """Round-26 Codex [P1]: when conditional heal is rejected (concurrent writer
    committed a newer binding C) and the subsequent PG reread errors, times out,
    or observes a clean miss, NEITHER resolution.py NOR SessionCache.get() may
    return the superseded owner A. On reread error/timeout, resolution.py fails
    closed with pg_lookup_exception and preserves the fallback entry."""
    import asyncio
    from src.cache import session_cache as sc_mod
    from src.cache.session_cache import (
        SessionCache,
        _fallback_cache,
        bind_in_memory_fallback,
    )
    from src.mcp_handlers.identity import resolution, shared

    monkeypatch.setenv("REDIS_ENABLED", "0")
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_APPLY", raising=False)
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_SHADOW", raising=False)
    monkeypatch.setenv("UNITARES_SESSION_FINGERPRINT_CHECK", "off")
    monkeypatch.setenv("UNITARES_PREFIX_BIND_FINGERPRINT", "off")
    monkeypatch.setattr(sc_mod, "_PG_SESSION_OP_TIMEOUT", 0.05)
    monkeypatch.setattr(sc_mod, "_PG_SESSION_CACHE_GET_TIMEOUT", 0.15)

    au_a = str(uuid.uuid4())
    au_b = str(uuid.uuid4())
    sk = f"agent-{au_a[:12]}"
    t_old = datetime.now(timezone.utc) - timedelta(seconds=60)
    stale_a_row = {
        "session_key": sk,
        "agent_uuid": au_a,
        "display_agent_id": "SupersededA",
        "bound_at": t_old,
        "expires_at": datetime.now(timezone.utc) + timedelta(hours=1),
        "agent_label": "SupersededA",
    }

    calls = {"reads": 0}

    async def _get_binding(_key):
        calls["reads"] += 1
        if calls["reads"] % 2 == 1:
            return dict(stale_a_row)
        if reread_mode == "error":
            raise ConnectionError("PG dropped during reread")
        if reread_mode == "timeout":
            await asyncio.sleep(5.0)
        return None

    fake_db = MagicMock()
    fake_db.get_session_binding = AsyncMock(side_effect=_get_binding)
    fake_db.upsert_session_binding = AsyncMock(return_value=None)  # rejected atomically!
    fake_db.get_session = AsyncMock(return_value=None)

    _fallback_cache.clear()
    try:
        bind_in_memory_fallback(
            sk,
            au_b,
            display_agent_id="FailedRebindB",
            pg_write_failed=True,
            prior_pg_agent_uuid=au_a,
            prior_pg_bound_at=t_old,
        )
        with patch.object(resolution, "get_db", return_value=fake_db), \
             patch("src.db.get_db", return_value=fake_db), \
             patch.object(shared, "_session_identities", {}), \
             patch.object(resolution, "_agent_exists_in_postgres", AsyncMock(return_value=False)), \
             patch.object(resolution, "_substrate_http_reject", AsyncMock(return_value=None)), \
             patch.object(resolution, "_soft_verify_trajectory", AsyncMock(return_value={})), \
             patch("src.cache.session_cache.get_redis", AsyncMock(return_value=None)):
            res = await resolution.resolve_session_identity(sk, resume=True, persist=False)
            assert res.get("agent_uuid") != au_a
            if reread_mode in ("error", "timeout"):
                assert res.get("resume_failed") is True
                assert res.get("error") == "session_resolve_miss"
                assert res.get("reason") == "pg_lookup_exception"
                assert sk in _fallback_cache and _fallback_cache[sk]["pg_write_failed"] is True
            else:
                # Clean miss confirmed: fallback cleared, never returned stale A!
                assert sk not in _fallback_cache

            # SessionCache.get() also never returns superseded A!
            calls["reads"] = 0
            bind_in_memory_fallback(
                sk,
                au_b,
                display_agent_id="FailedRebindB",
                pg_write_failed=True,
                prior_pg_agent_uuid=au_a,
                prior_pg_bound_at=t_old,
            )
            if reread_mode in ("error", "timeout"):
                with pytest.raises(RuntimeError, match="PostgreSQL session binding lookup failed"):
                    await SessionCache().get(sk)
                calls["reads"] = 0
                sc_val = await SessionCache().get(sk, raise_on_pg_error=False)
                assert sc_val is None
                assert sk in _fallback_cache and _fallback_cache[sk]["pg_write_failed"] is True
            else:
                sc_val = await SessionCache().get(sk)
                assert sc_val is None
                assert sk not in _fallback_cache
    finally:
        _fallback_cache.clear()


@pytest.mark.asyncio
async def test_armed_failed_rebind_blocks_fallback_resolution_paths_and_allows_matching_heal(
    monkeypatch,
):
    """Round-29 Codex [P1] #2: when core.session_bindings has no row and an
    in-process pg_write_failed=True fallback is armed for owner B:
      1. PATH 2 (core.sessions) holding old owner A MUST fail closed
         (pg_lookup_exception), NEVER resume A, NEVER call _cache_session(A),
         and preserve B's armed fallback intact!
      2. PATH 2 (core.sessions) holding matching owner B resumes B and heals PG
         (clearing B's armed fallback).
      3. Optional Redis read-through (PATH 1.5) holding old owner A MUST fail
         closed and preserve B's armed fallback intact!
      4. Keyed session resolution (PATH 3) resolving old owner A MUST fail
         closed and preserve B's armed fallback intact!
    """
    from types import SimpleNamespace
    from src.cache.session_cache import (
        _fallback_cache,
        _observed_pg_rows,
        bind_in_memory_fallback,
    )
    from src.mcp_handlers.identity import persistence, resolution, shared

    monkeypatch.setenv("REDIS_ENABLED", "0")
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_APPLY", raising=False)
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_SHADOW", raising=False)
    monkeypatch.setenv("UNITARES_SESSION_FINGERPRINT_CHECK", "off")
    monkeypatch.setenv("UNITARES_PREFIX_BIND_FINGERPRINT", "off")

    au_a = str(uuid.uuid4())
    au_b = str(uuid.uuid4())
    sk = f"mcp-fallback-{au_a[:12]}"
    future = datetime.now(timezone.utc) + timedelta(hours=1)

    session_a = SimpleNamespace(
        session_id=sk,
        agent_id=au_a,
        is_active=True,
        expires_at=future,
        client_info={},
    )
    session_b = SimpleNamespace(
        session_id=sk,
        agent_id=au_b,
        is_active=True,
        expires_at=future,
        client_info={},
    )

    fake_db = MagicMock()
    fake_db.get_session_binding = AsyncMock(return_value=None)
    fake_db.get_session = AsyncMock(return_value=session_a)
    fake_db.upsert_session_binding = AsyncMock(return_value="inserted")
    fake_db.update_session_activity = AsyncMock(return_value=True)

    _fallback_cache.clear()
    _observed_pg_rows.clear()
    try:
        # 1. Exact Codex + Round-43 Claude [P2] #1 scenario: Redis disabled,
        #    missing core.session_bindings, core.sessions has A, armed
        #    pg_write_failed=True fallback has B.
        #    Call 1 fails closed (pg_lookup_exception) AND evicts un-healable
        #    fallback; Call 2 (retry) resolves core.sessions A cleanly without
        #    locking out for 24h!
        bind_in_memory_fallback(sk, au_b, display_agent_id="ReboundB", pg_write_failed=True)
        with patch.object(resolution, "get_db", return_value=fake_db), \
             patch.object(persistence, "get_db", return_value=fake_db), \
             patch("src.db.get_db", return_value=fake_db), \
             patch.object(shared, "_session_identities", {}), \
             patch.object(resolution, "_agent_exists_in_postgres", AsyncMock(return_value=True)), \
             patch.object(resolution, "_get_agent_label", AsyncMock(return_value="AgentA")), \
             patch.object(resolution, "_get_agent_status", AsyncMock(return_value="active")), \
             patch.object(resolution, "_substrate_http_reject", AsyncMock(return_value=None)), \
             patch.object(resolution, "_soft_verify_trajectory", AsyncMock(return_value={})), \
             patch("src.cache.session_cache.get_redis", AsyncMock(return_value=None)):
            res_p2 = await resolution.resolve_session_identity(sk, resume=True, persist=False)
            assert res_p2.get("resume_failed") is True
            assert res_p2.get("error") == "session_resolve_miss"
            assert res_p2.get("reason") == "pg_lookup_exception"
            assert res_p2.get("agent_uuid") != au_a
            fake_db.upsert_session_binding.assert_not_awaited()
            assert sk not in _fallback_cache

            # Retry after eviction cleanly resolves core.sessions A (no 24h lockout)!
            res_p2_retry = await resolution.resolve_session_identity(sk, resume=True, persist=False)
            assert res_p2_retry["agent_uuid"] == au_a
            assert res_p2_retry["source"] == "postgres"
            fake_db.upsert_session_binding.assert_awaited_once()

            # 2. Matching owner B in core.sessions resumes B and heals PG cleanly!
            shared._session_identities.clear()
            fake_db.upsert_session_binding.reset_mock()
            bind_in_memory_fallback(sk, au_b, display_agent_id="ReboundB", pg_write_failed=True)
            fake_db.get_session = AsyncMock(return_value=session_b)
            res_p2_b = await resolution.resolve_session_identity(sk, resume=True, persist=False)
            assert res_p2_b["agent_uuid"] == au_b
            assert res_p2_b["source"] == "postgres"
            fake_db.upsert_session_binding.assert_awaited_once()
            assert sk not in _fallback_cache

            # 3. Optional Redis read-through (PATH 1.5) holding stale A fails closed and evicts!
            monkeypatch.setenv("REDIS_ENABLED", "1")
            fake_db.get_session = AsyncMock(return_value=None)
            fake_db.upsert_session_binding.reset_mock()
            bind_in_memory_fallback(sk, au_b, display_agent_id="ReboundB", pg_write_failed=True)
            fake_redis_cache = MagicMock()
            fake_redis_cache.get = AsyncMock(return_value={"agent_id": au_a, "display_agent_id": "OldA"})
            with patch.object(resolution, "_get_redis", return_value=fake_redis_cache):
                res_redis = await resolution.resolve_session_identity(sk, resume=True, persist=False)
            assert res_redis.get("resume_failed") is True
            assert res_redis.get("error") == "session_resolve_miss"
            assert res_redis.get("reason") == "pg_lookup_exception"
            assert res_redis.get("agent_uuid") != au_a
            fake_db.upsert_session_binding.assert_not_awaited()
            assert sk not in _fallback_cache

            # 4. Keyed session (PATH 3) resolving A while armed fallback holds B fails closed and evicts!
            monkeypatch.setenv("REDIS_ENABLED", "0")
            keyed_sk = f"agent-{au_a[:12]}-{'a' * 20}"
            bind_in_memory_fallback(keyed_sk, au_b, display_agent_id="ReboundB", pg_write_failed=True)
            with patch(
                "src.mcp_handlers.identity.stable_session.resolve_keyed",
                AsyncMock(return_value=(au_a, None)),
            ), patch.object(resolution, "_keyed_bind_fingerprint", AsyncMock(return_value=None)):
                res_keyed = await resolution.resolve_session_identity(keyed_sk, resume=True, persist=False)
            assert res_keyed.get("resume_failed") is True
            assert res_keyed.get("error") == "session_resolve_miss"
            assert res_keyed.get("reason") == "pg_lookup_exception"
            assert res_keyed.get("agent_uuid") != au_a
            assert keyed_sk not in _fallback_cache
    finally:
        _fallback_cache.clear()
        _observed_pg_rows.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize("fallback_path", ["redis_readthrough", "memory_fallback"])
async def test_blocked_pg_promotion_from_fallback_refuses_stale_owner(monkeypatch, fallback_path):
    """Round-31 Codex [P1] #2: when PG mint_guard=True promotion returns
    'blocked' during optional Redis read-through OR in-memory fallback (meaning
    another worker atomically committed a live owner B in core.session_bindings
    between initial PG miss and promotion), resolve_session_identity MUST fail
    closed with resume_failed=True, error='session_resolve_miss',
    reason='pg_lookup_exception' instead of resuming superseded owner A."""
    from src.cache.session_cache import (
        _fallback_cache,
        _observed_pg_rows,
        bind_in_memory_fallback,
        record_observed_pg_binding,
    )
    from src.mcp_handlers.identity import persistence, resolution, shared

    monkeypatch.setenv("REDIS_ENABLED", "1" if fallback_path == "redis_readthrough" else "0")
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_APPLY", raising=False)
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_SHADOW", raising=False)
    monkeypatch.setenv("UNITARES_SESSION_FINGERPRINT_CHECK", "off")
    monkeypatch.setenv("UNITARES_PREFIX_BIND_FINGERPRINT", "off")

    au_a = str(uuid.uuid4())
    sk = f"mcp-promo-blk-{au_a[:12]}"

    fake_db = MagicMock()
    fake_db.get_session_binding = AsyncMock(return_value=None)
    fake_db.get_session = AsyncMock(return_value=None)
    fake_db.upsert_session_binding = AsyncMock(return_value="blocked")

    _fallback_cache.clear()
    _observed_pg_rows.clear()
    try:
        record_observed_pg_binding(sk, au_a, datetime.now(timezone.utc) - timedelta(seconds=30))
        if fallback_path == "memory_fallback":
            bind_in_memory_fallback(sk, au_a, display_agent_id="StaleMemA", pg_write_failed=False)
            fake_redis_cache = None
        else:
            fake_redis_cache = MagicMock()
            fake_redis_cache.get = AsyncMock(
                return_value={"agent_id": au_a, "display_agent_id": "StaleRedisA"}
            )

        with patch.object(resolution, "get_db", return_value=fake_db), \
             patch.object(persistence, "get_db", return_value=fake_db), \
             patch("src.db.get_db", return_value=fake_db), \
             patch.object(resolution, "_get_redis", return_value=fake_redis_cache), \
             patch.object(shared, "_session_identities", {}), \
             patch.object(resolution, "_agent_exists_in_postgres", AsyncMock(return_value=False)), \
             patch.object(resolution, "_substrate_http_reject", AsyncMock(return_value=None)), \
             patch.object(resolution, "_soft_verify_trajectory", AsyncMock(return_value={})), \
             patch("src.cache.session_cache.get_redis", AsyncMock(return_value=None)):
            res = await resolution.resolve_session_identity(sk, resume=True, persist=False)

        assert res.get("resume_failed") is True
        assert res.get("error") == "session_resolve_miss"
        assert res.get("reason") == "pg_lookup_exception"
        assert res.get("agent_uuid") != au_a
        fake_db.upsert_session_binding.assert_awaited_once()
        # Stale non-pg_write_failed fallback and observed PG coordinates cleared!
        assert sk not in _fallback_cache
        assert sk not in _observed_pg_rows
    finally:
        _fallback_cache.clear()
        _observed_pg_rows.clear()


@pytest.mark.asyncio
async def test_path2_core_sessions_promotion_uses_mint_guard_and_refuses_when_blocked(monkeypatch):
    """Round-33 Codex [P1] #2: when PATH 2 (core.sessions fallback) promotes
    owner A after a core.session_bindings miss while concurrent worker 2
    commits live binding B, promotion MUST use mint_guard=True, receive
    'blocked', refuse cleanly (resume_failed=True, reason='pg_lookup_exception'),
    never overwrite B, and never resume superseded A."""
    from types import SimpleNamespace
    from src.cache.session_cache import _fallback_cache, _observed_pg_rows
    from src.mcp_handlers.identity import persistence, resolution, shared

    monkeypatch.setenv("REDIS_ENABLED", "0")
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_APPLY", raising=False)
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_SHADOW", raising=False)
    monkeypatch.setenv("UNITARES_SESSION_FINGERPRINT_CHECK", "off")
    monkeypatch.setenv("UNITARES_PREFIX_BIND_FINGERPRINT", "off")

    au_a = str(uuid.uuid4())
    sk = f"mcp-p2-race-{au_a[:12]}"
    future = datetime.now(timezone.utc) + timedelta(hours=1)
    session_a = SimpleNamespace(
        session_id=sk,
        agent_id=au_a,
        is_active=True,
        expires_at=future,
        client_info={},
    )

    seen_mint_guards: list[bool] = []

    async def _blocked_upsert(_sk, _au, **kwargs):
        seen_mint_guards.append(bool(kwargs.get("mint_guard")))
        return "blocked" if kwargs.get("mint_guard") else "updated"

    fake_db = MagicMock()
    fake_db.get_session_binding = AsyncMock(return_value=None)
    fake_db.get_session = AsyncMock(return_value=session_a)
    fake_db.upsert_session_binding = AsyncMock(side_effect=_blocked_upsert)
    fake_db.update_session_activity = AsyncMock(return_value=True)

    _fallback_cache.clear()
    _observed_pg_rows.clear()
    try:
        with patch.object(resolution, "get_db", return_value=fake_db), \
             patch.object(persistence, "get_db", return_value=fake_db), \
             patch("src.db.get_db", return_value=fake_db), \
             patch.object(shared, "_session_identities", {}), \
             patch.object(resolution, "_agent_exists_in_postgres", AsyncMock(return_value=True)), \
             patch.object(resolution, "_get_agent_label", AsyncMock(return_value="OldA")), \
             patch.object(resolution, "_get_agent_status", AsyncMock(return_value="active")), \
             patch.object(resolution, "_substrate_http_reject", AsyncMock(return_value=None)), \
             patch.object(resolution, "_soft_verify_trajectory", AsyncMock(return_value={})), \
             patch("src.cache.session_cache.get_redis", AsyncMock(return_value=None)):
            res = await resolution.resolve_session_identity(sk, resume=True, persist=False)

        assert seen_mint_guards == [True]
        assert res.get("resume_failed") is True
        assert res.get("error") == "session_resolve_miss"
        assert res.get("reason") == "pg_lookup_exception"
        assert res.get("agent_uuid") != au_a
        fake_db.update_session_activity.assert_not_awaited()
    finally:
        _fallback_cache.clear()
        _observed_pg_rows.clear()


@pytest.mark.asyncio
async def test_apply_disabled_rollback_pg_shadow_blocked_never_vetoes_authoritative_redis(
    monkeypatch,
):
    """Round-34 Claude [P2] #1: in Redis-authoritative rollback mode
    (UNITARES_SESSION_MIRROR_APPLY=0, UNITARES_SESSION_MIRROR_SHADOW=1), a
    stale pre-existing PG shadow row for owner A MUST NOT veto authoritative
    Redis writes for owner B in either `_cache_session(mint_guard=True)` or
    `set_onboard_pin(if_absent=True)`."""
    import fakeredis.aioredis
    from src.cache.session_cache import SessionCache, _fallback_cache, _observed_pg_rows
    from src.mcp_handlers.identity import persistence, session as identity_session, shared

    monkeypatch.setenv("REDIS_ENABLED", "1")
    monkeypatch.setenv("UNITARES_SESSION_MIRROR_APPLY", "0")
    monkeypatch.setenv("UNITARES_SESSION_MIRROR_SHADOW", "1")

    au_b = str(uuid.uuid4())
    sk = f"mcp-rb-shadow-{au_b[:12]}"
    csid = f"agent-{au_b[:12]}"

    fake_redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    session_cache_inst = SessionCache()

    # Fake DB simulates a stale PG shadow row owned by another agent A -> NX returns "blocked".
    fake_db = MagicMock()
    fake_db.upsert_session_binding = AsyncMock(return_value="blocked")
    fake_db.set_onboard_pins_batch = AsyncMock(return_value=set())

    _fallback_cache.clear()
    _observed_pg_rows.clear()
    in_memory: dict = {}
    try:
        # 1. _cache_session(mint_guard=True): PG shadow returns "blocked", Redis is empty ->
        #    MUST proceed to write owner B into authoritative Redis and NOT return "blocked"!
        with patch.object(persistence, "get_db", return_value=fake_db), \
             patch("src.db.get_db", return_value=fake_db), \
             patch.object(persistence, "_get_redis", return_value=session_cache_inst), \
             patch("src.cache.redis_client.get_redis", AsyncMock(return_value=fake_redis)), \
             patch("src.cache.session_cache.get_redis", AsyncMock(return_value=fake_redis)), \
             patch.object(shared, "_session_identities", in_memory):
            outcome = await persistence._cache_session(
                sk,
                au_b,
                display_agent_id="OwnerB",
                mint_guard=True,
            )

        assert outcome != "blocked"
        redis_raw = await fake_redis.get(f"session:{sk}")
        assert redis_raw is not None
        assert au_b in redis_raw
        assert in_memory[sk]["agent_uuid"] == au_b

        # 2. set_onboard_pin(if_absent=True): PG shadow reports fp as pg_nx_blocked,
        #    Redis has no existing pin -> MUST still write owner B's pin into Redis!
        fp = "fp-rb-shadow-1"
        with patch.object(
                 identity_session,
                 "_set_onboard_pins_pg",
                 AsyncMock(return_value=(False, {fp})),
             ), \
             patch("src.cache.redis_client.get_redis", AsyncMock(return_value=fake_redis)):
            pin_ok = await identity_session.set_onboard_pin(
                fp,
                au_b,
                csid,
                if_absent=True,
            )

        assert pin_ok is True
        redis_pin = await fake_redis.get(f"recent_onboard:{fp}")
        assert redis_pin is not None
        assert au_b in redis_pin
        assert csid in redis_pin

        # 3. Conversely, if Redis ALREADY holds owner B's pin, a second caller C
        #    with if_absent=True in APPLY=0 rollback mode MUST NOT overwrite Redis!
        au_c = str(uuid.uuid4())
        csid_c = f"agent-{au_c[:12]}"
        with patch.object(
                 identity_session,
                 "_set_onboard_pins_pg",
                 AsyncMock(return_value=(False, set())),
             ), \
             patch("src.cache.redis_client.get_redis", AsyncMock(return_value=fake_redis)):
            pin_c_ok = await identity_session.set_onboard_pin(
                fp,
                au_c,
                csid_c,
                if_absent=True,
            )
        assert pin_c_ok is False
        redis_pin_after = await fake_redis.get(f"recent_onboard:{fp}")
        assert au_b in redis_pin_after
        assert au_c not in redis_pin_after
    finally:
        _fallback_cache.clear()
        _observed_pg_rows.clear()


@pytest.mark.asyncio
async def test_session_cache_blocks_overwrite_honors_nx_fail_closed_on_pg_error(monkeypatch):
    """Round-35 Claude [P2]: with APPLY=1 and UNITARES_NX_FAIL_CLOSED=1,
    _session_cache_blocks_overwrite() MUST pass raise_on_pg_error=True to
    SessionCache.get() and return True (block overwrite) when PostgreSQL
    lookup fails, instead of treating the PG error as an empty slot."""
    from src.cache.session_cache import SessionCache, _fallback_cache, _observed_pg_rows
    from src.mcp_handlers.identity import persistence

    monkeypatch.delenv("UNITARES_SESSION_MIRROR_APPLY", raising=False)
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_SHADOW", raising=False)
    monkeypatch.setenv("REDIS_ENABLED", "0")

    au_b = str(uuid.uuid4())
    sk = f"mcp-nx-fc-{au_b[:12]}"
    cache = SessionCache()

    fake_db = MagicMock()
    fake_db.get_session_binding = AsyncMock(side_effect=RuntimeError("pg down"))

    _fallback_cache.clear()
    _observed_pg_rows.clear()
    try:
        with patch("src.db.get_db", return_value=fake_db), \
             patch("src.cache.session_cache.get_redis", AsyncMock(return_value=None)):
            # 1. Fail-closed enabled -> PG lookup error MUST block overwrite (True).
            monkeypatch.setenv("UNITARES_NX_FAIL_CLOSED", "1")
            assert await persistence._session_cache_blocks_overwrite(cache, sk, au_b) is True

            # 2. Fail-closed explicitly disabled -> PG lookup error allows (False).
            monkeypatch.setenv("UNITARES_NX_FAIL_CLOSED", "0")
            assert await persistence._session_cache_blocks_overwrite(cache, sk, au_b) is False
    finally:
        _fallback_cache.clear()
        _observed_pg_rows.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize("initial_state", ["observed_a", "cold_unknown"])
@pytest.mark.parametrize("redis_mode", ["off", "redis_bind", "redis_rich"])
async def test_pre_write_snapshot_prevents_concurrent_commit_becoming_cas_baseline(
    monkeypatch, initial_state, redis_mode
):
    """Round-36 Codex [P1]: _cache_session() snapshots prior PG coordinates
    BEFORE awaiting PG. If concurrent writer C commits/observes while rebind B
    awaits PG and B then fails, B MUST retain its pre-write snapshot (A or
    unknown — NEVER C) across both in-memory fallback and optional Redis writes
    so reconciliation never overwrites newer owner C with stale B."""
    import fakeredis.aioredis
    from src.cache.session_cache import (
        SessionCache,
        _fallback_cache,
        _observed_pg_rows,
        reconcile_pg_binding_with_fallback,
        record_observed_pg_binding,
        snapshot_prior_pg_coords,
    )
    from src.mcp_handlers.identity import persistence, shared

    monkeypatch.delenv("UNITARES_SESSION_MIRROR_APPLY", raising=False)
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_SHADOW", raising=False)
    monkeypatch.setenv("REDIS_ENABLED", "0" if redis_mode == "off" else "1")

    au_a = str(uuid.uuid4())
    au_b = str(uuid.uuid4())
    au_c = str(uuid.uuid4())
    t_a = datetime.now(timezone.utc) - timedelta(seconds=60)
    t_c = datetime.now(timezone.utc) - timedelta(seconds=5)
    sk = f"mcp-snap-{initial_state[:4]}-{redis_mode[:4]}-{au_b[:8]}"

    fake_redis = (
        fakeredis.aioredis.FakeRedis(decode_responses=True)
        if redis_mode != "off"
        else None
    )
    session_cache_inst = SessionCache()

    async def _interleaved_failing_upsert(*_args, **_kwargs):
        # Concurrent coroutine commits & observes owner C while B awaits PG!
        record_observed_pg_binding(sk, au_c, t_c)
        raise RuntimeError("transient PG failure for B")

    fake_db = MagicMock()
    fake_db.upsert_session_binding = AsyncMock(side_effect=_interleaved_failing_upsert)

    _fallback_cache.clear()
    _observed_pg_rows.clear()
    in_memory: dict = {}
    try:
        if initial_state == "observed_a":
            record_observed_pg_binding(sk, au_a, t_a)

        with patch.object(persistence, "get_db", return_value=fake_db), \
             patch("src.db.get_db", return_value=fake_db), \
             patch.object(persistence, "_get_redis", return_value=session_cache_inst), \
             patch("src.cache.redis_client.get_redis", AsyncMock(return_value=fake_redis)), \
             patch("src.cache.session_cache.get_redis", AsyncMock(return_value=fake_redis)), \
             patch.object(shared, "_session_identities", in_memory):
            await persistence._cache_session(
                sk,
                au_b,
                display_agent_id="RebindB" if redis_mode == "redis_rich" else None,
                label="RebindB" if redis_mode == "redis_rich" else None,
                mint_guard=False,
            )

        fb = _fallback_cache.get(sk)
        assert fb is not None
        assert fb["agent_id"] == au_b
        assert fb["pg_write_failed"] is True

        pg_row_c = {
            "session_key": sk,
            "agent_uuid": au_c,
            "agent_id": au_c,
            "bound_at": t_c,
        }
        fake_db.upsert_session_binding = AsyncMock(return_value="updated")

        if initial_state == "observed_a":
            assert fb.get("prior_pg_agent_uuid") == au_a
            assert fb.get("prior_pg_agent_uuid") != au_c
            assert snapshot_prior_pg_coords(sk) == (au_a, t_a)
            with patch("src.db.get_db", return_value=fake_db):
                effective, source = await reconcile_pg_binding_with_fallback(sk, pg_row_c)
            assert source == "postgres"
            assert effective["agent_uuid"] == au_c
            assert sk not in _fallback_cache
            fake_db.upsert_session_binding.assert_not_awaited()
        else:
            # Cold process: prior coords MUST stay unknown (NEVER captured C!).
            assert "prior_pg_agent_uuid" not in fb
            assert "prior_pg_bound_at" not in fb
            assert snapshot_prior_pg_coords(sk) == (None, None)
            with patch("src.db.get_db", return_value=fake_db):
                effective, source = await reconcile_pg_binding_with_fallback(sk, pg_row_c)
            assert effective is None
            assert source == "pg_lookup_exception"
            fake_db.upsert_session_binding.assert_not_awaited()
    finally:
        _fallback_cache.clear()
        _observed_pg_rows.clear()
        if fake_redis is not None:
            await fake_redis.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("promote_outcome", ["inserted", "updated"])
async def test_memory_fallback_promotion_clears_in_memory_fallback(monkeypatch, promote_outcome):
    """Round-36 Claude [P3] #1: after PATH 1.5 memory_fallback promotes into
    PostgreSQL ('inserted' or 'updated'), clear_in_memory_fallback(session_key)
    MUST clear the local fallback entry so a later PG unbind by another process
    cannot resurrect stale local state."""
    from src.cache.session_cache import (
        _fallback_cache,
        _observed_pg_rows,
        bind_in_memory_fallback,
        get_in_memory_fallback,
    )
    from src.mcp_handlers.identity import persistence, resolution, shared

    monkeypatch.setenv("REDIS_ENABLED", "0")
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_APPLY", raising=False)
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_SHADOW", raising=False)
    monkeypatch.setenv("UNITARES_SESSION_FINGERPRINT_CHECK", "off")
    monkeypatch.setenv("UNITARES_PREFIX_BIND_FINGERPRINT", "off")

    au_a = str(uuid.uuid4())
    sk = f"mcp-mem-clr-{promote_outcome[:3]}-{au_a[:10]}"

    fake_db = MagicMock()
    fake_db.get_session_binding = AsyncMock(return_value=None)
    fake_db.get_session = AsyncMock(return_value=None)
    fake_db.upsert_session_binding = AsyncMock(return_value=promote_outcome)

    _fallback_cache.clear()
    _observed_pg_rows.clear()
    try:
        bind_in_memory_fallback(sk, au_a, display_agent_id="MemA", pg_write_failed=False)
        assert get_in_memory_fallback(sk) is not None

        with patch.object(resolution, "get_db", return_value=fake_db), \
             patch.object(persistence, "get_db", return_value=fake_db), \
             patch("src.db.get_db", return_value=fake_db), \
             patch.object(resolution, "_get_redis", return_value=None), \
             patch.object(shared, "_session_identities", {}), \
             patch.object(resolution, "_agent_exists_in_postgres", AsyncMock(return_value=False)), \
             patch.object(resolution, "_substrate_http_reject", AsyncMock(return_value=None)), \
             patch.object(resolution, "_soft_verify_trajectory", AsyncMock(return_value={})), \
             patch("src.cache.session_cache.get_redis", AsyncMock(return_value=None)):
            res = await resolution.resolve_session_identity(sk, resume=True, persist=False)

        assert res["agent_uuid"] == au_a
        assert res["source"] == "memory_fallback"
        fake_db.upsert_session_binding.assert_awaited_once()
        assert get_in_memory_fallback(sk) is None
    finally:
        _fallback_cache.clear()
        _observed_pg_rows.clear()


@pytest.mark.asyncio
async def test_live_delete_session_binding_exact_row_cas_and_runtime_state_table():
    """Round-37 Codex [P1] + Claude [P2]: verify live PostgreSQL
    delete_session_binding() exact-row CAS preserves newer replacement bindings
    and migration 091 creates core.runtime_state cleanly."""
    from src.cache.session_cache import (
        clear_observed_pg_binding,
        get_observed_pg_binding,
        record_observed_pg_binding,
    )

    au_a = str(uuid.uuid4())
    au_b = str(uuid.uuid4())
    sk = f"mcp-cas-del-{au_a[:12]}"
    future = datetime.now(timezone.utc) + timedelta(hours=1)
    async with _live_test_db_conn() as conn:
        backend = _DirectSessionBackend(conn)
        # Migration 091 creates core.runtime_state.
        has_rt = await conn.fetchval("SELECT to_regclass('core.runtime_state') IS NOT NULL")
        assert has_rt is True
        try:
            assert await backend.upsert_session_binding(sk, au_a, expires_at=future) == "inserted"
            row_a = await backend.get_session_binding(sk)
            assert row_a is not None
            t_a = row_a["bound_at"]

            # Replace A with B (different agent_uuid and newer bound_at).
            assert await backend.upsert_session_binding(
                sk, au_b, bind_ip_ua="10.0.0.2:b", expires_at=future,
            ) == "updated"
            row_b = await backend.get_session_binding(sk)
            assert row_b is not None and row_b["agent_uuid"] == au_b
            t_b = row_b["bound_at"]
            record_observed_pg_binding(sk, au_b, t_b)

            # Delayed CAS delete targeting superseded (au_a, t_a) MUST return False and preserve B!
            assert await backend.delete_session_binding(
                sk, expected_agent_uuid=au_a, expected_bound_at=t_a,
            ) is False
            still_b = await backend.get_session_binding(sk)
            assert still_b is not None and still_b["agent_uuid"] == au_b
            assert get_observed_pg_binding(sk) == (au_b, t_b)

            # Matching CAS delete targeting (au_b, t_b) removes B cleanly.
            assert await backend.delete_session_binding(
                sk, expected_agent_uuid=au_b, expected_bound_at=t_b,
            ) is True
            assert await backend.get_session_binding(sk) is None
            assert get_observed_pg_binding(sk) is None
        finally:
            clear_observed_pg_binding(sk)
            await conn.execute("DELETE FROM core.session_bindings WHERE session_key = $1", sk)


@pytest.mark.asyncio
async def test_session_cache_get_default_raises_on_pg_error_for_declined_drop_callers(monkeypatch):
    """Round-37 Claude [P3] #1: SessionCache.get() defaults raise_on_pg_error=True
    so callers like handlers.py:3924 (_drop_declined_identity_sessions) hit their
    warning handler on PG outage instead of silently treating PG failure as a miss."""
    from src.cache.session_cache import SessionCache

    monkeypatch.delenv("UNITARES_SESSION_MIRROR_APPLY", raising=False)
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_SHADOW", raising=False)
    monkeypatch.setenv("REDIS_ENABLED", "0")

    fake_db = MagicMock()
    fake_db.get_session_binding = AsyncMock(side_effect=RuntimeError("pg timeout"))
    cache = SessionCache()

    warned = False
    with patch("src.db.get_db", return_value=fake_db), \
         patch("src.cache.session_cache.get_redis", AsyncMock(return_value=None)):
        try:
            await asyncio.wait_for(cache.get("mcp-declined-1"), timeout=1.0)
        except Exception:
            warned = True
    assert warned is True


@pytest.mark.asyncio
async def test_choose_fresh_persist_session_key_fails_closed_on_session_cache_error(monkeypatch):
    """Round-38 Claude [P3] #2: when rc.get(session_key) raises (e.g. PG outage
    or timeout in SessionCache.get()) and db.get_session(session_key) returns
    None, _choose_fresh_persist_session_key MUST fail closed (sk_redis_conflict=True)
    and return own_session_key instead of overwriting a potentially live lazy owner."""
    from src.mcp_handlers.identity import handlers as id_handlers, persistence, shared

    au_new = str(uuid.uuid4())
    foreign_sk = f"mcp-lazy-holder-{uuid.uuid4().hex[:8]}"
    own_sk = shared.make_client_session_id(au_new)

    failing_cache = MagicMock()
    failing_cache.get = AsyncMock(side_effect=RuntimeError("PostgreSQL session binding lookup failed"))

    fake_db = MagicMock()
    fake_db.get_session = AsyncMock(return_value=None)

    with patch.object(persistence, "_get_redis", return_value=failing_cache), \
         patch.object(id_handlers, "get_db", return_value=fake_db), \
         patch.object(shared, "_session_identities", {}):
        chosen = await id_handlers._choose_fresh_persist_session_key(foreign_sk, au_new)

    assert chosen == own_sk
    assert chosen != foreign_sk


@pytest.mark.asyncio
async def test_persisted_force_new_guards_against_live_session_binding_in_pg(monkeypatch):
    """Round-39 Claude [P2]: persisted force_new mint must check
    core.session_bindings (not only core.sessions) and fail closed on lookup
    error so a live lazy binding for agent A on session_key X is never
    overwritten by persisted agent B."""
    from src.mcp_handlers.identity import resolution, shared

    agent_a = str(uuid.uuid4())
    session_key_x = f"mcp-lazy-holder-{uuid.uuid4().hex[:8]}"

    for mode in ("live_conflict", "lookup_error"):
        created_sessions = []
        cached_calls = []

        fake_identity = MagicMock()
        fake_identity.identity_id = 42

        fake_db = MagicMock()
        fake_db.init = AsyncMock(return_value=None)
        fake_db.upsert_agent = AsyncMock(return_value=None)
        fake_db.upsert_identity = AsyncMock(return_value=None)
        fake_db.get_session = AsyncMock(return_value=None)
        if mode == "live_conflict":
            fake_db.get_session_binding = AsyncMock(
                return_value={"session_key": session_key_x, "agent_uuid": agent_a}
            )
        else:
            fake_db.get_session_binding = AsyncMock(
                side_effect=RuntimeError("PG binding lookup unavailable")
            )
        fake_db.get_identity = AsyncMock(return_value=fake_identity)

        async def _create_session(**kwargs):
            created_sessions.append(kwargs)

        fake_db.create_session = AsyncMock(side_effect=_create_session)

        async def _fake_cache_session(sk, au, **kwargs):
            cached_calls.append((sk, au, kwargs))
            return "inserted"

        monkeypatch.setenv("UNITARES_SESSION_MIRROR_APPLY", "1")
        with patch.object(resolution, "get_db", return_value=fake_db), \
             patch.object(resolution, "_cache_session", side_effect=_fake_cache_session), \
             patch.object(shared, "_session_identities", {}):
            res = await resolution.resolve_session_identity(
                session_key_x,
                persist=True,
                force_new=True,
            )

        assert res["created"] is True
        assert res["persisted"] is True
        assert res["agent_uuid"] != agent_a
        # Neither core.sessions nor _cache_session may clobber session_key_x owned by A.
        assert all(c["session_id"] != session_key_x for c in created_sessions)
        assert all(sk != session_key_x for sk, _, _ in cached_calls)


@pytest.mark.asyncio
async def test_persisted_mint_blocked_cache_falls_back_to_own_session_key(monkeypatch):
    """Round-39 Claude [P2]: if a concurrent bind races with persisted mint so
    _cache_session(session_key, B, mint_guard=True) returns 'blocked',
    resolve_session_identity falls back to binding make_client_session_id(B)
    (both create_session and _cache_session) so B is never left unbound."""
    from src.mcp_handlers.identity import resolution, shared

    session_key_x = f"mcp-race-holder-{uuid.uuid4().hex[:8]}"
    created_sessions = []
    cached_calls = []

    fake_identity = MagicMock()
    fake_identity.identity_id = 99

    fake_db = MagicMock()
    fake_db.init = AsyncMock(return_value=None)
    fake_db.upsert_agent = AsyncMock(return_value=None)
    fake_db.upsert_identity = AsyncMock(return_value=None)
    fake_db.get_session = AsyncMock(return_value=None)
    fake_db.get_session_binding = AsyncMock(return_value=None)
    fake_db.get_identity = AsyncMock(return_value=fake_identity)

    async def _create_session(**kwargs):
        created_sessions.append(kwargs)

    fake_db.create_session = AsyncMock(side_effect=_create_session)

    async def _fake_cache_session(sk, au, **kwargs):
        cached_calls.append((sk, au, kwargs))
        if sk == session_key_x:
            return "blocked"
        return "inserted"

    monkeypatch.setenv("UNITARES_SESSION_MIRROR_APPLY", "1")
    with patch.object(resolution, "get_db", return_value=fake_db), \
         patch.object(resolution, "_cache_session", side_effect=_fake_cache_session), \
         patch.object(shared, "_session_identities", {}):
        res = await resolution.resolve_session_identity(
            session_key_x,
            persist=True,
            force_new=True,
        )

    assert res["created"] is True
    assert res["persisted"] is True
    own_key = shared.make_client_session_id(res["agent_uuid"])
    assert own_key != session_key_x
    # First attempt on session_key_x was blocked; fallback bound own_key in both PG and cache!
    assert [sk for sk, _, _ in cached_calls] == [session_key_x, own_key]
    assert [c["session_id"] for c in created_sessions] == [session_key_x, own_key]


@pytest.mark.asyncio
async def test_live_pg_cas_heal_does_not_resurrect_deleted_binding():
    """Round-40 Codex [P1]: upsert_session_binding() with CAS coordinates MUST
    execute a conditional UPDATE (never INSERT ... ON CONFLICT) so deleting row
    A between read and heal matches 0 rows, returns None without recreating the
    binding, and reconcile_pg_binding_with_fallback returns (None, 'miss') while
    clearing the fallback. Also verifies CAS UPDATE succeeds when row A still
    exists."""
    from datetime import datetime, timedelta, timezone
    from src.cache.session_cache import (
        _fallback_cache,
        _observed_pg_rows,
        bind_in_memory_fallback,
        reconcile_pg_binding_with_fallback,
    )

    sk_del = f"mcp-cas-del-{uuid.uuid4().hex[:8]}"
    sk_ok = f"mcp-cas-ok-{uuid.uuid4().hex[:8]}"
    au_a = str(uuid.uuid4())
    au_b = str(uuid.uuid4())
    exp = datetime.now(timezone.utc) + timedelta(hours=1)

    async with _live_test_db_conn() as conn:
        backend = _DirectSessionBackend(conn)
        _fallback_cache.clear()
        _observed_pg_rows.clear()
        try:
            # 1. Row A inserted, then deleted before CAS heal -> MUST NOT resurrect!
            assert await backend.upsert_session_binding(
                sk_del, au_a, expires_at=exp,
            ) == "inserted"
            pg_row_a = await backend.get_session_binding(sk_del)
            assert pg_row_a is not None
            t_a = pg_row_a["bound_at"]

            # Delete row A concurrently (e.g. another worker unbound sk_del).
            assert await backend.delete_session_binding(sk_del) is True
            assert await backend.get_session_binding(sk_del) is None

            # Direct CAS upsert against deleted row -> None, row stays absent!
            cas_res = await backend.upsert_session_binding(
                sk_del,
                au_b,
                expires_at=exp,
                expected_agent_uuid=au_a,
                expected_bound_at=t_a,
            )
            assert cas_res is None
            assert await backend.get_session_binding(sk_del) is None

            # Full reconcile_pg_binding_with_fallback with stale read pg_row_a -> (None, "miss") + clears fallback!
            bind_in_memory_fallback(
                sk_del,
                au_b,
                pg_write_failed=True,
                prior_pg_snapshot=(au_a, t_a),
            )
            with patch("src.db.get_db", return_value=backend):
                effective, source = await reconcile_pg_binding_with_fallback(sk_del, pg_row_a)
            assert effective is None
            assert source == "miss"
            assert sk_del not in _fallback_cache
            assert await backend.get_session_binding(sk_del) is None

            # 2. Row A still live with matching (au_a, t_a) -> CAS UPDATE succeeds (A -> B)!
            assert await backend.upsert_session_binding(
                sk_ok, au_a, expires_at=exp,
            ) == "inserted"
            pg_ok_a = await backend.get_session_binding(sk_ok)
            assert pg_ok_a is not None
            cas_ok = await backend.upsert_session_binding(
                sk_ok,
                au_b,
                expires_at=exp,
                expected_agent_uuid=au_a,
                expected_bound_at=pg_ok_a["bound_at"],
            )
            assert cas_ok == "updated"
            pg_ok_b = await backend.get_session_binding(sk_ok)
            assert pg_ok_b is not None
            assert pg_ok_b["agent_uuid"] == au_b
        finally:
            _fallback_cache.clear()
            _observed_pg_rows.clear()
            await conn.execute(
                "DELETE FROM core.session_bindings WHERE session_key = ANY($1::text[])",
                [sk_del, sk_ok],
            )


@pytest.mark.asyncio
async def test_unknown_prior_failed_rebind_fails_closed_once_then_resolves_pg():
    """Round-40 Claude [P2] #1: on a cold process with pg_write_failed=True and
    unknown prior PG coordinates, Read 1 fails closed ('pg_lookup_exception')
    without overwriting PG AND evicts the un-healable fallback while recording
    PG's live owner, so Read 2 cleanly resolves PG instead of locking out for 24h."""
    from datetime import datetime, timezone
    from src.cache.session_cache import (
        _fallback_cache,
        _observed_pg_rows,
        bind_in_memory_fallback,
        get_observed_pg_binding,
        reconcile_pg_binding_with_fallback,
    )

    sk = f"mcp-cold-rebind-{uuid.uuid4().hex[:8]}"
    au_b = str(uuid.uuid4())
    au_c = str(uuid.uuid4())
    t_c = datetime(2026, 12, 29, 6, 5, 0, tzinfo=timezone.utc)
    pg_row_c = {"session_key": sk, "agent_uuid": au_c, "bound_at": t_c}

    _fallback_cache.clear()
    _observed_pg_rows.clear()
    try:
        bind_in_memory_fallback(
            sk, au_b, pg_write_failed=True, prior_pg_snapshot=(None, None),
        )
        fake_db = MagicMock()
        fake_db.upsert_session_binding = AsyncMock(return_value="updated")

        with patch("src.db.get_db", return_value=fake_db):
            # Read 1: fails closed without overwriting PG, clears fallback, records C!
            eff1, src1 = await reconcile_pg_binding_with_fallback(sk, pg_row_c)
            assert eff1 is None
            assert src1 == "pg_lookup_exception"
            fake_db.upsert_session_binding.assert_not_awaited()
            assert sk not in _fallback_cache
            assert get_observed_pg_binding(sk) == (au_c, t_c)

            # Read 2 (retry): cleanly resolves PG's live owner C!
            eff2, src2 = await reconcile_pg_binding_with_fallback(sk, pg_row_c)
            assert eff2 == pg_row_c
            assert src2 == "postgres"
            fake_db.upsert_session_binding.assert_not_awaited()
    finally:
        _fallback_cache.clear()
        _observed_pg_rows.clear()


@pytest.mark.asyncio
async def test_live_pg_unbind_tombstone_prevents_redis_resurrection_and_allows_rebind(monkeypatch):
    """Round-41 Codex [P1] (live PostgreSQL): when optional Redis is enabled,
    SessionCache.unbind() writes a TTL-bounded NIL-UUID tombstone in
    core.session_bindings so a failed Redis delete cannot resurrect the unbound
    session via SessionCache.get() or resolution.py once Redis recovers;
    stale Redis keys are lazily scrubbed on read, fresh mint_guard=True binds
    cleanly reclaim the slot, and a delayed CAS unbind cannot clobber a
    replacement binding."""
    import json
    from datetime import datetime, timedelta, timezone
    from src.cache.session_cache import (
        SESSION_PREFIX,
        SessionCache,
        _fallback_cache,
        _observed_pg_rows,
    )
    from src.db.mixins.session import SESSION_UNBOUND_TOMBSTONE_UUID
    from src.mcp_handlers.identity import resolution, shared

    sk = f"mcp-tomb-{uuid.uuid4().hex[:8]}"
    au_a = str(uuid.uuid4())
    au_c = str(uuid.uuid4())
    exp = datetime.now(timezone.utc) + timedelta(hours=1)

    redis_store: dict[str, str] = {}
    fail_delete = {"v": True}

    class _FakeRedis:
        async def get(self, key):
            return redis_store.get(key)

        async def delete(self, key):
            if fail_delete["v"]:
                raise ConnectionError("redis unreachable during unbind")
            return 1 if redis_store.pop(key, None) is not None else 0

    fake_redis = _FakeRedis()
    monkeypatch.setenv("REDIS_ENABLED", "1")
    monkeypatch.setenv("UNITARES_SESSION_MIRROR_APPLY", "1")
    monkeypatch.setenv("UNITARES_SESSION_MIRROR_SHADOW", "1")

    async with _live_test_db_conn() as conn:
        backend = _DirectSessionBackend(conn)
        _fallback_cache.clear()
        _observed_pg_rows.clear()
        try:
            # 1. Bind A in both PG and Redis.
            assert await backend.upsert_session_binding(sk, au_a, expires_at=exp) == "inserted"
            row_a = await backend.get_session_binding(sk)
            assert row_a is not None
            t_a = row_a["bound_at"]
            redis_store[f"{SESSION_PREFIX}{sk}"] = json.dumps({
                "agent_id": au_a,
                "bound_at": t_a.isoformat(),
                "api_key_hash": "",
                "bind_count": 1,
            })

            # 2. Unbind while Redis delete FAILS -> PG writes NIL-UUID tombstone!
            with patch("src.db.get_db", return_value=backend), \
                 patch("src.cache.session_cache.get_redis", AsyncMock(return_value=fake_redis)):
                removed = await SessionCache().unbind(sk)
            assert removed is True
            assert f"{SESSION_PREFIX}{sk}" in redis_store  # Redis delete failed!
            # Default get_session_binding hides tombstone; include_tombstone=True surfaces it.
            assert await backend.get_session_binding(sk) is None
            tomb = await backend.get_session_binding(sk, include_tombstone=True)
            assert tomb is not None
            assert tomb["tombstone"] is True
            assert tomb["agent_uuid"] == SESSION_UNBOUND_TOMBSTONE_UUID

            # 3. Redis recovers with stale key intact -> SessionCache.get() MUST NOT resurrect and scrubs Redis!
            fail_delete["v"] = False
            with patch("src.db.get_db", return_value=backend), \
                 patch("src.cache.session_cache.get_redis", AsyncMock(return_value=fake_redis)):
                assert await SessionCache().get(sk) is None
            assert f"{SESSION_PREFIX}{sk}" not in redis_store
            assert await backend.get_session_binding(sk) is None

            # 4. Re-seed stale Redis key -> resolution.py MUST NOT resurrect and scrubs Redis!
            redis_store[f"{SESSION_PREFIX}{sk}"] = json.dumps({
                "agent_id": au_a,
                "bound_at": t_a.isoformat(),
            })
            with patch.object(resolution, "get_db", return_value=backend), \
                 patch("src.db.get_db", return_value=backend), \
                 patch("src.cache.session_cache.get_redis", AsyncMock(return_value=fake_redis)), \
                 patch.object(resolution, "_get_redis", return_value=SessionCache()), \
                 patch.object(shared, "_session_identities", {}):
                res = await resolution.resolve_session_identity(sk, resume=True, persist=False)
            assert res.get("resume_failed") is True
            assert res.get("error") == "session_resolve_miss"
            assert res.get("reason") != "pg_lookup_exception"
            assert f"{SESSION_PREFIX}{sk}" not in redis_store
            assert await backend.get_session_binding(sk) is None

            # 5. Fresh mint_guard=True bind for C cleanly reclaims tombstoned slot!
            assert await backend.upsert_session_binding(
                sk, au_c, expires_at=exp, mint_guard=True,
            ) == "updated"
            row_c = await backend.get_session_binding(sk)
            assert row_c is not None
            assert row_c["agent_uuid"] == au_c

            # 6. Delayed CAS unbind targeting old (au_a, t_a) MUST NOT clobber replacement C!
            assert await backend.delete_session_binding(
                sk,
                expected_agent_uuid=au_a,
                expected_bound_at=t_a,
                tombstone_ttl_seconds=3600,
            ) is False
            row_c_after = await backend.get_session_binding(sk)
            assert row_c_after is not None
            assert row_c_after["agent_uuid"] == au_c
        finally:
            _fallback_cache.clear()
            _observed_pg_rows.clear()
            await conn.execute(
                "DELETE FROM core.session_bindings WHERE session_key = $1", sk,
            )


@pytest.mark.asyncio
async def test_pg_primary_redis_readthrough_outranks_stale_core_sessions_and_uses_get_redis_only(monkeypatch):
    """Round-41 Claude [P2] + [P3] #1: under APPLY=1 with optional Redis
    enabled, on a clean non-tombstoned core.session_bindings miss:
    1. Transitional Redis read-through runs BEFORE core.sessions (PATH 2) so a
       live Redis-only rebind K->B outranks a stale core.sessions row K->A
       instead of looping on mint_guard 'blocked'.
    2. Redis read-through calls SessionCache.get_redis_only() (NOT .get()),
       issuing zero redundant second PostgreSQL reads."""
    import json
    from types import SimpleNamespace
    from src.cache.session_cache import SESSION_PREFIX, SessionCache
    from src.mcp_handlers.identity import resolution, shared

    sk = f"mcp-rebind-rt-{uuid.uuid4().hex[:8]}"
    au_a = str(uuid.uuid4())
    au_b = str(uuid.uuid4())

    get_binding_calls = 0
    promoted_calls: list[tuple[str, str]] = []

    async def _fake_get_session_binding(session_key, *, include_tombstone=False):
        nonlocal get_binding_calls
        get_binding_calls += 1
        return None

    stale_core_session = SimpleNamespace(
        session_id=sk,
        agent_id=au_a,
        is_active=True,
        expires_at=None,
        client_info={},
    )

    fake_db = MagicMock()
    fake_db.init = AsyncMock(return_value=None)
    fake_db.get_session_binding = _fake_get_session_binding
    fake_db.get_session = AsyncMock(return_value=stale_core_session)

    raw_redis = MagicMock()
    raw_redis.get = AsyncMock(
        return_value=json.dumps({
            "agent_id": au_b,
            "display_agent_id": "AgentB",
            "label": "LiveRedisB",
        })
    )

    async def _fake_shadow_mirror(session_key, agent_uuid, **kwargs):
        promoted_calls.append((session_key, agent_uuid))
        return "inserted"

    monkeypatch.setenv("REDIS_ENABLED", "1")
    monkeypatch.setenv("UNITARES_SESSION_MIRROR_APPLY", "1")

    real_sc = SessionCache()
    with patch.object(resolution, "get_db", return_value=fake_db), \
         patch("src.db.get_db", return_value=fake_db), \
         patch("src.cache.session_cache.get_redis", AsyncMock(return_value=raw_redis)), \
         patch.object(resolution, "_get_redis", return_value=real_sc), \
         patch.object(resolution, "_shadow_mirror_session_binding", side_effect=_fake_shadow_mirror), \
         patch.object(resolution, "_agent_exists_in_postgres", AsyncMock(return_value=True)), \
         patch.object(resolution, "_get_agent_label", AsyncMock(return_value="LiveRedisB")), \
         patch.object(resolution, "_get_agent_status", AsyncMock(return_value="active")), \
         patch.object(resolution, "_substrate_http_reject", AsyncMock(return_value=None)), \
         patch.object(resolution, "_soft_verify_trajectory", AsyncMock(return_value={})), \
         patch.object(resolution, "_refresh_session_ttl", AsyncMock(return_value=None)), \
         patch.object(shared, "_session_identities", {}):
        res = await resolution.resolve_session_identity(sk, resume=True, persist=False)

    assert res["agent_uuid"] == au_b
    assert res["source"] == "redis"
    assert promoted_calls == [(sk, au_b)]
    # Exactly ONE PG binding lookup (no redundant second PG read via SessionCache.get!)
    assert get_binding_calls == 1
    # Stale core.sessions K->A was never even queried because live Redis K->B won!
    fake_db.get_session.assert_not_awaited()
    raw_redis.get.assert_awaited_once_with(f"{SESSION_PREFIX}{sk}")


@pytest.mark.asyncio
async def test_live_pg_fallback_promotion_respects_tombstone_while_fresh_mint_reclaims(monkeypatch):
    """Round-43 Codex [P1] (live PostgreSQL):
    1. When a live unbind tombstone occupies core.session_bindings, fallback
       promotion (upsert_session_binding with mint_guard=True,
       respect_tombstone=True) returns 'blocked' and does NOT overwrite the
       tombstone.
    2. End-to-end: if another worker commits a tombstone between initial PG
       miss and Redis read-through / core.sessions PATH 2 promotion,
       resolve_session_identity returns resume_failed=True + pg_lookup_exception
       without resurrecting the stale binding.
    3. Fresh mint (respect_tombstone=False) still reclaims the tombstoned slot."""
    import json
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    from src.cache.session_cache import SessionCache, _fallback_cache, _observed_pg_rows
    from src.db.mixins.session import SESSION_UNBOUND_TOMBSTONE_UUID
    from src.mcp_handlers.identity import persistence, resolution, shared

    sk = f"mcp-promo-tomb-{uuid.uuid4().hex[:8]}"
    au_a = str(uuid.uuid4())
    au_fresh = str(uuid.uuid4())
    exp = datetime.now(timezone.utc) + timedelta(hours=1)

    monkeypatch.setenv("UNITARES_SESSION_MIRROR_APPLY", "1")
    monkeypatch.setenv("UNITARES_SESSION_MIRROR_SHADOW", "1")
    monkeypatch.setenv("UNITARES_SESSION_FINGERPRINT_CHECK", "off")
    monkeypatch.setenv("UNITARES_PREFIX_BIND_FINGERPRINT", "off")

    async with _live_test_db_conn() as conn:
        backend = _DirectSessionBackend(conn)
        _fallback_cache.clear()
        _observed_pg_rows.clear()
        try:
            # 1. Write live tombstone directly.
            assert await backend.delete_session_binding(sk, tombstone_ttl_seconds=3600) is True
            tomb = await backend.get_session_binding(sk, include_tombstone=True)
            assert tomb is not None and tomb["tombstone"] is True

            # Fallback promotion (respect_tombstone=True) MUST be blocked!
            assert await backend.upsert_session_binding(
                sk, au_a, expires_at=exp, mint_guard=True, respect_tombstone=True,
            ) == "blocked"
            assert await backend.get_session_binding(sk) is None

            # 2a. End-to-end Redis read-through race: initial PG read misses,
            #     then live tombstone is in PG when promotion runs -> blocked!
            monkeypatch.setenv("REDIS_ENABLED", "1")
            raw_redis = MagicMock()
            raw_redis.get = AsyncMock(
                return_value=json.dumps({"agent_id": au_a, "display_agent_id": "StaleA"})
            )
            race_db = MagicMock()
            race_db.init = AsyncMock(return_value=None)
            race_db.get_session_binding = AsyncMock(return_value=None)
            race_db.get_session = AsyncMock(return_value=None)
            race_db.upsert_session_binding = backend.upsert_session_binding

            with patch.object(resolution, "get_db", return_value=race_db), \
                 patch.object(persistence, "get_db", return_value=race_db), \
                 patch("src.db.get_db", return_value=race_db), \
                 patch("src.cache.session_cache.get_redis", AsyncMock(return_value=raw_redis)), \
                 patch.object(resolution, "_get_redis", return_value=SessionCache()), \
                 patch.object(resolution, "_agent_exists_in_postgres", AsyncMock(return_value=False)), \
                 patch.object(resolution, "_substrate_http_reject", AsyncMock(return_value=None)), \
                 patch.object(resolution, "_soft_verify_trajectory", AsyncMock(return_value={})), \
                 patch.object(shared, "_session_identities", {}):
                res_rt = await resolution.resolve_session_identity(sk, resume=True, persist=False)
            assert res_rt.get("resume_failed") is True
            assert res_rt.get("reason") == "pg_lookup_exception"
            assert await backend.get_session_binding(sk) is None

            # 2b. End-to-end core.sessions PATH 2 race -> also blocked by tombstone!
            monkeypatch.setenv("REDIS_ENABLED", "0")
            stale_sess = SimpleNamespace(
                session_id=sk, agent_id=au_a, is_active=True, expires_at=exp, client_info={},
            )
            race_db.get_session = AsyncMock(return_value=stale_sess)
            with patch.object(resolution, "get_db", return_value=race_db), \
                 patch.object(persistence, "get_db", return_value=race_db), \
                 patch("src.db.get_db", return_value=race_db), \
                 patch.object(resolution, "_get_agent_label", AsyncMock(return_value="StaleA")), \
                 patch.object(resolution, "_get_agent_status", AsyncMock(return_value="active")), \
                 patch.object(resolution, "_substrate_http_reject", AsyncMock(return_value=None)), \
                 patch.object(resolution, "_soft_verify_trajectory", AsyncMock(return_value={})), \
                 patch.object(shared, "_session_identities", {}):
                res_p2 = await resolution.resolve_session_identity(sk, resume=True, persist=False)
            assert res_p2.get("resume_failed") is True
            assert res_p2.get("reason") == "pg_lookup_exception"
            assert await backend.get_session_binding(sk) is None
            tomb_still = await backend.get_session_binding(sk, include_tombstone=True)
            assert tomb_still is not None and tomb_still["agent_uuid"] == SESSION_UNBOUND_TOMBSTONE_UUID

            # 3. Fresh mint (default respect_tombstone=False) cleanly reclaims slot!
            assert await backend.upsert_session_binding(
                sk, au_fresh, expires_at=exp, mint_guard=True,
            ) == "updated"
            fresh_row = await backend.get_session_binding(sk)
            assert fresh_row is not None and fresh_row["agent_uuid"] == au_fresh
        finally:
            _fallback_cache.clear()
            _observed_pg_rows.clear()
            await conn.execute("DELETE FROM core.session_bindings WHERE session_key = $1", sk)


@pytest.mark.asyncio
async def test_memory_fallback_recovers_when_optional_redis_configured_but_unavailable(monkeypatch):
    """Round-43 Codex [P2]: when optional Redis is configured (REDIS_ENABLED=1)
    but currently unavailable (get_redis() returns None -> get_redis_only()
    returns None), a saved in-memory fallback binding recovers cleanly after a
    clean PG miss and self-heals into core.session_bindings."""
    from src.cache.session_cache import (
        SessionCache,
        _fallback_cache,
        _observed_pg_rows,
        bind_in_memory_fallback,
    )
    from src.mcp_handlers.identity import persistence, resolution, shared

    sk = f"mcp-mem-redis-down-{uuid.uuid4().hex[:8]}"
    au_b = str(uuid.uuid4())
    promoted = []

    async def _fake_upsert(session_key, agent_uuid, **kwargs):
        promoted.append((session_key, agent_uuid, kwargs.get("respect_tombstone")))
        return "inserted"

    fake_db = MagicMock()
    fake_db.init = AsyncMock(return_value=None)
    fake_db.get_session_binding = AsyncMock(return_value=None)
    fake_db.get_session = AsyncMock(return_value=None)
    fake_db.upsert_session_binding = _fake_upsert

    monkeypatch.setenv("REDIS_ENABLED", "1")
    monkeypatch.setenv("UNITARES_SESSION_MIRROR_APPLY", "1")
    monkeypatch.setenv("UNITARES_SESSION_MIRROR_SHADOW", "1")
    monkeypatch.setenv("UNITARES_SESSION_FINGERPRINT_CHECK", "off")
    monkeypatch.setenv("UNITARES_PREFIX_BIND_FINGERPRINT", "off")

    _fallback_cache.clear()
    _observed_pg_rows.clear()
    try:
        bind_in_memory_fallback(sk, au_b, display_agent_id="FallbackB", pg_write_failed=True)
        with patch.object(resolution, "get_db", return_value=fake_db), \
             patch.object(persistence, "get_db", return_value=fake_db), \
             patch("src.db.get_db", return_value=fake_db), \
             patch("src.cache.session_cache.get_redis", AsyncMock(return_value=None)), \
             patch.object(resolution, "_get_redis", return_value=SessionCache()), \
             patch.object(resolution, "_agent_exists_in_postgres", AsyncMock(return_value=False)), \
             patch.object(resolution, "_substrate_http_reject", AsyncMock(return_value=None)), \
             patch.object(resolution, "_soft_verify_trajectory", AsyncMock(return_value={})), \
             patch.object(resolution, "_refresh_session_ttl", AsyncMock(return_value=None)), \
             patch.object(shared, "_session_identities", {}):
            res = await resolution.resolve_session_identity(sk, resume=True, persist=False)

        assert res["agent_uuid"] == au_b
        assert res["source"] == "memory_fallback"
        assert promoted == [(sk, au_b, True)]
        assert sk not in _fallback_cache
    finally:
        _fallback_cache.clear()
        _observed_pg_rows.clear()


@pytest.mark.asyncio
async def test_live_pg_deferred_renewal_path15_fenced_against_concurrent_rebind_and_unbind(monkeypatch):
    """Codex [P1] (ee47c7bca, live PostgreSQL):
    When resolve_session_identity(..., refresh_activity=False) resolves owner A
    from core.session_bindings (PATH 1.5), deferred refresh_resolved_session_activity:
      1. slides expires_at forward when A still owns the binding;
      2. does NOT overwrite owner B or extend B's TTL if another worker rebound;
      3. does NOT resurrect A over an unbind tombstone (Redis ON);
      4. does NOT resurrect A over a hard-deleted binding (Redis OFF)."""
    from datetime import datetime, timedelta, timezone
    from src.cache.session_cache import _fallback_cache, _observed_pg_rows
    from src.db.mixins.session import SESSION_UNBOUND_TOMBSTONE_UUID
    from src.mcp_handlers.identity import persistence, resolution, shared

    sk = f"mcp-def-p15-{uuid.uuid4().hex[:8]}"
    au_a = str(uuid.uuid4())
    au_b = str(uuid.uuid4())
    short_exp = datetime.now(timezone.utc) + timedelta(minutes=5)

    monkeypatch.setenv("REDIS_ENABLED", "0")
    monkeypatch.setenv("UNITARES_SESSION_MIRROR_APPLY", "1")
    monkeypatch.setenv("UNITARES_SESSION_MIRROR_SHADOW", "1")
    monkeypatch.setenv("UNITARES_SESSION_FINGERPRINT_CHECK", "off")
    monkeypatch.setenv("UNITARES_PREFIX_BIND_FINGERPRINT", "off")

    async with _live_test_db_conn() as conn:
        backend = _DirectSessionBackend(conn)
        _fallback_cache.clear()
        _observed_pg_rows.clear()
        try:
            async def _resolve_deferred():
                with patch.object(resolution, "get_db", return_value=backend), \
                     patch.object(persistence, "get_db", return_value=backend), \
                     patch("src.db.get_db", return_value=backend), \
                     patch.object(resolution, "_agent_exists_in_postgres", AsyncMock(return_value=False)), \
                     patch.object(resolution, "_substrate_http_reject", AsyncMock(return_value=None)), \
                     patch.object(resolution, "_soft_verify_trajectory", AsyncMock(return_value={})), \
                     patch.object(shared, "_session_identities", {}):
                    return await resolution.resolve_session_identity(
                        sk, resume=True, persist=False, refresh_activity=False,
                    )

            # 1. Normal deferred renewal when A still owns the row -> slides TTL forward
            assert await backend.upsert_session_binding(
                sk, au_a, display_agent_id="OwnerA", expires_at=short_exp,
            ) == "inserted"
            before_row = await backend.get_session_binding(sk)
            res = await _resolve_deferred()
            assert res["agent_uuid"] == au_a and res["source"] == "postgres"
            with patch.object(resolution, "get_db", return_value=backend), \
                 patch.object(persistence, "get_db", return_value=backend), \
                 patch("src.db.get_db", return_value=backend), \
                 patch.object(shared, "_session_identities", {}):
                await resolution.refresh_resolved_session_activity(
                    sk, agent_uuid=au_a, display_agent_id="OwnerA", from_postgres=True,
                )
            after_row = await backend.get_session_binding(sk)
            assert after_row is not None and after_row["agent_uuid"] == au_a
            assert after_row["expires_at"] > before_row["expires_at"]

            # 2. Concurrent rebind to B before admission -> B stays intact & TTL untouched
            await backend.upsert_session_binding(
                sk, au_a, display_agent_id="OwnerA", expires_at=short_exp,
            )
            res = await _resolve_deferred()
            assert res["agent_uuid"] == au_a
            b_exp = datetime.now(timezone.utc) + timedelta(minutes=10)
            await backend.upsert_session_binding(
                sk, au_b, display_agent_id="OwnerB", expires_at=b_exp,
            )
            b_before = await backend.get_session_binding(sk)
            with patch.object(resolution, "get_db", return_value=backend), \
                 patch.object(persistence, "get_db", return_value=backend), \
                 patch("src.db.get_db", return_value=backend), \
                 patch.object(shared, "_session_identities", {}):
                await resolution.refresh_resolved_session_activity(
                    sk, agent_uuid=au_a, display_agent_id="OwnerA", from_postgres=True,
                )
            b_after = await backend.get_session_binding(sk)
            assert b_after is not None and b_after["agent_uuid"] == au_b
            assert b_after["expires_at"] == b_before["expires_at"]

            # 3. Concurrent tombstone unbind before admission -> tombstone stays intact
            await backend.upsert_session_binding(
                sk, au_a, display_agent_id="OwnerA", expires_at=short_exp,
            )
            res = await _resolve_deferred()
            assert res["agent_uuid"] == au_a
            assert await backend.delete_session_binding(sk, tombstone_ttl_seconds=3600) is True
            with patch.object(resolution, "get_db", return_value=backend), \
                 patch.object(persistence, "get_db", return_value=backend), \
                 patch("src.db.get_db", return_value=backend), \
                 patch.object(shared, "_session_identities", {}):
                await resolution.refresh_resolved_session_activity(
                    sk, agent_uuid=au_a, display_agent_id="OwnerA", from_postgres=True,
                )
            tomb = await backend.get_session_binding(sk, include_tombstone=True)
            assert tomb is not None and tomb["agent_uuid"] == SESSION_UNBOUND_TOMBSTONE_UUID
            assert await backend.get_session_binding(sk) is None

            # 4. Concurrent hard-delete unbind (Redis OFF) -> row stays deleted, never resurrected
            await backend.upsert_session_binding(
                sk, au_a, display_agent_id="OwnerA", expires_at=short_exp,
            )
            res = await _resolve_deferred()
            assert res["agent_uuid"] == au_a
            assert await backend.delete_session_binding(sk) is True
            with patch.object(resolution, "get_db", return_value=backend), \
                 patch.object(persistence, "get_db", return_value=backend), \
                 patch("src.db.get_db", return_value=backend), \
                 patch.object(shared, "_session_identities", {}):
                await resolution.refresh_resolved_session_activity(
                    sk, agent_uuid=au_a, display_agent_id="OwnerA", from_postgres=True,
                )
            assert await backend.get_session_binding(sk, include_tombstone=True) is None
        finally:
            _fallback_cache.clear()
            _observed_pg_rows.clear()
            await conn.execute("DELETE FROM core.session_bindings WHERE session_key = $1", sk)


@pytest.mark.asyncio
async def test_live_pg_deferred_renewal_path2_core_sessions_preserves_guarded_promotion(monkeypatch):
    """Codex [P1] (ee47c7bca, live PostgreSQL):
    When resolve_session_identity(..., refresh_activity=False) resolves owner A
    from PATH 2 (core.sessions), deferred refresh_resolved_session_activity
    preserves mint_guard=True, respect_tombstone=True:
      1. blocked by concurrent owner B (does not overwrite B or call update_session_activity);
      2. blocked by concurrent unbind tombstone (does not resurrect A or call update_session_activity);
      3. promotes A into core.session_bindings and updates session activity when slot is clean."""
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    from src.cache.session_cache import _fallback_cache, _observed_pg_rows
    from src.db.mixins.session import SESSION_UNBOUND_TOMBSTONE_UUID
    from src.mcp_handlers.identity import persistence, resolution, shared

    sk = f"mcp-def-p2-{uuid.uuid4().hex[:8]}"
    au_a = str(uuid.uuid4())
    au_b = str(uuid.uuid4())
    exp = datetime.now(timezone.utc) + timedelta(hours=1)

    monkeypatch.setenv("REDIS_ENABLED", "0")
    monkeypatch.setenv("UNITARES_SESSION_MIRROR_APPLY", "1")
    monkeypatch.setenv("UNITARES_SESSION_MIRROR_SHADOW", "1")
    monkeypatch.setenv("UNITARES_SESSION_FINGERPRINT_CHECK", "off")
    monkeypatch.setenv("UNITARES_PREFIX_BIND_FINGERPRINT", "off")

    async with _live_test_db_conn() as conn:
        backend = _DirectSessionBackend(conn)
        _fallback_cache.clear()
        _observed_pg_rows.clear()
        try:
            sess_a = SimpleNamespace(
                session_id=sk, agent_id=au_a, is_active=True, expires_at=exp, client_info={},
            )
            update_activity_spy = AsyncMock()

            def _make_p2_db():
                db_wrap = MagicMock()
                db_wrap.init = AsyncMock(return_value=None)
                db_wrap.get_session_binding = backend.get_session_binding
                db_wrap.upsert_session_binding = backend.upsert_session_binding
                db_wrap.refresh_session_binding_ttl = backend.refresh_session_binding_ttl
                db_wrap.get_session = AsyncMock(return_value=sess_a)
                db_wrap.update_session_activity = update_activity_spy
                return db_wrap

            async def _resolve_p2_deferred(db_wrap):
                with patch.object(resolution, "get_db", return_value=db_wrap), \
                     patch.object(persistence, "get_db", return_value=db_wrap), \
                     patch("src.db.get_db", return_value=db_wrap), \
                     patch.object(resolution, "_get_agent_label", AsyncMock(return_value="AgentA")), \
                     patch.object(resolution, "_get_agent_status", AsyncMock(return_value="active")), \
                     patch.object(resolution, "_substrate_http_reject", AsyncMock(return_value=None)), \
                     patch.object(resolution, "_soft_verify_trajectory", AsyncMock(return_value={"checked": True})), \
                     patch.object(shared, "_session_identities", {}):
                    return await resolution.resolve_session_identity(
                        sk, resume=True, persist=False, refresh_activity=False,
                    )

            # 1. Concurrent rebind to B between PATH 2 resolve and admission -> blocked!
            db_wrap = _make_p2_db()
            res = await _resolve_p2_deferred(db_wrap)
            assert res["agent_uuid"] == au_a and res["source"] == "postgres"
            assert await backend.get_session_binding(sk) is None
            await backend.upsert_session_binding(sk, au_b, display_agent_id="OwnerB", expires_at=exp)
            with patch.object(resolution, "get_db", return_value=db_wrap), \
                 patch.object(persistence, "get_db", return_value=db_wrap), \
                 patch("src.db.get_db", return_value=db_wrap), \
                 patch.object(shared, "_session_identities", {}):
                await resolution.refresh_resolved_session_activity(
                    sk, agent_uuid=au_a, display_agent_id=res["agent_id"],
                    from_postgres=True, trajectory_required=True,
                )
            row = await backend.get_session_binding(sk)
            assert row is not None and row["agent_uuid"] == au_b
            update_activity_spy.assert_not_awaited()

            # 2. Concurrent tombstone between PATH 2 resolve and admission -> blocked!
            await conn.execute("DELETE FROM core.session_bindings WHERE session_key = $1", sk)
            db_wrap = _make_p2_db()
            res = await _resolve_p2_deferred(db_wrap)
            assert res["agent_uuid"] == au_a
            assert await backend.delete_session_binding(sk, tombstone_ttl_seconds=3600) is True
            with patch.object(resolution, "get_db", return_value=db_wrap), \
                 patch.object(persistence, "get_db", return_value=db_wrap), \
                 patch("src.db.get_db", return_value=db_wrap), \
                 patch.object(shared, "_session_identities", {}):
                await resolution.refresh_resolved_session_activity(
                    sk, agent_uuid=au_a, display_agent_id=res["agent_id"],
                    from_postgres=True, trajectory_required=True,
                )
            tomb = await backend.get_session_binding(sk, include_tombstone=True)
            assert tomb is not None and tomb["agent_uuid"] == SESSION_UNBOUND_TOMBSTONE_UUID
            update_activity_spy.assert_not_awaited()

            # 3. Clean slot -> promotes A into core.session_bindings and updates activity!
            await conn.execute("DELETE FROM core.session_bindings WHERE session_key = $1", sk)
            db_wrap = _make_p2_db()
            res = await _resolve_p2_deferred(db_wrap)
            assert res["agent_uuid"] == au_a
            with patch.object(resolution, "get_db", return_value=db_wrap), \
                 patch.object(persistence, "get_db", return_value=db_wrap), \
                 patch("src.db.get_db", return_value=db_wrap), \
                 patch.object(shared, "_session_identities", {}):
                await resolution.refresh_resolved_session_activity(
                    sk, agent_uuid=au_a, display_agent_id=res["agent_id"],
                    from_postgres=True, trajectory_required=True,
                )
            promoted = await backend.get_session_binding(sk)
            assert promoted is not None and promoted["agent_uuid"] == au_a
            assert promoted["trajectory_required"] is True
            update_activity_spy.assert_awaited_once_with(sk)
        finally:
            _fallback_cache.clear()
            _observed_pg_rows.clear()
            await conn.execute("DELETE FROM core.session_bindings WHERE session_key = $1", sk)


@pytest.mark.asyncio
async def test_live_pg_deferred_memory_fallback_heals_postgres_after_admission(monkeypatch):
    """Codex [P2] (ee47c7bca, live PostgreSQL):
    When resolve_session_identity(..., refresh_activity=False) resolves owner A
    from memory_fallback after PG recovers:
      1. initial resolve does NOT write PG (refused inferred calls stay unpromoted);
      2. once admitted, refresh_resolved_session_activity(..., from_postgres=False)
         heals A into core.session_bindings and clears _fallback_cache;
      3. if another worker bound owner B or tombstoned the slot before admission,
         deferred promotion respects mint_guard=True, respect_tombstone=True,
         leaves PG untouched, and evicts the stale non-pg_write_failed fallback."""
    from datetime import datetime, timedelta, timezone
    from src.cache.session_cache import (
        _fallback_cache,
        _observed_pg_rows,
        bind_in_memory_fallback,
    )
    from src.db.mixins.session import SESSION_UNBOUND_TOMBSTONE_UUID
    from src.mcp_handlers.identity import persistence, resolution, shared

    sk = f"mcp-def-mem-{uuid.uuid4().hex[:8]}"
    au_a = str(uuid.uuid4())
    au_b = str(uuid.uuid4())
    exp = datetime.now(timezone.utc) + timedelta(hours=1)

    monkeypatch.setenv("REDIS_ENABLED", "0")
    monkeypatch.setenv("UNITARES_SESSION_MIRROR_APPLY", "1")
    monkeypatch.setenv("UNITARES_SESSION_MIRROR_SHADOW", "1")
    monkeypatch.setenv("UNITARES_SESSION_FINGERPRINT_CHECK", "off")
    monkeypatch.setenv("UNITARES_PREFIX_BIND_FINGERPRINT", "off")

    async with _live_test_db_conn() as conn:
        backend = _DirectSessionBackend(conn)
        _fallback_cache.clear()
        _observed_pg_rows.clear()
        try:
            db_wrap = MagicMock()
            db_wrap.init = AsyncMock(return_value=None)
            db_wrap.get_session_binding = backend.get_session_binding
            db_wrap.upsert_session_binding = backend.upsert_session_binding
            db_wrap.refresh_session_binding_ttl = backend.refresh_session_binding_ttl
            db_wrap.get_session = AsyncMock(return_value=None)

            # 1 & 2. Deferred resolve does not write PG; admitted renewal heals PG!
            bind_in_memory_fallback(
                sk, au_a, display_agent_id="FallbackA", label="FallbackLabelA",
            )
            with patch.object(resolution, "get_db", return_value=db_wrap), \
                 patch.object(persistence, "get_db", return_value=db_wrap), \
                 patch("src.db.get_db", return_value=db_wrap), \
                 patch.object(resolution, "_agent_exists_in_postgres", AsyncMock(return_value=False)), \
                 patch.object(resolution, "_substrate_http_reject", AsyncMock(return_value=None)), \
                 patch.object(resolution, "_soft_verify_trajectory", AsyncMock(return_value={})), \
                 patch.object(shared, "_session_identities", {}):
                res = await resolution.resolve_session_identity(
                    sk, resume=True, persist=False, refresh_activity=False,
                )
            assert res["agent_uuid"] == au_a
            assert res["source"] == "memory_fallback"
            assert await backend.get_session_binding(sk) is None
            assert sk in _fallback_cache

            with patch.object(resolution, "get_db", return_value=db_wrap), \
                 patch.object(persistence, "get_db", return_value=db_wrap), \
                 patch("src.db.get_db", return_value=db_wrap), \
                 patch.object(shared, "_session_identities", {}):
                await resolution.refresh_resolved_session_activity(
                    sk, agent_uuid=au_a, display_agent_id="FallbackA", from_postgres=False,
                )
            healed = await backend.get_session_binding(sk)
            assert healed is not None and healed["agent_uuid"] == au_a
            assert healed["agent_label"] == "FallbackLabelA"
            assert sk not in _fallback_cache

            # 3a. Concurrent owner B committed before admission -> blocked, fallback evicted
            await conn.execute("DELETE FROM core.session_bindings WHERE session_key = $1", sk)
            bind_in_memory_fallback(sk, au_a, display_agent_id="FallbackA")
            with patch.object(resolution, "get_db", return_value=db_wrap), \
                 patch.object(persistence, "get_db", return_value=db_wrap), \
                 patch("src.db.get_db", return_value=db_wrap), \
                 patch.object(resolution, "_agent_exists_in_postgres", AsyncMock(return_value=False)), \
                 patch.object(resolution, "_substrate_http_reject", AsyncMock(return_value=None)), \
                 patch.object(resolution, "_soft_verify_trajectory", AsyncMock(return_value={})), \
                 patch.object(shared, "_session_identities", {}):
                res = await resolution.resolve_session_identity(
                    sk, resume=True, persist=False, refresh_activity=False,
                )
            assert res["source"] == "memory_fallback"
            await backend.upsert_session_binding(sk, au_b, display_agent_id="OwnerB", expires_at=exp)
            with patch.object(resolution, "get_db", return_value=db_wrap), \
                 patch.object(persistence, "get_db", return_value=db_wrap), \
                 patch("src.db.get_db", return_value=db_wrap), \
                 patch.object(shared, "_session_identities", {}):
                await resolution.refresh_resolved_session_activity(
                    sk, agent_uuid=au_a, display_agent_id="FallbackA", from_postgres=False,
                )
            still_b = await backend.get_session_binding(sk)
            assert still_b is not None and still_b["agent_uuid"] == au_b
            assert sk not in _fallback_cache

            # 3b. Concurrent unbind tombstone before admission -> blocked, tombstone preserved
            await conn.execute("DELETE FROM core.session_bindings WHERE session_key = $1", sk)
            bind_in_memory_fallback(sk, au_a, display_agent_id="FallbackA")
            with patch.object(resolution, "get_db", return_value=db_wrap), \
                 patch.object(persistence, "get_db", return_value=db_wrap), \
                 patch("src.db.get_db", return_value=db_wrap), \
                 patch.object(resolution, "_agent_exists_in_postgres", AsyncMock(return_value=False)), \
                 patch.object(resolution, "_substrate_http_reject", AsyncMock(return_value=None)), \
                 patch.object(resolution, "_soft_verify_trajectory", AsyncMock(return_value={})), \
                 patch.object(shared, "_session_identities", {}):
                res = await resolution.resolve_session_identity(
                    sk, resume=True, persist=False, refresh_activity=False,
                )
            assert res["source"] == "memory_fallback"
            assert await backend.delete_session_binding(sk, tombstone_ttl_seconds=3600) is True
            with patch.object(resolution, "get_db", return_value=db_wrap), \
                 patch.object(persistence, "get_db", return_value=db_wrap), \
                 patch("src.db.get_db", return_value=db_wrap), \
                 patch.object(shared, "_session_identities", {}):
                await resolution.refresh_resolved_session_activity(
                    sk, agent_uuid=au_a, display_agent_id="FallbackA", from_postgres=False,
                )
            tomb = await backend.get_session_binding(sk, include_tombstone=True)
            assert tomb is not None and tomb["agent_uuid"] == SESSION_UNBOUND_TOMBSTONE_UUID
            assert sk not in _fallback_cache
        finally:
            _fallback_cache.clear()
            _observed_pg_rows.clear()
            await conn.execute("DELETE FROM core.session_bindings WHERE session_key = $1", sk)


@pytest.mark.asyncio
async def test_live_pg_deferred_redis_readthrough_promotes_and_respects_concurrent_rebind(monkeypatch):
    """Deferred transitional Redis read-through (refresh_activity=False) promotes
    into core.session_bindings on admission and respects concurrent owner B /
    tombstone guards without overwriting or prolonging stale Redis keys."""
    import json
    from datetime import datetime, timedelta, timezone
    from src.cache.session_cache import SessionCache, _fallback_cache, _observed_pg_rows
    from src.mcp_handlers.identity import persistence, resolution, shared

    sk = f"mcp-def-redis-{uuid.uuid4().hex[:8]}"
    au_a = str(uuid.uuid4())
    au_b = str(uuid.uuid4())
    exp = datetime.now(timezone.utc) + timedelta(hours=1)

    monkeypatch.setenv("REDIS_ENABLED", "1")
    monkeypatch.setenv("UNITARES_SESSION_MIRROR_APPLY", "1")
    monkeypatch.setenv("UNITARES_SESSION_MIRROR_SHADOW", "1")
    monkeypatch.setenv("UNITARES_SESSION_FINGERPRINT_CHECK", "off")
    monkeypatch.setenv("UNITARES_PREFIX_BIND_FINGERPRINT", "off")

    async with _live_test_db_conn() as conn:
        backend = _DirectSessionBackend(conn)
        _fallback_cache.clear()
        _observed_pg_rows.clear()
        try:
            raw_redis = MagicMock()
            raw_redis.get = AsyncMock(
                return_value=json.dumps({"agent_id": au_a, "display_agent_id": "RedisA"})
            )
            raw_redis.expire = AsyncMock(return_value=True)
            db_wrap = MagicMock()
            db_wrap.init = AsyncMock(return_value=None)
            db_wrap.get_session_binding = backend.get_session_binding
            db_wrap.upsert_session_binding = backend.upsert_session_binding
            db_wrap.refresh_session_binding_ttl = backend.refresh_session_binding_ttl
            db_wrap.get_session = AsyncMock(return_value=None)

            # 1. Deferred Redis read-through heals PG on admission
            with patch.object(resolution, "get_db", return_value=db_wrap), \
                 patch.object(persistence, "get_db", return_value=db_wrap), \
                 patch("src.db.get_db", return_value=db_wrap), \
                 patch("src.cache.session_cache.get_redis", AsyncMock(return_value=raw_redis)), \
                 patch("src.cache.redis_client.get_redis", AsyncMock(return_value=raw_redis)), \
                 patch.object(resolution, "_get_redis", return_value=SessionCache()), \
                 patch.object(resolution, "_agent_exists_in_postgres", AsyncMock(return_value=False)), \
                 patch.object(resolution, "_substrate_http_reject", AsyncMock(return_value=None)), \
                 patch.object(resolution, "_soft_verify_trajectory", AsyncMock(return_value={})), \
                 patch.object(shared, "_session_identities", {}):
                res = await resolution.resolve_session_identity(
                    sk, resume=True, persist=False, refresh_activity=False,
                )
            assert res["agent_uuid"] == au_a and res["source"] == "redis"
            assert await backend.get_session_binding(sk) is None

            with patch.object(resolution, "get_db", return_value=db_wrap), \
                 patch.object(persistence, "get_db", return_value=db_wrap), \
                 patch("src.db.get_db", return_value=db_wrap), \
                 patch("src.cache.redis_client.get_redis", AsyncMock(return_value=raw_redis)), \
                 patch.object(shared, "_session_identities", {}):
                await resolution.refresh_resolved_session_activity(
                    sk, agent_uuid=au_a, display_agent_id="RedisA", from_postgres=False,
                )
            promoted = await backend.get_session_binding(sk)
            assert promoted is not None and promoted["agent_uuid"] == au_a
            assert raw_redis.expire.await_count == 1

            # 2. Concurrent rebind to B before admission -> blocked, B preserved, Redis expire skipped
            await conn.execute("DELETE FROM core.session_bindings WHERE session_key = $1", sk)
            raw_redis.expire.reset_mock()
            with patch.object(resolution, "get_db", return_value=db_wrap), \
                 patch.object(persistence, "get_db", return_value=db_wrap), \
                 patch("src.db.get_db", return_value=db_wrap), \
                 patch("src.cache.session_cache.get_redis", AsyncMock(return_value=raw_redis)), \
                 patch("src.cache.redis_client.get_redis", AsyncMock(return_value=raw_redis)), \
                 patch.object(resolution, "_get_redis", return_value=SessionCache()), \
                 patch.object(resolution, "_agent_exists_in_postgres", AsyncMock(return_value=False)), \
                 patch.object(resolution, "_substrate_http_reject", AsyncMock(return_value=None)), \
                 patch.object(resolution, "_soft_verify_trajectory", AsyncMock(return_value={})), \
                 patch.object(shared, "_session_identities", {}):
                res = await resolution.resolve_session_identity(
                    sk, resume=True, persist=False, refresh_activity=False,
                )
            assert res["source"] == "redis"
            await backend.upsert_session_binding(sk, au_b, display_agent_id="OwnerB", expires_at=exp)
            with patch.object(resolution, "get_db", return_value=db_wrap), \
                 patch.object(persistence, "get_db", return_value=db_wrap), \
                 patch("src.db.get_db", return_value=db_wrap), \
                 patch("src.cache.redis_client.get_redis", AsyncMock(return_value=raw_redis)), \
                 patch.object(shared, "_session_identities", {}):
                await resolution.refresh_resolved_session_activity(
                    sk, agent_uuid=au_a, display_agent_id="RedisA", from_postgres=False,
                )
            still_b = await backend.get_session_binding(sk)
            assert still_b is not None and still_b["agent_uuid"] == au_b
            raw_redis.expire.assert_not_awaited()
        finally:
            _fallback_cache.clear()
            _observed_pg_rows.clear()
            await conn.execute("DELETE FROM core.session_bindings WHERE session_key = $1", sk)


@pytest.mark.asyncio
async def test_live_pg_failed_rebind_recovery_deferred_until_fingerprint_and_admission(monkeypatch):
    """Codex [P1] (8517ecbca, live PostgreSQL):
    When an armed pg_write_failed rebind fallback (B over prior PG owner A) exists:
      1. Fingerprint rejection (even with refresh_activity=True) must NOT heal PG;
      2. resolve_session_identity(..., refresh_activity=False) must stay strictly
         read-only (PG keeps owner A, fallback remains armed) so refused calls
         never change durable session ownership;
      3. Once admitted, refresh_resolved_session_activity(...) executes the
         exact-row CAS heal into PG and clears _fallback_cache."""
    from datetime import datetime, timedelta, timezone
    from src.cache.session_cache import (
        _fallback_cache,
        _observed_pg_rows,
        bind_in_memory_fallback,
    )
    from src.mcp_handlers.identity import persistence, resolution, shared

    sk = f"mcp-def-cas-{uuid.uuid4().hex[:8]}"
    au_a = str(uuid.uuid4())
    au_b = str(uuid.uuid4())
    exp = datetime.now(timezone.utc) + timedelta(hours=1)

    monkeypatch.setenv("REDIS_ENABLED", "0")
    monkeypatch.setenv("UNITARES_SESSION_MIRROR_APPLY", "1")
    monkeypatch.setenv("UNITARES_SESSION_MIRROR_SHADOW", "1")
    monkeypatch.setenv("UNITARES_SESSION_FINGERPRINT_CHECK", "off")
    monkeypatch.setenv("UNITARES_PREFIX_BIND_FINGERPRINT", "off")

    async with _live_test_db_conn() as conn:
        backend = _DirectSessionBackend(conn)
        _fallback_cache.clear()
        _observed_pg_rows.clear()
        try:
            assert await backend.upsert_session_binding(
                sk, au_a, display_agent_id="OwnerA", expires_at=exp,
            ) == "inserted"
            row_a = await backend.get_session_binding(sk)
            assert row_a is not None and row_a["bound_at"] is not None

            bind_in_memory_fallback(
                sk,
                au_b,
                display_agent_id="RebindB",
                pg_write_failed=True,
                prior_pg_agent_uuid=au_a,
                prior_pg_bound_at=row_a["bound_at"],
            )

            # 1. Fingerprint hijack check rejects -> ZERO PG writes (A stays intact!)
            with patch.object(resolution, "get_db", return_value=backend), \
                 patch.object(persistence, "get_db", return_value=backend), \
                 patch("src.db.get_db", return_value=backend), \
                 patch.object(resolution, "_agent_exists_in_postgres", AsyncMock(return_value=False)), \
                 patch.object(resolution, "_substrate_http_reject", AsyncMock(return_value=None)), \
                 patch.object(resolution, "_fingerprint_hijack_check", AsyncMock(return_value=True)), \
                 patch.object(resolution, "_soft_verify_trajectory", AsyncMock(return_value={})), \
                 patch.object(shared, "_session_identities", {}):
                rej = await resolution.resolve_session_identity(
                    sk, resume=True, persist=False, refresh_activity=True,
                )
            assert rej.get("resume_failed") is True
            still_a = await backend.get_session_binding(sk)
            assert still_a is not None and still_a["agent_uuid"] == au_a
            assert sk in _fallback_cache and _fallback_cache[sk]["pg_write_failed"] is True

            # 2. refresh_activity=False (before caller-proof admission) -> ZERO PG writes!
            with patch.object(resolution, "get_db", return_value=backend), \
                 patch.object(persistence, "get_db", return_value=backend), \
                 patch("src.db.get_db", return_value=backend), \
                 patch.object(resolution, "_agent_exists_in_postgres", AsyncMock(return_value=False)), \
                 patch.object(resolution, "_substrate_http_reject", AsyncMock(return_value=None)), \
                 patch.object(resolution, "_fingerprint_hijack_check", AsyncMock(return_value=False)), \
                 patch.object(resolution, "_soft_verify_trajectory", AsyncMock(return_value={})), \
                 patch.object(shared, "_session_identities", {}):
                res = await resolution.resolve_session_identity(
                    sk, resume=True, persist=False, refresh_activity=False,
                )
            assert res["agent_uuid"] == au_b
            assert res["source"] == "memory_fallback"
            still_a2 = await backend.get_session_binding(sk)
            assert still_a2 is not None and still_a2["agent_uuid"] == au_a
            assert sk in _fallback_cache

            # 3. Caller admitted -> deferred refresh heals B into PG via exact-row CAS!
            with patch.object(resolution, "get_db", return_value=backend), \
                 patch.object(persistence, "get_db", return_value=backend), \
                 patch("src.db.get_db", return_value=backend), \
                 patch.object(shared, "_session_identities", {}):
                await resolution.refresh_resolved_session_activity(
                    sk, agent_uuid=au_b, display_agent_id="RebindB", from_postgres=False,
                )
            healed = await backend.get_session_binding(sk)
            assert healed is not None and healed["agent_uuid"] == au_b
            assert sk not in _fallback_cache
        finally:
            _fallback_cache.clear()
            _observed_pg_rows.clear()
            await conn.execute("DELETE FROM core.session_bindings WHERE session_key = $1", sk)


@pytest.mark.asyncio
async def test_lazy_bind_blocked_under_nx_fail_closed_propagates_retryable_failure(monkeypatch):
    """Codex [P2] (8517ecbca): under UNITARES_NX_FAIL_CLOSED=1, when PostgreSQL
    session-binding writes fail on both the transport key and the agent's own
    stable key, resolve_session_identity(..., persist=False) and handle_identity_v2
    propagate a retryable failure instead of reporting created=True / bound=True."""
    from src.cache.session_cache import _fallback_cache, _observed_pg_rows
    from src.mcp_handlers.identity import handlers, persistence, resolution, shared

    monkeypatch.setenv("REDIS_ENABLED", "0")
    monkeypatch.setenv("UNITARES_NX_FAIL_CLOSED", "1")
    monkeypatch.setenv("UNITARES_SESSION_MIRROR_APPLY", "1")
    monkeypatch.setenv("UNITARES_SESSION_MIRROR_SHADOW", "1")

    failing_db = MagicMock()
    failing_db.upsert_session_binding = AsyncMock(side_effect=ConnectionError("pg down"))
    failing_db.get_session = AsyncMock(return_value=None)

    sk = f"mcp-nx-lazy-{uuid.uuid4().hex[:8]}"
    _fallback_cache.clear()
    _observed_pg_rows.clear()
    try:
        with patch.object(resolution, "get_db", return_value=failing_db), \
             patch.object(persistence, "get_db", return_value=failing_db), \
             patch("src.db.get_db", return_value=failing_db), \
             patch.object(shared, "_session_identities", {}):
            res = await resolution.resolve_session_identity(
                sk, persist=False, force_new=True,
            )
            assert res["created"] is False
            assert res["persisted"] is False
            assert res["error"] == "session_bind_unavailable"
            assert res["retryable"] is True
            assert "agent_uuid" not in res

            id_res = await handlers.handle_identity_v2(
                {"force_new": True}, sk,
            )
            assert id_res["success"] is False
            assert id_res["bound"] is False
            assert id_res["created"] is False
            assert id_res["error"] == "session_bind_unavailable"
            assert id_res["retryable"] is True
    finally:
        _fallback_cache.clear()
        _observed_pg_rows.clear()


@pytest.mark.asyncio
async def test_session_cache_get_redis_only_guards_hung_redis_with_timeout():
    """Grok [P2] (8517ecbca): SessionCache.get_redis_only bounds both
    get_redis() and redis.get() with asyncio.wait_for."""
    import asyncio
    from src.cache.session_cache import SessionCache

    sc = SessionCache()

    async def _hang_get_redis():
        await asyncio.sleep(5.0)

    with patch("src.cache.session_cache.get_redis", side_effect=_hang_get_redis):
        assert await sc.get_redis_only("hung-connect", timeout=0.05) is None

    hung_client = MagicMock()

    async def _hang_get(_key):
        await asyncio.sleep(5.0)

    hung_client.get = _hang_get
    with patch("src.cache.session_cache.get_redis", AsyncMock(return_value=hung_client)):
        assert await sc.get_redis_only("hung-read", timeout=0.05) is None


@pytest.mark.asyncio
async def test_live_pg_unhealable_fallback_evicts_under_refresh_activity_false(monkeypatch):
    """Codex [P1] (74dd1f73c): under strict centralized middleware
    (refresh_activity=False), a cold-process unhealable failed-rebind fallback
    (prior_pg_agent_uuid=None) MUST fail closed on Call 1 with zero PG writes
    AND evict the unhealable local fallback so Call 2 cleanly resolves PG's
    live owner instead of locking out retries for SESSION_TTL."""
    from datetime import datetime, timedelta, timezone
    from src.cache.session_cache import (
        _fallback_cache,
        _observed_pg_rows,
        bind_in_memory_fallback,
        get_in_memory_fallback,
    )
    from src.mcp_handlers.identity import resolution, shared

    monkeypatch.setenv("REDIS_ENABLED", "0")
    monkeypatch.setenv("UNITARES_SESSION_MIRROR_APPLY", "1")
    monkeypatch.setenv("UNITARES_SESSION_MIRROR_SHADOW", "1")

    sk = f"mcp-unhealable-mw-{uuid.uuid4().hex[:8]}"
    owner_a = str(uuid.uuid4())
    owner_b = str(uuid.uuid4())
    exp = datetime.now(timezone.utc) + timedelta(hours=1)

    async with _live_test_db_conn() as conn:
        backend = _DirectSessionBackend(conn)
        _fallback_cache.clear()
        _observed_pg_rows.clear()
        try:
            assert await backend.upsert_session_binding(sk, owner_a, expires_at=exp) == "inserted"
            # Seed cold-process failed rebind for B with NO prior PG coords.
            bind_in_memory_fallback(
                sk,
                owner_b,
                pg_write_failed=True,
                prior_pg_snapshot=(None, None),
            )
            with patch.object(resolution, "get_db", return_value=backend), \
                 patch("src.db.get_db", return_value=backend), \
                 patch.object(shared, "_session_identities", {}):
                # Call 1 (middleware path: refresh_activity=False): fails closed
                # without mutating PG, AND evicts the unhealable local fallback.
                res1 = await resolution.resolve_session_identity(
                    sk, resume=True, refresh_activity=False,
                )
                assert res1.get("resume_failed") is True
                assert res1.get("reason") == "pg_lookup_exception"
                assert get_in_memory_fallback(sk) is None
                pg_after_1 = await backend.get_session_binding(sk)
                assert pg_after_1 is not None and str(pg_after_1["agent_uuid"]) == owner_a

                # Call 2 (still refresh_activity=False): cleanly resolves PG owner A!
                res2 = await resolution.resolve_session_identity(
                    sk, resume=True, refresh_activity=False,
                )
                assert not res2.get("resume_failed"), res2
                assert res2["agent_uuid"] == owner_a
        finally:
            await conn.execute("DELETE FROM core.session_bindings WHERE session_key = $1", sk)
            _fallback_cache.clear()
            _observed_pg_rows.clear()


@pytest.mark.asyncio
async def test_session_cache_redis_methods_guard_hung_redis_with_timeout(monkeypatch):
    """Grok [P2] (74dd1f73c): every Redis await in SessionCache (bind, get,
    unbind, get_by_agent_id, health_check) is guarded with asyncio.wait_for."""
    import asyncio
    from src.cache import session_cache
    from src.cache.session_cache import SessionCache, _fallback_cache

    monkeypatch.setattr(session_cache, "_REDIS_OP_TIMEOUT", 0.05)
    monkeypatch.setattr(session_cache, "_REDIS_SCAN_TIMEOUT", 0.05)
    monkeypatch.setenv("UNITARES_SESSION_MIRROR_APPLY", "0")
    monkeypatch.setenv("UNITARES_SESSION_MIRROR_SHADOW", "0")

    sc = SessionCache()
    _fallback_cache.clear()

    async def _hang(*_args, **_kwargs):
        await asyncio.sleep(5.0)

    hung_client = MagicMock()
    hung_client.get = _hang
    hung_client.setex = _hang
    hung_client.delete = _hang
    hung_client.scan = _hang
    hung_client.ping = _hang

    try:
        # Hung get_redis() falls back cleanly across all 5 methods; under APPLY=0
        # rollback, unbind() evicts local fallback but fails closed (False) because
        # authoritative Redis deletion timed out.
        with patch("src.cache.session_cache.get_redis", side_effect=_hang):
            assert await sc.bind("sk-hang", "agent-1") is True
            assert (await sc.get("sk-hang"))["agent_id"] == "agent-1"
            assert await sc.get_by_agent_id("agent-1") == "sk-hang"
            hc = await sc.health_check()
            assert hc["backend"] == "memory"
            assert await sc.unbind("sk-hang") is False
            assert "sk-hang" not in _fallback_cache

        # Hung redis command calls also bound cleanly within timeout.
        with patch("src.cache.session_cache.get_redis", AsyncMock(return_value=hung_client)):
            assert await sc.bind("sk-cmd-hang", "agent-2") is True
            assert (await sc.get("sk-cmd-hang"))["agent_id"] == "agent-2"
            assert await sc.get_by_agent_id("agent-2") == "sk-cmd-hang"
            hc2 = await sc.health_check()
            assert hc2["backend"] == "redis"
            assert hc2["status"] == "error"
            assert await sc.unbind("sk-cmd-hang") is False
            assert "sk-cmd-hang" not in _fallback_cache
    finally:
        _fallback_cache.clear()


@pytest.mark.asyncio
async def test_set_onboard_pin_if_absent_honors_nx_fail_closed_on_redis_precheck_failure(monkeypatch):
    """Grok [P1] #2 (c758f2609): when UNITARES_NX_FAIL_CLOSED=1 and optional Redis
    is enabled, a timeout or error in _find_existing_redis_onboard_pins() during
    set_onboard_pin(..., if_absent=True) fails closed (returns False, zero PG writes)
    so a dispatched child cannot displace a live Redis-only driver pin."""
    import asyncio
    from src.mcp_handlers.identity import session as id_session

    monkeypatch.setenv("REDIS_ENABLED", "1")
    monkeypatch.setenv("UNITARES_SESSION_MIRROR_APPLY", "1")
    monkeypatch.setenv("UNITARES_SESSION_MIRROR_SHADOW", "1")
    monkeypatch.setenv("UNITARES_NX_FAIL_CLOSED", "1")
    monkeypatch.setattr(id_session, "_PIN_REDIS_TIMEOUT", 0.05)

    pg_write_spy = AsyncMock(return_value=(True, set()))

    async def _hang(_cands):
        await asyncio.sleep(5.0)
        return set()

    with patch.object(id_session, "_find_existing_redis_onboard_pins", side_effect=_hang), \
         patch.object(id_session, "_set_onboard_pins_pg", pg_write_spy):
        ok_timeout = await id_session.set_onboard_pin(
            "fp-child-nx", str(uuid.uuid4()), "csid-child", if_absent=True,
        )
    assert ok_timeout is False
    pg_write_spy.assert_not_awaited()

    with patch.object(
        id_session, "_find_existing_redis_onboard_pins", AsyncMock(side_effect=ConnectionError("redis down"))
    ), patch.object(id_session, "_set_onboard_pins_pg", pg_write_spy):
        ok_err = await id_session.set_onboard_pin(
            "fp-child-nx", str(uuid.uuid4()), "csid-child", if_absent=True,
        )
    assert ok_err is False
    pg_write_spy.assert_not_awaited()
