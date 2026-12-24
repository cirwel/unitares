"""Phase 1 (migration 038): verify the 4 direct callers of db.record_outcome_event
in src/mcp_handlers/updates/phases.py pass verification_source with the honest
classification per site. The MCP-tool path is covered by the existing schema
contract test (test_pydantic_schemas.py), Phase-5 evidence iteration by
test_phases_phase5_evidence.py, dialectic by test_dialectic_outcome_events.py.

Per-site classifications (using v1 enum):
  cirs_resonance        → server_observation (Sentinel telemetry-driven)
  task_completed        → agent_reported_tool_result (regex on response_text)
  task_failed           → agent_reported_tool_result (regex on response_text)
  trajectory_validated  → server_observation (computed from ctx.result)

Architect council 2026-05-19 flagged the existing 3-value enum as conflating
source / claimant / strength axes; v2 redesign is tracked separately in
project_outcome-verification-taxonomy-redesign. These tests pin the v1
classifications so the v2 work can be a deliberate motion, not silent drift.
"""
import json
import sys
from pathlib import Path
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

from tests.helpers import make_agent_meta, make_mock_server, make_monitor
from src.db.mixins.tool_usage import ToolUsageMixin
from src.mcp_handlers.updates.context import UpdateContext


def _make_ctx(*, result_extra=None, response_text="did some work", complexity=0.5):
    """UpdateContext stub shaped to drive execute_post_update_effects through
    the 4 direct emitters. Mirrors _make_ctx in test_phases_phase5_evidence.py."""
    agent_id = "test-agent-uuid"
    meta = make_agent_meta(status="active", total_updates=3)
    monitor = make_monitor(
        coherence=0.55,
        coherence_history=[0.52, 0.55],
        E_history=[0.70, 0.71],
        V_history=[0.0, 0.0],
        mean_risk=0.3,
    )
    monitor.state.decision_history = []
    monitor.state.regime_history = []
    monitor.state.I_history = [0.6, 0.61]
    monitor.state.S_history = [0.2, 0.21]
    monitor._consecutive_high_drift = 0
    monitor.adaptive_governor = None
    server = make_mock_server(
        agent_metadata={agent_id: meta},
        monitors={agent_id: monitor},
    )
    ctx = UpdateContext(
        arguments={
            "response_text": response_text,
            "complexity": complexity,
            "confidence": 0.8,
            "client_session_id": "sess-1",
        },
        mcp_server=server,
    )
    ctx.agent_id = agent_id
    ctx.agent_uuid = agent_id
    ctx.confidence = 0.8
    ctx.response_text = response_text
    ctx.complexity = complexity
    ctx.ethical_drift = [0.0, 0.0, 0.0]
    ctx.task_type = "mixed"
    ctx.monitor = monitor
    ctx.meta = meta
    ctx.api_key = "test-api-key"
    ctx.loop = MagicMock()
    ctx.loop.run_in_executor = AsyncMock(return_value=None)
    base_metrics = {
        "E": 0.70, "I": 0.60, "S": 0.20, "V": 0.0,
        "phi": 0.5, "verdict": "continue", "coherence": 0.55,
        "regime": "EXPLORATION", "risk_score": 0.3,
    }
    result = {"metrics": dict(base_metrics), "decision": {"action": "proceed"}, "behavioral": {}}
    if result_extra:
        result.update(result_extra)
    ctx.result = result
    ctx.metrics_dict = result["metrics"]
    ctx.risk_score = 0.3
    ctx.coherence = 0.55
    ctx.recent_tool_results = []
    ctx.outcome_event_id = None
    ctx.cirs_alert = None
    ctx.cirs_state_announce = None
    ctx.previous_void_active = False
    return ctx


