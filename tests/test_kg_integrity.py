"""Offline fixtures for the read-only KG diagnostic."""

import json
import sys
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from unittest.mock import AsyncMock, Mock, patch

import numpy as np
import pytest

from scripts.diagnostics import kg_integrity as audit
from src.mcp_handlers.knowledge.limits import EMBED_DETAILS_WINDOW


class Snapshot:
    """A PostgreSQL-only install with no legacy schema or embedding table."""

    def __init__(self):
        self.active = self.closed = False

    @asynccontextmanager
    async def transaction(self, *, isolation, readonly):
        assert readonly is True and isolation == "repeatable_read"
        self.active = True
        try:
            yield
        finally:
            self.active = False

    async def close(self):
        assert not self.active
        self.closed = True

    async def fetchval(self, sql, *args):
        assert self.active
        if "transaction_timestamp" in sql:
            return datetime(2026, 1, 1, tzinfo=timezone.utc)
        assert "to_regclass" in sql and args[0].startswith("core.discovery_embeddings")
        return False

    async def fetch(self, sql, *args):
        assert self.active and sql.strip().startswith("SELECT")
        if "WHERE id = ANY" in sql:
            assert set(args[0]) == {"linked", "cold"}
            return [{"id": "cold", "status": "cold"}]
        if "WHERE d.status = 'superseded'" in sql:
            assert "reply.response_type = 'supersedes'" in sql
            return [{"id": "linked"}, {"id": "legacy"}]
        if "FROM knowledge.discoveries" in sql:
            return [
                dict(
                    id=did,
                    status=status,
                    tags=tags,
                    related_to=related,
                    response_to_id=reply,
                    response_type="supersedes" if reply else None,
                    created_at=2,
                )
                for did, status, tags, related, reply in (
                    ("linked", "superseded", ["a", "a"], None, None),
                    ("legacy", "superseded", [], [], None),
                    ("reply", "superseded", None, None, None),
                    ("cold", "cold", ["b"], ["legacy"], None),
                    ("new", "open", ["c"], ["missing", "", "new"], "reply"),
                )
            ]
        if "FROM knowledge.discovery_edges" in sql:
            return [
                ("new", "linked", "supersedes", "supersedes", False),
                ("new", "cold", "supersedes", "supersedes", False),
                ("new", "legacy", "supersedes", "supersedes", True),
                ("cold", "new", "supersedes", "supersedes", True),
                ("cold", "legacy", "related", None, False),
                ("new", "cold", "related", None, False),
                ("new", "reply", "responds_to", "answer", False),
                ("new", "legacy", "responds_to", "extend", False),
            ]
        if "FROM knowledge.discovery_tags" in sql:
            return [("linked", "a"), ("legacy", "stale"), ("cold", "outdated")]
        if "FROM knowledge.concepts" in sql:
            return [
                dict(concept_id="con", source_tags=["a", "b"], label="a", updated_at=1)
            ]
        if "FROM knowledge.discovery_concepts" in sql:
            return [("linked", "con"), ("legacy", "con")]
        if "FROM knowledge.concept_relations" in sql:
            return []
        if "FROM pg_class" in sql:
            assert args == ("EmptyGraph",)
            return []
        raise AssertionError(sql)


