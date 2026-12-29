# 30-Day Product Validation Sprint Protocol (v0)

**Status:** Pre-declared operational validation protocol (`agent-advisory`, 2026-12-28)  
**Context:** Follows the December 2026 T3 Code decision-retrieval studies ([decision-retrieval.md](../../public-site/decision-retrieval.md)) and the `#2168` natural-capture reconstruction ([capture-stage-2168-v0.md](capture-stage-2168-v0.md)).

---

## 1. Product Question & Architectural Freeze

Controlled retrieval experiments established a conditional result ([decision-retrieval.md](../../public-site/decision-retrieval.md)): in the shared-source retrieval test, `T3 conversation search` supported `4/5` answers vs `5/5` for `UNITARES search` at comparable median read times (`20.3 s` vs `20.7 s`, excluding record writing and upkeep). In the 24-agent multi-project follow-up, `T3 alone` and `T3 + optional UNITARES` tied (`5/6` vs `5/6`) where T3 already held enough evidence, while `T3 + optional UNITARES` scored `5/6` vs `0/6` on questions whose evidence was split across earlier sessions or clients. Meanwhile, incident `#2168` showed that UNITARES preserved a class-level remedy from nine days earlier while missing every incident-specific Git/CI fact during natural work.

The remaining product question is whether **unseeded natural capture + cross-session retrieval** delivers net incremental workflow value over `T3 + Git + PRs` once record-maintenance cost and false-authority risks are included.

### Frozen posture during the 30-day sprint

- **Execution & routine handoffs:** T3 Code.
- **Fallback dispatch:** Discord dispatch retained as fallback without new feature work (operator selection `2026-12-27T04:14:05.416221+00:00`).
- **Independent critique:** `consult` across non-author model families.
- **Proprioceptive state estimation:** EISV confined to its research/observational track (`observe` default posture).
- **Deferred until Day-30 read:** New orchestration planes, new telemetry instruments, and new work-tracking surfaces.

---

## 2. Week 1 — Record Trustworthiness Gate (Pre-Baseline Prerequisites)

Before collecting the natural-capture baseline, the record must not present stale, contested, incomplete, or post-verification-mutated claims as clean current truth.

| Requirement | Fact-checked defect (`363002871`) | Week-1 behavioral invariant (this branch) |
|---|---|---|
| **Stale corrections & chained replacements** | `kg_get_superseded_by` walked 1 hop sorted `ASC` (oldest first) with no target-status check; `kg_get_corrected_by` retained corrections closed as `obsolete`/`duplicate`/`not_reproducible`, lost corrections that were later superseded, and gave no signal when parent claim text was edited after a correction. | `kg_resolve_supersession` walks active `knowledge.discovery_edges` transitively via a single-column `reach(node_id)` CTE (`O(V_sub + E_sub)` SQL scan) plus reverse-Kahn sink peeling in Python (`O(V_sub + E_sub)` cycle detection) to active terminal leaves sorted newest-first, surfacing `no_active_successor` on dead-end chains, preserving `contested_replacements` alongside active ones, and soft-retiring edges (`inactive_on_reopen`) rather than deleting provenance on reopen. `kg_resolve_corrections` filters invalid closures, follows supersession of a correction sorted by the active replacement's timestamp (without collapsing nested `correction` replies that may retract), and compares `target_claim_sha256` against primary claim text (`correction_target_state="modified_since_correction"`). |
| **Conflicting replacements & incomplete evidence** | Lean search digests truncated `superseded_by` and `corrected_by` to `[0]` (`more_results` dropped `superseded_by` completely), `_annotate_supersession` endorsed `newer[0]` as `"Current version"`, and lookup timeouts/DB errors returned `{}` silently. | Lean digests keep scalar `superseded_by`/`corrected_by` for caller compatibility while surfacing `replacement_state` (`single`, `multiple`, `contested`, `no_active_successor`, `unlinked`, `incomplete`), `active_replacements`, `active_corrections`, and `contested_*`. Timeouts, errors, and depth/cycle caps set `annotations_incomplete: true` at row and `state_summary` levels. `closure_standard: "undeclared"` is emitted consistently across `lean`, `compact`, `full`, `export`, and aged `archived`/`cold` resolved rows. |
| **Verified outcomes bound to tested revision** | `fix_verified` closures kept `closure_evidence` attached after in-place `summary`/`details` edits; `github_observer` merge outcomes omitted the pre-merge CI-tested `head_sha`, and `outcome_corroboration` ignored `head_sha` / `merge_commit_sha` under the `commit` field family. | Mutating the claim text (`summary`/`details`, ignoring only server-formatted ISO-timestamped `Resolution notes` appends) of a `fix_verified` row without re-verifying preserves the original claim's `verified_claim_sha256` and surfaces `verification_stale: true`. `github_observer` attaches `head_sha` only when pre-merge checks on the merged tip succeeded without unrecovered check failures (distinct from `head_sha_at_observation` and `merge_commit_sha`) without guessing when unobserved or commit-truncated, and `outcome_corroboration` corroborates those SHA keys. |
| **Doc-to-implementation parity** | Active docs, skill references, and `tool_descriptions.json` still claimed `discovery_edges`, `supersede`, `superseded_by`, or FTS needed Apache AGE or defaulted to `OR`. | Reconciled across `docs/`, `skills/knowledge-graph/`, `src/tool_descriptions.json`, generated `TOOL_REFERENCE.md`, and `check_doc_health.py` deny patterns. |

