"""Stage 2 PR 2 unit & workflow tests: P3 idempotent reclaim, commit-before-monitor-mutation, and §7.4 result lookup."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

from mcp.types import TextContent
import pytest

from governance_core.ethical_drift import peek_agent_baseline
from src import agent_lifecycle, agent_loop_detection as ald, agent_monitor_state
from src import monitor_prediction as mp
from src.checkpoints import (
    CheckpointAssessmentClaim,
    CheckpointConflict,
    CheckpointReceipt,
    checkpoint_digests,
)
from src.db.base import AgentStateRecord
from src.governance_monitor import UNITARESMonitor
from src.interface_contract import LIFECYCLE_SUCCESS_REQUIRED_FIELDS
from src.mcp_handlers.middleware.envelope_step import apply_experience_envelope
from src.mcp_handlers.schemas.core import ProcessAgentUpdateParams
from src.mcp_handlers.updates.context import UpdateContext
from src.services.update_workflow_service import run_process_update_workflow
from tests.helpers import make_agent_meta, make_mock_server, parse_result


class _DummyLock:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _P3InMemoryDB:
    """In-memory simulation of P3 Postgres tables (checkpoints, deliveries, agent_state, tactical_predictions)."""

    def __init__(self, *, identity_id: int = 77):
        self.identity_id = identity_id
        self.now = datetime(2027, 1, 2, 12, 0, tzinfo=timezone.utc)
        self.bindings: dict[tuple[int, str], tuple[str, CheckpointReceipt]] = {}
        self.checkpoints: list[CheckpointReceipt] = []
        self.deliveries: dict[tuple[str, str], dict] = {}
        self.agent_states: dict[str, AgentStateRecord] = {}  # keyed by checkpoint_id
        self.all_states: list[AgentStateRecord] = []
        self.predictions: list[dict] = []
        self.outcome_events: list[dict] = []
        self._next_state_id = 100

        # Fault-injection hooks
        self.record_state_hook = None
        self.finish_hook = None

    def advance_clock(self, seconds: float) -> None:
        self.now = self.now + timedelta(seconds=seconds)

    async def get_identity(self, agent_id: str):
        return SimpleNamespace(identity_id=self.identity_id, agent_id=agent_id, metadata={})

    async def load_agent_baseline(self, agent_id: str):
        return None

    async def save_agent_baseline(self, baseline: dict):
        return None

    async def update_identity_metadata(self, agent_id: str, metadata: dict, merge: bool = True):
        return True

    async def increment_update_count(self, agent_id: str, extra_metadata=None):
        return len(self.all_states)

    async def record_outcome_event(self, **kwargs):
        oid = f"outcome-{len(self.outcome_events) + 1}"
        self.outcome_events.append(dict(kwargs))
        return oid

    async def accept_checkpoint(
        self, *, agent_id, identity_id, idempotency_key, request_payload, attempt_id,
        initial_assessor=None, **_kw,
    ):
        key = idempotency_key or str(uuid4())
        key_digest, digest = checkpoint_digests(b"s" * 32, key, request_payload)
        binding = (identity_id, key_digest)
        if binding in self.bindings:
            prior_digest, receipt = self.bindings[binding]
            if digest != prior_digest:
                raise CheckpointConflict(receipt.checkpoint_id)
            return replace(receipt, replayed=True)
        receipt = CheckpointReceipt(
            checkpoint_id=str(uuid4()),
            identity_id=identity_id,
            seq=len(self.checkpoints) + 1,
            prev_checkpoint_id=self.checkpoints[-1].checkpoint_id if self.checkpoints else None,
            recorded_at=self.now,
            accepted_attempt_id=attempt_id,
            replayed=False,
            retry_safe=idempotency_key is not None,
        )
        self.bindings[binding] = (digest, receipt)
        self.checkpoints.append(receipt)
        if initial_assessor is not None:
            self.deliveries.setdefault(
                (receipt.checkpoint_id, initial_assessor),
                {
                    "status": "pending",
                    "claim_token": None,
                    "started_at": None,
                    "finished_at": None,
                    "attempt_generation": 1,
                    "lease_expires_at": None,
                },
            )
        return receipt

    async def lookup_checkpoint(self, *, agent_id, identity_id, idempotency_key, request_payload):
        key_digest, digest = checkpoint_digests(b"s" * 32, idempotency_key, request_payload)
        if (identity_id, key_digest) not in self.bindings:
            return None
        prior_digest, receipt = self.bindings[(identity_id, key_digest)]
        if digest != prior_digest:
            raise CheckpointConflict(receipt.checkpoint_id)
        return replace(receipt, replayed=True)

    async def get_checkpoint_assessment_status(self, *, checkpoint_id, assessor):
        row = self.deliveries.get((checkpoint_id, assessor))
        return None if row is None else row["status"]

    async def get_checkpoint_delivery(self, *, checkpoint_id, assessor, lease_seconds=90.0):
        row = self.deliveries.get((checkpoint_id, assessor))
        if row is None:
            return None
        lease_exp = row["lease_expires_at"]
        expired = row["status"] == "started" and (
            lease_exp is not None and lease_exp < self.now
        )
        return {
            "checkpoint_id": checkpoint_id,
            "assessor": assessor,
            "status": row["status"],
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "attempt_generation": row["attempt_generation"],
            "lease_expires_at": lease_exp,
            "lease_expired": expired,
        }

    def _predecessor_seq(self, checkpoint_id: str, assessor: str) -> int | None:
        target = next((cp for cp in self.checkpoints if cp.checkpoint_id == checkpoint_id), None)
        if target is None:
            return None
        unresolved = [
            cp.seq
            for cp in self.checkpoints
            if cp.identity_id == target.identity_id
            and cp.seq < target.seq
            and (self.deliveries.get((cp.checkpoint_id, assessor)) or {}).get("status") in ("pending", "started")
        ]
        return min(unresolved) if unresolved else None

    async def claim_checkpoint_assessment(
        self, *, checkpoint_id, assessor, lease_seconds=90.0, allow_reclaim=False,
    ) -> CheckpointAssessmentClaim:
        key = (checkpoint_id, assessor)
        row = self.deliveries.setdefault(
            key,
            {
                "status": "pending",
                "claim_token": None,
                "started_at": None,
                "finished_at": None,
                "attempt_generation": 1,
                "lease_expires_at": None,
            },
        )
        lease_exp = row["lease_expires_at"]
        lease_expired = row["status"] == "started" and (
            lease_exp is not None and lease_exp < self.now
        )
        can_pending = row["status"] == "pending"
        can_reclaim = bool(allow_reclaim) and row["status"] == "started" and lease_expired
        if can_pending or can_reclaim:
            pred_seq = self._predecessor_seq(checkpoint_id, assessor)
            if pred_seq is not None:
                return CheckpointAssessmentClaim(
                    checkpoint_id, assessor, row["status"], None, False,
                    attempt_generation=row["attempt_generation"],
                    lease_expires_at=lease_exp,
                    blocked_by_predecessor_seq=pred_seq,
                )
        if can_pending:
            existing = self.agent_states.get(checkpoint_id)
            token = str(uuid4())
            row.update(
                status="started",
                claim_token=token,
                started_at=self.now,
                finished_at=None,
                attempt_generation=1,
                lease_expires_at=self.now + timedelta(seconds=lease_seconds),
            )
            return CheckpointAssessmentClaim(
                checkpoint_id, assessor, "started", token, True,
                attempt_generation=1,
                lease_expires_at=row["lease_expires_at"],
                reclaimed=False,
                existing_state_id=existing.state_id if existing else None,
            )
        if can_reclaim:
            existing = self.agent_states.get(checkpoint_id)
            token = str(uuid4())
            row.update(
                status="started",
                claim_token=token,
                started_at=self.now,
                finished_at=None,
                attempt_generation=row["attempt_generation"] + 1,
                lease_expires_at=self.now + timedelta(seconds=lease_seconds),
            )
            return CheckpointAssessmentClaim(
                checkpoint_id, assessor, "started", token, True,
                attempt_generation=row["attempt_generation"],
                lease_expires_at=row["lease_expires_at"],
                reclaimed=True,
                existing_state_id=existing.state_id if existing else None,
            )
        return CheckpointAssessmentClaim(
            checkpoint_id, assessor, row["status"], None, False,
            attempt_generation=row["attempt_generation"],
            lease_expires_at=lease_exp,
        )

    async def finish_checkpoint_assessment(
        self, *, checkpoint_id, assessor, claim_token, status, expected_generation=None,
    ) -> bool:
        if self.finish_hook is not None:
            hook_res = await self.finish_hook(
                checkpoint_id=checkpoint_id,
                assessor=assessor,
                claim_token=claim_token,
                status=status,
                expected_generation=expected_generation,
            )
            if hook_res is not None:
                return hook_res
        row = self.deliveries.get((checkpoint_id, assessor))
        if row is None:
            return False
        gen_ok = expected_generation is None or row["attempt_generation"] == expected_generation
        if row["claim_token"] == claim_token and gen_ok and row["status"] == "started":
            row["status"] = status
            row["finished_at"] = self.now
            return True
        return row["claim_token"] == claim_token and gen_ok and row["status"] == status

    async def record_agent_state_from_storage(self, agent_id: str, **kwargs) -> int:
        if self.record_state_hook is not None:
            await self.record_state_hook(agent_id=agent_id, **kwargs)
        cp_id = kwargs.get("checkpoint_id")
        if cp_id and cp_id in self.agent_states:
            return self.agent_states[cp_id].state_id
        self._next_state_id += 1
        sj = {
            "E": float(kwargs["E"]),
            "health_status": kwargs.get("health_status", "healthy"),
            "risk_score": kwargs.get("risk_score"),
            "verdict": kwargs.get("verdict"),
            "action": kwargs.get("action"),
            "behavioral_eisv": kwargs.get("behavioral_eisv"),
            "eisv_instrument": kwargs.get("eisv_instrument"),
            "eisv_telemetry": kwargs.get("eisv_telemetry"),
            "ode_controller": kwargs.get("ode_controller"),
        }
        rec = AgentStateRecord(
            state_id=self._next_state_id,
            identity_id=self.identity_id,
            agent_id=agent_id,
            recorded_at=self.now,
            energy=float(kwargs["E"]),
            entropy=float(kwargs["S"]),
            integrity=float(kwargs["I"]),
            void=float(kwargs["V"]),
            regime=str(kwargs["regime"]),
            coherence=float(kwargs["coherence"]),
            epistemic_class=kwargs.get("epistemic_class"),
            state_json=sj,
        )
        self.all_states.append(rec)
        if cp_id:
            self.agent_states[cp_id] = rec
        return rec.state_id

    async def get_agent_state_by_checkpoint_id(self, *, identity_id: int, checkpoint_id: str, agent_id: str = ""):
        if identity_id != self.identity_id:
            return None
        return self.agent_states.get(checkpoint_id)

    async def get_agent_state_history(self, identity_id: int, limit: int = 50, exclude_synthetic: bool = False):
        if identity_id != self.identity_id:
            return []
        return list(reversed(self.all_states[-limit:]))

    async def record_tactical_prediction(
        self, *, prediction_id, agent_id, confidence, decision_action=None,
        checkpoint_id=None, prediction_role="advertised", evidence_row_index=None, **_kw,
    ) -> bool:
        if checkpoint_id and prediction_role == "advertised":
            if any(
                p["checkpoint_id"] == checkpoint_id and p["prediction_role"] == "advertised"
                for p in self.predictions
            ):
                return True
        self.predictions.append({
            "prediction_id": prediction_id,
            "agent_id": agent_id,
            "checkpoint_id": checkpoint_id,
            "prediction_role": prediction_role,
            "evidence_row_index": evidence_row_index,
            "confidence": float(confidence),
            "decision_action": decision_action,
        })
        return True

    async def get_checkpoint_advertised_prediction(self, *, agent_id: str, checkpoint_id: str):
        for p in self.predictions:
            if p["agent_id"] == agent_id and p["checkpoint_id"] == checkpoint_id and p["prediction_role"] == "advertised":
                return dict(p)
        return None


def _build_real_monitor_harness(
    monkeypatch: pytest.MonkeyPatch,
    db: _P3InMemoryDB,
    *,
    agent_id: str = "agent-p3-real-monitor",
    monitor: UNITARESMonitor | None = None,
):
    mon = monitor if monitor is not None else UNITARESMonitor(agent_id=agent_id, load_state=False)
    meta = make_agent_meta(status="active", total_updates=0, purpose="testing", active_session_key="sess-p3")
    meta.api_key = "test-api-key"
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

    monitors_dict = {agent_id: mon}
    metadata_dict = {agent_id: meta}
    server = make_mock_server(agent_metadata=metadata_dict, monitors=monitors_dict)
    server.lock_manager.acquire_agent_lock_async = MagicMock(return_value=_DummyLock())
    server.process_update_authenticated_async = ald.process_update_authenticated_async

    storage = SimpleNamespace(
        get_agent=AsyncMock(return_value=SimpleNamespace(api_key="test-api-key")),
        record_agent_state=AsyncMock(side_effect=db.record_agent_state_from_storage),
        create_agent=AsyncMock(),
        update_agent=AsyncMock(),
        get_db=lambda: db,
    )

    monkeypatch.setenv("UNITARES_POLICY_ACTUATION", "observe")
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
    monkeypatch.setattr("src.agent_storage.get_db", lambda: db)
    monkeypatch.setattr("src.db.get_db", lambda: db)
    monkeypatch.setattr("src.mcp_handlers.updates.phases.agent_storage", storage)
    monkeypatch.setattr("src.mcp_handlers.updates.post_update_helpers.agent_storage", storage)
    monkeypatch.setattr("src.mcp_handlers.context.get_context_agent_id", lambda: agent_id)
    monkeypatch.setattr("src.mcp_handlers.context.get_context_session_key", lambda: "sess-p3")
    monkeypatch.setattr("src.mcp_handlers.context.get_session_resolution_source", lambda: "client_session_id")
    monkeypatch.setattr("src.mcp_handlers.context.get_session_proof_origin", lambda: "caller_asserted")
    monkeypatch.setattr("src.mcp_handlers.context.get_trajectory_confidence", lambda: None)
    monkeypatch.setattr("src.mcp_handlers.identity.handlers.ensure_agent_persisted", AsyncMock(return_value=False))
    monkeypatch.setattr("src.agent_behavioral_baseline.ensure_baseline_loaded", AsyncMock(return_value=None))
    monkeypatch.setattr("src.agent_behavioral_baseline.compute_anomaly_entropy", lambda *_a, **_kw: 0.0)
    monkeypatch.setattr("src.agent_behavioral_baseline.schedule_baseline_save", lambda *_a: None)
    monkeypatch.setattr("src.agent_profile.save_profile_to_postgres", AsyncMock())
    monkeypatch.setattr(
        "src.services.model_observations.attach_model_observation",
        AsyncMock(side_effect=lambda result, **_: result),
    )
    monkeypatch.setattr(
        "src.knowledge_notices.attach_notices",
        AsyncMock(side_effect=lambda name, arguments, ctx, result: result),
    )
    return SimpleNamespace(
        agent_id=agent_id,
        server=server,
        monitors=monitors_dict,
        meta=meta,
        storage=storage,
        db=db,
    )


async def _submit(harness, *, key="p3-key-1", text="Implemented and verified the fix — task completed.", confidence=0.82, **extra):
    args = {
        "response_text": text,
        "complexity": 0.6,
        "confidence": confidence,
        "task_type": "implementation",
        "idempotency_key": key,
        "client_session_id": "sess-p3",
        **extra,
    }
    ctx = UpdateContext(arguments=args, mcp_server=harness.server)
    return parse_result(await run_process_update_workflow(ctx))


async def _envelope_sync_state(payload: dict, args: dict | None = None) -> dict:
    raw = [TextContent(type="text", text=json.dumps(payload))]
    served = await apply_experience_envelope(
        "process_agent_update",
        args or {"response_mode": "compact"},
        SimpleNamespace(original_name="sync_state"),
        raw,
    )
    return json.loads(served[0].text)


@pytest.mark.asyncio
async def test_clone_for_staged_update_handles_live_asyncio_task_and_isolates_registries():
    """Live asyncio.Task must not break deepcopy, and staged updates must isolate _AGENT_PREDICTIONS, drift baseline LRU, and DriftTelemetry."""
    agent_id = f"agent-clone-task-{uuid4().hex[:8]}"
    mp._AGENT_PREDICTIONS.pop(agent_id, None)
    mon = UNITARESMonitor(agent_id=agent_id, load_state=False)

    async def _noop():
        await asyncio.sleep(0)
        return False

    task = asyncio.create_task(_noop())
    mon._arbitrary_async_task = task
    try:
        assert peek_agent_baseline(agent_id) is None
        clone = mon.clone_for_staged_update()
        assert clone._staged_update is True
        assert clone._arbitrary_async_task is None
        assert mon._arbitrary_async_task is task

        before_updates = mon.state.update_count
        before_beh_updates = mon._behavioral_state.update_count
        clone.process_update(
            {"response_text": "staged work", "complexity": 0.5, "ethical_drift": [0.0, 0.0, 0.0]},
            confidence=0.8,
        )
        assert mon.state.update_count == before_updates
        assert mon._behavioral_state.update_count == before_beh_updates
        assert clone.state.update_count == before_updates + 1
        assert mp.get_agent_predictions(agent_id) is None
        # Process-wide drift baseline LRU must NOT have been populated pre-commit!
        assert peek_agent_baseline(agent_id) is None
        assert isinstance(clone._pending_drift_telemetry, dict)

        # Only publish_staged_update binds _AGENT_PREDICTIONS and promotes drift baseline.
        clone.publish_staged_update()
        assert clone._staged_update is False
        assert clone._pending_drift_telemetry is None
        assert mp.get_agent_predictions(agent_id) is clone._open_predictions
        assert peek_agent_baseline(agent_id) is not None
    finally:
        await task
        mp._AGENT_PREDICTIONS.pop(agent_id, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("fault_kind", ["timeout", "cancelled"])
async def test_drill_process_survived_timeout_keeps_monitor_unmutated_and_reclaims_once(
    monkeypatch: pytest.MonkeyPatch, fault_kind: str,
):
    """Drill 1: DB timeout/cancellation after ODE -> live monitor, drift LRU, and meta.health_status untouched -> lease expires -> reclaim applies ODE/EMA ONCE, stamps eisv_instrument, suppresses duplicate outcomes, and sync_state keeps the new verdict."""
    db = _P3InMemoryDB()
    agent_id = f"agent-timeout-{fault_kind}-{uuid4().hex[:6]}"
    harness = _build_real_monitor_harness(monkeypatch, db, agent_id=agent_id)
    orig_monitor = harness.monitors[agent_id]
    pre_ode = (
        orig_monitor.state.update_count,
        float(orig_monitor.state.E),
        float(orig_monitor.state.I),
        float(orig_monitor.state.S),
        float(orig_monitor.state.V),
        orig_monitor._behavioral_state.update_count,
    )

    async def _fail_once(**_kwargs):
        db.record_state_hook = None
        if fault_kind == "timeout":
            raise TimeoutError("simulated DB commit timeout after ODE")
        raise asyncio.CancelledError()

    db.record_state_hook = _fail_once

    if fault_kind == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            await _submit(harness, key="k-timeout-1")
    else:
        first = await _submit(harness, key="k-timeout-1")
        assert first["success"] is False
        assert first["error_code"] == "CHECKPOINT_ASSESSMENT_UNCONFIRMED"
        assert first["checkpoint"]["assessment"]["status"] == "started"

    # Live monitor, drift baseline LRU, and meta.health_status MUST remain untouched!
    live = harness.monitors[agent_id]
    assert live is orig_monitor
    assert (
        live.state.update_count,
        float(live.state.E),
        float(live.state.I),
        float(live.state.S),
        float(live.state.V),
        live._behavioral_state.update_count,
    ) == pre_ode
    assert peek_agent_baseline(agent_id) is None
    assert harness.meta.health_status == "unknown"
    assert len(db.all_states) == 0
    assert len(db.predictions) == 0
    assert len(db.outcome_events) == 0

    cp_id = db.checkpoints[0].checkpoint_id
    assert db.deliveries[(cp_id, "eisv-sync-v1")]["status"] == "started"
    assert db.deliveries[(cp_id, "eisv-sync-v1")]["attempt_generation"] == 1

    # Before lease expiry (< 90s): retry MUST NOT reclaim!
    db.advance_clock(30.0)
    early_retry = await _submit(harness, key="k-timeout-1")
    assert early_retry["checkpoint"]["idempotent_replay"] is True
    assert early_retry["checkpoint"]["assessment"]["status"] == "not_repeated"
    assert harness.monitors[agent_id].state.update_count == pre_ode[0]
    assert len(db.all_states) == 0

    # After lease expiry (> 90s): reclaim completes assessment cleanly ONCE!
    db.advance_clock(65.0)
    reclaimed = await _submit(harness, key="k-timeout-1")
    assert reclaimed["success"] is True
    assert reclaimed["checkpoint"]["checkpoint_id"] == cp_id
    assert reclaimed["checkpoint"]["assessment"]["status"] == "completed"
    assert db.deliveries[(cp_id, "eisv-sync-v1")]["status"] == "completed"
    assert db.deliveries[(cp_id, "eisv-sync-v1")]["attempt_generation"] == 2

    # Verify sync_state experience envelope preserves the newly computed verdict (not stripped as replay)!
    enveloped = await _envelope_sync_state(reclaimed, {"response_mode": "compact"})
    assert enveloped["success"] is True
    assert "action_summary" in enveloped
    assert enveloped["action_summary"]["action"] in ("proceed", "guide", "pause")
    assert enveloped["state_persistence"]["state_id"] == db.agent_states[cp_id].state_id

    # Verify eisv_instrument was stamped accurately on check-in #1!
    stamp = db.agent_states[cp_id].state_json["eisv_instrument"]
    assert isinstance(stamp, dict) and stamp["updates_since_change"] == 1

    # ODE/EMA applied EXACTLY ONCE, 1 core.agent_state row, 1 advertised prediction!
    after = harness.monitors[agent_id]
    assert after.state.update_count == pre_ode[0] + 1
    assert after._behavioral_state.update_count == pre_ode[5] + 1
    assert len(db.all_states) == 1
    assert len(db.agent_states) == 1
    assert len(db.predictions) == 1
    assert db.predictions[0]["checkpoint_id"] == cp_id
    assert db.predictions[0]["prediction_role"] == "advertised"
    # Because staged isolation ensured Attempt 1 emitted 0 post-update effects
    # prior to timing out before DB commit, the winning pre-commit reclaim runs
    # post-update effects (auto-outcome, baseline, etc.) EXACTLY ONCE!
    assert len(db.outcome_events) == 1

    # Control: a second normal check-in advances eisv_instrument to updates_since_change=2
    # and emits a second auto-outcome event.
    normal = await _submit(harness, key="k-normal-2")
    assert normal["success"] is True
    assert len(db.outcome_events) == 2
    cp2_id = normal["checkpoint"]["checkpoint_id"]
    assert db.agent_states[cp2_id].state_json["eisv_instrument"]["updates_since_change"] == 2


@pytest.mark.asyncio
async def test_drill_post_state_commit_crash_reconciles_without_restepping_ode_and_fences_first(
    monkeypatch: pytest.MonkeyPatch,
):
    """Drill 2: core.agent_state exists while delivery is 'started' -> reclaim fences FIRST, then reconciles without ODE/EMA re-step, preserves update_count > 50, and sync_state envelope satisfies LIFECYCLE_SUCCESS_REQUIRED_FIELDS."""
    db = _P3InMemoryDB()
    db._state_seq = 75
    agent_id = f"agent-post-commit-crash-{uuid4().hex[:6]}"
    mon = UNITARESMonitor(agent_id=agent_id, load_state=False)
    mon.state.update_count = 75  # Established monitor (> 50-row DB fetch cap)
    mon._last_committed_state_id = 75
    harness = _build_real_monitor_harness(monkeypatch, db, agent_id=agent_id, monitor=mon)

    # Attempt 1: core.agent_state commits, then process is killed before finish commits!
    async def _crash_on_finish(**_kwargs):
        db.finish_hook = None
        raise asyncio.CancelledError()

    db.finish_hook = _crash_on_finish
    with pytest.raises(asyncio.CancelledError):
        await _submit(harness, key="k-crash-1")

    cp_id = db.checkpoints[0].checkpoint_id
    assert len(db.all_states) == 1
    assert cp_id in db.agent_states
    assert len(db.predictions) == 1
    assert db.deliveries[(cp_id, "eisv-sync-v1")]["status"] == "started"
    assert harness.monitors[agent_id].state.update_count == 75

    # If a fenced attempt tries to reconcile, monitors[agent_id] MUST NOT be touched!
    db.advance_clock(95.0)

    async def _fence_reconcile(**kwargs):
        key = (kwargs["checkpoint_id"], kwargs["assessor"])
        db.deliveries[key]["attempt_generation"] += 1
        db.deliveries[key]["claim_token"] = str(uuid4())
        return None

    db.finish_hook = _fence_reconcile
    fenced = await _submit(harness, key="k-crash-1")
    assert fenced["success"] is False
    assert fenced["error_code"] == "CHECKPOINT_ASSESSMENT_FENCED"
    assert harness.monitors[agent_id] is mon
    assert harness.monitors[agent_id].state.update_count == 75

    # Now let the real reconcile succeed:
    db.finish_hook = None
    db.advance_clock(95.0)
    process_spy = MagicMock(wraps=UNITARESMonitor.process_update)
    monkeypatch.setattr(UNITARESMonitor, "process_update", process_spy)

    reconciled = await _submit(harness, key="k-crash-1")
    assert reconciled["success"] is True
    assert reconciled["reconciled"] is True
    assert reconciled["assessment_repeated"] is False
    assert reconciled["checkpoint"]["checkpoint_id"] == cp_id
    assert reconciled["checkpoint"]["assessment"]["status"] == "completed"
    assert reconciled["state_persistence"]["state_id"] == db.agent_states[cp_id].state_id
    assert reconciled["assessment_result"]["checkpoint_id"] == cp_id
    assert reconciled["assessment_result"]["prediction_id"] == db.predictions[0]["prediction_id"]
    assert "next_action" in reconciled

    # sync_state envelope passes reconciled through and satisfies LIFECYCLE_SUCCESS_REQUIRED_FIELDS!
    enveloped = await _envelope_sync_state(reconciled)
    assert set(LIFECYCLE_SUCCESS_REQUIRED_FIELDS) <= enveloped.keys()
    assert enveloped["reconciled"] is True
    assert enveloped["assessment_result"]["checkpoint_id"] == cp_id

    # Zero ODE/EMA re-steps, still 1 state row, 1 prediction row, 0 outcomes,
    # update_count incremented cleanly from 75 -> 76 (NOT rewound to 1/50!), and _AGENT_PREDICTIONS rebound!
    process_spy.assert_not_called()
    assert len(db.all_states) == 1
    assert len(db.predictions) == 1
    assert len(db.outcome_events) == 0
    assert harness.monitors[agent_id].state.update_count == 76
    assert mp.get_agent_predictions(agent_id) is harness.monitors[agent_id]._open_predictions


@pytest.mark.asyncio
async def test_drill_stale_attempt_generation_is_fenced_and_does_not_mutate_monitor(
    monkeypatch: pytest.MonkeyPatch,
):
    """Drill 3: stale attempt losing attempt_generation fence is rejected and never publishes its clone."""
    db = _P3InMemoryDB()
    agent_id = f"agent-fenced-{uuid4().hex[:6]}"
    harness = _build_real_monitor_harness(monkeypatch, db, agent_id=agent_id)
    orig_monitor = harness.monitors[agent_id]

    async def _supersede_before_finish(**kwargs):
        key = (kwargs["checkpoint_id"], kwargs["assessor"])
        db.deliveries[key]["attempt_generation"] = 2
        db.deliveries[key]["claim_token"] = str(uuid4())
        return None

    db.finish_hook = _supersede_before_finish
    fenced = await _submit(harness, key="k-fenced-1")

    assert fenced["success"] is False
    assert fenced["error_code"] == "CHECKPOINT_ASSESSMENT_FENCED"
    assert harness.monitors[agent_id] is orig_monitor
    assert harness.monitors[agent_id].state.update_count == 0
    assert peek_agent_baseline(agent_id) is None
    assert harness.meta.health_status == "unknown"


@pytest.mark.asyncio
async def test_staged_unconfirmed_state_or_finish_ack_loss_does_not_mark_completed_or_publish(
    monkeypatch: pytest.MonkeyPatch,
):
    """Commit-barrier B2/B5: state_id=None or finish ConnectionError with real staged monitor aborts cleanly without publishing or marking completed."""
    db = _P3InMemoryDB()
    agent_id = f"agent-unconfirmed-{uuid4().hex[:6]}"
    harness = _build_real_monitor_harness(monkeypatch, db, agent_id=agent_id)
    orig_monitor = harness.monitors[agent_id]

    # Case 1: record_agent_state returns None -> must NOT mark completed or publish!
    harness.storage.record_agent_state = AsyncMock(return_value=None)
    res_none = await _submit(harness, key="k-none")
    assert res_none["success"] is False
    assert res_none["error_code"] == "CHECKPOINT_ASSESSMENT_UNCONFIRMED"
    cp1 = db.checkpoints[0].checkpoint_id
    assert db.deliveries[(cp1, "eisv-sync-v1")]["status"] == "started"
    assert harness.monitors[agent_id] is orig_monitor
    assert orig_monitor._needs_db_reconcile is True
    assert len(db.predictions) == 0

    # Case 2: finish_checkpoint_assessment raises ConnectionError -> does NOT publish and marks _needs_db_reconcile!
    orig_monitor._needs_db_reconcile = False
    harness.storage.record_agent_state = AsyncMock(side_effect=db.record_agent_state_from_storage)

    async def _drop_finish_ack(**_kwargs):
        db.finish_hook = None
        raise ConnectionError("TCP dropped during finish")

    db.finish_hook = _drop_finish_ack
    db.advance_clock(95.0)
    res_ack_loss = await _submit(harness, key="k-none")
    assert res_ack_loss["success"] is False
    assert res_ack_loss["error_code"] == "CHECKPOINT_ASSESSMENT_UNCONFIRMED"
    assert harness.monitors[agent_id] is orig_monitor
    assert orig_monitor._needs_db_reconcile is True


@pytest.mark.asyncio
async def test_drill_predecessor_overtake_prevented_until_earlier_seq_completes(
    monkeypatch: pytest.MonkeyPatch,
):
    """Drill 4: seq=2 cannot overtake unresolved seq=1 ('started'), and completes via sync_state once seq=1 finishes."""
    db = _P3InMemoryDB()
    agent_id = f"agent-order-{uuid4().hex[:6]}"
    harness = _build_real_monitor_harness(monkeypatch, db, agent_id=agent_id)

    async def _timeout_seq1(**_kwargs):
        db.record_state_hook = None
        raise TimeoutError("seq1 stalled")

    db.record_state_hook = _timeout_seq1
    res1 = await _submit(harness, key="k-seq-1", text="First step.")
    assert res1["error_code"] == "CHECKPOINT_ASSESSMENT_UNCONFIRMED"
    cp1 = db.checkpoints[0].checkpoint_id
    assert db.deliveries[(cp1, "eisv-sync-v1")]["status"] == "started"

    # Submit seq=2 while seq=1 is unresolved -> refused with CHECKPOINT_PREDECESSOR_PENDING!
    res2 = await _submit(harness, key="k-seq-2", text="Second step.")
    assert res2["success"] is False
    assert res2["error_code"] == "CHECKPOINT_PREDECESSOR_PENDING"
    assert res2["checkpoint"]["seq"] == 2
    assert res2["checkpoint"]["assessment"]["status"] == "pending"
    cp2 = db.checkpoints[1].checkpoint_id
    assert db.deliveries[(cp2, "eisv-sync-v1")]["status"] == "pending"
    assert len(db.all_states) == 0
    assert harness.monitors[agent_id].state.update_count == 0

    # Expire seq=1 lease and reclaim seq=1 -> seq=1 completes!
    db.advance_clock(95.0)
    rec1 = await _submit(harness, key="k-seq-1", text="First step.")
    assert rec1["success"] is True
    assert db.deliveries[(cp1, "eisv-sync-v1")]["status"] == "completed"
    assert harness.monitors[agent_id].state.update_count == 1

    # Now retry seq=2 -> predecessor resolved, seq=2 transitions pending -> completed!
    rec2 = await _submit(harness, key="k-seq-2", text="Second step.")
    assert rec2["success"] is True
    assert rec2["checkpoint"]["checkpoint_id"] == cp2
    assert rec2["checkpoint"]["assessment"]["status"] == "completed"
    assert db.deliveries[(cp2, "eisv-sync-v1")]["status"] == "completed"
    assert harness.monitors[agent_id].state.update_count == 2
    assert len(db.all_states) == 2

    # sync_state envelope preserves seq=2's newly computed assessment!
    env2 = await _envelope_sync_state(rec2, {"response_mode": "compact"})
    assert env2["success"] is True
    assert "action_summary" in env2
    assert env2["checkpoint"]["checkpoint_id"] == cp2


@pytest.mark.asyncio
async def test_receipt_only_include_assessment_result_contract_and_all_states(
    monkeypatch: pytest.MonkeyPatch,
):
    """§7.4 opt-in include_assessment_result covers pending/started/completed/failed/not_claimed/not_requested/unavailable and preserves P1 default."""
    db = _P3InMemoryDB()
    agent_id = f"agent-s74-{uuid4().hex[:6]}"
    harness = _build_real_monitor_harness(monkeypatch, db, agent_id=agent_id)

    async def _timeout_first(**_kwargs):
        db.record_state_hook = None
        raise TimeoutError("still running")

    db.record_state_hook = _timeout_first
    await _submit(harness, key="k-s74", text="Checking §7.4 lookup.")
    cp_id = db.checkpoints[0].checkpoint_id

    # Default include_assessment_result=False omits assessment_result and uses the P3 atomic completion_means wording.
    default_lookup = await _submit(harness, key="k-s74", text="Checking §7.4 lookup.", receipt_only=True)
    assert default_lookup["success"] is True
    assert default_lookup["receipt_only"] is True
    assert default_lookup["checkpoint"]["assessment"]["status"] == "started"
    assert (
        default_lookup["checkpoint"]["assessment"]["completion_means"]
        == "state_and_delivery_committed; post_update_effects_best_effort"
    )
    assert "assessment_result" not in default_lookup

    # Opt-in include_assessment_result=True while 'started' returns pending + lease_expires_at without synthetic verdict!
    pending_lookup = await _submit(
        harness, key="k-s74", text="Checking §7.4 lookup.",
        receipt_only=True, include_assessment_result=True,
    )
    assert pending_lookup["success"] is True
    ar_pending = pending_lookup["assessment_result"]
    assert ar_pending["status"] == "pending"
    assert ar_pending["delivery_status"] == "started"
    assert ar_pending["checkpoint_id"] == cp_id
    assert isinstance(ar_pending.get("lease_expires_at"), str) and ar_pending["lease_expires_at"]
    assert "lease_expires_at" in ar_pending["hint"]
    for forbidden in ("verdict", "action", "risk_score", "E", "I", "S", "V", "prediction_id"):
        assert forbidden not in ar_pending

    # Pre-095 legacy started delivery (lease_expires_at=None) omits lease_expires_at and reclaim hint!
    saved_lease = db.deliveries[(cp_id, "eisv-sync-v1")]["lease_expires_at"]
    db.deliveries[(cp_id, "eisv-sync-v1")]["lease_expires_at"] = None
    legacy_started_lookup = await _submit(
        harness, key="k-s74", text="Checking §7.4 lookup.",
        receipt_only=True, include_assessment_result=True,
    )
    ar_legacy = legacy_started_lookup["assessment_result"]
    assert ar_legacy["status"] == "pending"
    assert ar_legacy["delivery_status"] == "started"
    assert "lease_expires_at" not in ar_legacy
    assert "lease_expires_at" not in ar_legacy["hint"]
    db.deliveries[(cp_id, "eisv-sync-v1")]["lease_expires_at"] = saved_lease

    # Unclaimed 'pending' delivery gives an immediate-claim hint (not a non-existent lease hint).
    db.deliveries[(cp_id, "eisv-sync-v1")]["status"] = "pending"
    unclaimed_pending_lookup = await _submit(
        harness, key="k-s74", text="Checking §7.4 lookup.",
        receipt_only=True, include_assessment_result=True,
    )
    ar_unclaimed = unclaimed_pending_lookup["assessment_result"]
    assert ar_unclaimed["status"] == "pending"
    assert ar_unclaimed["delivery_status"] == "pending"
    assert "now to claim" in ar_unclaimed["hint"]
    assert "lease_expires_at" not in ar_unclaimed["hint"]

    # Failed delivery -> truthful status + hint, no synthetic verdict.
    db.deliveries[(cp_id, "eisv-sync-v1")]["status"] = "failed"
    failed_lookup = await _submit(
        harness, key="k-s74", text="Checking §7.4 lookup.",
        receipt_only=True, include_assessment_result=True,
    )
    assert failed_lookup["assessment_result"]["status"] == "failed"
    assert "verdict" not in failed_lookup["assessment_result"]

    # Completed delivery WITHOUT linked core.agent_state (pre-P3 legacy row) -> unavailable, no synthetic verdict.
    db.deliveries[(cp_id, "eisv-sync-v1")]["status"] = "completed"
    unavail_lookup = await _submit(
        harness, key="k-s74", text="Checking §7.4 lookup.",
        receipt_only=True, include_assessment_result=True,
    )
    assert unavail_lookup["assessment_result"]["status"] == "unavailable"
    assert "verdict" not in unavail_lookup["assessment_result"]

    # Restore started, complete via lease-expired reclaim -> returns real persisted assessment_result!
    db.deliveries[(cp_id, "eisv-sync-v1")]["status"] = "started"
    db.advance_clock(95.0)
    completed = await _submit(harness, key="k-s74", text="Checking §7.4 lookup.")
    assert completed["success"] is True

    done_lookup = await _submit(
        harness, key="k-s74", text="Checking §7.4 lookup.",
        receipt_only=True, include_assessment_result=True,
    )
    ar = done_lookup["assessment_result"]
    assert ar["status"] == "completed"
    assert ar["checkpoint_id"] == cp_id
    assert ar["state_id"] == db.agent_states[cp_id].state_id
    assert ar["verdict"] in ("safe", "caution", "high-risk")
    assert isinstance(ar["action"], str) and ar["action"]
    assert isinstance(ar["risk_score"], float)
    assert isinstance(ar["coherence"], float)
    for axis in ("E", "I", "S", "V"):
        assert isinstance(ar[axis], float)
    assert ar["prediction_id"] == db.predictions[0]["prediction_id"]
    assert isinstance(ar["recorded_at"], str)

    # sync_state experience envelope passes the entire payload (including assessment_result) through whole!
    enveloped = await _envelope_sync_state(
        done_lookup, {"receipt_only": True, "include_assessment_result": True},
    )
    assert enveloped["tool"] == "sync_state"
    assert enveloped["assessment_result"] == ar

    # No-assessor server: not_requested status, no synthetic verdict.
    monkeypatch.setenv("UNITARES_CHECKIN_ASSESSOR", "none")
    db.deliveries.pop((cp_id, "eisv-sync-v1"), None)
    none_lookup = await _submit(
        harness, key="k-s74", text="Checking §7.4 lookup.",
        receipt_only=True, include_assessment_result=True,
    )
    assert none_lookup["assessment_result"]["status"] == "not_requested"
    assert "verdict" not in none_lookup["assessment_result"]


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_value", ["true", 1, 0, "false", [True]])
async def test_include_assessment_result_rejects_non_boolean_values(
    monkeypatch: pytest.MonkeyPatch, bad_value,
):
    db = _P3InMemoryDB()
    harness = _build_real_monitor_harness(monkeypatch, db, agent_id=f"agent-s74-bad-{uuid4().hex[:6]}")
    res = await _submit(
        harness, key="k-bad", receipt_only=True, include_assessment_result=bad_value,
    )
    assert res["success"] is False
    assert res["error_code"] == "INVALID_PARAM"
    assert db.checkpoints == []


def test_include_assessment_result_is_declared_boolean_parameter():
    assert ProcessAgentUpdateParams().include_assessment_result is False
    assert ProcessAgentUpdateParams(receipt_only=True, include_assessment_result=True).include_assessment_result is True


@pytest.mark.asyncio
async def test_codex_p1_completed_atomic_commit_heals_stale_monitor_on_replay_and_next_checkin(
    monkeypatch: pytest.MonkeyPatch,
):
    """Codex P1 #1: crash after atomic commit ('completed') before monitor publish/snapshot save heals on BOTH keyed replay and next cold-loaded check-in."""
    db = _P3InMemoryDB()
    agent_id = f"agent-completed-crash-{uuid4().hex[:6]}"
    harness = _build_real_monitor_harness(monkeypatch, db, agent_id=agent_id)

    # First check-in commits normally (update_count=1, state_id=101).
    first = await _submit(harness, key="k-c1", text="Check-in one.")
    assert first["success"] is True
    assert harness.monitors[agent_id].state.update_count == 1
    assert harness.monitors[agent_id]._last_committed_state_id == 101

    # Simulate check-in #2 committing core.agent_state (state_id=102) + delivery='completed'
    # atomically, followed by process crash BEFORE publishing monitors[agent_id]!
    pre_crash_mon = harness.monitors[agent_id].clone_for_staged_update()
    pre_crash_mon._staged_update = False
    second = await _submit(harness, key="k-c2", text="Check-in two.")
    assert second["success"] is True
    cp2_id = second["checkpoint"]["checkpoint_id"]
    assert db.deliveries[(cp2_id, "eisv-sync-v1")]["status"] == "completed"
    assert harness.monitors[agent_id].state.update_count == 2

    # Roll memory back to pre-crash stale snapshot (update_count=1, _last_committed_state_id=101):
    harness.monitors[agent_id] = pre_crash_mon
    assert harness.monitors[agent_id].state.update_count == 1

    # Path A: keyed replay of completed cp2 heals the unpublished monitor from DB without re-stepping!
    process_spy = MagicMock(wraps=UNITARESMonitor.process_update)
    monkeypatch.setattr(UNITARESMonitor, "process_update", process_spy)
    replay = await _submit(harness, key="k-c2", text="Check-in two.")
    assert replay["checkpoint"]["idempotent_replay"] is True
    process_spy.assert_not_called()
    assert harness.monitors[agent_id].state.update_count == 2
    assert harness.monitors[agent_id]._last_committed_state_id == 102
    assert harness.monitors[agent_id]._last_committed_checkpoint_id == cp2_id

    # Path B: REAL cold reload via get_or_create_monitor with resolved_risk &
    # resolved_verdict populated (so _needs_hydration is False, _needs_startup_db_sync is True!)
    # catches monitor up from DB (1 -> 2) BEFORE stepping check-in #3 (2 -> 3)!
    from src import agent_lifecycle as _agent_lifecycle
    from src.agent_monitor_state import monitors as _live_monitors

    stale_disk_state = pre_crash_mon.state
    pre_crash_mon._last_resolved_risk = 0.15
    pre_crash_mon._last_resolved_verdict = "safe"

    def _fake_load_state(_aid):
        return stale_disk_state

    def _fake_init_monitor(aid):
        m = pre_crash_mon.clone_for_staged_update()
        m._staged_update = False
        m._last_resolved_risk = 0.15
        m._last_resolved_verdict = "safe"
        return m

    monkeypatch.undo()
    _live_monitors.pop(agent_id, None)
    monkeypatch.setattr("src.agent_lifecycle.UNITARESMonitor", _fake_init_monitor)
    monkeypatch.setattr("src.agent_lifecycle.load_monitor_state", _fake_load_state)
    monkeypatch.setattr("src.agent_lifecycle.get_or_create_metadata", lambda _aid: harness.meta)
    harness.meta.total_updates = 1
    reloaded = _agent_lifecycle.get_or_create_monitor(agent_id)
    assert reloaded._needs_hydration is False
    assert reloaded._needs_startup_db_sync is True
    _live_monitors.pop(agent_id, None)
    monkeypatch.undo()
    harness = _build_real_monitor_harness(monkeypatch, db, agent_id=agent_id, monitor=reloaded)
    third = await _submit(harness, key="k-c3", text="Check-in three.")
    assert third["success"] is True
    assert harness.monitors[agent_id].state.update_count == 3
    assert harness.monitors[agent_id]._last_committed_state_id == 103
    assert harness.monitors[agent_id]._needs_startup_db_sync is False


