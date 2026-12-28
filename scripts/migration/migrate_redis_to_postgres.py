#!/usr/bin/env python3
"""One-shot idempotent migration of legacy Redis runtime state into PostgreSQL.

Moves pre-cutover Redis keys from an existing UNITARES deployment into the
durable PostgreSQL tables introduced in migrations 051, 090, and 091,
preserving remaining per-key TTLs (`PTTL`) and never overwriting newer
PostgreSQL rows (`ON CONFLICT DO NOTHING`):

- ``unitares:oauth:*``  -> ``core.oauth_state``
- ``session:*``         -> ``core.session_bindings``
- ``recent_onboard:*``  -> ``core.onboard_pins``
- ``identity_anchor:*`` -> ``core.identity_anchors``

Usage:
    python3 scripts/migration/migrate_redis_to_postgres.py [--dry-run]
        [--redis-url redis://redis:6379/0]
        [--database-url postgresql://...]
        [--json]
"""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import os
import re
import sys
from typing import Any

_UUID_RE = re.compile(r"^[0-9a-fA-F-]{36}$")

OAUTH_PREFIX = "unitares:oauth:"
SESSION_PREFIX = "session:"
ONBOARD_PIN_PREFIX = "recent_onboard:"
IDENTITY_ANCHOR_PREFIX = "identity_anchor:"

DEFAULT_OAUTH_TTL_MS = 30 * 86400 * 1000
DEFAULT_PIN_TTL_MS = 1800 * 1000
DEFAULT_ANCHOR_TTL_MS = 14400 * 1000


@dataclass
class FamilyStats:
    scanned: int = 0
    migrated: int = 0
    skipped_existing: int = 0
    skipped_expired: int = 0
    skipped_invalid: int = 0

    def to_dict(self) -> dict[str, int]:
        return {
            "scanned": self.scanned,
            "migrated": self.migrated,
            "skipped_existing": self.skipped_existing,
            "skipped_expired": self.skipped_expired,
            "skipped_invalid": self.skipped_invalid,
        }


@dataclass
class MigrationReport:
    dry_run: bool = False
    families: dict[str, FamilyStats] = field(
        default_factory=lambda: {
            "oauth_state": FamilyStats(),
            "session_bindings": FamilyStats(),
            "onboard_pins": FamilyStats(),
            "identity_anchors": FamilyStats(),
        }
    )

    @property
    def total_scanned(self) -> int:
        return sum(f.scanned for f in self.families.values())

    @property
    def total_migrated(self) -> int:
        return sum(f.migrated for f in self.families.values())

    def to_dict(self) -> dict[str, Any]:
        return {
            "dry_run": self.dry_run,
            "total_scanned": self.total_scanned,
            "total_migrated": self.total_migrated,
            "families": {name: stats.to_dict() for name, stats in self.families.items()},
        }


def _decode_str(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bytes):
        return value.decode("utf-8")
    if isinstance(value, str):
        return value
    return str(value)


