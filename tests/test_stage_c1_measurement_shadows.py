"""Stage C.1 measurement-only shadows: host-execution sibling trace and EWMA baseline variance."""

from __future__ import annotations

import asyncio
import statistics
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


def test_host_execution_trace_partitions_faults_first_occurrences_thrash_and_coverage():
    # 1. Exact partition: invocation_faults + first_occurrence_executed_errors + repeat_thrash == marked_errors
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
    assert trace["availability"] == "recorded"
    assert trace["complete"] is True
    assert trace["executed_calls"] == 18
    assert trace["executed_errors"] == 5
    assert trace["invocation_faults"] == 2
    assert trace["repeat_failure_thrash"] == 4
    assert trace["first_occurrence_executed_errors"] == 1
    assert (
        trace["invocation_faults"]
        + trace["first_occurrence_executed_errors"]
        + trace["repeat_failure_thrash"]
        == trace["marked_errors"]
    )
    assert trace["thrash_share_of_executed_errors"] == pytest.approx(0.8)
    assert trace["invocation_fault_share_of_errors"] == pytest.approx(2 / 7, abs=1e-4)
    assert trace["dominant_regime"] == "repeat_failure_thrash"

    # 2. First-occurrence errors without repeat thrash vs mixed executed errors:
    probe_trace = ro.classify_tool_outcome_window(
        tool_calls=12,
        marked_errors=3,
        not_executed=0,
        repeated_failures=0,
        unknown_status=0,
    )
    assert probe_trace["dominant_regime"] == "first_occurrence_errors"
    assert probe_trace["thrash_share_of_executed_errors"] == 0.0

    mixed_trace = ro.classify_tool_outcome_window(
        tool_calls=12,
        marked_errors=5,
        not_executed=0,
        repeated_failures=1,
        unknown_status=0,
    )
    assert mixed_trace["first_occurrence_executed_errors"] == 4
    assert mixed_trace["repeat_failure_thrash"] == 1
    assert mixed_trace["dominant_regime"] == "mixed_executed_errors"

    # 3. Missing unknown_status (omitted by older producers) is NEVER labelled clean_execution!
    omitted_unknown_trace = ro.classify_tool_outcome_window(
        tool_calls=4,
        marked_errors=0,
        not_executed=0,
        repeated_failures=0,
        unknown_status=None,
    )
    assert omitted_unknown_trace["dominant_regime"] == "unverified_status_coverage"

    # Proven zero unknown statuses IS labelled clean_execution (only when not lower_bound!):
    clean_trace = ro.classify_tool_outcome_window(
        tool_calls=4,
        marked_errors=0,
        not_executed=0,
        repeated_failures=0,
        unknown_status=0,
    )
    assert clean_trace["complete"] is True
    assert clean_trace["dominant_regime"] == "clean_execution"

    # Truncated / cut windows (`lower_bound=True`) are incomplete minimums, NEVER clean_execution or idle!
    trunc_zero_err = ro.classify_tool_outcome_window(
        tool_calls=4,
        marked_errors=0,
        not_executed=0,
        repeated_failures=0,
        unknown_status=0,
        lower_bound=True,
    )
    assert trunc_zero_err["complete"] is False
    assert trunc_zero_err["lower_bound"] is True
    assert trunc_zero_err["tool_calls"] == 4
    assert trunc_zero_err["dominant_regime"] == "truncated_lower_bound"

    trunc_idle = ro.classify_tool_outcome_window(
        tool_calls=0,
        marked_errors=0,
        not_executed=0,
        repeated_failures=0,
        unknown_status=0,
        lower_bound=True,
    )
    assert trunc_idle["complete"] is False
    assert trunc_idle["dominant_regime"] == "truncated_lower_bound"

    # Mixed window where one turn had unknown_status=4 and another omitted it preserves unknown_status_present:
    mixed_unknown_trace = ro.classify_tool_outcome_window(
        tool_calls=7,
        marked_errors=0,
        not_executed=0,
        repeated_failures=0,
        unknown_status=None,
        unknown_status_lower_bound=4,
    )
    assert mixed_unknown_trace["dominant_regime"] == "unknown_status_present"
    assert mixed_unknown_trace["unknown_status_lower_bound"] == 4

    # 4. Zero turns recorded is empty_window / unobserved:
    unobs_trace = ro.classify_tool_outcome_window(
        tool_calls=None,
        marked_errors=None,
        not_executed=None,
        repeated_failures=None,
        turns_recorded=0,
        availability="empty_window",
    )
    assert unobs_trace["complete"] is False
    assert unobs_trace["dominant_regime"] == "unobserved"


