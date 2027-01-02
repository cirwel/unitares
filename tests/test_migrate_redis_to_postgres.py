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
    """In-memory stand-in for asyncpg.Connection enforcing live-row preservation
    while reclaiming expired shadow rows (``expires_at <= now()``)."""

    def __init__(
        self,
        *,
        has_provider_cooldowns: bool = True,
        has_core_sessions: bool = True,
        has_runtime_state: bool = True,
    ):
        # Each entry stores {"expired": bool, ...}
        self.oauth: dict[str, dict] = {}
        self.sessions: dict[str, dict] = {}
        self.core_sessions: dict[str, dict] = {}
        self.pins: dict[str, dict] = {}
        self.anchors: dict[str, dict] = {}
        self.cooldowns: dict[str, dict] = {}
        self.runtime_state: dict[str, str] = {}
        self.has_provider_cooldowns = has_provider_cooldowns
        self.has_core_sessions = has_core_sessions
        self.has_runtime_state = has_runtime_state
        self.executed: list[tuple[str, tuple]] = []

    def _is_live(self, store: dict[str, dict], key: str) -> bool:
        entry = store.get(key)
        if entry is None:
            return False
        if entry.get("permanent"):
            return True
        return not entry.get("expired", False)

    async def fetchval(self, sql: str, *args):
        if "to_regclass('core.runtime_state')" in sql:
            return self.has_runtime_state
        if "FROM core.runtime_state" in sql:
            return self.runtime_state.get("session_primary_mode")
        if "to_regclass('core.provider_cooldowns')" in sql:
            return "core.provider_cooldowns" if self.has_provider_cooldowns else None
        if "to_regclass('core.sessions')" in sql:
            return "core.sessions" if self.has_core_sessions else None
        if "to_regclass('core.session_bindings')" in sql:
            return "core.session_bindings"
        if "to_regclass('core.onboard_pins')" in sql:
            return "core.onboard_pins"
        if "to_regclass('core.identity_anchors')" in sql:
            return "core.identity_anchors"
        if "FROM core.sessions" in sql:
            row = self.core_sessions.get(args[0])
            if row and (row.get("expired") or row.get("inactive_stale")):
                return 1
            return None
        if "SELECT count(*)" in sql:
            keys = set(args[0])
            if "core.oauth_state" in sql:
                return sum(1 for k in keys if k in self.oauth)
            if "core.session_bindings" in sql:
                return sum(1 for k in keys if k in self.sessions)
            if "core.onboard_pins" in sql:
                return sum(1 for k in keys if k in self.pins)
            if "core.identity_anchors" in sql:
                return sum(1 for k in keys if k in self.anchors)
            if "core.provider_cooldowns" in sql:
                return sum(1 for k in keys if k in self.cooldowns)
            return 0
        if "core.oauth_state" in sql:
            return 1 if self._is_live(self.oauth, args[0]) else None
        if "core.session_bindings" in sql:
            return 1 if self._is_live(self.sessions, args[0]) else None
        if "core.onboard_pins" in sql:
            return 1 if self._is_live(self.pins, args[0]) else None
        if "core.identity_anchors" in sql:
            return 1 if self._is_live(self.anchors, args[0]) else None
        if "core.provider_cooldowns" in sql:
            return 1 if self._is_live(self.cooldowns, args[0]) else None
        return None

    async def fetchrow(self, sql: str, *args):
        if "core.session_bindings" in sql:
            key = args[0]
            if self._is_live(self.sessions, key):
                return {"agent_uuid": self.sessions[key]["agent_uuid"]}
            return None
        if "core.onboard_pins" in sql:
            key = args[0]
            if self._is_live(self.pins, key):
                return {
                    "agent_uuid": self.pins[key]["agent_uuid"],
                    "client_session_id": self.pins[key]["client_session_id"],
                }
            return None
        if "core.identity_anchors" in sql:
            key = args[0]
            if self._is_live(self.anchors, key):
                return {"agent_uuid": self.anchors[key]["agent_uuid"]}
            return None
        return None

    async def fetch(self, sql: str, *args):
        if "SELECT session_key, agent_uuid FROM core.session_bindings" in sql:
            seen = set(args[0])
            return [
                {"session_key": k, "agent_uuid": v["agent_uuid"]}
                for k, v in self.sessions.items()
                if self._is_live(self.sessions, k) and k not in seen
            ]
        if "SELECT fingerprint, agent_uuid, client_session_id FROM core.onboard_pins" in sql:
            seen = set(args[0])
            return [
                {
                    "fingerprint": k,
                    "agent_uuid": v["agent_uuid"],
                    "client_session_id": v["client_session_id"],
                }
                for k, v in self.pins.items()
                if self._is_live(self.pins, k) and k not in seen
            ]
        if "SELECT fingerprint, agent_uuid, session_key, client_session_id FROM core.identity_anchors" in sql:
            seen = set(args[0])
            return [
                {
                    "fingerprint": k,
                    "agent_uuid": v["agent_uuid"],
                    "session_key": v.get("session_key", ""),
                    "client_session_id": v.get("client_session_id"),
                }
                for k, v in self.anchors.items()
                if self._is_live(self.anchors, k) and k not in seen
            ]
        self.executed.append((sql, args))
        if "DELETE FROM core.oauth_state" in sql:
            removed = [k for k in args[0] if self.oauth.pop(k, None) is not None]
            return [{"key": k} for k in removed]
        if "DELETE FROM core.session_bindings" in sql:
            live_only = "clock_timestamp()" in sql
            removed = []
            for k in args[0]:
                if k in self.sessions and (not live_only or self._is_live(self.sessions, k)):
                    self.sessions.pop(k, None)
                    removed.append(k)
            return [{"session_key": k} for k in removed]
        if "DELETE FROM core.onboard_pins" in sql:
            live_only = "clock_timestamp()" in sql
            removed = []
            for k in args[0]:
                if k in self.pins and (not live_only or self._is_live(self.pins, k)):
                    self.pins.pop(k, None)
                    removed.append(k)
            return [{"fingerprint": k} for k in removed]
        if "DELETE FROM core.identity_anchors" in sql:
            live_only = "clock_timestamp()" in sql
            removed = []
            for k in args[0]:
                if k in self.anchors and (not live_only or self._is_live(self.anchors, k)):
                    self.anchors.pop(k, None)
                    removed.append(k)
            return [{"fingerprint": k} for k in removed]
        if "DELETE FROM core.provider_cooldowns" in sql:
            removed = [k for k in args[0] if self.cooldowns.pop(k, None) is not None]
            return [{"host_id": k} for k in removed]
        raise AssertionError(f"Unexpected SQL: {sql}")

    async def execute(self, sql: str, *args):
        self.executed.append((sql, args))
        if "INSERT INTO core.runtime_state" in sql:
            self.runtime_state["session_primary_mode"] = "postgres_reconciled"
            return "INSERT 0 1"
        if "DELETE FROM core.runtime_state" in sql:
            existed = self.runtime_state.pop("session_primary_mode", None) is not None
            return "DELETE 1" if existed else "DELETE 0"
        if "INSERT INTO core.oauth_state" in sql:
            key, val, ttl_ms = args
            if self._is_live(self.oauth, key):
                return "INSERT 0 0"
            self.oauth[key] = {"value": val, "ttl_ms": ttl_ms, "expired": False}
            return "INSERT 0 1"
        if "INSERT INTO core.session_bindings" in sql:
            session_key = args[0]
            if "WHERE " in sql and self._is_live(self.sessions, session_key):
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
                "ttl_ms": args[10],
                "agent_label": args[11],
                "expired": False,
                "permanent": args[10] is None,
            }
            return "INSERT 0 1"
        if "INSERT INTO core.onboard_pins" in sql:
            fp, agent_uuid, csid, ttl_ms = args
            if "WHERE " in sql and self._is_live(self.pins, fp):
                return "INSERT 0 0"
            self.pins[fp] = {
                "agent_uuid": agent_uuid,
                "client_session_id": csid,
                "ttl_ms": ttl_ms,
                "expired": False,
            }
            return "INSERT 0 1"
        if "INSERT INTO core.identity_anchors" in sql:
            fp, agent_uuid, sk, csid, ttl_ms = args
            if "WHERE " in sql and self._is_live(self.anchors, fp):
                return "INSERT 0 0"
            self.anchors[fp] = {
                "agent_uuid": agent_uuid,
                "session_key": sk,
                "client_session_id": csid,
                "ttl_ms": ttl_ms,
                "expired": False,
            }
            return "INSERT 0 1"
        if "UPDATE core.session_bindings SET " in sql:
            session_key, agent_uuid = args[0], args[1]
            row = self.sessions.get(session_key)
            if not self._is_live(self.sessions, session_key) or row["agent_uuid"] != agent_uuid:
                return "UPDATE 0"
            if args[2] is not None:
                row["public_agent_id"] = args[2]
            if args[3] is not None:
                row["display_agent_id"] = args[3]
            if args[4] is not None:
                row["api_key_hash"] = args[4]
            if args[5] is not None:
                row["spawn_reason"] = args[5]
            if args[6] is not None:
                row["bind_ip_ua"] = args[6]
            row["trajectory_required"] = bool(row.get("trajectory_required")) or bool(args[7])
            row["bind_count"] = max(int(row.get("bind_count") or 1), int(args[8]))
            if args[9] is not None and (row.get("bound_at") is None or args[9] > row["bound_at"]):
                row["bound_at"] = args[9]
            if row.get("permanent") or args[10] is None:
                row["permanent"] = True
                row["ttl_ms"] = None
            else:
                row["ttl_ms"] = max(int(row.get("ttl_ms") or 0), int(args[10]))
            if args[11] is not None:
                row["agent_label"] = args[11]
            return "UPDATE 1"
        if "UPDATE core.onboard_pins SET " in sql:
            fp, agent_uuid, csid, ttl_ms = args
            row = self.pins.get(fp)
            if (
                not self._is_live(self.pins, fp)
                or row["agent_uuid"] != agent_uuid
                or row["client_session_id"] != csid
            ):
                return "UPDATE 0"
            row["ttl_ms"] = max(int(row.get("ttl_ms") or 0), int(ttl_ms))
            return "UPDATE 1"
        if "UPDATE core.identity_anchors SET " in sql:
            fp, agent_uuid, sk, csid, ttl_ms = args
            row = self.anchors.get(fp)
            if not self._is_live(self.anchors, fp) or row["agent_uuid"] != agent_uuid:
                return "UPDATE 0"
            if sk:
                row["session_key"] = sk
            if csid:
                row["client_session_id"] = csid
            row["ttl_ms"] = max(int(row.get("ttl_ms") or 0), int(ttl_ms))
            return "UPDATE 1"
        if "INSERT INTO core.provider_cooldowns" in sql:
            host_id, reason, retry_after, source, failures, detail, recorded_at, ttl_ms = args
            if self._is_live(self.cooldowns, host_id):
                return "INSERT 0 0"
            self.cooldowns[host_id] = {
                "reason": reason,
                "retry_after": retry_after,
                "retry_after_source": source,
                "failures": failures,
                "detail": detail,
                "recorded_at": recorded_at,
                "ttl_ms": ttl_ms,
                "expired": False,
            }
            return "INSERT 0 1"
        raise AssertionError(f"Unexpected SQL: {sql}")


