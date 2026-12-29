"""Search by meaning on the install's own database, with a stand-in model."""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path

import numpy as np
import pytest

from src import embeddings, local_embedding_model, local_install
from src import knowledge_graph as kg
from src.knowledge_graph import DiscoveryNode, ResponseTo
from src.storage import knowledge_graph_local_search as local

SQL = Path(__file__).resolve().parents[1] / "db" / "postgres"
MEANINGS = (("login", "signed out", "cookie"), ("database", "connection", "pool"), ("clock", "daylight"))


class FakeModel:
    """One axis per meaning, so words that differ can still be close."""

    def encode(self, text, **_):
        vector = np.array([sum(w in text.lower() for w in words) for words in MEANINGS] + [0.01], np.float32)
        return vector / np.linalg.norm(vector)


@pytest.fixture
def selected(monkeypatch):
    monkeypatch.setenv("UNITARES_EMBEDDED_DATABASE", "1")
    monkeypatch.setenv(local_embedding_model.RUNTIME_ENV, "numpy")
    monkeypatch.setattr(local_embedding_model, "_model", None)


@pytest.mark.parametrize(("embedded", "runtime", "expected_local", "expected_semantic"), [
    ("1", "numpy", True, True),
    ("1", "none", False, False),
    ("", "numpy", True, True),
    ("", "none", False, False),
    ("", "", False, True),
])
def test_runtime_switch_selects_local_or_unified_semantic_search(
    monkeypatch, embedded, runtime, expected_local, expected_semantic
):
    monkeypatch.setenv("UNITARES_EMBEDDED_DATABASE", embedded)
    monkeypatch.setenv(local_embedding_model.RUNTIME_ENV, runtime)
    monkeypatch.setenv("UNITARES_KNOWLEDGE_BACKEND", "postgres")
    assert local_embedding_model.local_runtime_selected() is expected_local
    assert kg.backend_supports_semantic_search() is expected_semantic


@pytest.mark.asyncio
@pytest.mark.parametrize(("runtime", "store"), [
    ("numpy", "KnowledgeGraphLocalSearch"), ("none", "KnowledgeGraphPostgres"),
])
async def test_the_switch_picks_the_store_and_opening_it_starts_the_model(selected, monkeypatch, runtime, store):
    import asyncio

    monkeypatch.setenv(local_embedding_model.RUNTIME_ENV, runtime)
    monkeypatch.setenv("UNITARES_KNOWLEDGE_BACKEND", "postgres")
    monkeypatch.setattr(kg, "_graph_instance", None)
    monkeypatch.setattr(kg, "_graph_lock", None)
    started = []

    async def nothing(self):
        return None

    async def start(self):
        started.append(1)

    monkeypatch.setattr(local.KnowledgeGraphPostgres, "load", nothing)
    monkeypatch.setattr(local.KnowledgeGraphLocalSearch, "_bring_vectors_up", start)
    assert type(await kg.get_knowledge_graph()).__name__ == store
    await asyncio.sleep(0)
    assert len(started) == (runtime == "numpy")


@pytest.mark.asyncio
@pytest.mark.parametrize("failing", ["_read_stored", "_backfill"])
async def test_a_database_error_at_the_start_is_tried_again(selected, monkeypatch, failing):
    import asyncio

    done = []

    def step(name):
        async def run(self):
            done.append(name)
            if name == failing and done.count(name) < 3:
                raise OSError("database busy")
        return run

    async def ready():
        return None

    async def no_wait(_seconds):
        return None

    for name in ("_read_stored", "_backfill"):
        monkeypatch.setattr(local.KnowledgeGraphLocalSearch, name, step(name))
    monkeypatch.setattr(local_embedding_model, "prepare_with_retries", ready)
    monkeypatch.setattr(asyncio, "sleep", no_wait)
    await local.KnowledgeGraphLocalSearch()._bring_vectors_up()
    assert done.count(failing) == 3 and done[-2:] == ["_read_stored", "_backfill"]


