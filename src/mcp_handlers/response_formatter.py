"""
Response Formatter — filters process_agent_update responses by agent-facing mode.

Extracted from core.py to reduce its size and make response modes independently testable.
"""

import os
from typing import Any, Optional

from src.logging_utils import get_logger
from src.monitor_result import DIVERGENCE_LINE_THRESHOLD
from src.state_persistence import project_state_persistence
from src.mcp_handlers.support.param_normalization import (
    ALIAS_RESPONSE_MODE_KEY,
    caller_response_mode,
)
logger = get_logger(__name__)

# Margin enum values worth surfacing in mirror mode. `compute_margin`
# (config/governance_config.py) returns one of settling/comfortable/tight/
# warning/critical; only the last three carry a non-null `nearest_edge` and
# warrant attention. `settling`/`comfortable` are steady-state — the mirror
# signals array already conveys them, so re-emitting margin + a null
# nearest_edge is pure vocabulary sprawl (#733).
_ACTIONABLE_MARGINS = frozenset({"tight", "warning", "critical"})

# Verdicts that genuinely represent a healthy/steady state — the only ones for
# which the mirror's "No actionable signals — steady state" fallback is
# truthful. Any other verdict (pause, reject, guide, caution, high-risk, …)
# is by definition actionable and must surface a signal rather than collapse to
# the steady-state line (dogfood 2026-06-18: a PAUSE verdict at risk 0.72 with
# margin=critical returned mirror=["No actionable signals — steady state"] while
# the same payload carried margin/nearest_edge/reflection — the lens hid the
# very state it exists to reflect).
_STEADY_VERDICTS = frozenset({"proceed", "continue", "safe"})
_ACTION_VERDICTS = frozenset({"pause", "reject"})
_ACTIONABLE_POLICY_VERDICTS = frozenset({"caution", "high-risk"})
_KNOWN_POLICY_VERDICTS = _STEADY_VERDICTS | _ACTIONABLE_POLICY_VERDICTS
_SUPPORTED_RESPONSE_MODES = frozenset(
    {"compact", "full", "mirror", "minimal", "receipt", "standard"}
)
_COMPACT_TEXT_LIMIT = 240
_RESPONSE_MODE_ALIASES = {
    "lite": "compact",
    "verbose": "full",
    "interpreted": "standard",
}
_ACTIONABLE_HEALTH_STATUSES = frozenset({"at_risk", "critical"})
_ACTIONABLE_IDENTITY_TIERS = frozenset({"weak", "degraded", "refused"})


def normalize_discovery_list(value: Any) -> list:
    """Return the discovery dicts inside a `relevant_discoveries` value.

    The enrichment that produces this key emits the agent-facing shape
    `{"message": ..., "discoveries": [...]}`, while both downstream readers
    were written against a bare list and dropped the dict on an isinstance
    check — so surfaced discoveries never reached `memory_suggestions` or the
    mirror. Accept both shapes here rather than changing the wire format,
    which callers outside this process already read.
    """
    if isinstance(value, dict):
        value = value.get("discoveries")
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def _policy_evaluation(response_data: dict) -> dict:
    policy = response_data.get("policy_evaluation")
    return policy if isinstance(policy, dict) else {}


def _policy_inputs(response_data: dict) -> dict:
    inputs = _policy_evaluation(response_data).get("inputs")
    return inputs if isinstance(inputs, dict) else {}


def _agent_facing_verdict_raw(response_data: dict, decision: dict, metrics: dict) -> str:
    """Choose the verdict vocabulary for agent-facing summary surfaces.

    `decision.action` answers "may the agent continue?" while
    `policy_evaluation.inputs.verdict` answers "what valence did the policy
    consume?". A guided proceed is still cautionary, so mirror/top-level
    verdicts must not collapse it to a healthy "proceed".
    """
    action = decision.get("action")
    if action in _ACTION_VERDICTS:
        return str(action)

    policy = _policy_evaluation(response_data)
    inputs = _policy_inputs(response_data)
    policy_verdict = inputs.get("verdict")
    if policy_verdict in _ACTIONABLE_POLICY_VERDICTS:
        return str(policy_verdict)

    metrics_verdict = metrics.get("verdict")
    if metrics_verdict in _ACTIONABLE_POLICY_VERDICTS:
        return str(metrics_verdict)

    if policy.get("sub_action") == "guide" or decision.get("sub_action") == "guide":
        return "guide"

    if policy_verdict in _KNOWN_POLICY_VERDICTS:
        return str(policy_verdict)
    if metrics_verdict in _KNOWN_POLICY_VERDICTS:
        return str(metrics_verdict)
    return str(action or "continue")


def _copy_passthrough_fields(response_data: dict, result: dict, fields: tuple) -> None:
    """Copy named fields from response_data to result if present (not None).

    Empty containers (e.g., empty warnings list) are forwarded so callers
    can distinguish 'no warnings recorded' from 'warnings field absent.'
    """
    for field in fields:
        value = response_data.get(field)
        if value is not None:
            result[field] = value


def _surfaced_outcomes_in_e(response_data: dict) -> Optional[dict]:
    """The outcome account (#2610) when filtered modes should show it.

    Only when an adverse outcome is counted and the counts changed since the
    last account shown: an all-good window costs nothing, and an unchanged one
    is not repeated every check-in. Full mode carries the raw key regardless.
    """
    evidence = response_data.get("outcomes_in_e")
    if isinstance(evidence, dict) and evidence.get("adverse") and evidence.get("changed"):
        return evidence
    return None


def _surfaced_reading_coverage(response_data: dict) -> Optional[dict]:
    """The reading-coverage account when filtered modes should show it.

    Only when the set of defaulted axes changed since the previous check-in,
    in either direction: an unchanged account is not repeated, and a reading
    that becomes fully measured is said once so the earlier notice does not
    stand. A process's first fully measured reading is not a change. Full mode
    carries the raw key regardless.
    """
    coverage = response_data.get("reading_coverage")
    if isinstance(coverage, dict) and coverage.get("changed"):
        return coverage
    return None


def _with_held_axes(result: dict, response_data: dict) -> dict:
    """Mark held E/I/S/V numbers in a filtered response, on every check-in.

    ``held_axes`` maps each held axis to the check-ins since it was last read
    (null: never read). Absent when every axis was read.
    """
    from src.reading_coverage import axis_readings_for_response, held_axes_for_response

    held = held_axes_for_response(response_data)
    if held:
        result["held_axes"] = held
    # Where each published number comes from. Unlike ``held_axes`` this is
    # present under the ODE fallback too, where every axis is a prior.
    readings = axis_readings_for_response(response_data)
    if readings is not None:
        result["axis_readings"] = readings
    # The agent's own stated confidence against its own recent level; a
    # readout beside E/I/S/V, not part of them.
    stated = response_data.get("stated_confidence")
    if isinstance(stated, dict) and stated:
        result["stated_confidence"] = stated
    return result


def _bounded_text(value: Any) -> Any:
    """Collapse free text to one bounded line for filtered response modes."""
    if not isinstance(value, str):
        return value
    value = " ".join(value.split())
    if len(value) > _COMPACT_TEXT_LIMIT:
        value = value[: _COMPACT_TEXT_LIMIT - 3].rstrip() + "..."
    return value


