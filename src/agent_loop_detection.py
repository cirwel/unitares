"""
Agent loop detection and authenticated update processing.

Detects recursive self-monitoring loops, processes authenticated updates,
auto-initiates dialectic recovery for paused agents.
"""

from __future__ import annotations

import os
import re
import json
import time
import asyncio
import contextvars
from typing import Any, Awaitable, Callable, Dict, Optional
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from src.logging_utils import get_logger
from src.agent_metadata_model import agent_metadata
from src import eisv_instrument
from src.agent_monitor_state import monitors, save_monitor_state, save_monitor_state_async
from src.agent_identity_auth import verify_agent_ownership
from src.agent_metadata_persistence import load_metadata_async
from src.perf_monitor import record_ms as _perf_record_ms
from src.loop_rules import LoopWindow, evaluate_loop_rules, to_utc
from src.mcp_handlers.lifecycle.recovery_policy import read_risk_authority, render_risk
from src.cold_start_risk_confirmation import (
    CIRCUIT_BREAKER_DURABLE_EFFECT,
    CIRCUIT_BREAKER_IN_MEMORY_EFFECT,
    CIRCUIT_BREAKER_REUSED_DURABLE_EFFECT,
)

logger = get_logger(__name__)

# Telemetry: ring buffer of governance circuit breaker pause timestamps
_governance_pause_timestamps: deque[datetime] = deque(maxlen=100)

# prevent fire-and-forget tasks from being GC'd (P001)
_background_tasks: set[asyncio.Task] = set()


_POLICY_ACTUATION_MODES = frozenset({"observe", "enforce"})


class AgentArchivedError(ValueError):
    """A check-in was refused because its agent is archived."""


class LoopDetectedError(ValueError):
    """A check-in was refused by a loop cooldown (enforce posture only)."""


class PolicyConfigurationError(ValueError):
    """The server's own policy setting is not a value it accepts."""


def policy_actuation_posture() -> str:
    """Return the operator-owned policy actuation posture.

    EISV, risk, and CIRS produce an inferred recommendation. They acquire
    lifecycle authority only when the deployment explicitly opts into the
    compatibility posture. Invalid values fail the check-in instead of
    silently granting or removing authority.
    """
    posture = os.getenv("UNITARES_POLICY_ACTUATION", "observe").strip().lower()
    if posture not in _POLICY_ACTUATION_MODES:
        choices = ", ".join(sorted(_POLICY_ACTUATION_MODES))
        raise PolicyConfigurationError(
            "UNITARES_POLICY_ACTUATION must be one of "
            f"{choices}; got {posture!r}"
        )
    return posture


def _rewrap_behavioral_verdict(
    result: Dict[str, Any], decision: Dict[str, Any]
) -> None:
    """Keep the nested behavioral directive aligned with the effective action."""
    try:
        assessment = result.get("behavioral", {}).get("assessment", {})
        verdict = assessment.get("verdict")
        if isinstance(verdict, dict) and verdict.get("value") is not None:
            from src.governance_glossary import explain_verdict

            assessment["verdict"] = explain_verdict(
                verdict["value"], decision_action=decision.get("action")
            )
    except Exception as exc:
        logger.debug("Behavioral verdict re-wrap skipped: %s", exc)


def apply_policy_actuation_posture(
    result: Dict[str, Any], *, posture: str | None = None
) -> bool:
    """Project an inferred policy recommendation into an effective action.

    ``policy_evaluation`` keeps the monitor's unmodified recommendation for
    introspection and replay. ``decision`` is the agent-facing operational
    directive: in the default ``observe`` posture, a recommended pause becomes
    non-coercive guidance and cannot create a pause token or lifecycle hold.

    Returns ``True`` only when the compatibility posture authorizes the caller
    to apply a policy-requested circuit breaker. Authentication failures and
    archive state do not pass through this resolver and refuse in both
    postures. Rapid-loop cooldowns refuse only under enforce; under observe a
    detected loop is recorded and returned as advice
    (``validate_update_admission_async``).
    """
    posture = posture or policy_actuation_posture()
    if posture not in _POLICY_ACTUATION_MODES:
        choices = ", ".join(sorted(_POLICY_ACTUATION_MODES))
        raise ValueError(
            "UNITARES_POLICY_ACTUATION must be one of "
            f"{choices}; got {posture!r}"
        )
    decision = result.get("decision")
    decision = dict(decision) if isinstance(decision, dict) else {}
    recommended_action = decision.get("action", "unknown")
    requested = recommended_action in {"pause", "reject"}

    policy = result.get("policy_evaluation")
    if not isinstance(policy, dict):
        # The normal monitor result always supplies this envelope. Keep raw
        # provenance intact for in-process/custom monitor implementations too.
        result["policy_evaluation"] = {
            "policy_name": "monitor_decision",
            "policy_version": "v1",
            **decision,
        }

    enforcement = result.get("enforcement")
    enforcement = dict(enforcement) if isinstance(enforcement, dict) else {}
    enforcement.update({
        "schema": enforcement.get("schema") or "governance.enforcement.v1",
        "scope": enforcement.get("scope") or "runtime_circuit_breaker",
        "posture": posture,
        "requested": requested,
        "recommended_action": recommended_action,
        "effective_action": recommended_action,
        "applied": False,
    })

    if posture == "observe" and requested:
        recommended_sub_action = decision.get("sub_action")
        projected = {
            **decision,
            "action": "proceed",
            "sub_action": "guide",
            "critical": False,
            "advisory": True,
            "recommended_action": recommended_action,
            "recommended_sub_action": recommended_sub_action,
            "reason": (
                "Observation only; no lifecycle hold was applied. "
                + str(decision.get("reason") or "Policy recommended a pause.")
            ),
            "guidance": (
                "Inspect the policy recommendation if useful; continuing does "
                "not mean the instrument certified safety. "
                + str(decision.get("guidance") or "")
            ).rstrip(),
        }
        result["decision"] = projected
        enforcement.update({
            "mode": "observation_only",
            "basis": "posture_observe",
            "policy_basis": enforcement.get("basis"),
            "effective_action": "proceed",
            "actor": None,
            "effect": None,
            "actuation_id": None,
            "applied_at": None,
            "note": (
                "Policy recommended a pause, but this deployment keeps inferred "
                "policy observational. No lifecycle state or write gate changed."
            ),
        })
        logger.info(
            "Policy pause left observational (sub_action=%s)",
            recommended_sub_action,
        )
        result["enforcement"] = enforcement
        _rewrap_behavioral_verdict(result, projected)
        return False

    if posture == "enforce" and recommended_action == "reject":
        # The public operational action contract is binary. Preserve the raw
        # reject recommendation in policy_evaluation, but route it through the
        # same pause actuator as every other hard-stop recommendation.
        decision = {
            **decision,
            "action": "pause",
            "sub_action": decision.get("sub_action") or "reject",
            "recommended_action": "reject",
        }

    result["decision"] = decision
    enforcement["effective_action"] = decision.get("action", recommended_action)
    enforcement.setdefault(
        "mode", "circuit_breaker_candidate" if requested else "advisory"
    )
    enforcement.setdefault(
        "basis", "policy_request" if requested else "advisory_policy"
    )
    enforcement.setdefault("actor", None)
    enforcement.setdefault("effect", None)
    enforcement.setdefault("actuation_id", None)
    enforcement.setdefault("applied_at", None)
    enforcement.setdefault(
        "note",
        (
            "Policy requested compatibility enforcement at the authenticated "
            "runtime boundary."
            if requested
            else "No enforcement requested by policy."
        ),
    )
    result["enforcement"] = enforcement
    _rewrap_behavioral_verdict(result, decision)
    return posture == "enforce" and requested


