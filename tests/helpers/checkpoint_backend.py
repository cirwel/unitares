"""Opt-in storage acknowledgements for handler tests that perform real check-ins."""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from src.checkpoints import CheckpointAssessmentClaim, CheckpointReceipt
from src.db.base import IdentityRecord


@pytest.fixture
def durable_checkpoint_backend(_isolate_db_backend):
    """Model only identity write/read and unkeyed checkpoint delivery storage.

    Admission, the checkpoint callback, estimator execution and response shaping
    remain real. Unlike the default no-op DB, a successful identity write is
    readable and checkpoint operations acknowledge with the actual frozen types.
    Keyed replay/conflict and transaction semantics have dedicated storage tests.
    """
    db = _isolate_db_backend
    identities = {}
    session_bindings = {}
    streams = {}
    receipts = {}
    claims = {}

    from src.db.mixins.session import SESSION_UNBOUND_TOMBSTONE_UUID

    def _binding_is_live(row, now):
        exp = row.get("expires_at")
        return exp is None or exp > now

    def _binding_is_tombstone(row):
        return str(row.get("agent_uuid") or "") == SESSION_UNBOUND_TOMBSTONE_UUID

    async def upsert_session_binding(
        session_key,
        agent_uuid,
        *,
        public_agent_id=None,
        display_agent_id=None,
        api_key_hash=None,
        spawn_reason=None,
        bind_ip_ua=None,
        trajectory_required=False,
        expires_at=None,
        mint_guard=False,
        respect_tombstone=False,
        agent_label=None,
        expected_agent_uuid=None,
        expected_bound_at=None,
    ):
        if (expected_agent_uuid is None) != (expected_bound_at is None):
            raise ValueError(
                "expected_agent_uuid and expected_bound_at must both be set"
            )
        parsed_expected_bound_at = expected_bound_at
        if isinstance(parsed_expected_bound_at, str):
            dt = datetime.fromisoformat(parsed_expected_bound_at.replace("Z", "+00:00"))
            parsed_expected_bound_at = (
                dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
            )
        now = datetime.now(timezone.utc)
        existing = session_bindings.get(session_key)
        if expected_agent_uuid is not None:
            if (
                existing is None
                or not _binding_is_live(existing, now)
                or existing["agent_uuid"] != expected_agent_uuid
                or existing.get("bound_at") != parsed_expected_bound_at
            ):
                return "blocked" if mint_guard else None
            if mint_guard and existing["agent_uuid"] != agent_uuid:
                return "blocked"
        if existing is not None:
            live = _binding_is_live(existing, now)
            is_tomb = _binding_is_tombstone(existing)
            if mint_guard and live and existing["agent_uuid"] != agent_uuid:
                if respect_tombstone or not is_tomb:
                    return "blocked"
            same_live = live and not is_tomb and existing["agent_uuid"] == agent_uuid
            session_bindings[session_key] = {
                "session_key": session_key,
                "agent_uuid": agent_uuid,
                "public_agent_id": public_agent_id,
                "display_agent_id": display_agent_id,
                "api_key_hash": api_key_hash,
                "spawn_reason": (
                    spawn_reason if spawn_reason is not None else existing["spawn_reason"]
                ) if same_live else spawn_reason,
                "bind_ip_ua": (
                    bind_ip_ua if bind_ip_ua is not None else existing["bind_ip_ua"]
                ) if same_live else bind_ip_ua,
                "trajectory_required": trajectory_required,
                "bind_count": existing["bind_count"] + 1,
                "bound_at": now if (bind_ip_ua is not None or not same_live) else existing["bound_at"],
                "expires_at": expires_at,
                "agent_label": (
                    agent_label if agent_label is not None else existing["agent_label"]
                ) if same_live else agent_label,
            }
            try:
                from src.cache.session_cache import record_observed_pg_binding
                record_observed_pg_binding(
                    session_key, agent_uuid, session_bindings[session_key]["bound_at"],
                )
            except Exception:
                pass
            return "updated"
        session_bindings[session_key] = {
            "session_key": session_key,
            "agent_uuid": agent_uuid,
            "public_agent_id": public_agent_id,
            "display_agent_id": display_agent_id,
            "api_key_hash": api_key_hash,
            "spawn_reason": spawn_reason,
            "bind_ip_ua": bind_ip_ua,
            "trajectory_required": trajectory_required,
            "bind_count": 1,
            "bound_at": now,
            "expires_at": expires_at,
            "agent_label": agent_label,
        }
        try:
            from src.cache.session_cache import record_observed_pg_binding
            record_observed_pg_binding(
                session_key, agent_uuid, session_bindings[session_key]["bound_at"],
            )
        except Exception:
            pass
        return "inserted"

    async def get_session_binding(session_key, *, include_tombstone=False):
        row = session_bindings.get(session_key)
        if row is None or not _binding_is_live(row, datetime.now(timezone.utc)):
            return None
        if _binding_is_tombstone(row):
            if include_tombstone:
                return {
                    "session_key": session_key,
                    "agent_uuid": SESSION_UNBOUND_TOMBSTONE_UUID,
                    "tombstone": True,
                    "bound_at": row.get("bound_at"),
                    "expires_at": row.get("expires_at"),
                }
            return None
        return dict(row)

    async def delete_session_binding(
        session_key,
        *,
        expected_agent_uuid=None,
        expected_bound_at=None,
        tombstone_ttl_seconds=None,
    ):
        existing = session_bindings.get(session_key)
        now = datetime.now(timezone.utc)
        if tombstone_ttl_seconds is not None:
            ttl_secs = max(1, int(tombstone_ttl_seconds))
            if expected_agent_uuid is not None and expected_bound_at is not None:
                if existing is None:
                    return False
                parsed_dt = (
                    expected_bound_at.replace(tzinfo=timezone.utc)
                    if getattr(expected_bound_at, "tzinfo", None) is None
                    else expected_bound_at.astimezone(timezone.utc)
                )
                if (
                    existing.get("agent_uuid") != expected_agent_uuid
                    or existing.get("bound_at") != parsed_dt
                ):
                    return False
            else:
                parsed_dt = None
            session_bindings[session_key] = {
                "session_key": session_key,
                "agent_uuid": SESSION_UNBOUND_TOMBSTONE_UUID,
                "public_agent_id": None,
                "display_agent_id": None,
                "api_key_hash": None,
                "spawn_reason": None,
                "bind_ip_ua": None,
                "trajectory_required": False,
                "bind_count": existing["bind_count"] if existing else 1,
                "bound_at": now,
                "expires_at": now + timedelta(seconds=ttl_secs),
                "agent_label": None,
            }
            try:
                from src.cache.session_cache import (
                    clear_observed_pg_binding,
                    get_observed_pg_binding,
                )
                if expected_agent_uuid is not None and parsed_dt is not None:
                    if get_observed_pg_binding(session_key) == (
                        str(expected_agent_uuid),
                        parsed_dt,
                    ):
                        clear_observed_pg_binding(session_key)
                else:
                    clear_observed_pg_binding(session_key)
            except Exception:
                pass
            return True
        if existing is None:
            return False
        if expected_agent_uuid is not None and expected_bound_at is not None:
            parsed_dt = (
                expected_bound_at.replace(tzinfo=timezone.utc)
                if getattr(expected_bound_at, "tzinfo", None) is None
                else expected_bound_at.astimezone(timezone.utc)
            )
            if (
                existing.get("agent_uuid") != expected_agent_uuid
                or existing.get("bound_at") != parsed_dt
            ):
                return False
            session_bindings.pop(session_key, None)
            try:
                from src.cache.session_cache import (
                    clear_observed_pg_binding,
                    get_observed_pg_binding,
                )
                if get_observed_pg_binding(session_key) == (
                    str(expected_agent_uuid),
                    parsed_dt,
                ):
                    clear_observed_pg_binding(session_key)
            except Exception:
                pass
            return True
        removed = session_bindings.pop(session_key, None) is not None
        if removed:
            try:
                from src.cache.session_cache import clear_observed_pg_binding
                clear_observed_pg_binding(session_key)
            except Exception:
                pass
        return removed

    async def get_session_bindings_by_agent(agent_uuid):
        now = datetime.now(timezone.utc)
        return [
            dict(row)
            for row in session_bindings.values()
            if (
                not _binding_is_tombstone(row)
                and row["agent_uuid"] == agent_uuid
                and _binding_is_live(row, now)
            )
        ]

    async def upsert_identity(
        agent_id, api_key_hash, parent_agent_id=None, spawn_reason=None,
        metadata=None, created_at=None,
    ):
        now = datetime.now(timezone.utc)
        row = identities.get(agent_id)
        if row is None:
            row = IdentityRecord(
                identity_id=len(identities) + 1, agent_id=agent_id,
                api_key_hash=api_key_hash, created_at=created_at or now,
                updated_at=now, parent_agent_id=parent_agent_id,
                spawn_reason=spawn_reason, metadata=dict(metadata or {}),
            )
            identities[agent_id] = row
        else:
            row.updated_at = now
            row.metadata.update(metadata or {})
        return row.identity_id

    async def accept_checkpoint(
        *, agent_id, identity_id, idempotency_key, request_payload,
        report_excerpt, provenance, attempt_id,
    ):
        identity = identities[agent_id]
        assert identity.identity_id == identity_id and identity.status == "active"
        assert idempotency_key is None, "This handler fixture models only unkeyed calls"
        assert isinstance(request_payload, bytes)
        previous = streams.get(identity_id)
        receipt = CheckpointReceipt(
            checkpoint_id=str(uuid4()), identity_id=identity_id,
            seq=previous.seq + 1 if previous else 1,
            prev_checkpoint_id=previous.checkpoint_id if previous else None,
            recorded_at=datetime.now(timezone.utc), accepted_attempt_id=attempt_id,
            replayed=False, retry_safe=False,
        )
        streams[identity_id] = receipt
        receipts[receipt.checkpoint_id] = receipt
        return receipt

    async def claim_assessment(*, checkpoint_id, assessor):
        assert checkpoint_id in receipts and checkpoint_id not in claims
        claim = CheckpointAssessmentClaim(
            checkpoint_id=checkpoint_id, assessor=assessor, status="started",
            claim_token=str(uuid4()), claimed=True,
        )
        claims[checkpoint_id] = claim
        return claim

    async def list_identity_checkpoints(identity_id, *, limit):
        rows = sorted(
            (r for r in receipts.values() if r.identity_id == identity_id),
            key=lambda r: r.seq, reverse=True,
        )
        return [{
            "checkpoint_id": r.checkpoint_id, "seq": r.seq,
            "prev_checkpoint_id": r.prev_checkpoint_id, "recorded_at": r.recorded_at,
            "report_excerpt": None, "provenance": {},
        } for r in rows[:limit]]

    async def finish_assessment(*, checkpoint_id, assessor, claim_token, status):
        claim = claims[checkpoint_id]
        assert (assessor, claim_token) == (claim.assessor, claim.claim_token)
        assert status in {"completed", "failed"}
        return True

    db.upsert_identity.side_effect = upsert_identity
    db.get_identity.side_effect = identities.get
    db.get_identity_by_id.side_effect = lambda identity_id: next(
        (row for row in identities.values() if row.identity_id == identity_id), None,
    )
    db.upsert_session_binding.side_effect = upsert_session_binding
    db.get_session_binding.side_effect = get_session_binding
    db.delete_session_binding.side_effect = delete_session_binding
    db.get_session_bindings_by_agent.side_effect = get_session_bindings_by_agent
    db.accept_checkpoint.side_effect = accept_checkpoint
    db.claim_checkpoint_assessment.side_effect = claim_assessment
    db.finish_checkpoint_assessment.side_effect = finish_assessment
    db.list_identity_checkpoints.side_effect = list_identity_checkpoints
    return db
