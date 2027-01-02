# UNITARES Identity Ontology

**Status:** Draft for review (v2 — taxonomic rewrite after conversation with operator, 2026-04-21)
**Supersedes:** v1 of this document (commitment-style ontology), and the implicit "UUID-continuous across process-instances" model that `continuity_token` has been enforcing.

---

## Operational contract

Most callers should only need this section. The rest of this document explains
why the contract exists and where the edge cases live.

Strict identity is a write boundary, not a demand that every agent understand
the full ontology:

1. **New driver process:** call `start_session(force_new=true)` and save the
   returned `uuid` plus `client_session_id`.
2. **Same running process:** pass `client_session_id` on check-ins and writes.
   Client adapters should do this automatically. When the minting call
   carries no session or client signal of its own (bearer-token `/mcp/` or
   plain REST with no `X-Session-ID`, `Mcp-Session-Id`, `X-Client-Id` or
   OAuth client id), the `start_session` response reports `tier` weak and
   `caller_proven` false, with `baseline` `fresh_identity`: that describes the
   minting call, which cannot carry the id it is about to receive, not whether
   later calls are threaded. Confirm threading on the next call:
   `check_working_state(client_session_id=...)` returning your uuid as
   `agent_uuid`, or `identity(client_session_id=...)` reporting
   `caller_proven` true. A context compaction is still the same running
   process: keep the `uuid` and its `client_session_id` (see
   [Compaction](#compaction-the-process-continues-the-context-does-not)).
3. **Continuing prior work in a fresh process:** call
   `start_session(force_new=true, parent_agent_id=<prior_uuid>, spawn_reason="explicit")`
   only when there is a real handoff from a finished predecessor.
4. **Short dispatched subagent:** do not mint a separate identity unless it is
   separately governed. If it does onboard, declare
   `spawn_reason="subagent"`, set `parent_agent_id=<driver_uuid>`, and check in
   once before exit.
5. **Persistent/substrate agent:** use the substrate-earned identity pattern.
   Ordinary interactive sessions should not copy it.

Normal agents should not pass `continuity_token`, call bare `onboard()`, treat
names as identity, or declare lineage just because two processes share a host or
workspace. Those are diagnostic/advanced cases, not the day-to-day path.

Vocabulary boundary:

- `uuid` is the server record for this process identity.
- `client_session_id` is the accountable write binding for this running process.
- `parent_agent_id` is a causal inheritance pointer.
- `lineage` means "inherits work from," not "is identical to."
- `continuity_token` is an advanced same-live-process rebind proof.

### Onboard provenance is descriptive telemetry

New identity rows created through `onboard` record
`metadata.onboard_origin`. Its values describe the client entry path:

- `agent`: an ordinary explicit `onboard` / `start_session` tool call. This is
  the unmarked default path.
- `harness_backstop`: the governance adapter provisioned an identity after a
  turn ended without an explicit onboard.
- `orchestrated_resume`: the adapter used its stable orchestrated-anchor resume
  path. The separate `identity_resolution_outcome` says whether that attempt
  actually resumed an existing identity or minted one.

This field is caller-declared observability context, not authenticated
authorship. It never changes identity assurance, authorization, lineage,
governance policy, or verdicts. It is written only when the identity row is
created, so a later resume cannot rewrite the origin; legacy identities and
identities created outside onboard may have no value.

The companion `metadata.onboard_origin_basis` makes the remaining inference
visible. `explicit_argument` means an adapter supplied the marker;
`default_unmarked_call` means the server classified an otherwise-unmarked
ordinary tool call as `agent`. Treat the latter cohort as an inferred upper
bound on agent-authored onboarding, not verified authorship. During a staged
upgrade, deploy marker-producing adapters before the server begins recording
this default so stale backstop calls do not contaminate that cohort.

### Host session is a declared pointer, not identity

An adapter that knows its host's own session id may declare it at onboard as
`host_session: {harness, session_id, workspace?}`. On a freshly minted identity
the server stores it once as `metadata.host_session`, so a reader can tell
which vendor session to resume and where. Like `onboard_origin`, it is
caller-declared context. It never resolves, recovers, binds or deduplicates an
identity, and nothing makes it unique: a resumed vendor session mints a fresh
identity with declared lineage that names the same vendor session, and one
orchestrated identity spans many headless processes. Readers choose among
bindings by time and never treat the two ids as equivalent. Roster reads serve
`{harness, session_id, resumable}` and leave the workspace path in the record.

### A harness asks; the operator decides

An adapter that creates an identity for a session that did not onboard itself
marks the call `harness_request=true`. The server's operator sets whether such
requests are accepted (`UNITARES_HARNESS_ONBOARDING`: `welcome`, or
`agent_only`). Under `agent_only` the server creates nothing for a harness
request and answers `harness_onboarding_declined`; an agent's own
`start_session` is unaffected, and so is a call that resumes an identity that
already exists. The flag is the adapter asking to be held to the policy.
`onboard_origin` is not consulted and stays descriptive. A caller that omits
the flag is treated as an agent, so the policy governs adapters that ask and
is not a boundary against one that does not.

### Spawned-under is where a process ran, not who its parent is

A process started inside an orchestrated conversation inherits that
conversation's thread anchor and is refused it. Its adapter may declare the
anchor at onboard as `spawned_under: {anchor}`. On a freshly minted identity
the server stores it once as `metadata.spawned_under`, with
`is_lineage: false`. It lets a reader group helper identities by the
conversation they ran under. It is an adapter's observation of an inherited
variable: it never becomes `parent_agent_id`, resolves nothing, and grants
nothing. Lineage is still only what a process declares in its own call.

`metadata.source` remains a separate persistence-timing diagnostic:
`identity_v2` means the normal resolver wrote the row immediately, while
`lazy_creation` means a later write persisted an already-live identity on
demand. Neither value identifies who initiated onboarding.

## Identifier reference: which one do I pass, when?

A single agent surfaces many identifiers (`uuid`, `agent_id`,
`structured_agent_id`, `display_name`, `client_session_id`,
`continuity_token`, `thread_id`). They are not interchangeable, and most of
them you should **not** pass on the normal path. This table is the
authoritative "which one when" so callers don't have to reverse-engineer the
resolvers (`src/mcp_handlers/support/agent_auth.py`).

| Identifier | What it is | Pass it when | Never use it as |
|---|---|---|---|
| `client_session_id` | Accountable **write binding** for the running process; returned by `start_session`/`onboard`. | The normal path: every check-in and write from the same live process (adapters do this automatically). | — (this *is* the day-to-day proof) |
| `uuid` (`agent_uuid`) | Immutable server record key; internal storage key. | Resume-by-proof (`identity(agent_uuid=…, continuity_token=…)`) or an operator/admin targeting a specific agent. | A bearer credential on its own — a bare `agent_uuid` resume is refused without a matching token (see "strict" mode). |
| `agent_id` (argument) | Target selector. **Cross-agent: UUID only.** An alias (`display_name`/`label`, `structured_agent_id`, `public_agent_id`) canonicalizes to a UUID *only when it names the caller's own identity*; a cross-agent alias is honored verbatim rather than canonicalized (`require_agent_id`), and whether it then resolves is per-tool: `require_registered_agent` scans registered metadata for a matching alias, while a UUID-keyed lookup such as `get_governance_metrics`'s refuses it (`error_type: unknown_agent`). | You are targeting a **different** agent (cross-agent/admin op) — pass its UUID. For *self*, leave it unset; the session binding resolves it. | Self-identification when you're already session-bound (passing your own label round-trips through alias resolution for nothing). |
| `agent_id` (return field) | The **public structured handle** (`{Model}_{date}` form, e.g. in `identity()`/`onboard()`, the `agent_signature` envelope, and `get_governance_metrics`) — never the claimed `display_name`; the cosmetic label is reported separately under `display_name` (`src/services/identity_payloads.py`, `src/services/runtime_queries.py`). `structured_agent_id` is a compatibility alias that mirrors it exactly. | — (read-only output) | An input proof or a lookup key — the handle is server-derived and cosmetic, and it is not unique per agent; only the UUID is. |
| `structured_agent_id` / `public_agent_id` | Auto-derived model+date style label. | Rarely; only as a human-readable cross-agent reference. | Proof of anything; it is server-generated and cosmetic. |
| listed identifier | What `agent(action="list")` prints for an agent whose UUID it withholds from the caller: `{public_agent_id}_{uuid8}` where the agent has a handle, else its label or display name, else `agent-redacted-<digest>` (`lifecycle.disclosure.listed_agent_identifier`). | Observing another agent whose UUID you do not hold: `observe(action="agent", target_agent_id=…)` resolves it, and answers a caller who is neither the operator nor the observed agent with the same identifier and `uuid_redacted: true` in place of the UUID. Resolution order is UUID, then a server-composed listed identifier, then an alias (label, display name, structured id, bare `public_agent_id`), so a label set to another agent's handle neither receives nor blocks that agent's lookups. An alias names its one live holder ahead of archived or deleted ones. | Proof of anything, or a cross-agent selector elsewhere: other tools still take a UUID. It is not guaranteed unique: `uuid8` is the UUID's first block, and the bare `public_agent_id` is a bucket shared by every agent minted in it. A target that names more than one agent is refused with `AMBIGUOUS_TARGET`, never routed to one of them. |
| `display_name` / `label` | Cosmetic name: one a caller chose, or one the server assigned (at mint, `claude_code-opus_<uuid8>`; on a knowledge write by an agent with no meaningful label, `Agent_<uuid8>`). `label_source` says which (`claimed` / `auto`); the server records the label it assigned, so a claimed name that a collision renamed to the same `<name>_<uuid8>` shape still reads `claimed`. When that rename would reproduce a label the server recorded for this agent (a claim of the bare mint stem, such as `claude_code-opus`, while another agent holds it), the rename takes the uuid's first two groups instead (`claude_code-opus_<uuid8>-<4 hex>`), so it too reads `claimed`. The same holds for the agent's structured id (`{interface}_{model}_{date}_{uuid8}`), generated before the rename when missing. One residual remains: `identity(name=..., model_type=...)` can regenerate the structured id with the model *after* the label is set, so a claim of that model-aware stem, while another agent holds it, on an agent whose structured id lacked the model, can still read `auto`. A later claim (`identity(client_session_id=..., name=...)`) is the name displayed from then on, including after a knowledge write's `Agent_<uuid8>`, and reads `claimed`: the claim clears that write's in-memory auto-name, so this holds even for a claim of the exact string `Agent_<uuid8>`. Agents minted on a server that did not yet run this change (#2478), and lazily persisted mints, carry no record and read `claimed` for the server's label. | Display only. | Identity. "Name is cosmetic" (identity-invariant #4). |
| `continuity_token` | Advanced **same-live-process** rebind proof (signed, carries the `aid` claim). | Resume-by-proof together with `agent_uuid`, in a still-live process. Not the day-to-day path. | A cross-process or cross-channel identity credential (performative — see "Three stances"). |
| `thread_id` | Conversation/thread anchor. Canonical form is the short opaque `t-<16hex>` (`generate_thread_id`, `src/thread_identity.py`). A full-UUID form is **legacy read-compat for server-generated IDs**: it comes from the pre-#483 mint path, may still sit in stored `core.identities.metadata`, and `_track_thread_identity` (`src/mcp_handlers/updates/phases.py`, #484) skips it on read and re-derives the `t-` form on the agent's next update. The server's own mint path no longer generates it, but an explicit `thread_id` hint on `onboard` is accepted without format validation and takes precedence, so a caller-supplied UUID can still be persisted and returned; the two formats are not unified. | Claiming thread membership/position when the caller already knows it. | A substitute for `client_session_id` — a thread groups forks; it is not the per-process write binding. |

> **Agent-facing continuity guidance.** Onboarding leads with the ordinary
> path: use the active transport binding or pass the returned
> `client_session_id`; adapters should inject it automatically. If a stateless
> transport cannot retain that binding, the returned `continuity_token` remains
> available for an explicit same-live-process
> `identity(agent_uuid=..., continuity_token=..., resume=true)` rebind, which
> returns the `client_session_id` to pass on the calls that follow. It is
> not a field to persist or attach to every ordinary tool call, and it does not
> resume identity across process boundaries.

> **Who receives credentials.** A `client_session_id` and a `continuity_token`
> each let the holder act as the agent, so under strict identity (the default)
> `identity()` and `onboard()` return them only to a call that proved ownership:
> a mint, a session or token the caller sent, a UDS substrate attestation, or an
> operator token. A call matched only by inference (an onboard pin keyed on the
> User-Agent, a transport fingerprint, a name or unverified `agent_id`) gets
> `client_session_id: null` and `credentials_withheld` from `identity()`, and
> `onboard()` refuses that resume with `resume_proof_required`
> (`src/mcp_handlers/identity/credential_issuance.py`).

### Canonical resolution order

When the server needs to answer "who is this caller?" the **canonical order
is**:

1. **Explicit `agent_id` argument** (UUID, or an alias the resolver
   canonicalizes to a UUID *when it names the caller itself*) — used to
   *target*, and for cross-agent ops it is honored verbatim so ownership
   checks can run downstream. Honored verbatim means exactly that: a prebind
   path may bind the **caller**, but must never overwrite a caller-supplied
   target with the identity it resolved (`_preserve_explicit_target`).
   Deliberately NOT canonicalized for cross-agent targets: resolving a label
   to a UUID is the lookup-by-label primitive removed in 2026-04, where two
   agents sharing a name silently collapse onto one record. Cross-agent
   therefore means UUID, and an unresolvable target is refused rather than
   guessed.
2. **Session-bound context identity** — the UUID the dispatch middleware bound
   for this request (from `client_session_id` / sticky transport binding /
   `continuity_token`).
3. **Refuse / unbound** — under `STRICT_IDENTITY_REQUIRED` an unresolved write
   returns a typed identity-required refusal; it does **not** auto-mint. The
   refusal's recovery depends on why nothing resolved, and both transports
   pick it from the resolver's result through one builder
   (`identity_bootstrap.unbound_call_refusal`):
   - *Session miss* (nothing is bound to the session the call named). The
     recovery keys on what the caller itself sent. With no
     `client_session_id` of its own on the call, it leads with retrying with
     the id `start_session` returned (then the `identity(agent_uuid,
     continuity_token, resume=true)` rebind that hands it back), and offers
     `start_session(force_new=true)` only to a process that never called
     `start_session`. With a caller-sent id that names nothing, repeating it
     cannot help, so the rebind leads, and the mint is for a process that
     cannot rebind (it never called `start_session` here, or it no longer
     holds its uuid and `continuity_token`).
   - *Refused resume* (the session names an identity and the resolver
     refused it): the hint names the cause, such as the hijack guard's reason
     or a substrate-anchored resident resuming over HTTP instead of its UDS
     socket.
   - *Server-side failure* (the resolver raised, returned nothing usable, or
     could not read the session table): retry; onboarding is not offered.

   `identity` follows the same rule although it is how a caller asks who it
   is. A call with no proof signal and no `force_new` gets
   `status: identity_required` with `surface_context.minted: false`: no agent
   is created and none is named, and a `name` sent with it is not saved. A
   `client_session_id` the REST route wrote into the call is not a proof
   signal. A call with no proof signal mints only when it sends
   `force_new=true`; with `STRICT_IDENTITY_REQUIRED=false` it mints without
   it. A `parent_agent_id` on such a call does not ask for a mint (`/mcp/`
   drops it from `identity`); lineage is declared on `start_session`. A call that does
   carry a signal is resolved first, and one that resolves to no agent still
   mints: a `client_session_id` or `agent_id` that names none, or a `name`
   sent with a session header that has nothing bound. That is a known
   exception to this rule (`onboard` refuses the same session miss). A
   `parent_agent_id` sent with a proof that resolves resumes that agent and
   does not mint.

   A named `agent_uuid` reaches the PATH 0 ownership check whether or not
   `resume` is set, unless `force_new=true` without a true `resume` asks for a
   different agent. That check is governed by `UNITARES_IDENTITY_STRICT`, not
   `STRICT_IDENTITY_REQUIRED`: under `strict` a bare UUID is refused and
   nothing is minted; under `log` or `off` it resumes that UUID.

   (Pre-`pre_onboard` *reads* with no proof short-circuit to unbound without
   resolving at all — they never produce a cacheable identity. Session
   headers are judged alike on both transports: only `X-Session-ID` proves a
   read. A client-sent `Mcp-Session-Id` is connection-scoped, and an
   `X-Client-Id` header or OAuth client id names a client, not a process, so
   none of them does. Both read gates apply one predicate,
   `identity/session.transport_session_is_read_proof`, to the source that
   actually produced the session key. Argument-level proof is judged by each
   gate: a `client_session_id` the caller sent and a verified
   `continuity_token` prove a read on both. An `agent_uuid` argument and a
   UUID `X-Agent-Id` header are not read proof on either transport: each names
   an agent without proving who is calling, and the session-key derivation
   ignores both, so `/mcp/` counting them resolved such a read on the
   transport's own signals (the onboard pin, or a connection's
   `Mcp-Session-Id`) and served that binding's state. Neither gate consults
   the sticky transport binding for a pre_onboard read either: it is server
   inference, and consulted first it answered a proof-less read from a binding
   an earlier call established (on `/mcp/` when the client sends its own
   `Mcp-Session-Id`, which Claude Code subagents share with their parent, or
   over UDS on the bare fingerprint; on REST when the body carries a null or
   empty `client_session_id` and no session header). So a pre-onboard
   self-read never shows state from a binding the server only inferred. An
   unbound read's `next_action` is keyed on why nothing bound, with the
   recovery the strict refusal gives for the same resolver result: a session
   miss as above, a server-side failure retried with no onboarding offered, a
   refused resume named with its reason. See
   `src/mcp_handlers/middleware/identity_step.py` and the REST parity guard in
   `src/http_routes/access.py::_resolve_http_bound_agent`.) Through `use_tool`, a target
   resolves its session as it does named directly: the nested path does not
   copy the transport session into `client_session_id`. It does not apply the
   target's `/mcp/` argument schema, though, so an argument that schema drops
   (`agent_id` or `agent_uuid` on the metrics tools) still reaches a nested
   target.

The three resolvers in `src/mcp_handlers/support/agent_auth.py` are
**specializations of this one order**, not independent priority schemes —
read them against the canonical order above:

- **`compute_agent_signature`** (read/signature path) — steps 1→2, then
  returns `{"uuid": None}` instead of auto-generating. It also refuses to
  resolve when the binding was `server_inferred` (sticky/fingerprint) and the
  caller gave no explicit identity, so a low-assurance read does not get
  stamped with a borrowed UUID.
- **`require_agent_id`** (write gate) — steps 1→2, with alias→UUID
  canonicalization for self-references and verbatim pass-through for
  cross-agent references; step 3 is auto-generation in legacy mode and a
  typed refusal under strict mode.
- **`require_registered_agent`** (write + existence verify) — runs
  `require_agent_id` first (so the same 1→2→3 order), then adds an existence
  resolution layer: direct UUID lookup → alias scan over registered metadata
  → context-bound fallback → trusted middleware `identity_result`.

If you are writing new code that needs the caller's identity, prefer the
session-bound context (`get_context_agent_id()`) and let these helpers apply
the canonical order — do not invent a fourth resolution scheme.

## Opening stance

This document does not commit to a single ontology of agent identity. It describes what kinds of continuity exist in the system, distinguishes the ones that are earned from the ones that are performative, and opens a research agenda for inventing what would turn the performative kinds into earned ones.

It is written under the constraint of the **Synthetic Life Axioms** (KG `2026-04-02T05:13:26.577769`). The operative compression is:

> **Build nothing that appears more alive than it is.**

Every claim of continuity below is evaluated against whether it passes that rule.

## Three stances

| Stance | Mode | Examples in this system |
|---|---|---|
| **Performative** | Behave as if continuity holds, without verification. | `continuity_token` as resume-credential; workspace-scoped auto-resume; label-as-identity. |
| **Descriptive** | Report what is actually continuous; stop faking the rest. | Process-instance boundaries honored; lineage declared, not continuity claimed. |
| **Inventive** | Build mechanisms that make claimed continuity *earn* its claim. | Behavioral-continuity verification; statistical lineage; substrate-anchored identity; honest memory integration. |

Performative violates axioms #3, #5, #10. Descriptive honors those prohibitions but is reductive on its own. Inventive is the project. **Descriptive is the floor; inventive is the goal.**

## Layered taxonomy of continuity

Identity in this system is not one thing. It is a bundle of partially-independent continuities, each with its own substrate, its own decay, and its own earning criteria. **No single layer is identity.** Identity is the shape of the layers together.

### Five layers

| Layer | Substrate | How it earns | Decays when |
|---|---|---|---|
| **Process-instance** (subject) | running runtime; context window; live EISV accumulator | automatic — present whenever the process runs | process ends |
| **Substrate** | persistent hardware, disk, DB, configuration | embodied or deployed state that survives restarts | hardware replaced; DB rebuilt; deployment destroyed |
| **Role** | cosmetic label + policy attached to the label (tags, permissions, schedules) | declaration + adoption by the fleet | role retired or relabeled |
| **Memory** | files, KG entries, self-knowledge records keyed by agent or role | record-keeping + **integration** by later process-instances | records deleted; never integrated |
| **Behavioral** | EISV trajectory, calibration curve, decision distribution | sustained consistent behavior over many observations | behavior diverges from lineage fingerprint |

### Observations on the layers

- **Process-instance continuity** is the only layer that is phenomenologically continuous. It is also the shortest-lived. All other layers can survive process death; none are stronger than process-instance continuity *during* a process's life.
- **Substrate continuity** is the strongest layer for embodied agents and the weakest for ephemeral ones. Lumen has dedicated hardware; Vigil has a plist and a binary; a Claude Code tab has a context window. These are not equal substrates.
- **Role continuity** is social, not material. It persists as long as the fleet agrees it does.
- **Memory continuity** can be honest (records persist and are *integrated*) or performative (a fresh process reads a file and *claims* to be the prior one). Axiom #12 is the gate: **memory earns identity when later process-instances integrate it into their behavior, not merely reference it.**
- **Behavioral continuity** is the strongest earned-over-time layer. A sequence of process-instances under a role that consistently exhibits the same fingerprint is something like identity — statistical, accrued, verifiable from outside.

## Worked examples

The administrative label "resident" collapses genuinely different continuity
profiles and should not carry ontological weight. The table retains Steward as a
historical case; its Mac-to-Pi sync loop was retired on 2026-09-13.

| Agent | Process-instance | Substrate | Role | Memory | Behavioral |
|---|---|---|---|---|---|
| **Claude Code tab** (this process-instance) | per-conversation | ~none (MEMORY.md only) | label shared across tabs | persistent files | accrues within conversation; discards on exit |
| **Vigil** (cron every 30min) | per-invocation, minutes-long | plist + binary on disk | stable; role-level policy | KG + audit trail | accrues over many invocations under role |
| **Sentinel** (launchd continuous) | long-running; weeks | plist + binary + live process | stable | KG + audit trail | accrues within process; restart is rare |
| **Watcher** (event-driven hook) | per-trigger, seconds-to-minutes | hook binary | stable | audit via commits | weak — bound to LLM call, not trajectory |
| **Steward** (retired; formerly in-process in gov-mcp) | bounded by gov-mcp lifetime | gov-mcp process + DB | role attached to gov-mcp identity | KG + DB | accrued with parent MCP |
| **Lumen** (embodied on Pi) | per boot, weeks | **dedicated hardware + DB + config** | strong; voice + personality attached | extensive self-knowledge, KG, DB | accrues richly over embodied time; hardcoded UUID reflects substrate commitment |
| **Task-spawned subagent** | per-spawn, short | none | inherits from parent | contributes to parent's KG surface | weak — too short for trajectory |

### What this makes visible

- **Lumen is qualitatively distinct** from other agents lumped as "residents." Dedicated hardware + hardcoded UUID + embodied role is a *different shape*, not just a bigger Vigil. The hardcoded UUID is not a bug — it is the substrate making a commitment that lesser substrates cannot make (axiom #11, "let embodiment anchor expression").
- **Vigil and Watcher are closer to subagents than to Lumen.** Their process-instances are ephemeral; their continuity is entirely at the role + memory + behavioral layers, accrued across many fresh process-instances.
- **Sentinel is a long-lived-subject case.** Steward was another while its sync loop ran; both illustrate process-instance continuity extending beyond a short invocation.
- **Claude Code tabs and task-spawned subagents** are the purest process-instance-only cases — almost no substrate, almost no role investment, almost no behavioral accrual.

"Resident" remains a useful deployment label (launchd-registered, fleet-managed). It is not an ontological category.

**Implementation note (2026-06-14):** this is now literally true in code — the
resident roster is deployment configuration, not a hardcoded fleet. Named
residents (incl. Lumen) are declared via the `UNITARES_RESIDENTS` env var and
the resident-progress probe via `UNITARES_RESIDENT_PROGRESS_MANIFEST`, both
empty by default. A fresh install inherits no operator-specific identities and
no N=1 calibration classes; the reference fleet is opt-in. See
`docs/operations/resident-roster.md`.

## Earned vs. performative today

### Earned

- **Lumen's substrate continuity** — dedicated hardware anchors the role (axiom #11).
- **Role continuity** — for agents with stable labels and fleet agreement.
- **Memory continuity** — where records persist in files/KG/DB *and* later process-instances integrate rather than merely cite (axiom #12).
- **Behavioral continuity within a single process-instance** — EISV trajectory accumulates honestly.

### Performative

- **Cross-process-instance identity via `continuity_token` / auto-resume** — violates #3 and #5.
- **Cross-channel identity** — token minted under one harness honored by another has no shared substrate to stand on.
- **Label-as-identity** — treating `Claude_Opus_4_7_20260419` as an agent rather than a role.
- **Behavioral-continuity-by-UUID-match** — current trust tier assumes N observations under one UUID means N observations of the same subject; under process-instance ontology it means N observations across potentially many subjects sharing a role.

## Research agenda (the inventive stance)

Each item is a candidate for turning performative continuity into earned continuity. **None are committed to here.** These are problems to be opened.

1. **Behavioral-continuity verification as primary identity primitive.** A process-instance claiming lineage must exhibit behavior consistent with the lineage's fingerprint over N observations before identity is conferred. Memory-as-file is not enough; behavior-as-evidence is the earning mechanism. Candidate tool: `verify_lineage_claim(claimed_parent, observed_behavior) -> confidence`.

2. **Honest memory integration.** A fresh process-instance says "I inherit memory from X; I am not X; the memory anchors my operation." Not a flourish — a structural posture. Identity can be claimed retroactively if behavior earns it; not before.

3. **Statistical lineage (identity as integral, not point-value).** Many fresh process-instances under a role, each with declared lineage and observed behavioral consistency, accrue into something functionally identity-like over time. This is how role-level trust already works, but it is not yet first-class — we aggregate by UUID, not by behavior-under-role.

4. **Substrate-earned identity (Lumen's pattern, formalized).** For agents with dedicated substrate (hardware, DB, config), substrate persistence + sustained behavioral consistency + declared role is sufficient to earn continuity across process-restarts. The hardcoded-UUID pattern is the declarative form of this. Formalize it as a governance-recognized pattern, not a special case.

5. **Memory-deepening-reality tooling (axiom #14).** Make memory integration real, not theatrical. Candidates: forced re-derivation (a resuming process re-derives prior conclusions from raw KG, not just accepts them); behavioral backtests (new process runs prior queries and compares answers); self-knowledge reflection (process reports what it inherited vs. produced fresh).

Each is a multi-quarter design problem. None are urgent. All would, if done, let UNITARES claim that the continuity it enforces is *earned*, not stylized.

## Implications for the current system

The taxonomy + axioms provide a gate for each existing mechanism:

- **Keep, honor, extend:** substrate-anchored agents (Lumen); role-level trust; behavioral trajectories within process-instance; lineage declaration.
- **Retire or repurpose:** `continuity_token` as resume-credential; auto-resume from `.unitares/session.json`; cross-channel token acceptance; label-as-identifier flows; `bind_session` (other consumer of continuity_token).
- **Invert:** `resident_fork_detected` event — fire when a resident restart *lacks* lineage, not when it declares it.
- **Re-interpret (not re-derive):** trust-tier calculation (`src/trajectory_identity.py compute_trust_tier`) — math survives within a process lifetime; window norms change since most process-instances will never accumulate 200+ observations. Substrate-anchored agents like Lumen may need a separate calibration pool.
- **Audit for performative assumptions:** KG provenance (`agent_id` stamping in `src/storage/knowledge_graph_postgres.py`), orphan archival heuristics (`src/agent_lifecycle.py`), PATH 1/2 anti-hijack machinery (`src/mcp_handlers/identity/`), fleet calibration aggregation paths.
- **Research (from the agenda above):** behavioral-continuity verification; honest memory integration; statistical lineage; substrate-earned identity formalization; memory-deepening tooling.

A sequenced plan for these belongs in a separate document. The taxonomy + axioms let planning proceed without re-opening ontology.

### Lineage is causal, not coincidental

Lineage records a real causal event, not the fact that two process-instances
share a workspace. A fresh session onboards fresh — `onboard(force_new=true)`
with no `parent_agent_id` — and stays `lineage_state: no_lineage_declared` by
design. Declare a parent only when a causal relationship actually exists:

- **Dispatched subagents** declare `parent_agent_id=<dispatcher UUID>,
  spawn_reason="subagent"` (usually set by the dispatcher).
- **A deliberate handoff from an EXITED prior session** declares
  `spawn_reason="explicit"` — the successor inherits a predecessor that has
  finished.

Onboarding helpers do not promote cached UUIDs to parent declarations. A
caller that knows the causal relationship supplies it explicitly through
`start_session`/`onboard`. Thread assignment uses the descriptive `new_session`
default when no reason has been supplied, even if a parent was declared.
Onboarding recovery paths can supply their own descriptive reasons, such as
`auto_onboard_no_session` or `orchestrated_thread_anchor`; thread assignment
preserves them. Neither the client name nor existing thread nodes establish
compaction or dispatch.

Liveness gates the declaration: declaring a **currently-live** agent as parent
is rejected at onboard (`lineage_coincidental_rejected`) for a succession
claim, because a live agent is then a concurrent sibling, not a predecessor.
The canonical relationship registry (`src/identity/lineage_semantics.py`)
distinguishes three cases:

- dispatched children (`subagent`, `dialectic_reviewer`, `dispatch`) permit a
  live parent because the dispatcher is expected to remain running;
- `compaction` is a context continuation and also permits a live parent;
- succession (`explicit`, `new_session`) requires an exited parent. Unknown
  reasons receive no exemption and are liveness-checked (fail closed).

The reason is still a declaration, not dispatch proof. Orchestrator-vouched
process evidence remains the stronger future primitive. A genuine serial
handoff to an exited predecessor is accepted and remains provisional until
R1's behavioral-continuity check confirms it.

### Compaction: the process continues, the context does not

A context compaction replaces the conversation with a summary while the host
keeps running. It splits the process-instance layer of the taxonomy above:
the runtime, its transport connection, its session cache and its
`client_session_id` continue, and the context window does not.

The identity follows the runtime (operator decision, 2026-10-22). A compacted
session keeps its `uuid` and keeps passing its `client_session_id`. The
adapters' `SessionStart` hook names the existing binding on a `compact` start
for both Codex and Claude Code, and their tool hooks inject it.

`start_session(force_new=true, parent_agent_id=<own uuid>,
spawn_reason="compaction")` remains for a compaction whose binding cannot be
recovered: the session cache is missing or unusable, and no
`client_session_id` survives in the summary. It is not the normal path. A
write refused because the agent passed a `client_session_id` it reconstructed
is not evidence that the binding is gone; omit the argument so the hook
injects the cached one, or inspect it with `identity(client_session_id=...)`.

What an agent says about its own continuity across a compaction, whether it
feels like the same agent or a new one, is a report and not evidence for
either answer. The summary that carries it across is a memory-layer record,
and the axiom #12 caveat applies: from the inside, integrating a summary and
reading one fluently are not distinguishable. Agents have reported both, and
agents have acted on both: identities declaring `spawn_reason="compaction"`
exist, and some of them followed hook guidance that missed a live binding.
Until 2026-10-22, sessions that kept their identity across a compaction left
no record of the compaction at all, so the two choices could not be compared.
An adapter that sees a compaction with a usable binding now reports it on the
identity-bound host-observation route (`POST /v1/runtime/observe`,
`observation_kind="context_compaction"`), stored in `audit.events` as
`runtime_observation.context_compaction` with no EISV or session-activity
effect. `scripts/diagnostics/compaction_outcomes.py` pairs each recorded
compaction with what followed: `minted` (a `spawn_reason="compaction"` child),
`kept` (the identity acted again: a check-in, a knowledge write, a
consult or a direct inference call) or `no_later_activity`. The outcome
describes the record, not the agent's view of itself, and a compaction without
a usable binding cannot be recorded, so it does not appear.

The agent's view is recorded beside it where an adapter asks for it. An
opt-in continuity probe puts one question to the agent in the compaction
context: same running process, new process, or cannot tell. The adapter then
reads the agent's answer from the end of that turn and records it on the same
route (`observation_kind="context_compaction_probe"`), keyed to the
compaction by the identity and time it was recorded on. Any bound identity can
post an answer naming any compaction, so the report counts only answers from
the compacted identity or a `spawn_reason="compaction"` child it minted after
that compaction; others are ignored and counted. A turn that ends
without an answer is recorded as `no_answer`, which is the hook's note, not
the agent's report. The report shows each answer beside its outcome and counts
how often they are consistent: `same_process` with `kept`, `new_process` with
`minted`. Consistency is not accuracy, for two reasons. The question is asked
with the compaction guidance above in the same context (`guidance_present`),
so the probe cannot read what an agent would say unprompted. And `kept` is
mostly the hook's doing: the Stop hook that records the answer then checks in
on the cached identity. So `same_process` beside `kept` is what guidance and
hook produce together. The informative cells are the others. A `same_process`
answer beside a `minted` outcome points to a mechanical cause, such as a
reconstructed `client_session_id`, rather than a belief. A `new_process` or
`cannot_tell` answer is the agent departing from the guidance it was given.

### Cross-role lineage envelope (role families)

Lineage declaration is gated at onboard by a cross-role pre-check
(`pre_check_cross_role`, `src/identity/lineage_lifecycle.py`): a successor
may only declare a parent whose **role family** matches its own. The unit
of enforcement is the family, not the atomic class tag, because tags
encode two different things — *role* (ephemeral process vs. resident vs.
embodied) and *lifecycle stage within a role* (S8a promotion renames
`ephemeral → engaged_ephemeral` on engagement). Promotion is a lifecycle
stage, not a role change: a promoted parent remains the same kind of
thing its successor is, and severing lineage on promotion would punish
exactly the agents that earned engagement (audited 2026-06-10: every
`lineage_cross_role_rejected` event on record was this false positive).

The families (`ROLE_FAMILIES`, `src/identity/trajectory_continuity.py`):
the ephemeral cohort (`ephemeral`, `engaged_ephemeral`, reserved
`session_like`) is one family; `embodied` and `persistent` are each their
own family — substrate-to-substrate lineage (a Lumen declaring a resident,
or vice versa) remains cross-role. Unknown tags are strict by default:
they match only their own kind until explicitly placed in a family, and
any tag-rename promotion path must keep source and target in one family
(pinned by `test_role_family_map_covers_promotion_path`).

What the envelope protects is R1's shared-operating-envelope assumption
(per `r2-honest-memory-integration.md`): trajectory-continuity scoring
compares EISV dynamics assuming comparable operating conditions. A
within-role lifecycle stage does not violate that assumption; a role
change does.

### Transport-level continuity (a performative layer, named as such)

For clients that do not echo `client_session_id`, the server bridges
argument-less calls back to an onboarded identity via a short-TTL Redis
pin keyed on the transport fingerprint (`recent_onboard:<ip:ua>`, with
client/model-scoped variants — `set_onboard_pin` /
`lookup_onboard_pin`, `src/mcp_handlers/identity/session.py`). By this
document's own taxonomy that mechanism is **performative**: it treats
"same fingerprint" as "same subject" without verification. It is kept
because it makes the common case (one interactive driver per host)
work; its assumptions and decay conditions are stated here so they are
properties, not surprises:

- **One driver per fingerprint.** Co-resident process-instances —
  Task/Agent-tool subagents, concurrent terminal sessions — share the
  fingerprint and violate the assumption. The fingerprint cannot
  distinguish them, by construction.
- **Subagent onboards do not displace the pin.** An onboard that
  *explicitly declares* `spawn_reason="subagent"` writes the pin
  only-if-absent (SET NX). This is matched against the declared
  argument only: a parent or existing thread nodes do not declare a
  dispatch. An omitted reason defaults to `new_session`, so a fresh
  driver's succession onboard can replace its dead predecessor's
  still-live pin (incident class: 2026-06-10, where the inverse —
  unconditional writes — let each council subagent capture the
  driver's resolution; ~50 driver check-ins scattered across seven
  subagent identities).
- **Honor-system boundary.** A subagent that omits `spawn_reason`
  keeps the displacing write; a non-echoing subagent resolves to the
  driver's pin and its stray argument-less writes land on the driver
  (contamination of one surviving stream — recoverable — rather than
  fragmentation of the driver across ephemeral identities, which is
  not). Both residuals vanish for conforming subagents.
- **Staleness edge.** A dead driver's pin survives until TTL expiry
  (lookups refresh TTL while anyone keeps resolving through it), and a
  subagent's NX write will not clear it.
- **The authoritative path is not the pin.** Echoing
  `client_session_id` (resolution step 2) yields `tier: strong`;
  pin-resolved calls are honestly labeled
  (`session_source: pinned_onboard_session` /
  `continuity_claim: resumed_by_recent_onboard_pin`, tier weak-medium).
  Long-running drivers should record the `client_session_id` their
  onboard returns and pass it on every call.
- **Under `STRICT_IDENTITY_REQUIRED` the pin does not carry a check-in.**
  A `sync_state` / `process_agent_update` whose binding was server-inferred
  (pin, fingerprint, sticky cache, transport-injected session id) is refused
  unless the resolved agent is exempt from caller proof (substrate-earned, or
  dedicated substrate: `is_exempt_from_caller_proof`), and the refusal points
  the caller back to the `client_session_id` its `start_session` returned. A
  high- or critical-severity `store_finding` / `update_finding` on such a
  binding gets the same refusal. For `update_finding` the severity gated is
  the effective one, the higher of the stored and requested values
  (`_effective_update_severity`), so an update that raises a finding into
  high or critical takes that refusal. A low- or medium-severity
  `store_finding` or note on a server-inferred binding is recorded under the
  anonymous writer id rather than the inferred agent. A low- or
  medium-severity `update_finding` there resolves its writer to the anonymous
  id too, but the update stores no writer, so the finding keeps its original
  author. Neither is refused, whether or not strict identity is on
  (`_resolve_low_friction_writer`), and in neither case does the pin
  attribute the write. An exempt resident's `store_finding` or note keeps
  its attribution.
- **`tier: strong` on an echoed `agent-{uuid}` is itself a
  performative claim across a process boundary — a known, bounded
  over-claim, named here so it is a property and not a surprise.** The
  stable session string is copyable, so the server cannot distinguish
  "the process that minted this string echoing its own" from "a
  co-resident process presenting it." (It is no longer derivable from
  the UUID: the keyed form `agent-{uuid12}-{tag}` needs the server's
  key, `src/mcp_handlers/identity/stable_session.py`. The legacy
  `agent-{uuid12}` form was derivable, and is refused by default.) The
  `strong` / `caller_proven: true` stamp the echo earns is therefore
  the *same* "same string = same subject" leap as the pin above, taken
  at a higher tier: honest *within* a live process, unverifiable
  *across* one. This is not a gap to be closed by a better bearer
  credential. Nothing an ephemeral process-instance can carry across
  its own boundary is more than a copyable string, so **no honest
  `strong` cross-process credential exists for a non-substrate agent —
  by construction, not by omission.** The echo is nonetheless retained
  at `strong` because it is the only signal that disambiguates *which*
  co-resident driver is calling — the fingerprint pin above cannot, it
  collides across co-resident process-instances — and because the live
  blast radius is near-zero (no caller cross-process binds; the
  explicit cross-process bind path sees no real traffic). Read the
  tier as best-available *operational binding strength*, with
  `caller_proven` as the separate cryptographic claim that, for this
  source, the server cannot actually verify. The honest endpoint for
  an agent that genuinely needs strong cross-process identity is the
  substrate-earned pattern (Appendix) — kernel-attested and
  non-copyable — not a bearer token; a copyable cross-process token
  would only relocate this over-claim. Until such agents migrate
  there, UUID/lineage redaction stays load-bearing rather than
  defense-in-depth. `STRICT_IDENTITY_REQUIRED` now defaults on, and
  whether its write-gate should keep accepting this binding is a
  separate, evidence-driven question, not one this document resolves.

### Pre-mint recovery: preferring a stale resume over a fresh fork

The pin above decays on a 30-minute TTL. When it lapses,
`derive_session_key` drops from `pinned_onboard_session` to the bare
`ip_ua_fingerprint` tail, the derived key rotates, PATH 1/2 miss, and the
dispatch middleware used to retry with
`force_new=True, spawn_reason="dispatch_auto_mint"` — a fresh UUID for an
agent that never went anywhere. The identity had not changed; only the key
had. Consequences were exactly the fragmentation this document exists to
prevent: EISV trajectories restarting, KG entries from one agent reading as
strangers', and (2026-07-01, outcome `524032fd`) a `record_result` write
landing on a phantom UUID with `success: true`.

`recover_identity_before_mint` (`src/mcp_handlers/identity/resolution.py`)
is the last stop before `uuid.uuid4()`. It consults the two
fingerprint-anchored records that survive a key rotation — the live onboard
pin's `agent_uuid`, then an `identity_anchor:<fp>` record written on a
genuine resume with a TTL that deliberately outlives the pin's — and
adopts one instead of minting.

By this document's taxonomy the anchor is **performative for exactly the
same reason the pin is**, and inherits the pin's decay conditions verbatim
(it reuses `_build_pin_fingerprint_candidates`, so client/model scoping and
the co-residency collision are identical). Four constraints keep it from
being worse than the bug it fixes:

- **Only resumed identities are anchored, never mints.** Anchoring a
  `dispatch_auto_mint` UUID would make a phantom *sticky*.
- **Adoption is verified, not asserted.** The candidate must exist in
  PostgreSQL, be `active`, and clear the substrate-over-HTTP gate (#802) —
  this rung must not become the one path that hands out a resident's UUID
  over HTTP.
- **A refused resume is not a missing one.** Recovery runs on
  `session_resolve_miss` only. A resume that a hijack guard rejected
  (`resume_rejected_hijack_guard`, #1319) stays rejected; recovering there
  would hand the guard a fingerprint-shaped bypass.
- **It narrows minting, it does not abolish it.** With nothing recoverable,
  a fresh mint is the honest answer — and is now logged at WARNING
  (`[MID_SESSION_MINT]`) plus audited, because the 2026-07-01 incident was
  invisible precisely because that mint was silent.

A recovered call re-threads the `client_session_id` the identity was
onboarded under, marked transport-injected: recovery is server inference and
must not launder into `caller_asserted` proof for the strict write gate.
`UNITARES_IDENTITY_ANCHOR_RECOVERY=0` restores the old mint-on-miss
behavior; `UNITARES_IDENTITY_ANCHOR_TTL` tunes the anchor lifetime.

## Open questions

- **Trajectory portability.** When a prior process-instance's trajectory informs a successor's priors, is the successor inheriting identity or inheriting data? Answer probably depends on whether the successor *integrates* the prior's trajectory (identity-adjacent, per axiom #12) or merely *reads* it (data-only).
- **Subagent ephemerality rule.** Task-spawned subagents don't accrue enough behavioral signal to earn lineage verification before exit. Their parent's verification of the returned result is the substitute. Is this principled or pragmatic?
- **Paper positioning.** This taxonomy + axioms framing may belong in paper v7 as the animating thesis rather than as implementation detail. Worth re-reading v6.8.1 §6.7 against this before deciding.

## How to change this document

Edits welcome. Two things should not change without re-opening the whole frame:

1. **The three stances** (performative / descriptive / inventive) — the organizing axis.
2. **The axioms as gate** — axioms are load-bearing.

Everything else — the five layers, the worked examples, the earned/performative assignments, the research agenda — is negotiable and probably wrong in specifics.

Reference this document from:
- KG discoveries that touch identity (link by ID, not paraphrase)
- paper v6.9+ glossary (mirror here; cite axioms as independent source)
- code comments written under the old performative model

---

## Appendix: Pattern — Substrate-Earned Identity

**Status:** Draft v1 (formalizes R4 from `plan.md`).
**Instantiates:** Lumen today; generalizable to any agent with dedicated persistent substrate.
**Axiom grounding:** #11 (let embodiment anchor expression), #3 (do not stylize what has not yet earned continuity), #14 (let learning deepen reality, not theater).

### What the pattern is

An agent earns cross-process-instance continuity when **all three** conditions hold:

1. **Dedicated substrate.** The agent runs on substrate that is uniquely associated with its role and persists across process restarts. "Dedicated" means: the substrate is not shared with other role-distinct agents, and the substrate state (hardware, config, DB rows, accumulated files) would be meaningfully altered by the agent's cessation. Hardware (Lumen on a specific Pi), dedicated DB schema, or dedicated deployment slot qualify. A shared file-system directory or shared DB row does not.
2. **Sustained behavioral consistency across restarts.** Observed behavior under the role (EISV trajectory shape, calibration curve, decision distribution) remains within a verifiable envelope across N ≥ threshold process-restart boundaries. The envelope is calibrated per-pattern-adopter, not fleet-wide.
3. **Declared role continuity.** The agent declares which role it is adopting at onboard. The role's history (memory, policy tags, schedule) is attached to the role, not to any specific governance-identity.

When all three hold, the agent may claim substrate-earned continuity across its process-instance boundaries. The governance system recognizes this claim by relaxing the default "fresh process-instance = fresh UUID with declared lineage" rule: the agent may carry a stable UUID across restarts (the "hardcoded UUID" form), because the substrate is doing the continuity work that the UUID on its own cannot.

### Declarative form

The hardcoded-UUID convention is the declarative form of the pattern: the agent's deployment specifies a fixed UUID, and each process-instance of the agent claims that UUID at onboard rather than minting fresh. Under this ontology, that is not a cheat — it is the substrate declaring, structurally, that this UUID refers to the substrate's long-running role, and that the substrate itself is the continuity-bearer.

Any agent using the hardcoded-UUID form MUST meet the three conditions above. A configuration that hardcodes a UUID without dedicated substrate, without behavioral verification, or without declared role continuity is the performative case the pattern is specifically designed to distinguish from.

### Governance recognition

Substrate-earned agents are treated specially in two respects:

1. **Separate calibration pool.** A substrate-earned agent's EISV norms are calibrated against its own lineage, not against the fleet. Its `embodied` (or equivalent substrate-commitment) tag signals this to aggregation paths. Fleet-wide statistics that mix substrate-earned and session-like agents are misleading and should be explicitly labeled as such.
2. **Inverted `resident_fork_detected` semantics.** For a substrate-earned agent, a fresh process with the declared UUID is the normal case (restart). The event should fire when a fresh process claims the UUID without presenting the substrate commitment — i.e., the substrate check fails — not when the UUID collision itself occurs.

### Test cases

The pattern holds when:

- **Lumen.** Runs on dedicated Raspberry Pi hardware. Sustained behavior across reboots observed for weeks (KG contributions under the `Lumen` role accumulate coherently). The role "Lumen" is declared at each onboard. Hardcoded UUID reflects the substrate's commitment. **Pattern holds.**

The pattern fails when (synthetic test cases):

- **A Claude Code tab configured with a hardcoded UUID in `session.json`.** No dedicated substrate (context window dies with tab; no persistent deployment). No sustained behavior across restarts (each tab is a fresh mind). Role not declared — label is shared across many tabs. **Pattern does not hold.** The hardcoded UUID is performative.
- **A resident agent (Vigil) on a shared launchd deployment, sharing DB schema and file namespace with another distinct-role agent.** Substrate is not dedicated in the pattern-required sense. **Pattern does not hold** — Vigil operates under the per-process-instance-with-lineage rule instead.
- **A fresh hardware deployment of a new Lumen-like agent on day 1.** Substrate may be dedicated, role declared, but sustained behavioral consistency not yet established (fewer than N restarts). **Pattern does not hold yet.** The agent operates under the default rule (fresh UUID per restart with declared lineage) until it accrues enough substrate-tenure to qualify.

### What this pattern does not license

The pattern is narrow by design. It does NOT license:

- Cross-channel identity (a substrate-earned agent on one harness cannot lend its UUID to a process-instance on another harness).
- Identity transfer (substrate-earned continuity is not portable to a different substrate; moving Lumen's UUID to a different Pi without migration breaks the pattern).
- Label-based identity claims (the pattern requires the three conditions; label alone is insufficient).
- Covering a history gap (if a substrate-earned agent is offline for a period that exceeds the behavioral envelope's staleness threshold, re-adoption requires earning, not just resuming).

### Open questions for this pattern

- **What N is right?** Minimum restart-count before the pattern is earnable. Probably class-conditional; Lumen's high-substrate case may earn earlier than a DB-only-substrate case.
- **Envelope width calibration.** What EISV-trajectory drift is within-envelope vs. out-of? Needs empirical work from the production fleet (blocked until more substrate-earned agents exist).
- **Substrate migration protocol.** If Lumen's Pi is replaced (hardware failure, upgrade), how does the new substrate inherit the pattern? Candidate: declared migration event + lineage to prior hardware + N' restarts on new substrate to re-earn. Out of scope for v1.
