"""
PostgreSQL Knowledge Graph Backend

Implements the knowledge graph interface using PostgreSQL with FTS (tsvector).
This provides unified storage with the main database and better FTS than AGE.
"""

from datetime import datetime, timedelta, timezone
import json
import logging
import math
import secrets
import time
from typing import Any, Dict, List, Optional
from src.knowledge_graph import (
    DiscoveryNode,
    ResponseTo,
    STATUS_MULTIPLIERS,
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
from src.mcp_handlers.knowledge.limits import EMBED_DETAILS_WINDOW
from src.storage.kg_write_budget import DEFAULT_STORES_PER_HOUR, check_store_budget

logger = get_logger(__name__)

_DISCOVERIES_TABLE = "knowledge.discoveries"
_TIMESTAMP_COLUMNS = ("updated_at", "resolved_at", "archived_at")
_BACKFILL_MISSING_HINT = (
    "run `python3 scripts/migration/reembed_corpus.py --only-missing` to backfill"
)
_BACKFILL_STALE_HINT = (
    "run `python3 scripts/migration/reembed_corpus.py --only-stale` to repair"
)


def _discovery_age_days(ts: str, now_utc: datetime) -> float:
    """Age in days between ISO timestamp ``ts`` and timezone-aware ``now_utc``."""
    parsed = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return max(0.0, (now_utc - parsed).total_seconds() / 86400.0)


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
    Unified PostgreSQL-backed knowledge graph.

    Uses ``knowledge.discoveries`` (with tsvector FTS), ``knowledge.discovery_edges``
    (canonical ``related``, ``responds_to``, ``supersedes`` links), and optional
    semantic search (``pgvector`` embeddings or the pure-NumPy local runtime via
    ``KnowledgeGraphLocalSearch``).
    """

    STATUS_MULTIPLIERS = STATUS_MULTIPLIERS
    _PGVECTOR_NEGATIVE_CACHE_TTL_SECONDS = 30.0

    def __init__(self):
        self._db = None
        self._initialized = False
        self.rate_limit_stores_per_hour = DEFAULT_STORES_PER_HOUR  # Max stores per agent per hour
        self._last_update_error: Optional[str] = None
        self._embedding_refresh_running: set[str] = set()
        self._embedding_refresh_again: set[str] = set()
        self._pgvector_available_cached: Optional[bool] = None
        self._pgvector_unavailable_until: float = 0.0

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
        self._schedule_embedding_refresh(
            discovery.id, initial_discovery=discovery, op="store"
        )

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
        return await self.find_similar_by_tags(
            discovery.tags,
            exclude_id=discovery.id,
            limit=limit,
        )

    async def find_similar_by_tags(
        self,
        tags: List[str],
        exclude_id: Optional[str] = None,
        limit: int = 5,
    ) -> List[DiscoveryNode]:
        """Find discoveries with overlapping tags via canonical SQL."""
        if not tags:
            return []
        db = await self._get_db()
        rows = await db.kg_find_similar_by_tags(
            tags,
            exclude_id=exclude_id,
            limit=limit,
        )
        return [self._dict_to_discovery(r) for r in rows]

    async def _embedding_column_type(self, conn: Any, table: str) -> str:
        """Detect whether ``table.embedding`` uses ``vector`` or ``real[]``.

        Returns ``"vector"``, ``"real[]"``, or ``"none"`` (table/column missing).
        Falls back to ``"vector"`` without caching when running against minimal
        unit-test mocks that do not stub ``conn.fetchval`` for catalog queries.
        """
        cache = getattr(self, "_embedding_column_type_cache", None)
        if cache is None:
            cache = {}
            self._embedding_column_type_cache = cache
        if table in cache:
            return cache[table]
        try:
            typname = await conn.fetchval(
                """
                SELECT t.typname
                FROM pg_attribute a
                JOIN pg_type t ON t.oid = a.atttypid
                WHERE a.attrelid = to_regclass($1)
                  AND a.attname = 'embedding'
                  AND NOT a.attisdropped
                """,
                table,
            )
        except Exception:
            return "vector"
        if typname is None:
            return "none"
        if not isinstance(typname, str):
            return "vector"
        if typname == "vector":
            cache[table] = "vector"
            return "vector"
        if typname in ("_float4", "_float8", "real[]", "float4[]"):
            cache[table] = "real[]"
            return "real[]"
        return "vector"

    async def _pgvector_available(self) -> bool:
        """Check if the active embeddings table exists (pgvector ``vector`` or plain PG ``real[]``)."""
        if getattr(self, "_pgvector_available_cached", None) is True:
            return True
        if time.monotonic() < getattr(self, "_pgvector_unavailable_until", 0.0):
            return False

        db = await self._get_db()
        if not hasattr(db, "_pool") or db._pool is None:
            return False

        try:
            from src.embeddings import get_active_table_name

            qualified = get_active_table_name()
            async with db.acquire() as conn:
                col_type = await self._embedding_column_type(conn, qualified)
                if col_type == "vector":
                    ext_exists = await conn.fetchval(
                        "SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'vector')"
                    )
                    available = bool(ext_exists)
                elif col_type == "real[]":
                    available = True
                else:
                    available = False

                if available:
                    self._pgvector_available_cached = True
                    self._pgvector_unavailable_until = 0.0
                else:
                    self._pgvector_available_cached = False
                    self._pgvector_unavailable_until = (
                        time.monotonic() + self._PGVECTOR_NEGATIVE_CACHE_TTL_SECONDS
                    )
                return available
        except Exception as e:
            logger.debug(f"embeddings table check failed: {e}")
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
        """Search over the active embeddings table (pgvector HNSW or plain PG ``real[]``)."""
        from src.embeddings import get_active_table_name

        db = await self._get_db()
        table = get_active_table_name()

        async with db.acquire() as conn:
            col_type = await self._embedding_column_type(conn, table)
            use_array = col_type == "real[]"

            params: List[Any] = (
                []
                if use_array
                else [
                    "[" + ",".join(str(x) for x in query_embedding) + "]",
                    min_similarity,
                ]
            )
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
            all_join = inner_conditions + exclusion_conditions
            if all_join:
                tag_join = (
                    f"INNER JOIN {_DISCOVERIES_TABLE} d ON d.id = de.discovery_id AND "
                    + " AND ".join(all_join)
                )
            else:
                tag_join = f"INNER JOIN {_DISCOVERIES_TABLE} d ON d.id = de.discovery_id"

            if use_array:
                # Fallback path executed ONLY when pure-NumPy local search
                # (UNITARES_EMBEDDING_RUNTIME=numpy, the default across all
                # install surfaces) is disabled (e.g. sentence-transformers)
                # AND pgvector is absent (embedding column is real[]).
                # Performs an O(N) brute-force scan in Python; for large
                # corpora, enable pgvector HNSW or use the default pure-NumPy
                # local search (KnowledgeGraphLocalSearch) which caches vectors
                # in memory and refreshes metadata on a throttled interval.
                import numpy as np

                rows = await conn.fetch(
                    f"""
                    SELECT de.discovery_id, de.embedding
                    FROM {table} de
                    {tag_join}
                    WHERE de.embedding IS NOT NULL
                    """,
                    *params,
                )
                q = np.asarray(query_embedding, dtype=np.float32)
                q_norm = float(np.linalg.norm(q))
                if q.size == 0 or q_norm == 0.0:
                    return []
                q = q / q_norm
                scored: List[tuple[str, float]] = []
                for row in rows:
                    raw = row["embedding"]
                    if raw is None:
                        continue
                    if isinstance(raw, str):
                        vec = np.fromstring(raw.strip("[]"), sep=",", dtype=np.float32)
                    else:
                        vec = np.asarray(raw, dtype=np.float32)
                    if vec.size != q.size:
                        continue
                    v_norm = float(np.linalg.norm(vec))
                    if v_norm == 0.0:
                        continue
                    sim = float(np.dot(q, vec) / v_norm)
                    if sim >= min_similarity:
                        scored.append((row["discovery_id"], sim))
                scored.sort(key=lambda item: item[1], reverse=True)
                return scored[:limit]

            params.append(limit)
            sql = f"""
                SELECT de.discovery_id, (1 - (de.embedding <=> $1::vector)) AS similarity
                FROM {table} de
                {tag_join}
                WHERE de.embedding IS NOT NULL
                  AND (1 - (de.embedding <=> $1::vector)) >= $2
                ORDER BY de.embedding <=> $1::vector
                LIMIT ${len(params)}
            """

            if has_filter_join:
                async with conn.transaction():
                    await conn.execute("SET LOCAL hnsw.iterative_scan = relaxed_order")
                    rows = await conn.fetch(sql, *params)
            else:
                rows = await conn.fetch(sql, *params)
            return [(row["discovery_id"], float(row["similarity"])) for row in rows]

    async def _store_embedding(
        self,
        discovery_id: str,
        embedding: List[float],
        failure_level: int = logging.WARNING,
        failure_hint: str = _BACKFILL_MISSING_HINT,
    ) -> None:
        """Store embedding in the active embeddings table (``vector`` or ``real[]``)."""
        from src.embeddings import get_active_table_name, get_embeddings_service

        db = await self._get_db()
        table = get_active_table_name()
        svc = await get_embeddings_service()
        model_name = svc.model_name
        try:
            async with db.acquire() as conn:
                col_type = await self._embedding_column_type(conn, table)
                if col_type == "real[]":
                    embed_param: Any = [float(x) for x in embedding]
                    cast = "$2::real[]"
                else:
                    embed_param = "[" + ",".join(str(x) for x in embedding) + "]"
                    cast = "$2::vector"
                await conn.execute(
                    f"""
                    INSERT INTO {table} (discovery_id, embedding, model_name)
                    VALUES ($1, {cast}, $3)
                    ON CONFLICT (discovery_id) DO UPDATE SET
                        embedding = EXCLUDED.embedding,
                        model_name = EXCLUDED.model_name,
                        updated_at = now()
                    """,
                    discovery_id,
                    embed_param,
                    model_name,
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
        """Refresh the embedding in a tracked background task once a write commits."""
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
            logger.warning(f"Embedding refresh for {discovery_id} not scheduled: {e}")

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
        """Generate or regenerate the stored pgvector embedding after a write."""
        from src.embeddings import embeddings_available, get_embeddings_service

        if not embeddings_available():
            return
        if not await self._pgvector_available():
            return

        is_store = op == "store"
        hint = _BACKFILL_MISSING_HINT if is_store else _BACKFILL_STALE_HINT
        try:
            discovery = (
                initial_discovery
                if initial_discovery is not None
                else await self.get_discovery(discovery_id)
            )
            if not discovery:
                return
            embeddings = await get_embeddings_service()
            text = f"{discovery.summary}\n{discovery.details[:EMBED_DETAILS_WINDOW] if discovery.details else ''}"
            emb = await embeddings.embed(text)
            if emb is None:
                logger.warning(
                    f"Embedding refresh for {discovery_id} returned None; {hint}"
                )
                return
            await self._store_embedding(discovery_id, emb, failure_hint=hint)
        except Exception as e:
            action_label = "create" if is_store else "refresh"
            logger.warning(
                f"Failed to {action_label} embedding for {discovery_id}: {e}; {hint}"
            )

    async def get_connectivity_scores_batch(
        self, discovery_ids: List[str]
    ) -> Dict[str, float]:
        """Compute inbound connectivity scores for discoveries from canonical SQL."""
        if not discovery_ids:
            return {}
        try:
            db = await self._get_db()
            rows = await db.kg_link_counts(discovery_ids)
            scores: Dict[str, float] = {}
            for row in rows:
                disc_id = row["id"]
                related = int(row["related"] or 0)
                responds = int(row["responds"] or 0)
                superseded = int(row["superseded"] or 0)
                raw = min(related + 2 * responds, 50)
                normalized = math.log1p(raw) / math.log1p(100)
                if superseded > 0:
                    normalized *= 0.5 ** superseded
                scores[disc_id] = min(1.0, normalized)
            for did in discovery_ids:
                scores.setdefault(did, 0.0)
            return scores
        except Exception as e:
            logger.debug(f"Failed to get batch connectivity scores: {e}")
            return {did: 0.0 for did in discovery_ids}

    async def get_connectivity_score(self, discovery_id: str) -> float:
        """Compute inbound connectivity score for one discovery from canonical SQL."""
        scores = await self.get_connectivity_scores_batch([discovery_id])
        return scores.get(discovery_id, 0.0)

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
        """Blend similarity scores with connectivity, temporal decay, and status weighting."""
        if not raw_results:
            return []

        if connectivity_weight == 0.0 and not exclude_orphans:
            connectivity_scores: Dict[str, float] = {}
        else:
            discovery_ids = [d.id for d, _ in raw_results]
            connectivity_scores = await self.get_connectivity_scores_batch(discovery_ids)

        now = datetime.now(timezone.utc)
        blended_results = []
        for discovery, similarity in raw_results:
            connectivity = connectivity_scores.get(discovery.id, 0.0)
            if exclude_orphans and connectivity == 0.0:
                continue

            score = (similarity * (1 - connectivity_weight)) + (
                connectivity * connectivity_weight
            )
            if status_weight:
                score *= self.STATUS_MULTIPLIERS.get(discovery.status, 1.0)
            if temporal_decay and half_life_days > 0:
                try:
                    ts = discovery.timestamp
                    if ts:
                        age_days = _discovery_age_days(ts, now)
                        score *= 1.0 / (1.0 + age_days / half_life_days)
                except (ValueError, TypeError):
                    pass

            blended_results.append((discovery, score))

        blended_results.sort(key=lambda x: x[1], reverse=True)
        return blended_results[:limit]

    def supports_semantic_search(self) -> bool:
        """True when an embedding runtime is available for this backend."""
        from src.embeddings import embeddings_available

        return embeddings_available()

    async def semantic_search(
        self,
        query: str,
        limit: int = 10,
        min_similarity: Optional[float] = 0.3,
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
    ) -> Any:
        """Semantic search over PostgreSQL via pgvector + EmbeddingsService."""
        if min_similarity is None:
            min_similarity = 0.3
        try:
            from src.embeddings import embeddings_available, get_embeddings_service
        except ImportError:
            return ([], {"error": "embeddings_import_failed", "message": "Embeddings module not available"})

        if not embeddings_available():
            return ([], {"error": "embeddings_unavailable", "message": "Embeddings runtime is not available"})

        try:
            embeddings = await get_embeddings_service()
            query_embedding = await embeddings.embed(query)
        except Exception as e:
            logger.warning(f"Embedding service failed — semantic search degraded: {e}")
            return ([], {"error": "embeddings_failed", "message": f"Embedding service error: {e}"})

        if query_embedding is None:
            return ([], {"error": "embeddings_failed", "message": "Embedding returned None"})

        effective_filters = filters or {}
        effective_agent_id = effective_filters.get("agent_id") or agent_id
        use_pgvector = await self._pgvector_available()
        if not use_pgvector:
            return (
                [],
                {
                    "error": "embeddings_unavailable",
                    "message": "pgvector table unavailable; set UNITARES_EMBEDDING_RUNTIME=numpy for extension-free search",
                },
            )

        pgvector_kwargs: Dict[str, Any] = {
            "query_embedding": query_embedding,
            "limit": max(limit * 2, limit) if (exclude_orphans or connectivity_weight > 0) else limit,
            "min_similarity": min_similarity,
            "agent_id": effective_agent_id,
            "tags": tags,
            "created_after": created_after,
            "created_before": created_before,
        }
        if filters:
            pgvector_kwargs["filters"] = filters
        scored_ids = await self._pgvector_search(**pgvector_kwargs)
        if not scored_ids:
            return []

        db = await self._get_db()
        ordered_ids = [did for did, _ in scored_ids]
        dict_by_id = await db.kg_get_discoveries_by_ids(ordered_ids)
        raw_results = [
            (self._dict_to_discovery(dict_by_id[did]), sim)
            for did, sim in scored_ids
            if did in dict_by_id
        ]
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
        """Create canonical SQL related edge(s) between two discoveries."""
        if not from_id or not to_id or from_id == to_id:
            return {"success": False, "error": "from_id and to_id must be distinct non-empty IDs"}

        db = await self._get_db()
        edge_weight = float(strength) if strength is not None else 1.0
        meta = json.dumps({"reason": reason}) if reason else None
        pairs = [(from_id, to_id)] + ([(to_id, from_id)] if bidirectional else [])

        try:
            async with db.acquire() as conn:
                rows = await conn.fetch(
                    "SELECT id, agent_id FROM knowledge.discoveries WHERE id = ANY($1::text[])",
                    [from_id, to_id],
                )
                found = {r["id"]: r["agent_id"] for r in rows}
                if from_id not in found:
                    return {"success": False, "error": f"Discovery '{from_id}' not found"}
                if to_id not in found:
                    return {"success": False, "error": f"Discovery '{to_id}' not found"}

                edges_created = []
                async with conn.transaction():
                    for src, dst in pairs:
                        await conn.execute(
                            """
                            INSERT INTO knowledge.discovery_edges (
                                src_id, dst_id, edge_type, weight, created_by, metadata
                            ) VALUES ($1, $2, 'related', $3, $4, $5::jsonb)
                            ON CONFLICT (src_id, dst_id, edge_type) DO UPDATE SET
                                weight = EXCLUDED.weight,
                                metadata = COALESCE(EXCLUDED.metadata, knowledge.discovery_edges.metadata)
                            """,
                            src,
                            dst,
                            edge_weight,
                            found[src],
                            meta,
                        )
                        await conn.execute(
                            """
                            UPDATE knowledge.discoveries
                            SET related_to = CASE
                                WHEN NOT ($2 = ANY(COALESCE(related_to, ARRAY[]::text[])))
                                THEN array_append(COALESCE(related_to, ARRAY[]::text[]), $2)
                                ELSE related_to
                            END
                            WHERE id = $1
                            """,
                            src,
                            dst,
                        )
                        edges_created.append({"from": src, "to": dst})
        except Exception as e:
            return {"success": False, "error": f"Failed to create edge: {e}"}

        return {
            "success": True,
            "edges_created": edges_created,
            "from_id": from_id,
            "to_id": to_id,
            "reason": reason,
            "bidirectional": bidirectional,
            "message": f"Linked '{from_id[:30]}...' to '{to_id[:30]}...'"
            + (" (bidirectional)" if bidirectional else ""),
        }

    async def get_orphan_discoveries(
        self,
        limit: int = 100,
        min_age_days: int = 0,
    ) -> List[Dict[str, Any]]:
        """Find discoveries with zero inbound related/responds_to links."""
        db = await self._get_db()
        cutoff = datetime.now(timezone.utc) - timedelta(days=min_age_days)
        async with db.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT d.id, d.summary, d.type, d.status, d.agent_id
                FROM knowledge.discoveries d
                WHERE d.created_at < $1
                  AND NOT EXISTS (
                      SELECT 1 FROM knowledge.discovery_edges e
                      WHERE e.dst_id = d.id AND e.edge_type IN ('related', 'responds_to')
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM knowledge.discoveries r
                      WHERE r.response_to_id = d.id
                  )
                ORDER BY d.id ASC
                LIMIT $2
                """,
                cutoff,
                limit,
            )
        return [dict(r) for r in rows]

    async def get_stale_discoveries(
        self,
        older_than_days: int = 30,
        status: Optional[str] = "open",
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        """Find discoveries older than ``older_than_days``."""
        db = await self._get_db()
        cutoff = datetime.now(timezone.utc) - timedelta(days=older_than_days)
        async with db.acquire() as conn:
            if status:
                rows = await conn.fetch(
                    """
                    SELECT id, summary, type, status, agent_id, severity
                    FROM knowledge.discoveries
                    WHERE created_at < $1 AND status = $2
                    ORDER BY id ASC
                    LIMIT $3
                    """,
                    cutoff,
                    status,
                    limit,
                )
            else:
                rows = await conn.fetch(
                    """
                    SELECT id, summary, type, status, agent_id, severity
                    FROM knowledge.discoveries
                    WHERE created_at < $1
                    ORDER BY id ASC
                    LIMIT $2
                    """,
                    cutoff,
                    limit,
                )
        return [dict(r) for r in rows]

    async def archive_discoveries_batch(
        self,
        discovery_ids: List[str],
        reason: str = "lifecycle_cleanup",
    ) -> Dict[str, Any]:
        """Archive multiple discoveries atomically in canonical PostgreSQL."""
        if not discovery_ids:
            return {"success": True, "archived": 0, "errors": []}

        db = await self._get_db()
        try:
            async with db.acquire() as conn:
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
                for did in discovery_ids
                if did not in archived_ids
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
        """Identify and optionally archive orphan and stale open discoveries."""
        orphans = await self.get_orphan_discoveries(limit=limit, min_age_days=orphan_age_days)
        stale_open = await self.get_stale_discoveries(
            older_than_days=open_age_days,
            status="open",
            limit=limit,
        )
        orphan_ids = {o.get("id", o) if isinstance(o, dict) else o for o in orphans}
        stale_ids = {s.get("id", s) if isinstance(s, dict) else s for s in stale_open}
        all_candidates = orphan_ids | stale_ids
        result: Dict[str, Any] = {
            "dry_run": dry_run,
            "orphans_found": len(orphan_ids),
            "stale_open_found": len(stale_ids),
            "total_candidates": len(all_candidates),
            "orphan_threshold_days": orphan_age_days,
            "open_threshold_days": open_age_days,
        }
        if dry_run:
            result["would_archive"] = list(all_candidates)[:20]
            result["message"] = f"Dry run: would archive {len(all_candidates)} discoveries"
            return result
        if all_candidates:
            archive_result = await self.archive_discoveries_batch(
                list(all_candidates),
                reason=f"lifecycle_cleanup:orphan>{orphan_age_days}d,open>{open_age_days}d",
            )
            result.update(
                {
                    "archived": archive_result.get("archived", 0),
                    "errors": archive_result.get("errors", []),
                    "message": f"Archived {archive_result.get('archived', 0)} discoveries",
                }
            )
        else:
            result["archived"] = 0
            result["message"] = "No stale discoveries found"
        return result

    async def health_check(self) -> Dict[str, Any]:
        """Lightweight SQL health check returning counts and embedding coverage."""
        try:
            db = await self._get_db()
            async with db.acquire() as conn:
                total_discoveries = int(
                    await conn.fetchval(f"SELECT COUNT(*) FROM {_DISCOVERIES_TABLE}") or 0
                )
                total_edges = int(
                    await conn.fetchval("SELECT COUNT(*) FROM knowledge.discovery_edges") or 0
                )
            tag_stats = await db.kg_tag_stats(including_cold=True, epoch=None)
            return {
                "status": "healthy",
                "backend": "postgres",
                "total_discoveries": total_discoveries,
                "total_tags": tag_stats["total_tags"],
                "total_tag_assignments": tag_stats["total_tag_assignments"],
                "total_edges": total_edges,
            }
        except Exception as e:
            logger.warning(f"Health check failed, returning minimal info: {e}")
            return {
                "status": "degraded",
                "error": str(e),
                "backend": "postgres",
            }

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
        result = await db.kg_supersede_with_status(
            new_id=new_id,
            old_id=old_id,
            status_updates=status_updates,
            actor=proven_recipient(),
            resolve_updates=resolve_updates,
        )
        if result.get("details_updated"):
            self._schedule_embedding_refresh(old_id)
        return result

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
        normalized_tags: Optional[List[str]] = None

        for key, value in updates.items():
            if key in (
                "status",
                "resolved_at",
                "updated_at",
                "archived_at",
                "archive_reason",
                "severity",
                "type",
                "summary",
                "details",
                "confidence",
            ):
                set_clauses.append(f"{key} = ${param_idx}")
                if key in _TIMESTAMP_COLUMNS:
                    value = _coerce_timestamp(value)
                params.append(value)
                param_idx += 1
            elif key == "tags":
                # Normalize tags before storage
                tag_list = value if isinstance(value, list) else [value]
                normalized_tags = normalize_tags(tag_list)
                set_clauses.append(f"tags = ${param_idx}")
                params.append(normalized_tags)
                param_idx += 1
            elif key == "closure_class":
                set_clauses.append(f"closure_class = ${param_idx}")
                params.append(value)
                param_idx += 1
            elif key == "closure_evidence":
                set_clauses.append(f"closure_evidence = ${param_idx}")
                params.append(closure_evidence_to_json(value))
                param_idx += 1
            elif key == "provenance":
                set_clauses.append(f"provenance = ${param_idx}::jsonb")
                params.append(json.dumps(value) if value is not None else None)
                param_idx += 1

        self._last_update_error = None
        if not set_clauses and not superseded_by:
            return True  # Nothing to update

        from src.knowledge_notices import proven_recipient, set_notice_actor

        actor = proven_recipient()

        async def _sync_tags_in_tx(tx_conn: Any) -> None:
            if normalized_tags is None:
                return
            await tx_conn.execute(
                "DELETE FROM knowledge.discovery_tags WHERE discovery_id = $1",
                discovery_id,
            )
            if normalized_tags:
                await tx_conn.executemany(
                    """
                    INSERT INTO knowledge.discovery_tags (discovery_id, tag)
                    VALUES ($1, $2)
                    ON CONFLICT (discovery_id, tag) DO NOTHING
                    """,
                    [(discovery_id, tag) for tag in normalized_tags],
                )

        reopening_to_open = updates.get("status") == "open"
        retire_supersedes_sql = """
            UPDATE knowledge.discovery_edges
            SET metadata = COALESCE(metadata, '{}'::jsonb) || jsonb_build_object(
                'inactive_on_reopen', true,
                'reopened_at', now()::text,
                'reopened_by', COALESCE($2::text, 'unknown')
            )
            WHERE dst_id = $1
              AND edge_type = 'supersedes'
              AND NOT COALESCE((metadata->>'inactive_on_reopen')::boolean, false)
        """
        if not actor and not superseded_by and normalized_tags is None:
            query = f"""
                UPDATE knowledge.discoveries
                SET {', '.join(set_clauses)}
                WHERE id = $1
                RETURNING id
            """
            async with db.acquire() as conn:
                if reopening_to_open and hasattr(conn, "transaction"):
                    async with conn.transaction():
                        await acquire_supersedes_advisory_lock(conn)
                        result = await conn.fetchval(query, *params)
                        if result is not None:
                            await conn.execute(retire_supersedes_sql, discovery_id, actor)
                else:
                    result = await conn.fetchval(query, *params)
                    if result is not None and reopening_to_open and hasattr(conn, "execute"):
                        await conn.execute(retire_supersedes_sql, discovery_id, actor)
            if result is not None and ("summary" in updates or "details" in updates):
                self._schedule_embedding_refresh(discovery_id)
            return result is not None

        try:
            async with db.acquire() as conn:
                async with conn.transaction():
                    if superseded_by or reopening_to_open:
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
                    await _sync_tags_in_tx(conn)
                    if reopening_to_open:
                        await conn.execute(retire_supersedes_sql, discovery_id, actor)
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
        if "summary" in updates or "details" in updates:
            self._schedule_embedding_refresh(discovery_id)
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

            if where_sql:
                total_edges = int(
                    await conn.fetchval(
                        f"""
                        SELECT COUNT(*)
                        FROM knowledge.discovery_edges e
                        JOIN knowledge.discoveries d ON d.id = e.src_id
                        {where_sql.replace('epoch =', 'd.epoch =').replace('status !=', 'd.status !=')}
                        """,
                        *params,
                    )
                    or 0
                )
            else:
                total_edges = int(
                    await conn.fetchval("SELECT COUNT(*) FROM knowledge.discovery_edges")
                    or 0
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
            from src import local_embedding_model
            from src.embeddings import get_active_table_name

            covered_clauses = list(clauses)
            covered_params = list(params)
            if local_embedding_model.local_runtime_active():
                embed_table = "core.discovery_embeddings"
                covered_params.append(local_embedding_model.VECTOR_LABEL)
                covered_clauses.append(
                    f"id IN (SELECT discovery_id FROM {embed_table} WHERE model_name = ${len(covered_params)})"
                )
            else:
                embed_table = get_active_table_name()
                covered_clauses.append(
                    f"id IN (SELECT discovery_id FROM {embed_table})"
                )
            covered_where = " WHERE " + " AND ".join(covered_clauses)
            async with db.acquire() as conn:
                with_embeddings = await conn.fetchval(
                    f"SELECT COUNT(*) FROM knowledge.discoveries{covered_where}",
                    *covered_params,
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
            if local_embedding_model.local_runtime_active():
                embedding_coverage["model_name"] = local_embedding_model.VECTOR_LABEL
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
            "total_edges": total_edges,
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
            archived_at=d.get('archived_at'),
            archive_reason=d.get('archive_reason'),
            confidence=d.get('confidence'),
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