**Trial measurement discipline (no cross-session repo freeze):** During Week-2 and Weeks-3–4 trials, evaluation runs do not manually seed KG records, tune trial prompts mid-cohort, or run ad-hoc KG cleanup for the experiment. Being `agent-advisory`, this protocol imposes **no** cross-session freeze on `AGENTS.md`, `CLAUDE.md`, `GEMINI.md`, hooks, or normal repository bug fixes; any concurrent rule, hook, or KG retrieval change that lands during the 30-day window is recorded by commit SHA as an experimental covariate in the sprint log.

---

## 3. Week 2 — Unseeded Natural-Capture Baseline

### 3.1 Dual measurement: natural capture + split-evidence prevalence

Per cross-family `consult` review (`claude:host-adapter`, `codex:host-adapter`), 10 prospective handoffs are a feasibility and failure-mode baseline, not a tight prevalence estimate (`5/10` has a ~25%–75% 95% CI). Week 2 therefore pairs two measurements:

1. **Prospective natural-capture pilot (`N >= 10` consecutive real engineering handoffs):**
   - Enroll every consecutive eligible cross-session engineering handoff from a pre-declared start timestamp — no synthetic histories, no manual pre-seeding, no mid-experiment KG cleanup, and no extra prompting to write notes.
   - Continue consecutive enrollment past 10 if needed until at least `4` non-`cirwel/unitares` repository handoffs are included; report the unbroken consecutive cohort and the non-`cirwel/unitares` stratum separately so co-development familiarity cannot mask external-repo rates.
2. **Retrospective split-evidence prevalence audit (`N >= 50` consecutive prior handoffs):**
   - Classify the preceding 50 real handoffs from existing Git/PR/T3 logs on one binary question: *did acting safely require a decision, constraint, or correction absent from the receiving T3 thread and current PR diff?*

### 3.2 Blinded capture scoring rubric

For each of the 10 prospective handoffs:

1. **Reference fact inventory first (blinded to UNITARES):** Before querying UNITARES for scoring, build the timestamped inventory of decision-relevant facts (prior decisions, active corrections, rejected approaches, reviewer conditions, tested revisions) from Git, PRs, CI logs, and originating T3 threads.
2. **Four-way capture classification (scored on cold-successor retrievability, never raw `audit.events` row counts):**
   - **Hook/observer-emitted & retrievable:** Captured by hooks or observers without explicit agent tool calls *and* reached by a cold successor's standard retrieval calls. (Telemetry stored only in `audit.events` that a successor never reaches is scored **unreached substrate telemetry**, not captured handoff context.)
   - **Explicit agent-authored & retrievable:** Recorded via explicit agent tool calls (`store_finding`, `update_finding`, `leave_note`, or `request_review`, acknowledging that agent tool calls reflect operator-configured instructions/skills rather than unprompted "voluntary" intent) and reached on standard retrieval.
   - **Captured but unreached / stale:** Present in UNITARES, but missed by standard queries or accompanied by a stale/conflicting pointer.
   - **Missed completely:** Absent from UNITARES (e.g., orphan branch pushes or `ci-finding` issues lacking a PR subject `agent_uuid`).
3. **Maintenance cost ledger:** Record wall-clock agent seconds, tool calls, and **operator minutes** spent writing, superseding, correcting, or cleaning records across all 10 handoffs (amortized across *all* handoffs, including those with zero retrieval benefit).

---

## 4. Weeks 3–4 — Matched Cross-Vendor Incremental Value Trials

### 4.1 Snapshot isolation & three-arm comparator

Live execution cannot run twice on the same mutable branch/PR without arm A contaminating Git/PR state for arm B. Each trial checkpoint is frozen at the exact handoff boundary:

