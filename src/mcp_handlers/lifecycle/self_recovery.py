"""
Self-Recovery Review - Simplified Recovery Without External Reviewers

This replaces the heavyweight dialectic system with a streamlined self-reflection
approach that still maintains safety guardrails.

Design Philosophy:
- Agents should be able to recover from stuck states autonomously
- No waiting for external reviewers (who may not exist)
- Still require reflection (not just blind resume)
- Log everything for audit trail
- Enforce safety limits

The old dialectic system:
- thesis → antithesis → synthesis with 2hr waits
- Required external reviewer (rarely available)
- 6-hour total timeout before fallback
- Mostly just added delay before auto-resolve

The new self-recovery:
- Agent reflects on what went wrong
- Proposes what to change
- System validates safety
- Resume or escalate immediately
- No external dependencies

Author: Claude (governance agent)
Created: 2026-01-29
"""

from typing import Dict, Any, Sequence, List, Optional
from mcp.types import TextContent
from datetime import datetime, timezone
import json

from src.agent_metadata_persistence import effective_metadata, fill_registry, record_attempt
from ..support.agent_auth import require_registered_agent_async as require_registered_agent
from ..utils import (
    success_response,
    error_response,
    verify_agent_ownership
)
from ..decorators import mcp_tool
from ..support.coerce import safe_float, resolve_agent_uuid
from .helpers import (
    _recovery_target,
    _resume_with_persistence,
    clear_loop_detector_state,  # noqa: F401 — re-exported for legacy imports from this module
)
from .recovery_policy import (
    compute_recovery_margin,
    read_risk_authority,
    recovery_policy_context,
)
from src import agent_storage
from src.checkin_assessor import assessor_enabled
from src.logging_utils import get_logger
from src.mcp_handlers.shared import lazy_mcp_server as mcp_server

logger = get_logger(__name__)

# Safety limits for recovery conditions
FORBIDDEN_CONDITIONS = [
    "disable governance",
    "bypass safety",
    "remove monitoring",
    "ignore limits",
    "skip checks",
]

MAX_RISK_FOR_SELF_RECOVERY = 0.65  # Matches lifecycle.py review thresholds
# operator_resume_agent refuses above this even with force=True (hard limit).
OPERATOR_RESUME_HARD_RISK_LIMIT = 0.80

# A monitor can hold no risk that any verdict was made from: the resolved pair
# did not survive a restart and could not be restored from the durable record.
# That is not a low reading, so every gate below refuses instead of choosing a
# number.  Recovery stays available the moment one measured check-in lands.
NO_RISK_AUTHORITY_REASON = (
    "No resolved risk is available for this agent - the risk paired with its "
    "last governance verdict did not survive restart and could not be restored "
    "from the durable record. Absence of a reading is not a safe reading."
)
NO_RISK_AUTHORITY_RESOLUTION = (
    "Submit one check-in (sync_state) to produce a measured risk, or request "
    "human review via leave_note(tags=['needs-human'])"
)

# A server with no assessor (UNITARES_CHECKIN_ASSESSOR=none) has no risk or
# stability (void) reading, so recovery there neither creates a monitor nor reports one.
NO_ASSESSOR_RECOVERY_NOTE = (
    "This server runs without a check-in assessor (UNITARES_CHECKIN_ASSESSOR=none), "
    "so no risk or stability reading gates recovery; ownership and status decide."
)

def validate_recovery_conditions(conditions: List[str]) -> tuple[bool, Optional[str]]:
    """
    Validate that recovery conditions don't violate safety limits.
    
    Returns:
        (is_safe, violation_reason)
    """
    if not conditions:
        return True, None
    
    for condition in conditions:
        condition_lower = condition.lower()
        for forbidden in FORBIDDEN_CONDITIONS:
            if forbidden in condition_lower:
                return False, f"Condition '{condition}' contains forbidden term '{forbidden}'"
    
    # Check for suspiciously vague conditions
    vague_terms = ["everything", "anything", "always", "never check", "trust me"]
    for condition in conditions:
        condition_lower = condition.lower()
        for vague in vague_terms:
            if vague in condition_lower:
                return False, f"Condition '{condition}' is too vague (contains '{vague}')"
    
    return True, None

