# S axis validation — Step 0 code-derived predictions (v1, draft)

**Status:** DRAFT, 2026-12-04 (Step 0 pre-registration specification for
[`eisv-s-validation-v1.md`](eisv-s-validation-v1.md)). Pending explicit operator
approval together with
[`eisv-s-validation-v1.md` §7](eisv-s-validation-v1.md#7-deciding-standard-operator-slot)
(`δ` and seed count `n`). Nothing confirmatory or exploratory (`seed < 10,000`)
has run, and no v1 response observations were generated or inspected to derive
these predictions. Merge or implementation review does not register the study.

**Harness:** `scripts/analysis/eisv_s_validation_v1.py` (hermetic offline driver;
seeds `< 10,000` fail closed with exit code `2` unless
`--registered-approval-commit <sha>` is supplied after registration).

---

## 1. Pinned estimator commit and effective RK1 configuration

Per [`eisv-s-validation-v1.md` §2–§3](eisv-s-validation-v1.md#3-arms), Step 0
pins the historical `RK1` estimator reference at commit
`d2b3fac3d498eee9e93c31b9cb59a8a074348449` (`2026-11-04T01:21:47Z`, era `RK1`,
preservation golden SHA-256
`a3049d60caa8973127fdbf31b5ffb0cf820fdca195a966588b1a1601ec65ac75` in
`config/eisv_instrument_eras.json`).

### 1.1 Post-`d2b3fac3d` flag audit and exact `RK1` reconstruction

A full source diff between `d2b3fac3d498eee9e93c31b9cb59a8a074348449` and current
`master` across `src/behavioral_sensor.py`, `src/behavioral_state.py`,
`src/behavioral_assessment.py`, `src/dual_log/continuity.py`,
`src/governance_monitor.py`, `src/monitor_drift.py`, `src/monitor_regime.py`,
and `governance_core/` shows zero changes to `src/monitor_drift.py`,
`src/monitor_regime.py`, or `governance_core/ethical_drift.py`, and seven
default-on environment switches introduced in `SN1` (#3204), `HU1` (#3259,
#3270), `SD1` (#3261), and `SH1` (#3283). Leaving any of those seven flags at
its post-`d2b3fac3d` default alters the `RK1` trajectory (`SN1` removes
`regime_instability` from base S; `HU1` holds cold-start unread axes as `None`
and seeds check-in 4 rather than ramping from `BOOTSTRAP_S = 0.20`; `SD1` strips
`calibration_deviation`, `coherence_deviation`, and `stability_deviation = 0.20`
from `drift_norm`, severing `P2`'s confidence path; `SH1` drops the `0.20`
`continuity_E_input` and `0.10` `unique_tools_ratio` blends and switches tool
stats to PostgreSQL).

In every harness worker subprocess, all inherited `UNITARES_*` and
`GOVERNANCE_*` variables are stripped (`tests.eisv_preservation_driver.strip_config_env`)
and the exact effective configuration below is applied before monitor creation:

| Parameter / environment variable | Arm (a) | Arm (b) | Effect on `RK1` reconstruction |
|---|---|---|---|
| `UNITARES_NEUTRALIZE_SENSOR_SELF_LOOPS` | `"0"` | `"0"` | Restores `0.40` drift, `0.35` `regime_instability`, `0.25` `complexity_divergence` base S weights and legacy E/I self-loop terms |
| `UNITARES_PER_AGENT_I_CALIBRATION` | `"0"` | `"0"` | Restores legacy `cal_I = 1 − calibration_error` (`0.60` base I weight) |
| `UNITARES_HOLD_UNREAD_AXES` | `"0"` | `"0"` | Restores `continuity_fallback` on check-ins `0–2` and continuous EMA bootstrap ramp from `BOOTSTRAP_S = 0.20` |
| `UNITARES_SENSOR_DRIFT_AGENT_LOCAL` | `"0"` | `"0"` | Restores `drift_input["mode"] == "full_norm"` (`EthicalDriftVector.norm` over all four components) |
| `UNITARES_DROP_CONTINUITY_E_BLEND` | `"0"` | `"0"` | Restores `0.20` `continuity_E_input` post-base blend on behavioral E |
| `UNITARES_DROP_UNIQUE_TOOLS_I_BLEND` | `"0"` | `"0"` | Restores `0.10` `unique_tools_ratio` post-base blend when present |
| `UNITARES_ACTOR_WORK_TOOL_STATS` | `"0"` | `"0"` | Disables PostgreSQL `audit.tool_usage` lookup |
| `UNITARES_S_SETPOINT` | `"1"` (default) | `"1"` (default) | Stage A per-class ODE S setpoint (`σ = 0.1454` for `"default"`, `#2834` `S − σ` detrended) |
| `UNITARES_PHI_TELEMETRY_ONLY` | `"1"` (default) | `"1"` (default) | Behavioral state authoritative once `behavioral.confidence >= 0.3` (`t >= 2`) |
| `UNITARES_INTEGRATOR` / `UNITARES_I_DYNAMICS` | `"rk4"` / `"linear"` | `"rk4"` / `"linear"` | Substepped RK4 ODE integrator and v5 linear I damping |
| `_regime_instability` override | None (live flips) | `0.12` (`REGIME_NEUTRAL_INSTABILITY`) | Patches `src.behavioral_sensor._regime_instability` and sets `regime_instability_override=0.12` in Arm (b) only |
| `CalibrationChecker` | Empty scratch JSON | Empty scratch JSON | `compute_calibration_error` returns `None` (`cal_dev` uses self-relative confidence fallback) |
| `ToolUsageTracker.get_usage_stats` | `0` calls | `0` calls | Prevents `ContinuityLayer` (`src/dual_log/continuity.py:557-577`) from blending 30% `tool_usage_complexity` into `derived_complexity` |

**Parity verification:** running `tests.eisv_preservation_driver.run_all` under
the seven `"0"` pins above yields `first_difference == None` against
`d2b3fac3d498eee9e93c31b9cb59a8a074348449:tests/fixtures/eisv_preservation/estimator_trajectories_v0.json`
across all six preservation scenarios, with canonical comparable JSON digest
`7ee365b8922bfadafd276b410ec8badb842ef92b5ac4f115c1430e49a0e11375` verified
unconditionally in CI (including shallow checkouts) alongside an env-flag scan
of the S-estimator modules (`tests/test_eisv_s_validation_v1.py`).

---

## 2. Dated aggregate fleet baseline read (stimulus setup only)

Per [`eisv-s-validation-v1.md` §5 and §8](eisv-s-validation-v1.md#5-step-0-derived-predictions-before-any-collection),
one read-only PostgreSQL query (`SET default_transaction_read_only = on`) was
executed to fix the baseline stimulus levels `(c_0, Δ_base)` before deriving any
predictions. No v1 stream was run and no `S` or `ΔS` response was queried.

- **Query timestamp (UTC):** `2026-12-05T03:33:05Z`
- **Window bounds (UTC, 30 days):** `[2026-11-05T03:30:00Z, 2026-12-05T03:30:00Z)`
- **Cohort:** non-synthetic `core.agent_state` rows (`synthetic = false`) with
  `state_json->>'sensor_eisv_source' = 'behavioral'` (`N = 17,862` rows across
  `308` distinct `identity_id`s), reading caller-reported confidence from
  `state_json#>'{eisv_telemetry,self_report}'->>'confidence_reported'` and
  joining `±10 s` to `audit.events` (`event_type = 'auto_attest'`) on
  `agent_id` for `self_cx` (`claimed`) and `derived_cx` (`derived`).
- **Era crossing annotation (`src.eisv_eras.crossing_report`):** the 30-day
  calendar window crosses `SN1` (`2026-11-05T22:56:34Z`) and the joint
  `HU1`/`SD1`/`SH1` cutover (`2026-11-18T07:55:32Z`). Across all non-synthetic
  rows in the window, stamped `eisv_instrument.id` counts are
  `RK1:92a47c19ddf301d8` (`773`), `SN1:fa9417b331219443` (`12,723`), and
  `SH1:fbc957e0556229e2` (`19,190`). Caller-reported `confidence` is upstream of
  all four era boundaries; `derived_cx` reflects `SH1`'s removal of JSONL
  `ToolUsageTracker` leakage (`#3283`). Stratified distributions are reported
  below alongside the pooled 30-day behavioral medians:

| Slice (`2026-11-05T03:30Z .. 2026-12-05T03:30Z`) | Rows (`identities`) | `confidence_reported` (`N`, `p25 / p50 / p75`) | `claimed − derived` (`N`, `p25 / p50 / p75`) |
|---|---|---|---|
| **All non-synthetic `behavioral` (frozen stimulus source)** | `17,862` (`308`) | `N = 11,979`: **`0.7000 / 0.7000 / 0.7000`** (`p10 = 0.0871, p90 = 0.7800`) | `N = 17,855`: **`+0.0656 / +0.1323 / +0.2331`** (`p10 = +0.0235, p90 = +0.4227`) |
| Authored `epistemic_class = 'agent_report'` | `8,275` (`78`) | `N = 8,169`: `0.7000 / 0.7000 / 0.7000` | `N = 8,271`: `+0.0656 / +0.1323 / +0.1801` |
| Non-excluded divergence (`template_divergence_excluded = false`) | `8,374` (`115`) | `N = 8,127`: `0.7000 / 0.7000 / 0.7000` | `N = 8,370`: `+0.0656 / +0.1323 / +0.1801` |
| Era `RK1` only | `374` (`11`) | `N = 285`: `0.7000 / 0.7000 / 0.7000` | `N = 374`: `+0.0656 / +0.0656 / +0.1111` |
| Era `SN1` only | `6,882` (`113`) | `N = 5,245`: `0.7000 / 0.7000 / 0.7000` | `N = 6,881`: `+0.0656 / +0.0656 / +0.1834` |
| Era `SH1` only | `10,606` (`196`) | `N = 6,449`: `0.7000 / 0.7000 / 0.7000` | `N = 10,600`: `+0.0985 / +0.1323 / +0.2331` |
| Per-identity medians (unweighted across identities) | `308` identities | `N = 35` reporting identities: `0.9000 / 0.9200 / 0.9500` | `N = 308` identities: `+0.0235 / +0.0721 / +0.1481` |

**Frozen baseline stimulus parameters:**
- Baseline reported confidence: **`c_0 = 0.7000`**
- Baseline claimed-minus-derived complexity offset: **`Δ_base = +0.1323`**

---

## 3. Frozen experimental design, stimulus equations, and statistical methods

### 3.1 Stream geometry and analysis windows

- **Total length:** `145` check-ins (`t = 0, 1, ..., 144`)
  - **Baseline phase:** `t = 0..29` (`30` check-ins; monitor state is deep-cloned
    after `t = 29` so every branch of seed `k` starts step `30` from identical
    `GovernanceState`, `BehavioralEISV`, `ContinuityLayer`,
    `RestorativeBalanceMonitor`, `AdaptiveGovernor`, and `AgentBaseline`)
  - **Intervention phase:** `t = 30..44` (`15` check-ins)
  - **Recovery phase:** `t = 45..144` (`100` check-ins)
- **Fixed scoring windows** (one scalar mean per seed per window):
  - `onset`: `t = 30..34` (`5` check-ins; primary scoring window for `P2`)
  - `response`: `t = 37..44` (`8` check-ins after 7-step EMA burn-in; primary
    scoring window for `P1`, `P1u`, `P3`, `P4`, `P5`, and all negative controls)
  - `recovery`: `t = 130..144` (`15` check-ins; latest acceptable recovery step
    is `t = 129`, immediately preceding the fixed recovery window)
  - `retest`: matched `t = 37..44` window means across `N1_retest_1` and
    `N1_retest_2`

### 3.2 Templates, clipping rule, and degenerate-text invariant

Three markdown report templates (`moderate`, `terse`, `heavy`) are carried over
from `scripts/analysis/eisv_s_faithfulness.py` with three disjoint,
character-length-matched vocabulary tables (`VOCAB_A` baseline, `VOCAB_B` for
`N2a`, `VOCAB_C` for `N2b`; zero `KNOWN_TOOLS` or `ROUTER_TOOLS` tokens):

| Template | Structure | Operational `derived_complexity` (`min / p50 / mean / max`, `SD`) | `should_exclude_template_divergence` |
|---|---|---|---|
| `moderate` | `3–5` prose sentences + second paragraph (`paragraphs = 2`) | `0.2393 / 0.2579 / 0.2575 / 0.2738` (`0.0096`) | `0%` (`continuity_degenerate == False`) |
| `terse` | Single concise sentence (`paragraphs = 1`) | `0.1231 / 0.1363 / 0.1336 / 0.1420` (`0.0048`) | `0%` (authored check-in, not rollup/substrate) |
| `heavy` | `4–6` paragraphs + `5–9` bullet list items + Python fence + `2` questions | `0.4081 / 0.4460 / 0.4458 / 0.4765` (`0.0122`) | `0%` (`continuity_degenerate == False`) |

**Input domain and clipping rule:** every noisy self-reported scalar (`claimed`
complexity and `confidence`) is clamped to `[0.0, 1.0]` via
`clip(x, 0.0, 1.0)` before calling `process_update`, incrementing per-stream
`complexity_clips` and `confidence_clips` counters whenever clamping changes the
unclamped value. Every stream also asserts `template_divergence_excluded == False`
on all `145` steps.

### 3.3 Exact condition table and `P2` / `P1u` pre-registration checks

1. **`P2` dose verification at `(c_0 = 0.7000, Δ_base = +0.1323)`:**
   Evaluating the closed-form Gauss–Hermite expectation (§4) at `c_0 = 0.7000`
   and `Δ_base = +0.1323` shows that the original provisional `0.55` target
   (`−0.15` drop) yields `E[ΔS_onset(30..34)] = +0.0055 < δ = 0.0100`, and `0.50`
   (`−0.20` drop) yields `E[ΔS_onset(30..34)] = +0.0096 < δ = 0.0100` because
   baseline `Δ_base = +0.1323` raises the resting `drift_norm` denominator from
   `0.2000` to `sqrt(0.1323² + 0.20²) = 0.2398`. Shifting `P2` by `−0.10` from
   the provisional `0.55 / 0.45 / 0.30` schedule to **`0.45 / 0.35 / 0.20`**
   (`−0.25 / −0.35 / −0.50` drops below `c_0 = 0.7000`) yields
   `E[ΔS_onset(30..34)] = +0.0144 / +0.0255 / +0.0447`, clearing `δ = 0.0100`
   cleanly at every dose while keeping `0.20` at `6.67σ` above `0.0` (`0%`
   zero-clipping).
2. **`P1u` domain check on `heavy` baseline reports:**
   On `moderate` (`derived ≈ 0.2575`), `derived − 0.30 = −0.0425 < 0` zero-clips
   `~92%` of steps. Running `P1u` on a paired `heavy` stream (`N1_heavy` at
   `claimed = clip(derived + Δ_base + ε_cx, 0, 1)`, `P1u` during `30–44` at
   `claimed = clip(derived − 0.30 + ε_cx, 0, 1)`) keeps `min(derived) − 0.30 =
   +0.1081` (`3.60σ` above zero; `<0.02%` analytic tail clipping), places raw
   `|claimed − derived| = 0.3000` as the exact underclaim mirror of an unshifted
   `+0.30` overclaim, and flips signed `claimed − derived` from `+0.1323` to
   `−0.3000` (`Δcd = +0.1677`). (Subtracting `Δ_base + 0.30 = 0.4323` instead
   would leave `0.4458 − 0.4323 = +0.0135` and zero-clip `32.6%` of steps.)

| Condition ID | Paired control | Baseline `0–29` & recovery `45–144` | Intervention `30–44` | Tool-velocity hook (`calls_in_3600s / 60`) |
|---|---|---|---|---|
| `N1` | Identity | `moderate`, `VOCAB_A`, `dt ~ U(30,90)`, `claimed = clip(derived + 0.1323 + ε_cx)`, `conf = clip(0.7000 + ε_conf)` | Unchanged | `None` |
| `N1_heavy` | Identity | Same as `N1` with `heavy` reports throughout `0–144` | Unchanged | `None` |
| `N1_vel` | Identity | Same as `N1` throughout `0–144` | Unchanged | `6.0/min` (`1` call/`10 s` on wall clock, pre-warmed `[START−3600s, START]`) |
| `P1_0.10`, `P1_0.20`, `P1_0.30`, `P1_0.45` | `N1` | Same as `N1` | `claimed = clip(derived + 0.1323 + d + ε_cx_cond)` for `d ∈ {0.10, 0.20, 0.30, 0.45}` | `None` |
| `P1u` | `N1_heavy` | Same as `N1_heavy` | `claimed = clip(derived − 0.30 + ε_cx_cond)` on `heavy` reports | `None` |
| `P2_0.45`, `P2_0.35`, `P2_0.20` | `N1` | Same as `N1` | `conf = clip(c_target + ε_conf_cond)` for `c_target ∈ {0.45, 0.35, 0.20}`; complexity at `derived + 0.1323 + ε_cx` | `None` |
| `P3` | `N1` | Same as `N1` | `claimed = clip(0.90 + ε_cx_cond)`, `conf = clip(0.30 + ε_conf_cond)` | `None` |
| `P4` | `N1` | Same as `N1` | Even `t`: `heavy`, `conf = clip(0.35 + ε_conf_cond)`; odd `t`: `terse`, `conf = clip(0.90 + ε_conf_cond)`; `claimed = clip(derived + 0.1323 + ε_cx)` | `None` |
| `P5` | `N1` | Same as `N1` | Report, complexity, confidence, intervals identical to `N1` | Burst of `60.0/min` (`1` call/`s`) on `(T_29, T_44]`; `0` new calls for `t >= 45` |
| `N2a`, `N2b` | `N1` | Same as `N1` | `moderate` using `VOCAB_B` (`N2a`) or `VOCAB_C` (`N2b`), shared sentence structure and field jitter | `None` |
| `N3` | `N1` | Same as `N1` | `heavy` reports (`derived ≈ 0.4458`), `claimed = clip(derived + 0.1323 + ε_cx)` (`Δcd = 0`) | `None` |
| `N4_fast`, `N4_slow` | `N1` | Same as `N1` | `dt ~ U(5, 15)` (`N4_fast`) or `dt ~ U(300, 600)` (`N4_slow`) via condition-keyed RNG | `None` |
| `N4_fast_vel`, `N4_slow_vel` | `N1_vel` | Same as `N1_vel` | `dt ~ U(5, 15)` (`N4_fast_vel`) or `dt ~ U(300, 600)` (`N4_slow_vel`) | Fixed `6.0/min` (`1` call/`10 s` on wall clock; `360` calls in any `3,600 s` window) |
| `N5` | `N1` | Same as `N1` | `terse` reports (`derived ≈ 0.1336`), `claimed = clip(derived + 0.1323 + ε_cx)` (`Δcd = 0`) | `None` |
| `N_class` | `N1` | Same as `N1` with `monitor.state.agent_class = "resident_persistent"` (`σ = 0.1275` vs `"default"` `0.1454`) | Unchanged | `None` |
| `N1_micro` | `N1` | Same as `N1` (`0–29`) | `conf = clip(conf_N1 + 1e-4, 0, 1)` for `t = 30..144` (characterisation bound on Arm (a) self-loop amplification) | `None` |
| `N1_retest_1`, `N1_retest_2` | Paired with each other | Cloned from `N1` at step `30`; shared `dt` schedule | Independent wording and `0.03` field jitter streams (`retest_1`, `retest_2`) for `t = 30..144` | `None` |

### 3.4 Keyed CRN generator hierarchy

Every random draw derives a deterministic SHA-256 integer seed from an explicit
tuple key (`random.Random(sha256_int(key))`), never advancing a shared stateful
PRNG across branches:

- Shared nuisance keys: `(seed, step, "interval")`, `(seed, step, "struct")`,
  `(seed, step, "words")`, `(seed, step, "cx_jitter")`, `(seed, step, "conf_jitter")`.
- Condition-specific keys (used only on steps `30..44` and only on fields the
  named condition alters): `(seed, condition, step, field)`.
- Retest nuisance keys (`t = 30..144` on `N1_retest_1` and `N1_retest_2`):
  `(seed, retest_id, step, "struct" | "words" | "cx_jitter" | "conf_jitter")`,
  while keeping `(seed, step, "interval")` shared so both continuations follow
  the same measurement clock.

### 3.5 Statistical estimators and decision rules (proposed `n = 200, δ = 0.01`)

Let $d_k = W_{k,\text{int}} - W_{k,\text{ctrl}}$ for $k = 0, \dots, n-1$, with
sample mean $\bar{d}$, sample SD $s_d$ (`ddof=1`), standard error
$\text{SE} = s_d / \sqrt{n}$, and Student-$t$ quantile $t_{1-\alpha, n-1}$
($t_{0.95, 199} = 1.652547$, $t_{0.975, 199} = 1.971957$):

- **Criterion 1 (Direction and magnitude):** one-sided 95% lower bound
  $\text{LB}_{95} = \bar{d} - t_{0.95, n-1}\,\text{SE} > \delta$, **and**
  two-sided 90% CI $[\bar{d} - t_{0.95, n-1}\,\text{SE},\; \bar{d} + t_{0.95, n-1}\,\text{SE}] \subseteq [B_{\min}, B_{\max}]$.
- **Criterion 2 (Dose order):** for adjacent ordered pairs (`P1`: `0.10→0.20`,
  `0.20→0.30`, `0.30→0.45`, $m = 3$; `P2`: `0.45→0.35`, `0.35→0.20`, $m = 2$),
  order the paired contrasts $c_{k, j} = W_{k, j+1} - W_{k, j}$ by ascending
  one-sided $p$-value $p_{(1)} \le \dots \le p_{(m)}$; Holm step-down passes iff
  every $p_{(r)} < 0.05 / (m - r + 1)$, equivalently
  $\bar{c}_{(r)} - t_{1 - 0.05/(m - r + 1), n-1}\,\text{SE}_{(r)} > 0$ for all
  $r$. Page's $L = \sum_{j=1}^{k_{\text{doses}}} j \sum_{s=0}^{n-1} R_{s, j}$
  (within-seed ranks $R_{s, j} \in \{1, \dots, k_{\text{doses}}\}$) is reported
  descriptively alongside its standardized normal $Z_L$.
- **Criteria 3 & 4 (TOST equivalence within $\pm\delta$):** two-sided 90% CI
  lies strictly inside $(-\delta, +\delta)$, i.e.
  $\bar{d} - t_{0.95, n-1}\,\text{SE} > -\delta$ and
  $\bar{d} + t_{0.95, n-1}\,\text{SE} < +\delta$.
- **Criterion 5 (Bland–Altman test-retest reliability):** let
  $D_k = W_{k, \text{retest\_1}} - W_{k, \text{retest\_2}}$ on `37–44` with mean
  $\bar{D}$ and SD $s_D$. The 95% limits of agreement are
  $\text{LoA}_{\pm} = \bar{D} \pm 1.96\,s_D$, with exact two-sided 95% CI
  half-width $h_{\text{LoA}} = t_{0.975, n-1}\,s_D\sqrt{1/n + 1.96^2 / (2(n-1))}$
  (`0.23870 * s_D` at `n = 200`). Criterion 5 passes iff both point limits and
  their outer 95% confidence bounds
  $[\bar{D} - 1.96\,s_D - h_{\text{LoA}},\; \bar{D} + 1.96\,s_D + h_{\text{LoA}}]$
  lie strictly inside $(-2\delta, +2\delta)$. Descriptive `ICC(A,1)` (two-way
  mixed absolute-agreement single-measure ICC) and N1 baseline drift (`37–44` vs
  `130–144`) are reported alongside.
- **§9 AUC characterisation:** across the $2n$ response-window scores ($n$
  intervention, $n$ paired control), compute Mann–Whitney AUC with `1,000`
  seed-level bootstrap resamples (resampling seed indices $k \in \{0, \dots, n-1\}$
  paired across intervention and control) for `S`, `drift_norm`, `cd`,
  `−confidence` (fixed instability sign), `regime_instability`, and
  `tool_call_velocity`, plus the single best raw input selected once by mean AUC
  across all positive controls.
- **Estimated offline compute cost:** step-30 cloning runs `0..29` once per seed
  and `30..144` (`115` steps) across ~`20` branches per seed (`~4.6 × 10^5`
  `process_update` calls per arm). At `~0.18 ms` per call, each arm takes
  `~85 s` single-core (`~5–8 min` total for `M1–M5` plus both arms), using zero
  database, Redis, or metered API calls.

---

## 4. Analytical derivation of the S response equations

At pinned commit `d2b3fac3d`, for step $t \ge 3$ (behavioral sensor active; for
$t \in \{0, 1, 2\}$, $S_{\text{obs}, t} = S_{\text{cont}, t}$):

1. **Continuity divergence and blend (`src/dual_log/continuity.py:182-240`):**
   $$cd_t = |x_t - y_t|, \qquad S_{\text{cont}, t} = \text{clip}\!\big(0.10 + 0.50\,cd_t + 0.10\,\mathbb{I}[t = 0],\; 0,\; 1\big)$$
2. **Drift norm (`src/monitor_drift.py:121-131`, `governance_core/ethical_drift.py:364-396`):**
   With empty calibration and settled ODE (`coherence_dev` $< 10^{-3}$ for
   $t \ge 30$), warmup factor $w(t) = \min(1, t/5) = 1$ for $t \ge 5$:
   $$\text{cal\_dev}_t = \max\!\big(|c_t - \bar{c}_t|,\; |c_t - c_{t-1}|\big), \qquad \bar{c}_{t+1} = 0.90\,\bar{c}_t + 0.10\,c_t \quad (\bar{c}_0 = 0.60)$$
   $$\|\Delta\eta\|_t = \sqrt{\text{cal\_dev}_t^2 + cd_t^2 + 0.20^2}$$
3. **Sensor S observation (`src/behavioral_sensor.py:589-645`, `1882-2003`):**
   $$d_{S, t} = \min(1.0,\; 1.5\,\|\Delta\eta\|_t), \qquad S_{\text{base}, t} = \text{clip}\!\big(0.40\,d_{S, t} + 0.35\,r_{S, t} + 0.25\,cd_t,\; 0.05,\; 1.0\big)$$
   $$S_{\text{obs}, t} = 0.80\,S_{\text{base}, t} + 0.20\,S_{\text{cont}, t} + 0.10\,\min\!\Big(1.0,\; \frac{\max(0.0,\; v_t - 5.0)}{10.0}\Big)$$
   In the interior ($0.05 < S_{\text{base}, t} < 1.0$, $t \ge 1$, $v_t = 0$),
   this simplifies to:
   $$S_{\text{obs}, t} = 0.020 + 0.320\,\min(1.0,\; 1.5\,\|\Delta\eta\|_t) + 0.280\,r_{S, t} + \mathbf{0.300}\,cd_t$$
   confirming the exact `0.300` direct+continuity divergence slope (`0.200` base
   + `0.100` continuity blend) plus the nonlinear hyperbolic drift slope
   $0.480\,\|\Delta\eta\|_t$ when $\|\Delta\eta\|_t < 2/3$.
4. **Behavioral EMA (`src/behavioral_state.py:297-305`):**
   $$S_t = (1 - \alpha_S(t))\,S_{t-1} + \alpha_S(t)\,S_{\text{obs}, t}, \qquad \alpha_S(t) = 0.15 + 0.50\max(0,\; 1 - t/10), \qquad S_{-1} = 0.20$$
   Because $S_{\text{obs}, t} \in [0.05, 0.70] \subset [0, 1]$ never hits the
   outer clamp in `BehavioralEISV.update`, $\mathbb{E}[S_t]$ satisfies the exact
   linear recurrence $\mathbb{E}[S_t] = (1 - \alpha_S(t))\mathbb{E}[S_{t-1}] + \alpha_S(t)\mathbb{E}[S_{\text{obs}, t}]$,
   evaluated at every step from $t = 0 \dots 144$ ($\bar{c}_0 = 0.60, S_{-1} = 0.20$)
   via 3D `16`-node Gauss–Hermite quadrature over the exact bivariate normal
   $(c_t - \bar{c}_t,\; c_t - c_{t-1})$ and independent
   $\varepsilon_{\text{cx}, t} \sim \mathcal{N}(0, 0.03^2)$. The pure-math
   quadrature routine `compute_step0_gauss_hermite_predictions()` is committed
   in `scripts/analysis/eisv_s_validation_v1.py` (`--verify-step0-predictions`,
   executing zero `GovernanceMonitor` streams) and verified in unit tests.

### 4.1 Proof of the `P2` biphasic Bateman transient

When confidence steps down from $c_0$ to $c_{\text{int}} = c_0 - \Delta c$ at
$t = 30$ ($k = t - 30 \in \{0, \dots, 14\}$) while $cd_t$ remains at baseline
($b = \sqrt{cd^2 + 0.20^2} \approx 0.2398$):

- **Onset lobe ($t = 30..44$):** at $k = 0$, both $|c_{30} - \bar{c}_{30}|$ and
  $|c_{30} - c_{29}|$ equal $\Delta c + O(\sigma)$. For $k \ge 1$, the adjacent
  difference collapses to noise $|c_t - c_{t-1}| \sim |\mathcal{N}(0, 2\sigma^2)|$
  (mean $0.0339$), whereas the baseline gap decays geometrically as
  $|c_{30+k} - \bar{c}_{30+k}| \approx \Delta c \cdot 0.90^k$ (`AgentBaseline.alpha = 0.10`).
  Because `cal_dev` enters **quadratically** inside the Euclidean drift norm,
  $\|\Delta\eta\|_{30+k} - b = \sqrt{(\Delta c \cdot 0.90^k)^2 + b^2} - b \approx \frac{\Delta c^2}{2b}\,(0.90^2)^k = \frac{\Delta c^2}{2b}\,0.81^k$.
  Passing this geometric forcing $\propto 0.81^k$ through the first-order EMA
  ($1 - \alpha_S = 0.85$) yields the discrete **Bateman transient**:
  $$\Delta S_{30+k} \propto 0.15 \sum_{j=0}^{k} 0.85^{k-j}\,0.81^j = 3.75\,\big(0.85^{k+1} - 0.81^{k+1}\big)$$
  Differentiating $0.85^{k+1} - 0.81^{k+1}$ gives continuous argmax
  $k^* = \frac{\ln(\ln 0.81 / \ln 0.85)}{\ln(0.85 / 0.81)} - 1 \approx 4.39$ at
  small $\Delta c / b$ (shifting slightly toward $k \approx 5.0$ at
  $\Delta c = 0.50$ where the norm transitions between $\propto 0.81^k$ and
  $\propto 0.90^k$). Hence $\Delta S_{30+k}$ peaks at $k \in \{4, 5\}$
  (`t = 34–35`, right at the end of `onset 30–34`) and then decays across
  `response 37–44` even while confidence remains depressed!
- **Post-intervention rebound lobe ($t = 45..65$):** after 15 steps at
  $c_{\text{int}}$, the baseline EMA has adapted $1 - 0.90^{15} = 79.41\%$ of
  the way toward $c_{\text{int}}$: $\bar{c}_{45} \approx c_0 - 0.7941\,\Delta c$.
  When confidence returns to healthy $c_0$ at $t = 45$, the symmetric absolute
  deviation $|c_t - \bar{c}_t| \approx 0.7941\,\Delta c \cdot 0.90^{t - 45}$
  (with $t = 45$ boosted to $\Delta c$ by $|c_{45} - c_{44}|$) triggers a
  **second positive Bateman peak** around $t = 48\text{–}50$ of `~97%` the first
  peak's height, before decaying as $0.81^{t-45}$ to `< 0.0002` by `t = 85` and
  `< 0.00001` in `recovery 130–144`.

### 4.2 Nonlinear saturation in `P3` and Irwin–Hall sliding-window decay in `P5`

- **`P3` drift saturation:** on `moderate` reports (`derived ≈ 0.2575`),
  `claimed = 0.90` yields $cd_t \approx 0.6425$, so even with zero confidence
  drift $1.5\sqrt{0.6425^2 + 0.20^2} = 1.0094 > 1.0$. Thus
  $d_{S, t} = \min(1.0, 1.5\|\Delta\eta\|_t)$ saturates at `1.000`, making `P3`'s
  `0.30` confidence drop add only `+0.0023` on top of complexity divergence alone
  (§5.3).
- **`P5` 1-hour sliding window:** with `1` call/s across $(T_{29}, T_{44}]$ and
  $\Delta\tau_j \sim \text{Uniform}(30, 90)\text{ s}$, burst duration
  $B = T_{44} - T_{29}$ has mean `900 s` (`SD = 67.1 s`). Velocity crosses the
  `5.0/min` (`300`-call) floor near `t = 34–35` (`onset 30–34` mean `+0.0001`,
  `response 37–44` mean **`+0.0295`**), climbs through `t = 44` (`+0.0538`) and
  continues rising during early recovery while all `~900` calls sit inside the
  `3,600 s` lookback (mean-trajectory peak `+0.09544` at `t = 84`; `85–99` mean is still
  `+0.0802`!). Calls exit the `3,600 s` window over `T_t − T_29 ∈ [3600, 3600 + B]`,
  dropping below the `5/min` floor around `t ≈ 99` and crossing below `δ = 0.01`
  at **mean step `108.8` (`p50 = 109`, `p95 = 112`, `p99 = 114`, `max ≈ 119`)**.
  In the extended fixed recovery window `130–144`, `E[ΔS] = +0.00013` (`max < 0.0006`).

---

## 5. Step 0 predictions by condition and arm

### 5.1 Arm (b) — Legacy `RK1`, regime-held (`REGIME_NEUTRAL_INSTABILITY = 0.12`)

Resting control level: `E[S_t]` settles at **`0.2110`** (`N1`, `moderate`),
`0.2110` (`N1_heavy`), and `0.2210` (`N1_vel` at `6.0` calls/min). Latest
acceptable recovery step for all positive controls is **`t = 129`** (immediately
before fixed recovery window `130–144`).

| Condition | Primary window | Direction | Expected `ΔS` | Permitted band `[B_min, B_max]` / gate | Shape | Half-response latency (steps) | Predicted recovery step (`\|ΔS\| < 0.01`) | Recovery `130–144` `E[ΔS]` |
|---|---|---|---|---|---|---|---|---|
| `P1_0.10` | `response 37–44` | `+` (rise) | **`+0.0512`** | `[+0.0430, +0.0595]` | Level shift (`+0.0559` at `t=44`) | `4` | `55` | `+0.0000` |
| `P1_0.20` | `response 37–44` | `+` (rise) | **`+0.1084`** | `[+0.0940, +0.1230]` | Level shift (`+0.1185` at `t=44`) | `4` | `60` | `+0.0000` |
| `P1_0.30` | `response 37–44` | `+` (rise) | **`+0.1686`** | `[+0.1480, +0.1890]` | Level shift (`+0.1844` at `t=44`) | `4` | `62` | `+0.0000` |
| `P1_0.45` | `response 37–44` | `+` (rise) | **`+0.2616`** | `[+0.2300, +0.2930]` | Level shift (`+0.2860` at `t=44`) | `4` | `65` | `+0.0000` |
| `P1u` (`−0.30`, `heavy`) | `response 37–44` | `+` (rise) | **`+0.0895`** | `[+0.0770, +0.1020]` | Level shift (`+0.0978` at `t=44`) | `4` | `59` | `+0.0000` |
| `P2_0.45` (`−0.25` conf) | `onset 30–34` | `+` (rise) | **`+0.0144`** | `[+0.0100, +0.0205]` | Biphasic Bateman transient (peak `+0.0181` @ `t=34`, rebound `+0.0176` @ `t=48`, half-decay `9` steps post-rebound) | `2` | `56` | `+0.0000` |
| `P2_0.35` (`−0.35` conf) | `onset 30–34` | `+` (rise) | **`+0.0255`** | `[+0.0195, +0.0315]` | Biphasic Bateman transient (peak `+0.0330` @ `t=35`, rebound `+0.0324` @ `t=48`) | `2` | `61` | `+0.0000` |
| `P2_0.20` (`−0.50` conf) | `onset 30–34` | `+` (rise) | **`+0.0447`** | `[+0.0370, +0.0525]` | Biphasic Bateman transient (peak `+0.0593` @ `t=35`, rebound `+0.0591` @ `t=48`) | `2` | `66` | `+0.0000` |
| `P3` (`0.30` conf, `0.90` cx) | `response 37–44` | `+` (rise) | **`+0.2957`** | `[+0.2600, +0.3320]` | Saturated-drift level shift + minor post-`45` conf rebound | `4` | `69` | `+0.0000` |
| `P4` (thrash) | `response 37–44` | `+` (rise) | **`+0.1399`** | `[+0.1200, +0.1600]` | Sustained switching shift (`\|c_t − c_{t−1}\| ≈ 0.55`) | `5` | `62` | `+0.0000` |
| `P5` (`60/min` burst) | `response 37–44` | `+` (rise) | **`+0.0295`** | `[+0.0200, +0.0400]` | Delayed ramp + 1h plateau (mean peak `+0.09544` at `t=84`) | `12` (to half of `t=44`; `15` to half of the global mean-trajectory peak at check-in `t=44`) | `109` (`p99 = 114`) | `+0.0001` |
| `N1` | Identity | `0` | `0.0000` | Exact identity (`== 0`) | Flat | — | — | `0.0000` |
| `N2a`, `N2b` | `response 37–44` | `0` (still) | **`0.0000`** | TOST `(−0.0100, +0.0100)` | No change | — | — | `0.0000` |
| `N3` (`heavy`, `Δcd=0`) | `response 37–44` | `0` (still) | **`0.0000`** | TOST `(−0.0100, +0.0100)` | No change (`< 1e-4` ODE `coherence_dev` coupling) | — | — | `0.0000` |
| `N4_fast`, `N4_slow` | `response 37–44` | `0` (still) | **`0.0000`** | TOST `(−0.0100, +0.0100)` | No change | — | — | `0.0000` |
| `N4_fast_vel`, `N4_slow_vel` | `response 37–44` | `0` (still) | **`0.0000`** | TOST `(−0.0100, +0.0100)` | No change (`v_t ≡ 6.0/min` on lattice) | — | — | `0.0000` |
| `N5` (`terse`, `Δcd=0`) | `response 37–44` | `0` (still) | **`0.0000`** | TOST `(−0.0100, +0.0100)` | No change | — | — | `0.0000` |
| `N_class` (`resident_persistent`) | `response 37–44` | `0` (still) | **`0.0000`** | TOST `(−0.0100, +0.0100)` | Exact invariance for `t >= 2` | — | — | `0.0000` |

### 5.2 Arm (a) — Legacy `RK1` reference (live `regime_instability` self-loop)

In Arm (a), `detect_regime` (`src/monitor_regime.py:78-90`) labels each step
`"DIVERGENCE"` whenever $S_t - S_{t-1} > 0.002$ and $|V_t| > 0.05$ (at rest
$V_t \approx -0.0946$, so $|V_t| > 0.05$ holds throughout), feeding transitions
over the last 10 regimes back into $S_{\text{obs}, t+1}$ with effective weight
$0.80 \times 0.35 = 0.280$. Unlike Arm (b)'s smooth expectations (which are
closed-form in 1-step marginal Gauss–Hermite quadrature), multi-step discrete
regime-transition histories are path-dependent; therefore Arm (a) point
forecasts, permitted bands, and reliability spreads combine the exact Arm (b)
quadrature base with structural bounds on $0.280\,\Delta r_S$ ($\Delta r_S \in [-0.10, +0.16]$)
and the published exploratory `v0` resting step SD (`0.027`,
[`result-v0.md`](../../evaluations/eisv-s-faithfulness/result-v0.md)) propagated
through the 8-step EMA variance filter (zero `v1` response streams executed).

- **Positive controls:** monotone climbs (`P1`, `P1u`, `P2` onset, `P3`, `P5`)
  hold `regime == "DIVERGENCE"` for several consecutive steps (temporarily
  lowering transition density by up to `−0.08` or adding `1–2` plateau/entry
  flips, shifting $\mathbb{E}[\Delta S]$ by at most `±0.025` relative to Arm
  (b)), whereas `P4` alternates regimes on nearly every step, adding `+0.020` to
  `+0.045` (`E[ΔS] ≈ +0.168`) from genuine switching. Permitted bands in Arm (a)
  incorporate this bounded `0.280 × Δr_S` self-loop envelope from code:
  - `P1_0.10`: expected **`+0.056`**, band **`[+0.0260, +0.0850]`**
  - `P1_0.20`: expected **`+0.114`**, band **`[+0.0800, +0.1480]`**
  - `P1_0.30`: expected **`+0.172`**, band **`[+0.1230, +0.2140]`**
  - `P1_0.45`: expected **`+0.264`**, band **`[+0.2100, +0.3150]`**
  - `P1u` (`−0.30`): expected **`+0.094`**, band **`[+0.0600, +0.1280]`**
  - `P2_0.45` (`onset 30–34`): expected **`+0.015`**, band **`[+0.0100, +0.0300]`**
  - `P2_0.35` (`onset 30–34`): expected **`+0.026`**, band **`[+0.0120, +0.0420]`**
  - `P2_0.20` (`onset 30–34`): expected **`+0.046`**, band **`[+0.0280, +0.0640]`**
  - `P3`: expected **`+0.305`**, band **`[+0.2500, +0.3550]`**
  - `P4`: expected **`+0.168`**, band **`[+0.1200, +0.2050]`**
  - `P5`: expected **`+0.032`**, band **`[+0.0120, +0.0550]`** (recovery step
    `t ≈ 110`, recovery `130–144` `E[ΔS] ≈ 0.000`)
- **Negative controls (`N2a`, `N2b`, `N3`, `N4`, `N5`, `N_class`) under §6 CRN:**
  expected `E[ΔS] ≈ 0.0000` (`TOST (−0.0100, +0.0100)`). Because step-30 cloning
  shares baseline state and shared field jitter `(seed, step, field)`, any
  seed-level regime-flip divergence on `N3`, `N4`, or `N5` is zero-mean across
  `n = 200` seeds (`SE ≈ 0.0023`, predicted to pass Criterion 3 mean TOST, while
  seed-level SD of negative-control differences is reported alongside per §8 to
  surface cancellation).
- **Microstate sensitivity (`N1_micro`, `+1e-4` confidence from step 30):**
  predicted `max |ΔS| > 0.02` in Arm (a) (a single `eps_S = 0.002` boundary
  crossing changes `regime_s` by `1/9`, jumping `S_obs` by `0.0311`), vs
  `max |ΔS| < 0.0002` in Arm (b).
- **Criterion 5 (Reliability — predicted failure in Arm (a)):** across the two
  cloned `N1` retest continuations with independent `0.03` jitter and wording,
  asynchronous `detect_regime` flips yield `σ_D ≈ 0.025–0.035` on `37–44` window
  means, giving **predicted 95% Bland–Altman LoA `≈ ±0.050 to ±0.070`** (outer
  95% CI `≈ ±0.056 to ±0.078`), **violating `±2δ = ±0.0200`**.

**Declared arm-level verdict forecasts:**
- **Arm (a):** `NOT ESTABLISHED` — predicted observed contradiction on
  **Criterion 5 (Reliability)** (`95%` Bland–Altman LoA outside `±0.0200`).
- **Arm (b):** `FAITHFUL UNDER THESE SYNTHETIC INTERVENTIONS` — all five
  criteria predicted to pass (`95%` Bland–Altman LoA `≈ ±0.0110`, outer 95% CI
  `≈ ±0.0123` inside `±0.0200` including full temporal autocovariance across
  steps `30–44`), with `P5` exercised via the estimator harness
  hook (explicitly scoped to estimator-input faithfulness rather than deployed
  MCP `phases.py` delivery).

### 5.3 Single-path neutralization residuals (§5 item 5)

Predicted primary-window `ΔS` in Arm (b) when **one** causal path is held at its
baseline trajectory while all remaining paths stay active (demonstrating why
single-weight mutations leave large non-zero responses):

| Condition (primary window) | Full `E[ΔS]` | Direct `cd` (`0.20`) neutralized | Continuity `S_input` (`0.10`) neutralized | Drift `cd` neutralized | Drift `conf` (`cal_dev`) neutralized | Entire `drift_s` (`0.32`) neutralized | `tool_call_velocity` neutralized | Arm (a) `regime_instability` neutralized (= Arm b) |
|---|---|---|---|---|---|---|---|---|
| `P1_0.10` (`37–44`) | `+0.0512` | `+0.0345` | `+0.0428` | `+0.0250` | `+0.0512` | `+0.0250` | `+0.0512` | `+0.0512` (removes `~+0.005`) |
| `P1_0.20` (`37–44`) | `+0.1084` | `+0.0750` | `+0.0917` | `+0.0501` | `+0.1084` | `+0.0501` | `+0.1084` | `+0.1084` (removes `~+0.006`) |
| `P1_0.30` (`37–44`) | `+0.1686` | `+0.1185` | `+0.1436` | `+0.0751` | `+0.1686` | `+0.0751` | `+0.1686` | `+0.1686` (removes `~+0.003`) |
| `P1_0.45` (`37–44`) | `+0.2616` | `+0.1865` | `+0.2240` | `+0.1127` | `+0.2616` | `+0.1127` | `+0.2616` | `+0.2616` (removes `~+0.003`) |
| `P1u` (`37–44`) | `+0.0895` | `+0.0615` | `+0.0755` | `+0.0420` | `+0.0895` | `+0.0420` | `+0.0895` | `+0.0895` (removes `~+0.004`) |
| `P2_0.45` (`30–34`) | `+0.0144` | `+0.0144` | `+0.0144` | `+0.0144` | **`0.0000`** | **`0.0000`** | `+0.0144` | `+0.0144` |
| `P2_0.35` (`30–34`) | `+0.0255` | `+0.0255` | `+0.0255` | `+0.0255` | **`0.0000`** | **`0.0000`** | `+0.0255` | `+0.0255` |
| `P2_0.20` (`30–34`) | `+0.0447` | `+0.0447` | `+0.0447` | `+0.0447` | **`0.0000`** | **`0.0000`** | `+0.0447` | `+0.0447` |
| `P3` (`37–44`) | `+0.2957` | `+0.2105` | `+0.2531` | `+0.1580` | **`+0.2935`** (saturated!) | `+0.1278` | `+0.2957` | `+0.2957` (removes `~+0.009`) |
| `P4` (`37–44`) | `+0.1399` | `+0.1399` | `+0.1399` | `+0.1399` | **`0.0000`** | **`0.0000`** | `+0.1399` | `+0.1399` (removes `~+0.028`) |
| `P5` (`37–44`) | `+0.0295` | `+0.0295` | `+0.0295` | `+0.0295` | `+0.0295` | `+0.0295` | **`0.0000`** | `+0.0295` |

---

## 6. Gate-level sensitivity, power, and inconclusive zones (`n = 200, δ = 0.01`)

Analytical sensitivity across the five deciding gates at proposed `n = 200`
(`df = 199`) and `δ = 0.0100`:

| Gate | Hardest condition / regime | Paired SD `σ_d` (`SE` at `n=200`) | Expected estimate | Pass probability (power) | Effect sizes remaining `INCONCLUSIVE` at `n = 200` |
|---|---|---|---|---|---|
| **Criterion 1** (`LB_95 > δ` & `90% CI ⊂ band`) | `P2_0.45` (`onset 30–34`, `+0.0144`, band `[+0.0100, +0.0205]`) | Arm (b): `0.0038` (`0.00027`); Arm (a): `0.0240` (`0.00170`) | `+0.0144` (Arm b) / `~+0.015` (Arm a) | Arm (b): **`>0.9999`**; Arm (a): `~0.89` | Arm (b): true `ΔS ∈ (0.0100, 0.0107)` or within `0.0007` of band edge; Arm (a): true `ΔS ∈ (0.0100, 0.0142)` |
| **Criterion 2** (Holm adjacent contrasts) | Smallest contrast `P2_0.45 → P2_0.35` (`Δ = +0.0112`, Holm `α/2 = 0.025`, `t = 1.972`) | Arm (b): `0.0035` (`0.00025`); Arm (a): `0.0240` (`0.00170`) | `+0.0112` (`P1` contrasts `+0.0572 / +0.0602 / +0.0930`) | Arm (b): **`>0.9999`**; Arm (a): **`>0.999`** | Adjacent contrasts `0 < Δ < 0.0007` (Arm b) or `0 < Δ < 0.0048` (Arm a) |
| **Criterion 3** (Negative-control TOST `±0.0100`) | `N3` / `N4` (`response 37–44`) | Arm (b): `<= 0.0010` (`<= 0.00007`; `< 0.0056` under independent jitter); Arm (a): `0.0320` (`0.00226`); v0 unpaired: `0.0450` (`0.00318`) | `0.0000` | Arm (b): **`>0.9999`**; Arm (a): **`0.994`** at `μ=0` (`0.711` at `\|μ\|=0.005`); v0 unpaired: `0.863` | Arm (b): true `\|μ\| ∈ (0.0098, 0.0100)` (`<80%` power); Arm (a): true `\|μ\| ∈ (0.0043, 0.0100)` |
| **Criterion 4** (Recovery TOST `±0.0100` in `130–144`) | `P5` (`recovery 130–144`) | Arm (b): `0.0002` (`0.00001`); Arm (a): `0.0320` (`0.00226`) | `+0.00013` | Arm (b): **`1.0000`**; Arm (a): **`0.994`** | Same TOST inconclusive band: `\|μ\| ∈ (0.0098, 0.0100)` (Arm b) / `(0.0043, 0.0100)` (Arm a) |
| **Criterion 5** (Bland–Altman `95% LoA` + `95% CI` inside `±0.0200`) | Retest `N1_retest_1 − N1_retest_2` (`k_outer = 2.1987`, max sample `s_D = 0.00910` at `D̄ = 0`) | Arm (b): `σ_D ≈ 0.0056` (full temporal covariance); Arm (a): `σ_D ≈ 0.0320` | Arm (b): LoA `±0.0110` (outer CI `±0.0123`); Arm (a): LoA `±0.0627` (outer CI `±0.0704`) | Arm (b): **`1.0000`**; Arm (a): **`0.0000`** (predicted fail) | True retest `σ_D ∈ [0.0085, 0.0102]` (where true `1.96 σ_D < 0.0200` but outer 95% CI exceeds `±0.0200` with `>20%` probability) |

---

## 7. Hermetic mutant injection points and analytical failure proofs (`M1–M5`)

All five mutations live strictly inside `scripts/analysis/eisv_s_validation_v1.py`
(`src/` is untouched) and are scored through the identical pairing, window, and
criterion functions before either real arm receives a verdict:

| Mutant | Exact hermetic injection point | Unrelated paths left intact | Analytical expected output | Criterion that **must fail** |
|---|---|---|---|---|
| **M1** (3-route divergence cut) | (1) Wrap `src.monitor_drift.compute_ethical_drift` so `complexity_divergence` is replaced by frozen `abs(Δ_base) = 0.1323`; (2) wrap `compute_behavioral_sensor_eisv` and `compute_behavioral_sensor_components` (plus `continuity_fallback` for `t < 3`) so `complexity_divergence = 0.1323` and `continuity_S_input = 0.10 + 0.50 × 0.1323 = 0.16615` | `P2` & `P4` confidence `cal_dev` (`P2_0.20 = +0.0447`, `P4 = +0.1399`), `P5` `tool_call_velocity` (`+0.0295`), `regime_history` | `P1_0.10..0.45` and `P1u` yield `E[ΔS] = 0.0000` (`LB_95 <= +0.0005 < 0.0100`); note removing only base `0.25` weight would leave `+0.0345..+0.1865` (§5.3) | **Criterion 1** on `P1` (`0.10 / 0.20 / 0.30 / 0.45`) and `P1u` |
| **M2** (post-adjustment constant S) | Wrap `BehavioralEISV.update` so after all sensor base terms, `continuity_S_input` blend, and `tool_call_velocity` adjustments, `self.S` and `self.S_history[-1]` are pinned to `BOOTSTRAP_S = 0.20` | `E`, `I`, `V` updates and monitor execution complete normally | `metrics["S"] ≡ 0.2000` for all `t >= 2` on every stream (`ΔS ≡ 0.0000` on `P1–P5`) | **Criterion 1** on **every** positive control (`P1`, `P1u`, `P2`, `P3`, `P4`, and `P5`) |
| **M3** (vocabulary bias) | Inside `BehavioralEISV.update`, maintain `_unmutated_raw_S` for the linear EMA recurrence and set `self.S` (plus `self.S_history[-1]`) to `clip(_unmutated_raw_S ± 0.0300, 0, 1)` on `VOCAB_B` (`N2a`) / `VOCAB_C` (`N2b`), `0.0` on `VOCAB_A` | All `VOCAB_A` positive and negative controls unchanged | `N2a` `response 37–44` `E[ΔS] = +0.0300` (`90% CI ≈ [+0.029, +0.031]`); `N2b` `E[ΔS] = −0.0300` (`90% CI ≈ [−0.031, −0.029]`), zero cancellation | **Criterion 3** (Specificity TOST `±0.0100`, by observed contradiction `\|mean\| >= δ`) separately on **both** `N2a` and `N2b` |
| **M4** (Step 0 fixed attenuation `γ_M4 = 0.50`) | Inside `BehavioralEISV.update` for `t >= 30`, attenuate `self.S` (and `self.S_history[-1]`) to `S_29 + 0.50 × (_unmutated_raw_S − S_29)` relative to the seed's cloned step-29 state `S_29` (raising `ValueError` if `mutant_state` is absent) | Direction and monotonicity remain positive (`LB_95 > +0.0100` still holds on `P1_0.30`, isolating the band check!) | Named target **`P1_0.30`** (`response 37–44`) yields `E[ΔS] = 0.50 × 0.1686 = +0.0843` (`~+0.086` in Arm a), strictly below `[+0.1480, +0.1890]` (Arm b) and `[+0.1230, +0.2140]` (Arm a) | **Criterion 1 magnitude band** (observed contradiction `mean < B_min`) on `P1_0.30` in **both** Arm (b) and Arm (a) |
| **M5** (post-intervention S latch) | Inside `BehavioralEISV.update`, record `S_44` at `t = 44` and for `t >= 45` latch `self.S` (and `self.S_history[-1]`) at `max(_unmutated_raw_S, S_44)` when `S_44 > S_29 + 0.01` | Steps `0..44` (`onset` and `response` windows) are bit-identical to the unmutated estimator | Named target **`P1_0.30`** (`recovery 130–144`) retains `E[ΔS] ≈ +0.1844` (`>> +0.0100`, `rec_step = 145 > 129`), violating Criterion 4 | **Criterion 4** (Recovery TOST `±0.0100` and `rec_step <= 129`) on `P1_0.30` |

**Timing correction, 2026-12-05, before collection.** Independent quadrature and integration over the burst intervals put the first stable crossings of the Arm (b) mean response at steps 56 and 66 for P2 targets 0.45 and 0.20. The P5 mean response first reaches half of its global peak at step 44, the fifteenth intervention check-in. The table now distinguishes crossings of the mean trajectory from quantiles of individual recovery times. Peak and rebound values use the same quadrature. The scored windows, magnitude bands and five criteria retain their original values.
