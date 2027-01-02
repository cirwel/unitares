"""Live PostgreSQL (governance_test) drills for Stage 2 PR 2:
- Migration 095 idempotency, pre-existing duplicate safe-detach, ON DELETE SET NULL, and schema constraints
- Atomic single-transaction fenced commit_checkpoint_assessment (stale gen=1 writes 0 rows!)
- Concurrent reclaim & concurrent seq=1/seq=2 advisory locking
- Predecessor overtake prevention and unblocking
- Process-survived-timeout & post-state-commit crash drills against real PostgreSQL + UNITARESMonitor
- §7.4 receipt_only + include_assessment_result end-to-end (including cross-agent isolation)
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import uuid

import pytest
import pytest_asyncio

from src import agent_lifecycle, agent_loop_detection as ald, agent_monitor_state
from src.checkpoints import CheckpointProvenance
from src.db.mixins.agent import AgentMixin
from src.db.mixins.checkpoint import CheckpointMixin
from src.db.mixins.identity import IdentityMixin
from src.db.mixins.state import StateMixin
from src.governance_monitor import UNITARESMonitor
from src.mcp_handlers.updates.context import UpdateContext
from src.services.update_workflow_service import run_process_update_workflow
from tests.helpers import make_agent_meta, make_mock_server, parse_result
from tests.test_db_utils import TEST_DB_URL, can_connect_to_test_db, ensure_test_database_schema

asyncpg = pytest.importorskip("asyncpg")
pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not can_connect_to_test_db(), reason="governance_test database not available",
    ),
]


class _PGBackend(CheckpointMixin, StateMixin, IdentityMixin, AgentMixin):
    @asynccontextmanager
    async def acquire(self):
        conn = await asyncpg.connect(TEST_DB_URL)
        try:
            yield conn
        finally:
            await conn.close()


class _DummyLock:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


@pytest_asyncio.fixture
async def pg_identities():
    await ensure_test_database_schema()
    conn = await asyncpg.connect(TEST_DB_URL)
    values = []
    try:
        database = await conn.fetchval("SELECT current_database()")
        assert database != "governance" and database.startswith("governance_test")
        for _ in range(2):
            agent = f"test-p3-{uuid.uuid4()}"
            await conn.execute("INSERT INTO core.agents(id, api_key) VALUES ($1, 'test-key')", agent)
            identity = await conn.fetchval(
                "INSERT INTO core.identities(agent_id, api_key_hash) VALUES ($1, 'test-hash') RETURNING identity_id",
                agent,
            )
            values.append((agent, identity))
        yield values
    finally:
        ids, agents = [item[1] for item in values], [item[0] for item in values]
        await conn.execute(
            "DELETE FROM assessment.checkpoint_deliveries WHERE checkpoint_id IN "
            "(SELECT checkpoint_id FROM core.checkpoints WHERE identity_id = ANY($1::bigint[]))",
            ids,
        )
        await conn.execute("DELETE FROM core.tactical_predictions WHERE agent_id = ANY($1::text[])", agents)
        await conn.execute("DELETE FROM core.agent_state WHERE identity_id = ANY($1::bigint[])", ids)
        await conn.execute("DELETE FROM core.checkpoint_outbox WHERE identity_id = ANY($1::bigint[])", ids)
        await conn.execute(
            "UPDATE core.checkpoint_streams SET last_seq = 0, last_checkpoint_id = NULL WHERE identity_id = ANY($1::bigint[])",
            ids,
        )
        await conn.execute("DELETE FROM core.checkpoints WHERE identity_id = ANY($1::bigint[])", ids)
        await conn.execute("DELETE FROM core.checkpoint_streams WHERE identity_id = ANY($1::bigint[])", ids)
        await conn.execute("DELETE FROM core.identities WHERE identity_id = ANY($1::bigint[])", ids)
        await conn.execute("DELETE FROM core.agents WHERE id = ANY($1::text[])", agents)
        await conn.close()


async def _accept(backend: _PGBackend, identity: tuple[str, int], *, key: str, payload: bytes = b'{"step":1}'):
    return await backend.accept_checkpoint(
        agent_id=identity[0],
        identity_id=identity[1],
        idempotency_key=key,
        request_payload=payload,
        report_excerpt="P3 live Postgres drill.",
        provenance=CheckpointProvenance(identity_tier="strong", proof_origin="caller_asserted"),
        attempt_id=str(uuid.uuid4()),
    )


async def test_migration_095_is_idempotent_and_enforces_partial_unique_indexes(pg_identities):
    sql = (Path(__file__).parents[2] / "db/postgres/migrations/095_checkpoint_assessment_idempotency.sql").read_text()
    body = sql.split("BEGIN;", 1)[1].rsplit("COMMIT;", 1)[0]
    backend = _PGBackend()
    agent, identity_id = pg_identities[0]

    # Verify core.agent_state.checkpoint_id FK enforces ON DELETE SET NULL (confdeltype = 'n').
    async with backend.acquire() as conn:
        fk_deltype = await conn.fetchval(
            """
            SELECT confdeltype::text
            FROM pg_constraint
            WHERE conname = 'agent_state_checkpoint_id_fkey'
              AND conrelid = 'core.agent_state'::regclass
            """,
        )
    assert fk_deltype == "n"

    # Re-apply migration 095 body twice inside a rollback-only transaction AND
    # verify pre-095 duplicate tactical_predictions safe-detach (NULL checkpoint_id, 0 deletes)!
    dup_cp = await _accept(backend, pg_identities[0], key="mig-095-dup-detach-key")
    dup_cp_uuid = uuid.UUID(dup_cp.checkpoint_id)
    async with backend.acquire() as conn:
        tx = conn.transaction()
        await tx.start()
        try:
            await conn.execute("DROP INDEX IF EXISTS core.uq_tactical_predictions_checkpoint_advertised")
            await conn.execute("DROP INDEX IF EXISTS core.uq_tactical_predictions_checkpoint_evidence_row")
            adv_keep = f"dup-adv-keep-{uuid.uuid4().hex[:8]}"
            adv_drop = f"dup-adv-drop-{uuid.uuid4().hex[:8]}"
            ev_keep = f"dup-ev-keep-{uuid.uuid4().hex[:8]}"
            ev_drop = f"dup-ev-drop-{uuid.uuid4().hex[:8]}"
            for pid, role, ev_idx, offset_s in (
                (adv_keep, "advertised", None, 20),
                (adv_drop, "advertised", None, 10),
                (ev_keep, "evidence_row", 0, 20),
                (ev_drop, "evidence_row", 0, 10),
            ):
                await conn.execute(
                    """
                    INSERT INTO core.tactical_predictions (
                        prediction_id, agent_id, checkpoint_id, prediction_role,
                        evidence_row_index, confidence, decision_action, created_at, expires_at
                    )
                    VALUES (
                        $1, $2, $3, $4, $5, 0.8, 'proceed',
                        now() - make_interval(secs => $6),
                        now() + interval '1 hour'
                    )
                    """,
                    pid, agent, dup_cp_uuid, role, ev_idx, float(offset_s),
                )
            await conn.execute(body)
            await conn.execute(body)

            rows = await conn.fetch(
                "SELECT prediction_id, checkpoint_id FROM core.tactical_predictions "
                "WHERE prediction_id = ANY($1::text[])",
                [adv_keep, adv_drop, ev_keep, ev_drop],
            )
            by_pid = {r["prediction_id"]: r["checkpoint_id"] for r in rows}
            assert len(by_pid) == 4  # Zero rows deleted!
            assert by_pid[adv_keep] == dup_cp_uuid and by_pid[adv_drop] is None
            assert by_pid[ev_keep] == dup_cp_uuid and by_pid[ev_drop] is None
        finally:
            await tx.rollback()

    # Verify core.agent_state allows multiple NULL checkpoint_id rows and deduplicates non-NULL checkpoint_id.
    s_null_1 = await backend.record_agent_state(identity_id, 0.2, 0.8, 0.0, "EXPLORATION", 0.5, {"E": 0.7})
    await asyncio.sleep(0.01)
    s_null_2 = await backend.record_agent_state(identity_id, 0.2, 0.8, 0.0, "EXPLORATION", 0.5, {"E": 0.7})
    assert s_null_1 != s_null_2

    cp = await _accept(backend, pg_identities[0], key="mig-095-state-key")
    s_cp_1 = await backend.record_agent_state(
        identity_id, 0.2, 0.8, 0.0, "EXPLORATION", 0.5, {"E": 0.7, "verdict": "safe"}, checkpoint_id=cp.checkpoint_id,
    )
    s_cp_2 = await backend.record_agent_state(
        identity_id, 0.3, 0.7, 0.1, "CONVERGENCE", 0.6, {"E": 0.6, "verdict": "caution"}, checkpoint_id=cp.checkpoint_id,
    )
    assert s_cp_1 == s_cp_2

    # Verify core.tactical_predictions enforces 1 advertised prediction per checkpoint while allowing multiple evidence_row indices!
    assert await backend.record_tactical_prediction(
        prediction_id=f"adv-1-{uuid.uuid4().hex[:8]}",
        agent_id=agent,
        confidence=0.8,
        decision_action="proceed",
        checkpoint_id=cp.checkpoint_id,
        prediction_role="advertised",
    ) is True
    assert await backend.record_tactical_prediction(
        prediction_id=f"adv-2-{uuid.uuid4().hex[:8]}",
        agent_id=agent,
        confidence=0.9,
        decision_action="proceed",
        checkpoint_id=cp.checkpoint_id,
        prediction_role="advertised",
    ) is True
    for idx in (0, 1, 0):  # index 0 repeated -> deduplicated, index 1 allowed!
        assert await backend.record_tactical_prediction(
            prediction_id=f"ev-{idx}-{uuid.uuid4().hex[:8]}",
            agent_id=agent,
            confidence=0.8,
            decision_action="proceed",
            checkpoint_id=cp.checkpoint_id,
            prediction_role="evidence_row",
            evidence_row_index=idx,
        ) is True

    async with backend.acquire() as conn:
        adv_count = await conn.fetchval(
            "SELECT count(*) FROM core.tactical_predictions WHERE checkpoint_id = $1 AND prediction_role = 'advertised'",
            uuid.UUID(cp.checkpoint_id),
        )
        ev_count = await conn.fetchval(
            "SELECT count(*) FROM core.tactical_predictions WHERE checkpoint_id = $1 AND prediction_role = 'evidence_row'",
            uuid.UUID(cp.checkpoint_id),
        )
    assert adv_count == 1
    assert ev_count == 2


async def test_postgres_atomic_fenced_commit_concurrent_reclaim_and_predecessor_blocking(pg_identities):
    backend = _PGBackend()
    agent, identity_id = pg_identities[0]
    other_agent, other_identity_id = pg_identities[1]
    cp1 = await _accept(backend, pg_identities[0], key="pg-seq-1", payload=b'{"seq":1}')
    cp2 = await _accept(backend, pg_identities[0], key="pg-seq-2", payload=b'{"seq":2}')

    # 1) Claim cp1 -> attempt_generation=1, lease_expires_at set.
    c1 = await backend.claim_checkpoint_assessment(checkpoint_id=cp1.checkpoint_id, assessor="eisv-sync-v1")
    assert c1.claimed is True
    assert c1.attempt_generation == 1
    assert c1.lease_expires_at is not None
    assert c1.reclaimed is False

    # 2) cp2 cannot overtake unresolved cp1!
    c2_blocked = await backend.claim_checkpoint_assessment(checkpoint_id=cp2.checkpoint_id, assessor="eisv-sync-v1")
    assert c2_blocked.claimed is False
    assert c2_blocked.blocked_by_predecessor_seq == 1
    assert c2_blocked.status == "pending"

    # 3) Active lease cannot be reclaimed yet.
    not_expired = await backend.claim_checkpoint_assessment(
        checkpoint_id=cp1.checkpoint_id, assessor="eisv-sync-v1", allow_reclaim=True,
    )
    assert not_expired.claimed is False

    # 4) Expired post-095 lease_expires_at IS reclaimable;
    #    two concurrent reclaimers get strictly ONE winner!
    async with backend.acquire() as conn:
        await conn.execute(
            "UPDATE assessment.checkpoint_deliveries "
            "SET lease_expires_at = clock_timestamp() - interval '5 seconds' "
            "WHERE checkpoint_id = $1 AND assessor = 'eisv-sync-v1'",
            uuid.UUID(cp1.checkpoint_id),
        )
    reclaim_results = await asyncio.gather(
        backend.claim_checkpoint_assessment(checkpoint_id=cp1.checkpoint_id, assessor="eisv-sync-v1", allow_reclaim=True),
        backend.claim_checkpoint_assessment(checkpoint_id=cp1.checkpoint_id, assessor="eisv-sync-v1", allow_reclaim=True),
    )
    winners = [r for r in reclaim_results if r.claimed]
    losers = [r for r in reclaim_results if not r.claimed]
    assert len(winners) == 1 and len(losers) == 1
    c1_reclaimed = winners[0]
    assert c1_reclaimed.reclaimed is True
    assert c1_reclaimed.attempt_generation == 2
    assert c1_reclaimed.claim_token != c1.claim_token

    # 5) Stale generation 1 atomic commit is FENCED FIRST and writes ZERO rows to agent_state or tactical_predictions!
    stale_commit = await backend.commit_checkpoint_assessment(
        checkpoint_id=cp1.checkpoint_id,
        assessor="eisv-sync-v1",
        claim_token=c1.claim_token,
        expected_generation=1,
        state_row={
            "identity_id": identity_id,
            "entropy": 0.9, "integrity": 0.1, "void": 0.5,
            "regime": "DIVERGENCE", "coherence": 0.2,
            "state_json": {"E": 0.1, "verdict": "high-risk"},
            "risk_score": 0.9, "epistemic_class": "agent_report",
        },
        prediction={
            "prediction_id": f"stale-pred-{uuid.uuid4().hex[:8]}",
            "agent_id": agent,
            "confidence": 0.1,
            "decision_action": "pause",
        },
    )
    assert stale_commit["committed"] is False
    assert stale_commit["fenced"] is True
    async with backend.acquire() as conn:
        assert await conn.fetchval(
            "SELECT count(*) FROM core.agent_state WHERE checkpoint_id = $1", uuid.UUID(cp1.checkpoint_id),
        ) == 0
        assert await conn.fetchval(
            "SELECT count(*) FROM core.tactical_predictions WHERE checkpoint_id = $1", uuid.UUID(cp1.checkpoint_id),
        ) == 0

    # 6) Generation 2 atomic commit persists state + prediction + completed delivery in ONE transaction!
    pred2_id = f"gen2-pred-{uuid.uuid4().hex[:8]}"
    good_commit = await backend.commit_checkpoint_assessment(
        checkpoint_id=cp1.checkpoint_id,
        assessor="eisv-sync-v1",
        claim_token=c1_reclaimed.claim_token,
        expected_generation=2,
        state_row={
            "identity_id": identity_id,
            "entropy": 0.15, "integrity": 0.85, "void": 0.0,
            "regime": "EXPLORATION", "coherence": 0.55,
            "state_json": {"E": 0.75, "verdict": "safe", "action": "proceed"},
            "risk_score": 0.12, "epistemic_class": "agent_report",
        },
        prediction={
            "prediction_id": pred2_id,
            "agent_id": agent,
            "confidence": 0.85,
            "decision_action": "proceed",
        },
    )
    assert good_commit["committed"] is True
    assert good_commit["fenced"] is False
    assert good_commit["state_id"] is not None
    assert good_commit["prediction_id"] == pred2_id

    # Cross-agent isolation on get_agent_state_by_checkpoint_id & get_checkpoint_advertised_prediction:
    assert await backend.get_agent_state_by_checkpoint_id(
        identity_id=other_identity_id, checkpoint_id=cp1.checkpoint_id, agent_id=other_agent,
    ) is None
    assert await backend.get_checkpoint_advertised_prediction(
        agent_id=other_agent, checkpoint_id=cp1.checkpoint_id,
    ) is None
    own_state = await backend.get_agent_state_by_checkpoint_id(
        identity_id=identity_id, checkpoint_id=cp1.checkpoint_id, agent_id=agent,
    )
    assert own_state is not None and own_state.state_id == good_commit["state_id"]

    # 7) cp1 completion unblocks cp2!
    c2_ok = await backend.claim_checkpoint_assessment(checkpoint_id=cp2.checkpoint_id, assessor="eisv-sync-v1")
    assert c2_ok.claimed is True
    assert c2_ok.attempt_generation == 1
    assert c2_ok.blocked_by_predecessor_seq is None


async def test_postgres_end_to_end_drills_and_receipt_only_assessment_result(pg_identities, monkeypatch):
    """Real PostgreSQL + real UNITARESMonitor end-to-end:
    (a) process-survived-timeout on atomic commit -> live monitor unmutated -> lease expires -> reclaim applies ODE/EMA once
    (b) receipt_only=True + include_assessment_result=True reads persisted core.agent_state + core.tactical_predictions
    (c) process-killed post-state-commit crash -> reclaim reconciles without ODE/EMA re-step (including cold empty monitors dict)
    """
    from src import agent_storage

    backend = _PGBackend()
    agent, identity_id = pg_identities[0]
    mon = UNITARESMonitor(agent_id=agent, load_state=False)
    meta = make_agent_meta(status="active", total_updates=0, purpose="testing", active_session_key="pg-sess")
    meta.api_key = "test-key"
    meta.health_status = "unknown"
    meta.recent_update_timestamps = []
    meta.recent_decisions = []
    meta.add_recent_update = MagicMock(
        side_effect=lambda ts, dec: (meta.recent_update_timestamps.append(ts), meta.recent_decisions.append(dec))
    )
    meta.add_lifecycle_event = MagicMock()
    meta.loop_cooldown_until = None
    meta.loop_detected_at = None
    meta.loop_incidents = []
    meta.tags = []
    meta.dialectic_conditions = []
    meta.parent_agent_id = None

    monitors_dict = {agent: mon}
    metadata_dict = {agent: meta}
    server = make_mock_server(agent_metadata=metadata_dict, monitors=monitors_dict)
    server.lock_manager.acquire_agent_lock_async = MagicMock(return_value=_DummyLock())
    server.process_update_authenticated_async = ald.process_update_authenticated_async

    backend.load_agent_baseline = AsyncMock(return_value=None)
    backend.save_agent_baseline = AsyncMock(return_value=None)
    backend.record_outcome_event = AsyncMock(return_value="out-pg")

    monkeypatch.setenv("UNITARES_POLICY_ACTUATION", "observe")
    monkeypatch.setattr("src.db.get_db", lambda: backend)
    monkeypatch.setattr("src.agent_storage.get_db", lambda: backend)
    monkeypatch.setattr(agent_storage, "_db_ready_cache", {id(backend): True})
    monkeypatch.setattr(agent_monitor_state, "monitors", monitors_dict)
    monkeypatch.setattr(ald, "monitors", monitors_dict)
    monkeypatch.setattr(ald, "agent_metadata", metadata_dict)
    monkeypatch.setattr(ald, "verify_agent_ownership", lambda *_a, **_kw: (True, None))
    monkeypatch.setattr(ald, "detect_loop_pattern", lambda *_a: (False, ""))
    monkeypatch.setattr(ald, "save_monitor_state_async", AsyncMock())
    monkeypatch.setattr(agent_monitor_state, "save_monitor_state_async", AsyncMock())
    monkeypatch.setattr(agent_lifecycle, "monitors", monitors_dict)
    monkeypatch.setattr(agent_lifecycle, "agent_metadata", metadata_dict)
    monkeypatch.setattr(agent_lifecycle, "get_or_create_monitor", lambda aid: monitors_dict[aid])
    monkeypatch.setattr(agent_monitor_state, "hydrate_from_db_if_fresh", AsyncMock(return_value=False))
    monkeypatch.setattr(agent_monitor_state, "hydrate_resolved_authority_if_missing", AsyncMock(return_value=False))
    monkeypatch.setattr(agent_monitor_state, "hydrate_stated_confidence_if_missing", AsyncMock(return_value=False))
    monkeypatch.setattr("src.mcp_handlers.context.get_context_agent_id", lambda: agent)
    monkeypatch.setattr("src.mcp_handlers.context.get_context_session_key", lambda: "pg-sess")
    monkeypatch.setattr("src.mcp_handlers.context.get_session_resolution_source", lambda: "client_session_id")
    monkeypatch.setattr("src.mcp_handlers.context.get_session_proof_origin", lambda: "caller_asserted")
    monkeypatch.setattr("src.mcp_handlers.context.get_trajectory_confidence", lambda: None)
    monkeypatch.setattr("src.mcp_handlers.identity.handlers.ensure_agent_persisted", AsyncMock(return_value=False))
    monkeypatch.setattr("src.agent_behavioral_baseline.ensure_baseline_loaded", AsyncMock(return_value=None))
    monkeypatch.setattr("src.agent_behavioral_baseline.compute_anomaly_entropy", lambda *_a, **_kw: 0.0)
    monkeypatch.setattr("src.agent_behavioral_baseline.schedule_baseline_save", lambda *_a: None)
    monkeypatch.setattr("src.agent_profile.save_profile_to_postgres", AsyncMock())

    async def _call(**args):
        ctx = UpdateContext(
            arguments={"client_session_id": "pg-sess", "complexity": 0.5, "confidence": 0.85, **args},
            mcp_server=server,
        )
        return parse_result(await run_process_update_workflow(ctx))

    # --- (a) process-survived-timeout drill against real Postgres (atomic commit tx) ---
    orig_commit = agent_storage.commit_checkpoint_assessment
    fail_once = {"armed": True}

    async def _flaky_commit(*a, **kw):
        if fail_once["armed"]:
            fail_once["armed"] = False
            raise TimeoutError("postgres atomic commit timed out")
        return await orig_commit(*a, **kw)

    monkeypatch.setattr(agent_storage, "commit_checkpoint_assessment", _flaky_commit)
    res_timeout = await _call(idempotency_key="pg-drill-1", response_text="Completed P3 postgres drill 1.")
    assert res_timeout["error_code"] == "CHECKPOINT_ASSESSMENT_UNCONFIRMED"
    cp1_id = res_timeout["checkpoint"]["checkpoint_id"]
    assert monitors_dict[agent] is mon
    assert monitors_dict[agent].state.update_count == 0
    assert meta.health_status == "unknown"

    # Pending lookup while delivery is 'started' returns pending without synthetic verdict.
    pending = await _call(
        idempotency_key="pg-drill-1",
        response_text="Completed P3 postgres drill 1.",
        receipt_only=True,
        include_assessment_result=True,
    )
    assert pending["success"] is True
    assert pending["assessment_result"]["status"] == "pending"
    assert "verdict" not in pending["assessment_result"]

    # Expire lease in Postgres and reclaim!
    async with backend.acquire() as conn:
        await conn.execute(
            "UPDATE assessment.checkpoint_deliveries "
            "SET lease_expires_at = clock_timestamp() - interval '5 seconds' "
            "WHERE checkpoint_id = $1 AND assessor = 'eisv-sync-v1'",
            uuid.UUID(cp1_id),
        )
    res_reclaim = await _call(idempotency_key="pg-drill-1", response_text="Completed P3 postgres drill 1.")
    assert res_reclaim["success"] is True
    assert res_reclaim["checkpoint"]["assessment"]["status"] == "completed"
    assert monitors_dict[agent].state.update_count == 1

    # --- (b) §7.4 completed receipt_only + include_assessment_result ---
    completed_lookup = await _call(
        idempotency_key="pg-drill-1",
        response_text="Completed P3 postgres drill 1.",
        receipt_only=True,
        include_assessment_result=True,
    )
    ar = completed_lookup["assessment_result"]
    assert ar["status"] == "completed"
    assert ar["checkpoint_id"] == cp1_id
    assert ar["verdict"] in ("safe", "caution", "high-risk")
    assert isinstance(ar["prediction_id"], str) and ar["prediction_id"]
    assert isinstance(ar["risk_score"], float)

    # Verify exact row counts + eisv_instrument stamp in Postgres:
    async with backend.acquire() as conn:
        state_row = await conn.fetchrow(
            "SELECT state_id, state_json FROM core.agent_state WHERE checkpoint_id = $1",
            uuid.UUID(cp1_id),
        )
        assert state_row is not None
        import json as _json
        sj = _json.loads(state_row["state_json"]) if isinstance(state_row["state_json"], str) else state_row["state_json"]
        assert sj["eisv_instrument"]["updates_since_change"] == 1
        assert isinstance(sj.get("ode_controller"), dict)
        assert isinstance(sj["ode_controller"].get("governor"), dict)
        pred_cnt = await conn.fetchval(
            "SELECT count(*) FROM core.tactical_predictions WHERE checkpoint_id = $1 AND prediction_role = 'advertised'",
            uuid.UUID(cp1_id),
        )
        gen = await conn.fetchval(
            "SELECT attempt_generation FROM assessment.checkpoint_deliveries WHERE checkpoint_id = $1 AND assessor = 'eisv-sync-v1'",
            uuid.UUID(cp1_id),
        )
    assert pred_cnt == 1 and gen == 2

    # --- (c) process-killed / post-state-commit crash drill (cold empty monitors dict!) ---
    # Accept cp2, claim delivery 'started', persist core.agent_state + tactical_prediction,
    # then simulate process restart (empty monitors_dict!) and lease expiry.
    monkeypatch.setattr(agent_storage, "commit_checkpoint_assessment", orig_commit)
    cp2_ctx = UpdateContext(
        arguments={
            "client_session_id": "pg-sess",
            "complexity": 0.5,
            "confidence": 0.85,
            "idempotency_key": "pg-drill-2",
            "response_text": "Completed P3 postgres drill 2.",
        },
        mcp_server=server,
    )
    from src.services.checkpoint_service import capture_checkpoint_request
    capture_checkpoint_request(cp2_ctx)
    cp2 = await backend.accept_checkpoint(
        agent_id=agent,
        identity_id=identity_id,
        idempotency_key="pg-drill-2",
        request_payload=cp2_ctx.checkpoint_request,
        report_excerpt="Completed P3 postgres drill 2.",
        provenance=CheckpointProvenance(identity_tier="strong", proof_origin="caller_asserted"),
        attempt_id=str(uuid.uuid4()),
    )
    c2 = await backend.claim_checkpoint_assessment(checkpoint_id=cp2.checkpoint_id, assessor="eisv-sync-v1")
    assert c2.claimed is True
    await backend.record_agent_state(
        identity_id, 0.14, 0.82, 0.01, "EXPLORATION", 0.52,
        {"E": 0.74, "verdict": "safe", "action": "proceed", "risk_score": 0.15},
        risk_score=0.15, epistemic_class="agent_report", checkpoint_id=cp2.checkpoint_id,
    )
    cp2_pred_id = f"pg-crash-pred-{uuid.uuid4().hex[:8]}"
    await backend.record_tactical_prediction(
        prediction_id=cp2_pred_id, agent_id=agent, confidence=0.85,
        decision_action="proceed", checkpoint_id=cp2.checkpoint_id, prediction_role="advertised",
    )
    # Simulate process restart: wipe in-memory monitors and expire cp2's lease!
    monitors_dict.clear()
    async with backend.acquire() as conn:
        await conn.execute(
            "UPDATE assessment.checkpoint_deliveries "
            "SET lease_expires_at = clock_timestamp() - interval '5 seconds' "
            "WHERE checkpoint_id = $1 AND assessor = 'eisv-sync-v1'",
            uuid.UUID(cp2.checkpoint_id),
        )

    process_spy = MagicMock(wraps=UNITARESMonitor.process_update)
    monkeypatch.setattr(UNITARESMonitor, "process_update", process_spy)
    reconciled = await _call(idempotency_key="pg-drill-2", response_text="Completed P3 postgres drill 2.")

    assert reconciled["success"] is True
    assert reconciled["reconciled"] is True
    assert "next_action" in reconciled
    assert reconciled["checkpoint"]["checkpoint_id"] == cp2.checkpoint_id
    assert reconciled["checkpoint"]["assessment"]["status"] == "completed"
    assert reconciled["assessment_result"]["checkpoint_id"] == cp2.checkpoint_id
    assert reconciled["assessment_result"]["prediction_id"] == cp2_pred_id
    process_spy.assert_not_called()
    assert agent in monitors_dict
    assert monitors_dict[agent].state.update_count == 2
    assert monitors_dict[agent]._last_prediction_id == cp2_pred_id
    async with backend.acquire() as conn:
        assert await conn.fetchval(
            "SELECT count(*) FROM core.agent_state WHERE checkpoint_id = $1", uuid.UUID(cp2.checkpoint_id),
        ) == 1
        assert await conn.fetchval(
            "SELECT count(*) FROM core.tactical_predictions WHERE checkpoint_id = $1 AND prediction_role = 'advertised'",
            uuid.UUID(cp2.checkpoint_id),
        ) == 1


@pytest.mark.asyncio
async def test_postgres_p3_keyless_stalled_predecessor_retires_after_lease_expiry_and_savepoint_recovers(
    pg_identities,
):
    """Grok P0 + P2 #4 live Postgres drill:
    1. A keyless check-in (idempotency_key=None) that stalls in 'started' blocks later seq while lease is active,
       then retires cleanly to 'failed' (or 'completed' if state exists) once its lease expires so the identity is never bricked.
    2. A duplicate/collision inside commit_checkpoint_assessment recovers via nested SAVEPOINT without 25P02.
    """
    backend = _PGBackend()
    agent, identity_id = pg_identities[0]
    prov = CheckpointProvenance(identity_tier="strong", proof_origin="caller_asserted")

    # 1. Keyless check-in #1 (idempotency_key=None, retry_safe=False) accepted & claimed 'started':
    cp1 = await backend.accept_checkpoint(
        agent_id=agent,
        identity_id=identity_id,
        idempotency_key=None,
        request_payload=b'{"step":"keyless-stalled"}',
        report_excerpt="keyless stalled",
        provenance=prov,
        attempt_id=str(uuid.uuid4()),
    )
    assert cp1.retry_safe is False
    c1 = await backend.claim_checkpoint_assessment(
        checkpoint_id=cp1.checkpoint_id, assessor="eisv-sync-v1", lease_seconds=90.0,
    )
    assert c1.claimed is True

    # While cp1's lease is active, cp2 is blocked with CHECKPOINT_PREDECESSOR_PENDING:
    cp2 = await backend.accept_checkpoint(
        agent_id=agent,
        identity_id=identity_id,
        idempotency_key=None,
        request_payload=b'{"step":"keyless-after-stall"}',
        report_excerpt="keyless after stall",
        provenance=prov,
        attempt_id=str(uuid.uuid4()),
    )
    blocked = await backend.claim_checkpoint_assessment(
        checkpoint_id=cp2.checkpoint_id, assessor="eisv-sync-v1", lease_seconds=90.0,
    )
    assert blocked.claimed is False
    assert blocked.blocked_by_predecessor_seq == cp1.seq

    # Expire cp1's lease -> cp2 claims cleanly, retiring un-retryable cp1 to 'failed' (never bricking identity!):
    async with backend.acquire() as conn:
        await conn.execute(
            "UPDATE assessment.checkpoint_deliveries "
            "SET lease_expires_at = clock_timestamp() - interval '5 seconds' "
            "WHERE checkpoint_id = $1 AND assessor = 'eisv-sync-v1'",
            uuid.UUID(cp1.checkpoint_id),
        )
    unblocked = await backend.claim_checkpoint_assessment(
        checkpoint_id=cp2.checkpoint_id, assessor="eisv-sync-v1", lease_seconds=90.0,
    )
    assert unblocked.claimed is True
    assert unblocked.blocked_by_predecessor_seq is None
    assert unblocked.reconciled_predecessor_state is False
    assert await backend.get_checkpoint_assessment_status(
        checkpoint_id=cp1.checkpoint_id, assessor="eisv-sync-v1",
    ) == "failed"

    # Commit cp2 cleanly, then test expired predecessor WITH committed core.agent_state -> retires to 'completed'
    # and flags reconciled_predecessor_state=True on cp3!
    state_id_2 = await backend.record_agent_state(
        identity_id=identity_id,
        entropy=0.2,
        integrity=0.8,
        void=-0.01,
        regime="EXPLORATION",
        coherence=0.5,
        state_json={
            "E": 0.7,
            "verdict": "safe",
            "action": "proceed",
            "eisv_telemetry": {
                "measurement": {
                    "ode": {"source": "ode_diagnostic", "values": {"E": 0.64, "I": 0.77, "S": 0.25, "V": -0.04}},
                },
            },
        },
        risk_score=0.14,
        checkpoint_id=cp2.checkpoint_id,
    )
    assert isinstance(state_id_2, int)
    async with backend.acquire() as conn:
        await conn.execute(
            "UPDATE assessment.checkpoint_deliveries "
            "SET lease_expires_at = clock_timestamp() - interval '5 seconds' "
            "WHERE checkpoint_id = $1 AND assessor = 'eisv-sync-v1'",
            uuid.UUID(cp2.checkpoint_id),
        )
    cp3 = await backend.accept_checkpoint(
        agent_id=agent,
        identity_id=identity_id,
        idempotency_key="k-pg-cp3",
        request_payload=b'{"step":"after-committed-expired-pred"}',
        report_excerpt="after committed expired pred",
        provenance=prov,
        attempt_id=str(uuid.uuid4()),
    )
    c3 = await backend.claim_checkpoint_assessment(
        checkpoint_id=cp3.checkpoint_id, assessor="eisv-sync-v1", lease_seconds=90.0,
    )
    assert c3.claimed is True
    assert c3.reconciled_predecessor_state is True
    assert await backend.get_checkpoint_assessment_status(
        checkpoint_id=cp2.checkpoint_id, assessor="eisv-sync-v1",
    ) == "completed"
    assert await backend.count_agent_states(identity_id, exclude_synthetic=True) == 1

    # 2. Verify nested SAVEPOINT inside commit_checkpoint_assessment handles duplicate checkpoint_id
    # without aborting the outer transaction (25P02):
    await backend.record_agent_state(
        identity_id=identity_id,
        entropy=0.22,
        integrity=0.81,
        void=-0.02,
        regime="EXPLORATION",
        coherence=0.51,
        state_json={"E": 0.71, "verdict": "safe", "action": "proceed"},
        risk_score=0.16,
        checkpoint_id=cp3.checkpoint_id,
    )
    commit3 = await backend.commit_checkpoint_assessment(
        checkpoint_id=cp3.checkpoint_id,
        assessor="eisv-sync-v1",
        claim_token=c3.claim_token,
        expected_generation=c3.attempt_generation,
        state_row={
            "identity_id": identity_id,
            "entropy": 0.22,
            "integrity": 0.81,
            "void": -0.02,
            "regime": "EXPLORATION",
            "coherence": 0.51,
            "state_json": {"E": 0.71, "verdict": "safe", "action": "proceed"},
            "risk_score": 0.16,
            "epistemic_class": "agent_report",
        },
    )
    assert commit3["committed"] is True
    assert commit3["fenced"] is False
    assert isinstance(commit3["state_id"], int)
    assert await backend.count_agent_states(identity_id, exclude_synthetic=True) == 2

    # 3. Grok P1 #1: Abandoned 'pending' predecessor (blocked by earlier 'started', then
    # aged past 90 s with NULL claim_token/started_at) MUST retire cleanly without
    # violating migration 081's CHECK constraint!
    cp4 = await backend.accept_checkpoint(
        agent_id=agent,
        identity_id=identity_id,
        idempotency_key=None,
        request_payload=b'{"step":"started-blocker-for-pending"}',
        report_excerpt="started blocker",
        provenance=prov,
        attempt_id=str(uuid.uuid4()),
    )
    c4 = await backend.claim_checkpoint_assessment(
        checkpoint_id=cp4.checkpoint_id, assessor="eisv-sync-v1", lease_seconds=90.0,
    )
    assert c4.claimed is True
    cp5 = await backend.accept_checkpoint(
        agent_id=agent,
        identity_id=identity_id,
        idempotency_key=None,
        request_payload=b'{"step":"blocked-pending-abandoned"}',
        report_excerpt="blocked pending",
        provenance=prov,
        attempt_id=str(uuid.uuid4()),
    )
    b5 = await backend.claim_checkpoint_assessment(
        checkpoint_id=cp5.checkpoint_id, assessor="eisv-sync-v1", lease_seconds=90.0,
    )
    assert b5.claimed is False and b5.blocked_by_predecessor_seq == cp4.seq
    assert await backend.get_checkpoint_assessment_status(
        checkpoint_id=cp5.checkpoint_id, assessor="eisv-sync-v1",
    ) == "pending"

    # Expire cp4's lease and let cp5's immutable recorded_at age past a short
    # lease_seconds window (0.05s) so BOTH 'started' cp4 AND 'pending' cp5
    # (NULL claim_token/started_at) must be retired cleanly under 081's CHECK!
    async with backend.acquire() as conn:
        await conn.execute(
            "UPDATE assessment.checkpoint_deliveries "
            "SET lease_expires_at = clock_timestamp() - interval '10 seconds' "
            "WHERE checkpoint_id = $1 AND assessor = 'eisv-sync-v1'",
            uuid.UUID(cp4.checkpoint_id),
        )
    await asyncio.sleep(0.08)

    cp6 = await backend.accept_checkpoint(
        agent_id=agent,
        identity_id=identity_id,
        idempotency_key="k-pg-cp6-pause",
        request_payload=b'{"step":"after-pending-retired-with-pause"}',
        report_excerpt="after pending retired",
        provenance=prov,
        attempt_id=str(uuid.uuid4()),
    )
    c6 = await backend.claim_checkpoint_assessment(
        checkpoint_id=cp6.checkpoint_id, assessor="eisv-sync-v1", lease_seconds=0.05,
    )
    assert c6.claimed is True
    assert await backend.get_checkpoint_assessment_status(
        checkpoint_id=cp4.checkpoint_id, assessor="eisv-sync-v1",
    ) == "failed"
    assert await backend.get_checkpoint_assessment_status(
        checkpoint_id=cp5.checkpoint_id, assessor="eisv-sync-v1",
    ) == "failed"

    # 4. Grok P1 #2: commit_checkpoint_assessment atomically commits durable pause +
    # total_updates alongside core.agent_state + delivery='completed' (and writes 0
    # mutations to core.agents/core.identities when fenced)!
    pause_token = "2027-01-02T11:30:00+00:00"
    fenced_pause = await backend.commit_checkpoint_assessment(
        checkpoint_id=cp6.checkpoint_id,
        assessor="eisv-sync-v1",
        claim_token=str(uuid.uuid4()),  # wrong token -> fenced!
        expected_generation=c6.attempt_generation,
        state_row={
            "identity_id": identity_id,
            "entropy": 0.9,
            "integrity": 0.2,
            "void": 0.5,
            "regime": "DIVERGENCE",
            "coherence": 0.3,
            "state_json": {"E": 0.2, "verdict": "high-risk", "action": "pause"},
            "risk_score": 0.95,
            "epistemic_class": "agent_report",
        },
        pause_effect={
            "agent_id": agent,
            "pause_token": pause_token,
            "lifecycle_event": {"event": "paused", "timestamp": pause_token, "reason": "fenced test"},
        },
        update_count_effect={"agent_id": agent, "extra_metadata": {"recent_decisions": ["pause"]}},
    )
    assert fenced_pause["fenced"] is True
    async with backend.acquire() as conn:
        assert await conn.fetchval("SELECT status FROM core.agents WHERE id = $1", agent) == "active"

    committed_pause = await backend.commit_checkpoint_assessment(
        checkpoint_id=cp6.checkpoint_id,
        assessor="eisv-sync-v1",
        claim_token=c6.claim_token,
        expected_generation=c6.attempt_generation,
        state_row={
            "identity_id": identity_id,
            "entropy": 0.9,
            "integrity": 0.2,
            "void": 0.5,
            "regime": "DIVERGENCE",
            "coherence": 0.3,
            "state_json": {
                "E": 0.2,
                "verdict": "high-risk",
                "action": "pause",
                "eisv_telemetry": {
                    "enforcement": {"applied": False, "effect": "none"},
                },
            },
            "risk_score": 0.95,
            "epistemic_class": "agent_report",
        },
        pause_effect={
            "agent_id": agent,
            "pause_token": pause_token,
            "lifecycle_event": {
                "event": "paused",
                "timestamp": pause_token,
                "reason": "atomic enforce pause",
                "actuation_id": "act-pg-pause-1",
            },
        },
        update_count_effect={"agent_id": agent, "extra_metadata": {"recent_decisions": ["pause"]}},
    )
    assert committed_pause["committed"] is True
    assert committed_pause["fenced"] is False
    assert committed_pause["pause_result"]["applied"] is True
    assert committed_pause["total_updates"] == 1
    async with backend.acquire() as conn:
        assert await conn.fetchval("SELECT status FROM core.agents WHERE id = $1", agent) == "paused"
        assert await conn.fetchval("SELECT status FROM core.identities WHERE agent_id = $1", agent) == "paused"
        assert await conn.fetchval(
            "SELECT (metadata->>'total_updates')::int FROM core.identities WHERE agent_id = $1", agent,
        ) == 1
        assert await conn.fetchval(
            "SELECT metadata->>'paused_at' FROM core.identities WHERE agent_id = $1", agent,
        ) == pause_token
        # Codex Round-3 P2 #4: persisted eisv_telemetry.enforcement truthfully reports applied=True!
        persisted_enf = await conn.fetchval(
            "SELECT state_json->'eisv_telemetry'->'enforcement' FROM core.agent_state WHERE checkpoint_id = $1",
            uuid.UUID(cp6.checkpoint_id),
        )
        import json as _json
        if isinstance(persisted_enf, str):
            persisted_enf = _json.loads(persisted_enf)
        assert persisted_enf["applied"] is True
        assert persisted_enf["durable"] is True
        assert persisted_enf["actor"] == "agent_loop_detection"
        assert persisted_enf["actuation_id"] == "act-pg-pause-1"

    # 5. Grok Round-3 P1 #1: An expired KEYED predecessor (retry_safe=TRUE) with NO
    # committed core.agent_state MUST NOT be retired to 'failed' by a later checkpoint —
    # seq=2 stays blocked (CHECKPOINT_PREDECESSOR_PENDING) and keyed retry of seq=1 still reclaims!
    agent2, identity_id_2 = pg_identities[1]
    k_cp1 = await backend.accept_checkpoint(
        agent_id=agent2,
        identity_id=identity_id_2,
        idempotency_key="k-keyed-stall-1",
        request_payload=b'{"step":"keyed-stalled"}',
        report_excerpt="keyed stalled",
        provenance=prov,
        attempt_id=str(uuid.uuid4()),
    )
    assert k_cp1.retry_safe is True
    kc1 = await backend.claim_checkpoint_assessment(
        checkpoint_id=k_cp1.checkpoint_id, assessor="eisv-sync-v1", lease_seconds=90.0,
    )
    assert kc1.claimed is True
    async with backend.acquire() as conn:
        await conn.execute(
            "UPDATE assessment.checkpoint_deliveries "
            "SET lease_expires_at = clock_timestamp() - interval '15 seconds' "
            "WHERE checkpoint_id = $1 AND assessor = 'eisv-sync-v1'",
            uuid.UUID(k_cp1.checkpoint_id),
        )
    k_cp2 = await backend.accept_checkpoint(
        agent_id=agent2,
        identity_id=identity_id_2,
        idempotency_key="k-keyed-after-1",
        request_payload=b'{"step":"keyed-seq2"}',
        report_excerpt="keyed seq2",
        provenance=prov,
        attempt_id=str(uuid.uuid4()),
    )
    kc2_blocked = await backend.claim_checkpoint_assessment(
        checkpoint_id=k_cp2.checkpoint_id, assessor="eisv-sync-v1", lease_seconds=90.0,
    )
    assert kc2_blocked.claimed is False
    assert kc2_blocked.blocked_by_predecessor_seq == k_cp1.seq
    assert await backend.get_checkpoint_assessment_status(
        checkpoint_id=k_cp1.checkpoint_id, assessor="eisv-sync-v1",
    ) == "started"
    # Keyed retry of k_cp1 still reclaims cleanly with attempt_generation=2!
    kc1_reclaim = await backend.claim_checkpoint_assessment(
        checkpoint_id=k_cp1.checkpoint_id, assessor="eisv-sync-v1", allow_reclaim=True, lease_seconds=90.0,
    )
    assert kc1_reclaim.claimed is True
    assert kc1_reclaim.reclaimed is True
    assert kc1_reclaim.attempt_generation == 2


@pytest.mark.asyncio
async def test_postgres_pre095_legacy_delivery_never_reclaims_and_retires_after_90s(pg_identities):
    """Codex Round-4 P1 #1 + Grok Round-4 P1 #1/#2 live Postgres upgrade drill:
    1. Migration 095 sets core.checkpoints.retry_safe DEFAULT FALSE for pre-095 rows.
    2. A pre-095 'started' delivery (retry_safe=FALSE, lease_expires_at IS NULL, old started_at)
       reports lease_expired=False and is NEVER reclaimed on keyed retry (preventing double-step
       when pre-095 core.agent_state has NULL checkpoint_id).
    3. A later checkpoint cleanly retires that expired pre-095 delivery to 'failed' so upgrades
       never permanently brick an identity.
    """
    backend = _PGBackend()
    agent, identity_id = pg_identities[0]
    prov = CheckpointProvenance(identity_tier="strong", proof_origin="caller_asserted")

    # 1) Verify schema column default for core.checkpoints.retry_safe is FALSE.
    async with backend.acquire() as conn:
        col_default = await conn.fetchval(
            """
            SELECT column_default
            FROM information_schema.columns
            WHERE table_schema = 'core'
              AND table_name = 'checkpoints'
              AND column_name = 'retry_safe'
            """,
        )
    assert col_default is not None and "false" in col_default.lower()

    # 2) Simulate a pre-095 in-flight keyed checkpoint: delivery status='started'
    #    with lease_expires_at=NULL and started_at 120s ago (core.checkpoints rows
    #    are immutable via trigger; pre-095 rows get retry_safe=FALSE via the
    #    DEFAULT FALSE verified above and NULL lease_expires_at via no-backfill).
    legacy_cp = await backend.accept_checkpoint(
        agent_id=agent,
        identity_id=identity_id,
        idempotency_key="k-pre095-legacy",
        request_payload=b'{"step":"pre-095-inflight"}',
        report_excerpt="pre-095 inflight",
        provenance=prov,
        attempt_id=str(uuid.uuid4()),
    )
    claim1 = await backend.claim_checkpoint_assessment(
        checkpoint_id=legacy_cp.checkpoint_id, assessor="eisv-sync-v1", lease_seconds=90.0,
    )
    assert claim1.claimed is True
    async with backend.acquire() as conn:
        await conn.execute(
            "UPDATE assessment.checkpoint_deliveries "
            "SET lease_expires_at = NULL, started_at = clock_timestamp() - interval '120 seconds' "
            "WHERE checkpoint_id = $1 AND assessor = 'eisv-sync-v1'",
            uuid.UUID(legacy_cp.checkpoint_id),
        )

    # Keyed retry MUST NOT see lease_expired=True or reclaim (protects unlinked pre-095 agent_state):
    delivery_info = await backend.get_checkpoint_delivery(
        checkpoint_id=legacy_cp.checkpoint_id, assessor="eisv-sync-v1",
    )
    assert delivery_info is not None
    assert delivery_info["status"] == "started"
    assert delivery_info["lease_expires_at"] is None
    assert delivery_info["lease_expired"] is False

    reclaim_attempt = await backend.claim_checkpoint_assessment(
        checkpoint_id=legacy_cp.checkpoint_id, assessor="eisv-sync-v1", allow_reclaim=True,
    )
    assert reclaim_attempt.claimed is False
    assert reclaim_attempt.status == "started"

    # 3) A later checkpoint claims cleanly and retires the expired pre-095 delivery to 'failed':
    next_cp = await backend.accept_checkpoint(
        agent_id=agent,
        identity_id=identity_id,
        idempotency_key="k-post095-after-legacy",
        request_payload=b'{"step":"post-095-next"}',
        report_excerpt="post-095 next",
        provenance=prov,
        attempt_id=str(uuid.uuid4()),
    )
    next_claim = await backend.claim_checkpoint_assessment(
        checkpoint_id=next_cp.checkpoint_id, assessor="eisv-sync-v1", lease_seconds=90.0,
    )
    assert next_claim.claimed is True
    assert next_claim.blocked_by_predecessor_seq is None
    assert await backend.get_checkpoint_assessment_status(
        checkpoint_id=legacy_cp.checkpoint_id, assessor="eisv-sync-v1",
    ) == "failed"

    # 4) Codex Round-5 P1: accept_checkpoint(..., initial_assessor="eisv-sync-v1") atomically
    #    seeds a 'pending' delivery in the same transaction (blocking seq+1 even if process dies
    #    before claim_checkpoint_assessment), while initial_assessor=None creates zero delivery rows.
    agent2, identity_id_2 = pg_identities[1]
    no_assessor_cp = await backend.accept_checkpoint(
        agent_id=agent2,
        identity_id=identity_id_2,
        idempotency_key="k-no-assessor-0",
        request_payload=b'{"step":"no-assessor"}',
        report_excerpt="no assessor",
        provenance=prov,
        attempt_id=str(uuid.uuid4()),
    )
    assert await backend.get_checkpoint_delivery(
        checkpoint_id=no_assessor_cp.checkpoint_id, assessor="eisv-sync-v1",
    ) is None

    seeded_cp = await backend.accept_checkpoint(
        agent_id=agent2,
        identity_id=identity_id_2,
        idempotency_key="k-atomic-pending-1",
        request_payload=b'{"step":"atomic-pending-1"}',
        report_excerpt="atomic pending 1",
        provenance=prov,
        attempt_id=str(uuid.uuid4()),
        initial_assessor="eisv-sync-v1",
    )
    seeded_delivery = await backend.get_checkpoint_delivery(
        checkpoint_id=seeded_cp.checkpoint_id, assessor="eisv-sync-v1",
    )
    assert seeded_delivery is not None and seeded_delivery["status"] == "pending"

    later_cp = await backend.accept_checkpoint(
        agent_id=agent2,
        identity_id=identity_id_2,
        idempotency_key="k-atomic-pending-2",
        request_payload=b'{"step":"atomic-pending-2"}',
        report_excerpt="atomic pending 2",
        provenance=prov,
        attempt_id=str(uuid.uuid4()),
        initial_assessor="eisv-sync-v1",
    )
    blocked_later = await backend.claim_checkpoint_assessment(
        checkpoint_id=later_cp.checkpoint_id, assessor="eisv-sync-v1", lease_seconds=90.0,
    )
    assert blocked_later.claimed is False
    assert blocked_later.blocked_by_predecessor_seq == seeded_cp.seq

