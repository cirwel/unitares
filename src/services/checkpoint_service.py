"""Neutral checkpoint capture at the authenticated check-in admission boundary.

The ledger is independent of assessment. This adapter retains synchronous EISV
execution and never repeats it when a key resolves to an existing checkpoint.
With UNITARES_CHECKIN_ASSESSOR=none (src/checkin_assessor.py) acceptance runs
the same transaction and claims no assessment.
"""

from __future__ import annotations

from datetime import date
import json
import re
from uuid import uuid4

from mcp.types import TextContent

from src.checkpoints import CheckpointConflict, CheckpointProvenance
from src.logging_utils import get_logger
from src.report_excerpt import make_report_excerpt, scrub_credentials

logger = get_logger(__name__)
ASSESSOR = "eisv-sync-v1"
COMPLETION_MEANS = "state_and_delivery_committed; post_update_effects_best_effort"

_TRANSIENT_SQLSTATE_CLASSES = frozenset({"08", "40", "53", "57", "58"})


def is_transient_db_error(exc: BaseException) -> bool:
    """True for transient DB/network/timeout failures (never deterministic constraint/data errors)."""
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    if isinstance(exc, OSError):
        import errno as _errno
        err_no = getattr(exc, "errno", None)
        if err_no in (
            None,
            _errno.ECONNREFUSED,
            _errno.ECONNRESET,
            _errno.ECONNABORTED,
            _errno.ETIMEDOUT,
            _errno.EHOSTUNREACH,
            _errno.ENETUNREACH,
            _errno.EPIPE,
        ):
            return True
    try:
        import asyncpg as _asyncpg
        if isinstance(exc, (_asyncpg.InterfaceError, _asyncpg.InternalClientError)):
            return True
        if isinstance(exc, _asyncpg.PostgresError):
            sqlstate = str(getattr(exc, "sqlstate", "") or "")
            return len(sqlstate) >= 2 and sqlstate[:2] in _TRANSIENT_SQLSTATE_CLASSES
    except Exception:
        pass
    return False

# Versioned caller semantics, captured before inference, dampening or mutable
# monitor reads. Only the HMAC is stored; these are NOT assessor replay inputs.
_REQUEST_DEFAULTS = {
    "response_text": None, "complexity": 0.5, "confidence": None,
    "epistemic_class": "agent_report", "parameters": [],
    "ethical_drift": [0.0, 0.0, 0.0], "task_type": "mixed",
    "sensor_data": None, "recent_tool_results": None, "logprobs": None,
    "trajectory_signature": None,
    "provenance_context": {}, "comparison_key": None, "task_label": None,
    "task_outcome": None, "memory_context": None,
    "auto_export_on_significance": False,
}
_EXTRA_SEMANTICS = (
    "harness_type", "model_provider", "model", "transport", "tool_surface",
    "governance_mode", "verification_source", "locus", "runtime_provenance",
    "episode_fork_kind", "identity_lineage_fork", "_recovered_s22_context",
)
_SECRET_KEY = re.compile(r"(?:password|secret|token|api[_-]?key|session[_-]?(?:key|id))$", re.I)


def _scrub(value):
    # `checkpoint_request` is only HMAC-digested for idempotency comparison (never
    # persisted raw; `report_excerpt` calls `make_report_excerpt` separately), so keep
    # ciphertext and opaque blobs distinct for conflict detection.
    if isinstance(value, str):
        return scrub_credentials(value, scrub_opaque_blobs=False)
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, dict):
        return {
            str(key): "[REDACTED]" if _SECRET_KEY.search(str(key)) else _scrub(item)
            for key, item in value.items()
        }
    if isinstance(value, (tuple, list)):
        return [_scrub(item) for item in value]
    return value


