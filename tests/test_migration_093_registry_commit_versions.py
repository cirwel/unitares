"""Static and live PostgreSQL tests for migration 093 (commit-ordered registry versions)."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import re
import uuid
from pathlib import Path

import pytest

from src import local_install

ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "db/postgres/migrations/093_registry_commit_versions.sql"


def test_migration_093_is_transactional_and_registered():
    sql = MIGRATION.read_text(encoding="utf-8")
    assert sql.index("BEGIN;") < sql.index("CREATE TABLE IF NOT EXISTS core.registry_versions")
    assert sql.index("INSERT INTO core.schema_migrations") < sql.index("COMMIT;")
    assert "VALUES (93, 'registry_commit_versions')" in sql
    assert "ON CONFLICT (version) DO NOTHING" in sql


def test_migration_093_triggers_are_deferred_and_rerunnable():
    sql = MIGRATION.read_text(encoding="utf-8")
    for table, events in (("agents", "INSERT OR UPDATE"), ("identities", "INSERT OR UPDATE OR DELETE")):
        noted = f"trg_{table}_registry_noted"
        assert f"DROP TRIGGER IF EXISTS {noted} ON core.{table};" in sql
        assert f"CREATE TRIGGER {noted}\n    AFTER {events} ON core.{table}" in sql
        bump = f"trg_{table}_registry_version"
        assert f"DROP TRIGGER IF EXISTS {bump} ON core.{table};" in sql
        block = sql[sql.index(f"CREATE CONSTRAINT TRIGGER {bump}") :]
        block = block[: block.index(";")]
        assert f"AFTER {events} ON core.{table}" in block
        assert "DEFERRABLE INITIALLY DEFERRED" in block
    assert "ORDER BY t.id" in sql


def test_migration_093_uses_zero_postgres_extensions():
    bundled = local_install._bundled_sql(MIGRATION)
    code_only = "\n".join(line.split("--")[0] for line in bundled.splitlines())
    needs = re.findall(r"CREATE EXTENSION[^;]*|\bvector\(", code_only, re.IGNORECASE)
    assert not needs, f"093 unexpectedly references extensions: {needs}"


@asynccontextmanager
async def _live_db():
    """Yield a connect() factory against governance_test under the test DB lock."""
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
        opened = []

        async def connect():
            conn = await asyncpg.connect(TEST_DB_URL)
            opened.append(conn)
            return conn

        try:
            yield connect
        finally:
            for conn in opened:
                await conn.close()


async def _new_agent(conn) -> str:
    agent_id = f"mig093-{uuid.uuid4()}"
    await conn.execute(
        "INSERT INTO core.agents (id, api_key) VALUES ($1, 'k')", agent_id
    )
    await conn.execute(
        "INSERT INTO core.identities (agent_id, api_key_hash) VALUES ($1, 'h')", agent_id
    )
    return agent_id


async def _cleanup(conn, agent_id: str, tx=None) -> None:
    # A failed test can leave a manual transaction open or aborted; end it so
    # the deletes run and commit instead of masking the original failure.
    if tx is not None and conn.is_in_transaction():
        await tx.rollback()
    await conn.execute("DELETE FROM core.identities WHERE agent_id = $1", agent_id)
    await conn.execute("DELETE FROM core.agents WHERE id = $1", agent_id)


_READ = """
    SELECT i.updated_at, COALESCE(rv.version, 0) AS version
      FROM core.identities i
      LEFT JOIN core.registry_versions rv ON rv.agent_id = i.agent_id
     WHERE i.agent_id = $1
