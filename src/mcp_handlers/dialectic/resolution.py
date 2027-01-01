"""
Dialectic Resolution Execution

Handles executing resolutions from dialectic sessions.
Applies conditions and resumes agents based on peer agreement.
"""

from typing import Dict, Any, Optional
from datetime import datetime, timezone
from types import SimpleNamespace

from src.agent_metadata_persistence import (
    mark_registry_change, publish_dialectic_release, publish_pause_release, track_registry_write,
)
from src.dialectic_protocol import DialecticSession, Resolution
from src.dialectic_reviewed_work import read_reviewed_work_authorship
from src.logging_utils import get_logger
from ..support.condition_parser import (
    apply_condition,
    apply_condition_to_metadata,
    parse_condition,
)
from src.mcp_handlers.shared import lazy_mcp_server as mcp_server
from src.outcomes import record_outcome
logger = get_logger(__name__)

async def agent_pause_is_live(agent_id: str) -> bool:
    """True when this agent is paused right now — i.e. a resolution would release it.

    The discriminator between the two things `reviewer_mode="self"` can mean.
    A self-reviewed session over a LIVE pause is self-certification: one identity
    holds both roles and its own approval returns it to active. A self-reviewed
    session on an ACTIVE agent releases nothing — `execute_resolution` below
    already declines with "Agent status is not 'paused'. No action taken." —
    and is the diagnostic reflection that #1585 deliberately keeps available.

    Reads exactly what `execute_resolution` reads: same freshness call, same
    cache, same field. A guard that consults a different source than the
    actuator it guards can disagree with it, and the disagreement is invisible
    from either side — it would either wave through a resume the executor then
    performs, or block one the executor would have declined anyway.

    Not stored on the session, deliberately. `trigger_source` looks like it
    would answer this and does not: it is inferred from substring matches on a
    free-text reason (`handlers.py`, "auto-recovery"/"loop"/"drift") and
    defaults to "manual", so a genuinely paused agent whose reason happens to
    read plainly is recorded the same as a reflection. Safety must not key on
    a string that a caller writes.
    """
    await mcp_server.load_metadata_async()
    meta = mcp_server.agent_metadata.get(agent_id)
    return bool(meta is not None and getattr(meta, "status", None) == "paused")


async def record_resolution_outcome(
    session: DialecticSession,
    resolution: Resolution,
    execution_result: Dict[str, Any],
) -> None:
    """Record a successfully persisted dialectic resolution outcome.

    The terminal session row is the effect owner.  Callers that still need to
    perform that write pass ``record_outcome=False`` to ``execute_resolution``
    and invoke this helper only after the write succeeds, so a CAS refusal or
    already-terminal answer cannot manufacture a successful outcome event.
    """
    applied_conditions = execution_result.get("applied_conditions") or []
    reconciliation_reason = None
    if execution_result.get("manually_reconciled"):
        reconciliation_reason = execution_result.get(
            "reconciliation_reason"
        ) or execution_result.get("reason")
    try:
        applied_count = sum(
            1
            for condition in applied_conditions
            if isinstance(condition, dict) and condition.get("status") == "applied"
        )
        await record_outcome({
            # In-process emitter, computed server-side from session protocol
            # state -- vouched so its server-observed provenance is honoured,
            # up to what that provenance itself asserts.
            "_trusted_ingestion": True,
            "agent_id": session.paused_agent_id,
            "outcome_type": "dialectic_resolved",
            "is_bad": False,
            "outcome_score": 1.0,
            "decision_action": "proceed",
            # Dialectic resolution is computed server-side from session
            # protocol state (conditions applied, synthesis convergence),
            # not the agent's claim of resolution. Architect council
            # 2026-05-19 flagged dialectic as peer-mediated and not a clean
            # fit for the v1 enum; classify as server_observation pending v2.
            "verification_source": "server_observation",
            "detail": {
                "dialectic_session_id": session.session_id,
                "session_type": getattr(session, "session_type", None),
                "root_cause": resolution.root_cause,
                "conditions": resolution.conditions,
                "conditions_applied": applied_count,
                "conditions_total": len(applied_conditions),
                "synthesis_round": session.synthesis_round,
                "resolution_hash": resolution.hash(),
                "discovery_id": session.discovery_id,
                "status_changed": bool(execution_result.get("status_changed")),
                "no_op": bool(execution_result.get("no_op")),
                "manually_reconciled": bool(
                    execution_result.get("manually_reconciled")
                ),
                "reconciliation_reason": reconciliation_reason,
            },
        })
    except Exception as exc:
        logger.warning(
            "outcome_event emit on dialectic_resolved failed for session %s: %s",
            session.session_id,
            exc,
        )