@pytest.mark.asyncio
async def test_migrates_all_four_families_reclaims_expired_skips_no_ttl_orphans():
    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    pg = _FakePGConn()

    u1 = str(uuid.uuid4())
    u2 = str(uuid.uuid4())

    # 1. OAuth state: fresh + no-TTL DCR fallback + live PG conflict + expired PG shadow row
    await r.set("unitares:oauth:client:dcr-1", '{"client_id":"dcr-1"}', ex=3600)
    await r.set("unitares:oauth:client:dcr-nottl", '{"client_id":"dcr-nottl"}')
    pg.oauth["client:dcr-live"] = {"value": '{"newer":"pg"}', "ttl_ms": 999999, "expired": False}
    await r.set("unitares:oauth:client:dcr-live", '{"older":"redis"}', ex=3600)
    pg.oauth["client:dcr-expired"] = {"value": '{"stale":"pg"}', "ttl_ms": 0, "expired": True}
    await r.set("unitares:oauth:client:dcr-expired", '{"live":"redis"}', ex=3600)

    # 2. Session bindings: TTL-bearing + expired shadow reclaim + permanent PG preserved +
    #    permanent TTL-less Redis key preserved (expires_at=NULL) + expired core.sessions orphan skipped
    await r.set(
        "session:agent-111111111111",
        json.dumps({
            "agent_id": u1,
            "public_agent_id": "Claude_20261228",
            "display_agent_id": "Claude_20261228",
            "label": "LazyMigrated",
            "bind_ip_ua": "127.0.0.1:abc",
            "spawn_reason": "explicit",
            "trajectory_required": True,
            "bind_count": 3,
            "bound_at": "2026-12-28T00:00:00Z",
        }),
        ex=1800,
    )
    pg.sessions["agent-expired-shadow"] = {"agent_uuid": u2, "expired": True, "permanent": False}
    await r.set(
        "session:agent-expired-shadow",
        json.dumps({"agent_id": u1, "display_agent_id": "LiveFromRedis"}),
        ex=1200,
    )
    pg.sessions["agent-perm-pg"] = {"agent_uuid": u2, "expired": False, "permanent": True}
    await r.set("session:agent-perm-pg", json.dumps({"agent_id": u2}), ex=1200)
    await r.set("session:perm-no-ttl", json.dumps({"agent_id": u1, "label": "PermanentAgent"}))  # PTTL=-1, no expired core.sessions -> migrated as permanent!
    pg.core_sessions["orphan-no-ttl"] = {"expired": True}
    await r.set("session:orphan-no-ttl", json.dumps({"agent_id": u2}))  # PTTL=-1 with expired core.sessions row -> skipped!
    await r.set("session:bad-non-uuid", json.dumps({"agent_id": "not-a-uuid"}), ex=600)
    await r.set("session:bad-json", "{broken", ex=600)

    # 3. Onboard pins: live + expired PG reclaim + TTL-less orphan skipped
    await r.set(
        "recent_onboard:ua:abcdef|claude",
        json.dumps({"agent_uuid": u1, "client_session_id": "agent-111111111111"}),
        ex=900,
    )
    pg.pins["ua:expired-pin"] = {"agent_uuid": u2, "client_session_id": "old", "expired": True}
    await r.set(
        "recent_onboard:ua:expired-pin",
        json.dumps({"agent_uuid": u1, "client_session_id": "fresh-from-redis"}),
        ex=900,
    )
    await r.set(
        "recent_onboard:ua:orphan-nottl",
        json.dumps({"agent_uuid": u1, "client_session_id": "orphan"}),
    )

    # 4. Identity anchors: live + TTL-less orphan skipped
    await r.set(
        "identity_anchor:ua:abcdef|claude",
        json.dumps({
            "agent_uuid": u1,
            "session_key": "agent-111111111111",
            "client_session_id": "agent-111111111111",
        }),
        ex=7200,
    )
    await r.set(
        "identity_anchor:ua:orphan-nottl",
        json.dumps({"agent_uuid": u1, "session_key": "orphan"}),
    )

    # 5. Provider cooldowns: live + expired PG reclaim + live PG preserved + TTL-less orphan + invalid payload
    await r.set(
        "unitares:host_cooldown:codex:host-adapter",
        json.dumps({
            "reason": "quota",
            "retry_after": 1999999999.0,
            "retry_after_source": "provider",
            "failures": 3,
            "detail": "rate limited",
            "recorded_at": 1999990000.0,
        }),
        ex=600,
    )
    pg.cooldowns["claude:expired-cd"] = {"reason": "old", "expired": True}
    await r.set(
        "unitares:host_cooldown:claude:expired-cd",
        json.dumps({
            "reason": "auth",
            "retry_after": 1999998888.0,
            "retry_after_source": "backoff",
            "failures": 2,
            "detail": "reclaimed",
            "recorded_at": 1999990001.0,
        }),
        ex=600,
    )
    pg.cooldowns["gemini:live-cd"] = {"reason": "newer-pg", "expired": False}
    await r.set(
        "unitares:host_cooldown:gemini:live-cd",
        json.dumps({
            "reason": "older-redis",
            "retry_after": 1999997777.0,
            "retry_after_source": "backoff",
            "failures": 1,
        }),
        ex=600,
    )
    await r.set(
        "unitares:host_cooldown:orphan-nottl",
        json.dumps({
            "reason": "quota",
            "retry_after": 1999996666.0,
            "retry_after_source": "backoff",
        }),
    )
    await r.set(
        "unitares:host_cooldown:bad-source",
        json.dumps({
            "reason": "quota",
            "retry_after": 1999995555.0,
            "retry_after_source": "invalid",
        }),
        ex=600,
    )

    # Dry-run with delete_migrated=True must neither write PG nor delete from Redis.
    dry = await mig.migrate_redis_to_postgres(r, pg, dry_run=True, delete_migrated=True)
    assert dry.dry_run is True
    assert dry.delete_migrated is False
    assert pg.executed == []
    assert dry.total_deleted_from_redis == 0
    assert await r.exists("session:agent-111111111111") == 1
    assert dry.families["oauth_state"].migrated == 3  # dcr-1, dcr-nottl, dcr-expired
    assert dry.families["oauth_state"].skipped_existing == 1  # dcr-live
    assert dry.families["session_bindings"].migrated == 3  # agent-1111..., agent-expired-shadow, perm-no-ttl
    assert dry.families["session_bindings"].skipped_existing == 1  # agent-perm-pg
    assert dry.families["session_bindings"].skipped_no_ttl == 1  # orphan-no-ttl (expired core.sessions)
    assert dry.families["session_bindings"].skipped_invalid == 2
    assert dry.families["onboard_pins"].migrated == 2
    assert dry.families["onboard_pins"].skipped_no_ttl == 1
    assert dry.families["identity_anchors"].migrated == 1
    assert dry.families["identity_anchors"].skipped_no_ttl == 1
    assert dry.families["provider_cooldowns"].migrated == 2  # codex, claude:expired-cd
    assert dry.families["provider_cooldowns"].skipped_existing == 1  # gemini:live-cd
    assert dry.families["provider_cooldowns"].skipped_no_ttl == 1  # orphan-nottl
    assert dry.families["provider_cooldowns"].skipped_invalid == 1  # bad-source

    # Apply without --delete-migrated: Redis keys stay intact, expired PG rows replaced.
    applied = await mig.migrate_redis_to_postgres(r, pg, dry_run=False, delete_migrated=False)
    assert applied.total_migrated == 11
    assert applied.total_deleted_from_redis == 0
    assert pg.oauth["client:dcr-live"]["value"] == '{"newer":"pg"}'  # live PG preserved
    assert pg.oauth["client:dcr-expired"]["value"] == '{"live":"redis"}'  # expired PG reclaimed
    assert pg.oauth["client:dcr-nottl"]["ttl_ms"] == mig.DEFAULT_OAUTH_TTL_MS
    assert pg.sessions["agent-expired-shadow"]["agent_uuid"] == u1  # expired PG reclaimed
    assert pg.sessions["agent-111111111111"]["agent_label"] == "LazyMigrated"
    assert pg.sessions["agent-perm-pg"]["agent_uuid"] == u2  # permanent PG preserved
    assert pg.sessions["perm-no-ttl"]["agent_uuid"] == u1  # permanent TTL-less Redis key preserved
    assert pg.sessions["perm-no-ttl"]["ttl_ms"] is None
    assert pg.sessions["perm-no-ttl"]["permanent"] is True
    assert pg.sessions["perm-no-ttl"]["agent_label"] == "PermanentAgent"
    assert "orphan-no-ttl" not in pg.sessions  # expired core.sessions orphan NOT migrated
    assert pg.pins["ua:expired-pin"]["client_session_id"] == "fresh-from-redis"
    assert "ua:orphan-nottl" not in pg.pins
    assert "ua:orphan-nottl" not in pg.anchors
    assert pg.cooldowns["codex:host-adapter"]["reason"] == "quota"
    assert pg.cooldowns["codex:host-adapter"]["retry_after_source"] == "provider"
    assert pg.cooldowns["codex:host-adapter"]["failures"] == 3
    assert pg.cooldowns["claude:expired-cd"]["detail"] == "reclaimed"
    assert pg.cooldowns["gemini:live-cd"]["reason"] == "newer-pg"  # live PG preserved
    assert "orphan-nottl" not in pg.cooldowns
    assert "bad-source" not in pg.cooldowns

    # Round-10 Codex #1 + Round-11 Codex #2 + Round-29 Codex #1 + Round-37 Claude [P2]:
    # all 5 family SQL statements (13 inserts + 1 same-owner live reconciliation
    # UPDATE for agent-perm-pg) plus 1 durable core.runtime_state reconciliation
    # marker upsert must use clock_timestamp() (never transaction-fixed now()).
    assert len(pg.executed) == 15
    assert pg.runtime_state.get("session_primary_mode") == "postgres_reconciled"
    seen_tables = set()
    for sql, _args in pg.executed:
        assert "clock_timestamp()" in sql, f"expected clock_timestamp() in SQL: {sql}"
        assert "now()" not in sql, f"transaction-fixed now() must not appear in SQL: {sql}"
        for tbl in (
            "core.oauth_state",
            "core.session_bindings",
            "core.onboard_pins",
            "core.identity_anchors",
            "core.provider_cooldowns",
        ):
            if tbl in sql:
                seen_tables.add(tbl)
    assert seen_tables == {
        "core.oauth_state",
        "core.session_bindings",
        "core.onboard_pins",
        "core.identity_anchors",
        "core.provider_cooldowns",
    }
    await r.aclose()


@pytest.mark.asyncio
async def test_provider_cooldowns_skips_gracefully_when_table_absent(capsys):
    """Round-11 Codex #2: on a pre-090 DB without core.provider_cooldowns, skip
    gracefully without deleting any unitares:host_cooldown:* Redis keys."""
    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    pg = _FakePGConn(has_provider_cooldowns=False)

    await r.set(
        "unitares:host_cooldown:codex:host-adapter",
        json.dumps({
            "reason": "quota",
            "retry_after": 1999999999.0,
            "retry_after_source": "provider",
            "failures": 1,
        }),
        ex=600,
    )

    report = await mig.migrate_redis_to_postgres(r, pg, dry_run=False, delete_migrated=True)
    assert report.families["provider_cooldowns"].scanned == 0
    assert report.families["provider_cooldowns"].migrated == 0
    assert report.written_pg_keys["provider_cooldowns"] == []
    assert report.processed_redis_keys == []
    assert await r.exists("unitares:host_cooldown:codex:host-adapter") == 1
    assert "core.provider_cooldowns table not present" in capsys.readouterr().err
    await r.aclose()


@pytest.mark.asyncio
async def test_delete_migrated_prevents_second_update_from_resurrecting_consumed_token():
    """Codex #1 + Claude #1: migrate with --delete-migrated -> consume/delete
    OAuth refresh token in PG -> run migration a second time -> consumed token
    must NOT be resurrected from Redis, and TTL-less orphans are also pruned."""
    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    pg = _FakePGConn()
    u1 = str(uuid.uuid4())

    await r.set("unitares:oauth:rt:refresh-1", '{"token":"live"}', ex=3600)
    await r.set("session:active-1", json.dumps({"agent_id": u1}), ex=1800)
    pg.core_sessions["orphan-nottl"] = {"expired": True}
    await r.set("session:orphan-nottl", json.dumps({"agent_id": u1}))  # PTTL=-1 orphan (expired core.sessions)

    # First cutover with --delete-migrated: migrates live keys & deletes processed keys from Redis.
    first = await mig.migrate_redis_to_postgres(r, pg, delete_migrated=True)
    assert first.families["oauth_state"].migrated == 1
    assert first.families["oauth_state"].deleted_from_redis == 1
    assert first.families["session_bindings"].migrated == 1
    assert first.families["session_bindings"].skipped_no_ttl == 1
    assert first.families["session_bindings"].deleted_from_redis == 2
    assert await r.exists("unitares:oauth:rt:refresh-1") == 0
    assert await r.exists("session:active-1") == 0
    assert await r.exists("session:orphan-nottl") == 0

    # Simulate post-cutover runtime consuming the refresh token and unbinding the session in PG.
    del pg.oauth["rt:refresh-1"]
    del pg.sessions["active-1"]

    # Second `unitares update` re-runs migration against the same Redis: NOTHING resurrects!
    second = await mig.migrate_redis_to_postgres(r, pg, delete_migrated=True)
    assert second.total_scanned == 0
    assert second.total_migrated == 0
    assert "rt:refresh-1" not in pg.oauth
    assert "active-1" not in pg.sessions
    await r.aclose()


@pytest.mark.asyncio
async def test_two_phase_copy_then_prune_preserves_redis_until_phase2(tmp_path):
    """Codex #1 + Claude #1: Phase 1 copies into PG and records processed keys
    WITHOUT modifying Redis (so rollback sees 100% intact Redis); Phase 2
    prunes ONLY those recorded keys once cutover succeeds."""
    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    pg = _FakePGConn()
    u1 = str(uuid.uuid4())

    await r.set("unitares:oauth:rt:refresh-2p", '{"token":"live"}', ex=3600)
    await r.set("session:active-2p", json.dumps({"agent_id": u1}), ex=1800)
    pg.core_sessions["orphan-2p"] = {"expired": True}
    await r.set("session:orphan-2p", json.dumps({"agent_id": u1}))  # PTTL=-1 expired orphan
    await r.set("session:invalid-2p", json.dumps({"agent_id": "non-uuid"}), ex=600)
    await r.set("unrelated:keep-me", "untouched", ex=600)

    # Phase 1: copy-only (delete_migrated=False) -> records keys, leaves Redis intact!
    phase1 = await mig.migrate_redis_to_postgres(r, pg, dry_run=False, delete_migrated=False)
    assert phase1.total_migrated == 2
    assert phase1.total_deleted_from_redis == 0
    assert sorted(phase1.processed_redis_keys) == sorted([
        "unitares:oauth:rt:refresh-2p",
        "session:active-2p",
        "session:orphan-2p",
    ])
    # Rollback safety: every key is still in Redis!
    for key in [
        "unitares:oauth:rt:refresh-2p",
        "session:active-2p",
        "session:orphan-2p",
        "session:invalid-2p",
        "unrelated:keep-me",
    ]:
        assert await r.exists(key) == 1

    keys_file = tmp_path / "migrated_keys.json"
    mig._write_keys_file(str(keys_file), phase1.processed_redis_keys)
    loaded = mig._load_keys_file(str(keys_file))
    assert loaded == phase1.processed_redis_keys

    # Phase 2 dry-run does not delete anything.
    dry_prune = await mig.delete_redis_keys(r, loaded, dry_run=True)
    assert dry_prune["requested"] == 3
    assert dry_prune["deleted_from_redis"] == 0
    assert dry_prune["existing_in_redis"] == 3
    assert await r.exists("unitares:oauth:rt:refresh-2p") == 1

    # Phase 2 apply: deletes ONLY the recorded keys, preserving invalid & unrelated keys!
    pruned = await mig.delete_redis_keys(r, loaded, dry_run=False)
    assert pruned == {"requested": 3, "deleted_from_redis": 3}
    assert await r.exists("unitares:oauth:rt:refresh-2p") == 0
    assert await r.exists("session:active-2p") == 0
    assert await r.exists("session:orphan-2p") == 0
    assert await r.exists("session:invalid-2p") == 1
    assert await r.exists("unrelated:keep-me") == 1

    # Plain newline keys file format is also accepted.
    txt_file = tmp_path / "keys.txt"
    txt_file.write_text("k1\n\nk2\n", encoding="utf-8")
    assert mig._load_keys_file(str(txt_file)) == ["k1", "k2"]

    # CLI refuses --write-migrated-keys-file combined with --dry-run.
    args = mig._build_parser().parse_args(["--dry-run", "--write-migrated-keys-file", str(keys_file)])
    assert await mig._run_cli(args) == 2

    # Phase-2 CLI with empty keys file succeeds without needing DB_POSTGRES_URL.
    empty_file = tmp_path / "empty.json"
    empty_file.write_text("[]\n", encoding="utf-8")
    empty_args = mig._build_parser().parse_args(["--delete-keys-file", str(empty_file)])
    assert await mig._run_cli(empty_args) == 0
    await r.aclose()