def capture_checkpoint_request(ctx) -> None:
    """Freeze only submitted semantics; response shape and proof are excluded."""
    key = ctx.arguments.get("idempotency_key")
    if key is not None and (
        not isinstance(key, str) or not key.strip() or len(key) > 200
    ):
        raise ValueError("idempotency_key must be a nonblank string of at most 200 characters")
    request = {name: ctx.arguments.get(name, default) for name, default in _REQUEST_DEFAULTS.items()}
    request.update({name: ctx.arguments.get(name) for name in _EXTRA_SEMANTICS})
    # `backslashreplace` after `json.dumps(..., ensure_ascii=False)` encodes unpaired
    # UTF-16 surrogates as JSON `\ud800`..`\udfff` (1 backslash) while literal `\ud800`
    # was already escaped by `json.dumps` to `\\ud800` (2 backslashes), preserving an
    # exact bijection across both keys and values without UnicodeEncodeError.
    ctx.checkpoint_request = json.dumps(
        {"schema": "checkin.request.v1", "submitted": _scrub(request)},
        sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False,
    ).encode("utf-8", errors="backslashreplace")
    ctx.checkpoint_key = key
    ctx.checkpoint_attempt_id = str(uuid4())


class CheckpointBoundaryStop(ValueError):
    """An admission outcome that must skip every downstream assessment effect."""

    def __init__(self, code: str, message: str, *, replay: bool = False):
        super().__init__(message)
        self.code = code
        self.replay = replay


class CheckpointAssessmentReconciled(ValueError):
    """Internal signal: a reclaimed delivery already had core.agent_state and was reconciled."""


class CheckpointAssessmentCommitError(ValueError):
    """Transient DB failure/timeout during the durable commit barrier.

    Inherits from ValueError (matching CheckpointBoundaryStop and
    CheckpointAssessmentReconciled) so execute_locked_update re-raises it
    unwrapped to update_workflow_service instead of wrapping it into a generic
    Exception that would mark the delivery permanently failed. The delivery
    stays ``started`` for lease-expired reclaim and live ``monitors[agent_id]``
    remains unmutated.
    """


async def _build_assessment_result_payload(
    db, *, agent_id: str, identity_id: int, checkpoint_id: str,
) -> dict | None:
    """Read-only projection of persisted state + advertised prediction for one checkpoint."""
    get_state = getattr(db, "get_agent_state_by_checkpoint_id", None)
    if not callable(get_state):
        return None
    try:
        state = await get_state(
            identity_id=identity_id, checkpoint_id=checkpoint_id, agent_id=agent_id,
        )
    except TypeError:
        state = await get_state(identity_id=identity_id, checkpoint_id=checkpoint_id)
    if state is None:
        return None
    sj = state.state_json if isinstance(state.state_json, dict) else {}
    prediction_id = None
    get_pred = getattr(db, "get_checkpoint_advertised_prediction", None)
    if callable(get_pred):
        try:
            pred = await get_pred(agent_id=agent_id, checkpoint_id=checkpoint_id)
            if isinstance(pred, dict):
                prediction_id = pred.get("prediction_id")
        except Exception as exc:
            logger.debug("Checkpoint prediction lookup skipped for %s: %s", checkpoint_id, exc)
    recorded_at = state.recorded_at
    if hasattr(recorded_at, "astimezone"):
        from datetime import timezone as _tz
        recorded_at_str = recorded_at.astimezone(_tz.utc).isoformat()
    elif hasattr(recorded_at, "isoformat"):
        recorded_at_str = recorded_at.isoformat()
    else:
        recorded_at_str = str(recorded_at) if recorded_at is not None else None
    risk_score = sj.get("risk_score")
    if risk_score is not None:
        try:
            risk_score = float(risk_score)
        except (TypeError, ValueError):
            risk_score = None
    return {
        "status": "completed",
        "checkpoint_id": checkpoint_id,
        "state_id": state.state_id,
        "verdict": sj.get("verdict"),
        "action": sj.get("action"),
        "risk_score": risk_score,
        "coherence": float(state.coherence),
        "E": float(state.energy),
        "I": float(state.integrity),
        "S": float(state.entropy),
        "V": float(state.void),
        "regime": state.regime,
        "prediction_id": prediction_id,
        "recorded_at": recorded_at_str,
    }