async def execute_resolution(
    session: DialecticSession,
    resolution: Resolution,
    *,
    record_outcome: bool = True,
    expected_pause_token: Optional[str] = None,
    enforce_pause_token: bool = False,
) -> Dict[str, Any]:
    """
    Execute the resolution: resume agent with agreed conditions.
    
    This actually modifies agent state and applies conditions.
    
    Args:
        session: Dialectic session with resolution
        resolution: Resolution object with action and conditions
    
    Returns:
        Dict with execution results
    """
    agent_id = session.paused_agent_id
    
    # Wave 2 audit: force=True dropped per PR #350 precedent. In-memory
    # cache is kept current by process_agent_update / onboard / background
    # load paths; force-reload here triggered 3221 sequential per-agent
    # cache.set awaits (~16s) on every resolution call.
    await mcp_server.load_metadata_async()

    if agent_id not in mcp_server.agent_metadata and not enforce_pause_token:
        raise ValueError(f"Agent '{agent_id}' not found")

    meta = mcp_server.agent_metadata.get(agent_id)

    # Legacy callers execute against the live cache as before. Durable callers
    # use the PostgreSQL pause-token CAS below as authority; a cache status read
    # cannot safely decide whether a later pause generation may be resumed.
    if not enforce_pause_token and meta.status != "paused":
        return {
            "success": False,
            "warning": f"Agent status is '{meta.status}', not 'paused'. No action taken."
        }

    # ⛔THE authority check for paused→active, at the transition owner.
    #
    # `handle_submit_synthesis` refuses a self-reviewed resolution before it
    # gets here, and that early refusal is what produces coherent dialectic
    # state and a legible response. It cannot be the only check. Governed
    # review of this guard (dialectic session cfb3f0085a4d5c06, reviewer
    # chatgpt-codex_fb8d5918, 2026-08-26) named the gap: "A handler-only read
    # of current status also creates a time-of-check/time-of-use gap: an agent
    # observed active for reflection could become paused before
    # execute_resolution and then be resumed by its own verdict."
    #
    # This check is immediately before the mutation and reads the status this
    # function is about to act on, so that window does not exist here. The
    # ordering is deliberate: it sits AFTER the not-paused early return, so a
    # reflection session on an active agent still returns the same
    # "No action taken" it always did, and only an actual paused→active
    # transition can reach the refusal.
    if session.reviewer_agent_id and session.reviewer_agent_id == agent_id:
        logger.warning(
            "Refusing self-authorized resume for %s: reviewer == paused agent",
            agent_id,
        )
        return {
            "success": False,
            "refused": "self_review_not_authorizing",
            "warning": (
                "Reviewer and paused agent are the same identity; a self-review "
                "cannot authorize its own resume. No action taken."
            ),
        }

    reviewed_work_authorship = read_reviewed_work_authorship(
        getattr(session, "paused_agent_state", {}),
        expected_declared_by_agent_id=agent_id,
    )
    if reviewed_work_authorship.is_invalid:
        logger.warning("Refusing resume: reviewed-work authorship metadata is malformed")
        return {
            "success": False,
            "refused": "review_authorship_invalid",
            "warning": (
                "Reviewed-work authorship metadata is malformed, so independent "
                "review authority cannot be established. No action taken."
            ),
        }
    if reviewed_work_authorship.recuses(
        session.reviewer_agent_id, paused_agent_id=agent_id
    ):
        logger.warning(
            "Refusing resume: assigned reviewer authored the reviewed work"
        )
        return {
            "success": False,
            "refused": "reviewer_author_conflict",
            "warning": (
                "The assigned reviewer is a declared author of the reviewed work "
                "and cannot independently authorize this resume. No action taken."
            ),
        }
    
    # Apply conditions using condition parser
    original_conditions = list(
        getattr(meta, "dialectic_conditions", None) or []
    ) if meta is not None else []
    staged_meta = SimpleNamespace(dialectic_conditions=[])
    applied_conditions = []
    for condition in resolution.conditions:
        try:
            # Parse condition into structured format
            parsed = parse_condition(condition)

            # A durable effect stages changes off-cache until the authoritative
            # pause-generation transaction commits. Legacy callers retain the
            # existing direct cache mutation path.
            if enforce_pause_token:
                apply_result = apply_condition_to_metadata(
                    parsed, agent_id, staged_meta
                )
            else:
                apply_result = await apply_condition(
                    parsed, agent_id, mcp_server
                )
            
            applied_conditions.append(apply_result)
        except Exception as e:
            applied_conditions.append({
                "condition": condition,
                "status": "failed",
                "error": str(e)
            })
            logger.warning(f"Failed to apply condition '{condition}': {e}", exc_info=True)

    failed_conditions = [
        item for item in applied_conditions if item.get("status") == "failed"
    ]
    if failed_conditions:
        if meta is not None and not enforce_pause_token:
            meta.dialectic_conditions = original_conditions
        return {
            "success": False,
            "warning": "One or more resolution conditions could not be applied.",
            "applied_conditions": applied_conditions,
            "status_changed": False,
        }
    
    # Resume the agent (if paused - skip if discovery dispute)
    status_changed = False
    publish = True
    committed_without_baseline = False
    if enforce_pause_token:
        with track_registry_write(agent_id) as write:
            baseline = None
            if meta is None:
                # Keep the cold snapshot private until the exact-token write succeeds.
                from src.agent_metadata_persistence import load_agent_metadata_from_postgres

                try:
                    baseline = await load_agent_metadata_from_postgres(agent_id)
                except Exception as exc:
                    # The exact-token transaction remains authoritative on a miss.
                    logger.warning("Dialectic cache fill unavailable: %s", type(exc).__name__)
            resume_reason = f"Resumed via dialectic synthesis: {resolution.root_cause}"
            lifecycle_event = {
                "event": "resumed",
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "reason": resume_reason,
            }
            from src import agent_storage

            resume = await agent_storage.resume_agent_if_pause_token(
                agent_id,
                expected_pause_token=expected_pause_token or "",
                dialectic_condition_additions=list(staged_meta.dialectic_conditions),
                lifecycle_event=lifecycle_event,
            )
        if not resume.get("applied"):
            reason = resume.get("reason") or "pause_resume_cas_refused"
            if reason == "pause_generation_superseded":
                # The row lock and compare-and-set prove this exact generation
                # is already gone and this call wrote nothing. Consume it as a
                # no-op; never resume whichever generation is current now.
                return {
                    "success": True,
                    "no_op": True,
                    "superseded": True,
                    "reason": reason,
                    "resume_cas": resume,
                    "applied_conditions": [],
                    "status_changed": False,
                }
            return {
                "success": False,
                "refused": reason,
                "warning": (
                    "The authoritative agent state could not safely consume "
                    "the reviewed pause generation."
                ),
                "resume_cas": resume,
                "applied_conditions": [],
                "status_changed": False,
            }

        # A successful CAS still reports the durable release on a cold
        # lookup failure. A competing invalidation makes that status unknown.
        committed_without_baseline = meta is None and baseline is None and not write.read.generations
        publish = await write.can_publish(cold_fill=baseline)
        if publish:
            # The durable writer owns the bounded tail. Never merge it with
            # pre-commit conditions that may have been evicted by the cap.
            publish_dialectic_release(
                agent_id, meta, expected_pause_token or "", lifecycle_event,
                list(resume.get("dialectic_conditions") or []),
            )
        status_changed = True
    elif meta.status == "paused":
        original_pause = meta.paused_at
        resume_reason = f"Resumed via dialectic synthesis: {resolution.root_cause}"
        lifecycle_event = {
            "event": "resumed",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "reason": resume_reason,
        }
        from src import agent_storage

        # The legacy two-write path owns a single cache publication. Defer
        # both lower-level mirrors so they cannot invalidate their own guard.
        runtime_persisted = False
        try:
            with track_registry_write(agent_id) as write:
                runtime_persisted = await agent_storage.persist_runtime_state(
                    agent_id,
                    paused_at=None,
                    loop_detected_at=None,
                    loop_cooldown_until=None,
                    append_lifecycle_event=lifecycle_event,
                    defer_publication=True,
                )
                status_persisted = runtime_persisted is True and await agent_storage.update_agent(
                    agent_id, status="active", defer_publication=True,
                )
        finally:
            if runtime_persisted is True:
                # Even a partial commit invalidates concurrent readers.
                mark_registry_change(agent_id)
        publish = await write.can_publish()
        if runtime_persisted is not True or status_persisted is not True:
            if publish:
                meta.dialectic_conditions = original_conditions
            return {
                "success": False,
                "warning": "The resume could not be persisted authoritatively.",
                "applied_conditions": applied_conditions,
                "status_changed": False,
            }

        if publish and meta.paused_at == original_pause and meta.status in ("active", "paused"):
            publish_pause_release(
                agent_id, meta, original_pause, lifecycle_event, status_mirrored=True,
            )
        status_changed = True

    # If linked to discovery, update discovery status based on resolution
    discovery_updated = False
    if session.discovery_id:
        try:
            from src.knowledge_graph import get_knowledge_graph
            graph = await get_knowledge_graph()
            discovery = await graph.get_discovery(session.discovery_id)
            
            if discovery:
                if resolution.action == "resume":  # Agreed correction/verification
                    # Discovery was disputed and corrected
                    if session.dispute_type in ["dispute", "correction"]:
                        # Update discovery details with correction note
                        updated_details = discovery.details
                        if updated_details:
                            updated_details += f"\n\n[Disputed and corrected via dialectic {session.session_id} on {datetime.now().isoformat()}]\nResolution: {resolution.root_cause}"
                        else:
                            updated_details = f"[Disputed and corrected via dialectic {session.session_id} on {datetime.now().isoformat()}]\nResolution: {resolution.root_cause}"
                        
                        await graph.update_discovery(session.discovery_id, {
                            "status": "resolved",
                            "resolved_at": datetime.now().isoformat(),
                            "details": updated_details,
                            "updated_at": datetime.now().isoformat()
                        })
                        discovery_updated = True
                elif resolution.action == "block":  # Dispute rejected, discovery verified
                    # Discovery was disputed but verified correct
                    updated_details = discovery.details
                    if updated_details:
                        updated_details += f"\n\n[Disputed but verified correct via dialectic {session.session_id} on {datetime.now().isoformat()}]\nResolution: {resolution.root_cause}"
                    else:
                        updated_details = f"[Disputed but verified correct via dialectic {session.session_id} on {datetime.now().isoformat()}]\nResolution: {resolution.root_cause}"
                    
                    await graph.update_discovery(session.discovery_id, {
                        "status": "open",  # Back to open (verified)
                        "details": updated_details,
                        "updated_at": datetime.now().isoformat()
                    })
                    discovery_updated = True
        except Exception as e:
            logger.warning(f"Could not update discovery {session.discovery_id}: {e}")
            # Don't fail resolution if discovery update fails

    # A registry reload can replace the object while persistence is awaited.
    meta = mcp_server.agent_metadata.get(agent_id, meta if publish else None)
    result = {
        "success": True,
        "agent_id": agent_id,
        "new_status": getattr(meta, "status", "active" if publish or committed_without_baseline else "unknown"),
        "applied_conditions": applied_conditions,
        "resolution_hash": resolution.hash(),
        "status_changed": status_changed,
    }

    # Add discovery update info if present
    if session.discovery_id:
        result["discovery_id"] = session.discovery_id
        result["discovery_updated"] = discovery_updated
        if discovery_updated:
            result["discovery_status"] = "resolved" if resolution.action == "resume" else "open"

    # Direct callers retain the historical behavior. The synthesis handler
    # defers this until its terminal effect-owner write succeeds.
    if record_outcome:
        await record_resolution_outcome(session, resolution, result)

    return result
