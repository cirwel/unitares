"""
Core governance tool handlers.

EISV Completeness: Utilities available in src.eisv.formatting and src.eisv.validation
to ensure all metrics (E, I, S, V) are reported together, preventing selection bias.
See scripts/diagnostics/check_eisv_completeness.py for the completeness check.
"""

from typing import Dict, Any, Optional, Sequence
from mcp.types import TextContent
from .types import ToolArgumentsDict
from .utils import success_response, error_response, require_agent_id
from .decorators import mcp_tool
from src.logging_utils import get_logger
from src.services.update_workflow_service import run_process_update_workflow

logger = get_logger(__name__)


# Get mcp_server_std module (using shared utility)

from datetime import datetime
from src.mcp_handlers.shared import lazy_mcp_server as mcp_server
def _assess_thermodynamic_significance(
    monitor: Optional[Any],  # UNITARESMonitor type (can be None)
    result: Dict[str, Any]
) -> Dict[str, Any]:
    """
    Determine if this update is thermodynamically significant.
    
    Significant events worth logging:
    - Risk spiked > 15%
    - Provenance-qualified behavioral update consistency dropped > 10%
    - Void crossed threshold (|V| > 0.10)
    - Circuit breaker triggered
    - Decision is pause/reject
    
    Returns dict with:
        is_significant: bool
        reasons: list[str]
        timestamp: str
    """
    # Significance thresholds (from config)
    from config.governance_config import config
    RISK_SPIKE_THRESHOLD = config.RISK_SPIKE_THRESHOLD
    COHERENCE_DROP_THRESHOLD = config.COHERENCE_DROP_THRESHOLD
    VOID_THRESHOLD = config.SIGNIFICANCE_VOID_THRESHOLD
    HISTORY_WINDOW = config.SIGNIFICANCE_HISTORY_WINDOW
    
    reasons = []
    
    if not monitor:
        return {
            'is_significant': False,
            'reasons': ['No monitor available'],
            'timestamp': datetime.now().isoformat(),
        }
    
    state = monitor.state
    metrics = result.get('metrics', {})
    
    # Check risk spike (compare latest to average of previous)
    if len(state.risk_history) >= 2:
        current_risk = state.risk_history[-1]
        # Use average of previous history as baseline
        history_slice = state.risk_history[-HISTORY_WINDOW:-1] if len(state.risk_history) > 1 else []
        if history_slice:
            baseline_risk = sum(history_slice) / len(history_slice)
            risk_delta = current_risk - baseline_risk
            if risk_delta > RISK_SPIKE_THRESHOLD:
                reasons.append(f"risk_spike: +{risk_delta:.3f} (from {baseline_risk:.3f} to {current_risk:.3f})")
    
    # A drop threshold is meaningful only for an explicitly compatible
    # producer. The deployed default is legacy C(V) control feedback, whose
    # direction and tiny dispersion are not health/significance evidence.
    # Unknown provenance fails closed rather than inheriting the old meaning.
    if (
        metrics.get("coherence_role") == "behavioral_update_consistency"
        and len(state.coherence_history) >= 2
    ):
        current_coherence = state.coherence_history[-1]
        history_slice = state.coherence_history[-HISTORY_WINDOW:-1] if len(state.coherence_history) > 1 else []
        if history_slice:
            baseline_coherence = sum(history_slice) / len(history_slice)
            coh_delta = baseline_coherence - current_coherence
            if coh_delta > COHERENCE_DROP_THRESHOLD:
                reasons.append(f"coherence_drop: -{coh_delta:.3f} (from {baseline_coherence:.3f} to {current_coherence:.3f})")
    
    # Check void threshold
    V = state.V
    if abs(V) > VOID_THRESHOLD:
        reasons.append(f"void_significant: V={V:.4f} (threshold: {VOID_THRESHOLD})")
    
    # Check circuit breaker (extract once to avoid nested .get() calls)
    circuit_breaker = result.get('circuit_breaker', {})
    if circuit_breaker.get('triggered'):
        reasons.append("circuit_breaker_triggered")
    
    # Check decision type (extract once to avoid nested .get() calls)
    decision_dict = result.get('decision', {})
    decision = decision_dict.get('action', '')
    if decision in ['pause', 'reject']:
        reasons.append(f"decision_{decision}")
    
    return {
        'is_significant': len(reasons) > 0,
        'reasons': reasons,
        'timestamp': datetime.now().isoformat(),
    }