def _compact_mapping(value: Any, fields: tuple[str, ...]) -> dict:
    """Copy a bounded set of present fields from one diagnostic mapping."""
    if not isinstance(value, dict):
        return {}
    result = {}
    for field in fields:
        if field not in value or value[field] is None:
            continue
        result[field] = _bounded_text(value[field])
    return result


def _compact_policy_evaluation(value: Any) -> Optional[dict]:
    """Keep policy provenance useful without shipping the audit payload.

    The full policy envelope contains maturity, epistemic, and original-decision
    records that are intentionally self-contained for persistence. Repeating all
    of them in compact mode made a routine response nearly as large as full.
    Compact retains the decision inputs and maturity facts an agent can act on;
    full remains the audit/detail tier.
    """
    if not isinstance(value, dict):
        return None

    result = _compact_mapping(
        value,
        (
            "policy_name",
            "policy_version",
            "action",
            "sub_action",
            "reason",
            "guidance",
            "measurement_role",
        ),
    )
    inputs = _compact_mapping(
        value.get("inputs"),
        (
            "basin",
            "policy_basin",
            "primary_eisv_source",
            "risk_score",
            "risk_score_latest",
            "verdict",
            "verdict_source",
            "void_active",
            "margin",
            "nearest_edge",
        ),
    )
    if inputs:
        result["inputs"] = inputs

    maturity_gate = _compact_mapping(
        value.get("maturity_gate"),
        (
            "schema",
            "measurement_phase",
            "measurement_ready",
            "behavioral_confidence",
            "is_baselined",
            "primary_driver",
            "primary_eisv_source",
            "eligible",
            "ineligibility_reason",
            "confirmation_count",
            "confirmations_required",
            "outcome",
            "actuation_enabled",
            "actuation_applied",
            "actuation_blocker",
        ),
    )
    if maturity_gate:
        result["maturity_gate"] = maturity_gate

    epistemic_gate = _compact_mapping(
        value.get("epistemic_gate"),
        (
            "schema",
            "epistemic_class",
            "applied",
            "eligible",
            "ineligibility_reason",
            "outcome",
            "enforcement_basis",
        ),
    )
    if epistemic_gate:
        result["epistemic_gate"] = epistemic_gate

    suppression = _compact_mapping(
        value.get("suppression"),
        ("applied", "reason", "basis", "source"),
    )
    if suppression:
        result["suppression"] = suppression

    result["_detail_level"] = "summary"
    result["_full_available"] = "Use response_mode='full' for complete policy diagnostics."
    return result


def _compact_enforcement(value: Any) -> Optional[dict]:
    """Keep the actuator outcome and omit duplicated gate diagnostics."""
    if not isinstance(value, dict):
        return None
    result = _compact_mapping(
        value,
        (
            "schema",
            "scope",
            "requested",
            "requested_action",
            "applied",
            "mode",
            "basis",
            "actuation_id",
            "auto_recovery_initiated",
            "auto_recovery_note",
            "applied_at",
            "failure",
            "error",
        ),
    )
    if "lifecycle_status" in value:
        result["lifecycle_status"] = value["lifecycle_status"]
        result["effective_action"] = value.get("effective_action")
    if value.get("failure") == "pause_generation_unconfirmed" and value.get("note"):
        result["note"] = value["note"]
    result["_detail_level"] = "summary"
    result["_full_available"] = "Use response_mode='full' for complete enforcement diagnostics."
    return result


def _compact_policy_is_actionable(value: Any) -> bool:
    """Return whether a policy block adds information beyond decision/metrics."""
    if not isinstance(value, dict):
        return False
    action = str(value.get("action") or "").lower()
    sub_action = str(value.get("sub_action") or "").lower()
    suppression = value.get("suppression")
    suppression_applied = (
        isinstance(suppression, dict) and suppression.get("applied") is True
    )
    maturity_gate = value.get("maturity_gate")
    maturity_actuated = isinstance(maturity_gate, dict) and any(
        maturity_gate.get(key) is True
        for key in ("actuation_applied", "would_defer", "confirmed")
    )
    return bool(
        action in {"guide", "pause", "reject", "block", "stop"}
        or sub_action not in {"", "approve"}
        or value.get("guidance")
        or suppression_applied
        or maturity_actuated
    )


def _compact_enforcement_is_actionable(value: Any) -> bool:
    """Return whether actuator state warrants space in a compact response."""
    if not isinstance(value, dict):
        return False
    mode = str(value.get("mode") or "").lower()
    return bool(
        value.get("requested") is True
        or value.get("applied") is True
        or value.get("requested_action")
        or value.get("actuation_id")
        or value.get("failure")
        or value.get("error")
        or mode not in {"", "advisory"}
    )


def canonical_response_mode(value: Any) -> str:
    """Return the canonical spelling for one response mode value."""
    mode = str(value or "auto").strip().lower()
    if not mode:
        mode = "auto"
    return _RESPONSE_MODE_ALIASES.get(mode, mode)


def _coerce_response_mode(value: Any) -> str:
    """Compatibility wrapper for older tests/internal imports."""
    return canonical_response_mode(value)


def _auto_response_mode(response_data: dict) -> str:
    """Pick the default shape for process_agent_update.

    Routine check-ins get one stable compact shape. Mirror is reserved for
    payloads that are already actionable: pause/reject, guide/caution/high-risk,
    or an explicitly at-risk/critical health status.
    """
    metrics = response_data.get("metrics", {}) if isinstance(response_data.get("metrics"), dict) else {}
    decision = response_data.get("decision", {}) if isinstance(response_data.get("decision"), dict) else {}
    health_status = (
        response_data.get("health_status")
        or metrics.get("health_status")
        or response_data.get("status")
        or "healthy"
    )

    action = decision.get("action")
    policy = _policy_evaluation(response_data)
    policy_inputs = _policy_inputs(response_data)
    policy_verdict = policy_inputs.get("verdict")
    metrics_verdict = metrics.get("verdict")
    if isinstance(policy_verdict, dict):
        policy_verdict = (
            policy_verdict.get("value")
            or policy_verdict.get("verdict")
            or policy_verdict.get("action")
        )
    if isinstance(metrics_verdict, dict):
        metrics_verdict = (
            metrics_verdict.get("value")
            or metrics_verdict.get("verdict")
            or metrics_verdict.get("action")
        )
    margin = decision.get("margin") or policy_inputs.get("margin")
    identity_assurance = response_data.get("identity_assurance")
    identity_assurance = (
        identity_assurance if isinstance(identity_assurance, dict) else {}
    )
    identity_tier = str(identity_assurance.get("tier") or "").lower()
    identity_degraded = bool(
        identity_tier in _ACTIONABLE_IDENTITY_TIERS
        or identity_assurance.get("caller_proven") is False
    )
    warnings = response_data.get("warnings")
    warnings_present = (
        bool(warnings) if isinstance(warnings, (list, tuple, dict, str)) else False
    )

    if (
        health_status in _ACTIONABLE_HEALTH_STATUSES
        or action in _ACTION_VERDICTS
        or policy_verdict in _ACTIONABLE_POLICY_VERDICTS
        or metrics_verdict in _ACTIONABLE_POLICY_VERDICTS
        or policy.get("sub_action") == "guide"
        or decision.get("sub_action") == "guide"
        or decision.get("require_human") is True
        or margin in {"warning", "critical"}
        or identity_degraded
        or _compact_enforcement_is_actionable(response_data.get("enforcement"))
        or bool(response_data.get("recovery_hint"))
        or warnings_present
    ):
        return "mirror"
    return "compact"