def _make_patch_stack(ctx, db):
    """Stub everything execute_post_update_effects touches except DB and ctx."""
    stack = ExitStack()
    stack.enter_context(patch("src.db.get_db", return_value=db))
    storage = MagicMock()
    storage.record_agent_state = AsyncMock()
    stack.enter_context(patch("src.mcp_handlers.updates.phases.agent_storage", storage))
    stack.enter_context(patch("src.mcp_handlers.updates.post_update_helpers.agent_storage", storage))
    ctx.mcp_server.process_mgr.write_heartbeat = MagicMock()
    stack.enter_context(patch(
        "src.agent_behavioral_baseline.get_agent_behavioral_baseline",
        return_value=MagicMock(),
    ))
    stack.enter_context(patch("src.agent_behavioral_baseline.schedule_baseline_save"))
    stack.enter_context(patch(
        "src.agent_profile.get_agent_profile",
        return_value=SimpleNamespace(total_updates=1, record_checkin=MagicMock()),
    ))
    stack.enter_context(patch("src.agent_profile.save_profile_to_postgres", new=AsyncMock()))
    stack.enter_context(patch(
        "src.tool_usage_tracker.get_tool_usage_tracker",
        return_value=MagicMock(get_usage_stats=MagicMock(
            return_value={"total_calls": 0, "tools": {}, "unique_tools": 0}
        )),
    ))
    stack.enter_context(patch("governance_core.get_baseline_or_none", return_value=None))
    return stack


def _calls_by_type(record_mock):
    by_type = {}
    for call in record_mock.await_args_list:
        ot = call.kwargs.get("outcome_type")
        by_type.setdefault(ot, []).append(call.kwargs)
    return by_type


@pytest.mark.asyncio
async def test_cirs_resonance_emits_server_observation():
    """CIRS resonance is computed server-side from telemetry; not an agent claim."""
    db = MagicMock()
    db.record_outcome_event = AsyncMock(return_value="evt-cirs")
    db.save_agent_baseline = AsyncMock()
    ctx = _make_ctx(result_extra={"cirs": {
        "resonant": True, "oi": 0.5, "flips": 3,
        "trigger": "test", "response_tier": "warn",
    }})
    with _make_patch_stack(ctx, db):
        from src.mcp_handlers.updates.phases import execute_post_update_effects
        await execute_post_update_effects(ctx)
    by_type = _calls_by_type(db.record_outcome_event)
    assert "cirs_resonance" in by_type, by_type
    assert by_type["cirs_resonance"][0].get("verification_source") == "server_observation"


@pytest.mark.asyncio
async def test_task_completed_auto_checkin_emits_agent_reported():
    """Regex inference over agent's own response_text — closest v1-enum match
    is agent_reported_tool_result. Architect council flagged this as zero agent
    agency in the claim; v2 redesign would split into a separate value."""
    db = MagicMock()
    db.record_outcome_event = AsyncMock(return_value="evt-task")
    db.save_agent_baseline = AsyncMock()
    ctx = _make_ctx(response_text="I completed the task and shipped the PR.")
    with _make_patch_stack(ctx, db):
        from src.mcp_handlers.updates.phases import execute_post_update_effects
        await execute_post_update_effects(ctx)
    by_type = _calls_by_type(db.record_outcome_event)
    assert "task_completed" in by_type, by_type
    emitted = by_type["task_completed"][0]
    assert emitted.get("verification_source") == "agent_reported_tool_result"
    assert emitted["outcome_score"] == 1.0
    assert emitted["detail"]["outcome_score_source"] == "agent_reported_completion_label"
    assert emitted["detail"]["coherence_used_for_outcome_score"] is False


@pytest.mark.asyncio
async def test_task_failed_auto_checkin_emits_agent_reported():
    """Same regex mechanism as task_completed, just on failure keywords."""
    db = MagicMock()
    db.record_outcome_event = AsyncMock(return_value="evt-fail")
    db.save_agent_baseline = AsyncMock()
    ctx = _make_ctx(response_text="The deploy failed and the build is broken.")
    with _make_patch_stack(ctx, db):
        from src.mcp_handlers.updates.phases import execute_post_update_effects
        await execute_post_update_effects(ctx)
    by_type = _calls_by_type(db.record_outcome_event)
    assert "task_failed" in by_type, by_type
    emitted = by_type["task_failed"][0]
    assert emitted.get("verification_source") == "agent_reported_tool_result"
    assert emitted["outcome_score"] == 0.0
    assert emitted["detail"]["outcome_score_source"] == "agent_reported_failure_label"
    assert emitted["detail"]["coherence_used_for_outcome_score"] is False


