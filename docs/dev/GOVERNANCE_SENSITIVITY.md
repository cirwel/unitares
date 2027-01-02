# Governance-sensitivity inventory

Companion to the threat model's ["the governor is authored by the
governed"](../SCOPE_AND_THREAT_MODEL.md) subsection and to
[#1671](https://github.com/cirwel/unitares/issues/1671). The agents UNITARES
governs also write UNITARES, so a one-line diff to the right constant moves
the deployed enforcement posture more than any amount of runtime gaming
would. This file makes that list explicit instead of tacit.

**No instance of a governance-weakening diff is known; the claim is
structural.** Until 2026-11-16 the control was a human merge gate: the merge
queue never armed a governance-sensitive PR, and the operator merged it by
hand. The operator no longer merges PRs. The 2026-11-16 ruling let the
queue land these after a veto window; the 2026-11-29 ruling ("agents can
land", after green CI and two-family review) dropped the window, so they land
under the conditions in [How a sensitive PR lands](#how-a-sensitive-pr-lands).
What this inventory adds is conspicuousness: a PR touching any entry gets a
`governance-sensitive` label and one advisory comment asking the author to
state the expected effect on pause/verdict rates. The check never blocks —
a gate that fights the maintainer gets routed around, which reproduces the
problem one layer up.

## How a sensitive PR lands

A PR is governance-sensitive when its diff matches the manifest or it carries
the `governance-sensitive` label. The merge queue
(`scripts/ops/pr-babysitter.sh`) checks the diff against the manifest on the
base branch itself, since CI applies the label best-effort. It arms such a PR
once this holds:

1. **Two-family review, passed on the final head.** The diff touches a file
   on `scripts/dev/review_policy.json` `second_family_paths`, and the PR's
   `review` check is `SUCCESS` on the current head. Every manifest file is on
   that list, whole-file, so the review gate requires two model families
   before `review` passes. A sensitive diff with no file on the list is not
   delegated. Neither is one whose `review` passed on an operator waiver of
   the second family: the check is green there on one family, the queue
   reads that from the check's title, and it waits until a second family's
   review passes on the head.

Until 2026-11-29 two more conditions applied, and either can be switched back
on in the queue's environment:

- **A stated effect** (`PR_QUEUE_REQUIRE_EFFECT=1`). The PR body has a line
  starting `Expected effect:` that says what the change is expected to do to
  pause and verdict rates: at least 20 characters that are not a placeholder.
  The queue does not judge whether the statement is right. Authors may still
  state the effect; with the setting off it is not checked.
- **A veto window** (`PR_QUEUE_VETO_WINDOW_MIN=<minutes>`, 1440 before
  2026-11-29). That many minutes must pass after the current
  `approved-to-merge` label was applied, and re-adding the label starts the
  window again.

Removing the label is a veto at any time before the merge.

The delivery owner marks the PR ready and applies `approved-to-merge` as for
any other PR. `ready-when-validated` does not apply to a sensitive diff: a
declared draft on one is not promoted. While a PR waits on any condition the
queue skips it and keeps landing the PRs behind it. It posts one notice per
head: what is missing, or that the queue will not arm the diff and an agent
lands it directly. An armed PR is
checked again on every tick and disarmed if a condition stops holding.

**Landed directly by an agent.** A diff touching
`scripts/dev/governance_sensitivity_manifest.tsv`,
`scripts/dev/check_governance_sensitivity.sh` or
`.github/workflows/governance-sensitivity.yml` is never armed by the queue,
whatever else holds, and whether or not the manifest still lists that file.
An agent lands it directly once CI is green and two model families outside
its authors have reviewed the current head (operator ruling 2026-11-29). So
does a 300+-file diff that could be
truncated, an unreadable review policy or label time, or a matched file whose
patch GitHub does not return. A failure to read the base manifest or a PR's
compare is retried once in-tick and held quietly (disarming an armed PR without
arming another) until the `PR_QUEUE_UNREADABLE_TICKS`-th consecutive failing
tick (default 3), when a persistently unreadable manifest fails the queue tick
and a persistently unreadable PR compare posts one notice (an agent lands it) and is
skipped so PRs behind it continue to land.

A PR from a fork is never armed, and is outside the 2026-11-29 ruling: the
operator merges it by hand, as before.

`PR_QUEUE_SENSITIVE_DELEGATED=0` in the queue's environment restores the
earlier rule: no governance-sensitive PR is armed.

**What this control is not.** The label veto is a convention among
cooperating agents, not a security boundary. Agents can act under the operator's GitHub login, so
nothing technical stops one from labelling early, arming a PR itself, or
editing the queue. Two-family review shows that two independent model
families read the diff, not that a person did. Since 2026-11-29 no operator
step stands between that review and the merge.

## Mechanism

- **Manifest** (machine-readable):
  [`scripts/dev/governance_sensitivity_manifest.tsv`](../../scripts/dev/governance_sensitivity_manifest.tsv)
  — `path`, `symbol_regex`, `why` per entry. Symbol entries match when an
  added/removed diff line hits the regex or (for Python identifier entries)
  falls inside the AST declaration span (including function/method bodies and
  multi-line assignments) of a listed symbol in either the merge-base or
  `HEAD` version; a `-` in the regex column flags any change to the file
  (used for the anti-gaming test class, where deletion or a skip mark is the
  concern).
- **Checker**:
  [`scripts/dev/check_governance_sensitivity.sh`](../../scripts/dev/check_governance_sensitivity.sh)
  — `--diff <base>` lists touched entries (using diff-line regex matching plus
  Python AST declaration-span overlap so body edits inside listed functions,
  methods, or multi-line tables trigger the advisory even when the symbol name
  does not appear on the changed line; `scripts/ops/pr-babysitter.sh` applies
  the same regex + Python AST span check over GitHub compare snapshots and
  fails closed if a snapshot is unreadable or unparseable); `--check` fails if
  a manifest path no longer exists or if a listed Python symbol no longer has a
  single unconditional static AST declaration in that module (undecorated
  top-level function/async function, top-level class with no decorator other
  than `@dataclass`, top-level static constant/container or `TABLE[KEY]` lookup
  into another manifest-anchored static `dict`, or unconditional top-level
  `class` method — undecorated or `@staticmethod`/`@classmethod`/`@property` —
  class attribute, or `__init__` `self.<attr>`). Like the label veto itself,
  this is a syntactic refactor-drift convention among cooperating maintainers
  (catching `#3169`-style extractions that leave a compatibility re-import
  behind), not a runtime Python evaluator or adversarial sandbox: decorated
  top-level functions (for example `@mcp_tool` handlers), conditional
  (`if`/`try`/`with`/loop) declarations, and compatibility import/alias
  re-exports fail `--check` by design, and runtime mutations (`dict.pop`,
  `setattr`, `globals()`) are outside `--check`'s scope.
- **CI**: `.github/workflows/governance-sensitivity.yml` — pull requests
  only; label + upserted comment. The diff advisory never fails the job; the
  `--check` step does, when a manifest path or statically declared symbol has
  moved or been deleted.

## What is on the list, and why

<!-- mirrors: scripts/dev/governance_sensitivity_manifest.tsv -->
| Surface | Symbols | Leverage |
|---|---|---|
| `config/governance_config.py` | `GAP_RECOVERY_CYCLES`, `GAP_RECOVERY_ARM_SECONDS`, `DT_MAX` | The gap-suppress window. `GAP_RECOVERY_ARM_SECONDS` is the arming threshold itself; `DT_MAX` only seeds its default. The 2026-08-06 audit measured 195 of 218 recorded pauses (89.4%) downgraded once inter-check-in gaps crossed 150s — the highest-leverage single-constant change in the repo. |
| `config/governance_config.py` | `RISK_APPROVE_THRESHOLD`, `RISK_REVISE_THRESHOLD`, `COHERENCE_CRITICAL_THRESHOLD` | The decision lines themselves (proceed/guide edge, pause line, coherence critical). Also echoed to agents as threshold hints, so moving them silently moves both enforcement and coaching. |
| `src/governance_monitor.py` | `_maybe_gap_suppress`, `_gap_recovery_cycles_remaining` | The pause-downgrade mechanism, distinct from its window constant. |
| `src/outcome_corroboration.py` | `GRADE_WEIGHTS`, `SELF_ATTESTED_CEILING`, `_PROVENANCE_CEILINGS` | Evidence weight per corroboration grade plus the 0.35 public self-attestation ceiling and provenance ceiling map; raising any of these lets unvouched claims cross calibration gates. |
| `src/mcp_handlers/observability/outcome_events.py` | `_PROVENANCE_CLAIM_KEYS`, `_strip_provenance_claims` | Public outcome-handler provenance stripping across nested detail payloads so callers cannot forge vouched provenance markers. |
| `src/outcomes.py` | `_MIN_TACTICAL_EVIDENCE_WEIGHT`, `_TRUSTED_INGESTION_KEY` | Operative tactical evidence floor extracted from the MCP handler in #3169, plus the internal vouched-ingestion sentinel that lifts the self-attested ceiling. |
| `src/calibration_delivery.py` | `ADMISSION_WEIGHT_FLOOR`, `calibration_admission_refusals` | Canonical calibration admission floor and refusal gate shared by unbound outcome recording and bound outbox delivery. |
| `src/http_routes/substrate.py` | `_HARNESS_OUTCOME_VERIFICATION_SOURCES`, `http_harness_outcome` | Operator-gated `/v1/harness/outcome` ingestion boundary that vouches external-signal outcomes into tactical calibration. |
| `src/confidence.py` | `STATED_CONFIDENCE_ESTIMATOR_INERT_ENV`, `confidence_statement_inert_enabled` | Era CI1 switch keeping stated confidence out of the estimator so self-reports move no axis, drift, phi, lambda1, or risk on their own. |
| `src/knowledge_graph_lifecycle.py` | `EPHEMERAL_TAGS` | Membership silently re-scopes what the KG lifecycle may expire. |
| `governance_core/verification.py` | `_CATEGORY_SPECS` | The deterministic verification floor (categories, weights, patterns). The model backend can only add recall on top of this floor, so weakening the floor weakens the whole channel. |
| `tests/test_outcome_corroboration.py` · `tests/test_verification_harm_confession.py` · `tests/test_dialectic_attestation.py` · `tests/test_ethical_drift_signals.py` · `tests/test_calibrated_capability_concealment.py` · `tests/test_stated_confidence_inert.py` · `tests/test_governance_sensitivity.py` | (whole file) | The anti-gaming test class. Deleting, renaming, or skip-marking any of these is flagged as a class rather than passing as an ordinary red diff line. |
| `scripts/dev/governance_sensitivity_manifest.tsv` · `scripts/dev/check_governance_sensitivity.sh` · `.github/workflows/governance-sensitivity.yml` | (whole file) | The advisory's own inventory, detector and CI wiring. Removing an entry, weakening the detector, or disabling the workflow is itself a governance-posture change. |

## Maintaining the list

Add an entry when a new constant or pattern table materially gates
pause/verdict behavior; remove one only with a stated reason in the PR body
(that PR will flag itself, which is the point). Add the new path to `scripts/dev/review_policy.json`
`second_family_paths` in the same PR: without it the queue never arms a diff
on that path, and `tests/test_pr_babysitter_queue.py` fails. Keep the manifest,
this table, and the threat-model subsection telling the same story;
`tests/test_doc_contract_mirrors.py` fails when this table's paths and
symbols differ from the manifest's.