async def accept_before_assessment(ctx) -> None:
    """Called by the authenticated service after its existing admission gates."""
    from src.db import get_db

    await _accept_checkpoint(ctx, allow_reclaim_check=True, initial_assessor=ASSESSOR)
    db = get_db()
    receipt = ctx.checkpoint_receipt

    if receipt.replayed:
        get_delivery = getattr(db, "get_checkpoint_delivery", None)
        if not callable(get_delivery):
            raise CheckpointBoundaryStop(
                "CHECKPOINT_REPLAY",
                "Returning the original accepted checkpoint; assessment was not repeated.",
                replay=True,
            )
        delivery = await get_delivery(
            checkpoint_id=receipt.checkpoint_id, assessor=ASSESSOR,
        )
        can_reclaim = (
            isinstance(delivery, dict)
            and (
                (delivery.get("status") == "started" and delivery.get("lease_expired") is True)
                or delivery.get("status") == "pending"
            )
        )
        if not can_reclaim:
            # If the delivery already completed atomically in PostgreSQL before
            # an earlier process crashed (prior to publishing the monitor /
            # saving its JSON snapshot), heal a stale in-memory monitor from DB
            # before returning the idempotent replay receipt.
            if isinstance(delivery, dict) and delivery.get("status") == "completed":
                from src.agent_monitor_state import (
                    mark_agent_needs_db_reconcile,
                    reconcile_monitor_from_db,
                )

                monitors_dict = getattr(getattr(ctx, "mcp_server", None), "monitors", None)
                existing_mon = (
                    monitors_dict.get(ctx.agent_id)
                    if isinstance(monitors_dict, dict)
                    else None
                )
                mon_may_be_behind = (
                    existing_mon is None
                    or getattr(existing_mon, "_needs_db_reconcile", False) is True
                    or getattr(existing_mon, "_needs_hydration", False) is True
                    or getattr(existing_mon, "_needs_startup_db_sync", False) is True
                    or getattr(existing_mon, "_last_committed_checkpoint_id", None) != receipt.checkpoint_id
                )
                if mon_may_be_behind:
                    reconciled_ok = await reconcile_monitor_from_db(
                        ctx.agent_id,
                        monitors_dict=monitors_dict if isinstance(monitors_dict, dict) else None,
                        checkpoint_id=receipt.checkpoint_id,
                        only_if_stale=True,
                    )
                    if not reconciled_ok:
                        if existing_mon is not None:
                            existing_mon._needs_db_reconcile = True
                        mark_agent_needs_db_reconcile(ctx.agent_id)
            raise CheckpointBoundaryStop(
                "CHECKPOINT_REPLAY",
                "Returning the original accepted checkpoint; assessment was not repeated.",
                replay=True,
            )
        ctx.checkpoint_assessment = await db.claim_checkpoint_assessment(
            checkpoint_id=receipt.checkpoint_id,
            assessor=ASSESSOR,
            allow_reclaim=True,
        )
    else:
        ctx.checkpoint_assessment = await db.claim_checkpoint_assessment(
            checkpoint_id=receipt.checkpoint_id, assessor=ASSESSOR,
        )

    claim = ctx.checkpoint_assessment
    predecessor_seq = getattr(claim, "blocked_by_predecessor_seq", None)
    if predecessor_seq is not None:
        raise CheckpointBoundaryStop(
            "CHECKPOINT_PREDECESSOR_PENDING",
            f"Earlier checkpoint seq={predecessor_seq} has an unresolved assessment delivery; "
            "complete or reclaim it before assessing later checkpoints.",
        )

    if not claim.claimed:
        if receipt.replayed:
            raise CheckpointBoundaryStop(
                "CHECKPOINT_REPLAY",
                "Returning the original accepted checkpoint; assessment was not repeated.",
                replay=True,
            )
        raise CheckpointBoundaryStop(
            "CHECKPOINT_ASSESSMENT_NOT_CLAIMED",
            "Checkpoint accepted; this request did not acquire assessment delivery. No assessment was repeated.",
        )

    ctx.recovery_reclaim = bool(getattr(claim, "reclaimed", False))
    if getattr(claim, "reconciled_predecessor_state", False):
        # An abandoned expired predecessor already had a committed core.agent_state
        # row and was finalized to 'completed'; force DB reconciliation before
        # stepping the current checkpoint so in-memory state stays aligned.
        from src.agent_monitor_state import mark_agent_needs_db_reconcile

        monitors_dict = getattr(getattr(ctx, "mcp_server", None), "monitors", None)
        existing_mon = monitors_dict.get(ctx.agent_id) if isinstance(monitors_dict, dict) else None
        if existing_mon is not None:
            existing_mon._needs_db_reconcile = True
        mark_agent_needs_db_reconcile(ctx.agent_id)
    existing_state_id = getattr(claim, "existing_state_id", None)
    if existing_state_id is not None:
        # Post-state-commit crash reconciliation: core.agent_state already holds
        # the assessed row for this checkpoint_id. Confirm the attempt_generation
        # fence in PostgreSQL FIRST before touching monitors[agent_id] or disk,
        # so a fenced/cancelled worker can never clobber live state.
        from src.agent_monitor_state import (
            mark_agent_needs_db_reconcile,
            reconcile_monitor_from_db,
        )
        from src.state_persistence import StatePersistenceReceipt

        ctx.state_persistence = StatePersistenceReceipt.from_acknowledgement(existing_state_id)
        finished = await finish_checkpoint_assessment(ctx)
        if getattr(ctx, "checkpoint_assessment_fenced", False):
            raise CheckpointBoundaryStop(
                "CHECKPOINT_ASSESSMENT_FENCED",
                "Assessment delivery generation was superseded during reconciliation.",
            )
        if not finished:
            monitors_dict = getattr(getattr(ctx, "mcp_server", None), "monitors", None)
            existing_mon = monitors_dict.get(ctx.agent_id) if isinstance(monitors_dict, dict) else None
            if existing_mon is not None:
                existing_mon._needs_db_reconcile = True
            mark_agent_needs_db_reconcile(ctx.agent_id)
            raise CheckpointAssessmentCommitError(
                "Checkpoint assessment state exists, but completing its delivery "
                "acknowledgement was interrupted; retry after lease expiry."
            )
        monitors_dict = getattr(getattr(ctx, "mcp_server", None), "monitors", None)
        reconciled_ok = await reconcile_monitor_from_db(
            ctx.agent_id,
            monitors_dict=monitors_dict,
            checkpoint_id=receipt.checkpoint_id,
        )
        ctx.monitor_reconciled = bool(reconciled_ok)
        if not reconciled_ok:
            if isinstance(monitors_dict, dict):
                existing_mon = monitors_dict.get(ctx.agent_id)
                if existing_mon is not None:
                    existing_mon._needs_db_reconcile = True
            mark_agent_needs_db_reconcile(ctx.agent_id)
        ctx.checkpoint_reconciled = True
        raise CheckpointAssessmentReconciled(
            "Reconciled already-persisted checkpoint assessment state without re-running ODE/EMA."
        )


