# Roadmap

**Last reviewed:** 2026-12-23

This roadmap states priorities, not delivery dates. Deployed behavior is defined
by releases and canonical documentation, not by this file. The decisions behind
each item are in the linked records; this page carries only the current order.

## Now

- **The core record first.** Default effort goes to identity, claims and
  evidence, review, outcomes, and reconstruction. EISV results do not gate core
  work.

- **Hold the EISV estimator steady.** EISV stays a supported, visible instrument.
  Its persisted values stay on the current baseline (`SH1`). A change to those
  values reopens on a verified defect, replay or outcome evidence, or operator
  direction, under the registered stop rule and the gates in
  [`eisv-core-boundary-v0.md`](proposals/active/eisv-core-boundary-v0.md) §13.
  Additive telemetry that does not perturb the values needs no era split. Any
  change to the live update path records its instrument-change time
  ([stop-rule amendment](proposals/registered/eisv-outcome-grounding-stop-rule-v0.md#amendment-2026-10-15-data-boundary-at-the-first-instrument-change)).
  Baseline note:
  [`eisv-maths-roadmap-v0.md`](proposals/active/eisv-maths-roadmap-v0.md).

- **Move EISV out of the core.** EISV becomes an optional module subscribed to
  check-ins. The ownership move is pending and follows the staged authorization
  in [`eisv-core-boundary-v0.md`](proposals/active/eisv-core-boundary-v0.md).
  Runtime dependency, research priority, and intervention authority are separate
  decisions.

- **Independent validation is still outstanding.** Recruitment for the
  independent-operator cohort closed with no enrollment
  ([record](proposals/active/independent-operator-cohort-enrollments.md),
  [#1607](https://github.com/cirwel/unitares/issues/1607)), and the registered
  outcome read closed for insufficient eligible evidence: inconclusive, not a
  null and not a refutation
  ([result](proposals/registered/eisv-outcome-grounding-stop-rule-v0.md#result-2026-11-03)).
  Reopening the outcome question needs a new premise, not more rows.

  What a next attempt must satisfy:

  - Independent draws under a preregistered protocol, reported as effective
    independent clusters and not as a nominal agent count, with negative and
    inconclusive results published.
  - Another operator is one route to independence, not a precondition.
    Heterogeneous model families and machine-checked task corpora under this
    operator also supply independent draws. Synthetic traffic and replicated
    hosts do not.
  - This gates efficacy claims under "Later". It does not gate instrument-frame
    work (reliability, faithfulness under intervention, calibration), which
    needs neither external labels nor another operator
    ([contract, "Sensory class split"](ontology/eisv-proprioception-contract.md)).
  - A fitted or outcome-learned estimator is efficacy work. Refitting on the
    same label channel is not a new premise
    ([contract, "Fitted and learned estimators"](ontology/eisv-proprioception-contract.md)).

- **A second, independent operator.** Someone other than the maintainer runs
  UNITARES on infrastructure they control, connects agents from different
  vendors, keeps attributed findings and review decisions, and reconstructs work
  after a handoff or restart. Every point where they needed the maintainer's
  help is a defect in the product, not in the operator. No one has enrolled.

- **A pre-registered cross-vendor review study.** Cold same-family and cold
  cross-family review compared on matched artifacts, with equal context and
  review budgets, blinded defect adjudication, false-positive reporting, and
  fixed stopping rules. It separates the review effect from what UNITARES adds
  (routing, attribution, preserved decisions) and needs no second operator. The
  protocol is not yet registered.

## Next

- Maintain and test the compatibility map for the server, SDK, governance
  plugin, and host adapters ([`COMPATIBILITY.md`](COMPATIBILITY.md)).

## Shipped

[`CHANGELOG.md`](CHANGELOG.md) and the [release notes](releases/) are the record.

## Later, only after independent evidence

- **NeMo Relay upstream plugin submission, side-by-side harness run, and
  execute-plane follow-up: parked.** The optional exporter and gate shipped as an
  SDK extra, and the
  [comparative read](proposals/archive/execute-plane-design-read-v0.md) is
  complete with no implementation authority or efficacy claim. Reopen only with
  a concrete cohort or external-runtime need
  ([record](proposals/archive/relay-substrate-relayering-v0.md)).

- **Multi-principal trust, including multi-operator and mutually
  distrustful-governor experiments: not scheduled without external funding or an
  outside principal.** It is a separate claim: whether identity, attestation,
  and enforcement survive a principal who does not share this authority. The
  validation work under "Now" does not establish it and is not gated by it. A
  second host run by the same operator is not a second principal. It wakes when
  an outside party with its own administrative root asks to verify a record from
  this deployment, when funding for the multi-principal testbed is awarded, or
  when an outside principal commits to take part. See the
  [decision record](proposals/archive/federation-trust-decisions-2026-09-25.md)
  and [`SCOPE_AND_THREAT_MODEL.md`](SCOPE_AND_THREAT_MODEL.md).

- Efficacy claims for policy actuation, and any change to the default `observe`
  posture (`enforce` stays opt-in).

- Stabilization commitments for a 1.0 server/API surface.

## Standing non-goals

- Replacing model evaluations, sandboxes, or action-level guardrails.
- Treating EISV as a universal ethics, correctness, or outcome score.
- Converting paper mathematics into production claims without deployed and
  reproducible evidence.

Priority changes should be proposed in an issue with the evidence, affected
users, and tradeoffs. The maintainer updates this page when the ordering changes.