def _resolve_response_mode(raw_mode: Any, response_data: dict) -> str:
    """Normalize aliases and resolve auto into the actual response shape."""
    mode = canonical_response_mode(raw_mode)
    if mode == "auto":
        return _auto_response_mode(response_data)
    if mode in _SUPPORTED_RESPONSE_MODES:
        return mode
    logger.debug("Unknown process_agent_update response_mode=%r; using compact", raw_mode)
    return "compact"


def resolve_checkin_response_mode(
    arguments: Any,
    response_data: dict,
    *,
    meta: Any = None,
) -> str:
    """Resolve the effective response_mode for a check-in payload.

    Priority: per-call > agent pref > env var > alias default (sync_state:
    receipt, #3435) > auto.
    """
    args = arguments if isinstance(arguments, dict) else {}
    agent_verbosity_pref = None
    if meta and hasattr(meta, "preferences") and meta.preferences:
        agent_verbosity_pref = meta.preferences.get("verbosity")
    raw_response_mode = (
        caller_response_mode(args)
        or agent_verbosity_pref
        or os.getenv("UNITARES_PROCESS_UPDATE_RESPONSE_MODE")
        or args.get(ALIAS_RESPONSE_MODE_KEY)
        or "auto"
    )
    return _resolve_response_mode(raw_response_mode, response_data)


def _emit_mirror_signal_records(
    response_data: dict,
    response_mode: str,
    meta: Any,
    session_id: Optional[str] = None,
) -> None:
    """Phase 0 mirror-effectiveness instrumentation (mirror-effectiveness-measurement-v0).

    Logs one ``mirror_signal.emit`` audit event per check-in that fired at least
    one structured signal, tagged with ``surfaced = (response_mode == "mirror")``.
    Always pops the internal ``_mirror_signal_records`` key so it never leaks into
    a returned payload (including full mode). Fully best-effort: never raise into
    the response path. Disable with ``UNITARES_MIRROR_SIGNAL_EMIT=0``.
    """
    records = response_data.pop("_mirror_signal_records", None)
    if not records:
        return
    if os.getenv("UNITARES_MIRROR_SIGNAL_EMIT", "1").strip().lower() in ("0", "false", "no"):
        return
    try:
        from src.audit_log import get_audit_log
        get_audit_log().log_mirror_signal_emit(
            agent_id=response_data.get("agent_id"),
            session_id=session_id,
            update_index=getattr(meta, "total_updates", None) if meta else None,
            response_mode=response_mode,
            surfaced=(response_mode == "mirror"),
            signals=records,
        )
    except Exception as e:
        logger.debug(f"Could not emit mirror signal records: {e}")


def format_response(
    response_data: dict,
    arguments: dict,
    *,
    meta: Any = None,
    is_new_agent: bool = False,
    key_was_generated: bool = False,
    api_key_auto_retrieved: bool = False,
    task_type: str = "mixed",
    session_id: Optional[str] = None,
) -> dict:
    """
    Apply response mode filtering to fully-built response_data.

    Priority: per-call response_mode > agent preferences > env var > alias
    default (sync_state: receipt) > auto

    Preferred modes:
    - "auto": compact for routine check-ins, mirror for actionable states
    - "compact": brief metrics + decision summary
    - "standard": bounded agent-readable interpretation
    - "mirror": actionable self-awareness signals
    - "full": no filtering (return as-is)
    - "receipt": sync_state's default (#3435). The canonical payload is the
      compact one labelled ``_mode="receipt"``; the friendly envelope projects
      it to a receipt-sized reply (envelope_step._project_sync_receipt).

    Compatibility modes:
    - "lite": alias for compact
    - "verbose": alias for full
    - "interpreted": alias for standard
    - "minimal": legacy bare action + EISV snapshot + margin

    Args:
        response_data: The complete response dict built by process_agent_update
        arguments: Original tool arguments (for response_mode param)
        meta: Agent metadata object (for preferences.verbosity)
        is_new_agent: Whether this is the agent's first check-in
        key_was_generated: Whether an API key was just generated
        api_key_auto_retrieved: Whether an API key was auto-retrieved
        task_type: Task type for state interpretation
        session_id: Resolved caller session for audit correlation

    Returns:
        Filtered response_data dict
    """
    # Keep only the bounded receipt contract, then restore it after builders
    # replace the payload. Full/verbose normalize it before their early return.
    persistence = project_state_persistence(response_data.pop("state_persistence", None))
    if persistence is not None:
        response_data["state_persistence"] = persistence

    # Check agent preferences
    agent_verbosity_pref = None
    if meta and hasattr(meta, 'preferences') and meta.preferences:
        agent_verbosity_pref = meta.preferences.get("verbosity")

    # Preserve trust_tier across filtering. Save the full upstream dict (not
    # just the name) so terse modes can re-emit it through explain_trust_tier
    # at the agent-facing surface. #428: vocabulary at point-of-use.
    saved_trust_tier = None
    try:
        tier_obj = response_data.get("trajectory_identity", {}).get("trust_tier")
        if isinstance(tier_obj, dict):
            saved_trust_tier = tier_obj
        elif tier_obj is not None:
            saved_trust_tier = {"name": str(tier_obj)}
    except Exception:
        pass

    # Priority: per-call > agent pref > env var > alias default (sync_state:
    # receipt, #3435) > auto.
    response_mode = resolve_checkin_response_mode(
        arguments, response_data, meta=meta
    )

    using_default_mode = not arguments.get("response_mode") and not agent_verbosity_pref

    # Phase 0 mirror-effectiveness instrumentation: emit structured signal
    # records (every resolved mode) with surfaced = (mode == "mirror"), so the
    # non-mirror population becomes the shadow control. Runs before the full
    # early-return and before stripping; consumes/clears the internal key.
    _emit_mirror_signal_records(
        response_data,
        response_mode,
        meta,
        session_id=session_id,
    )

    # In-flow review nudge (#1685): promote the enrichment marker to a
    # payload-visible key that survives every response mode — the envelope
    # appends it to next_action; mirror mode additionally renders a signal
    # line. Captured here (modes build fresh dicts) and re-attached at the
    # common return below.
    review_nudge = response_data.pop("_review_nudge", None)
    if review_nudge is not None:
        response_data["review_suggested"] = review_nudge

    # Full mode: no filtering, but keep held_axes parity with filtered modes
    # so callers inspecting full payloads also see held/never-read markers.
    if response_mode == "full":
        from src.reading_coverage import held_axes_for_response

        held = held_axes_for_response(response_data)
        if held:
            response_data["held_axes"] = held
        return response_data

    enforcement = response_data.get("enforcement")
    # MIRROR MODE: Actionable self-awareness signals
    if response_mode == "mirror":
        response_data = _format_mirror(response_data, saved_trust_tier, meta=meta)

    # STANDARD MODE: Human-readable interpretation
    elif response_mode == "standard":
        response_data = _format_standard(response_data, task_type, saved_trust_tier)

    # MINIMAL MODE: Bare essentials
    elif response_mode == "minimal":
        response_data = _format_minimal(response_data, using_default_mode, saved_trust_tier)

    # COMPACT MODE: Brief metrics + decision
    elif response_mode == "compact":
        response_data = _format_compact(response_data, using_default_mode, saved_trust_tier)

    # RECEIPT MODE (#3435): the compact payload, labelled so the sync_state
    # envelope can project it down. The label is the only difference, so the
    # canonical process_agent_update reply stays the compact one.
    elif response_mode == "receipt":
        response_data = _format_compact(response_data, False, saved_trust_tier)
        response_data["_mode"] = "receipt"

    if isinstance(enforcement, dict) and enforcement.get("lifecycle_status"):
        # Minimal normally omits enforcement. Preserve an intervening state
        # so even that mode can distinguish a terminal stop from a live pause.
        if response_mode == "minimal":
            response_data["enforcement"] = _compact_enforcement(enforcement)
        if enforcement["lifecycle_status"] != "paused" and enforcement.get("note"):
            for container in (response_data, response_data.get("metrics")):
                if isinstance(container, dict) and isinstance(container.get("verdict"), dict):
                    container["verdict"]["next_action"] = enforcement["note"]

    # Filtered check-in responses still expose bare E/I/S/V values. Keep one
    # compact in-band contract so schema-only clients can interpret every
    # dimension without paying for the full eisv_labels object.
    from src.governance_glossary import EISV_INLINE_SUMMARY
    response_data["eisv_contract"] = EISV_INLINE_SUMMARY

    # Strip optional context for filtered modes (reduce noise for established agents)
    if response_mode in ("minimal", "compact", "mirror", "receipt"):
        _strip_context(response_data, is_new_agent, key_was_generated, api_key_auto_retrieved)

    # Re-attach the review nudge (#1685): the mode builders return fresh dicts,
    # so the key promoted above does not survive them on its own.
    if review_nudge is not None and isinstance(response_data, dict):
        response_data.setdefault("review_suggested", review_nudge)

    if persistence is not None:
        response_data["state_persistence"] = persistence

    return response_data


