"""reembed_corpus.py embeds the same text as the server and defaults to recovery (#2364)."""

import importlib.util
from pathlib import Path

from src.mcp_handlers.knowledge.limits import EMBED_DETAILS_WINDOW

_PATH = Path(__file__).resolve().parent.parent / "scripts" / "migration" / "reembed_corpus.py"
_spec = importlib.util.spec_from_file_location("reembed_corpus", _PATH)
reembed = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(reembed)


def test_build_text_uses_embed_window():
    details = "D" * (EMBED_DETAILS_WINDOW + 1000)
    text = reembed.build_text("sum", details)
    assert text == "sum\n" + "D" * EMBED_DETAILS_WINDOW
    assert len(text) > 500 + len("sum")


def test_build_text_without_details_matches_server_shape():
    # The server builds f"{summary}\n{details...}" even with no details.
    assert reembed.build_text("sum", None) == "sum\n"
    assert reembed.build_text("sum", "") == "sum\n"


def test_limit_applies_after_the_missing_filter():
    rows = [("d%d" % i, "s", None) for i in range(6)]  # newest first
    already = {"d0", "d1", "d2"}  # the newest three already have vectors
    picked = reembed.select_targets(rows, already, rebuild=False, limit=2)
    assert [r[0] for r in picked] == ["d3", "d4"]  # advances, not "nothing to do"


def test_rebuild_ignores_existing_vectors_but_honors_limit():
    rows = [("d%d" % i, "s", None) for i in range(4)]
    picked = reembed.select_targets(rows, {"d0"}, rebuild=True, limit=3)
    assert [r[0] for r in picked] == ["d0", "d1", "d2"]


def test_rebuild_and_only_missing_conflict_exits_before_any_db_access(monkeypatch):
    import asyncio
    import pytest

    def _no_db():
        raise AssertionError("get_db must not be reached")

    monkeypatch.setattr(reembed, "get_db", _no_db)
    monkeypatch.setattr(reembed.sys, "argv", ["x", "--rebuild", "--only-missing"])
    with pytest.raises(SystemExit) as exc:
        asyncio.run(reembed.main())
    assert exc.value.code == 2


def test_legacy_constant_removed():
    assert not hasattr(reembed, "MAX_DETAILS_CHARS")


def test_default_is_recovery_and_rebuild_is_opt_in():
    parser = reembed.build_parser()
    assert parser.parse_args([]).rebuild is False
    assert parser.parse_args(["--rebuild"]).rebuild is True
    # legacy flag still accepted
    assert parser.parse_args(["--only-missing"]).only_missing is True


def test_local_mode_upsert_uses_real_array_and_preserves_revision():
    import asyncio
    from datetime import datetime, timezone
    from unittest.mock import AsyncMock, MagicMock

    tx = AsyncMock()
    tx.__aenter__ = AsyncMock(return_value=None)
    tx.__aexit__ = AsyncMock(return_value=False)

    conn = AsyncMock()
    conn.execute = AsyncMock(return_value=None)
    conn.transaction = MagicMock(return_value=tx)

    acquire_cm = AsyncMock()
    acquire_cm.__aenter__ = AsyncMock(return_value=conn)
    acquire_cm.__aexit__ = AsyncMock(return_value=False)
    db = MagicMock()
    db.acquire = MagicMock(return_value=acquire_cm)

    rev = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
    count = asyncio.run(
        reembed.upsert_batch(
            db,
            "core.discovery_embeddings",
            "sentence-transformers/all-MiniLM-L6-v2@c9745ed1d9f2",
            [("d1", [0.1, 0.2], rev)],
            column_is_vector=False,
            local_mode=True,
        )
    )
    assert count == 1
    assert conn.execute.await_count == 2
    del_sql, del_id = conn.execute.await_args_list[0].args
    assert "DELETE FROM core.discovery_embeddings" in del_sql and del_id == "d1"
    ins_sql, did, vec, label, ts = conn.execute.await_args_list[1].args
    assert "$2::real[]" in ins_sql and "ON CONFLICT" not in ins_sql
    assert did == "d1" and vec == [0.1, 0.2] and ts == rev and "@c9745ed1d9f2" in label


def test_local_mode_already_embedded_filters_by_model_and_revision():
    import asyncio
    from unittest.mock import AsyncMock, MagicMock

    conn = AsyncMock()
    conn.fetch = AsyncMock(return_value=[{"discovery_id": "d1"}])
    acquire_cm = AsyncMock()
    acquire_cm.__aenter__ = AsyncMock(return_value=conn)
    acquire_cm.__aexit__ = AsyncMock(return_value=False)
    db = MagicMock()
    db.acquire = MagicMock(return_value=acquire_cm)

    already = asyncio.run(
        reembed.fetch_already_embedded(
            db,
            "core.discovery_embeddings",
            local_mode=True,
            model_name="sentence-transformers/all-MiniLM-L6-v2@c9745ed1d9f2",
        )
    )
    assert already == {"d1"}
    sql, label = conn.fetch.await_args.args
    assert "e.model_name = $1" in sql
    assert "IS NOT DISTINCT FROM COALESCE(d.updated_at, d.created_at)" in sql
    assert label == "sentence-transformers/all-MiniLM-L6-v2@c9745ed1d9f2"


