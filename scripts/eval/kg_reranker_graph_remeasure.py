#!/usr/bin/env python3
"""Read-only empirical benchmark for KG lexical, dense, hybrid RRF, cross-encoder
reranking, and 1-hop graph expansion (cirwel/unitares#1699).

Guarantees:
- Executes all PostgreSQL and Apache AGE queries inside a single
  ``ISOLATION LEVEL REPEATABLE READ READ ONLY`` transaction.
- Writes no database rows, audit events, or telemetry files.
- Separates cold model-loading latency from warm per-query stage timings.
- Emits sanitized JSON receipts (aggregate statistics, census counts, redacted
  EXPLAIN plans, and per-query rank/latency diagnostics — never KG prose).
- Enforces claim-hygiene reporting: every metric summary includes ``n``, ``p50``,
  ``p95``, and ``mean``; means are never printed without ``n`` and ``p50``.

Usage:
    python3 scripts/eval/kg_reranker_graph_remeasure.py \\
        --output docs/evaluations/kg-reranker-graph-remeasure-2026-12-05/results.json
"""

from __future__ import annotations

import argparse
import asyncio
import gc
import hashlib
import json
import math
import os
import platform
import random
import re
import statistics
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.eval.metrics import mrr, ndcg_at_k, recall_at_k  # noqa: E402
from src.db.mixins.graph import GraphMixin  # noqa: E402
from src.db.mixins.knowledge_graph import _apply_operator  # noqa: E402
from src.knowledge_authority import rank_by_authority  # noqa: E402
from src.knowledge_graph import DiscoveryNode, ResponseTo  # noqa: E402
from src.retrieval import expand_with_neighbors, rrf_fuse  # noqa: E402

DEFAULT_LABELS_SEED = REPO_ROOT / "tests/retrieval_eval/labels.json"
DEFAULT_LABELS_PILOT = REPO_ROOT / "tests/retrieval_eval/embedding_compare/labels.json"

RERANK_DETAILS_WINDOW_SERVING = 2000
FIRST_STAGE_POOL = 50
EVAL_TOP_K = 20
GATE_THRESHOLD_DISCOVERIES = 5000
AUTO_HYBRID_MAX_TERMS = 12
SHIPPED_EXPANSION_MISSING_CAP = 30

_VECTOR_LITERAL_RE = re.compile(r"'\[[^]]+\]'::vector")
_SHA_HEX_RE = re.compile(r"^[0-9a-f]{40}$")


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def sanitize_explain_plan(lines: Sequence[str]) -> List[str]:
    """Redact raw embedding vector literals from PostgreSQL EXPLAIN output."""
    return [_VECTOR_LITERAL_RE.sub("'<query_vector>'::vector", str(line)) for line in lines]


def percentile_nearest_rank(sorted_values: Sequence[float], q: float) -> float:
    """Nearest-rank quantile on a non-empty ascending list (q in [0, 1])."""
    if not sorted_values:
        raise ValueError("percentile_nearest_rank requires non-empty input")
    if q <= 0.0:
        return float(sorted_values[0])
    if q >= 1.0:
        return float(sorted_values[-1])
    idx = max(0, min(len(sorted_values) - 1, math.ceil(q * len(sorted_values)) - 1))
    return float(sorted_values[idx])


def summarize_series(values: Sequence[float], *, decimals: int = 3) -> Dict[str, Any]:
    """Summarize a numeric series with mandatory ``n``, ``p50``, ``p95``, and ``mean``."""
    n = len(values)
    if n == 0:
        return {
            "n": 0,
            "p50": None,
            "p95": None,
            "mean": None,
            "min": None,
            "max": None,
        }
    ordered = sorted(float(v) for v in values)
    return {
        "n": n,
        "p50": round(float(statistics.median(ordered)), decimals),
        "p95": round(percentile_nearest_rank(ordered, 0.95), decimals),
        "mean": round(float(statistics.fmean(ordered)), decimals),
        "min": round(ordered[0], decimals),
        "max": round(ordered[-1], decimals),
    }


def mrr_at_k(ranked_ids: Sequence[str], relevant_set: Set[str], k: int = 10) -> float:
    """Reciprocal rank truncated at top-k (0.0 beyond rank k)."""
    for idx, doc_id in enumerate(ranked_ids[:k]):
        if doc_id in relevant_set:
            return 1.0 / (idx + 1)
    return 0.0


def score_query_ranking(
    ranked_ids: Sequence[str],
    relevant_ids: Iterable[str],
    *,
    top_k: int = EVAL_TOP_K,
) -> Dict[str, Any]:
    """Compute binary-relevance ranking metrics for one query."""
    rel = {str(rid) for rid in relevant_ids if rid is not None}
    bounded = [str(rid) for rid in ranked_ids[:top_k]]
    first_hit_rank = next(
        (idx + 1 for idx, rid in enumerate(bounded) if rid in rel),
        None,
    )
    return {
        "hit@1": 1.0 if (first_hit_rank is not None and first_hit_rank <= 1) else 0.0,
        "hit@5": 1.0 if (first_hit_rank is not None and first_hit_rank <= 5) else 0.0,
        "hit@10": 1.0 if (first_hit_rank is not None and first_hit_rank <= 10) else 0.0,
        "recall@5": recall_at_k(bounded, rel, 5),
        "recall@10": recall_at_k(bounded, rel, 10),
        "recall@20": recall_at_k(bounded, rel, 20),
        "mrr": mrr(bounded, rel),
        "mrr@10": mrr_at_k(bounded, rel, 10),
        "ndcg@10": ndcg_at_k(bounded, rel, 10),
        "first_hit_rank": first_hit_rank,
        "flat_miss": first_hit_rank is None,
    }


def paired_comparison(
    baseline_rows: Sequence[Mapping[str, Any]],
    candidate_rows: Sequence[Mapping[str, Any]],
    *,
    metric: str = "ndcg@10",
    n_boot: int = 5000,
    seed: int = 20261205,
    decimals: int = 4,
) -> Dict[str, Any]:
    """Paired candidate-minus-baseline delta with cluster bootstrap 95% CI.

    Clusters by ``topic`` when present (preserving logged+paraphrase pairs in the
    48-query pilot) and by individual query index otherwise.
    """
    if len(baseline_rows) != len(candidate_rows):
        raise ValueError("baseline_rows and candidate_rows must have equal length")
    n = len(baseline_rows)
    if n == 0:
        return {
            "metric": metric,
            "n": 0,
            "clusters": 0,
            "delta_p50": None,
            "delta_mean": None,
            "ci95_low": None,
            "ci95_high": None,
            "wins": 0,
            "losses": 0,
            "ties": 0,
        }

    deltas: List[float] = []
    wins = losses = ties = 0
    clusters: Dict[str, List[float]] = {}
    for idx, (b_row, c_row) in enumerate(zip(baseline_rows, candidate_rows)):
        delta = float(c_row[metric]) - float(b_row[metric])
        deltas.append(delta)
        if delta > 1e-12:
            wins += 1
        elif delta < -1e-12:
            losses += 1
        else:
            ties += 1
        cluster_key = str(b_row.get("topic") or c_row.get("topic") or f"q_{idx}")
        clusters.setdefault(cluster_key, []).append(delta)

    cluster_keys = sorted(clusters.keys())
    k_clusters = len(cluster_keys)
    rng = random.Random(seed)
    boot_means: List[float] = []
    for _ in range(n_boot):
        sampled_vals: List[float] = []
        for _ in range(k_clusters):
            picked = cluster_keys[rng.randrange(k_clusters)]
            sampled_vals.extend(clusters[picked])
        boot_means.append(statistics.fmean(sampled_vals))
    boot_means.sort()
    low_idx = max(0, min(n_boot - 1, int(0.025 * n_boot)))
    high_idx = max(0, min(n_boot - 1, int(0.975 * n_boot)))

    return {
        "metric": metric,
        "n": n,
        "clusters": k_clusters,
        "delta_p50": round(float(statistics.median(deltas)), decimals),
        "delta_mean": round(float(statistics.fmean(deltas)), decimals),
        "ci95_low": round(boot_means[low_idx], decimals),
        "ci95_high": round(boot_means[high_idx], decimals),
        "wins": wins,
        "losses": losses,
        "ties": ties,
    }


def build_sql_edge_neighbors(
    edge_rows: Sequence[Mapping[str, Any]],
    seed_ids: Sequence[str],
    *,
    allowed_edge_types: Set[str],
    supersedes_mode: str = "successor_only",
) -> Dict[str, List[str]]:
    """Construct 1-hop typed-edge neighbor sets for ``seed_ids`` from SQL edges.

    Edge conventions in ``knowledge.discovery_edges``:
    - ``related``: ``src_id -> dst_id`` (symmetric topic relation; traversed both ways)
    - ``responds_to``: ``reply_id -> parent_id`` (traversed both ways so replies and
      parents surface each other, matching ``#3491`` backlink semantics)
    - ``supersedes``: ``new_id -> old_id`` (canonicalized in SQL by ``#3490``).
      Under ``successor_only`` (default), hitting superseded ``old_id`` promotes
      replacement ``new_id`` without promoting superseded rows from ``new_id``.
      Under ``bidirectional``, both directions are traversed.
    """
    if supersedes_mode not in {"successor_only", "bidirectional"}:
        raise ValueError(f"Unsupported supersedes_mode: {supersedes_mode!r}")

    seed_set = {str(s) for s in seed_ids}
    neighbors: Dict[str, Set[str]] = {sid: set() for sid in seed_ids}
    for row in edge_rows:
        etype = str(row.get("edge_type") or "")
        if etype not in allowed_edge_types:
            continue
        src = str(row.get("src_id") or "")
        dst = str(row.get("dst_id") or "")
        if not src or not dst or src == dst:
            continue

        if etype in {"related", "responds_to"}:
            if src in seed_set:
                neighbors[src].add(dst)
            if dst in seed_set:
                neighbors[dst].add(src)
        elif etype == "supersedes":
            # src_id supersedes dst_id (new -> old)
            if dst in seed_set:
                neighbors[dst].add(src)
            if supersedes_mode == "bidirectional" and src in seed_set:
                neighbors[src].add(dst)
    for sid in neighbors:
        neighbors[sid].discard(sid)
    return {sid: sorted(nbrs) for sid, nbrs in neighbors.items()}


