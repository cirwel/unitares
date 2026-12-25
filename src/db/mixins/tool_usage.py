"""Tool usage and outcome event operations mixin for PostgresBackend."""

from __future__ import annotations

import json
import os
import uuid
from typing import Any, Dict, List, Optional
from datetime import datetime

from src.logging_utils import get_logger

logger = get_logger(__name__)


def _is_missing_outcome_partition(exc: Exception) -> bool:
    msg = str(exc).lower()
    return "no partition of relation" in msg and "outcome_events" in msg


def _is_missing_verification_source_column(exc: Exception) -> bool:
    msg = str(exc).lower()
    class_name = exc.__class__.__name__.lower()
    return (
        "verification_source" in msg
        and ("does not exist" in msg or "undefinedcolumn" in class_name)
    )


class ToolUsageMixin:
    """Tool usage recording, outcome events, and EISV queries."""

    async def append_tool_usage(
        self,
        agent_id: Optional[str],
        session_id: Optional[str],
        tool_name: str,
        latency_ms: Optional[int],
        success: bool,
        error_type: Optional[str] = None,
        payload: Optional[Dict[str, Any]] = None,
    ) -> bool:
        session_id = _session_ref(session_id)
        async with self.acquire() as conn:
            try:
                await conn.execute(
                    """
                    INSERT INTO audit.tool_usage
                        (ts, agent_id, session_id, tool_name, latency_ms, success, error_type, payload)
                    VALUES (now(), $1, $2, $3, $4, $5, $6, $7)
                    """,
                    agent_id, session_id, tool_name, latency_ms, success, error_type,
                    json.dumps(payload or {}),
                )
                return True
            except Exception as e:
                logger.error(f"append_tool_usage failed for agent={agent_id} tool={tool_name}: {e}")
                return False

    async def record_outcome_event(
        self,
        agent_id: str,
        outcome_type: str,
        is_bad: bool,
        outcome_score: Optional[float] = None,
        session_id: Optional[str] = None,
        eisv_e: Optional[float] = None,
        eisv_i: Optional[float] = None,
        eisv_s: Optional[float] = None,
        eisv_v: Optional[float] = None,
        eisv_phi: Optional[float] = None,
        eisv_verdict: Optional[str] = None,
        eisv_coherence: Optional[float] = None,
        eisv_regime: Optional[str] = None,
        detail: Optional[Dict[str, Any]] = None,
        verification_source: Optional[str] = None,
        corroboration_applied: bool = False,
    ) -> Optional[str]:
        """Insert one outcome event. Returns outcome_id UUID string or None on failure.

        ``verification_source`` is the v1 enum (agent_reported_tool_result |
        server_observation | external_signal), promoted to a top-level column
        in migration 038. Callers must pass a value matching the enum or NULL;
        the CHECK constraint rejects other strings. Optional for backwards
        compatibility with pre-Phase-1 callers; future migration will require it.
        """
        session_id = _session_ref(session_id)
        from src.outcome_corroboration import (
            ceiling_for_verification_source,
            enrich_detail_with_corroboration,
        )
        from config.governance_config import GovernanceConfig

        # --- EISV outcome-snapshot bridge (Stage-0 population bridge; roadmap §4a / Appendix B) ---
        # External-signal / test outcomes arrive through callers that do not carry an EISV
        # snapshot, so eisv_* land NULL and the row can never join an agent's state for the
        # residual-vs-Phi falsifiability test (§6.3). When no EISV was supplied and the agent
        # has a real (non-synthetic) measured state, snapshot it at outcome time. Fires only
        # when every channel is None — never overrides an explicit snapshot — and self-limits
        # to agents already in the EISV system (get_latest_eisv_by_agent_id excludes bootstrap
        # rows and returns None otherwise, so non-instrumented agents stay NULL, never faked).
        if (
            eisv_e is None and eisv_i is None and eisv_s is None and eisv_v is None
            and eisv_phi is None and eisv_verdict is None
            and eisv_coherence is None and eisv_regime is None
        ):
            try:
                _snap = await self.get_latest_eisv_by_agent_id(agent_id)
            except Exception:
                _snap = None
            if _snap:
                eisv_e, eisv_i, eisv_s, eisv_v = (
                    _snap.get("E"), _snap.get("I"), _snap.get("S"), _snap.get("V"),
                )
                eisv_phi, eisv_verdict = _snap.get("phi"), _snap.get("verdict")
                eisv_coherence, eisv_regime = _snap.get("coherence"), _snap.get("regime")
                detail = dict(detail or {})
                detail["eisv_snapshot_source"] = "outcome_bridge"

        # THIS IS THE SHARED WRITE PATH -- every outcome row is serialised from
        # `corroborated_detail` below, including the four phases.py callers that
        # never touch _record_outcome_event_inline. The cap has to hold HERE, not
        # only in the recorder.
        #
        # Do not re-grade detail that was already graded upstream. A 2026-09-19
        # review found this re-grading it without a ceiling: a row the recorder
        # capped at tool_observed/0.65 was stored as substrate_observed/0.85,
        # because the free-text vocabulary the cap compensates for survives in
        # the detail. The tool response and the persisted row then disagreed,
        # in the direction that flattered the claim.
        #
        # Re-grading is also no longer merely redundant: now that the grader is
        # default-deny, a second ungated pass would DOWNGRADE legitimate
        # server-observed rows. Preserving the upstream verdict is what keeps
        # both directions correct.
        # The already-graded signal is a PARAMETER, never a field inside the
        # caller's detail. Keying it on detail["corroboration_grade"] made the
        # grader's own verdict forgeable by anyone reaching this shared boundary
        # -- presence-checking a caller-shaped field is an authorization bypass,
        # not a cache check. Stripping those keys on the public path narrows the
        # blast radius but cannot fix a shared boundary, because every other
        # caller of this method is also "the caller".
        if corroboration_applied:
            corroborated_detail = dict(detail or {})
        else:
            corroborated_detail = enrich_detail_with_corroboration(
                detail,
                outcome_type=outcome_type,
                verification_source=verification_source,
                ceiling=ceiling_for_verification_source(verification_source),
            )
        async with self.acquire() as conn:
            def _detail_json(*, legacy_verification_source: bool = False) -> str:
                payload = dict(corroborated_detail)
                if legacy_verification_source and verification_source is not None:
                    payload.setdefault("verification_source", verification_source)
                return json.dumps(payload)

            async def _insert(*, include_verification_source: bool = True):
                if include_verification_source:
                    return await conn.fetchval(
                        """
                        INSERT INTO audit.outcome_events
                            (ts, agent_id, session_id, outcome_type, outcome_score, is_bad,
                             eisv_e, eisv_i, eisv_s, eisv_v, eisv_phi, eisv_verdict, eisv_coherence, eisv_regime,
                             detail, epoch, verification_source)
                        VALUES (now(), $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16)
                        RETURNING outcome_id
                        """,
                        agent_id, session_id, outcome_type, outcome_score, is_bad,
                        eisv_e, eisv_i, eisv_s, eisv_v, eisv_phi, eisv_verdict, eisv_coherence, eisv_regime,
                        _detail_json(),
                        GovernanceConfig.CURRENT_EPOCH,
                        verification_source,
                    )

                return await conn.fetchval(
                    """
                    INSERT INTO audit.outcome_events
                        (ts, agent_id, session_id, outcome_type, outcome_score, is_bad,
                         eisv_e, eisv_i, eisv_s, eisv_v, eisv_phi, eisv_verdict, eisv_coherence, eisv_regime,
                         detail, epoch)
                    VALUES (now(), $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15)
                    RETURNING outcome_id
                    """,
                    agent_id, session_id, outcome_type, outcome_score, is_bad,
                    eisv_e, eisv_i, eisv_s, eisv_v, eisv_phi, eisv_verdict, eisv_coherence, eisv_regime,
                    _detail_json(legacy_verification_source=True),
                    GovernanceConfig.CURRENT_EPOCH,
                )

            try:
                outcome_id = await _insert()
                return str(outcome_id) if outcome_id else None
            except Exception as exc:
                last_exc = exc

            if _is_missing_outcome_partition(last_exc):
                logger.warning(
                    "record_outcome_event encountered missing outcome_events partition; "
                    "running audit.partition_maintenance() before one retry"
                )
                try:
                    await conn.fetchval("SELECT audit.partition_maintenance()")
                    outcome_id = await _insert()
                    return str(outcome_id) if outcome_id else None
                except Exception as retry_exc:
                    last_exc = retry_exc

            if _is_missing_verification_source_column(last_exc):
                logger.warning(
                    "record_outcome_event found audit.outcome_events without "
                    "verification_source column; retrying legacy insert without "
                    "optional provenance column"
                )
                try:
                    outcome_id = await _insert(include_verification_source=False)
                    return str(outcome_id) if outcome_id else None
                except Exception as retry_exc:
                    last_exc = retry_exc

            logger.error(
                "record_outcome_event failed for agent=%s outcome_type=%s: %s",
                agent_id,
                outcome_type,
                last_exc,
            )
            return None

    async def has_outcome_prediction_binding(
        self,
        *,
        agent_id: str,
        prediction_id: str,
    ) -> bool:
        """Return True if an authoritative binding row still exists for (agent_id, prediction_id)."""
        if not agent_id or not prediction_id:
            return False
        async with self.acquire() as conn:
            try:
                return bool(
                    await conn.fetchval(
                        """
                        SELECT EXISTS (
                            SELECT 1 FROM audit.outcome_prediction_bindings
                            WHERE agent_id = $1 AND prediction_id = $2
                        )
                        """,
                        str(agent_id),
                        str(prediction_id),
                    )
                )
            except Exception as exc:
                logger.warning(
                    "has_outcome_prediction_binding failed for %s/%s: %s",
                    agent_id,
                    prediction_id,
                    exc,
                )
                return False

    async def record_bound_outcome_event(
        self,
        *,
        agent_id: str,
        prediction_id: str,
        request_digest: str,
        outcome_type: str,
        is_bad: bool,
        outcome_score: Optional[float] = None,
        session_id: Optional[str] = None,
        eisv_e: Optional[float] = None,
        eisv_i: Optional[float] = None,
        eisv_s: Optional[float] = None,
        eisv_v: Optional[float] = None,
        eisv_phi: Optional[float] = None,
        eisv_verdict: Optional[str] = None,
        eisv_coherence: Optional[float] = None,
        eisv_regime: Optional[str] = None,
        detail: Optional[Dict[str, Any]] = None,
        eisv_snapshot: Optional[Dict[str, Any]] = None,
        verification_source: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Atomically claim a prediction and insert its canonical outcome.

        The unpartitioned binding ledger is the global uniqueness authority.
        Its claim and the range-partitioned outcome row share one transaction;
        identical callers replay canonical response material from the ledger.
        """
        session_id = _session_ref(session_id)
        from config.governance_config import GovernanceConfig

        claim_token = uuid.uuid4()
        detail_json = json.dumps(detail or {})
        snapshot_json = json.dumps(eisv_snapshot) if eisv_snapshot is not None else None

        def _decode_json(value: Any) -> Any:
            if isinstance(value, str):
                return json.loads(value)
            return value

        def _result(status: str, claim: Any) -> Dict[str, Any]:
            return {
                "status": status,
                "outcome_id": str(claim["canonical_outcome_id"]),
                "outcome_type": claim["canonical_outcome_type"],
                "outcome_score": claim["canonical_outcome_score"],
                "is_bad": claim["canonical_is_bad"],
                "detail": _decode_json(claim["canonical_detail"]),
                "eisv_snapshot": _decode_json(claim["canonical_eisv_snapshot"]),
            }

        async def _attempt(conn: Any) -> Dict[str, Any]:
            async with conn.transaction():
                claim = await conn.fetchrow(
                    """
                    INSERT INTO audit.outcome_prediction_bindings AS existing
                        (agent_id, prediction_id, request_digest, claim_token,
                         canonical_eisv_snapshot, canonical_outcome_type,
                         canonical_outcome_score, canonical_is_bad, canonical_detail)
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
                    ON CONFLICT (agent_id, prediction_id) DO UPDATE
                    SET request_digest = existing.request_digest
                    WHERE existing.request_digest = EXCLUDED.request_digest
                    RETURNING canonical_outcome_id, canonical_outcome_ts,
                              request_digest, claim_token, canonical_eisv_snapshot,
                              canonical_outcome_type, canonical_outcome_score,
                              canonical_is_bad, canonical_detail
                    """,
                    agent_id,
                    prediction_id,
                    request_digest,
                    claim_token,
                    snapshot_json,
                    outcome_type,
                    outcome_score,
                    is_bad,
                    detail_json,
                )
                if claim is None:
                    existing = await conn.fetchrow(
                        """
                        SELECT canonical_outcome_id, request_digest
                        FROM audit.outcome_prediction_bindings
                        WHERE agent_id = $1 AND prediction_id = $2
                        """,
                        agent_id,
                        prediction_id,
                    )
                    return {
                        "status": "conflict",
                        "outcome_id": str(existing["canonical_outcome_id"]),
                    }

                owns_claim = str(claim["claim_token"]) == str(claim_token)
                if not owns_claim:
                    result = _result("existing", claim)
                    # A replay reports the first write's calibration answer.
                    # Its delivery row, if any, was written in that
                    # transaction, and cleanup removes a delivery only after
                    # its binding, so the row is here for as long as a
                    # replay can be. A concurrent replay's binding insert
                    # waits on the owner's unique key, and under the default
                    # READ COMMITTED this separate statement then sees the
                    # owner's committed delivery row.
                    result["calibration_queued"] = bool(await conn.fetchval(
                        "SELECT EXISTS (SELECT 1 FROM audit.outcome_calibration_deliveries "
                        "WHERE outcome_id = $1)",
                        claim["canonical_outcome_id"],
                    ))
                    return result

                await conn.fetchrow(
                    """
                    INSERT INTO audit.outcome_events
                        (ts, outcome_id, agent_id, session_id, outcome_type,
                         outcome_score, is_bad, eisv_e, eisv_i, eisv_s, eisv_v,
                         eisv_phi, eisv_verdict, eisv_coherence, eisv_regime,
                         detail, epoch, verification_source)
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11,
                            $12, $13, $14, $15, $16, $17, $18)
                    RETURNING outcome_type, outcome_score, is_bad, detail
                    """,
                    claim["canonical_outcome_ts"],
                    claim["canonical_outcome_id"],
                    agent_id,
                    session_id,
                    outcome_type,
                    outcome_score,
                    is_bad,
                    eisv_e,
                    eisv_i,
                    eisv_s,
                    eisv_v,
                    eisv_phi,
                    eisv_verdict,
                    eisv_coherence,
                    eisv_regime,
                    detail_json,
                    GovernanceConfig.CURRENT_EPOCH,
                    verification_source,
                )
                from src.calibration_delivery import enqueue_delivery
                queued = await enqueue_delivery(
                    conn, claim=claim, agent_id=agent_id, prediction_id=prediction_id,
                )
                result = _result("created", claim)
                # What the outbox actually did in this transaction, so the
                # reply reports the write rather than re-deriving it.
                result["calibration_queued"] = bool(queued)
                return result

        async with self.acquire() as conn:
            try:
                return await _attempt(conn)
            except Exception as exc:
                last_exc = exc

            if _is_missing_outcome_partition(last_exc):
                logger.warning(
                    "record_bound_outcome_event encountered missing outcome_events "
                    "partition; running maintenance before retrying the whole transaction"
                )
                try:
                    await conn.fetchval("SELECT audit.partition_maintenance()")
                    return await _attempt(conn)
                except Exception as retry_exc:
                    last_exc = retry_exc

            logger.error(
                "record_bound_outcome_event failed for agent=%s prediction=%s: %s",
                agent_id,
                prediction_id,
                last_exc,
            )
            return {"status": "error", "error": str(last_exc)}

    async def list_agent_outcomes(self, agent_id: str, *, limit: int) -> List[Dict[str, Any]]:
        """Newest-first outcome events for one agent, unfiltered, for export.

        Unlike ``get_recent_outcomes`` this applies no provenance filter or
        time window: it reads the record, not an input to the estimator.
        """
        if not isinstance(limit, int) or limit < 1:
            raise ValueError("limit must be a positive integer")
        async with self.acquire() as conn:
            rows = await conn.fetch(
                "SELECT outcome_id::text AS outcome_id, ts, outcome_type, outcome_score, "
                "is_bad, verification_source, detail, "
                "eisv_e, eisv_i, eisv_s, eisv_v, eisv_phi, eisv_verdict, "
                "eisv_coherence, eisv_regime "
                "FROM audit.outcome_events WHERE agent_id = $1 "
                "ORDER BY ts DESC LIMIT $2",
                agent_id, limit,
            )
        return [dict(r) for r in rows]

    async def get_recent_outcomes(
        self,
        agent_id: str,
        limit: int = 20,
        since_hours: float = 24.0,
    ) -> List[Dict[str, Any]]:
        """Fetch recent outcome events for an agent.

        Provenance-filtered (Invariant 4: "a signal derived from the loop cannot
        anchor the loop", see grounding/outcome_anchors.py). This feeds
        behavioral_sensor._compute_E / _compute_I at 20% weight each via
        mcp_handlers/updates/phases.py, which is the live verdict path -- so
        without the filter the loop's own ``server_observation`` rows (its
        trajectory self-validations) were scoring the agent they were derived
        from.

        **Exogenous only.** The filter admits ``external_signal`` and excludes
        ``agent_reported_tool_result``, matching ``is_exogenous_anchor``'s
        default. Admitting the soft tier here would not close the loop, only
        move it: this consumer ignores ``evidence_weight`` and the sensor counts
        every qualifying row equally, so three self-reported successes would
        still move live E/I at 20% weight. Self-attestation must not be an
        input to the verdict that judges the attester.

        Provenance-only: no joinable-snapshot clause. That clause is a
        residual-anchor precondition (roadmap §6.3) -- a behavioural read has no
        residual to join, so requiring it would discard genuine outcomes.

        ``verification_source`` is returned so a future weighted implementation
        (contribution scaled by corroboration grade rather than filtered) can be
        built without another schema archaeology pass.

        Default OFF, and **it is not pending a flip**. This docstring used to
        read "the rollout plan is merge-disabled-then-flip", which invites the
        next reader to finish the job by setting it to ``on``. Measured
        2026-08-20, that flip is wrong three separate ways:

        1. **It amputates the governed population.** Over 14 days the standing
           residents carry ~12,400 outcome rows and 15 ``external_signal`` ones
           (Lumen 6218/**0**, Vigil 575/**0**, Sentinel 3762/5, Watcher 1864/10).
           Nothing exogenous observes them and no producer would. They fall below
           ``_compute_E``'s ``>= 3`` gate always, not usually -- 244 of 301
           agent-windows lose the term. The population that keeps it is transient
           interactive sessions, which is the inverse of the intended selection.
        2. **The fallback is a different formula, and every surviving term is
           loop-derived.** ``E`` goes from ``.35d + .25c + .20k + .20*outcome``
           to ``.40d + .30c + .30k``, raising ``decision_e`` -- which is the
           verdict path's own prior verdicts (``governance_monitor.py``) -- from
           0.35 to 0.40. So the flip takes residents from ~80% to 100%
           loop-derived *in the name of* Invariant 4. ``decision_e`` is the real
           violation; this filter is not the lever for it.
        3. **It would contaminate the pre-registered 2026-12-01 read.**
           ``scripts/analysis/eisv_skeptic_report.py`` features come from the
           persisted ``eisv_e``/``eisv_i`` on outcome rows and its default
           ``--anchor-scope trusted`` is this same predicate. Since
           ``external_signal.outcome_score`` is exactly ``1 - is_bad`` (2 distinct
           values fleet-wide), 20% of E would become a 24h moving mean of that
           read's own target. Its leak guard is temporal and cannot see this.

        The measured effect is also small and two-sided -- median dE -0.0145,
        p05 -0.0325 / p95 +0.0275 -- so there is no urgency argument either.

        **What this flag is actually for:** it is the *seam*, not the answer. As
        the module note in ``grounding/outcome_anchors.py`` puts it, a consumer
        that wants soft evidence "must weight by corroboration grade, not merely
        admit it". ``verification_source`` is returned above so that weighted
        version can be built. The ``>= 3`` cliff is the defect to fix -- replace
        the if/else with continuous shrinkage on evidence mass -- not the
        provenance mix.

        **What would make the flip reasonable again** (falsify the premise, do
        not just re-argue it): a genuine exogenous observer wired to the resident
        agents, such that they clear the gate on rows that are not an in-tree
        self-re-check. Until then this stays off. Full evidence, including the
        queries: KG discovery ``2026-08-20T19:54:02.173817+00:00``.
        """
        from src.grounding.outcome_anchors import EXOGENOUS_OUTCOMES_SQL

        provenance_filter = (
            os.environ.get("UNITARES_OUTCOME_PROVENANCE_FILTER", "off")
            .strip().lower() in {"on", "1", "true", "yes"}
        )
        # Flag OFF must be byte-identical to the legacy query — including the
        # column list: selecting verification_source unconditionally would make
        # every call raise (and the except below silently return []) on a DB
        # where migration 039 has not run, which the write path in this same
        # file explicitly supports as a live state.
        predicate = f"AND {EXOGENOUS_OUTCOMES_SQL}" if provenance_filter else ""
        columns = "outcome_type, is_bad, outcome_score, ts"
        if provenance_filter:
            columns += ", verification_source"
        async with self.acquire() as conn:
            try:
                rows = await conn.fetch(
                    f"""
                    SELECT {columns}
                    FROM audit.outcome_events
                    WHERE agent_id = $1
                      AND ts >= now() - make_interval(hours => $2)
                      {predicate}
                    ORDER BY ts DESC
                    LIMIT $3
                    """,
                    agent_id, since_hours, limit,
                )
                return [dict(r) for r in rows]
            except Exception:
                logger.warning(
                    "get_recent_outcomes query failed for %s — returning [] "
                    "(outcome term drops out of E/I silently)",
                    agent_id, exc_info=True,
                )
                return []

    async def get_latest_eisv_by_agent_id(self, agent_id: str) -> Optional[Dict[str, Any]]:
        """Fetch latest measured EISV snapshot for an agent.

        Bootstrap (synthetic) rows are excluded — the outcome correlator
        snapshots EISV at outcome-event time for calibration; correlating
        a real test outcome against a synthetic 0.5/0.5/0.5 anchor would
        inject default-encoded noise into every agent's calibration prior.
        Per onboard-bootstrap-checkin §4.1.
        """
        from config.governance_config import GovernanceConfig
        from .identity import identity_join_on_id_sql
        from .state import latest_measured_eisv_by_agent_sql

        query_sql = latest_measured_eisv_by_agent_sql(
            identity_join_sql=identity_join_on_id_sql(
                source_alias="s", identity_alias="i"
            ),
            identity_alias="i",
        )
        async with self.acquire() as conn:
            try:
                row = await conn.fetchrow(
                    query_sql,
                    agent_id,
                    GovernanceConfig.CURRENT_EPOCH,
                )
                if not row:
                    return None
                state_json = json.loads(row["state_json"]) if isinstance(row["state_json"], str) else row["state_json"]
                return {
                    "E": state_json.get("E"),
                    "I": row["integrity"],
                    "S": row["entropy"],
                    "V": row["volatility"],
                    "phi": state_json.get("phi"),
                    "verdict": state_json.get("verdict"),
                    "coherence": row["coherence"],
                    "regime": row["regime"],
                }
            except Exception:
                return None

    async def get_agent_external_calibration(
        self, agent_id: str, limit: int = 500, claim_window_hours: float = 24.0
    ) -> Optional[Dict[str, Any]]:
        """Score the agent's confidence claims against externally-verified outcomes.

        For each of the agent's `verification_source='external_signal'` task/test
        outcomes, the most recent prior confidence claim from `audit.events`
        (within ``claim_window_hours``) is the claim being scored, so a claim is
        never borrowed across agents. Self-reported outcomes are deliberately
        excluded so the feedback cannot be self-referential.

        Only a claim counts: an `auto_attest` row stamped
        `confidence_source='reported'`. That is the confidence's own
        provenance; it does not depend on `epistemic_class`, which records who
        composed the summary (an SDK resident's substrate summary can carry a
        genuine confidence estimate). Scoring server-derived confidence
        against outcomes is circular, simulated and server-clamped values are
        stamped otherwise, and the confidence column on other event types is
        not a claim. Rows written
        before the stamp existed carry no source and never count. Outcomes the
        outcome protocol marked `calibration_excluded` (e.g. scraped
        confidence, unbound harness rows) are excluded here too, so this
        mirror cannot score what calibration itself refuses.

        Returns aggregate stats plus `n_batches` (distinct sessions) because
        adjudication batches are not independent samples (unitares#1370), or
        None when no external outcome has a joinable claim.
        """
        from .audit import reported_confidence_lateral_subquery_sql

        claim_subquery_sql = reported_confidence_lateral_subquery_sql(
            agent_param="$1",
            window_hours_param="$3",
            ref_ts_expr="ext.ts",
        )
        async with self.acquire() as conn:
            try:
                row = await conn.fetchrow(
                    f"""
                    WITH ext AS (
                        SELECT o.ts, o.is_bad, o.session_id
                        FROM audit.outcome_events o
                        WHERE o.agent_id = $1
                          AND o.verification_source = 'external_signal'
                          AND COALESCE(o.detail->>'calibration_excluded', 'false') <> 'true'
                          AND o.outcome_type IN
                              ('task_completed','task_failed','test_passed','test_failed')
                        ORDER BY o.ts DESC
                        LIMIT $2
                    ),
                    scored AS (
                        SELECT ext.is_bad, ext.session_id, c.conf
                        FROM ext
                        JOIN LATERAL ({claim_subquery_sql}) c ON true
                    )
                    SELECT count(*) AS n,
                           count(DISTINCT session_id) AS n_batches,
                           avg(conf) AS mean_claim,
                           avg(CASE WHEN is_bad THEN 0.0 ELSE 1.0 END) AS success_rate,
                           avg(power(conf - CASE WHEN is_bad THEN 0.0 ELSE 1.0 END, 2)) AS brier
                    FROM scored
                    """,
                    agent_id, limit, claim_window_hours,
                )
                if not row or not row["n"]:
                    return None
                return {
                    "n": int(row["n"]),
                    "n_batches": int(row["n_batches"] or 0),
                    "mean_claim": round(float(row["mean_claim"]), 3),
                    "success_rate": round(float(row["success_rate"]), 3),
                    "brier": round(float(row["brier"]), 4),
                }
            except Exception as exc:
                logger.info("external calibration query failed: %s", exc)
                return None

    async def query_tool_usage(
        self,
        agent_id: Optional[str] = None,
        tool_name: Optional[str] = None,
        start_time: Optional[datetime] = None,
        end_time: Optional[datetime] = None,
        limit: int = 1000,
    ) -> List[Dict[str, Any]]:
        conditions = []
        params = []
        param_idx = 1

        if agent_id:
            conditions.append(f"agent_id = ${param_idx}")
            params.append(agent_id)
            param_idx += 1
        if tool_name:
            conditions.append(f"tool_name = ${param_idx}")
            params.append(tool_name)
            param_idx += 1
        if start_time:
            conditions.append(f"ts >= ${param_idx}")
            params.append(start_time)
            param_idx += 1
        if end_time:
            conditions.append(f"ts <= ${param_idx}")
            params.append(end_time)
            param_idx += 1

        where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        params.append(limit)

        async with self.acquire() as conn:
            rows = await conn.fetch(
                f"""
                SELECT ts, usage_id, agent_id, session_id, tool_name, latency_ms, success, error_type, payload
                FROM audit.tool_usage
                {where_clause}
                ORDER BY ts DESC
                LIMIT ${param_idx}
                """,
                *params,
            )
            return [
                {
                    "ts": r["ts"],
                    "usage_id": str(r["usage_id"]),
                    "agent_id": r["agent_id"],
                    "session_id": r["session_id"],
                    "tool_name": r["tool_name"],
                    "latency_ms": r["latency_ms"],
                    "success": r["success"],
                    "error_type": r["error_type"],
                    "payload": json.loads(r["payload"]) if isinstance(r["payload"], str) else r["payload"],
                }
                for r in rows
            ]


def _session_ref(session_id):
    """Rows here are readable by other callers (outcome and usage queries), and
    a keyed session id is a bearer credential: store its audit reference."""
    from src.mcp_handlers.identity.stable_session import audit_reference

    return audit_reference(session_id)


async def fetch_timeline_outcomes(
    conn,
    *,
    start,
    agent_id: Optional[str],
    exclude_type: Optional[str],
    limit: int,
) -> list:
    """Outcome events since `start`, newest first, for GET /v1/timeline.

    `exclude_type` leaves out one outcome type (the server's own trajectory
    re-scores); None keeps every type.
    """
    return await conn.fetch(
        """
        SELECT ts, outcome_id, agent_id, outcome_type, outcome_score,
               is_bad, verification_source,
               detail->>'reported_confidence' AS reported_confidence,
               detail->>'prediction_id' AS prediction_id,
               detail->>'decision_action' AS decision_action
        FROM audit.outcome_events
        WHERE ts >= $1
          AND ($2::text IS NULL OR agent_id = $2)
          AND ($3::text IS NULL OR outcome_type <> $3)
        ORDER BY ts DESC
        LIMIT $4
        """,
        start, agent_id, exclude_type, limit,
    )


async def fetch_outcomes_for_correlation(
    conn, *, agent_id: Optional[str], since_hours: float
) -> list:
    """Fetch outcome events with EISV snapshots within `since_hours`."""
    if agent_id:
        return await conn.fetch(
            """
            SELECT outcome_type, is_bad, outcome_score,
                   eisv_e, eisv_i, eisv_s, eisv_v, eisv_phi,
                   eisv_verdict, eisv_coherence, eisv_regime,
                   detail, ts, agent_id
            FROM audit.outcome_events
            WHERE agent_id = $1
              AND ts >= now() - make_interval(hours => $2)
            ORDER BY ts ASC
            """,
            agent_id,
            since_hours,
        )
    return await conn.fetch(
        """
        SELECT outcome_type, is_bad, outcome_score,
               eisv_e, eisv_i, eisv_s, eisv_v, eisv_phi,
               eisv_verdict, eisv_coherence, eisv_regime,
               detail, ts, agent_id
        FROM audit.outcome_events
        WHERE ts >= now() - make_interval(hours => $1)
        ORDER BY ts ASC
        """,
        since_hours,
    )


async def count_trajectory_validated_outcomes_for_epoch(
    conn, current_epoch: int, agent_ids: Optional[List[str]] = None
) -> int:
    """Count `trajectory_validated` outcome events for `current_epoch`."""
    if agent_ids is not None:
        proceed_sql = """
            SELECT count(*)::int FROM audit.outcome_events
            WHERE epoch = $1 AND outcome_type = 'trajectory_validated'
              AND agent_id = ANY($2::text[])
        """
        return int(
            (await conn.fetchval(proceed_sql, current_epoch, list(agent_ids))) or 0
        )
    proceed_sql = """
        SELECT count(*)::int FROM audit.outcome_events
        WHERE epoch = $1 AND outcome_type = 'trajectory_validated'
    """
    return int((await conn.fetchval(proceed_sql, current_epoch)) or 0)


async def fetch_outcome_evidence_page(
    conn,
    *,
    start_dt,
    end_dt,
    target_agent_id: Optional[str],
    outcome_type: Optional[str],
    limit: int,
) -> list:
    """Fetch the bounded page of outcome events for `outcome_evidence_query`."""
    return await conn.fetch(
        """
        SELECT
          outcome_id::text AS outcome_id,
          ts,
          agent_id,
          session_id,
          outcome_type,
          outcome_score,
          is_bad,
          verification_source,
          detail
        FROM audit.outcome_events
        WHERE ts >= $1
          AND ts <= $2
          AND ($3::text IS NULL OR agent_id = $3)
          AND ($4::text IS NULL OR outcome_type = $4)
        ORDER BY ts DESC
        LIMIT $5
        """,
        start_dt,
        end_dt,
        target_agent_id,
        outcome_type,
        limit,
    )


async def fetch_outcome_evidence_aggregate_batch(
    conn,
    *,
    start_dt,
    end_dt,
    target_agent_id: Optional[str],
    outcome_type: Optional[str],
    cursor_ts,
    cursor_id,
    batch_size: int,
) -> list:
    """Fetch one keyset-paginated batch of outcome events for window aggregation."""
    return await conn.fetch(
        """
        SELECT ts, outcome_id, agent_id, outcome_type,
               verification_source, detail
        FROM audit.outcome_events
        WHERE ts >= $1
          AND ts <= $2
          AND ($3::text IS NULL OR agent_id = $3)
          AND ($4::text IS NULL OR outcome_type = $4)
          AND ($5::timestamptz IS NULL
               OR (ts, outcome_id) < ($5::timestamptz, $6::uuid))
        ORDER BY ts DESC, outcome_id DESC
        LIMIT $7
        """,
        start_dt,
        end_dt,
        target_agent_id,
        outcome_type,
        cursor_ts,
        cursor_id,
        batch_size,
    )


def _build_eisv_telemetry_calibration_sql() -> str:
    """Assemble the strict outcome-linked EISV calibration query from component-owned SQL."""
    from src.grounding.outcome_anchors import anchored_outcomes_predicate
    from .identity import identity_from_sql
    from .state import prior_measured_state_lateral_sql

    strict_anchor_sql = anchored_outcomes_predicate(table_alias="o")
    prior_state_sql = prior_measured_state_lateral_sql(
        identity_from_sql_fragment=identity_from_sql("i"),
    )
    return f"""
SELECT
    o.outcome_id,
    o.ts,
    o.agent_id,
    o.is_bad,
    o.detail,
    ps.recorded_at AS prior_recorded_at,
    ps.risk_score::double precision AS prior_risk,
    ps.state_json #>> '{{eisv_telemetry,schema}}' AS prior_telemetry_schema,
    ps.state_json #>> '{{eisv_telemetry,measurement_id}}' AS prior_measurement_id
FROM audit.outcome_events o
LEFT JOIN LATERAL (
{prior_state_sql}
) ps ON TRUE
WHERE o.ts >= now() - make_interval(days => $1)
  AND {strict_anchor_sql}
ORDER BY o.ts
"""


EISV_TELEMETRY_CALIBRATION_SQL = _build_eisv_telemetry_calibration_sql()
