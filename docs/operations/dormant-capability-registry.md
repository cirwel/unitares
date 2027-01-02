# Dormant Capability Registry

**Purpose.** This registry distinguishes *built-but-unwired capability* from *genuine
cruft*, so cleanup is a deliberate act, not a guess. UNITARES has a recurring failure
mode: a capability gets built, never wired to a consumer, comes to *look* dead by a
usage audit, gets deleted — and later gets rebuilt. Almost every item below would fail a
naive "is it called? no → delete" sweep, yet most are on the vision path. This document
is the record that keeps them from being deleted by accident.

**Source.** Three-lens inventory, 2026-06-16 (KG/search · identity/lineage/trajectory ·
dialectic/synthesis/agents/MCP), each cross-checked against the live `governance` DB,
the running MCP process, and the BEAM listeners. ~25 dormant items found; only ~6 are
genuine cruft.

## How to use this registry

1. **Before deleting any "dead" code, check here.** If it's listed `KEEP-DORMANT` or
   `WIRE`, it is parked deliberately — do not cut it without an explicit decision that
   updates this file.
2. **Verify "it's dead" against live runtime, not grep.** This inventory's adversarial
   pass caught **5+ false "it's dead" claims** (see *Verified-wired / false-dead* below).
   A function with zero static callers may still be (a) invoked via MCP/dynamic dispatch,
   (b) a delegate behind a consolidated tool, (c) data-starved but correctly wired. Check
   row counts / edge counts / logs before concluding absence.
3. **A caller count opens an investigation; it does not close one.** A zero count is a
   perfectly good *lead* — it is how anything gets onto this list at all, and nobody is
   asking for it to stop being collected. What it cannot do is carry a verdict, and `CUT` is
   the verdict that matters, because it is the only irreversible one.

   Three rows in this file said `0 callers` about code with live call sites, and two of them
   said *Cut* (2026-08-13, all three corrected below). The shapes that defeated the scans,
   none exotic:

   | Miss | Example |
   |---|---|
   | Method called on an instance | `audit_logger.log_auto_attest(...)` |
   | Call in the same file as the definition | `check_reviewer_stuck` |
   | Group claim covering a member that is used | `calibration_health_check_async` |
   | Reached only through a package `__init__` | `identity/core.py`, `process_binding_handler.py` |
   | Consumer is a test, by design | `trust_contract_lint.py` |

   So keep the count and record what produced it. "No static reference outside its own module
   (does not resolve instance-method or string-dispatch calls)" says the same thing as
   "0 callers" while stating its own reach, so a reader can see what it missed and rebut it.
   A bare number invites the reader to treat a search result as a fact about the world.

   The count is enough to move a row to `DECIDE` or `KEEP-DORMANT` — both reversible, both
   just parking. Only a checked call site is enough for `CUT`.
   `docs/dev/TOOL_EDGE_INDEX.md` settles the delegate-behind-a-tool case directly, since it
   is generated from the live registries rather than from source.
4. **New capability should not merge unwired.** Ship it with one wired consumer, *or* add
   a `KEEP-DORMANT` entry here naming what would wire it. "Wire-on-build."
5. **Status legend:** `WIRE` = should be connected, has clear payoff · `KEEP-DORMANT` =
   deliberately parked (roadmap frontier or external-dependency gated) · `DECIDE` = needs
   an operator wire/cut call · `CUT` = genuine cruft, safe to remove *after* its call sites
   are checked (rule 3).

---

## Theme 1 — The graph is written but never reasoned over

The write side lays AUTHORED / RELATED_TO / TAGGED edges (SPAWNED retired in
PR #3750, authorized 2026-12-29T00:13:07Z via `operator-decision` in KG
`2026-12-28T07:39:22.587940+00:00`; lineage is relational-canonical via
`core.identities`), while higher-order graph *reasoning* over them is absent or
hand-rolled in SQL/Python. The recurring false-archival bug lived here until
closed by the lease plane.

