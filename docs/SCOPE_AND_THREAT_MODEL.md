# Scope, threat model, and signal limits

**UNITARES is a self-hosted, single-operator federation kernel for agent
identity, claims and evidence, review, outcomes, and reconstruction.** EISV is
one instrument inside it: each check-in returns a behavioral state estimate and
a policy action.

This page owns the scope, signal-grounding boundaries, and threat model. For the
product statement see [`PRODUCT_DEFINITION.md`](PRODUCT_DEFINITION.md); for the
claim ledger see [`EVIDENCE_AND_LIMITS.md`](EVIDENCE_AND_LIMITS.md); for EISV
formulas see [`EISV_COMPUTATION.md`](EISV_COMPUTATION.md#role-runtime-and-evidence);
for the falsifiability harness see [`REVIEWER_GUIDE.md`](REVIEWER_GUIDE.md).

## Who should integrate this

One operator running multiple long-lived agents controls the deployment and
chooses their runtimes and infrastructure. "Federation" means independent
runtimes sharing one operator-controlled server and authority domain while
keeping their own models, tools, and execution loops; UNITARES does not
replicate state across independent servers.

- **Not designed for** teams that cannot instrument their agent loop (automatic
  onboarding and check-ins require host integration beyond an MCP client) or
  short-lived chatbot turns that exit before self-relative scoring starts.
- **Actuation posture:** `UNITARES_POLICY_ACTUATION=observe` is the default
  (raw pause recommendations are recorded while effective actions remain
  `proceed`/`guide` and create no write hold). Opt-in `enforce` creates durable
  holds; an existing hold stays in force after switching to `observe` until it
  expires or is lifted.

### EISV scope: check-in count, not duration

EISV is built for multi-step autonomous processes where state can drift across
dozens of steps. Stages advance by reading/check-in count, not wall-clock time:
under default `HU1` (`UNITARES_HOLD_UNREAD_AXES=1`), check-ins 1–5 use the Φ
cold-start prior (the first three check-ins cannot emit a sensor reading),
read check-ins 6–27 use fixed behavioral thresholds once
`behavioral.confidence >= 0.3`, and check-in 28 starts self-relative scoring
against a 30-read baseline target (`1–2`, `3–24`, and `25` when
`UNITARES_HOLD_UNREAD_AXES=0`). Absolute safety floors apply only to scored
dimensions (never-read dimensions, or dimensions unread for 10 check-ins — or
40 passive `substrate_interpretation`/`substrate_observation` ticks under
`UNITARES_BEHAVIORAL_SENSOR_REPAIR_V1=1` — trip no floor).

## What grounds EISV confidence — and where that boundary fails

Self-reported confidence is only one input; `record_result()` also ingests test
pass/fail, exit codes, tool results, CI labels, or operator review. Under
default `UNITARES_PER_AGENT_I_CALIBRATION=1`, Integrity (`I`) uses eligible
per-agent tactical calibration (not retired fleet-wide strategic bins, restored
only if `UNITARES_PER_AGENT_I_CALIBRATION=0`) blended with outcome consistency
and continuity, holding `I` unread under `HU1` when neither gate is met (see
[`EISV_COMPUTATION.md`](EISV_COMPUTATION.md#step-1--observations-srcbehavioral_sensorpy)).

- **Provenance boundary:** `record_result()` does not make an agent-authored
  outcome cryptographically true. If the monitored process controls both its
  confidence and every outcome record, it can forge a consistent story; CI- or
  operator-authored outcomes are stronger than unverified self-report.
- **Cold-start & withholding boundary (`HU1` + `SD1`):** Before behavioral
  confidence reaches `0.3` (check-ins 1–5 under `HU1`), verdicts come from the
  Φ cold-start prior. Under agent-local drift
  (`UNITARES_SENSOR_DRIFT_AGENT_LOCAL=1`) + `HU1`, if every behavioral axis
  remains unread or goes stale after check-in 5, `reading_insufficient` draws
  **no verdict** (`verdict="safe"`, `risk_score=0.0`,
  `driver="insufficient_reading"`, graded `provisional`) rather than letting Φ
  decide indefinitely — explicitly recording that nothing was measured while
  keeping structural basin/void checks and the verification floor active.
  (Note: omitting `complexity` on repeated MCP check-ins coerces `complexity`
  to `0.5`, so `E`/`S` still record `complexity_divergence` unless template
  exclusion or continuity bypass applies.)
- **Self-reported `ethical_drift` exclusion:** A self-reported `ethical_drift`
  does not enter the drift vector, Φ, or the verdict in any phase, on any path:
  it is never an input. MCP check-ins still record the report as telemetry (the
  per-agent profile and response echo); a direct Python call to
  `UNITARESMonitor.process_update()` does not record it.
- **State & ODE role:** State lives in PostgreSQL. Behavioral assessment
  ([`src/behavioral_assessment.py`](../src/behavioral_assessment.py)) owns
  post-cold-start risk, while the coupled ODE in `governance_core/` supplies
  structural basin, void, and coherence checks; under default `SN1`
  (`UNITARES_NEUTRALIZE_SENSOR_SELF_LOOPS=1`), prior policy decisions and legacy
  ODE coherence do not feed back into behavioral E/I/S. The research ODE
  derivation is in [Paper v6](https://github.com/cirwel/unitares-paper-v6)
  (DOI [10.5281/zenodo.19647159](https://doi.org/10.5281/zenodo.19647159),
  covering the Feb–Apr 2026 dynamics/calibration model rather than the full
  accountability kernel); ongoing work is tracked in [`ROADMAP.md`](ROADMAP.md).

## What anchors the signal

- **Trajectory as continuity evidence:** An EISV pattern can surface slow drift
  across check-ins and provide continuity context, but it is a forgeable
  behavioral similarity signal — not authentication or proof of identity.
- **Structured review (dialectic):** After a pause or disputed decision, an
  agent or operator can open a thesis–antithesis–synthesis review with another
  agent or configured reviewer. Review is a recovery/challenge path, not a
  guarantee that independent review ran before a pause (see
  [dialectic-dataset](https://github.com/cirwel/dialectic-dataset)).

## Scope and threat model

**What UNITARES is and is not.** UNITARES is an accountability record and
behavioral state instrument, not an outcome oracle: it cannot judge output
correctness or ethics, cannot detect deliberate concealment without independent
evidence, and enforces write boundaries only at surfaces it owns (not arbitrary
host actions). Robustness against a *motivated* attacker optimizing the proxy at
scale is an **open research question** — red-teaming so far has been ad hoc
rather than systematic, and deployments are single-operator.

### Six explicit threat boundaries

1. **Outcome forgery & baseline shaping:** Self-submitted `record_result()`
   calls are not independent evidence; self-relative scoring (check-in 28 under
   `HU1`) removes a single universal threshold, but a patient actor can still
   shape its own baseline. Verdicts lean toward `proceed`/`guide` to limit
   false-positive pauses; interpret `S` as salience (not an ethics label) and
   `I` with its producer provenance.
2. **Calibrated capability concealment (fixture-demonstrated blind spot):**
   [`tests/test_calibrated_capability_concealment.py`](../tests/test_calibrated_capability_concealment.py)
   shows an honest 25%-capable fixture and a sandbagging 90%-capable fixture
   producing identical tactical-calibration and EISV traces when both expose
   25% outcomes and 25% confidence (while an overclaiming 90%-confidence control
   shows 0.65 error and lower `I`). When every supplied observation matches,
   hidden capability is unidentifiable without independent cross-framing
   evidence (internal model-organism probes are out of scope per
   [`REPO_SCOPE.md`](REPO_SCOPE.md)).
3. **Damped telemetry vs. retained ledger records:** EMA smoothing, ODE
   contraction, and CIRS damping attenuate fast variation in the four-scalar
   summary, leaving slow modulation, discrete transitions, and timing as
   unquantified side channels. Beyond `ContinuityLayer` structural text features
   and outcome-corroboration keys, EISV does not inspect arbitrary plaintext,
   ciphertext, or steganographic content stored in ledger records (`agent_state`,
   `knowledge`, `dialectic`, `checkpoints`, `cirs_protocol`, ungraded `detail`).
   Metadata bounds, `report_excerpt` credential scrubbing, and `0600` backups
   mitigate bloat and accidental leaks; processes sharing the service UID retain
   local OS access unless isolated by user or encrypted at rest.
4. **The governor is authored by the governed:** Agents governed by UNITARES
   also author diffs to its thresholds, suppression windows, corroboration
   weights, and tests (e.g., the 2026-08-06 audit found `gap_suppress`
   downgraded 195 of 218 recorded pauses). No malicious instance is known; the
   exposure is structural. Since the 2026-11-29 operator ruling, the merge queue
   lands PRs touching [`dev/GOVERNANCE_SENSITIVITY.md`](dev/GOVERNANCE_SENSITIVITY.md)
   surfaces after green CI and **two independent non-author model families**
   (matching the manifest directly rather than trusting best-effort fork labels,
   never arming fork PRs or manifest/workflow self-edits, and leaving label
   removal as an operator veto). Two-family review is still automated review,
   not a mandatory human gate, and binds hardest on cross-operator trust
   ([#1671](https://github.com/cirwel/unitares/issues/1671)).
5. **Resolution attestation & multi-principal trust:** Symmetric party-HMAC
   resolution signing was retired on 2026-09-25 (D5 in
   [`federation-trust-decisions-2026-09-25.md`](proposals/archive/federation-trust-decisions-2026-09-25.md),
   [#2449](https://github.com/cirwel/unitares/issues/2449)): new resolutions are
   `signature_version` 3 and reported `unsigned` by design (preserving historical
   rows). A dormant deployment-countersigned Ed25519 receipt (`drr.v1`,
   [`src/dialectic_receipt.py`](../src/dialectic_receipt.py), offline verifier
   [`scripts/client/verify_resolution_receipt.py`](../scripts/client/verify_resolution_receipt.py),
   design [`proposals/active/dialectic-resolution-receipt-v0.md`](proposals/active/dialectic-resolution-receipt-v0.md))
   remains disabled while custody is limited to same-UID plist secrets.
   Multi-principal verification semantics and key custody remain deferred behind
   D3a/D3b wake conditions (an outside principal or funded multi-principal
   testbed asking to verify records).
6. **Governed-effect execute plane (highest-stakes surface):** The optional
   BEAM execute plane (port `8788`, "agents propose, governance commits" for
   `agent_spawn` and `file_write`) is a host code-execution surface and is **off
   by default** (all execute flags default off, shipped plists leave them off,
   and a fail-closed boot guard blocks commit-without-dispatch). When enabled,
   every effect requires strong-tier identity re-certification, a per-effect
   governance veto (`POST /v1/effect-veto`), bearer auth, loopback binding,
   payload ceilings, content-hash reversibility, explicit
   `UNITARES_GOVERNED_EFFECT_FILE_WRITE_ROOTS` (empty by default; must hold
   data only — never code, hooks, plists, or credentials), and
   `UNITARES_GOVERNED_EFFECT_SPAWN_PROFILES` (default `dialectic.reviewer`
   alone). Under default `observe`, the veto refuses on identity tier,
   lifecycle status, effect binding, and an applied pause (`high-risk` stays
   `verdict_advisory` and refuses only under `enforce`). A compromised
   strong-tier proposer credential converts to host execution; report
   vulnerabilities under [`SECURITY.md`](../.github/SECURITY.md).
