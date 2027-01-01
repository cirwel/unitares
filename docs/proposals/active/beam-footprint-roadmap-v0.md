# BEAM Footprint Roadmap

**Created:** May 3, 2026
**Last reviewed:** December 31, 2026 (condensed to the binding decisions and the live design; earlier text linked below).
**Status:** v0.4. Destination **A′ committed (operator, 2026-05-05)**: stateful coordination ports to BEAM in waves; stateless computation (NumPy ODE, embeddings, LLM SDK calls) stays Python and is called from BEAM over Ports or HTTP. Wave 3 was **committed to proceed (operator, 2026-06-25)** with latency retired as a decision gate, then **signed GO-WITH-REDUCED-SCOPE on 2026-08-22** ([`wave-3-go-decision-2026-08-16.md`](../archive/wave-3-go-decision-2026-08-16.md)). That signature ratifies the handler-dispatch RFC's V0.6 scope (identity middleware out, dialectic stuck-session work in) and authorises one gate document, **not an implementation start**; the gate was ratified 2026-09-27 in [`wave-3-reduced-scope-gate-v0.md`](wave-3-reduced-scope-gate-v0.md) §9. Read "committed to proceed" below in that light. **2026-12-24:** the operator authorised stages 0 and 1 of a separate cut, check-in intake, in [`checkin-intake-on-beam-v0.md`](checkin-intake-on-beam-v0.md); its stage 2 is not authorised.