@pytest.mark.asyncio
async def test_rollback_revert_deletes_only_phase1_written_pg_keys_and_prevents_resurrection(tmp_path):
    """Claude #1: If cutover fails after Phase 1 and rolls back to the old
    Redis-backed release, reverting written_pg_keys removes ONLY rows written
    during Phase 1 (preserving pre-existing live PG rows and all Redis keys).
    Tokens revoked in Redis during rollback are NOT resurrected on retry."""
    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    pg = _FakePGConn()
    u1 = str(uuid.uuid4())

    # Pre-existing live PG OAuth row must NOT be touched by rollback revert.
    pg.oauth["client:preexisting-live"] = {"value": '{"pg":"live"}', "ttl_ms": 999999, "expired": False}
    await r.set("unitares:oauth:client:preexisting-live", '{"redis":"older"}', ex=3600)
    await r.set("unitares:oauth:rt:revoke-during-rollback", '{"token":"active"}', ex=3600)
    await r.set("session:s-rb", json.dumps({"agent_id": u1}), ex=1800)
    await r.set("recent_onboard:fp-rb", json.dumps({"agent_uuid": u1, "client_session_id": "s-rb"}), ex=900)
    await r.set("identity_anchor:fp-rb", json.dumps({"agent_uuid": u1, "session_key": "s-rb"}), ex=3600)
    await r.set(
        "unitares:host_cooldown:cd-rb",
        json.dumps({"reason": "quota", "retry_after": 1999999999.0, "retry_after_source": "provider"}),
        ex=600,
    )

    # Phase 1 copy-only: writes new keys, skips preexisting-live.
    phase1 = await mig.migrate_redis_to_postgres(r, pg, dry_run=False, delete_migrated=False)
    assert phase1.written_pg_keys == {
        "oauth_state": ["rt:revoke-during-rollback"],
        "session_bindings": ["s-rb"],
        "onboard_pins": ["fp-rb"],
        "identity_anchors": ["fp-rb"],
        "provider_cooldowns": ["cd-rb"],
    }
    assert "client:preexisting-live" not in phase1.written_pg_keys["oauth_state"]

    # Persist combined two-phase envelope and verify both loaders parse it.
    env_file = tmp_path / "staged.json"
    mig._write_keys_file(
        str(env_file),
        phase1.processed_redis_keys,
        written_pg_keys=phase1.written_pg_keys,
    )
    assert mig._load_keys_file(str(env_file)) == phase1.processed_redis_keys
    loaded_pg = mig._load_written_pg_keys_file(str(env_file))
    assert loaded_pg == phase1.written_pg_keys

    # Dry-run revert does not delete anything.
    dry_rev = await mig.revert_pg_keys(pg, loaded_pg, dry_run=True)
    assert dry_rev["total_requested"] == 5
    assert dry_rev["total_reverted"] == 0
    assert "rt:revoke-during-rollback" in pg.oauth
    assert "cd-rb" in pg.cooldowns

    # Rollback revert deletes ONLY Phase-1 written rows; preexisting live PG row and Redis stay intact!
    rev = await mig.revert_pg_keys(pg, loaded_pg, dry_run=False)
    assert rev["total_requested"] == 5
    assert rev["total_reverted"] == 5
    assert "client:preexisting-live" in pg.oauth
    assert "rt:revoke-during-rollback" not in pg.oauth
    assert "s-rb" not in pg.sessions
    assert "fp-rb" not in pg.pins
    assert "fp-rb" not in pg.anchors
    assert "cd-rb" not in pg.cooldowns
    assert await r.exists("unitares:oauth:rt:revoke-during-rollback") == 1
    assert await r.exists("unitares:host_cooldown:cd-rb") == 1

    # Old Redis-backed release runs during rollback and revokes the refresh token in Redis.
    await r.delete("unitares:oauth:rt:revoke-during-rollback")

    # Retry migration: revoked token is NOT resurrected in PG; live session migrates cleanly!
    retry = await mig.migrate_redis_to_postgres(r, pg, dry_run=False, delete_migrated=False)
    assert "rt:revoke-during-rollback" not in pg.oauth
    assert "s-rb" in pg.sessions
    assert retry.families["session_bindings"].migrated == 1

    # Empty revert file succeeds via CLI without needing DB_POSTGRES_URL.
    empty_rev = tmp_path / "empty_rev.json"
    empty_rev.write_text(json.dumps({"written_pg_keys": {}}), encoding="utf-8")
    assert await mig._run_cli(mig._build_parser().parse_args(["--revert-pg-keys-file", str(empty_rev)])) == 0
    await r.aclose()


@pytest.mark.asyncio
async def test_empty_redis_exits_cleanly_with_zero_counts():
    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    pg = _FakePGConn()

    report = await mig.migrate_redis_to_postgres(r, pg, dry_run=False)
    assert report.total_scanned == 0
    assert report.total_migrated == 0
    assert report.reconciled_marker_written is True
    assert len(pg.executed) == 1
    assert "core.runtime_state" in pg.executed[0][0]
    assert pg.runtime_state.get("session_primary_mode") == "postgres_reconciled"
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
        outer_tx = conn.transaction()
        await outer_tx.start()
        try:
            # Isolate live migration tests from any leftover rows in governance_test
            # (inner migrate_redis_to_postgres transactions run as PostgreSQL
            # SAVEPOINTs inside outer_tx, and outer_tx rolls back cleanly on exit).
            await conn.execute("DELETE FROM core.session_bindings")
            await conn.execute("DELETE FROM core.onboard_pins")
            await conn.execute("DELETE FROM core.identity_anchors")
            yield conn
        finally:
            await outer_tx.rollback()
            await conn.close()


@pytest.mark.asyncio
async def test_live_pg_migration_roundtrip_expired_reclaim_and_delete_migrated():
    """Verify real SQL inserts, expired-row reclaim, live-row preservation,
    TTL-less orphan skip, and --delete-migrated against governance_test."""
    tag = uuid.uuid4().hex[:10]
    u1 = str(uuid.uuid4())
    u2 = str(uuid.uuid4())
    oauth_key = f"client:mig-{tag}"
    oauth_exp_key = f"client:mig-exp-{tag}"
    sk = f"mig-sess-{tag}"
    sk_exp = f"mig-sess-exp-{tag}"
    perm_sk = f"mig-perm-{tag}"
    orphan_sk = f"mig-orphan-{tag}"
    fp = f"ua:mig-{tag}"
    fp_exp = f"ua:mig-exp-{tag}"
    cd_host = f"mig-host-{tag}"
    cd_exp_host = f"mig-host-exp-{tag}"
    cd_orphan_host = f"mig-host-orphan-{tag}"

    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    await r.set(f"unitares:oauth:{oauth_key}", '{"dcr":true}', ex=600)
    await r.set(f"unitares:oauth:{oauth_exp_key}", '{"reclaimed":true}', ex=600)
    await r.set(
        f"session:{sk}",
        json.dumps({"agent_id": u1, "bind_ip_ua": "1.2.3.4:fp", "label": "LazyLiveMigrated"}),
        ex=600,
    )
    await r.set(f"session:{sk_exp}", json.dumps({"agent_id": u1, "display_agent_id": "Fresh"}), ex=600)
    await r.set(f"session:{perm_sk}", json.dumps({"agent_id": u1, "label": "PermanentLive"}))  # PTTL=-1 permanent!
    await r.set(f"session:{orphan_sk}", json.dumps({"agent_id": u2}))  # PTTL=-1 with expired core.sessions row!
    await r.set(f"recent_onboard:{fp}", json.dumps({"agent_uuid": u1, "client_session_id": sk}), ex=600)
    await r.set(f"recent_onboard:{fp_exp}", json.dumps({"agent_uuid": u1, "client_session_id": "reclaimed-pin"}), ex=600)
    await r.set(f"identity_anchor:{fp}", json.dumps({"agent_uuid": u1, "session_key": sk, "client_session_id": sk}), ex=3600)
    await r.set(
        f"unitares:host_cooldown:{cd_host}",
        json.dumps({"reason": "quota", "retry_after": 1999999999.0, "retry_after_source": "provider", "failures": 2, "detail": "rl"}),
        ex=600,
    )
    await r.set(
        f"unitares:host_cooldown:{cd_exp_host}",
        json.dumps({"reason": "auth", "retry_after": 1999998888.0, "retry_after_source": "backoff", "failures": 4, "detail": "reclaimed-cd"}),
        ex=600,
    )
    await r.set(
        f"unitares:host_cooldown:{cd_orphan_host}",
        json.dumps({"reason": "quota", "retry_after": 1999997777.0, "retry_after_source": "backoff"}),
    )  # PTTL=-1 orphan

    async with _live_test_db_conn() as conn:
        try:
            # Pre-seed expired PG shadow rows that live Redis records MUST reclaim.
            await conn.execute(
                "INSERT INTO core.oauth_state (key, value, expires_at) "
                "VALUES ($1, '{\"expired\":true}', now() - INTERVAL '5 minutes')",
                oauth_exp_key,
            )
            await conn.execute(
                "INSERT INTO core.session_bindings (session_key, agent_uuid, display_agent_id, expires_at) "
                "VALUES ($1, $2, 'ExpiredShadow', now() - INTERVAL '5 minutes')",
                sk_exp, u2,
            )
            await conn.execute(
                "INSERT INTO core.onboard_pins (fingerprint, agent_uuid, client_session_id, expires_at) "
                "VALUES ($1, $2, 'expired-pin', now() - INTERVAL '5 minutes')",
                fp_exp, u2,
            )
            await conn.execute(
                "INSERT INTO core.provider_cooldowns (host_id, reason, retry_after, retry_after_source, failures, detail, recorded_at, expires_at) "
                "VALUES ($1, 'old', 100.0, 'backoff', 1, 'expired-cd', 0.0, now() - INTERVAL '5 minutes')",
                cd_exp_host,
            )
            # Pre-seed an expired core.sessions row for orphan_sk so its PTTL=-1
            # Redis key is treated as an expired orphan (matching _session_cleanup_pass),
            # while perm_sk (no expired core.sessions row) is preserved with expires_at IS NULL.
            await conn.execute(
                "INSERT INTO core.agents (id, api_key) VALUES ($1, 'test-key') ON CONFLICT (id) DO NOTHING",
                u2,
            )
            ident_id = await conn.fetchval(
                "INSERT INTO core.identities (agent_id, api_key_hash) VALUES ($1, 'test-hash') "
                "ON CONFLICT (agent_id) DO UPDATE SET api_key_hash = EXCLUDED.api_key_hash "
                "RETURNING identity_id",
                u2,
            )
            await conn.execute(
                "INSERT INTO core.sessions (session_id, identity_id, expires_at) "
                "VALUES ($1, $2, now() - INTERVAL '5 minutes')",
                orphan_sk, ident_id,
            )

            first = await mig.migrate_redis_to_postgres(r, conn, dry_run=False, delete_migrated=True)
            assert first.total_migrated == 10
            assert first.families["session_bindings"].migrated == 3  # sk, sk_exp, perm_sk
            assert first.families["session_bindings"].skipped_no_ttl == 1  # orphan_sk
            assert first.families["provider_cooldowns"].migrated == 2
            assert first.families["provider_cooldowns"].skipped_no_ttl == 1
            assert first.total_deleted_from_redis == 12  # 10 migrated + 2 orphans pruned

            # Verify live rows AND reclaimed expired shadow rows landed in PG.
            oauth_row = await conn.fetchrow(
                "SELECT value, expires_at FROM core.oauth_state WHERE key = $1", oauth_key
            )
            assert oauth_row["value"] == '{"dcr":true}'
            assert oauth_row["expires_at"] > datetime.now(timezone.utc)

            reclaimed_oauth = await conn.fetchrow(
                "SELECT value, expires_at FROM core.oauth_state WHERE key = $1", oauth_exp_key
            )
            assert reclaimed_oauth["value"] == '{"reclaimed":true}'
            assert reclaimed_oauth["expires_at"] > datetime.now(timezone.utc)

            reclaimed_sb = await conn.fetchrow(
                "SELECT agent_uuid, display_agent_id, expires_at FROM core.session_bindings WHERE session_key = $1",
                sk_exp,
            )
            assert reclaimed_sb["agent_uuid"] == u1
            assert reclaimed_sb["display_agent_id"] == "Fresh"
            assert reclaimed_sb["expires_at"] > datetime.now(timezone.utc)

            migrated_sb = await conn.fetchrow(
                "SELECT agent_uuid, agent_label FROM core.session_bindings WHERE session_key = $1",
                sk,
            )
            assert migrated_sb["agent_uuid"] == u1
            assert migrated_sb["agent_label"] == "LazyLiveMigrated"

            # Permanent TTL-less session (no expired core.sessions row) landed with expires_at IS NULL!
            perm_sb = await conn.fetchrow(
                "SELECT agent_uuid, agent_label, expires_at FROM core.session_bindings WHERE session_key = $1",
                perm_sk,
            )
            assert perm_sb["agent_uuid"] == u1
            assert perm_sb["agent_label"] == "PermanentLive"
            assert perm_sb["expires_at"] is None
            assert await r.exists(f"session:{perm_sk}") == 0

            # Orphan TTL-less session with expired core.sessions row was NOT inserted into PG and WAS deleted from Redis.
            assert await conn.fetchval(
                "SELECT count(*) FROM core.session_bindings WHERE session_key = $1", orphan_sk
            ) == 0
            assert await r.exists(f"session:{orphan_sk}") == 0

            reclaimed_pin = await conn.fetchrow(
                "SELECT agent_uuid, client_session_id, expires_at FROM core.onboard_pins WHERE fingerprint = $1",
                fp_exp,
            )
            assert reclaimed_pin["agent_uuid"] == u1
            assert reclaimed_pin["client_session_id"] == "reclaimed-pin"
            assert reclaimed_pin["expires_at"] > datetime.now(timezone.utc)

            cd_row = await conn.fetchrow(
                "SELECT reason, retry_after_source, failures, detail, expires_at FROM core.provider_cooldowns WHERE host_id = $1",
                cd_host,
            )
            assert cd_row["reason"] == "quota"
            assert cd_row["retry_after_source"] == "provider"
            assert cd_row["failures"] == 2
            assert cd_row["expires_at"] > datetime.now(timezone.utc)

            reclaimed_cd = await conn.fetchrow(
                "SELECT detail, failures, expires_at FROM core.provider_cooldowns WHERE host_id = $1",
                cd_exp_host,
            )
            assert reclaimed_cd["detail"] == "reclaimed-cd"
            assert reclaimed_cd["failures"] == 4
            assert reclaimed_cd["expires_at"] > datetime.now(timezone.utc)

            assert await conn.fetchval(
                "SELECT count(*) FROM core.provider_cooldowns WHERE host_id = $1", cd_orphan_host
            ) == 0
            assert await r.exists(f"unitares:host_cooldown:{cd_orphan_host}") == 0

            # Re-seed Redis with older OAuth value (plus matching live session/pin keys)
            # while PG rows are live -> live PG OAuth row MUST NOT be overwritten, and
            # all 10 Phase-1 rows remain intact for revert_pg_keys below!
            await conn.execute(
                "UPDATE core.oauth_state SET value = $2 WHERE key = $1", oauth_key, '{"newer":true}'
            )
            await r.set(f"unitares:oauth:{oauth_key}", '{"stale-redis":true}', ex=600)
            await r.set(f"session:{sk}", json.dumps({"agent_id": u1}), ex=600)
            await r.set(f"session:{sk_exp}", json.dumps({"agent_id": u1}), ex=600)
            await r.set(f"session:{perm_sk}", json.dumps({"agent_id": u1}))
            await r.set(f"recent_onboard:{fp}", json.dumps({"agent_uuid": u1, "client_session_id": sk}), ex=600)
            await r.set(f"recent_onboard:{fp_exp}", json.dumps({"agent_uuid": u1, "client_session_id": "reclaimed-pin"}), ex=600)
            await r.set(f"identity_anchor:{fp}", json.dumps({"agent_uuid": u1, "session_key": sk, "client_session_id": sk}), ex=3600)
            second = await mig.migrate_redis_to_postgres(r, conn, dry_run=False, delete_migrated=True)
            assert second.total_migrated == 0
            assert second.written_pg_keys["oauth_state"] == []
            assert second.families["oauth_state"].skipped_existing == 1
            assert await conn.fetchval("SELECT value FROM core.oauth_state WHERE key = $1", oauth_key) == '{"newer":true}'
            assert await r.exists(f"unitares:oauth:{oauth_key}") == 0

            # Live-PG rollback revert: removes ONLY first.written_pg_keys cleanly.
            rev = await mig.revert_pg_keys(conn, first.written_pg_keys, dry_run=False)
            assert rev["total_reverted"] == 10
            assert await conn.fetchval("SELECT count(*) FROM core.oauth_state WHERE key = $1", oauth_key) == 0
            assert await conn.fetchval("SELECT count(*) FROM core.session_bindings WHERE session_key = $1", sk) == 0
            assert await conn.fetchval("SELECT count(*) FROM core.session_bindings WHERE session_key = $1", perm_sk) == 0
            assert await conn.fetchval("SELECT count(*) FROM core.onboard_pins WHERE fingerprint = $1", fp) == 0
            assert await conn.fetchval("SELECT count(*) FROM core.identity_anchors WHERE fingerprint = $1", fp) == 0
            assert await conn.fetchval("SELECT count(*) FROM core.provider_cooldowns WHERE host_id = $1", cd_host) == 0
            assert await conn.fetchval("SELECT count(*) FROM core.provider_cooldowns WHERE host_id = $1", cd_exp_host) == 0
        finally:
            await conn.execute("DELETE FROM core.oauth_state WHERE key = ANY($1::text[])", [oauth_key, oauth_exp_key])
            await conn.execute("DELETE FROM core.session_bindings WHERE session_key = ANY($1::text[])", [sk, sk_exp, perm_sk, orphan_sk])
            await conn.execute("DELETE FROM core.sessions WHERE session_id = $1", orphan_sk)
            await conn.execute("DELETE FROM core.agents WHERE id = $1", u2)
            await conn.execute("DELETE FROM core.onboard_pins WHERE fingerprint = ANY($1::text[])", [fp, fp_exp])
            await conn.execute("DELETE FROM core.identity_anchors WHERE fingerprint = $1", fp)
            await conn.execute("DELETE FROM core.provider_cooldowns WHERE host_id = ANY($1::text[])", [cd_host, cd_exp_host, cd_orphan_host])
    await r.aclose()