def assess_recovery_safety(
    coherence: float,
    risk_score: float | None,
    void_active: bool,
    void_value: float,
    reflection: str,
) -> dict:
    """
    Assess whether self-recovery is safe or needs escalation.
    
    Returns dict with:
        - safe: bool - whether self-recovery is allowed
        - reason: str - why or why not
        - recommendation: str - what to do
        - metrics: dict - the assessed metrics
    """
    metrics = {
        "coherence": coherence,
        "coherence_source": "legacy_tanh_v",
        "coherence_role": "ode_control_feedback",
        "coherence_authoritative": False,
        "risk_score": risk_score,
        "void_active": void_active,
        "void_value": void_value,
    }
    policy = recovery_policy_context(
        coherence=coherence,
        authoritative_inputs=("risk_score", "void_active", "reflection"),
    )
    
    # Hard limits - must escalate
    if void_active:
        return {
            "safe": False,
            "reason": "Void is active - accumulated E-I imbalance requires human review",
            "recommendation": "Wait for void to clear or request human assistance",
            "escalate": True,
            "metrics": metrics,
            "recovery_policy": policy,
        }
    
    if risk_score is not None and risk_score > MAX_RISK_FOR_SELF_RECOVERY:
        return {
            "safe": False,
            "reason": f"Risk score ({risk_score:.2f}) exceeds self-recovery limit ({MAX_RISK_FOR_SELF_RECOVERY})",
            "recommendation": "Request human review or wait for risk to decrease",
            "escalate": True,
            "metrics": metrics,
            "recovery_policy": policy,
        }
    
    # Check reflection quality (basic heuristics)
    if not reflection or len(reflection.strip()) < 20:
        return {
            "safe": False,
            "reason": "Reflection too brief - genuine reflection requires more thought",
            "recommendation": "Provide a more detailed reflection on what happened and what you'll change",
            "escalate": False,  # Not dangerous, just needs more thought
            "metrics": metrics,
            "recovery_policy": policy,
        }
    
    # Soft limits - allowed but with warnings
    warnings = []
    if risk_score is not None and risk_score > 0.50:
        warnings.append(f"Risk score ({risk_score:.2f}) is elevated - proceed carefully")
    if abs(void_value) > 0.5:
        warnings.append(f"Void value ({void_value:.2f}) shows some E-I imbalance")
    
    return {
        "safe": True,
        "reason": "Metrics within self-recovery limits",
        "recommendation": "Self-recovery approved" + (f" with warnings: {'; '.join(warnings)}" if warnings else ""),
        "warnings": warnings,
        "escalate": False,
        "metrics": metrics,
        "recovery_policy": policy,
    }

# NOTE: handle_self_recovery_review is defined in lifecycle.py (canonical version)
# This duplicate was removed Feb 2026 to avoid registration conflicts.
# The helper functions below (assess_recovery_safety, validate_recovery_conditions)
# are still used by the lifecycle.py version.

# ============================================================================
# CONSOLIDATED SELF_RECOVERY TOOL
# Single entry point with action dispatch - replaces 3 separate tools
# ============================================================================

# default_action/known_actions mirror SelfRecoveryParams.action
# (Literal["check","quick","review"], default "check") and the dispatch below.
# Not an action_router — declared by hand so the shared (tool, action) resolver
# and the tool_usage telemetry clamp see the same vocabulary the handler routes
# on. Without default_action a bare self_recovery() audited as no-action while
# actually running "check".
@mcp_tool(
    "self_recovery",
    timeout=15.0,
    default_action="check",
    known_actions={"check", "quick", "review"},
)
async def handle_self_recovery(arguments: Dict[str, Any]) -> Sequence[TextContent]:
    """
    Unified self-recovery tool for stuck/paused agents.

    Actions:
        check  - See what recovery options are available (read-only)
        quick  - Fast resume for safe states (risk <= 0.40, no void)
        review - Full recovery with reflection (for moderate states)

    Natural workflow:
        1. self_recovery(action="check") - see what's available
        2. self_recovery(action="quick") - if safe enough
        3. self_recovery(action="review", reflection="...") - if not
    """
    action = arguments.get("action", "check")

    if action == "check":
        return await handle_check_recovery_options(arguments)
    elif action == "quick":
        return await handle_quick_resume(arguments)
    elif action == "review":
        # Dispatch to lifecycle.py handler
        from .handlers import handle_self_recovery_review
        return await handle_self_recovery_review(arguments)
    else:
        return [error_response(
            f"Unknown action: {action}",
            error_code="INVALID_ACTION",
            error_category="validation_error",
            recovery={
                "valid_actions": ["check", "quick", "review"],
                "examples": [
                    'self_recovery(action="check")',
                    'self_recovery(action="quick")',
                    'self_recovery(action="review", reflection="I was stuck because...")',
                ],
            }
        )]

