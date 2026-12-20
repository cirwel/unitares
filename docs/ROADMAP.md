# Roadmap

**Last reviewed:** 2026-11-28

This roadmap states priorities, not delivery dates. Deployed behavior is defined
by releases and canonical documentation, not by this file.

## Now — the core record, with the `SH1` EISV stability baseline

On 2026-11-18, following the HU1/SD1/SH1 cutover (#3286), an agent advisory
(ratified by `"proceed best"`, clarified as `agent-advisory` by the operator on
2026-11-28, KG `2026-11-29T03:50:59.081581+00:00` and
`2026-11-29T03:51:13.736476+00:00`) shifted default effort to the core boundary —
#3294 (agent-visible risk stops carrying the trajectory adjustment), #3295 (pause
refusals are audited) and #3296 (export carries the record without the estimator)
— while keeping `SH1` persisted estimator values steady against unvalidated
churn. Additive, non-perturbing telemetry (such as pre-EMA `innovation`
residuals) requires no era split, and `kind: "value"` estimator changes reopen on
a verified defect, post-settlement replay/outcome evidence, or operator direction
(subject to the registered stop rule and `eisv-core-boundary-v0.md` §13 gates).
Baseline note: [`eisv-maths-roadmap-v0.md`](proposals/active/eisv-maths-roadmap-v0.md).