@pytest.mark.asyncio
async def test_trajectory_validated_emits_server_observation():
    """Quality is computed server-side from ctx.result['trajectory_validation'].
    The agent doesn't see or assert the quality value; it's substrate-derived."""
    db = MagicMock()
    db.record_outcome_event = AsyncMock(return_value="evt-traj")
    db.save_agent_baseline = AsyncMock()
    ctx = _make_ctx(result_extra={"trajectory_validation": {
        "quality": 0.85,
        "prev_verdict": "allow",
        "prev_norm": 0.1,
        "current_norm": 0.12,
        "norm_delta": 0.02,
    }})
    with _make_patch_stack(ctx, db):
        from src.mcp_handlers.updates.phases import execute_post_update_effects
        await execute_post_update_effects(ctx)
    by_type = _calls_by_type(db.record_outcome_event)
    assert "trajectory_validated" in by_type, by_type
    assert by_type["trajectory_validated"][0].get("verification_source") == "server_observation"


def test_mixin_record_outcome_event_accepts_verification_source():
    """Mixin signature exposes the parameter; INSERT SQL includes the column.
    Pinning here so a later refactor doesn't silently drop the column from
    the INSERT statement — the failure mode that motivated Phase 1."""
    import inspect
    from src.db.mixins.tool_usage import ToolUsageMixin
    sig = inspect.signature(ToolUsageMixin.record_outcome_event)
    assert "verification_source" in sig.parameters
    src = inspect.getsource(ToolUsageMixin.record_outcome_event)
    assert "INSERT INTO audit.outcome_events" in src
    insert_start = src.index("INSERT INTO audit.outcome_events")
    insert_end = src.index("RETURNING outcome_id")
    insert_block = src[insert_start:insert_end]
    assert "verification_source" in insert_block, (
        "verification_source must appear in the INSERT column list, not just the docstring"
    )


class _FakeAcquire:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _FakeOutcomeConn:
    def __init__(self, effects):
        self.effects = list(effects)
        self.calls = []

    async def fetchval(self, sql, *args):
        self.calls.append((sql, args))
        effect = self.effects.pop(0)
        if isinstance(effect, Exception):
            raise effect
        return effect


class _OutcomeMixinHarness(ToolUsageMixin):
    def __init__(self, conn):
        self.conn = conn

    def acquire(self):
        return _FakeAcquire(self.conn)


@pytest.mark.asyncio
async def test_mixin_retries_legacy_insert_when_verification_source_column_missing():
    conn = _FakeOutcomeConn([
        Exception('column "verification_source" of relation "outcome_events" does not exist'),
        "legacy-outcome-id",
    ])
    db = _OutcomeMixinHarness(conn)

    result = await db.record_outcome_event(
        agent_id="agent-1",
        outcome_type="task_completed",
        is_bad=False,
        verification_source="agent_reported_tool_result",
    )

    assert result == "legacy-outcome-id"
    assert len(conn.calls) == 2
    assert "verification_source" in conn.calls[0][0]
    assert "verification_source" not in conn.calls[1][0]
    legacy_detail = json.loads(conn.calls[1][1][13])
    assert legacy_detail["verification_source"] == "agent_reported_tool_result"


@pytest.mark.asyncio
async def test_mixin_runs_partition_maintenance_once_for_missing_outcome_partition():
    conn = _FakeOutcomeConn([
        Exception('no partition of relation "outcome_events" found for row'),
        '{"outcome_events_current": "Created partition outcome_events_2026_06"}',
        "partition-retry-outcome-id",
    ])
    db = _OutcomeMixinHarness(conn)

    result = await db.record_outcome_event(
        agent_id="agent-1",
        outcome_type="task_completed",
        is_bad=False,
        verification_source="agent_reported_tool_result",
    )

    assert result == "partition-retry-outcome-id"
    assert len(conn.calls) == 3
    assert "verification_source" in conn.calls[0][0]
    assert "SELECT audit.partition_maintenance()" == conn.calls[1][0]
    assert "verification_source" in conn.calls[2][0]


@pytest.mark.asyncio
async def test_mixin_stamps_corroboration_metadata_into_detail():
    conn = _FakeOutcomeConn(["outcome-id"])
    db = _OutcomeMixinHarness(conn)

    result = await db.record_outcome_event(
        agent_id="agent-1",
        outcome_type="task_completed",
        is_bad=False,
        detail={"summary": "I completed the task."},
        verification_source="agent_reported_tool_result",
    )

    assert result == "outcome-id"
    detail = json.loads(conn.calls[0][1][13])
    assert detail["corroboration_grade"] == "claim_only"
    assert detail["evidence_weight"] == 0.10
    assert detail["claim_risk"] == "high"


