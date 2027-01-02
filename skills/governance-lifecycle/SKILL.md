---
name: governance-lifecycle
description: >
  Use when an agent is interacting with UNITARES for the first time, needs to
  onboard, check in, or recover from an applied lifecycle hold. Covers the full
  agent lifecycle from session start through check-ins to recovery.
last_verified: "2027-01-01"
freshness_days: 14
source_files:
  - unitares/commands/closeout.md
  - unitares/src/agent_loop_detection.py
  - unitares/src/eisv/adapter.py
  - unitares/src/mcp_handlers/core.py
  - unitares/src/mcp_handlers/identity/handlers.py
  - unitares/src/mcp_handlers/admin/handlers.py
  - unitares/src/mcp_handlers/tool_stability.py
  - unitares/src/mcp_handlers/middleware/envelope_step.py
  - unitares/src/mcp_handlers/middleware/identity_step.py
  - unitares/src/mcp_handlers/updates/phases.py
  - unitares/src/outcomes.py
  - unitares/src/state_persistence.py
  - unitares/src/checkpoints.py
  - unitares/src/db/mixins/checkpoint.py
  - unitares/src/services/checkpoint_service.py
  - unitares/src/services/update_response_service.py
  - unitares/src/governance_monitor.py
  - unitares/src/monitor_calibration.py
  - unitares/src/mcp_handlers/updates/enrichments.py
  - unitares/src/dialectic_reviewed_work.py
  - unitares/src/mcp_handlers/dialectic/handlers.py
  - unitares/src/mcp_handlers/lifecycle/operations.py
  - unitares/src/mcp_handlers/lifecycle/self_recovery.py
  - unitares/src/mcp_handlers/lifecycle/recovery_policy.py
  - unitares/src/mcp_handlers/schemas/file_claim.py
  - unitares/src/mcp_handlers/support/file_claim.py
  - unitares/src/mcp_handlers/support/agent_auth.py
  - unitares/src/mcp_handlers/support/pause_ttl.py
  - unitares/src/agent_storage.py
  - unitares/src/db/mixins/identity.py
  - unitares/src/interface_contract.py
  - unitares/src/tool_meta.py
  - unitares/src/tool_modes.py
  - unitares/src/workspace_bridge.py
  - unitares/src/tool_mode_listing.py
  - unitares/src/mcp_handlers/introspection/tool_introspection.py
  - unitares/src/schema_brief.py
  - unitares/skills/governance-lifecycle/references/checkpoints-and-envelopes.md
  - unitares/skills/governance-lifecycle/references/identity-and-recovery.md
  - unitares/skills/governance-lifecycle/references/tools-and-envelopes.md
---

# Agent Lifecycle

**Last Updated:** 2027-01-02

## Don't Panic: six rules

Mostly Harmless Guide to the normal agent path, verified against interface
contract `5.0.0` on 2027-01-02.

1. **Keep process identity honest.** If your host has not bound this process,
   call `start_session(force_new=true)` once and reuse its `client_session_id`
   only within this process. Restarts mint fresh; proof-rebind is for the same
   live owner; declare lineage only for a real dispatch or handoff from an
   exited predecessor.
2. **Check `refused` before `success`.** On refusal follow `status`,
   `next_step`, `safe_options`, and `do_not` — never auto-mint a replacement.
   Otherwise read the effective action (`proceed`/`guide` continues; an
   **applied** `pause` stops ordinary governed writes for its named recovery).
   Under the default observation posture, a raw pause stays in
   `policy_evaluation` while the effective action remains `proceed`/`guide`.
   State estimates describe process state, not task outcomes.
3. **Use each record for its job.** Call `sync_state` only at a meaningful
   milestone when you hold a judgment the substrate cannot infer, not after
   every tool call. Use `store_finding`/`update_finding` for durable knowledge
   and `record_result` only for observed outcomes.
4. **Reuse durable knowledge safely.** Search with `search_shared_memory` before
   `store_finding`. If authorized, update or supersede rather than duplicate;
   otherwise leave untouched. Operator-authored decisions stay operator-owned
   (quote the operator's words/choice in `details` when tagging
   `operator-decision`; see `knowledge-graph`). Never store secrets; label
   uncertainty.