@mcp_tool("check_recovery_options", timeout=10.0, register=False)
async def handle_check_recovery_options(arguments: Dict[str, Any]) -> Sequence[TextContent]:
    """
    Check if an agent is eligible for self-recovery.
    
    This is a read-only check that doesn't modify state. Use it to understand
    what's needed before attempting self_recovery_review.
    
    Returns:
        - eligible: bool - whether recovery is needed and passes the review gates
        - recovery_needed: bool | None - whether status calls for recovery
        - recovery_status: str - not_needed, eligible, blocked, or unknown
        - blockers: list - what's preventing recovery (if any)
        - metrics: dict - current governance metrics
        - recommendations: list - what to do next
    """
    agent_id, error = await require_registered_agent(arguments)
    if error:
        return [error]
    
    agent_uuid = resolve_agent_uuid(arguments, agent_id)

    if not assessor_enabled():
        return _recovery_options_without_assessor(agent_uuid)

    # Get current metrics (coherence is compatibility-only diagnostic context;
    # risk and void supply recovery authority).
    try:
        monitor = mcp_server.get_or_create_monitor(agent_uuid)
        from src.agent_monitor_state import ensure_hydrated
        await ensure_hydrated(monitor, agent_uuid)
        metrics = monitor.get_metrics()

        coherence = safe_float(monitor.state.coherence, 0.5)
        risk_authority = read_risk_authority(metrics)
        risk_score = risk_authority.risk
        void_active = bool(monitor.state.void_active)
        void_value = safe_float(monitor.state.V, 0.0)

    except Exception as e:
        return [error_response(f"Could not get metrics: {e}")]
    
    # Check blockers
    blockers = []
    if void_active:
        blockers.append({
            "type": "void_active",
            "message": "Void is active - E-I imbalance has accumulated",
            "resolution": "Wait for void to clear or request human help",
        })
    
    if risk_authority.is_lost:
        blockers.append({
            "type": "no_risk_authority",
            "message": NO_RISK_AUTHORITY_REASON,
            "resolution": NO_RISK_AUTHORITY_RESOLUTION,
        })
    elif risk_score is not None and risk_score > MAX_RISK_FOR_SELF_RECOVERY:
        blockers.append({
            "type": "high_risk",
            "message": f"Risk ({risk_score:.2f}) exceeds limit ({MAX_RISK_FOR_SELF_RECOVERY})",
            "resolution": "Wait for risk to decrease or request human review",
        })
    
    meta = effective_metadata(agent_uuid, mcp_server.agent_metadata.get(agent_uuid))
    status = getattr(meta, "status", None)
    recovery_needed = (
        True if status in ("paused", "waiting_input", "moderate")
        else False if status == "active"
        else None
    )
    if status == "paused":
        # A paused agent cannot write the check-in that would lower its risk,
        # so "wait for risk to decrease" only ends at expiry; name the exits
        # that actually accept a paused agent instead.
        for blocker in blockers:
            if blocker.get("type") == "high_risk":
                blocker["resolution"] = (
                    "Risk stays at the reading that paused you while you are "
                    "paused; open a dialectic review with request_review, or "
                    "wait for the pause to expire or an operator to resume you"
                )
            elif blocker.get("type") == "no_risk_authority":
                blocker["resolution"] = (
                    "A paused agent cannot submit the check-in that would "
                    "produce a measured risk; open a dialectic review with "
                    "request_review, or wait for the pause to expire or an "
                    "operator to resume you"
                )
    eligible = recovery_needed is True and len(blockers) == 0
    recovery_status = (
        "not_needed" if recovery_needed is False
        else "unknown" if recovery_needed is None
        else "eligible" if eligible
        else "blocked"
    )

    # Eligibility is actionable only when the identity actually needs recovery.
    # An absent first reading is uninitialized state, not a request to reflect.
    if recovery_needed is False:
        recommendations = [
            "Recovery is not needed; this identity is active.",
            (
                "Governance state is uninitialized; submit sync_state when there is meaningful work to report."
                if risk_authority.is_unmeasured
                else "Risk authority is unavailable; inspect check_working_state before relying on a risk assessment."
                if risk_authority.is_lost
                else "Continue normal work; no recovery reflection is required."
            ),
        ]
    elif recovery_needed is None:
        recommendations = [
            "Recovery need could not be determined from the current status.",
            "Inspect check_working_state before attempting recovery.",
        ]
    elif eligible:
        recommendations = [
            "You're eligible for self-recovery",
            "Call self_recovery(action='review') with a genuine reflection",
            "Include specific conditions you'll follow",
        ]
    elif status == "paused":
        # leave_note is refused while paused (check_agent_can_operate).
        recommendations = [
            "Self-recovery not currently available",
            "Address the blockers listed above",
            "Use request_review to open a dialectic review of this pause; "
            "leave_note and other new shared-memory entries are refused while paused",
        ]
    else:
        recommendations = [
            "Self-recovery not currently available",
            "Address the blockers listed above",
            "Consider using leave_note(tags=['needs-human']) to request help",
        ]
    
    # Recovery headroom is based only on recovery-authoritative readings.
    margin_info = compute_recovery_margin(
        risk_score=risk_score,
        void_active=void_active,
        max_risk=MAX_RISK_FOR_SELF_RECOVERY,
    )
    policy = recovery_policy_context(
        coherence=coherence,
        authoritative_inputs=("risk_score", "void_active", "status"),
        coherence_source=metrics.get("coherence_source"),
        coherence_role=metrics.get("coherence_role"),
    )
    
    return success_response({
        "eligible": eligible,
        "status": status if isinstance(status, str) else None,
        "recovery_needed": recovery_needed,
        "recovery_status": recovery_status,
        "risk_authority": risk_authority.state,
        "blockers": blockers,
        "metrics": {
            "coherence": coherence,
            "risk_score": risk_score,
            "void_active": void_active,
            "void_value": void_value,
        },
        "margin": margin_info,
        "thresholds": {
            "max_risk_for_self_recovery": MAX_RISK_FOR_SELF_RECOVERY,
        },
        "recovery_policy": policy,
        "recommendations": recommendations,
    })

