# Operations documentation

Operator-internal runbooks, deployment records, and maintenance notes live
here. Most evaluators and integrators can stay in the [Reviewer Guide](../REVIEWER_GUIDE.md)
or [User Manual](../manual/README.md).

## Start here

- [`OPERATOR_RUNBOOK.md`](OPERATOR_RUNBOOK.md) — primary production runbook.
- [`DEFINITIVE_PORTS.md`](DEFINITIVE_PORTS.md) — service and port registry.
- [`database_architecture.md`](database_architecture.md) — PostgreSQL/schema
  ownership and Redis posture.
- [`OFFLINE_EXPORT.md`](OFFLINE_EXPORT.md) — offline, read-only record export
  (`unitares export`), bundle format, AAT/OTLP deviations, verification, and
  Collector replay.
- [`DEPLOYMENT_DATA_CAVEAT.md`](DEPLOYMENT_DATA_CAVEAT.md) — limits on what
  maintainer-deployment counts establish.

## Delivery and automation

- [`RELEASE_PROCESS.md`](RELEASE_PROCESS.md) — server, SDK, container, and
  deployment release checklist.
- [`homebrew-release-sync.md`](homebrew-release-sync.md) — Homebrew tap release
  surface, verification, and acceptance steps.
- [`deployment-env-overlay.md`](deployment-env-overlay.md) — external reviewed
  environment configuration required by the managed MCP deploy.
- [`deployment-inventory.md`](deployment-inventory.md) — the explicit,
  operator-owned inventory that deployment status and dispatch read.
- [`github-workflow-conventions.md`](github-workflow-conventions.md) — branch,
  draft-PR, and delivery contract.
- [`local-pr-review.md`](local-pr-review.md) — local full-diff PR review
  (`scripts/dev/review-local.sh`) against a fresh Ollama reviewer.
- [`ci-issue-surfacing.md`](ci-issue-surfacing.md) — deduplicated CI finding
  experiment.
- [`automation-overrides.md`](automation-overrides.md) — operator metadata for
  the automation census.
- [`automation-census-setup.md`](automation-census-setup.md) — automation-census
  setup behind the dashboard registry.
- [`branch-hygiene-runbook.md`](branch-hygiene-runbook.md) — safe resident
  branch-hygiene sweep.
- [`ci-coverage-validation.md`](ci-coverage-validation.md) — CI shard layout,
  coverage measurements, and the opt-in drills that skip in the default gate.

## Runtime services and residents

- [`resident-roster.md`](resident-roster.md) — configured resident set.
- [`reference-monitoring.md`](reference-monitoring.md) — optional reference
  monitoring agents and the repository, owner and services they are pointed at.
- [`cloud-deploy-runbook.md`](cloud-deploy-runbook.md) — hosting the governance
  stack off the primary machine: exposure, off-site backups, cutover.
- [`inference-hosts-reference.md`](inference-hosts-reference.md) — which models
  UNITARES may ask: the hosts file, the reviewer's host list, launch profiles.
- [`cloud-session-plugin.md`](cloud-session-plugin.md) — why the governance
  plugin is absent in Claude Code cloud sessions, a hook-by-hook audit of what
  survives a residentless container, and the setup-script wiring.
- [`redis-retirement-soak-runbook.md`](redis-retirement-soak-runbook.md) —
  staged Redis mirror-retirement checks and rollback gates.
- [`lease-plane-reference.md`](lease-plane-reference.md) — what the lease plane
  does now: surface ids, API, lease lifecycle, enforcement, rules for changing it.
- [`lease-plane-operator-runbook.md`](lease-plane-operator-runbook.md) — Elixir
  lease-plane operations.
- [`agent-orchestrator-idempotency.md`](agent-orchestrator-idempotency.md) —
  durable PostgreSQL spawn idempotency (`Idempotency-Key` on `POST /v1/agents`)
  and recovery for the BEAM agent orchestrator.
- [`agent-orchestrator-build-lane.md`](agent-orchestrator-build-lane.md) —
  unattended `build.claude` launch profile and scoped worktree lane for
  commissioning work via the agent orchestrator.
