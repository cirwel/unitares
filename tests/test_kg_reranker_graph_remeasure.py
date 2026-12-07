"""Unit tests for scripts/eval/kg_reranker_graph_remeasure.py."""

from __future__ import annotations

import pytest

from scripts.eval import kg_reranker_graph_remeasure as bench
from src.knowledge_graph import DiscoveryNode, ResponseTo


def test_summarize_series_enforces_claim_hygiene_fields():
    empty = bench.summarize_series([])
    assert empty == {
        "n": 0,
        "p50": None,
        "p95": None,
        "mean": None,
        "min": None,
        "max": None,
    }

    stats = bench.summarize_series([10.0, 20.0, 30.0, 40.0, 100.0], decimals=2)
    assert stats["n"] == 5
    assert stats["p50"] == 30.0
    assert stats["p95"] == 100.0
    assert stats["mean"] == 40.0
    assert stats["min"] == 10.0
    assert stats["max"] == 100.0


def test_sanitize_explain_plan_redacts_raw_vectors():
    raw = [
        "Limit  (cost=135.24..135.36 rows=50 width=47)",
        "  Sort Key: ((embedding <=> '[-0.0334,0.0048,0.1234]'::vector))",
    ]
    cleaned = bench.sanitize_explain_plan(raw)
    assert cleaned == [
        "Limit  (cost=135.24..135.36 rows=50 width=47)",
        "  Sort Key: ((embedding <=> '<query_vector>'::vector))",
    ]


def test_score_query_ranking_hits_and_misses():
    hit = bench.score_query_ranking(["d1", "d2", "d3"], ["d2", "d9"], top_k=20)
    assert hit["first_hit_rank"] == 2
    assert hit["flat_miss"] is False
    assert hit["hit@1"] == 0.0
    assert hit["hit@5"] == 1.0
    assert hit["recall@5"] == 0.5
    assert hit["recall@20"] == 0.5
    assert hit["mrr"] == 0.5
    assert hit["mrr@10"] == 0.5
    assert hit["ndcg@10"] > 0.0

    miss = bench.score_query_ranking(["d1", "d3"], ["d9"], top_k=20)
    assert miss["first_hit_rank"] is None
    assert miss["flat_miss"] is True
    assert miss["mrr"] == 0.0
    assert miss["ndcg@10"] == 0.0


def test_build_sql_edge_neighbors_respects_supersedes_direction():
    edges = [
        {"src_id": "a", "dst_id": "b", "edge_type": "related"},
        {"src_id": "reply_1", "dst_id": "parent_1", "edge_type": "responds_to"},
        # new_doc supersedes old_doc (src_id -> dst_id)
        {"src_id": "new_doc", "dst_id": "old_doc", "edge_type": "supersedes"},
    ]

    # Successor-only: hitting old_doc promotes new_doc, but hitting new_doc
    # does NOT promote superseded old_doc.
    succ = bench.build_sql_edge_neighbors(
        edges,
        ["b", "parent_1", "old_doc", "new_doc"],
        allowed_edge_types={"related", "responds_to", "supersedes"},
        supersedes_mode="successor_only",
    )
    assert succ["b"] == ["a"]
    assert succ["parent_1"] == ["reply_1"]
    assert succ["old_doc"] == ["new_doc"]
    assert succ["new_doc"] == []

    # Bidirectional: hitting new_doc also includes old_doc.
    bidir = bench.build_sql_edge_neighbors(
        edges,
        ["old_doc", "new_doc"],
        allowed_edge_types={"supersedes"},
        supersedes_mode="bidirectional",
    )
    assert bidir["old_doc"] == ["new_doc"]
    assert bidir["new_doc"] == ["old_doc"]

    with pytest.raises(ValueError, match="Unsupported supersedes_mode"):
        bench.build_sql_edge_neighbors(
            edges,
            ["old_doc"],
            allowed_edge_types={"supersedes"},
            supersedes_mode="invalid",
        )


