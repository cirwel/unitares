# Apache AGE Projection Retirement & Unified PostgreSQL Backend — Scoping Proposal

**Status:** Draft — for operator decision (no implementation authorized)
**Date:** 2026-12-02 (updated 2026-12-04)
**Reopens:** 2026-10-20 Compose `age` default (`#2961`, `agent-advisory` ratified via `"proceed"`, KG `2026-10-20T07:55:57.326135+00:00`) and 2026-06-17 dual-store verdict (KG `2026-06-17T14:23:13.683631+00:00`)
**Evidence anchor:** KG `2026-12-02T12:18:39.215570+00:00` (`store_finding` 3-family consult + live database audit)

---

## 1. Context & Why This Decision Is Reopened

On 2026-10-20 (`#2961`), `docker-compose.yml` and `.env.example` switched `UNITARES_KNOWLEDGE_BACKEND` to `age` so new Docker installs ran the same path as the reference deployment instead of `KnowledgeGraphPostgres` (which lacked semantic search and `SUPERSEDES` edges). That decision was recorded as `agent-advisory` ratified by `"proceed"` and remains revisitable on new evidence.

Two developments change the evidence:
1. **Zero-dependency SQLite trial (`unitares-trial`, `#3474`)** demonstrated how clean the 6-tool knowledge + supersession model is over plain relational edge tables (`trial_supersedes`) + FTS.
2. **A 2026-12-02 live database + code-surface audit** (verified against live `governance` PostgreSQL `master` and `src/`) established that:
   - `knowledge.discovery_edges` had `related=6,322` and `responds_to=242`, while **all `148` production `SUPERSEDES` forward links lived exclusively in `governance_graph."SUPERSEDES"`** and could not be rebuilt by `_rehydrate_from_postgres` (with `164` `status='superseded'` rows leaving `20` unresolved rows and `4` historical targets in non-`superseded` states).
   - Almost every hot search/lineage path in `KnowledgeGraphAGE` already runs plain PostgreSQL SQL (`ts_rank_cd` FTS, `_pgvector_search` HNSW, `kg_get_response_chain` recursive CTE, `fetch_succession_ancestors` recursive CTE) because AGE 1.7.0 cannot filter variable-length paths by edge property and Cypher node hydration proved ~200× slower on FTS (`7,985 ms` vs `33 ms` in the 2026-11-20 audit).
   - Meanwhile, keeping Apache AGE imposes recurring operational and portability costs: no managed PostgreSQL (`RDS`, `Neon`, `Supabase`, `Cloud SQL`), source C builds on native macOS (`bison`/`flex`), `ag_catalog.ag_graph` namespace OID drift on `pg_dump` restores (hit 2026-11-08), and a two-backend split where unset `UNITARES_KNOWLEDGE_BACKEND=auto` still drops native installs onto `KnowledgeGraphPostgres`.

PR #3490 (merged 2026-12-04) removed AGE's exclusive **link** data by making `knowledge.discovery_edges` (`edge_type='supersedes'`) SQL-canonical and backfilling all `148` production `SUPERSEDES` edges into live PostgreSQL (preserving `4` non-`superseded` target statuses and surfacing `20` unresolved `status='superseded'` rows). PR #3491 (merged 2026-12-04) stops zero-weighted connectivity Cypher fetches on MCP search and hydrates SQL `responses_from` backlinks on AGE reads. **Remaining AGE-only state must still be audited and migrated before cutover:** (1) `knowledge.discoveries` has no `confidence` column (`knowledge_graph_age.py:210`, `src/db/mixins/knowledge_graph.py:252`), and historical rows stored before SQL `provenance_chain` persistence keep `confidence` and `provenance_chain` solely inside AGE vertex `d.metadata` JSON (`knowledge_graph_age_search.py:1716-1769`); and (2) code still guards for AGE-only vertices and vertex/row drift (`KnowledgeGraphAGE.load()` at `knowledge_graph_age.py:1271-1275`, `get_response_chain` orphan fallback at `knowledge_graph_age_search.py:470-496`, and vertex-hydrated `get_discovery`/`query` at `:330-353, :642-655`). Gate 1 and Gate 4 must verify zero AGE-only vertex/property drift and migrate `d.metadata` before AGE is dropped.

