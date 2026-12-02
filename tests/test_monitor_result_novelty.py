"""Novelty gate for the mirror's complexity-calibration line.

`_complexity_divergence_novel` (src/monitor_result.py) decides whether
the divergence is worth surfacing AGAIN: first threshold crossing or a
materially changed signed gap only. Dogfood 2026-06-10: a stable
session-long gap repeated the same mirror line on every check-in.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from src.monitor_result import _complexity_divergence_novel


def _monitor():
    return SimpleNamespace(_last_surfaced_complexity_gap=None)


def _cm(self_cx, derived_cx):
    divergence = abs((self_cx if self_cx is not None else 0.0) - derived_cx)
    return SimpleNamespace(
        self_complexity=self_cx,
        derived_complexity=derived_cx,
        complexity_divergence=divergence,
    )


def test_first_crossing_is_novel():
    m = _monitor()
    assert _complexity_divergence_novel(m, _cm(0.7, 0.3)) is True
    assert m._last_surfaced_complexity_gap == pytest.approx(0.4)


def test_stable_gap_not_novel_on_repeat():
    m = _monitor()
    assert _complexity_divergence_novel(m, _cm(0.7, 0.3)) is True
    assert _complexity_divergence_novel(m, _cm(0.7, 0.3)) is False
    # Small wobble within the delta is still the same gap.
    assert _complexity_divergence_novel(m, _cm(0.72, 0.35)) is False


def test_materially_changed_gap_is_novel_again():
    m = _monitor()
    assert _complexity_divergence_novel(m, _cm(0.7, 0.3)) is True
    assert _complexity_divergence_novel(m, _cm(0.9, 0.3)) is True
    assert m._last_surfaced_complexity_gap == pytest.approx(0.6)


def test_direction_flip_is_novel():
    """Signed-gap tracking: over→under-reporting of equal magnitude must
    register even though |divergence| is unchanged."""
    m = _monitor()
    assert _complexity_divergence_novel(m, _cm(0.5, 0.3)) is True   # gap +0.2
    assert _complexity_divergence_novel(m, _cm(0.3, 0.5)) is True   # gap −0.2
    assert m._last_surfaced_complexity_gap == pytest.approx(-0.2)


def test_below_threshold_never_novel_and_keeps_state():
    m = _monitor()
    assert _complexity_divergence_novel(m, _cm(0.7, 0.3)) is True
    # Dip below the line threshold: not novel, and the last surfaced gap
    # is retained so returning to the SAME gap does not re-fire.
    assert _complexity_divergence_novel(m, _cm(0.4, 0.3)) is False
    assert m._last_surfaced_complexity_gap == pytest.approx(0.4)
    assert _complexity_divergence_novel(m, _cm(0.7, 0.3)) is False


def test_none_self_complexity_treated_as_zero():
    m = _monitor()
    cm = _cm(None, 0.5)
    assert cm.complexity_divergence == pytest.approx(0.5)
    assert _complexity_divergence_novel(m, cm) is True
    assert m._last_surfaced_complexity_gap == pytest.approx(-0.5)


def test_monitor_without_attribute_uses_getattr_default():
    """Defensive: a monitor object predating the attribute (or a test
    stub) starts from None."""
    bare = SimpleNamespace()
    assert _complexity_divergence_novel(bare, _cm(0.7, 0.3)) is True
    assert bare._last_surfaced_complexity_gap == pytest.approx(0.4)


def test_build_result_exposes_policy_and_unapplied_enforcement_layers():
    """process_update payloads should not collapse EISV measurement,
    policy choice, and actuator state into one opaque decision field."""
    from src.monitor_result import build_result

    monitor = SimpleNamespace(
        agent_id="agent-policy-separation",
        _last_continuity_metrics=None,
        _last_restorative_status=None,
        _last_drift_vector=None,
        _gains_modulated=False,
        adaptive_governor=None,
        state=SimpleNamespace(CE_history=[], resonance_events=0, damping_applied_count=0),
    )
    decision = {
        "action": "pause",
        "sub_action": "coherence_pause",
        "reason": "Coherence needs attention",
        "guidance": "Simplify and regroup",
        "critical": True,
        "basin": "low",
        "margin": "critical",
        "nearest_edge": "coherence",
    }
    metrics = {
        "E": 0.42,
        "I": 0.38,
        "S": 0.41,
        "V": -0.18,
        "coherence": 0.31,
        "risk_score": 0.72,
        "phi": 0.24,
        "verdict": "high-risk",
        "void_active": False,
    }
    oscillation = SimpleNamespace(oi=0.0, flips=0, resonant=False, trigger=None)

    result = build_result(
        monitor,
        status="critical",
        decision=decision,
        metrics=metrics,
        confidence=0.67,
        confidence_metadata={"source": "external"},
        task_type_adjustment=None,
        trajectory_validation=None,
        oscillation_state=oscillation,
        response_tier="proceed",
        cirs_result=None,
        damping_result=None,
    )

    assert result["decision"] == decision
    assert result["policy_evaluation"] == {
        "policy_name": "monitor_decision",
        "policy_version": "v1",
        "action": "pause",
        "sub_action": "coherence_pause",
        "reason": "Coherence needs attention",
        "guidance": "Simplify and regroup",
        "inputs": {
            "basin": "low",
            "policy_basin": "low",
            "policy_basin_source": "monitor_decision.classify_basin",
            "primary_eisv_source": None,
            "coherence": 0.31,
            "coherence_source": None,
            "coherence_role": None,
            "margin": "critical",
            "nearest_edge": "coherence",
            "phi": 0.24,
            "risk_score": 0.72,
            "risk_score_latest": None,
            # The S setpoint σ the basin was detrended by; this stub monitor
            # never ran make_decision, so none is recorded.
            "s_setpoint": None,
            "verdict": "high-risk",
            "verdict_source": None,
            "void_active": False,
        },
        "measurement_role": "EISV/risk/coherence are policy inputs, not the actuator itself.",
    }
    assert result["enforcement"] == {
        "schema": "governance.enforcement.v1",
        "scope": "runtime_circuit_breaker",
        "requested": True,
        "applied": False,
        "mode": "circuit_breaker_candidate",
        "basis": "policy_request",
        "actor": None,
        "effect": None,
        "actuation_id": None,
        "applied_at": None,
        "note": (
            "Policy requested enforcement. This envelope is the pre-actuation "
            "candidate; the authenticated update boundary applies it as a circuit "
            "breaker (agent metadata -> status=paused, blocking later writes) and "
            "overwrites this with applied=true. A non-actuating path (e.g. "
            "simulate) leaves it unapplied."
        ),
    }


def test_risk_attribution_decomposes_by_provenance():
    """Dogfood 2026-06-13 P0 + driver-accuracy correction 2026-06-28: the result
    must expose WHAT drove the risk, grouped by provenance. The Φ-drift norm is
    a COMPUTED quantity (not labeled self-attested), and the driver is reported
    honestly: cold-start (no warm behavioral signal) → the Φ cold-start prior."""
    from src.monitor_result import _build_risk_attribution

    drift = SimpleNamespace(norm=0.84)
    cm = SimpleNamespace(complexity_divergence=0.55)
    behavioral = SimpleNamespace(risk=0.006, verdict="safe")
    metrics = {"risk_score": 0.72, "verdict": "high-risk"}

    # No behavioral_confidence passed → sub-warmup → Φ cold-start prior.
    attr = _build_risk_attribution(metrics, drift, cm, behavioral)

    assert attr["risk_score"] == 0.72
    assert attr["verdict"] == "high-risk"
    assert attr["primary_driver"] == "phi_cold_start"
    # The drift norm is computed, not mislabeled self-attested.
    assert attr["sources"]["phi_drift"]["provenance"] == "computed"
    assert attr["sources"]["phi_drift"]["ethical_drift_norm"] == pytest.approx(0.84)
    assert attr["sources"]["derived"]["provenance"] == "derived"
    assert attr["sources"]["derived"]["complexity_divergence"] == pytest.approx(0.55)
    # The least-self-attested signal is labeled "measured" and surfaced.
    assert attr["sources"]["behavioral"]["provenance"] == "measured"
    assert attr["sources"]["behavioral"]["risk"] == pytest.approx(0.006)
    assert attr["sources"]["behavioral"]["verdict"] == "safe"


def test_policy_holds_the_cold_start_maturity_gate_and_enforcement_points_to_it():
    from src.monitor_result import _build_enforcement_stub, _build_policy_evaluation

    gate = {
        "outcome": "shadow_would_defer",
        "would_defer": True,
        "actuation_scope": "fallback_risk_pause_deferral",
        "actuation_applied": False,
        "enforcement_basis": "phi_cold_start_unconfirmed_shadow",
    }
    decision = {
        "action": "pause",
        "sub_action": "risk_pause",
        "reason": "high-risk",
        "cold_start_confirmation": gate,
    }
    metrics = {
        "risk_score": 0.78,
        "verdict": "high-risk",
        "verdict_source": "phi_cold_start",
        "primary_eisv_source": "ode_fallback",
    }

    policy = _build_policy_evaluation(decision, metrics)
    enforcement = _build_enforcement_stub(decision)

    assert policy["inputs"]["verdict_source"] == "phi_cold_start"
    assert policy["maturity_gate"] == gate
    assert enforcement["requested"] is True
    assert enforcement["applied"] is False
    assert enforcement["scope"] == "runtime_circuit_breaker"
    assert enforcement["actuation_id"] is None
    assert enforcement["basis"] == "phi_cold_start_unconfirmed_shadow"
    # One copy: policy_evaluation holds the record, enforcement names its path.
    assert "maturity_gate" not in enforcement
    assert "policy_evaluation.maturity_gate" in enforcement["scope_note"]
    assert "confirmation-deferral" in enforcement["scope_note"]

    decision["gap_suppressed"] = True
    decision["action"] = "proceed"
    assert _build_enforcement_stub(decision)["basis"] == "gap_suppressed"


def test_policy_and_enforcement_surface_non_authored_cold_start_guard():
    from src.monitor_result import _build_enforcement_stub, _build_policy_evaluation

    epistemic_gate = {
        "schema": "eisv.cold-start-epistemic-guard.v1",
        "applied": True,
        "epistemic_class": "substrate_interpretation",
        "enforcement_basis": "non_authored_phi_cold_start_deferred",
    }
    decision = {
        "action": "proceed",
        "sub_action": "guide",
        "reason": "non-authored Phi cold-start pause deferred",
        "original_action": "pause",
        "original_sub_action": "risk_pause",
        "cold_start_epistemic_deferred": True,
        "cold_start_epistemic_gate": epistemic_gate,
    }

    policy = _build_policy_evaluation(decision, {})
    enforcement = _build_enforcement_stub(decision)

    assert policy["epistemic_gate"] == epistemic_gate
    assert policy["suppression"]["cold_start_epistemic_deferred"] is True
    assert enforcement["requested"] is False
    assert enforcement["applied"] is False
    assert enforcement["mode"] == "advisory"
    assert enforcement["basis"] == "non_authored_phi_cold_start_deferred"
    assert "epistemic_gate" not in enforcement


def test_a_full_result_carries_each_cold_start_gate_record_once():
    """Grok dogfood 2026-12-02: a full check-in repeated the ~1.5 KB maturity
    gate under decision, policy_evaluation and enforcement. The monitor result
    keeps it once, at the path telemetry, the state SQL and the docs read."""
    from src.governance_monitor import UNITARESMonitor

    monitor = UNITARESMonitor("gate-once", load_state=False)
    result = monitor.process_update({
        "response_text": "Investigated the dogfood finding.",
        "complexity": 0.35,
    })

    gate = result["policy_evaluation"]["maturity_gate"]
    assert gate["schema"] == "eisv.cold-start-confirmation.v1"
    assert "cold_start_confirmation" not in result["decision"]
    assert "cold_start_epistemic_gate" not in result["decision"]
    assert "maturity_gate" not in result["enforcement"]
    assert "epistemic_gate" not in result["enforcement"]
    wire = json.dumps(result, default=str)
    assert wire.count('"eisv.cold-start-confirmation.v1"') == 1
    # The enforcement basis still reads through the gate.
    assert result["enforcement"]["basis"] == gate["enforcement_basis"]


def test_the_returned_decision_omits_both_gate_records_and_leaves_the_input_intact():
    """Both decision gate keys are stripped from the returned copy; the builders
    still receive the monitor's own decision with the records attached."""
    from src.monitor_result import (
        _build_enforcement_stub,
        _build_policy_evaluation,
        _decision_for_result,
    )

    maturity = {"schema": "eisv.cold-start-confirmation.v1", "enforcement_basis": "advisory_policy"}
    epistemic = {
        "schema": "eisv.cold-start-epistemic-guard.v1",
        "applied": True,
        "enforcement_basis": "non_authored_phi_cold_start_deferred",
    }
    decision = {
        "action": "proceed",
        "sub_action": "guide",
        "cold_start_epistemic_deferred": True,
        "cold_start_confirmation": maturity,
        "cold_start_epistemic_gate": epistemic,
    }

    returned = _decision_for_result(decision)
    policy = _build_policy_evaluation(decision, {})
    enforcement = _build_enforcement_stub(decision)

    assert returned == {
        "action": "proceed",
        "sub_action": "guide",
        "cold_start_epistemic_deferred": True,
    }
    assert decision["cold_start_confirmation"] is maturity
    assert decision["cold_start_epistemic_gate"] is epistemic
    wire = json.dumps(
        {"decision": returned, "policy_evaluation": policy, "enforcement": enforcement}
    )
    assert wire.count('"eisv.cold-start-confirmation.v1"') == 1
    assert wire.count('"eisv.cold-start-epistemic-guard.v1"') == 1
    assert enforcement["basis"] == "non_authored_phi_cold_start_deferred"


