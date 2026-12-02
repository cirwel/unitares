# Trajectory identity replay, 2026-11-29

Read-only. This document records why schema-1 trajectory lineage stops gating
for server-made signatures, why its replacement (signature schema 2) runs as a
measurement-only shadow rather than replacing it, and what is and is not
established. It corrects ledger row 9 (see row 55 in
[`eisv-tested-claims-ledger.md`](../ontology/eisv-tested-claims-ledger.md)) and
carries out conditions 2 to 5 of
[`legacy-coherence-identity-ablation-v0.md`](../proposals/active/legacy-coherence-identity-ablation-v0.md)
for the gating half of the identity path.

## Data and reproduction

Both inputs are exports; neither script opens a database connection.
`core.agent_state` is subject to retention, so a later export returns other
rows; the counts here are the 2026-11-29 snapshot.

- **Signature pairs.** Every `core.identities` row with a
  `trajectory_genesis`, 1,078 of them with a current signature carrying
  comparable data, exported under `default_transaction_read_only=on` with
  `COPY (SELECT json_build_object('agent_id', i.agent_id, 'genesis', i.metadata->'trajectory_genesis', 'current', i.metadata->'trajectory_current', 'trust_tier', i.metadata->'trust_tier', 'genesis_at', i.metadata->>'trajectory_genesis_at') FROM core.identities i WHERE i.metadata ? 'trajectory_genesis') TO STDOUT`.
  Replayed by `scripts/analysis/trajectory_identity_replay.py <repo> <file>`,
  whose recomputation matches `TrajectorySignature.similarity()` on all pairs
  (0 mismatches).
- **Behavioral readings.** `state_json.behavioral_eisv.{E,I,S,V,unread}` for
  every non-synthetic `core.agent_state` row with
  `sensor_eisv_source = 'behavioral'` from 2026-11-18T08:11:03Z (the SH1 era's
  `ambiguous_until`), 7,986 rows, exported with
  `COPY (SELECT json_build_object('id', identity_id, 'b', state_json->'behavioral_eisv'->'E', 'i', state_json->'behavioral_eisv'->'I', 's', state_json->'behavioral_eisv'->'S', 'v', state_json->'behavioral_eisv'->'V', 'unread', state_json->'behavioral_eisv'->'unread') FROM core.agent_state WHERE recorded_at >= '2026-11-18T08:11:03Z' AND synthetic = false AND state_json->>'sensor_eisv_source' = 'behavioral' ORDER BY identity_id, recorded_at) TO STDOUT`.
  An axis listed in `unread` is dropped for that row, matching the estimator's
  own history. Analysed by
  `scripts/analysis/trajectory_identity_behavioral_controls.py <repo> <file>`.

## Schema 1: what the components carry

Of the 1,078 pairs, 1,076 were made by the server's legacy producer on both
sides (it marks `relational.agent_type = non_embodied`).

| Component | Finding (1,076 server-made pairs) |
|---|---|
| β beliefs | `beliefs.values == attractor.center` on both sides in all 1,076 |
| η homeostatic | set point and basin are the attractor centre and covariance; its recovery time is ρ's |
| ρ recovery | `tau_estimate` is 3.0 on both sides in 1,076 of 1,078: the default from the inert legacy coherence, so a constant 1.0 |
| Π preferences | no signature carries `preferences.vector`; the branch never runs |
| δ relational | valence of the governor's own decisions, the self-loop SN1 removed from the sensor |
| α attractor | the one component with independent content |

**Reviving Π from the task-type distribution would add free credit, not
evidence.** 948 of 1,076 current distributions are 100% `mixed`, the value a
check-in gets when it sends no task type, and 965 have identical genesis and
current distributions.

## Schema 1: why α collapses

Ledger row 9 attributed α's collapse to double eps regularisation. That is not
the cause: removing the comparator's eps moves median lineage from 0.961 to
0.957 and moves no trajectory-only tier. Each eps adds 1e-6 to a variance.

The cause is the input and its scale. The signature is built from
`monitor.state.E_history` and its siblings, the ODE state, appended at
`src/governance_monitor.py:862`. Over the 18 pairs whose current signature has
at least 200 observations, the largest per-axis window standard deviation runs
from 0.001 (the regularisation floor, in 4 pairs) to 0.048, while genesis
signatures date from 2026-04-11 to 2026-10-27, across some or all of the A1,
I1, SN1, HU1, SD1 and SH1 changes in `config/eisv_instrument_eras.json` that
moved the ODE's S and I. The six most drifted centres moved 0.16 to 0.29,
which is 11 to 238 window standard deviations; α is below 0.01 for 8 of the 18.
The ~0.63 floor the 2026-07 audit called an age attractor is this: a narrow
window compared across changes to the instrument.

## Schema 1: blast radius of reweighting

Tiers in this table use the pre-change rule, in which lineage gates, so each
row isolates one variant:

| Variant | lineage p50 | below 0.6 | below 0.7 | tiers that move |
|---|---|---|---|---|
| library as of this change (η unweighted) | 0.961 | 2 | 24 | 0 |
| η weighted (before this change) | 0.961 | 2 | 24 | 0 |
| single eps | 0.957 | 2 | 31 | 0 |
| Π from task types | 0.966 | 0 | 5 | 2 |
| β alias dropped | 0.950 | 23 | 97 | 0 |
| coherence-derived ρ excluded | 0.945 | 29 | 134 | 2 |
| all of β, Π, single eps, ρ | 0.935 | 51 | 169 | 3 |

