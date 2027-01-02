"""Real PostgreSQL acceptance, ordering, retry, and isolated execution claims.

Every writer uses a distinct connection. Fixtures delete only their own rows;
schema bootstrap must be coordinated with other users of governance_test.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import uuid

import pytest
import pytest_asyncio

from src.checkpoints import CheckpointConflict, CheckpointProvenance
from src.db.mixins.agent import AgentMixin
from src.db.mixins.checkpoint import CheckpointMixin
from src.db.mixins.identity import IdentityMixin, CheckpointIdentityRefused
from tests.test_db_utils import TEST_DB_URL, can_connect_to_test_db, ensure_test_database_schema

asyncpg = pytest.importorskip("asyncpg")
pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    not can_connect_to_test_db(), reason="governance_test database not available",
)]


class LoseCommitAck:
    def __init__(self, transaction):
        self.transaction = transaction

    async def __aenter__(self):
        return await self.transaction.__aenter__()

    async def __aexit__(self, exc_type, exc, tb):
        result = await self.transaction.__aexit__(exc_type, exc, tb)
        if exc_type is None:
            raise ConnectionError("commit acknowledgement lost")
        return result


class ConnectionProxy:
    def __init__(self, conn, backend):
        self.conn, self.backend = conn, backend

    def transaction(self):
        tx = self.conn.transaction()
        return LoseCommitAck(tx) if self.backend.lose_ack else tx

    async def execute(self, sql, *args):
        if self.backend.fail_outbox and "INSERT INTO core.checkpoint_outbox" in sql:
            raise RuntimeError("injected outbox failure")
        result = await self.conn.execute(sql, *args)
        if self.backend.stream_inserted and "INSERT INTO core.checkpoint_streams" in sql:
            self.backend.stream_inserted.set()
            await self.backend.release_stream.wait()
        return result

    async def fetchrow(self, sql, *args):
        if self.backend.timestamp and "INSERT INTO core.checkpoints " in sql:
            # Inject a database-recorded instant, not the authoritative order.
            sql = sql.replace("report_excerpt, provenance)", "report_excerpt, provenance, recorded_at)")
            sql = sql.replace("$8, $9::jsonb)", "$8, $9::jsonb, $10)")
            args = (*args, self.backend.timestamp)
        return await self.conn.fetchrow(sql, *args)

    def __getattr__(self, name):
        return getattr(self.conn, name)


class Backend(CheckpointMixin, IdentityMixin, AgentMixin):
    def __init__(self, *, lose_ack=False, fail_outbox=False, timestamp=None,
                 stream_inserted=None, release_stream=None):
        self.lose_ack, self.fail_outbox, self.timestamp = lose_ack, fail_outbox, timestamp
        self.pids = []
        self.stream_inserted, self.release_stream = stream_inserted, release_stream

    @asynccontextmanager
    async def acquire(self):
        conn = await asyncpg.connect(TEST_DB_URL)
        self.pids.append(await conn.fetchval("SELECT pg_backend_pid()"))
        try:
            yield ConnectionProxy(conn, self)
        finally:
            await conn.close()


@pytest_asyncio.fixture
async def identities():
    await ensure_test_database_schema()
    conn = await asyncpg.connect(TEST_DB_URL)
    values = []
    try:
        database = await conn.fetchval("SELECT current_database()")
        assert database != "governance" and database.startswith("governance_test")
        for _ in range(2):
            agent = f"test-checkpoint-{uuid.uuid4()}"
            await conn.execute("INSERT INTO core.agents(id, api_key) VALUES ($1, 'test-key')", agent)
            identity = await conn.fetchval(
                "INSERT INTO core.identities(agent_id, api_key_hash) VALUES ($1, 'test-hash') RETURNING identity_id", agent,
            )
            values.append((agent, identity))
        yield values
    finally:
        ids, agents = [item[1] for item in values], [item[0] for item in values]
        await conn.execute(
            "DELETE FROM assessment.checkpoint_deliveries WHERE checkpoint_id IN "
            "(SELECT checkpoint_id FROM core.checkpoints WHERE identity_id = ANY($1::bigint[]))", ids,
        )
        await conn.execute("DELETE FROM core.tactical_predictions WHERE agent_id = ANY($1::text[])", agents)
        await conn.execute("DELETE FROM core.checkpoint_outbox WHERE identity_id = ANY($1::bigint[])", ids)
        await conn.execute(
            "UPDATE core.checkpoint_streams SET last_seq = 0, last_checkpoint_id = NULL WHERE identity_id = ANY($1::bigint[])", ids,
        )
        await conn.execute("DELETE FROM core.checkpoints WHERE identity_id = ANY($1::bigint[])", ids)
        await conn.execute("DELETE FROM core.checkpoint_streams WHERE identity_id = ANY($1::bigint[])", ids)
        await conn.execute("DELETE FROM core.identities WHERE identity_id = ANY($1::bigint[])", ids)
        await conn.execute("DELETE FROM core.agents WHERE id = ANY($1::text[])", agents)
        await conn.close()


async def accept(backend, identity, *, key="key", payload=b'{"report":"unchanged"}', attempt=None):
    return await backend.accept_checkpoint(
        agent_id=identity[0], identity_id=identity[1], idempotency_key=key,
        request_payload=payload, report_excerpt="Done. password=private-value",
        provenance=CheckpointProvenance(identity_tier="strong", proof_origin="caller_asserted"),
        attempt_id=attempt or str(uuid.uuid4()),
    )


async def counts(identity_id):
    conn = await asyncpg.connect(TEST_DB_URL)
    try:
        return dict(await conn.fetchrow(
            "SELECT (SELECT count(*) FROM core.checkpoints WHERE identity_id=$1) checkpoints, "
            "(SELECT count(*) FROM core.checkpoint_outbox WHERE identity_id=$1) events, "
            "(SELECT last_seq FROM core.checkpoint_streams WHERE identity_id=$1) last_seq", identity_id,
        ))
    finally:
        await conn.close()


async def response_state(db, agent):
    async with db.acquire() as conn:
        return tuple(await conn.fetchrow(
            """SELECT a.status, i.status, (i.metadata->>'response_completed')::boolean,
                      i.metadata->'lifecycle_events'->-1->>'event'
                 FROM core.agents a JOIN core.identities i ON a.id = i.agent_id
                WHERE a.id = $1""", agent,
        ))


async def test_complete_resume_and_check_in_again(identities, monkeypatch):
    from unittest.mock import AsyncMock

    from src.mcp_handlers.lifecycle.operations import handle_mark_response_complete, handle_resume_agent
    from src.services.checkpoint_service import CheckpointBoundaryStop, accept_checkpoint_only
    from tests.helpers import make_agent_meta, make_mock_server, patch_lifecycle_server
    from tests.lifecycle_auth import bound_caller, no_operator

    db, identity = Backend(), identities[0]
    agent = identity[0]
    async with db.acquire() as conn:
        await conn.execute("UPDATE core.agents SET label=id WHERE id=$1", agent)
    monkeypatch.setattr("src.agent_storage.get_db", lambda: db)
    monkeypatch.setattr("src.db.get_db", lambda: db)
    graph = AsyncMock()
    graph.query.return_value = []
    monkeypatch.setattr("src.knowledge_graph.get_knowledge_graph", AsyncMock(return_value=graph))
    server = make_mock_server()
    server.agent_metadata = {agent: make_agent_meta(status="active")}
    first = await accept(db, identity)
    with patch_lifecycle_server(server, require_registered=(agent, None)), bound_caller(agent), no_operator():
        result = await handle_mark_response_complete({"agent_id": agent})
        completion = json.loads(result[0].text)
        assert completion["success"], result
        assert "agent(action='resume')" in completion["next_action"]
        assert await response_state(db, agent) == ("waiting_input", "waiting_input", True, "response_completed")
        assert await db.find_agent_by_label(agent) == agent
        assert (await accept(db, identity)).replayed
        with pytest.raises(CheckpointBoundaryStop, match="agent.*resume") as stop:
            await accept_checkpoint_only(_no_assessor_ctx(identity))
        assert stop.value.code == "CHECKPOINT_REFUSED"
        assert (await counts(identity[1]))["last_seq"] == 1
        # Resume from a second worker whose cache predates completion.
        server.agent_metadata[agent] = make_agent_meta(status="active")
        result = await handle_resume_agent({"agent_id": agent})
        assert json.loads(result[0].text)["previous_status"] == "waiting_input", result
        assert await response_state(db, agent) == ("active", "active", False, "resumed")
        assert server.agent_metadata[agent].response_completed is False
        second = await accept(db, identity, key="new")
        assert second.seq == 2 and second.prev_checkpoint_id == first.checkpoint_id


@pytest.mark.parametrize("cached,durable,token,allowed", [
    ("active", "waiting_input", None, True),
    ("paused", "waiting_input", None, False),
    ("paused", "paused", "later", False),
    ("paused", "paused", "original", True),
    ("paused", "archived", None, False),
    ("active", "paused", "original", False),
])
async def test_recovery_checks_the_locked_status_and_pause_generation(
    identities, monkeypatch, cached, durable, token, allowed,
):
    from src.mcp_handlers.lifecycle.helpers import _recovery_target, _resume_with_persistence
    from tests.helpers import make_agent_meta

    db, agent = Backend(), identities[0][0]
    monkeypatch.setattr("src.agent_storage.get_db", lambda: db)
    meta = make_agent_meta(_registry_version=1, status=cached, paused_at="original" if cached == "paused" else None)
    monkeypatch.setattr("src.agent_metadata_persistence.agent_metadata", {agent: meta})
    fields = {"response_completed": durable == "waiting_input", "paused_at": token}
    async with db.acquire() as conn:
        await conn.execute("UPDATE core.agents SET status=$2 WHERE id=$1", agent, durable)
        await conn.execute(
            "UPDATE core.identities SET status=$2, metadata=$3::jsonb WHERE agent_id=$1",
            agent, durable, json.dumps(fields),
        )
        before = await response_state(db, agent)
        target = _recovery_target(meta)
        if token == "later":
            # Even an in-process re-pause during assessment must survive.
            meta.paused_at = token
        previous, error = await _resume_with_persistence(
            meta, agent_uuid=agent, event_name="quick_resumed", reason="test", target=target,
            error_response_id=agent, error_action="quick_resume",
        )
        after = await response_state(db, agent)
        stored = json.loads(await conn.fetchval("SELECT metadata FROM core.identities WHERE agent_id=$1", agent))
    if allowed:
        assert previous == durable and error is None
        assert after == ("active", "active", False, "quick_resumed")
        from src.agent_metadata_persistence import agent_metadata
        assert agent not in agent_metadata
        assert meta.status == cached and stored.get("paused_at") is None
    else:
        assert previous is None and json.loads(error[0].text)["error_code"] == "AGENT_NOT_RESUMABLE"
        assert after == before and stored == fields
        assert meta.status == cached


@pytest.mark.parametrize("status", ["waiting_input", "paused", "archived"])
@pytest.mark.parametrize("changed", [False, True])
async def test_keyed_retry_racing_lifecycle_change_rechecks_receipt(identities, status, changed):
    identity = identities[0]
    writer = Backend()

    class Retry(Backend):
        async def lock_active_checkpoint_identity(self, conn, agent_id):
            # Deterministic interleaving after the first lookup missed.
            self.original = await accept(writer, identity)
            if status == "waiting_input":
                assert await writer.transition_response_state(
                    agent_id, transition="complete", lifecycle_event={"timestamp": "now"},
                )
            else:
                async with writer.acquire() as other, other.transaction():
                    await other.execute("UPDATE core.agents SET status=$2 WHERE id=$1", agent_id, status)
                    await other.execute("UPDATE core.identities SET status=$2 WHERE agent_id=$1", agent_id, status)
            return await super().lock_active_checkpoint_identity(conn, agent_id)

    retry = Retry()
    if changed:
        with pytest.raises(CheckpointConflict):
            await accept(retry, identity, payload=b"changed")
    else:
        receipt = await accept(retry, identity)
        assert receipt.replayed and receipt.checkpoint_id == retry.original.checkpoint_id
    with pytest.raises(CheckpointIdentityRefused, match="identity_not_active"):
        await accept(writer, identity, key="new")
    assert await counts(identity[1]) == {"checkpoints": 1, "events": 1, "last_seq": 1}


@pytest.mark.parametrize("state", ["active", "paused", "archived", "waiting_input", "split", "token", "disabled"])
async def test_owner_unstick_requires_durable_active_state(identities, monkeypatch, state):
    from src.mcp_handlers.lifecycle.operations import handle_resume_agent
    from tests.helpers import make_agent_meta, make_mock_server, patch_lifecycle_server
    from tests.lifecycle_auth import bound_caller, no_operator

    db, agent = Backend(), identities[0][0]
    monkeypatch.setattr("src.agent_storage.get_db", lambda: db)
    monkeypatch.setattr("src.db.get_db", lambda: db)
    server = make_mock_server()
    meta = make_agent_meta(status="active")
    server.agent_metadata = {agent: meta}
    status = state if state in ("paused", "archived", "waiting_input") else "active"
    metadata = {"loop_detected_at": "old", "loop_cooldown_until": "later", "last_response_at": "prior"}
    metadata.update(recent_update_timestamps=["prior"], recent_decisions=["pause"])
    if state in ("paused", "token"):
        metadata["paused_at"] = "held"
    async with db.acquire() as conn:
        await conn.execute("UPDATE core.agents SET status=$2 WHERE id=$1", agent, status)
        await conn.execute(
            """UPDATE core.identities SET status=$2, metadata=$3::jsonb,
                      disabled_at=CASE WHEN $4 THEN now() END WHERE agent_id=$1""",
            agent, "paused" if state == "split" else status, json.dumps(metadata), state == "disabled",
        )
        before = await response_state(db, agent)
        with patch_lifecycle_server(server, require_registered=(agent, None)), bound_caller(agent), no_operator():
            result = await handle_resume_agent({"agent_id": agent, "unstick": True})
        body = json.loads(result[0].text)
        row = await conn.fetchrow("SELECT metadata, disabled_at FROM core.identities WHERE agent_id=$1", agent)
        stored = json.loads(row["metadata"])
        if state == "active":
            assert body["success"], body
            assert await response_state(db, agent) == ("active", "active", None, "unstuck")
            assert stored["loop_detected_at"] is stored["loop_cooldown_until"] is None
            assert stored["last_response_at"] == "prior"
            assert stored["recent_update_timestamps"] == stored["recent_decisions"] == []
        else:
            assert body.get("error_code") == "AGENT_NOT_RESUMABLE", body
            assert await response_state(db, agent) == before
            assert stored == metadata
            assert (row["disabled_at"] is not None) == (state == "disabled")
            meta.add_lifecycle_event.assert_not_called()


async def test_partial_response_write_rolls_back(identities, monkeypatch):
    db, agent = Backend(), identities[0][0]
    execute = ConnectionProxy.execute

    async def miss_identity(self, sql, *args):
        if "UPDATE core.identities" in sql:
            return "UPDATE 0"
        return await execute(self, sql, *args)

    monkeypatch.setattr(ConnectionProxy, "execute", miss_identity)
    with pytest.raises(RuntimeError, match="Incomplete response"):
        await db.transition_response_state(
            agent, transition="complete", lifecycle_event={"event": "response_completed", "timestamp": "now"},
        )
    assert await response_state(db, agent) == ("active", "active", None, None)


@pytest.mark.parametrize("agent_status,identity_status", [
    ("paused", "paused"), ("archived", "archived"), ("active", "paused"),
    ("active", "waiting_input"), ("waiting_input", "active"),
])
async def test_response_cannot_overwrite_other_lifecycle_states(identities, agent_status, identity_status):
    db, agent = Backend(), identities[0][0]
    async with db.acquire() as conn:
        await conn.execute("UPDATE core.agents SET status=$2 WHERE id=$1", agent, agent_status)
        await conn.execute("UPDATE core.identities SET status=$2 WHERE agent_id=$1", agent, identity_status)
    for transition in ("complete", "resume", "unstick"):
        assert not await db.transition_response_state(agent, transition=transition, lifecycle_event={"timestamp": "now"})
    assert await response_state(db, agent) == (agent_status, identity_status, None, None)


@pytest.mark.parametrize("exclude", ["pause", "archived", "disabled", "no_completion"])
async def test_migration_repairs_only_completed_waits(identities, exclude):
    sql = (Path(__file__).parents[2] / "db/postgres/migrations/092_agent_waiting_input.sql").read_text()
    # Exercise the real migration body inside a rollback-only transaction.
    body = sql.split("BEGIN;", 1)[1].rsplit("COMMIT;", 1)[0]
    completed, held = (item[0] for item in identities)
    async with Backend().acquire() as conn:
        tx = conn.transaction()
        await tx.start()
        try:
            # Running the body twice puts an ALTER after an UPDATE in one
            # transaction; fire 093's deferred version triggers immediately so
            # no trigger events are pending when the ALTER runs.
            await conn.execute("SET CONSTRAINTS ALL IMMEDIATE")
            # Recreate the pre-092 constraint without validating unrelated
            # fixtures on the shared database. The transaction rolls back.
            await conn.execute("""
                ALTER TABLE core.agents DROP CONSTRAINT agents_status_check,
                ADD CONSTRAINT agents_status_check
                    CHECK (status IN ('active', 'paused', 'archived')) NOT VALID
            """)
            await conn.execute(
                """UPDATE core.identities SET status='waiting_input',
                       metadata='{"response_completed":true}'::jsonb
                     WHERE agent_id IN ($1, $2)""", completed, held,
            )
            if exclude == "pause":
                await conn.execute("""UPDATE core.identities SET metadata=metadata ||
                    '{"paused_at":"protected"}'::jsonb WHERE agent_id=$1""", held)
            elif exclude == "archived":
                await conn.execute("UPDATE core.agents SET archived_at=now() WHERE id=$1", held)
            elif exclude == "disabled":
                await conn.execute("UPDATE core.identities SET disabled_at=now() WHERE agent_id=$1", held)
            else:
                await conn.execute("UPDATE core.identities SET metadata='{}' WHERE agent_id=$1", held)
            await conn.execute(body)
            await conn.execute(body)
            assert await conn.fetchval("SELECT status FROM core.agents WHERE id=$1", completed) == "waiting_input"
            assert await conn.fetchval("SELECT status FROM core.agents WHERE id=$1", held) == "active"
        finally:
            await tx.rollback()


async def test_zero_assessors_accepts_and_retains_only_approved_material(identities):
    receipt = await accept(Backend(), identities[0], key="private-caller-key", payload=b"private complete report")
    assert receipt.seq == 1 and receipt.prev_checkpoint_id is None and not receipt.replayed
    conn = await asyncpg.connect(TEST_DB_URL)
    try:
        row = await conn.fetchrow("SELECT * FROM core.checkpoints WHERE checkpoint_id=$1", uuid.UUID(receipt.checkpoint_id))
        assert row["report_excerpt"] == "Done. password=[REDACTED]"
        stored = json.dumps(dict(row), default=str)
        for forbidden in ("private complete report", "private-caller-key", "private-value"):
            assert forbidden not in stored
        assert await conn.fetchval(
            "SELECT count(*) FROM assessment.checkpoint_deliveries WHERE checkpoint_id=$1", uuid.UUID(receipt.checkpoint_id),
        ) == 0
        event = await conn.fetchrow("SELECT * FROM core.checkpoint_outbox WHERE event_id=$1", uuid.UUID(receipt.checkpoint_id))
        assert event["recorded_at"] == receipt.recorded_at and event["event_schema"] == "checkpoint.recorded.v1"
    finally:
        await conn.close()


async def test_concurrent_identical_requests_get_one_record_and_original_attempt(identities):
    first, second = Backend(), Backend()
    results = await asyncio.gather(accept(first, identities[0]), accept(second, identities[0]))
    assert first.pids != second.pids
    assert {r.replayed for r in results} == {False, True}
    assert len({r.checkpoint_id for r in results}) == len({r.accepted_attempt_id for r in results}) == 1
    assert len({r.recorded_at for r in results}) == 1
    assert await counts(identities[0][1]) == {"checkpoints": 1, "events": 1, "last_seq": 1}


async def test_concurrent_conflict_has_one_winner_and_consumes_no_extra_sequence(identities):
    results = await asyncio.gather(
        accept(Backend(), identities[0], payload=b"one"),
        accept(Backend(), identities[0], payload=b"two"), return_exceptions=True,
    )
    errors = [r for r in results if isinstance(r, CheckpointConflict)]
    winner = next(r for r in results if not isinstance(r, Exception))
    assert len(errors) == 1 and errors[0].canonical_checkpoint_id == winner.checkpoint_id
    assert await counts(identities[0][1]) == {"checkpoints": 1, "events": 1, "last_seq": 1}


async def test_concurrent_distinct_requests_chain_without_gaps(identities):
    results = await asyncio.gather(*(accept(Backend(), identities[0], key=f"key-{i}") for i in range(8)))
    ordered = sorted(results, key=lambda row: row.seq)
    assert [r.seq for r in ordered] == list(range(1, 9))
    assert ordered[0].prev_checkpoint_id is None
    for before, after in zip(ordered, ordered[1:]):
        assert after.prev_checkpoint_id == before.checkpoint_id


async def test_outbox_failure_rolls_back_checkpoint_stream_and_sequence(identities):
    with pytest.raises(RuntimeError, match="injected outbox"):
        await accept(Backend(fail_outbox=True), identities[0])
    assert await counts(identities[0][1]) == {"checkpoints": 0, "events": 0, "last_seq": None}
    retry = await accept(Backend(), identities[0])
    assert retry.seq == 1 and not retry.replayed


async def test_commit_ack_loss_replays_after_new_connection_and_new_backend(identities):
    original_attempt = str(uuid.uuid4())
    with pytest.raises(ConnectionError, match="acknowledgement lost"):
        await accept(Backend(lose_ack=True), identities[0], attempt=original_attempt)
    assert await counts(identities[0][1]) == {"checkpoints": 1, "events": 1, "last_seq": 1}
    replay = await accept(Backend(), identities[0])
    assert replay.replayed and replay.accepted_attempt_id == original_attempt
    lookup = await Backend().lookup_checkpoint(
        agent_id=identities[0][0], identity_id=identities[0][1], idempotency_key="key", request_payload=b'{"report":"unchanged"}',
    )
    assert lookup == replay


async def test_no_key_deliberately_creates_distinct_occurrences(identities):
    first, second = await accept(Backend(), identities[0], key=None), await accept(Backend(), identities[0], key=None)
    assert first.checkpoint_id != second.checkpoint_id
    assert not first.retry_safe and not second.retry_safe and second.seq == 2


async def test_identity_scope_and_predecessor_foreign_key(identities):
    first = await accept(Backend(), identities[0])
    second = await accept(Backend(), identities[1])
    assert first.seq == second.seq == 1 and first.checkpoint_id != second.checkpoint_id
    with pytest.raises(CheckpointIdentityRefused, match="identity_scope_mismatch"):
        await accept(Backend(), (identities[0][0], identities[1][1]))
    with pytest.raises(CheckpointIdentityRefused, match="identity_scope_mismatch"):
        await Backend().lookup_checkpoint(
            agent_id=identities[0][0], identity_id=identities[1][1], idempotency_key="key", request_payload=b'{"report":"unchanged"}',
        )
    conn = await asyncpg.connect(TEST_DB_URL)
    try:
        with pytest.raises(asyncpg.ForeignKeyViolationError):
            await conn.execute(
                "INSERT INTO core.checkpoints(checkpoint_id,identity_id,seq,prev_checkpoint_id,idempotency_key_digest,"
                "request_digest,accepted_attempt_id,provenance) VALUES($1,$2,2,$3,$4,$4,$5,'{}')",
                uuid.uuid4(), identities[1][1], uuid.UUID(first.checkpoint_id), "a" * 64, uuid.uuid4(),
            )
    finally:
        await conn.close()


async def test_records_and_outbox_reject_mutation(identities):
    receipt = await accept(Backend(), identities[0])
    conn = await asyncpg.connect(TEST_DB_URL)
    try:
        for table, id_column, assignment in (
            ("core.checkpoints", "checkpoint_id", "report_excerpt='changed'"),
            ("core.checkpoint_outbox", "event_id", "recorded_at=now()"),
        ):
            with pytest.raises(asyncpg.RaiseError, match="immutable"):
                await conn.execute(f"UPDATE {table} SET {assignment} WHERE {id_column}=$1", uuid.UUID(receipt.checkpoint_id))
    finally:
        await conn.close()


async def test_sequence_wins_when_database_clock_ties_or_rolls_back(identities):
    now = datetime(2026, 11, 2, tzinfo=timezone.utc)
    earlier = datetime(2026, 11, 1, tzinfo=timezone.utc)
    first = await accept(Backend(timestamp=now), identities[0], key="1")
    second = await accept(Backend(timestamp=now), identities[0], key="2")
    third = await accept(Backend(timestamp=earlier), identities[0], key="3")
    assert first.recorded_at == second.recorded_at > third.recorded_at
    assert [first.seq, second.seq, third.seq] == [1, 2, 3]
    assert third.prev_checkpoint_id == second.checkpoint_id


async def test_durable_hold_refuses_new_acceptance_but_storage_replay_is_read(identities):
    receipt = await accept(Backend(), identities[0])
    conn = await asyncpg.connect(TEST_DB_URL)
    try:
        async with conn.transaction():
            await conn.execute("UPDATE core.agents SET status='paused' WHERE id=$1", identities[0][0])
            await conn.execute("UPDATE core.identities SET status='paused' WHERE identity_id=$1", identities[0][1])
        with pytest.raises(CheckpointIdentityRefused, match="identity_not_active"):
            await accept(Backend(), identities[0], key="new")
        replay = await accept(Backend(), identities[0])
        assert replay.replayed and replay.checkpoint_id == receipt.checkpoint_id
    finally:
        await conn.close()


async def test_lifecycle_lock_prevents_stale_active_acceptance(identities):
    # Establish head before the pause lock so this exercises the active-status
    # lock, rather than a new stream's FK lock.
    await accept(Backend(), identities[0])
    conn = await asyncpg.connect(TEST_DB_URL)
    tx = conn.transaction()
    await tx.start()
    try:
        await conn.execute("UPDATE core.agents SET status='paused' WHERE id=$1", identities[0][0])
        await conn.execute("UPDATE core.identities SET status='paused' WHERE identity_id=$1", identities[0][1])
        pending = asyncio.create_task(accept(Backend(), identities[0], key="after-pause"))
        await asyncio.sleep(0.1)
        assert not pending.done()
        await tx.commit()
        with pytest.raises(CheckpointIdentityRefused, match="identity_not_active"):
            await pending
        assert await counts(identities[0][1]) == {"checkpoints": 1, "events": 1, "last_seq": 1}
    finally:
        if conn.is_in_transaction():
            await tx.rollback()
        await conn.close()


async def test_first_stream_and_pause_use_the_same_lifecycle_lock_order(identities):
    inserted, release, pause_has_agent = asyncio.Event(), asyncio.Event(), asyncio.Event()
    writer = Backend(stream_inserted=inserted, release_stream=release)
    append_task = asyncio.create_task(accept(writer, identities[0]))
    pause_conn = await asyncpg.connect(TEST_DB_URL)

    async def pause():
        async with pause_conn.transaction():
            await pause_conn.fetchval("SELECT id FROM core.agents WHERE id=$1 FOR UPDATE", identities[0][0])
            pause_has_agent.set()
            await pause_conn.execute("UPDATE core.agents SET status='paused' WHERE id=$1", identities[0][0])
            await pause_conn.execute("UPDATE core.identities SET status='paused' WHERE identity_id=$1", identities[0][1])

    pause_task = None
    try:
        await asyncio.wait_for(inserted.wait(), timeout=3)
        pause_task = asyncio.create_task(pause())
        await asyncio.sleep(0.1)
        # New-stream FK validation must not precede lifecycle row locking:
        # otherwise pause can own agents while the append owns identities.
        assert not pause_has_agent.is_set()
        release.set()
        receipt, _ = await asyncio.wait_for(asyncio.gather(append_task, pause_task), timeout=3)
        assert receipt.seq == 1 and pause_has_agent.is_set()
    finally:
        release.set()
        for task in (append_task, pause_task):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(*(task for task in (append_task, pause_task) if task is not None), return_exceptions=True)
        await pause_conn.close()


async def test_concurrent_assessment_claims_have_one_owner_and_terminal_retries_are_safe(identities):
    receipt = await accept(Backend(), identities[0])
    claims = await asyncio.gather(*(Backend().claim_checkpoint_assessment(
        checkpoint_id=receipt.checkpoint_id, assessor="fixture-assessor.v1",
    ) for _ in range(3)))
    assert sum(claim.claimed for claim in claims) == 1
    owner = next(claim for claim in claims if claim.claimed)
    assert owner.claim_token is not None
    assert all(claim.claim_token is None for claim in claims if not claim.claimed)
    args = dict(checkpoint_id=receipt.checkpoint_id, assessor=owner.assessor, claim_token=owner.claim_token)
    assert not await Backend().finish_checkpoint_assessment(**{**args, "claim_token": str(uuid.uuid4())}, status="completed")
    assert await Backend().finish_checkpoint_assessment(**args, status="completed")
    assert await Backend().finish_checkpoint_assessment(**args, status="completed")
    assert not await Backend().finish_checkpoint_assessment(**args, status="failed")
    replay = await Backend().claim_checkpoint_assessment(checkpoint_id=receipt.checkpoint_id, assessor=owner.assessor)
    assert not replay.claimed and replay.status == "completed"


@pytest.mark.parametrize("terminal", [None, "failed"])
async def test_ambiguous_or_failed_assessment_is_never_automatically_reclaimed(identities, terminal):
    receipt = await accept(Backend(), identities[0])
    if terminal:
        owner = await Backend().claim_checkpoint_assessment(checkpoint_id=receipt.checkpoint_id, assessor="fixture")
        assert await Backend().finish_checkpoint_assessment(
            checkpoint_id=receipt.checkpoint_id, assessor="fixture", claim_token=owner.claim_token, status=terminal,
        )
    else:
        with pytest.raises(ConnectionError):
            await Backend(lose_ack=True).claim_checkpoint_assessment(checkpoint_id=receipt.checkpoint_id, assessor="fixture")
    replay = await Backend().claim_checkpoint_assessment(checkpoint_id=receipt.checkpoint_id, assessor="fixture")
    assert replay.status == (terminal or "started") and not replay.claimed
    assert replay.claim_token is None


# ---------------------------------------------------------------------------
# UNITARES_CHECKIN_ASSESSOR=none: the check-in's locked phase against PostgreSQL
# ---------------------------------------------------------------------------


def _no_assessor_ctx(identity, *, key="core-key", text="Recorded with no assessor."):
    from types import SimpleNamespace

    from src.mcp_handlers.updates.context import UpdateContext
    from src.services.checkpoint_service import capture_checkpoint_request

    from src.agent_metadata_model import AgentMetadata

    agent = identity[0]
    created = datetime(2026, 12, 9, tzinfo=timezone.utc).isoformat()
    meta = AgentMetadata(
        agent_id=agent, status="active", created_at=created, last_update=created,
        api_key="test-key",
    )
    ctx = UpdateContext(
        arguments={"response_text": text, "confidence": 0.7, "idempotency_key": key},
        mcp_server=SimpleNamespace(agent_metadata={agent: meta}),
        agent_id=agent, agent_uuid=agent, response_text=text, confidence=0.7,
        identity_assurance={"tier": "strong"}, proof_origin="caller_asserted",
    )
    ctx.checkin_assessor = "none"
    capture_checkpoint_request(ctx)
    return ctx


async def identity_accounting(identity_id):
    """What the check-in accounting persists on core.identities."""
    conn = await asyncpg.connect(TEST_DB_URL)
    try:
        row = await conn.fetchrow(
            "SELECT last_activity_at, (metadata->>'total_updates')::int AS total_updates, "
            "metadata->'recent_decisions' AS recent_decisions "
            "FROM core.identities WHERE identity_id=$1", identity_id,
        )
        recent = row["recent_decisions"]
        return {
            "last_activity_at": row["last_activity_at"],
            "total_updates": row["total_updates"],
            "recent_decisions": json.loads(recent) if isinstance(recent, str) else recent,
        }
    finally:
        await conn.close()


async def full_counts(identity_id):
    conn = await asyncpg.connect(TEST_DB_URL)
    try:
        return dict(await conn.fetchrow(
            "SELECT (SELECT count(*) FROM core.checkpoints WHERE identity_id=$1) checkpoints, "
            "(SELECT count(*) FROM core.checkpoint_outbox WHERE identity_id=$1) events, "
            "(SELECT count(*) FROM assessment.checkpoint_deliveries d JOIN core.checkpoints c "
            " USING (checkpoint_id) WHERE c.identity_id=$1) deliveries, "
            "(SELECT count(*) FROM core.agent_state WHERE identity_id=$1) state_rows", identity_id,
        ))
    finally:
        await conn.close()


async def test_assessment_status_reads_each_recorded_state_and_writes_nothing(identities):
    receipt = await accept(Backend(), identities[0])
    read = lambda: Backend().get_checkpoint_assessment_status(  # noqa: E731
        checkpoint_id=receipt.checkpoint_id, assessor="fixture",
    )
    # Accepted, and no assessment was ever claimed.
    assert await read() is None
    owner = await Backend().claim_checkpoint_assessment(checkpoint_id=receipt.checkpoint_id, assessor="fixture")
    assert await read() == "started"
    # Reading is not claiming: the owner's claim is untouched and still finishes.
    assert await read() == "started"
    assert await Backend().finish_checkpoint_assessment(
        checkpoint_id=receipt.checkpoint_id, assessor="fixture",
        claim_token=owner.claim_token, status="completed",
    )
    assert await read() == "completed"
    # Another assessor's delivery is a different row.
    assert await Backend().get_checkpoint_assessment_status(
        checkpoint_id=receipt.checkpoint_id, assessor="someone-else",
    ) is None
    assert await counts(identities[0][1]) == {"checkpoints": 1, "events": 1, "last_seq": 1}


@pytest.fixture
def no_assessor_storage(monkeypatch):
    """Real PostgreSQL acceptance; admission and agent resolution are stubbed."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    monkeypatch.setenv("UNITARES_CHECKIN_ASSESSOR", "none")
    monkeypatch.setattr("src.db.get_db", lambda: Backend())
    monkeypatch.setattr(
        "src.mcp_handlers.updates.phases.agent_storage",
        SimpleNamespace(get_agent=AsyncMock(return_value=SimpleNamespace(api_key="test-key"))),
    )
    admission = AsyncMock(return_value=SimpleNamespace(posture="observe"))
    monkeypatch.setattr("src.agent_loop_detection.validate_update_admission_async", admission)
    return admission