@pytest.mark.asyncio
async def test_before_the_model_arrives_the_reply_says_so(selected, monkeypatch):
    monkeypatch.setattr(local_embedding_model, "_state", "downloading")
    assert embeddings.embeddings_available() is False
    found, why = await local.KnowledgeGraphLocalSearch().semantic_search("anything")
    assert found == [] and why == {"error": "embeddings_unavailable", "message": "downloading"}


@pytest.mark.asyncio
async def test_the_shared_embedding_service_uses_the_same_model(selected, monkeypatch):
    service = embeddings.EmbeddingsService()
    assert service.is_available() is False
    monkeypatch.setattr(local_embedding_model, "_model", FakeModel())
    assert service.is_available() is True
    assert await service.embed("login") == FakeModel().encode("login").tolist()


@pytest.mark.asyncio
async def test_switched_off_means_no_other_model_steps_in(selected, monkeypatch):
    monkeypatch.setenv(local_embedding_model.RUNTIME_ENV, "none")
    monkeypatch.setattr(embeddings, "SENTENCE_TRANSFORMERS_AVAILABLE", True)
    service = embeddings.EmbeddingsService()
    assert embeddings.embeddings_available() is False and service.is_available() is False
    with pytest.raises(RuntimeError, match="not ready"):
        await service.embed("login")


@pytest.fixture
def database_url():
    pgserver = pytest.importorskip("pixeltable_pgserver")
    home = Path(tempfile.mkdtemp(prefix="uls", dir="/tmp"))
    server = pgserver.get_server(home / "database")
    try:
        local_install.prepare_database(server, SQL, home)
        yield server.get_uri(local_install.DATABASE)
    finally:
        server.cleanup()
        shutil.rmtree(home, ignore_errors=True)


def _finding(number, summary, **fields):
    return DiscoveryNode(
        id=f"2026-12-0{number}T00:00:00+00:00", agent_id=fields.pop("agent_id", "a"),
        type="insight", summary=summary, details="", **fields,
    )


