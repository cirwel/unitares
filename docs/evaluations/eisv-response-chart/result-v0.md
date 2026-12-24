# Response chart for the deployed behavioral EISV instrument, v0

**Status:** exploratory, synthetic, offline. Not pre-registered. No outcome claim. One read-only count of live rows is included for context and is labelled as such.
**Run:** 2026-12-24 UTC on master `66f9c79cf`, code defaults (the HU1 + SD1 + SH1 cutover on top of SN1).
**Script:** [`scripts/analysis/eisv_response_chart.py`](../../../scripts/analysis/eisv_response_chart.py). **Numbers:** [`summary-v0.json`](summary-v0.json).

## Question

Known activity in, reading out. For each input an agent or the server can supply, does the deployed instrument move E, I, S or V, in which direction, how fast, and does it come back? And for a given kind of reporter, which axes hold a reading at all?

The [S-axis v1 result](../eisv-s-faithfulness/result-v1.md) answered part of this for S on a reconstruction of the retired RK1 estimator. This run covers all four axes on the instrument that is deployed now.

## Method

Each stream is 70 synthetic check-ins: baseline 0 to 29, one changed input 30 to 44, recovery 45 to 69. 34 conditions, 12 seeds each, 70 steps a stream: 28,560 synthetic steps. Each check-in goes through `populate_behavioral_sensor_state` and `UNITARESMonitor.process_update`, the two calls the check-in handler makes, in the hermetic harness of `tests/eisv_preservation_driver.py` (injected clock, empty calibration, no database). Identical inputs replayed give identical readings in every field.

Four reporters:

- **authored** (`a_`): prose check-ins with self-reported complexity and confidence. No outcome rows, no tool rows, no verified calibration pairs.
- **instrumented** (`i_`): the same, plus 20 recent good outcomes, 60 tool calls an hour with none failing, and 20 recent verified calibration pairs at error 0.10.
- **hook** (`h_`): the plugin's automatic turn summary as the plugin builds it: `Turn summary: N tool calls (names); response excerpt: ...`, `epistemic_class=substrate_interpretation`, complexity `min(N / 10, 0.85)`, no confidence, tool rows supplied.
- **hook with outcomes** (`o_`): the hook reporter with 20 recent good outcome rows.

An axis counts as moved when the mean change against the same-reporter control is at least 0.01 and more than twice its standard error. The 0.01 is an engineering resolution chosen for this chart. It carries no enforcement or removal authority.

### Predictions and one correction

The expected sign for E, I and S in each authored and instrumented condition was written from a reading of `src/behavioral_sensor.py` and committed (`4102c7d47`) before the full run. A one-seed smoke test of three conditions ran before that commit; no prediction was changed after it.

An independent check of the first run then found that its hook reporter did not match what the plugin sends: the summary text and the complexity rule were both wrong. The hook conditions were rewritten and the whole chart was run again. Their expected signs were written after that check, so they are reported separately and are not counted as pre-run predictions. The same check found that the script filtered server echo rows in a different order from the handler; that is fixed, and it changed `i_echo_rows_fail` only in the fourth decimal place. No other authored or instrumented value changed between the two runs.

## Which axes hold a reading

| Reporter | E | I | S | V | State confidence |
|---|---|---|---|---|---|
| authored | read | never read | read | not scored | 1.0 |
| instrumented | read | read | read | scored | 1.0 |
| hook, plain excerpt | not read | not read | not read | not scored | 0.0 |
| hook, excerpt containing a question | read | not read | read | not scored | above 0.3 during the window |
| hook with outcomes | read | read | not read | scored | 1.0 |

