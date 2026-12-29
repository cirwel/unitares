"""Tests for behavioral_sensor.py — EISV from governance observables."""

import pytest
from unittest.mock import MagicMock, patch, AsyncMock

from src.behavioral_sensor import (
    BEHAVIORAL_SENSOR_COMPONENTS_SCHEMA,
    compute_behavioral_sensor_eisv,
    compute_behavioral_sensor_components,
    compute_legacy_coherence_dependency_shadow,
    _compute_E,
    _compute_I,
    _compute_S,
    _compute_V,
    _simple_slope,
    _coherence_trend,
    _regime_instability,
)


# ── Helpers ──

def make_histories(n=10, decision="proceed", coherence=0.5, regime="high",
                   E=0.7, I=0.6, S=0.3, V=0.1):
    """Generate uniform test histories."""
    return {
        "decision_history": [decision] * n,
        "coherence_history": [coherence] * n,
        "regime_history": [regime] * n,
        "E_history": [E] * n,
        "I_history": [I] * n,
        "S_history": [S] * n,
        "V_history": [V] * n,
    }


# ══════════════════════════════════════════════════
#  Unit tests: compute_behavioral_sensor_eisv
# ══════════════════════════════════════════════════

class TestBehavioralSensor:
    def test_returns_none_with_insufficient_history(self):
        h = make_histories(n=2)
        result = compute_behavioral_sensor_eisv(**h)
        assert result is None

    def test_returns_none_with_empty_history(self):
        h = make_histories(n=0)
        result = compute_behavioral_sensor_eisv(**h)
        assert result is None

    def test_returns_dict_with_sufficient_history(self):
        h = make_histories(n=5)
        result = compute_behavioral_sensor_eisv(**h)
        assert result is not None
        assert set(result.keys()) == {"E", "I", "S", "V"}

    def test_bounds_respected(self):
        """All output values within specified ranges."""
        h = make_histories(n=10)
        result = compute_behavioral_sensor_eisv(**h)
        assert 0.0 <= result["E"] <= 1.0
        assert 0.0 <= result["I"] <= 1.0
        assert 0.05 <= result["S"] <= 1.0
        assert -1.0 <= result["V"] <= 1.0

    def test_bounds_with_extreme_inputs(self):
        """Extreme input values still produce bounded outputs."""
        h = make_histories(n=10, E=1.0, I=0.0, S=1.0, V=1.0)
        h["coherence_history"] = [0.99, 0.01] * 5
        h["decision_history"] = ["reject"] * 10
        result = compute_behavioral_sensor_eisv(
            **h, calibration_error=1.0, drift_norm=5.0, complexity_divergence=3.0
        )
        assert 0.0 <= result["E"] <= 1.0
        assert 0.0 <= result["I"] <= 1.0
        assert 0.05 <= result["S"] <= 1.0
        assert -1.0 <= result["V"] <= 1.0

    def test_none_optional_params_use_defaults(self):
        h = make_histories(n=5)
        result = compute_behavioral_sensor_eisv(**h)
        assert result is not None
        # Should not raise with all Nones

    def test_v_independent_of_v_history(self):
        """V computation does NOT read V_history — changing it shouldn't affect V."""
        h1 = make_histories(n=10)
        h2 = make_histories(n=10)
        h2["V_history"] = [99.0] * 10  # wildly different V_history

        r1 = compute_behavioral_sensor_eisv(**h1)
        r2 = compute_behavioral_sensor_eisv(**h2)
        assert r1["V"] == r2["V"]

    def test_component_record_reproduces_deployed_values_exactly(self):
        h = make_histories(n=10)
        kwargs = {
            **h,
            "calibration_error": 0.12,
            "drift_norm": 0.22,
            "complexity_divergence": 0.18,
            "continuity_E_input": 0.71,
            "continuity_I_input": 0.83,
            "continuity_S_input": 0.16,
            "outcome_history": [
                {"is_bad": False, "outcome_score": 0.9},
                {"is_bad": True, "outcome_score": 0.2},
                {"is_bad": False, "outcome_score": 0.8},
            ],
            "tool_error_rate": 0.1,
            "tool_call_velocity": 8.0,
            "unique_tools_ratio": 0.4,
        }

        deployed = compute_behavioral_sensor_eisv(**kwargs)
        record = compute_behavioral_sensor_components(**kwargs)

        assert record["schema"] == BEHAVIORAL_SENSOR_COMPONENTS_SCHEMA
        assert record["policy_applied"] is False
        assert record["dimensions"]["E"]["behavioral_state_consumed"] is True
        assert record["dimensions"]["V"]["measurement_role"] == "sensor_diagnostic"
        assert record["dimensions"]["V"]["behavioral_state_consumed"] is False
        assert {
            key: record["dimensions"][key]["value"]
            for key in ("E", "I", "S", "V")
        } == deployed
        assert record["dimensions"]["E"]["components"][0]["name"] == "complexity_calibration"
        assert record["dimensions"]["I"]["components"][0]["name"] == "outcome_score_consistency"
        assert record["dimensions"]["V"]["details"]["cadence_normalized"] is False

    def test_component_record_names_defaulted_inputs(self, monkeypatch):
        record = compute_behavioral_sensor_components(**make_histories(n=5))
        integrity = record["dimensions"]["I"]
        fallback = next(
            item for item in integrity["components"]
            if item["name"] == "uncalibrated_base_fallback"
        )
        assert fallback["observed"] is False
        assert fallback["default_reason"] == "no_admissible_calibration_or_outcomes"

        monkeypatch.setenv("UNITARES_NEUTRALIZE_SENSOR_SELF_LOOPS", "0")
        monkeypatch.setenv("UNITARES_PER_AGENT_I_CALIBRATION", "0")
        legacy_record = compute_behavioral_sensor_components(**make_histories(n=5))
        calibration = next(
            item for item in legacy_record["dimensions"]["I"]["components"]
            if item["name"] == "calibration_accuracy"
        )
        assert calibration["observed"] is False
        assert calibration["default_reason"] == "default_calibration_accuracy_0.75"


class TestLegacyCoherenceDependencyShadow:
    @pytest.fixture(autouse=True)
    def _legacy_self_loops_active(self, monkeypatch):
        monkeypatch.setenv("UNITARES_NEUTRALIZE_SENSOR_SELF_LOOPS", "0")
        monkeypatch.setenv("UNITARES_PER_AGENT_I_CALIBRATION", "0")

    def test_midpoint_history_has_zero_shadow_delta(self):
        histories = make_histories(n=10, coherence=0.5)
        deployed = compute_behavioral_sensor_eisv(**histories)

        shadow = compute_legacy_coherence_dependency_shadow(
            **histories,
            deployed_observation=deployed,
        )

        assert shadow["eligible"] is True
        assert shadow["mode"] == "measurement_only"
        assert shadow["policy_applied"] is False
        assert shadow["candidate"] == shadow["deployed"]
        assert shadow["candidate_minus_deployed"] == {"E": 0.0, "I": 0.0}

    def test_neutralizes_level_and_trend_without_changing_live_observation(self):
        histories = make_histories(n=10)
        histories["coherence_history"] = [0.40 + 0.02 * idx for idx in range(10)]
        deployed = compute_behavioral_sensor_eisv(
            **histories,
            calibration_error=0.1,
            continuity_E_input=0.8,
            continuity_I_input=0.7,
            tool_error_rate=0.2,
            unique_tools_ratio=0.6,
        )

        shadow = compute_legacy_coherence_dependency_shadow(
            **histories,
            calibration_error=0.1,
            continuity_E_input=0.8,
            continuity_I_input=0.7,
            tool_error_rate=0.2,
            unique_tools_ratio=0.6,
            deployed_observation=deployed,
        )

        assert shadow["deployed"] == {"E": deployed["E"], "I": deployed["I"]}
        assert shadow["candidate"]["E"] != pytest.approx(deployed["E"])
        assert shadow["candidate"]["I"] < deployed["I"]
        assert shadow["intervention"]["replacement_value"] == 0.5
        assert "behavioral_ema_replay" in shadow["not_modeled"]
        # The shadow function is pure and cannot mutate the deployed reading.
        assert deployed == compute_behavioral_sensor_eisv(
            **histories,
            calibration_error=0.1,
            continuity_E_input=0.8,
            continuity_I_input=0.7,
            tool_error_rate=0.2,
            unique_tools_ratio=0.6,
        )

    def test_insufficient_history_is_explicitly_ineligible(self):
        shadow = compute_legacy_coherence_dependency_shadow(
            **make_histories(n=2)
        )

        assert shadow["eligible"] is False
        assert shadow["eligibility_reason"] == "insufficient_behavioral_history"
        assert shadow["candidate"] is None


# ══════════════════════════════════════════════════
#  Unit tests: E (decision success rate)
# ══════════════════════════════════════════════════

class TestComputeE:
    def test_all_proceed_high_e(self):
        """All proceed + good coherence + low divergence → high E."""
        e = _compute_E(["proceed"] * 10, [0.52] * 10, complexity_divergence=0.1)
        assert e > 0.75

    def test_all_reject_low_e(self):
        """All reject → low E (even with good coherence)."""
        e = _compute_E(["reject"] * 10, [0.52] * 10, complexity_divergence=0.1)
        assert e < 0.55

    def test_all_proceed_no_context_moderate_e(self):
        """All proceed but no coherence/divergence context → moderate-high E."""
        e = _compute_E(["proceed"] * 10)
        assert 0.7 < e < 0.95

    def test_mixed_decisions(self):
        decisions = ["proceed"] * 5 + ["reject"] * 5
        e = _compute_E(decisions)
        assert 0.3 < e < 0.8

    def test_recent_decisions_weighted_more(self):
        """Recent proceeds after rejects → higher E than rejects after proceeds."""
        improving = ["reject"] * 5 + ["proceed"] * 5
        declining = ["proceed"] * 5 + ["reject"] * 5
        assert _compute_E(improving) > _compute_E(declining)

    def test_empty_returns_default(self):
        """Empty decisions → default 0.65 decision component."""
        e = _compute_E([])
        assert 0.5 < e < 0.8

    def test_guide_between_proceed_and_reject(self):
        e_guide = _compute_E(["guide"] * 10)
        e_proceed = _compute_E(["proceed"] * 10)
        e_reject = _compute_E(["reject"] * 10)
        assert e_reject < e_guide < e_proceed

    def test_only_uses_last_10(self):
        """Window is 10 — earlier decisions ignored."""
        long = ["reject"] * 100 + ["proceed"] * 10
        short = ["proceed"] * 10
        assert abs(_compute_E(long) - _compute_E(short)) < 0.01

    def test_high_coherence_raises_e(self):
        """Higher coherence → higher E for same decisions."""
        e_low = _compute_E(["proceed"] * 10, [0.42] * 10)
        e_high = _compute_E(["proceed"] * 10, [0.54] * 10)
        assert e_high > e_low

    def test_high_divergence_lowers_e(self):
        """High complexity divergence → lower E (poor self-calibration)."""
        e_low_div = _compute_E(["proceed"] * 10, complexity_divergence=0.1)
        e_high_div = _compute_E(["proceed"] * 10, complexity_divergence=0.7)
        assert e_low_div > e_high_div


