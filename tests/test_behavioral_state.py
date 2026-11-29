"""Tests for BehavioralEISV: EMA convergence, bounds, history, bootstrap."""

import pytest
from src.behavioral_state import (
    BehavioralEISV,
    BOOTSTRAP_E,
    BOOTSTRAP_I,
    BOOTSTRAP_S,
    BOOTSTRAP_V,
    BOOTSTRAP_UPDATES,
    MAX_HISTORY,
)


class TestBehavioralEISVBasics:
    """Basic construction and defaults."""

    def test_default_values(self):
        state = BehavioralEISV()
        assert state.E == BOOTSTRAP_E
        assert state.I == BOOTSTRAP_I
        assert state.S == BOOTSTRAP_S
        assert state.V == BOOTSTRAP_V
        assert state.update_count == 0
        assert state.confidence == 0.0

    def test_single_update(self):
        state = BehavioralEISV()
        state.update(0.8, 0.7, 0.1)
        assert state.update_count == 1
        assert state.E != BOOTSTRAP_E  # should have moved toward 0.8
        assert state.I != BOOTSTRAP_I  # should have moved toward 0.7
        assert len(state.E_history) == 1

    def test_v_ema_converges_toward_gap(self):
        """V should converge toward E-I gap after many constant updates."""
        state = BehavioralEISV()
        for _ in range(200):
            state.update(0.9, 0.3, 0.2)
        assert state.V > 0  # E > I → positive V
        # After many updates, V should be close to (E - I) but not exactly equal
        assert abs(state.V - (state.E - state.I)) < 0.05

    def test_v_ema_lag_on_reversal(self):
        """V should lag behind sudden E-I reversals (EMA smoothing)."""
        state = BehavioralEISV()
        # Settle with E > I
        for _ in range(50):
            state.update(0.9, 0.3, 0.2)
        v_before = state.V
        assert v_before > 0
        # Reverse: I > E
        state.update(0.3, 0.9, 0.2)
        # V should still be positive (lag), not instantly flip
        assert state.V > 0
        # But slightly smaller than before
        assert state.V < v_before

    def test_alpha_v_affects_convergence(self):
        """Different alpha_V should produce different convergence rates."""
        fast = BehavioralEISV()
        fast.alphas["V"] = 0.50
        slow = BehavioralEISV()
        slow.alphas["V"] = 0.05
        for _ in range(20):
            fast.update(0.9, 0.3, 0.2)
            slow.update(0.9, 0.3, 0.2)
        # Fast should be closer to the E-I gap
        fast_gap = abs(fast.V - (fast.E - fast.I))
        slow_gap = abs(slow.V - (slow.E - slow.I))
        assert fast_gap < slow_gap


class TestEMAConvergence:
    """EMA should converge to the observation value over time."""

    def test_converges_to_constant_input(self):
        state = BehavioralEISV()
        target_E, target_I, target_S = 0.8, 0.6, 0.3
        for _ in range(200):
            state.update(target_E, target_I, target_S)
        # After many updates, should be very close to targets
        assert abs(state.E - target_E) < 0.01
        assert abs(state.I - target_I) < 0.01
        assert abs(state.S - target_S) < 0.01

    def test_responds_to_change(self):
        state = BehavioralEISV()
        # Settle at one value
        for _ in range(50):
            state.update(0.8, 0.8, 0.1)
        old_E = state.E
        # Switch to new value
        for _ in range(50):
            state.update(0.3, 0.3, 0.8)
        # Should have moved significantly toward new value
        assert state.E < old_E - 0.2
        assert state.S > 0.3


class TestBounds:
    """All values should stay within valid ranges."""

    def test_clamps_inputs(self):
        state = BehavioralEISV()
        state.update(1.5, -0.5, 2.0)
        assert 0.0 <= state.E <= 1.0
        assert 0.0 <= state.I <= 1.0
        assert 0.0 <= state.S <= 1.0
        assert -1.0 <= state.V <= 1.0

    def test_extreme_values_stay_bounded(self):
        state = BehavioralEISV()
        for _ in range(100):
            state.update(1.0, 0.0, 1.0)
        assert 0.0 <= state.E <= 1.0
        assert 0.0 <= state.I <= 1.0
        assert 0.0 <= state.S <= 1.0
        assert -1.0 <= state.V <= 1.0