async def accept_checkpoint_only(ctx) -> None:
    """Accept with no assessor (UNITARES_CHECKIN_ASSESSOR=none).

    The same transaction as the assessed path (checkpoint, per-identity
    sequence and outbox event) and the same replay, conflict and refusal
    stops. No assessment delivery is claimed: zero assessors is a valid
    outbox state (migration 081).
    """
    await _accept_checkpoint(ctx)


def _accepts_initial_assessor(fn: Any) -> bool:
    """True when db.accept_checkpoint (or a mock side_effect) supports initial_assessor."""
    import inspect

    side_effect = getattr(fn, "side_effect", None)
    target = side_effect if callable(side_effect) else fn
    try:
        sig = inspect.signature(target)
    except (TypeError, ValueError):
        return False
    return any(
        p.name == "initial_assessor" or p.kind == inspect.Parameter.VAR_KEYWORD
        for p in sig.parameters.values()
    )


async def _accept_checkpoint(
    ctx, *, allow_reclaim_check: bool = False, initial_assessor: str | None = None,
) -> None:
    """Commit the neutral checkpoint after admission; stop on replay or refusal."""
    from src.db import get_db
    from src.db.mixins.identity import CheckpointIdentityRefused

    db = get_db()
    try:
        identity = await db.get_identity(ctx.agent_id)
        if identity is None:
            raise CheckpointBoundaryStop("CHECKPOINT_REFUSED", "No durable identity exists for this check-in.")
        accept_kwargs: dict[str, Any] = dict(
            agent_id=ctx.agent_id,
            identity_id=identity.identity_id,
            idempotency_key=ctx.checkpoint_key,
            request_payload=ctx.checkpoint_request,
            report_excerpt=make_report_excerpt(ctx.response_text),
            provenance=CheckpointProvenance(
                epistemic_class=ctx.epistemic_class,
                identity_tier=ctx.identity_assurance.get("tier", "unknown"),
                proof_origin=ctx.proof_origin or "unknown",
            ),
            attempt_id=ctx.checkpoint_attempt_id,
        )
        if initial_assessor is not None and _accepts_initial_assessor(db.accept_checkpoint):
            accept_kwargs["initial_assessor"] = initial_assessor
        ctx.checkpoint_receipt = await db.accept_checkpoint(**accept_kwargs)
    except CheckpointConflict as exc:
        raise CheckpointBoundaryStop(
            "CHECKPOINT_KEY_CONFLICT",
            "This idempotency key is already bound to different submitted check-in content.",
        ) from exc
    except CheckpointIdentityRefused as exc:
        if exc.reason == "durable_status_mismatch":
            raise CheckpointBoundaryStop(
                "CHECKPOINT_REFUSED",
                "Agent and identity statuses disagree. Ask the operator to reconcile the "
                "lifecycle records and verify any holds before retrying sync_state.",
            ) from exc
        if exc.agent_status == exc.identity_status == "waiting_input":
            from src.mcp_handlers.support.pause_ttl import WAITING_INPUT_GUIDANCE

            raise CheckpointBoundaryStop(
                "CHECKPOINT_REFUSED", f"Agent is waiting_input. {WAITING_INPUT_GUIDANCE}",
            ) from exc
        raise CheckpointBoundaryStop("CHECKPOINT_REFUSED", "Durable identity is not active and consistent.") from exc
    except CheckpointBoundaryStop:
        raise
    except Exception as exc:
        # COMMIT may have succeeded even when the acknowledgement was lost.
        ctx.checkpoint_unconfirmed = True
        raise CheckpointBoundaryStop(
            "CHECKPOINT_UNCONFIRMED",
            "Checkpoint acceptance could not be confirmed. Retry the same content with the same explicit idempotency key; without one, a retry may create another record.",
        ) from exc

    if ctx.checkpoint_receipt.replayed and not allow_reclaim_check:
        # Reading the prior receipt never returns a current monitor's verdict,
        # prediction or metrics and never claims/delivers an assessment again.
        raise CheckpointBoundaryStop(
            "CHECKPOINT_REPLAY", "Returning the original accepted checkpoint; assessment was not repeated.", replay=True,
        )
    if isinstance(getattr(ctx, "agent_state", None), dict):
        ctx.agent_state["_checkpoint_id"] = ctx.checkpoint_receipt.checkpoint_id


