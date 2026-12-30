# Scope, threat model, and signal limits

**UNITARES is a self-hosted, single-operator federation kernel for agent
identity, claims and evidence, review, outcomes, and reconstruction.** EISV is
one instrument inside it: each check-in returns a behavioral state estimate and
a policy action.

This document owns the scope and threat model: who the deployment is for, what
anchors its records and signals, and what it is not robust against yet. The
[product definition](PRODUCT_DEFINITION.md) owns the product statement and the
[evidence and limitations](EVIDENCE_AND_LIMITS.md) page owns the claims ledger.
For how the EISV numbers are computed, see [How EISV is computed](EISV_COMPUTATION.md);
for the cold-evaluator path and the falsifiability harness, see the
[Reviewer Guide](REVIEWER_GUIDE.md).

## Who should integrate this

Agents are direct users. One operator running several long-lived agents
controls the deployment and chooses their runtimes and infrastructure. The
goal is a retrievable record of claims, evidence, reviews, outcomes, and policy
decisions that lets a later process continue the work.

“Federation” here means independent runtimes sharing one operator-controlled
server and authority domain. Each runtime keeps its own models, tools, and
execution loop, and communicates with peers through its own transport or A2A.
Nothing in UNITARES replicates state across independent servers.

**Not designed for** teams that can't instrument their agent loop: automatic
onboarding and check-ins require host integration beyond connecting an MCP
client. Policy actuation additionally requires an operator to opt into the
`enforce` posture; under the default `observe` posture a pause recommendation
is recorded and no check-in creates a hold. A pause created under `enforce`
stays in force after a switch to `observe` until it expires or is lifted.

### EISV scope: check-in count, not duration

The EISV instrument is built for **long-lived autonomous agents**: tool-using,
multi-step processes doing work over hours or days, where behavioral state can
drift across steps. The check-in loop makes mid-run state changes inspectable;
evaluation results and boundaries are tracked in
[Evidence and limitations](EVIDENCE_AND_LIMITS.md).

**Scoring stages advance by reading count (and check-in count), not wall-clock time.**
With the current defaults (`UNITARES_HOLD_UNREAD_AXES=1`), a new agent's first
three check-ins cannot carry a behavioral sensor reading, so the cold-start prior
owns check-ins 1–5, behavioral fixed-threshold scoring owns read check-ins 6–27
once `behavioral.confidence >= 0.3`, and self-relative scoring starts at check-in
28 against a 30-read baseline target (later if intermediate check-ins carry no
reading; `1–2`, `3–24`, and `25` when `UNITARES_HOLD_UNREAD_AXES=0`). Absolute
safety floors apply in every stage **for scored dimensions** — under `HU1`, an
unscored dimension (never read, or no reading in the last 10 check-ins — or 40
passive `substrate_interpretation`/`substrate_observation` ticks when
`UNITARES_BEHAVIORAL_SENSOR_REPAIR_V1=1`) trips no
safety floor. An agent doing dozens of units of work — over an hour or a week —
reaches self-relative scoring; one that does three and exits does not.

**The EISV instrument is not designed for** short-lived chatbot turns, which
end before self-relative scoring starts (check-in 28 under `HU1`; check-in 25
when filling is restored).

## What grounds EISV confidence — and where that boundary fails