@pytest.mark.asyncio
async def test_findings_are_found_by_meaning_filtered_updated_and_backfilled(selected, monkeypatch, database_url):
    import asyncio

    import asyncpg

    from src.db.mixins.knowledge_graph import KnowledgeGraphMixin

    pool = await asyncpg.create_pool(database_url, min_size=1, max_size=4)

    class Db(KnowledgeGraphMixin):
        _pool = pool

        def acquire(self):
            return pool.acquire()

    async def settled(graph):
        while graph._embedding_refresh_running:
            await asyncio.sleep(0.01)

    async def search(graph, query, **kwargs):
        found = await graph.semantic_search(
            query, connectivity_weight=0.0, temporal_decay=False, status_weight=False, **kwargs
        )
        return [node.summary for node, _ in found]

    monkeypatch.setattr(local.KnowledgeGraphPostgres, "add_discovery", _add_without_budget)
    try:
        graph = local.KnowledgeGraphLocalSearch()
        graph._db = Db()
        # Saved while the model is still downloading: kept, without a vector.
        await graph.add_discovery(_finding(1, "Login cookies vanish", tags=["auth"]))
        await settled(graph)
        assert graph._vectors == {}

        monkeypatch.setattr(local_embedding_model, "_model", FakeModel())
        await graph._bring_vectors_up()
        assert await search(graph, "people get signed out") == ["Login cookies vanish"]

        await graph.add_discovery(_finding(2, "Database pool exhausted", agent_id="b"))
        await graph.add_discovery(_finding(
            3, "Clock change", response_to=ResponseTo(discovery_id=_finding(2, "").id, response_type="extend"),
        ))
        await settled(graph)
        assert await search(graph, "connection refused") == ["Database pool exhausted"]
        assert await search(graph, "connection refused", filters={"agent_id": "a"}) == []
        assert await search(graph, "signed out", tags=["auth"]) == ["Login cookies vanish"]
        assert await search(graph, "signed out", tags=["other"]) == []
        scores = await graph.get_connectivity_scores_batch([_finding(2, "").id, _finding(3, "").id])
        assert scores[_finding(2, "").id] > scores[_finding(3, "").id] == 0

        # Links count before the list is cut: the one linked finding is not the closest.
        linked = await graph.semantic_search(
            "login cookie database", limit=1, min_similarity=0.0, exclude_orphans=True, temporal_decay=False,
        )
        assert [node.summary for node, _ in linked] == ["Database pool exhausted"]

        # An edit moves the finding; a status change can hide it.
        assert await graph.update_discovery(_finding(3, "").id, {"summary": "Login broke"})
        await settled(graph)
        assert set(await search(graph, "signed out")) == {"Login cookies vanish", "Login broke"}
        assert await graph.update_discovery(_finding(1, "").id, {"status": "archived"})
        assert await search(graph, "signed out", filters={"exclude_archived": True}) == ["Login broke"]

        # Closing notes on a replaced finding are searched too, and so are details.
        replaced = await graph.supersede_discovery_atomic(
            _finding(3, "").id, _finding(2, "").id, {"status": "superseded", "details": "daylight"},
        )
        assert replaced["details_updated"]
        await settled(graph)
        assert "Database pool exhausted" in await search(graph, "clock")
        assert await graph.update_discovery(_finding(3, "").id, {"summary": "Other", "details": "pool"})
        await settled(graph)
        assert "Other" in await search(graph, "connection refused")

        # A vector that could not be saved is tried again, after an edit and in the backfill.
        class FailsOnce(FakeModel):
            left = 1

            def encode(self, text, **_):
                if FailsOnce.left and "\n" in text:  # A finding, not a question.
                    FailsOnce.left -= 1
                    raise OSError("disk full for a moment")
                return super().encode(text)

        monkeypatch.setattr(local, "RETRY_DELAYS_S", (0,))
        monkeypatch.setattr(local_embedding_model, "_model", FailsOnce())
        assert await graph.update_discovery(_finding(3, "").id, {"summary": "Cookie jar", "details": ""})
        async with asyncio.timeout(10):
            while "Cookie jar" not in await search(graph, "signed out"):
                await asyncio.sleep(0.01)
        FailsOnce.left = 1
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM core.discovery_embeddings")
        restarted = local.KnowledgeGraphLocalSearch()
        restarted._db = graph._db
        async with asyncio.timeout(10):
            await restarted._bring_vectors_up()
        assert len(restarted._vectors) == 3 and not restarted._missed

        # An edit that lands while its old text is being embedded, before a stop:
        # the vector saved last is of the old text, and the next start repairs it.
        class EditsMeanwhile(FakeModel):
            def encode(self, text, **_):
                asyncio.run_coroutine_threadsafe(edit(), loop).result(10)
                return super().encode(text)

        async def edit():
            async with pool.acquire() as conn:
                await conn.execute(
                    "UPDATE knowledge.discoveries SET summary = 'Daylight' WHERE id = $1", _finding(3, "").id)

        loop = asyncio.get_running_loop()
        monkeypatch.setattr(local_embedding_model, "_model", EditsMeanwhile())
        await graph._refresh_embedding(_finding(3, "").id)
        monkeypatch.setattr(local_embedding_model, "_model", FakeModel())
        repaired = local.KnowledgeGraphLocalSearch()
        repaired._db = graph._db
        await repaired._bring_vectors_up()
        assert await search(repaired, "clock") != [] and "Daylight" in await search(repaired, "clock")

        # An edit made while there was no model is caught up with at the next start.
        monkeypatch.setattr(local_embedding_model, "_model", None)
        assert await graph.update_discovery(_finding(3, "").id, {"summary": "Clock", "details": ""})
        await settled(graph)
        monkeypatch.setattr(local_embedding_model, "_model", FakeModel())
        again = local.KnowledgeGraphLocalSearch()
        again._db = graph._db
        await again._bring_vectors_up()
        assert len(again._vectors) == 3
        assert "Clock" in await search(again, "daylight")

        # A model that fails on one question leaves the caller to go on with words.
        monkeypatch.setattr(FakeModel, "encode", lambda self, text, **_: 1 / 0)
        found, why = await again.semantic_search("clock")
        assert found == [] and why["error"] == "embeddings_failed"
    finally:
        await pool.close()