def test_cli_exit_codes_distinguish_pre_commit_rollback_from_post_commit_failures(
    tmp_path, monkeypatch, capsys
):
    """Round-20 Codex #1:
    - Confirmed pre-commit rollback -> exit 3 (EXIT_PRE_COMMIT_ROLLBACK).
    - Rollback failure or commit failure -> exit 1 (ambiguous, NOT 3).
    - Post-commit connection close warning -> still exits 0.
    - Post-commit keys-file write error -> exits 1 (NOT 3)."""
    import asyncpg
    import redis.asyncio as aioredis

    class _FakeTx:
        def __init__(self, *, fail_commit=False, fail_rollback=False):
            self.fail_commit = fail_commit
            self.fail_rollback = fail_rollback
            self.started = False
            self.committed = False
            self.rolled_back = False

        async def start(self):
            self.started = True

        async def commit(self):
            if self.fail_commit:
                raise RuntimeError("commit network drop")
            self.committed = True

        async def rollback(self):
            if self.fail_rollback:
                raise RuntimeError("rollback network drop")
            self.rolled_back = True

    class _TxPGConn(_FakePGConn):
        def __init__(self, *, fail_execute=False, fail_commit=False, fail_rollback=False, fail_close=False):
            super().__init__()
            self.fail_execute = fail_execute
            self.fail_close = fail_close
            self.tx = _FakeTx(fail_commit=fail_commit, fail_rollback=fail_rollback)

        def transaction(self):
            return self.tx

        async def execute(self, sql: str, *args):
            if self.fail_execute:
                raise RuntimeError("mid-tx sql error")
            return await super().execute(sql, *args)

        async def close(self):
            if self.fail_close:
                raise RuntimeError("close hiccup")

    def _run_case(pg_conn, *, fail_redis_close=False, extra_args=None):
        fake_r = fakeredis.aioredis.FakeRedis(decode_responses=True)
        orig_aclose = fake_r.aclose

        async def _aclose():
            await orig_aclose()
            if fail_redis_close:
                raise RuntimeError("redis close hiccup")

        fake_r.aclose = _aclose

        async def _seed_and_connect(*_a, **_kw):
            await fake_r.set("unitares:oauth:rt:1", '{"v":1}', ex=600)
            return pg_conn

        monkeypatch.setattr(aioredis, "from_url", lambda *a, **kw: fake_r)
        monkeypatch.setattr(asyncpg, "connect", _seed_and_connect)
        argv = ["--redis-url", "redis://fake:6379/0", "--database-url", "postgresql://fake/db", "--json"]
        if extra_args:
            argv.extend(extra_args)
        return mig.main(argv)

    # 1. Pre-commit SQL error with clean rollback -> exit 3!
    pg1 = _TxPGConn(fail_execute=True)
    assert _run_case(pg1) == mig.EXIT_PRE_COMMIT_ROLLBACK
    assert pg1.tx.rolled_back is True
    assert pg1.tx.committed is False

    # 2. Pre-commit SQL error where rollback ALSO fails -> exit 1 (ambiguous, NOT 3!).
    pg2 = _TxPGConn(fail_execute=True, fail_rollback=True)
    assert _run_case(pg2) == 1

    # 3. Ambiguous error during COMMIT -> exit 1 (NOT 3!).
    pg3 = _TxPGConn(fail_commit=True)
    assert _run_case(pg3) == 1

    # 4. Post-commit close warnings do NOT convert committed migration into non-zero!
    pg4 = _TxPGConn(fail_close=True)
    capsys.readouterr()
    assert _run_case(pg4, fail_redis_close=True) == 0
    captured = capsys.readouterr()
    assert pg4.tx.committed is True
    assert "warning: PostgreSQL connection close failed" in captured.err
    assert "warning: Redis client close failed" in captured.err
    assert json.loads(captured.out)["total_migrated"] == 1

    # 5. Post-commit report write error -> exit 1 (NOT 3!).
    pg5 = _TxPGConn()
    blocked_path = tmp_path / "not_a_dir"
    blocked_path.write_text("file")
    assert _run_case(pg5, extra_args=["--write-migrated-keys-file", str(blocked_path / "sub.json")]) == 1
    assert pg5.tx.committed is True


@pytest.mark.parametrize("hang_op", ["scan", "get", "pttl", "delete"])
def test_stalled_redis_awaits_time_out_cleanly(monkeypatch, hang_op):
    """Round-22 Codex #3: every Redis await (scan/get/pttl/delete) is bounded
    by asyncio.wait_for(..., timeout=_REDIS_OP_TIMEOUT); pre-commit stalls
    roll back PG and exit 3 (EXIT_PRE_COMMIT_ROLLBACK), while post-commit
    delete stalls time out cleanly without hanging."""
    import asyncio
    import asyncpg
    import redis.asyncio as aioredis

    monkeypatch.setattr(mig, "_REDIS_OP_TIMEOUT", 0.05)

    class _StallTx:
        def __init__(self):
            self.committed = False
            self.rolled_back = False

        async def start(self):
            pass

        async def commit(self):
            self.committed = True

        async def rollback(self):
            self.rolled_back = True

    class _StallPG(_FakePGConn):
        def __init__(self):
            super().__init__()
            self.tx = _StallTx()

        def transaction(self):
            return self.tx

        async def close(self):
            pass

    class _HangingRedis:
        async def ping(self):
            return True

        async def scan(self, cursor=0, match="*", count=200):
            if hang_op == "scan":
                await asyncio.sleep(5.0)
            if match == f"{mig.OAUTH_PREFIX}*":
                return (0, [f"{mig.OAUTH_PREFIX}rt:stall"])
            return (0, [])

        async def get(self, key):
            if hang_op == "get":
                await asyncio.sleep(5.0)
            return '{"v":1}'

        async def pttl(self, key):
            if hang_op == "pttl":
                await asyncio.sleep(5.0)
            return 60000

        async def delete(self, *keys):
            if hang_op == "delete":
                await asyncio.sleep(5.0)
            return len(keys)

        async def aclose(self):
            pass

    pg_conn = _StallPG()
    fake_r = _HangingRedis()
    monkeypatch.setattr(aioredis, "from_url", lambda *a, **kw: fake_r)

    async def _connect(*_a, **_kw):
        return pg_conn

    monkeypatch.setattr(asyncpg, "connect", _connect)
    argv = ["--redis-url", "redis://fake:6379/0", "--database-url", "postgresql://fake/db"]
    if hang_op == "delete":
        argv.append("--delete-migrated")
    rc = mig.main(argv)
    if hang_op == "delete":
        assert rc == 1
        assert pg_conn.tx.committed is True
    else:
        assert rc == mig.EXIT_PRE_COMMIT_ROLLBACK
        assert pg_conn.tx.rolled_back is True
        assert pg_conn.tx.committed is False


@pytest.mark.parametrize(
    "conflict_family",
    ["session_bindings", "onboard_pins_uuid", "onboard_pins_csid", "identity_anchors"],
)
def test_owner_conflict_aborts_rolls_back_pg_exits_3_and_prunes_nothing(
    monkeypatch, capsys, conflict_family
):
    """Codex [P1] + Claude [P2] #2: when an unexpired PG shadow row disagrees on
    owner with a live Redis binding/pin/anchor, migration MUST record the
    conflict, warn on stderr, roll back PG cleanly without committing, exit with
    EXIT_PRE_COMMIT_ROLLBACK (3), and delete ZERO Redis keys (even with
    --delete-migrated)."""
    import asyncpg
    import redis.asyncio as aioredis

    u_pg = str(uuid.uuid4())
    u_redis = str(uuid.uuid4())

    class _Tx:
        def __init__(self):
            self.committed = False
            self.rolled_back = False

        async def start(self):
            pass

        async def commit(self):
            self.committed = True

        async def rollback(self):
            self.rolled_back = True

    class _TxPG(_FakePGConn):
        def __init__(self):
            super().__init__()
            self.tx = _Tx()

        def transaction(self):
            return self.tx

        async def close(self):
            pass

    pg_conn = _TxPG()
    fake_r = fakeredis.aioredis.FakeRedis(decode_responses=True)

    async def _seed_and_connect(*_a, **_kw):
        # Also seed a non-conflicting OAuth key to prove nothing is pruned on abort.
        await fake_r.set("unitares:oauth:rt:clean", '{"ok":true}', ex=600)
        if conflict_family == "session_bindings":
            pg_conn.sessions["s-conflict"] = {"agent_uuid": u_pg, "expired": False, "permanent": False}
            await fake_r.set("session:s-conflict", json.dumps({"agent_id": u_redis}), ex=600)
        elif conflict_family == "onboard_pins_uuid":
            pg_conn.pins["ua:pin-c"] = {"agent_uuid": u_pg, "client_session_id": "agent-same", "expired": False}
            await fake_r.set(
                "recent_onboard:ua:pin-c",
                json.dumps({"agent_uuid": u_redis, "client_session_id": "agent-same"}),
                ex=600,
            )
        elif conflict_family == "onboard_pins_csid":
            pg_conn.pins["ua:pin-csid"] = {"agent_uuid": u_pg, "client_session_id": "agent-pg", "expired": False}
            await fake_r.set(
                "recent_onboard:ua:pin-csid",
                json.dumps({"agent_uuid": u_pg, "client_session_id": "agent-redis"}),
                ex=600,
            )
        elif conflict_family == "identity_anchors":
            pg_conn.anchors["ua:anc-c"] = {"agent_uuid": u_pg, "expired": False}
            await fake_r.set(
                "identity_anchor:ua:anc-c",
                json.dumps({"agent_uuid": u_redis, "session_key": "agent-redis"}),
                ex=600,
            )
        return pg_conn

    monkeypatch.setattr(aioredis, "from_url", lambda *a, **kw: fake_r)
    monkeypatch.setattr(asyncpg, "connect", _seed_and_connect)

    rc = mig.main([
        "--redis-url", "redis://fake:6379/0",
        "--database-url", "postgresql://fake/db",
        "--delete-migrated",
    ])
    err = capsys.readouterr().err
    assert rc == mig.EXIT_CONFLICT_ROLLBACK
    assert mig.EXIT_CONFLICT_ROLLBACK == 4
    assert mig.EXIT_PRE_COMMIT_ROLLBACK == 3
    assert pg_conn.tx.rolled_back is True
    assert pg_conn.tx.committed is False
    assert "owner conflict" in err
    assert "--prefer-redis --delete-migrated" in err

    import asyncio

    async def _check_redis_intact():
        assert await fake_r.exists("unitares:oauth:rt:clean") == 1
        if conflict_family == "session_bindings":
            assert await fake_r.exists("session:s-conflict") == 1
        elif conflict_family == "onboard_pins_uuid":
            assert await fake_r.exists("recent_onboard:ua:pin-c") == 1
        elif conflict_family == "onboard_pins_csid":
            assert await fake_r.exists("recent_onboard:ua:pin-csid") == 1
        elif conflict_family == "identity_anchors":
            assert await fake_r.exists("identity_anchor:ua:anc-c") == 1
        await fake_r.aclose()

    asyncio.run(_check_redis_intact())


@pytest.mark.asyncio
async def test_live_pg_owner_conflict_rolls_back_all_writes_while_matching_owner_prunes():
    """Live PostgreSQL verification of Codex [P1] + Claude [P2] #2:
    1. Matching live PG rows across session_bindings, onboard_pins, and
       identity_anchors succeed as idempotent skipped_existing and prune Redis.
    2. Conflicting live PG row rolls back the entire PG transaction (including
       earlier clean inserts like oauth_state) and prunes ZERO Redis keys."""
    tag = uuid.uuid4().hex[:10]
    u_a = str(uuid.uuid4())
    u_b = str(uuid.uuid4())
    sk_match = f"mig-match-{tag}"
    fp_match = f"ua:mig-match-{tag}"
    sk_conflict = f"mig-conflict-{tag}"
    oauth_rollback = f"rt:mig-rb-{tag}"

    async with _live_test_db_conn() as conn:
        try:
            # 1. Matching live PG rows -> idempotent skipped_existing + pruned from Redis!
            await conn.execute(
                "INSERT INTO core.session_bindings (session_key, agent_uuid, expires_at) "
                "VALUES ($1, $2, now() + INTERVAL '10 minutes')",
                sk_match, u_a,
            )
            await conn.execute(
                "INSERT INTO core.onboard_pins (fingerprint, agent_uuid, client_session_id, expires_at) "
                "VALUES ($1, $2, $3, now() + INTERVAL '10 minutes')",
                fp_match, u_a, sk_match,
            )
            await conn.execute(
                "INSERT INTO core.identity_anchors (fingerprint, agent_uuid, session_key, client_session_id, expires_at) "
                "VALUES ($1, $2, $3, $3, now() + INTERVAL '10 minutes')",
                fp_match, u_a, sk_match,
            )

            r1 = fakeredis.aioredis.FakeRedis(decode_responses=True)
            await r1.set(f"session:{sk_match}", json.dumps({"agent_id": u_a}), ex=600)
            await r1.set(
                f"recent_onboard:{fp_match}",
                json.dumps({"agent_uuid": u_a, "client_session_id": sk_match}),
                ex=600,
            )
            await r1.set(
                f"identity_anchor:{fp_match}",
                json.dumps({"agent_uuid": u_a, "session_key": sk_match, "client_session_id": sk_match}),
                ex=600,
            )
            ok_report = await mig.migrate_redis_to_postgres(r1, conn, dry_run=False, delete_migrated=True)
            assert ok_report.conflicts == []
            assert ok_report.families["session_bindings"].skipped_existing == 1
            assert ok_report.families["onboard_pins"].skipped_existing == 1
            assert ok_report.families["identity_anchors"].skipped_existing == 1
            assert await r1.exists(f"session:{sk_match}") == 0
            assert await r1.exists(f"recent_onboard:{fp_match}") == 0
            assert await r1.exists(f"identity_anchor:{fp_match}") == 0
            await r1.aclose()

            # 2. Conflicting live PG row -> raises MigrationConflictError, rolls
            #    back oauth_rollback insert too, and preserves ALL Redis keys!
            await conn.execute("DELETE FROM core.session_bindings WHERE session_key = $1", sk_match)
            await conn.execute("DELETE FROM core.onboard_pins WHERE fingerprint = $1", fp_match)
            await conn.execute("DELETE FROM core.identity_anchors WHERE fingerprint = $1", fp_match)
            await conn.execute(
                "INSERT INTO core.session_bindings (session_key, agent_uuid, expires_at) "
                "VALUES ($1, $2, now() + INTERVAL '10 minutes')",
                sk_conflict, u_a,
            )
            r2 = fakeredis.aioredis.FakeRedis(decode_responses=True)
            await r2.set(f"unitares:oauth:{oauth_rollback}", '{"should":"rollback"}', ex=600)
            await r2.set(f"session:{sk_conflict}", json.dumps({"agent_id": u_b}), ex=600)

            with pytest.raises(mig.MigrationConflictError) as exc_info:
                await mig.migrate_redis_to_postgres(r2, conn, dry_run=False, delete_migrated=True)
            assert len(exc_info.value.conflicts) == 1
            assert exc_info.value.conflicts[0]["family"] == "session_bindings"
            assert exc_info.value.conflicts[0]["key"] == sk_conflict
            # PG transaction rolled back: oauth_rollback was NOT committed, sk_conflict unchanged.
            assert await conn.fetchval(
                "SELECT count(*) FROM core.oauth_state WHERE key = $1", oauth_rollback
            ) == 0
            assert await conn.fetchval(
                "SELECT agent_uuid FROM core.session_bindings WHERE session_key = $1", sk_conflict
            ) == u_a
            # Zero Redis keys deleted!
            assert await r2.exists(f"unitares:oauth:{oauth_rollback}") == 1
            assert await r2.exists(f"session:{sk_conflict}") == 1
            await r2.aclose()
        finally:
            await conn.execute("DELETE FROM core.oauth_state WHERE key = $1", oauth_rollback)
            await conn.execute("DELETE FROM core.session_bindings WHERE session_key = ANY($1::text[])", [sk_match, sk_conflict])
            await conn.execute("DELETE FROM core.onboard_pins WHERE fingerprint = $1", fp_match)
            await conn.execute("DELETE FROM core.identity_anchors WHERE fingerprint = $1", fp_match)


