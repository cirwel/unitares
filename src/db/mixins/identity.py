"""Identity operations mixin for PostgresBackend."""

from __future__ import annotations

import json
from typing import Any, Dict, List, Literal, Optional

from ..base import IdentityRecord
from src.logging_utils import get_logger

logger = get_logger(__name__)


# Migration 093 orders both registry tables at commit. Keep the version in
# the identity SELECT so paging and single-row reads use the same snapshot.
_REGISTRY_IDENTITY_SQL = """
    SELECT i.identity_id, i.agent_id, i.api_key_hash, i.created_at, i.updated_at,
           i.status, i.parent_agent_id, i.spawn_reason, i.disabled_at, i.last_activity_at, i.metadata,
           COALESCE(rv.version, 0) AS registry_version
      FROM core.identities i
      LEFT JOIN core.registry_versions rv ON rv.agent_id = i.agent_id
"""


class ArchivedPausePending(RuntimeError):
    """The archived pause cannot be restored or verified as released."""


def _archive_resume_status(agent_id: str, row) -> str:
    """Classify the latest pause under the same locks as the archive write."""
    token = row.get("pause_token")
    if token is None and row["agent_status"] == "paused":
        raise ArchivedPausePending(agent_id)
    if token is not None and not token.strip():
        raise ArchivedPausePending(agent_id)
    events = row.get("events")
    if isinstance(events, str):
        events = json.loads(events)
    released = False
    for event in reversed(events if isinstance(events, list) else []):
        if not isinstance(event, dict):
            if token is not None:
                raise ArchivedPausePending(agent_id)
            continue
        kind = event.get("event")
        if kind == "paused":
            if not token or event.get("timestamp") != token:
                raise ArchivedPausePending(agent_id)
            return "active" if released else "paused"
        if kind in ("resumed", "operator_resumed", "quick_resumed", "safety_net_resumed",
                    "pause_auto_expired", "pause_metadata_reconciled"):
            if token is None:
                return "active"
            if event.get("pause_token", token) != token:
                raise ArchivedPausePending(agent_id)
            released = True
    if token is not None:
        raise ArchivedPausePending(agent_id)
    return "active"


class CheckpointIdentityRefused(ValueError):
    """A new checkpoint cannot be accepted under this durable lifecycle state."""

    def __init__(
        self,
        reason: str,
        *,
        agent_status: Optional[str] = None,
        identity_status: Optional[str] = None,
    ) -> None:
        self.reason = reason
        self.agent_status = agent_status
        self.identity_status = identity_status
        super().__init__(f"Checkpoint identity admission refused: {reason}")