async def _add_without_budget(self, discovery, *, must_be_new=False):
    """The store without the hourly budget, which needs tables from the full backend."""
    await (await self._get_db()).kg_add_discovery(discovery, must_be_new=must_be_new)
    self._schedule_embedding_refresh(discovery.id, initial_discovery=discovery, op="store")


@pytest.mark.asyncio
async def test_local_search_incremental_refresh_picks_up_cross_process_inserts_and_edits(
    selected, monkeypatch
):
    """Process A's KnowledgeGraphLocalSearch must diff per-ID (discovery_id,
    updated_at) metadata so newly inserted, edited, out-of-order
    (d1@T0 -> d2@T2 -> d1@T1), backfilled, and deleted vectors from Process B
    are synchronized without transferring unchanged vectors or restarting."""
    from contextlib import asynccontextmanager
    from datetime import datetime, timedelta, timezone

    monkeypatch.setattr(local_embedding_model, "_model", FakeModel())
    model = FakeModel()
    t0 = datetime(2026, 12, 28, 12, 0, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(seconds=10)
    t2 = t0 + timedelta(seconds=20)
    t_old = t0 - timedelta(days=2)

    # Shared backing store representing PostgreSQL across Process A and Process B.
    discoveries = {
        "d1": {
            "id": "d1",
            "agent_id": "a",
            "type": "insight",
            "summary": "Login cookies vanish",
            "details": "",
            "status": "open",
            "severity": "low",
            "tags": [],
            "timestamp": t0.isoformat(),
        },
    }
    embeddings_table = {
        "d1": {
            "discovery_id": "d1",
            "embedding": model.encode("Login cookies vanish\n").tolist(),
            "model_name": local_embedding_model.VECTOR_LABEL,
            "updated_at": t0,
        },
    }
    raise_on_refresh = False
    vector_fetches: list[list[str]] = []

    class _SharedConn:
        async def fetch(self, sql, *args):
            if raise_on_refresh and "SELECT discovery_id, updated_at" in sql:
                raise RuntimeError("transient connection hiccup")
            model_name = args[0]
            if "SELECT discovery_id, updated_at" in sql and "embedding" not in sql:
                return [
                    {"discovery_id": row["discovery_id"], "updated_at": row["updated_at"]}
                    for row in embeddings_table.values()
                    if row["model_name"] == model_name
                ]
            if "discovery_id = ANY($2::text[])" in sql:
                wanted = list(args[1])
                vector_fetches.append(sorted(wanted))
                wanted_set = set(wanted)
                return [
                    row
                    for row in embeddings_table.values()
                    if row["model_name"] == model_name and row["discovery_id"] in wanted_set
                ]
            return [
                row for row in embeddings_table.values() if row["model_name"] == model_name
            ]

    class _SharedDb:
        @asynccontextmanager
        async def acquire(self):
            yield _SharedConn()

        async def kg_ids_matching(self, **kwargs):
            return set(discoveries.keys())

        async def kg_get_discoveries_by_ids(self, ids):
            return {did: discoveries[did] for did in ids if did in discoveries}

    graph_a = local.KnowledgeGraphLocalSearch(refresh_interval_seconds=0.0)
    graph_a._db = _SharedDb()
    await graph_a._read_stored()
    assert graph_a._vector_revisions == {"d1": t0}

    async def search_summaries(query: str) -> list[str]:
        res = await graph_a.semantic_search(
            query, connectivity_weight=0.0, temporal_decay=False, status_weight=False
        )
        return [node.summary for node, _ in res]

    # Steady state: nothing changed -> zero vector fetches!
    assert await search_summaries("signed out") == ["Login cookies vanish"]
    assert vector_fetches == []

    # Out-of-order sequence: d2@T2 finishes embedding FIRST (higher revision T2).
    discoveries["d2"] = {
        "id": "d2",
        "agent_id": "b",
        "type": "insight",
        "summary": "Database pool exhausted",
        "details": "",
        "status": "open",
        "severity": "low",
        "tags": [],
        "timestamp": t2.isoformat(),
    }
    embeddings_table["d2"] = {
        "discovery_id": "d2",
        "embedding": model.encode("Database pool exhausted\n").tolist(),
        "model_name": local_embedding_model.VECTOR_LABEL,
        "updated_at": t2,
    }
    assert await search_summaries("connection refused") == ["Database pool exhausted"]
    assert vector_fetches == [["d2"]]
    assert graph_a._vector_revisions == {"d1": t0, "d2": t2}

    # Now d1's earlier edit at T1 (T1 < T2!) finishes embedding and lands in DB.
    # A high-water cursor at T2 would miss d1 forever; per-ID revision diff catches it!
    discoveries["d1"]["summary"] = "Daylight clock skew"
    embeddings_table["d1"] = {
        "discovery_id": "d1",
        "embedding": model.encode("Daylight clock skew\n").tolist(),
        "model_name": local_embedding_model.VECTOR_LABEL,
        "updated_at": t1,
    }
    assert await search_summaries("clock") == ["Daylight clock skew"]
    assert await search_summaries("signed out") == []
    assert vector_fetches == [["d2"], ["d1"]]
    assert graph_a._vector_revisions == {"d1": t1, "d2": t2}

    # Process B backfills an older discovery d0 whose revision t_old < t1 < t2.
    discoveries["d0"] = {
        "id": "d0",
        "agent_id": "b",
        "type": "insight",
        "summary": "Login cookie expired",
        "details": "",
        "status": "open",
        "severity": "low",
        "tags": [],
        "timestamp": t_old.isoformat(),
    }
    embeddings_table["d0"] = {
        "discovery_id": "d0",
        "embedding": model.encode("Login cookie expired\n").tolist(),
        "model_name": local_embedding_model.VECTOR_LABEL,
        "updated_at": t_old,
    }
    assert await search_summaries("signed out") == ["Login cookie expired"]
    assert vector_fetches == [["d2"], ["d1"], ["d0"]]

    # Deletion in PostgreSQL evicts stale vectors from Process A's in-memory cache.
    del embeddings_table["d0"]
    assert await search_summaries("signed out") == []
    assert "d0" not in graph_a._vectors and "d0" not in graph_a._vector_revisions

    # DB refresh failure is non-fatal and falls back to cached vectors.
    raise_on_refresh = True
    assert await search_summaries("connection refused") == ["Database pool exhausted"]


@pytest.mark.asyncio
async def test_semantic_search_survives_concurrent_vector_eviction_in_worker(monkeypatch):
    """Concurrent eviction from self._vectors while the worker thread encodes
    the query must NOT raise KeyError / embeddings_failed."""
    import asyncio
    import threading
    from contextlib import asynccontextmanager
    from datetime import datetime, timezone

    from src import local_embedding_model

    base_model = FakeModel()
    entered_encode = threading.Event()
    allow_finish = threading.Event()

    class _PausingModel:
        def encode(self, text: str):
            entered_encode.set()
            assert allow_finish.wait(timeout=5.0), "concurrent eviction did not run"
            return base_model.encode(text)

    monkeypatch.setattr(local_embedding_model, "ready", lambda: True)
    monkeypatch.setattr(local_embedding_model, "get_model", lambda: _PausingModel())

    now = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
    discoveries = {
        "d1": {
            "id": "d1",
            "agent_id": "a",
            "type": "insight",
            "summary": "Login cookies vanish",
            "details": "",
            "status": "open",
            "severity": "low",
            "tags": [],
            "timestamp": now.isoformat(),
        },
        "d2": {
            "id": "d2",
            "agent_id": "a",
            "type": "insight",
            "summary": "Database pool exhausted",
            "details": "",
            "status": "open",
            "severity": "low",
            "tags": [],
            "timestamp": now.isoformat(),
        },
    }
    embeddings_table = {
        "d1": {
            "discovery_id": "d1",
            "embedding": base_model.encode("Login cookies vanish\n").tolist(),
            "model_name": local_embedding_model.VECTOR_LABEL,
            "updated_at": now,
        },
        "d2": {
            "discovery_id": "d2",
            "embedding": base_model.encode("Database pool exhausted\n").tolist(),
            "model_name": local_embedding_model.VECTOR_LABEL,
            "updated_at": now,
        },
    }

    class _Conn:
        async def fetch(self, sql, *args):
            model_name = args[0]
            if "SELECT discovery_id, updated_at" in sql and "embedding" not in sql:
                return [
                    {"discovery_id": row["discovery_id"], "updated_at": row["updated_at"]}
                    for row in embeddings_table.values()
                    if row["model_name"] == model_name
                ]
            return [row for row in embeddings_table.values() if row["model_name"] == model_name]

    class _Db:
        @asynccontextmanager
        async def acquire(self):
            yield _Conn()

        async def kg_ids_matching(self, **kwargs):
            return set(discoveries.keys())

        async def kg_get_discoveries_by_ids(self, ids):
            return {did: discoveries[did] for did in ids if did in discoveries}

    graph = local.KnowledgeGraphLocalSearch()
    graph._db = _Db()
    await graph._read_stored()
    assert set(graph._vectors) == {"d1", "d2"}

    async def evict_while_encoding():
        await asyncio.to_thread(entered_encode.wait, 5.0)
        assert entered_encode.is_set()
        # Evict d1 from DB + in-memory cache via _refresh_vectors_from_db while
        # rank() is paused inside model.encode(query).
        del embeddings_table["d1"]
        await graph._refresh_vectors_from_db()
        assert "d1" not in graph._vectors
        allow_finish.set()

    search_task = asyncio.create_task(
        graph.semantic_search(
            "connection refused",
            connectivity_weight=0.0,
            temporal_decay=False,
            status_weight=False,
        )
    )
    evict_task = asyncio.create_task(evict_while_encoding())
    result, _ = await asyncio.gather(search_task, evict_task)

    assert isinstance(result, list), f"unexpected error tuple: {result!r}"
    assert [node.summary for node, _ in result] == ["Database pool exhausted"]


@pytest.mark.asyncio
async def test_semantic_search_throttles_vector_refresh_within_ttl_and_refreshes_after(monkeypatch):
    """semantic_search(force=False) refreshes on cold load, skips metadata
    scans during burst queries within refresh_interval_seconds, always
    refreshes on direct _refresh_vectors_from_db(force=True), and refreshes
    again once the interval elapses."""
    from contextlib import asynccontextmanager
    from datetime import datetime, timedelta, timezone

    from src import local_embedding_model

    model = FakeModel()
    monkeypatch.setattr(local_embedding_model, "_model", model)
    clock = [100.0]
    monkeypatch.setattr(local, "_monotonic", lambda: clock[0])

    t0 = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(seconds=10)
    discoveries = {
        "d1": {
            "id": "d1",
            "agent_id": "a",
            "type": "insight",
            "summary": "Login cookies vanish",
            "details": "",
            "status": "open",
            "severity": "low",
            "tags": [],
            "timestamp": t0.isoformat(),
        },
    }
    embeddings_table = {
        "d1": {
            "discovery_id": "d1",
            "embedding": model.encode("Login cookies vanish\n").tolist(),
            "model_name": local_embedding_model.VECTOR_LABEL,
            "updated_at": t0,
        },
    }
    meta_scans = 0

    class _Conn:
        async def fetch(self, sql, *args):
            nonlocal meta_scans
            model_name = args[0]
            if "SELECT discovery_id, updated_at FROM" in sql:
                meta_scans += 1
                return [
                    {"discovery_id": row["discovery_id"], "updated_at": row["updated_at"]}
                    for row in embeddings_table.values()
                    if row["model_name"] == model_name
                ]
            if "discovery_id = ANY($2::text[])" in sql:
                wanted = set(args[1])
                return [
                    row
                    for row in embeddings_table.values()
                    if row["model_name"] == model_name and row["discovery_id"] in wanted
                ]
            return [row for row in embeddings_table.values() if row["model_name"] == model_name]

    class _Db:
        @asynccontextmanager
        async def acquire(self):
            yield _Conn()

        async def kg_ids_matching(self, **kwargs):
            return set(discoveries.keys())

        async def kg_get_discoveries_by_ids(self, ids):
            return {did: discoveries[did] for did in ids if did in discoveries}

    graph = local.KnowledgeGraphLocalSearch(refresh_interval_seconds=5.0)
    graph._db = _Db()
    assert graph._last_refresh_monotonic is None

    async def search_summaries(query: str) -> list[str]:
        res = await graph.semantic_search(
            query, connectivity_weight=0.0, temporal_decay=False, status_weight=False
        )
        return [node.summary for node, _ in res]

    # 1. Cold load always refreshes (even without prior _read_stored()).
    assert await search_summaries("signed out") == ["Login cookies vanish"]
    assert meta_scans == 1
    assert graph._last_refresh_monotonic == 100.0

    # 2. Burst query within < 5.0s skips DB metadata scan.
    clock[0] = 102.0
    assert await search_summaries("signed out") == ["Login cookies vanish"]
    assert meta_scans == 1

    # 3. Direct _refresh_vectors_from_db() (default force=True) refreshes even within TTL.
    discoveries["d2"] = {
        "id": "d2",
        "agent_id": "b",
        "type": "insight",
        "summary": "Database pool exhausted",
        "details": "",
        "status": "open",
        "severity": "low",
        "tags": [],
        "timestamp": t1.isoformat(),
    }
    embeddings_table["d2"] = {
        "discovery_id": "d2",
        "embedding": model.encode("Database pool exhausted\n").tolist(),
        "model_name": local_embedding_model.VECTOR_LABEL,
        "updated_at": t1,
    }
    clock[0] = 103.0
    await graph._refresh_vectors_from_db()
    assert meta_scans == 2
    assert graph._last_refresh_monotonic == 103.0
    assert await search_summaries("connection refused") == ["Database pool exhausted"]
    # Still within 5s of t=103.0, so search did not trigger an extra metadata scan.
    assert meta_scans == 2

    # 4. Once >= 5.0s have elapsed since last refresh (t=103.0 -> 108.0), search refreshes again.
    discoveries["d3"] = {
        "id": "d3",
        "agent_id": "c",
        "type": "insight",
        "summary": "Daylight clock skew",
        "details": "",
        "status": "open",
        "severity": "low",
        "tags": [],
        "timestamp": t1.isoformat(),
    }
    embeddings_table["d3"] = {
        "discovery_id": "d3",
        "embedding": model.encode("Daylight clock skew\n").tolist(),
        "model_name": local_embedding_model.VECTOR_LABEL,
        "updated_at": t1,
    }
    clock[0] = 108.0
    assert await search_summaries("clock") == ["Daylight clock skew"]
    assert meta_scans == 3
    assert graph._last_refresh_monotonic == 108.0
