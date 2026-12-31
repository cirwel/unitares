"""Search, query, stats, and graph-traversal mixin for KnowledgeGraphAGE."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from src.logging_utils import get_logger
from src.knowledge_graph import (
    DiscoveryNode,
    ResponseTo,
    closure_evidence_from_stored,
)
from src.mcp_handlers.knowledge.limits import EMBED_DETAILS_WINDOW
from src.db.age_queries import create_supersedes_edge

logger = get_logger("src.storage.knowledge_graph_age")

_DISCOVERIES_TABLE = "knowledge.discoveries"
# Each Python process owns its own asyncpg pool, so this semaphore is a
# pre-acquisition, process-local ceiling rather than a deployment-wide claim.
# One traversal stays below the documented minimum pool size of two and leaves
# capacity for ordinary requests. Worker count does not multiply expensive AGE
# traversals against one database: the transaction-scoped PostgreSQL advisory
# lock in get_response_chain admits one query across all sharing workers.
_RESPONSE_CHAIN_MAX_CONCURRENT_QUERIES = 1
_response_chain_query_slots = asyncio.BoundedSemaphore(
    _RESPONSE_CHAIN_MAX_CONCURRENT_QUERIES
)
_RESPONSE_CHAIN_ADVISORY_LOCK_KEY = "knowledge-response-chain-query"


async def _try_sql_db_call(
    db: Any,
    method_name: str,
    *args: Any,
    expected_type: type = dict,
    **kwargs: Any,
) -> Any:
    """Invoke a SQL mixin method if implemented on ``db`` (skipping bare mocks)."""
    fn = getattr(db, method_name, None)
    if fn is None or not inspect.iscoroutinefunction(fn):
        return None
    res = await fn(*args, **kwargs)
    return res if isinstance(res, expected_type) else None

_BACKFILL_MISSING_HINT = (
    "semantic search will not find it until it is re-embedded "
    "(python scripts/migration/reembed_corpus.py fills rows with no vector)"
)
_BACKFILL_STALE_HINT = (
    "its previous vector, if any, stays in place "
    "(python scripts/migration/reembed_corpus.py --rebuild rewrites it)"
)


def _discovery_age_days(ts: str, now_utc: datetime) -> float:
    """Age in days of an ISO timestamp, never negative.

    Discovery timestamps come in two shapes: offset-aware (``...Z`` or
    ``+00:00``) and naive local time (``datetime.now().isoformat()``, the
    default this module stamps). An aware stamp is compared in UTC. A naive one
    is compared against naive local time, the clock it was written with.

    The earlier code stripped ``+00:00`` and subtracted from naive local now,
    which shifted every UTC stamp by the host's UTC offset, and raised on any
    other offset so that row silently got no decay.
    """
    created = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    if created.tzinfo is None:
        delta = now_utc.astimezone().replace(tzinfo=None) - created
    else:
        delta = now_utc - created
    return max(0.0, delta.total_seconds() / 86400)


class KnowledgeGraphAGESearchMixin:
    """Search, query, stats, and graph-traversal methods for KnowledgeGraphAGE."""

    async def backfill_missing_age_nodes(
        self, *, dry_run: bool = False, limit: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Repair AGE discovery nodes and TAGGED edges from canonical SQL.

        knowledge.discoveries is the source of truth; the AGE graph is a derived
        index over it. Rows written while UNITARES_KNOWLEDGE_BACKEND was
        'postgres' (or whose node write silently no-opped) have no Discovery
        vertex, so graph traversal — response chains, related-edge expansion,
        tag rollups, hybrid graph search — can't see them. The #949 SQL fallback
        makes those rows retrievable via query()/get()/search(), but only a
        backfill restores graph traversal over them.

        Before any edge MERGE, same-name Tag vertices are consolidated onto the
        lowest AGE vertex id. Tag repair then replaces each drifted discovery's
        edge set, so this is idempotent and safe to re-run.

        Args:
            dry_run: When True, only count what would be created; no writes.
            limit: Cap how many SQL rows to scan (most recent first). None scans
                the whole table.

        Returns:
            Existing node-backfill fields plus exact TAGGED projection drift
            and repair counts.
        """
        db = await self._get_db()
        if not await db.graph_available():
            raise RuntimeError(
                "AGE graph not available; cannot backfill. Check the PostgreSQL "
                "AGE extension and UNITARES_KNOWLEDGE_BACKEND=age."
            )

        age_rows = await db.graph_query("MATCH (d:Discovery) RETURN collect(d.id)", {})
        age_ids = set(age_rows[0]) if age_rows and isinstance(age_rows[0], list) else set()

        duplicate_tag_groups = await self._find_duplicate_age_tag_groups(db)
        duplicate_tag_vertices = sum(
            len(group["ids"]) - 1 for group in duplicate_tag_groups
        )
        duplicate_tag_samples = [
            {
                "name": group["name"],
                "canonical_id": group["ids"][0],
                "duplicate_ids": group["ids"][1:],
            }
            for group in duplicate_tag_groups[:10]
        ]

        from src.knowledge_graph import normalize_tags

        canonical_tags = await db.kg_all_discovery_tags(limit=limit)
        canonical_tags = {
            discovery_id: normalize_tags(tags)
            for discovery_id, tags in canonical_tags.items()
        }
        sql_ids = list(canonical_tags)
        sql_id_set = set(sql_ids)
        missing = [sid for sid in sql_ids if sid not in age_ids]

        tag_rows = await db.graph_query(
            """
            MATCH (d:Discovery)-[:TAGGED]->(t:Tag)
            RETURN collect({discovery_id: d.id, tag: t.name})
            """,
            {},
        )
        raw_tag_pairs = (
            tag_rows[0]
            if tag_rows and isinstance(tag_rows[0], list)
            else []
        )
        expected_assignments = {
            (discovery_id, tag)
            for discovery_id, tags in canonical_tags.items()
            for tag in tags
        }
        present_assignment_rows = [
            (str(row.get("discovery_id")), str(row.get("tag")))
            for row in raw_tag_pairs
            if isinstance(row, dict)
            and row.get("discovery_id") in sql_id_set
            and row.get("tag")
        ]
        present_counts = Counter(present_assignment_rows)
        present_assignments = set(present_counts)
        missing_tag_assignments = expected_assignments - present_assignments
        stale_tag_assignments = present_assignments - expected_assignments
        duplicate_tag_assignments = sum(
            count - 1 for count in present_counts.values() if count > 1
        )
        duplicate_tag_ids = {
            discovery_id
            for (discovery_id, _tag), count in present_counts.items()
            if count > 1
        }
        drifted_tag_ids = {
            discovery_id
            for discovery_id, _tag in (
                missing_tag_assignments | stale_tag_assignments
            )
        } | duplicate_tag_ids

        summary: Dict[str, Any] = {
            "scanned": len(sql_ids),
            "age_present": len(age_ids),
            "missing": len(missing),
            "created": 0,
            "failed": 0,
            "dry_run": dry_run,
            "sample_missing": missing[:10],
            "tag_assignments_expected": len(expected_assignments),
            "tag_assignments_present": len(present_assignment_rows),
            "tag_assignments_missing": len(missing_tag_assignments),
            "tag_assignments_stale": len(stale_tag_assignments),
            "tag_assignments_duplicate": duplicate_tag_assignments,
            "tag_discoveries_drifted": len(drifted_tag_ids),
            "duplicate_tag_groups": len(duplicate_tag_groups),
            "duplicate_tag_vertices": duplicate_tag_vertices,
            "tag_vertices_consolidated": 0,
            "tags_reconciled": 0,
            "tag_repair_failed": 0,
            "orphan_tags_removed": 0,
            "sample_missing_tag_assignments": [
                list(item) for item in sorted(missing_tag_assignments)[:10]
            ],
            "sample_stale_tag_assignments": [
                list(item) for item in sorted(stale_tag_assignments)[:10]
            ],
            "sample_duplicate_tag_assignments": [
                [discovery_id, tag, count]
                for (discovery_id, tag), count in sorted(present_counts.items())
                if count > 1
            ][:10],
            "sample_duplicate_tag_vertices": duplicate_tag_samples,
        }
        if dry_run:
            return summary

        # Fail closed before any node/edge MERGE: MERGE against duplicate
        # same-name Tag vertices can match every copy and recreate duplicate
        # assignments. Consolidation and its postcondition share one AGE
        # transaction, so an incomplete repair rolls back in full.
        if duplicate_tag_groups:
            async with db.transaction() as conn:
                summary["tag_vertices_consolidated"] = (
                    await self._consolidate_duplicate_age_tags(
                        db,
                        conn,
                        duplicate_tag_groups,
                    )
                )

        for disc_id in missing:
            try:
                row = await db.kg_get_discovery(disc_id)
                discovery = self._dict_to_discovery(row)
                if discovery is None:
                    logger.warning(f"backfill: SQL row vanished for {disc_id}, skipping")
                    summary["failed"] += 1
                    continue
                await self._create_age_graph_for_discovery(db, discovery)
                summary["created"] += 1
            except Exception as exc:
                logger.warning(f"backfill: failed to create AGE node for {disc_id}: {exc}")
                summary["failed"] += 1

        # Missing nodes are created from their canonical SQL row above, which
        # already MERGEs their full TAGGED set. Existing nodes need explicit
        # replacement to remove stale edges as well as add missing ones.
        for disc_id in sorted(drifted_tag_ids - set(missing)):
            try:
                async with db.transaction() as conn:
                    await self._sync_age_tag_edges(
                        db,
                        conn,
                        disc_id,
                        canonical_tags[disc_id],
                    )
                summary["tags_reconciled"] += 1
            except Exception as exc:
                logger.warning(
                    "backfill: failed to reconcile TAGGED edges for %s: %s",
                    disc_id,
                    exc,
                )
                summary["tag_repair_failed"] += 1

        if stale_tag_assignments:
            try:
                async with db.transaction() as conn:
                    summary["orphan_tags_removed"] = (
                        await self._delete_orphan_age_tags(db, conn)
                    )
            except Exception as exc:
                logger.warning("backfill: failed to prune orphan Tag nodes: %s", exc)
                summary["tag_repair_failed"] += 1

        logger.info(
            "AGE projection backfill complete: nodes created=%d failed=%d; "
            "Tag vertices consolidated=%d; "
            "tag discoveries reconciled=%d failed=%d",
            summary["created"],
            summary["failed"],
            summary["tag_vertices_consolidated"],
            summary["tags_reconciled"],
            summary["tag_repair_failed"],
        )
        return summary


    async def _ensure_supersedes_synced(self, db: Any) -> None:
        """Retry startup SUPERSEDES reconciliation if load() saw AGE unavailable."""
        if not (getattr(self, "_load_sync_pending", False) and not getattr(self, "_supersedes_synced", True)):
            return
        sync_fn = getattr(self, "_sync_supersedes_from_age", None)
        if not inspect.iscoroutinefunction(sync_fn):
            return
        try:
            if await db.graph_available():
                await sync_fn()
        except Exception:
            pass

    async def get_discovery(self, discovery_id: str) -> Optional[DiscoveryNode]:
        """Get a discovery by ID."""
        db = await self._get_db()
        await self._ensure_supersedes_synced(db)

        is_stale = discovery_id in getattr(self, "_stale_age_nodes", ())
        if not is_stale:
            is_stale = bool(
                await _try_sql_db_call(
                    db, "kg_is_age_mirror_pending", discovery_id, expected_type=bool
                )
            )
        if is_stale:
            sql_row = await self._repair_stale_age_node_and_fetch(db, discovery_id)
            if not sql_row:
                return None
            doc = self._dict_to_discovery(sql_row)
            if doc is not None:
                await self._overlay_age_metadata(db, [doc])
            return doc

        cypher = """
            MATCH (d:Discovery {id: ${discovery_id}})
            RETURN d
        """

        results = await db.graph_query(cypher, {"discovery_id": discovery_id})

        if not results:
            # No AGE node — fall back to the SQL source-of-truth so SQL-only
            # orphans (written while backend was postgres) are still readable.
            row = await db.kg_get_discovery(discovery_id)
            return self._dict_to_discovery(row)

        # Parse result (AGE returns agtype, need to convert)
        # graph_query returns parsed agtype directly
        result = results[0]
        if isinstance(result, dict) and "d" in result:
            node_data = self._parse_agtype_node(result["d"])
        else:
            node_data = self._parse_agtype_node(result)
        node = self._node_to_discovery(node_data)
        if node is not None:
            await self._populate_responses_from(db, [node])
        return node

    async def _populate_responses_from(
        self,
        db: Any,
        discoveries: List[DiscoveryNode],
    ) -> None:
        """Hydrate ``responses_from`` backlinks on AGE-fetched discoveries from SQL."""
        ids = [d.id for d in discoveries if d and d.id]
        if not ids:
            return
        try:
            backlinks = await _try_sql_db_call(
                db, "kg_get_backlinks_by_ids", ids, expected_type=dict
            )
        except Exception as e:
            logger.debug(f"_populate_responses_from failed (non-fatal): {e}")
            return
        if not backlinks:
            return
        for d in discoveries:
            if d and d.id in backlinks:
                d.responses_from = list(backlinks[d.id])


    async def get_response_chain(
        self,
        discovery_id: str,
        max_depth: int = 10,
        limit: int = 100,
        offset: int = 0,
        lookahead: bool = False,
    ) -> List[DiscoveryNode]:
        """
        Get a response chain for a discovery using AGE graph traversal.

        Uses AGE graph traversal where `RESPONDS_TO` edges represent
        replies pointing to their parent.

        Returns:
            Discoveries ordered by depth (root first, then replies).
        """
        # Defense in depth: callers outside the MCP schema must not be able to
        # turn a response-chain read into an unbounded graph walk or result set.
        max_depth = max(1, min(int(max_depth), 32))
        limit = max(1, min(int(limit), 200))
        offset = max(0, min(int(offset), 10_000))
        query_limit = limit + int(bool(lookahead))

        db = await self._get_db()
        if not await db.graph_available():
            if hasattr(db, "kg_get_response_chain"):
                sql_chain = await db.kg_get_response_chain(
                    discovery_id,
                    max_depth=max_depth,
                    limit=query_limit,
                    offset=offset,
                )
                if (
                    isinstance(sql_chain, tuple)
                    and len(sql_chain) == 2
                    and isinstance(sql_chain[0], bool)
                    and isinstance(sql_chain[1], list)
                ):
                    root_exists, sql_rows = sql_chain
                    if root_exists:
                        return [self._dict_to_discovery(r) for r in sql_rows]
                    return []
            # Fallback to single-node chain for mocked backends without SQL chain
            if offset:
                return []
            root = await self.get_discovery(discovery_id)
            return [root] if root else []

        # Traverse from any node d to the root (discovery_id) via RESPONDS_TO edges.
        # Include depth 0 so the root itself is present in the chain.
        # Project a single map literal (not a bare multi-column `RETURN d, depth`):
        # graph_query declares one `result agtype` output column, so a map keeps
        # node + depth in one column. AGE groups and orders the page; the
        # defensive Python pass below tolerates malformed or duplicate rows.
        cypher = f"""
            MATCH (root:Discovery {{id: ${{discovery_id}}}})
            MATCH p = (d:Discovery)-[:RESPONDS_TO*0..{max_depth}]->(root:Discovery)
            WITH d, min(length(p)) AS depth
            ORDER BY depth ASC, d.id ASC
            SKIP ${{offset}}
            LIMIT ${{limit}}
            RETURN {{node: d, depth: depth}}
        """
        params = {
            "discovery_id": discovery_id,
            "offset": offset,
            "limit": query_limit,
        }
        # Fail fast before pool acquisition. The middleware meters public
        # calls; this gate also protects direct callers in this process.
        if _response_chain_query_slots.locked():
            raise RuntimeError(
                "Response-chain query concurrency limit reached; retry later"
            )
        await _response_chain_query_slots.acquire()
        try:
            async with db.acquire() as conn:
                async with conn.transaction():
                    deployment_slot = await conn.fetchval(
                        "SELECT pg_try_advisory_xact_lock(hashtextextended($1, 0))",
                        _RESPONSE_CHAIN_ADVISORY_LOCK_KEY,
                    )
                    if deployment_slot is False:
                        raise RuntimeError(
                            "Response-chain deployment concurrency limit reached; "
                            "retry later"
                        )
                    await conn.execute("SET LOCAL statement_timeout = '2000ms'")
                    # Canonical SQL recursive traversal runs in ~2ms via
                    # response_to_id, avoiding Apache AGE 1.7 variable-length
                    # path timeouts (>2000ms on multi-thousand-vertex graphs).
                    # Fall through to AGE Cypher only when SQL lacks the root
                    # (AGE-only orphan vertex) or db is a mocked AGE test double.
                    if hasattr(db, "kg_get_response_chain"):
                        sql_chain = await db.kg_get_response_chain(
                            discovery_id,
                            max_depth=max_depth,
                            limit=query_limit,
                            offset=offset,
                            conn=conn,
                        )
                        if (
                            isinstance(sql_chain, tuple)
                            and len(sql_chain) == 2
                            and isinstance(sql_chain[0], bool)
                            and isinstance(sql_chain[1], list)
                        ):
                            root_exists, sql_rows = sql_chain
                            if root_exists:
                                return [self._dict_to_discovery(r) for r in sql_rows]
                            age_root = await db.graph_query(
                                "MATCH (root:Discovery {id: ${discovery_id}}) RETURN root.id",
                                {"discovery_id": discovery_id},
                                conn=conn,
                            )
                            if not age_root:
                                return []
                    rows = await db.graph_query(cypher, params, conn=conn)
        finally:
            _response_chain_query_slots.release()

        # Deduplicate by id using smallest depth
        best: Dict[str, tuple[int, DiscoveryNode]] = {}
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            node_data = self._parse_agtype_node(row.get("node", row))
            depth = int(row.get("depth", 0) or 0)
            d = self._node_to_discovery(node_data)
            if not d or not d.id:
                continue
            prev = best.get(d.id)
            if prev is None or depth < prev[0]:
                best[d.id] = (depth, d)

        ordered = sorted(best.values(), key=lambda x: x[0])
        return [d for _depth, d in ordered]


    async def query(
        self,
        agent_id: Optional[str] = None,
        type: Optional[str] = None,
        status: Optional[str] = None,
        severity: Optional[str] = None,
        tags: Optional[List[str]] = None,
        limit: int = 100,
        exclude_archived: bool = False,
        exclude_cold: bool = False,
        created_after: Optional[datetime] = None,
        created_before: Optional[datetime] = None,
        raise_on_error: bool = False,
    ) -> List[DiscoveryNode]:
        """
        Query discoveries with filters, newest first.

        Args:
            agent_id: Filter by agent
            type: Filter by discovery type
            status: Filter by status
            severity: Filter by severity
            tags: Filter by tags (any match)
            limit: Maximum results
            exclude_archived: Drop archived rows when no explicit status filter
            exclude_cold: Drop cold-storage rows when no explicit status filter
            created_after / created_before: exclusive bounds on created_at
            raise_on_error: re-raise a failed SQL read instead of returning no
                rows, for a caller that must not read a failure as "none" (the
                postgres backend always raises)
        """
        db = await self._get_db()
        await self._ensure_supersedes_synced(db)

        # Tags live canonically on knowledge.discoveries. TAGGED relationships
        # are a repairable graph projection and must not decide user-visible
        # inclusion while they may lag an update or backfill. A date window
        # reads SQL too: the vertex's `timestamp` is a string property, and
        # comparing it in Cypher would be a lexical compare across whatever
        # offsets the writers used.
        sql_filter = bool(tags or created_after or created_before)
        has_pending = False
        if not sql_filter:
            has_pending = bool(getattr(self, "_stale_age_nodes", None))
            if not has_pending:
                has_pending = bool(
                    await _try_sql_db_call(db, "kg_has_any_pending_age_mirror", expected_type=bool)
                )
        if sql_filter or has_pending:
            return await self._query_sql_fallback(
                db,
                agent_id=agent_id,
                type=type,
                status=status,
                severity=severity,
                tags=tags,
                limit=limit,
                exclude_archived=exclude_archived,
                exclude_cold=exclude_cold,
                created_after=created_after,
                created_before=created_before,
                # An empty windowed read answers "nothing was created in this
                # window", which is how a timed-out write's recovery settles
                # that it saved nothing (error_helpers). A failed read must
                # not give that answer; the postgres backend raises here too.
                raise_on_error=raise_on_error or bool(created_after or created_before),
                overlay_age_metadata=has_pending,
            )

        # Check if graph is available
        graph_ok = await db.graph_available()
        if not graph_ok:
            # AGE unavailable — read the SQL source-of-truth instead of
            # returning an empty list. knowledge.discoveries is canonical; the
            # AGE graph is a derived index over it. get_discovery() and
            # full_text_search() already fall back this way.
            logger.warning("AGE graph not available for query; using SQL source-of-truth")
            return await self._query_sql_fallback(
                db,
                agent_id=agent_id,
                type=type,
                status=status,
                severity=severity,
                tags=tags,
                limit=limit,
                exclude_archived=exclude_archived,
                exclude_cold=exclude_cold,
                raise_on_error=raise_on_error,
            )

        # Build query
        conditions = []
        params = {}
        
        if agent_id:
            conditions.append("d.agent_id = ${agent_id}")
            params["agent_id"] = agent_id
        
        if type:
            conditions.append("d.type = ${type}")
            params["type"] = type
        
        if status:
            conditions.append("d.status = ${status}")
            params["status"] = status

        if severity:
            conditions.append("d.severity = ${severity}")
            params["severity"] = severity

        # Exclude archived at the Cypher level so LIMIT applies to non-archived rows.
        # Without this, LIMIT N grabs the N most recent rows (mostly archived noise),
        # then post-hoc filtering removes them, returning far fewer than N results.
        if exclude_archived and not status:
            # Use IS NULL OR to include entries with missing status (AGE NULL semantics:
            # NULL <> 'archived' evaluates to NULL, not TRUE, so those rows get filtered out)
            conditions.append("(d.status IS NULL OR d.status <> 'archived')")

        # Cold storage is opt-in (include_cold). Same NULL-safe pattern as archived.
        if exclude_cold and not status:
            conditions.append("(d.status IS NULL OR d.status <> 'cold')")

        where_clause = " AND ".join(conditions) if conditions else ""
        
        cypher = f"""
            MATCH (d:Discovery)
            {"WHERE " + where_clause if where_clause else ""}
            RETURN d
            ORDER BY d.timestamp DESC
            LIMIT ${{limit}}
        """
        
        params["limit"] = limit
        
        logger.debug(f"AGE query: {cypher[:200]}... params: {list(params.keys())}")
        results = await db.graph_query(cypher, params)
        logger.debug(f"AGE query returned {len(results)} results")

        discoveries = []
        seen_ids = set()
        for result in results:
            # graph_query returns parsed agtype directly, not {"d": node}
            # Handle both dict with "d" key and direct node data
            if isinstance(result, dict) and "d" in result:
                node_data = self._parse_agtype_node(result["d"])
            elif isinstance(result, dict) and "error" in result:
                logger.warning(f"AGE query error: {result.get('error')}")
                continue
            else:
                node_data = self._parse_agtype_node(result)
            discovery = self._node_to_discovery(node_data)
            if discovery and discovery.id not in seen_ids:
                seen_ids.add(discovery.id)
                discoveries.append(discovery)

        if discoveries:
            await self._populate_responses_from(db, discoveries)
            return discoveries

        # AGE returned nothing. Before reporting an empty result, consult the
        # SQL source-of-truth: knowledge.discoveries may hold rows with no AGE
        # vertex — orphans written while the backend was 'postgres', or whose
        # AGE node creation silently no-opped. Without this, list/search look
        # write-only even though get_discovery() retrieves the same rows fine.
        return await self._query_sql_fallback(
            db,
            agent_id=agent_id,
            type=type,
            status=status,
            severity=severity,
            tags=tags,
            limit=limit,
            exclude_archived=exclude_archived,
            exclude_cold=exclude_cold,
            raise_on_error=raise_on_error,
        )


    async def _query_sql_fallback(
        self,
        db,
        *,
        agent_id: Optional[str] = None,
        type: Optional[str] = None,
        status: Optional[str] = None,
        severity: Optional[str] = None,
        tags: Optional[List[str]] = None,
        limit: int = 100,
        exclude_archived: bool = False,
        exclude_cold: bool = False,
        created_after: Optional[datetime] = None,
        created_before: Optional[datetime] = None,
        raise_on_error: bool = False,
        overlay_age_metadata: bool = False,
    ) -> List[DiscoveryNode]:
        """Read discoveries straight from knowledge.discoveries (source of truth).

        The AGE graph is a derived index over the relational table. When it is
        unavailable, or holds no vertex for rows that exist in SQL, the cypher
        read returns nothing while the data is plainly present (get_discovery()
        still finds it). This mirrors the SQL fallback those read paths already
        use so query()/search stop looking write-only.

        A failed read is logged and returns no rows, unless ``raise_on_error``,
        which re-raises it for a caller that must not read a failure as "none".
        """
        # The date bounds ride only when set, so an unwindowed read makes the
        # same call it always did.
        window = {
            key: value
            for key, value in (
                ("created_after", created_after),
                ("created_before", created_before),
            )
            if value is not None
        }
        try:
            rows = await db.kg_query(
                agent_id=agent_id,
                tags=tags,
                type=type,
                severity=severity,
                status=status,
                limit=limit,
                exclude_archived=exclude_archived and not status,
                exclude_cold=exclude_cold and not status,
                **window,
            )
        except Exception as exc:
            logger.warning(f"SQL fallback query failed: {exc}")
            if raise_on_error:
                raise
            return []

        discoveries: List[DiscoveryNode] = []
        for row in rows:
            # exclude_archived is not expressible in kg_query's equality filter
            # (it means "any status except archived"); apply it post-hoc, the
            # same way the postgres storage backend does.
            if exclude_archived and not status and row.get("status") == "archived":
                continue
            if exclude_cold and not status and row.get("status") == "cold":
                continue
            disc = self._dict_to_discovery(row)
            if disc:
                discoveries.append(disc)
        if overlay_age_metadata and discoveries:
            await self._overlay_age_metadata(db, discoveries)
        return discoveries


    async def get_agent_discoveries(
        self,
        agent_id: str,
        limit: Optional[int] = None,
    ) -> List[DiscoveryNode]:
        """Get all discoveries for an agent."""
        return await self.query(
            agent_id=agent_id,
            limit=limit or 100,
        )


    def _parse_agtype_node(self, agtype_value: Any) -> Dict[str, Any]:
        """
        Parse AGE agtype node to dictionary.

        AGE returns vertices as {id: internal_id, label: "...", properties: {...}}
        We extract the properties dict which contains our actual data.
        """
        if agtype_value is None:
            return {}

        parsed = None

        # If it's already a dict, use it directly
        if isinstance(agtype_value, dict):
            parsed = agtype_value

        # If it's a string (JSON), parse it
        elif isinstance(agtype_value, str):
            try:
                parsed = json.loads(agtype_value)
            except Exception:
                return {}

        if parsed is None:
            return {}

        # AGE vertex structure: {id: ..., label: ..., properties: {...}}
        # Extract properties if this is a vertex
        if "properties" in parsed and isinstance(parsed["properties"], dict):
            return parsed["properties"]

        return parsed


    def _dict_to_discovery(self, d: Optional[Dict[str, Any]]) -> Optional[DiscoveryNode]:
        """Convert a knowledge.discoveries SQL row to DiscoveryNode."""
        if not d:
            return None
        response_to = None
        if d.get("response_to_id") and d.get("response_type"):
            response_to = ResponseTo(
                discovery_id=d["response_to_id"],
                response_type=d["response_type"],
            )
        return DiscoveryNode(
            id=d["id"],
            agent_id=d["agent_id"],
            type=d["type"],
            summary=d["summary"],
            details=d.get("details", ""),
            tags=d.get("tags", []),
            severity=d.get("severity"),
            timestamp=d.get("timestamp", d.get("created_at", "")),
            status=d.get("status", "open"),
            related_to=d.get("related_to", []),
            response_to=response_to,
            responses_from=d.get("responses_from", []),
            references_files=d.get("references_files", []),
            resolved_at=d.get("resolved_at"),
            updated_at=d.get("updated_at"),
            archived_at=d.get("archived_at"),
            archive_reason=d.get("archive_reason"),
            confidence=d.get("confidence"),
            provenance=d.get("provenance"),
            provenance_chain=d.get("provenance_chain"),
            closure_class=d.get("closure_class"),
            closure_evidence=closure_evidence_from_stored(d.get("closure_evidence")),
        )


    def _node_to_discovery(self, node_data: Dict[str, Any]) -> Optional[DiscoveryNode]:
        """Convert AGE node data to DiscoveryNode."""
        if not node_data or "id" not in node_data:
            return None
        
        # Extract metadata if present
        metadata = node_data.get("metadata", {})
        if isinstance(metadata, str):
            try:
                metadata = json.loads(metadata)
            except Exception:
                metadata = {}
        
        # Parse response_to if present
        response_to = None
        if "response_to" in metadata:
            resp_data = metadata["response_to"]
            if isinstance(resp_data, dict):
                response_to = ResponseTo(
                    discovery_id=resp_data.get("discovery_id", ""),
                    response_type=resp_data.get("response_type", "extend"),
                )

        # Parse tags (may be stored as JSON string in AGE)
        tags = node_data.get("tags", [])
        if isinstance(tags, str):
            try:
                tags = json.loads(tags)
            except Exception:
                tags = []

        return DiscoveryNode(
            id=node_data.get("id", ""),
            agent_id=node_data.get("agent_id", ""),
            type=node_data.get("type", "insight"),
            summary=node_data.get("summary", ""),
            details=node_data.get("details", ""),
            tags=tags,
            severity=node_data.get("severity"),
            timestamp=node_data.get("timestamp", datetime.now().isoformat()),
            status=node_data.get("status", "open"),
            related_to=metadata.get("related_to", []),
            response_to=response_to,
            references_files=metadata.get("references_files", []),
            resolved_at=node_data.get("resolved_at"),
            updated_at=node_data.get("updated_at"),
            archived_at=node_data.get("archived_at"),
            archive_reason=node_data.get("archive_reason"),
            confidence=metadata.get("confidence"),
            provenance=metadata.get("provenance"),
            provenance_chain=metadata.get("provenance_chain"),
            closure_class=node_data.get("closure_class"),
            closure_evidence=closure_evidence_from_stored(
                node_data.get("closure_evidence")
            ),
        )


    async def get_stats(
        self,
        epoch_scope: str = "current",
        including_cold: bool = False,
    ) -> Dict[str, Any]:
        """Get graph statistics.

        Note: AGE doesn't support GROUP BY or multi-column returns well,
        so discovery buckets use single-column collect() queries and aggregate
        in Python. Tag aggregates come from canonical PostgreSQL rows because
        AGE Tag/TAGGED projections can lag until a graph backfill runs.

        AGE vertices have no epoch property — epoch_scope is accepted for
        signature parity with the postgres backend but always behaves as
        'all'. including_cold=False filters cold rows from the by_status
        aggregation in Python after the collect() returns.
        """
        from collections import Counter

        db = await self._get_db()
        # AGE's epoch is intentionally unscoped — declare that in the response
        # so callers comparing across backends know which is which.
        effective_epoch_scope = "all"
        
        # Total discoveries
        cypher = "MATCH (d:Discovery) RETURN count(d)"
        total = await db.graph_query(cypher, {})
        total_count = int(total[0]) if total and isinstance(total[0], (int, float)) else 0

        if total_count == 0:
            # AGE holds no Discovery vertices. Before reporting an empty graph,
            # consult the SQL source-of-truth: knowledge.discoveries may hold
            # rows whose AGE node was never created (postgres-era orphans, or a
            # silently no-opped node write). get_discovery()/full_text_search()
            # already read SQL for this reason; without the same fallback here,
            # list/stats report 0 while the rows are plainly retrievable.
            sql_stats = await self._stats_sql_fallback(db, including_cold=including_cold)
            if (
                isinstance(sql_stats, dict)
                and isinstance(sql_stats.get("total_discoveries"), int)
                and sql_stats["total_discoveries"] > 0
            ):
                sql_stats["scope"] = {
                    "kind": "raw_status_aggregate",
                    "epoch_scope": effective_epoch_scope,  # AGE: always "all"
                    "including_cold": including_cold,
                    "note": (
                        "AGE graph held no Discovery vertices; counts read from "
                        "the SQL source-of-truth (knowledge.discoveries). These "
                        "rows exist but have no AGE node — run a graph backfill "
                        "to restore cypher traversal over them."
                    ),
                }
                return sql_stats

        cold_filter = (
            ""
            if including_cold
            else " WHERE coalesce(d.status, '') <> 'cold'"
        )

        # Collect agent_ids (single column - AGE handles this fine)
        cypher = f"MATCH (d:Discovery){cold_filter} RETURN collect(d.agent_id)"
        result = await db.graph_query(cypher, {})
        agents = result[0] if result and isinstance(result[0], list) else []
        by_agent = dict(
            sorted(
                Counter(a for a in agents if a).items(),
                key=lambda kv: (-kv[1], str(kv[0])),
            )
        )
        
        # Collect types
        cypher = f"MATCH (d:Discovery){cold_filter} RETURN collect(d.type)"
        result = await db.graph_query(cypher, {})
        types = result[0] if result and isinstance(result[0], list) else []
        by_type = dict(
            sorted(
                Counter(t for t in types if t).items(),
                key=lambda kv: (-kv[1], str(kv[0])),
            )
        )
        
        # Collect statuses
        cypher = "MATCH (d:Discovery) RETURN collect(d.status)"
        result = await db.graph_query(cypher, {})
        statuses = result[0] if result and isinstance(result[0], list) else []
        cold_count = sum(1 for s in statuses if s == "cold")
        if not including_cold:
            statuses = [s for s in statuses if s != "cold"]
            # Keep total_discoveries consistent with by_status — subtracting
            # cold here means a list response with including_cold=False reports
            # exactly the rows it bucketed.
            total_count = max(0, total_count - cold_count)
        # Bucket status-less rows under a None key rather than dropping them.
        # A Discovery vertex created without a status property returns null for
        # d.status; the old `Counter(s for s in statuses if s)` filtered those
        # (and empty strings) out, so sum(by_status.values()) < total_discoveries
        # by the count of status-less rows while total_discoveries still counted
        # them — an unreconcilable gap (dogfood 2026-06-18: 1066 total vs 1003
        # bucketed = 63 status-less discoveries). Folding them into a None key
        # restores the invariant sum(by_status.values()) == total_discoveries
        # (at including_cold=True) and matches the postgres backend, whose
        # GROUP BY status yields a NULL group for the same rows.
        by_status = dict(Counter(s if s else None for s in statuses))
        
        # Count edges
        cypher = "MATCH ()-[r]->() RETURN count(r)"
        edges_result = await db.graph_query(cypher, {})
        total_edges = int(edges_result[0]) if edges_result and isinstance(edges_result[0], (int, float)) else 0

        # Tags are stored canonically on the SQL discovery row. AGE's Tag and
        # TAGGED projection can be missing otherwise-retrievable rows, so it is
        # not an authoritative counting source. The helper orders by frequency
        # before building the dict, preserving the most-used tags when response
        # serialization caps large dictionaries.
        tag_stats = await db.kg_tag_stats(
            including_cold=including_cold,
            epoch=None,
        )

        return {
            "total_discoveries": total_count,
            "by_agent": by_agent,
            "by_type": by_type,
            "by_status": by_status,
            "by_tag": tag_stats["by_tag"],
            "total_edges": total_edges,
            "total_agents": len(by_agent),
            "total_tags": tag_stats["total_tags"],
            "total_tag_assignments": tag_stats["total_tag_assignments"],
            "scope": {
                "kind": "raw_status_aggregate",
                "epoch_scope": effective_epoch_scope,  # AGE: always "all"
                "including_cold": including_cold,
                "note": (
                    "AGE backend has no epoch property — discovery and edge "
                    "counts span all epochs. Tag aggregates use the SQL "
                    "source-of-truth with the same all-epoch scope because "
                    "the AGE projection may lag. Compare with knowledge "
                    "action=stats which uses lifecycle buckets."
                ),
            },
        }


    async def _stats_sql_fallback(
        self, db, *, including_cold: bool = False
    ) -> Optional[Dict[str, Any]]:
        """Discovery-level aggregates straight from knowledge.discoveries.

        Used by get_stats() when the AGE graph holds no Discovery vertices but
        the relational source-of-truth does. Routed through the kg_stats mixin
        method so it runs on the same connection path as the get_discovery()
        fallback. Returns None when the counts cannot be read; the caller then
        falls through to the (empty) AGE-derived response.
        """
        try:
            return await db.kg_stats(including_cold=including_cold)
        except Exception as exc:
            logger.warning(f"SQL stats fallback failed: {exc}")
            return None


    async def find_similar(
        self,
        discovery: DiscoveryNode,
        limit: int = 5,
    ) -> List[DiscoveryNode]:
        """
        Find similar discoveries by tag overlap.

        Args:
            discovery: Discovery to find similar ones for
            limit: Maximum number of results

        Returns:
            List of similar DiscoveryNodes
        """
        if not discovery.tags:
            return []

        db = await self._get_db()
        rows = await db.kg_find_similar_by_tags(
            discovery.tags,
            exclude_id=discovery.id,
            limit=limit,
        )
        return [
            parsed
            for row in rows
            if (parsed := self._dict_to_discovery(row)) is not None
        ]


    async def find_similar_by_tags(
        self,
        tags: List[str],
        exclude_id: Optional[str] = None,
        limit: int = 5,
    ) -> List[DiscoveryNode]:
        """
        Find discoveries with overlapping tags.

        Args:
            tags: List of tags to match
            exclude_id: Discovery ID to exclude from results
            limit: Maximum number of results

        Returns:
            List of similar DiscoveryNodes
        """
        if not tags:
            return []

        db = await self._get_db()
        rows = await db.kg_find_similar_by_tags(
            tags,
            exclude_id=exclude_id,
            limit=limit,
        )
        return [
            parsed
            for row in rows
            if (parsed := self._dict_to_discovery(row)) is not None
        ]


    _PGVECTOR_NEGATIVE_CACHE_TTL_SECONDS = 30.0

    async def _pgvector_available(self) -> bool:
        """Check if pgvector extension and the active embeddings table exist.

        Caches ``True`` permanently; caches ``False`` only for a short monotonic
        TTL so enabling ``vector`` or applying ``embeddings_schema.sql`` after
        server boot self-recovers without a process restart.
        """
        import time

        if getattr(self, "_pgvector_available_cached", None) is True:
            return True
        if time.monotonic() < getattr(self, "_pgvector_unavailable_until", 0.0):
            return False

        db = await self._get_db()
        if not hasattr(db, '_pool') or db._pool is None:
            return False

        try:
            from src.embeddings import get_active_table_name
            # Table name is schema-qualified (e.g. "core.discovery_embeddings_bge_m3");
            # split for information_schema lookup.
            qualified = get_active_table_name()
            schema, _, table = qualified.partition(".")
            async with db.acquire() as conn:
                ext_exists = await conn.fetchval(
                    "SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'vector')"
                )
                if not ext_exists:
                    self._pgvector_available_cached = False
                    self._pgvector_unavailable_until = (
                        time.monotonic() + self._PGVECTOR_NEGATIVE_CACHE_TTL_SECONDS
                    )
                    return False

                table_exists = bool(
                    await conn.fetchval(
                        """
                        SELECT EXISTS (
                            SELECT 1 FROM information_schema.tables
                            WHERE table_schema = $1 AND table_name = $2
                        )
                        """,
                        schema, table,
                    )
                )
                if table_exists:
                    self._pgvector_available_cached = True
                    self._pgvector_unavailable_until = 0.0
                else:
                    self._pgvector_available_cached = False
                    self._pgvector_unavailable_until = (
                        time.monotonic() + self._PGVECTOR_NEGATIVE_CACHE_TTL_SECONDS
                    )
                return table_exists
        except Exception as e:
            logger.debug(f"pgvector check failed: {e}")
            return False


    async def _pgvector_search(
        self,
        query_embedding: List[float],
        limit: int,
        min_similarity: float,
        agent_id: Optional[str] = None,
        tags: Optional[List[str]] = None,
        created_after: Optional[datetime] = None,
        created_before: Optional[datetime] = None,
        filters: Optional[Dict[str, Any]] = None,
    ) -> List[tuple[str, float]]:
        """
        Search using pgvector's HNSW index.

        Returns list of (discovery_id, similarity_score) tuples.
        """
        from src.embeddings import get_active_table_name
        db = await self._get_db()
        table = get_active_table_name()

        # Convert list to pgvector string format: '[0.1, 0.2, ...]'
        embedding_str = '[' + ','.join(str(x) for x in query_embedding) + ']'

        params: List[Any] = [embedding_str, min_similarity]
        # Row predicates ride a join inside the ranked query: filtering the
        # top-N afterwards drops every qualifying row that ranked below N, and
        # archived/cold rows (over half the corpus) otherwise crowd active rows
        # out of the first-stage pool. Positive predicates use INNER JOIN;
        # exclusion-only visibility filters (exclude_archived/exclude_cold) use
        # LEFT JOIN so rare AGE-only embeddings without a SQL row still reach
        # the AGE hydration fallback (NULL IS DISTINCT FROM 'archived'/'cold').
        inner_conditions = []
        if tags:
            from src.knowledge_graph import normalize_tags
            params.append(normalize_tags(tags))
            inner_conditions.append(f"d.tags && ${len(params)}")
        if created_after:
            params.append(created_after)
            inner_conditions.append(f"d.created_at > ${len(params)}")
        if created_before:
            params.append(created_before)
            inner_conditions.append(f"d.created_at < ${len(params)}")
        effective_filters = filters or {}
        effective_agent_id = effective_filters.get("agent_id") or agent_id
        if effective_agent_id:
            params.append(effective_agent_id)
            inner_conditions.append(f"d.agent_id = ${len(params)}")
        for column in ("type", "severity", "status"):
            value = effective_filters.get(column)
            if value:
                params.append(value)
                inner_conditions.append(f"d.{column} = ${len(params)}")
        exclusion_conditions = []
        if not effective_filters.get("status"):
            if effective_filters.get("exclude_archived"):
                exclusion_conditions.append("d.status IS DISTINCT FROM 'archived'")
            if effective_filters.get("exclude_cold"):
                exclusion_conditions.append("d.status IS DISTINCT FROM 'cold'")
        has_filter_join = bool(inner_conditions or exclusion_conditions)
        extra_where = ""
        if inner_conditions:
            all_join = inner_conditions + exclusion_conditions
            tag_join = (
                f"JOIN {_DISCOVERIES_TABLE} d ON d.id = de.discovery_id AND "
                + " AND ".join(all_join)
            )
        elif exclusion_conditions:
            tag_join = f"LEFT JOIN {_DISCOVERIES_TABLE} d ON d.id = de.discovery_id"
            extra_where = "\n              AND " + " AND ".join(exclusion_conditions)
        else:
            tag_join = ""
        params.append(limit)
        sql = f"""
            SELECT de.discovery_id, (1 - (de.embedding <=> $1::vector)) AS similarity
            FROM {table} de
            {tag_join}
            WHERE de.embedding IS NOT NULL
              AND (1 - (de.embedding <=> $1::vector)) >= $2{extra_where}
            ORDER BY de.embedding <=> $1::vector
            LIMIT ${len(params)}
        """

        async with db.acquire() as conn:
            if has_filter_join:
                # A filtered HNSW scan otherwise stops after ef_search (40)
                # candidates, so a sparse tag, status filter, or narrow date
                # window returns fewer rows than exist.
                async with conn.transaction():
                    await conn.execute("SET LOCAL hnsw.iterative_scan = relaxed_order")
                    rows = await conn.fetch(sql, *params)
            else:
                rows = await conn.fetch(sql, *params)

            return [(row['discovery_id'], float(row['similarity'])) for row in rows]


    async def _store_embedding(
        self,
        discovery_id: str,
        embedding: List[float],
        failure_level: int = logging.WARNING,
        failure_hint: str = _BACKFILL_MISSING_HINT,
    ) -> None:
        """Store embedding in the pgvector table for the active model.

        An insert failure logs at ``failure_level``: WARNING for a write or
        refresh (the row is left without a current vector), DEBUG for the
        search path's opportunistic caching, which can touch dozens of rows per
        query and would otherwise repeat one fault dozens of times.
        ``failure_hint`` names the backfill that repairs it.
        """
        from src.embeddings import get_active_table_name, get_embeddings_service
        db = await self._get_db()
        table = get_active_table_name()
        svc = await get_embeddings_service()
        model_name = svc.model_name

        # Convert list to pgvector string format: '[0.1, 0.2, ...]'
        embedding_str = '[' + ','.join(str(x) for x in embedding) + ']'

        try:
            async with db.acquire() as conn:
                await conn.execute(
                    f"""
                    INSERT INTO {table} (discovery_id, embedding, model_name)
                    VALUES ($1, $2::vector, $3)
                    ON CONFLICT (discovery_id) DO UPDATE SET
                        embedding = EXCLUDED.embedding,
                        model_name = EXCLUDED.model_name,
                        updated_at = now()
                    """,
                    discovery_id, embedding_str, model_name,
                )
        except Exception as e:
            logger.log(
                failure_level,
                f"Failed to store embedding for {discovery_id} in {table}: {e}; "
                f"{failure_hint}",
            )


    def _schedule_embedding_refresh(
        self,
        discovery_id: str,
        *,
        initial_discovery: Optional[Any] = None,
        op: str = "refresh",
    ) -> None:
        """Refresh the embedding in a background task once a store or update has committed.

        The write does not wait for it. The first embedding a process computes
        imports sentence-transformers and loads the model, which can outlast the
        tool's 10 s timeout. On 2026-09-27 a committed resolution_notes
        append on the live AGE backend was reported as a timeout while bge-m3
        loaded, and the load finished after the reply, so its model was thrown
        away. The embedding is best-effort derived data: the write's result
        never depended on it. _refresh_embedding and _store_embedding catch
        their own failures and log them (at WARNING with the discovery id since
        #2293), as they did when the write awaited the embedding.

        One pass runs at a time per discovery. A pass reads the row before it
        encodes, so two overlapping passes could store the older text last and
        leave the embedding stale until the next edit. A commit that lands
        while a pass runs asks for one more pass instead, which reads the
        latest row.

        Called after the commit, so it never raises: a scheduling failure must
        not turn a saved write into a reported failure.
        """
        refresh = None
        try:
            if discovery_id in self._embedding_refresh_running:
                self._embedding_refresh_again.add(discovery_id)
                return
            from src.background_tasks import create_tracked_task

            refresh = self._run_embedding_refresh(
                discovery_id,
                initial_discovery=initial_discovery,
                op=op,
            )
            create_tracked_task(refresh, name="kg_embedding_refresh")
            self._embedding_refresh_running.add(discovery_id)
        except Exception as e:
            close = getattr(refresh, "close", None)
            if callable(close):
                close()
            logger.warning(
                f"Embedding refresh for {discovery_id} not scheduled: {e}"
            )


    async def _run_embedding_refresh(
        self,
        discovery_id: str,
        *,
        initial_discovery: Optional[Any] = None,
        op: str = "refresh",
    ) -> None:
        """Refresh until no commit for this discovery arrived during a pass."""
        first_pass = True
        try:
            while True:
                had_pending_refresh = discovery_id in self._embedding_refresh_again
                self._embedding_refresh_again.discard(discovery_id)
                if had_pending_refresh:
                    # Another edit committed before this pass started: discard
                    # any pre-commit initial_discovery snapshot so the pass
                    # reads the latest persisted row instead of stale text.
                    initial_discovery = None
                use_initial = initial_discovery if first_pass else None
                use_op = op if first_pass and not had_pending_refresh else "refresh"
                if use_initial is None and use_op == "refresh":
                    await self._refresh_embedding(discovery_id)
                else:
                    await self._refresh_embedding(
                        discovery_id,
                        initial_discovery=use_initial,
                        op=use_op,
                    )
                first_pass = False
                if discovery_id not in self._embedding_refresh_again:
                    return
        finally:
            self._embedding_refresh_running.discard(discovery_id)
            self._embedding_refresh_again.discard(discovery_id)


    async def _refresh_embedding(
        self,
        discovery_id: str,
        *,
        initial_discovery: Optional[Any] = None,
        op: str = "refresh",
    ) -> None:
        """Generate or regenerate the stored embedding after a store or summary/details edit."""
        if not await self._pgvector_available():
            return

        from src.storage import knowledge_graph_age as kg_age

        is_store = op == "store"
        hint = _BACKFILL_MISSING_HINT if is_store else _BACKFILL_STALE_HINT
        warn_logger = kg_age.logger if is_store else logger

        try:
            from src.embeddings import get_embeddings_service, embeddings_available
            if not embeddings_available():
                kg_age._log_embedding_skipped(discovery_id, op)
                return
            discovery = initial_discovery if initial_discovery is not None else await self.get_discovery(discovery_id)
            if not discovery:
                return
            embeddings = await get_embeddings_service()
            text = f"{discovery.summary}\n{discovery.details[:EMBED_DETAILS_WINDOW] if discovery.details else ''}"
            emb = await embeddings.embed(text)
            if emb is None:
                if is_store:
                    warn_logger.warning(
                        f"Embedding returned None for {discovery_id}; stored "
                        f"without a vector, so {hint}"
                    )
                else:
                    warn_logger.warning(
                        f"Embedding refresh for {discovery_id} returned None; "
                        f"{hint}"
                    )
                return
            await self._store_embedding(
                discovery_id, emb, failure_hint=hint
            )
        except Exception as e:
            action_label = "create" if is_store else "refresh"
            warn_logger.warning(
                f"Failed to {action_label} embedding for {discovery_id}: {e}; "
                f"{hint}"
            )


    async def get_connectivity_score(self, discovery_id: str) -> float:
        """
        Get connectivity score for a discovery based on inbound edges.

        Higher score = more other discoveries reference this one.
        Used to rank well-connected knowledge above orphaned entries.

        Returns:
            Normalized score in [0, 1] range
        """
        db = await self._get_db()

        if not await db.graph_available():
            return 0.0

        # Count inbound edges (other discoveries pointing to this one)
        # Weight: RESPONDS_TO edges count more than RELATED_TO
        # Return single column as {related: N, responds: M} to work with graph_query
        cypher = """
            MATCH (d:Discovery {id: ${discovery_id}})
            OPTIONAL MATCH (other:Discovery)-[r:RELATED_TO]->(d)
            OPTIONAL MATCH (resp:Discovery)-[rt:RESPONDS_TO]->(d)
            RETURN {related: count(DISTINCT other), responds: count(DISTINCT resp)}
        """

        try:
            results = await db.graph_query(cypher, {"discovery_id": discovery_id})
            if not results:
                return 0.0

            result = results[0]
            # Result is either a dict or a nested structure
            if isinstance(result, dict) and "error" not in result:
                related_count = int(result.get("related", 0) or 0)
                responds_count = int(result.get("responds", 0) or 0)
            else:
                return 0.0

            # Weight responds_to higher (it's a stronger signal)
            raw_score = related_count + (responds_count * 2)

            # Normalize: log scale to prevent a few highly-linked nodes from dominating
            # score = log(1 + raw) / log(1 + max_expected)
            # Assume max ~100 inbound links as ceiling
            import math
            normalized = math.log1p(raw_score) / math.log1p(100)
            return min(1.0, normalized)
        except Exception as e:
            logger.debug(f"Failed to get connectivity score for {discovery_id}: {e}")
            return 0.0


    async def get_connectivity_scores_batch(self, discovery_ids: List[str]) -> Dict[str, float]:
        """
        Get connectivity scores for multiple discoveries in one query.

        More efficient than calling get_connectivity_score() repeatedly.
        """
        if not discovery_ids:
            return {}

        db = await self._get_db()

        if not await db.graph_available():
            return {d: 0.0 for d in discovery_ids}

        # Batch query for all discovery IDs - return single column per row
        # Need WITH clause for proper grouping before RETURN
        # Also count inbound SUPERSEDES edges to penalize superseded entries
        cypher = """
            UNWIND ${ids} as disc_id
            MATCH (d:Discovery {id: disc_id})
            OPTIONAL MATCH (other:Discovery)-[r:RELATED_TO]->(d)
            OPTIONAL MATCH (resp:Discovery)-[rt:RESPONDS_TO]->(d)
            OPTIONAL MATCH (newer:Discovery)-[s:SUPERSEDES]->(d)
            WITH d.id as id, count(DISTINCT other) as related, count(DISTINCT resp) as responds, count(DISTINCT newer) as superseded_by
            RETURN {id: id, related: related, responds: responds, superseded_by: superseded_by}
        """

        try:
            results = await db.graph_query(cypher, {"ids": discovery_ids})
            scores = {}

            import math
            for result in results:
                if not isinstance(result, dict) or "error" in result:
                    continue

                disc_id = result.get("id", "")
                if isinstance(disc_id, str):
                    disc_id = disc_id.strip('"')

                related_count = int(result.get("related", 0) or 0)
                responds_count = int(result.get("responds", 0) or 0)
                superseded_count = int(result.get("superseded_by", 0) or 0)

                raw_score = min(related_count + (responds_count * 2), 50)
                normalized = math.log1p(raw_score) / math.log1p(100)
                # Penalize superseded entries: halve score for each supersession
                if superseded_count > 0:
                    normalized *= 0.5 ** superseded_count
                scores[disc_id] = min(1.0, normalized)

            # Fill in zeros for any missing IDs
            for d in discovery_ids:
                if d not in scores:
                    scores[d] = 0.0

            return scores
        except Exception as e:
            logger.debug(f"Failed to get batch connectivity scores: {e}")
            return {d: 0.0 for d in discovery_ids}


    async def _blend_with_connectivity(
        self,
        raw_results: List[tuple[DiscoveryNode, float]],
        connectivity_weight: float,
        exclude_orphans: bool,
        limit: int,
        temporal_decay: bool = True,
        half_life_days: float = 90.0,
        status_weight: bool = True,
    ) -> List[tuple[DiscoveryNode, float]]:
        """
        Blend similarity scores with connectivity scores, temporal decay, and status weighting.

        Args:
            raw_results: List of (discovery, similarity_score) tuples
            connectivity_weight: Weight for connectivity (0-1)
            exclude_orphans: If True, filter discoveries with 0 inbound links
            limit: Maximum results to return
            temporal_decay: If True, apply age-based decay (newer entries rank higher)
            half_life_days: Half-life for temporal decay in days (default 90)
            status_weight: If True, apply status-based multipliers (archived ranks lower)

        Returns:
            List of (discovery, blended_score) tuples, sorted by score descending
        """
        if not raw_results:
            return []

        # Fetch connectivity scores only when ranking or filtering actually uses them
        if connectivity_weight == 0.0 and not exclude_orphans:
            connectivity_scores = {}
        else:
            discovery_ids = [d.id for d, _ in raw_results]
            connectivity_scores = await self.get_connectivity_scores_batch(discovery_ids)

        now = datetime.now(timezone.utc)

        # Blend scores
        blended_results = []
        for discovery, similarity in raw_results:
            connectivity = connectivity_scores.get(discovery.id, 0.0)

            # Exclude orphans if requested
            if exclude_orphans and connectivity == 0.0:
                continue

            # Base blend: similarity * (1 - weight) + connectivity * weight
            score = (similarity * (1 - connectivity_weight)) + (connectivity * connectivity_weight)

            # Status multiplier: archived/resolved entries rank lower
            if status_weight:
                status_mult = self.STATUS_MULTIPLIERS.get(discovery.status, 1.0)
                score *= status_mult

            # Temporal decay: older entries rank lower
            if temporal_decay and half_life_days > 0:
                try:
                    ts = discovery.timestamp
                    if ts:
                        age_days = _discovery_age_days(ts, now)
                        decay = 1.0 / (1.0 + age_days / half_life_days)
                        score *= decay
                except (ValueError, TypeError):
                    pass  # Can't parse timestamp, skip decay

            blended_results.append((discovery, score))

        # Sort by blended score descending
        blended_results.sort(key=lambda x: x[1], reverse=True)

        # Apply limit
        return blended_results[:limit]


    async def full_text_search(
        self,
        query: str,
        limit: int = 20,
        operator: str = "AND",
        tags: Optional[List[str]] = None,
        order_by: str = "rank",
        created_after: Optional[datetime] = None,
        created_before: Optional[datetime] = None,
        filters: Optional[Dict[str, Any]] = None,
        before: Optional[tuple] = None,
    ) -> List[DiscoveryNode]:
        """Full-text search using PostgreSQL tsvector (ts_rank_cd ranking).

        AGE and PG backends share the same underlying `knowledge.discoveries`
        table, so we can reuse the DB mixin's kg_full_text_search. This keeps
        hybrid retrieval (RRF over semantic + FTS) identical across backends.

        Defaults to AND for multi-term queries (#165). Callers wanting recall
        pass operator="OR".
        """
        db = await self._get_db()
        rows = await db.kg_full_text_search(
            query, limit, operator=operator, tags=tags, order_by=order_by,
            created_after=created_after, created_before=created_before,
            filters=filters, before=before,
        )
        # Hydrate directly from the canonical SQL rows returned by
        # kg_full_text_search (just like semantic_search's batched SQL fetch),
        # instead of issuing N sequential per-row AGE Cypher get_discovery()
        # scans (~150ms each -> ~8s for 50 rows). Fall back to get_discovery()
        # only if a caller/stub returned an id-only dict, and run ONE batched
        # AGE metadata overlay for AGE-only lineage fields (confidence and
        # historical provenance_chain) so include_provenance=true stays lossless.
        results: List[DiscoveryNode] = []
        sql_hydrated: List[DiscoveryNode] = []
        for row in rows:
            if "agent_id" in row and "summary" in row:
                doc = self._dict_to_discovery(row)
                if doc is not None:
                    sql_hydrated.append(doc)
            else:
                doc = await self.get_discovery(row["id"])
            if doc is not None:
                # Carry the query rank across hydration, matching the Postgres
                # backend: consumers read `.relevance` off a returned node.
                rank = row.get("rank")
                if isinstance(rank, (int, float)):
                    doc.relevance = float(rank)
                results.append(doc)
        if sql_hydrated:
            await self._overlay_age_metadata(db, sql_hydrated)
        return results

    async def _overlay_age_metadata(self, db: Any, docs: List[DiscoveryNode]) -> None:
        """Overlay AGE-only metadata fields (confidence, provenance_chain) in one query.

        SQL ``knowledge.discoveries`` has no ``confidence`` column, and rows stored
        before ``_persist_discovery_row`` wrote ``provenance_chain`` keep their
        lineage chain solely on the AGE vertex metadata JSON. Fetching those in one
        batched Cypher ``IN`` query (~30-40 ms) preserves full parity with per-row
        ``get_discovery()`` without paying the N+1 scan cost.
        """
        need = {
            doc.id: doc
            for doc in docs
            if doc.confidence is None or doc.provenance_chain is None
        }
        if not need:
            return
        if not callable(getattr(db, "graph_available", None)) or not callable(
            getattr(db, "graph_query", None)
        ):
            return
        try:
            if not await db.graph_available():
                return
            cypher = """
                MATCH (d:Discovery)
                WHERE d.id IN ${ids}
                RETURN {id: d.id, metadata: d.metadata}
            """
            age_rows = await db.graph_query(cypher, {"ids": list(need.keys())})
            if not isinstance(age_rows, list):
                return
            for item in age_rows:
                if not isinstance(item, dict) or "error" in item:
                    continue
                disc_id = item.get("id", "")
                if isinstance(disc_id, str):
                    disc_id = disc_id.strip('"')
                doc = need.get(disc_id)
                if doc is None:
                    continue
                metadata = item.get("metadata")
                if isinstance(metadata, str):
                    try:
                        metadata = json.loads(metadata)
                    except Exception:
                        continue
                if not isinstance(metadata, dict):
                    continue
                if doc.confidence is None and "confidence" in metadata:
                    doc.confidence = metadata["confidence"]
                if doc.provenance_chain is None and metadata.get("provenance_chain"):
                    doc.provenance_chain = metadata["provenance_chain"]
        except Exception as e:
            logger.debug(f"Batched AGE metadata overlay skipped: {e}")


    async def semantic_search(
        self,
        query: str,
        limit: int = 10,
        min_similarity: float = 0.3,
        agent_id: Optional[str] = None,
        connectivity_weight: float = 0.3,
        exclude_orphans: bool = False,
        temporal_decay: bool = True,
        half_life_days: float = 90.0,
        status_weight: bool = True,
        tags: Optional[List[str]] = None,
        created_after: Optional[datetime] = None,
        created_before: Optional[datetime] = None,
        filters: Optional[Dict[str, Any]] = None,
    ) -> List[tuple[DiscoveryNode, float]]:
        """
        Semantic search using sentence-transformer embeddings.

        Uses pgvector for fast similarity search when available,
        falls back to in-memory comparison otherwise.

        Blends semantic similarity with connectivity score to rank
        well-connected knowledge above orphaned entries. Applies
        temporal decay and status-based weighting to prevent old
        or archived entries from dominating results.

        Args:
            query: Search query text
            limit: Maximum number of results
            min_similarity: Minimum cosine similarity threshold (0-1)
            agent_id: Optional agent filter
            connectivity_weight: Weight for connectivity in final score (0-1)
                                 Final = similarity*(1-weight) + connectivity*weight
                                 Default 0.3 = 70% similarity, 30% connectivity
            exclude_orphans: If True, filter out discoveries with zero inbound links
            temporal_decay: If True, apply age-based decay (newer entries rank higher)
            half_life_days: Half-life for temporal decay in days (default 90)
            status_weight: If True, apply status multipliers (archived/resolved rank lower)

        Returns:
            List of (DiscoveryNode, final_score) tuples, sorted by score descending.
            If embeddings are unavailable, returns ([], error_info_dict) instead.
            Callers should check: if isinstance(result, tuple) and len(result) == 2
            and isinstance(result[1], dict), it's a degraded response.
        """
        # Defensive: callers (notably the search handler reading an Optional
        # schema field) can pass min_similarity=None; without this the later
        # `similarity < min_similarity` comparison raises TypeError. Coalesce to
        # the documented default, preserving an explicit 0.0 ("accept all").
        if min_similarity is None:
            min_similarity = 0.3
        try:
            from src.embeddings import get_embeddings_service, embeddings_available
        except ImportError:
            logger.warning("Embeddings module not available — semantic search degraded")
            return ([], {"error": "embeddings_import_failed", "message": "Embeddings module not available"})

        if not embeddings_available():
            logger.warning("sentence-transformers not installed — semantic search degraded")
            return ([], {"error": "embeddings_unavailable", "message": "sentence-transformers is not installed"})

        # Get embedding service and embed query
        try:
            embeddings = await get_embeddings_service()
            query_embedding = await embeddings.embed(query)
        except Exception as e:
            logger.warning(f"Embedding service failed — semantic search degraded: {e}")
            return ([], {"error": "embeddings_failed", "message": f"Embedding service error: {e}"})

        if query_embedding is None:
            logger.warning("Embedding service returned None — semantic search unavailable")
            return ([], {"error": "embeddings_failed", "message": "Embedding returned None"})

        effective_filters = filters or {}
        effective_agent_id = effective_filters.get("agent_id") or agent_id

        # Try pgvector first (fast, indexed)
        use_pgvector = await self._pgvector_available()
        
        if use_pgvector:
            logger.debug("Using pgvector for semantic search")
            pgvector_kwargs: Dict[str, Any] = {
                "query_embedding": query_embedding,
                "limit": limit,
                "min_similarity": min_similarity,
                "agent_id": effective_agent_id,
                "tags": tags,
                "created_after": created_after,
                "created_before": created_before,
            }
            if filters:
                pgvector_kwargs["filters"] = filters
            scored_ids = await self._pgvector_search(**pgvector_kwargs)
            
            if scored_ids:
                # Fetch full discovery nodes in ONE batched query rather than an
                # await-per-id loop. Each in-handler DB await pays the anyio<->
                # asyncpg amplification tax, so a ~limit-long sequential
                # get_discovery loop dominated the fast-path latency; collapsing
                # it to a single fetch is the biggest in-handler win short of the
                # substrate migration. SQL is the source of truth (get_discovery
                # itself falls back to it), so this returns the same nodes; any id
                # present only as an AGE node (rare) is picked up by the per-id
                # fallback below.
                db = await self._get_db()
                ordered_ids = [did for did, _ in scored_ids]
                dict_by_id = await db.kg_get_discoveries_by_ids(ordered_ids)
                by_id = {}
                for did in ordered_ids:
                    d = dict_by_id.get(did)
                    node = self._dict_to_discovery(d) if d else None
                    if node is not None:
                        by_id[did] = node
                missing = [did for did in ordered_ids if did not in by_id]
                if missing:
                    fetched = await asyncio.gather(
                        *(self.get_discovery(m) for m in missing),
                        return_exceptions=True,
                    )
                    for m, node in zip(missing, fetched):
                        if node and not isinstance(node, Exception):
                            by_id[m] = node

                raw_results = []
                for discovery_id, similarity in scored_ids:
                    discovery = by_id.get(discovery_id)
                    if not discovery:
                        continue
                    # Defense in depth for mocked _pgvector_search callers.
                    if effective_agent_id and discovery.agent_id != effective_agent_id:
                        continue
                    raw_results.append((discovery, similarity))

                if raw_results:
                    # Blend with connectivity scores
                    return await self._blend_with_connectivity(
                        raw_results,
                        connectivity_weight=connectivity_weight,
                        exclude_orphans=exclude_orphans,
                        limit=limit,
                        temporal_decay=temporal_decay,
                        half_life_days=half_life_days,
                        status_weight=status_weight,
                    )
            
            # Fall through to in-memory if pgvector returned nothing
            logger.debug("pgvector returned no results, falling back to in-memory")
        
        # Fallback: In-memory semantic search
        logger.debug("Using in-memory semantic search")
        
        # Get candidate discoveries. A windowed query() raises when its SQL
        # read fails (so a timed-out write's check cannot read an error as an
        # empty window); here that read only feeds a best-effort ranking, so a
        # failure degrades to no semantic candidates and a hybrid search keeps
        # its full-text results, as before.
        query_filter_kwargs: Dict[str, Any] = {}
        if effective_filters:
            for column in ("type", "status", "severity"):
                if effective_filters.get(column):
                    query_filter_kwargs[column] = effective_filters[column]
            if not effective_filters.get("status"):
                if effective_filters.get("exclude_archived"):
                    query_filter_kwargs["exclude_archived"] = True
                if effective_filters.get("exclude_cold"):
                    query_filter_kwargs["exclude_cold"] = True
        try:
            candidates = await self.query(
                agent_id=effective_agent_id,
                tags=tags,
                limit=limit * 5,
                created_after=created_after,
                created_before=created_before,
                **query_filter_kwargs,
            )
        except Exception as e:
            logger.warning(f"In-memory semantic candidates unavailable: {e}")
            return []

        if not candidates:
            return []
        
        # Embed candidates
        candidate_texts = [
            f"{d.summary}\n{d.details[:EMBED_DETAILS_WINDOW] if d.details else ''}"
            for d in candidates
        ]
        
        candidate_embeddings = await embeddings.embed_batch(candidate_texts)

        valid_candidates = [
            (discovery, emb)
            for discovery, emb in zip(candidates, candidate_embeddings)
            if emb is not None
        ]
        if not valid_candidates:
            return []

        # Store embeddings for future pgvector use (async, best-effort)
        if use_pgvector:
            for discovery, emb in valid_candidates:
                task = asyncio.create_task(
                    self._store_embedding(
                        discovery.id, emb, failure_level=logging.DEBUG
                    )
                )
                task.add_done_callback(
                    lambda t: logger.debug(f"_store_embedding failed: {t.exception()}")
                    if not t.cancelled() and t.exception() else None
                )

        # Rank by similarity
        scored = await embeddings.rank_by_similarity(
            query_embedding=query_embedding,
            candidate_embeddings=list(zip(
                [d.id for d, _emb in valid_candidates],
                [emb for _d, emb in valid_candidates]
            )),
            top_k=limit * 2,
        )

        # Build raw results
        id_to_discovery = {d.id: d for d, _emb in valid_candidates}
        raw_results = []

        for discovery_id, similarity in scored:
            if similarity < min_similarity:
                continue
            if discovery_id in id_to_discovery:
                raw_results.append((id_to_discovery[discovery_id], similarity))

        if not raw_results:
            return []

        # Blend with connectivity scores
        return await self._blend_with_connectivity(
            raw_results,
            connectivity_weight=connectivity_weight,
            exclude_orphans=exclude_orphans,
            limit=limit,
            temporal_decay=temporal_decay,
            half_life_days=half_life_days,
            status_weight=status_weight,
        )


    async def link_discoveries(
        self,
        from_id: str,
        to_id: str,
        reason: Optional[str] = None,
        strength: Optional[float] = None,
        bidirectional: bool = False,
    ) -> Dict[str, Any]:
        """
        Create a RELATED_TO edge between two discoveries.

        This enables agents to organically build the knowledge graph by
        connecting related discoveries they encounter.

        Args:
            from_id: Source discovery ID
            to_id: Target discovery ID
            reason: Optional explanation for the relationship
            strength: Optional relationship strength (0.0-1.0)
            bidirectional: If True, create edges in both directions

        Returns:
            Dict with success status and edge details
        """
        db = await self._get_db()

        if not await db.graph_available():
            return {"success": False, "error": "Graph database not available"}

        # Validate both discoveries exist
        check_cypher = """
            MATCH (d:Discovery)
            WHERE d.id IN [${from_id}, ${to_id}]
            RETURN collect(d.id) as found_ids
        """
        try:
            results = await db.graph_query(check_cypher, {"from_id": from_id, "to_id": to_id})
            if not results:
                return {"success": False, "error": "Failed to validate discoveries"}

            # graph_query returns list of results; single-column returns the value directly
            found_ids_raw = results[0]
            if isinstance(found_ids_raw, dict):
                if "error" in found_ids_raw:
                    return {"success": False, "error": found_ids_raw["error"]}
                found_ids_raw = found_ids_raw.get("found_ids", [])

            # Handle list result (direct value from collect())
            if isinstance(found_ids_raw, list):
                found_ids = [str(x).strip('"') for x in found_ids_raw]
            else:
                found_ids = []

            if from_id not in found_ids:
                return {"success": False, "error": f"Discovery '{from_id}' not found"}
            if to_id not in found_ids:
                return {"success": False, "error": f"Discovery '{to_id}' not found"}
        except Exception as e:
            return {"success": False, "error": f"Validation failed: {e}"}

        # Build the edge creation query
        from src.db.age_queries import create_related_to_edge

        edges_created = []

        # Create forward edge
        cypher, params = create_related_to_edge(
            from_discovery_id=from_id,
            to_discovery_id=to_id,
            strength=strength,
            reason=reason,
        )

        try:
            await db.graph_query(cypher, params)
            edges_created.append({"from": from_id, "to": to_id})
        except Exception as e:
            return {"success": False, "error": f"Failed to create edge: {e}"}

        # Create reverse edge if bidirectional
        if bidirectional:
            cypher, params = create_related_to_edge(
                from_discovery_id=to_id,
                to_discovery_id=from_id,
                strength=strength,
                reason=reason,
            )
            try:
                await db.graph_query(cypher, params)
                edges_created.append({"from": to_id, "to": from_id})
            except Exception as e:
                logger.warning(f"Failed to create reverse edge: {e}")

        # Mirror manual RELATED_TO edges into canonical SQL so AGE-mode linking
        # never introduces new SQL/AGE edge drift during transition.
        if edges_created and callable(getattr(db, "kg_link_discoveries_sql", None)):
            try:
                weight_val = float(strength) if strength is not None else 1.0
                await db.kg_link_discoveries_sql(
                    edges_created, weight=weight_val, reason=reason
                )
            except Exception as e:
                logger.warning(f"Failed to mirror linked discoveries into SQL (non-fatal): {e}")

        return {
            "success": True,
            "edges_created": edges_created,
            "from_id": from_id,
            "to_id": to_id,
            "reason": reason,
            "bidirectional": bidirectional,
            "message": f"Linked '{from_id[:30]}...' to '{to_id[:30]}...'" + (" (bidirectional)" if bidirectional else "")
        }


    async def supersede_discovery(
        self,
        new_id: str,
        old_id: str,
    ) -> Dict[str, Any]:
        """Record that ``new_id`` supersedes ``old_id``.

        Writes canonically to ``knowledge.discovery_edges`` first when SQL
        edge helpers are available, then mirrors to AGE ``SUPERSEDES`` best-effort.
        """
        db = await self._get_db()

        sql_res = await _try_sql_db_call(
            db,
            "kg_add_supersedes_edge",
            new_id=new_id,
            old_id=old_id,
            expected_type=dict,
        )
        if sql_res is not None:
            if not sql_res.get("success"):
                return sql_res
            mirror_failed = False
            try:
                if await db.graph_available():
                    cypher, params = create_supersedes_edge(new_id, old_id)
                    edge_res = await db.graph_query(cypher, params)
                    if not edge_res:
                        # An empty MERGE without an exception normally means an
                        # endpoint lacks an AGE vertex (SQL-only orphan). Only mark
                        # pending when both vertices exist in AGE yet MERGE failed.
                        mirror_failed = await self._both_age_vertices_exist(
                            db, new_id, old_id
                        )
                else:
                    mirror_failed = True
            except Exception as e:
                mirror_failed = True
                logger.warning(
                    "AGE SUPERSEDES mirror failed after canonical SQL write (%s -> %s): %s",
                    new_id[:12],
                    old_id[:12],
                    e,
                )
            if mirror_failed:
                self._mark_age_node_stale(old_id)
                mark_fn = getattr(db, "kg_mark_age_mirror_pending_in_tx", None)
                if inspect.iscoroutinefunction(mark_fn) and hasattr(db, "acquire"):
                    try:
                        async with db.acquire() as conn:
                            await mark_fn(conn, new_id, old_id)
                    except Exception as mark_exc:
                        logger.warning(
                            "Failed to mark pending AGE mirror flag (%s -> %s): %s",
                            new_id[:12],
                            old_id[:12],
                            mark_exc,
                        )
            return sql_res

        if not await db.graph_available():
            return {"success": False, "error": "Graph database not available"}

        # Validate both exist
        for did, label in [(new_id, "new"), (old_id, "old")]:
            node = await self.get_discovery(did)
            if not node:
                return {"success": False, "error": f"{label.title()} discovery '{did}' not found"}

        cypher, params = create_supersedes_edge(new_id, old_id)
        try:
            await db.graph_query(cypher, params)
            return {
                "success": True,
                "new_id": new_id,
                "old_id": old_id,
                "message": f"'{new_id[:30]}...' now supersedes '{old_id[:30]}...'"
            }
        except Exception as e:
            return {"success": False, "error": f"Failed to create SUPERSEDES edge: {e}"}

    def _mark_age_node_stale(self, discovery_id: str) -> None:
        stale = getattr(self, "_stale_age_nodes", None)
        if stale is None:
            stale = set()
            self._stale_age_nodes = stale
        stale.add(discovery_id)

    def _clear_age_node_stale(self, discovery_id: str) -> None:
        stale = getattr(self, "_stale_age_nodes", None)
        if stale is not None:
            stale.discard(discovery_id)

    async def _both_age_vertices_exist(
        self,
        db: Any,
        new_id: str,
        old_id: str,
        *,
        conn: Any = None,
    ) -> bool:
        """Return True when both endpoint Discovery vertices exist in AGE."""
        cypher = """
            MATCH (new_d:Discovery {id: ${new_id}})
            MATCH (old_d:Discovery {id: ${old_id}})
            RETURN new_d.id
        """
        kwargs = {"conn": conn} if conn is not None else {}
        res = await db.graph_query(cypher, {"new_id": new_id, "old_id": old_id}, **kwargs)
        return bool(res)

    async def _mirror_age_discovery_fields(
        self,
        db: Any,
        discovery_id: str,
        fields: Dict[str, Any],
        *,
        conn: Any = None,
    ) -> bool:
        """Mirror all canonical discovery fields (and tag edges) to an AGE vertex.

        Returns ``True`` when the vertex update confirmed or the discovery has
        no AGE vertex (SQL-only orphan), and ``False`` only when the vertex
        exists in AGE yet the ``SET`` query returned no rows.
        """
        import json
        from src.knowledge_graph import closure_evidence_from_stored, closure_evidence_to_json

        set_parts = []
        params: Dict[str, Any] = {"discovery_id": discovery_id}
        for key in ("status", "resolved_at", "updated_at", "severity", "type", "summary", "details", "closure_class"):
            if key in fields:
                val = fields[key]
                if isinstance(val, datetime):
                    val = val.isoformat()
                params[f"val_{key}"] = val
                set_parts.append(f"d.{key} = ${{val_{key}}}")

        tag_list: Optional[List[str]] = None
        if "tags" in fields:
            raw_tags = fields["tags"]
            tag_list = list(raw_tags) if isinstance(raw_tags, list) else ([raw_tags] if raw_tags else [])
            params["val_tags"] = json.dumps(tag_list)
            set_parts.append("d.tags = ${val_tags}")

        if "closure_evidence" in fields:
            evidence = fields["closure_evidence"]
            if isinstance(evidence, str):
                evidence = closure_evidence_from_stored(evidence)
            params["val_closure_evidence"] = closure_evidence_to_json(evidence)
            set_parts.append("d.closure_evidence = ${val_closure_evidence}")

        kwargs = {"conn": conn} if conn is not None else {}
        vertex_updated = True
        if set_parts:
            query = f"MATCH (d:Discovery {{id: ${{discovery_id}}}}) SET {', '.join(set_parts)} RETURN d.id"
            res = await db.graph_query(query, params, **kwargs)
            if res:
                vertex_updated = True
            else:
                exists_res = await db.graph_query(
                    "MATCH (d:Discovery {id: ${discovery_id}}) RETURN d.id",
                    {"discovery_id": discovery_id},
                    **kwargs,
                )
                vertex_updated = not bool(exists_res)

        if tag_list is not None:
            sync_tags = getattr(self, "_sync_age_tag_edges", None)
            if inspect.iscoroutinefunction(sync_tags):
                await sync_tags(db, conn, discovery_id, tag_list)
                delete_orphans = getattr(self, "_delete_orphan_age_tags", None)
                if inspect.iscoroutinefunction(delete_orphans):
                    await delete_orphans(db, conn)
        return vertex_updated

    async def _mirror_supersedes_state_in_tx(
        self,
        db: Any,
        tx_conn: Any,
        dst_id: str,
        fields: Dict[str, Any],
        *,
        fallback_sources: tuple[str, ...] = (),
    ) -> bool:
        """Mirror canonical vertex fields + all SQL supersedes edges targeting ``dst_id``.

        Returns ``True`` when every existing AGE vertex/edge update confirmed
        (treating absent AGE vertices as SQL-only orphans), and ``False`` when
        an existing vertex or endpoint pair failed to confirm.
        """
        fields_ok = await self._mirror_age_discovery_fields(
            db, dst_id, fields, conn=tx_conn
        )
        sources_fetch = getattr(db, "kg_get_supersedes_sources_in_tx", None)
        edge_sources = (
            list(await sources_fetch(tx_conn, dst_id))
            if inspect.iscoroutinefunction(sources_fetch)
            else []
        )
        for src_id in fallback_sources:
            if src_id and src_id not in edge_sources:
                edge_sources.append(src_id)

        edges_ok = True
        kwargs = {"conn": tx_conn} if tx_conn is not None else {}
        for src_id in edge_sources:
            cypher, edge_params = create_supersedes_edge(src_id, dst_id)
            edge_res = await db.graph_query(cypher, edge_params, **kwargs)
            if not edge_res and await self._both_age_vertices_exist(
                db, src_id, dst_id, conn=tx_conn
            ):
                edges_ok = False
        return bool(fields_ok and edges_ok)

    async def _repair_stale_age_node_and_fetch(
        self,
        db: Any,
        discovery_id: str,
    ) -> Optional[Dict[str, Any]]:
        """Serialize AGE vertex + incoming-edge repair under a SQL row lock, or read SQL safely."""
        sql_row: Optional[Dict[str, Any]] = None
        repaired = False
        locked_fetch = getattr(db, "kg_get_discovery_for_update", None)
        clear_pending = getattr(db, "kg_clear_pending_age_mirror_in_tx", None)
        try:
            use_age = await db.graph_available()
            if use_age and hasattr(db, "transaction") and inspect.iscoroutinefunction(locked_fetch):
                async with db.transaction() as repair_conn:
                    candidate = await locked_fetch(repair_conn, discovery_id)
                    if isinstance(candidate, dict) and candidate:
                        sql_row = candidate
                        confirmed = await self._mirror_supersedes_state_in_tx(
                            db, repair_conn, discovery_id, sql_row
                        )
                        if confirmed:
                            if inspect.iscoroutinefunction(clear_pending):
                                await clear_pending(repair_conn, discovery_id)
                            repaired = True
        except Exception as e:
            logger.warning(
                "Locked AGE repair failed for %s: %s",
                discovery_id[:12],
                e,
            )
            sql_row = None
            repaired = False

        if repaired:
            self._clear_age_node_stale(discovery_id)

        if sql_row is None:
            sql_row = await _try_sql_db_call(
                db, "kg_get_discovery", discovery_id, expected_type=dict
            )
        return sql_row

    async def supersede_discovery_atomic(
        self,
        new_id: str,
        old_id: str,
        status_updates: Dict[str, Any],
        *,
        resolve_updates: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """Atomically record supersession edge + status flip in SQL, then mirror AGE best-effort in-txn."""
        from src.knowledge_notices import proven_recipient

        db = await self._get_db()
        # Probe AGE readiness before entering kg_supersede_with_status's txn so
        # we never acquire a second pool connection while holding the row & advisory locks.
        use_age = await db.graph_available()
        mirrored = False

        async def _mirror_in_tx(tx_conn: Any, canonical_row: Dict[str, Any]) -> bool:
            nonlocal mirrored
            mirror_fields = canonical_row or status_updates
            try:
                if use_age:
                    # Savepoint isolates best-effort AGE mirroring so an AGE outage
                    # never rolls back the canonical SQL supersede, while keeping
                    # discovery row locks held until both stores converge.
                    async with tx_conn.transaction():
                        mirrored = await self._mirror_supersedes_state_in_tx(
                            db,
                            tx_conn,
                            old_id,
                            mirror_fields,
                            fallback_sources=(new_id,),
                        )
            except Exception as e:
                logger.warning(
                    "AGE mirror failed inside SQL supersede txn (%s -> %s): %s",
                    new_id[:12],
                    old_id[:12],
                    e,
                )
                mirrored = False
            return mirrored

        sql_res = await _try_sql_db_call(
            db,
            "kg_supersede_with_status",
            new_id=new_id,
            old_id=old_id,
            status_updates=status_updates,
            actor=proven_recipient(),
            resolve_updates=resolve_updates,
            after_sql_in_tx=_mirror_in_tx,
            expected_type=dict,
        )
        if sql_res is None:
            res = await self.supersede_discovery(new_id=new_id, old_id=old_id)
            if res.get("success"):
                effective_updates = dict(status_updates)
                notes_problem: Optional[str] = None
                if resolve_updates is not None:
                    node = await self.get_discovery(old_id)
                    row_dict = (
                        {
                            "id": node.id,
                            "agent_id": node.agent_id,
                            "type": node.type,
                            "summary": node.summary,
                            "details": node.details,
                            "status": node.status,
                            "severity": node.severity,
                            "tags": list(node.tags or []),
                        }
                        if node is not None
                        else None
                    )
                    effective_updates, notes_problem = resolve_updates(row_dict)
                if effective_updates:
                    flipped = await self.update_discovery(old_id, effective_updates)
                    res["status_flipped"] = flipped
                    res["details_updated"] = bool(flipped and "details" in effective_updates)
                if notes_problem is not None:
                    res["notes_problem"] = notes_problem
            return res

        if not sql_res.get("success"):
            return sql_res

        if bool(sql_res.get("details_updated")) or "details" in status_updates or "summary" in status_updates:
            refresh_fn = getattr(self, "_schedule_embedding_refresh", None)
            if callable(refresh_fn) and not inspect.iscoroutinefunction(refresh_fn):
                refresh_fn(old_id)

        if mirrored:
            self._clear_age_node_stale(old_id)
        else:
            self._mark_age_node_stale(old_id)
        return sql_res


    async def resolve_corrected_by(
        self,
        discovery_ids: List[str],
    ) -> Dict[str, Dict[str, Any]]:
        """Resolve corrections with conflict/target-hash metadata, raising on DB failure."""
        if not discovery_ids:
            return {}
        db = await self._get_db()
        return await db.kg_resolve_corrections(discovery_ids)

    async def resolve_superseded_by(
        self,
        discovery_ids: List[str],
    ) -> Dict[str, Dict[str, Any]]:
        """Resolve supersession chains with conflict/dead-end metadata, raising on DB failure."""
        if not discovery_ids:
            return {}
        db = await self._get_db()
        return await db.kg_resolve_supersession(discovery_ids)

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
        """Map each id to the discoveries that SUPERSEDE it (its replacements).

        Reads canonical SQL ``knowledge.discovery_edges`` first; falls back to
        or merges AGE ``SUPERSEDES`` edges until startup sync completes.
        Fail-soft: returns ``{}`` on read errors.
        """
        if not discovery_ids:
            return {}
        db = await self._get_db()
        out: Dict[str, List[str]] = {}
        sql_available = False
        try:
            sql_map = await _try_sql_db_call(
                db, "kg_get_superseded_by", discovery_ids, expected_type=dict
            )
            if sql_map is not None:
                sql_available = True
                for old, rep_list in sql_map.items():
                    if old and rep_list:
                        out[old] = list(dict.fromkeys(rep_list))
                if getattr(self, "_supersedes_synced", False):
                    return out
        except Exception as e:
            logger.debug(f"get_superseded_by SQL read failed (non-fatal): {e}")

        if not await db.graph_available():
            return out if sql_available else {}
        cypher = """
            UNWIND ${ids} as disc_id
            MATCH (newer:Discovery)-[s:SUPERSEDES]->(d:Discovery {id: disc_id})
            RETURN {id: disc_id, newer: newer.id}
        """
        try:
            results = await db.graph_query(cypher, {"ids": discovery_ids})
        except Exception as e:
            logger.debug(f"get_superseded_by graph read failed (non-fatal): {e}")
            return out
        for r in results or []:
            if not isinstance(r, dict) or "error" in r:
                continue
            old = str(r.get("id", "")).strip('"')
            newer = str(r.get("newer", "")).strip('"')
            if old and newer:
                bucket = out.setdefault(old, [])
                if newer not in bucket:
                    bucket.append(newer)
        return out


    async def get_orphan_discoveries(
        self,
        limit: int = 100,
        min_age_days: int = 0,
    ) -> List[Dict[str, Any]]:
        """
        Find discoveries with no inbound edges (orphans).

        Orphans are discoveries that no other discovery references.
        They may still have outbound edges (referencing others).

        Args:
            limit: Maximum discoveries to return
            min_age_days: Only return orphans older than this many days

        Returns:
            List of orphan discovery summaries with metadata
        """
        db = await self._get_db()

        if not await db.graph_available():
            return []

        # Calculate cutoff date
        from datetime import datetime, timedelta
        cutoff = (datetime.now() - timedelta(days=min_age_days)).isoformat()

        cypher = """
            MATCH (d:Discovery)
            WHERE d.timestamp < ${cutoff}
            OPTIONAL MATCH (other:Discovery)-[:RELATED_TO]->(d)
            OPTIONAL MATCH (resp:Discovery)-[:RESPONDS_TO]->(d)
            WITH d, count(other) + count(resp) as inbound_count
            WHERE inbound_count = 0
            RETURN {
                id: d.id,
                summary: d.summary,
                type: d.type,
                status: d.status,
                agent_id: d.agent_id
            } as discovery
            ORDER BY d.id ASC
            LIMIT ${limit}
        """

        try:
            results = await db.graph_query(cypher, {"cutoff": cutoff, "limit": limit})
            orphans = []
            for result in results:
                if isinstance(result, dict) and "error" not in result:
                    orphans.append(result)
            return orphans
        except Exception as e:
            logger.warning(f"Failed to get orphan discoveries: {e}")
            return []


    async def get_stale_discoveries(
        self,
        older_than_days: int = 30,
        status: Optional[str] = "open",
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        """
        Find stale discoveries that may need attention.

        Stale discoveries are old, unresolved items that might need
        archiving or resolution.

        Staleness is creation-time based (d.timestamp). Read-recency, if a
        future predicate wants it, is durably recorded in audit.events as
        knowledge_read events (via _broadcast_knowledge_read) — do not
        reintroduce a per-read vertex property for it; that caused AGE
        TM_Updated write-write races (removed 2026-06-11).

        Args:
            older_than_days: Find discoveries older than this
            status: Filter by status (None = any status)
            limit: Maximum to return

        Returns:
            List of stale discovery summaries
        """
        db = await self._get_db()

        if not await db.graph_available():
            return []

        from datetime import datetime, timedelta
        cutoff = (datetime.now() - timedelta(days=older_than_days)).isoformat()

        # Build status filter
        status_clause = "AND d.status = ${status}" if status else ""

        cypher = f"""
            MATCH (d:Discovery)
            WHERE d.timestamp < ${{cutoff}} {status_clause}
            RETURN {{
                id: d.id,
                summary: d.summary,
                type: d.type,
                status: d.status,
                agent_id: d.agent_id,
                severity: d.severity
            }} as discovery
            ORDER BY d.id ASC
            LIMIT ${{limit}}
        """

        params = {"cutoff": cutoff, "limit": limit}
        if status:
            params["status"] = status

        try:
            results = await db.graph_query(cypher, params)
            stale = []
            for result in results:
                if isinstance(result, dict) and "error" not in result:
                    stale.append(result)
            return stale
        except Exception as e:
            logger.warning(f"Failed to get stale discoveries: {e}")
            return []


    async def archive_discoveries_batch(
        self,
        discovery_ids: List[str],
        reason: str = "lifecycle_cleanup",
    ) -> Dict[str, Any]:
        """
        Archive multiple discoveries in a batch — DUAL-WRITE.

        Sets status to 'archived' on BOTH the AGE graph node and the canonical
        relational ``knowledge.discoveries`` row, in a single transaction, so the
        two stores stay consistent. The live search/dashboard reads the AGE
        nodes; the relational table is the canonical row store. A previous
        version updated only the AGE node, silently diverging the stores (an
        archived discovery still showed `status='open'` in relational and vice
        versa).

        Accounting note: AGE's ``UNWIND … MATCH … SET … RETURN`` yields no rows
        in the deployed AGE build even when the SET applies, so we must NOT
        derive the archived count from that RETURN (the old code did, and always
        reported `archived: 0 / all-errors` on success). We instead take the
        authoritative affected-id list from the relational UPDATE's RETURNING —
        valid because every discovery is dual-written, so the relational row is
        the membership source of truth.

        Args:
            discovery_ids: List of discovery IDs to archive
            reason: Reason for archiving

        Returns:
            Dict with success count and any errors
        """
        if not discovery_ids:
            return {"success": True, "archived": 0, "errors": []}

        db = await self._get_db()

        if not await db.graph_available():
            return {"success": False, "error": "Graph database not available"}

        from datetime import datetime
        archived_at = datetime.now().isoformat()

        # AGE node update. No RETURN — the count comes from the relational side
        # (AGE UNWIND-SET-RETURN is empty on this build even when SET succeeds).
        age_cypher = """
            UNWIND ${ids} AS disc_id
            MATCH (d:Discovery {id: disc_id})
            SET d.status = 'archived',
                d.archived_at = ${archived_at},
                d.archive_reason = ${reason}
        """

        try:
            async with db.transaction() as conn:
                # 1) AGE graph nodes (the store search/dashboard reads).
                await db.graph_query(
                    age_cypher,
                    {"ids": discovery_ids, "archived_at": archived_at, "reason": reason},
                    conn=conn,
                )
                # 2) Canonical relational rows — same transaction. RETURNING
                #    gives the authoritative set of rows actually archived.
                #    (relational has no archived_at/archive_reason columns; that
                #    metadata lives only on the AGE node.)
                rows = await conn.fetch(
                    f"""
                    UPDATE {_DISCOVERIES_TABLE}
                    SET status = 'archived',
                        resolved_at = COALESCE(resolved_at, now()),
                        archived_at = now(),
                        archive_reason = $2,
                        updated_at = now()
                    WHERE id = ANY($1::text[])
                    RETURNING id
                    """,
                    discovery_ids,
                    reason,
                )
            archived_ids = {r["id"] for r in rows}
            errors = [
                {"id": did, "error": "Not found or update failed"}
                for did in discovery_ids if did not in archived_ids
            ]
            return {
                "success": len(errors) == 0,
                "archived": len(archived_ids),
                "errors": errors,
                "reason": reason,
            }
        except Exception as e:
            return {
                "success": False,
                "archived": 0,
                "errors": [{"id": "batch", "error": str(e)}],
                "reason": reason,
            }


    async def cleanup_stale_discoveries(
        self,
        orphan_age_days: int = 30,
        open_age_days: int = 60,
        dry_run: bool = True,
        limit: int = 50,
    ) -> Dict[str, Any]:
        """
        Clean up stale discoveries in the knowledge graph.

        This is the main lifecycle management entry point. It identifies
        and optionally archives:
        1. Orphan discoveries (no inbound edges) older than orphan_age_days
        2. Open discoveries that have been unresolved for open_age_days

        Args:
            orphan_age_days: Archive orphans older than this (default 30)
            open_age_days: Archive open items older than this (default 60)
            dry_run: If True, report what would be done without doing it
            limit: Max discoveries to process per category

        Returns:
            Dict with cleanup results and statistics
        """
        # Find candidates
        orphans = await self.get_orphan_discoveries(limit=limit, min_age_days=orphan_age_days)
        stale_open = await self.get_stale_discoveries(
            older_than_days=open_age_days,
            status="open",
            limit=limit,
        )

        # Deduplicate (an orphan might also be stale)
        orphan_ids = {o.get("id", o) if isinstance(o, dict) else o for o in orphans}
        stale_ids = {s.get("id", s) if isinstance(s, dict) else s for s in stale_open}
        all_candidates = orphan_ids | stale_ids

        result = {
            "dry_run": dry_run,
            "orphans_found": len(orphan_ids),
            "stale_open_found": len(stale_ids),
            "total_candidates": len(all_candidates),
            "orphan_threshold_days": orphan_age_days,
            "open_threshold_days": open_age_days,
        }

        if dry_run:
            # Just report what would be done
            result["would_archive"] = list(all_candidates)[:20]  # Sample
            result["message"] = f"Dry run: would archive {len(all_candidates)} discoveries"
            return result

        # Actually archive
        if all_candidates:
            archive_result = await self.archive_discoveries_batch(
                list(all_candidates),
                reason=f"lifecycle_cleanup:orphan>{orphan_age_days}d,open>{open_age_days}d",
            )
            result.update({
                "archived": archive_result.get("archived", 0),
                "errors": archive_result.get("errors", []),
                "message": f"Archived {archive_result.get('archived', 0)} discoveries",
            })
        else:
            result["archived"] = 0
            result["message"] = "No discoveries matched cleanup criteria"

        return result
