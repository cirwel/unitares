"""Warmup structural grace: suppress cold-ODE structural pauses on the first few
process-local cycles after a restart, but ONLY when the restored behavioral
baseline is established and says 'safe'.

Regression for the 2026-06-03 Lumen restart false-pause: the DB behavioral
restore (#575) fixed the risk-ceiling trigger but a residual void_pause remained
on the cold post-restart state (verified: behavioral risk 0.00, yet void_pause).
This guard closes that, gated on the trustworthy baselined+safe behavioral signal
so a genuinely-degraded agent (high risk / non-safe verdict) is never suppressed.
"""
from unittest.mock import patch
import pytest

from config.governance_config import GovernanceConfig
from src.governance_monitor import UNITARESMonitor


def _mon(label="wsg"):
    return UNITARESMonitor(label, load_state=False)


def _baseline_safe(m):
    """Drive the behavioral state to baselined, and stamp the last verdict safe."""
    for _ in range(30):
        m._behavioral_state.update(0.34, 0.74, 0.20)
    assert m._behavioral_state.is_baselined
    m._last_behavioral_verdict = "safe"


def _struct_pause(sub="void_pause", edge="void"):
    return {"action": "pause", "sub_action": sub, "reason": f"{sub} fired", "nearest_edge": edge}


class TestSuppressesWhenBaselinedSafeInWindow:
    @pytest.mark.parametrize("sub", ["void_pause", "coherence_pause", "basin_pause", "cirs_block"])
    def test_structural_pause_suppressed(self, sub):
        m = _mon(); _baseline_safe(m); m._process_local_updates = 1
        with patch("src.governance_monitor.audit_logger.log_warmup_structural_suppressed"):
            out = m._maybe_warmup_structural_suppress(_struct_pause(sub, "coherence" if sub == "cirs_block" else "void"))
        assert out["action"] == "proceed"
        assert out["warmup_structural_suppressed"] is True
        assert out["original_action"] == "pause"
        assert out["original_sub_action"] == sub