@pytest.mark.parametrize(
    "conflict_family",
    ["session_bindings", "onboard_pins_uuid", "onboard_pins_csid", "identity_anchors"],
)
def test_prefer_redis_overwrites_conflicting_shadow_rows_and_supports_dry_run(
    monkeypatch, capsys, conflict_family
):
    """Round-28 Claude [P2] #1: --prefer-redis explicitly resolves pre-cutover
    UNITARES_SESSION_MIRROR_SHADOW=1 owner conflicts by overwriting conflicting
    live PG shadow rows from Redis (recording overwritten_conflicts and
    overwritten_pg_keys, logging a clear notice, and supporting --dry-run)."""
    import asyncio
    import asyncpg
    import redis.asyncio as aioredis

    u_pg = str(uuid.uuid4())
    u_redis = str(uuid.uuid4())

    class _Tx:
        def __init__(self):
            self.committed = False
            self.rolled_back = False

        async def start(self):
            pass

        async def commit(self):
            self.committed = True

        async def rollback(self):
            self.rolled_back = True

    class _TxPG(_FakePGConn):
        def __init__(self):
            super().__init__()
            self.tx = _Tx()

        def transaction(self):
            return self.tx

        async def close(self):
            pass

    pg_conn = _TxPG()
    fake_r = fakeredis.aioredis.FakeRedis(decode_responses=True)

    async def _seed():
        if conflict_family == "session_bindings":
            pg_conn.sessions["s-pref"] = {"agent_uuid": u_pg, "expired": False, "permanent": False}
            await fake_r.set("session:s-pref", json.dumps({"agent_id": u_redis}), ex=600)
        elif conflict_family == "onboard_pins_uuid":
            pg_conn.pins["ua:pin-pref"] = {"agent_uuid": u_pg, "client_session_id": "agent-same", "expired": False}
            await fake_r.set(
                "recent_onboard:ua:pin-pref",
                json.dumps({"agent_uuid": u_redis, "client_session_id": "agent-same"}),
                ex=600,
            )
        elif conflict_family == "onboard_pins_csid":
            pg_conn.pins["ua:pin-csid-pref"] = {"agent_uuid": u_pg, "client_session_id": "agent-pg", "expired": False}
            await fake_r.set(
                "recent_onboard:ua:pin-csid-pref",
                json.dumps({"agent_uuid": u_pg, "client_session_id": "agent-redis"}),
                ex=600,
            )
        elif conflict_family == "identity_anchors":
            pg_conn.anchors["ua:anc-pref"] = {"agent_uuid": u_pg, "expired": False}
            await fake_r.set(
                "identity_anchor:ua:anc-pref",
                json.dumps({"agent_uuid": u_redis, "session_key": "agent-redis"}),
                ex=600,
            )

    asyncio.run(_seed())
    monkeypatch.setattr(aioredis, "from_url", lambda *a, **kw: fake_r)

    async def _connect(*_a, **_kw):
        return pg_conn

    monkeypatch.setattr(asyncpg, "connect", _connect)

    # 1. Dry-run reports overwritten_conflicts without mutating PG or Redis.
    rc_dry = mig.main([
        "--redis-url", "redis://fake:6379/0",
        "--database-url", "postgresql://fake/db",
        "--prefer-redis",
        "--dry-run",
        "--json",
    ])
    cap_dry = capsys.readouterr()
    assert rc_dry == 0
    dry_report = json.loads(cap_dry.out)
    assert dry_report["prefer_redis"] is True
    assert dry_report["total_overwritten_conflicts"] == 1
    assert dry_report["conflicts"] == []
    assert "notice: --prefer-redis overwriting conflicting live PostgreSQL row" in cap_dry.err

    # 2. Apply with --prefer-redis --delete-migrated overwrites PG and prunes Redis.
    rc_apply = mig.main([
        "--redis-url", "redis://fake:6379/0",
        "--database-url", "postgresql://fake/db",
        "--prefer-redis",
        "--delete-migrated",
        "--json",
    ])
    cap_apply = capsys.readouterr()
    assert rc_apply == 0
    assert pg_conn.tx.committed is True
    apply_report = json.loads(cap_apply.out)
    assert apply_report["prefer_redis"] is True
    assert apply_report["total_overwritten_conflicts"] == 1
    assert apply_report["total_deleted_from_redis"] == 1
    assert apply_report["conflicts"] == []

    if conflict_family == "session_bindings":
        assert pg_conn.sessions["s-pref"]["agent_uuid"] == u_redis
        assert apply_report["overwritten_pg_keys"]["session_bindings"] == ["s-pref"]
        assert apply_report["written_pg_keys"]["session_bindings"] == []
    elif conflict_family == "onboard_pins_uuid":
        assert pg_conn.pins["ua:pin-pref"]["agent_uuid"] == u_redis
        assert apply_report["overwritten_pg_keys"]["onboard_pins"] == ["ua:pin-pref"]
    elif conflict_family == "onboard_pins_csid":
        assert pg_conn.pins["ua:pin-csid-pref"]["client_session_id"] == "agent-redis"
        assert apply_report["overwritten_pg_keys"]["onboard_pins"] == ["ua:pin-csid-pref"]
    elif conflict_family == "identity_anchors":
        assert pg_conn.anchors["ua:anc-pref"]["agent_uuid"] == u_redis
        assert apply_report["overwritten_pg_keys"]["identity_anchors"] == ["ua:anc-pref"]

    asyncio.run(fake_r.aclose())


@pytest.mark.asyncio
async def test_live_pg_prefer_redis_overwrites_conflicting_shadow_rows_across_all_three_families():
    """Round-28 Claude [P2] #1 (live PostgreSQL): strict mode aborts with
    MigrationConflictError and rolls back; prefer_redis=True explicitly
    overwrites conflicting live PG shadow rows across session_bindings,
    onboard_pins, and identity_anchors while keeping matching live rows as
    skipped_existing."""
    tag = uuid.uuid4().hex[:10]
    u_pg = str(uuid.uuid4())
    u_redis = str(uuid.uuid4())
    sk_c = f"mig-pref-sb-{tag}"
    sk_m = f"mig-pref-match-{tag}"
    fp_c = f"ua:mig-pref-{tag}"

    async with _live_test_db_conn() as conn:
        try:
            # Seed conflicting live PG shadow rows + one matching live row.
            await conn.execute(
                "INSERT INTO core.session_bindings (session_key, agent_uuid, expires_at) "
                "VALUES ($1, $2, now() + INTERVAL '10 minutes')",
                sk_c, u_pg,
            )
            await conn.execute(
                "INSERT INTO core.session_bindings (session_key, agent_uuid, expires_at) "
                "VALUES ($1, $2, now() + INTERVAL '10 minutes')",
                sk_m, u_redis,
            )
            await conn.execute(
                "INSERT INTO core.onboard_pins (fingerprint, agent_uuid, client_session_id, expires_at) "
                "VALUES ($1, $2, 'agent-pg-stale', now() + INTERVAL '10 minutes')",
                fp_c, u_pg,
            )
            await conn.execute(
                "INSERT INTO core.identity_anchors (fingerprint, agent_uuid, session_key, client_session_id, expires_at) "
                "VALUES ($1, $2, 'agent-pg-stale', 'agent-pg-stale', now() + INTERVAL '10 minutes')",
                fp_c, u_pg,
            )

            r = fakeredis.aioredis.FakeRedis(decode_responses=True)
            await r.set(f"session:{sk_c}", json.dumps({"agent_id": u_redis, "label": "RedisWins"}), ex=600)
            await r.set(f"session:{sk_m}", json.dumps({"agent_id": u_redis}), ex=600)
            await r.set(
                f"recent_onboard:{fp_c}",
                json.dumps({"agent_uuid": u_redis, "client_session_id": sk_c}),
                ex=600,
            )
            await r.set(
                f"identity_anchor:{fp_c}",
                json.dumps({"agent_uuid": u_redis, "session_key": sk_c, "client_session_id": sk_c}),
                ex=600,
            )

            # 1. Default strict mode fails closed on all 3 conflicts.
            with pytest.raises(mig.MigrationConflictError) as exc_info:
                await mig.migrate_redis_to_postgres(r, conn, dry_run=False, delete_migrated=True)
            assert len(exc_info.value.conflicts) == 3
            assert "--prefer-redis --delete-migrated" in str(exc_info.value)

            # 2. Explicit prefer_redis=True overwrites all 3 conflicting shadow rows cleanly!
            rep = await mig.migrate_redis_to_postgres(
                r, conn, dry_run=False, delete_migrated=True, prefer_redis=True,
            )
            assert rep.conflicts == []
            assert rep.total_overwritten_conflicts == 3
            assert rep.families["session_bindings"].overwritten_conflicts == 1
            assert rep.families["session_bindings"].skipped_existing == 1
            assert rep.families["onboard_pins"].overwritten_conflicts == 1
            assert rep.families["identity_anchors"].overwritten_conflicts == 1
            assert rep.overwritten_pg_keys == {
                "session_bindings": [sk_c],
                "onboard_pins": [fp_c],
                "identity_anchors": [fp_c],
            }

            sb_row = await conn.fetchrow(
                "SELECT agent_uuid, agent_label FROM core.session_bindings WHERE session_key = $1",
                sk_c,
            )
            assert sb_row["agent_uuid"] == u_redis
            assert sb_row["agent_label"] == "RedisWins"
            pin_row = await conn.fetchrow(
                "SELECT agent_uuid, client_session_id FROM core.onboard_pins WHERE fingerprint = $1",
                fp_c,
            )
            assert pin_row["agent_uuid"] == u_redis
            assert pin_row["client_session_id"] == sk_c
            anc_row = await conn.fetchrow(
                "SELECT agent_uuid, session_key FROM core.identity_anchors WHERE fingerprint = $1",
                fp_c,
            )
            assert anc_row["agent_uuid"] == u_redis
            assert anc_row["session_key"] == sk_c

            # All 4 Redis keys pruned cleanly!
            assert await r.exists(f"session:{sk_c}") == 0
            assert await r.exists(f"session:{sk_m}") == 0
            assert await r.exists(f"recent_onboard:{fp_c}") == 0
            assert await r.exists(f"identity_anchor:{fp_c}") == 0
            await r.aclose()
        finally:
            await conn.execute("DELETE FROM core.session_bindings WHERE session_key = ANY($1::text[])", [sk_c, sk_m])
            await conn.execute("DELETE FROM core.onboard_pins WHERE fingerprint = $1", fp_c)
            await conn.execute("DELETE FROM core.identity_anchors WHERE fingerprint = $1", fp_c)


@pytest.mark.asyncio
async def test_same_owner_live_pg_shadow_rows_reconciled_before_redis_prune():
    """Round-29 Codex [P1] #1 (unit): when a live PG shadow row has the SAME
    owner as Redis, migration MUST reconcile authoritative Redis fields
    (bind_ip_ua, agent_label, spawn_reason, session_key, client_session_id) and
    longer sliding TTLs BEFORE pruning Redis — without adding pre-existing rows
    to written_pg_keys, and respecting --dry-run."""
    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    pg = _FakePGConn()
    u1 = str(uuid.uuid4())

    pg.sessions["s-same"] = {
        "agent_uuid": u1,
        "public_agent_id": "keep-pg-pub",
        "bind_ip_ua": "old-fp",
        "spawn_reason": "old-spawn",
        "agent_label": None,
        "ttl_ms": 60_000,
        "expired": False,
        "permanent": False,
    }
    pg.pins["ua:pin-same"] = {
        "agent_uuid": u1,
        "client_session_id": "s-same",
        "ttl_ms": 60_000,
        "expired": False,
    }
    pg.anchors["ua:anc-same"] = {
        "agent_uuid": u1,
        "session_key": "old-sk",
        "client_session_id": None,
        "ttl_ms": 60_000,
        "expired": False,
    }

    await r.set(
        "session:s-same",
        json.dumps({
            "agent_id": u1,
            "bind_ip_ua": "fresh-redis-fp",
            "label": "FreshRedisLabel",
            "spawn_reason": "fresh-spawn",
        }),
        ex=3600,
    )
    await r.set(
        "recent_onboard:ua:pin-same",
        json.dumps({"agent_uuid": u1, "client_session_id": "s-same"}),
        ex=3600,
    )
    await r.set(
        "identity_anchor:ua:anc-same",
        json.dumps({"agent_uuid": u1, "session_key": "s-same", "client_session_id": "s-same"}),
        ex=3600,
    )

    # Dry-run counts reconciliation without mutating PG or pruning Redis.
    dry = await mig.migrate_redis_to_postgres(r, pg, dry_run=True, delete_migrated=True)
    assert dry.total_reconciled_existing == 3
    assert pg.sessions["s-same"]["bind_ip_ua"] == "old-fp"
    assert pg.sessions["s-same"]["agent_label"] is None
    assert await r.exists("session:s-same") == 1

    # Apply reconciles all 3 tables BEFORE pruning Redis, and never adds to written_pg_keys.
    rep = await mig.migrate_redis_to_postgres(r, pg, dry_run=False, delete_migrated=True)
    assert rep.conflicts == []
    assert rep.total_reconciled_existing == 3
    assert rep.families["session_bindings"].reconciled_existing == 1
    assert rep.families["onboard_pins"].reconciled_existing == 1
    assert rep.families["identity_anchors"].reconciled_existing == 1
    assert rep.written_pg_keys["session_bindings"] == []
    assert rep.written_pg_keys["onboard_pins"] == []
    assert rep.written_pg_keys["identity_anchors"] == []

    # Reconciled values landed in PG (while PG-only non-null public_agent_id survived!).
    assert pg.sessions["s-same"]["bind_ip_ua"] == "fresh-redis-fp"
    assert pg.sessions["s-same"]["agent_label"] == "FreshRedisLabel"
    assert pg.sessions["s-same"]["spawn_reason"] == "fresh-spawn"
    assert pg.sessions["s-same"]["public_agent_id"] == "keep-pg-pub"
    assert pg.sessions["s-same"]["ttl_ms"] > 1_000_000
    assert pg.pins["ua:pin-same"]["ttl_ms"] > 1_000_000
    assert pg.anchors["ua:anc-same"]["session_key"] == "s-same"
    assert pg.anchors["ua:anc-same"]["client_session_id"] == "s-same"
    assert pg.anchors["ua:anc-same"]["ttl_ms"] > 1_000_000

    # Redis keys pruned cleanly after reconciliation.
    assert await r.exists("session:s-same") == 0
    assert await r.exists("recent_onboard:ua:pin-same") == 0
    assert await r.exists("identity_anchor:ua:anc-same") == 0
    await r.aclose()