class TestHistory:
    """History arrays should be capped and correct."""

    def test_history_grows_with_updates(self):
        state = BehavioralEISV()
        for _ in range(10):
            state.update(0.5, 0.5, 0.2)
        assert len(state.E_history) == 10
        assert len(state.I_history) == 10
        assert len(state.S_history) == 10
        assert len(state.V_history) == 10

    def test_history_capped_at_max(self):
        state = BehavioralEISV()
        for _ in range(MAX_HISTORY + 50):
            state.update(0.5, 0.5, 0.2)
        assert len(state.E_history) == MAX_HISTORY
        assert len(state.I_history) == MAX_HISTORY

    def test_history_keeps_recent(self):
        state = BehavioralEISV()
        for i in range(MAX_HISTORY + 10):
            state.update(i / (MAX_HISTORY + 10), 0.5, 0.2)
        # Last entry should be the most recent E value
        assert state.E_history[-1] == state.E


class TestBootstrap:
    """Bootstrap behavior: confidence ramp and faster alpha."""

    def test_confidence_ramp(self):
        state = BehavioralEISV()
        assert state.confidence == 0.0
        for _ in range(5):
            state.update(0.5, 0.5, 0.2)
        assert state.confidence == pytest.approx(0.5)
        for _ in range(5):
            state.update(0.5, 0.5, 0.2)
        assert state.confidence == pytest.approx(1.0)

    def test_bootstrap_moves_faster(self):
        """During bootstrap, alpha is higher → state moves faster toward obs."""
        bootstrap = BehavioralEISV()
        settled = BehavioralEISV()
        # Pre-settle the "settled" one
        for _ in range(BOOTSTRAP_UPDATES + 10):
            settled.update(0.5, 0.5, 0.2)
        # Now give both the same observation
        bootstrap.update(0.9, 0.9, 0.1)
        old_settled_E = settled.E
        settled.update(0.9, 0.9, 0.1)
        # Bootstrap should have moved MORE toward 0.9
        bootstrap_delta = abs(bootstrap.E - BOOTSTRAP_E)
        settled_delta = abs(settled.E - old_settled_E)
        assert bootstrap_delta > settled_delta

    def test_full_confidence_after_bootstrap(self):
        state = BehavioralEISV()
        for _ in range(BOOTSTRAP_UPDATES):
            state.update(0.5, 0.5, 0.2)
        assert state.confidence == 1.0


class TestTrend:
    """Trend detection from history."""

    def test_positive_trend(self):
        state = BehavioralEISV()
        for i in range(10):
            state.update(0.3 + i * 0.05, 0.5, 0.2)
        assert state.trend("E") > 0

    def test_negative_trend(self):
        state = BehavioralEISV()
        for i in range(10):
            state.update(0.8 - i * 0.05, 0.5, 0.2)
        assert state.trend("E") < 0

    def test_stable_trend(self):
        state = BehavioralEISV()
        for _ in range(10):
            state.update(0.5, 0.5, 0.2)
        assert abs(state.trend("E")) < 0.01

    def test_trend_with_no_history(self):
        state = BehavioralEISV()
        assert state.trend("E") == 0.0


class TestSerialization:
    """to_dict / from_dict round-trip."""

    def test_round_trip(self):
        state = BehavioralEISV()
        for _ in range(15):
            state.update(0.7, 0.6, 0.3)
        d = state.to_dict_with_history()
        restored = BehavioralEISV.from_dict(d)
        assert restored.E == pytest.approx(state.E, abs=1e-4)
        assert restored.I == pytest.approx(state.I, abs=1e-4)
        assert restored.S == pytest.approx(state.S, abs=1e-4)
        assert restored.V == pytest.approx(state.V, abs=1e-4)
        assert restored.update_count == state.update_count
        assert len(restored.E_history) == len(state.E_history)

    def test_from_empty_dict(self):
        state = BehavioralEISV.from_dict({})
        assert state.E == BOOTSTRAP_E
        assert state.update_count == 0

    def test_to_dict_basic(self):
        state = BehavioralEISV()
        state.update(0.8, 0.7, 0.3)
        d = state.to_dict()
        assert "E" in d
        assert "I" in d
        assert "S" in d
        assert "V" in d
        assert "confidence" in d
        assert "updates" in d
        # Basic dict should NOT have history
        assert "E_history" not in d