class IdentityMixin:
    """Identity CRUD operations."""

    async def verify_checkpoint_identity_scope(
        self, conn, agent_id: str, identity_id: int,
    ) -> None:
        """Check attributed scope for both receipt reads and new acceptance.

        Receipt replay may read an inactive identity's prior record, so this
        check deliberately imposes no lifecycle gate. The new-acceptance path
        separately locks and checks lifecycle before inserting a checkpoint.
        """
        if type(identity_id) is not int or identity_id <= 0:
            raise CheckpointIdentityRefused("identity_scope_mismatch")
        stored_identity_id = await conn.fetchval(
            "SELECT identity_id FROM core.identities WHERE agent_id = $1",
            agent_id,
        )
        if stored_identity_id is None:
            raise CheckpointIdentityRefused("durable_identity_missing")
        if stored_identity_id != identity_id:
            raise CheckpointIdentityRefused("identity_scope_mismatch")

    async def lock_active_checkpoint_identity(self, conn, agent_id: str) -> int:
        """Lock and validate identity inside the caller's acceptance transaction.

        The caller must already hold a transaction on ``conn`` and retain it
        through the checkpoint insert. Match the pause/resume writers' joined
        row-lock order so acceptance and lifecycle transitions serialize. Both
        durable copies must exist, agree, and be active; this operation never
        repairs or resumes lifecycle state. Receipt replay is a read and must
        be resolved before invoking this new-acceptance gate.
        """
        row = await conn.fetchrow(
            """
            SELECT a.status AS agent_status,
                   i.status AS identity_status,
                   i.identity_id
              FROM core.agents a
              JOIN core.identities i ON i.agent_id = a.id
             WHERE a.id = $1
             FOR UPDATE OF a, i
            """,
            agent_id,
        )
        if row is None:
            raise CheckpointIdentityRefused("durable_identity_missing")
        agent_status = row["agent_status"]
        identity_status = row["identity_status"]
        if agent_status != identity_status:
            raise CheckpointIdentityRefused(
                "durable_status_mismatch",
                agent_status=agent_status,
                identity_status=identity_status,
            )
        if agent_status != "active":
            raise CheckpointIdentityRefused(
                "identity_not_active",
                agent_status=agent_status,
                identity_status=identity_status,
            )
        return row["identity_id"]

    async def upsert_identity(
        self,
        agent_id: str,
        api_key_hash: str,
        parent_agent_id: Optional[str] = None,
        spawn_reason: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        created_at=None,
    ) -> int:
        async with self.acquire() as conn:
            identity_id = await conn.fetchval(
                """
                INSERT INTO core.identities (
                    agent_id, api_key_hash, parent_agent_id, spawn_reason, metadata, created_at
                )
                VALUES ($1, $2, $3, $4, $5, COALESCE($6, now()))
                ON CONFLICT (agent_id) DO UPDATE SET
                    parent_agent_id = COALESCE(EXCLUDED.parent_agent_id, core.identities.parent_agent_id),
                    spawn_reason = COALESCE(EXCLUDED.spawn_reason, core.identities.spawn_reason),
                    metadata = core.identities.metadata || COALESCE($5, '{}'::jsonb),
                    updated_at = now()
                RETURNING identity_id
                """,
                agent_id,
                api_key_hash,
                parent_agent_id,
                spawn_reason,
                json.dumps(metadata or {}),
                created_at,
            )
            return identity_id

    async def get_identity(self, agent_id: str) -> Optional[IdentityRecord]:
        async with self.acquire() as conn:
            row = await conn.fetchrow(
                _REGISTRY_IDENTITY_SQL + " WHERE i.agent_id = $1",
                agent_id,
            )
            if not row:
                return None
            return self._row_to_identity(row)

    async def get_identities_batch(self, agent_ids: list[str]) -> dict[str, Optional[IdentityRecord]]:
        """Load identities for multiple agent IDs in a single query."""
        if not agent_ids:
            return {}
        async with self.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT identity_id, agent_id, api_key_hash, created_at, updated_at,
                       status, parent_agent_id, spawn_reason, disabled_at, last_activity_at, metadata
                FROM core.identities
                WHERE agent_id = ANY($1::text[])
                """,
                agent_ids,
            )
            result = {}
            for row in rows:
                identity = self._row_to_identity(row)
                result[identity.agent_id] = identity
            return result

    async def get_identity_by_id(self, identity_id: int) -> Optional[IdentityRecord]:
        async with self.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT identity_id, agent_id, api_key_hash, created_at, updated_at,
                       status, parent_agent_id, spawn_reason, disabled_at, last_activity_at, metadata
                FROM core.identities
                WHERE identity_id = $1
                """,
                identity_id,
            )
            if not row:
                return None
            return self._row_to_identity(row)

    async def list_identities(
        self,
        status: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
        participated_only: bool = False,
    ) -> List[IdentityRecord]:
        """List identities with optional filtering.

        ``participated_only=True`` restricts the result to identities that
        have actually checked in — i.e. those with at least one *measured*
        (``synthetic = false``) row in ``core.agent_state``. This matches the
        existing measured-only convention: substrate_interpretation rows
        count as participation, bootstrap synthetic anchors do not. The
        filter is a derived EXISTS predicate; it is **view-only** and never
        archives, deletes, or mutates any row. Default ``False`` preserves
        the historic "show every onboarded identity" behavior for callers
        that opt out (operator audit / orphan classification / cache loads).
        """
        # core.identities is aliased ``i`` so the EXISTS subquery can
        # correlate on i.identity_id without column ambiguity.
        if participated_only:
            from .state import measured_state_exists_sql

            participated_clause = f" AND {measured_state_exists_sql('i')}"
        else:
            participated_clause = ""
        async with self.acquire() as conn:
            if status:
                rows = await conn.fetch(
                    f"""
                    {_REGISTRY_IDENTITY_SQL}
                    WHERE i.status = $1{participated_clause}
                    ORDER BY i.created_at DESC
                    LIMIT $2 OFFSET $3
                    """,
                    status, limit, offset,
                )
            else:
                # No status filter: a WHERE clause may still be needed for the
                # participated predicate. Build it so the EXISTS lands under
                # WHERE (not a dangling AND) when there is no status.
                no_status_where = (
                    " WHERE" + participated_clause[len(" AND"):]
                    if participated_only
                    else ""
                )
                rows = await conn.fetch(
                    f"""
                    {_REGISTRY_IDENTITY_SQL}{no_status_where}
                    ORDER BY i.created_at DESC
                    LIMIT $1 OFFSET $2
                    """,
                    limit, offset,
                )
            return [self._row_to_identity(r) for r in rows]

    async def list_recently_active_identities(
        self,
        cutoff,
        limit: int = 500,
    ) -> List[IdentityRecord]:
        async with self.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT identity_id, agent_id, api_key_hash, created_at, updated_at,
                       status, parent_agent_id, spawn_reason, disabled_at, last_activity_at, metadata
                FROM core.identities
                WHERE status = 'active' AND last_activity_at > $1
                ORDER BY last_activity_at DESC
                LIMIT $2
                """,
                cutoff, limit,
            )
            return [self._row_to_identity(r) for r in rows]

    async def archive_agent(self, agent_id: str, archived_at) -> bool:
        """Archive both registry rows together, retaining any pause evidence."""
        async with self.acquire() as conn:
            async with conn.transaction():
                agent = await conn.execute(
                    """UPDATE core.agents SET status = 'archived', archived_at = $2, updated_at = now()
                       WHERE id = $1""",
                    agent_id, archived_at,
                )
                if agent != "UPDATE 1":
                    return False
                identity = await conn.execute(
                    """UPDATE core.identities SET status = 'archived', disabled_at = $2, updated_at = now()
                       WHERE agent_id = $1""",
                    agent_id, archived_at,
                )
                if identity != "UPDATE 1":
                    # A normal return here would commit the first update.
                    raise RuntimeError("Archived identity update failed")
        return True

    async def reactivate_archived_agent(self, agent_id: str) -> str | None:
        """Return the restored status, or None if the locked rows refuse reactivation."""
        async with self.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    """
                    SELECT a.status AS agent_status, i.status AS identity_status,
                           i.metadata->>'paused_at' AS pause_token,
                           i.metadata->'lifecycle_events' AS events
                      FROM core.agents a JOIN core.identities i ON i.agent_id = a.id
                     WHERE a.id = $1 AND (
                         (i.status = 'archived' AND a.status IN ('archived', 'active', 'waiting_input', 'paused'))
                         OR (i.status IN ('active', 'waiting_input', 'paused')
                             AND a.status IN ('active', 'waiting_input', 'paused')
                             AND i.disabled_at IS NULL AND a.archived_at IS NULL)
                     )
                     FOR UPDATE OF a, i
                    """,
                    agent_id,
                )
                if row is None:
                    return None
                if row["identity_status"] != "archived":
                    # Another proved resume won the locks. Never write over it.
                    if row.get("pause_token") is not None or row["agent_status"] == "paused":
                        return "paused"
                    return row["identity_status"]
                target = _archive_resume_status(agent_id, row)
                agent = await conn.execute(
                    """UPDATE core.agents SET status = $3, archived_at = NULL, updated_at = now()
                       WHERE id = $1 AND status = $2""",
                    agent_id, row["agent_status"], target,
                )
                if agent != "UPDATE 1":
                    raise RuntimeError("Archived agent reactivation failed")
                identity = await conn.execute(
                    """UPDATE core.identities SET status = $2, disabled_at = NULL,
                              metadata = (CASE WHEN $2 = 'paused' THEN metadata ELSE metadata - 'paused_at' END)
                                         || '{"response_completed":false}'::jsonb,
                              updated_at = now()
                       WHERE agent_id = $1 AND status = 'archived'""",
                    agent_id, target,
                )
                if identity != "UPDATE 1":
                    raise RuntimeError("Archived identity reactivation failed")
        return target

    async def update_identity_status(
        self,
        agent_id: str,
        status: str,
        disabled_at=None,
    ) -> bool:
        async with self.acquire() as conn:
            result = await conn.execute(
                """
                UPDATE core.identities
                SET status = $2, disabled_at = $3, updated_at = now()
                WHERE agent_id = $1
                """,
                agent_id, status, disabled_at,
            )
            return result == "UPDATE 1"

    async def update_identity_metadata(
        self,
        agent_id: str,
        metadata: Dict[str, Any],
        merge: bool = True,
    ) -> bool:
        async with self.acquire() as conn:
            if merge:
                result = await conn.execute(
                    """
                    UPDATE core.identities
                    SET metadata = metadata || $2::jsonb, updated_at = now()
                    WHERE agent_id = $1
                    """,
                    agent_id, json.dumps(metadata),
                )
            else:
                result = await conn.execute(
                    """
                    UPDATE core.identities
                    SET metadata = $2::jsonb, updated_at = now()
                    WHERE agent_id = $1
                    """,
                    agent_id, json.dumps(metadata),
                )
            return "UPDATE 1" in result

    async def transition_response_state(
        self, agent_id: str, *,
        transition: Literal["complete", "resume", "unstick", "recover", "resume_paused"],
        lifecycle_event: dict[str, Any], expected_pause_token: str | None = None,
    ) -> str | None:
        """Complete, resume or clear an active loop under the checkpoint locks.

        The caller has checked ownership. Recheck lifecycle here so a stale
        cache cannot overwrite a concurrent pause or archival. A refused
        transition writes nothing and returns None. A successful transition
        returns the locked previous status. Any partial write must roll back.
        """
        from src.agent_metadata_model import AgentMetadata

        allowed = {
            "complete": ("active", "waiting_input"),
            "resume": ("waiting_input",),
            "unstick": ("active",),
            "recover": ("active", "waiting_input"),
            "resume_paused": ("paused",),
        }[transition]
        async with self.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    """
                    SELECT a.status, i.metadata->'lifecycle_events' AS events,
                           i.metadata->>'paused_at' AS pause_token
                      FROM core.agents a JOIN core.identities i ON i.agent_id = a.id
                     WHERE a.id = $1 AND a.status = i.status
                       AND i.disabled_at IS NULL
                     FOR UPDATE OF a, i
                    """, agent_id,
                )
                if not row or row["status"] not in allowed:
                    return None
                # Only an authorized pause recovery can consume a token, and
                # only the one it observed. A legacy tokenless pause must still
                # be paused on both rows and have no token under the locks.
                required_token = expected_pause_token if transition == "resume_paused" else None
                if row["pause_token"] != required_token:
                    return None
                previous = row["status"]

                events = row["events"]
                if isinstance(events, str):
                    events = json.loads(events)
                history = [*(events or []), lifecycle_event]
                patch = {"lifecycle_events": history[-AgentMetadata.MAX_LIFECYCLE_EVENTS:]}
                if transition == "complete":
                    patch["last_response_at"] = lifecycle_event["timestamp"]
                else:
                    patch.update(
                        loop_detected_at=None, loop_cooldown_until=None,
                        loop_clear_id=lifecycle_event.get("timestamp"),
                        recent_update_timestamps=[], recent_decisions=[],
                    )

                if transition in ("unstick", "recover") and previous == "active":
                    # A loop reset is not a lifecycle transition. Preserve
                    # both statuses and all response and pause evidence.
                    result = await conn.execute(
                        """UPDATE core.identities
                              SET metadata = metadata || ($2::text)::jsonb, updated_at = now()
                            WHERE agent_id = $1""",
                        agent_id, json.dumps(patch),
                    )
                    return previous if result == "UPDATE 1" else None

                if transition == "resume_paused":
                    patch["paused_at"] = None
                target = "waiting_input" if transition == "complete" else "active"
                patch["response_completed"] = transition == "complete"
                agent = await conn.execute(
                    "UPDATE core.agents SET status = $2, updated_at = now() WHERE id = $1",
                    agent_id, target,
                )
                identity = await conn.execute(
                    """UPDATE core.identities
                          SET status = $2, metadata = metadata || ($3::text)::jsonb, updated_at = now()
                        WHERE agent_id = $1""",
                    agent_id, target, json.dumps(patch),
                )
                if agent != "UPDATE 1" or identity != "UPDATE 1":
                    raise RuntimeError("Incomplete response lifecycle transition")
        return previous

    async def pause_agent_with_token(
        self,
        agent_id: str,
        *,
        pause_token: str,
        lifecycle_event: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Atomically publish one pause generation to both durable copies.

        A nonterminal split-brain status is repaired while the new generation
        is installed. Terminal status in either copy remains a hard refusal.
        """
        if not isinstance(pause_token, str) or not pause_token.strip():
            return {"applied": False, "reason": "pause_token_missing"}

        async with self.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    """
                    SELECT a.status AS agent_status,
                           i.status AS identity_status,
                           i.metadata
                      FROM core.agents a
                      JOIN core.identities i ON i.agent_id = a.id
                     WHERE a.id = $1
                     FOR UPDATE OF a, i
                    """,
                    agent_id,
                )
                if row is None:
                    return {"applied": False, "reason": "agent_not_found"}

                metadata = row["metadata"] or {}
                if isinstance(metadata, str):
                    metadata = json.loads(metadata)
                agent_status = row["agent_status"]
                identity_status = row["identity_status"]
                terminal_statuses = {"archived", "deleted"}
                if (
                    agent_status in terminal_statuses
                    or identity_status in terminal_statuses
                ):
                    return {
                        "applied": False,
                        "reason": "terminal_agent_status",
                        "agent_status": agent_status,
                        "identity_status": identity_status,
                    }

                current_token = metadata.get("paused_at")
                status_mismatch = agent_status != identity_status
                missing_pause_token = (
                    agent_status == identity_status == "paused"
                    and not (
                        isinstance(current_token, str)
                        and current_token.strip()
                    )
                )
                if agent_status == identity_status == "paused" and not missing_pause_token:
                    if current_token == pause_token:
                        return {
                            "applied": True,
                            "idempotent": True,
                            "pause_token": pause_token,
                        }
                    return {
                        "applied": False,
                        "reason": "already_paused_different_generation",
                        "current_pause_token": current_token,
                    }

                events = list(metadata.get("lifecycle_events") or [])
                events.append(lifecycle_event)
                try:
                    from src.agent_metadata_model import AgentMetadata

                    max_events = AgentMetadata.MAX_LIFECYCLE_EVENTS
                except Exception:
                    max_events = 50
                metadata_patch = {
                    "paused_at": pause_token,
                    "lifecycle_events": events[-max_events:],
                }

                agent_result = await conn.execute(
                    """
                    UPDATE core.agents
                       SET status = 'paused', updated_at = now()
                     WHERE id = $1 AND status = $2
                    """,
                    agent_id,
                    agent_status,
                )
                if agent_result != "UPDATE 1":
                    raise RuntimeError("pause CAS lost on core.agents")

                identity_result = await conn.execute(
                    """
                    UPDATE core.identities
                       SET status = 'paused',
                           metadata = metadata || ($2::text)::jsonb,
                           updated_at = now()
                     WHERE agent_id = $1 AND status = $3
                    """,
                    agent_id,
                    json.dumps(metadata_patch),
                    identity_status,
                )
                if identity_result != "UPDATE 1":
                    raise RuntimeError("pause CAS lost on core.identities")

        result = {"applied": True, "pause_token": pause_token}
        if status_mismatch:
            result.update({
                "reconciled_status_mismatch": True,
                "previous_agent_status": agent_status,
                "previous_identity_status": identity_status,
            })
        if missing_pause_token:
            result["repaired_missing_pause_token"] = True
        return result

    async def resume_agent_if_pause_token(
        self,
        agent_id: str,
        *,
        expected_pause_token: str,
        dialectic_condition_additions: List[Dict[str, Any]],
        lifecycle_event: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Consume one exact pause generation and persist its effects."""
        if not (
            isinstance(expected_pause_token, str)
            and expected_pause_token.strip()
        ):
            return {"applied": False, "reason": "pause_token_missing"}

        async with self.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    """
                    SELECT a.status AS agent_status,
                           i.status AS identity_status,
                           i.metadata
                      FROM core.agents a
                      JOIN core.identities i ON i.agent_id = a.id
                     WHERE a.id = $1
                     FOR UPDATE OF a, i
                    """,
                    agent_id,
                )
                if row is None:
                    return {"applied": False, "reason": "agent_not_found"}

                metadata = row["metadata"] or {}
                if isinstance(metadata, str):
                    metadata = json.loads(metadata)
                current_pause_token = metadata.get("paused_at")
                if row["agent_status"] != row["identity_status"]:
                    return {
                        "applied": False,
                        "reason": "durable_status_mismatch",
                        "agent_status": row["agent_status"],
                        "identity_status": row["identity_status"],
                        "current_pause_token": current_pause_token,
                    }
                if (
                    row["agent_status"] != "paused"
                    or current_pause_token != expected_pause_token
                ):
                    return {
                        "applied": False,
                        "reason": "pause_generation_superseded",
                        "agent_status": row["agent_status"],
                        "identity_status": row["identity_status"],
                        "current_pause_token": current_pause_token,
                    }

                events = list(metadata.get("lifecycle_events") or [])
                events.append(lifecycle_event)
                try:
                    from src.agent_metadata_model import AgentMetadata

                    max_events = AgentMetadata.MAX_LIFECYCLE_EVENTS
                except Exception:
                    max_events = 50
                try:
                    from src.mcp_handlers.support.condition_parser import (
                        MAX_DIALECTIC_CONDITIONS,
                    )

                    max_conditions = MAX_DIALECTIC_CONDITIONS
                except Exception:
                    max_conditions = 20
                dialectic_conditions = list(
                    metadata.get("dialectic_conditions") or []
                )
                dialectic_conditions.extend(dialectic_condition_additions)
                dialectic_conditions = dialectic_conditions[-max_conditions:]
                metadata_patch = {
                    "paused_at": None,
                    "loop_cooldown_until": None,
                    "loop_clear_id": lifecycle_event.get("timestamp"),
                    "loop_detected_at": None,
                    "lifecycle_events": events[-max_events:],
                    "dialectic_conditions": dialectic_conditions,
                }
                if lifecycle_event.get("event") == "safety_net_resumed":
                    # Reset the detector in the same transaction as the release.
                    # An ordinary dialectic resume retains its update history.
                    metadata_patch.update(recent_update_timestamps=[], recent_decisions=[])

                agent_result = await conn.execute(
                    """
                    UPDATE core.agents
                       SET status = 'active', updated_at = now()
                     WHERE id = $1 AND status = 'paused'
                    """,
                    agent_id,
                )
                if agent_result != "UPDATE 1":
                    raise RuntimeError("pause resume CAS lost on core.agents")

                identity_result = await conn.execute(
                    """
                    UPDATE core.identities
                       SET status = 'active',
                           metadata = metadata || ($2::text)::jsonb,
                           updated_at = now()
                     WHERE agent_id = $1
                       AND status = 'paused'
                       AND metadata->>'paused_at' = $3
                    """,
                    agent_id,
                    json.dumps(metadata_patch),
                    expected_pause_token,
                )
                if identity_result != "UPDATE 1":
                    raise RuntimeError(
                        "pause resume CAS lost on core.identities"
                    )

        return {
            "applied": True,
            "pause_token": expected_pause_token,
            "dialectic_conditions": dialectic_conditions,
        }

    async def expire_pause_if_token(
        self,
        agent_id: str,
        *,
        expected_pause_token: str,
        lifecycle_event: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Expire one stale pause without broadening dialectic resume rules.

        Both durable status copies are locked. Matching ``active`` copies are
        authoritative even if identity metadata retains a stale token. An
        exact-token ``active``/``paused`` split may be repaired because TTL
        expiry carries no dialectic conditions or verdict effects. Missing,
        terminal, unrelated, tokenless, or different-token split state remains
        operator-reconciliation-only.
        """
        if not (
            isinstance(expected_pause_token, str)
            and expected_pause_token.strip()
        ):
            return {"applied": False, "reason": "pause_token_missing"}

        async with self.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    """
                    SELECT a.status AS agent_status,
                           i.status AS identity_status,
                           i.metadata
                      FROM core.agents a
                      JOIN core.identities i ON i.agent_id = a.id
                     WHERE a.id = $1
                     FOR UPDATE OF a, i
                    """,
                    agent_id,
                )
                if row is None:
                    return {
                        "applied": False,
                        "reason": "durable_identity_missing",
                    }

                metadata = row["metadata"] or {}
                if isinstance(metadata, str):
                    metadata = json.loads(metadata)
                agent_status = row["agent_status"]
                identity_status = row["identity_status"]
                current_pause_token = metadata.get("paused_at")

                terminal_statuses = {"archived", "deleted"}
                if (
                    agent_status in terminal_statuses
                    or identity_status in terminal_statuses
                ):
                    return {
                        "applied": False,
                        "reason": "terminal_agent_status",
                        "agent_status": agent_status,
                        "identity_status": identity_status,
                        "current_pause_token": current_pause_token,
                    }

                both_active = agent_status == identity_status == "active"
                if both_active and current_pause_token is None:
                    return {
                        "applied": True,
                        "already_active": True,
                        "pause_token": expected_pause_token,
                        "current_pause_token": None,
                    }
                if both_active and not isinstance(current_pause_token, str):
                    return {
                        "applied": False,
                        "reason": "operator_reconciliation_required",
                        "agent_status": agent_status,
                        "identity_status": identity_status,
                        "current_pause_token": current_pause_token,
                    }

                if agent_status == identity_status == "paused":
                    if not (
                        isinstance(current_pause_token, str)
                        and current_pause_token.strip()
                    ):
                        return {
                            "applied": False,
                            "reason": "operator_reconciliation_required",
                            "agent_status": agent_status,
                            "identity_status": identity_status,
                            "current_pause_token": current_pause_token,
                        }
                    if current_pause_token != expected_pause_token:
                        return {
                            "applied": False,
                            "reason": "pause_generation_superseded",
                            "agent_status": agent_status,
                            "identity_status": identity_status,
                            "current_pause_token": current_pause_token,
                        }
                elif not both_active and not (
                    {agent_status, identity_status} == {"active", "paused"}
                    and current_pause_token == expected_pause_token
                ):
                    return {
                        "applied": False,
                        "reason": "operator_reconciliation_required",
                        "agent_status": agent_status,
                        "identity_status": identity_status,
                        "current_pause_token": current_pause_token,
                    }

                events = list(metadata.get("lifecycle_events") or [])
                persisted_event = lifecycle_event
                if both_active:
                    persisted_event = {
                        **lifecycle_event,
                        "event": "pause_metadata_reconciled",
                        "reason": (
                            "matching active durable status copies carried "
                            "stale paused_at metadata; cleared during TTL "
                            "reconciliation"
                        ),
                    }
                events.append(persisted_event)
                try:
                    from src.agent_metadata_model import AgentMetadata

                    max_events = AgentMetadata.MAX_LIFECYCLE_EVENTS
                except Exception:
                    max_events = 50
                metadata_patch = {
                    "paused_at": None,
                    "loop_cooldown_until": None,
                    "loop_clear_id": lifecycle_event.get("timestamp"),
                    "loop_detected_at": None,
                    "lifecycle_events": events[-max_events:],
                }

                if not both_active:
                    agent_result = await conn.execute(
                        """
                        UPDATE core.agents
                           SET status = 'active', updated_at = now()
                         WHERE id = $1 AND status = $2
                        """,
                        agent_id,
                        agent_status,
                    )
                    if agent_result != "UPDATE 1":
                        raise RuntimeError(
                            "pause expiry CAS lost on core.agents"
                        )

                durable_token_fence = (
                    current_pause_token
                    if both_active
                    else expected_pause_token
                )
                identity_result = await conn.execute(
                    """
                    UPDATE core.identities
                       SET status = 'active',
                           metadata = metadata || ($2::text)::jsonb,
                           updated_at = now()
                     WHERE agent_id = $1
                       AND status = $4
                       AND metadata->>'paused_at' = $3
                    """,
                    agent_id,
                    json.dumps(metadata_patch),
                    durable_token_fence,
                    identity_status,
                )
                if identity_result != "UPDATE 1":
                    raise RuntimeError(
                        "pause expiry CAS lost on core.identities"
                    )

        result = {
            "applied": True,
            "pause_token": expected_pause_token,
        }
        if both_active:
            result["repaired_stale_pause_token"] = True
        elif agent_status != identity_status:
            result.update({
                "reconciled_status_mismatch": True,
                "previous_agent_status": agent_status,
                "previous_identity_status": identity_status,
            })
        return result

    async def read_authoritative_pause_binding(
        self,
        agent_id: str,
    ) -> Dict[str, Any]:
        """Read the session-open pause generation from both durable copies."""
        async with self.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT a.status AS agent_status,
                       i.status AS identity_status,
                       i.metadata->>'paused_at' AS pause_token
                  FROM core.agents a
                  JOIN core.identities i ON i.agent_id = a.id
                 WHERE a.id = $1
                """,
                agent_id,
            )
        if row is None:
            raise ValueError(f"Agent '{agent_id}' has no durable identity")
        agent_status = row["agent_status"]
        identity_status = row["identity_status"]
        if agent_status != identity_status:
            raise RuntimeError("durable agent status copies disagree")
        if agent_status == "paused":
            token = row["pause_token"]
            if not isinstance(token, str) or not token.strip():
                raise RuntimeError(
                    "paused identity has no pause generation token"
                )
            return {
                "pause_effect_required": True,
                "pause_token": token,
                "status": agent_status,
            }
        return {
            "pause_effect_required": False,
            "pause_token": None,
            "status": agent_status,
        }

    async def increment_update_count(
        self,
        agent_id: str,
        extra_metadata: Dict[str, Any] | None = None,
    ) -> int:
        """Atomically increment total_updates in PostgreSQL and return the new value."""
        async with self.acquire() as conn:
            if extra_metadata:
                new_count = await conn.fetchval(
                    """
                    UPDATE core.identities
                    SET metadata = jsonb_set(
                            metadata || $2::jsonb,
                            '{total_updates}',
                            (COALESCE((metadata->>'total_updates')::int, 0) + 1)::text::jsonb
                        ),
                        updated_at = now(),
                        last_activity_at = now()
                    WHERE agent_id = $1
                    RETURNING (metadata->>'total_updates')::int
                    """,
                    agent_id, json.dumps(extra_metadata),
                )
            else:
                new_count = await conn.fetchval(
                    """
                    UPDATE core.identities
                    SET metadata = jsonb_set(
                            metadata,
                            '{total_updates}',
                            (COALESCE((metadata->>'total_updates')::int, 0) + 1)::text::jsonb
                        ),
                        updated_at = now(),
                        last_activity_at = now()
                    WHERE agent_id = $1
                    RETURNING (metadata->>'total_updates')::int
                    """,
                    agent_id,
                )
            return new_count or 0

    async def verify_api_key(self, agent_id: str, api_key: str) -> bool:
        async with self.acquire() as conn:
            result = await conn.fetchval(
                """
                SELECT core.verify_api_key($2, api_key_hash)
                FROM core.identities
                WHERE agent_id = $1
                """,
                agent_id, api_key,
            )
            return bool(result)

    # ------------------------------------------------------------------
    # R1 v3.3-D: provisional-lineage helpers + v3.3-C calibration_state
    # ------------------------------------------------------------------

    async def mark_lineage_provisional(
        self,
        successor_id: str,
        score_id: str,
    ) -> bool:
        """Stamp a successor's lineage as provisional after an inconclusive score.

        Per v3.3-D: callers using `marks` policy (onboard-time scoring) invoke
        this to record that the lineage edge is unconfirmed. Trust-tier (S6),
        R3 baselines, KG provenance, and R2 (PR 4) read this flag and
        exclude provisional rows from their respective aggregations.

        score_id references the most recent audit.r1_score_audit row that
        justified this state. provisional_recorded_at stamps now.
        """
        async with self.acquire() as conn:
            result = await conn.execute(
                """
                UPDATE core.identities
                SET provisional_lineage = TRUE,
                    provisional_score_id = $1,
                    provisional_recorded_at = now(),
                    confirmed_at = NULL,
                    updated_at = now()
                WHERE agent_id = $2
                """,
                score_id, successor_id,
            )
            try:
                rows = int((result or "UPDATE 0").split()[-1])
            except Exception:
                rows = 0
            return rows > 0

    async def confirm_lineage(self, successor_id: str) -> bool:
        """Promote provisional → confirmed.

        Called by the promotion policy site (per v3.1 §"Caller policy" —
        promotion uses `blocks`; the promotion gate only fires on a re-score
        returning `plausible`). Stamps confirmed_at, clears the provisional
        flag and score_id reference.

        `provisional_recorded_at` is INTENTIONALLY preserved as an audit
        anchor — it records *when the provisional window began*, which
        survives confirmation. Consumers reading
        `(provisional_lineage=False AND provisional_recorded_at IS NOT NULL
        AND confirmed_at IS NOT NULL)` see "this lineage was once
        provisional, was confirmed at confirmed_at, originally provisional
        at provisional_recorded_at." Clearing it would erase that audit
        trail. (PR 3 council code-reviewer flag — the explicit decision.)

        WHERE guard `lineage_archived_at IS NULL AND lineage_demoted_at
        IS NULL` prevents flipping a row already in a terminal state into
        a corrupt dual-stamped (e.g. archived AND confirmed) shape. This
        mirrors the guards on `demote_lineage` and `archive_lineage` —
        terminal states are absorbing on the storage layer regardless
        of which path the FSM takes to reach them. Returns False (rows=0)
        on a no-op so the FSM caller can distinguish a successful confirm
        from a guard-skip and degrade its outcome accordingly.
        """
        async with self.acquire() as conn:
            result = await conn.execute(
                """
                UPDATE core.identities
                SET provisional_lineage = FALSE,
                    provisional_score_id = NULL,
                    confirmed_at = now(),
                    updated_at = now()
                WHERE agent_id = $1
                  AND lineage_archived_at IS NULL
                  AND lineage_demoted_at IS NULL
                """,
                successor_id,
            )
            try:
                rows = int((result or "UPDATE 0").split()[-1])
            except Exception:
                rows = 0
            return rows > 0

    async def is_lineage_provisional(self, agent_id: str) -> bool:
        """R1 v3.3-D: read-only check of provisional_lineage on core.identities.

        Returns False when the row doesn't exist. Consumers (trust-tier
        gate, R3 baselines, KG provenance) call this to filter without
        loading the full record. Stubbable in tests via conftest's
        `_isolate_db_backend` (no `async with self.acquire()` exposure).
        """
        async with self.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT provisional_lineage FROM core.identities WHERE agent_id = $1",
                agent_id,
            )
            if row is None:
                return False
            return bool(row["provisional_lineage"])

    async def get_provisional_lineage_set(self, agent_ids: list[str]) -> set[str]:
        """Batch counterpart of is_lineage_provisional.

        Returns the subset of agent_ids whose `provisional_lineage = TRUE`.
        One query for N agents instead of N queries — used by the
        cold-start metadata load path so trust-tier resolution can pass
        `prefetched_provisional` and skip per-agent fetchrow.
        """
        if not agent_ids:
            return set()
        async with self.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT agent_id FROM core.identities
                WHERE agent_id = ANY($1::text[])
                  AND provisional_lineage = TRUE
                """,
                agent_ids,
            )
            return {row["agent_id"] for row in rows}

    async def read_r1_calibration_state(self) -> Dict[str, Any]:
        """Read the R1 calibration_state singleton (v3.3-C).

        Returns the current `calibration_status` and lifecycle timestamps.
        The score primitive snapshots `calibration_status` onto every audit
        record at write time; consumers under `calibration_failed` MUST
        degrade verdict to `inconclusive` (degradation at the consumer
        layer, but the state read here is what gates it).
        """
        async with self.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT id, calibration_status, seeded_since, earned_at,
                       failed_at, updated_at
                FROM core.r1_calibration_state
                WHERE id = 1
                """
            )
            if row is None:
                # Pre-migration-032 caller fallback. After 032 is in
                # production this branch is dead; keeping it avoids surprise
                # crashes if a fresh DB is missing the seeded singleton.
                # Logged at WARNING because in steady state this should not
                # fire — if it does, an operator should investigate
                # (singleton row deleted by hand, or migration 032 not
                # applied).
                logger.warning(
                    "[R1] core.r1_calibration_state singleton missing — "
                    "synthesizing fallback 'seeded' state. Either migration "
                    "032 has not been applied or the singleton row was "
                    "removed."
                )
                from datetime import datetime, timezone
                now = datetime.now(timezone.utc)
                return {
                    "calibration_status": "seeded",
                    "seeded_since": now,
                    "earned_at": None,
                    "failed_at": None,
                    "updated_at": now,
                }
            return dict(row)

    async def transition_r1_calibration_state(self, new_status: str) -> Dict[str, Any]:
        """Operator-only: transition the R1 calibration_state singleton.

        Per v3.3-C: transitions are explicit operator actions. This method
        does not validate operator authority — gate that at the call site
        (e.g. an admin-authenticated handler).

        Timestamp semantics:
        - `earned_at` is **idempotent** — stamped only on the first
          `seeded → earned` transition (`earned_at IS NULL` guard). A later
          rollback through seeded and back to earned does NOT re-stamp.
        - `failed_at` is **last-wins** — re-stamped on every transition
          INTO `calibration_failed`. Recurring calibration loops are
          expected and the most-recent failure is more useful than the
          first; this matches the v3.3-C runbook framing of
          calibration_failed as a recoverable state.
        - Rollback paths (`earned → seeded`, `calibration_failed →
          seeded`) update `calibration_status` + `updated_at` only;
          `earned_at` and `failed_at` are append-only forensic anchors and
          are never cleared by a rollback. (PR 3 council architect flag —
          rollback is operator-decided, not in the spec, but defensible.)

        Atomic write+read via `RETURNING *`: a separate read-back would
        introduce a TOCTOU window where a concurrent operator transition
        could replace the state between the UPDATE and the SELECT. The
        returned dict is exactly what was written.

        Returns the post-transition state.
        """
        if new_status not in {"seeded", "earned", "calibration_failed"}:
            raise ValueError(
                f"invalid calibration_status: {new_status!r} "
                f"(must be one of: seeded, earned, calibration_failed)"
            )
        async with self.acquire() as conn:
            row = await conn.fetchrow(
                """
                UPDATE core.r1_calibration_state
                SET calibration_status = $1,
                    earned_at = CASE
                        WHEN $1 = 'earned' AND earned_at IS NULL THEN now()
                        ELSE earned_at
                    END,
                    failed_at = CASE
                        WHEN $1 = 'calibration_failed' THEN now()
                        ELSE failed_at
                    END,
                    updated_at = now()
                WHERE id = 1
                RETURNING id, calibration_status, seeded_since, earned_at,
                          failed_at, updated_at
                """,
                new_status,
            )
        if row is None:
            # Singleton missing — defer to the read fallback (which logs).
            return await self.read_r1_calibration_state()
        return dict(row)

    # ------------------------------------------------------------------
    # R2: lineage lifecycle helpers (migration 036)
    #
    # Extends the R1 helpers above with the demote / archive / eval-stamp
    # transitions and the forward-only chain counter. The state machine
    # itself lives in src/identity/lineage_lifecycle.py (PR 2); these
    # helpers are the storage primitives it composes.
    #
    # Convention matches the R1 block: each method inlines the asyncpg
    # "UPDATE N" parsing rather than calling out to a shared helper, so
    # the row-affected semantics are obvious at the call site.
    # ------------------------------------------------------------------

    async def declare_lineage(self, successor_id: str) -> bool:
        """R2: stamp lineage_declared_at when parent_agent_id is first set.

        Idempotent — only stamps if NULL. Caller is the onboard handler
        (PR 3) after parent_agent_id is written and the cross-role
        pre-check has passed.
        """
        async with self.acquire() as conn:
            result = await conn.execute(
                """
                UPDATE core.identities
                SET lineage_declared_at = COALESCE(lineage_declared_at, now()),
                    updated_at = now()
                WHERE agent_id = $1
                """,
                successor_id,
            )
            try:
                rows = int((result or "UPDATE 0").split()[-1])
            except Exception:
                rows = 0
            return rows > 0

    async def reset_lineage_for_redeclaration(self, successor_id: str) -> bool:
        """R2 PR 3 council fix: clear terminal-state markers
        (``lineage_archived_at``, ``lineage_demoted_at``, ``confirmed_at``,
        ``provisional_lineage``, ``provisional_score_id``,
        ``chain_obs_count``, ``lineage_last_eval_at``,
        ``lineage_declared_at``) so a fresh declaration can re-enter the FSM.

        Called by ``_r2_pre_check_and_declare`` when a successor is being
        re-declared (i.e., the row already has ``lineage_archived_at`` OR
        ``lineage_demoted_at`` set). Without this reset, the FSM's
        terminal-state short-circuit (PR 2) would permanently skip the
        row even though ``parent_agent_id`` was just freshly set —
        the lineage would be silently dead while the response surfaces
        ``provisional``.

        The audit anchor for the prior terminal state is preserved in
        ``audit.events`` via the prior ``lineage_grace_expired`` /
        ``lineage_demoted`` event — the column-level history is
        intentionally cleared so the new lineage starts from a clean
        state. This is the operational analogue of the "fork in v1.1"
        open question: we don't model a fork edge — the new declaration
        simply starts fresh.

        Returns True if the row was in a terminal state and was reset;
        False otherwise (no-op for active or non-existent rows).
        """
        async with self.acquire() as conn:
            result = await conn.execute(
                """
                UPDATE core.identities
                   SET lineage_archived_at = NULL,
                       lineage_demoted_at = NULL,
                       confirmed_at = NULL,
                       provisional_lineage = FALSE,
                       provisional_score_id = NULL,
                       chain_obs_count = 0,
                       lineage_last_eval_at = NULL,
                       lineage_declared_at = NULL,
                       updated_at = now()
                 WHERE agent_id = $1
                   AND (lineage_archived_at IS NOT NULL OR lineage_demoted_at IS NOT NULL)
                """,
                successor_id,
            )
            try:
                rows = int((result or "UPDATE 0").split()[-1])
            except Exception:
                rows = 0
            return rows > 0

    async def clear_lineage_declaration(self, agent_id: str) -> bool:
        """R2 PR 3 council fix: cross-role rejection helper.

        Clears ``parent_agent_id`` AND ``spawn_reason`` from
        ``core.identities`` (symmetric clear, per the S8c convention
        that these two columns move together). Called by
        ``_r2_pre_check_and_declare`` when the cross-role envelope check
        rejects a declaration; replaces the prior inline ``UPDATE`` so
        the rejection surface stays consistent with the rest of the
        lineage helpers in this mixin.

        PR 4 council fix: also clears all lineage-state fields
        (``provisional_lineage``, ``provisional_score_id``,
        ``confirmed_at``, ``lineage_declared_at``) so a cross-role-
        rejected row produces a clean fresh-identity row with no
        residual lineage state. Without this, a row with
        ``parent_agent_id=NULL AND provisional_lineage=TRUE`` would
        match the sweeper's candidate WHERE filter every cycle, and
        the FSM's ``no_parent`` short-circuit returns without
        stamping ``lineage_last_eval_at`` — a hot loop forever. Full
        reset makes the sweeper's filter naturally exclude the row
        (``provisional_lineage=FALSE AND confirmed_at IS NULL``).

        The lineage edge is written to BOTH ``core.identities`` and
        ``core.agents`` (separate base tables, both populated at
        onboard). ``update_agent_fields`` COALESCEs, so NULL can never
        clear ``core.agents`` through it — this helper is the one
        place the edge can be fully retracted, so it clears both
        tables in one transaction. Clearing identities alone leaves a
        rejected edge visible to every ``core.agents`` reader
        (verified live 2026-08-01).

        Returns True if a row was updated, False otherwise.
        """
        async with self.acquire() as conn:
            async with conn.transaction():
                result = await conn.execute(
                    """
                    UPDATE core.identities
                    SET parent_agent_id = NULL,
                        spawn_reason = NULL,
                        provisional_lineage = FALSE,
                        provisional_score_id = NULL,
                        confirmed_at = NULL,
                        lineage_declared_at = NULL,
                        updated_at = now()
                    WHERE agent_id = $1
                    """,
                    agent_id,
                )
                await conn.execute(
                    """
                    UPDATE core.agents
                    SET parent_agent_id = NULL,
                        spawn_reason = NULL,
                        updated_at = now()
                    WHERE id = $1
                    """,
                    agent_id,
                )
            try:
                rows = int((result or "UPDATE 0").split()[-1])
            except Exception:
                rows = 0
            return rows > 0

    async def demote_lineage(self, successor_id: str, *, reason: str) -> bool:
        """R2: provisional/confirmed → demoted.

        Clears parent_agent_id, stamps lineage_demoted_at, clears the
        provisional flag and confirmed_at, and resets chain_obs_count
        to 0 (clawback for the confirmed → demoted path). `reason` is
        accepted by the caller for the audit event payload — the column
        carries timestamps, not free-text.

        Also clears lineage_declared_at and lineage_last_eval_at so a
        subsequent re-declaration (PR 3) starts a fresh grace window
        and a fresh cadence cycle. Without these clears, a demoted-then-
        re-declared row would inherit the prior declaration's grace
        clock and the sweeper's prior eval stamp, causing the new
        lineage to expire prematurely or skip its first eval.

        WHERE guard `lineage_archived_at IS NULL AND lineage_demoted_at
        IS NULL` prevents re-demoting a row already in a terminal state
        (forcing item from PR 1 council review).
        """
        # `reason` is intentionally consumed by the caller's audit
        # emission — kept in the signature so call sites must name a
        # reason explicitly.
        del reason
        async with self.acquire() as conn:
            result = await conn.execute(
                """
                UPDATE core.identities
                SET parent_agent_id = NULL,
                    provisional_lineage = FALSE,
                    provisional_score_id = NULL,
                    confirmed_at = NULL,
                    lineage_demoted_at = now(),
                    lineage_declared_at = NULL,
                    lineage_last_eval_at = NULL,
                    chain_obs_count = 0,
                    updated_at = now()
                WHERE agent_id = $1
                  AND lineage_archived_at IS NULL
                  AND lineage_demoted_at IS NULL
                """,
                successor_id,
            )
            try:
                rows = int((result or "UPDATE 0").split()[-1])
            except Exception:
                rows = 0
            return rows > 0

    async def archive_lineage(self, successor_id: str) -> bool:
        """R2: grace-window expiration.

        Stamps lineage_archived_at, clears the provisional flag and
        provisional_score_id, but **retains parent_agent_id** as an
        inert audit anchor (the declaration happened; we just stopped
        being able to verify it before the grace window closed).

        Also clears confirmed_at, lineage_declared_at, and
        lineage_last_eval_at. Clearing confirmed_at prevents a zombie
        "archived but confirmed" combination if the helper is invoked
        on a confirmed row (the FSM never archives confirmed rows in
        practice, but the helper's contract should not leave that
        invariant to the caller). Clearing the declaration/eval
        timestamps mirrors `demote_lineage`: a future re-declaration
        starts a fresh grace and cadence cycle.

        WHERE guard `lineage_archived_at IS NULL AND lineage_demoted_at
        IS NULL` prevents re-archiving a row already in a terminal
        state.
        """
        async with self.acquire() as conn:
            result = await conn.execute(
                """
                UPDATE core.identities
                SET provisional_lineage = FALSE,
                    provisional_score_id = NULL,
                    confirmed_at = NULL,
                    lineage_archived_at = now(),
                    lineage_declared_at = NULL,
                    lineage_last_eval_at = NULL,
                    updated_at = now()
                WHERE agent_id = $1
                  AND lineage_archived_at IS NULL
                  AND lineage_demoted_at IS NULL
                """,
                successor_id,
            )
            try:
                rows = int((result or "UPDATE 0").split()[-1])
            except Exception:
                rows = 0
            return rows > 0

    async def increment_chain_obs_count(self, successor_id: str) -> int:
        """R2: post-promotion forward-only counter.

        Returns the new value after the increment. No-op (returns 0)
        when the row is not in the confirmed state — the counter only
        advances for lineage edges that have cleared promotion. The
        confirmed-state guard lives in the WHERE clause so this is one
        atomic UPDATE; no read-modify-write window.
        """
        async with self.acquire() as conn:
            row = await conn.fetchrow(
                """
                UPDATE core.identities
                SET chain_obs_count = chain_obs_count + 1,
                    updated_at = now()
                WHERE agent_id = $1
                  AND confirmed_at IS NOT NULL
                  AND provisional_lineage = FALSE
                RETURNING chain_obs_count
                """,
                successor_id,
            )
            return int(row["chain_obs_count"]) if row is not None else 0

    async def stamp_lineage_eval(self, successor_id: str) -> None:
        """R2: cadence guard. Called after every R1 eval (PR 2 FSM
        + PR 4 sweeper) to avoid hot-loop re-evaluation of the same
        edge inside the sweeper cycle window."""
        async with self.acquire() as conn:
            await conn.execute(
                "UPDATE core.identities "
                "SET lineage_last_eval_at = now() "
                "WHERE agent_id = $1",
                successor_id,
            )

    async def select_lineage_eval_candidates(
        self,
        *,
        sweep_cadence_hours: int = 6,
        limit: int = 100,
    ) -> List[str]:
        """R2 PR 4: agents with provisional or confirmed lineage whose
        ``lineage_last_eval_at`` is older than ``sweep_cadence_hours``
        (or NULL).

        Excludes terminal-state rows (``lineage_archived_at IS NOT NULL``
        or ``lineage_demoted_at IS NOT NULL``) — the FSM's terminal-state
        guard would skip them anyway, but excluding here saves the
        round-trip and matches the partial-index predicate from
        migration 036 so the planner can use
        ``idx_identities_provisional_eval``.

        Ordering: ``NULLS FIRST`` so never-evaluated rows are picked up
        first. ``LIMIT`` prevents one cycle from doing unbounded work;
        remaining candidates are picked up on the next tick.

        Uses ``make_interval(hours => $1)`` rather than
        ``($1 || ' hours')::interval`` — the former is type-safe (integer
        parameter, no string concatenation).

        PR 4 council fix: uses ``FOR UPDATE SKIP LOCKED`` so two
        concurrent sweeper instances (e.g., during a deploy overlap)
        don't double-evaluate the same row and produce duplicate
        ``audit.r1_score_audit`` entries plus duplicate
        ``lineage_promoted``/``lineage_demoted`` audit events. Matches
        the ``class_promotion_sweeper_task`` precedent in
        ``background_tasks.py``. ``FOR UPDATE`` requires a transaction;
        the lock is released when the ``async with conn.transaction()``
        block exits (right after ``fetch()`` returns) — short-lived,
        just the SELECT. The actual eval happens after the lock is
        released, so two instances racing in the same micro-window can
        still both run R1 on the same row, but the first instance will
        stamp ``lineage_last_eval_at`` before the second instance's
        next sweeper tick. This is a meaningful collision-risk
        reduction matching the existing precedent; holding the lock
        through eval would require restructuring the sweeper's
        per-candidate loop and is deferred.
        """
        async with self.acquire() as conn:
            async with conn.transaction():
                rows = await conn.fetch(
                    """
                    SELECT agent_id
                      FROM core.identities
                     WHERE parent_agent_id IS NOT NULL
                       AND lineage_archived_at IS NULL
                       AND lineage_demoted_at IS NULL
                       AND (provisional_lineage = TRUE OR confirmed_at IS NOT NULL)
                       AND (
                           lineage_last_eval_at IS NULL
                        OR lineage_last_eval_at < now() - make_interval(hours => $1)
                       )
                     ORDER BY lineage_last_eval_at NULLS FIRST
                     LIMIT $2
                     FOR UPDATE SKIP LOCKED
                    """,
                    int(sweep_cadence_hours), int(limit),
                )
        return [r["agent_id"] for r in rows]

    async def read_lineage_state(
        self, successor_id: str
    ) -> Optional[Dict[str, Any]]:
        """R2 PR 2: single-query read of the columns the lineage FSM
        needs to compute the next transition.

        Returns a dict with keys:
            parent_agent_id, provisional_lineage, confirmed_at,
            lineage_declared_at, lineage_demoted_at,
            lineage_archived_at, lineage_last_eval_at, chain_obs_count
        or ``None`` if no row exists for ``successor_id``.

        Single-query so the FSM driver in
        `src/identity/lineage_lifecycle.py` reads a consistent snapshot
        before deciding whether to skip on cadence, short-circuit on
        grace expiration, score, promote, or demote.
        """
        async with self.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT parent_agent_id,
                       provisional_lineage,
                       confirmed_at,
                       lineage_declared_at,
                       lineage_demoted_at,
                       lineage_archived_at,
                       lineage_last_eval_at,
                       chain_obs_count
                  FROM core.identities
                 WHERE agent_id = $1
                """,
                successor_id,
            )
        if row is None:
            return None
        return {
            "parent_agent_id": row["parent_agent_id"],
            "provisional_lineage": bool(row["provisional_lineage"]),
            "confirmed_at": row["confirmed_at"],
            "lineage_declared_at": row["lineage_declared_at"],
            "lineage_demoted_at": row["lineage_demoted_at"],
            "lineage_archived_at": row["lineage_archived_at"],
            "lineage_last_eval_at": row["lineage_last_eval_at"],
            "chain_obs_count": int(row["chain_obs_count"] or 0),
        }

    async def read_class_tag(self, agent_id: str) -> Optional[str]:
        """R2 PR 3: read primary class tag from `metadata.tags[0]`.

        Returns ``None`` if the row is missing, ``metadata`` is null,
        or ``tags`` is empty/absent. Used by R2's cross-role pre-check
        in ``src.identity.lineage_lifecycle.pre_check_cross_role`` —
        consumers of class info elsewhere already use the
        ``agent_metadata`` cache.

        The value returned is the *first* element of ``tags``. The
        S8a convention is that the class is stamped first
        (``ephemeral``, ``persistent``, ...); modifier tags
        (``autonomous``, ``cadence.24hr``) follow. Two identities
        whose first tags match are considered same-role for the
        cross-role envelope check.
        """
        async with self.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT metadata FROM core.identities WHERE agent_id = $1",
                agent_id,
            )
        if row is None:
            return None
        metadata = row["metadata"]
        if metadata is None:
            return None
        # asyncpg here returns JSONB as a str (no custom codec is
        # registered on the pool — see src/db/postgres_backend.py).
        # A PR 3 runtime check called this dead code, but
        # `test_read_class_tag_live_db_returns_first_tag` proves the
        # str branch is the live path. Decode defensively.
        if isinstance(metadata, str):
            try:
                metadata = json.loads(metadata)
            except Exception:
                return None
        if not isinstance(metadata, dict):
            return None
        tags = metadata.get("tags")
        if not tags or not isinstance(tags, list):
            return None
        return str(tags[0])

    async def are_lineages_provisional(
        self, agent_ids: List[str]
    ) -> Dict[str, bool]:
        """R2: batch read of provisional_lineage for many agents.

        Architect-flagged in the R1 PR 4a council as the primitive that
        keeps the sweeper and chain-walker from running N+1
        is_lineage_provisional() calls. Missing agents are reported as
        not-provisional (matches the single-agent helper's contract).
        """
        if not agent_ids:
            return {}
        async with self.acquire() as conn:
            rows = await conn.fetch(
                "SELECT agent_id, provisional_lineage "
                "FROM core.identities "
                "WHERE agent_id = ANY($1::text[])",
                agent_ids,
            )
        out: Dict[str, bool] = {
            row["agent_id"]: bool(row["provisional_lineage"]) for row in rows
        }
        for aid in agent_ids:
            out.setdefault(aid, False)
        return out

    def _row_to_identity(self, row) -> IdentityRecord:
        return IdentityRecord(
            identity_id=row["identity_id"],
            agent_id=row["agent_id"],
            api_key_hash=row["api_key_hash"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            status=row["status"],
            parent_agent_id=row["parent_agent_id"],
            spawn_reason=row["spawn_reason"],
            disabled_at=row["disabled_at"],
            last_activity_at=row.get("last_activity_at"),
            registry_version=row.get("registry_version", 0),
            metadata=json.loads(row["metadata"]) if isinstance(row["metadata"], str) else row["metadata"],
        )


async def fetch_identity_ids_for_agent(conn, agent_id: str) -> List[int]:
    """Every identity row carrying `agent_id`, for GET /v1/timeline's filter."""
    rows = await conn.fetch(
        "SELECT identity_id FROM core.identities WHERE agent_id = $1", agent_id
    )
    return [r["identity_id"] for r in rows]


async def fetch_timeline_identities(
    conn, *, identity_ids: List[int], agent_ids: List[str]
) -> list:
    """The agents a GET /v1/timeline response names, by identity or agent id."""
    return await conn.fetch(
        """
        SELECT identity_id, agent_id, parent_agent_id, spawn_reason, created_at,
               last_activity_at, status,
               coalesce(metadata->>'display_name', metadata->>'label') AS label,
               metadata->>'model_type' AS model_type,
               metadata->'trust_tier'->>'name' AS trust_tier,
               CASE WHEN jsonb_typeof(metadata->'tags') = 'array'
                    THEN ARRAY(SELECT jsonb_array_elements_text(metadata->'tags'))
                    ELSE ARRAY[]::text[] END AS tags,
               metadata->'host_session'->>'harness' AS host_harness,
               metadata->'host_session'->>'session_id' AS host_session_id,
               coalesce(metadata->'host_session'->>'workspace', '') <> '' AS host_resumable
        FROM core.identities
        WHERE identity_id = ANY($1::bigint[]) OR agent_id = ANY($2::text[])
        """,
        identity_ids, agent_ids,
    )


async def fetch_identity_ids_for_resident_uuids(
    conn, resident_uuids: List[str]
) -> list:
    """Resolve `identity_id` -> `agent_id` for a list of resident UUID strings."""
    if not resident_uuids:
        return []
    return await conn.fetch(
        """
        SELECT identity_id, agent_id::text AS uuid
          FROM core.identities
         WHERE agent_id = ANY($1::text[])
        """,
        resident_uuids,
    )


async def resolve_identity_ids_for_agent_handle(
    conn, agent_id: str
) -> List[int]:
    """Resolve all `identity_id` rows matching an agent UUID or structured MCP handle."""
    rows = await conn.fetch(
        """
        SELECT identity_id FROM core.identities WHERE agent_id = $1
        UNION
        SELECT identity_id FROM core.identities
         WHERE substring($1 from '([0-9a-f]{8})$') IS NOT NULL
           AND agent_id ~ '^[0-9a-f]{8}-'
           AND agent_id LIKE substring($1 from '([0-9a-f]{8})$') || '%'
        """,
        agent_id,
    )
    return [int(r["identity_id"]) for r in rows]


async def fetch_identity_tier_counts(conn) -> list:
    """Count identities grouped by cached `trust_tier.name` in `core.identities`."""
    return await conn.fetch(
        """
        SELECT COALESCE(NULLIF(metadata->'trust_tier'->>'name', ''), 'unknown') AS tier,
               count(*) AS n
        FROM core.identities
        GROUP BY 1
        """
    )


async def fetch_succession_ancestors(
    conn,
    child_ids: List[str],
    non_succession_reasons: List[str],
    depth: int,
) -> set[str]:
    """Recursive CTE over `core.identities` for succession-filtered transitive ancestors."""
    sql = """
        WITH RECURSIVE ancestors(agent_id, depth) AS (
            SELECT i.parent_agent_id, 1
            FROM core.identities i
            WHERE i.agent_id = ANY($1::text[])
              AND i.parent_agent_id IS NOT NULL
              AND (i.spawn_reason IS NULL OR i.spawn_reason <> ALL($2::text[]))
            UNION ALL
            SELECT i.parent_agent_id, a.depth + 1
            FROM core.identities i
            JOIN ancestors a ON i.agent_id = a.agent_id
            WHERE i.parent_agent_id IS NOT NULL
              AND (i.spawn_reason IS NULL OR i.spawn_reason <> ALL($2::text[]))
              AND a.depth < $3
        )
        SELECT DISTINCT agent_id FROM ancestors WHERE agent_id IS NOT NULL
    """
    rows = await conn.fetch(sql, child_ids, non_succession_reasons, depth)
    return {r["agent_id"] for r in rows if r["agent_id"]}


async def fetch_scope_total_updates(
    conn,
    scope_clause: str,
    scope_args: tuple,
) -> int:
    """Return total_updates across the selected agent scope from `core.identities`."""
    updates_sql = f"""
        SELECT COALESCE(
            SUM(COALESCE((i.metadata->>'total_updates')::int, 0)), 0
        )::bigint AS total_updates
        FROM core.agents a
        JOIN core.identities i ON i.agent_id = a.id
        {scope_clause}
    """
    return await conn.fetchval(updates_sql, *scope_args)


async def fetch_agent_ids_by_identity_ids(
    conn,
    identity_ids: List[int],
) -> Dict[int, str]:
    """Map numeric `identity_id` values to `agent_id` strings from `core.identities`."""
    if not identity_ids:
        return {}
    rows = await conn.fetch(
        """
        SELECT identity_id, agent_id
        FROM core.identities
        WHERE identity_id = ANY($1::bigint[])
        """,
        identity_ids,
    )
    return {int(r["identity_id"]): str(r["agent_id"]) for r in rows if r["agent_id"]}


async def fetch_agent_identities_for_ids(
    conn,
    agent_ids: List[str],
) -> list:
    """Return `(agent_id, label, identity_id)` rows for `agent_ids` via LEFT JOIN."""
    if not agent_ids:
        return []
    return await conn.fetch(
        """
        SELECT a.id AS agent_id,
               a.label,
               i.identity_id
        FROM core.agents a
        LEFT JOIN core.identities i ON i.agent_id = a.id
        WHERE a.id = ANY($1::text[])
        """,
        agent_ids,
    )


IDENTITY_COUNT_SCALAR_SQL = "(SELECT COUNT(*) FROM core.identities)"


def identity_from_sql(alias: str = "i") -> str:
    """Return a ``FROM core.identities <alias>`` clause owned by the identity component."""
    return f"FROM core.identities {alias}"


def identity_join_on_id_sql(source_alias: str = "s", identity_alias: str = "i") -> str:
    """Return an INNER JOIN against ``core.identities`` keyed on ``identity_id``."""
    return (
        f"JOIN core.identities {identity_alias} "
        f"ON {identity_alias}.identity_id = {source_alias}.identity_id"
    )


_PROMOTION_TOTAL_UPDATES_EXPR = (
    "COALESCE(NULLIF(metadata->>'total_updates', '')::int, 0)"
)


async def fetch_ephemeral_promotion_candidates(
    conn,
    *,
    threshold: int,
    source_jsonb: str,
    include_archived: bool = False,
    limit: Optional[int] = None,
) -> list:
    """Return candidate ``core.identities`` rows eligible for ephemeral promotion."""
    status_clause = "" if include_archived else "AND status = 'active'"
    limit_clause = f"LIMIT {int(limit)}" if limit and limit > 0 else ""
    select_sql = f"""
        SELECT agent_id,
               metadata->>'label' AS label,
               {_PROMOTION_TOTAL_UPDATES_EXPR} AS total_updates
        FROM core.identities
        WHERE metadata->'tags' @> $2::jsonb
          AND {_PROMOTION_TOTAL_UPDATES_EXPR} >= $1
          {status_clause}
        ORDER BY {_PROMOTION_TOTAL_UPDATES_EXPR} DESC
        {limit_clause}
    """
    return await conn.fetch(select_sql, threshold, source_jsonb)


async def sweep_promote_ephemeral_identities(
    conn,
    *,
    threshold: int,
    source_jsonb: str,
    source_tag: str,
    target_jsonb: str,
    include_archived: bool = False,
    limit: Optional[int] = None,
):
    """Atomically promote eligible ``core.identities`` rows via a single CTE."""
    status_clause = "" if include_archived else "AND status = 'active'"
    limit_clause = f"LIMIT {int(limit)}" if limit and limit > 0 else ""
    sweep_sql = f"""
        WITH candidates AS (
            SELECT agent_id,
                   metadata->>'label' AS label,
                   {_PROMOTION_TOTAL_UPDATES_EXPR} AS total_updates
            FROM core.identities
            WHERE metadata->'tags' @> $2::jsonb
              AND {_PROMOTION_TOTAL_UPDATES_EXPR} >= $1
              {status_clause}
            ORDER BY {_PROMOTION_TOTAL_UPDATES_EXPR} DESC
            {limit_clause}
            FOR UPDATE SKIP LOCKED
        ),
        promoted AS (
            UPDATE core.identities i
            SET metadata = jsonb_set(
                    i.metadata,
                    ARRAY['tags'],
                    COALESCE((i.metadata->'tags') - $3::text, '[]'::jsonb) || $4::jsonb
                ),
                updated_at = NOW()
            FROM candidates c
            WHERE i.agent_id = c.agent_id
              AND i.metadata->'tags' @> $2::jsonb
            RETURNING i.agent_id
        )
        SELECT
            (SELECT COUNT(*) FROM promoted) AS promoted_count,
            COALESCE((SELECT array_agg(agent_id) FROM promoted), ARRAY[]::text[]) AS promoted_ids,
            COALESCE((
                SELECT json_agg(row_to_json(c))
                FROM (
                    SELECT agent_id, label, total_updates
                    FROM candidates
                    ORDER BY total_updates DESC
                    LIMIT 10
                ) c
            ), '[]'::json) AS sample
    """
    return await conn.fetchrow(
        sweep_sql,
        threshold,
        source_jsonb,
        source_tag,
        target_jsonb,
    )


async def fetch_untagged_identities(
    conn,
    *,
    include_archived: bool = False,
    limit: Optional[int] = None,
) -> list:
    """Return ``core.identities`` rows with missing or empty ``metadata->'tags'``."""
    status_clause = "" if include_archived else "AND status = 'active'"
    limit_clause = f"LIMIT {int(limit)}" if limit and limit > 0 else ""
    select_sql = f"""
        SELECT agent_id, metadata->>'label' AS label
        FROM core.identities
        WHERE (metadata->'tags' IS NULL
               OR jsonb_array_length(COALESCE(metadata->'tags', '[]'::jsonb)) = 0)
          {status_clause}
        ORDER BY created_at DESC
        {limit_clause}
    """
    return await conn.fetch(select_sql)


async def stamp_untagged_identity_batch(
    conn,
    *,
    agent_ids: List[str],
    tags_jsonb: str,
) -> None:
    """Stamp ``tags_jsonb`` onto still-untagged ``core.identities`` rows for ``agent_ids``."""
    update_sql = """
        UPDATE core.identities
        SET metadata = jsonb_set(metadata, ARRAY['tags'], $2::jsonb),
            updated_at = NOW()
        WHERE agent_id = ANY($1::text[])
          AND (metadata->'tags' IS NULL
               OR jsonb_array_length(COALESCE(metadata->'tags', '[]'::jsonb)) = 0)
    """
    await conn.execute(update_sql, agent_ids, tags_jsonb)


async def fetch_identity_effect_veto_state(conn, agent_id: str):
    """Fetch identity status and latest measured governance verdict/action/risk
    for ``agent_id`` (``POST /v1/effect-veto``)."""
    from .state_queries import latest_measured_state_verdict_lateral_sql

    latest_state_sql = latest_measured_state_verdict_lateral_sql("i")
    return await conn.fetchrow(
        f"""
                SELECT i.status                       AS identity_status,
                       (s.recorded_at IS NOT NULL)    AS state_present,
                       s.state_json->>'verdict'       AS verdict,
                       s.state_json->>'action'        AS action,
                       s.risk_score                   AS risk_score
                FROM core.identities i
                LEFT JOIN LATERAL ({latest_state_sql}) s ON true
                WHERE i.agent_id = $1
                """,
        agent_id,
    )
