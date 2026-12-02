"""Audit operations mixin for PostgresBackend."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from ..base import AuditEvent
from src.logging_utils import get_logger

logger = get_logger(__name__)




class AuditMixin:
    """Audit event operations."""

    async def read_audit_model_observation_candidates(
        self, agent_id: str, *, event_types: List[str],
        observed_before: datetime, limit: int = 32,
    ) -> List[Dict[str, Any]]:
        """Model-bearing host observations, scoped to UUID and observation time."""
        async with self.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT ts AS observed_at, event_id::text AS record_id,
                       'audit_event'::text AS record_kind,
                       payload->'runtime_provenance' AS provenance
                FROM audit.events
                WHERE agent_id = $1 AND event_type = ANY($2::text[]) AND ts <= $3
                  AND payload#>>'{runtime_provenance,schema}' = 's22.runtime_provenance.v1'
                  AND jsonb_typeof(payload#>'{runtime_provenance,model,identifier}') = 'string'
                  AND length(payload#>>'{runtime_provenance,model,identifier}') BETWEEN 1 AND 160
                ORDER BY ts DESC, event_id DESC LIMIT $4
                """,
                agent_id, event_types, observed_before, max(1, min(limit, 32)),
            )
        return [dict(row) for row in rows]

    async def record_r1_score_audit(self, record: Dict[str, Any]) -> bool:
        """R1 v3.3-A: persist the full score record to audit.r1_score_audit.

        The public KG carries only the redacted projection (verdict +
        calibration_status + n_dims_used + score_id); this writer holds the
        full record (plausibility, components, observations, parent_mature,
        reasons, class_tag, calibration_status). `score_id` from the input
        record is used as the public-↔-audit join key per v3.3-A.

        Awaited (not fire-and-forget): callers depend on `score_id` being
        present in the audit table before publishing the redacted KG payload
        that references it. Per-call cost is one INSERT; calls fire only on
        explicit `score_trajectory_continuity` invocations (not on every
        check-in).
        """
        async with self.acquire() as conn:
            try:
                await conn.execute(
                    """
                    INSERT INTO audit.r1_score_audit (
                        score_id, parent_id, successor_id, recorded_at,
                        plausibility, components, observations,
                        parent_mature, reasons, class_tag, calibration_status,
                        verdict, raw_verdict
                    )
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13)
                    """,
                    record["score_id"],
                    record["parent_id"],
                    record["successor_id"],
                    record["recorded_at"],
                    record["plausibility"],
                    json.dumps(record["components"]),
                    json.dumps(record["observations"]),
                    record["parent_mature"],
                    list(record["reasons"]),
                    record.get("class_tag"),
                    record["calibration_status"],
                    record.get("verdict"),
                    record.get("raw_verdict"),
                )
                return True
            except Exception as e:
                logger.error(
                    f"record_r1_score_audit failed for score_id={record.get('score_id')}: {e}"
                )
                return False

    async def record_external_event(
        self,
        *,
        fingerprint: str,
        event_type: str,
        agent_id: str,
        ts: datetime,
        producer: str,
        payload: Dict[str, Any],
    ) -> tuple[bool, Optional[str], datetime]:
        """Atomically claim `fingerprint` and persist an external `audit.events` row.

        Returns `(inserted, event_id, stored_ts)`. Duplicate fingerprints return
        `(False, None, ts_utc)` without modifying `audit.events`. If a partition
        for `ts_utc` is missing, creates that monthly partition (or falls back
        to `now` and marks ``timestamp_adjusted``/``original_observed_at`` in the
        stored payload) inside the same outer transaction so a failed insert
        never burns the fingerprint.
        """
        import asyncpg

        now = datetime.now(timezone.utc)
        ts_utc = ts.astimezone(timezone.utc) if ts.tzinfo is not None else ts.replace(tzinfo=timezone.utc)
        event_ts = ts_utc

        event_id = uuid.uuid4()

        def _encoded_payload(is_adjusted: bool) -> str:
            row_payload = dict(payload)
            if is_adjusted:
                row_payload["timestamp_adjusted"] = True
                row_payload["original_observed_at"] = ts_utc.isoformat()
            return json.dumps(row_payload)

        async def _insert_audit_row(conn, row_ts: datetime, row_payload_json: str) -> None:
            await conn.execute(
                """
                INSERT INTO audit.events (ts, event_id, agent_id, session_id, event_type, confidence, payload, raw_hash)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
                """,
                row_ts,
                event_id,
                agent_id,
                None,
                event_type,
                1.0,
                row_payload_json,
                None,
            )

        async with self.acquire() as conn:
            async with conn.transaction():
                claimed = await conn.fetchval(
                    """
                    INSERT INTO audit.external_event_fingerprints
                        (fingerprint, event_type, agent_id, event_id, event_ts, producer)
                    VALUES ($1, $2, $3, $4, $5, $6)
                    ON CONFLICT (fingerprint) DO NOTHING
                    RETURNING fingerprint
                    """,
                    fingerprint,
                    event_type,
                    agent_id,
                    event_id,
                    event_ts,
                    producer,
                )
                if claimed is None:
                    return False, None, event_ts

                payload_json = _encoded_payload(False)
                try:
                    async with conn.transaction():
                        await _insert_audit_row(conn, event_ts, payload_json)
                except asyncpg.exceptions.CheckViolationError:
                    created = False
                    try:
                        async with conn.transaction():
                            await conn.fetchval(
                                "SELECT audit.create_events_partition($1, $2)",
                                event_ts.year,
                                event_ts.month,
                            )
                            created = True
                    except Exception:
                        created = False

                    if created:
                        try:
                            async with conn.transaction():
                                await _insert_audit_row(conn, event_ts, payload_json)
                        except asyncpg.exceptions.CheckViolationError:
                            created = False

                    if not created:
                        event_ts = now
                        await conn.execute(
                            """
                            UPDATE audit.external_event_fingerprints
                            SET event_ts = $1
                            WHERE fingerprint = $2
                            """,
                            event_ts,
                            fingerprint,
                        )
                        await _insert_audit_row(conn, event_ts, _encoded_payload(True))

        return True, str(event_id), event_ts

    async def append_audit_event(self, event: AuditEvent) -> bool:
        async with self.acquire() as conn:
            try:
                event_id_uuid: uuid.UUID
                if event.event_id:
                    try:
                        event_id_uuid = uuid.UUID(event.event_id)
                    except (ValueError, AttributeError):
                        event_id_uuid = uuid.uuid4()
                else:
                    event_id_uuid = uuid.uuid4()

                await conn.execute(
                    """
                    INSERT INTO audit.events (ts, event_id, agent_id, session_id, event_type, confidence, payload, raw_hash)
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
                    ON CONFLICT DO NOTHING
                    """,
                    event.ts or datetime.now(timezone.utc),
                    event_id_uuid,
                    event.agent_id,
                    # A keyed session id is a credential; store its digest
                    # (identity/stable_session.audit_reference).
                    _audit_session_ref(event.session_id),
                    event.event_type,
                    event.confidence,
                    json.dumps(event.payload),
                    event.raw_hash,
                )
                return True
            except Exception as e:
                logger.error(f"append_audit_event failed for agent={event.agent_id} type={event.event_type}: {e}")
                return False

    @staticmethod
    def _audit_event_filters(
        agent_id: Optional[str] = None,
        event_type: Optional[str] = None,
        event_types: Optional[List[str]] = None,
        start_time: Optional[datetime] = None,
        end_time: Optional[datetime] = None,
        event_id: Optional[str] = None,
    ) -> tuple[str, list, int]:
        """Build the WHERE clause shared by the row query and the aggregate.

        Factored out deliberately: if the two filtered differently, the summary
        would describe a different set of events than the ones returned beside
        it, and nothing in the response would reveal the mismatch.

        Returns (where_clause, params, next_param_idx).
        """
        conditions = []
        params: list = []
        param_idx = 1

        if agent_id:
            conditions.append(f"agent_id = ${param_idx}")
            params.append(agent_id)
            param_idx += 1
        if event_type:
            conditions.append(f"event_type = ${param_idx}")
            params.append(event_type)
            param_idx += 1
        elif event_types:
            conditions.append(f"event_type = ANY(${param_idx}::text[])")
            params.append(list(event_types))
            param_idx += 1
        if start_time:
            conditions.append(f"ts >= ${param_idx}")
            params.append(start_time)
            param_idx += 1
        if end_time:
            conditions.append(f"ts <= ${param_idx}")
            params.append(end_time)
            param_idx += 1
        if event_id:
            conditions.append(f"event_id = ${param_idx}")
            params.append(uuid.UUID(str(event_id)))
            param_idx += 1

        where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        return where_clause, params, param_idx

    async def aggregate_audit_events(
        self,
        agent_id: Optional[str] = None,
        event_type: Optional[str] = None,
        event_types: Optional[List[str]] = None,
        start_time: Optional[datetime] = None,
        end_time: Optional[datetime] = None,
    ) -> List[Dict[str, Any]]:
        """Aggregate matching audit events over the WHOLE window, no LIMIT.

        Callers summarising a window must not compute their totals by iterating
        a LIMIT-ed page: a small limit then yields a total that is really a page
        size, and -- because rows come back in ts order -- a "last" timestamp
        that is actually the oldest row in the window.

        Grouping keeps the result small regardless of how many rows match: one
        row per (agent_id, event_type) pair, not per event.
        """
        where_clause, params, _ = self._audit_event_filters(
            agent_id, event_type, event_types, start_time, end_time
        )

        async with self.acquire() as conn:
            rows = await conn.fetch(
                f"""
                SELECT
                    agent_id,
                    event_type,
                    COUNT(*)  AS cnt,
                    MIN(ts)   AS first_ts,
                    MAX(ts)   AS last_ts
                FROM audit.events
                {where_clause}
                GROUP BY agent_id, event_type
                """,
                *params,
            )
            # first_ts/last_ts stay as datetimes. Callers combine group bounds
            # to get the window bounds, and comparing ISO strings would be
            # wrong the moment two rows carry different UTC offsets.
            return [
                {
                    "agent_id": r["agent_id"],
                    "event_type": r["event_type"],
                    "count": int(r["cnt"]),
                    "first_ts": r["first_ts"],
                    "last_ts": r["last_ts"],
                }
                for r in rows
            ]

    async def query_audit_events(
        self,
        agent_id: Optional[str] = None,
        event_type: Optional[str] = None,
        event_types: Optional[List[str]] = None,
        start_time: Optional[datetime] = None,
        end_time: Optional[datetime] = None,
        limit: int = 1000,
        order: str = "asc",
        event_id: Optional[str] = None,
    ) -> List[AuditEvent]:
        where_clause, params, param_idx = self._audit_event_filters(
            agent_id, event_type, event_types, start_time, end_time, event_id
        )
        order_clause = "ASC" if order.lower() == "asc" else "DESC"

        params.append(limit)

        async with self.acquire() as conn:
            rows = await conn.fetch(
                f"""
                SELECT ts, event_id, agent_id, session_id, event_type, confidence, payload, raw_hash
                FROM audit.events
                {where_clause}
                ORDER BY ts {order_clause}
                LIMIT ${param_idx}
                """,
                *params,
            )
            return [self._row_to_audit_event(r) for r in rows]

    async def search_audit_events(
        self,
        query: str,
        agent_id: Optional[str] = None,
        limit: int = 200,
    ) -> List[AuditEvent]:
        async with self.acquire() as conn:
            if agent_id:
                rows = await conn.fetch(
                    """
                    SELECT ts, event_id, agent_id, session_id, event_type, confidence, payload, raw_hash
                    FROM audit.events
                    WHERE payload::text ILIKE '%' || $1 || '%' AND agent_id = $2
                    ORDER BY ts DESC
                    LIMIT $3
                    """,
                    query, agent_id, limit,
                )
            else:
                rows = await conn.fetch(
                    """
                    SELECT ts, event_id, agent_id, session_id, event_type, confidence, payload, raw_hash
                    FROM audit.events
                    WHERE payload::text ILIKE '%' || $1 || '%'
                    ORDER BY ts DESC
                    LIMIT $2
                    """,
                    query, limit,
                )
            return [self._row_to_audit_event(r) for r in rows]

    async def get_latest_confidence_before(
        self,
        before_ts: Optional[datetime] = None,
        agent_id: Optional[str] = None,
    ) -> Optional[float]:
        """Return the most recent non-null confidence from audit events.

        Used as a fallback when outcome_event cannot resolve confidence from
        the in-memory monitor (e.g. REST callers without MCP session context).

        If agent_id is given, only that agent is searched. Cross-agent fallback
        is intentionally forbidden because it can attach another agent's
        confidence to the wrong outcome event and poison calibration evidence.
        Omitting agent_id queries the most recent confidence across all agents.
        """
        async with self.acquire() as conn:
            ts = before_ts or datetime.now(timezone.utc)

            if agent_id:
                row = await conn.fetchrow(
                    """
                    SELECT confidence FROM audit.events
                    WHERE agent_id = $1
                      AND confidence IS NOT NULL
                      AND confidence > 0
                      AND ts <= $2
                    ORDER BY ts DESC LIMIT 1
                    """,
                    agent_id, ts,
                )
                return float(row["confidence"]) if row else None

            row = await conn.fetchrow(
                """
                SELECT confidence FROM audit.events
                WHERE confidence IS NOT NULL
                  AND confidence > 0
                  AND agent_id NOT IN ('system', 'eisv-sync-task')
                  AND ts <= $1
                ORDER BY ts DESC LIMIT 1
                """,
                ts,
            )
            return float(row["confidence"]) if row else None

    def _row_to_audit_event(self, row) -> AuditEvent:
        return AuditEvent(
            ts=row["ts"],
            event_id=str(row["event_id"]),
            event_type=row["event_type"],
            agent_id=row["agent_id"],
            session_id=row["session_id"],
            confidence=row["confidence"],
            payload=json.loads(row["payload"]) if isinstance(row["payload"], str) else row["payload"],
            raw_hash=row["raw_hash"],
        )