Reweighting changes the number, not what it is computed from. Tiers barely
move because they are set by observation count and confidence: 1,024 of 1,078
sit at tier 1.

## Schema 2: choosing the statistic

The obvious replacement keeps schema 1's method on the right input:
Bhattacharyya similarity between a genesis window and a current window of
behavioral readings, each scaled by its own window variance. It fails a
no-drift control. Of the 10 identities with at least 40 E and S readings in
SH1, two adjacent windows of the same agent score a median of 0.073, and 8 of
10 fall below 0.6. The behavioral values are exponentially smoothed and
autocorrelated, so a 20-reading window's variance is far smaller than the
series' real wander.

Schema 2 (`operating_point_similarity`) scales the move in the window mean by
the agent's long-run spread on that axis (the estimator's Welford baseline),
floored at the estimator's own `MIN_MEANINGFUL_EISV_STD` (0.05):
`exp(-Σ (m_cur − m_gen)² / (8 max(σ_long, 0.05)²))`. On the same data, with the
spread taken from readings before the compared window:

| Control | Result |
|---|---|
| no drift: adjacent windows of one agent | median 0.985, but 2 of the 5 identities with enough earlier readings for a spread fall below 0.6 |
| lag: same agent, windows 1, 2, 4, 8, 16 apart | medians 0.988, 0.973, 0.966, 0.962, 0.958 |
| positive: first window of agent A vs last window of agent B, against the same agent's own | same agent median 0.608 (n = 5), cross agent median 0.024 (n = 45, p90 0.604); P(same > cross) = 0.86 |

It is better than the window-variance statistic on every control, separates
agents weakly, and still fails the no-drift control for 2 of 5 identities. That
is enough to keep measuring it and far too little to let it decide anything.
`tests/test_trajectory_identity_v2.py` pins the no-drift contrast on a
synthetic smoothed AR(1) series.

## What the change does

- **Schema-1 lineage with a server-made signature on either side no longer
  gates:** no anomaly flag, no drift event, no genesis-reseed guard, no
  verification tier (a verification left with no tier reports `checked:
  false`), and no lineage reading in the trust tier. The tier rules treat that
  as unknown lineage: tier 2 rests on observation count and confidence, tier 3
  cannot be newly reached (it requires lineage evidence) and a tier 3 already
  held is kept. The reading is still reported
  (`lineage_status: server_schema_1_ungated`; `lineage_reading` on the
  trust-tier dict; `reading`, never `similarity`, on a skipped verification
  tier). A drift alert raised earlier by such a lineage is cleared once. A pair
  of caller-signed (embodied) signatures keeps gating as before; callers cannot
  claim the server's marker (`relational.agent_type = non_embodied`), which is
  stripped from caller signatures.
- **The anchor genesis is untouched.** No code path in this change writes
  `trajectory_genesis`. It stays immutable at tier 2 and above and is recreated
  only by the operator (`scripts/ops/rebaseline-genesis.sh`), so the open
  question in #1407 stays open.
- **Schema 2 runs as a shadow** under `metadata.trajectory_behavioral_v2`:
  per axis, the mean of the last 20 behavioral readings and, once the agent has
  40 readings on it, the long-run spread; stamped with the instrument (era and
  effective-configuration id; a configuration change within an era counts as a
  new instrument). Its own genesis is built from the axes with a full window
  and a spread *and* at least a full window of readings counted since the
  shadow first saw that axis under this instrument
  (behavioral histories can survive a restart in the JSON snapshot, so a
  window stamped with a new era could otherwise hold old-era readings); it is
  archived and recreated when the era changes. The long-run spread itself is
  not reset at an instrument change: it pools readings from before and after,
  so it can be wider or narrower than the new instrument's own spread (narrower
  when the change raises the variance without moving the mean), which would
  bias the shadow reading toward or away from drift until new readings
  dominate the pool. Nothing reads the key to decide
  anything, and it writes no audit events. The check-in response reports it as
  `trajectory_identity.behavioral_lineage` with `gates: false`.
- **Caller-supplied signatures are held to schema 1** at onboarding, check-in
  and verification, and a verification with nothing comparable reports
  `checked: false` (`trajectory_unverified` on resume) instead of a pass.
- **η is no longer weighted** in schema 1, matching the reference
  implementation (anima-mcp #178) and the paper's v0.16 Appendix A. No tier
  moves.

## Expected effect

Trajectory-only trust tiers, in this snapshot: 5 of 1,078 keep a tier 3 they already
hold that the schema-1 lineage would have demoted to 2 (unknown lineage does
not demote an earned tier 3); none move otherwise in the snapshot. Going
forward, an identity with a server-made side is not newly promoted to
trajectory-only tier 3, which needs lineage evidence that no longer exists for
it; under the old rule that promotion rested on the reading this change finds
measures the instrument. Server-made identities raise
no drift events (2 anomalies in the snapshot). Risk scores do not change: the
trajectory risk adjustment has been advisory since #3294. Pause and verdict
rates do not change: no verdict reads trajectory identity.

## Not established

- That schema-2 lineage is good enough to gate anything. P(same > cross) is
  0.86 on 5 same-agent pairs and 45 cross-agent pairs.
- Thresholds for schema 2.
- Whether trajectory lineage should ever gate genesis immutability (#1407).