def _parse_bound_at(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def _parse_bind_count(raw: Any) -> int:
    try:
        val = int(raw)
        return val if val >= 1 else 1
    except (TypeError, ValueError):
        return 1


async def _scan_keys(redis_client: Any, pattern: str, *, scan_count: int = 200) -> list[str]:
    keys: list[str] = []
    seen: set[str] = set()
    cursor: Any = 0
    while True:
        cursor, batch = await redis_client.scan(cursor=cursor, match=pattern, count=scan_count)
        for raw_key in batch:
            key = _decode_str(raw_key)
            if key and key not in seen:
                seen.add(key)
                keys.append(key)
        if cursor == 0 or cursor == "0" or cursor == b"0":
            break
    return keys


async def _read_key_and_pttl(redis_client: Any, key: str) -> tuple[str | None, int]:
    raw_val = await redis_client.get(key)
    val = _decode_str(raw_val)
    if val is None:
        return None, -2
    pttl = int(await redis_client.pttl(key))
    return val, pttl


def _resolve_ttl_ms(pttl: int, *, default_ms: int | None) -> int | None:
    """Resolve Redis PTTL (ms) to a positive ms duration, None (permanent), or -2 (expired)."""
    if pttl == -2:
        return -2
    if pttl == -1:
        return default_ms
    if pttl <= 0:
        return -2
    return pttl


async def _migrate_oauth_state(
    redis_client: Any,
    pg_conn: Any,
    stats: FamilyStats,
    *,
    dry_run: bool,
    scan_count: int,
) -> None:
    for full_key in await _scan_keys(redis_client, f"{OAUTH_PREFIX}*", scan_count=scan_count):
        stats.scanned += 1
        key = full_key[len(OAUTH_PREFIX):]
        if not key:
            stats.skipped_invalid += 1
            continue
        val, pttl = await _read_key_and_pttl(redis_client, full_key)
        ttl_ms = _resolve_ttl_ms(pttl, default_ms=DEFAULT_OAUTH_TTL_MS)
        if val is None or ttl_ms == -2:
            stats.skipped_expired += 1
            continue
        if dry_run:
            exists = await pg_conn.fetchval(
                "SELECT 1 FROM core.oauth_state WHERE key = $1", key
            )
            if exists:
                stats.skipped_existing += 1
            else:
                stats.migrated += 1
            continue
        tag = await pg_conn.execute(
            "INSERT INTO core.oauth_state (key, value, expires_at, updated_at) "
            "VALUES ($1, $2, now() + ($3 * INTERVAL '1 millisecond'), now()) "
            "ON CONFLICT (key) DO NOTHING",
            key,
            val,
            ttl_ms,
        )
        if tag == "INSERT 0 1":
            stats.migrated += 1
        else:
            stats.skipped_existing += 1


async def _migrate_session_bindings(
    redis_client: Any,
    pg_conn: Any,
    stats: FamilyStats,
    *,
    dry_run: bool,
    scan_count: int,
) -> None:
    for full_key in await _scan_keys(redis_client, f"{SESSION_PREFIX}*", scan_count=scan_count):
        stats.scanned += 1
        session_key = full_key[len(SESSION_PREFIX):]
        if not session_key:
            stats.skipped_invalid += 1
            continue
        val, pttl = await _read_key_and_pttl(redis_client, full_key)
        ttl_ms = _resolve_ttl_ms(pttl, default_ms=None)
        if val is None or ttl_ms == -2:
            stats.skipped_expired += 1
            continue
        try:
            data = json.loads(val)
        except (json.JSONDecodeError, TypeError):
            stats.skipped_invalid += 1
            continue
        if not isinstance(data, dict):
            stats.skipped_invalid += 1
            continue
        agent_uuid = data.get("agent_id") or data.get("agent_uuid")
        if not isinstance(agent_uuid, str) or not _UUID_RE.match(agent_uuid):
            stats.skipped_invalid += 1
            continue
        if dry_run:
            exists = await pg_conn.fetchval(
                "SELECT 1 FROM core.session_bindings WHERE session_key = $1",
                session_key,
            )
            if exists:
                stats.skipped_existing += 1
            else:
                stats.migrated += 1
            continue

        public_agent_id = data.get("public_agent_id")
        display_agent_id = data.get("display_agent_id")
        api_key_hash = data.get("api_key_hash") or None
        spawn_reason = data.get("spawn_reason")
        bind_ip_ua = data.get("bind_ip_ua")
        trajectory_required = bool(data.get("trajectory_required", False))
        bind_count = _parse_bind_count(data.get("bind_count", 1))
        bound_at = _parse_bound_at(data.get("bound_at"))

        if ttl_ms is None:
            tag = await pg_conn.execute(
                "INSERT INTO core.session_bindings "
                "(session_key, agent_uuid, public_agent_id, display_agent_id, "
                "api_key_hash, spawn_reason, bind_ip_ua, trajectory_required, "
                "bind_count, bound_at, expires_at) "
                "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, COALESCE($10, now()), NULL) "
                "ON CONFLICT (session_key) DO NOTHING",
                session_key,
                agent_uuid,
                public_agent_id if isinstance(public_agent_id, str) else None,
                display_agent_id if isinstance(display_agent_id, str) else None,
                api_key_hash if isinstance(api_key_hash, str) else None,
                spawn_reason if isinstance(spawn_reason, str) else None,
                bind_ip_ua if isinstance(bind_ip_ua, str) else None,
                trajectory_required,
                bind_count,
                bound_at,
            )
        else:
            tag = await pg_conn.execute(
                "INSERT INTO core.session_bindings "
                "(session_key, agent_uuid, public_agent_id, display_agent_id, "
                "api_key_hash, spawn_reason, bind_ip_ua, trajectory_required, "
                "bind_count, bound_at, expires_at) "
                "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, COALESCE($10, now()), "
                "now() + ($11 * INTERVAL '1 millisecond')) "
                "ON CONFLICT (session_key) DO NOTHING",
                session_key,
                agent_uuid,
                public_agent_id if isinstance(public_agent_id, str) else None,
                display_agent_id if isinstance(display_agent_id, str) else None,
                api_key_hash if isinstance(api_key_hash, str) else None,
                spawn_reason if isinstance(spawn_reason, str) else None,
                bind_ip_ua if isinstance(bind_ip_ua, str) else None,
                trajectory_required,
                bind_count,
                bound_at,
                ttl_ms,
            )
        if tag == "INSERT 0 1":
            stats.migrated += 1
        else:
            stats.skipped_existing += 1


async def _migrate_onboard_pins(
    redis_client: Any,
    pg_conn: Any,
    stats: FamilyStats,
    *,
    dry_run: bool,
    scan_count: int,
) -> None:
    for full_key in await _scan_keys(
        redis_client, f"{ONBOARD_PIN_PREFIX}*", scan_count=scan_count
    ):
        stats.scanned += 1
        fingerprint = full_key[len(ONBOARD_PIN_PREFIX):]
        if not fingerprint:
            stats.skipped_invalid += 1
            continue
        val, pttl = await _read_key_and_pttl(redis_client, full_key)
        ttl_ms = _resolve_ttl_ms(pttl, default_ms=DEFAULT_PIN_TTL_MS)
        if val is None or ttl_ms == -2:
            stats.skipped_expired += 1
            continue
        try:
            data = json.loads(val)
        except (json.JSONDecodeError, TypeError):
            stats.skipped_invalid += 1
            continue
        if not isinstance(data, dict):
            stats.skipped_invalid += 1
            continue
        agent_uuid = data.get("agent_uuid")
        client_session_id = data.get("client_session_id")
        if (
            not isinstance(agent_uuid, str)
            or not _UUID_RE.match(agent_uuid)
            or not isinstance(client_session_id, str)
            or not client_session_id
        ):
            stats.skipped_invalid += 1
            continue
        if dry_run:
            exists = await pg_conn.fetchval(
                "SELECT 1 FROM core.onboard_pins WHERE fingerprint = $1",
                fingerprint,
            )
            if exists:
                stats.skipped_existing += 1
            else:
                stats.migrated += 1
            continue
        tag = await pg_conn.execute(
            "INSERT INTO core.onboard_pins (fingerprint, agent_uuid, client_session_id, expires_at) "
            "VALUES ($1, $2, $3, now() + ($4 * INTERVAL '1 millisecond')) "
            "ON CONFLICT (fingerprint) DO NOTHING",
            fingerprint,
            agent_uuid,
            client_session_id,
            ttl_ms,
        )
        if tag == "INSERT 0 1":
            stats.migrated += 1
        else:
            stats.skipped_existing += 1


async def _migrate_identity_anchors(
    redis_client: Any,
    pg_conn: Any,
    stats: FamilyStats,
    *,
    dry_run: bool,
    scan_count: int,
) -> None:
    for full_key in await _scan_keys(
        redis_client, f"{IDENTITY_ANCHOR_PREFIX}*", scan_count=scan_count
    ):
        stats.scanned += 1
        fingerprint = full_key[len(IDENTITY_ANCHOR_PREFIX):]
        if not fingerprint:
            stats.skipped_invalid += 1
            continue
        val, pttl = await _read_key_and_pttl(redis_client, full_key)
        ttl_ms = _resolve_ttl_ms(pttl, default_ms=DEFAULT_ANCHOR_TTL_MS)
        if val is None or ttl_ms == -2:
            stats.skipped_expired += 1
            continue
        try:
            data = json.loads(val)
        except (json.JSONDecodeError, TypeError):
            stats.skipped_invalid += 1
            continue
        if not isinstance(data, dict):
            stats.skipped_invalid += 1
            continue
        agent_uuid = data.get("agent_uuid")
        session_key = data.get("session_key") or data.get("client_session_id")
        client_session_id = data.get("client_session_id")
        if (
            not isinstance(agent_uuid, str)
            or not agent_uuid
            or not isinstance(session_key, str)
            or not session_key
        ):
            stats.skipped_invalid += 1
            continue
        if dry_run:
            exists = await pg_conn.fetchval(
                "SELECT 1 FROM core.identity_anchors WHERE fingerprint = $1",
                fingerprint,
            )
            if exists:
                stats.skipped_existing += 1
            else:
                stats.migrated += 1
            continue
        tag = await pg_conn.execute(
            "INSERT INTO core.identity_anchors "
            "(fingerprint, agent_uuid, session_key, client_session_id, expires_at, updated_at) "
            "VALUES ($1, $2, $3, $4, now() + ($5 * INTERVAL '1 millisecond'), now()) "
            "ON CONFLICT (fingerprint) DO NOTHING",
            fingerprint,
            agent_uuid,
            session_key,
            client_session_id if isinstance(client_session_id, str) else None,
            ttl_ms,
        )
        if tag == "INSERT 0 1":
            stats.migrated += 1
        else:
            stats.skipped_existing += 1


async def migrate_redis_to_postgres(
    redis_client: Any,
    pg_conn: Any,
    *,
    dry_run: bool = False,
    scan_count: int = 200,
) -> MigrationReport:
    """Copy live legacy Redis keys into PostgreSQL without overwriting newer rows."""
    report = MigrationReport(dry_run=dry_run)
    await _migrate_oauth_state(
        redis_client,
        pg_conn,
        report.families["oauth_state"],
        dry_run=dry_run,
        scan_count=scan_count,
    )
    await _migrate_session_bindings(
        redis_client,
        pg_conn,
        report.families["session_bindings"],
        dry_run=dry_run,
        scan_count=scan_count,
    )
    await _migrate_onboard_pins(
        redis_client,
        pg_conn,
        report.families["onboard_pins"],
        dry_run=dry_run,
        scan_count=scan_count,
    )
    await _migrate_identity_anchors(
        redis_client,
        pg_conn,
        report.families["identity_anchors"],
        dry_run=dry_run,
        scan_count=scan_count,
    )
    return report


async def _wait_for_redis(redis_client: Any, *, timeout_seconds: float) -> None:
    deadline = asyncio.get_running_loop().time() + max(1.0, timeout_seconds)
    last_err: Exception | None = None
    while True:
        try:
            await redis_client.ping()
            return
        except Exception as exc:
            last_err = exc
            if asyncio.get_running_loop().time() >= deadline:
                raise RuntimeError(f"Redis did not become ready within {timeout_seconds:.0f}s: {last_err}") from last_err
            await asyncio.sleep(0.5)


async def _run_cli(args: argparse.Namespace) -> int:
    import asyncpg
    import redis.asyncio as aioredis

    database_url = args.database_url or os.environ.get("DB_POSTGRES_URL")
    if not database_url:
        print(
            "error: PostgreSQL DSN required via --database-url or DB_POSTGRES_URL",
            file=sys.stderr,
        )
        return 2

    redis_url = args.redis_url or os.environ.get("REDIS_URL") or "redis://localhost:6379/0"
    redis_client = aioredis.from_url(redis_url, decode_responses=True, socket_timeout=5.0)
    pg_conn = None
    try:
        await _wait_for_redis(redis_client, timeout_seconds=args.redis_wait_seconds)
        pg_conn = await asyncpg.connect(database_url, timeout=10.0)
        report = await migrate_redis_to_postgres(
            redis_client,
            pg_conn,
            dry_run=args.dry_run,
            scan_count=args.scan_count,
        )
    finally:
        if pg_conn is not None:
            await pg_conn.close()
        await redis_client.aclose()

    if args.json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        verb = "would migrate" if report.dry_run else "migrated"
        parts = [
            f"{name}: {s.migrated}/{s.scanned} {verb} "
            f"(existing={s.skipped_existing}, expired={s.skipped_expired}, invalid={s.skipped_invalid})"
            for name, s in report.families.items()
        ]
        print(
            f"Legacy Redis -> PostgreSQL ({'dry-run' if report.dry_run else 'applied'}): "
            f"{report.total_migrated}/{report.total_scanned} key(s) {verb} "
            f"[{'; '.join(parts)}]"
        )
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Idempotently migrate legacy UNITARES Redis runtime state into PostgreSQL.",
    )
    parser.add_argument(
        "--redis-url",
        default=None,
        help="Redis URL to read legacy keys from (default: $REDIS_URL or redis://localhost:6379/0).",
    )
    parser.add_argument(
        "--database-url",
        default=None,
        help="PostgreSQL DSN to write into (default: $DB_POSTGRES_URL).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Inspect Redis and PostgreSQL without inserting any rows.",
    )
    parser.add_argument(
        "--scan-count",
        type=int,
        default=200,
        help="Redis SCAN page size hint (default: 200).",
    )
    parser.add_argument(
        "--redis-wait-seconds",
        type=float,
        default=15.0,
        help="Seconds to wait for Redis to answer PING / finish loading RDB/AOF (default: 15).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print summary report as JSON.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        return asyncio.run(_run_cli(args))
    except Exception as exc:
        print(f"error: Redis-to-PostgreSQL migration failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