def build_shipped_column_neighbors(
    docs_by_id: Mapping[str, DiscoveryNode],
    seed_ids: Sequence[str],
) -> Dict[str, List[str]]:
    """Reproduce ``handlers.py:_expand_hybrid_neighbors`` over search-hydrated nodes.

    Search hydration (``kg_get_discoveries_by_ids`` / ``kg_full_text_search``)
    populates ``related_to`` and ``response_to`` (``response_to_id``), while
    ``responses_from`` is empty unless ``get_discovery``/``query`` ran.
    """
    out: Dict[str, List[str]] = {}
    for sid in seed_ids:
        doc = docs_by_id.get(sid)
        if doc is None:
            continue
        nbrs: Set[str] = set(doc.related_to or [])
        nbrs.update(getattr(doc, "responses_from", None) or [])
        if doc.response_to and doc.response_to.discovery_id:
            nbrs.add(doc.response_to.discovery_id)
        nbrs.discard(sid)
        out[sid] = sorted(nbrs)
    return out


def is_status_visible(
    status: Optional[str],
    *,
    include_archived: bool,
    include_cold: bool,
) -> bool:
    st = status or "open"
    if not include_archived and st == "archived":
        return False
    if not include_cold and st == "cold":
        return False
    return True


def aggregate_arm_rows(
    per_query: Sequence[Mapping[str, Any]],
    *,
    labels_out_of_scope: int,
    labels_total: int,
) -> Dict[str, Any]:
    """Aggregate per-query metrics and latency with full claim-hygiene fields."""
    n = len(per_query)
    flat_misses = sum(1 for r in per_query if r["flat_miss"])
    out: Dict[str, Any] = {
        "n": n,
        "latency_basis": str(per_query[0].get("latency_basis", "measured_uncached")) if per_query else "measured_uncached",
        "flat_miss_count": flat_misses,
        "flat_miss_rate": round(flat_misses / n, 4) if n else None,
        "labels_out_of_scope": labels_out_of_scope,
        "labels_total": labels_total,
    }
    for metric in (
        "hit@1",
        "hit@5",
        "hit@10",
        "recall@5",
        "recall@10",
        "recall@20",
        "mrr",
        "mrr@10",
        "ndcg@10",
    ):
        out[metric] = summarize_series([float(r[metric]) for r in per_query], decimals=3)
    out["latency_ms"] = summarize_series(
        [float(r["latency_ms"]) for r in per_query],
        decimals=2,
    )
    if per_query and "expansion" in per_query[0]:
        added = [float(r["expansion"]["added_to_fused"]) for r in per_query]
        in_top50 = [float(r["expansion"]["entered_top50"]) for r in per_query]
        in_top20 = [float(r["expansion"]["entered_top20"]) for r in per_query]
        out["expansion_summary"] = {
            "queries_with_added_neighbors": sum(1 for x in added if x > 0),
            "queries_entering_top50": sum(1 for x in in_top50 if x > 0),
            "queries_entering_top20": sum(1 for x in in_top20 if x > 0),
            "added_to_fused": summarize_series(added, decimals=2),
            "entered_top50": summarize_series(in_top50, decimals=2),
            "entered_top20": summarize_series(in_top20, decimals=2),
        }
    return out


