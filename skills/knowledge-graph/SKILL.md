---
name: knowledge-graph
description: >
  Use when an agent needs to search the shared knowledge graph, contribute a discovery,
  or update existing entries. Covers search, tagging, discovery types, and status lifecycle.
last_verified: "2026-12-30"
freshness_days: 21
source_files:
  - unitares/src/knowledge_notices.py
  - unitares/db/postgres/migrations/074_knowledge_change_notices.sql
  - unitares/db/postgres/migrations/085_knowledge_notice_actor_and_chain_index.sql
  - unitares/src/knowledge_authority.py
  - unitares/src/mcp_handlers/knowledge/handlers.py
  - unitares/src/mcp_handlers/knowledge/mutation_helpers.py
  - unitares/src/mcp_handlers/knowledge/read_metadata.py
  - unitares/src/mcp_handlers/knowledge/search_helpers.py
  - unitares/src/mcp_handlers/knowledge/validation_helpers.py
  - unitares/src/mcp_handlers/knowledge/synthesis.py
  - unitares/src/mcp_handlers/schemas/knowledge.py
  - unitares/src/alias_schema.py
  - unitares/src/mcp_handlers/consolidated.py
  - unitares/src/mcp_handlers/tool_stability.py
  - unitares/src/tool_descriptions.json
  - unitares/src/mcp_handlers/support/param_normalization.py
  - unitares/src/mcp_handlers/middleware/envelope_step.py#_MEMORY_SUGGESTION_LIMIT
  - unitares/src/mcp_handlers/middleware/envelope_step.py#_SEARCH_MORE_ROW_LIMIT
  - unitares/src/mcp_handlers/middleware/envelope_step.py#_memory_suggestions
  - unitares/src/mcp_handlers/middleware/envelope_step.py#_append_more_results
  - unitares/src/mcp_handlers/middleware/envelope_step.py#_enforce_search_projection_budget
  - unitares/src/mcp_handlers/middleware/envelope_step.py#_note_stale_digests
  - unitares/src/knowledge_graph.py
  - unitares/src/knowledge_graph_lifecycle.py
  - unitares/src/storage/knowledge_graph_age.py
  - unitares/src/storage/knowledge_graph_age_search.py
  - unitares/src/storage/knowledge_graph_postgres.py
  - unitares/src/storage/knowledge_graph_local_search.py
  - unitares/src/db/mixins/knowledge_graph.py
  - unitares/skills/knowledge-graph/references/authority-and-synthesis.md
  - unitares/skills/knowledge-graph/references/search-and-notices.md
---

# Knowledge Graph

## What It Is

Shared institutional memory across all agents, backed by PostgreSQL as the sole
canonical knowledge graph backend (relational rows, tags, edges, and
semantic/hybrid search via pure-NumPy `UNITARES_EMBEDDING_RUNTIME=numpy` or
optional `pgvector` + `bge-m3`; Apache AGE is retired and
`UNITARES_KNOWLEDGE_BACKEND=age` is a deprecated alias for `postgres`).
Discoveries persist across sessions for every agent.

- **Progressive surface:** `search_shared_memory` and `store_finding` are
  advertised by default. `update_finding`, `leave_note`, and the `knowledge`
  router are omitted from the 14-tool progressive listing — invoke them via
  `use_tool(tool_name=..., arguments={...})` (direct calls work under
  `UNITARES_TOOL_ADVERTISEMENT=full`).

## Search Before Creating

Always search before adding new entries to avoid duplicating knowledge:

```json
search_shared_memory({"query": "description of what you're looking for", "tags": ["relevant", "tags"], "limit": 10})
```

- `search_shared_memory` is the lean workflow alias for `knowledge(action="search")`
  (3 digests + up to 17 `more_results` summaries). Open any hit directly with
  `search_shared_memory({"discovery_id": "..."})` (no `use_tool` hop), or use
  `use_tool(tool_name="knowledge", arguments={"action": "details", "discovery_id": ...})`
  for offset/length pagination and response chains, or pass `response_mode="full"` for inline details.
- **Archived/cold visibility**: `archived` and `cold` rows are hidden by
  default unless fewer than 3 active rows match (or fewer than 3 active rows
  match all query terms lexically in hybrid search, replacing lower-ranked
  non-exact active tail slots and reporting `active_tail_displaced` on
  `archived_cold_fallback`) or you pass `include_archived=true` /
  `include_cold=true` or `status=...` — do not conclude "not found" without
  checking when searching historical topics.
