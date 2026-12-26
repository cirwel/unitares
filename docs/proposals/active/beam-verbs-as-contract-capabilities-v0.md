# BEAM verbs as contract capabilities — v0

**Status: draft, design-only. Accounting and mint-site scope are settled;
delivery and provenance shapes below are proposed for implementation review.**
Nothing here authorizes a cutover, changes Wave 3's scope, or proposes retiring an HTTP route. It asks one
question and proposes an answer to be argued with.

**Review history:** two adversarial passes (2026-08-28), followed by the
2026-08-30 dialectic recorded in §8e and merged in PR #2032. The 2026-09-07
source review for #1998 proposes the bounded shapes in §§6 and 8g; it does not
certify their implementation.

The document was written in a single pass from a reading of the tree. The first source
re-derivation folded four blockers where they land: the mint-time assurance
gate (§2, §7), `inbox` being a consuming mutation with an unresolved ack/retry
gap (§8, §9, §11), the contract-representability gap (§4), and a corrected risk
statement for widening `validate_path` (§9). A third pass on 2026-08-29 added
§8a-c: a concurrency defect that neither original candidate addressed, a third
candidate for §8, and the gaps that section still does not cover. A second
source re-derivation found
four more constraints: an agent-facing lease mutation cannot inherit the live
route's permissive `:log` authorization (§7), `status` needs an agent-visible
scope and redaction contract (§3, §7), timer separation belongs at the
accountable dispatch boundary rather than in a duplicate SDK client (§5, §6),
and retries need a stable logical operation with a fresh single-use attestation
per attempt (§8). §5 was subsequently settled by the operator on 2026-08-29.
Claims outside the reviewed citations should still be treated as unverified until
re-derived from the tree.

One `consult(purpose="critique")` pass was run on 2026-08-28 (consultation
`d1e98e34`, route `ollama` / `gemma4:latest`, `cost_class: local_free`,
degraded from `thorough` to `standard_local` because `privacy=local` forbids the
cloud lane). **That is advisory tool evidence and explicitly not peer review** —
the tool returns `can_satisfy_peer_review: false`, and `request_review` is the
governed verb. Three of its findings survived checking and are folded into §2,
§3 and §11; §9's `validate_path` prerequisite was found while checking it, not
by it. Two of its objections were refuted against the source and are recorded in
§13 so the next reader does not re-raise them.

**The question.** Which lease-plane (BEAM) operations should become agent-facing
capabilities in `unitares.interface-contract.v1`, which must stay reachable only
as plane machinery, and what has to be settled *before* either.

---

## 1. Why this exists

The tree currently holds **three different answers to this question**, none of
them written down as a rule:

| Surface | Reachable how | Verdict encoded in the code |
| --- | --- | --- |
| Dialectic phase / resolve | `dialectic` MCP tool → Python → `POST /v1/dialectic/{phase,resolve}` (`src/mcp_handlers/dialectic/beam_resolve_client.py`, called from `dialectic/session.py:204` and `handlers.py:134`) | BEAM verb behind a capability — **yes** |
| `agent:/` presence lease | Server-side side-effect on the onboard/check-in path (`src/mcp_handlers/identity/agent_presence_lease.py`) | BEAM verb behind a capability — **deliberately no** |
| `/v1/msg/send`, `/v1/msg/inbox` | Raw HTTP with out-of-band credentials only (`post "/v1/msg/send"` and `post "/v1/msg/inbox"` in `elixir/lease_plane/lib/unitares_lease_plane/http_router.ex`) | **unanswered** |

The middle row is the one to read carefully, because it is easy to mistake for a
precedent and it is not one. `agent_presence_lease.py` *does* mint the identity
attestation server-side (`_mint_presence_attestation`, line 145) — that half is
the pattern this document wants to generalize. But its module docstring is
explicit that the call is kept **off** the tool path on purpose:

> The heartbeat is a raw HTTP side-effect to the lease plane. It deliberately
> does NOT route through any governance-tool / check-in / activity path, so it
> cannot feed loop-detection or the auto-heartbeat activity tracker (the Dec
> `reply_to_question`/dialectic false-positive class). It is a lease side-effect,
> not a high-impact agent action.

So the existing evidence says: *mint server-side, yes; put lease traffic on the
tool path, no.* Both halves are load-bearing and §5 and §6 are why.

## 2. The argument for exposing anything at all — the credential dance

For an agent to send a message on `/v1/msg/send` today, unassisted:

1. Establish identity — over MCP.
2. `POST /v1/lease-holder/attest` on the **Python** server, authenticated with
   `UNITARES_HTTP_API_TOKEN`, presenting its continuity proof. Governance
   verifies (`recertify_strong_tier`) and mints a request-bound Ed25519
   `lat.v1.*` attestation. Per `src/lease_attestation.py`, "the signing seed
   stays in governance."
3. `POST /v1/msg/send` on the **BEAM** node with the shared
   `LEASE_PLANE_BEARER_TOKEN` *and* `x-unitares-identity-proof`.
4. BEAM verifies via `FederatedIdentityVerifier` against governance-published
   keys.

Two servers, three credentials, four steps — and the identity that roots the
whole chain was established over MCP at step 0. **The chain exists because the
agent left the MCP session.** A capability collapses it: the identity middleware
has already resolved the caller, governance mints internally, one hop to BEAM.
The attestation stops being something an agent must orchestrate.

