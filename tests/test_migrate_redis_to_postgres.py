"""Unit and live-PostgreSQL tests for scripts/migration/migrate_redis_to_postgres.py."""

from __future__ import annotations

import json
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import pytest

fakeredis = pytest.importorskip("fakeredis")
import fakeredis.aioredis

from scripts.migration import migrate_redis_to_postgres as mig


class _FakePGConn:
    """In-memory stand-in for asyncpg.Connection enforcing ON CONFLICT DO NOTHING."""

    def __init__(self):
        self.oauth: dict[str, tuple[str, int]] = {}
        self.sessions: dict[str, dict] = {}
        self.pins: dict[str, dict] = {}
        self.anchors: dict[str, dict] = {}
        self.executed: list[tuple[str, tuple]] = []

    async def fetchval(self, sql: str, *args):
        if "core.oauth_state" in sql:
            return 1 if args[0] in self.oauth else None
        if "core.session_bindings" in sql:
            return 1 if args[0] in self.sessions else None
        if "core.onboard_pins" in sql:
            return 1 if args[0] in self.pins else None
        if "core.identity_anchors" in sql:
            return 1 if args[0] in self.anchors else None
        return None

    async def execute(self, sql: str, *args):
        self.executed.append((sql, args))
        if "INSERT INTO core.oauth_state" in sql:
            key, val, ttl_ms = args
            if key in self.oauth:
                return "INSERT 0 0"
            self.oauth[key] = (val, ttl_ms)
            return "INSERT 0 1"
        if "INSERT INTO core.session_bindings" in sql:
            session_key = args[0]
            if session_key in self.sessions:
                return "INSERT 0 0"
            self.sessions[session_key] = {
                "agent_uuid": args[1],
                "public_agent_id": args[2],
                "display_agent_id": args[3],
                "api_key_hash": args[4],
                "spawn_reason": args[5],
                "bind_ip_ua": args[6],
                "trajectory_required": args[7],
                "bind_count": args[8],
                "bound_at": args[9],
                "ttl_ms": args[10] if len(args) > 10 else None,
            }
            return "INSERT 0 1"
        if "INSERT INTO core.onboard_pins" in sql:
            fp, agent_uuid, csid, ttl_ms = args
            if fp in self.pins:
                return "INSERT 0 0"
            self.pins[fp] = {
                "agent_uuid": agent_uuid,
                "client_session_id": csid,
                "ttl_ms": ttl_ms,
            }
            return "INSERT 0 1"
        if "INSERT INTO core.identity_anchors" in sql:
            fp, agent_uuid, sk, csid, ttl_ms = args
            if fp in self.anchors:
                return "INSERT 0 0"
            self.anchors[fp] = {
                "agent_uuid": agent_uuid,
                "session_key": sk,
                "client_session_id": csid,
                "ttl_ms": ttl_ms,
            }
            return "INSERT 0 1"
        raise AssertionError(f"Unexpected SQL: {sql}")


