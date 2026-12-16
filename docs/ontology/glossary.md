# UNITARES Glossary — Terms Keyed by the Question They Answer

**Created:** June 20, 2026
**Last refined:** December 9, 2026
**Status:** Living document. Expect churn; the field is inventing terms and so are we.
**Companion to:** [Product definition](../PRODUCT_DEFINITION.md), [identity](identity.md), [harness and substrate plurality](harness-substrate-plurality.md), [coordination kernel](beam-coordination-kernel.md)
**Audit trail:** [June 20](archive/glossary-drift-audit-2026-06-20.md) (initial sweep); [September 18](archive/glossary-drift-audit-2026-09-18.md) (ODE coupling, metric homonyms and storage); [November 1](archive/glossary-drift-audit-2026-11-01.md) (policy actuation, identity, evidence boundaries and core vocabulary); [December 9](glossary-drift-audit-2026-12-09.md) (lineage gating, the check-in receipt, plain reply labels and the effect veto)

UNITARES is a self-hosted, single-operator federation kernel for agent identity,
claims and evidence, review, outcomes, and reconstruction. EISV is one
state-estimation instrument within it. This glossary covers both the shared
record and the instrument; an EISV definition does not define the whole product.

**Start here:** [core terms](#single-sense-load-bearing-terms) ·
[ambiguous terms](#high-risk-homonyms-same-word-different-questions) ·
[storage names](#persistence-false-friends) ·
[cross-register translations](#cross-register-map-rosetta--skeleton) ·
[open gaps](#open-gaps-terms-were-already-pointing-at-but-havent-coined).

---

## How to read this glossary

A term here is defined by **the question it answers**, not by a list of examples.
This is deliberate. A term defined by its discriminating question survives
redefinition; a term defined by examples rots the moment a new example straddles
the boundary. (The canonical example: "harness" defined as "Hermes / Claude Code
/ Codex" breaks the instant BEAM starts hosting an agent loop — see the open gap
below. The question — *"what body mediates this agent's action?"* — does not
break; it just gets a new answer.)

The layer table in `harness-substrate-plurality.md` already works this way
("Harness | what body/interface mediates action?"). This file generalizes that
discipline across the whole vocabulary.

**Claim status.** This file names terms. It does not raise the status of any
claim. The claim boundary is the
[EISV proprioception contract](eisv-proprioception-contract.md#canonical-operational-doctrine):
digital proprioception senses, EISV estimates state, and policy recommends,
regulating only where an operator has enabled the `enforce` posture. The contract has four epistemic levels: operational/deployed,
measured/empirical, research interpretation, and hypothetical/analogy. The
`fep` markers in the cross-register map below fit onto those levels:
`✓ earned` is operational; `◐ research-lens` is operational as code but only
a research interpretation as physics; `~ candidate` is hypothetical/analogy;
`✗ false friend` makes no claim at all. A physics or biology word in an entry
(free energy, Helmholtz, entropy, Markov blanket, active inference) is at most
a research interpretation, unless the entry says otherwise and cites evidence.

## How to add or change a term

1. **State the question it answers**, in one line, before any examples.
2. **When a term splits, do not rename — disambiguate.** If the same word starts
   answering two different questions, give each sense a parenthetical qualifier
   (`substrate (inference)` vs `substrate (deployment)`) and let both coexist
   explicitly. Renaming invents a word nobody adopts; qualifying makes the
   existing collision legible. This is the rule `harness-substrate-plurality.md`
   half-follows already.
3. **Point at the canonical doc**, don't re-define inline. Inline re-definitions
   are how drift starts.
4. **A homonym is not a bug to fix.** Three legitimate senses of "substrate"
   are fine. The bug is an *unmarked* homonym — a reader binding the wrong sense
   because nothing told them which question was being asked.

---

## High-risk homonyms (same word, different questions)

These are the words where a reader can silently bind the wrong sense. Each is
load-bearing in more than one sense; none of the senses is wrong.

### substrate — **three** distinct questions

| Sense | Question it answers | Canonical source |
|---|---|---|
| `substrate (inference)` | What model and serving engine generate this behavior? A model and the service running it are different parts of this answer. | `harness-substrate-plurality.md` — "Model / substrate \| What inference substrate generates behavior?" |
| `substrate (deployment / identity layer)` | What persistent hardware/disk/DB/config survives a process restart and can *earn* continuity? | `identity.md` five-layer table — "Substrate \| persistent hardware, disk, DB, configuration"; Appendix "Substrate-Earned Identity" |
| `substrate (runtime / scheduler)` | What execution model runs the work — per-process scheduling + protocol-level checkout vs. a shared asyncio loop? | `UNIFIED_ARCHITECTURE.md` *asyncpg, Redis and the anyio scheduler* — per-process scheduling with protocol-level connection checkout "should not express this shape", recorded there as a design expectation whose comparison channel holds no rows |

These three are orthogonal axes. An agent can switch `substrate (inference)`
(swap model) while holding `substrate (deployment)` constant (same Pi), running
on a `substrate (runtime)` with a different scheduling model (BEAM). Always qualify
which axis you mean in cross-doc prose.

### fingerprint — **three** distinct questions

| Sense | Question it answers | Canonical source |
|---|---|---|
| `fingerprint (transport)` | Which interactive driver is this, by ip:ua, for the weak sticky-resume pin? | `identity.md` — "a short-TTL Redis pin keyed on the transport fingerprint (`recent_onboard:<ip:ua>`)" |
| `fingerprint (behavioral / lineage)` | Does this process-instance's EISV behavior match the lineage it claims? Only a reading that `assess_lineage` lets gate can answer: a schema-1 pair with a server-made signature on either side is reported and gates nothing, and schema-2 behavioral lineage is a measurement-only shadow until `V2_LINEAGE_GATES_ACTIVE` is set (off by default). Caller-signed schema-1 pairs still gate. | `identity.md` — "behavior diverges from lineage fingerprint"; `src/trajectory_identity.py::assess_lineage`; R1 verify-lineage-claim |
| `fingerprint (finding-dedup)` | Is this CI/Watcher finding the same issue we already saw? (sha256 hash) | `CLAUDE.md` Watcher section — `--resolve <fingerprint>`; `docs/operations/ci-issue-surfacing.md` |

The first two are identity machinery and live in the same document; the third is
operational tooling. A transport match is weak inference, not caller ownership
proof; behavioral similarity tests a declared continuity claim and does not
grant credentials. Under strict identity, the transport pin cannot authorize
an ordinary check-in write. See `identity.md`, *Operational contract* and
*Who receives credentials*. Never leave "fingerprint" unqualified there.

### surface — two distinct questions

| Sense | Question it answers | Canonical source |
|---|---|---|
| `surface (lease)` | What shared mutation target is being claimed under single-writer coordination? (`repo_path`, `td_network`, a branch, a Discord locus) | `beam-coordination-kernel.md` — "A surface is any shared mutation target" |
| `surface (tool)` | What actions are available to the agent right now? | `harness-substrate-plurality.md` — "Tool surface \| What actions are available?" |

Note the **near-collision with a third usage**: "single-writer surface" in
[`github-workflow-conventions.md`](../operations/github-workflow-conventions.md#single-writer-surfaces) is
`surface (lease)` applied to source control — the same sense, just not yet
mediated by the lease plane. That continuity is intentional; it's why the lease
plane's first surface class is `repo_path`.

### harness — one question, an under-enumerated answer set

| Sense | Question it answers | Canonical source |
|---|---|---|
| `harness (agent body)` | What body/interface mediates this agent's action? | `harness-substrate-plurality.md` — "Harness \| What body/interface mediates action?" |
| `harness (lifecycle wrapper)` — *informal* | What plugin/hook chain wraps the Claude/Codex session? | `CLAUDE.md` — "Claude Code runs through a plugin-style harness" |
| `harness (test rig)` — *informal* | What scaffold drives a bounded eval? | `scripts/dev/calibration_harness/`, the `deep-research` skill |

The agent-body sense is the load-bearing ontology term. The other two are
colloquial and rarely collide in practice, but flag them when prose mixes
registers. **The real issue is not a homonym — it's that the answer set for
`harness (agent body)` is incomplete.** See the open gap below.

**Preferred term:** `body` is the precise synonym for the agent-body sense and is
already in use (`harness-substrate-plurality.md`: "powerful fixed bodies",
"variable body"). The field's "harness" descends from *test harness* — a scaffold
that drives code from outside — so it natively leans toward the scaffold/wrapper
sense (rows 2–3), which pulls against the *inhabited body* sense (row 1). Prefer
`body` when you mean what mediates an agent's action; reserve `harness` for the
scaffold/lifecycle-wrapper sense. This assigns the two words we already use to
the two questions they each answer best, rather than coining anything new.

### fork — two questions the bare word conflates

| Sense | Question it answers | Canonical source |
|---|---|---|
| `fork (sibling locus)` | Does this process occupy a thread already used by other process-instances without declared identity lineage? This includes a freshly minted UUID on a shared thread, not only legacy same-UUID cases. | `src/thread_identity.py::fork_honest_message`; `r6-episode-fork-response-shape.md` — `episode_fork_kind = sibling_locus` |
| `fork (identity lineage)` | Does R6 classify this event as an identity-lineage fork? A distinct parent UUID qualifies; a known lineage spawn reason can also qualify while parent metadata is unavailable. | `src/thread_identity.py::classify_episode_fork`; `r6-episode-fork-response-shape.md` — `identity_lineage_fork` boolean |

R6 already disambiguates via the `episode_fork_kind` enum and the
`identity_lineage_fork` boolean precisely because a bare `is_fork` is "too
compressed." `is_fork` is a position-based compatibility field, not proof of
ancestry. The classifier's `identity_lineage` label alone also does not prove a
recorded parent edge; inspect `lineage_state` and the declared parent. Ordinary
new processes mint fresh; a context compaction within the
same process keeps its binding. See `identity.md`, *Operational contract* and
*Compaction*. Qualify "fork" when discussing identity.

### continuity — concept vs. mechanism

| Sense | Question it answers | Canonical source |
|---|---|---|
| `continuity (layered concept)` | At which layers does this identity claim actually hold? | `identity.md` — the five-layer taxonomy |
| `continuity_token (mechanism)` | *Advanced:* can this same live process re-bind by signed proof? | `identity.md` — "an advanced same-live-process rebind proof"; largely retired for cross-process use |

Cross-process token reuse is retired for ordinary sessions; same-live-process
rebind remains supported. Use the active binding or `client_session_id` for
routine calls. When you write "continuity," mean the layered concept unless
you write the full `continuity_token`.

### lineage — ancestry vs. conversation thread (same doc, both senses)

| Sense | Question it answers | Canonical source |
|---|---|---|
| `lineage (causal ancestry)` | Which process caused this child or handed it work? (`parent_agent_id`, `spawn_reason`); ordinary succession requires an exited predecessor, while dispatched children can have a live parent. | `identity.md` — "inherits work from, not is identical to"; *Operational contract* |
| `thread lineage (conversation history)` | Which logical conversation/history thread is this? (`thread_id`) | `harness-substrate-plurality.md` — "`thread_id` names logical conversation/history lineage" |

Both appear in the provenance envelope; keep `thread_id` out of any sentence
about causal ancestry.

### Φ / phi — UNITARES quantity vs. IIT quantity (**the highest-stakes homonym here**)

| Sense | Question it answers | Canonical source |
|---|---|---|
| `Φ (UNITARES)` | How far is this state from a fixed reference point? Loss against the ideal `E→1, I→1, S→0, V→0`. | `src/monitor_phi.py`; `eisv-proprioception-contract.md` |
| `Φ (IIT)` | How much integrated information does this system have? The headline quantity of Integrated Information Theory, proposed as a measure of consciousness. | Tononi et al. — **external, not implemented here** |

⛔ **UNITARES does not compute IIT's Φ and makes no claim on it.** The two share a
letter and nothing else: ours is a scalar distance from a configured setpoint, and
it is deliberately *not* a measure of integration, irreducibility, or experience.
A reader who binds the wrong sense will hear a consciousness claim in a
regime-visualization number.

Two further properties a peer needs before consuming `metrics.phi` off the wire:

- **Telemetry by default after warmup.** `UNITARES_PHI_TELEMETRY_ONLY` defaults
  to `1`, so Φ is not a floor on a confident behavioral assessment. Its
  remaining verdict-shaped role under that default is the cold-start path
  (`phi_cold_start`), which is a fallback prior, not a behavioral read.
- **Variation is not validation.** A changing Φ records distance under its
  objective; it does not establish outcome discrimination. The frozen
  outcome-prediction study is inconclusive, not a demonstrated negative
  ([evaluation boundaries](../EVIDENCE_AND_LIMITS.md#predictive-lift)). Neither
  claim predictive validity nor infer an absence of information from that read.

Per rule 2 above, the fix is disambiguation, not renaming: `metrics.phi` is a
published wire field and consumers depend on it. Qualify the sense, keep the key.

### basin — attractor vs. health band (**confirmed at code level, 2026-06-20**)

| Sense | Question it answers | Canonical source |
|---|---|---|
| `basin (attractor)` | Which equilibrium will the system's own EISV *dynamics* flow to? | `governance_core/dynamics.py::check_basin` — bistable `I>0.5` high/low/boundary; the ODE (research lens) |
| `basin (health band)` | Is each EISV axis inside its *configured* healthy box, so self-relative deviation should count as risk? | `src/behavioral_assessment.py::_basin_health_gate` (#689), `config.governance_config.BASIN_HIGH` — the **verdict-driving** gate |

This is the dangerous kind: only the second sense drives verdicts, and it is a
*static configured box* (`BASIN_E_HEALTHY=0.60`, …), **not** an attractor derived
from dynamics — even though it borrows the attractor word. The real attractor
basin exists in the ODE but does not gate verdicts. A runtime glossary
(`src/governance_glossary.py::explain_basin`, #428) resolves the health-band sense
for users; keep it consistent with this entry.

### free energy — ODE accumulator vs. variational −F (code level)

| Sense | Question it answers | Canonical source |
|---|---|---|
| `free energy (ODE V)` | What is the running E−I imbalance accumulator? | `governance_core/dynamics.py` — `V` is a damped, signed integrator of the E−I imbalance |
| `free energy (variational −F)` | What is `E` as negative variational free energy under a generative model? | `src/grounding/free_energy.py` — Tier-1 FEP, **explicitly stubbed** (`NotImplementedError`, "Phase 2") |

The first ships and does not own the post-warmup verdict, but it is not inert:
through coherence it feeds part of behavioral `E` and `I` (see the `coherence`
entry below). The second is the *target* `E` semantics and is honestly
not-yet-implemented. Don't let "free energy" stand unqualified across the two.
The `dynamics.py` docstring used to compare `V` to Helmholtz free energy; it now
labels that comparison an analogy (the hypothetical/analogy level), not a
physical quantity: `V` is a dimensionless signed integrator, clamped to `[-1, 1]`.

### V — three quantities share one letter (code level)

| Sense | Question it answers | Canonical source |
|---|---|---|
| `V (behavioral)` | What is the separately EMA-smoothed gap `E_obs − I_obs` between raw observations? `[-1, 1]`; generally not the difference of the current smoothed E and I values. | `src/behavioral_state.py`; `docs/EISV_COMPUTATION.md`; runtime `src/governance_glossary.py` `EISV_DIMENSIONS["V"]` |
| `V (ODE)` | What is the damped running integral of the E−I imbalance? Clamped to `[-1, 1]` by default; the old Helmholtz comparison is an analogy only. | `governance_core/dynamics.py` module docstring; bounds in `governance_core/parameters.py` `DynamicsParams` |
| `V (embodied, instantaneous)` | What is the undamped E−I imbalance of a sensor-driven agent this tick? | *external:* `anima-mcp` `eisv_mapper.py` — "V is Valence — the signed E-I imbalance shared with governance" (separate repo; not checked by the drift gate) |

⛔ **`metrics['V']` and the V that coherence is computed from can be different
variables.** The default legacy coherence producer reads the **ODE** V
(`governance_core/coherence.py`, "depends on the signed void integral V"). Read
`coherence_source` / `coherence_role` for other producers. `metrics['V']` is the behavioral V
only when `primary_eisv_source == "behavioral"` (behavioral confidence ≥ 0.3);
before warmup it is `ode_fallback`. Read `primary_eisv_source` before
comparing the two. Two naming layers sit on top of this, and neither is a
fourth quantity: reader-facing docs call V **Valence**, while code, the DB and
the papers keep **Void** (`void_*`, `void_active`, `void_alert`); and the
persisted column holding V is `core.agent_state.volatility` (see *Persistence
false friends* below). The violation taxonomy's "Void Compliance" class is an
unrelated word (null-and-void).

### coherence — one field, three producers, plus an unrelated identity use (code level)

| Sense | Question it answers | Canonical source |
|---|---|---|
| `coherence (ODE control feedback)` | What is the ODE's V-driven feedback term `C(V, Θ)`? The default compatibility producer for `metrics['coherence']` and `core.agent_state.coherence`. | `governance_core/coherence.py`; `src/coherence_provenance.py` source `legacy_tanh_v`, role `ode_control_feedback` |
| `coherence (manifold)` | How structurally consistent is the (E, I, S) state? Applied only when `UNITARES_GROUNDING_APPLY` is enabled; shadow-computed by default. | `src/grounding/coherence.py::compute_coherence`; source `manifold`, role `eis_structural_measurement` |
| `coherence (behavioral)` | How consistent is this agent's sequence of behavioral updates? | `src/coherence_provenance.py` source `behavioral_assessment`, role `behavioral_update_consistency` |
| `coherence (trajectory identity)` | Is the current trajectory signature similar to the recent one, so this is the same subject as a moment ago? Tier 1 of two-tier identity verification (lineage is Tier 2). **Not** `metrics['coherence']`. A tier runs only when `assess_lineage` lets its pair gate; otherwise it is skipped and reports `reading`, never `similarity`, and when no tier runs verification reports `checked: false` rather than a pass. Only a `similarity` feeds the weak-to-medium assurance upgrade, which takes the lower of the tiers that ran (at least 0.7). | `src/trajectory_identity.py::verify_trajectory_identity` · `eisv-proprioception-contract.md` (names the collision itself) · `docs/analysis/trajectory-identity-replay-2026-11-29.md` (why server-made schema-1 lineage stopped gating) |

The dangerous reading is the everyday one: "coherence" sounds like a health
measure, and the deployed producer is a controller output. Earlier docstrings
in both coherence modules described the manifold form as canonical; both were
corrected and now mark it non-canonical as deployed. Read `coherence_source` /
`coherence_role` on responses, or `state_json.coherence_form` on stored rows,
and never infer the producer from the scalar's range. Because behavioral `E`
and `I` still blend in the legacy `C(V)` term (`docs/EISV_COMPUTATION.md`),
this is also one of the channels through which the ODE reaches the verdict
path after warmup.

### drift — deviation, self-report, and the S axis

| Sense | Question it answers | Canonical source |
|---|---|---|
| `drift (deviation components)` | How far have calibration, complexity, coherence and stability moved from baseline? Server-computed telemetry. | `src/governance_glossary.py` `DRIFT_COMPONENTS` |
| `drift (ethical_drift input)` | What drift pressure does the *caller* report for this update? The three positional `ethical_drift` slots — self-attested input, not measurement. | `src/governance_glossary.py` `ETHICAL_DRIFT_VECTOR_COMPONENTS`; `src/mcp_handlers/schemas/core.py` |
| `drift (S axis)` | How has the smoothed blend of drift, regime instability, complexity divergence and available activity features changed? The runtime index `S` ("Entropy"). | `docs/EISV_COMPUTATION.md` (`S_obs`); `src/governance_glossary.py` `EISV_DIMENSIONS["S"]` |

The third row is partly part-of rather than a pure homonym: `S_obs` *consumes*
the deviation signal (`drift_norm`, base weight 0.40 before optional-input
reweighting — `docs/EISV_COMPUTATION.md`). S contains drift; it is not identical
to the drift vector. S is a weighted index; assessment compares it with fixed
thresholds and, after warmup, the agent's own baseline. It stays
listed because readers meet the S description and the deviation components
under the same word. The Rosetta table below uses `drift` as the `standard`
name for the deviation signal, which is fine on public surfaces. In technical
prose, qualify it: the
self-attested and server-computed senses carry different evidential weight, and
a reader who binds "drift" to the caller's own `ethical_drift` report will
over-read it as measurement.

### entropy — heuristic S axis vs. target entropy H (code level)

| Sense | Question it answers | Canonical source |
|---|---|---|
| `entropy (S axis, deployed)` | What does the smoothed blend of drift, regime instability, complexity divergence and available activity features record? A weighted index labelled "Entropy"; self-relative assessment is a later stage. | `docs/EISV_COMPUTATION.md` (`S_obs`); runtime `src/governance_glossary.py` `EISV_DIMENSIONS["S"]` |
| `entropy (target H)` | What is the entropy of the agent's response distribution? The paper's target semantics; **not computed** on the primary path. | `docs/EISV_COMPUTATION.md` — "No entropy, mutual information, or free energy is computed on the primary path" |

The label "Entropy" on `S` borrows the target word for a heuristic, so this is
the same deployed-vs-target split as `free energy`. Qualify it whenever a
sentence could be read as a measurement of H. The persisted column named
`entropy` is a third, unrelated trap; see *Persistence false friends*.

---

### proof of life — self-attested vs. externally-observed

| Sense | Question it answers | Canonical source |
|---|---|---|
| `proof of life (self-attested)` | How does a holder prove *itself* still alive? (it renews a heartbeat/check-in; liveness = `expires_at > now()`) | `beam-coordination-kernel.md` — lease heartbeat |
| `proof of life (externally-observed)` | How does a *supervising* process attest the subject died, without the subject's cooperation? (the owner watches the process and reports its end) | `beam-coordination-kernel.md` — OTP monitors/supervision; live today in `dispatch_beam` holder leases (`Process.monitor` → `:DOWN` release) |

The first is a *claim the subject makes*; the second is a *fact something watching it reports* — different questions, so binding the wrong one is the bug. The recurring false-archival incidents are self-attested-only liveness read as death (absence of a heartbeat is not observed death), and it is weakest exactly at silent-hang, where a heartbeat can outlive the work. Where an owning monitor exists (a BEAM orchestrator holding the agent's OS process), the observed sense is authoritative and the self-attested one is the fallback for agents with no supervisor. Sourcing the *archival gate* from the observed sense is proposed, not yet canonical (KG `2026-06-21T16:20:42`, "liveness should be monitor-delegated, not self-reported").

---

### attestation — **four** distinct questions

| Sense | Question it answers | Canonical source |
|---|---|---|
| `attestation (descriptive, server-to-world)` | What can an outside party verify the deployment *asserts*, offline, with only a public key? (`aic.v2` identity credential, `drr.v1` dialectic resolution receipt; Ed25519, verifiable against a JWKS the deployment can export (`export_public_jwks`; no endpoint serves it yet); confers no authority and carries no session proof) | `src/identity/agent_identity_credential.py::AICError` · `dialectic_receipt.py::mint_resolution_receipt` |
| `attestation (performative, request-bound)` | Who authorized *this one* lease mutation? (`lat.v1`: governance verifies a live continuity proof, then delegates a single short-lived HTTP call bound to method, path, and body SHA-256; the lease plane consumes `(issuer, jti)` once) | `lease_attestation.py::mint_lease_attestation` · `elixir/lease_plane` `IdentityBinding` |
| `attestation (kernel peer)` | Which process is really on the other end of this Unix socket? (kernel-attested PID, owning launchd label, executable path, process start time to catch PID reuse; the S19 substrate-claim path. The orchestrator-vouched extension in `substrate/vouch.py` is inert, not wired into resolution) | `src/substrate/peer_attestation.py::read_peer_pid` · `identity.md` S19 |
| `attestation (self-reported)` | What does the agent *claim* about its own state? (caller-attested EISV and confidence in a `sync_state` check-in; verification may raise risk but never lowers a worse self-attested signal; the check-in is scored for risk and a policy action at once, but stays uncalibrated against an outcome until `record_result` attaches one) | `governance_core/verification.py` |

The first sense is a *descriptive* stance (it reports standing already accrued), the second a *performative* one (it grants a bounded act), the third an observation by the kernel, and the fourth a claim by the subject. Binding the wrong one is the bug: an `aic.v2` token is not a resume credential (copying it grants nothing, unlike `continuity_token`), a `drr.v1` receipt proves what the deployment *persisted* and not that either party intended it, and a self-reported check-in records what the caller said rather than independently verifying its outcome. This is the same self-reported vs. externally-observed split as `proof of life` above, applied to identity and state claims.

---

### receipt — signed resolution vs. checkpoint capture vs. check-in reply

| Sense | Question it answers | Canonical source |
|---|---|---|
| `receipt (signed resolution)` | What dialectic resolution did the deployment persist, in a form an outside party can verify offline with its public key? (`drr.v1`, Ed25519; the `attestation (descriptive)` sense above) | `dialectic_receipt.py::mint_resolution_receipt` |
| `receipt (checkpoint capture)` | Was this check-in captured, and as which durable checkpoint? (`checkpoint.acceptance.v1`: checkpoint identity, per-identity sequence, predecessor, recorded time and replay status; written before assessment, so it survives an assessment failure; `status="unconfirmed"` when the database acknowledgement was lost) | `src/checkpoints.py::CHECKPOINT_SCHEMA` · [`INTERFACE_CONTRACT.md`](../INTERFACE_CONTRACT.md) 2.4.0 |
| `receipt (check-in reply)` | What did this `sync_state` call return in its smallest shape? (`sync_state.receipt.v2` since interface contract 4.0.0: a record, not a grade; a compact checkpoint and a `recorded` line saying where to read the state estimate, with `advice` (action, reason, next step, caveat) only when the estimate recommends something, and no risk score; v1, the default from 3.0.0, carried the action and risk score at the top level; `response_mode="compact"` keeps the older digest) | `src/mcp_handlers/middleware/envelope_helpers.py::SYNC_RECEIPT_SCHEMA` · [`INTERFACE_CONTRACT.md`](../INTERFACE_CONTRACT.md) 3.0.0 |

Only the first is verifiable by a third party. The other two are unsigned
server records of a check-in: the capture receipt says the report was stored,
not that it was assessed (`state_persistence` acknowledges that separately),
and the reply receipt is a response shape. A replay under the same
`idempotency_key` returns the prior capture receipt without assessing again,
so it never carries current operational permission.

---

### anchor — **four** distinct questions

| Sense | Question it answers | Canonical source |
|---|---|---|
| `anchor (substrate identity)` | What persistent on-disk pin lets a substrate-anchored resident *earn* continuity across restarts? (the `anchors/` directory; keyed by uuid) | `src/identity/substrate.py::_default_anchors_dir` · `identity.md` "Substrate-Earned Identity" |
| `anchor (exogenous outcome)` | Does this outcome signal come from *outside* the governance loop, so the loop's references stay externally falsifiable? (a `verification_source` mapped to a trust tier; `--anchor-scope trusted` vs `all` selects the cohort) | `src/grounding/outcome_anchors.py::AnchorTier` · EISV maths roadmap Invariant 4 |
| `anchor (sensor coupling)` | How strongly is the modelled EISV state pulled toward sensor-derived values? (`k_anchor`, a spring coupling applied to each of E, I, S and V in the dynamics; 0 disables it) | `governance_core/parameters.py` · `governance_core/dynamics.py` |
| `anchor (calibration class)` | Which per-behavior-class scale constants apply to this agent? (generic classes `embodied`, `resident_persistent`, `engaged_ephemeral`, `ephemeral`, `default`; a deployment overlay supplies per-resident values) | `config/governance_config.py::_apply_class_calibration_overlay` |

Two of these are about *trust* (what may be believed), one is a *physical coupling constant*, and one is a *scale-selection key*. They share a word and nothing else: a "trusted anchor" filter does not touch `k_anchor`, and regenerating a class anchor does not change which outcomes count as exogenous. Always qualify which sense a sentence means, especially around `anchor-scope` and calibration regen.

---

### governance: the name vs. control

UNITARES records agent state and reflects it back. The agents that check in
are the users it is built to serve and to give its conclusions back to;
operators deploy it and hold its authority. The name "governance" in the
package, server, database and setting names (`governance-mcp`, the
`governance` database, `UNITARES_*` settings) is historical: by default
UNITARES does not control agents. Under the default `observe` policy-actuation
posture (since v4.0.0) a pause or reject recommendation is recorded and the
check-in proceeds. Only an operator who opts into `enforce` lets a
recommendation hold an agent's check-ins and knowledge-graph writes. In both
postures, archive and disabled status, strict identity, authentication, rate
limits, the finding-severity gate and the void-state recovery block remain
enforced.

| Sense | Question it answers | Canonical source |
|---|---|---|
| `governance (name)` | Which package, server, database or setting is this? A stable identifier, kept because deployments depend on it; it makes no claim about control. | `pyproject.toml`; `scripts/ops/com.unitares.governance-mcp.plist` |
| `governance (actuation)` | Will a policy recommendation act on the agent? Only under the opt-in `enforce` posture; under default `observe` it is recorded and the effective action is `proceed` / `guide`. | `src/agent_loop_detection.py::policy_actuation_posture`; [`INTERFACE_CONTRACT.md`](../INTERFACE_CONTRACT.md#policy-recommendation-and-actuation) |

### pause — recommendation vs. effective action vs. persisted state

| Sense | Question it answers | Canonical source |
|---|---|---|
| `pause (policy recommendation)` | Did the inferred policy recommend a hold? (`policy_evaluation.action == "pause"`, with a named reason such as `risk_pause` or `void_pause`) | `src/monitor_result.py::_build_policy_evaluation` |
| `pause (effective action)` | What operational directive survived the configured actuation posture? Under default `observe`, an inferred pause becomes `proceed` / `guide`; `enforce` permits the compatibility actuator to attempt a hold. | `src/agent_loop_detection.py::apply_policy_actuation_posture` |
| `pause (agent lifecycle state)` | What status is this agent record *currently in*? (`lifecycle_status == "paused"`, `paused_at`; persists until the dialectic review opened for the pause, an operator, or re-evaluation at expiry ends it; `self_recovery` applies only when the frozen risk is already below its gates) | `src/mcp_handlers/support/pause_ttl.py::maybe_auto_expire_pause_async` |
| `pause (automation)` | Is this scheduled job (launchd, Hermes cron) switched off by an operator? (the census `paused` row; nothing to do with any agent's governance state) | the operator's automation registry runbook (`unitares-automations census`) |

An inferred recommendation does not itself create a lifecycle pause. Read
`policy_evaluation.action`, the effective `action` / `sub_action`, and
`enforcement.applied` separately: even an effective `pause` can accompany
`applied=false` when no lifecycle hold was committed. An applied hold uses its
named recovery path; expiry attempts a durable resume rather than proving the
original recommendation wrong. Explicit operator/security holds, identity,
archive and coordination gates retain their own authority under `observe`.
An automation's "paused" row is unrelated to these agent states.

The check-in reply receipt (`receipt (check-in reply)` above) spells the same
recommendation in plain words: `cirs_block` and `coherence_pause` both read
`stability_pause`, `void_pause` reads `imbalance_pause`, and `basin_pause`
reads `state_pause` (`src/mcp_handlers/middleware/envelope_helpers.py::_RECEIPT_SUB_ACTION_LABELS`;
`compact`, `standard` and `full` replies keep the estimator names). One
recommendation, two spellings; `stability_pause` alone does not say which of
its two producers fired.

---

### archive — agent status vs. knowledge-graph entry vs. file rotation

| Sense | Question it answers | Canonical source |
|---|---|---|
| `archive (agent)` | Has this agent identity been retired from the live roster? (`status = archived`, `disabled_at` set; the sense behind the false-archival incidents) | `src/agent_storage.py::archive_agent` |
| `archive (knowledge-graph entry)` | Has this discovery aged out of default search? (ephemeral entries after the lifecycle threshold; still retrievable with `include_archived=true`, never deleted) | `src/knowledge_graph_lifecycle.py::_archive_ephemeral` |
| `archive (file rotation)` | Where did an old log or data file get moved? (`archive_dir` under a log or data directory) | `src/background_tasks.py` |

The first two are both reversible in practice but reached through separate paths, and only the first carries identity consequences: an archived agent that was merely quiet is the failure `proof of life` describes. "Archived" on its own, in an audit or census row, names none of the three.

---

### orphan — agent vs. knowledge-graph entry vs. lineage claim

| Sense | Question it answers | Canonical source |
|---|---|---|
| `orphan (agent)` | Is this stale, unlabeled or explicitly `archive-eligible`-tagged agent an archival candidate? (a pure predicate over update count and age; an agent with zero updates is a *ghost*, deliberately excluded; names and automatic class tags do not opt an agent in) | `src/agent_lifecycle.py::classify_for_archival` · `src/agent_lifecycle.py::auto_archive_orphan_agents` (protections are checked before classification; mutation is separately gated by `UNITARES_ENABLE_AUTO_AGENT_ARCHIVAL`) |
| `orphan (knowledge-graph discovery)` | Does this discovery have no inbound edges, i.e. nothing references it? (structural; the query may add an age cutoff) | `src/storage/knowledge_graph_age_search.py::get_orphan_discoveries` |
| `orphan (lineage claim)` | Is this provisional lineage claim unsupported, and so demotable? (`orphan_candidate` / `orphan_demoted` / `orphan_demote_failed` in the R1 sweep) | `src/identity/r1_maintenance.py::sweep_provisional_lineage` · `r1-verify-lineage-claim.md` |

Three structurally different questions: liveness over time, graph connectivity, and evidential support for a claimed ancestor. An audit row or sweep name containing "orphan" does not say which. Informal uses (a lease or OS process left behind by a crashed owner) appear in BEAM comments but have no code predicate; they are plain English, not this term.

---

### heartbeat — four different signals

| Sense | Question it answers | Canonical source |
|---|---|---|
| `heartbeat (lease)` | Is this holder's time-bounded claim or presence still renewed? (renewal moves `expires_at`; liveness is `expires_at > now()`; deliberately does *not* go through the check-in path) | `beam-coordination-kernel.md` (`POST /v1/lease/heartbeat`) · `src/mcp_handlers/identity/agent_presence_lease.py::schedule_agent_presence_heartbeat` |
| `heartbeat (agent check-in)` | Did an idle agent loop send a real, low-content governance check-in? (it *does* write a state update, with `epistemic_class` `substrate_observation`) | `agents/sdk/src/unitares_sdk/agent.py::_send_heartbeat`; the monitor-side reading is `src/resident_progress/heartbeat.py::HeartbeatEvaluator` (cadence derived from last check-in time, not a separate ping) |
| `heartbeat (host observation)` | Was the hook-parent host process seen alive by a hook? (a `runtime_observation.heartbeat` audit row; never written to `core.agent_state`; proves nothing about agent activity) | `src/runtime_observations.py::VALID_KINDS` · `src/http_routes/substrate.py::http_runtime_activity` |
| `heartbeat (OS process file)` | Is this server process still writing its liveness file so cleanup does not reap it? | `src/process_cleanup.py::write_heartbeat` |

The `proof of life` entry's self-attested row says "heartbeat/check-in" as though they were one thing. They are not: the lease heartbeat is explicitly *not* a check-in, the agent check-in heartbeat is one, and the host-observation heartbeat is evidence of neither. Bind the sense before reasoning about what a heartbeat proves.

---

### resident — roster label vs. calibration class

| Sense | Question it answers | Canonical source |
|---|---|---|
| `resident (roster label)` | Is this identity's onboarding name declared in the deployment's `UNITARES_RESIDENTS` roster, so it is stamped `persistent` + `autonomous` at mint? (by default: a name absent from the roster is stamped `ephemeral` instead, and an identity that already carries tags keeps them either way) | `docs/operations/resident-roster.md` · `src/grounding/onboard_classifier.py::RESIDENT_DEFAULT_TAGS` · `src/grounding/class_indicator.py::load_resident_labels` |
| `resident (calibration class)` | Which per-behavior-class scale constants apply to an agent carrying `persistent` + `autonomous` tags, independent of any roster name? (`resident_persistent`) | `src/grounding/class_indicator.py::CLASS_RESIDENT_PERSISTENT` · `src/grounding/class_indicator.py::classify_by_label_and_tags` |

Precedence matters: `classify_by_label_and_tags` resolves a roster label *first* and returns the label itself as the class, so a roster resident is **not** in class `resident_persistent`; that class is the tag-derived fallback for agents whose name is not on the roster. The roster defaults to empty: installing UNITARES selects no named residents. The informal use, "a launchd or cron fleet agent", is a deployment label and, per `identity.md`, "not an ontological category".

---

### verdict — behavioral tier vs. policy recommendation vs. response wrapper

| Sense | Question it answers | Canonical source |
|---|---|---|
| `verdict (behavioral tier)` | How risky does this agent's current EISV state read, on the three-step `safe` / `caution` / `high-risk` scale? | `src/behavioral_assessment.py::assess_behavioral_state` |
| `verdict (policy recommendation)` | What action did the inference layer recommend before actuation? Read `policy_evaluation.action` / `sub_action`; the effective `action` may differ under `observe`. | `src/monitor_decision.py::make_decision`; `src/agent_loop_detection.py::apply_policy_actuation_posture` |
| `verdict (response wrapper)` | What plain-language interpretation and next step accompany this reading? The object at `verdict` carries `value`, `meaning` and `next_action`; `verdict.value` is not the operational `action`. | `src/governance_glossary.py::explain_verdict` |

These are decoupled in code: a `high-risk` tier can accompany `proceed`, and a
`safe` tier can accompany a pause recommendation. The `VERDICTS` runtime table
lists words from multiple vocabularies, and the monitor variable
`unitares_verdict` holds the *tier*. Bind the sense before quoting a verdict.

The effect veto on governed spawns and writes vetoes on the behavioral tier
only under `enforce`. Under `observe` it still reads and returns the tier, and
a `high-risk` tier comes back with `verdict_advisory: true` and refuses nothing; status, identity tier, effect
binding and a non-`approve`/`guide` action still veto in both postures
(`src/http_routes/effects.py::http_effect_veto`).

---

### confidence — forecast vs. derived estimate vs. estimator maturity

| Sense | Question it answers | Canonical source |
|---|---|---|
| `confidence (reported forecast)` | What probability did the caller state for a result that can later be graded? Supplying `confidence` can mint a `prediction_id`; retain it for `record_result`. | `docs/guides/AGENT_SESSION_WALKTHROUGH.md`; `src/mcp_handlers/updates/post_update_helpers.py::_self_report_record` |
| `confidence (effective)` | What value reached the update after identity-assurance dampening? It can differ from `confidence_reported`. | `src/mcp_handlers/updates/post_update_helpers.py::_self_report_record` |
| `confidence (derived fallback)` | What internal estimate is used when the caller omits confidence? Its legacy coherence dependency is disclosed in `confidence_reliability`; it does not become an agent-reported forecast or mint a tactical prediction. | `src/confidence.py`; `docs/EISV_COMPUTATION.md` |
| `confidence (behavioral / baseline)` | Is there enough history to use behavioral assessment or self-relative deviation? This is estimator maturity, not a probability the work will succeed. | `src/behavioral_state.py`; `docs/EISV_COMPUTATION.md` |

Omit forecast confidence when there is no forecast to score. An assurance tier,
an estimator's warmup progress, and a caller's probability answer different
questions even when all are described as "confidence".

---

### review — advisory critique vs. governed session vs. implementation check

| Sense | Question it answers | Canonical source |
|---|---|---|
| `review (advisory critique)` | What assumptions or alternatives should be reconsidered? `consult(purpose="critique")` returns advice, not an on-record governed verdict or completed implementation review. | `docs/CAPABILITIES_AND_DEPLOYMENT.md`; [`github-workflow-conventions.md`](../operations/github-workflow-conventions.md#review-workflow) |
| `review (governed dialectic)` | What positions, objections, conditions and resolution were recorded in this session? `request_review` opens the workflow; a request does not establish a completed review. | `docs/PRODUCT_DEFINITION.md`; `docs/REVIEWER_GUIDE.md` |
| `review (implementation)` | Did an independent reviewer examine the actual diff and relevant context? Repository review records bind that examination to a revision; model family determines independence. | [`docs/operations/github-workflow-conventions.md`](../operations/github-workflow-conventions.md#review-workflow) |

No entry here changes review policy. A request, a critique, and a completed
diff review provide different evidence; use the record appropriate to the claim.

---

### margin — check-in thresholds vs. recovery eligibility

| Sense | Question it answers | Canonical source |
|---|---|---|
| `margin (check-in)` | How close is the state to a policy threshold that could be measured? Read `nearest_edge`, `margin_scope` and `unmeasurable_edges`; `comfortable` can cover only some edges. | `config/governance_config.py`, `GovernanceConfig.compute_proprioceptive_margin` |
| `margin (recovery)` | How far is this agent from the risk and active-void conditions governing self-recovery? `recovery.margin.v2` excludes legacy coherence from authority. | `src/mcp_handlers/lifecycle/recovery_policy.py::compute_recovery_margin` |

Neither margin is an attractor-basin position. Do not transfer a check-in's
`comfortable` label into permission to resume a lifecycle hold.

---

### tier — five scales that share the word

| Sense | Question it answers | Canonical source |
|---|---|---|
| `tier (trajectory trust)` | How much trajectory history backs this UUID? (0 unknown, 1 emerging, 2 established, 3 verified) Lineage enters the tier conditions only as a gating `lineage_similarity`; an ungated reading is reported as `lineage_reading` and counts as unknown, which cannot newly reach tier 3 and does not demote a tier 3 already held. | `src/trajectory_identity.py::compute_trust_tier` |
| `tier (identity assurance)` | How strongly is this identity claim bound right now? (weak / medium / strong) | `src/mcp_handlers/updates/phases.py::_compute_identity_assurance` |
| `tier (outcome anchor)` | Is this outcome's provenance exogenous, soft self-attested, or excluded? | `src/grounding/outcome_anchors.py::AnchorTier` |
| `tier (tool catalog)` | How prominent is this tool in the progressive tool listing? (essential / common / advanced) | `src/tool_meta.py::TIERS` |
| `tier (grounding estimator)` | Which estimator rung computes E? (the module docstring's Tier 1 FEP, stubbed, Tier 2 resource, Tier 3 heuristic) | `src/grounding/free_energy.py` |

The pair most likely to be mis-bound is trajectory trust and identity assurance: both read as "identity strength", and `identity.md` uses "trust tier" for the first and a bare "tier: strong" for the second. They are computed from different evidence and neither implies the other.

---

## Persistence false friends

Not homonyms: each is a single-sense storage name whose word suggests the wrong
EISV axis. Map a column to an axis by its writer, not by its name. Canonical
mapping: `src/db/mixins/state.py` (see rule 3 — this note points there rather
than re-defining it).

- `core.agent_state.entropy` holds **S** (`src/agent_storage.py`,
  `record_agent_state(entropy=S, …)`), not E.
- `core.agent_state.volatility` holds **V** ("void maps to volatility column").
- **E** has no column; it lives in `state_json.E`.

---

## Single-sense load-bearing terms

These currently answer one question each. Listed so a future split is visible
against a baseline.

| Term | Question it answers | Canonical source |
|---|---|---|
| `UNITARES` | What shared system attributes and preserves agent identity, claims and evidence, review, outcomes, and reconstruction? A self-hosted, single-operator federation kernel. | `docs/PRODUCT_DEFINITION.md` |
| `federation` | Which independent runtimes share the record and authority domain? Many runtimes connect to one operator-controlled server; this does not mean replication between independent servers. | `docs/PRODUCT_DEFINITION.md` |
| `single-operator` | Whose administrative root does a deployment answer to? One: the person or team that runs the server and holds its operator credentials, not one user. Roots that do not share trust are the cross-operator (multi-principal) case. | `docs/PRODUCT_DEFINITION.md` |
| `finding` | What durable claim, evidence, correction or unresolved question should another agent retrieve? Search before storing; keep its sources and later revisions attached. | `docs/CAPABILITIES_AND_DEPLOYMENT.md`; `docs/PRODUCT_DEFINITION.md` |
| `supersession` | Which newer finding replaces this older claim, and where can the reader follow that correction? It records replacement rather than silently erasing the original. | `docs/PRODUCT_DEFINITION.md`; `docs/CAPABILITIES_AND_DEPLOYMENT.md` |
| `reconstruction` | What can a successor recover from findings, review conditions, history and outcomes, given each surface's retention and authorization? Retrieval is not proof that the successor integrated the record. | `docs/CAPABILITIES_AND_DEPLOYMENT.md`; `docs/PRODUCT_DEFINITION.md` |
| `check-in` | What work report and derived state did this update record? `sync_state` retains a bounded report excerpt; durable claim text belongs in a finding. An agent-authored check-in expresses a meaningful judgment, not a heartbeat obligation. | `docs/PRODUCT_DEFINITION.md`; `AGENTS.md`, *Codex-specific wiring* |
| `outcome event` | What result actually occurred, with what provenance and evidence grade? A typed result can be recorded with or without a prediction binding; recording it is distinct from predicting it. | `docs/PRODUCT_DEFINITION.md`; `docs/CAPABILITIES_AND_DEPLOYMENT.md` |
| `prediction` | Which forecast should a later observed outcome grade? Preserve the `prediction_id` when one is minted and attach the actual result through `record_result`. | `docs/guides/AGENT_SESSION_WALKTHROUGH.md` |
| `model` | Which specific model produced the work or review? Record the actual identifier; a model is distinct from its host and base-model family. | `docs/operations/github-workflow-conventions.md`, *Reviewer selection is an agent decision* |
| `family` (review independence) | Which lab's base-model lineage produced the contribution? `anthropic`, `openai`, `google`, or `unclassified` when no classified lineage is established; two models in one family do not supply independent family coverage. | `docs/operations/github-workflow-conventions.md`, *Reviewer selection is an agent decision* |
| `host` | Which harness ran that model for this contribution? A host can run multiple model families and does not itself establish review independence. | `docs/operations/github-workflow-conventions.md`, *Reviewer selection is an agent decision* |
| `process-instance` | Which live subject is speaking right now? | `identity.md`, `harness-substrate-plurality.md` |
| `EISV` | What proprioceptive state vector says how this agent is running right now? | `eisv-proprioception-contract.md`; runtime `primary_eisv` / `behavioral_eisv` / `ode_eisv` fields |
| `outcome label` | What external evidence/rubric classified a result as task-negative, contract/process violation, authority/harm, synthetic fixture, or unknown? | `eisv-proprioception-contract.md`; `audit.outcome_events.is_bad` is the compact storage label, not a moral verdict |
| `registry` (identity layer) | Which governance record is this claim bound to? (the UUID) | `harness-substrate-plurality.md`, `identity.md` |
| `transport` | Through what channel does the process act? (CLI, MCP-http, Discord, cron) | `harness-substrate-plurality.md` |
| `lease` | What time-bounded claim to a surface is live, with what proof obligation and expiry? | `beam-coordination-kernel.md` |
| `handoff` | How is custody of a lease (or of work) transferred without TTL expiry or ghost claims? | `beam-coordination-kernel.md`, `identity.md` |
| `locus` | What situated coordinate is this? (guild_id, channel_id, tab_id, profile) | `harness-substrate-plurality.md` |
| `episode` | What bounded local interaction span is this? (one thread, one CLI conversation) | `harness-substrate-plurality.md` |
| `affordance_state` | What reach/permissions/capability does the agent actually have at event time? | `harness-substrate-plurality.md` |
| `assurance` (`identity_assurance`) | How strongly is this identity claim grounded? (tier + source) | `harness-substrate-plurality.md`, `identity.md` |
| `governance_mode` | Under what authority context was this write made? (explicit / ambient / gated / lifecycle / posthoc) | `harness-substrate-plurality.md` |
| `epistemic_class` | What kind of report is this, and who composed it? `agent_report`, `substrate_interpretation`, `substrate_observation`, or `prediction`; server-written bootstrap rows can be `synthetic`, which the check-in API does not accept. This labels provenance, not accuracy or volition. | `src/mcp_handlers/updates/phases.py::_ALLOWED_EPISTEMIC_CLASSES` · `eisv-proprioception-contract.md`; omission still defaults to `agent_report`, so the label alone does not verify authorship |
| `typed absence` | *What kind* of absence is this? (`not_found` / `pending` / `expired` / `stale` / …) — never a bare null | `beam-coordination-kernel.md` |
| `provenance envelope` | What situated facts surrounded this single governance write? | `harness-substrate-plurality.md` (s22 write_context) |

---

## Open gaps (terms we're already pointing at but haven't coined)

These are places where the vocabulary lags the thing. Tracked here so the gap is
explicit, not silently papered over by reusing a near-term.

- **BEAM-resident agent has no `harness (agent body)` value.** The documented
  lease `harness` values are `hermes / claude_code / codex / dispatch / lumen`
  (`beam-coordination-kernel.md`, an open "etc." list rather than a closed
  enum) — none of them names
  an agent whose body *is* a BEAM/OTP process (Sentinel Wave 1, Wave 3 handler
  dispatch). The BEAM coordination kernel itself is **not** a harness — it is a
  coordination substrate, a peer of UNITARES governance (it explicitly
  disclaims the role: "Do not replace Hermes as the agent harness"). But an
  agent *resident on* BEAM needs a harness value the taxonomy hasn't minted.
  This is the distinction that prompted this glossary. See
  `harness-substrate-plurality.md` layer table and `beam-coordination-kernel.md`
  non-goals.
  - *Sub-distinction (orchestrated agents).* When a BEAM process *spawns* a
    non-BEAM agent (`dispatch_beam` → a `claude`/`codex` OS process) there are
    **two** bodies: the **holder body** — the supervised BEAM process that owns
    the agent's OS process and observes its `:DOWN` — and the **agent body** —
    the spawned CLI the agent reasons in. The `harness (agent body)` value names
    only the latter; the holder body has no term. They must not be conflated:
    the load-bearing rule is *the PID models the holder, not the agent's
    governance self* — the orchestrator gives the holder honest lifecycle but
    must not forge the agent's identity (`dispatch_beam` PLAN, "ontology
    payoff" + identity-honesty caveat).
- **`affordance_state` shape is uncoined.** Boolean reach? Capability list?
  Permission diff? Named as the most new-territory field in the provenance
  envelope; the *term* exists but the *type* does not.
- **`episode` nesting is undecided.** Clean for Discord threads (one thread =
  one episode); ambiguous for a long shell session with many invocations. The
  question is answered; the granularity is not.

---

## Registers (the second axis)

The vocabulary feels unbounded because it spans several **registers** — parallel
ways of describing the *same* underlying referents, each existing for a different
reason. The term count is not really growing without bound; a roughly fixed set
of referents is being named in five registers. Tagging a term's register is the
orthogonal second axis to "question answered."

| Register | What it is *for* | Source of truth |
|---|---|---|
| **philosophical** (grounding) | What counts as real / earned vs. performative | `identity.md` — three stances, layered taxonomy |
| **fep** (modeling) | A research interpretation of the math, borrowed from the Free Energy Principle / active inference; it does not justify the deployed computation | external (Friston); adopt only when *earned* |
| **ops** (mechanism) | How it's implemented | handlers, lease plane, EISV code |
| **standard** (public) | How an outside AI/ML engineer would name the referent — the register for public copy, dashboards, pitch, onboarding intros | external observability / MLOps conventions (drift, telemetry, health signals, guardrails). Pulled from `ops`, **never** from `fep` |
| **manifesto** (norm) | What must *not* be built | Synthetic Life Axioms (`identity.md` cites them) |

**Public-copy rule.** Any public-facing surface (pitch, dashboard labels,
README first paragraph, onboarding intros) names a referent from the `standard`
column. It must not borrow from `fep` — a physics term on a public surface
claims rigor the deployed system does not drive behavior with (see the
code-grounded correction below). `ops` symbols (`EISV`, `basin`) stay the
internal and paper vocabulary; `standard` is their translation, not a rename.

**Guardrail — "name nothing more rigorous than it is."** This is the sibling of
the manifesto axiom *"build nothing that appears more alive than it is."* A `fep`
term (`free energy`, `Markov blanket`, `active inference`) is seductive because
it *sounds* earned — it makes the system sound like it is doing variational math
it may not be doing. A physics term enters the `ops` or `philosophical` registers
only when the mapping is **earned** (the math actually holds), not as decoration.
This is the same earned-vs-performative gate `identity.md` applies to identity,
applied here to borrowed rigor.

## Cross-register map (Rosetta — skeleton)

One row per **referent**; columns are its name in each register. This bounds the
"unbounded nomenclature" into a finite table that grows by *rows* (new referents),
not by uncontrolled vocabulary. Status marks the `fep` column specifically:

- **✓ earned** — mapping holds and *drives behavior* (verdict path) today.
- **◐ research-lens** — implemented as real math in the **ODE / grounding tiers**, but **not wired to the verdict path as the mapped physics** (the ODE owns only the cold-start Φ verdict, and after warmup leaks into `E`/`I` through compatibility coupling — see the second correction below); honest, not decorative, but not yet load-bearing. (Added 2026-06-20 after reading the code; see correction below.)
- **~ candidate** — plausible conceptual fit, *not yet* implemented anywhere; decorative if shipped as fact.
- **✗ false friend** — looks like a synonym across registers but is a different referent; do not conflate.

| Referent | philosophical | ops | standard (AI/ML) | fep | manifesto |
|---|---|---|---|---|---|
| Agent identity | layered continuity bundle | `uuid` + `client_session_id` | session / agent ID, trace ID | — | must be earned, not performative |
| Internal state | behavioral trajectory | `EISV` state vector | **runtime state telemetry** / state estimate | ◐ ODE state (`governance_core/dynamics.py`); target `E=−F` tiered+stubbed in `grounding/free_energy.py` | — |
| Healthy operating region | "stable self" | `basin` (+ health gating) | **operating regime** (healthy / degraded) / health band | ◐ attractor — **real** in `check_basin` (bistable ODE), but verdict path uses a configured `BASIN_HIGH` box, not the attractor | — |
| Deviation signal | — | `running hot`, basin-edge crossing | **drift** / anomaly signal | ◐ `running hot` (V-sign) ships; `surprise`/prediction-error as `−log P` does not | — |
| Agent↔world boundary | process-instance boundary | `lease surface`, `affordance_state` | resource scope / permissions boundary | ✗ Markov blanket (**false friend** — statistical conditional-independence boundary, *not* a coordination claim) | — |
| Custody transfer | lineage / inheritance | `handoff` | handoff / ownership transfer *(already standard)* | — | — |
| Proof of life | process-instance liveness (self-attested vs. observed) | `heartbeat` (self-attested) · monitor `:DOWN` (externally-observed) | heartbeat / liveness check *(already standard)* | ~ non-equilibrium steady state / self-maintenance | "build nothing more alive than it is" |
| Belief revision | dialectic resolution | `dialectic` | **escalation / peer review** | ~ active inference / belief updating | — |
| Confidence grounding | earned vs. performative | `identity_assurance` tier, calibration | calibration / confidence score *(already standard)* | ~ precision-weighting | — |

**Reading the `standard` column.** Four of the nine referents already *are* the
standard term (`drift`, `heartbeat`, `handoff`, `calibration`) — the
exotic-sounding load concentrates in three: `EISV`, `basin`, and `dialectic`
(plus `valence`/`running hot`). Translating just those three on public surfaces
removes most of the "too much jargon" friction without touching the internal or
paper vocabulary. The `standard` column carries no `fep`-style status markers
(✓/◐/~/✗) — those grade the physics mapping's rigor; the `standard` column is a
naming convenience, not a rigor claim.

**Correction (code-grounded, 2026-06-20).** The skeleton's first claim — "physics
register is aspirational, all `~`, zero earned" — **was wrong, and reading the
code corrected it.** Three rows are `◐ research-lens`, not `~`:

- `governance_core/dynamics.py` is a **real dynamical-systems ODE** (full `dE/dt…dV/dt`,
  RK4, coherence feedback, soft barriers, `compute_equilibrium`, contraction-theory
  convergence, and `check_basin` — a genuine bistable basin of attraction).
- `src/grounding/free_energy.py` already implements the **"name nothing more
  rigorous than it is" guardrail in code**: a 3-tier estimator where Tier-1 FEP is
  explicitly `raise NotImplementedError("…Phase 2 scope")`, Tier-2 resource ships,
  and every value carries a `source=` provenance tag so a heuristic is never
  laundered as a measurement. The guardrail predates this glossary and runs at
  runtime.
- `docs/EISV_COMPUTATION.md` already states the deployed-vs-target split this table
  was re-deriving: deployed EISV = "auditable heuristic blends, EMA-smoothed";
  target = `E`as`−F`, `I`as mutual information, `S`as entropy. The ODE is **not
  the verdict owner**: behavioral assessment owns the post-warmup verdict.

**Second correction (2026-09-18).** This passage originally quoted
`EISV_COMPUTATION.md` as saying the ODE "runs in parallel and does NOT drive
verdicts", and built a "two independent loops" reading on it. That source was
corrected on 2026-08-29: the old line "describes authority, not causal
independence." The behavioral sensor still blends the legacy ODE `C(V)`
coherence term into 25–30% of `E` and 30–40% of `I`, and uses ODE-derived
regime inputs. Two more channels exist (at that snapshot): before behavioral authority (check-ins 1–2 under legacy filling, or 1–5 under current `HU1` defaults; see `docs/EISV_COMPUTATION.md`), the verdict is owned
by the Φ cold-start prior, and Φ is evaluated on the ODE state
(`src/monitor_phi.py`); and when a caller omits confidence, 55% of the fallback
estimate's base is the same legacy `C(V_ODE)` scalar, which feeds calibration
history (`docs/EISV_COMPUTATION.md`, `src/confidence.py`). So the ODE owns the
cold-start verdict and does not own the post-warmup verdict, but after warmup it
still *reaches* verdicts, through compatibility couplings rather than through its
attractor semantics.

So the accurate finding is sharper than "aspirational": **the physics is built
but not wired as physics.** The verdict path is a heuristic loop (EMA + z-score +
`BASIN_HIGH` health gate) that owns post-warmup decisions; the ODE is a research
lens that owns the cold-start Φ verdict and otherwise reaches the verdict path
only through compatibility couplings (the `C(V)` term in `E`/`I`, the regime
inputs, the confidence fallback).
Promoting a `◐` to `✓` does not mean *building* the math; it means **wiring the
existing ODE/grounding forms onto the verdict path deliberately, as the thing they
claim to be** — a real control-loop change to trajectory/telemetry, gated
tier-by-tier with the provenance honesty already in place. The existing coupling
is compatibility debt, not a head start: it changes the `E`/`I` distribution and
every downstream baseline, so removing or replacing it needs a shadow evaluation
first.

The register model still holds for these nine rows (four grading registers plus
the `standard` public-naming column); if a referent won't fit a
column, that absence is a finding (e.g. most rows have no genuine `manifesto` name
— the norm register governs a few load-bearing referents, not all of them), not a
gap to backfill.

### FEP promotion conditions (roadmap)

**Research sketches, not implementation authorization.** The conditions below
describe proposed interpretations, not adopted scientific stop rules or a
current delivery order. The [EISV core-boundary proposal](../proposals/active/eisv-core-boundary-v0.md)
governs staged implementation; the [claim ledger](../EVIDENCE_AND_LIMITS.md#claim-ledger)
governs evidence of benefit. A stronger mathematical mapping does not by itself
validate outcome prediction or authorize enforcement.

Each `~ candidate` from the table above, with the **falsifiable condition** it
must meet before its `fep` cell is promoted to `✓ earned`. The discipline: if you
can't state a test that would *fail*, the mapping is decoration, not rigor. Listed
most-reachable first.

| Candidate mapping | Earned when (falsifiable test) | Reachability |
|---|---|---|
| assurance/calibration → **precision-weighting** | An observation's effect on state/calibration is scaled by its assurance as an explicit inverse-variance **precision** term — low-assurance writes are down-weighted *proportionally*, not by category. Test: the update weight is a continuous function of assurance, derivable as precision, not an `if tier == weak` branch. (`identity.md` already gestures at this: "a gated pre-check should not weight calibration the same way an explicit check-in does.") | **High** — closest to earnable; the weighting intent already exists, it just needs to be Bayesian rather than categorical. |
| basin → **attractor / characteristic-state set** | *Already built (`◐`)* — the attractor exists in `check_basin` (bistable ODE). Earned (`✓`) when the **verdict path's** basin gate is the ODE attractor, not the static `BASIN_HIGH` box in `behavioral_assessment.py`. Test: the gate edge moves with the dynamics; replacing the config box with the ODE separatrix changes no test that depends on a *real* edge. | **High** — not "build the math" but "wire ODE→verdict path"; the math is done. |
| EISV → **generative-model belief state** | *Partly built (`◐`)* — the ODE evolves EISV; what's missing is **uncertainty**: EISV is a point estimate. Earned when EISV carries explicit precision (a distribution) and updates approximate free-energy minimization, not EMA smoothing. Test: the EISV update equals/approximates FE-minimization under a stated generative model. | **Medium** — the prerequisite that unlocks three rows; needs EISV distributional (mean + precision). |
| running-hot / basin-edge → **surprise / prediction error** | The hot signal is computed as (an approximation of) `−log P(behavior \| model)` under an explicit generative model — how *unexpected* current behavior is, not variance-from-norm. Test: high surprise provably drives belief updates (couples to the EISV and dialectic rows). | **Medium** — depends on EISV-as-belief-state landing first. |
| dialectic → **active inference / policy selection** | Resolution is formalized as selecting the position/action that minimizes **expected** free energy (future surprise), with an explicit EFE objective. Test: a dialectic verdict is reconstructable from an EFE computation, not an LLM judgment or scoring heuristic. | **Medium-low** — the largest formalization lift. |
| heartbeat → **non-equilibrium steady state / self-maintenance** | Proof-of-life is contingent on the agent *actively maintaining its own boundary/characteristic states* (resisting dissipation), not emitting a TTL ping. Test: liveness fails when self-maintenance work stops, even if the timer fires. | **Decorative — recommend demote.** A TTL heartbeat is an ops timer; "NESS" is almost certainly borrowed rigor here. Drop the `fep` name unless heartbeat is re-grounded in real self-maintenance. |

**On the false friend.** `Markov blanket` stays `✗` for the lease-surface
referent — they are not the same boundary. *If* the system ever wants a genuine
Markov-blanket referent, it is the conditional-independence boundary separating an
agent's internal states from external ones (sensory + active states mediating) —
closer to `affordance_state` than to a coordination claim — and it is earned only
when that statistical independence structure is actually modeled, not asserted.

**Research reading:** an existing ODE is a prerequisite, not evidence that its
attractor should replace a policy gate. Distributional EISV, precision weighting,
surprise and active inference remain proposed formalizations with separate
modeling and validation work. These sketches do not set the implementation
order or authorize a change to the default observation posture.

---

## Maintenance

When a sweep finds a new collision, add it to the high-risk table here and log
the sweep as a dated audit at `docs/ontology/glossary-drift-audit-YYYY-MM-DD.md`
(alongside `glossary-drift-audit-2026-12-09.md` so the public-site build picks
it up; superseded sweeps move to `archive/`). Keep
this file keyed by *question answered*; if you find yourself writing a definition
that leads with examples, you are seeding the next drift.

The mechanical half of that sweep now runs in CI:
`scripts/dev/check_glossary_drift.py` verifies this file still parses into the
structure the public-site viewer is generated from
(`scripts/dev/glossary_data.py`), that every `<file>.py::<symbol>` reference
here resolves to a real symbol, and that the cross-reference with the runtime
glossary (`src/governance_glossary.py`) holds. Only *semantic* drift — a term's
sense moving without its table row moving — still needs a human sweep. This
file's section headings and table shapes are load-bearing for that parse; if
you restructure them, run the checker before committing.