@pytest.mark.asyncio
async def test_codex_p1_failed_reconcile_preserves_flag_and_blocks_stale_assessment(
    monkeypatch: pytest.MonkeyPatch,
):
    """Codex P1 #2: when _needs_db_reconcile=True and DB read fails inside the full workflow, delivery stays 'started' (NOT 'failed'), _needs_db_reconcile stays True, and same-key retry reclaims cleanly once DB recovers."""
    db = _P3InMemoryDB()
    agent_id = f"agent-reconcile-fail-{uuid4().hex[:6]}"
    mon = UNITARESMonitor(agent_id=agent_id, load_state=False)
    mon.state.update_count = 5
    mon._needs_db_reconcile = True
    harness = _build_real_monitor_harness(monkeypatch, db, agent_id=agent_id, monitor=mon)

    # DB read fails during reconciliation -> must NOT wrap into generic Exception / 'failed'!
    from src import agent_monitor_state as _ams

    real_reconcile = _ams.reconcile_monitor_from_db
    fail_reconcile = AsyncMock(return_value=False)
    monkeypatch.setattr(_ams, "reconcile_monitor_from_db", fail_reconcile)
    res = await _submit(harness, key="k-rec-fail", text="Must wait for DB reconcile.")
    assert res["success"] is False
    assert res["error_code"] == "CHECKPOINT_ASSESSMENT_UNCONFIRMED"
    cp_id = db.checkpoints[0].checkpoint_id
    assert db.deliveries[(cp_id, "eisv-sync-v1")]["status"] == "started"
    assert mon._needs_db_reconcile is True
    assert mon.state.update_count == 5

    # Once DB recovers and lease expires, REAL reconcile_monitor_from_db runs
    # (no mock!), heals the monitor from a real committed DB row (state_id=501,
    # distinct controller eta1=0.37 / C1=1.15 / pi_integral=-0.22), and THEN
    # steps the recovered check-in cleanly!
    db.all_states.append(AgentStateRecord(
        state_id=501,
        identity_id=db.identity_id,
        agent_id=agent_id,
        recorded_at=datetime.now(timezone.utc),
        energy=0.63,
        integrity=0.77,
        entropy=0.26,
        void=-0.05,
        regime="EXPLORATION",
        coherence=0.51,
        epistemic_class="agent_report",
        state_json={
            "E": 0.63,
            "verdict": "safe",
            "action": "proceed",
            "risk_score": 0.14,
            "ode_controller": {
                "eta1": 0.37,
                "C1": 1.15,
                "pi_integral": -0.22,
                "governor": {
                    "tau": 0.51,
                    "beta": 0.83,
                    "delta": 0.31,
                    "error_integral_tau": 0.19,
                    "error_integral_beta": -0.07,
                    "phase": "consolidation",
                },
            },
            "eisv_telemetry": {
                "measurement": {
                    "ode": {"source": "ode_diagnostic", "values": {"E": 0.63, "I": 0.77, "S": 0.26, "V": -0.05}},
                },
            },
        },
    ))
    mon._last_committed_state_id = 500

    async def _run_real_reconcile(aid, **kw):
        kw.setdefault("monitors_dict", harness.monitors)
        return await real_reconcile(aid, **kw)

    reconcile_spy = AsyncMock(side_effect=_run_real_reconcile)
    monkeypatch.setattr(_ams, "reconcile_monitor_from_db", reconcile_spy)
    db.advance_clock(95.0)
    recovered = await _submit(harness, key="k-rec-fail", text="Must wait for DB reconcile.")
    assert recovered["success"] is True
    assert db.deliveries[(cp_id, "eisv-sync-v1")]["status"] == "completed"
    assert reconcile_spy.await_count >= 1
    # Monitor advanced from 5 -> 6 (reconciled DB row #501) -> 7 (newly committed check-in)!
    assert harness.monitors[agent_id].state.update_count == 7
    assert harness.monitors[agent_id].state.unitaires_theta.C1 == pytest.approx(1.15)
    assert harness.monitors[agent_id]._needs_db_reconcile is False