def test_main_runs_sync_local_prepare_in_thread(monkeypatch):
    import asyncio
    from datetime import datetime, timezone
    from unittest.mock import AsyncMock, MagicMock

    import numpy as np
    from src import local_embedding_model

    prepared = []

    class FakeModel:
        def encode(self, texts, **_):
            return np.zeros((len(texts), 384), dtype=np.float32)

    def fake_prepare():
        prepared.append(True)
        local_embedding_model._model = FakeModel()

    monkeypatch.setenv("UNITARES_EMBEDDED_DATABASE", "")
    monkeypatch.setenv("UNITARES_KNOWLEDGE_BACKEND", "postgres")
    monkeypatch.setenv(local_embedding_model.RUNTIME_ENV, "numpy")
    monkeypatch.setattr(local_embedding_model, "_model", None)
    monkeypatch.setattr(local_embedding_model, "prepare", fake_prepare)
    monkeypatch.setattr(reembed.sys, "argv", ["reembed_corpus.py", "--model", "minilm"])

    rev = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
    tx = AsyncMock()
    tx.__aenter__ = AsyncMock(return_value=None)
    tx.__aexit__ = AsyncMock(return_value=False)
    conn = AsyncMock()
    conn.fetchval = AsyncMock(side_effect=[True, "float4"])
    conn.fetch = AsyncMock(
        side_effect=[
            [{"id": "d1", "summary": "s", "details": "d", "revision": rev}],
            [],
        ]
    )
    conn.execute = AsyncMock(return_value=None)
    conn.transaction = MagicMock(return_value=tx)

    acquire_cm = AsyncMock()
    acquire_cm.__aenter__ = AsyncMock(return_value=conn)
    acquire_cm.__aexit__ = AsyncMock(return_value=False)
    db = MagicMock()
    db.acquire = MagicMock(return_value=acquire_cm)
    monkeypatch.setattr(reembed, "get_db", lambda: db)

    asyncio.run(reembed.main())
    assert prepared == [True]
    ins_sql = conn.execute.await_args_list[1].args[0]
    assert "$2::real[]" in ins_sql


def test_main_sentence_transformers_respects_real_array_and_vector_columns(monkeypatch):
    import asyncio
    from datetime import datetime, timezone
    from unittest.mock import AsyncMock, MagicMock

    from src import local_embedding_model

    for udt_name, expected_cast, expected_is_list in (
        ("_float4", "$2::real[]", True),
        ("vector", "$2::vector", False),
    ):
        monkeypatch.setenv("UNITARES_EMBEDDED_DATABASE", "")
        monkeypatch.setenv("UNITARES_KNOWLEDGE_BACKEND", "postgres")
        monkeypatch.delenv(local_embedding_model.RUNTIME_ENV, raising=False)
        monkeypatch.setattr(reembed.sys, "argv", ["reembed_corpus.py", "--model", "minilm"])

        fake_svc = MagicMock()
        fake_svc.table_name = "core.discovery_embeddings"
        fake_svc.model_name = "all-MiniLM-L6-v2"
        fake_svc.dim = 384
        fake_svc._uses_local_model.return_value = False
        fake_svc.embed_batch = AsyncMock(return_value=[[0.25, 0.5, 0.75]])
        monkeypatch.setattr(reembed, "EmbeddingsService", lambda model_key: fake_svc)

        rev = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
        conn = AsyncMock()
        conn.fetchval = AsyncMock(side_effect=[True, udt_name])
        conn.fetch = AsyncMock(
            side_effect=[
                [{"id": "d1", "summary": "s", "details": "d", "revision": rev}],
                [],
            ]
        )
        conn.execute = AsyncMock(return_value=None)

        acquire_cm = AsyncMock()
        acquire_cm.__aenter__ = AsyncMock(return_value=conn)
        acquire_cm.__aexit__ = AsyncMock(return_value=False)
        db = MagicMock()
        db.acquire = MagicMock(return_value=acquire_cm)
        monkeypatch.setattr(reembed, "get_db", lambda: db)

        asyncio.run(reembed.main())
        assert conn.execute.await_count == 1
        sql, did, vec_param, model_name = conn.execute.await_args.args
        assert expected_cast in sql
        assert did == "d1" and model_name == "all-MiniLM-L6-v2"
        if expected_is_list:
            assert "::vector" not in sql
            assert vec_param == [0.25, 0.5, 0.75]
        else:
            assert vec_param == "[0.25,0.5,0.75]"