def mark_circuit_breaker_enforcement_applied(
    result: Dict[str, Any],
    *,
    actor: str,
    effect: str,
    actuation_id: str | None = None,
    applied_at: str | None = None,
) -> str:
    """Mark that the runtime actuator applied a policy-requested pause.

    ``monitor_result`` records policy evaluation and an unapplied enforcement
    candidate. The authenticated update boundary is where that candidate becomes
    an actual circuit breaker by mutating agent metadata. Keep the mutation
    explicit so measurement, policy, and actuator state remain inspectable.
    """
    prior = result.get("enforcement")
    prior = dict(prior) if isinstance(prior, dict) else {}
    resolved_actuation_id = actuation_id or str(uuid4())
    resolved_applied_at = applied_at or datetime.now(timezone.utc).isoformat()
    result["enforcement"] = {
        **prior,
        "schema": prior.get("schema") or "governance.enforcement.v1",
        "scope": prior.get("scope") or "runtime_circuit_breaker",
        "requested": True,
        "applied": True,
        "mode": "circuit_breaker",
        "actor": actor,
        "effect": effect,
        "actuation_id": resolved_actuation_id,
        "applied_at": resolved_applied_at,
        "note": "Circuit breaker applied at the runtime boundary after policy evaluation.",
    }
    result["paused"] = True
    result["circuit_breaker_triggered"] = True
    return resolved_actuation_id


def get_circuit_breaker_telemetry() -> Dict[str, Any]:
    """Return governance circuit breaker telemetry snapshot."""
    now = datetime.now(timezone.utc)
    trips = list(_governance_pause_timestamps)
    trips_1h = sum(1 for t in trips if (now - t).total_seconds() <= 3600)
    trips_24h = sum(1 for t in trips if (now - t).total_seconds() <= 86400)
    last_trip = trips[-1].isoformat() if trips else None
    return {
        "trips_1h": trips_1h,
        "trips_24h": trips_24h,
        "last_trip": last_trip,
    }


def _within_recovery_grace(meta, now: datetime) -> bool:
    recovery_attempt_at = getattr(meta, "recovery_attempt_at", None)
    if not recovery_attempt_at:
        return False
    try:
        recovery_time = to_utc(recovery_attempt_at)
        return (to_utc(now) - recovery_time).total_seconds() < 120.0
    except (ValueError, TypeError):
        return False


def _recent_rapid_timestamps(values: list[str], now: datetime) -> list[str]:
    recent = []
    for value in values:
        try:
            if (to_utc(now) - to_utc(value)).total_seconds() <= 30.0:
                recent.append(value)
        except (ValueError, TypeError):
            continue
    return recent


def _skip_rapid_rules(meta, server_start_time: datetime) -> bool:
    grace_period = timedelta(minutes=5)
    if datetime.now() - server_start_time < grace_period:
        return True
    try:
        raw_created = meta.created_at
        agent_created = datetime.fromisoformat(
            raw_created.replace("Z", "+00:00") if "Z" in raw_created else raw_created
        )
        agent_age = (
            datetime.now(agent_created.tzinfo) - agent_created
            if agent_created.tzinfo
            else datetime.now() - agent_created.replace(tzinfo=None)
        )
        return agent_age < grace_period
    except (ValueError, TypeError, AttributeError):
        return False