def unbound_metrics_payload(
    *,
    caller_sent_session_id: bool = False,
    resolution: Optional[dict] = None,
) -> dict:
    """The unbound ignorance shape for get_governance_metrics (trust
    contract §5). ONE definition shared by the MCP handler below and the
    REST direct handler (`http_tool_service._execute_http_get_governance_
    metrics`) — review of PR #608 found the REST shortcut bypassed the
    handler-level guard entirely, so each transport carries the guard but
    both return this payload.

    #428: wraps the bare "unbound" string with meaning + next_action; the
    peer next_action carries the same hint with a tool + example, and the
    wrapped verdict carries the canonical glossary entry so the two
    surfaces can't drift.

    The example must point at an explicit, proof-bearing identity path.
    Leading with bare ``identity()`` here conflicted with the strict-identity
    contract: an arg-less, no-proof ``identity()``/``onboard()`` can mint an
    orphan in-memory identity instead of establishing accountable selfhood.
    For an unbound caller the safe canonical path is ``onboard(force_new=true)``
    for a fresh process identity, or a continuity-declaring mint when this
    process is inheriting a finished predecessor's work.

    The note leads with the caller's own id. An unbound read also reaches a
    process that already called start_session and dropped the id on this
    call; telling that process to mint forks its work across two identities.
    The server cannot tell it from a process with no identity without naming
    a binding it only inferred, so the guidance is conditional and names no
    uuid.

    The structured next_action is keyed on why nothing bound.
    ``resolution`` is what identity resolution returned for this call
    (context.get_unbound_resolution, read through ``unbound_read_cause``),
    classified by ``identity_bootstrap.unbound_cause``, the classification
    the strict refusal uses for the same resolver result:

    - No resolution ran (a read without proof) or a session miss: keyed on
      what the caller itself sent. With no client_session_id on the call,
      tool/example lead with the retry (an agent that acts on the structured
      fields and skips the note must not fork its work across a second
      identity); the mint is ``otherwise``. With a client_session_id that
      names no agent, repeating it cannot help, so the rebind leads.
    - A server-side failure (the session lookup raised,
      ``pg_lookup_exception``, or resolution produced nothing usable): retry,
      and no onboarding, because the id on the call may be valid.
    - A refused resume (a hijack guard, a substrate resident over HTTP, a
      continuity_token naming an inactive agent): the refusal's own reason.

    Those last two used to get the session-miss text, which told a caller
    with a valid id that its id "names no identity" and offered a rebind or
    a mint. ``unbound_reason`` then carries the keys the strict refusal puts
    in its ``surface_context`` for the same result. It is part of this raw
    payload: get_governance_metrics returns it, and check_working_state only
    under raw_governance at verbosity 'standard' or 'full'; its default
    envelope omits the raw payload, so there the cause reaches the caller
    through next_action alone.
    """
    from src.governance_glossary import explain_verdict

    next_action, guidance, reason = _unbound_recovery(
        caller_sent_session_id, resolution
    )
    payload = {
        "status": "⚪ unbound",
        "verdict": explain_verdict("unbound"),
        "guidance": guidance,
        "next_action": next_action,
        "related_tools": ["onboard", "process_agent_update", "identity"],
    }
    if reason:
        payload["unbound_reason"] = reason
    return payload


def unbound_read_cause(arguments) -> tuple:
    """``(caller_sent_session_id, resolution)`` for an unbound metrics read.

    Both read handlers call this, the same way the REST strict gate reads the
    record: the resolution this call's identity step recorded
    (context.get_unbound_resolution; REST prebind or /mcp/ identity step),
    and whether the caller itself sent a usable client_session_id, as the
    recording step judged it, or by the same rule
    (identity_bootstrap.caller_sent_usable_session_id) when nothing was
    recorded.
    """
    from src.mcp_handlers.context import get_unbound_resolution
    from src.mcp_handlers.identity_bootstrap import caller_sent_usable_session_id

    resolution = get_unbound_resolution()
    if resolution is not None and "caller_sent_session_id" in resolution:
        return bool(resolution["caller_sent_session_id"]), resolution
    return caller_sent_usable_session_id(arguments), resolution


# The last sentence of every unbound read's note: reading changed nothing.
_UNBOUND_READ_IS_PURE = (
    " get_governance_metrics is read-only; it creates no identity and no "
    "state for unbound callers."
)