---

## 2. Measured Inventory of Remaining Apache AGE Surfaces

| Surface | Current Reader(s) | Current Writer(s) | Disposition / Replacement |
|---|---|---|---|
| `SUPERSEDES` edges | SQL-first (`kg_get_superseded_by`, `#3490`) | SQL-first + best-effort AGE mirror | Shipped (`#3490`) and backfilled (`148/148` live edges in SQL). |
| Vertex `d.metadata` (`confidence`, legacy `provenance_chain`) & vertex/row parity | `_overlay_age_metadata` (`knowledge_graph_age_search.py:1716-1769`), `get_discovery`/`query` (`:330-353, :642-655`), `get_response_chain` orphan fallback (`:470-496`), `load()` (`knowledge_graph_age.py:1271-1275`) | `KnowledgeGraphAGE` (`knowledge_graph_age.py:167-172`); SQL writers omit `confidence` | Add SQL storage (schema migration, single-writer surface), write on store/update, verify AGE IDs are a subset of SQL IDs with property parity, and backfill any AGE-only rows, `confidence`, and historical `provenance_chain` from AGE into `knowledge.discoveries` before cutover. |
| `get_discovery(id)` | AGE Cypher `MATCH (d:Discovery)` with SQL fallback | `KnowledgeGraphAGE` | Replace with `db.kg_get_discovery(id)` directly (once `d.metadata` backfill lands). |
| Unwindowed `query(...)` | AGE Cypher `MATCH (d:Discovery)` (including `run_kg_audit` list path) | `KnowledgeGraphAGE` | Replace with `db.kg_query(...)` (`SELECT` over `knowledge.discoveries`). |
| `_pgvector_search` & embedding refresh | SQL HNSW over `core.discovery_embeddings*` inside `KnowledgeGraphAGESearchMixin` | `KnowledgeGraphAGE` | Move pure-SQL methods into unified `KnowledgeGraphPostgres`. |
| `get_stats(epoch_scope, including_cold)` | Cypher `count(d)`, `collect(d.agent_id/type/status)`, and edge count at `:1012` (`knowledge_graph_age_search.py:926-1048`); callers at `mutation_helpers.py:1934` (`_handle_get_lifecycle_stats`, publishing `raw_current_counts` / `canonical_current_total` with `epoch_scope="current"`), `knowledge/handlers.py:1290`, `admin/handlers.py:282`, `updates/phases.py:555` | `KnowledgeGraphAGE` | Switch callers to `KnowledgeGraphPostgres.get_stats` (`knowledge_graph_postgres.py:382-548`); add `total_edges` from SQL `knowledge.discovery_edges` if callers require it, and account for Docker callers (`_handle_get_lifecycle_stats` in particular) switching from AGE's forced `epoch_scope="all"` to `"current"`. |
| `Tag` / `TAGGED` projection | `backfill_missing_age_nodes` (`knowledge_graph_age_search.py:145-150`), `health_check` (`knowledge_graph_age.py:1151`), and `ConceptExtractor` phase 1 (`concept_extraction.py:166`, via `query_tags_with_discoveries`) | `knowledge_graph_age.py:470-574` | Drop AGE graph backfill check; port `ConceptExtractor` phase 1 to canonical SQL (`db.kg_all_discovery_tags` / `knowledge.discoveries.tags`). |
| `health_check()` | `knowledge_graph_age.py:1138-1190` (`Discovery`, `TAGGED`, and edge counts via Cypher; covered by `tests/test_knowledge_graph_age.py:1779, 1805, 1818`; no `src/` caller) | — | Implement SQL `health_check()` on `KnowledgeGraphPostgres` or explicitly retire the AGE-only method/tests in Gate 1. |
| `get_orphan_discoveries` / `get_stale_discoveries` / `cleanup_stale_discoveries` | `knowledge_graph_age_search.py:2532-2586, 2589-2654, 2752-2819` (return `[]` silently when graph unavailable; no Postgres counterpart or `src/` caller) | `archive_discoveries_batch` | Port orphan/stale queries to SQL (`knowledge.discoveries` + `knowledge.discovery_edges`) or explicitly retire in Gate 1. |
| `get_connectivity_scores_batch` | Check-in enrichment via `semantic_search(..., limit=3)` default `connectivity_weight=0.3` (`enrichment_helpers.py:1001`; MCP search passes `0.0` at `handlers.py:850, 950`, and no `src/` caller passes `exclude_orphans=True`) | AGE `RELATED_TO` / `RESPONDS_TO` / `SUPERSEDES` | Single SQL `UNION ALL` count over `knowledge.discovery_edges` + `knowledge.discoveries`. |
| `_discovery_not_found` prefix hint | `validation_helpers.py:379` | AGE `Discovery` | `SELECT id FROM knowledge.discoveries WHERE id LIKE $1 || '%'`. |
| `/v1/knowledge/flow` | `src/knowledge_flow.py` -> dashboard Discoveries panel | AGE `AUTHORED` + `RELATED_TO` | SQL join over `knowledge.discoveries.related_to` + `core.agents.label`. |
| `Concept` / `ABOUT` / `RELATES_TO` | Pruning ID read (`concept_extraction.py:436`); downstream retrieval/handler read path is **never wired** (State 2 zero-state, not verified disuse); phase 1 reads AGE `Tag`/`TAGGED` (`concept_extraction.py:166`) | Daily `ConceptExtractor` (`src/concept_extraction.py:461, 506, 513, 537` via `db.graph_query`); post-`#3406` prune convergence verified live (`#3491` / `dormant-capability-registry.md:89`: `296` `Concept` vertices, `29,869` `ABOUT` edges, `stale_concepts_deleted=9`, `write_failures={}`) | **Hold separate decision (`WIRED, VERIFIED (#3406) — NO READER`, `dormant-capability-registry.md:89`):** move phase-1 reads **and** all Concept/`ABOUT`/`RELATES_TO` writes/pruning off `db.graph_query` onto a new SQL migration (proposed `discovery_concepts` tables, not yet in repo) + evaluate cluster quality against an operator-set threshold, or formally cancel the task on quality/value grounds. |
| `SPAWNED` lineage DAG | Advisory shadow check in `lineage_reachability.py` | `_create_spawned_edge_bg` | Already superseded by `fetch_succession_ancestors` recursive CTE over `core.identities`. |
| Dormant analytics builders & AGE scripts | Builders: none (`tests/test_age_query_single_column.py` only); CLI scripts: `scripts/dev/age_parity_audit.py:78-123`, `scripts/ops/backfill_age_nodes.py:53-58` | — | Archive or port individual query builders if needed; retire/update both AGE scripts in Gate 3. |