def test_ewma_variance_shadow_is_unbiased_at_small_n_and_gates_cold_migrated_z():
    """Finite-sample bias correction prevents n=5 variance underestimation, and
    build_ewma_variance_shadow gates ewma_z / z_delta on BASELINE_WARMUP_UPDATES
    EWMA samples so a mature lean-DB restore without history never emits cold-start
    z_delta artifacts.
    """
    # 1) Monte-Carlo check at n=5: bias-corrected EWMA variance tracks true sigma^2 (~0.04)
    #    within tolerance rather than ~0.33 * sigma^2.
    import random

    rng = random.Random(42)
    sample_vars = []
    for _ in range(400):
        ew = EwmaVarianceShadow(alpha=0.05)
        for _ in range(5):
            ew.update(rng.gauss(0.5, 0.2))
        sample_vars.append(ew.variance)
    assert statistics.fmean(sample_vars) == pytest.approx(0.04, rel=0.12)

    # 2) Mature lean-DB restore without ewma_baseline_stats or historieswithholds ewma_z
    #    until BASELINE_WARMUP_UPDATES new EWMA readings accumulate:
    mature = BehavioralEISV()
    for idx in range(35):
        mature.update(0.75 + (0.01 if idx % 2 == 0 else -0.01), 0.80, 0.15)
    lean_legacy_blob = mature.to_dict_for_persistence()
    lean_legacy_blob.pop("ewma_baseline_stats")
    restored_legacy = BehavioralEISV.from_dict(lean_legacy_blob)
    assert restored_legacy.is_baselined is True
    for _ in range(5):
        restored_legacy.update(0.74, 0.80, 0.15)
    early_shadow = restored_legacy.build_ewma_variance_shadow()
    assert early_shadow["axes"]["E"]["ewma_count"] == 5
    assert early_shadow["axes"]["E"]["ewma_warm"] is False
    assert early_shadow["axes"]["E"]["ewma_z"] is None
    assert early_shadow["axes"]["E"]["z_delta"] is None

    # 3) Long-lived regime shift tracking & round-trip persistence:
    state = BehavioralEISV()
    for idx in range(300):
        jitter = 0.015 if (idx % 2 == 0) else -0.015
        state.update(0.82 + jitter, 0.84 + jitter, 0.14)
    for idx in range(60):
        jitter = 0.003 if (idx % 2 == 0) else -0.003
        state.update(0.58 + jitter, 0.84, 0.14)
    state.update(0.45, 0.84, 0.14)

    shadow_drop = state.build_ewma_variance_shadow()
    e_drop = shadow_drop["axes"]["E"]
    assert e_drop["welford_mean"] > 0.75
    assert e_drop["ewma_mean"] < 0.61
    assert e_drop["ewma_warm"] is True
    assert round(state.deviation("E"), 4) == e_drop["welford_z"]
    assert round(state.ewma_shadow_deviation("E"), 4) == e_drop["ewma_z"]

    restored = BehavioralEISV.from_dict(state.to_dict_for_persistence())
    restored_shadow = restored.build_ewma_variance_shadow()
    for ax in ("E", "I", "S", "V"):
        assert restored_shadow["axes"][ax]["ewma_count"] == shadow_drop["axes"][ax]["ewma_count"]
        assert restored_shadow["axes"][ax]["ewma_mean"] == shadow_drop["axes"][ax]["ewma_mean"]
        assert restored_shadow["axes"][ax]["ewma_std"] == shadow_drop["axes"][ax]["ewma_std"]
        assert restored_shadow["axes"][ax]["ewma_z"] == pytest.approx(
            shadow_drop["axes"][ax]["ewma_z"], abs=5e-3
        )

    sig_bl = AgentBehavioralBaseline()
    for v in (0.10, 0.12, 0.09, 0.11, 0.10, 0.45):
        sig_bl.update("complexity_divergence", v)
    sig_restored = AgentBehavioralBaseline.from_dict(sig_bl.to_dict())
    assert sig_restored.ewma_z_score("complexity_divergence", 0.50) == pytest.approx(
        sig_bl.ewma_z_score("complexity_divergence", 0.50)
    )


