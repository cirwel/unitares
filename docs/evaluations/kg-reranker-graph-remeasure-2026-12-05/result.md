# KG Retrieval Re-Measurement (2026-12-05): Reranker and 1-Hop Graph Expansion

**Read date:** 2026-12-05 (transaction snapshot `2026-12-06T00:49:16.942749+00:00`, repository commit `f78e15947`).  
**Scope:** Interim read-only empirical benchmark for [#1699](https://github.com/cirwel/unitares/issues/1699) (`Re-measure reranker + graph expansion when KG corpus reaches ~5k discoveries`), incorporating the canonical SQL `SUPERSEDES` store ([#3490](https://github.com/cirwel/unitares/pull/3490)) and zero-weight AGE connectivity skip / backlink hydration ([#3491](https://github.com/cirwel/unitares/pull/3491)).

## Summary and Threshold Status

- **Gate status (`5,000` discoveries): NOT YET REACHED (`N = 2,958`, `59.2%` of gate).** Keep [#1699](https://github.com/cirwel/unitares/issues/1699) open for the scheduled `5,000`-row wake. The corpus has roughly doubled since `#1699` was filed on `2026-08-16` (`1,481 -> 2,958`, `+99.7%`) and grown `42.6%` since the [`2026-10-14` serving-path ablation](../../../tests/retrieval_eval/serving_ablation/README.md) (`2,074 -> 2,958`), with default-visible discoveries nearly doubling (`702 -> 1,361`).
- **Keep `UNITARES_ENABLE_RERANKER` and `UNITARES_ENABLE_RELATED_EXPANSION` default-off at `N = 2,958`.**
  - Production `hybrid_rrf` (`BAAI/bge-m3` pgvector + PostgreSQL FTS with damped `0.5`-weight `OR` fallback + authority ranking) reaches `nDCG@10` `p50 = 1.000, mean = 0.850` (`n = 48`) and `Recall@20` `p50 = 1.000, mean = 0.979` (`1/48` flat miss) on the 48-query known-item pilot at **`p50 = 49.6 ms, p95 = 73.3 ms, mean = 53.3 ms`**.
  - Cross-encoder reranking (`BAAI/bge-reranker-v2-m3`, pool `50`) lifts mean known-item ranking on natural-language paraphrases (`pilot_48_full_scope`: `n = 48, clusters = 24, delta_p50 = 0.0000, delta_mean = +0.0546` `nDCG@10`, topic-clustered 95% CI `[+0.0048, +0.1069]`, eliminating the single flat miss `1/48 -> 0/48`), while moving slightly negative on broad multi-target scoping queries (`seed_22_full_scope`: `n = 22, delta_p50 = 0.0000, delta_mean = -0.0501`, 95% CI `[-0.1130, +0.0026]`). It adds an **`~70–83x` warm latency cost** (`p50 = 3,246.3–4,092.2 ms, p95 = 3,649.5–5,086.9 ms` even in `bfloat16`) and exposes a `float32` MPS unified-memory exhaustion risk under host load when `batch_size = 32` runs co-resident with `BAAI/bge-m3`.
  - One-hop typed-edge expansion is neutral on `pilot_48` (`n = 48, 0 wins / 0 losses / 48 ties` across all edge variants) and yields a small non-negative `Recall@20` / `nDCG@10` lift on `seed_22_full_scope` (`n = 22, delta_p50 = 0.0000, delta_mean = +0.0266` `nDCG@10`, `3 wins / 0 losses / 19 ties`; `Recall@20` `mean` `0.902 -> 0.939`, `p50 = 1.000`).
  - Post-`#3490`/`#3491`, canonical SQL `knowledge.discovery_edges` and Apache AGE `governance_graph` hold **identical edge sets (`0` SQL-only, `0` AGE-only across `6,470` `related`, `255` `responds_to`, and `148` `supersedes` edges)** and produce **identical retrieval metrics across all `140` query evaluations**, while SQL edge lookup runs **`~110–185x` faster** (`p50 = 0.66–1.31 ms` vs `p50 = 107.2–150.2 ms` for piped AGE Cypher).

---

## Live Corpus, Embedding, and Graph Census (Read-Only Snapshot)

All measurements ran inside a single PostgreSQL 17.11 `ISOLATION LEVEL REPEATABLE READ READ ONLY` transaction via [`scripts/eval/kg_reranker_graph_remeasure.py`](../../../scripts/eval/kg_reranker_graph_remeasure.py), producing [`results.json`](results.json). Zero database rows, audit events, or telemetry files were written.

| Quantity | Count / Value | Notes |
|---|---:|---|
| Snapshot timestamp (UTC) | `2026-12-06T00:49:16.942749+00:00` | Single repeatable-read `READ ONLY` transaction |
| Total `knowledge.discoveries` (`N`) | `2,958` | `59.16%` of `#1699`'s `5,000`-row gate |
| Default-visible discoveries | `1,361` (`46.0%`) | `open = 1,032`, `superseded = 164`, `resolved = 146`, `closed = 19` |
| Lifecycle-tiered discoveries | `1,597` (`54.0%`) | `cold = 892` (`30.2%`), `archived = 705` (`23.8%`) |
| `core.discovery_embeddings_bge_m3` | `2,958 / 2,958` (`100.0%`) | `0` missing total, `0` missing visible (`1,361 / 1,361`) |
| SQL `knowledge.discovery_edges` (`related`) | `6,470` | `1,626` distinct `src_id`, `1,585` distinct `dst_id`; matches `related_to` array count |
| SQL `knowledge.discovery_edges` (`responds_to`) | `255` | `255` distinct `src_id` (`response_to_id`), `214` distinct `dst_id` (backlink targets) |
| SQL `knowledge.discovery_edges` (`supersedes`) | `148` | `110` distinct newer `src_id` -> `148` superseded `dst_id` (canonicalized in `#3490`) |
| AGE `governance_graph` parity | `0` drift | `Discovery = 2,958`, `RELATED_TO = 6,470`, `RESPONDS_TO = 255`, `SUPERSEDES = 148` (`sql_only = 0`, `age_only = 0` on all three) |
| pgvector planner path at `N = 2,958` | Exact `Seq Scan` + top-50 `Sort` | `idx_discovery_embeddings_bge_m3_hnsw` (`m=16, ef_construction=64`, `ef_search=40`) exists, but PostgreSQL costs sequential scan lower (`cost=135.24..135.36`), so dense retrieval has zero ANN approximation loss |

### Label Health and Lifecycle Attrition (Reported First)

Ground-truth labels reference live discovery IDs whose lifecycle status ages over time. Following `scripts/eval/retrieval_eval.py`, primary tables never drop decayed queries from the denominator; both full-corpus (`include_archived=True, include_cold=True`) and default-visible (`include_archived=False, include_cold=False`) scopes are reported side-by-side, followed by an explicit post-attrition diagnostic restricted to queries with at least one visible target.

| Label Set | Queries (`n`) | Unique Targets | Target Status Breakdown (`2026-12-05`) | Out-of-Scope Targets in `default_visible` | Queries with All Targets Archived/Cold |
|---|---:|---:|---|---:|---:|
| [`tests/retrieval_eval/labels.json`](../../../tests/retrieval_eval/labels.json) (`seed_22`) | `22` | `21` | `archived: 7, cold: 6, open: 5, superseded: 2, resolved: 1` | `13 / 21` (`61.9%`) | `8 / 22` (`36.4%`) |
| [`tests/retrieval_eval/embedding_compare/labels.json`](../../../tests/retrieval_eval/embedding_compare/labels.json) (`pilot_48`, `24` logged + `24` paraphrase across `24` topics) | `48` | `24` | `archived: 11, open: 10, resolved: 2, superseded: 1` | `11 / 24` (`45.8%`) | `22 / 48` (`45.8%`) |

Model environment (`Darwin-arm64`, Apple Silicon MPS, offline local cache):
- **Bi-encoder (`BAAI/bge-m3`):** revision `9a0624b896d81da7492a910ffa53731274b6cf3d`, cold load `1,963.8 ms`, warm single-query encode (`n = 69` unique queries): `p50 = 16.76 ms, p95 = 40.03 ms, mean = 22.80 ms` (`min = 12.22 ms, max = 42.00 ms`).
- **Cross-encoder (`BAAI/bge-reranker-v2-m3`):** revision `953dc6f6f85a1b2dbfca4c34a2796e7dde08d41e`, `bfloat16` on `mps:0`, `batch_size = 4`, cold load `1,292.1 ms`, warmup `1,079.0 ms`. Every `hybrid_rrf_rerank` row below measures uncached 50-candidate cross-encoder scoring synchronized via `torch.mps.synchronize()`.

---

## Primary Benchmark Results — Full Corpus Scope (`N = 2,958`, Constant Denominator)

### 1. Known-Item Pilot (`pilot_48_full_scope`, `n = 48`, `0` targets out of scope)

| Arm | n | nDCG@10 (p50 / p95 / mean) | MRR (p50 / p95 / mean) | Recall@5 (p50 / mean) | Recall@10 (p50 / mean) | Recall@20 (p50 / mean) | Flat miss | Warm Latency ms (p50 / p95 / mean) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `fts_lexical` | 48 | 0.631 / 1.000 / 0.584 | 0.500 / 1.000 / 0.532 | 1.000 / 0.729 | 1.000 / 0.771 | 1.000 / 0.792 | 10/48 (20.8%) | 15.2 / 46.3 / 17.5 |
| `semantic_pgvector` | 48 | 1.000 / 1.000 / 0.865 | 1.000 / 1.000 / 0.836 | 1.000 / 0.896 | 1.000 / 0.958 | 1.000 / 0.979 | 1/48 (2.1%) | 49.3 / 73.3 / 53.2 |
| `semantic_rerank` | 48 | 1.000 / 1.000 / 0.905 | 1.000 / 1.000 / 0.875 | 1.000 / 0.958 | 1.000 / 1.000 | 1.000 / 1.000 | 0/48 (0.0%) | 4122.2 / 5221.0 / 4156.1 |
| **`hybrid_rrf` (baseline)** | **48** | **1.000 / 1.000 / 0.850** | **1.000 / 1.000 / 0.809** | **1.000 / 0.958** | **1.000 / 0.958** | **1.000 / 0.979** | **1/48 (2.1%)** | **49.6 / 73.3 / 53.3** |
| `hybrid_rrf_rerank` | 48 | 1.000 / 1.000 / 0.905 | 1.000 / 1.000 / 0.875 | 1.000 / 0.958 | 1.000 / 1.000 | 1.000 / 1.000 | 0/48 (0.0%) | 4092.2 / 5086.9 / 4145.9 |
| `hybrid_rrf_graph_shipped` | 48 | 1.000 / 1.000 / 0.850 | 1.000 / 1.000 / 0.809 | 1.000 / 0.958 | 1.000 / 0.958 | 1.000 / 0.979 | 1/48 (2.1%) | 49.6 / 73.3 / 53.3 |
| `hybrid_rrf_graph_sql_all` | 48 | 1.000 / 1.000 / 0.850 | 1.000 / 1.000 / 0.809 | 1.000 / 0.958 | 1.000 / 0.958 | 1.000 / 0.979 | 1/48 (2.1%) | 50.6 / 75.0 / 54.4 |
| `hybrid_rrf_graph_sql_related` | 48 | 1.000 / 1.000 / 0.850 | 1.000 / 1.000 / 0.809 | 1.000 / 0.958 | 1.000 / 0.958 | 1.000 / 0.979 | 1/48 (2.1%) | 50.6 / 74.9 / 54.4 |
| `hybrid_rrf_graph_sql_responds` | 48 | 1.000 / 1.000 / 0.850 | 1.000 / 1.000 / 0.809 | 1.000 / 0.958 | 1.000 / 0.958 | 1.000 / 0.979 | 1/48 (2.1%) | 50.6 / 74.9 / 54.4 |
| `hybrid_rrf_graph_sql_supersedes` | 48 | 1.000 / 1.000 / 0.850 | 1.000 / 1.000 / 0.809 | 1.000 / 0.958 | 1.000 / 0.958 | 1.000 / 0.979 | 1/48 (2.1%) | 50.5 / 74.9 / 54.4 |
| `hybrid_rrf_graph_age_all` | 48 | 1.000 / 1.000 / 0.850 | 1.000 / 1.000 / 0.809 | 1.000 / 0.958 | 1.000 / 0.958 | 1.000 / 0.979 | 1/48 (2.1%) | 203.0 / 289.0 / 204.5 |
| `hybrid_rrf_graph_sql_rerank` | 48 | 1.000 / 1.000 / 0.905 | 1.000 / 1.000 / 0.875 | 1.000 / 0.958 | 1.000 / 1.000 | 1.000 / 1.000 | 0/48 (0.0%) | 4856.0 / 5883.8 / 4891.4 |

**Query-origin split on `pilot_48_full_scope` (`24` logged queries vs `24` natural-language paraphrases):**

| Origin | Arm | n | nDCG@10 (p50 / mean) | MRR (p50 / mean) | Recall@5 (p50 / mean) | Recall@20 (p50 / mean) | Flat miss |
|---|---|---:|---:|---:|---:|---:|---:|
| Logged searches | `fts_lexical` | 24 | 1.000 / 0.861 | 1.000 / 0.826 | 1.000 / 0.958 | 1.000 / 0.958 | 1/24 (4.2%) |
| Logged searches | `semantic_pgvector` | 24 | 1.000 / 0.934 | 1.000 / 0.914 | 1.000 / 0.958 | 1.000 / 1.000 | 0/24 (0.0%) |
| Logged searches | `hybrid_rrf` | 24 | 1.000 / 0.946 | 1.000 / 0.927 | 1.000 / 1.000 | 1.000 / 1.000 | 0/24 (0.0%) |
| Logged searches | `hybrid_rrf_rerank` | 24 | 1.000 / 0.957 | 1.000 / 0.943 | 1.000 / 0.958 | 1.000 / 1.000 | 0/24 (0.0%) |
| Authored paraphrases | `fts_lexical` | 24 | 0.338 / 0.308 | 0.150 / 0.238 | 0.500 / 0.500 | 1.000 / 0.625 | 9/24 (37.5%) |
| Authored paraphrases | `semantic_pgvector` | 24 | 1.000 / 0.795 | 1.000 / 0.759 | 1.000 / 0.833 | 1.000 / 0.958 | 1/24 (4.2%) |
| Authored paraphrases | `hybrid_rrf` | 24 | 1.000 / 0.755 | 1.000 / 0.690 | 1.000 / 0.917 | 1.000 / 0.958 | 1/24 (4.2%) |
| Authored paraphrases | `hybrid_rrf_rerank` | 24 | 1.000 / 0.853 | 1.000 / 0.806 | 1.000 / 0.958 | 1.000 / 1.000 | 0/24 (0.0%) |

### 2. Multi-Target Seed Set (`seed_22_full_scope`, `n = 22`, `0` targets out of scope)

| Arm | n | nDCG@10 (p50 / p95 / mean) | MRR (p50 / p95 / mean) | Recall@5 (p50 / mean) | Recall@10 (p50 / mean) | Recall@20 (p50 / mean) | Flat miss | Warm Latency ms (p50 / p95 / mean) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `fts_lexical` | 22 | 0.622 / 1.000 / 0.595 | 0.500 / 1.000 / 0.591 | 1.000 / 0.705 | 1.000 / 0.742 | 1.000 / 0.795 | 2/22 (9.1%) | 5.3 / 12.4 / 6.8 |
| `semantic_pgvector` | 22 | 0.943 / 1.000 / 0.779 | 1.000 / 1.000 / 0.795 | 1.000 / 0.841 | 1.000 / 0.841 | 1.000 / 0.871 | 2/22 (9.1%) | 46.5 / 70.7 / 52.4 |
| `semantic_rerank` | 22 | 0.718 / 1.000 / 0.723 | 1.000 / 1.000 / 0.727 | 1.000 / 0.826 | 1.000 / 0.864 | 1.000 / 0.902 | 1/22 (4.5%) | 3292.3 / 3679.1 / 3332.9 |
| **`hybrid_rrf` (baseline)** | **22** | **1.000 / 1.000 / 0.772** | **1.000 / 1.000 / 0.805** | **1.000 / 0.780** | **1.000 / 0.826** | **1.000 / 0.902** | **1/22 (4.5%)** | **46.5 / 70.7 / 52.4** |
| `hybrid_rrf_rerank` | 22 | 0.718 / 1.000 / 0.722 | 1.000 / 1.000 / 0.726 | 1.000 / 0.780 | 1.000 / 0.864 | 1.000 / 0.902 | 1/22 (4.5%) | 3246.3 / 3649.5 / 3283.1 |
| `hybrid_rrf_graph_shipped` | 22 | 1.000 / 1.000 / 0.771 | 1.000 / 1.000 / 0.803 | 1.000 / 0.780 | 1.000 / 0.826 | 1.000 / 0.917 | 1/22 (4.5%) | 46.5 / 70.7 / 52.5 |
| `hybrid_rrf_graph_sql_all` | 22 | 1.000 / 1.000 / 0.799 | 1.000 / 1.000 / 0.805 | 1.000 / 0.818 | 1.000 / 0.886 | 1.000 / 0.939 | 1/22 (4.5%) | 47.8 / 71.7 / 53.3 |
| `hybrid_rrf_graph_sql_related` | 22 | 1.000 / 1.000 / 0.790 | 1.000 / 1.000 / 0.805 | 1.000 / 0.803 | 1.000 / 0.871 | 1.000 / 0.939 | 1/22 (4.5%) | 47.8 / 71.7 / 53.3 |
| `hybrid_rrf_graph_sql_responds` | 22 | 1.000 / 1.000 / 0.780 | 1.000 / 1.000 / 0.805 | 1.000 / 0.795 | 1.000 / 0.841 | 1.000 / 0.902 | 1/22 (4.5%) | 47.8 / 71.7 / 53.3 |
| `hybrid_rrf_graph_sql_supersedes` | 22 | 1.000 / 1.000 / 0.772 | 1.000 / 1.000 / 0.805 | 1.000 / 0.780 | 1.000 / 0.826 | 1.000 / 0.902 | 1/22 (4.5%) | 47.8 / 71.7 / 53.3 |
| `hybrid_rrf_graph_age_all` | 22 | 1.000 / 1.000 / 0.799 | 1.000 / 1.000 / 0.805 | 1.000 / 0.818 | 1.000 / 0.886 | 1.000 / 0.939 | 1/22 (4.5%) | 157.8 / 189.2 / 163.7 |
| `hybrid_rrf_graph_sql_rerank` | 22 | 0.826 / 1.000 / 0.736 | 1.000 / 1.000 / 0.726 | 1.000 / 0.803 | 1.000 / 0.879 | 1.000 / 0.939 | 1/22 (4.5%) | 3924.9 / 4237.4 / 3909.6 |

### Paired Differences Against `hybrid_rrf` (`5,000` cluster-bootstrap resamples, seed `20261205`)

| Slice | Candidate Arm | n (clusters) | Δ nDCG@10 (p50 / mean, 95% CI) | Wins / Losses / Ties | Δ MRR (p50 / mean, 95% CI) | Δ Recall@20 (p50 / mean, 95% CI) |
|---|---|---:|---|---:|---|---|
| `pilot_48_full_scope` | `fts_lexical` | 48 (24) | `-0.3287 / -0.2662` `[-0.3354, -0.1979]` | `0 / 26 / 22` | `-0.1833 / -0.2762` `[-0.3567, -0.1998]` | `0.0000 / -0.1875` `[-0.3125, -0.0833]` |
| `pilot_48_full_scope` | `semantic_pgvector` | 48 (24) | `0.0000 / +0.0141` `[-0.0586, +0.0859]` | `9 / 6 / 33` | `0.0000 / +0.0279` `[-0.0631, +0.1192]` | `0.0000 / 0.0000` `[0.0000, 0.0000]` |
| `pilot_48_full_scope` | `hybrid_rrf_rerank` | 48 (24) | `0.0000 / +0.0546` `[+0.0048, +0.1069]` | `9 / 4 / 35` | `0.0000 / +0.0663` `[+0.0040, +0.1327]` | `0.0000 / +0.0208` `[0.0000, +0.0625]` |
| `pilot_48_full_scope` | `hybrid_rrf_graph_sql_all` | 48 (24) | `0.0000 / 0.0000` `[0.0000, 0.0000]` | `0 / 0 / 48` | `0.0000 / 0.0000` `[0.0000, 0.0000]` | `0.0000 / 0.0000` `[0.0000, 0.0000]` |
| `seed_22_full_scope` | `fts_lexical` | 22 (22) | `-0.0307 / -0.1769` `[-0.3020, -0.0657]` | `1 / 11 / 10` | `0.0000 / -0.2140` `[-0.3526, -0.0909]` | `0.0000 / -0.1061` `[-0.2273, -0.0152]` |
| `seed_22_full_scope` | `semantic_pgvector` | 22 (22) | `0.0000 / +0.0066` `[-0.0605, +0.0677]` | `4 / 2 / 16` | `0.0000 / -0.0095` `[-0.0947, +0.0701]` | `0.0000 / -0.0303` `[-0.1364, +0.0455]` |
| `seed_22_full_scope` | `hybrid_rrf_rerank` | 22 (22) | `0.0000 / -0.0501` `[-0.1130, +0.0026]` | `2 / 4 / 16` | `0.0000 / -0.0789` `[-0.1717, 0.0000]` | `0.0000 / 0.0000` `[0.0000, 0.0000]` |
| `seed_22_full_scope` | `hybrid_rrf_graph_shipped` | 22 (22) | `0.0000 / -0.0014` `[-0.0408, +0.0317]` | `2 / 2 / 18` | `0.0000 / -0.0015` `[-0.0046, 0.0000]` | `0.0000 / +0.0152` `[0.0000, +0.0455]` |
| `seed_22_full_scope` | `hybrid_rrf_graph_sql_all` | 22 (22) | `0.0000 / +0.0266` `[0.0000, +0.0571]` | `3 / 0 / 19` | `0.0000 / 0.0000` `[0.0000, 0.0000]` | `0.0000 / +0.0379` `[0.0000, +0.0985]` |
| `seed_22_full_scope` | `hybrid_rrf_graph_age_all` | 22 (22) | `0.0000 / +0.0266` `[0.0000, +0.0571]` | `3 / 0 / 19` | `0.0000 / 0.0000` `[0.0000, 0.0000]` | `0.0000 / +0.0379` `[0.0000, +0.0985]` |

---

## Default-Visible Scope (`1,361` Active/Resolved/Superseded/Closed Rows)

In default-visible scope (`include_archived=False, include_cold=False`), flat-miss rates are dominated by lifecycle archival (`22/48` queries in `pilot_48` and `8/22` queries in `seed_22` have zero visible targets left). Both constant-denominator figures and post-attrition visible-target slices are shown below so lifecycle decay is not misread as ranker failure.

| Slice | Arm | n | nDCG@10 (p50 / mean) | MRR (p50 / mean) | Recall@5 (p50 / mean) | Recall@20 (p50 / mean) | Flat miss | Warm Latency ms (p50 / p95 / mean) |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| `pilot_48_default_visible` (all queries, `11/24` targets archived) | `fts_lexical` | 48 | 0.000 / 0.353 | 0.000 / 0.320 | 0.000 / 0.396 | 0.000 / 0.458 | 26/48 (54.2%) | 14.4 / 23.4 / 13.0 |
| `pilot_48_default_visible` (all queries) | `semantic_pgvector` | 48 | 0.215 / 0.470 | 0.167 / 0.463 | 0.500 / 0.500 | 1.000 / 0.542 | 22/48 (45.8%) | 47.3 / 70.0 / 50.6 |
| `pilot_48_default_visible` (all queries) | `hybrid_rrf` | 48 | 0.443 / 0.449 | 0.267 / 0.424 | 1.000 / 0.521 | 1.000 / 0.521 | 23/48 (47.9%) | 47.3 / 70.0 / 50.6 |
| `pilot_48_default_visible` (all queries) | `hybrid_rrf_rerank` | 48 | 0.500 / 0.500 | 0.333 / 0.486 | 1.000 / 0.521 | 1.000 / 0.542 | 22/48 (45.8%) | 4149.7 / 4829.8 / 4135.0 |
| `pilot_48_default_visible` (all queries) | `hybrid_rrf_graph_sql_all` | 48 | 0.443 / 0.449 | 0.267 / 0.424 | 1.000 / 0.521 | 1.000 / 0.521 | 23/48 (47.9%) | 48.8 / 71.5 / 52.6 |
| `pilot_48` post-attrition diagnostic (visible-target queries only) | `fts_lexical` | 26 | 0.631 / 0.652 | 0.500 / 0.590 | 1.000 / 0.731 | 1.000 / 0.846 | 4/26 (15.4%) | — |
| `pilot_48` post-attrition diagnostic | `semantic_pgvector` | 26 | 1.000 / 0.868 | 1.000 / 0.855 | 1.000 / 0.923 | 1.000 / 1.000 | 0/26 (0.0%) | — |
| `pilot_48` post-attrition diagnostic | `hybrid_rrf` | 26 | 1.000 / 0.829 | 1.000 / 0.783 | 1.000 / 0.962 | 1.000 / 0.962 | 1/26 (3.8%) | — |
| `pilot_48` post-attrition diagnostic | `hybrid_rrf_rerank` | 26 | 1.000 / 0.923 | 1.000 / 0.897 | 1.000 / 0.962 | 1.000 / 1.000 | 0/26 (0.0%) | — |
| `seed_22_default_visible` (all queries, `13/21` targets archived/cold) | `hybrid_rrf` | 22 | 0.333 / 0.343 | 0.143 / 0.422 | 0.000 / 0.311 | 0.417 / 0.417 | 10/22 (45.5%) | 45.0 / 68.8 / 48.5 |
| `seed_22_default_visible` (all queries) | `hybrid_rrf_rerank` | 22 | 0.215 / 0.350 | 0.151 / 0.446 | 0.167 / 0.356 | 0.417 / 0.417 | 10/22 (45.5%) | 4013.9 / 4848.8 / 4058.8 |
| `seed_22_default_visible` (all queries) | `hybrid_rrf_graph_sql_all` | 22 | 0.333 / 0.343 | 0.143 / 0.422 | 0.000 / 0.311 | 0.417 / 0.417 | 10/22 (45.5%) | 45.8 / 69.7 / 49.2 |
| `seed_22` post-attrition diagnostic (`>=1` visible target) | `hybrid_rrf` | 14 | 0.541 / 0.540 | 1.000 / 0.663 | 0.500 / 0.488 | 0.667 / 0.655 | 2/14 (14.3%) | — |
| `seed_22` post-attrition diagnostic (`>=1` visible target) | `hybrid_rrf_rerank` | 14 | 0.613 / 0.549 | 1.000 / 0.700 | 0.500 / 0.560 | 0.667 / 0.655 | 2/14 (14.3%) | — |

---

## Mechanistic and Architectural Findings

### 1. Why Cross-Encoder Reranking Helps `pilot_48` Paraphrases Yet Hurts `seed_22` Umbrella Targets
- **Paraphrase disambiguation (`pilot_48`):** On authored paraphrases with low lexical overlap (`fts_lexical` `n = 24, p50 = 0.338, mean = 0.308` `nDCG@10`), damped `0.5`-weight `OR` lexical fallback occasionally nudges common-token neighbors ahead of a rank-2..6 dense match (`hybrid_rrf` paraphrase `nDCG@10` `mean = 0.755` vs `semantic_pgvector` `mean = 0.795`, both `p50 = 1.000`). Joint query-document cross-attention restores exact target ordering (`hybrid_rrf_rerank` paraphrase `nDCG@10` `p50 = 1.000, mean = 0.853`) and lifts one rank-21..50 target into top-10 (`Recall@20` `1.000`).
- **Umbrella-target drift (`seed_22`):** Six of the 22 seed queries map to the single 2026-04-19 retrieval-rebuild scoping note (`2026-04-19T19:12:09.075003`). As narrower implementation discoveries landed between April and December 2026 (`1,481 -> 2,958` rows), `BAAI/bge-reranker-v2-m3` scores specific sub-topic notes higher than the April scoping note, lowering binary-label `nDCG@10` against the frozen April target ID (`mean` `0.772 -> 0.722`). Single-ID binary labels penalize newer relevant notes as false positives.
- **Latency and MPS memory budget:** Scoring `50` candidates (`summary + details[:2000]`) adds `3.2–4.1 s` at `p50` (`3.6–5.1 s` at `p95`), which consumes `25–35%` of `KNOWLEDGE_SEARCH_TIMEOUT_S` (`15.0 s`) on the first pass and squeezes the `3.0 s`-reserved archived/cold recovery pass (`_apply_archived_cold_tier`). In addition, `src/reranker.py` currently instantiates `CrossEncoder` in default `float32` (`2.27 GiB` weights) with `batch_size = 32` (`driver_allocated_memory` reaching `7.0–13.5 GiB`) alongside `BAAI/bge-m3` (`~2.3 GiB`) without `torch.mps.empty_cache()`. Under live host unified-memory load (`178.4–179.7 / 182.8 GiB`), `float32` execution triggered `RuntimeError: MPS backend out of memory` before completing the suite, whereas `bfloat16` (`1.14 GiB` weights) + `batch_size = 4` + `torch.mps.empty_cache()` completed all `140` multi-arm evaluations cleanly.

### 2. Why 1-Hop Graph Expansion Moves Few Top-10 Ranks (and Why SQL Beats AGE `#3490`/`#3491`)
- **RRF inheritance vs `filter_cap = 50` truncation:** `expand_with_neighbors` multiplies a seed's RRF score by `edge_weight = 0.5`. When a seed matches only one first-stage leg at rank 1 (`1 / (60 + 1) = 0.01639`), its 1-hop neighbors inherit `0.00820` — strictly below the rank-50 single-leg score (`1 / (60 + 50) = 0.00909`). Consequently, on `pilot_48_full_scope` (`n = 48`), `hybrid_rrf_graph_sql_all` appends `p50 = 26.0, mean = 25.50` candidate neighbors per query, yet only `p50 = 4.0, mean = 4.88` clear `top-50` and **`p50 = 0.0, mean = 1.58`** enter `top-20` (`0` `supersedes` neighbors entered `top-20` across all four runs).
- **Shipped column expansion vs canonical SQL `discovery_edges`:** Shipped `_expand_hybrid_neighbors` (`handlers.py`) reads `seed_doc.related_to` (outbound links written at store time) and `seed_doc.response_to`, plus `seed_doc.responses_from`. Because batched search hydration (`kg_get_discoveries_by_ids` / `kg_full_text_search`) omits `responses_from` (unlike `get_discovery` and `query`, which `#3491` hydrated), `responses_from` is empty at expansion time and `SUPERSEDES` (`#3490`) is not read. Querying `knowledge.discovery_edges` directly in one `ANY($1::text[])` batch recovers inbound `related`, bidirectional `responds_to`, and successor `supersedes` links (`seed_22_full_scope` `nDCG@10` `mean = 0.799` vs `0.771` shipped, both `p50 = 1.000`).
- **SQL vs Apache AGE Cypher latency (`~110–185x`):** Across all four slices, SQL `knowledge.discovery_edges` and `WITH`-piped AGE Cypher produce identical `nDCG@10`, `MRR`, and `Recall@k` scores, confirming `#3490`'s SQL backfill eliminated `SUPERSEDES` drift. SQL edge lookup takes **`p50 = 0.66–1.31 ms` (`p95 = 0.86–2.04 ms`, `mean = 0.67–1.90 ms`)**, whereas piped AGE Cypher takes **`p50 = 107.2–150.2 ms` (`p95 = 123.7–218.9 ms`, `mean = 111.3–151.2 ms`)** — and un-piped undirected 4-way `OPTIONAL MATCH` Cypher triggers a multi-minute Cartesian join blowup (`> 300 s` on `5` seeds). Any future expansion path should read `knowledge.discovery_edges` in SQL rather than AGE Cypher.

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