@pytest.mark.asyncio
async def test_codex_p2_rolled_back_commit_does_not_invent_update_count(
    monkeypatch: pytest.MonkeyPatch,
):
    """Codex P2 #3: rolled-back commit on an established monitor (update_count=75) keeps count at 75 on reconcile; retry advances to 76 (not 77)."""
    from src.agent_monitor_state import reconcile_monitor_from_db

    db = _P3InMemoryDB()
    agent_id = f"agent-rollback-75-{uuid4().hex[:6]}"
    # Existing DB history up through state_id=750 (no new row committed for update #76):
    existing_rec = AgentStateRecord(
        state_id=750,
        identity_id=db.identity_id,
        agent_id=agent_id,
        recorded_at=datetime.now(timezone.utc),
        energy=0.72,
        entropy=0.18,
        integrity=0.84,
        void=-0.02,
        regime="EXPLORATION",
        coherence=0.51,
        epistemic_class="agent_report",
        state_json={"E": 0.72, "verdict": "safe", "action": "proceed", "risk_score": 0.15},
    )
    db.all_states.append(existing_rec)

    mon = UNITARESMonitor(agent_id=agent_id, load_state=False)
    mon.state.update_count = 75
    mon._last_committed_state_id = 750
    mon._needs_db_reconcile = True
    monitors_dict = {agent_id: mon}

    monkeypatch.setattr("src.db.get_db", lambda: db)
    monkeypatch.setattr("src.agent_monitor_state.save_monitor_state_async", AsyncMock())

    ok = await reconcile_monitor_from_db(agent_id, monitors_dict=monitors_dict)
    assert ok is True
    assert monitors_dict[agent_id].state.update_count == 75
    assert monitors_dict[agent_id]._needs_db_reconcile is False


