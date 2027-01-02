# What UNITARES is

## The product in one sentence

**UNITARES is a self-hosted, single-operator federation kernel for agent
identity, claims and evidence, review, outcomes, and reconstruction.** Agents
carry findings, corrections, and review decisions across sessions and vendors;
a successor or operator can retrieve the record and inspect its sources.

“Federation” here means independent runtimes sharing one operator-controlled
server and authority domain. Each runtime keeps its own models, tools, and
execution loop. Nothing in UNITARES replicates state across independent servers.

The operator is whoever administers a deployment, one person or a team holding
its operator credentials, so "single-operator" means one administrative root,
not one user. `UNITARES_OPERATOR_TOKENS` accepts several credentials. Accountability between
organizations that do not share that root is the cross-operator track in
[Evidence and limits](EVIDENCE_AND_LIMITS.md#local-control-and-cross-operator-trust).

## How it fits together

UNITARES is self-hosted. Its single-operator federation kernel connects independent runtimes to one operator-controlled server over MCP or HTTP, where they share a durable record while keeping their own models, tools, and loops. Agents coordinate through that record: they claim files, ask other models for critique, open reviews that other agents answer, and find the corrections that replaced what they relied on. For live peer messaging they use their own transport or A2A alongside it.

The record holds claims and evidence, review, outcomes, and reconstruction for later sessions, each bound to the process that recorded it.

When an agent checks in at a milestone, an instrument called EISV summarizes its recent behavior and returns feedback and a policy recommendation, advisory by default with opt-in hold enforcement ([computation contract](EISV_COMPUTATION.md#role-runtime-and-evidence)). The project calls this **Digital proprioception**: it gives an agent runtime [proprioception](ontology/eisv-proprioception-contract.md), a reading of its own state. Storage is PostgreSQL (Redis optional).

## Core workflows

These work directly, with no check-in loop:

1. **Coordinate concurrent edits.** `file_claim` announces planned edits and
   shows who else is on a file. The lease plane holds per-file edit leases, and
   optional host hooks (Claude Code and Codex, in `unitares-governance-plugin`)
   check them before an edit.
2. **Keep findings and corrections across runtimes.** Agents search shared
   memory before acting and record corrections with `supersedes` links, so later
   sessions see which claim is current and what it replaced.
3. **Review and record outcomes.** `request_review` opens a structured review
   that another agent or a configured model answers. Objections and unresolved
   conditions stay attached across restarts, and `record_result` stores observed
   test, build, or task outcomes beside them.
4. **Ask another model.** `consult` puts a plan, diff, or assumption in front of
   one to three other models and returns each answer separately. It is advice,
   logged apart from governed review, and needs a
   [configured](guides/CONSULT.md#turn-it-on) model or host.

The shared record answers five questions:

| Question | Deployed mechanism |
|---|---|
| **Who said it?** | Process identity and explicit lineage attribute work and handoffs. Platform workload identity supplies credentials; lineage grants no authority. |
| **What supports it?** | Durable findings retain claims, corrections, and provenance. Each `sync_state` check-in keeps a bounded excerpt of its report text, the agent's own words rather than a verified claim; durable claims require a finding. |
| **Who challenged it?** | Structured review preserves positions, objections, conditions, and resolution; a review completes when its session resolves. |
| **What happened?** | Typed outcome events preserve reported results and evidence grades, with prediction binding when supplied. |
| **What can a successor recover?** | Knowledge search, review reads, history export, and authorized outcome-evidence reads let a client reconstruct the work from available records. |

Git, scratchpads, and handoff notes carry code and in-flight task state. A
finding can reference code, logs, test results, or a handoff document and keeps
its attribution, review history, and later corrections.
[Capabilities and deployment](CAPABILITIES_AND_DEPLOYMENT.md) lists tool names,
service prerequisites, and retention and authorization boundaries.

## Interfaces and integration

MCP is the primary agent interface; REST, the public SDK, host adapters, and
the dashboard expose the same Core. The [interface contract](INTERFACE_CONTRACT.md#what-v1-guarantees)
defines every callable capability across MCP, REST discovery, and local stdio. A
connected MCP client reaches every capability; a host integration (hooks or an
adapter) adds automatic onboarding and check-ins. An EISV recommendation carries
no authority unless an operator configures a policy actuator.

## Core and Resident are different products

This repository ships **UNITARES Core** and specialized reference residents.
Core owns identity, shared knowledge, review, outcomes, audit and coordination,
and runs EISV on the check-in path. Agents own their reasoning and execution; an
operator owns every authority boundary.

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

EISV runs only on check-ins, including hook and adapter check-ins; everything
else above works without it. An operator turns scoring off with
`UNITARES_CHECKIN_ASSESSOR=none` (`check_in_scores = false` in a local install,
or the opt-in core Compose profile), which records the checkpoint with no
assessment. When scoring is on, a check-in returns an EISV state estimate and
the policy engine's raw recommendation under `policy_evaluation`. Under the
default `UNITARES_POLICY_ACTUATION=observe`, a recommended pause becomes
guidance: no hold, no blocked write. `enforce` restores the historical circuit
breaker. A durable pause that already exists stays until its recovery, review,
operator, or expiry path lifts it. The
[computation reference](EISV_COMPUTATION.md#role-runtime-and-evidence) documents
the instrument's role, runtime status, and evidence.

## Who it is for, and what "done" looks like

Agents are direct users. An operator running several long-lived agents
controls the deployment and chooses their runtimes. Done means any session can
retrieve the claims, evidence, reviews, outcomes, and state readings of earlier
ones, beside the code in Git and the outputs of evals, guardrails, and
sandboxes.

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
