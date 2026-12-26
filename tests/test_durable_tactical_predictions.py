"""Stage C.2 durable PostgreSQL tactical predictions across restarts and assessor modes."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src import monitor_prediction as mp
from src.outcomes import _TRUSTED_INGESTION_KEY, record_outcome

ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "db" / "postgres" / "migrations" / "087_durable_tactical_predictions.sql"


def test_migration_087_defines_durable_tactical_predictions_schema_and_constraints():
    sql = MIGRATION.read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS core.tactical_predictions" in sql
    assert "REFERENCES core.checkpoints(checkpoint_id)" in sql
    assert "prediction_role IN ('advertised', 'evidence_row')" in sql
    assert "confidence <> 'NaN'::double precision" in sql
    assert "VALUES (87, 'durable_tactical_predictions'" in sql


class _InMemoryTacticalPredictionDB:
    """Simulates PostgreSQL core.tactical_predictions + outcome_prediction_bindings across restarts."""

    def __init__(self):
        self.predictions: dict[str, dict] = {}
        self.bindings: dict[tuple[str, str], dict] = {}
        self.checkpoints: set[str] = set()

    async def record_tactical_prediction(
        self,
        *,
        prediction_id: str,
        agent_id: str,
        confidence: float,
        decision_action: str | None = None,
        checkpoint_id: str | None = None,
        ttl_seconds: float = 3600.0,
        created_at_epoch: float | None = None,
        prediction_role: str = "advertised",
        evidence_row_index: int | None = None,
    ) -> bool:
        now = (
            datetime.fromtimestamp(created_at_epoch, tz=timezone.utc)
            if created_at_epoch is not None
            else datetime.now(timezone.utc)
        )
        cp = str(checkpoint_id) if (checkpoint_id and str(checkpoint_id) in self.checkpoints) else None
        self.predictions.setdefault(
            prediction_id,
            {
                "prediction_id": prediction_id,
                "agent_id": agent_id,
                "checkpoint_id": cp,
                "prediction_role": prediction_role,
                "evidence_row_index": evidence_row_index,
                "confidence": float(confidence),
                "decision_action": decision_action,
                "created_at": now,
                "expires_at": now + timedelta(seconds=float(ttl_seconds)),
                "consumed_at": None,
                "consumed_outcome_id": None,
            },
        )
        return True

    async def lookup_tactical_prediction(
        self, *, agent_id: str, prediction_id: str
    ) -> dict | None:
        row = self.predictions.get(prediction_id)
        if row is None or row["agent_id"] != agent_id:
            return None
        now = datetime.now(timezone.utc)
        return {
            "prediction_id": row["prediction_id"],
            "agent_id": row["agent_id"],
            "checkpoint_id": row["checkpoint_id"],
            "prediction_role": row["prediction_role"],
            "evidence_row_index": row["evidence_row_index"],
            "confidence": row["confidence"],
            "decision_action": row["decision_action"],
            "created_at_epoch": row["created_at"].timestamp(),
            "created_at_iso": row["created_at"].isoformat(),
            "expires_at_epoch": row["expires_at"].timestamp(),
            "consumed": row["consumed_at"] is not None,
            "consumed_outcome_id": row["consumed_outcome_id"],
            "expired": now > row["expires_at"],
        }

    async def mark_tactical_prediction_consumed(
        self, *, agent_id: str, prediction_id: str, outcome_id: str
    ) -> bool:
        row = self.predictions.get(prediction_id)
        if row and row["agent_id"] == agent_id and row["consumed_at"] is None:
            row["consumed_at"] = datetime.now(timezone.utc)
            row["consumed_outcome_id"] = outcome_id
            return True
        return False

    async def prune_expired_tactical_predictions(
        self, *, retention_hours: float = 168.0
    ) -> int:
        cutoff = datetime.now(timezone.utc) - timedelta(
            seconds=max(0.0, float(retention_hours)) * 3600.0
        )
        doomed = [
            pid
            for pid, row in self.predictions.items()
            if row["consumed_at"] is None and row["expires_at"] < cutoff
        ]
        for pid in doomed:
            self.predictions.pop(pid, None)
        return len(doomed)

    async def get_latest_agent_state(self, _agent_id: str):
        return None

    async def get_latest_eisv_by_agent_id(self, _agent_id: str):
        return None

    async def get_latest_confidence_before(self, *, agent_id: str):
        return None

    async def has_outcome_prediction_binding(
        self, *, agent_id: str, prediction_id: str
    ) -> bool:
        return (agent_id, prediction_id) in self.bindings

    async def record_bound_outcome_event(
        self,
        *,
        agent_id: str,
        prediction_id: str,
        request_digest: str,
        outcome_type: str,
        is_bad: bool,
        outcome_score: float | None = None,
        detail: dict | None = None,
        eisv_snapshot: dict | None = None,
        **_kw,
    ) -> dict:
        key = (agent_id, prediction_id)
        existing = self.bindings.get(key)
        if existing is not None:
            if existing["request_digest"] != request_digest:
                return {"status": "conflict", "outcome_id": existing["outcome_id"]}
            return {"status": "existing", **existing}
        oid = str(uuid.uuid4())
        saved = {
            "outcome_id": oid,
            "request_digest": request_digest,
            "outcome_type": outcome_type,
            "outcome_score": outcome_score,
            "is_bad": is_bad,
            "detail": dict(detail or {}),
            "eisv_snapshot": eisv_snapshot,
            "calibration_queued": False,
        }
        self.bindings[key] = saved
        return {"status": "created", **saved}

    async def record_outcome_event(self, **_kw) -> str:
        return str(uuid.uuid4())


@pytest.mark.asyncio
async def test_no_assessor_predictions_survive_process_restart_and_enforce_ownership_and_ttl(
    monkeypatch: pytest.MonkeyPatch,
):
    from src.mcp_handlers.updates import phases
    from src.mcp_handlers.updates.context import UpdateContext

    fake_db = _InMemoryTacticalPredictionDB()
    cp_id = str(uuid.uuid4())
    fake_db.checkpoints.add(cp_id)

    monkeypatch.setenv("UNITARES_CHECKIN_ASSESSOR", "none")
    fake_mcp = SimpleNamespace(monitors={}, agent_metadata={})

    # 1) Mint on UNITARES_CHECKIN_ASSESSOR=none path via execute_locked_checkpoint_only:
    ctx = UpdateContext(
        agent_id="agent-restart-a",
        agent_uuid="agent-restart-a",
        arguments={"confidence": 0.82},
    )
    ctx.mcp_server = fake_mcp
    ctx.confidence = 0.82
    ctx.api_key = "k"
    ctx.checkpoint_receipt = SimpleNamespace(checkpoint_id=cp_id, replayed=False)

    with (
        patch("src.db.get_db", return_value=fake_db),
        patch.object(phases, "_ensure_registered_agent", AsyncMock(return_value=None)),
        patch.object(phases, "_update_thread_identity", AsyncMock(return_value=None)),
        patch(
            "src.agent_loop_detection.validate_update_admission_async",
            AsyncMock(return_value=SimpleNamespace(posture="observe")),
        ),
        patch("src.services.checkpoint_service.accept_checkpoint_only", AsyncMock(return_value=None)),
        patch.object(phases, "_record_checkpoint_activity", AsyncMock(return_value=None)),
        patch.object(phases, "_disclose_loop_advice", MagicMock()),
    ):
        assert await phases.execute_locked_checkpoint_only(ctx) is None

    pid = ctx.checkpoint_prediction_id
    assert pid is not None
    assert pid in fake_db.predictions
    assert fake_db.predictions[pid]["checkpoint_id"] == cp_id
    assert fake_db.predictions[pid]["prediction_role"] == "advertised"

    # 2) Simulate a full server restart: wipe all in-memory prediction registries and monitors!
    mp._AGENT_PREDICTIONS.clear()
    mp._NEUTRAL_PREDICTIONS.clear()
    fake_mcp.monitors.clear()

    # 3) Foreign agent CANNOT probe or bind agent-restart-a's durable prediction_id:
    with (
        patch("src.db.get_db", return_value=fake_db),
        patch("src.outcomes._get_monitor_runtime", return_value=fake_mcp),
        patch("src.mcp_handlers.shared.get_mcp_server", return_value=fake_mcp),
    ):
        foreign_res = await record_outcome(
            {
                "agent_id": "agent-foreign-b",
                "outcome_type": "test_passed",
                "is_bad": False,
                "prediction_id": pid,
                "verification_source": "external_signal",
                _TRUSTED_INGESTION_KEY: True,
            }
        )
        assert foreign_res["prediction_binding"] == "missing_prediction"
        assert fake_db.predictions[pid]["consumed_at"] is None

        # 4) Owning agent binds cleanly after restart with exact confidence=0.82,
        #    checkpoint_id=cp_id, prediction_binding="registry", and calibration_excluded=False!
        own_res = await record_outcome(
            {
                "agent_id": "agent-restart-a",
                "outcome_type": "test_passed",
                "is_bad": False,
                "prediction_id": pid,
                "verification_source": "external_signal",
                _TRUSTED_INGESTION_KEY: True,
            }
        )
        assert own_res["prediction_binding"] == "registry"
        assert own_res["prediction_source"] == "registry"
        assert own_res["calibration_excluded"] is False
        assert fake_db.predictions[pid]["consumed_at"] is not None
        assert fake_db.predictions[pid]["consumed_outcome_id"] == own_res["outcome_id"]
        saved_detail = fake_db.bindings[("agent-restart-a", pid)]["detail"]
        assert saved_detail["reported_confidence"] == pytest.approx(0.82)
        assert saved_detail["checkpoint_id"] == cp_id

        # 5) Conflicting reuse after restart still returns PREDICTION_REUSE_CONFLICT:
        conflict_res = await record_outcome(
            {
                "agent_id": "agent-restart-a",
                "outcome_type": "test_failed",
                "is_bad": True,
                "prediction_id": pid,
                "verification_source": "external_signal",
                _TRUSTED_INGESTION_KEY: True,
            }
        )
        assert conflict_res["error_code"] == "PREDICTION_REUSE_CONFLICT"

        # 6) Unconsumed expired durable prediction after restart reports ttl_expired_fallback:
        expired_pid = str(uuid.uuid4())
        await fake_db.record_tactical_prediction(
            prediction_id=expired_pid,
            agent_id="agent-restart-a",
            confidence=0.77,
            checkpoint_id=cp_id,
            ttl_seconds=10.0,
            created_at_epoch=(datetime.now(timezone.utc) - timedelta(seconds=120)).timestamp(),
        )
        expired_res = await record_outcome(
            {
                "agent_id": "agent-restart-a",
                "outcome_type": "test_passed",
                "is_bad": False,
                "prediction_id": expired_pid,
                "verification_source": "external_signal",
                _TRUSTED_INGESTION_KEY: True,
            }
        )
        assert expired_res["prediction_binding"] == "ttl_expired_fallback"

        # 7) After retention cleanup removes the binding ledger row for an expired
        #    consumed prediction, reusing the old ID resolves to missing_prediction
        #    rather than re-binding its old confidence:
        fake_db.predictions[pid]["expires_at"] = datetime.now(timezone.utc) - timedelta(days=400)
        fake_db.bindings.pop(("agent-restart-a", pid), None)
        retired_reuse_res = await record_outcome(
            {
                "agent_id": "agent-restart-a",
                "outcome_type": "test_passed",
                "is_bad": False,
                "prediction_id": pid,
                "verification_source": "external_signal",
                _TRUSTED_INGESTION_KEY: True,
            }
        )
        assert retired_reuse_res["prediction_binding"] == "missing_prediction"
        assert retired_reuse_res["prediction_source"] is None
        assert retired_reuse_res["calibration_admission"] == "not_admitted"
        assert fake_db.bindings[("agent-restart-a", pid)]["detail"]["reported_confidence"] is None


@pytest.mark.asyncio
async def test_tool_usage_mixin_sql_methods_and_assessed_and_phase5_durable_mints(
    monkeypatch: pytest.MonkeyPatch,
):
    from contextlib import asynccontextmanager
    from src.db.mixins.checkpoint import CheckpointMixin
    from src.governance_monitor import UNITARESMonitor
    from src.mcp_handlers.updates import phases
    from src.mcp_handlers.updates.context import UpdateContext

    # 1) Direct CheckpointMixin SQL verification (insert, ownership-enforced lookup,
    #    consumed stamp, and fractional-hour prune):
    executed_sql: list[tuple[str, tuple]] = []
    stored_row: dict | None = None

    class _FakePredConn:
        async def execute(self, sql, *args):
            nonlocal stored_row
            executed_sql.append((sql, args))
            if "INSERT INTO core.tactical_predictions" in sql:
                stored_row = {
                    "prediction_id": args[0],
                    "agent_id": args[1],
                    "checkpoint_id": args[2],
                    "prediction_role": args[3],
                    "evidence_row_index": args[4],
                    "confidence": args[5],
                    "decision_action": args[6],
                    "created_at": args[7],
                    "expires_at": args[8],
                    "consumed_at": None,
                    "consumed_outcome_id": None,
                    "is_expired": False,
                }
            elif "UPDATE core.tactical_predictions" in sql and stored_row is not None:
                if stored_row["agent_id"] == args[0] and stored_row["prediction_id"] == args[1]:
                    stored_row["consumed_at"] = datetime.now(timezone.utc)
                    stored_row["consumed_outcome_id"] = args[2]

        async def fetchrow(self, sql, *args):
            executed_sql.append((sql, args))
            if stored_row and stored_row["prediction_id"] == args[0]:
                return stored_row
            return None

        async def fetchval(self, sql, *args):
            executed_sql.append((sql, args))
            return 3

    class _Backend(CheckpointMixin):
        @asynccontextmanager
        async def acquire(self):
            yield _FakePredConn()

    backend = _Backend()
    cp_uuid = str(uuid.uuid4())
    oid_uuid = str(uuid.uuid4())
    assert await backend.record_tactical_prediction(
        prediction_id="pred-sql-1",
        agent_id="agent-owner",
        confidence=0.74,
        decision_action="proceed",
        checkpoint_id=cp_uuid,
        ttl_seconds=1800.0,
        prediction_role="evidence_row",
        evidence_row_index=2,
    ) is True
    # Rejects NaN / out-of-range confidence before touching SQL:
    assert await backend.record_tactical_prediction(
        prediction_id="pred-nan",
        agent_id="agent-owner",
        confidence=float("nan"),
    ) is False
    # Ownership enforced on lookup:
    assert await backend.lookup_tactical_prediction(
        agent_id="agent-intruder", prediction_id="pred-sql-1"
    ) is None
    found = await backend.lookup_tactical_prediction(
        agent_id="agent-owner", prediction_id="pred-sql-1"
    )
    assert found is not None
    assert found["confidence"] == pytest.approx(0.74)
    assert found["prediction_role"] == "evidence_row"
    assert found["evidence_row_index"] == 2
    assert found["consumed"] is False
    assert await backend.mark_tactical_prediction_consumed(
        agent_id="agent-owner", prediction_id="pred-sql-1", outcome_id=oid_uuid
    ) is True
    found_after = await backend.lookup_tactical_prediction(
        agent_id="agent-owner", prediction_id="pred-sql-1"
    )
    assert found_after is not None and found_after["consumed"] is True
    assert found_after["consumed_outcome_id"] == oid_uuid
    assert await backend.prune_expired_tactical_predictions(retention_hours=0.5) == 3
    assert executed_sql[-1][1] == (1800.0,)

    # 2) Assessed path (execute_locked_update) + Phase-5 evidence_row mints persist durably:
    monkeypatch.delenv("UNITARES_CHECKIN_ASSESSOR", raising=False)
    monkeypatch.setenv("UNITARES_PHASE5_EVIDENCE_WRITE", "shadow")
    fake_db = _InMemoryTacticalPredictionDB()
    fake_db.checkpoints.add(cp_uuid)
    mon = UNITARESMonitor("agent-assessed", load_state=False)
    assessed_pid = mon.register_tactical_prediction(
        0.88, decision_action="proceed", checkpoint_id=cp_uuid
    )

    async def fake_process_update(**_kw):
        return {"prediction_id": assessed_pid, "decision": {"action": "proceed"}}

    fake_mcp = SimpleNamespace(
        monitors={"agent-assessed": mon},
        agent_metadata={},
        process_update_authenticated_async=fake_process_update,
    )
    ctx = UpdateContext(
        agent_id="agent-assessed",
        agent_uuid="agent-assessed",
        arguments={"confidence": 0.88},
        agent_state={"response_text": "ran tests"},
    )
    ctx.mcp_server = fake_mcp
    ctx.confidence = 0.88
    ctx.api_key = "k"
    ctx.response_text = "ran tests"
    ctx.task_type = "testing"
    ctx.checkpoint_receipt = SimpleNamespace(checkpoint_id=cp_uuid, replayed=False)
    ctx.recent_tool_results = [
        {"tool": "pytest", "kind": "test", "exit_code": 0, "summary": "all green"}
    ]

    with (
        patch("src.db.get_db", return_value=fake_db),
        patch("src.outcomes._get_monitor_runtime", return_value=fake_mcp),
        patch.object(phases, "_ensure_registered_agent", AsyncMock(return_value=None)),
        patch.object(phases, "_update_thread_identity", AsyncMock(return_value=None)),
        patch("src.agent_behavioral_baseline.ensure_baseline_loaded", AsyncMock(return_value=MagicMock())),
        patch("src.agent_behavioral_baseline.compute_anomaly_entropy", return_value=0.0),
        patch("src.mcp_handlers.shared.get_mcp_server", return_value=fake_mcp),
    ):
        assert await phases.execute_locked_update(ctx) is None
        await phases._post_update_phase5_evidence(ctx)

    assert fake_db.predictions[assessed_pid]["prediction_role"] == "advertised"
    assert fake_db.predictions[assessed_pid]["checkpoint_id"] == cp_uuid
    ev_rows = [
        r for r in fake_db.predictions.values() if r["prediction_role"] == "evidence_row"
    ]
    assert len(ev_rows) == 1
    assert ev_rows[0]["evidence_row_index"] == 0
    assert ev_rows[0]["consumed_at"] is not None

    # 3) Assessed server restart where monitor exists in memory without the prior
    #    prediction snapshot: durable lookup must recover assessed_pid cleanly,
    #    and a transient lookup failure must return retryable DB_ERROR without
    #    claiming the prediction_id in audit.outcome_prediction_bindings!
    mp._AGENT_PREDICTIONS.clear()
    mp._NEUTRAL_PREDICTIONS.clear()
    post_restart_mon = UNITARESMonitor("agent-assessed", load_state=False)
    fake_mcp_after_restart = SimpleNamespace(
        monitors={"agent-assessed": post_restart_mon},
        agent_metadata={},
    )

    orig_lookup = fake_db.lookup_tactical_prediction

    async def _flaky_lookup(**kwargs):
        raise RuntimeError("simulated transient connection drop")

    fake_db.lookup_tactical_prediction = _flaky_lookup
    with (
        patch("src.db.get_db", return_value=fake_db),
        patch("src.outcomes._get_monitor_runtime", return_value=fake_mcp_after_restart),
        patch("src.mcp_handlers.shared.get_mcp_server", return_value=fake_mcp_after_restart),
    ):
        # Phase-5 evidence with an explicit prediction_id hitting DB_ERROR must
        # append a warning and report failed:shadow rather than recorded:shadow:
        err_ctx = UpdateContext(
            agent_id="agent-assessed",
            agent_uuid="agent-assessed",
            arguments={},
        )
        err_ctx.mcp_server = fake_mcp_after_restart
        err_ctx.monitor = post_restart_mon
        err_ctx.result = {"decision": {"action": "proceed"}}
        err_ctx.recent_tool_results = [
            {
                "tool": "pytest",
                "kind": "test",
                "exit_code": 0,
                "summary": "ok",
                "prediction_id": assessed_pid,
            }
        ]
        await phases._post_update_phase5_evidence(err_ctx)
        assert err_ctx.result["evidence_status"] == "failed:shadow"
        assert any("evidence record failed" in w for w in err_ctx.warnings)
        assert ("agent-assessed", assessed_pid) not in fake_db.bindings

        # Mixed Phase-5 batch (one unbound item succeeds, one explicit prediction_id
        # hits DB_ERROR) reports `recorded:shadow:partial` and still records
        # `tool_results_recorded: True` in `build_pending_checkin_observation`:
        from src.checkin_experiment import build_pending_checkin_observation

        mixed_ctx = UpdateContext(
            agent_id="agent-assessed",
            agent_uuid=str(uuid.uuid4()),
            arguments={
                "recent_tool_results": [
                    {"tool": "ruff", "kind": "lint", "exit_code": 0, "summary": "clean"},
                    {
                        "tool": "pytest",
                        "kind": "test",
                        "exit_code": 0,
                        "summary": "ok",
                        "prediction_id": assessed_pid,
                    },
                ]
            },
        )
        mixed_ctx.mcp_server = fake_mcp_after_restart
        mixed_ctx.monitor = post_restart_mon
        mixed_ctx.confidence = 0.88
        mixed_ctx.result = {"decision": {"action": "proceed"}}
        mixed_ctx.recent_tool_results = list(mixed_ctx.arguments["recent_tool_results"])
        await phases._post_update_phase5_evidence(mixed_ctx)
        assert mixed_ctx.result["evidence_status"] == "recorded:shadow:partial"
        assert any("evidence record failed for tool=pytest" in w for w in mixed_ctx.warnings)
        obs = build_pending_checkin_observation(mixed_ctx)
        assert obs is not None and obs.tool_results_recorded is True
        assert ("agent-assessed", assessed_pid) not in fake_db.bindings

        transient_err = await record_outcome(
            {
                "agent_id": "agent-assessed",
                "outcome_type": "test_passed",
                "is_bad": False,
                "prediction_id": assessed_pid,
                "verification_source": "external_signal",
                _TRUSTED_INGESTION_KEY: True,
            }
        )
        assert transient_err["error_code"] == "DB_ERROR"
        assert ("agent-assessed", assessed_pid) not in fake_db.bindings
        assert fake_db.predictions[assessed_pid]["consumed_at"] is None

        # Restore DB lookup and retry: the valid forecast now binds cleanly!
        fake_db.lookup_tactical_prediction = orig_lookup
        recovered = await record_outcome(
            {
                "agent_id": "agent-assessed",
                "outcome_type": "test_passed",
                "is_bad": False,
                "prediction_id": assessed_pid,
                "verification_source": "external_signal",
                _TRUSTED_INGESTION_KEY: True,
            }
        )
        assert recovered["prediction_binding"] == "registry"
        assert recovered["prediction_source"] == "registry"
        assert recovered["calibration_excluded"] is False
        assessed_detail = fake_db.bindings[("agent-assessed", assessed_pid)]["detail"]
        assert assessed_detail["reported_confidence"] == pytest.approx(0.88)
        assert assessed_detail["checkpoint_id"] == cp_uuid

    # 4) Periodic tactical prediction cleanup pass runs and is registered in
    #    start_all_background_tasks on both assessed and no-assessor servers:
    from src import background_tasks as bg_tasks

    expired_unconsumed = str(uuid.uuid4())
    await fake_db.record_tactical_prediction(
        prediction_id=expired_unconsumed,
        agent_id="agent-assessed",
        confidence=0.61,
        checkpoint_id=cp_uuid,
        ttl_seconds=10.0,
        created_at_epoch=(datetime.now(timezone.utc) - timedelta(days=9)).timestamp(),
    )
    with patch("src.db.get_db", return_value=fake_db):
        pruned = await bg_tasks._tactical_prediction_cleanup_pass(retention_hours=168.0)
    assert pruned == 1
    assert expired_unconsumed not in fake_db.predictions

    for mode in ("eisv", "none"):
        monkeypatch.setenv("UNITARES_CHECKIN_ASSESSOR", mode)
        registered: list[str] = []

        def _capture(coro, name=None):
            registered.append(name)
            coro.close()
            return MagicMock()

        with patch.object(bg_tasks, "_supervised_create_task", _capture):
            bg_tasks.start_all_background_tasks(set_ready=lambda: None)
        assert "tactical_prediction_cleanup" in registered