@pytest.mark.asyncio
async def test_grok_p1_reconcile_restores_canonical_measurement_ode_values_not_behavioral_primary(
    monkeypatch: pytest.MonkeyPatch,
):
    """Grok P1 #1: reconcile_monitor_from_db reads eisv_telemetry.measurement.ode.values rather than behavioral primary columns."""
    from src.agent_monitor_state import reconcile_monitor_from_db

    db = _P3InMemoryDB()
    agent_id = f"agent-ode-values-{uuid4().hex[:6]}"
    # Primary columns hold behavioral EISV (0.91, 0.92, 0.05, 0.01), while canonical
    # eisv_telemetry.measurement.ode.values holds distinct ODE axes (0.61, 0.73, 0.29, -0.08).
    from datetime import timedelta as _td
    recovered_at = datetime.now(timezone.utc) - _td(seconds=30)
    stale_at = (recovered_at - _td(seconds=120)).astimezone().replace(tzinfo=None)

    rec = AgentStateRecord(
        state_id=12,
        identity_id=db.identity_id,
        agent_id=agent_id,
        recorded_at=recovered_at,
        energy=0.91,
        integrity=0.92,
        entropy=0.05,
        void=0.01,
        regime="EXPLORATION",
        coherence=0.88,  # Grounded coherence (distinct from ODE control feedback 0.49!)
        epistemic_class="agent_report",
        state_json={
            "E": 0.91,
            "verdict": "safe",
            "action": "proceed",
            "risk_score": 0.09,  # Resolved behavioral risk (distinct from Φ risk 0.74!)
            "ode_controller": {
                "eta1": 0.37,
                "C1": 1.15,
                "pi_integral": -0.22,
                "ode_coherence": 0.49,
                "phi_risk": 0.74,
                "governor": {
                    "tau": 0.51,
                    "beta": 0.83,
                    "delta": 0.31,
                    "error_integral_tau": 0.19,
                    "error_integral_beta": -0.07,
                    "phase": "consolidation",
                },
            },
            "eisv_telemetry": {
                "measurement": {
                    "primary": {"source": "behavioral", "values": {"E": 0.91, "I": 0.92, "S": 0.05, "V": 0.01}},
                    "ode": {"source": "ode_diagnostic", "values": {"E": 0.61, "I": 0.73, "S": 0.29, "V": -0.08}},
                },
            },
        },
    )
    db.all_states.append(rec)
    stale_mon = UNITARESMonitor(agent_id=agent_id, load_state=False)
    stale_mon.last_update = stale_at
    monitors_dict: dict[str, UNITARESMonitor] = {agent_id: stale_mon}
    monkeypatch.setattr("src.db.get_db", lambda: db)
    monkeypatch.setattr("src.agent_monitor_state.save_monitor_state_async", AsyncMock())

    ok = await reconcile_monitor_from_db(agent_id, monitors_dict=monitors_dict)
    assert ok is True
    restored = monitors_dict[agent_id]
    # Grok P1 #1 + P2 #3: BOTH current unitaires_state AND rolling ODE histories use measurement.ode.values!
    assert restored.state.unitaires_state.E == pytest.approx(0.61)
    assert restored.state.unitaires_state.I == pytest.approx(0.73)
    assert restored.state.unitaires_state.S == pytest.approx(0.29)
    assert restored.state.unitaires_state.V == pytest.approx(-0.08)
    assert restored.state.E_history[-1] == pytest.approx(0.61)
    assert restored.state.I_history[-1] == pytest.approx(0.73)
    assert restored.state.S_history[-1] == pytest.approx(0.29)
    assert restored.state.V_history[-1] == pytest.approx(-0.08)
    # Codex Round-9 P1 + P2: restore ODE controller coherence (0.49, not grounded 0.88)
    # and Φ risk (0.74, not resolved behavioral risk 0.09)!
    assert restored.state.coherence == pytest.approx(0.49)
    assert restored.state.coherence_history[-1] == pytest.approx(0.49)
    assert restored.state.risk_history[-1] == pytest.approx(0.74)
    # Codex P1 #3 + Round-4 P1 #2: committed controller & adaptive governor state restored!
    assert restored.state.unitaires_theta.eta1 == pytest.approx(0.37)
    assert restored.state.unitaires_theta.C1 == pytest.approx(1.15)
    assert restored.state.pi_integral == pytest.approx(-0.22)
    assert restored.adaptive_governor.state.tau == pytest.approx(0.51)
    assert restored.adaptive_governor.state.beta == pytest.approx(0.83)
    assert restored.adaptive_governor.state.delta == pytest.approx(0.31)
    assert restored.adaptive_governor.state.error_integral_tau == pytest.approx(0.19)
    assert restored.adaptive_governor.state.phase == "consolidation"
    # Verify _ode_controller_snapshot round-trips the governor state too:
    from src.mcp_handlers.updates.post_update_helpers import _ode_controller_snapshot
    snap = _ode_controller_snapshot(restored)
    assert isinstance(snap, dict) and isinstance(snap.get("governor"), dict)
    assert snap["governor"]["tau"] == pytest.approx(0.51)
    assert snap["governor"]["beta"] == pytest.approx(0.83)
    assert snap["governor"]["delta"] == pytest.approx(0.31)
    # Codex P1 #3 (clock): monitor.last_update advances to recovered_at (naive local), not stale snapshot clock!
    expected_local = recovered_at.astimezone().replace(tzinfo=None)
    assert restored.last_update.tzinfo is None
    assert abs((restored.last_update - expected_local).total_seconds()) < 1.0
    assert restored.last_update > stale_at


