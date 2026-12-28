"""Parity tests for unified KnowledgeGraphPostgres (no Apache AGE required)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pytest

from src.knowledge_graph import DiscoveryNode, build_discovery_metadata
from src.storage.knowledge_graph_local_search import KnowledgeGraphLocalSearch, _decode_vector
from src.storage.knowledge_graph_postgres import KnowledgeGraphPostgres


class _Tx:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class _Acquire:
    def __init__(self, conn):
        self._conn = conn

    async def __aenter__(self):
        return self._conn

    async def __aexit__(self, *a):
        return False


def _mock_db_with_conn(conn):
    db = MagicMock()
    db._pool = object()
    db.acquire = MagicMock(return_value=_Acquire(conn))
    conn.transaction = MagicMock(return_value=_Tx())
    return db


def test_migration_089_declares_parity_columns_and_concept_tables():
    sql = (
        Path(__file__).resolve().parents[1]
        / "db/postgres/migrations/089_knowledge_postgres_parity.sql"
    ).read_text()
    for token in (
        "ADD COLUMN IF NOT EXISTS confidence REAL",
        "ADD COLUMN IF NOT EXISTS archived_at TIMESTAMPTZ",
        "ADD COLUMN IF NOT EXISTS archive_reason TEXT",
        "idx_knowledge_discoveries_id_pattern",
        "knowledge.concepts",
        "knowledge.discovery_concepts",
        "knowledge.concept_relations",
        "VALUES (89, 'knowledge_postgres_parity')",
    ):
        assert token in sql


def test_dict_to_discovery_hydrates_confidence():
    kg = KnowledgeGraphPostgres()
    node = kg._dict_to_discovery(
        {
            "id": "2026-12-27T01:00:00+00:00",
            "agent_id": "agent-1",
            "type": "insight",
            "summary": "s",
            "confidence": 0.85,
        }
    )
    assert node.confidence == 0.85
    meta = build_discovery_metadata(node)
    assert meta == {"confidence": 0.85}


@pytest.mark.asyncio
async def test_archive_discoveries_batch_updates_archived_fields():
    conn = AsyncMock()
    conn.fetch = AsyncMock(return_value=[{"id": "d1"}])
    db = _mock_db_with_conn(conn)
    kg = KnowledgeGraphPostgres()
    kg._db = db

    res = await kg.archive_discoveries_batch(["d1", "d2"], reason="r1_public_kg_ttl")
    assert res["archived"] == 1
    assert res["success"] is False
    assert len(res["errors"]) == 1 and res["errors"][0]["id"] == "d2"
    sql = conn.fetch.await_args.args[0]
    assert "archived_at = now()" in sql
    assert "archive_reason = $2" in sql


@pytest.mark.asyncio
async def test_link_discoveries_writes_sql_edge_and_related_to():
    conn = AsyncMock()
    conn.fetch = AsyncMock(
        return_value=[
            {"id": "d1", "agent_id": "a1"},
            {"id": "d2", "agent_id": "a2"},
        ]
    )
    conn.execute = AsyncMock(return_value=None)
    db = _mock_db_with_conn(conn)
    kg = KnowledgeGraphPostgres()
    kg._db = db

    res = await kg.link_discoveries("d1", "d2", reason="extends", strength=0.8, bidirectional=True)
    assert res["success"] is True
    assert len(res["edges_created"]) == 2
    executed_sqls = [call.args[0] for call in conn.execute.await_args_list]
    assert sum("INSERT INTO knowledge.discovery_edges" in s for s in executed_sqls) == 2
    assert sum("array_append" in s for s in executed_sqls) == 2


@pytest.mark.asyncio
async def test_connectivity_scores_use_sql_link_counts():
    db = MagicMock()
    db.kg_link_counts = AsyncMock(
        return_value=[
            {"id": "d1", "related": 4, "responds": 2, "superseded": 0},
            {"id": "d2", "related": 4, "responds": 2, "superseded": 1},
        ]
    )
    kg = KnowledgeGraphPostgres()
    kg._db = db

    scores = await kg.get_connectivity_scores_batch(["d1", "d2", "d3"])
    assert scores["d1"] > 0.0
    assert scores["d2"] == pytest.approx(scores["d1"] * 0.5)
    assert scores["d3"] == 0.0
    assert await kg.get_connectivity_score("d1") == pytest.approx(scores["d1"])


@pytest.mark.asyncio
async def test_health_check_and_get_stats_include_total_edges():
    conn = AsyncMock()
    conn.fetchval = AsyncMock(side_effect=[10, 25])
    db = _mock_db_with_conn(conn)
    db.kg_tag_stats = AsyncMock(
        return_value={"by_tag": {"postgres": 3}, "total_tags": 1, "total_tag_assignments": 3}
    )
    kg = KnowledgeGraphPostgres()
    kg._db = db

    hc = await kg.health_check()
    assert hc["status"] == "healthy"
    assert hc["total_discoveries"] == 10
    assert hc["total_edges"] == 25
    assert hc["total_tags"] == 1


@pytest.mark.asyncio
async def test_discovery_not_found_uses_sql_starts_with_prefix():
    from src.mcp_handlers.knowledge.validation_helpers import _discovery_not_found

    db = MagicMock()
    db.kg_prefix_suggestions = AsyncMock(return_value=["2026-12-27T01:00:00+00:00"])
    graph = MagicMock()
    graph._get_db = AsyncMock(return_value=db)

    reply = await _discovery_not_found("2026-12-27", graph)
    assert "2026-12-27T01:00:00+00:00" in reply.text
    db.kg_prefix_suggestions.assert_awaited_once_with("2026-12-27", limit=5)


def test_decode_vector_handles_both_pgvector_text_and_real_array():
    v1 = _decode_vector("[0.5, -0.5, 0.25]")
    v2 = _decode_vector([0.5, -0.5, 0.25])
    assert v1 is not None and v2 is not None
    assert np.allclose(v1, v2)


@pytest.mark.asyncio
async def test_local_search_refresh_binds_pgvector_cast_and_avoids_update_trigger(monkeypatch):
    from src import local_embedding_model

    fake_model = MagicMock()
    fake_model.encode.return_value = np.array([0.1, 0.2, 0.3], dtype=np.float32)
    monkeypatch.setattr(local_embedding_model, "_model", fake_model)

    tx = AsyncMock()
    tx.__aenter__ = AsyncMock(return_value=None)
    tx.__aexit__ = AsyncMock(return_value=False)

    conn = AsyncMock()
    conn.fetchval = AsyncMock(return_value="vector")
    conn.execute = AsyncMock(return_value=None)
    conn.transaction = MagicMock(return_value=tx)
    db = _mock_db_with_conn(conn)
    db.kg_text_revision = AsyncMock(return_value={"summary": "hi", "details": "there", "revision": "2026-12-27"})

    kg = KnowledgeGraphLocalSearch()
    kg._db = db
    await kg._refresh_embedding("d1")

    assert conn.execute.await_count == 2
    delete_sql, delete_id = conn.execute.await_args_list[0].args
    assert "DELETE FROM core.discovery_embeddings WHERE discovery_id = $1" in delete_sql
    assert delete_id == "d1"

    insert_sql, did, vec_param, model_name, rev = conn.execute.await_args_list[1].args
    assert "$2::vector" in insert_sql
    assert "ON CONFLICT" not in insert_sql
    assert isinstance(vec_param, str) and vec_param.startswith("[")
    assert did == "d1" and model_name == local_embedding_model.VECTOR_LABEL and rev == "2026-12-27"


def test_migration_089_preserves_triggers_and_backfills_edges():
    from pathlib import Path

    sql = (
        Path(__file__).resolve().parents[1]
        / "db"
        / "postgres"
        / "migrations"
        / "089_knowledge_postgres_parity.sql"
    ).read_text()
    assert "DISABLE TRIGGER trg_knowledge_discoveries_updated_at" in sql
    assert "ENABLE TRIGGER trg_knowledge_discoveries_updated_at" in sql
    assert "DISABLE TRIGGER discoveries_change_notice" in sql
    assert "ENABLE TRIGGER discoveries_change_notice" in sql
    assert "INSERT INTO knowledge.discovery_edges" in sql
    assert 'RELATED_TO' in sql
    assert 'RESPONDS_TO' in sql
    assert "SET response_to_id = v_dst_id" in sql


def test_embedding_runtime_none_disables_nonembedded_embeddings(monkeypatch):
    from src import embeddings, local_embedding_model

    monkeypatch.setenv("UNITARES_EMBEDDED_DATABASE", "")
    monkeypatch.setenv("UNITARES_KNOWLEDGE_BACKEND", "postgres")
    monkeypatch.setenv(local_embedding_model.RUNTIME_ENV, "none")
    monkeypatch.setattr(embeddings, "SENTENCE_TRANSFORMERS_AVAILABLE", True)
    assert embeddings.embeddings_available() is False


def test_age_backend_aliases_to_postgres_and_warns_once(monkeypatch, caplog):
    import logging

    import src.knowledge_graph as kg
    from src import embeddings, local_embedding_model

    monkeypatch.setenv("UNITARES_EMBEDDED_DATABASE", "")
    monkeypatch.setenv("UNITARES_KNOWLEDGE_BACKEND", "age")
    monkeypatch.setenv(local_embedding_model.RUNTIME_ENV, "numpy")
    monkeypatch.delenv("UNITARES_EMBEDDING_MODEL", raising=False)
    monkeypatch.setattr(embeddings, "SENTENCE_TRANSFORMERS_AVAILABLE", False)
    monkeypatch.setattr(local_embedding_model, "_model", None)

    with caplog.at_level(logging.WARNING, logger="src.knowledge_graph"):
        assert kg.selected_backend_name() == "postgres"
        assert kg.selected_backend_name() == "postgres"

    deprecation_logs = [
        r.message for r in caplog.records if "UNITARES_KNOWLEDGE_BACKEND=age is deprecated" in r.message
    ]
    assert len(deprecation_logs) == 1
    assert local_embedding_model.local_runtime_active() is True
    assert embeddings._use_local_embedding_model() is True


def test_bge_m3_model_disables_numpy_minilm_runtime(monkeypatch):
    from src import embeddings, local_embedding_model

    monkeypatch.setenv("UNITARES_EMBEDDED_DATABASE", "")
    monkeypatch.setenv("UNITARES_KNOWLEDGE_BACKEND", "postgres")
    monkeypatch.setenv(local_embedding_model.RUNTIME_ENV, "numpy")
    monkeypatch.setenv("UNITARES_EMBEDDING_MODEL", "bge-m3")
    monkeypatch.setattr(embeddings, "SENTENCE_TRANSFORMERS_AVAILABLE", True)
    monkeypatch.setattr(local_embedding_model, "_model", None)
    assert local_embedding_model.local_runtime_active() is False
    assert embeddings._use_local_embedding_model() is False
    assert embeddings.embeddings_available() is True


def test_explicit_bge_m3_service_ignores_numpy_minilm_runtime(monkeypatch):
    from src import embeddings, local_embedding_model

    monkeypatch.setenv("UNITARES_EMBEDDED_DATABASE", "")
    monkeypatch.setenv("UNITARES_KNOWLEDGE_BACKEND", "postgres")
    monkeypatch.setenv(local_embedding_model.RUNTIME_ENV, "numpy")
    monkeypatch.setattr(embeddings, "SENTENCE_TRANSFORMERS_AVAILABLE", True)
    svc = embeddings.EmbeddingsService(model_key="bge-m3")
    assert svc._uses_local_model() is False
    assert svc.dim == 1024
    assert svc.table_name == "core.discovery_embeddings_bge_m3"
    assert svc.is_available() is True


def test_postgres_without_embedder_reports_no_semantic_capability(monkeypatch):
    from types import SimpleNamespace

    from src import embeddings, local_embedding_model
    from src.mcp_handlers.knowledge.handlers import _select_search_modes
    from src.mcp_handlers.knowledge.search_helpers import (
        _SearchParameterError,
        _validate_search_backend,
    )

    monkeypatch.setenv("UNITARES_EMBEDDED_DATABASE", "")
    monkeypatch.setenv("UNITARES_KNOWLEDGE_BACKEND", "postgres")
    monkeypatch.delenv(local_embedding_model.RUNTIME_ENV, raising=False)
    monkeypatch.setattr(embeddings, "SENTENCE_TRANSFORMERS_AVAILABLE", False)

    kg = KnowledgeGraphPostgres()
    assert kg.supports_semantic_search() is False

    forced_state = SimpleNamespace(
        request=SimpleNamespace(search_mode_requested="semantic", arguments={}, query_term_count=1),
        graph=kg,
    )
    with pytest.raises(_SearchParameterError, match="search_mode=semantic"):
        _validate_search_backend(forced_state)

    auto_state = SimpleNamespace(
        request=SimpleNamespace(search_mode_requested="auto", arguments={}, query_term_count=2),
        graph=kg,
        hybrid_on=True,
        use_semantic=False,
        hybrid_path=False,
        semantic_skipped_reason=None,
        hybrid_skipped_reason=None,
    )
    has_semantic, has_fts = _validate_search_backend(auto_state)
    assert has_semantic is False and has_fts is True
    _select_search_modes(auto_state, has_semantic=has_semantic, has_fts=has_fts)
    assert auto_state.use_semantic is False
    assert auto_state.hybrid_path is False
    assert "UNITARES_EMBEDDING_RUNTIME=numpy" in (auto_state.semantic_skipped_reason or "")


@pytest.mark.asyncio
async def test_health_check_degrades_when_pgvector_missing_on_postgres(monkeypatch):
    from src import embeddings, local_embedding_model
    from src.services.runtime_queries import get_health_check_data

    monkeypatch.setenv("UNITARES_EMBEDDED_DATABASE", "")
    monkeypatch.setenv("UNITARES_KNOWLEDGE_BACKEND", "postgres")
    monkeypatch.delenv(local_embedding_model.RUNTIME_ENV, raising=False)
    monkeypatch.setattr(embeddings, "SENTENCE_TRANSFORMERS_AVAILABLE", True)

    mock_db = MagicMock()
    mock_db.init = AsyncMock()
    mock_db.health_check = AsyncMock(
        return_value={
            "status": "degraded",
            "missing_extensions": ["vector"],
            "pgvector_table_available": False,
        }
    )

    with (
        patch("src.db.get_db", return_value=mock_db),
        patch("src.cache.is_redis_available", return_value=False),
        patch(
            "src.services.runtime_queries._probe_lease_plane_boundary",
            new_callable=AsyncMock,
            return_value={"status": "unavailable"},
        ),
    ):
        data = await get_health_check_data({"lite": False})

    kg = data["checks"]["knowledge_graph"]
    assert kg["status"] == "degraded"
    assert kg["semantic_backend_available"] is False
    assert kg["semantic_search_reachable"] is False
    assert "pgvector" in kg["warning"]


def test_discovery_node_hydrates_archived_fields():
    kg = KnowledgeGraphPostgres()
    node = kg._dict_to_discovery(
        {
            "id": "d-arch",
            "agent_id": "a1",
            "type": "note",
            "summary": "old",
            "status": "archived",
            "archived_at": "2026-12-27T00:00:00+00:00",
            "archive_reason": "r1_public_kg_ttl",
            "confidence": 0.9,
        }
    )
    assert node.archived_at == "2026-12-27T00:00:00+00:00"
    assert node.archive_reason == "r1_public_kg_ttl"
    assert node.confidence == 0.9
    as_dict = node.to_dict()
    assert as_dict["archived_at"] == "2026-12-27T00:00:00+00:00"
    assert as_dict["archive_reason"] == "r1_public_kg_ttl"


@pytest.mark.parametrize(
    ("has_vector_ext", "embedding_typname", "expected_pgvector", "expected_embeddings"),
    [
        (True, "vector", True, True),
        (False, "_float4", False, True),
        (False, None, False, False),
    ],
)
@pytest.mark.asyncio
async def test_postgres_backend_health_check_pgvector_table_available_checks_extension_and_column_type(
    has_vector_ext, embedding_typname, expected_pgvector, expected_embeddings
):
    """pgvector_table_available must stay True only for pgvector columns, while
    embeddings_table_available reports True for both pgvector and real[] (_float4)
    tables and False when the active table is absent."""
    from contextlib import asynccontextmanager

    from src.db.postgres_backend import PostgresBackend

    conn = MagicMock()
    seen_queries: list[tuple[str, tuple]] = []

    async def fake_fetchrow(query, *args):
        if "schema_migrations" in query:
            return {
                "schema_version": 89,
                "identity_count": 1,
                "active_session_count": 0,
            }
        seen_queries.append((query, args))
        return {
            "has_vector_ext": has_vector_ext,
            "embedding_typname": embedding_typname,
        }

    conn.fetchrow = fake_fetchrow
    conn.fetch = AsyncMock(
        return_value=[{"extname": "pgcrypto"}, {"extname": "pg_trgm"}]
    )

    backend = PostgresBackend.__new__(PostgresBackend)
    backend._pool = MagicMock()
    backend._pool.get_size.return_value = 1
    backend._pool.get_idle_size.return_value = 1
    backend._pool.get_max_size.return_value = 5
    backend._db_url = "postgresql://user@localhost:5432/governance"
    backend._age_graph = "governance_graph"

    @asynccontextmanager
    async def acquire():
        yield conn

    backend.acquire = acquire

    health = await backend.health_check()
    assert health["status"] == "healthy"
    assert health["missing_extensions"] == []
    assert health["age_available"] is False
    assert health["age_graph"] is None
    assert health["pgvector_table_available"] is expected_pgvector
    assert health["embeddings_table_available"] is expected_embeddings
    assert len(seen_queries) == 1
    sql, args = seen_queries[0]
    assert "pg_extension WHERE extname = 'vector'" in sql
    assert "pg_attribute" in sql
    assert args == ("core.discovery_embeddings",)


@pytest.mark.parametrize(
    ("embeddings_table_available", "expected_status", "expected_reachable"),
    [
        (True, "healthy", True),
        (False, "degraded", False),
    ],
)
@pytest.mark.asyncio
async def test_health_check_data_uses_embeddings_table_available_on_plain_postgres(
    monkeypatch, embeddings_table_available, expected_status, expected_reachable
):
    """When pgvector is absent (pgvector_table_available=False) but the active
    table exists as real[] (embeddings_table_available=True) and
    sentence-transformers is installed, knowledge_graph health must be healthy;
    when embeddings_table_available=False (e.g. bge-m3 without pgvector), it
    must report degraded."""
    from src import embeddings, local_embedding_model
    from src.services.runtime_queries import get_health_check_data

    monkeypatch.setenv("UNITARES_KNOWLEDGE_BACKEND", "postgres")
    monkeypatch.delenv(local_embedding_model.RUNTIME_ENV, raising=False)
    monkeypatch.setattr(embeddings, "SENTENCE_TRANSFORMERS_AVAILABLE", True)

    mock_db = MagicMock()
    mock_db.init = AsyncMock()
    mock_db.health_check = AsyncMock(
        return_value={
            "status": "healthy",
            "missing_extensions": [],
            "pgvector_table_available": False,
            "embeddings_table_available": embeddings_table_available,
        }
    )

    with (
        patch("src.db.get_db", return_value=mock_db),
        patch("src.cache.is_redis_available", return_value=False),
        patch(
            "src.services.runtime_queries._probe_lease_plane_boundary",
            new_callable=AsyncMock,
            return_value={"status": "unavailable"},
        ),
    ):
        data = await get_health_check_data({"lite": False})

    kg = data["checks"]["knowledge_graph"]
    assert kg["status"] == expected_status
    assert kg["semantic_backend_available"] is expected_reachable
    assert kg["semantic_search_reachable"] is expected_reachable


@pytest.mark.asyncio
async def test_compose_base_vs_full_overlay_embedding_runtime_routing(monkeypatch):
    """docker-compose.yml defaults route to pure-NumPy KnowledgeGraphLocalSearch,
    while docker-compose.full.yml's overlay (empty runtime + bge-m3) routes to
    KnowledgeGraphPostgres."""
    from pathlib import Path
    import yaml

    import src.knowledge_graph as kg
    from src import local_embedding_model
    from src.storage.knowledge_graph_local_search import KnowledgeGraphLocalSearch

    root = Path(__file__).resolve().parents[1]
    base_env = yaml.safe_load((root / "docker-compose.yml").read_text())["services"][
        "governance-mcp"
    ]["environment"]
    full_env = yaml.safe_load((root / "docker-compose.full.yml").read_text())["services"][
        "governance-mcp"
    ]["environment"]

    # Base compose defaults: UNITARES_KNOWLEDGE_BACKEND=postgres, UNITARES_EMBEDDING_RUNTIME=numpy
    assert "postgres" in str(base_env["UNITARES_KNOWLEDGE_BACKEND"])
    assert "numpy" in str(base_env["UNITARES_EMBEDDING_RUNTIME"])
    # Full overlay overrides runtime to "" and sets bge-m3
    assert full_env["UNITARES_EMBEDDING_RUNTIME"] == ""
    assert "bge-m3" in str(full_env["UNITARES_EMBEDDING_MODEL"])

    monkeypatch.setenv("UNITARES_EMBEDDED_DATABASE", "")
    monkeypatch.setenv("UNITARES_KNOWLEDGE_BACKEND", "postgres")
    monkeypatch.setattr(KnowledgeGraphLocalSearch, "load", AsyncMock())
    monkeypatch.setattr(KnowledgeGraphPostgres, "load", AsyncMock())

    # Simulate base docker-compose.yml defaults
    monkeypatch.setenv(local_embedding_model.RUNTIME_ENV, "numpy")
    monkeypatch.delenv("UNITARES_EMBEDDING_MODEL", raising=False)
    assert local_embedding_model.local_runtime_active() is True
    kg._graph_instance = None
    kg._graph_lock = None
    assert isinstance(await kg.get_knowledge_graph(), KnowledgeGraphLocalSearch)

    # Simulate docker-compose.full.yml overlay
    monkeypatch.setenv(local_embedding_model.RUNTIME_ENV, "")
    monkeypatch.setenv("UNITARES_EMBEDDING_MODEL", "bge-m3")
    assert local_embedding_model.local_runtime_active() is False
    kg._graph_instance = None
    kg._graph_lock = None
    graph = await kg.get_knowledge_graph()
    assert type(graph) is KnowledgeGraphPostgres


@pytest.mark.parametrize(
    ("embedding_model", "expected_table", "expect_local_label"),
    [
        ("", "core.discovery_embeddings", True),
        ("bge-m3", "core.discovery_embeddings_bge_m3", False),
    ],
)
@pytest.mark.asyncio
async def test_get_stats_embedding_coverage_uses_local_runtime_active(
    monkeypatch, embedding_model, expected_table, expect_local_label
):
    """get_stats() embedding_coverage must use local_runtime_active() (not
    local_runtime_selected()) so UNITARES_EMBEDDING_RUNTIME=numpy paired with
    UNITARES_EMBEDDING_MODEL=bge-m3 inspects core.discovery_embeddings_bge_m3,
    matching the backend factory."""
    from contextlib import asynccontextmanager

    from src import embeddings, local_embedding_model

    monkeypatch.setenv("UNITARES_EMBEDDED_DATABASE", "")
    monkeypatch.setenv("UNITARES_KNOWLEDGE_BACKEND", "postgres")
    monkeypatch.setenv(local_embedding_model.RUNTIME_ENV, "numpy")
    if embedding_model:
        monkeypatch.setenv("UNITARES_EMBEDDING_MODEL", embedding_model)
    else:
        monkeypatch.delenv("UNITARES_EMBEDDING_MODEL", raising=False)
    monkeypatch.setattr(embeddings, "EMBEDDINGS_TABLE", expected_table)

    seen_queries: list[tuple[str, tuple]] = []

    class _FakeConn:
        async def fetchval(self, sql, *args):
            seen_queries.append((sql, args))
            if "FROM knowledge.discoveries" in sql:
                return 3
            return 1

        async def fetch(self, sql, *args):
            return []

    class _FakeDB:
        @asynccontextmanager
        async def acquire(self):
            yield _FakeConn()

        async def kg_tag_stats(self, **kwargs):
            return {"by_tag": {}, "total_tags": 0, "total_tag_assignments": 0}

    kg = KnowledgeGraphPostgres()
    kg._db = _FakeDB()
    kg._loaded = True
    monkeypatch.setattr(kg, "_get_db", AsyncMock(return_value=kg._db))

    stats = await kg.get_stats(epoch_scope="all", including_cold=True)
    cov = stats["embedding_coverage"]
    assert cov["active_table"] == expected_table
    if expect_local_label:
        assert cov["model_name"] == local_embedding_model.VECTOR_LABEL
        assert any(
            "WHERE model_name = $" in sql and local_embedding_model.VECTOR_LABEL in args
            for sql, args in seen_queries
        )
    else:
        assert "model_name" not in cov
        assert any(
            f"SELECT discovery_id FROM {expected_table}" in sql
            for sql, _ in seen_queries
        )


@pytest.mark.asyncio
async def test_knowledge_graph_postgres_store_and_search_on_real_array_without_pgvector(
    monkeypatch,
):
    """When pgvector is absent and core.discovery_embeddings.embedding is real[]
    (_float4), KnowledgeGraphPostgres must store via $2::real[] and compute
    cosine similarity in NumPy without issuing ::vector casts or <=>."""
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from src import embeddings as emb_mod

    monkeypatch.setattr(emb_mod, "EMBEDDINGS_TABLE", "core.discovery_embeddings")
    executed: list[tuple[str, tuple]] = []
    fetched: list[tuple[str, tuple]] = []

    class _FakeConn:
        async def fetchval(self, sql, *args):
            if "pg_attribute" in sql:
                return "_float4"
            return None

        async def execute(self, sql, *args):
            executed.append((sql, args))

        async def fetch(self, sql, *args):
            fetched.append((sql, args))
            return [
                {"discovery_id": "d-high", "embedding": [1.0, 0.0, 0.0]},
                {"discovery_id": "d-mid", "embedding": [0.6, 0.8, 0.0]},
                {"discovery_id": "d-low", "embedding": [0.0, 1.0, 0.0]},
                {"discovery_id": "d-zero", "embedding": [0.0, 0.0, 0.0]},
            ]

    class _FakeDB:
        _pool = object()

        @asynccontextmanager
        async def acquire(self):
            yield _FakeConn()

    kg = KnowledgeGraphPostgres()
    kg._db = _FakeDB()
    kg._loaded = True
    monkeypatch.setattr(kg, "_get_db", AsyncMock(return_value=kg._db))
    monkeypatch.setattr(
        emb_mod,
        "get_embeddings_service",
        AsyncMock(return_value=SimpleNamespace(model_name="all-MiniLM-L6-v2")),
    )

    assert await kg._pgvector_available() is True

    await kg._store_embedding("d-high", [1.0, 0.0, 0.0])
    assert len(executed) == 1
    store_sql, store_args = executed[0]
    assert "$2::real[]" in store_sql
    assert "::vector" not in store_sql
    assert store_args == ("d-high", [1.0, 0.0, 0.0], "all-MiniLM-L6-v2")

    results = await kg._pgvector_search(
        query_embedding=[1.0, 0.0, 0.0],
        limit=5,
        min_similarity=0.5,
        tags=["alpha"],
        agent_id="agent-1",
    )
    assert len(fetched) == 1
    search_sql, search_args = fetched[0]
    assert "::vector" not in search_sql
    assert "<=>" not in search_sql
    assert "d.tags && $1" in search_sql
    assert "d.agent_id = $2" in search_sql
    assert search_args == (["alpha"], "agent-1")
    # No HNSW SET LOCAL execute happened.
    assert len(executed) == 1
    assert [did for did, _ in results] == ["d-high", "d-mid"]
    assert results[0][1] == pytest.approx(1.0, abs=1e-5)
    assert results[1][1] == pytest.approx(0.6, abs=1e-5)


@pytest.mark.asyncio
async def test_knowledge_graph_postgres_pgvector_available_false_when_table_missing(
    monkeypatch,
):
    """When the active embeddings table (e.g. bge-m3 on plain PG without
    pgvector) does not exist, _pgvector_available() returns False cleanly."""
    from contextlib import asynccontextmanager

    from src import embeddings as emb_mod

    monkeypatch.setattr(emb_mod, "EMBEDDINGS_TABLE", "core.discovery_embeddings_bge_m3")

    class _FakeConn:
        async def fetchval(self, sql, *args):
            return None

    class _FakeDB:
        _pool = object()

        @asynccontextmanager
        async def acquire(self):
            yield _FakeConn()

    kg = KnowledgeGraphPostgres()
    kg._db = _FakeDB()
    monkeypatch.setattr(kg, "_get_db", AsyncMock(return_value=kg._db))

    assert await kg._pgvector_available() is False
