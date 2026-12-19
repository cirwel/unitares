# S-axis v1 validation result

**Evidence retained.** Both RK1 arms retained all 200 paired seeds, numbered 0–199. Each arm recorded zero incomplete streams, zero non-behavioral terminal states, zero excluded degenerate reports, one clipped complexity input and zero clipped confidence inputs. The baseline clones agreed in both arms. The seed-0 replay matched in both arms. On seeds 0–7, all five mutant checks rejected their designated perturbations in Arm B. The extra M4 check in Arm A also succeeded.

The single offline acquisition ran from 05:49:43 to 06:53:28 UTC on 2026-12-06 at registration commit `ca745a27b2d07260729cf3615f490a2633acf70a`. Arm A allowed the historical RK1 regime to switch. Arm B held its instability input at 0.12. The approved engineering margin was 0.010 S units. [Registered protocol](../../proposals/registered/eisv-s-validation-v1.md) · [Frozen predictions](../../proposals/registered/eisv-s-prediction-v1.md)

## Approved arm verdicts

On 2026-12-07 the operator replied “approve” when asked to record the two verdicts below for the reconstructed RK1 estimator under the registered synthetic interventions (`UNITARES KG 2026-12-07T14:26:44.413201+00:00`).

| Arm | Verdict | Basis under §7 |
|---|---|---|
| A · regime switching | **NOT ESTABLISHED** | Recovery and retest agreement both missed their registered limits. Both failures are observed contradictions. |
| B · regime instability held at 0.12 | **FAITHFUL UNDER THESE SYNTHETIC INTERVENTIONS** | All five criteria passed. The harness exercised the declared estimator inputs, including tool velocity through its isolated injection hook. |

Both arms met the magnitude bands and minimum response for all eleven positive controls, all five adjacent dose contrasts, and specificity for all nine negative controls tested for equivalence. Arm A missed the recovery deadline for all eleven positive controls. Arm B met the recovery criterion for all eleven. The outer confidence bounds for retest agreement exceeded the ±0.020 allowance in Arm A and fell inside it in Arm B.

