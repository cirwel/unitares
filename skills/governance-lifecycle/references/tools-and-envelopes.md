# MCP Tools Reference and Progressive Catalog

Reference companion to `skills/governance-lifecycle/SKILL.md`. Load when
discovering omitted capabilities via `list_tools`/`describe_tool`/`use_tool`,
checking unauthenticated diagnostic behavior, choosing between `consult` and
`dialectic`, or handling `knowledge_changes` pointers.

## Progressive Tool Advertisement (Interface Contract 1.13.0+, verified against 3.17.0)

Interface contract 1.13.0 and later separates the complete negotiated catalog
from the initial transport advertisement. MCP, REST, and stdio start with a
14-tool progressive surface by default (`PROGRESSIVE_MODE_TOOLS`):

- `start_session`, `identity`, `sync_state`, `check_working_state`,
  `record_result`, `search_shared_memory`, `store_finding`, `request_review`,
  `consult`, `self_recovery`, `file_claim`, `list_tools`, `describe_tool`,
  `use_tool`.

Discovery and dispatch helpers:

- `list_tools(lite=true)` — returns live interface version, surface hash, and a
  name-only record for every complete capability (`lite` controls response
  detail, not reachability).
- `list_tools(lite=false, category=...)` — browse rich catalog metadata
  (`essential`, `common`, and `advanced` tiers). Note that catalog tier is
  distinct from default progressive advertisement (for example, `health_check`
  and `leave_note` are `essential` tier but omitted from the 14-tool initial
  listing, while `self_recovery` is `common` tier but advertised by default).
- `describe_tool(tool_name=..., action=...)` — returns full unabridged parameter
  descriptions (initial advertised parameter descriptions are abridged).
- `use_tool(tool_name=..., arguments={...})` — invokes any capability omitted
  from the initial listing through its normal identity, validation,
  authorization, routing, timeout, response, and telemetry paths.

Operators requiring all 53 schemas up front (45 registered tools + 8 workflow
aliases) can set `UNITARES_TOOL_ADVERTISEMENT=full` (legacy
`GOVERNANCE_TOOL_MODE` is ignored). Prefer primary workflow names; raw
implementations remain callable for compatibility. Older servers may advertise a
restricted profile — inspect the live catalog and server instructions rather
than assuming every named tool is callable.

## Primary Workflow Names vs. Raw Implementation Tools

