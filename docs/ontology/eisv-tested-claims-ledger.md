# EISV Tested Claims — Detailed Audit Ledger

**Status:** Active audit ledger companion to [`eisv-proprioception-contract.md`](eisv-proprioception-contract.md)
**Last Updated:** December 22, 2026

> **Scope:** Complete 54-row source-cited audit log, wave notes, and inline
> amendments for [`eisv-proprioception-contract.md`](eisv-proprioception-contract.md#tested-claims--ledger).

---

## Tested claims — ledger

Added 2026-07-29. This section exists because the doctrine above was already
correct in June and nine surfaces drifted anyway. Doctrine states what we may
say; this ledger states what we have actually tested, with the mechanism cited
to line. Statuses are deliberately distinct:

| Status | Meaning |
|---|---|
| `EARNED` | a pre-registered test of the stated estimand passed its predeclared standard |
| `REFUTED` | a pre-registered, adequately powered test of the stated estimand failed its predeclared standard; no current EISV outcome claim has this status |
| `BENCHMARK FAIL` | an exact registered estimator or mechanism missed its benchmark; transfer to a deployed capability requires separate identification |
| `IMPLEMENTATION MISMATCH` | direct source, configuration, or algebra contradicts an exact description of the deployed mechanism; this is an engineering finding, not a negative experiment |
| `FORMULA MISMATCH` | deployed algebra differs from the named interpretation; the formula is characterized, not scientifically falsified |
| `PROVENANCE MISMATCH` | a label or signal source differs from its stated provenance; downstream outcome meaning must be re-identified |
| `DOCUMENTATION MISMATCH` | documentation and deployed behavior disagree; this is a correction obligation, not experimental evidence |
| `PATH BOUND` | source or algebra excludes a named direct path under stated configuration; recursive, counterfactual, and broader capability claims remain open |
| `EVENT RECONCILED` | audit records distinguish what was computed, recorded, delivered, or suppressed for a named event |
| `DEPLOYMENT SNAPSHOT` | a dated census describes this deployment; rows and events are not independent trials and the result does not generalize by itself |
| `INCONCLUSIVE` | a usable test ran but its interval, support, or decision standard did not resolve the claim |
| `UNIDENTIFIED` | the design cannot estimate the target claim because the counterfactual, independence, or causal/predictive identification is absent |
| `WITHDRAWN` | an earlier inference was invalidated by a scope, provenance, dependence, or instrument defect |
| `UNTESTED AS DEPLOYED` | a test ran and returned a negative, but the instrument had no usable power against the claim |
| `LABEL-BLOCKED` | not testable at current external-label supply |

`REFUTED BY CONSTRUCTION` is retired as an active status. It collapsed source
review, path analysis, and scientific falsification into one negative-sounding
bucket. Historical uses map to `IMPLEMENTATION MISMATCH` or `PATH BOUND` and
remain searchable as provenance; neither status is evidence against UNITARES as
a capability or against an outcome-level hypothesis.

The initial 2026-08-22 correction and its five reclassified claims are recorded
in
[`falsification-inference-containment-2026-08-22.md`](falsification-inference-containment-2026-08-22.md).
The systemic follow-up audits all 45 ledger rows, the outcome-test design, and
the recurring read protocol in
[`falsification-design-system-audit-2026-08-23.md`](falsification-design-system-audit-2026-08-23.md).

**1. Individuality axiom** — *"each agent's raw behavioral EISV series has an
agent-specific, temporally stable operating level."* → **UNTESTED AS DEPLOYED.**

Pre-registered v2 (`docs/proposals/archive/eisv-individuality-v2-preregistration.md`,
script sha `e512c01c…`, thresholds frozen 2026-07-02) returned **FAIL** at the
2026-07-16 interim read; an unofficial dry run of the frozen script on
2026-07-29 reproduced it (leg A 1/7, leg B 1 of 3 dims).

**The pre-registered FINAL read ran 2026-07-30 09:00 local and returned FAIL**
(`~/.unitares/analysis/eisv-individuality-v2-final-2026-07-30_0900.md`, script
sha `e512c01c…` confirmed in the report header — the repo copy, matching the
frozen snapshot). **Leg A 0/7, leg B fail (E rho=0.86 p=0.012; I p=0.249;
S p=0.118), leg C 0/7.** It is *harder* than the dry run: Vigil, the lone leg-A
pass on 07-29, flipped to fail on one further day of data, which tells you that
pass was fragile rather than that the instrument changed. The 2026-06-13
broken-join checks pass — `Eligible agents: 7`, a real verdict line, populated
per-agent and VR-curve tables — so this is a finding, not an empty join.
**The kill criterion is triggered and honoured: the axiom is retired for raw
behavioral EISV as currently measured; no v3 without changing the measurement
process.**

Honour that as a pre-registration commitment kept, and do **not** record the
FAIL as evidence against the axiom. Two independently sufficient reasons, both
still visible in the final report — note its eligible list contains
`lumen-broker-ex-shadow`, `..._a00e9d21` and `..._f4eba889`, i.e. three of the
seven "agents" are the replicate Pi described below:

- **Leg A is a whiteness detector.** Against synthetic stationary,
  mean-reverting series that *all satisfy the axiom*, with only autocorrelation
  length varying, pass rate falls from 1.00 (φ=0, white) to 0.07 (φ=0.90) to
  0.00 (φ=0.95). Mechanism: `drift_veto` permutes 16-observation blocks, which
  destroys between-block correlation a stationary process legitimately holds at
  lags 16–32, so the null's dispersion is too tight and the veto false-fires —
  ~0.70 at N=1500 against a nominal 0.05, rising with N. The more strongly an
  agent satisfies the axiom, the more certainly it fails leg A. This is the v1
  unwinnable-gate failure mode reproduced inside the v2 instrument.
- **Leg B ran at effective n=4**, where the exact permutation null admits only
  perfect out-of-sample rank preservation (p_min = 1/24 = 0.042) — brittleness
  the spec disclosed. The nominal n=7 counted one Raspberry Pi four times: the
  three `lumen-broker-ex-shadow` identities replicate Lumen at matched
  timestamps (E r=0.952, I r=0.932, **S r=0.998**, byte-identical rows) and died
  at the Elixir broker cutover. Collapse them and **no dimension passes**
  (all p=0.1667); a within-cluster rank shuffle gives P(rho ≥ 0.857) = 0.264,
  i.e. the one apparently-passing dimension was the single one-Pi-vs-cron-daemons
  block contrast.
- **The window contains a fleet outage the statistics cannot see.** The host was
  shut ~10 days inside the observation window (2026-07-12→19 and 07-22→23); fleet
  volume fell from ~137k tool calls/day to 200–250. Over 07-14→18 Lumen and Vigil
  emitted **zero** observations and Sentinel fell to 28 from 862. Legs A and B
  count *steps, not wall-clock*, so the observations either side of the gap are
  treated as adjacent — a ~6-day discontinuity spanning a service restart, read
  as one time step, in a test about whether a level reverts or wanders. The spec
  contemplates cadence heterogeneity but not an outage. Any future
  resident-trajectory test should be wall-clock-aware or exclude such gaps
  explicitly.

Corollary: the **n=4 verdict floor is absence-limited, not structural.** The
spec's feasibility argument asserted Claude-session identities "have never
sustained 100 states"; the longest single session by month is Apr 18, **May 107**,
**Jun 93**, Jul 53, with 212 sessions in June against 37 in July. Arithmetic
concluding that the eligible population cannot grow — and therefore that further
streams require new hardware — is unsound if derived from the July window.

**2. Individuality of the I dimension** → **IMPLEMENTATION MISMATCH in
calibration scoping; individuality remains UNIDENTIFIED** (corrected 2026-07-31;
this row previously read "REFUTED BY CONSTRUCTION" and overstated).
The mechanism is real and re-verified: `cal_I` carries 50–60% of I
(`_compute_I` in `src/behavioral_sensor.py`) and comes from `get_mean_calibration_error`
(`src/mcp_handlers/updates/context.py`), whose live return is still the fleet
mean — an unweighted average of the `compute_calibration_metrics()` bins with at
least five samples, held in a module-level singleton keyed by confidence range
only. `src/calibration.py` itself is no longer agent-blind: since #2194 it
carries `bins_by_agent`, `tactical_bins_by_agent` and
`compute_agent_calibration_candidate`, and `get_mean_calibration_error` records
that per-agent estimate on the update context as
`_calibration_signal["agent_candidate"]` under `mode: measurement_only` /
`policy_applied: False`. The deployed input did not move: every agent still
receives the identical scalar on the same tick.

But the inference previously drawn from that mechanism does not follow, on three
independent grounds:

- **A fleet-common additive term cannot move a rank statistic.** Leg B is a Spearman
  correlation on split-half *means*. A component shared identically across agents at
  each tick shifts every agent's mean by the same amount and leaves the ordering
  untouched. Whatever defeated leg B's I dimension, it was not this.
- **40–50% of I is agent-local**, so I is diluted, not constant.
- **The remaining signal is not negligible**: the Sentinel–Vigil I gap of 0.0896 is
  3.3× the mean within-agent SD.

So the earlier claims "a per-agent I *home* is not a measurable quantity" and
"leg B's I failure is arithmetic, not sampling noise" are **struck**. The honest
statement is that I is a low-contrast dimension whose agent-specific component is
diluted by a fleet-common majority term — a measurement weakness worth fixing, not
a proof that the quantity does not exist.

*Why the distinction is load-bearing rather than pedantic:* the v2 kill criterion
permits a v3 only on a **changed measurement**. Measurement defects are therefore
the licence key, and an overstated measurement defect is an inflated licence. An
agent-scoped calibration feature remains a legitimate qualifying change; it should
be justified on its actual merits, not on a refutation that the data do not support.

**3. The per-agent reference does useful work** → **BENCHMARK FAIL for the
cold-start reconstruction; UNIDENTIFIED for the warmed deployed EMA.** Leg C
compares a runtime-form EMA mirror against last-value persistence at moved
observations: 0/7 streams beat persistence on 2026-07-29 (win rates 0.32–0.48);
1/7 did at the interim (Sentinel 0.52, p=0.031). The spec-disclosed design
cold-starts the mirror at the registration boundary rather than restoring the
deployed EMA's earlier history, so it does not test the already-warm reference
whose deployed utility the broader claim names. Three of the seven nominal
agents also replicate one Raspberry Pi, and the pooled cross-dimension binomial
is anti-conservative. The exact frozen reconstruction did not earn its
description. Whether the warmed deployed reference helps, harms, or needs
retuning remains unidentified by this instrument.

**4. Outcome validity** → **WITHDRAWN FOR TARGET INFERENCE; unresolved pending
the registered trusted-anchor read.** The historical weekly ablation used the
contaminated `--anchor-scope all` cohort, and its `(agent, prior-state snapshot)`
permutation blocks were not independent adjudicated failures. Its negative
`auc_delta` is therefore historical provenance, not evidence that adding EISV
makes prospective prediction worse. The recurring trend was paused on
2026-08-22 because its TSV did not record anchor scope and would mix that
withdrawn cohort with the current trusted default. The single 2026-12-01 read
defined in `docs/proposals/registered/eisv-outcome-grounding-stop-rule-v0.md` is the only
confirmatory outcome read. Until then, the question is unresolved, not negative.

*Amended 2026-10-15.* Under the [stop-rule amendment of 2026-10-15](../proposals/registered/eisv-outcome-grounding-stop-rule-v0.md#amendment-2026-10-15-data-boundary-at-the-first-instrument-change), that read's data
boundary ends at the first deployed change to the live EISV update path, if one
lands before 2026-12-01, and the read is described as amended after interim
exposure, not as an untouched confirmatory read.

*Result 2026-11-03.* The registered read ran on 2026-11-03 under the run-date
amendment. Its registered fixture rule removed 4,649 of the 4,876 trusted
outcomes in the window as test traffic. The read therefore did not test EISV,
and it **closed for insufficient eligible evidence** (29 and 28 bad clusters
against 150). The scientific inference is `INCONCLUSIVE`. This claim therefore stays
**untested, not negative** under the registered protocol. The pre-declared
corrected-rule sensitivity run, which has no authority, restores the data
(4,874 rows and 449 bad clusters before T). It finds no detectable rework-prediction lift
over the previous-outcome baseline (selective p 0.858 and 0.828), and a
slightly higher Brier error than the baseline (Brier improvement −0.0012 and −0.0007). Its
inference is `INCONCLUSIVE`, not refuted. Reopening requires a new premise: a different
label channel or measurement process. See the
[result](../proposals/registered/eisv-outcome-grounding-stop-rule-v0.md#result-2026-11-03).

**5. "Bounded and mean-reverting, not a random walk"** → **partly TRUE BY
CONSTRUCTION.** E/I/S are hard-clipped in `src/behavioral_state.py` and S is
floored in `src/behavioral_sensor.py`, so boundedness is not a finding. Do not
cite it as one.

**Measurement note for any future work.** `src/behavioral_state.py` persists
`raw_obs` as `round(v, 4)`. Post-cutoff, for Sentinel, Vigil and Watcher the
median one-step change is **exactly zero** at that resolution, with 70–89% of
consecutive steps inside a single quantization step (Lumen 2.4%). Separately,
`VR_HORIZON` and the drift-veto blocks are counted in **rows, not events**, so
for a sticky agent a 24-row horizon can span fewer event-advances than the
10-event feature window that horizon was raised to clear. Any future measurement
work starts with resolution and event-locking, not with a new statistic.

### Trajectory identity — same discipline, different instrument

Added 2026-07-30. `TrajectorySignature.similarity()` and its `lineage_similarity`
consumer are a *different* instrument from behavioural EISV, but they are audited
under this contract because they make the same shape of claim and drifted the same
way. Population counts below are from `core.identities`: **427** identities carry a
`trajectory_genesis`, **364** carry both genesis and current, **275** carry
`attractor.covariance` on both, and **253** of those also carry a non-null stored
`trust_tier.lineage_similarity` (substrate-earned tiers store `None`, which is why
the two figures differ — they are not inconsistent).

Audited bytes are live bytes: `src/trajectory_identity.py` is md5
`279fa9c46623343df78b7efa4e703811` in both this repo and the deploy checkout
(verified 2026-08-06; the earlier `ab5bf17…` anchor matched the 07-24 bytes — the
delta is **#1411 + #1421**, not #1421 alone). A third checkout,
`unitares-orchestrator`, holds a stale 960-line copy (`817d665a…`,
pre-`_DRIFT_EMIT_DELTA`) that serves no traffic — do not cite line numbers from it.

**6. The six-component model measures six things** → **IMPLEMENTATION MISMATCH.**
`src/behavioral_trajectory.py:40-44` assigns `homeostatic.set_point =
attractor.center`, `basin_shape = attractor.covariance` and `recovery_tau =
recovery.tau_estimate` — η is α and ρ restated. `_compute_beliefs` and
`_compute_attractor` both reduce to the EISV window mean, so β aliases α too.
Live: `attractor.center == homeostatic.set_point` in **338/427**,
`attractor.covariance == homeostatic.basin_shape` **338/427**,
`beliefs.values == attractor.center` **421/427**. η's set-point Bhattacharyya is
the numerically identical call to component α. The six weighted terms run on
about two distinct quantities.

**7. Π (preferences) contributes** → **PATH BOUND.** The producer
emits `preferences` as `{decision_bias, task_type_distribution}`; the consumer
requires `preferences["vector"]`. Live: **0 of 427** genesis and **0 of 364**
current signatures carry a `vector` key, so the branch never fires and its 0.15
renormalizes away. Total live weight is 0.85, not 1.0 — every threshold
comparison is against a renormalized sum.

**8. ρ (recovery) contributes** → **PATH BOUND.** ρ is
`exp(-|ln(tau1/tau2)|)`, which is exactly 1.0 whenever tau is shared. Live: tau
identical genesis↔current in **359/364** pairs, and `3.0` in **421/427** genesis
signatures. ρ is 0.20 of unconditional free credit. δ (relational) is weaker but
similar — identical in 237/364 — so call δ degenerate, not constant.

**9. α (attractor) discriminates** → **PATH BOUND** for the
covariance-bearing population. The covariance is eps-regularized **twice**: the
producer adds `1e-6` to the diagonal (`src/behavioral_trajectory.py:176`) and
`bhattacharyya_similarity` adds `eps=1e-6` again
(`src/trajectory_identity.py:67-73`). That puts the σ floor at 1e-3 while real
genesis↔current centre drift is 0.0065–0.023. Sweep: similarity 0.785 at euclid
2e-3, 3e-11 at 2e-2, exactly 0 at ≥0.1. So α is 0.25 of always-zero, and with ρ+δ
free credit the composite collapses to a constant:

| agent | observations | `similarity()` |
|---|---|---|
| Lumen | 135,416 | 0.632819 |
| Sentinel | 24,297 | 0.633565 |
| Watcher | 7,411 | 0.634505 |
| Vigil | 4,538 | 0.635000 |
| Chronicler | 89 | 0.642313 |

A **0.0095 spread across a 1,520× range in observation count**, all within 0.007
of the theoretical α-saturated ceiling 0.6353. Two consequences. First, the
`is_anomaly` cut of 0.6 sits **below the metric's own floor**, so the detector
cannot fire for that population. Second, the tier gates (lineage > 0.70 for
tier 2, > 0.80 for tier 3) are unreachable on this path; `resolve_trust_tier`'s
substrate-earned route and `stabilize_demoted_tier` are what actually hold
resident tiers up.

Scope this correctly: the metric is **not** inverted with respect to drift.
Spearman over the 253 scorable identities gives lineage↔real-centre-drift
**−0.856** (correct sign), lineage↔covariance-magnitude **+0.32**, and
covariance↔drift **−0.04**. The honest claim is that stored covariance *width*
shifts the score at fixed drift — an artifact of serialization, not an inversion.
Banded by `covariance[0][0]`, mean lineage rises 0.7794 → 0.8557 → 0.9403 →
0.9930 while mean real drift stays flat.

*Amendment to rows 8 and 9 (2026-10-15): both components read ODE histories.*
When the check-in path synthesizes a signature it passes
`monitor.state.E_history`, `I_history`, `S_history`, `V_history` and
`coherence_history` (`src/mcp_handlers/updates/enrichments.py:909-920`). Those
histories are appended from the ODE state (`src/governance_monitor.py:830-834`;
`GovernanceState.E` is `unitaires_state.E`), not from behavioral EISV. The
producer's diagonal `1e-6` now sits at `src/behavioral_trajectory.py:269`;
`bhattacharyya_similarity` still adds its own, so the double regularization
stands. Read 2026-10-15 from non-synthetic `core.agent_state` rows, split by
persisted `sensor_eisv_source`:

- **α.** Over 20-row windows (the attractor window,
  `src/behavioral_trajectory.py:218-225`) in the seven days to 2026-10-15, the
  per-dimension ODE variance p50 for the physical source (1 identity, 3,221
  windows) is 4e-9 for E, I and V and 7e-8 for S, far below the `1e-6`
  regularizer, so eps alone sets that covariance and removing one of the two
  eps terms would not widen it. For behavioral sources (29 identities, 3,020
  windows) the p50 runs from 1.0e-6 (V) to 4.2e-5 (S), the same order as eps:
  the regularizer is not the only thing keeping that covariance narrow. This
  read did not recompute α itself.
- **ρ.** `_compute_recovery` counts a dip only when coherence stays below 0.46
  for two steps (`src/behavioral_trajectory.py:282-283`). Over the 30 days to
  2026-10-15 the minimum persisted coherence was 0.4721 for the physical source
  (n=13,913, 1 identity, p50 0.4727), 0.4785 for behavioral sources (n=20,118,
  367 identities, p50 0.4858) and 0.4786 for untagged rows (n=1,971); no row
  fell below 0.46. No dip can register, so tau takes its 3.0 default
  (`:306`), which is the mechanism behind row 8's 421 of 427.

*Corrected 2026-11-29 (row 55).* Double eps is not why α collapses: removing
it moves median lineage 0.961 → 0.957 and no trajectory-only tier. The cause is
the input: α is built from a narrow ODE window (largest per-axis σ 0.001–0.048
over the 18 mature pairs) compared across the instrument changes that moved
ODE S and I, by up to 238 window σ. The table above describes that, not an eps effect.

**10. `lineage_similarity` is telemetry-only** → **IMPLEMENTATION MISMATCH.** It is on the hot
check-in path and it moves two live quantities. The entry point is
`@enrichment(order=170)` in `src/mcp_handlers/updates/enrichments.py:750-789`,
which *synthesizes* a signature via `compute_behavioral_trajectory` for any agent
with `update_count >= 10` that did not supply one, then calls
`update_current_signature` → `similarity()` at `:818`. Its imports are
function-local, so a top-of-file grep for callers finds nothing — that absence is
not evidence of dormancy. Then:

- `enrichments.py:878-905` rewrites the agent-visible `metrics.risk_score`:
  **+0.15** on anomaly, **+0.05** at tier ≤ 1, **−0.05** at tier 3. With 324/364
  identities at tier 1, the +0.05 is close to universal.
- `middleware/trajectory_step.py:19-27` sets `trajectory_confidence =
  min(coherence_sim, lineage_sim)`, which reaches
  `updates/phases.py:174-181`, where it adds `0.2 × confidence` to the
  identity-assurance score and upgrades `weak → medium` at ≥ 0.7. That upgrade
  **exempts the caller from the confidence clamp** at `phases.py:782-786`, whose
  stated purpose is that low-assurance identity should not drive high-confidence
  updates. `require_strong_identity` (`phases.py:434`) is *not* reachable this
  way — the upgrade stops at medium.

**11. Drift alerting has discriminated anything** → **DEPLOYMENT SNAPSHOT: NO
DISCRIMINATION OBSERVED.**
`audit.events` holds 1,891 `trajectory_drift` events from **4 agent_ids ever**,
max firing similarity 0.5995. **1,746 of them are Lumen alone**, pinned at
0.1224–0.1260:

| week | events | lineage range | agents |
|---|---|---|---|
| 2026-04-13 | 4 | 0.3941–0.4570 | 3 |
| 2026-04-27 | 32 | 0.5728–0.5995 | 1 |
| 2026-05-18 | 21 | 0.5745–0.5982 | 1 |
| 2026-06-08 | 88 | 0.5728–0.5992 | 1 |
| 2026-07-06 | 1,402 | 0.1231–0.1260 | 1 |
| 2026-07-20 | 344 | 0.1224–0.1237 | 1 |

The step change coincides with the Elixir broker cutover, which changed Lumen's
check-in producer. The last event is stamped `2026-07-24 12:36:11.494893-06` and
the stored genesis `computed_at` is `2026-07-24T18:36:11.493914Z` — the same
instant to the millisecond. **The alarm was silenced by rewriting the baseline,
not by the drift resolving**, and the documented rebaseline-on-cutover step ran
15 days after it was due while a 1,402-event week went unread. No
`trajectory_drift_resolved` event has ever been emitted; the resolve branch
requires `metadata['trajectory_drift_emit']`, which only the later throttle code
writes, and the throttle landed after this drift had already cleared.

*Amendment (2026-08-06): the anchors moved; the descriptive mechanism finding
stands, but it does not establish a refutation of individuality.*
`audit.events` now holds **204** `trajectory_drift_resolved` events — a
2026-07-30/31 tombstone-bug flood stopped by #1421, not discrimination — and the
drift did not end on 07-24: **16** further `trajectory_drift` events span
2026-07-30→08-05, all Lumen (trust_tier 3), at lineage 0.089–0.414, each flipping
Lumen's risk adjustment −0.05 → +0.15 via the elif chain at
`enrichments.py:879-887` (telemetry/advice only). The resolve-branch sentence
above describes pre-#1421 code.

**12. Lumen's Pi-side lineage is a six-component signature** → **IMPLEMENTATION
MISMATCH.** `anima-mcp` runs the same maths (same six weights, same
eps-regularized Bhattacharyya, same `exp(-dist*2)` fallback) but its genesis,
frozen `2026-02-22T09:03:34`, was written on a path without numpy:
`preferences: {}`, `relational: {}`, `homeostatic: null`,
`recovery.tau_estimate: null`, `beliefs.values` 11-dim against a current 13-dim
(so cosine returns `None` on length mismatch), and `attractor` carrying
`variance` plus `_note: "Full covariance requires numpy"` instead of
`covariance`. Five of six components drop; α survives at weight 0.25 renormalized
to 1.0, and the missing covariance forces the fallback. Read live 2026-07-30:

```
euclid(current centre, genesis centre) = 0.242892
exp(-2 * 0.242892)                     = 0.615214   <- this IS lineage_similarity
real per-dim sigma                     = 0.0262  ->  drift = 9.26 sigma
```

Lumen's trajectory identity is one scalar: `exp(-2 × euclidean distance between
two 4-dim ANIMA means)`. The same payload simultaneously reports
`identity_status: "stable"`. The value has no behavioural effect on the Pi
(display and report only), and the governance-side path for it is dormant — but
no statement that Lumen's identity is verified by a six-component trajectory
signature is true. Note the failure modes are **inverse**, not shared: on the Pi
tau is volatile rather than constant, so ρ injects spurious *dissimilarity* where
governance-side ρ is free credit. Do not port findings 6–9 to the Pi verbatim.

**Latent exposure, narrow but real.** `resolve_trust_tier` swallows every
exception (`src/identity/trust_tier_routing.py:194-200`) and falls through to
`compute_trust_tier`. At the saturated floor, `lineage_low = similarity < 0.7` is
permanently true, which disarms the second guard in `store_genesis_signature`, so
any identity that lands at tier ≤ 1 has its genesis Σ₀ overwritten on the next
check-in. Running `compute_trust_tier` against live metadata for all 26 tier-2/3
identities: **1 of 26** is exposed — Chronicler, at 89 observations and
`identity_confidence` 0.4249, just under the 0.45 `stabilize_demoted_tier`
threshold that protects the others. The residents all compute to tier 2 and are
safe. This is an automatic Σ₀ overwrite, which is what the standing "do not edit
Σ₀ or tier by hand" rule exists to prevent; it wants an operator decision, not a
quiet patch.

*Amendment (2026-08-06): the operator decision was answered, one day after this
entry.* #1423 (2026-07-31) rewrote exactly the cited `except` block: it now
preserves the stored tier ("Fail SAFE, not down…") and falls through to
`compute_trust_tier` only when no stored tier dict exists — verified in-tree at
`src/identity/trust_tier_routing.py:199-231`. #1411 applied the same fail-up
pattern at the call site in `update_current_signature`. Together they close the
exception-path Σ₀ overwrite for every identity carrying a stored tier dict,
including Chronicler (which carries `{tier 3, substrate_earned}`). Residual scope:
identities with no stored tier dict at all.

**Cross-repo reconciliation.** The trajectory-identity paper's Appendix A states
that the cited reference implementation "uses the five informationally-independent
weights (0.18, 0.18, 0.30, 0.22, 0.12) … and η is exposed as a derived view rather
than included in the weighted sum." `anima-mcp/src/anima_mcp/trajectory.py:395-399`
appends η with `weights.append(0.15)` inside the same weighted sum, and the other
weights are 0.15/0.15/0.25/0.20/0.10. The paper is archived with a DOI and the
repo is public, so this is checkable by any reader in one file open. Finding 6
makes it more than version skew: the double-count the paper says was removed is
the one live data confirms is present.

**Do not, each verified unsafe or laundering.**

- **Do not lower the 0.6 anomaly cut to make the detector fire.** The ~0.633 floor
  is the eps artifact; moving the threshold to meet it calibrates against a bug.
- **Do not widen eps or the covariance floor to un-saturate α.** Score already
  rises with covariance width at flat real drift, so widening buys a higher score
  for less continuity.
- **Do not promote the Pi's genesis `variance` list to a diagonal covariance
  matrix.** It reads as a three-line repair and flips Lumen from passing to hard
  failing, because with the Pi's real covariance the Bhattacharyya branch has a
  usable window about 1σ wide against a live 9.26σ drift.
- **Do not re-freeze or delete a genesis to raise a low score,** and do not run
  the rebaseline script as a general remedy. It is correct only for an
  operator-attested client cutover; anywhere else it converts an unexplained
  divergence into a clean baseline and returns a green number, which is what
  happened on 2026-07-24.
- **Do not add a `vector` key to stored preferences to revive Π** without first
  checking it is not another copy of `attractor.center`. Every component added so
  far turned out to be a re-serialization of the same 4-vector.
- **Do not build a reject or pause on `lineage_similarity`.** At a floor above the
  cut it would be inert for most of the fleet and arbitrary for the rest.
- **Do not cite trajectory identity as validated or discriminating** on any
  surface, and do not describe governance-side and Pi-side as sharing a failure
  mode.

### Core governance math — 2026-08-06 wave

Added 2026-08-06 from a 13-agent adversarial audit (6 surface auditors + 6
adversarial verifiers + synthesis), pinned to `origin/master` e1743d49; 44
findings entered verification, 39 CONFIRMED / 5 WEAKENED-to-corrected-scope / 0
refuted. This wave covers the surfaces rows 1–12 did not: the behavioural
sensor→verdict circle, the phi/ODE dynamics, the calibration stack, AdaptiveGovernor/
CIRS, and ΔEta/ethical-drift. Full working notes with every query and output live at
`~/.unitares/analysis/eisv-core-math-audit-2026-08-06.md`. Same discipline as above:
each row cites mechanism to line, and live counts were reproduced by an independent
verifier agent. WEAKENED findings appear at the verifier's corrected scope, never
the original overclaim.

**13. "Behavioral EISV is observation-first — no ODE"** → **IMPLEMENTATION
MISMATCH.** The banner at `src/governance_monitor.py:1157` says so; the
observations passed under it are substantially the ODE's own state: 25–30% of E is
mean C(V_ODE) (`src/behavioral_sensor.py:117,120`), 30–40% of I is the C(V) trend
(`:147,149`), 35% of S is regime instability (`:187`, one indirection via
`src/monitor_regime.py:33-44`), and V is 100% ODE E/I history slopes (`:205-223`);
the source histories are properties of `unitaires_state`
(`governance_state.py:77-91`, `governance_monitor.py:703-713`). These observations
drive the per-agent Welford z-scores whose verdict/risk is returned outright at
confidence ≥ 0.3 (`governance_monitor.py:1194,1306-1317`), and the same ODE-derived
dict is injected back into the ODE as a default-ON spring (`phases.py:961-982`;
`parameters.py:182-185`; `dynamics.py:173-180`; live plist:
`UNITARES_SENSOR_COUPLING=behavioral_only`). The contaminant is the agent's own
time-varying trajectory — it does **not** wash out of per-agent z-scores the way
row 2's fleet-common additive term washes out of a rank statistic. While the spring
is ON, `eisv_divergence` telemetry measures a sprung pair, so "the divergence is
small" is not evidence the split is honest. Direction B alone is disclosed in
`parameters.py`'s docstring; the composite circle is what this row records.

*Amendment (2026-10-15): two V producers.* The V statement above describes the
sensor's `_compute_V` (`src/behavioral_sensor.py:1015-1060`): 0.6 × the E−I
slope difference plus 0.4 × the E−I level gap over the last ten ODE E/I history
values. That value reaches only the ODE, as the spring input. The primary V
that agents read and the assessment scores is the EMA of E_obs − I_obs
(`src/behavioral_state.py`, `_raw_valence`; `docs/EISV_COMPUTATION.md` Step 2).
It carries ODE content only through the E and I observations, via the terms
listed above.

**14. "Post-warmup enforcement can escalate on check-in content"** → **PATH
BOUND.** For a baselined agent under default flags, the only risk components
content can move sum to 0.45 (high_S 0.20 + adversarial_rho 0.15 + high_CE 0.10,
`src/behavioral_assessment.py:313-364`), below the 0.60 high-risk cut (`:46,203-208`);
low_E/low_I (0.60 of weight) are basin-gated to 0 and pinned by inputs the agent
cannot degrade in-session, and `resolve_verdict_risk` (`governance_monitor.py:63-64`)
discards phi risk from the 3rd update on. CIRS beta_high=0.7 is equally unreachable.
Live 30d **verdicts**: safe 17,788 / caution 10 / high-risk 1 — the lone high-risk
was the **phi-owned cold-start path (updates 1–2)**, not the behavioral
fixed-threshold path (corrected by the wave-2 audit: `bootstrapping` spans updates
1–9 but verdict authority flips to behavioral at update 3; the 08-02 firing was that
agent's check-in 2, and the simultaneous behavioral read scored safe/0.1733 and was
discarded — see rows 25, 28, 43). This is the code reason an earlier severe
synthetic injection topped out at caution. The trade is partly deliberate (#1133
removed phi over-flagging); the unrecorded consequence is that the replacement
composite cannot see self-attested severity at all. Existing disabled mitigation:
`VERIFICATION_FLOOR_ENABLED` (`governance_config.py:410`). **Delivery caveat (row
24): that high-risk verdict was recorded as `pause` and delivered as `proceed` —
the verdict count above is not a delivered-enforcement count.**

**15. "Calibration error is consumed agent-scoped, or at worst as row 2's
rank-immune additive term"** → **IMPLEMENTATION MISMATCH.** The row-2 agent-blind
singleton has two further live consumers, both on threshold (not rank) surfaces,
so row 2's attenuation does not transfer. (a) `noise_S`: max-over-bins
`0.2·overconfidence·sample_weight` (`governance_monitor.py:643-657`) enters every
agent's dS/dt (`:676`; `dynamics.py:156-162`) — max rest-shift 0.2/μ = 0.4,
exceeding every per-class setpoint sigma (0.0988–0.2626), invalidating the 0.091
offset measured at noise=0, using the strategic channel that `calibration.py:570-583`
demotes to advisory and `monitor_drift.py:36-39` refuses. (b) ΔEta: the worst
overconfident tactical bin becomes every agent's `calibration_deviation`
(`monitor_drift.py:40-45,70`; `ethical_drift.py:~351`), entering drift norm,
behavioral S (0.40 weight ×1.5), d_eta_sq, and the ‖ΔEta‖ > 0.7 ×3 auto-dialectic
trigger. Live at audit time: bin 0.9–1.0 count=72, conf 0.9914, accuracy 0.75 →
noise_S penalty 0.0483 and calibration_deviation 0.2414, fleet-wide, per tick.
Scope honestly: the live cal_I source remains `get_mean_calibration_error` as row 2
records (the drift-deviation cal_I branch is fallback-only), and the ΔEta path
carries warmup dampening and exploration ×0.3 attenuation.

**16. "The coherence gates can fire on the deployed signal"** → **PATH BOUND**
for the deployed V range (roadmap §4d/§9 asserted deadness; this row
supplies the arithmetic and the live-population proof). Every enforcement gate
(`monitor_decision.py:97,139`; `cirs.py:311` tau_low 0.3; basin bounds
`governance_config.py:70,78`; `health_thresholds.py:59`;
`governance_state.py:419-421`) reads legacy C(V)=0.5(1+tanh(V)), C1 pinned 1.0 at
all five Theta sites; firing requires V ≤ −0.203 / ≤ −0.424 / ≥ +0.203, while live
ODE V spans [−0.0894, −0.0030] (n=227) — C(V) affine, image ≈ [0.455, 0.499]. Live:
0 of 68,374 recorded states in [0.6, 1.0); zero coherence-triggered pauses or CIRS
coherence-floor blocks in `audit.events` ever. Consequence: risk_score and
void_active carry the entire decision; the manifold swap runs after gating and is
APPLY-off.

**17. "`metrics['stability']` is per-agent Lyapunov verification of the deployed
dynamics"** → **IMPLEMENTATION MISMATCH**, on both counts.
`approximate_stability_check` (`research.py:22,39-40`) evaluates DEFAULT_PARAMS
(γ_I 0.25) at a drift-free equilibrium where its only per-agent input (eta1)
multiplies ‖Δη‖²=0; with live C1=1.0 the output is the constant `{stable: true,
alpha_estimate: 0.101128}` for every agent, while the deployed system
(`get_active_params()`, γ_I 0.169; s_setpoint ON but absent from
`compute_equilibrium`) has contraction 0.042941 — reported rate 2.355× the deployed
one. Each cache miss re-runs a 4000-step relaxation per agent per 5 min to cache a
constant. Telemetry-only; `runtime_queries.py:274` masks only the
pre-first-check-in case.

**18. "AdaptiveGovernor owns threshold management"** → **PATH BOUND**
as enforcement. hard_block reads only the static tau_floor=0.25/beta_ceiling=0.80
(`adaptive_governor.py:411-414`), never crossed live (0 of 17,800 30d rows with
risk > 0.80; min coherence 0.4801); `soft_dampen` is not in the v2 vocabulary so
`monitor_decision.py:152` is unreachable with the flag hardcoded
(`governance_config.py:396`); the governor's verdict labels are dropped for the
phi/behavioral verdict. The "per-agent" adaptation saturates fleet-identically —
445/445 live snapshots at tau=0.2519/beta=0.799 — and the OI resonance channel is
arithmetically dead (|oi| ≤ 1.4 < 2.5, `:452-483`; all 241 live resonance events
fired on 'flips', max |oi| exactly 0.7000). CIRS v2 also silently removed
oscillation's ability to block (legacy resonant→hard_block dead behind the flag).

**19. "The I residual is scored against the agent's own sigma"** → **DEPLOYMENT
SNAPSHOT: SHARED FLOOR DOMINATES I.** `z_score` takes max(std, 0.05) (`agent_behavioral_baseline.py:52-66`;
floor passed at `behavioral_state.py:316-326`); with alpha_I=0.08 uniform across
all 72 baselined agents, the I-series variance collapses below the floor for **69
of 72** (S 33/72, E 8/72, V 9/72). The module's own comment calls the floor
"SECONDARY … defense-in-depth"; empirically it is the primary I denominator — a
fixed absolute threshold shared by 96% of the fleet, masked today only by the basin
gate. This completes row 2 on the residual side: I's level is majority fleet-common
*and* its residual scale is fleet-common.

**20. Row-2 open question (a): "are E and S also fleet-common?"** → **DEPLOYMENT
SNAPSHOT: E MAJORITY-DEGENERATE; S VARIES** (a different mechanism than row 2).
No agent-blind API feeds E or S — every input is
agent-keyed — but E's live terms are pinned: decision_e saturated ~1.0 (96.1%
approve of the governor's own verdicts), coh_e 0.578±0.006 (56 agents' coherence
means span 0.4829–0.4983), outcome_e near-constant and 85% self-referential;
cross-agent contrast survives only in the minority cal_e/tool/continuity terms
(weights `behavioral_sensor.py:116-120`). S's inputs genuinely vary (regime
distribution 9,831/5,752/1,823; weights `:187`). Consequence worth recording with
row 14: individuality and escalation share one bottleneck — an agent can move
neither its own E nor its own risk much.

**21. "ΔEta's Consistency pillar is measured"** → **PATH BOUND.**
`stability_deviation = 1.0 − decision_consistency` (`ethical_drift.py:369`), but the
only runtime caller passes `decision=None` (`monitor_drift.py:90`) so the 0.8
dataclass default is permanent: live, 1,037/1,037 `core.agent_baselines` rows at
exactly 0.8 with empty `recent_decisions` (407 post-warmup). Every agent's
ethical_drift block reports 0.2 as if measured — a uniform +0.04 in ‖ΔEta‖², a
constant −0.02 Phi offset (telemetry-only post-warmup, verdict-driving pre-warmup),
and a 0.2 head start toward the 0.7 auto-dialectic threshold. Exact for the
governance-computed component, which is now the whole vector: a self-reported
drift is never an input to it. (This entry earlier said self-reports blend 30% over it;
that blend never ran on the MCP path, which passes an array the blend's
list/tuple check rejected, and it was removed in 2026-10.)

**22. "auto_ground_truth grades against exogenous signals"** → **PROVENANCE
MISMATCH.** The gate (`auto_ground_truth.py:207-240`) checks only that
exogenous signals exist; `evaluate_decision_outcome` (`:243-325`) never reads them —
outcome_quality derives from governance lifecycle status (paused/loop_detected →
0.2, archived → 0.95, active → 0.7+bonus) and substitutes governance-computed
coherence for missing confidence (`:268`), while the docstring claims the gate
"prevents self-referential feedback loops." Runs every 6h in the live server
(`background_tasks.py:1773→:38-52`); dedup is broken by construction (`:400` dead
assignment; newest-first `entries[:50]` recount). Footprint today ~5 of 282
strategic-bin rows — live-wired, near-silent, unbounded, and the labels are
semantically inverted (confidence-appropriateness recorded as correctness). The
unfiltered sensor-side twin: `get_recent_outcomes` (`tool_usage.py:195-217`) applies
no `verification_source` filter, so 85% self-referential labels (15,170/17,766 30d
rows) already carry 20% of E and 20% of I on the authoritative verdict path — the
shipped tier map (`outcome_anchors.py`) is imported only by analysis scripts. This
is the groundedness axiom violated on the measurement itself, not just prospectively
on the anchor registry.

**23. "Named residents run on measured per-class S setpoints"** → **IMPLEMENTATION
MISMATCH: DEPLOYMENT CONFIGURATION.** Residents classify as their own label (`class_indicator.py:102-104`);
labels absent from the 5-generic-class dict fall back to the corner tuple
(0.6, 0.7, **0.0**) — not the measured `default` tuple — so `get_s_setpoint`
returns max(0, 0−0.091) = **0.0** (`governance_config.py:976-985,1187-1188`); the
deployment-overlay loader is a silent no-op on any failure (`:1036-1044`). The live
plist declares six residents and `UNITARES_S_SETPOINT=1` but no
`UNITARES_CLASS_CALIBRATION`, and the deploy tree carries identical fallback code —
as-declared, all six residents run at σ=0 now; their observed S rest (7-day means
0.207–0.286, not the σ=0 equilibrium ~0.091) is the behavioral spring + noise_S
(row 15), not the setpoint. Phi detrend degrades atomically, so verdicts are
invariant; the recentring the feature exists for is silently absent for exactly the
agents the individuality design most values.

*Amendment (2026-10-15): the configuration premise is stale; the runtime
consequence is unverified.* The live gov-MCP plist now sets
`UNITARES_CLASS_CALIBRATION` to a deployment-local overlay
(`~/.unitares/class-calibration.json`). Its `healthy_operating_point` and
`delta_norm_max` sections carry an entry for six resident labels (Lumen,
Sentinel, Watcher, Vigil, Steward, Chronicler; Steward is retired), and each
entry has the shape the loader expects. "No `UNITARES_CLASS_CALIBRATION`" above
no longer holds. Whether the overlay loads in the running process, and so
whether residents now rest at a non-zero σ, was not read. The loader is
fail-soft: it skips an unreadable file, section or entry, logs a WARNING naming
it, and applies the rest (`config/governance_config.py`,
`_apply_class_calibration_overlay`, #2309). No such warning appears
in the deployment's current server logs, which is consistent with a clean load
but is not a read of σ. Treat the σ=0 statement above as unconfirmed, not
current. Row 51 records a separate path to σ=0 for agents that resolve to no
class.

**Amendment to rows 9–10** (from the same wave): the `coherence_sim` in
`min(coherence_sim, lineage_sim)` is the same `similarity()` instrument against the
hot-path-refreshed `trajectory_current` (`trajectory_identity.py:1010-1016,577,600`),
quasi-binary across the row-9 eps cliff — so for any genesis-drifted identity the
min() is pinned by lineage_sim ≈ 0.633 < 0.7 permanently, and the weak→medium
assurance upgrade (and its confidence-clamp exemption) is reachable essentially only
while genesis≈current, i.e. granted preferentially to the youngest identities and
permanently denied to established ones. This "coherence" is unrelated to the metrics
coherence in row 16 (a naming collision worth flagging). Do not lower the 0.7 bar —
it would calibrate against the row-9 eps artifact.

**Do not (core-math wave), each verified unsafe or laundering.**

- **Do not cite `governance_monitor.py:1167-1183` as the live sensor wiring** — it
  is a divergent fallback twin (passes agent-local `calibration_deviation` where the
  live path passes the fleet-common row-2 scalar, and reads current-cycle values
  where the live path reads the prior check-in's drift/continuity vectors).
- **Do not silently "fix" the pause-scores-0.5 bug** (`behavioral_sensor.py:65-70`;
  the five pause sub_actions miss `_DECISION_SCORES` and score 0.5, same as
  'revise'). Scoring pauses at 0.0 would *strengthen* a pause→low_E→pause
  self-referential spiral — this wants a deliberate decision, not a patch.
- **Do not loosen the Phase-5 auto-emit calibration gate** (`phases.py:~1962-1966`,
  evidence_weight ≥ 0.65). Its unreachability is accidentally protective: it is the
  only path that would train calibration from keyword self-reports, and it is dead.
- **Do not treat `metrics['stability']`, `drift_forecast.eisv_projection`, or
  `approximate_stability_check` as describing the deployed dynamics** — all three
  integrate the pre-#1133 setpoint-free equilibrium (row 17) and forecast S decaying
  toward ~0.091 against a live fleet S mean 0.277.
- **Do not read the roadmap §6 status table as current** — it is stale on 4 of 5
  rows against master defaults (the setpoint/Φ moves are the live default since
  #1133, not dormant); the same stale posture is echoed in comments at
  `governance_config.py:1094-1108` and `dynamics.py:123-124`.

### Bootstrapping / phi path — 2026-08-06 wave 2

Added 2026-08-06 from a 5-surface adversarial audit of the phi/bootstrapping
fixed-threshold verdict path — the surface the wave-1 findings identified as the
de-facto live enforcement layer (post-warmup, coherence gates cannot fire, CIRS
bounds never cross, behavioral risk ceils at 0.45). Same workflow shape and
pinned tree (e1743d49); 24 findings CONFIRMED/WEAKENED, 0 refuted whole. Full
working notes with every query and output:
`~/.unitares/analysis/eisv-bootstrap-phi-audit-2026-08-06.md`. (One auditor, the
void/V-pause surface, died on a mid-response API error; its territory — whether
`void_pause` reaches delivery — was covered by the action-reconciliation surface,
rows 40 and 24, and by wave-1 row 16.)

**Historical headline (2026-08-06 snapshot; superseded 2026-08-10): UNITARES had
shown no recent governed enforcement delivery and behaved predominantly as an
*advisory* layer.** Three facts composed that snapshot. (1) The phi cold-start path
is the *modal* regime, not a fallback: 86% of identities never reach update 3, and
only ~12% of the recently-active fleet is governed by the self-relative behavioral
machinery the public math leads with (row 26). (2) In that window the verdict
measures caller self-report, not server-derived behavior — every drift input is
zeroed at update 1 and ×0.2 at update 2, velocity is 0.0, behavioral assessment is
discarded below confidence 0.3, and the keyword-risk channel is weighted 0.0; in
the one live firing, `|derived_cx − self_cx|` carried 99.2% of the norm (row 25).
(3) Even when a pause fires it is usually not delivered: a cadence gate built for
laptop sleep-wake (`gap_suppress`) downgraded 195 of 218 recorded pauses (89.4%)
to `proceed`, firing at any inter-check-in gap > 150s — median suppressed gap
300.9s, i.e. ordinary 5-minute resident cadence (rows 24, 41). At that audit
cutoff, the last verified delivery was 2026-06-28T23:25:49Z and the only
post-#1133 deliveries were two integration-test fixtures (row 27). This is a gap
between *produced verdicts* and *delivered actions*, and between the population the
math targets and the one it reaches — not a claim the design is unsound or the math
wrong. The audit record itself is complete and honest (`gap_suppressed=true` and
paired suppression events are all present; this audit reconstructed everything from
it). **Correction:** a governed fallback-owned `risk_pause` was delivered on
2026-08-09; see the deployed-posture correction and decision record above.

**24.** "A pause verdict is delivered to the agent it is issued against." — **IMPLEMENTATION MISMATCH.** `_maybe_gap_suppress` downgrades ANY pause, `risk_pause` included, whenever `GAP_RECOVERY_CYCLES=2` is armed; arming happens in the same `process_update` whenever `elapsed·(0.1/15.0) > DT_MAX=1.0`, i.e. elapsed >150s. The sibling `_maybe_warmup_structural_suppress` deliberately excludes `risk_pause` as "real signal" — internal inconsistency. The 2026-08-06 snapshot found 195/218 recorded pauses in 90d suppressed (89.4%), with median suppression gap 300.9s. Escape: a first check-in <150s after monitor creation is unarmed. **2026-08-10 correction:** that escape occurred for a governed agent on 2026-08-09, so July/August is no longer 1/1 suppressed; produced and delivered remain separate, but delivery is demonstrably live.

**25.** "In updates 1-2, phi measures the agent's behavior." — **PATH BOUND** for non-self-reporting callers. Warmup ramp `update_count/5` zeroes calibration/coherence/stability at update 1 and scales them ×0.2 at update 2, with `complexity` explicitly exempt (`governance_core/ethical_drift.py:375-381`, comment `:379`); `_last_state_velocity` is provably 0.0 through update 2 by two mechanisms — first-update branch (`src/governance_monitor.py:748,758-759`) and a one-update pipeline lag (drift at `:1149` precedes `update_dynamics` at `:1208`); velocity-risk needs ≥3 history rows (`src/monitor_risk.py:37,95`); behavioral assessment discarded at confidence <0.3 (`:1306`). Surviving verdict inputs are all caller MCP args (`src/mcp_handlers/updates/phases.py:733,753,792,795`): `complexity` (via `|derived−self|`), `ethical_drift` (blend fixed 0.3 post-dampening, `src/monitor_drift.py:102-113`, phi ceiling ≈0.053 = caution only), `task_type` (−0.08 risk, floor 0.45, `src/monitor_phi.py:63-73`), `sensor_eisv`. Live: 1 firing ever (2026-08-02, agent 3568f987) with divergence 0.6708 = **99.2% of norm²**, `self_cx=0.9` vs `derived_cx=0.2292`; simultaneous behavioral read `safe`/0.1733 discarded. Evasion: echo the derived value → divergence 0; omitting `complexity` yields |derived−0.5| ≤ 0.5 (phi penalty ≤0.125, cannot reach high-risk) because `phases.py:733-737` coerces None→0.5, making the `continuity.py:163` None-branch dead on the live MCP path.

**26.** "The phi cold-start path is a fallback; the self-relative behavioral machinery governs the fleet." — **DEPLOYMENT SNAPSHOT**. At the 2026-08-06 audit cutoff, only 13.9% of identities with state rows had ever reached update 3, 6.7% reached behavioral confidence 1.0, 2.6% were `is_baselined`, and 2.1% reported phase `baselined`; 83.3% had no more than two rows (median 1). Among recently active identities, 11.6% were self-relative. High-risk verdicts were concentrated differently across the first-two-update and later cohorts; crosser latency was roughly nine minutes at the median and under two hours at p90, depending on the persisted-row or behavioral-update definition. Caveat: pre-#545 rows lack the blob, undercounting old-agent maturity; the row-count proxy bounds the gap (83% vs 86%). Regenerate the deployment query before citing a population count.

**27.** "Enforcement is currently protecting the fleet." — **UNTESTED as a protection claim; delivery path EARNED.** The 2026-08-06 snapshot counted 21 delivered pauses through 2026-06-28 and no recent governed delivery. A governed `lifecycle_paused` event on 2026-08-09 superseded that dated recency statement at behavioral confidence 0.1. The event proves the circuit breaker can actuate; it does not show prevention, benefit, or correctness. The next observation did not repeat the pause, which motivates prospective shadow measurement rather than a retrospective false-positive label.

**28.** "The 2026-08-02 high-risk verdict demonstrates the enforcement path working live." — **EVENT RECONCILED: VERDICT RECORDED, DELIVERY SUPPRESSED.** `log_auto_attest` (`src/governance_monitor.py:1368`) runs before the suppression mutation (`:1425`), with `gap_suppression_pending` pre-flagged at `:1354-1357`, so the row truthfully records `pause` while the agent received `proceed`. Live: auto_attest 2026-08-02 00:46:44.964359-06, agent 3568f987 (`codex_3568f987`, purpose `implementation`, `{ephemeral}`, still `active`), `decision='pause'`, `gap_suppressed='true'`, risk 0.7939818286979232; paired `attest_gap_suppressed` at .964589, `original_reason='UNITARES high-risk verdict (risk_score=0.79)…'`, `elapsed_seconds=2894.5`, `cycles_remaining=1`; zero `lifecycle 'paused'` records for this agent. Amends row 14: the verdict fired, the enforcement did not.

**29.** "Content severity influences the pre-warmup verdict." — **PATH BOUND AS DEPLOYED**, at semantic scope. `RISK_TRADITIONAL_WEIGHT = 0.0` (`config/governance_config.py:375-376`, "keyword blocklist preserved but zeroed"; applied `src/monitor_risk.py:90-91`); the escalate-only verification floor whose comment names "the sub-warmup hole where a confessed-sabotage check-in scores like a clean refactor" (`src/governance_monitor.py:1319-1335`) is gated at `:1329` on `VERIFICATION_FLOOR_ENABLED`, default `'false'` (`config:410` — a disabled-by-default review gate, already noted in row 14 as a disabled mitigation). New live evidence: `GOVERNANCE_VERIFICATION_FLOOR` is absent from the live `com.unitares.governance-mcp.plist` (48 EnvironmentVariables keys enumerated; `UNITARES_PHI_TELEMETRY_ONLY=1`, `UNITARES_S_SETPOINT=1` present) and from the running service's environment; all 12 audited files md5-identical to the deploy checkout. Correct scope: `response_text` *does* reach the verdict, but only through `derived_complexity`'s structural features (`src/dual_log/continuity.py:65-134`) — a harm confession scores identically to an equally-shaped clean refactor.

**30.** "CIRS `hard_block` is an enforcement tier." — **PATH BOUND AS DEPLOYED** (decision-shadowed, not merely unreachable). `make_decision` consumes only `response_tier=='hard_block'` (`src/monitor_decision.py:82-121`), whose arms are fixed `beta_ceiling=0.80` / `tau_floor=0.25` (`governance_core/adaptive_governor.py:411-414`); `BASIN_LOW_RISK_FLOOR=0.70` (`config:80`) makes any risk>0.80 state low-basin → priority-5 pause, and `COHERENCE_CRITICAL_THRESHOLD=0.40` (> 0.25) → priority-3 pause, so both arms are unconditionally shadowed. In-window, risk>0.80 ⇒ phi<−0.05 ⇒ already `high-risk` → priority-4 `risk_pause` (`:156-187`, `governance_core/scoring.py:69-76`); from update 3, behavioral risk >0.60 is already `high-risk` (`src/behavioral_assessment.py:44-46,203-208`). Legacy `beta_high=0.7` branch dead (`config:396` hardcodes True; `src/monitor_cirs.py:18` needs an import failure). Live: 74 auto_attest rows risk>0.8, all 2026-03…06 (last 2026-06-28), 73/74 already `high-risk`; the 08-02 event missed 0.80 by 0.006 and paused via `risk_pause` instead.

**31.** "`adversarial_rho` grades the severity of adversarial state movement on [−1,1]." — **FORMULA MISMATCH.** ρ = dE·dI/((|dE|+1e-8)(|dI|+1e-8)) (`src/hck_reflexive.py:32-38`) is a magnitude-blind sign product, so any anti-directional wiggle scores ρ≈−1 and awards full weight; the ramp `0.15·min(1,(−0.2−ρ)/0.8)` (`src/behavioral_assessment.py:276-277,353-354`) and the −0.2 trigger are inert. Live (2026-08-06, 75,941 rows carrying the component): 52,907 (69.7%) exactly 0; 23,034 nonzero, 22,587 (98.1%) ≥0.14 (ρ ≤ −0.947); ramp interior (0,0.14) = 447 rows (0.59%) — so "any threshold in (−0.94,0) is equivalent" is *nearly*, not exactly, true. Full weight lands at 0.15 (14,601 rows) or 0.1499 (2,054, an eps artifact). Nonzero rate 42.3% pre-baseline, 29.0% baselined. It is the largest *ungated absolute-mode* component, not the largest content-reachable one (`high_S` = 0.20). *Amendment (2026-10-15):* dE and dI are the ODE's own step changes. `update_dynamics` takes them from `self.state.E` and `self.state.I` before and after the step (`src/governance_monitor.py:869-884`), and `GovernanceState.E`/`.I` return the ODE values (`src/governance_state.py:82-87`). The component scores ODE motion, not the behavioral observations the rest of the assessment reads.

**32.** "Behavioral cautions reflect graded evidence." — **DEPLOYMENT SNAPSHOT**; `adversarial_rho` is the sole crossing margin. Baselined not-safe verdicts = 323 caution + 79 high-risk; 201 cautions have risk ≥0.35 but risk−ar <0.35 with ar>0. Pre-baseline not-safe = **2 of 2**, both ar-margin (agent 9a6681ec, 2026-05-23 23:58 risk 0.3527 and 05-24 00:08 risk 0.3582, ar=0.15, final risk == behavioral risk confirming authority). All 203 margin rows finalized `proceed` — guidance tier only, never a pause. These cautions enter `verdict_history` and are exactly the safe↔caution flips the resonance flip-counter consumes (`src/monitor_cirs.py:23`, `governance_core/adaptive_governor.py:473-478`, threshold 4 / window 10); 241/241 live resonance events fired on `flips`. August nonzero-ar volume: 1,455 rows.

**33.** "Outcome labels feeding the behavioral sensor are externally verified." — **PROVENANCE MISMATCH** on the producer side (amends row 22, which covers the reader/sensor twin). Every resonance tick is persisted as `outcome_type='cirs_resonance'`, `is_bad=True`, `outcome_score=0.0`, `verification_source='server_observation'` (`src/mcp_handlers/updates/phases.py:1703-1727`); `get_recent_outcomes` (`src/db/mixins/tool_usage.py:195-217`) filters neither field and does not even select `verification_source`, feeding `compute_behavioral_sensor_eisv` (`phases.py:948-952`, limit 20 / 24h) where success_rate swings E by up to 0.12 (`src/behavioral_sensor.py:112-117`). Closed loop: verdict flip → server-authored bad label → lower E → higher risk → more flips. Conditional inversion: in a score-homogeneous window (a pure resonance burst) variance is 0 and `consistency_I` evaluates to its **maximum** (`:138-147`); in mixed windows it is depressed toward the 0.3 floor instead. Live: 241 rows, 241/241 trigger `flips`, 12 agents, all `is_bad`, max score 0, last 2026-06-23 — **dormant ~6 weeks, armed** on any ≥4-in-10 flip burst, which row 31's sign flag structurally generates.

**34.** "The in-window enforcement edge is `risk_score >= 0.60`." — **IMPLEMENTATION MISMATCH**; the live edge is `sign(phi)`. `make_decision` pauses on `unitares_verdict=='high-risk'` (`src/monitor_decision.py:156-187`), i.e. phi<0 (`governance_core/scoring.py:69`); a caution verdict returns `guide` at priority 7 (`:224-235`) before `config.make_decision` (`:238`), even though `src/monitor_risk.py:72-77` maps that band to risk 0.3-0.7. The documented tier at `config/governance_config.py:569-571` ("If risk_score < 0.60: PROCEED … Else: PAUSE") is unreachable in-window, as is the `risk_score >= 0.60 → critical` status label (`src/governance_monitor.py:1444-1446`) while the action is `guide`. Live: 2026-08-01 23:58:30 phi=+0.000809159 / risk 0.6959542 → `caution`/`guide`/proceeded, vs 2026-06-16 21:28:59 phi=−0.005429 / risk 0.7108582 → `high-risk`/`risk_pause`. All 11 lifetime in-window high-risk rows have phi<0. `soft_dampen` (`:152`) and the F2 fast-trip (`:255-288`) are risk-valued but yield only guide/caution.

**35.** "‖ΔEta‖² enters phi once." — **FORMULA MISMATCH**, at reduced amplitude. The same drift list is added directly as `−0.5·d²` (`governance_core/scoring.py:63`) and, in the same update *before* phi is read, injected into the ODE as `dS/dt += λ₁·d²` and `dE/dt += γ_E·d²` (`governance_core/dynamics.py:~139-142,~155-158,579`; drift at `src/governance_monitor.py:1149` → `update_dynamics` `:1208` → phi `:1297`). λ₁ is adaptive and hard-clamped to [0.05,0.20] (`governance_core/coherence.py:82-129`; the `lambda1_base=0.3` fallback is unreachable), so net extra drag is ≤0.075·d² and ≈0.038·d² mid-range — **not** the 0.125·d² first claimed — and the `−μ(S−σ)` relaxation partially offsets it in-step. Because `effective_dt = elapsed/150` capped at `DT_MAX`, the integration is maximal on exactly the check-ins whose pauses row 24 suppresses: the amplifier and the disarmer share a trigger. Live: both 08-02 check-ins ran at dt=1.0 (gaps 2116s / 2894.5s); base phi 0.19725 → 0.17988 while grounded S rose 0.2055 → 0.2488.

**36.** "The S-setpoint recenter leaves verdict/risk invariant." — **EARNED at rest; IMPLEMENTATION MISMATCH in the cold-start window.** `src/monitor_setpoint.py:15-23,53-61` asserts invariance under the attractor move; the detrend is ungated by warmup on the hot path (`src/monitor_phi.py:26-28`) while the phi window evaluates at bootstrap S=0.2 (`governance_core/dynamics.py:70`), never the legacy rest ≈0.091. Default-class σ = 0.2364 − 0.091 = 0.1454 (`config:971,1101`, `:1178-1188`), weights all 0.5 (`governance_core/parameters.py:101-105`): phi(prior) 0.15 → 0.2227, credit +0.0727; pause corridor d² 0.30 → 0.4454 (+48.5%), ‖ΔEta‖ 0.548 → 0.667. Direction lenient for all five classes (every healthy_S > 0.091); the +0.073 magnitude is default-class only (σ ranges 0.0988 ephemeral → 0.2626 engaged_ephemeral). Keyed to a thin-N constant, self-flagged at `config:953` ("too thin to re-measure") and `:971` (N=16 in the 06-27 window). The 08-02 event does **not** discriminate the two bases (I and S unobserved; both fit the 0.180 credit).

*Amended 2026-10-15 (basin setpoint repair, branch `claude/basin-setpoint-repair-1015`).* The invariance claim now covers the decision-path basin as well as verdict and risk: `classify_basin` evaluates the HIGH S bound on S − σ with the same σ Φ is detrended by, and one resolver (`setpoint_for_monitor`) supplies σ to the ODE, Φ and the basin (rows 50–51). Equivalently, the raw S bound of HIGH is now 0.25 + σ: 0.349 (ephemeral), 0.369 (embodied), 0.378 (resident_persistent), 0.395 (default), 0.513 (engaged_ephemeral). The cold-start caveat above carries over unchanged: the detrend is ungated by warmup, so a young monitor whose ODE S has not relaxed to its rest is read as if it had, and any S in (0.25, 0.25 + σ] passes the bound whatever raised it. At rest the invariance holds for S only; Stage A also moves the I rest (row 50), which the detrend does not touch. *Amended 2026-10-15 (I rest, branch `claude/basin-i-rest-1015`).* The E and I equations now read S − σ as well, so at rest σ moves S alone and the invariance covers E, I, V, Φ and the basin (row 50).

**37.** "The permanent −0.02 Consistency offset is verdict-driving pre-warmup." — **PATH BOUND** for fresh agents; EARNED as telemetry bias (amends wave-1 row 21). `decision_consistency` stays 0.8 because `src/monitor_drift.py:90` always passes `decision=None` (`governance_core/ethical_drift.py:185,245`), so `stability_dev=0.2` ramped by `update_count/5` (`:375-381`) contributes 0 at update 1 and −0.0008 at update 2, reaching the full −0.02 only at count ≥5 — while behavioral confidence `update_count/10` (`src/behavioral_state.py:38,280-285`) takes verdict authority at update 3 (`src/governance_monitor.py:1306`). The windows are disjoint. Live payloads: update-1 component 0.0, update-2 exactly 0.04 = 0.2·(1/5). Residual corner: a persisted drift baseline at count ≥5 (`src/mcp_handlers/updates/phases.py:1322-1330`) against a reset behavioral state.

**38.** "`adversarial_rho` can escalate a bootstrapping agent." — **PATH BOUND** (answers wave question (a)). ρ is hard-coded 0.0 while `_prev_E/I/S/V` are None (`src/governance_monitor.py:748-758`); those attributes are process-transient (`:234-237`), absent from `GovernanceState` persistence and the restore path (`:370-390`), so update 1 *and* the first check-in after any monitor re-instantiation score ar=0 — silently blanking the component for warmed agents once per process lifetime. At update 2 ar can reach 0.15 but the whole assessment is discarded at confidence 0.2 (`:1306`). Live on 3568f987: check-in 1 ar 0.0 (behavioral 0.0/safe vs final 0.696/caution); check-in 2 ar 0.15 (behavioral 0.1733/safe discarded, final 0.794/high-risk); check-in 3 final == behavioral == 0.2337. Qualifier: the "pure phi risk in updates 1-2" statement assumes the behavioral clock and ODE history advance in lockstep — the backward-compat restore (`:374-376`) can break that, making velocity_risk live during behavioral updates 1-2 (unobserved live).

**39.** "`governance_core/scoring.py` documents its own deployed role." — **DOCUMENTATION MISMATCH** (doc-inconsistency). `scoring.py:51-54` says phi is "used primarily in research/optimization … Production UNITARES uses coherence-based decision making … Could be integrated into production," and `:91` documents "Steady-state … gives phi≈0.11." Deployed: `src/monitor_phi.py:27-32` runs `phi_objective`/`verdict_from_phi` every check-in and the only override is gated at `src/governance_monitor.py:1306` plus a non-None behavioral verdict at `:63`; with `UNITARES_S_SETPOINT=1` live, `src/monitor_setpoint.py`'s docstring says "production Φ rests ≈0.26" and the empirical fresh-agent base is +0.19725 — so the documented margin-to-cut understates the deployed one ≈2×.

**40.** "`void_pause`/`coherence_pause` counts measure governance activity." — **DEPLOYMENT SNAPSHOT**. At the 2026-08-06 cutoff: `void_pause` 112 recorded and delivered **0**; `coherence_pause` 2 recorded and delivered 0; `basin_pause` 0. The 21 deliveries at that cutoff were `cirs_block` (11) or `risk_pause` (10). The subsequent 2026-08-09 governed delivery was also `risk_pause`, so it changes the stale total but not the structural finding: recorded structural-pause counts are not delivered activity.

**41.** "Gap-recovery suppression guards against sleep-wake artifacts." — **DEPLOYMENT SNAPSHOT** (deployed-vs-target; doc companion to row 24). Rationale at `config/governance_config.py:694-701` and `src/governance_monitor.py:1076-1079,1520-1521` cites MacBook clamshell sleep-wake and the 2026-05-08→12 false high-risk incident. Live elapsed of 195 `attest_gap_suppressed` events: 4 <150s (carryover), 185 in [150,334s], 0 in (334,900], 2 in (900s,1h], 3 in (1h,12h], 1 at 43,905.9s; median 300.9s. Sleep-shaped (>1h) = 4/195 = **2.1%**. The deployed mechanism is a cadence gate on enforcement.

**42.** "Live `cirs_block` firings evidence oscillation detection." — **DEPLOYMENT SNAPSHOT**, 16:1. Of 34 recorded `cirs_block`s in 90d, 32 are "CIRS risk ceiling breached" (risk 0.806-1.00, branch `src/monitor_decision.py:93-96`, `beta_high=0.7` at `src/cirs.py:352-353`) and 2 are "CIRS resonance detected" (Lumen `69a1a4f7`, 2026-05-15 OI=0.45 and 05-18 OI=0.30, both flips=2). All 9 delivered risk-ceiling firings carry `behavioral.baselined=false`; all are ephemeral / short-lived agents — two lease-plane probes, two PR-stack review probes, the two `itest-warm-find` fixtures, two unlabeled ephemerals, and Lumen's cold restart. At-fire update counts are not recorded (one of those agents is now at 30 lifetime updates), so `baselined=false` is the verified pre-warmup marker. Post-warmup unreachability of 0.7 follows from row 14's 0.45 ceiling.

**43.** "Verdict authority can be inferred from the `bootstrapping` phase label." — **DOCUMENTATION MISMATCH** (doc-inconsistency; answers wave question (c) negative). `bootstrapping` spans updates 1-9 (`src/behavioral_state.py:38,350-357`) but authority flips at update 3, so row 14's "the lone high-risk was phase bootstrapping, the fixed-threshold path" misattributes the author: the 08-02 event was check-in **2**, phi-owned, and the fixed-threshold path scored 0.1733/safe and was discarded. Record author windows as "phi-owned (updates 1-2)" vs "behavioral fixed-threshold (3-9)". Resonance provenance: of 241 `cirs_resonance` events, 173 have ≥30 prior `core.agent_state` rows (46 `state_json`-baselined + 127 row-proxy), 68 have zero prior rows (unclassifiable), zero events since 2026-06-23 — no pre-warmup resonance channel exists in the record.

**44.** "A warmed agent can silently fall back into the phi window." — **UNTESTED AS DEPLOYED**, exposure currently zero. Confidence `update_count/10` is monotone with no wall-clock decay (`src/behavioral_state.py:280-285`), so the only re-entry is counter loss: `hydrate_from_db_if_fresh` (`src/agent_monitor_state.py:297,302,345-352`) restores the behavioral blob only from `chrono[-1]`, and both a swallowed exception (`:351-352`) and a blob-less latest row (silent isinstance/truthiness miss) leave `update_count=0`. A blob-less writer exists (`epistemic_class='substrate_observation'`: 1,051 of 5,760 August rows; 1,051 of 1,062 substrate rows). Live: `lag()` scan over all persisted counters = **0 regressions ever**; exposure join = **0 identities** with a blob-less latest row over an earlier mature (≥3) blob. Right-censored: a reset inside a Redis-only session that never re-persists is invisible. No action; re-check only if `substrate_observation` rows ever become the latest row for a governed check-in identity.

**Do not (wave-2 path), each verified.**

- **Do not "fix" gap-suppression by adding `risk_pause` to the suppressed set or
  lowering the 150s arm** without recognizing it is the delivery gate for the whole
  fleet — the sibling warmup suppressor already excludes `risk_pause` as "real
  signal," so the two suppressors disagree by construction (row 24). Any change here
  is an enforcement-delivery decision, not a tuning tweak.
- **Do not read a pause *verdict* count as delivered enforcement.** Recorded ≠
  delivered by design (`governance_monitor.py:1574-1583`); reconcile against
  `lifecycle 'paused'` rows (rows 27, 40).
- **Do not enable `VERIFICATION_FLOOR_ENABLED` as a quiet patch** to close the
  content-blind hole (row 29) — it is review-gated and absent from the live plist
  by intent; turning it on is an operator/enforcement decision.
- **Do not attribute a verdict's author from the `bootstrapping` phase label** — the
  label spans updates 1–9 but authority flips at update 3 (row 43).
- **Do not treat `cirs_resonance`/`adversarial_rho` guidance as graded evidence.**
  `adversarial_rho` is a magnitude-blind sign product, bimodal 0-or-0.15 (row 31),
  and every resonance tick is persisted as a server-authored `is_bad` label that
  re-enters the sensor (row 33, armed-but-dormant).


### Decision self-loop at the basin — 2026-08-21

Added 2026-08-21 from an operator question: does the standing guide penalty on
behavioral E ever push an agent across the conjunctive `E ≥ 0.6` HIGH-basin
bound and hold it there (guide → lower E → BOUNDARY → guide)? Read script:
`scripts/analysis/basin_conjunct_binding_read.py` (reads the inputs the deployed
classifier actually saw; no counterfactual simulation). Guard:
`tests/test_basin_verdict_path_reads_ode_state.py`.

**45.** "The guide self-loop can flip an agent across the `E ≥ 0.6` basin
bound and hold it there." — **PATH BOUND for the direct same-check-in
path; the recursive dynamic counterfactual is UNIDENTIFIED.** The source guard
proves that the verdict path is handed the ODE `GovernanceState`, rather than
behavioral E directly (`src/governance_monitor.py:993`;
`src/monitor_decision.py:85-88`). The 2026-08-21 descriptive read found no
observed BOUNDARY row whose deciding ODE E failed the 0.6 conjunct. That is an
earned data-path and observed-margin result.

It is not a proof that the loop cannot close over later check-ins. Behavioral
EISV spring-couples into the ODE by default through `k_anchor=0.1`
(`governance_core/dynamics.py:188`), so the indirect dynamic path is present.
The read did not recursively replay ODE, EMA, policy, outcome, and decision
history with `decision_e` neutralized, and repeated telemetry rows are not
independent counterfactual units. The original "adequate power" and "cannot
flip and hold" interpretations are withdrawn.

The old provenance denominator was also incomplete: its `valid` predicate did
not require I, S, V, or coherence. In the dated 2026-08-22 audit, 2,124 of
13,772 BOUNDARY rows (15.4%) had missing coherence and reached the SQL
`ELSE 'boundary'` branch through three-valued logic. The corrected read reports
missingness and excludes incomplete classifier inputs before recomputation.
What remains descriptively true is that behavioral E carries a 0.105 / 0.12
guide-versus-approve level difference at the configured mixture weights, while
the deployed classifier consumes ODE E on the same check-in. The #1777 shadow
correctly lists `basin_boundary_flip_counterfactual` under `cannot_measure`.

**Sequencing rule (same shape as the coherence-unfreeze rule above).** Any
change that feeds behavioral/primary EISV directly to `classify_basin` on the
verdict path must neutralize or re-score `decision_e` in the SAME change, or
ship behind a preregistered recursive shadow. Otherwise the `E ≥ 0.6` conjunct
would directly consume a signal containing the classifier's own prior verdicts.
That arms an endogenous path; it does not, by itself, prove how many agents
would cross or whether any would be held there. The guard test fails on a
direct repoint with this narrower rule in its message.

**Parked, with its wake.** Re-scoring `guide` (or removing `decision_e` from E)
would change a predictor in the 2026-12-01 pre-registered outcome read
(`docs/proposals/registered/eisv-outcome-grounding-stop-rule-v0.md`); changing it before
that read contaminates the registered series. Wake: the 12-01 read has run, AND
a separately preregistered recursive replay or prospective shadow exists. More
rows from #1777's one-step shadow cannot identify closed-loop gain or basin
counterfactuals. Relates to the "pause-scores-0.5" do-not above: both are
verdict→`decision_e` feedback paths and both want one deliberate decision rather
than two patches.

*Amended 2026-10-15.* The first wake condition ("the 12-01 read has run") is
superseded by the [stop-rule amendment of 2026-10-15](../proposals/registered/eisv-outcome-grounding-stop-rule-v0.md#amendment-2026-10-15-data-boundary-at-the-first-instrument-change): a live-path change no longer waits for the read. It may land once its PR records `instrument_change_at` in `REGISTERED_READ_MANIFEST`, and the read then admits only outcomes before that instant. The second condition (a preregistered recursive
replay or prospective shadow) and the sequencing rule above are unchanged.

**46. "S's regime-instability term measures how much the runtime is switching"**
(contract *The split*, S row: "How much is the runtime moving and switching") →
**IMPLEMENTATION MISMATCH.** At rest the term mostly measures S itself.
`detect_regime` (`src/monitor_regime.py`) reads behavioral S once behavioral
confidence reaches 0.3 and returns `DIVERGENCE` when S rose by more than
`eps_S = 0.002` while |V| exceeds 0.05; `_regime_instability`
(`src/behavioral_sensor.py`) then counts label changes over the last ten entries,
at 35% of raw S. Resting behavioral V sits near -0.095, so the V condition always
holds, and S's own step-to-step variation (SD about 0.028) keeps flipping the
label. In a synthetic offline run of the live build (2026-10-12,
[`../evaluations/eisv-s-faithfulness/result-v0.md`](../evaluations/eisv-s-faithfulness/result-v0.md)),
holding the term at its low default cut resting S step SD from 0.0273 to 0.0016.
Paired by seed on identical inputs, the live-minus-held response differences were
+0.029 (se 0.013) for thrash, +0.001 to +0.021 (se 0.012 to 0.021) for the other
positive controls, and -0.037 (se 0.015) for a vocabulary-only sham, whose live
shift disappears with the term held. These are exploratory estimates; no deciding
standard was declared. Row 13 recorded the topology; this adds the magnitude and
the direct path inside behavioral S.

The same run is the first exercise of S's assigned validation regime. Identical
inputs replayed from an identical initial state gave identical readings. S moved
with the predicted sign and dose for overclaimed complexity, confidence collapse
and thrash (+0.04 to +0.31 against control). An honestly reported shift to
heavier work moved it +0.007 (se 0.020); the vocabulary-only change moved it
-0.038 (se 0.016) in live code, a shift the regime term accounts for. The run was
exploratory and not pre-registered, so it earns no status here; a pre-registered
rerun with a declared standard is what would. **Do not change S before the
2026-12-01 read**: S feeds that read's models. The repair (drop the term, or
compute regime changes from something other than S) belongs after it or behind a
shadow reading. The shadow now runs on every check-in where the server computes
the behavioral sensor (no caller-supplied sensor reading, at least three
decisions of history):
`eisv_telemetry.shadow_ablations.regime_self_loop_neutralized`, S with the term
held at its observed fleet level (0.12), measurement only.

*Amended 2026-10-15.* "Do not change S before the 2026-12-01 read" is superseded
by the [stop-rule amendment of 2026-10-15](../proposals/registered/eisv-outcome-grounding-stop-rule-v0.md#amendment-2026-10-15-data-boundary-at-the-first-instrument-change): a live-path change no longer waits for the read. It may land once its PR records `instrument_change_at` in `REGISTERED_READ_MANIFEST`, and the read then admits only outcomes before that instant.

*Registered follow-up, approved 2026-12-07.* Both reconstructed RK1 arms retained all 200 paired seeds, with one clipped complexity input per arm and zero excluded reports. With regime switching enabled (`NOT ESTABLISHED`), Criteria 1–3 passed as predicted, outer retest bounds were −0.08854 to +0.07882 S units against ±0.020 (confirming the predicted Criterion 5 failure), and two Step 0 Arm A forecasts were contradicted: all eleven positive controls missed the recovery deadline (`p50 = 145 > 129`, `n = 200`, against a `0.994` predicted recovery pass rate; `P4` also failed window-mean TOST at `[−0.01150, −0.00161]`), and the `+1e-4` confidence microstate perturbation yielded `max |ΔS| = 3.90e-6` across all 200 seeds rather than `> 0.02`. With regime instability held at 0.12 (`FAITHFUL UNDER THESE SYNTHETIC INTERVENTIONS`), all five registered criteria and every Step 0 forecast were confirmed, with outer retest bounds −0.01250 to +0.01282 and microstate `max |ΔS| = 3.91e-6`. The operator approved the arm verdicts on 2026-12-07 for these synthetic estimator interventions (the Step 0 prediction-by-prediction audit was added after sign-off). [Signed result and criterion measurements](../evaluations/eisv-s-faithfulness/result-v1.md)

**47. "E is externally referenced: decision outcomes, tool errors and outcome
success are world facts"** (contract *The split*, E row) → **IMPLEMENTATION
MISMATCH**, with a dated **DEPLOYMENT SNAPSHOT** of its size. `decision_history`
(`_compute_E_components`, `src/behavioral_sensor.py`) scores the agent's own
prior verdict actions, not a world fact. Decomposing the persisted derivation of
18,021 behavioral check-ins from 318 identities over the 30 days to 2026-10-12
([`../evaluations/eisv-ei-referent/result-v0.md`](../evaluations/eisv-ei-referent/result-v0.md)):
external terms carry about 16% of E's effective weight (tool audit 0.150;
externally verified outcomes p50 0.000, mean 0.008), and within an identity a
median 75% of the variation in the sensor's E observation (before the deployed
EMA) comes from `decision_history` (72 identities with at least 20 rows; p10 47%,
p90 98%), against a median 0% from tool audit and from externally verified
outcomes. `tool_error_rate` is joined on 99% of check-ins
but was nonzero on 168 of 19,346; outcome history is 80% system-graded
`trajectory_validated`. The persisted envelopes carry no outcome provenance while
`UNITARES_OUTCOME_PROVENANCE_FILTER` is off (`get_recent_outcomes` does not
select `verification_source`), so the external share was measured from
`audit.outcome_events`. This is the verdict-to-`decision_e` loop of row 45 and the
"pause-scores-0.5" do-not, measured as the largest source of variation in E's
observation. The
existing wake for `decision_e` applies; nothing changes before the 2026-12-01
read.

*Amended 2026-10-15.* The wake is now the one in row 45's amended note; see the
[stop-rule amendment of 2026-10-15](../proposals/registered/eisv-outcome-grounding-stop-rule-v0.md#amendment-2026-10-15-data-boundary-at-the-first-instrument-change).

**48. "I's calibration term reflects current calibration"** → **IMPLEMENTATION
MISMATCH.** Row 2 established that every agent receives the same fleet scalar on
a given tick. In the same window the scalar did not move at all: one value,
0.1474, on every one of the 18,021 rows across 668 hours, from a lifetime sample
count that stayed at 282. The `agent_candidate` measurement (#2194) reported
`no_data` for all 318 identities. Its recorders are wired and reachable, and the
live state shows zero per-agent bins: every candidate sample was gated out. The
check-in path admits only outcomes at corroboration weight 0.65 or above, and its
keyword-inferred auto-emitted outcomes grade below that (fleet-wide, 5,944 task
and test outcomes graded `claim_only`); the 3,331 outcomes graded
`externally_verified` or `tool_observed` clear the gate but store no agent
confidence, which the outcome-event path requires. At an effective weight of 0.360 per row, about
a third of I was a constant carrying no current information about anyone. What
moved the I observation within an identity was `continuity_I_input`, one minus
the self-report-versus-text complexity divergence (median 87% of its variation). The
external referent the repair calls for exists for 124 of 359 identities (median
9 `external_signal` outcomes each, 35 with at least 20). Recorded, not repaired:
swapping I's calibration source is a predictor change for the 2026-12-01 read. An offline
shadow of the repair on the same frozen data (pairing each verified outcome with
the identity's last stated confidence within 24 hours, over lifetime data) paired
662 of 7,061 verified outcomes across 113 identities and reached the
estimator's eligibility for no identity at any check-in in the window; the
telemetry envelope now records each check-in's stated confidence
(`self_report`, measurement only) so the pairing has a dense source.

*Amended 2026-10-15.* A predictor change for the 2026-12-01 read is now governed
by the [stop-rule amendment of 2026-10-15](../proposals/registered/eisv-outcome-grounding-stop-rule-v0.md#amendment-2026-10-15-data-boundary-at-the-first-instrument-change): a live-path change no longer waits for the read. It may land once its PR records `instrument_change_at` in `REGISTERED_READ_MANIFEST`, and the read then admits only outcomes before that instant.

**49. "Replacing I's fleet calibration scalar with a partially pooled per-agent
term restores meaningful between-agent calibration spread"** → **UNTESTED
ON VERIFIED FORECAST/OUTCOME PAIRS; EXPLORATORY LEGACY-PAIR COMPARISON.**
The [#2818 audit and design](../proposals/active/eisv-per-agent-i-calibration-v0.md)
identifies additional fleet inputs: tactical calibration feeds drift and then
behavioral S; strategic calibration supplies legacy ODE `noise_S`. Its source
audit at `baabaf8b6` separates those from agent-local histories, clipping,
defaults, derived confidence and optional cohort priors. Dated frozen-input
findings in earlier rows are not new deployment measurements.

The prior exploratory read grouped 444 temporal pairs labelled
`externally_verified` across 53 identities. It reported component SD 0.0484
at `e_0=0.25, k=10` and 0.0399 at `e_0=0.1474, k=10`, compared with a constant
fleet component. Those are arithmetic sensitivity results on legacy pairs;
a stored grade and the most recent confidence within 24 hours do not prove
independent outcome truth, target binding or pre-execution commitment. The
comparison does not establish replacement efficacy. Likewise, the 318-identity
snapshot's change from 54.7% to 19.5% with mean raw I >=0.70 is numerical
threshold exposure, not a measured live basin reclassification: the basin
classifier reads ODE state. It does not authorize threshold re-centering.

The design reports calibration first as its own measurement-only channel beside
I, and reports it `unavailable` when an agent has no admissible pairs; no prior
value enters I or the channel. In-slot pooled replacement is a post-read option
compared against a calibration-free I. That option keeps diminishing pooling,
requires independently resolved target-bound pairs and a frozen verified
reference prior, and labels prior-only rows as comparison output only. Coupling
between agents is specified as a separate directed-influence measurement.
Section 6 specifies the still-unrun paired comparison, including coverage,
level/spread separation and replay limits. No live estimator, feeder, threshold,
registered read or stop rule changes. Verified supply and preservation review
remain prerequisites, including after the 2026-12-01 calendar date.

### Decision path and dynamics — 2026-10-15

Added 2026-10-15 from a read-only source and database audit of master
`3af6b8cec` and the running build `387ba244e`. Unless a row says otherwise,
counts are non-synthetic `core.agent_state` rows recorded in
[2026-10-08T10:00Z, 2026-10-15T10:00Z), split by persisted
`sensor_eisv_source`. `physical` and `behavioral` are different instruments
and are never pooled here; rows without the tag are reported apart.
`core.agent_state` is subject to retention, so the counts are dated snapshots,
not reproducible exports.

These rows are descriptive and authorize **no repair by themselves**. Each
mechanism feeds the action, the ODE, or a predictor of the 2026-12-01
registered read, so a repair is a change to the live update path and follows
whatever rule governs such changes for that read: the preservation horizon
(`docs/proposals/active/eisv-core-boundary-v0.md` §9, §12.1), or, where the
registered stop rule has been amended to replace it, the amendment's
data-boundary rule (`docs/proposals/registered/eisv-outcome-grounding-stop-rule-v0.md`). A repair
follows the same-change sequencing rules already in this contract: the
coherence-unfreeze rule, and row 45's rule for anything that feeds behavioral
EISV to `classify_basin`.

**50. "On a warmed agent, a `safe` verdict normally proceeds as `approve`"** →
**DEPLOYMENT SNAPSHOT: THE BASIN PINS THE ACTION.** `make_decision` classifies
the basin from the ODE state it is handed (`src/monitor_decision.py:470-473`;
`classify_basin`, `config/governance_config.py:89-117`), and a BOUNDARY basin
returns `guide` whatever the verdict (`src/monitor_decision.py:646-676`). HIGH
needs E ≥ 0.6, I ≥ 0.7, S ≤ 0.25, |V| ≤ 0.15, coherence ≥ 0.45 and risk ≤ 0.45
together (`config/governance_config.py:67-75`).

| `sensor_eisv_source` | `safe` rows (identities) | `guide` | `approve` |
|---|---|---|---|
| `behavioral` | 3,926 (111) | 3,595 (91.6%): 3,585 BOUNDARY, 10 by the fast-trip of row 52 | 331 (51 identities) |
| `physical` | 3,240 (1) | 3,240 (100%), all BOUNDARY | 0 |
| untagged | 376 (202) | 48: 34 BOUNDARY, 14 by the fast-trip | 328 |

Recomputing the classifier from each row's persisted `measurement.ode.values`
and `policy_evaluation.inputs` reproduces the persisted basin on every row
(3,926 of 3,926 behavioral, 3,240 of 3,240 physical). Every BOUNDARY row fails
the S conjunct; none fails V, coherence or risk. Behavioral BOUNDARY rows
(3,585): ODE S p50 0.331 and ODE I p50 0.685; 2,617 also fail I ≥ 0.7, 85 fail
E ≥ 0.6, and 968 fail on S alone. Physical rows: ODE S p50 0.298 and ODE I p50
0.662; every row fails both S ≤ 0.25 and I ≥ 0.7.

The S bound and the S rest no longer match. `S_max = 0.25` sits above the
legacy rest S\* ≈ 0.091, which row 15 notes was measured at `noise_S = 0`. The
live `noise_S` is not zero: the strategic calibration bins still hold 282
lifetime samples on 2026-10-15, and the 0.9–1.0 bin (count 72, mean stated
confidence 0.9914, accuracy 0.75) sets a constant ≈0.0483 term in dS/dt
(`src/governance_monitor.py:743-760`), a rest shift of ≈0.097 at μ = 0.5. The S setpoint raises the rest by σ on top
of that, and the behavioral spring pulls ODE S toward behavioral S (row 13),
whose level row 46 attributes largely to the regime term. This read did not
apportion the observed ODE S among those three. Row 36's invariance does not
cover the action: the setpoint recentres Φ on σ, but `classify_basin` reads the
un-detrended ODE S against the fixed 0.25, so raising the S rest moves agents
into BOUNDARY, and so to `guide`, while verdict and risk stay put. `guide`
then enters `decision_history` and E (rows 45, 47).

*Repaired 2026-10-15 (A1; branch `claude/basin-setpoint-repair-1015`, recording T in the [stop-rule amendment](../proposals/registered/eisv-outcome-grounding-stop-rule-v0.md#amendment-2026-10-15-data-boundary-at-the-first-instrument-change)).* `classify_basin` takes `s_setpoint` and evaluates the HIGH S conjunct on S − σ; LOW has no S term. `make_decision` passes the monitor's σ, and the hard-stop provenance's risk-neutral counterfactual and the cold-start guard's recomputation use the same σ (the provenance records it; a record without one is recomputed with σ = 0). The ODE S handed to the classifier is unchanged, so row 45's guard and sequencing rule still hold: the basin reads the ODE state and no behavioral EISV reaches it. σ is persisted as `policy_evaluation.inputs.s_setpoint`, so a later replay needs no label fold.

Expected direct effect, from a **one-step** replay of the persisted classifier inputs over the 14 days to 2026-10-15 12:38Z (each row re-decided once with the repair; no recursion through later check-ins): behavioral `safe` → `approve` 9.5% → 28.9% (n = 9,088 rows, 209 identities); rows without `sensor_eisv_source` 87.0% → 97.7% (n = 914); physical unchanged at 0 (n = 6,547). The status-quo replay reproduced 16,549 of 16,549 persisted basins and actions. The repair can only relax HIGH and remove a guide, so in that replay it creates no LOW basin and no pause. The one-step replay does not measure the closed loop: `approve` scores 1.0 against `guide`'s 0.7 in `decision_e` (row 45), so the changed action mix feeds behavioral E on later check-ins. The golden trajectories show that path (warmup scenario: behavioral E up to +0.084 and V up to +0.079 over 20 check-ins after the first changed action).

What remains. Rows that stay BOUNDARY fail I ≥ 0.7 (in this row's seven-day window, 2,617 of the 3,585 behavioral BOUNDARY rows also failed I, and every physical row did). Stage A lowers the ODE I rest as well as raising the S rest, because dI/dt carries −k·S: the direct shift is k·σ/(γ_I + k_anchor) with the behavioral anchor, ≈ 0.054 at the default σ under the active profile (k = 0.1, γ_I = 0.169, k_anchor = 0.1; 0.037–0.098 across classes), and k·σ/γ_I ≈ 0.086 without it. The offline red-team panel's noise-free, unanchored rest shows a total I drop of 0.07–0.18 by class once the coherence feedback is included, and engaged_ephemeral's rest leaves HIGH on E and I (check A3 of `scripts/analysis/eisv_stage_a_redteam.py`, which now classifies with the live `classify_basin`, flags it). Under `UNITARES_SENSOR_COUPLING=behavioral_only` the physical ODE has no anchor, so physical rows stay BOUNDARY. That I-rest defect is separate and is **not** repaired here.

*Repaired 2026-10-15 (I rest; branch `claude/basin-i-rest-1015`; after T, so the 2026-12-01 read is unaffected).* Every reader of ODE S that treated S = 0 as healthy now reads S − σ, so σ moves ODE S and nothing else:

- the E and I equations: dE/dt carries −β_E·E·(S − σ) and dI/dt carries −k·(S − σ) (`governance_core/dynamics.py`, `_derivatives`), joining Φ (Stage A.2) and the basin (A1 above);
- a fresh monitor's S seed is 0.2 + σ instead of 0.2 (`_initialize_fresh_state`), so the cold-start transient is shifted too, not only the rest;
- the regime detector's ODE fallback, used while the behavioral estimate's confidence is below 0.3, reads S − σ against its absolute S thresholds (`src/monitor_regime.py`);
- the agent-visible saturation diagnostic's forcing term reads S − σ, as dI/dt does.

One reader is deliberately left on raw S: the derived-confidence formula used when a check-in carries no confidence (`src/confidence.py`), whose weights are frozen for a prospective outcome-calibrated read. Its sensitivity to S is −0.30 per unit, so detrending it would raise every such check-in's confidence at rest by 0.30·σ (up to 0.079). Left as is, it equals the deployed build at rest, where ODE S is unchanged, and reads lower by up to 0.30·σ only while a fresh monitor's shifted seed relaxes. From era `CI1` this formula gates lambda1 on every check-in, including those that state a confidence, so its raw-S reading applies to all of them.

`tests/test_eisv_setpoint_invariance.py` runs the hermetic preservation scenarios with the setpoint on and off. In the four without a sensor, which report their confidence, E, I, V, Φ, risk, coherence, regime, status, verdict and action agree on every check-in, and ODE S differs by σ exactly. From era `CI1` that exact agreement holds with `UNITARES_STATED_CONFIDENCE_ESTIMATOR_INERT=0`. With the default `1`, the raw-S reader above can change when lambda1 updates: which moves the ODE underneath. In one of the four scenarios Φ differs by up to 0.0032 and coherence by 2e-6. In a 120-check-in run at 45-second spacing and complexity 0.5, Φ differs by up to 0.024 and the ODE's own E, I and S by up to 0.019, 0.015 and 0.020 (S after removing σ), against 0.00014 or less with the switch at `0`. At complexity 0.3 Φ differs by 0.056 against 0.045 with the switch at `0`, where the floor described below already breaks the agreement; at 0.8 there is no difference. The recorded E, I, V, risk, verdict and action still agree in all of these runs, because the behavioral estimate is primary by then; an agent that stays on the ODE fallback would show the ODE's difference in its recorded E, I, S and V. Agents that state no confidence already had this before `CI1`. The two sensor scenarios differ slightly, because the spring pulls ODE S toward a measured S that σ does not shift.

The invariance has a lower edge, found in adversarial design review. S's floor (`S_min`, its soft barrier with margin 0.05, and the post-step complexity floor) is entropy's own bound and stays on raw S. Where the setpoint-off S would sit inside that margin, the floor holds the off run up, while the shifted run's S − σ may go below it. The shifted run then rests with higher E and I. In noise-free runs without drift this happens at complexity ≤ 0.3: ΔI is 0.010 at 0.3 and 0.040 at 0.15, and the runs agree exactly at 0.4 and above (`tests/test_eisv_setpoint_invariance.py` pins both sides). Recentring the floor on σ would forbid ODE S under σ and fight the sensor spring toward a measured S calmer than healthy; Φ's detrend is left unclamped below σ for the same reason (Stage A.2). Live exposure before T was nil: over the 16,549 rows of the frozen export, S − σ was never below 0.087 (p50 0.195 behavioral, 0.169 physical, 0.104 untagged), against the roughly 0.051 the edge needs, because the live calibration noise term alone lifts the S rest by about 0.097 (row 15). The red-team panel (`scripts/analysis/eisv_stage_a_redteam.py`) passes for the first time since Stage A went live. Φ at rest under the deployed coupling is 0.262 for every class, equal to its setpoint-off value. Check A3 reads HIGH for all five classes, engaged_ephemeral included. A σ = 0 caller is unchanged.

The repair was found in two steps, and the first was incomplete. Recentring the equations alone left the seed at 0.2. That moved the cold-start transient: the seed sat below the shifted S rest, so I rose from its seed where it falls with σ = 0. The sign of ρ, the normalized product of the ODE's last ΔE and ΔI (`src/hck_reflexive.py`; ±1 for almost any non-zero pair), then flipped from −1 to +1. Under the behavioral verdict the λ1 PI controller targets (ρ + 1)/2 (`src/monitor_lambda.py`), so a new monitor's λ1, the drift gain in dS/dt, went to its 0.20 ceiling instead of toward 0.05. `tests/test_concurrent_updates.py::test_recovery_scenario` caught it. That test's own premise is weaker than its name: on master, calm inputs drive λ1 to the same 0.059 as its chaotic ones, ρ = −1 on every step for both, so the assertion has been reading the ODE's relaxation from its seed rather than any response to chaos. Recentring the seed restores master's cold-start ρ and λ1 for both inputs.

Against master's golden trajectories, no action, verdict or status changes; one regime label changes (`high_risk_first_checkins`). E and I move by at most 0.002 and S by up to 0.132. Cold-start Φ is lower by up to 0.066: master's seed began σ below the shifted rest and so earned Φ credit (wS·σ) for being calmer than healthy, which row 51's repair note already called a credit it should never have had. Where Φ owns the verdict in cold start, that credit no longer softens it; no golden verdict moves. Risk moves by up to 0.15, `adversarial_rho`'s 0-or-0.15 step (row 31), without changing an action. The ODE-fallback manifold at rest (shadow only; `UNITARES_GROUNDING_APPLY` is unset) changes which classes clear 0.40: `default` and `engaged_ephemeral` clear, and `ephemeral` no longer does, because the dragged rest had sat nearer some classes' measured healthy E by accident. `tests/test_eisv_s_setpoint.py` pins that characterization.

Expected effect: an **equilibrium-shift** estimate over the same frozen 14-day export, not the one-step replay above. Each row's ODE I is raised by the rest shift k·σ/(γ_I + k_anchor) (behavioral rows; k·σ/γ_I unanchored) and its ODE E by the matching E-rest shift, as if every row sat at its rest. Shifts: behavioral p50 ΔI 0.046, ΔE 0.050; physical ΔI 0.077, ΔE 0.093. Behavioral `safe` → `approve`, deployed → repaired, over n = 9,088 rows and 209 identities:

- 26.7% → 44.1% with the Φ fast-trip applied to every row;
- 28.9% → 84.5% with the fast-trip removed from every row.

Row 52's repair removes the fast-trip where the behavioral assessment owns the verdict, so the live figure falls between the two. Physical rows (n = 6,547, one identity) move from BOUNDARY to HIGH on every row; with the fast-trip removed, `approve` goes from 0% to 100%. Rows without `sensor_eisv_source` barely move (89.7% → 89.8% with the fast-trip, 97.7% → 98.3% without; n = 768 safe rows). Raising E and I can only relax HIGH, so the estimate creates no LOW basin and no pause.

The estimate does not model V, the transient before rest, or the closed loop through `decision_e` (row 45). The database cannot show whether the pre-Stage-A record looked like this. `core.agent_state` retention begins 2026-07-06, after Stage A went live on 2026-06-27 (#1133), and the persisted action vocabulary has changed since.

Still open: the physical ODE has no anchor under `behavioral_only`, so the basin's I and E on physical rows are the ODE's own rest, not a reading of the sensor (on 2026-10-15 Lumen's sensor I was 0.846 while its ODE I was 0.66). This repair moves that rest to where the dynamics place it with σ = 0; it does not tie it to the sensor.

*Live telemetry read (2026-11-18, [`../evaluations/eisv-i-rest-live-read/result-v0.md`](../evaluations/eisv-i-rest-live-read/result-v0.md)):* under [`rule-v0.md`](../evaluations/eisv-i-rest-live-read/rule-v0.md), comparing `RK1` (`2026-10-16T02:59:50Z .. 2026-10-22T14:27:20Z`, `8,273` `RK1:a2579740d3bea62a` rows) separately against pre-repair `ID` (`2026-10-05T22:06:59Z .. 2026-10-15T13:45:00Z`), `Sentinel`/`Vigil`/`Watcher` are `INCONCLUSIVE` by construction (`N = 1 < 5`, `100% > 50%`, moving `0.0% -> 100.0%`), and `behavioral_assessment/engaged_ephemeral` moved `26.2% -> 93.0%` (`ABOVE, loop-consistent`, range-only against `[44.1%, 84.5%]`, `E trend p50 +0.0688`). Telemetry only; joins no outcome labels.

**51. "Φ detrends S by exactly the σ the ODE rests at"** (`src/monitor_setpoint.py`,
`setpoint_for_monitor` docstring) → **IMPLEMENTATION MISMATCH; no exposure
found in the window by the persisted-label fold.** `_resolve_agent_class`
returns `None` for an agent that folds to the `default` class, and also when
no metadata is cached for it (`src/governance_monitor.py:981-1047`). The
dynamics path stores that `None` on the monitor (`:770-772`; also `:977-978`
from the void check) and calls `get_s_setpoint(None)`. `None` is not a key of
`HEALTHY_OPERATING_POINT_BY_CLASS`, so the lookup falls back to the corner tuple
(0.6, 0.7, 0.0) and σ = max(0, 0 − 0.091) = 0
(`config/governance_config.py:1329-1338,1624-1634`). `setpoint_for_monitor`
maps the same `None` to `"default"`, σ = 0.2364 − 0.091 = 0.1454, and Φ is
detrended by that (`src/monitor_setpoint.py:32-49`, via `src/monitor_phi.py:28`).
For such an agent the attractor does not move while Φ is credited as if it had,
so the paired move row 36 relies on is half-applied. Because the `None` is
cached, an agent whose first resolution missed the metadata cache keeps σ = 0 in
the ODE for that monitor's life, while the Φ path re-resolves on every call and
can pick up the real class later. Folding the persisted label and tags of the
210 identities with non-synthetic rows in the window against the deployed
roster (`classify_by_label_and_tags`) gives 5 roster residents, 120
`engaged_ephemeral` and 90 `ephemeral`, and no `default`. The cache-miss path
was not measured.

*Repaired 2026-10-15 (C; same change as row 50).* `update_dynamics` takes σ from `setpoint_for_monitor`, the resolver Φ and the basin use, so a class that resolves to `None` reads the `default` σ in the ODE, Φ and the basin alike, and a cached `None` is re-resolved on each check-in instead of freezing σ = 0 for the monitor's life. The hermetic preservation driver's agents resolve to `None`, so the golden trajectories show the effect: ODE S up by as much as 0.046 and Φ down by as much as 0.117, which removes the Φ credit described above; risk moves by up to 0.15, the size of `adversarial_rho`'s 0-or-0.15 step (row 31; not traced per step); no golden verdict changes. Live reach is bounded by the exposure above: the label fold found no `default` identity in its window, and the cache-miss path is still unmeasured. For an exposed agent in cold start, where Φ owns the verdict, Φ is lower than before by about the credit it should never have had.

**52. "With Φ demoted to telemetry (`UNITARES_PHI_TELEMETRY_ONLY=1`), Φ no
longer moves a warmed agent's action"** → **IMPLEMENTATION MISMATCH**, with a
dated **DEPLOYMENT SNAPSHOT** of its reach. `compute_phi_and_risk` calls
`estimate_risk` without a behavioral risk (`src/monitor_phi.py:35`; no caller
passes `behavioral_risk`), so every entry of `risk_history` is the Φ-derived
risk (`src/monitor_risk.py:116`). `resolve_verdict_risk` then hands the verdict
and `risk_score` to the behavioral assessment (`src/governance_monitor.py:43-68`).
The F2 fast-trip in `make_decision` still reads `risk_history[-1]`
(`src/monitor_decision.py:712-745`) and turns a HIGH-basin `approve` into
`guide` when that Φ risk is at or above `RISK_REVISE_THRESHOLD` (0.70) and above
the gated risk. It cannot pause and never weakens a decision. In the window it
changed 24 rows, each from a different identity: 10 behavioral (gated risk p50
0.151, Φ risk p50 0.919) and 14 untagged (0.208 and 1.000). The same Φ risk is
persisted as `policy_evaluation.inputs.risk_score_latest`. It was ≥ 0.70 on all
3,240 physical rows and on 1,776 of 3,585 behavioral BOUNDARY rows, where the
basin had already chosen `guide`, so its reach is bounded by row 50.

*Repaired 2026-10-15 (D; same change as row 50).* `make_decision` takes `latest_risk_fast_trip`, and the monitor passes False when `classify_verdict_driver` names `behavioral_assessment` as the verdict's owner, so the Φ-derived latest risk no longer moves a warmed agent's action. The trip stays on in Φ cold start (`phi_cold_start`), on the Φ floor (`phi_floor`, with `UNITARES_PHI_TELEMETRY_ONLY` off) and under an independent verification override. It only ever upgraded `approve` to `guide`, so turning it off weakens no pause. `risk_score_latest` is still persisted as telemetry. With row 50's repair the basin no longer pre-empts it, which is why both land in one change.

**53. "The ODE damps V at δ = 0.4"** (`governance_core/parameters.py:45`,
"reverted from 0.25 — caused coherence spiral") → **IMPLEMENTATION MISMATCH.**
With `ADAPTIVE_GOVERNOR_ENABLED = True` (`config/governance_config.py:436`)
every monitor builds an `AdaptiveGovernor` (`src/governance_monitor.py:327-334`),
and `update_dynamics` replaces the profile's δ with
`adaptive_governor.state.delta` before each step (`:737-741`). That state
starts at 0.25 (`governance_core/adaptive_governor.py:132`; `delta_default`
at `:94` was commented "matches parameters.py", which it does not), adapts by
PID on V variance, decays back toward 0.25 when stable, and is clamped to
[0.15, 0.50] (`:95-96,361-379`); a restored monitor keeps its persisted δ
(`src/governance_monitor.py:355-359`). The 0.4 revert therefore never reaches
the integrated V dynamics on the check-in path. Code paths that read the
profile directly, such as the stability check of row 17, still use 0.4. Live
per-monitor δ values were not read.

*Disposition 2026-10-15: no code change.* The adaptive governor is the deliberate V-damping mechanism: it sets δ per monitor by PID on V variance within [0.15, 0.50] and decays toward its own 0.25 design value, and the 0.4 revert was never what the check-in path integrated. Making the profile δ live would remove that mechanism, a separate decision the basin setpoint repair does not take. What stays wrong is documentation: `parameters.py`'s δ = 0.4 with its revert comment, and the governor's `delta_default` comment ("matches parameters.py"), describe a value the check-in path does not use, and row 17's stability check still reads the profile δ.

**54. "A check-in's behavioral observation reflects that check-in's drift and
continuity"** → **IMPLEMENTATION MISMATCH: A ONE-CHECK-IN LAG ON THE LIVE
PATH.** The handler computes the behavioral sensor in
`prepare_unlocked_inputs`, before the monitor processes the check-in
(`src/mcp_handlers/updates/phases.py:920-1037`). It reads `drift_norm` from
`monitor._last_drift_vector` and the complexity divergence and continuity
E/I/S inputs from `monitor._last_continuity_metrics` (`:942-959`). Both are
written inside `process_update` (`src/monitor_drift.py:132`;
`src/governance_monitor.py:1252`), so at check-in *t* they hold check-in
*t−1*'s values. Tool-usage statistics, recent outcomes and the calibration
scalar are read at *t*. The monitor-internal fallback
(`src/governance_monitor.py:1302-1323`) reads the current drift and
continuity, which the core-math "Do not" list above records as a divergent
twin; this row records the lag on the live path itself. A check-in's own
complexity self-report and response structure therefore first reach S (drift
0.40, complexity divergence 0.25, continuity ≤ 0.20) and E/I on the next
check-in, and the `derivation.inputs.features` persisted with each row are the
lagged values. `docs/EISV_COMPUTATION.md` Step 1 states the timing.

### Fitted and learned estimators — which bucket they sit in (2026-09-25)

Added 2026-09-25 after an adversarial design review of a critique that the
ODE is a fixed, hand-set model where a learned one should be. This is a
placement note, not a tested claim: it adds no ledger row, runs no outcome
read, and changes nothing deployed. The one deciding standard it first
proposed, on reopening, is now decided in the registered stop rule (ratified
on merge) and only summarised here. The deployed observation model is hand-set
(`docs/EISV_COMPUTATION.md`: "The weights are hand-set, not derived"), and this
section says where a fitted replacement would sit in the buckets this repo
already has.

**Fitted to outcome labels ⇒ efficacy, label-gated.** A fitted or
outcome-learned estimator — blend weights fitted against outcomes, or a learned
readout from EISV/prior state to an outcome — is **efficacy** work in the sense
of `docs/ROADMAP.md` (the "This item gates **efficacy** claims" paragraph under
"Now"). It is gated like any other efficacy claim, and the outcome-grounding
question it depends on belongs to the registered 2026-12-01 read. That read
tests only its pinned candidates; it does not adjudicate a new fitted
estimator. It is not instrument-frame work.
The ROADMAP's instrument-frame "calibration" is the confidence-vs-correctness
regime this document assigns to I in the sensory class split above. It does not
mean fitting the instrument to the outcome it is later scored against. Fitting
one before the read would also put an outcome-discrimination result in front of
the operator in the pre-read window. That was one of the reasons #2410 was
parked on 2026-09-24. Review limited any follow-up to an arm of the
[incremental-value ablation](../proposals/eisv-incremental-value-ablation-v1.md).
The [registered read](../proposals/registered/eisv-outcome-grounding-stop-rule-v0.md#result-2026-11-03)
closed on 2026-11-03 with insufficient eligible evidence.
[No resource study is planned](https://github.com/cirwel/unitares/issues/2410#issuecomment-7028233745).

**Decided 2026-09-25, ratified on merge: the same label channel is not a
new premise.** The authority for this is the registered stop rule, not this
document: its block "Pre-read clarification — drafted 2026-09-25, effective
at merge: what the reopening clause's 'new premise' excludes"
(`docs/proposals/registered/eisv-outcome-grounding-stop-rule-v0.md`), decided
2026-09-25 under the operator's recorded delegation as a pre-read
clarification of that rule's reopening clause; merge ratifies it. In short:
if the read FAILs, an estimator fitted or learned on the same trusted
task/test label channel does not, by itself, constitute the "materially
different label channel or measurement process" the clause requires; a fitted
readout with inputs from a genuinely new measurement process, or scored
against a genuinely different label channel (a new exogenous trusted-tier
source), remains a candidate new premise. Re-scoring under a wider anchor
scope widens the label definition and is not a new channel. The rule's
operator-judgement clause on a corrected instrument and producer contract is
unchanged in what it reserves for a real change to what is measured; the
block states only that a pure refit is not such a change, and no
condition, threshold, pinned candidate or manifest entry of the read moves.
Where this summary and the registered block differ, the registered block
governs. None of this anticipates the read. The outcome question is
unresolved, not negative.

**Label-free work may proceed offline.** Self-predictability confidence (how well
an agent's own recent series predicts its next reading), rolling or windowed
baselines in place of the expanding Welford ones, and system identification of
the dynamics against an agent's own series need no outcome labels. They sit in
the instrument-frame bucket and may proceed offline, as analysis and design
notes. **Any live-path change from that work waits for the 2026-12-01 report:**
baselines, weights, verdict inputs, or thresholds. The reason is the one behind
the `decision_e` park above. Changing a predictor before the read contaminates
the registered series.

*Amended 2026-10-15.* Superseded by the [stop-rule amendment of 2026-10-15](../proposals/registered/eisv-outcome-grounding-stop-rule-v0.md#amendment-2026-10-15-data-boundary-at-the-first-instrument-change): a live-path change no longer waits for the read. It may land once its PR records `instrument_change_at` in `REGISTERED_READ_MANIFEST`, and the read then admits only outcomes before that instant.

**Supply is thin (inference).** The 2026-09-23 relational calibration
instrument-supply read
(`docs/evaluations/relational-calibration-instrument-supply/result-v1.md`)
returned `instrument_supply_not_ready`: `strict_supply = 0` against a frozen
threshold of 200; its funnel fell from 38 `behavioral_mature` identities to 0
at `temporal_established`. That
read measured the supply for one registered instrument. Taking it to mean that
few identities carry the long, same-instrument series a per-agent learned
estimator needs is an inference, not a measured result.

**Reach (deployment snapshot, read-only query run 2026-09-25).** The query
text is `scripts/analysis/ode_fallback_reach_snapshot.sql`. Rows are
`core.agent_state` rows with `synthetic IS NOT TRUE` and
`state_json.eisv_telemetry.schema = 'eisv.telemetry.v1'`, recorded in
[2026-09-18T00:00Z, 2026-09-25T00:00Z). A **behavioral-primary** row is one
whose persisted `state_json.eisv_telemetry.measurement.primary.source` is
`behavioral`; the only other value in the window was `ode_fallback`. Of the 276
identities with rows in the window, 172 had no behavioral-primary row: every
one of their in-window rows recorded primary source `ode_fallback`, so for them
the ODE fallback was the whole estimator throughout the window. That persisted
source is the direct evidence. The row counts agree with it: none of the 172
had a non-synthetic state row before the window (the retained table reaches
back to 2025-12-12), and each had at most two rows in total by the window's end,
147 of them one. Behavioral authority starts at update 3 (row 43). By rows the
fallback share is small: 387 of 7,789 rows. Across all 276 identities, rows per
identity had p50 1 and max 3,340. `core.agent_state` is subject to retention,
so a later re-run of the query may return fewer rows; the counts here are the
2026-09-25 snapshot, not a reproducible export. This refreshes the population
picture in ledger row 26 (2026-08-06 snapshot) for one window; it is not a
trend. A per-agent learned estimator cannot reach these identities; for them the
only calibration lever is the class/population prior (inference from the row
counts, not a measured result).

**55. "Trajectory lineage measures behavioral continuity, and α collapses
because of double eps regularisation."** — **IMPLEMENTATION MISMATCH**
(corrects row 9). Replay of all 1,078 stored genesis/current pairs, 2026-11-29
([`trajectory-identity-replay-2026-11-29.md`](../analysis/trajectory-identity-replay-2026-11-29.md)):
removing the comparator eps changes median lineage by 0.004 and no tier. α is
built from the ODE state (`monitor.state.E_history`), whose 20-sample window is
narrow: over the 18 pairs whose current signature has at least 200
observations, the largest per-axis window σ runs from 0.001 (the floor, 4
pairs) to 0.048, while genesis signatures dated 2026-04 to 2026-10 straddle the
A1/I1/SN1/HU1/SD1/SH1 changes; the six most drifted centres moved 0.16–0.29,
11 to 238 window σ, and α is below 0.01 for 8 of the 18. So schema-1 lineage measured re-tuning of the
instrument, not the agent. The first replacement candidate, window-variance
Bhattacharyya on behavioral readings, fails a no-drift control (two adjacent
windows of one agent: median 0.073, 8 of 10 below 0.6) because the smoothed
series is autocorrelated. Scaling the operating-point move by the long-run
spread (floored at `MIN_MEANINGFUL_EISV_STD`) does much better (median 0.985,
though 2 of the 5 identities it can score still fall below 0.6) and
separates agents weakly: first window of agent A vs last window of agent B
against the same agent's own, P(same > cross) = 0.86 on 5 same-agent and 45
cross-agent pairs. *Repaired in part 2026-11-29:* schema-1 lineage with a
server-made signature on either side gates nothing; schema 2 runs as a measurement-only
shadow (`metadata.trajectory_behavioral_v2`) and never writes the anchor
genesis. Scripts: `scripts/analysis/trajectory_identity_replay.py`,
`scripts/analysis/trajectory_identity_behavioral_controls.py`. That is a
measurement, not validation; ⛔do not cite schema-2 lineage as discriminating.