def _audit_session_ref(session_id):
    from src.mcp_handlers.identity.stable_session import audit_reference

    return audit_reference(session_id)


async def count_eisv_sync_events_by_agents(
    conn, resident_uuids: List[str], window
) -> list:
    """Count `eisv_sync` audit.events rows per agent_id within `window`."""
    if not resident_uuids:
        return []
    return await conn.fetch(
        """
        SELECT agent_id::text AS uuid, count(*) AS n
        FROM audit.events
        WHERE event_type = 'eisv_sync'
          AND agent_id = ANY($1::text[])
          AND ts > now() - $2::interval
        GROUP BY agent_id
        """,
        resident_uuids,
        window,
    )


async def count_lifecycle_pauses_since(
    conn, epoch_started_at, agent_ids: Optional[List[str]] = None
) -> int:
    """Count `lifecycle_paused` audit events since `epoch_started_at`."""
    if agent_ids is not None:
        pause_sql = """
            SELECT count(*)::int FROM audit.events
            WHERE ts >= $1 AND event_type = 'lifecycle_paused'
              AND agent_id = ANY($2::text[])
        """
        return int(
            (await conn.fetchval(pause_sql, epoch_started_at, list(agent_ids))) or 0
        )
    pause_sql = """
        SELECT count(*)::int FROM audit.events
        WHERE ts >= $1 AND event_type = 'lifecycle_paused'
    """
    return int((await conn.fetchval(pause_sql, epoch_started_at)) or 0)


