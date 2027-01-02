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
    CheckpointReceipt, DEFAULT_ASSESSMENT_LEASE_SECONDS,
    checkpoint_digests, checkpoint_request_bytes,
)
from src.logging_utils import get_logger
from src.report_excerpt import make_report_excerpt

from .identity import CheckpointIdentityRefused

logger = get_logger(__name__)

# Distinct 32-bit advisory lock namespace ('CPAS' = checkpoint assessment)
# serializing per-identity assessment claim, reclaim, and predecessor checks.
_CHECKPOINT_ASSESSMENT_LOCK_NS = 0x43504153
_INT32_MOD = 2147483647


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
        initial_assessor: str | None = None,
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
        assessor_name = checked_assessor(initial_assessor) if initial_assessor is not None else None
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
                        "request_digest, accepted_attempt_id, report_excerpt, provenance, retry_safe) "
                        "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9::jsonb, $10) RETURNING *",
                        uuid.uuid4(), identity_id, stream["last_seq"] + 1, stream["last_checkpoint_id"],
                        key_digest, request_digest, attempt_uuid, excerpt, json.dumps(provenance.to_dict()),
                        retry_safe,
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
                    if assessor_name is not None:
                        await conn.execute(
                            "INSERT INTO assessment.checkpoint_deliveries "
                            "(checkpoint_id, assessor, status, attempt_generation) "
                            "VALUES ($1, $2, 'pending', 1) "
                            "ON CONFLICT (checkpoint_id, assessor) DO NOTHING",
                            row["checkpoint_id"],
                            assessor_name,
                        )
                    result = checkpoint_receipt(row, replayed=False, retry_safe=retry_safe)
            return result

    async def get_checkpoint_delivery(
        self,
        *,
        checkpoint_id: str,
        assessor: str,
        lease_seconds: float = DEFAULT_ASSESSMENT_LEASE_SECONDS,
    ) -> dict[str, Any] | None:
        """Read-only inspection of one checkpoint delivery, including lease expiry."""
        checkpoint = uuid.UUID(checkpoint_id)
        assessor = checked_assessor(assessor)
        if isinstance(lease_seconds, bool):
            raise ValueError("lease_seconds must be positive and finite")
        lease_val = float(lease_seconds)
        if not (math.isfinite(lease_val) and lease_val > 0.0):
            raise ValueError("lease_seconds must be positive and finite")
        async with self.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT checkpoint_id::text AS checkpoint_id,
                       assessor,
                       status,
                       started_at,
                       finished_at,
                       attempt_generation,
                       lease_expires_at,
                       -- Only post-095 deliveries (non-NULL lease_expires_at, which
                       -- guarantee core.agent_state.checkpoint_id linkage) are
                       -- eligible for keyed reclaim; pre-095 NULL-lease deliveries
                       -- stay non-reclaimable to prevent double-stepping unlinked state.
                       (
                           status = 'started'
                           AND lease_expires_at IS NOT NULL
                           AND lease_expires_at < clock_timestamp()
                       ) AS lease_expired
                FROM assessment.checkpoint_deliveries
                WHERE checkpoint_id = $1 AND assessor = $2
                """,
                checkpoint,
                assessor,
            )
        if row is None:
            return None
        return {
            "checkpoint_id": str(row["checkpoint_id"]),
            "assessor": str(row["assessor"]),
            "status": str(row["status"]),
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "attempt_generation": int(row["attempt_generation"]),
            "lease_expires_at": row["lease_expires_at"],
            "lease_expired": bool(row["lease_expired"]),
        }

    async def claim_checkpoint_assessment(
        self,
        *,
        checkpoint_id: str,
        assessor: str,
        lease_seconds: float = DEFAULT_ASSESSMENT_LEASE_SECONDS,
        allow_reclaim: bool = False,
    ) -> CheckpointAssessmentClaim:
        """Fenced assessment claim with optional lease-expired reclaim.

        Enforces per-identity predecessor ordering (no later ``seq`` overtakes
        an unresolved ``pending``/``started`` predecessor for the same
        ``assessor``), sets a monotonic ``attempt_generation`` and
        ``lease_expires_at``, and reports any already-persisted
        ``core.agent_state`` row for ``checkpoint_id`` on reclaim so the caller
        can reconcile without re-stepping ODE/EMA.
        """
        checkpoint = uuid.UUID(checkpoint_id)
        assessor = checked_assessor(assessor)
        if isinstance(lease_seconds, bool):
            raise ValueError("lease_seconds must be positive and finite")
        lease_val = float(lease_seconds)
        if not (math.isfinite(lease_val) and lease_val > 0.0):
            raise ValueError("lease_seconds must be positive and finite")
        token = uuid.uuid4()
        async with self.acquire() as conn:
            async with conn.transaction():
                cp_meta = await conn.fetchrow(
                    "SELECT identity_id, seq FROM core.checkpoints WHERE checkpoint_id = $1",
                    checkpoint,
                )
                if cp_meta is not None:
                    lock_key = int(cp_meta["identity_id"]) % _INT32_MOD
                    await conn.execute(
                        "SELECT pg_advisory_xact_lock($1, $2)",
                        _CHECKPOINT_ASSESSMENT_LOCK_NS,
                        lock_key,
                    )
                await conn.execute(
                    "INSERT INTO assessment.checkpoint_deliveries (checkpoint_id, assessor) "
                    "VALUES ($1, $2) ON CONFLICT (checkpoint_id, assessor) DO NOTHING",
                    checkpoint, assessor,
                )
                row = await conn.fetchrow(
                    """
                    SELECT *,
                           -- Only post-095 deliveries (non-NULL lease_expires_at) may
                           -- be reclaimed; pre-095 rows (NULL lease_expires_at) lack
                           -- core.agent_state.checkpoint_id linkage and never reclaim.
                           (
                               status = 'started'
                               AND lease_expires_at IS NOT NULL
                               AND lease_expires_at < clock_timestamp()
                           ) AS lease_expired
                    FROM assessment.checkpoint_deliveries
                    WHERE checkpoint_id = $1 AND assessor = $2
                    FOR UPDATE
                    """,
                    checkpoint, assessor,
                )
                status = str(row["status"])
                generation = int(row["attempt_generation"])
                can_claim_pending = status == "pending"
                can_reclaim_started = (
                    bool(allow_reclaim)
                    and status == "started"
                    and bool(row["lease_expired"])
                )
                find_existing_state = getattr(self, "find_agent_state_id_for_checkpoint", None)
                cp_identity_id = int(cp_meta["identity_id"]) if cp_meta is not None else None
                reconciled_predecessor_state = False

                if (can_claim_pending or can_reclaim_started) and cp_meta is not None:
                    # Handle expired earlier deliveries before overtake blocking:
                    # - Any expired predecessor whose core.agent_state already committed
                    #   is finalized to 'completed' (preserving committed state).
                    # - Expired KEYLESS predecessors (retry_safe=FALSE) OR pre-095 legacy
                    #   unlinked deliveries (lease_expires_at IS NULL) without committed
                    #   state cannot be safely reclaimed, so they retire to 'failed' after
                    #   the 90 s window rather than permanently bricking the identity.
                    # - Expired post-095 KEYED predecessors (retry_safe=TRUE and non-NULL
                    #   lease_expires_at) without committed state are NEVER retired to
                    #   'failed' by a later checkpoint; they remain reclaimable by their
                    #   original idempotency_key and keep blocking later checkpoints.
                    expired_preds = await conn.fetch(
                        """
                        SELECT d.checkpoint_id, c.retry_safe, d.lease_expires_at
                        FROM core.checkpoints c
                        JOIN assessment.checkpoint_deliveries d
                          ON d.checkpoint_id = c.checkpoint_id
                         AND d.assessor = $3
                        WHERE c.identity_id = $1
                          AND c.seq < $2
                          AND (
                              (
                                  d.status = 'started'
                                  AND COALESCE(
                                      d.lease_expires_at,
                                      d.started_at + make_interval(secs => $4)
                                  ) < clock_timestamp()
                              )
                              OR (
                                  d.status = 'pending'
                                  AND c.retry_safe = FALSE
                                  AND c.recorded_at < clock_timestamp() - make_interval(secs => $4)
                              )
                          )
                        ORDER BY c.seq ASC
                        FOR UPDATE OF d
                        """,
                        cp_meta["identity_id"],
                        cp_meta["seq"],
                        assessor,
                        lease_val,
                    )
                    for pred in expired_preds:
                        pred_cp = pred["checkpoint_id"]
                        pred_state_id = (
                            await find_existing_state(conn, pred_cp, identity_id=cp_identity_id)
                            if callable(find_existing_state)
                            else None
                        )
                        retire_token = uuid.uuid4()
                        if pred_state_id is not None:
                            await conn.execute(
                                """
                                UPDATE assessment.checkpoint_deliveries
                                SET status = 'completed',
                                    claim_token = COALESCE(claim_token, $3),
                                    started_at = COALESCE(started_at, clock_timestamp()),
                                    finished_at = clock_timestamp()
                                WHERE checkpoint_id = $1
                                  AND assessor = $2
                                  AND status IN ('pending', 'started')
                                """,
                                pred_cp,
                                assessor,
                                retire_token,
                            )
                            reconciled_predecessor_state = True
                        elif (not bool(pred["retry_safe"])) or (pred["lease_expires_at"] is None):
                            await conn.execute(
                                """
                                UPDATE assessment.checkpoint_deliveries
                                SET status = 'failed',
                                    claim_token = COALESCE(claim_token, $3),
                                    started_at = COALESCE(started_at, clock_timestamp()),
                                    finished_at = clock_timestamp()
                                WHERE checkpoint_id = $1
                                  AND assessor = $2
                                  AND status IN ('pending', 'started')
                                """,
                                pred_cp,
                                assessor,
                                retire_token,
                            )

                    predecessor_seq = await conn.fetchval(
                        """
                        SELECT MIN(c.seq)
                        FROM core.checkpoints c
                        JOIN assessment.checkpoint_deliveries d
                          ON d.checkpoint_id = c.checkpoint_id
                         AND d.assessor = $3
                        WHERE c.identity_id = $1
                          AND c.seq < $2
                          AND d.status IN ('pending', 'started')
                        """,
                        cp_meta["identity_id"],
                        cp_meta["seq"],
                        assessor,
                    )
                    if predecessor_seq is not None:
                        return CheckpointAssessmentClaim(
                            checkpoint_id,
                            assessor,
                            status,
                            None,
                            False,
                            attempt_generation=generation,
                            lease_expires_at=row["lease_expires_at"],
                            reclaimed=False,
                            existing_state_id=None,
                            blocked_by_predecessor_seq=int(predecessor_seq),
                            reconciled_predecessor_state=reconciled_predecessor_state,
                        )

                if can_claim_pending:
                    existing_state_id = (
                        await find_existing_state(conn, checkpoint, identity_id=cp_identity_id)
                        if callable(find_existing_state)
                        else None
                    )
                    updated = await conn.fetchrow(
                        """
                        UPDATE assessment.checkpoint_deliveries
                        SET status = 'started',
                            claim_token = $3,
                            started_at = clock_timestamp(),
                            finished_at = NULL,
                            attempt_generation = 1,
                            lease_expires_at = clock_timestamp() + make_interval(secs => $4)
                        WHERE checkpoint_id = $1
                          AND assessor = $2
                          AND status = 'pending'
                        RETURNING *
                        """,
                        checkpoint, assessor, token, lease_val,
                    )
                    if updated is not None:
                        return CheckpointAssessmentClaim(
                            checkpoint_id,
                            assessor,
                            str(updated["status"]),
                            str(updated["claim_token"]),
                            True,
                            attempt_generation=int(updated["attempt_generation"]),
                            lease_expires_at=updated["lease_expires_at"],
                            reclaimed=False,
                            existing_state_id=int(existing_state_id) if existing_state_id is not None else None,
                            reconciled_predecessor_state=reconciled_predecessor_state,
                        )
                elif can_reclaim_started:
                    existing_state_id = (
                        await find_existing_state(conn, checkpoint, identity_id=cp_identity_id)
                        if callable(find_existing_state)
                        else None
                    )
                    updated = await conn.fetchrow(
                        """
                        UPDATE assessment.checkpoint_deliveries
                        SET status = 'started',
                            claim_token = $3,
                            started_at = clock_timestamp(),
                            finished_at = NULL,
                            attempt_generation = attempt_generation + 1,
                            lease_expires_at = clock_timestamp() + make_interval(secs => $4)
                        WHERE checkpoint_id = $1
                          AND assessor = $2
                          AND status = 'started'
                          AND attempt_generation = $5
                        RETURNING *
                        """,
                        checkpoint, assessor, token, lease_val, generation,
                    )
                    if updated is not None:
                        return CheckpointAssessmentClaim(
                            checkpoint_id,
                            assessor,
                            str(updated["status"]),
                            str(updated["claim_token"]),
                            True,
                            attempt_generation=int(updated["attempt_generation"]),
                            lease_expires_at=updated["lease_expires_at"],
                            reclaimed=True,
                            existing_state_id=int(existing_state_id) if existing_state_id is not None else None,
                            reconciled_predecessor_state=reconciled_predecessor_state,
                        )

                return CheckpointAssessmentClaim(
                    checkpoint_id,
                    assessor,
                    status,
                    None,
                    False,
                    attempt_generation=generation,
                    lease_expires_at=row["lease_expires_at"],
                    reclaimed=False,
                    existing_state_id=None,
                )

    async def commit_checkpoint_assessment(
        self,
        *,
        checkpoint_id: str,
        assessor: str,
        claim_token: str,
        expected_generation: int,
        state_row: dict[str, Any],
        prediction: dict[str, Any] | None = None,
        pause_effect: dict[str, Any] | None = None,
        update_count_effect: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Atomically fence and commit state row, optional advertised prediction, pause/update-count accounting, and delivery completion.

        Locks ``assessment.checkpoint_deliveries`` under ``(checkpoint_id, assessor)``
        FIRST; if ``claim_token``, ``attempt_generation``, or ``status='started'``
        do not match, returns ``fenced=True`` without touching ``core.agents``,
        ``core.identities``, ``core.agent_state``, or ``core.tactical_predictions``.
        """
        if type(expected_generation) is not int or expected_generation < 1:
            raise ValueError("expected_generation must be a positive integer")
        checkpoint, token = uuid.UUID(checkpoint_id), uuid.UUID(claim_token)
        assessor = checked_assessor(assessor)
        insert_state = getattr(self, "insert_agent_state_in_tx", None)
        find_state = getattr(self, "find_agent_state_id_for_checkpoint", None)
        pause_in_tx = getattr(self, "pause_agent_with_token_in_tx", None)
        inc_count_in_tx = getattr(self, "increment_update_count_in_tx", None)
        if not callable(insert_state):
            raise RuntimeError("commit_checkpoint_assessment requires StateMixin.insert_agent_state_in_tx")

        async with self.acquire() as conn:
            tx = conn.transaction()
            await tx.start()
            try:
                delivery = await conn.fetchrow(
                    """
                    SELECT status, claim_token, attempt_generation
                    FROM assessment.checkpoint_deliveries
                    WHERE checkpoint_id = $1 AND assessor = $2
                    FOR UPDATE
                    """,
                    checkpoint,
                    assessor,
                )
                if delivery is None:
                    await tx.rollback()
                    return {"committed": False, "fenced": True, "state_id": None, "prediction_id": None}
                token_matches = delivery["claim_token"] is not None and str(delivery["claim_token"]) == str(token)
                gen_matches = int(delivery["attempt_generation"]) == expected_generation
                if token_matches and gen_matches and delivery["status"] == "completed":
                    existing_sid = (
                        await find_state(conn, checkpoint, identity_id=state_row["identity_id"])
                        if callable(find_state)
                        else None
                    )
                    existing_pid = None
                    if prediction is not None and prediction.get("agent_id"):
                        existing_pid = await conn.fetchval(
                            """
                            SELECT prediction_id FROM core.tactical_predictions
                            WHERE agent_id = $1 AND checkpoint_id = $2 AND prediction_role = 'advertised'
                            ORDER BY created_at ASC LIMIT 1
                            """,
                            str(prediction["agent_id"]),
                            checkpoint,
                        )
                    await tx.commit()
                    return {
                        "committed": True,
                        "fenced": False,
                        "state_id": int(existing_sid) if existing_sid is not None else None,
                        "prediction_id": str(existing_pid) if existing_pid else None,
                    }
                if not (token_matches and gen_matches and delivery["status"] == "started"):
                    await tx.rollback()
                    return {"committed": False, "fenced": True, "state_id": None, "prediction_id": None}

                # Acquire lifecycle locks (core.agents -> core.identities) BEFORE
                # core.agent_state INSERT takes an FK key-share lock on identities,
                # matching accept_checkpoint's deadlock-free lock order.
                pause_result: dict[str, Any] | None = None
                if isinstance(pause_effect, dict) and callable(pause_in_tx):
                    pause_result = await pause_in_tx(
                        conn,
                        str(pause_effect["agent_id"]),
                        pause_token=str(pause_effect["pause_token"]),
                        lifecycle_event=dict(pause_effect["lifecycle_event"]),
                    )
                total_updates: int | None = None
                if isinstance(update_count_effect, dict) and callable(inc_count_in_tx):
                    total_updates = await inc_count_in_tx(
                        conn,
                        str(update_count_effect["agent_id"]),
                        extra_metadata=update_count_effect.get("extra_metadata"),
                    )

                # Reflect any durable pause committed above inside the persisted
                # eisv_telemetry.enforcement block BEFORE writing core.agent_state
                # so stored telemetry never contradicts the committed pause state.
                persisted_state_json = state_row.get("state_json")
                if isinstance(pause_result, dict) and isinstance(persisted_state_json, dict):
                    durable_applied = bool(pause_result.get("applied"))
                    reused_gen = False
                    if (
                        not durable_applied
                        and pause_result.get("reason") == "already_paused_different_generation"
                        and isinstance(pause_result.get("current_pause_token"), str)
                        and pause_result["current_pause_token"].strip()
                    ):
                        durable_applied = True
                        reused_gen = True
                    if durable_applied:
                        from src.cold_start_risk_confirmation import (
                            CIRCUIT_BREAKER_DURABLE_EFFECT,
                            CIRCUIT_BREAKER_REUSED_DURABLE_EFFECT,
                        )

                        ev = pause_effect.get("lifecycle_event") if isinstance(pause_effect, dict) else {}
                        persisted_state_json = dict(persisted_state_json)
                        telemetry = persisted_state_json.get("eisv_telemetry")
                        if isinstance(telemetry, dict):
                            telemetry = dict(telemetry)
                            enf = dict(telemetry.get("enforcement") or {})
                            enf.update({
                                "applied": True,
                                "actor": "agent_loop_detection",
                                "effect": (
                                    CIRCUIT_BREAKER_REUSED_DURABLE_EFFECT
                                    if reused_gen
                                    else CIRCUIT_BREAKER_DURABLE_EFFECT
                                ),
                                "actuation_id": (ev or {}).get("actuation_id"),
                                "applied_at": (ev or {}).get("timestamp") or pause_effect.get("pause_token"),
                                "durable": True,
                            })
                            if reused_gen:
                                enf["reused_pause_generation"] = True
                            telemetry["enforcement"] = enf
                            persisted_state_json["eisv_telemetry"] = telemetry

                state_id = await insert_state(
                    conn,
                    identity_id=state_row["identity_id"],
                    entropy=state_row["entropy"],
                    integrity=state_row["integrity"],
                    void=state_row["void"],
                    regime=state_row["regime"],
                    coherence=state_row["coherence"],
                    state_json=persisted_state_json,
                    risk_score=state_row.get("risk_score"),
                    epistemic_class=state_row.get("epistemic_class"),
                    checkpoint_id=checkpoint_id,
                )

                canonical_pid: str | None = None
                if isinstance(prediction, dict) and prediction.get("prediction_id") and prediction.get("agent_id"):
                    conf_val = float(prediction["confidence"])
                    if math.isfinite(conf_val) and 0.0 <= conf_val <= 1.0:
                        ttl_val = float(prediction.get("ttl_seconds", 3600.0))
                        if not (math.isfinite(ttl_val) and ttl_val > 0.0):
                            ttl_val = 3600.0
                        created_epoch = prediction.get("created_at_epoch")
                        created_dt = (
                            datetime.fromtimestamp(float(created_epoch), tz=timezone.utc)
                            if isinstance(created_epoch, (int, float))
                            and not isinstance(created_epoch, bool)
                            and math.isfinite(float(created_epoch))
                            else datetime.now(timezone.utc)
                        )
                        expires_dt = created_dt + timedelta(seconds=ttl_val)
                        action_raw = prediction.get("decision_action")
                        action_val = (
                            str(action_raw)[:64]
                            if isinstance(action_raw, str) and action_raw.strip()
                            else None
                        )
                        inserted_pid = await conn.fetchval(
                            """
                            INSERT INTO core.tactical_predictions (
                                prediction_id, agent_id, checkpoint_id, prediction_role,
                                evidence_row_index, confidence, decision_action,
                                created_at, expires_at
                            )
                            VALUES ($1, $2, $3, 'advertised', NULL, $4, $5, $6, $7)
                            ON CONFLICT DO NOTHING
                            RETURNING prediction_id
                            """,
                            str(prediction["prediction_id"])[:128],
                            str(prediction["agent_id"])[:255],
                            checkpoint,
                            conf_val,
                            action_val,
                            created_dt,
                            expires_dt,
                        )
                        if inserted_pid is not None:
                            canonical_pid = str(inserted_pid)
                        else:
                            existing_pid = await conn.fetchval(
                                """
                                SELECT prediction_id FROM core.tactical_predictions
                                WHERE agent_id = $1 AND checkpoint_id = $2 AND prediction_role = 'advertised'
                                ORDER BY created_at ASC LIMIT 1
                                """,
                                str(prediction["agent_id"])[:255],
                                checkpoint,
                            )
                            canonical_pid = str(existing_pid) if existing_pid is not None else str(prediction["prediction_id"])

                updated = await conn.fetchrow(
                    """
                    UPDATE assessment.checkpoint_deliveries
                    SET status = 'completed', finished_at = clock_timestamp()
                    WHERE checkpoint_id = $1
                      AND assessor = $2
                      AND claim_token = $3
                      AND attempt_generation = $4
                      AND status = 'started'
                    RETURNING status
                    """,
                    checkpoint,
                    assessor,
                    token,
                    expected_generation,
                )
                if updated is None:
                    await tx.rollback()
                    return {"committed": False, "fenced": True, "state_id": None, "prediction_id": None}
                await tx.commit()
                return {
                    "committed": True,
                    "fenced": False,
                    "state_id": int(state_id) if state_id is not None else None,
                    "prediction_id": canonical_pid,
                    "pause_result": pause_result,
                    "total_updates": total_updates,
                }
            except BaseException:
                try:
                    await tx.rollback()
                except Exception:
                    pass
                raise

    async def finish_checkpoint_assessment(
        self,
        *,
        checkpoint_id: str,
        assessor: str,
        claim_token: str,
        status: str,
        expected_generation: int | None = None,
    ) -> bool:
        """Record execution return/failure, fenced by claim_token and attempt_generation."""
        if status not in {"completed", "failed"}:
            raise ValueError("assessment terminal status must be completed or failed")
        if expected_generation is not None and (
            type(expected_generation) is not int or expected_generation < 1
        ):
            raise ValueError("expected_generation must be a positive integer")
        checkpoint, token = uuid.UUID(checkpoint_id), uuid.UUID(claim_token)
        assessor = checked_assessor(assessor)
        async with self.acquire() as conn:
            if expected_generation is not None:
                row = await conn.fetchrow(
                    "UPDATE assessment.checkpoint_deliveries "
                    "SET status = $4, finished_at = clock_timestamp() "
                    "WHERE checkpoint_id = $1 AND assessor = $2 AND claim_token = $3 "
                    "AND status = 'started' AND attempt_generation = $5 "
                    "RETURNING status",
                    checkpoint, assessor, token, status, expected_generation,
                )
                if row is not None:
                    return True
                return bool(await conn.fetchval(
                    "SELECT EXISTS(SELECT 1 FROM assessment.checkpoint_deliveries "
                    "WHERE checkpoint_id = $1 AND assessor = $2 AND claim_token = $3 "
                    "AND status = $4 AND attempt_generation = $5)",
                    checkpoint, assessor, token, status, expected_generation,
                ))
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
                    ON CONFLICT DO NOTHING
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

    async def get_checkpoint_advertised_prediction(
        self,
        *,
        agent_id: str,
        checkpoint_id: str,
    ) -> dict[str, Any] | None:
        """Look up the advertised tactical prediction for one agent's checkpoint."""
        if not agent_id or not checkpoint_id:
            return None
        cp_uuid = uuid.UUID(str(checkpoint_id))
        async with self.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT prediction_id, agent_id, checkpoint_id, prediction_role,
                       confidence, decision_action, created_at, expires_at,
                       consumed_at, consumed_outcome_id,
                       (clock_timestamp() > expires_at) AS is_expired
                FROM core.tactical_predictions
                WHERE agent_id = $1
                  AND checkpoint_id = $2
                  AND prediction_role = 'advertised'
                ORDER BY created_at ASC
                LIMIT 1
                """,
                str(agent_id),
                cp_uuid,
            )
        if row is None:
            return None
        created_at = row["created_at"]
        expires_at = row["expires_at"]
        return {
            "prediction_id": str(row["prediction_id"]),
            "agent_id": str(row["agent_id"]),
            "checkpoint_id": str(row["checkpoint_id"]) if row["checkpoint_id"] is not None else None,
            "prediction_role": str(row["prediction_role"]),
            "confidence": float(row["confidence"]),
            "decision_action": row["decision_action"],
            "created_at_iso": created_at.isoformat() if hasattr(created_at, "isoformat") else None,
            "expires_at_iso": expires_at.isoformat() if hasattr(expires_at, "isoformat") else None,
            "consumed": row["consumed_at"] is not None,
            "expired": bool(row["is_expired"]),
        }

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