def test_grok_p2_staged_clone_defers_live_audit_writes_until_publish(monkeypatch: pytest.MonkeyPatch):
    """Grok P2 #5: staged process_update emits 0 live audit writes (including lambda1_skip and gap suppression) before publish_staged_update()."""
    from src.audit_log import audit_logger

    agent_id = f"agent-staged-audit-{uuid4().hex[:6]}"
    mon = UNITARESMonitor(agent_id=agent_id, load_state=False)
    attest_spy = MagicMock()
    l1_skip_spy = MagicMock()
    gap_supp_spy = MagicMock()
    monkeypatch.setattr(audit_logger, "log_auto_attest", attest_spy)
    monkeypatch.setattr(audit_logger, "log_lambda1_skip", l1_skip_spy)
    monkeypatch.setattr(audit_logger, "log_attest_gap_suppressed", gap_supp_spy)

    clone = mon.clone_for_staged_update()
    clone._gap_recovery_cycles_remaining = 2
    clone._maybe_gap_suppress({"action": "pause", "reason": "test"}, 200.0, 0.8, 0.1)
    clone.process_update(
        {"response_text": "staged audit isolation check", "complexity": 0.4, "ethical_drift": [0.0, 0.0, 0.0]},
        confidence=0.05,
    )
    # Zero live audit writes while uncommitted!
    attest_spy.assert_not_called()
    gap_supp_spy.assert_not_called()
    assert len(clone._pending_staged_audit_callbacks) >= 2

    # Flushed exactly once on publish_staged_update():
    clone.publish_staged_update()
    assert attest_spy.call_count == 1
    assert gap_supp_spy.call_count == 1
    assert clone._pending_staged_audit_callbacks == []