def detect_loop_pattern(agent_id: str) -> tuple[bool, str]:
    """Detect update-loop patterns through the ordered pure rule engine."""
    from src.agent_process_mgmt import SERVER_START_TIME

    if agent_id not in agent_metadata:
        return False, ""

    meta = agent_metadata[agent_id]
    if meta.loop_cooldown_until:
        cooldown_until = to_utc(meta.loop_cooldown_until)
        now_utc = datetime.now(timezone.utc)
        if now_utc < cooldown_until:
            remaining = (cooldown_until - now_utc).total_seconds()
            return True, f"Loop cooldown active. Wait {remaining:.1f}s before retrying."

    if len(meta.recent_update_timestamps) < 3:
        return False, ""

    now = datetime.now(timezone.utc)
    timestamps = meta.recent_update_timestamps[-10:]
    decisions = meta.recent_decisions[-10:]
    tags = {tag.lower() for tag in (getattr(meta, "tags", None) or [])}
    is_autonomous = bool({"autonomous", "embodied"} & tags)
    if is_autonomous:
        logger.debug(
            "Agent '%s' is autonomous — skipping decision-based loop patterns (4-6)",
            agent_id[:8],
        )

    reason = evaluate_loop_rules(
        LoopWindow(
            timestamps=timestamps,
            decisions=decisions,
            rapid_timestamps=_recent_rapid_timestamps(timestamps, now),
            now=now,
            skip_rapid=_skip_rapid_rules(meta, SERVER_START_TIME),
            in_recovery_grace=_within_recovery_grace(meta, now),
            is_autonomous=is_autonomous,
        )
    )
    return (True, reason) if reason else (False, "")


def process_update_authenticated(
    agent_id: str,
    api_key: str,
    agent_state: dict,
    auto_save: bool = True
) -> dict:
    """
    Process governance update with authentication enforcement (synchronous version).

    This is the SECURE entry point for processing updates.

    Raises:
        PermissionError: If authentication fails
        ValueError: If agent_id is invalid
    """
    from src.agent_lifecycle import get_or_create_monitor

    is_valid, error_msg = verify_agent_ownership(agent_id, api_key)
    if not is_valid:
        raise PermissionError(f"Authentication failed: {error_msg}")

    posture = policy_actuation_posture()
    monitor = get_or_create_monitor(agent_id)
    result = monitor.process_update(agent_state)
    apply_policy_actuation_posture(result, posture=posture)

    if auto_save:
        # Count this check-in under the current EISV instrument before the
        # save, so the count persists with the state it describes.
        eisv_instrument.advance(monitor)
        save_monitor_state(agent_id, monitor)

        meta = agent_metadata[agent_id]
        now = datetime.now(timezone.utc).isoformat()
        meta.last_update = now
        meta.total_updates += 1

        decision_action = result.get('decision', {}).get('action', 'unknown')
        meta.add_recent_update(now, decision_action)

    return result


# Alias for cleaner naming (backward compatible)
update_agent_auth = process_update_authenticated


@dataclass(frozen=True)
class _UpdateAdmission:
    """Internal handoff from admission to assessment, never a wire credential."""

    agent_id: str
    posture: str


async def process_update_authenticated_async(
    agent_id: str,
    api_key: str,
    agent_state: dict,
    auto_save: bool = True,
    confidence: Optional[float] = None,
    task_type: str = "mixed",
    session_bound: bool = False,
    *,
    before_assessment: Optional[Callable[[], Awaitable[None]]] = None,
) -> dict:
    """
    Process governance update with authentication enforcement (async version).

    This is the SECURE async entry point for processing updates.

    Raises:
        PermissionError: If authentication fails
        ValueError: If agent_id is invalid
    """
    admission = await validate_update_admission_async(
        agent_id, api_key, session_bound=session_bound
    )
    # This Python-only seam cannot skip admission. The workflow uses it to
    # commit a neutral checkpoint before any monitor is created or advanced;
    # replay/refusal exceptions stop here without repeating assessment.
    if before_assessment is not None:
        await before_assessment()
    return await execute_admitted_update_async(
        admission,
        agent_state,
        auto_save=auto_save,
        confidence=confidence,
        task_type=task_type,
    )