async def finish_checkpoint_assessment(ctx, *, failed: bool = False) -> bool:
    claim = getattr(ctx, "checkpoint_assessment", None)
    if claim is None or not claim.claimed:
        return True
    status = "failed" if failed else "completed"
    current_status = getattr(ctx, "checkpoint_assessment_status", None)
    if current_status == "completed":
        return not failed
    if current_status == "failed":
        return failed
    from src.db import get_db

    expected_generation = getattr(claim, "attempt_generation", None)
    ctx.checkpoint_assessment_fenced = False
    try:
        db = get_db()
        try:
            confirmed = await db.finish_checkpoint_assessment(
                checkpoint_id=claim.checkpoint_id,
                assessor=ASSESSOR,
                claim_token=claim.claim_token,
                status=status,
                expected_generation=expected_generation,
            )
        except TypeError:
            confirmed = await db.finish_checkpoint_assessment(
                checkpoint_id=claim.checkpoint_id,
                assessor=ASSESSOR,
                claim_token=claim.claim_token,
                status=status,
            )
        if confirmed:
            ctx.checkpoint_assessment_status = status
            return True
        ctx.checkpoint_assessment_fenced = True
        ctx.checkpoint_assessment_status = "unconfirmed"
        return False
    except Exception:
        logger.warning("Checkpoint assessment completion acknowledgement unavailable", exc_info=True)
        ctx.checkpoint_assessment_status = "unconfirmed"
        return False


