"""Pure-NumPy local semantic search over PostgreSQL.

Runs ``all-MiniLM-L6-v2`` directly through NumPy (no PyTorch, no Apache AGE,
no ``pgvector`` required). Works on both extension-free PostgreSQL databases
(where ``core.discovery_embeddings.embedding`` is ``real[]``) and existing
``pgvector`` databases (where ``embedding`` is ``vector(384)``).

Selected when ``local_embedding_model.local_runtime_selected()`` is true
(``UNITARES_EMBEDDING_RUNTIME=numpy``).
"""

from __future__ import annotations

import asyncio
import itertools
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

import numpy as np

from src import local_embedding_model
from src.knowledge_graph import normalize_tags
from src.logging_utils import get_logger
from src.mcp_handlers.knowledge.limits import EMBED_DETAILS_WINDOW
from src.storage.knowledge_graph_postgres import KnowledgeGraphPostgres

logger = get_logger(__name__)

TABLE = "core.discovery_embeddings"
BACKFILL_BATCH = 16
RETRY_DELAYS_S = (2, 10, 60, 300)  # The last one repeats.
_VECTOR_REFRESH_MIN_INTERVAL_SECONDS = 5.0
_monotonic = time.monotonic


def _text(summary: Optional[str], details: Optional[str]) -> str:
    """What is embedded: the same text the pgvector path embeds."""
    return f"{summary or ''}\n{details[:EMBED_DETAILS_WINDOW] if details else ''}"


def _decode_vector(raw: Any) -> Optional[np.ndarray]:
    """Decode either a ``real[]`` sequence or a ``pgvector`` text literal."""
    if raw is None:
        return None
    if isinstance(raw, str):
        vec = np.fromstring(raw.strip("[]"), sep=",", dtype=np.float32)
        return vec if vec.size > 0 else None
    vec = np.asarray(raw, dtype=np.float32)
    return vec if vec.size > 0 else None


def _row_updated_at(row: Any) -> Optional[datetime]:
    """Read ``updated_at`` from an asyncpg Record or dict safely."""
    if isinstance(row, dict):
        return row.get("updated_at")
    return row["updated_at"] if "updated_at" in row.keys() else None