- **Authority precedence**: default search is authority-aware — imported memory
  (`source-<provider>-memory`, `authority.tier="imported_context"`,
  `trust="unreviewed"`) is down-ranked in close contests against `native_finding`
  and evidence-linked `governed_claim` rows, and omitted from queryless listings.
- **Freshness controls**: use `sort_by="created_at"` (FTS only, not semantic/hybrid)
  or `created_after`/`created_before` (ISO 8601) for newest-first reads, or
  `recency_half_life_days` to weight relevance by age.
- **Verify before relying**: before treating a finding as an operating rule,
  open its full `details`, inspect `superseded_by`, `corrected_by` (open
  that newer entry too) and `resolution_notes`, and check canonical evidence. A summary or recent timestamp is not verification.

## Quick Contribution and CRUD

Call `store_finding` directly for new entries; invoke `update_finding`,
`leave_note`, or `knowledge` router actions via `use_tool`:

```json
store_finding({
  "client_session_id": "<client_session_id>",
  "summary": "What was found",
  "discovery_type": "bug_found",
  "details": "Evidence and impact",
  "tags": ["domain", "component"]
})
```

- When checked evidence changes a finding's conclusion, update `summary` to the
  current claim and preserve prior history in `details` (`resolution_notes`
  alone leaves the stale headline in search). Never rewrite a historical or
  superseded record; link its replacement instead.
- To reply to another finding, pass `response_to={"discovery_id": ..., "response_type": ...}`.
- To supersede an outdated finding in one call, pass `supersedes="<prior discovery_id>"` on `store_finding`.

| Action via `use_tool(tool_name="knowledge", arguments={"action": ...})` | Purpose |
|---|---|
| `store` / `update` / `note` | Create (`store_finding`), modify (`use_tool` → `update_finding`), or leave a quick note (`use_tool` → `leave_note`) |
| `search` / `get` / `details` | Search (`search_shared_memory`), fetch one agent's rows or ID, or paginate full `details` (`offset`, `length` default 2000; `include_response_chain=true`) |
| `list` / `stats` / `audit` | Raw counts, lifecycle buckets, or read-only staleness audit (`scope`: `open`\|`all`\|`by_agent`; `exclude_types` / `exclude_tags` leave rows out of `top_stale` before the `top_n` cut) |
| `supersede` | Create a `supersedes` edge (`discovery_id` → `supersedes_id` in `knowledge.discovery_edges`) and mark older `superseded` |
| `promote` | Create a `governed_claim` from an imported memory + non-memory `evidence_ids` + `verification_basis` + `decision_standard` |
| `synthesize` / `cleanup` | Roll up a topic tag into a `topic_rollup`, or run lifecycle archival passes (`dry_run` defaults true; never deletes) |
| `notices` | Acknowledge received `knowledge_changes` revision UUIDs or mute/unmute delivery |

## Discovery Types

| Group | Types |
|------|-------|
| Decisions and rules | `architectural_decision`, `rule` |
| Learnings and analysis | `learning`, `insight`, `pattern`, `exploration`, `observation`, `experiment` |
| Engineering changes | `bug_found`, `bug_fix`, `refactoring`, `improvement`, `documentation` |
| Discussion and general memory | `question`, `note` |

`bug` normalizes to `bug_found`. `topic_rollup` is system-generated by synthesis
— do not use it for ordinary stores.

## Status Lifecycle and Identity Rules

```
open  -->  resolved / closed / wont_fix
  |\-->  archived / superseded
  \-->  disputed
```

`cold` is system-managed deep archive. High/critical rows enforce ownership:
non-owners may close them only via `resolved`, `closed`, or `wont_fix`.

- **Always pass `client_session_id` on writes** (omit bare `agent_id`). Under
  strict identity, passing `agent_id` without a proved binding is refused
  (`identity_required`); server-inferred bindings cannot write high/critical
  rows or call `supersede`, `cleanup`, `synthesize`, `promote`, or `audit`.

## Tagging Best Practices

