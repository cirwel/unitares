"""Workflow orchestration for process_agent_update."""

from __future__ import annotations

import time
from typing import Sequence

from mcp.types import TextContent

from src.checkin_assessor import (
    ASSESSOR_NONE,
    CheckinAssessorConfigError,
    checkin_assessor,
    require_observe_posture,
)
from src.logging_utils import get_logger
from src.services.update_response_service import (
    build_process_update_response_data,
    serialize_process_update_response,
)
from src.state_locking import LockTimeoutError
from src.services.checkpoint_service import (
    CheckpointAssessmentCommitError,
    CheckpointAssessmentReconciled,
    CheckpointBoundaryStop,
    capture_checkpoint_request,
    checkpoint_boundary_response,
    checkpoint_reconciled_response,
    checkpoint_recorded_response,
    checkpoint_response,
    finish_checkpoint_assessment,
)

logger = get_logger(__name__)


def _lock_timeout_response(ctx, error_response):
    """The refusal a check-in gets when another live holder keeps the agent lock."""
    return [error_response(
        f"Failed to acquire lock for agent '{ctx.agent_id}' after automatic retries. "
        f"Another live session or process holds this agent's lock and is still "
        f"updating it; the lock is released when that holder finishes or exits. "
        f"If this persists, try: 1) Wait a few seconds and retry, "
        f"2) Check for other sessions acting as this agent, "
        f"3) Restart your MCP client if it is the one stuck."
        ,
        error_code="LOCK_TIMEOUT",
        error_category="system_error",
        details={
            "lock_error": True,
            "agent_id": ctx.agent_id,
        },
        arguments=ctx.arguments,
    )]


async def _run_checkpoint_only_workflow(ctx, tick, error_response) -> Sequence[TextContent]:
    """UNITARES_CHECKIN_ASSESSOR=none: admit, record the checkpoint, reply.

    Identity resolution, onboarding/resume and input normalization already
    ran in the caller. This runs authenticated admission and acceptance under
    the same agent lock as the assessed path, then returns the receipt. It
    never prepares, runs or persists an assessment: no behavioral-sensor
    reads, no monitor, no state row, no grounding, no post-update effects, no
    enrichment and no formatter. A replay or refusal raises
    CheckpointBoundaryStop, which the caller answers as it does for EISV.
    """
    from src.mcp_handlers.updates.phases import execute_locked_checkpoint_only

    try:
        async with ctx.mcp_server.lock_manager.acquire_agent_lock_async(ctx.agent_id, timeout=5.0, max_retries=3):
            tick("lock_acquire")
            early_exit = await execute_locked_checkpoint_only(ctx)
            tick("locked_checkpoint")
            if early_exit:
                return early_exit
    except LockTimeoutError:
        tick("lock_timeout")
        return _lock_timeout_response(ctx, error_response)
    result = checkpoint_recorded_response(ctx)
    tick("serialize")
    return result


