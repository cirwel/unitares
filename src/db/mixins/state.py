"""Agent state operations mixin for PostgresBackend."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any, Dict, List, Optional, Sequence

from ..base import AgentStateRecord
from src.logging_utils import get_logger

logger = get_logger(__name__)

# Latest measured (non-synthetic) state row of every identity, as a FROM clause
# exposing `i` (the identity) and `s` (its latest state row). Served by
# `idx_agent_state_synthetic_partial`, one probe per identity, so cost follows
# the number of identities and not the number of state rows. This is the one
# definition of "the latest state of each agent": do not sort
# `core.agent_state`, and do not read `core.mv_latest_agent_states`, which
# nothing refreshes.
LATEST_MEASURED_STATE_FROM = """
    FROM core.identities i
    CROSS JOIN LATERAL (
        SELECT a.*
        FROM core.agent_state a
        WHERE a.identity_id = i.identity_id
          AND a.synthetic = false
        ORDER BY a.recorded_at DESC
        LIMIT 1
    ) s
"""

# The same lookup for a caller whose outer relation is `scope(agent_id)`:
# exposes each agent's latest measured state as `ls`, NULL when it has none.
# Kept here so the SQL stays with the table's owner; callers interpolate it.
LATEST_MEASURED_STATE_FOR_SCOPE_JOIN = f"""
    LEFT JOIN (
        SELECT i.agent_id, s.identity_id, s.risk_score, s.coherence,
               s.regime, s.recorded_at
        {LATEST_MEASURED_STATE_FROM}
    ) ls ON ls.agent_id = scope.agent_id