async def validate_update_admission_async(
    agent_id: str,
    api_key: str,
    session_bound: bool = False,
) -> _UpdateAdmission:
    """Run the existing authenticated gates without creating a monitor.

    The caller retains its existing agent-lock responsibility across admission
    and execution. This is not a pure preflight: a detected loop still records
    its cooldown and incident before refusing. Lifecycle checks here retain
    their legacy cache semantics; durable checkpoint acceptance owns its
    additional transaction-local lifecycle gate.
    """

    loop = asyncio.get_running_loop()
    _t0 = time.perf_counter()
    is_valid, error_msg = await loop.run_in_executor(
        None, verify_agent_ownership, agent_id, api_key, session_bound
    )
    _perf_record_ms("ode.auth_ms", (time.perf_counter() - _t0) * 1000.0)
    if not is_valid:
        raise PermissionError(f"Authentication failed: {error_msg}")

    # Validate deployment authority before any monitor, loop, or prediction
    # state can be mutated by this check-in.
    posture = policy_actuation_posture()

    # Sticky-archive gate for in-process callers. The MCP-tool path
    # (handle_process_agent_update → phases.py) has its own auto-resume /
    # refusal logic before it reaches this function, but in-process callers
    # (a plugin-hosted resident, for example) reach us directly and would otherwise
    # silently resurrect archived identities. Refuse here so the gate is
    # uniform across all paths.
    meta = agent_metadata.get(agent_id)
    if meta is not None and getattr(meta, "status", None) == "archived":
        raise AgentArchivedError(
            f"Agent '{agent_id}' is archived and cannot be updated. "
            f"Reclaim it with start_session(resume=true) from the same live "
            f"process, or start a new identity with start_session(force_new=true)."
        )

    # Check for loop pattern BEFORE processing
    _t_loop = time.perf_counter()
    is_loop, loop_reason = await loop.run_in_executor(None, detect_loop_pattern, agent_id)
    _perf_record_ms("ode.loop_detect_ms", (time.perf_counter() - _t_loop) * 1000.0)
    if is_loop and posture == "observe":
        # Under observe a loop pattern is advice, not a refusal: record the
        # incident (telemetry, and what enrich_warnings returns to the agent)
        # and let the check-in through. No cooldown is set.
        meta = agent_metadata[agent_id]
        if "Loop cooldown active" in loop_reason:
            # A cooldown left over from enforce has no force under observe;
            # clear it so the response does not tell the agent to wait.
            meta.loop_cooldown_until = None
        else:
            if not hasattr(meta, 'loop_incidents') or meta.loop_incidents is None:
                meta.loop_incidents = []
            meta.loop_incidents.append({
                'detected_at': datetime.now(timezone.utc).isoformat(),
                'reason': loop_reason,
                'cooldown_seconds': 0,
                'advisory': True,
                'timestamp_history': meta.recent_update_timestamps.copy() if meta.recent_update_timestamps else [],
            })
            if len(meta.loop_incidents) > 20:
                meta.loop_incidents = meta.loop_incidents[-20:]
            logger.info(
                "Loop pattern for agent '%s' recorded as advice (observe): %s",
                agent_id, loop_reason,
            )
        is_loop = False

    if is_loop:
        meta = agent_metadata[agent_id]

        if "Loop cooldown active" in loop_reason:
            match = re.search(r'Wait ([\d.]+)s', loop_reason)
            if match:
                remaining = float(match.group(1))
                raise LoopDetectedError(
                    f"Self-monitoring loop detected: {loop_reason}. "
                    f"Cooldown expires in {remaining:.1f} seconds."
                )
            else:
                raise LoopDetectedError(f"Self-monitoring loop detected: {loop_reason}")

        # Set cooldown period (pattern-specific)
        if "Rapid-fire updates detected" in loop_reason:
            cooldown_seconds = 5
        elif "Rapid update pattern" in loop_reason or "Recursive reject pattern" in loop_reason:
            cooldown_seconds = 15
        else:
            cooldown_seconds = 30

        cooldown_until = datetime.now(timezone.utc) + timedelta(seconds=cooldown_seconds)
        meta.loop_cooldown_until = cooldown_until.isoformat()

        if not hasattr(meta, 'loop_incidents') or meta.loop_incidents is None:
            meta.loop_incidents = []

        incident = {
            'detected_at': datetime.now(timezone.utc).isoformat(),
            'reason': loop_reason,
            'cooldown_seconds': cooldown_seconds,
            'timestamp_history': meta.recent_update_timestamps.copy() if meta.recent_update_timestamps else []
        }
        meta.loop_incidents.append(incident)

        if len(meta.loop_incidents) > 20:
            meta.loop_incidents = meta.loop_incidents[-20:]

        if not meta.loop_detected_at:
            meta.loop_detected_at = datetime.now(timezone.utc).isoformat()
            meta.add_lifecycle_event("loop_detected", loop_reason)
            logger.warning(f"⚠️  Loop detected for agent '{agent_id}': {loop_reason} (cooldown: {cooldown_seconds}s)")
        else:
            incident_count = len(meta.loop_incidents)
            logger.warning(f"⚠️  Loop incident #{incident_count} for agent '{agent_id}': {loop_reason} (cooldown: {cooldown_seconds}s)")

        cooldown_time_str = cooldown_until.strftime('%Y-%m-%d %H:%M:%S UTC')

        recovery_tools = []
        if cooldown_seconds <= 5:
            recovery_tools.append("self_recovery(action='quick') (if state is safe)")
        else:
            recovery_tools.append("self_recovery(action='quick') (if state is safe)")
            recovery_tools.append("dialectic(action='request') (for peer assistance)")

        recovery_guidance = (
            f"\n\n🔧 Recovery Options:\n"
            f"- Wait {cooldown_seconds}s for cooldown to expire (automatic)\n"
            f"- Use {recovery_tools[0]} to resume immediately if your state is safe\n"
        )
        if len(recovery_tools) > 1:
            recovery_guidance += f"- Use {recovery_tools[1]} to get peer assistance\n"
        recovery_guidance += (
            "\n💡 self_recovery(action='check') lists your options."
        )

        raise LoopDetectedError(
            f"Self-monitoring loop detected: {loop_reason}. "
            f"Under the enforce posture check-ins are refused for {cooldown_seconds} seconds. "
            f"Cooldown until: {cooldown_time_str} ({cooldown_seconds}s remaining)"
            + recovery_guidance
        )

    return _UpdateAdmission(agent_id=agent_id, posture=posture)


def _auto_dialectic_recovery_enabled() -> bool:
    """Auto-start a dialectic recovery session when a durable pause is applied."""
    return os.getenv("UNITARES_AUTO_DIALECTIC_RECOVERY", "1").strip().lower() not in ("0", "false", "no")


