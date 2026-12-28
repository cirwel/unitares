# KG Embedding Comparison (2026-12-27): Pure-NumPy `all-MiniLM-L6-v2` vs `BAAI/bge-m3`

**Read date:** 2026-12-27 (`REPEATABLE READ READ ONLY` snapshot of live `governance` PostgreSQL at `N = 3,141` discoveries, zero database writes).
**Purpose:** Measure the actual retrieval quality and latency delta between the zero-extension pure-NumPy embedder (`src/local_embedding_model.py`, `sentence-transformers/all-MiniLM-L6-v2@c9745ed1d9f2`, ~91 MB, `384d`) and the reference deployment's `pgvector` embedder (`BAAI/bge-m3`, ~2.3 GB + PyTorch, `1024d`) to decide whether unified `KnowledgeGraphPostgres` can standardize on pure-NumPy semantic search across all installs.

## Parity & Latency Measurements (`N = 3,141`, Apple Silicon)

| Measurement | Pure-NumPy `all-MiniLM-L6-v2` | `BAAI/bge-m3` (MPS) |
|---|---:|---:|
| Model load (cold) | `10.9 ms` | `~2,000 ms` |
| Parity vs `sentence-transformers` (10 docs) | max cosine diff `1.19e-07` | reference |
| Warm single-query encode (`n = 69`) | `p50 = 2.62 ms`, `p95 = 3.19 ms` | `p50 = 18.23 ms`, `p95 = 43.72 ms` |
| Brute-force `3,141 × 384` dot product | `p50 = 0.011 ms`, `p95 = 0.012 ms` | `pgvector` Seq Scan (`~1–2 ms`) |
| Runtime dependencies | NumPy only (0 PyTorch, 0 `pgvector`, 0 AGE) | PyTorch + `sentence-transformers` + `pgvector` |

## Retrieval Quality (Exact Serving Path + `rank_by_authority`)

