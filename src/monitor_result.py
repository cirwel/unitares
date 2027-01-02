"""Result assembly for governance monitor process_update."""

from datetime import datetime, timezone
from typing import Dict

from governance_core import get_agent_baseline
from src.coherence_provenance import (
    BEHAVIORAL_COHERENCE_SOURCE,
    BEHAVIORAL_UPDATE_CONSISTENCY_ROLE,
)
from src.drift_telemetry import record_drift
from src.logging_utils import get_logger

logger = get_logger(__name__)

# Eligibility threshold for the complexity-calibration signal. CANONICAL —
# response_formatter (mirror line) and updates/enrichments
# (_get_complexity_disagreement, KG-search gate) import this rather than
# repeating the literal, so the three gates can't drift apart.
DIVERGENCE_LINE_THRESHOLD = 0.15
# The signal is NOVEL only on the first crossing or when the signed gap
# moves by more than this since the last surfaced value.
_DIVERGENCE_NOVELTY_DELTA = 0.10


# Cold-start gate records the monitor attaches to the decision. Each is lifted
# once into policy_evaluation (maturity_gate / epistemic_gate), the path the
# telemetry, the state SQL and the docs read. The result's decision and
# enforcement carried the same object as well, so a full check-in repeated
# ~1.5 KB three times (Grok dogfood 2026-12-02).
_DECISION_GATE_KEYS = ("cold_start_confirmation", "cold_start_epistemic_gate")


def _decision_for_result(decision: Dict) -> Dict:
    """The decision as returned, without the gate records policy_evaluation holds."""
    return {k: v for k, v in decision.items() if k not in _DECISION_GATE_KEYS}


_POLICY_INPUT_FIELDS = (
    "coherence",
    "coherence_source",
    "coherence_role",
    "risk_score",
    "phi",
    "verdict",
    "verdict_source",
    "void_active",
)


def _build_policy_evaluation(decision: Dict, metrics: Dict,
                             latest_risk: float = None,
                             s_setpoint: float = None) -> Dict:
    """Describe the policy layer that consumed measurements.

    EISV/risk/coherence are instrument readings. ``monitor_decision`` is the
    policy layer that maps those readings to guidance/action. Keeping this
    envelope distinct from ``decision`` lets clients and operators inspect the
    policy without treating the measurement itself as the actuator.

    ``risk_score`` here is the value the gate ran on; ``risk_score_latest`` is
    the most-recent raw observation. Surfacing both makes the relationship
    explicit so a reader can never conclude "the policy never sees the latest
    value" (F2) — and the fast-trip below acts on it.

    ``s_setpoint`` is the S setpoint σ the basin's HIGH bound was detrended by
    (``classify_basin``), recorded so a replay of ``basin`` from the persisted
    ODE values needs no class-label fold. None when the caller did not supply
    it; rows written before it was recorded were classified with σ = 0.
    """
    policy_basin = decision.get("basin")
    inputs = {
        # Backward-compatible field: this is the basin consumed by
        # monitor_decision, not necessarily the same state presentation that
        # later agent-facing response fields compute. New source fields below
        # make that distinction explicit.
        "basin": policy_basin,
        "policy_basin": policy_basin,
        "policy_basin_source": "monitor_decision.classify_basin",
        "primary_eisv_source": metrics.get("primary_eisv_source"),
        **{field: metrics.get(field) for field in _POLICY_INPUT_FIELDS},
        "risk_score_latest": (
            latest_risk if latest_risk is not None
            else metrics.get("latest_risk_score")
        ),
        "margin": decision.get("margin"),
        "nearest_edge": decision.get("nearest_edge"),
        "s_setpoint": s_setpoint,
    }
    evaluation = {
        "policy_name": "monitor_decision",
        "policy_version": "v1",
        "action": decision.get("action"),
        "sub_action": decision.get("sub_action"),
        "reason": decision.get("reason"),
        "guidance": decision.get("guidance"),
        "inputs": inputs,
        "measurement_role": "EISV/risk/coherence are policy inputs, not the actuator itself.",
    }
    hard_stop_provenance = decision.get("hard_stop_provenance")
    if isinstance(hard_stop_provenance, dict):
        evaluation["hard_stop_provenance"] = hard_stop_provenance
    if metrics.get("primary_eisv_source") and metrics.get("primary_eisv_source") != "ode_fallback":
        evaluation["state_source_note"] = (
            "policy_evaluation.inputs.basin is the decision-time policy basin; "
            "agent-facing state/metrics may use the primary EISV source named "
            "in inputs.primary_eisv_source."
        )
    suppression = {
        key: decision[key]
        for key in (
            "original_action",
            "original_sub_action",
            "gap_suppressed",
            "warmup_structural_suppressed",
            "cold_start_epistemic_deferred",
        )
        if key in decision
    }
    if suppression:
        evaluation["suppression"] = suppression
    maturity_gate = decision.get("cold_start_confirmation")
    if isinstance(maturity_gate, dict):
        evaluation["maturity_gate"] = maturity_gate
    epistemic_gate = decision.get("cold_start_epistemic_gate")
    if isinstance(epistemic_gate, dict):
        evaluation["epistemic_gate"] = epistemic_gate
    if decision.get("latest_risk_fast_trip"):
        evaluation["latest_risk_fast_trip"] = decision["latest_risk_fast_trip"]
    return evaluation


