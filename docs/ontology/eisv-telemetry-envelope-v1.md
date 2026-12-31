# EISV telemetry envelope v1

**Status:** additive observability contract

**Policy effect:** none
**Storage:** `core.agent_state.state_json.eisv_telemetry`

The envelope makes the EISV chain inspectable without turning measurement into
judgment:

```text
measurement → derivation → policy evaluation → enforcement result
```

It is written once per check-in inside the existing append-only JSONB state
row. No migration is required. Rows that predate the envelope remain readable
and are labeled `eisv.telemetry.summary.legacy`; missing provenance is reported,
not inferred.

## Full persisted shape

```json
{
  "schema": "eisv.telemetry.v1",
  "measurement_id": "uuid",
  "observed_at": "ISO-8601",
  "measurement": {
    "primary": {"source": "behavioral", "values": {"E": 0, "I": 0, "S": 0, "V": 0}},
    "behavioral": {
      "observation_source": "behavioral_sensor | physical | continuity_fallback | …",
      "raw_observation": {"E": 0, "I": 0, "S": 0},
      "innovation": {"E": 0, "I": 0, "S": 0, "V": 0},
      "smoothed": {"E": 0, "I": 0, "S": 0, "V": 0},
      "confidence": 0,
      "updates": 0,
      "warmup": {},
      "alphas": {},
      "v_formula_version": 2
    },
    "ode": {"source": "ode_diagnostic", "values": {"E": 0, "I": 0, "S": 0, "V": 0}},
    "submitted_sensor": {"source": "physical | behavioral", "values": {}},
    "submitted_afferents": {
      "schema": "eisv.submitted_afferents.v1",
      "source": "physical",
      "source_field": "afferents | body_anima | anima",
      "measurement_role": "raw_afferents",
      "policy_applied": false,
      "dimension_limit": 16,
      "valid_dimension_count": 1,
      "truncated": false,
      "values": {"presence": 0},
      "provenance": {
        "status": "caller_declared | undeclared",
        "source": "caller-declared bounded text",
        "role": "caller-declared bounded text"
      }
    }
  },
  "derivation": {
    "kind": "behavioral_sensor | caller_published_sensor | …",
    "formula": "src.behavioral_sensor.compute_behavioral_sensor_eisv",
    "formula_version": "behavioral_sensor.v1",
    "inputs": {},
    "components": {
      "schema": "behavioral_sensor.components.v1",
      "mode": "measurement_only",
      "policy_applied": false,
      "dimensions": {
        "E": {"base_value": 0, "value": 0, "components": [], "adjustments": []}
      }
    },
    "calibration_signal": {
      "schema": "eisv.calibration-signal.v1",
      "mode": "measurement_only",
      "policy_applied": false,
      "deployed": {"scope": "fleet", "freshness_status": "unknown"},
      "agent_candidate": {"scope": "agent", "evidence_status": "no_data"}
    },
    "missing_inputs": [],
    "computed_observation": {}
  },
  "shadow_ablations": {
    "schema": "eisv.shadow_ablations.v1",
    "mode": "measurement_only",
    "policy_applied": false,
    "candidates": {
      "legacy_coherence_neutralized": {"behavioral_sensor": {}, "trajectory_identity": {}, "derived_confidence": {}},
      "decision_self_loop_neutralized": {"behavioral_sensor": {}},
      "regime_self_loop_neutralized": {"behavioral_sensor": {}}
    }
  },
  "policy_evaluation": {},
  "enforcement": {},
  "self_report": {
    "mode": "measurement_only",
    "policy_applied": false,
    "confidence_reported": 0,
    "confidence_effective": 0,
    "confidence_dampened": false,
    "confidence_statement_source": "stated"
  }
}
```

The behavioral derivation retains only the last ten history values because the
live formula reads only that suffix. Outcome history is capped at twenty and
reduced to the fields used by the formula: outcome type, bad/good flag, numeric
score, and verification source. The verification source is null whenever
`UNITARES_OUTCOME_PROVENANCE_FILTER` is off (the default), because the outcome
loader does not select it; read provenance from `audit.outcome_events`, never
from the envelope (`docs/evaluations/eisv-ei-referent/result-v0.md`). Free-form
outcome detail, response text, credentials, prompts, and tool payloads are
excluded.

