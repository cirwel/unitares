"""Stage C.1 measurement-only shadows: host-execution sibling trace and EWMA baseline variance."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src import runtime_observations as ro
from src.agent_behavioral_baseline import (
    DEFAULT_EWMA_VARIANCE_ALPHA,
    AgentBehavioralBaseline,
    EwmaVarianceShadow,
)
from src.behavioral_state import BASELINE_WARMUP_UPDATES, BehavioralEISV


def test_host_execution_trace_partitions_faults_probes_and_thrash_cleanly():
    # 1. Exact partition: invocation_faults + single_pass_evaluative + repeat_thrash == marked_errors
    trace = ro.classify_tool_outcome_window(
        tool_calls=20,
        marked_errors=7,
        not_executed=2,
        repeated_failures=4,
        unknown_status=0,
        lower_bound=False,
        turns_recorded=3,
        window_hours=1,
    )
    assert trace["schema"] == ro.HOST_EXECUTION_TRACE_SCHEMA
    assert trace["mode"] == "measurement_only"
    assert trace["policy_applied"] is False
    assert trace["blended_into_eisv"] is False
    assert trace["complete"] is True
    assert trace["executed_calls"] == 18
    assert trace["executed_errors"] == 5
    assert trace["invocation_faults"] == 2
    assert trace["repeat_failure_thrash"] == 4
    assert trace["single_pass_evaluative_errors"] == 1
    assert (
        trace["invocation_faults"]
        + trace["single_pass_evaluative_errors"]
        + trace["repeat_failure_thrash"]
        == trace["marked_errors"]
    )
    assert trace["thrash_share_of_executed_errors"] == pytest.approx(0.8)
    assert trace["invocation_fault_share_of_errors"] == pytest.approx(2 / 7, abs=1e-4)
    assert trace["dominant_regime"] == "repeat_failure_thrash"

    # 2. Normal diagnostic / negative-search probes without repeat thrash -> evaluative_probe
    probe_trace = ro.classify_tool_outcome_window(
        tool_calls=12,
        marked_errors=3,
        not_executed=0,
        repeated_failures=0,
    )
    assert probe_trace["dominant_regime"] == "evaluative_probe"
    assert probe_trace["thrash_share_of_executed_errors"] == 0.0

    # 3. Unknown statuses with zero marked_errors are NOT mislabeled clean_execution!
    unknown_trace = ro.classify_tool_outcome_window(
        tool_calls=4,
        marked_errors=0,
        not_executed=0,
        repeated_failures=0,
        unknown_status=4,
    )
    assert unknown_trace["dominant_regime"] == "unknown_status_present"

    # 4. Zero turns recorded is unobserved, never clean_execution or idle!
    unobs_trace = ro.classify_tool_outcome_window(
        tool_calls=None,
        marked_errors=None,
        not_executed=None,
        repeated_failures=None,
        turns_recorded=0,
    )
    assert unobs_trace["complete"] is False
    assert unobs_trace["dominant_regime"] == "unobserved"


def test_ewma_variance_shadow_tracks_regime_shift_after_long_stationary_history():
    """After hundreds of stationary updates, expanding Welford mean/std stay anchored
    to the historical regime, whereas EWMA variance shadow adapts to a sustained new
    operating point while leaving live BehavioralEISV.deviation() untouched.
    """
    state = BehavioralEISV()
    # 300 updates around (E=0.82, I=0.84, S=0.14) with mild jitter
    for idx in range(300):
        jitter = 0.015 if (idx % 2 == 0) else -0.015
        state.update(0.82 + jitter, 0.84 + jitter, 0.14)

    assert state.is_baselined is True
    # Sustained regime shift for 60 updates around E=0.58 with tighter local variance (0.003)
    for idx in range(60):
        jitter = 0.003 if (idx % 2 == 0) else -0.003
        state.update(0.58 + jitter, 0.84, 0.14)

    # Expanding Welford mean is still pulled heavily toward 0.82 (>0.75), while EWMA
    # mean has converged close to the new 0.58 operating regime (<0.61).
    shadow = state.build_ewma_variance_shadow()
    assert shadow["schema"] == "ewma_baseline_variance_shadow.v1"
    assert shadow["mode"] == "measurement_only"
    assert shadow["policy_applied"] is False
    assert shadow["alpha"] == pytest.approx(DEFAULT_EWMA_VARIANCE_ALPHA)
    assert shadow["eligible"] is True
    e_axis = shadow["axes"]["E"]
    assert e_axis["welford_mean"] > 0.75
    assert e_axis["ewma_mean"] < 0.61

    # Now inject a sharp drop to E=0.45 from the new 0.58 plateau:
    state.update(0.45, 0.84, 0.14)
    shadow_drop = state.build_ewma_variance_shadow()
    e_drop = shadow_drop["axes"]["E"]
    assert e_drop["welford_z"] is not None
    assert e_drop["ewma_z"] is not None
    # Live deviation() still equals expanding Welford z-score exactly (zero policy actuation)!
    assert round(state.deviation("E"), 4) == e_drop["welford_z"]
    assert round(state.ewma_shadow_deviation("E"), 4) == e_drop["ewma_z"]

    # Round-trip persistence preserves both Welford and EWMA shadow baselines
    # (smoothed scalars round to 4 decimals in to_dict_for_persistence):
    restored = BehavioralEISV.from_dict(state.to_dict_for_persistence())
    restored_shadow = restored.build_ewma_variance_shadow()
    for ax in ("E", "I", "S", "V"):
        assert restored_shadow["axes"][ax]["ewma_count"] == shadow_drop["axes"][ax]["ewma_count"]
        assert restored_shadow["axes"][ax]["ewma_mean"] == shadow_drop["axes"][ax]["ewma_mean"]
        assert restored_shadow["axes"][ax]["ewma_std"] == shadow_drop["axes"][ax]["ewma_std"]
        assert restored_shadow["axes"][ax]["ewma_z"] == pytest.approx(
            shadow_drop["axes"][ax]["ewma_z"], abs=5e-3
        )

    # Signal baseline round-trip preserves parallel _ewma_shadow stats too:
    sig_bl = AgentBehavioralBaseline()
    for v in (0.10, 0.12, 0.09, 0.11, 0.10, 0.45):
        sig_bl.update("complexity_divergence", v)
    sig_restored = AgentBehavioralBaseline.from_dict(sig_bl.to_dict())
    assert sig_restored.ewma_z_score("complexity_divergence", 0.50) == pytest.approx(
        sig_bl.ewma_z_score("complexity_divergence", 0.50)
    )
    # Non-finite values never poison EwmaVarianceShadow:
    ew = EwmaVarianceShadow()
    ew.update(0.5)
    ew.update(float("nan"))
    ew.update(float("inf"))
    assert ew.count == 1
    assert ew.mean == pytest.approx(0.5)


@pytest.mark.asyncio
async def test_post_update_records_ewma_and_host_execution_shadows_in_telemetry():
    from src.mcp_handlers.updates import phases
    from src.mcp_handlers.updates.context import UpdateContext

    beh = BehavioralEISV()
    for _ in range(BASELINE_WARMUP_UPDATES + 2):
        beh.update(0.75, 0.80, 0.18)

    monitor = MagicMock()
    monitor._behavioral_state = beh
    monitor._behavioral_obs_source = "behavioral_sensor"
    monitor.state = SimpleNamespace(
        update_count=40,
        coherence_history=[0.50] * 12,
        E_history=[0.75] * 12,
        I_history=[0.80] * 12,
        S_history=[0.18] * 12,
        V_history=[-0.05] * 12,
    )

    host_trace = ro.classify_tool_outcome_window(
        tool_calls=9,
        marked_errors=3,
        not_executed=1,
        repeated_failures=2,
        turns_recorded=2,
        window_hours=1,
    )
    ctx = UpdateContext(
        agent_id="agent-c1-shadow",
        agent_uuid="agent-c1-shadow",
        arguments={"confidence": 0.75},
        monitor=monitor,
        health_status=SimpleNamespace(value="healthy"),
        metrics_dict={"E": 0.75, "I": 0.80, "S": 0.18, "V": -0.05, "coherence": 0.50},
        result={
            "timestamp": "2026-12-25T10:00:00+00:00",
            "policy_evaluation": {"action": "proceed", "sub_action": "approve"},
            "enforcement": {"requested": False, "applied": False},
        },
        agent_state={
            "_host_execution_sibling_trace": host_trace,
        },
    )
    ctx.mcp_server = MagicMock()

    with patch.object(
        phases.agent_storage, "record_agent_state", new_callable=AsyncMock
    ) as record:
        assert await phases._post_update_record_state(ctx) is True

    persisted = record.await_args.kwargs["eisv_telemetry"]
    candidates = persisted["shadow_ablations"]["candidates"]
    assert candidates["ewma_baseline_variance"]["policy_applied"] is False
    assert candidates["ewma_baseline_variance"]["eligible"] is True
    assert candidates["host_execution_sibling_trace"]["policy_applied"] is False
    assert candidates["host_execution_sibling_trace"]["blended_into_eisv"] is False
    assert candidates["host_execution_sibling_trace"]["dominant_regime"] == "repeat_failure_thrash"