def _margin_scope_fields(decision: dict) -> dict:
    """margin_scope and unmeasurable_edges, when an edge went unassessed.

    A bare margin reads as "no limit is near" even when an edge was never
    measured (the coherence edge is unassessed for every agent today), so the
    scope rides WITH the margin. Omitted when every edge was assessed, so the
    common fully-measured case costs nothing.
    """
    edges = decision.get("unmeasurable_edges")
    if not edges:
        return {}
    fields = {"unmeasurable_edges": list(edges)}
    scope = decision.get("margin_scope")
    if scope:
        fields["margin_scope"] = scope
    return fields


def _format_standard(response_data: dict, task_type: str, saved_trust_tier: Any = None) -> dict:
    """Build a bounded interpreted summary for agents."""
    from src.governance_state import GovernanceState
    from governance_core import State, Theta, DEFAULT_THETA

    metrics = response_data.get("metrics", {}) if isinstance(response_data.get("metrics"), dict) else {}
    decision = response_data.get("decision", {}) if isinstance(response_data.get("decision"), dict) else {}

    E = float(metrics.get("E", 0.7))
    I = float(metrics.get("I", 0.8))
    S = float(metrics.get("S", 0.1))
    V = float(metrics.get("V", 0.0))
    coherence = float(metrics.get("coherence", 0.5))
    risk_score = metrics.get("risk_score")

    # Do not feed never-read or stale behavioral placeholders (e.g. I=0.50) into
    # state basin/mode interpretation; fall back to ODE diagnostics per axis.
    from src.reading_coverage import axis_readings_for_response

    readings = axis_readings_for_response(response_data)
    ode_metrics = metrics.get("ode") if isinstance(metrics.get("ode"), dict) else {}
    unscored_axes: set[str] = set()
    if isinstance(readings, dict) and readings.get("shown_from") == "behavioral":
        axes_map = readings.get("axes") if isinstance(readings.get("axes"), dict) else {}
        unscored_axes = {
            axis
            for axis, info in axes_map.items()
            if isinstance(info, dict) and info.get("status") in {"never_read", "stale"}
        }

    def _interp_axis(axis: str, published: float, fallback_default: float) -> float:
        if axis not in unscored_axes:
            return published
        ode_val = ode_metrics.get(axis)
        if isinstance(ode_val, (int, float)) and not isinstance(ode_val, bool):
            return float(ode_val)
        return fallback_default

    temp_state = GovernanceState()
    temp_state.unitaires_state = State(
        E=_interp_axis("E", E, 0.7),
        I=_interp_axis("I", I, 0.8),
        S=_interp_axis("S", S, 0.1),
        V=_interp_axis("V", V, 0.0),
    )
    temp_state.unitaires_theta = Theta(C1=DEFAULT_THETA.C1, eta1=DEFAULT_THETA.eta1)
    temp_state.coherence = coherence
    temp_state.decision_history = response_data.get("history", {}).get("decision_history", [])

    interpreted = temp_state.interpret_state(risk_score=risk_score, task_type=task_type)
    from src.governance_glossary import (
        explain_basin,
        explain_mode,
        explain_trajectory,
        explain_verdict,
    )

    policy_source = response_data.get("policy_evaluation")
    enforcement_source = response_data.get("enforcement")
    action = decision.get("action") or response_data.get("status")
    guidance = decision.get("guidance")
    if guidance is None and isinstance(policy_source, dict):
        guidance = policy_source.get("guidance")
    health_status = (
        response_data.get("health_status")
        or metrics.get("health_status")
        or response_data.get("status")
    )

    result = {
        "success": True,
        "agent_id": response_data.get("agent_id"),
        "status": response_data.get("status"),
        "health_status": health_status,
        "health_message": _bounded_text(
            response_data.get("health_message") or metrics.get("health_message")
        ),
        # Keep the scalar decision for wire compatibility while exposing the
        # structured fields agents need without opening the audit payload.
        "decision": action,
        "action": action,
        "sub_action": decision.get("sub_action"),
        "reason": _bounded_text(decision.get("reason")),
        "guidance": _bounded_text(guidance),
        "require_human": decision.get("require_human"),
        "margin": decision.get("margin"),
        "nearest_edge": decision.get("nearest_edge"),
        **_margin_scope_fields(decision),
        "state": interpreted,
        "metrics": {
            "E": E, "I": I, "S": S, "V": V,
            "coherence": coherence, "risk_score": risk_score,
            "risk_score_latest": metrics.get("latest_risk_score"),
            "phi": metrics.get("phi"),
            "coherence_source": metrics.get("coherence_source"),
            "coherence_role": metrics.get("coherence_role"),
            "primary_eisv_source": metrics.get("primary_eisv_source"),
        },
        "_mode": "standard",
        "_detail_level": "interpreted_summary",
        "_raw_available": (
            "Use response_mode='full' for complete metrics, policy gates, "
            "enforcement, and audit diagnostics."
        ),
    }
    if metrics.get("verdict") is not None:
        result["verdict"] = explain_verdict(
            metrics.get("verdict"),
            evidence_source=metrics.get("primary_eisv_source"),
            decision_action=decision.get("action"),
            verdict_driver=metrics.get("verdict_source"),
        )
    state_glossary = {}
    if interpreted.get("mode") is not None:
        state_glossary["mode"] = explain_mode(interpreted.get("mode"))
    if interpreted.get("basin") is not None:
        state_glossary["basin"] = explain_basin(interpreted.get("basin"))
    if interpreted.get("trajectory") is not None:
        state_glossary["trajectory"] = explain_trajectory(interpreted.get("trajectory"))
    if state_glossary:
        result["state_glossary"] = state_glossary
    if saved_trust_tier:
        from src.governance_glossary import explain_trust_tier
        result["trust_tier"] = explain_trust_tier(saved_trust_tier)
    if "input_glossary" in response_data:
        result["input_glossary"] = response_data["input_glossary"]
    if "thread_context" in response_data:
        result["thread_context"] = response_data["thread_context"]
    if "identity_assurance" in response_data:
        result["identity_assurance"] = response_data["identity_assurance"]
    identity_notifications = response_data.get("_identity_notifications")
    if identity_notifications:
        result["identity_notifications"] = identity_notifications
    _copy_passthrough_fields(
        response_data,
        result,
        (
            "prediction_id",
            "warnings",
            "evidence_status",
            # Orphaned by the allowlist refactor: the enrichment writes this into
            # response_data but every formatter rebuilds `result` from scratch,
            # so it never reached a response and `memory_suggestions` could not
            # see it. Kept out of `minimal`, which is deliberately bare.
            "relevant_discoveries",
            "knowledge_surfacing_degraded",
        ),
    )
    outcomes_in_e = _surfaced_outcomes_in_e(response_data)
    if outcomes_in_e is not None:
        result["outcomes_in_e"] = outcomes_in_e
    reading_coverage = _surfaced_reading_coverage(response_data)
    if reading_coverage is not None:
        result["reading_coverage"] = reading_coverage

    policy_summary = None
    if _compact_policy_is_actionable(policy_source):
        policy_summary = _compact_policy_evaluation(policy_source)
    if policy_summary is not None:
        result["policy_evaluation"] = policy_summary

    enforcement_summary = None
    if _compact_enforcement_is_actionable(enforcement_source):
        enforcement_summary = _compact_enforcement(enforcement_source)
    if enforcement_summary is not None:
        result["enforcement"] = enforcement_summary
    return _with_held_axes(result, response_data)