@pytest.mark.asyncio
async def test_codex_round3_cancelled_commit_and_failed_startup_sync_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
):
    """Codex Round-3 P1 #1/#2 + Grok P1 #2 / P2 #4:
    1. asyncio.CancelledError during commit sets _needs_db_reconcile=True & agent_needs_db_reconcile().
    2. Failed startup DB sync (_needs_startup_db_sync=True) raises CheckpointAssessmentCommitError and
       refuses to advance stale snapshot.
    3. Pre-upgrade saturated 50-row snapshot with failing count_agent_states refuses to clear _needs_startup_db_sync.
    """
    from src.agent_monitor_state import (
        agent_needs_db_reconcile,
        clear_agent_needs_db_reconcile,
        reconcile_monitor_from_db,
    )
    from src.services.checkpoint_service import CheckpointAssessmentCommitError

    db = _P3InMemoryDB()
    agent_id = f"agent-cancel-startup-{uuid4().hex[:6]}"
    harness = _build_real_monitor_harness(monkeypatch, db, agent_id=agent_id)
    orig_mon = harness.monitors[agent_id]

    try:
        # 1. CancelledError during state commit marks both monitor and agent registry!
        async def _cancel_commit(**_kwargs):
            db.record_state_hook = None
            raise asyncio.CancelledError()

        db.record_state_hook = _cancel_commit
        with pytest.raises(asyncio.CancelledError):
            await _submit(harness, key="k-cancel-r3", text="Cancelled mid-commit.")
        assert orig_mon._needs_db_reconcile is True
        assert agent_needs_db_reconcile(agent_id) is True

        # 2. Failed startup DB sync fails closed with CHECKPOINT_ASSESSMENT_UNCONFIRMED (not silent stale step)!
        # Retire/complete k-cancel-r3 first so k-startup-fail isn't blocked by predecessor check.
        cp_cancel = db.checkpoints[0].checkpoint_id
        db.deliveries[(cp_cancel, "eisv-sync-v1")]["status"] = "completed"
        orig_mon._needs_db_reconcile = False
        clear_agent_needs_db_reconcile(agent_id)
        orig_mon.state.update_count = 3
        orig_mon._needs_startup_db_sync = True
        monkeypatch.setattr(
            db, "get_agent_state_history", AsyncMock(side_effect=ConnectionError("PG down")),
        )
        res = await _submit(harness, key="k-startup-fail", text="Must not advance stale snapshot.")
        assert res["success"] is False
        assert res["error_code"] == "CHECKPOINT_ASSESSMENT_UNCONFIRMED"
        assert orig_mon._needs_startup_db_sync is True
        assert orig_mon.state.update_count == 3

        # 3. Pre-upgrade saturated history-window snapshot (no _last_committed_state_id) where
        # count_agent_states fails MUST fail closed instead of treating snapshot as fresh!
        from config.governance_config import config as _gov_cfg
        monkeypatch.setattr(_gov_cfg, "HISTORY_WINDOW", 100)
        db2 = _P3InMemoryDB()
        for idx in range(100):
            db2.all_states.append(AgentStateRecord(
                state_id=idx + 1,
                identity_id=db2.identity_id,
                agent_id=agent_id,
                recorded_at=datetime.now(timezone.utc),
                energy=0.7,
                integrity=0.8,
                entropy=0.2,
                void=0.0,
                regime="EXPLORATION",
                coherence=0.5,
                epistemic_class="agent_report",
                state_json={"E": 0.7},
            ))
        db2.count_agent_states = AsyncMock(side_effect=TimeoutError("count timed out"))
        pre_upgrade_mon = UNITARESMonitor(agent_id=agent_id, load_state=False)
        pre_upgrade_mon.state.update_count = 120
        pre_upgrade_mon._last_committed_state_id = None
        pre_upgrade_mon._needs_startup_db_sync = True
        monkeypatch.setattr("src.db.get_db", lambda: db2)
        with pytest.raises(CheckpointAssessmentCommitError):
            await reconcile_monitor_from_db(
                agent_id,
                monitors_dict={agent_id: pre_upgrade_mon},
                only_if_stale=True,
                fail_closed_on_error=True,
            )
        assert pre_upgrade_mon._needs_startup_db_sync is True
    finally:
        clear_agent_needs_db_reconcile(agent_id)


@pytest.mark.asyncio
async def test_grok_round4_atomic_pause_syncs_meta_immediately_and_evicts_on_cancel(
    monkeypatch: pytest.MonkeyPatch,
):
    """Grok Round-4 P2 #4: atomic pause mirrors ctx.meta.status='paused' synchronously on commit, and evicts metadata cache if cancelled during pause commit."""
    from src.agent_monitor_state import clear_agent_needs_db_reconcile
    from src.checkpoints import CheckpointAssessmentClaim
    from src.mcp_handlers.updates.phases import _atomic_commit_checkpoint_assessment

    agent_id = f"agent-pause-cache-{uuid4().hex[:6]}"
    mon = UNITARESMonitor(agent_id=agent_id, load_state=False)
    meta = make_agent_meta(status="active", total_updates=3)
    server = make_mock_server(agent_metadata={agent_id: meta}, monitors={agent_id: mon})

    def _make_ctx():
        cp_id = str(uuid4())
        ctx = UpdateContext(arguments={"complexity": 0.5}, mcp_server=server)
        ctx.agent_id = agent_id
        ctx.meta = meta
        ctx.monitor = mon
        ctx.result = {"decision": {"action": "pause", "sub_action": "pause"}}
        ctx.metrics_dict = {"E": 0.3, "I": 0.4, "S": 0.7, "V": 0.2, "coherence": 0.3, "verdict": "high-risk"}
        ctx.risk_score = 0.85
        ctx.epistemic_class = "agent_report"
        ctx.checkpoint_receipt = CheckpointReceipt(
            checkpoint_id=cp_id,
            identity_id=77,
            seq=1,
            prev_checkpoint_id=None,
            recorded_at=datetime.now(timezone.utc),
            accepted_attempt_id=str(uuid4()),
            replayed=False,
            retry_safe=True,
        )
        claim = CheckpointAssessmentClaim(
            checkpoint_id=cp_id,
            assessor="eisv-sync-v1",
            status="started",
            claim_token=str(uuid4()),
            claimed=True,
            attempt_generation=1,
        )
        staged_slot = {
            "base_monitor": mon,
            "tx_effects": {
                "pause_effect": {
                    "agent_id": agent_id,
                    "pause_token": "2027-01-02T12:34:56+00:00",
                    "lifecycle_event": {"event": "paused", "timestamp": "2027-01-02T12:34:56+00:00"},
                },
            },
        }
        return ctx, claim, staged_slot

    try:
        # Case 1: Successful atomic pause updates ctx.meta synchronously BEFORE commit_auto_save!
        ctx1, claim1, slot1 = _make_ctx()
        monkeypatch.setattr(
            "src.agent_storage.commit_checkpoint_assessment",
            AsyncMock(return_value={
                "committed": True,
                "fenced": False,
                "state_id": 901,
                "pause_result": {"applied": True, "pause_token": "2027-01-02T12:34:56+00:00"},
            }),
        )
        ok = await _atomic_commit_checkpoint_assessment(
            ctx1, assessor="eisv-sync-v1", claim=claim1, base_monitor=mon, staged_slot=slot1,
        )
        assert ok is True
        assert meta.status == "paused"
        assert meta.paused_at == "2027-01-02T12:34:56+00:00"

        # Case 2: CancelledError during atomic pause evicts stale 'active' metadata cache!
        meta.status = "active"
        meta.paused_at = None
        server.agent_metadata[agent_id] = meta
        ctx2, claim2, slot2 = _make_ctx()
        monkeypatch.setattr(
            "src.agent_storage.commit_checkpoint_assessment",
            AsyncMock(side_effect=asyncio.CancelledError()),
        )
        with pytest.raises(asyncio.CancelledError):
            await _atomic_commit_checkpoint_assessment(
                ctx2, assessor="eisv-sync-v1", claim=claim2, base_monitor=mon, staged_slot=slot2,
            )
        assert agent_id not in server.agent_metadata
    finally:
        clear_agent_needs_db_reconcile(agent_id)