"""


class StateMixin:
    """Agent state (EISV) snapshot operations."""

    async def read_state_model_observation_candidates(
        self, agent_id: str, *, observed_before, limit: int = 32,
    ) -> List[Dict[str, Any]]:
        """Model-bearing non-synthetic state, using the identity owner's lookup."""
        identity = await self.get_identity(agent_id)
        if identity is None:
            return []
        async with self.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT recorded_at AS observed_at, state_id::text AS record_id,
                       'agent_state'::text AS record_kind,
                       state_json#>'{provenance_context,runtime_provenance}' AS provenance
                FROM core.agent_state
                WHERE identity_id = $1 AND COALESCE(synthetic, false) = false
                  AND recorded_at <= $2
                  AND state_json#>>'{provenance_context,runtime_provenance,schema}' = 's22.runtime_provenance.v1'
                  AND jsonb_typeof(state_json#>'{provenance_context,runtime_provenance,model,identifier}') = 'string'
                  AND length(state_json#>>'{provenance_context,runtime_provenance,model,identifier}') BETWEEN 1 AND 160
                ORDER BY recorded_at DESC, state_id DESC LIMIT $3
                """,
                identity.identity_id, observed_before, max(1, min(limit, 32)),
            )
        return [dict(row) for row in rows]

    async def find_agent_state_id_for_checkpoint(
        self,
        conn,
        checkpoint_uuid,
        *,
        identity_id: Optional[int] = None,
    ) -> Optional[int]:
        """Look up an existing state_id for a checkpoint on the caller's connection."""
        if identity_id is not None:
            state_id = await conn.fetchval(
                """
                SELECT state_id FROM core.agent_state
                WHERE checkpoint_id = $1 AND identity_id = $2
                LIMIT 1
                """,
                checkpoint_uuid,
                identity_id,
            )
        else:
            state_id = await conn.fetchval(
                """
                SELECT state_id FROM core.agent_state
                WHERE checkpoint_id = $1
                LIMIT 1
                """,
                checkpoint_uuid,
            )
        return int(state_id) if state_id is not None else None

    async def insert_agent_state_in_tx(
        self,
        conn,
        *,
        identity_id: int,
        entropy: float,
        integrity: float,
        void: float,
        regime: str,
        coherence: float,
        state_json: Optional[Dict[str, Any]] = None,
        risk_score: Optional[float] = None,
        epistemic_class: Optional[str] = None,
        checkpoint_id: Optional[str] = None,
    ) -> int:
        """Insert an assessed state row on the caller's connection/transaction.

        Uses ``clock_timestamp()`` for ``recorded_at`` when ``checkpoint_id``
        is present so concurrent transactions do not collide on
        ``UNIQUE (identity_id, recorded_at)`` ahead of ``ON CONFLICT (checkpoint_id)``.
        """
        import asyncpg
        import uuid as _uuid
        from config.governance_config import GovernanceConfig

        payload = dict(state_json or {})
        if epistemic_class is not None:
            payload.setdefault("epistemic_class", epistemic_class)
        cp_uuid = _uuid.UUID(str(checkpoint_id)) if checkpoint_id is not None else None
        # stability_index is omitted deliberately — retired in 20684dd1,
        # made nullable by migration 058, so the column lands as NULL
        # ("not measured") instead of a hardcoded float that reads as one.
        if cp_uuid is not None:
            for attempt in range(3):
                try:
                    # Nested transaction acts as a PostgreSQL SAVEPOINT inside
                    # commit_checkpoint_assessment's outer transaction so a
                    # recorded_at microsecond collision never poisons the outer
                    # transaction with 25P02 InFailedSQLTransactionError.
                    async with conn.transaction():
                        state_id = await conn.fetchval(
                            """
                            INSERT INTO core.agent_state
                                (identity_id, recorded_at, entropy, integrity, volatility, regime,
                                 coherence, state_json, epoch, risk_score, epistemic_class,
                                 checkpoint_id)
                            VALUES (
                                $1,
                                clock_timestamp() + make_interval(secs => $12::double precision),
                                $2, $3, $4, $5, $6, $7, $8, $9, $10, $11
                            )
                            ON CONFLICT (checkpoint_id) WHERE checkpoint_id IS NOT NULL DO NOTHING
                            RETURNING state_id
                            """,
                            identity_id, entropy, integrity, void,  # void maps to volatility column
                            regime, coherence, json.dumps(payload),
                            GovernanceConfig.CURRENT_EPOCH,
                            risk_score,
                            epistemic_class,
                            cp_uuid,
                            attempt * 0.000001,
                        )
                    break
                except asyncpg.UniqueViolationError:
                    existing = await self.find_agent_state_id_for_checkpoint(
                        conn, cp_uuid, identity_id=identity_id,
                    )
                    if existing is not None:
                        return existing
                    if attempt == 2:
                        raise
            if state_id is None:
                state_id = await self.find_agent_state_id_for_checkpoint(
                    conn, cp_uuid, identity_id=identity_id,
                )
            return state_id
        state_id = await conn.fetchval(
            """
            INSERT INTO core.agent_state
                (identity_id, entropy, integrity, volatility, regime,
                 coherence, state_json, epoch, risk_score, epistemic_class)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
            RETURNING state_id
            """,
            identity_id, entropy, integrity, void,  # void maps to volatility column
            regime, coherence, json.dumps(payload),
            GovernanceConfig.CURRENT_EPOCH,
            risk_score,
            epistemic_class,
        )
        return state_id

    async def record_agent_state(
        self,
        identity_id: int,
        entropy: float,
        integrity: float,
        void: float,
        regime: str,
        coherence: float,
        state_json: Optional[Dict[str, Any]] = None,
        risk_score: Optional[float] = None,
        epistemic_class: Optional[str] = None,
        checkpoint_id: Optional[str] = None,
    ) -> int:
        async with self.acquire() as conn:
            return await self.insert_agent_state_in_tx(
                conn,
                identity_id=identity_id,
                entropy=entropy,
                integrity=integrity,
                void=void,
                regime=regime,
                coherence=coherence,
                state_json=state_json,
                risk_score=risk_score,
                epistemic_class=epistemic_class,
                checkpoint_id=checkpoint_id,
            )

    async def count_agent_states(
        self,
        identity_id: int,
        *,
        exclude_synthetic: bool = True,
    ) -> int:
        """Count committed state rows for an identity in the current epoch."""
        from config.governance_config import GovernanceConfig

        synthetic_clause = "AND COALESCE(synthetic, false) = false" if exclude_synthetic else ""
        async with self.acquire() as conn:
            val = await conn.fetchval(
                f"""
                SELECT COUNT(*)
                FROM core.agent_state
                WHERE identity_id = $1 AND epoch = $2 {synthetic_clause}
                """,
                identity_id,
                GovernanceConfig.CURRENT_EPOCH,
            )
            return int(val or 0)

    async def get_agent_state_by_checkpoint_id(
        self,
        *,
        identity_id: int,
        checkpoint_id: str,
        agent_id: str = "",
    ) -> Optional[AgentStateRecord]:
        """Look up the assessed state row linked to one checkpoint for one identity."""
        import uuid as _uuid

        cp_uuid = _uuid.UUID(str(checkpoint_id))
        async with self.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT s.state_id, s.identity_id, $3::text AS agent_id, s.recorded_at,
                       s.entropy, s.integrity, s.volatility,
                       s.regime, s.coherence, s.state_json, s.epistemic_class,
                       s.risk_score
                FROM core.agent_state s
                WHERE s.identity_id = $1
                  AND s.checkpoint_id = $2
                LIMIT 1
                """,
                identity_id,
                cp_uuid,
                str(agent_id or ""),
            )
            if not row:
                return None
            record = self._row_to_agent_state(row)
            if row["risk_score"] is not None and record.state_json.get("risk_score") is None:
                record.state_json["risk_score"] = float(row["risk_score"])
            return record

    async def record_bootstrap_state(
        self,
        identity_id: int,
        entropy: float,
        integrity: float,
        void: float,
        regime: str,
        coherence: float,
        state_json: Dict[str, Any],
    ) -> tuple[int, bool]:
        """Insert a synthetic bootstrap row, idempotent on (identity_id) via the
        unique partial index from migration 018. Returns (state_id, was_written).

        On UniqueViolationError (race lost or already-bootstrapped), looks up
        the existing bootstrap row and returns its state_id with was_written=False.
        Callers use was_written to populate `bootstrap.written` in the response.
        """
        import asyncpg
        from config.governance_config import GovernanceConfig
        payload = dict(state_json)
        payload.setdefault("epistemic_class", "synthetic")
        async with self.acquire() as conn:
            try:
                state_id = await conn.fetchval(
                    """
                    INSERT INTO core.agent_state
                        (identity_id, entropy, integrity, volatility,
                         regime, coherence, state_json, epoch, synthetic, epistemic_class)
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, true, 'synthetic')
                    RETURNING state_id
                    """,
                    identity_id, entropy, integrity, void,
                    regime, coherence, json.dumps(payload),
                    GovernanceConfig.CURRENT_EPOCH,
                )
                return state_id, True
            except asyncpg.UniqueViolationError:
                existing = await conn.fetchval(
                    """
                    SELECT state_id FROM core.agent_state
                    WHERE identity_id = $1 AND synthetic = true
                    """,
                    identity_id,
                )
                return existing, False

    async def get_bootstrap_state(
        self,
        identity_id: int,
    ) -> Optional[Dict[str, Any]]:
        """Return the bootstrap row for an identity, or None if absent.

        Returns {state_id, state_json} — the digest is read from state_json
        by the handler, not pulled out as a separate column.
        """
        async with self.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT state_id, state_json
                FROM core.agent_state
                WHERE identity_id = $1 AND synthetic = true
                """,
                identity_id,
            )
            if row is None:
                return None
            state_json = row["state_json"]
            if isinstance(state_json, str):
                state_json = json.loads(state_json)
            return {"state_id": row["state_id"], "state_json": state_json}

    async def is_substrate_earned(self, agent_id: str) -> bool:
        """Substrate-earned check for the bootstrap-checkin exemption (§3.5).

        True iff the agent_id is registered in core.substrate_claims (S19's
        canonical resident-attestation registry) OR appears in the small
        Pi-resident allowlist for cross-substrate cases like Lumen.
        """
        from src.mcp_handlers.identity.bootstrap_checkin import (
            PI_RESIDENT_ALLOWLIST,
        )
        if agent_id in PI_RESIDENT_ALLOWLIST:
            return True
        async with self.acquire() as conn:
            return bool(
                await conn.fetchval(
                    "SELECT 1 FROM core.substrate_claims WHERE agent_id = $1",
                    agent_id,
                )
            )

    async def list_bootstrap_only_agents(
        self,
        min_age_hours: int = 24,
        limit: int = 200,
    ) -> List[Dict[str, Any]]:
        """Agents with a bootstrap row but no measured check-in past the age window.

        This is the validation surface for onboard-bootstrap-checkin §6 —
        the population the proposal exists to count. The default 24-hour
        window filters out agents that just onboarded and may genuinely be
        about to check in; a positive count past 24h means the agent
        bootstrapped and went silent.

        Returns most-recent bootstraps first. Row shape:
          {agent_id, identity_id, bootstrap_state_id, bootstrap_recorded_at,
           bootstrap_age_hours, display_name}
        """
        async with self.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT i.agent_id,
                       i.identity_id,
                       b.state_id AS bootstrap_state_id,
                       b.recorded_at AS bootstrap_recorded_at,
                       EXTRACT(EPOCH FROM (now() - b.recorded_at)) / 3600.0
                           AS bootstrap_age_hours,
                       (i.metadata->>'display_name') AS display_name
                FROM core.identities i
                JOIN core.agent_state b
                  ON b.identity_id = i.identity_id
                  AND b.synthetic = true
                WHERE NOT EXISTS (
                    SELECT 1 FROM core.agent_state m
                    WHERE m.identity_id = i.identity_id
                      AND m.synthetic = false
                )
                  AND b.recorded_at <= now() - ($1 * interval '1 hour')
                ORDER BY b.recorded_at DESC
                LIMIT $2
                """,
                min_age_hours, limit,
            )
            return [dict(r) for r in rows]

    async def count_bootstrap_only_agents(
        self,
        min_age_hours: int = 24,
    ) -> int:
        """Count of agents bootstrapped past the age window with no measured
        check-in. Cheap query for dashboard count badges."""
        async with self.acquire() as conn:
            return int(
                await conn.fetchval(
                    """
                    SELECT COUNT(*)
                    FROM core.identities i
                    JOIN core.agent_state b
                      ON b.identity_id = i.identity_id
                      AND b.synthetic = true
                    WHERE NOT EXISTS (
                        SELECT 1 FROM core.agent_state m
                        WHERE m.identity_id = i.identity_id
                          AND m.synthetic = false
                    )
                      AND b.recorded_at <= now() - ($1 * interval '1 hour')
                    """,
                    min_age_hours,
                )
                or 0
            )

    async def get_latest_agent_state(
        self,
        identity_id: int,
    ) -> Optional[AgentStateRecord]:
        """Latest measured state for an identity. Bootstrap (synthetic) rows
        are excluded by default per onboard-bootstrap-checkin §4.1; this is
        the user-visible "what is this agent's current state" question, and
        a synthetic anchor is not the answer."""
        from config.governance_config import GovernanceConfig
        async with self.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT s.state_id, s.identity_id, i.agent_id, s.recorded_at,
                       s.entropy, s.integrity, s.volatility,
                       s.regime, s.coherence, s.state_json, s.epistemic_class
                FROM core.agent_state s
                JOIN core.identities i ON i.identity_id = s.identity_id
                WHERE s.identity_id = $1 AND s.epoch = $2
                  AND s.synthetic = false
                ORDER BY s.recorded_at DESC
                LIMIT 1
                """,
                identity_id, GovernanceConfig.CURRENT_EPOCH,
            )
            if not row:
                return None
            return self._row_to_agent_state(row)

    async def get_latest_state_json_block(
        self,
        identity_id: int,
        key: str,
    ) -> Optional[Any]:
        """The value of ``state_json[key]`` on the newest measured row that carries it.

        For display blocks that not every row carries, where the latest row
        may lack the key while an older one holds it. Returns None when no row
        of this identity carries the key.
        """
        from config.governance_config import GovernanceConfig
        async with self.acquire() as conn:
            value = await conn.fetchval(
                """
                SELECT s.state_json -> $3
                FROM core.agent_state s
                WHERE s.identity_id = $1 AND s.epoch = $2
                  AND s.synthetic = false
                  AND s.state_json ? $3
                ORDER BY s.recorded_at DESC
                LIMIT 1
                """,
                identity_id, GovernanceConfig.CURRENT_EPOCH, key,
            )
        if isinstance(value, str):
            try:
                return json.loads(value)
            except (TypeError, ValueError):
                return None
        return value

    async def get_agent_state_history(
        self,
        identity_id: int,
        limit: int = 100,
        exclude_synthetic: bool = False,
    ) -> List[AgentStateRecord]:
        """State-row history for an identity.

        Per onboard-bootstrap-checkin §4 inclusion rule #2 ("Identity audit /
        lineage queries"), the default INCLUDES synthetic rows — history is
        the audit/lineage record and legitimately wants the full picture.
        Bootstrap rows in the result carry their flag in `state_json` (and
        the underlying row's `synthetic` column is true) so callers can
        introspect.

        Set `exclude_synthetic=True` for measured-only history reads. The
        canonical caller for that mode is `hydrate_from_db_if_fresh` in
        agent_monitor_state.py — the in-memory monitor must NEVER be seeded
        from a synthetic row, because every downstream consumer of
        monitor.state (self-recovery, dialectic, trajectory ODE) treats
        seeded values as measured. See
 sites #5/#6.
        """
        from config.governance_config import GovernanceConfig
        async with self.acquire() as conn:
            base_sql = """
                SELECT s.state_id, s.identity_id, i.agent_id, s.recorded_at,
                       s.entropy, s.integrity, s.volatility,
                       s.regime, s.coherence, s.state_json, s.epistemic_class
                FROM core.agent_state s
                JOIN core.identities i ON i.identity_id = s.identity_id
                WHERE s.identity_id = $1 AND s.epoch = $2
            """
            if exclude_synthetic:
                base_sql += " AND s.synthetic = false"
            base_sql += " ORDER BY s.recorded_at DESC LIMIT $3"
            rows = await conn.fetch(
                base_sql,
                identity_id, GovernanceConfig.CURRENT_EPOCH, limit,
            )
            return [self._row_to_agent_state(r) for r in rows]

    async def get_all_latest_agent_states(self) -> list[AgentStateRecord]:
        """Get latest measured state per identity in the current epoch.

        One index probe per identity on `(identity_id, recorded_at DESC)
        WHERE synthetic = false`, so cost follows the number of identities and
        not the number of state rows, and the result is current as of the
        call. Bootstrap rows never appear here (`synthetic = false`). Per
        onboard-bootstrap-checkin §4.1.

        This replaced a read of `core.mv_latest_agent_states`. That read
        selected `epistemic_class`, which the matview does not carry on
        deployments that predate migration 040, so it raised on every call and
        fell back to `DISTINCT ON` over all of `core.agent_state`: a sort that
        spills to disk. The matview is no longer read or refreshed by the
        server; see `LATEST_MEASURED_STATE_FROM`.
        """
        from config.governance_config import GovernanceConfig
        async with self.acquire() as conn:
            rows = await conn.fetch(
                f"""
                SELECT s.state_id, i.identity_id, i.agent_id, s.recorded_at,
                       s.entropy, s.integrity, s.volatility,
                       s.regime, s.coherence, s.state_json, s.epistemic_class
                {LATEST_MEASURED_STATE_FROM}
                WHERE s.epoch = $1
                """,
                GovernanceConfig.CURRENT_EPOCH,
            )
            return [self._row_to_agent_state(r) for r in rows]

    async def get_latest_agent_list_summaries(
        self,
        agent_ids: Optional[Sequence[str]] = None,
    ) -> list[AgentStateRecord]:
        """Get latest measured state summaries without transferring full state_json blobs.

        Unpacks ``s.state_json`` at most once per row in PostgreSQL via
        ``jsonb_each`` and projects the 10 scalar keys, lean ``behavioral_eisv``
        reading counters, and ``eisv_telemetry.measurement.{primary,ode}``
        headers read by ``_persisted_state_metrics`` / ``_row_to_agent_state``,
        avoiding repeated per-key TOAST reads as well as multi-megabyte
        ``state_json`` history-array and derivation wire transfer.
        """
        if agent_ids is not None:
            ids = list(dict.fromkeys(str(aid) for aid in agent_ids if aid))
            if not ids:
                return []
        else:
            ids = None

        from config.governance_config import GovernanceConfig

        summary_json_sql = """
            CASE
                WHEN jsonb_typeof(s.state_json) = 'object' THEN
                    COALESCE(
                        (
                            SELECT jsonb_object_agg(
                                e.key,
                                CASE
                                    WHEN e.key = 'eisv_telemetry' THEN
                                        jsonb_build_object(
                                            'measurement',
                                            jsonb_strip_nulls(
                                                jsonb_build_object(
                                                    'primary', e.value#>'{measurement,primary}',
                                                    'ode', e.value#>'{measurement,ode}'
                                                )
                                            )
                                        )
                                    ELSE e.value
                                END
                            )
                            FROM jsonb_each(s.state_json) AS e(key, value)
                            WHERE e.key = ANY(ARRAY[
                                'E', 'risk_score', 'risk_score_source', 'health_status',
                                'void_active', 'coherence_source', 'coherence_role',
                                'phi', 'verdict', 'lambda1', 'behavioral_eisv', 'eisv_telemetry'
                            ]::text[])
                              AND (
                                  e.key <> 'eisv_telemetry'
                                  OR jsonb_typeof(e.value->'measurement') = 'object'
                              )
                        ),
                        '{}'::jsonb
                    )
                ELSE '{}'::jsonb
            END AS state_json
        """

        async with self.acquire() as conn:
            if ids is not None and len(ids) <= 500:
                rows = await conn.fetch(
                    f"""
                    SELECT s.state_id, i.identity_id, i.agent_id, s.recorded_at,
                           s.entropy, s.integrity, s.volatility,
                           s.regime, s.coherence, {summary_json_sql}, s.epistemic_class
                    {LATEST_MEASURED_STATE_FROM}
                    WHERE i.agent_id = ANY($2::text[])
                      AND s.epoch = $1
                    """,
                    GovernanceConfig.CURRENT_EPOCH,
                    ids,
                )
                return [self._row_to_agent_state(r) for r in rows]

            rows = await conn.fetch(
                f"""
                SELECT s.state_id, i.identity_id, i.agent_id, s.recorded_at,
                       s.entropy, s.integrity, s.volatility,
                       s.regime, s.coherence, {summary_json_sql}, s.epistemic_class
                {LATEST_MEASURED_STATE_FROM}
                WHERE s.epoch = $1
                """,
                GovernanceConfig.CURRENT_EPOCH,
            )
            if ids is not None:
                wanted = set(ids)
                return [
                    self._row_to_agent_state(r)
                    for r in rows
                    if r["agent_id"] in wanted
                ]
            return [self._row_to_agent_state(r) for r in rows]

    async def reconstruct_eisv_series(
        self,
        agent_id: str,
        window: timedelta,
        *,
        epoch: Optional[int] = None,
    ) -> Dict[str, List[float]]:
        """Reconstruct per-dimension EISV series for an agent over a window.

        R1 helper consumed by `score_trajectory_continuity` (PR 2). Returns
        `{'E': [...], 'I': [...], 'S': [...], 'V': [...]}` ordered by
        `recorded_at` ascending. Empty list per dimension when no rows in
        window — caller (the score primitive) handles exclusion-from-average
        per design doc §v3.3-H.C4.

        Filters:
        - `epoch = GovernanceConfig.CURRENT_EPOCH` (default; pass explicitly to
          override for replay/historical analysis). Mirrors the same filter
          shape used in `get_latest_agent_state` and `get_all_latest_agent_states`.
        - `synthetic = false` — bootstrap rows are claimed-genesis anchors, not
          earned trajectory. R1 plausibility is about earned trajectory shape,
          so synthetic anchors must not inflate similarity scores. (Same posture
          as `get_all_latest_agent_states` per onboard-bootstrap-checkin §4.1.)

        Dimension key 'V' maps to SQL column 'volatility' per the project
        convention; see `_row_to_agent_state` for the analogous Python field
        name 'void' ↔ SQL 'volatility'. R1 uses the user-facing 'V' label
        (matches paper terminology and identity.md ontology lexicon).

 See: §v3.1 'New helper',
             §v3.3-A 'audit-only persistence' (consumes this output),
             §v3.3-F 'epoch column reference'.
        """
        if epoch is None:
            from config.governance_config import GovernanceConfig
            epoch = GovernanceConfig.CURRENT_EPOCH

        async with self.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT s.entropy, s.integrity, s.volatility, s.state_json,
                       s.recorded_at
                FROM core.agent_state s
                JOIN core.identities i ON i.identity_id = s.identity_id
                WHERE i.agent_id = $1
                  AND s.epoch = $2
                  AND s.synthetic = false
                  AND s.recorded_at >= NOW() - $3::interval
                ORDER BY s.recorded_at ASC
                """,
                agent_id, epoch, window,
            )

        # Column → EISV mapping per db/base.py: state_json.E → E,
        # integrity → I, entropy → S, volatility → V. The stability_index
        # column was retired in commit 20684dd1 (2026-03-26); migration 058
        # made it nullable and nothing writes or reads it any more.
        series: Dict[str, List[float]] = {"E": [], "I": [], "S": [], "V": []}
        for row in rows:
            sj_raw = row["state_json"]
            sj = json.loads(sj_raw) if isinstance(sj_raw, str) else (sj_raw or {})
            series["E"].append(float(sj.get("E", 0.5)))
            series["I"].append(float(row["integrity"]))
            series["S"].append(float(row["entropy"]))
            series["V"].append(float(row["volatility"]))
        return series

    async def get_recent_cross_agent_activity(
        self,
        exclude_identity_id: int,
        minutes: int = 60,
    ) -> list[dict]:
        """Get recent measured activity from other agents, grouped by agent.

        Returns list of dicts with agent_id, recorded_at (most recent), count.
        Bootstrap (synthetic) rows are excluded — the COUNT is "how many real
        check-ins" and a session-start anchor is not activity. Per onboard-
        bootstrap-checkin §4.1.
        """
        from config.governance_config import GovernanceConfig
        window = minutes or GovernanceConfig.TEMPORAL_CROSS_AGENT_MINUTES
        async with self.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT i.agent_id,
                       MAX(s.recorded_at) as recorded_at,
                       COUNT(*) as count
                FROM core.agent_state s
                JOIN core.identities i ON i.identity_id = s.identity_id
                WHERE s.identity_id != $1
                  AND s.recorded_at > now() - ($2 * interval '1 minute')
                  AND s.epoch = $3
                  AND s.synthetic = false
                GROUP BY i.agent_id
                ORDER BY MAX(s.recorded_at) DESC
                LIMIT 5
                """,
                exclude_identity_id, window, GovernanceConfig.CURRENT_EPOCH,
            )
            return [dict(r) for r in rows]

    def _row_to_agent_state(self, row) -> AgentStateRecord:
        sj = json.loads(row["state_json"]) if isinstance(row["state_json"], str) else (row["state_json"] or {})
        try:
            epistemic_class = row["epistemic_class"]
        except (KeyError, IndexError):
            epistemic_class = None
        if epistemic_class is not None:
            sj.setdefault("epistemic_class", epistemic_class)
        return AgentStateRecord(
            state_id=row["state_id"],
            identity_id=row["identity_id"],
            agent_id=row["agent_id"],
            recorded_at=row["recorded_at"],
            energy=sj.get("E", 0.5),
            entropy=row["entropy"],
            integrity=row["integrity"],
            void=row["volatility"],  # Map database column 'volatility' to 'void' field
            regime=row["regime"],
            coherence=row["coherence"],
            epistemic_class=epistemic_class,
            state_json=sj,
        )