def test_to_dict_for_persistence_round_trips_baseline_without_histories():
    """Lean DB-persistence snapshot: restores baseline maturity (Welford stats +
    update_count) but omits the bulky history arrays. (Fleet starvation fix.)"""
    from src.behavioral_state import BehavioralEISV

    src = BehavioralEISV()
    for _ in range(30):
        src.update(0.31, 0.81, 0.24)
    assert src.is_baselined is True

    blob = src.to_dict_for_persistence()
    # History arrays omitted (the whole point — avoid per-row DB bloat)
    assert "E_history" not in blob
    assert "obs_history" not in blob
    # But baseline_stats + counts present
    assert "baseline_stats" in blob
    assert blob["updates"] == 30

    restored = BehavioralEISV.from_dict(blob)
    assert restored.update_count == 30
    assert restored.is_baselined is True
    # Welford baseline survived → z-scoring works post-restore
    assert restored._baseline_E.count == src._baseline_E.count


class TestRawObsPersistence:
    """to_dict_for_persistence carries this check-in's raw (pre-EMA) observation
    so a forward raw series is reconstructable from append-only DB rows."""

    def test_raw_obs_absent_before_any_update(self):
        state = BehavioralEISV()
        assert "raw_obs" not in state.to_dict_for_persistence()

    def test_raw_obs_is_latest_observation(self):
        state = BehavioralEISV()
        state.update(0.8, 0.7, 0.2)
        state.update(0.3, 0.4, 0.85)  # the latest raw input
        d = state.to_dict_for_persistence()
        assert d["raw_obs"] == [0.3, 0.4, 0.85]

    def test_raw_obs_reflects_clamping_not_smoothing(self):
        state = BehavioralEISV()
        state.update(0.6, 0.6, 0.3)  # the first reading seeds the values
        state.update(1.5, -0.2, 0.5)  # clamped to [0,1] in update()
        d = state.to_dict_for_persistence()
        # raw obs is the clamped input, NOT the EMA-smoothed E/I/S
        assert d["raw_obs"] == [1.0, 0.0, 0.5]
        assert d["raw_obs"] != [round(state.E, 4), round(state.I, 4), round(state.S, 4)]