def _prepare_atomic_auto_save_tx_effects(
    agent_id: str,
    result: dict,
    policy_actuation_authorized: bool,
) -> dict[str, Any]:
    """Build durable pause + update-count payloads without mutating live metadata.

    Passed into ``commit_checkpoint_assessment`` so durable pause actuation
    (under ``enforce``) and ``total_updates`` commit atomically inside the same
    PostgreSQL transaction as ``core.agent_state`` and delivery ``'completed'``.
    """
    decision_action = result.get("decision", {}).get("action", "unknown")
    now = datetime.now(timezone.utc).isoformat()
    meta = agent_metadata.get(agent_id)
    if meta is not None:
        max_recent = int(getattr(meta, "MAX_RECENT_UPDATES", 50) or 50)
        recent_ts = (list(getattr(meta, "recent_update_timestamps", []) or []) + [now])[-max_recent:]
        recent_dec = (list(getattr(meta, "recent_decisions", []) or []) + [decision_action])[-max_recent:]
    else:
        recent_ts = [now]
        recent_dec = [decision_action]

    tx_effects: dict[str, Any] = {
        "now": now,
        "decision_action": decision_action,
        "update_count_effect": {
            "agent_id": agent_id,
            "extra_metadata": {
                "recent_update_timestamps": recent_ts,
                "recent_decisions": recent_dec,
            },
        },
        "pause_effect": None,
        "actuation_id": None,
    }
    if policy_actuation_authorized and decision_action == "pause" and meta is not None:
        decision_reason = result.get("decision", {}).get("reason", "Circuit breaker triggered")
        actuation_id = str(uuid4())
        tx_effects["actuation_id"] = actuation_id
        tx_effects["pause_effect"] = {
            "agent_id": agent_id,
            "pause_token": now,
            "lifecycle_event": {
                "event": "paused",
                "timestamp": now,
                "reason": decision_reason,
                "actuation_id": actuation_id,
            },
        }
    return tx_effects


async def _apply_auto_save_effects(
    *,
    agent_id: str,
    monitor: Any,
    result: dict,
    policy_actuation_authorized: bool,
    loop: asyncio.AbstractEventLoop,
    recovery_reclaim: bool = False,
    advance_instrument: bool = True,
    precommitted_effects: Optional[dict[str, Any]] = None,
    prepared_tx_effects: Optional[dict[str, Any]] = None,
) -> None:
    """Persist metadata accounting, circuit-breaker actuation, and monitor snapshot."""
    decision_action = (
        (prepared_tx_effects or {}).get("decision_action")
        or result.get('decision', {}).get('action', 'unknown')
    )
    now = (prepared_tx_effects or {}).get("now") or datetime.now(timezone.utc).isoformat()

    meta = agent_metadata.get(agent_id)
    if meta is not None:
        meta.last_update = now
        meta.add_recent_update(now, decision_action)

    # Atomically increment total_updates in PostgreSQL (reuse precommitted value
    # if commit_checkpoint_assessment already committed it in the same tx).
    pre_total = (precommitted_effects or {}).get("total_updates")
    if isinstance(pre_total, int) and not isinstance(pre_total, bool):
        if meta is not None:
            meta.total_updates = pre_total
    else:
        _t_persist = time.perf_counter()
        try:
            from src import agent_storage
            db = agent_storage.get_db()
            new_count = await db.increment_update_count(agent_id, extra_metadata={
                "recent_update_timestamps": meta.recent_update_timestamps if meta else [now],
                "recent_decisions": meta.recent_decisions if meta else [decision_action],
            })
            _perf_record_ms("ode.persist_ms", (time.perf_counter() - _t_persist) * 1000.0)
            if meta is not None:
                meta.total_updates = new_count
        except Exception as e:
            # Record the failed-persist sample under a distinct key so the
            # success-path series (`ode.persist_ms`) reflects only successful
            # writes, while operators can still tell "failure" from "never
            # fired" in perf_monitor snapshots.
            _perf_record_ms("ode.persist_failed_ms", (time.perf_counter() - _t_persist) * 1000.0)
            logger.warning(f"Failed to increment update count for {agent_id[:8]}...: {e}")
            if meta is not None:
                meta.total_updates += 1

    # Enforce pause decisions (circuit breaker)
    if (
        policy_actuation_authorized
        and decision_action == 'pause'
        and meta is not None
    ):
        decision_reason = result.get('decision', {}).get('reason', 'Circuit breaker triggered')
        actuation_id = (prepared_tx_effects or {}).get("actuation_id") or str(uuid4())
        pause_event = (
            ((prepared_tx_effects or {}).get("pause_effect") or {}).get("lifecycle_event")
            or {
                "event": "paused",
                "timestamp": now,
                "reason": decision_reason,
                "actuation_id": actuation_id,
            }
        )
        durable_pause_applied = False
        reused_pause_generation = False
        cache_pause_token = now
        pause_persistence_error = None
        try:
            pre_pause = (precommitted_effects or {}).get("pause_result")
            if isinstance(pre_pause, dict):
                pause_result = pre_pause
            else:
                from src import agent_storage
                pause_result = await agent_storage.pause_agent_with_token(
                    agent_id,
                    pause_token=now,
                    lifecycle_event=pause_event,
                )
            durable_pause_applied = bool(pause_result.get("applied"))
            if not durable_pause_applied:
                pause_persistence_error = (
                    pause_result.get("reason") or "pause_write_refused"
                )
                existing_token = pause_result.get("current_pause_token")
                if (
                    pause_persistence_error
                    == "already_paused_different_generation"
                    and isinstance(existing_token, str)
                    and existing_token.strip()
                ):
                    durable_pause_applied = True
                    reused_pause_generation = True
                    cache_pause_token = existing_token
                    pause_persistence_error = None
        except Exception as e:
            pause_persistence_error = type(e).__name__
            logger.warning(
                "pause_agent_with_token failed for %s...: %s",
                agent_id[:8],
                e,
            )

        meta_state = getattr(meta, "__dict__", {})
        ttl_refusal = meta_state.get("_pause_ttl_recovery_refusal")
        if (
            not isinstance(ttl_refusal, dict)
            or ttl_refusal.get("pause_token") != cache_pause_token
        ):
            meta_state.pop("_pause_ttl_recovery_refusal", None)
        meta.status = "paused"
        meta.paused_at = cache_pause_token
        actuation_id = mark_circuit_breaker_enforcement_applied(
            result,
            actor="agent_loop_detection",
            effect=(
                CIRCUIT_BREAKER_REUSED_DURABLE_EFFECT
                if reused_pause_generation
                else CIRCUIT_BREAKER_DURABLE_EFFECT
                if durable_pause_applied
                else CIRCUIT_BREAKER_IN_MEMORY_EFFECT
            ),
            actuation_id=actuation_id,
            applied_at=now,
        )
        result["enforcement"]["durable"] = durable_pause_applied
        if reused_pause_generation:
            result["enforcement"]["reused_pause_generation"] = True
        if pause_persistence_error:
            result["enforcement"]["persistence_error"] = (
                pause_persistence_error
            )
        if isinstance(result.get("eisv_telemetry"), dict):
            result["eisv_telemetry"]["enforcement"] = dict(result["enforcement"])
        if not reused_pause_generation:
            meta.add_lifecycle_event(
                "paused",
                decision_reason,
                actuation_id=actuation_id,
            )
        logger.warning(f"⚠️  Circuit breaker triggered for agent '{agent_id}': {decision_reason}")

        # Telemetry: record governance pause timestamp
        _governance_pause_timestamps.append(datetime.now(timezone.utc))

        if not recovery_reclaim:
            # Broadcast circuit_breaker_trip event
            try:
                from src.broadcaster import broadcaster_instance
                task = loop.create_task(broadcaster_instance.broadcast_event(
                    "circuit_breaker_trip",
                    agent_id=agent_id,
                    payload={
                        "reason": decision_reason,
                        "actuation_id": actuation_id,
                    },
                ))
                _background_tasks.add(task)
                task.add_done_callback(_background_tasks.discard)
            except Exception as e:
                logger.debug(f"Could not broadcast circuit_breaker_trip: {e}")

            try:
                auto_recovery = _auto_dialectic_recovery_enabled()
                if auto_recovery and durable_pause_applied:
                    # Run in an isolated ContextVar context so background recovery
                    # never borrows or replays the paused agent's request binding
                    # or BEAM identity attestation proof.
                    coro = _auto_initiate_dialectic_recovery(
                        agent_id,
                        decision_reason,
                        expected_pause_token=cache_pause_token,
                    )
                    try:
                        task = contextvars.Context().run(loop.create_task, coro)
                    except Exception:
                        coro.close()
                        raise
                    _background_tasks.add(task)
                    task.add_done_callback(_background_tasks.discard)
                    result["auto_recovery_initiated"] = True
                    result["auto_recovery_note"] = (
                        "Dialectic recovery scheduled "
                        "(in-process server trigger, no agent credential used)"
                    )
                elif auto_recovery:
                    result["auto_recovery_initiated"] = False
                    result["auto_recovery_note"] = (
                        "Dialectic recovery not started because the pause "
                        "generation was not committed durably."
                    )
            except Exception as e:
                logger.warning(f"Could not auto-initiate dialectic recovery: {e}")

    # Clear cooldown if it has passed
    if meta is not None and meta.loop_cooldown_until:
        cooldown_until = to_utc(meta.loop_cooldown_until)
        if datetime.now(timezone.utc) >= cooldown_until:
            meta.loop_cooldown_until = None

    if advance_instrument:
        eisv_instrument.advance(monitor)
    await save_monitor_state_async(agent_id, monitor)