@pytest.mark.asyncio
async def test_grok_round4_failed_mark_delivery_warns_truthfully(
    monkeypatch: pytest.MonkeyPatch,
):
    """Grok Round-4 P2 #5: when finish_checkpoint_assessment(failed=True) returns False, error text truthfully warns delivery may still be started/reclaimable."""
    db = _P3InMemoryDB()
    agent_id = f"agent-fail-unconfirmed-{uuid4().hex[:6]}"
    harness = _build_real_monitor_harness(monkeypatch, db, agent_id=agent_id)

    async def _boom_assessment(*_a, **kw):
        before = kw.get("before_assessment")
        if callable(before):
            await before()
        raise RuntimeError("unexpected assessment failure")

    monkeypatch.setattr(harness.server, "process_update_authenticated_async", _boom_assessment)
    monkeypatch.setattr(
        "src.services.update_workflow_service.finish_checkpoint_assessment",
        AsyncMock(return_value=False),
    )

    res = await _submit(harness, key="k-fail-unconfirmed", text="Crash with unconfirmed mark-failed.")
    assert res["success"] is False
    assert res["error_code"] == "CHECKPOINT_ASSESSMENT_FAILED"
    assert "could not be confirmed" in res["error"]
    assert "lease expiry" in res["error"]


@pytest.mark.asyncio
async def test_codex_round5_accept_crash_before_claim_recovers_and_blocks_overtake(
    monkeypatch: pytest.MonkeyPatch,
):
    """Codex Round-5 P1: acceptance commits atomic 'pending' delivery; crash before claim_checkpoint_assessment recovers on keyed retry and blocks seq=2 overtake."""
    db = _P3InMemoryDB()
    agent_id = f"agent-accept-crash-{uuid4().hex[:6]}"
    harness = _build_real_monitor_harness(monkeypatch, db, agent_id=agent_id)

    orig_claim = db.claim_checkpoint_assessment
    fail_once = {"armed": True}

    async def _crash_first_claim(**kw):
        if fail_once["armed"]:
            fail_once["armed"] = False
            raise ConnectionError("process crashed right after accept_checkpoint committed")
        return await orig_claim(**kw)

    monkeypatch.setattr(db, "claim_checkpoint_assessment", _crash_first_claim)
    first = await _submit(harness, key="k-accept-crash-1", text="Crash before claim.")
    assert first["success"] is False
    assert first["checkpoint"]["status"] == "accepted"
    assert first["checkpoint"]["assessment"]["status"] == "unconfirmed"
    cp1 = db.checkpoints[0].checkpoint_id
    assert db.deliveries[(cp1, "eisv-sync-v1")]["status"] == "pending"

    # A later seq=2 cannot overtake the pending seq=1!
    seq2 = await _submit(harness, key="k-accept-crash-2", text="Later seq while seq=1 pending.")
    assert seq2["success"] is False
    assert seq2["error_code"] == "CHECKPOINT_PREDECESSOR_PENDING"

    # Keyed retry of seq=1 claims the pending delivery and completes assessment cleanly!
    recovered = await _submit(harness, key="k-accept-crash-1", text="Crash before claim.")
    assert recovered["success"] is True
    assert recovered["checkpoint"]["checkpoint_id"] == cp1
    assert recovered["checkpoint"]["assessment"]["status"] == "completed"
    assert db.deliveries[(cp1, "eisv-sync-v1")]["status"] == "completed"
    assert len(db.all_states) == 1
    assert harness.monitors[agent_id].state.update_count == 1


@pytest.mark.asyncio
async def test_codex_round5_reconcile_preserves_redis_handles_and_grounding_shadow_is_staged(
    monkeypatch: pytest.MonkeyPatch,
):
    """Codex Round-5 P2 + Grok Round-5 P2 #1:
    1. reconcile_monitor_from_db reattaches configured continuity/restorative Redis handles.
    2. run_grounding_stage stages log_grounding_shadow on a staged clone until publish_staged_update().
    """
    from src.agent_monitor_state import reconcile_monitor_from_db
    from src.audit_log import audit_logger
    from src.mcp_handlers.updates.enrichment_helpers import run_grounding_stage

    db = _P3InMemoryDB()
    agent_id = f"agent-redis-shadow-{uuid4().hex[:6]}"
    db.all_states.append(AgentStateRecord(
        state_id=301,
        identity_id=db.identity_id,
        agent_id=agent_id,
        recorded_at=datetime.now(timezone.utc),
        energy=0.68,
        integrity=0.81,
        entropy=0.22,
        void=-0.03,
        regime="EXPLORATION",
        coherence=0.51,
        epistemic_class="agent_report",
        state_json={"E": 0.68, "verdict": "safe", "action": "proceed"},
    ))

    mon = UNITARESMonitor(agent_id=agent_id, load_state=False)
    fake_cont_redis = object()
    fake_rest_redis = object()
    mon.continuity_layer = SimpleNamespace(redis=fake_cont_redis)
    mon.restorative_monitor = SimpleNamespace(redis=fake_rest_redis)
    monitors_dict = {agent_id: mon}
    monkeypatch.setattr("src.db.get_db", lambda: db)
    monkeypatch.setattr("src.agent_monitor_state.save_monitor_state_async", AsyncMock())

    ok = await reconcile_monitor_from_db(agent_id, monitors_dict=monitors_dict)
    assert ok is True
    restored = monitors_dict[agent_id]
    assert restored.continuity_layer.redis is fake_cont_redis
    assert restored.restorative_monitor.redis is fake_rest_redis

    # Grok P2 #1: grounding shadow audit stays staged until publish_staged_update().
    shadow_spy = MagicMock()
    monkeypatch.setattr(audit_logger, "log_grounding_shadow", shadow_spy)
    clone = restored.clone_for_staged_update()

    async def _fake_enrich(ctx):
        ctx.result["metrics"].update({
            "E": 0.69, "I": 0.80, "S": 0.21, "coherence": 0.52,
            "e_source": "grounded", "i_source": "grounded",
            "s_source": "grounded", "coherence_source": "grounded",
        })

    monkeypatch.setattr("config.governance_config.grounding_shadow_enabled", lambda: True)
    monkeypatch.setattr("config.governance_config.grounding_apply_enabled", lambda: False)
    monkeypatch.setattr("src.mcp_handlers.updates.enrichment_helpers.enrich_grounding", _fake_enrich)
    ctx = UpdateContext(arguments={"complexity": 0.5})
    ctx.agent_id = agent_id
    ctx.monitor = clone
    ctx.result = {"metrics": {"E": 0.68, "I": 0.81, "S": 0.22, "coherence": 0.51}}
    await run_grounding_stage(ctx)
    shadow_spy.assert_not_called()
    assert len(clone._pending_staged_audit_callbacks) == 1

    clone.publish_staged_update()
    assert shadow_spy.call_count == 1


@pytest.mark.asyncio
async def test_codex_round6_history_window_100_instrument_track_and_zero_count_hydration_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
):
    """Codex Round-6 P1 #1, P1 #2, P2 #3:
    1. reconcile_monitor_from_db preserves the full 100-sample V_history window used by
       calculate_void_frequency() (both on cold rebuild AND incremental delta append).
    2. reconcile_monitor_from_db restores state_json.eisv_instrument track so the next
       check-in stamps updates_since_change monotonically instead of repeating the prior count.
    3. A zero-count monitor whose hydrate_from_db_if_fresh fails transiently against PG
       during a checkpoint-backed assessment fails closed (CHECKPOINT_ASSESSMENT_UNCONFIRMED)
       instead of stepping from seed state.
    """
    from src.agent_monitor_state import (
        clear_agent_needs_db_reconcile,
        reconcile_monitor_from_db,
    )
    from src.eisv_instrument import TRACK_ATTR, advance as advance_instrument, stamp as stamp_instrument
    from src.monitor_void import calculate_void_frequency

    db = _P3InMemoryDB()
    agent_id = f"agent-r6-window-{uuid4().hex[:6]}"
    base_ts = datetime(2027, 1, 2, 10, 0, tzinfo=timezone.utc)
    # 50 older high-void samples (V=0.9) followed by 50 zero-void samples (V=0.0):
    for i in range(100):
        v_val = 0.9 if i < 50 else 0.0
        db.all_states.append(AgentStateRecord(
            state_id=1000 + i,
            identity_id=db.identity_id,
            agent_id=agent_id,
            recorded_at=base_ts + timedelta(seconds=i),
            energy=0.7,
            integrity=0.8,
            entropy=0.2,
            void=v_val,
            regime="EXPLORATION",
            coherence=0.5,
            epistemic_class="agent_report",
            state_json={
                "E": 0.7,
                "verdict": "safe",
                "action": "proceed",
                "eisv_telemetry": {
                    "measurement": {
                        "ode": {"source": "ode_diagnostic", "values": {"E": 0.7, "I": 0.8, "S": 0.2, "V": v_val}},
                    },
                },
                "eisv_instrument": {
                    "id": "era-test:0123456789abcdef",
                    "updates_since_change": i + 1,
                    "carried_from": None,
                },
            },
        ))

    # 1 & 2: Established monitor at state_id=1098 reconciles committed state_id=1099:
    mon = UNITARESMonitor(agent_id=agent_id, load_state=False)
    mon.state.update_count = 99
    mon._last_committed_state_id = 1098
    mon.state.E_history = [0.7] * 99
    mon.state.I_history = [0.8] * 99
    mon.state.S_history = [0.2] * 99
    mon.state.V_history = [0.9] * 50 + [0.0] * 49
    mon.state.coherence_history = [0.5] * 99
    mon.state.regime_history = ["EXPLORATION"] * 99
    setattr(mon, TRACK_ATTR, {"id": "era-test:0123456789abcdef", "updates": 99, "carried_from": None})
    monitors_dict = {agent_id: mon}
    monkeypatch.setattr("src.db.get_db", lambda: db)
    monkeypatch.setattr("src.agent_monitor_state.save_monitor_state_async", AsyncMock())

    ok = await reconcile_monitor_from_db(agent_id, monitors_dict=monitors_dict)
    assert ok is True
    rec = monitors_dict[agent_id]
    assert len(rec.state.V_history) == 100
    assert rec.state.V_history[:50] == [pytest.approx(0.9)] * 50
    assert rec.state.V_history[50:] == [pytest.approx(0.0)] * 50
    assert calculate_void_frequency(rec.state) > 0.0
    # Restored eisv_instrument track is at 100 (NOT stale 99)!
    assert getattr(rec, TRACK_ATTR)["updates"] == 100
    assert stamp_instrument(rec)["updates_since_change"] == 100

    # Cold rebuild (no existing monitor) ALSO recovers all 100 samples!
    cold_monitors: dict[str, UNITARESMonitor] = {}
    ok_cold = await reconcile_monitor_from_db(agent_id, monitors_dict=cold_monitors)
    assert ok_cold is True
    assert len(cold_monitors[agent_id].state.V_history) == 100
    assert cold_monitors[agent_id].state.V_history[:50] == [pytest.approx(0.9)] * 50

    # 3: Zero-count monitor whose DB hydration fails transiently during checkpoint assessment fails closed!
    real_hydrate = agent_monitor_state.hydrate_from_db_if_fresh
    agent_zero = f"agent-zero-hydrate-{uuid4().hex[:6]}"
    db_zero = _P3InMemoryDB()
    zero_mon = UNITARESMonitor(agent_id=agent_zero, load_state=False)
    assert zero_mon.state.update_count == 0
    harness = _build_real_monitor_harness(monkeypatch, db_zero, agent_id=agent_zero, monitor=zero_mon)
    monkeypatch.setattr(agent_monitor_state, "hydrate_from_db_if_fresh", real_hydrate)
    monkeypatch.setattr(
        db_zero, "get_agent_state_history", AsyncMock(side_effect=ConnectionError("PG read failed")),
    )
    try:
        res = await _submit(harness, key="k-zero-hydrate-fail", text="Must fail closed on hydrate error.")
        assert res["success"] is False
        assert res["error_code"] == "CHECKPOINT_ASSESSMENT_UNCONFIRMED"
        assert zero_mon.state.update_count == 0
        assert zero_mon._needs_db_reconcile is True
    finally:
        clear_agent_needs_db_reconcile(agent_zero)


