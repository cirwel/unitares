# KG Retrieval Re-Measurement (2026-12-05): Reranker and 1-Hop Graph Expansion

**Read date:** 2026-12-05 (transaction snapshot `2026-12-06T01:46:39.807716+00:00`, base commit `f78e15947`, receipt `git_sha` `775e1422b`).

**Scope:** Interim read-only empirical benchmark for [#1699](https://github.com/cirwel/unitares/issues/1699) (`Re-measure reranker + graph expansion when KG corpus reaches ~5k discoveries`), incorporating the canonical SQL `SUPERSEDES` store ([#3490](https://github.com/cirwel/unitares/pull/3490)) and zero-weight AGE connectivity skip / backlink hydration ([#3491](https://github.com/cirwel/unitares/pull/3491)).

## Summary and Threshold Status

- **Gate status (`5,000`-row threshold): NOT YET REACHED (`N = 2,958`, `59.2%` of gate).** Keep [#1699](https://github.com/cirwel/unitares/issues/1699) open for the scheduled `5,000`-row wake. The corpus has roughly doubled since `#1699` was filed on `2026-08-16` (`1,481 -> 2,958`, `+99.7%`) and grown `42.6%` since the [`2026-10-14` serving-path ablation](../../../tests/retrieval_eval/serving_ablation/README.md) (`2,074 -> 2,958`), with default-visible rows nearly doubling (`702 -> 1,361`).
- **Keep `UNITARES_ENABLE_RERANKER` and `UNITARES_ENABLE_RELATED_EXPANSION` default-off at `N = 2,958`.**
  - Production **`serving_auto`** (`search_mode='auto'` + `UNITARES_ENABLE_HYBRID=1`, which runs RRF fusion for `<= 12`-term queries and routes `> 12`-term queries to `semantic_pgvector` per `src/mcp_handlers/knowledge/handlers.py:767-772`) reaches `nDCG@10` `p50 = 1.000, mean = 0.870` (`n = 48`) and `Recall@20` `p50 = 1.000, mean = 0.979` (`1/48` flat miss) on the 48-query known-item pilot at **`p50 = 49.2 ms, p95 = 74.1 ms, mean = 54.7 ms`**. Because `26 / 48` queries in `pilot_48` (`24 / 24` authored paraphrases + `2 / 24` logged queries) exceed `12` whitespace-separated terms, `serving_auto` already avoids lexical `OR`-fallback dilution on long paraphrases and scores slightly higher on mean `nDCG@10` than forced `hybrid_rrf` (`search_mode='hybrid'`, `n = 48, p50 = 1.000, mean = 0.850`, `p50 = 64.2 ms, p95 = 92.9 ms, mean = 62.3 ms`).
  - Cross-encoder reranking (`BAAI/bge-reranker-v2-m3`, pool `50`) against **production `serving_auto`** (`serving_auto_rerank` vs `serving_auto` on `pilot_48_full_scope`, `n = 48, clusters = 24`) moves `nDCG@10` from `p50 = 1.000, mean = 0.870` to `p50 = 1.000, mean = 0.905` (`delta_p50 = 0.0000, delta_mean = +0.0348`, topic-clustered 95% CI **`[-0.0408, +0.1130]`**, `8 wins / 6 losses / 34 ties` — **95% CI spans zero**, eliminating the single flat miss `1/48 -> 0/48`). Against **forced `hybrid_rrf`** (`hybrid_rrf_rerank` vs `hybrid_rrf`), the lift is larger (`delta_p50 = 0.0000, delta_mean = +0.0546`, 95% CI `[+0.0048, +0.1069]`, `9 wins / 4 losses / 35 ties`) because cross-attention repairs forced lexical fusion on `> 12`-term paraphrases. On broad multi-target scoping queries (`seed_22_full_scope`, `n = 22`, `0 / 22` queries `> 12` terms so `serving_auto == hybrid_rrf`), reranking moves slightly negative (`nDCG@10` `p50 = 1.000 -> 0.718, mean = 0.772 -> 0.722`, `delta_p50 = 0.0000, delta_mean = -0.0501`, 95% CI `[-0.1130, +0.0026]`). Across all four slices, uncached `bfloat16` reranking adds a **`66.0x–82.4x` `p50` latency cost over `serving_auto`** (`p50 = 3,275.7–3,954.6 ms, p95 = 3,655.8–4,946.5 ms` vs `p50 = 48.0–53.4 ms`; `59.1x–67.0x` over forced `hybrid_rrf`) and exposes a `float32` MPS unified-memory exhaustion risk under host load when `batch_size = 32` runs co-resident with `BAAI/bge-m3`.
  - One-hop typed-edge expansion is neutral on `pilot_48` (`n = 48, 0 wins / 0 losses / 48 ties` across all edge variants) and yields a small non-negative `Recall@20` / `nDCG@10` lift on `seed_22_full_scope` (`hybrid_rrf_graph_sql_all`: `n = 22, delta_p50 = 0.0000, delta_mean = +0.0246` `nDCG@10`, 95% CI `[0.0000, +0.0510]`, `3 wins / 0 losses / 19 ties`; `Recall@20` `p50 = 1.000, mean` `0.902 -> 0.939`, vs `mean = 0.770` `nDCG@10` on `hybrid_rrf_graph_shipped` with serving's `missing_ids[:30]` hydration cap).
  - Post-`#3490`/`#3491`, canonical SQL `knowledge.discovery_edges` and Apache AGE `governance_graph` hold **identical edge sets (`0` SQL-only, `0` AGE-only across `6,470` `related`, `255` `responds_to`, and `148` `supersedes` edges)** and produce **`0` top-20 rank mismatches across all `140` query evaluations (`sql_vs_age_top20_rank_mismatches = 0` on all 4 slices)**, while SQL edge lookup runs **`117.6x–222.4x` faster at `p50`** (`p50 = 0.53–1.01 ms` vs `p50 = 118.8–119.8 ms` for `WITH`-piped AGE Cypher).

---

## Live Corpus, Embedding, and Graph Census (Read-Only Snapshot)

All measurements ran inside a single PostgreSQL 17.11 `ISOLATION LEVEL REPEATABLE READ READ ONLY` transaction via [`scripts/eval/kg_reranker_graph_remeasure.py`](../../../scripts/eval/kg_reranker_graph_remeasure.py), producing [`results.json`](results.json). Zero database rows, audit events, or telemetry files were written.

| Quantity | Count / Value | Notes |
|---|---:|---|
| Snapshot timestamp (UTC) | `2026-12-06T01:46:39.807716+00:00` | Single repeatable-read `READ ONLY` transaction |
| Total `knowledge.discoveries` (`N`) | `2,958` | `59.16%` of `#1699`'s `5,000`-row gate |
| Default-visible rows | `1,361` (`46.0%`) | `open = 1,032`, `superseded = 164`, `resolved = 146`, `closed = 19` |
| Lifecycle-tiered rows | `1,597` (`54.0%`) | `cold = 892` (`30.2%`), `archived = 705` (`23.8%`) |
| `core.discovery_embeddings_bge_m3` | `2,958 / 2,958` (`100.0%`) | `0` missing total, `0` missing visible (`1,361 / 1,361`) |
| SQL `knowledge.discovery_edges` (`related`) | `6,470` | `1,626` distinct `src_id`, `1,585` distinct `dst_id`; matches `related_to` array count |
| SQL `knowledge.discovery_edges` (`responds_to`) | `255` | `255` distinct `src_id` (`response_to_id`), `214` distinct `dst_id` (backlink targets) |
| SQL `knowledge.discovery_edges` (`supersedes`) | `148` | `110` distinct newer `src_id` -> `148` superseded `dst_id` (canonicalized in `#3490`) |
| AGE `governance_graph` parity | `0` drift | `Discovery = 2,958`, `RELATED_TO = 6,470`, `RESPONDS_TO = 255`, `SUPERSEDES = 148` (`sql_only = 0`, `age_only = 0` on all three) |
| pgvector planner path at `N = 2,958` | Exact `Seq Scan` + top-50 `Sort` | `idx_discovery_embeddings_bge_m3_hnsw` (`m=16, ef_construction=64`, `ef_search=40`) exists, but PostgreSQL costs sequential scan lower (`cost=135.24..135.36`), so dense retrieval has zero ANN approximation loss |

### Label Health, Routing Split, and Lifecycle Attrition (Reported First)

Ground-truth labels reference live discovery IDs whose lifecycle status ages over time. Following `scripts/eval/retrieval_eval.py`, primary tables never drop decayed queries from the denominator; both full-corpus (`include_archived=True, include_cold=True`) and default-visible (`include_archived=False, include_cold=False`) scopes are reported side-by-side, followed by an explicit post-attrition diagnostic restricted to queries with at least one visible target.

| Label Set | Queries (`n`) | Queries `> 12` Terms (`auto` skips hybrid) | Unique Targets | Target Status Breakdown (`2026-12-05`) | Out-of-Scope Targets in `default_visible` | Queries with All Targets Archived/Cold |
|---|---:|---:|---:|---|---:|---:|
| [`tests/retrieval_eval/labels.json`](../../../tests/retrieval_eval/labels.json) (`seed_22`) | `22` | `0 / 22` (`0.0%`) | `21` | `archived: 7, cold: 6, open: 5, superseded: 2, resolved: 1` | `13 / 21` (`61.9%`) | `8 / 22` (`36.4%`) |
| [`tests/retrieval_eval/embedding_compare/labels.json`](../../../tests/retrieval_eval/embedding_compare/labels.json) (`pilot_48`, `24` logged + `24` paraphrase across `24` topics) | `48` | `26 / 48` (`54.2%`: `24/24` paraphrase, `2/24` logged) | `24` | `archived: 11, open: 10, resolved: 2, superseded: 1` | `11 / 24` (`45.8%`) | `22 / 48` (`45.8%`) |

Model environment and timing accounting (`Darwin-arm64`, Apple Silicon MPS, offline local cache):
- **Bi-encoder (`BAAI/bge-m3`):** revision `9a0624b896d81da7492a910ffa53731274b6cf3d`, cold load `1,935.4 ms`, warmup `107.3 ms`, warm single-query encode (`n = 69` unique queries): `p50 = 16.37 ms, p95 = 42.28 ms, mean = 22.62 ms` (`min = 12.95 ms, max = 44.84 ms`).
- **Hybrid first-stage timing:** Matches `handlers.py` concurrency — `max(embed_ms + pgvec_ms, fts_and_ms) + fts_or_ms + fuse_ms`, because serving awaits `asyncio.gather(semantic, fts_and)` before issuing the sequential `0.5`-weight `OR` fallback when `AND` returns zero visible hits.
- **Cross-encoder (`BAAI/bge-reranker-v2-m3`):** revision `953dc6f6f85a1b2dbfca4c34a2796e7dde08d41e`, `bfloat16` on `mps:0`, `batch_size = 4`, cold load `1,277.2 ms`, warmup `40.5 ms`.
  - **`measured_uncached`:** Every `serving_auto_rerank` and `hybrid_rrf_rerank` row directly times uncached 50-candidate cross-encoder scoring synchronized via `torch.mps.synchronize()`.
  - **`hybrid_cache_interpolated` (`*` in tables):** For `semantic_rerank` (`50` candidates) and `hybrid_rrf_graph_sql_rerank` (`50` pre-expansion RRF candidates + up to `10` graph-only neighbors excluding pre-expansion RRF ranks `51+`), newly encountered `(query, doc)` pairs are timed uncached while pairs already scored in `hybrid_rrf_rerank` are interpolated using that query's measured per-pair `hybrid_rrf_rerank` rate (`latency_basis` in `results.json`).

---

## Primary Benchmark Results — Full Corpus Scope (`N = 2,958`, Constant Denominator)

### 1. Known-Item Pilot (`pilot_48_full_scope`, `n = 48`, `26 / 48` queries `> 12` terms, `0` targets out of scope)

| Arm | n | nDCG@10 (p50 / p95 / mean) | MRR (p50 / p95 / mean) | Recall@5 (p50 / mean) | Recall@10 (p50 / mean) | Recall@20 (p50 / mean) | Flat miss | Warm Latency ms (p50 / p95 / mean) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `fts_lexical` | 48 | 0.631 / 1.000 / 0.584 | 0.500 / 1.000 / 0.532 | 1.000 / 0.729 | 1.000 / 0.750 | 1.000 / 0.792 | 10/48 (20.8%) | 9.4 / 30.3 / 16.1 |
| `semantic_pgvector` | 48 | 1.000 / 1.000 / 0.865 | 1.000 / 1.000 / 0.836 | 1.000 / 0.896 | 1.000 / 0.958 | 1.000 / 0.979 | 1/48 (2.1%) | 49.1 / 73.5 / 53.5 |
| `semantic_rerank` | 48 | 1.000 / 1.000 / 0.905 | 1.000 / 1.000 / 0.875 | 1.000 / 0.958 | 1.000 / 1.000 | 1.000 / 1.000 | 0/48 (0.0%) | 3770.7 / 4946.5 / 3818.9* |
| **`serving_auto` (prod `auto`)** | **48** | **1.000 / 1.000 / 0.870** | **1.000 / 1.000 / 0.843** | **1.000 / 0.917** | **1.000 / 0.958** | **1.000 / 0.979** | **1/48 (2.1%)** | **49.2 / 74.1 / 54.7** |
| `serving_auto_rerank` | 48 | 1.000 / 1.000 / 0.905 | 1.000 / 1.000 / 0.875 | 1.000 / 0.958 | 1.000 / 1.000 | 1.000 / 1.000 | 0/48 (0.0%) | 3775.7 / 4946.5 / 3813.6 |
| **`hybrid_rrf` (forced `hybrid`)** | **48** | **1.000 / 1.000 / 0.850** | **1.000 / 1.000 / 0.809** | **1.000 / 0.958** | **1.000 / 0.979** | **1.000 / 0.979** | **1/48 (2.1%)** | **64.2 / 92.9 / 62.3** |
| `hybrid_rrf_rerank` | 48 | 1.000 / 1.000 / 0.905 | 1.000 / 1.000 / 0.875 | 1.000 / 0.958 | 1.000 / 1.000 | 1.000 / 1.000 | 0/48 (0.0%) | 3796.2 / 4939.5 / 3890.1 |
| `hybrid_rrf_graph_shipped` | 48 | 1.000 / 1.000 / 0.850 | 1.000 / 1.000 / 0.809 | 1.000 / 0.958 | 1.000 / 0.979 | 1.000 / 0.979 | 1/48 (2.1%) | 67.4 / 94.9 / 65.6 |
| `hybrid_rrf_graph_sql_all` | 48 | 1.000 / 1.000 / 0.850 | 1.000 / 1.000 / 0.809 | 1.000 / 0.958 | 1.000 / 0.979 | 1.000 / 0.979 | 1/48 (2.1%) | 65.3 / 93.2 / 63.4 |
| `hybrid_rrf_graph_sql_all_bidir_sup` | 48 | 1.000 / 1.000 / 0.850 | 1.000 / 1.000 / 0.809 | 1.000 / 0.958 | 1.000 / 0.979 | 1.000 / 0.979 | 1/48 (2.1%) | 65.3 / 93.2 / 63.4 |
| `hybrid_rrf_graph_sql_related` | 48 | 1.000 / 1.000 / 0.850 | 1.000 / 1.000 / 0.809 | 1.000 / 0.958 | 1.000 / 0.979 | 1.000 / 0.979 | 1/48 (2.1%) | 65.3 / 93.2 / 63.4 |
| `hybrid_rrf_graph_sql_responds` | 48 | 1.000 / 1.000 / 0.850 | 1.000 / 1.000 / 0.809 | 1.000 / 0.958 | 1.000 / 0.979 | 1.000 / 0.979 | 1/48 (2.1%) | 65.3 / 93.2 / 63.4 |
| `hybrid_rrf_graph_sql_supersedes` | 48 | 1.000 / 1.000 / 0.850 | 1.000 / 1.000 / 0.809 | 1.000 / 0.958 | 1.000 / 0.979 | 1.000 / 0.979 | 1/48 (2.1%) | 65.3 / 93.2 / 63.4 |
| `hybrid_rrf_graph_age_all` | 48 | 1.000 / 1.000 / 0.850 | 1.000 / 1.000 / 0.809 | 1.000 / 0.958 | 1.000 / 0.979 | 1.000 / 0.979 | 1/48 (2.1%) | 178.8 / 206.6 / 179.1 |
| `hybrid_rrf_graph_sql_rerank` | 48 | 1.000 / 1.000 / 0.905 | 1.000 / 1.000 / 0.875 | 1.000 / 0.958 | 1.000 / 1.000 | 1.000 / 1.000 | 0/48 (0.0%) | 4483.3 / 5707.7 / 4575.3* |

*\*`hybrid_cache_interpolated` latency: newly encountered pairs are timed uncached and shared pairs are interpolated from that query's measured `hybrid_rrf_rerank` per-pair rate (`serving_auto_rerank` and `hybrid_rrf_rerank` are 100% directly measured uncached).*

**Query-origin split on `pilot_48_full_scope` (`24` logged queries [`2 > 12` terms] vs `24` natural-language paraphrases [`24 > 12` terms]):**

| Origin | Arm | n | nDCG@10 (p50 / mean) | MRR (p50 / mean) | Recall@5 (p50 / mean) | Recall@20 (p50 / mean) | Flat miss |
|---|---|---:|---:|---:|---:|---:|---:|
| Logged searches | `fts_lexical` | 24 | 1.000 / 0.861 | 1.000 / 0.826 | 1.000 / 0.958 | 1.000 / 0.958 | 1/24 (4.2%) |
| Logged searches | `semantic_pgvector` | 24 | 1.000 / 0.934 | 1.000 / 0.914 | 1.000 / 0.958 | 1.000 / 1.000 | 0/24 (0.0%) |
| Logged searches | `serving_auto` | 24 | 1.000 / 0.946 | 1.000 / 0.927 | 1.000 / 1.000 | 1.000 / 1.000 | 0/24 (0.0%) |
| Logged searches | `serving_auto_rerank` | 24 | 1.000 / 0.957 | 1.000 / 0.943 | 1.000 / 0.958 | 1.000 / 1.000 | 0/24 (0.0%) |
| Logged searches | `hybrid_rrf` | 24 | 1.000 / 0.946 | 1.000 / 0.927 | 1.000 / 1.000 | 1.000 / 1.000 | 0/24 (0.0%) |
| Logged searches | `hybrid_rrf_rerank` | 24 | 1.000 / 0.957 | 1.000 / 0.943 | 1.000 / 0.958 | 1.000 / 1.000 | 0/24 (0.0%) |
| Authored paraphrases | `fts_lexical` | 24 | 0.338 / 0.308 | 0.150 / 0.238 | 0.500 / 0.500 | 1.000 / 0.625 | 9/24 (37.5%) |
| Authored paraphrases | `semantic_pgvector` | 24 | 1.000 / 0.795 | 1.000 / 0.759 | 1.000 / 0.833 | 1.000 / 0.958 | 1/24 (4.2%) |
| Authored paraphrases | `serving_auto` | 24 | 1.000 / 0.795 | 1.000 / 0.759 | 1.000 / 0.833 | 1.000 / 0.958 | 1/24 (4.2%) |
| Authored paraphrases | `serving_auto_rerank` | 24 | 1.000 / 0.853 | 1.000 / 0.806 | 1.000 / 0.958 | 1.000 / 1.000 | 0/24 (0.0%) |
| Authored paraphrases | `hybrid_rrf` | 24 | 1.000 / 0.755 | 1.000 / 0.690 | 1.000 / 0.917 | 1.000 / 0.958 | 1/24 (4.2%) |
| Authored paraphrases | `hybrid_rrf_rerank` | 24 | 1.000 / 0.853 | 1.000 / 0.806 | 1.000 / 0.958 | 1.000 / 1.000 | 0/24 (0.0%) |

### 2. Multi-Target Seed Set (`seed_22_full_scope`, `n = 22`, `0 / 22` queries `> 12` terms, `0` targets out of scope)

| Arm | n | nDCG@10 (p50 / p95 / mean) | MRR (p50 / p95 / mean) | Recall@5 (p50 / mean) | Recall@10 (p50 / mean) | Recall@20 (p50 / mean) | Flat miss | Warm Latency ms (p50 / p95 / mean) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `fts_lexical` | 22 | 0.622 / 1.000 / 0.595 | 0.500 / 1.000 / 0.591 | 1.000 / 0.705 | 1.000 / 0.750 | 1.000 / 0.795 | 2/22 (9.1%) | 7.6 / 12.4 / 8.3 |
| `semantic_pgvector` | 22 | 0.943 / 1.000 / 0.779 | 1.000 / 1.000 / 0.795 | 1.000 / 0.841 | 1.000 / 0.856 | 1.000 / 0.871 | 2/22 (9.1%) | 49.6 / 75.9 / 56.8 |
| `semantic_rerank` | 22 | 0.718 / 1.000 / 0.723 | 1.000 / 1.000 / 0.727 | 1.000 / 0.826 | 1.000 / 0.841 | 1.000 / 0.902 | 1/22 (4.5%) | 3299.8 / 3648.6 / 3274.0* |
| **`serving_auto` (prod `auto`)** | **22** | **1.000 / 1.000 / 0.772** | **1.000 / 1.000 / 0.805** | **1.000 / 0.780** | **1.000 / 0.841** | **1.000 / 0.902** | **1/22 (4.5%)** | **49.6 / 76.6 / 58.0** |
| `serving_auto_rerank` | 22 | 0.718 / 1.000 / 0.722 | 1.000 / 1.000 / 0.726 | 1.000 / 0.780 | 1.000 / 0.841 | 1.000 / 0.902 | 1/22 (4.5%) | 3275.7 / 3655.8 / 3268.4 |
| **`hybrid_rrf` (forced `hybrid`)** | **22** | **1.000 / 1.000 / 0.772** | **1.000 / 1.000 / 0.805** | **1.000 / 0.780** | **1.000 / 0.841** | **1.000 / 0.902** | **1/22 (4.5%)** | **49.6 / 76.6 / 58.0** |
| `hybrid_rrf_rerank` | 22 | 0.718 / 1.000 / 0.722 | 1.000 / 1.000 / 0.726 | 1.000 / 0.780 | 1.000 / 0.841 | 1.000 / 0.902 | 1/22 (4.5%) | 3275.7 / 3655.8 / 3268.4 |
| `hybrid_rrf_graph_shipped` | 22 | 1.000 / 1.000 / 0.770 | 1.000 / 1.000 / 0.803 | 1.000 / 0.780 | 1.000 / 0.826 | 1.000 / 0.917 | 1/22 (4.5%) | 54.1 / 82.7 / 62.2 |
| `hybrid_rrf_graph_sql_all` | 22 | 1.000 / 1.000 / 0.797 | 1.000 / 1.000 / 0.805 | 1.000 / 0.795 | 1.000 / 0.894 | 1.000 / 0.939 | 1/22 (4.5%) | 50.3 / 77.9 / 58.7 |
| `hybrid_rrf_graph_sql_all_bidir_sup` | 22 | 1.000 / 1.000 / 0.797 | 1.000 / 1.000 / 0.805 | 1.000 / 0.795 | 1.000 / 0.894 | 1.000 / 0.939 | 1/22 (4.5%) | 50.3 / 77.8 / 58.7 |
| `hybrid_rrf_graph_sql_related` | 22 | 1.000 / 1.000 / 0.788 | 1.000 / 1.000 / 0.805 | 1.000 / 0.780 | 1.000 / 0.879 | 1.000 / 0.939 | 1/22 (4.5%) | 50.3 / 77.8 / 58.7 |
| `hybrid_rrf_graph_sql_responds` | 22 | 1.000 / 1.000 / 0.780 | 1.000 / 1.000 / 0.805 | 1.000 / 0.795 | 1.000 / 0.856 | 1.000 / 0.902 | 1/22 (4.5%) | 50.3 / 77.8 / 58.7 |
| `hybrid_rrf_graph_sql_supersedes` | 22 | 1.000 / 1.000 / 0.772 | 1.000 / 1.000 / 0.805 | 1.000 / 0.780 | 1.000 / 0.841 | 1.000 / 0.902 | 1/22 (4.5%) | 50.3 / 77.8 / 58.7 |
| `hybrid_rrf_graph_age_all` | 22 | 1.000 / 1.000 / 0.797 | 1.000 / 1.000 / 0.805 | 1.000 / 0.795 | 1.000 / 0.894 | 1.000 / 0.939 | 1/22 (4.5%) | 174.2 / 197.0 / 177.4 |
| `hybrid_rrf_graph_sql_rerank` | 22 | 0.826 / 1.000 / 0.736 | 1.000 / 1.000 / 0.726 | 1.000 / 0.803 | 1.000 / 0.864 | 1.000 / 0.939 | 1/22 (4.5%) | 3850.6 / 4196.9 / 3868.9* |

*\*`hybrid_cache_interpolated` latency (see timing note above).*

### Paired Differences (`5,000` cluster-bootstrap resamples, seed `20261205`)

| Slice | Baseline -> Candidate | n (clusters) | Δ nDCG@10 (p50 / mean, 95% CI) | Wins / Losses / Ties | Δ MRR (p50 / mean, 95% CI) | Δ Recall@20 (p50 / mean, 95% CI) |
|---|---|---:|---|---:|---|---|
| `pilot_48_full_scope` | **`serving_auto` -> `serving_auto_rerank`** | **48 (24)** | **`0.0000 / +0.0348` `[-0.0408, +0.1130]`** | **`8 / 6 / 34`** | **`0.0000 / +0.0318` `[-0.0615, +0.1290]`** | **`0.0000 / +0.0208` `[0.0000, +0.0625]`** |
| `pilot_48_full_scope` | `hybrid_rrf` -> `serving_auto` | 48 (24) | `0.0000 / +0.0198` `[-0.0456, +0.0847]` | `8 / 4 / 36` | `0.0000 / +0.0345` `[-0.0460, +0.1153]` | `0.0000 / 0.0000` `[0.0000, 0.0000]` |
| `pilot_48_full_scope` | `hybrid_rrf` -> `fts_lexical` | 48 (24) | `-0.3287 / -0.2662` `[-0.3354, -0.1979]` | `0 / 26 / 22` | `-0.1833 / -0.2762` `[-0.3567, -0.1998]` | `0.0000 / -0.1875` `[-0.3125, -0.0833]` |
| `pilot_48_full_scope` | `hybrid_rrf` -> `semantic_pgvector` | 48 (24) | `0.0000 / +0.0141` `[-0.0586, +0.0859]` | `9 / 6 / 33` | `0.0000 / +0.0279` `[-0.0631, +0.1192]` | `0.0000 / 0.0000` `[0.0000, 0.0000]` |
| `pilot_48_full_scope` | `hybrid_rrf` -> `hybrid_rrf_rerank` | 48 (24) | `0.0000 / +0.0546` `[+0.0048, +0.1069]` | `9 / 4 / 35` | `0.0000 / +0.0663` `[+0.0040, +0.1327]` | `0.0000 / +0.0208` `[0.0000, +0.0625]` |
| `pilot_48_full_scope` | `hybrid_rrf` -> `hybrid_rrf_graph_sql_all` | 48 (24) | `0.0000 / 0.0000` `[0.0000, 0.0000]` | `0 / 0 / 48` | `0.0000 / 0.0000` `[0.0000, 0.0000]` | `0.0000 / 0.0000` `[0.0000, 0.0000]` |
| `seed_22_full_scope` | **`serving_auto` -> `serving_auto_rerank`** | **22 (22)** | **`0.0000 / -0.0501` `[-0.1130, +0.0026]`** | **`2 / 4 / 16`** | **`0.0000 / -0.0789` `[-0.1717, 0.0000]`** | **`0.0000 / 0.0000` `[0.0000, 0.0000]`** |
| `seed_22_full_scope` | `hybrid_rrf` -> `fts_lexical` | 22 (22) | `-0.0307 / -0.1769` `[-0.3020, -0.0657]` | `1 / 11 / 10` | `0.0000 / -0.2140` `[-0.3526, -0.0909]` | `0.0000 / -0.1061` `[-0.2273, -0.0152]` |
| `seed_22_full_scope` | `hybrid_rrf` -> `semantic_pgvector` | 22 (22) | `0.0000 / +0.0066` `[-0.0605, +0.0677]` | `4 / 2 / 16` | `0.0000 / -0.0095` `[-0.0947, +0.0701]` | `0.0000 / -0.0303` `[-0.1364, +0.0455]` |
| `seed_22_full_scope` | `hybrid_rrf` -> `hybrid_rrf_rerank` | 22 (22) | `0.0000 / -0.0501` `[-0.1130, +0.0026]` | `2 / 4 / 16` | `0.0000 / -0.0789` `[-0.1717, 0.0000]` | `0.0000 / 0.0000` `[0.0000, 0.0000]` |
| `seed_22_full_scope` | `hybrid_rrf` -> `hybrid_rrf_graph_shipped` | 22 (22) | `0.0000 / -0.0021` `[-0.0415, +0.0306]` | `2 / 2 / 18` | `0.0000 / -0.0015` `[-0.0046, 0.0000]` | `0.0000 / +0.0152` `[0.0000, +0.0455]` |
| `seed_22_full_scope` | `hybrid_rrf` -> `hybrid_rrf_graph_sql_all` | 22 (22) | `0.0000 / +0.0246` `[0.0000, +0.0510]` | `3 / 0 / 19` | `0.0000 / 0.0000` `[0.0000, 0.0000]` | `0.0000 / +0.0379` `[0.0000, +0.0985]` |
| `seed_22_full_scope` | `hybrid_rrf` -> `hybrid_rrf_graph_age_all` | 22 (22) | `0.0000 / +0.0246` `[0.0000, +0.0510]` | `3 / 0 / 19` | `0.0000 / 0.0000` `[0.0000, 0.0000]` | `0.0000 / +0.0379` `[0.0000, +0.0985]` |
| `seed_22_full_scope` | `hybrid_rrf` -> `hybrid_rrf_graph_sql_rerank` | 22 (22) | `0.0000 / -0.0361` `[-0.1053, +0.0251]` | `3 / 4 / 15` | `0.0000 / -0.0790` `[-0.1719, 0.0000]` | `0.0000 / +0.0379` `[0.0000, +0.0985]` |

---

## Default-Visible Scope (`1,361` Active/Resolved/Superseded/Closed Rows)

In default-visible scope (`include_archived=False, include_cold=False`), flat-miss rates are dominated by lifecycle archival (`22/48` queries in `pilot_48` and `8/22` queries in `seed_22` have zero visible targets left). Both constant-denominator figures and post-attrition visible-target slices are shown below so lifecycle decay is not misread as ranker failure.

| Slice | Arm | n | nDCG@10 (p50 / mean) | MRR (p50 / mean) | Recall@5 (p50 / mean) | Recall@20 (p50 / mean) | Flat miss | Warm Latency ms (p50 / p95 / mean) |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| `pilot_48_default_visible` (all queries, `11/24` targets archived) | `fts_lexical` | 48 | 0.000 / 0.353 | 0.000 / 0.320 | 0.000 / 0.396 | 0.000 / 0.458 | 26/48 (54.2%) | 17.4 / 26.0 / 15.9 |
| `pilot_48_default_visible` (all queries) | `semantic_pgvector` | 48 | 0.215 / 0.470 | 0.167 / 0.463 | 0.500 / 0.500 | 1.000 / 0.542 | 22/48 (45.8%) | 47.3 / 70.2 / 51.4 |
| `pilot_48_default_visible` (all queries) | `serving_auto` | 48 | 0.215 / 0.470 | 0.167 / 0.463 | 0.500 / 0.500 | 1.000 / 0.542 | 22/48 (45.8%) | 48.0 / 72.9 / 53.7 |
| `pilot_48_default_visible` (all queries) | `serving_auto_rerank` | 48 | 0.500 / 0.500 | 0.333 / 0.486 | 1.000 / 0.521 | 1.000 / 0.542 | 22/48 (45.8%) | 3954.6 / 4521.6 / 3958.2 |
| `pilot_48_default_visible` (all queries) | `hybrid_rrf` | 48 | 0.443 / 0.449 | 0.267 / 0.424 | 1.000 / 0.521 | 1.000 / 0.521 | 23/48 (47.9%) | 59.6 / 83.2 / 60.1 |
| `pilot_48_default_visible` (all queries) | `hybrid_rrf_rerank` | 48 | 0.500 / 0.500 | 0.333 / 0.486 | 1.000 / 0.521 | 1.000 / 0.542 | 22/48 (45.8%) | 3993.9 / 4521.6 / 3971.7 |
| `pilot_48_default_visible` (all queries) | `hybrid_rrf_graph_sql_all` | 48 | 0.443 / 0.449 | 0.267 / 0.424 | 1.000 / 0.521 | 1.000 / 0.521 | 23/48 (47.9%) | 60.6 / 85.0 / 61.1 |
| `pilot_48` post-attrition diagnostic (`>=1` visible target) | `fts_lexical` | 26 | 0.631 / 0.652 | 0.500 / 0.590 | 1.000 / 0.731 | 1.000 / 0.846 | 4/26 (15.4%) | — |
| `pilot_48` post-attrition diagnostic | `serving_auto` | 26 | 1.000 / 0.868 | 1.000 / 0.855 | 1.000 / 0.923 | 1.000 / 1.000 | 0/26 (0.0%) | — |
| `pilot_48` post-attrition diagnostic | `serving_auto_rerank` | 26 | 1.000 / 0.923 | 1.000 / 0.897 | 1.000 / 0.962 | 1.000 / 1.000 | 0/26 (0.0%) | — |
| `pilot_48` post-attrition diagnostic | `hybrid_rrf` | 26 | 1.000 / 0.829 | 1.000 / 0.783 | 1.000 / 0.962 | 1.000 / 0.962 | 1/26 (3.9%) | — |
| `pilot_48` post-attrition diagnostic | `hybrid_rrf_rerank` | 26 | 1.000 / 0.923 | 1.000 / 0.897 | 1.000 / 0.962 | 1.000 / 1.000 | 0/26 (0.0%) | — |
| `seed_22_default_visible` (all queries, `13/21` targets archived/cold) | `serving_auto` / `hybrid_rrf` | 22 | 0.333 / 0.343 | 0.143 / 0.422 | 0.000 / 0.311 | 0.417 / 0.417 | 10/22 (45.5%) | 53.4 / 75.6 / 53.9 |
| `seed_22_default_visible` (all queries) | `serving_auto_rerank` / `hybrid_rrf_rerank` | 22 | 0.215 / 0.350 | 0.153 / 0.446 | 0.167 / 0.356 | 0.417 / 0.417 | 10/22 (45.5%) | 3539.1 / 4073.4 / 3572.7 |
| `seed_22_default_visible` (all queries) | `hybrid_rrf_graph_sql_all` | 22 | 0.333 / 0.343 | 0.143 / 0.422 | 0.000 / 0.311 | 0.417 / 0.417 | 10/22 (45.5%) | 53.9 / 76.6 / 54.5 |
| `seed_22` post-attrition diagnostic (`>=1` visible target) | `serving_auto` / `hybrid_rrf` | 14 | 0.541 / 0.540 | 1.000 / 0.663 | 0.500 / 0.488 | 0.667 / 0.655 | 2/14 (14.3%) | — |
| `seed_22` post-attrition diagnostic (`>=1` visible target) | `serving_auto_rerank` / `hybrid_rrf_rerank` | 14 | 0.613 / 0.549 | 1.000 / 0.700 | 0.500 / 0.560 | 0.667 / 0.655 | 2/14 (14.3%) | — |

---

## Mechanistic and Architectural Findings

### 1. Query-Length Routing (`serving_auto`) vs Cross-Encoder Reranking
- **Production `<= 12`-term routing already mitigates lexical paraphrase dilution:** In `pilot_48`, all `24 / 24` authored paraphrases (`fts_lexical` `n = 24, p50 = 0.338, mean = 0.308` `nDCG@10`) and `2 / 24` logged queries exceed `12` whitespace-separated terms. When forced `hybrid_rrf` (`search_mode='hybrid'`) runs on those paraphrases, damped `0.5`-weight `OR` lexical fallback nudges common-token neighbors ahead of rank-2..6 dense matches (`hybrid_rrf` paraphrase `nDCG@10` `p50 = 1.000, mean = 0.755` vs `semantic_pgvector` / `serving_auto` `p50 = 1.000, mean = 0.795`). Because production `serving_auto` routes `> 12`-term queries straight to `semantic_pgvector`, the incremental lift of `serving_auto_rerank` over `serving_auto` across all `48` pilot queries shrinks to `delta_p50 = 0.0000, delta_mean = +0.0348` (`95% CI [-0.0408, +0.1130]`, `8 wins / 6 losses / 34 ties`), compared with `+0.0546` (`[+0.0048, +0.1069]`) over forced `hybrid_rrf`.
- **Umbrella-target drift (`seed_22`):** Six of the 22 seed queries map to the single 2026-04-19 retrieval-rebuild scoping note (`2026-04-19T19:12:09.075003`). As narrower implementation notes landed between April and December 2026 (`1,481 -> 2,958` rows), `BAAI/bge-reranker-v2-m3` scores specific sub-topic notes higher than the April scoping note, lowering binary-label `nDCG@10` against the frozen April target ID (`n = 22, p50 = 1.000 -> 0.718, mean = 0.772 -> 0.722`). Single-ID binary labels penalize newer relevant notes as false positives.
- **Latency and MPS memory budget:** Uncached 50-candidate cross-encoder scoring (`summary + details[:2000]`) adds `3.28–3.95 s` at `p50` (`3.66–4.95 s` at `p95`) on `serving_auto_rerank`, consuming `25–33%` of `KNOWLEDGE_SEARCH_TIMEOUT_S` (`15.0 s`) on the first pass and squeezing the `3.0 s`-reserved archived/cold recovery pass (`_apply_archived_cold_tier`). In addition, `src/reranker.py` currently instantiates `CrossEncoder` in default `float32` (`2.27 GiB` weights) with `batch_size = 32` (`driver_allocated_memory` reaching `7.0–13.5 GiB`) alongside `BAAI/bge-m3` (`~2.3 GiB`) without `torch.mps.empty_cache()`. Under live host unified-memory load (`178.4–179.7 / 182.8 GiB`), `float32` execution triggered `RuntimeError: MPS backend out of memory` before completing the suite, whereas `bfloat16` (`1.14 GiB` weights) + `batch_size = 4` + `torch.mps.empty_cache()` completed all `140` multi-arm evaluations cleanly.

### 2. Why 1-Hop Graph Expansion Moves Few Top-10 Ranks (and Why SQL Beats AGE `#3490`/`#3491`)
- **RRF inheritance vs `filter_cap = 50` truncation:** `expand_with_neighbors` multiplies a seed's RRF score by `edge_weight = 0.5`. When a seed matches only one first-stage leg at rank 1 (`1 / (60 + 1) = 0.01639`), its 1-hop neighbors inherit `0.00820` — strictly below the rank-50 single-leg score (`1 / (60 + 50) = 0.00909`). Consequently, on `pilot_48_full_scope` (`n = 48`), `hybrid_rrf_graph_sql_all` appends `p50 = 26.0, mean = 25.50` candidate neighbors per query, yet only `p50 = 4.0, mean = 4.88` clear `top-50` and **`p50 = 0.0, mean = 1.58`** enter `top-20` (`0` `supersedes` neighbors entered `top-20` across all four runs).
- **Shipped column expansion vs canonical SQL `discovery_edges`:** Shipped `_expand_hybrid_neighbors` (`handlers.py`) reads `seed_doc.related_to`, `seed_doc.response_to`, and `seed_doc.responses_from`, then hydrates at most `missing_ids[:30]` unseen neighbors from PostgreSQL (`p50 = 54.1–67.4 ms` total arm latency). Because batched search hydration (`kg_get_discoveries_by_ids` / `kg_full_text_search`) omits `responses_from` (unlike `get_discovery` and `query`, which `#3491` hydrated), `responses_from` is empty at expansion time and `SUPERSEDES` (`#3490`) is not read. Querying `knowledge.discovery_edges` directly in one `ANY($1::text[])` batch recovers inbound `related`, bidirectional `responds_to`, and successor `supersedes` links (`seed_22_full_scope`: `n = 22, p50 = 1.000, mean = 0.797` `nDCG@10` on `hybrid_rrf_graph_sql_all` vs `p50 = 1.000, mean = 0.770` on `hybrid_rrf_graph_shipped`).
- **SQL vs Apache AGE Cypher parity and latency (`117.6x–222.4x` at `p50`):** Across all four slices (`140` query evaluations), SQL `knowledge.discovery_edges` and `WITH`-piped AGE Cypher produce **`0` top-20 rank mismatches (`sql_vs_age_top20_rank_mismatches = 0`)** and identical `nDCG@10`, `MRR`, and `Recall@k` scores, confirming `#3490`'s SQL backfill eliminated `SUPERSEDES` drift. SQL edge lookup takes **`p50 = 0.53–1.01 ms` (`p95 = 0.92–1.92 ms`, `mean = 0.61–1.07 ms`)**, whereas `WITH`-piped AGE Cypher takes **`p50 = 118.8–119.8 ms` (`p95 = 121.9–131.2 ms`, `mean = 116.7–122.1 ms`)** (`179.4x` on `seed_22_full_scope`, `222.4x` on `seed_22_default_visible`, `117.6x` on `pilot_48_full_scope`, and `147.2x` on `pilot_48_default_visible`) — and un-piped undirected 4-way `OPTIONAL MATCH` Cypher triggers a multi-minute Cartesian join blowup (`> 300 s` on `5` seeds). Any future expansion path should read `knowledge.discovery_edges` in SQL rather than AGE Cypher.

---

## Reproduction

Run against a local `governance` PostgreSQL 17+ / AGE / pgvector instance with cached `BAAI/bge-m3` and `BAAI/bge-reranker-v2-m3` models:

```bash
python3 scripts/eval/kg_reranker_graph_remeasure.py \
  --output docs/evaluations/kg-reranker-graph-remeasure-2026-12-05/results.json
```

Unit and receipt-reconciliation tests (no live database or GPU required):

```bash
python3 -m pytest tests/test_kg_reranker_graph_remeasure.py -q
```
