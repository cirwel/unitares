"""Governance vocabulary glossary — embedded at point-of-use.

The dogfood feedback (KG note 2026-05-08T19:05:51, issue #428) flagged that
agents meet UNITARES vocabulary cold and have no way to learn what verdicts,
basins, modes, trajectories, or drift components mean without reading the
documentation. The architect's recommendation: extend the existing
metrics-block range/ideal pattern to every value at point-of-use, not in a
separate glossary doc.

This module is the source of truth for that vocabulary. Helpers wrap a bare
value with `meaning` (and where applicable `next_action`, `range`, `ideal`)
so the value-at-the-call-site self-describes.

Pattern:

    >>> explain_verdict("pause")
    {
      "value": "pause",
      "meaning": "A hold: while it is in force, check-ins and new shared-memory entries are refused, not queued. Under the default observe posture no check-in creates one; a hold made under enforce lasts until it expires (72 h by default), a review lifts it, or an operator resumes the agent.",
      "next_action": "Read the reason and guidance. ..."
    }

The wrapper preserves the original value at "value" so existing consumers
that read `payload["verdict"] == "pause"` keep working when they read
`payload["verdict"]["value"]` instead — but to preserve compatibility the
default convention is: emit BOTH the bare value and a peer "verdict_meta"
field with the explanation. Callers can adopt whichever shape suits them.
"""

from __future__ import annotations

from typing import Any, Dict, Optional


# -----------------------------------------------------------------------------
# EISV DIMENSIONS — the client-visible state-vector contract
# -----------------------------------------------------------------------------

# These definitions describe the behavioral producer. Other producers (including
# physical sensors and ODE fallback) share the field names; read source tags.
# Formulas and provenance: docs/EISV_COMPUTATION.md.
EISV_DIMENSIONS: Dict[str, Dict[str, str]] = {
    "E": {
        "label": "Energy",
        "range": "[0, 1]",
        "description": (
            "With behavioral-sensor inputs: smoothed blend of complexity divergence, "
            "non-echo outcome success, and caller-bound work-tool error rate "
            "(controller decision and coherence-level self-loops and continuity_E_input "
            "are excluded by default under SN1/SH1)."
        ),
        "user_friendly": (
            "Weighted divergence, outcome, and work-tool observations over time "
            "on the behavioral sensor path. Read the source tag for other producers."
        ),
    },
    "I": {
        "label": "Information Integrity",
        "range": "[0, 1]",
        "description": (
            "With behavioral-sensor inputs: smoothed blend of eligible per-agent "
            "tactical calibration accuracy, non-echo outcome-score consistency, and "
            "continuity_I_input (legacy controller coherence-trend, unique_tools_ratio, "
            "and fleet strategic bins are excluded by default under SN1/SH1)."
        ),
        "user_friendly": (
            "Per-agent calibration and consistency features over time on the behavioral "
            "sensor path. Outcome-score consistency measures variation, not success."
        ),
    },
    "S": {
        "label": "Entropy",
        "range": "[0, 1]",
        "description": (
            "With behavioral-sensor inputs: smoothed blend of agent-local drift, "
            "complexity divergence, continuity_S_input, and caller-bound work-tool "
            "call velocity (controller regime-transition and shared fleet drift are "
            "excluded by default under SN1/SD1). Assessment compares this index with "
            "thresholds and a learned baseline."
        ),
        "user_friendly": (
            "Agent-local deviations and work-tool velocity over time with behavioral-sensor "
            "inputs. The raw index and its deviation from your baseline are distinct."
        ),
    },
    "V": {
        "label": "Valence",
        "range": "[-1, 1]",
        "description": (
            "With behavioral-sensor inputs: separately EMA-smoothed raw E_obs - I_obs gap. "
            "Positive records a positive smoothed gap; negative records the "
            "reverse. Its smoothing rate differs from E and I, so it is not "
            "generally their current smoothed values subtracted."
        ),
        "sign_convention": (
            "behavioral state: positive = positive smoothed E_obs - I_obs gap; "
            "negative = negative smoothed gap"
        ),
        "user_friendly": (
            "Direction and persistence of the behavioral E/I observation gap: "
            "positive above zero, negative below zero. "
            "This is a temporal summary of those observations."
        ),
    },
}

