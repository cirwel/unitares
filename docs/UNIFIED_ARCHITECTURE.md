# Unitares Architecture

**How the record is built: who did the work, what supports it, who challenged it, what happened, and what a successor can recover.**

Status: canonical prose summary. If this file and runtime code disagree, trust [dev/CANONICAL_SOURCES.md](dev/CANONICAL_SOURCES.md) and the referenced runtime files.

## Summary

**UNITARES is a self-hosted, single-operator federation kernel for agent
identity, claims and evidence, review, outcomes, and reconstruction.**
Independent runtimes share one operator-controlled server and authority domain,
keep their own models, tools, and execution loops, and do not replicate state
across independent servers.

The [product definition](PRODUCT_DEFINITION.md) owns that framing and the five
questions the record answers:

| Question | Layer |
|---|---|
| Who said it? | [Identity and lineage](#identity-and-lineage) |
| What supports it? | [Findings and the knowledge graph](#knowledge-graph) |
| Who challenged it? | [Review: dialectic and recovery](#review-dialectic-and-recovery) |
| What happened? | [Outcomes](#outcomes) |
| What can a successor recover? | Cross-layer reads ([reconstruction](CAPABILITIES_AND_DEPLOYMENT.md#start-with-the-core-workflow)) |

EISV is one instrument inside the kernel, not its definition. By default, each
successful fresh check-in runs EISV synchronously and returns a behavioral
state estimate with an inferred policy recommendation. Operators can disable
check-in scoring at runtime via `UNITARES_CHECKIN_ASSESSOR=none` (core Compose
profile or `check_in_scores = false` in local installs;
`src/checkin_assessor.py`), separate from pending optional-module extraction.
Recommendations are observational by default; explicit operator configuration
grants lifecycle authority.
[EISV_COMPUTATION.md](EISV_COMPUTATION.md#role-runtime-and-evidence) owns its
role, runtime status, and evidence.

## Layered architecture

Core does not own the agent execution loop; harnesses, custom clients, and
reference residents sit above public interfaces as independent userlands. MCP
is the primary contract; REST, the SDK, adapters, and the dashboard expose the
same Core. **UNITARES Resident** ships separately in userland
(`cirwel/unitares-resident`).

```
┌──────────────────────────────────────────────────────────────────────────────┐
│ USERLANDS       agent harnesses · custom clients · reference residents       │  run agents
├──────────────────────────────────────────────────────────────────────────────┤
│ INTERFACES      MCP /mcp/ · REST /v1 · Dashboard · SDK · governance plugin   │  reach Core
├──────────────────────────────────────────────────────────────────────────────┤
│ CORE: THE RECORD                                                             │
│   IDENTITY & LINEAGE   per-instance UUID · lineage DAG · proof tiers         │  who did what
│                        — anchors every write and verdict                     │
│   FINDINGS & KG        shared, provenance-tagged cross-agent memory          │  what supports it
│   REVIEW (DIALECTIC)   thesis / antithesis / synthesis, recorded positions   │  who challenged it
│   OUTCOMES             typed outcome events with provenance                  │  what happened
│   PROPRIOCEPTION       state estimate → risk → recommendation                │  deployed instrument
│   & POLICY             optional operator-configured actuator                 │  explicit authority
├──────────────────────────────────────────────────────────────────────────────┤
│ COORDINATION    BEAM lease plane · governed effects · agent messaging        │  single-writer
├──────────────────────────────────────────────────────────────────────────────┤
│ STORAGE         one Postgres (relational + optional pgvector) · opt-in Redis │  durable truth
└──────────────────────────────────────────────────────────────────────────────┘
```

### Maturity at a glance

| Layer | Status | One-line status |
|---|---|---|
| Identity & lineage | **Mature** | Load-bearing; strict write gate live; anchors every write and verdict |
| Findings & KG | **Live** | Provenance-tagged Postgres + FTS + SQL edges/concepts + NumPy MiniLM (optional `pgvector`) |
| Review (dialectic) | **Live** | Thesis/antithesis/synthesis with optional orchestrated reviewer (`UNITARES_DIALECTIC_ORCHESTRATED_REVIEW`) |
| Outcomes | **Deployed** | Typed claims recorded with provenance; independence depends on producer |
| Policy & EISV | **Deployed** | Runtime observations + controller history → smoothed indices → assessment and policy |
| Coordination (BEAM) | **Live** | Lease plane, governed effects, and agent messaging on port `8788` |
| Residents · Storage · Interfaces | **Live / Mature** | Operational; `unitares-resident` ships separately (`cirwel/unitares-resident`) |

Evidence for diagnostic or decision claims is tracked in the
[claim ledger](EVIDENCE_AND_LIMITS.md#current-claim-status).

## Userlands and long-lived agents

UNITARES requires no residents or preconfigured fleet; for long-lived agents it
provides capabilities rather than a built-in roster:

- **Persistent identity:** Stable UUID across restarts via the
  substrate-identity pattern (`agents/sdk/`, `_substrate.py`;
  [`ontology/identity.md`](ontology/identity.md#operational-contract)); ephemeral sessions mint a
  fresh UUID per process.
- **Capability tags & sensors:** `persistent`, `embodied`, `ephemeral`,
  `cadence.*`, and declared physical sensor readings govern behavior. Legacy
  label-keyed overlays (check-in intervals, dashboard silence) are empty by
  default; `UNITARES_RESIDENT_PROGRESS_MANIFEST` is the progress probe's opt-in
  label config (empty by default).
- **Optional roster (`UNITARES_RESIDENTS`):** Empty by default. Listing an
  agent assigns a dedicated calibration class and is the **only** sanctioned
  source of privileged `persistent` and `autonomous` tags (exempting it from
  orphan archival and loop detection;
  [`operations/resident-roster.md`](operations/resident-roster.md#non-obvious-consequence-privileged-tags)).
- **Public contract:** Long-lived agents use MCP and
  [`unitares-sdk`](../agents/sdk/); nothing in Core depends on a specific one.

`agents/` provides optional reference clients (janitor, monitor, watcher,
chronicler, triage scribe) outside the server package
([`agents/README.md`](../agents/README.md)) plus the optional orchestrated
dialectic reviewer. The architecture spans ephemeral CLI sessions to embodied
systems ([anima-mcp](https://github.com/cirwel/anima-mcp)); physical and
behavioral EISV readings share axes but are not directly comparable
([sensory class split](ontology/eisv-proprioception-contract.md#sensory-class-split--which-axis-needs-which-validation-regime-2026-08-17)).

## Interfaces and transport surfaces

Clients reach Core over MCP `/mcp/`, REST `/v1/tools/call`, dashboard
`/dashboard`, the SDK, the governance plugin (Claude Code, Codex, Antigravity
hooks), and host adapters ([`integration/MCP_CLIENTS.md`](integration/MCP_CLIENTS.md)).

| Service | Port | Endpoint | Purpose |
|---|---|---|---|
| Governance MCP | `8767` | `/mcp/`, `/v1/tools/call`, `/dashboard`, `/ws/eisv` | Primary agent surface — identity, findings, review, outcomes, check-ins |
| Gateway MCP | `8768` | `/mcp/` | Reduced surface for constrained clients |
| Wave 3A handlers | `8770` | — | BEAM-hosted handlers (`src/wave3a_routing.py`); routing empty until explicit cutover |
| Lease + effect plane | `8788` | `/v1/lease/*`, `/v1/effects`, `/v1/dialectic/*`, `/v1/msg/*` | Elixir/OTP single-writer leases, governed effects, messaging (bearer-auth, fail-closed; [runbook](operations/lease-plane-operator-runbook.md)) |
| Agent orchestrator | `8789` | — | BEAM dialectic reviewer dispatch (`src/mcp_handlers/dialectic/orchestrator_dispatch.py`) |
| Dialectic-live | `8790` | — | Phoenix/LiveView view of dialectic sessions |
| PostgreSQL | `5432` | `postgresql://…/governance` | Single source of truth (PG17 Homebrew, PG18 Docker; `pgcrypto` + `pg_trgm` required, `pgvector` optional, Apache AGE retired) |
| Redis | `6379` | `redis://…/0` | Optional opt-in cache (Compose: `REDIS_URL=redis://redis:6379/0` + `--profile redis`; native: `REDIS_URL` or `REDIS_ENABLED=1`). PostgreSQL holds durable sessions, pins, anchors, OAuth, cooldowns ([cutover runbook](operations/redis-retirement-soak-runbook.md)). |

Port registry: [`operations/DEFINITIVE_PORTS.md`](operations/DEFINITIVE_PORTS.md).
`UNITARES_UDS_SOCKET` enables an optional kernel-attested Unix-socket listener
for residents (`src/uds_listener.py`). Transport-neutral capability names live
in [`INTERFACE_CONTRACT.md`](INTERFACE_CONTRACT.md#what-v1-guarantees).

**Security defaults** assume one trusted operator network: services bind
`127.0.0.1` by default (external exposure is env-var gated); the lease plane
fails closed without `LEASE_PLANE_BEARER_TOKEN`; agent identity uses symmetric
bearer tokens (DPoP shelved;
[`ontology/s1-continuity-token-retirement.md`](ontology/s1-continuity-token-retirement.md));
dashboard sign-in uses WebAuthn passkeys (`src/dashboard_auth.py`), separate
from MCP auth, while HTTP routes accept trusted-network bypass or
`UNITARES_HTTP_API_TOKEN` locally and MCP bearer tokens in strict posture
(`src/http_routes/access.py`).

## Identity and lineage

Every write attributes to a **per-instance UUID** minted via
`onboard(force_new=true)`, distinct from its handle and cosmetic label
(*identity is the UUID; the name is social*). Identities carry a **proof tier**
(`weak` → `strong`; continuation echoes `client_session_id`, while short-lived
`continuity_token` values are reserved for same-live-process rebinds), a
declared **lineage DAG** (`parent_agent_id` / `spawn_reason`, never silently
inherited across process boundaries), and a **strict write gate** (anonymous
reads allowed; writes accountable). Full model:
[`ontology/identity.md`](ontology/identity.md#operational-contract).

- **Modules:** `src/mcp_handlers/identity/`, `src/mcp_handlers/middleware/identity_step.py`, `src/mcp_handlers/schemas/identity.py`, `core.identities`.
- **Invariants:** never auto-`force_new`; no lookup-by-label; first MCP call is sole identity source; co-location is not lineage.
- **Maturity: Mature.** Enforced in production; anchors `knowledge.discoveries` and every verdict.

## Knowledge Graph

**PostgreSQL is the sole canonical knowledge graph backend** (Apache AGE is
retired; `UNITARES_KNOWLEDGE_BACKEND=age` is a deprecated alias for `postgres`;
factory: [`src/knowledge_graph.py`](../src/knowledge_graph.py)). Discoveries
are shared across sessions and provenance-tagged (`measured` / `derived` /
`prior`); write discipline is search before writing and supersede over
duplicate.

- **Relational store:** `knowledge.discoveries`, `knowledge.discovery_tags`,
  `knowledge.discovery_edges` (`related`, `responds_to`, `supersedes`), and
  `knowledge.concepts` + FTS; canonical lineage uses a recursive CTE over
  `core.identities`.
- **Semantic search:** pure-NumPy local MiniLM (`UNITARES_EMBEDDING_RUNTIME=numpy`,
  [`KnowledgeGraphLocalSearch`](../src/storage/knowledge_graph_local_search.py))
  populates `core.discovery_embeddings` (`real[]` or `vector(384)`) with no
  PyTorch or `pgvector` requirement. Optional `pgvector` HNSW
  (`docker-compose.full.yml`, `UNITARES_EMBEDDING_MODEL=bge-m3`,
  `core.discovery_embeddings_bge_m3` `vector(1024)`) adds RRF hybrid search
  (`UNITARES_ENABLE_HYBRID`), self-reporting low confidence on semantic-only
  matches.
- **AGE volume cutover:** On Compose, `scripts/unitares update` backs up,
  backfills edges (`086`/`089`), and fails closed before swapping to PG18 until
  the operator verifies the backup and drops `age`
  ([procedure](../db/postgres/README.md#upgrading-an-existing-apache-age-volume-two-step-compose-cutover)).

- **Modules & semantics:** `src/knowledge_graph.py`, `src/storage/knowledge_graph_postgres.py`, `src/storage/knowledge_graph_local_search.py`, `src/mcp_handlers/knowledge/`; [`dev/KNOWLEDGE_GRAPH_SEMANTICS.md`](dev/KNOWLEDGE_GRAPH_SEMANTICS.md).
- **Maturity: Live.** Retrieval eval drives the live serving path
  ([#1050](https://github.com/cirwel/unitares/issues/1050)), but committed
  baselines predate that fix and the corpus remains small and skewed.

## Review: dialectic and recovery

Contested verdicts or claims enter **dialectic review** (`request_review`): a
thesis / antithesis / synthesis record with typed messages, objections,
conditions, and resolution tracking. Three reviewer paths exist:

- **Orchestrated reviewer** (`agents/dialectic_reviewer/`; separate identity;
  local, Codex, Claude, or external backends) — first choice when
  `UNITARES_DIALECTIC_ORCHESTRATED_REVIEW` is on (default off in code; live in
  the reference deployment, dispute → fail-closed;
  [`proposals/active/orchestrated-dialectic-reviewer-v0.md`](proposals/active/orchestrated-dialectic-reviewer-v0.md)).
- **In-process synthetic reviewer** — default/fallback; binding on undisputed
  RESUME synthesis, but non-independent (runs in-process under a synthetic ID).
- **Peer agent** — another agent takes antithesis.

**Recovering from an applied pause.** Under explicit `enforce` posture, an
applied pause refuses check-ins and new shared-memory entries (dialectic calls
remain allowed) and freezes the agent's risk until resolved via:

1. **Self-recovery** — `self_recovery(action="check")`: `quick` if risk ≤ 0.40
   with no active void; `review` with reflection if risk < 0.65 (only when the
   pausing reading already meets those gates; legacy `C(V)` is diagnostic only).
2. **Dialectic review** (`request_review`), operator resume
   (`operator_resume_agent`), or auto-expiry
   (`src/mcp_handlers/support/pause_ttl.py`).

Protocol: [dev/CIRCUIT_BREAKER_DIALECTIC.md](dev/CIRCUIT_BREAKER_DIALECTIC.md).
**Modules:** `src/dialectic_db.py`, `src/mcp_handlers/dialectic/`.
**Maturity: In-flight** — independent dispatch is live; reviewer quality and
dispatch strategy remain active work.

## Outcomes

`record_result` (canonical `outcome_event`) records confidence and typed
outcomes (test results, exit codes, review labels) with an evidence grade and
optional `prediction_id`. An outcome is a claim with provenance, not
independent proof: CI-, tool-, or operator-authored records are stronger
anchors than outcomes from the monitored process
([threat model](SCOPE_AND_THREAT_MODEL.md)). EISV/calibration ingestion is
owned by [EISV_COMPUTATION.md](EISV_COMPUTATION.md#step-1--observations-srcbehavioral_sensorpy).

- **Modules:** `src/mcp_handlers/observability/outcome_events.py`, `src/grounding/outcome_anchors.py`, `src/auto_ground_truth.py`, `src/calibration.py`, `audit.outcome_events`.

Reconstruction reads across findings, dialectic records, history export
(`src/mcp_handlers/introspection/export.py`), and operator-gated outcomes
([capabilities and deployment](CAPABILITIES_AND_DEPLOYMENT.md#start-with-the-core-workflow)).

## The check-in and policy action

Agents call `process_agent_update` (advertised as `sync_state`) with
`response_text` (stored as a bounded excerpt via `src/report_excerpt.py`, not
full text; durable claims go in findings) and optional reflective `complexity`
and `confidence` (`[0, 1]`). Reflective inputs are cross-checked by the
dual-log layer (`src/dual_log/`) against server-derived operational signals,
tool usage, continuity, and exogenous evidence.

When scoring is enabled, `src/monitor_decision.py` computes a raw `proceed` or
`pause` recommendation, and the authenticated boundary applies the operator's
actuation posture:

| Posture / result | Meaning | Agent action |
|---|---|---|
| `observe` + recommended `proceed` | No policy edge triggered | Continue (not a safety certification) |
| `observe` + recommended `pause` | `policy_evaluation.action=pause`, effective `decision.action=proceed` (`sub_action=guide`), `enforcement.applied=false` | Inspect if useful; no recovery required |
| `enforce` + recommended `pause` | Circuit breaker applied; check-ins and new shared-memory writes refused | Stop, read reason, run `self_recovery(action="check")` |

The emitted `action` field is `proceed` or `pause`; `guide` and `reject` are
`sub_action` values (`reject` is also accepted as a legacy input alias).
Replies include `margin`, raw `policy_evaluation`, and `enforcement.*`
(`posture`, `recommended_action`, `effective_action`, `applied`). Auth,
archive state, and existing durable pauses apply in both postures; bounded loop
cooldowns refuse check-ins only under `enforce` (advice under `observe`). Full
stop-path table: [`STOP_PATHS.md`](STOP_PATHS.md).

**Ownership & maturity (Deployed).** [Manual §5.3](manual/05-reading-the-signals.md#53-the-policy-action)
owns agent handling of each `action` and `sub_action`.
[EISV_COMPUTATION.md](EISV_COMPUTATION.md) owns state/risk math, warmup, ODE
coupling, threshold oscillation, and evidence caveats (frozen ablation read is
`NON_DETECTION`; no prevention demonstrated; heuristic blend ≠ Paper v6 target;
see [claim ledger](EVIDENCE_AND_LIMITS.md#current-claim-status)).

**Assessment failure is fail-open.** If the assessment pipeline errors
(DB/Redis outage or internal bug — distinct from the BEAM proxy failing open to
Python), check-in returns an error with **no `verdict` or `action`** rather
than synthesizing a `pause`, preventing transient infrastructure or scheduler
latency from mass-pausing the fleet (`src/mcp_handlers/core.py`). Normal
`enforce`-posture pause gates are unaffected.

## Coordination: the lease plane and cross-model consultation

The Elixir/OTP BEAM kernel on port `8788` (bearer-gated, fail-closed) handles
single-writer coordination on shared surfaces (Plexus), governed effects, and
agent messaging:

- **Plugin edit leases (`lease_plane.surface_leases`):** Short-lived per-file
  edit leases (`src/lease_plane/file_claims.py`) that block conflicting edits
  across cooperating sessions.
- **Advisory file claims (`file_claim`):** Declarative Postgres claims
  (`core.file_claims`, `src/mcp_handlers/support/file_claim.py`,
  `src/agent_file_claims.py`); signals intent without blocking edits.
- **Cross-model consultation (`consult`):** Routes plans or diffs to 1–3 other
  models (local default; configured Claude/Codex/Antigravity hosts with
  `privacy="cloud_allowed"`), logged as advice separate from dialectic review
  ([guide](guides/CONSULT.md), `src/mcp_handlers/support/consultation.py`).
- **Modules & maturity:** `lease_plane.*`, `dispatch_beam`;
  [runbook](operations/lease-plane-operator-runbook.md). **Partial** — Wave 3a
  read-only cutovers live; full Wave 3 dispatch is open
  ([`proposals/active/beam-wave-3-handler-dispatch.md`](proposals/active/beam-wave-3-handler-dispatch.md)).

## Database Architecture

```
+-------------------------------------------------------------------+
| PostgreSQL (port 5432) — single source of truth (no SQLite / AGE) |
|   core.*          identities, agents, agent_state, sessions,      |
|                   session_bindings, onboard_pins,                 |
|                   identity_anchors, oauth_state,                  |
|                   provider_cooldowns, calibration,                |
|                   dialectic_sessions, dialectic_messages,         |
|                   discovery_embeddings* (real[] or pgvector)      |
|   audit.*         events, tool_usage, outcome_events              |
|   knowledge.*     discoveries, edges, tags, concepts + FTS        |
|   metrics.series  metrics time series                             |
|   lease_plane.*, effects.*, coordination.*, orchestration.*       |
+-------------------------------------------------------------------+
| Redis (port 6379, opt-in) — optional acceleration cache           |
|   (off by default) · audit_log.jsonl (raw)                        |
+-------------------------------------------------------------------+
```

PostgreSQL (`pgcrypto` + `pg_trgm`, optional `pgvector`, AGE retired) is the
durable source of truth for identities, sessions, pins, anchors, OAuth, and
cooldowns; Redis is an optional opt-in cache (`--profile redis` / `REDIS_URL`).
See [`operations/database_architecture.md`](operations/database_architecture.md),
[`operations/redis-retirement-soak-runbook.md`](operations/redis-retirement-soak-runbook.md)
(upgrade/cutover), and
[`manual/06-operating.md`](manual/06-operating.md#61-database-ownership).

### asyncpg, Redis and the anyio scheduler

MCP handlers run in anyio while asyncpg and Redis run on asyncio.

- **Current posture (`ExecutorPool`, `src/db/executor_pool.py`):** `get_db()`
  returns an `ExecutorPool`-wrapped backend running asyncpg on a dedicated
  event-loop thread, so handlers await `async with db.acquire() as conn:`
  directly. Async Redis clients are **not** wrapped; guard every Redis await
  with `asyncio.wait_for` (`identity_step.py`, `persistence.py`, `session.py`).
- **Attribution & live limits:** An earlier ~60× latency amplification was
  re-attributed to a 3221-await `load_metadata_async` loop removed in PR #350
  (steady-state fell to 92–182ms), retiring latency as a BEAM migration gate
  ([`proposals/active/beam-footprint-roadmap-v0.md`](proposals/active/beam-footprint-roadmap-v0.md)).
  Live bounds: one `ExecutorPool-loop` thread plus per-agent mutex
  (`execute_locked_update`) yields a serialization ceiling (p50 51ms / 281ms /
  554ms at 4 / 8 / 16 workers, zero errors); unwrapped async Redis stays
  untested under load; per-process BEAM scheduling with protocol-level
  connection checkout remains a design expectation whose comparison channel
  (`measurement.beam_python_boundary.request`) holds no rows.
- **Retired asyncpg workarounds** (retained for Redis guards, sync I/O, or
  caches): background snapshots (`health_check` / `deep_health_probe_task`,
  sticky-identity warmup cache), `run_in_executor` for sync DB calls
  (`verify_agent_ownership` in `src/agent_loop_detection.py`), and tight
  `asyncio.wait_for` budgets (`deep_health_probe_task` in
  `src/background_tasks.py`; `_load_binding_from_redis` 500ms in
  `src/mcp_handlers/middleware/identity_step.py`).

## Key Files

| File | Role |
|---|---|
| `src/mcp_server.py` | MCP server entry point |
| `src/mcp_handlers/identity/` | Identity binding, lineage, proof tiers |
| `src/knowledge_graph.py` | Knowledge-store factory (unified PostgreSQL backend) |
| `src/mcp_handlers/dialectic/handlers.py` | Thesis/antithesis/synthesis |
| `src/mcp_handlers/observability/outcome_events.py` | Outcome events (`record_result`) |
| `src/mcp_handlers/core.py` | `process_agent_update` handler |
| `src/monitor_decision.py` | Raw policy recommendation |
| `config/governance_config.py` | Thresholds, margin computation |
| `governance_core.dynamics` | EISV differential equations |
| `governance_core.coherence` | Coherence function C(V, Theta) |
| `governance_core.adaptive_governor` | PID controller, oscillation detection |
| `src/mcp_handlers/lifecycle/stuck.py` | Stuck detection, auto-recovery (`lifecycle/handlers.py` re-exports) |
| `src/mcp_handlers/lifecycle/self_recovery.py` | `self_recovery` dispatcher and quick path |
| `src/mcp_handlers/lifecycle/operations.py` | `self_recovery` review path (`handle_self_recovery_review`) |
| `src/calibration.py` | Confidence -> correctness mapping |
| `src/mcp_handlers/cirs/` | CIRS v2 protocol (7 message types) |

---

## Threat model and security posture

Deployment defaults live under [Interfaces and transport surfaces](#interfaces-and-transport-surfaces); multi-tenant or public deployments need stricter auth. See [`SCOPE_AND_THREAT_MODEL.md`](SCOPE_AND_THREAT_MODEL.md#scope-and-threat-model) (adversarial boundaries and testing gaps), [`DEPLOYMENT_SECURITY.md`](DEPLOYMENT_SECURITY.md) (container hardening), [`PRODUCTION_SNAPSHOT.md`](PRODUCTION_SNAPSHOT.md) (single-operator record), [`SECURITY.md`](../.github/SECURITY.md) (vulnerability reports), [`REVIEWER_GUIDE.md`](REVIEWER_GUIDE.md), and [`EVALUATION_INDEX.md`](EVALUATION_INDEX.md).

## What's in flight

Priorities: [`ROADMAP.md`](ROADMAP.md). RFCs (Built / Active / Parked): [`proposals/active/README.md`](proposals/active/README.md). Identity ontology: [`ontology/README.md`](ontology/README.md). Companion EISV dynamics/calibration paper (Feb–Apr 2026 deployment; not the full accountability kernel): [`unitares-paper-v6`](https://github.com/cirwel/unitares-paper-v6) (DOI [10.5281/zenodo.19647159](https://doi.org/10.5281/zenodo.19647159)); original v7 positioning: [`ontology/paper-positioning.md`](ontology/paper-positioning.md).

If runtime code and this doc disagree, runtime wins; resolve disputes against [`dev/CANONICAL_SOURCES.md`](dev/CANONICAL_SOURCES.md).