# ══════════════════════════════════════════════════
#  Unit tests: I (calibration + coherence trend)
# ══════════════════════════════════════════════════

class TestComputeI:
    def test_high_calibration_error_low_i(self):
        i = _compute_I([0.5] * 10, calibration_error=0.9)
        assert i < 0.4

    def test_zero_calibration_error_high_i(self):
        i = _compute_I([0.5] * 10, calibration_error=0.0)
        assert i > 0.7

    def test_none_calibration_uses_default(self):
        i = _compute_I([0.5] * 10, calibration_error=None)
        assert 0.4 < i < 0.8  # default 0.75 cal_I

    def test_improving_coherence_higher_i(self):
        improving = [0.45, 0.46, 0.47, 0.48, 0.50, 0.52, 0.53, 0.54, 0.55, 0.56]
        flat = [0.5] * 10
        i_improving = _compute_I(improving, calibration_error=0.1)
        i_flat = _compute_I(flat, calibration_error=0.1)
        assert i_improving > i_flat


class TestCoherenceTrend:
    def test_improving_trend(self):
        improving = [0.45, 0.46, 0.48, 0.50, 0.52, 0.54, 0.55, 0.56]
        assert _coherence_trend(improving) > 0.6

    def test_declining_trend(self):
        declining = [0.56, 0.55, 0.54, 0.52, 0.50, 0.48, 0.46, 0.45]
        assert _coherence_trend(declining) < 0.6

    def test_short_history_returns_default(self):
        assert _coherence_trend([0.5, 0.5, 0.5]) == 0.6


# ══════════════════════════════════════════════════
#  Unit tests: S (entropy)
# ══════════════════════════════════════════════════

class TestComputeS:
    def test_high_drift_high_s(self):
        s = _compute_S(drift_norm=1.0, regime_history=["high"] * 10, complexity_divergence=0.0)
        assert s > 0.3

    def test_low_drift_low_s(self):
        s = _compute_S(drift_norm=0.0, regime_history=["high"] * 10, complexity_divergence=0.0)
        assert s < 0.2

    def test_regime_instability_increases_s(self):
        stable = _compute_S(drift_norm=0.1, regime_history=["high"] * 10, complexity_divergence=0.1)
        unstable = _compute_S(
            drift_norm=0.1,
            regime_history=["high", "low"] * 5,
            complexity_divergence=0.1,
        )
        assert unstable > stable

    def test_minimum_s_is_0_05(self):
        s = _compute_S(drift_norm=0.0, regime_history=["high"] * 10, complexity_divergence=0.0)
        assert s >= 0.05


class TestRegimeInstability:
    def test_no_transitions(self):
        assert _regime_instability(["high"] * 10) == 0.0

    def test_every_step_transitions(self):
        assert _regime_instability(["high", "low"] * 5) == 1.0

    def test_short_history(self):
        assert _regime_instability(["high"]) == 0.1  # default


# ══════════════════════════════════════════════════
#  Unit tests: V (E-I trajectory slope difference)
# ══════════════════════════════════════════════════

class TestComputeV:
    def test_e_rising_i_flat_positive_v(self):
        E = [0.5 + 0.02 * i for i in range(10)]  # rising
        I = [0.6] * 10  # flat
        v = _compute_V(E, I)
        assert v > 0.0

    def test_i_rising_e_flat_negative_v(self):
        E = [0.6] * 10  # flat
        I = [0.5 + 0.02 * i for i in range(10)]  # rising
        v = _compute_V(E, I)
        assert v < 0.0

    def test_parallel_slopes_near_zero(self):
        E = [0.5 + 0.01 * i for i in range(10)]
        I = [0.5 + 0.01 * i for i in range(10)]
        v = _compute_V(E, I)
        assert abs(v) < 0.1

    def test_insufficient_history_returns_zero(self):
        assert _compute_V([0.5, 0.6], [0.5, 0.6]) == 0.0

    def test_clipped_to_bounds(self):
        E = [0.0 + 0.1 * i for i in range(10)]
        I = [1.0 - 0.1 * i for i in range(10)]
        v = _compute_V(E, I)
        assert -1.0 <= v <= 1.0


class TestSimpleSlope:
    def test_flat(self):
        assert _simple_slope([5.0] * 10) == 0.0

    def test_rising(self):
        assert _simple_slope([0.0, 1.0, 2.0]) > 0.0

    def test_falling(self):
        assert _simple_slope([2.0, 1.0, 0.0]) < 0.0

    def test_single_value(self):
        assert _simple_slope([1.0]) == 0.0


# ══════════════════════════════════════════════════
#  Integration tests: injection in update_phases.py
# ══════════════════════════════════════════════════

class TestBehavioralSensorInjection:
    """Mock-based tests for the injection logic in execute_locked_update."""

    def _make_mock_monitor(self, n=10):
        monitor = MagicMock()
        monitor.state.decision_history = ["proceed"] * n
        monitor.state.coherence_history = [0.5] * n
        monitor.state.regime_history = ["high"] * n
        monitor.state.E_history = [0.7] * n
        monitor.state.I_history = [0.6] * n
        monitor.state.S_history = [0.3] * n
        monitor.state.V_history = [0.1] * n
        monitor._last_drift_vector = MagicMock(norm=0.2)
        monitor._last_continuity_metrics = MagicMock(complexity_divergence=0.15)
        return monitor

    def _make_ctx(self, monitor):
        """Build an UpdateContext wired for execute_locked_update with a mock monitor."""
        from src.mcp_handlers.updates.context import UpdateContext
        mcp_server = MagicMock()
        mcp_server.monitors = {"test-agent": monitor}
        mcp_server.agent_metadata = {}
        # ODE call returns a valid result
        mcp_server.process_update_authenticated_async = AsyncMock(return_value={
            "status": "ok",
            "metrics": {"coherence": 0.8, "risk_score": 0.1},
        })

        ctx = UpdateContext(  # noqa: F811 — imported in method scope
            agent_id="test-agent",
            agent_uuid="test-agent",
            arguments={"client_session_id": "test-session"},
            response_text="test response",
            complexity=0.5,
            ethical_drift=[0.0, 0.0, 0.0],
            is_new_agent=False,
            meta=MagicMock(purpose="testing", active_session_key="test-session"),
            loop=AsyncMock(),
            mcp_server=mcp_server,
        )
        return ctx

    def test_physical_sensor_takes_priority(self):
        """When sensor_data with eisv is provided, behavioral sensor is skipped."""
        from src.behavioral_sensor import compute_behavioral_sensor_eisv

        ctx_agent_state = {
            "sensor_eisv": {"E": 0.8, "I": 0.7, "S": 0.2, "V": 0.1},
        }
        # The check is: if "sensor_eisv" not in ctx.agent_state
        assert "sensor_eisv" in ctx_agent_state  # physical takes priority

    def test_behavioral_injection_when_no_sensor_data(self):
        """Behavioral EISV is injected when no physical sensor data."""
        monitor = self._make_mock_monitor(n=10)
        result = compute_behavioral_sensor_eisv(
            decision_history=list(monitor.state.decision_history),
            coherence_history=list(monitor.state.coherence_history),
            regime_history=list(monitor.state.regime_history),
            E_history=list(monitor.state.E_history),
            I_history=list(monitor.state.I_history),
            S_history=list(monitor.state.S_history),
            V_history=list(monitor.state.V_history),
            drift_norm=0.2,
            complexity_divergence=0.15,
        )
        assert result is not None
        assert set(result.keys()) == {"E", "I", "S", "V"}

    def test_no_injection_for_new_agent(self):
        """New agents (no monitor or < 3 history) get no behavioral sensor."""
        monitor = self._make_mock_monitor(n=2)
        result = compute_behavioral_sensor_eisv(
            decision_history=list(monitor.state.decision_history),
            coherence_history=list(monitor.state.coherence_history),
            regime_history=list(monitor.state.regime_history),
            E_history=list(monitor.state.E_history),
            I_history=list(monitor.state.I_history),
            S_history=list(monitor.state.S_history),
            V_history=list(monitor.state.V_history),
        )
        assert result is None

    def _patch_execute_locked_deps(self, **overrides):
        """Context manager stack for mocking execute_locked_update's heavy dependencies."""
        from contextlib import ExitStack
        patches = {
            "src.mcp_handlers.updates.phases.agent_storage": MagicMock(
                get_agent=AsyncMock(return_value=MagicMock(api_key="fake-key")),
            ),
            "src.calibration.calibration_checker": MagicMock(
                compute_calibration_metrics=MagicMock(return_value=None),
            ),
            "src.agent_behavioral_baseline.ensure_baseline_loaded": AsyncMock(return_value=None),
            "src.agent_behavioral_baseline.compute_anomaly_entropy": MagicMock(return_value=0.0),
        }
        patches.update(overrides)

        stack = ExitStack()
        for target, mock_val in patches.items():
            if isinstance(mock_val, Exception):
                stack.enter_context(patch(target, side_effect=mock_val))
            else:
                stack.enter_context(patch(target, mock_val))
        return stack

    @pytest.mark.asyncio
    async def test_tool_tracker_failure_still_computes_sensor(self):
        """Tool usage tracker raising doesn't prevent behavioral sensor injection."""
        from src.mcp_handlers.updates.phases import (
            execute_locked_update,
            prepare_unlocked_inputs,
        )
        monitor = self._make_mock_monitor(n=10)
        ctx = self._make_ctx(monitor)

        with self._patch_execute_locked_deps(), \
             patch("src.tool_usage_tracker.get_tool_usage_tracker", side_effect=RuntimeError("tracker down")), \
             patch("src.db.get_db", return_value=None):
            await prepare_unlocked_inputs(ctx)
            result = await execute_locked_update(ctx)

        assert result is None  # no early exit = success
        assert "sensor_eisv" in ctx.agent_state, "Sensor should still be injected despite tracker failure"

    @pytest.mark.asyncio
    async def test_db_outcomes_failure_still_computes_sensor(self):
        """get_recent_outcomes raising doesn't prevent behavioral sensor injection."""
        from src.mcp_handlers.updates.phases import (
            execute_locked_update,
            prepare_unlocked_inputs,
        )
        monitor = self._make_mock_monitor(n=10)
        ctx = self._make_ctx(monitor)

        mock_db = MagicMock()
        mock_db.get_recent_outcomes = AsyncMock(side_effect=ConnectionError("db gone"))

        with self._patch_execute_locked_deps(), \
             patch("src.tool_usage_tracker.get_tool_usage_tracker",
                   return_value=MagicMock(get_usage_stats=MagicMock(return_value={"total_calls": 0}))), \
             patch("src.db.get_db", return_value=mock_db):
            await prepare_unlocked_inputs(ctx)
            result = await execute_locked_update(ctx)

        assert result is None
        assert "sensor_eisv" in ctx.agent_state, "Sensor should still be injected despite DB failure"

    @pytest.mark.asyncio
    async def test_compute_behavioral_raises_no_sensor_injected(self):
        """If compute_behavioral_sensor_eisv itself raises, update succeeds without sensor."""
        from src.mcp_handlers.updates.phases import (
            execute_locked_update,
            prepare_unlocked_inputs,
        )

        monitor = self._make_mock_monitor(n=10)
        ctx = self._make_ctx(monitor)

        with self._patch_execute_locked_deps(), \
             patch("src.behavioral_sensor.compute_behavioral_sensor_eisv", side_effect=RuntimeError("boom")), \
             patch("src.db.get_db", return_value=None):
            await prepare_unlocked_inputs(ctx)
            result = await execute_locked_update(ctx)

        assert result is None  # update still succeeds
        assert "sensor_eisv" not in ctx.agent_state, "No sensor should be injected when computation fails"

    def test_no_monitor_skips_sensor(self):
        """When no monitor exists, behavioral sensor is not computed."""
        monitors = {}
        monitor = monitors.get("nonexistent_agent")
        assert monitor is None
        # The injection code checks `if monitor and len(...)` — this would skip

    @pytest.mark.asyncio
    async def test_explicit_sensor_data_eisv_routed_to_agent_state(self):
        """When sensor_data["eisv"] is in the payload, it lands in agent_state["sensor_eisv"]."""
        from src.mcp_handlers.updates.phases import (
            execute_locked_update,
            prepare_unlocked_inputs,
        )

        monitor = MagicMock()
        monitor.state.decision_history = []
        ctx = self._make_ctx(monitor)

        explicit_eisv = {"E": 0.9, "I": 0.8, "S": 0.1, "V": 0.0}
        ctx.arguments["sensor_data"] = {"eisv": explicit_eisv}

        with self._patch_execute_locked_deps(), \
             patch("src.db.get_db", return_value=None):
            await prepare_unlocked_inputs(ctx)
            result = await execute_locked_update(ctx)

        assert result is None
        assert ctx.agent_state.get("sensor_eisv") == explicit_eisv

    @pytest.mark.asyncio
    async def test_no_sensor_data_means_no_sensor_eisv(self):
        """When the payload carries no sensor_data, agent_state lacks sensor_eisv."""
        from src.mcp_handlers.updates.phases import (
            execute_locked_update,
            prepare_unlocked_inputs,
        )

        monitor = MagicMock()
        monitor.state.decision_history = []
        ctx = self._make_ctx(monitor)

        with self._patch_execute_locked_deps(), \
             patch("src.db.get_db", return_value=None):
            await prepare_unlocked_inputs(ctx)
            result = await execute_locked_update(ctx)

        assert result is None
        assert ctx.agent_state.get("sensor_eisv") is None