**The collapse is only sound if the mint keeps the assurance bar the four-step
version already sets — and "the middleware has resolved the caller" does not
clear it.** Step 2 is not ceremony: `/v1/lease-holder/attest` refuses to mint
unless `recertify_strong_tier` passes — a valid, *unexpired* continuity token
whose `aid` equals the claimed holder, i.e. a caller-presented cryptographic
proof (`src/http_routes/lease_identity.py:110-122`). A resolved MCP identity
can be a much weaker thing: the middleware will resolve a caller from a
server-inferred binding — a transport-fingerprint pin, a sticky-cache hit, a
transport-injected CSID — and the assurance layer marks exactly those
`caller_proven: false` and never-strong
(`src/mcp_handlers/updates/phases.py:136-152`). An internal mint that signs
whatever the middleware resolved would launder that weak binding into a strict
BEAM proof: `authorize_strict` on the msg routes would then grant sender
identity — and another agent's inbox — on the strength of a fingerprint guess.
**Rule: the internal mint gates on strong, `caller_proven` assurance, the same
bar `recertify_strong_tier` enforces on the HTTP path, and refuses anything
less.** What the capability collapses is the agent-side orchestration, never
the proof requirement.

The reason collapsing is safe rather than merely convenient is that the
attestation is **request-bound**: its claims cover the method, the path, and the
SHA-256 of the exact body bytes, and it "cannot be replayed even within the
validity window" (`src/lease_attestation.py:14-16`), with BEAM returning
`:identity_proof_replayed` on a reused proof. A collapsed call therefore carries
exactly the same binding as the four-step version — the steps were never what
made the proof strong.

There is a second-order reason, and it is the stronger one. Agent-to-agent
messaging ran over the knowledge graph for months, and
[`agent-message-transport-v0.md`](agent-message-transport-v0.md) documents the
damage: on 2026-08-27, 49 of 60 KG writes were channel traffic, evicting genuine
open findings from `scan-actors.sh`'s six-row window.

Why the KG? The honest version of this claim is weaker than it wants to be. What
is measured is that the KG *was* the reachable surface and *was* the one used;
the inference that reachability is what selected it is a claim about motive, and
no telemetry establishes motive. **Read it as the best available explanation,
not as a measured cause** — §12's first disconfirmer is precisely the test that
would refute it. It is offered because the alternative explanations are weaker,
not because it is proven: nobody chose the KG for its addressing, its read
state, or its lifetime, since it has none of the three.

If that reading holds, leaving the correct substrate behind a bearer token and a
signing dance recreates the same pressure, aimed the other way.

## 3. The proposed split

The discriminator is **not** "is it implemented on BEAM."

It is honestly **three** tests. An earlier draft hid the first by listing
"operator authority" as though it were a caller shape. It is not — an operator
is a caller like any other; what excludes force-release is the *authority the
action requires*, which is a property of the operation. The third test prevents
"an agent can choose it" from externalizing every low-level state transition.
So, in order:

1. **Does the action require an authority an agent cannot hold?** If yes, it is
   never a capability, whoever calls it. This is what excludes force-release,
   and it would still exclude it if only agents ever called it.
2. **Is there an agent mid-loop who decides to do this?** If no, there is no
   caller for a tool to serve, and it stays plane machinery.
3. **Can the operation be expressed as stable agent intent without making the
   caller mirror plane lifecycle or receive internal state?** If no, it is not
   ready for exposure even when test 2 passes. A consuming inbox needs
   acknowledgement semantics; a lease mutation needs strict object ownership;
   a status read needs an explicit visibility contract.

Substrate never enters any test. Keeping them separate matters because they
disagree on at least one case: a lease *handoff* is an agent decision (test 2
passes) whose completion is enforced by a timeout supervisor the agent does not
control, which is why §11 flags it as the least certain row below.

**Candidates for exposure** — agent decisions, subject to the blockers below:

- `msg/send` — after idempotency and principal derivation are defined
- `msg/inbox` — after the consumer, replay/progress contract and principal
  derivation in §§8b and 8g are implemented and verified
- `lease/status` — separately, after its agent-visible response is scoped and
  redacted
- lease mutations — `acquire`, `release`, `handoff/offer`, `handoff/accept` —
  only after strict ownership and §6's activity-provenance boundary are real
- dialectic session/phase/resolve — already exposed; formalize as a contract
  record rather than a flag-gated client

**Never expose** — operator authority:

- `/v1/lease/force-release`. `http_auth.ex` gives it a separate elevated token,
  mutually exclusive with the ordinary bearer, enforced at the auth layer
  ("standard bearer must NOT permit force-release"). Putting it in a model's
  context contradicts `agent-message-transport-v0.md` §3, "a message carries no
  authority."

**Never expose** — plane machinery with no agent caller:

- `effect_executor`, `effect_reconcile`, `effect_recovery`, `file_write_executor`
- `handoff_timeout`, `dialectic_saga_reaper`, `identity_nonce_reaper`,
  `dialectic_liveness`

These run *between* calls. They have no caller to be a tool for.

**Keep as an internal side-effect** — the `agent:/` presence heartbeat, for the
reason its docstring already gives (§6).

## 4. Shape

The end state this document wants is a capability record in
`unitares.interface-contract.v1` whose coordination authority is the BEAM
route and whose agent-facing adapter preserves governance assurance. The
adapter is part of the security boundary, not a disposable forwarding shim.
**That composite implementation is not representable today, and an earlier
draft of this section overstated how close it is.** `_capability_record`
(in `src/interface_contract.py`) can only describe tools that exist in the
`@mcp_tool` registry:
`get_public_tool_definitions` filters every definition against that registry,
the record's `implementation` field is the alias-resolved *Python tool name*,
its `kind` is only ever `workflow_alias` or `canonical_tool`, and
`transport_names` assigns the same public name to every transport. Nothing in
the contract can name a BEAM route as an implementation, and nothing in the
dispatcher can route a contract entry anywhere except a registered handler. So
the choice is explicit, not assumed away:

- **(a) Extend the contract and the dispatcher** — a new record `kind` (e.g.
  `beam_route`) or backend-authority field names the route while an adapter
  still performs assurance, principal derivation, exact-byte serialization,
  minting, and error normalization. Honest about the composite end state, but
  real surgery on `interface_contract.py` and the call dispatcher, both
  CI-pinned artifacts with a checked-in canonical serialization.