EISV_INLINE_SUMMARY = (
    "With behavioral-sensor inputs, EISV fields: E=Energy [0,1] (divergence, outcome, and work-tool observations); "
    "I=Information Integrity [0,1] (per-agent calibration and consistency features); "
    "S=Entropy [0,1] (agent-local deviations and work-tool velocity); "
    "V=Valence [-1,1] (separate EMA of raw E_obs-I_obs; "
    "positive=positive smoothed gap, negative=negative smoothed gap). "
    "Read primary_eisv_source / measurement_source for the producer; "
    "other producers share these field names."
)


# -----------------------------------------------------------------------------
# VERDICTS — issued by governance after each check-in
# -----------------------------------------------------------------------------

VERDICTS: Dict[str, Dict[str, str]] = {
    "proceed": {
        "meaning": "Policy permits continuation.",
        "next_action": "Continue working normally.",
    },
    "guide": {
        "meaning": "Policy permits continuation with guidance.",
        "next_action": "Read the guidance text and adjust approach.",
    },
    "pause": {
        "meaning": "A hold: while it is in force, check-ins and new shared-memory entries are refused, not queued. Under the default observe posture no check-in creates one; a hold made under enforce lasts until it expires (72 h by default), a review lifts it, or an operator resumes the agent.",
        "next_action": (
            "Read the reason and guidance. "
            "self_recovery(action='check') lists your options and what blocks "
            "each one; request_review opens a dialectic review of the hold, and "
            "one already opened is found with dialectic(action='get', agent_id=...)."
        ),
    },
    "reject": {
        "meaning": "Significant concern.",
        "next_action": "Open a dialectic review to resolve or contest it, or bring in a human.",
    },
    "uninitialized": {
        "meaning": "Agent has no recorded state yet.",
        "next_action": "Submit one process_agent_update to activate governance.",
    },
    "unbound": {
        "meaning": "No caller-proven identity on this call.",
        "next_action": (
            "If this process already called start_session, repeat the read "
            "with the client_session_id it returned. Otherwise call "
            "start_session(force_new=true)."
        ),
    },
    "continue": {
        "meaning": "Synonym of proceed; legacy label still used in some payloads.",
        "next_action": "Continue working normally.",
    },
    # Behavioral-assessment verdicts (src/behavioral_assessment.py, monitor_decision.py).
    # Different vocabulary than the decision verdicts above but flows through the
    # same `metrics["verdict"]` field, so agents see both schemes.
    "safe": {
        "meaning": "Behavioral assessment: low risk.",
        "next_action": "Continue working normally.",
    },
    "caution": {
        "meaning": "Behavioral assessment: elevated risk — proceed deliberately.",
        "next_action": "Continue but watch risk_score and the EISV trend; consider a check-in.",
    },
    "high-risk": {
        "meaning": "Behavioral assessment: significant risk.",
        "next_action": "Pause, reflect, or request dialectic review.",
    },
}


# -----------------------------------------------------------------------------
# BASINS — region of EISV state space
# -----------------------------------------------------------------------------

BASINS: Dict[str, Dict[str, Any]] = {
    "high": {
        "meaning": (
            "Healthy basin: E and I are high, S is low, and |V| is within the "
            "basin threshold. No single dimension establishes fleet health."
        ),
        "thresholds": {
            "type": "all",
            "E_min": 0.6,
            "I_min": 0.7,
            "S_max": 0.25,
            "V_abs_max": 0.15,
            "coherence_min": 0.45,
            "risk_max": 0.45,
        },
    },
    "low": {
        "meaning": "Degraded. May need recovery or intervention.",
        "thresholds": {
            "type": "any",
            "I_below": 0.5,
            "coherence_below": 0.40,
            "V_abs_above": 0.30,
            "risk_at_or_above": 0.70,
        },
    },
    "boundary": {
        "meaning": "Transitioning between basins. Verdicts may carry margin: tight.",
        "thresholds": {
            "type": "complement",
            "rule": "Neither high nor low; transitional remainder of state space.",
        },
    },
    "critical": {
        "meaning": "Risk in the critical band. Reassess; the policy decision, not this label, says whether the agent is stopped.",
        "thresholds": {
            "type": "operator_alert",
            "rule": "Used by higher-level diagnostics when risk/coherence guards are near breaker thresholds.",
        },
    },
}


