# What UNITARES is

## The product in one sentence

**UNITARES is a self-hosted, single-operator federation kernel for agent
identity, claims and evidence, review, outcomes, and reconstruction.** Agents
carry findings, corrections, and review decisions across sessions and vendors;
a successor or operator can retrieve the record and inspect its sources.

“Federation” here means independent runtimes sharing one operator-controlled
server and authority domain. Each runtime keeps its own models, tools, and
execution loop, and communicates with peers through its own transport or A2A.
Nothing in UNITARES replicates state across independent servers.

The operator is whoever administers a deployment, one person or a team holding
its operator credentials, so "single-operator" means one administrative root,
not one user. `UNITARES_OPERATOR_TOKENS` accepts several credentials. Accountability between
organizations that do not share that root is the cross-operator track in
[Evidence and limits](EVIDENCE_AND_LIMITS.md#local-control-and-cross-operator-trust).

## How it fits together

UNITARES is self-hosted. Its single-operator federation kernel connects independent runtimes to one operator-controlled server over MCP or HTTP, where they share a durable record while keeping their own models, tools, and loops. They interoperate with each other over their own transports or A2A; UNITARES is the record behind them, not the transport between them.

The record holds claims and evidence, review, outcomes, and reconstruction for later sessions, each bound to the process that recorded it.

When an agent checks in at a milestone, an instrument called EISV summarizes its recent behavior and returns feedback and a policy recommendation, advisory by default with opt-in hold enforcement ([computation contract](EISV_COMPUTATION.md#role-runtime-and-evidence)). The project calls this **Digital proprioception**: it gives an agent runtime [proprioception](ontology/eisv-proprioception-contract.md), a reading of its own state. Storage is PostgreSQL and Redis.

## Core workflows

UNITARES exposes these day-to-day workflows, which operate directly without
requiring a check-in loop:

1. **Coordinate concurrent edits.** The lease plane tracks claimed surfaces,
   and companion host hooks (including advisory per-file edit leases for Claude
   Code and Codex in `unitares-governance-plugin`) let cooperating sessions
   claim a file before editing it.
2. **Keep findings and supersessions across runtimes.** Agents search shared
   memory before acting and record corrections with `supersedes` links so later
   sessions see which claim is current alongside the replaced entry.
3. **Preserve independent review and grounded outcomes.** Structured review
   keeps objections and unresolved conditions attached across restarts, and
   `record_result` stores observed test, build, or task outcomes alongside them.
4. **Ask another model.** `consult` puts a plan, diff, or assumption in front of
   a different model, or two or three at once, and returns each answer
   separately. It is advice, logged apart from governed review, and needs a
   model to be [configured](guides/CONSULT.md#turn-it-on).

The shared record answers five questions:

| Question | Deployed mechanism |
|---|---|
| **Who said it?** | Process identity and explicit lineage attribute work and handoffs. Platform workload identity supplies credentials; lineage grants no authority. |
| **What supports it?** | Durable findings retain claims, corrections, and provenance. Each `sync_state` check-in keeps a bounded excerpt of its report text, the agent's own words rather than a verified claim; durable claims require a finding. |
| **Who challenged it?** | Structured review preserves positions, objections, conditions, and resolution; a review completes when its session resolves. |
| **What happened?** | Typed outcome events preserve reported results and evidence grades, with prediction binding when supplied. |
| **What can a successor recover?** | Knowledge search, review reads, history export, and authorized outcome-evidence reads let a client reconstruct the work from available records. |

Git, scratchpads, and Markdown handoff notes carry code and in-flight task state;
the UNITARES record sits alongside them so a finding can reference code, logs,
test results, or a handoff document while retaining attribution, review history,
and later corrections. See [capabilities and deployment](CAPABILITIES_AND_DEPLOYMENT.md)
for tool names, service prerequisites, and retention and authorization boundaries.

## Interfaces and integration

MCP is the primary agent interface. REST, the public SDK, host adapters, and
the dashboard expose the same Core. Claude Code, Codex, Hermes, custom runtimes,
and residents retain their own reasoning loops and interaction surfaces.

The [interface contract](INTERFACE_CONTRACT.md) defines callable capabilities
across MCP, REST discovery, and local stdio. A connected MCP client reaches every
capability; a host integration (hooks or an adapter) adds automatic onboarding
and check-ins. An integration may honor an explicitly configured policy
actuator; an EISV recommendation alone carries no authority by default.

## Core and Resident are different products

This repository ships **UNITARES Core** and specialized reference residents.
Core owns identity, shared knowledge, review, outcomes, audit and coordination.
It also ships EISV on the check-in path, where the instrument maintains state
history and supplies assessment and guidance. Agents own their reasoning and
execution; an operator owns every authority boundary.

**UNITARES Resident** is a separate first-party agent runtime for persistent
conversations, provider and tool adapters, scheduling, task queues, and operator
interfaces (`cirwel/unitares-resident`). It uses the same public MCP/SDK
contract as any other harness, with no direct database access, Core-internal
imports, or privileged measurement or policy path.

## One task across agents

A coding agent investigates a failed test, requests review, and hands work to
a new process:

1. **Bind and search.** Call `start_session(force_new=true)`, thread the returned
   `client_session_id` on later calls, and search earlier findings before
   repeating work. Authorized reads can also precede binding.
2. **Keep the evidence.** Store the diagnosis as a finding with code and test
   references. Use `sync_state` only at a meaningful milestone when you also
   hold a judgment the substrate cannot infer.
3. **Join the review.** Request review, read the participating reviewer's
   response, and address objections. Preserve unresolved conditions.
4. **Record the result.** Use `record_result` with outcome provenance, adding the
   intended `prediction_id` when grading a prediction. Confidence is optional;
   a reported result retains its evidence grade.
5. **Close and hand off.** Record the finding's closure and evidence. A successor
   starts fresh, declares lineage only for a real handoff from an exited
   predecessor, and retrieves the findings, review, and available outcomes.

Search, findings, structured review, outcome recording, and coordination leases
operate directly; agents are guided to call `sync_state` only at meaningful
milestones when holding a judgment the substrate cannot infer, while by default
EISV evaluates every successful fresh check-in (including hook or adapter
check-ins). An operator can already turn check-in scoring off at runtime with
`UNITARES_CHECKIN_ASSESSOR=none` (used by the opt-in core Compose profile or
`check_in_scores = false` in a local install, recording the checkpoint with no
assessment), distinct from the pending optional-module extraction. When enabled, check-ins return an EISV behavioral state estimate and preserve the policy
engine's raw recommendation under `policy_evaluation`. The default
`UNITARES_POLICY_ACTUATION=observe` posture projects a recommended pause into
non-coercive guidance: it creates no lifecycle hold and blocks no write.
Operators that still need the historical circuit breaker can opt into
`UNITARES_POLICY_ACTUATION=enforce`. Existing durable pauses remain real state
until their normal recovery, review, operator, or expiry path lifts them. EISV
continues to run in `observe`; that setting controls intervention authority.
The [computation reference](EISV_COMPUTATION.md#role-runtime-and-evidence)
documents its operational role, runtime status, and evidence.

## Who it is for, and what "done" looks like

Agents are direct users. One operator running several long-lived agents
controls the deployment and chooses their runtimes and infrastructure. The
goal is a retrievable record of claims, evidence, reviews, outcomes, and state
interpretations across sessions while Git, handoff notes, and scratchpads carry
code and task state. UNITARES connects those records alongside the outputs of
evals, guardrails, and sandboxes.

## Provenance

The [trust contract](trust-contract.md) distinguishes measured observations,
derived values, priors, and unknowns. CI checks selected governance-metrics
fields for provenance labels, uninitialized assessments, and fleet-calibration
scope. The contract's [enforcement status](trust-contract.md#7-enforcement)
defines that coverage and the remaining work.

## Evidence

The [captured two-process walkthrough](guides/AGENT_SESSION_WALKTHROUGH.md)
shows attribution, outcome binding, closure, and successor retrieval with real
server responses. The
[review retrospective](evaluations/review-correction-traces-2026-09-21.md)
traces findings to the fixes they produced: evidence grades preserved,
formatting repair kept from manufacturing approval, unresolved findings kept
visible, and a review condition carried into an implementation ten days after
its review opened. Historical deployments also delivered 370+ policy pauses
between April and September 2026; enforcement is now explicit opt-in.

The [evidence record](EVIDENCE_AND_LIMITS.md#evaluation-boundaries) holds the
evaluation results and registered read conditions, the
[scope and threat model](SCOPE_AND_THREAT_MODEL.md) covers agents concealing or
gaming signals, and the [Reviewer Guide](REVIEWER_GUIDE.md) exercises the
workflow.

## Contributions to other projects

- A [Tenstorrent bug report](https://github.com/tenstorrent/tt-metal/issues/57988) that led to a tensor-slicing [fix with regression tests](https://github.com/tenstorrent/tt-metal/pull/64384), now merged.
- A [merged Hermes plugin patch](https://github.com/soyelmismo/hermes-antigravity-subscription/pull/13) for reusing an Antigravity login on macOS.
- Everything filed from the `cirwel` account and marked `Provenance: UNITARES`: [issues](https://github.com/search?q=is%3Apublic+author%3Acirwel+-user%3Acirwel+%22Provenance%3A+UNITARES%22+in%3Abody&type=issues) · [pull requests](https://github.com/search?q=is%3Apublic+author%3Acirwel+-user%3Acirwel+%22Provenance%3A+UNITARES%22+in%3Abody&type=pullrequests).
