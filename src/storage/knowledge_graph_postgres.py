"""
PostgreSQL Knowledge Graph Backend

Implements the knowledge graph interface using PostgreSQL with FTS (tsvector).
This provides unified storage with the main database and better FTS than AGE.
"""

from datetime import datetime
import json
import secrets
from typing import Any, Dict, List, Optional
from src.knowledge_graph import (
    DiscoveryNode,
    ResponseTo,
    apply_closure_reopen_rule,
    closure_evidence_from_stored,
    closure_evidence_to_json,
)
from src.db.mixins.knowledge_graph import (
    SupersedesEdgeRejectedError,
    acquire_supersedes_advisory_lock,
    insert_supersedes_edge_or_raise,
)
from src.logging_utils import get_logger
from src.storage.kg_write_budget import DEFAULT_STORES_PER_HOUR, check_store_budget

logger = get_logger(__name__)

_TIMESTAMP_COLUMNS = ("updated_at", "resolved_at")


def _coerce_timestamp(value: Any) -> Any:
    """Accept ISO-format strings for timestamp columns; pass datetimes through.

    asyncpg binds ``timestamp with time zone`` strictly and rejects strings.
    AGE callers serialize timestamps as ISO strings, so the PG backend
    normalizes at the boundary.
    """
    if isinstance(value, str):
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    return value