**How to read this.** The V0.4 RESOLUTION governs; the V0.3 RESOLUTION is the original migration commit and inherits the v0.1 cut below. Council passes apply to technical scope (each wave's RFC), not to the migration call, which is an operator decision.

**Earlier text.** The roadmap before this condensation is at [commit `20cf4efe9`](https://github.com/cirwel/unitares/blob/20cf4efe964766e0a10764a960c2e42a14b3daf8/docs/proposals/active/beam-footprint-roadmap-v0.md). It holds the v0.3.1 to v0.3.4 amendments and council folds, the superseded V0.2 and V0.1 destinations, the 2026-05-04 falsifying-measurement amendment, the v0 control-plane cut, the Read A versus Read B cost analysis, the per-wave v0.1 specifications and the source lists. The V0.4 block cites V0.3.1 §B2, §B3, §B4, §C2 and §C3. §B3's rule binds every wave RFC and is kept in §"Rules binding on every wave RFC" below; §B4 was its Wave 1 instance. For Wave 3, §B2, §C2 and §C3 are specified in [`beam-wave-3-handler-dispatch.md`](beam-wave-3-handler-dispatch.md) §2, §5 and §4, and Stop sign #4 is carried in §Stop signs below.

## Wave status

| Wave | Scope | Status |
|---|---|---|
| 0 | Coordination-failure instrumentation (`audit.coordination_events`) and the `coordination_failure.beam_python_boundary.*` namespace | In place |
| 1 | Sentinel on BEAM ([`beam-wave-1-sentinel.md`](../archive/beam-wave-1-sentinel.md)) | Shipped |
| 2 | `force=True` cleanup (PR #354), lease-integration boundary hardening, Wave 0 schema extension | Shipped |
| 3a | Read-only handlers ([`beam-wave-3a-read-only-handlers.md`](../archive/beam-wave-3a-read-only-handlers.md)) | Shipped |
| 3 | Handler dispatch + identity middleware + dialectic resolution ([`beam-wave-3-handler-dispatch.md`](beam-wave-3-handler-dispatch.md)) | Committed; reduced scope ratified; no implementation authorised |
| — | Check-in intake on BEAM ([`checkin-intake-on-beam-v0.md`](checkin-intake-on-beam-v0.md)) | Stages 0 and 1 authorised 2026-12-24 |

Lease-plane resident Phase B is open (PR #476, 2026-05-20). Lease RPC latency and the ODE step are recorded and persisted to `metrics.series` (PRs #480, #481).

## Rules binding on every wave RFC

**State ownership and rollback during transition (V0.3.1 §B3, 2026-05-05).** Every migrating surface has a Python predecessor holding state. For each one, the wave's RFC MUST cover:

- **Single source of truth per state surface** during the transition window (Python-side, BEAM-side, or shadow-mode dual-write with one canonical reader).
- **Cutover semantics** — direct flip / shadow-mode-then-flip / dual-write-then-converge. Default presumption: shadow mode for ≥1 cycle of meaningful traffic before flip.
- **State format compatibility** — if BEAM writes the same on-disk file, the schema MUST be backwards-compatible with the Python reader OR a documented migration shim is provided. Default: BEAM does NOT modify the Python-readable format until Wave-N+1 explicitly changes the canonical reader.
- **Rollback procedure** — named launchctl/systemd command sequence, state-file restoration step, and explicit acknowledgement of which side keeps writing during the rollback window.

**REST surface preservation.** Watcher, Sentinel, Vigil, the SDK and external partners reach governance MCP over REST (for example `post_finding` → `/api/findings`). Any port, and Read B in particular, must preserve that surface byte for byte at the boundary, or every Python agent silently breaks. The work is not free.

**Wave 3 inventory: `dialectic/session.py` (V0.3.1a, 2026-05-07).** `dialectic/handlers.py::list_dialectic_sessions` and `::get_dialectic_session` belong on Wave 3's `@mcp_tool` port list, with `session.py::load_session_as_dict` and `session.py::list_all_sessions` as the functions to port (or replace with BEAM-side reads of the same tables through Postgrex). Their raw asyncpg awaits carry the substrate-tax shape; do not wrap them in `run_in_executor` in the meantime, because that is the workaround-stacking V0.3 committed past.

---

## V0.4 RESOLUTION 2026-06-25 — operator decision: Wave 3 committed; latency gate retired

**Read this first.** Operator call (2026-06-25), recorded — not a council finding, not an
analysis verdict. Two decisions, taken together:

1. **Latency is retired as a Wave 3 decision gate.** The roadmap committed to A′ on a
   *coordination/ownership* argument but kept adjudicating Wave 3 on a *latency* argument.
   Those are different axes, and the latency axis is structurally undecidable: every floor
   the doc ever raised as a trigger resolved Python-side (#350 / #354 / #360 / #361, then
   #533's 104× p50 collapse). A gate that always resolves the same way is a treadmill, not a
   gate — and each new benchmark (v0.3.1, v0.3.1b, the §129 14-day window, the §14 window
   from PR #599, Wave 3 RFC §0(A.2) production telemetry) *reopened* exactly what the v0.3
   commitment closed. That is the source of the doc's self-conflict. The operator's read:
   latency was never the real criterion, so it stops being a gate. These measurements may
   still run as **information**; they no longer **reopen the commit**.

2. **Wave 3 is committed to proceed.** "It's time" — the basis is that the
   coordination/ownership case has matured and the decision is operator-time, not a profiler
   read. This **supersedes the v0.3.4 (α) defer-pending-§14-window**. Wave 3 (handler
   dispatch + identity middleware + dialectic resolution) moves from *deferred* to
   *committed-to-design*.

### What this retires
- The **§14 measurement window** (PR #599), **Wave 3 RFC §0(A.2)** production-telemetry
  measurement, and the **§129 14-day reeval** are struck as *decision* gates. The launchd
  one-shot `com.unitares.wave-1-section-129-reeval` should be disabled (its gate no longer
  decides anything).
- The **§15 escalation rule** ("a sixth bias signature → relitigate the substrate question")
  is retired *for the substrate decision*. The recurring bias signatures were the symptom of
  a mis-specified latency gate forcing PG-as-arbiter framings, not evidence against
  migrating. They remain useful as *design* review signal on the Wave 3 RFC.

### What this explicitly does NOT retire — the honesty guardrail
Retiring the latency *decision* gate is not "stop scrutinizing Wave 3." The **technical
correctness gates stand**, and the Wave 3 RFC still requires its council passes on technical
scope:
- **Lock-invariant inventory** (V0.3.1 §B2) — the three named invariants + any others.
- **Dialectic stateful/stateless split** (§C2).
- **`resident:/` Phase B enforcement boundary** for handler-dispatch cutover (§C3) — resident
  Phase B opened via PR #476, but Wave 3 must still specify its own enforcement-grade
  boundary.
- **State ownership + rollback during transition** (§B3) and the **Wave 1-style rollback
  path** (§B4).
- **Stop sign #4** (V0.3.1 §"Stop sign #4"): if the Ports/HTTP boundary accrues >1 distinct
  workaround pattern, the boundary design is wrong — halt. The substrate-tax argument applies
  recursively to the boundary; this stop sign is a *correctness* gate, not a latency one, and
  it stays live.
- **A′'s stateless-stays-Python principle** holds: numpy ODE / embeddings / LLM SDK stay
  Python, called over Ports/HTTP. Wave 3 ports *coordination*, not compute.

The distinction is the whole point: the **decision** ("do we migrate Wave 3") is closed; the
**design** ("how, correctly, without replicating substrate-tax one level out") is wide open
and adversarially reviewable.

### Bias accountability
The v0.3.x amendments repeatedly flagged a status-quo / anti-migration bias (memory
`feedback_substrate-migration-status-quo-bias.md`). This decision moves **off** that pole —
it commits the migration the bias note worried would be resisted — so it is not in the
resist-direction. The honest opposite risk to name: "stop relitigating" can be misused to
suppress legitimate technical dissent. The scope above is the safeguard — only the *latency
decision gate* is retired; every *correctness* gate stays open to council. If Wave 3's RFC
trips a correctness stop sign, that is not relitigation and is not silenced by this block.

## V0.3 RESOLUTION 2026-05-05 — operator-decision migration commit; A′ binds

**Read this before any other section.**

**Operator decision:** operator, 2026-05-05, this session. Honest reading: not capitulation under measurement, not a panic flip — a strategic call to stop iterating on Python-side floors that resolve cleanly individually but don't move the user-visible per-turn overhead.

**The data context that frames the decision:**

| Floor | PR | Pre-fix | Post-fix | Classification |
|---|---|---|---|---|
| `force=True` on 6 observe sub-handlers | #350 | 17,062ms cold + 15,000ms+ timeout under load | 167–182ms steady-state | sequential awaits — Python-fixable |
| Force-reload audit across 18 more sites | #354 | (same shape latent) | (sites dropped or kept with explicit comment) | same — Python-fixable |
| Cold-start metadata load (~3000 agents) | #360 | 17,062ms first call after restart | expected sub-second; per-agent provisional fetch + sequential cache.set replaced | sequential awaits — Python-fixable |
| KG hybrid_rrf neighbor fan-out (`get_discovery` × 30) | #361 | ~3000ms in-handler floor (60× amplification candidate surface) | gather() within pool — expected ~150–300ms | sequential awaits — Python-fixable |

**What the data DOES say:** every measured floor today resolved as sequential awaits in our own loops, not anyio scheduler interaction. The substrate-tax-as-anyio-coupling hypothesis is at its weakest in the project's history.

**What the data does NOT say (the honest unknown that v0.3 is committing past):** the ODE itself (`process_update_authenticated_async`, the 7s remainder of the locked phase per memory `project_locked-phase-floor-is-the-ode.md`, 2026-05-04) is unprofiled. If that 7s is numpy ODE solve / per-tick monitor mutation, BEAM relocates the same compute. If it's PG-round-trip serialization through the agent lock, BEAM's actor model dissolves it architecturally (per-agent process, no shared lock, supervisor-restart on failure).

**Why migrate anyway, eyes-open:**

1. **Architectural ceiling.** Even with every Python floor closed, `execute_locked_update` serializes per-agent through a shared mutex by design. Under self-traffic the lock IS the bottleneck — not the awaits inside it. BEAM's per-agent process model (one GenServer per `agent_id`, mailbox-serialized, no shared lock) dissolves the ceiling rather than raising it. The Python-side fixes optimize the floor; the user pain is the ceiling.
2. **Three-anyio-mitigation accumulation.** CLAUDE.md documents three substrate-tax workarounds (cached snapshot, run_in_executor, tight wait_for). Today's PRs add a fourth shape (sequential-awaits-in-our-own-loop) that's distinct from anyio coupling but lives in the same complexity budget. The operator's read: if the substrate keeps generating distinct shapes that all need workarounds, that's substrate-shaped evidence even when each individual shape isn't.
3. **Lease plane already proves the boundary.** Phase A (PR #305, 2026-05-03) ships the BEAM↔Python contract pattern — bearer-auth, fail-closed, REST surface. That pattern survives v0.2's destination revert and stays load-bearing under v0.3. We're not designing a boundary; we're scaling a boundary that already works.
4. **Substrate-migration status-quo-bias accountability.** Memory `feedback_substrate-migration-status-quo-bias.md` warns I "reliably resist substrate migrations across sessions." v0.3 is the moment that pole flips with operator authorization, not a moment I'm authoring around the warning. The pole-flip is documented here so future-me reads the rationale before re-litigating from cold.

**v0.3 inherits A′'s technical scope from v0.1 verbatim.** No re-derivation. The cut is stateful-coordinating to BEAM, stateless-computing stays Python. See §"v0.1 cut: stateful-coordinating vs stateless-computing" below for the per-surface test (still load-bearing). The MCP SDK gate framing (§"MCP SDK gate (v0.1)") still applies — the transport layer stays Python until an Elixir SDK closes the gate.

**Sequencing:**

- **Wave 1 — Sentinel-on-BEAM.** Smallest first ship. Already framed as substrate-fit-not-bug-fix in v0.1 §"Wave 1." Reuses lease-plane bearer-auth pattern from #305. Lowest blast radius — Sentinel is read-mostly, no agent-state mutation on the BEAM side. Profile-the-ODE work happens in parallel with Wave 1 implementation; the profile result informs Wave 3 sequencing but does NOT gate Wave 1.
- **Wave 2 (lease-integration boundary hardening + Wave 0 schema extension)** — keep as-is. Force=True audit completed in #354; remaining Wave 2 scope is contract-hardening, which is right work regardless and feeds Wave 3.
- **Wave 3 — handler dispatch + identity middleware + dialectic resolution.** Largest port. Gets its own RFC and council passes (technical scope, not migration-decision). Sequencing depends on Wave 1 evidence + ODE profile result. If the ODE is PG-bound: Wave 3 dissolves the lock structurally, biggest win. If the ODE is numpy compute: Wave 3 still moves coordination off the lock but the per-call cost stays similar; Wave 3 ships anyway because the lock-dissolution is the architectural goal.

**Profile-the-ODE work** is the load-bearing data point for Wave 3 sequencing. Concrete next probe: `cProfile` or line-level timing inside `process_update_authenticated_async` against the running governance MCP. Operator-authorized (process-restart class, low blast radius for instrumentation builds). The profile result lands in a v0.3.1 amendment block, not a destination revert — destination is committed under v0.3.

**What v0.3 ISN'T:**

- A retraction of #350 / #354 / #360 / #361. Those PRs are correct on their merits. The Python-fixable surfaces stay fixed; we're not rolling them back. They become the cleanup pass before the migration starts, not wasted effort.
- A v0.1 redux with weaker conditionality. v0.1's "destination committed pre-experiment" was an honest mistake the council caught. v0.3's "destination committed post-experiment, post-cleanup, on operator call" is a different epistemic posture — measurements happened, fixes shipped, the shape stayed structurally limited, operator made a strategic call. That's not the same pattern.
- A retraction of CLAUDE.md's substrate-tax framing. The four documented patterns still describe real bug classes that need workarounds while we're still on the substrate. The framing stays load-bearing during the migration period and gets phased out per-surface as Wave 3 lands.
- A commitment to a timeline. Migration is wave-sequenced with checkpoints. Each wave gets its own RFC + council on technical scope. Operator can pause / redirect / amend at any wave boundary.

**Stop signs for v0.3 (mirroring v0.1's pattern, retuned):**

1. **Wave 1 ships and Sentinel-on-BEAM produces measurable contention or coordination failure that DOESN'T exist on Sentinel-as-Python today** → architectural premise wrong, RFC for v0.4 (revert or radically rescope).
2. **ODE profile lands and 6+ of the 7s is numpy/embedding compute** → Wave 3's lock-dissolution argument weakens; bring it back to council before committing scope. Wave 1 still ships.
3. **MCP SDK gate stays unmet through Wave 3 timeline** → transport layer migration stalls indefinitely, but coordination-layer Wave 3 can still ship per A′ — the gate was a v0.1-era binary that v0.3 keeps but does not let block coordination work.

**Memory anchors:**

- `feedback_substrate-migration-status-quo-bias.md` — the pole-flip is documented here.
- `project_locked-phase-floor-is-the-ode.md` — load-bearing for the "ODE-profile is the unknown" framing.
- `project_substrate-question-governance-mcp.md` — gets a v0.3-decision update entry.

**Files / artifacts:**

- This file: V0.3 RESOLUTION, with the V0.3.1 council fold and the v0.2 / v0.1 / v0 text at the [earlier text](https://github.com/cirwel/unitares/blob/20cf4efe964766e0a10764a960c2e42a14b3daf8/docs/proposals/active/beam-footprint-roadmap-v0.md) (condensed 2026-12-31).
- v0.3 amendment commits as part of the migration kickoff — NOT bundled with code; doc-first so future-me reads the rationale before any port code.
- Wave 1 RFC follows in `docs/proposals/archive/beam-wave-1-sentinel.md` (created when Wave 1 implementation started; now archived after Wave 1 shipped).

---

## v0.1 cut: stateful-coordinating vs stateless-computing

> **BEAM holds state and coordinates. Python computes.** *(v0.1, 2026-05-04; supersedes v0's "Python thinks. BEAM governs.")*

The v0.1 cut is per-surface, tested by ecosystem maturity rather than by static category. The test for a surface: "Does this code hold state, coordinate concurrent work, supervise tasks, or fight anyio/asyncio coupling?" If yes, it ports to BEAM. "Does this code compute over data with library dependencies that are decades-mature in Python (numerical, ML, LLM SDKs, schema validation)?" If yes, it stays Python and is called from BEAM via Ports / HTTP.

| Stays Python under v0.1 (with reason) | Moves to BEAM under v0.1 (with wave) |
|---|---|
| **MCP transport layer** — Anthropic Python SDK is upstream-first-class; no production-mature Elixir SDK exists today; see §"MCP SDK gate" for the explicit trigger that changes this | **Sentinel** (Wave 1) — fleet supervision; OTP-shaped |
| **`governance_core/`** (3,300 LOC; NumPy in `phase_aware.py` + `stability.py`) — numerical maturity | **`force=True` cleanup across remaining ~24 sites + lease-integration boundary hardening** (Wave 2, shipped) |
| **LLM SDK calls** (Anthropic, OpenAI) — tool-use, streaming, prompt cache ergonomics | **Handler dispatch + identity middleware + dialectic resolution coordination** (Wave 3) — the largest single port; gets its own RFC; explicitly NOT a clean cut at the `load_metadata_async` boundary (see the `force=True` note below) |
| **Pattern analysis / calibration** — scipy/scikit-learn ecosystem | **Vigil** (post-Wave-3) — cron janitorial; substrate uniformity |
| **Pydantic v2 schemas** — declarative validation; Ecto changesets are a port-not-translate | **Chronicler** (post-Wave-3) — daily metrics; substrate uniformity |
| **KG retrieval (`src/knowledge_graph.py`, `hybrid_rrf`)** — see "KG retrieval placement" below; this is where the 60× amplification was measured (2026-05-04) | — |
| **Watcher** — single-shot LLM pattern matcher per code edit; no coordination shape | — |
| **Hermes practice body** — research surface; solo-process; not coordination-shaped | — |
| **Pi anima-broker** — retired 2026-05-01 with measured falsifications; out of scope | — |
| **Discord dispatch** — TypeScript; different cost calculus | — |

The "stays Python under v0.1" column is **conditional**, not permanent. Specifically, the MCP transport layer is gated on external-SDK availability (§"MCP SDK gate"); the rest are gated on ecosystem-maturity comparisons that may shift over multi-year horizons (Nx maturing toward NumPy parity, Elixir LLM client libraries reaching production-grade ergonomics). v0.1's destination is A′; full Read B is conditionally-open if the gates close.

**KG retrieval placement.** KG retrieval stays Python: the query runs inside PostgreSQL whatever the caller's substrate (Apache AGE was retired in #3759), and the Python wrapper is a thin layer that does not coordinate. The handler bodies that call it port with Wave 3, so the measured in-handler amplification is expected to come down to the boundary cost of one call per KG query. That is a falsifiable prediction; Wave 3's exit criteria require "no new substrate-tax pattern at the Python-handler-body boundary".

**`load_metadata_async(force=True)`.** Wave 2 audited the ~24 remaining call sites site by site (PR #354): drop `force=True` where the use is a read-only fleet overview, keep it where the use needs post-write read consistency, or replace it with a single-agent fetch.

## Wave 0 prerequisite: incident-rate instrumentation

**Shipped.** The emitter in `src/coordination_failure_emit.py` writes each coordination failure to both `audit.events` and `audit.coordination_events`. The two paragraphs below describe the gap as it stood on 2026-05-03; the envelope (as amended by later migrations, such as 072 for `service`) and its stability discipline are the live contract.

The original draft cited "asyncpg/anyio incident rate trends up/down" as a falsification trigger. **There is no incident-rate measurement infrastructure in the repo.** Reviewer council finding (confirmed): no metrics-series row, no Chronicler schema, no structured event class for coordination-class failures. The triggers in the original draft were performative.

Wave 0 of this roadmap, before any port: emit structured events on coordination-class failures (asyncpg connect errors, anyio task-group cancellations, executor pool exhaustion, MCP handler timeouts) and persist them in a Chronicler-readable form. Without Wave 0, no later wave's "exit criterion" can be honestly evaluated and no Read B trigger can fire on evidence rather than vibes.

Wave 0 is small: a structured-event emitter in the existing Python services + a Chronicler row schema + a dashboard panel. Days of work, not weeks.

### Event envelope (defined upfront, not evolved)

Schemas are cheaper to design before code than after. Wave 0 commits to a stable JSONB envelope with these required fields, not ad-hoc structured logs:

| Field | Type | Required | Purpose |
|---|---|---|---|
| `event_id` | UUID | yes | replay/dedup key |
| `timestamp` | ISO 8601 UTC | yes | ordering and audit |
| `service` | lowercase identifier `^[a-z][a-z0-9_]{0,62}$` (migration 072 replaced the original six-name enum; which services exist is deployment configuration) | yes | originator |
| `event_type` | dotted enum (`coordination_failure.asyncpg_connect_error`, `coordination_failure.anyio_cancellation`, `coordination_failure.executor_pool_exhaustion`, `coordination_failure.mcp_handler_timeout`, …) | yes | category — extensible by namespace, never by ad-hoc string |
| `agent_id` | UNITARES UUID | optional | when the event is agent-attributable |
| `payload` | JSONB | yes | event-type-specific structure (defined per event_type, not free-form) |
| `context` | JSONB | yes | `git_commit`, `service_pid`, `running_since`, `host` — facts about the emitter, not the event |

The envelope persists in a single `audit.coordination_events` table (not per-service tables — single replay surface). Wave 0's Chronicler row schema is this envelope's projection into `metrics.series`.

Stability discipline: `event_type` extends by adding new dotted namespaces, never by reusing or renaming existing ones. `payload` shape per `event_type` is documented at the time the event_type lands. This is the contract Wave 1+ will rely on; getting it ad-hoc and refactoring later is the avoidable mistake.

## Wave 1 — Sentinel (re-justified on substrate-fit grounds)

Shipped ([`beam-wave-1-sentinel.md`](../archive/beam-wave-1-sentinel.md)). The motivation was substrate fit, not a bug fix: a continuous fleet monitor with rule-based anomaly detection is the GenServer-per-rule-under-DynamicSupervisor shape, and OTP supervision contains failures launchd cannot.

### Exit criterion (gated by Wave 0)

Sentinel-on-BEAM has been the production fleet monitor for **≥ 14 days continuous** with:

- zero coordination-class incidents in the Wave-0 instrumentation feed (not "trends down" — zero, attributable);
- alarm rule parity with the Python implementation (every alarm fires the same way, verified by the existing `tests/test_sentinel_*` suite re-pointed at the BEAM endpoint);
- supervision tree absorbs at least one induced fault (kill a worker, supervisor restarts, no manual intervention);
- the operator does not declare success on enthusiasm — the 14-day window and the Wave 0 incident-feed must both hold before Wave 1 closes.

The last bullet is the architect council's stop-sign #1, promoted from a footnote into the exit criterion.

## Wave 2 — force=True cleanup + lease-integration boundary hardening + Wave 0 schema extension

Shipped. Its scope items are cited by code (`src/coordination_events.py`, `src/coordination_failure_emit.py`):

1. **`force=True` cleanup across all remaining ~24 sites — shipped by PR #354 (`297bf4f4`).** The audit covered `src/mcp_handlers/dialectic/handlers.py`, `dialectic/resolution.py`, `dialectic/auto_resolve.py`, `lifecycle/operations.py`, `lifecycle/mutation.py`, `lifecycle/resume.py`, `support/condition_parser.py`, `admin/handlers.py`, `identity/handlers.py`, and `agent_loop_detection.py`. Future sites still receive one of three treatments:
   - **Drop force=True** (PR #350 pattern) where the use is read-only-fleet-overview-shaped — the in-memory cache is fresh enough.
   - **Replace with `load_monitor_state(agent_id)` in executor** where only one agent's state needs freshness post-mutation. Cheaper than a fleet reload.
   - **Keep force=True with explicit comment justification** where the use is post-write-consistency-shaped (mutation handler reloading to confirm the write landed) AND the consistency requirement is real (i.e., the next read MUST see the just-written state). These are the legitimate cache-coherence patterns. The Wave 2 audit makes them explicit.
2. **Lease-integration boundary hardening.** Wave 1's Sentinel-on-BEAM speaks to governance MCP via REST. Wave 2 hardens that boundary — versioned contracts, error translation, supervised health — before Wave 3's larger handler-dispatch port takes the boundary as load-bearing. (This survives the architect council C1 ordering question because Wave 3 will reuse Wave 2's REST-contract work, just on the BEAM side after handler dispatch ports; the contract definition itself is reusable.)
3. **Wave 0 schema extension** (folded from architect council C4): add the `coordination_failure.beam_python_boundary.*` event_type namespace before Wave 3, so Wave 3's exit criterion #3 ("no new substrate-tax pattern at the Python-handler-body boundary") is measurable. Per v0's "Stability discipline" rule, this extends by adding a new dotted namespace, never by reusing existing ones.
4. **Tactical: `audit.coordination_events` routing fix** (shipped; the emitter dual-writes). As first written: the dedicated table exists with the correct schema but is empty (events go to `audit.events` via `coordination_failure_emit.py`). Dual-writing to both tables — without removing the existing audit.events path — restores the dedicated replay surface v0's Wave 0 envelope specified, without breaking the Wave 1 exit criterion's existing query. This is a Wave 2 task only because it's adjacent to the boundary work; could ship sooner if convenient.

## MCP SDK gate (v0.1)

A′ has one named external-dependency gate. v0.1 commits to A′ as destination *with* the gate explicitly open; it does not pre-commit to closing the gate.

**What the gate is.** The Anthropic Python MCP SDK is the load-bearing reason the MCP transport layer stays Python under A′. Re-implementing or maintaining a parallel Elixir MCP server is a non-trivial protocol-implementation cost that does not exist today and tracks Anthropic's ongoing protocol evolution.

**What closes the gate.** Any one of:

1. **Anthropic ships an official Elixir MCP SDK.** Tracked at the Anthropic SDK landscape (currently Python and TypeScript only).
2. **A community Elixir MCP server library reaches production-grade maturity.** Indicators: stable API across at least 3 minor protocol revisions; production deployments with public reference; passing the upstream MCP conformance tests (or the equivalent test suite the community has converged on); active maintainership.
3. **A credible Elixir MCP hand-roll spike completes (folded from architect council B2 — tightened to match the NOT-closure list).** A focused implementation effort that lands within bounded time (≤ 2 weeks of focused-engineer time) AND **supports the WHOLE MCP protocol surface** — tool-calls, notifications, prompts, sampling, resources, and tool-use streaming — without protocol-correctness regressions verified against the upstream `modelcontextprotocol/python-sdk` test suite (or community-converged equivalent). A spike that handles the easy 70% (tool-calls only) and stalls on streaming/sampling does NOT close the gate; the NOT-closure list below explicitly catches this case. The spike is the only path that moves the gate without external dependency, and is correspondingly the largest single risk surface; it is not a casual experiment.

**What the gate does NOT close on.**

- Operator enthusiasm. Per `feedback_substrate-migration-status-quo-bias.md`, both poles of the bias are wrong. "I want to fully migrate" is data about operator state, not about whether the SDK gap is bridged.
- A single working-prototype demo of one tool call over hand-rolled JSON-RPC. The MCP protocol surface is wider than tool-calls (notifications, prompts, sampling, resources, tool-use streaming) and the hand-roll either supports the whole surface or it doesn't.
- Apparent stalls in upstream Python SDK evolution. The Python SDK can be slow without that being grounds for replacing it.

**What happens if the gate closes.**

The MCP transport layer becomes the natural Wave-N port and Read B comes onto the table for explicit operator decision via the kernel-doc non-goal amendment process v0 prescribed (it does *not* port silently). Until the gate closes, v0.1's destination remains A′ with the MCP transport layer staying Python.

**What happens if the gate stays open indefinitely.**

A′ is stable destination. The BEAM↔Python boundary at the MCP transport layer accrues some glue (Ports protocol definitions, error translation, version-pinning) but the boundary is **bounded** — one well-understood interface — unlike the unbounded substrate-coupling tax that A′ eliminates from the coordination surfaces. This is the case for A′ as steady state, not transition.

**Current candidate (2026-08-30):** `anubis-mcp` (the renamed `hermes_mcp`), ≥ v2.0.0. Its status and the untested streaming clause are tracked in [`beam-wave-3-handler-dispatch.md`](beam-wave-3-handler-dispatch.md) §0 (C).

## A′ is the destination (under v0.1; supersedes "Read A is a stable destination")

**A′ is the destination.** It superseded v0's "Read A is a stable destination" on 2026-05-04.

Read B (a full rewrite in Elixir) is open only through an explicit operator decision **and** closure of §"MCP SDK gate" **and** a separate edit to the kernel doc's non-goal "Do not rewrite UNITARES in Elixir"; not through roadmap drift or single-trigger enthusiasm. A′ does not amend that non-goal: the compute layer stays Python.

### Failure mode named explicitly: integration glue ossifies

The honest failure mode of a hybrid is that the boundary between BEAM control plane and Python intelligence plane accumulates glue (proto definitions, REST contracts, version-pinned client libraries, error-translation layers) until the integration tax exceeds the original migration cost. The mitigation is:

- **Use Ports / HTTP / gRPC / Redis streams for BEAM↔Python interop.** Treat Python services as supervised external processes.
- **Do NOT use Pythonx NIFs** — embedded CPython runs in the same OS process as BEAM via NIFs and breaks the supervision/isolation guarantees that make BEAM worth the migration in the first place. Per Pythonx's own docs: for managing multiple Python programs, `System.cmd/3` or Ports is the better isolation model.
- **Keep boundary contracts narrow and versioned.** The narrower the contract, the cheaper the glue. Sentinel-on-BEAM should call governance MCP via the same REST surface every other agent uses, not via Pythonx embed and not via a new Elixir-only wire protocol.

## Post-Wave-3 candidates (under v0.1, deferred)

After Wave 3 closes, what's left in Python is genuinely compute (governance_core math, LLM SDK calls, pattern analysis) plus the MCP transport layer (gated externally). Wave 2-3 will have produced enough Wave 0 channel data to know whether further porting of any kind is warranted. Candidates:

- **Vigil** — substrate uniformity for the cron-driven janitorial agent. Easy port if Wave 2-3 has solidified the patterns.
- **Chronicler** — substrate uniformity for the daily metrics agent.
- **MCP transport layer** — only if §"MCP SDK gate" closes.
- **A new BEAM service that fills a gap discovered during Waves 1-3** — only if real.
- **Pause.** Single-operator time is finite; closing A′ at Wave-3-exit and stabilizing is a real option.

The decision belongs to the operator at Wave 3 exit, with Wave 0's accumulated incident-rate data and Wave 2-3's parity evidence in hand.

## Out of scope for this roadmap

Stays Python; the categorisation is structural:

- **`governance_core/`** — intelligence plane. NumPy is used in `governance_core/phase_aware.py` and `governance_core/stability.py`; the dynamics path itself is stdlib. Either way, this is math, not coordination.
- **Watcher** — single-shot LLM pattern matcher invoked per code edit. No coordination shape; OTP supervision adds nothing.
- **Hermes practice body** — research/practice surface per `feedback_violist-poker-asymmetry` and `Mnemos_07d0f9c7`. Solo-process. Stays Python.
- **Pi anima-broker** — measured falsification 2026-05-01 (S1 idle RSS 123.7 MB falsified the §8.2 prediction; S6 distribution-win 50–75% on the 70% gate). See `docs/proposals/anima-broker-beam-port-v0.md`. Re-open requires operator-authorized "Lumen as appliance OS" reframe or a second Pi joining the fleet, not enthusiasm.
- **Discord dispatch bot** — TypeScript, not Python. Coordination-shaped (per-thread sessions, shared `.dispatch-sessions.json`) but not suffering Python's coordination class. Different cost calculus; port only if it starts hurting.
- **Data plane (PostgreSQL, including the `lease_plane` schema)** — Postgrex talks to it; the migration does not change the data plane.

## Full-Read-B triggers

These are the path *past* A′ to full Read B: porting the MCP transport layer and the remaining stateless-compute surfaces.

Substrate-migration enthusiasm is the *prompt* to write this roadmap, not *evidence* that justifies escalation. Per `feedback_substrate-migration-status-quo-bias`, the bias cuts both ways: resistance and enthusiasm are symmetrical errors. Operator stating "I'm all about BEAM" is data about operator state, not about whether full-Read-B's costs are warranted.

What *would* be a full-Read-B trigger (kept here so the question is honestly open, not buried):

1. Wave 0 incident-rate instrumentation runs for ≥ 60 days post-A′-completion (i.e., post-Wave-3) and shows the coordination-class bug rate is *not* zero in the remaining Python compute surfaces. (Under A′ the remaining Python surfaces are stateless compute — `governance_core/` math, LLM SDK calls, pattern analysis — so a non-zero rate at the BEAM↔Python boundary itself would be the signal that the boundary tax is unbounded after all.)
2. The §"MCP SDK gate" closes (Anthropic ships an Elixir SDK, OR a community library reaches production maturity, OR a credible hand-roll spike completes).
3. A second runtime consumer materializes that wants OTP-native APIs (a non-Python harness, a partner integration).
4. Operator availability permits the additional port effort without sacrificing paper / Lumen / dispatch / other scheduled commitments.

Two or more triggers → operator decides whether to amend the kernel doc non-goal "Do not rewrite UNITARES in Elixir" (which A′ does NOT amend, but full Read B does). Single trigger → re-evaluate the roadmap, not the kernel doc.

## Rejected designs

These look reasonable as generic architecture and are wrong for UNITARES. They are recorded so they are not reintroduced (from a 2026-05-03 outside review; reasons in the earlier text):

1. **Coherence as a runtime control signal.** UNITARES coherence is C(V, Θ), a state-vector property defined in `governance_core/`: descriptive, not gating.
2. **BEAM-owned `AgentRegistry` / `PolicyEngine` / `CoherenceMonitor` / `AuditLogWriter`.** Moving authority over the registry, policy, coherence and audit writing to BEAM is Read B in disguise and needs the kernel-doc non-goal edit.
3. **Distributed BEAM nodes across Mac and Pi.** Re-proposes the anima-broker BEAM port retired on measured falsifications 2026-05-01 (PR #279). Re-open needs an operator-authorised "Lumen as appliance OS" reframe or a second Pi, per `anima-broker-beam-port-v0.md` §"Re-open conditions".
4. **A SQLite audit store.** UNITARES runs one PostgreSQL database by standing rule; the Wave 0 envelope lives in `audit.coordination_events`.

## Stop signs

Pause and request review if a roadmap revision proposes any of these:

- silently amending the kernel doc's non-goals without an explicit operator decision and a separate edit to that doc;
- re-cutting at "control plane vs intelligence plane" or any phrasing that places governance MCP coordination on the Python-permanent side — that is v0's superseded framing; the cut is "stateful-coordinating vs stateless-computing" and reverting requires explicit operator authorization;
- reclassifying any specific surface from stateful-coordinating to stateless-computing (or vice versa) — e.g., a future revision arguing "dialectic resolution turns out to be mostly LLM calls, so let's leave it Python" — without operator authorization to amend the v0.1 cut table itself. The per-surface table is load-bearing, not just the cut name. Implicit drift via individual-row reclassification has the same end-state as explicit cut reversion and is correspondingly defended.
- treating PR #350 as having closed the `force=True` problem system-wide: it closed it for six observe sub-handlers; Wave 2 (PR #354) audited the rest site by site;
- treating §"MCP SDK gate" closure as having occurred without one of the three named conditions actually being met (Anthropic SDK, community library at production maturity, or completed hand-roll spike covering the WHOLE protocol surface per condition #3 as tightened) — partial demos, subset spikes, and stalls in upstream are explicitly not gate-closure;
- collapsing A′ back into "incremental ratchet to Read B" language — under v0.1 A′ is the destination, not a way-station;
- collapsing A′ back into v0's Read A destination via "we found the substrate tax is not so bad after all" — the falsifying evidence (60× amplification) is a measurement, not a sentiment;
- declaring any wave successful without **both** the per-wave window AND the Wave 0 incident-rate evidence;
- treating operator enthusiasm as substitute for §"What *would* be a full-Read-B trigger" evidence;
- pre-committing wave N+1 before wave N has shipped and its window closed;
- a full-Read-B spike has been "proposed but not scheduled" for > 90 days (drift by deferral; named gate, not ambient sentiment);
- including `governance_core/` math, Watcher, Pi-side anima-broker, Hermes practice body, Discord dispatch, or the data plane in any wave without separate operator approval;
- Pythonx / NIF embed proposed as the BEAM↔Python boundary instead of Ports / HTTP / gRPC / Redis streams.
- **Stop sign #4 (V0.3.1, a correctness gate the V0.4 block keeps live):** Wave 0 instrumentation shows the Ports/HTTP boundary accruing more than one distinct workaround pattern. The boundary design is wrong; halt before Wave 3. The substrate-tax argument applies recursively to the boundary itself.

## Re-evaluation cadence

- after each wave ships and its window closes;
- if Wave 0 incident-rate data shifts materially in either direction;
- if the Elixir MCP server landscape changes (an Anthropic SDK, a community library at production maturity, or a whole-surface hand-roll spike);
- if a full-Read-B trigger fires.

The operator owns the SDK-landscape check (an external-ecosystem question with no automated equivalent, by design): quarterly, against the gate criteria.

## Relationship to other docs

| Doc | What it owns | Relationship to this roadmap |
|---|---|---|
| `docs/ontology/beam-coordination-kernel.md` | Integration framing, non-goals (incl. "Do not rewrite UNITARES in Elixir"), OTP process shape, lease-plane Phase 0–4 sequence | Roadmap respects non-goals; expansion past lease plane sits *outside* its scope |
| `docs/proposals/active/surface-lease-plane-v0.md` | Lease-plane contract spec, Phase A → Phase B gates | Roadmap's Wave 1 (Sentinel) is downstream of Phase A complete; not a Phase B item |
| `docs/proposals/active/surface-lease-plane-phase-a-plan.md` | Points to the PR-by-PR Phase A build log in git history; the Sentinel asyncpg concern closed at line 347 of that version | Source of truth for Wave 1's "asyncpg fixed" claim |
| `docs/proposals/active/plexus-scope.md` | Plexus product/boundary name; what Plexus v1 owns and does not own | Roadmap is about runtime substrate, not lease semantics; orthogonal |
| `docs/proposals/anima-broker-beam-port-v0.md` (retired) | Pi-side BEAM port; retired with measured falsifications 2026-05-01 | Roadmap explicitly excludes Pi from scope |
| [`beam-wave-3-handler-dispatch.md`](beam-wave-3-handler-dispatch.md) | Wave 3 design, disconfirmers, exit criteria, prereq PRs | The RFC for this roadmap's Wave 3 |
| [`wave-3-reduced-scope-gate-v0.md`](wave-3-reduced-scope-gate-v0.md) | The ratified gate for the reduced Wave 3 scope | Read before any Wave 3 implementation |