def format_markdown_summary_table(
    arms: Mapping[str, Mapping[str, Any]],
    arm_order: Sequence[str],
) -> str:
    """Render a claim-hygiene-compliant Markdown table (every metric shows n, p50, mean)."""
    lines = [
        "| Arm | n | nDCG@10 (p50 / mean) | MRR (p50 / mean) | Recall@5 (p50 / mean) | Recall@20 (p50 / mean) | Flat miss | Latency ms (p50 / p95 / mean) |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for arm_name in arm_order:
        if arm_name not in arms:
            continue
        agg = arms[arm_name]
        n = agg["n"]
        nd = agg["ndcg@10"]
        mr = agg["mrr"]
        r5 = agg["recall@5"]
        r20 = agg["recall@20"]
        lat = agg["latency_ms"]
        basis = agg.get("latency_basis", "measured_uncached")
        if basis == "sequential_sql_hydration_estimate":
            est_mark = "†"
        elif basis != "measured_uncached":
            est_mark = "*"
        else:
            est_mark = ""
        miss_str = f"{agg['flat_miss_count']}/{n} ({agg['flat_miss_rate'] * 100:.1f}%)"
        lines.append(
            f"| `{arm_name}` | {n} "
            f"| {nd['p50']:.3f} / {nd['mean']:.3f} "
            f"| {mr['p50']:.3f} / {mr['mean']:.3f} "
            f"| {r5['p50']:.3f} / {r5['mean']:.3f} "
            f"| {r20['p50']:.3f} / {r20['mean']:.3f} "
            f"| {miss_str} "
            f"| {lat['p50']:.1f} / {lat['p95']:.1f} / {lat['mean']:.1f}{est_mark} |"
        )
    return "\n".join(lines)


def compute_hybrid_first_stage_ms(
    *,
    embed_ms: float,
    pgvec_ms: float,
    fts_and_ms: float,
    fts_or_ms: float,
    fuse_ms: float,
) -> float:
    """Compute serving hybrid first-stage latency respecting sequential OR fallback.

    ``handlers.py:_retrieve_hybrid_candidates`` runs ``semantic_search`` and
    ``full_text_search(operator='AND')`` concurrently via ``asyncio.gather``, and
    issues the ``OR`` fallback query sequentially only after ``gather`` returns
    zero visible ``AND`` matches.
    """
    return max(embed_ms + pgvec_ms, fts_and_ms) + fts_or_ms + fuse_ms


def apply_shipped_pool_cap(
    initial_pool_ids: Set[str],
    shipped_fused: Sequence[Tuple[str, float]],
    *,
    max_missing_fetch: int = SHIPPED_EXPANSION_MISSING_CAP,
) -> Tuple[List[Tuple[str, float]], List[str]]:
    """Reproduce ``handlers.py:_expand_hybrid_neighbors`` 30-neighbor hydration cap.

    Neighbors already in ``initial_pool_ids`` (first-stage semantic U FTS results)
    need no DB read; up to ``max_missing_fetch`` unseen neighbor IDs are fetched,
    and any overflow unseen neighbor IDs beyond ``missing_ids[:30]`` are dropped
    when ``handlers.py:935`` builds ``[pool[did] for did, _ in fused if did in pool]``.
    """
    missing_ids = [did for did, _ in shipped_fused if did not in initial_pool_ids]
    capped_missing = missing_ids[:max_missing_fetch]
    allowed_ids = set(initial_pool_ids) | set(capped_missing)
    retained_fused = [(did, sc) for did, sc in shipped_fused if did in allowed_ids]
    return retained_fused, capped_missing


def select_combined_rerank_pool(
    pre_fused: Sequence[Tuple[str, float]],
    expanded_fused: Sequence[Tuple[str, float]],
    *,
    first_stage_pool: int = FIRST_STAGE_POOL,
    max_added_neighbors: int = 10,
) -> List[str]:
    """Build combined graph+reranker candidate IDs without admitting RRF overflow.

    Excludes ALL pre-expansion RRF IDs (including ranks 51..100 when semantic and
    FTS legs are partially disjoint) so the extra ``max_added_neighbors`` slots
    admit only genuine 1-hop graph-expanded neighbors.
    """
    base_top = [did for did, _ in pre_fused[:first_stage_pool]]
    all_pre_ids = {did for did, _ in pre_fused}
    genuine_neighbors = [did for did, _ in expanded_fused if did not in all_pre_ids][:max_added_neighbors]
    return base_top + genuine_neighbors


def _row_to_node(row: Mapping[str, Any]) -> DiscoveryNode:
    resp = None
    if row.get("response_to_id"):
        resp = ResponseTo(
            discovery_id=str(row["response_to_id"]),
            response_type=str(row.get("response_type") or "extend"),  # type: ignore[arg-type]
        )
    created = row.get("created_at")
    ts = created.isoformat() if hasattr(created, "isoformat") else str(created or "")
    updated = row.get("updated_at")
    up_ts = updated.isoformat() if hasattr(updated, "isoformat") else (str(updated) if updated else None)
    resolved = row.get("resolved_at")
    res_ts = resolved.isoformat() if hasattr(resolved, "isoformat") else (str(resolved) if resolved else None)
    prov = row.get("provenance")
    if isinstance(prov, str):
        try:
            prov = json.loads(prov)
        except ValueError:
            prov = None
    return DiscoveryNode(
        id=str(row["id"]),
        agent_id=str(row.get("agent_id") or "unknown"),
        type=str(row.get("type") or "note"),
        summary=str(row.get("summary") or ""),
        details=str(row.get("details") or ""),
        tags=list(row.get("tags") or []),
        severity=row.get("severity"),
        timestamp=ts,
        status=str(row.get("status") or "open"),
        related_to=list(row.get("related_to") or []),
        response_to=resp,
        responses_from=[],
        references_files=list(row.get("references_files") or []),
        resolved_at=res_ts,
        updated_at=up_ts,
        provenance=prov if isinstance(prov, dict) else None,
        closure_class=row.get("closure_class"),
    )


def _resolve_hf_snapshot_revision(model_obj: Any, repo_id: Optional[str] = None) -> Optional[str]:
    """Extract the 40-hex commit hash from a cached HF model without leaking local paths."""
    if repo_id:
        cache_root = Path(
            os.environ.get("HF_HUB_CACHE")
            or (Path.home() / ".cache/huggingface/hub")
        )
        snaps_dir = cache_root / f"models--{repo_id.replace('/', '--')}" / "snapshots"
        if snaps_dir.is_dir():
            commits = sorted(p.name for p in snaps_dir.iterdir() if _SHA_HEX_RE.match(p.name))
            if commits:
                return commits[-1]

    candidates: List[str] = []
    for attr_chain in (
        (" _first_module",),
        ("model", "config", "_name_or_path"),
        ("tokenizer", "name_or_path"),
    ):
        cur = model_obj
        for attr in attr_chain:
            cur = getattr(cur, attr.strip(), None)
            if cur is None:
                break
        if callable(cur):
            try:
                cur = cur()
                cur = getattr(cur, "auto_model", cur)
                cur = getattr(cur, "config", cur)
                cur = getattr(cur, "_name_or_path", None)
            except Exception:
                cur = None
        if isinstance(cur, str):
            candidates.append(cur)
    for raw in candidates:
        parts = Path(raw).parts
        if "snapshots" in parts:
            idx = parts.index("snapshots")
            if idx + 1 < len(parts) and _SHA_HEX_RE.match(parts[idx + 1]):
                return parts[idx + 1]
    return None


@dataclass
class QueryPrimitives:
    query_id: str
    query_text: str
    query_term_count: int
    topic: Optional[str]
    origin: Optional[str]
    relevant_ids: List[str]
    out_of_scope_ids: List[str]
    embed_ms: float
    pgvector_ranked: List[Tuple[str, float]]
    pgvector_ms: float
    fts_ranked: List[Tuple[str, float]]
    fts_operator_used: str
    fts_fallback_used: bool
    fts_and_ms: float
    fts_or_ms: float


async def _fetch_corpus_census(conn: Any, sample_vec_text: str) -> Dict[str, Any]:
    ts = await conn.fetchval("SELECT transaction_timestamp()")
    pg_version = await conn.fetchval("SHOW server_version")
    total = int(await conn.fetchval("SELECT count(*) FROM knowledge.discoveries"))
    by_status_rows = await conn.fetch(
        """
        SELECT status, count(*) AS n
        FROM knowledge.discoveries
        GROUP BY status
        ORDER BY n DESC, status
        """
    )
    by_status = {str(r["status"]): int(r["n"]) for r in by_status_rows}
    default_visible = sum(
        count for st, count in by_status.items() if st not in {"archived", "cold"}
    )

    by_type_rows = await conn.fetch(
        """
        SELECT type, count(*) AS n
        FROM knowledge.discoveries
        GROUP BY type
        ORDER BY n DESC, type
        """
    )
    by_type = {str(r["type"]): int(r["n"]) for r in by_type_rows}

    bge_stats = dict(
        await conn.fetchrow(
            """
            SELECT
                count(*) AS table_rows,
                count(e.embedding) AS non_null_embeddings,
                count(d.id) AS matched_discoveries,
                count(d.id) FILTER (WHERE d.status NOT IN ('archived', 'cold')) AS matched_visible
            FROM core.discovery_embeddings_bge_m3 e
            LEFT JOIN knowledge.discoveries d ON d.id = e.discovery_id
            """
        )
    )
    missing_bge = int(
        await conn.fetchval(
            """
            SELECT count(*)
            FROM knowledge.discoveries d
            LEFT JOIN core.discovery_embeddings_bge_m3 e ON e.discovery_id = d.id
            WHERE e.discovery_id IS NULL OR e.embedding IS NULL
            """
        )
    )

    sql_edges_rows = await conn.fetch(
        """
        SELECT edge_type, count(*) AS n,
               count(DISTINCT src_id) AS distinct_src,
               count(DISTINCT dst_id) AS distinct_dst
        FROM knowledge.discovery_edges
        GROUP BY edge_type
        ORDER BY n DESC, edge_type
        """
    )
    sql_edges = {
        str(r["edge_type"]): {
            "count": int(r["n"]),
            "distinct_src": int(r["distinct_src"]),
            "distinct_dst": int(r["distinct_dst"]),
        }
        for r in sql_edges_rows
    }

    col_link_counts = dict(
        await conn.fetchrow(
            """
            SELECT
                count(*) FILTER (WHERE cardinality(related_to) > 0) AS docs_with_related_to_col,
                coalesce(sum(cardinality(related_to)), 0) AS total_related_to_col_entries,
                count(*) FILTER (WHERE response_to_id IS NOT NULL) AS docs_with_response_to_col
            FROM knowledge.discoveries
            """
        )
    )

    age_tables = await conn.fetch(
        """
        SELECT table_name
        FROM information_schema.tables
        WHERE table_schema = 'governance_graph'
        ORDER BY table_name
        """
    )
    age_counts: Dict[str, int] = {}
    for r in age_tables:
        tname = str(r["table_name"])
        if tname.startswith("_ag_label"):
            continue
        age_counts[tname] = int(
            await conn.fetchval(f'SELECT count(*) FROM governance_graph."{tname}"')
        )

    parity: Dict[str, Any] = {}
    for sql_type, age_label in (
        ("related", "RELATED_TO"),
        ("responds_to", "RESPONDS_TO"),
        ("supersedes", "SUPERSEDES"),
    ):
        prow = await conn.fetchrow(
            f"""
            WITH sql_set AS (
                SELECT src_id, dst_id
                FROM knowledge.discovery_edges
                WHERE edge_type = '{sql_type}'
            ),
            age_set AS (
                SELECT s.properties::text::jsonb->>'id' AS src_id,
                       t.properties::text::jsonb->>'id' AS dst_id
                FROM governance_graph."{age_label}" e
                JOIN governance_graph."Discovery" s ON s.id = e.start_id
                JOIN governance_graph."Discovery" t ON t.id = e.end_id
            )
            SELECT
                (SELECT count(DISTINCT (src_id, dst_id)) FROM sql_set) AS sql_distinct,
                (SELECT count(DISTINCT (src_id, dst_id)) FROM age_set) AS age_distinct,
                (SELECT count(*) FROM (SELECT * FROM sql_set EXCEPT SELECT * FROM age_set) a) AS sql_only,
                (SELECT count(*) FROM (SELECT * FROM age_set EXCEPT SELECT * FROM sql_set) b) AS age_only
            """
        )
        parity[f"{sql_type}<->{age_label}"] = {k: int(v) for k, v in dict(prow).items()}

    plan_full = sanitize_explain_plan(
        [
            r[0]
            for r in await conn.fetch(
                """
                EXPLAIN SELECT de.discovery_id, (1 - (de.embedding <=> $1::vector)) AS similarity
                FROM core.discovery_embeddings_bge_m3 de
                WHERE de.embedding IS NOT NULL
                  AND (1 - (de.embedding <=> $1::vector)) >= 0.3
                ORDER BY de.embedding <=> $1::vector
                LIMIT 50
                """,
                sample_vec_text,
            )
        ]
    )
    plan_visible = sanitize_explain_plan(
        [
            r[0]
            for r in await conn.fetch(
                """
                EXPLAIN SELECT de.discovery_id, (1 - (de.embedding <=> $1::vector)) AS similarity
                FROM core.discovery_embeddings_bge_m3 de
                LEFT JOIN knowledge.discoveries d ON d.id = de.discovery_id
                WHERE de.embedding IS NOT NULL
                  AND (1 - (de.embedding <=> $1::vector)) >= 0.3
                  AND d.status IS DISTINCT FROM 'archived'
                  AND d.status IS DISTINCT FROM 'cold'
                ORDER BY de.embedding <=> $1::vector
                LIMIT 50
                """,
                sample_vec_text,
            )
        ]
    )

    return {
        "snapshot_utc": ts.isoformat(),
        "postgres_server_version": str(pg_version),
        "gate_threshold_discoveries": GATE_THRESHOLD_DISCOVERIES,
        "gate_reached": total >= GATE_THRESHOLD_DISCOVERIES,
        "gate_progress_ratio": round(total / GATE_THRESHOLD_DISCOVERIES, 4),
        "total_discoveries": total,
        "default_visible_discoveries": default_visible,
        "by_status": by_status,
        "by_type": by_type,
        "bge_m3_embeddings": {
            **{k: int(v) for k, v in bge_stats.items()},
            "missing_discoveries": missing_bge,
            "coverage_ratio": round(int(bge_stats["matched_discoveries"]) / total, 4)
            if total
            else 0.0,
        },
        "sql_discovery_edges": sql_edges,
        "sql_column_links": {k: int(v) for k, v in col_link_counts.items()},
        "age_governance_graph": age_counts,
        "sql_age_edge_parity": parity,
        "hnsw_ef_search": str(await conn.fetchval("SHOW hnsw.ef_search")),
        "hnsw_iterative_scan": str(await conn.fetchval("SHOW hnsw.iterative_scan")),
        "pgvector_explain_full_scope": plan_full,
        "pgvector_explain_default_visible": plan_visible,
    }


async def _run_pgvector_query(
    conn: Any,
    vec_literal: str,
    *,
    limit: int,
    min_similarity: float,
    include_archived: bool,
    include_cold: bool,
) -> Tuple[List[Tuple[str, float]], float]:
    exclusions: List[str] = []
    if not include_archived:
        exclusions.append("d.status IS DISTINCT FROM 'archived'")
    if not include_cold:
        exclusions.append("d.status IS DISTINCT FROM 'cold'")
    if exclusions:
        join_sql = "LEFT JOIN knowledge.discoveries d ON d.id = de.discovery_id"
        extra_where = " AND " + " AND ".join(exclusions)
    else:
        join_sql = ""
        extra_where = ""

    sql = f"""
        SELECT de.discovery_id, (1 - (de.embedding <=> $1::vector)) AS similarity
        FROM core.discovery_embeddings_bge_m3 de
        {join_sql}
        WHERE de.embedding IS NOT NULL
          AND (1 - (de.embedding <=> $1::vector)) >= $2{extra_where}
        ORDER BY de.embedding <=> $1::vector
        LIMIT $3
    """
    t0 = time.perf_counter()
    rows = await conn.fetch(sql, vec_literal, min_similarity, limit)
    dt_ms = (time.perf_counter() - t0) * 1000.0
    return [(str(r["discovery_id"]), float(r["similarity"])) for r in rows], dt_ms


async def _run_fts_query_with_fallback(
    conn: Any,
    query_text: str,
    *,
    limit: int,
    include_archived: bool,
    include_cold: bool,
) -> Tuple[List[Tuple[str, float]], str, bool, float, float]:
    """Match serving ``_retrieve_fts_candidates`` / ``_retrieve_hybrid_candidates`` FTS leg.

    Returns ``(ranked, op_used, fallback_used, fts_and_ms, fts_or_ms)`` so hybrid
    timing only overlaps the initial ``AND`` leg with semantic retrieval and adds
    any sequential ``OR`` fallback afterwards.
    """
    clauses: List[str] = []
    if not include_archived:
        clauses.append("AND status IS DISTINCT FROM 'archived'")
    if not include_cold:
        clauses.append("AND status IS DISTINCT FROM 'cold'")
    filter_sql = " ".join(clauses)

    sql = f"""
        SELECT id, ts_rank_cd(search_vector, websearch_to_tsquery('english', $1), 32) AS rank
        FROM knowledge.discoveries
        WHERE search_vector @@ websearch_to_tsquery('english', $1)
          {filter_sql}
        ORDER BY rank DESC, created_at DESC
        LIMIT $2
    """
    term_count = len(query_text.split())
    t_and = time.perf_counter()
    and_q = _apply_operator(query_text, operator="AND")
    rows = await conn.fetch(sql, and_q, limit)
    fts_and_ms = (time.perf_counter() - t_and) * 1000.0
    fts_or_ms = 0.0
    op_used = "AND"
    fallback_used = False
    if not rows and term_count > 1 and term_count <= 24:
        t_or = time.perf_counter()
        or_q = _apply_operator(query_text, operator="OR")
        or_rows = await conn.fetch(sql, or_q, limit)
        fts_or_ms = (time.perf_counter() - t_or) * 1000.0
        if or_rows:
            rows = or_rows
            op_used = "OR"
            fallback_used = True
    return (
        [(str(r["id"]), float(r["rank"])) for r in rows],
        op_used,
        fallback_used,
        fts_and_ms,
        fts_or_ms,
    )


async def _hydrate_shipped_missing_neighbors_ms(
    conn: Any,
    capped_missing_ids: Sequence[str],
) -> float:
    """Sequential single-connection SQL row + backlink hydration estimate for
    ``missing_ids[:30]`` inside the repeatable-read transaction.

    Note: Production ``_expand_hybrid_neighbors`` issues concurrent
    ``asyncio.gather(*(graph.get_discovery(did) ...))`` across the backend pool
    (which on ``KnowledgeGraphAGE`` checks ``age_mirror_pending``, runs a
    per-node AGE Cypher ``MATCH``, and queries SQL backlinks). Keeping a single
    ``REPEATABLE READ READ ONLY`` connection preserves snapshot isolation across
    all arms; rows using this helper are tagged
    ``latency_basis='sequential_sql_hydration_estimate'``.
    """
    if not capped_missing_ids:
        return 0.0
    t0 = time.perf_counter()
    for did in capped_missing_ids:
        await conn.fetchrow("SELECT * FROM knowledge.discoveries WHERE id = $1", did)
        await conn.fetch(
            "SELECT id FROM knowledge.discoveries WHERE response_to_id = $1 ORDER BY created_at",
            did,
        )
    return (time.perf_counter() - t0) * 1000.0


async def _fetch_sql_edges_for_seeds(
    conn: Any,
    seed_ids: Sequence[str],
) -> Tuple[List[Dict[str, Any]], float]:
    if not seed_ids:
        return [], 0.0
    t0 = time.perf_counter()
    rows = await conn.fetch(
        """
        SELECT src_id, dst_id, edge_type
        FROM knowledge.discovery_edges
        WHERE src_id = ANY($1::text[]) OR dst_id = ANY($1::text[])
        """,
        list(seed_ids),
    )
    dt_ms = (time.perf_counter() - t0) * 1000.0
    return [dict(r) for r in rows], dt_ms


class _ReadOnlyAgeHelper(GraphMixin):
    """Lightweight GraphMixin adapter bound to an existing read-only connection."""

    def __init__(self, age_graph: str = "governance_graph") -> None:
        self._age_graph = age_graph
        self._age_prepared_conns: Set[int] = set()
        self._is_superuser_cached: Optional[bool] = None
        self._graph_exists_confirmed: bool = False


async def _fetch_age_edges_for_seeds(
    age_helper: _ReadOnlyAgeHelper,
    conn: Any,
    seed_ids: Sequence[str],
    *,
    supersedes_mode: str = "successor_only",
) -> Tuple[Dict[str, List[str]], float]:
    """Query 1-hop typed neighbors via Apache AGE Cypher over ``governance_graph``."""
    if not seed_ids:
        return {}, 0.0
    seed_list = list(seed_ids)
    cypher = """
        MATCH (d:Discovery)
        WHERE d.id IN ${ids}
        OPTIONAL MATCH (d)-[:RELATED_TO]->(r_out:Discovery)
        WITH d, collect(DISTINCT r_out.id) AS rel_out
        OPTIONAL MATCH (r_in:Discovery)-[:RELATED_TO]->(d)
        WITH d, rel_out, collect(DISTINCT r_in.id) AS rel_in
        OPTIONAL MATCH (d)-[:RESPONDS_TO]->(resp_out:Discovery)
        WITH d, rel_out, rel_in, collect(DISTINCT resp_out.id) AS resp_out
        OPTIONAL MATCH (resp_in:Discovery)-[:RESPONDS_TO]->(d)
        WITH d, rel_out, rel_in, resp_out, collect(DISTINCT resp_in.id) AS resp_in
        OPTIONAL MATCH (newer:Discovery)-[:SUPERSEDES]->(d)
        WITH d, rel_out, rel_in, resp_out, resp_in, collect(DISTINCT newer.id) AS sup_in
        OPTIONAL MATCH (d)-[:SUPERSEDES]->(older:Discovery)
        WITH d.id AS seed_id, rel_out, rel_in, resp_out, resp_in, sup_in,
             collect(DISTINCT older.id) AS sup_out
        RETURN {
            seed_id: seed_id,
            rel_out: rel_out,
            rel_in: rel_in,
            resp_out: resp_out,
            resp_in: resp_in,
            sup_in: sup_in,
            sup_out: sup_out
        }
    """
    t0 = time.perf_counter()
    decoded_rows = await age_helper.graph_query(cypher, {"ids": seed_list}, conn=conn)
    dt_ms = (time.perf_counter() - t0) * 1000.0
    neighbors: Dict[str, Set[str]] = {sid: set() for sid in seed_list}
    for parsed in decoded_rows:
        if not isinstance(parsed, dict):
            continue
        sid = str(parsed.get("seed_id") or "").strip('"')
        if sid not in neighbors:
            continue
        for key in ("rel_out", "rel_in", "resp_out", "resp_in", "sup_in"):
            for item in parsed.get(key) or []:
                clean = str(item).strip('"') if item else ""
                if clean and clean != sid:
                    neighbors[sid].add(clean)
        if supersedes_mode == "bidirectional":
            for item in parsed.get("sup_out") or []:
                clean = str(item).strip('"') if item else ""
                if clean and clean != sid:
                    neighbors[sid].add(clean)
    return {sid: sorted(nbrs) for sid, nbrs in neighbors.items()}, dt_ms


def _authority_order_ids(
    candidate_ids: Sequence[str],
    docs_by_id: Mapping[str, DiscoveryNode],
    score_map: Mapping[str, float],
    *,
    include_archived: bool,
    include_cold: bool,
    pool_cap: int = FIRST_STAGE_POOL,
    top_k: int = EVAL_TOP_K,
) -> List[str]:
    filtered: List[DiscoveryNode] = []
    for did in candidate_ids:
        doc = docs_by_id.get(did)
        if doc is None:
            continue
        if not is_status_visible(
            doc.status,
            include_archived=include_archived,
            include_cold=include_cold,
        ):
            continue
        filtered.append(doc)
        if len(filtered) >= pool_cap:
            break
    ranked, _ = rank_by_authority(filtered, relevance_scores=score_map, enabled=True)
    return [doc.id for doc in ranked[:top_k]]


def _mps_sync_and_clear(torch_mod: Any) -> None:
    if getattr(torch_mod.backends, "mps", None) and torch_mod.backends.mps.is_available():
        torch_mod.mps.synchronize()
        torch_mod.mps.empty_cache()


def _score_cross_encoder_arm(
    reranker_model: Any,
    torch_mod: Any,
    query_text: str,
    candidate_ids: Sequence[str],
    docs_by_id: Mapping[str, DiscoveryNode],
    *,
    include_archived: bool,
    include_cold: bool,
    details_window: int = RERANK_DETAILS_WINDOW_SERVING,
    rerank_pool_size: int = FIRST_STAGE_POOL,
    top_k: int = EVAL_TOP_K,
    batch_size: int = 4,
    score_cache: Optional[Dict[Tuple[str, str, int], float]] = None,
    force_uncached_timing: bool = False,
    fallback_per_pair_ms: float = 0.0,
) -> Tuple[List[str], float, float]:
    """Score candidates with the cross-encoder and apply authority ranking.

    When ``force_uncached_timing=True`` (used on ``hybrid_rrf_rerank`` across all
    four corpus/scope slices), runs a full uncached ``predict()`` pass with MPS
    synchronization so wall-clock ``rerank_ms`` is measured directly, then
    populates ``score_cache`` so secondary arms (``semantic_rerank``,
    ``hybrid_rrf_graph_sql_rerank``) only invoke the GPU on unseen residual
    candidates while estimating pool latency proportionally when cached.
    """
    filtered: List[DiscoveryNode] = []
    for did in candidate_ids:
        doc = docs_by_id.get(did)
        if doc is None:
            continue
        if not is_status_visible(
            doc.status,
            include_archived=include_archived,
            include_cold=include_cold,
        ):
            continue
        filtered.append(doc)
        if len(filtered) >= rerank_pool_size:
            break

    if not filtered:
        return [], 0.0, 0.0

    def _predict_pairs(pair_list: List[Tuple[str, str]]) -> List[float]:
        _mps_sync_and_clear(torch_mod)
        try:
            preds = reranker_model.predict(
                pair_list,
                batch_size=batch_size,
                show_progress_bar=False,
            )
        except RuntimeError as exc:
            if "MPS backend out of memory" not in str(exc):
                raise
            # Host unified-memory contention fallback: clear pool and score 1-by-1
            gc.collect()
            _mps_sync_and_clear(torch_mod)
            preds = reranker_model.predict(
                pair_list,
                batch_size=1,
                show_progress_bar=False,
            )
        if getattr(torch_mod.backends, "mps", None) and torch_mod.backends.mps.is_available():
            torch_mod.mps.synchronize()
        out = [float(s) for s in preds]
        _mps_sync_and_clear(torch_mod)
        return out

    if force_uncached_timing or score_cache is None:
        pairs = [
            (query_text, f"{doc.summary}\n{(doc.details or '')[:details_window]}")
            for doc in filtered
        ]
        t0 = time.perf_counter()
        scores_list = _predict_pairs(pairs)
        rerank_ms = (time.perf_counter() - t0) * 1000.0
        if score_cache is not None:
            for doc, sc in zip(filtered, scores_list):
                score_cache[(query_text, doc.id, details_window)] = sc
        per_pair_ms = rerank_ms / len(filtered)
    else:
        missing_docs = [
            doc for doc in filtered if (query_text, doc.id, details_window) not in score_cache
        ]
        new_ms = 0.0
        if missing_docs:
            pairs = [
                (query_text, f"{doc.summary}\n{(doc.details or '')[:details_window]}")
                for doc in missing_docs
            ]
            t0 = time.perf_counter()
            new_scores = _predict_pairs(pairs)
            new_ms = (time.perf_counter() - t0) * 1000.0
            for doc, sc in zip(missing_docs, new_scores):
                score_cache[(query_text, doc.id, details_window)] = sc
        scores_list = [score_cache[(query_text, doc.id, details_window)] for doc in filtered]
        cached_count = len(filtered) - len(missing_docs)
        rerank_ms = new_ms + (cached_count * fallback_per_pair_ms)
        per_pair_ms = rerank_ms / len(filtered)

    scored_pairs = sorted(
        zip(filtered, scores_list),
        key=lambda item: item[1],
        reverse=True,
    )
    rerank_score_map = {doc.id: score for doc, score in scored_pairs}
    reranked_docs = [doc for doc, _ in scored_pairs]
    final_docs, _ = rank_by_authority(
        reranked_docs,
        relevance_scores=rerank_score_map,
        enabled=True,
    )
    return [doc.id for doc in final_docs[:top_k]], rerank_ms, per_pair_ms


def _expansion_diagnostics(
    pre_fused: Sequence[Tuple[str, float]],
    post_fused: Sequence[Tuple[str, float]],
    docs_by_id: Mapping[str, DiscoveryNode],
    *,
    include_archived: bool,
    include_cold: bool,
    final_top20: Sequence[str],
) -> Dict[str, int]:
    pre_ids = {did for did, _ in pre_fused}
    post_visible = [
        did
        for did, _ in post_fused
        if did in docs_by_id
        and is_status_visible(
            docs_by_id[did].status,
            include_archived=include_archived,
            include_cold=include_cold,
        )
    ]
    added_all = [did for did, _ in post_fused if did not in pre_ids]
    entered_50 = [did for did in post_visible[:50] if did not in pre_ids]
    entered_20 = [did for did in final_top20 if did not in pre_ids]
    return {
        "added_to_fused": len(added_all),
        "entered_top50": len(entered_50),
        "entered_top20": len(entered_20),
    }


ARM_ORDER: Tuple[str, ...] = (
    "fts_lexical",
    "semantic_pgvector",
    "semantic_rerank",
    "serving_auto",
    "serving_auto_rerank",
    "hybrid_rrf",
    "hybrid_rrf_rerank",
    "hybrid_rrf_graph_shipped",
    "hybrid_rrf_graph_sql_all",
    "hybrid_rrf_graph_sql_all_bidir_sup",
    "hybrid_rrf_graph_sql_related",
    "hybrid_rrf_graph_sql_responds",
    "hybrid_rrf_graph_sql_supersedes",
    "hybrid_rrf_graph_age_all",
    "hybrid_rrf_graph_sql_rerank",
)


async def evaluate_corpus_scope(
    conn: Any,
    *,
    age_helper: _ReadOnlyAgeHelper,
    torch_mod: Any,
    corpus_name: str,
    labels_path: Path,
    pairs: Sequence[Mapping[str, Any]],
    docs_by_id: Mapping[str, DiscoveryNode],
    query_embeddings: Mapping[str, Tuple[str, float]],
    reranker_model: Any,
    include_archived: bool,
    include_cold: bool,
) -> Dict[str, Any]:
    """Run all 13 retrieval arms on one (label corpus, visibility scope) slice."""
    scope_name = "full_scope" if (include_archived and include_cold) else "default_visible"

    all_target_ids = sorted({str(rid) for pair in pairs for rid in pair.get("relevant_ids") or []})
    target_statuses: Dict[str, str] = {}
    for tid in all_target_ids:
        doc = docs_by_id.get(tid)
        target_statuses[tid] = doc.status if doc is not None else "missing"

    out_of_scope_ids = {
        tid
        for tid, st in target_statuses.items()
        if not is_status_visible(
            st,
            include_archived=include_archived,
            include_cold=include_cold,
        )
    }
    by_target_status: Dict[str, int] = {}
    for st in target_statuses.values():
        by_target_status[st] = by_target_status.get(st, 0) + 1

    arms_per_query: Dict[str, List[Dict[str, Any]]] = {arm: [] for arm in ARM_ORDER}
    sql_vs_age_rank_mismatches = 0
    sql_edge_latencies: List[float] = []
    age_edge_latencies: List[float] = []

    for idx, pair in enumerate(pairs):
        qtext = str(pair["query"])
        qid = str(pair.get("query_id") or f"{corpus_name}_q{idx + 1:02d}")
        topic = pair.get("topic")
        origin = pair.get("origin")
        rel_ids = [str(r) for r in pair["relevant_ids"]]
        decayed_here = sorted(set(rel_ids) & out_of_scope_ids)

        vec_literal, embed_ms = query_embeddings[qtext]

        pgvec_ranked, pgvec_ms = await _run_pgvector_query(
            conn,
            vec_literal,
            limit=FIRST_STAGE_POOL,
            min_similarity=0.3,
            include_archived=include_archived,
            include_cold=include_cold,
        )
        fts_ranked, fts_op, fts_fb, fts_and_ms, fts_or_ms = await _run_fts_query_with_fallback(
            conn,
            qtext,
            limit=FIRST_STAGE_POOL,
            include_archived=include_archived,
            include_cold=include_cold,
        )
        fts_total_ms = fts_and_ms + fts_or_ms
        q_term_count = len(qtext.split())

        prim = QueryPrimitives(
            query_id=qid,
            query_text=qtext,
            query_term_count=q_term_count,
            topic=str(topic) if topic else None,
            origin=str(origin) if origin else None,
            relevant_ids=rel_ids,
            out_of_scope_ids=decayed_here,
            embed_ms=embed_ms,
            pgvector_ranked=pgvec_ranked,
            pgvector_ms=pgvec_ms,
            fts_ranked=fts_ranked,
            fts_operator_used=fts_op,
            fts_fallback_used=fts_fb,
            fts_and_ms=fts_and_ms,
            fts_or_ms=fts_or_ms,
        )

        def _record(
            arm_name: str,
            ranked_ids: List[str],
            latency_ms: float,
            extra: Optional[Dict[str, Any]] = None,
            *,
            latency_basis: str = "measured_uncached",
        ) -> None:
            entry: Dict[str, Any] = {
                "query_id": prim.query_id,
                "query_term_count": prim.query_term_count,
                "topic": prim.topic,
                "origin": prim.origin,
                "relevant_ids": prim.relevant_ids,
                "out_of_scope_ids": prim.out_of_scope_ids,
                **score_query_ranking(ranked_ids, prim.relevant_ids, top_k=EVAL_TOP_K),
                "latency_ms": round(latency_ms, 2),
                "latency_basis": latency_basis,
                "top5_ids": ranked_ids[:5],
            }
            if extra:
                entry.update(extra)
            arms_per_query[arm_name].append(entry)

        # 1. Lexical FTS
        fts_ids = [did for did, _ in fts_ranked]
        fts_scores = dict(fts_ranked)
        fts_final = _authority_order_ids(
            fts_ids,
            docs_by_id,
            fts_scores,
            include_archived=include_archived,
            include_cold=include_cold,
        )
        _record("fts_lexical", fts_final, fts_total_ms, {"fts_operator": fts_op})

        # 2. Semantic pgvector (with serving FTS fallback when <0.3 returns empty)
        sem_ids = [did for did, _ in pgvec_ranked]
        sem_scores = dict(pgvec_ranked)
        sem_final = _authority_order_ids(
            sem_ids,
            docs_by_id,
            sem_scores,
            include_archived=include_archived,
            include_cold=include_cold,
        )
        sem_lat = embed_ms + pgvec_ms
        if not sem_final and fts_final:
            sem_final = list(fts_final)
            sem_lat += fts_total_ms
        _record("semantic_pgvector", sem_final, sem_lat)

        # 3. Forced Hybrid RRF (search_mode='hybrid' / retrieval_eval.py --hybrid)
        fts_weight = 0.5 if fts_fb else 1.0
        t_fuse = time.perf_counter()
        fused = (
            rrf_fuse([sem_ids, fts_ids], k=60, weights=[1.0, fts_weight])
            if fts_weight != 1.0
            else rrf_fuse([sem_ids, fts_ids], k=60)
        )
        fuse_ms = (time.perf_counter() - t_fuse) * 1000.0
        hybrid_first_stage_ms = compute_hybrid_first_stage_ms(
            embed_ms=embed_ms,
            pgvec_ms=pgvec_ms,
            fts_and_ms=fts_and_ms,
            fts_or_ms=fts_or_ms,
            fuse_ms=fuse_ms,
        )
        fused_ids = [did for did, _ in fused]
        fused_scores = dict(fused)
        hybrid_final = _authority_order_ids(
            fused_ids,
            docs_by_id,
            fused_scores,
            include_archived=include_archived,
            include_cold=include_cold,
        )
        _record("hybrid_rrf", hybrid_final, hybrid_first_stage_ms)

        # 4. Serving Auto Mode (search_mode='auto' + UNITARES_ENABLE_HYBRID=1:
        # skips hybrid RRF when query_term_count > 12 per handlers.py:767-772)
        auto_uses_hybrid = q_term_count <= AUTO_HYBRID_MAX_TERMS
        auto_final = hybrid_final if auto_uses_hybrid else sem_final
        auto_lat = hybrid_first_stage_ms if auto_uses_hybrid else sem_lat
        _record(
            "serving_auto",
            auto_final,
            auto_lat,
            {"auto_routed_mode": "hybrid_rrf" if auto_uses_hybrid else "semantic_pgvector"},
        )

        # 5. Hybrid RRF + Cross-Encoder Reranker (uncached full-pool timing per query)
        query_ce_cache: Dict[Tuple[str, str, int], float] = {}
        hyb_rerank_final, hyb_rerank_ms, per_pair_ms = _score_cross_encoder_arm(
            reranker_model,
            torch_mod,
            qtext,
            fused_ids,
            docs_by_id,
            include_archived=include_archived,
            include_cold=include_cold,
            details_window=RERANK_DETAILS_WINDOW_SERVING,
            rerank_pool_size=FIRST_STAGE_POOL,
            score_cache=query_ce_cache,
            force_uncached_timing=True,
        )
        _record(
            "hybrid_rrf_rerank",
            hyb_rerank_final,
            hybrid_first_stage_ms + hyb_rerank_ms,
            {"rerank_ms": round(hyb_rerank_ms, 2)},
            latency_basis="measured_uncached",
        )

        # 6. Semantic + Cross-Encoder Reranker
        # Force uncached timing on >12-term queries so serving_auto_rerank has 100%
        # directly measured uncached latency on every query; reuse score_cache on <=12-term queries.
        sem_pool_ids = sem_ids if sem_ids else fts_ids
        sem_rerank_final, sem_rerank_ms, _ = _score_cross_encoder_arm(
            reranker_model,
            torch_mod,
            qtext,
            sem_pool_ids,
            docs_by_id,
            include_archived=include_archived,
            include_cold=include_cold,
            details_window=RERANK_DETAILS_WINDOW_SERVING,
            rerank_pool_size=FIRST_STAGE_POOL,
            score_cache=query_ce_cache,
            force_uncached_timing=not auto_uses_hybrid,
            fallback_per_pair_ms=per_pair_ms,
        )
        _record(
            "semantic_rerank",
            sem_rerank_final,
            sem_lat + sem_rerank_ms,
            {"rerank_ms": round(sem_rerank_ms, 2)},
            latency_basis="hybrid_cache_interpolated",
        )

        # 7. Serving Auto + Cross-Encoder Reranker (100% directly measured uncached!)
        auto_rerank_final = hyb_rerank_final if auto_uses_hybrid else sem_rerank_final
        auto_rerank_lat = (
            (hybrid_first_stage_ms + hyb_rerank_ms)
            if auto_uses_hybrid
            else (sem_lat + sem_rerank_ms)
        )
        _record(
            "serving_auto_rerank",
            auto_rerank_final,
            auto_rerank_lat,
            {
                "auto_routed_mode": "hybrid_rrf_rerank" if auto_uses_hybrid else "semantic_rerank",
                "rerank_ms": round(hyb_rerank_ms if auto_uses_hybrid else sem_rerank_ms, 2),
            },
            latency_basis="measured_uncached",
        )

        # Top-10 RRF seeds for 1-hop graph expansion arms
        seed_ids = [did for did, _ in fused[:10]]
        initial_pool_ids = set(sem_ids) | set(fts_ids)

        # 8. Shipped column-based expansion (related_to + response_to + missing_ids[:30] DB hydration)
        t_ship = time.perf_counter()
        shipped_nbrs = build_shipped_column_neighbors(docs_by_id, seed_ids)
        shipped_fused_raw = expand_with_neighbors(fused, shipped_nbrs, edge_weight=0.5, max_seeds=10)
        shipped_fused, capped_missing = apply_shipped_pool_cap(
            initial_pool_ids,
            shipped_fused_raw,
            max_missing_fetch=SHIPPED_EXPANSION_MISSING_CAP,
        )
        ship_cpu_ms = (time.perf_counter() - t_ship) * 1000.0
        ship_db_ms = await _hydrate_shipped_missing_neighbors_ms(conn, capped_missing)
        shipped_final = _authority_order_ids(
            [did for did, _ in shipped_fused],
            docs_by_id,
            dict(shipped_fused),
            include_archived=include_archived,
            include_cold=include_cold,
        )
        _record(
            "hybrid_rrf_graph_shipped",
            shipped_final,
            hybrid_first_stage_ms + ship_cpu_ms + ship_db_ms,
            {
                "missing_hydrated_count": len(capped_missing),
                "hydration_db_ms": round(ship_db_ms, 3),
                "expansion": _expansion_diagnostics(
                    fused,
                    shipped_fused,
                    docs_by_id,
                    include_archived=include_archived,
                    include_cold=include_cold,
                    final_top20=shipped_final,
                ),
            },
            latency_basis="sequential_sql_hydration_estimate",
        )

        # Fetch canonical SQL discovery_edges once per query (covers all SQL edge arms)
        sql_edge_rows, sql_edge_ms = await _fetch_sql_edges_for_seeds(conn, seed_ids)
        sql_edge_latencies.append(sql_edge_ms)

        for arm_name, allowed_types, sup_mode in (
            ("hybrid_rrf_graph_sql_all", {"related", "responds_to", "supersedes"}, "successor_only"),
            ("hybrid_rrf_graph_sql_all_bidir_sup", {"related", "responds_to", "supersedes"}, "bidirectional"),
            ("hybrid_rrf_graph_sql_related", {"related"}, "successor_only"),
            ("hybrid_rrf_graph_sql_responds", {"responds_to"}, "successor_only"),
            ("hybrid_rrf_graph_sql_supersedes", {"supersedes"}, "successor_only"),
        ):
            t_exp = time.perf_counter()
            nbrs = build_sql_edge_neighbors(
                sql_edge_rows,
                seed_ids,
                allowed_edge_types=allowed_types,
                supersedes_mode=sup_mode,
            )
            exp_fused = expand_with_neighbors(fused, nbrs, edge_weight=0.5, max_seeds=10)
            exp_cpu_ms = (time.perf_counter() - t_exp) * 1000.0
            exp_final = _authority_order_ids(
                [did for did, _ in exp_fused],
                docs_by_id,
                dict(exp_fused),
                include_archived=include_archived,
                include_cold=include_cold,
            )
            _record(
                arm_name,
                exp_final,
                hybrid_first_stage_ms + sql_edge_ms + exp_cpu_ms,
                {
                    "edge_query_ms": round(sql_edge_ms, 3),
                    "expansion": _expansion_diagnostics(
                        fused,
                        exp_fused,
                        docs_by_id,
                        include_archived=include_archived,
                        include_cold=include_cold,
                        final_top20=exp_final,
                    ),
                },
            )
            if arm_name == "hybrid_rrf_graph_sql_all":
                sql_all_fused = exp_fused
                sql_all_final = exp_final

        # 13. Apache AGE Cypher 1-hop typed-edge expansion (RELATED_TO + RESPONDS_TO + SUPERSEDES)
        age_nbrs, age_edge_ms = await _fetch_age_edges_for_seeds(
            age_helper,
            conn,
            seed_ids,
            supersedes_mode="successor_only",
        )
        age_edge_latencies.append(age_edge_ms)
        t_age_exp = time.perf_counter()
        age_fused = expand_with_neighbors(fused, age_nbrs, edge_weight=0.5, max_seeds=10)
        age_cpu_ms = (time.perf_counter() - t_age_exp) * 1000.0
        age_final = _authority_order_ids(
            [did for did, _ in age_fused],
            docs_by_id,
            dict(age_fused),
            include_archived=include_archived,
            include_cold=include_cold,
        )
        if age_final != sql_all_final:
            sql_vs_age_rank_mismatches += 1
        _record(
            "hybrid_rrf_graph_age_all",
            age_final,
            hybrid_first_stage_ms + age_edge_ms + age_cpu_ms,
            {
                "edge_query_ms": round(age_edge_ms, 3),
                "expansion": _expansion_diagnostics(
                    fused,
                    age_fused,
                    docs_by_id,
                    include_archived=include_archived,
                    include_cold=include_cold,
                    final_top20=age_final,
                ),
            },
        )

        # 15. Combined Hybrid RRF + SQL Typed-Edge Expansion + Cross-Encoder Reranker
        # Build expanded candidate pool that admits only genuine 1-hop graph neighbors
        # (never pre-expansion RRF overflow ranks 51..100), capping total pairs at 60.
        combined_pool_ids = select_combined_rerank_pool(
            fused,
            sql_all_fused,
            first_stage_pool=FIRST_STAGE_POOL,
            max_added_neighbors=10,
        )
        comb_final, comb_rerank_ms, _ = _score_cross_encoder_arm(
            reranker_model,
            torch_mod,
            qtext,
            combined_pool_ids,
            docs_by_id,
            include_archived=include_archived,
            include_cold=include_cold,
            details_window=RERANK_DETAILS_WINDOW_SERVING,
            rerank_pool_size=len(combined_pool_ids),
            score_cache=query_ce_cache,
            force_uncached_timing=False,
            fallback_per_pair_ms=per_pair_ms,
        )
        _record(
            "hybrid_rrf_graph_sql_rerank",
            comb_final,
            hybrid_first_stage_ms + sql_edge_ms + comb_rerank_ms,
            {"rerank_ms": round(comb_rerank_ms, 2)},
            latency_basis="hybrid_cache_interpolated",
        )
        if (idx + 1) % 10 == 0 or (idx + 1) == len(pairs):
            print(f"  [{corpus_name}:{scope_name}] {idx + 1}/{len(pairs)} queries scored", flush=True)

    arms_agg: Dict[str, Any] = {}
    for arm in ARM_ORDER:
        arms_agg[arm] = aggregate_arm_rows(
            arms_per_query[arm],
            labels_out_of_scope=len(out_of_scope_ids),
            labels_total=len(all_target_ids),
        )

    # Origin stratification when present (logged vs authored_paraphrase in pilot_48)
    origins = sorted({str(p.get("origin")) for p in pairs if p.get("origin")})
    by_origin: Dict[str, Dict[str, Any]] = {}
    for orig in origins:
        by_origin[orig] = {}
        for arm in ARM_ORDER:
            sub_rows = [r for r in arms_per_query[arm] if r.get("origin") == orig]
            by_origin[orig][arm] = aggregate_arm_rows(
                sub_rows,
                labels_out_of_scope=0,
                labels_total=len({tid for r in sub_rows for tid in r["relevant_ids"]}),
            )

    # Post-attrition diagnostic slice for default_visible when some queries have all targets archived/cold
    in_scope_slice: Optional[Dict[str, Any]] = None
    if out_of_scope_ids:
        eligible_qids = {
            r["query_id"]
            for r in arms_per_query["hybrid_rrf"]
            if set(r["relevant_ids"]) - set(r["out_of_scope_ids"])
        }
        in_scope_arms: Dict[str, Any] = {}
        for arm in ARM_ORDER:
            sub_rows = [r for r in arms_per_query[arm] if r["query_id"] in eligible_qids]
            in_scope_arms[arm] = aggregate_arm_rows(
                sub_rows,
                labels_out_of_scope=0,
                labels_total=len(set(all_target_ids) - out_of_scope_ids),
            )
        in_scope_slice = {
            "note": (
                "Post-attrition diagnostic slice restricted to queries with >=1 target "
                "still visible in default scope; primary tables above retain all queries "
                "to keep the denominator constant."
            ),
            "eligible_query_count": len(eligible_qids),
            "excluded_all_decayed_query_count": len(pairs) - len(eligible_qids),
            "arms": in_scope_arms,
        }

    # Paired comparisons against hybrid_rrf AND against serving_auto
    paired_vs_hybrid: Dict[str, Any] = {}
    base_rows = arms_per_query["hybrid_rrf"]
    for cand_arm in (
        "fts_lexical",
        "semantic_pgvector",
        "semantic_rerank",
        "serving_auto",
        "serving_auto_rerank",
        "hybrid_rrf_rerank",
        "hybrid_rrf_graph_shipped",
        "hybrid_rrf_graph_sql_all",
        "hybrid_rrf_graph_age_all",
        "hybrid_rrf_graph_sql_rerank",
    ):
        paired_vs_hybrid[cand_arm] = {
            metric: paired_comparison(base_rows, arms_per_query[cand_arm], metric=metric)
            for metric in ("ndcg@10", "mrr", "recall@5", "recall@20")
        }

    paired_vs_serving_auto = {
        "serving_auto_rerank": {
            metric: paired_comparison(
                arms_per_query["serving_auto"],
                arms_per_query["serving_auto_rerank"],
                metric=metric,
            )
            for metric in ("ndcg@10", "mrr", "recall@5", "recall@20")
        }
    }

    compact_queries: List[Dict[str, Any]] = []
    for q_idx in range(len(pairs)):
        base_q = arms_per_query["hybrid_rrf"][q_idx]
        compact_queries.append(
            {
                "query_id": base_q["query_id"],
                "query_term_count": base_q["query_term_count"],
                "topic": base_q["topic"],
                "origin": base_q["origin"],
                "relevant_count": len(base_q["relevant_ids"]),
                "out_of_scope_count": len(base_q["out_of_scope_ids"]),
                "arms": {
                    arm: {
                        "rank": arms_per_query[arm][q_idx]["first_hit_rank"],
                        "ndcg@10": round(float(arms_per_query[arm][q_idx]["ndcg@10"]), 4),
                        "mrr": round(float(arms_per_query[arm][q_idx]["mrr"]), 4),
                        "recall@20": round(float(arms_per_query[arm][q_idx]["recall@20"]), 4),
                        "latency_ms": arms_per_query[arm][q_idx]["latency_ms"],
                    }
                    for arm in (
                        "fts_lexical",
                        "semantic_pgvector",
                        "semantic_rerank",
                        "serving_auto",
                        "serving_auto_rerank",
                        "hybrid_rrf",
                        "hybrid_rrf_rerank",
                        "hybrid_rrf_graph_shipped",
                        "hybrid_rrf_graph_sql_all",
                        "hybrid_rrf_graph_age_all",
                        "hybrid_rrf_graph_sql_rerank",
                    )
                },
            }
        )

    sql_edge_summary = summarize_series(sql_edge_latencies, decimals=3)
    age_edge_summary = summarize_series(age_edge_latencies, decimals=3)
    speedup_p50 = (
        round(float(age_edge_summary["p50"]) / float(sql_edge_summary["p50"]), 1)
        if sql_edge_summary["p50"]
        else None
    )
    try:
        rel_labels_path = str(labels_path.resolve().relative_to(REPO_ROOT))
    except ValueError:
        rel_labels_path = labels_path.name

    return {
        "corpus_name": corpus_name,
        "scope": scope_name,
        "include_archived": include_archived,
        "include_cold": include_cold,
        "labels_path": rel_labels_path,
        "labels_sha256": sha256_file(labels_path),
        "query_count": len(pairs),
        "queries_over_auto_hybrid_12_term_cap": sum(
            1 for r in arms_per_query["hybrid_rrf"] if r["query_term_count"] > AUTO_HYBRID_MAX_TERMS
        ),
        "label_health": {
            "unique_target_ids": len(all_target_ids),
            "by_status": dict(sorted(by_target_status.items())),
            "out_of_scope_count": len(out_of_scope_ids),
            "out_of_scope_ids": sorted(out_of_scope_ids),
            "queries_with_any_decayed_target": sum(
                1 for r in arms_per_query["hybrid_rrf"] if r["out_of_scope_ids"]
            ),
            "queries_with_all_targets_decayed": sum(
                1
                for r in arms_per_query["hybrid_rrf"]
                if len(r["out_of_scope_ids"]) == len(r["relevant_ids"])
            ),
        },
        "edge_backend_comparison": {
            "sql_vs_age_top20_rank_mismatches": sql_vs_age_rank_mismatches,
            "age_vs_sql_p50_speedup_ratio": speedup_p50,
            "sql_edge_query_ms": sql_edge_summary,
            "age_cypher_edge_query_ms": age_edge_summary,
        },
        "arms": arms_agg,
        "by_origin": by_origin,
        "in_scope_only_diagnostic": in_scope_slice,
        "paired_vs_hybrid_rrf": paired_vs_hybrid,
        "paired_vs_serving_auto": paired_vs_serving_auto,
        "per_query": compact_queries,
    }


def collect_git_provenance(
    repo_root: Path = REPO_ROOT,
    *,
    script_path: Optional[Path] = None,
    ignore_relpaths: Sequence[str] = (),
) -> Dict[str, Any]:
    """Capture HEAD commit SHA, working-tree cleanliness, and script SHA-256."""
    target_script = (script_path or Path(__file__)).resolve()
    script_sha256 = hashlib.sha256(target_script.read_bytes()).hexdigest()
    git_sha = subprocess.check_output(
        ["git", "-C", str(repo_root), "rev-parse", "HEAD"],
        text=True,
    ).strip()
    status_out = subprocess.check_output(
        ["git", "-C", str(repo_root), "status", "--porcelain", "--untracked-files=normal"],
        text=True,
    )
    ignored = {p.strip("/") for p in ignore_relpaths if p}
    dirty_lines: List[str] = []
    for raw_line in status_out.splitlines():
        if not raw_line.strip():
            continue
        rel = raw_line[3:].strip().strip('"')
        if " -> " in rel:
            rel = rel.split(" -> ", 1)[1].strip().strip('"')
        if rel in ignored:
            continue
        dirty_lines.append(raw_line)
    return {
        "git_sha": git_sha,
        "git_dirty": bool(dirty_lines),
        "script_sha256": script_sha256,
    }


async def run_benchmark(
    *,
    database: str,
    seed_labels_path: Path,
    pilot_labels_path: Path,
    allow_hf_online: bool = False,
    ignore_dirty_relpaths: Sequence[str] = (),
) -> Dict[str, Any]:
    if not allow_hf_online:
        os.environ.setdefault("HF_HUB_OFFLINE", "1")
        os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")

    import asyncpg
    import torch
    from sentence_transformers import CrossEncoder, SentenceTransformer

    seed_pairs = json.loads(seed_labels_path.read_text())["pairs"]
    pilot_pairs = json.loads(pilot_labels_path.read_text())["pairs"]

    # Load and warm up embedder first, encode all unique queries, then release
    # embedder MPS memory before loading the 568M-param CrossEncoder (co-residency
    # with batch_size=32 in float32 exhausted unified MPS memory at 5.96 GiB).
    t_emb_load = time.perf_counter()
    embedder = SentenceTransformer("BAAI/bge-m3")
    bge_load_ms = (time.perf_counter() - t_emb_load) * 1000.0
    embedder_device = str(embedder.device)
    embedder_revision = _resolve_hf_snapshot_revision(embedder, "BAAI/bge-m3")
    t_emb_warm = time.perf_counter()
    _ = embedder.encode("warmup query for kernel compilation", normalize_embeddings=True, show_progress_bar=False)
    _mps_sync_and_clear(torch)
    bge_warmup_ms = (time.perf_counter() - t_emb_warm) * 1000.0

    # Encode each unique query once with warm per-query timing
    unique_queries = list(
        dict.fromkeys([str(p["query"]) for p in seed_pairs] + [str(p["query"]) for p in pilot_pairs])
    )
    query_embeddings: Dict[str, Tuple[str, float]] = {}
    for qtext in unique_queries:
        if getattr(torch.backends, "mps", None) and torch.backends.mps.is_available():
            torch.mps.synchronize()
        t0 = time.perf_counter()
        vec = embedder.encode(qtext, normalize_embeddings=True, show_progress_bar=False)
        if getattr(torch.backends, "mps", None) and torch.backends.mps.is_available():
            torch.mps.synchronize()
        dt_ms = (time.perf_counter() - t0) * 1000.0
        vec_literal = "[" + ",".join(f"{float(x):.9g}" for x in vec.tolist()) + "]"
        query_embeddings[qtext] = (vec_literal, dt_ms)

    del embedder
    gc.collect()
    _mps_sync_and_clear(torch)

    use_bf16 = bool(getattr(torch.backends, "mps", None) and torch.backends.mps.is_available())
    ce_kwargs: Dict[str, Any] = (
        {"model_kwargs": {"dtype": torch.bfloat16}} if use_bf16 else {}
    )
    t_ce_load = time.perf_counter()
    reranker_model = CrossEncoder("BAAI/bge-reranker-v2-m3", **ce_kwargs)
    ce_load_ms = (time.perf_counter() - t_ce_load) * 1000.0
    reranker_device = str(reranker_model.model.device)
    reranker_dtype = "bfloat16" if use_bf16 else "float32"
    reranker_revision = _resolve_hf_snapshot_revision(reranker_model, "BAAI/bge-reranker-v2-m3")
    t_ce_warm = time.perf_counter()
    _ = reranker_model.predict(
        [("warmup query", "warmup document summary\nwarmup details")],
        batch_size=4,
        show_progress_bar=False,
    )
    _mps_sync_and_clear(torch)
    ce_warmup_ms = (time.perf_counter() - t_ce_warm) * 1000.0

    conn = await asyncpg.connect(database=database, command_timeout=120)
    age_helper = _ReadOnlyAgeHelper("governance_graph")
    try:
        await age_helper._prepare_age_connection(conn)
        age_helper._mark_age_conn_prepared(conn)
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            await conn.execute("SET LOCAL statement_timeout = '120s'")
            await conn.execute("SET LOCAL TIME ZONE 'UTC'")
            await conn.execute("SET LOCAL search_path = ag_catalog, core, audit, public")
            await conn.execute("SET LOCAL hnsw.iterative_scan = relaxed_order")

            sample_vec_literal = query_embeddings[unique_queries[0]][0]
            census = await _fetch_corpus_census(conn, sample_vec_literal)

            all_rows = await conn.fetch("SELECT * FROM knowledge.discoveries")
            docs_by_id = {str(r["id"]): _row_to_node(r) for r in all_rows}

            runs: Dict[str, Any] = {}
            for cname, lpath, cpairs in (
                ("seed_22", seed_labels_path, seed_pairs),
                ("pilot_48", pilot_labels_path, pilot_pairs),
            ):
                for inc_arch, inc_cold, skey in (
                    (True, True, "full_scope"),
                    (False, False, "default_visible"),
                ):
                    run_key = f"{cname}_{skey}"
                    print(f"[benchmark] running {run_key} ({len(cpairs)} queries)...", flush=True)
                    runs[run_key] = await evaluate_corpus_scope(
                        conn,
                        age_helper=age_helper,
                        torch_mod=torch,
                        corpus_name=cname,
                        labels_path=lpath,
                        pairs=cpairs,
                        docs_by_id=docs_by_id,
                        query_embeddings=query_embeddings,
                        reranker_model=reranker_model,
                        include_archived=inc_arch,
                        include_cold=inc_cold,
                    )
    finally:
        await conn.close()

    provenance = collect_git_provenance(
        REPO_ROOT,
        script_path=Path(__file__),
        ignore_relpaths=ignore_dirty_relpaths,
    )

    return {
        "schema_version": 1,
        "issue": "cirwel/unitares#1699",
        "git_sha": provenance["git_sha"],
        "git_dirty": provenance["git_dirty"],
        "script_sha256": provenance["script_sha256"],
        "environment": {
            "python_version": platform.python_version(),
            "platform": f"{platform.system()}-{platform.machine()}",
            "torch_version": str(torch.__version__),
            "mps_available": bool(torch.backends.mps.is_available()),
            "embedder_model": "BAAI/bge-m3",
            "embedder_device": embedder_device,
            "embedder_revision": embedder_revision,
            "embedder_cold_load_ms": round(bge_load_ms, 1),
            "embedder_warmup_ms": round(bge_warmup_ms, 1),
            "warm_query_embed_ms": summarize_series(
                [dt for _, dt in query_embeddings.values()],
                decimals=2,
            ),
            "reranker_model": "BAAI/bge-reranker-v2-m3",
            "reranker_device": reranker_device,
            "reranker_dtype": reranker_dtype,
            "reranker_revision": reranker_revision,
            "reranker_batch_size": 4,
            "reranker_cold_load_ms": round(ce_load_ms, 1),
            "reranker_warmup_ms": round(ce_warmup_ms, 1),
        },
        "corpus_census": census,
        "runs": runs,
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", default="governance", help="PostgreSQL database name")
    parser.add_argument("--seed-labels", type=Path, default=DEFAULT_LABELS_SEED)
    parser.add_argument("--pilot-labels", type=Path, default=DEFAULT_LABELS_PILOT)
    parser.add_argument("--output", type=Path, required=True, help="Output JSON receipt path")
    parser.add_argument(
        "--allow-hf-online",
        action="store_true",
        help="Allow HuggingFace Hub network lookups when models are not cached locally",
    )
    args = parser.parse_args(argv)

    ignore_rel: List[str] = []
    try:
        ignore_rel.append(args.output.resolve().relative_to(REPO_ROOT.resolve()).as_posix())
    except ValueError:
        pass

    result = asyncio.run(
        run_benchmark(
            database=args.database,
            seed_labels_path=args.seed_labels,
            pilot_labels_path=args.pilot_labels,
            allow_hf_online=args.allow_hf_online,
            ignore_dirty_relpaths=ignore_rel,
        )
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2, allow_nan=False) + "\n")

    census = result["corpus_census"]
    print(
        f"Snapshot {census['snapshot_utc']} — N={census['total_discoveries']} discoveries "
        f"(default-visible={census['default_visible_discoveries']}, "
        f"gate={census['gate_threshold_discoveries']}, reached={census['gate_reached']})\n"
    )
    for run_key, run_data in result["runs"].items():
        print(f"=== {run_key} (n={run_data['query_count']}, out_of_scope={run_data['label_health']['out_of_scope_count']}) ===")
        print(format_markdown_summary_table(run_data["arms"], ARM_ORDER))
        print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