@pytest.mark.asyncio
async def test_inline_outcome_response_echoes_corroboration_metadata():
    from src.outcomes import record_outcome

    db = MagicMock()
    db.get_latest_eisv_by_agent_id = AsyncMock(return_value=None)
    db.get_latest_confidence_before = AsyncMock(return_value=None)
    db.record_outcome_event = AsyncMock(return_value="outcome-id")

    with patch("src.db.get_db", return_value=db):
        payload = await record_outcome({
            "agent_id": "agent-1",
            "outcome_type": "task_completed",
            "detail": {"summary": "Finished the work."},
            "verification_source": "agent_reported_tool_result",
        })

    assert payload["corroboration_grade"] == "claim_only"
    assert payload["evidence_weight"] == 0.10
    assert payload["claim_risk"] == "high"
    persisted_detail = db.record_outcome_event.await_args.kwargs["detail"]
    assert persisted_detail["corroboration_grade"] == "claim_only"
    assert persisted_detail["eprocess_eligible"] is False
    assert persisted_detail["hard_exogenous"] is False


async def _inline_record(detail):
    from src.outcomes import record_outcome

    db = MagicMock()
    db.get_latest_eisv_by_agent_id = AsyncMock(return_value=None)
    db.get_latest_confidence_before = AsyncMock(return_value=None)
    db.record_outcome_event = AsyncMock(return_value="outcome-id")
    with patch("src.db.get_db", return_value=db):
        payload = await record_outcome({
            "agent_id": "agent-1",
            "outcome_type": "task_completed",
            "detail": detail,
            "verification_source": "agent_reported_tool_result",
        })
    return payload, db.record_outcome_event.await_args.kwargs["detail"]


@pytest.mark.asyncio
async def test_public_record_result_returns_the_hint_but_never_persists_it():
    """End to end through the public path and the friendly envelope, so removing
    the response entry, the envelope lift, or passing the wrong ceiling fails."""
    from src.mcp_handlers.middleware.envelope_step import build_experience_envelope

    payload, persisted = await _inline_record({"summary": "Finished the work."})

    hint = payload["corroboration_hint"]
    assert hint and "pr_url" in hint and "capped at self_report_with_refs" in hint
    assert "corroboration_hint" not in persisted
    env = build_experience_envelope("record_result", "outcome_event", payload)
    assert env["state_summary"]["corroboration_hint"] == hint


@pytest.mark.asyncio
async def test_public_record_result_has_no_hint_once_references_are_present():
    payload, _ = await _inline_record({"pr_url": "https://example.invalid/pr/1"})

    assert payload["corroboration_grade"] == "self_report_with_refs"
    assert payload["corroboration_hint"] is None


# --- EISV outcome-snapshot bridge (Stage-0 population bridge; roadmap §6.3 falsifiability) ---
# External-signal/test outcomes arrive with no EISV, so eisv_* land NULL and the row can
# never join an agent's state for the residual-vs-Phi falsifiability test. These pin the
# bridge that snapshots the agent's latest measured EISV at outcome time.

@pytest.mark.asyncio
async def test_bridge_snapshots_eisv_when_caller_supplies_none():
    """An external_signal outcome with no EISV gets the agent's latest measured
    state snapshotted, so the row becomes joinable for the falsifiability test."""
    conn = _FakeOutcomeConn(["bridged-id"])
    db = _OutcomeMixinHarness(conn)
    db.get_latest_eisv_by_agent_id = AsyncMock(return_value={
        "E": 0.70, "I": 0.60, "S": 0.20, "V": 0.0,
        "phi": 0.50, "verdict": "continue", "coherence": 0.55, "regime": "EXPLORATION",
    })

    result = await db.record_outcome_event(
        agent_id="agent-1",
        outcome_type="test_failed",
        is_bad=True,
        verification_source="external_signal",
    )

    assert result == "bridged-id"
    db.get_latest_eisv_by_agent_id.assert_awaited_once_with("agent-1")
    args = conn.calls[0][1]
    assert args[5] == 0.70   # eisv_e
    assert args[9] == 0.50   # eisv_phi
    detail = json.loads(args[13])
    assert detail["eisv_snapshot_source"] == "outcome_bridge"


