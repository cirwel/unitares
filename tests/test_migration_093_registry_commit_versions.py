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
    for table in ("agents", "identities"):
        events = "INSERT OR UPDATE OR DELETE"
        noted = f"trg_{table}_registry_noted"
        assert f"DROP TRIGGER IF EXISTS {noted} ON core.{table};" in sql
        assert f"CREATE TRIGGER {noted}\n    AFTER {events} ON core.{table}" in sql
        bump = f"trg_{table}_registry_version"
        assert f"DROP TRIGGER IF EXISTS {bump} ON core.{table};" in sql
        block = sql[sql.index(f"CREATE CONSTRAINT TRIGGER {bump}") :]
        block = block[: block.index(";")]
        assert f"AFTER {events} ON core.{table}" in block
        assert "DEFERRABLE INITIALLY DEFERRED" in block
    assert "ORDER BY id\n    LOOP" in sql
    assert "REFERENCES core.agents" not in sql  # no cascade lock outside agent_id order


def test_no_runtime_code_or_migration_forces_immediate_constraints():
    """SET CONSTRAINTS ... IMMEDIATE takes version-row locks mid-transaction.

    Migration 093's no-deadlock guarantee holds only while its bump runs at
    COMMIT; a writer that forces immediate constraints can deadlock with
    another writer of the same agent. Tests on a single connection may use it.
    """
    offenders = []
    for root in ("src", "agents", "scripts", "db"):
        for path in (ROOT / root).rglob("*"):
            if path.suffix in {".py", ".sql", ".sh"} and path.is_file():
                marker = "--" if path.suffix == ".sql" else "#"
                code = "\n".join(
                    line.split(marker, 1)[0]
                    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines()
                )
                if re.search(r"SET\s+CONSTRAINTS", code, re.IGNORECASE):
                    offenders.append(str(path.relative_to(ROOT)))
    assert not offenders, offenders


def test_migration_093_locks_registry_versions_after_the_registry_tables():
    """A re-run must take table locks in a writer's commit order.

    Writers hold core.agents / core.identities locks and touch
    core.registry_versions only at commit, so every statement that locks
    core.registry_versions must follow the trigger DDL on the other two.
    """
    sql = MIGRATION.read_text(encoding="utf-8")
    last_registry_ddl = max(
        sql.index("CREATE CONSTRAINT TRIGGER trg_agents_registry_version"),
        sql.index("CREATE CONSTRAINT TRIGGER trg_identities_registry_version"),
    )
    for statement in (
        "ALTER TABLE core.registry_versions",
        "DELETE FROM core.registry_versions rv",
        "COMMENT ON TABLE core.registry_versions",
        "INSERT INTO core.registry_versions (agent_id, version)",
    ):
        assert sql.index(statement) > last_registry_ddl, statement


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
async def test_commit_locks_version_rows_in_agent_id_order():
    """Version rows are locked in agent_id order, whatever order rows were written.

    That one global order is what keeps two multi-agent commits from each
    taking one version row and deadlocking on the other. The writer touches
    the larger id first; a third connection holds the smaller id's version
    row, so the commit stops at it. Sorted locking means the larger id's row
    is still free at that moment, which a NOWAIT probe confirms; locking in
    write order (or in hash order) could already hold it.
    """
    async with _live_db() as connect:
        writer, holder, probe = await connect(), await connect(), await connect()
        small, large = sorted([await _new_agent(writer), await _new_agent(writer)])
        tw, th, tp = writer.transaction(), holder.transaction(), probe.transaction()
        commit = None
        try:
            await th.start()
            await holder.execute(
                "SELECT 1 FROM core.registry_versions WHERE agent_id = $1 FOR UPDATE", small
            )
            await tw.start()
            await writer.execute("UPDATE core.agents SET notes = 'w' WHERE id = $1", large)
            await writer.execute(
                "UPDATE core.identities SET status = 'paused' WHERE agent_id = $1", small
            )
            commit = asyncio.create_task(tw.commit())
            await asyncio.sleep(0.5)
            assert not commit.done(), "commit should be waiting on the held smaller row"

            await tp.start()
            locked = await probe.fetchval(
                "SELECT 1 FROM core.registry_versions WHERE agent_id = $1 FOR UPDATE NOWAIT",
                large,
            )
            assert locked == 1  # the larger id's row was not locked before the smaller
            await tp.rollback()

            await th.rollback()
            await asyncio.wait_for(commit, timeout=10)
        finally:
            # End every open transaction before deleting, so a failure above
            # cannot leave cleanup waiting on a lock held by another connection.
            if commit is not None and not commit.done():
                commit.cancel()
                # Let the cancellation finish before reusing the connection.
                await asyncio.gather(commit, return_exceptions=True)
            for conn, tx in ((probe, tp), (holder, th), (writer, tw)):
                if conn.is_in_transaction():
                    try:
                        await tx.rollback()
                    except Exception:  # noqa: BLE001 - asyncpg refuses a failed tx object
                        await conn.execute("ROLLBACK")
            await _cleanup(writer, small)
            await _cleanup(writer, large)


@pytest.mark.asyncio
async def test_agent_delete_does_not_deadlock_with_an_identity_writer():
    """An agent DELETE must not lock the version row before commit.

    T1 holds the identity row and will lock the version row at commit. T2
    deletes the agent; its cascade to core.identities waits for T1. With a
    cascading foreign key on core.registry_versions, T2 could take the version
    row first (PostgreSQL fires the two cascades in trigger-name order) and
    deadlock with T1. Without one, both commit.
    """
    async with _live_db() as connect:
        t1c, t2c = await connect(), await connect()
        agent_id = await _new_agent(t1c)
        t1, t2 = t1c.transaction(), t2c.transaction()
        deleter = None
        try:
            await t1.start()
            await t1c.execute(
                "UPDATE core.identities SET status = 'paused' WHERE agent_id = $1", agent_id
            )

            async def delete_agent():
                await t2.start()
                await t2c.execute("DELETE FROM core.agents WHERE id = $1", agent_id)
                await t2.commit()

            deleter = asyncio.create_task(delete_agent())
            await asyncio.sleep(0.3)
            await asyncio.wait_for(t1.commit(), timeout=10)
            await asyncio.wait_for(deleter, timeout=10)
            assert await t1c.fetchval(_VERSION_ROW, agent_id) == 0
        finally:
            if deleter is not None and not deleter.done():
                deleter.cancel()
                await asyncio.gather(deleter, return_exceptions=True)
            for conn, tx in ((t1c, t1), (t2c, t2)):
                if conn.is_in_transaction():
                    try:
                        await tx.rollback()
                    except Exception:  # noqa: BLE001
                        await conn.execute("ROLLBACK")
            await _cleanup(t1c, agent_id)


@pytest.mark.asyncio
async def test_changing_an_agent_id_moves_its_version_row():
    async with _live_db() as connect:
        conn = await connect()
        old_id = f"mig093-{uuid.uuid4()}"
        new_id = f"mig093-{uuid.uuid4()}"
        await conn.execute("INSERT INTO core.agents (id, api_key) VALUES ($1, 'k')", old_id)
        try:
            assert await conn.fetchval(_VERSION_ROW, old_id) == 1
            await conn.execute("UPDATE core.agents SET id = $2 WHERE id = $1", old_id, new_id)
            assert await conn.fetchval(_VERSION_ROW, old_id) == 0
            assert await conn.fetchval(_VERSION_ROW, new_id) == 1
        finally:
            await _cleanup(conn, old_id)
            await _cleanup(conn, new_id)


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
    """Creating and deleting an agent in one transaction leaves no version row."""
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