def _format_mirror(response_data: dict, saved_trust_tier: Any, meta: Any = None) -> dict:
    """Build mirror response: a lens on the full data, not a filter that hides it."""
    decision = response_data.get("decision", {}) if isinstance(response_data.get("decision"), dict) else {}
    metrics = response_data.get("metrics", {}) if isinstance(response_data.get("metrics"), dict) else {}

    # #428: wrap the verdict with meaning + next_action at the response
    # surface. Internal consumers read decision["action"] / metrics["verdict"]
    # as bare strings; only the agent-facing payload key is wrapped.
    from src.governance_glossary import explain_verdict
    verdict_raw = _agent_facing_verdict_raw(response_data, decision, metrics)
    verdict = explain_verdict(
        verdict_raw,
        evidence_source=metrics.get("primary_eisv_source"),
        decision_action=decision.get("action"),
        verdict_driver=metrics.get("verdict_source"),
    )

    # Collect mirror signals from enrichment-produced data
    mirror_signals = list(response_data.get("_mirror_signals", []))

    # 1. Confidence reliability — surface source for transparency
    conf_rel = response_data.get("confidence_reliability", {})
    if isinstance(conf_rel, dict):
        from src.confidence import STATEMENT_REPORTED_KEY
        if conf_rel.get("source") == "observed" and not conf_rel.get(
            STATEMENT_REPORTED_KEY
        ):
            mirror_signals.append(
                "No confidence reported — system derived from observed tool outcomes"
            )

    # 2. Calibration insights from learning_context
    learning_ctx = response_data.get("learning_context", {})
    if isinstance(learning_ctx, dict):
        cal = learning_ctx.get("calibration", {})
        if isinstance(cal, dict) and cal.get("insight"):
            insight = cal["insight"]
            # These figures come from calibration_checker.bin_stats, a module-
            # level singleton aggregated across ALL agents. The dashboard
            # labels this "Fleet-wide" (src/static/dashboard.js); the mirror
            # must match so agents don't mistake fleet trends for personal
            # history. See 2026-04-14 dogfood finding.
            if "INVERTED" in insight.upper():
                mirror_signals.insert(
                    0,
                    "Fleet confidence trending inverted "
                    "(high conf -> lower trajectory health across the fleet)",
                )
            elif cal.get("total_decisions", 0) >= 10:
                trajectory_health = cal.get("trajectory_health", cal.get("overall_accuracy", 0))
                high_conf_health = cal.get(
                    "high_confidence_trajectory_health",
                    cal.get("high_confidence_accuracy", "?"),
                )
                low_conf_health = cal.get(
                    "low_confidence_trajectory_health",
                    cal.get("low_confidence_accuracy", "?"),
                )
                # 0.95 is a surfacing threshold, not an observed level: when
                # fleet health sits near its usual high value the line is a
                # constant dashboard stat with zero per-turn signal and reads as
                # a non-sequitur in a per-agent mirror. Do not describe 0.95 in
                # the emitted string as though it were a measured steady state —
                # naming a threshold as a level is the same error this rewording
                # exists to remove. The INVERTED case above still fires regardless.
                #
                # Wording, 2026-08-20: this line used to open "Fleet calibration
                # degrading", which said two things the numbers do not support.
                # (1) trajectory_health is a LEVEL, not calibration — calibration
                # is whether confidence TRACKS health, and the enclosing block is
                # only attached when that tracking was already judged (its own
                # insight string at |high-low| < 0.1 is literally "Well
                # calibrated"). Observed 0.78/0.78/0.78: a mirror line reading
                # "calibration degrading" over a payload saying "well calibrated".
                # (2) "degrading" asserts a trend, but nothing here measures one —
                # it is a single threshold comparison against 0.95. Name the level,
                # let `insight` speak for the calibration, and claim no trend.
                if isinstance(trajectory_health, (int, float)) and trajectory_health < 0.95:
                    mirror_signals.append(
                        f"Fleet trajectory health {trajectory_health:.0%} over "
                        f"{cal['total_decisions']} fleet-wide decisions "
                        f"(high-conf: {high_conf_health}, low-conf: {low_conf_health}) — "
                        f"a fleet level, not a reading of your own work"
                    )

    # 3. Complexity divergence — suppress on first few check-ins (no baseline)
    update_count = getattr(meta, 'total_updates', 999) if meta else 999
    if update_count <= 3:
        pass  # Not enough history for meaningful complexity comparison
    else:
        continuity = response_data.get("continuity", {})
        if (
            isinstance(continuity, dict)
            and continuity.get("complexity_divergence", 0) > DIVERGENCE_LINE_THRESHOLD
        ):
            # Novelty gate (monitor_result computes it from the signed gap):
            # surface the line on the first crossing or when the gap
            # materially changes, not on every check-in of a stable
            # session-long gap (dogfood 2026-06-10). Payloads without the
            # key (older builders, hand-built dicts) keep the raw-threshold
            # behavior.
            divergence_novel = continuity.get("divergence_novel")
            if divergence_novel is None:
                divergence_novel = True
            if divergence_novel:
                reported = continuity.get("self_reported_complexity", 0)
                derived = continuity.get("derived_complexity", 0)
                divergence = continuity.get("complexity_divergence", 0)
                # Neutral, recorded observation — not an interrogation. The
                # derived value is a proxy, so name its basis inline: it
                # measures output surface (response length/structure + tool
                # mix), not task content. The self-report is the richer
                # signal; a divergence is calibration data, not a demand to
                # justify "difficulty" on an otherwise-healthy check-in.
                mirror_signals.append(
                    f"Complexity calibration: you reported {reported:.2f}; output-surface "
                    f"estimate {derived:.2f} (Δ{divergence:.2f}) — estimate reads response "
                    f"length/structure + tool mix, not task content; logged for the "
                    f"calibration curve."
                )
        else:
            # Fallback to calibration_feedback if continuity not present
            cal_feedback = response_data.get("calibration_feedback", {})
            if isinstance(cal_feedback, dict):
                complexity_info = cal_feedback.get("complexity", {})
                if isinstance(complexity_info, dict) and complexity_info.get("discrepancy", 0) > 0.3:
                    reported = complexity_info.get("reported", 0)
                    derived = complexity_info.get("derived", 0)
                    mirror_signals.append(
                        f"Complexity calibration: you reported {reported:.2f}; output-surface "
                        f"estimate {derived:.2f} — estimate reads response length/structure "
                        f"+ tool mix, not task content; logged for the calibration curve."
                    )

    # 4. Pace — reflect cooldown-threshold state descriptively. NOT "Restorative
    # action:" — that named an action (the verdict's voice). The mirror reflects
    # the pace facts; the decision to cool down, if any, is the verdict's job.
    restorative = response_data.get("restorative", {})
    if isinstance(restorative, dict) and restorative.get("needs_restoration"):
        restorative_reason = restorative.get("reason")
        restorative_reasons = restorative.get("reasons", [])
        if isinstance(restorative_reason, str) and restorative_reason:
            mirror_signals.append(f"Pace: {restorative_reason}")
        elif restorative_reasons:
            mirror_signals.append(f"Pace: {'; '.join(str(r) for r in restorative_reasons[:2])}")

    # 4b. Verdict edge — a non-steady verdict must never collapse to the
    # "No actionable signals — steady state" fallback below. The mirror is
    # "a lens on the full data, not a filter that hides it" (docstring); a
    # payload that carries margin/nearest_edge/reflection at the result level
    # while the signals array reads "steady state" is self-contradictory
    # (dogfood 2026-06-18). Reflect the fact descriptively — the directive
    # ("stop, reflect, consider dialectic") stays the verdict's voice, which
    # already rides on result["verdict"].next_action.
    if verdict_raw not in _STEADY_VERDICTS:
        facts = []
        policy_inputs = _policy_inputs(response_data)
        risk = policy_inputs.get("risk_score", metrics.get("risk_score"))
        if isinstance(risk, (int, float)):
            facts.append(f"risk {risk:.0%}")
        basin = policy_inputs.get("basin")
        if isinstance(basin, str) and basin != "high":
            facts.append(f"{basin} basin")
        margin_val = policy_inputs.get("margin", decision.get("margin"))
        edge = policy_inputs.get("nearest_edge", decision.get("nearest_edge"))
        if isinstance(margin_val, str) and margin_val in _ACTIONABLE_MARGINS:
            facts.append(f"{margin_val} margin" + (f" at the {edge} edge" if edge else ""))
        elif edge:
            facts.append(f"nearest edge: {edge}")
        detail = f" ({', '.join(facts)})" if facts else ""
        mirror_signals.append(f"Verdict is {str(verdict_raw).upper()}{detail}")

    # 5. Surface relevant KG discoveries — from mirror enrichment AND from existing enrichments
    relevant_prior = []
    kg_results = response_data.get("_mirror_kg_results", [])
    # Also pull from existing relevant_discoveries enrichment
    for disc in normalize_discovery_list(response_data.get("relevant_discoveries")):
        kg_results.append(disc)
    for disc in kg_results[:5]:
        entry = {
            "summary": disc.get("summary", "")[:200],
            "by": disc.get("agent_id", "unknown"),
        }
        # Without an id the reader can see a summary but cannot open it —
        # knowledge(action='details', discovery_id=...) is the only way through,
        # and the producers already carry one.
        discovery_id = disc.get("discovery_id") or disc.get("id")
        if discovery_id:
            entry["discovery_id"] = discovery_id
        relevance = disc.get("relevance", disc.get("score", 0))
        if relevance:
            entry["relevance"] = relevance
        if disc.get("match_source"):
            entry["match_source"] = disc["match_source"]
        relevant_prior.append(entry)

    # 6. Surface the single most relevant reflection when state warrants it — a
    # descriptive lens, not a directive question (reflect, don't advise).
    reflection = response_data.get("_mirror_reflection")
    if reflection is None:
        # Back-compat: older enrichments may still set _mirror_question.
        reflection = response_data.get("_mirror_question", None)

    # 7. Outcomes in E (#2610): which recorded outcomes are pulling the
    # outcome term down, said once per change. Descriptive, with the two facts
    # the formula does not record (no attribution; adverse is not fault).
    outcomes_in_e = _surfaced_outcomes_in_e(response_data)
    if outcomes_in_e is not None:
        from src.outcomes_in_e import mirror_line
        mirror_signals.append(mirror_line(outcomes_in_e))

    # 8. Reading coverage: which axes are defaults instead of readings, said
    # on each change so a filled-in number is not read as a measurement.
    reading_coverage = _surfaced_reading_coverage(response_data)
    if reading_coverage is not None:
        from src.reading_coverage import mirror_line as coverage_line
        mirror_signals.append(coverage_line(reading_coverage))

    # 8b. Source change: the published vector switched between behavioral
    # readings and the legacy estimator since the vector was last shown.
    from src.reading_coverage import axis_readings_for_response, source_change_line
    source_line = source_change_line(axis_readings_for_response(response_data))
    if source_line:
        mirror_signals.append(source_line)

    # 8c. Stated confidence: the statement beside the agent's own recent
    # level, when there is a statement and a reference to show it against.
    from src.stated_confidence import mirror_line as stated_confidence_line
    stated_line = stated_confidence_line(response_data.get("stated_confidence"))
    if stated_line:
        mirror_signals.append(stated_line)

    # In-flow review nudge (#1685): render as a mirror line so the suggestion
    # is visible in the mode that actionable states resolve to.
    if response_data.get("review_suggested"):
        mirror_signals.append(
            "This turn reads as uncertain ground — a reviewer is one call away: "
            "request_review(issue_description='...', reasoning='...'), or "
            "consult(brief='...', purpose='critique') for advisory design critique"
        )

    result = {
        "success": True,
        "verdict": verdict,
        "_mode": "mirror",
        "mirror": mirror_signals if mirror_signals else ["No actionable signals — steady state"],
    }

    # Proprioceptive numbers: phi is the primary basin discriminator
    # (empirical, 2026-04-30) and coherence/risk are the pair the verdict
    # reasons over. Without them a mirror-mode agent needs a second tool
    # call (get_governance_metrics) to learn its own state. Data, not a
    # signal line — they sit top-level beside margin/nearest_edge, never
    # in the prose signals (dogfood 2026-06-10). NOT named "state": the
    # full payload has a deliberately-stripped duplicate key of that name.
    # "Don't chase a number" still holds. Risk is governed-over; legacy
    # coherence remains diagnostic controller context with explicit provenance
    # while its remaining policy gates undergo prospective shadow evaluation.
    for state_key, state_val in (
        ("phi", metrics.get("phi")),
        ("coherence", metrics.get("coherence")),
        ("risk_score", metrics.get("risk_score")),
        ("coherence_source", metrics.get("coherence_source")),
        ("coherence_role", metrics.get("coherence_role")),
    ):
        if state_val is not None:
            result[state_key] = state_val

    if relevant_prior:
        result["relevant_prior_work"] = relevant_prior
    if outcomes_in_e is not None:
        result["outcomes_in_e"] = outcomes_in_e
    if reading_coverage is not None:
        result["reading_coverage"] = reading_coverage

    if reflection:
        result["reflection"] = reflection

    # Include margin/edge only when actionable. Live margins are strings from
    # compute_margin — gate them by the actionable enum so a "comfortable"/
    # "settling" margin (nearest_edge null in both) stays out of the mirror,
    # already covered by the signals array above (#733). The numeric `< 0.1`
    # path is retained for legacy/hand-built payloads that pass a raw distance.
    margin = decision.get("margin")
    if margin is not None:
        actionable = (
            (isinstance(margin, str) and margin in _ACTIONABLE_MARGINS)
            or (isinstance(margin, (int, float)) and margin < 0.1)
        )
        if actionable:
            result["margin"] = margin
            result["nearest_edge"] = decision.get("nearest_edge")
            result.update(_margin_scope_fields(decision))

    if saved_trust_tier:
        # #428: wrap with glossary so agent sees tier scale + meaning inline.
        from src.governance_glossary import explain_trust_tier
        result["trust_tier"] = explain_trust_tier(saved_trust_tier)
    if "thread_context" in response_data:
        result["thread_context"] = response_data["thread_context"]
    if "identity_assurance" in response_data:
        result["identity_assurance"] = response_data["identity_assurance"]

    # Include identity notifications if present
    identity_notifications = response_data.get("_identity_notifications")
    if identity_notifications:
        result["identity_notifications"] = identity_notifications

    _copy_passthrough_fields(
        response_data,
        result,
        (
            "prediction_id",
            "warnings",
            "policy_evaluation",
            "enforcement",
            "evidence_status",
            # Orphaned by the allowlist refactor: the enrichment writes this into
            # response_data but every formatter rebuilds `result` from scratch,
            # so it never reached a response and `memory_suggestions` could not
            # see it. Kept out of `minimal`, which is deliberately bare.
            "relevant_discoveries",
            "knowledge_surfacing_degraded",
        ),
    )
    return _with_held_axes(result, response_data)