- **(b) Accept a thin registered security adapter** — a `@mcp_tool` handler
  performs those same checks and forwards the authorized operation. It is
  representable today with zero contract changes; the record truthfully reports
  `canonical_tool`, while BEAM remains the coordination authority.

This document leans **(b)** for the first slice — contract machinery should be
extended for a second consumer, not speculatively for the first, and naming a
route directly must never imply that governance's security adapter may be
bypassed. It records the disagreement with its own earlier draft rather than
hiding it.

Two conventions this must follow:

- **Consolidated action-router tools**, one per noun (`msg`, `lease`) — like
  `knowledge` and `dialectic` — not eight new names on a registry that already
  carries 43 registered tools plus 8 workflow aliases, 13 of them advertised in
  the default `progressive` mode.
- **Stakes classification is mandatory, not optional.** Every new `(tool,
  action)` pair needs an entry in `src/mcp_handlers/stakes_table.py`, which
  fails closed to `high` for unknown pairs. The table is currently inert (no
  gate consults it) but is the port-survivable artifact, and `export_table()` is
  the single authoritative serialization point for the Elixir side when the gate
  mechanism is re-expressed there.

## 5. ⛔ The measurement hazard — settle this first

**BEAM operations are already forwarded into `audit.tool_usage`, and the last
time that happened it corrupted three independent readers.**

From #1955 (2026-08-28): `agent:/` presence leases — ~913/day, 100%
`holder_class=process_instance` — are forwarded into `audit.tool_usage` as
`lease.*` rows by the BEAM outbox forwarder. Every surface that aggregated that
table without splitting on `holder_class` read heartbeat substrate as
tool/coordination throughput:

- **4 of the top-10 "most used tools" were `lease.*` rows**, with
  `lease.acquire` at #2 (~45k/7d) — ~72% of non-poller "tool usage." The
  orchestrator's true coordination share is ~0.035% of lease rows all-time.
- **`adoption_kpi` onboard_conversion** counted `lease.*` as `did_anything`, so
  a heartbeat-only agent scored as active. Six agents flip over a live 14-day
  window; true bounce was understated.
- **`unitares_doctor` `failure_label_live`**: the forwarder hardcodes
  `success=true` on these rows, so in a partial outage heartbeat volume alone
  cleared the 10k floor and fired a WARN on rows that *cannot* be false.