Note on sequence: the 2026-12-07 verdict sign-off preceded adding the prediction-by-prediction audit below (required by [§7](../../proposals/registered/eisv-s-validation-v1.md#7-deciding-standard-operator-slot), “Each prediction is reported as confirmed or not”). Both unconfirmed forecasts occur in Arm A (already judged `NOT ESTABLISHED`), whereas every Arm B Step 0 forecast was confirmed.

## Step 0 prediction check

| Step 0 prediction ([protocol §7](../../proposals/registered/eisv-s-validation-v1.md#7-deciding-standard-operator-slot), [predictions §5–§7](../../proposals/registered/eisv-s-prediction-v1.md)) | Arm A, switching (`n = 200`) | Arm B, held at 0.12 (`n = 200`) |
|---|---|---|
| Overall arm verdict (`NOT ESTABLISHED` in A; `FAITHFUL UNDER THESE SYNTHETIC INTERVENTIONS` in B) | **Confirmed** on verdict; **partially contradicted** on failure mode (Step 0 forecast failure on Criterion 5 alone, whereas Criteria 4 and 5 both failed) | **Confirmed** (`5/5` criteria passed) |
| Mutant validity cross-checks (`M1–M5`, seeds `0–7`, `n = 8`) | **Confirmed** on the `M4` magnitude-band check | **Confirmed** (`5/5` rejected on their designated criteria) |
| Criterion 1 — Direction (`LB_95 > +0.010`) and `90%` interval inside Step 0 permitted band (`11` positive controls) | **Confirmed** (`11/11` passed) | **Confirmed** (`11/11` passed) |
| Criterion 2 — Monotone dose order (`P1` and `P2`, `5` Holm-corrected adjacent contrasts) | **Confirmed** (`5/5` passed; Page’s `L = 5997.0` on `P1`, `2800.0` on `P2`) | **Confirmed** (`5/5` passed; Page’s `L = 6000.0` on `P1`, `2800.0` on `P2`) |
| Criterion 3 — Negative-control specificity (`90%` interval inside `(−0.010, +0.010)` across `9` negative controls) | **Confirmed** (`9/9` passed; `N2a`, `N2b`, `N_class` had `SD = 0.00000`, `p50 = +0.00000`; `N4` cadence differences cancelled in the mean with `SD = 0.00329–0.00403`) | **Confirmed** (`9/9` passed; `SD <= 8.29e-7` across all nine) |
| Criterion 4 — Post-intervention recovery (`130–144` TOST inside `±0.010` and recovery step `p50 <= 129` across `11` positive controls) | **Not confirmed (contradicted)**: Step 0 §6 forecast `0.994` pass probability (`P5` recovery step `t ≈ 110`), but `0/11` passed (`p50 = 145 > 129` on all eleven; `P4` also missed window TOST at `[−0.01150, −0.00161]`) | **Confirmed** (`11/11` passed; observed recovery-step `p50` matched the §5.1 table `55, 60, 62, 65, 59, 56, 61, 66, 69, 62`, and `109` with `max = 114 <= 129` on `P5`) |
| Criterion 5 — Test-retest reliability (`95%` Bland–Altman LoA and outer `95%` bounds inside `±0.020`) | **Confirmed** (predicted failure: outer `95%` bounds `[−0.08854, +0.07882]` exceeded `±0.020`, vs forecast `±0.056` to `±0.078`) | **Confirmed** (predicted pass: outer `95%` bounds `[−0.01250, +0.01282]` inside `±0.020`, vs forecast `±0.0123`) |
| Microstate sensitivity (`N1_micro`, `+1e-4` confidence from step `30`: forecast `max \|ΔS\| > 0.02` in A, `< 0.0002` in B) | **Not confirmed (contradicted)**: observed `max \|ΔS\| = 3.90e-6` across all `200` seeds and steps `30–144` (no `> 0.02` excursion occurred) | **Confirmed**: observed `max \|ΔS\| = 3.91e-6 < 0.0002` |

## Measurements

All paired summary statistics below are computed over `n = 200` seeds per arm. Recovery-step medians report `p50` directly; paired window-mean quantiles (`p50`) were not serialized in `measurements-v1.json` (where `SD = 0.00000`, `p50 = +0.00000` identically; where `SD > 0`, `p50` is noted as unserialized alongside `n = 200` and `SD`).

| Measurement (`n = 200`) | Arm A, switching | Arm B, held |
|---|---:|---:|
| Weakest confidence intervention (`P2_0.45`), mean paired onset ΔS (`p50`: unserialized) | +0.01621 (`SD = 0.00701`) | +0.01423 (`SD = 0.00207`) |
| Two-sided 90% interval for that mean | [+0.01539, +0.01703] | [+0.01399, +0.01447] |
| Retest difference mean (`p50`: unserialized) and SD | −0.00486 (`SD = 0.03806`) | +0.00016 (`SD = 0.00576`) |
| Retest 95% limits of agreement | [−0.07946, +0.06973] | [−0.01112, +0.01145] |
| Outer 95% confidence bounds on agreement | [−0.08854, +0.07882] | [−0.01250, +0.01282] |
| P5 paired ΔS mean during steps 37–44 (`p50`: unserialized) | +0.02863 (`SD = 0.01566`) | +0.02909 (`SD = 0.00522`) |
| P5 recovery step `p50` | 145 (right-censored) | 109 (`max = 114`) |
| Microstate `N1_micro` `max \|ΔS\|` across `200` seeds | 3.90e-6 | 3.91e-6 |

The independent Arm B prediction for the weakest confidence effect was +0.01436. The planning bounds for retest agreement were approximately ±0.0704 in Arm A and ±0.0123 in Arm B, against a registered allowance of ±0.020. Independent calculations from the reported seed counts, means and SDs reproduce the recorded intervals for criteria 1, 3 and 4 and both retest agreement bounds.

Recovery also distinguished the arms, contradicting the Step 0 Arm A recovery forecast (`0.994` predicted pass probability). All eleven positive controls in Arm A had a recovery-step `p50` code of 145 (`n = 200`), above the registered latest acceptable step of 129. The code means the paired trajectory had yet to stay within the margin through the last observation at step 144. For example, the Arm A P5 recovery-window mean was −0.00066 (`n = 200`, `p50`: unserialized, `SD = 0.04180`, 90% interval [−0.00555, +0.00422]). The mean can approach zero across seeds while individual trajectories still differ, and `P4` also missed window-mean TOST (`mean = −0.00656`, `n = 200`, `p50`: unserialized, `SD = 0.04230`, 90% interval [−0.01150, −0.00161]). Arm B P5 had a recovery-step `p50` of 109 and a maximum of 114 (`n = 200`, recovery-window `mean = +0.00013`, `p50`: unserialized, `SD = 0.00004`).

The machine-readable measurements contain the approved arm verdicts and each condition’s criterion estimates, dose contrasts, retest statistics, baseline drift, signal-to-noise results, AUCs and attrition counters. The original pre-sign-off harness report has SHA-256 `2ac3506d91a316a6cef78ce0ca1595882b39415b6859c292149eef236ee0507d`. [Full measurements by arm, criterion and condition](measurements-v1.json)