class KnowledgeGraphLocalSearch(KnowledgeGraphPostgres):
    """The unified PostgreSQL backend using pure-NumPy in-memory vectors."""

    # Words are fused in however long the question is: MiniLM truncates at
    # 256 tokens, so FTS RRF covers exact identifiers and longer technical text.
    fuses_long_queries = True

    def __init__(
        self,
        *,
        refresh_interval_seconds: float = _VECTOR_REFRESH_MIN_INTERVAL_SECONDS,
    ) -> None:
        super().__init__()
        self._vectors: Dict[str, np.ndarray] = {}
        self._vector_revisions: Dict[str, Optional[datetime]] = {}
        self._missed: set[str] = set()  # Findings whose last refresh failed.
        self._catching_up = False
        self._column_is_vector: Optional[bool] = None
        self._refresh_interval_seconds: float = max(0.0, float(refresh_interval_seconds))
        self._last_refresh_monotonic: Optional[float] = None

    async def load(self) -> None:
        await super().load()
        from src.background_tasks import create_tracked_task

        create_tracked_task(self._bring_vectors_up(), name="kg_local_search")

    # --- keeping vectors ------------------------------------------------------

    async def _embedding_column_is_vector(self, conn: Any) -> bool:
        """Detect whether ``core.discovery_embeddings.embedding`` is pgvector or real[]."""
        if self._column_is_vector is not None:
            return self._column_is_vector
        try:
            udt = await conn.fetchval(
                """
                SELECT udt_name
                FROM information_schema.columns
                WHERE table_schema = 'core'
                  AND table_name = 'discovery_embeddings'
                  AND column_name = 'embedding'
                """
            )
            self._column_is_vector = (udt == "vector")
        except Exception:
            self._column_is_vector = False
        return self._column_is_vector

    async def _bring_vectors_up(self) -> None:
        """Get the model, read stored vectors, then embed what has none yet.

        Covers findings saved while the model was still downloading, brought
        over from the trial, or saved by a version without this search.
        """
        await local_embedding_model.prepare_with_retries()
        await self._catch_up()

    async def _catch_up(self) -> None:
        """Read and add vectors until none is missing; one of these runs at a time."""
        if self._catching_up:
            return
        self._catching_up = True
        try:
            for delay in itertools.chain(RETRY_DELAYS_S, itertools.repeat(RETRY_DELAYS_S[-1])):
                try:
                    await self._read_stored()
                    await self._backfill()
                    if not self._missed:
                        return
                    problem = f"no vector for {len(self._missed)} finding(s)"
                except Exception as exc:  # noqa: BLE001 - words still find findings
                    problem = str(exc)
                logger.warning("Search by meaning may miss findings: %s; trying again in %d s", problem, delay)
                await asyncio.sleep(delay)
        finally:
            self._catching_up = False

    async def _read_stored(self) -> None:
        db = await self._get_db()
        async with db.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT discovery_id, embedding, updated_at FROM {TABLE} WHERE model_name = $1",
                local_embedding_model.VECTOR_LABEL,
            )
        for row in rows:
            vec = _decode_vector(row["embedding"])
            if vec is not None:
                did = row["discovery_id"]
                if did not in self._vectors:
                    self._vectors[did] = vec
                    self._vector_revisions[did] = _row_updated_at(row)

    async def _refresh_vectors_from_db(self, *, force: bool = True) -> None:
        """Diff per-ID ``(discovery_id, updated_at)`` metadata and fetch changed vectors.

        Step 1 reads only lightweight ``(discovery_id, updated_at)`` pairs (zero
        vector payload transferred when nothing changed), drops IDs deleted from
        PostgreSQL, and identifies any missing or revision-changed IDs (immune
        to out-of-order embedding completion across processes). Step 2 fetches
        embeddings only for those stale/missing IDs. Strictly non-fatal: any DB
        error falls back to cached ``self._vectors``.

        When called from ``semantic_search`` with ``force=False``, skips the
        metadata query if a refresh succeeded within
        ``self._refresh_interval_seconds`` (default 5s) so burst queries do not
        repeatedly scan ``core.discovery_embeddings``. Cold loads
        (``_last_refresh_monotonic is None``) and direct ``force=True`` calls
        always refresh.
        """
        if (
            not force
            and self._last_refresh_monotonic is not None
            and self._refresh_interval_seconds > 0.0
            and (_monotonic() - self._last_refresh_monotonic) < self._refresh_interval_seconds
        ):
            return
        try:
            db = await self._get_db()
            async with db.acquire() as conn:
                meta_rows = await conn.fetch(
                    f"SELECT discovery_id, updated_at FROM {TABLE} WHERE model_name = $1",
                    local_embedding_model.VECTOR_LABEL,
                )
                db_revs: Dict[str, Optional[datetime]] = {
                    row["discovery_id"]: _row_updated_at(row)
                    for row in meta_rows
                }
                stale_ids = [
                    did
                    for did, rev in db_revs.items()
                    if did not in self._vectors
                    or self._vector_revisions.get(did) != rev
                ]
                for did in [k for k in list(self._vectors) if k not in db_revs]:
                    self._vectors.pop(did, None)
                    self._vector_revisions.pop(did, None)
                if not stale_ids:
                    self._last_refresh_monotonic = _monotonic()
                    return
                vec_rows = await conn.fetch(
                    f"""
                    SELECT discovery_id, embedding, updated_at
                    FROM {TABLE}
                    WHERE model_name = $1
                      AND discovery_id = ANY($2::text[])
                    """,
                    local_embedding_model.VECTOR_LABEL,
                    stale_ids,
                )
            for row in vec_rows:
                vec = _decode_vector(row["embedding"])
                if vec is not None:
                    did = row["discovery_id"]
                    self._vectors[did] = vec
                    self._vector_revisions[did] = _row_updated_at(row)
            self._last_refresh_monotonic = _monotonic()
        except Exception as exc:  # noqa: BLE001 - search falls back to cached vectors
            logger.debug("Incremental vector refresh failed; using cached vectors: %s", exc)

    async def _backfill(self) -> None:
        db = await self._get_db()
        done, after = 0, ""
        while ids := await db.kg_ids_needing_vector(
            local_embedding_model.VECTOR_LABEL, after=after, limit=BACKFILL_BATCH
        ):
            after = ids[-1]
            self._missed.difference_update(ids)
            for found in ids:
                # Through the per-finding queue, so an edit made meanwhile wins.
                self._schedule_embedding_refresh(found)
            while self._embedding_refresh_running.intersection(ids):
                await asyncio.sleep(0.02)
            done += len(ids) - len(self._missed.intersection(ids))
        if done:
            logger.info("Search by meaning: added %d finding(s)", done)

    async def _refresh_embedding(
        self, discovery_id: str, *, initial_discovery: Optional[Any] = None, op: str = "refresh"
    ) -> None:
        """Embed the finding's current text and save the vector with its revision.

        ``updated_at`` holds that revision, not the time of saving: an edit
        made meanwhile then always leaves a mismatch for the backfill to find.
        """
        if not local_embedding_model.ready():
            return  # The backfill picks it up once the model is here.
        try:
            db = await self._get_db()
            row = await db.kg_text_revision(discovery_id)
            if row is None:
                self._missed.discard(discovery_id)
                return
            model = local_embedding_model.get_model()
            vector = await asyncio.to_thread(model.encode, _text(row["summary"], row["details"]))
            async with db.acquire() as conn:
                if await self._embedding_column_is_vector(conn):
                    vec_param: Any = "[" + ",".join(f"{x:.7g}" for x in vector.tolist()) + "]"
                    cast = "$2::vector"
                else:
                    vec_param = vector.tolist()
                    cast = "$2::real[]"
                # DELETE + INSERT inside one transaction instead of ON CONFLICT DO UPDATE:
                # pgvector installs carry trg_discovery_embeddings_updated_at (BEFORE UPDATE),
                # which overwrites updated_at with now() and would make kg_ids_needing_vector()
                # treat the stored discovery revision as perpetually stale.
                async with conn.transaction():
                    await conn.execute(
                        f"DELETE FROM {TABLE} WHERE discovery_id = $1",
                        discovery_id,
                    )
                    await conn.execute(
                        f"""
                        INSERT INTO {TABLE} (discovery_id, embedding, model_name, updated_at)
                        VALUES ($1, {cast}, $3, $4)
                        """,
                        discovery_id,
                        vec_param,
                        local_embedding_model.VECTOR_LABEL,
                        row["revision"],
                    )
            self._vectors[discovery_id] = vector
            self._vector_revisions[discovery_id] = row["revision"]
            self._missed.discard(discovery_id)
        except Exception as exc:  # noqa: BLE001 - the saved finding stands
            logger.warning("No vector for %s (%s) yet: %s", discovery_id, op, exc)
            self._missed.add(discovery_id)
            if not self._catching_up:
                from src.background_tasks import create_tracked_task

                create_tracked_task(self._catch_up(), name="kg_local_search")

    # --- searching ------------------------------------------------------------

    def supports_semantic_search(self) -> bool:
        """True: local search manages its own pure-NumPy runtime."""
        return True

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
        """Same contract as KnowledgeGraphPostgres.semantic_search, returning
        ``([], {"error": ...})`` while the local model is not yet ready."""
        if not local_embedding_model.ready():
            return [], {"error": "embeddings_unavailable", "message": local_embedding_model.state()}
        floor = 0.3 if min_similarity is None else min_similarity
        filters = filters or {}
        db = await self._get_db()
        allowed = await db.kg_ids_matching(
            agent_id=filters.get("agent_id") or agent_id,
            tags=normalize_tags(tags) if tags else None,
            created_after=created_after,
            created_before=created_before,
            filters=filters,
        )
        if not allowed:
            return []
        await self._refresh_vectors_from_db(force=False)
        snapshot = [
            (found, vec)
            for found, vec in list(self._vectors.items())
            if found in allowed
        ]
        if not snapshot:
            return []

        # More than asked for, because links, age and status reorder them below.
        candidates = len(snapshot) if exclude_orphans else max(4 * limit, 100)

        def rank() -> List[tuple[str, float]]:
            wanted = local_embedding_model.get_model().encode(query)
            scores = np.stack([vec for _, vec in snapshot]) @ wanted
            best = np.argsort(-scores, kind="stable")[:candidates]
            return [(snapshot[i][0], float(scores[i])) for i in best if scores[i] >= floor]

        try:
            scored = await asyncio.to_thread(rank)
        except Exception as exc:  # noqa: BLE001 - the caller goes on with words
            logger.warning("Search by meaning failed for one query: %s", exc)
            return [], {"error": "embeddings_failed", "message": f"the search model failed: {exc}"}
        rows = await db.kg_get_discoveries_by_ids([found for found, _ in scored])
        return await self._blend_with_connectivity(
            [(self._dict_to_discovery(rows[found]), score) for found, score in scored if rows.get(found)],
            connectivity_weight=connectivity_weight,
            exclude_orphans=exclude_orphans,
            limit=limit,
            temporal_decay=temporal_decay,
            half_life_days=half_life_days,
            status_weight=status_weight,
        )