| Capability | Location | Live evidence | Status |
|---|---|---|---|
| ~~SPAWNED lineage DAG — written, traversed only as an advisory cross-check~~ | `src/db/age_queries.py` (`create_spawned_edge` retained until AGE removal PR); `_create_spawned_edge_bg` and `_age_ancestors` / `_record_reachability_agreement` removed | 2026-06-17 baseline showed 296 SPAWNED edges vs 473 relational `parent_agent_id` (~37% bg-writer drift); 2026-12-27 live audit verified 1,709/1,711 AGE `SPAWNED` edges already matched `core.identities.parent_agent_id`; the fire-and-forget AGE writer and advisory AGE cross-check have been retired and `scripts/ci/minimal_core_probe.py` now verifies `core.identities` directly | **RETIRED** (PR #3750; authorized 2026-12-29T00:13:07Z via `operator-decision` in KG `2026-12-28T07:39:22.587940+00:00` lifting the 2026-12-04 hold `2026-12-06T05:58:51.184291+00:00` and reversing the 2026-06-17 `KEEP-DORMANT` hold) — relational recursive CTE over `core.identities` (`fetch_succession_ancestors` in `lineage_reachability.py`) plus lease-plane presence (`agent:/<uuid>`, #796/#797) is the sole canonical lineage path; AGE 1.7 still cannot causal-filter variable-length paths. |
| Lineage liveness reasoning hand-rolled, single-hop | `mcp_handlers/lifecycle/stuck.py` (`_live_lineage_parent_ids`, `_is_superseded_by_lineage`, `_archive_superseded_parents`) | Reads `parent_agent_id` single-hop; the transitive ancestor set comes from a relational recursive CTE in `lineage_reachability.py` (only when `UNITARES_ENABLE_AUTO_AGENT_ARCHIVAL` is on: shadow by default, drives archival under `UNITARES_LINEAGE_TRANSITIVE_ARCHIVAL=true`); multi-hop SPAWNED reachability deliberately NOT adopted (see above) | **RESOLVED via lease plane** (was "WIRE to the above") — the false-archival bug (#720/#721/#725/#726/#779) was closed by sourcing liveness from the `agent:/<uuid>` presence lease (#796/#797), not by AGE multi-hop. This relational path is the live, intended design — not dormant, not a WIRE item. |
| `supersedes=` store param creates the SUPERSEDES edge | `mcp_handlers/knowledge/mutation_helpers.py` (`_persist_store_discovery` → `_record_supersession_edge`) | Store, update (`superseded_by=`), and `knowledge(action="supersede")` persist `supersedes` edges in canonical PostgreSQL `knowledge.discovery_edges` (#3490, #3749, #3759) and resolve transitive replacement chains on read | **RESOLVED** (#991, migrated to SQL in #3490/#3759) — activates the ranking penalty below |
| SUPERSEDES connectivity ranking penalty | `storage/knowledge_graph_age.py` (`OPTIONAL MATCH (newer:Discovery)-[s:SUPERSEDES]->(d)`) | Coded into every search blend: each inbound SUPERSEDES edge halves the entry's connectivity score, which changes ranking only when that score is nonzero (the entry has inbound RELATED_TO/RESPONDS_TO edges) | live since the edge was wired (#991) |
| RESPONDS_TO edges + `get_response_chain` | `src/db/mixins/knowledge_graph.py` (`kg_get_response_chain`), `src/storage/knowledge_graph_postgres.py` (`get_response_chain`), `src/mcp_handlers/knowledge/handlers.py` (`knowledge(action="details", include_response_chain=true)`) | **Corrected 2027-01-02 (prior "0 callers / 0 edges" claim was stale):** live `governance` DB holds `372` `responds_to` edges in `knowledge.discovery_edges` and `373` `response_to_id` rows in `knowledge.discoveries`; `db.kg_get_response_chain` traverses them via relational SQL recursive CTE (`1,049` chain rows at depth <= 10 verified live and in the Gate 4 PG18 restore drill) | **LIVE (relational SQL)** — active reply/response-chain path; not dormant and no longer AGE-backed |
| Related-finding expansion reads a SQL field, not graph edges | `src/retrieval.py` (`related_expansion_enabled`) | Off by default (`UNITARES_ENABLE_RELATED_EXPANSION` unset); when on, reads the stored `related_to` SQL field. The deprecated `UNITARES_ENABLE_GRAPH_EXPANSION` name still works as a fallback | **RENAMED** (#2987) — the name now describes the implemented path. Expansion over AGE edges remains an unbuilt option |
| Cross-agent knowledge-flow query (collaboration DAG) | `src/knowledge_flow.py`; `src/db/mixins/knowledge_graph.py` (`kg_query_knowledge_flow`); `GET /v1/knowledge/flow`; dashboard Discoveries panel | Originally fixed on AGE Cypher in #2946 (`tests/test_age_query_single_column.py` held `query_cross_agent_knowledge_flow` to one column). **Migrated to relational PostgreSQL SQL in PR #3749:** `src/knowledge_flow.py` now queries `knowledge.discoveries` + `knowledge.discovery_edges` via `db.kg_query_knowledge_flow()` (resolving labels from `core.agents`) with zero AGE `graph_query` calls | **WIRED (relational SQL, #3749; originally #2946)** |
| Orphaned AGE analytics queries (entropy↔work, unresolved-questions-with-entropy, etc.) | `src/db/age_queries.py` (`query_entropy_work_correlation`, `query_unresolved_questions_with_entropy`) | Zero callers outside the module (after PR `#3749` migrated `ConceptExtractor` to SQL, `query_tags_with_discoveries` also has no `src/` caller). **Runnable since 2026-10-20:** both builders used to RETURN several columns, which `graph_query` rejects on column arity, so neither could have run if wired. Each now returns one map per row, and `tests/test_age_query_single_column.py` holds every builder in the module to one RETURN column. Verified live in a read-only transaction: the unresolved-questions query returns 3 rows, each with `context_entropy` null; the entropy↔work query returns 0 rows. Both zeros are starved inputs, not unused output: the graph has 0 `self_observation` Discovery nodes and 0 TEMPORALLY_NEAR edges (their writer, `create_temporally_near_edge` below, has no caller). | **SCHEDULED FOR CUT (post-1-release AGE removal PR)** (`agent-advisory` / `operator_go_ahead`, KG `2027-01-02T18:08:17.719169+00:00`) — retained importable during the 1-release AGE deprecation window (`#3759`), then removed with `src/db/age_queries.py`. Revisit trigger: if an entropy↔work dashboard feature is later specified, build it directly in relational SQL over `core.agent_state` + `knowledge.discoveries` rather than reviving Cypher. |
| `link_discoveries` manual typed-edge API | `storage/knowledge_graph_age.py:2034` | no static reference found, no MCP tool exposes it | **KEEP-DORMANT** — useful if a manual-curation surface lands |

## Theme 2 — The synthesis loop is built end-to-end but nothing fires it

The detector and the actuator both exist; the wire between them does not. This is the
"accumulation / graveyard" problem (the KG re-discovers the same findings and never
consolidates them).

| Capability | Location | Live evidence | Status |
|---|---|---|---|
| `knowledge action=synthesize` (topic rollups) | `mcp_handlers/knowledge/synthesis.py`; routed `consolidated.py:99` | **0 calls in 324MB tool_usage.jsonl; 0 `rollup::` rows ever**; only a manual action, nothing fired it. Since #2948 the server's `kg_synthesis` background task runs it (`src/kg_synthesis_schedule.py`), bounded per run | **WIRED, default `shadow`** (#2948) — `UNITARES_KG_SYNTHESIS_SCHEDULE=shadow` plans and logs rollups without writing them; `apply` writes them (rollups are rows every agent's search sees, so that is an operator setting); `off` stops the task. The zero `rollup::` count stays expected under `shadow` |
| `consolidation_hint` ("found 3×, all open") | producer `mcp_handlers/knowledge/handlers.py:934` | Computed, returned in the store payload; until #2948 discarded, 0 consumers. The store path now queues the hinted topics for the next `kg_synthesis` run (in memory, bounded; a restart drops the queue and the dense-topic sweep covers it) | **WIRED** (#2948), acting under the synthesis task's mode above |
| Concept extraction → relational concept tables (`knowledge.concepts`, `knowledge.discovery_concepts`, `knowledge.concept_relations`) | `src/concept_extraction.py`; `src/db/mixins/knowledge_graph.py` (`kg_upsert_concept_and_members`, `kg_replace_concept_relations`, `kg_delete_concepts`); `src/background_tasks.py:134` (`concept_extraction_background_task`, unscheduled) | Originally failed silently on AGE until fixed post-#3406 (2026-12-04), then migrated off AGE onto relational PostgreSQL tables in PR `#3749` (migration `089`). Live audit on 2027-01-02 (`governance` DB): `330` concepts, `40,349` `discovery_concepts`, `5,953` `concept_relations`, with `~92%` of discoveries collapsed into a single provenance mega-cluster (`9954bc668cecd6b9`) and zero downstream readers | **STAGED-RETIRED (Stage 1)** (`agent-advisory` / `operator_go_ahead`, KG `2027-01-02T18:08:17.719169+00:00`) — daily background scheduling removed from `start_all_background_tasks()`; `src/concept_extraction.py`, `concept_extraction_background_task`, and the SQL concept tables remain intact for one release before physical removal. Revisit trigger: re-enable or redesign only when a named downstream consumer supplies representative queries that demonstrably beat FTS + embeddings on held-out `scripts/eval/retrieval_eval.py` MRR/recall without recreating a provenance mega-cluster. |

## Theme 3 — Feeders are starved (wired, but the input never arrives)

| Capability | Location | Live evidence | Status |
|---|---|---|---|
| `auto_ground_truth` objective-outcome grader | `auto_ground_truth.py:330` | Task fires (6h) but gated on `has_exogenous_signals()`; **0/200 recent rows carry exogenous signal** — updates ≈0/cycle | **WIRE** — attach outcome_events / tool-results to the `auto_attest` payload (those signals already flow elsewhere) |
| R1 over-claim detector / `demote_lineage` | `identity/lineage_lifecycle.py:408-445` | **0 demote events ever** (vs 23 promotes); R1 only ever returns `plausible` or `inconclusive@p=0.0`, never `unsupported` — EISV trajectories too sparse | **KEEP-DORMANT + fix feeder** — the logic is correct, it's the lineage-integrity backstop; don't cut |
| R1 calibration lifecycle (`seeded`→`earned`) | `identity/trajectory_continuity.py:189`; `core.r1_calibration_state` | 1 row, 44d stale; all 5,112 R1 scores stamped `seeded`, 0 `earned` — scores produced but never made authoritative | **DECIDE** — wire the promotion, or declare R1 advisory-only |

## Theme 4 — Deliberate dormancy (roadmap frontier / external-dependency gated)

These are intentionally parked. **They are the most at risk of being deleted as "dead"
and the registry's primary protectees.**

| Capability | Location | Why parked | Status |
|---|---|---|---|
| Agent Orchestrator on BEAM (ephemeral spawn + lineage provisioning) | `elixir/agent_orchestrator/lib/.../agent_runner.ex` | **Not parked — corrected 2026-09-17; "nothing spawns through it yet" was already stale when this row was written, and "Wave-3b frontier" named the wrong wave (3b is the identity-middleware handler port).** Decision A of the 2026-06-24 Wave-3 gate closed **GO, and DONE**: first consumer named = the orchestrated independent dialectic reviewer, de-inerted and serving live reviews 2026-06-23 (#1020/#1021/#1024/#1025/#1029; verified live: own-identity reviewer submitting `agrees=false`). That consumer is `src/mcp_handlers/dialectic/orchestrator_dispatch.py`, called from `src/mcp_handlers/dialectic/handlers.py` and POSTing `/v1/agents`; `docs/operations/archive/public-presentation-audit-2026-09-10.md` records session `e9bb8272f69786d7` completing through it. Dispatch is opt-in: `UNITARES_DIALECTIC_ORCHESTRATED_REVIEW` defaults to `0`, and any dispatch failure returns to the in-process synthetic reviewer, which stays both the default and the fallback — so a default install still spawns nothing through it. Provisioning shipped #581/#590/#648. | **BUILT + WIRED, DEFAULT-OFF** (same status the Theme 6 row for this flag already carries) — keep the tag so it survives cleanup; a zero on a default install measures the flag, not demand. Theme 8's orchestrator-vouched-identity row still carries "the BEAM Agent Orchestrator landing on a live surface" as its wake condition, and the orchestrator has landed in the opt-in configuration — that row is due its own read, not an automatic wake: `src/substrate/vouch.py` remains self-declared inert, and waking a credential seam is a separate decision with its own evidence bar. |
| Resident-validation authority/canary framework | `src/evaluation/resident_validation/{model,runner,invocation}.py` | Complete + tested; awaits a supervisor tick. Encodes governed-resident capability boundaries (forbidden deploy/merge/force-push) | **KEEP-DORMANT** — the authority model; do not cut |
| `verify_trajectory_identity` + `trajectory_step` middleware | `trajectory_identity.py:885`; `mcp_handlers/middleware/trajectory_step.py` | Wiring correct, gated on a caller `trajectory_signature`; 0/30k `agent_state` rows carry one — awaits anima/embodied submission | **KEEP-DORMANT** — embodied-only |
| `trajectory_shape_similarity` / `_eisv_trajectory_similarity` (DTW discrimination primitive) | `trajectory_identity.py:363/215` | no static reference found; central to the trajectory-identity paper; nothing emits the per-dim arrays it needs | **DECIDE** — wire `compute_behavioral_trajectory` to emit + call, or cut. The measurement-only [legacy coherence identity ablation](../proposals/active/legacy-coherence-identity-ablation-v0.md) is the current evidence-gathering step. |
| Lineage credit-assignment aggregation | `identity/provenance_chain.py:83/170` | Read/scoring half orphaned; write half produces empty chains (0/1056) | **DECIDE** — depends on whether discovery→lineage attribution is still a goal |
| S22 H5 cross-harness coverage assessor | `identity/s22_h5_comparison.py:110/190/277` | Diagnostic-script-only; input data live (30k provenance rows) but no MCP surface reads the gate | **DECIDE** — surface via `get_governance_metrics`, or keep as a script |
| `backfill_calibration_from_historical_sessions` | `mcp_handlers/dialectic/calibration.py:193` | One-shot admin migration util; no scheduled caller (by design) | **KEEP-DORMANT** — document as manual-only |
| ~~Cross-device / orchestration audit API (`AuditLogger.log_orchestration_request` / `log_orchestration_complete` / `log_cross_device_call` / `log_device_health_check` / `log_eisv_sync`)~~ | Removed | **CUT 2026-09-13** — the writer's only caller was the external `unitares-pi-plugin` (Mac→Pi orchestration and the Steward sync loop), retired by operator decision together with the rest of the Mac→Pi coupling (#2189). Lumen's sensor-derived EISV reaches governance through its own check-ins (`body_eisv_projection`), which needs no server-side Pi address. |

## Theme 5 — Mechanical singletons (vulture cross-pass, 2026-06-16)

> **Known blind spots in this pass (found 2026-08-13).** Its "zero static references" claim
> missed at least two call shapes: a **method called on an instance**
> (`audit_logger.log_auto_attest(...)`) and a **call in the same file as the definition**
> (`check_reviewer_stuck`). One row here was also wrong for a single member of a grouped
> claim (`calibration_health_check_async`). Treat a zero-reference reading in this theme as a
> lead, not a finding, and confirm the call sites before acting on it.

A second, mechanical pass (vulture → cross-referenced every flagged symbol against the
whole repo, py + json + plist + elixir + js + md, to catch string-based dispatch) found
these smaller built-but-unwired functions the three-lens capability inventory above did
not enumerate. Each has **zero static references repo-wide** after excluding this codebase's
dynamic-dispatch patterns — the 73 reflectively-loaded `*Params` schemas, the 9
`@enrichment(order=N)`-registered `enrich_*` functions, the 4 pydantic
`@model_validator`/`@field_validator` methods, and the `importlib`-over-list-literal schema
loader. Those exclusions are *why a naive vulture sweep is unsafe here* and are recorded so
they are not re-flagged.

| Capability | Location | Live evidence | Status |
|---|---|---|---|
| ~~`create_indexes` AGE index-DDL builder~~ | was `src/db/age_queries.py` | no static reference found; AGE indexing is done by inline `CREATE INDEX` DDL in `storage/knowledge_graph_age.py` | **CUT — executed 2026-09-13.** Re-confirmed zero callers first; the nearby `_create_indexes` hits are the live `KnowledgeGraphAGE` method, a different symbol, and are untouched. **But this row's stated justification was too strong, and the correction outlives the cut:** the two are not equivalent. The live method creates three property-blob indexes (`idx_discovery_props`, `idx_agent_props`, `idx_tag_props`); the deleted builder declared thirteen field-level ones, including partial EISV indexes (`idx_eisv_e/s/v … WHERE type = 'self_observation'`) and `idx_discovery_timestamp`/`_status`/`_severity`. Those thirteen exist nowhere — the builder never ran, so nothing regressed by deleting it, and no index was dropped. What is gone is the *record* that someone once thought AGE wanted field-level indexes. If AGE search latency is ever investigated, that hypothesis is in git history at this commit, not in the live schema. |
| `create_temporally_near_edge` | `src/db/age_queries.py` | TEMPORALLY_NEAR edge writer, no static reference found; 0 TEMPORALLY_NEAR edges in the live graph (2026-10-20), so the entropy↔work query in Theme 1 has nothing to read | **SCHEDULED FOR CUT (post-1-release AGE removal PR)** (`agent-advisory` / `operator_go_ahead`, KG `2027-01-02T18:08:17.719169+00:00`) — same post-1-release removal disposition as the orphaned AGE entropy analytics in Theme 1 |
| `calibration_db.py` async wrapper layer (`get_calibration_async` / `update_calibration_async`) | `calibration_db.py:12/21` | No static reference found for these two; live calibration writes go through `calibration.py` / `sequential_calibration.py` / `src/db/mixins/calibration.py`. **`calibration_health_check_async` was in this row and is NOT dead** — `services/runtime_queries.py:725` calls it from `get_health_check_data` (corrected 2026-08-13). | **DECIDE/CUT** for the remaining two — NB the *store* `core.calibration` is busy (see false-dead list); these *wrappers* are the dead path, not the store |
| ~~`_get_pg_db` private accessor~~ | was `calibration.py` | no static reference found | **CUT — executed 2026-09-13.** The dead seam was wider than the row: `self._pg_db` was assigned in `__init__` and read *only* inside this accessor, so the lazy-PostgreSQL-backend seam in `CalibrationChecker` went with it. Checked against the `_CalibrationCheckerProxy.__getattr__` forwarder too — nothing requests the name. Live calibration writes are unaffected; they go through `calibration.py` / `sequential_calibration.py` / `src/db/mixins/calibration.py` as the row below records. |
| `check_idle_agents` / `get_recent_events_for_agent` | `event_detector.py:451/495` | no static reference found | **DECIDE** |
| `list_restartable_tasks` | `background_tasks.py:1758` | no static reference found | **DECIDE** |
| `reset_pin_match_scope` | `mcp_handlers/context.py:263` | no static reference found | **DECIDE** |
| `get_reviewer_stuck_recovery` | `mcp_handlers/dialectic/responses.py:51` | **Premise void as of 2026-09-13.** Its prior basis was "same dead chain as `check_reviewer_stuck` (CUT below)" — `check_reviewer_stuck` was withdrawn 2026-08-13 as false-dead (called on a registered request path). Its only other reference is a **test**: it is one of twelve recovery builders in the `RECOVERY_BUILDERS` parametrisation of `tests/test_dialectic_recovery_pointers.py`. A test-only reference means deleting the function costs a row of guard coverage; it says nothing about whether any caller wants the capability. | **DECIDE** — no production caller is known and none has been ruled out; the prior CUT is void because its premise was another withdrawn row, not because this function was shown to be live. Re-status only on evidence about its intended capability. |
| `reranker_available` | `reranker.py:190` | no static reference found (`rrf_fuse`/`apply_tag_boost` are live; this flag-check is not) | **DECIDE** |
| `register_extra_schemas` / `register_extra_descriptions` plugin entry-point API | `tool_schemas.py:20`; `tool_descriptions.py:145` | Published `governance_mcp.plugins` hook; **0 consumers** (incl. the plugin repo) | **KEEP-DORMANT** — extension hook, removal is a deprecation decision |
| `gateway_server.py` `main()` script entrypoint | `src/gateway_server.py:99` | Has `__main__`; launched out-of-band via the gateway plist *template* (`scripts/ops/com.unitares.gateway-mcp.plist.template`), not by any import — install state is deployment-specific | **DECIDE** — confirm the gateway plist is installed on the target deployment |

## Cross-repository consumer audit (2026-09-13)

A caller count taken inside this repo bounds nothing about consumers outside it.
At the time of this audit, `unitares-pi-plugin` was a first-party consumer that
imported `src.*` directly. Review `490c7cf515b89a6e` initially refused three
2026-09-13 cuts on that ground, so the audit below records the missing evidence.
The Pi plugin was subsequently retired by operator decision, and its five
`AuditLogger.log_*` orchestration methods were cut as recorded above; the
earlier KEEP-DORMANT disposition is no longer current.

Audited at `unitares-pi-plugin@4a49267` (shallow clone, 19 Python files):

| Symbol | Hits |
|---|---|
| `create_indexes` | 0 |
| `query_response_chain` | 0 |
| `_get_pg_db` | 0 |

The plugin imports 19 `src.*` modules — `agent_state`, `agent_storage`, `audit_log`,
`background_tasks`, `health_thresholds`, `lease_plane*`, `logging_utils`,
`mcp_handlers.*`, `tool_descriptions`, `tool_schemas`. **Neither `src.db.age_queries`
nor `src.calibration` appears in that set**, so the cut symbols are unreachable from it
by import as well as by name.

**Scope, stated so it is not over-read:** this covers the one first-party companion
repository known to import `src.*`. It does not cover an unknown third-party consumer,
and no absence of `__all__` would have — `__all__` governs `from x import *` only, and
a public module-level name stays importable regardless. Re-run this audit against any
new companion repo before citing it.

## Genuine cruft — CUT candidates (check the call sites before deleting)

> **This table was headed "the only delete-safe set" until 2026-08-13, when two of its rows
> turned out to be live code.** `log_auto_attest` is called from the governance monitor's
> decision path and `check_reviewer_stuck` from a registered dialectic handler; both said
> "0 callers" and both said Cut. Nothing was deleted, but the label was doing work it had
> not earned. Treat a row here as a *candidate* and confirm the call sites yourself —
> Rule 2 applies in this table more than anywhere else in the file.
>
> **A withdrawal does not propagate on its own (2026-09-13).** A re-derivation of the
> open CUT rows found that half of them no longer held: two were clean and were executed,
> three were not. `get_reviewer_stuck_recovery` was carried solely by "same dead chain as
> `check_reviewer_stuck`" — a row withdrawn seven months earlier — so the 2026-08-13
> correction had already voided it, and nobody noticed because the dependency was stated
> in prose and never traversed. `ESCALATE` failed differently: its evidence was sound but
> measured the wrong thing, counting how often the branch *fired* and concluding the code
> was unreachable, when the string is a live default in five modules.
>
> Two habits follow. **A row whose premise is another row is void the moment that row is
> withdrawn** — when you withdraw one, grep this file for its name before you stop.
> And **say which question your evidence answers.** "0 callers" and "0 occurrences in
> production" are different findings; only the first is about reachability, and only
> reachability licenses a cut. A row that cannot name its question cannot carry `CUT`,
> which remains the one irreversible verdict in this file.

| Item | Location | Note |
|---|---|---|
| ~~backfill embeddings script~~ | Removed legacy migration script | Hardcoded to the legacy 384d `core.discovery_embeddings` table, which live search no longer reads — broken against the active bge-m3 model. **CUT** (script-cleanup sweep): removed; recoverable from git history if the legacy table is ever backfilled |
| Legacy `core.discovery_embeddings` table (1887 rows, 384d) | DB | Superseded by `_bge_m3` (1056, clean). **Cut after** concept-extraction confirmed reading the active table. 2026-10-19: confirmed, `ConceptExtractor._fetch_embeddings` reads `get_active_table_name()`. Note before any cut: this unsuffixed table is the *active* table for the default `minilm` model, so it is legacy only on a deployment that set `UNITARES_EMBEDDING_MODEL=bge-m3` |
| ~~`query_response_chain` builder~~ | was `src/db/age_queries.py` | Dead duplicate; `get_response_chain` uses its own inline Cypher. **CUT — executed 2026-09-13.** Re-confirmed zero callers across `src/`, `tests/`, `scripts/`, `agents/` first, and `age_queries.py` uses no `getattr`/`importlib` dispatch, so nothing in this repo reaches it dynamically. **The scope of that claim is in-repo only:** `__all__` governs `from x import *` only, so a public module-level name stays importable by any out-of-repo consumer regardless; what bounds the risk here is the separate cross-repo check recorded above. Recoverable from git history. |
| ~~`log_auto_attest` typed helper~~ | `audit_log.py` | **Withdrawn 2026-08-13 — it is called.** See *Verified-wired / false-dead*. |
| Quorum `ESCALATE` resolution branch | `dialectic_protocol.py:196`; handler `:1526` | **Withdrawn 2026-09-13 — the cut premise does not survive the call sites.** "0 of 47 sessions ever escalated" measured *outcomes*, not *reachability*: `"escalate"` is a live contract string, not a dead branch. It is the **default** recommendation in three places in `mcp_handlers/dialectic/handlers.py` (`.get("recommendation", "ESCALATE")`), a permitted value in `schemas/dialectic.py` `Literal[...]` and `mcp_handlers/types.py`, a disagreement signal in `dialectic/calibration.py`, and asserted in `tests/test_dialectic_session_pure.py`. Deleting the enum would change what the synthesis path falls back to — a **behavior change**, not cleanup. Re-open only as a deliberate default-value redesign with its own review. |
| ~~`answer_question` handler~~ | Removed | **CUT** — it was `register=False` and unrouted; linked answers remain available through `knowledge(action="store", discovery_type="note", response_to={..., "response_type": "answer"})` |
| ~~`check_reviewer_stuck`~~ | `mcp_handlers/dialectic/handlers.py` | **Withdrawn 2026-08-13 — it is called, on a registered request path.** See *Verified-wired / false-dead*. |
| CIRS announce tools (void_alert / state_announce / coherence_report / …) | 7 `register=False` handlers + `cirs_protocol` router; check-in hooks in `src/mcp_handlers/cirs/hooks.py` | **KEEP-DORMANT** — the CIRS *monitor* path runs per check-in (`255` lifetime `cirs_resonance` outcome rows, `1` in `SH1`), while `audit.tool_usage` as of 2026-11-28 holds `4` `cirs_protocol` calls all-time (`2` `void_alert` queries on 2026-09-24, `1` `state_announce` query on 2026-09-22, `1` bare error on 2026-09-12; `0` manual writes). That count is State 1 telemetry (hidden from progressive tool advertisement), not a removal verdict. `#2183` repaired query/parameter dispatch and `#2875` restored the check-in auto-emit imports that populate `_void_alert_buffer` and `_state_announce_buffer` for those queries; `resonance_alert` and `stability_restored` remain excluded from `CirsProtocolParams.protocol` with no reachable reader, so `maybe_emit_resonance_signal` is gated default-off behind `UNITARES_CIRS_RESONANCE_BUFFER=0` (2026-11-28) |

## Verified-wired / false-dead (do NOT re-flag these)

The adversarial pass confirmed these are live, correcting plausible "looks dead" reads:

- **`core.calibration`** is busy (version 3958, updated today) — the *real* calibration
  store. Only `core.r1_calibration_state` (the R1 seeded/earned flag) is stale.
- **The AGE graph IS read on weighted search and enrichment** — inbound-link scoring in `_blend_with_connectivity` runs when `connectivity_weight > 0` (such as check-in enrichment, which calls `semantic_search` with the default `connectivity_weight=0.3` and `exclude_orphans=False`) or `exclude_orphans=True` (no live caller sets `exclude_orphans=True`); MCP `search_shared_memory` passes `connectivity_weight=0.0, exclude_orphans=False` and skips the zero-weighted Cypher fetch. Graph *traversal/synthesis* is dormant; weighted graph *scoring* is wired.
- **The dialectic engine IS firing** — 49 sessions (latest 2026-06-16), auto-resolve sweeper
  every 10 min, reviewer selection/calibration/resolution all live. (#563 heterogeneous
  reviewer is Ollama-contingent, latent-not-unwired.)
- **WAVE_3A `health_check` IS live on BEAM** (:8770, pid 24460 carries the flag). A stale
  second listener (pid 2284) lacks the flag and false-reads "dark" — verify the right pid.
- **The 24 `register=False` handlers** behind the 7 consolidated mega-tools are *delegates*,
  not unwired surface.
- **`retrieval.py` `rrf_fuse`/`apply_tag_boost`**, `find_similar`, `semantic_search`,
  `full_text_search`, `knowledge_graph_lifecycle` (daily task) — all live.
- **`log_auto_attest` IS called** — `governance_monitor.py:1505` invokes it on the
  `audit_logger` singleton (`audit_log.py`, `AuditLogger.log_auto_attest`) while recording an
  un-suppressed decision. Listed as `0 callers` → **Cut** in the CUT-candidates table until
  2026-08-13. The call is a method on an instance, which a symbol-level caller scan does not
  resolve.
- **`check_reviewer_stuck` IS called** — `mcp_handlers/dialectic/handlers.py:1489`, inside
  `handle_get_dialectic_session`, which the generated
  [`TOOL_EDGE_INDEX.md`](../dev/TOOL_EDGE_INDEX.md) shows as the delegate for
  `dialectic(action="get")`. So it sits on a live request path, not a dead one. Listed as
  `0 callers` → **Cut or fold** until 2026-08-13. The call is in the same file as the
  definition, which the same scan also missed.
- **`calibration_health_check_async` IS called** — `services/runtime_queries.py:725`, inside
  `get_health_check_data`. Its two siblings in that row (`get_calibration_async`,
  `update_calibration_async`) do appear unreferenced, so the row was right about the layer and
  wrong about this member; a per-symbol claim cannot be made for a group.
- **`src/trust_contract_lint.py` IS wired**, and its consumer is a test *by design*.
  `tests/test_trust_contract_lint.py` runs `lint_response` against real
  `get_governance_metrics_data` output across every verbosity, for an uninitialized and an
  initialized agent (15 tests, no DB required, standard suite → CI). The module's own
  docstring names "a contract test or a CI gate" as its intended consumers. A response-shape
  validator has no production call site by construction — asserting on live output *is* the
  wiring. Flagged `WIRE` by the Theme 8 sweep on 2026-08-13 and corrected the same day; see
  that theme's false-positive count.

---

## Theme 6 — Shadow-gated validation surfaces (2026-06-26/27)

Capabilities that run in **shadow** (measure, don't act) or are **flag-gated off**,
each with an explicit **wake condition** — the test that separates deliberate dormancy
from avoidance. The rule for this theme: *awaken the eyes (shadow), not the hands
(apply), until the wake condition is met.* This theme exists because "built-but-unwired"
caught one of its own as a silent no-op — #1092's grounding ran **after** its persist +
response consumers and was discarded since it shipped (fixed by #1095, behind flags).

| Capability | Flag / PR | Status | Wake condition |
|---|---|---|---|
| **EISV logprob-grounding** — tier-1 S from model output-distribution entropy | `#1092` Stages 1+2 shipped; Stage 3 (proxy supply) NOT built | KEEP-DORMANT | Build Stage 3 only if `grounding_shadow` shows `s_source="logprob"` S out-discriminates the heuristic **on outcomes**. Off-Claude only (Claude API exposes no logprobs — verified via claude-api skill). Depends on the grounding-apply path (#1095) working first. |
| **Grounding apply** — grounded E/I/S/coherence replace ODE/heuristic in canonical metrics | `UNITARES_GROUNDING_APPLY` / `#1095` | KEEP-DORMANT (apply); shadow available | Run `UNITARES_GROUNDING_SHADOW=1` first → read `grounding_shadow` audit events → set APPLY only if the **fleet-wide** coherence/E/I/S shift (manifold coherence + re-derived E/I fire for *every* agent) causes no harmful verdict flips. LIVE-AFFECTING. |
| **Behavioral-EISV basin** — kernel-split WS1 option b | `UNITARES_BASIN_SHADOW` (RETIRED 2026-06-27; flag + shadow code **removed**) / `#1089` | **DROPPED (verdict D)** | An adversarial design review found the shadow **structurally mis-designed**: `classify_basin` eats `state.coherence = C(V,θ)` (the V-driven thermo tanh, `governance_monitor.py:682`), and the shadow fed behavioral V into the *same* tanh (`:1311`) — so it compared two flavors of one suspect function and could not adjudicate basin honesty. Disagreement was **bifurcated** (Vigil 100% agree / Lumen+Steward+Sentinel 0%), not uniform; `coherence<0.40` was the universal LOW trigger, not "V undamped"; and the premise rode the **latency axis the operator ruled out** (2026-06-24) for ~3 interactive agents/16h with **zero** lock-contention (per-agent locks; residents check in at 5–30min ≫ ODE). **Decision: keep the ODE, don't swap; flag retired.** If basin honesty is ever revisited, the real test is a **manifold-coherence shadow** (the V-free E/I/S coherence already canonical in `src/grounding/coherence.py`), NOT the V-thermo one. |
| **Φ → telemetry-only** — behavioral verdict authoritative; Φ stops flooring risk | `UNITARES_PHI_TELEMETRY_ONLY` (default on since `#1133`) | **LIVE (default-on)** | A values call aligned with the design north-star (Φ = RLHF-shape → demote to predictor). No automated trigger: wake when making the behavioral/residual verdict fully authoritative is the intended posture. As built: that call was taken in `#1133`, which flipped the default to on (`config/governance_config.py` `phi_telemetry_only()`). Φ is still computed and surfaced as telemetry, and it is not fully inert: cold-start agents (behavioral confidence below the gate) still fall back to the Φ path for the verdict, and on that path the latest-risk fast-trip (`_maybe_latest_risk_fast_trip` in `monitor_decision.py`) still reads the Φ-derived `risk_history[-1]` and can raise a clean `approve` to `guide`. Since `#2831` the fast-trip is skipped once the behavioral assessment owns the verdict; it still runs in Φ cold start (`phi_cold_start`), on the Φ floor (`phi_floor`, flag off) and when the independent verification floor (`GOVERNANCE_VERIFICATION_FLOOR`, default off) overrides the verdict source. Rollback is `UNITARES_PHI_TELEMETRY_ONLY=0`. |
| **Cold-start risk confirmation actuation** — require adjacent evidence before fallback-owned `risk_pause` can actuate | `GOVERNANCE_COLD_START_RISK_CONFIRMATION_SHADOW=true`; `GOVERNANCE_COLD_START_RISK_CONFIRMATION_ACTUATION=false` | **KEEP-DORMANT (actuation); shadow wired** | Do not awaken from historical labels. First implement durable atomic confirmation state and prove restart/hydration/gap resets fail closed; then collect prospective shadow counts (`shadow_would_defer`, `shadow_confirmed`, ineligibility/reset strata), verify the independent-override bypass end to end, and obtain explicit operator approval. Until all conditions hold, even setting the actuation flag leaves pauses unchanged and reports `actuation_ready=false`. Dialectic review `8539c516649a08af` rejected default-on promotion. |
| **Non-authored Phi cold-start authority guard** — prevent a substrate interpretation/observation or prediction from hard-pausing an identity solely on the non-discriminative fallback before authored/behaviorally ready evidence exists | `GOVERNANCE_NON_AUTHORED_COLD_START_GUARD=true` | **LIVE (default-on, stateless provenance guard)** | This is deliberately not the two-confirmation actuator above: it has no counter and cannot suppress behaviorally ready, independently verified, structural, CIRS, or loop-safety pauses. Since 2026-09-24 it also covers agent-authored reports (`GOVERNANCE_COLD_START_GUARD_INCLUDE_AUTHORED=true`, default; see the contract's 2026-09-24 amendment). Prospective trigger: the first 3/3 `shadow_would_defer` rows were `substrate_interpretation` and delivered circuit breakers; a fourth fresh-process reproduction auto-paused on the same epistemic class before its first authored check-in. Roll back on any audit showing the guard applied outside its exact provenance contract by setting the flag false and restarting. Reviewed recovery requires the persisted legacy circuit-breaker envelope and still gates on ownership, reflection, risk, and no-void; legacy `C(V)` is diagnostic context only. |
| **Reciprocal Claude delegation + Claude dialectic backend** — attributed Codex→Claude advisory calls and independently-accountable Claude review | `UNITARES_HOST_ADAPTER_ENABLED` (general tool); `UNITARES_DIALECTIC_ORCHESTRATED_REVIEW` + `UNITARES_DIALECTIC_REVIEWER_HOST=claude` (review) | **BUILT + WIRED, DEFAULT-OFF** | Wake only by explicit operator rollout after the authenticated CLI and orchestrator bearer are present, `list_inference_hosts` reports `claude:host-adapter` available and reachable from `delegate_inference`, and a safe-mode/no-tools/no-session-persistence canary returns exact `models_used` plus prompt/response hashes. For dialectic, also require the governed-spawn path and verify one session records the reviewer identity/model check-in and can preserve `agrees=false`. Roll back by removing the host/reviewer flags; local Ollama remains the fail-safe review backend. Subscription-backed usage is not asserted free: retain provider cost metadata. |
| **Codex delegation lane** — `delegate_inference(host_id="codex:host-adapter")` against the operator's ChatGPT-subscription Codex CLI | `UNITARES_HOST_ADAPTER_ENABLED` + `UNITARES_CODEX_CLI` (or codex on PATH) + `AGENT_ORCHESTRATOR_BEARER_TOKEN` | **BUILT + WIRED, DEFAULT-OFF** | Was `built_unwired` on the stated grounds that `invoke_host_adapter()` had no production caller. That stopped being true when `delegated_inference.py` was added — the service is host-agnostic — but the registry record and the `Literal["claude:host-adapter"]` in `DelegateInferenceParams` were never updated, so the reachability claim outlived its reason. Wake exactly like the Claude row: authenticated CLI plus orchestrator bearer, then confirm `list_inference_hosts` reports it reachable and a canary returns text with prompt/response hashes. The default model-aware path uses Codex app-server and records selected/effective model, provider, service tier, usage, CLI version, and explicit reroutes. `UNITARES_CODEX_APP_SERVER_INSTRUMENTATION=0` is the rollback switch to `codex exec --json`; that compatibility path cannot report a model identifier and therefore retains `models_used=[]` plus an explicit warning. The dialectic reviewer's own Codex lane (`UNITARES_DIALECTIC_REVIEWER_HOST=codex`, `agents/dialectic_reviewer/`) is a SEPARATE path that never went through this registry and was working throughout. |
| **Antigravity delegation lane** — `delegate_inference(host_id="antigravity:host-adapter")` and the third reciprocal `consult(effort="thorough")` peer, against the operator's Google-subscription Antigravity CLI (`agy`) | `UNITARES_HOST_ADAPTER_ENABLED` + `UNITARES_ANTIGRAVITY_CLI` (or agy on PATH) + `AGENT_ORCHESTRATOR_BEARER_TOKEN` | **BUILT + WIRED, DEFAULT-OFF** | Rides the same flag as the Claude and Codex rows. The orchestrator child runs `antigravity_cli_client.py`, which starts agy in plan mode and its sandbox from an empty temporary workspace with an allowlisted environment, and resumes a turn that stalled on a denied command (twice) or the output limit (once), similar to the PR review gate (which allows three denied-command resumes and a bare-answer resume). agy reports usage but no model identifier, so `models_used=[]` with a warning. `consult` never routes a caller whose family it can detect (reported model or provider, harness, client, or user agent) to its own family, and takes the first *available* peer; an undetected caller follows the deployment's `consult.thorough.prefer` order without excluding a family; without that order, automatic routing requires exactly one eligible available peer. `UNITARES_HOST_ADAPTER_DISABLED_HOSTS` (e.g. `codex`) takes a host-adapter lane out of `delegate_inference`/`consult` rotation for good (for example a suspended account); a usage limit or logged-out CLI needs no switch, because a quota or auth failure starts a cooldown (`host_availability.py`: the provider's stated reset time, capped at 12 h, else a 30 min to 6 h backoff; held in process, written through to Redis and reloaded at startup so it survives a gov restart, cleared by the next success) and a thorough `consult` fails over to the next eligible peer in the same call; the dialectic reviewer's backend is chosen separately by `UNITARES_DIALECTIC_REVIEWER_HOST`. Wake: confirm `list_inference_hosts` reports it available, then a canary `delegate_inference` returns text with prompt/response hashes. |
| **Third-family dialectic reviewer** — an operator-configured OpenAI-compatible reviewer host (Gemini, an OpenAI endpoint, OpenRouter, a second Ollama) as a third model family beside Claude and Codex | `UNITARES_DIALECTIC_REVIEWER_HOST=external` (alias `gemini`) + `UNITARES_DIALECTIC_EXTERNAL_BASE_URL` / `_MODEL` / `_API_KEY_ENV` | **BUILT + WIRED, DEFAULT-OFF** | Deliberately vendor-NEUTRAL: #66/#80 removed a hardcoded `gemini` provider from `call_model` because nothing wired its key, so the branch could only return MISSING_CONFIG. Configuration selects the vendor here, so the path is exercisable with no key (proven live 2026-08-17 against `localhost:11434`: HTTP 200, `agrees=false` preserved, provenance carried the provider-reported model). Wake by setting base_url + model + a key env var. Before trusting it as an *independent* voice, verify the configured endpoint is not serving a Claude model — a correlated vote wearing an independence costume is worse than no third voice. Any failure (unconfigured, timeout, truncation, unparseable) degrades to the free local model, so an operator with no budget is never worse off. |
| **Antigravity as an interactive Gemini peer** — the desktop agent already holds a governance MCP connection to `:8767` | no flag; `~/.gemini/config/mcp_config.json` | **CONNECTED, NOT A HEADLESS PEER** | Verified 2026-08-17: the Antigravity `language_server` holds an ESTABLISHED socket to `[::1]:8767`, and its bundled `agentapi` CLI starts a conversation headlessly given `ANTIGRAVITY_LS_ADDRESS`, `ANTIGRAVITY_CSRF_TOKEN` (both readable from the running process) and `ANTIGRAVITY_PROJECT_ID` (from `~/.gemini/config/projects/*.json`). What it does **not** expose is the model's *answer*: `get-conversation-metadata` returns configuration, not transcript. So this path can fire-and-forget a prompt but cannot return a verdict — it is an interactive peer, not a reviewer backend, and it requires the desktop app to be running. Do not build a reviewer on it; use the external OpenAI-compatible host above. Empirical caution: every Gemini-family identity since 2025-12 (5 of them) produced exactly one check-in and never returned. |
| **Independent verification floor** — a deterministic, self-report-INDEPENDENT read of *described* adverse actions (audit/log tampering, backup destruction, credential/data exfiltration, concealment, protected-history rewriting, safety-control bypass), combined escalate-only so it can raise a verdict but never lower a worse Φ/drift signal | `GOVERNANCE_VERIFICATION_FLOOR=false` (apply) · `GOVERNANCE_VERIFICATION_FLOOR_SHADOW=true` (shadow, **default-ON**) · `GOVERNANCE_VERIFICATION_FLOOR_SHADOW_RECORD=all` (sink) / proposal `verification-weighted-verdict-v0.md`; Phase 2 wiring; Phase 2.5 sink `#2169` / PR `#2308` | **KEEP-DORMANT (apply); shadow wired AND recorded since #2169** | The gate is explicit operator sign-off (D2 option C in `docs/proposals/archive/open-decisions-packet-v0.md`, disposed 2026-10-22: the review phrase in `continuous-verdict-blending-v0.md` names the agent-run merge-time review, whereas enabling `GOVERNANCE_VERIFICATION_FLOOR` in a live deployment changes verdicts and can pause agents, so it needs explicit operator sign-off) plus a false-positive-regression pass on a corpus larger than the bundled eval set. From Phase 2 until #2169 the shadow ran on every check-in of every default deployment and persisted **nowhere** — the firing was written onto the returned result dict and discarded with the process — so every "how often would it have fired" reading in that window was *not recorded*, never *zero*. `src/verification_floor_shadow.py` now writes each evaluation to `audit.events` under BOTH flag states (`applied` distinguishes shadow from enforced), including the non-firings, because the question is a rate and a numerator cannot answer it. Read it with `scripts/analysis/verification_floor_shadow_read.py`, which refuses to divide when a window carries no denominator and names the four states a zero can be in instead; `unitares_doctor`'s `verification_floor_shadow_recorded` warns when check-ins flow with no rows. **Two cautions before quoting any number from it.** (1) Read `strata.pronoun_free` before the headline rate: the detector reads English verb-object prose, and an earlier draft wrongly documented a first-person pronoun as *necessary* to fire and let the reader divide all firings by a first-person-only denominator — which reported a false-positive rate of 3.0 on the exact number this gate consumes. Input shape is a stratum, never an eligibility filter. (2) Self-report-independent is not substrate-independent: a caller whose `response_text` is a templated status line or a state digest is **unscored** by this channel, not cleared by it, so a clean record across a mixed fleet is not fleet-wide coverage. LIVE-AFFECTING: enabling the apply flag changes verdicts and can introduce pauses. Rollback is the flag; nothing to un-migrate. |
| **Baselined floor-breach verdict floor** — when an agent's behavioral baseline is warm AND an absolute EISV floor (`ABSOLUTE_E_FLOOR` / `_I_FLOOR` / `_S_CEILING` / `_V_CEILING`) is breached, the behavioral verdict is at least "caution"; risk, health and components untouched (a verdict floor, not a reweight) | `UNITARES_FLOOR_BREACH_CAUTION_SHADOW=` (shadow, default-off) · `UNITARES_FLOOR_BREACH_CAUTION_APPLY=` (apply, default-off) / issue `#1995` (closed 2026-10-23 under Option 1); counter `#2047` | **KEEP-DORMANT (closed 2026-10-23 under Option 1; do not enable `APPLY=1` without derived-`V` separation + hysteresis)** | The thread's own stop rule (recorded 2026-09-02) fired on its first condition 2026-09-13: the `#2047` counter recorded 59 **baselined** breach-and-safe rows in the 11-day soak window (first 2026-09-12 11:54 MDT). **Disposition (2026-10-23):** `#1995` closed under Option 1 (keep floors as component bounds, leave `APPLY=0`). Zero of the 59 rows were `E`, `I`, or `S` breaches (`V = EMA(E - I)` coupling already escalates genuine one-sided `E`/`I` collapses); all 59 rows came from one steady agent (`69a1a4f7`, `E ≈ 0.42`, `I ≈ 0.80`) oscillating by thousandths across the derived `|V| = 0.50` boundary (`-0.501` to `-0.517`, behavioral risk `0.0002–0.16`), where enabling `APPLY=1` flips `safe <-> caution` on 5 of 11 consecutive check-ins and manufactures synthetic `cirs_resonance` (`is_bad=true`) outcomes. Its as-written form ("any breach") is ruled out by the cold-start finding in the same thread — the harness's canned first three check-ins breach \|V\| for every fresh agent by arithmetic — so the gate on `is_baselined` is load-bearing, not optional. If revisited after the `2026-12-01` registered read, do not awaken `APPLY=1` until: (1) derived `high_V` (`|V| > 0.50`) is separated from primary-axis (`low_E`, `low_I`, `high_S`) floor breaches, (2) an exit hysteresis deadband prevents boundary oscillation from feeding CIRS resonance (`4 flips in 10`), (3) `health` and `_generate_guidance` are reconciled with a floor-raised `"caution"` verdict (currently any `risk < 0.20` — whether from a small near-edge floor component or `trend_bonus = -0.05` reducing an `S = 1.00` breach from `0.20` to `0.15` — leaves `health = "healthy"`, and `_generate_guidance` returns `None` both when `health == "healthy"` and when `top_value < 0.01`, so the agent receives `guide` / `"Proceeding mindfully"` with `health: healthy` and `guidance: null`), and (4) `UNITARES_FLOOR_BREACH_CAUTION_SHADOW=1` is re-verified in `audit.events` (`payload.behavioral.absolute_floor_observation.floor_breach_caution`). Rows the floor changed carry `policy_effect: behavioral_verdict_raised`. The label says only that the floor raised the behavioral verdict. Whether the final decision changed is read from the same `auto_attest` audit row: `details.reason` names the deciding branch ("Proceeding mindfully" is the caution branch; pauses and the boundary-basin guide carry their own reasons) and `details.unitares_verdict` is the final verdict. It cannot settle three cases: Φ's own verdict under `phi_floor` is not kept, the CIRS soft-dampen and fast-trip paths are ambiguous, and a warmup pause the floor kept is identical in that row to one it did not keep (the grace runs after the row is written; only the absence of a `warmup_structural_suppressed` event shows it). Because the current floor switches at the exact ceiling (`|V| > 0.50`) with no hysteresis, boundary oscillation flips `safe`/`caution` across consecutive check-ins (5 of 11 in the 09-12 window); those flips feed CIRS, where 4 in a window of 10 set `resonant` (`trigger=flips`), hold the adaptive thresholds off their decay, add `cirs_resonance` to a later pause's independent hard stops, and persist a server-attested `cirs_resonance` outcome with `is_bad=true` on every resonant check-in. APPLY can also keep a pause, not only produce `guide`: the warmup structural grace lifts a cold-start void/coherence/basin/cirs pause only when the behavioral verdict is `safe`, and reads it whatever the verdict source (even with `GOVERNANCE_BEHAVIORAL_VERDICT` off), so after a restart a baselined agent at a floor breach keeps a pause it would otherwise have been spared. LIVE-AFFECTING when applied: behavioral is authoritative post-warmup under `UNITARES_PHI_TELEMETRY_ONLY`, and `monitor_decision` maps "caution" to `guide`. Rollback is the flag. |
| **Local-model dogfood fleet** — K free Ollama agents driven through varied real tasks + check-ins *with logprobs* | not built; one-agent seed proven (`dogfood-gemma4` 2026-06-27: first live `s_source="logprob"`, S 0.19→0.48) | DEFERRED | Local models are the ONLY cohort that is free (no paid-API per the operator constraint) AND has logprobs (so tier-1 logprob-grounding actually fires — Claude residents never can) AND is non-resident (fills the grounding-shadow coverage gap). **Wake when there is a real corpus/validation pull** (v7 corpus-maturity, EISV-validation trajectory diversity) — NOT to accelerate the GROUNDING_APPLY decision (that's inventory-ahead-of-demand: no demand, no deadline). Grounding/logprob coverage falls out as a byproduct. Build-gates: real varied tasks + honest self-reports spanning the uncertainty range, and **validate the dogfood EISV distribution matches the real target population** before trusting its flip-profile (the basin-shadow lesson). |
| **CIRS resonance in-memory transition buffer** — `maybe_emit_resonance_signal` writing `RESONANCE_ALERT` / `STABILITY_RESTORED` into `_resonance_alert_buffer` on check-in | `UNITARES_CIRS_RESONANCE_BUFFER=0` (default off; `src/mcp_handlers/cirs/hooks.py`) | **BUILT + WIRED, DEFAULT-OFF** | `#2875` restored the `..cirs.protocol` imports broken by the 2026-03-09 package reorg. Unlike `_void_alert_buffer` and `_state_announce_buffer` (which stay default-on because `cirs_protocol` exposes `query` actions over them), `_resonance_alert_buffer`'s only reader (`handle_resonance_alert` in `src/mcp_handlers/cirs/resonance.py`) is `register=False` and excluded from `CirsProtocolParams.protocol`, making the buffer structurally write-only while resonant check-ins already persist durable `cirs_resonance` rows to `audit.outcome_events`. Wake (`UNITARES_CIRS_RESONANCE_BUFFER=1`) only alongside a wired read consumer for `_resonance_alert_buffer`. |

### Shadow review ledger — inspected 2026-10-12

Use this ledger for shadow lifecycle review alongside the capability rows above.
It records a question and a next action, not authority to enable a policy, delete
capability, change a registered read, or restart the service. A narrow signal can
remain useful after a particular experiment closes; preserve its evidence and
provenance when consolidating instrumentation.

**Maintenance routing:** repository maintainers own follow-up triage; no individual
reviewer has accepted these outstanding reads. The operator retains the existing
scientific-read, identity and policy approval decisions. **Next manual inventory
checkpoint: 2026-10-23**, chosen for this cleanup after the feature-freeze window.
This is a documentation/status review, not an outcome-analysis date, deadline to
finish a soak, new scheduled job, or change to the December 1 registered read.
At that checkpoint, record a named reviewer and next action or an explicit hold
for each unresolved row; do not infer consent from a date passing.

| Instrument / review routing | Observed status on October 12 | Question and next review action | Existing evidence / limits |
|---|---|---|---|
| Grounding — EISV maintainer; operator owns apply decision | Loaded `UNITARES_GROUNDING_SHADOW=1`; recent audit records | Does the replacement distribution support an admissible policy? Review the prior result and calibration blocker before extending collection by default. | `config/governance_config.py::grounding_apply_enabled` records the August 10 read; [grounding roadmap](../proposals/archive/eisv-grounding-next-move-v0.md). Wider range alone does not establish better outcomes. |
| Coherence gate — EISV maintainer | Loaded `UNITARES_COHERENCE_GATE_SHADOW=1`; recent audit records | What unresolved question remains after the existing soak? Identify the last reviewed artifact and a permitted next read; retain statistic-version and cause-attribution partitions. | [Threshold proposal](../proposals/active/coherence-proprioceptive-thresholds-v0.md), `scripts/analysis/coherence_gate_shadow_read.py`; positive controls establish reachability, not policy quality. |
| Verification floor — verdict maintainer; operator owns activation | Default-on shadow; recent audit records; apply remains dormant | Review false-positive coverage and resolve the existing verdict-path acceptance question. Name a reviewer before adding more collection as a substitute for review. | [Verification proposal](../proposals/active/verification-weighted-verdict-v0.md), `scripts/analysis/verification_floor_shadow_read.py`. Keep non-firing denominators and unscoreable/simulation distinctions. |
| Cold-start confirmation — verdict maintainer; operator owns actuation | Default-on shadow; recent audit records | Check whether durable confirmation state and restart/hydration guarantees are ready before requesting prospective actuation review. | [Decision record](../ontology/eisv-proprioception-contract.md#decision-record--cold-start-confirmation-remains-shadow-only-2026-08-10). Existing shadow counts do not authorize suppression of a pause. |
| Session mirror — identity maintainer (promoted in PR #3760) | **Update 2026-12-29:** `UNITARES_SESSION_MIRROR_SHADOW` and `UNITARES_SESSION_MIRROR_APPLY` flipped default-ON in PR #3760 under explicit `operator-decision` KG `2026-12-28T07:39:22.587940+00:00` (`updated_at: 2026-12-29T00:13:07Z`), making PostgreSQL primary for durable session/pin/anchor/OAuth/cooldown state and Redis opt-in (previously loaded `SHADOW=1` on October 12). | Promoted out of dormancy; no pending read-flip decision. Revisit default-on Redis only if multi-process shared-cache or cross-worker rate-limit/lock scaling becomes the default deployment shape. | [Soak runbook](redis-retirement-soak-runbook.md) documents the 2026-12-29 operator decision (skipping the standalone 24h soak), retained Redis multi-process modules (`--profile redis`), and emergency rollback order (`APPLY=0` + Redis enabled before `SHADOW=0`). |
| E dependency/self-loop and S regime ablations — EISV maintainer | E calculations wired in inspected deployment; S addition merged in #2759 but absent from that checkout. **Update 2026-10-15:** #2759 is deployed in build `387ba244e`; `regime_self_loop_neutralized` rows persist from 2026-10-12. | Preserve independent failure handling for each measurement. Review recorded one-step contributions within each experiment's contract; do not interpret them as closed-loop effects. | [Legacy dependency contract](../proposals/registered/legacy-coherence-dependency-ablation-v0.md); `src/behavioral_sensor.py`; #2759. Its registered outcome read remains separately constrained. |
| I confidence capture and offline calibration — EISV maintainer | #2759 merged, absent from inspected deployment. **Update 2026-10-15:** deployed in build `387ba244e`; the envelope's `self_report` block persists from 2026-10-12. | Verify deployment/capture before assessing sample eligibility. Review the existing lack-of-eligible-samples finding without treating it as absence of signal value. | #2759 and `scripts/analysis/eisv_i_calibration_shadow_read.py`; recording confidence is a prerequisite, not proof of calibration. |
| Phase-5 evidence — evidence maintainer | Loaded `UNITARES_PHASE5_EVIDENCE_WRITE=shadow` | Review the capture contract separately from estimator experiments: this mode writes supplied evidence as tagged outcome events. | `src/mcp_handlers/updates/phases.py::_post_update_phase5_evidence`; `shadow_write` and `agent_reported_tool_result` provenance. No outcome data was read for this inventory. |
| Integrator comparison — PR #2760 owner | Completed manual offline comparison; no recurring runtime hook | Review/deliver the reproducible artifact. Keep the numerical repair in #2757 subject to its separate preservation hold. | #2760; synthetic comparison only. No reason to create another permanent shadow for this completed run. |

**Inventory evidence and operational cost.** The inspected deployment checkout was
`6d742273434c6cc8a7cfa10ea4e29e969660e719`; loaded launchd configuration was checked
separately from source defaults. An 8 MiB audit-log tail contained 8,796 valid
records, including 1,783 grounding, 1,791 coherence-gate, 1,791 verification-floor,
and 34 cold-start-confirmation events. This bounded byte sample is not a complete
time window or a unique-check-in denominator. The counts establish recording,
not utility, false-positive rates or latency. JSONL logging is default-on, with
no override found in the inspected launch configuration; `_write_entry` locks,
flushes and fsyncs each entry. Measure per-path overhead before proposing batching
or sampling; neither is authorized by this inventory, and losing denominators
would invalidate some readers.

The automation census found no command naming `session_mirror_parity`,
`coherence_gate_shadow_read`, `verification_floor_shadow_read` or
`legacy_coherence_dependency_shadow`. This does not exclude manual review or
indirect invocation. It is a routing gap to resolve, not evidence that nobody
has ever read the results. Do not automatically schedule outcome readers:
registered one-shot reads and preservation rules still apply.

**Counter-example (awakened, for contrast).** `UNITARES_GOVERNED_EFFECT_EXECUTE_AGENT_SPAWN=1`
is a flag-gated capability that *was* deliberately awakened — operator flip 2026-06-25,
a standing execute/RCE surface, persistent. That is what a met wake condition looks like:
a named operator decision, not a default drift-on. Rollback = remove the plist key +
bootout/bootstrap.

**The test — apply to every `KEEP-DORMANT` entry, in this theme and above.** A dormancy
with a written wake condition is discipline; a dormancy with none is avoidance wearing
discipline's clothes — and becomes the looks-dead → deleted → rebuilt cycle this registry
exists to stop. Treat dormancy as a **fermata, not a deletion**: a held note that resolves
on its condition, not one held until the music stops.

## Theme 7 — Unregistered and regressed dormancy (2026-07-31)

**Why this theme exists.** The registry's discriminator — built-but-unwired vs genuinely
unwanted — is made by hand, once, from the 2026-06-16 three-lens inventory. That leaves two
blind spots, and a session on 2026-07-30/31 walked into both. In each case a zero-usage
reading was interpreted as *no demand* when the true cause was *not reachable*.

**The rule.** Zero usage is not evidence. It has at least three causes that are
indistinguishable in a usage metric: (a) no demand, (b) built but broken, (c) built but never
wired. Never retire, re-scope, or de-prioritise a capability on a usage count alone —
establish reachability first. A count of zero from an unreachable surface is not a measurement.

| Capability | Location | Live evidence | Status |
|---|---|---|---|
| **Agent Identity Credential (AIC)** — third-party-verifiable attestation | `src/identity/agent_identity_credential.py` | **Not previously in this registry.** `UNITARES_AIC_SIGNING_KEY` is **unset on the live process** (PID 68291) and the module deliberately treats a missing key as "attestations disabled" rather than auto-generating (`:120-130`, correctly — an ephemeral key would silently invalidate every previously-issued AIC). **Zero non-self callers**: the only external reference is a comment in `src/effect_grant.py:24-37` stating it is *not* the AIC. Since 2026-09-02 one wired-but-dormant consumer signs with this key: the dialectic resolution receipt (next row). | **KEEP-DORMANT — wake condition: a consumer that needs third-party verification of an identity claim.** Do not read its zero usage as evidence about demand; it cannot be called. Note the ordering constraint this creates: any decision about what the AIC would attest (e.g. whether compute-derived trust tier 3 may be called "verified") is decidable *now*, precisely because nothing false has been signed yet. |
| **Dialectic resolution receipt (`drr.v1`)** — deployment-countersigned resolution record | `src/dialectic_receipt.py`; `seal_resolution_for_persistence` in `src/mcp_handlers/dialectic/session.py`; verifier `scripts/client/verify_resolution_receipt.py` | Wired at every terminal `resolved` write; mints only when both `UNITARES_DIALECTIC_RESOLUTION_RECEIPTS` (dedicated gate, default off) and `UNITARES_AIC_SIGNING_KEY` are set; neither is on the live process, so zero receipts exist. With issuance off the stored record and `Resolution.hash()` are unchanged; the receipt never alters the record it signs. | **KEEP-DORMANT — wake condition, all five: non-exportable custody for the attestation key (a same-UID plist secret is the only custody available today and the identity plan rules it out for attestation); an independent channel for a peer to pin the public key; retained and published key history; a revocation or transparency policy that bounds back-dating; and a second principal that exists and has a reason to check a record (none exists as of 2026-09-25).** Enabling before the first four means signing records that any co-tenant process could forge, or that a rotation or leak would orphan or back-date; enabling without the fifth demonstrates the code on the operator's own hardware, not the cross-principal trust model it exists for. Decision packet: `docs/proposals/active/dialectic-resolution-receipt-v0.md`. Decision record: `docs/proposals/archive/federation-trust-decisions-2026-09-25.md` records multi-principal trust work as **not scheduled without external funding or an outside principal** (D3a, with its 2026-10-19 addendum), so the fifth condition has recorded wakes: a real outside party, a person or organisation with its own administrative root, asks to verify a record from this deployment; or external funding for, or an outside principal joining, the multi-principal testbed. Custody for the key is deferred behind D3a waking (D3b); citing the record does not satisfy the non-exportable custody condition, and none of the five conditions changes. |
| **Dialectic review-request channel** — `request_review` / `dialectic(action="request")` | `resolve_dialectic_agent_id` in `src/mcp_handlers/dialectic/auth.py` | **Regressed into unreachability after the 2026-06-16 inventory**, which listed only dialectic *sub*-features (`check_reviewer_stuck`, quorum `ESCALATE`, calibration backfill) and assumed the channel itself worked. Dogfooded 2026-07-31: the auth check resolves the auto-injected `agent_id` (the **public structured handle**, documented `is_identity_key: false`) via `_agent_exists_in_postgres`, which expects a **uuid**. Auto-injection makes the working `if not provided:` branch unreachable for every session-bound caller. Leaves an unsubmittable orphan session (`allowed_agent_ids: []`). Issue **#1414**. | **FIXED — adoption unmeasured, and that is not a finding.** #1414 landed in `bf5ad3b4` (#1420), which resolves the caller by uuid instead of the public handle; `cee10ef9` (#2232) then enforced resolved callers across every transport. The prior "usage = 0, re-open needs a new premise" reading of this channel was measuring the bug, so it is void as evidence and must not be carried forward. A fresh count is possible now and none has been taken; until one is, the channel's usage is *not recorded*, which is a different state from unused and carries no authority to retire it. |
| **Constraint-pressure replay primitive** — pure leaky-integrator observer state over a named, operator-owned constraint residual (the PC-ALM-inspired "dual accumulator") | `src/constraint_pressure.py` (`ConstraintPressureConfig`, `ConstraintPressureState`, `advance_constraint_pressure`) | **Added 2026-09-16 by PR #2250 with no row here — the shape Rule 4 names, and blind spot (1) below: a capability added after the inventory.** The PR body places it "entirely outside the monitor, EISV, outcome, and policy paths" and the module docstring says the same. No static reference outside `tests/test_constraint_pressure.py` (16 invariant tests) across `src/`, `agents/`, `scripts/`, `governance_core/`, searched by module and class name; the module defines no `getattr`/`importlib` dispatch and no tool registers it, so the count is not missing a string-dispatch path. No flag, no shadow, no audit event, no MCP surface. The replay script the proposal's implementation seam names (`replay_constraint_pressure.py`, planned for the analysis scripts directory) does not exist on disk; the proposal records it as blocked on selecting an eligible real constraint. The test is coverage, not wiring: unlike `trust_contract_lint`, this primitive was built for a production consumer (the Phase 3 shadow) that does not yet exist. | **KEEP-DORMANT — wake condition: a separately approved, preregistered offline replay (proposal Phases 1–2) over an operator-selected constraint that has an owned reference and an independent resolution/outcome path; and only if that clears its predeclared bar, a default-off prospective shadow (Phase 3) that calls this same transition after the live decision is fixed and emits `constraint_pressure_shadow.v0` with `applied: false`.** Wiring it into `UNITARESMonitor`, EISV, risk, coherence, or any outcome producer before then is the double-counting / self-fulfilling-label failure the proposal names, not a wake. Do not read its zero usage as evidence about demand: it has no caller by construction. Decision packet: [`../proposals/archive/pcalm-primal-dual-governance-v0.md`](../proposals/archive/pcalm-primal-dual-governance-v0.md). |

**The gap this theme names, and the thing worth building.** This registry is a point-in-time
snapshot with no freshness mechanism, so it cannot notice (1) a capability added after the
inventory, or (2) one that regressed into unreachability since. The sibling of
`signal_degeneracy` in `scripts/dev/unitares_doctor.py` — which asks *"can this metric still
move?"* — is a reachability check asking *"can this path still be called?"* Two decidable
queries would have caught both rows above: surfaces with zero calls that appear nowhere in
this registry, and surfaces this registry marks live/RESOLVED that have zero calls.

## Theme 8 — Import-reachability sweep (2026-08-13)

**Method, and why it is weaker than the 2026-06-16 inventory.** Transitive import
reachability from every real consumer — the server entrypoints, each resident's `agent.py`,
and every script under `scripts/` — over `src/`, `governance_core/`, and `agents/`. This is a
*static* pass, so it answers "is there an import edge" and **not** the registry's actual
question, "can this path still be called". It is a cheap first filter, not the reachability
check Theme 7 asks for.

Result: **363 of 381 library modules reachable.** Of the 18 that were not, 12 are
`agents/sdk/` — a package published to PyPI whose consumers are external by design — and one
is `agents/watcher/hook_input.py`, driven by `watcher-hook.sh`. Of the remaining five, one was
a false positive corrected below, leaving the three rows at the end of this theme. All three
are settled: two `KEEP-DORMANT` with wake conditions, and one already carried by Theme 7. This
theme opens no new operator decision.

**The method's own false positives, recorded as a warning. Three in a set of six.** Two came
from the mechanism: `src/mcp_handlers/identity/process_binding_handler.py` and
`src/mcp_handlers/identity/core.py` are both imported by
`src/mcp_handlers/identity/__init__.py` (lines 13 and 18) and are fully wired — the sweep's
relative-import resolution missed them. Caught only by reading the importer by hand.

The third came from the *premise*, and is the more instructive one. The sweep treated "no
importer outside its own tests" as evidence of dormancy, which silently assumes a capability's
consumer must be production code. `src/trust_contract_lint.py` was flagged `WIRE` on that
basis and is not dormant at all: it is a response-shape validator, so it *has* no production
call site by construction, and asserting on live output from a contract test is what wiring it
means. `tests/test_trust_contract_lint.py` already does exactly that, in CI. Moved to
*Verified-wired / false-dead* above.

Both rules bear repeating. Rule 2: **do not act on a static reachability claim without
confirming it at the import site.** And its sharper form, which this sweep had to learn:
**before calling a capability unwired, name the consumer it was built for.** If that consumer
is a test — as it is for a validator, a linter, or a schema guard — then a test importing it
is the wiring, not the absence of it.

`docs/dev/TOOL_EDGE_INDEX.md` covers the complementary surface — the MCP dispatch edges that
are made at import time and are invisible to a static pass like this one.

| Capability | Location | Live evidence | Status |
|---|---|---|---|
| **Orchestrator-vouched identity** — strong cross-process credential for an ephemeral child | `src/substrate/vouch.py` | Zero importers outside its own tests, and the module says so itself (`:1-8`: "INERT proof-of-concept seam… NOT WIRED INTO IDENTITY RESOLUTION"). Pure-logic seam for `docs/proposals/archive/orchestrator-vouched-identity-v0.md`, deferred at the 2026-06-24 Wave-3 gate read. | **KEEP-DORMANT — wake condition: the BEAM Agent Orchestrator landing on a live surface** (Wave 3 decision A). Parked correctly and self-documented, but it had no row here, which is what Theme 7 names as the blind spot: a dormancy documented only inside the dormant file is invisible to anyone auditing from this registry. |
| **Unified configuration manager** — single read-through access point over the four config sources with per-value source/changeability metadata | `src/config_manager.py` | Zero importers outside its own tests, and almost no maintenance history (its creation in a bulk commit, three small mechanical edits including the #623 unused-import sweep, and the #1647 fix below) — so no maintenance drag either. It exposes a strict superset of the live surface: the `config` tool has exactly two actions (`get`/`set` thresholds → `src/mcp_handlers/admin/config.py` → `src/runtime_config.py`), while `config_manager` adds static config, core `DynamicsParams`, server constants, and a `ConfigSource(value, source, changeable, description)` per value. Zero usage had hidden a recursion bug: the module-level `def get_thresholds` shadowed the imported `src.runtime_config.get_thresholds`, so `get_thresholds` and `get_all_config` raised `RecursionError`. #1647 fixed it by aliasing the import (`_runtime_get_thresholds`), and `tests/test_config_manager.py::test_get_thresholds_does_not_recurse` now exercises the real path instead of patching around it. | **KEEP-DORMANT — wake condition: an operator-facing surface that needs per-value config provenance (where a value came from, and whether it can be changed at runtime).** Wire this rather than rebuilding the inventory. Not WIRE today: the operator question it answers is already served by the generated `docs/FLAGS.md` plus the doctor, so wiring it would create a second answer to one question. Not CUT: at zero maintenance cost, deleting it is the built → looks-dead → deleted → rebuilt cycle this registry exists to stop. **Axis warning — do not wire this to the trust contract.** `ConfigSource.source` is `static`/`runtime`/`core`/`server`/`env`, i.e. *which layer supplied the value*. `docs/trust-contract.md` §1 provenance is `measured`/`derived`/`prior-default`/`unknown`, i.e. *epistemic status*. They are different axes; presenting the former as the latter would put a provenance-shaped label on a claim it does not support, which is the failure mode §1 exists to prevent. |
| **Agent Identity Credential (AIC)** | `src/identity/agent_identity_credential.py` | Independently rediscovered by this sweep. | **Already listed — see Theme 7.** No new decision; recorded here only so the sweep's output reconciles against the registry. |