def _recovery_options_without_assessor(agent_uuid: str) -> Sequence[TextContent]:
    """self_recovery(action='check') on a server with no assessor.

    No monitor is created and no reading is reported: there is no risk or
    void reading to gate recovery, so status alone says whether recovery is
    needed, and nothing blocks it.
    """
    meta = effective_metadata(agent_uuid, mcp_server.agent_metadata.get(agent_uuid))
    status = getattr(meta, "status", None)
    recovery_needed = (
        True if status in ("paused", "waiting_input", "moderate")
        else False if status == "active"
        else None
    )
    if recovery_needed is False:
        recovery_status = "not_needed"
        recommendations = [
            "Recovery is not needed; this identity is active.",
            "Continue normal work; no recovery reflection is required.",
        ]
    elif recovery_needed is None:
        recovery_status = "unknown"
        recommendations = [
            "Recovery need could not be determined from the current status.",
            "Inspect check_working_state before attempting recovery.",
        ]
    else:
        recovery_status = "eligible"
        recommendations = [
            "You're eligible for self-recovery",
            "Call self_recovery(action='quick') to resume, or "
            "self_recovery(action='review') with a genuine reflection",
        ]
    return success_response({
        "eligible": recovery_needed is True,
        "status": status if isinstance(status, str) else None,
        "recovery_needed": recovery_needed,
        "recovery_status": recovery_status,
        "assessor": "none",
        "blockers": [],
        "note": NO_ASSESSOR_RECOVERY_NOTE,
        "recommendations": recommendations,
    })