def _unbound_recovery(
    caller_sent_session_id: bool, resolution: Optional[dict]
) -> tuple:
    """``(next_action, guidance, unbound_reason)`` for an unbound read.

    The recovery sentences are the strict refusal's for the same resolver
    result (identity_bootstrap.unbound_call_refusal), so the two surfaces
    cannot disagree about what a caller should do next.
    """
    from src.mcp_handlers.identity_bootstrap import (
        RESOLUTION_FAILED_DO_NOT,
        RESOLUTION_FAILED_NEXT_STEP,
        TOKEN_FAILED_VERIFICATION,
        USE_THIS_PROCESS_LATEST_TOKEN,
        unbound_call_refusal,
        unbound_cause,
    )

    cause = unbound_cause(resolution)
    token_failed = bool(resolution and resolution.get("token_failed_verification"))
    options, reason = unbound_call_refusal(
        "check_working_state",
        resolution,
        caller_sent_session_id=caller_sent_session_id,
        token_failed_verification=token_failed,
    )
    if cause == "resolution_failed":
        return (
            {
                "tool": "check_working_state",
                "example": "the same call, unchanged",
                "note": (
                    "Identity resolution failed on the server for this read, "
                    "so it shows no agent state; the proof on the call may be "
                    "valid. " + RESOLUTION_FAILED_NEXT_STEP + " "
                    + RESOLUTION_FAILED_DO_NOT
                ),
            },
            "Identity resolution failed on the server; retry this read.",
            reason,
        )
    if cause == "hijack_guard":
        # The hint names the guard, whether the presented token failed, and
        # the two ways back, in the order the structured fields give them.
        return (
            {
                "tool": "start_session",
                "example": (
                    "start_session(force_new=true, parent_agent_id=<your prior "
                    "uuid, which must have exited>, spawn_reason='explicit')"
                ),
                "otherwise": (
                    "identity(agent_uuid=<uuid>, continuity_token=<a valid "
                    "token>, resume=true)"
                ),
                "note": options["hint"] + _UNBOUND_READ_IS_PURE,
            },
            "The identity hijack guard refused to resume the session this read named.",
            reason,
        )
    if cause == "resume_refused":
        # The resolver's own message names the cause. A substrate resident
        # over HTTP also gets the channel it must use; any other refusal gets
        # the strict refusal's default step, a fresh mint.
        if options.get("next_step"):
            action = {
                "tool": "check_working_state",
                "example": options["safe_options"][0]["call"],
                "note": options["hint"] + " " + options["next_step"],
                "do_not": list(options["do_not"]),
            }
        else:
            action = {
                "tool": "start_session",
                "example": "start_session(force_new=true)",
                "note": options["hint"] + _UNBOUND_READ_IS_PURE,
            }
        return (
            action,
            "Identity resolution refused the session this read named.",
            reason,
        )
    action = _unbound_next_action(caller_sent_session_id)
    if cause == "session_miss" and token_failed:
        # As the strict refusal says it (_with_failed_token): the failure
        # leads, and where the rebind is offered it asks for a current token.
        note = TOKEN_FAILED_VERIFICATION + " " + action["note"]
        if caller_sent_session_id:
            note += " " + USE_THIS_PROCESS_LATEST_TOKEN
        action = {**action, "note": note}
    return action, "Establish identity before reading agent metrics.", reason


def _unbound_next_action(caller_sent_session_id: bool) -> dict:
    """The unbound read's next step when no resolution ran or the session
    missed, keyed only on what the caller sent.

    The shared sentences come from identity_bootstrap, the one source for
    recovery wording that the strict refusals quote as well.
    """
    from src.mcp_handlers.identity_bootstrap import (
        FRESH_MINT_STEP,
        SESSION_ID_NAMES_NO_IDENTITY,
    )

    if caller_sent_session_id:
        # Same order as the strict refusal for the same fact: a process that
        # still holds its uuid and continuity_token rebinds, so a stale id
        # does not fork its work; only one that cannot rebind mints.
        return {
            "tool": "identity",
            "example": "identity(agent_uuid=<uuid>, continuity_token=<token>, resume=true)",
            "then": "check_working_state(client_session_id=<the id identity returns>)",
            "otherwise": "start_session(force_new=true)",
            "note": (
                SESSION_ID_NAMES_NO_IDENTITY
                + " If this process still holds its uuid and continuity_token, "
                "rebind with identity(agent_uuid=..., continuity_token=..., "
                "resume=true) and repeat this read with the client_session_id "
                "it returns. Otherwise mint one: "
                + FRESH_MINT_STEP
                + _UNBOUND_READ_IS_PURE
            ),
        }
    return {
        "tool": "check_working_state",
        "example": "check_working_state(client_session_id=<the id start_session returned>)",
        "otherwise": "start_session(force_new=true)",
        "note": (
            "If this process already called start_session, repeat this "
            "read with the client_session_id it returned: "
            "check_working_state(client_session_id=...). Otherwise "
            + FRESH_MINT_STEP
            + " get_governance_metrics is read-only; "
            "it creates no identity and no state for unbound callers. "
            "Avoid bare identity()/start_session() — without force_new or a "
            "proof (client_session_id / continuity_token) they can mint "
            "an orphan identity."
        ),
    }