@pytest.mark.asyncio
async def test_migrates_all_four_families_preserving_ttls_and_idempotency():
    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    pg = _FakePGConn()

    u1 = str(uuid.uuid4())
    u2 = str(uuid.uuid4())

    # 1. OAuth state (DCR client + access token digest)
    await r.set("unitares:oauth:client:dcr-1", '{"client_id":"dcr-1"}', ex=3600)
    await r.set("unitares:oauth:access:deadbeef", '{"token":"meta"}')  # no TTL -> default fallback

    # 2. Session bindings (TTL-bearing + permanent TTL=-1 + invalid non-UUID skipped)
    await r.set(
        "session:agent-111111111111",
        json.dumps({
            "agent_id": u1,
            "public_agent_id": "Claude_20261228",
            "display_agent_id": "Claude_20261228",
            "bind_ip_ua": "127.0.0.1:abc",
            "spawn_reason": "explicit",
            "trajectory_required": True,
            "bind_count": 3,
            "bound_at": "2026-12-28T00:00:00Z",
        }),
        ex=1800,
    )
    await r.set(
        "session:perm-session",
        json.dumps({"agent_id": u2}),  # TTL=-1 -> permanent (expires_at IS NULL)
    )
    await r.set("session:bad-non-uuid", json.dumps({"agent_id": "not-a-uuid"}), ex=600)
    await r.set("session:bad-json", "{broken", ex=600)

    # 3. Onboard pins (recent_onboard:*)
    await r.set(
        "recent_onboard:ua:abcdef|claude",
        json.dumps({"agent_uuid": u1, "client_session_id": "agent-111111111111"}),
        ex=900,
    )
    await r.set(
        "recent_onboard:ua:bad",
        json.dumps({"agent_uuid": "not-a-uuid", "client_session_id": "x"}),
        ex=900,
    )

    # 4. Identity anchors (identity_anchor:*)
    await r.set(
        "identity_anchor:ua:abcdef|claude",
        json.dumps({
            "agent_uuid": u1,
            "session_key": "agent-111111111111",
            "client_session_id": "agent-111111111111",
        }),
        ex=7200,
    )

    # Pre-seed a newer PG row for OAuth to verify ON CONFLICT DO NOTHING never overwrites it.
    pg.oauth["client:dcr-existing"] = ('{"newer":"pg"}', 999999)
    await r.set("unitares:oauth:client:dcr-existing", '{"older":"redis"}', ex=3600)

    # Dry-run first: zero mutations, accurate counts.
    dry = await mig.migrate_redis_to_postgres(r, pg, dry_run=True)
    assert dry.dry_run is True
    assert pg.executed == []
    assert dry.families["oauth_state"].migrated == 2
    assert dry.families["oauth_state"].skipped_existing == 1
    assert dry.families["session_bindings"].migrated == 2
    assert dry.families["session_bindings"].skipped_invalid == 2
    assert dry.families["onboard_pins"].migrated == 1
    assert dry.families["onboard_pins"].skipped_invalid == 1
    assert dry.families["identity_anchors"].migrated == 1

    # Apply migration.
    applied = await mig.migrate_redis_to_postgres(r, pg, dry_run=False)
    assert applied.total_migrated == 6
    assert pg.oauth["client:dcr-existing"][0] == '{"newer":"pg"}'  # preserved!
    assert pg.oauth["client:dcr-1"][0] == '{"client_id":"dcr-1"}'
    assert 3500_000 <= pg.oauth["client:dcr-1"][1] <= 3600_000
    assert pg.oauth["access:deadbeef"][1] == mig.DEFAULT_OAUTH_TTL_MS

    assert pg.sessions["agent-111111111111"]["agent_uuid"] == u1
    assert pg.sessions["agent-111111111111"]["bind_ip_ua"] == "127.0.0.1:abc"
    assert pg.sessions["agent-111111111111"]["trajectory_required"] is True
    assert pg.sessions["agent-111111111111"]["bind_count"] == 3
    assert 1700_000 <= pg.sessions["agent-111111111111"]["ttl_ms"] <= 1800_000
    assert pg.sessions["perm-session"]["agent_uuid"] == u2
    assert pg.sessions["perm-session"]["ttl_ms"] is None  # permanent!

    assert pg.pins["ua:abcdef|claude"]["agent_uuid"] == u1
    assert 800_000 <= pg.pins["ua:abcdef|claude"]["ttl_ms"] <= 900_000

    assert pg.anchors["ua:abcdef|claude"]["agent_uuid"] == u1
    assert pg.anchors["ua:abcdef|claude"]["session_key"] == "agent-111111111111"
    assert 7100_000 <= pg.anchors["ua:abcdef|claude"]["ttl_ms"] <= 7200_000

    # Re-run is 100% idempotent: 0 newly migrated, all 7 live valid keys skipped_existing.
    rerun = await mig.migrate_redis_to_postgres(r, pg, dry_run=False)
    assert rerun.total_migrated == 0
    assert rerun.families["oauth_state"].skipped_existing == 3
    assert rerun.families["session_bindings"].skipped_existing == 2
    assert rerun.families["onboard_pins"].skipped_existing == 1
    assert rerun.families["identity_anchors"].skipped_existing == 1
    await r.aclose()


@pytest.mark.asyncio
async def test_empty_redis_exits_cleanly_with_zero_counts():
    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    pg = _FakePGConn()

    report = await mig.migrate_redis_to_postgres(r, pg, dry_run=False)
    assert report.total_scanned == 0
    assert report.total_migrated == 0
    assert pg.executed == []
    await r.aclose()


