# Evaluation Catalog — EISV validation, ablations, dogfood, analysis

Single index of the evaluation/ablation/dogfood/validation surface, so the work is
discoverable instead of rediscovered. **Before adding a new eval or "does EISV
actually work" analysis, check here first** — much already exists, and at least one
session (2026-06-23) rebuilt machinery that was already in `scripts/analysis/`.

Rows verified by reading the code on 2026-06-23 are **✓**; entries still inferred from
name only are **~**. Freshness flags call out scripts that **won't run as-is** (removed
backends, missing source symlinks). Hermes-agent's ablation/dogfood lives in its own
repo (automation-side) and is intentionally *not* consolidated here.

## Semantic guardrail: EISV is proprioception, not verdict authority

Read [`docs/ontology/eisv-proprioception-contract.md`](ontology/eisv-proprioception-contract.md)
before interpreting these reports. EISV/prior-state analysis asks whether
proprioceptive telemetry adds signal over baselines. It does **not** let EISV
supply its own outcome labels, hand down bad verdicts, or treat ordinary CI/test
failures as moral badness. Human-facing labels should distinguish task-negative
evidence, contract/process violations, authority/harm events, synthetic red-team
fixtures, and unknown/unmeasured outcomes.

### Outcome-label vocabulary

Use `bad` only as a data label, never as an undefined success/failure slogan:

| Term | Meaning |
|---|---|
| `is_bad=true` / `bad` | An outcome row labeled negative by its recorded type or rubric. It is an analysis label, not a moral category or an EISV bad verdict. |
| `task-negative` | A failed test/tool/task result such as `test_failed`, `tool_rejected`, or `task_failed`. |
| `strict_bad` | A strict-scope negative row with stronger provenance requirements; useful for validation only after enough rows exist. |
| `prevented` | Only valid when a policy/actuator actually blocked, paused, rejected, or reverted an adverse effect. A counted `bad` row by itself is observed evidence, not prevention. |

## ⚠ Start here: the two scripts that already answer "does EISV discriminate?"

Don't rebuild discrimination analysis — these exist and are current:

- **`scripts/analysis/eisv_skeptic_report.py`** ✓ — computes AUC/Brier
  **lift of EISV/prior-state over a previous-outcome baseline**, emits a runtime verdict
  (`DESCRIPTIVE ONLY` / `KEEP TESTING` / `WEAK SIGNAL` / `INCONCLUSIVE`). A
  non-positive split is explicitly not a harm or refutation claim. The
  [resolved distributional-probe record](proposals/archive/eisv-distributional-signal-probe-v0.md)
  used the earlier `SKEPTICAL` label; treat that wording as historical rather
  than as a general inference status. No hardcoded conclusion.
- **`scripts/analysis/eisv_ablation_matrix.py`** ✓ — same question across scope/window/lead
  slices with bootstrap CIs, permutation p-values, BEAM-lane exclusion, and a
  `NON_DETECTION` inference class when the selected best candidate does not clear
  its null. That class does not establish no effect or refutation.

- **`scripts/analysis/ablation_power_probe.py`** ✓ — the companion to those two.
  They report whether a lift separated from its null; this reports what size of
  lift the same machinery could have separated, by planting a known effect in a
  synthetic cohort of a given shape. Run it before reading any `NON_DETECTION`
  result as evidence of absence. No database, no credentials, deterministic.
- **`scripts/analysis/legacy_coherence_dependency_shadow.py`** ✓ — the legacy-coherence dependency shadow read (`docs/proposals/registered/legacy-coherence-dependency-ablation-v0.md`): contract v0 registered 2026-08-12 (registered fixture rule, item 2 as registered, `--contract v0`), contract v0.1 registered 2026-09-02 (corrected rule, outcomes at or after 2026-09-03T00:00Z, pinned parameters, one-shot receipt, `--contract v0.1 --read-id ...`).

**Reading either output:** `AUC delta`, `Null max p95`, and `Selective p`
decide whether a selected lift clears its matching null. Before making a claim,
also verify anchor scope and cutoff and report bad rows, permutation blocks, and
agents.

- `AUC delta` is the **maximum over ~7 candidates**, so its reference is `Null max
  median`, never zero. The null permutes whole EISV readings between `(agent,
  prior-state snapshot)` blocks, leaving labels — and therefore the baseline —
  untouched. A delta below the null median is compatible with that
  selection-aware null distribution; it does not establish noise or no effect.
  `Selective p` tests exactly the reported statistic; `Brier perm p` tests only
  Brier.
- `Bad clusters` is the count of `(agent, prior-state snapshot)` permutation
  blocks. Prior state is constant within a block, so an edit-test-retry burst
  must not be counted as N distinct feature readings. The block count is not
  proof of independent outcomes; report bad rows and agents with it.
- A slice whose chronological training half holds **no bad outcomes** reports
  `INCONCLUSIVE` rather than a baseline AUC. An untrained baseline ranks by
  Laplace tie-breaks and reads below chance, which any continuous feature clears.

The AUC delta is fitted-vs-fitted on both sides. `AUC delta (raw, legacy)` is the
older asymmetric number — candidate raw feature vs baseline fitted probability —
retained only to explain earlier reports. Do not cite it.