async def fetch_timeline_checkins(
    conn,
    *,
    start,
    identity_ids: Optional[List[int]],
    classes: List[str],
    limit: int,
) -> list:
    """Measured check-ins since `start`, newest first, for GET /v1/timeline.

    `identity_ids` None reads every agent. `classes` filters on the epistemic
    class (agent report vs substrate). Synthetic bootstrap rows are excluded.
    Each row carries its `state_id`, the stored report excerpt and the
    confidence the agent reported, each None where the row has none;
    `has_self_report` says whether the row recorded a self-report at all.
    """
    return await conn.fetch(
        """
        SELECT s.state_id, s.recorded_at, s.identity_id,
               coalesce(s.epistemic_class,
                        s.state_json->>'epistemic_class') AS epistemic_class,
               s.state_json->>'action' AS action,
               s.state_json->>'verdict' AS verdict,
               s.state_json->>'report_excerpt' AS report_excerpt,
               s.state_json #>> '{eisv_telemetry,self_report,confidence_reported}'
                   AS confidence_reported,
               coalesce(jsonb_typeof(s.state_json #> '{eisv_telemetry,self_report}')
                        = 'object', false) AS has_self_report,
               s.risk_score
        FROM core.agent_state s
        WHERE s.recorded_at >= $1 AND s.synthetic = false
          AND ($2::bigint[] IS NULL OR s.identity_id = ANY($2::bigint[]))
          AND coalesce(s.epistemic_class,
                       s.state_json->>'epistemic_class') = ANY($3::text[])
        ORDER BY s.recorded_at DESC
        LIMIT $4
        """,
        start, identity_ids, classes, limit,
    )


