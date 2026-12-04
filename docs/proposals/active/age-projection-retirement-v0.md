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

PR #3490 (merged 2026-12-04) removed AGE's only irreplaceable data by making `knowledge.discovery_edges` (`edge_type='supersedes'`) SQL-canonical and backfilling all `148` production `SUPERSEDES` edges into live PostgreSQL (preserving `4` non-`superseded` target statuses and surfacing `20` unresolved `status='superseded'` rows). PR #3491 (queued) stops zero-weighted connectivity Cypher fetches on MCP search and hydrates SQL `responses_from` backlinks on AGE reads. With #3490 merged and backfilled, Apache AGE holds zero exclusive durable truth.

---

## 2. Measured Inventory of Remaining Apache AGE Surfaces

| Surface | Current Reader(s) | Current Writer(s) | Disposition / Replacement |
|---|---|---|---|
| `SUPERSEDES` edges | SQL-first (`kg_get_superseded_by`, `#3490`) | SQL-first + best-effort AGE mirror | Shipped (`#3490`) and backfilled (`148/148` live edges in SQL). |
| `get_discovery(id)` | AGE Cypher `MATCH (d:Discovery)` with SQL fallback | `KnowledgeGraphAGE` | Replace with `db.kg_get_discovery(id)` directly. |
| Unwindowed `query(...)` | AGE Cypher `MATCH (d:Discovery)` (including `run_kg_audit` list path) | `KnowledgeGraphAGE` | Replace with `db.kg_query(...)` (`SELECT` over `knowledge.discoveries`). |
| `_pgvector_search` & embedding refresh | SQL HNSW over `core.discovery_embeddings*` inside `KnowledgeGraphAGESearchMixin` | `KnowledgeGraphAGE` | Move pure-SQL methods into unified `KnowledgeGraphPostgres`. |
| `get_stats(epoch_scope, including_cold)` | Cypher `count(d)`, `collect(d.agent_id/type/status)`, and `MATCH ()-[r]->() RETURN count(r)` (`knowledge_graph_age_search.py:904-988`); callers at `knowledge/handlers.py:1290`, `admin/handlers.py:282`, `updates/phases.py:555` | `KnowledgeGraphAGE` | Switch callers to `KnowledgeGraphPostgres.get_stats` (`knowledge_graph_postgres.py:382-548`); add `total_edges` from SQL `knowledge.discovery_edges` if callers require it, and account for Docker's default switching from AGE's forced `epoch_scope="all"` to `"current"`. |
| `Tag` / `TAGGED` projection | `backfill_missing_age_nodes` (`knowledge_graph_age_search.py:145-150`) and `ConceptExtractor` phase 1 (`concept_extraction.py:166`, via `query_tags_with_discoveries`) | `knowledge_graph_age.py:470-574`, `1151` | Drop AGE graph backfill check; port `ConceptExtractor` phase 1 to canonical SQL (`db.kg_all_discovery_tags` / `knowledge.discoveries.tags`). |
| `get_connectivity_scores_batch` | Check-in enrichment (`connectivity_weight=0.3`) & `exclude_orphans=True` | AGE `RELATED_TO` / `RESPONDS_TO` / `SUPERSEDES` | Single SQL `UNION ALL` count over `knowledge.discovery_edges` + `knowledge.discoveries`. |
| `_discovery_not_found` prefix hint | `validation_helpers.py:379` | AGE `Discovery` | `SELECT id FROM knowledge.discoveries WHERE id LIKE $1 || '%'`. |
| `/v1/knowledge/flow` | `src/knowledge_flow.py` -> dashboard Discoveries panel | AGE `AUTHORED` + `RELATED_TO` | SQL join over `knowledge.discoveries.related_to` + `core.agents.label`. |
| `Concept` / `ABOUT` / `RELATES_TO` | Pruning self-read only; retrieval/handler read path is **never wired** (State 2 zero-state, not verified disuse); reads AGE `Tag`/`TAGGED` in phase 1 (`concept_extraction.py:166`) | Daily `ConceptExtractor` (`src/concept_extraction.py`; `#3406` prune convergence verified live: `296` `Concept` vertices, `29,869` `ABOUT` edges, `stale_concepts_deleted=9`, `write_failures={}`) | **Hold separate decision (`WIRE+verify`, `dormant-capability-registry.md:89`):** switch phase 1 to SQL tags, complete the cluster-quality pass against an operator-set threshold, and wire a reader using SQL junction tables (`discovery_concepts`) unless explicitly cancelled on quality/value grounds. |
| `SPAWNED` lineage DAG | Advisory shadow check in `lineage_reachability.py` | `_create_spawned_edge_bg` | Already superseded by `fetch_succession_ancestors` recursive CTE over `core.identities`. |
| Dormant analytics builders | None (`tests/test_age_query_single_column.py` only) | — | Archive or port individual queries if a dashboard consumer asks for them. |