def _format_minimal(response_data: dict, using_default_mode: bool, saved_trust_tier: Any) -> dict:
    """Build minimal response: action + verdict provenance + EISV + margin."""
    decision = response_data.get("decision", {}) if isinstance(response_data.get("decision"), dict) else {}
    metrics = response_data.get("metrics", {}) if isinstance(response_data.get("metrics"), dict) else {}

    result = {
        "action": decision.get("action", "continue"),
        "_mode": "minimal",
        "E": metrics.get("E"),
        "I": metrics.get("I"),
        "S": metrics.get("S"),
        "V": metrics.get("V"),
        "coherence": metrics.get("coherence"),
        "coherence_source": metrics.get("coherence_source"),
        "coherence_role": metrics.get("coherence_role"),
        # phi is the primary basin discriminator (empirical, 2026-04-30);
        # minimal carried every EISV channel except it. Compact already
        # includes it — parity, not a new surface.
        "phi": metrics.get("phi"),
        "risk_score": metrics.get("risk_score"),
        "risk_score_latest": metrics.get("latest_risk_score"),
        "primary_eisv_source": metrics.get("primary_eisv_source"),
    }
    if decision.get("sub_action") is not None:
        result["sub_action"] = decision["sub_action"]
    if decision.get("reason") is not None:
        result["reason"] = _bounded_text(decision["reason"])
    if metrics.get("verdict") is not None:
        from src.governance_glossary import explain_verdict

        result["verdict"] = explain_verdict(
            metrics.get("verdict"),
            evidence_source=metrics.get("primary_eisv_source"),
            decision_action=decision.get("action"),
            verdict_driver=metrics.get("verdict_source"),
        )

    margin = decision.get("margin")
    if margin:
        result["margin"] = margin
        result.update(_margin_scope_fields(decision))
    nearest_edge = decision.get("nearest_edge")
    if nearest_edge:
        result["nearest_edge"] = nearest_edge
    if using_default_mode:
        result["_tip"] = "Legacy minimal mode is bare; prefer response_mode='compact' for routine check-ins."
    if saved_trust_tier:
        # Minimal mode is intentionally terse — emit the name string only.
        # Agents wanting tier-scale + meaning should use mirror/compact.
        result["trust_tier"] = (
            saved_trust_tier.get("name") if isinstance(saved_trust_tier, dict) else saved_trust_tier
        )
    if "thread_context" in response_data:
        result["thread_context"] = response_data["thread_context"]
    if "identity_assurance" in response_data:
        result["identity_assurance"] = response_data["identity_assurance"]
    identity_notifications = response_data.get("_identity_notifications")
    if identity_notifications:
        result["identity_notifications"] = identity_notifications
    _copy_passthrough_fields(response_data, result, ("warnings", "evidence_status"))

    return _with_held_axes(result, response_data)