# Product-neutral finding counts grouped by event_type. Uses `right(..., 8)`
# rather than `LIKE '%_finding'` because `_` is a single-character wildcard in
# SQL LIKE patterns.
FINDING_COUNTS_7D_SQL = (
    "SELECT event_type, count(*) AS cnt FROM audit.events "
    "WHERE right(event_type, 8) = '_finding' "
    "AND ts > now() - interval '7 days' "
    "GROUP BY event_type"
)


async def fetch_finding_counts_7d(conn) -> Dict[str, int]:
    """Count `_finding` audit events over the trailing 7 days grouped by `event_type`."""
    rows = await conn.fetch(FINDING_COUNTS_7D_SQL)
    counts: Dict[str, int] = {}
    for row in rows:
        etype = row["event_type"]
        if isinstance(etype, str) and etype:
            counts[etype] = int(row["cnt"] or 0)
    return counts


async def count_service_down_events_within(conn, window_delta) -> int:
    """Count `lease_plane_down` / `service_down` audit events within `window_delta`."""
    n_down = await conn.fetchval(
        """
        SELECT count(*) AS n
        FROM audit.events
        WHERE event_type IN ('lease_plane_down', 'service_down')
          AND ts > now() - $1::interval
        """,
        window_delta,
    )
    return int(n_down or 0)