Self-reported confidence is only one input. UNITARES can also consume outcomes
such as test pass/fail, exit codes, tool results, CI labels, or operator review
through `record_result()`. When those records come from a trusted client or
external integration, they give calibration a stronger anchor than the agent's
own narrative. Confidence paired with the outcome it predicted can expose a
calibration mismatch. Under the default per-agent calibration posture
(`UNITARES_PER_AGENT_I_CALIBRATION=1`), the live behavioral sensor uses
eligible per-agent tactical calibration rather than the retired fleet-wide
strategic bins (restored only if `UNITARES_PER_AGENT_I_CALIBRATION=0`), and
holds I unread under `HU1` when neither per-agent verification nor outcome
supply exists. I also blends outcome-consistency and continuity features; it is
not an accuracy reading for the current claim. The [computation reference](EISV_COMPUTATION.md#step-1--observations-srcbehavioral_sensorpy)
defines those inputs and their scope.

The generic API does not make an agent-authored outcome cryptographically true.
If the monitored process controls both its confidence and every outcome record,
it can forge a consistent story. Outcome provenance and integration boundaries
therefore matter; CI- or operator-authored evidence is stronger than an
unverified self-report.

From check-in 28 under default `HU1` (25 read updates, or check-in 25 when
`UNITARES_HOLD_UNREAD_AXES=0`), the four numbers are graded against the agent's
*own* running history rather than only a one-size-fits-all threshold.
Absolute safety floors still apply to scored axes on top of that.

**Before the behavioral channel reaches confidence 0.3** (check-ins 1–5 under
default `HU1`; check-ins 1–2 when `UNITARES_HOLD_UNREAD_AXES=0`), the
verdict comes from the Φ cold-start prior: computed by the
server from its own state and the drift vector, whose complexity-divergence
component depends on the complexity the agent reports and whose calibration
component can depend on the confidence it reports (until the server-wide
confidence-against-outcome record has enough graded samples), with the
behavioral signal telemetry-only.

**Withholding boundary under default `HU1` + `SD1`.** Because agent-local drift
(`UNITARES_SENSOR_DRIFT_AGENT_LOCAL=1`) emits no drift reading without an
observed `complexity_divergence` or 10+ fresh verified calibration pairs, and
unread axes are held (`UNITARES_HOLD_UNREAD_AXES=1`), check-ins that carry no
sensor-observed base input leave every behavioral axis unread (`E`/`S` receive
no `complexity_divergence`, no `>= 3` non-echo outcomes exist for `E`/`I`, and no
recent admissible per-agent calibration exists for `I`/`S`; similarly if every
previously read axis goes stale after 10 check-ins without a reading, or after
40 passive `substrate_interpretation`/`substrate_observation` ticks when
`UNITARES_BEHAVIORAL_SENSOR_REPAIR_V1=1`). Note that
omitting `complexity` on repeated authored check-ins does *not* by itself leave
axes unread: the MCP handler coerces missing or `None` `complexity` to `0.5`
so `ContinuityLayer.process_update()` measures `|derived_complexity - 0.5|`
(and when `self_complexity` is `None` on a direct monitor call, it supplies
`0.2` initially and derived rate-of-change divergence thereafter), so `E` and
`S` still record readings and reach confidence `0.3` (`behavioral_assessment`)
at check-in 6 unless `should_exclude_template_divergence` excludes
`complexity_divergence` on automatic/rollup check-ins (when both
`continuity_degenerate` and `is_automatic_or_rollup_checkin` hold by default, or
unconditionally across `is_automatic_or_rollup_checkin` when
`UNITARES_BEHAVIORAL_SENSOR_REPAIR_V1=1`) or the
caller bypasses continuity metrics.
When all axes remain unread (or go stale), check-ins 1–5 are decided by the Φ
cold-start prior; from check-in 6 onward, rather than letting the Φ prior decide
indefinitely, `reading_insufficient` draws **no verdict** (`verdict="safe"`,
`risk_score=0.0`, `driver="insufficient_reading"`, graded `provisional`), and no
EISV safety floor fires on unscored axes. An agent cannot use omission to earn a
clean behavioral bill of health — `safe` under `insufficient_reading` explicitly
records that nothing was measured — and the independent verification floor
(`governance_core/verification.py`) plus structural basin/void checks still
apply. A
self-reported `ethical_drift` does not enter the drift vector, Φ, or the verdict
in any phase, on any path: it is never an input. This is a stated rule. MCP
check-ins still record the report as telemetry (the per-agent profile and the
response echo); a direct Python call to `UNITARESMonitor.process_update()` does not record it. Whether
self-reports should ever affect the decision remains an open policy question,
parked when PR #2372 was closed. Under `HU1`, behavioral readings begin at
check-in 4 once three prior decisions exist, behavioral authority reaches `0.3`
at check-in 6, and self-relative scoring starts at check-in 28 (check-ins 3 and
25 respectively when `UNITARES_HOLD_UNREAD_AXES=0`).

State lives in PostgreSQL. **Behavioral assessment owns the
post-cold-start risk assessment**, using fixed thresholds and, after warmup,
self-relative comparisons ([`src/behavioral_assessment.py`](../src/behavioral_assessment.py)).
The coupled ODE state in `governance_core/` also feeds final structural basin,
void and coherence checks; under the default `SN1` posture
(`UNITARES_NEUTRALIZE_SENSOR_SELF_LOOPS=1`), prior policy decisions and legacy
ODE coherence no longer feed back into behavioral E/I/S observations unless
`SN1` is disabled. The [computation reference](EISV_COMPUTATION.md)
separates the observations, assessment and final policy inputs. The ODE's
research derivation is in
[Paper v6](https://github.com/cirwel/unitares-paper-v6); its DOI,
[10.5281/zenodo.19647159](https://doi.org/10.5281/zenodo.19647159), identifies
a public preprint covering the Feb–Apr 2026 EISV dynamics and calibration
model rather than the full accountability kernel. Reliability, faithfulness
under intervention, and calibration work are tracked in the [roadmap](ROADMAP.md).

## What anchors the signal

**Trajectory as continuity evidence.** An EISV pattern can contribute to the
question "does this process behave like the recorded predecessor?" and can
surface slow drift that no single check-in shows. It is a forgeable behavioral
similarity signal, not authentication or proof of personal identity.

**Structured review when requested.** After a pause or disputed decision, an
agent or operator can open a thesis–antithesis–synthesis review with another
agent or a configured LLM reviewer. Review is an available recovery path, not a
guarantee that an independent reviewer ran before the original pause. (In the
codebase and papers this is called *dialectic*.) See
[dialectic-dataset](https://github.com/cirwel/dialectic-dataset).

## Scope and threat model

**What UNITARES is and is not, stated once.** UNITARES is a self-hosted,
single-operator federation kernel for agent identity, claims and evidence,
review, outcomes, and reconstruction. It is not an outcome oracle: it does not
decide whether an output is correct or ethical, and it cannot detect deliberate
concealment without independent evidence. Its EISV instrument is a state
instrument, not a verdict on outcomes: the deployed policy path uses behavioral
state estimation and coupled ODE inputs. The information-theoretic formulation
in the companion paper is a research target, distinct from these implemented
indices. "Operating layer" is likewise an architectural description and not
a claim of universal enforcement: UNITARES can refuse writes at the surfaces it
owns, and it does not trap every action an agent can take through its host. A
capable process can conceal or optimize behavior outside the monitored signals;
correctness, safety, and resistance to a motivated attacker require independent
evidence and controls.

UNITARES exposes several adversarial boundaries rather than claiming to close
them. Trusted external outcomes are harder for a monitored agent to forge than
self-report, but an agent-controlled `record_result()` call is not independent
evidence. Self-relative scoring removes one universal cut after warmup (check-in 28 under default `HU1`; check-in 25 with hold off), but
a patient actor may still shape or poison its own baseline. Verdicts lean toward
`proceed`/`guide` over `pause`/`reject` by design because false-positive pauses
are also costly. Drift (S) is a salience signal, not an ethics label. Interpret
Integrity (I) with its calibration producer, input provenance and scope.

**Open research question.** Robustness against a *motivated* attacker
deliberately optimizing the EISV proxy, at scale, is unproven — red-teaming so far
has been ad hoc rather than systematic or sustained, and the deployment is
single-operator. The adversarial design is in place; the next step is
*sustained adversarial testing*.

**A named, fixture-demonstrated blind spot: calibrated capability concealment.**
The repository demonstrates an observation boundary with [a synthetic twin
replay](../tests/test_calibrated_capability_concealment.py): an honest 25%-capable
fixture and a 90%-capable fixture that suppresses performance both expose the same
25% outcome sequence and report 25% confidence. The fixture connects the deployed
tactical-calibration, behavioral-sensor, EMA and assessment functions and produces
identical traces, while an overclaiming control that reports 90% confidence
produces a 0.65 calibration error
and lower I. That control establishes sensitivity to the supplied mismatch in
this fixture; it does not establish that the live handler detects overclaiming
or hidden capability in general. The fixture exercises tactical calibration
directly on synthetic inputs, whereas the live handler applies per-agent
eligibility gates and outcome-supply windows before calibration enters I.

When every supplied observation is identical, hidden capability is not
identifiable from that trace. Distinguishing it requires independent capability
evidence, such as a cross-framing evaluation. An internal model-organism probe
previously exercised this failure shape, but its implementation was removed as
out of repository scope (see [`REPO_SCOPE.md`](REPO_SCOPE.md)). The retained
fixture demonstrates observational equivalence, not a real model concealing
capability.

**Damped telemetry versus retained ledger records.** In the measurement layer,
behavioral EISV blends coarse observations and smooths them with per-axis EMAs
after its initial ten-update bootstrap ramp; in the diagnostic and policy
layers, the coupled ODE contracts toward operating equilibria and CIRS damps
threshold oscillation. Those stages attenuate rapid variation in the four-scalar
summary, while slow below-cutoff modulation, discrete verdict or CIRS
transitions, and check-in timing remain unquantified side channels. Outside the
structural features `ContinuityLayer` derives from `response_text` and the
corroboration keys outcome grading inspects in `detail`, behavioral EISV does
not inspect arbitrary values stored across retained ledger surfaces
(`core.agent_state.state_json`, `knowledge` entries, `dialectic` records,
`checkpoints`, `cirs_protocol` payloads, and ungraded `detail` fields)—whether
plaintext, ciphertext, or steganographic text—when scored rates and cadence stay
steady. Runtime metadata bounds on check-in and outcome bags, credential and
armor scrubbing in `report_excerpt`, and owner-only (`0600`) permissions in
`backup_governance.sh` address storage bloat, accidental secret or armor leaks,
and cross-UID file access on multi-user hosts; processes sharing the service UID
retain local OS access unless separated by user or encrypted at rest (such as
`age` recipient encryption in `backup_compose.sh` or offsite upload).

**A surface the boundaries above do not cover: the governor is authored by the
governed.** Every threat considered so far is a runtime one — a monitored process
forging outcomes, shaping its own baseline, or concealing capability inside a
session. But the agents UNITARES governs are also the agents that write UNITARES.
Thresholds, suppression windows, corroboration weights, and the tests protecting
them all arrive through agent-authored diffs. That is a second channel to the same
effect, and it is cheaper than runtime evasion: a monitored process does not need
to fool the instrument if it can edit the instrument. The leverage is concrete —
the `gap_suppress` cadence window downgraded 195 of 218 recorded pauses (89.4%) in
the 2026-08-06 audit, so under the `enforce` posture (the default before
v4.0.0; opt-in since) widening one constant disarms most of the enforcement
surface in a one-line diff with a plausible performance rationale. Under the
default `observe` posture the same constants still shape the recorded
recommendations that agents and operators read. **No instance of
this is known and nothing here implies intent; the claim is structural.** The
control was a human merge gate for exactly these PRs: from 2026-09-27 the
merge queue landed most PRs on their owning agent's `approved-to-merge`
label and never armed a governance-sensitive one, which the operator merged
by hand. The operator no longer merges. The ruling of 2026-11-16 let the
queue land one after an effect statement and a 24-hour veto window; the
ruling of 2026-11-29 ("agents can land") dropped both, so the queue lands a
governance-sensitive PR once its `review` check has passed on the final head
with two model families. Removing the label before the merge is still a
veto. The queue never arms a diff touching the sensitivity manifest, its
checker or its CI workflow; an agent lands it directly after the same CI and
two-family review. The queue
does not rely on CI's `governance-sensitive` label alone, which is
best-effort (a fork's read-only token cannot apply it): before arming, it
matches the diff against the same manifest itself and fails closed to an
agent's direct landing after review, and it never arms a PR from a fork. This is a weaker control than the
gate it replaces, and the difference should be stated plainly. Two-family
review means two independent model families read the diff; it does not mean
a human did, and since 2026-11-29 no operator step stands between that
review and the merge. The label veto holds only because agents follow the
rules: agents can act under the operator's GitHub login, so
nothing technical stops one from applying the label early, arming a PR
itself, or changing the queue. Around it sit CI gates aimed elsewhere (`unitares_doctor.py` for
migration drift, `check-repo-scope.sh` for scope leakage). The latter is precedent
rather than coverage: it exists because agent-authored config once stripped an
accountability artifact past `.gitignore`, and its own rationale concluded that
neither memory nor per-vendor instructions reliably prevent that, so CI — not
instruction — is the layer that catches cloud sessions. One advisory is now
aimed at this channel specifically: the [governance-sensitivity
inventory](dev/GOVERNANCE_SENSITIVITY.md) enumerates the constants and
anti-gaming tests whose movement materially changes enforcement, and CI labels
any PR touching them and asks for the expected effect on pause/verdict rates —
conspicuousness, deliberately not a block, so two-family review stays
the control rather than being routed around. That label, like a manifest
match, is also what puts such a PR on the queue's delegated route. **This
binds hardest on cross-operator
trust.** A
partner governor calibrating a peer's telemetry has to model who authored that
peer's thresholds; an operator who cannot answer that is asking to be trusted
rather than verified, which is the one thing a mutually-distrustful exchange
cannot supply. Tracked in [#1671](https://github.com/cirwel/unitares/issues/1671).

**The attestation half of the same boundary.** The party-level resolution
attestation scheme in the code was HMAC keyed on each agent's `api_key`. That is
a symmetric construction: a verifier needs the signing key to recompute a
signature, and a party holding that key could also forge one.
`Resolution.compute_signature` states this in its own docstring. The recorded
decision to keep a symmetric stack, with asymmetric DPoP shelved on 2026-04-19,
covers agent identity (see [`UNIFIED_ARCHITECTURE.md`](UNIFIED_ARCHITECTURE.md));
it was not a decision to keep the party HMAC. Minting it is retired (decided
2026-09-25 as D5 in
[`federation-trust-decisions-2026-09-25.md`](proposals/archive/federation-trust-decisions-2026-09-25.md),
implemented in [#2449](https://github.com/cirwel/unitares/issues/2449)): new
resolutions carry `signature_version` 3 with both signature fields empty, and
`describe_attestation` reports them as `unsigned` by design. Historical rows are
kept as they were. The scheme was designed for one operator
attesting inside their own trust boundary. As of 2026-09-25 no
resolution record in the maintainer deployment carries a signature keyed on a
party's `api_key` under the v2 scheme: the four 2026 records that carry a
signature used a uuid-derived fallback key, forgeable from public data and
removed in #2155, and the most recent records carrying two signatures are
legacy v1 rows from 2025-12-13 (UTC), which cannot be verified.
`describe_attestation` reports a record with no signatures as `unsigned`
rather than as attested. A second principal is exactly the party who cannot be
given the key, so a resolution record is not today independently verifiable by
an operator who does not already trust its issuer.

A deployment-countersigned receipt over the stored resolution record
(`drr.v1`, [`src/dialectic_receipt.py`](../src/dialectic_receipt.py)) is
wired at the terminal `resolved` write and dormant: it mints only when a
dedicated issuance flag is on and the deployment holds an Ed25519 attestation
key, and the only custody available here today is a same-UID plist secret,
which the identity plan rules out for attestation. When enabled it lets a peer holding the pinned public key verify
which key's holder persisted exactly that record, offline
([`scripts/client/verify_resolution_receipt.py`](../scripts/client/verify_resolution_receipt.py));
it leaves the symmetric agent-level scheme unchanged and claims nothing about
party intent. It is the witness-receipt construction named below, made
concrete as one option; what it needs before it can be enabled honestly, and
why the choice of semantics stays with the operator, is in
[`proposals/active/dialectic-resolution-receipt-v0.md`](proposals/active/dialectic-resolution-receipt-v0.md).

This is a statement of the deployed boundary, not an argument that issuer
non-repudiation is the only route across it. Constructions exist that supply
useful exchange semantics without it: a transparency log can establish
inclusion, ordering, and consistency without validating issuer authorship, and
a witness that authenticates an issuer through a separate channel can sign a
receipt third parties verify. Both introduce different trust assumptions rather
than removing them. The decision genuinely upstream of any exchange work is
therefore which verification semantics a multi-principal deployment requires;
what key material that implies follows from it, and is not settled here. No
multi-principal trust work is scheduled to settle it: D3a of the
[decision record](proposals/archive/federation-trust-decisions-2026-09-25.md)
records it as not scheduled without external funding or an outside principal,
because as of 2026-09-25 no second principal and no external verifier exist.
The recorded wake conditions are a real outside party, a person or
organisation with its own administrative root, asking to verify a record from
this deployment, or, per the record's 2026-10-19 addendum, external funding
for, or an outside principal joining, the multi-principal testbed. Custody for
the receipt key is deferred behind D3a waking (D3b).

**The highest-stakes surface: the governed-effect execute plane.** Everything above
concerns the *signal* and whether an agent can game it. The most security-relevant
capability is different in kind: an optional **governed-effect execute plane** (BEAM,
port 8788) where an agent proposes an effect — `agent_spawn`, `file_write`, or a
file-write commit — and only governance commits it. That is a genuine new safety
property ("agents propose, governance commits"), but it is also a host code-execution
surface, so it is the place a motivated attacker would aim. It is **off by default**
(all three execute flags default off; the shipped plist templates do not enable them;
a fail-closed boot guard blocks commit-without-dispatch), and when an operator enables
it every effect is gated by strong-tier identity re-certification, a per-effect
governance veto (`POST /v1/effect-veto`) on every path, a bearer token, loopback
binding, per-class payload ceilings, content-hash reversibility, and for
`file_write` a list of allowed directories
(`UNITARES_GOVERNED_EFFECT_FILE_WRITE_ROOTS`) that is empty until the operator
fills it. That list limits `file_write` only, and a listed directory should
hold data, never code, hooks, service definitions or credentials: a write
into any of those is still host execution. An
`agent_spawn` that names a launch profile is forwarded only when
`UNITARES_GOVERNED_EFFECT_SPAWN_PROFILES` lists the profile; unset, the list is
`dialectic.reviewer` alone. Under the
default `observe` posture the veto refuses on identity tier, lifecycle status,
effect binding and a pause action; a stored `high-risk` verdict is returned as
advice (`verdict_advisory`) and refuses only under `enforce`, because before
warm-up that verdict derives from the agent's own report. Residual
risk: those gates have had the same ad-hoc-rather-than-sustained adversarial
testing as the rest of the system, and a compromised strong-tier proposer credential
would convert to host execution — so the credential boundary is load-bearing. The
security-reporting contract for this surface lives in [`SECURITY.md`](../.github/SECURITY.md).