def test_plain_postgres_one_readonly_snapshot(monkeypatch, capsys):
    conn = Snapshot()
    monkeypatch.setattr(audit.asyncpg, "connect", AsyncMock(return_value=conn))
    monkeypatch.setattr(audit, "cached_encoder", Mock(side_effect=AssertionError))
    assert audit.main([]) == 0
    assert conn.closed
    output = capsys.readouterr().out
    report = json.loads(output)
    assert report["discoveries"] == 5 and "legacy" not in report
    assert report["supersession"] == {
        "superseded": 3,
        "active_edges": 2,
        "retired_on_reopen": 2,
        "without_edge": 2,
        "reply_only": 1,
        "without_edge_or_reply": 1,
        "sample_unresolved_ids": [],
        "other_target_statuses": {"cold": 1},
    }
    assert report["tag_drift"] == {
        "discoveries": 3,
        "missing_pairs": 2,
        "extra_pairs": 2,
        "without_projection": 1,
        "missing_only": 1,
        "extra_only": 1,
        "both": 1,
        "sample_ids": [],
    }
    assert (
        report["links"]["dangling_row_links"]
        == report["links"]["missing_related_edges"]
        == 1
    )
    assert report["links"]["missing_response_edges"] == 0
    assert report["links"]["edge_only_related"] == 1
    assert report["links"]["edge_only_responses"] == 1
    assert report["links"]["response_type_mismatches"] == 1
    assert report["concepts"]["missing_memberships_from_current_tags"] == 1
    assert report["concepts"]["missing_on_newer_discoveries"] == 1
    assert report["concepts"]["extra_memberships_from_current_tags"] == 1
    assert report["embeddings"]["state"] == "table_absent"
    assert "outdated" not in output and "legacy" not in output


def test_requested_but_unavailable_is_not_an_empty_comparison(monkeypatch, capsys):
    monkeypatch.setattr(audit.asyncpg, "connect", AsyncMock(return_value=Snapshot()))
    rc = audit.main(["--compare-age", "EmptyGraph", "--sample-ids", "1"])
    report = json.loads(capsys.readouterr().out)
    assert rc == 2
    assert report["legacy"]["state"] == "unavailable"
    assert "content" not in report["embeddings"]
    assert report["supersession"]["sample_unresolved_ids"] == ["legacy"]
    assert report["tag_drift"]["sample_ids"] == ["cold"]


def test_content_requested_without_embedding_table(monkeypatch, capsys):
    monkeypatch.setattr(audit.asyncpg, "connect", AsyncMock(return_value=Snapshot()))
    assert audit.main(["--check-content", "2"]) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["embeddings"]["content"]["state"] == "no_matching_vectors"


@pytest.mark.asyncio
async def test_sql_relations_fold_opposite_directions_with_mixed_case_ids(monkeypatch):
    class Relations(Snapshot):
        async def fetch(self, sql, *args):
            if "FROM knowledge.concept_relations" in sql:
                return [("a", "B", 0.75), ("B", "a", 0.75)]
            return await super().fetch(sql, *args)

    conn = Relations()
    legacy = AsyncMock(return_value={"state": "compared"})
    monkeypatch.setattr(audit, "compare_legacy", legacy)
    async with conn.transaction(isolation="repeatable_read", readonly=True):
        report = await audit.graph_report(conn, compare_age="OldGraph")
    assert report["concepts"]["relation_rows"] == 2
    assert report["concepts"]["relation_pairs"] == 1
    assert legacy.await_args.args[-1] == {("B", "a", 0.75)}