AUDIT_VOLUME_STATEMENT_TIMEOUT_SQL = "SET LOCAL statement_timeout = '6s'"

# Mirrors `UnitaresSentinel.AuditVolumeWatch.volume_sql` so remote Sentinel
# deployments can query Core over HTTP (`GET /v1/audit/volume-summary`) without
# opening PostgreSQL port 5432 directly.
AUDIT_VOLUME_SUMMARY_SQL = """
WITH e AS (
  SELECT event_type,
         coalesce(nullif(agent_id, ''), nullif(session_id, ''), '') AS source,
         ts,
         coalesce(payload->>'resolution_source' = 'throttle_flush', false) AS flush,
         CASE WHEN jsonb_typeof(payload->'suppressed_since_last') = 'number'
              THEN greatest((payload->>'suppressed_since_last')::numeric, 0)::bigint
              ELSE 0 END AS suppressed,
         CASE WHEN payload->>'resolution_source' = 'throttle_flush'
                   AND pg_input_is_valid(payload->>'suppressed_last_at', 'timestamptz')
              THEN (payload->>'suppressed_last_at')::timestamptz
              ELSE ts END AS suppressed_at
  FROM audit.events
  WHERE ts > now() - interval '24 hours'
),
w AS (
  SELECT event_type,
         source,
         CASE WHEN flush THEN suppressed_at ELSE ts END AS at,
         CASE WHEN flush THEN suppressed ELSE 1 + suppressed END AS weight
  FROM e
)
SELECT event_type,
       source,
       coalesce(sum(weight) FILTER (WHERE at > now() - interval '1 hour'), 0) AS recent,
       coalesce(sum(weight) FILTER (WHERE at > now() - interval '24 hours'
                                      AND at <= now() - interval '1 hour'), 0) AS prior
FROM w
GROUP BY event_type, source
HAVING coalesce(sum(weight) FILTER (WHERE at > now() - interval '1 hour'), 0) >= $1::bigint
ORDER BY recent DESC, event_type, source
"""