def _build_enforcement_stub(decision: Dict) -> Dict:
    """Describe actuator state before the runtime boundary applies it."""
    requested = decision.get("action") in {"pause", "reject"}
    maturity_gate = decision.get("cold_start_confirmation")
    maturity_gate = maturity_gate if isinstance(maturity_gate, dict) else None
    epistemic_gate = decision.get("cold_start_epistemic_gate")
    epistemic_gate = epistemic_gate if isinstance(epistemic_gate, dict) else None
    if decision.get("cold_start_epistemic_deferred"):
        basis = (
            (epistemic_gate or {}).get("enforcement_basis")
            or "non_authored_phi_cold_start_deferred"
        )
    elif decision.get("gap_suppressed"):
        basis = "gap_suppressed"
    elif decision.get("warmup_structural_suppressed"):
        basis = "warmup_structural_suppressed"
    elif maturity_gate is not None:
        basis = maturity_gate.get("enforcement_basis")
    else:
        basis = "policy_request" if requested else "advisory_policy"
    enforcement = {
        "schema": "governance.enforcement.v1",
        "scope": "runtime_circuit_breaker",
        "requested": requested,
        "applied": False,
        "mode": "circuit_breaker_candidate" if requested else "advisory",
        "basis": basis,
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
            if requested else
            "No enforcement requested by policy."
        ),
    }
    if maturity_gate is not None:
        # The gate record itself lives once, in policy_evaluation; basis above
        # already carries its enforcement_basis.
        enforcement["scope_note"] = (
            "enforcement.applied describes the runtime circuit breaker; "
            "policy_evaluation.maturity_gate.actuation_* describes only the "
            "dormant cold-start confirmation-deferral policy."
        )
    return enforcement