async def execute_admitted_update_async(
    admission: _UpdateAdmission,
    agent_state: dict,
    auto_save: bool = True,
    confidence: Optional[float] = None,
    task_type: str = "mixed",
) -> dict:
    """Execute assessment and existing effects after internal admission.

    Admission is an in-process typed handoff, not JSON supplied by a caller.
    The captured posture is used for the entire update, including after the
    optional checkpoint commit await.
    """
    if not isinstance(admission, _UpdateAdmission):
        raise TypeError("assessment requires an internal update admission")
    from src.eisv.adapter import EisvRequest, assess_eisv

    agent_id = admission.agent_id
    posture = admission.posture
    loop = asyncio.get_running_loop()
    staged_slot = agent_state.get("_staged_publish_slot") if isinstance(agent_state, dict) else None

    # Construct this handoff after the optional acceptance callback has added
    # checkpoint provenance. Preserve the original call-local state mapping.
    assessment = await assess_eisv(
        EisvRequest(agent_id=agent_id, agent_state=agent_state, confidence=confidence)
    )
    result = assessment.result
    monitor = assessment.monitor

    policy_actuation_authorized = apply_policy_actuation_posture(
        result, posture=posture
    )

    if auto_save:
        if isinstance(staged_slot, dict) and staged_slot.get("staged_monitor") is not None:
            # Prepare durable pause + update-count payloads so atomic checkpoint
            # commit persists them inside the SAME transaction as core.agent_state
            # and delivery completion, while deferring in-memory metadata mutation
            # and disk snapshot save until commit succeeds.
            prepared_tx_effects = _prepare_atomic_auto_save_tx_effects(
                agent_id, result, policy_actuation_authorized,
            )
            staged_slot["tx_effects"] = prepared_tx_effects

            async def _commit_auto_save(
                *,
                recovery_reclaim: bool = False,
                advance_instrument: bool = True,
                precommitted_effects: Optional[dict[str, Any]] = None,
            ) -> None:
                await _apply_auto_save_effects(
                    agent_id=agent_id,
                    monitor=monitor,
                    result=result,
                    policy_actuation_authorized=policy_actuation_authorized,
                    loop=loop,
                    recovery_reclaim=recovery_reclaim,
                    advance_instrument=advance_instrument,
                    precommitted_effects=precommitted_effects,
                    prepared_tx_effects=prepared_tx_effects,
                )

            staged_slot["commit_auto_save"] = _commit_auto_save
        else:
            await _apply_auto_save_effects(
                agent_id=agent_id,
                monitor=monitor,
                result=result,
                policy_actuation_authorized=policy_actuation_authorized,
                loop=loop,
            )

    return result


