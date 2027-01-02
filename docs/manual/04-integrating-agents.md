# 4 · Integrating agents

[← Running the server](03-running-the-server.md) · [Manual index](README.md) · [Next: Reading the record →](05-reading-the-signals.md)

This chapter covers the minimal agent workflow. Client connection setup lives
in [Connecting a client](../integration/MCP_CLIENTS.md); exact runtime schemas
live in `list_tools()` / `describe_tool()` and
[`src/tool_schemas.py`](../../src/tool_schemas.py). For a 15-second operational
summary, see the
[six-rule field guide](../../skills/governance-lifecycle/SKILL.md#dont-panic-six-rules).

## 4.1 The default workflow

1. **Fresh process:** call `start_session(force_new=true)`; save `agent_uuid`
   and `client_session_id`.
2. **Same running process:** pass `client_session_id` on subsequent check-ins
   and writes.
3. **Handoff from a finished predecessor:** start fresh and pass
   `parent_agent_id=<prior uuid>, spawn_reason="explicit"`.
4. **Milestone check-ins:** call `sync_state(...)` only at a meaningful
   milestone when you hold a judgment the substrate cannot infer; session exit
   or completion alone does not warrant a check-in.
5. **External outcomes:** call `record_result(...)` when a bounded external
   outcome exists. Pass the `prediction_id` returned by `sync_state` (minted
   only when you passed `confidence`; expires over time) to grade that check-in.
6. **Read-only state:** call `check_working_state()` (passing
   `client_session_id` confirms your bound `agent_uuid`, plus `paused` /
   `writes_held` even before your first check-in).

`search_shared_memory` is a read and works before `start_session`, so search
first.

```python
session = start_session(force_new=True)

result = sync_state(
    response_text="Tracing the flake changed my diagnosis to shared fixture state; I expect the isolation fix to prevent recurrence.",
    complexity=0.5,
    confidence=0.8,
    client_session_id=session["client_session_id"],
)
```

For a complete captured two-process session with every request and response,
see the [agent session walkthrough](../guides/AGENT_SESSION_WALKTHROUGH.md).

## 4.2 Identity rule

> A UUID is a server record, not proof that the current process owns it.

Reads may run unbound; writes require accountable identity. Never use a bare
UUID as resume proof, treat a display name as identity, pass a continuity token
on routine calls, or claim a parent solely because another process shares the
workspace. Never call bare `identity()` or `start_session()` to ask who you are: with
no arguments they resolve whatever the transport suggests, which proves no
ownership. Full rules: [`identity.md`](../ontology/identity.md).

- A succession claim naming a still-running parent is rejected
  (`lineage_state: "rejected_coincidental"`, audited as
  `lineage_coincidental_rejected`) and the declared parent is cleared.
- Short dispatched subagents usually skip onboarding. If one needs its own
  identity, pass `parent_agent_id=<dispatcher uuid>, spawn_reason="subagent"`;
  holding an identity creates no check-in quota.

## 4.3 Primary workflow tools

By default `tools/list` advertises 13 core tools (`start_session`, `identity`,
`sync_state`, `check_working_state`, `record_result`, `search_shared_memory`,
`store_finding`, `request_review`, `consult`, `self_recovery`, `list_tools`,
`describe_tool`, `use_tool`). Reach every other capability via:

1. `list_tools(lite=true)` — lists all capability names and the contract version (interface contract `1.13.0+`).
2. `describe_tool(tool_name="knowledge", action="search")` — returns only that action's parameters (consolidated routers advertise a union schema; omitting `action` lists available actions).
3. `use_tool(tool_name=..., arguments={...})` — invokes the capability under its normal identity/authorization rules.

Set `UNITARES_TOOL_ADVERTISEMENT=full` if a client requires all schemas up
front (`GOVERNANCE_TOOL_MODE` is ignored).

| Job | Primary tool | Canonical implementation (via `use_tool`) |
|---|---|---|
| Start a process session | `start_session(...)` | — (canonical since 5.0.0) |
| Check in after work | `sync_state(...)` | `process_agent_update` |
| Read current state | `check_working_state()` | `get_governance_metrics` |
| Search shared memory | `search_shared_memory(...)` | `knowledge(action="search")` |
| Write a finding | `store_finding(...)` | `knowledge(action="store")` |
| Revise a finding | `update_finding(...)` (via `use_tool`) | `knowledge(action="update")` |
| Record an outcome | `record_result(...)` | `outcome_event` |
| Request review | `request_review(...)` | `dialectic(action="request")` |
| Recover from a pause | `self_recovery(...)` | — |

Remaining canonical implementations stay callable directly (pass
`response_mode="full"` on `start_session(...)` when needing the full
`raw_governance` payload).

### Response shapes and envelopes

Primary tools return a compact envelope lifting `agent_uuid`,
`client_session_id`, and `next_action`, and omit repeated raw payloads on
routine replies (`raw_governance_hint` points to how to read more):

- **`sync_state` modes:** Defaults to a ~500-char receipt
  (`response_mode="receipt"`, `schema: "sync_state.receipt.v1"`) carrying
  `action`, `risk_score`, `checkpoint`, `caller_model`, optional
  `prediction_id`, and `verdict_caveat` (non-routine actions add `reason` and
  `next_action`). Pass `response_mode="compact"` for the digest envelope
  (`state_summary` + `action_summary`), `"standard"` for a bounded interpreted
  summary, `"minimal"` for the smallest legacy shape, `"full"` for complete
  policy/maturity/audit diagnostics (treat any `legacy_diagnostics` block as
  compatibility telemetry, not behavioral health evidence), or `"auto"`
  (`process_agent_update` default: `compact` when steady, `mirror` on
  guide/pause/at-risk/degraded-identity/warnings). Exact aliases:
  `lite=compact`, `verbose=full`, `interpreted=standard`. Cold-start verdicts
  carry `verdict_confidence="provisional"`; `state_summary` omits an all-clear
  `status: "healthy"` band (read `risk_score` / `risk_summary`).
- **Write acknowledgements (`store_finding`, `update_finding`, `record_result`)
  and `request_review`:** Keep needed IDs (`discovery_id`,
  `state_summary.outcome_id`), write warnings, and `related_discoveries`; omit
  `raw_governance` on routine acks (a non-routine `request_review` carrying a
  verdict, recusal, facilitation request, or host limit keeps `raw_governance`
  with `response_shape="full"`). Repeating an identical `record_result` with
  the same `prediction_id`, identity, and `response_mode="full"` returns the
  stored record (`idempotent_replay: true`); changing the outcome returns
  `PREDICTION_REUSE_CONFLICT`. Finding writes carry `agent_uuid` and add
  `written_as` whenever the binding is not strong and caller-proven;
  `record_result` carries `agent_uuid` (and `written_as` unless strong and
  caller-proven) only when its binding was not server-inferred (for example,
  when `client_session_id` was passed), because `outcome_event` signs nothing
  for a server-inferred binding.
- **Shared memory (`search_shared_memory`):** Returns a lean digest by default
  (pass both `response_mode="full"` and `include_details=true` to expand all
  rows, or read one entry with `knowledge(action="details", discovery_id=...)`).
  Results carry PostgreSQL `knowledge.discovery_edges` provenance
  (`superseded_by` + `replacement_state`, `corrected_by` / `active_corrections`,
  `annotations_incomplete` if lookup hit its budget, and `last_activity_days`
  for open entries untouched >60 days). `sync_state` is pull-based and skips KG
  lookup unless `include_memory_suggestions=true`; prefer explicit
  `search_shared_memory` calls.

Full parameter and field details live in
[`../dev/TOOL_REFERENCE.md`](../dev/TOOL_REFERENCE.md) and
[`skills/knowledge-graph/SKILL.md`](../../skills/knowledge-graph/SKILL.md).

## 4.4 Handle the policy response

```python
# Default receipt puts action/sub_action/reason at top level;
# compact envelope puts them under action_summary.
summary = result.get("action_summary") or result
# Policy/enforcement detail blocks appear only under response_mode="full".
raw = result.get("raw_governance", {})
recommendation = raw.get("policy_evaluation", {}).get("action")
if summary.get("action") == "pause":
    # Compatibility stop under enforce posture; raw["enforcement"]["applied"]
    # or self_recovery(action="check") confirms whether a hold was committed.
    handle_pause(summary.get("reason"), result.get("next_action"))
elif recommendation in {"pause", "reject"}:
    inspect_recommendation(result)  # observational default; no hold to recover
elif summary.get("sub_action") == "guide":
    adjust(summary.get("reason"))   # advisory; work may continue
```

The effective action (`action` or `action_summary.action`) is always `proceed`
or `pause`. `guide` arrives as `proceed` + `sub_action: "guide"`; `reject`
arrives as `pause` + `sub_action: "reject"` only under the opt-in `enforce`
posture. Under the default `observe` posture, inspect
`raw_governance.policy_evaluation.action` (with `response_mode="full"`) for the
raw recommendation and `raw_governance.enforcement.applied` for whether any
authority was exercised.

Treat the response as a policy affordance, not a moral judgment or outcome
label. For E/I/S/V fields, risk components, and maturity stages, see
[the EISV instrument](05-reading-the-signals.md#55-the-eisv-instrument).

## 4.5 Connect a client or resident

All connection routes (one-command install, direct MCP, stdio bridge, REST,
hosted connector, gateway) and lifecycle layers (governance plugin, host
adapter, Python SDK) are documented in
[Connecting a client](../integration/MCP_CLIENTS.md#routes).

---

[← Running the server](03-running-the-server.md) · [Manual index](README.md) · [Next: Reading the record →](05-reading-the-signals.md)