@pytest.mark.asyncio
async def test_compare_uses_property_ids_and_undirected_relation_strengths():
    labels = [
        "Discovery",
        "Concept",
        "ABOUT",
        "RELATES_TO",
        "RELATED_TO",
        "RESPONDS_TO",
        "SUPERSEDES",
    ]

    async def fetch(sql, *args):
        if "pg_class" in sql:
            assert args == ("MixedCase",)
            return [{"relname": name} for name in labels]
        assert '"MixedCase".' in sql
        if '"Discovery"' in sql:
            return [("1", "one"), ("2", "two"), ("3", None)]
        if '"Concept"' in sql:
            if "source_tags" in sql:
                return [("a", "previous", '["tag"]'), ("b", "b", '["tag"]')]
            return [("4", "a"), ("5", "b")]
        if '"ABOUT"' in sql:
            return [("1", "4", None), ("2", "5", None), ("3", "4", None)]
        if '"RELATES_TO"' in sql:
            return [("5", "4", 0.5), ("4", "5", 0.75)]
        if '"SUPERSEDES"' in sql:
            return [("1", "2", None)]
        return []

    conn = Mock(fetch=fetch)
    edges = {"related": set(), "responds_to": set(), "supersedes": {("two", "one")}}
    concepts = {key: dict(label=key, source_tags=["tag"]) for key in ("a", "b")}
    result = await audit.compare_legacy(
        conn,
        "MixedCase",
        {"one", "two"},
        edges,
        concepts,
        {("one", "a"), ("two", "a")},
        {("a", "b", 0.5)},
    )
    assert result["discoveries"]["missing_key"] == 1
    assert result["changed_labels"] == 1 and result["changed_tag_sets"] == 0
    assert result["ABOUT"]["shared"] == result["ABOUT"]["unresolved_endpoints"] == 1
    assert result["ABOUT"]["sql_only"] == result["ABOUT"]["legacy_only"] == 1
    assert result["discoveries_with_membership"]["shared"] == 2
    assert (
        result["RELATES_TO"]["shared"]
        == result["relations_with_strength"]["shared"]
        == 1
    )
    assert result["relations_with_strength"]["legacy_only"] == 1
    assert result["SUPERSEDES"]["shared"] == 0


def test_content_checks_real_input_and_vector_agreement():
    encoder = Mock()
    encoder.encode.return_value = np.array([1, 0])
    rows = [
        dict(
            id=str(i),
            summary="summary",
            details="x" * EMBED_DETAILS_WINDOW + "hidden",
            embedding=vector,
            older=i == 0,
        )
        for i, vector in enumerate(("[1,0]", [0, 1], [0, 0], [1], [np.nan, 0]))
    ]
    result = audit.content_distances(rows, encoder, 1)
    assert encoder.encode.call_args.args == ("summary\n" + "x" * EMBED_DETAILS_WINDOW,)
    assert result["older_timestamp"] == 1
    assert result["invalid_vectors"] == 3
    assert result["compared"] == 2
    assert result["median_cosine_distance"] == 0.5
    assert result["largest_distances"] == [{"id": "1", "distance": 1.0}]


def test_content_runs_after_snapshot_and_hides_errors(monkeypatch, capsys):
    conn = Snapshot()
    monkeypatch.setattr(audit.asyncpg, "connect", AsyncMock(return_value=conn))
    sample = [
        dict(
            id="private",
            summary="sensitive",
            details=None,
            embedding=[0, 1],
            older=True,
        )
    ]
    monkeypatch.setattr(
        audit,
        "embedding_snapshot",
        AsyncMock(return_value=({"expected_label": "test"}, sample)),
    )

    def failing_encoder(model, name):
        assert conn.closed
        raise OSError("do not expose this path")

    monkeypatch.setattr(audit, "cached_encoder", failing_encoder)
    assert audit.main(["--model", "numpy", "--check-content", "1"]) == 2
    output = capsys.readouterr().out
    assert (
        "sensitive" not in output and "private" not in output and "expose" not in output
    )
    assert json.loads(output)["embeddings"]["content"]["state"] == "unavailable"


@pytest.mark.parametrize("flag", ["--apply", "--sample-ids=-1", "--check-content=-1"])
def test_no_write_mode_or_negative_sizes(flag):
    with pytest.raises(SystemExit) as err:
        audit.main([flag])
    assert err.value.code == 2