Before that, an earlier agent advisory (`"proceed, lets do it"`, 2026-10-13, KG
`2026-10-13T06:51:25.457474+00:00`) prioritized EISV instrument repair and
evaluation while retaining the optional-module direction adopted by the operator
on 2026-10-10 (`"Adopt: optional module"`). EISV stays
a supported, visible instrument with an active research track. Its runtime
dependency boundary, research priority, and intervention authority are separate
decisions. The operator lifted the feature freeze on 2026-10-15; the
registered study's instrument-preservation requirements remain in force.
Since 2026-10-15 they gate live-path changes through a data boundary rather
than a freeze: a change lands once its PR records the instrument-change time
([stop-rule amendment](proposals/registered/eisv-outcome-grounding-stop-rule-v0.md#amendment-2026-10-15-data-boundary-at-the-first-instrument-change)).

- **EISV instrument quality (superseded by the 2026-11-18 `SH1` stability advisory).** The
  [instrument quality plan](plans/eisv-instrument-quality-2026-10-13.md) set the
  earlier sequence:
  reproduce S's intervention responses, specify the follow-up validation before
  collecting new results, and repair the evidence inputs and feedback loops in
  E and I within the preservation constraints. Keep readings and their sources
  accessible to agents; evaluate whether that guidance helps separately from
  whether an intervention improves outcomes.

  EISV is moving out of the core to an optional module subscribed to check-ins
  (operator decision 2026-10-10; architecture plan:
  [`docs/proposals/active/eisv-core-boundary-v0.md`](proposals/active/eisv-core-boundary-v0.md)).
  The ownership move is pending and follows that plan's staged authorization.
  EISV results do not gate core work. The registered stop rules are unchanged.

  - Run a validation cohort of **independent draws** with a preregistered protocol,
    reporting effective independent clusters rather than nominal agent count, and
    publish negative or inconclusive results
    ([#1607](https://github.com/cirwel/unitares/issues/1607)).

    An operator other than the maintainer is **one route to independence, not a
    precondition**. The 2026-07-30 individuality read failed at effective n=4
    against a nominal n=7 because three of the eligible "agents" were one
    replicated Raspberry Pi (E r=0.952, I r=0.932, S r=0.998, byte-identical rows
    at matched timestamps). That is an independence-accounting problem, and
    recruiting a stranger does not fix it while the accounting stays wrong.
    Heterogeneous model families and machine-checked task corpora under this
    operator supply independent draws; synthetic traffic still does not.

    This item gates **efficacy** claims under "Later". It does not gate the
    instrument-frame work — reliability, faithfulness under intervention, and
    calibration — which needs neither external labels nor another operator
    (see `docs/ontology/eisv-proprioception-contract.md`, "Sensory class split").
    A fitted or outcome-learned estimator (fitted blend weights, a learned
    readout) is efficacy work, not instrument-frame work: it is gated like other
    efficacy work and waits on the 2026-12-01 outcome read. That fitting it to
    the same label channel would not by itself reopen the outcome question if
    the 2026-12-01 read FAILs was decided 2026-09-25 under the operator's
    recorded delegation, and is
    ratified on merge, as a pre-read clarification in the registered stop rule
    (`docs/proposals/registered/eisv-outcome-grounding-stop-rule-v0.md`,
    "Pre-read clarification — drafted 2026-09-25"); the contract's "Fitted and
    learned estimators" section places the work and points there.

- **A second, independent operator.** Someone other than the maintainer runs
  UNITARES on infrastructure they control, connects agents from different
  vendors, keeps attributed findings and review decisions, and reconstructs work
  after a handoff or restart. Every point where they needed the maintainer's
  help is recorded as a defect in the product, not in the operator
  ([`docs/proposals/active/independent-operator-cohort-enrollments.md`](proposals/active/independent-operator-cohort-enrollments.md)).

- **A pre-registered cross-vendor review study.** Cold same-family and cold
  cross-family review compared on matched artifacts, with equal context and
  review budgets, blinded defect adjudication, false-positive reporting, and
  fixed stopping rules, separating the review effect from what UNITARES adds
  (routing, attribution, preserved decisions). It needs no second operator and
  remains a parallel priority. On 2026-10-10, cross-family reviews routed through
  UNITARES found defects that same-family rounds had missed on three artifacts;
  that motivates the study and is not its result.

- **Two exports, for legibility rather than capability (shipped):** an
  audit-trail export in the shape of the IETF Agent Audit Trail draft (revision
  11, an individual Internet-Draft), and OTLP/JSON traces under the
  OpenTelemetry GenAI conventions (v0.1.0, still in development upstream), both
  written offline by `unitares export`
  ([manual §6.8](manual/06-operating.md#68-exporting-the-record-for-offline-reading)).
  Both let an evaluator read the record without this server's own tooling;
  neither adds a mechanism or an efficacy claim. Recorded as gaps by the
  2026-09 claims audit
  ([`docs/ontology/competitive-analysis-2026-09.md`](ontology/competitive-analysis-2026-09.md)).

## Next — reduce maintenance and integration friction

- Extract a few low-risk package boundaries from the flat `src/` and `tests/`
  layout without a mass rewrite
  ([#1606](https://github.com/cirwel/unitares/issues/1606)).
- Maintain and test the compatibility map for the server, SDK, governance
  plugin, and host adapters.

## Recently shipped (see releases and the changelog for detail)

- `unitares-sdk` 0.6.0 published to PyPI via trusted publisher, with strict-by-default identity (`client_session_id` + `continuity_token`) and Ed25519 lease-holder attestations.
- Operator CLI (`./scripts/unitares update` with pre-migration database backups and deep-health verification, and `./scripts/unitares model` for OpenAI-compatible local model servers) plus the Apple Silicon Homebrew preview tap.
- One-command `make release-prep` workflow and automated release-seam gates (`scripts/ops/prepare_release.py`).
- Versioned multi-architecture container images with SBOM and build provenance,
  published from the release workflow.
- Documentation lifecycle review: archive/split candidates adjudicated
  ([#1605](https://github.com/cirwel/unitares/issues/1605)); doc health gate green.
- Watcher tests isolated from live operator state
  ([#1608](https://github.com/cirwel/unitares/issues/1608)).

## Later — only after independent evidence

- **NeMo Relay upstream plugin submission, side-by-side harness run, and
  execute-plane follow-up: parked** after the 2026-11-03 renew-or-stop
  checkpoint in
  [`proposals/archive/relay-substrate-relayering-v0.md`](proposals/archive/relay-substrate-relayering-v0.md)
  passed untouched (the optional NeMo Relay exporter/gate shipped as an SDK
  extra; the execute-plane comparative read in
  [`proposals/archive/execute-plane-design-read-v0.md`](proposals/archive/execute-plane-design-read-v0.md)
  is complete and carries no implementation authority or efficacy claim). Reopen
  only with a concrete cohort or external-runtime need.

- **Multi-principal trust, including multi-operator and mutually
  distrustful-governor experiments: not scheduled without external funding or
  an outside principal** (decided 2026-09-25; funding condition added
  2026-10-19). It
  is a separate claim: whether identity, attestation, and enforcement survive a
  principal who does not share this authority. The validation cohort under
  "Now" does not establish it, and it does not gate the cohort. As of
  2026-09-25 no second principal and no external verifier exist, and a second
  host run by the same operator is not a second principal. **Wake conditions:**
  a real outside party, a person or organisation with its own administrative
  root, asks to verify a record from this deployment; or external funding for
  the multi-principal testbed is awarded, or an outside principal commits to
  take part in it. On unfunded single-operator time the evidence path would
  be outreach, not engineering; outreach is not scheduled either. See the
  [decision record](proposals/archive/federation-trust-decisions-2026-09-25.md)
  (and its 2026-10-19 addendum)
  and [`docs/SCOPE_AND_THREAT_MODEL.md`](SCOPE_AND_THREAT_MODEL.md).
- Efficacy claims for policy actuation, and any change to the default
  `observe` posture (default since v4.0.0, #3131; `enforce` stays opt-in).
- Stabilization commitments for a 1.0 server/API surface.

## Standing non-goals

- Replacing model evaluations, sandboxes, or action-level guardrails.
- Treating EISV as a universal ethics, correctness, or outcome score.
- Converting paper mathematics into production claims without deployed and
  reproducible evidence.

Priority changes should be proposed in an issue with the evidence, affected
users, and tradeoffs. The maintainer updates this page when the ordering changes.