def test_risk_attribution_handles_missing_signals():
    """No drift/continuity/behavioral computed → None, never a crash, and
    still labeled by provenance."""
    from src.monitor_result import _build_risk_attribution

    attr = _build_risk_attribution(
        {"risk_score": 0.26, "verdict": "safe"}, None, None, None
    )
    assert attr["sources"]["phi_drift"]["ethical_drift_norm"] is None
    assert attr["sources"]["derived"]["complexity_divergence"] is None
    assert attr["sources"]["behavioral"]["risk"] is None
    assert attr["sources"]["behavioral"]["verdict"] is None


def test_build_result_includes_risk_attribution():
    """build_result must always surface risk_attribution so every verdict
    states whether it was driven by self-reported vs measured signal."""
    from src.monitor_result import build_result

    monitor = SimpleNamespace(
        agent_id="agent-risk-attr",
        _last_continuity_metrics=SimpleNamespace(
            complexity_divergence=0.3,
            self_complexity=0.6,
            derived_complexity=0.3,
            overconfidence_signal=False,
            underconfidence_signal=False,
            E_input=0.5,
            I_input=0.5,
            S_input=0.2,
            calibration_weight=1.0,
        ),
        _last_restorative_status=None,
        _last_drift_vector=SimpleNamespace(
            norm=0.9,
            norm_squared=0.81,
            calibration_deviation=0.1,
            complexity_divergence=0.3,
            coherence_deviation=0.2,
            stability_deviation=0.1,
        ),
        _gains_modulated=False,
        adaptive_governor=None,
        _last_surfaced_complexity_gap=None,
        _behavioral_state=SimpleNamespace(to_dict=lambda: {}, is_baselined=False),
        state=SimpleNamespace(
            CE_history=[],
            resonance_events=0,
            damping_applied_count=0,
            update_count=5,
            current_rho=0.0,
            self_complexity=None,
        ),
    )
    decision = {"action": "pause", "sub_action": "risk_pause", "basin": "high"}
    metrics = {"risk_score": 0.72, "verdict": "high-risk"}
    oscillation = SimpleNamespace(oi=0.0, flips=0, resonant=False, trigger=None)

    behavioral = SimpleNamespace(
        health="healthy",
        verdict="safe",
        risk=0.006,
        coherence=0.9,
        components={},
        guidance="continue working normally.",
    )

    result = build_result(
        monitor,
        status="warning",
        decision=decision,
        metrics=metrics,
        confidence=0.1,
        confidence_metadata={"source": "external"},
        task_type_adjustment=None,
        trajectory_validation=None,
        oscillation_state=oscillation,
        response_tier="proceed",
        cirs_result=None,
        damping_result=None,
        behavioral_assessment=behavioral,
    )

    assert "risk_attribution" in result
    assert result["risk_attribution"]["sources"]["phi_drift"]["ethical_drift_norm"] == pytest.approx(0.9)
    assert result["risk_attribution"]["sources"]["behavioral"]["risk"] == pytest.approx(0.006)
    assert result["behavioral"]["assessment"]["coherence_source"] == "behavioral_assessment"
    assert result["behavioral"]["assessment"]["coherence_role"] == "behavioral_update_consistency"


def test_simulate_update_does_not_consume_novelty():
    """Review finding (PR #603): simulate_update runs the full governance
    cycle, including result building, which advances the novelty gate.
    The simulation must save/restore the gap so a dry run doesn't
    consume the agent's first REAL surfacing of the complexity line."""
    from src.governance_monitor import UNITARESMonitor

    monitor = UNITARESMonitor(agent_id="test-sim-novelty-gap")
    assert monitor._last_surfaced_complexity_gap is None

    # Large reported-vs-derived gap: short text + complexity 0.9 is the
    # shape reproduced against the live server (derived ≈ 0, Δ ≈ 0.9).
    agent_state = {"response_text": "ok", "complexity": 0.9}

    monitor.simulate_update(dict(agent_state))
    assert monitor._last_surfaced_complexity_gap is None, (
        "simulation burned the novelty gate — the first real check-in "
        "would silently lose the complexity line"
    )

    # The real path still engages the gate.
    monitor.process_update(dict(agent_state))
    assert monitor._last_surfaced_complexity_gap is not None
