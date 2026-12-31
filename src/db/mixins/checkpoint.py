"""Transactional neutral checkpoint append and isolated assessment claims.

Callers must authenticate and scope the identity before invoking this storage
API. Existing-record lookup is a read; new append additionally locks and checks
durable lifecycle state through the identity owner on this same connection.
"""

from __future__ import annotations

import hmac
import json
import math
import re
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from src.checkpoints import (
    CheckpointAssessmentClaim, CheckpointConflict, CheckpointProvenance,
    CheckpointReceipt, checkpoint_digests, checkpoint_request_bytes,
)
from src.logging_utils import get_logger
from src.report_excerpt import make_report_excerpt

from .identity import CheckpointIdentityRefused

logger = get_logger(__name__)


def checkpoint_receipt(row, *, replayed: bool, retry_safe: bool) -> CheckpointReceipt:
    return CheckpointReceipt(
        checkpoint_id=str(row["checkpoint_id"]), identity_id=row["identity_id"],
        seq=row["seq"],
        prev_checkpoint_id=str(row["prev_checkpoint_id"]) if row["prev_checkpoint_id"] else None,
        recorded_at=row["recorded_at"], accepted_attempt_id=str(row["accepted_attempt_id"]),
        replayed=replayed, retry_safe=retry_safe,
    )


def checked_checkpoint_key(key: str | None) -> str:
    if key is None:
        return str(uuid.uuid4())
    if not isinstance(key, str) or not key.strip() or len(key) > 200:
        raise ValueError("checkpoint idempotency_key must contain 1 to 200 nonblank characters")
    return key


def checked_assessor(assessor: str) -> str:
    if not isinstance(assessor, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.:@-]{0,79}", assessor):
        raise ValueError("invalid checkpoint assessor identifier")
    return assessor


async def _existing_receipt(
    conn, identity_id: int, key: str, payload: bytes, *, retry_safe: bool,
) -> CheckpointReceipt | None:
    """Read an immutable receipt after the caller has checked identity scope."""
    stream = await conn.fetchrow(
        "SELECT digest_salt FROM core.checkpoint_streams WHERE identity_id = $1",
        identity_id,
    )
    if stream is None:
        return None
    key_digest, request_digest = checkpoint_digests(stream["digest_salt"], key, payload)
    row = await conn.fetchrow(
        "SELECT * FROM core.checkpoints WHERE identity_id = $1 AND idempotency_key_digest = $2",
        identity_id, key_digest,
    )
    if row is None:
        return None
    if not hmac.compare_digest(row["request_digest"], request_digest):
        raise CheckpointConflict(str(row["checkpoint_id"]))
    return checkpoint_receipt(row, replayed=True, retry_safe=retry_safe)


