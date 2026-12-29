# Knowledge Graph — flow, consistency, and usage

How the shared discovery store actually behaves. Source of truth is the code
(`src/mcp_handlers/knowledge/handlers.py`, `src/knowledge_graph.py`,
`db/postgres/knowledge_schema.sql`); this doc captures the semantics that are
otherwise only discoverable by reading it.

## Agent-to-agent flow

The KG is shared memory: one agent records a discovery, another finds and
builds on it. All actions route through the consolidated `knowledge(...)` tool
(aliases: `search_shared_memory` → search, `store_finding` → store,
`update_finding` → update).

1. **A writes** — `knowledge(action="store", summary=..., discovery_type=...,
   severity=..., tags=[...])` → a discovery with `id` (UTC-timestamp), the
   author's `agent_id`, `status="open"`. Emits a `knowledge_write` audit event.
2. **B searches** — `knowledge(action="search", query=...)` → results carry
   **writer attribution** (`by` = author label at write time or live display
   name, plus `agent_id`), so B knows whose discovery it is. Emits a
   `knowledge_read` event.
3. **B responds** — `knowledge(action="store", discovery_type="note",
   response_to={"discovery_id": ..., "response_type": "answer"},
   summary=...)` → a new discovery linked back via `response_to_id` and
   `knowledge.discovery_edges` (`edge_type='responds_to'`). Traversing the chain
   (`details` with `include_response_chain=true`) runs directly on the unified
   PostgreSQL backend (`UNITARES_KNOWLEDGE_BACKEND=postgres`, no Apache AGE
   required).

> Write discipline (see the shared agent contract, `AGENTS.md` / `CLAUDE.md`,
> "Strict Identity"): **search before writing.**
> If a related entry exists, prefer a linked correction or `supersede` over a
> fresh note.

## Read response envelope modes

The unified tool keeps its existing full response shape by default. For
iterative reads, callers may request a lean caller-identity envelope on
`search`, `get`, `details`, and `stats`:

```text
knowledge(action="search", query="identity", response_mode="compact")
knowledge(action="details", discovery_id="...", response_mode="lean")
```

`compact` trims repeated caller identity metadata while retaining the ordinary
discovery diagnostics. `lean` is a genuinely smaller search shape: each result
keeps only id, one-line summary, type/status/severity, bounded tags, writer
attribution (`by`, `writer`, `_agent_id`), lifecycle/trust signals
(`superseded_by`, `replacement_state`, `corrected_by`, `closure_class`,
`closure_standard`, `verification_stale`, `annotations_incomplete`), and one
relevance score. Detail previews, score maps, and full discovery provenance
stay behind `compact`/`full` or a targeted details read.

Search content has three retrieval tiers, surfaced in every search response as
`discovery_retrieval_options`:

- `include_details=false` returns a digest: summary, tags, lifecycle status,
  severity, timestamps, supersession metadata, and a bounded details preview.
- `knowledge(action="details", discovery_id=...)` opens one selected record.
- On the canonical `knowledge` tool, `include_details=true` expands every result
  inline and can be large; use it deliberately rather than as the normal
  follow-up to a search.

The friendly `search_shared_memory` alias defaults to its lean experience
envelope, keeps the first three one-line rows under `memory_suggestions`, lists
up to 17 further results one line each under `more_results` (not when `limit`
is 3 or less), and omits the repeated canonical result set unless `response_mode="full"` is requested.
Because the lean/compact envelope only carries a digest, it forces
`include_details=false` before the canonical search serializes results.
`include_details=true` does not make details visible there: the response reports
`requested_tier`, `details_serialized=false`, and `details_omitted_by` instead of
doing expensive work and falsely claiming `full_inline`. To expand every
friendly-search result inline, pass both `response_mode="full"` and
`include_details=true`; opening one selected record remains the preferred path.

`sync_state` does no KG lookup by default. A caller may opt in for one check-in
with `include_memory_suggestions=true`, but deliberate recall should normally use
`search_shared_memory`. This keeps governance state reporting independent from
shared-memory injection and retrieval latency.

The mode is opt-in. Omitting `response_mode` is equivalent to `full`. Write
actions ignore compact/lean for envelope shaping and always retain the full
attribution context. `list` likewise retains its existing full shape because it
is outside the initial read-mode contract.

## Semantic topics versus source partitions

The KG remains one physical graph. Provenance/identity tags (`source-*`,
`host-*`, `slug-*`, `mem-*`) form logical filter lanes, not semantic topics.
Synthesis excludes those prefixes plus lifecycle/maintenance tags such as
`ephemeral`, `audit`, and `sweep` before applying its topic limit; related-topic
lists use the same policy. The tags remain stored for reconciliation and source
filters, so cross-source linking does not require separate databases.

## Write / consistency semantics

The store is **last-write-wins with no optimistic locking** — there is no
version column and no conflict detection. Specifically:

- **`INSERT ... ON CONFLICT (id) DO UPDATE`** (`src/db/mixins/knowledge_graph.py`)
  is the default storage write, which deterministic-id writers rely on: two
  writes with the same `id` collapse — the second silently UPDATEs the
  first (summary, details, tags, status, provenance_chain, updated_at). New
  discoveries are written with `must_be_new=True` (`_add_new_discovery`): an
  id already in use is refused and a later id is minted, so a collision
  cannot replace an existing entry.
- **ID minting** (`_new_discovery_id`): strictly monotonic within a single
  process (bumps 1µs on collision). Two *separate* processes can still mint
  the same microsecond id; `_add_new_discovery` catches that at the write and
  stores the later writer under a new id.