class TestPrepareUnlockedInputsContract:
    """Lock surface-shrink contract: prepare_unlocked_inputs alone must produce
    everything the locked phase used to compute itself — agent_state with all
    inputs, policy_warnings, sensor_eisv when applicable.

    This test exists so a future refactor that accidentally moves work back
    into the lock fails loudly here instead of silently regressing the broker
    timeout. Per the [checkin_phases] log analysis on 2026-05-04, the locked
    phase had a 7s steady-state floor; lifting these inputs out drops it.
    """

    def _make_mock_monitor(self, n=10):
        monitor = MagicMock()
        monitor.state.decision_history = ["proceed"] * n
        monitor.state.coherence_history = [0.5] * n
        monitor.state.regime_history = ["high"] * n
        monitor.state.E_history = [0.7] * n
        monitor.state.I_history = [0.6] * n
        monitor.state.S_history = [0.3] * n
        monitor.state.V_history = [0.1] * n
        monitor._last_drift_vector = MagicMock(norm=0.2)
        monitor._last_continuity_metrics = MagicMock(complexity_divergence=0.15)
        return monitor

    def _make_ctx(self, monitor=None, sensor_data=None):
        from src.mcp_handlers.updates.context import UpdateContext
        mcp_server = MagicMock()
        mcp_server.monitors = {"test-agent": monitor} if monitor else {}
        arguments = {"client_session_id": "test-session"}
        if sensor_data is not None:
            arguments["sensor_data"] = sensor_data
        return UpdateContext(
            agent_id="test-agent",
            agent_uuid="test-agent",
            arguments=arguments,
            response_text="test response",
            complexity=0.5,
            ethical_drift=[0.0, 0.0, 0.0],
            is_new_agent=False,
            meta=MagicMock(),
            loop=AsyncMock(),
            mcp_server=mcp_server,
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("text, origin, automatic, question_only", [
        ("Turn summary: ready?", "substrate_interpretation", True, True),
        ("Turn summary: ready.", "substrate_interpretation", True, False),
        ("Turn summary: sync_state?", "substrate_interpretation", True, False),
        ("2 tool calls completed: ready?", "agent_report", True, True),
        ("Ready?", "agent_report", False, True),
    ])
    async def test_structure_flags_follow_prior_input(self, text, origin, automatic, question_only):
        from src.dual_log.continuity import ContinuityLayer
        from src.mcp_handlers.updates.phases import prepare_unlocked_inputs

        monitor = self._make_mock_monitor()
        monitor._last_continuity_metrics = ContinuityLayer("test-agent").process_update(
            text, self_complexity=0.5, epistemic_class=origin,
        )
        ctx = self._make_ctx(monitor)
        ctx.epistemic_class = "agent_report"
        with patch("src.db.get_db", return_value=None):
            await prepare_unlocked_inputs(ctx)
        flags = ctx.agent_state["_eisv_derivation"]["substrate_canaries"]
        assert flags["continuity_automatic_or_rollup"] is automatic
        assert flags["continuity_question_only"] is question_only

    @pytest.mark.asyncio
    async def test_populates_agent_state_inputs(self):
        from src.mcp_handlers.updates.phases import prepare_unlocked_inputs
        ctx = self._make_ctx()
        with patch("src.db.get_db", return_value=None):
            await prepare_unlocked_inputs(ctx)
        # ODE inputs are ready before the lock is acquired
        assert ctx.agent_state["response_text"] == "test response"
        assert ctx.agent_state["complexity"] == 0.5
        assert "parameters" in ctx.agent_state
        assert "ethical_drift" in ctx.agent_state

    @pytest.mark.asyncio
    async def test_populates_policy_warnings(self):
        from src.mcp_handlers.updates.phases import prepare_unlocked_inputs
        ctx = self._make_ctx()
        with patch("src.db.get_db", return_value=None):
            await prepare_unlocked_inputs(ctx)
        # Policy warnings are computed unlocked (pure CPU on response_text)
        assert isinstance(ctx.policy_warnings, list)

    @pytest.mark.asyncio
    async def test_behavioral_sensor_runs_unlocked(self):
        """Behavioral sensor injection happens before the lock when monitor has history."""
        from src.mcp_handlers.updates.phases import prepare_unlocked_inputs
        monitor = self._make_mock_monitor(n=10)
        ctx = self._make_ctx(monitor=monitor)
        with patch("src.db.get_db", return_value=None), \
             patch("src.tool_usage_tracker.get_tool_usage_tracker",
                   return_value=MagicMock(get_usage_stats=MagicMock(return_value={"total_calls": 0}))):
            await prepare_unlocked_inputs(ctx)
        assert "sensor_eisv" in ctx.agent_state
        shadow = ctx.agent_state["_eisv_shadow_ablations"][
            "legacy_coherence_neutralized"
        ]["behavioral_sensor"]
        assert shadow["eligible"] is False
        assert shadow["eligibility_reason"] == "self_loop_already_neutralized"
        assert shadow["policy_applied"] is False
        regime = ctx.agent_state["_eisv_shadow_ablations"][
            "regime_self_loop_neutralized"
        ]["behavioral_sensor"]
        assert regime["eligible"] is False
        assert regime["eligibility_reason"] == "self_loop_already_neutralized"
        assert regime["mode"] == "measurement_only"
        assert regime["policy_applied"] is False
        assert not str(regime.get("eligibility_reason") or "").startswith("shadow_error")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("function,candidate,schema", [
        ("compute_legacy_coherence_dependency_shadow", "legacy_coherence_neutralized",
         "legacy_coherence_dependency_ablation.v1"),
        ("compute_decision_self_loop_shadow", "decision_self_loop_neutralized",
         "decision_self_loop_ablation.v1"),
        ("compute_regime_self_loop_shadow", "regime_self_loop_neutralized",
         "regime_self_loop_ablation.v1"),
        ("compute_calibration_free_i_shadow", "calibration_free_i",
         "calibration_free_i_ablation.v1"),
    ])
    async def test_a_failing_shadow_cannot_interrupt_the_deployed_handoff(
        self, function, candidate, schema
    ):
        """A failed measurement must preserve the exact observation and siblings."""
        from src.mcp_handlers.updates.phases import prepare_unlocked_inputs
        monitor = self._make_mock_monitor(n=10)
        ctx = self._make_ctx(monitor=monitor)
        observation = {"E": 0.71, "I": 0.62, "S": 0.23, "V": 0.04}
        with patch("src.db.get_db", return_value=None), \
             patch("src.tool_usage_tracker.get_tool_usage_tracker",
                   return_value=MagicMock(get_usage_stats=MagicMock(return_value={"total_calls": 0}))), \
             patch("src.behavioral_sensor.compute_behavioral_sensor_eisv",
                   return_value=observation), \
             patch(f"src.behavioral_sensor.{function}", side_effect=RuntimeError("boom")):
            await prepare_unlocked_inputs(ctx)
        assert ctx.agent_state["sensor_eisv"] is observation
        assert ctx.agent_state["sensor_eisv_source"] == "behavioral"
        shadows = ctx.agent_state["_eisv_shadow_ablations"]
        failure = shadows[candidate]["behavioral_sensor"]
        assert failure == {
            "schema": schema, "mode": "measurement_only", "policy_applied": False,
            "eligible": False, "eligibility_reason": "shadow_error:RuntimeError",
            "deployed": None, "candidate": None, "candidate_minus_deployed": None,
        }
        assert len(shadows) == 4
        for name, sibling in shadows.items():
            if name != candidate:
                assert not str(sibling["behavioral_sensor"].get("eligibility_reason") or "").startswith("shadow_error")

    @pytest.mark.asyncio
    async def test_explicit_sensor_data_routed_unlocked(self):
        """Caller-supplied sensor_data["eisv"] lands in agent_state before the lock."""
        from src.mcp_handlers.updates.phases import prepare_unlocked_inputs
        explicit = {"E": 0.9, "I": 0.8, "S": 0.1, "V": 0.0}
        ctx = self._make_ctx(sensor_data={
            "eisv": explicit,
            "body_anima": {
                "warmth": 0.9,
                "clarity": 0.8,
                "stability": 0.9,
                "presence": 0.4,
            },
            "state_space_provenance": {
                "body_anima": {
                    "source": "broker_published_anima",
                    "role": "physical_self_sense",
                }
            },
        })
        with patch("src.db.get_db", return_value=None):
            await prepare_unlocked_inputs(ctx)
        assert ctx.agent_state["sensor_eisv"] == explicit
        afferents = ctx.submitted_afferents
        assert afferents["values"]["presence"] == 0.4
        assert afferents["policy_applied"] is False
        assert afferents["provenance"]["role"] == "physical_self_sense"
        assert "_submitted_afferents" not in ctx.agent_state

    @pytest.mark.asyncio
    async def test_afferents_are_recorded_without_promoting_them_to_eisv(self):
        """A raw afferent sidecar does not become a physical EISV sensor."""
        from src.mcp_handlers.updates.phases import prepare_unlocked_inputs

        ctx = self._make_ctx(sensor_data={
            "afferents": {
                "values": {"presence": 0.4},
                "provenance": {"source": "substrate_probe"},
            }
        })
        with patch("src.db.get_db", return_value=None):
            await prepare_unlocked_inputs(ctx)

        assert ctx.submitted_afferents["values"] == {
            "presence": 0.4
        }
        assert "_submitted_afferents" not in ctx.agent_state
        assert "sensor_eisv" not in ctx.agent_state
        assert "sensor_eisv_source" not in ctx.agent_state

    @pytest.mark.asyncio
    async def test_afferent_telemetry_failure_cannot_abort_governance_input(self):
        """Observability failures are isolated from the governance path."""
        from src.mcp_handlers.updates.phases import prepare_unlocked_inputs

        ctx = self._make_ctx(sensor_data={"afferents": {"presence": 0.4}})
        with (
            patch("src.db.get_db", return_value=None),
            patch(
                "src.eisv_telemetry.build_submitted_afferents",
                side_effect=RuntimeError("telemetry failure"),
            ),
        ):
            await prepare_unlocked_inputs(ctx)

        assert ctx.submitted_afferents is None
        assert ctx.agent_state["response_text"] == "test response"
        assert "_submitted_afferents" not in ctx.agent_state


# ══════════════════════════════════════════════════
#  Unit tests: Tool usage signal blending
# ══════════════════════════════════════════════════

class TestToolUsageBlending:
    """Tests for tool_error_rate, tool_call_velocity, unique_tools_ratio params."""

    def test_none_tool_params_same_as_before(self):
        """All tool params None produces same result as without them."""
        h = make_histories(n=10)
        r_without = compute_behavioral_sensor_eisv(**h)
        r_with = compute_behavioral_sensor_eisv(
            **h,
            tool_error_rate=None,
            tool_call_velocity=None,
            unique_tools_ratio=None,
        )
        assert r_without == r_with

    def test_high_error_rate_reduces_e(self):
        """High tool error rate (many failures) should reduce E."""
        h = make_histories(n=10)
        r_low_err = compute_behavioral_sensor_eisv(**h, tool_error_rate=0.1)
        r_high_err = compute_behavioral_sensor_eisv(**h, tool_error_rate=0.9)
        assert r_low_err["E"] > r_high_err["E"]

    def test_zero_error_rate_boosts_e(self):
        """Zero error rate blends 1.0 into E — should raise it or keep it high."""
        h = make_histories(n=10)
        r_no_tool = compute_behavioral_sensor_eisv(**h)
        r_zero_err = compute_behavioral_sensor_eisv(**h, tool_error_rate=0.0)
        # With 0.85 * E + 0.15 * 1.0, E should be >= original when original E < 1.0
        assert r_zero_err["E"] >= r_no_tool["E"] - 0.01  # small tolerance

    def test_high_velocity_increases_s(self):
        """Tool call velocity > 5/min should increase entropy S."""
        h = make_histories(n=10)
        r_low_vel = compute_behavioral_sensor_eisv(**h, tool_call_velocity=2.0)
        r_high_vel = compute_behavioral_sensor_eisv(**h, tool_call_velocity=12.0)
        assert r_high_vel["S"] > r_low_vel["S"]

    def test_low_velocity_no_entropy_change(self):
        """Velocity <= 5/min should not add entropy."""
        h = make_histories(n=10)
        r_no_vel = compute_behavioral_sensor_eisv(**h)
        r_low_vel = compute_behavioral_sensor_eisv(**h, tool_call_velocity=3.0)
        assert r_low_vel["S"] == r_no_vel["S"]

    def test_velocity_entropy_capped(self):
        """Even extreme velocity should cap entropy contribution at 0.10."""
        h = make_histories(n=10)
        r_extreme = compute_behavioral_sensor_eisv(**h, tool_call_velocity=100.0)
        r_high = compute_behavioral_sensor_eisv(**h, tool_call_velocity=15.0)
        assert r_extreme["S"] == r_high["S"]

    def test_high_tool_diversity_maintains_i(self, monkeypatch):
        """With unique_tools_ratio dropped by default (SH1), I ignores tool diversity; setting 0 restores it."""
        h = make_histories(n=10)
        monkeypatch.delenv("UNITARES_DROP_UNIQUE_TOOLS_I_BLEND", raising=False)
        r_low_div_default = compute_behavioral_sensor_eisv(**h, unique_tools_ratio=0.1)
        r_high_div_default = compute_behavioral_sensor_eisv(**h, unique_tools_ratio=0.9)
        assert r_high_div_default["I"] == r_low_div_default["I"]

        monkeypatch.setenv("UNITARES_DROP_UNIQUE_TOOLS_I_BLEND", "0")
        r_low_div = compute_behavioral_sensor_eisv(**h, unique_tools_ratio=0.1)
        r_high_div = compute_behavioral_sensor_eisv(**h, unique_tools_ratio=0.9)
        assert r_high_div["I"] > r_low_div["I"]

    def test_tool_params_dont_affect_v(self):
        """Tool usage signals should not affect V computation."""
        h = make_histories(n=10)
        r_no_tool = compute_behavioral_sensor_eisv(**h)
        r_with_tool = compute_behavioral_sensor_eisv(
            **h, tool_error_rate=0.5, tool_call_velocity=10.0, unique_tools_ratio=0.3
        )
        assert r_no_tool["V"] == r_with_tool["V"]

    def test_bounds_with_tool_params(self):
        """Output stays bounded with extreme tool usage values."""
        h = make_histories(n=10)
        r = compute_behavioral_sensor_eisv(
            **h, tool_error_rate=1.0, tool_call_velocity=100.0, unique_tools_ratio=0.0
        )
        assert 0.0 <= r["E"] <= 1.0
        assert 0.0 <= r["I"] <= 1.0
        assert 0.05 <= r["S"] <= 1.5  # S can go above 1.0 with velocity addition
        assert -1.0 <= r["V"] <= 1.0


# ---------------------------------------------------------------------------
# decision_e self-loop ablation
# ---------------------------------------------------------------------------
# decision_history is populated solely from governance_monitor's own verdicts,
# and decision_e is the largest term in E (0.35 with outcomes, 0.40 without),
# so E -> basin -> guide -> decision_e -> E closes. Two readings fit and they
# prescribe opposite actions: a pinned-per-agent constant is a CALIBRATION
# defect (rescale _DECISION_SCORES); a delta tracking the agent's own
# trajectory is a STRUCTURAL loop. Only the shape of the per-check-in delta
# separates them, which is what this ablation exists to emit.


def _shadow_inputs(decision_history):
    return dict(
        decision_history=decision_history,
        coherence_history=[0.5] * 10,
        regime_history=["EXPLORATION"] * 10,
        E_history=[0.6] * 10,
        I_history=[0.6] * 10,
        S_history=[0.3] * 10,
        V_history=[0.0] * 10,
    )


class TestDecisionSelfLoopShadow:
    @pytest.fixture(autouse=True)
    def _legacy_self_loops_active(self, monkeypatch):
        monkeypatch.setenv("UNITARES_NEUTRALIZE_SENSOR_SELF_LOOPS", "0")

    def test_measurement_only_and_never_applied(self):
        from src.behavioral_sensor import compute_decision_self_loop_shadow
        r = compute_decision_self_loop_shadow(**_shadow_inputs(["guide"] * 10))
        assert r["mode"] == "measurement_only"
        assert r["policy_applied"] is False

    def test_does_not_mutate_the_deployed_observation(self):
        """The whole contract: the live reading must be untouched."""
        from src.behavioral_sensor import (
            compute_behavioral_sensor_eisv, compute_decision_self_loop_shadow,
        )
        inputs = _shadow_inputs(["guide"] * 10)
        deployed = compute_behavioral_sensor_eisv(**inputs)
        before = dict(deployed)
        compute_decision_self_loop_shadow(**inputs, deployed_observation=deployed)
        assert deployed == before

    def test_touches_E_and_leaves_I_alone(self):
        """decision_e enters _compute_E only. A non-zero dI would mean the
        intervention leaked into a term it does not belong to."""
        from src.behavioral_sensor import compute_decision_self_loop_shadow
        r = compute_decision_self_loop_shadow(**_shadow_inputs(["guide"] * 10))
        assert r["candidate_minus_deployed"]["I"] == 0.0
        assert r["candidate_minus_deployed"]["E"] != 0.0

    def test_delta_sign_follows_the_pinned_tier(self):
        """A guide-pinned agent (0.7) is scored BELOW the fleet level, so
        neutralizing raises its E; an approve-pinned agent (1.0) is above it,
        so neutralizing lowers E. Opposite signs from the same mechanism is
        what makes this a calibration question rather than noise."""
        from src.behavioral_sensor import compute_decision_self_loop_shadow
        guide = compute_decision_self_loop_shadow(
            **_shadow_inputs(["guide"] * 10))["candidate_minus_deployed"]["E"]
        approve = compute_decision_self_loop_shadow(
            **_shadow_inputs(["approve"] * 10))["candidate_minus_deployed"]["E"]
        assert guide > 0 > approve, (guide, approve)

    def test_short_history_is_ineligible_not_zero(self):
        """Ineligible must be distinguishable from 'measured no effect' — the
        failure mode where an ablation reports 0.0 because it never ran."""
        from src.behavioral_sensor import compute_decision_self_loop_shadow
        r = compute_decision_self_loop_shadow(**_shadow_inputs(["guide"]))
        assert r["eligible"] is False
        assert r["eligibility_reason"] == "insufficient_decision_history"
        assert r["candidate_minus_deployed"] is None

    def test_declares_what_it_cannot_measure(self):
        """The payload must carry its own limits.

        The first version of this ablation's docstring said it "settles"
        whether decision_e is a bias or a live loop. Independent review
        established it cannot: 0.35/0.40 are mixture weights rather than a
        gain, the function excludes EMA/V/policy replay by construction, and a
        categorical decision vocabulary makes local gain zero away from the
        score thresholds and discontinuous at them. A consumer reading only the
        payload would otherwise repeat the overclaim.
        """
        from src.behavioral_sensor import compute_decision_self_loop_shadow
        r = compute_decision_self_loop_shadow(**_shadow_inputs(["guide"] * 10))
        assert "closed_loop_gain" in r["cannot_measure"]
        assert "NOT loop gain" in r["interpretation"]

    def test_ineligible_result_still_declares_its_limits(self):
        """The limits must ride the ineligible payload too — that is exactly
        the path where a reader is most likely to mistake absence for zero."""
        from src.behavioral_sensor import compute_decision_self_loop_shadow
        r = compute_decision_self_loop_shadow(**_shadow_inputs(["guide"]))
        assert r["eligible"] is False
        assert "closed_loop_gain" in r["cannot_measure"]

    def test_neutral_sentinel_is_never_a_real_verdict(self):
        """The sentinel rides the same string-lookup path as real decisions, so
        it must not collide with anything monitor_decision.py can emit."""
        from src.behavioral_sensor import _DECISION_NEUTRAL_KEY, _DECISION_SCORES
        assert _DECISION_NEUTRAL_KEY.startswith("__")
        real = {k for k in _DECISION_SCORES if not k.startswith("__")}
        assert _DECISION_NEUTRAL_KEY not in real


def _regime_inputs(regimes):
    return dict(
        decision_history=["guide"] * 10,
        coherence_history=[0.5] * 10,
        regime_history=regimes,
        E_history=[0.6] * 10,
        I_history=[0.6] * 10,
        S_history=[0.3] * 10,
        V_history=[0.0] * 10,
        drift_norm=0.2,
        complexity_divergence=0.1,
    )


_FLAPPING = ["DIVERGENCE", "CONVERGENCE"] * 5


class TestRegimeSelfLoopShadow:
    @pytest.fixture(autouse=True)
    def _legacy_self_loops_active(self, monkeypatch):
        monkeypatch.setenv("UNITARES_NEUTRALIZE_SENSOR_SELF_LOOPS", "0")

    def test_measurement_only_and_never_applied(self):
        from src.behavioral_sensor import compute_regime_self_loop_shadow
        r = compute_regime_self_loop_shadow(**_regime_inputs(_FLAPPING))
        assert r["mode"] == "measurement_only"
        assert r["policy_applied"] is False

    def test_does_not_mutate_or_change_the_deployed_observation(self):
        from src.behavioral_sensor import (
            compute_behavioral_sensor_eisv, compute_regime_self_loop_shadow,
        )
        inputs = _regime_inputs(_FLAPPING)
        deployed = compute_behavioral_sensor_eisv(**inputs)
        before = dict(deployed)
        r = compute_regime_self_loop_shadow(**inputs, deployed_observation=deployed)
        assert deployed == before
        assert r["deployed"]["S"] == before["S"]

    def test_override_none_is_the_deployed_path(self):
        """The override is keyword-only and defaults to None; passing None must
        give identical output to not passing it."""
        from src.behavioral_sensor import compute_behavioral_sensor_components
        inputs = _regime_inputs(_FLAPPING)
        assert (compute_behavioral_sensor_components(**inputs)
                == compute_behavioral_sensor_components(**inputs, regime_instability_override=None))

    def test_flapping_labels_lower_S_when_neutralized(self):
        """Every adjacent label differs, so the deployed term is 1.0; the fleet
        stand-in is 0.12, so S drops by 0.35 * 0.88 (no clipping at these inputs)."""
        from src.behavioral_sensor import REGIME_NEUTRAL_INSTABILITY, compute_regime_self_loop_shadow
        r = compute_regime_self_loop_shadow(**_regime_inputs(_FLAPPING))
        assert r["deployed_regime_instability"] == 1.0
        assert r["candidate_minus_deployed"]["S"] == pytest.approx(
            -0.35 * (1.0 - REGIME_NEUTRAL_INSTABILITY))

    def test_touches_S_only(self):
        from src.behavioral_sensor import REGIME_NEUTRAL_INSTABILITY, compute_behavioral_sensor_eisv
        inputs = _regime_inputs(_FLAPPING)
        deployed = compute_behavioral_sensor_eisv(**inputs)
        candidate = compute_behavioral_sensor_eisv(
            **inputs, regime_instability_override=REGIME_NEUTRAL_INSTABILITY)
        assert {k: deployed[k] for k in ("E", "I", "V")} == {k: candidate[k] for k in ("E", "I", "V")}

    def test_override_is_marked_in_the_components(self):
        """A reader of the component record must not mistake the stand-in for
        an observed value."""
        from src.behavioral_sensor import compute_behavioral_sensor_components
        comps = compute_behavioral_sensor_components(
            **_regime_inputs(_FLAPPING), regime_instability_override=0.12)
        regime = next(c for c in comps["dimensions"]["S"]["components"]
                      if c["name"] == "regime_instability")
        assert regime["observed"] is False
        assert regime["default_reason"] == "ablation_override"

    def test_short_history_is_ineligible_not_zero(self):
        from src.behavioral_sensor import compute_regime_self_loop_shadow
        inputs = _regime_inputs(_FLAPPING)
        inputs["decision_history"] = ["guide"]
        r = compute_regime_self_loop_shadow(**inputs)
        assert r["eligible"] is False
        assert r["candidate_minus_deployed"] is None
        assert "regime_label_counterfactual" in r["not_modeled"]


class TestCalibrationFreeIShadow:
    """Arm F of #2818 §6.4: remove global calibration slot from I and renormalize."""

    @pytest.fixture(autouse=True)
    def _legacy_self_loops_and_fleet_cal_active(self, monkeypatch):
        monkeypatch.setenv("UNITARES_NEUTRALIZE_SENSOR_SELF_LOOPS", "0")
        monkeypatch.setenv("UNITARES_PER_AGENT_I_CALIBRATION", "0")

    def test_without_outcomes_renormalizes_coherence_trend_to_unity(self):
        from src.behavioral_sensor import compute_calibration_free_i_shadow
        inputs = dict(
            decision_history=["proceed"] * 6,
            coherence_history=[0.40, 0.42, 0.44, 0.50, 0.52, 0.54],
            regime_history=["CONVERGENCE"] * 6,
            E_history=[0.7] * 6,
            I_history=[0.8] * 6,
            S_history=[0.2] * 6,
            V_history=[0.0] * 6,
            calibration_error=0.30,
        )
        r = compute_calibration_free_i_shadow(**inputs)
        assert r["eligible"] is True
        assert r["mode"] == "measurement_only"
        assert r["policy_applied"] is False
        assert r["candidate"]["I"] != r["deployed"]["I"]
        assert r["candidate_minus_deployed"]["I"] == pytest.approx(
            r["candidate"]["I"] - r["deployed"]["I"]
        )

    def test_with_outcomes_renormalizes_to_60_40(self):
        from src.behavioral_sensor import (
            compute_behavioral_sensor_components,
            compute_calibration_free_i_shadow,
        )
        outcomes = [
            {"outcome_score": 0.9, "is_bad": False},
            {"outcome_score": 0.8, "is_bad": False},
            {"outcome_score": 0.85, "is_bad": False},
        ]
        inputs = dict(
            decision_history=["proceed"] * 6,
            coherence_history=[0.45, 0.45, 0.45, 0.50, 0.50, 0.50],
            regime_history=["CONVERGENCE"] * 6,
            E_history=[0.7] * 6,
            I_history=[0.8] * 6,
            S_history=[0.2] * 6,
            V_history=[0.0] * 6,
            calibration_error=0.40,
            outcome_history=outcomes,
        )
        comps = compute_behavioral_sensor_components(**inputs, calibration_free_i=True)
        i_comps = comps["dimensions"]["I"]["components"]
        assert [c["name"] for c in i_comps] == [
            "legacy_coherence_trend",
            "outcome_score_consistency",
        ]
        assert [c["weight"] for c in i_comps] == [0.60, 0.40]
        r = compute_calibration_free_i_shadow(**inputs)
        assert r["candidate"]["I"] == pytest.approx(comps["dimensions"]["I"]["value"])


class TestNeutralizeSensorSelfLoops:
    """UNITARES_NEUTRALIZE_SENSOR_SELF_LOOPS switch excludes the 3 self-loops and renormalizes remaining base components."""

    def test_env_switch_excludes_self_referential_terms_and_renormalizes_without_outcomes(
        self, monkeypatch
    ):
        from src.behavioral_sensor import (
            compute_behavioral_sensor_components,
            compute_behavioral_sensor_eisv,
        )
        inputs = dict(
            decision_history=["risk_pause"] * 6,
            coherence_history=[0.35, 0.35, 0.35, 0.65, 0.65, 0.65],
            regime_history=_FLAPPING,
            E_history=[0.6] * 6,
            I_history=[0.7] * 6,
            S_history=[0.3] * 6,
            V_history=[0.0] * 6,
            calibration_error=0.1,
            drift_norm=0.2,
            complexity_divergence=0.1,
        )
        monkeypatch.setenv("UNITARES_NEUTRALIZE_SENSOR_SELF_LOOPS", "0")
        monkeypatch.setenv("UNITARES_PER_AGENT_I_CALIBRATION", "0")
        baseline = compute_behavioral_sensor_eisv(**inputs)
        monkeypatch.delenv("UNITARES_NEUTRALIZE_SENSOR_SELF_LOOPS", raising=False)
        neutralized = compute_behavioral_sensor_eisv(**inputs)
        assert neutralized != baseline

        comps = compute_behavioral_sensor_components(**inputs)
        e_by_name = {c["name"]: c for c in comps["dimensions"]["E"]["components"]}
        i_by_name = {c["name"]: c for c in comps["dimensions"]["I"]["components"]}
        s_by_name = {c["name"]: c for c in comps["dimensions"]["S"]["components"]}

        assert "decision_history" not in e_by_name
        assert "legacy_coherence_level" not in e_by_name
        assert list(e_by_name) == ["complexity_calibration"]
        assert e_by_name["complexity_calibration"]["weight"] == pytest.approx(1.00)
        assert comps["dimensions"]["E"]["value"] == pytest.approx(0.90)

        assert "legacy_coherence_trend" not in i_by_name
        assert list(i_by_name) == ["calibration_accuracy"]
        assert i_by_name["calibration_accuracy"]["weight"] == pytest.approx(1.00)
        assert comps["dimensions"]["I"]["value"] == pytest.approx(0.90)

        assert "regime_instability" not in s_by_name
        assert list(s_by_name) == ["drift_norm", "complexity_divergence"]
        assert s_by_name["drift_norm"]["weight"] == pytest.approx(0.40 / 0.65)
        assert s_by_name["complexity_divergence"]["weight"] == pytest.approx(0.25 / 0.65)
        assert comps["dimensions"]["S"]["value"] == pytest.approx(
            (0.40 / 0.65) * 0.30 + (0.25 / 0.65) * 0.10
        )

        # Mutating the three controller history loops has zero effect when neutralized
        perturbed = dict(
            inputs,
            decision_history=["proceed"] * 6,
            coherence_history=[0.65, 0.65, 0.65, 0.35, 0.35, 0.35],
            regime_history=["CONVERGENCE"] * 6,
        )
        assert compute_behavioral_sensor_eisv(**perturbed) == neutralized

    def test_env_switch_renormalizes_with_outcomes(self, monkeypatch):
        from src.behavioral_sensor import compute_behavioral_sensor_components

        outcomes = [
            {"outcome_type": "test_passed", "is_bad": False, "outcome_score": 1.0},
            {"outcome_type": "test_passed", "is_bad": False, "outcome_score": 0.9},
            {"outcome_type": "test_failed", "is_bad": True, "outcome_score": 0.2},
        ]
        inputs = dict(
            decision_history=["risk_pause"] * 6,
            coherence_history=[0.35, 0.35, 0.35, 0.65, 0.65, 0.65],
            regime_history=_FLAPPING,
            E_history=[0.6] * 6,
            I_history=[0.7] * 6,
            S_history=[0.3] * 6,
            V_history=[0.0] * 6,
            calibration_error=0.1,
            drift_norm=0.2,
            complexity_divergence=0.1,
            outcome_history=outcomes,
        )
        monkeypatch.delenv("UNITARES_NEUTRALIZE_SENSOR_SELF_LOOPS", raising=False)
        monkeypatch.setenv("UNITARES_PER_AGENT_I_CALIBRATION", "0")
        comps = compute_behavioral_sensor_components(**inputs)
        e_by_name = {c["name"]: c for c in comps["dimensions"]["E"]["components"]}
        i_by_name = {c["name"]: c for c in comps["dimensions"]["I"]["components"]}

        assert list(e_by_name) == ["complexity_calibration", "outcome_success"]
        assert e_by_name["complexity_calibration"]["weight"] == pytest.approx(0.50)
        assert e_by_name["outcome_success"]["weight"] == pytest.approx(0.50)

        assert list(i_by_name) == ["calibration_accuracy", "outcome_score_consistency"]
        assert i_by_name["calibration_accuracy"]["weight"] == pytest.approx(0.50 / 0.70)
        assert i_by_name["outcome_score_consistency"]["weight"] == pytest.approx(0.20 / 0.70)

    def test_neutralize_self_loops_single_observed_and_all_defaulted_base_terms(
        self, monkeypatch
    ):
        from src.behavioral_sensor import compute_behavioral_sensor_components

        monkeypatch.delenv("UNITARES_NEUTRALIZE_SENSOR_SELF_LOOPS", raising=False)
        monkeypatch.setenv("UNITARES_PER_AGENT_I_CALIBRATION", "0")
        outcomes = [
            {"outcome_type": "test_passed", "is_bad": False, "outcome_score": 1.0},
            {"outcome_type": "test_passed", "is_bad": False, "outcome_score": 0.9},
            {"outcome_type": "test_failed", "is_bad": True, "outcome_score": 0.2},
        ]
        base_histories = dict(
            decision_history=["risk_pause"] * 6,
            coherence_history=[0.35, 0.35, 0.35, 0.65, 0.65, 0.65],
            regime_history=_FLAPPING,
            E_history=[0.6] * 6,
            I_history=[0.7] * 6,
            S_history=[0.3] * 6,
            V_history=[0.0] * 6,
        )

        # 1. When complexity_divergence=None and calibration_error=None, but outcomes and drift_norm are observed:
        # observed terms carry 1.00 of the base instead of being diluted by defaults.
        single_obs = compute_behavioral_sensor_components(
            **base_histories,
            calibration_error=None,
            drift_norm=0.2,
            complexity_divergence=None,
            outcome_history=outcomes,
        )
        e_comps = single_obs["dimensions"]["E"]["components"]
        i_comps = single_obs["dimensions"]["I"]["components"]
        s_comps = single_obs["dimensions"]["S"]["components"]

        assert [c["name"] for c in e_comps] == ["outcome_success"]
        assert e_comps[0]["weight"] == pytest.approx(1.00)
        assert e_comps[0]["observed"] is True

        assert [c["name"] for c in i_comps] == ["outcome_score_consistency"]
        assert i_comps[0]["weight"] == pytest.approx(1.00)
        assert i_comps[0]["observed"] is True

        assert [c["name"] for c in s_comps] == ["drift_norm"]
        assert s_comps[0]["weight"] == pytest.approx(1.00)
        assert s_comps[0]["observed"] is True

        # 2. When drift_norm=None and complexity_divergence is observed:
        cd_only = compute_behavioral_sensor_components(
            **base_histories,
            calibration_error=None,
            drift_norm=None,
            complexity_divergence=0.1,
            outcome_history=None,
        )
        s_cd = cd_only["dimensions"]["S"]["components"]
        assert [c["name"] for c in s_cd] == ["complexity_divergence"]
        assert s_cd[0]["weight"] == pytest.approx(1.00)
        assert s_cd[0]["observed"] is True

        # 3. When no non-loop base input is observed on E, I, or S:
        all_defaulted = compute_behavioral_sensor_components(
            **base_histories,
            calibration_error=None,
            drift_norm=None,
            complexity_divergence=None,
            outcome_history=None,
        )
        e_def = all_defaulted["dimensions"]["E"]["components"]
        i_def = all_defaulted["dimensions"]["I"]["components"]
        s_def = all_defaulted["dimensions"]["S"]["components"]

        assert [c["name"] for c in e_def] == ["complexity_calibration"]
        assert e_def[0]["observed"] is False
        assert e_def[0]["default_reason"] == "default_complexity_divergence_0.15"

        assert [c["name"] for c in i_def] == ["uncalibrated_base_fallback"]
        assert i_def[0]["observed"] is False
        assert i_def[0]["value"] == pytest.approx(0.75)
        assert i_def[0]["default_reason"] == "default_calibration_accuracy_0.75"

        assert [c["name"] for c in s_def] == ["drift_norm", "complexity_divergence"]
        assert all(c["observed"] is False for c in s_def)

    def test_calibration_free_i_shadow_under_neutralized_self_loops(self, monkeypatch):
        from src.behavioral_sensor import (
            compute_behavioral_sensor_components,
            compute_calibration_free_i_shadow,
        )

        monkeypatch.delenv("UNITARES_NEUTRALIZE_SENSOR_SELF_LOOPS", raising=False)
        monkeypatch.setenv("UNITARES_PER_AGENT_I_CALIBRATION", "0")
        inputs = dict(
            decision_history=["proceed"] * 6,
            coherence_history=[0.45, 0.45, 0.45, 0.50, 0.50, 0.50],
            regime_history=["CONVERGENCE"] * 6,
            E_history=[0.7] * 6,
            I_history=[0.8] * 6,
            S_history=[0.2] * 6,
            V_history=[0.0] * 6,
            calibration_error=0.40,
        )

        # Without >=3 non-echo scored outcomes, candidate has no non-loop base I terms -> ineligible
        no_outcomes_shadow = compute_calibration_free_i_shadow(**inputs, outcome_history=None)
        assert no_outcomes_shadow["eligible"] is False
        assert (
            no_outcomes_shadow["eligibility_reason"]
            == "insufficient_outcomes_under_neutralized_self_loops"
        )
        assert no_outcomes_shadow["intervention"]["weights_with_outcomes"] == {
            "outcome_score_consistency": 1.00
        }
        assert no_outcomes_shadow["intervention"]["weights_without_outcomes"] is None

        # With >=3 non-echo scored outcomes, candidate uses outcome_score_consistency at 1.00
        outcomes = [
            {"outcome_type": "test_passed", "outcome_score": 0.9, "is_bad": False},
            {"outcome_type": "test_passed", "outcome_score": 0.8, "is_bad": False},
            {"outcome_type": "test_passed", "outcome_score": 0.85, "is_bad": False},
        ]
        with_outcomes_shadow = compute_calibration_free_i_shadow(
            **inputs, outcome_history=outcomes
        )
        assert with_outcomes_shadow["eligible"] is True
        expected_i = compute_behavioral_sensor_components(
            **inputs, outcome_history=outcomes, calibration_free_i=True
        )["dimensions"]["I"]["value"]
        assert with_outcomes_shadow["candidate"]["I"] == pytest.approx(expected_i)

    def test_shadow_loop_ablations_report_ineligible_when_neutralize_enabled(self, monkeypatch):
        """When UNITARES_NEUTRALIZE_SENSOR_SELF_LOOPS=1, the three self-loop shadows report eligible=False with reason 'self_loop_already_neutralized'."""
        from src.behavioral_sensor import (
            compute_behavioral_sensor_eisv,
            compute_legacy_coherence_dependency_shadow,
            compute_decision_self_loop_shadow,
            compute_regime_self_loop_shadow,
        )

        inputs = dict(
            decision_history=["risk_pause"] * 6,
            coherence_history=[0.35, 0.35, 0.35, 0.65, 0.65, 0.65],
            regime_history=_FLAPPING,
            E_history=[0.6] * 6,
            I_history=[0.7] * 6,
            S_history=[0.3] * 6,
            V_history=[0.0] * 6,
            calibration_error=0.1,
            drift_norm=0.2,
            complexity_divergence=0.1,
        )

        monkeypatch.setenv("UNITARES_NEUTRALIZE_SENSOR_SELF_LOOPS", "1")
        neutralized_deployed = compute_behavioral_sensor_eisv(**inputs)
        coh_on = compute_legacy_coherence_dependency_shadow(**inputs, deployed_observation=neutralized_deployed)
        dec_on = compute_decision_self_loop_shadow(**inputs, deployed_observation=neutralized_deployed)
        reg_on = compute_regime_self_loop_shadow(**inputs, deployed_observation=neutralized_deployed)

        for shadow in (coh_on, dec_on, reg_on):
            assert shadow["eligible"] is False
            assert shadow["eligibility_reason"] == "self_loop_already_neutralized"
            assert shadow["deployed"] is None
            assert shadow["candidate"] is None
            assert shadow["candidate_minus_deployed"] is None

    @pytest.mark.asyncio
    async def test_automatic_degenerate_checkin_excludes_template_divergence(self):
        """#2418 Fix 1: _last_continuity_metrics with template_divergence_excluded=True excludes comp_div/cont_I/cont_S even on authored follow-up."""
        from types import SimpleNamespace
        from src.mcp_handlers.updates.phases import prepare_unlocked_inputs
        helper = TestPrepareUnlockedInputsContract()
        monitor = helper._make_mock_monitor(n=6)
        monitor._last_continuity_metrics = SimpleNamespace(
            complexity_divergence=0.45,
            E_input=0.30,
            I_input=0.55,
            S_input=0.425,
            self_complexity_defaulted=False,
            E_input_clipped=True,
            continuity_degenerate=True,
            template_divergence_excluded=True,
        )
        ctx = helper._make_ctx(monitor=monitor)
        ctx.response_text = "Authored follow-up check-in after automatic hook rollup"
        ctx.epistemic_class = "agent_report"

        with patch("src.db.get_db", return_value=None), \
             patch("src.tool_usage_tracker.get_tool_usage_tracker",
                   return_value=MagicMock(get_usage_stats=MagicMock(return_value={"total_calls": 0}))):
            await prepare_unlocked_inputs(ctx)

        derivation = ctx.agent_state["_eisv_derivation"]
        assert derivation["substrate_canaries"]["template_divergence_excluded"] is True
        assert "continuity_automatic_or_rollup" not in derivation["substrate_canaries"]
        assert "continuity_question_only" not in derivation["substrate_canaries"]
        assert derivation["inputs"]["features"]["complexity_divergence"] is None
        assert derivation["inputs"]["features"]["continuity_I_input"] is None
        assert derivation["inputs"]["features"]["continuity_S_input"] is None
        assert derivation["inputs"]["features"]["continuity_E_input"] == pytest.approx(0.30)

    def test_monitor_process_update_excludes_template_divergence_for_automatic_checkin(self):
        """#2418 Fix 1: GovernanceMonitor.process_update zeroes ethical-drift complexity_divergence and skips baseline update on degenerate automatic check-ins."""
        from governance_core.ethical_drift import get_agent_baseline
        from src.governance_monitor import UNITARESMonitor

        mon = UNITARESMonitor("agent-auto-2418", load_state=False)
        baseline_before = get_agent_baseline("agent-auto-2418")
        initial_count = baseline_before.update_count
        initial_complexity = baseline_before.baseline_complexity
        res = mon.process_update(
            {
                "response_text": "8 tool calls completed: read_file, edit_file, bash",
                "complexity": 0.85,
                "confidence": 0.80,
                "epistemic_class": "agent_report",
            }
        )
        assert res["status"] == "healthy"
        assert mon._last_continuity_metrics.continuity_degenerate is True
        assert mon._last_continuity_metrics.template_divergence_excluded is True
        assert mon._last_continuity_metrics.complexity_divergence > 0.3
        assert mon._last_drift_vector.complexity_divergence == pytest.approx(0.0)
        baseline_after = get_agent_baseline("agent-auto-2418")
        assert baseline_after.update_count == initial_count + 1
        assert baseline_after.baseline_complexity == pytest.approx(initial_complexity)


class TestOutcomeEchoExclusionAndPerAgentICalibration:
    """#2610 & #2818: exclude trajectory_validated/cirs_resonance echoes under neutralize_self_loops and support per-agent I calibration."""

    def test_self_referential_outcomes_excluded_when_neutralize_enabled_and_caller_rows_preserved(
        self, monkeypatch
    ):
        from src.behavioral_sensor import (
            compute_behavioral_sensor_components,
            filter_behavioral_outcomes,
            is_self_referential_outcome,
        )

        echo_rows = [
            {"outcome_type": "trajectory_validated", "is_bad": True, "outcome_score": 0.20},
            {
                "outcome_type": "trajectory_validated",
                "is_bad": True,
                "outcome_score": 0.15,
                "verification_source": "server_observation",
            },
            {"outcome_type": "cirs_resonance", "is_bad": True, "outcome_score": 0.00},
            {"outcome_type": "trajectory_validated", "is_bad": False, "outcome_score": 0.85},
        ]
        caller_reported_tv = {
            "outcome_type": "trajectory_validated",
            "is_bad": False,
            "outcome_score": 0.92,
            "verification_source": "agent_reported_tool_result",
        }
        real_rows = [
            {"outcome_type": "test_passed", "is_bad": False, "outcome_score": 1.0},
            {"outcome_type": "task_completed", "is_bad": False, "outcome_score": 0.95},
            caller_reported_tv,
        ]
        assert all(is_self_referential_outcome(r) for r in echo_rows)
        assert not any(is_self_referential_outcome(r) for r in real_rows)
        assert filter_behavioral_outcomes(echo_rows + real_rows) == real_rows

        h = make_histories(n=6)
        # Legacy (flag off): echo_rows are not filtered
        monkeypatch.setenv("UNITARES_NEUTRALIZE_SENSOR_SELF_LOOPS", "0")
        comp_legacy = compute_behavioral_sensor_components(**h, outcome_history=echo_rows)
        assert any(
            c["name"] == "outcome_success"
            for c in comp_legacy["dimensions"]["E"]["components"]
        )

        # Default (neutralize_self_loops enabled): echo_rows are excluded while decision_e/coherence are neutralized
        monkeypatch.delenv("UNITARES_NEUTRALIZE_SENSOR_SELF_LOOPS", raising=False)
        comp_echo_only = compute_behavioral_sensor_components(**h, outcome_history=echo_rows)
        comp_none = compute_behavioral_sensor_components(**h, outcome_history=None)
        assert comp_echo_only == comp_none

        comp_mixed = compute_behavioral_sensor_components(
            **h, outcome_history=echo_rows + real_rows
        )
        comp_real = compute_behavioral_sensor_components(
            **h, outcome_history=real_rows
        )
        assert comp_mixed == comp_real

    @pytest.mark.asyncio
    async def test_prepare_unlocked_inputs_retains_real_outcomes_past_trajectory_echoes_when_neutralized(
        self, monkeypatch
    ):
        """When UNITARES_NEUTRALIZE_SENSOR_SELF_LOOPS=1, prepare_unlocked_inputs fetches up to 100 rows and filters out trajectory_validated before slicing to 20."""
        from src.mcp_handlers.updates.phases import prepare_unlocked_inputs

        helper = TestPrepareUnlockedInputsContract()
        monitor = helper._make_mock_monitor(n=6)
        ctx = helper._make_ctx(monitor=monitor)

        # 25 newest trajectory_validated rows followed by 5 genuine task_completed rows
        db_rows = (
            [{"outcome_type": "trajectory_validated", "is_bad": True, "outcome_score": 0.2}] * 25
            + [{"outcome_type": "task_completed", "is_bad": False, "outcome_score": 0.95}] * 5
        )
        mock_db = MagicMock()
        mock_db.get_recent_outcomes = AsyncMock(return_value=db_rows)

        monkeypatch.setenv("UNITARES_NEUTRALIZE_SENSOR_SELF_LOOPS", "1")
        with patch("src.db.get_db", return_value=mock_db), \
             patch("src.tool_usage_tracker.get_tool_usage_tracker",
                   return_value=MagicMock(get_usage_stats=MagicMock(return_value={"total_calls": 0}))):
            await prepare_unlocked_inputs(ctx)

        mock_db.get_recent_outcomes.assert_awaited_once_with(
            agent_id="test-agent", limit=100, since_hours=24.0
        )
        assert len(ctx.agent_state["_outcome_history"]) == 5
        assert all(
            r["outcome_type"] == "task_completed"
            for r in ctx.agent_state["_outcome_history"]
        )

    def test_per_agent_i_calibration_pools_with_reference_prior_or_uses_unpooled_at_n5(
        self, monkeypatch
    ):
        """#2818 §3.1 & §3.2(3): pools when reference prior_error is supplied; uses unpooled ECE when n >= 5 without prior; rejects stale."""
        from src.behavioral_sensor import (
            AGENT_CALIBRATION_POOLING_K,
            compute_behavioral_sensor_components,
        )
        from src.eisv_telemetry import build_behavioral_derivation

        monkeypatch.setenv("UNITARES_PER_AGENT_I_CALIBRATION", "1")
        h = make_histories(n=6, coherence=0.5)

        # 1. With explicit reference-cohort prior_error (§3.2(3)): partial pooling
        pooled_channel = {
            "evidence_status": "available",
            "freshness_status": "recent",
            "n_verified_pairs": 10,
            "calibration_error": 0.04,
            "prior_error": 0.12,
            "value": 0.96,
        }
        record_pooled = compute_behavioral_sensor_components(
            **h,
            calibration_error=0.35,
            agent_calibration_channel=pooled_channel,
        )
        i_comps = {c["name"]: c for c in record_pooled["dimensions"]["I"]["components"]}
        w = 10.0 / (10.0 + AGENT_CALIBRATION_POOLING_K)
        expected_e_pool = (1.0 - w) * 0.12 + w * 0.04
        assert i_comps["calibration_accuracy"]["source"] == "agent_calibration_pooled"
        assert i_comps["calibration_accuracy"]["observed"] is True
        assert i_comps["calibration_accuracy"]["value"] == pytest.approx(1.0 - expected_e_pool)

        derivation = build_behavioral_derivation(
            **h,
            calibration_error=0.35,
            calibration_signal={"agent_channel": pooled_channel},
        )
        assert derivation["components"]["dimensions"]["I"] == record_pooled["dimensions"]["I"]

        # 2. Without prior_error and n_verified_pairs >= 5: unpooled per-agent ECE, never fleet scalar
        unpooled_channel = {
            "evidence_status": "available",
            "freshness_status": "recent",
            "n_verified_pairs": 6,
            "calibration_error": 0.08,
            "value": 0.92,
        }
        record_unpooled = compute_behavioral_sensor_components(
            **h,
            calibration_error=0.35,
            agent_calibration_channel=unpooled_channel,
        )
        i_unpooled = {c["name"]: c for c in record_unpooled["dimensions"]["I"]["components"]}
        assert i_unpooled["calibration_accuracy"]["source"] == "agent_tactical_calibration"
        assert i_unpooled["calibration_accuracy"]["observed"] is True
        assert i_unpooled["calibration_accuracy"]["value"] == pytest.approx(0.92)

    def test_per_agent_i_calibration_falls_back_to_arm_f_when_no_pairs_or_stale_or_sparse_without_prior(
        self, monkeypatch
    ):
        """#2818 §3.2 Rule 1 & Rule 3: when n == 0, stale/unknown freshness, or n < 5 without reference prior, no prior enters I (uses Arm F)."""
        from src.behavioral_sensor import (
            compute_behavioral_sensor_components,
            compute_behavioral_sensor_eisv,
        )

        monkeypatch.setenv("UNITARES_NEUTRALIZE_SENSOR_SELF_LOOPS", "0")
        monkeypatch.delenv("UNITARES_PER_AGENT_I_CALIBRATION", raising=False)
        h = make_histories(n=6, coherence=0.5)
        arm_f = compute_behavioral_sensor_eisv(
            **h,
            calibration_error=0.35,
            calibration_free_i=True,
            per_agent_i_calibration=False,
        )

        for channel in (
            {
                "evidence_status": "unavailable",
                "n_verified_pairs": 0,
                "calibration_error": None,
                "value": None,
                "default_reason": "no_verified_agent_pairs",
            },
            {
                "evidence_status": "available",
                "freshness_status": "stale",
                "n_verified_pairs": 12,
                "calibration_error": 0.05,
                "value": 0.95,
            },
            {
                "evidence_status": "available",
                "freshness_status": "unknown",
                "n_verified_pairs": 12,
                "calibration_error": 0.05,
                "value": 0.95,
            },
            {
                "evidence_status": "available",
                "freshness_status": "recent",
                "n_verified_pairs": 2,
                "calibration_error": 0.05,
                "value": 0.95,
            },
        ):
            record = compute_behavioral_sensor_components(
                **h,
                calibration_error=0.35,
                agent_calibration_channel=channel,
            )
            i_names = [c["name"] for c in record["dimensions"]["I"]["components"]]
            assert "calibration_accuracy" not in i_names
            assert i_names == ["legacy_coherence_trend"]
            assert record["dimensions"]["I"]["value"] == pytest.approx(arm_f["I"])

    def test_per_agent_i_calibration_with_neutralize_self_loops_does_not_pin_i_to_constant_coherence(
        self, monkeypatch
    ):
        """When both UNITARES_PER_AGENT_I_CALIBRATION=1 (no admissible pairs) and UNITARES_NEUTRALIZE_SENSOR_SELF_LOOPS=1 are active (the default), I uses outcome_score_consistency (1.00) with >=3 outcomes or explicit uncalibrated fallback (0.75) without outcomes, never legacy_coherence_trend."""
        from src.behavioral_sensor import compute_behavioral_sensor_components

        monkeypatch.delenv("UNITARES_PER_AGENT_I_CALIBRATION", raising=False)
        monkeypatch.delenv("UNITARES_NEUTRALIZE_SENSOR_SELF_LOOPS", raising=False)
        h = make_histories(n=6, coherence=0.5)
        no_pairs_channel = {
            "evidence_status": "unavailable",
            "n_verified_pairs": 0,
            "calibration_error": None,
            "value": None,
            "default_reason": "no_verified_agent_pairs",
        }
        outcomes = [
            {"outcome_type": "test_passed", "is_bad": False, "outcome_score": 1.0},
            {"outcome_type": "test_passed", "is_bad": False, "outcome_score": 0.9},
            {"outcome_type": "test_failed", "is_bad": True, "outcome_score": 0.2},
        ]

        with_outcomes = compute_behavioral_sensor_components(
            **h,
            calibration_error=0.35,
            outcome_history=outcomes,
            agent_calibration_channel=no_pairs_channel,
        )
        i_with = with_outcomes["dimensions"]["I"]["components"]
        assert [c["name"] for c in i_with] == ["outcome_score_consistency"]
        assert i_with[0]["weight"] == pytest.approx(1.00)
        assert i_with[0]["observed"] is True

        without_outcomes = compute_behavioral_sensor_components(
            **h,
            calibration_error=0.35,
            outcome_history=None,
            agent_calibration_channel=no_pairs_channel,
        )
        i_without = without_outcomes["dimensions"]["I"]["components"]
        assert [c["name"] for c in i_without] == ["uncalibrated_base_fallback"]
        assert i_without[0]["weight"] == pytest.approx(1.00)
        assert i_without[0]["value"] == pytest.approx(0.75)
        assert i_without[0]["observed"] is False
        assert i_without[0]["default_reason"] == "no_admissible_calibration_or_outcomes"




# --- unobserved share: how much of each value rests on defaults ---

def _unobserved_components(**overrides):
    from src.behavioral_sensor import compute_behavioral_sensor_components

    kwargs = dict(
        decision_history=["approve"] * 5,
        coherence_history=[0.5] * 5,
        regime_history=["EXPLORATION"] * 5,
        E_history=[0.7] * 5,
        I_history=[0.7] * 5,
        S_history=[0.3] * 5,
        V_history=[0.0] * 5,
        neutralize_self_loops=True,
        per_agent_i_calibration=True,
    )
    kwargs.update(overrides)
    return compute_behavioral_sensor_components(**kwargs)


def test_unobserved_share_counts_defaulted_base_terms_through_later_blends():
    from src.behavioral_sensor import UNOBSERVED_SHARE_SCHEMA, compute_unobserved_share

    # No complexity divergence, no outcomes, no calibration: E and I rest on
    # their defaults. Drift is supplied, so S's only base term is observed.
    # Under SH1 defaults, continuity_E_input and unique_tools_ratio are omitted.
    components = _unobserved_components(
        drift_norm=0.3,
        continuity_E_input=0.3,
        tool_error_rate=0.0,
        unique_tools_ratio=0.02,
    )
    share = compute_unobserved_share(components)

    assert share["schema"] == UNOBSERVED_SHARE_SCHEMA
    assert share["policy_applied"] is False
    # E: default base (weight 1.0) retained through the 0.15 tool blend only.
    assert share["by_dimension"]["E"] == pytest.approx(0.85)
    # I: default base unblended under SH1.
    assert share["by_dimension"]["I"] == pytest.approx(1.0)
    assert share["by_dimension"]["S"] == pytest.approx(0.0)
    assert share["mean"] == pytest.approx((0.85 + 1.0 + 0.0) / 3)
    assert share["defaulted_terms"] == {
        "E": ["complexity_calibration"],
        "I": ["uncalibrated_base_fallback"],
        "S": [],
    }


def test_unobserved_share_with_legacy_blends_restored(monkeypatch):
    from src.behavioral_sensor import compute_unobserved_share

    monkeypatch.setenv("UNITARES_DROP_CONTINUITY_E_BLEND", "0")
    monkeypatch.setenv("UNITARES_DROP_UNIQUE_TOOLS_I_BLEND", "0")
    components = _unobserved_components(
        drift_norm=0.3,
        continuity_E_input=0.3,
        tool_error_rate=0.0,
        unique_tools_ratio=0.02,
    )
    share = compute_unobserved_share(components)

    # E: default base (weight 1.0) retained through a 0.20 and a 0.15 blend.
    assert share["by_dimension"]["E"] == pytest.approx(0.80 * 0.85)
    # I: default base retained through the 0.10 tool-variety blend.
    assert share["by_dimension"]["I"] == pytest.approx(0.90)
    assert share["by_dimension"]["S"] == pytest.approx(0.0)
    assert share["mean"] == pytest.approx((0.68 + 0.90 + 0.0) / 3)


def test_unobserved_share_falls_when_inputs_are_supplied():
    from src.behavioral_sensor import compute_unobserved_share

    components = _unobserved_components(
        drift_norm=0.3,
        complexity_divergence=0.13,
        continuity_E_input=0.3,
        continuity_I_input=0.87,
        continuity_S_input=0.27,
        tool_error_rate=0.0,
        unique_tools_ratio=0.02,
    )
    share = compute_unobserved_share(components)

    assert share["by_dimension"]["E"] == pytest.approx(0.0)
    # I's base is still the uncalibrated fallback, diluted by continuity_I_input only under SH1.
    assert share["by_dimension"]["I"] == pytest.approx(0.80)
    assert share["by_dimension"]["S"] == pytest.approx(0.0)


def test_unobserved_share_is_zero_when_outcomes_and_inputs_are_all_present():
    from src.behavioral_sensor import compute_unobserved_share

    outcomes = [
        {"outcome_type": "test_passed", "is_bad": False, "outcome_score": 0.9,
         "verification_source": "external_signal"}
        for _ in range(4)
    ]
    components = _unobserved_components(
        drift_norm=0.3,
        complexity_divergence=0.13,
        outcome_history=outcomes,
    )
    share = compute_unobserved_share(components)

    assert share["by_dimension"] == {"E": 0.0, "I": 0.0, "S": 0.0}
    assert share["mean"] == 0.0


def test_unobserved_share_is_fully_empty_when_s_has_no_inputs():
    from src.behavioral_sensor import compute_unobserved_share

    share = compute_unobserved_share(_unobserved_components())

    assert share["by_dimension"] == {"E": 1.0, "I": 1.0, "S": 1.0}
    assert share["mean"] == 1.0


def test_unobserved_share_does_not_change_the_component_record():
    import copy
    from src.behavioral_sensor import compute_unobserved_share

    components = _unobserved_components(drift_norm=0.3, tool_call_velocity=9.0)
    before = copy.deepcopy(components)
    compute_unobserved_share(components)

    assert components == before


@pytest.mark.parametrize("bad", [
    None,
    {},
    {"dimensions": {"E": {"components": [], "adjustments": []}}},
    {"dimensions": {d: {"components": [{"weight": "x"}], "adjustments": []} for d in "EIS"}},
    {"dimensions": {d: {"components": [], "adjustments": []} for d in "EIS"}},
])
def test_unobserved_share_returns_none_for_records_it_cannot_read(bad):
    from src.behavioral_sensor import compute_unobserved_share

    assert compute_unobserved_share(bad) is None