@pytest.mark.asyncio
async def test_live_pg_same_owner_shadow_row_reconciled_before_pruning_redis():
    """Round-29 Codex [P1] #1 (live PostgreSQL): same-owner live PG shadow rows
    with older bind_ip_ua, shorter expires_at, and missing agent_label are
    reconciled with Redis's authoritative values (and longer TTL via GREATEST,
    preserving permanent NULL expiry) across session_bindings, onboard_pins,
    and identity_anchors BEFORE Redis keys are pruned — and are NOT added to
    written_pg_keys so rollback revert never deletes pre-existing rows."""
    tag = uuid.uuid4().hex[:10]
    u1 = str(uuid.uuid4())
    sk = f"mig-rec-sb-{tag}"
    sk_perm = f"mig-rec-perm-{tag}"
    fp = f"ua:mig-rec-{tag}"

    async with _live_test_db_conn() as conn:
        try:
            # Seed stale same-owner PG shadow rows (short 60s TTL, old fp, no label).
            await conn.execute(
                "INSERT INTO core.session_bindings "
                "(session_key, agent_uuid, public_agent_id, spawn_reason, bind_ip_ua, expires_at, agent_label) "
                "VALUES ($1, $2, 'pg-public-keep', 'old-spawn', '10.0.0.1:oldfp', "
                "now() + INTERVAL '60 seconds', NULL)",
                sk, u1,
            )
            # Permanent PG row (expires_at IS NULL) must stay permanent even if Redis has finite TTL.
            await conn.execute(
                "INSERT INTO core.session_bindings "
                "(session_key, agent_uuid, bind_ip_ua, expires_at, agent_label) "
                "VALUES ($1, $2, '10.0.0.1:perm-old', NULL, NULL)",
                sk_perm, u1,
            )
            await conn.execute(
                "INSERT INTO core.onboard_pins (fingerprint, agent_uuid, client_session_id, expires_at) "
                "VALUES ($1, $2, $3, now() + INTERVAL '60 seconds')",
                fp, u1, sk,
            )
            await conn.execute(
                "INSERT INTO core.identity_anchors "
                "(fingerprint, agent_uuid, session_key, client_session_id, expires_at) "
                "VALUES ($1, $2, 'stale-sk', NULL, now() + INTERVAL '60 seconds')",
                fp, u1,
            )

            short_sb_exp = await conn.fetchval(
                "SELECT expires_at FROM core.session_bindings WHERE session_key = $1", sk
            )
            short_pin_exp = await conn.fetchval(
                "SELECT expires_at FROM core.onboard_pins WHERE fingerprint = $1", fp
            )
            short_anc_exp = await conn.fetchval(
                "SELECT expires_at FROM core.identity_anchors WHERE fingerprint = $1", fp
            )

            r = fakeredis.aioredis.FakeRedis(decode_responses=True)
            await r.set(
                f"session:{sk}",
                json.dumps({
                    "agent_id": u1,
                    "bind_ip_ua": "10.0.0.2:newfp",
                    "label": "ReconciledLabel",
                    "spawn_reason": "reconciled-spawn",
                }),
                ex=3600,
            )
            await r.set(
                f"session:{sk_perm}",
                json.dumps({"agent_id": u1, "label": "PermLabel"}),
                ex=600,
            )
            await r.set(
                f"recent_onboard:{fp}",
                json.dumps({"agent_uuid": u1, "client_session_id": sk}),
                ex=3600,
            )
            await r.set(
                f"identity_anchor:{fp}",
                json.dumps({"agent_uuid": u1, "session_key": sk, "client_session_id": sk}),
                ex=3600,
            )

            rep = await mig.migrate_redis_to_postgres(r, conn, dry_run=False, delete_migrated=True)
            assert rep.conflicts == []
            assert rep.families["session_bindings"].reconciled_existing == 2
            assert rep.families["onboard_pins"].reconciled_existing == 1
            assert rep.families["identity_anchors"].reconciled_existing == 1
            # Pre-existing rows must NOT be queued for rollback deletion!
            assert sk not in rep.written_pg_keys["session_bindings"]
            assert sk_perm not in rep.written_pg_keys["session_bindings"]
            assert fp not in rep.written_pg_keys["onboard_pins"]
            assert fp not in rep.written_pg_keys["identity_anchors"]

            sb_after = await conn.fetchrow(
                "SELECT public_agent_id, spawn_reason, bind_ip_ua, agent_label, expires_at "
                "FROM core.session_bindings WHERE session_key = $1",
                sk,
            )
            assert sb_after["public_agent_id"] == "pg-public-keep"
            assert sb_after["spawn_reason"] == "reconciled-spawn"
            assert sb_after["bind_ip_ua"] == "10.0.0.2:newfp"
            assert sb_after["agent_label"] == "ReconciledLabel"
            assert sb_after["expires_at"] > short_sb_exp

            perm_after = await conn.fetchrow(
                "SELECT agent_label, expires_at FROM core.session_bindings WHERE session_key = $1",
                sk_perm,
            )
            assert perm_after["agent_label"] == "PermLabel"
            assert perm_after["expires_at"] is None

            pin_after = await conn.fetchval(
                "SELECT expires_at FROM core.onboard_pins WHERE fingerprint = $1", fp
            )
            assert pin_after > short_pin_exp

            anc_after = await conn.fetchrow(
                "SELECT session_key, client_session_id, expires_at "
                "FROM core.identity_anchors WHERE fingerprint = $1",
                fp,
            )
            assert anc_after["session_key"] == sk
            assert anc_after["client_session_id"] == sk
            assert anc_after["expires_at"] > short_anc_exp

            # Redis pruned cleanly after reconciliation.
            assert await r.exists(f"session:{sk}") == 0
            assert await r.exists(f"session:{sk_perm}") == 0
            assert await r.exists(f"recent_onboard:{fp}") == 0
            assert await r.exists(f"identity_anchor:{fp}") == 0
            await r.aclose()
        finally:
            await conn.execute(
                "DELETE FROM core.session_bindings WHERE session_key = ANY($1::text[])",
                [sk, sk_perm],
            )
            await conn.execute("DELETE FROM core.onboard_pins WHERE fingerprint = $1", fp)
            await conn.execute("DELETE FROM core.identity_anchors WHERE fingerprint = $1", fp)


@pytest.mark.asyncio
@pytest.mark.parametrize("family", ["session_bindings", "onboard_pins", "identity_anchors"])
async def test_reconcile_update_zero_rows_falls_through_to_expired_reclaim(family):
    """Round-30 Codex [P1] #2: if a matching-owner live PG row expires between
    initial SELECT and reconciliation UPDATE (returning 'UPDATE 0'), migration
    MUST NOT count reconciliation or prune Redis prematurely — it MUST fall
    through to the expired-row reclaim INSERT path (verifying 'INSERT 0 1')
    before queuing Redis deletion."""
    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    u1 = str(uuid.uuid4())

    class _ExpireMidReconcilePG(_FakePGConn):
        async def execute(self, sql: str, *args):
            if sql.startswith("UPDATE core.session_bindings SET "):
                # Simulate row expiring right between SELECT and UPDATE!
                self.sessions[args[0]]["expired"] = True
                return "UPDATE 0"
            if sql.startswith("UPDATE core.onboard_pins SET "):
                self.pins[args[0]]["expired"] = True
                return "UPDATE 0"
            if sql.startswith("UPDATE core.identity_anchors SET "):
                self.anchors[args[0]]["expired"] = True
                return "UPDATE 0"
            return await super().execute(sql, *args)

    pg = _ExpireMidReconcilePG()
    if family == "session_bindings":
        pg.sessions["s-exp-mid"] = {
            "agent_uuid": u1,
            "bind_ip_ua": "old-fp",
            "agent_label": None,
            "ttl_ms": 1,
            "expired": False,
            "permanent": False,
        }
        await r.set(
            "session:s-exp-mid",
            json.dumps({"agent_id": u1, "bind_ip_ua": "reclaimed-fp", "label": "ReclaimedLabel"}),
            ex=3600,
        )
    elif family == "onboard_pins":
        pg.pins["ua:pin-exp-mid"] = {
            "agent_uuid": u1,
            "client_session_id": "s-exp-mid",
            "ttl_ms": 1,
            "expired": False,
        }
        await r.set(
            "recent_onboard:ua:pin-exp-mid",
            json.dumps({"agent_uuid": u1, "client_session_id": "s-exp-mid"}),
            ex=3600,
        )
    else:
        pg.anchors["ua:anc-exp-mid"] = {
            "agent_uuid": u1,
            "session_key": "old-sk",
            "client_session_id": None,
            "ttl_ms": 1,
            "expired": False,
        }
        await r.set(
            "identity_anchor:ua:anc-exp-mid",
            json.dumps({"agent_uuid": u1, "session_key": "reclaimed-sk", "client_session_id": "reclaimed-sk"}),
            ex=3600,
        )

    rep = await mig.migrate_redis_to_postgres(r, pg, dry_run=False, delete_migrated=True)
    assert rep.conflicts == []
    assert rep.families[family].reconciled_existing == 0
    assert rep.families[family].skipped_existing == 0
    assert rep.families[family].migrated == 1
    assert rep.families[family].deleted_from_redis == 1
    if family == "session_bindings":
        assert rep.written_pg_keys["session_bindings"] == ["s-exp-mid"]
        assert pg.sessions["s-exp-mid"]["expired"] is False
        assert pg.sessions["s-exp-mid"]["bind_ip_ua"] == "reclaimed-fp"
        assert pg.sessions["s-exp-mid"]["agent_label"] == "ReclaimedLabel"
        assert await r.exists("session:s-exp-mid") == 0
    elif family == "onboard_pins":
        assert rep.written_pg_keys["onboard_pins"] == ["ua:pin-exp-mid"]
        assert pg.pins["ua:pin-exp-mid"]["expired"] is False
        assert pg.pins["ua:pin-exp-mid"]["ttl_ms"] > 1_000_000
        assert await r.exists("recent_onboard:ua:pin-exp-mid") == 0
    else:
        assert rep.written_pg_keys["identity_anchors"] == ["ua:anc-exp-mid"]
        assert pg.anchors["ua:anc-exp-mid"]["expired"] is False
        assert pg.anchors["ua:anc-exp-mid"]["session_key"] == "reclaimed-sk"
        assert await r.exists("identity_anchor:ua:anc-exp-mid") == 0
    await r.aclose()


@pytest.mark.parametrize("family", ["session_bindings", "onboard_pins", "identity_anchors"])
def test_unmatched_pg_only_shadow_rows_abort_strict_and_prune_under_prefer_redis(
    monkeypatch, capsys, family
):
    """Round-30 Codex [P1] #1 (unit): unmatched live PG-only shadow rows (e.g.
    pre-cutover SessionCache.unbind() leftovers absent from Redis) MUST abort
    strict mode with exit 3 (rolling back PG and pruning zero Redis keys), and
    MUST be deleted cleanly under --prefer-redis while preserving live Redis
    bindings (and counted without mutation under --prefer-redis --dry-run)."""
    import asyncio
    import asyncpg
    import redis.asyncio as aioredis

    u_live = str(uuid.uuid4())
    u_unbound = str(uuid.uuid4())

    class _Tx:
        def __init__(self):
            self.committed = False
            self.rolled_back = False

        async def start(self):
            pass

        async def commit(self):
            self.committed = True

        async def rollback(self):
            self.rolled_back = True

    class _TxPG(_FakePGConn):
        def __init__(self):
            super().__init__()
            self.tx = _Tx()

        def transaction(self):
            return self.tx

        async def close(self):
            pass

    pg_conn = _TxPG()
    fake_r = fakeredis.aioredis.FakeRedis(decode_responses=True)

    async def _seed():
        await fake_r.set("session:s-active", json.dumps({"agent_id": u_live}), ex=600)
        if family == "session_bindings":
            pg_conn.sessions["s-unbound-shadow"] = {
                "agent_uuid": u_unbound,
                "expired": False,
                "permanent": False,
            }
        elif family == "onboard_pins":
            pg_conn.pins["ua:pin-stale-shadow"] = {
                "agent_uuid": u_unbound,
                "client_session_id": "s-unbound-shadow",
                "expired": False,
            }
        else:
            pg_conn.anchors["ua:anc-stale-shadow"] = {
                "agent_uuid": u_unbound,
                "session_key": "s-unbound-shadow",
                "client_session_id": "s-unbound-shadow",
                "expired": False,
            }

    asyncio.run(_seed())
    monkeypatch.setattr(aioredis, "from_url", lambda *a, **kw: fake_r)

    async def _connect(*_a, **_kw):
        return pg_conn

    monkeypatch.setattr(asyncpg, "connect", _connect)

    # 1. Default strict mode fails closed with exit 3, rolls back, deletes nothing from Redis!
    rc_strict = mig.main([
        "--redis-url", "redis://fake:6379/0",
        "--database-url", "postgresql://fake/db",
        "--delete-migrated",
    ])
    err_strict = capsys.readouterr().err
    assert rc_strict == mig.EXIT_CONFLICT_ROLLBACK
    assert pg_conn.tx.rolled_back is True
    assert pg_conn.tx.committed is False
    assert "pg_only_shadow" in err_strict
    assert "--prefer-redis --delete-migrated" in err_strict
    assert asyncio.run(fake_r.exists("session:s-active")) == 1

    # Remove the rolled-back fake insert (mock _Tx doesn't revert in-memory dicts).
    pg_conn.sessions.pop("s-active", None)
    pg_conn.tx = _Tx()

    # 2. --prefer-redis --dry-run counts unmatched PG-only shadow row without mutating PG/Redis.
    rc_dry = mig.main([
        "--redis-url", "redis://fake:6379/0",
        "--database-url", "postgresql://fake/db",
        "--prefer-redis",
        "--dry-run",
        "--json",
    ])
    cap_dry = capsys.readouterr()
    assert rc_dry == 0
    dry_rep = json.loads(cap_dry.out)
    assert dry_rep["total_pruned_pg_only_shadow"] == 1
    assert dry_rep["families"][family]["pruned_pg_only_shadow"] == 1
    if family == "session_bindings":
        assert "s-unbound-shadow" in pg_conn.sessions
    elif family == "onboard_pins":
        assert "ua:pin-stale-shadow" in pg_conn.pins
    else:
        assert "ua:anc-stale-shadow" in pg_conn.anchors

    # 3. --prefer-redis --delete-migrated deletes stale PG-only shadow row & migrates live Redis key!
    pg_conn.tx = _Tx()
    rc_apply = mig.main([
        "--redis-url", "redis://fake:6379/0",
        "--database-url", "postgresql://fake/db",
        "--prefer-redis",
        "--delete-migrated",
        "--json",
    ])
    cap_apply = capsys.readouterr()
    assert rc_apply == 0
    assert pg_conn.tx.committed is True
    apply_rep = json.loads(cap_apply.out)
    assert apply_rep["total_pruned_pg_only_shadow"] == 1
    assert apply_rep["families"][family]["pruned_pg_only_shadow"] == 1
    assert "s-active" in pg_conn.sessions
    if family == "session_bindings":
        assert "s-unbound-shadow" not in pg_conn.sessions
        assert apply_rep["pruned_pg_only_keys"]["session_bindings"] == ["s-unbound-shadow"]
    elif family == "onboard_pins":
        assert "ua:pin-stale-shadow" not in pg_conn.pins
        assert apply_rep["pruned_pg_only_keys"]["onboard_pins"] == ["ua:pin-stale-shadow"]
    else:
        assert "ua:anc-stale-shadow" not in pg_conn.anchors
        assert apply_rep["pruned_pg_only_keys"]["identity_anchors"] == ["ua:anc-stale-shadow"]
    assert asyncio.run(fake_r.exists("session:s-active")) == 0
    asyncio.run(fake_r.aclose())


