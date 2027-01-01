# UNITARES public interface contract

**Current contract:** `unitares.interface-contract.v1`, version `5.0.0`

UNITARES is MCP-native, but the integration boundary is a set of capabilities,
not one transport. Every transport negotiates the same complete catalog, while
the initial schema advertisement is progressive by default:

- Streamable HTTP MCP at `/mcp/`
- REST discovery at `GET /v1/tools`
- local stdio discovery

The checked-in [`interface-contract.v1.json`](interface-contract.v1.json) is the
machine-readable complete contract. A live client negotiates the same contract by
calling `list_tools(lite=true)` and reading `interface_contract`; no repository
tag lookup or private server import is required. Its `surface_sha256` changes
whenever the ordered capability records change. CI compares that artifact with
the live catalog. Each `input_schema_sha256` is taken over the catalog schema,
and that schema is what every transport advertises byte for byte. FastMCP
derives a schema of its own from each tool's typed wrapper, and that derivation
drops bounds, concrete defaults and `$defs` (finding F12 of the 2026-09-12
tool-surface audit: before 2026-09-11 a `/mcp/` client saw 106 defaults as
`null` and no bound on `delegate_inference.timeout_s`), so the `/mcp/`
registrar replaces it with the catalog schema after registration
(`src/tool_registration.py`, `_advertise_catalog_schema`). Dispatch validation
is unchanged: the wrapper's argument model still decides what the transport
accepts, and the handler's Pydantic model enforces the advertised bounds.
`tests/test_mcp_schema_parity.py` diffs the mounted listing against the
catalog per tool and per property. The generated-title policy is the one step
still applied per listing, so that it stays reversible.
`scripts/diagnostics/tool_surface_cost.py --surface mcp` measures the final
local MCP listing and `--surface catalog` the source layer; the two agree, and
a gap between them is a finding rather than an expected difference. Neither
command is a probe of a deployed peer.

## What v1 guarantees

Each capability record gives one public name, its canonical implementation,
its kind, and its name on each transport. A `workflow_alias` is a
first-class public spelling such as `start_session` or `sync_state`; a
`canonical_tool` is the underlying registered tool. Both are dispatched by the
same server authority.

A contract capability is:

1. present in the complete `list_tools(lite=true)` negotiation index;
2. accepted by the common dispatcher, directly when advertised or through
   `use_tool`; and
3. described from the same source input schema through `describe_tool` and,
   under full advertisement, every transport listing.

The `federation.lifecycle` section also names the product-facing lifecycle
capabilities and their success, refusal and failure envelopes. Inspect the
tool payload (on REST, the inner `result`) for `refused: true` **first**.
This stops the operation even when `success` is true or absent. Use `status`
and the supplied recovery guidance. Never mint a replacement automatically.

Successful lifecycle calls carry `success`, `tool`, and `next_action`.
Optional state, risk, recovery, memory and raw-governance fields may be
omitted when they have nothing to say. The contract leaves other diagnostic
fields open to change. A checkpoint-only
acknowledgement keeps `next_action` as neutral evidence-handling guidance; it
does not supply a new assessment or operational policy decision. The one
exception is opt-in and listed under `success_envelope.opt_in_omissions`:
`sync_state(response_mode='receipt')` omits a routine check-in's cadence
`next_action`, and its absence means "keep the standard check-in cadence".