def _build_risk_attribution(
    metrics: Dict,
    drift_vector,
    continuity_metrics,
    behavioral_assessment,
    baseline_status: Dict = None,
    *,
    behavioral_confidence=None,
) -> Dict:
    """Decompose the risk/verdict by signal provenance.

    Reports the *actual* verdict driver rather than a fixed label. With Φ
    demoted to telemetry (the default, ``UNITARES_PHI_TELEMETRY_ONLY=1``), the
    post-warmup verdict IS the independent behavioral assessment (z-scores vs
    the agent's own baseline + absolute floors); the Φ path — fed by an
    ethical-drift vector the server computes, part of which can depend on the
    agent's reported complexity and confidence — is telemetry.
    Pre-warmup (behavioral confidence < 0.3) the verdict falls back to the Φ
    cold-start prior. The decomposition lets a reader see *what* drove the
    verdict and how much of it is self-attested vs measured (dogfood
    2026-06-13, P0; driver-accuracy correction 2026-06-28). All inputs here
    are already computed elsewhere in the result; this only re-exposes them
    grouped by provenance.
    """
    # Determine the ACTUAL verdict driver instead of hardcoding "self_reported".
    # Mirrors resolve_verdict_risk (governance_monitor.py): with Φ telemetry
    # (default) the warm behavioral verdict is authoritative; otherwise Φ floors;
    # pre-warmup the verdict is the Φ cold-start prior.
    from config.governance_config import (
        GovernanceConfig as _GovConfig,
        phi_telemetry_only as _phi_telemetry_only,
    )

    from src.cold_start_risk_confirmation import classify_verdict_driver

    primary_driver = classify_verdict_driver(
        behavioral_confidence=behavioral_confidence,
        behavioral_verdict=getattr(behavioral_assessment, "verdict", None),
        behavioral_enabled=_GovConfig.BEHAVIORAL_VERDICT_ENABLED,
        phi_telemetry=_phi_telemetry_only(),
    )
    # An enabled verification floor is a separately surfaced independent
    # override.  When it owns this row, report that effective source rather
    # than silently retaining the base Phi/behavioral label.
    if metrics.get("verdict_source") == "independent_verification_floor":
        primary_driver = "independent_verification_floor"
    elif metrics.get("verdict_source") == "insufficient_reading":
        # Decided in process_update, which knows the check-in count; this
        # function sees only the confidence and would name the Phi prior.
        primary_driver = "insufficient_reading"

    # With UNITARES_STATED_CONFIDENCE_ESTIMATOR_INERT on, the drift vector
    # never sees the confidence the agent states, so the text must not say it can.
    from src.confidence import confidence_statement_inert_enabled
    statement_inert = confidence_statement_inert_enabled()
    calibration_fallback_text = (
        "uses a fixed 0.6 whether or not this agent states a confidence, "
        "compared with its own running baseline. "
        if statement_inert else
        "compares the confidence this agent reports (a fixed 0.6 when it "
        "reports none) with its own running baseline. "
    )
    cold_start_confidence_text = (
        "calibration component does not read the confidence you report "
        "(see phi_drift for the defaults used). "
        if statement_inert else
        "calibration component can depend on the confidence you report "
        "(see phi_drift for the defaults used when you omit either). "
    )
    phi_drift: Dict = {
        "provenance": "computed",
        "description": (
            "Norm of the ethical-drift vector that feeds the Φ telemetry. The "
            "server computes it, but its inputs are of mixed provenance. "
            "Coherence deviation and decision-consistency come from this "
            "agent's server-side state. Complexity divergence is the gap "
            "between the server's complexity estimate and the complexity the "
            "agent reports (an MCP check-in that omits it is read as 0.5; a "
            "direct call that omits it gets a fixed divergence of 0.2). "
            "Calibration error comes from the server-wide record of stated "
            "confidence against graded outcomes (all agents, not this one "
            "alone) once that record has enough samples; until then it "
            + calibration_fallback_text +
            "The agent's self-reported ethical_drift is not blended into this "
            "vector and is never an input to it, so a [1,1,1] report and a "
            "[0,0,0] report are scored the same. "
            "Φ is telemetry by default, so this drives the live verdict only "
            "pre-warmup (the cold-start prior)."
        ),
        "ethical_drift_norm": (
            float(drift_vector.norm)
            if drift_vector is not None and hasattr(drift_vector, "norm")
            else None
        ),
    }

    derived: Dict = {
        "provenance": "derived",
        "description": (
            "Gap between self-reported and server-derived complexity. Derived "
            "from inputs, but the self-reported half is still caller-supplied."
        ),
        "complexity_divergence": (
            float(continuity_metrics.complexity_divergence)
            if continuity_metrics is not None
            and hasattr(continuity_metrics, "complexity_divergence")
            else None
        ),
    }

    behavioral: Dict = {
        "provenance": "measured",
        "description": (
            "Per-agent behavioral EISV assessment (EMA z-scores vs this agent's "
            "own baseline + absolute floors, plus tool-outcome signals) — the "
            "least self-attested input. With Φ demoted to telemetry (default "
            "UNITARES_PHI_TELEMETRY_ONLY=1), once warm (confidence >= 0.3) this IS "
            "the verdict: it replaces the Φ floor and can de-escalate it. Before "
            "warmup it is telemetry-only and the verdict falls back to the Φ "
            "cold-start prior. (Under the non-default phi_telemetry=False it is "
            "escalate-only and cannot lower a worse Φ.) Stronger "
            "verification/adversarial weighting is reserved for v2."
        ),
        "risk": (
            float(behavioral_assessment.risk)
            if behavioral_assessment is not None
            else None
        ),
        "verdict": (
            behavioral_assessment.verdict
            if behavioral_assessment is not None
            else None
        ),
    }

    if primary_driver == "independent_verification_floor":
        note = (
            "An enabled self-report-independent verification floor raised this "
            "verdict. The base Phi/behavioral source remains visible in the "
            "verification and policy maturity records."
        )
    elif primary_driver == "behavioral_assessment":
        note = (
            "This verdict is the independent behavioral assessment (EMA "
            "residuals vs this agent's own baseline + absolute floors). Φ and "
            "your reported ethical_drift are telemetry here, not the driver."
        )
    elif primary_driver == "insufficient_reading":
        note = (
            "No verdict was drawn. You are past cold start by check-in count, "
            "but too few behavioral readings have been supplied for the "
            "assessment to hold authority, so nothing was scored. 'safe' here means "
            "nothing was measured, not that anything was cleared. Φ is "
            "telemetry and did not decide. Reporting complexity and "
            "confidence with a check-in supplies the readings."
        )
    elif primary_driver == "phi_floor":
        note = (
            "Behavioral is warm but Φ-telemetry is disabled (non-default): the "
            "verdict is the more-severe of Φ and behavioral, with Φ flooring — "
            "behavioral can escalate but not lower a worse Φ."
        )
    else:
        note = (
            "Behavioral baseline not yet warm (confidence < 0.3): the verdict uses "
            "the Φ cold-start prior, computed from server state and the drift "
            "vector described under phi_drift, whose complexity-divergence "
            "component depends on the complexity you report and whose "
            + cold_start_confidence_text +
            "Your self-reported ethical_drift does not enter it; the "
            "behavioral signal is not yet weighted."
        )

    attribution = {
        "risk_score": metrics.get("risk_score"),
        "verdict": metrics.get("verdict"),
        "primary_driver": primary_driver,
        "note": note,
        "sources": {
            "phi_drift": phi_drift,
            "derived": derived,
            "behavioral": behavioral,
        },
    }

    # F1(b): during behavioral bootstrap the phi-based risk keys on
    # baseline-deviation terms that sit near zero, so risk_score is NOT
    # discriminative of absolute drift magnitude — it does not move under a
    # worsening drift vector. Flag it explicitly (mirroring restorative's
    # `suppressed` pattern) rather than letting a reader treat a confident
    # margin-to-PAUSE as meaningful in this window. The real fix is a
    # baseline-independent drift floor + v2 behavioral weighting (F1a / v2).
    if baseline_status is not None:
        is_baselined = bool(baseline_status.get("is_baselined", False))
        completed = baseline_status.get("updates_completed")
        target = baseline_status.get("baseline_target")
        until = None
        if isinstance(completed, int) and isinstance(target, int):
            until = max(0, target - completed)
        attribution["discriminability"] = {
            "baselined": is_baselined,
            "non_discriminative": not is_baselined,
            "updates_completed": completed,
            "baseline_target": target,
            "updates_until_baseline": until,
            "note": (
                None if is_baselined else
                "Behavioral baseline not yet established — risk_score keys on "
                "baseline-deviation terms that are ~0 during bootstrap and does "
                "not track absolute drift magnitude. Treat risk_score (and any "
                "margin-to-PAUSE derived from it) as non-discriminative until "
                "baselined; rely on the ethical_drift norm in sources.phi_drift "
                "directly."
            ),
        }

    return attribution