5. **Make confidence mean something.** Pass `confidence` only for a genuine
   forecast; keep its `prediction_id` and thread it into `record_result`. Do
   not report `task_completed` for a turn or local edit.
6. **Discover conditionally.** Call the 14 default tools directly. For omitted
   tools call `list_tools`, `describe_tool`, and `use_tool(tool_name=..., arguments={...})`.

[Walkthrough: clean exit and handoff](https://github.com/cirwel/unitares/blob/master/docs/guides/AGENT_SESSION_WALKTHROUGH.md)

## Primary Workflow Names

Use the workflow name for each task. The last column shows which tool handles
the call. On the default surface, call `update_finding` through `use_tool`.

| Task | Primary workflow tool | Raw implementation tool |
|---|---|---|
| Start a fresh process identity | `start_session(force_new=true, ...)` | `start_session` |
| Report a milestone | `sync_state(response_text=..., complexity=...)` | `process_agent_update` |
| Check your working state | `check_working_state(client_session_id=...)` | `get_governance_metrics` |
| Search shared knowledge | `search_shared_memory(query=...)` | `knowledge(action="search")` |
| Record an outcome | `record_result(...)` | `outcome_event` |
| Ask for a structured review | `request_review(issue_description=...)` | `dialectic(action="request")` |
| Store a durable finding | `store_finding(summary=..., discovery_type=...)` | `knowledge(action="store")` |
| Update a durable finding | `update_finding(discovery_id=..., ...)` | `knowledge(action="update")` |

## Starting a Session

If your host harness already bound this process (session-start notice or
auto-injected `client_session_id`), reuse that slot; never call
`start_session(force_new=true)` again for a new user turn.

If unbound, mint once per process and confirm threading:

```json
// 1. Mint once per process (co-location is not lineage)
start_session({"force_new": true})
// Retain:
//   agent_uuid              -> cross-tool identity anchor
//   client_session_id       -> pass on every ordinary in-process call
//   rebind.continuity_token -> sensitive 1h proof for same-live-owner rebind ONLY (never log or send routinely)

// 2. Confirm threading on an authenticated follow-up call
check_working_state({"client_session_id": "<client_session_id>"})
```

`identity_assurance.tier: "weak"` on a fresh mint describes only that unthreaded
minting call; `check_working_state(client_session_id=...)` confirms threading.

Explicit lineage and same-live-owner rebind:

```json
start_session({"force_new": true, "parent_agent_id": "<dispatcher-uuid>", "spawn_reason": "subagent"})
start_session({"force_new": true, "parent_agent_id": "<prior-uuid>", "spawn_reason": "explicit"})
identity({"agent_uuid": "<uuid>", "continuity_token": "<token>", "resume": true})
```

- **Never** call bare `identity()` or bare `start_session()`, pass `continuity_token`
  on ordinary calls or to `start_session(...)`, or treat `name` as a resume key.
- **On identity refusals (`refused: true`)**:
  - *Missing/weak proof* (`identity_required`, `lineage_declaration_required`,
    `resume_proof_required`, `credentials_withheld`): send your existing
    `client_session_id`, or mint fresh with `start_session(force_new=true)`.
  - *Lineage/token misuse* (`lineage_coincidental_rejected`,
    `continuity_token_resume_rejected`): never claim a live sibling as a
    succession parent or resume across processes by token.
  - *Session rebind* (`rebind_refused` from `bind_session`): do not retry or
    forge; retry from a client sending its own session identifier.
  - **Never** mint a replacement identity to escape an applied hold.

## Check-ins

Call `sync_state` only at a meaningful milestone with a judgment the substrate
cannot infer (self-correction, revised belief, material uncertainty/complexity
shift, or handoff assessment) — not for routine turn boundaries or hook rows.

- **Retry safety upfront**: pass a stable `idempotency_key` if you may retry
  after a timeout/disconnect. Retrying the same key and payload returns the
  original receipt without repeating assessment (`acceptance_retry_idempotent: true`).
  Send `receipt_only=true` with the same key and payload to check acceptance
  without retrying.
- **Voice discipline**: only `agent_report` (default `epistemic_class`) speaks
  in your voice; never echo a hook's `substrate_interpretation` as an
  `agent_report` (full class table in `references/checkpoints-and-envelopes.md`).

Minimal milestone check-in (omit `confidence` unless forecasting):

```json
sync_state({
  "client_session_id": "<client_session_id>",
  "idempotency_key": "pr-123-milestone-1",
  "response_text": "Root cause of retry flake is lock contention, not timeout; switching to per-key lock (PR #123). Concise and secret-free (500-char excerpt retained).",
  "complexity": 0.6
})
```

Optional forecast + outcome pairing (only for a testable prediction):

```json
sync_state({
  "client_session_id": "<client_session_id>",
  "response_text": "Expect full test shard to pass after per-key lock fix.",
  "complexity": 0.6,
  "confidence": 0.8
})
// Thread the returned prediction_id when the outcome lands:
record_result({
  "client_session_id": "<client_session_id>",
  "outcome_type": "test_passed",
  "prediction_id": "<prediction_id>"
})
```

`sync_state` defaults to `sync_state.receipt.v1` (top-level `action`,
`risk_score`, `checkpoint`, and `prediction_id` when minted). Pass
`response_mode="compact"` for `action_summary`/`state_summary`, or `"full"` for
the complete payload.

## Reading Responses and Verdicts

Inspect every governed response in order:

1. **`refused: true`** (check before `success`, which may be true or absent) —
   stop and follow `status`, `next_step`, `safe_options`, and `do_not`.
2. **`checkpoint.status: "unconfirmed"` or `state_persistence.status: "unconfirmed"`**
   — the write may have committed; check with `receipt_only=true` using the same
   `idempotency_key` and payload rather than sending a duplicate unkeyed check-in.
3. **`assessor: "none"`** — no-assessor profile; receipt records the checkpoint
   with no action, verdict, or risk (`check_working_state` reports the latest
   checkpoint; `self_recovery` decides on ownership and status alone).
4. **Effective `action` / `sub_action` and `enforcement.applied`** (top-level on
   a `sync_state` receipt; inside `action_summary` under `response_mode="compact"`):

| Effective verdict | What to do |
|---|---|
| **proceed / approve** | Continue normally (no `next_action` on a routine receipt means keep your cadence) |
| **proceed / guide** + guidance | Read the guidance, adjust, and continue |
| **proceed / guide**, raw `pause`, `enforcement.applied=false` | Observation only; no lifecycle hold, permission gate, or mandatory review |
| **pause / reject**, `enforcement.posture=enforce`, `applied=false` | Compatibility directive only (no hold committed); inspect enforcement or call `self_recovery(action="check")` |
| **pause / reject**, `enforcement.applied=true` | Check-ins and new shared-memory writes are refused before expiry; dialectic moves still work. A paused agent cannot check in to lower risk or self-close its own pause — use Recovery below |

5. **Diagnostic (`margin: tight`)** — not a verdict; near `nearest_edge` (the
   closest decision boundary), so take smaller, better-verified steps.

## Recovery

On an assessed server (`assessor != "none"`), recovery is gated by risk, active
stability holds, status, ownership, and reflection/persistence evidence — never
legacy controller feedback. On a no-assessor server, ownership and status decide.

| Situation | Call | Notes |
|---|---|---|
| Inspect eligibility | `self_recovery(action="check")` | Read-only blockers, thresholds, recommendations |
| Clearly safe resume | `self_recovery(action="quick")` | Requires `risk <= 0.40` (or uninitialized), no active stability hold |
| Moderate state + reflection | `self_recovery(action="review", reflection="...")` | Reflection ≥ 20 chars; refuses at `risk >= 0.65` (except persisted legacy cold-start trap) |
| Dispute or above gate | `request_review(issue_description="...")` | One-call request + thesis; proxy reviews require non-empty `reviewed_work_author_agent_ids` |
| Operator override | `use_tool(tool_name="operator_resume_agent", arguments={"target_agent_id": "...", "reason": "..."})` | Operator-only; never resume your own pause via an operator path |

## MCP Tools Overview

Server default — **14-tool progressive surface**.
`list_tools(lite=true)` gives contract version and server index,
`describe_tool(tool_name=..., action=...)` full parameter text and
`use_tool(tool_name=..., arguments={...})` omitted tools.
`UNITARES_TOOL_ADVERTISEMENT=full` lists 50 schemas (43 registered + 7
aliases). `GOVERNANCE_TOOL_MODE` is ignored.
Stdio `--workspace` adds local tools. Call `workspace_status` directly.

- **Advertised by default (14 tools — call directly):**
  `start_session`, `identity`, `sync_state`, `check_working_state`,
  `record_result`, `search_shared_memory`, `store_finding`, `request_review`,
  `consult`, `self_recovery`, `file_claim`, `list_tools`, `describe_tool`,
  `use_tool`.
- **Omitted — invoke via `use_tool(tool_name=..., arguments={...})`:**
  `update_finding`, `knowledge`, `leave_note`, `health_check`, `skills`,
  `bind_session`, `agent`, `calibration`, `dialectic`, `observe`, `export`,
  `config`, `operator_resume_agent`, `admin`, `detect_stuck_agents`,
  `simulate_update`, and raw implementation names
  (`process_agent_update`, etc.).
- **Routine envelopes:** routine reads, write acks, fresh `start_session`, and
  routine `request_review` omit `raw_governance` (`response_shape: "routine"`).
  Never repeat `store_finding` to view its payload — each call mints a new row.
- **Advisory file claims.** Before editing, check across checkouts with
  `file_claim(action="check", client_session_id=...)` without filters.
  For multi-edit work others may touch, claim absolute paths with
  `file_claim(action="claim", paths=["/abs/path"], reason="...", work="org/repo#42")`.
  The shared `work` label is optional. Check `claimed` and any `related_claims`.
- **Active-call notices:** successful calls may return `knowledge_changes` (up
  to 3 row pointers). Read details first; acknowledge exact revision UUIDs via
  `use_tool(tool_name="knowledge", arguments={"action": "notices", "acknowledge": ["<revision-uuid>"]})`.

## Closing a Session

Before your final response:

1. **Release file claims:** `file_claim(action="release", all=true)`.
2. **Record observed outcomes** with `record_result` (passing `prediction_id`
   when a forecast minted one).
3. **Close addressed findings (conditional):** if you created actionable
   findings this session, fetch up to 10 open items owned by this process via
   `use_tool(tool_name="knowledge", arguments={"action": "search", "agent_id_filter": "<your UUID>", "status": "open", "limit": 10, "include_details": false, "response_mode": "lean"})`,
   then review and close **at most 3** addressed bugs, questions, or
   improvements via
   `use_tool(tool_name="update_finding", arguments={"discovery_id": "...", "status": "resolved", "closure_class": "fix_verified", "closure_evidence": {"deployed": "...", "observed": "..."}, "resolution_notes": "..."})`
   (pass `closure_evidence` with `{"deployed", "observed"}` for `fix_verified`
   — a merged fix alone is insufficient until deployed and observed — or
   `{"window", "instrument_check"}` for `unobserved`). Skip if you wrote no
   actionable findings.
4. **No session-close call is required** — never emit a final `sync_state` just
   because the turn or session is ending (`commands/closeout.md`,
   `skills/knowledge-graph/SKILL.md`).

## Reference Guides

Load locally from `references/` or remotely via `use_tool(tool_name="skills", arguments=...)`
(full surface: call `skills(...)` directly):

| Local path | Remote MCP (`use_tool` on progressive surface) | Load when you encounter |
|---|---|---|
| `references/checkpoints-and-envelopes.md` | `skills(name="governance-lifecycle", reference="checkpoints-and-envelopes.md")` | `response_shape`, `raw_governance_hint`, `episode_fork_kind`, `idempotent_replay`, `unconfirmed` receipts, `epistemic_class`, `PREDICTION_REUSE_CONFLICT`, `calibration_excluded`/`calibration_admission`, `review_suggested` |
| `references/identity-and-recovery.md` | `skills(name="governance-lifecycle", reference="identity-and-recovery.md")` | Identity/lineage refusals, `rebind_refused`, `credentials_withheld`, expired `continuity_token`, pause expiry, `legacy_unbound_session`, `self_recovery` blockers / `risk_authority` |
| `references/tools-and-envelopes.md` | `skills(name="governance-lifecycle", reference="tools-and-envelopes.md")` | Omitted-tool discovery, `essential`/`common`/`advanced` tiers, unauthenticated diagnostics, `consult` vs `dialectic`, `check_working_state` `unbound`, `knowledge_changes` |