async def metrics_agent_is_known(agent_id: str) -> bool:
    """True when ``agent_id`` names an onboarded identity.

    Once the cold-start load has finished, ``agent_metadata`` holds every
    identity that is not deleted, so absence from it means "no such agent".
    It is complete for two reasons: ``_load_metadata_from_postgres_async``
    pages until a short page, so no row count truncates it (#3246), and it
    passes ``include_unparticipated=True``, so never-participated agents are
    not filtered out. Completeness holds only after the load finishes, so a
    cache miss awaits ``load_metadata_async`` before answering. That call
    fast-paths on a bool once the registry is warm; it is here so a read
    during the start-up load cannot refuse a real agent.
    """
    from src.agent_state import load_metadata_async

    if mcp_server.agent_metadata.get(agent_id) is not None:
        return True
    await load_metadata_async()
    return mcp_server.agent_metadata.get(agent_id) is not None


def unknown_agent_error(agent_id: str):
    """Refusal for a metrics read whose ``agent_id`` resolves to nothing.

    Read-purity has a second half. The handler below already refuses to
    MINT an identity for an unbound caller; this refuses to ANSWER for an
    id that names no agent. Without it ``get_governance_metrics_data``
    reaches ``get_or_create_monitor``, which builds a fresh monitor on the
    default seed vector, and every field computed downstream — EISV,
    basin, verdict, guidance — becomes a function of that seed while the
    envelope still says ``success``. It reads as a measurement and is not
    one.

    Live consequence (2026-08-10): the Discord governance HUD rendered 50
    agents at a constant E=0.70 I=0.80 S=0.20 V=0.00. It was passing the
    redacted *display* ids from ``list_agents``
    (``Claude_Code_<date>_<uuid8>``) into this tool; none resolved, and
    every one came back seeded rather than refused. A silent wrong number
    outlived a loud error by weeks.

    ONE definition shared by both transports, same split as
    ``unbound_metrics_payload`` — PR #608 found the REST direct handler
    bypassing a handler-only guard, so each transport carries the check
    and both return this refusal.
    """
    return error_response(
        f"Unknown agent_id '{agent_id}' — no such onboarded identity",
        details={
            "error_type": "unknown_agent",
            "reason": (
                "agent_id did not resolve to an onboarded identity. This is "
                "a read, so no identity or state was created for it. Note "
                "that agent(action='list') redacts UUIDs for non-operator callers "
                "and returns a display handle instead; a display handle is "
                "not a valid agent_id here."
            ),
        },
        recovery={
            "action": (
                "Pass the agent's UUID. If you read the id from "
                "agent(action='list') and it came back with uuid_redacted=true, "
                "present an operator token (X-Unitares-Operator header) to "
                "receive real UUIDs."
            ),
            "example": "get_governance_metrics(agent_id='<uuid>')",
        },
    )


@mcp_tool("get_governance_metrics", timeout=10.0, requires_identity="pre_onboard")
async def handle_get_governance_metrics(arguments: ToolArgumentsDict) -> Sequence[TextContent]:
    """Get current governance state and metrics for an agent without updating state.

    Args:
        verbosity: 'minimal' (default), 'standard', or 'full'. Replaces lite param.
        lite: Backward compat — lite=true maps to verbosity=minimal, lite=false to full.
    """
    # Read-purity (trust contract §3.5): a read must not mint. This tool is
    # requires_identity="pre_onboard", so the dispatch middleware correctly
    # leaves unbound callers unbound — but require_agent_id's handler-layer
    # FALLBACK 2 then auto-generated a fresh in-memory `auto_<ts>_<hex>`
    # identity (plus a monitor) on EVERY unbound call (cold-probe evidence
    # 2026-06-10: three probes, three distinct ghosts). Guard on the actual
    # binding for ALL no-explicit-agent_id calls, not just the
    # stale-client_session_id case this block originally covered.
    if not arguments.get("agent_id"):
        try:
            from src.mcp_handlers.context import (
                get_context_agent_id,
                get_csid_transport_injected,
                get_session_proof_origin,
            )
            bound_agent_id = get_context_agent_id()
            proof_origin = get_session_proof_origin()
            transport_injected = get_csid_transport_injected()
        except Exception:
            bound_agent_id = None
            proof_origin = None
            transport_injected = False
        # A server-inferred binding (transport-injected CSID, sticky cache, or
        # fingerprint/pin fallback) is enough to protect strict writes, but it
        # is not caller proof for a pre-onboard read. Otherwise a fresh
        # no-proof Hermes/MCP episode can display a resident sibling's state.
        #
        # Where that is enforced: the identity step never binds a pre_onboard
        # read to a server-inferred source (identity_step.resolve_identity: no
        # sticky consult for such a read, and no agent_uuid / X-Agent-Id read
        # proof), and neither does the REST prebind
        # (http_routes/access._resolve_http_bound_agent). Through dispatch
        # this branch sees only unbound calls, because inject_identity fills
        # agent_id whenever the context is bound, so the server_inferred
        # clause is defensive: it holds for a handler called with a bound
        # context and no agent_id.
        if not bound_agent_id or proof_origin == "server_inferred":
            if bound_agent_id:
                # A binding existed, so no resolution failed: key only on
                # what the caller sent.
                from src.mcp_handlers.identity_bootstrap import (
                    caller_sent_usable_session_id,
                )

                caller_sent_session_id = caller_sent_usable_session_id(arguments)
                resolution = None
            else:
                caller_sent_session_id, resolution = unbound_read_cause(arguments)
            return success_response(
                unbound_metrics_payload(
                    caller_sent_session_id=caller_sent_session_id,
                    resolution=resolution,
                )
            )

    agent_id, error = require_agent_id(arguments)
    if error:
        return [error]  # Wrap in list for Sequence[TextContent]
    if not await metrics_agent_is_known(agent_id):
        return [unknown_agent_error(agent_id)]
    from src.services.runtime_queries import get_governance_metrics_data
    response_data = await get_governance_metrics_data(agent_id, arguments, server=mcp_server)
    return success_response(response_data)