def _format_compact(response_data: dict, using_default_mode: bool, saved_trust_tier: Any) -> dict:
    """Build compact response: brief metrics + decision summary."""
    metrics = response_data.get("metrics", {}) if isinstance(response_data.get("metrics"), dict) else {}
    decision = response_data.get("decision", {}) if isinstance(response_data.get("decision"), dict) else {}

    # `metrics.risk_score` is the smoothed gating value (mean of last 10
    # observations) — the same number `make_decision` reasoned over.
    # `latest_risk_score` is the raw most-recent observation; surface it
    # alongside so readers can see both the gating signal and the spike.
    canonical_risk = metrics.get("risk_score")
    latest_risk = metrics.get("latest_risk_score")

    # #428: wrap verdict with meaning + next_action at the response surface.
    # The bare metrics["verdict"] is preserved for internal readers; this is
    # a new dict consumed only by the agent-facing payload.
    from src.governance_glossary import explain_verdict
    compact_metrics = {
        "E": metrics.get("E"),
        "I": metrics.get("I"),
        "S": metrics.get("S"),
        "V": metrics.get("V"),
        "coherence": metrics.get("coherence"),
        "coherence_source": metrics.get("coherence_source"),
        "coherence_role": metrics.get("coherence_role"),
        "risk_score": canonical_risk,
        "risk_score_latest": latest_risk,
        "phi": metrics.get("phi"),
        "verdict": explain_verdict(
            metrics.get("verdict"),
            evidence_source=metrics.get("primary_eisv_source"),
            decision_action=decision.get("action"),
            verdict_driver=metrics.get("verdict_source"),
        ),
        "lambda1": metrics.get("lambda1"),
        "health_status": metrics.get("health_status"),
        "health_message": _bounded_text(metrics.get("health_message")),
    }

    compact_decision = {
        "action": decision.get("action"),
        # sub_action qualifies the binary action (proceed/pause): "approve",
        # "guide" (e.g. the F2 latest-risk fast-trip), or "reject". Without it a
        # client that forces response_mode='compact' and hits a guide would see
        # the guidance only in the free-text reason, not as a structured field —
        # diverging from mirror/full, which carry sub_action. Surface it here for
        # parity (None on a plain approve).
        "sub_action": decision.get("sub_action"),
        "reason": _bounded_text(decision.get("reason")),
        "require_human": decision.get("require_human"),
        "margin": decision.get("margin"),
        "nearest_edge": decision.get("nearest_edge"),
        **_margin_scope_fields(decision),
    }

    health_status = response_data.get("health_status") or compact_metrics.get("health_status") or response_data.get("status")
    coherence = compact_metrics.get("coherence")
    coherence_role = compact_metrics.get("coherence_role")
    coherence_label = (
        "control_feedback"
        if coherence_role == "ode_control_feedback"
        else "structural_coherence"
        if coherence_role == "eis_structural_measurement"
        else "coherence"
    )
    risk_val = compact_metrics.get("risk_score")
    action = compact_decision.get("action") or response_data.get("status")
    summary = (
        f"{action} | health={health_status} | {coherence_label}={coherence} "
        f"| risk_score={risk_val}"
    )

    result = {
        "success": True,
        "agent_id": response_data.get("agent_id"),
        "status": response_data.get("status"),
        "health_status": health_status,
        "health_message": _bounded_text(response_data.get("health_message")),
        "decision": compact_decision,
        "metrics": compact_metrics,
        "summary": summary,
        "_mode": "compact",
    }

    if saved_trust_tier:
        # #428: glossary at point-of-use — tier scale + meaning inline.
        from src.governance_glossary import explain_trust_tier
        result["trust_tier"] = explain_trust_tier(saved_trust_tier)
    if using_default_mode:
        result["_tip"] = "Routine mode is compact. Use response_mode='mirror' for diagnostics or 'full' for raw payload."
    if "thread_context" in response_data:
        result["thread_context"] = response_data["thread_context"]
    if "identity_assurance" in response_data:
        result["identity_assurance"] = response_data["identity_assurance"]
    identity_notifications = response_data.get("_identity_notifications")
    if identity_notifications:
        result["identity_notifications"] = identity_notifications

    _copy_passthrough_fields(
        response_data,
        result,
        (
            "prediction_id",
            "warnings",
            "evidence_status",
            # Orphaned by the allowlist refactor: the enrichment writes this into
            # response_data but every formatter rebuilds `result` from scratch,
            # so it never reached a response and `memory_suggestions` could not
            # see it. Kept out of `minimal`, which is deliberately bare.
            "relevant_discoveries",
            "knowledge_surfacing_degraded",
        ),
    )
    outcomes_in_e = _surfaced_outcomes_in_e(response_data)
    if outcomes_in_e is not None:
        result["outcomes_in_e"] = outcomes_in_e
    reading_coverage = _surfaced_reading_coverage(response_data)
    if reading_coverage is not None:
        result["reading_coverage"] = reading_coverage

    policy_source = response_data.get("policy_evaluation")
    enforcement_source = response_data.get("enforcement")

    policy_summary = None
    if _compact_policy_is_actionable(policy_source):
        policy_summary = _compact_policy_evaluation(policy_source)
    if policy_summary is not None:
        result["policy_evaluation"] = policy_summary

    enforcement_summary = None
    if _compact_enforcement_is_actionable(enforcement_source):
        enforcement_summary = _compact_enforcement(enforcement_source)
    if enforcement_summary is not None:
        result["enforcement"] = enforcement_summary
    if isinstance(policy_source, dict) or isinstance(enforcement_source, dict):
        result["_raw_available"] = (
            "Use response_mode='full' for complete policy and enforcement diagnostics."
        )

    return _with_held_axes(result, response_data)