# The monitor emits safe/0 when evidence is insufficient. Only that explicit
# placeholder is unscored. Keep measured zeros, legacy scores without a source,
# and positive scores from independent verification. Never rewrite state.
_REPORTABLE_RISK_SQL = """
CASE WHEN risk_score = 0 AND
          state_json #>> '{eisv_telemetry,policy_evaluation,inputs,verdict_source}' = 'insufficient_reading'
     THEN NULL ELSE risk_score END
"""

DAILY_GOVERNANCE_TREND_SQL = f"""
WITH readings AS MATERIALIZED (
    SELECT (recorded_at AT TIME ZONE 'UTC')::date AS day,
           {_REPORTABLE_RISK_SQL} AS risk,
           state_json->>'action' AS action
    FROM core.agent_state
    WHERE recorded_at >= $1 AND synthetic = false
)
SELECT day, sum(risk) AS risk_sum, count(risk) AS risk_n,
       count(*) - count(risk) AS unscored,
       count(*) FILTER (WHERE action = 'guide') AS guide,
       count(*) FILTER (WHERE action NOT IN ('approve', 'guide')) AS pause
FROM readings
GROUP BY 1
ORDER BY 1
"""


async def fetch_daily_governance_trend_rows(conn, since) -> list:
    """Daily governance trend aggregates over measured agent check-ins."""
    return await conn.fetch(DAILY_GOVERNANCE_TREND_SQL, since)


SYNTHETIC_STATE_SQL = """
SELECT
    synthetic,
    COUNT(*) AS rows,
    COUNT(DISTINCT identity_id) AS identities,
    MIN(recorded_at) AS first_seen,
    MAX(recorded_at) AS last_seen
FROM core.agent_state
GROUP BY synthetic
ORDER BY synthetic
"""


async def count_measured_checkins_by_identity_ids(
    conn, identity_ids: List[int], window
) -> list:
    """Count non-synthetic check-ins per identity_id within `window`."""
    if not identity_ids:
        return []
    return await conn.fetch(
        """
        SELECT identity_id, count(*) AS n
          FROM core.agent_state
         WHERE identity_id = ANY($1::bigint[])
           AND recorded_at > now() - $2::interval
           AND synthetic IS NOT TRUE
         GROUP BY identity_id
        """,
        identity_ids,
        window,
    )


async def fetch_latest_durable_eisv_for_identities(
    conn, identity_ids: List[int]
):
    """Fetch the newest non-synthetic EISV state row across `identity_ids`."""
    if not identity_ids:
        return None
    return await conn.fetchrow(
        """
        SELECT s.recorded_at,
               (s.state_json->>'E')::real AS e,
               s.integrity AS i, s.entropy AS s_entropy, s.volatility AS v,
               s.coherence, s.risk_score,
               s.state_json->>'verdict' AS verdict,
               s.state_json->>'action'  AS action,
               s.state_json #>> '{eisv_telemetry,measurement,primary,source}' AS eisv_source,
               s.state_json->'behavioral_eisv' AS behavioral_eisv
        FROM core.agent_state s
        WHERE s.identity_id = ANY($1::bigint[])
          AND s.synthetic = false
        ORDER BY s.recorded_at DESC
        LIMIT 1
        """,
        identity_ids,
    )