@asynccontextmanager
async def _live_test_db_conn():
    from tests.test_db_utils import TEST_DB_URL, can_connect_to_test_db, ensure_test_database_schema, test_db_lock

    if not can_connect_to_test_db():
        pytest.skip("governance_test database not available")

    import asyncpg

    with test_db_lock():
        await ensure_test_database_schema()
        conn = await asyncpg.connect(TEST_DB_URL)
        try:
            yield conn
        finally:
            await conn.close()


@pytest.mark.asyncio
async def test_live_pg_migration_roundtrip_all_four_tables():
    """Verify real SQL inserts + ON CONFLICT DO NOTHING + PTTL math against governance_test."""
    tag = uuid.uuid4().hex[:10]
    u1 = str(uuid.uuid4())
    oauth_key = f"client:mig-{tag}"
    sk = f"mig-sess-{tag}"
    perm_sk = f"mig-perm-{tag}"
    fp = f"ua:mig-{tag}"

    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    await r.set(f"unitares:oauth:{oauth_key}", '{"dcr":true}', ex=600)
    await r.set(f"session:{sk}", json.dumps({"agent_id": u1, "bind_ip_ua": "1.2.3.4:fp"}), ex=600)
    await r.set(f"session:{perm_sk}", json.dumps({"agent_id": u1}))
    await r.set(f"recent_onboard:{fp}", json.dumps({"agent_uuid": u1, "client_session_id": sk}), ex=600)
    await r.set(f"identity_anchor:{fp}", json.dumps({"agent_uuid": u1, "session_key": sk, "client_session_id": sk}), ex=3600)

    async with _live_test_db_conn() as conn:
        try:
            first = await mig.migrate_redis_to_postgres(r, conn, dry_run=False)
            assert first.total_migrated == 5

            # Verify rows and TTLs landed in PostgreSQL.
            oauth_row = await conn.fetchrow(
                "SELECT value, expires_at FROM core.oauth_state WHERE key = $1", oauth_key
            )
            assert oauth_row["value"] == '{"dcr":true}'
            assert oauth_row["expires_at"] > datetime.now(timezone.utc)

            sb_row = await conn.fetchrow(
                "SELECT agent_uuid, bind_ip_ua, expires_at FROM core.session_bindings WHERE session_key = $1", sk
            )
            assert sb_row["agent_uuid"] == u1
            assert sb_row["bind_ip_ua"] == "1.2.3.4:fp"
            assert sb_row["expires_at"] is not None

            perm_row = await conn.fetchrow(
                "SELECT agent_uuid, expires_at FROM core.session_bindings WHERE session_key = $1", perm_sk
            )
            assert perm_row["agent_uuid"] == u1
            assert perm_row["expires_at"] is None

            pin_row = await conn.fetchrow(
                "SELECT agent_uuid, client_session_id FROM core.onboard_pins WHERE fingerprint = $1", fp
            )
            assert pin_row["agent_uuid"] == u1 and pin_row["client_session_id"] == sk

            anc_row = await conn.fetchrow(
                "SELECT agent_uuid, session_key, client_session_id FROM core.identity_anchors WHERE fingerprint = $1", fp
            )
            assert anc_row["agent_uuid"] == u1 and anc_row["session_key"] == sk

            # Update PG value, re-run migration -> ON CONFLICT DO NOTHING keeps newer PG value.
            await conn.execute(
                "UPDATE core.oauth_state SET value = $2 WHERE key = $1", oauth_key, '{"newer":true}'
            )
            second = await mig.migrate_redis_to_postgres(r, conn, dry_run=False)
            assert second.total_migrated == 0
            assert await conn.fetchval("SELECT value FROM core.oauth_state WHERE key = $1", oauth_key) == '{"newer":true}'
        finally:
            await conn.execute("DELETE FROM core.oauth_state WHERE key = $1", oauth_key)
            await conn.execute("DELETE FROM core.session_bindings WHERE session_key = ANY($1::text[])", [sk, perm_sk])
            await conn.execute("DELETE FROM core.onboard_pins WHERE fingerprint = $1", fp)
            await conn.execute("DELETE FROM core.identity_anchors WHERE fingerprint = $1", fp)
    await r.aclose()