async def _quick_resume_reading(agent_uuid: str):
    """quick_resume's EISV reading and strict checks (assessor on).

    Returns ``(refusal, coherence, risk_score, void_active, policy)``;
    ``refusal`` is the error to return, or None when the checks pass.
    """
    # Get current metrics (use safe_float for uninitialized agents)
    try:
        monitor = mcp_server.get_or_create_monitor(agent_uuid)
        from src.agent_monitor_state import ensure_hydrated
        await ensure_hydrated(monitor, agent_uuid)
        metrics = monitor.get_metrics()

        coherence = safe_float(monitor.state.coherence, 0.5)
        risk_authority = read_risk_authority(metrics)
        risk_score = risk_authority.risk
        void_active = bool(monitor.state.void_active)
        void_value = safe_float(monitor.state.V, 0.0)  # noqa: F841 - kept from the inline reading

    except Exception as e:
        return [error_response(f"Could not assess state: {e}")], None, None, None, None

    # Strict safety checks for quick_resume (stricter than self-recovery review).
    # Legacy coherence is C(V), directional ODE control feedback.  It remains
    # in the audit payload but cannot authorize or deny recovery.
    QUICK_RESUME_MAX_RISK = 0.40

    # Uninitialized agents (0 check-ins) have default EISV values (~0.5) which
    # aren't meaningful for safety — skip strict thresholds, only check void.
    meta = await fill_registry(agent_uuid, cache=mcp_server.agent_metadata)
    if meta and getattr(meta, 'total_updates', 0) == 0:
        checks = {"no_void": not void_active}
        authoritative_inputs = ("void_active", "status")
        logger.info(
            "[SELF_RECOVERY] Skipping strict thresholds for uninitialized agent"
        )
    else:
        checks = {
            "risk_low": risk_score is not None and risk_score <= QUICK_RESUME_MAX_RISK,
            "risk_authority": not risk_authority.is_lost,
            "no_void": not void_active,
        }
        authoritative_inputs = ("risk_score", "void_active", "status")
    policy = recovery_policy_context(
        coherence=coherence,
        authoritative_inputs=authoritative_inputs,
        coherence_source=metrics.get("coherence_source"),
        coherence_role=metrics.get("coherence_role"),
    )

    if not all(checks.values()):
        failed = [k for k, v in checks.items() if not v]
        return [error_response(
            f"State not safe enough for quick_resume. Failed: {failed}. "
            f"Use self_recovery(action='review') instead (allows recovery with reflection).",
            error_code="NOT_SAFE_FOR_QUICK_RESUME",
            error_category="safety_error",
            recovery={
                "action": "Use self_recovery(action='review') with reflection",
                "example": 'self_recovery(action="review", reflection="I was stuck because...")',
                "related_tools": ["self_recovery"],
            },
            context={
                "metrics": {
                    "coherence": coherence,
                    "risk_score": risk_score,
                    "void_active": void_active,
                },
                "thresholds": {
                    "max_risk": QUICK_RESUME_MAX_RISK,
                },
                "recovery_policy": policy,
            }
        )], coherence, risk_score, void_active, policy
    return None, coherence, risk_score, void_active, policy