- [`agent-orchestrator-adopt-lane.md`](agent-orchestrator-adopt-lane.md) —
  `adopt.codex` launch profile: the credential-free half of
  the PR adoption lane, with its fixed brief in
  [`adopt-lane-brief.md`](adopt-lane-brief.md).
- [`effect-custody-recheck.md`](effect-custody-recheck.md) — file-write custody
  admission, revocation, and recovery against lease-plane state.
- [`dialectic-resolution-effects.md`](dialectic-resolution-effects.md) —
  read-only inventory and state-specific recovery for interrupted dialectic
  runtime effects.
- [`../public-site/README.md`](../public-site/README.md) — public landing page
  and ontology glossary publishing path (`public-site.md` here is a locator).
- [`dormant-capability-registry.md`](dormant-capability-registry.md) — built but
  unwired capabilities and their disposition.

## Validation and evidence records

- [`checkin-refactor-characterization.md`](checkin-refactor-characterization.md) —
  check-in gates, lock and persistence boundaries, failure behavior, and the
  evidence needed before separating the accountability record from EISV.
- [`eisv-instrument-preservation-harness.md`](eisv-instrument-preservation-harness.md) —
  partial, tests-only pin of the EISV estimator and of the read's join mechanics
  (not the anchor-scoped registered cohort), with the estimator input inventory.
- [`agent-analysis-provenance.md`](agent-analysis-provenance.md) — mark every
  load-bearing claim tree / system / inferred; the tree is not the deployment.
- [`model-harness-risk-cohorts.md`](model-harness-risk-cohorts.md) — prospective,
  descriptive model/harness provenance and like-for-like cohort reporting.
- [`ablation-negative-controls.md`](ablation-negative-controls.md) — synthetic
  negative controls for the ablation plumbing.
- [`falsifiability-power-audit-2026-08-23.md`](falsifiability-power-audit-2026-08-23.md)
  — corrected instrument characterisation of the synthetic falsifiability
  harness (original power table withdrawn).
- [`positive-control-validity-2026-08-23.md`](positive-control-validity-2026-08-23.md)
  — when a positive control may make an instrument's silence informative, and the
  coherence-gate control that could not fail.
- [`eisv-ablation-frozen-2026-08-09.md`](eisv-ablation-frozen-2026-08-09.md) —
  frozen trusted-anchor matrix; descriptive non-detection after selection
  adjustment, with read-specific power unresolved in the preserved evidence.
- [`ablation-initiates-finding-2026-06-16.md`](ablation-initiates-finding-2026-06-16.md)
  — historical measurement record, superseded for current lift claims.
- [`self-report-verdict-dependence-2026-06-28.md`](self-report-verdict-dependence-2026-06-28.md)
  — dated verdict-provenance worked example with an inline correction.
- [`tool-surface-audit-2026-09-12.md`](tool-surface-audit-2026-09-12.md) —
  *point-in-time audit (`be117c2`, 2026-09-12):* MCP tool registration,
  dispatch, wire catalog, and introspection audit.
- [`resident-validation-cohort.md`](resident-validation-cohort.md) — experimental
  resident validation tick contract and its local supervised canary invocation
  (`resident-validation-supervised-invocation.md` is now a locator).
- Dialectic reviewer evidence (the 2026-08-09 verdict cohort and the 2026-08-19
  antithesis labels, split at 2026-07-02 and never pooled) lives in
  [`../evaluations/dialectic-reviewer/`](../evaluations/dialectic-reviewer/README.md).

## Archive

- [`archive/README.md`](archive/README.md) — superseded plans, deferred
  handoffs and dated snapshots retired from current guidance: the superseded
  merge-automation plan, the deferred KG lineage dashboard handoff, the
  2026-07-04 consumer UX report, the 2026-04-10 data dictionary (`DATA_NOTES.md`;
  for the current schema read `db/postgres/schema.sql` and
  [`database_architecture.md`](database_architecture.md)), the 2026-06-14
  test-suite triage, the 2026-09-10 public-presentation audit, and the
  2026-10-14 bounded fix-loop readiness audit.

The [top-level documentation index](../README.md) owns audience routing. This
file owns the inventory of operator-internal documents.