@pytest.mark.asyncio
async def test_codex_grok_round7_reconcile_prev_axes_velocity_aligned_histories_and_full_window(
    monkeypatch: pytest.MonkeyPatch,
):
    """Codex + Grok Round-7 P1 + P2s:
    1. Commit N, commit N+1 without publish, reconcile -> _prev_E/I/S/V, _last_state_velocity,
       current_rho, timestamp_history, lambda1_history, risk_history, and check-in N+2's
       computed rho/velocity match an uninterrupted trajectory!
    2. Pre-upgrade snapshot without _last_committed_state_id rebuilds full HISTORY_WINDOW (400 rows,
       not truncated to 100).
    """
    from src.agent_monitor_state import reconcile_monitor_from_db

    # Part 1: Uninterrupted vs post-crash reconciled trajectory parity on N -> N+1 -> N+2.
    real_hydrate = agent_monitor_state.hydrate_from_db_if_fresh
    db_reconcile = _P3InMemoryDB()
    agent_a = f"agent-r7-rec-{uuid4().hex[:6]}"
    h_rec = _build_real_monitor_harness(monkeypatch, db_reconcile, agent_id=agent_a)

    r1 = await _submit(h_rec, key="k-r7-1", text="Step one steady baseline.", complexity=0.35)
    assert r1["success"] is True
    # Snapshot agent_a's pre-step-2 live monitor AND AgentBaseline (representing N before N+1 published):
    import copy as _copy
    from governance_core import set_agent_baseline
    pre_step2_mon = h_rec.monitors[agent_a].clone_for_staged_update()
    pre_step2_mon._staged_update = False
    pre_step2_mon._reattach_staged_redis_handles()
    pre_step2_baseline = _copy.deepcopy(peek_agent_baseline(agent_a))
    assert pre_step2_baseline is not None and pre_step2_baseline.update_count == 1

    r2 = await _submit(h_rec, key="k-r7-2", text="Step two distinct shift.", complexity=0.85)
    assert r2["success"] is True
    # Capture an exact clone of the uninterrupted published monitor + baseline right after step 2:
    ok_mon_after_2 = h_rec.monitors[agent_a].clone_for_staged_update()
    ok_mon_after_2._staged_update = False
    ok_mon_after_2._reattach_staged_redis_handles()
    ok_baseline_after_2 = _copy.deepcopy(peek_agent_baseline(agent_a))
    assert ok_baseline_after_2 is not None and ok_baseline_after_2.update_count == 2

    # Roll agent_a AND its shared AgentBaseline back to pre-step-2 (simulating crash after DB commit
    # of step 2, before publish), attach a stale _last_governance_result and stale _prev_confidence=0.9
    # on pre_step2_mon, clear prev_confidence=None in the committed DB row, AND shift DB recorded_at
    # +40s later than assessment start time to prove reconciliation:
    # (a) invalidates stale _last_governance_result (never leaks step-1 bundle into step-2 review!),
    # (b) clears _prev_confidence to None when step 2 omitted confidence, and
    # (c) restores exact last_update_iso rather than DB insert clock_timestamp()!
    pre_step2_mon._last_governance_result = {"decision": {"action": "proceed"}, "stale_from_step_1": True}
    pre_step2_mon._prev_confidence = 0.9
    h_rec.monitors[agent_a] = pre_step2_mon
    set_agent_baseline(agent_a, _copy.deepcopy(pre_step2_baseline))
    step2_sj = dict(db_reconcile.all_states[-1].state_json)
    step2_ctrl = dict(step2_sj["ode_controller"])
    step2_ctrl["prev_confidence"] = None
    step2_sj["ode_controller"] = step2_ctrl
    db_reconcile.all_states[-1] = replace(
        db_reconcile.all_states[-1],
        recorded_at=db_reconcile.all_states[-1].recorded_at + timedelta(seconds=40),
        state_json=step2_sj,
    )
    monkeypatch.setattr("src.db.get_db", lambda: db_reconcile)
    monkeypatch.setattr("src.agent_monitor_state.save_monitor_state_async", AsyncMock())
    reconciled_ok = await reconcile_monitor_from_db(agent_a, monitors_dict=h_rec.monitors)
    assert reconciled_ok is True

    rec_mon_after_2 = h_rec.monitors[agent_a]
    rec_baseline_after_2 = peek_agent_baseline(agent_a)
    assert rec_mon_after_2._last_governance_result is None
    assert rec_mon_after_2._prev_confidence is None
    assert rec_mon_after_2.last_update == ok_mon_after_2.last_update
    assert rec_baseline_after_2 is not None
    assert rec_baseline_after_2.update_count == ok_baseline_after_2.update_count
    assert rec_baseline_after_2.baseline_coherence == pytest.approx(ok_baseline_after_2.baseline_coherence, abs=1e-6)
    assert rec_baseline_after_2.baseline_confidence == pytest.approx(ok_baseline_after_2.baseline_confidence, abs=1e-6)
    assert rec_baseline_after_2.baseline_complexity == pytest.approx(ok_baseline_after_2.baseline_complexity, abs=1e-6)
    assert rec_mon_after_2._prev_E == pytest.approx(ok_mon_after_2._prev_E, abs=1e-6)
    assert rec_mon_after_2._prev_I == pytest.approx(ok_mon_after_2._prev_I, abs=1e-6)
    assert rec_mon_after_2._prev_S == pytest.approx(ok_mon_after_2._prev_S, abs=1e-6)
    assert rec_mon_after_2._prev_V == pytest.approx(ok_mon_after_2._prev_V, abs=1e-6)
    assert rec_mon_after_2._last_state_velocity == pytest.approx(ok_mon_after_2._last_state_velocity, abs=1e-6)
    assert rec_mon_after_2.state.current_rho == pytest.approx(ok_mon_after_2.state.current_rho, abs=1e-6)
    # Aligned histories (timestamp, lambda1, risk, rho) all advanced to length 2 and validate cleanly:
    assert len(rec_mon_after_2.state.E_history) == 2
    assert len(rec_mon_after_2.state.timestamp_history) == 2
    assert len(rec_mon_after_2.state.lambda1_history) == 2
    assert len(rec_mon_after_2.state.risk_history) == 2
    assert len(rec_mon_after_2.state.rho_history) == 2
    assert rec_mon_after_2.state.validate()[0] is True

    # Run step 3 on BOTH monitors WITHOUT touching last_update -> next step's rho and velocity match!
    step3_input = {"response_text": "Step three parity check.", "complexity": 0.45, "ethical_drift": [0.0, 0.0, 0.0]}
    rec_mon_after_2.process_update(dict(step3_input), confidence=0.8)
    ok_mon_after_2.process_update(dict(step3_input), confidence=0.8)
    assert rec_mon_after_2.state.current_rho == pytest.approx(ok_mon_after_2.state.current_rho, abs=1e-5)
    assert rec_mon_after_2._last_state_velocity == pytest.approx(ok_mon_after_2._last_state_velocity, abs=1e-5)

    # Part 2: Pre-upgrade snapshot (no _last_committed_state_id) AND file-missing cold hydrate
    # with 400 DB rows (including mixed unscored rows without risk_score!) recover all 400
    # with aligned risk_history (passing state.validate()) and exact total_db_count!
    db_400 = _P3InMemoryDB()
    agent_400 = f"agent-r7-400-{uuid4().hex[:6]}"
    base_ts = datetime(2027, 1, 2, 8, 0, tzinfo=timezone.utc)
    for i in range(400):
        sj_400: dict = {
            "E": 0.7,
            "verdict": "safe",
            "action": "proceed",
            "eisv_telemetry": {
                "measurement": {
                    "ode": {"source": "ode_diagnostic", "values": {"E": 0.7, "I": 0.8, "S": 0.2, "V": 0.05 if i < 200 else 0.0}},
                },
            },
        }
        if i % 2 == 0:  # Mix scored and unscored rows to verify risk_history stays aligned!
            sj_400["risk_score"] = 0.15
        db_400.all_states.append(AgentStateRecord(
            state_id=2000 + i,
            identity_id=db_400.identity_id,
            agent_id=agent_400,
            recorded_at=base_ts + timedelta(seconds=i),
            energy=0.7,
            integrity=0.8,
            entropy=0.2,
            void=0.05 if i < 200 else 0.0,
            regime="EXPLORATION",
            coherence=0.5,
            epistemic_class="agent_report",
            state_json=sj_400,
        ))
    stale_400 = UNITARESMonitor(agent_id=agent_400, load_state=False)
    stale_400.state.update_count = 399
    stale_400._last_committed_state_id = None
    monitors_400 = {agent_400: stale_400}
    monkeypatch.setattr("src.db.get_db", lambda: db_400)
    assert await reconcile_monitor_from_db(agent_400, monitors_dict=monitors_400, only_if_stale=True) is True
    assert len(monitors_400[agent_400].state.V_history) == 400
    assert len(monitors_400[agent_400].state.timestamp_history) == 400
    assert len(monitors_400[agent_400].state.lambda1_history) == 400
    assert len(monitors_400[agent_400].state.risk_history) == 400
    assert monitors_400[agent_400].state.validate()[0] is True

    # File-missing cold hydrate (hydrate_from_db_if_fresh) ALSO recovers full 400-row window + exact count!
    fresh_400 = UNITARESMonitor(agent_id=agent_400, load_state=False)
    assert fresh_400.state.update_count == 0
    assert await real_hydrate(fresh_400, agent_400) is True
    assert fresh_400.state.update_count == 400
    assert len(fresh_400.state.V_history) == 400
    assert len(fresh_400.state.risk_history) == 400
    assert fresh_400.state.validate()[0] is True