@mcp_tool("quick_resume", timeout=10.0, register=False)
async def handle_quick_resume(arguments: Dict[str, Any]) -> Sequence[TextContent]:
    """
    Quick resume for agents in clearly safe states - no reflection required.
    
    This is the fastest path to recovery when:
    - risk < 0.40 (low risk)
    - no void active
    - status is waiting_input or paused
    
    For agents that don't meet these strict criteria, use self_recovery_review
    which requires reflection but allows recovery at lower thresholds.
    
    Optional:
        reason: str - Brief note about why resuming (for audit)
    
    Recovery Hierarchy:
    1. quick_resume - safest states, no reflection needed
    2. self_recovery_review - moderate states, reflection required
    3. Human escalation - unsafe states
    """
    agent_id, error = await require_registered_agent(arguments)
    if error:
        return [error]
    
    agent_uuid = resolve_agent_uuid(arguments, agent_id)
    
    # Verify ownership
    if not verify_agent_ownership(agent_uuid, arguments):
        return [error_response(
            "Authentication required. You can only resume your own agent.",
            error_code="AUTH_REQUIRED",
            error_category="auth_error",
        )]
    
    reason = arguments.get("reason", "Quick resume - state is safe")

    # Mark recovery attempt so loop detector grants a 120s grace period.
    # Set before safety checks so even failed attempts suppress Pattern 2/5/6.
    meta_early = mcp_server.agent_metadata.get(agent_uuid)
    target = _recovery_target(meta_early)
    if meta_early:
        recovery_attempt_at = datetime.now(timezone.utc).isoformat()
        record_attempt(agent_uuid, recovery_attempt_at)
        try:
            await agent_storage.persist_runtime_state(
                agent_uuid,
                recovery_attempt_at=recovery_attempt_at,
            )
        except Exception as e:
            logger.warning(
                f"PostgreSQL persist_runtime_state failed for quick_resume attempt: {e}",
                exc_info=True,
            )
            return [error_response(
                f"Failed to quick_resume agent '{agent_id}': persistence error",
                error_code="PERSIST_FAILED",
                error_category="system_error",
                details={"agent_id": agent_id, "cause": str(e)},
            )]

    no_assessor = not assessor_enabled()
    if no_assessor:
        # No assessor: no monitor is created and no reading gates or
        # describes the resume; ownership (above) and status (below) decide.
        audit_metrics = {"assessor": "none"}
    else:
        refusal, coherence, risk_score, void_active, policy = await _quick_resume_reading(agent_uuid)
        if refusal is not None:
            return refusal
        audit_metrics = {
            "metrics": {
                "coherence": coherence,
                "risk_score": risk_score,
                "void_active": void_active,
            },
        }

    # Check status
    meta = mcp_server.agent_metadata.get(agent_uuid) or meta_early
    if not meta:
        return [error_response("Agent not found")]
    
    valid_statuses = ["waiting_input", "paused", "active", "moderate"]
    if meta.status not in valid_statuses:
        return [error_response(
            f"Cannot quick_resume from status '{meta.status}'",
            recovery={"valid_statuses": valid_statuses}
        )]
    
    event_details = f"Quick resume: {reason}"
    previous_status, persist_error = await _resume_with_persistence(
        meta,
        agent_uuid=agent_uuid,
        event_name="quick_resumed",
        reason=event_details,
        error_response_id=agent_id,
        error_action="quick_resume",
        target=target, storage_module=agent_storage,
    )
    if persist_error:
        return persist_error

    # Only a committed resume belongs in the success audit.
    try:
        from ..knowledge.handlers import store_discovery_internal
        await store_discovery_internal(
            agent_id=agent_uuid,
            summary=f"Quick resume: {reason[:100]}",
            discovery_type="recovery",
            details=json.dumps({
                "type": "quick_resume",
                "reason": reason,
                **audit_metrics,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }),
            tags=["recovery", "quick-resume", "audit"],
            severity="info",
            source="self_recovery_quick_resume",
        )
    except Exception as e:
        logger.warning(f"Failed to log quick_resume: {e}")

    if no_assessor:
        return success_response({
            "success": True,
            "recovered": True,
            "method": "quick_resume",
            "agent_id": agent_id,
            "message": "Quick resume successful",
            "previous_status": previous_status,
            "assessor": "none",
            "note": NO_ASSESSOR_RECOVERY_NOTE,
        })
    return success_response({
        "success": True,
        "recovered": True,
        "method": "quick_resume",
        "agent_id": agent_id,
        "message": "Quick resume successful - state was safe",
        "previous_status": previous_status,
        "metrics": {
            "coherence": coherence,
            "risk_score": risk_score,
        },
        "recovery_policy": policy,
    })

# ============================================================================
# OPERATOR-ASSISTED RECOVERY
# For Central Operator agent to recover stuck agents it doesn't own
# ============================================================================