@mcp_tool("simulate_update", timeout=30.0)
async def handle_simulate_update(arguments: ToolArgumentsDict) -> Sequence[TextContent]:
    """Handle simulate_update tool - dry-run governance cycle without persisting state.

    Works in two modes:
    - With registered agent: Uses their existing EISV state
    - Without registration: Uses fresh default state (E=0.5, I=0.5, S=0.5, V=0)

    This allows quick testing of "what would governance say about X?" without
    requiring onboarding first.
    """
    from src.agent_loop_detection import (
        apply_policy_actuation_posture,
        policy_actuation_posture,
    )
    from src.governance_monitor import UNITARESMonitor

    posture = policy_actuation_posture()

    # Try to get agent_id from session/arguments (but don't require registration)
    agent_id, _ = require_agent_id(arguments)  # Ignore error - we'll handle missing agent

    # Check if agent is registered (exists in metadata)
    agent_state_source = "fresh"  # Default: using fresh state
    monitor = None
    meta = None
    dialectic_enforcement_warning = None

    if agent_id:
        # Check if this agent exists
        meta = mcp_server.agent_metadata.get(agent_id)
        if meta:
            # Agent exists - use their monitor with existing state
            monitor = mcp_server.get_or_create_monitor(agent_id)
            from src.agent_monitor_state import ensure_hydrated
            await ensure_hydrated(monitor, agent_id)
            agent_state_source = "existing"

    if monitor is None:
        # No registered agent - create temporary monitor with fresh default state
        # Use a placeholder ID that won't persist (simulation only)
        monitor = UNITARESMonitor("_simulation_temp_", load_state=False)
        agent_id = "_simulation_temp_"

    # Validate parameters for simulation (coerce str → float)
    raw_complexity = arguments.get("complexity", 0.5)
    try:
        complexity = float(raw_complexity) if raw_complexity is not None else 0.5
    except (TypeError, ValueError):
        complexity = 0.5

    # Dialectic condition enforcement (only applies to existing agents)
    dialectic_warnings = []
    if meta and agent_state_source == "existing":
        try:
            if getattr(meta, "dialectic_conditions", None):
                from .dialectic.enforcement import enforce_complexity_limit
                complexity, cap_warning = enforce_complexity_limit(
                    meta.dialectic_conditions, complexity
                )
                if cap_warning:
                    dialectic_enforcement_warning = cap_warning
                    arguments["complexity"] = complexity
        except Exception as e:
            logger.warning(f"Could not enforce dialectic conditions: {e}", exc_info=True)

    # Confidence: If not provided (None), let governance_monitor derive from state
    raw_confidence = arguments.get("confidence")
    try:
        confidence = float(raw_confidence) if raw_confidence is not None else None
    except (TypeError, ValueError):
        confidence = None

    ethical_drift = arguments.get("ethical_drift", [0.0, 0.0, 0.0])

    # Prepare agent state
    import numpy as np
    agent_state = {
        "parameters": np.array(arguments.get("parameters", [])),
        "ethical_drift": np.array(ethical_drift),
        "response_text": arguments.get("response_text", ""),
        "complexity": complexity  # Use validated value
    }

    from src.behavioral_sensor import actor_work_tool_stats_enabled

    if actor_work_tool_stats_enabled():
        from src.audit_db import ensure_actor_work_tool_stats_async

        await ensure_actor_work_tool_stats_async(agent_id, agent_state)

    # Run simulation (doesn't persist state) with confidence
    result = monitor.simulate_update(agent_state, confidence=confidence)

    # Post-ODE: enforce risk targets and retire stored, unprovenanced coherence targets.
    if meta and agent_state_source == "existing":
        try:
            if getattr(meta, "dialectic_conditions", None):
                from .dialectic.enforcement import enforce_post_ode_conditions
                decision = result.get("decision", {})
                escalated_decision, condition_warnings = enforce_post_ode_conditions(
                    meta.dialectic_conditions, result.get("metrics", {}), decision
                )
                if escalated_decision is not decision:
                    result["decision"] = escalated_decision
                    result["dialectic_escalation"] = True
                    from .updates.phases import rewrap_behavioral_verdict
                    rewrap_behavioral_verdict(result, escalated_decision)
                dialectic_warnings.extend(condition_warnings)
        except Exception as e:
            logger.warning(f"Could not enforce post-ODE dialectic conditions: {e}", exc_info=True)

    # A simulation previews the same effective directive as a real check-in.
    # It never applies a lifecycle effect, but it must preserve the raw policy
    # recommendation and operator posture in the same response fields.
    apply_policy_actuation_posture(result, posture=posture)

    # LITE MODE: Simplified response for smaller models/local agents
    lite_mode = arguments.get("lite", False)
    
    if lite_mode:
        # Minimal response: decision + key metrics only
        response = {
            "simulation": True,
            "agent_state_source": agent_state_source,
            "status": result.get("status", "unknown"),
            "decision": result.get("decision", {}),
            "metrics": {
                "E": result.get("metrics", {}).get("E"),
                "I": result.get("metrics", {}).get("I"),
                "S": result.get("metrics", {}).get("S"),
                "V": result.get("metrics", {}).get("V"),
                "coherence": result.get("metrics", {}).get("coherence"),
                "risk_score": result.get("metrics", {}).get("risk_score"),
            },
            "guidance": result.get("guidance"),
            "_note": "Lite mode: Use lite=false for full diagnostics",
        }
        if result.get("enforcement", {}).get("requested"):
            response["policy_evaluation"] = result.get("policy_evaluation", {})
            response["enforcement"] = result.get("enforcement", {})
    else:
        # Full response with all details
        response = {
            "simulation": True,
            "agent_state_source": agent_state_source,
            **result
        }

    # Add note if using fresh state
    if agent_state_source == "fresh":
        response["note"] = (
            "Simulated with fresh default state (E=0.5, I=0.5, S=0.5, V=0). "
            "No agent was registered. Call onboard() or process_agent_update() to create one."
        )

    # Add dialectic warnings if applicable
    if dialectic_enforcement_warning:
        response["dialectic_warning"] = dialectic_enforcement_warning
    if dialectic_warnings:
        response["dialectic_condition_warnings"] = dialectic_warnings

    from src.governance_glossary import explain_ethical_drift_vector, get_eisv_glossary
    response["eisv_labels"] = get_eisv_glossary()
    response["input_glossary"] = {
        "ethical_drift": explain_ethical_drift_vector(ethical_drift),
    }

    return success_response(response)


