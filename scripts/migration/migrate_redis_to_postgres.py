#!/usr/bin/env python3
"""One-shot idempotent migration of legacy Redis runtime state into PostgreSQL.

Moves pre-cutover Redis keys from an existing UNITARES deployment into the
durable PostgreSQL tables introduced in migrations 051, 090, and 091,
preserving remaining per-key TTLs (`PTTL`). Live PostgreSQL rows
(`expires_at > clock_timestamp()`) and permanent rows (`expires_at IS NULL`)
are never overwritten, while expired PostgreSQL shadow rows
(`expires_at <= clock_timestamp()`) are reclaimed by live Redis records:

- ``unitares:oauth:*``         -> ``core.oauth_state``
- ``session:*``                -> ``core.session_bindings`` (TTL-less keys preserved as permanent ``expires_at=NULL`` unless their ``core.sessions`` row is expired)
- ``recent_onboard:*``         -> ``core.onboard_pins`` (TTL-less orphans skipped)
- ``identity_anchor:*``        -> ``core.identity_anchors`` (TTL-less orphans skipped)
- ``unitares:host_cooldown:*`` -> ``core.provider_cooldowns`` (TTL-less orphans skipped)

IMPORTANT — QUIESCE WRITERS BEFORE RUNNING:
Stop ALL UNITARES server writers (``governance-mcp``, LaunchAgent, or
``brew services stop unitares`` — plus ``unitares-lease-plane`` if running)
BEFORE running this script and keep
writers stopped until cutover completes (while keeping PostgreSQL and Redis
running). Running against a live Redis-primary server risks OAuth refresh
rotations racing the scan — leaving the consumed token in PostgreSQL while its
replacement lives only in Redis.
  1. Stop all UNITARES server writers (keep PostgreSQL & Redis running).
  2. Apply DB migrations and run this script (e.g. with ``--delete-migrated``
     or two-phase ``--write-migrated-keys-file`` + ``--delete-keys-file``).
  3. Start the upgraded PostgreSQL-primary server.
  4. Prune/retire optional Redis (if using two-phase cutover).

Supports both single-shot manual runs (``--delete-migrated``) and two-phase
copy-then-prune cutover (Phase 1: ``--write-migrated-keys-file PATH`` or
``--json`` leaves Redis untouched for rollback safety; rollback if cutover
fails: ``--revert-pg-keys-file PATH`` or ``-`` deletes ONLY the rows written
in Phase 1 from PostgreSQL; Phase 2 after the new stack is healthy:
``--delete-keys-file PATH`` or ``-`` for stdin prunes only the migrated keys
from Redis).

Usage:
    python3 scripts/migration/migrate_redis_to_postgres.py [--dry-run]
        [--delete-migrated | --write-migrated-keys-file PATH]
        [--delete-keys-file PATH | --revert-pg-keys-file PATH]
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
import math
import os
from pathlib import Path
import re
import sys
from typing import Any

# Matches the schema CHECK (agent_uuid ~ '^[0-9a-fA-F-]{36}$') enforced by
# core.session_bindings and core.onboard_pins (migration 051). Legacy non-UUID
# Redis entries cannot satisfy that constraint and are counted in
# skipped_invalid with an explicit warning rather than aborting the migration.
_UUID_RE = re.compile(r"^[0-9a-fA-F-]{36}$")

OAUTH_PREFIX = "unitares:oauth:"
SESSION_PREFIX = "session:"
SESSION_UNBOUND_TOMBSTONE_UUID = "00000000-0000-0000-0000-000000000000"
ONBOARD_PIN_PREFIX = "recent_onboard:"
IDENTITY_ANCHOR_PREFIX = "identity_anchor:"
HOST_COOLDOWN_PREFIX = "unitares:host_cooldown:"

DEFAULT_OAUTH_TTL_MS = 30 * 86400 * 1000
_REDIS_OP_TIMEOUT = 10.0

# Dedicated exit codes emitted ONLY when migration failed BEFORE attempting
# PostgreSQL COMMIT and any open transaction was confirmed rolled back cleanly
# (zero PG rows written):
# - EXIT_PRE_COMMIT_ROLLBACK (3): generic pre-commit failure (connectivity, DSN,
#   schema, or query error before commit).
# - EXIT_CONFLICT_ROLLBACK (4): live Redis vs PostgreSQL owner disagreement or
#   unmatched PG-only shadow conflict (safe to resolve with --prefer-redis or
#   --prefer-postgres once the authoritative store is confirmed).
# Any other non-zero exit (1, 2, 137/SIGKILL, etc.) must be treated by callers
# as ambiguous/post-commit (rollback blocked).
EXIT_PRE_COMMIT_ROLLBACK = 3
EXIT_CONFLICT_ROLLBACK = 4


class PreCommitMigrationError(RuntimeError):
    """Raised ONLY when migration failed before PostgreSQL COMMIT was attempted
    and any open PostgreSQL transaction was confirmed rolled back cleanly."""


class ConflictMigrationError(PreCommitMigrationError):
    """Raised ONLY for live Redis vs PostgreSQL owner or PG-only shadow conflicts
    rolled back before commit (EXIT_CONFLICT_ROLLBACK = 4)."""


class MigrationConflictError(ConflictMigrationError):
    """Raised when live Redis identity/routing keys disagree on owner with
    unexpired PostgreSQL shadow rows. Always triggers clean pre-commit rollback
    (EXIT_CONFLICT_ROLLBACK = 4) so Redis keys are never silently pruned."""

    def __init__(self, conflicts: list[dict[str, Any]]):
        self.conflicts = list(conflicts)
        preview = "; ".join(
            f"{c['family']}:{c['key']} (pg={c['pg_owner']}, redis={c['redis_owner']})"
            for c in self.conflicts[:5]
        )
        if len(self.conflicts) > 5:
            preview += f" (+{len(self.conflicts) - 5} more)"
        super().__init__(
            f"{len(self.conflicts)} live Redis vs PostgreSQL shadow conflict(s): {preview}. "
            "Stop all UNITARES writers, then re-run with "
            "--prefer-redis --delete-migrated ONLY if upgrading from pre-cutover "
            "Redis-primary (UNITARES_SESSION_MIRROR_SHADOW=1) where Redis was authoritative, "
            "or with --prefer-postgres --delete-migrated if PostgreSQL was already running "
            "as primary and you are detaching optional Redis."
        )


@dataclass
class FamilyStats:
    scanned: int = 0
    migrated: int = 0
    reconciled_existing: int = 0
    overwritten_conflicts: int = 0
    pruned_pg_only_shadow: int = 0
    skipped_existing: int = 0
    skipped_expired: int = 0
    skipped_no_ttl: int = 0
    skipped_invalid: int = 0
    deleted_from_redis: int = 0

    def to_dict(self) -> dict[str, int]:
        return {
            "scanned": self.scanned,
            "migrated": self.migrated,
            "reconciled_existing": self.reconciled_existing,
            "overwritten_conflicts": self.overwritten_conflicts,
            "pruned_pg_only_shadow": self.pruned_pg_only_shadow,
            "skipped_existing": self.skipped_existing,
            "skipped_expired": self.skipped_expired,
            "skipped_no_ttl": self.skipped_no_ttl,
            "skipped_invalid": self.skipped_invalid,
            "deleted_from_redis": self.deleted_from_redis,
        }


@dataclass
class MigrationReport:
    dry_run: bool = False
    delete_migrated: bool = False
    prefer_redis: bool = False
    prefer_postgres: bool = False
    families: dict[str, FamilyStats] = field(
        default_factory=lambda: {
            "oauth_state": FamilyStats(),
            "session_bindings": FamilyStats(),
            "onboard_pins": FamilyStats(),
            "identity_anchors": FamilyStats(),
            "provider_cooldowns": FamilyStats(),
        }
    )
    processed_redis_keys: list[str] = field(default_factory=list)
    written_pg_keys: dict[str, list[str]] = field(
        default_factory=lambda: {
            "oauth_state": [],
            "session_bindings": [],
            "onboard_pins": [],
            "identity_anchors": [],
            "provider_cooldowns": [],
        }
    )
    overwritten_pg_keys: dict[str, list[str]] = field(
        default_factory=lambda: {
            "session_bindings": [],
            "onboard_pins": [],
            "identity_anchors": [],
        }
    )
    pruned_pg_only_keys: dict[str, list[str]] = field(
        default_factory=lambda: {
            "session_bindings": [],
            "onboard_pins": [],
            "identity_anchors": [],
        }
    )
    reconciled_marker_written: bool = False
    conflicts: list[dict[str, Any]] = field(default_factory=list)

    @property
    def total_scanned(self) -> int:
        return sum(f.scanned for f in self.families.values())

    @property
    def total_migrated(self) -> int:
        return sum(f.migrated for f in self.families.values())

    @property
    def total_overwritten_conflicts(self) -> int:
        return sum(f.overwritten_conflicts for f in self.families.values())

    @property
    def total_pruned_pg_only_shadow(self) -> int:
        return sum(f.pruned_pg_only_shadow for f in self.families.values())

    @property
    def total_reconciled_existing(self) -> int:
        return sum(f.reconciled_existing for f in self.families.values())

    @property
    def total_deleted_from_redis(self) -> int:
        return sum(f.deleted_from_redis for f in self.families.values())

    def to_dict(self) -> dict[str, Any]:
        return {
            "dry_run": self.dry_run,
            "delete_migrated": self.delete_migrated,
            "prefer_redis": self.prefer_redis,
            "prefer_postgres": self.prefer_postgres,
            "total_scanned": self.total_scanned,
            "total_migrated": self.total_migrated,
            "total_reconciled_existing": self.total_reconciled_existing,
            "total_overwritten_conflicts": self.total_overwritten_conflicts,
            "total_pruned_pg_only_shadow": self.total_pruned_pg_only_shadow,
            "total_deleted_from_redis": self.total_deleted_from_redis,
            "families": {name: stats.to_dict() for name, stats in self.families.items()},
            "processed_redis_keys": list(self.processed_redis_keys),
            "written_pg_keys": {name: list(keys) for name, keys in self.written_pg_keys.items()},
            "overwritten_pg_keys": {
                name: list(keys) for name, keys in self.overwritten_pg_keys.items()
            },
            "pruned_pg_only_keys": {
                name: list(keys) for name, keys in self.pruned_pg_only_keys.items()
            },
            "reconciled_marker_written": self.reconciled_marker_written,
            "conflicts": list(self.conflicts),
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
        cursor, batch = await asyncio.wait_for(
            redis_client.scan(cursor=cursor, match=pattern, count=scan_count),
            timeout=_REDIS_OP_TIMEOUT,
        )
        for raw_key in batch:
            key = _decode_str(raw_key)
            if key and key not in seen:
                seen.add(key)
                keys.append(key)
        if cursor == 0 or cursor == "0" or cursor == b"0":
            break
    return keys


async def _read_key_and_pttl(redis_client: Any, key: str) -> tuple[str | None, int]:
    raw_val = await asyncio.wait_for(redis_client.get(key), timeout=_REDIS_OP_TIMEOUT)
    val = _decode_str(raw_val)
    if val is None:
        return None, -2
    pttl = int(await asyncio.wait_for(redis_client.pttl(key), timeout=_REDIS_OP_TIMEOUT))
    return val, pttl


async def _record_and_maybe_delete_redis_key(
    redis_client: Any,
    full_key: str,
    stats: FamilyStats,
    processed_keys: list[str],
    *,
    dry_run: bool,
    delete_migrated: bool,
) -> None:
    if dry_run:
        return
    processed_keys.append(full_key)
    if not delete_migrated:
        return
    removed = await asyncio.wait_for(redis_client.delete(full_key), timeout=_REDIS_OP_TIMEOUT)
    if removed:
        stats.deleted_from_redis += 1


async def delete_redis_keys(
    redis_client: Any,
    keys: list[str],
    *,
    dry_run: bool = False,
    batch_size: int = 200,
) -> dict[str, int]:
    """Phase-2 prune helper: delete ONLY the recorded legacy Redis keys."""
    unique_keys = list(dict.fromkeys(k for k in keys if isinstance(k, str) and k))
    if not unique_keys:
        return {"requested": 0, "deleted_from_redis": 0}
    step = max(1, batch_size)
    if dry_run:
        existing = 0
        for i in range(0, len(unique_keys), step):
            batch = unique_keys[i : i + step]
            existing += int(
                await asyncio.wait_for(redis_client.exists(*batch), timeout=_REDIS_OP_TIMEOUT)
            )
        return {"requested": len(unique_keys), "deleted_from_redis": 0, "existing_in_redis": existing}
    deleted = 0
    for i in range(0, len(unique_keys), step):
        batch = unique_keys[i : i + step]
        deleted += int(
            await asyncio.wait_for(redis_client.delete(*batch), timeout=_REDIS_OP_TIMEOUT)
        )
    return {"requested": len(unique_keys), "deleted_from_redis": deleted}


_PG_REVERT_TABLES: dict[str, tuple[str, str]] = {
    "oauth_state": ("core.oauth_state", "key"),
    "session_bindings": ("core.session_bindings", "session_key"),
    "onboard_pins": ("core.onboard_pins", "fingerprint"),
    "identity_anchors": ("core.identity_anchors", "fingerprint"),
    "provider_cooldowns": ("core.provider_cooldowns", "host_id"),
}


async def revert_pg_keys(
    pg_conn: Any,
    written_pg_keys: dict[str, list[str]],
    *,
    dry_run: bool = False,
    revert_reconciled_marker: bool = False,
) -> dict[str, Any]:
    """Rollback helper: delete ONLY the exact PG keys written in Phase 1.

    Pre-existing live PG rows (which were skipped during Phase 1 and therefore
    absent from ``written_pg_keys``) and all Redis keys remain untouched. When
    ``revert_reconciled_marker`` is True, also clears ``session_primary_mode``
    from ``core.runtime_state`` (if that table exists).
    """
    tables_out: dict[str, dict[str, int]] = {}
    total_requested = 0
    total_reverted = 0
    for family, (table, pk_col) in _PG_REVERT_TABLES.items():
        raw_keys = written_pg_keys.get(family) or []
        unique = list(dict.fromkeys(k for k in raw_keys if isinstance(k, str) and k))
        total_requested += len(unique)
        if not unique:
            tables_out[family] = {"requested": 0, "reverted": 0}
            continue
        if dry_run:
            existing = int(
                await pg_conn.fetchval(
                    f"SELECT count(*) FROM {table} WHERE {pk_col} = ANY($1::text[])",
                    unique,
                )
                or 0
            )
            tables_out[family] = {"requested": len(unique), "reverted": 0, "existing_in_pg": existing}
            continue
        rows = await pg_conn.fetch(
            f"DELETE FROM {table} WHERE {pk_col} = ANY($1::text[]) RETURNING {pk_col}",
            unique,
        )
        reverted = len(rows) if rows is not None else 0
        total_reverted += reverted
        tables_out[family] = {"requested": len(unique), "reverted": reverted}
    reconciled_marker_reverted = False
    if revert_reconciled_marker:
        has_runtime_state = bool(
            await pg_conn.fetchval("SELECT to_regclass('core.runtime_state') IS NOT NULL")
        )
        if has_runtime_state and not dry_run:
            tag = await pg_conn.execute(
                "DELETE FROM core.runtime_state WHERE key = 'session_primary_mode'"
            )
            reconciled_marker_reverted = bool(tag and "DELETE 1" in str(tag))
    return {
        "dry_run": dry_run,
        "total_requested": total_requested,
        "total_reverted": total_reverted,
        "reconciled_marker_reverted": reconciled_marker_reverted,
        "tables": tables_out,
    }


def _write_keys_file(
    path: str,
    keys: list[str],
    *,
    written_pg_keys: dict[str, list[str]] | None = None,
    reconciled_marker_written: bool = False,
) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    if written_pg_keys is not None:
        payload: Any = {
            "processed_redis_keys": list(keys),
            "written_pg_keys": {name: list(vals) for name, vals in written_pg_keys.items()},
        }
        if reconciled_marker_written:
            payload["reconciled_marker_written"] = True
    else:
        payload = list(keys)
    target.write_text(json.dumps(payload, separators=(",", ":")) + "\n", encoding="utf-8")


def _load_keys_file(path: str) -> list[str]:
    if path == "-":
        raw = sys.stdin.read()
    else:
        raw = Path(path).read_text(encoding="utf-8")
    stripped = raw.strip()
    if not stripped:
        return []
    if stripped.startswith("{"):
        parsed = json.loads(stripped)
        if not isinstance(parsed, dict) or not isinstance(parsed.get("processed_redis_keys"), list):
            raise ValueError("keys file JSON object must contain a 'processed_redis_keys' list")
        items = parsed["processed_redis_keys"]
        if not all(isinstance(item, str) for item in items):
            raise ValueError("'processed_redis_keys' must contain only strings")
        return [item for item in items if item]
    if stripped.startswith("["):
        parsed = json.loads(stripped)
        if not isinstance(parsed, list) or not all(isinstance(item, str) for item in parsed):
            raise ValueError("keys file JSON must be a list of Redis key strings")
        return [item for item in parsed if item]
    return [line.strip() for line in stripped.splitlines() if line.strip()]


def _load_revert_payload_file(path: str) -> tuple[dict[str, list[str]], bool]:
    if path == "-":
        raw = sys.stdin.read()
    else:
        raw = Path(path).read_text(encoding="utf-8")
    stripped = raw.strip()
    if not stripped:
        return {name: [] for name in _PG_REVERT_TABLES}, False
    parsed = json.loads(stripped)
    if not isinstance(parsed, dict):
        raise ValueError("revert keys file must be a JSON object")
    source = parsed.get("written_pg_keys") if "written_pg_keys" in parsed else parsed
    if not isinstance(source, dict):
        raise ValueError("'written_pg_keys' must be a JSON object mapping table families to key lists")
    unknown = set(source) - set(_PG_REVERT_TABLES)
    if unknown:
        raise ValueError(f"unknown table family in written_pg_keys: {sorted(unknown)}")
    result: dict[str, list[str]] = {}
    for family in _PG_REVERT_TABLES:
        vals = source.get(family, [])
        if not isinstance(vals, list) or not all(isinstance(item, str) for item in vals):
            raise ValueError(f"written_pg_keys['{family}'] must be a list of strings")
        result[family] = [item for item in vals if item]
    raw_marker = parsed.get("reconciled_marker_written", False)
    if not isinstance(raw_marker, bool):
        raise ValueError("'reconciled_marker_written' must be a boolean")
    return result, raw_marker


def _load_written_pg_keys_file(path: str) -> dict[str, list[str]]:
    written, _ = _load_revert_payload_file(path)
    return written


async def _migrate_oauth_state(
    redis_client: Any,
    pg_conn: Any,
    stats: FamilyStats,
    processed_keys: list[str],
    written_keys: list[str],
    *,
    dry_run: bool,
    delete_migrated: bool,
    scan_count: int,
) -> None:
    for full_key in await _scan_keys(redis_client, f"{OAUTH_PREFIX}*", scan_count=scan_count):
        stats.scanned += 1
        key = full_key[len(OAUTH_PREFIX):]
        if not key:
            stats.skipped_invalid += 1
            continue
        val, pttl = await _read_key_and_pttl(redis_client, full_key)
        if val is None or pttl == -2 or (pttl != -1 and pttl <= 0):
            stats.skipped_expired += 1
            continue
        ttl_ms = DEFAULT_OAUTH_TTL_MS if pttl == -1 else pttl
        if dry_run:
            live_exists = await pg_conn.fetchval(
                "SELECT 1 FROM core.oauth_state WHERE key = $1 AND expires_at > clock_timestamp()",
                key,
            )
            if live_exists:
                stats.skipped_existing += 1
            else:
                stats.migrated += 1
            continue
        tag = await pg_conn.execute(
            "INSERT INTO core.oauth_state (key, value, expires_at, updated_at) "
            "VALUES ($1, $2, clock_timestamp() + ($3 * INTERVAL '1 millisecond'), clock_timestamp()) "
            "ON CONFLICT (key) DO UPDATE SET "
            "value = EXCLUDED.value, "
            "expires_at = EXCLUDED.expires_at, "
            "updated_at = clock_timestamp() "
            "WHERE core.oauth_state.expires_at IS NOT NULL "
            "AND core.oauth_state.expires_at <= clock_timestamp()",
            key,
            val,
            ttl_ms,
        )
        if tag == "INSERT 0 1":
            stats.migrated += 1
            written_keys.append(key)
        else:
            stats.skipped_existing += 1
        await _record_and_maybe_delete_redis_key(
            redis_client,
            full_key,
            stats,
            processed_keys,
            dry_run=dry_run,
            delete_migrated=delete_migrated,
        )


async def _migrate_session_bindings(
    redis_client: Any,
    pg_conn: Any,
    stats: FamilyStats,
    processed_keys: list[str],
    written_keys: list[str],
    overwritten_keys: list[str],
    pruned_pg_only_keys: list[str],
    conflicts: list[dict[str, Any]],
    *,
    dry_run: bool,
    delete_migrated: bool,
    prefer_redis: bool = False,
    prefer_postgres: bool = False,
    scan_count: int,
) -> None:
    has_sessions_table = bool(await pg_conn.fetchval("SELECT to_regclass('core.sessions')"))
    seen_session_keys: set[str] = set()
    for full_key in await _scan_keys(redis_client, f"{SESSION_PREFIX}*", scan_count=scan_count):
        stats.scanned += 1
        session_key = full_key[len(SESSION_PREFIX):]
        if not session_key:
            stats.skipped_invalid += 1
            continue
        val, pttl = await _read_key_and_pttl(redis_client, full_key)
        if val is None or pttl == -2 or (pttl != -1 and pttl <= 0):
            stats.skipped_expired += 1
            continue
        # Record every non-expired Redis key BEFORE malformed/skipped continues
        # so a live PG row whose Redis entry exists with an unusable payload is
        # never falsely flagged as pg_only_shadow or deleted under --prefer-redis.
        seen_session_keys.add(session_key)
        if pttl == -1:
            # Matches background_maintenance_tasks._session_cleanup_pass and
            # 051_session_mirror_tables.sql (expires_at NULL = permanent):
            # skip a TTL-less session:* key as an expired orphan ONLY when its
            # core.sessions row exists and is expired; otherwise preserve it as
            # a permanent binding (expires_at = NULL).
            if has_sessions_table:
                expired_session = await pg_conn.fetchval(
                    "SELECT 1 FROM core.sessions "
                    "WHERE session_id = $1 "
                    "AND (expires_at <= clock_timestamp() "
                    "OR (is_active = FALSE AND last_active < clock_timestamp() - INTERVAL '1 hour'))",
                    session_key,
                )
                if expired_session:
                    stats.skipped_no_ttl += 1
                    await _record_and_maybe_delete_redis_key(
                        redis_client,
                        full_key,
                        stats,
                        processed_keys,
                        dry_run=dry_run,
                        delete_migrated=delete_migrated,
                    )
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

        public_agent_id = data.get("public_agent_id")
        display_agent_id = data.get("display_agent_id")
        raw_label = data.get("label") or data.get("agent_label")
        agent_label = raw_label if isinstance(raw_label, str) and raw_label else None
        api_key_hash = data.get("api_key_hash") or None
        spawn_reason = data.get("spawn_reason")
        bind_ip_ua = data.get("bind_ip_ua")
        trajectory_required = bool(data.get("trajectory_required", False))
        bind_count = _parse_bind_count(data.get("bind_count", 1))
        bound_at = _parse_bound_at(data.get("bound_at"))
        ttl_ms: int | None = None if pttl == -1 else pttl

        pub_id_val = public_agent_id if isinstance(public_agent_id, str) and public_agent_id else None
        disp_id_val = display_agent_id if isinstance(display_agent_id, str) and display_agent_id else None
        api_hash_val = api_key_hash if isinstance(api_key_hash, str) and api_key_hash else None
        spawn_val = spawn_reason if isinstance(spawn_reason, str) and spawn_reason else None
        fp_val = bind_ip_ua if isinstance(bind_ip_ua, str) and bind_ip_ua else None

        async def _reconcile_same_owner() -> bool:
            # Reconcile authoritative Redis metadata and sliding TTL into the
            # matching live PG shadow row before pruning Redis. Pre-existing
            # rows are intentionally NOT added to written_keys so rollback
            # revert never deletes them. Returns True iff a live row was
            # actually reconciled (UPDATE 1); returns False on UPDATE 0 so the
            # caller falls through to expired-row reclaim instead of pruning
            # the only live Redis binding.
            if dry_run:
                stats.reconciled_existing += 1
                return True
            upd_tag = await pg_conn.execute(
                "UPDATE core.session_bindings SET "
                "public_agent_id = COALESCE($3, public_agent_id), "
                "display_agent_id = COALESCE($4, display_agent_id), "
                "api_key_hash = COALESCE($5, api_key_hash), "
                "spawn_reason = COALESCE($6, spawn_reason), "
                "bind_ip_ua = COALESCE($7, bind_ip_ua), "
                "trajectory_required = trajectory_required OR $8, "
                "bind_count = GREATEST(bind_count, $9), "
                "bound_at = CASE "
                "WHEN $10::timestamptz IS NOT NULL "
                "AND (bound_at IS NULL OR $10::timestamptz > bound_at) "
                "THEN $10::timestamptz ELSE bound_at END, "
                "expires_at = CASE "
                "WHEN expires_at IS NULL OR $11::bigint IS NULL THEN NULL "
                "ELSE GREATEST(expires_at, clock_timestamp() + ($11::bigint * INTERVAL '1 millisecond')) END, "
                "agent_label = COALESCE($12, agent_label) "
                "WHERE session_key = $1 AND agent_uuid = $2 "
                "AND (expires_at IS NULL OR expires_at > clock_timestamp())",
                session_key,
                agent_uuid,
                pub_id_val,
                disp_id_val,
                api_hash_val,
                spawn_val,
                fp_val,
                trajectory_required,
                bind_count,
                bound_at,
                ttl_ms,
                agent_label,
            )
            if upd_tag == "UPDATE 1":
                stats.reconciled_existing += 1
                return True
            return False

        existing_row = await pg_conn.fetchrow(
            "SELECT agent_uuid FROM core.session_bindings "
            "WHERE session_key = $1 "
            "AND (expires_at IS NULL OR expires_at > clock_timestamp())",
            session_key,
        )
        conflict_overwrite = False
        if existing_row is not None:
            pg_uuid = str(existing_row["agent_uuid"])
            if pg_uuid == SESSION_UNBOUND_TOMBSTONE_UUID:
                if not prefer_redis:
                    # Live PostgreSQL unbind tombstone (strict default or
                    # --prefer-postgres): never resurrect an unbound session
                    # from stale Redis; stage the stale Redis key for pruning.
                    stats.skipped_existing += 1
                    await _record_and_maybe_delete_redis_key(
                        redis_client,
                        full_key,
                        stats,
                        processed_keys,
                        dry_run=dry_run,
                        delete_migrated=delete_migrated,
                    )
                    continue
                # --prefer-redis: live Redis binding takes precedence over PG tombstone.
                conflict_overwrite = True
                print(
                    f"notice: --prefer-redis overwriting PostgreSQL unbind tombstone in "
                    f"session_bindings for key={session_key!r} "
                    f"with live Redis owner={{'agent_uuid': {agent_uuid!r}}}",
                    file=sys.stderr,
                )
            elif prefer_postgres:
                # PostgreSQL is already authoritative: leave live PG row
                # untouched and stage the stale Redis key for pruning.
                stats.skipped_existing += 1
                await _record_and_maybe_delete_redis_key(
                    redis_client,
                    full_key,
                    stats,
                    processed_keys,
                    dry_run=dry_run,
                    delete_migrated=delete_migrated,
                )
                continue
            elif pg_uuid != agent_uuid:
                if not prefer_redis:
                    conflicts.append({
                        "family": "session_bindings",
                        "key": session_key,
                        "redis_key": full_key,
                        "pg_owner": {"agent_uuid": pg_uuid},
                        "redis_owner": {"agent_uuid": agent_uuid},
                    })
                    continue
                conflict_overwrite = True
                print(
                    f"notice: --prefer-redis overwriting conflicting live PostgreSQL row in "
                    f"session_bindings for key={session_key!r} "
                    f"(pg_owner={{'agent_uuid': {pg_uuid!r}}} -> "
                    f"redis_owner={{'agent_uuid': {agent_uuid!r}}})",
                    file=sys.stderr,
                )
            else:
                if await _reconcile_same_owner():
                    stats.skipped_existing += 1
                    await _record_and_maybe_delete_redis_key(
                        redis_client,
                        full_key,
                        stats,
                        processed_keys,
                        dry_run=dry_run,
                        delete_migrated=delete_migrated,
                    )
                    continue
                # Row expired or vanished between SELECT and UPDATE: fall
                # through to the expired-row reclaim INSERT path instead of
                # counting reconciliation or pruning Redis.

        if dry_run:
            stats.migrated += 1
            if conflict_overwrite:
                stats.overwritten_conflicts += 1
            continue

        where_clause = (
            ""
            if conflict_overwrite
            else " WHERE core.session_bindings.expires_at IS NOT NULL "
            "AND core.session_bindings.expires_at <= clock_timestamp()"
        )
        tag = await pg_conn.execute(
            "INSERT INTO core.session_bindings "
            "(session_key, agent_uuid, public_agent_id, display_agent_id, "
            "api_key_hash, spawn_reason, bind_ip_ua, trajectory_required, "
            "bind_count, bound_at, expires_at, agent_label) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, COALESCE($10, clock_timestamp()), "
            "CASE WHEN $11::bigint IS NULL THEN NULL "
            "ELSE clock_timestamp() + ($11::bigint * INTERVAL '1 millisecond') END, $12) "
            "ON CONFLICT (session_key) DO UPDATE SET "
            "agent_uuid = EXCLUDED.agent_uuid, "
            "public_agent_id = EXCLUDED.public_agent_id, "
            "display_agent_id = EXCLUDED.display_agent_id, "
            "api_key_hash = EXCLUDED.api_key_hash, "
            "spawn_reason = EXCLUDED.spawn_reason, "
            "bind_ip_ua = EXCLUDED.bind_ip_ua, "
            "trajectory_required = EXCLUDED.trajectory_required, "
            "bind_count = EXCLUDED.bind_count, "
            "bound_at = EXCLUDED.bound_at, "
            "expires_at = EXCLUDED.expires_at, "
            "agent_label = EXCLUDED.agent_label"
            + where_clause,
            session_key,
            agent_uuid,
            pub_id_val,
            disp_id_val,
            api_hash_val,
            spawn_val,
            fp_val,
            trajectory_required,
            bind_count,
            bound_at,
            ttl_ms,
            agent_label,
        )
        if tag == "INSERT 0 1":
            stats.migrated += 1
            if conflict_overwrite:
                stats.overwritten_conflicts += 1
                overwritten_keys.append(session_key)
            else:
                written_keys.append(session_key)
        else:
            if prefer_postgres:
                stats.skipped_existing += 1
            else:
                raced = await pg_conn.fetchrow(
                    "SELECT agent_uuid FROM core.session_bindings "
                    "WHERE session_key = $1 "
                    "AND (expires_at IS NULL OR expires_at > clock_timestamp())",
                    session_key,
                )
                raced_uuid = str(raced["agent_uuid"]) if raced is not None else "<unknown>"
                if raced_uuid == SESSION_UNBOUND_TOMBSTONE_UUID:
                    stats.skipped_existing += 1
                elif raced_uuid != agent_uuid:
                    conflicts.append({
                        "family": "session_bindings",
                        "key": session_key,
                        "redis_key": full_key,
                        "pg_owner": {"agent_uuid": raced_uuid},
                        "redis_owner": {"agent_uuid": agent_uuid},
                    })
                    continue
                else:
                    if not await _reconcile_same_owner():
                        raise PreCommitMigrationError(
                            f"session_bindings:{session_key} could not be reclaimed or reconciled in PostgreSQL"
                        )
                    stats.skipped_existing += 1
        await _record_and_maybe_delete_redis_key(
            redis_client,
            full_key,
            stats,
            processed_keys,
            dry_run=dry_run,
            delete_migrated=delete_migrated,
        )

    # Detect (strict default -> conflict/exit 4) or prune (--prefer-redis) live
    # PostgreSQL-only shadow rows absent from authoritative Redis (e.g. legacy
    # SessionCache.unbind() leftovers under pre-cutover SHADOW=1). Skipped under
    # --prefer-postgres because live PG-only rows are authoritative.
    if not prefer_postgres and await pg_conn.fetchval("SELECT to_regclass('core.session_bindings')"):
        unmatched_rows = await pg_conn.fetch(
            "SELECT session_key, agent_uuid FROM core.session_bindings "
            "WHERE (expires_at IS NULL OR expires_at > clock_timestamp()) "
            f"AND agent_uuid <> '{SESSION_UNBOUND_TOMBSTONE_UUID}' "
            "AND NOT (session_key = ANY($1::text[]))",
            sorted(seen_session_keys),
        )
        if unmatched_rows:
            if not prefer_redis:
                for row in unmatched_rows:
                    key_str = str(row["session_key"])
                    conflicts.append({
                        "family": "session_bindings",
                        "conflict_kind": "pg_only_shadow",
                        "key": key_str,
                        "redis_key": f"{SESSION_PREFIX}{key_str}",
                        "pg_owner": {"agent_uuid": str(row["agent_uuid"])},
                        "redis_owner": None,
                    })
            else:
                unmatched_keys = [str(row["session_key"]) for row in unmatched_rows]
                for row in unmatched_rows:
                    print(
                        f"notice: --prefer-redis pruning unmatched live PostgreSQL-only shadow row in "
                        f"session_bindings for key={str(row['session_key'])!r} "
                        f"(pg_owner={{'agent_uuid': {str(row['agent_uuid'])!r}}}, redis_owner=None)",
                        file=sys.stderr,
                    )
                if dry_run:
                    stats.pruned_pg_only_shadow += len(unmatched_keys)
                else:
                    deleted_rows = await pg_conn.fetch(
                        "DELETE FROM core.session_bindings "
                        "WHERE session_key = ANY($1::text[]) "
                        "AND (expires_at IS NULL OR expires_at > clock_timestamp()) "
                        "RETURNING session_key",
                        unmatched_keys,
                    )
                    stats.pruned_pg_only_shadow += len(deleted_rows)
                    pruned_pg_only_keys.extend(str(r["session_key"]) for r in deleted_rows)


async def _migrate_onboard_pins(
    redis_client: Any,
    pg_conn: Any,
    stats: FamilyStats,
    processed_keys: list[str],
    written_keys: list[str],
    overwritten_keys: list[str],
    pruned_pg_only_keys: list[str],
    conflicts: list[dict[str, Any]],
    *,
    dry_run: bool,
    delete_migrated: bool,
    prefer_redis: bool = False,
    prefer_postgres: bool = False,
    scan_count: int,
) -> None:
    seen_pin_fingerprints: set[str] = set()
    for full_key in await _scan_keys(
        redis_client, f"{ONBOARD_PIN_PREFIX}*", scan_count=scan_count
    ):
        stats.scanned += 1
        fingerprint = full_key[len(ONBOARD_PIN_PREFIX):]
        if not fingerprint:
            stats.skipped_invalid += 1
            continue
        val, pttl = await _read_key_and_pttl(redis_client, full_key)
        if val is None or pttl == -2 or (pttl != -1 and pttl <= 0):
            stats.skipped_expired += 1
            continue
        # Record every non-expired Redis pin key BEFORE TTL-less/malformed
        # continues so a live PG pin is not falsely flagged as pg_only_shadow
        # or pruned under --prefer-redis when Redis holds an unusable payload.
        seen_pin_fingerprints.add(fingerprint)
        if pttl == -1:
            stats.skipped_no_ttl += 1
            await _record_and_maybe_delete_redis_key(
                redis_client,
                full_key,
                stats,
                processed_keys,
                dry_run=dry_run,
                delete_migrated=delete_migrated,
            )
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

        async def _reconcile_same_owner_pin() -> bool:
            if dry_run:
                stats.reconciled_existing += 1
                return True
            upd_tag = await pg_conn.execute(
                "UPDATE core.onboard_pins SET "
                "expires_at = GREATEST("
                "expires_at, "
                "clock_timestamp() + ($4::bigint * INTERVAL '1 millisecond')"
                ") "
                "WHERE fingerprint = $1 AND agent_uuid = $2 "
                "AND client_session_id = $3 AND expires_at > clock_timestamp()",
                fingerprint,
                agent_uuid,
                client_session_id,
                pttl,
            )
            if upd_tag == "UPDATE 1":
                stats.reconciled_existing += 1
                return True
            return False

        existing_row = await pg_conn.fetchrow(
            "SELECT agent_uuid, client_session_id FROM core.onboard_pins "
            "WHERE fingerprint = $1 AND expires_at > clock_timestamp()",
            fingerprint,
        )
        conflict_overwrite = False
        if existing_row is not None:
            if prefer_postgres:
                stats.skipped_existing += 1
                await _record_and_maybe_delete_redis_key(
                    redis_client,
                    full_key,
                    stats,
                    processed_keys,
                    dry_run=dry_run,
                    delete_migrated=delete_migrated,
                )
                continue
            pg_uuid = str(existing_row["agent_uuid"])
            pg_csid = str(existing_row["client_session_id"])
            if pg_uuid != agent_uuid or pg_csid != client_session_id:
                if not prefer_redis:
                    conflicts.append({
                        "family": "onboard_pins",
                        "key": fingerprint,
                        "redis_key": full_key,
                        "pg_owner": {"agent_uuid": pg_uuid, "client_session_id": pg_csid},
                        "redis_owner": {"agent_uuid": agent_uuid, "client_session_id": client_session_id},
                    })
                    continue
                conflict_overwrite = True
                print(
                    f"notice: --prefer-redis overwriting conflicting live PostgreSQL row in "
                    f"onboard_pins for key={fingerprint!r} "
                    f"(pg_owner={{'agent_uuid': {pg_uuid!r}, 'client_session_id': {pg_csid!r}}} -> "
                    f"redis_owner={{'agent_uuid': {agent_uuid!r}, 'client_session_id': {client_session_id!r}}})",
                    file=sys.stderr,
                )
            else:
                if await _reconcile_same_owner_pin():
                    stats.skipped_existing += 1
                    await _record_and_maybe_delete_redis_key(
                        redis_client,
                        full_key,
                        stats,
                        processed_keys,
                        dry_run=dry_run,
                        delete_migrated=delete_migrated,
                    )
                    continue
                # Pin expired/vanished between SELECT and UPDATE: fall through
                # to expired-row reclaim INSERT before pruning Redis.

        if dry_run:
            stats.migrated += 1
            if conflict_overwrite:
                stats.overwritten_conflicts += 1
            continue
        where_clause = (
            ""
            if conflict_overwrite
            else " WHERE core.onboard_pins.expires_at IS NOT NULL "
            "AND core.onboard_pins.expires_at <= clock_timestamp()"
        )
        tag = await pg_conn.execute(
            "INSERT INTO core.onboard_pins (fingerprint, agent_uuid, client_session_id, expires_at) "
            "VALUES ($1, $2, $3, clock_timestamp() + ($4 * INTERVAL '1 millisecond')) "
            "ON CONFLICT (fingerprint) DO UPDATE SET "
            "agent_uuid = EXCLUDED.agent_uuid, "
            "client_session_id = EXCLUDED.client_session_id, "
            "expires_at = EXCLUDED.expires_at"
            + where_clause,
            fingerprint,
            agent_uuid,
            client_session_id,
            pttl,
        )
        if tag == "INSERT 0 1":
            stats.migrated += 1
            if conflict_overwrite:
                stats.overwritten_conflicts += 1
                overwritten_keys.append(fingerprint)
            else:
                written_keys.append(fingerprint)
        else:
            if prefer_postgres:
                stats.skipped_existing += 1
            else:
                raced = await pg_conn.fetchrow(
                    "SELECT agent_uuid, client_session_id FROM core.onboard_pins "
                    "WHERE fingerprint = $1 AND expires_at > clock_timestamp()",
                    fingerprint,
                )
                raced_uuid = str(raced["agent_uuid"]) if raced is not None else "<unknown>"
                raced_csid = str(raced["client_session_id"]) if raced is not None else "<unknown>"
                if raced_uuid != agent_uuid or raced_csid != client_session_id:
                    conflicts.append({
                        "family": "onboard_pins",
                        "key": fingerprint,
                        "redis_key": full_key,
                        "pg_owner": {"agent_uuid": raced_uuid, "client_session_id": raced_csid},
                        "redis_owner": {"agent_uuid": agent_uuid, "client_session_id": client_session_id},
                    })
                    continue
                if not await _reconcile_same_owner_pin():
                    raise PreCommitMigrationError(
                        f"onboard_pins:{fingerprint} could not be reclaimed or reconciled in PostgreSQL"
                    )
                stats.skipped_existing += 1
        await _record_and_maybe_delete_redis_key(
            redis_client,
            full_key,
            stats,
            processed_keys,
            dry_run=dry_run,
            delete_migrated=delete_migrated,
        )

    # Detect (strict default -> conflict/exit 4) or prune (--prefer-redis) live
    # PostgreSQL-only onboard_pins shadow rows absent from authoritative Redis.
    # Skipped under --prefer-postgres because live PG-only pins are authoritative.
    if not prefer_postgres and await pg_conn.fetchval("SELECT to_regclass('core.onboard_pins')"):
        unmatched_pins = await pg_conn.fetch(
            "SELECT fingerprint, agent_uuid, client_session_id FROM core.onboard_pins "
            "WHERE expires_at > clock_timestamp() "
            "AND NOT (fingerprint = ANY($1::text[]))",
            sorted(seen_pin_fingerprints),
        )
        if unmatched_pins:
            if not prefer_redis:
                for row in unmatched_pins:
                    fp_str = str(row["fingerprint"])
                    conflicts.append({
                        "family": "onboard_pins",
                        "conflict_kind": "pg_only_shadow",
                        "key": fp_str,
                        "redis_key": f"{ONBOARD_PIN_PREFIX}{fp_str}",
                        "pg_owner": {
                            "agent_uuid": str(row["agent_uuid"]),
                            "client_session_id": str(row["client_session_id"]),
                        },
                        "redis_owner": None,
                    })
            else:
                unmatched_fps = [str(row["fingerprint"]) for row in unmatched_pins]
                for row in unmatched_pins:
                    print(
                        f"notice: --prefer-redis pruning unmatched live PostgreSQL-only shadow row in "
                        f"onboard_pins for key={str(row['fingerprint'])!r} "
                        f"(pg_owner={{'agent_uuid': {str(row['agent_uuid'])!r}, "
                        f"'client_session_id': {str(row['client_session_id'])!r}}}, redis_owner=None)",
                        file=sys.stderr,
                    )
                if dry_run:
                    stats.pruned_pg_only_shadow += len(unmatched_fps)
                else:
                    deleted_rows = await pg_conn.fetch(
                        "DELETE FROM core.onboard_pins "
                        "WHERE fingerprint = ANY($1::text[]) "
                        "AND expires_at > clock_timestamp() "
                        "RETURNING fingerprint",
                        unmatched_fps,
                    )
                    stats.pruned_pg_only_shadow += len(deleted_rows)
                    pruned_pg_only_keys.extend(str(r["fingerprint"]) for r in deleted_rows)


async def _migrate_identity_anchors(
    redis_client: Any,
    pg_conn: Any,
    stats: FamilyStats,
    processed_keys: list[str],
    written_keys: list[str],
    overwritten_keys: list[str],
    pruned_pg_only_keys: list[str],
    conflicts: list[dict[str, Any]],
    *,
    dry_run: bool,
    delete_migrated: bool,
    prefer_redis: bool = False,
    prefer_postgres: bool = False,
    scan_count: int,
) -> None:
    seen_anchor_fingerprints: set[str] = set()
    for full_key in await _scan_keys(
        redis_client, f"{IDENTITY_ANCHOR_PREFIX}*", scan_count=scan_count
    ):
        stats.scanned += 1
        fingerprint = full_key[len(IDENTITY_ANCHOR_PREFIX):]
        if not fingerprint:
            stats.skipped_invalid += 1
            continue
        val, pttl = await _read_key_and_pttl(redis_client, full_key)
        if val is None or pttl == -2 or (pttl != -1 and pttl <= 0):
            stats.skipped_expired += 1
            continue
        # Record every non-expired Redis anchor key BEFORE TTL-less/malformed
        # continues so a live PG anchor is not falsely flagged as pg_only_shadow
        # or pruned under --prefer-redis when Redis holds an unusable payload.
        seen_anchor_fingerprints.add(fingerprint)
        if pttl == -1:
            stats.skipped_no_ttl += 1
            await _record_and_maybe_delete_redis_key(
                redis_client,
                full_key,
                stats,
                processed_keys,
                dry_run=dry_run,
                delete_migrated=delete_migrated,
            )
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

        csid_val = client_session_id if isinstance(client_session_id, str) and client_session_id else None

        async def _reconcile_same_owner_anchor() -> bool:
            if dry_run:
                stats.reconciled_existing += 1
                return True
            upd_tag = await pg_conn.execute(
                "UPDATE core.identity_anchors SET "
                "session_key = COALESCE(NULLIF($3, ''), session_key), "
                "client_session_id = COALESCE(NULLIF($4, ''), client_session_id), "
                "expires_at = GREATEST("
                "expires_at, "
                "clock_timestamp() + ($5::bigint * INTERVAL '1 millisecond')"
                "), "
                "updated_at = clock_timestamp() "
                "WHERE fingerprint = $1 AND agent_uuid = $2 "
                "AND expires_at > clock_timestamp()",
                fingerprint,
                agent_uuid,
                session_key,
                csid_val,
                pttl,
            )
            if upd_tag == "UPDATE 1":
                stats.reconciled_existing += 1
                return True
            return False

        existing_row = await pg_conn.fetchrow(
            "SELECT agent_uuid FROM core.identity_anchors "
            "WHERE fingerprint = $1 AND expires_at > clock_timestamp()",
            fingerprint,
        )
        conflict_overwrite = False
        if existing_row is not None:
            if prefer_postgres:
                stats.skipped_existing += 1
                await _record_and_maybe_delete_redis_key(
                    redis_client,
                    full_key,
                    stats,
                    processed_keys,
                    dry_run=dry_run,
                    delete_migrated=delete_migrated,
                )
                continue
            pg_uuid = str(existing_row["agent_uuid"])
            if pg_uuid != agent_uuid:
                if not prefer_redis:
                    conflicts.append({
                        "family": "identity_anchors",
                        "key": fingerprint,
                        "redis_key": full_key,
                        "pg_owner": {"agent_uuid": pg_uuid},
                        "redis_owner": {"agent_uuid": agent_uuid},
                    })
                    continue
                conflict_overwrite = True
                print(
                    f"notice: --prefer-redis overwriting conflicting live PostgreSQL row in "
                    f"identity_anchors for key={fingerprint!r} "
                    f"(pg_owner={{'agent_uuid': {pg_uuid!r}}} -> "
                    f"redis_owner={{'agent_uuid': {agent_uuid!r}}})",
                    file=sys.stderr,
                )
            else:
                if await _reconcile_same_owner_anchor():
                    stats.skipped_existing += 1
                    await _record_and_maybe_delete_redis_key(
                        redis_client,
                        full_key,
                        stats,
                        processed_keys,
                        dry_run=dry_run,
                        delete_migrated=delete_migrated,
                    )
                    continue
                # Anchor expired/vanished between SELECT and UPDATE: fall
                # through to expired-row reclaim INSERT before pruning Redis.

        if dry_run:
            stats.migrated += 1
            if conflict_overwrite:
                stats.overwritten_conflicts += 1
            continue
        where_clause = (
            ""
            if conflict_overwrite
            else " WHERE core.identity_anchors.expires_at IS NOT NULL "
            "AND core.identity_anchors.expires_at <= clock_timestamp()"
        )
        tag = await pg_conn.execute(
            "INSERT INTO core.identity_anchors "
            "(fingerprint, agent_uuid, session_key, client_session_id, expires_at, updated_at) "
            "VALUES ($1, $2, $3, $4, clock_timestamp() + ($5 * INTERVAL '1 millisecond'), clock_timestamp()) "
            "ON CONFLICT (fingerprint) DO UPDATE SET "
            "agent_uuid = EXCLUDED.agent_uuid, "
            "session_key = EXCLUDED.session_key, "
            "client_session_id = EXCLUDED.client_session_id, "
            "expires_at = EXCLUDED.expires_at, "
            "updated_at = clock_timestamp()"
            + where_clause,
            fingerprint,
            agent_uuid,
            session_key,
            client_session_id if isinstance(client_session_id, str) else None,
            pttl,
        )
        if tag == "INSERT 0 1":
            stats.migrated += 1
            if conflict_overwrite:
                stats.overwritten_conflicts += 1
                overwritten_keys.append(fingerprint)
            else:
                written_keys.append(fingerprint)
        else:
            if prefer_postgres:
                stats.skipped_existing += 1
            else:
                raced = await pg_conn.fetchrow(
                    "SELECT agent_uuid FROM core.identity_anchors "
                    "WHERE fingerprint = $1 AND expires_at > clock_timestamp()",
                    fingerprint,
                )
                raced_uuid = str(raced["agent_uuid"]) if raced is not None else "<unknown>"
                if raced_uuid != agent_uuid:
                    conflicts.append({
                        "family": "identity_anchors",
                        "key": fingerprint,
                        "redis_key": full_key,
                        "pg_owner": {"agent_uuid": raced_uuid},
                        "redis_owner": {"agent_uuid": agent_uuid},
                    })
                    continue
                if not await _reconcile_same_owner_anchor():
                    raise PreCommitMigrationError(
                        f"identity_anchors:{fingerprint} could not be reclaimed or reconciled in PostgreSQL"
                    )
                stats.skipped_existing += 1
        await _record_and_maybe_delete_redis_key(
            redis_client,
            full_key,
            stats,
            processed_keys,
            dry_run=dry_run,
            delete_migrated=delete_migrated,
        )

    # Detect (strict default -> conflict/exit 4) or prune (--prefer-redis) live
    # PostgreSQL-only identity_anchors shadow rows absent from authoritative
    # Redis. Skipped under --prefer-postgres because live PG-only anchors are
    # authoritative.
    if not prefer_postgres and await pg_conn.fetchval("SELECT to_regclass('core.identity_anchors')"):
        unmatched_anchors = await pg_conn.fetch(
            "SELECT fingerprint, agent_uuid, session_key, client_session_id "
            "FROM core.identity_anchors "
            "WHERE expires_at > clock_timestamp() "
            "AND NOT (fingerprint = ANY($1::text[]))",
            sorted(seen_anchor_fingerprints),
        )
        if unmatched_anchors:
            if not prefer_redis:
                for row in unmatched_anchors:
                    fp_str = str(row["fingerprint"])
                    conflicts.append({
                        "family": "identity_anchors",
                        "conflict_kind": "pg_only_shadow",
                        "key": fp_str,
                        "redis_key": f"{IDENTITY_ANCHOR_PREFIX}{fp_str}",
                        "pg_owner": {"agent_uuid": str(row["agent_uuid"])},
                        "redis_owner": None,
                    })
            else:
                unmatched_fps = [str(row["fingerprint"]) for row in unmatched_anchors]
                for row in unmatched_anchors:
                    print(
                        f"notice: --prefer-redis pruning unmatched live PostgreSQL-only shadow row in "
                        f"identity_anchors for key={str(row['fingerprint'])!r} "
                        f"(pg_owner={{'agent_uuid': {str(row['agent_uuid'])!r}}}, redis_owner=None)",
                        file=sys.stderr,
                    )
                if dry_run:
                    stats.pruned_pg_only_shadow += len(unmatched_fps)
                else:
                    deleted_rows = await pg_conn.fetch(
                        "DELETE FROM core.identity_anchors "
                        "WHERE fingerprint = ANY($1::text[]) "
                        "AND expires_at > clock_timestamp() "
                        "RETURNING fingerprint",
                        unmatched_fps,
                    )
                    stats.pruned_pg_only_shadow += len(deleted_rows)
                    pruned_pg_only_keys.extend(str(r["fingerprint"]) for r in deleted_rows)


async def _migrate_provider_cooldowns(
    redis_client: Any,
    pg_conn: Any,
    stats: FamilyStats,
    processed_keys: list[str],
    written_keys: list[str],
    *,
    dry_run: bool,
    delete_migrated: bool,
    scan_count: int,
) -> None:
    table_reg = await pg_conn.fetchval("SELECT to_regclass('core.provider_cooldowns')")
    if table_reg is None:
        # Pre-090 database: skip gracefully without deleting Redis cooldown keys.
        print(
            "notice: core.provider_cooldowns table not present; skipping unitares:host_cooldown:* migration.",
            file=sys.stderr,
        )
        return

    for full_key in await _scan_keys(
        redis_client, f"{HOST_COOLDOWN_PREFIX}*", scan_count=scan_count
    ):
        stats.scanned += 1
        host_id = full_key[len(HOST_COOLDOWN_PREFIX):]
        if not host_id:
            stats.skipped_invalid += 1
            continue
        val, pttl = await _read_key_and_pttl(redis_client, full_key)
        if val is None or pttl == -2 or (pttl != -1 and pttl <= 0):
            stats.skipped_expired += 1
            continue
        if pttl == -1:
            stats.skipped_no_ttl += 1
            await _record_and_maybe_delete_redis_key(
                redis_client,
                full_key,
                stats,
                processed_keys,
                dry_run=dry_run,
                delete_migrated=delete_migrated,
            )
            continue
        try:
            data = json.loads(val)
            if not isinstance(data, dict):
                raise ValueError("not a dict")
            raw_retry_after = data["retry_after"]
            if isinstance(raw_retry_after, bool):
                raise ValueError("bool retry_after")
            retry_after = float(raw_retry_after)
            if not math.isfinite(retry_after):
                raise ValueError("non-finite retry_after")
            retry_after_source = data.get("retry_after_source")
            if retry_after_source not in ("provider", "backoff"):
                raise ValueError("invalid retry_after_source")
            raw_failures = data.get("failures")
            if isinstance(raw_failures, bool):
                raise ValueError("bool failures")
            failures = min(max(int(raw_failures or 1), 1), 2_147_483_647)
            detail = str(data.get("detail") or "")[:200]
            raw_recorded_at = data.get("recorded_at")
            if isinstance(raw_recorded_at, bool):
                raise ValueError("bool recorded_at")
            recorded_at = float(raw_recorded_at or 0.0)
            if not math.isfinite(recorded_at):
                recorded_at = 0.0
            raw_reason = data.get("reason")
            reason = raw_reason if isinstance(raw_reason, str) else None
        except (json.JSONDecodeError, TypeError, ValueError, KeyError):
            stats.skipped_invalid += 1
            continue
        if dry_run:
            live_exists = await pg_conn.fetchval(
                "SELECT 1 FROM core.provider_cooldowns "
                "WHERE host_id = $1 AND expires_at > clock_timestamp()",
                host_id,
            )
            if live_exists:
                stats.skipped_existing += 1
            else:
                stats.migrated += 1
            continue
        tag = await pg_conn.execute(
            "INSERT INTO core.provider_cooldowns "
            "(host_id, reason, retry_after, retry_after_source, failures, "
            "detail, recorded_at, expires_at, updated_at) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7, "
            "clock_timestamp() + ($8 * INTERVAL '1 millisecond'), clock_timestamp()) "
            "ON CONFLICT (host_id) DO UPDATE SET "
            "reason = EXCLUDED.reason, "
            "retry_after = EXCLUDED.retry_after, "
            "retry_after_source = EXCLUDED.retry_after_source, "
            "failures = EXCLUDED.failures, "
            "detail = EXCLUDED.detail, "
            "recorded_at = EXCLUDED.recorded_at, "
            "expires_at = EXCLUDED.expires_at, "
            "updated_at = clock_timestamp() "
            "WHERE core.provider_cooldowns.expires_at IS NOT NULL "
            "AND core.provider_cooldowns.expires_at <= clock_timestamp()",
            host_id,
            reason,
            retry_after,
            retry_after_source,
            failures,
            detail,
            recorded_at,
            pttl,
        )
        if tag == "INSERT 0 1":
            stats.migrated += 1
            written_keys.append(host_id)
        else:
            stats.skipped_existing += 1
        await _record_and_maybe_delete_redis_key(
            redis_client,
            full_key,
            stats,
            processed_keys,
            dry_run=dry_run,
            delete_migrated=delete_migrated,
        )


async def migrate_redis_to_postgres(
    redis_client: Any,
    pg_conn: Any,
    *,
    dry_run: bool = False,
    delete_migrated: bool = False,
    prefer_redis: bool = False,
    prefer_postgres: bool = False,
    scan_count: int = 200,
) -> MigrationReport:
    """Copy live legacy Redis keys into PostgreSQL without silently overwriting live rows.

    By default (``prefer_redis=False, prefer_postgres=False``), if any live
    Redis session binding, onboard pin, or identity anchor disagrees on owner
    with an unexpired PostgreSQL row (or an unmatched live PostgreSQL-only
    shadow row exists), rolls back the PostgreSQL transaction cleanly without
    pruning any Redis key and raises ``MigrationConflictError`` (exit ``4``).

    When ``prefer_redis=True`` (explicit operator resolution for pre-cutover
    ``UNITARES_SESSION_MIRROR_SHADOW=1`` divergence where Redis was
    authoritative), conflicting live PostgreSQL shadow rows are overwritten from
    Redis and unmatched live PG-only shadow rows are pruned inside the single
    PostgreSQL transaction.

    When ``prefer_postgres=True`` (detaching optional Redis from a host already
    running PostgreSQL as primary), every existing live PostgreSQL row and
    unmatched live PG-only row is authoritative and left untouched while any
    remaining Redis-only keys (e.g., OAuth tokens, unpromoted bindings/pins/
    anchors/cooldowns) are migrated into PostgreSQL and stale Redis keys are
    staged for pruning.
    """
    if prefer_redis and prefer_postgres:
        raise ValueError("prefer_redis and prefer_postgres are mutually exclusive")

    report = MigrationReport(
        dry_run=dry_run,
        delete_migrated=(delete_migrated and not dry_run),
        prefer_redis=prefer_redis,
        prefer_postgres=prefer_postgres,
    )

    async def _run_all() -> None:
        # Always defer Redis deletion until all families succeed cleanly with
        # zero owner conflicts (and after PostgreSQL COMMIT when transactional).
        await _migrate_oauth_state(
            redis_client,
            pg_conn,
            report.families["oauth_state"],
            report.processed_redis_keys,
            report.written_pg_keys["oauth_state"],
            dry_run=dry_run,
            delete_migrated=False,
            scan_count=scan_count,
        )
        await _migrate_session_bindings(
            redis_client,
            pg_conn,
            report.families["session_bindings"],
            report.processed_redis_keys,
            report.written_pg_keys["session_bindings"],
            report.overwritten_pg_keys["session_bindings"],
            report.pruned_pg_only_keys["session_bindings"],
            report.conflicts,
            dry_run=dry_run,
            delete_migrated=False,
            prefer_redis=prefer_redis,
            prefer_postgres=prefer_postgres,
            scan_count=scan_count,
        )
        await _migrate_onboard_pins(
            redis_client,
            pg_conn,
            report.families["onboard_pins"],
            report.processed_redis_keys,
            report.written_pg_keys["onboard_pins"],
            report.overwritten_pg_keys["onboard_pins"],
            report.pruned_pg_only_keys["onboard_pins"],
            report.conflicts,
            dry_run=dry_run,
            delete_migrated=False,
            prefer_redis=prefer_redis,
            prefer_postgres=prefer_postgres,
            scan_count=scan_count,
        )
        await _migrate_identity_anchors(
            redis_client,
            pg_conn,
            report.families["identity_anchors"],
            report.processed_redis_keys,
            report.written_pg_keys["identity_anchors"],
            report.overwritten_pg_keys["identity_anchors"],
            report.pruned_pg_only_keys["identity_anchors"],
            report.conflicts,
            dry_run=dry_run,
            delete_migrated=False,
            prefer_redis=prefer_redis,
            prefer_postgres=prefer_postgres,
            scan_count=scan_count,
        )
        await _migrate_provider_cooldowns(
            redis_client,
            pg_conn,
            report.families["provider_cooldowns"],
            report.processed_redis_keys,
            report.written_pg_keys["provider_cooldowns"],
            dry_run=dry_run,
            delete_migrated=False,
            scan_count=scan_count,
        )

    def _emit_conflict_warnings() -> None:
        for c in report.conflicts:
            kind = c.get("conflict_kind") or "owner_mismatch"
            print(
                f"warning: owner conflict ({kind}) in {c['family']} for key={c['key']!r} "
                f"(redis_key={c['redis_key']!r}): pg_owner={c['pg_owner']} "
                f"vs redis_owner={c['redis_owner']}",
                file=sys.stderr,
            )

    async def _delete_processed_keys() -> None:
        if not (delete_migrated and not dry_run and report.processed_redis_keys):
            return
        prefix_to_family = (
            (OAUTH_PREFIX, "oauth_state"),
            (SESSION_PREFIX, "session_bindings"),
            (ONBOARD_PIN_PREFIX, "onboard_pins"),
            (IDENTITY_ANCHOR_PREFIX, "identity_anchors"),
            (HOST_COOLDOWN_PREFIX, "provider_cooldowns"),
        )
        for full_key in report.processed_redis_keys:
            removed = await asyncio.wait_for(
                redis_client.delete(full_key),
                timeout=_REDIS_OP_TIMEOUT,
            )
            if removed:
                for prefix, fam in prefix_to_family:
                    if full_key.startswith(prefix):
                        report.families[fam].deleted_from_redis += 1
                        break

    async def _record_pg_reconciled_marker() -> bool:
        if dry_run:
            return False
        has_runtime_state = bool(
            await pg_conn.fetchval("SELECT to_regclass('core.runtime_state') IS NOT NULL")
        )
        if not has_runtime_state:
            return False
        existing = await pg_conn.fetchval(
            "SELECT value FROM core.runtime_state WHERE key = 'session_primary_mode'"
        )
        already_reconciled = existing == "postgres_reconciled"
        await pg_conn.execute(
            """
            INSERT INTO core.runtime_state (key, value, updated_at)
            VALUES ('session_primary_mode', 'postgres_reconciled', clock_timestamp())
            ON CONFLICT (key) DO UPDATE
            SET value = EXCLUDED.value,
                updated_at = EXCLUDED.updated_at
            """
        )
        return not already_reconciled

    if not dry_run and hasattr(pg_conn, "transaction"):
        # Wrap all PG writes (including the durable core.runtime_state
        # reconciliation marker) in a single explicit transaction so an owner or
        # PG-only shadow conflict rolls back cleanly and raises
        # MigrationConflictError (exit 4), while any other pre-commit failure
        # rolls back cleanly and raises PreCommitMigrationError (exit 3).
        # Errors during/after commit (or if rollback itself fails) raise a
        # normal exception (non-3/4 exit) so callers block rollback by default.
        tr = pg_conn.transaction()
        await tr.start()
        commit_attempted = False
        try:
            await _run_all()
            if report.conflicts:
                _emit_conflict_warnings()
                raise MigrationConflictError(report.conflicts)
            report.reconciled_marker_written = await _record_pg_reconciled_marker()
            commit_attempted = True
            await tr.commit()
        except BaseException as exc:
            if not commit_attempted:
                try:
                    await tr.rollback()
                except BaseException as rb_exc:
                    raise RuntimeError(
                        f"migration failed ({exc}) and PostgreSQL rollback could not be confirmed ({rb_exc})"
                    ) from exc
                if isinstance(exc, PreCommitMigrationError):
                    raise
                raise PreCommitMigrationError(str(exc)) from exc
            raise
        await _delete_processed_keys()
    else:
        await _run_all()
        if report.conflicts:
            _emit_conflict_warnings()
            raise MigrationConflictError(report.conflicts)
        if not dry_run:
            report.reconciled_marker_written = await _record_pg_reconciled_marker()
        await _delete_processed_keys()
    return report


async def _wait_for_redis(redis_client: Any, *, timeout_seconds: float) -> None:
    deadline = asyncio.get_running_loop().time() + max(1.0, timeout_seconds)
    last_err: Exception | None = None
    while True:
        remaining = deadline - asyncio.get_running_loop().time()
        try:
            await asyncio.wait_for(
                redis_client.ping(),
                timeout=max(0.1, min(_REDIS_OP_TIMEOUT, remaining)),
            )
            return
        except Exception as exc:
            last_err = exc
            if asyncio.get_running_loop().time() >= deadline:
                raise RuntimeError(
                    f"Redis did not become ready within {timeout_seconds:.0f}s: {last_err}"
                ) from last_err
            await asyncio.sleep(0.5)


def _open_redis_client(aioredis: Any, explicit_redis_url: str | None) -> Any:
    """Open an async Redis client honoring explicit --redis-url, Sentinel env, or REDIS_URL.

    Precedence matches ``src/cache/redis_client.py``:
    - An explicit ``--redis-url`` CLI flag connects directly to that URL.
    - Otherwise, non-empty ``REDIS_SENTINEL_HOSTS`` connects via Redis Sentinel
      using ``REDIS_SENTINEL_MASTER`` (default ``mymaster``).
    - Otherwise, connects via ``REDIS_URL`` (default ``redis://localhost:6379/0``).
    """
    if explicit_redis_url:
        return aioredis.from_url(explicit_redis_url, decode_responses=True, socket_timeout=5.0)

    sentinel_raw = os.environ.get("REDIS_SENTINEL_HOSTS", "").strip()
    if sentinel_raw:
        sentinel_hosts: list[tuple[str, int]] = []
        for entry in sentinel_raw.split(","):
            entry = entry.strip()
            if not entry:
                continue
            if ":" in entry:
                host, port_s = entry.rsplit(":", 1)
                sentinel_hosts.append((host, int(port_s)))
            else:
                sentinel_hosts.append((entry, 26379))
        if not sentinel_hosts:
            raise ValueError("REDIS_SENTINEL_HOSTS is set but contains no valid host entries")
        master_name = os.environ.get("REDIS_SENTINEL_MASTER", "").strip() or "mymaster"
        sentinel = aioredis.Sentinel(
            sentinel_hosts,
            socket_timeout=5.0,
            socket_connect_timeout=5.0,
        )
        return sentinel.master_for(master_name, decode_responses=True)

    redis_url = os.environ.get("REDIS_URL") or "redis://localhost:6379/0"
    return aioredis.from_url(redis_url, decode_responses=True, socket_timeout=5.0)


async def _run_cli(args: argparse.Namespace) -> int:
    if args.delete_keys_file and args.revert_pg_keys_file:
        print(
            "error: --delete-keys-file and --revert-pg-keys-file are mutually exclusive",
            file=sys.stderr,
        )
        return 2

    if args.revert_pg_keys_file:
        written_pg_keys, revert_reconciled_marker = _load_revert_payload_file(
            args.revert_pg_keys_file
        )
        if not any(written_pg_keys.values()) and not revert_reconciled_marker:
            result: dict[str, Any] = {
                "dry_run": args.dry_run,
                "total_requested": 0,
                "total_reverted": 0,
                "reconciled_marker_reverted": False,
                "tables": {name: {"requested": 0, "reverted": 0} for name in _PG_REVERT_TABLES},
            }
            if args.json:
                print(json.dumps(result, separators=(",", ":")))
            else:
                print("Legacy PostgreSQL revert: 0/0 row(s) removed")
            return 0
        import asyncpg

        database_url = args.database_url or os.environ.get("DB_POSTGRES_URL")
        if not database_url:
            print(
                "error: PostgreSQL DSN required via --database-url or DB_POSTGRES_URL",
                file=sys.stderr,
            )
            return 2
        pg_conn = await asyncpg.connect(database_url, timeout=10.0)
        try:
            async with pg_conn.transaction():
                result = await revert_pg_keys(
                    pg_conn,
                    written_pg_keys,
                    dry_run=args.dry_run,
                    revert_reconciled_marker=revert_reconciled_marker,
                )
        finally:
            await pg_conn.close()
        if args.json:
            print(json.dumps(result, separators=(",", ":")))
        else:
            mode = "dry-run" if args.dry_run else "applied"
            print(
                f"Legacy PostgreSQL revert ({mode}): "
                f"{result['total_reverted']}/{result['total_requested']} row(s) removed"
            )
        return 0

    import redis.asyncio as aioredis

    if args.delete_keys_file:
        keys = _load_keys_file(args.delete_keys_file)
        if not keys:
            prune_result = {"requested": 0, "deleted_from_redis": 0}
            if args.json:
                print(json.dumps(prune_result, separators=(",", ":")))
            else:
                print("Legacy Redis prune: 0/0 key(s) removed from Redis")
            return 0
        redis_client = _open_redis_client(aioredis, args.redis_url)
        try:
            await _wait_for_redis(redis_client, timeout_seconds=args.redis_wait_seconds)
            prune_result = await delete_redis_keys(redis_client, keys, dry_run=args.dry_run)
        finally:
            try:
                await asyncio.wait_for(redis_client.aclose(), timeout=_REDIS_OP_TIMEOUT)
            except Exception as close_exc:
                print(
                    f"warning: Redis client close failed after prune: {close_exc}",
                    file=sys.stderr,
                )
        if args.json:
            print(json.dumps(prune_result, separators=(",", ":")))
        else:
            mode = "dry-run" if args.dry_run else "applied"
            print(
                f"Legacy Redis prune ({mode}): "
                f"{prune_result['deleted_from_redis']}/{prune_result['requested']} key(s) removed from Redis"
            )
        return 0

    if args.prefer_redis and args.prefer_postgres:
        print(
            "error: --prefer-redis and --prefer-postgres are mutually exclusive",
            file=sys.stderr,
        )
        return 2

    if args.write_migrated_keys_file and args.dry_run:
        print(
            "error: --write-migrated-keys-file cannot be combined with --dry-run",
            file=sys.stderr,
        )
        return 2

    import asyncpg

    database_url = args.database_url or os.environ.get("DB_POSTGRES_URL")
    if not database_url:
        print(
            "error: PostgreSQL DSN required via --database-url or DB_POSTGRES_URL",
            file=sys.stderr,
        )
        return 2

    try:
        redis_client = _open_redis_client(aioredis, args.redis_url)
    except Exception as exc:
        raise PreCommitMigrationError(str(exc)) from exc
    pg_conn = None
    try:
        try:
            await _wait_for_redis(redis_client, timeout_seconds=args.redis_wait_seconds)
            pg_conn = await asyncpg.connect(database_url, timeout=10.0)
        except Exception as exc:
            raise PreCommitMigrationError(str(exc)) from exc
        report = await migrate_redis_to_postgres(
            redis_client,
            pg_conn,
            dry_run=args.dry_run,
            delete_migrated=args.delete_migrated,
            prefer_redis=args.prefer_redis,
            prefer_postgres=args.prefer_postgres,
            scan_count=args.scan_count,
        )
    finally:
        # Never turn a committed migration into a non-zero exit on connection
        # teardown errors; log a warning to stderr instead.
        if pg_conn is not None:
            try:
                await pg_conn.close()
            except Exception as close_exc:
                print(
                    f"warning: PostgreSQL connection close failed after migration: {close_exc}",
                    file=sys.stderr,
                )
        try:
            await asyncio.wait_for(redis_client.aclose(), timeout=_REDIS_OP_TIMEOUT)
        except Exception as close_exc:
            print(
                f"warning: Redis client close failed after migration: {close_exc}",
                file=sys.stderr,
            )

    if args.write_migrated_keys_file:
        _write_keys_file(
            args.write_migrated_keys_file,
            report.processed_redis_keys,
            written_pg_keys=report.written_pg_keys,
            reconciled_marker_written=report.reconciled_marker_written,
        )

    invalid_notes = [
        f"{name}={s.skipped_invalid}"
        for name, s in report.families.items()
        if s.skipped_invalid > 0
    ]
    if invalid_notes:
        print(
            "warning: skipped invalid/non-UUID Redis entries ("
            + ", ".join(invalid_notes)
            + "); core.session_bindings and core.onboard_pins enforce "
            "CHECK (agent_uuid ~ '^[0-9a-fA-F-]{36}$').",
            file=sys.stderr,
        )

    if args.json:
        print(json.dumps(report.to_dict(), separators=(",", ":")))
    else:
        verb = "would migrate" if report.dry_run else "migrated"
        parts = [
            f"{name}: {s.migrated}/{s.scanned} {verb} "
            f"(existing={s.skipped_existing}, expired={s.skipped_expired}, "
            f"no_ttl={s.skipped_no_ttl}, invalid={s.skipped_invalid}, "
            + (
                f"overwritten_conflicts={s.overwritten_conflicts}, "
                if s.overwritten_conflicts > 0 or report.prefer_redis
                else ""
            )
            + (
                f"pruned_pg_only_shadow={s.pruned_pg_only_shadow}, "
                if s.pruned_pg_only_shadow > 0 or report.prefer_redis
                else ""
            )
            + f"deleted_redis={s.deleted_from_redis})"
            for name, s in report.families.items()
        ]
        conflict_note = (
            f", {report.total_overwritten_conflicts} conflict(s) overwritten, "
            f"{report.total_pruned_pg_only_shadow} unmatched PG-only shadow row(s) pruned (--prefer-redis)"
            if (
                report.total_overwritten_conflicts > 0
                or report.total_pruned_pg_only_shadow > 0
                or report.prefer_redis
            )
            else ""
        )
        print(
            f"Legacy Redis -> PostgreSQL ({'dry-run' if report.dry_run else 'applied'}): "
            f"{report.total_migrated}/{report.total_scanned} key(s) {verb}"
            f"{conflict_note}, "
            f"{report.total_deleted_from_redis} removed from Redis "
            f"[{'; '.join(parts)}]"
        )
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Idempotently migrate legacy UNITARES Redis runtime state into PostgreSQL. "
            "IMPORTANT: stop all UNITARES server writers (governance-mcp / LaunchAgent / "
            "brew services stop unitares, plus unitares-lease-plane if running) BEFORE "
            "running this tool so live OAuth refresh rotations or session writes cannot "
            "race the scan."
        ),
        epilog=(
            "Manual cutover sequence (writers MUST stay stopped during steps 1-2): "
            "(1) Stop all UNITARES server writers while keeping PostgreSQL and Redis up; "
            "(2) Run this script to copy legacy keys into PostgreSQL; "
            "(3) Start the upgraded PostgreSQL-primary server; "
            "(4) Prune/retire optional Redis."
        ),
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
        help="Inspect Redis and PostgreSQL without inserting or deleting any keys.",
    )
    parser.add_argument(
        "--delete-migrated",
        action="store_true",
        help=(
            "Delete each processed key (migrated, live-existing, or TTL-less orphan) "
            "from Redis after PostgreSQL commits, preventing later re-import of "
            "consumed tokens or unbound sessions. Ignored under --dry-run."
        ),
    )
    parser.add_argument(
        "--prefer-redis",
        action="store_true",
        help=(
            "Resolve live Redis vs PostgreSQL owner conflicts in session_bindings, "
            "onboard_pins, and identity_anchors by overwriting conflicting PostgreSQL "
            "shadow rows from Redis and pruning unmatched PG-only shadow rows (use "
            "ONLY when upgrading from pre-cutover UNITARES_SESSION_MIRROR_SHADOW=1 "
            "where Redis was authoritative). Mutually exclusive with --prefer-postgres. "
            "Default is strict fail-closed abort (exit 4 for conflicts; exit 3 for other pre-commit errors)."
        ),
    )
    parser.add_argument(
        "--prefer-postgres",
        action="store_true",
        help=(
            "Treat every live PostgreSQL row and PG-only row in session_bindings, "
            "onboard_pins, and identity_anchors as authoritative (leaving PG rows "
            "untouched while migrating remaining Redis-only keys and staging stale "
            "Redis keys for pruning). Use when detaching optional Redis from a host "
            "already running PostgreSQL as primary. Mutually exclusive with --prefer-redis. "
            "Default is strict fail-closed abort (exit 4 for conflicts; exit 3 for other pre-commit errors)."
        ),
    )
    parser.add_argument(
        "--write-migrated-keys-file",
        default=None,
        help=(
            "Phase-1 two-phase cutover: write processed Redis keys as JSON to PATH "
            "without deleting them from Redis yet, so rollback leaves Redis intact."
        ),
    )
    parser.add_argument(
        "--delete-keys-file",
        default=None,
        help=(
            "Phase-2 two-phase cutover: read Redis keys from PATH (or '-' for stdin) "
            "and delete ONLY those keys from Redis (no PostgreSQL connection needed)."
        ),
    )
    parser.add_argument(
        "--revert-pg-keys-file",
        default=None,
        help=(
            "Rollback helper for two-phase cutover: read written_pg_keys JSON from "
            "PATH (or '-' for stdin) and delete ONLY those rows written in Phase 1 "
            "from PostgreSQL (leaving pre-existing live PG rows and Redis intact)."
        ),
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
    except ConflictMigrationError as exc:
        print(
            f"error: Redis-to-PostgreSQL migration rolled back before commit due to conflict: {exc}",
            file=sys.stderr,
        )
        return EXIT_CONFLICT_ROLLBACK
    except PreCommitMigrationError as exc:
        print(
            f"error: Redis-to-PostgreSQL migration rolled back before commit: {exc}",
            file=sys.stderr,
        )
        return EXIT_PRE_COMMIT_ROLLBACK
    except Exception as exc:
        print(f"error: Redis-to-PostgreSQL migration failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