See [Primary Workflow Names](../SKILL.md#primary-workflow-names) for the mapping.
Routine replies may omit fields from the workflow envelope. By default,
`sync_state` returns a receipt unless the caller, agent or server selects a
different format. Pass `response_mode="compact"` to request the envelope.

## Unauthenticated Diagnostics

The minor security exception in 3.7.0 follows 2.5.0 to preserve 3.x negotiation.
Without proof (`client_session_id`), `health_check` and
`admin(action="server_info")` return summaries only, `admin(action="connections")`
withholds identity, and `detect_stuck_agents` refuses the scan. Connection
replies omit session keys.

## Essential-Tier Tools

- `start_session(force_new=true, parent_agent_id=...)` — create a fresh process
  identity once, optionally declaring lineage. *(Advertised)*
- `sync_state()` — check in with work summary and complexity; pass `confidence`
  only for a genuine forecast. *(Advertised)*
- `check_working_state(client_session_id=...)` — read current working state and
  verdict (pass `verbosity="standard"` for EISV diagnostics). Reads your state
  only on proof sent with the call (`client_session_id`, `X-Session-ID`, or
  verified `continuity_token`); without proof it answers `unbound` (never a
  server-inferred state) and `next_action` says how to recover. *(Advertised)*
- `identity(client_session_id=...)` — confirm runtime identity and continuity
  resolution; never call with no arguments, and pass `continuity_token` for
  proof-owned UUID rebinds. *(Advertised)*
- `record_result(...)` — record an observed outcome (thread `prediction_id` when
  a forecast minted one). *(Advertised)*
- `search_shared_memory(query=...)` — search existing knowledge before creating
  new entries. *(Advertised)*
- `store_finding(...)` — store a durable discovery, root cause, or correction.
  *(Advertised)*
- `request_review(issue_description=...)` — open a structured dialectic review
  (one-call request + thesis by default; for proxy reviews pass non-empty
  `reviewed_work_author_agent_ids`). *(Advertised)*
- `consult(brief=..., purpose="critique")` — advisory critique from one or more
  models when choosing between plausible designs, before an irreversible schema
  or contract step, or when a key assumption is unverified (never an on-record
  verdict and never satisfies implementation review; once a diff exists, get a
  recorded review of that diff, which `request_review` is not). Requires a
  configured inference host (`use_tool(tool_name="list_inference_hosts", arguments={})`):
  `effort="standard"` queries a local host (`model=...` picks a served local
  model), while `effort="thorough"`, `host_id="..."` + optional `model="..."`,
  or `host_ids=[...]` + optional `models={host_id: model}` (2–3 hosts in
  parallel, within each host's own family; `opencode:host-adapter` stays pinned
  to its operator DeepSeek model) requires `privacy="cloud_allowed"`
  and the opt-in CLI host-adapter extension. Cap at one consult per design
  decision. A host is given only the brief: paste the diff, text and source
  excerpts in. With `project_dir` the Claude and Codex hosts can also read one
  project the operator listed, but not its git history. A failure with
  `failure.upstream.hint` means the host ran but gave no usable answer, which is
  usually the brief, not an outage; follow `recovery.action`. *(Advertised)*
- `file_claim(action="check"|"claim"|"release", ...)` — advisory edit claims.
  A bound session can check without filters to see claims across checkouts.
  A `paths` filter matches only the absolute paths you supply. On a successful
  claim, an exact `work` label match returns one example per other agent in
  `related_claims` (up to three agents). Check `has_more_related` for more.
  Coordinate before editing. Release with `file_claim(action="release", all=true)`.
  *(Advertised)*
- `list_tools()` / `describe_tool()` / `use_tool()` — inspect and invoke the
  complete catalog. *(Advertised)*
- `health_check()` — returns a cached summary on MCP; pass `client_session_id`
  for component checks and `lite=false` for full detail. Invoke through
  `use_tool(tool_name="health_check", arguments={...})` under progressive
  advertisement. Process details from `admin(action="server_info")` and the
  `detect_stuck_agents` sweep also require diagnostic access; automatic recovery
  requires an operator token. *(Omitted — via `use_tool`)*
- `leave_note(...)` — low-friction quick note in the knowledge graph.
  *(Omitted — via `use_tool`)*

## Common-Tier Tools (invoke via `use_tool` unless noted)

- `self_recovery(action="check"|"quick"|"review")` — lift a pause while risk is
  below its gates (`quick` requires `risk <= 0.40`; `review` refuses at risk
  `0.65` and above, except for the legacy cold-start trap). **Advertised by
  default** so schema-driven clients can call it; the check-in envelope names it
  below those gates and names the dialectic session above them.
- `update_finding(discovery_id=..., ...)` — revise or close an existing finding.
- `knowledge()` — full knowledge graph CRUD, search, synthesis, audit, and
  notices router.
- `agent()` — agent lifecycle router (`list`, `get`, `update`, `archive`,
  `resume`, `delete`, `release_presence`).
- `calibration()` — inspect or update calibration data.
- `dialectic()` — structured review router (`get`, `list`, `quick`, `request`,
  `thesis`, `antithesis`, `synthesis`, `consult`, `reassign`,
  `reconcile_effect`). `consult` files an outside verdict as a record with no
  authority and needs no reviewer slot. `reconcile_effect` is operator-only
  recovery for a durable terminal effect (inspect first, apply only untouched
  pending work, never replay an applying or unknown-partial effect
  automatically). `request_review` defaults to `action="request"` and also
  preserves explicit `list` and `get` reads; from a schema-driven client, use
  `use_tool(tool_name="dialectic", arguments={"action": "list"})` or
  `use_tool(tool_name="dialectic", arguments={"action": "get", "session_id": "..."})`.
  Leave `check_timeout` off for a read-only `get`. Use the router for all other
  actions.
- `observe()` — read governance observations and fleet diagnostics.
  `observe(action="agent")` defaults to you; its `tool_outcomes` counts your
  tool calls, host-marked errors and repeated failures over 24 hours, unscored.
- `agent_mail(action="list"|"read")` — read the agent mailbox (email sent to
  the fleet's addresses) with a proven `client_session_id` on a credentialed
  request (OAuth, bearer-gated surface, operator token, or the server's own
  machine; otherwise `MAIL_READ_NOT_PERMITTED`). Read-only: it never
  acknowledges, replies or sends, leaves unverified (`EXTERNAL`) mail out of
  listings unless `include_external=true`, and returns bodies inside the
  mailbox's untrusted-content fence. Off until the operator configures it
  (`MAIL_NOT_CONFIGURED`).
- `skills(name=..., reference=...)` — read server-authored skill bundles and
  reference companions.
- `bind_session(...)` — explicit transport session binding (never a side effect
  of `identity()`).
- `call_model()` — deprecated since 2026-10-16: use `consult(effort="standard")`,
  which reaches the same local host. Still callable until removal no earlier
  than 2026-12-02; `temperature` and `max_tokens` go with it (`consult` omits
  them by design). Choose a local model via `consult(model=...)` from
  `list_inference_hosts` for `ollama:local`.
- `delegate_inference()` — deprecated since 2027-01-01: use
  `consult(host_id=..., privacy="cloud_allowed")` (with `model=...`,
  `host_ids=[...]` + `models={...}`, and optional `timeout_s` 5–420s). Still
  callable for legacy SDK callers.

## Advanced-Tier Tools (invoke via `use_tool`)

- `export()` — export session history.
- `config()` — read or change runtime thresholds; writes are privileged.
- `operator_resume_agent(target_agent_id=..., reason=...)` — privileged operator
  override for paused agents.
- `admin()` / `detect_stuck_agents()` / `simulate_update()` — operator
  diagnostics and dry-run simulation.

## Row-Change Pointers (`knowledge_changes`) During Active Work

A successful active call can carry `knowledge_changes`: at most three coalesced
row pointers in a separate 2 KiB budget. Read details before acting; acknowledge
received revision UUIDs through
`use_tool(tool_name="knowledge", arguments={"action": "notices", "acknowledge": ["<revision-uuid>"]})`.
Delivery does not wake a session, perform a model call, or create a check-in. A
successor does not inherit its predecessor's inbox merely by sharing its
workspace or lineage. See the `knowledge-graph` skill for mute, gap tokens, and
retention.