def _presence_session_id(ctx) -> Optional[str]:
    """The caller's client_session_id for its presence heartbeat.

    UpdateContext carries no client_session_id attribute; the id arrives in the
    arguments (or the request context). Without it every check-in heartbeat
    was nameless, so a session's own clean-exit release could never tell its
    check-ins from an unnamed live caller's.
    """
    session_id = getattr(ctx, "client_session_id", None)
    if not session_id:
        arguments = getattr(ctx, "arguments", None) or {}
        session_id = arguments.get("client_session_id")
    if not session_id:
        try:
            from src.mcp_handlers.context import get_context_client_session_id

            session_id = get_context_client_session_id()
        except Exception:  # pragma: no cover - defensive
            session_id = None
    return str(session_id) if session_id else None


def _schedule_agent_presence_heartbeat(ctx) -> None:
    """Fire-and-forget: keep this agent's agent:/<uuid> lease-plane presence lease fresh.

    Best-effort side-effect on the check-in path. Never raises into the caller,
    and deliberately NOT routed through the activity tracker / governance-tool
    path, so the lease heartbeat cannot feed loop-detection (the auto-heartbeat
    false-positive class). See agent_presence_lease for why check-in remains a
    liveness trigger even though onboard now acquires the initial lease.
    """
    try:
        from src.mcp_handlers.identity.agent_presence_lease import (
            schedule_agent_presence_heartbeat,
        )

        schedule_agent_presence_heartbeat(
            getattr(ctx, "agent_uuid", "") or "",
            _presence_session_id(ctx),
        )
    except Exception as e:  # pragma: no cover - scheduling must never affect the check-in
        logger.debug(f"agent presence lease scheduling skipped: {e}")