@pytest.mark.asyncio
async def test_prepare_and_post_update_wire_host_trace_timeout_errors_and_empty_windows(
    monkeypatch: pytest.MonkeyPatch,
):
    from src.mcp_handlers.updates import phases
    from src.mcp_handlers.updates.context import UpdateContext

    # 1) Mixed window via read_tool_outcomes -> _prepare_behavioral_sensor_inputs -> _post_update_record_state:
    rows = [
        {
            "timestamp": "2026-12-25T09:59:00+00:00",
            "details": {
                "tool_delta": 5,
                "tool_error_delta": 3,
                "tool_not_executed_delta": 1,
                "repeat_failure_delta": 2,
                "tool_unknown_status_delta": 0,
                "window_truncated": False,
            },
        }
    ]
    monkeypatch.setattr(
        "src.audit_db.query_audit_events_async",
        AsyncMock(return_value=rows),
    )

    beh = BehavioralEISV()
    for _ in range(BASELINE_WARMUP_UPDATES + 2):
        beh.update(0.75, 0.80, 0.18)

    monitor = MagicMock()
    monitor._behavioral_state = beh
    monitor._behavioral_obs_source = "behavioral_sensor"
    monitor._needs_hydration = True
    monitor.state = SimpleNamespace(
        update_count=40,
        coherence_history=[0.50] * 12,
        E_history=[0.75] * 12,
        I_history=[0.80] * 12,
        S_history=[0.18] * 12,
        V_history=[-0.05] * 12,
    )

    mcp_server = MagicMock()
    mcp_server.monitors = {"agent-c1-shadow": monitor}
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
        agent_state={},
    )
    ctx.mcp_server = mcp_server

    with patch("src.db.get_db", return_value=None):
        await phases._prepare_behavioral_sensor_inputs(ctx, mcp_server)

    assert ctx.agent_state["_host_execution_sibling_trace"]["availability"] == "recorded"
    assert ctx.agent_state["_host_execution_sibling_trace"]["dominant_regime"] == "repeat_failure_thrash"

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

    # 2) Empty window vs DB query error vs timeout are each explicitly distinguished:
    monkeypatch.setattr("src.audit_db.query_audit_events_async", AsyncMock(return_value=[]))
    st_empty: dict = {}
    await ro.ensure_host_execution_sibling_trace_async("agent-empty", st_empty)
    assert st_empty["_host_execution_sibling_trace"]["availability"] == "empty_window"
    assert st_empty["_host_execution_sibling_trace"]["dominant_regime"] == "unobserved"

    monkeypatch.setattr(
        "src.audit_db.query_audit_events_async",
        AsyncMock(side_effect=RuntimeError("db down")),
    )
    st_err: dict = {}
    await ro.ensure_host_execution_sibling_trace_async("agent-err", st_err)
    assert st_err["_host_execution_sibling_trace"]["availability"] == "unavailable:query_error:RuntimeError"
    assert st_err["_host_execution_sibling_trace"]["dominant_regime"] == "unavailable"

    async def slow_query(**_kw):
        await asyncio.sleep(0.2)
        return []

    monkeypatch.setattr("src.audit_db.query_audit_events_async", slow_query)
    st_timeout: dict = {}
    await ro.ensure_host_execution_sibling_trace_async(
        "agent-slow", st_timeout, timeout_seconds=0.02
    )
    assert st_timeout["_host_execution_sibling_trace"]["availability"] == "unavailable:timeout"
    assert st_timeout["_host_execution_sibling_trace"]["dominant_regime"] == "unavailable"
    # Drain agent-slow's shielded background task before testing shielding & backpressure:
    await asyncio.gather(*list(ro._inflight_host_trace_tasks), return_exceptions=True)
    await asyncio.sleep(0)
    assert len(ro._inflight_host_trace_tasks) == 0

    # Verify shielded task is NOT cancelled mid-acquire (preventing pool leaks!):
    cancelled_inside = False
    cleanup_finished = asyncio.Event()

    async def uncancelable_pool_Simulation(**_kw):
        nonlocal cancelled_inside
        try:
            await asyncio.sleep(0.05)
            return []
        except asyncio.CancelledError:
            cancelled_inside = True
            raise
        finally:
            cleanup_finished.set()

    monkeypatch.setattr("src.audit_db.query_audit_events_async", uncancelable_pool_Simulation)
    st_shield: dict = {}
    await ro.ensure_host_execution_sibling_trace_async(
        "agent-shield", st_shield, timeout_seconds=0.01
    )
    assert st_shield["_host_execution_sibling_trace"]["availability"] == "unavailable:timeout"
    await asyncio.wait_for(cleanup_finished.wait(), timeout=1.0)
    await asyncio.gather(*list(ro._inflight_host_trace_tasks), return_exceptions=True)
    await asyncio.sleep(0)
    assert cancelled_inside is False
    assert len(ro._inflight_host_trace_tasks) == 0

    # Verify MAX_INFLIGHT_HOST_TRACE_TASKS backpressure cap and automatic slot recovery:
    release_gate = asyncio.Event()

    async def gated_query(**_kw):
        await release_gate.wait()
        return []

    monkeypatch.setattr("src.audit_db.query_audit_events_async", gated_query)
    for idx in range(ro.MAX_INFLIGHT_HOST_TRACE_TASKS):
        st_slot: dict = {}
        await ro.ensure_host_execution_sibling_trace_async(
            f"agent-cap-{idx}", st_slot, timeout_seconds=0.005
        )
        assert st_slot["_host_execution_sibling_trace"]["availability"] == "unavailable:timeout"
    assert len(ro._inflight_host_trace_tasks) == ro.MAX_INFLIGHT_HOST_TRACE_TASKS

    st_bp: dict = {}
    await ro.ensure_host_execution_sibling_trace_async(
        "agent-cap-overflow", st_bp, timeout_seconds=0.05
    )
    assert st_bp["_host_execution_sibling_trace"]["availability"] == "unavailable:backpressure"

    release_gate.set()
    await asyncio.gather(*list(ro._inflight_host_trace_tasks), return_exceptions=True)
    await asyncio.sleep(0)
    assert len(ro._inflight_host_trace_tasks) == 0

    # Once in-flight tasks drain, normal reads succeed again (`discard` verified):
    st_recovered: dict = {}
    await ro.ensure_host_execution_sibling_trace_async(
        "agent-cap-recovered", st_recovered, timeout_seconds=0.25
    )
    assert st_recovered["_host_execution_sibling_trace"]["availability"] == "empty_window"

    # 2b) Multi-row read_tool_outcomes mixed status coverage (one turn reports unknown=4,
    #     older turn omits unknown_status) aggregates unknown_status=None while preserving
    #     execution_trace.unknown_status_lower_bound == 4 and unknown_status_present!
    mixed_rows = [
        {
            "timestamp": "2026-12-25T09:59:00+00:00",
            "details": {
                "tool_delta": 4,
                "tool_error_delta": 0,
                "tool_not_executed_delta": 0,
                "repeat_failure_delta": 0,
                "tool_unknown_status_delta": 4,
                "window_truncated": False,
            },
        },
        {
            "timestamp": "2026-12-25T09:58:00+00:00",
            "details": {
                "tool_delta": 3,
                "tool_error_delta": 0,
                "tool_not_executed_delta": 0,
                "repeat_failure_delta": 0,
                "window_truncated": False,
            },
        },
    ]
    monkeypatch.setattr(
        "src.audit_db.query_audit_events_async",
        AsyncMock(return_value=mixed_rows),
    )
    mixed_out = await ro.read_tool_outcomes("agent-mixed")
    assert mixed_out["unknown_status"] is None
    assert mixed_out["execution_trace"]["unknown_status_lower_bound"] == 4
    assert mixed_out["execution_trace"]["dominant_regime"] == "unknown_status_present"

    # 3) Physical sensor check-ins (`sensor_eisv` already present) skip the audit query completely:
    boom = AsyncMock(side_effect=AssertionError("must not query audit DB for physical sensor"))
    monkeypatch.setattr("src.audit_db.query_audit_events_async", boom)
    ctx_phys = UpdateContext(
        agent_id="agent-phys",
        agent_uuid="agent-phys",
        arguments={},
        agent_state={"sensor_eisv": {"E": 0.7, "I": 0.8, "S": 0.1}},
    )
    await phases._prepare_behavioral_sensor_inputs(ctx_phys, mcp_server)
    assert "_host_execution_sibling_trace" not in ctx_phys.agent_state
    assert boom.await_count == 0