- **Frozen artifacts:** Worktree commit/diff state (including naturally dirty state if applicable), offline snapshot of PR description/comments/check runs up to `t_handoff`, and the T3 conversation export up to `t_handoff` (auditing whether earlier turns in that T3 thread already pasted UNITARES records).
- **Point-in-time UNITARES snapshot:** Because `created_before` alone cannot reconstruct later in-place edits, supersession edges, or closure-state mutations, capture an **immutable point-in-time database/bundle snapshot** of UNITARES at `t_handoff` and serve the treatment arm exclusively from that frozen snapshot.
- **Arms compared (matched model, reasoning effort, tool/time budget, and prompt per checkpoint across Claude, Codex, and Gemini, `>= 2` replicates per arm aggregated by checkpoint median before sign/paired comparisons):**
  1. **Control (`T3 + Git + PRs`):** Standard repo checkout, frozen PR/CI record, and T3 conversation search (MCP governance tools unloaded).
  2. **Lightweight baseline (`T3 + Git + PRs + flat handoff note`):** Control plus a plain repo/PR handoff note (`what user chose / what remains open / where to verify`), charging flat-note authoring and maintenance time to Arm 2's total-time column under the same amortization rule as UNITARES.
  3. **Treatment (`T3 + Git + PRs + UNITARES`):** Control plus read access to the frozen point-in-time UNITARES snapshot.

### 4.2 Blinded grading & primary endpoints

Redact UNITARES discovery IDs and MCP tool-call traces from final candidate action plans/patches before independent cross-family grading against the pre-built reference inventory:

- **Critical stale/missing-info errors:** Decisions or patches resting on superseded, corrected, or unverified claims — tracking **treatment-induced stale-record errors** separately.
- **Repeated investigations:** Re-deriving an already-settled diagnosis or root cause documented prior to `t_handoff`.
- **Missed reviewer objections:** Failing to satisfy or address a standing review condition from an earlier session.
- **First-pass acceptance / rework proxy:** Whether the proposed patch/action plan satisfies pre-declared acceptance checks without violating prior constraints (prospective post-handoff rework tracked separately on live runs).
- **Total active time (including amortized upkeep):** Receiver execution time plus the amortized per-handoff capture/maintenance time measured in Week 2, reporting human operator minutes separately from agent wall-clock.

---

## 5. Day-30 Evaluation Framework & Reference Bands (`agent-advisory`)

> **Authority boundary (`AGENTS.md`):** Product-direction verdicts and any binding decision or enforcement thresholds belong to the **operator**. The numerical bands below carry **zero** automatic enforcement, gating, or capability-removal authority; they are pre-registered analysis reference bands (`agent-advisory`) so the Day-30 readout summarizes evidence against fixed expectations rather than post-hoc narratives, after which the operator chooses the direction.

Target sample size before compiling the Week 3–4 comparative readout: **`>= 12` distinct real handoff checkpoints** (and up to 24 if natural volume allows), aiming for **`>= 5` outside `cirwel/unitares`** and **`>= 6` cross-vendor transitions**. Candidate interpretation bands for the operator's Day-30 review:

- **Option 1 — Invest in seamless cross-agent continuity** (candidate evidence band):
  1. Retrospective split-evidence prevalence across real handoffs is around `>= 20%`.
  2. On checkpoint-aggregated paired comparisons (averaging across replicates and matched vendor pairs per checkpoint), `T3 + Git + PRs + UNITARES` reduces critical stale/missing-info errors or repeated investigations on `>= 8/12` checkpoints (or `>= 2/3` of enrolled checkpoints when `N > 12`) and is worse than Control on `<= 1`, with positive net reduction in the non-`cirwel/unitares` stratum.
  3. `UNITARES` outperforms the flat-note baseline (including its authoring cost) on `>= 6/12` checkpoints and is worse on `<= 2`.
  4. Median paired active time including amortized upkeep increases by `<= 10%` (or decreases), with `0` unflagged false-authority incidents caused by stale UNITARES annotations.
- **Option 2 — Specialize in accountable review and evidence** (candidate evidence band when general non-review continuity does not separate from `T3 + flat notes`):
  1. At least `6` pre-classified review/evidence checkpoints were enrolled, and within that stratum `UNITARES` reduces missed standing reviewer objections or revision-attribution errors on `>= 2/3` of review checkpoints (worse on `<= 1`) with `0` unflagged false-authority incidents. (If `< 6` review checkpoints occurred naturally, report review concentration as an underpowered exploratory signal rather than confirmatory evidence.)
- **Option 3 — Simplify aggressively** (candidate evidence band when neither Option 1 nor Option 2 shows net gain once amortized maintenance cost is included; specific simplifications require explicit operator selection).
- **Enrollment discipline:** If fewer than `12` eligible real checkpoints occur by Day 30, recommend at most **one 14-day capture-only extension** solely to reach `12` checkpoints rather than re-picking reference bands mid-readout.