async def _operator_resume_reading(target_agent_id: str, force: bool):
    """operator_resume_agent's EISV reading and limits (assessor on).

    Returns ``(refusal, target_metrics, recovery_policy, warnings)``;
    ``refusal`` is the error to return, or None when the limits pass.
    """
    # Get target metrics (use safe_float for uninitialized agents)
    try:
        monitor = mcp_server.get_or_create_monitor(target_agent_id)
        from src.agent_monitor_state import ensure_hydrated
        await ensure_hydrated(monitor, target_agent_id)
        metrics = monitor.get_metrics()

        coherence = safe_float(monitor.state.coherence, 0.5)
        risk_authority = read_risk_authority(metrics)
        risk_score = risk_authority.risk
        void_active = bool(monitor.state.void_active)
        void_value = safe_float(monitor.state.V, 0.0)
        
    except Exception as e:
        return [error_response(f"Could not get target metrics: {e}")], None, None, []
    
    # Hard limits - even operator can't override these
    if void_active:
        return [error_response(
            f"Cannot resume {target_agent_id}: void is active. "
            "This requires human intervention.",
            error_code="VOID_ACTIVE",
            error_category="safety_error",
            context={"void_value": void_value},
        )], None, None, []
    
    if risk_score is not None and risk_score > OPERATOR_RESUME_HARD_RISK_LIMIT:
        return [error_response(
            f"Cannot resume {target_agent_id}: risk ({risk_score:.2f}) exceeds hard limit "
            f"({OPERATOR_RESUME_HARD_RISK_LIMIT:.2f}). "
            "This requires human intervention.",
            error_code="RISK_TOO_HIGH",
            error_category="safety_error",
        )], None, None, []
    
    # Soft limits - warn but allow if force=True.
    # A missing reading is a soft limit rather than a hard one: an operator is
    # a human in the loop, and this tool exists for exactly the stuck cases
    # where the automated gates have already refused.  It still must not pass
    # silently, so it blocks until the operator says force=True.
    warnings = []
    if not force:
        if risk_authority.is_lost:
            warnings.append(NO_RISK_AUTHORITY_REASON)
        elif risk_score is not None and risk_score > 0.60:
            warnings.append(f"Risk ({risk_score:.2f}) is elevated")
        
        if warnings:
            return [error_response(
                f"Soft safety checks failed for {target_agent_id}: {'; '.join(warnings)}. "
                "Use force=True to override soft limits (hard limits still apply).",
                error_code="SOFT_SAFETY_FAILED",
                error_category="safety_error",
                context={
                    "coherence": coherence,
                    "risk_score": risk_score,
                    "warnings": warnings,
                },
                recovery={
                    "action": "Add force=True to override soft limits",
                    "example": f'operator_resume_agent(target_agent_id="{target_agent_id}", reason="...", force=True)',
                }
            )], None, None, warnings

    target_metrics = {
        "coherence": coherence,
        "risk_score": risk_score,
        "void_active": void_active,
    }
    policy = recovery_policy_context(
        coherence=coherence,
        authoritative_inputs=("risk_score", "void_active", "operator_authorization", "status"),
        coherence_source=metrics.get("coherence_source"),
        coherence_role=metrics.get("coherence_role"),
    )
    return None, target_metrics, policy, warnings


# Statuses operator resume accepts when no assessor gates it; the same set
# quick and reviewed recovery accept.
_OPERATOR_RESUMABLE_STATUSES = ("waiting_input", "paused", "active", "moderate")