class KnowledgeGraphPostgres:
    """
    PostgreSQL-backed knowledge graph with full-text search.

    Uses the knowledge.discoveries table with tsvector FTS.
    """

    def __init__(self):
        self._db = None
        self._initialized = False
        self.rate_limit_stores_per_hour = DEFAULT_STORES_PER_HOUR  # Max stores per agent per hour
        self._last_update_error: Optional[str] = None

    def pop_last_update_error(self) -> Optional[str]:
        err = self._last_update_error
        self._last_update_error = None
        return err

    async def _get_db(self):
        """Get or initialize the postgres backend."""
        if self._db is None:
            from src.db import get_db
            self._db = get_db()
            if not hasattr(self._db, '_pool') or self._db._pool is None:
                await self._db.init()
        return self._db

    async def load(self) -> None:
        """Initialize connection (compatibility with other backends)."""
        await self._get_db()
        self._initialized = True
        logger.info("PostgreSQL knowledge graph backend initialized")

    async def add_discovery(
        self, discovery: DiscoveryNode, *, must_be_new: bool = False
    ) -> None:
        """Add a discovery to the knowledge graph.

        ``must_be_new=True`` refuses an id that already exists and raises
        ``DiscoveryIdCollision`` instead of updating the row in place. That
        refusal comes after the budget charge below, so a caller that retries
        under a new id (``_add_new_discovery``, up to three attempts) is
        charged once per attempt. An agent close to its hourly limit can then
        have a recoverable collision come back as a rate-limit refusal. The
        AGE backend charges inside its transaction and does not do this.

        Charges the agent's hourly store budget first. Unlike the AGE backend,
        the write here is not wrapped in a transaction, so a failure between
        the check and ``kg_add_discovery`` leaks one budget unit rather than
        rolling it back. Erring toward over-counting is the safe direction for
        an anti-poisoning limit.
        """
        db = await self._get_db()
        await check_store_budget(
            discovery.agent_id,
            db=db,
            limit=self.rate_limit_stores_per_hour,
        )
        await db.kg_add_discovery(discovery, must_be_new=must_be_new)

    async def query(
        self,
        agent_id: Optional[str] = None,
        tags: Optional[List[str]] = None,
        type: Optional[str] = None,
        severity: Optional[str] = None,
        status: Optional[str] = None,
        limit: int = 50,
        exclude_archived: bool = False,
        exclude_cold: bool = False,
        created_after: Optional[datetime] = None,
        created_before: Optional[datetime] = None,
        raise_on_error: bool = False,
    ) -> List[DiscoveryNode]:
        """Query discoveries with filters, newest first.

        A failed read always raises here; ``raise_on_error`` is accepted so a
        caller can ask both backends for that behaviour (the AGE backend
        returns no rows on a failed unwindowed read unless it is set).
        """
        db = await self._get_db()
        # If exclude_archived and no explicit status filter, filter to non-archived
        effective_status = status
        if exclude_archived and not status:
            effective_status = "!archived"  # Convention: kg_query handles this
        rows = await db.kg_query(
            agent_id=agent_id,
            tags=tags,
            type=type,
            severity=severity,
            status=effective_status if effective_status != "!archived" else status,
            limit=limit,
            exclude_archived=exclude_archived and not status,
            exclude_cold=exclude_cold and not status,
            created_after=created_after,
            created_before=created_before,
        )
        # Post-hoc filter as fallback since kg_query may not support negated status.
        # Cold storage is opt-in (include_cold), mirroring archived exclusion.
        if not status:
            if exclude_archived:
                rows = [r for r in rows if r.get("status") != "archived"]
            if exclude_cold:
                rows = [r for r in rows if r.get("status") != "cold"]
        return [self._dict_to_discovery(r) for r in rows]

    async def full_text_search(
        self, query: str, limit: int = 20, operator: str = "AND",
        tags: Optional[List[str]] = None,
        order_by: str = "rank",
        created_after: Optional[datetime] = None,
        created_before: Optional[datetime] = None,
        filters: Optional[Dict[str, Any]] = None,
        before: Optional[tuple] = None,
    ) -> List[DiscoveryNode]:
        """Full-text search using PostgreSQL tsvector. Defaults to AND (#165).

        Each returned node carries the query's normalized rank as `.relevance`.
        The rank travels SQL → `kg_full_text_search` row dict → here; every
        matched row has one (`ts_rank_cd` is non-NULL for a row that matched
        `@@`), so a missing rank means a layer between the SQL and this read
        started stripping it again — which is exactly how the original #1759
        carry went inert for a day while its mocked tests stayed green, hence
        the warning instead of a silent skip. Attached rather than added to the
        dataclass so the wire shape of `to_dict()` is unchanged; consumers
        already read it defensively (`getattr(disc, 'relevance', 0)`).
        """
        db = await self._get_db()
        rows = await db.kg_full_text_search(
            query, limit, operator=operator, tags=tags, order_by=order_by,
            created_after=created_after, created_before=created_before,
            filters=filters, before=before,
        )
        discoveries = []
        for row in rows:
            node = self._dict_to_discovery(row)
            rank = row.get("rank")
            if isinstance(rank, (int, float)):
                node.relevance = float(rank)
            else:
                logger.warning(
                    "full_text_search row %s has no numeric rank — relevance "
                    "pipeline is being stripped upstream again",
                    row.get("id"),
                )
            discoveries.append(node)
        return discoveries

    async def find_similar(self, discovery: DiscoveryNode, limit: int = 10) -> List[DiscoveryNode]:
        """Find similar discoveries by tag overlap.

        Matches on ``discovery.tags`` rather than looking the row up by id:
        the store path links against a discovery that is not persisted yet,
        so an id lookup finds nothing and linking silently returns [].
        """
        if not discovery.tags:
            return []
        db = await self._get_db()
        rows = await db.kg_find_similar_by_tags(
            discovery.tags,
            exclude_id=discovery.id,
            limit=limit,
        )
        return [self._dict_to_discovery(r) for r in rows]

    async def get_discovery(self, discovery_id: str) -> Optional[DiscoveryNode]:
        """Get a single discovery by ID."""
        db = await self._get_db()
        row = await db.kg_get_discovery(discovery_id)
        if row:
            return self._dict_to_discovery(row)
        return None

    async def get_response_chain(
        self,
        discovery_id: str,
        max_depth: int = 10,
        limit: int = 100,
        offset: int = 0,
        lookahead: bool = False,
    ) -> List[DiscoveryNode]:
        """Traverse replies pointing to ``discovery_id`` via canonical SQL."""
        max_depth = max(1, min(int(max_depth), 32))
        limit = max(1, min(int(limit), 200))
        offset = max(0, min(int(offset), 10_000))
        query_limit = limit + int(bool(lookahead))
        db = await self._get_db()
        root_exists, rows = await db.kg_get_response_chain(
            discovery_id,
            max_depth=max_depth,
            limit=query_limit,
            offset=offset,
        )
        if not root_exists:
            return []
        return [self._dict_to_discovery(r) for r in rows]

    async def update_discovery_status(
        self,
        discovery_id: str,
        status: str,
        resolved_at: Optional[str] = None,
    ) -> bool:
        """Update discovery status."""
        db = await self._get_db()
        return await db.kg_update_status(discovery_id, status, resolved_at)

    async def supersede_discovery(
        self,
        new_id: str,
        old_id: str,
    ) -> Dict[str, Any]:
        """Record that ``new_id`` supersedes ``old_id`` in canonical SQL edges."""
        db = await self._get_db()
        return await db.kg_add_supersedes_edge(new_id=new_id, old_id=old_id)

    async def supersede_discovery_atomic(
        self,
        new_id: str,
        old_id: str,
        status_updates: Dict[str, Any],
        *,
        resolve_updates: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """Atomically record supersession edge and flip ``old_id`` status in SQL."""
        from src.knowledge_notices import proven_recipient

        db = await self._get_db()
        return await db.kg_supersede_with_status(
            new_id=new_id,
            old_id=old_id,
            status_updates=status_updates,
            actor=proven_recipient(),
            resolve_updates=resolve_updates,
        )

    async def get_corrected_by(
        self,
        discovery_ids: List[str],
    ) -> Dict[str, List[str]]:
        """Map each id to the entries stored as a correction of it, newest first."""
        if not discovery_ids:
            return {}
        try:
            db = await self._get_db()
            return await db.kg_get_corrected_by(discovery_ids)
        except Exception as e:
            logger.debug(f"get_corrected_by SQL read failed (non-fatal): {e}")
            return {}

    async def get_superseded_by(
        self,
        discovery_ids: List[str],
    ) -> Dict[str, List[str]]:
        """Map each discovery id to replacement ids that supersede it."""
        if not discovery_ids:
            return {}
        try:
            db = await self._get_db()
            return await db.kg_get_superseded_by(discovery_ids)
        except Exception as e:
            logger.debug(f"get_superseded_by SQL read failed (non-fatal): {e}")
            return {}

    async def update_discovery(self, discovery_id: str, updates: Dict[str, Any]) -> bool:
        """Update discovery fields.

        Supports updating: status, resolved_at, updated_at, tags, severity, type,
        summary, details, closure_class, closure_evidence, and optional atomic
        ``superseded_by`` edge creation. An update that reopens the row (status
        open or disputed) clears the closure pair.
        """
        from src.knowledge_graph import normalize_tags
        db = await self._get_db()
        updates = apply_closure_reopen_rule(updates)
        superseded_by = updates.get("superseded_by")
        superseded_by = str(superseded_by).strip() if superseded_by else None

        # Build dynamic UPDATE query
        set_clauses = []
        params = [discovery_id]
        param_idx = 2

        for key, value in updates.items():
            if key in ("status", "resolved_at", "updated_at", "severity", "type", "summary", "details"):
                set_clauses.append(f"{key} = ${param_idx}")
                if key in _TIMESTAMP_COLUMNS:
                    value = _coerce_timestamp(value)
                params.append(value)
                param_idx += 1
            elif key == "tags":
                # Normalize tags before storage
                tag_list = value if isinstance(value, list) else [value]
                set_clauses.append(f"tags = ${param_idx}")
                params.append(normalize_tags(tag_list))
                param_idx += 1
            elif key == "closure_class":
                set_clauses.append(f"closure_class = ${param_idx}")
                params.append(value)
                param_idx += 1
            elif key == "closure_evidence":
                set_clauses.append(f"closure_evidence = ${param_idx}")
                params.append(closure_evidence_to_json(value))
                param_idx += 1

        self._last_update_error = None
        if not set_clauses and not superseded_by:
            return True  # Nothing to update

        from src.knowledge_notices import proven_recipient, set_notice_actor

        actor = proven_recipient()
        if not actor and not superseded_by:
            query = f"""
                UPDATE knowledge.discoveries
                SET {', '.join(set_clauses)}
                WHERE id = $1
                RETURNING id
            """
            async with db.acquire() as conn:
                result = await conn.fetchval(query, *params)
            return result is not None

        try:
            async with db.acquire() as conn:
                async with conn.transaction():
                    if superseded_by:
                        await acquire_supersedes_advisory_lock(conn)
                    if set_clauses:
                        query = f"""
                            UPDATE knowledge.discoveries
                            SET {', '.join(set_clauses)}
                            WHERE id = $1
                            RETURNING id
                        """
                        if actor:
                            await set_notice_actor(conn, actor)
                        result = await conn.fetchval(query, *params)
                        if result is None:
                            return False
                    if superseded_by:
                        await insert_supersedes_edge_or_raise(
                            db, conn, superseded_by, discovery_id
                        )
        except SupersedesEdgeRejectedError as exc:
            self._last_update_error = str(exc)
            logger.warning(
                "Rejected supersession edge while updating %s: %s",
                discovery_id,
                exc,
            )
            return False
        return True

    async def get_stats(
        self,
        epoch_scope: str = "current",
        including_cold: bool = False,
    ) -> Dict[str, Any]:
        """Get knowledge graph statistics with explicit scope (#165 part 3).

        Args:
            epoch_scope: "current" (default) restricts to the active epoch;
                "all" counts every epoch ever stored. The historical default
                was epoch_current with no flag — list/stats reported very
                different numbers for the same field, so the scope is now
                surfaced in the response.
            including_cold: When False (default), excludes rows in
                status='cold' from totals and per-bucket counts. Cold rows
                live in lifecycle's deep-archive tier; counting them by
                default conflated active and dormant data.
        """
        from config.governance_config import GovernanceConfig
        db = await self._get_db()
        epoch = GovernanceConfig.CURRENT_EPOCH

        clauses: list[str] = []
        params: list[Any] = []
        if epoch_scope == "current":
            params.append(epoch)
            clauses.append(f"epoch = ${len(params)}")
        if not including_cold:
            clauses.append("status != 'cold'")
        where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""

        async with db.acquire() as conn:
            total = await conn.fetchval(
                f"SELECT COUNT(*) FROM knowledge.discoveries{where_sql}", *params)

            by_agent_rows = await conn.fetch(
                f"""
                SELECT agent_id, COUNT(*) as count
                FROM knowledge.discoveries{where_sql}
                GROUP BY agent_id
                ORDER BY count DESC, agent_id ASC
                """,
                *params,
            )

            by_type_rows = await conn.fetch(
                f"""
                SELECT type, COUNT(*) as count
                FROM knowledge.discoveries{where_sql}
                GROUP BY type
                ORDER BY count DESC, type ASC
                """,
                *params,
            )

            by_status_rows = await conn.fetch(
                f"""
                SELECT status, COUNT(*) as count
                FROM knowledge.discoveries{where_sql}
                GROUP BY status
                ORDER BY count DESC, status ASC
                """,
                *params,
            )

            # Provenance-source split (#165 part 4). NULL provenance → "legacy"
            # bucket so callers can tell which rows predate the tagging convention.
            # provenance is stored as JSONB; the extraction operator works on both
            # JSONB and JSON rows.
            prov_rows = await conn.fetch(
                f"""
                SELECT
                    COALESCE(provenance->>'source', '__legacy_or_untagged__') AS source,
                    COUNT(*) AS count
                FROM knowledge.discoveries{where_sql}
                GROUP BY 1
                """,
                *params,
            )

            # Same split per-agent so operators can audit a specific agent's
            # caller-intentional writes apart from automation noise.
            agent_prov_rows = await conn.fetch(
                f"""
                SELECT
                    agent_id,
                    COALESCE(provenance->>'source', '__legacy_or_untagged__') AS source,
                    COUNT(*) AS count
                FROM knowledge.discoveries{where_sql}
                GROUP BY agent_id, source
                """,
                *params,
            )

        by_agent = {row['agent_id']: row['count'] for row in by_agent_rows}
        by_type = {row['type']: row['count'] for row in by_type_rows}
        by_status = {row['status']: row['count'] for row in by_status_rows}
        by_provenance_source = {row['source']: row['count'] for row in prov_rows}
        tag_stats = await db.kg_tag_stats(
            including_cold=including_cold,
            epoch=epoch if epoch_scope == "current" else None,
        )
        explicit_sources = {
            "explicit_store", "explicit_answer", "explicit_leave_note",
            "explicit_promotion",
        }
        by_agent_explicit: Dict[str, int] = {}
        by_agent_implicit: Dict[str, int] = {}
        for row in agent_prov_rows:
            target = (
                by_agent_explicit if row['source'] in explicit_sources
                else by_agent_implicit
            )
            target[row['agent_id']] = target.get(row['agent_id'], 0) + row['count']

        # Embedding coverage (#165 part 5). The active embeddings table is
        # selected by UNITARES_EMBEDDING_MODEL; this counts how many rows in
        # the current scope have a row in that table. Critical diagnostic for
        # finding 1 — operators couldn't tell whether semantic-search
        # coverage was 5% or 95%.
        embedding_coverage: Optional[Dict[str, Any]] = None
        try:
            from src.embeddings import get_active_table_name
            embed_table = get_active_table_name()
            covered_clauses = list(clauses)
            covered_clauses.append(
                f"id IN (SELECT discovery_id FROM {embed_table})"
            )
            covered_where = " WHERE " + " AND ".join(covered_clauses)
            async with db.acquire() as conn:
                with_embeddings = await conn.fetchval(
                    f"SELECT COUNT(*) FROM knowledge.discoveries{covered_where}",
                    *params,
                ) or 0
            total_in_scope = total or 0
            without_embeddings = max(0, total_in_scope - with_embeddings)
            ratio = (
                round(with_embeddings / total_in_scope, 4)
                if total_in_scope else 0.0
            )
            embedding_coverage = {
                "with_embeddings": with_embeddings,
                "without_embeddings": without_embeddings,
                "ratio": ratio,
                "active_table": embed_table,
            }
        except Exception as exc:
            logger.debug(f"embedding coverage probe failed: {exc}")
            embedding_coverage = {"error": str(exc)}

        return {
            "total_discoveries": total or 0,
            "by_agent": by_agent,
            "by_agent_explicit": by_agent_explicit,
            "by_agent_implicit": by_agent_implicit,
            "by_type": by_type,
            "by_status": by_status,
            "by_tag": tag_stats["by_tag"],
            "by_provenance_source": by_provenance_source,
            "embedding_coverage": embedding_coverage,
            "total_agents": len(by_agent),
            "total_tags": tag_stats["total_tags"],
            "total_tag_assignments": tag_stats["total_tag_assignments"],
            "epoch": epoch,
            "scope": {
                "kind": "raw_status_aggregate",
                "epoch_scope": epoch_scope,  # "current" | "all"
                "including_cold": including_cold,
                "note": (
                    "Counts come straight from the discoveries table status "
                    "column — includes 'superseded' rows. by_agent_explicit "
                    "covers rows tagged with provenance.source in "
                    f"{sorted(explicit_sources)}; everything else (including "
                    "untagged legacy rows) lands in by_agent_implicit."
                ),
            },
        }

    async def get_agent_discoveries(
        self, agent_id: str, limit: Optional[int] = None
    ) -> List[DiscoveryNode]:
        """Get all discoveries for a specific agent."""
        return await self.query(agent_id=agent_id, limit=limit or 100)

    def _dict_to_discovery(self, d: Dict[str, Any]) -> DiscoveryNode:
        """Convert database dict to DiscoveryNode."""
        # Handle response_to
        response_to = None
        if d.get('response_to_id') and d.get('response_type'):
            response_to = ResponseTo(
                discovery_id=d['response_to_id'],
                response_type=d['response_type'],
            )

        return DiscoveryNode(
            id=d['id'],
            agent_id=d['agent_id'],
            type=d['type'],
            summary=d['summary'],
            details=d.get('details', ''),
            tags=d.get('tags', []),
            severity=d.get('severity'),
            timestamp=d.get('timestamp', d.get('created_at', '')),
            status=d.get('status', 'open'),
            related_to=d.get('related_to', []),
            response_to=response_to,
            responses_from=d.get('responses_from', []),
            references_files=d.get('references_files', []),
            resolved_at=d.get('resolved_at'),
            updated_at=d.get('updated_at'),
            provenance=d.get('provenance'),
            provenance_chain=d.get('provenance_chain'),
            closure_class=d.get('closure_class'),
            closure_evidence=closure_evidence_from_stored(d.get('closure_evidence')),
        )


def findings_import_sql(findings: list[dict], links: list[dict], *, source: str) -> str:
    """SQL that copies findings kept elsewhere into this store and prints how many were new.

    Each keeps its id, author, dates, status and correction links. One copied
    before takes the newer edits made where it came from, unless it was changed
    here later. For src/local_install.py, which runs it before the server and
    its connection pool exist.
    """

    def storable(value: Any) -> Any:
        """PostgreSQL text cannot hold a NUL. Taken out of the text itself: in the
        JSON, someone's literal backslash-u0000 looks almost the same."""
        if isinstance(value, str):
            return value.replace("\x00", "")
        if isinstance(value, list):
            return [storable(item) for item in value]
        if isinstance(value, dict):
            return {name: storable(item) for name, item in value.items()}
        return value

    def literal(rows: list[dict]) -> str:
        tag = f"$f{secrets.token_hex(8)}$"  # Random, so it cannot occur in the text.
        return f"{tag}{json.dumps(storable(rows), ensure_ascii=False)}{tag}::jsonb"

    return f"""
        BEGIN;
        WITH added AS (
            INSERT INTO knowledge.discoveries (
                id, agent_id, type, summary, details, tags, severity, status, closure_class,
                created_at, updated_at, resolved_at, provenance
            )
            SELECT f.id, f.agent_id, f.type, f.summary, f.details,
                   ARRAY(SELECT jsonb_array_elements_text(f.tags)),
                   f.severity, f.status, f.closure_class, f.created_at, f.updated_at, f.resolved_at,
                   -- The server stamps its own time on every update, so the source's time
                   -- and the time of the copy are kept apart from it.
                   jsonb_build_object(
                       'source', {literal([{"source": source}])} -> 0 ->> 'source',
                       'source_updated_at', to_jsonb(f.updated_at), 'imported_at', to_jsonb(now())
                   )
            FROM jsonb_to_recordset({literal(findings)}) AS f(
                id text, agent_id text, type text, summary text, details text, tags jsonb, severity text,
                status text, closure_class text, created_at timestamptz, updated_at timestamptz,
                resolved_at timestamptz
            )
            ON CONFLICT (id) DO UPDATE SET
                summary = EXCLUDED.summary, details = EXCLUDED.details, tags = EXCLUDED.tags,
                severity = EXCLUDED.severity, status = EXCLUDED.status,
                closure_class = EXCLUDED.closure_class, resolved_at = EXCLUDED.resolved_at,
                provenance = knowledge.discoveries.provenance || EXCLUDED.provenance
            WHERE knowledge.discoveries.provenance ->> 'source' = EXCLUDED.provenance ->> 'source'
              -- Edited at the source since the last copy...
              AND (EXCLUDED.provenance ->> 'source_updated_at')::timestamptz > coalesce(
                  (knowledge.discoveries.provenance ->> 'source_updated_at')::timestamptz,
                  knowledge.discoveries.updated_at)
              -- ...and not here.
              AND knowledge.discoveries.updated_at <= coalesce(
                  (knowledge.discoveries.provenance ->> 'imported_at')::timestamptz,
                  knowledge.discoveries.updated_at)
            RETURNING xmax = 0 AS new
        )
        SELECT count(*) FILTER (WHERE new) FROM added;
        INSERT INTO knowledge.discovery_edges (
            src_id, dst_id, edge_type, response_type, weight, created_by, created_at
        )
        SELECT l.src_id, l.dst_id, 'supersedes', 'supersedes', 1.0, newer.agent_id, l.created_at
        FROM jsonb_to_recordset({literal(links)}) AS l(src_id text, dst_id text, created_at timestamptz)
        JOIN knowledge.discoveries newer ON newer.id = l.src_id
        JOIN knowledge.discoveries older ON older.id = l.dst_id
        ON CONFLICT (src_id, dst_id, edge_type) DO NOTHING;
        COMMIT;
    """
