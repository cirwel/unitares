# 1 · Overview & concepts

[← Manual index](README.md) · [Next: Installation →](02-install.md)

This chapter gives you the mental model and the vocabulary. Read it once; the rest of the manual assumes these terms.

## 1.1 The problem it solves

Long-running agent work outlives the process that started it. Git, scratchpads,
and handoff notes carry code and in-flight task state; across sessions, runtimes,
and vendors, UNITARES keeps the shared record of who made a claim, what
supports it, who challenged it, and what outcome followed.

UNITARES keeps that record on a server the operator controls. Each runtime
keeps its own models, tools and execution loop; the record is what they share.

## 1.2 Where it fits

UNITARES runs **alongside** your Git workflow, handoff notes, evals, and guardrails.

| Layer | Question it answers | When it acts |
|---|---|---|
| **Evals** | Is this model good enough to ship? | before deploy |
| **Guardrails** | Is this *action* allowed right now? | per action |
| **UNITARES** | Who did this work, on what evidence, who challenged it, and what happened? | as the work runs, and afterwards |

It does not own the agent's reasoning, tool-execution, or user-interaction loop;
MCP is its primary agent-facing contract. (Full scope:
[`../SCOPE_AND_THREAT_MODEL.md`](../SCOPE_AND_THREAT_MODEL.md).)

The first-party **UNITARES Resident** (`cirwel/unitares-resident`) supplies a
persistent agent runtime as a separate userland on the same public MCP/SDK
contract as every other harness. The specialized residents in this repository
are reference examples.

**Use UNITARES if** you run several long-lived agents (coding, research, ops or
resident), want their claims, reviews, and outcomes attributable across sessions
and vendors, and want agents to query that record before acting on earlier
findings.

## 1.3 The core loop

A process binds an identity, reads the record before acting, writes what it
found, checks in only at a meaningful milestone when it also holds a judgment
the substrate cannot infer, and records the outcome:

```python
session = start_session(force_new=True)
csid = session["client_session_id"]

prior = search_shared_memory(query="flaky upload retry test")  # reads need no identity

finding = store_finding(
    client_session_id=csid,
    discovery_type="bug_found",
    summary="Upload retry test races the mock server's shutdown.",
)

result = sync_state(
    client_session_id=csid,
    response_text="Tracing the flake changed my diagnosis to a shutdown race; I expect the synchronization fix to prevent recurrence.",
    complexity=0.4,
    confidence=0.7,
)
if result.get("enforcement", {}).get("applied"):
    handle_applied_pause(result)  # explicit enforce posture; see §1.5
elif result.get("policy_evaluation", {}).get("action") in {"pause", "reject"}:
    inspect_recommendation(result)  # observational by default; continuing is allowed

record_result(
    client_session_id=csid,
    outcome_type="test_passed",
    prediction_id=result.get("prediction_id"),
)
```

A successor process repeats `search_shared_memory` before acting, and declares
lineage only when it is taking over from a finished predecessor. The
[agent session walkthrough](../guides/AGENT_SESSION_WALKTHROUGH.md) captures
both processes with every response.

## 1.4 The record

The shared record answers five questions about any piece of work:

| Question | Mechanism |
|---|---|
| **Who said it?** | Process identity and explicit lineage; lineage grants no authority. |
| **What supports it?** | Durable findings with their corrections and provenance. Each `sync_state` check-in keeps a bounded excerpt of its report text, the agent's own words rather than a verified claim; a durable claim needs a finding. |
| **Who challenged it?** | Structured review that preserves positions, objections, conditions and resolution. |
| **What happened?** | Typed outcome events with their evidence grade, bound to a check-in's prediction when supplied. |
| **What can a successor recover?** | Search, review reads, history export and authorized outcome reads. |