---

## 3. Required Parity & Operational Gates Before Any Code Cutover

Retiring Apache AGE from the stack must **not** begin until an operator approves this direction and all four gates below are verified on a candidate branch:

1. **Unified `KnowledgeGraph` Backend Parity & Metadata Backfill:**
   - Port `_pgvector_search`, `_schedule_embedding_refresh`, `get_connectivity_scores_batch` (over `knowledge.discovery_edges`), `get_orphan_discoveries`/`get_stale_discoveries`/`cleanup_stale_discoveries` (or explicitly retire them), and `archive_discoveries_batch` into one unified `KnowledgeGraphPostgres` implementation so native and Docker installs never diverge; add a SQL migration (single-writer surface) + parity/backfill script verifying AGE IDs are a subset of SQL IDs with property parity and copying any AGE-only rows, `d.metadata.confidence`, and pre-SQL-write `d.metadata.provenance_chain` (`knowledge_graph_age_search.py:1716-1769`) into `knowledge.discoveries` so no discovery loses data or metadata when AGE is dropped.
   - Preserve `KnowledgeGraphPostgres.get_stats` (`knowledge_graph_postgres.py:382-548`, which already implements `epoch_scope`, `by_provenance_source`, `by_agent_explicit`/`implicit`, and `embedding_coverage`), add `total_edges` from SQL `knowledge.discovery_edges` if any caller depends on it, and explicitly accept the Docker stats cutover delta (`_handle_get_lifecycle_stats` at `mutation_helpers.py:1934` and other callers see `epoch_scope="current"` instead of AGE's forced `"all"`, and `total_edges` excludes AGE-only edges).
   - Decide and verify `health_check()` (`knowledge_graph_age.py:1138-1190`): implement SQL parity on `KnowledgeGraphPostgres` or explicitly retire the method and all three tests (`tests/test_knowledge_graph_age.py:1779, 1805, 1818`).
   - Verify parity with AGE absent (`UNITARES_KNOWLEDGE_BACKEND=postgres` on a plain Postgres + `pgvector` container) across:
     - `get_discovery(id)`, status-filtered `query(...)` (including `run_kg_audit`), and `get_stats(...)` (`mutation_helpers.py:1934`, `knowledge/handlers.py:1290`, `admin/handlers.py:282`, `updates/phases.py:555`),
     - `get_superseded_by` and `supersede` / `store(supersedes=...)` / `update(superseded_by=...)`,
     - `GET /v1/knowledge/flow`,
     - Golden retrieval/ranking tests (`tests/test_kg_search_semantic_relevance.py`, `tests/test_kg_search.py`).
2. **Explicit `ConceptExtractor` Disposition (`#3406`, Measurement-Authority Compliant):**
   - On `master`, `docs/operations/dormant-capability-registry.md:89` (updated by `#3491`) marks `#3406` `WIRED, VERIFIED (#3406) — NO READER` (`stale_concepts_deleted=9`, `write_failures={}`, `296` `Concept` vertices, `29,869` `ABOUT` edges). Per `CLAUDE.md` Measurement authority, zero downstream readers reflects the **never-wired** state — never grounds to retire a capability on usage count alone.
   - Before AGE can be removed, migrate **all** `ConceptExtractor` AGE operations off `db.graph_query` — both phase-1 `Tag`/`TAGGED` reads (`concept_extraction.py:166`) and stale-concept reads, deletes, and Concept/`ABOUT`/`RELATES_TO` writes (`concept_extraction.py:436, 461, 506, 513, 537`) — onto new SQL tables via a dedicated schema migration (single-writer surface; `discovery_concepts` does not exist yet), resolve the cluster-collapse and stale-`ABOUT`-edge defects noted in the registry, and obtain an **operator-set deciding standard** (e.g., cluster-balance / coherence bar or retrieval-eval MRR/recall lift in `scripts/eval/retrieval_eval.py`) before wiring a SQL-backed reader or formally cancelling the capability on quality/value grounds.
3. **CI, Container, Docs, and Scheduled-Job Migration:**
   - Update `scripts/ci/kg_graph_proof.py` (verify `knowledge.discovery_edges` + `knowledge.discoveries` instead of Cypher `AUTHORED`/`TAGGED`/`RELATED_TO`) and retire or update AGE-specific scripts (`scripts/dev/age_parity_audit.py:78-123`, `scripts/ops/backfill_age_nodes.py:53-58`).
   - Run the retrieval regression command (`python3 scripts/eval/retrieval_eval.py --include-archived --include-cold --json`, plus `--graph-expand` per `scripts/eval/retrieval_eval.py:555`; also backs `#1699` / the weekly host retrieval check) and verify it stays green once `get_discovery` moves to SQL (`_expand_hybrid_neighbors` at `src/mcp_handlers/knowledge/handlers.py:775` expands `related_to`, `responses_from`, and `response_to` in Python and hydrates missing neighbor documents via `state.graph.get_discovery(id)`).
   - Update `db/postgres/Dockerfile.age-vector` (or add stock `pgvector` target), `REQUIRED_EXTENSIONS` (`src/db/postgres_backend.py`) + `tests/test_required_stack_docs.py`, `tests/test_knowledge_graph_age*.py`, and MCP capability/setup docs (`AGENTS.md`, `CLAUDE.md`, `docs/UNIFIED_ARCHITECTURE.md`, `docs/install/PLAYBOOK.md`, `docs/operations/cloud-deploy-runbook.md`).
4. **Stock PostgreSQL + `pgvector` Restore Drill:**
   - Rehearse `pg_dump` -> `pg_restore` from production data into a clean stock PostgreSQL + `pgvector` instance (no `ag_catalog`), verifying zero AGE-only `Discovery` vertices remained un-migrated, all `2,926+` discoveries (with SQL vertex/row parity plus backfilled `confidence` and historical `provenance_chain` from Gate 1), `knowledge.discovery_edges` (`related`, `responds_to`, `supersedes`), `core.discovery_embeddings_bge_m3`, and recursive lineage CTEs pass.

---

## 4. Separate Open Question: `core.sessions` Expiry vs. Live Redis TTL

During the 2026-12-02 audit, `psql` / `redis-cli` observed `466` `session:*` keys in Redis (`appendonly=yes`, `maxmemory-policy=noeviction`) versus `114` rows in `core.sessions`. This reflects **intended current behavior** pinned by `tests/test_session_cleanup_live_bindings.py`:
- PATH 1 Redis lookups refresh only the Redis key TTL (`_refresh_session_ttl`), leaving `core.sessions.expires_at` unextended;
- `_session_cleanup_pass` deletes expired `core.sessions` rows while intentionally keeping live Redis keys (`redis_live_kept`).

**Trade-off for a future identity-surface decision (untouched here):**
- **Status quo (scoped by `client_session_id` type):**
  - **Keyed `client_session_id`s** (`resolution.py:1308-1384`, `tests/test_keyed_session_ids.py:85`): when PostgreSQL is available and the `core.identities` row exists, clients resume directly from `core.identities` even if Redis is flushed and their `core.sessions` row has expired/been deleted.
  - **Binding-dependent (`legacy`/opaque) session IDs:** stay usable across normal ticks because Redis AOF persists their keys, but if Redis were flushed or unavailable after their initial `core.sessions` row expired, those binding-dependent lookups would fail with `pg_session_missing` until re-onboarding.
- **Bounded SQL refresh:** Probing Redis TTL *before* deleting expired `core.sessions` rows and extending `expires_at` (or gating deletion on Redis TTL expiry) preserves durable Postgres fallback for active binding-dependent sessions, at the cost of updating `tests/test_session_cleanup_live_bindings.py` and checking interaction with `docs/operations/redis-retirement-soak-runbook.md`.
- **Verification needed first:** Add an integration test verifying whether an active binding-dependent client resumes after Redis becomes unavailable post-cleanup before changing cleanup semantics.

---

## 5. Operator Choices Requested

1. **AGE direction:** Approve pursuing Gate 1–4 as an implementation plan to collapse `KnowledgeGraphAGE` into unified `KnowledgeGraphPostgres` (`PostgreSQL + pgvector`), or keep Apache AGE indefinitely as an explicit dependency?
2. **`ConceptExtractor` (`#3406`):** Set the deciding quality/retrieval-lift standard and proceed with porting phase-1 SQL tags + SQL concept storage + downstream wiring (`WIRE+verify`), or explicitly cancel the capability on quality/architecture grounds?
3. **Session-TTL durability:** Keep Redis-only sliding TTL after `SESSION_TTL_HOURS` for binding-dependent session IDs (current contract; keyed IDs already fall back to `core.identities`), or schedule a separate identity-claimed PR for bounded `core.sessions.expires_at` refresh?