- **Edit ownership** is enforced only on **high/critical** discoveries: a
  non-owner may move status to `{resolved, closed, wont_fix}` but cannot edit
  content/metadata. Low-severity discoveries are freely multi-agent editable.

### Status lifecycle

Valid statuses (`VALID_DISCOVERY_STATUSES`, mirrored by a CHECK constraint):
`open`, `resolved`, `archived`, `disputed`, `closed`, `wont_fix`,
`superseded`, `cold`. `cold` is the lifecycle's deep-archive tier, written by
`KnowledgeGraphLifecycle._move_to_cold`.

There is **no state machine** — any status may transition to any other; updates
validate membership only, not the transition. Treat the lifecycle as advisory.

### Links between discoveries

- `response_to_id` + `response_type` — relational parent link for dialectic
  chains. Response types: `extend`, `question`, `disagree`, `support`,
  `answer`, `follow_up`, `correction`, `elaboration`, `supersedes`.
  A `correction` or `supersedes` reply leaves the parent's status alone, so
  search, listings, exports and details report active corrections on the parent
  as `corrected_by` (newest first). If a correction was itself superseded via
  `knowledge.discovery_edges`, resolution follows its `supersedes` chain to the
  active replacement; it does not collapse nested `correction` replies (which
  may retract rather than refine an earlier correction). Corrections closed with
  `closure_class` in `{obsolete, duplicate, not_reproducible}` or
  `status="wont_fix"` are excluded; `disputed` corrections surface under
  `contested_corrections`. New corrections stamp `target_claim_sha256` against
  the parent's primary claim text so later in-place parent edits surface
  `correction_target_state="modified_since_correction"`.
- `knowledge.discovery_edges` — canonical PostgreSQL edge table storing
  `related`, `responds_to`, and `supersedes` edges.
- **supersession** — marks the old row `status="superseded"` and records a
  `supersedes` edge to the successor in `knowledge.discovery_edges`. Via store
  (`supersedes=<old_id>`) and `knowledge(action="supersede")` the edge and status
  flip are written in PostgreSQL; via update (`superseded_by=<new_id>`) the
  caller must also pass `status="superseded"`. Reopening a row (`status="open"`)
  clears its closure pair and soft-retires incoming `supersedes` edges in place
  (`metadata.inactive_on_reopen = true`, recording `reopened_at` and
  `reopened_by` under the supersession advisory lock so edge provenance is
  preserved). On read, `superseded_by` fetches the reachable active
  `supersedes` subgraph via a single-column `reach(node_id)` CTE (`O(V_sub +
  E_sub)`) and runs reverse-Kahn sink peeling in Python (`O(V_sub + E_sub)`
  cycle detection) to resolve active terminal replacements ordered
  newest-first, setting `replacement_state` (`single`, `multiple` with
  `active_replacements`, `contested` with `contested_replacements`,
  `no_active_successor`, `unlinked`, or `incomplete`). When lookup times out,
  errors, or encounters a cycle, affected rows and the response carry
  `annotations_incomplete=true` instead of silently appearing clean.
- **verified closures** — if a later edit mutates the claim text (`summary` or
  `details`, ignoring only server-formatted ISO-timestamped `Resolution notes`
  appends) of an already-`fix_verified` row without re-verifying, the pre-edit
  claim's `verified_claim_sha256` is preserved in `closure_evidence` and reads
  surface `verification_stale=true`
  (`verification_state="claim_modified_after_verification"`).

## Usage / read auditing

Writes have always been audited; **reads are audited too**, via
`knowledge_read` events (`_broadcast_knowledge_read`) into `audit.events`. Each
read records the **reader** `agent_id` and, when knowable (`details`/`get`
exact, `search` sampled), the **writer** `agent_id` — enough to distinguish
self-reads from cross-agent reads in SQL.

To answer *"is the shared memory actually consulted, and cross-agent?"* without
hand-writing SQL, use the read-only report:

```bash
python3 scripts/analysis/kg_usage_report.py --window-days 90
# --json for machine output; GOVERNANCE_DATABASE_URL selects the DB
```

It reports write/read volume, reads-by-action, self vs cross-agent reads, top
reader→writer pairs, and a self-grading verdict. It deliberately flags
**reader concentration**: a high cross-agent count dominated by one reader is
usually a resident sweeper bulk-searching the corpus, not broad peer-to-peer
use — the verdict says so rather than letting the headline mislead.

### Metrics

`KNOWLEDGE_NODES_TOTAL` (`unitares_knowledge_nodes_total`) is the live corpus
size — total `knowledge.discoveries`. It is set by the KG lifecycle background
task (`run_kg_lifecycle_cleanup`) at startup and on its periodic sweep, as an
absolute `COUNT(*)` rather than incremented on store — so it survives restarts
and reflects deletes/archival. It is deliberately **not** set in the `/metrics`
handler, which must stay DB-free (no `await` on asyncpg in the scrape path).
The refresh cadence follows the lifecycle task (startup + periodic); for
on-demand size/usage breakdowns use `scripts/analysis/kg_usage_report.py`.

## Reading `stats` and `audit` responses

Two guides explain response fields that are easy to misread:

- [Reading knowledge-graph statistics](../guides/kg-statistics.md): which
  `knowledge(action="stats")` field is the corpus total, and why the legacy
  `total_discoveries` is a lifecycle subtotal.
- [Reading a bounded knowledge-graph audit](../guides/kg-audit-limits.md): the
  `top_n` and 100-entry response limits on `knowledge(action="audit")`, and
  which counts describe the whole scan.