@pytest.mark.asyncio
async def test_bridge_no_op_when_agent_has_no_measured_state():
    """Non-instrumented agents (no real EISV) stay NULL — the bridge never fabricates."""
    conn = _FakeOutcomeConn(["null-id"])
    db = _OutcomeMixinHarness(conn)
    db.get_latest_eisv_by_agent_id = AsyncMock(return_value=None)

    result = await db.record_outcome_event(
        agent_id="ephemeral-agent",
        outcome_type="test_failed",
        is_bad=True,
        verification_source="external_signal",
    )

    assert result == "null-id"
    args = conn.calls[0][1]
    assert args[5] is None  # eisv_e stays null
    detail = json.loads(args[13])
    assert "eisv_snapshot_source" not in detail


@pytest.mark.asyncio
async def test_bridge_does_not_override_explicit_eisv():
    """When a caller already carries an EISV snapshot, the bridge stays out of the way."""
    conn = _FakeOutcomeConn(["explicit-id"])
    db = _OutcomeMixinHarness(conn)
    db.get_latest_eisv_by_agent_id = AsyncMock(return_value={"E": 0.99})

    result = await db.record_outcome_event(
        agent_id="agent-1",
        outcome_type="task_completed",
        is_bad=False,
        eisv_e=0.42,
        verification_source="server_observation",
    )

    assert result == "explicit-id"
    db.get_latest_eisv_by_agent_id.assert_not_awaited()
    args = conn.calls[0][1]
    assert args[5] == 0.42  # explicit value preserved, not overridden


# --- Phase-5 shadow isolation (#1320 follow-up): shadow rows persist but must
# not train calibration. Before this guard nothing consumed shadow_write — the
# rows self-graded TOOL_OBSERVED (0.65) via phase5_emitter, exactly the
# training threshold, so "shadow" mode trained calibration at full effect.


def _phase5_detail(**extra):
    detail = {
        "tool": "pytest",
        "summary": "1 passed",
        "kind": "test",
        "exit_code": 0,
        "phase5_emitter": True,
    }
    detail.update(extra)
    return detail


@pytest.mark.asyncio
async def test_phase5_shadow_row_is_calibration_excluded():
    from src.outcomes import record_outcome

    db = MagicMock()
    db.get_latest_eisv_by_agent_id = AsyncMock(return_value=None)
    db.get_latest_confidence_before = AsyncMock(return_value=None)
    db.record_outcome_event = AsyncMock(return_value="outcome-id")

    checker = MagicMock()
    with patch("src.db.get_db", return_value=db), \
         patch("src.calibration.calibration_checker", checker):
        await record_outcome({
            "agent_id": "agent-1",
            "outcome_type": "test_passed",
            "confidence": 0.8,
            "detail": _phase5_detail(shadow_write=True),
            "verification_source": "agent_reported_tool_result",
        })

    persisted_detail = db.record_outcome_event.await_args.kwargs["detail"]
    assert persisted_detail["calibration_excluded"] is True
    assert persisted_detail["hard_exogenous"] is False
    checker.record_prediction.assert_not_called()
    checker.record_tactical_decision.assert_not_called()


@pytest.mark.asyncio
async def test_phase5_enabled_row_does_not_train_calibration():
    """Phase-5 items are the agent's own recent_tool_results, so the emitter
    no longer vouches them: enable mode records and grades them, capped like
    the public path, and they do not train calibration."""
    from src.outcomes import record_outcome

    db = MagicMock()
    db.get_latest_eisv_by_agent_id = AsyncMock(return_value=None)
    db.get_latest_confidence_before = AsyncMock(return_value=None)
    db.record_outcome_event = AsyncMock(return_value="outcome-id")

    checker = MagicMock()
    with patch("src.db.get_db", return_value=db), \
         patch("src.calibration.calibration_checker", checker):
        await record_outcome({
            "agent_id": "agent-1",
            "outcome_type": "test_passed",
            "confidence": 0.8,
            "detail": _phase5_detail(),
            "verification_source": "agent_reported_tool_result",
        })

    persisted_detail = db.record_outcome_event.await_args.kwargs["detail"]
    assert persisted_detail["corroboration_grade"] == "self_report_with_refs"
    assert persisted_detail["hard_exogenous"] is False
    checker.record_prediction.assert_not_called()
    checker.record_tactical_decision.assert_not_called()