Both dense-only and hybrid RRF (`fuses_long_queries=True` for MiniLM, `<= 12`-term auto routing for `bge-m3`) are reported alongside a long-target (`> 180` words, beyond MiniLM's 256-token window) breakdown.

### 1. Known-Item Pilot (`pilot_48`, `n = 48`, `46 / 48` long targets `> 180` words)

| Scope | Arm | nDCG@10 (`p50` / `mean`) | MRR (`p50` / `mean`) | Recall@5 | Recall@20 | Flat miss |
|---|---|---:|---:|---:|---:|---:|
| `full_corpus` | `fts_only` | `0.631` / `0.584` | `0.500` / `0.532` | `0.729` | `0.792` | `10/48` |
| `full_corpus` | `bge_dense` | `1.000` / `0.859` | `1.000` / `0.836` | `0.896` | `0.979` | `1/48` |
| `full_corpus` | `minilm_dense` | `1.000` / `0.778` | `1.000` / `0.744` | `0.854` | `0.958` | `2/48` |
| `full_corpus` | **`bge_serving_auto`** (live Mac) | **`1.000` / `0.870`** | **`1.000` / `0.843`** | **`0.917`** | **`0.979`** | **`1/48`** |
| `full_corpus` | **`minilm_hybrid_rrf`** (`uvx` path) | **`1.000` / `0.858`** | **`1.000` / `0.819`** | **`0.938`** | **`0.979`** | **`1/48`** |
| `default_visible` | `bge_serving_auto` | `0.250` / `0.471` | `0.208` / `0.465` | `0.500` | `0.542` | `22/48` |
| `default_visible` | `minilm_hybrid_rrf` | `0.431` / `0.482` | `0.250` / `0.462` | `0.542` | `0.542` | `22/48` |

- Paired `nDCG@10` (`pilot_48`):
  - Full corpus, dense only (`minilm_dense - bge_dense`): `delta_mean = -0.0811`, 95% CI `[-0.1658, -0.0034]` (`3W / 11L / 34T`) — dense-only MiniLM trails `bge-m3` as expected.
  - Full corpus, serving (`minilm_hybrid_rrf - bge_serving_auto`): `delta_mean = -0.0125`, 95% CI `[-0.0877, +0.0598]` (`6W / 7L / 35T`) — **95% CI spans zero**, identical `Recall@20` (`0.979`) and `1/48` flat misses.
  - Default visible, serving (`minilm_hybrid_rrf - bge_serving_auto`): `delta_mean = +0.0106`, 95% CI `[-0.0376, +0.0588]` (`3W / 3L / 42T`) — 95% CI spans zero.
  - Long targets (`> 180` words, `n = 46`): `bge_serving_auto` `nDCG@10` mean `0.865` vs `minilm_hybrid_rrf` `0.860` (`Recall@20` identical `0.978`, `1/46` misses).

### 2. Broad Multi-Target Seed (`seed_22`, `n = 22`, `13 / 22` long targets `> 180` words)

| Scope | Arm | nDCG@10 (`p50` / `mean`) | MRR (`p50` / `mean`) | Recall@5 | Recall@20 | Flat miss |
|---|---|---:|---:|---:|---:|---:|
| `full_corpus` | `fts_only` | `0.622` / `0.594` | `0.500` / `0.590` | `0.705` | `0.773` | `2/22` |
| `full_corpus` | `bge_dense` | `0.943` / `0.779` | `1.000` / `0.795` | `0.841` | `0.871` | `2/22` |
| `full_corpus` | `minilm_dense` | `0.631` / `0.611` | `0.750` / `0.621` | `0.667` | `0.795` | `3/22` |
| `full_corpus` | **`bge_serving_auto`** | **`1.000` / `0.772`** | **`1.000` / `0.805`** | **`0.780`** | **`0.902`** | **`1/22`** |
| `full_corpus` | **`minilm_hybrid_rrf`** | **`0.651` / `0.721`** | **`0.750` / `0.720`** | **`0.871`** | **`0.886`** | **`1/22`** |
| `default_visible` | `bge_serving_auto` | `0.324` / `0.343` | `0.134` / `0.421` | `0.311` | `0.417` | `10/22` |
| `default_visible` | `minilm_hybrid_rrf` | `0.388` / `0.390` | `0.417` / `0.492` | `0.386` | `0.386` | `10/22` |

- Paired `nDCG@10` (`seed_22`):
  - Full corpus, dense only (`minilm_dense - bge_dense`): `delta_mean = -0.1677`, 95% CI `[-0.3100, -0.0483]` (`0W / 9L / 13T`).
  - Full corpus, serving (`minilm_hybrid_rrf - bge_serving_auto`): `delta_mean = -0.0515`, 95% CI `[-0.1426, +0.0507]` (`2W / 7L / 13T`) — 95% CI spans zero, identical `1/22` misses, higher `Recall@5` (`0.871` vs `0.780`).
  - Default visible, serving (`minilm_hybrid_rrf - bge_serving_auto`): `delta_mean = +0.0471`, 95% CI `[-0.0250, +0.1487]` (`2W / 2L / 18T`) — 95% CI spans zero.

## Decision Implication

- Pure-NumPy `all-MiniLM-L6-v2` **must** always run with FTS hybrid RRF (`fuses_long_queries = True`): dense-only trails `bge-m3` by `-0.08` to `-0.17` nDCG@10 (`95% CI` strictly negative on both slices).
- With hybrid FTS RRF enabled, the measured serving deltas (`-0.0125` on `pilot_48` full corpus, `+0.0106` on `pilot_48` default visible, `-0.0515` on `seed_22` full corpus, `+0.0471` on `seed_22` default visible) have `95%` bootstrap CIs spanning zero on all four slices, with identical flat-miss counts (`1/48` and `1/22`) and higher `Recall@5` on both full-corpus probes. At `n = 48` and `n = 22`, intervals spanning zero indicate no statistically detectable serving gap on these probes rather than proof of exact equivalence (notably, the broader `seed_22` full-corpus point estimate remains `-0.0515` mean nDCG@10 below `bge-m3`).
- For single-query encoding on Apple Silicon, CPU pure-NumPy `all-MiniLM-L6-v2` runs ~`7×` faster (`p50 = 2.62 ms`) than the live MPS `BAAI/bge-m3` encoder (`p50 = 18.23 ms`) — this compares query encoding against the live MPS runtime rather than CPU-to-CPU or full end-to-end DB query latency — while eliminating PyTorch, `pgvector`, and Apache AGE dependencies.
- Unlocking `UNITARES_EMBEDDING_RUNTIME=numpy` for all `KnowledgeGraphPostgres` installs (while retaining optional `pgvector`/`bge-m3` on the same backend during transition) lets every install (`uvx`, Homebrew, Docker, Cloud, native) share one PostgreSQL backend with no required third-party extensions.