def _complexity_divergence_novel(monitor, cm) -> bool:
    """True when the complexity divergence is worth surfacing again.

    Novelty gate for the mirror's complexity-calibration line: only the
    first threshold crossing, or a materially changed SIGNED gap
    (magnitude shift > _DIVERGENCE_NOVELTY_DELTA, which includes
    direction flips), counts as novel. A stable session-long gap
    repeating the same line on every check-in is noise, not signal
    (dogfood 2026-06-10). The signed gap (self − derived) is tracked
    rather than |divergence| so an over→under-reporting flip of equal
    magnitude still registers.

    Mutates ``monitor._last_surfaced_complexity_gap`` when returning
    True — deliberate, documented on the attribute
    (governance_monitor.__init__). Not persisted, and per-monitor-
    instance: after a restart — or once per worker under multi-process
    serving, where each worker holds its own monitor cache — the line
    may fire anew (acceptable session-scoped novelty; degrades toward
    the old always-fire behavior, never to wrong output).
    """
    if cm.complexity_divergence <= DIVERGENCE_LINE_THRESHOLD:
        return False
    self_cx = cm.self_complexity if cm.self_complexity is not None else 0.0
    signed_gap = self_cx - cm.derived_complexity
    last_gap = getattr(monitor, '_last_surfaced_complexity_gap', None)
    if last_gap is None or abs(signed_gap - last_gap) > _DIVERGENCE_NOVELTY_DELTA:
        monitor._last_surfaced_complexity_gap = signed_gap
        return True
    return False


