"""Search by meaning for the install that brings its own database.

That PostgreSQL runs without extensions: no AGE, and no pgvector, whose bundled
x86 build crashes on processors without AVX-512 (src/local_install.py). So the
vectors sit in core.discovery_embeddings as plain ``real[]`` and are compared
here, in memory. One server is the only writer, so memory and table agree.

Used only when ``local_embedding_model.local_runtime_selected()``; every other install keeps the
backend it chose.
"""

from __future__ import annotations

import asyncio
import itertools
import math
from datetime import datetime
from typing import Any, Dict, List, Optional

import numpy as np

from src import local_embedding_model
from src.knowledge_graph import DiscoveryNode, normalize_tags
from src.logging_utils import get_logger
from src.mcp_handlers.knowledge.limits import EMBED_DETAILS_WINDOW
from src.storage.knowledge_graph_age import KnowledgeGraphAGE
from src.storage.knowledge_graph_postgres import KnowledgeGraphPostgres

logger = get_logger(__name__)

TABLE = "core.discovery_embeddings"
BACKFILL_BATCH = 16
RETRY_DELAYS_S = (2, 10, 60, 300)  # The last one repeats.


def _text(summary: Optional[str], details: Optional[str]) -> str:
    """What is embedded: the same text the AGE backend embeds."""
    return f"{summary or ''}\n{details[:EMBED_DETAILS_WINDOW] if details else ''}"


class KnowledgeGraphLocalSearch(KnowledgeGraphPostgres):
    """The PostgreSQL backend plus ``semantic_search`` over in-memory vectors."""

    # Ranking and refresh scheduling are the AGE backend's own code, so the two
    # order the same findings the same way. None of them touches the graph; if
    # the AGE backend ever goes, they move here first.
    STATUS_MULTIPLIERS = KnowledgeGraphAGE.STATUS_MULTIPLIERS
    _blend_with_connectivity = KnowledgeGraphAGE._blend_with_connectivity
    _schedule_embedding_refresh = KnowledgeGraphAGE._schedule_embedding_refresh
    _run_embedding_refresh = KnowledgeGraphAGE._run_embedding_refresh

    # Words are fused in however long the question is: this database is small,
    # and a long question may hold the one error code that matters.
    fuses_long_queries = True

    def __init__(self) -> None:
        super().__init__()
        self._embedding_refresh_running: set[str] = set()
        self._embedding_refresh_again: set[str] = set()
        self._vectors: Dict[str, np.ndarray] = {}
        self._missed: set[str] = set()  # Findings whose last refresh failed.
        self._catching_up = False

    async def load(self) -> None:
        await super().load()
        from src.background_tasks import create_tracked_task

        create_tracked_task(self._bring_vectors_up(), name="kg_local_search")

    # --- keeping vectors ------------------------------------------------------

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
                f"SELECT discovery_id, embedding FROM {TABLE} WHERE model_name = $1",
                local_embedding_model.VECTOR_LABEL,
            )
        for row in rows:
            self._vectors.setdefault(row["discovery_id"], np.asarray(row["embedding"], np.float32))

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
                await conn.execute(
                    f"""
                    INSERT INTO {TABLE} (discovery_id, embedding, model_name, updated_at)
                    VALUES ($1, $2::real[], $3, $4)
                    ON CONFLICT (discovery_id) DO UPDATE SET
                        embedding = EXCLUDED.embedding,
                        model_name = EXCLUDED.model_name,
                        updated_at = EXCLUDED.updated_at
                    """,
                    discovery_id, vector.tolist(), local_embedding_model.VECTOR_LABEL, row["revision"],
                )
            self._vectors[discovery_id] = vector
            self._missed.discard(discovery_id)
        except Exception as exc:  # noqa: BLE001 - the saved finding stands
            logger.warning("No vector for %s (%s) yet: %s", discovery_id, op, exc)
            self._missed.add(discovery_id)
            if not self._catching_up:
                from src.background_tasks import create_tracked_task

                create_tracked_task(self._catch_up(), name="kg_local_search")

    async def add_discovery(self, discovery: DiscoveryNode, *, must_be_new: bool = False) -> None:
        await super().add_discovery(discovery, must_be_new=must_be_new)
        self._schedule_embedding_refresh(discovery.id, op="store")

    async def update_discovery(self, discovery_id: str, updates: Dict[str, Any]) -> bool:
        updated = await super().update_discovery(discovery_id, updates)
        if updated and ("summary" in updates or "details" in updates):
            self._schedule_embedding_refresh(discovery_id)
        return updated

    async def supersede_discovery_atomic(
        self, new_id: str, old_id: str, status_updates: Dict[str, Any], *, resolve_updates: Optional[Any] = None
    ) -> Dict[str, Any]:
        result = await super().supersede_discovery_atomic(
            new_id, old_id, status_updates, resolve_updates=resolve_updates
        )
        if result.get("details_updated"):  # Closing notes are added to the details.
            self._schedule_embedding_refresh(old_id)
        return result

    # --- searching ------------------------------------------------------------

    async def get_connectivity_scores_batch(self, discovery_ids: List[str]) -> Dict[str, float]:
        """The AGE backend's score, counted from the findings' own link columns."""
        if not discovery_ids:
            return {}
        db = await self._get_db()
        rows = await db.kg_link_counts(discovery_ids)
        return {
            row["id"]: min(
                1.0,
                math.log1p(min(row["related"] + 2 * row["responds"], 50)) / math.log1p(100)
                * 0.5 ** row["superseded"],
            )
            for row in rows
        }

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
        """Same contract as KnowledgeGraphAGE.semantic_search, including the
        ``([], {"error": ...})`` reply while the model is not there."""
        if not local_embedding_model.ready():
            return [], {"error": "embeddings_unavailable", "message": local_embedding_model.state()}
        floor = 0.3 if min_similarity is None else min_similarity
        filters = filters or {}
        db = await self._get_db()
        allowed = await db.kg_ids_matching(
            agent_id=filters.get("agent_id") or agent_id,
            tags=normalize_tags(tags) if tags else None,
            created_after=created_after, created_before=created_before, filters=filters,
        )
        ids = [found for found in list(self._vectors) if found in allowed]
        if not ids:
            return []

        # More than asked for, because links, age and status reorder them below.
        candidates = len(ids) if exclude_orphans else max(4 * limit, 100)

        def rank() -> List[tuple[str, float]]:
            wanted = local_embedding_model.get_model().encode(query)
            scores = np.stack([self._vectors[found] for found in ids]) @ wanted
            best = np.argsort(-scores, kind="stable")[:candidates]
            return [(ids[i], float(scores[i])) for i in best if scores[i] >= floor]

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