This is not a metrics nit. `CLAUDE.md`'s measurement-authority section names the
adoption gate specifically as a surface whose zeros were produced three times in
one month by defects (#1414, #1424, #1442) and never once by real disinterest.
Making BEAM verbs into capabilities will put their volume under the same keys as
agent tool calls, on that exact surface.

**Rule: exposure must not be the change that decides what "tool usage" means.**
What counts as a tool call once a lease acquisition is a capability is a
deciding standard, and per the shared contract a deciding standard is stated as
a choice *before* it is applied, by the operator — not chosen silently and
reported afterwards as the method. The original candidates were the following;
the operator subsequently selected (c) in the decision block below:

- **(a)** One explicit capability dispatch counts once; the outbox forwarder
  stops projecting lease-plane execution events into `audit.tool_usage`, so
  there is one row per logical agent act. Plane events remain canonical in
  `lease_plane.lease_plane_events` and carry correlation provenance instead.
- **(b)** Capability calls count, forwarder rows stay, and every reader splits on
  provenance — the #1955 fix generalized rather than repeated per reader.
- **(c)** Capability calls are recorded under a separate key entirely and never
  enter the tool aggregate.

### ✅ Operator decision, 2026-08-29 — (c)

**Capability calls are recorded under their own key and never enter the tool
aggregate.** Recorded as an operator choice, taken before any exposure work and
not derived from analysis in this document.

The stated reason: `audit.tool_usage` keeps meaning "an agent called a tool,"
which is the reading `adoption_kpi` and the doctor's failure classifier already
depend on, and no reader has to remember to split. (b) was declined precisely
because its failure mode is the one #1955 measured — readers *forgetting* the
split — and generalizing a fix does not stop the next reader from being written
without it. (a) was declined for this slice as a larger coordinated change to
the forwarder, not because it is wrong.

The accepted cost, stated so nobody rediscovers it as a defect: **capability
volume is invisible in the existing tool views until a view is built for it.**
A zero in those views will therefore mean "not counted here," never "not used" —
state 3 of the four the shared contract names, and not evidence of anything
about demand.

This closes §5 as a blocker on sequencing step 1. It does not close §8.

## 6. ⛔ The loop-detection hazard

Distinct from §5 and worse, because it reaches a governance decision rather than
a dashboard. `agent_presence_lease.py` keeps its heartbeat off the tool /
check-in / activity path so it "cannot feed loop-detection or the auto-heartbeat
activity tracker (the Dec `reply_to_question`/dialectic false-positive class)."

Origin is assigned at the accountable entrypoint, not inferred from the endpoint
or holder class. `_refresh_presence` in
`src/mcp_handlers/identity/agent_presence_lease.py` automatically acquires after
a failed heartbeat, including on onboarding/check-in paths. An acquire therefore
does not by itself establish agent dispatch. Sharing the SDK's low-level client
is safe; routing maintenance through a registered capability handler is not.

**Proposed bounded context: `capability.execution_context.v1`.**

| Field | Contract |
| --- | --- |
| `schema` | Fixed version above. |
| `origin` | Closed enum `agent_dispatch`, `maintenance`, `unknown`; observed entry path, never motive. |
| `operation_id` | Opaque UUID stable across retries of one logical operation. |
| `caused_by_operation_id` | Optional one-hop causal UUID; not identity lineage's `parent_agent_id`. |
| `actor_agent_uuid` | Derived acting principal where one exists; absent for machinery without an actor. Existing holder/subject stays separate. |
| `request_digest` | Fixed-length hash of method, path and canonical material request, excluding proofs and this context; omitted for internal events without a request. |

Governance persists the authoritative dispatch fact under a separate capability
key (for example `capability.dispatch` in the existing forensic audit sink).
BEAM persists execution context with the mutation event in its existing atomic
transaction/outbox boundary. A dispatch is not proof of commit; a committed
execution is not another agent decision. Reuse non-secret S22 harness/episode
context where available, without copying identity ancestry or credential-valued
session strings into each event (`src/provenance_context.py`).

**Correlation is not authority.** Strip or ignore caller-authored origin/actor
assertions at the accountable entrypoint. The legacy attest route signs a
caller-provided body hash: a signed body alone cannot prove capability dispatch.
Matching principal, operation ID, action and material digest correlates an
execution with a known governance operation, but does not prove the entry path
of an individual attempt. Without source-authenticated entry context, copied
plane origin remains unverified; trusted origin stays in governance. Neither an
arbitrary UUID nor S22 `governance_mode="explicit"` promotes it.

The implementation invariants follow the settled §5(c) choice:

- Each logical explicit dispatch contributes at most once to an enrolled
  activity consumer and writes **zero ordinary tool-usage rows**. Dispatch
  persistence and consumption need idempotency; an audit sink alone does not
  supply exactly-once processing.
- Automatic acquire, reacquire, renew, heartbeat, timeout, reaper and polling
  remain maintenance, even when caused by an earlier dispatch. A new maintenance
  operation gets a new ID and may retain one causal link. It must not inherit
  agent origin through task-local context or an old lease's `audit_session`.
- Retries and outbox replay create no additional logical agent activity. Activity
  is not reconstructed from endpoint names or the plane outbox.
- Every transport's recorder must keep capability calls out of ordinary tool
  sinks, including behavioral JSONL and the applicable BEAM forwarder projection.
  `audit_only=True` still writes `audit.tool_usage` and is insufficient. For new
  provenance-aware execution and its maintenance, exclude the plane projection;
  this does not authorize a global rewrite of unrelated raw-route accounting.
- Mark historical/missing origin unknown and expose persistence errors. Missing
  provenance is not inactivity; an unknown mutation result is not failure.
  Maintenance stays structurally outside activity hooks even during telemetry
  failure. These are acceptance obligations, not claims about today's forwarder.

## 7. Identity: what changes, what must not

**Invariant: governance mints, the agent never holds a credential.** This is the
half of `agent_presence_lease.py` that generalizes. An agent must not be handed
`LEASE_PLANE_BEARER_TOKEN`, a signing seed, or a `lat.v1.*` attestation.

**Invariant: minting requires strong, caller-proven assurance (§2).** The
middleware having resolved *an* identity is not sufficient input to the mint.
The internal mint gates on the bar `recertify_strong_tier` sets on the HTTP
path today — a caller-presented, unexpired cryptographic proof — and a
server-inferred binding (`caller_proven: false`: fingerprint pin, sticky-cache
hit, injected CSID) is refused, not signed. A test must pin that the capability
path cannot mint from a binding the attest route would have rejected.

**Invariant: agent-facing authorization is fail-closed even while an existing
raw route remains in compatibility mode.** The lease surfaces run
`IdentityBinding.authorize/4`, which is env-gated across `:off` / `:log` /
`:enforce`, and the live plane runs `:log` — verify, warn, serve anyway. That is
an existing server-caller rollout posture, not a safe authorization contract
for new agent reachability. A strong attestation authenticates the caller; it
does not authorize that caller to release or hand off another holder's lease
when BEAM merely logs the mismatch. Existing raw-route behavior need not change
as a side effect of exposure, but every agent-facing mutation must enforce
holder/recipient ownership in the same serialized operation as the BEAM
mutation. A Python preflight, or a BEAM check followed by an independently
scheduled mutation, is insufficient because either creates a
time-of-check/time-of-use gap. The mechanism — a strict agent route, a strict
dispatch context, or an equivalent BEAM-side gate that passes the authenticated
principal into the mutation — remains implementation work; fail-closed atomic
ownership does not.

**Invariant: acting-principal fields are derived, not caller-authored.** The
agent-facing schemas do not accept `sender_agent_uuid`, the inbox's
`recipient_agent_uuid`, or an acquire's `holder_agent_uuid`; the adapter derives
them from the same strong caller-proven identity that gates minting. Release and
handoff may accept opaque object IDs, but BEAM must strictly verify the current
holder or intended recipient before mutating. The existing msg routes already
use `authorize_strict/3`; a wrapper must preserve that strictness without asking
the agent to restate who it is.

**Blocker: define the agent-visible `lease/status` view.** The raw status route
is bearer-authenticated but not identity-bound, and `present_lease` includes
`holder_agent_uuid`, `holder_pid`, `audit_session`, and `substrate_state`.
Read-only is not the same as safe to expose. Before `status` becomes a
capability, the contract must state which surfaces a caller may query and which
fields are returned or redacted; wrapping the raw response is not acceptable.

Boundary tests must prove that weak assurance cannot mint, caller-authored
principal fields cannot change the acting identity, every mismatched
holder/recipient mutation refuses even while the compatibility route remains in
`:log`, and the status capability cannot return fields outside its declared
view. Those are conformance tests for the boundary, not a commitment to a route
or adapter design.

## 8. Failure posture: no fallback for mutations

Wave 3a's proxy (`src/wave3a_beam_proxy.py`) uses a 500ms timeout then falls
back to the Python implementation. That is correct for the read-only handlers it
was designed for and **wrong for a lock**: a fallback that reimplements
exclusion is two lock implementations racing.

`beam_resolve_client.py` also falls back — to `pg_resolve_session` — and that
one is legitimate, but only because Python owns a B-4 guard protecting the
terminal row in either path. **The guard is what makes the fallback safe, and it
does not generalize.** For `lease` and `msg` mutations the failure posture is
refuse, not fall back.

**Refuse-not-fallback does not resolve the ambiguous-commit case, and `msg` has
two of them.** `inbox` is not a read: `Repo.inbox/2` atomically claims a
recipient's pending rows — one statement sets `delivery_state='delivered'`
before returning them, using `FOR UPDATE SKIP LOCKED`
(`inbox/2` in `elixir/lease_plane/lib/unitares_lease_plane/repo/messaging.ex`). A timeout between BEAM's commit and the
caller's receipt makes that mail **unreachable through the normal inbox query**
until `purge_expired_messages` reaps it at TTL (same module); refusing
the retry does not bring those rows back into the inbox. The rows are not
physically destroyed at commit, which matters: a design that reads by cursor
rather than by claim can still see them. `send` takes no caller-supplied
idempotency key — `send_message` omits `message_id` on insert
(`repo/messaging.ex`) and migration 069 line 103 supplies
`DEFAULT gen_random_uuid()` — so retrying an ambiguous timeout can post the
same message twice.

Neither gap is an argument for keeping the credential dance: the raw HTTP
caller faces both today. **But the reason the earlier draft gave for urgency
was wrong, and it is worth stating plainly rather than quietly deleting.** That
draft asserted a capability makes retries *routine* — "adapters retry on
timeout; a human copy-pasting curl does not" — as though it were an observed
property of this plane. It is not. No `msg` adapter exists. The one existing
caller refuses to retry by design: `_call_beam` in `src/wave3a_beam_proxy.py`
documents itself as *"No retries — §3.2 is 'single attempt, hard timeout,
fallback to Python.'"* And the lease SDK retries exactly one condition —
`agents/sdk/src/unitares_sdk/lease_plane/client.py:301,312-313`, *"Only
`held_by_other` triggers retry"* — never an ambiguous timeout.

The honest form of the argument is **conditional**: idempotency is required *if
and when* ambiguous-result retries are promised to a caller. That is a choice
about the adapter we have not built yet, not a fact about the plane as it
stands. It still has to be settled before `msg/send` ships, because the
capability's contract is what creates the expectation — but it is a decision to
make, not a hazard already present.

Original candidates, before the proposed selection in §8g: **(a)** two-phase claim/ack
(inbox returns rows under a delivery lease, a second call acknowledges, unacked
rows redeliver after a timeout); and **(b)** an idempotency key on `send`
(caller-supplied, uniqueness enforced by the transport). "Refuse" only covers
the case where the mutation is known not to have happened.

### 8a. Concurrency depends on the consumer contract

`FOR UPDATE SKIP LOCKED` returns disjoint row sets (`Repo.inbox/2`). That is
appropriate for competing workers; sharing a recipient principal does not itself
make partition a defect. For one logical receiver, a lost response after a claim
still hides that batch from subsequent inbox calls. Send idempotency cannot fix
this read-path problem. Claim/ack can fix it only with stable claim-operation
replay and an explicit active-batch/competing-consumer contract (§8f).

A future adapter may introduce overlapping polls or retries. That is a conditional
design concern, not observed behavior of a nonexistent msg adapter; the existing
SDK retries only `held_by_other`, not ambiguous timeouts.

### 8b. Proposed first inbox: non-consuming cursor reads (c)

The consumer is **one authenticated principal and one logical receiver**. Follow
[identity ontology](../../ontology/identity.md) and
[harness substrate plurality](../../ontology/harness-substrate-plurality.md): ordinary
new processes receive fresh identities, and lineage inherits work, not mailbox
authority. A common role, workspace or parent UUID cannot select another inbox.
This contract does not redefine substrate-earned identity exceptions. Multiple
legitimate sessions acting for a principal must coordinate its logical receiver;
it is not an implicit competing-worker or fan-out service.

Propose `delivery_mode: "cursor_v1"` on the existing strict inbox route. Omitted
mode retains the raw v0 consuming contract. Cursor mode derives the recipient
from proof and reads all retained, unexpired rows regardless of `delivery_state`,
with an index matching that access pattern. The server returns rows and a proposed
next cursor without advancing shared progress. The receiver serializes its
checkpoint only after durable retention or disposition of the contiguous prefix,
and deduplicates work by `message_id`.

Replay is guaranteed only within retention while the authorized receiver polls
and preserves progress. TTL can expire unread mail. Cursor loss requires explicit
rescan and deduplication, not an empty-inbox inference. Claiming a row provides
at-most-one claim, not exactly-one actor or exactly-once external effects;
cursor reads similarly do not grant work authority.

**A deterministic total order is insufficient: publication must be safe.** A late
commit must never appear below an already returned cursor. Timestamp/UUID order
and bare `BIGSERIAL` fail this requirement: A allocates 101, B commits 102, a
reader checkpoints 102, then A commits 101. This is a concurrency counterexample,
not an observed incident; see [PostgreSQL sequence semantics](https://www.postgresql.org/docs/17/functions-sequence.html).
A narrow implementation can serialize allocation and insertion with a
per-recipient counter row lock held through commit. Every writer must participate,
purge must not reset counters, and existing rows need a migration/cutover rule.
An equivalent proven publication protocol is acceptable.

Atomically enforce a per-recipient depth/byte admission bound and expose honest
retention/gap information. TTL bounds age, not burst volume or reaper backlog;
delivered rows already remain until TTL, so this is not a new retention duration.
Do not prioritize read-first on the premise that duplicate sends are merely noisy:
send and inbox have independent safety contracts (§9).

### 8c. What this section still does not cover

Named so the next reader does not mistake the list above for complete:

- **No sender-side delivery visibility.** A sender cannot distinguish read from
  lost, so the documented "a later poll can reconstruct it" recovery has no
  trigger. A query of the current `delivered` marker cannot distinguish receipt
  from a lost response, so sender status alone does not repair this gap.
- **"Reconstructible by a later poll" is asserted, not enforced.** Nothing stops
  an agent putting the only copy of a decision in a 64 KB envelope. Requiring a
  `ref` to durable state, and stating the loss semantics in the tool
  description, would help describe recovery, but a valid reference string does
  not establish that its target persists or is discoverable.
- **Recipient addressing.** If an address names a role rather than a process,
  restarts and rebinds silently change who consumes.

**Retry invariant: the logical operation is stable and the authorization is
fresh.** Every retry carries the same server-enforced operation identity — a
send idempotency key, a claim/ack token, or an existing lease operation's
stable identity — but a newly minted single-use `lat.v1.*` attestation bound to
that attempt's exact bytes. An operation with no stable retry identity remains
blocked until one is defined. Reusing the attestation turns lost-response
recovery into a replay refusal; changing the operation identity turns it into a
duplicate mutation. Tests must pin both halves together.

### 8d. Prior art for (b) — and one piece to avoid

Added 2026-08-30 from the review recorded in §8e. Verified directly rather than
taken from the verdict.

- **Reuse:** `elixir/agent_orchestrator/lib/agent_orchestrator/postgres_idempotency_ledger.ex`
  already implements the shape (b) needs — `INSERT ... ON CONFLICT (key_hash)
  DO UPDATE`, a `spec_digest` compared against the stored one, and
  `RETURNING spec_digest, execution_id, state` so the caller learns whether it
  reserved or replayed. Preferably simplified into the message insert's own
  transaction rather than run as a second round trip. Do not copy its expired-key
  re-reservation behavior without satisfying §8g: purging a receipt must not let
  a stale retry silently become a new send.
- **Do not reuse:** governed-effect dedup. Its own docstring
  (`governed_effect.ex`) states that dedup is *"best-effort at the shadow stage
  — `audit.events` has no unique constraint on the key, so a true concurrent
  double-propose can still produce two rows; constraint-backed uniqueness
  arrives with the Phase 4 table."* Same-key-same-digest replay and
  same-key-different-digest conflict are the right semantics, but the
  enforcement is not there yet, so it cannot back a uniqueness guarantee.
- **`lat.v1` attestations:** per-attempt authorization only. They are
  request-bound and single-use by design, which is precisely why they cannot
  double as operation identity — see the retry invariant in §8c.
- **Dialectic saga invariants** (payload hashing, one in-flight claim, guarded
  replay) are worth borrowing only if (a) is selected.

### 8e. Review record — 2026-08-30

Dialectic session `4de62e1513fff9ff`, reviewer `DialecticReviewer_d0711023`,
backend `codex:host-adapter`, `degraded: false`. Verdict: **rejected**, with
the paused agent's agreement recorded and the session left open — a paused
agent cannot clear its own session over a standing rejection.

Four findings, each re-derived against `origin/master` `4e1b652b` before being
written into this document:

1. **The retry premise was unsupported.** Corrected in §8 above. This was the
   load-bearing claim of the section and it was an assumption about adapters in
   general presented as a fact about this plane.
2. **§8b and §9 contradicted each other** on whether (c) was adopted. Corrected
   in §9 at that time; neither (a) nor (c) had then been chosen. §8g records
   the subsequent proposed first-slice shape.
3. **"Permanently consumes" overstated the failure.** Rows persist to TTL;
   the loss is of inbox visibility. Corrected in §8 above, and it slightly
   *favours* (c).
4. **Citation precision** on the server-generated `message_id`. Corrected in §8
   above.

Recorded here because the errors were in text this RFC had already carried
through two prior adversarial passes and one merge. A reviewer that only
confirms is not doing the job; this one changed four claims and improved a
fifth — the duplicate-responder trade now in §8b, which no earlier pass caught
because the earlier passes and the author shared the same framing.

**Resolved 2026-08-30T02:30Z, `action: resume`.** The reviewer ratified on the
stated ground that the response "satisfies the central objection through
independently described tree evidence, not mere assent." It also noted that the
author's condition list was *abbreviated*, and that ratification is subject to
the fuller set below. That distinction is the reason this subsection exists: an
agreement reached by deferring would have resolved the session just as cleanly
and left the document wrong.

### 8f. Ratified conditions — binding on the `msg` slices

These are the resolution's conditions, not suggestions. The first three are
discharged by the corrections above; the last three are obligations on work not
yet done, and the **test lists are part of the condition**, not commentary.

1. ✅ Correct §8's citations, the inbox-loss wording, and the retry premise.
2. ✅ Restate the retry argument as conditional — required *if* ambiguous-result
   retries are promised, not because capability exposure creates them.
3. ✅ Record (c)'s duplicate-responder trade and correct the storage claim.
4. ⬜ **Keep authorization separate from operation identity.** A retry retains
   the operation key and the exact material request, but mints a fresh
   single-use `lat.v1` attestation. Tests required: concurrent sends,
   response-loss retry, digest conflict, **idempotency storage unavailable**,
   and attestation replay. The storage-unavailable case is the one most easily
   forgotten — an idempotency layer that fails open silently is worse than none,
   because callers will have been told retries are safe.
5. ⬜ **Choose the consumer and delivery contract before exposing `msg/inbox`.**
   For (c): a publication-safe total order (§8b) and a caller-presented cursor;
   reads must not advance it; any cumulative advance only after durable processing of a
   contiguous prefix. Tests required: duplicate responders, same-cursor
   concurrency, lost responses, cursor loss, pagination, TTL expiry.
6. ⬜ **If (a) is selected**, declare whether a recipient is a single logical
   consumer or supports competing consumers, and require a stable claim
   operation ID, fenced claim generations, late-ack rejection, redelivery, and
   either one active batch per recipient or an explicit disjoint-delivery
   contract.

### 8g. Proposed implementation contract — source review, 2026-09-07

For #1998, select sender-scoped idempotency plus (c) for the proposed first
capability slices. This records a design recommendation for review, not deployed
guarantees or authorization to expose leases. The §8f obligations remain binding.

**Send:** retain an operation key before the first attempt. Enforce uniqueness
on `(derived_sender, operation_key)` and atomically commit a versioned canonical
material-request digest and original result receipt with insertion. The digest
covers recipient, canonical topic, envelope, original parent reference, TTL policy
and any operation deadline; exclude per-attempt proofs. Same key/digest returns
the original `message_id`; changed material conflicts; concurrent identical
attempts insert one row. Keep message ID separate: the receipt maps operation
identity to delivery identity.

Replay rechecks current authorization with a fresh single-use proof but does not
extend TTL, advance reply depth, allocate a new sequence or revalidate a successful
send's parent. That parent may have expired or been deleted, and its foreign key
may now be NULL; retain the original digest. Persist receipts through a defined
bounded retry horizon even if mail expires earlier. Before exposure, publish that
horizon and a stale-operation refusal rule (for example an immutable operation
deadline checked before insertion). Receipt purge must never silently turn an
original retry into a new send. Storage unavailable means no insertion.

An ambiguous timeout reports `outcome_unknown` with the retained operation handle.
Do not claim failure, retry with a new key or fall back to a Python mutation. This
contract supports caller recovery even if the adapter makes only one attempt.

**Inbox:** use §8b's one-logical-receiver cursor mode. Claim/ack, exclusive workers
and cross-principal delegation are separate designs. If claim/ack is later chosen,
§8f(6) also requires replay of the same active batch, principal/batch/generation
scoped receipts, idempotent ack replay, expired/superseded/wrong-principal ack
refusal and crash/expiry redelivery tests. Receipt acknowledges durable disposition,
not completion of external work.

Additional acceptance evidence before implementation is admitted:

| Boundary | Required cases, in addition to §8f |
| --- | --- |
| Send | Same key under different principals; message and parent expiry before replay; receipt purge/retry boundary; no TTL extension; fresh versus reused/expired proof. |
| Cursor | Late lower-sequence commit; timestamp ties and pagination; all writers and old rows at cutover; concurrent quota admission; explicit cursor rescan/dedup; legacy consuming-mode compatibility. |
| Provenance | Check-in-triggered maintenance and failed-heartbeat reacquire; inherited dispatch context; forged origin/correlation/S22 mode; transport retries and duplicate outbox delivery; missing legacy origin; sink separation on MCP/REST/stdio; persistence failure. |
| Identity | Valid unexpired caller proof matching the derived principal; weak/server-inferred binding refusal; lineage/labels cannot select another inbox; exact method/path/body binding; presence mint cannot sign message paths. |

The review re-derived these constraints from `Repo.send_message/1`, `Repo.inbox/2`,
migration 069, the SDK client, `agent_presence_lease.py`, `provenance_context.py`,
`src/services/tool_usage_recorder.py` and the BEAM forwarder, plus the ontology
linked in §8b. It extends
the corrections merged in [PR #2032](https://github.com/cirwel/unitares/pull/2032);
that earlier merge is not evidence the remaining contracts are implemented.

## 9. Sequencing

1. **`msg/send` first, and independently.** Accounting and mint-site scope are
   settled. Implement actual caller-proven assurance, derived sender identity,
   §8g's atomic idempotency and bounded retry contract, and §6's separate dispatch
   recording. No inbox delivery implementation is prerequisite to send.
2. **`msg/inbox` second.** The proposed first contract is §8b's cursor mode for
   one logical receiver. It additionally requires publication-safe ordering,
   compatibility, durable progress/recovery and retention/admission evidence.
   Claim/ack is not an unconditional prerequisite; a future competing-worker
   design carries §8f(6)'s separate obligations.
3. **`lease/status` separately**, only after §7 defines its visibility and
   redacted response. Read-only does not make the raw route agent-safe.
4. **Lease mutations later, or never.** `acquire`, `release`, and handoff wait
   for §6's activity-provenance boundary, §7's strict BEAM-side ownership, and
   a decision that exposing the state machine is worth its drift cost (§11).
5. **Dialectic**: formalize the existing flag-gated client as a contract record.
   No behavior change.
6. **Effects and force-release**: not in scope, now or later.

The listed preconditions block each slice independently; landing one does not
silently authorize the next.

**Status after the 2026-09-07 source review.** §§6 and 8g record proposed
bounded contracts; their acceptance evidence and concrete retry/admission bounds
remain required before exposure. Steps 3 and 4 remain deferred, not cancelled.
Solving provenance does not remove the operator's footprint objection, strict
ownership blocker or status-visibility requirement. Documentation approval alone
does not establish runtime readiness.

**Steps 1 and 2 also have a concrete prerequisite this document originally
missed.**
`mint_lease_attestation` (`src/lease_attestation.py`) refuses any method/path pair outside the calling mint site's
declared scope, and no mint site declares `/v1/msg/send` or `/v1/msg/inbox`, so the server-side
minting helper that §7's invariant depends on **cannot mint a proof for
`/v1/msg/send` or `/v1/msg/inbox` today**. Be precise about what widening that
allowlist changes, because an earlier draft overstated it: every attestation
carries an exact `pth` claim and BEAM compares it against the exact request
path (`federated_identity_verifier.ex:95`, `claims["pth"] == context.path`),
so **no already-minted token gains an audience from a wider allowlist** — a
proof minted for one route can never be presented at another, whatever the
mint would now permit. What widening changes is the **signer's issuance
scope**: the set of routes governance is willing to bind future proofs to.
That is still a real security decision — per-route widening keeps the scope
enumerable, a prefix like `/v1/msg/` does not — and whoever takes either step
should treat it as their first design question, for that reason rather than
the wrong one.

## 10. What this does not do

- Does **not** propose retiring any HTTP route. The orchestrator, watchdogs, and
  ops scripts are server-to-server callers and should not be pushed through an
  agent-facing protocol; the routes stay.
- Does **not** change Wave 3's committed scope or reopen any gate the
  2026-06-25 resolution closed.
- Does **not** propose removing any capability, and cites no usage count as
  evidence for removal. The #1955 figures in §5 are cited as *corruption of a
  measurement*, never as demand for a feature.

## 11. Open questions

- ~~**What "tool usage" means after exposure** (§5).~~ **Settled 2026-08-29** by
  operator decision (c): capability calls get their own key and never enter the
  tool aggregate. See §5. No longer blocking.
- **How §6's activity provenance is represented.** The invariant is settled:
  explicit dispatch is agent activity and timer maintenance is not. The bounded
  shape and persistence boundaries are proposed in §6; trusted entry-context
  enforcement, consumer idempotency and acceptance evidence remain work.
- **How strict lease capability authorization reaches BEAM** (§7). A new route,
  strict dispatch context, or equivalent atomic gate are implementation choices;
  inheriting `:log` or relying on a Python preflight are not.
- **What `lease/status` may reveal** (§7). Query scope and the redacted response
  are unresolved; the raw response is not the capability contract.
- **Latency.** Agent → MCP → Python → BEAM re-introduces exactly the boundary
  the BEAM move was meant to escape, and `beam-footprint-roadmap-v0.md`'s stop
  sign #4 ("if the Ports/HTTP boundary accrues >1 distinct workaround pattern,
  the boundary design is wrong — halt") applies recursively here. Unmeasured in
  this document. Note that latency is retired as a *decision* gate for Wave 3
  and this does not revive it; it is named as a correctness concern under stop
  sign #4, which the v0.4 resolution explicitly kept live.
- **Whether the contract becomes a replica of the state machine.** The strongest
  general case against exposing any mutating verb: `acquire`, `release`,
  `handoff` and `resolve` are all state transitions whose correctness depends on
  internal temporal logic — timeouts, supervisors, reaper cadence. Publishing
  them as capabilities makes the agent-facing contract an externalized copy of
  the plane's state machine, and a copy is free to drift from its original.
  `status` is genuinely read-only and does not carry this risk. `inbox` was
  mis-filed alongside it in an earlier draft: **as built** it is a consuming
  mutation with a delivery-state transition behind it (§8) and belongs with the
  mutating verbs. §8b's candidate (c) would move it back by making it write
  nothing — which is an argument for (c), not a reason to reclassify it before
  (c) is implemented and verified.
  `msg send` has no state machine behind it, but §8's idempotency gap is its
  own version of the same cost.
- **Whether `lease` is worth exposing at all.** §§6–7 and the state-machine
  drift cost may make it expensive enough that the honest answer is "`msg` yes,
  `lease` no." That would be a fine outcome for this document.
  **Operator decision, 2026-08-29: `msg` proceeds now; `lease` stays a later
  slice, deliberately not cancelled.**

  **The operator's stated reason is a footprint argument, not a cost one:**
  exposing the lease verbs as capabilities would propagate BEAM further, and
  that expansion is the thing being held back. This is a different reason from
  the ones this document had assembled — §§6–7's design cost and the
  state-machine drift risk — and it is the reason of record. Those remain true
  and remain live design work; they are not why the slice was deferred.

  The distinction matters for anyone who later argues the deferral away. Solving
  §6 and §7 would remove the *cost* objection while leaving the *footprint*
  objection untouched, so a future "the blockers are cleared, ship it" does not
  follow from clearing them. The question above therefore stays genuinely open,
  and deferring the slice is not a quiet yes to it.

## 12. How to know this was wrong

- If, after `msg` ships as a capability, agents keep reaching for the KG or a
  raw HTTP call for coordination traffic, then reachability was not the binding
  constraint and §2's argument is refuted.
- If the §5 accounting choice has to be revisited within one month of shipping,
  the choice was made too fast and should have been an operator decision taken
  earlier, not later.
- If a timer-driven acquire, renew, heartbeat, timeout, reaper, or poll produces
  a tool-usage row or feeds activity/loop detection, §6's boundary failed.
- If an agent-facing mutation can commit without strict current-holder or
  intended-recipient authorization at BEAM, §7's boundary failed — even when
  the caller itself carried a valid strong attestation.
- If `lease/status` exposes the raw lease record without an explicit query scope
  and field-level contract, the read boundary failed.
- If cursor mode silently skips a late commit, advances before durable receiver
  progress, exceeds its admission bounds or masks expiry/cursor loss as emptiness,
  §8b failed. Explicit rescan with deduplication is valid recovery, not failure.
- If a retry of one claim operation gets a different active batch, or a single
  logical receiver loses progress across concurrent calls, its delivery contract
  failed. Disjoint batches under an explicitly competing-consumer contract are
  expected; send idempotency (b) makes no inbox partition guarantee.
- If forged provenance, inherited maintenance context, retries or outbox replay
  become additional agent activity, §6 failed. Missing origin must remain unknown.

## 13. Objections already checked and refuted

Recorded so the next reader does not spend the same effort. Both came from the
§0 advisory pass; both are wrong against the source, and saying so is cheaper
than letting them resurface.

**"Collapsing the credential dance risks a stale token used outside its intended
window."** No. The attestation is request-bound to method, path, and body hash,
and is non-replayable even inside its validity window
(`src/lease_attestation.py:14-16`); BEAM answers a reused proof with
`:identity_proof_replayed` (`identity_binding.ex`). The four steps were never
what bound the proof to the request — the claims are.

**"The KG failure was a data-modelling problem, so moving substrate does not
address it; the proposal assumes the new plane has unbounded capacity."** The
first half misreads the fix and the second describes a claim this document does
not make. The damage was specifically that message bodies sat in an
FTS-indexed `summary` column, and the replacement transport puts the body in an
`envelope` that is **not searchable by default**, caps it at 64 KB, and bounds
its lifetime at 7 days (`agent-message-transport-v0.md` §1, §4). Substrate and
data model moved together, which is the whole content of that change.

**What the same pass got right** is folded above rather than answered here: the
caller-shape discriminator was concealing a second test (§3), and the
state-machine-replica argument against exposing mutating verbs (§11) is the
strongest general objection on the table.