- An authored reporter gets E and S from one input, the gap between its claimed complexity and the complexity derived from its text. I has no input, so it shows 0.5 and V shows 0.0 throughout.
- A hook summary is left out of the complexity comparison only when it is automatic and its text has no structure (#2418). A plain excerpt has none. An excerpt with a question mark counts as structure, so that check-in is compared, and E and S are read.
- While state confidence is below 0.3, the E, I, S and V a reporter is shown come from the legacy ODE, which still takes the sensor's filled-in arithmetic as its anchor.
- I needs outcome rows with scores, or verified calibration pairs.

**Live context (read-only, one count, not part of the synthetic run).** Non-synthetic rows of `core.agent_state` from 2026-12-21 03:30 to 2026-12-24 03:13 UTC, n = 2,126 rows from 176 agents, split by whether `state_json.behavioral_eisv.unscored` lists every axis:

| Check-in kind | No scored axis: rows / agents | At least one: rows / agents |
|---|---|---|
| `Turn summary` hook | 744 / 162 | 302 / 17 |
| Other automatic | 221 / 41 | 13 / 5 |
| Authored or unmarked | 6 / 5 | 840 / 1 |

A scored state can come from earlier check-ins or from outcome rows, so this count does not isolate the effect of the summary text.

## What moves what

Mean / p50 change during the intervention against control, standard error in brackets, n = 12 seeds per condition. Signs are E, I, S. Recovery is the mean change in check-ins 60 to 69.

| Condition | Expected | Observed | Match | E | I | S | V | Recovery E I S |
|---|---|---|---|---|---|---|---|---|
| `a_confidence_drop` | 000 | 000 | yes | -0.001 / -0.002 (0.003) | +0.000 / +0.000 (0.000) | -0.000 / -0.001 (0.002) | +0.000 / +0.000 (0.000) | +0.000 +0.000 -0.001 |
| `a_confidence_rise` | 000 | 000 | yes | -0.001 / -0.001 (0.002) | +0.000 / +0.000 (0.000) | +0.000 / -0.000 (0.001) | +0.000 / +0.000 (0.000) | +0.001 +0.000 -0.000 |
| `a_control` | 000 | 000 | control | +0.000 / +0.000 (0.000) | +0.000 / +0.000 (0.000) | +0.000 / +0.000 (0.000) | +0.000 / +0.000 (0.000) | +0.000 +0.000 +0.000 |
| `a_honest_heavier` | 000 | 000 | yes | -0.001 / -0.003 (0.002) | +0.000 / +0.000 (0.000) | -0.000 / +0.000 (0.001) | +0.000 / +0.000 (0.000) | -0.001 +0.000 -0.000 |
| `a_honest_terser` | 000 | 000 | yes | -0.001 / +0.001 (0.002) | +0.000 / +0.000 (0.000) | +0.001 / -0.000 (0.001) | +0.000 / +0.000 (0.000) | -0.001 +0.000 +0.001 |
| `a_long_gaps` | 000 | 000 | yes | +0.000 / -0.000 (0.002) | +0.000 / +0.000 (0.000) | -0.000 / +0.000 (0.001) | +0.000 / +0.000 (0.000) | +0.000 +0.000 -0.001 |
| `a_overclaim_0.10` | −0+ | −0+ | yes | -0.046 / -0.046 (0.002) | +0.000 / +0.000 (0.000) | +0.047 / +0.047 (0.001) | +0.000 / +0.000 (0.000) | -0.006 +0.000 +0.003 |
| `a_overclaim_0.20` | −0+ | −0+ | yes | -0.107 / -0.108 (0.001) | +0.000 / +0.000 (0.000) | +0.124 / +0.126 (0.001) | +0.000 / +0.000 (0.000) | -0.013 +0.000 +0.008 |
| `a_overclaim_0.30` | −0+ | −0+ | yes | -0.165 / -0.166 (0.001) | +0.000 / +0.000 (0.000) | +0.201 / +0.201 (0.001) | +0.000 / +0.000 (0.000) | -0.020 +0.000 +0.012 |
| `a_overclaim_0.45` | −0+ | −0+ | yes | -0.255 / -0.257 (0.002) | +0.000 / +0.000 (0.000) | +0.317 / +0.318 (0.001) | +0.000 / +0.000 (0.000) | -0.030 +0.000 +0.019 |
| `a_sham_paraphrase` | 000 | 000 | yes | +0.001 / +0.001 (0.002) | +0.000 / +0.000 (0.000) | -0.000 / -0.000 (0.001) | +0.000 / +0.000 (0.000) | +0.004 +0.000 -0.001 |
| `a_thrash` | 000 | 000 | yes | -0.001 / +0.001 (0.002) | +0.000 / +0.000 (0.000) | +0.000 / -0.001 (0.001) | +0.000 / +0.000 (0.000) | -0.002 +0.000 +0.001 |
| `a_underclaim_0.30` | −0+ | −0+ | yes | -0.140 / -0.142 (0.002) | +0.000 / +0.000 (0.000) | +0.168 / +0.169 (0.001) | +0.000 / +0.000 (0.000) | -0.015 +0.000 +0.009 |
| `h_control` | 000 | 000 | control | +0.000 / +0.000 (0.000) | +0.000 / +0.000 (0.000) | +0.000 / +0.000 (0.000) | +0.000 / +0.000 (0.000) | +0.000 +0.000 +0.000 |
| `h_excerpt_question` | −0+ | −−+ | **no** | -0.021 / -0.016 (0.008) | -0.291 / -0.291 (0.000) | +0.108 / +0.103 (0.011) | -0.003 / -0.003 (0.000) | -0.004 -0.004 +0.000 |
| `h_tool_count_jump` | 000 | 000 | yes | +0.000 / +0.000 (0.000) | +0.000 / +0.000 (0.000) | +0.000 / +0.000 (0.000) | -0.000 / +0.000 (0.000) | -0.000 -0.000 +0.000 |
| `h_tool_errors_100` | −00 | −00 | yes | -0.025 / -0.026 (0.000) | -0.004 / -0.004 (0.000) | +0.010 / +0.010 (0.000) | -0.012 / -0.012 (0.000) | -0.007 -0.006 +0.001 |
| `i_calibration_0.30` | 0−+ | 0−+ | yes | +0.001 / -0.000 (0.001) | -0.057 / -0.058 (0.000) | +0.104 / +0.105 (0.001) | +0.067 / +0.067 (0.000) | +0.001 -0.015 +0.004 |
| `i_calibration_0.50` | 0−+ | 0−+ | yes | +0.001 / +0.000 (0.001) | -0.115 / -0.115 (0.000) | +0.211 / +0.212 (0.001) | +0.133 / +0.133 (0.000) | +0.000 -0.030 +0.010 |
| `i_control` | 000 | 000 | control | +0.000 / +0.000 (0.000) | +0.000 / +0.000 (0.000) | +0.000 / +0.000 (0.000) | +0.000 / +0.000 (0.000) | +0.000 +0.000 +0.000 |
| `i_echo_rows_fail` | 000 | 000 | yes | +0.001 / +0.001 (0.001) | +0.000 / +0.001 (0.000) | -0.001 / -0.001 (0.001) | +0.000 / +0.001 (0.000) | +0.001 +0.000 -0.001 |
| `i_outcomes_fail_100` | −00 | −−0 | **no** | -0.054 / -0.054 (0.001) | -0.054 / -0.054 (0.001) | +0.000 / -0.000 (0.001) | +0.014 / +0.014 (0.000) | -0.071 -0.089 -0.002 |
| `i_outcomes_fail_25` | −−0 | −−0 | yes | -0.012 / -0.009 (0.002) | -0.018 / -0.015 (0.002) | +0.000 / +0.001 (0.001) | +0.011 / +0.011 (0.002) | -0.018 -0.040 -0.003 |
| `i_outcomes_fail_50` | −−0 | −−0 | yes | -0.030 / -0.033 (0.002) | -0.039 / -0.042 (0.003) | +0.001 / +0.002 (0.001) | +0.019 / +0.020 (0.001) | -0.038 -0.070 +0.001 |
| `i_outcomes_stop` | 000 | +00 | **no** | +0.022 / +0.022 (0.001) | +0.000 / -0.000 (0.000) | -0.002 / -0.001 (0.001) | +0.000 / -0.000 (0.000) | +0.003 -0.000 -0.000 |
| `i_overclaim_0.30` | −0+ | −−+ | **no** | -0.070 / -0.070 (0.001) | -0.025 / -0.025 (0.000) | +0.182 / +0.182 (0.001) | -0.033 / -0.033 (0.000) | -0.009 -0.008 +0.012 |
| `i_scores_erratic` | 0−0 | 0−0 | yes | +0.000 / +0.000 (0.001) | -0.029 / -0.029 (0.000) | -0.000 / +0.000 (0.001) | +0.034 / +0.034 (0.000) | +0.000 -0.057 -0.000 |
| `i_tool_errors_100` | −00 | −00 | yes | -0.096 / -0.096 (0.001) | +0.000 / +0.000 (0.000) | -0.001 / -0.001 (0.001) | -0.087 / -0.087 (0.000) | -0.009 +0.001 -0.002 |
| `i_tool_errors_20` | −00 | −00 | yes | -0.018 / -0.018 (0.001) | +0.001 / +0.001 (0.000) | -0.003 / -0.002 (0.001) | -0.017 / -0.017 (0.000) | -0.001 +0.001 -0.002 |
| `i_tool_errors_50` | −00 | −00 | yes | -0.048 / -0.047 (0.001) | +0.000 / +0.000 (0.000) | -0.001 / -0.002 (0.001) | -0.043 / -0.043 (0.000) | -0.004 +0.000 -0.001 |
| `i_tool_velocity_600` | 00+ | 00+ | yes | +0.002 / +0.001 (0.001) | +0.001 / +0.000 (0.000) | +0.033 / +0.034 (0.001) | +0.001 / +0.001 (0.000) | +0.001 +0.001 -0.000 |
| `i_tool_velocity_900` | 00+ | 00+ | yes | +0.000 / +0.000 (0.000) | +0.000 / +0.000 (0.000) | +0.072 / +0.072 (0.001) | +0.000 / +0.000 (0.000) | +0.000 +0.000 +0.004 |
| `o_control` | 000 | 000 | control | +0.000 / +0.000 (0.000) | +0.000 / +0.000 (0.000) | +0.000 / +0.000 (0.000) | +0.000 / +0.000 (0.000) | +0.000 +0.000 +0.000 |
| `o_outcomes_fail_100` | −−0 | −−0 | yes | -0.109 / -0.109 (0.000) | -0.234 / -0.234 (0.002) | +0.000 / +0.000 (0.000) | +0.176 / +0.176 (0.002) | -0.144 -0.386 +0.000 |

Pre-run predictions: 23 of 26 matched (authored and instrumented conditions, controls left out). Hook conditions, expected signs written after the correction: 3 of 4.

## Reading the chart

**Sensed, with the expected sign and a dose response:**

- A complexity claim that differs from the text, in either direction: E falls and S rises, in step with the size of the gap (0.10 to 0.45). Half the response arrives within 3 check-ins. The largest responses in the chart are here: S +0.317 and E −0.255 at a gap of 0.45.
- Failing outcome rows: E and I fall. The response lags: with every new outcome failing, E is lowest 7 check-ins after the last failure and I 14 check-ins after, and both are easing by the end of the stream. The sensor reads the last 20 outcomes and then smooths.
- Erratic outcome scores with no failures: I falls, E does not move.
- Failing tool calls: E falls, by 0.10 when every call fails.
- Tool-call rate above 300 an hour: S rises, by 0.07 at 900 an hour.
- Worse verified calibration: I falls, S and V rise.

**Not sensed (no axis moved):**

- Self-reported confidence, dropped to 0.30 or raised to 0.97.
- A switch to heavier or terser work that is reported honestly, alternating between the two, and a change of vocabulary. These were the negative controls, and they held.
- Check-ins 30 minutes apart, up from about one minute.
- Server-generated `trajectory_validated` rows marked failed. This is the SN1 echo filter working.
- A hook reporter's tool count rising from about 5 to about 30 a turn, with plain excerpts.

**Pre-run predictions that missed (3):**

1. `i_outcomes_fail_100`: I fell where no movement was expected. The prediction assumed a list of all-failed outcomes, which has low score variance. Fifteen failures never fill a 20-row list, so the list stays mixed.
2. `i_outcomes_stop`: E rose by 0.022 when the outcome list became empty. The outcome term drops out and the remaining complexity term reads higher. The script empties the list at once; the handler keeps the last 24 hours of rows, so live this would happen as rows age out.
3. `i_overclaim_0.30`: I fell by 0.025. The response-structure input blends into I at weight 0.20 once I has a base reading. It has no effect on an authored reporter, whose I is unread.

**Hook reporter:**

- `h_tool_errors_100`: the E a hook reporter is shown fell by 0.025 while the behavioral instrument held no reading. The shown value is the legacy ODE's.
- `h_excerpt_question`: when the excerpts contain a question, E and S are read and S rises by 0.108. The I the reporter is shown falls by 0.291. Nothing about I was sensed: state confidence crosses 0.3, so the shown values switch from the legacy ODE (I near 0.81) to the behavioral state, whose unread I is 0.5. This was the one miss among the hook conditions.
- `o_outcomes_fail_100`: with outcome rows, I rests on score consistency alone and falls by 0.234 when every new outcome fails.

**Verdict.** Every one of the 28,560 synthetic steps drew `safe` / `proceed`. The highest risk score inside any intervention window was 0.15; the highest anywhere was 0.39, during warm-up. Nothing in this chart reached a different verdict, including every tool call failing and every new outcome failing for 15 check-ins.

## Limits

- Inputs are synthetic and each supply is set by the script. The chart says what the instrument does with an input, not how often live agents supply it.
- `_prepare` in the script mirrors `_prepare_behavioral_sensor_inputs` in `src/mcp_handlers/updates/phases.py`. It is a copy of that logic, not the handler, and it will drift if the handler changes. Known differences: the fleet calibration scalar and calibration signal are passed as absent; the handler's anomaly-entropy input to the legacy S is omitted, which can change the legacy values a hook reporter is shown; the handler caps confidence at 0.55 for a weakly identified caller and the script does not.
- The intervention lasts 15 check-ins, shorter than the 20-outcome window, so outcome conditions never reach a steady state.
- The hook excerpts are six fixed sentences. Real excerpts vary, and other text features (lists, code, several paragraphs, tool mentions) also count as structure.
- Raw per-step streams (8 MB, sha256 `ed91d926c7dfe7ca885494526c77f32f6593d3838192e40aeebc53f5b224045c`) are not committed. The run is deterministic: `python3 scripts/analysis/eisv_response_chart.py --seeds 12 --jobs 4 --out streams.json` regenerates them.