The contract deliberately does **not** imply that a
client host installs lifecycle hooks, forwards edit or stop events, schedules
check-ins, or honors a returned policy action outside UNITARES-governed writes.
Those are host-integration capabilities, documented separately in the
[routes table](integration/MCP_CLIENTS.md#routes).

### Policy recommendation and actuation

The check-in response distinguishes inference from authority:

- `policy_evaluation.action` is the unmodified EISV/risk/CIRS policy
  recommendation;
- `decision.action` is the effective directive projected for the client; and
- `enforcement` reports `posture`, `recommended_action`, `effective_action`,
  and whether a lifecycle effect was actually `applied`.

`UNITARES_POLICY_ACTUATION=observe` is the default. A recommended pause then
projects to `proceed` / `guide`, carries `enforcement.applied=false`, and
creates no pause token or write gate. `UNITARES_POLICY_ACTUATION=enforce`
preserves the compatibility circuit breaker. This setting is deployment-owned,
not a request parameter. Authentication, authorization, archive state, and
existing durable pauses are outside this policy resolver and remain enforced
in both postures; a loop cooldown refuses check-ins only under `enforce`.
The MCP `instructions` string states which posture the server started with
("Here it is off." or "Here it is on."), and states neither when the value is
invalid. [STOP_PATHS.md](STOP_PATHS.md), generated from `src/stop_paths.py`,
lists every mechanism that can stop an agent and what each does under each
posture.

These are additive diagnostic fields within the existing normalized envelope;
the capability catalog and input schemas do not change, so the interface
contract version and digests do not move.

### Thorough consultation failover

The closed vocabulary for `skipped[].reason` includes `disabled`, `unconfigured`,
`cooldown`, `excluded_family`, `egress`, and `insufficient_budget`. During
`consult` failover, `insufficient_budget` means the host is available but its
full attempt would exceed the remaining budget. The scan continues in the
operator's order. It adds skips only when it finds a host to try, and records
a single `failover` hop from the failed host to that next attempt.

## Core workflow and advanced capabilities

The [capability guide](CAPABILITIES_AND_DEPLOYMENT.md) presents identity,
claims/evidence, review, outcomes, and reconstruction as the core reading path.
These are conceptual groupings of existing operations, not new tool names,
permission levels, installation modes, or changes to this versioned contract.
The existing `essential`, `common`, and `advanced` discovery tiers remain
unchanged. A listed tool is dispatchable, but successful execution still
depends on storage, identity/authorization, and any configured inference or
reviewer services. Tool counts alone establish none of those conditions.

## Complete catalog, progressive advertisement, and compatibility

Since interface release 1.13.0 the contract distinguishes capability identity
from initial advertisement. Every registered-and-mounted public tool, including
primary workflow aliases, remains in the complete catalog. By default MCP,
REST, and stdio advertise a small workflow surface plus `list_tools`,
`describe_tool`, and `use_tool`; schema-driven clients discover an omitted name,
inspect it, then invoke it through `use_tool`. The gateway runs the target's
normal identity, validation, authorization, timeout, response, and
telemetry paths. `UNITARES_TOOL_ADVERTISEMENT=full` advertises every schema up
front. Legacy `GOVERNANCE_TOOL_MODE` values are ignored. Existing action
authorization and identity gates remain in force. Both settings are operator
configuration, so the MCP `instructions` string that agents receive at
initialize does not name them; this section is where they are documented. That
string stays within 1,400 UTF-8 bytes in either mode because clients truncate
it. It is not part of the capability contract: neither `surface_sha256` nor
any `input_schema_sha256` covers it, so rewording it moves no contract digest.

The retained `mode` contract field always reports `full`, because it describes
the complete capability set. All advertisement modes produce the same surface
hash. The separate `advertisement` block declares the default, the full-mode
environment switch, and the progressive entrypoints. `list_tools(lite=true)`
is the compact name index of the complete catalog: each capability appears once as
`{"name": "..."}` beside the interface summary, without descriptions,
categories, signatures, workflows, or relationship copies. `lite` controls
response detail, not capability availability. Use `lite=false` to browse rich
metadata; category and tier filters narrow either view, and `describe_tool`
provides one capability's parameters on demand.

Raw implementation names remain discoverable and callable so existing clients
can upgrade independently. Prefer primary workflow names for normalized
lifecycle responses. Specialized raw operations remain first-class where their
parameters or behavior differ. Consolidated routers expose their action
parameters through `describe_tool(tool_name=..., action=...)`.

Adding a compatible capability increments the contract version. Renaming,
removing, or changing the meaning of an existing capability requires a new
major negotiated interface release or an explicit deprecation window.
The 3.7.0 entry documents a security exception for diagnostic access.
The document schema family changes only when the contract document’s shape breaks
compatibility, as distinguished below. Raw implementation
names may remain callable for compatibility even when the preferred workflow
alias is the documented integration name.

The two identifiers serve different jobs:

- `unitares.interface-contract.v1` is the schema family. Its `v1` changes only
  for a breaking change to the contract document's shape.
- `version` (the current value is in the header above) is the negotiated
  interface release. Compatible additions
  advance it without forcing clients to learn a new schema family (1.2.0,
  2026-09-07: `observe` and `describe_tool` declare parameters their handlers
  already read; 1.3.0, 2026-09-08: `describe_tool` takes `action` and answers
  for one action of a consolidated router, and `dialectic` drops the `vote`
  parameter, which named an action the router does not route and which no
  handler read; 1.4.0, 2026-09-08: parameter *descriptions* are advertised
  abridged to their first sentence, with the full text served by
  `describe_tool`; 1.5.0: `search_shared_memory` drops 14 unused parameters
  belonging to other actions, while search's type, severity and provenance
  options remain and appear in action-specific discovery; 1.6.0: one complete
  catalog on every transport, as the section above describes; 1.7.0,
  2026-09-12: `cirs_protocol`'s `action` description names which sub-action
  each protocol routes, adding the `list` and `status` it had omitted.
  Description-only: one digest moves and no parameter name, type, default or
  requiredness changes; 1.8.0, 2026-09-13: `cirs_protocol` declares the 24
  parameters its selectable protocol handlers read, which the MCP argument
  model had dropped before dispatch, and `limit` advertises the handlers'
  default of 50 in place of null, which the middleware had delivered to
  `int()` and so failed every query action through dispatch. No advertised
  parameter is removed or renamed; the one retyped, `limit`, stops admitting a
  null that never worked; and again only that digest moves.
  REST and in-process callers that sent these previously undeclared keys with
  the wrong type or an explicit null now get a validation error, and string
  booleans are parsed rather than read as truthy, as 1.2.0 did for
  `observe`'s `include_calibration`; 1.9.0, 2026-09-13: `complexity` and
  `confidence` on `process_agent_update`, `simulate_update` and `sync_state`
  advertise what the server actually accepts. Their 0-1 bound had been emitted
  as Pydantic `ge`/`le`, which no client validator reads, so 99 was advertised
  as legal; it is now `minimum`/`maximum`. Their string branch had allowed any
  string; it is now a regex of numeric strings in [0, 1]. `sync_state`'s
  `complexity` also lists the named levels its normalizer accepts. Only the
  advertised schema changes: acceptance, refusal and every validation error,
  down to its location, are unchanged on every transport; three digests move;
  1.11.0, 2026-09-13: `knowledge` and `search_shared_memory` declare
  `agent_id_filter`, the search handler's preferred author filter. It takes
  precedence over the retained `agent_id` filter and is disclosed by
  `describe_tool(tool_name="knowledge", action="search")`.
  `search_knowledge_graph` also records its clarified filter description, so
  three input digests and the surface digest move. This release follows 1.10.0's
  `list_tools` wire correction; 1.12.0, 2026-09-19: `dialectic` declares
  `judgment_formed` on `antithesis` and `synthesis`. Unlike 1.10.0 and 1.11.0,
  which advertised parameters the handler already read, this is new behavior: a
  reviewer that could not form a judgment passes `judgment_formed: false`, and
  the server records an abstention without claiming or changing reviewer-slot
  ownership rather than filing a binding rejection with no reasoning behind it.
  The slot is open only when no reviewer was already assigned. The default is true,
  so omitting it is the prior behavior exactly and no existing caller changes;
  nothing is removed or renamed, and one input digest and the surface digest
  move; 1.13.0, 2026-09-20: `use_tool` is added and capability negotiation is
  separated from the default progressive transport advertisement. The complete
  catalog and its hashes remain transport-neutral, while operators can restore
  the up-front full listing with `UNITARES_TOOL_ADVERTISEMENT=full`; 1.14.0,
  2026-09-24: `agent` gains `action="release_presence"`, which releases the
  caller's own presence lease at a clean exit so a successor can declare it as
  parent right away. Nothing is removed or renamed; `agent`'s input digest and
  the surface digest move; 1.15.0, 2026-09-24: `get_governance_metrics` and
  `check_working_state` declare `verbosity`, which the handler already read;
  undeclared, `/mcp/` dropped it, so the `standard` tier was unreachable there.
  `verbosity` overrides `lite` when set. Existing inputs that behave
  differently: validated routes (`/mcp/` and REST `check_working_state`) refuse
  an off-list `verbosity` such as `"Standard"` that they used to ignore; an
  explicit `lite: null` gets the default (`minimal`, previously `full`); and on
  REST `get_governance_metrics`, the one unvalidated route, a string the schema
  reads as false, such as `"no"` or `"0"`, gets `full` (previously `minimal`),
  as every validated route already did. Both input digests and the surface
  digest move; 1.16.0, 2026-09-25: the `skills` `name` description says a bare
  call returns an index without content, which is what the handler now
  returns; no parameter changes, and `skills`' input digest and the surface
  digest move;
  1.17.0, 2026-09-25, numbered after 1.16.0 (#2435): the
  progressive `tools/list` shrinks from 44,199 to 40,455 bytes.
  `search_shared_memory` stops advertising six fields only other `knowledge`
  actions read (`offset`, `epoch_scope`, `scope`, `evidence_ids`,
  `verification_basis`, `decision_standard`); search never read them, and
  `knowledge` keeps all six. The EISV field contract rides once on the
  advertised surface, on `check_working_state`; `sync_state` and
  `record_result` point at `describe_tool(tool_name='check_working_state')`,
  and `describe_tool`'s full view of either still appends the contract.
  Identity briefs, several alias parameter texts and six leaked model
  docstrings (`inputSchema.description`) are shortened or corrected. Nothing
  callable is removed or renamed; many input digests and the surface digest
  move; 1.18.0, 2026-09-26: `delegate_inference.host_id` accepts a third
  value, `antigravity:host-adapter`; the default stays `claude:host-adapter`,
  nothing is removed or renamed, and the input digests of `delegate_inference`
  and `list_inference_hosts` and the surface digest move;
  1.19.0, 2026-09-26, numbered after 1.18.0 (#2470): parameter
  descriptions only. `include_state` on
  `get_governance_metrics` and `check_working_state` says it is retained for
  compatibility and has no effect (the handler no longer requests the nested
  state, which surfaced only when state interpretation failed); `verbosity`
  says what `standard` holds (bare EISV, coherence and risk; the verdict, basin
  and mode with their meanings; guidance) instead of EISV meanings it never
  carried; and the `response_mode` description of `process_agent_update`
  and `sync_state` names the degraded-identity and warnings triggers that make
  `auto` resolve to mirror (its advertised brief is unchanged). Nothing is
  added, removed, retyped or renamed; the two metrics input digests and the
  surface digest move;
  1.20.0, 2026-09-26, numbered after 1.19.0 (#2472): `update_finding` declares
  `closure_class` and `closure_evidence`, with the `knowledge` router's
  descriptions. The server now stores both, and migration 071 lets a
  classified finding move to `archived` and `cold`; until now `/mcp/` dropped
  them from an `update_finding` call, and only `knowledge(action='update')`
  carried them to the handler. Descriptions that lagged their handlers are
  corrected: `knowledge`'s `discovery_type` says store defaults it to `note`
  (it said "Required"), promote to `insight`, update retypes and search
  filters, and on `update_finding` it says an omitted type keeps the stored
  one; `closure_class` says a class may also be set alone on a finding that is
  already closed, and `closure_evidence` states its 8 KiB bound; `observe`'s
  `target_agent_id` names the `audit_events` and `outcome_evidence` filters
  and says they match the stored agent_id exactly without resolving labels (a
  UUID for most agents; some audit writers are stored by name), `until` names
  `outcome_evidence`, and `agent_ids` names the `anomalies` and `aggregate`
  scope; `dialectic`'s `issue_description` names `action=quick`. Nothing is
  removed, retyped or renamed; the input digests of
  `update_finding`, `knowledge`, `observe`, `dialectic` and
  `request_review`, and the surface digest, move;
  1.21.0, 2026-09-26, numbered after 1.20.0
  (#2489): tool descriptions only. `check_working_state` and
  `get_governance_metrics` no longer promise that a binding the server merely
  inferred returns that agent's real state marked
  `identity_assurance.caller_proven=false`: no pre-onboard self-read binds to
  one any more (the sticky transport binding is not consulted for a read, and
  an `agent_uuid` argument or a UUID `X-Agent-Id` header is not read proof),
  so such a read is unbound, and both texts name the proof that reads your own
  state (your `client_session_id`, an `X-Session-ID` header, or a verified
  `continuity_token`). `get_governance_metrics` no longer offers an explicit
  `agent_id` as a way to be sure the reading is yours: `/mcp/` does not
  declare `agent_id` and drops it, and it proves nothing about the caller.
  Both texts say where it names the agent to read: `check_working_state`
  through `use_tool` or REST, and `get_governance_metrics` through `/mcp/`'s
  `use_tool`, unless the caller is bound as a different agent, which is
  refused (`identity_mismatch`); `get_governance_metrics` over REST answers it
  for any caller. `check_working_state` marks such a reading
  `caller_proven=false` on an inferred session. `identity`'s description
  names `client_session_id` in the call that sets a display name. No
  parameter is added, removed, retyped or renamed, and no input digest or the
  surface digest moves;
  1.22.0, 2026-09-27, numbered after 1.21.0 (#2490):
  `knowledge` and `search_shared_memory` declare `sort_by` (`relevance` or
  `created_at`), `created_after` and `created_before` for search, which
  `search_knowledge_graph` declared without any handler reading them; its
  `sort_by` default moves from `created_at` to unset (read as `relevance`), and its
  never-implemented `score` and `related_count` values are refused. The
  default order is unchanged. `search_shared_memory` advertises shorter briefs
  for nine existing search parameters to stay inside the progressive-surface
  ratchet; their full descriptions are unchanged. The three input digests and
  the surface digest move;
  1.23.0, 2026-09-27, numbered after 1.22.0 (#2517): `agent(action='archive')`
  and `agent(action='delete')` act only on the agent named in `agent_id`.
  Behavior that changes for existing inputs: a call with no `agent_id` (or a
  blank one) is refused with `TARGET_AGENT_REQUIRED` where it used to act on
  the caller's own agent, because dispatch wrote the session's id in; a UUID
  no agent holds is refused with `TARGET_AGENT_NOT_FOUND` where it used to
  fall back to the caller; and an `agent_id` that is not a UUID (a label,
  public id or legacy non-UUID key) is refused with
  `TARGET_AGENT_UUID_REQUIRED` where it used to select the first cached holder
  (public ids are shared by most identities that carry one). The legacy
  `archive_agent` and `delete_agent` names follow; `get`, `update`, `resume`
  and `release_presence` are unchanged. `agent`'s `agent_id` description says
  it is the target's UUID, required for archive and delete, and names who get,
  resume and update default to, and `describe_tool`'s lite view of archive and
  delete lists `agent_id` (and delete's `confirm`) as required at call time.
  No parameter is added, removed, retyped or renamed; `agent`'s input digest
  and the surface digest move;
  1.24.0, 2026-09-28, numbered after 1.23.0 (#2532): `dialectic` gains `action="consult"`, which files an outside
  verdict on any session as a transcript record with no authority. It needs
  no reviewer slot, never advances a phase, never counts as a verdict, and
  never refreshes the session's liveness clock. The route documented for an
  outside consult (an antithesis with `reviewer_kind='external_consult'`)
  required the reviewer slot, which the orchestrated reviewer takes within
  about a minute. Nothing is removed, retyped or renamed; the input digests
  of `dialectic` and `request_review`, and the surface digest, move;
  1.25.0, 2026-09-28, numbered after 1.24.0 (#2564): `knowledge` and
  `search_shared_memory` declare `recency_half_life_days` for search, an
  opt-in recency weight that is off by default; two advertised briefs are
  shortened to stay inside the progressive-surface ratchet. The `knowledge`
  and `search_shared_memory` input digests and the surface digest move;
  1.26.0, 2026-09-28, numbered after 1.25.0 (#2564): parameter descriptions
  only. `call_model`'s `provider` says `ollama` is the configured local
  endpoint (an OpenAI-compatible server, Ollama by default) and `hf` the
  Hugging Face router, and its `model` names `UNITARES_MODEL_ID`, because
  the local endpoint setting can now name a server other than Ollama. No value is added, removed or renamed, and the
  default is unchanged; `call_model`'s input digest and the surface digest
  move;
  1.27.0, 2026-10-03: parameter descriptions only. `knowledge` says a supplied
  `details` replaces the stored details; `search_shared_memory`'s `agent_id`,
  `status` and `query` describe search filters; `sync_state`'s `complexity`
  no longer advertises a `{value, scale}` object the MCP schema cannot carry;
  `delegate_inference`'s `timeout_s` notes client timeouts. The input digests
  of `search_shared_memory` and `delegate_inference` and the surface digest
  move;
  1.28.0, 2026-10-05: authorization only. `agent`'s `archive`, `resume` and
  `delete` act on the caller's own agent, or on any agent when the request
  carries a valid `X-Unitares-Operator` token; a bound session or bearer API
  key alone now gets `LIFECYCLE_NOT_OWNER_OR_OPERATOR` where it used to
  succeed. `operator_resume_agent` keys on the same token; a self-claimed
  `operator` label or tag no longer counts, and `operator` is a server-granted
  tag. Nothing is added, removed, retyped or renamed, and no digest moves: the
  version alone records the behavior change;
  1.29.0, 2026-10-06: output only. `list_process_bindings` rows carry
  `client_session_ref`, an opaque reference keyed per server process, in
  place of the `client_session_id` each process onboarded with, and
  `admin(action='debug_context')` shows session-cache keys as references
  and the uuid prefix index only as a count. A `client_session_id` is a bearer
  credential, and both surfaces could name other agents' sessions. No input
  schema changes, so no digest moves;
  1.30.0, 2026-10-06: authorization of outputs. Under strict identity,
  `identity()` returns `client_session_id: null` and no `continuity_token`,
  with `credentials_withheld: {basis, hint}`, when the call was matched to
  the agent only by inference (an onboard pin or transport fingerprint), and
  the minting tool refuses such a resume with `status: resume_proof_required`. A
  mint, a session the caller sent, a continuity token or UDS attestation for
  the agent, or an operator token still receives them. No input schema
  changes, so no digest moves;
  1.31.0, 2026-10-06: the stable `client_session_id` that `onboard` and
  `identity` return is `agent-{uuid12}-{tag}`, keyed with the server's
  continuity key, in place of `agent-{uuid12}`. Callers that store and echo
  it are unaffected. A legacy `agent-{uuid12}` id is refused by default
  (`UNITARES_LEGACY_SESSION_IDS` = `refuse` | `log` | `accept`) with
  `stable_session_id_rejected`, and a verified continuity token naming the
  agent converts to the keyed id. No input schema changes, so no digest
  moves;
  1.32.0, 2026-10-11: `observe(action="agent")`, output and target
  resolution. `target_agent_id` resolves the identifier
  `agent(action="list")` prints for an agent whose UUID it withholds
  (`{public_agent_id}_{uuid8}`, or the `agent-redacted` digest); those
  answered not-found before. A caller that is neither the operator nor the
  observed agent receives that identifier in `agent_id`, with
  `uuid_redacted: true`, where it used to receive the UUID. Resolution order
  is UUID, server-composed listed identifier, then alias; an alias names its
  one live holder ahead of archived or deleted ones, and a target naming more
  than one agent is refused with `AMBIGUOUS_TARGET` where the first matching
  registry row used to be returned. Only the long description of `target_agent_id`
  changes, which is outside every input digest, so no digest moves;
  1.33.0, 2026-10-13: `search_shared_memory`, output only. A `lean` or
  `compact` search called with `limit` above 3 lists the results after the
  three digests under `more_results`, one row each (`discovery_id`, `type`,
  `status`, a summary bounded at 100 characters), up to 17 rows inside a
  2,000-byte budget of their own, and reports their number as
  `state_summary.more_results_shown`. A search with no `limit`, or a `limit`
  of 3 or less, returns what it did before, and the `full` tier is
  unchanged. Only the long description of `limit` changes, which is outside
  every input digest, so no digest moves).

Every `input_schema_sha256` moved in 1.4.0 without a single parameter name,
type, default or requiredness changing: descriptions live inside the hashed
schema. In 1.5.0, clients pinning hashes should re-pin against the current
catalog. `UNITARES_TOOL_SCHEMA_FIELD_DESCRIPTIONS=full` restores authored
descriptions; `UNITARES_TOOL_SCHEMA_PROPERTY_TITLES=keep` restores generated
titles. Neither switch restores parameters removed in later releases or
guarantees an older digest. The default title policy applies on each MCP
listing as well as to the catalog. Titles are annotations, so that part
preserves validation; schema fingerprints still change.

The 14 fields removed from `search_shared_memory` are `closure_class`,
`closure_evidence`, `confidence`, `dry_run`, `include_response_chain`,
`including_cold`, `length`, `max_chain_depth`, `memory_context`, `min_members`,
`top_n`, `topic`, `use_llm`, and `use_model`. They belong to other knowledge
actions and had no effect on search. Calls using those fields should use the
corresponding action of `knowledge`; clients should stop sending them on the
search alias. The router retains them. Search's `discovery_type`, `severity`,
and `include_provenance` are deliberately retained after checking the parser,
not inferred absent from the older `ACTION_FIELDS` map.

The MCP argument model silently discards undeclared fields on this alias;
removal does not promise a validation error. Removing a field that search
actually reads would therefore silently change results. Tests cover both
retained filters and discarded controls. Clients generating bindings from
the advertised schema should regenerate them for this release.

A consolidated router advertises the union of every action's parameters,
because the wire schema must be flat: the MCP wrapper builds a tool's argument
model from top-level properties, so a per-action `oneOf` would not survive
registration. That union is the contract. Which of those parameters each
action uses is declared alongside them, as `ACTION_FIELDS` on the router's
parameter model, and `describe_tool(tool_name=..., action=...)` serves it. The
narrowed schema is a description of one call, not a second contract: the wire
still accepts and ignores the parameters of other actions.

Core currently supports `mcp>=1.26.0,<3.0.0`, but CI exercises only the 2.x
major: every lane but `mcp-newest` installs under `constraints.txt`, whose
`mcp` pin is a 2.x release, and the blocking `mcp-newest` lane resolves the
newest in-range version, which is 2.x as well. A client
should negotiate the UNITARES contract above rather than infer compatibility
from its locally installed MCP package version.

For an output or description change, prepare the release files in one command
from the repository root (choose the next version deliberately):

```bash
python3 scripts/dev/prepare_interface_release.py --version 1.34.0 \
  --slug describe-output --summary "Describe the observable change."
```

Use `--dry-run` to preview destinations and skills citing affected files. The
command bumps the source version with a dated note, regenerates the artifact,
adds a release-entry stub here and writes a changelog fragment. It refuses an
existing fragment or a nonadvancing version and restores the original files if
generation fails. Finish the compatibility/digest/client-action prose, re-check
the listed skills, then explicitly stamp them with a named verifier. It never
certifies skills on your behalf. Commit all release files with the actual fix.

To regenerate only the artifact from the repository root:

```bash
python3 -m src.interface_contract > docs/interface-contract.v1.json
```

Then run `tests/test_interface_contract.py` and the normal repository test gate.

## 1.34.0 (2026-10-13)

Imported memory search/get previews are bounded to 2 KiB UTF-8 and disclose unreviewed status and creation age.

Search and agent-scoped get retain full stored bodies but cap imported inline
`details` at 2,048 UTF-8 bytes. Oversized rows report `details_truncated`, original
`details_length` (characters), `details_bytes`, `has_more_details`, and a
`details_retrieval` argument object for `knowledge(action="details")`. Its explicit
paged read is unchanged. Native findings and governed promotions are unchanged.

Imported rows carry `imported_memory` with `trust="unreviewed"`, `age_days`
(or null for an unreadable timestamp) and `age_basis="created_at"`. This age is
KG row age, not source-file age or time since verification. Routine sync/status
updates do not reset it. Digest and additional-result rows retain the marker
inside their existing byte budgets, so fewer rows may fit. No ranking or
retention policy changes.

The knowledge include_details description changes the knowledge schema digest;
search_shared_memory retains its brief description and digest. Clients should
follow `details_retrieval` to read long imported evidence instead of assuming
inline content is complete. No arguments are removed or retyped.

## 1.35.0 (2026-10-13)

Add bounded replayable knowledge notices for proven active sessions

`knowledge(action="notices")` adds optional `acknowledge` (at most three
revision UUIDs), `acknowledge_gap` (one gap UUID) and `muted` (boolean).
The knowledge schema digest changes; no existing argument is removed.
The action requires a caller-proven process binding and never accepts another
recipient from an argument. Reads replay; exact acknowledgements cannot erase
newer revisions or another process's pending notice.

Successful active tool responses may carry `knowledge_changes`: at most three
coalesced row pointers under a separate 2,048-byte UTF-8 budget. Existing base
response budgets still apply before this optional field. Each pointer names a
row, revision, kind, changed fields and details arguments. If `_response_size`
exists, its measurement includes this field. No background/model work is started.
Typed refusals and errors pass through without notices.

Recipients are the row owner (on updates) and exact `notify-agent-<UUID>` tags.
A removed mention revokes its pending pointer. Process identity, not a display
name or predecessor, owns an inbox. The delivery backlog keeps at most 100
rows for seven days; lazy trimming reports a stable `gap_token`. Intermediate
changes to one row deliberately coalesce. Read details before acting, acknowledge
only received revisions, and rescan before acknowledging a gap. Muting suppresses
automatic display without granting authority or changing KG status/content.

Migration 074 couples pointers to canonical-table commits for both KG backends.
No historical events are backfilled. Writer attribution is not inferred from
ownership: this version exposes no actor field because system mutation paths do
not consistently carry a proven writer. The current shared KG permits unbound
row reads; delivery still joins the current row and checks current recipient
membership. A future row-ACL feature must extend both details and notice checks.
No credentials, permission checks or scientific instruments are changed.

## 1.35.1 (2026-10-13)

`knowledge(action="notices")` now returns one MCP text-content item containing
the JSON notice response. Previously its success path nested the content list,
causing the gateway to stringify the Python representation into `result` instead
of exposing `notices`, `muted`, `has_more`, and acknowledgement guidance.

This corrects the 1.35.0 output contract without changing inputs, permissions,
or notice delivery. Schema digests do not move. Clients can read the documented
JSON fields directly after the server upgrade; no request changes are needed.

## 1.36.0 (2026-10-13)

`consult` accepts optional `host_id` for the five existing advisory hosts.
HTTP hosts (`ollama:local`, `hf:router`) require standard effort; the three CLI
adapters require thorough effort. External hosts require `cloud_allowed`.
Pinned calls reject `allow_degraded=true` and never try another peer or local
fallback. The compact request receipt and text-free audit include the selected
host; existing full diagnostics retain the actual route. Selecting the caller's
own family is permitted for advice and never grants governed-review authority.

Discovery lists `consult` in `accepts_host_id_from` for all five hosts. Raw tool
contracts and default recommendations remain compatible. `consult`'s input
schema digest and the aggregate surface hash change; callers omitting `host_id`
retain automatic routing and need no request changes. Refresh cached schemas
to use explicit selection.

Full consultation failures retain a bounded, unvalidated adapter-output excerpt
for the caller, excluded from audit storage. HF HTTP 401/402/429 failures now
feed the existing bounded auth/quota cooldown; discovery reports the observed
unavailability, without a model or billing probe. These output/description fixes
change no raw-tool input schemas.

## 1.37.0 (2026-10-14)

Infer omitted consult effort from a selected host and explain aggregate token usage in full diagnostics.

For `consult`, omitted `effort` becomes thorough for an explicitly selected CLI
host, otherwise standard. An explicit value is never overwritten; incompatible
host/effort pairs still fail before dispatch. Privacy, pinning, failover and
advisory authority are unchanged. The compact request receipt and audit show
the resolved effort.

The `effort` input retains its string enum and optionality but no longer
advertises an unconditional standard default. Descriptions state the
conditional default. Only the `consult` input digest and aggregate surface hash
move; refresh cached schemas and omit effort to use inference. Existing calls
with a matching explicit effort, and automatic calls with no host, keep their
behavior. Null remains outside the advertised effort schema.

Full consultation diagnostics add `tokens_used_note` when a token aggregate is
present. It explains provider-specific counting and zero-as-unreported behavior.
Counts, pricing and EISV accounting are unchanged. Compact responses and the
durable audit do not include this explanatory text. Full failure diagnostics
also retain the backend message, bounded to 500 characters and excluded from
compact responses and audit storage; the facade summary and failure semantics
remain unchanged.

## 1.38.0 (2026-10-14)

KG search, get and details reads expose character offsets into appended resolution notes without changing stored claims or ranking.

Output-only compatible addition to knowledge search, agent-scoped get and
details. A record with recognizable dated `Resolution notes (...)` blocks in its
full details carries `resolution_notes={source: "details_text", count,
first_offset, latest_offset}`. Offsets count Unicode characters, matching the
existing details pagination, and refer to the full stored text before any
preview or imported-content truncation. Records without such blocks are unchanged.
The metadata survives canonical lean search, the friendly search digests and
`more_results`; a response-level `resolution_notes_hint` explains the read route.
The existing 3,000-byte digest and 2,000-byte extra-row budgets still apply.

Clients may call `knowledge(action="details", discovery_id=..., offset=...)`
at `latest_offset` to read the last block or `first_offset` to inspect the history.
The details read returns fresh locations: replacing text can invalidate an earlier
offset. The locations are parsed from text, not authenticated update receipts;
the last note may be administrative, and no claim of truth, current policy or
note-author identity is implied. No excerpts are substituted for original claims.
Stored content, identity, authority, ranking, input schemas and schema digests
are unchanged. Existing clients may ignore the added fields; no schema refresh
is needed to keep using existing inputs.

## 1.39.0 (2026-10-14)

The default/explicit `lean` response from `search_shared_memory` omits the optional
`response_options` tier ladder and repeated write recipes in `next_action`.
`discovery_retrieval_options` keeps `current_tier`, `open_one`, and, when present,
`requested_tier` and `details_omitted_by`. Serialization diagnostics and all-inline
coaching remain in `compact`; `full` retains the canonical response. Confidence,
degradation and imported-memory caveats, lifecycle markers, correction pointers,
and attribution keep their existing semantics and budgets.

Under byte pressure, the full-mode hint may shrink to its executable call while
preserving the expansion route. This also reserves room for the existing
attribution-omitted marker after lean coaching is removed. Result summaries,
ranking, storage and write behavior are unchanged. The digest and extra-row
budgets remain 3 KB and 2 KB.

This is output shaping within fields already optional under response budgeting;
input schemas and schema digests are unchanged. Clients must tolerate absent
optional coaching and should use the structured result count and retrieval tier.
Request `compact` for serialization diagnostics or `full` for canonical fields.

## 1.40.0 (2026-10-14)

`list_inference_hosts` now defaults `include_unconfigured` to `false` in the
advertised schema, handler, registry and both Python SDK clients. Omitted
arguments list configured hosts only, including when `provider_kind` filters
the result. Configured hosts remain
listed during outages or quota/auth cooldowns; callers must inspect `available`
and `cooldown` before selecting a host.

Explicit `include_unconfigured=true` retains the complete registered inventory.
`describe_inference_host` still accepts any registered host ID, and the static
host enums remain unchanged. No adapter or invocation capability is removed.
The discovery description and intent map now explain these distinctions.

The `list_inference_hosts` input-schema digest and aggregate surface digest
change; output envelope shapes and other input-schema digests are unchanged.
Clients relying on omission to return every registered host must send
`include_unconfigured=true`. Refresh cached schemas so clients do not inject
the previous `true` default. Older Python SDK clients serialize `true` on
omission; upgrade or explicitly pass `include_unconfigured=False` to request
configured hosts only. Explicit `false` and `true` retain their existing behavior.

## 1.41.0 (2026-10-15)

`consult` and `delegate_inference` take `host_id` as a bounded string (1 to 128
characters) instead of an enum. The handler checks it at runtime: `consult`
accepts the hosts it can route (`ollama:local`, `hf:router` and the three
host adapters), and `delegate_inference` keeps its registry check on
`accepts_host_id_from`. Every id accepted before is still accepted; an unknown
id is refused with the valid ids.

`consult`'s thorough lane takes its host order from the `consult.thorough` job
in the operator's inference hosts file, or claude, codex, antigravity when no
job is set, which is the order the per-family peer table gave. Results:

- `family` (compact and full) names the served host's model family, and the
  audit record's route carries it.
- `skipped` lists the hosts passed over before the one that served, in order,
  each with a reason code and a sentence. See [Thorough consultation failover](#thorough-consultation-failover)
  for the current closed set of reason codes. `skipped` appears only when a host
  was skipped and is omitted for `privacy="local"`.
- New refusals: `INFERENCE_CONFIG_INVALID` (the hosts file does not load; the
  standard lane still answers from an endpoint that classifies local, and refuses
  the Hugging Face route and an external endpoint with
  `INFERENCE_HOST_UNAVAILABLE`), `CONSULT_NO_ELIGIBLE_HOST` (every host in the
  job was skipped; with `allow_degraded=true` the call answers locally
  instead, contacting no thorough host), `CONSULT_HOST_NOT_IN_JOB` and
  `CONSULT_HOST_DISABLED` for a pinned host. All are recorded.

`list_inference_hosts` and `describe_inference_host` report each host's
`family` (added in the step 1 change, recorded here).

Compatibility: additive for callers. A client that cached the old enum will
still send valid ids. Schema digests move for `consult` and
`delegate_inference` (the `host_id` property lost its enum); no other digest
moves. Client action: none required; read `skipped` and `family` where useful.

## 1.42.0 (2026-10-16)

call_model is deprecated in favour of consult(effort='standard'), which reaches the same local host; it stays callable and is still the only way to set model, temperature or max_tokens on an HTTP host. Descriptions and recovery hints stop recommending it, and describe_tool returns a deprecation block. Nothing is added, removed, retyped or renamed.

Affected outputs: `describe_tool(tool_name='call_model')` gains a `deprecation`
block (`deprecated_since` 2026-10-16, `superseded_by` consult, `migration`);
`list_tools` keeps listing `call_model`, now with `deprecated: true` and
`superseded_by: consult`, because a deprecated name the deployment still exposes
stays in the negotiation index. The descriptions of `call_model`, `consult`,
`delegate_inference`, `list_inference_hosts`, `describe_inference_host` and
`dialectic`, and the recovery hints of `delegate_inference`'s missing-extension
refusal and the dialectic LLM failure, now point at `consult`. Each server call
of the old name logs `deprecated_tool_called`.

Compatibility: every existing `call_model` call works unchanged, and
`accepts_host_id_from` still lists it for the HTTP hosts. No input schema
changes, so no input digest or the surface digest moves. Removal is not
scheduled: it waits on the gateway intent classifier and the knowledge-graph
stale-entry check moving off the handler, and on `consult` taking model and
sampling controls or a further operator decision. Client action: use
`consult(brief=..., effort='standard')`; a client that needs `model`,
`temperature` or `max_tokens` on an HTTP host keeps calling `call_model` and
should say so with `leave_note`. Model selection on a CLI host stays on
`delegate_inference`.

## 1.43.0 (2026-10-16)

call_model's deprecation states its removal window: no earlier than 2026-12-02, and its model, temperature and max_tokens controls for HTTP hosts retire with it rather than moving onto consult. Descriptions and the describe_tool migration text say so. Nothing is added, removed, retyped or renamed.

Affected outputs: the `migration` text of `describe_tool(tool_name='call_model')`
and the descriptions of `call_model` and `consult` now state the removal
window and that the raw controls retire with the tool. The decision, delegated
by the operator, keeps `consult` bounded as the advisory facade designs it
(`docs/proposals/active/consult-advisory-facade-v1.md`, amended 2026-10-16).

Compatibility: every `call_model` call still works until the removal. No input
schema changes, so no input digest or the surface digest moves. The removal
itself will be a breaking change taken under this deprecation window, no
earlier than 2026-12-02, after the pre-registered 2026-12-01 read. Client
action: move to `consult(brief=..., effort='standard')` before then. A client
that depends on `model`, `temperature` or `max_tokens` on an HTTP host should
say so with `leave_note` before that date.

## 1.44.0 (2026-10-17)

Queryless KG listings and check-in memory suggestions omit unpromoted imported memory by default; listings report imported_omitted with a hint, authority_mode='all' or an imported-memory tag filter still reads the lane, and query search is unchanged.

Affected outputs: a `knowledge(action=search)` / `search_shared_memory` call
with no `query` may now return fewer rows. When it left imported memory out it
adds `imported_omitted` (a count of rows skipped while filling the page) and
`imported_omitted_hint`, both lifted into the lean digest's `state_summary`.
Check-in `relevant_discoveries` and `_mirror_kg_results` no longer include
unpromoted imported memory. Promoted governed claims and channel messages are
unaffected; query search is unchanged.

Compatibility: no parameter name, type, default or requiredness changes. A
client that listed imported rows by sweeping open work sees them omitted and
gets them back with `authority_mode="all"` or an imported-memory tag filter.
Schema digests move for `knowledge`, `search_knowledge_graph` and
`search_shared_memory` (the `authority_mode` description); no other digest
moves. Client action: none required; read `imported_omitted` where useful.

## 1.45.0 (2026-10-17)

Output and description changes from the 2026-10-16 agent-experience dogfood
read (`docs/evaluations/ax-dogfood/read-2026-10-16.md`). Nothing is added,
removed, retyped or renamed.

- **`search_shared_memory` output.** The `lean` and `compact` tiers now list
  the results after the three digests under `more_results` when `limit` is
  unset, with the same rows, 17-row cap and 2,000-byte budget as before. A
  `limit` of 3 or less omits them; an explicit `limit` above 3 behaves as in
  1.33.0. When the shown digests carry more than one `relevance_basis`,
  `state_summary.relevance_note` says the scores are not comparable and that
  list order is the ranking.
- **Response hints.** A server-written hint that named
  `knowledge(action=..., ...)` (`next_action`,
  `discovery_retrieval_options.open_one`, `raw_governance_hint`,
  `resolution_notes_hint` and the other lifted search notes) now names
  `use_tool(tool_name='knowledge', arguments={...})`. The router is not on the
  progressive surface, and `use_tool` is reachable on every surface, as
  `update_finding` hints have been since they moved to `use_tool`. The
  `next_action` of a finding alias called with an explicit other action
  reports what ran as "the knowledge router's '<action>' action" rather than
  as a call, so the rewrite cannot present a route the caller never took.
- **Descriptions.** `store_finding`'s field descriptions drop router wording
  ("for action=store or promote", "action=search", "S22 H5 provenance") and
  `discovery_type` lists every value in its brief. The knowledge router's
  `response_to` description lists the valid `response_type` values.
  `search_shared_memory`'s `include_details` brief names the `use_tool`
  route.

**Compatibility.** A client that relied on a no-`limit` lean search returning
exactly three digests should pass `limit=3`. A client that parses hint text
for `knowledge(` should read the `use_tool` form; the call it names is the same
read.

**Schema digests.** `search_shared_memory`, `store_finding` and `knowledge`
move (descriptions only); `surface_sha256` moves with them.

**Client action.** None required beyond the compatibility notes above.

## 1.46.0 (2026-10-17)

Imported-memory classification keys only on source-<provider>-memory tags; the bare topic words memory-sync, memory-import, imported-memory and source-memory no longer mark a row imported_context.

Affected outputs: the `authority` block on knowledge search, get and details
rows (`tier`, `trust`, `ranking_multiplier`), the `imported_memory` marker,
and everything keyed on that tier: the close-contest down-rank, queryless
listing omission (1.44.0), check-in suggestion filtering, and the lane-filter
test. A row whose only memory-related tag is one of those four words now
classifies as `native_finding`. Rows tagged `source-<provider>-memory` are
unchanged. In the live graph on 2026-10-17, four rows carried a bare word:
three native writes that were misclassified, and one import that also carried
`source-claude-memory`.

Compatibility: no parameter or schema change, so no digest moves. A writer
that marked imports with a bare word alone must use `source-<provider>-memory`.
None is known; the repository's own writers and the memory sync use the
source pattern. Client action: none.

## 1.47.0 (2026-10-17)

Dialectic review requests accept requester-declared author-agent UUIDs and
recuse those authors from independent reviewer selection, assignment, and
verdict paths. Terminal decisions also bind their runtime mutation to a
durable resolution-effect record, with explicit operator recovery for an
interrupted effect. `request_review` and `dialectic(action="request")` accept
`reviewed_work_author_agent_ids`, a bounded list of canonical registered-agent
UUIDs. The server records the declaration with `authorship_verified: false` and
returns its status as `reviewed_work_authorship`; omission remains
`not_supplied`, while an explicit empty list is refused.

The declaration only removes authority. Declared authors cannot be selected,
claim an open slot, be assigned or reassigned, or supply the independent
antithesis/synthesis verdict. A malformed stored declaration fails closed for
independent assignment. Explicit self-review remains represented as self-review
and never becomes independent merely because the marker is absent or malformed.

Accepted thesis, antithesis, and synthesis messages advance a monotonic durable
`transcript_revision`; the message, next phase and synthesis round commit in one
transaction. Reviewer reassignment likewise binds the prior reviewer and
revision while committing its audit message. A terminal decision
compare-and-sets the exact phase, reviewer, and revision on which it was
computed. If another worker appends a message or changes the reviewer first,
the stale message or terminal decision is refused and the caller must reload. A
BEAM `saga_in_flight` response is also an authoritative contention result; it
never opens a concurrent Python terminal writer. A deterministic post-claim
frontier refusal releases that request's reserved saga immediately. Ambiguous
reviewer-claim responses fail closed rather than treating a same-identity
readback as proof that this request won the claim.

`dialectic(action="reconcile_effect")` is operator-only. Its default
`effect_disposition="inspect"` is read-only. `apply_pending` may claim and apply
an untouched pending effect. An `applying` effect is never replayed
automatically: after confirming its worker stopped, the operator fences that
exact owner token with `mark_uncertain`, inspects and repairs live state, then
uses `mark_applied` with a reason and the exact `effect_updated_at` returned by
that inspect. The timestamp is a compare-and-set version: a changed record is
refused even when its state is still `unknown_partial`. Repeating an
already-applied acknowledgement is idempotent and emits no second downstream
signal. The durable effect row is authoritative; outcome, calibration and
lifecycle telemetry after application are best-effort and cannot make an
applied effect replayable.

Operators can enumerate every non-applied row without mutating it with
`python3 scripts/ops/dialectic_resolution_effects.py`; the state-specific
procedure and the limits of `mark_applied` are documented in
`docs/operations/dialectic-resolution-effects.md`.

Exact-token pause expiry and resolution resume both lock the two durable
status copies with the identity metadata. TTL expiry has a narrower repair
path of its own: matching `active` copies are authoritative, and an exact-token
`active`/`paused` split may be normalized because expiry carries no dialectic
conditions or verdict effects. Matching active copies clear any stale string
`paused_at` under an observed-token fence; a different token refuses when a
durable paused copy exists. Unrelated status, terminal status, or a missing
durable agent still refuses without mutation and reports that operator
reconciliation is required.

An elapsed pause TTL is eligibility for that durable transition, not proof it
committed. State reads therefore keep `write_gate.writes_held=true` until the
resume succeeds and expose `expiry_eligible=true` separately; a gated write may
start or retry expiry but remains refused and must be resubmitted after the
pause lifts.

Compatibility: additive for callers that omit the authorship field or never
use the recovery action, and deliberately restrictive only when a requester
declares a conflict. Existing dialectic calls retain their action and parameter
meanings. Migrations 075, 077, and 078 are hard deployment prerequisites for
this server version: Python session reads and terminal writes use the
durable-effect table, transcript frontier, and resolution-saga generation, and
the Python client selects the distinct frontier-required
`/v2/dialectic/resolve-with-effect` route whenever BEAM resolution is enabled.
An older service returns 404 before Python falls back to its own guarded writer;
it cannot accept and ignore the revision as an unknown JSON field.
NULL-to-reviewer claims likewise use a distinct guarded BEAM route. The BEAM
service retains its v1 resolution endpoints for protocol compatibility and
offline diagnosis, not as an online old-Python rollback guarantee.
Before applying the migrations, block dialectic traffic and stop/drain both old
writer runtimes; then apply 075/077/078, start new Python and new BEAM, verify
both revisions, and restore traffic. A pre-078 lease plane is below the
rollback floor after migration 078 removes the permanent same-payload
uniqueness constraint it assumes. Old Python is also below the online rollback
floor because its maintenance writers do not bind the saga generation; any
rollback keeps dialectic traffic and both liveness sweepers quiesced until the
generation-aware Python/BEAM pair is restored. The
`request_review` input digest moves from
`4beb141a8d9f85f811e249c7ab7a2a2f7bc2fc859a2269e80654e68f0807c7a3` to
`df7154d376086bb0af83bfcaee7e0e48d5821f347d9efce60d9487bfd7ba8e84`;
the `dialectic` input digest moves from
`246dcb660edf3c967844d3f0f7b24665030757e0278065ff123241e46f1b0b50` to
`958b4c233a91937c83e555761aff659b71f04c0ffc6f9f5daba488ffddfc9e28`.
The full-surface digest moves from
`b4e12f036620def817aa7e7cc5f28918b4987e80a5f12c8d2a8edc8e401e4b88` to
`56ffafc140a6f92d248be154354f1467b17684d92a0419257f78b80ac82316f6`.
Client action: proxy requesters should pass every known UNITARES author UUID;
ordinary self-filed review requests require no change. Operators should use
`reconcile_effect` only after reading the returned state and recovery guidance,
and must echo the inspected `effect_updated_at` when using `mark_applied`.

## 1.48.0 (2026-10-17)

`store_finding` accepts an optional `response_to`
(`{discovery_id, response_type}`), the typed link `knowledge(action='store')`
already takes, with the same validation: a malformed link or an unknown
`response_type` is refused rather than stored unthreaded. Its description
lists the nine `response_type` values. The `store_finding` and
`update_finding` acknowledgements lift the record's link as
`state_summary.response_to`; a record without one carries no such field.
Item 5 of the 2026-10-16 agent-experience dogfood read: a linked finding no
longer needs `describe_tool` plus `use_tool(tool_name='knowledge', ...)`.

**Compatibility.** Additive: an optional parameter on an existing alias.
Calls without it are unchanged.

**Schema digests.** `store_finding` moves (one added optional property);
`surface_sha256` moves with it.

**Client action.** None. A client that links findings through
`use_tool(tool_name='knowledge', arguments={'action': 'store', ...})` may call
`store_finding(..., response_to=...)` instead.

## 1.49.0 (2026-10-17)

Authorization only. `agent(action="resume")` on a paused agent now needs a
valid `X-Unitares-Operator` token; the agent itself gets
`PAUSE_SELF_RESUME_REFUSED`, with the paused-write `recovery` block, where it
used to succeed. Resuming from `waiting_input`, unsticking an active agent and
every operator-token call are unchanged. Nothing is added, removed, retyped or
renamed, and the description that says the rule is outside every input schema,
so no input digest moves. Client action: a paused agent follows the refusal's
`recovery` block (`self_recovery(action='check')`, its dialectic review, an
operator, or the pause's expiry) instead of calling `resume` on itself.

## 1.50.0 (2026-10-17)

search_knowledge_graph's discovery_type filter description lists the values search accepts, generated from DiscoveryType plus topic_rollup, and its tool description stops hand-listing a drifted set that named an invalid answer type. Nothing is added, removed, retyped or renamed.

- **Affected:** `search_knowledge_graph`'s `discovery_type` parameter
  description (was "Filter by type") and its tool description's
  VALID ENUM VALUES block and example comment, which listed `answer`
  (rejected) and omitted most accepted types.
- **Compatibility:** description-only. Accepted values, validation and the
  `bug` → `bug_found` normalization are unchanged.
- **Schema digests:** `search_knowledge_graph` moves (its parameter
  description changed); no other capability's digest moves.
- **Client action:** none. A client that copied the old list should read the
  parameter description instead.

## 1.51.0 (2026-10-18)

`consult` accepts an optional `host_ids`: a council of 2 or 3 distinct CLI
hosts (`claude:host-adapter`, `codex:host-adapter`,
`antigravity:host-adapter`) asked the same brief in parallel. Each member is
an ordinary pinned consultation: the same route postconditions, its own
`consultation_id`, audit record and `hash_key`, and no failover. The records
carry a shared `council_id`. The result (`unitares.consultation_council.v1`)
lists the members side by side under `members`, with `answered` and `asked`;
nothing combines, ranks or votes on the answers.

- **Affected:** `consult`'s input schema (one added optional property, and
  the `effort` default, which becomes `thorough` when `host_ids` is set) and
  its tool description.
- **Compatibility:** additive. A call without `host_ids` is unchanged. A
  council needs `privacy='cloud_allowed'`, `effort='thorough'` (the default)
  and `allow_degraded=false`, and cannot be combined with `host_id`; any
  other combination, a size outside 2 or 3, a repeated host or a non-CLI host
  is refused before any host is contacted, and is not recorded. A member the
  operator's `consult.thorough` job excludes or switches off fails alone and
  is recorded. The call succeeds with `status` `completed` or `partial` when
  at least one member answered, and fails with `CONSULT_COUNCIL_FAILED`
  when none did.
- **Schema digests:** `consult` moves; `surface_sha256` moves with it.
- **Client action:** none. A client that wants several families' advice
  can make one `consult(host_ids=[...], privacy='cloud_allowed')` call
  instead of one call per host.

## 1.52.0 (2026-10-18)

Corrections to the 1.51.0 council (`consult(host_ids=...)`), from an
adversarial review after it merged.

- **Affected:**
  - `consult`'s `host_ids` schema loses its size bounds (2 to 3 items, 1 to
    128 characters each). A wrong size now reaches the handler's
    `INVALID_CONSULT_COUNCIL` refusal, which lists the valid hosts. It used
    to fail schema validation with a generic `PARAMETER_ERROR` that also
    blamed `effort`'s default.
  - `host_ids` sent as JSON text (REST, `use_tool`) is parsed into a list.
    `/mcp/` already did this. On REST and `use_tool`, a lone host id becomes
    a one-item list, which the handler refuses with the valid hosts. `/mcp/`
    refuses a bare string as a parameter error, because its advertised schema
    has no string branch.
  - The `host_ids` brief names the `cloud_allowed` requirement, and the
    `effort` brief covers `host_ids`.
  - `CONSULT_COUNCIL_FAILED` reports `validation_error` when every member
    was refused for a validation reason, such as a host outside the
    operator's job. Otherwise it reports `system_error`, as before.
  - Council records are written once the whole council returns. When a
    council is cancelled:
    - a member that had already answered is recorded as `cancelled` without
      hashes, because its answer and hash key never reached the caller;
    - a member already refused or failed keeps that outcome, also without
      hashes;
    - a member still running is recorded as `cancelled`.
  - A council's hosts-file refusal no longer suggests standard effort, which
    a council cannot use.
- **Compatibility:** additive or corrective. Every call 1.51.0 accepted is
  still accepted. Calls with the wrong size are still refused, now with the
  council's own code.
- **Schema digests:** `consult` moves; `surface_sha256` moves with it.
- **Client action:** none. The Python SDK's `consult()` gains `host_ids`, and
  `ConsultResult` gains `council_id`, `answered`, `asked` and `members`.
  Before this release the SDK dropped every council answer.

## 1.53.0 (2026-10-18)

`delegate_inference` answers inside a ~60s per-tool client timeout by
default (#2285).

- **Affected:**
  - `timeout_s` defaults to 45 (was 240). Many MCP clients give one tool
    call about 60s; the client in #2285 did. A client that gives up first
    sees a bare transport error, with no `orchestrator_execution_id` to
    reconcile the child by. 45s leaves about 15s for host resolution, the
    spawn request and the response, so by default the structured
    `DELEGATED_INFERENCE_TIMEOUT` reaches the caller.
  - The tool's own work ends within `timeout_s` + 10s. That is one
    wall-clock deadline: host resolution, the codex lane's sandbox probe, the
    spawn request, each await and the bookkeeping after the answer (provider-cooldown writes, Energy
    accounting) are clipped to the time left before it rather than adding
    their own timeouts on top. Bookkeeping that cannot finish by then
    completes in the background, and the response names it in
    `accounting_deferred` (`inference.accounting_deferred` on success,
    alongside the complete answer and execution id; the failure details on
    a failure). The field is absent when nothing was deferred. A deferred
    provider-cooldown write still reports `provider_unavailable` with its
    `reason` and `cooldown_recorded: false`, so `consult` fails over on a
    usage-limit or logged-out answer whether or not the record finished.
    An orchestrator that accepts the child and then stalls the await now
    yields `DELEGATED_INFERENCE_TIMEOUT` with the execution id by that
    deadline (it used to wait out the window plus 15s of HTTP grace, and an
    await that timed out in transit reported `DELEGATED_INFERENCE_FAILED`).
    The default call ends by 55s, 5s inside a 60s client budget.
  - Failures that may leave a child running add `timeout_s` (the window
    this call waited) and `orchestrator_backstop_s` (`timeout_s` + 30, when
    the orchestrator stops the child itself). The recovery action names
    that deadline, and on a timeout says a retry may raise `timeout_s` only
    under the client's own per-tool timeout.
  - The `timeout_s` description and the tool description say all of this.
- **Compatibility:** every call 1.52.0 accepted is still accepted, and an
  explicit `timeout_s` up to 420 is honoured unchanged, for clients that
  wait longer (the Python SDK sends its own `timeout_s` and sizes its
  transport timeout to it). A caller that omitted `timeout_s` and relied on
  240s now waits 45s; on a slow child it gets the structured timeout with
  the execution id instead of an answer.
- **Schema digests:** `delegate_inference` moves; `surface_sha256` moves
  with it.
- **Client action:** none for callers on a ~60s client. A caller whose
  client waits longer and wants the old window passes `timeout_s`
  explicitly. `consult(effort='thorough')` keeps its own 240s attempt and is
  unchanged.

## 1.54.0 (2026-10-19)

Default search now looks at archived and cold rows when it would otherwise
come back short (KG decision `2026-09-29T04:11:58.480600+00:00`, proposal 1).

- **Affected:**
  - `search_shared_memory` / `knowledge(action='search')` with a query: when
    the first pass finds fewer than 3 active rows (fewer than `limit`, if
    `limit` is smaller), the same retrieval runs again with archived and cold
    rows included. Rows the first pass hid by status are appended after every
    active row, up to `limit`. Each carries
    `retrieval_tier: "archived_cold_fallback"`, and their reported similarity,
    rerank and RRF scores are multiplied by 0.5.
  - The response gains `archived_cold_fallback` (`used`, `primary_count`,
    `added`, `statuses_searched`, `threshold`, `score_penalty`, `note`) when
    the second pass added rows, or `archived_cold_fallback_error` when it
    did not: it failed, it ran past what the first pass left of the
    search's 15-second budget (less 3 seconds kept for building the
    response), or it was skipped because that remainder was shorter than
    the first pass took. The first page is returned in every case. The
    lean and compact tiers lift the counts into
    `state_summary.archived_cold_fallback`, the error into
    `state_summary.archived_cold_fallback_error`, and carry
    `retrieval_tier` on each digest row.
  - With `synthesize=true`, the local-model synthesis call is bounded by the
    same budget: its timeout is what retrieval left, less 6 seconds, at
    most 30. With under 2 seconds of that it is skipped and
    `_synthesis_note` says so; the results are returned either way.
  - `include_archived` and `include_cold` sent as the string `"false"` now
    mean false. They used to be read raw, so `"false"` switched the filter off.
- **Compatibility:** additive. An explicit `include_archived=false` or
  `include_cold=false` keeps that status out of the second pass; both false
  turns it off. Queryless listings (tag, type, severity or agent polls) and
  searches with an explicit `status` filter are unchanged, so a poller is
  never handed an old row as new. A search that already returns 3 or more
  active rows makes the same backend calls as before; a shorter one makes
  the first pass's calls up to twice.
- **Schema digests:** none move. `search_shared_memory`'s tool description
  now says a short query search also reads archived and cold rows; the tool
  description is outside every input digest.
- **Client action:** none. A client that treats every result as current
  should check `retrieval_tier` or `status` before relying on a row.

## 1.55.0 (2026-10-20)

- **What changed:** the server names no local model by default. With
  `UNITARES_MODEL_ID` unset, a local-route `call_model` or `consult` with
  `model='auto'` is refused with the new code `MODEL_NOT_CONFIGURED` before
  any request; auto routing that allows cloud falls back to Hugging Face
  when `HF_TOKEN` is set. `list_inference_hosts` reports `ollama:local` with
  an empty `models` list. `call_model`'s `model` description and tool
  description no longer name `gemma4:latest` as a default.
- **Compatibility:** an install that relied on the implicit
  `gemma4:latest` loses its local model until it sets `UNITARES_MODEL_ID`
  (setting it to `gemma4:latest` restores the old behaviour). A call that
  passes an explicit `model` is unchanged. No capability, parameter name,
  type, default or requiredness changed.
- **Schema digests:** `call_model`'s `input_schema_sha256` and the surface
  digest move, because the `model` parameter description is inside the
  hashed schema.
- **Client action:** a client that treated `MODEL_PROVIDER_UNAVAILABLE` as
  the only "no model" answer should also handle `MODEL_NOT_CONFIGURED`.

## 1.56.0 (2026-10-21)

- **What changed:** `consult` gains an optional `model` input (operator
  decision 2026-10-21: the agent picks the local model). It applies to the
  standard lane only and names a model the configured endpoint serves;
  naming one pins the call to that endpoint (no Hugging Face fallback)
  without changing the caller's privacy: `privacy='local'` still requires
  the endpoint to classify local, and `cloud_allowed` may reach an external
  one. `list_inference_hosts` now
  reports the endpoint's served models (`GET {base}/models`, cached 30 s)
  for `ollama:local` while it is reachable, and the configured default
  otherwise. Without `model`, a call uses `UNITARES_MODEL_ID`, else the
  endpoint's only served model, else is refused with `MODEL_NOT_CONFIGURED`.
  The dialectic reviewers (in-process and agent), the local resident runner
  and the internal lane still need a named model (`UNITARES_MODEL_ID`): they
  record the configured model as provenance, so they take none from the
  endpoint. Their refusal names only the operator's fix.
- **New refusals:** `MODEL_NOT_SERVED` (the endpoint lists models and the
  chosen one is not among them; the recovery names the served models) and
  `INVALID_CONSULT_MODEL` (`model` with `effort='thorough'`, a council, or
  `host_id='hf:router'`).
- **Compatibility:** additive. A call without `model` routes as before.
  `consult` still takes no sampling controls; `call_model`'s
  `temperature` and `max_tokens` still retire with that tool.
- **Schema digests:** `consult`'s input digest and the surface digest move.
  `consult`'s and `call_model`'s tool descriptions change; they are outside
  the input digests.
- **Client action:** none required. To choose a model, read `models` on
  `ollama:local` from `list_inference_hosts` and pass one as `model`.

## 1.56.1 (2026-10-23)

Automatic local model selection requires an explicitly configured endpoint; fresh installs stay model-free.

- **Behavior:** when neither the caller nor `UNITARES_MODEL_ID` names a model,
  sole-model discovery requires an explicitly configured `UNITARES_MODEL_BASE_URL`.
  Unconfigured installs return `MODEL_NOT_CONFIGURED` without probing for a default.
- **Compatibility:** explicit agent model picks, configured defaults, privacy
  classification and opt-in consultation degradation retain their behavior.
  An install relying on incidental discovery must explicitly set the endpoint.
- **Descriptions:** the full `consult.model` description, registry notes and
  refusal recovery explain the explicit endpoint requirement.
- **Schema digests:** input and surface hashes are unchanged. The advertised
  brief schema is unchanged; only its full explanatory description changes.
- **Client action:** choose a model per call, set `UNITARES_MODEL_ID`, or explicitly
  configure the endpoint to permit its sole-model default.

## 2.0.0 (2026-10-23)

Omitted inference hosts follow explicit deployment policy or an unambiguous eligible host; no vendor is selected by default. Workspace diagnostics check the server installation without discovering desktop clients or assuming a development checkout.

This is a major negotiated interface release because omitted-host requests
can now select a different host or refuse where the old default selected a
particular vendor, and workspace diagnostics report unperformed checks as
`null` instead of implying success. The document shape is unchanged, so its
schema remains `unitares.interface-contract.v1`. No tool or argument is removed.

- **Affected:** `delegate_inference.host_id` defaults to `null` (unselected),
  replacing `claude:host-adapter`. The Python async and sync SDKs leave an
  omitted host out of the request. `consult(effort='thorough')` also stops
  using a built-in vendor preference order when no host is supplied.
- **Selection:** an explicit `host_id` is retained. Otherwise the operator’s
  `UNITARES_INFERENCE_HOSTS_FILE` may define `jobs.consult.thorough.prefer`.
  Raw delegation chooses the first supported, enabled entry and makes one
  attempt; it does not silently retry another provider. Thorough consultation
  retains the configured job’s failover policy, eligible-peer checks and
  caller-family exclusion. Without a preference, automatic selection requires
  exactly one enabled, configured and available eligible host (a peer of another
  family for thorough consultation). Merely naming a host in config does not
  authorize its use.
- **Compatibility:** explicit host pins and `consult(host_ids=[...])` councils
  retain their existing validation, membership, privacy, authentication,
  enablement, provenance and egress rules. Standard local consultation is
  unchanged. Old SDKs that send their historical default as an explicit
  `host_id` keep making that pinned request; upgraded SDKs no longer add it.
  An ambiguous omitted-host request (several eligible hosts and no
  preference) now reports `INFERENCE_HOST_SELECTION_REQUIRED` for delegation,
  or `CONSULT_HOST_SELECTION_REQUIRED` for thorough consultation. When no host
  is eligible at all, as on a default install, delegation reports
  `INFERENCE_HOST_UNAVAILABLE` with `reason: no_eligible_host`, and thorough
  consultation reports `CONSULT_NO_ELIGIBLE_HOST` (with `reason:
  extension_not_configured` when the server has no orchestrator extension). A
  configured preference is an order, not an availability check: its first
  enabled, permitted host is attempted, and if that host cannot serve the
  call, its own failure is returned (for example `INFERENCE_HOST_UNAVAILABLE`
  with `reason: extension_not_configured`). Only a preference whose every
  entry is switched off or excluded yields the no-eligible-host refusal.
  Consultation uses a standard local fallback only when the caller permits
  degradation; none of these choices creates a metered default.
- **Client/operator action:** to preserve a fixed provider, pass `host_id`
  explicitly. To delegate selection, install an explicit preference order
  before upgrading, or provision only one eligible host. Inspect
  `list_inference_hosts` and the refusal’s recovery details when selection is
  unresolved. A caller expecting the old omitted-host behavior must migrate;
  this is not a claim of unchanged behavior for those calls.
- **Workspace diagnostics:** `get_workspace_health` and
  `admin(action='workspace_health')` check installed dependencies and server
  module availability. They no longer probe desktop client configurations or
  require checkout documents. Default `mcp_status.clients` is `{}`,
  `cursor_servers` and `claude_desktop_servers` are `[]`, and both
  `configured_count` and legacy `active_count` are `0`. These counts describe
  distinct configured server names, not running servers. Client configuration
  and workspace-file checks require paths supplied to the Python embedding
  helpers; the MCP tools do not expose file-path arguments.
- **Workspace response compatibility:** existing response blocks remain, but
  unsupported checks are `null`: `security.exposed_secrets`,
  `security.api_keys_secured`, `workspace_status.scripts_executable`,
  `workspace_status.mcp_servers_responding`,
  `documentation_coherence.server_counts_match`, and
  `documentation_coherence.paths_current`. The default
  `documentation_coherence.file_references_valid` is also `null` because no
  files were requested. Client and documentation checks report
  `status='not_requested'`; security reports `status='not_assessed'`. Clients
  must accept these unknown/unrequested states and empty client lists rather
  than interpret them as failed checks or proof that no clients are installed.
  `health='healthy'` means the requested installation checks passed; use
  `health_check` for running server subsystem health.
- **Schema digests:** only `delegate_inference`’s input-schema digest changes,
  together with `surface_sha256`. `consult`’s schema digest is unchanged;
  its routing change is recorded in the negotiated release. Hash-pinning
  clients should inspect the new schema and refresh that pin.

## 2.1.0 (2026-10-23)

Knowledge details adds bounded response-chain depth, limit, and offset controls
with deterministic pagination.

- **What changed:** `knowledge(action="details")` now advertises
  `max_chain_depth` (1-32, default 10), `response_chain_limit` (1-200,
  default 100), and `response_chain_offset` (0-10,000, default 0). AGE
  traversal deduplicates discoveries, orders them by minimum depth and id,
  applies the requested page, and runs under a two-second database statement
  timeout.
- **Compatibility:** ordinary details reads are unchanged. Existing
  `include_response_chain=true` calls keep depth 10 by default and now return
  at most 100 discoveries. Explicit depths outside 1-32, limits above 200, and
  offsets above 10,000 are intentionally rejected by schema validation;
  direct storage callers are clamped defensively.
- **Schema digests:** `knowledge` and its complete-catalog surface digest move
  because the public input schema gains two fields and bounds the existing
  depth field.
- **Client action:** the response reports `has_more`, `next_offset`, and
  `truncated`. Clients should advance `response_chain_offset` while `has_more`
  is true, using pages no larger than 200. `truncated=true` means additional
  rows exist beyond the maximum permitted starting offset.

## 2.2.0 (2026-10-26)

Onboard accepts an optional declaration of the vendor session an identity is
minted in, and the timeline roster reports it without the workspace path.

- **What changed:** `onboard` (and its `start_session` alias) advertises an
  optional `host_session` object, `{harness, session_id, workspace?}`. On a
  freshly minted identity the server validates it and stores it once as
  `metadata.host_session` (`unitares.host_session.v1`, `source:
  caller_declared`). `GET /v1/timeline` agents gain `host_session`:
  `{harness, session_id, resumable}` or `null`. `resumable` means a workspace
  was recorded; the path itself is not served.
- **Compatibility:** the field is optional and descriptive. It never resolves,
  recovers, binds or deduplicates identity, a resume does not overwrite it, and
  a malformed value is logged and ignored, never refused. Existing onboard
  calls and timeline readers are unchanged apart from the new key.
- **Schema digests:** `onboard` and `start_session` move, and with them the
  complete-catalog surface digest, because their input schema gains one
  optional field.
- **Client action:** none required. Harness adapters that know the vendor's
  own session id may send it at onboard
  (`docs/proposals/active/portal-hub-v0.md`, milestone H0).

## 2.3.0 (2026-10-26)

Expose opt-in compact dialectic reads and executable duplicate-session recovery.

`dialectic` advertises the optional `fields="compact"|"full"` selector for
`get` and `list`. The default and explicit full views retain their existing
shape. Get's compact view omits transcript and reconstruction state, previews
long topic/reason text with character counts, and returns exact full-read
arguments. Available actionability, complete resolution conditions,
authorship, attestation, and resolution-effect status remain intact. Timeout
and facilitation error envelopes preserve their errors and recovery guidance
while projecting the nested post-transition session. Resolution size remains
unbounded by this projection; compact is not an absolute byte ceiling.

List's compact view exposes the existing tally projection. It retains
`session_id`, phase/status, creation time, requester label and effect status
when present, and takes precedence over `include_transcript`. The
`SESSION_EXISTS` refusal keeps the one-active-session rule and supplies
validated read arguments using the caller's UUID instead of a placeholder.

Only the `dialectic` input schema digest and aggregate surface digest change.
No tool, action, identity rule, authority check or default output is removed.
Clients may opt into compact progress reads after negotiating 2.3.0 and use
the supplied full-read arguments before reviewing the transcript.

## 2.4.0 (2026-11-02)

Accept neutral durable check-in checkpoints and optional identity-scoped idempotency keys independently of assessment persistence.

- **What changed:** `process_agent_update` and `sync_state` advertise an optional
  `idempotency_key`, a nonblank string of at most 200 characters. After the
  existing admission checks, an accepted check-in returns a
  `checkpoint.acceptance.v1` receipt with its durable checkpoint/event identity,
  per-identity sequence, predecessor, recorded time, accepted attempt and replay
  status. Checkpoint capture precedes monitor advancement in synchronous assessment, so its receipt survives
  a later assessment failure and is independent of `state_persistence`, which
  acknowledges the assessment-state write. An acceptance whose database
  acknowledgement was lost reports `status="unconfirmed"` without claiming a
  durable checkpoint identity.
- **Compatibility:** the catalog remains the same 51 capabilities; no tool or
  action is added, removed or renamed. Existing requests need no new parameter.
  Without a key, each admitted call creates a distinct checkpoint and a retry
  may create another. With a key, identical submitted content returns the prior
  receipt without repeating assessment; changed material content is refused.
  Capture and assessment receipts add response fields, and receipt-only
  responses carry no new action, metrics or prediction. Friendly lifecycle
  successes retain `success`, `tool` and `next_action`; for a receipt-only reply,
  `next_action` is neutral acknowledgement guidance. Identity, authorization,
  lifecycle and policy admission gates retain their existing authority.
- **Schema digests:** only `process_agent_update` and `sync_state` change their
  `input_schema_sha256`, together with `surface_sha256`, because they gain the
  optional key. The capability catalog and document schema family are unchanged.
- **Client action:** no mandatory request change. Clients opting into retry-safe
  acceptance should supply a stable key for one logical report, retain the
  returned receipt, and retry the same submitted content with that same key.
  They may change response mode on a retry. A replay reads the prior receipt;
  it never supplies current operational permission or repeats assessment, even
  when the original assessment failed or its completion is uncertain. Clients
  consuming receipts should distinguish capture, assessment execution and the
  independent assessment-state acknowledgement. Hash-pinning clients should
  inspect the two updated schemas and refresh their pins.

## 2.4.1 (2026-11-05)

Finding aliases advertise their existing required inputs as non-null strings: store_finding.summary and update_finding.discovery_id.

Both aliases now list the input in `required`, remove its nullable branch and
null default, and describe it as required in full and lite discovery. Direct
MCP argument validation rejects omitted or null values before dispatch. The
underlying multi-action `knowledge` router retains optional fields because its
requirements depend on the selected action. Valid requests, authorization,
field constraints, and write semantics are unchanged.

The `store_finding` and `update_finding` input digests and aggregate surface
digest change. No capability or parameter is added or removed. Clients should
supply the summary when storing and the discovery ID when updating, as the
handlers already required. Hash-pinning clients should refresh those two
schema pins; schema-aware clients can now detect incomplete calls locally.

## 2.4.2 (2026-11-20)

Imported-memory close-contest `ranking_multiplier` relaxes from `0.55` to `0.85` while `channel_message` stays `0.55`.

- **Affected outputs:** the `authority.ranking_multiplier` field on search outputs (`knowledge(action="search")`, `search_knowledge_graph`, and `search_shared_memory` digests) now reports `0.85` instead of `0.55` for `imported_context` rows, and authority-adjusted search ordering uses `0.85` for `imported_context`. `channel_message` (`0.55`), `native_finding` (`1.0`), and `governed_claim` (`1.15`) are unchanged; queryless listing omission (1.44.0), check-in suggestion filtering, and `source-<provider>-memory` classification (1.46.0) are unchanged. Close relevance contests still favor `native_finding` over `imported_context`, while strong imported-memory matches are no longer buried behind weak native rows (operator decision 2026-11-20, KG `2026-11-20T07:55:29.151367+00:00`, live `bge-m3` ablation KG `2026-11-20T05:44:43.941727+00:00`).
- **Compatibility:** no tool, action, parameter name, type, default, or requiredness changes. Clients inspecting `authority.ranking_multiplier` or pinning exact close-contest ordering for `imported_context` rows see `0.85` in place of `0.55`.
- **Schema digests:** none move (`surface_sha256` and all per-tool `input_schema_sha256` values are unchanged); only `version` advances from `2.4.1` to `2.4.2`.
- **Client action:** none required unless a client asserts the literal `0.55` multiplier on `imported_context` rows.

## 2.5.0 (2026-11-21)

A server's operator decides whether a harness may ask it for an identity, and `onboard` records which conversation a nested process ran under.

- **New inputs:** `onboard` and `start_session` accept two optional adapter-only parameters. `harness_request` (boolean) says a harness, not the agent, is asking for this identity. `spawned_under` (`{anchor}`, a thread anchor of the form `agent:/thread-<id>`) is stored once on a freshly created identity as `metadata.spawned_under`. It is caller-declared context: it is not lineage, is never promoted to `parent_agent_id`, and a malformed value is ignored without failing the call.
- **New policy:** `UNITARES_HARNESS_ONBOARDING` is `welcome` or `agent_only`. Unset, a server listening on loopback is `welcome`; one listening beyond loopback, or one that brings up its separate public listener, is `agent_only`. The default follows the address the server actually bound, including a `--host` argument. Under `agent_only`, a call with `harness_request=true` that would create an identity creates nothing and returns a success-shaped refusal: `{refused: true, status: "harness_onboarding_declined", policy: "agent_only", hint}` with no `uuid`. A call that resumes an existing identity is unaffected, and so is every call without `harness_request`.
- **New output:** `GET /health` reports `onboarding: {harness, basis}`, where `basis` is `explicit`, `default_loopback` or `default_exposed`. It describes the policy; the onboard handler enforces it.
- **Compatibility:** nothing changes for a caller that does not send `harness_request`. `onboard_origin` remains descriptive and is not consulted by the policy. The policy holds an adapter that asks to be held; it is not a boundary against a caller that omits the flag. A server older than 2.5.0 ignores both parameters.
- **Schema digests:** `surface_sha256` and the `input_schema_sha256` of `onboard` and `start_session` move. No other tool's digest moves.
- **Client action:** none for agents. An adapter that binds identities on a session's behalf should send `harness_request=true` and treat `harness_onboarding_declined` as "leave this session unbound", not as a failure to retry.

## 2.6.0 (2026-11-25)

`skills` lists companion `references/*.md` files and accepts an optional `reference` parameter to fetch one safely without changing flat-skill behavior.

- **New input:** `skills` accepts an optional `reference` string (e.g. `"recovery.md"` or `"references/recovery.md"`), valid only alongside `name`. Resolution uses a strict case-sensitive allowlist of regular, non-symlink `.md` files directly under `skills/<name>/references/` and rejects traversal, nested paths, symlinks, unknown names, or missing `name` with an explicit identity-blind `success: false` error (carrying `available_references` when `name` is supplied).
- **New output:** skills that ship companion files under `references/` include `"references": ["<file>.md", ...]` in both index and `name` responses, and fold reference contents into `content_hash` and `registry_hash`. Flat skills without `references/` keep their existing shape and hash unchanged. Fetching a reference returns `{success: true, skill, reference, path, content, content_hash, registry_version, registry_hash}` with no identity fields.
- **Compatibility:** purely additive. Callers omitting `reference` see identical behavior for flat skills and an extra `references` metadata list for split skills.
- **Schema digests:** `surface_sha256` and the `input_schema_sha256` of `skills` move; no other tool's digest moves.
- **Client action:** none required for existing callers. Remote MCP clients following a `references/<file>.md` pointer in a split skill can call `skills(name="<skill>", reference="<file>.md")`.

## 2.6.1 (2026-11-28)

`update_finding` declares alias-specific field descriptions and briefs, and bounded non-replay `sync_state(include_memory_suggestions=true)` envelopes surface explicit empty recall (`memory_suggestions: []`) and degraded-recall diagnostics (`knowledge_surfacing_degraded`, `knowledge_surfacing_note`).

- **Refined descriptions:** `update_finding` declares alias-specific `description` and `brief` texts across its editable fields rather than inheriting multi-action router prose. No tool, action, parameter name, type, default, or requiredness changes, and `search_shared_memory` remains a read-only search alias (`discovery_id`, `offset`, and `length` remain excluded from its schema).
- **Affected outputs:** on non-replay bounded (`lean`/`compact`/`mirror`/`standard`, i.e. non-`full`) `sync_state` envelopes with `include_memory_suggestions=true`, `memory_suggestions` is emitted (`[]` when check-in text is shorter than `10` characters with no topical tags or when `0` discoveries clear the relevance floor); checkpoint-only idempotent replays and `response_mode='full'` omit the empty list. When check-in recall times out or degrades and reactive `0.5x`-damped full-text fallback yields no matches, the envelope lifts `knowledge_surfacing_degraded: true` and `knowledge_surfacing_note` and does not collapse into `response_shape: "routine"`.
- **Compatibility:** patch-level description and bounded-envelope refinement; existing callers are unaffected, and the default progressive advertisement remains 13 tools within the `42,200`-byte ceiling.
- **Schema digests:** `surface_sha256` and the `input_schema_sha256` of `update_finding` move; no other tool's digest moves.
- **Client action:** none required unless a client pins `surface_sha256` or `update_finding`'s `input_schema_sha256`.

## 2.6.2 (2026-11-29)

self_recovery describes frozen risk and request_review; review accepts conditions or proposed_conditions; reflection prompt no longer presumes fault.

- **Affected descriptions and outputs:** the `self_recovery` tool description says a paused agent's risk is frozen and points to `request_review`. The `reflection` parameter asks what happened and what was learned, not what went wrong; `review` also reads `proposed_conditions` as an alias of `conditions`. A refused `review` for a paused agent returns guidance and `next_steps` naming `request_review`, the expiry and an operator resume instead of "wait for metrics to improve". Agent-facing wording elsewhere (high-risk `next_action`, the cold-start hint, the meaning of `pause`, loop refusals) now depends on the policy-actuation posture; those are outputs, not schema.
- **Compatibility:** additive. `review` now also reads `conditions`, which the schema always advertised and the handler silently dropped; `proposed_conditions` still works.
- **Schema digests:** `surface_sha256` and the `input_schema_sha256` of `self_recovery` move; no other tool's digest moves.
- **Client action:** none required.

## 2.7.0 (2026-11-29)

`consult` failures from a host that ran to a terminal state without a usable answer carry a closed `hint` code and fixed guidance, and the `consult` and `delegate_inference` descriptions say that a host sees only the brief.

- **New output:** when a thorough host finished cleanly (`dispatch_phase` terminal, nothing still running, `exit_status` 0, no provider-reported error and no provider-unavailable classification) and the adapter reported `needs_input`, `declined` or a `malformed` answer envelope, `failure.upstream` (and the `primary`/`fallback` blocks, and each council member's `failure.upstream`) gains `hint`: one of `host_needs_input`, `host_declined`, `host_no_answer`. The hint is assigned from the adapter's structured status, never from backend text, and is stored in the consultation audit record as the constant it is.
- **Changed recovery text:** for those failures `recovery.action` is fixed server-authored guidance (a host sees only the brief, so paste the material in; `response_mode='full'` shows the host's reply) instead of "inspect the selected host ... retry when it is ready", which read as an outage. Other failures keep their recovery text.
- **Unchanged:** the backend message and the unvalidated CLI excerpt remain full-diagnostics-only and stay out of compact responses and the durable audit.
- **Refined descriptions:** `consult` says the host cannot open the caller's files, repository or local paths, or run the caller's commands; its `brief` field says to paste the relevant file contents or diff. `delegate_inference` says the host sees only the prompt.
- **Compatibility:** additive. Callers that ignore unknown fields are unaffected; callers matching the old recovery sentence for these failures see the new text.
- **Schema digests:** `surface_sha256` and the `input_schema_sha256` of `consult` move (the `brief` field description). The `delegate_inference` description is not part of its input schema, so its digest does not move.
- **Client action:** none required unless a client pins `surface_sha256` or `consult`'s `input_schema_sha256`.

## 2.8.0 (2026-12-01)

`store_finding` accepts an optional `supersedes` parameter (`discovery_id` of an older finding this one replaces), matching `knowledge(action='store')` directly on the workflow alias without forcing a `describe_tool` + `use_tool(tool_name='knowledge', arguments={'action': 'store', ...})` fallback.

- **New input:** `store_finding` keeps `supersedes` in `ALIAS_SCHEMA_KEEP["store_finding"]` with a concise alias-only description (`"ID of an older finding this one replaces."`, free of router vocabulary).
- **Refusal and discovery wording:** Path-C strict-identity refusals on `process_agent_update`/`sync_state` prescribe `start_session(force_new=true)` instead of bare `start_session()`; `_observe_operator_refusal` leads with `retry_with_client_session_id` and names progressive `use_tool(tool_name='observe', ...)` calls; `tool_catalog.py` drops synthetic `confidence=0.9` from `sync_state` basic patterns and passes `client_session_id` on `check_working_state` and getting-started examples.
- **Compatibility:** purely additive. Callers omitting `supersedes` see unchanged `store_finding` behavior.
- **Schema digests:** `surface_sha256` and the `input_schema_sha256` of `store_finding` move (one added optional property); no other tool's digest moves.
- **Client action:** none required for existing callers. Callers that previously routed supersession through `use_tool(tool_name='knowledge', arguments={'action': 'store', 'supersedes': ...})` may call `store_finding(..., supersedes=...)` directly.

## 2.9.0 (2026-12-02)

`sync_state` accepts an opt-in `response_mode='receipt'` that returns a receipt-sized check-in reply; every existing mode is unchanged.

- **New input value:** `response_mode` on `sync_state` and `process_agent_update`
  accepts `receipt`. On `sync_state` it returns a reply labelled
  `schema: "sync_state.receipt.v1"` carrying `success`, `tool`, `action`,
  `risk_score` (each once) and `checkpoint` as `{checkpoint_id, seq, status}`,
  with `idempotent_replay: true` only on a replay (an unconfirmed acceptance
  reports `{status, attempt_id}`). It adds `caller_model` (`{id, verification}`,
  plus `exact: false` only when false) in place of `caller_model_observation`;
  `prediction_id` when one was minted; `sub_action`, `reason`, and `next_action`
  or `recovery_hint` when the action is not a plain proceed or a review is
  suggested; `verdict_caveat` when an edge went unassessed, the verdict is
  provisional, or the action is not a plain proceed; `state_persistence` only
  when the state write is not confirmed; and this check-in's `warnings`,
  `outcomes_in_e` and `reading_coverage` when present. With
  `include_memory_suggestions=true` it carries `memory_suggestions` (`[]` for
  an explicit 0-hit recall, as in the bounded modes since 2.6.1) and, when
  recall degrades, `knowledge_surfacing_degraded` and
  `knowledge_surfacing_note`. A routine check-in's cadence `next_action` is omitted, and its
  absence means "keep the standard check-in cadence"; whether it is emitted
  follows the guidance type, not its text. A receipt-only (checkpoint replay or
  failure) reply keeps its acknowledgement `next_action`. On the canonical
  `process_agent_update`, `receipt` returns the compact payload labelled
  `_mode: "receipt"`.
- **Contract:** `federation.lifecycle.success_envelope` gains
  `opt_in_omissions`, naming this one shape as the case that may omit the
  otherwise required `next_action`. Every other shape keeps `success`, `tool`
  and `next_action`.
- **Compatibility:** opt-in. `auto`, `compact`, `minimal`, `mirror`,
  `standard` and `full` replies are unchanged, and so are the check-in, its
  assessment, policy, enforcement and every persisted record: the receipt is
  reply shaping only. `response_mode='full'` still returns the canonical
  payload, including what the receipt leaves out (the full checkpoint receipt,
  `state_summary`, `action_summary`, the full model observation).
- **Schema digests:** `surface_sha256` and the `input_schema_sha256` of
  `sync_state` and `process_agent_update` move (one enum value and its
  description); no other tool's digest moves.
- **Client action:** none for existing callers. A caller that wants the small
  reply passes `response_mode='receipt'` and treats a missing `next_action` as
  "keep the standard cadence". Hash-pinning clients should refresh the two
  schema pins.

## 2.10.0 (2026-12-02)

`dialectic` says what each action requires, stores what a synthesis files, and names the parameters an action did not read. `agent(action='list')` states its defaults.

- **Declared requirement:** `describe_tool(tool_name='dialectic', action=...)` marks `session_id` as required at call time for `thesis`, `antithesis`, `synthesis` and `reassign`, as it already did for `consult` and `reconcile_effect`. The handlers refused a call without it before this version; only the declaration is new. `position` is no longer listed for `thesis`, which never read it.
- **Changed descriptions:** on `dialectic` and `request_review`, `agent_id` no longer reads as a get/list filter on every action: it filters sessions on `get` and `list` (a bound caller may name only itself) and names the caller elsewhere. `session_id` and `observed_metrics` say which actions use them. On `agent`, `limit` and `recent_days` state their defaults: 20 agents active in the last 7 days in lite mode, 100 and no window with `lite=false`.
- **Changed storage:** `dialectic(action='synthesis')` stores a supplied `observed_metrics` on the synthesis message, as `antithesis` does; a `reviewer_backend` key inside it is kept unless `reviewer_provenance` is also sent, which replaces it. Before 2.10.0 the parameter was accepted on a synthesis and nothing was stored.
- **New output:** a successful `dialectic` response carries `unused_parameters: {action, names, note}` when the caller set a declared parameter that the action does not read. `names` lists them in schema order. Not listed: a parameter left at its schema default (or that default as a string), an empty string, list or dict, a default a workflow alias injected, and a name the schema does not declare. The notice is per action, not per branch: `request` declares `proposed_conditions` for its one-call form, so a request that carries conditions and no thesis content records none of them and reports nothing. A refusal is unchanged. `request_review` advertises only parameters `request` reads, so a call through it on `/mcp/` has nothing to report; on REST, stdio and `use_tool`, where the alias accepts the router's other parameters, the notice is returned under `raw_governance` and the acknowledgement takes its full shape with `response_shape_reason: "unused_parameters"`. No other tool reports the notice.
- **Compatibility:** additive for callers that send only what an action reads; they see no difference. A caller of `dialectic` that sent other declared parameters sees one extra top-level key on success. A reader of stored synthesis messages may find `observed_metrics` populated where it was null or held only `reviewer_backend`.
- **Schema digests:** `surface_sha256` and the `input_schema_sha256` of `dialectic`, `request_review` and `agent` move, from description text only. No parameter is added, removed, retyped or renamed.
- **Client action:** none required. A client that files reviews can treat a non-empty `unused_parameters.names` as a sign that part of what it sent was not recorded.

## 2.11.0 (2026-12-02)

Default progressive MCP descriptions, parameter briefs, `check_working_state` minimal, `record_result` default, and `sync_state` receipt replies (including `sub_action` and `reason` values) use plain operational vocabulary; estimator diagnostics remain on `standard`/`full` tiers and `describe_tool(lite=false)`.

- **Descriptions and parameter briefs:** progressive workflow alias descriptions (`sync_state`, `check_working_state`, `record_result`), `self_recovery`'s first-line routing summary, and alias parameter briefs on `start_session` (`$defs.BootstrapStateParams.context`, `ethical_drift`), `sync_state` (`ethical_drift`, `auto_export_on_significance`, `sensor_data`, `logprobs`), `check_working_state` (`verbosity`), and `record_result` (`include_semantics`) replace internal estimator/controller terms (`EISV`, `basin`, `void`, `ode_fallback`) with plain operational wording. Every parameter name, type, default, and validation rule stays unchanged (`sensor_data` and `logprobs` remain declared on `sync_state` for strict client-side schema validators). Full `EISV` contract semantics remain available on `describe_tool(tool_name=..., lite=false)`.
- **Outputs:** `check_working_state` default (`verbosity="minimal"`) omits estimator coordinates (`E`, `I`, `S`, `V`, `coherence`, `primary_eisv_source`, `legacy_diagnostics`, `evidence_basis`) and internal cold-start prior labels, returning operational verdict, risk, guidance, and recovery pointers only; `verbosity="standard"` and `"full"` keep `E/I/S/V`, `coherence`, `basin`, and `raw_governance`. `record_result` default omits `state_summary.working_state` (still included on `response_mode="full"` alongside `raw_governance.eisv_snapshot`). `sync_state(response_mode="receipt")` translates unassessed edge and provisional caveat labels into plain operational terms (`coherence` -> `stability`, `void` -> `imbalance`), remaps internal pause `sub_action` codes (`cirs_block` and `coherence_pause` -> `stability_pause`, `void_pause` -> `imbalance_pause`, `basin_pause` -> `state_pause`), and rewrites estimator/controller `reason` messages (for example `"Boundary basin..."`, `"Low policy basin..."`, `"CIRS risk ceiling breached..."`, `"CIRS resonance detected..."`) to fixed plain operational text pointing to `response_mode="full"`; `sync_state`'s legacy `auto`, `compact`, `minimal`, `mirror`, `standard`, and `full` shapes remain byte-for-byte unchanged.
- **Compatibility:** no capability or parameter is added, removed, retyped, or renamed, and canonical tools (`get_governance_metrics`, `process_agent_update`, `outcome_event`) are unchanged. Default output values change as listed above across `check_working_state(verbosity="minimal")`, `record_result`, and `sync_state(response_mode="receipt")`: callers reading `E/I/S/V` or `coherence` from `check_working_state` should pass `verbosity="standard"` (the Python SDK's `GovernanceClient.get_metrics()` already defaults to `verbosity="standard"` as of `#3443`), callers inspecting `working_state` on `record_result` should pass `response_mode="full"`, and callers branching on raw internal `sub_action` / `reason` strings from `sync_state` should pass `response_mode="full"` (or update receipt matching for `stability_pause` / `imbalance_pause` / `state_pause`).
- **Schema digests:** `surface_sha256` and the `input_schema_sha256` of `start_session`, `sync_state`, `check_working_state`, and `record_result` move due to updated parameter briefs (`self_recovery` changes only its tool description, so its `input_schema_sha256` is unchanged while `surface_sha256` moves); no canonical tool's input schema digest moves.
- **Client action:** none for operational callers. Diagnostic callers reading `E/I/S/V` or `coherence` on `check_working_state` should pass `verbosity="standard"` or `"full"`; callers inspecting `working_state` on `record_result` should pass `response_mode="full"`. Hash-pinning clients should refresh their schema pins.

## 3.0.0 (2026-12-04)

sync_state returns the receipt (schema sync_state.receipt.v1) when no response_mode, agent verbosity preference or server-wide override chooses a shape; response_mode='compact' keeps the previous digest envelope and process_agent_update is unchanged.

This is a major negotiated interface release because a `sync_state` call that
names no shape now gets a different reply: the receipt instead of the `auto`
digest envelope with `state_summary` and `action_summary`. No tool, argument or
mode is removed, and the document shape is unchanged, so its schema remains
`unitares.interface-contract.v1`.

- **Affected output:** `sync_state` uses `response_mode="receipt"` when the call
  passes no `response_mode` (a truthy `lite` still selects `compact`), the agent has no
  `verbosity` preference, and `UNITARES_PROCESS_UPDATE_RESPONSE_MODE` is unset.
  Each of those still wins in that order. Checkpoint-only replies (replay or an
  unconfirmed acceptance) follow the same order except the agent preference,
  which they do not load. `process_agent_update` keeps `auto`.
- **Advertised default:** the `sync_state` input schema declares
  `response_mode` `default: "receipt"`, so a client that fills in advertised
  defaults asks for the receipt; `process_agent_update` keeps `default: "auto"`.
- **Contract field:** the `sync_state` entry in
  `federation.lifecycle.success_envelope.opt_in_omissions` adds
  `applies_when_unset: true`.
- **Compatibility:** a client that reads `state_summary` or `action_summary`
  from `sync_state` passes `response_mode="compact"` (or `full`) and gets the
  previous shape. The Python async and sync SDKs already send
  `response_mode="compact"` and also read the receipt. The governance plugin
  and the BEAM clients call `process_agent_update` and are unaffected.
- **Schema digests:** the `input_schema_sha256` of `sync_state` and
  `process_agent_update` (the `response_mode` description) and `surface_sha256`
  move.
- **Client action:** a client that branches on `sync_state` summaries passes
  `response_mode="compact"`; hash-pinning clients refresh the three pins.

## 3.1.0 (2026-12-06)

On `/mcp/`, a response names the arguments its tool's schema does not have.

- **New output:** a call over `/mcp/` that sends an argument its tool does not declare gets `unknown_parameters: {names, note, did_you_mean?, truncated_from?}` in the response. `names` lists the dropped argument names in sorted order, at most 20, each cut to 64 characters; `truncated_from` gives the full count when more were sent. `did_you_mean` maps a name to the declared parameter it most resembles (`discovery_ld` to `discovery_id`) when one is close.
- **Refusals too:** unlike `dialectic`'s `unused_parameters`, the notice also rides a refusal. A call refused for a missing `discovery_id` that sent `discovery_ld` is the case it exists for.
- **Unchanged behaviour:** the dropped arguments still never reach the handler. The tool's argument model drops them exactly as the MCP SDK did before; it now hands their names to the wrapper instead of discarding them unseen. `process_agent_update` and `sync_state` keep passing every extra argument through, and `knowledge`, `store_finding` and `leave_note` keep passing their runtime-provenance arguments; neither is named. The reserved key the wrapper reads is never passed through, by any tool, so a caller cannot make a response name an argument that was read.
- **Not covered:** REST and stdio, where undeclared arguments are not dropped at the transport but carried into dispatch; and `use_tool`'s nested `arguments` object, which is passed to the target unvalidated by the transport.
- **Compatibility:** additive. A call that sends only declared arguments gets an unchanged response. The notice is added after the response envelope, so an envelope's `_response_size` receipt does not count it.
- **Schema digests:** no input schema changes, so no `input_schema_sha256` and not `surface_sha256` moves; the version records the output change.
- **Client action:** none required. A client may treat a non-empty `unknown_parameters.names` as a sign that part of what it sent was not read.

## 3.2.0 (2026-12-06)

record_result and the harness outcome reply say what calibration did with the outcome: calibration_admission is queued, recorded, not_admitted or failed, with calibration_admission_reasons for a refusal.

- **New output:** `outcome_event` (and so `record_result`) returns
  `calibration_admission` and `calibration_admission_reasons`. The state is
  `queued` when a prediction-bound outcome wrote a calibration delivery row in
  its own transaction (applied later by the delivery worker), `recorded` when an
  unbound outcome was applied in process, `not_admitted` when it was refused, and
  `failed` when an unbound outcome was admitted but an in-process calibration
  write raised (possibly after another succeeded, so "did not complete", not
  "did not change"). Reasons list every failing condition, in order:
  `no_confidence`, `calibration_excluded`, `below_evidence_floor` (an
  `evidence_weight` under the `tool_observed` weight, 0.65); `not_queued` means
  no calibration write was made and this reply attributes no reason: a bound
  outcome the outbox did not queue although no condition failed, or a replay
  whose first write queued nothing. A queued outcome carries no reasons. A
  replay of a bound outcome reports whether the first write left a delivery row
  (`audit.outcome_calibration_deliveries`, kept for as long as the binding that
  makes a replay possible); a replay of a refused outcome reads `not_admitted`
  with `not_queued` only, because the rule may have changed since the first
  write, whose reply named the conditions. The `record_result` envelope lifts
  both into `state_summary` (reasons only when non-empty) and words
  `next_action` by state; a refused row that is not `calibration_excluded` now
  reads "Outcome recorded, but not admitted to calibration (...)" instead of
  "Outcome recorded - continue". An excluded row keeps its existing message and
  names any other reason after it.
  `POST /v1/harness/outcome` returns both fields on success.
- **One rule:** `calibration_admission_refusals` in
  `src/calibration_delivery.py` now decides admission for both the unbound
  recorder and the bound outbox; its three conditions are the ones both gates
  already applied. The only decision that moves: a NaN `evidence_weight`, which
  the bound gate's `< 0.65` admitted and the unbound gate's `>= 0.65` refused,
  is refused on both. Graded weights come from fixed grade constants, so no
  stored outcome has one. `enqueue_delivery` returns whether it wrote a row.
- **Compatibility:** additive. `calibration_excluded` keeps its value and
  meaning. A client that matched the `record_result` `next_action` text sees new
  wording for queued, recorded, failed and refused outcomes; one that reads no
  `calibration_admission` (an older server) gets the previous text.
- **Schema digests:** none move. No input schema or description changes.
- **Client action:** none required. A client that wants to know whether an
  outcome trained calibration reads `calibration_admission` instead of inferring
  it from `calibration_excluded`.

## 3.3.0 (2026-12-20)

Operators may run check-ins with no assessor (UNITARES_CHECKIN_ASSESSOR=none, which only the opt-in core Compose profile sets): sync_state returns the checkpoint receipt with assessor none and no verdict, risk or policy action, check_working_state reports identity and the latest checkpoint, and assessor-only tools answer ASSESSOR_DISABLED; the default eisv assessor and every existing reply are unchanged.

- **Who sees it:** only a server whose operator sets `UNITARES_CHECKIN_ASSESSOR=none` in its environment. The opt-in core Compose profile (`docker-compose.core.yml`) is the one shipped configuration that does; unset or `eisv` keeps every reply in this contract unchanged. No request field or agent preference selects it. The server refuses to start with any other value, or with `none` under `UNITARES_POLICY_ACTUATION=enforce`.
- **New output, check-ins:** `sync_state` and `process_agent_update` return `success`, `assessor: "none"`, the checkpoint receipt, `prediction_id` when the call stated a confidence, and `warnings` when its confidence was dampened, its `recent_tool_results` were not recorded, or a loop pattern was noticed (advice under the observe posture; nothing is refused). On `process_agent_update`, and on `sync_state` in any mode but `receipt`, the checkpoint's `assessment` reads `{"assessor": "none", "status": "not_requested", "automatic_replay": false}` on a fresh acceptance and `status: "not_repeated"` on a keyed replay. The `sync_state` receipt (`response_mode="receipt"`, that name's default) keeps its checkpoint to `checkpoint_id`, `seq` and `status`, as on the default server; its top-level `assessor: "none"` says no assessment ran. No `action`, `sub_action`, `verdict`, `risk_score`, `margin`, E/I/S/V, coherence or policy fields appear in any response mode. A failure after acceptance returns `CHECKPOINT_FOLLOWUP_FAILED` with the receipt; a configuration problem met at check-in time returns `CHECKIN_ASSESSOR_CONFIG_ERROR` before anything is recorded.
- **New output, reads:** `get_governance_metrics` returns identity, `status`, `write_gate`, `assessor: "none"` and `last_checkpoint` (`checkpoint_id`, `seq`, `recorded_at`, or null before the first check-in) instead of a state estimate; when the checkpoint read itself fails, `last_checkpoint` is null and `last_checkpoint_error` names the error, so a null without it means no checkpoint was recorded; `check_working_state` returns the same with the write gate under `action_summary`, as on the default server. `export(action='file', complete_package=true)` carries `assessor: "none"` and an empty `history` layer; `record_result` attaches no EISV snapshot.
- **New output, recovery:** `self_recovery` (`check`, `quick`, `review`) and `operator_resume_agent` return `assessor: "none"` and no `metrics`, `margin`, `risk_authority`, `target_metrics` or `recovery_policy`; no risk or stability reading gates them, so ownership and status decide. A reviewed recovery reports `recovery_basis: "no_assessor"`.
- **New refusal:** `simulate_update`, `get_thresholds`, `set_thresholds`, `config`, `cirs_protocol`, `get_trajectory_status`, `verify_trajectory_identity`, `outcome_correlation`, `calibration`, `observe(action='agent'|'compare'|'similar'|'anomalies')`, `export(action='history')` and the history-only file export answer `error_code: "ASSESSOR_DISABLED"` (`error_category: "state_error"`) on such a server, including through `use_tool`.
- **Compatibility:** additive for clients of the default server, whose replies do not change. A client that may meet a no-assessor server branches on `assessor == "none"` (or a missing `action`) rather than reading a missing action as `proceed`.
- **Descriptions and schema digests:** the descriptions of `sync_state`, `process_agent_update`, `check_working_state`, `get_governance_metrics` and `outcome_event` gain one clause on what a server run with `UNITARES_CHECKIN_ASSESSOR=none` returns, on every server. Tool descriptions are not part of the input schemas, and no input schema changes, so no `input_schema_sha256` and not `surface_sha256` moves; the version records the output change. The MCP `instructions` sentence about `sync_state` also says when no assessor runs; it is outside the digests.
- **Client action:** none for the default server. Clients of a core-profile server read success from `success` and the checkpoint receipt.

## 3.4.0 (2026-12-22)

Routine tool replies carry a short caller_model_observation (caller UUID, model identifier, exactness, verification, observed_at and scope); identity and check_working_state still return the whole block.

- **Affected output:** the optional `caller_model_observation` block on successful, caller-proven replies. A routine reply keeps `agent_uuid`, `model.identifier`, `model.exact`, `model.verification`, `observed_at` and `scope`. It no longer carries `harness`, `record`, or the model's `provider`, `source`, `provider_source`, `reporting_channel`, `missing_reason` and `provider_missing_reason`.
- **Where the whole block is:** `identity` and `check_working_state` (`get_governance_metrics`), in every response mode. `response_mode="full"` on any other tool, `sync_state` included, no longer adds it.
- **Unchanged:** the key, the path of every entry that remains, the `sync_state` receipt's `caller_model`, when the block is omitted, and everything recorded. This is reply shaping only.
- **Compatibility:** a minor release. The block is an optional diagnostic field outside the lifecycle guarantees and nothing is renamed. A client that reads one of the dropped entries takes it from one of the calls above.
- **Schema digests:** none move; no tool, argument or input schema changes.
- **Client action:** none unless a client reads a dropped entry from a routine reply.

## 3.5.0 (2026-12-23)

A consult or council that was answered carries guidance.coverage saying its hosts were supplied only the brief; the council's standing note no longer says members answered when none did.

- **Description:** the full description of `consult` says what its host is sent ("sent only the brief, not your files, repository, local paths or running system") rather than that it "cannot" open files or run commands, which the server does not observe. The short first line already says the same and is unchanged.
- **Output:** `guidance.coverage` is added to a single consultation that was answered (completed or degraded) and to a council in which at least one member answered. It says each host was supplied only the brief and that what it says about code or live state the brief did not show should be checked before it is relied on. It states what was supplied because the server does not observe what a host did. A refusal, a failure and a council nobody answered do not carry it.
- **Output:** `guidance.council` is reworded to the present tense ("Each member answers on its own...") because it is also returned when no member answered.
- **Unchanged:** the schema names, `council_id`, the error codes, member entries (they never carried `guidance`) and everything recorded.
- **Compatibility:** a minor release. One optional key is added inside `guidance` and one guidance string changes.
- **Schema digests:** none move; no tool, argument or input schema changes.
- **Client action:** none.

## 3.6.0 (2026-12-24)

consult's text calls the hosts it asks models, not council members; wire names are unchanged

- **Why:** "council" also names a set of reviewers that examine the work itself. A consult of several models is given only pasted text, and its reply used the same word.
- **Output:** a multi-model consult's `message` reads "Consult: N of M models answered. Those that answered were given only the brief, not the code or the running system." The second sentence is left out when none answered. `guidance.council` says "Each model answers on its own" and adds that this is a consult, not a council of reviewers that examine the work. The messages and recovery text of `INVALID_CONSULT_COUNCIL`, `CONSULT_COUNCIL_FAILED` and the other `host_ids` refusals say hosts or models.
- **Descriptions:** `consult` and its `host_ids` argument no longer say "council", and the full description says once, not twice, that hosts get only the brief. `request_review` says it is not a PR diff review, in the line `tools/list` serves and in the full description.
- **Unchanged:** the wire names `unitares.consultation_council.v1`, `council_id`, `guidance.council`, `members`, the error codes and the `reason` values. They are legacy names for a consult of several models; no alias is added.
- **Compatibility:** a minor release. Only human-readable strings change; a client that matches on them should use the error code, `status` or `answered` instead.
- **Schema digests:** `consult`'s `input_schema_sha256` and `surface_sha256` move, because the `host_ids` description is part of the input schema. No argument, type or constraint changes.
- **Client action:** none.

## 3.7.0 (2026-12-26)

This minor release makes an explicit security exception to the usual
deprecation rule. Like the REST credential tightening shipped with 2.5.0,
it narrows what an unproven caller receives. Health and process details,
fleet scans and connection identity require proof. Keeping major 3 lets
existing `unitares-resident` clients negotiate the contract. Tool names and
the document schema `unitares.interface-contract.v1` stay the same.

- **Compatibility:** Without diagnostic access, an unbound client loses
  `checks`, `operator_summary`, `redis_present`, `identity_continuity_mode`,
  `status_breakdown` and cache timing details from `health_check`.
  `admin(action='server_info')` and its alias `get_server_info` omit the
  build date, detailed tool counts, PIDs, uptime, process list, process
  limit and PID file details. `detect_stuck_agents({})` returns
  `DIAGNOSTICS_RESTRICTED` before scanning the fleet.
  `admin(action='connections')` remains available before onboarding. It
  reports the caller's identity only with a proven binding and never
  returns session keys. Shared client or connection headers alone cannot
  establish a binding.
  Where identity is required, unbound `request_review` calls over REST,
  `use_tool` or stdio return `identity_required` before selector validation.
  When validation runs, unsupported actions (including explicit null),
  a conflicting `op` or a typed MCP call with `kwargs` return
  `USE_DIALECTIC`. No review opens on either refusal.
- **Client action:** Pass the `client_session_id` from `start_session` on
  diagnostic reads that need details or a fleet sweep. Pass `request_review`
  parameters directly and use `action='request'`, `'list'` or `'get'`.

The handshake records the existing identity refusal shape in
`federation.lifecycle.refusal_envelope`. Check `refused: true`, `status` and
`tool` on the tool result before checking `success`. A refusal can omit
`success` or carry `success: true`, including a harness onboarding decline
wrapped by the server. Neither form calls for a fresh mint.
On successful calls, a `continuity_token_invalid` warning now includes
`bound` and reports `resolved_via: "unbound"` if no identity resolved.

The public `health_check` reply contains cached status, version,
timestamp and `_cache.stale` when available. `admin(action='server_info')`
and its compatibility alias return version, transport, tool count and health.
These limits also apply to BEAM shortcuts.

A resolved identity from caller proof, a validated REST bearer or dashboard
session, or a valid operator token grants diagnostic access after transport
admission. On REST, an explicit agent UUID can be corroborated by a matching
continuity token or client session, including inside `use_tool`. Neither
proof can corroborate a different UUID. REST resolves proof before unpacking
`kwargs`. On MCP, `use_tool` resolves proof inside the target's `kwargs`.
Direct typed diagnostic calls drop `kwargs` and report it in `unknown_parameters`.
A shared `Mcp-Session-Id`, an inferred session or local network admission
alone grants no access.
In the dashboard's Agents pane, sign in or add an operator token in Security
to see stuck reasons, even on loopback. Refresh the pane after adding a token.
Direct REST `health_check` calls with access run live checks. MCP reads the
cached snapshot. Stuck-agent recovery still requires `X-Unitares-Operator`.

Refresh the surface digest and the input digests for `health_check` (the
`lite` field description changed) and `detect_stuck_agents` (now advertises
`critical_margin_timeout_minutes`, `tight_margin_timeout_minutes` and
`min_updates`). The tight timeout has a 60-minute floor. The legacy
`timeout_minutes` and `auto_resolve` inputs remain ignored.

Only explicit, unfiltered `describe_tool(lite=true)` requests can use the
short BEAM probe. Default, full and action-specific descriptions use Python.
The proxy replaces the probe's masked server time with the UTC response time.

`request_review` still advertises opening a review and defaults to
`action='request'`. Explicit `list` and `get` actions keep their filters and
return the session result directly. Only `request` defaults `use_brief_as_thesis`
to true. Reads omit that default from `normalized_parameters`.
Leave `check_timeout` off for a read-only `get`. A bound caller who enables it
can change session state. If supplied, the router synonym `op` must match
`action` (default `request`). Schema-driven clients can call
`use_tool(tool_name='dialectic', arguments={'action':'list'})` or pass
`{'action':'get','session_id':'…'}` to the same tool.

## 3.8.0 (2026-12-26)

process_agent_update and sync_state take receipt_only, which reports an existing check-in and accepts nothing

- **Why:** a caller that lost the reply to a check-in could only send it again. A pause, lifecycle or cooldown check can refuse that retry although the check-in was accepted, so the caller could not learn that it was.
- **Input:** `receipt_only` (boolean, default `false`). Send it with the original `idempotency_key` and content. The REST endpoint does no schema conversion, so there a value such as the string `"true"` is refused with `INVALID_PARAM` instead of being recorded as a check-in.
- **Output:** `receipt_only: true`, `success`, `checkpoint`, `assessment_repeated: false` and a `next_action` for that answer. `checkpoint.assessment.status` is the recorded status: `completed`, `failed`, `started`, `not_claimed`, or `not_requested` on a server with no assessor. There is no verdict, metric or prediction. `sync_state` returns the same reply with its own `tool` name, whatever the `response_mode`.
- **Codes:** `CHECKPOINT_NOT_FOUND`, `CHECKPOINT_KEY_CONFLICT` (the key is bound to other content), `CHECKPOINT_LOOKUP_KEY_REQUIRED`, and `CHECKPOINT_LOOKUP_UNAVAILABLE` (the ledger could not be read, so nothing is known).
- **Limits:** the caller's identity and proof are checked as for a check-in, and only its own checkpoints are reported. "Not found" says what is committed now: a check-in still being handled can be accepted afterwards. A lookup does not renew the agent's presence.
- **Compatibility:** a minor release; the argument is optional and calls without it are unchanged. A server before 3.8.0 may ignore the argument and record a check-in, so read the contract version or the tool's schema first.
- **Schema digests:** `input_schema_sha256` moves for `process_agent_update` and `sync_state`, and with them `surface_sha256`, because of the new property.
- **Client action:** none.

## 3.9.0 (2026-12-26)

Adds `file_claim`, a router with the actions `check` (the default), `claim` and
`release`. An agent uses it to say which files it is working on, and to see what
others have claimed. A claim informs other agents and blocks no edit.

- `claim` and `release` need an identity the caller proves on the call. `check`
  answers an unproven caller only about paths it names, with whether each is
  claimed and until when.
- A conflict is a successful reply with `claimed: false` and `conflicts`. Check
  `claimed` before relying on a claim.
- A server whose database lacks migration 088 answers with
  `FILE_CLAIMS_UNAVAILABLE`.

The tool is in the default progressive `tools/list` and in the session-start
orientation map. The surface digest moves because a tool was added; no existing
tool's input schema or reply changes, and 3.x clients need no action.

## 3.10.0 (2026-12-27)

consult can let a host read a project.

- **Input:** `consult` gains optional `project_dir`, the absolute path of a
  project the operator lists under `projects:` in the inference hosts file, or
  of a git working copy of one. The claude and codex hosts can then read its
  files, read-only, apart from `.git`, `.env` files and `.unitares`. It needs
  thorough effort, `privacy='cloud_allowed'`, `allow_degraded=false` and a
  caller on the server's machine.
- **Refusals:** `CONSULT_PROJECT_REFUSED` when the caller or directory is not
  allowed, `CONSULT_POLICY_UNSATISFIED` when the options or host conflict. No
  host is contacted.
- **Output:** `request.project` names the project and `guidance.coverage` says
  what the host could read. Audit records carry `request.access`, `brief` or
  `project`. An attempt that failed carries a closed `reason`.
- **Descriptions:** `consult`'s description and the session-start tool list mention
  `project_dir`.
- **Compatibility:** additive, and off until the operator lists a project. A
  call without `project_dir` is unchanged apart from `reason`.

## 3.11.0 (2026-12-28)

Minor release adding `hermes:host-adapter` (Hermes Agent, `zhipu` family / Nous Portal `z-ai/glm-5.3`) to `consult`, `delegate_inference`, and `list_inference_hosts`.

- **Affected:**
  - `list_inference_hosts` adds `hermes:host-adapter` (`provider_kind: "hermes_host_adapter"`, `family: "zhipu"` by default or derived from `UNITARES_HERMES_MODEL` unless declared in the hosts file, `extension: "agent_orchestrator"`), and `provider_kind`'s parameter description lists `hermes_host_adapter`.
  - `consult` accepts `host_id="hermes:host-adapter"` (auto-inferring `effort="thorough"`) and includes it in valid `host_ids` alongside `claude:host-adapter`, `codex:host-adapter`, and `antigravity:host-adapter`; `host_ids`'s full description names `hermes:host-adapter`. Like Antigravity, Hermes answers from the brief and does not read a `project_dir`.
  - `inference_config` adds `JOB_NAME_HOST_CAP["consult.thorough"] = 4` so `consult.thorough` can list all four built-in thorough hosts, while `JOB_HOST_CAP["first_answer"]` (and `dialectic_reviewer`) remains `3`.
- **Compatibility:** additive. On servers with a `consult.thorough` job in the inference hosts file, existing callers are unchanged unless the operator adds `hermes:host-adapter` to `consult.thorough.prefer`. Without a `consult.thorough` job, an installed and available `hermes` CLI joins the eligible thorough peers (when adapters are enabled via `UNITARES_HOST_ADAPTER_ENABLED=1` or, in direct mode, `other_models` in `settings.toml`), so `consult(effort="thorough")` without an explicit `host_id` may return `CONSULT_HOST_SELECTION_REQUIRED` when multiple peers are eligible.
- **Schema digests:** `list_inference_hosts`'s `input_schema_sha256` and the overall `surface_sha256` move because `provider_kind`'s description changed. `consult`'s progressive brief schema is unchanged (39,168 / 39,200 B).
- **Client action:** none required. Callers wishing to consult GLM-5.3 via Hermes Agent can pass `host_id="hermes:host-adapter"` (or include it in `host_ids`) with `privacy="cloud_allowed"`.

## 3.12.0 (2026-12-28)

knowledge(action='audit') takes optional exclude_types and exclude_tags, applied before top_stale is cut to top_n, and its reply adds top_stale_matching_total, top_stale_truncated and top_stale_exclusions; bucket counts are unchanged.

- **Input:** `knowledge(action="audit")` gains optional `exclude_types` (exact
  type names) and `exclude_tags` (whole tags; `*` matches any run of characters
  within one tag and is the only wildcard). Each takes at most 50 values of at
  most 128 characters. Types and tags combine by OR. They are applied to the
  sorted stale and candidate entries before the cut to `top_n`.
- **Output:** the audit reply always carries `top_stale_matching_total` (how
  many entries the list was cut from, after exclusions), `top_stale_truncated`
  (whether the cut to `top_n` or to the serializer's 100 entries left any out)
  and `top_stale_exclusions` with `excluded_count`, `applied_types` and
  `applied_tags`. `buckets` and `total_audited` are unchanged and still count
  every entry scored, so `top_stale_matching_total + excluded_count` equals
  `buckets.stale + buckets.candidate_for_archive`. `applied_types` and
  `applied_tags` echo the filters as read; they do not say what matched.
- **Refusals:** a list that is not a list of strings, or has more than 50
  values, fails parameter validation. An empty value, a value over 128
  characters, a `*` in `exclude_types`, or a tag pattern with no literal
  character is refused with `Invalid audit exclusion`. Nothing is dropped
  silently.
- **Descriptions:** `knowledge` describes both parameters. They are left out of
  the `search_shared_memory` alias schema, so the default tool listing is the
  same size.
- **Compatibility:** additive. A call without the parameters returns the same
  `top_stale`, `buckets` and `total_audited` as before, plus the three new
  fields. A server from before 3.12.0 ignores the parameters and returns no
  `top_stale_exclusions`; a caller that relies on the exclusions checks for
  that field.
- **Schema digests:** `knowledge`'s `input_schema_sha256` and the overall
  `surface_sha256` move. No other capability's digest moves.
- **Client action:** none required. A client that pins digests refreshes the
  two above.

## 3.13.0 (2026-12-29)

`file_claim(action="claim")` with a nonempty `work` label now reports other
agents using the same label even when absolute paths differ. A successful
claim with matches includes `related_claims` (one example per other holder,
up to three, using the proven check response shape) and `has_more_related`.
Labels match exactly after trimming. They never grant exclusivity or let an
override end another checkout's claim. Exact path conflicts are unchanged.

The description now explains the unfiltered bound check. Older servers omit
the advisory fields. Existing clients need no changes. Neither input schema
digests nor the surface digest change because only tool prose and optional
response fields changed.

## 3.14.0 (2026-12-31)

Adds `agent_mail`, a router with the actions `list` (the default) and `read`.
It reads the operator's agent mailbox, the email-ingress Worker that the
`unitares-mail` CLI reads on the mailbox's host, so an agent running elsewhere
can check mail. It never acknowledges, replies, sends or serves attachments.

- Both actions need an identity the caller proves on the call. An unproven
  call is refused with `IDENTITY_REQUIRED`, whatever `STRICT_IDENTITY_REQUIRED`
  says. Both are `pre_onboard`, so a call with no proof mints no identity.
- The request must also have been admitted on a credential rather than its
  network address alone: from the server's own machine, with a validated OAuth
  token or the operator token, or on an MCP or REST surface the operator gated
  with a credential for every request. Otherwise it is refused with
  `MAIL_READ_NOT_PERMITTED`. Each read writes an `agent_mail_read` audit row
  naming the agent, action and message id, never the mail's content. The row
  is written before any mail is returned, and a read whose row cannot be
  written returns nothing (`MAIL_AUDIT_UNAVAILABLE`).
- Until the operator sets `UNITARES_AGENT_MAIL_URL` and
  `UNITARES_AGENT_MAIL_TOKEN`, or `UNITARES_AGENT_MAIL_CONFIG`, both actions
  answer `MAIL_NOT_CONFIGURED`.
- `list` leaves out unverified (`EXTERNAL`) mail unless `include_external=true`.
  `read` returns the body inside the mailbox's `<untrusted_email_...>` fence.

The tool is hidden: it is not in the default progressive `tools/list`, and
clients reach it through `list_tools`, `describe_tool` and `use_tool`. The
surface digest moves because a tool was added. No existing tool's input schema
or reply changes, and 3.x clients need no action.

## 4.0.0 (2026-12-31)

Prune two duplicate public tool spellings: search_knowledge_graph (use search_shared_memory or knowledge(action='search')) and call_model (use consult). Both names stop dispatching; their handler functions remain internal. One surviving surface changes output payloads: `list_inference_hosts` and `describe_inference_host` now report `accepts_host_id_from` without the pruned name, and `describe_inference_host` recommends `consult` (previously `call_model`); no input schema changes, and callers that were already using `consult` need no action. Callers of the two pruned names must switch to the surviving spellings named above.

## 5.0.0 (2026-12-31)

Promote start_session from workflow alias to the canonical registration and prune the onboard spelling. start_session keeps its digest envelope (ToolMeta.experience); its input schema digest moves to the onboarding handler's canonical schema (previously the workflow-alias schema narrowed it). Two behavior notes: REST `start_session` now reaches the same dispatch path as MCP (previously the direct HTTP registration sat under `onboard`), so the envelope applies there as it did on MCP, and `start_session(agent_uuid=...)` now takes the middleware PATH 0 passthrough like `identity`, because the name is canonical rather than an alias. onboard stops dispatching. The Python SDK onboarding methods now call `start_session` and unwrap the envelope, so Python SDK callers need no action; the Elixir SDK is transport-level, so its callers that pass `onboard` to `Transport.call_tool/4` must pass `start_session` instead (its `Identity.from_onboard/1` decoder reads the envelope either way).