def _parse_auto_recovery_response(result: Any) -> Dict[str, Any]:
    """Extract the JSON envelope from a dialectic handler TextContent response."""
    if not isinstance(result, list) or not result:
        return {}
    try:
        text = result[0].text if hasattr(result[0], "text") else ""
        parsed = json.loads(text) if text else {}
        return parsed if isinstance(parsed, dict) else {}
    except (json.JSONDecodeError, AttributeError, KeyError, TypeError):
        return {}


async def _auto_initiate_dialectic_recovery(
    agent_id: str,
    reason: str,
    *,
    expected_pause_token: Optional[str] = None,
) -> None:
    """
    SELF-GOVERNANCE: Auto-initiate dialectic recovery for paused agents.

    Authorizes through an in-process ``AutomatedTrigger("circuit_breaker")``
    instead of reading a plaintext ``meta.api_key`` or borrowing the paused
    agent's request ContextVars. Tries peer review first (opening in THESIS
    phase without forging a thesis); if no peers are available, runs
    LLM-assisted dialectic with a server-authored (``system``) recovery thesis.
    """
    await asyncio.sleep(2)

    # Defense in depth for direct callers: execute the recovery body in a fresh
    # ContextVar context so no ambient caller session/proof variables can leak.
    async def _run_isolated() -> None:
        try:
            from src.mcp_handlers.dialectic.beam_resolve_client import (
                dialectic_identity_enforced,
            )
            from src.mcp_handlers.dialectic.handlers import (
                AutomatedTrigger,
                handle_request_dialectic_review,
            )
            from src.mcp_handlers.dialectic.reviewer import select_reviewer

            if dialectic_identity_enforced():
                logger.warning(
                    "Auto-recovery refused for '%s': BEAM dialectic identity "
                    "binding is enforced and server-initiated recovery does "
                    "not forge agent identity proofs",
                    agent_id,
                )
                return

            logger.info(f"Auto-initiating dialectic recovery for paused agent '{agent_id}'")

            # Wave 2 audit: force=True dropped per PR #350 precedent. Reviewer
            # selection scans the in-memory fleet; cache is fresh enough.
            await load_metadata_async()
            reviewer = await select_reviewer(
                paused_agent_id=agent_id,
                metadata=agent_metadata,
            )

            common_args: Dict[str, Any] = {
                "agent_id": agent_id,
                "reason": f"Auto-recovery: {reason}",
                "session_type": "recovery",
                "trigger_source": AutomatedTrigger("circuit_breaker"),
            }
            if expected_pause_token:
                common_args["_expected_pause_token"] = expected_pause_token

            if reviewer:
                logger.info(f"Peer reviewer '{reviewer[:8]}...' found for '{agent_id}', using peer dialectic")
                result = await handle_request_dialectic_review({
                    **common_args,
                    "reviewer_mode": "auto",
                })
                content = _parse_auto_recovery_response(result)
                if content.get("skipped") is True:
                    logger.info(
                        "Peer auto-recovery skipped for '%s' (%s)",
                        agent_id,
                        content.get("skip_reason") or content.get("reason") or "skipped",
                    )
                elif content.get("success") is False:
                    logger.warning(
                        "Peer auto-recovery refused/failed for '%s' (error_code=%s): %s",
                        agent_id,
                        content.get("error_code") or "unknown",
                        content.get("error") or "no error detail",
                    )
                else:
                    logger.info(
                        "Peer dialectic opened for '%s' (session_id=%s)",
                        agent_id,
                        content.get("session_id") or "unknown",
                    )
                return

            logger.info(f"No peer reviewers available for '{agent_id}', using LLM-assisted dialectic")

            proposed_conditions = []
            monitor = monitors.get(agent_id)
            if monitor and hasattr(monitor, 'state'):
                state = monitor.state
                if hasattr(state, 'S') and state.S > 1.0:
                    proposed_conditions.append("Reduce task complexity")
                if hasattr(state, 'V') and abs(state.V) > 0.5:
                    proposed_conditions.append("Rebalance energy-integrity ratio")
            if not proposed_conditions:
                proposed_conditions = ["Review and adjust approach", "Reduce scope if needed"]

            result = await handle_request_dialectic_review({
                **common_args,
                "reviewer_mode": "llm",
                "root_cause": reason,
                "proposed_conditions": proposed_conditions,
                "reasoning": (
                    "Circuit breaker triggered. Server-initiated automatic recovery "
                    "requested LLM-assisted dialectic (authored by system, not paused agent)."
                ),
            })

            content = _parse_auto_recovery_response(result)
            if content:
                if content.get("skipped") is True:
                    logger.info(
                        "LLM auto-recovery skipped for '%s' (%s)",
                        agent_id,
                        content.get("skip_reason") or content.get("reason") or "skipped",
                    )
                    return
                recommendation = str(content.get("recommendation") or "").upper()
                if content.get("success") is False and not recommendation:
                    logger.warning(
                        "LLM auto-recovery refused/failed for '%s' (error_code=%s): %s",
                        agent_id,
                        content.get("error_code") or "unknown",
                        content.get("error") or "no error detail",
                    )
                    return

                if recommendation == "RESUME":
                    # The dialectic handler owns the durable resolution effect,
                    # including exact-pause-token resume. A recommendation is
                    # never separate authority to mutate the cache: the effect
                    # may be pending, refused, or a superseded-generation no-op.
                    effect_completed = (
                        content.get("resolved") is True
                        and content.get("resolution_effect_state") == "applied"
                        and not content.get("effect_pending")
                        and not content.get("awaiting_facilitation")
                    )
                    if effect_completed:
                        logger.info(
                            "Agent '%s' dialectic completed authoritative "
                            "RESUME handling",
                            agent_id,
                        )
                    else:
                        logger.warning(
                            "Agent '%s' received a RESUME recommendation, but "
                            "the dialectic effect is not authoritatively complete; "
                            "leaving runtime state unchanged",
                            agent_id,
                        )
                elif recommendation == "COOLDOWN":
                    logger.info(f"Agent '{agent_id}' in cooldown after LLM dialectic — stuck-detector will handle later")
                else:
                    logger.warning(f"Agent '{agent_id}' needs human attention — LLM dialectic: {recommendation}")

        except Exception as e:
            logger.error(f"Failed to auto-initiate dialectic recovery for '{agent_id}': {e}")
            # Safety net: if all dialectic paths failed (no peers, LLM down, DB error),
            # check whether the agent's state is safe enough to auto-resume rather than
            # leaving it paused indefinitely. This prevents single-agent deployments
            # from getting permanently stuck when Ollama is unavailable.
            await _safety_net_resume(
                agent_id,
                reason=str(e),
                expected_pause_token=expected_pause_token,
            )

    coro = _run_isolated()
    try:
        task = contextvars.Context().run(
            asyncio.get_running_loop().create_task, coro
        )
    except Exception:
        coro.close()
        raise
    await task