async def checkpoint_reconciled_response(ctx):
    """Reply after reconciling an abandoned delivery whose state row already committed."""
    from src.db import get_db

    receipt = ctx.checkpoint_receipt
    monitor_reconciled = getattr(ctx, "monitor_reconciled", True)
    payload = {
        "success": True,
        "agent_id": ctx.agent_id,
        "reconciled": True,
        "monitor_reconciled": bool(monitor_reconciled),
        "checkpoint": checkpoint_response(ctx),
        "assessment_repeated": False,
        "next_action": (
            "This check-in is recorded and its persisted assessment state has been "
            "reconciled; do not send it again."
            if monitor_reconciled
            else (
                "This check-in's persisted state and delivery completion are confirmed in "
                "PostgreSQL, but in-memory monitor refresh failed transiently; the next "
                "check-in will reconcile from PostgreSQL before advancing."
            )
        ),
        "message": (
            "Reconciled an abandoned checkpoint assessment delivery from its "
            "already-persisted state row without re-running ODE/EMA."
        ),
    }
    if not monitor_reconciled:
        payload["warnings"] = [
            "In-memory monitor refresh from PostgreSQL failed transiently; "
            "mandatory reconciliation is armed for the next check-in."
        ]
    state_receipt = getattr(ctx, "state_persistence", None)
    if state_receipt is not None:
        payload["state_persistence"] = state_receipt.to_dict()
    try:
        result = await _build_assessment_result_payload(
            get_db(),
            agent_id=ctx.agent_id,
            identity_id=receipt.identity_id,
            checkpoint_id=receipt.checkpoint_id,
        )
        if result is not None:
            payload["assessment_result"] = result
    except Exception as exc:
        logger.debug("Reconciled assessment_result lookup skipped: %s", exc)
    return [TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))]


def checkpoint_response(ctx) -> dict | None:
    receipt = getattr(ctx, "checkpoint_receipt", None)
    if receipt is None:
        if not getattr(ctx, "checkpoint_unconfirmed", False):
            return None
        return {
            "schema": "checkpoint.acceptance.v1", "status": "unconfirmed",
            "attempt_id": ctx.checkpoint_attempt_id,
            "acceptance_retry_idempotent": ctx.checkpoint_key is not None,
        }
    response = receipt.to_dict()
    if getattr(ctx, "checkin_assessor", None) == "none":
        # Describes this delivery on a server with no assessor, not how the
        # checkpoint was handled when it was first accepted.
        response["assessment"] = {
            "assessor": "none",
            "status": "not_repeated" if receipt.replayed else "not_requested",
            "automatic_replay": False,
        }
        return response
    claim = getattr(ctx, "checkpoint_assessment", None)
    claim_active_or_blocked = (
        claim is not None
        and (
            getattr(claim, "claimed", False)
            or getattr(claim, "blocked_by_predecessor_seq", None) is not None
        )
    )
    response["assessment"] = {
        "assessor": ASSESSOR,
        "status": getattr(ctx, "checkpoint_assessment_status", None) or (
            claim.status if claim_active_or_blocked else
            "not_repeated" if receipt.replayed else
            claim.status if claim is not None else "unconfirmed"
        ),
        "automatic_replay": False,
        "completion_means": COMPLETION_MEANS,
    }
    return response


def checkpoint_boundary_response(ctx, *, code: str, message: str, replay: bool = False):
    """Primitive receipt-only payload, independent of estimator and formatter."""
    payload = {
        "success": replay, "agent_id": ctx.agent_id, "checkpoint": checkpoint_response(ctx),
        "assessment_repeated": False,
    }
    if getattr(ctx, "checkin_assessor", None) == "none":
        payload["assessor"] = "none"
    state_receipt = getattr(ctx, "state_persistence", None)
    if state_receipt is not None:
        payload["state_persistence"] = state_receipt.to_dict()
    if replay:
        payload["message"] = message
    else:
        payload.update(error_code=code, error=message)
    return [TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))]


# What a lookup's answer means for the caller, by error code; None is "found".
_LOOKUP_NEXT_ACTION = {
    None: (
        "This check-in is recorded; do not send it again. "
        "No new assessment or policy decision is supplied."
    ),
    "CHECKPOINT_NOT_FOUND": (
        "Send the check-in with the same idempotency_key and content. "
        "If an earlier attempt may still be running, ask again first."
    ),
    "CHECKPOINT_KEY_CONFLICT": (
        "This key belongs to other content. Repeat the lookup with the original "
        "content, or use a new key for a new check-in."
    ),
    "CHECKPOINT_LOOKUP_KEY_REQUIRED": "Repeat the lookup with the check-in's idempotency_key.",
    "CHECKPOINT_LOOKUP_UNAVAILABLE": "Repeat the lookup later.",
}