`shadow_ablations` holds one-step, measurement-only counterfactuals of the
behavioral observation, each with its intervention, what it does not model, and
its candidate-minus-deployed delta: legacy coherence neutralized, the decision
self-loop neutralized (E's `decision_history`), and the regime self-loop
neutralized (S's regime-instability term, contract ledger row 46). They are
present only when the server computed the behavioral sensor on that check-in.
No policy reads them.

`self_report` records what the agent stated on the check-in: its confidence as
reported, as used after identity-assurance dampening, and
`confidence_statement_source` (`"stated"`, `"capped"`, `"defaulted"` when a
relay default supplied the numeric value rather than the caller, or
`"not_stated"` when confidence was omitted). It is measurement-only.
It exists so a calibration referent can pair stated confidence with outcomes
something else verified; before it, confidence survived only on self-reported
outcome rows, too sparse to pair (contract ledger row 48). `null` means the
record was not written, distinct from a check-in that stated no confidence.

For behavioral observations, `derivation.components` records the exact weighted
terms and ordered post-blend adjustments in the submitted behavioral sensor.
Sources, defaults, and compatibility inputs such as `legacy_tanh_v` are named
rather than collapsed into an unexplained score. E, I, and S are then clamped
and smoothed by `BehavioralState`; its V is separately derived as an EMA of the
raw E-I imbalance. `measurement.behavioral.innovation` records each axis's
pre-EMA surprise (`observation - prior_smoothed` across `E`, `I`, `S`, and `V`),
exposing single-check-in shocks attenuated by `1 - alpha`; the whole field is
`null` on legacy snapshots that predate it, and per-axis entries are `null` on
seed readings (`ramp_count == 0`) and on held/unread axes. The sensor's
history-derived V is diagnostic (and may be an
ODE-coupling input when configured), not the raw input to behavioral V. Policy
never reads `innovation` or the component record itself.

`derivation.unobserved_share` states how much of each published E, I and S
value rests on a default instead of a supplied reading. For each dimension it
is the fraction of the final value's weight carried by terms the component
record flags `observed: false`, with each base term's weight carried through
the later blends; `mean` averages the three, and `defaulted_terms` names the
terms counted. 0 means every weighted term was supplied and 1 means the value
is entirely defaults. V is omitted because it is derived from E and I. The
figure is a lower bound: a term flagged observed can still sit at a clip bound
or arrive as the same constant on every check-in, which a single check-in
cannot show. It is `null` when the sensor produced no component record. It is
measurement-only: it changes no E/I/S/V value and policy never reads it. The
compact summary carries the mean as `unobserved_share`.

`derivation.calibration_signal` records both the legacy fleet strategic
aggregate and the per-agent calibration signal. Under the default `SN1`
posture (`UNITARES_PER_AGENT_I_CALIBRATION=1`), eligible per-agent tactical
calibration feeds `I` (while unread `I` holds under `HU1`), and the legacy
fleet aggregate is retained for provenance only unless
`UNITARES_PER_AGENT_I_CALIBRATION=0` restores it. New attributed outcome pairs
carry UTC activity timestamps, and per-agent calibration applies its freshness
and sample eligibility gates; legacy fleet bins have no timestamps, so their
freshness is explicitly unknown.

### Submitted afferents

`measurement.submitted_afferents` preserves the finite numeric dimensions a
physical caller published before projecting them into EISV. This keeps a
separately published body channel such as presence longitudinally observable without
mislabeling it as Valence or giving it decision authority.

New callers should publish either a flat `sensor_data.afferents` mapping or:

```json
{
  "afferents": {
    "values": {"presence": 0.52},
    "provenance": {
      "schema": "sensor.afferents.v1",
      "source": "substrate_probe",
      "role": "physical_self_sense"
    }
  }
}
```

The existing `body_anima` field and its legacy `anima` alias are compatibility
inputs. The recorder keeps at most 16 dimensions, requires finite numeric
values with safe, whitespace-unambiguous identifier names, caps names and
provenance text, rejects booleans/strings/nested payloads and secret-shaped
names across allowed separators, and retains only `schema`, `source`, `role`,
`scale`, and `units` provenance keys. `valid_dimension_count` reports the valid
pre-cap cardinality and `truncated` reports whether the 16-dimension cap omitted
any valid dimensions. Values remain in the caller's native scale; UNITARES
neither clamps nor interprets them. Caller-declared provenance is descriptive,
not verification.

This field is deliberately measurement-only: it is assembled before the locked
update into a dedicated call-local sidecar outside `agent_state`, copied into
the append-only envelope after policy resolution, and never passed to the
behavioral estimator, ODE, basin classifier, or actuator. Compact summaries
expose only source, field, retained and valid dimension counts/names, truncation,
and the explicit `policy_applied` flag—not the values.

`measurement.primary.source` answers which state vector is presented as the
primary reading. `measurement.behavioral.observation_source` answers which
instrument the behavioral estimator actually consumed. They are deliberately
different questions: a physical observation may be smoothed into the primary
behavioral state. The compact projection's `measurement_source` names that
underlying instrument only when behavioral state is primary; during warm-up it
remains `ode_fallback` so the displayed ODE values are not mislabeled.

## Read surfaces

- Full `process_agent_update(response_mode="full")` responses include the
  persisted envelope.
- `GET /v1/agents/{agent_id}/history` returns a compact per-point `telemetry`
  projection. Add `include_telemetry=true` to include every full envelope, or
  `include_telemetry=latest` to attach only the newest returned envelope. Its
  `trajectory_context` describes the requested pre-decimation scope, elapsed
  wall-clock time, cadence gaps, source/maturity transitions, and descriptive
  OLS slopes per elapsed hour.
- `/v1/eisv/recent` and WebSocket `eisv_update` events carry only the compact
  summary so the broadcaster ring buffer stays bounded. Raw `sensor_data` is
  never duplicated onto either broadcast surface.
- Dialectic pause evidence projects only the finite numeric `primary` and `ode`
  EISV lanes with bounded source identifiers. Raw sensors, submitted afferents,
  and caller-declared provenance are excluded from reviewer prompts.
- `GET /v1/eisv/telemetry-health?days=30` returns a cached, read-only fleet
  aggregate over measured state rows: rollout coverage, primary/consumed source
  rates, warmup, missing inputs, same-row contract checks, strict outcome-linked
  calibration, and policy-requested versus enforcement-applied counts. The core
  dashboard does not render it; a deployment can show it through a dashboard
  extension tab (`UNITARES_DASHBOARD_EXT_DIR`, see `dashboard/EXTENSIONS.md`).
  Windows are clamped
  to 1–90 days and cached for 30 seconds so a monitor view does not turn into a
  database load generator.
- `export_monitor_history(..., "json")` now exposes separate ODE and behavioral
  in-memory streams. It explicitly states that per-row source, policy, and
  enforcement history belongs to the append-only envelopes.
- `eisv_skeptic_report.py` reports envelope coverage and marginal
  source/warmup/enforcement/missingness strata. `eisv_ablation_matrix.py`
  exposes the same strata with `--telemetry-strata` and reproducible cohort
  cutoffs with `--as-of`; enforcement remains an audit stratum, never a
  predictor or causal-prevention claim.

## Telemetry-health semantics

The health report calls a row *covered* only when it carries the recognized
`eisv.telemetry.v1` schema. Pre-envelope rows stay in the state-row denominator
but never receive an inferred envelope, source, warmup phase, policy decision,
or actuator result. This makes rollout progress and the evidence gap visible at
the same time.

Contract violations are limited to invariants inside one persisted observation:
recognized envelopes must carry their measurement, derivation, policy, and
enforcement fields; the policy input must match the stored risk/verdict/source;
applied enforcement must have been requested; request state must match the
policy action; and the behavioral-confidence gate must agree with the primary
source. Malformed and unsupported envelope values are included in the contract
denominator but excluded from rollout coverage. Historical rows are not
re-judged using current risk thresholds.

The health report payload separately publishes the three current numeric vocabularies
(`behavioral_verdict`, `experience_summary`, and `health_status`). Their bands
overlap by design. Policy can also be overridden by legacy coherence-compatibility
or void gates, while health is risk/void-derived; those policy overrides are not
additional health evidence. Different words for the same risk value are visible
but are **not** automatically counted as contradictions.

Outcome bins use only strict external anchors, exclude structurally marked
controlled fixtures, require a prior state at least five minutes before the
outcome, and require that prior state to carry the envelope. Rates are clustered
by prior `measurement_id` (falling back to agent + state timestamp), with sparse
and single-class bins labeled. This is descriptive calibration plumbing, not the
baseline-relative lift test performed by the skeptic/ablation reports.

## What this does not claim

The envelope exposes operational measurements and their provenance. It does
not expose hidden activations, establish machine qualia, verify a
caller-published physical sensor, or validate the behavioral formula. Those are
separate empirical questions. It also does not alter thresholds, verdicts,
gap-suppression, or circuit-breaker behavior. Recording an afferent does not
establish that it is independent, useful, or suitable for promotion into EISV;
those require a separately preregistered incremental-information test.
