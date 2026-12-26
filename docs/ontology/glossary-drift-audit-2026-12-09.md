# Glossary Drift Audit — 2026-12-09

**Scope:** Semantic sweep of `glossary.md` against master `df339ffe9`, covering
the changes merged since the glossary was last refined (2026-11-28 to
2026-12-07). This is not a re-verification of every historical entry. The
mechanical check (`scripts/dev/check_glossary_drift.py`) passed before and
after this change; every finding below is semantic drift, which that check
cannot see.

**Outcome:** The corrections below are included in the same change. No
runtime behavior, identity policy, enforcement setting, threshold or review
gate changes.

## Lineage stopped gating, and the glossary still said it decided

#3463 changed what a trajectory lineage reading may do.
`src/trajectory_identity.py::assess_lineage` now decides whether a reading may
gate. A schema-1 pair with a server-made signature on either side is reported
and gates nothing (anomaly flag, drift events, genesis reseed, trust-tier
conditions, verification). Schema-2 behavioral lineage runs as a
measurement-only shadow until `V2_LINEAGE_GATES_ACTIVE` is set. Only
caller-signed schema-1 pairs gate as before. The evidence is
`docs/analysis/trajectory-identity-replay-2026-11-29.md` and row 55 of
`eisv-tested-claims-ledger.md`.

Three rows had gone stale:

- `coherence (trajectory identity)` said the weak-to-medium assurance upgrade
  takes the lower of the coherence and lineage similarities and that "with no
  current signature lineage alone decides". An ungated tier is now skipped and
  reports `reading`, never `similarity`, and only a `similarity` reaches the
  upgrade (`src/mcp_handlers/middleware/trajectory_step.py`). When no tier
  runs, verification reports `checked: false` rather than a pass.
- `fingerprint (behavioral / lineage)` described a match test without saying
  which readings can answer it.
- `tier (trajectory trust)` did not say that an ungated reading counts as
  unknown: it cannot newly reach tier 3 and does not demote a tier 3 already
  held (`compute_trust_tier`).

## "Receipt" became a three-way homonym

Before #3442 and #3457 the glossary's only receipt was `drr.v1`, the signed
dialectic resolution receipt, listed under `attestation (descriptive)`. Two
unsigned senses now share the word:

- `checkpoint.acceptance.v1` (interface contract 2.4.0), the durable capture
  record of a check-in. A replay under the same `idempotency_key` returns it
  without assessing again.
- `sync_state.receipt.v1` (contract 2.9.0 opt-in, default since 3.0.0), the
  smallest reply shape of `sync_state`.

An agent told "keep the receipt" could read either unsigned record as
third-party evidence, as the signed one is. The new `receipt` homonym entry
separates the three and states that only `drr.v1` is verifiable.

## One recommendation now has two spellings

#3445 (contract 2.11.0) gave the receipt reply plain `sub_action` labels:
`cirs_block` and `coherence_pause` become `stability_pause`, `void_pause`
becomes `imbalance_pause`, `basin_pause` becomes `state_pause`
(`_RECEIPT_SUB_ACTION_LABELS`). The `compact`, `standard` and `full` replies
keep the estimator names. The glossary's pause entry named only the estimator
names, so an agent holding the default reply had no way back to the entry. The
pause entry now carries the mapping and notes that `stability_pause` merges
two producers.

## The effect veto now follows the actuation posture

#3438 made a `high-risk` behavioral tier advisory under `observe` on the
governed-effect veto: the response carries `verdict_advisory: true` and
refuses nothing. Status, identity tier, effect binding and a
non-`approve`/`guide` action still veto in both postures
(`src/http_routes/effects.py::http_effect_veto`). The verdict entry already
said the effective action may differ under `observe`; it now says the same of
the effect veto, which a reader could otherwise take for a separate gate that
the posture does not reach.

## Considered and not added

- **`innovation`** (#3444): the pre-EMA per-axis residual in
  `eisv.telemetry.v1`. It is defined once in `eisv-telemetry-envelope-v1.md`,
  policy never reads it, and it collides with no other sense in this
  codebase. Add a row if a second sense appears.
- **`operator-decision` / `agent-advisory`** (#3444, #3511): knowledge-graph
  provenance tags, defined once in the shared agent contract and now enforced
  by the store guard. Single home; a glossary row would be a second copy.
- **`progressive` / `full`** tool advertisement (#3446): the
  `tier (tool catalog)` row still answers its question; the mode switch is
  documented where it is configured.

## Housekeeping

The 2026-11-01 sweep moved to `archive/`, per the Maintenance section, and the
ontology and archive indexes point at this record.