class TestNeverSuppresses:
    def test_when_not_baselined(self):
        m = _mon(); m._last_behavioral_verdict = "safe"; m._process_local_updates = 1
        assert not m._behavioral_state.is_baselined
        out = m._maybe_warmup_structural_suppress(_struct_pause())
        assert out["action"] == "pause"

    def test_when_behavioral_not_safe(self):
        m = _mon(); _baseline_safe(m); m._last_behavioral_verdict = "caution"; m._process_local_updates = 1
        out = m._maybe_warmup_structural_suppress(_struct_pause())
        assert out["action"] == "pause"

    def test_oscillation_edge(self):
        m = _mon(); _baseline_safe(m); m._process_local_updates = 1
        out = m._maybe_warmup_structural_suppress(_struct_pause("cirs_block", "oscillation"))
        assert out["action"] == "pause"

    @pytest.mark.parametrize("mode", ["adaptive_v2", "legacy_v0_1"])
    def test_resonant_coherence_or_risk_cirs_block_never_suppressed(self, mode):
        """When coherence_floor or risk_ceiling owns nearest_edge on a resonant
        cirs_block, hard_stop_provenance keeps cirs_resonance in
        independent_hard_stops so warmup grace still refuses to suppress it."""
        from types import SimpleNamespace
        from governance_core.adaptive_governor import AdaptiveGovernor
        from src.cirs import OscillationState
        from src.monitor_decision import make_decision

        m = _mon(); _baseline_safe(m); m._process_local_updates = 1
        state = SimpleNamespace(
            E=0.7, I=0.8, S=0.1, V=0.0, coherence=0.20, void_active=False,
            coherence_history=[], risk_history=[],
        )
        osc = OscillationState(oi=3.2, flips=4, resonant=True, trigger="flips")
        cirs_result = None
        if mode == "adaptive_v2":
            gov = AdaptiveGovernor()
            cirs_result = gov.update(
                coherence=0.20, risk=0.85, verdict="high-risk",
                E_history=[0.7] * 6, I_history=[0.8] * 6,
                S_history=[0.1] * 6, complexity_history=[0.3] * 6,
                V_history=[0.0] * 6,
            )
            cirs_result["resonant"] = True
            cirs_result["flips"] = 4
            cirs_result["hard_stop_provenance"]["observed"]["flips"] = 4
            cirs_result["hard_stop_provenance"]["conditions"]["resonance"] = True

        decision = make_decision(
            state, 0.85, unitares_verdict="high-risk",
            response_tier="hard_block", oscillation_state=osc, cirs_result=cirs_result,
        )
        assert decision["sub_action"] == "cirs_block"
        assert decision["nearest_edge"] == "coherence"
        out = m._maybe_warmup_structural_suppress(decision)
        assert out["action"] == "pause"
        assert "warmup_structural_suppressed" not in out

    @pytest.mark.parametrize(
        ("sub_fn", "expected_sub"),
        [
            (lambda s: setattr(s, "void_active", True), "void_pause"),
            (lambda s: setattr(s, "coherence", 0.35), "coherence_pause"),
            (lambda s: setattr(s, "I", 0.40), "basin_pause"),
        ],
    )
    def test_resonant_non_cirs_structural_pauses_remain_suppressible(self, sub_fn, expected_sub):
        """A restored resonant governor state must NOT defeat warmup grace on
        cold-ODE void_pause, coherence_pause, or basin_pause when response_tier
        is not hard_block."""
        from types import SimpleNamespace
        from src.cirs import OscillationState
        from src.monitor_decision import make_decision

        m = _mon(); _baseline_safe(m); m._process_local_updates = 1
        state = SimpleNamespace(
            E=0.7, I=0.8, S=0.1, V=0.0, coherence=0.50, void_active=False,
            coherence_history=[], risk_history=[],
        )
        sub_fn(state)
        osc = OscillationState(oi=0.5, flips=4, resonant=True, trigger="flips")
        decision = make_decision(
            state, 0.25, unitares_verdict="safe",
            response_tier="safe", oscillation_state=osc, cirs_result=None,
        )
        assert decision["sub_action"] == expected_sub
        assert "cirs_resonance" in decision["hard_stop_provenance"]["independent_hard_stops"]
        with patch("src.governance_monitor.audit_logger.log_warmup_structural_suppressed"):
            out = m._maybe_warmup_structural_suppress(decision)
        assert out["action"] == "proceed"
        assert out["warmup_structural_suppressed"] is True

    def test_risk_pause_not_in_suppressible_set(self):
        m = _mon(); _baseline_safe(m); m._process_local_updates = 1
        out = m._maybe_warmup_structural_suppress(_struct_pause("risk_pause", "risk"))
        assert out["action"] == "pause"

    def test_after_window_closes(self):
        m = _mon(); _baseline_safe(m)
        m._process_local_updates = GovernanceConfig.WARMUP_STRUCTURAL_GRACE_CYCLES + 1
        out = m._maybe_warmup_structural_suppress(_struct_pause())
        assert out["action"] == "pause"

    def test_boundary_last_in_window_still_suppressed(self):
        """cycle == GRACE_CYCLES is the last IN-window cycle (gate is `> CYCLES`).
        Pins the boundary so a future `>=` regression is caught."""
        m = _mon(); _baseline_safe(m)
        m._process_local_updates = GovernanceConfig.WARMUP_STRUCTURAL_GRACE_CYCLES
        with patch("src.governance_monitor.audit_logger.log_warmup_structural_suppressed"):
            out = m._maybe_warmup_structural_suppress(_struct_pause())
        assert out["action"] == "proceed"

    def test_non_pause_untouched(self):
        m = _mon(); _baseline_safe(m); m._process_local_updates = 1
        out = m._maybe_warmup_structural_suppress({"action": "proceed", "sub_action": "approve"})
        assert out["action"] == "proceed"
        assert "warmup_structural_suppressed" not in out

    def test_flag_disabled(self):
        m = _mon(); _baseline_safe(m); m._process_local_updates = 1
        orig = GovernanceConfig.WARMUP_STRUCTURAL_GRACE_ENABLED
        try:
            GovernanceConfig.WARMUP_STRUCTURAL_GRACE_ENABLED = False
            out = m._maybe_warmup_structural_suppress(_struct_pause())
            assert out["action"] == "pause"
        finally:
            GovernanceConfig.WARMUP_STRUCTURAL_GRACE_ENABLED = orig


class TestPerProcessCounter:
    def test_counter_starts_zero_and_increments_per_update(self):
        m = _mon()
        assert m._process_local_updates == 0
        m.process_update({"response_text": "x", "complexity": 0.2})
        assert m._process_local_updates == 1

    def test_counter_not_persisted_in_state(self):
        """The counter lives on the monitor, not GovernanceState — a restored
        state (high lifetime update_count) must not inflate it."""
        m = _mon()
        d = m.state.to_dict()
        assert "_process_local_updates" not in d
        assert "process_local_updates" not in d