async def checkpoint_receipt_only_response(ctx):
    """Answer ``receipt_only``: report an existing checkpoint, accept nothing.

    Called once the caller's identity is resolved and proven, and before the
    pause, lifecycle, loop and admission checks. A retry of a check-in that
    was already accepted can be refused by those checks, and the handler's
    time limit returns no receipt at all, so neither says whether the
    checkpoint exists. This read does, for the caller's own identity and only
    for the exact key and content it submits.

    By default (``include_assessment_result=False``) the reply never carries a
    verdict, metrics or a prediction id, and no assessment is claimed or
    repeated. When ``include_assessment_result=True`` is explicitly requested,
    a completed delivery attaches the persisted read-only ``assessment_result``
    (from ``core.agent_state`` + advertised ``core.tactical_predictions``), and
    an in-flight/pending delivery reports pending status without any synthetic
    verdict.
    """
    from src.db import get_db

    agent_id = ctx.agent_uuid
    include_result = ctx.arguments.get("include_assessment_result") is True

    def reply(
        *,
        success: bool,
        checkpoint,
        code: str | None = None,
        message: str | None = None,
        assessment_result: dict | None = None,
        next_action: str | None = None,
    ):
        payload = {
            "success": success, "agent_id": agent_id, "receipt_only": True,
            "checkpoint": checkpoint, "assessment_repeated": False,
            "next_action": next_action if next_action is not None else _LOOKUP_NEXT_ACTION[code],
        }
        if assessment_result is not None:
            payload["assessment_result"] = assessment_result
        if code is not None:
            payload.update(error_code=code, error=message)
        return [TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))]

    if ctx.checkpoint_key is None:
        return reply(
            success=False, checkpoint=None, code="CHECKPOINT_LOOKUP_KEY_REQUIRED",
            message="receipt_only needs the idempotency_key the check-in was submitted with.",
        )
    assessment_result = None
    custom_next_action = None
    try:
        db = get_db()
        identity = await db.get_identity(agent_id)
        receipt = None if identity is None else await db.lookup_checkpoint(
            agent_id=agent_id, identity_id=identity.identity_id,
            idempotency_key=ctx.checkpoint_key, request_payload=ctx.checkpoint_request,
        )
        if receipt is None:
            return reply(
                success=False, checkpoint=None, code="CHECKPOINT_NOT_FOUND",
                message="No checkpoint exists for this identity, idempotency key and content.",
            )
        checkpoint = receipt.to_dict()
        # The record comes first: the server may have had an assessor when the
        # check-in was accepted and have none now.
        status = await db.get_checkpoint_assessment_status(
            checkpoint_id=receipt.checkpoint_id, assessor=ASSESSOR,
        )
        if status is None and getattr(ctx, "checkin_assessor", None) == "none":
            effective_status = "not_requested"
            checkpoint["assessment"] = {
                "assessor": "none", "status": effective_status, "automatic_replay": False,
            }
        else:
            effective_status = status or "not_claimed"
            checkpoint["assessment"] = {
                "assessor": ASSESSOR, "status": effective_status,
                "automatic_replay": False,
                "completion_means": COMPLETION_MEANS,
            }
        if include_result:
            if effective_status == "completed":
                persisted = await _build_assessment_result_payload(
                    db,
                    agent_id=agent_id,
                    identity_id=identity.identity_id,
                    checkpoint_id=receipt.checkpoint_id,
                )
                if persisted is not None:
                    assessment_result = persisted
                    custom_next_action = (
                        "This check-in is recorded and its persisted assessment result "
                        "is attached; do not send it again."
                    )
                else:
                    assessment_result = {
                        "status": "unavailable",
                        "checkpoint_id": receipt.checkpoint_id,
                        "hint": (
                            "Assessment completed, but no persisted core.agent_state row "
                            "is linked to this checkpoint_id."
                        ),
                    }
            elif effective_status in ("pending", "started"):
                lease_expires_iso: str | None = None
                if effective_status == "started":
                    get_delivery = getattr(db, "get_checkpoint_delivery", None)
                    if callable(get_delivery):
                        try:
                            d_info = await get_delivery(
                                checkpoint_id=receipt.checkpoint_id, assessor=ASSESSOR,
                            )
                            raw_lease = (
                                d_info.get("lease_expires_at")
                                if isinstance(d_info, dict)
                                else None
                            )
                            if raw_lease is not None:
                                lease_expires_iso = (
                                    raw_lease.isoformat()
                                    if hasattr(raw_lease, "isoformat")
                                    else str(raw_lease)
                                )
                        except Exception:
                            lease_expires_iso = None
                if effective_status == "pending":
                    pending_hint = (
                        "Assessment delivery is pending and has not been claimed yet. "
                        "Retry with the same idempotency_key now to claim and run assessment, "
                        "or poll receipt_only=true with include_assessment_result=true."
                    )
                elif lease_expires_iso is not None:
                    pending_hint = (
                        "Assessment is still in progress. Poll receipt_only=true with "
                        "include_assessment_result=true again shortly, or retry with the "
                        "same idempotency_key after lease_expires_at if stalled."
                    )
                else:
                    pending_hint = (
                        "Assessment is still in progress. Poll receipt_only=true with "
                        "include_assessment_result=true again shortly."
                    )
                assessment_result = {
                    "status": "pending",
                    "delivery_status": effective_status,
                    "checkpoint_id": receipt.checkpoint_id,
                    "hint": pending_hint,
                }
                if lease_expires_iso is not None:
                    assessment_result["lease_expires_at"] = lease_expires_iso
                custom_next_action = (
                    "This check-in is recorded with a pending delivery. Retry with the "
                    "same idempotency_key to claim assessment, or poll with receipt_only=true "
                    "and include_assessment_result=true; no synthetic verdict is supplied."
                    if effective_status == "pending"
                    else (
                        "This check-in is recorded and its assessment is still in progress. "
                        "Poll again with receipt_only=true and include_assessment_result=true "
                        "for the completed result; no synthetic verdict is supplied."
                    )
                )
            else:
                assessment_result = {
                    "status": effective_status,
                    "checkpoint_id": receipt.checkpoint_id,
                    "hint": (
                        "This server recorded the checkpoint without an assessor; "
                        "no assessment result exists."
                        if effective_status == "not_requested"
                        else "No completed assessment result exists for this checkpoint."
                    ),
                }
    except CheckpointConflict:
        return reply(
            success=False, checkpoint=None, code="CHECKPOINT_KEY_CONFLICT",
            message="This idempotency key is already bound to different submitted check-in content.",
        )
    except Exception:
        # Nothing is known either way. Not "not found": the caller would take
        # that as permission to treat the check-in as never accepted.
        logger.warning("Checkpoint receipt lookup unavailable", exc_info=True)
        return reply(
            success=False, checkpoint=None, code="CHECKPOINT_LOOKUP_UNAVAILABLE",
            message="The checkpoint ledger could not be read. Nothing is known about this check-in; ask again.",
        )
    return reply(
        success=True,
        checkpoint=checkpoint,
        assessment_result=assessment_result,
        next_action=custom_next_action,
    )


def checkpoint_recorded_response(ctx):
    """Fresh acceptance on a server with no assessor: the receipt and nothing else.

    No verdict, risk, margin, E/I/S/V, coherence or policy action, because
    none was computed. It never passes through the response formatter, whose
    defaults would supply them.
    """
    payload = {
        "success": True,
        "agent_id": ctx.agent_id,
        "assessor": "none",
        "checkpoint": checkpoint_response(ctx),
        "message": (
            "Checkpoint recorded. This server runs without a check-in assessor, "
            "so no verdict, risk or policy decision is supplied."
        ),
    }
    prediction_id = getattr(ctx, "checkpoint_prediction_id", None)
    if isinstance(prediction_id, str) and prediction_id:
        payload["prediction_id"] = prediction_id
    # This check-in's own notices (a dampened confidence, evidence items not
    # recorded), as the assessed reply carries them.
    warnings = [w for w in (getattr(ctx, "warnings", None) or ()) if isinstance(w, str) and w]
    if warnings:
        payload["warnings"] = warnings
    return [TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))]