@pytest.mark.parametrize("vector,expected_exit", [("[1,0]", 0), ("[0,0]", 2)])
def test_content_snapshot_respects_model_and_sample(
    monkeypatch, capsys, vector, expected_exit
):
    class WithEmbeddings(Snapshot):
        async def fetchval(self, sql, *args):
            if "to_regclass" in sql:
                assert args == ("core.discovery_embeddings_bge_m3",)
                return True
            return await super().fetchval(sql, *args)

        async def fetchrow(self, sql, *args):
            assert self.active and "FULL JOIN core.discovery_embeddings_bge_m3" in sql
            assert args == ("BAAI/bge-m3",)
            return {
                "orphan_rows": 2,
                "missing": 3,
                "different_label": 4,
                "matching_label": 1,
                "older_timestamp": 1,
            }

        async def fetch(self, sql, *args):
            if "e.embedding" not in sql:
                return await super().fetch(sql, *args)
            assert self.active and "e.model_name = $1" in sql and "LIMIT $3" in sql
            assert args == ("BAAI/bge-m3", EMBED_DETAILS_WINDOW, 1)
            return [
                dict(
                    id="private",
                    summary="private",
                    details=None,
                    embedding=vector,
                    older=True,
                )
            ]

    conn = WithEmbeddings()
    encoder = Mock()
    encoder.encode.return_value = np.array([1, 0])
    monkeypatch.setattr(audit.asyncpg, "connect", AsyncMock(return_value=conn))
    monkeypatch.setattr(audit, "cached_encoder", Mock(return_value=encoder))
    assert audit.main(["--model", "bge-m3", "--check-content", "1"]) == expected_exit
    output = capsys.readouterr().out
    assert "private" not in output
    embeddings = json.loads(output)["embeddings"]
    assert embeddings["orphan_rows"] == 2
    assert embeddings["missing"] == 3
    assert embeddings["different_label"] == 4
    content = embeddings["content"]
    assert content["state"] == ("no_valid_vectors" if expected_exit else "measured")
    assert content["compared"] == (0 if expected_exit else 1)


@pytest.mark.asyncio
async def test_numpy_embedding_snapshot_uses_minilm_table():
    conn = Mock()
    conn.fetchval = AsyncMock(return_value=False)
    result, sample = await audit.embedding_snapshot(conn, "numpy", 0)
    assert result == {
        "model": "numpy",
        "table": "core.discovery_embeddings",
        "expected_label": audit.local_embedding_model.VECTOR_LABEL,
        "state": "table_absent",
    }
    assert conn.fetchval.await_args.args[1:] == ("core.discovery_embeddings",)
    assert sample == []


def test_cached_numpy_encoder_rejects_invalid_weights(monkeypatch, tmp_path):
    model = audit.local_embedding_model
    monkeypatch.setattr(model, "model_directory", lambda: tmp_path)
    monkeypatch.setattr(model, "_digest", Mock(return_value="invalid"))
    constructor = Mock(side_effect=AssertionError)
    monkeypatch.setattr(model, "MiniLM", constructor)
    with pytest.raises(ValueError, match="invalid cached MiniLM weights"):
        audit.cached_encoder("numpy", model.VECTOR_LABEL)
    constructor.assert_not_called()


def test_cached_transformer_encoder_is_local_only():
    constructor = Mock()
    with patch.dict(
        sys.modules, {"sentence_transformers": Mock(SentenceTransformer=constructor)}
    ):
        assert audit.cached_encoder("bge-m3", "BAAI/bge-m3") is constructor.return_value
    constructor.assert_called_once_with(
        "BAAI/bge-m3", local_files_only=True, trust_remote_code=False, device="cpu"
    )


@pytest.mark.parametrize("env_schema", [None, "ConfiguredGraph"])
def test_bare_compare_age_selects_schema(monkeypatch, capsys, env_schema):
    class WithoutLegacyTables(Snapshot):
        async def fetch(self, sql, *args):
            if "FROM pg_class" in sql:
                assert args == (env_schema or "governance_graph",)
                return []
            return await super().fetch(sql, *args)

    if env_schema is None:
        monkeypatch.delenv("DB_AGE_GRAPH", raising=False)
    else:
        monkeypatch.setenv("DB_AGE_GRAPH", env_schema)
    monkeypatch.setattr(
        audit.asyncpg, "connect", AsyncMock(return_value=WithoutLegacyTables())
    )
    assert audit.main(["--compare-age"]) == 2
    assert json.loads(capsys.readouterr().out)["legacy"]["state"] == "unavailable"