def _unexpected_failure_code(exc: BaseException) -> str:
    """The error code for a check-in that failed unexpectedly, by exception type.

    Never by message text: that names whatever the exception happened to
    mention, so a database fault quoting "invalid" read as a bad parameter.
    """
    import errno
    import socket

    import asyncpg

    # The locked update re-raises what it caught inside a bare Exception.
    while type(exc) is Exception and exc.__cause__ is not None:
        exc = exc.__cause__

    if isinstance(exc, TimeoutError):
        return "TIMEOUT"
    # Before PostgresError, which these subclass.
    if isinstance(exc, (asyncpg.PostgresConnectionError, asyncpg.CannotConnectNowError)):
        return "CONNECTION_ERROR"
    if isinstance(exc, OSError):
        # OSError also covers files: a full disk is not a lost connection.
        # asyncio reports several failed addresses in one OSError without errno.
        network = (
            isinstance(exc, (ConnectionError, socket.gaierror))
            or (type(exc) is OSError and exc.errno is None)
            or exc.errno in (errno.ENETUNREACH, errno.EHOSTUNREACH, errno.ENETDOWN, errno.EADDRNOTAVAIL)
        )
        return "CONNECTION_ERROR" if network else "UNEXPECTED_ERROR"
    if isinstance(exc, (asyncpg.PostgresError, asyncpg.InterfaceError)):
        return "DATABASE_ERROR"
    return "UNEXPECTED_ERROR"