EISV_TELEMETRY_STATE_HEALTH_SQL = """
WITH state_rows AS MATERIALIZED (
    SELECT
        s.identity_id,
        s.recorded_at,
        date_trunc('day', s.recorded_at)::date AS day,
        s.risk_score::double precision AS state_risk,
        s.coherence::double precision AS state_coherence,
        s.state_json->>'verdict' AS state_verdict,
        s.state_json->'eisv_telemetry' AS envelope
    FROM core.agent_state s
    WHERE s.synthetic IS NOT TRUE
      AND s.recorded_at >= now() - make_interval(days => $1)
),
extracted AS NOT MATERIALIZED (
    SELECT
        *,
        coalesce(jsonb_typeof(envelope) <> 'null', false) AS envelope_present,
        coalesce(
            jsonb_typeof(envelope) = 'object'
            AND envelope->>'schema' = 'eisv.telemetry.v1',
            false
        ) AS envelope_valid,
        envelope #>> '{measurement,primary,source}' AS primary_source,
        CASE
            WHEN envelope #>> '{measurement,primary,source}' = 'behavioral'
            THEN coalesce(
                envelope #>> '{measurement,behavioral,observation_source}',
                envelope #>> '{measurement,submitted_sensor,source}',
                envelope #>> '{measurement,primary,source}',
                'unknown'
            )
            ELSE coalesce(
                envelope #>> '{measurement,primary,source}',
                envelope #>> '{measurement,behavioral,observation_source}',
                envelope #>> '{measurement,submitted_sensor,source}',
                'unknown'
            )
        END AS measurement_source,
        CASE
            WHEN jsonb_typeof(envelope #> '{measurement,behavioral,confidence}') = 'number'
            THEN (envelope #>> '{measurement,behavioral,confidence}')::double precision
        END AS behavioral_confidence,
        envelope #>> '{measurement,behavioral,warmup,phase}' AS warmup_phase,
        CASE
            WHEN jsonb_typeof(envelope #> '{measurement,behavioral,warmup,is_baselined}') = 'boolean'
            THEN (envelope #>> '{measurement,behavioral,warmup,is_baselined}')::boolean
        END AS is_baselined,
        CASE
            WHEN jsonb_typeof(envelope #> '{derivation,missing_inputs}') = 'array'
            THEN envelope #> '{derivation,missing_inputs}'
            ELSE '[]'::jsonb
        END AS missing_inputs,
        envelope #>> '{policy_evaluation,action}' AS policy_action,
        envelope #>> '{policy_evaluation,inputs,verdict}' AS policy_verdict,
        envelope #>> '{policy_evaluation,inputs,primary_eisv_source}' AS policy_source,
        envelope #>> '{policy_evaluation,inputs,verdict_source}' AS policy_verdict_source,
        CASE
            WHEN jsonb_typeof(envelope #> '{policy_evaluation,inputs,risk_score}') = 'number'
            THEN (envelope #>> '{policy_evaluation,inputs,risk_score}')::double precision
        END AS policy_risk,
        envelope #>> '{policy_evaluation,maturity_gate,outcome}' AS maturity_outcome,
        envelope #>> '{policy_evaluation,maturity_gate,schema}' AS maturity_schema,
        envelope #>> '{policy_evaluation,maturity_gate,measurement_phase}' AS measurement_phase,
        envelope #>> '{policy_evaluation,maturity_gate,ineligibility_reason}' AS maturity_ineligibility_reason,
        envelope #>> '{policy_evaluation,maturity_gate,reset_reason}' AS maturity_reset_reason,
        CASE
            WHEN jsonb_typeof(envelope #> '{policy_evaluation,maturity_gate,measurement_ready}') = 'boolean'
            THEN (envelope #>> '{policy_evaluation,maturity_gate,measurement_ready}')::boolean
        END AS measurement_ready,
        CASE
            WHEN jsonb_typeof(envelope #> '{policy_evaluation,maturity_gate,eligible}') = 'boolean'
            THEN (envelope #>> '{policy_evaluation,maturity_gate,eligible}')::boolean
        END AS maturity_eligible,
        CASE
            WHEN jsonb_typeof(envelope #> '{policy_evaluation,maturity_gate,would_defer}') = 'boolean'
            THEN (envelope #>> '{policy_evaluation,maturity_gate,would_defer}')::boolean
        END AS maturity_would_defer,
        CASE
            WHEN jsonb_typeof(envelope #> '{policy_evaluation,maturity_gate,confirmation_count}') = 'number'
            THEN (envelope #>> '{policy_evaluation,maturity_gate,confirmation_count}')::integer
        END AS confirmation_count,
        CASE
            WHEN jsonb_typeof(envelope #> '{policy_evaluation,maturity_gate,confirmations_required}') = 'number'
            THEN (envelope #>> '{policy_evaluation,maturity_gate,confirmations_required}')::integer
        END AS confirmations_required,
        CASE
            WHEN jsonb_typeof(envelope #> '{policy_evaluation,maturity_gate,actuation_enabled}') = 'boolean'
            THEN (envelope #>> '{policy_evaluation,maturity_gate,actuation_enabled}')::boolean
        END AS maturity_actuation_enabled,
        CASE
            WHEN jsonb_typeof(envelope #> '{policy_evaluation,maturity_gate,actuation_ready}') = 'boolean'
            THEN (envelope #>> '{policy_evaluation,maturity_gate,actuation_ready}')::boolean
        END AS maturity_actuation_ready,
        CASE
            WHEN jsonb_typeof(envelope #> '{policy_evaluation,maturity_gate,actuation_applied}') = 'boolean'
            THEN (envelope #>> '{policy_evaluation,maturity_gate,actuation_applied}')::boolean
        END AS maturity_actuation_applied,
        envelope #>> '{enforcement,basis}' AS enforcement_basis,
        CASE
            WHEN jsonb_typeof(envelope #> '{enforcement,requested}') = 'boolean'
            THEN (envelope #>> '{enforcement,requested}')::boolean
        END AS enforcement_requested,
        CASE
            WHEN jsonb_typeof(envelope #> '{enforcement,applied}') = 'boolean'
            THEN (envelope #>> '{enforcement,applied}')::boolean
        END AS enforcement_applied
    FROM state_rows
),
normalized AS MATERIALIZED (
    SELECT
        identity_id,
        recorded_at,
        day,
        envelope_present,
        envelope_valid,
        primary_source,
        measurement_source,
        is_baselined,
        missing_inputs,
        maturity_outcome,
        maturity_ineligibility_reason,
        maturity_reset_reason,
        measurement_ready,
        maturity_eligible,
        maturity_would_defer,
        maturity_actuation_enabled,
        maturity_actuation_ready,
        maturity_actuation_applied,
        enforcement_basis,
        enforcement_requested,
        enforcement_applied,
        array_remove(ARRAY[
            CASE WHEN envelope_present AND NOT envelope_valid
                 THEN 'unsupported_envelope_schema' END,
            CASE WHEN envelope_valid AND (
                           nullif(envelope->>'measurement_id', '') IS NULL
                        OR nullif(envelope->>'observed_at', '') IS NULL
                        OR nullif(primary_source, '') IS NULL
                        OR jsonb_typeof(envelope #> '{measurement,primary,values}')
                               IS DISTINCT FROM 'object'
                        OR jsonb_typeof(envelope #> '{measurement,primary,values,E}')
                               IS DISTINCT FROM 'number'
                        OR jsonb_typeof(envelope #> '{measurement,primary,values,I}')
                               IS DISTINCT FROM 'number'
                        OR jsonb_typeof(envelope #> '{measurement,primary,values,S}')
                               IS DISTINCT FROM 'number'
                        OR jsonb_typeof(envelope #> '{measurement,primary,values,V}')
                               IS DISTINCT FROM 'number'
                       )
                 THEN 'measurement_contract_missing' END,
            CASE WHEN envelope_valid AND (
                           jsonb_typeof(envelope->'derivation') IS DISTINCT FROM 'object'
                        OR jsonb_typeof(envelope #> '{derivation,missing_inputs}')
                               IS DISTINCT FROM 'array'
                       )
                 THEN 'derivation_contract_missing' END,
            CASE WHEN envelope_valid AND (
                           jsonb_typeof(envelope->'policy_evaluation')
                               IS DISTINCT FROM 'object'
                        OR jsonb_typeof(envelope #> '{policy_evaluation,inputs}')
                               IS DISTINCT FROM 'object'
                        OR nullif(policy_action, '') IS NULL
                        OR nullif(policy_verdict, '') IS NULL
                        OR nullif(policy_source, '') IS NULL
                        OR nullif(policy_verdict_source, '') IS NULL
                        OR policy_risk IS NULL
                       )
                 THEN 'policy_contract_missing' END,
            CASE WHEN envelope_valid AND (
                           jsonb_typeof(envelope #> '{policy_evaluation,maturity_gate}')
                               IS DISTINCT FROM 'object'
                        OR maturity_schema IS DISTINCT FROM 'eisv.cold-start-confirmation.v1'
                        OR nullif(maturity_outcome, '') IS NULL
                        OR nullif(measurement_phase, '') IS NULL
                        OR measurement_ready IS NULL
                        OR maturity_eligible IS NULL
                        OR maturity_would_defer IS NULL
                        OR confirmation_count IS NULL
                        OR confirmations_required IS NULL
                        OR maturity_actuation_enabled IS NULL
                        OR maturity_actuation_ready IS NULL
                        OR maturity_actuation_applied IS NULL
                       )
                 THEN 'maturity_gate_contract_missing' END,
            CASE WHEN envelope_valid AND (
                           enforcement_requested IS NULL
                        OR enforcement_applied IS NULL
                        OR nullif(enforcement_basis, '') IS NULL
                       )
                 THEN 'enforcement_contract_missing' END,
            CASE WHEN envelope_valid AND policy_risk IS NOT NULL AND state_risk IS NOT NULL
                           AND abs(policy_risk - state_risk) > 0.000001
                 THEN 'policy_risk_mismatch' END,
            CASE WHEN envelope_valid AND policy_verdict IS NOT NULL AND state_verdict IS NOT NULL
                           AND policy_verdict <> state_verdict
                 THEN 'policy_verdict_mismatch' END,
            CASE WHEN envelope_valid AND policy_source IS NOT NULL AND primary_source IS NOT NULL
                           AND policy_source <> primary_source
                 THEN 'policy_source_mismatch' END,
            CASE WHEN envelope_valid AND enforcement_applied IS TRUE
                           AND enforcement_requested IS NOT TRUE
                 THEN 'applied_without_request' END,
            CASE WHEN envelope_valid AND enforcement_requested IS NOT NULL
                           AND enforcement_requested <> (policy_action IN ('pause', 'reject'))
                 THEN 'request_policy_mismatch' END,
            CASE WHEN envelope_valid AND behavioral_confidence IS NOT NULL AND (
                           (behavioral_confidence >= 0.30 AND primary_source <> 'behavioral')
                        OR (behavioral_confidence < 0.30 AND primary_source <> 'ode_fallback')
                       )
                 THEN 'source_confidence_gate_mismatch' END,
            CASE WHEN envelope_valid AND behavioral_confidence IS NOT NULL AND (
                           (behavioral_confidence >= 0.30 AND measurement_ready IS NOT TRUE)
                        OR (behavioral_confidence < 0.30 AND measurement_ready IS NOT FALSE)
                       )
                 THEN 'maturity_readiness_mismatch' END,
            CASE WHEN envelope_valid AND maturity_would_defer IS TRUE
                           AND maturity_eligible IS NOT TRUE
                 THEN 'maturity_defer_without_eligibility' END,
            CASE WHEN envelope_valid AND confirmation_count IS NOT NULL
                           AND confirmations_required IS NOT NULL
                           AND (confirmation_count < 0 OR confirmation_count > confirmations_required)
                 THEN 'maturity_confirmation_count_invalid' END,
            CASE WHEN envelope_valid AND maturity_actuation_applied IS TRUE AND (
                           maturity_actuation_enabled IS NOT TRUE
                        OR maturity_actuation_ready IS NOT TRUE
                       )
                 THEN 'maturity_actuation_without_readiness' END
        ]::text[], NULL) AS contract_violations,
        CASE
            WHEN is_baselined IS TRUE THEN 'baselined'
            WHEN warmup_phase IS NOT NULL THEN warmup_phase
            WHEN is_baselined IS FALSE THEN 'warming'
            ELSE 'unknown'
        END AS warmup_label
    FROM extracted
),
summary AS (
    SELECT
        count(*) AS states,
        count(DISTINCT identity_id) AS agents,
        count(*) FILTER (WHERE envelope_present) AS envelope_rows,
        count(*) FILTER (WHERE envelope_valid) AS envelopes,
        count(DISTINCT identity_id) FILTER (WHERE envelope_valid) AS envelope_agents,
        count(*) FILTER (WHERE envelope_present AND NOT envelope_valid) AS invalid_envelopes,
        min(recorded_at) FILTER (WHERE envelope_valid) AS first_envelope_at,
        max(recorded_at) FILTER (WHERE envelope_valid) AS last_envelope_at,
        count(*) FILTER (WHERE envelope_valid AND primary_source = 'behavioral') AS behavioral_primary,
        count(*) FILTER (WHERE envelope_valid AND primary_source = 'ode_fallback') AS ode_fallback,
        count(*) FILTER (WHERE envelope_valid AND is_baselined IS FALSE) AS warmup,
        count(*) FILTER (WHERE envelope_valid AND jsonb_array_length(missing_inputs) > 0) AS missing,
        count(*) FILTER (WHERE envelope_valid AND measurement_ready IS TRUE) AS measurement_ready,
        count(*) FILTER (WHERE envelope_valid AND maturity_eligible IS TRUE) AS maturity_eligible,
        count(*) FILTER (WHERE envelope_valid AND maturity_would_defer IS TRUE) AS maturity_would_defer,
        count(*) FILTER (WHERE envelope_valid AND maturity_outcome = 'shadow_confirmed') AS maturity_confirmed,
        count(*) FILTER (WHERE envelope_valid AND maturity_actuation_enabled IS TRUE) AS maturity_actuation_enabled,
        count(*) FILTER (WHERE envelope_valid AND maturity_actuation_ready IS TRUE) AS maturity_actuation_ready,
        count(*) FILTER (WHERE envelope_valid AND maturity_actuation_applied IS TRUE) AS maturity_actuation_applied,
        count(*) FILTER (WHERE cardinality(contract_violations) > 0) AS contract_violation_rows,
        coalesce(sum(cardinality(contract_violations)), 0) AS contract_violations,
        count(*) FILTER (WHERE envelope_valid AND enforcement_requested IS TRUE) AS enforcement_requested,
        count(*) FILTER (WHERE envelope_valid AND enforcement_applied IS TRUE) AS enforcement_applied,
        count(*) FILTER (
            WHERE envelope_valid
              AND enforcement_requested IS TRUE
              AND enforcement_applied IS TRUE
        ) AS enforcement_delivered
    FROM normalized
),
daily AS (
    SELECT
        day::text AS day,
        count(*) AS states,
        count(*) FILTER (WHERE envelope_valid) AS envelopes,
        count(*) FILTER (WHERE envelope_present AND NOT envelope_valid) AS invalid_envelopes,
        count(*) FILTER (WHERE envelope_valid AND primary_source = 'behavioral') AS behavioral_primary,
        count(*) FILTER (WHERE envelope_valid AND primary_source = 'ode_fallback') AS ode_fallback,
        count(*) FILTER (WHERE envelope_valid AND is_baselined IS FALSE) AS warmup,
        count(*) FILTER (WHERE envelope_valid AND jsonb_array_length(missing_inputs) > 0) AS missing,
        count(*) FILTER (WHERE envelope_valid AND measurement_ready IS TRUE) AS measurement_ready,
        count(*) FILTER (WHERE envelope_valid AND maturity_would_defer IS TRUE) AS maturity_would_defer
    FROM normalized
    GROUP BY day
),
measurement_sources AS (
    SELECT measurement_source AS source, count(*) AS observations
    FROM normalized
    WHERE envelope_valid
    GROUP BY measurement_source
),
primary_sources AS (
    SELECT primary_source AS source, count(*) AS observations
    FROM normalized
    WHERE envelope_valid
    GROUP BY primary_source
),
warmup_distribution AS (
    SELECT warmup_label AS phase, count(*) AS observations
    FROM normalized
    WHERE envelope_valid
    GROUP BY warmup_label
),
missing_distribution AS (
    SELECT missing_input AS input, count(*) AS observations
    FROM normalized
    CROSS JOIN LATERAL jsonb_array_elements_text(missing_inputs) AS missing_input
    WHERE envelope_valid
    GROUP BY missing_input
),
contract_distribution AS (
    SELECT violation AS type, count(*) AS observations
    FROM normalized
    CROSS JOIN LATERAL unnest(contract_violations) AS violation
    GROUP BY violation
),
maturity_distribution AS (
    SELECT
        coalesce(maturity_outcome, 'unknown') AS outcome,
        count(*) AS observations
    FROM normalized
    WHERE envelope_valid
    GROUP BY coalesce(maturity_outcome, 'unknown')
),
maturity_ineligibility_distribution AS (
    SELECT
        coalesce(maturity_ineligibility_reason, 'none') AS reason,
        count(*) AS observations
    FROM normalized
    WHERE envelope_valid
    GROUP BY coalesce(maturity_ineligibility_reason, 'none')
),
maturity_reset_distribution AS (
    SELECT
        coalesce(maturity_reset_reason, 'none') AS reason,
        count(*) AS observations
    FROM normalized
    WHERE envelope_valid
    GROUP BY coalesce(maturity_reset_reason, 'none')
),
enforcement_basis_distribution AS (
    SELECT
        coalesce(enforcement_basis, 'unknown') AS basis,
        count(*) AS observations
    FROM normalized
    WHERE envelope_valid
    GROUP BY coalesce(enforcement_basis, 'unknown')
),
enforcement_distribution AS (
    SELECT
        CASE
            WHEN enforcement_applied IS TRUE AND enforcement_requested IS NOT TRUE
                THEN 'applied_without_request'
            WHEN enforcement_applied IS TRUE THEN 'applied'
            WHEN enforcement_requested IS TRUE THEN 'requested_not_applied'
            WHEN enforcement_requested IS FALSE THEN 'not_requested'
            ELSE 'unknown'
        END AS stratum,
        count(*) AS observations
    FROM normalized
    WHERE envelope_valid
    GROUP BY stratum
)
SELECT jsonb_build_object(
    'generated_at', now(),
    'summary', jsonb_build_object(
        'states', summary.states,
        'agents', summary.agents,
        'envelope_rows', summary.envelope_rows,
        'envelopes', summary.envelopes,
        'envelope_agents', summary.envelope_agents,
        'invalid_envelopes', summary.invalid_envelopes,
        'invalid_envelope_rate', CASE WHEN summary.envelope_rows > 0 THEN summary.invalid_envelopes::double precision / summary.envelope_rows END,
        'coverage_rate', CASE WHEN summary.states > 0 THEN summary.envelopes::double precision / summary.states END,
        'agent_coverage_rate', CASE WHEN summary.agents > 0 THEN summary.envelope_agents::double precision / summary.agents END,
        'first_envelope_at', summary.first_envelope_at,
        'last_envelope_at', summary.last_envelope_at,
        'behavioral_primary', summary.behavioral_primary,
        'behavioral_primary_rate', CASE WHEN summary.envelopes > 0 THEN summary.behavioral_primary::double precision / summary.envelopes END,
        'ode_fallback', summary.ode_fallback,
        'ode_fallback_rate', CASE WHEN summary.envelopes > 0 THEN summary.ode_fallback::double precision / summary.envelopes END,
        'warmup', summary.warmup,
        'warmup_rate', CASE WHEN summary.envelopes > 0 THEN summary.warmup::double precision / summary.envelopes END,
        'missing', summary.missing,
        'missing_rate', CASE WHEN summary.envelopes > 0 THEN summary.missing::double precision / summary.envelopes END,
        'measurement_ready', summary.measurement_ready,
        'measurement_ready_rate', CASE WHEN summary.envelopes > 0 THEN summary.measurement_ready::double precision / summary.envelopes END,
        'maturity_eligible', summary.maturity_eligible,
        'maturity_eligible_rate', CASE WHEN summary.envelopes > 0 THEN summary.maturity_eligible::double precision / summary.envelopes END,
        'maturity_would_defer', summary.maturity_would_defer,
        'maturity_would_defer_rate', CASE WHEN summary.envelopes > 0 THEN summary.maturity_would_defer::double precision / summary.envelopes END,
        'maturity_confirmed', summary.maturity_confirmed,
        'maturity_actuation_enabled', summary.maturity_actuation_enabled,
        'maturity_actuation_ready', summary.maturity_actuation_ready,
        'maturity_actuation_applied', summary.maturity_actuation_applied,
        'contract_violation_rows', summary.contract_violation_rows,
        'contract_violations', summary.contract_violations,
        'contract_checked_rows', summary.envelope_rows,
        'contract_violation_rate', CASE WHEN summary.envelope_rows > 0 THEN summary.contract_violation_rows::double precision / summary.envelope_rows END,
        'enforcement_requested', summary.enforcement_requested,
        'enforcement_applied', summary.enforcement_applied,
        'enforcement_delivered', summary.enforcement_delivered,
        'enforcement_delivery_rate', CASE WHEN summary.enforcement_requested > 0 THEN summary.enforcement_delivered::double precision / summary.enforcement_requested END
    ),
    'timeline', coalesce((
        SELECT jsonb_agg(jsonb_build_object(
            'day', day,
            'states', states,
            'envelopes', envelopes,
            'invalid_envelopes', invalid_envelopes,
            'coverage_rate', CASE WHEN states > 0 THEN envelopes::double precision / states END,
            'behavioral_primary', behavioral_primary,
            'ode_fallback', ode_fallback,
            'warmup', warmup,
            'missing', missing,
            'measurement_ready', measurement_ready,
            'maturity_would_defer', maturity_would_defer
        ) ORDER BY day) FROM daily
    ), '[]'::jsonb),
    'measurement_sources', coalesce((
        SELECT jsonb_agg(jsonb_build_object(
            'source', source,
            'observations', observations,
            'rate', CASE WHEN summary.envelopes > 0 THEN observations::double precision / summary.envelopes END
        ) ORDER BY observations DESC, source) FROM measurement_sources
    ), '[]'::jsonb),
    'primary_sources', coalesce((
        SELECT jsonb_agg(jsonb_build_object(
            'source', source,
            'observations', observations,
            'rate', CASE WHEN summary.envelopes > 0 THEN observations::double precision / summary.envelopes END
        ) ORDER BY observations DESC, source) FROM primary_sources
    ), '[]'::jsonb),
    'warmup', coalesce((
        SELECT jsonb_agg(jsonb_build_object(
            'phase', phase,
            'observations', observations,
            'rate', CASE WHEN summary.envelopes > 0 THEN observations::double precision / summary.envelopes END
        ) ORDER BY observations DESC, phase) FROM warmup_distribution
    ), '[]'::jsonb),
    'missing_inputs', coalesce((
        SELECT jsonb_agg(jsonb_build_object(
            'input', input,
            'observations', observations,
            'rate', CASE WHEN summary.envelopes > 0 THEN observations::double precision / summary.envelopes END
        ) ORDER BY observations DESC, input) FROM missing_distribution
    ), '[]'::jsonb),
    'contract_checks', jsonb_build_object(
        'checked_rows', summary.envelope_rows,
        'violation_rows', summary.contract_violation_rows,
        'violations', summary.contract_violations,
        'by_type', coalesce((
            SELECT jsonb_agg(jsonb_build_object('type', type, 'observations', observations)
                             ORDER BY observations DESC, type)
            FROM contract_distribution
        ), '[]'::jsonb),
        'note', 'Same-row serialization invariants only; differing risk vocabularies are shown separately, not counted as violations.'
    ),
    'maturity_gate', jsonb_build_object(
        'strata', coalesce((
            SELECT jsonb_agg(jsonb_build_object('outcome', outcome, 'observations', observations)
                             ORDER BY observations DESC, outcome)
            FROM maturity_distribution
        ), '[]'::jsonb),
        'ineligibility_reasons', coalesce((
            SELECT jsonb_agg(jsonb_build_object('reason', reason, 'observations', observations)
                             ORDER BY observations DESC, reason)
            FROM maturity_ineligibility_distribution
        ), '[]'::jsonb),
        'reset_reasons', coalesce((
            SELECT jsonb_agg(jsonb_build_object('reason', reason, 'observations', observations)
                             ORDER BY observations DESC, reason)
            FROM maturity_reset_distribution
        ), '[]'::jsonb),
        'note', 'Shadow-only confirmation maturity. would_defer is a counterfactual policy observation, never a suppressed pause.'
    ),
    'enforcement', jsonb_build_object(
        'strata', coalesce((
            SELECT jsonb_agg(jsonb_build_object('stratum', stratum, 'observations', observations)
                             ORDER BY observations DESC, stratum)
            FROM enforcement_distribution
        ), '[]'::jsonb),
        'bases', coalesce((
            SELECT jsonb_agg(jsonb_build_object('basis', basis, 'observations', observations)
                             ORDER BY observations DESC, basis)
            FROM enforcement_basis_distribution
        ), '[]'::jsonb),
        'note', 'Intervention-conditioned delivery counts; not a causal estimate of prevention or harm.'
    )
)
FROM summary
"""