class CheckpointMixin:
    async def lookup_checkpoint(
        self, *, agent_id: str, identity_id: int, idempotency_key: str, request_payload: bytes | str,
    ) -> CheckpointReceipt | None:
        """Recover an authenticated identity's receipt without new acceptance."""
        if idempotency_key is None:
            raise ValueError("checkpoint lookup requires an explicit idempotency key")
        key = checked_checkpoint_key(idempotency_key)
        payload = checkpoint_request_bytes(request_payload)
        async with self.acquire() as conn:
            await self.verify_checkpoint_identity_scope(conn, agent_id, identity_id)
            return await _existing_receipt(conn, identity_id, key, payload, retry_safe=True)

    async def accept_checkpoint(
        self, *, agent_id: str, identity_id: int, idempotency_key: str | None,
        request_payload: bytes | str, report_excerpt: str | None,
        provenance: CheckpointProvenance, attempt_id: str,
    ) -> CheckpointReceipt:
        """Commit one neutral occurrence, its order, and its event atomically.

        Exceptions propagate: a connection failure/cancellation can follow a
        committed transaction. Retry with the original explicit key and bytes;
        never interpret an exception as proof that no checkpoint was accepted.
        """
        if type(identity_id) is not int or identity_id < 1:
            raise ValueError("checkpoint identity_id must be positive")
        if not isinstance(provenance, CheckpointProvenance):
            raise TypeError("checkpoint provenance must be allowlisted")
        key = checked_checkpoint_key(idempotency_key)
        payload = checkpoint_request_bytes(request_payload)
        attempt_uuid = uuid.UUID(attempt_id)
        excerpt = make_report_excerpt(report_excerpt)
        retry_safe = idempotency_key is not None
        async with self.acquire() as conn:
            async with conn.transaction():
                await self.verify_checkpoint_identity_scope(conn, agent_id, identity_id)
                # Immutable receipt recovery needs no new lifecycle permission.
                # For a new append acquire the lifecycle locks BEFORE any FK
                # INSERT takes a key-share lock on identities. Reversing these
                # locks can deadlock against pause's agents -> identities order.
                prior = await _existing_receipt(conn, identity_id, key, payload, retry_safe=retry_safe)
                if prior is not None:
                    return prior
                try:
                    locked_identity = await self.lock_active_checkpoint_identity(conn, agent_id)
                except CheckpointIdentityRefused as exc:
                    # A concurrent append and lifecycle change may both have
                    # committed since our first read. Only recover a receipt
                    # for the same identity under the locks, never append here.
                    if retry_safe and exc.reason == "identity_not_active":
                        await self.verify_checkpoint_identity_scope(conn, agent_id, identity_id)
                        prior = await _existing_receipt(conn, identity_id, key, payload, retry_safe=True)
                        if prior is not None:
                            return prior
                    raise
                if locked_identity != identity_id:
                    raise ValueError("checkpoint identity scope does not match authenticated agent")
                await conn.execute(
                    "INSERT INTO core.checkpoint_streams (identity_id, digest_salt) VALUES ($1, $2) "
                    "ON CONFLICT (identity_id) DO NOTHING", identity_id, secrets.token_bytes(32),
                )
                stream = await conn.fetchrow(
                    "SELECT * FROM core.checkpoint_streams WHERE identity_id = $1 FOR UPDATE",
                    identity_id,
                )
                key_digest, request_digest = checkpoint_digests(stream["digest_salt"], key, payload)
                existing = await conn.fetchrow(
                    "SELECT * FROM core.checkpoints WHERE identity_id = $1 AND idempotency_key_digest = $2",
                    identity_id, key_digest,
                )
                if existing is not None:
                    if not hmac.compare_digest(existing["request_digest"], request_digest):
                        raise CheckpointConflict(str(existing["checkpoint_id"]))
                    result = checkpoint_receipt(existing, replayed=True, retry_safe=retry_safe)
                else:
                    row = await conn.fetchrow(
                        "INSERT INTO core.checkpoints "
                        "(checkpoint_id, identity_id, seq, prev_checkpoint_id, idempotency_key_digest, "
                        "request_digest, accepted_attempt_id, report_excerpt, provenance) "
                        "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9::jsonb) RETURNING *",
                        uuid.uuid4(), identity_id, stream["last_seq"] + 1, stream["last_checkpoint_id"],
                        key_digest, request_digest, attempt_uuid, excerpt, json.dumps(provenance.to_dict()),
                    )
                    await conn.execute(
                        "INSERT INTO core.checkpoint_outbox (event_id, identity_id, seq, recorded_at) "
                        "VALUES ($1, $2, $3, $4)", row["checkpoint_id"], identity_id,
                        row["seq"], row["recorded_at"],
                    )
                    await conn.execute(
                        "UPDATE core.checkpoint_streams SET last_seq = $2, last_checkpoint_id = $3 "
                        "WHERE identity_id = $1", identity_id, row["seq"], row["checkpoint_id"],
                    )
                    result = checkpoint_receipt(row, replayed=False, retry_safe=retry_safe)
            return result

    async def claim_checkpoint_assessment(
        self, *, checkpoint_id: str, assessor: str,
    ) -> CheckpointAssessmentClaim:
        """Claim execution once; a prior started/failed claim is never resumed."""
        checkpoint = uuid.UUID(checkpoint_id)
        assessor = checked_assessor(assessor)
        token = uuid.uuid4()
        async with self.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    "INSERT INTO assessment.checkpoint_deliveries (checkpoint_id, assessor) "
                    "VALUES ($1, $2) ON CONFLICT (checkpoint_id, assessor) DO NOTHING",
                    checkpoint, assessor,
                )
                row = await conn.fetchrow(
                    "UPDATE assessment.checkpoint_deliveries SET status = 'started', "
                    "claim_token = $3, started_at = clock_timestamp() "
                    "WHERE checkpoint_id = $1 AND assessor = $2 AND status = 'pending' RETURNING *",
                    checkpoint, assessor, token,
                )
                claimed = row is not None
                if row is None:
                    row = await conn.fetchrow(
                        "SELECT * FROM assessment.checkpoint_deliveries WHERE checkpoint_id = $1 AND assessor = $2",
                        checkpoint, assessor,
                    )
                result = CheckpointAssessmentClaim(
                    checkpoint_id, assessor, row["status"],
                    str(row["claim_token"]) if claimed else None, claimed,
                )
            return result

    async def finish_checkpoint_assessment(
        self, *, checkpoint_id: str, assessor: str, claim_token: str, status: str,
    ) -> bool:
        """Record execution return/failure; no claim says all effects committed."""
        if status not in {"completed", "failed"}:
            raise ValueError("assessment terminal status must be completed or failed")
        checkpoint, token = uuid.UUID(checkpoint_id), uuid.UUID(claim_token)
        assessor = checked_assessor(assessor)
        async with self.acquire() as conn:
            row = await conn.fetchrow(
                "UPDATE assessment.checkpoint_deliveries SET status = $4, finished_at = clock_timestamp() "
                "WHERE checkpoint_id = $1 AND assessor = $2 AND claim_token = $3 AND status = 'started' "
                "RETURNING status", checkpoint, assessor, token, status,
            )
            if row is not None:
                return True
            return bool(await conn.fetchval(
                "SELECT EXISTS(SELECT 1 FROM assessment.checkpoint_deliveries "
                "WHERE checkpoint_id = $1 AND assessor = $2 AND claim_token = $3 AND status = $4)",
                checkpoint, assessor, token, status,
            ))


    async def get_checkpoint_assessment_status(
        self, *, checkpoint_id: str, assessor: str,
    ) -> str | None:
        """The delivery's recorded status, or None when none was ever claimed (read only)."""
        checkpoint = uuid.UUID(checkpoint_id)
        assessor = checked_assessor(assessor)
        async with self.acquire() as conn:
            return await conn.fetchval(
                "SELECT status FROM assessment.checkpoint_deliveries "
                "WHERE checkpoint_id = $1 AND assessor = $2",
                checkpoint, assessor,
            )

    async def list_identity_checkpoints(self, identity_id: int, *, limit: int) -> list[dict]:
        """Newest-first neutral checkpoints for one identity (read only)."""
        if not isinstance(limit, int) or limit < 1:
            raise ValueError("limit must be a positive integer")
        async with self.acquire() as conn:
            rows = await conn.fetch(
                "SELECT checkpoint_id::text AS checkpoint_id, seq, "
                "prev_checkpoint_id::text AS prev_checkpoint_id, recorded_at, "
                "report_excerpt, provenance "
                "FROM core.checkpoints WHERE identity_id = $1 ORDER BY seq DESC LIMIT $2",
                identity_id, limit,
            )
        return [dict(r) for r in rows]

    async def record_tactical_prediction(
        self,
        *,
        prediction_id: str,
        agent_id: str,
        confidence: float,
        decision_action: str | None = None,
        checkpoint_id: str | None = None,
        ttl_seconds: float = 3600.0,
        created_at_epoch: float | None = None,
        prediction_role: str = "advertised",
        evidence_row_index: int | None = None,
    ) -> bool:
        """Persist a newly minted tactical prediction so it survives process restarts.

        Links ``checkpoint_id`` to ``core.checkpoints`` when that row exists and
        leaves it NULL otherwise so synthetic/unconfirmed callers never fail the
        check-in on a missing checkpoint foreign key.
        """
        if not prediction_id or not agent_id:
            return False
        conf_val = float(confidence)
        if not (math.isfinite(conf_val) and 0.0 <= conf_val <= 1.0):
            return False
        ttl_val = float(ttl_seconds)
        if not (math.isfinite(ttl_val) and ttl_val > 0.0):
            ttl_val = 3600.0
        role = prediction_role if prediction_role in ("advertised", "evidence_row") else "advertised"
        row_idx = (
            int(evidence_row_index)
            if role == "evidence_row"
            and isinstance(evidence_row_index, int)
            and not isinstance(evidence_row_index, bool)
            and evidence_row_index >= 0
            else None
        )
        created_dt = (
            datetime.fromtimestamp(float(created_at_epoch), tz=timezone.utc)
            if isinstance(created_at_epoch, (int, float))
            and not isinstance(created_at_epoch, bool)
            and math.isfinite(float(created_at_epoch))
            else datetime.now(timezone.utc)
        )
        expires_dt = created_dt + timedelta(seconds=ttl_val)
        cp_uuid: uuid.UUID | None = None
        if checkpoint_id:
            try:
                cp_uuid = uuid.UUID(str(checkpoint_id))
            except (TypeError, ValueError):
                cp_uuid = None
        action_val = (
            str(decision_action)[:64]
            if isinstance(decision_action, str) and decision_action.strip()
            else None
        )
        try:
            async with self.acquire() as conn:
                await conn.execute(
                    """
                    INSERT INTO core.tactical_predictions (
                        prediction_id, agent_id, checkpoint_id, prediction_role,
                        evidence_row_index, confidence, decision_action,
                        created_at, expires_at
                    )
                    VALUES (
                        $1,
                        $2,
                        (SELECT c.checkpoint_id FROM core.checkpoints c WHERE c.checkpoint_id = $3),
                        $4,
                        $5,
                        $6,
                        $7,
                        $8,
                        $9
                    )
                    ON CONFLICT (prediction_id) DO NOTHING
                    """,
                    str(prediction_id)[:128],
                    str(agent_id)[:255],
                    cp_uuid,
                    role,
                    row_idx,
                    conf_val,
                    action_val,
                    created_dt,
                    expires_dt,
                )
                return True
        except Exception as exc:
            logger.warning(
                "record_tactical_prediction failed for agent=%s prediction=%s: %s",
                agent_id,
                prediction_id,
                exc,
            )
            return False

    async def lookup_tactical_prediction(
        self,
        *,
        agent_id: str,
        prediction_id: str,
    ) -> dict[str, Any] | None:
        """Look up a durable tactical prediction owned by ``agent_id``.

        Returns None when unknown or owned by a different agent so another
        identity cannot probe or bind foreign prediction IDs. Database errors
        are logged and raised so callers never mistake a transient query failure
        for a missing prediction.
        """
        if not agent_id or not prediction_id:
            return None
        async with self.acquire() as conn:
            try:
                row = await conn.fetchrow(
                    """
                    SELECT prediction_id, agent_id, checkpoint_id, prediction_role,
                           evidence_row_index, confidence, decision_action,
                           created_at, expires_at, consumed_at, consumed_outcome_id,
                           (clock_timestamp() > expires_at) AS is_expired
                    FROM core.tactical_predictions
                    WHERE prediction_id = $1
                    """,
                    str(prediction_id),
                )
            except Exception as exc:
                logger.warning(
                    "lookup_tactical_prediction failed for agent=%s prediction=%s: %s",
                    agent_id,
                    prediction_id,
                    exc,
                )
                raise
        if row is None or str(row["agent_id"]) != str(agent_id):
            return None
        created_at = row["created_at"]
        expires_at = row["expires_at"]
        return {
            "prediction_id": str(row["prediction_id"]),
            "agent_id": str(row["agent_id"]),
            "checkpoint_id": str(row["checkpoint_id"]) if row["checkpoint_id"] is not None else None,
            "prediction_role": str(row["prediction_role"]),
            "evidence_row_index": row["evidence_row_index"],
            "confidence": float(row["confidence"]),
            "decision_action": row["decision_action"],
            "created_at_epoch": created_at.timestamp() if hasattr(created_at, "timestamp") else None,
            "created_at_iso": created_at.isoformat() if hasattr(created_at, "isoformat") else None,
            "expires_at_epoch": expires_at.timestamp() if hasattr(expires_at, "timestamp") else None,
            "consumed": row["consumed_at"] is not None,
            "consumed_outcome_id": (
                str(row["consumed_outcome_id"])
                if row["consumed_outcome_id"] is not None
                else None
            ),
            "expired": bool(row["is_expired"]),
        }

    async def mark_tactical_prediction_consumed(
        self,
        *,
        agent_id: str,
        prediction_id: str,
        outcome_id: str,
    ) -> bool:
        """Record durable consumption metadata after ``outcome_prediction_bindings`` commits."""
        if not agent_id or not prediction_id or not outcome_id:
            return False
        try:
            outcome_uuid = uuid.UUID(str(outcome_id))
        except (TypeError, ValueError):
            return False
        try:
            async with self.acquire() as conn:
                await conn.execute(
                    """
                    UPDATE core.tactical_predictions
                    SET consumed_at = COALESCE(consumed_at, clock_timestamp()),
                        consumed_outcome_id = COALESCE(consumed_outcome_id, $3)
                    WHERE agent_id = $1 AND prediction_id = $2
                    """,
                    str(agent_id),
                    str(prediction_id),
                    outcome_uuid,
                )
                return True
        except Exception as exc:
            logger.warning(
                "mark_tactical_prediction_consumed failed for %s/%s: %s",
                agent_id,
                prediction_id,
                exc,
            )
            return False

    async def prune_expired_tactical_predictions(
        self,
        *,
        retention_hours: float = 168.0,
    ) -> int:
        """Delete unconsumed expired tactical predictions older than ``retention_hours``."""
        seconds = max(0.0, float(retention_hours)) * 3600.0
        async with self.acquire() as conn:
            deleted = await conn.fetchval(
                """
                WITH pruned AS (
                    DELETE FROM core.tactical_predictions
                    WHERE consumed_at IS NULL
                      AND expires_at < clock_timestamp() - make_interval(secs => $1)
                    RETURNING 1
                )
                SELECT count(*) FROM pruned
                """,
                seconds,
            )
            return int(deleted or 0)