def test_build_shipped_column_neighbors_matches_handler_contract():
    docs = {
        "seed": DiscoveryNode(
            id="seed",
            agent_id="a1",
            type="note",
            summary="seed",
            related_to=["rel_a", "seed"],
            response_to=ResponseTo(discovery_id="parent_doc", response_type="follow_up"),
            responses_from=[],
        )
    }
    nbrs = bench.build_shipped_column_neighbors(docs, ["seed", "missing"])
    assert nbrs == {"seed": ["parent_doc", "rel_a"]}


def test_paired_comparison_clusters_by_topic():
    base = [
        {"topic": "t1", "ndcg@10": 0.5},
        {"topic": "t1", "ndcg@10": 0.5},
        {"topic": "t2", "ndcg@10": 0.2},
        {"topic": "t2", "ndcg@10": 0.2},
    ]
    cand = [
        {"topic": "t1", "ndcg@10": 1.0},
        {"topic": "t1", "ndcg@10": 1.0},
        {"topic": "t2", "ndcg@10": 0.2},
        {"topic": "t2", "ndcg@10": 0.2},
    ]
    comp = bench.paired_comparison(base, cand, metric="ndcg@10", n_boot=500, seed=42)
    assert comp["n"] == 4
    assert comp["clusters"] == 2
    assert comp["wins"] == 2
    assert comp["losses"] == 0
    assert comp["ties"] == 2
    assert comp["delta_mean"] == 0.25
    assert comp["delta_p50"] == 0.25
    assert comp["ci95_low"] <= comp["delta_mean"] <= comp["ci95_high"]


def test_format_markdown_summary_table_includes_n_and_p50_alongside_mean():
    per_query = [
        {
            **bench.score_query_ranking(["d1"], ["d1"]),
            "latency_ms": 12.5,
        },
        {
            **bench.score_query_ranking(["d2"], ["d1"]),
            "latency_ms": 18.5,
        },
    ]
    agg = bench.aggregate_arm_rows(per_query, labels_out_of_scope=0, labels_total=1)
    md = bench.format_markdown_summary_table({"hybrid_rrf": agg}, ["hybrid_rrf"])
    assert "| `hybrid_rrf` | 2 |" in md
    assert "0.500 / 0.500" in md
    assert "1/2 (50.0%)" in md


def test_compute_hybrid_first_stage_ms_adds_sequential_or_fallback():
    # Semantic (50 ms) runs concurrently with AND FTS (5 ms), followed sequentially
    # by OR fallback (20 ms) when AND returns zero visible hits.
    lat = bench.compute_hybrid_first_stage_ms(
        embed_ms=20.0,
        pgvec_ms=30.0,
        fts_and_ms=5.0,
        fts_or_ms=20.0,
        fuse_ms=0.5,
    )
    assert lat == pytest.approx(70.5)


def test_select_combined_rerank_pool_excludes_pre_fused_overflow_beyond_top50():
    # Two disjoint 50-result legs yield 100 pre-expansion RRF candidates whose
    # tail scores (0.0091) still exceed single-leg neighbor inheritance (0.0082).
    pre_fused = [(f"orig_{i}", 1.0 / (60 + i + 1)) for i in range(100)]
    expanded_fused = list(pre_fused) + [("nbr_1", 0.0082), ("nbr_2", 0.0081)]
    pool = bench.select_combined_rerank_pool(
        pre_fused,
        expanded_fused,
        first_stage_pool=50,
        max_added_neighbors=10,
    )
    assert len(pool) == 52
    assert pool[:50] == [f"orig_{i}" for i in range(50)]
    assert pool[50:] == ["nbr_1", "nbr_2"]


def test_apply_shipped_pool_cap_limits_unseen_neighbors_to_30():
    initial_pool = {"seed_1", "in_pool_nbr"}
    shipped_fused = (
        [("seed_1", 0.03), ("in_pool_nbr", 0.015)]
        + [(f"missing_{i}", 0.01 - i * 1e-5) for i in range(35)]
    )
    retained, capped_missing = bench.apply_shipped_pool_cap(
        initial_pool,
        shipped_fused,
        max_missing_fetch=30,
    )
    assert len(capped_missing) == 30
    assert capped_missing[-1] == "missing_29"
    retained_ids = {did for did, _ in retained}
    assert "in_pool_nbr" in retained_ids
    assert "missing_29" in retained_ids
    assert "missing_30" not in retained_ids