async def fetch_audit_volume_summary(
    conn: Any,
    *,
    floor: int = 300,
) -> List[Dict[str, Any]]:
    """Run the 24h audit volume summary query on an acquired connection."""
    rows = await conn.fetch(AUDIT_VOLUME_SUMMARY_SQL, int(floor))
    return [
        {
            "event_type": str(row["event_type"] or ""),
            "source": str(row["source"] or ""),
            "recent": int(row["recent"] or 0),
            "prior": int(row["prior"] or 0),
        }
        for row in rows
    ]


async def query_audit_volume_summary(*, floor: int = 300) -> List[Dict[str, Any]]:
    """Acquire a read-only pool snapshot and compute the 24h audit volume summary."""
    from src import agent_storage

    db = agent_storage.get_db()
    async with db.acquire() as conn:
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            await conn.execute(AUDIT_VOLUME_STATEMENT_TIMEOUT_SQL)
            return await fetch_audit_volume_summary(conn, floor=floor)


async def fetch_pause_divergence_summary(
    conn: Any,
    *,
    days: int,
) -> tuple[Any, Any, list[Any]]:
    """Fetch pause-verdict vs delivered-pause divergence aggregates from `audit.events`."""
    totals = await conn.fetchrow(
        """
        SELECT
          count(*) FILTER (WHERE event_type = 'auto_attest'
                             AND payload->>'decision' = 'pause') AS produced,
          count(*) FILTER (WHERE event_type = 'auto_attest'
                             AND payload->>'decision' = 'pause'
                             AND payload->>'gap_suppressed' = 'true') AS gap_suppressed,
          count(*) FILTER (WHERE event_type = 'lifecycle_paused') AS delivered
        FROM audit.events
        WHERE ts > now() - make_interval(days => $1)
          AND event_type IN ('auto_attest', 'lifecycle_paused')
        """,
        days,
    )
    last_row = await conn.fetchrow(
        "SELECT max(ts) AS last_delivered FROM audit.events "
        "WHERE event_type = 'lifecycle_paused'"
    )
    weekly = await conn.fetch(
        """
        SELECT to_char(date_trunc('week', ts), 'MM-DD') AS week,
               count(*) FILTER (WHERE event_type = 'auto_attest'
                                  AND payload->>'decision' = 'pause') AS produced,
               count(*) FILTER (WHERE event_type = 'lifecycle_paused') AS delivered
        FROM audit.events
        WHERE ts > now() - make_interval(days => $1)
          AND event_type IN ('auto_attest', 'lifecycle_paused')
        GROUP BY date_trunc('week', ts)
        ORDER BY date_trunc('week', ts)
        """,
        days,
    )
    return totals, last_row, weekly