def _strip_context(response_data: dict, is_new_agent: bool, key_was_generated: bool, api_key_auto_retrieved: bool):
    """Strip optional context fields for minimal/compact/mirror modes (in-place)."""
    # Unconditional strips (always noise in filtered modes)
    response_data.pop("eisv_labels", None)
    # Internal mirror signals (consumed during _format_mirror, not needed after)
    response_data.pop("_mirror_signals", None)
    response_data.pop("_mirror_kg_results", None)
    response_data.pop("_mirror_question", None)
    response_data.pop("_mirror_reflection", None)
    response_data.pop("_has_sensor_data", None)
    response_data.pop("_eisv_validation_warning", None)

    # Strip empty advisories (non-empty ones are kept)
    advisories = response_data.get("advisories")
    if isinstance(advisories, list) and len(advisories) == 0:
        response_data.pop("advisories", None)

    if not is_new_agent:
        response_data.pop("learning_context", None)
        # `relevant_discoveries` is deliberately NOT stripped here. It was
        # grouped with the onboarding fields when it carried generic tag
        # matches, which were noise for an established agent. It is now seeded
        # from the caller's own check-in text and capped at 3 summary-only
        # entries, so it is task-scoped retrieval — and an established agent
        # mid-task is precisely who benefits from prior work on that task.
        response_data.pop("onboarding", None)
        response_data.pop("welcome", None)

        # Enrichment bloat — heavy nested dicts with low signal for established agents
        response_data.pop("convergence_guidance", None)
        response_data.pop("calibration_feedback", None)
        response_data.pop("trajectory_identity", None)
        response_data.pop("drift_forecast", None)
        response_data.pop("saturation_diagnostics", None)
        response_data.pop("perturbation", None)
        response_data.pop("actionable_feedback", None)
        response_data.pop("state", None)

        # CIRS internals
        response_data.pop("cirs_void_alert", None)
        response_data.pop("cirs_state_announce", None)
        response_data.pop("outcome_event", None)

        # Low-value for established agents
        response_data.pop("temporal_context", None)
        response_data.pop("identity_reminder", None)
        response_data.pop("unitares_v41", None)
        response_data.pop("pending_dialectic", None)

        # Coaching (only valuable on non-proceed, but strip unconditionally in filtered modes)
        response_data.pop("llm_coaching", None)
        response_data.pop("recovery_coaching", None)

        if not (key_was_generated or api_key_auto_retrieved):
            response_data.pop("api_key_hint", None)
            response_data.pop("_onboarding", None)