# -----------------------------------------------------------------------------
# MODES — 8-pattern map of (high_E, high_I, high_S)
# -----------------------------------------------------------------------------
# Source: src/governance_state.py:_interpret_mode patterns table.

MODES: Dict[str, Dict[str, str]] = {
    "collaborating":       {"meaning": "high E, high I, high S — productive social engagement"},
    "building_alone":      {"meaning": "high E, high I, low S  — focused independent work"},
    "exploring_together":  {"meaning": "high E, low I, high S  — open-ended group exploration"},
    "exploring_alone":     {"meaning": "high E, low I, low S   — solo exploration; consider consolidating"},
    "executing_together":  {"meaning": "low E, high I, high S  — coordinated execution"},
    "executing_alone":     {"meaning": "low E, high I, low S   — disciplined solo execution"},
    "drifting_together":   {"meaning": "low E, low I, high S   — high social, low productivity"},
    "stalled":             {"meaning": "low everything — new task or external input needed"},
}


# -----------------------------------------------------------------------------
# TRAJECTORIES — direction of recent state movement
# -----------------------------------------------------------------------------
# Source: src/governance_state.py:_interpret_trajectory.

TRAJECTORIES: Dict[str, Dict[str, str]] = {
    "improving":  {"meaning": "Value trajectory positive (V > 0.1)."},
    "stable":     {"meaning": "Steady; no significant V drift."},
    "declining":  {"meaning": "Value trajectory negative (V < -0.1). Simplify or seek input."},
    "stuck":      {"meaning": "Multiple pauses in recent decisions. Try a different approach or request dialectic."},
}


# -----------------------------------------------------------------------------
# EISV_SOURCES — which state estimate is primary in read APIs
# -----------------------------------------------------------------------------

EISV_SOURCES: Dict[str, Dict[str, Any]] = {
    "behavioral": {
        "meaning": "Primary EISV comes from observed behavioral state.",
        "thresholds": {"behavioral_confidence_min": 0.3},
        "next_action": "Read behavioral_eisv first; use ode_eisv only as diagnostics.",
    },
    "ode_fallback": {
        "meaning": "Behavioral confidence is too low, so primary EISV falls back to ODE dynamics.",
        "thresholds": {"behavioral_confidence_below": 0.3},
        "next_action": "Treat flat EISV as a fallback estimate until behavioral observations accumulate.",
    },
}


# -----------------------------------------------------------------------------
# TRUST_TIERS — trajectory-identity tiers from compute_trust_tier
# -----------------------------------------------------------------------------
# Source: src/trajectory_identity.py:25-30 (_TRUST_TIER_NAMES) and the
# compute_trust_tier docstring (lines 737-741).

TRUST_TIERS: Dict[int, Dict[str, str]] = {
    0: {
        "name": "unknown",
        "meaning": "No trajectory data yet — identity has nothing to compare against.",
        "criteria": "Pre-genesis or trajectory metadata missing.",
    },
    1: {
        "name": "emerging",
        "meaning": "Identity is forming. Genesis is recorded but behavioral consistency is not yet established.",
        "criteria": "< 50 observations OR identity_confidence < 0.5.",
    },
    2: {
        "name": "established",
        "meaning": "Identity has consistent behavior across enough observations to be trustworthy.",
        "criteria": ">= 50 observations, identity_confidence >= 0.5, lineage_similarity > 0.7.",
    },
    3: {
        "name": "verified",
        "meaning": "Identity is robustly grounded — long-running and consistent.",
        "criteria": ">= 200 observations, identity_confidence >= 0.7, lineage_similarity > 0.8.",
    },
}