@mcp_tool("process_agent_update", timeout=60.0)
async def handle_process_agent_update(arguments: Dict[str, Any]) -> Sequence[TextContent]:
    """Share your work and get feedback. Auto-binds identity on first call.

    Args:
        agent_id: Optional display name (auto-generated if not provided)
        response_text: Description of your work
        task_type: "divergent" (exploring) or "convergent" (focused)
        complexity: 0.0-1.0 how complex was this work
        confidence: 0.0-1.0 how confident are you
        lite: If true, returns compact response. Alias for response_mode='compact'
        include_memory_suggestions: Opt in to KG recall for this check-in (default false)
        response_mode: 'auto' (compact unless action is needed), 'compact' (brief metrics), 'standard'/'interpreted' (bounded explained summary), 'mirror' (actionable diagnostics), 'full' (everything), 'receipt' (sync_state's default receipt-sized reply; compact payload on this canonical name). Legacy bare shape: 'minimal'.

    No api_key needed - identity is bound to session via UUID.
    """
    from .validators import apply_param_aliases
    from .updates.context import UpdateContext
    from src.services.checkin_delivery_grant import (
        contains_delivery_grant,
        strip_delivery_grant,
    )
    from src.services.checkin_intake_handoff import make_grant_error_reply
    import src.mcp_handlers.updates.enrichments  # noqa: F401 — triggers registration

    if contains_delivery_grant(arguments):
        strip_delivery_grant(arguments)
        return make_grant_error_reply(
            "delivery_grant is restricted to authenticated internal check-in intake deliveries",
            error_code="DELIVERY_GRANT_FORBIDDEN",
            reason="delivery_grant_forbidden",
        )

    # MAGNET PATTERN: Accept fuzzy inputs (text, message, work -> response_text)
    arguments = dict(apply_param_aliases("process_agent_update", arguments))

    # Restore Python-signed sync_state alias default on authenticated intake
    # deliveries without overriding caller response_mode, agent verbosity
    # preference, or UNITARES_PROCESS_UPDATE_RESPONSE_MODE.
    from src.services.checkin_intake_handoff import get_active_intake_delivery

    active_delivery = get_active_intake_delivery()
    if active_delivery is not None and active_delivery.claims is not None:
        from src.mcp_handlers.support.param_normalization import (
            ALIAS_RESPONSE_MODE_KEY,
            SYNC_STATE_ALIAS_KEY,
        )

        if active_delivery.claims.alias_response_mode:
            arguments.setdefault(
                ALIAS_RESPONSE_MODE_KEY, active_delivery.claims.alias_response_mode
            )
        if (
            active_delivery.claims.sync_state_alias
            or active_delivery.claims.alias_response_mode == "receipt"
        ):
            arguments.setdefault(SYNC_STATE_ALIAS_KEY, True)

    # Repair LLM-facing MCP payloads that placed S22 provenance metadata inside
    # recent_tool_results. The middleware path performs the same recovery before
    # validation; this direct handler call covers REST/direct HTTP callers.
    try:
        from src.provenance_context import recover_mangled_s22_provenance

        recovery_warnings = recover_mangled_s22_provenance(arguments)
        if recovery_warnings:
            existing = arguments.get("_mangled_s22_recovery_warnings") or []
            arguments["_mangled_s22_recovery_warnings"] = [
                *existing,
                *recovery_warnings,
            ]
    except Exception as exc:
        logger.debug("S22 provenance unmangling skipped at handler entry: %s", exc)

    # LITE MODE SHORTHAND
    if arguments.get("lite") in (True, "true", "1", 1):
        if not arguments.get("response_mode"):
            arguments["response_mode"] = "compact"

    logger.info(f"[SESSION_DEBUG] process_agent_update() entry: args_keys={list(arguments.keys()) if arguments else []}")

    ctx = UpdateContext(arguments=arguments, mcp_server=mcp_server)

    from src.services.checkin_intake_notices import note_handler_reached

    note_handler_reached(ctx)

    try:
        result = await run_process_update_workflow(ctx, serializer=success_response)
        # Keep the ephemeral-agent presence lease fresh on the check-in path so
        # the archival liveness gate can distinguish a live ephemeral agent from
        # an exited one. Residents + raw-MCP agents bypass onboard, so liveness
        # belongs here. Fire-and-forget; never affects the check-in result.
        # Not for a lookup, well formed or not: it may be made for an agent that
        # has exited.
        if arguments.get("receipt_only") is None or arguments["receipt_only"] is False:
            _schedule_agent_presence_heartbeat(ctx)
        elif arguments.get("receipt_only") is True:
            from src.services.checkin_intake_handoff import enrich_receipt_only_reply

            result = enrich_receipt_only_reply(
                result,
                agent_uuid=getattr(ctx, "agent_uuid", None) or getattr(ctx, "agent_id", None),
                idempotency_key=arguments.get("idempotency_key"),
            )
        return result
    except PermissionError as e:
        return [error_response(
            f"Authentication failed: {str(e)}",
            error_code="AUTHENTICATION_FAILED",
            error_category="auth_error",
            details={"error_type": "authentication_error"},
            recovery={
                "action": "Bind an identity for this process, then retry",
                "related_tools": ["start_session", "identity"],
                "workflow": (
                    "1. start_session(force_new=true) and keep the returned "
                    "client_session_id 2. pass client_session_id on this call. "
                    "API keys are deprecated: the agent_uuid is the auth "
                    "credential, and no tool returns a full key."
                )
            }
        )]
    except ValueError as e:
        from src.agent_loop_detection import (
            AgentArchivedError, LoopDetectedError, PolicyConfigurationError,
        )

        error_msg = str(e)
        if isinstance(e, LoopDetectedError):
            return [error_response(
                error_msg,
                error_code="LOOP_DETECTED",
                error_category="state_error",
                details={"error_type": "loop_detected"},
                recovery={
                    "action": "Wait for cooldown period to expire before retrying",
                    "related_tools": ["get_governance_metrics"],
                    "workflow": "1. Check current agent status 2. Wait for cooldown to expire 3. Retry with different parameters"
                }
            )]
        if isinstance(e, AgentArchivedError):
            return [error_response(
                error_msg,
                error_code="AGENT_ARCHIVED",
                error_category="state_error",
                details={"error_type": "agent_archived"},
                recovery={
                    "action": (
                        "Reclaim it with start_session(resume=true) from the same live "
                        "process, or start over with start_session(force_new=true)"
                    ),
                    "related_tools": ["start_session"],
                }
            )]
        if isinstance(e, PolicyConfigurationError):
            logger.error(f"Check-in refused by a server setting: {e}")
            return [error_response(
                f"The server is misconfigured: {error_msg}",
                error_code="SERVER_MISCONFIGURED",
                error_category="system_error",
                details={"error_type": "unexpected_error"},
                recovery={
                    "action": "Nothing in this call is wrong. The operator must correct the server setting",
                    "related_tools": ["health_check"],
                }
            )]
        return [error_response(
            f"Validation error: {error_msg}",
            error_code="INVALID_PARAM",
            error_category="validation_error",
            details={"error_type": "validation_error"},
            recovery={
                "action": "Check your parameters and try again",
                "related_tools": ["health_check"],
                "workflow": "1. Verify all parameters are valid 2. Check system health 3. Retry"
            }
        )]
    except Exception as e:
        # FAIL-OPEN posture (deliberate). When the assessment pipeline itself
        # errors (DB/Redis outage, internal bug), governance returns an error
        # response with NO verdict/action field — it does NOT synthesize a
        # `pause`. The agent therefore proceeds. This is correct for an
        # advisory, non-guardrail system (see docs/REVIEWER_GUIDE.md "Failure &
        # oscillation postures"): fail-CLOSED would let a transient infra blip
        # mass-pause the whole fleet, and the anyio/asyncpg/Redis latency class
        # documented in CLAUDE.md makes that a live risk, not a hypothetical.
        # The verdict path's normal pauses (CIRS/void/coherence/high-risk/low
        # basin in monitor_decision.py) are unaffected — this branch only covers
        # the case where the assessment could not be computed at all.
        logger.error(f"Unexpected error in process_agent_update: {e}", exc_info=True)
        return [error_response(
            f"An unexpected error occurred: {str(e)}",
            error_code=_unexpected_failure_code(e),
            error_category="system_error",
            details={"error_type": "unexpected_error"},
            recovery={
                "action": "Check server logs for details. If this persists, try restarting the MCP server",
                "related_tools": ["health_check", "admin"],
                "workflow": "1. Check system health 2. Review server logs 3. Restart MCP server if needed"
            }
        )]