async def test_no_assessor_checkin_commits_the_checkpoint_and_nothing_else(identities, no_assessor_storage):
    from src.mcp_handlers.updates.phases import execute_locked_checkpoint_only
    from src.monitor_prediction import get_agent_predictions
    from src.services.checkpoint_service import (
        CheckpointBoundaryStop,
        checkpoint_boundary_response,
        checkpoint_recorded_response,
    )

    ctx = _no_assessor_ctx(identities[0])
    assert await execute_locked_checkpoint_only(ctx) is None
    reply = json.loads(checkpoint_recorded_response(ctx)[0].text)
    assert reply["success"] is True and reply["assessor"] == "none"
    assert reply["checkpoint"]["seq"] == 1
    assert reply["checkpoint"]["assessment"]["status"] == "not_requested"
    for key in ("action", "decision", "verdict", "risk_score", "metrics", "margin"):
        assert key not in reply
    assert await full_counts(identities[0][1]) == {
        "checkpoints": 1, "events": 1, "deliveries": 0, "state_rows": 0,
    }
    registry = get_agent_predictions(identities[0][0])
    assert registry[reply["prediction_id"]]["checkpoint_id"] == reply["checkpoint"]["checkpoint_id"]
    # The check-in accounting the assessed path keeps, with a neutral entry.
    accounting = await identity_accounting(identities[0][1])
    assert accounting["total_updates"] == 1 and accounting["recent_decisions"] == ["recorded"]
    assert accounting["last_activity_at"] is not None
    assert ctx.meta.total_updates == 1 and ctx.meta.recent_decisions == ["recorded"]

    # The keyed retry recovers the original receipt and records nothing new.
    retry = _no_assessor_ctx(identities[0])
    with pytest.raises(CheckpointBoundaryStop) as stop:
        await execute_locked_checkpoint_only(retry)
    assert stop.value.replay is True
    replay = json.loads(checkpoint_boundary_response(
        retry, code=stop.value.code, message=str(stop.value), replay=True,
    )[0].text)
    assert replay["success"] is True and replay["assessor"] == "none"
    assert replay["checkpoint"]["checkpoint_id"] == reply["checkpoint"]["checkpoint_id"]
    assert replay["checkpoint"]["idempotent_replay"] is True
    assert replay["checkpoint"]["assessment"]["status"] == "not_repeated"
    assert retry.checkpoint_prediction_id is None
    assert await full_counts(identities[0][1]) == {
        "checkpoints": 1, "events": 1, "deliveries": 0, "state_rows": 0,
    }
    assert no_assessor_storage.await_count == 2
    assert await identity_accounting(identities[0][1]) == accounting

    # A new occurrence chains after the first and counts once more.
    second = _no_assessor_ctx(identities[0], key="core-key-2", text="Second unit of work.")
    await execute_locked_checkpoint_only(second)
    assert second.checkpoint_receipt.seq == 2
    assert second.checkpoint_receipt.prev_checkpoint_id == reply["checkpoint"]["checkpoint_id"]
    after = await identity_accounting(identities[0][1])
    assert after["total_updates"] == 2
    assert after["last_activity_at"] >= accounting["last_activity_at"]


@pytest.mark.parametrize("identity_status", ["paused", "waiting_input"])
async def test_no_assessor_checkin_keeps_the_lifecycle_gate(identities, no_assessor_storage, identity_status):
    from src.mcp_handlers.updates.phases import execute_locked_checkpoint_only
    from src.services.checkpoint_service import CheckpointBoundaryStop

    conn = await asyncpg.connect(TEST_DB_URL)
    try:
        async with conn.transaction():
            await conn.execute("UPDATE core.agents SET status='paused' WHERE id=$1", identities[0][0])
            await conn.execute("UPDATE core.identities SET status=$2 WHERE identity_id=$1", identities[0][1], identity_status)
    finally:
        await conn.close()
    ctx = _no_assessor_ctx(identities[0])
    with pytest.raises(CheckpointBoundaryStop) as stop:
        await execute_locked_checkpoint_only(ctx)
    assert stop.value.code == "CHECKPOINT_REFUSED"
    if identity_status == "waiting_input":
        assert "operator" in str(stop.value) and "disagree" in str(stop.value)
        assert "agent(action='resume')" not in str(stop.value)
    assert await full_counts(identities[0][1]) == {
        "checkpoints": 0, "events": 0, "deliveries": 0, "state_rows": 0,
    }