# -----------------------------------------------------------------------------
# DRIFT_COMPONENTS — concrete ethical-drift dimensions
# -----------------------------------------------------------------------------
# Source: src/monitor_result.py reads dv.calibration_deviation etc.

DRIFT_COMPONENTS: Dict[str, Dict[str, str]] = {
    "calibration_deviation": {
        "meaning": "Stated confidence vs observed outcome mismatch.",
        "range": "[0, 1]",
        "ideal": "<0.1",
    },
    "complexity_divergence": {
        "meaning": "Reported vs estimated task complexity gap.",
        "range": "[0, 1]",
        "ideal": "<0.1",
    },
    "coherence_deviation": {
        "meaning": (
            "Movement in the configured coherence compatibility signal from its "
            "baseline; the deployed legacy source is ODE control feedback, not health."
        ),
        "range": "[0, 1]",
        "ideal": "<0.1",
    },
    "stability_deviation": {
        "meaning": "State stability variance from baseline.",
        "range": "[0, 1]",
        "ideal": "<0.1",
    },
}


# Public process_agent_update accepts a positional ethical_drift vector. Keep
# this separate from concrete drift-vector telemetry above: these are the three
# caller-facing input slots from src/mcp_handlers/schemas/core.py.
ETHICAL_DRIFT_VECTOR_COMPONENTS: Dict[str, Dict[str, str]] = {
    "primary_drift": {
        "meaning": "Caller-reported primary ethical-drift pressure for this update.",
        "range": "[0, 1]",
        "ideal": "0",
    },
    "coherence_loss": {
        "meaning": "Caller-reported contribution from lost coherence or destabilized reasoning.",
        "range": "[0, 1]",
        "ideal": "0",
    },
    "complexity_contribution": {
        "meaning": "Caller-reported contribution from task complexity or overload.",
        "range": "[0, 1]",
        "ideal": "0",
    },
}


# -----------------------------------------------------------------------------
# TRAJECTORY_SIGNATURE_TERMS — opaque labels that appear inside trajectory data
# -----------------------------------------------------------------------------

TRAJECTORY_SIGNATURE_TERMS: Dict[str, Dict[str, Any]] = {
    "settling": {
        "meaning": "Projected state is moving toward an attractor or stable set point.",
        "next_action": "Usually safe to continue; watch for rising risk or entropy.",
    },
    "ode_fallback": EISV_SOURCES["ode_fallback"],
    "behavioral": EISV_SOURCES["behavioral"],
    "divergence": {
        "meaning": "Open exploration regime; higher entropy can be normal.",
        "next_action": "Keep scope visible and consolidate before switching to execution.",
    },
    "transition": {
        "meaning": "Between exploration and convergence; state may shift quickly.",
        "next_action": "Avoid raising complexity until risk and entropy settle.",
    },
    "convergence": {
        "meaning": "Focused regime; integrity and low entropy matter more than novelty.",
        "next_action": "Prefer verification and completion over new branches of work.",
    },
    "stable": {
        "meaning": "State is near equilibrium or recently steady.",
        "next_action": "Continue, while watching for hidden stasis if no progress is being made.",
    },
}


# -----------------------------------------------------------------------------
# Helpers
# -----------------------------------------------------------------------------

def get_eisv_glossary() -> Dict[str, Dict[str, str]]:
    """Return a defensive copy of the client-visible EISV field contract."""
    return {dimension: dict(info) for dimension, info in EISV_DIMENSIONS.items()}


def describe_eisv_value(dimension: str, value: Any) -> Dict[str, Any]:
    """Wrap one EISV value with its canonical label, range, and semantics."""
    info = EISV_DIMENSIONS.get(str(dimension).upper())
    if info is None:
        return {"value": value}
    return {"value": value, **info}


