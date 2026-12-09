# Identity Ontology — Reader's Guide

This folder is the system's **versioned identity ontology** — the conceptual model of what "an agent" is in UNITARES, plus the working RFCs that evolved it. It is referenced from `src/`, `tests/`, `AGENTS.md`, `CLAUDE.md`, and the paper. The folder name is load-bearing; renaming it is a refactor, not a cleanup.

## Start here (in order)

1. **[`identity.md`](identity.md)** — the canonical ontology doc, v2. Three stances (performative / descriptive / inventive), the layered taxonomy of continuity, and the Synthetic Life Axioms it's evaluated against. ~30 min read.
2. **[`plan.md`](plan.md)** — locator for the **June 14, 2026 resolution ledger** in [`plan-2026-06-14.md`](plan-2026-06-14.md). Its row states and dependencies are historical, not a current work queue.
3. **[`paper-positioning.md`](paper-positioning.md)** — how the ontology relates to the v6 paper and the planned v7. Read after `identity.md`.
4. **[`glossary.md`](glossary.md)** — the question-keyed vocabulary glossary: high-risk homonyms (substrate, fingerprint, basin, …), single-sense terms, and the cross-register Rosetta map. Published at [cirwel.github.io/unitares/glossary.html](https://cirwel.github.io/unitares/glossary.html) with an [interactive viewer](https://cirwel.github.io/unitares/glossary-viewer.html); drift-checked in CI (`scripts/dev/check_glossary_drift.py`).

The remaining files are RFCs and specs associated with rows in the archived ledger. References to `plan.md` below retain the historical row vocabulary; the locator leads to the complete snapshot.

## File naming convention

Prefixes correspond to row IDs in [`plan.md`](plan.md):

| Prefix | Stance | Meaning |
|---|---|---|
| `Q` | Open question | Things we don't know yet; resolved by re-reading + decision |
| `R` | Research agenda (**inventive**) | New primitives we're building so claimed continuity *earns* its claim |
| `S` | System implications (**descriptive**) | Cleanups so the system stops claiming what it can't verify |
| sub-letter (`s8a`, `s21b`) | Phase or sub-item of the parent row | |
| `v7-*` | Paper v7 alignment specs | |

So `r1-verify-lineage-claim.md` resolves row R1 in `plan.md`; `s1-continuity-token-retirement.md` resolves row S1; both phases of S8a are now [archived](archive/s8a-tag-discipline-audit.md).

## Index by category

Every current document in this folder has one entry below. Dated notes that current documents cite only as provenance are listed under [Archived](#archived).

**Conceptual entries** (read these for the model):
- [`eisv-proprioception-contract.md`](eisv-proprioception-contract.md) — EISV as proprioceptive telemetry, not an outcome oracle; separates measurement, diagnosis, policy, enforcement, and external labels
- [`eisv-telemetry-envelope-v1.md`](eisv-telemetry-envelope-v1.md) — additive observability contract for the per-check-in `eisv_telemetry` envelope (measurement → derivation → policy evaluation → enforcement result); no policy effect
- [`identity.md`](identity.md) — v2 ontology
- [`paper-positioning.md`](paper-positioning.md) — Q3, ontology ↔ paper relationship
- [`harness-substrate-plurality.md`](harness-substrate-plurality.md) — R6, identity across variable harness/model/transport
- [`beam-coordination-kernel.md`](beam-coordination-kernel.md) — R7, lease-plane coordination primitive
- [`glossary.md`](glossary.md) — question-keyed vocabulary glossary (see *Start here*)
- [`plan.md`](plan.md) · [`plan-2026-06-14.md`](plan-2026-06-14.md) — locator and preserved June 14, 2026 resolution ledger (see *Start here*)

**EISV claim governance** (how EISV claims may be stated and read):
- [`eisv-tested-claims-ledger.md`](eisv-tested-claims-ledger.md) — full 54-row source-cited audit ledger, wave notes, and dated SQL snapshots accompanying [`eisv-proprioception-contract.md`](eisv-proprioception-contract.md)
- [`eisv-decision-records.md`](eisv-decision-records.md) — full August–September 2026 governance decision records (`legacy C(V)`, coherence authority retirement, cold-start confirmation shadow, cold-start authority guard, V-reintroduction deferral)
- [`falsification-inference-containment-2026-08-22.md`](falsification-inference-containment-2026-08-22.md) — initial correction for five EISV falsification claims: separates source consumption, estimand identification, sample adequacy, and a pre-fixed decision standard
- [`falsification-design-system-audit-2026-08-23.md`](falsification-design-system-audit-2026-08-23.md) — authoritative inference and protocol correction for the tested-claim ledger, its recurring ablation reads, and the outcome-grounding stop rule

**Paper v7 specs and staging**:
- [`v7-fhat-spec.md`](v7-fhat-spec.md) — paper v7 generative-model spike (halted research hypothesis; cited by the S12 unblock condition and active proposals)
- [`v7-fhat-spec-v5-amendment.md`](v7-fhat-spec-v5-amendment.md) — v5 amendment to v7 spec
- [`v7-observer-self-loop-identification-boundary.md`](v7-observer-self-loop-identification-boundary.md) — why the registered v7 basin-flip/intervention question is unidentified by the proposed regression; what v7 may and may not report
- [`v7-related-work-draft.md`](v7-related-work-draft.md) — staging draft for the paper v7 related-work section; synthesizes the ontology's prior-art boundaries for transfer to the paper repo

**Research RFCs** (R-rows, *inventive* primitives):
- [`r1-verify-lineage-claim.md`](r1-verify-lineage-claim.md) — behavioral-continuity verification (shipped)
- [`r2-honest-memory-integration.md`](r2-honest-memory-integration.md) — honest memory integration (Phase 1 shipped; retained as the canonical protocol while Phase 2 and its telemetry gate remain open)
- [`r6-episode-fork-response-shape.md`](r6-episode-fork-response-shape.md) — R6 sub-item, episode-fork API shape

**System RFCs** (S-rows, *descriptive* cleanups):
- [`s1-continuity-token-retirement.md`](s1-continuity-token-retirement.md) — token deprecation plan
- [`s10-fleet-aggregation-plan.md`](s10-fleet-aggregation-plan.md) — fleet aggregation
- [`s15-server-side-skills.md`](s15-server-side-skills.md) — server-side skills surface
- [`s21-session-resolution-bypass-incident.md`](s21-session-resolution-bypass-incident.md) — S21 incident record

**External prior-art and competitive analysis** (inputs to the paper's §10 spine and to product scope):
- [`trajectory-identity-prior-art-2026-06.md`](trajectory-identity-prior-art-2026-06.md) — foundational-theory anchors and their verdicts
- [`competitive-survival-audit-2026-09.md`](competitive-survival-audit-2026-09.md) — product-level keep/merge/stop audit against A2A, NeMo Relay, cloud control planes, and observability standards; its keep/interface/freeze list is a cited input to active proposals
- [`competitive-analysis-2026-09.md`](competitive-analysis-2026-09.md) — claims falsification audit and market map: every public claim typed and classed against the strongest substitute opened (cloud agent platforms, A2A, NeMo Relay, AgentLens, the IETF audit-trail draft); supersedes the June map as the market map, the June paper-positioning verdicts stand
- [`openshell-federation-fit-2026-10.md`](openshell-federation-fit-2026-10.md) — NVIDIA OpenShell read in full history: the enforcement-versus-record layer split, and four candidate opt-in federation seams (gateway `post_commit`, OCSF ingest, in-sandbox MCP, subagent lineage)

**Dated records kept in place**:
- [`glossary-drift-audit-2026-12-09.md`](glossary-drift-audit-2026-12-09.md) — latest semantic sweep of [`glossary.md`](glossary.md) (trajectory lineage gating, the three senses of "receipt", plain check-in reply labels, and the effect veto under `observe`); published on the public site by `scripts/dev/build_public_site.py`

## Archived

Dated notes in [`archive/`](archive/README.md). Archive placement does not reject a finding or change a decision recorded in the note; it says that no current document relies on the note except as provenance or a pointer to its full text.

- [`archive/glossary-drift-audit-2026-06-20.md`](archive/glossary-drift-audit-2026-06-20.md) — the point-in-time vocabulary sweep that seeded [`glossary.md`](glossary.md); cited by the glossary's audit trail and the drift ledger
- [`archive/glossary-drift-audit-2026-09-18.md`](archive/glossary-drift-audit-2026-09-18.md) — semantic re-sweep of the glossary (ODE coupling correction; V / coherence / drift / entropy homonyms); superseded by the 2026-11-01 audit
- [`archive/glossary-drift-audit-2026-11-01.md`](archive/glossary-drift-audit-2026-11-01.md) — semantic sweep of the glossary (policy actuation, identity, evidence boundaries and core vocabulary); superseded by the 2026-12-09 audit
- [`archive/s8a-tag-discipline-audit.md`](archive/s8a-tag-discipline-audit.md) — S8a Phase 1 tag-discipline audit (2026-04-23)
- [`archive/frontier-brief-2026-09-24.md`](archive/frontier-brief-2026-09-24.md) — source check of an operator-supplied weekly frontier brief (Anthropic oversight metrics, OpenAI assessment principles, WorkWorlds, RoboHarm) mapped onto existing work; records the operator disposition that produced the outcome-binding assurance case
- [`archive/frontier-brief-2026-10-05.md`](archive/frontier-brief-2026-10-05.md) — source check of the 2026-09-28 to 10-05 brief: configuration manifest as a join over existing write-context fields; the coordination ablation stopped on feasibility
- [`archive/frontier-brief-2026-10-12.md`](archive/frontier-brief-2026-10-12.md) — source check of the 2026-10-05 to 10-12 brief: evaluation envelope, capability lease and revoke-between-plan-and-execute mapped onto the governed-effect plane; basis for the file-write custody recheck
- [`archive/competitive-analysis-2026-06.md`](archive/competitive-analysis-2026-06.md) — runtime-governance neighbors: MI9 (head-to-head) and Auton (different layer); superseded as the market map by `competitive-analysis-2026-09.md`, its paper-positioning verdicts stand
- [`archive/neohorse-1-triage-2026-09.md`](archive/neohorse-1-triage-2026-09.md) — NeoHorse-1 (arXiv:2609.08183); training-plane neighbor, not encroaching, but it collides on the word *harness*
- [`archive/ledger-triage-2026-06-11.md`](archive/ledger-triage-2026-06-11.md) — read-only triage of the deferred/blocked `plan.md` rows against their unblock triggers
- [`archive/s8a-phase2-prep.md`](archive/s8a-phase2-prep.md) — S8a Phase 2 prep (2026-04-29): day-6 class-tag distribution and the stamp-gap reframing of Phase 2

## Operator-archived docs

Not every doc cited by a `plan.md` row is in this repository. On 2026-05-21 the internal-dialogue artifacts — council review notes, dated dogfood reports, implementation handoffs — were moved to the operator's private archive (commits `27642d1` / `4ad624a`); the load-bearing specs above were restored, the rest stayed archived. Archived from this folder: the R5 memory-deepening spec, the R6 dogfood/envelope evaluations, the S7 KG-provenance schema, S11-a skill-text drift, S20 cache-scope narrowing, and the S21 council-review series (`s21-fix-council-review`, `s21b-*`). `plan.md` still cites them by filename — that's intentional; the ledger is the historical record. `docs/handoffs/` is gitignored for the same reason (operator-local handoffs, cited from public docs as provenance). The in-repository [`archive/`](archive/README.md) above is separate: its notes remain public and linked.

## How rows resolve

Historically, a ledger row progressed: open → spec doc lands here as `{id}-*.md` → council review → operator decision recorded inline → implementation shipped (referenced from `src/` and tests) → row marked **Resolved** in `plan.md` with a date. The June ledger is now a preserved snapshot; current work belongs in the roadmap and linked issues, rather than edits to that historical board.

## What this folder is not

- Not the system's runtime API — see [`docs/UNIFIED_ARCHITECTURE.md`](../UNIFIED_ARCHITECTURE.md) and [`docs/integration/MCP_CLIENTS.md`](../integration/MCP_CLIENTS.md).
- Not deployment/operator docs — see [`docs/operations/`](../operations/) and [`docs/install/`](../install/).
- Not the published paper — see the [`unitares-paper-v6`](https://github.com/cirwel/unitares-paper-v6) repo (DOI [10.5281/zenodo.19647159](https://doi.org/10.5281/zenodo.19647159)).
