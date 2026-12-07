# S-axis v1 validation result

**Evidence retained.** Both RK1 arms retained all 200 paired seeds, numbered 0–199. Each arm recorded zero incomplete streams, zero non-behavioral terminal states, zero excluded degenerate reports, one clipped complexity input and zero clipped confidence inputs. The baseline clones agreed in both arms. The seed-0 replay matched in both arms. On seeds 0–7, all five mutant checks rejected their designated perturbations in Arm B. The extra M4 check in Arm A also succeeded.

The single offline acquisition ran from 05:49:43 to 06:53:28 UTC on 2026-12-06 at registration commit `ca745a27b2d07260729cf3615f490a2633acf70a`. Arm A allowed the historical RK1 regime to switch. Arm B held its instability input at 0.12. The approved engineering margin was 0.010 S units. [Registered protocol](../../proposals/registered/eisv-s-validation-v1.md) · [Frozen predictions](../../proposals/registered/eisv-s-prediction-v1.md)

## Approved arm verdicts

On 2026-12-07 the operator replied “approve” when asked to record the two verdicts below for the reconstructed RK1 estimator under the registered synthetic interventions.

| Arm | Verdict | Basis under §7 |
|---|---|---|
| A · regime switching | **NOT ESTABLISHED** | Recovery and retest agreement both missed their registered limits. Both failures are observed contradictions. |
| B · regime instability held at 0.12 | **FAITHFUL UNDER THESE SYNTHETIC INTERVENTIONS** | All five criteria passed. The harness exercised the declared estimator inputs, including tool velocity through its isolated injection hook. |

Both arms met the magnitude bands and minimum response for all eleven positive controls, all five adjacent dose contrasts, and specificity for all nine negative controls tested for equivalence. Arm A missed the recovery deadline for all eleven positive controls. Arm B met the recovery criterion for all eleven. The outer confidence bounds for retest agreement exceeded the ±0.020 allowance in Arm A and fell inside it in Arm B.

## Measurements

| Measurement | Arm A, switching | Arm B, held |
|---|---:|---:|
| Weakest confidence intervention, mean paired onset ΔS | +0.01621 | +0.01423 |
| Two-sided 90% interval for that mean | [+0.01539, +0.01703] | [+0.01399, +0.01447] |
| Retest difference SD | 0.03806 | 0.00576 |
| Retest 95% limits of agreement | [−0.07946, +0.06973] | [−0.01112, +0.01145] |
| Outer 95% confidence bounds on agreement | [−0.08854, +0.07882] | [−0.01250, +0.01282] |
| P5 paired ΔS during steps 37–44 | +0.02863 | +0.02909 |
| P5 median recovery step | 145 (right-censored) | 109 |

The independent Arm B prediction for the weakest confidence effect was +0.01436. The planning bounds for retest agreement were approximately ±0.0704 in Arm A and ±0.0123 in Arm B, against a registered allowance of ±0.020. Independent calculations from the reported seed counts, means and SDs reproduce the recorded intervals for criteria 1, 3 and 4 and both retest agreement bounds.

Recovery also distinguished the arms. All eleven positive controls in Arm A had a median recovery code of 145, above the registered latest acceptable step of 129. The code means the paired trajectory had yet to stay within the margin through the last observation at step 144. For example, the Arm A P5 recovery-window mean was −0.00066 with 90% interval [−0.00555, +0.00422]. The mean can approach zero across seeds while individual trajectories still differ. Arm B P5 had a median recovery step of 109 and a maximum of 114.

The machine-readable measurements contain each condition’s criterion estimates, dose contrasts, retest statistics, baseline drift, signal-to-noise results, AUCs and attrition counters. The original harness report has SHA-256 `2ac3506d91a316a6cef78ce0ca1595882b39415b6859c292149eef236ee0507d`. [Full measurements by arm, criterion and condition](measurements-v1.json)