"""


@pytest.mark.asyncio
async def test_version_orders_commits_when_updated_at_cannot():
    """The transaction that starts first but commits second gets the higher version."""
    async with _live_db() as connect:
        a, b = await connect(), await connect()
        agent_id = await _new_agent(a)
        first = a.transaction()
        try:
            before = (await a.fetchrow(_READ, agent_id))["version"]

            await first.start()
            await a.fetchval("SELECT now()")  # fix A's transaction start time
            await asyncio.sleep(0.05)

            async with b.transaction():
                await b.execute(
                    "UPDATE core.identities SET metadata = metadata || '{\"w\":\"b\"}' WHERE agent_id = $1",
                    agent_id,
                )
            after_b = await b.fetchrow(_READ, agent_id)

            await a.execute(
                "UPDATE core.identities SET metadata = metadata || '{\"w\":\"a\"}' WHERE agent_id = $1",
                agent_id,
            )
            await first.commit()
            after_a = await b.fetchrow(_READ, agent_id)

            # The bug the version exists to fix: A committed last, stamped earlier.
            assert after_a["updated_at"] < after_b["updated_at"]
            assert after_b["version"] == before + 1
            assert after_a["version"] == before + 2
        finally:
            await _cleanup(a, agent_id, first)


@pytest.mark.asyncio
async def test_version_bumps_once_per_transaction_across_both_tables():
    async with _live_db() as connect:
        conn = await connect()
        agent_id = await _new_agent(conn)
        try:
            before = (await conn.fetchrow(_READ, agent_id))["version"]
            async with conn.transaction():
                await conn.execute("UPDATE core.agents SET notes = 'x' WHERE id = $1", agent_id)
                await conn.execute(
                    "UPDATE core.identities SET status = 'paused' WHERE agent_id = $1", agent_id
                )
                await conn.execute(
                    "UPDATE core.identities SET status = 'active' WHERE agent_id = $1", agent_id
                )
            assert (await conn.fetchrow(_READ, agent_id))["version"] == before + 1

            await conn.execute("UPDATE core.agents SET notes = 'y' WHERE id = $1", agent_id)
            assert (await conn.fetchrow(_READ, agent_id))["version"] == before + 2
        finally:
            await _cleanup(conn, agent_id)


@pytest.mark.asyncio
async def test_upsert_identity_metadata_replacement_still_advances_version():
    """core.upsert_identity merges metadata wholesale; the version must still move."""
    async with _live_db() as connect:
        conn = await connect()
        agent_id = await _new_agent(conn)
        try:
            before = (await conn.fetchrow(_READ, agent_id))["version"]
            await conn.execute(
                "SELECT core.upsert_identity($1, 'h', NULL, '{\"lifecycle_version\": 4}'::jsonb)",
                agent_id,
            )
            assert (await conn.fetchrow(_READ, agent_id))["version"] == before + 1
        finally:
            await _cleanup(conn, agent_id)


@pytest.mark.asyncio
async def test_commit_time_bump_adds_no_lock_order_deadlock():
    """A writer holding the agents row must not block an identities-only writer."""
    async with _live_db() as connect:
        a, b = await connect(), await connect()
        agent_id = await _new_agent(a)
        first = a.transaction()
        try:
            before = (await a.fetchrow(_READ, agent_id))["version"]
            await first.start()
            await a.execute("UPDATE core.agents SET notes = 'a' WHERE id = $1", agent_id)

            async def identities_only_writer():
                # The deferred bump runs at COMMIT, so the timeout must cover it.
                async with b.transaction():
                    await b.execute(
                        "UPDATE core.identities SET status = 'paused' WHERE agent_id = $1",
                        agent_id,
                    )

            await asyncio.wait_for(identities_only_writer(), timeout=5)

            await asyncio.wait_for(
                a.execute(
                    "UPDATE core.identities SET status = 'active' WHERE agent_id = $1",
                    agent_id,
                ),
                timeout=5,
            )
            await first.commit()
            assert (await a.fetchrow(_READ, agent_id))["version"] == before + 2
        finally:
            await _cleanup(a, agent_id, first)


@pytest.mark.asyncio
async def test_opposite_order_multi_agent_commits_do_not_deadlock():
    """Version locks are taken in agent_id order, not in write order.

    A writes agents[x] then identities[y]; B writes agents[y] then
    identities[x]. A third connection holds the version row of the larger id,
    so both commits queue behind it at once; locking in write order would let
    A and B each take one version row and deadlock on the other.
    """
    async with _live_db() as connect:
        a, b, holder = await connect(), await connect(), await connect()
        x, y = sorted([await _new_agent(a), await _new_agent(a)])
        ta, tb, th = a.transaction(), b.transaction(), holder.transaction()
        try:
            await th.start()
            await holder.execute(
                "SELECT 1 FROM core.registry_versions WHERE agent_id = $1 FOR UPDATE", y
            )
            await ta.start()
            await a.execute("UPDATE core.agents SET notes = 'a' WHERE id = $1", x)
            await a.execute("UPDATE core.identities SET status = 'paused' WHERE agent_id = $1", y)
            await tb.start()
            await b.execute("UPDATE core.agents SET notes = 'b' WHERE id = $1", y)
            await b.execute("UPDATE core.identities SET status = 'paused' WHERE agent_id = $1", x)

            commits = [asyncio.create_task(ta.commit()), asyncio.create_task(tb.commit())]
            await asyncio.sleep(0.5)
            await th.rollback()
            await asyncio.wait_for(asyncio.gather(*commits), timeout=10)
        finally:
            await _cleanup(holder, x, th)
            await _cleanup(a, x, ta)
            await _cleanup(b, y, tb)
            await _cleanup(a, y)


@pytest.mark.asyncio
async def test_deleting_only_the_identity_bumps_the_agent_version():
    async with _live_db() as connect:
        conn = await connect()
        agent_id = await _new_agent(conn)
        try:
            version = "SELECT version FROM core.registry_versions WHERE agent_id = $1"
            before = await conn.fetchval(version, agent_id)
            await conn.execute("DELETE FROM core.identities WHERE agent_id = $1", agent_id)
            assert await conn.fetchval(version, agent_id) == before + 1
        finally:
            await _cleanup(conn, agent_id)


_VERSION_ROW = "SELECT count(*) FROM core.registry_versions WHERE agent_id = $1"


@pytest.mark.asyncio
async def test_deleting_an_agent_removes_its_version_row():
    async with _live_db() as connect:
        conn = await connect()
        agent_id = await _new_agent(conn)
        try:
            assert await conn.fetchval(_VERSION_ROW, agent_id) == 1
        finally:
            await _cleanup(conn, agent_id)
        assert await conn.fetchval(_VERSION_ROW, agent_id) == 0


@pytest.mark.asyncio
async def test_agent_created_and_deleted_in_one_transaction_commits():
    """The commit-time bump must not trip the foreign key for a deleted agent."""
    async with _live_db() as connect:
        conn = await connect()
        agent_id = f"mig093-{uuid.uuid4()}"
        async with conn.transaction():
            await conn.execute("INSERT INTO core.agents (id, api_key) VALUES ($1, 'k')", agent_id)
            await conn.execute(
                "INSERT INTO core.identities (agent_id, api_key_hash) VALUES ($1, 'h')", agent_id
            )
            await conn.execute("DELETE FROM core.identities WHERE agent_id = $1", agent_id)
            await conn.execute("DELETE FROM core.agents WHERE id = $1", agent_id)
        assert await conn.fetchval(_VERSION_ROW, agent_id) == 0


@pytest.mark.asyncio
async def test_migration_093_reapplies_cleanly():
    async with _live_db() as connect:
        conn = await connect()
        await conn.execute(MIGRATION.read_text(encoding="utf-8"))
        await conn.execute(MIGRATION.read_text(encoding="utf-8"))
        triggers = await conn.fetch(
            """
            SELECT tgname, tgdeferrable, tginitdeferred
              FROM pg_trigger
             WHERE tgname IN ('trg_agents_registry_version', 'trg_identities_registry_version')
            """
        )
        assert sorted((t["tgname"], t["tgdeferrable"], t["tginitdeferred"]) for t in triggers) == [
            ("trg_agents_registry_version", True, True),
            ("trg_identities_registry_version", True, True),
        ]