AGENT_STATE_SNAPSHOT_SCALAR_SQL: Dict[str, str] = {
    "agents.active.7d": (
        "SELECT count(DISTINCT identity_id) FROM core.agent_state "
        "WHERE recorded_at > now() - interval '7 days'"
    ),
    "governance.coherence.mean.7d": (
        "SELECT avg(coherence) FROM core.agent_state "
        "WHERE recorded_at > now() - interval '7 days' AND synthetic = false"
    ),
    "governance.risk.mean.7d": (
        f"SELECT avg({_REPORTABLE_RISK_SQL}) FROM core.agent_state "
        "WHERE recorded_at > now() - interval '7 days' AND synthetic = false"
    ),
    "governance.guide.7d": (
        "SELECT count(*) FROM core.agent_state "
        "WHERE recorded_at > now() - interval '7 days' AND synthetic = false "
        "AND state_json->>'action' = 'guide'"
    ),
    "governance.pause.7d": (
        "SELECT count(*) FROM core.agent_state "
        "WHERE recorded_at > now() - interval '7 days' AND synthetic = false "
        "AND state_json->>'action' IS NOT NULL "
        "AND state_json->>'action' NOT IN ('approve', 'guide')"
    ),
}


async def fetch_authored_report_cadences_by_identity(conn) -> list:
    """Return authored-report counts and timestamps grouped by `identity_id`."""
    return await conn.fetch(
        """
        SELECT s.identity_id,
               count(*)::int AS report_count,
               min(s.recorded_at) AS first_report_at,
               max(s.recorded_at) AS last_report_at
        FROM core.agent_state s
        WHERE s.synthetic = false
          AND coalesce(s.epistemic_class,
                       s.state_json->>'epistemic_class') = 'agent_report'
        GROUP BY s.identity_id
        """
    )