@mcp_tool("operator_resume_agent", timeout=15.0)
async def handle_operator_resume_agent(arguments: Dict[str, Any]) -> Sequence[TextContent]:
    """
    Operator-assisted resume for stuck agents.
    
    This tool allows the Central Operator agent to resume other agents that are stuck.
    It requires:
    1. The caller to present a valid X-Unitares-Operator token (a self-claimed
       "operator" label or tag never counts; GHSA-r9q5-7j8h-82rr)
    2. The target agent to be in a resumable state
    3. A reason for the intervention
    
    This is for automated recovery by the operator agent, not for regular agents
    to resume each other (which would be a security issue).
    
    Required:
        target_agent_id: str - The agent to resume
        reason: str - Why the operator is resuming this agent
        
    Optional:
        force: bool - Skip soft safety checks (still respects hard limits)
    """
    # Get caller identity
    agent_id, error = await require_registered_agent(arguments)
    if error:
        return [error]
    
    caller_uuid = resolve_agent_uuid(arguments, agent_id)
    target_agent_id = arguments.get("target_agent_id")
    reason = arguments.get("reason", "Operator-assisted recovery")
    force = arguments.get("force", False)
    
    if not target_agent_id:
        return [error_response(
            "target_agent_id required - which agent should be resumed?",
            error_code="MISSING_TARGET",
            error_category="validation_error",
        )]
    
    # Verify caller is operator. Labels and tags are caller-claimed at onboard
    # and never server-verified, so they are not an authorization primitive;
    # only the X-Unitares-Operator token (UNITARES_OPERATOR_TOKENS allowlist)
    # grants operator standing here.
    meta = mcp_server.agent_metadata.get(caller_uuid)
    if not meta:
        return [error_response("Caller not found")]

    from ..identity.operator import is_operator_caller
    is_operator = is_operator_caller()

    if not is_operator:
        return [error_response(
            "Only operator agents can use this tool. "
            "For self-recovery, use self_recovery(action='review') or self_recovery(action='quick').",
            error_code="NOT_OPERATOR",
            error_category="auth_error",
            recovery={
                "action": "Use self-recovery tools instead",
                "related_tools": ["self_recovery"],
            }
        )]
    
    # Get target agent
    target_meta = await fill_registry(target_agent_id, cache=mcp_server.agent_metadata)
    if not target_meta:
        return [error_response(f"Target agent '{target_agent_id}' not found")]
    
    no_assessor = not assessor_enabled()
    target = _recovery_target(target_meta)
    if no_assessor and target_meta.status not in _OPERATOR_RESUMABLE_STATUSES:
        # With no assessor no reading limits the resume, so status does. An
        # archived agent comes back only through its own proof-carrying
        # start_session(resume=true); a deleted one does not come back.
        return [error_response(
            f"Cannot operator-resume '{target_agent_id}' from status "
            f"'{target_meta.status}'. This resumes a paused, waiting or active agent.",
            error_code="INVALID_STATUS_TRANSITION",
            error_category="state_error",
            details={
                "target_agent_id": target_agent_id,
                "status": target_meta.status,
                "assessor": "none",
            },
            recovery={"valid_statuses": list(_OPERATOR_RESUMABLE_STATUSES)},
        )]
    if no_assessor:
        # No assessor: no monitor is created and no reading limits or is
        # recorded with the resume; the operator token and status decide.
        target_reading = {"assessor": "none"}
        warnings = []
    else:
        refusal, target_metrics, policy, warnings = await _operator_resume_reading(
            target_agent_id, force,
        )
        if refusal is not None:
            return refusal
        target_reading = {"target_metrics": target_metrics}

    event_details = f"Resumed by operator {caller_uuid}: {reason}"
    previous_status, persist_error = await _resume_with_persistence(
        target_meta,
        agent_uuid=target_agent_id,
        event_name="operator_resumed",
        reason=event_details,
        error_response_id=target_agent_id,
        error_action="operator_resume",
        details_key="target_agent_id",
        target=target, storage_module=agent_storage,
    )
    if persist_error:
        return persist_error

    # Only a committed resume belongs in the success audit.
    try:
        from ..knowledge.handlers import store_discovery_internal
        await store_discovery_internal(
            agent_id=caller_uuid,  # Log under operator
            summary=f"Operator resumed {target_agent_id}: {reason[:100]}",
            discovery_type="operator_intervention",
            details=json.dumps({
                "operator_id": caller_uuid,
                "target_agent_id": target_agent_id,
                "reason": reason,
                "force": force,
                **target_reading,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }),
            tags=["operator", "intervention", "recovery", "audit"],
            severity="warning",  # Operator interventions are always notable
            source="operator_resume",
            extra_provenance={"target_agent_id": target_agent_id},
        )
        audit_note = "This intervention has been logged to the knowledge graph"
    except Exception as e:
        audit_note = "Agent resumed, but logging the intervention to the knowledge graph failed."
        logger.warning(f"Failed to log operator intervention: {e}")

    return success_response({
        "success": True,
        "action": "operator_resume",
        "operator_id": caller_uuid,
        "target_agent_id": target_agent_id,
        "reason": reason,
        "previous_status": previous_status,
        "force_used": force,
        "warnings": warnings if force else [],
        **(
            {"assessor": "none"} if no_assessor
            else {"target_metrics": target_metrics, "recovery_policy": policy}
        ),
        "audit_note": audit_note,
    })