async def _safety_net_resume(
    agent_id: str,
    reason: str,
    *,
    expected_pause_token: Optional[str] = None,
) -> None:
    """Auto-resume a paused agent if its EISV state is safe, as a last resort.

    Thresholds mirror the fallback recovery path: risk < 0.60 and no active
    void. Legacy coherence remains diagnostic C(V) context and cannot authorize
    or deny recovery. If the agent isn't safe, it stays paused. The stuck-agent
    sweep does not lift pauses (its detection admits only active agents); the
    hold ends by expiry (pause_ttl), self_recovery, a dialectic review, or
    operator_resume_agent.
    """
    try:
        meta = agent_metadata.get(agent_id)
        if not meta or meta.status != "paused":
            return

        live_pause_token = getattr(meta, "paused_at", None)
        if (
            not isinstance(live_pause_token, str)
            or not live_pause_token.strip()
        ):
            logger.warning(
                "Agent '%s' has no durable pause token; safety-net resume refused",
                agent_id,
            )
            return

        if (
            isinstance(expected_pause_token, str)
            and expected_pause_token.strip()
            and live_pause_token != expected_pause_token.strip()
        ):
            logger.info(
                "Agent '%s' pause generation changed before safety-net resume; "
                "refusing stale task",
                agent_id,
            )
            return

        effective_pause_token = live_pause_token

        monitor = monitors.get(agent_id)
        if not monitor or not hasattr(monitor, 'state'):
            return

        coherence = getattr(monitor.state, 'coherence', None) or 0.0
        void_active = bool(getattr(monitor.state, 'void_active', False))
        metrics = monitor.get_metrics()
        # Unknown/non-resolved risk must never authorize this last-resort
        # auto-resume.  In particular, do not promote Φ trend telemetry, and do
        # not stand in a scalar for a reading that does not exist.
        risk_authority = read_risk_authority(metrics)
        risk = risk_authority.risk

        state_safe = risk_authority.is_unmeasured or (
            risk is not None and risk < 0.60
        )
        if state_safe and not void_active:
            resume_reason = (
                f"All dialectic paths failed ({reason}); state safe "
                f"(risk={render_risk(risk, places=2)}, void_active={void_active}, "
                f"coherence={coherence:.2f} diagnostic-only) — auto-resumed"
            )
            lifecycle_event = {
                "event": "safety_net_resumed",
                "timestamp": datetime.now().isoformat(),
                "reason": resume_reason,
            }
            try:
                from src import agent_storage

                resume = await agent_storage.resume_agent_if_pause_token(
                    agent_id,
                    expected_pause_token=effective_pause_token,
                    dialectic_condition_additions=[],
                    lifecycle_event=lifecycle_event,
                )
            except Exception as e:
                logger.warning(
                    "Durable safety-net resume failed for %s...; keeping "
                    "cache paused: %s",
                    agent_id[:8],
                    e,
                )
                return

            if not resume.get("applied"):
                logger.warning(
                    "Durable safety-net resume refused for %s... (%s); "
                    "keeping cache paused",
                    agent_id[:8],
                    resume.get("reason") or "unknown_reason",
                )
                return

            # Publish the committed transition only if this process still
            # holds the same pause generation. A newer local pause wins.
            if (
                getattr(meta, "status", None) == "paused"
                and getattr(meta, "paused_at", None) == effective_pause_token
            ):
                meta.status = "active"
                meta.paused_at = None
                meta.loop_cooldown_until = None
                meta.loop_detected_at = None
                meta.recent_update_timestamps = []
                meta.recent_decisions = []
                meta.add_lifecycle_event("safety_net_resumed", resume_reason)
                logger.info(
                    "Agent '%s' safety-net resumed "
                    "(risk=%s, void_active=%s, coherence=%.2f "
                    "diagnostic-only, dialectic failure: %s)",
                    agent_id,
                    render_risk(risk, places=2),
                    void_active,
                    coherence,
                    reason,
                )
            else:
                logger.warning(
                    "Safety-net resume committed for %s..., but the local pause "
                    "generation changed; leaving the newer cache state untouched",
                    agent_id[:8],
                )
        else:
            logger.warning(
                f"Agent '{agent_id}' NOT safe for safety-net resume "
                f"(risk={render_risk(risk, places=2)}, void_active={void_active}, "
                f"coherence={coherence:.2f} diagnostic-only) — stays paused"
            )
    except Exception as e:
        logger.error(f"Safety-net resume check failed for '{agent_id}': {e}")