def test_collect_git_provenance_tracks_clean_and_dirty_trees(tmp_path):
    import subprocess

    subprocess.run(["git", "init", str(tmp_path)], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(tmp_path), "config", "user.email", "test@example.com"],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(tmp_path), "config", "user.name", "Test User"],
        check=True,
    )
    script = tmp_path / "bench.py"
    out = tmp_path / "results.json"
    script.write_text("print('v1')\n", encoding="utf-8")
    out.write_text("{}\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "bench.py", "results.json"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "commit", "-m", "init"], check=True, capture_output=True)

    clean = bench.collect_git_provenance(tmp_path, script_path=script)
    assert clean["git_dirty"] is False
    assert len(clean["git_sha"]) == 40
    assert len(clean["script_sha256"]) == 64

    # Modifying only the ignored output receipt keeps git_dirty False
    out.write_text('{"run": 2}\n', encoding="utf-8")
    ignored = bench.collect_git_provenance(
        tmp_path,
        script_path=script,
        ignore_relpaths=["results.json"],
    )
    assert ignored["git_dirty"] is False

    # Modifying the script flips git_dirty True and changes script_sha256
    script.write_text("print('v2')\n", encoding="utf-8")
    dirty = bench.collect_git_provenance(
        tmp_path,
        script_path=script,
        ignore_relpaths=["results.json"],
    )
    assert dirty["git_dirty"] is True
    assert dirty["script_sha256"] != clean["script_sha256"]


def test_published_remeasure_receipt_reconciles_per_query_to_aggregates():
    import hashlib
    import json
    from pathlib import Path

    receipt_path = (
        Path(__file__).resolve().parents[1]
        / "docs/evaluations/kg-reranker-graph-remeasure-2026-12-05/results.json"
    )
    data = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert data["git_dirty"] is False
    expected_script_sha = hashlib.sha256(Path(bench.__file__).resolve().read_bytes()).hexdigest()
    assert data["script_sha256"] == expected_script_sha

    census = data["corpus_census"]
    assert census["total_discoveries"] >= 2958
    assert census["total_discoveries"] < census["gate_threshold_discoveries"]
    assert census["gate_threshold_discoveries"] == 5000
    assert census["gate_reached"] is False
    for parity in census["sql_age_edge_parity"].values():
        assert parity["sql_only"] == 0
        assert parity["age_only"] == 0

    for run in data["runs"].values():
        assert run["edge_backend_comparison"]["sql_vs_age_top20_rank_mismatches"] == 0
        assert (
            run["arms"]["hybrid_rrf_graph_shipped"]["latency_basis"]
            == "sequential_sql_hydration_estimate"
        )
        n_queries = run["query_count"]
        assert len(run["per_query"]) == n_queries
        sample_arms = run["per_query"][0]["arms"].keys()
        for arm_name in sample_arms:
            agg = run["arms"][arm_name]
            assert agg["n"] == n_queries
            for metric in ("ndcg@10", "mrr", "recall@20"):
                series = [row["arms"][arm_name][metric] for row in run["per_query"]]
                recomputed = bench.summarize_series(series, decimals=3)
                assert agg[metric]["n"] == recomputed["n"]
                assert abs(agg[metric]["p50"] - recomputed["p50"]) <= 0.001
                assert abs(agg[metric]["mean"] - recomputed["mean"]) <= 0.001
            lat_series = [row["arms"][arm_name]["latency_ms"] for row in run["per_query"]]
            lat_recomputed = bench.summarize_series(lat_series, decimals=2)
            assert abs(agg["latency_ms"]["p50"] - lat_recomputed["p50"]) <= 0.05
            assert abs(agg["latency_ms"]["p95"] - lat_recomputed["p95"]) <= 0.05

