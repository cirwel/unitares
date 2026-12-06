# Coherence Gate Shadow Read (2026-12-05): ~115-Day Multi-Era and `SH1` Sensor-Split Soak

**Read date:** 2026-12-05 (pinned UTC window `[2026-08-11T03:19:00+00:00, 2026-12-06T06:20:00+00:00)`, single `REPEATABLE READ READ ONLY` PostgreSQL snapshot, base commit `8d31bac2d`, `scripts/analysis/coherence_gate_shadow_read.py` `sha256 = de83c82c89d890c760bbcce2ca6506617e3633e4fd24f43371e25f1a8502b48c`).

**Scope:** Measurement-only long-horizon soak read + offline positive control for [#1688](https://github.com/cirwel/unitares/issues/1688) (`docs/proposals/active/coherence-proprioceptive-thresholds-v0.md` §6 step 4). Upgrades `scripts/analysis/coherence_gate_shadow_read.py` to stratify `coherence_gate_shadow` events simultaneously by **estimator era** (`state_json->'eisv_instrument'->>'era'`: `pre_registry`, `RK1` with `RR1`/`TD1` sub-windows, `SN1`, `SH1` with `is_settled` and held-axis `V` freshness diagnostics, plus unmatched `no_state_row`) and **sensor class** (`sensor_eisv_source`: `behavioral`, `physical`, `unrecorded` / untagged, `no_state_row`). Zero `src/` estimator files, flags, thresholds, or verdicts were changed, and `audit.outcome_events` was not queried.

---

## Executive Summary and Guardrails

1. **Why re-splitting was required:** Prior soak reads on `#1688` (`2026-08-16` at `6` days, `8,793` rows; `2026-08-25` at `14` days, `20,304` rows) and `#2807` (`2026-10-14` at `30` days, `35,779` rows) predated the EISV instrument-era registry (`config/eisv_instrument_eras.json`) and pooled `physical`, `behavioral`, and untagged rows into a single `|z|` distribution. Over the full ~`115.1`-day soak (`132,414` events: `130,768` `behavioral_v_recent_two_sided_v2` + `1,646` pre-v2 excluded), pooling hides three distinct regimes:
   - **Live `SH1` (`2026-11-18T07:55:32Z` onward, `SH1:fbc957e0556229e2`, `20,410` stamped rows; `20,397` after the `08:11:03Z` ambiguity cutoff):**
     - **`SH1` `behavioral` (`11,221` v2 rows, `7,104` eligible across `16` agents):** raw eligible `|z|` has `n = 7,104, p50 = 1.206, mean = 1.080, p90 = 1.957, p99 = 2.372, max = 4.199`, with **`15` shadow firings at `k_pause = 3.0` (`0.211%`: `13` `coherence_pause` + `2` `hard_block`), `2` at `k_block = 4.0` (`0.028%`), and `0` at `k_floor = 5.0`**. However, decomposing `SH1` `behavioral` by `behavioral_eisv` axis-hold state (`UNITARES_HOLD_UNREAD_AXES=1`, `HU1`) shows that **`5,868 / 7,104` (`82.6%`)** of eligible rows belong to `4` carried monitors whose `V` axis never stepped in `SH1` (`readings.V == 0` because `I` received no base term), pinning the slice median at one high-cadence resident's frozen final `SN1` residual (`f92dcea8`, `n = 4,779, p50 = 1.206, mean = 1.206`), while another **`659 / 7,104` (`9.3%`)** have `since_reading.V >= 10` (`v_held_stale_ge10`, already unscored by `BehavioralEISV.is_scored("V")`). On the **`556` eligible check-ins where `V` genuinely stepped (`since_reading.V == 0`, `13` agents)**, `|z|` has **`n = 556, p50 = 0.629, mean = 0.787, p90 = 1.572, p99 = 3.574, max = 4.199`**, containing **all `15` `SH1` behavioral shadow firings** (`2.698%` of stepped-`V` rows at `k_pause = 3.0`, `0.360%` at `k_block = 4.0`, `0.000%` at `k_floor = 5.0`), all from one resident (`907e3195`) across two contiguous `V` excursions on `2026-11-20` and `2026-11-21`.
     - **`SH1` `physical` (`7,624` v2 rows, `7,594` eligible, `1` Pi sensor agent `69a1a4f7`):** `|z|` has **`n = 7,594, p50 = 0.476, mean = 0.630, p90 = 1.465, p99 = 2.232, max = 3.039`**, with **`3` `coherence_pause` crossings at `k_pause = 3.0` (`0.040%`)** and **`0` at `k >= 3.5`**.
     - **`SH1` `unrecorded` (`sensor_eisv_source` absent, `1,565` v2 rows across `1,020` agents):** **`0` eligible rows (`100%` `behavioral_baseline_immature`)**; under `HU1`, fresh behavioral sessions omit `sensor_eisv_source` during their first `3` unread check-ins (`state_json.E`: `n = 1,565, p50 = 0.7027, mean = 0.7116`).
   - **Untagged `Steward` callout in `pre_registry` (`9a6681ec-1d16-4143-ada9-282f14483fea`):** In `pre_registry` (`2026-08-11..2026-10-16`), `unrecorded` contains `9,158` rows (`8,774` v2, `4,660` eligible). One archived Pi-plugin sync loop (`9a6681ec-1d16-4143-ada9-282f14483fea`, `Steward`, archived `2026-08-31`) accounts for **`4,917` `pre_registry` `unrecorded` rows and `4,625 / 4,660` (`99.25%`) of eligible `pre_registry` `unrecorded` rows**, sitting in the physical `E` lobe (`state_json.E`: `n = 4,917, p50 = 0.4118, mean = 0.4223`, never read from `core.agent_state.entropy`, which stores `S`) with `|z|` `n = 4,625, p50 = 0.519, mean = 0.601, p90 = 1.207, p99 = 1.921, max = 2.347` (alongside `797` `pre_registry` rows tagged `physical` and `7` `no_state_row` rows, `5,721` total events across the soak). It contributes **`0` rows in `RK1`, `SN1`, and `SH1`**. *(Display labels in parentheticals come from `core.identities.metadata->>'label'` via local `--include-labels` inspection; committed `results.json` omits `label` keys by default for repo-scope neutrality; see §5.)*
2. **`scale = floor` dominates every observed slice:** Across all non-empty era × sensor slices, `scale_source = "floor"` (`0.05` at default `alpha_V = 0.10`) supplies the denominator on **`76.1%–97.1%` of eligible rows** (`87.8%` [`6,236 / 7,104`] in `SH1` `behavioral`, `88.7%` [`6,736 / 7,594`] in `SH1` `physical`, and `65.8%` [`366 / 556`] even when restricting `SH1` `behavioral` to check-ins where `V` stepped). Consequently, `k` operates primarily as an absolute recent-mean `|ΔV| >= 0.05 * k` tolerance (`0.15`, `0.20`, `0.25` in `V` units for `k = 3.0, 4.0, 5.0`), never as an empirical Gaussian tail probability.
3. **Positive control (`--positive-control`, no DB):** **`12 / 12` scenarios PASS.** Every tier (`coherence_pause`, `hard_block`, `hard_block_floor`) fires from in-domain `V` states (`[-1.0, 1.0]`) in both `sample_std` and `floor` scale regimes, immature-baseline and short-history edges return `eligible = False`, and arithmetic reachability holds (`k <= 40.0`). Reachability remains necessary, never sufficient.
4. **Unfair-zero guard:** Where a slice records `0` crossings (e.g., `k_pause = 3.0` on `pre_registry`, `RK1` `behavioral`, and `SN1`, and `k_floor = 5.0` across all `108,703` eligible v2 rows), silence is quietness over a cadence-weighted deployment window, not evidence that the gate is unneeded or that `k` is validated against adverse outcomes.
5. **Sequencing guard and open `k` policy call:**
   - **Per-agent thresholds must land in the SAME change as any signal repair, never after.** Unfreezing legacy `coherence` against fleet-constant gates (`0.40` / `0.30` / `0.25`) remains invalid.
   - **Held-axis eligibility prerequisite (`HU1` finding):** Because `src/coherence_gate_shadow.py` (`coherence_gate_shadow.evaluate`) predates `HU1` (`#3259`), it checks `behavioral.is_baselined` (`baseline_confidence >= 0.8`, i.e., `evidence_count >= 25` under `BASELINE_WARMUP_UPDATES = 30`) and `_recent_v_score`'s recent-history minimum (`len(V_history[:-1]) >= 30`, `RECENT_MIN_SAMPLES = 30`) without checking `behavioral.is_scored("V")` (`readings["V"] > 0` and `since_reading["V"] < 10`). Any future promotion of this candidate gate must gate eligibility on `behavioral.is_scored("V")` so held/stale `V` trajectories are reported ineligible rather than re-scored on carried history.
   - **Choosing `k` remains an open operator policy call on [#1688](https://github.com/cirwel/unitares/issues/1688).** This report decides no threshold and changes no runtime behavior.

---

## 1. Full ~115-Day Census by Era and Sensor Class

Window `[2026-08-11T03:19:00+00:00, 2026-12-06T06:20:00+00:00)` (`state_start = 2026-08-11T03:18:50+00:00`, `state_end = 2026-12-06T06:20:10.000001+00:00` for the `±10 s` `core.agent_state` join). Crossed registry changes explicitly disclosed via `--allow-cross-era` and never pooled in analysis: `CS1, LC, CO, RA, CS2, ID, A1, I1, RK1, RR1, TD1, SN1, HU1, SD1, SH1`.

- **Total `coherence_gate_shadow` events:** `132,414` (`130,768` `behavioral_v_recent_two_sided_v2`; `1,646` pre-v2 excluded from all v2 metrics, `100%` inside `pre_registry`).
- **Era partition:** `pre_registry = 75,637` (`73,991` v2), `RK1 = 22,049` (`8,273` `RK1:a2579740d3bea62a` + `13,776` `RK1:92a47c19ddf301d8`), `SN1 = 12,723` (`SN1:fa9417b331219443`), `SH1 = 20,410` (`SH1:fbc957e0556229e2`), `no_state_row = 1,595` (events with no `core.agent_state` row within `±10 s`, isolated so post-registry unmatched rows never leak into `pre_registry` or `SH1`).

### Table 1A — Era × Sensor Class Distribution and Scale Provenance (`v2` Rows Only)

| Era | Sensor Class | v2 Rows (Agents) | Eligible `n` (Agents) | Ineligible Breakdown | `scale = floor` (`%`) | `scale = sample_std` | `|z|` `p50` | `|z|` `mean` | `|z|` `p90` | `|z|` `p99` | `|z|` `max` | `would_action` Counts | Fleet Agreement (Attributable) |
|---|---|---:|---:|---|---:|---:|---:|---:|---:|---:|---:|---|---|
| `pre_registry` | `behavioral` | `38,804` (`792`) | `31,234` (`100`) | `immature: 6,900`, `short_hist: 670` | `29,595` (`94.8%`) | `1,639` | `0.049` | `0.114` | `0.308` | `0.814` | `1.613` | `proceed: 31,234` | `31,234 / 31,234` (`1.0000`) |
| `pre_registry` | `physical` | `26,413` (`2`) | `26,413` (`2`) | `{}` | `24,639` (`93.3%`) | `1,774` | `0.431` | `0.564` | `1.275` | `2.093` | `2.938` | `proceed: 26,413` | `26,413 / 26,413` (`1.0000`) |
| `pre_registry` | `unrecorded` | `8,774` (`2,011`) | `4,660` (`8`) | `immature: 4,113`, `short_hist: 1` | `4,450` (`95.5%`) | `210` | `0.516` | `0.598` | `1.204` | `1.919` | `2.347` | `proceed: 4,660` | `4,660 / 4,660` (`1.0000`) |
| `RK1` | `behavioral` | `13,083` (`143`) | `11,096` (`51`) | `immature: 1,706`, `short_hist: 281` | `10,082` (`90.9%`) | `1,014` | `0.064` | `0.148` | `0.462` | `0.858` | `1.354` | `proceed: 11,096` | `11,096 / 11,096` (`1.0000`) |
| `RK1` | `physical` | `8,028` (`1`) | `8,028` (`1`) | `{}` | `6,105` (`76.1%`) | `1,923` | `0.600` | `0.806` | `1.781` | `2.904` | `3.589` | `proceed: 7,972`, `coherence_pause: 56` | `7,972 / 8,028` (`0.9930`; `56` `fleet_proceeded`) |
| `RK1` | `unrecorded` | `938` (`313`) | `272` (`26`) | `immature: 663`, `short_hist: 3` | `243` (`89.3%`) | `29` | `0.118` | `0.237` | `0.578` | `1.358` | `1.406` | `proceed: 272` | `272 / 272` (`1.0000`) |
| `SN1` | `behavioral` | `6,881` (`113`) | `5,737` (`17`) | `immature: 1,063`, `short_hist: 81` | `5,500` (`95.9%`) | `237` | `0.068` | `0.130` | `0.314` | `1.066` | `2.472` | `proceed: 5,737` | `5,737 / 5,737` (`1.0000`) |
| `SN1` | `physical` | `5,223` (`1`) | `5,223` (`1`) | `{}` | `4,993` (`95.6%`) | `230` | `0.428` | `0.548` | `1.224` | `1.788` | `2.694` | `proceed: 5,223` | `5,223 / 5,223` (`1.0000`) |
| `SN1` | `unrecorded` | `619` (`294`) | `68` (`6`) | `immature: 551` | `66` (`97.1%`) | `2` | `0.138` | `0.316` | `1.227` | `1.301` | `1.307` | `proceed: 68` | `68 / 68` (`1.0000`) |
| **`SH1` (all stamped)** | **`behavioral`** | **`11,221` (`213`)** | **`7,104` (`16`)** | `immature: 3,985`, `short_hist: 132` | **`6,236` (`87.8%`)** | **`868`** | **`1.206`** | **`1.080`** | **`1.957`** | **`2.372`** | **`4.199`** | **`proceed: 7,089`, `coherence_pause: 13`, `hard_block: 2`** | **`7,089 / 7,104` (`0.9979`; `12` `fleet_proceeded`, `3` `non_coherence_pause`)** |
| **`SH1` (`V` stepped only)** | **`behavioral` (`since_reading.V == 0`)** | **`1,535` (`72`)** | **`556` (`13`)** | `immature: 848`, `short_hist: 131` | **`366` (`65.8%`)** | **`190`** | **`0.629`** | **`0.787`** | **`1.572`** | **`3.574`** | **`4.199`** | **`proceed: 541`, `coherence_pause: 13`, `hard_block: 2`** | **`541 / 556` (`0.9730`)** |
| **`SH1` (all stamped)** | **`physical`** | **`7,624` (`1`)** | **`7,594` (`1`)** | `short_hist: 30` | **`6,736` (`88.7%`)** | **`858`** | **`0.476`** | **`0.630`** | **`1.465`** | **`2.232`** | **`3.039`** | **`proceed: 7,591`, `coherence_pause: 3`** | **`7,591 / 7,594` (`0.9996`; `3` `fleet_proceeded`)** |
| **`SH1` (all stamped)** | **`unrecorded`** | **`1,565` (`1,020`)** | **`0` (`0`)** | `immature: 1,565` | — | — | — | — | — | — | — | `{}` | — |
| `no_state_row` | `no_state_row` | `1,595` (`144`) | `1,274` (`24`) | `immature: 304`, `short_hist: 17` | `1,186` (`93.1%`) | `88` | `0.278` | `0.329` | `0.673` | `1.302` | `1.456` | `proceed: 1,274` | `1,274 / 1,274` (`1.0000`) |

### Table 1B — `k` Sweep (`2.0 .. 6.0`) Across Era × Sensor Slices (Eligible `v2` Rows with `|z| >= k`)

| Era × Sensor Slice | Eligible `n` | `k=2.0` | `k=2.5` | `k=3.0` (`k_pause`) | `k=3.5` | `k=4.0` (`k_block`) | `k=4.5` | `k=5.0` (`k_floor`) | `k=5.5` | `k=6.0` |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `pre_registry` · `behavioral` | `31,234` | `0` (`0.000%`) | `0` (`0.000%`) | `0` (`0.000%`) | `0` | `0` (`0.000%`) | `0` | `0` (`0.000%`) | `0` | `0` |
| `pre_registry` · `physical` | `26,413` | `378` (`1.431%`) | `37` (`0.140%`) | `0` (`0.000%`) | `0` | `0` (`0.000%`) | `0` | `0` (`0.000%`) | `0` | `0` |
| `pre_registry` · `unrecorded` | `4,660` | `38` (`0.815%`) | `0` (`0.000%`) | `0` (`0.000%`) | `0` | `0` (`0.000%`) | `0` | `0` (`0.000%`) | `0` | `0` |
| `RK1` · `behavioral` | `11,096` | `0` (`0.000%`) | `0` (`0.000%`) | `0` (`0.000%`) | `0` | `0` (`0.000%`) | `0` | `0` (`0.000%`) | `0` | `0` |
| `RK1` · `physical` | `8,028` | `600` (`7.474%`) | `256` (`3.189%`) | **`56` (`0.698%`)** | `3` (`0.037%`) | `0` (`0.000%`) | `0` | `0` (`0.000%`) | `0` | `0` |
| `RK1` · `unrecorded` | `272` | `0` (`0.000%`) | `0` (`0.000%`) | `0` (`0.000%`) | `0` | `0` (`0.000%`) | `0` | `0` (`0.000%`) | `0` | `0` |
| `SN1` · `behavioral` | `5,737` | `13` (`0.227%`) | `0` (`0.000%`) | `0` (`0.000%`) | `0` | `0` (`0.000%`) | `0` | `0` (`0.000%`) | `0` | `0` |
| `SN1` · `physical` | `5,223` | `27` (`0.517%`) | `6` (`0.115%`) | `0` (`0.000%`) | `0` | `0` (`0.000%`) | `0` | `0` (`0.000%`) | `0` | `0` |
| `SN1` · `unrecorded` | `68` | `0` (`0.000%`) | `0` (`0.000%`) | `0` (`0.000%`) | `0` | `0` (`0.000%`) | `0` | `0` (`0.000%`) | `0` | `0` |
| **`SH1` · `behavioral` (all stamped)** | **`7,104`** | **`710` (`9.994%`)** | **`22` (`0.310%`)** | **`15` (`0.211%`)** | **`7` (`0.099%`)** | **`2` (`0.028%`)** | **`0`** | **`0` (`0.000%`)** | **`0`** | **`0`** |
| **`SH1` · `behavioral` (`V` stepped only)** | **`556`** | **`33` (`5.935%`)** | **`22` (`3.957%`)** | **`15` (`2.698%`)** | **`7` (`1.259%`)** | **`2` (`0.360%`)** | **`0`** | **`0` (`0.000%`)** | **`0`** | **`0`** |
| **`SH1` · `physical`** | **`7,594`** | **`180` (`2.370%`)** | **`24` (`0.316%`)** | **`3` (`0.040%`)** | **`0` (`0.000%`)** | **`0` (`0.000%`)** | **`0`** | **`0` (`0.000%`)** | **`0`** | **`0`** |
| **`SH1` · `unrecorded`** | **`0`** | `0` | `0` | `0` | `0` | `0` | `0` | `0` | `0` | `0` |
| `no_state_row` | `1,274` | `0` (`0.000%`) | `0` (`0.000%`) | `0` (`0.000%`) | `0` | `0` (`0.000%`) | `0` | `0` (`0.000%`) | `0` | `0` |

---

## 2. Clean `SH1` Analysis (`2026-11-18T07:55:32Z` Onward and Strict Post-Ambiguity `--era SH1`)

### 2.1 Stamp-Filtered `SH1` (`2026-11-18T07:55:32Z`) vs Strict `--era SH1` (`2026-11-18T08:11:03Z`)

In `config/eisv_instrument_eras.json`, `HU1`, `SD1`, and `SH1` went live at the `2026-11-18T07:55:32Z` server restart (`ambiguous_until = 2026-11-18T08:11:03Z`). In PostgreSQL, the final `SN1:fa9417b331219443` row was written at `07:55:25.786535Z` and `100%` of state rows from `07:55:49.577798Z` onward carry `SH1:fbc957e0556229e2`.

- **All stamped `SH1` (`2026-11-18T07:55:32Z .. 2026-12-06T06:20:00Z`):** `20,410` rows (`11,221` `behavioral`, `7,624` `physical`, `1,565` `unrecorded`; `14,698` eligible).
- **Strict `--era SH1` (`2026-11-18T08:11:03Z .. 2026-12-06T06:20:00Z`, zero boundary crossings):** `20,397` stamped `SH1` rows (`11,215` `behavioral` [`7,101` eligible], `7,620` `physical` [`7,594` eligible], `1,562` `unrecorded` [`0` eligible]) plus `12` `no_state_row` events (`7` eligible, where `core.agent_state.recorded_at` landed `10.5–255.0 s` from `audit.events.ts`). The `15.5`-minute ambiguity interval holds `13` stamped `SH1` rows (`3` eligible `behavioral` rows, `0` eligible `physical` or `unrecorded` rows), leaving `p50`, `mean`, `p99`, `max`, and every `k >= 2.0` count identical across both boundaries.

### 2.2 `SH1` Settled vs Unsettled (`src.eisv_eras.is_settled`, `min_updates = 50`)

Monitors carried across the `2026-11-18T07:55:32Z` restart (`carried_from = "SN1:fa9417b331219443"`) require `50` check-ins to clear the post-restart transient (`unsettled_carried = 252` rows: `200` `behavioral` across `9` `v2` agents [`4` of which are `eligible` carried residents], `49` `physical` on the single carried Pi monitor, `3` `unrecorded` across `2` agents). Fresh monitors (`carried_from = null`, `5,973` rows) are settled from check-in `1`, and carried monitors past check-in `50` account for `14,185` rows (`20,158` `settled` total).

| `SH1` Settlement Slice | Sensor Class | Total `v2` | Eligible `n` (Agents) | `scale = floor` (`%`) | `|z|` `p50` | `|z|` `mean` | `|z|` `p90` | `|z|` `p99` | `|z|` `max` | `k >= 3.0` (`k_pause`) | `k >= 4.0` (`k_block`) |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `settled` (`is_settled = True`) | `behavioral` | `11,021` | `6,937` (`15`) | `6,069` (`87.5%`) | `1.206` | `1.094` | `2.098` | `2.372` | `4.199` | `15` (`0.216%`) | `2` (`0.029%`) |
| `settled` (`is_settled = True`) | `physical` | `7,575` | `7,575` (`1`) | `6,717` (`88.7%`) | `0.477` | `0.631` | `1.465` | `2.233` | `3.039` | `3` (`0.040%`) | `0` (`0.000%`) |
| `settled` (`is_settled = True`) | `unrecorded` | `1,562` | `0` (`0`) | — | — | — | — | — | — | `0` | `0` |
| `unsettled` (`updates_since_change < 50`) | `behavioral` | `200` | `167` (`4`) | `167` (`100.0%`) | `0.003` | `0.475` | `1.206` | `1.206` | `1.206` | `0` (`0.000%`) | `0` (`0.000%`) |
| `unsettled` (`updates_since_change < 50`) | `physical` | `49` | `19` (`1`) | `19` (`100.0%`) | `0.376` | `0.372` | `0.449` | `0.476` | `0.477` | `0` (`0.000%`) | `0` (`0.000%`) |
| `unsettled` (`updates_since_change < 50`) | `unrecorded` | `3` | `0` (`0`) | — | — | — | — | — | — | `0` | `0` |

All `18` `SH1` crossings of `k_pause = 3.0` (`15` `behavioral`, `3` `physical`) occurred on **settled** rows (`0` during the `50`-update restore transient).

### 2.3 Diagnostic Finding: `SH1` `behavioral` Held-Axis Replay Under `HU1`

Under `HU1` (`UNITARES_HOLD_UNREAD_AXES=1`) + `SH1`, `BehavioralEISV.update` steps `V` (`E_obs - I_obs`) **only when both `E` and `I` were read on that check-in** (`src/behavioral_state.py:376-377`). Residents whose `I` axis lacks both `agent_calibration_channel` (`< 5` verified pairs) and `consistency_I` have `readings["I"] == 0` and therefore `readings["V"] == 0` throughout `SH1`. Because `src/coherence_gate_shadow.py` (`coherence_gate_shadow.evaluate`) checks only `behavioral.is_baselined` (`baseline_confidence >= 0.8`, i.e., `evidence_count >= 25`, incremented by `E`/`S` readings or carried from `SN1`) and `_recent_v_score`'s recent-history gate (`len(V_history[:-1]) >= 30`, `RECENT_MIN_SAMPLES = 30`), it continues to mark held-`V` check-ins `eligible = True` and re-emits the frozen `V_history` residual on every tick.

To prevent misattributing reading counters from an adjacent check-in in the `±10 s` state join (including after a failed state write followed by a subsequent check-in holding `V`), `FETCH_QUERY` requires the matched `core.agent_state` row to lie strictly inside `[e.ts, next_event_ts)` and after `prev_event_ts` (`strictly_bracketed`), be unique in that bracket (`bracketed_state_count == 1`), step `behavioral_eisv.updates` by `+1` from the prior persisted state row (`updates_contiguous`), and match `behavioral_eisv.V == payload.current_v` (`<= 0.00015`), isolating any row that fails any check into `v_freshness_ambiguous` (`0 / 11,221` rows in `SH1`, recorded in `behavioral_v_freshness_counts`):

| `SH1` `behavioral` `V` Freshness Bucket | Total `v2` | Eligible `n` (Agents) | Share of `SH1` Behavioral Eligible | `scale = floor` (`%`) | `|z|` `p50` | `|z|` `mean` | `|z|` `p90` | `|z|` `p99` | `|z|` `max` | `would_action` Counts |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| **`v_stepped_this_checkin`** (`readings.V > 0`, `since_reading.V == 0`) | `1,535` | **`556` (`13`)** | **`7.8%`** | `366` (`65.8%`) | **`0.629`** | **`0.787`** | **`1.572`** | **`3.574`** | **`4.199`** | `proceed: 541`, `coherence_pause: 13`, `hard_block: 2` |
| `v_held_recent_lt10` (`1 <= since_reading.V < 10`) | `45` | `21` (`3`) | `0.3%` | `2` (`9.5%`) | `2.099` | `1.982` | `2.372` | `2.372` | `2.372` | `proceed: 21` |
| `v_held_stale_ge10` (`since_reading.V >= 10`, unscored by `BehavioralEISV.is_scored`) | `659` | `659` (`1`) | `9.3%` | `0` (`0.0%`) | `2.098` | `2.130` | `2.372` | `2.372` | `2.372` | `proceed: 659` |
| **`v_never_read_in_era`** (`readings.V == 0` in `SH1`) | `8,982` | **`5,868` (`4`)** | **`82.6%`** | `5,868` (`100.0%`) | **`1.206`** | **`0.986`** | **`1.206`** | **`1.206`** | **`1.206`** | `proceed: 5,868` |

- **Held-axis echo accounts for the `p50 = 1.206` jump:** Agent `f92dcea8` (`Sentinel`, `n = 4,779` eligible rows, `readings.V = 0`) sits at an invariant carried residual `|z| = 1.206` (`p50 = mean = p90 = p99 = max = 1.206`), `e55caaf1` (`Vigil`, `n = 810`, `readings.V = 0`) sits at `|z| = 0.003`, and `deb879b6` (`Chronicler`, `n = 20`, `readings.V = 0`) sits at `|z| = 0.998`. Similarly, `659` of `710` rows exceeding `k = 2.0` in raw `SH1` `behavioral` are held-stale echoes on `907e3195` (`Watcher`, `|z| = 2.098..2.372` while `since_reading.V >= 10`).
- **Genuine `SH1` `behavioral` excursions (`v_stepped_this_checkin`, `n = 556`):** All `15` `|z| >= 3.0` behavioral shadow firings occurred on `907e3195` (`Watcher`) while `since_reading.V == 0` across two directional `V` shifts (`2026-11-20T17:47..18:24Z`: `8` `coherence_pause` rows, `|z| = 3.006..3.754`; `2026-11-21T09:46..10:05Z`: `5` `coherence_pause` + `2` `hard_block` rows, peaking at `|z| = 4.199`). On `12` of those `15` rows the live fleet gate proceeded (`fleet_proceeded`); on `3` rows the live path paused for a non-coherence reason (`non_coherence_pause`).

---

## 3. Historical `RK1` Registry Sub-Windows (`RR1` and `TD1`) and Untagged `Steward` Provenance

### 3.1 `RK1` Sub-Windows (`RK1_pre_RR1`, `RR1_pre_TD1`, `TD1`)

Because `RR1` (`2026-10-22T14:28:19Z`) changed `config_hash` (`a2579740d3bea62a -> 92a47c19ddf301d8`) under code era `RK1` and `TD1` (`2026-11-03T23:06:02Z`, `#3185`) changed behavioral template-divergence exclusion without moving `config_hash`, `results.json` splits `RK1` across all three sub-windows (`0` rows fell in the `RR1` or `TD1` ambiguity intervals):

- **`RK1_pre_RR1` (`RK1:a2579740d3bea62a`):** `behavioral` `n = 4,384, p50 = 0.074, mean = 0.182, max = 1.268` (`0` at `k >= 3.0`); `physical` `n = 2,845, p50 = 0.624, mean = 0.842, max = 3.184` (`8` `coherence_pause` at `k >= 3.0`).
- **`RR1_pre_TD1` (`RK1:92a47c19ddf301d8`, `< 2026-11-03T23:04:03Z`):** `behavioral` `n = 6,118, p50 = 0.058, mean = 0.127, max = 1.354` (`0` at `k >= 3.0`); `physical` `n = 4,514, p50 = 0.573, mean = 0.763, max = 3.589` (`36` `coherence_pause` at `k >= 3.0`).
- **`TD1` (`RK1:92a47c19ddf301d8`, `>= 2026-11-03T23:06:24Z`):** `behavioral` `n = 594, p50 = 0.051, mean = 0.114, max = 1.031` (`0` at `k >= 3.0`); `physical` `n = 669, p50 = 0.681, mean = 0.936, max = 3.501` (`12` `coherence_pause` at `k >= 3.0`).

### 3.2 Untagged (`unrecorded`) Cohort and `Steward` (`9a6681ec`) Audit

| Era | Total `unrecorded` Rows (`v2`) | Eligible `n` (Agents) | Top Untagged Agent (`agent_id`) | Top Agent Rows / Eligible | Top Agent `state_json.E` (`n`, `p50`, `mean`) | Cold-Start Rollup (`<10` rows, `0` eligible) |
|---|---:|---:|---|---:|---|---|
| `pre_registry` | `9,158` (`8,774`) | `4,660` (`8`) | `9a6681ec-1d16` (`Steward`, archived `2026-08-31`) | `4,917` / `4,625` (`99.25%` of elig) | `n = 4,917, p50 = 0.4118, mean = 0.4223` (**physical `E` lobe**) | `2,043` agents, `4,190` rows (`4,100` v2), `state_json.E` `n = 4,190, p50 = 0.7028, mean = 0.6284` |
| `RK1` | `938` (`938`) | `272` (`26`) | `f92dcea8-4786` (`Sentinel`) | `74` / `74` | `n = 74, p50 = 0.7669, mean = 0.7663` (behavioral `E` lobe) | `287` agents, `592` rows, `state_json.E` `n = 592, p50 = 0.7028, mean = 0.6304` |
| `SN1` | `619` (`619`) | `68` (`6`) | `f92dcea8-4786` (`Sentinel`) | `19` / `19` | `n = 19, p50 = 0.7857, mean = 0.7842` (behavioral `E` lobe) | `288` agents, `548` rows, `state_json.E` `n = 548, p50 = 0.7027, mean = 0.6335` |
| `SH1` | `1,565` (`1,565`) | **`0` (`0`)** | — (none eligible or `>=10` rows) | — | — | `1,020` agents, `1,565` rows, `state_json.E` `n = 1,565, p50 = 0.7027, mean = 0.7116` |

---

## 4. Positive Control (`--positive-control`)

Driven offline against `coherence_gate_shadow.evaluate` (no database):

| Scenario | Expected | `would_action` | `eligible` | `scale_source` | `|z|` | In `[-1, 1]` Domain | Status |
|---|---|---|---|---|---:|---|---|
| `quiet_baseline` | `proceed` | `proceed` | `True` | `sample_std` | `0.0000` | `True` | `PASS` |
| `pause_tier` | `coherence_pause` | `coherence_pause` | `True` | `sample_std` | `3.4707` | `True` | `PASS` |
| `block_tier` | `hard_block` | `hard_block` | `True` | `sample_std` | `4.4623` | `True` | `PASS` |
| `floor_tier` | `hard_block_floor` | `hard_block_floor` | `True` | `sample_std` | `5.4540` | `True` | `PASS` |
| `pause_tier_floor_scale` | `coherence_pause` | `coherence_pause` | `True` | `floor` | `3.5000` | `True` | `PASS` |
| `block_tier_floor_scale` | `hard_block` | `hard_block` | `True` | `floor` | `4.5000` | `True` | `PASS` |
| `floor_tier_floor_scale` | `hard_block_floor` | `hard_block_floor` | `True` | `floor` | `5.5000` | `True` | `PASS` |
| `immature_baseline` | `ineligible` | `None` | `False` | `floor` | `None` | `True` | `PASS` |
| `short_history` | `ineligible` | `None` | `False` | `None` | `None` | `True` | `PASS` |
| `reachable::k_pause` (`|ΔV| >= 0.15` at `floor = 0.05`) | `k <= 40.0` | `None` | `None` | `floor` | `3.0` | `True` | `PASS` |
| `reachable::k_block` (`|ΔV| >= 0.20` at `floor = 0.05`) | `k <= 40.0` | `None` | `None` | `floor` | `4.0` | `True` | `PASS` |
| `reachable::k_floor` (`|ΔV| >= 0.25` at `floor = 0.05`) | `k <= 40.0` | `None` | `None` | `floor` | `5.0` | `True` | `PASS` |

---

## 5. Reproduction

```bash
# 1. Positive control only (offline, no database)
python3 scripts/analysis/coherence_gate_shadow_read.py --positive-control

# 2. Clean single-era SH1 read (post-ambiguity 2026-11-18T08:11:03Z onward, zero crossings)
python3 scripts/analysis/coherence_gate_shadow_read.py \
  --era SH1 \
  --until 2026-12-06T06:20:00Z \
  --with-positive-control

# 3. Full ~115-day era- and sensor-stratified soak receipt (committed results.json;
#    omits core.identities.metadata->>'label' by default for repo-scope neutrality)
python3 scripts/analysis/coherence_gate_shadow_read.py \
  --since 2026-08-11T03:19:00Z \
  --until 2026-12-06T06:20:00Z \
  --with-positive-control \
  --allow-cross-era "era- and sensor-stratified 115-day soak read (#1688)" \
  --output docs/evaluations/coherence-gate-shadow-2026-12-05/results.json

# 4. Optional local operator inspection with core.identities display labels
#    (reproduces resident name attributions cited in prose above; do not commit output)
python3 scripts/analysis/coherence_gate_shadow_read.py \
  --since 2026-08-11T03:19:00Z \
  --until 2026-12-06T06:20:00Z \
  --include-labels \
  --allow-cross-era "era- and sensor-stratified 115-day soak read (#1688)"

# 5. Unit and receipt-integrity tests (offline, no database)
python3 -m pytest tests/test_coherence_gate_shadow_read.py -q
```