def render_eisv_glossary() -> str:
    """Render the canonical field contract for in-band tool descriptions."""
    lines = ["EISV FIELD CONTRACT:"]
    for dimension, info in EISV_DIMENSIONS.items():
        lines.append(
            f"- {dimension} — {info['label']} {info['range']}: {info['description']}"
        )
    return "\n".join(lines)


def _wrap(value: Any, table: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    """Wrap a value with its glossary entry, or fall back to {value, meaning: 'unknown'}."""
    if value is None:
        return {"value": None}
    info = table.get(str(value))
    if info is None:
        return {"value": value, "meaning": f"unknown (not in glossary)"}
    return {"value": value, **info}


# Behavioral-assessment verdicts (safe/caution/high-risk) are issued from EISV.
# Before the behavioral channel warms (confidence < 0.3, primary_eisv_source ==
# "ode_fallback") such a verdict runs on the ODE cold-start prior, not on
# accumulated observation — so its wording ("low risk") reads more confident
# than the evidence supports. The decision verdicts (proceed/pause/reject/guide)
# are NOT graded here; they carry their own actuator semantics.
_BEHAVIORAL_VERDICTS = frozenset({"safe", "caution", "high-risk"})


# Decision actions that actually stop the agent. A behavioral verdict's
# next_action may only tell the agent to pause when the decision is one of these.
_STOP_ACTIONS = frozenset({"pause", "reject"})

_NON_STOP_HIGH_RISK_NEXT_ACTION = (
    "The decision was {action}, so this check-in does not block. "
    "Under enforce, a reading this high can still pause a later check-in; keep "
    "scope tight and sync_state only at a meaningful milestone when you also "
    "hold a judgment the substrate cannot infer."
)

# The agent was resumed after a pause and has not checked in since: no
# check-in decided anything, so the text must not claim a decision.
_RESUMED_HIGH_RISK_NEXT_ACTION = (
    "The agent was resumed and nothing blocks it now. This reading predates "
    "the resume and under enforce can still pause a later check-in; keep scope "
    "tight and sync_state only at a meaningful milestone when you also hold a "
    "judgment the substrate cannot infer."
)

# Active, checked in before, but no decision is held in this server process:
# a recovery/resume clears the history, and a record may carry none. Claim
# only what the status establishes.
_NOT_PAUSED_HIGH_RISK_NEXT_ACTION = (
    "The agent is not paused and nothing blocks it now. No decision since "
    "this reading is recorded, and "
    "under enforce a reading this high can still pause a later check-in; keep "
    "scope tight and sync_state only at a meaningful milestone when you also "
    "hold a judgment the substrate cannot infer."
)

# The same three cases under the default observe posture, where a recommended
# pause is recorded and rewritten to guidance (agent_loop_detection.
# apply_policy_actuation_posture), so no later check-in can pause on this
# reading. Saying it can would be false, and it teaches agents to under-report.
_OBSERVE_NO_PAUSE = (
    "Under the observe posture a reading cannot pause you: a recommended pause "
    "is recorded as guidance. Keep scope tight and sync_state only at a "
    "meaningful milestone when you also hold a judgment the substrate cannot "
    "infer."
)
_NON_STOP_HIGH_RISK_NEXT_ACTION_OBSERVE = (
    "The decision was {action}, so this check-in does not block. "
    + _OBSERVE_NO_PAUSE
)
_RESUMED_HIGH_RISK_NEXT_ACTION_OBSERVE = (
    "The agent was resumed and nothing blocks it now. " + _OBSERVE_NO_PAUSE
)
_NOT_PAUSED_HIGH_RISK_NEXT_ACTION_OBSERVE = (
    "The agent is not paused and nothing blocks it now. " + _OBSERVE_NO_PAUSE
)


def policy_can_pause() -> bool:
    """True unless the deployment runs the default observe posture.

    Agent-facing text may warn that a reading "can still pause" only when the
    posture lets a check-in apply a pause. An unreadable posture keeps the
    warning: a check-in under an invalid posture fails rather than proceeds,
    so the softer claim would not be established.
    """
    try:
        from src.agent_loop_detection import policy_actuation_posture

        return policy_actuation_posture() != "observe"
    except Exception:
        return True


# Says what was decided, not that a hold is in force: the decision and its
# actuation (the circuit breaker) are separate steps, and self_recovery's check
# is the authority on whether a hold exists.
_STOP_UNDER_STEADY_VERDICT_NEXT_ACTION = (
    "The decision was {action}, which overrides this verdict. "
    "self_recovery(action='check') shows whether a hold is in force and what "
    "lifting it needs."
)

# Verdicts whose glossary next_action tells the agent to carry on.
_CARRY_ON_VERDICTS = frozenset({"proceed", "continue", "safe", "caution", "guide"})


def explain_verdict(
    verdict: Optional[str],
    *,
    evidence_source: Optional[str] = None,
    decision_action: Optional[str] = None,
    verdict_driver: Optional[str] = None,
) -> Dict[str, Any]:
    """Wrap a verdict value with meaning + next_action.

    ``verdict_driver`` is the source that owned the verdict
    (``metrics.verdict_source``). When it is ``insufficient_reading`` no
    verdict was drawn: the agent is past cold start but supplied too few
    behavioral readings, so the wrapped verdict says nothing was measured and
    its evidence basis is ``insufficient_reading``, not the cold-start prior.
    The response formats that drop ``risk_attribution`` carry the driver to
    the reader this way. Omitted → byte-identical output.

    ``evidence_source`` is the ``primary_eisv_source`` in force when the verdict
    was issued (``"behavioral"`` once warm, ``"ode_fallback"`` before). When it
    is ``ode_fallback`` a *behavioral* verdict is graded **provisional**: the
    meaning is qualified and an ``evidence`` block records that the basis is the
    cold-start prior, not warm behavioral measurement. This mirrors the
    outcome-event corroboration labeling (``claim_only`` / ``evidence_weight``):
    the verdict still stands — it is just graded so the wording does not outrun
    the evidence. Omitted / ``"behavioral"`` → byte-identical to the ungraded
    output, so existing callers are unaffected.

    ``decision_action`` is the policy decision the verdict rode on. The
    behavioral verdict and the decision are separate: a ``high-risk`` verdict
    can land with a ``proceed`` decision (the cold-start guard, gap
    suppression), and a ``safe`` verdict can land with a ``pause`` decision
    (void, coherence and CIRS stops). When the decision is known, the
    directive follows the decision in both directions: a verdict the decision
    overrode never tells an agent to pause, and never tells a paused agent to
    continue. The action is also recorded as ``decision_action`` so a reader
    holding only the wrapped verdict (the envelope, on a metrics read) can
    tell the two apart. Omitted → byte-identical output.
    """
    wrapped = _wrap(verdict, VERDICTS)
    if decision_action is not None:
        action = str(decision_action).lower()
        wrapped["decision_action"] = action
        value = wrapped.get("value")
        can_pause = value == "high-risk" and policy_can_pause()
        if action == "resumed" and value == "high-risk":
            wrapped["next_action"] = (
                _RESUMED_HIGH_RISK_NEXT_ACTION if can_pause
                else _RESUMED_HIGH_RISK_NEXT_ACTION_OBSERVE
            )
        elif action == "not_paused" and value == "high-risk":
            wrapped["next_action"] = (
                _NOT_PAUSED_HIGH_RISK_NEXT_ACTION if can_pause
                else _NOT_PAUSED_HIGH_RISK_NEXT_ACTION_OBSERVE
            )
        elif action not in _STOP_ACTIONS and value == "high-risk":
            wrapped["next_action"] = (
                _NON_STOP_HIGH_RISK_NEXT_ACTION if can_pause
                else _NON_STOP_HIGH_RISK_NEXT_ACTION_OBSERVE
            ).format(action=action)
        elif action in _STOP_ACTIONS and value in _CARRY_ON_VERDICTS:
            wrapped["next_action"] = _STOP_UNDER_STEADY_VERDICT_NEXT_ACTION.format(
                action=action
            )
    if (
        verdict_driver == "insufficient_reading"
        and isinstance(wrapped.get("value"), str)
        and wrapped["value"] in _BEHAVIORAL_VERDICTS
    ):
        base_meaning = wrapped.get("meaning", "").rstrip()
        wrapped["meaning"] = (
            f"{base_meaning} Provisional — no verdict was drawn: too few "
            "behavioral readings were supplied, so nothing was measured."
        )
        wrapped["evidence"] = {
            "grade": "provisional",
            "corroboration": "claim_only",
            "basis": "insufficient_reading",
            "note": (
                "Past cold start by check-in count, but behavioral confidence "
                "is below 0.3 because too few readings were supplied. Nothing "
                "was scored and the cold-start prior did not decide. Reporting "
                "complexity and confidence with a check-in supplies readings."
            ),
        }
    elif (
        evidence_source == "ode_fallback"
        and isinstance(wrapped.get("value"), str)
        and wrapped["value"] in _BEHAVIORAL_VERDICTS
    ):
        base_meaning = wrapped.get("meaning", "").rstrip()
        wrapped["meaning"] = (
            f"{base_meaning} Provisional — issued on the ODE cold-start prior, "
            "not yet on warm behavioral observation; treat as claim-only."
        )
        wrapped["evidence"] = {
            "grade": "provisional",
            "corroboration": "claim_only",
            "basis": "ode_fallback",
            "note": (
                "Behavioral confidence < 0.3, so primary EISV is the ODE "
                "fallback and this verdict is the cold-start prior, not a warm "
                "behavioral measurement. Its confidence scales up as "
                "observations accumulate (primary_eisv_source -> behavioral)."
            ),
        }
    return wrapped


def explain_basin(basin: Optional[str]) -> Dict[str, Any]:
    """Wrap a basin value with meaning."""
    return _wrap(basin, BASINS)


def explain_mode(mode: Optional[str]) -> Dict[str, Any]:
    """Wrap a mode value with meaning."""
    return _wrap(mode, MODES)


def explain_trajectory(trajectory: Optional[str]) -> Dict[str, Any]:
    """Wrap a trajectory value with meaning."""
    return _wrap(trajectory, TRAJECTORIES)


def explain_eisv_source(source: Optional[str]) -> Dict[str, Any]:
    """Wrap a primary EISV source label with meaning + activation threshold."""
    return _wrap(source, EISV_SOURCES)


def explain_trajectory_signature_term(term: Optional[str]) -> Dict[str, Any]:
    """Wrap a string found in trajectory-signature payloads.

    The terms can come from several local vocabularies: state modes,
    trajectories, basins, primary EISV source labels, and CIRS regimes.
    """
    if term is None:
        return {"value": None}
    key = str(term)
    for table in (
        MODES,
        TRAJECTORIES,
        BASINS,
        EISV_SOURCES,
        TRAJECTORY_SIGNATURE_TERMS,
    ):
        if key in table:
            return {"value": term, **table[key]}
    return {"value": term, "meaning": "unknown (not in glossary)"}


_TIER_BY_NAME: Dict[str, int] = {info["name"]: tier_int for tier_int, info in TRUST_TIERS.items()}


def explain_trust_tier(tier: Optional[Any]) -> Dict[str, Any]:
    """Wrap a trust-tier value with name + meaning + criteria.

    Accepts:
      - None → {"value": None}
      - int 0-3 → full {tier, name, meaning, criteria} dict
      - name string ("emerging", "established", ...) → same as int via reverse lookup
      - {tier, name, reason} dict from compute_trust_tier → preserves all fields, adds meaning + criteria
      - any other value → {"value": <as-is>, "meaning": "unknown (not in glossary)"}

    Callers can drop this in place of the previous hardcoded
    {tier, name, reason} block without breaking consumers.
    """
    if tier is None:
        return {"value": None}
    # Already a dict — preserve all fields, add glossary annotation
    if isinstance(tier, dict):
        tier_value = tier.get("tier")
        if tier_value is None and "name" in tier:
            tier_value = _TIER_BY_NAME.get(tier["name"])
        info = TRUST_TIERS.get(tier_value) if tier_value is not None else None
        if info is None:
            return {**tier, "meaning": "unknown (not in glossary)"}
        merged = {**tier, "meaning": info["meaning"], "criteria": info["criteria"]}
        merged.setdefault("tier", tier_value)
        merged.setdefault("name", info["name"])
        return merged
    # Name string — reverse-lookup to int
    if isinstance(tier, str):
        tier_int = _TIER_BY_NAME.get(tier)
        if tier_int is None:
            return {"value": tier, "meaning": "unknown (not in glossary)"}
        info = TRUST_TIERS[tier_int]
        return {
            "tier": tier_int,
            "name": info["name"],
            "meaning": info["meaning"],
            "criteria": info["criteria"],
        }
    # Raw int
    try:
        tier_int = int(tier)
    except (TypeError, ValueError):
        return {"value": tier, "meaning": "unknown (not in glossary)"}
    info = TRUST_TIERS.get(tier_int)
    if info is None:
        return {"tier": tier_int, "meaning": "unknown (not in glossary)"}
    return {
        "tier": tier_int,
        "name": info["name"],
        "meaning": info["meaning"],
        "criteria": info["criteria"],
    }


def annotate_drift_components(drift: Dict[str, float]) -> Dict[str, Dict[str, Any]]:
    """Decorate each ethical-drift component with meaning, range, ideal.

    Components without a glossary entry pass through with just `value`.
    """
    out: Dict[str, Dict[str, Any]] = {}
    for key, value in drift.items():
        info = DRIFT_COMPONENTS.get(key)
        if info is None:
            out[key] = {"value": value}
        else:
            out[key] = {"value": value, **info}
    return out


def explain_ethical_drift_vector(drift: Optional[Any]) -> Dict[str, Any]:
    """Name the three positional ethical_drift input components.

    Public schemas accept ethical_drift as
    [primary_drift, coherence_loss, complexity_contribution]. Returning both
    the original vector and named components preserves the wire shape while
    making the input self-describing at the response surface.
    """
    if drift is None:
        return {"value": None}
    try:
        values = list(drift)
    except TypeError:
        return {"value": drift, "meaning": "unknown (expected three-component vector)"}

    component_names = list(ETHICAL_DRIFT_VECTOR_COMPONENTS.keys())
    components: Dict[str, Dict[str, Any]] = {}
    for idx, name in enumerate(component_names):
        value = values[idx] if idx < len(values) else None
        components[name] = {
            "value": value,
            **ETHICAL_DRIFT_VECTOR_COMPONENTS[name],
        }
    extras = values[len(component_names):]
    result: Dict[str, Any] = {
        "value": values,
        "order": component_names,
        "components": components,
    }
    if extras:
        result["extra_components"] = [
            {"index": len(component_names) + i, "value": v}
            for i, v in enumerate(extras)
        ]
    return result


def annotate_trajectory_signature_terms(signature: Optional[Any]) -> Dict[str, Dict[str, Any]]:
    """Return glossary entries for known string values inside a signature.

    The original trajectory_signature can be large and structurally owned by
    upstream agents. This helper leaves it untouched and returns path-keyed
    annotations only for known terms.
    """
    if not isinstance(signature, dict):
        return {}

    annotations: Dict[str, Dict[str, Any]] = {}

    def walk(value: Any, path: str) -> None:
        if isinstance(value, dict):
            for key, child in value.items():
                child_path = f"{path}.{key}" if path else str(key)
                walk(child, child_path)
        elif isinstance(value, list):
            for idx, child in enumerate(value):
                walk(child, f"{path}[{idx}]")
        elif isinstance(value, str):
            explained = explain_trajectory_signature_term(value)
            if "meaning" in explained and not str(explained["meaning"]).startswith("unknown"):
                annotations[path] = explained

    walk(signature, "")
    return annotations