@pytest.mark.asyncio
async def test_live_pg_unmatched_pg_only_shadow_rows_abort_strict_and_prune_under_prefer_redis():
    """Round-30 Codex [P1] #1 (live PostgreSQL): unmatched live PG-only shadow
    rows in core.session_bindings and core.onboard_pins abort default strict
    mode (rolling back all writes & pruning zero Redis keys), and are pruned
    under prefer_redis=True while preserving live migrated/reconciled rows."""
    tag = uuid.uuid4().hex[:10]
    u_live = str(uuid.uuid4())
    u_stale = str(uuid.uuid4())
    sk_live = f"mig-pgonly-live-{tag}"
    sk_stale = f"mig-pgonly-stale-{tag}"
    fp_live = f"ua:mig-pgonly-live-{tag}"
    fp_stale = f"ua:mig-pgonly-stale-{tag}"

    async with _live_test_db_conn() as conn:
        # Seed unmatched live PG-only shadow rows (e.g. legacy unbind leftovers)
        # AND an already-expired PG-only row (must NOT trigger conflict).
        await conn.execute(
            "INSERT INTO core.session_bindings (session_key, agent_uuid, expires_at) "
            "VALUES ($1, $2, now() + INTERVAL '10 minutes')",
            sk_stale, u_stale,
        )
        await conn.execute(
            "INSERT INTO core.session_bindings (session_key, agent_uuid, expires_at) "
            "VALUES ($1, $2, now() - INTERVAL '5 minutes')",
            f"mig-pgonly-exp-{tag}", u_stale,
        )
        await conn.execute(
            "INSERT INTO core.onboard_pins (fingerprint, agent_uuid, client_session_id, expires_at) "
            "VALUES ($1, $2, $3, now() + INTERVAL '10 minutes')",
            fp_stale, u_stale, sk_stale,
        )
        await conn.execute(
            "INSERT INTO core.identity_anchors (fingerprint, agent_uuid, session_key, client_session_id, expires_at) "
            "VALUES ($1, $2, $3, $3, now() + INTERVAL '10 minutes')",
            fp_stale, u_stale, sk_stale,
        )

        r = fakeredis.aioredis.FakeRedis(decode_responses=True)
        await r.set(f"session:{sk_live}", json.dumps({"agent_id": u_live}), ex=600)
        await r.set(
            f"recent_onboard:{fp_live}",
            json.dumps({"agent_uuid": u_live, "client_session_id": sk_live}),
            ex=600,
        )
        await r.set(
            f"identity_anchor:{fp_live}",
            json.dumps({"agent_uuid": u_live, "session_key": sk_live, "client_session_id": sk_live}),
            ex=600,
        )

        # 1. Default strict mode aborts with MigrationConflictError (3 pg_only_shadow conflicts),
        #    rolls back sk_live / fp_live inserts cleanly, and deletes ZERO Redis keys!
        with pytest.raises(mig.MigrationConflictError) as exc_info:
            await mig.migrate_redis_to_postgres(r, conn, dry_run=False, delete_migrated=True)
        kinds = {(c["family"], c.get("conflict_kind"), c["key"]) for c in exc_info.value.conflicts}
        assert kinds == {
            ("session_bindings", "pg_only_shadow", sk_stale),
            ("onboard_pins", "pg_only_shadow", fp_stale),
            ("identity_anchors", "pg_only_shadow", fp_stale),
        }
        assert await conn.fetchval(
            "SELECT count(*) FROM core.session_bindings WHERE session_key = $1", sk_live
        ) == 0
        assert await conn.fetchval(
            "SELECT count(*) FROM core.onboard_pins WHERE fingerprint = $1", fp_live
        ) == 0
        assert await conn.fetchval(
            "SELECT count(*) FROM core.identity_anchors WHERE fingerprint = $1", fp_live
        ) == 0
        assert await r.exists(f"session:{sk_live}") == 1
        assert await r.exists(f"recent_onboard:{fp_live}") == 1
        assert await r.exists(f"identity_anchor:{fp_live}") == 1

        # 2. prefer_redis=True migrates live Redis rows AND prunes all 3 stale PG-only shadow rows!
        rep = await mig.migrate_redis_to_postgres(
            r, conn, dry_run=False, delete_migrated=True, prefer_redis=True,
        )
        assert rep.conflicts == []
        assert rep.total_pruned_pg_only_shadow == 3
        assert rep.pruned_pg_only_keys == {
            "session_bindings": [sk_stale],
            "onboard_pins": [fp_stale],
            "identity_anchors": [fp_stale],
        }
        assert await conn.fetchval(
            "SELECT agent_uuid FROM core.session_bindings WHERE session_key = $1", sk_live
        ) == u_live
        assert await conn.fetchval(
            "SELECT count(*) FROM core.session_bindings WHERE session_key = $1", sk_stale
        ) == 0
        assert await conn.fetchval(
            "SELECT agent_uuid FROM core.onboard_pins WHERE fingerprint = $1", fp_live
        ) == u_live
        assert await conn.fetchval(
            "SELECT count(*) FROM core.onboard_pins WHERE fingerprint = $1", fp_stale
        ) == 0
        assert await conn.fetchval(
            "SELECT agent_uuid FROM core.identity_anchors WHERE fingerprint = $1", fp_live
        ) == u_live
        assert await conn.fetchval(
            "SELECT count(*) FROM core.identity_anchors WHERE fingerprint = $1", fp_stale
        ) == 0
        assert await r.exists(f"session:{sk_live}") == 0
        assert await r.exists(f"recent_onboard:{fp_live}") == 0
        assert await r.exists(f"identity_anchor:{fp_live}") == 0
        await r.aclose()


@pytest.mark.asyncio
async def test_prefer_postgres_preserves_pg_and_pg_only_rows_and_rejects_mutual_exclusion(capsys):
    """Round-33 Codex [P1] #1 + Claude [P1] #1 (unit): --prefer-postgres treats
    every live PG row and PG-only row as authoritative (untouched), migrates
    remaining Redis-only keys, stages/prunes stale Redis keys, and is mutually
    exclusive with --prefer-redis."""
    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    pg = _FakePGConn()
    u_pg = str(uuid.uuid4())
    u_redis = str(uuid.uuid4())

    # Mutual exclusion in both Python API and CLI.
    with pytest.raises(ValueError, match="mutually exclusive"):
        await mig.migrate_redis_to_postgres(r, pg, prefer_redis=True, prefer_postgres=True)
    rc_bad = await mig._run_cli(mig._build_parser().parse_args(["--prefer-redis", "--prefer-postgres"]))
    assert rc_bad == 2
    assert "mutually exclusive" in capsys.readouterr().err

    # Seed authoritative live PG rows (conflicting owner, same owner with newer PG
    # metadata, and PG-only rows absent from Redis).
    pg.sessions["s-conflict"] = {"agent_uuid": u_pg, "bind_ip_ua": "pg-fp", "expired": False, "permanent": False}
    pg.sessions["s-pg-only"] = {"agent_uuid": u_pg, "bind_ip_ua": "pg-only-fp", "expired": False, "permanent": False}
    pg.pins["ua:pin-conflict"] = {"agent_uuid": u_pg, "client_session_id": "s-pg", "ttl_ms": 900_000, "expired": False}
    pg.pins["ua:pin-pg-only"] = {"agent_uuid": u_pg, "client_session_id": "s-pg-only", "ttl_ms": 900_000, "expired": False}
    pg.anchors["ua:anc-conflict"] = {"agent_uuid": u_pg, "session_key": "s-pg", "ttl_ms": 900_000, "expired": False}

    # Seed conflicting Redis copies + Redis-only keys absent from PG.
    await r.set("session:s-conflict", json.dumps({"agent_id": u_redis, "bind_ip_ua": "stale-redis-fp"}), ex=600)
    await r.set("session:s-redis-only", json.dumps({"agent_id": u_redis, "label": "RedisOnly"}), ex=600)
    await r.set("recent_onboard:ua:pin-conflict", json.dumps({"agent_uuid": u_redis, "client_session_id": "s-redis"}), ex=600)
    await r.set("recent_onboard:ua:pin-redis-only", json.dumps({"agent_uuid": u_redis, "client_session_id": "s-redis-only"}), ex=600)
    await r.set("identity_anchor:ua:anc-conflict", json.dumps({"agent_uuid": u_redis, "session_key": "s-redis"}), ex=600)
    await r.set("identity_anchor:ua:anc-redis-only", json.dumps({"agent_uuid": u_redis, "session_key": "s-redis-only"}), ex=600)
    await r.set("unitares:oauth:rt:legacy-only", '{"token":"keep"}', ex=600)

    rep = await mig.migrate_redis_to_postgres(r, pg, dry_run=False, delete_migrated=True, prefer_postgres=True)
    assert rep.prefer_postgres is True
    assert rep.conflicts == []
    assert rep.total_pruned_pg_only_shadow == 0
    assert rep.total_overwritten_conflicts == 0

    # Authoritative PG rows and PG-only rows untouched!
    assert pg.sessions["s-conflict"]["agent_uuid"] == u_pg
    assert pg.sessions["s-conflict"]["bind_ip_ua"] == "pg-fp"
    assert pg.sessions["s-pg-only"]["agent_uuid"] == u_pg
    assert pg.pins["ua:pin-conflict"]["agent_uuid"] == u_pg
    assert pg.pins["ua:pin-pg-only"]["agent_uuid"] == u_pg
    assert pg.anchors["ua:anc-conflict"]["agent_uuid"] == u_pg

    # Redis-only keys migrated cleanly!
    assert pg.sessions["s-redis-only"]["agent_uuid"] == u_redis
    assert pg.pins["ua:pin-redis-only"]["agent_uuid"] == u_redis
    assert pg.anchors["ua:anc-redis-only"]["agent_uuid"] == u_redis
    assert "rt:legacy-only" in pg.oauth

    # All processed Redis keys pruned cleanly!
    for key in (
        "session:s-conflict",
        "session:s-redis-only",
        "recent_onboard:ua:pin-conflict",
        "recent_onboard:ua:pin-redis-only",
        "identity_anchor:ua:anc-conflict",
        "identity_anchor:ua:anc-redis-only",
        "unitares:oauth:rt:legacy-only",
    ):
        assert await r.exists(key) == 0
    await r.aclose()