def reported_confidence_lateral_subquery_sql(
    *,
    agent_param: str = "$1",
    window_hours_param: str = "$3",
    ref_ts_expr: str = "ext.ts",
) -> str:
    """Return a LATERAL-compatible SELECT for the latest reported confidence claim
    in ``audit.events`` within ``window_hours_param`` hours at or before ``ref_ts_expr``."""
    return f"""
        SELECT e.confidence AS conf
        FROM audit.events e
        WHERE e.agent_id = {agent_param}
          AND e.confidence IS NOT NULL AND e.confidence > 0
          AND e.event_type = 'auto_attest'
          AND e.payload->>'confidence_source' = 'reported'
          AND e.ts <= {ref_ts_expr}
          AND e.ts > {ref_ts_expr} - ({window_hours_param} * interval '1 hour')
        ORDER BY e.ts DESC
        LIMIT 1
    """


R2_PHASE1_AUDIT_TELEMETRY_SQL = """
SELECT
    event_type,
    COUNT(*)::BIGINT AS event_count,
    MIN(ts) AS first_seen_at,
    MAX(ts) AS last_seen_at
FROM audit.events
WHERE ts >= $1
  AND event_type = ANY($2::TEXT[])
GROUP BY event_type
ORDER BY event_type
"""

LEDGER_HYGIENE_SUMMARY_SQL = """
WITH hygiene_rows AS MATERIALIZED (
    SELECT
        event_type,
        agent_id,
        payload
    FROM audit.events
    WHERE ts >= now() - make_interval(days => $1)
      AND event_type IN (
          'ledger_hygiene.excerpt_redacted',
          'ledger_hygiene.bound_rejected'
      )
),
redaction_totals AS (
    SELECT
        COUNT(*)::bigint AS excerpt_redacted_events,
        COUNT(DISTINCT NULLIF(agent_id, '')) FILTER (
            WHERE agent_id IS NOT NULL AND agent_id <> 'unauthenticated'
        )::bigint AS distinct_agents_redacted
    FROM hygiene_rows
    WHERE event_type = 'ledger_hygiene.excerpt_redacted'
),
redaction_cats AS (
    SELECT
        kv.key AS category,
        SUM(
            CASE WHEN jsonb_typeof(kv.value) = 'number'
                 THEN LEAST(GREATEST(trunc((kv.value #>> '{}')::numeric), 0), 1000000000000)::bigint
                 ELSE 0 END
        )::bigint AS cnt
    FROM hygiene_rows r,
    LATERAL jsonb_each(
        CASE WHEN jsonb_typeof(r.payload->'categories') = 'object'
             THEN r.payload->'categories'
             ELSE '{}'::jsonb END
    ) AS kv(key, value)
    WHERE r.event_type = 'ledger_hygiene.excerpt_redacted'
    GROUP BY kv.key
),
bound_totals AS (
    SELECT
        COUNT(*) FILTER (
            WHERE COALESCE(payload->>'resolution_source', '') <> 'throttle_flush'
        )::bigint AS emitted_events,
        COALESCE(SUM(
            CASE WHEN jsonb_typeof(payload->'suppressed_since_last') <> 'number'
                 THEN 0
                 WHEN COALESCE(payload->>'resolution_source', '') <> 'throttle_flush'
                 THEN LEAST(GREATEST(trunc((payload->>'suppressed_since_last')::numeric), 0), 1000000000000)::bigint
                 WHEN pg_input_is_valid(payload->>'suppressed_last_at', 'timestamptz')
                  AND (CASE WHEN pg_input_is_valid(payload->>'suppressed_last_at', 'timestamptz')
                            THEN (payload->>'suppressed_last_at')::timestamptz
                            ELSE NULL END) >= now() - make_interval(days => $1)
                 THEN LEAST(GREATEST(trunc((payload->>'suppressed_since_last')::numeric), 0), 1000000000000)::bigint
                 ELSE 0 END
        ), 0)::bigint AS suppressed_events,
        COUNT(*) FILTER (
            WHERE COALESCE(payload->>'resolution_source', '') <> 'throttle_flush'
              AND (
                  payload->>'identity_state' = 'unresolved'
                  OR agent_id = 'unauthenticated'
              )
        )::bigint AS unresolved_identity_events
    FROM hygiene_rows
    WHERE event_type = 'ledger_hygiene.bound_rejected'
),
bound_reasons AS (
    SELECT
        kv.key AS reason_code,
        SUM(
            CASE WHEN jsonb_typeof(kv.value) = 'number'
                 THEN LEAST(GREATEST(trunc((kv.value #>> '{}')::numeric), 0), 1000000000000)::bigint
                 ELSE 0 END
        )::bigint AS cnt
    FROM hygiene_rows r,
    LATERAL jsonb_each(
        CASE WHEN jsonb_typeof(r.payload->'reason_codes') = 'object'
             THEN r.payload->'reason_codes'
             ELSE '{}'::jsonb END
    ) AS kv(key, value)
    WHERE r.event_type = 'ledger_hygiene.bound_rejected'
      AND COALESCE(r.payload->>'resolution_source', '') <> 'throttle_flush'
    GROUP BY kv.key
),
bound_tools_ranked AS (
    SELECT
        COALESCE(NULLIF(payload->>'tool_name', ''), '<unknown>') AS tool_name,
        COUNT(*)::bigint AS emitted_cnt,
        ROW_NUMBER() OVER (
            ORDER BY COUNT(*) DESC, COALESCE(NULLIF(payload->>'tool_name', ''), '<unknown>') ASC
        ) AS rn
    FROM hygiene_rows
    WHERE event_type = 'ledger_hygiene.bound_rejected'
      AND COALESCE(payload->>'resolution_source', '') <> 'throttle_flush'
    GROUP BY 1
),
bound_tools_capped AS (
    SELECT
        CASE WHEN rn <= 10 THEN tool_name ELSE '<other>' END AS tool_bucket,
        SUM(emitted_cnt)::bigint AS cnt
    FROM bound_tools_ranked
    GROUP BY 1
)
SELECT jsonb_build_object(
    'excerpt_redacted_events', (SELECT excerpt_redacted_events FROM redaction_totals),
    'distinct_agents_redacted', (SELECT distinct_agents_redacted FROM redaction_totals),
    'by_category', COALESCE(
        (SELECT jsonb_object_agg(category, cnt) FROM redaction_cats WHERE cnt > 0),
        '{}'::jsonb
    ),
    'bound_rejected_emitted_events', (SELECT emitted_events FROM bound_totals),
    'bound_rejected_suppressed_events', (SELECT suppressed_events FROM bound_totals),
    'bound_rejected_unresolved_identity_events', (SELECT unresolved_identity_events FROM bound_totals),
    'by_reason_code', COALESCE(
        (SELECT jsonb_object_agg(reason_code, cnt) FROM bound_reasons WHERE cnt > 0),
        '{}'::jsonb
    ),
    'by_tool', COALESCE(
        (SELECT jsonb_object_agg(tool_bucket, cnt) FROM bound_tools_capped WHERE cnt > 0),
        '{}'::jsonb
    )
) AS summary
"""


LEDGER_HYGIENE_QUERY_TIMEOUT_SECONDS = 5.0


async def fetch_ledger_hygiene_summary(
    conn: Any,
    *,
    window_days: int,
    timeout: float = LEDGER_HYGIENE_QUERY_TIMEOUT_SECONDS,
) -> Dict[str, Any]:
    """Aggregate discrete `ledger_hygiene.*` audit events over `window_days`."""
    row = await conn.fetchrow(
        LEDGER_HYGIENE_SUMMARY_SQL,
        int(window_days),
        timeout=float(timeout),
    )
    if row is None:
        raise ValueError("ledger hygiene summary query returned no row")
    summary = row["summary"] if isinstance(row, dict) or hasattr(row, "__getitem__") else None
    if isinstance(summary, str):
        parsed = json.loads(summary)
        if isinstance(parsed, dict):
            return parsed
    if isinstance(summary, dict):
        return dict(summary)
    raise TypeError("ledger hygiene summary query did not return a JSON object")