class TestPreEmaInnovationTelemetry:
    """Observational pre-EMA innovation (obs - prior_smoothed) exposes single-step
    shocks attenuated by EMA without altering SH1 smoothed state."""

    def test_innovation_absent_before_any_update_and_none_on_seed(self):
        state = BehavioralEISV()
        assert "innovation" not in state.to_dict_for_persistence()

        state.update(0.8, 0.7, 0.2)
        d = state.to_dict_for_persistence()
        assert d["innovation"] == {"E": None, "I": None, "S": None, "V": None}

    def test_innovation_captures_exact_unsmoothed_shock_across_all_axes(self):
        from src.behavioral_state import BOOTSTRAP_UPDATES, DEFAULT_ALPHAS

        state = BehavioralEISV()
        for _ in range(BOOTSTRAP_UPDATES):
            state.update(0.8, 0.7, 0.2)  # converge post-bootstrap to E=0.8, I=0.7, S=0.2, V=0.1
        prior_e = state.E
        state.update(0.3, 0.4, 0.85)  # raw_V = -0.1 -> V innovation = -0.1 - 0.1 = -0.2
        d = state.to_dict_for_persistence()
        assert d["innovation"] == {"E": -0.5, "I": -0.3, "S": 0.65, "V": -0.2}
        # Post-bootstrap EMA alpha_E = 0.12 attenuates the -0.5 shock by 88% (-0.06 move)
        assert state.E == pytest.approx(prior_e + DEFAULT_ALPHAS["E"] * (-0.5), abs=1e-6)

    def test_runtime_queries_build_eisv_semantics_surfaces_and_sanitizes_innovation(self):
        from types import SimpleNamespace
        from src.services.runtime_queries import build_eisv_semantics

        metrics = {"E": 0.75, "I": 0.7, "S": 0.2, "V": 0.05}
        state = BehavioralEISV()
        state.update(0.8, 0.7, 0.2)
        mon = SimpleNamespace(_behavioral_state=state, _behavioral_obs_source="behavioral_sensor")
        seed_view = build_eisv_semantics(metrics, mon)
        assert seed_view["behavioral_eisv"]["innovation"] == {
            "E": None, "I": None, "S": None, "V": None,
        }

        state.update(0.3, 0.4, 0.85)
        shock_view = build_eisv_semantics(metrics, mon)
        assert shock_view["behavioral_eisv"]["innovation"] == {
            "E": -0.5, "I": -0.3, "S": 0.65, "V": -0.2,
        }

        # Legacy *_state.json restore (obs_history present, last_innovation None) -> None
        legacy = BehavioralEISV.from_dict({
            "E": 0.7, "I": 0.8, "S": 0.2, "V": -0.1, "updates": 5,
            "obs_history": [[0.7, 0.8, 0.2]],
        })
        legacy_view = build_eisv_semantics(
            metrics, SimpleNamespace(_behavioral_state=legacy, _behavioral_obs_source="behavioral_sensor")
        )
        assert legacy_view["behavioral_eisv"]["innovation"] is None

        # Corrupt bool / NaN / inf values sanitize to None without dropping behavioral_eisv
        state.last_innovation = {
            "E": True, "I": float("nan"), "S": float("inf"), "V": -0.123456, "extra": 9.9,
        }
        sanitized = build_eisv_semantics(metrics, mon)["behavioral_eisv"]["innovation"]
        assert sanitized == {"E": None, "I": None, "S": None, "V": -0.1235}

    def test_held_axes_reset_innovation_to_none_not_stale_surprise(self):
        state = BehavioralEISV(hold_unread=True)
        state.update(0.8, 0.7, 0.2)
        state.update(0.3, 0.4, 0.85)
        prior_i = state.I
        state.update(None, 0.9, None)
        d = state.to_dict_for_persistence()
        assert d["innovation"]["E"] is None
        assert d["innovation"]["S"] is None
        assert d["innovation"]["V"] is None
        assert d["innovation"]["I"] == round(0.9 - prior_i, 4)

    def test_from_dict_legacy_rows_default_innovation_to_none_not_zero(self):
        # Legacy DB snapshot (no obs_history, no innovation)
        legacy = {"E": 0.7, "I": 0.8, "S": 0.2, "V": -0.1, "updates": 5}
        restored = BehavioralEISV.from_dict(legacy)
        assert restored.last_innovation is None
        assert "innovation" not in restored.to_dict_for_persistence()

        # Legacy *_state.json file (has obs_history, no innovation): must NOT
        # fabricate {"E": None, ...} before the next update().
        legacy_file = {
            "E": 0.7, "I": 0.8, "S": 0.2, "V": -0.1, "updates": 5,
            "obs_history": [[0.71, 0.82, 0.19]],
        }
        restored_file = BehavioralEISV.from_dict(legacy_file)
        assert restored_file.last_innovation is None
        assert "innovation" not in restored_file.to_dict_with_history()
        assert "innovation" not in restored_file.to_dict_for_persistence()

        # Post-PR seed round-trip via to_dict_with_history preserves all-None dict
        seeded = BehavioralEISV()
        seeded.update(0.8, 0.7, 0.2)
        seeded_rt = BehavioralEISV.from_dict(seeded.to_dict_with_history())
        assert seeded_rt.last_innovation == {"E": None, "I": None, "S": None, "V": None}
        assert seeded_rt.to_dict_with_history()["innovation"] == {
            "E": None, "I": None, "S": None, "V": None,
        }

        # Post-PR DB snapshot round-trip preserves last_innovation in memory
        # without emitting orphaned innovation when raw_obs is absent pre-update
        state = BehavioralEISV()
        state.update(0.8, 0.7, 0.2)
        state.update(0.5, 0.6, 0.4)
        round_tripped = BehavioralEISV.from_dict(state.to_dict_for_persistence())
        assert round_tripped.last_innovation == {"E": -0.3, "I": -0.1, "S": 0.2, "V": -0.2}
        pre_update_blob = round_tripped.to_dict_for_persistence()
        assert "raw_obs" not in pre_update_blob
        assert "innovation" not in pre_update_blob

    def test_hand_built_hold_off_state_computes_innovation_from_update_count(self):
        state = BehavioralEISV(E=0.7, I=0.8, S=0.2, V=-0.1, update_count=10, hold_unread=False)
        state.update(0.5, 0.9, 0.3)
        d = state.to_dict_for_persistence()
        assert d["innovation"] == {"E": -0.2, "I": 0.1, "S": 0.1, "V": -0.3}
