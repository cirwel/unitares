"""Static and wiring checks for migration 090 (durable runtime state)."""

from __future__ import annotations

import re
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
    """core.identity_anchors belongs in PR 3B alongside its reader/writer."""
    assert "identity_anchors" not in MIGRATION.read_text(encoding="utf-8")
    assert "identity_anchors" not in SCHEMA.read_text(encoding="utf-8")


def test_migration_090_and_schema_sql_cleanup_match_and_reap_five_tables():
    mig_body = _cleanup_fn_body(MIGRATION.read_text(encoding="utf-8"))
    schema_body = _cleanup_fn_body(SCHEMA.read_text(encoding="utf-8"))
    assert schema_body == mig_body
    for table in (
        "core.sessions",
        "core.session_bindings",
        "core.onboard_pins",
        "core.oauth_state",
        "core.provider_cooldowns",
    ):
        assert f"DELETE FROM {table}" in mig_body
    # Permanent session_bindings rows (expires_at IS NULL) must never be reaped.
    assert "expires_at IS NOT NULL AND expires_at < now()" in mig_body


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