async def fetch_agent_history_rows(
    conn,
    *,
    identity_ids: List[int],
    limit: int,
    mode: str,
) -> list:
    """Fetch windowed, segmented, and optionally decimated history rows from `core.agent_state`."""
    if not identity_ids:
        return []
    return await conn.fetch(
        """
        WITH base AS (
            SELECT s.state_id, s.recorded_at,
                   (s.state_json->>'E')::real AS e,
                   s.integrity AS i, s.entropy AS s_entropy, s.volatility AS v,
                   s.coherence, s.risk_score, s.state_json,
                   coalesce(s.epistemic_class,
                            s.state_json->>'epistemic_class') AS epistemic_class,
                   (jsonb_typeof(s.state_json->'eisv_telemetry') = 'object')
                       AS telemetry_available,
                   coalesce(s.state_json #>>
                       '{eisv_telemetry,measurement,primary,source}',
                       'unknown') AS primary_source,
                   jsonb_build_array(
                       s.state_json #>> '{eisv_telemetry,measurement,coherence,source}',
                       s.state_json #>> '{eisv_telemetry,measurement,coherence,role}'
                   ) AS coherence_producer,
                   s.state_json->'eisv_instrument'->>'id' AS instrument_id,
                   count(s.state_json->'eisv_instrument'->>'id') OVER (
                       ORDER BY s.recorded_at, s.state_id
                   ) AS inst_grp,
                   coalesce(s.state_json #>>
                       '{eisv_telemetry,policy_evaluation,maturity_gate,measurement_phase}',
                       s.state_json #>>
                       '{eisv_telemetry,measurement,behavioral,warmup,phase}',
                       'unknown') AS maturity_phase,
                   CASE WHEN s.state_json #>> '{eisv_telemetry,derivation,kind}' = 'behavioral_sensor'
                             AND jsonb_typeof(s.state_json #> '{eisv_telemetry,derivation,components,dimensions}') = 'object'
                             AND jsonb_typeof(s.state_json #> '{eisv_telemetry,derivation,components,dimensions,E,components}') = 'array'
                             AND jsonb_typeof(s.state_json #> '{eisv_telemetry,derivation,components,dimensions,I,components}') = 'array'
                             AND jsonb_typeof(s.state_json #> '{eisv_telemetry,derivation,components,dimensions,S,components}') = 'array'
                        THEN jsonb_build_object(
                            'E', COALESCE((
                                SELECT jsonb_agg(elem->>'name')
                                FROM jsonb_array_elements(
                                    s.state_json #> '{eisv_telemetry,derivation,components,dimensions,E,components}'
                                ) elem
                                WHERE elem->'observed' = 'true'::jsonb
                                  AND (elem->>'name') IS NOT NULL
                                  AND (elem->>'name') <> ''
                            ), '[]'::jsonb),
                            'I', COALESCE((
                                SELECT jsonb_agg(elem->>'name')
                                FROM jsonb_array_elements(
                                    s.state_json #> '{eisv_telemetry,derivation,components,dimensions,I,components}'
                                ) elem
                                WHERE elem->'observed' = 'true'::jsonb
                                  AND (elem->>'name') IS NOT NULL
                                  AND (elem->>'name') <> ''
                            ), '[]'::jsonb),
                            'S', COALESCE((
                                SELECT jsonb_agg(elem->>'name')
                                FROM jsonb_array_elements(
                                    s.state_json #> '{eisv_telemetry,derivation,components,dimensions,S,components}'
                                ) elem
                                WHERE elem->'observed' = 'true'::jsonb
                                  AND (elem->>'name') IS NOT NULL
                                  AND (elem->>'name') <> ''
                            ), '[]'::jsonb)
                        )
                        ELSE NULL
                   END AS active_terms_fp,
                   row_number() OVER (ORDER BY s.recorded_at, s.state_id) AS rn,
                   count(*) OVER () AS total,
                   count(*) FILTER (
                       WHERE coalesce(s.epistemic_class,
                                      s.state_json->>'epistemic_class') = 'agent_report'
                   ) OVER () AS agent_report_total,
                   count(*) FILTER (
                       WHERE coalesce(s.epistemic_class,
                                      s.state_json->>'epistemic_class')
                             IN ('substrate_observation', 'substrate_interpretation')
                   ) OVER () AS substrate_total,
                   count(*) FILTER (
                       WHERE jsonb_typeof(s.state_json->'eisv_telemetry') = 'object'
                   ) OVER () AS telemetry_total
            FROM core.agent_state s
            WHERE s.identity_id = ANY($1::bigint[]) AND s.synthetic = false
        ),
        filled AS (
            SELECT base.*,
                first_value(instrument_id) OVER (
                    PARTITION BY inst_grp ORDER BY rn
                ) AS effective_instrument_id
            FROM base
        ),
        numbered AS (
            -- Capture each row's immediate unsampled predecessor BEFORE window
            -- slicing or mode=all decimation so stated-confidence reconstruction
            -- and observation-level inflection causes never misattribute a change
            -- from an unreturned row onto the next sampled row.
            SELECT filled.*,
                CASE WHEN primary_source = 'behavioral' THEN
                    coalesce(state_json #>>
                        '{eisv_telemetry,measurement,behavioral,observation_source}',
                        state_json #>>
                        '{eisv_telemetry,measurement,submitted_sensor,source}',
                        primary_source)
                    ELSE primary_source END AS measurement_source,
                CASE WHEN lag(state_id) OVER w_all IS NULL THEN NULL ELSE
                    jsonb_build_object(
                        'recorded_at', lag(recorded_at) OVER w_all,
                        'primary_source', lag(primary_source) OVER w_all,
                        'measurement_source', lag(
                            CASE WHEN primary_source = 'behavioral' THEN
                                coalesce(state_json #>>
                                    '{eisv_telemetry,measurement,behavioral,observation_source}',
                                    state_json #>>
                                    '{eisv_telemetry,measurement,submitted_sensor,source}',
                                    primary_source)
                            ELSE primary_source END
                        ) OVER w_all,
                        'instrument_id', lag(instrument_id) OVER w_all,
                        'effective_instrument_id', lag(effective_instrument_id) OVER w_all,
                        'telemetry_available', lag(telemetry_available) OVER w_all,
                        'behavioral_eisv', lag(state_json->'behavioral_eisv') OVER w_all,
                        'sensor_eisv_source', lag(state_json->>'sensor_eisv_source') OVER w_all,
                        'derivation_kind', lag(
                            state_json #>> '{eisv_telemetry,derivation,kind}'
                        ) OVER w_all,
                        'derivation_dimensions', lag(
                            state_json #> '{eisv_telemetry,derivation,components,dimensions}'
                        ) OVER w_all,
                        'stated_tail', lag(
                            CASE WHEN jsonb_typeof(state_json #> '{stated_confidence,history}') = 'array'
                                 THEN (state_json #> '{stated_confidence,history}') -> -1
                                 ELSE NULL END
                        ) OVER w_all
                    )
                END AS unsampled_prev
            FROM filled
            WINDOW w_all AS (ORDER BY rn)
        ),
        requested AS (
            -- Select the requested observation window BEFORE sampling.
            -- For mode=all, chart decimation must not enlarge cadence
            -- gaps or remove observations from the regression.
            SELECT *
            FROM numbered
            WHERE $3 = 'all' OR rn > total - $2
        ),
        timed AS (
            SELECT *,
                extract(epoch FROM (recorded_at - min(recorded_at) OVER ()))
                    ::double precision / 3600.0 AS elapsed_hours,
                extract(epoch FROM (recorded_at - lag(recorded_at) OVER w))
                    ::double precision AS gap_seconds,
                lag(primary_source) OVER w AS previous_primary_source,
                lag(measurement_source) OVER w AS previous_measurement_source,
                lag(coherence_producer) OVER w AS previous_coherence_producer,
                lag(instrument_id) OVER w AS previous_instrument_id,
                lag(effective_instrument_id) OVER w AS previous_effective_instrument_id,
                lag(maturity_phase) OVER w AS previous_maturity_phase,
                lag(telemetry_available) OVER w AS previous_telemetry_available,
                lag(active_terms_fp) OVER w AS previous_active_terms_fp,
                min(rn) OVER () AS first_requested_rn
            FROM requested
            WINDOW w AS (ORDER BY rn)
        ),
        segmented_runs AS (
            -- Count boundaries BEFORE decimation: an A -> B -> A
            -- excursion must still break the line or surface on the
            -- sampled-interval record if B is not plotted.
            -- IDs are local to this response, not instrument identities.
            SELECT *,
                sum(CASE WHEN primary_source IS DISTINCT FROM previous_primary_source
                    OR measurement_source IS DISTINCT FROM previous_measurement_source
                    OR instrument_id IS DISTINCT FROM previous_instrument_id
                    THEN 1 ELSE 0 END) OVER (ORDER BY rn) AS eisv_segment,
                sum(CASE WHEN coherence_producer IS DISTINCT FROM previous_coherence_producer
                    OR instrument_id IS DISTINCT FROM previous_instrument_id
                    THEN 1 ELSE 0 END) OVER (ORDER BY rn) AS coherence_segment,
                sum(CASE WHEN rn > first_requested_rn
                    AND telemetry_available
                    AND previous_telemetry_available
                    AND (primary_source IS DISTINCT FROM previous_primary_source
                         OR measurement_source IS DISTINCT FROM previous_measurement_source)
                    THEN 1 ELSE 0 END) OVER (ORDER BY rn) AS source_run,
                sum(CASE WHEN rn > first_requested_rn
                    AND effective_instrument_id IS NOT NULL
                    AND previous_effective_instrument_id IS NOT NULL
                    AND effective_instrument_id <> previous_effective_instrument_id
                    THEN 1 ELSE 0 END) OVER (ORDER BY rn) AS instrument_run,
                sum(CASE WHEN rn > first_requested_rn
                    AND primary_source = 'behavioral'
                    AND previous_primary_source = 'behavioral'
                    AND measurement_source IS NOT DISTINCT FROM previous_measurement_source
                    AND active_terms_fp IS NOT NULL
                    AND previous_active_terms_fp IS NOT NULL
                    AND active_terms_fp IS DISTINCT FROM previous_active_terms_fp
                    THEN 1 ELSE 0 END) OVER (ORDER BY rn) AS composition_run
            FROM timed
        ),
        segmented AS (
            SELECT *,
                lag(source_run) OVER (ORDER BY rn) AS prev_obs_source_run,
                lag(instrument_run) OVER (ORDER BY rn) AS prev_obs_instrument_run,
                lag(composition_run) OVER (ORDER BY rn) AS prev_obs_composition_run
            FROM segmented_runs
        ),
        trajectory AS (
            SELECT jsonb_build_object(
                'observations', count(*),
                'first_observed_at', min(recorded_at),
                'last_observed_at', max(recorded_at),
                'elapsed_seconds', CASE WHEN count(*) > 1 THEN
                    extract(epoch FROM (max(recorded_at) - min(recorded_at)))
                    ELSE NULL END,
                'cadence', jsonb_build_object(
                    'gap_count', count(gap_seconds),
                    'zero_gap_count', count(*) FILTER (WHERE gap_seconds = 0),
                    'median_seconds', percentile_cont(0.5)
                        WITHIN GROUP (ORDER BY gap_seconds),
                    'p95_seconds', percentile_cont(0.95)
                        WITHIN GROUP (ORDER BY gap_seconds),
                    'max_seconds', max(gap_seconds)),
                'transitions', jsonb_build_object(
                    'primary_source', count(*) FILTER (
                        WHERE previous_primary_source IS NOT NULL
                        AND primary_source <> previous_primary_source),
                    'measurement_source', count(*) FILTER (
                        WHERE previous_measurement_source IS NOT NULL
                        AND measurement_source <> previous_measurement_source),
                    'maturity_phase', count(*) FILTER (
                        WHERE previous_maturity_phase IS NOT NULL
                        AND maturity_phase <> previous_maturity_phase),
                    'unknown_source_observations', count(*) FILTER (
                        WHERE measurement_source = 'unknown'),
                    'unknown_maturity_observations', count(*) FILTER (
                        WHERE maturity_phase = 'unknown')),
                'slopes_per_hour', jsonb_build_object(
                    'E', regr_slope(e, elapsed_hours),
                    'I', regr_slope(i, elapsed_hours),
                    'S', regr_slope(s_entropy, elapsed_hours),
                    'V', regr_slope(v, elapsed_hours)),
                'slope_observations', jsonb_build_object(
                    'E', regr_count(e, elapsed_hours),
                    'I', regr_count(i, elapsed_hours),
                    'S', regr_count(s_entropy, elapsed_hours),
                    'V', regr_count(v, elapsed_hours))
            ) AS trajectory_stats
            FROM timed
        )
        SELECT segmented.recorded_at, e, i, s_entropy, v, coherence, risk_score,
               state_json, epistemic_class, telemetry_available, total,
               agent_report_total, substrate_total, telemetry_total,
               trajectory_stats, eisv_segment, coherence_segment,
               rn, instrument_id, effective_instrument_id, unsampled_prev,
               source_run, instrument_run, composition_run,
               prev_obs_source_run, prev_obs_instrument_run, prev_obs_composition_run
        FROM segmented CROSS JOIN trajectory
        WHERE CASE WHEN $3 = 'all'
                   THEN (rn % GREATEST(1, (total / $2)::int) = 0 OR rn = 1 OR rn = total)
                   ELSE true
              END
        ORDER BY rn
        """,
        identity_ids,
        limit,
        mode,
    )