async def run_process_update_workflow(ctx, *, serializer=None) -> Sequence[TextContent]:
    """Execute the extracted process_agent_update workflow for a prepared UpdateContext."""
    from src.mcp_handlers.updates.phases import (
        execute_locked_update,
        execute_post_update_effects,
        handle_onboarding_and_resume,
        prepare_unlocked_inputs,
        resolve_identity_and_guards,
        transform_inputs,
    )
    from src.mcp_handlers.updates.pipeline import run_enrichment_pipeline
    from src.mcp_handlers.updates.enrichments import run_grounding_stage
    from src.mcp_handlers.response_formatter import format_response
    from src.mcp_handlers.utils import error_response

    # Per-phase latency instrumentation. Emits one INFO line per call so we can
    # see in data whether the anyio-asyncio serialization cost lives in the
    # locked Phase 4 or the post-lock enrichment pipeline.
    _phase_ms: dict[str, int] = {}
    _t_total = time.perf_counter()
    _t_phase = _t_total

    def _tick(label: str) -> None:
        nonlocal _t_phase
        now = time.perf_counter()
        _phase_ms[label] = int((now - _t_phase) * 1000)
        _t_phase = now

    try:
        # Operator configuration, read once per check-in and never from the
        # request. Server startup already refused an invalid value.
        ctx.checkin_assessor = checkin_assessor()
        if ctx.checkin_assessor == ASSESSOR_NONE:
            # Startup refuses none under enforce; a posture changed since is
            # refused here, before identity resolution, registration or
            # admission can write anything. An invalid posture is left to
            # admission, which reports it as before.
            from src.agent_loop_detection import policy_actuation_posture

            try:
                posture = policy_actuation_posture()
            except ValueError:
                posture = None
            if posture is not None:
                require_observe_posture(posture)
        capture_checkpoint_request(ctx)
        early_exit = await resolve_identity_and_guards(ctx)
        _tick("resolve_identity")
        if early_exit:
            return early_exit

        early_exit = await handle_onboarding_and_resume(ctx)
        _tick("onboard_resume")
        if early_exit:
            return early_exit

        early_exit = transform_inputs(ctx)
        _tick("transform")
        if early_exit:
            return early_exit

        if ctx.checkin_assessor == ASSESSOR_NONE:
            return await _run_checkpoint_only_workflow(ctx, _tick, error_response)

        await prepare_unlocked_inputs(ctx)
        _tick("prepare_unlocked")

        try:
            async with ctx.mcp_server.lock_manager.acquire_agent_lock_async(ctx.agent_id, timeout=5.0, max_retries=3):
                # Separate the lock-acquisition wait from the locked-update work so
                # the (A.2) falsifier can attribute any p99 change to the lock itself
                # rather than confounding it with the work under the lock.
                _tick("lock_acquire")
                early_exit = await execute_locked_update(ctx)
                _tick("locked_update")
                if early_exit:
                    return early_exit

                # Capture monitor ref while lock guarantees consistent state
                if getattr(ctx, "monitor", None) is None:
                    ctx.monitor = ctx.mcp_server.monitors.get(ctx.agent_id)
        except LockTimeoutError:
            # Only a lock-acquisition timeout. A TimeoutError from the locked
            # body (a slow query, a Redis wait) is not contention and must not
            # be reported as one, so it propagates.
            _tick("lock_timeout")
            # No cleanup here. A lock timeout means a live holder: the acquire loop
            # already removed any lock file no process held, and a held lock
            # (file or advisory) is released only when its holder finishes or
            # exits. Removing it would admit a second writer.
            return _lock_timeout_response(ctx, error_response)

        # --- Everything below runs OUTSIDE the lock ---

        # Grounding must run BEFORE persist + response-build read ctx.result.
        # (enrich_grounding still runs in the late pipeline but is idempotent.)
        # Metric replacement is flag-gated. Provenance is always stamped on ctx
        # so the persisted row identifies the winning coherence instrument even
        # when both flags are off. See #1092 ordering fix.
        if not getattr(ctx, "_grounding_committed", False):
            await run_grounding_stage(ctx)
        _tick("grounding")

        await execute_post_update_effects(ctx)
        _tick("post_update")

        ctx.response_data = build_process_update_response_data(
            result=ctx.result,
            agent_id=ctx.agent_id,
            identity_assurance=ctx.identity_assurance,
            monitor=ctx.monitor,
            ctx_warnings=getattr(ctx, "warnings", ()),
            state_persistence=ctx.state_persistence,
        )
        _tick("build_response")

        await run_enrichment_pipeline(ctx)
        _tick("enrichment")

        try:
            ctx.response_data = format_response(
                ctx.response_data,
                ctx.arguments,
                meta=ctx.meta,
                is_new_agent=ctx.is_new_agent,
                key_was_generated=ctx.key_was_generated,
                api_key_auto_retrieved=ctx.api_key_auto_retrieved,
                task_type=ctx.task_type,
                # Match audit.tool_usage's session-id source exactly so the
                # nudge event can be joined to a later request action without
                # conflating a server-derived/scoped binding with the caller's
                # explicit session token. Missing explicit attribution stays
                # NULL and is reported separately by adoption_kpi.py.
                session_id=(ctx.arguments or {}).get("client_session_id"),
            )
        except Exception as fmt_err:
            logger.error(f"Response formatting failed: {fmt_err}", exc_info=True)

        ctx.arguments["lite_response"] = True
        if not getattr(ctx, "_state_committed_in_lock", False):
            await finish_checkpoint_assessment(ctx)
        result = serialize_process_update_response(
            response_data=ctx.response_data,
            agent_uuid=ctx.agent_uuid,
            arguments=ctx.arguments,
            fallback_result=ctx.result,
            serializer=serializer,
            state_persistence=ctx.state_persistence,
            checkpoint=checkpoint_response(ctx),
        )
        try:
            from src.checkin_experiment import record_workflow_checkin_observation

            record_workflow_checkin_observation(ctx, result)
        except Exception as exp_err:
            logger.debug(f"Check-in experiment observation skipped: {exp_err}")
        _tick("serialize")
        return result
    except CheckpointAssessmentReconciled:
        return await checkpoint_reconciled_response(ctx)
    except CheckpointAssessmentCommitError as exc:
        # Transient DB failure/timeout during the durable commit barrier:
        # live monitors[agent_id] was never mutated, and the delivery stays
        # 'started' (never marked 'failed') so lease-expired reclaim can
        # reconcile or retry safely.
        logger.warning("Checkpoint assessment commit interrupted: %s", exc)
        return checkpoint_boundary_response(
            ctx, code="CHECKPOINT_ASSESSMENT_UNCONFIRMED", message=str(exc),
        )
    except CheckpointBoundaryStop as exc:
        return checkpoint_boundary_response(
            ctx, code=exc.code, message=str(exc), replay=exc.replay,
        )
    except CheckinAssessorConfigError as exc:
        # Raised before acceptance: an invalid setting read after startup, or
        # the no-assessor path meeting the enforce posture. Nothing was
        # recorded, so the caller gets a configuration error, not a receipt.
        return [error_response(
            str(exc),
            error_code="CHECKIN_ASSESSOR_CONFIG_ERROR",
            error_category="system_error",
            arguments=ctx.arguments,
        )]
    except Exception as exc:
        if getattr(ctx, "checkpoint_receipt", None) is None:
            raise
        if getattr(ctx, "checkin_assessor", None) == ASSESSOR_NONE:
            # Nothing ran after acceptance but the receipt projection; do not
            # describe that as a failed assessment.
            logger.exception("Receipt follow-up failed after checkpoint acceptance")
            return checkpoint_boundary_response(
                ctx, code="CHECKPOINT_FOLLOWUP_FAILED",
                message="Checkpoint accepted, but its acknowledgement did not complete. Retrying the same key returns the receipt; no assessment runs on this server.",
            )
        # Transient post-claim DB/timeout error (e.g. inside assess_eisv before
        # commit): leave delivery 'started' for lease-expired reclaim rather
        # than marking it permanently 'failed'.
        from src.services.checkpoint_service import is_transient_db_error
        root_cause = exc.__cause__ or exc
        if (
            getattr(getattr(ctx, "checkpoint_assessment", None), "claimed", False)
            and getattr(ctx, "checkpoint_assessment_status", None) != "completed"
            and not getattr(getattr(ctx, "state_persistence", None), "confirmed", False)
            and is_transient_db_error(root_cause)
        ):
            logger.warning("Transient post-claim DB error; keeping delivery started for reclaim: %s", root_cause)
            return checkpoint_boundary_response(
                ctx,
                code="CHECKPOINT_ASSESSMENT_UNCONFIRMED",
                message=(
                    "Checkpoint accepted, but assessment hit a transient database error. "
                    "Monitor state was not published; retry with the same idempotency key after lease expiry."
                ),
            )
        # The neutral record survives failed or partial downstream execution.
        # Do not turn record acceptance into a synthetic operational verdict.
        # If durable state + delivery completion already committed before a
        # late response-formatting error, preserve 'completed' rather than
        # attempting to overwrite it with 'failed'.
        marked_failed = True
        if (
            getattr(ctx, "checkpoint_assessment_status", None) != "completed"
            and not getattr(getattr(ctx, "state_persistence", None), "confirmed", False)
        ):
            marked_failed = await finish_checkpoint_assessment(ctx, failed=True)
        logger.exception("Assessment failed after checkpoint acceptance")
        failure_msg = (
            "Checkpoint accepted, but assessment did not complete. Effects may be partial; retrying the same key returns the receipt without repeating assessment."
            if marked_failed
            else (
                "Checkpoint accepted, but assessment failed and marking delivery failed could not be confirmed. "
                "If the delivery remained started, retrying the same key after lease expiry may reclaim or reconcile it."
            )
        )
        boundary_result = checkpoint_boundary_response(
            ctx, code="CHECKPOINT_ASSESSMENT_FAILED",
            message=failure_msg,
        )
        try:
            from src.checkin_experiment import record_workflow_checkin_observation

            record_workflow_checkin_observation(ctx, boundary_result)
        except Exception as exp_err:
            logger.debug(f"Check-in experiment observation skipped: {exp_err}")
        return boundary_result
    finally:
        total_ms = int((time.perf_counter() - _t_total) * 1000)
        phases_str = " ".join(f"{k}={v}ms" for k, v in _phase_ms.items())
        logger.info(f"[checkin_phases] total={total_ms}ms {phases_str}")