@pytest.mark.asyncio
async def test_live_pg_prefer_postgres_keeps_authoritative_pg_rows_and_imports_redis_only():
    """Round-33 Codex [P1] #1 + Claude [P1] #1 (live PostgreSQL): detaching
    optional Redis from a PG-primary host with prefer_postgres=True keeps all
    live PG and PG-only rows untouched, imports remaining Redis-only keys, and
    prunes Redis cleanly."""
    tag = uuid.uuid4().hex[:10]
    u_pg = str(uuid.uuid4())
    u_redis = str(uuid.uuid4())
    sk_conflict = f"mig-pp-conf-{tag}"
    sk_pg_only = f"mig-pp-pgonly-{tag}"
    sk_redis_only = f"mig-pp-ronly-{tag}"
    fp_conflict = f"ua:mig-pp-conf-{tag}"
    fp_pg_only = f"ua:mig-pp-pgonly-{tag}"
    fp_redis_only = f"ua:mig-pp-ronly-{tag}"
    oauth_only = f"rt:mig-pp-{tag}"

    async with _live_test_db_conn() as conn:
        await conn.execute(
            "INSERT INTO core.session_bindings (session_key, agent_uuid, bind_ip_ua, agent_label, expires_at) "
            "VALUES ($1, $2, 'pg-auth-fp', 'PGAuth', now() + INTERVAL '10 minutes')",
            sk_conflict, u_pg,
        )
        await conn.execute(
            "INSERT INTO core.session_bindings (session_key, agent_uuid, expires_at) "
            "VALUES ($1, $2, now() + INTERVAL '10 minutes')",
            sk_pg_only, u_pg,
        )
        await conn.execute(
            "INSERT INTO core.onboard_pins (fingerprint, agent_uuid, client_session_id, expires_at) "
            "VALUES ($1, $2, $3, now() + INTERVAL '10 minutes')",
            fp_conflict, u_pg, sk_conflict,
        )
        await conn.execute(
            "INSERT INTO core.onboard_pins (fingerprint, agent_uuid, client_session_id, expires_at) "
            "VALUES ($1, $2, $3, now() + INTERVAL '10 minutes')",
            fp_pg_only, u_pg, sk_pg_only,
        )
        await conn.execute(
            "INSERT INTO core.identity_anchors (fingerprint, agent_uuid, session_key, client_session_id, expires_at) "
            "VALUES ($1, $2, $3, $3, now() + INTERVAL '10 minutes')",
            fp_conflict, u_pg, sk_conflict,
        )

        r = fakeredis.aioredis.FakeRedis(decode_responses=True)
        await r.set(f"session:{sk_conflict}", json.dumps({"agent_id": u_redis, "bind_ip_ua": "stale-fp"}), ex=600)
        await r.set(f"session:{sk_redis_only}", json.dumps({"agent_id": u_redis, "label": "ImportedFromRedis"}), ex=600)
        await r.set(f"recent_onboard:{fp_conflict}", json.dumps({"agent_uuid": u_redis, "client_session_id": "stale"}), ex=600)
        await r.set(f"recent_onboard:{fp_redis_only}", json.dumps({"agent_uuid": u_redis, "client_session_id": sk_redis_only}), ex=600)
        await r.set(f"identity_anchor:{fp_conflict}", json.dumps({"agent_uuid": u_redis, "session_key": "stale"}), ex=600)
        await r.set(f"identity_anchor:{fp_redis_only}", json.dumps({"agent_uuid": u_redis, "session_key": sk_redis_only}), ex=600)
        await r.set(f"unitares:oauth:{oauth_only}", '{"token":"live"}', ex=600)

        rep = await mig.migrate_redis_to_postgres(
            r, conn, dry_run=False, delete_migrated=True, prefer_postgres=True,
        )
        assert rep.conflicts == []
        assert rep.total_pruned_pg_only_shadow == 0
        assert rep.total_overwritten_conflicts == 0
        assert rep.families["session_bindings"].skipped_existing == 1
        assert rep.families["session_bindings"].migrated == 1
        assert rep.families["onboard_pins"].skipped_existing == 1
        assert rep.families["onboard_pins"].migrated == 1
        assert rep.families["identity_anchors"].skipped_existing == 1
        assert rep.families["identity_anchors"].migrated == 1
        assert rep.families["oauth_state"].migrated == 1

        # Authoritative PG rows untouched!
        row_conf = await conn.fetchrow(
            "SELECT agent_uuid, bind_ip_ua, agent_label FROM core.session_bindings WHERE session_key = $1",
            sk_conflict,
        )
        assert row_conf["agent_uuid"] == u_pg
        assert row_conf["bind_ip_ua"] == "pg-auth-fp"
        assert row_conf["agent_label"] == "PGAuth"
        assert await conn.fetchval(
            "SELECT agent_uuid FROM core.session_bindings WHERE session_key = $1", sk_pg_only
        ) == u_pg
        assert await conn.fetchval(
            "SELECT agent_uuid FROM core.onboard_pins WHERE fingerprint = $1", fp_pg_only
        ) == u_pg
        assert await conn.fetchval(
            "SELECT agent_uuid FROM core.identity_anchors WHERE fingerprint = $1", fp_conflict
        ) == u_pg

        # Redis-only rows imported!
        assert await conn.fetchval(
            "SELECT agent_uuid FROM core.session_bindings WHERE session_key = $1", sk_redis_only
        ) == u_redis
        assert await conn.fetchval(
            "SELECT agent_uuid FROM core.onboard_pins WHERE fingerprint = $1", fp_redis_only
        ) == u_redis
        assert await conn.fetchval(
            "SELECT agent_uuid FROM core.identity_anchors WHERE fingerprint = $1", fp_redis_only
        ) == u_redis
        assert await conn.fetchval(
            "SELECT value FROM core.oauth_state WHERE key = $1", oauth_only
        ) == '{"token":"live"}'

        # All Redis keys pruned!
        assert await r.exists(f"session:{sk_conflict}") == 0
        assert await r.exists(f"session:{sk_redis_only}") == 0
        assert await r.exists(f"unitares:oauth:{oauth_only}") == 0
        await r.aclose()


def test_open_redis_client_supports_explicit_url_sentinel_and_env(monkeypatch):
    """Round-34 Codex [P2]: _open_redis_client honors explicit --redis-url,
    else REDIS_SENTINEL_HOSTS + REDIS_SENTINEL_MASTER via Sentinel, else REDIS_URL."""
    seen: list[tuple] = []

    class _FakeSentinel:
        def __init__(self, hosts, **kwargs):
            seen.append(("sentinel_init", hosts, kwargs))

        def master_for(self, master_name, **kwargs):
            seen.append(("master_for", master_name, kwargs))
            return ("sentinel-master", master_name)

    class _FakeAioredis:
        Sentinel = _FakeSentinel

        @staticmethod
        def from_url(url, **kwargs):
            seen.append(("from_url", url, kwargs))
            return ("url-client", url)

    # 1. Explicit --redis-url wins over env.
    monkeypatch.setenv("REDIS_SENTINEL_HOSTS", "sentinel1:26379")
    monkeypatch.setenv("REDIS_URL", "redis://env-redis:6379/0")
    c1 = mig._open_redis_client(_FakeAioredis, "redis://external-redis:6380/2")
    assert c1 == ("url-client", "redis://external-redis:6380/2")

    # 2. No explicit --redis-url + REDIS_SENTINEL_HOSTS -> Sentinel master.
    seen.clear()
    monkeypatch.setenv("REDIS_SENTINEL_HOSTS", "s1:26379, s2")
    monkeypatch.setenv("REDIS_SENTINEL_MASTER", "unitares-ha")
    c2 = mig._open_redis_client(_FakeAioredis, None)
    assert c2 == ("sentinel-master", "unitares-ha")
    assert seen[0][0] == "sentinel_init"
    assert seen[0][1] == [("s1", 26379), ("s2", 26379)]
    assert seen[1][0] == "master_for"
    assert seen[1][1] == "unitares-ha"

    # 3. No explicit --redis-url and no Sentinel -> REDIS_URL env.
    seen.clear()
    monkeypatch.delenv("REDIS_SENTINEL_HOSTS", raising=False)
    monkeypatch.delenv("REDIS_SENTINEL_MASTER", raising=False)
    c3 = mig._open_redis_client(_FakeAioredis, None)
    assert c3 == ("url-client", "redis://env-redis:6379/0")


@pytest.mark.asyncio
async def test_reconciled_marker_written_atomically_and_reverted_on_rollback(tmp_path):
    """Round-37 Claude [P2]: migration records session_primary_mode='postgres_reconciled'
    in core.runtime_state atomically (reconciled_marker_written=True on first run,
    False when already reconciled), leaves it absent on dry-run/conflict, and
    --revert-pg-keys-file deletes it cleanly when reconciled_marker_written=True."""
    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    pg = _FakePGConn()

    # 1. Dry-run never writes marker.
    rep_dry = await mig.migrate_redis_to_postgres(r, pg, dry_run=True)
    assert rep_dry.reconciled_marker_written is False
    assert "session_primary_mode" not in pg.runtime_state

    # 2. Live migration writes marker and reports reconciled_marker_written=True.
    rep1 = await mig.migrate_redis_to_postgres(r, pg, dry_run=False)
    assert rep1.reconciled_marker_written is True
    assert rep1.to_dict()["reconciled_marker_written"] is True
    assert pg.runtime_state.get("session_primary_mode") == "postgres_reconciled"

    # 3. Second migration sees existing marker -> reconciled_marker_written=False.
    rep2 = await mig.migrate_redis_to_postgres(r, pg, dry_run=False)
    assert rep2.reconciled_marker_written is False

    # 4. Keys file persists reconciled_marker_written and revert_pg_keys clears it!
    keys_file = tmp_path / "staged.json"
    mig._write_keys_file(
        str(keys_file),
        rep1.processed_redis_keys,
        written_pg_keys=rep1.written_pg_keys,
        reconciled_marker_written=rep1.reconciled_marker_written,
    )
    loaded_keys, loaded_marker = mig._load_revert_payload_file(str(keys_file))
    assert loaded_marker is True
    rev = await mig.revert_pg_keys(
        pg, loaded_keys, dry_run=False, revert_reconciled_marker=loaded_marker
    )
    assert rev["reconciled_marker_reverted"] is True
    assert "session_primary_mode" not in pg.runtime_state
    await r.aclose()


@pytest.mark.asyncio
async def test_live_pg_migration_respects_session_tombstones_without_pg_only_shadow_conflict():
    """Round-41 Codex [P1] (live PostgreSQL): live NIL-UUID unbind tombstones in
    core.session_bindings are excluded from pg_only_shadow detection, prevent
    stale Redis session:* keys from being resurrected, and stage stale Redis
    keys for deletion under --delete-migrated."""
    sk_with_redis = f"mig-tomb-redis-{uuid.uuid4().hex[:8]}"
    sk_pg_only = f"mig-tomb-only-{uuid.uuid4().hex[:8]}"
    stale_uuid = str(uuid.uuid4())
    tomb_uuid = mig.SESSION_UNBOUND_TOMBSTONE_UUID

    async with _live_test_db_conn() as conn:
        # Ensure clean slate for any pre-existing session_bindings inside outer tx
        await conn.execute("DELETE FROM core.session_bindings")
        await conn.execute("DELETE FROM core.onboard_pins")
        await conn.execute("DELETE FROM core.identity_anchors")
        await conn.execute(
            "INSERT INTO core.session_bindings (session_key, agent_uuid, bound_at, expires_at) "
            "VALUES ($1, $3, now(), now() + INTERVAL '1 hour'), "
            "       ($2, $3, now(), now() + INTERVAL '1 hour')",
            sk_with_redis,
            sk_pg_only,
            tomb_uuid,
        )

        r = fakeredis.aioredis.FakeRedis(decode_responses=True)
        await r.set(
            f"session:{sk_with_redis}",
            json.dumps({"agent_id": stale_uuid, "display_agent_id": "StaleUnbound"}),
            ex=3600,
        )

        # Strict mode (prefer_redis=False, prefer_postgres=False) + delete_migrated=True:
        # MUST succeed with ZERO conflicts (no pg_only_shadow on sk_pg_only, no owner
        # conflict on sk_with_redis), preserve both tombstones, and prune stale Redis!
        report = await mig.migrate_redis_to_postgres(
            r, conn, dry_run=False, delete_migrated=True,
        )
        assert report.families["session_bindings"].skipped_existing == 1
        assert report.families["session_bindings"].migrated == 0
        assert report.families["session_bindings"].deleted_from_redis == 1
        assert await r.exists(f"session:{sk_with_redis}") == 0

        row1 = await conn.fetchrow(
            "SELECT agent_uuid FROM core.session_bindings WHERE session_key = $1",
            sk_with_redis,
        )
        row2 = await conn.fetchrow(
            "SELECT agent_uuid FROM core.session_bindings WHERE session_key = $1",
            sk_pg_only,
        )
        assert row1["agent_uuid"] == tomb_uuid
        assert row2["agent_uuid"] == tomb_uuid

        # --prefer-postgres also keeps live PG tombstone and prunes stale Redis!
        await r.set(
            f"session:{sk_with_redis}",
            json.dumps({"agent_id": stale_uuid, "display_agent_id": "StaleUnbound"}),
            ex=3600,
        )
        rep_pg = await mig.migrate_redis_to_postgres(
            r, conn, dry_run=False, delete_migrated=True, prefer_postgres=True,
        )
        assert rep_pg.families["session_bindings"].skipped_existing == 1
        assert rep_pg.families["session_bindings"].migrated == 0
        assert await r.exists(f"session:{sk_with_redis}") == 0
        row1_pg = await conn.fetchrow(
            "SELECT agent_uuid FROM core.session_bindings WHERE session_key = $1",
            sk_with_redis,
        )
        assert row1_pg["agent_uuid"] == tomb_uuid

        # Round-42 Claude [P3] #1: --prefer-redis overrides a PG tombstone with a live Redis binding!
        live_redis_uuid = str(uuid.uuid4())
        await r.set(
            f"session:{sk_with_redis}",
            json.dumps({"agent_id": live_redis_uuid, "display_agent_id": "LiveRedisOwner"}),
            ex=3600,
        )
        rep_redis = await mig.migrate_redis_to_postgres(
            r, conn, dry_run=False, delete_migrated=True, prefer_redis=True,
        )
        assert rep_redis.families["session_bindings"].migrated == 1
        assert rep_redis.families["session_bindings"].overwritten_conflicts == 1
        assert rep_redis.families["session_bindings"].deleted_from_redis == 1
        assert await r.exists(f"session:{sk_with_redis}") == 0
        row1_after = await conn.fetchrow(
            "SELECT agent_uuid FROM core.session_bindings WHERE session_key = $1",
            sk_with_redis,
        )
        assert row1_after["agent_uuid"] == live_redis_uuid
        await r.aclose()


@pytest.mark.asyncio
async def test_skipped_redis_payloads_do_not_trigger_false_pg_only_shadow_or_prune():
    """Round-44 Opus #2: when a live PostgreSQL row in core.session_bindings or
    core.onboard_pins has a matching Redis key whose payload is unusable/skipped
    (malformed JSON, non-UUID agent_id, or skipped TTL-less entry), migration
    records the key in seen_* BEFORE continuing so it is NEVER falsely flagged
    as pg_only_shadow in strict mode AND NEVER deleted under --prefer-redis."""
    u_sess_badjson = str(uuid.uuid4())
    u_sess_baduuid = str(uuid.uuid4())
    u_sess_nottl = str(uuid.uuid4())
    u_pin_badjson = str(uuid.uuid4())
    u_pin_baduuid = str(uuid.uuid4())
    u_pin_nottl = str(uuid.uuid4())

    for prefer_redis in (False, True):
        r = fakeredis.aioredis.FakeRedis(decode_responses=True)
        pg = _FakePGConn()

        # Live PostgreSQL rows for all 6 keys.
        pg.sessions["sk-badjson"] = {"agent_uuid": u_sess_badjson, "expired": False}
        pg.sessions["sk-baduuid"] = {"agent_uuid": u_sess_baduuid, "expired": False}
        pg.sessions["sk-nottl"] = {"agent_uuid": u_sess_nottl, "expired": False}
        pg.core_sessions["sk-nottl"] = {"expired": True}

        pg.pins["fp-badjson"] = {
            "agent_uuid": u_pin_badjson,
            "client_session_id": "s-1",
            "expired": False,
        }
        pg.pins["fp-baduuid"] = {
            "agent_uuid": u_pin_baduuid,
            "client_session_id": "s-2",
            "expired": False,
        }
        pg.pins["fp-nottl"] = {
            "agent_uuid": u_pin_nottl,
            "client_session_id": "s-3",
            "expired": False,
        }

        # Matching Redis keys with unusable/skipped payloads.
        await r.set("session:sk-badjson", "{not-json", ex=3600)
        await r.set("session:sk-baduuid", json.dumps({"agent_id": "not-a-uuid"}), ex=3600)
        await r.set("session:sk-nottl", json.dumps({"agent_id": u_sess_nottl}))  # pttl == -1 + expired core.sessions

        await r.set("recent_onboard:fp-badjson", "{not-json", ex=1800)
        await r.set(
            "recent_onboard:fp-baduuid",
            json.dumps({"agent_uuid": "not-a-uuid", "client_session_id": "s-2"}),
            ex=1800,
        )
        await r.set(
            "recent_onboard:fp-nottl",
            json.dumps({"agent_uuid": u_pin_nottl, "client_session_id": "s-3"}),
        )  # pttl == -1

        report = await mig.migrate_redis_to_postgres(
            r, pg, dry_run=False, delete_migrated=False, prefer_redis=prefer_redis,
        )
        # Zero conflicts in strict mode, zero PG rows pruned under --prefer-redis!
        assert report.families["session_bindings"].pruned_pg_only_shadow == 0
        assert report.families["onboard_pins"].pruned_pg_only_shadow == 0
        assert set(pg.sessions.keys()) == {"sk-badjson", "sk-baduuid", "sk-nottl"}
        assert set(pg.pins.keys()) == {"fp-badjson", "fp-baduuid", "fp-nottl"}
        await r.aclose()
