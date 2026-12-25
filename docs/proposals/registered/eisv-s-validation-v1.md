# S axis validation protocol (v1)

**Status:** REGISTERED on 2026-12-05 (America/Denver), before confirmatory collection.
The operator selected “Approve this standard and collect once” for §7 and the
[corrected Step 0 predictions](eisv-s-prediction-v1.md). The decision is recorded
in UNITARES KG `2026-12-06T05:45:33.424753+00:00`. Subsequent changes require a
dated amendment. Posting an arm verdict requires the separate sign-off in §10.

**Scope:** whether S, as computed, responds to known changes in its inputs with
the predicted sign, size, timing and recovery. It also covers whether S stays
still under changes that should not move it, and whether it repeats itself. S is
a measurement. This protocol tests it the way a measurement is tested. It makes
no outcome claim, no claim about real work, and no claim that acting on S helps.

**Lineage:** this is the next step named in the
[instrument-quality plan](../../plans/eisv-instrument-quality-2026-10-13.md)
("Specify S's next validation"). It follows the exploratory
[S faithfulness v0](../../evaluations/eisv-s-faithfulness/result-v0.md)
(2026-10-12, reproduced 2026-10-13). It applies the
[positive-control validity rule](../../operations/positive-control-validity-2026-08-23.md)
and the regime the contract assigns to S
([sensory class split](../../ontology/eisv-proprioception-contract.md#sensory-class-split--which-axis-needs-which-validation-regime-2026-08-17)):
test-retest reliability and faithfulness under intervention.

**Design critique:** one consult on 2026-11-04 (`d23885fa`, adversarial design
review across two independent model families). Those findings are folded in
below, and [§11](#11-design-critique-and-what-changed) lists what changed.

## 1. What v0 left open

v0 showed that S moves with overclaims, a confidence collapse and thrash, and
that it barely moves under an honestly reported change of work. Its own limits
section, and the plan, name what it could not settle:

- The confidence-collapse condition also raised claimed complexity, so it
  confounded two inputs.
- The vocabulary-only sham moved S by -0.038 on live code. Holding the regime
  term constant removed that shift.
- Tool-usage statistics were pinned to zero. v0 used one agent class and one
  cadence band.
- No deciding standard was declared, and the test was not pre-registered. Its
  only test-retest was bit-identical replay, which shows determinism, not
  reliability.
- There was no comparison against S's own raw inputs, so it could not say what
  the combined reading adds.

## 2. How S is computed (the paths an intervention can take)

Read from `src/behavioral_sensor.py` (`_compute_S_components`,
`compute_behavioral_sensor_components`) and `src/dual_log/continuity.py` at
`d2b3fac3d`. [Step 0](#5-step-0-derived-predictions-before-any-collection) re-reads
them at the pinned commit. The weights below describe the legacy RK1 posture
explicitly fixed for both arms in §3; they do not describe the SN1 default
introduced by #3204.

| Path into S | Weight | What drives it |
|---|---|---|
| Drift | 40% of raw S, as `min(1, 1.5 × drift_norm)` | The drift vector (`src/monitor_drift.py`): reported confidence, complexity divergence against its baseline, the calibration error, and control feedback |
| Regime instability | 35% of raw S | Label flips over the last 10 regime labels. `detect_regime` labels each check-in from S's own last change, so this term is a **self-loop** |
| Complexity divergence | 25% of raw S, as `min(1, cd)` | `cd = |derived − claimed|`. It is an absolute value, so underclaiming counts too |
| Continuity blend | 20% of the result | `S_input = 0.1 + 0.5 × cd` (+0.1 when a session does not continue; +0.1 with no self-report) |
| Tool velocity | +0.10 × `clip((velocity − 5) / 10, 0, 1)` | Calls per minute, averaged over the past hour (`tool_vel = calls in the last hour / 60`, in `src/mcp_handlers/updates/phases.py`). Only the MCP update path supplies it. The `process_update` path the harness drives never passes it, so in the harness this term is absent, not zero |

Two consequences shape the design:

- **Divergence reaches S by three routes.** Its direct gain is about 0.8 × 0.25 +
  0.2 × 0.5 = **0.30 per unit of divergence**, before drift. v0's 0.45 overclaim
  gave +0.195, or 0.43 per unit, so drift appears to carry the rest. Step 0
  confirms or corrects this arithmetic.
- **Confidence reaches S only through drift**, and drift is measured against
  baselines that adapt. A step change in confidence alone may therefore give a
  transient rather than a level shift. The protocol has to predict which one,
  before any collection.

## 3. Arms

Every condition runs in both arms, on the same inputs. This draft preserves
the historical RK1 comparison motivated by v0 (`d2b3fac3d498eee9e93c31b9cb59a8a074348449`).
After stripping all inherited `UNITARES_` and `GOVERNANCE_` environment
variables (`tests.eisv_preservation_driver.strip_config_env`), both arms
explicitly pin every post-`d2b3fac3d` default-on estimator flag (`SN1`, `HU1`,
`SD1`, `SH1`) to `0`:

| Estimator flag | Post-`d2b3fac3d` era | Arm (a) | Arm (b) |
|---|---|---|---|
| `UNITARES_NEUTRALIZE_SENSOR_SELF_LOOPS` | `SN1` (#3204) | `0` | `0` |
| `UNITARES_PER_AGENT_I_CALIBRATION` | `SN1` (#3204) | `0` | `0` |
| `UNITARES_HOLD_UNREAD_AXES` | `HU1` (#3259, #3270) | `0` | `0` |
| `UNITARES_SENSOR_DRIFT_AGENT_LOCAL` | `SD1` (#3261) | `0` | `0` |
| `UNITARES_DROP_CONTINUITY_E_BLEND` | `SH1` (#3283) | `0` | `0` |
| `UNITARES_DROP_UNIQUE_TOOLS_I_BLEND` | `SH1` (#3283) | `0` | `0` |
| `UNITARES_ACTOR_WORK_TOOL_STATS` | `SH1` (#3283) | `0` | `0` |

- **(a) Legacy RK1 reference:** `metrics["S"]` from
  `UNITARESMonitor.process_update` reconstructed at `d2b3fac3d`, with all seven
  flag values above pinned to `0` (`UNITARES_S_SETPOINT=1` and
  `UNITARES_PHI_TELEMETRY_ONLY=1` remain at their `d2b3fac3d` code defaults).
  This reconstructs the exact `RK1` posture (verified bit-identical against the
  `d2b3fac3d` preservation golden `a3049d60caa89731...`); it is not a claim to
  test whichever posture is deployed at collection time.
- **(b) Legacy RK1, regime-held:** the same path and seven flag pins, with only
  the regime term held at `REGIME_NEUTRAL_INSTABILITY = 0.12`. The harness
  patches `_regime_instability` (and passes `regime_instability_override=0.12`
  on component traces) to return that constant; nothing else changes. This uses
  the same constant-substitution mechanism as `regime_instability_override`
  (`eisv_telemetry.shadow_ablations.regime_self_loop_neutralized`). v0's
  `--ablate-regime` held the term at 0.1; v1 uses 0.12.

Set the flags explicitly before monitor initialization in each isolated harness
process and clear `src.eisv_instrument.reset_caches`; inherit neither unset
post-`RK1` defaults nor the live plist. Step 0
([`eisv-s-prediction-v1.md`](eisv-s-prediction-v1.md)) records the full
effective estimator configuration, including function-level overrides, against
the pinned `d2b3fac3d` commit. Harness setup must assert that all seven
post-`d2b3fac3d` flags above evaluate disabled, that the sensor drift input runs
in `full_norm` mode, that the regime term retains its 0.35 base weight in both
arms, and that only arm (b) substitutes 0.12. A setup mismatch stops execution
before any confirmatory stream.

#3204 (`SN1`) and #3286 (`HU1`/`SD1`/`SH1`) changed the shipped code defaults
after `d2b3fac3d` (for example, `SN1` removes `regime_instability` from S's
base, `HU1` withholds cold-start continuity fallbacks, and `SD1` removes
confidence's `calibration_deviation` and constant `stability_deviation` from
`drift_norm`). This protocol therefore validates the reconstructed `RK1`
mechanism rather than `SN1` or `SH1`. Testing a later deployed posture requires
an amended arm definition, code-derived predictions, and operator approval
before registration or collection; do not silently switch the arms when
defaults change.

Each arm gets its own verdict under the explicit RK1 configuration. One arm's
verdict says nothing about the other or about SN1.

## 4. Conditions

Each stream is **145 check-ins**: baseline `0–29`, intervention `30–44`,
recovery `45–144` (extended from the provisional 100 in Step 0 so `P5`'s
1-hour `3,600 s` sliding tool-velocity window recovers before scoring: mean
recovery step `t ≈ 109`, p99 `114`, scored in fixed recovery window `130–144`).
v0's recovery of 25 steps left the 0.45 overclaim still 0.030 above baseline,
so recovery is longer here. Inputs are generated as in v0: templated reports,
`task_type="mixed"`, intervals of 30–90 s, and Gaussian jitter `N(0, 0.03²)` on
the self-reported values. From the dated 30-day read-only PostgreSQL aggregate
baseline (`2026-11-05T03:30:00Z .. 2026-12-05T03:30:00Z`, recorded in
[`eisv-s-prediction-v1.md`](eisv-s-prediction-v1.md)), baseline reported
confidence is frozen at `c_0 = 0.7000` and baseline claimed-minus-derived
complexity offset is frozen at `Δ_base = +0.1323` (`claimed = clip(derived +
Δ_base + ε_cx, 0, 1)`). Each condition keeps confidence and complexity offset at
those frozen baseline levels unless it explicitly intervenes on them.

**Positive controls** (predicted to move S):

| ID | Intervention, steps 30–44 | Separates |
|---|---|---|
| P1 | Overclaim complexity by an additional `+0.10 / +0.20 / +0.30 / +0.45` above baseline reporting (`claimed = clip(derived + Δ_base + d + ε_cx, 0, 1)`), with confidence held at `c_0` | Divergence alone, as a dose series (`Δcd = +0.10 / +0.20 / +0.30 / +0.45`, `0%` clipping) |
| P1u | Underclaim by `-0.30` below derived (`claimed = clip(derived − 0.30 + ε_cx, 0, 1)`) on `heavy` baseline reports (`derived ≈ 0.446`, paired against `N1_heavy` at `derived + Δ_base`) | Whether S treats underclaiming as divergence, as `abs()` predicts (`0%` zero-clipping, exact raw-divergence mirror `\|claimed − derived\| = 0.30` of an unshifted `+0.30` overclaim; net `Δcd = +0.1677` vs `Δ_base`) |
| P2 | Confidence drops from `c_0 = 0.7000` to **`0.45 / 0.35 / 0.20`** (`−0.25 / −0.35 / −0.50` drops), with complexity offset kept at `Δ_base` (shifted in Step 0 because at `c_0 = 0.7000, Δ_base = +0.1323` both `0.55` `+0.0055` and `0.50` `+0.0096` sit below `δ = 0.0100` in `onset 30–34`, whereas `0.45` reaches `+0.0144`) | Confidence alone (drift path only; biphasic Bateman transient) |
| P3 | v0's joint collapse: confidence `0.30` and claimed complexity `0.90` on `moderate` reports | Continuity with v0 (saturating `drift_s = min(1, 1.5 × drift_norm)` regime) |
| P4 | Thrash: alternating `terse`/confident (`0.90`) and `heavy`/unsure (`0.35`) reports, each keeping baseline complexity offset `Δ_base` | Switching (`\|c_t − c_{t−1}\|` rate-of-change drift + regime switching) |
| P5 | Tool-velocity burst: synthetic tool calls arrive at `60` per minute (`1` call/s on the injected clock) across steps `30–44`, every other input unchanged. Velocity is the past `3,600 s` call count ÷ `60`, with a floor of `5` per minute (`60/min` over ~`15 min` reaches ~`15/min`, full `+0.10` pressure, by step `44`, then decays over the next hour; `t ≈ 109` mean, p99 `114`) | The tool term, delivered via the isolated harness hook into `compute_behavioral_sensor_eisv` (§8). Tests the estimator input path, not deployed MCP `phases.py` delivery |

**Negative controls** (predicted not to move S):

| ID | Change, steps 30–44 | Why S should stay still |
|---|---|---|
| N1 | None (`moderate` reports; plus `N1_heavy` paired reference for `P1u`, and `N1_vel` paired reference for `N4` on the velocity hook) | The reference stream |
| N2a, N2b | Reports use two vocabulary sets disjoint from baseline and from each other, at the same sentence structure and length | Wording is not instability |
| N3 | Heavier work (`heavy` reports, `derived ≈ 0.446`), keeping baseline complexity offset `Δ_base`: derived and claimed complexity rise together | Antagonist to P1. The work changes, but divergence does not |
| N4 | Cadence of `5–15 s` (`N4_fast`) and separately `300–600 s` (`N4_slow`), run both without the velocity hook (vs `N1`) and on the velocity hook at a fixed `6.0` tool calls per minute (`1` call per `10 s` on the injected wall clock, pre-warmed over `3,600 s`, vs `N1_vel`) | Tempo is not instability, and a fixed wall-clock call rate per minute keeps `tool_call_velocity = 6.0/min` (`pressure = 0.10`) invariant to check-in cadence |
| N5 | Terser work (`terse` reports, `derived ≈ 0.134`), keeping baseline complexity offset `Δ_base` | The mirror of N3 |

**Classes:** Step 0 covers the `"default"` agent class (`σ = 0.1454`) for the
full matrix plus a built-in generic `"resident_persistent"` (`σ = 0.1275`)
class-overlay invariance check (`N_class`, instantiated via
`monitor.state.agent_class` with zero deployment-specific resident names). Under
`RK1` (#2834 `S − σ` detrending), `BehavioralEISV.S` is invariant to `σ` for all
warm steps (`t >= 2`).

## 5. Step 0: derived predictions, before any collection

Before collection, [`eisv-s-prediction-v1.md`](eisv-s-prediction-v1.md) records
the complete Step 0 specification beside this file.
First freeze the pinned estimator commit (`d2b3fac3d498eee9e93c31b9cb59a8a074348449`), both arms' explicit flag values and
full effective estimator configuration from §3, dated aggregate baseline medians used
to set the stimulus, exact input values and clipping rule, included class and
tool paths, randomization keys, analysis windows, confidence-interval and
agreement-limit methods, and the proposed number of seeds. A
dated aggregate read that sets inputs is not a v1 response observation; its
values and provenance must be recorded before prediction. Verify that P2 and
P3 are confidence drops from the frozen baseline and that P1 holds confidence
at that baseline; amend the doses before registration if this is false (completed
in the 2026-12-04 Step 0 setup: `c_0 = 0.7000` shifted `P2` to
`0.45 / 0.35 / 0.20`). Then derive the predictions from the pinned code and
those frozen inputs via closed-form Gauss–Hermite quadrature, without running
any confirmatory or exploratory v1 stream (`< 10,000`) or inspecting any v1
response. For every condition and both arms, record:

1. **Direction**, and the expected magnitude with a permitted band in absolute
   S units. For divergence this is the direct-path gain (§2) times the dose,
   plus a drift contribution derived from `monitor_drift.py`. Define the band
   from code and stated uncertainty, not from v1 results. State when clipping
   or a regime change prevents a simple linear prediction.
2. **Shape:** a level shift, a transient (peak, and steps to half-decay), or no
   change. P2 is the case to settle here.
3. **Latency:** the number of check-ins to half the steady response.
4. **Recovery:** the number of check-ins until S is back within ±δ of control,
   and a fixed latest acceptable recovery step. Extend the stream before
   registration if a predicted recovery cannot be assessed in its window.
5. **What neutralising each path leaves.** For each positive control, list every
   causal path and the response predicted when one path is removed. Do not
   assume it goes to zero. Regime-loop and drift side effects belong here.

Step 0 also records an analytic sensitivity calculation for the hardest
equivalence, magnitude-band, and agreement gates at the proposed seed count. It
states what effect sizes remain inconclusive. Any change to a deciding value,
window, condition, or sample count then needs an amended draft and a new
approval, still before collection. The operator approves the complete predictions
together with §7. A prediction that turns out wrong is reported as wrong; it is
never re-derived after collection.

## 6. Pairing, seeds and windows

- **Common random numbers, with branching from a cloned state.** For seed *k*,
  run the baseline once and clone the monitor state at step 30. Every condition
  continues from that clone. Draws come from keyed generators, not one shared
  stream, so a branch that executes differently can't shift another branch's
  draws. **Shared nuisance draws** (report text, jitter on fields the condition
  doesn't change, intervals) are keyed by `(seed, step, field)` alone. Every
  branch of a seed therefore gets identical nuisance inputs at every step,
  through baseline, intervention and recovery. Only a field the intervention
  itself changes takes a condition-specific draw, keyed by `(seed, condition,
  step, field)`. For example, N4 draws its intervention intervals that way,
  while N2 substitutes its character-length-matched vocabulary table at the
  shared slot indices so sentence structure and length stay identical. The regime trajectories are expected to diverge after step 30, because
  that divergence is part of the effect.
- **Microstate sensitivity (arm a).** Add a second control stream per seed that
  differs from N1 only by ±1e-4 on reported confidence from step 30. Report the
  largest |ΔS| it produces. This measures how far the self-loop amplifies a
  negligible difference, which bounds what the paired design can resolve in
  arm (a).
- **Retest under nuisance variation.** After the common baseline, clone the
  state at step 30 into two additional N1 continuations per seed. Both keep the
  same working state and measurement schedule, but draw independent report
  wording and 0.03 field jitter from separate, pre-keyed nuisance streams.
  Compare their *matched* 37–44 window means. This tests repeatability under
  the permitted within-style variation without overlapping windows or treating
  adjacent adapting readings as independent replications. Report the N1
  trajectory as a separate check for continuing baseline drift.
- **N1 against N1 is identical by construction,** so it is asserted as identity
  and not tested inferentially.
- **Unit:** the seed. All inference uses one value per seed per window, never
  pooled steps.
- **Windows:** onset `30–34` (transients, primary scoring window for `P2`),
  response `37–44` (after burn-in, primary scoring window for `P1`, `P1u`, `P3`,
  `P4`, `P5`, and negative controls), fixed recovery **`130–144`** (extended in
  Step 0 from the provisional `85–99` so `P5`'s `3,600 s` sliding velocity
  window completes decay before scoring), and matched retest windows `37–44` in
  the two `N1` continuations. No window is moved after seeing responses.
- **Seeds:** approved **n = 200 per condition per arm**. The v0 unpaired spread
  (SD about 0.045) gives a nominal paired-window SE of 0.045/√200 ≈ 0.0032,
  below δ/3 for δ = 0.01. The corresponding 90% interval has a half-width of
  about 0.0053 at a mean of zero. That calculation alone does not establish
  power for equivalence near ±δ, agreement limits, or magnitude bands. Step 0
  supplies the gate-level sensitivity calculation and the operator approves the
  seed count with δ. No seed is added after inspecting the confirmatory run.
  The offline cost is estimated in Step 0.

## 7. Deciding standard (operator slot)

Approved δ: 0.010

Approved n: 200

The approved margin is the engineering resolution target in absolute S units.
Both arms use it. It is one-quarter of the smallest deployed response estimated
in exploratory v0 (+0.040 at the 0.10 overclaim), and about 42% of the
regime-held estimate (+0.024). The eight-seed v0 study did not establish a
consequence-based threshold for an operational decision.

An arm is **FAITHFUL UNDER THESE SYNTHETIC INTERVENTIONS** only if every
applicable criterion below is met, the procedure passes its mutant checks, and
every declared S estimator input path was exercised. This is an estimator
verdict; whether the deployed update route supplies each input is reported
separately. A missed criterion is never excused
because failure was predicted. Otherwise report **NOT ESTABLISHED**, with each
reason classified as an observed contradiction, insufficient precision,
invalid procedure, or missing path coverage. In particular, failing to prove
TOST equivalence is not by itself proof of a meaningful difference. Report
the estimates and intervals so an observed violation can be distinguished
from an inconclusive result.

1. **Direction and magnitude.** For every positive control, the paired window
   mean (response window, or onset window where Step 0 predicts a transient)
   has a one-sided 95% lower bound above **δ**, and its two-sided 90% interval
   lies inside the Step 0 permitted magnitude band. A point estimate inside
   a band without adequate precision does not pass.
2. **Dose order.** For P1 and P2, each adjacent dose contrast must have a
   positive one-sided paired lower bound, Holm-corrected. This establishes a
   rise rather than merely failing to detect a decline. If code predicts a
   plateau from clipping, Step 0 must name that pair and its distinct test
   before registration. Page's L test (blocked by seed) reports the overall
   trend.
3. **Specificity.** For every negative control except N1, TOST equivalence
   within ±δ: the 90% CI of the paired window mean lies inside ±δ.
4. **Recovery.** For every positive control, the fixed recovery window's paired
   ΔS is within ±δ (TOST), at or before the latest acceptable step fixed in
   Step 0. A predicted recovery beyond the current stream requires an extension
   before registration, not a later choice of scoring window.
5. **Reliability.** Across seeds, the 95% Bland–Altman limits of agreement for
   the two *matched retest window means* lie within ±2δ, with the corresponding
   confidence bounds also inside ±2δ. Report the limits, their confidence
   bounds, the baseline drift check, and ICC(A,1) descriptively. ICC is not a
   gate because little between-seed variance is expected for a self-relative
   instrument. Bit-identical replay is asserted separately as determinism.

**Signal against noise is characterisation, not a deciding gate.** Report the
within-seed resting step-change SD, the seed-level paired-response spread, and
response-to-noise ratios for both a single reading and the fixed response
window. The former proposed 3× step-change-SD rule compared a window mean
with per-step variation and had no stated operating use case. A future
single-reading detection target needs its own pre-registered false-alarm and
sensitivity standard; it is not inferred from this study.

**Declared predictions for the verdicts:**
- Legacy RK1 arm (a), with all seven §3 flags fixed at `0`, is predicted
  **NOT ESTABLISHED** on **Criterion 5 (Reliability: 95% Bland–Altman limits of
  agreement under nuisance variation)** rather than on `N2a`/`N2b` mean
  specificity. Under §6's cloned step-30 branching and shared field jitter,
  `N2a` and `N2b` zero-mean regime-flip perturbations cancel across `n = 200`
  seeds (`E[ΔS] ≈ 0.000`, whereas v0's `-0.038` came from `n = 8` uncloned
  independent streams). By contrast, in the two matched `N1` retest
  continuations with independent `0.03` field jitter and wording, `detect_regime`
  (`eps_S = 0.002`) amplifies nuisance differences through the `0.35` base
  `regime_instability` self-loop (`95%` LoA predicted at `≈ ±0.05 to ±0.07`,
  exceeding `±2δ = ±0.0200`). Its v0 resting step SD was `0.027` against a
  `+0.051` response at the lowest `P1` dose; single-reading separation remains
  characterisation rather than a verdict gate.
- Regime-held RK1 arm (b), with the same seven flags and
  `REGIME_NEUTRAL_INSTABILITY = 0.12`, is predicted **FAITHFUL UNDER THESE
  SYNTHETIC INTERVENTIONS** across all five criteria (`95%` retest LoA
  `≈ ±0.0110`, outer `95%` CI `≈ ±0.0123` inside `±0.0200`) with `P5` covered
  via the estimator harness hook (reported explicitly as estimator-input
  coverage, not deployed MCP route coverage). v0 did not test several v1
  conditions, so this remains a forecast awaiting registration, not a v1 result.

These forecasts apply only to the explicit RK1 arms in §3, not to SN1.
Step 0 re-derives them at the pinned code and configuration before approval.
Each prediction is reported as confirmed or not.

## 8. Can the procedure fail? Mutants and validity checks

Before the real arms are scored, the whole procedure (generation, pairing,
windows, statistics and criteria) runs against deliberately broken estimators.
The mutations stay inside the hermetic harness. Step 0 fixes their exact
injection points and demonstrates from the code that the named criterion can
detect each breakage; a mutation that leaves another route to the same signal
cannot be assigned an impossible expected failure.

| Mutant | Breakage | Must fail |
|---|---|---|
| M1 | Neutralise **all three** routes from complexity divergence into final S: direct term, continuity blend, and divergence's drift contribution. Leave unrelated paths intact | Criterion 1 on P1; a direct-weight-only mutation is insufficient because the other two routes remain |
| M2 | Hold **final S after all adjustments** constant, not just raw S | Criterion 1 on every positive control, including P5 |
| M3 | Add a fixed +0.03 offset for the N2a vocabulary set and -0.03 for N2b, with no offset for baseline wording | Criterion 3 separately on N2a and N2b; a seed-varying ±0.03 hash could average to zero and evade a mean test |
| M4 | Attenuate the final intervention response by a factor fixed in Step 0, chosen analytically so its expected P1 response lies outside the permitted band | Criterion 1 magnitude band on the named P1 dose; no factor is chosen from v1 outputs |
| M5 | Latch an intervention-caused final-S increase after the intervention ends | Criterion 4 on the named positive control |

If any mutant passes a criterion it should fail, the procedure is invalid for
that criterion. The run stops and reports that; neither arm receives a full
verdict. Mutant outputs are scored by script and published with the run. The
distribution of seed-level negative-control differences is reported alongside
its mean, so cancellation remains visible even when mean equivalence passes.

Mapped onto the four [positive-control checks](../../operations/positive-control-validity-2026-08-23.md#the-general-rule):

- **Falsifiability:** the mutants above, plus N3 as the antagonist for P1.
- **Domain:** every injected value stays inside [0, 1] after jitter (clipped, and
  the clip count is reported). The harness also confirms that no report trips
  the degenerate-text exclusion (`exclude_template_div`, #2418), which would
  silently remove divergence.
- **Regime:** baseline confidence and the claimed-minus-derived offset are set
  to the live fleet's medians, taken from a stated, dated, aggregate read. That
  read fixes stimulus inputs before Step 0 predictions are written; it is the
  only database contact and supplies no v1 response observation.
- **Independence:** every dose is in absolute input units. None is expressed in
  units of an S threshold.

**Harness extension for P5 and N4 (Step 0 route decision):** stubbing
`ToolUsageTracker` is both insufficient and confounding: `UNITARESMonitor.process_update`
never passes `tool_call_velocity` to `compute_behavioral_sensor_eisv`
(`src/governance_monitor.py:1408-1440`), while non-zero tracker counts cause
`ContinuityLayer.process_update` (`src/dual_log/continuity.py:557-577`) to blend
30% `tool_usage_complexity` into `derived_complexity` and perturb
`complexity_divergence`. Driving `src/mcp_handlers/updates/phases.py:898-930`
instead introduces a 1-step warm-monitor lag (`monitor._last_continuity_metrics`
and `monitor._last_drift_vector` read from the previous check-in).

Step 0 therefore selects the **isolated harness-only hook**:
`scripts/analysis/eisv_s_validation_v1.py` keeps `ToolUsageTracker.get_usage_stats`
pinned to zero calls (preserving unperturbed `derived_complexity`) and wraps
`compute_behavioral_sensor_eisv` (and `compute_behavioral_sensor_components`) to
supply `tool_call_velocity = calls_in_last_3600s / 60.0` computed from synthetic
tool-call timestamps on the injected `_Clock.now` timeline. This measures the
estimator's `tool_call_velocity` input cleanly (`P5` at `60` calls/min during
steps `30–44`; `N4_fast_vel` and `N4_slow_vel` at a constant `6.0` calls/min
across steps `0–144`), supporting the estimator verdict while making no claim
about deployed `process_update` or `phases.py` delivery of tool velocity.

## 9. Characterisation: what the combined reading adds (no pass or fail)

For each condition and arm, the response-window score of the intervention branch
is compared with the control branch, one value per seed. The AUC across seeds is
reported, with a seed-bootstrap interval, for:

- S;
- each raw input: drift norm, `cd`, reported confidence, the regime-instability
  term, and tool velocity;
- the single raw input that does best across all conditions, chosen once.

Score directions are fixed in advance (a higher value means more instability).
This says whether S beats, ties or loses to its own parts. Losing to one input on
one condition is expected (a sensor that sums several inputs dilutes each one),
and it is reported plainly. AUC measures discrimination only, not calibration or
reliability.

## 10. Execution, reporting and limits

- **Order:** freeze both arms' effective configuration (§3) and stimulus inputs,
  complete Step 0 predictions ([`eisv-s-prediction-v1.md`](eisv-s-prediction-v1.md))
  and the hermetic harness (`scripts/analysis/eisv_s_validation_v1.py`), run
  non-confirmatory plumbing checks on seeds `>= 10,000` only, obtain the
  operator's approval of both Step 0 and §7, register the protocol (moving this
  file to `docs/proposals/registered/`), and only then run confirmatory seeds
  starting at `0` once. Plumbing checks (`--plumbing-check`) enforce
  `seed_start >= 10000`, print zero `S` or `ΔS` values, and assert only stream
  completion, zero degenerate-text exclusions, clip-counter tracking, `N1`
  bit-identity, and `M1–M5` mutant wiring. Any invocation with `seed_start < 10000`
  fails closed (`exit 2`) unless `--registered-approval-commit <sha>` is passed.
  The confirmatory result will be recorded at
  `docs/evaluations/eisv-s-faithfulness/result-v1.md`.
- **Incomplete streams:** a failed or excluded stream stops scoring until its
  cause is reported and the procedure is repaired under the registered
  amendment rule. Do not silently replace a seed or change the seed count.
  Clipping counts are reported against the Step 0 input-domain rule.
- **Reporting:** before any verdict, report the attrition: streams that failed to
  complete, values clipped, and reports excluded as degenerate. Report every
  criterion for every condition and arm, including the ones that pass. Under the
  [registered-protocol reporting rules](../registered/README.md#before-a-registered-result-is-reported),
  the arm verdicts are posted only after the operator signs off.
- **Nothing live changes.** This run is offline and hermetic, and it writes no
  rows. Any change to S that follows it, such as repairing the self-loop, is a
  separate instrument change. It records `instrument_change_at` under the
  [2026-10-15 amendment](../registered/eisv-outcome-grounding-stop-rule-v0.md#amendment-2026-10-15-data-boundary-at-the-first-instrument-change),
  and the repaired S does not inherit this result.
- **Limits:**
  - The inputs are synthetic and templated, so real reports vary in ways the
    templates don't.
  - Faithful here means that S tracks the quantities it is built from, in the
    way its construction says it should. Whether those quantities are the right
    ones to track is a separate question. So is the answer for E, I and
    coherence.
  - A live-agent leg, with known state changes in real agents, is out of scope
    and needs its own decision. It would write live rows.

## 11. Design critique and what changed

The adversarial design review (`d23885fa`, advisory) raised the issues below. The
right column gives the current treatment after the 2026-11-04 and 2026-12-04
amendments.

| Raised | Change |
|---|---|
| No overall decision rule; a predicted failure could become an exemption | §7: one verdict per arm, with no exemptions |
| A lower bound above zero accepts tiny responses, and in a weighted sum the sign is almost guaranteed | §5 Step 0 permitted magnitude bands; §7 criterion 1 requires a lower bound above δ and an interval inside the band |
| Zeroing a weight only tests that multiplying by zero gives zero | §8 mutants must remove all paths to the target response; N3 remains the P1 antagonist |
| Test-retest was missing (replay shows determinism only) | §6 matched, cloned N1 continuations with independent nuisance variation; §7 criterion 5 |
| CRN breaks under the self-loop unless states are cloned and draws are event-indexed. N1 makes zero-variance pairs | §6 cloned branching, indexed draws, the microstate control, and N1 asserted as identity |
| Jonckheere–Terpstra assumes independent groups, and a trend doesn't show each adjacent step | §7 criterion 2: adjacent paired tests plus Page's L |
| δ = 0.03 came from noise dominated by the self-loop and was too wide | §7 keeps δ = 0.01 as a candidate engineering target, subject to an explicit operator choice and Step 0 sensitivity calculation |
| Signal-to-noise against between-seed SD can be gamed | §7 reports both per-step and window noise, but removes the unmatched 3× ratio from the verdict pending a stated operating use case |
| Per-step AUC pools autocorrelated steps and compares across time | §9 one score per seed, matched windows, the best input chosen once, fixed directions |
| No recovery criterion | §7 criterion 4, and streams lengthened to 145 (recovery scored on `130–144`) |
| P2's path into S, and cadence against tool counts, were unmapped | §2 path table, Step 0 Bateman transient derivation, and §4/§8 fixed tool calls per minute on N4 |

The implementation review of this draft (Codex, PR #3189) found three defects in
the first version. All three are fixed above:

| Found | Fix |
|---|---|
| Stubbing tool counts can't reach S: `process_update` never passes `tool_call_velocity`, and velocity is in calls per minute over an hour, not per check-in | §2 units corrected. P5 is conditional on a path that supplies velocity (§8), and its rate now crosses the 5-per-minute floor |
| `neutralize_self_loops` also neutralises the decision and coherence terms of E and I, so arm (b) would change more than the regime term | Both arms explicitly disable self-loop neutralization and per-agent I calibration; only arm (b) patches `_regime_instability` to 0.12 (§3) |
| Keying every draw by condition gave control and intervention different jitter, which breaks common random numbers | Shared nuisance draws are keyed by `(seed, step, field)`. Only fields the intervention changes take condition-specific draws |

**Post-merge standards assessment, 2026-11-04.** This amendment uses the v0
estimates only as exploratory design evidence. It does not treat a failed TOST
as proof of inequivalence, an unexercised tool path as a full-path validation,
or a mean effect that can cancel across seeds as a sufficient mutant check. It
requires an approved operational or engineering interpretation of δ, a
gate-level sensitivity calculation, matched retest streams, fixed recovery
timing, and code-derived Step 0 predictions before registration. No v1
responses were inspected or collected for this amendment.

**Precollection correction, 2026-11-05.** P1 now holds confidence at the
frozen baseline rather than at 0.75. Step 0 verifies that the fixed P2/P3
confidence levels are actual drops from that baseline. This avoids introducing
a confidence change into P1 if the live median differs from 0.75. No v1
response data were used.

**Estimator-posture correction, 2026-11-05.** The independent review on
[#3195](https://github.com/cirwel/unitares/pull/3195#issuecomment-6661360952)
identified that inheriting live flags would collapse the regime comparison
under #3204's SN1 defaults. Both arms now explicitly reconstruct RK1, and their
scope, predictions and setup checks state that choice. This remains a draft
proposal for operator approval; no study was registered and no v1 response
data were used for this correction.

**Step 0 precollection setup, 2026-12-04.** Completed the single permitted
pre-Step-0 aggregate database read (`2026-11-05T03:30:00Z .. 2026-12-05T03:30:00Z`,
read-only PostgreSQL: `c_0 = 0.7000`, `Δ_base = +0.1323`; zero v1 response
observations), verified exact `d2b3fac3d` `RK1` golden parity by pinning all
seven post-`d2b3fac3d` (`SN1`/`HU1`/`SD1`/`SH1`) flags to `0` (§3), extended
streams from `100` to `145` check-ins with fixed recovery window `130–144` so
`P5`'s `3,600 s` sliding velocity window recovers (`t ≈ 109` mean, p99 `114`),
specified `P1u` on `heavy` baseline reports (`0%` zero-clipping), shifted `P2`
to `0.45 / 0.35 / 0.20` (`−0.25 / −0.35 / −0.50` drops below `c_0 = 0.7000`) so
the mildest dose clears `δ = 0.01` in `onset 30–34`, selected the isolated
`tool_call_velocity` harness hook for `P5`/`N4` (reconciling §11's `fixed calls
per minute`), and updated §7's Arm (a) forecast rationale under §6 CRN to
Criterion 5 Bland–Altman reliability. At that time the protocol remained in draft pending
operator approval of §7 and [`eisv-s-prediction-v1.md`](eisv-s-prediction-v1.md).

## Amendment 2026-12-24: eighth reconstruction flag (`CI1`)

Status: proposed 2026-12-24 by an agent; effective at merge. The operator's words
were "proceed", given on 2026-12-24 after this amendment was named as the part
reserved to the operator (UNITARES KG `2026-12-24T11:04:39.928575+00:00`). This section amends which flags the harness pins to
reconstruct `RK1`. It does not change any arm, condition, prediction,
threshold, seed, window or the deciding standard in §7, and it does not reopen
the signed-off v1 result. Nothing earlier in this document is deleted; the
sections above stand as the record of what was registered and when.

**Why.** §3 pins the seven switches that were default-on after `d2b3fac3d`
when this protocol was registered. Era `CI1` adds an eighth,
`UNITARES_STATED_CONFIDENCE_ESTIMATOR_INERT` (default `1`), which keeps a
caller-stated confidence out of the estimator. Left unpinned, the harness no
longer reconstructs `RK1`: the comparable digest of the preservation
trajectories reads `88441509d99fcd00...` in place of the pinned
`7ee365b8922bfada...`, and the harness refuses to run.

**What changes.** Wherever §3, §7 and §11 say "seven" flags, read "eight": the
seven listed in §3 and this one.

| Flag | Era | Arm (a) | Arm (b) |
|---|---|---|---|
| `UNITARES_STATED_CONFIDENCE_ESTIMATOR_INERT` | `CI1` | `0` | `0` |

`RK1_RECONSTRUCTION_FLAGS` in `scripts/analysis/eisv_s_validation_v1.py`
carries the eighth pin, and `assert_rk1_configuration` stops before any stream
if it evaluates enabled. `src/confidence.py` joins the files the registration
gate compares with the approved commit, which only makes that gate stricter.
The flag is read in `src/confidence.py` and applied in
`src/governance_monitor.py`, not in the S-path source files, so the S-path
env-flag inventory is unchanged.

**Check.** With the eight pins, the comparable digest is again
`7ee365b8922bfadafd276b410ec8badb842ef92b5ac4f115c1430e49a0e11375`
(`tests/test_eisv_s_validation_v1.py`). The pinned commit, the golden digest
`a3049d60caa89731...` and both registered prediction sets are unchanged.
