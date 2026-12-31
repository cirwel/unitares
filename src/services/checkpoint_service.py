"""Neutral checkpoint capture at the authenticated check-in admission boundary.

The ledger is independent of assessment. This adapter retains synchronous EISV
execution and never repeats it when a key resolves to an existing checkpoint.
With UNITARES_CHECKIN_ASSESSOR=none (src/checkin_assessor.py) acceptance runs
the same transaction and claims no assessment.
"""

from __future__ import annotations

import json
import re
from uuid import uuid4

from mcp.types import TextContent

from src.checkpoints import CheckpointConflict, CheckpointProvenance
from src.logging_utils import get_logger
from src.report_excerpt import make_report_excerpt, scrub_credentials

logger = get_logger(__name__)
ASSESSOR = "eisv-sync-v1"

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


async def accept_before_assessment(ctx) -> None:
    """Called by the authenticated service after its existing admission gates."""
    from src.db import get_db

    await _accept_checkpoint(ctx)
    db = get_db()
    ctx.checkpoint_assessment = await db.claim_checkpoint_assessment(
        checkpoint_id=ctx.checkpoint_receipt.checkpoint_id, assessor=ASSESSOR,
    )
    if not ctx.checkpoint_assessment.claimed:
        raise CheckpointBoundaryStop(
            "CHECKPOINT_ASSESSMENT_NOT_CLAIMED",
            "Checkpoint accepted; this request did not acquire assessment delivery. No assessment was repeated.",
        )


async def accept_checkpoint_only(ctx) -> None:
    """Accept with no assessor (UNITARES_CHECKIN_ASSESSOR=none).

    The same transaction as the assessed path (checkpoint, per-identity
    sequence and outbox event) and the same replay, conflict and refusal
    stops. No assessment delivery is claimed: zero assessors is a valid
    outbox state (migration 081).
    """
    await _accept_checkpoint(ctx)


async def _accept_checkpoint(ctx) -> None:
    """Commit the neutral checkpoint after admission; stop on replay or refusal."""
    from src.db import get_db
    from src.db.mixins.identity import CheckpointIdentityRefused

    db = get_db()
    try:
        identity = await db.get_identity(ctx.agent_id)
        if identity is None:
            raise CheckpointBoundaryStop("CHECKPOINT_REFUSED", "No durable identity exists for this check-in.")
        ctx.checkpoint_receipt = await db.accept_checkpoint(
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

    if ctx.checkpoint_receipt.replayed:
        # Reading the prior receipt never returns a current monitor's verdict,
        # prediction or metrics and never claims/delivers an assessment again.
        raise CheckpointBoundaryStop(
            "CHECKPOINT_REPLAY", "Returning the original accepted checkpoint; assessment was not repeated.", replay=True,
        )
    if isinstance(getattr(ctx, "agent_state", None), dict):
        ctx.agent_state["_checkpoint_id"] = ctx.checkpoint_receipt.checkpoint_id


async def finish_checkpoint_assessment(ctx, *, failed: bool = False) -> None:
    claim = getattr(ctx, "checkpoint_assessment", None)
    if claim is None or not claim.claimed:
        return
    from src.db import get_db

    status = "failed" if failed else "completed"
    try:
        confirmed = await get_db().finish_checkpoint_assessment(
            checkpoint_id=claim.checkpoint_id, assessor=ASSESSOR,
            claim_token=claim.claim_token, status=status,
        )
        ctx.checkpoint_assessment_status = status if confirmed else "unconfirmed"
    except Exception:
        logger.warning("Checkpoint assessment completion acknowledgement unavailable", exc_info=True)
        ctx.checkpoint_assessment_status = "unconfirmed"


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
    response["assessment"] = {
        "assessor": ASSESSOR,
        "status": getattr(ctx, "checkpoint_assessment_status", None) or (
            "not_repeated" if receipt.replayed else
            claim.status if claim is not None else "unconfirmed"
        ),
        "automatic_replay": False,
        "completion_means": "execution_returned; effects_are_not_atomic",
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

    The reply never carries a verdict, metrics or a prediction id, and no
    assessment is claimed or repeated. ``checkpoint.assessment.status`` is the
    delivery's recorded status, so a caller can tell an assessment that
    returned from one that was abandoned.
    """
    from src.db import get_db

    agent_id = ctx.agent_uuid

    def reply(*, success: bool, checkpoint, code: str | None = None, message: str | None = None):
        payload = {
            "success": success, "agent_id": agent_id, "receipt_only": True,
            "checkpoint": checkpoint, "assessment_repeated": False,
            "next_action": _LOOKUP_NEXT_ACTION[code],
        }
        if code is not None:
            payload.update(error_code=code, error=message)
        return [TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))]

    if ctx.checkpoint_key is None:
        return reply(
            success=False, checkpoint=None, code="CHECKPOINT_LOOKUP_KEY_REQUIRED",
            message="receipt_only needs the idempotency_key the check-in was submitted with.",
        )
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
            checkpoint["assessment"] = {
                "assessor": "none", "status": "not_requested", "automatic_replay": False,
            }
        else:
            checkpoint["assessment"] = {
                "assessor": ASSESSOR, "status": status or "not_claimed",
                "automatic_replay": False,
                "completion_means": "execution_returned; effects_are_not_atomic",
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
    return reply(success=True, checkpoint=checkpoint)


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