def build_result(
    monitor,
    status: str,
    decision: Dict,
    metrics: Dict,
    confidence: float,
    confidence_metadata: Dict,
    task_type_adjustment,
    trajectory_validation,
    oscillation_state,
    response_tier: str,
    cirs_result,
    damping_result,
    behavioral_assessment=None,
) -> Dict:
    """Assemble the final result dict returned by process_update().

    Pure dict construction — no state mutations except drift telemetry recording.
    """
    from config.governance_config import GovernanceConfig as GovConfig

    result = {
        'status': status,
        'decision': _decision_for_result(decision),
        'policy_evaluation': _build_policy_evaluation(
            decision, metrics,
            latest_risk=(
                float(monitor.state.risk_history[-1])
                if getattr(getattr(monitor, 'state', None), 'risk_history', None)
                else None
            ),
            s_setpoint=getattr(monitor, '_last_basin_s_setpoint', None),
        ),
        'enforcement': _build_enforcement_stub(decision),
        'metrics': metrics,
        'timestamp': datetime.now(timezone.utc).isoformat(),
        'confidence_reliability': {
            'reliability': confidence_metadata.get('reliability', 'unknown'),
            'source': confidence_metadata.get('source', 'unknown'),
            'calibration_applied': confidence_metadata.get('calibration_applied', False),
            'calibration_samples': confidence_metadata.get('calibration_samples', 0),
            'external_provided': confidence_metadata.get('external_provided'),
            'derived_cap': confidence_metadata.get('derived_cap'),
            'honesty_note': confidence_metadata.get('honesty_note', 'No metadata available'),
            'coherence_dependency': confidence_metadata.get('eisv', {}).get('coherence_role'),
            'coherence_source': confidence_metadata.get('eisv', {}).get('coherence_source'),
            'coherence_weight': confidence_metadata.get('eisv', {}).get('coherence_weight'),
            'coherence_is_health_evidence': confidence_metadata.get('eisv', {}).get(
                'coherence_is_health_evidence'
            ),
            'shadow_ablations': confidence_metadata.get('shadow_ablations', {}),
            'known_limitations': confidence_metadata.get('known_limitations', []),
        }
    }
    # Under UNITARES_STATED_CONFIDENCE_ESTIMATOR_INERT the source above is the
    # estimator's own on every check-in; this says whether the caller stated a
    # confidence, which the estimator did not use. Absent with the switch off.
    from src.confidence import STATEMENT_REPORTED_KEY

    if STATEMENT_REPORTED_KEY in confidence_metadata:
        result['confidence_reliability'][STATEMENT_REPORTED_KEY] = bool(
            confidence_metadata[STATEMENT_REPORTED_KEY]
        )

    # Verdict provenance: decompose risk by signal source so a reader can see
    # how much of the verdict is self-attested vs measured (dogfood P0).
    _beh = getattr(monitor, '_behavioral_state', None)
    _baseline_status = None
    if _beh is not None:
        from src.behavioral_state import BASELINE_WARMUP_UPDATES
        _baseline_status = {
            "is_baselined": _beh.is_baselined,
            # The count is_baselined is measured in (check-ins that read
            # something, under the hold), so the two cannot disagree.
            "updates_completed": getattr(_beh, 'evidence_count', None),
            "baseline_target": BASELINE_WARMUP_UPDATES,
        }
    result['risk_attribution'] = _build_risk_attribution(
        metrics,
        monitor._last_drift_vector,
        monitor._last_continuity_metrics,
        behavioral_assessment,
        baseline_status=_baseline_status,
        behavioral_confidence=getattr(_beh, 'confidence', None),
    )

    if task_type_adjustment:
        result['task_type_adjustment'] = task_type_adjustment

    if trajectory_validation is not None:
        result['trajectory_validation'] = trajectory_validation

    # Dual-log continuity metrics
    if monitor._last_continuity_metrics:
        cm = monitor._last_continuity_metrics
        divergence_novel = _complexity_divergence_novel(monitor, cm)
        result['continuity'] = {
            'derived_complexity': cm.derived_complexity,
            'self_reported_complexity': cm.self_complexity,
            'complexity_divergence': cm.complexity_divergence,
            'divergence_novel': divergence_novel,
            'overconfidence_signal': cm.overconfidence_signal,
            'underconfidence_signal': cm.underconfidence_signal,
            'E_input': cm.E_input,
            'I_input': cm.I_input,
            'S_input': cm.S_input,
            'calibration_weight': cm.calibration_weight,
        }

    # Restorative balance status
    if monitor._last_restorative_status and monitor._last_restorative_status.needs_restoration:
        rs = monitor._last_restorative_status
        if monitor.state.update_count <= 3:
            result['restorative'] = {
                'needs_restoration': False,
                'suppressed': True,
                'note': 'Restorative guidance suppressed — not enough check-ins for reliable assessment.',
            }
        else:
            result['restorative'] = {
                'needs_restoration': rs.needs_restoration,
                'reason': rs.reason,
                'suggested_cooldown_seconds': rs.suggested_cooldown_seconds,
                'activity_rate': rs.activity_rate,
                'cumulative_divergence': rs.cumulative_divergence,
            }
            result['guidance'] = (
                f"Consider slowing down: {rs.reason}. "
                f"Suggested cooldown: {rs.suggested_cooldown_seconds}s"
            )

    # Concrete Ethical Drift
    if monitor._last_drift_vector:
        dv = monitor._last_drift_vector
        # #428: wrap each component with meaning + range + ideal at point-of-use.
        # `norm` and `norm_squared` aren't drift dimensions; they pass through
        # with just `value` via the helper.
        from src.governance_glossary import annotate_drift_components
        result['ethical_drift'] = annotate_drift_components({
            'calibration_deviation': dv.calibration_deviation,
            'complexity_divergence': dv.complexity_divergence,
            'coherence_deviation': dv.coherence_deviation,
            'stability_deviation': dv.stability_deviation,
            'norm': dv.norm,
            'norm_squared': dv.norm_squared,
        })

        try:
            drift_kwargs = dict(
                drift_vector=dv,
                agent_id=monitor.agent_id,
                update_count=monitor.state.update_count,
                baseline=(
                    getattr(monitor, '_simulation_baseline', None)
                    or getattr(monitor, '_staged_baseline', None)
                    or get_agent_baseline(monitor.agent_id)
                ),
                decision=decision['action'],
                confidence=confidence,
            )
            if getattr(monitor, '_staged_update', False) is True:
                monitor._pending_drift_telemetry = drift_kwargs
            else:
                record_drift(**drift_kwargs)
        except Exception as e:
            logger.debug(f"Failed to record drift telemetry: {e}")

    # HCK / CIRS metrics
    result['hck'] = {
        'rho': float(getattr(monitor.state, 'current_rho', 0.0)),
        'CE': float(monitor.state.CE_history[-1]) if monitor.state.CE_history else 0.0,
        'gains_modulated': getattr(monitor, '_gains_modulated', False)
    }

    if GovConfig.ADAPTIVE_GOVERNOR_ENABLED and monitor.adaptive_governor is not None:
        result['cirs'] = cirs_result
    else:
        result['cirs'] = {
            'oi': float(oscillation_state.oi),
            'flips': int(oscillation_state.flips),
            'resonant': bool(oscillation_state.resonant),
            'trigger': oscillation_state.trigger,
            'response_tier': response_tier,
            'resonance_events': int(getattr(monitor.state, 'resonance_events', 0)),
            'damping_applied_count': int(getattr(monitor.state, 'damping_applied_count', 0))
        }

        if damping_result and damping_result.damping_applied:
            result['cirs']['damping'] = {
                'd_tau': damping_result.adjustments.get('d_tau', 0),
                'd_beta': damping_result.adjustments.get('d_beta', 0)
            }

    # Behavioral EISV
    if behavioral_assessment is not None:
        # #428: wrap the behavioral verdict so the agent gets meaning +
        # next_action alongside the bare label. Pattern matches
        # ethical_drift wrapping above.
        from src.governance_glossary import explain_verdict
        result['behavioral'] = {
            'state': monitor._behavioral_state.to_dict(),
            'assessment': {
                'health': behavioral_assessment.health,
                'verdict': explain_verdict(
                    behavioral_assessment.verdict,
                    decision_action=decision.get('action'),
                ),
                'risk': behavioral_assessment.risk,
                'coherence': behavioral_assessment.coherence,
                'coherence_source': BEHAVIORAL_COHERENCE_SOURCE,
                'coherence_role': BEHAVIORAL_UPDATE_CONSISTENCY_ROLE,
                'components': behavioral_assessment.components,
                # Axes with no recent reading: not scored, so the verdict
                # says nothing about them (BehavioralEISV.is_scored).
                'unscored_axes': list(
                    getattr(behavioral_assessment, 'unscored_axes', ()) or ()
                ),
                'guidance': behavioral_assessment.guidance,
                'absolute_floor_observation': getattr(
                    monitor,
                    '_last_absolute_floor_observation',
                    None,
                ),
            },
        }
        if monitor._behavioral_state.is_baselined and behavioral_assessment.health != "healthy":
            result['behavioral']['deviation'] = {
                'E': round(monitor._behavioral_state.deviation("E"), 2),
                'I': round(monitor._behavioral_state.deviation("I"), 2),
                'S': round(monitor._behavioral_state.deviation("S"), 2),
                'V': round(monitor._behavioral_state.deviation("V"), 2),
            }

    return result