- **Identity** — a fresh process mints a fresh agent UUID; cross-process
  continuity is *declared* and assessed, never silently inherited. See
  [chapter 4](04-integrating-agents.md#42-identity-rule) and
  [`../ontology/identity.md`](../ontology/identity.md).
- **Shared memory (knowledge graph, KG)** — shared discovery store across agents and sessions so work builds on prior findings. Search via `search_shared_memory` (unbound), write via `store_finding`, and revise via `use_tool(tool_name="update_finding", arguments={...})` (outside the 14-tool progressive surface); `supersede`, `related`, and `responds_to` links live in PostgreSQL `knowledge.discovery_edges`. Discipline: [`../../skills/knowledge-graph/SKILL.md`](../../skills/knowledge-graph/SKILL.md).
- **Review (dialectic)** — structured thesis → antithesis → synthesis protocol via `request_review` for disputed work or decisions; completes on resolution.
- **Outcomes** — `record_result` stores test, build, exit-code, or review outcomes. CI or operator evidence outranks agent-authored outcomes; controlling confidence and results allows forged calibration.
- **Local workspaces (SDK / stdio)** — `unitares_sdk.workspace` saves `.unitares-brief.json` briefs (exclude from Git) and verifies source hashes/public PRs on resume ([guide](../../agents/sdk/WORKSPACE_BRIEFS.md)); `studies` tracks local study attempts, `workspace_agent` exposes stdio MCP discovery and brief/study tools, and `registry` manages portable cross-project registries.

## 1.5 The policy action

Each `sync_state` check-in returns an effective action and preserves the raw
recommendation separately. The effective action (`action` on the default
receipt, `action_summary.action` in the compact envelope) is `proceed` or `pause`,
qualified by `sub_action`:

| `action` / `sub_action` | Meaning | What the agent should do |
|---|---|---|
| `proceed` | No lifecycle hold is applied | Continue working normally; this is not a safety certification |
| `proceed` / `guide` | Continuation with guidance | Read the guidance text and adjust approach |
| observed `pause` recommendation (default) | The instrument crossed a policy edge, but `decision.action` remains `proceed` / `guide` and `enforcement.applied=false` | Inspect if useful; no permission or recovery step is required |
| applied `pause` (`UNITARES_POLICY_ACTUATION=enforce`) | Compatibility hard stop: check-ins and new shared-memory entries are refused, not queued | Stop and read the reason; `self_recovery(action="check")` reports self-recovery eligibility |
| `pause` / `reject` | Legacy or review label for significant concern, normalized to `pause` | Request a dialectic review (`request_review`) to resolve or contest, or bring in a human |

Only an **applied** pause holds governed writes until self-recovery, review, an
operator or expiry lifts it. Authentication, authorization, archive state and
existing durable pauses remain independent of this posture; a short loop
cooldown refuses check-ins only under `enforce`. Every mechanism that can stop
an agent is listed in [STOP_PATHS.md](../STOP_PATHS.md). Verdict definitions
live in [`src/governance_glossary.py`](../../src/governance_glossary.py).

## 1.6 The check-in instrument: EISV

The policy recommendation is derived from EISV, a behavioral state estimate computed at
each check-in ([computation contract](../EISV_COMPUTATION.md#role-runtime-and-evidence)). You do not need
its vocabulary to use the record; it matters when you want to inspect *why* a
check-in returned the action it did.

Each check-in returns four indices built from runtime observations and
controller history:

| | Historical name | What the index contains |
|---|---|---|
| **E** | Energy | Complexity divergence, non-echo outcomes, and caller-bound actor work-tool error rate (`continuity_E_input` and controller self-loops excluded by default) |
| **I** | Integrity | Per-agent tactical calibration, non-echo outcome consistency, and continuity (`unique_tools_ratio` and legacy coherence/fleet self-loops excluded by default) |
| **S** | Entropy | Agent-local drift, complexity divergence, continuity, and caller-bound work-tool velocity (regime and shared fleet drift excluded by default) |
| **V** | Valence | A separately smoothed raw `E_obs − I_obs` gap (steps when both E and I are read) |

The historical names carry intended interpretations; the implemented indices
are defined by their inputs and transformations. Under default `HU1` (with the
first 3 check-ins unread by the sensor), check-ins 1–5 use a cold-start prior,
check-ins 6–27 use fixed behavioral thresholds once readings arrive (otherwise
drawing no verdict via `insufficient_reading`), and from check-in 28 risk
scoring is also relative to the agent's own history (`1–2 / 3–24 / 25` when
`UNITARES_HOLD_UNREAD_AXES=0`). Under `UNITARES_NEUTRALIZE_SENSOR_SELF_LOOPS=1`,
controller decisions no longer feed back into E, I, or S.

The policy action also carries a **margin** (`settling` / `comfortable` / `tight` / `warning` / `critical`): proximity to the nearest measurable decision threshold (risk, void or coherence). Read `margin_scope` and `unmeasurable_edges` with it.

Two related fields need care. **Coherence** is an overloaded compatibility
field: read `coherence_source` and `coherence_role` with it. The default
`legacy_tanh_v` value is directional ODE control feedback, while the dormant
manifold producer is a structural E/I/S measurement; neither is an outcome or
health score. **Ethical drift** is a four-signal vector (calibration deviation,
complexity divergence, change in the configured coherence signal, stability
deviation) that feeds S and inherits the coherence producer's semantics; it is
not independent outcome evidence.

[Chapter 5](05-reading-the-signals.md#55-the-eisv-instrument) and
[`../EISV_COMPUTATION.md`](../EISV_COMPUTATION.md) give the formulas,
provenance and a worked example.

## 1.7 Inspect the signal; evaluate its use

The [computation reference](../EISV_COMPUTATION.md) defines what each reading
records. A narrow or derived signal remains information to inspect. Whether a
particular use improves diagnosis, prediction or decisions is a separate
question, tracked in the [claim ledger](../EVIDENCE_AND_LIMITS.md#current-claim-status).

For outcome prediction, inspect the
[frozen 2026-08-09 matrix](../operations/eisv-ablation-frozen-2026-08-09.md)
and its [power audit](../operations/falsifiability-power-audit-2026-08-23.md).
That frozen matrix records `NON_DETECTION` under its tested support and design;
it does not establish that the instrument has no signal or cannot be improved.
The [reviewer guide](../REVIEWER_GUIDE.md#falsifiability-inspect-the-registered-evidence)
provides synthetic controls that run on a fresh clone. Deployment outcome
discrimination remains reserved for the registered execution under the
[stop rule](../proposals/registered/eisv-outcome-grounding-stop-rule-v0.md).

---

[← Manual index](README.md) · [Next: Installation →](02-install.md)