- Include domain (`identity`, `database`, `deployment`), type (`bug`, `insight`,
  `pattern`), and specific context (`pool-connection-leak` over generic `bug`).
- **Decision provenance (`operator-decision` vs `agent-advisory`)**: tag
  `operator-decision` ONLY when the operator stated a constraint/policy in their
  own words or selected a named option — quote the exact words or choice in
  `details` (any surrounding agent rationale stays advisory). A terse go-ahead
  (`"proceed"`, `"proceed best"`, `"sounds good"`) on an explicit proposal
  authorizes executing and landing it through normal CI and independent review
  (no second confirmation needed), but tag the KG record `agent-advisory`
  (never `operator-decision` or headline `"Operator decision"`), record
  `operator_go_ahead` in `details`, and state concrete revisit triggers rather
  than `"indefinitely"` so later agents can revise it on new evidence.
- Caps: max 50 tags, max 128 characters per tag after normalization.
- **Lifecycle tags**: `ephemeral`, `temp`, `scratch`, `test`, `demo` archive
  after 7 days — never tag a durable finding about tests with `test`.
  `permanent`, `foundational`, `architecture`, `decision` (and types
  `architectural_decision`, `learning`, `pattern`) prevent auto-archival
  (permanence wins on tie). Cleanup scans up to `5,000` rows per status bucket
  across newest-first pages (`MAX_QUERY_PAGES = 5` at `1,000` rows/page) and
  sweeps stale open public `trajectory_continuity_score` nodes after 30 days
  (`r1_scores_archived`). `store_finding(..., supersedes=<older>)` refuses only
  when the older row carries a permanent **tag** (`action="supersede"` does not
  check tags).

## Closing the Loop

When closing a finding (`resolved`, `closed`, `wont_fix`, `superseded`), pass
`resolution_notes`, `closure_class`, and structured `closure_evidence` via
`use_tool`:

```json
use_tool({
  "tool_name": "update_finding",
  "arguments": {
    "client_session_id": "<client_session_id>",
    "discovery_id": "<discovery-id>",
    "status": "resolved",
    "closure_class": "fix_verified",
    "closure_evidence": {"deployed": "<commit/build>", "observed": "<verification signal>"},
    "resolution_notes": "Deployed and verified."
  }
})
```

- `closure_class`: `fix_verified` (required `closure_evidence`: `{"deployed", "observed"}`),
  `unobserved` (required `closure_evidence`: `{"window", "instrument_check"}`),
  `not_reproducible`, `obsolete`, or `duplicate`.
- Keep evidence values short pointers (commits, build SHAs, queries; 8 KiB JSON
  cap; 96 KiB details cap). Omitted fields on `update_finding` are preserved.
- Reopening (`open`/`disputed`) clears `closure_class` and `closure_evidence`.
- Periodically audit open debt with
  `use_tool(tool_name="knowledge", arguments={"action": "audit"})` and preview
  cleanup with `use_tool(tool_name="knowledge", arguments={"action": "cleanup"})`.

## Authority, Synthesis, and Change Notices (Quick Pointers)

- **Promoting imported memory**: imported rows are context, not policy; use
  `use_tool(tool_name="knowledge", arguments={"action": "promote", ...})` with
  independent non-memory evidence to mint an attributable `governed_claim` with
  `provenance.transition_receipt`. When promoting, verifying transition
  receipts, or running topic synthesis (`topic_rollup` / `consolidation_hint`),
  read `references/authority-and-synthesis.md` (remote MCP — wrap in `use_tool`
  on the progressive surface:
  `skills(name="knowledge-graph", reference="authority-and-synthesis.md")`).
- **Active-session change notices**: successful tool calls may include
  unprompted `knowledge_changes` (up to 3 coalesced row/revision pointers for
  your proved UUID). Read details before acting, and acknowledge exact revision
  UUIDs via
  `use_tool(tool_name="knowledge", arguments={"action": "notices", "acknowledge": ["<revision-uuid>"]})`.
  When handling `more_results`, `archived_cold_fallback`, `imported_omitted`,
  `knowledge_changes`, `gap_token`, `resolution_notes` offsets, or
  closure/staleness edge cases, read `references/search-and-notices.md` (remote
  MCP — wrap in `use_tool` on the progressive surface:
  `skills(name="knowledge-graph", reference="search-and-notices.md")`).