---

## 3. Required Parity & Operational Gates Before Any Code Cutover

Retiring Apache AGE from the stack must **not** begin until an operator approves this direction and all four gates below are verified on a candidate branch:

1. **Unified `KnowledgeGraph` Backend Parity:**
   - Port `_pgvector_search`, `_schedule_embedding_refresh`, `get_connectivity_scores_batch` (over `knowledge.discovery_edges`), `archive_discoveries_batch`, and `confidence` storage parity into one unified `KnowledgeGraphPostgres` implementation so native and Docker installs never diverge.
   - Preserve `KnowledgeGraphPostgres.get_stats` (`knowledge_graph_postgres.py:382-548`, which already implements `epoch_scope`, `by_provenance_source`, `by_agent_explicit`/`implicit`, and `embedding_coverage`), add `total_edges` from SQL `knowledge.discovery_edges` if any caller depends on it, and explicitly accept the Docker stats cutover delta (`epoch_scope` defaults to `"current"` instead of AGE's forced `"all"`, and `total_edges` excludes AGE-only edges).
   - Verify parity with AGE absent (`UNITARES_KNOWLEDGE_BACKEND=postgres` on a plain Postgres + `pgvector` container) across:
     - `get_discovery(id)`, status-filtered `query(...)` (including `run_kg_audit`), and `get_stats(...)` (`knowledge/handlers.py:1290`, `admin/handlers.py:282`, `updates/phases.py:555`),
     - `get_superseded_by` and `supersede` / `store(supersedes=...)` / `update(superseded_by=...)`,
     - `GET /v1/knowledge/flow`,
     - Golden retrieval/ranking tests (`tests/test_kg_search_semantic_relevance.py`, `tests/test_kg_search.py`).
2. **Explicit `ConceptExtractor` Disposition (`#3406`, Measurement-Authority Compliant):**
   - Mechanical `#3406` prune convergence is verified on the reference deployment (`stale_concepts_deleted=9`, `write_failures={}`, `296` `Concept` vertices vs. `672` pre-`#3406`). Per `CLAUDE.md` Measurement authority and `docs/operations/dormant-capability-registry.md:89` (`WIRE+verify`), zero downstream readers reflects the **never-wired** state — never grounds to retire a capability on usage count alone.
   - Switch phase 1 from AGE `Tag`/`TAGGED` (`concept_extraction.py:166`) to SQL `knowledge.discoveries.tags`, resolve the open cluster-collapse and stale-`ABOUT`-edge defects noted in the registry, and obtain an **operator-set deciding standard** (e.g., cluster-balance / coherence bar or retrieval-eval MRR/recall lift in `scripts/eval/retrieval_eval.py`) before wiring a SQL-backed reader (`discovery_concepts`) or formally cancelling the capability on quality/value grounds.
3. **CI, Container, Docs, and Scheduled-Job Migration:**
   - Update `scripts/ci/kg_graph_proof.py` (verify `knowledge.discovery_edges` + `knowledge.discoveries` instead of Cypher `AUTHORED`/`TAGGED`/`RELATED_TO`).
   - Keep `com.unitares.kg-corpus-rerank-gate` (weekly `scripts/eval/retrieval_eval.py --graph-expand`, tracked in `#1699`) green: `_expand_hybrid_neighbors` (`src/mcp_handlers/knowledge/handlers.py:775`) expands `related_to`, `responses_from`, and `response_to` in Python and hydrates missing neighbor documents via `state.graph.get_discovery(id)`, so verify it passes once `get_discovery` moves to SQL in Gate 1.
   - Update `db/postgres/Dockerfile.age-vector` (or add stock `pgvector` target), `REQUIRED_EXTENSIONS` (`src/db/postgres_backend.py`) + `tests/test_required_stack_docs.py`, `tests/test_knowledge_graph_age*.py`, and MCP capability/setup docs (`AGENTS.md`, `CLAUDE.md`, `docs/UNIFIED_ARCHITECTURE.md`, `docs/install/PLAYBOOK.md`, `docs/operations/cloud-deploy-runbook.md`).
4. **Stock PostgreSQL + `pgvector` Restore Drill:**
   - Rehearse `pg_dump` -> `pg_restore` from production data into a clean stock PostgreSQL + `pgvector` instance (no `ag_catalog`), verifying all `2,926+` discoveries, `knowledge.discovery_edges` (`related`, `responds_to`, `supersedes`), `core.discovery_embeddings_bge_m3`, and recursive lineage CTEs pass.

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
