# UNITARES public interface contract

**Current contract:** `unitares.interface-contract.v1`, version `4.1.0`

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
drops bounds, concrete defaults and `$defs`, so the `/mcp/` registrar replaces
it with the catalog schema after registration (`src/tool_registration.py`,
`_advertise_catalog_schema`). Dispatch validation is unchanged: the wrapper's
argument model still decides what the transport accepts, and the handler's
Pydantic model enforces the advertised bounds.
`tests/test_mcp_schema_parity.py` diffs the mounted listing against the
catalog per tool and per property. The generated-title policy is the one step
still applied per listing, so that it stays reversible.
`scripts/diagnostics/tool_surface_cost.py` measures the MCP listing and catalog;
a gap is a finding.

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
exception is listed under `success_envelope.opt_in_omissions` with
`applies_when_unset: true`: `sync_state`'s receipt reply, its default since
3.0.0 when no `response_mode`, agent verbosity preference or server override
chooses a shape, omits a routine check-in's cadence `next_action`, and its
absence means "keep the standard check-in cadence".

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
The [3.7.0 entry](INTERFACE_CHANGELOG.md#370-2026-12-26) documents a security exception for diagnostic access.
The document schema family changes only when the contract document’s shape breaks
compatibility, as distinguished below. Raw implementation
names may remain callable for compatibility even when the preferred workflow
alias is the documented integration name.

The two identifiers serve different jobs:

- `unitares.interface-contract.v1` is the schema family. Its `v1` changes only
  for a breaking change to the contract document's shape.
- `version` (the current value is in the header above) is the negotiated
  interface release. Compatible additions
  advance it without forcing clients to learn a new schema family. Every release
  is recorded in [`INTERFACE_CHANGELOG.md`](INTERFACE_CHANGELOG.md).

Parameter descriptions are advertised as a brief: an authored brief if the
field has one (used as written, whatever its length), otherwise the whole
description if it fits in 140 characters, or else its first sentence, cut on a
word boundary with an ellipsis if still longer than 140. `describe_tool` serves the full text. The brief lives inside the hashed
schema, so changing a brief moves its `input_schema_sha256`; a long description
served only by `describe_tool`, or a tool's own description, moves no input
digest. Since 1.5.0, `UNITARES_TOOL_SCHEMA_FIELD_DESCRIPTIONS=full` restores
authored descriptions and `UNITARES_TOOL_SCHEMA_PROPERTY_TITLES=keep` restores
generated titles. Neither restores parameters removed since or guarantees an
older digest. The default title policy applies on each MCP listing as well as
to the catalog; titles are annotations, so validation is preserved while schema
fingerprints still change.

On `/mcp/`, a tool's argument model discards arguments its schema does not
declare (since 3.1.0 the response names them in `unknown_parameters`), so
removing a parameter does not promise a validation error, and removing one a
handler actually reads would silently change results. The exceptions pass
arguments through: `process_agent_update` and its alias `sync_state` keep every
extra argument, and `request_review`, `knowledge`, `store_finding` and
`leave_note` keep named unadvertised keys. Clients generating bindings from the
advertised schema should regenerate them when a release removes parameters.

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
adds a release-entry stub to [`INTERFACE_CHANGELOG.md`](INTERFACE_CHANGELOG.md) and writes a changelog fragment. It refuses an
existing fragment or a nonadvancing version and restores the original files if
generation fails. Finish the compatibility/digest/client-action prose, re-check
the listed skills, then explicitly stamp them with a named verifier. It never
certifies skills on your behalf. Commit all release files with the actual fix.

To regenerate only the artifact from the repository root:

```bash
python3 -m src.interface_contract > docs/interface-contract.v1.json
```

Then run `tests/test_interface_contract.py` and the normal repository test gate.

## Rules set by later releases

These releases set rules that are still in force. Each links its full entry in [`INTERFACE_CHANGELOG.md`](INTERFACE_CHANGELOG.md).

- **Reading your own state needs proof** ([1.21.0](INTERFACE_CHANGELOG.md#earlier-releases-120-through-1330)):
  a pre-onboard self-read never binds from a sticky transport binding, an
  `agent_uuid` argument or an `X-Agent-Id` header; pass your `client_session_id`,
  an `X-Session-ID` header or a verified `continuity_token`. Naming another agent
  through `use_tool` while bound as a different one is refused
  (`identity_mismatch`).
- **Archive and delete name their target** ([1.23.0](INTERFACE_CHANGELOG.md#earlier-releases-120-through-1330)):
  `agent(action='archive'|'delete')` act only on the UUID in `agent_id`, refusing
  `TARGET_AGENT_REQUIRED`, `TARGET_AGENT_NOT_FOUND` or `TARGET_AGENT_UUID_REQUIRED`
  instead of falling back to the caller.
- **Lifecycle changes need ownership or an operator** ([1.28.0](INTERFACE_CHANGELOG.md#earlier-releases-120-through-1330)):
  `agent`'s `archive`, `resume` and `delete` act on the caller's own agent, or on
  any agent with a valid `X-Unitares-Operator` token; a bound session or bearer
  key alone gets `LIFECYCLE_NOT_OWNER_OR_OPERATOR`. `operator` is a
  server-granted tag, not a self-claimed label.
- **Session ids stay out of diagnostics** ([1.29.0](INTERFACE_CHANGELOG.md#earlier-releases-120-through-1330)):
  `list_process_bindings` returns an opaque `client_session_ref`, and
  `admin(action='debug_context')` shows session-cache keys as references.
- **Inferred matches get no credentials** ([1.30.0](INTERFACE_CHANGELOG.md#earlier-releases-120-through-1330)):
  under strict identity, `identity()` withholds `client_session_id` and
  `continuity_token` (`credentials_withheld: {basis, hint}`) for a match made
  only by inference, and `onboard()` refuses such a resume with
  `status: resume_proof_required`.
- **Keyed session ids** ([1.31.0](INTERFACE_CHANGELOG.md#earlier-releases-120-through-1330)): the
  stable `client_session_id` is `agent-{uuid12}-{tag}`. A legacy
  `agent-{uuid12}` id is refused with `stable_session_id_rejected` unless
  `UNITARES_LEGACY_SESSION_IDS` says otherwise; a verified continuity token
  converts it.
- **Observed agents resolve unambiguously** ([1.32.0](INTERFACE_CHANGELOG.md#earlier-releases-120-through-1330)):
  `observe(action="agent")` resolves `target_agent_id` as UUID, then listed
  identifier, then alias, refuses a multi-match with `AMBIGUOUS_TARGET`, and
  shows other callers a redacted id with `uuid_redacted: true`.
- **Paused agents cannot resume themselves** ([1.49.0](INTERFACE_CHANGELOG.md#1490-2026-10-17)):
  `agent(action="resume")` on a paused agent needs a valid
  `X-Unitares-Operator` token; the agent itself gets
  `PAUSE_SELF_RESUME_REFUSED` with the paused-write `recovery` block.
- **No default inference vendor** ([2.0.0](INTERFACE_CHANGELOG.md#200-2026-10-23)):
  `delegate_inference.host_id` defaults to `null`. An omitted host follows the
  operator's inference-hosts policy or a single unambiguous eligible host, and
  otherwise refuses with `INFERENCE_HOST_SELECTION_REQUIRED` (or
  `CONSULT_HOST_SELECTION_REQUIRED` for thorough consultation). Workspace
  diagnostics report unperformed checks as `null`, not as success.
- **Durable checkpoints and idempotency** ([2.4.0](INTERFACE_CHANGELOG.md#240-2026-11-02)): an
  accepted check-in returns a `checkpoint.acceptance.v1` receipt, captured
  before assessment. An optional `idempotency_key` replays identical content
  and refuses changed content.
- **Harness onboarding policy** ([2.5.0](INTERFACE_CHANGELOG.md#250-2026-11-21)):
  `UNITARES_HARNESS_ONBOARDING` (`welcome` or `agent_only`) decides whether a
  harness may request an identity; an adapter treats
  `harness_onboarding_declined` as "leave this session unbound".
- **`sync_state` defaults to the receipt** ([3.0.0](INTERFACE_CHANGELOG.md#300-2026-12-04)):
  `response_mode="receipt"` applies when no `response_mode`, agent verbosity
  preference or `UNITARES_PROCESS_UPDATE_RESPONSE_MODE` chooses a shape;
  `process_agent_update` keeps `auto`.
- **Dropped arguments are named** ([3.1.0](INTERFACE_CHANGELOG.md#310-2026-12-06)): on `/mcp/`, a
  call that sends arguments its tool does not declare gets `unknown_parameters`
  in the response, refusals included. REST, stdio and `use_tool`'s nested
  `arguments` are not covered.
- **Check-ins without an assessor** ([3.3.0](INTERFACE_CHANGELOG.md#330-2026-12-20)): with
  `UNITARES_CHECKIN_ASSESSOR=none`, check-ins return `assessor: "none"` and the
  checkpoint receipt with no verdict, risk or action, reads report
  `last_checkpoint`, and estimator-only tools refuse with `ASSESSOR_DISABLED`.
  Branch on `assessor == "none"`; never read a missing action as `proceed`.
- **Short caller-model block on routine replies** ([3.4.0](INTERFACE_CHANGELOG.md#340-2026-12-22)):
  routine replies trim `caller_model_observation` to six fields; `identity` and
  `check_working_state` (`get_governance_metrics`) return the whole block.
- **Diagnostic access needs proof** ([3.7.0](INTERFACE_CHANGELOG.md#370-2026-12-26)): health and
  process details, fleet scans and connection identity require a proven
  caller.
- **Receipt lookup** ([3.8.0](INTERFACE_CHANGELOG.md#380-2026-12-26),
  [4.1.0](INTERFACE_CHANGELOG.md#410-2027-01-02)): `receipt_only` with the
  original `idempotency_key` and content reports an existing check-in and
  accepts nothing; opt-in `include_assessment_result` attaches persisted
  `assessment_result` once completed (or pending status without a synthetic
  verdict).

## Version history

Dated releases from 1.34.0 live in
[`INTERFACE_CHANGELOG.md`](INTERFACE_CHANGELOG.md); the last entry is current.