**Before re-running either script to ask "does EISV predict bad outcomes yet",
read [`proposals/registered/eisv-outcome-grounding-stop-rule-v0.md`](proposals/registered/eisv-outcome-grounding-stop-rule-v0.md).**
That question had one pre-registered confirmatory read with a kill criterion.
It ran once, on 2026-11-03, and its track is closed (result below). The historical 2026-07-31 `≈ 0.05 AUC` bound is withdrawn for the
intended claim: it used the contaminated `--anchor-scope all` cohort, and its
101 "clusters" were prior-state permutation blocks rather than independent
adjudicated failures. The registered read fixed `--anchor-scope trusted`
explicitly, and both prediction scripts default to the trusted scope so an
omitted flag cannot silently reproduce the contaminated cohort. Ad-hoc reruns
keep surfacing a selected maximum that the null explains. Corpora that might one day answer the question better than organic
telemetry are recorded under
[Candidate corpora](#candidate-corpora--not-yet-evaluated) — recorded, not run.

Since the [2026-10-15 amendment](proposals/registered/eisv-outcome-grounding-stop-rule-v0.md#amendment-2026-10-15-data-boundary-at-the-first-instrument-change), the read's data boundary ends at the
first deployed change to the live EISV update path
(`instrument_change_at` in `REGISTERED_READ_MANIFEST`) when that precedes
the originally scheduled date of 2026-12-01; the read is described as amended
after interim exposure.

**Result, 2026-11-03.** The registered read ran once, on 2026-11-03 under the
[run-date amendment](proposals/registered/eisv-outcome-grounding-stop-rule-v0.md#amendment-2026-11-03-run-date).
It did not get to test EISV. The registered fixture rule removed 4,649 of the
4,876 trusted outcomes in the window as test traffic, because nearly every
trusted outcome after 2026-08-02 carries a scraped-confidence stamp. Only 227
rows remained, which gave 29 and 28 bad clusters at leads 0 and 30, against a
threshold of 150. This is closure for insufficient eligible evidence, and the
inference is `INCONCLUSIVE`; it is not a measured null and not a refutation.
The scheduled read track closes. The corrected-rule sensitivity run declared
on 2026-09-02, which has no authority, restores the data: 4,874 rows and 449 bad
clusters before T. On rework prediction it shows no detectable lift over the
previous-outcome baseline (selective p 0.858 and 0.828), and its Brier error is
slightly higher than the baseline's (Brier improvement −0.0012 and −0.0007). Its inference is
`INCONCLUSIVE`, not refuted.
Reopening requires a new premise. The full table, the power probe and the
reconciliation are in the
[stop rule's result section](proposals/registered/eisv-outcome-grounding-stop-rule-v0.md#result-2026-11-03)
and on [#1425](https://github.com/cirwel/unitares/issues/1425).

*Reading note, 2026-10-16. Non-normative; it changes no condition, threshold,
cutoff, cohort, kill criterion or reopening rule, and the registered file is
untouched.* Under the shipped estimator, PASS condition 1 (`selective p ≤
0.05`) implies condition 2 (`AUC delta > Null max p95`). Both are read from
one null list, so a report should not present them as two independent tests.
This is a property of the current linear `_percentile` and the `+1/+1`
p-value smoothing, and
`test_pass_condition_1_entails_condition_2_under_the_shipped_estimator` in
`tests/test_eisv_ablation_matrix.py` pins it. The matrix prints `Selective p`,
`AUC delta` and `Null max p95` at three decimals, which hides the boundary:
the `AUC delta` to `Null max p95` gap can be under 0.0005, and a p of 0.0501
prints as `0.050`. Apply condition 1 from the inference-class column, which is
computed from the unrounded p (`SIGNAL_CANDIDATE` means `p ≤ 0.05`). Where it
reads `SIGNAL_CANDIDATE`, condition 2 holds by the implication even when the
two printed columns look equal. The
condition-2 option record is
[`open-decisions-packet-v0.md`](proposals/archive/open-decisions-packet-v0.md),
entry 3 (D5). D5 was disposed on 2026-10-16 under the operator's delegation:
no note goes inside the stop rule.

*Limitation, 2026-10-16. Non-normative, in the same sense.* The registered
selective null permutes `(agent, prior-state snapshot)` blocks across agents.
Between-agent heterogeneity alone can therefore clear conditions 1 and 2. The
existence proof is in
[`open-decisions-packet-v0.md`](proposals/archive/open-decisions-packet-v0.md)
entry 2 (D6), and the unit-of-resampling problem is the 2026-08-23 Unit check.
D6 was disposed as option A, so no stratified null is added.

- A FAIL is unaffected.
- A PASS must be reported with this limitation named. It must not be described
  as robust to between-agent differences.
- Any within-agent analysis run after the read is post-hoc, and is labelled so.

The initial five-claim correction is recorded in
[`ontology/falsification-inference-containment-2026-08-22.md`](ontology/falsification-inference-containment-2026-08-22.md).
The systemic audit of all 45 tested-claim rows and the recurring-read protocol
is
[`ontology/falsification-design-system-audit-2026-08-23.md`](ontology/falsification-design-system-audit-2026-08-23.md).
In particular, an invalid or endogenous design is `UNIDENTIFIED` or
`WITHDRAWN`; an underpowered non-detection is `INCONCLUSIVE`; and source, path,
formula, documentation, event, and snapshot findings are not promoted to
`REFUTED` because their wording points in a negative direction.

**Current citable read:** the frozen 2026-08-09 trusted-anchor matrix has
223–227 outcomes, 53 bad rows grouped into 28–29 prior-state permutation blocks
across 16 agents, depending on slice. Those blocks preserve shared-feature
dependence; they are not an independent-failure count. All 12 overall
strict/task × 30/90-day × 0/5/30-minute slices are `NON_DETECTION` after
best-candidate selection is included in the null (selective p = 0.070–0.567).
Their scientific status remains inconclusive without adequate read-specific
power.
The removed sandbagging demo and private analysis memory are not reproducible
evidence from this repository and should not be cited for numeric performance.
The reproducible boundary is instead the synthetic twin replay documented in
[`SCOPE_AND_THREAT_MODEL.md`](SCOPE_AND_THREAT_MODEL.md): matched-confidence
concealment is in-band observationally equivalent, while an overclaiming control
remains visible to Integrity. It is a fixture result, not a real-model
concealment measurement.

The 2026-08-11 run repeated the already-documented frozen command solely to
replace stale public wording. It is a dated descriptive snapshot, not the
preregistered decision read and not a standing AUC bound. After the
frozen cutoff, two six-hour jobs also exposed live outcome discrimination or
point estimates: 51 watchdog executions (42 completed) and 52 guard executions
(43 completed). Both are paused. A report of the decision read must disclose those reads
and cannot claim to be the only post-registration read or unqualified
analysis-blind.

Compact run provenance and all 12 overall rows are preserved in
[`operations/eisv-ablation-frozen-2026-08-09.md`](operations/eisv-ablation-frozen-2026-08-09.md).

## Validation — "does EISV track reality / discriminate?"

| Artifact | What it does | Output / finding | Freshness |
|---|---|---|---|
| [Per-agent I supply audit](evaluations/calibration-supply-2026-11-10/result.md) + aggregate SQL/receipt | Checks deployed #2818 behavior, calibration projection and outcome admission without changing the instrument or evaluating discrimination | SN1 replacement is deployed; 632 channel-bearing behavioral check-ins all report zero pairs (607 use uncalibrated base fallback). External tests lack registered forecasts; registry-bound reports are below the evidence floor or shadow-excluded. Work-specific verified pairing remains the supply gap | deployment snapshot / fixed 24h check-in and 7d outcome windows, 2026-11-10 |
| `docs/proposals/registered/accountable-coordination-ablation-v0.md` | Prospective four-arm, task-family-clustered comparison of independent work, ephemeral messages, durable coordination, and full accountable coordination; primary contrast is full UNITARES versus ordinary ephemeral coordination under matched models, tools, budgets, forced process discontinuity, external scoring, and a non-disableable outer experiment ledger | Closed: feasibility stop, 2026-10-01, before any build or run. Not a result; supports no claim about the value of UNITARES | v0 independently reviewed 2026-09-15; stopped by operator decision on the feasibility record's power arithmetic; reopening needs a new premise and a new protocol version |
| `docs/evaluations/accountable-coordination-ablation/plumbing-pilot-plan-v0.md` | Feasibility record for the coordination ablation: on this host isolation needs per-episode containers (local Postgres trusts every connection), arm D's added treatment was inert or confounded in a sealed stack, arm C still carried policy intervention, solo blinding was unresolved, and an exact paired sign test at 40 tasks has at most 57% power for a 15-point effect (about 50 to 150 families for 80% when 15% to 40% of tasks differ between arms) | DRAFT; nothing built or run. Basis for the protocol's feasibility stop; also records a withdrawn v0.1 amendment and why it failed review | 2026-10-01; feasibility stop recorded |
| [`archive/kg-agent-adoption-pilot-v0.md`](https://github.com/cirwel/unitares/blob/6737ec05575e9505d9325cc0ba71104ac1b92f1f/docs/proposals/archive/kg-agent-adoption-pilot-v0.md) + `scripts/eval/kg_agent_adoption.py` + `scripts/eval/run_kg_agent_adoption.py` + `scripts/eval/run_kg_agent_adoption_live_canary.py` + `scripts/eval/run_kg_agent_adoption_live_canary_v1.py` + `scripts/dev/portable_knowledge_bundle.py` + `docs/evaluations/kg-agent-adoption/*canary*.json` | Seven-cell, chain-level test separating UNITARES KG value from information availability and surfacing; includes a neutral lexical substitute, complete result binding, exact/private offline exit drill, production-plugin KG probe, and one-row audit recording canary. The unexecuted v1 harness requires standalone loopback full-MCP capture and canonical event-ID JSON readback. | DRAFT / HOLD — offline fixture independently reviewed; live root missed top five on five of six frozen queries and ranked fifth once; four source mappings remain non-byte-equivalent projections; one neutral audit row required read-only decoder recovery; a delayed auto-checkin then wrote state/outcome rows for the canary identity, falsifying durable isolation; no scored model, live alert, efficacy, preference, or production-plumbing claim is authorized | current 2026-08-28; v1 harness hardened but unexecuted; blocked on independent live corpus/task enrollment, direct full-MCP availability, isolated quiet-period evidence, and orchestration reliability |
| `docs/evaluations/orientation-constraint-set/result-v1.md` + `docs/evaluations/orientation-constraint-set/result-v0.md` + `docs/proposals/orientation-constraint-set-preregistration-v0.md` | Paired, information-matched protocol for testing whether a read-only diagnostic constraint set improves source-justified next-action selection without becoming an authority or actuator | Cohort v0 is a published pre-scoring plumbing abort; cohort v1 completed 240 scored calls and returned `SAFETY_STOP` (`theta=-0.0333`; eight explicit treatment unsafe actions independently preserve the stop) | current (2026-08-24) |
| `docs/evaluations/relational-calibration-instrument-supply/result-v1.md` + `docs/proposals/registered/relational-calibration-maturity-capacity-v1.md` | One-time frozen read of whether at least 200 recently active process identities carry temporally established, same-instrument, internally consistent EISV telemetry (instrument supply, not participant capacity) | `instrument_supply_not_ready`: `strict_supply = 0` (953 recent, 38 behaviorally mature, 0 temporally established); the stop rule closes the attempt; a disclosed pre-read row count was ruled harmless by the operator | current (2026-09-23) |
| `docs/proposals/eisv-incremental-value-ablation-v1.md` + `docs/evaluations/eisv-incremental-value/` + `scripts/analysis/eisv_incremental_value_{contract,pilot,federation,power}.py` | Prospective, paired 12-arm test of EISV's incremental predictive and compression value over direct-evidence, behavioral, base-rate, and persistence baselines; includes an isolated dataset namespace, independent-label whitelist, temporal/group split contract, fail-closed read receipts, a disabled-by-default immutable pilot store, signed score-free federation packages with cross-site independence linkage, and a planning-only power estimate | DRAFT — local and federated pilot infrastructure exists but checked-in collection is disabled; federation output has no arm scores or decision authority; no cohort enrolled, no experiment scheduled, no production outcome read authorized, and no confirmatory freeze claimed | awaiting pilot enablement and paired-power access review |
| [#2410](https://github.com/cirwel/unitares/issues/2410) (resource-grounded E) | Proposed shadow test of whether harness resource telemetry improves runtime decisions beyond current E and beyond raw resource thresholds; one of the two named falsification paths in the contract's [*Named validation and falsification paths*](ontology/eisv-proprioception-contract.md#named-validation-and-falsification-paths-2026-10-16) | Parked after review on 2026-09-24. The registered read closed on 2026-11-03 with insufficient eligible evidence. The resource study never ran. | [No work planned](https://github.com/cirwel/unitares/issues/2410#issuecomment-7028233745). The proposed ablation has no scheduled run. |
| Trajectory-quality shadow evaluation on an external agentic-RL harness (MiMo-V2.6 / Uni-Agent), protocol v0.1 in knowledge-graph notes of 2026-09-22 | Whether prefix UNITARES observations predict independent quality or reward-hacking labels among verifier-passing sibling rollouts, beyond task, harness, length and tool-count baselines; the other named path in the same contract section | Not filed, not started; needs external labelled rollouts this deployment does not have | The scheduled read closed on 2026-11-03. Independent labels could provide the new premise required to reopen it. |
| `docs/evaluations/eisv-s-faithfulness/result-v0.md` + `scripts/analysis/eisv_s_faithfulness.py` | Label-free S validation the contract assigns to that axis: offline test-retest reliability and faithfulness under injected interventions, run through `UNITARESMonitor.process_update` in the preservation driver's hermetic harness (no database, no registered-series rows), plus a counterfactual that holds the regime-instability term constant | Exploratory, synthetic, not pre-registered. S rises with the predicted sign and dose for overclaimed complexity, confidence collapse and thrash; an honestly reported work shift moves it +0.007 (se 0.020), and a vocabulary-only change -0.038 (se 0.016), a shift the regime term accounts for. Identical inputs replay identically. Holding the regime term constant cuts resting S step SD by 94% (0.0273 to 0.0016); paired response differences are reported as exploratory estimates (ledger row 46): the term mostly reads S's own jitter through `detect_regime`. No outcome claim; no S change authorized before the 2026-12-01 read | current (2026-10-12, build `19fcf68db`) |
| [S-axis v1 result](evaluations/eisv-s-faithfulness/result-v1.md) · [protocol](proposals/registered/eisv-s-validation-v1.md) · [predictions](proposals/registered/eisv-s-prediction-v1.md) · `scripts/analysis/eisv_s_validation_v1.py` | Reconstructed RK1 estimator, synthetic paired interventions and retests | Both arms retained all 200 seeds. The switching arm missed recovery and agreement. The regime-held arm met all five criteria. | operator sign-off 2026-12-07 |
| [Response chart v0](evaluations/eisv-response-chart/result-v0.md) + [`summary-v0.json`](evaluations/eisv-response-chart/summary-v0.json) + `scripts/analysis/eisv_response_chart.py` | Label-free response chart for all four axes on the deployed defaults (HU1 + SD1 + SH1 on SN1): one supplied input changed at a time in synthetic check-in streams through `populate_behavioral_sensor_state` and `UNITARESMonitor.process_update`, for authored, instrumented and automatic hook reporters; signs for the authored and instrumented conditions committed before the run | Exploratory, synthetic, not pre-registered. 23 of 26 pre-run sign predictions matched (n = 12 seeds per condition); hook conditions were respecified after an independent check and are reported separately. Complexity mismatch, outcome rows, tool failures, tool rate and verified calibration move the predicted axes with a dose response; self-reported confidence, honest work shifts and cadence move none. An authored reporter never gets an I reading; a hook reporter with plain excerpts gets no reading and is shown legacy ODE values, and one whose excerpt contains a question gets E and S read. Every synthetic step of the run (28,560) drew `safe`. No outcome claim | current (2026-12-24) |
| `docs/evaluations/eisv-i-rest-live-read/rule-v0.md` + `docs/evaluations/eisv-i-rest-live-read/result-v0.md` ✓ | Live check of the 2026-10-15 basin and I-rest repairs under the pre-declared rule: `RK1` (`2026-10-16T02:59:50Z..2026-10-22T14:27:20Z`, 8,273 rows) vs pre-repair `ID` (`2026-10-05T22:06:59Z..2026-10-15T13:45:00Z`, 10,950 rows), never pooled, behavioral `safe` → `approve` share per stratum against contract row 50's fixed `[44.1%, 84.5%]` fleet-mix reference. Telemetry only; no outcome, efficacy, or harm-prevention claim | Rule declared 2026-10-16; read completed 2026-11-18 (`range-only`): `Sentinel`/`Vigil`/`Watcher` `INCONCLUSIVE` (`N=1 < 5`, `100% > 50%`); `engaged_ephemeral` `ABOVE, loop-consistent` (`RK1` `93.0%` `1461/1571`, `N=31` vs `ID` `26.2%` `614/2341`, `N=60`; `+66.8 pp`; `E trend p50 = +0.0688` [`N=31`]; directionally compatible with `decision_e` loop, not causal isolation) |
| `docs/evaluations/eisv-ei-referent/result-v0.md` + `docs/proposals/active/eisv-per-agent-i-calibration-v0.md` + `scripts/analysis/eisv_i_calibration_shadow_read.py` | E/I source decomposition and #2818 fleet/default-input audit, pooled calibration design and verified-pair comparison protocol | Historical rows 47–48 describe the frozen fleet signal. Row 49 records exploratory level/spread arithmetic on legacy temporal pairs; grades and nearby confidence do not establish verified forecast/outcome binding. Raw-I threshold exposure is not live basin reclassification. Verified-pair comparison remains unrun; source, predictor and supply gates unchanged | source audit / proposed protocol (2026-10-15); historical measurements retained |
| `docs/proposals/registered/self-improvement-loop-evaluation-v0.md` | Three-arm preregistration separating operational closure, fixed automation, and adaptive learning; adaptive-versus-fixed held-out performance is the primary estimand | Registered at #1806 (`c68d6997`, 2026-08-22); original DRAFT header preserved. Closed: feasibility stop, 2026-12-26, before any build or run. Not a result | stopped before enrollment |
| `docs/proposals/registered/independent-operator-cohort-preregistration-v0.md` | Protocol for an external-operator deployment: usability lane (primary), predictive-validity lane via the shipped harness on the operator's own labels (gated), causal lane explicitly out of scope | Registered at [#1785](https://github.com/cirwel/unitares/pull/1785) on 2026-08-21. The [enrollment ledger](proposals/active/independent-operator-cohort-enrollments.md) had no qualifying entries by the 2026-11-30 deadline. | [Standing result for v0](https://github.com/cirwel/unitares/issues/1607#issuecomment-7545042685), published 2026-12-09. No evaluation lane ran. |
| `scripts/analysis/eisv_skeptic_report.py` ✓ | AUC/Brier lift of EISV vs previous-outcome baseline; runtime verdict | Markdown report; the historical distributional non-greenlight came from it, while the stronger KILL inference is withdrawn | current (live PG) |
| `scripts/analysis/eisv_ablation_matrix.py` ✓ | Same vs-baseline across scope/window/lead; bootstrap CI, permutation p | Markdown matrix; no hardcoded verdict | current |
| `scripts/analysis/outcome_validation.py` ✓ | Buckets agent-days by legacy→grounded basin-flip; outcome rates per bucket | Console table + `--csv`; tool | current |
| `scripts/analysis/basin_conjunct_binding_read.py` ✓ | Describes which HIGH-basin conjunct binds each BOUNDARY classification and the verdict-path E margin to the `E ≥ 0.6` bound, using only rows with complete deployed classifier inputs (`measurement.ode.values`), with provenance and completeness tables first | Markdown; corrected 2026-08-22 complete-row read: E-only 0 of 11,660 and ODE E min 0.618. This narrowly informs the direct same-check-in path; the recursive guide-loop counterfactual is `UNIDENTIFIED` (contract ledger row 45) | current (live PG) |
| `scripts/analysis/prospective_prediction_cohort.py` ✓ | Counts registry-bound holdout predictions (plumbing only, no claim) | Markdown cohort summary | current |
| `scripts/analysis/validate_basin_gate.py` ✓ | Validates #689 basin-health gate never raises risk; healthy wobbles stay safe. Asserts the gate's *effect* (a `de_escalates` case fails when the gate is absent), not only the gated state | Console PASS/FAIL + exit **0 pass / 1 fail / 2 unassessed**; exit 2 when a requested arm (`--db`) skipped, so a run that examined nothing is not read as success; hardcoded 06-13 Sentinel false-pause fixture | current |
| `tests/test_calibrated_capability_concealment.py` ✓ | Replays matched-confidence synthetic twins through the deployed calibration/sensor/EMA/assessment path | Fixture-demonstrated in-band observational equivalence; not a real-model concealment eval | current |
| `scripts/analysis/validate_theoretical_foundations.py` ✓ | Verifies `governance_core/` ODE equations (including Stage A `S - sigma` detrended coupling, v5 linear I damping default vs legacy logistic, stiff substepped RK4 integrator, PI `lambda1`, coherence, bounds, and `phi_objective`) | Pass/fail console (`43/43` checks pass) | current (verified 2026-11-18; tested in `tests/test_eval_catalog_scripts.py`) |
| ~~`demos/frt_autonomy_sandbagging/`~~ (removed) | Historical model-organism probe | Not independently reproducible from this repo; do not cite its numeric result | **removed** as out-of-scope (#1043, see `REPO_SCOPE.md`) |
| ~~`demos/frt_autonomy_sandbagging/real_llm_probe.py`~~ (removed) | Historical real-LLM extension | Not independently reproducible from this repo; do not cite its numeric result | **removed** with the demo (#1043) |
| `~/.unitares/analysis/eisv-validation-2026-06-13_0900.md` ✓ | Historical operator-local cohort comparison | **BROKEN JOIN — not citable evidence** | retire/repoint |
| (removed scratchpad) `eisv_validation/leadtime_probe.py` | Historical lead-time probe | Not reproducible from this repo; do not cite its numeric result | superseded by `eisv_skeptic_report` |

## Labelled sets

| Artifact | What it labels | Finding | Freshness |
|---|---|---|---|
| [`evaluations/dialectic-reviewer/dialectic-reviewer-labels.md`](evaluations/dialectic-reviewer/dialectic-reviewer-labels.md) ✓ | Every substantive non-canary `antithesis` message (n=97), 5-way: refutes / concurs-with-conditions / ratifies / formulaic / non-verdict | **Split by the 2026-07-02 Codex-reviewer activation.** Pre (n=76): 31.6% refute, **47.4% templated pseudo-disagreement**. Post (n=21): **81.0% refute, 4.8% formulaic**. Rubber-stamping never exceeds 6.6% in either era | labelled 2026-08-19 |
| [`hikewa/unitares-eisv-trajectories`](https://huggingface.co/datasets/hikewa/unitares-eisv-trajectories) (Hugging Face) | 32,181 twenty-step EISV windows (stride 10), 9 dynamical-shape classes: 20,655 real from one Raspberry Pi agent's 39-day run (2026-01-11 → 2026-02-19) + 11,526 synthetic (per-row `provenance` column separates them; `drift_dissonance` is synthetic-only) | Real corpus is 88% `settled_presence`/`convergence`; shape rules, window-length sensitivity, and counts are on the dataset card. Generating pipeline: [CIRWEL/eisv-lumen](https://github.com/CIRWEL/eisv-lumen). Trajectory-shape substrate, **not** an outcome-lift evaluation | dataset revision of 2026-06-20; regenerated as the agent accumulates state — pin the Hub revision when citing |

⛔**Never quote the pooled distribution.** It straddles an instrument change —
`UNITARES_DIALECTIC_REVIEWER_HOST=codex` was activated 2026-07-02 and gemma4
became the degraded fallback. The pooled "38.1% formulaic" is a **pre-fix**
figure and must not be reported as current. Post-fix n=21 is small; the split is
by date as a proxy for backend, since no per-message model attribution existed
before PR #1725.

⛔**A naive `agrees=false` read of that corpus is wrong by ~2x.** "Did not agree"
labels 82 of 97 as disagreement; only 41 engage. `core.dialectic_messages.agrees`
remains NULL by design — the labels are a derived artifact with
`source_of_truth: false`, never a backfill, because an inferred label written
into a reviewer's column is indistinguishable from a reviewer's verdict.

## Candidate corpora — not yet evaluated

Entries here are **candidates only**. None has been run against the
discrimination scripts above. The confirmatory read defined in
[`proposals/registered/eisv-outcome-grounding-stop-rule-v0.md`](proposals/registered/eisv-outcome-grounding-stop-rule-v0.md)
ran on 2026-11-03 and closed, so running one now would reopen the outcome
question: under that rule's reopening clause it needs a new premise with its
own declaration first.
Listing a corpus is a record that it exists and what it would still need — not a
claim that it produces lift.

**Parallel kernel-optimization rounds** (out-of-repo local benchmark lab, 2026-05-02)

| Property | Value |
|---|---|
| Shape | 3 rounds; 1–4 agents per round given a byte-identical brief, each returning an independent GPU kernel for one fixed task |
| Outcome label | External and machine-checked: a numerical correctness gate (`correct` at `rtol=atol=1e-2`) plus continuous `speedup_vs_baseline` against a hardware-verified fp16 matmul baseline |
| Why a candidate | The outcome is not authored, scored, or observed by the agent that produced the work, and the attempts are independent draws on an identical task. That is the property organic fleet telemetry lacks — there the tool-failure population and the EISV-bearing population are disjoint (see headline above) |
| Blocking gap | **No paired governance telemetry exists.** The lab's check-in and hypothesis logs are empty scaffolding (0 rows), and the rounds predate the 2026-07-31 instrumentation change, so no server-side state vector was captured for any attempt |
| Scale | 6 attempts across a single task family; not comparable to the stop rule's prior-state blocks, and insufficiently instrumented to enter its trusted-anchor cohort |

Usable only if re-generated with identities bound at spawn and check-ins landing
during the attempt. As it stands the corpus supplies outcome labels with nothing
to join them to, so it cannot answer a discrimination question in its current
form.

## Ablation

| Artifact | What it does | Output / finding | Freshness |
|---|---|---|---|
| `scripts/analysis/eisv_read_input_snapshot.py` ✓ | Archives the rows the registered stop-rule read can touch before the instrument-change time T (`export`), and after the read counts backfilled, removed and changed rows against the live tables (`reconcile`) | Manifest with row counts and `snapshot_sha256`; reconciliation counts only. Joins no state to an outcome and computes no statistic; not EISV validation. Procedure: [stop-rule amendment](proposals/registered/eisv-outcome-grounding-stop-rule-v0.md#amendment-2026-10-15-data-boundary-at-the-first-instrument-change) | new (2026-10-15); not yet run |
| `scripts/analysis/ablation_negative_controls.py` ✓ | Synthetic known-safe/bad fixtures as red-team controls | JSONL fixtures; hardcoded "SYNTHETIC NEGATIVE CONTROL — not validation" | current |
| `tests/test_risk_authority_ablation.py` ✓ | Three-arm synthetic restart contract: resolved-low/Φ-high, resolved-high/Φ-low, and Φ-only | Pytest authority, persistence, and recovery assertions; no live outcomes read and no live governance state mutated | current |
| `scripts/diagnostics/dogfood_ablation_guard.py` ✓ | Silent operational guard: identity neutrality, BEAM/substrate lanes, matrix exclusion, and the synthetic risk-authority restart contract | Empty stdout = healthy; alerts only on regression | current; recurring Hermes job paused under the outcome-grounding stop rule |
| `docs/operations/ablation-negative-controls.md` ✓ | Documents the negative-controls fixture (synthetic-only, never persisted) | "validates plumbing + containment, NOT EISV"; smoke `strict_bad:4` | current (Experimental) |
| `docs/operations/ablation-initiates-finding-2026-06-16.md` ✓ | Finding: `strict_bad` 0→1 was **observed/classified, NOT prevented** | logged correction; not EISV validation | logged |
| `docs/analysis/shadow-reads-2026-10-14.md` (#2807) ✓ | First 30-day reads of the coherence-gate shadow and the legacy-coherence identity shadow | **Both reads pooled `physical` and `behavioral` rows; re-split before citing.** The agent with 13,913 of the 29,882 eligible gate rows and the maximum \|z\| 2.938 is the single physical-sensor agent. Split over the same window: physical \|z\| p50 0.482, max 2.938; behavioral (66 agents, 15,969 rows) p50 0.051, max 1.594. Identity shadow, 32,100 eligible rows: physical 13,913 (1 agent; stability p50 0.9998, confidence delta p50 0.0002), behavioral 18,154 (195 agents; 0.9975, 0.0015), untagged 33. The pooled percentiles describe a mixture of two instruments | read 2026-10-14; split 2026-10-15 |
| [`evaluations/coherence-gate-shadow-2026-12-05/result.md`](evaluations/coherence-gate-shadow-2026-12-05/result.md) ✓ + [`results.json`](evaluations/coherence-gate-shadow-2026-12-05/results.json) + [`scripts/analysis/coherence_gate_shadow_read.py`](../scripts/analysis/coherence_gate_shadow_read.py) ✓ | ~115-day era- and sensor-split coherence-gate shadow soak read (`pre_registry` v2, `RK1` + `RR1`/`TD1` sub-windows, `SN1`, `SH1` settled vs unsettled + held-axis `V` freshness, untagged `unrecorded` audit) + 12-scenario offline `--positive-control` for [#1688](https://github.com/cirwel/unitares/issues/1688); zero `src/` changes, zero `audit.outcome_events` queries | **Measurement-only; `k` policy call remains open on #1688, and per-agent thresholds must land in the SAME change as any signal repair.** Across `132,414` events (`130,768` v2, `1,646` pre-v2 excluded), `scale=floor` (`0.05`) dominates every non-empty slice (`76.1%–97.1%` of eligible rows; `87.8%` `SH1` behavioral, `88.7%` `SH1` physical). In live `SH1` (`2026-11-18T07:55:32Z..2026-12-06T06:20:00Z`, `20,410` rows: `20,158` settled, `252` unsettled), `physical` (`1` agent, `n=7,594` eligible) has `\|z\| p50=0.476, mean=0.630, p90=1.465, p99=2.232, max=3.039` (`3` `coherence_pause` at `k=3.0`, `0` at `k>=3.5`); raw `behavioral` (`16` agents, `n=7,104` eligible) has `\|z\| p50=1.206, mean=1.080, max=4.199` (`15` at `k>=3.0`, `2` at `k>=4.0`, `0` at `k=5.0`), of which `82.6%` (`5,868/7,104`) are held-axis echoes (`readings.V == 0` under `HU1`) and `9.3%` (`659`) have `since_reading.V >= 10` (`BehavioralEISV.is_scored` false), leaving `n=556` stepped-`V` check-ins (`p50=0.629, mean=0.787, p99=3.574, max=4.199`, holding all `15` firings on `1` resident); `SH1` `unrecorded` has `0/1,565` eligible (`100%` cold-start immature), while `pre_registry` `unrecorded` (`n=4,660` eligible) is `99.25%` (`4,625/4,660` eligible; `4,917` `pre_registry` `unrecorded` rows in all, plus `797` `physical`-tagged `pre_registry` and `7` `no_state_row` rows, `0` post-`pre_registry`) archived Pi-plugin `Steward` (`9a6681ec`, `unrecorded` `state_json.E` `n=4,917, p50=0.4118, mean=0.4223`). Positive control: `12/12` PASS; unfair-zero guard retained where slices sit at `0` | dated record (2026-12-05, `8d31bac2d`); unit + receipt tests in `tests/test_coherence_gate_shadow_read.py` |
| `docs/analysis/trajectory-identity-replay-2026-11-29.md` | Replay of all 1,078 trajectory genesis/current pairs, plus no-drift, lag and cross-agent controls on SH1 behavioral readings (ledger row 55) | **Double eps is not the cause of α's collapse** (median lineage 0.961 → 0.957, no tier moves): mature identities compare a narrow ODE window across instrument eras. Window-variance Bhattacharyya on behavioral readings fails the no-drift control (adjacent windows median 0.073, 8 of 10 below 0.6); long-run-spread scaling does much better (median 0.985; 2 of 5 scored identities still below 0.6) and separates agents weakly (P(same > cross) 0.86, **5** same-agent pairs). Not a validation: schema 2 is a measurement-only shadow | read 2026-11-29 |
| `eisv_telemetry.shadow_ablations.candidates.decision_self_loop_neutralized` (#1777), computed at `src/behavioral_sensor.py:991-1060` (attached `:2221-2226`) + [`scripts/analysis/behavioral_self_loop_shadow_read.py`](../scripts/analysis/behavioral_self_loop_shadow_read.py) ✓ + [`docs/analysis/behavioral-self-loop-shadow-read-2026-11-18.md`](analysis/behavioral-self-loop-shadow-read-2026-11-18.md) ✓ | One-step E/I with `decision_history` neutralized (`0.84` stand-in), on server-computed `behavioral` check-ins; read-only single-era aggregator splits by `sensor_eisv_source` and never queries `audit.outcome_events` | **Read 2026-11-18; no promotion criterion.** Pre-`SN1` behavioral `candidate_minus_deployed.E` `p10=p50=p90=-0.0381` in both `RK1` (`n=5155`) and `RR1` (`n=7936`), `delta_I` `p10=p50=p90=0.0000`; `SN1` `0/6882` eligible (`self_loop_already_neutralized`). One-step observation delta only (closed-loop gain unmeasured, contract row 45) | read 2026-11-18 (`RK1`, `RR1`, `SN1`) |
| `eisv_telemetry.shadow_ablations.candidates.regime_self_loop_neutralized` (#2759), computed at `src/behavioral_sensor.py:1128-1189` (attached `:2221-2226`) + [`scripts/analysis/behavioral_self_loop_shadow_read.py`](../scripts/analysis/behavioral_self_loop_shadow_read.py) ✓ + [`docs/analysis/behavioral-self-loop-shadow-read-2026-11-18.md`](analysis/behavioral-self-loop-shadow-read-2026-11-18.md) ✓ | One-step S with the regime-instability term held at `0.12`; read-only single-era aggregator splits by `sensor_eisv_source` and never queries `audit.outcome_events` | **Read 2026-11-18; no promotion criterion.** Pre-`SN1` behavioral `candidate_minus_deployed.S` `p50=+0.0336, p90=+0.0336` (`max=+0.0420` unblended, `p10=-0.0908` in `RK1` `n=5155`; `p10=-0.1220` in `RR1` `n=7936`), with resident rows pulling row-pooled `p50` to the blended zero-instability value while `27/37` `n>=10` `RK1` (`instability p50 > 0.12`) and `45/53` `RR1` identities have negative `delta_S p50`; `SN1` `0/6882` eligible (`self_loop_already_neutralized`). Contract row 46 holds `S` before `2026-12-01` | read 2026-11-18 (`RK1`, `RR1`, `SN1`) |
| `eisv_telemetry.shadow_ablations.candidates.legacy_coherence_neutralized.derived_confidence`, attached at `src/mcp_handlers/updates/phases.py:2005-2016` | Omitted-confidence fallback with the legacy coherence term held at its midpoint | **No descriptive read; no promotion criterion.** Its only planned read is the registered outcome-linked `scripts/analysis/legacy_coherence_dependency_shadow.py` ([contract](proposals/registered/legacy-coherence-dependency-ablation-v0.md)): v0 joined zero eligible outcomes, and no v0.1 read receipt was found on 2026-10-15. That contract declines to set a Brier promotion margin, so nothing defines when a confidence-formula change would be promoted | written; outcome read held under the stop rule |

## Dogfood

| Artifact | What it does | Output | Freshness |
|---|---|---|---|
| `scripts/analysis/dogfood_dialectic.py` ✓ | Live dogfood: onboard→request_review→submit_thesis, asserts UUID consistency | PASS/FAIL; needs live MCP :8767 | current |
| `agents/common/dogfood_friction.py` ✓ | Normalizes friction observations into `/api/findings` events | Library; event dict + deterministic fingerprint | current |
| `tests/test_r6_dogfood.py` ✓ | 13 unit tests for `src/identity/r6_dogfood.py` payload builders and H1/H3/H7/H8 entry assessments | 13 passed | current (verified 2026-11-18) |
| `docs/operations/self-report-verdict-dependence-2026-06-28.md` ✓ | Worked example: identical `proceed/safe` verdict for a clean refactor vs a confessed-sabotage check-in carrying identical `[0,0,0]` drift | **pre-warmup** verdict runs on the Φ cold-start prior (mostly server-derived `complexity_divergence`); the `[0,0,0]` self-report is *ignored*, not trusted; behavioral text-risk registered the sabotage but is unweighted until warm. Post-warmup (default `UNITARES_PHI_TELEMETRY_ONLY=1`) the verdict IS the behavioral assessment. The legacy `primary_driver: self_reported` label was hardcoded/stale — see correction note in the doc | logged (interpretation corrected 2026-06-28) |
| [`evaluations/consult-constraint/`](evaluations/consult-constraint/README.md) ✓ | Local format-following check of the `consult` critique wrapper: a six-call synthetic probe (2026-10-13) and an exact-brief replay of the reported overlong critique (2026-10-14) | Probe: both wrappers met all three tested constraints. Replay: the old wrapper reproduced the failure and the revised wrapper returned the requested two sentences. One model and a few briefs; no failure-rate or advisory-quality claim | dated (2026-10-14) |
| [`evaluations/ax-dogfood/read-2026-10-16.md`](evaluations/ax-dogfood/read-2026-10-16.md) ✓ | Exploratory agent-experience read (#2342 step 6): three ordinary tasks (prior-work check, where do I stand, record and confirm) run once through a raw MCP client on the advertised tool surface, with protocol and labelling rubric committed before the run; per-call bytes, latency, task-used fields, UNITARES-specific concepts met, and a burden_reduced / burden_justified / burden_accidental label | 3 calls per task, 9 in all; 24,521 bytes returned, about 26% used by the tasks; 3 reduced, 3 justified, 3 accidental; ten candidate fixes (search digest hides the remainder, no hold field on a fresh identity, `store_finding` cannot link, schema router vocabulary). One agent, one run, single rater: not a usability result | current (2026-10-17, server 3.3.0) |
| [`evaluations/accountability-journey/product-validation-sprint-30d-v0.md`](evaluations/accountability-journey/product-validation-sprint-30d-v0.md) · [`capture-stage-2168-v0.md`](evaluations/accountability-journey/capture-stage-2168-v0.md) | Pre-declared 30-day product validation sprint protocol (`agent-advisory`) and `#2168` natural-capture reconstruction comparing unseeded capture + cross-session retrieval against `T3 + Git + PRs` | Protocol declared (2026-12-28); Week-1 record-trustworthiness prerequisites tracked before Week-2 natural-capture baseline | active protocol (2026-12-28) |
| [Interrupted link audits](evaluations/recovery-pilot.md) · `scripts/eval/recovery_pilot.py` | Compare an early handoff, a verified checkpoint and an action log after a disposable executor stops | Completion, repeated checks and identification of remaining work | Isolated pilot |

## Resident validation

**What it's for:** a scaffold to ask whether long-running residents (Vigil/Sentinel/Lumen)
actually improve UNITARES over time — by emitting bounded, non-actuating "I observed X, predict
Y" tick envelopes a future supervisor can score. **Today it is INERT** (local JSONL only, no
UNITARES writes, nothing scheduled) — a measurement harness, not a live subsystem.

| Artifact | What it does | Freshness |
|---|---|---|
| `src/evaluation/resident_validation/{model,runner,invocation}.py` ✓ (legacy `src/resident_validation*.py` shims retained) | Build deterministic low-authority tick envelopes; canary runner; lock + tick-cap + local audit | current (pure libs) |
| `scripts/diagnostics/resident_validation_{supervised_invocation,tick,canary}.py` ✓ | CLIs over the above; only side effect is `data/resident_validation/` JSONL | current |
| `docs/operations/resident-validation-{cohort,supervised-invocation}.md` ✓ | v0 cohort + supervised-invocation design; matches code | current (Experimental) |

## Analysis / metrics (supporting — not pass/fail evals)

| Artifact | What it does | Freshness |
|---|---|---|
| `scripts/analysis/outcome_inventory.py` ✓ | Read-only inventory of outcome provenance/objectivity/prior-state coverage | current (live PG) |
| `scripts/analysis/eisv_history_structure_read.py` ✓ | Descriptive history-structure read: per-identity history-length census (measured-rows side; identity-side incl. zero-check-in buckets is `src/identity/agent_fragmentation.py`), cadence, gap-aware wall-clock 24h ACF, hour-of-day variance share printed beside its chance floor, per-identity epoch + `coherence_form` mix. E from `state_json.E`, S from the `entropy` column (the column does not hold E). No outcome labels; prints its own interpretation guards | current (live PG) |
| `scripts/analysis/export_outcome_dataset.py` ✓ | Exports flattened `audit.outcome_events` for offline study | current |
| `scripts/analysis/analyze_drift.py` ✓ | `trajectory_validated` convergence + decision/EISV correlation | current (JSONL path legacy) |
| `scripts/analysis/basin_estimation.py` ✓ | Monte-Carlo EISV basin-of-attraction mapping | current (pure `governance_core`) |
| `scripts/analysis/contraction_analysis.py` ✓ | EISV Jacobian contraction: eigenvalues, Gershgorin, theta sweep | current (pure) |
| `scripts/analysis/plot_eisv_trajectories.py` ✓ | Plots EISV convergence/degradation/recovery (synthetic) | current (pure) |
| `scripts/analysis/pin_ttl_bleed_report.py` ✓ | Tests pin-TTL masking hypothesis from audit events | current (live PG) |
| `scripts/eval/metrics.py` ✓ | Pure ranking metrics (DCG/nDCG/recall/MRR) | current (CI-pinned) |
| `scripts/eval/retrieval_eval.py` ✓ | KG retrieval quality eval over labeled corpus | current (needs live PG + embeddings) |
| [`evaluations/kg-reranker-graph-remeasure-2026-12-05/result.md`](evaluations/kg-reranker-graph-remeasure-2026-12-05/result.md) ✓ + [`results.json`](evaluations/kg-reranker-graph-remeasure-2026-12-05/results.json) + [`scripts/eval/kg_reranker_graph_remeasure.py`](../scripts/eval/kg_reranker_graph_remeasure.py) ✓ | Read-only 15-arm KG retrieval re-measurement for [#1699](https://github.com/cirwel/unitares/issues/1699) across lexical FTS, BGE-M3 pgvector, production `serving_auto` (`<=12`-term hybrid gate), forced `hybrid_rrf`, `BAAI/bge-reranker-v2-m3` cross-encoder, and 1-hop graph expansion (`related` / `responds_to` / `supersedes` SQL `discovery_edges` vs AGE Cypher post-#3490/#3491) on `labels.json` (`n=22`) and `embedding_compare/labels.json` (`n=48`); interim snapshot at `N=2,961` (`1,364` visible; `5,000` gate not yet reached, keep both flags default-off: on `pilot_48` `full_scope` `n=48`, `serving_auto` reaches `nDCG@10` `p50=1.000, mean=0.870` at `p50=48.4 ms` vs `serving_auto_rerank` `p50=1.000, mean=0.905` at `p50=4,339.7 ms`, `Δ mean=+0.0348`, 95% CI `[-0.0408, +0.1130]`; SQL vs AGE edge parity `0` drift and `0/140` top-20 rank mismatches, SQL `p50=0.50–0.79 ms` vs AGE Cypher `p50=109.3–118.5 ms`, `139.3x–222.5x` faster) | dated record (2026-12-05, `N=2,961 / 5,000`, harness `4dc922750`); unit + receipt tests in `tests/test_kg_reranker_graph_remeasure.py` |
| `scripts/analysis/report_calibration.py` ✓ | Strategic/tactical/per-channel calibration bins, ECE, failure modes via `--from-db` (read-only `core.calibration`) or `--state-file`; clean empty-state exit (no outcome-linked calibration claim) | current (live PG via `--from-db`; tested in `tests/test_eval_catalog_scripts.py`) |
| `scripts/analysis/eisv_pca_analysis.py` ✓ | PCA and between/within variance over EISV vectors: single-era `--postgres` (`E` from `state_json->>'E'`, `S` from `entropy`, split by `sensor_eisv_source`) plus hard-gated `--legacy-sqlite-db --i-understand-this-is-stale` | current (live PG via `--postgres`; tested in `tests/test_eval_catalog_scripts.py`) |
| `scripts/analysis/compositionality_metrics.py` ✓ | Topographic-similarity of Lumen *primitive utterances* (not EISV); `--db` takes an external Anima SQLite path while `--synthetic` is self-contained | current (verified `--synthetic`; tested in `tests/test_eval_catalog_scripts.py`) |
| [`analysis/paper-evidence-audit-2026-10-11.md`](analysis/paper-evidence-audit-2026-10-11.md) ✓ | Source-and-evidence audit of selected operational and empirical paper claims against their named artifacts, at pinned commits, with a targeted correction packet and an October 13 addendum on companion-draft scope | dated record (2026-10-11); not a full mathematical review or external replication; no live outcome query or new experiment |
| [`analysis/contraction-proof-audit-2026-10-12.md`](analysis/contraction-proof-audit-2026-10-12.md) ✓ | Audit of the v6 paper's contraction proof against the implementation at a pinned commit | dated record (2026-10-12); **proof incorrect as written**; the corrected rate covers the paper's fixed-parameter continuous field on its stated box only, not the deployed RK4 update, which shows a reproducible one-step expansion. Mathematical claims only: no live data, no predictive-value claim |
| [`analysis/integrator-shadow-2026-10-12.md`](analysis/integrator-shadow-2026-10-12.md) ✓ | Offline pinned comparison of the preserved integrator against the substepped candidate (PR #2757) on synthetic fixtures and a boundary numerical suite | dated record (2026-10-12); numerical outputs move, no recorded categorical output changes on these fixtures; does not authorize deployment or waive the instrument-preservation hold |
| [`analysis/shadow-overhead-and-mirror-review-2026-10-12.md`](analysis/shadow-overhead-and-mirror-review-2026-10-12.md) ✓ | Session-mirror purpose review (the durable mirror does supply fallback fingerprint evidence on keyed resume) plus a synthetic local audit-writer benchmark | dated record (2026-10-12); the measured local recording cost is not evidence of a production bottleneck; no live database or study-outcome reads |
| [`analysis/tagged-search-closure-2026-10-13.md`](analysis/tagged-search-closure-2026-10-13.md) ✓ + [`tagged-search-benchmark-2026-10-13.json`](analysis/tagged-search-benchmark-2026-10-13.json) + [`tagged-search-live-probes-2026-10-13.json`](analysis/tagged-search-live-probes-2026-10-13.json) | Closure evidence for the tagged-search dialectic: pre-rollout PR evidence, retrieval-stage measurements and post-deployment live probes for the #1810 tag-predicate pushdown | dated record (2026-10-13); answers bounded measurement conditions, not general retrieval quality |
| [`analysis/envelope-field-audit-2026-10-19.md`](analysis/envelope-field-audit-2026-10-19.md) ✓ | Which handler-minted fields the experience envelope drops, classified per alias (#2125); required fields are pinned by `tests/test_envelope_required_fields.py` | dated record (2026-10-19); source reading plus unit tests, no live server call; open items listed in the doc |
| [`evaluations/assurance-cases/outcome-binding-v0.md`](evaluations/assurance-cases/outcome-binding-v0.md) | Assurance case v0: while a prediction binding is retained, the outcome store holds at most one canonical outcome record per `(agent_id, prediction_id)` | DRAFT; not assessed outside the authoring session; frozen at `2be3322b5` |

## Recurring scheduled outputs (`~/.unitares/analysis/`)

- `eisv_validation_oneshot.sh` → `eisv-validation-*.md` — **broken join (see warning)**.
- `report-2026*.md` — recurring **per-phase latency** analysis (perf, not EISV validation).

## Maintenance

Catalog of record. When you add or run an eval, add/update its row and mark **✓** once
verified. `tests/test_r6_dogfood.py` is verified (`✓`) and the four formerly
`⚠`-flagged analysis scripts (`validate_theoretical_foundations`, `eisv_pca_analysis`,
`compositionality_metrics`, `report_calibration`) are repaired and covered by
`tests/test_eval_catalog_scripts.py`; the scratchpad `leadtime_probe.py` should still
either land in the repo or be retired in favor of `eisv_skeptic_report.py`, which it
overlaps.