async def fetch_runtime_reflection_summary_by_identity(
    conn,
    identity_ids: List[int],
) -> list:
    """Aggregate per-epistemic-class check-in counts and timestamps per `identity_id`."""
    if not identity_ids:
        return []
    return await conn.fetch(
        """
        SELECT s.identity_id,
               max(s.recorded_at) FILTER (
                   WHERE s.synthetic = false
                     AND s.epistemic_class = 'agent_report'
               ) AS last_reflection_at,
               count(s.state_id) FILTER (
                   WHERE s.synthetic = false
                     AND s.epistemic_class = 'agent_report'
               ) AS reflection_count,
               max(s.recorded_at) FILTER (
                   WHERE s.synthetic = false
                     AND s.epistemic_class = 'substrate_interpretation'
               ) AS last_interpretation_at,
               count(s.state_id) FILTER (
                   WHERE s.synthetic = false
                     AND s.epistemic_class = 'substrate_interpretation'
               ) AS interpretation_count,
               max(s.recorded_at) FILTER (
                   WHERE s.synthetic = true
               ) AS last_bootstrap_at,
               count(s.state_id) FILTER (
                   WHERE s.synthetic = true
               ) AS bootstrap_count,
               max(s.recorded_at) FILTER (
                   WHERE s.synthetic = false
                     AND s.epistemic_class IS NULL
               ) AS last_unclassified_at,
               (array_agg(s.state_json ORDER BY s.recorded_at DESC) FILTER (
                   WHERE s.synthetic = false
                     AND s.epistemic_class = 'agent_report'
               ))[1] AS last_reflection_state
        FROM core.agent_state s
        WHERE s.identity_id = ANY($1::bigint[])
        GROUP BY s.identity_id
        """,
        identity_ids,
    )


def measured_state_exists_sql(identity_alias: str = "i") -> str:
    """Return an EXISTS predicate matching identities with at least one measured
    (``synthetic = false``) row in ``core.agent_state``."""
    return (
        f"EXISTS (SELECT 1 FROM core.agent_state s "
        f"WHERE s.identity_id = {identity_alias}.identity_id AND s.synthetic = false)"
    )


def latest_measured_eisv_by_agent_sql(
    *,
    identity_join_sql: str,
    identity_alias: str = "i",
    agent_param: str = "$1",
    epoch_param: str = "$2",
) -> str:
    """Return a query selecting the latest non-synthetic ``core.agent_state`` EISV row
    for an agent joined via ``identity_join_sql``."""
    return f"""
        SELECT s.state_json, s.entropy, s.integrity, s.volatility,
               s.coherence, s.regime
        FROM core.agent_state s
        {identity_join_sql}
        WHERE {identity_alias}.agent_id = {agent_param} AND s.epoch = {epoch_param}
          AND s.synthetic = false
        ORDER BY s.recorded_at DESC
        LIMIT 1
    """


def prior_measured_state_lateral_sql(
    *,
    identity_from_sql_fragment: str,
    agent_id_expr: str = "o.agent_id",
    outcome_ts_expr: str = "o.ts",
    lead_minutes_param: str = "$2",
) -> str:
    """Return a LATERAL subquery selecting the latest non-synthetic
    ``core.agent_state`` row for ``agent_id_expr`` at least
    ``lead_minutes_param`` minutes before ``outcome_ts_expr``."""
    return f"""    SELECT s.recorded_at, s.risk_score, s.state_json
    {identity_from_sql_fragment}
    JOIN core.agent_state s ON s.identity_id = i.identity_id
    WHERE i.agent_id = {agent_id_expr}
      AND s.synthetic IS NOT TRUE
      AND s.recorded_at <= {outcome_ts_expr} - ({lead_minutes_param}::double precision * INTERVAL '1 minute')
    ORDER BY s.recorded_at DESC
    LIMIT 1"""
