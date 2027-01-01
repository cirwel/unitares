# Wave 3 reduced-scope gate (v0) — the smaller gate owed by the 2026-08-22 signature

**Status:** ✅ **RATIFIED as the gate, by operator signature on 2026-09-27** (§9), and **amended the
same day, before any window started** (§10, Amendment 1). ⛔Ratified is not met. W_pre (§10 A6)
started 2026-09-28 05:47:32 UTC (start record: §7 step 2) and is accruing; Amendment 2 (host-sleep
heartbeat gaps, signed 2026-10-02) is a [separate record](wave-3-reduced-scope-gate-amendment-2.md).
A no-port outcome completes the gate at §7 step 4; a pro-port outcome completes it only after the
step 5 design pass and a new signature (§10 A10). The signature authorises nothing to be built.
(Separately, and non-gating for this scope: §6.4's two handoff artifacts are still owed.)

⚠️**But six of its open questions are now closed.** On 2026-08-29 the operator ruled on §6.1
(reassignment gets its own serialization design), §6.2 (criterion 6 retained, halt authority
removed), §6.6 (**instrument first — build the §3.1 emitter, decide the port on what it reports**)
and, consequentially, §6.5 (deferred, with a named reopen condition). In the same operator
session, §6.3 settled the opportunity-cost ambiguity and new §6.7 ruled on the bounded
post-write probe. ⛔Those rulings are settled; the rest of this document is not. §6.4 remains
owed.

⚠️**Implementation correction after merge.** PR #2011 supplied a positive-only
`dialectic_write_refused` incident event. The follow-up after #2008 added a zero-inclusive
`dialectic_sweep_cycle` event, counted early saga-inflight skips, and put both periodic and lazy
resolver entry points under one task-local reentrancy flag. PR #2022 then added
`dialectic_write_overlap`, a post-write probe for the sweeper-first ordering. All three orderings
now emit, but the post-write probe bounds the interval rather than closing it; §6.7 rules that a
clean bounded window cannot fire (b1). None of these merges starts the §7 window.

**What it discharges.** `wave-3-go-decision-2026-08-16.md` §4 signed GO-WITH-REDUCED-SCOPE and
named exactly one released deliverable: *"one §11-style gate document for the reduced scope, plus
its design pass and council review."* It also said, twice, that the signature **does not authorise
an implementation start** and that *"building begins only after that gate exists and is met."*
This is the first half of that deliverable — the gate document. The design pass and council
review are not in it and are not claimed.

**What it does not do.** It does not authorise building. It does not clear, lift or re-read the
(D) halt on the original scope. It does not settle the artifact question §6.4 still lists as
owed. A gate that cleared itself is the defect the go-decision artifact was rejected for once
already.

**Clock.** The §4 authorisation started 2026-08-22 and projected ~15–25h against the §2 cap of
~112h38m. This document is drafted 2026-08-29.

---

## §1 The scope this gate covers — re-verified by symbol

⛔The go-decision says *"line numbers drift — re-verify by symbol, never by line."* **Every one of
its five line numbers had drifted by 2026-08-29**, seven days after signature. Re-verified against
the working tree at `bf8ce77`:

| Path | Symbol | File | Signed 2026-08-22 | 2026-08-29 (`bf8ce77`) | 2026-08-29 (`83efd0b`) |
|---|---|---|---|---|---|
| (1) sweeper | `auto_resolve_stuck_sessions` | `src/mcp_handlers/dialectic/auto_resolve.py` | 102 | 143 | **143** |
| (1) sweeper | `_parse_timestamp` | `src/mcp_handlers/dialectic/auto_resolve.py` | 32 | 37 | **37** |
| (2) request | `check_reviewer_stuck` | `src/mcp_handlers/dialectic/handlers.py` | 211 | 249 | **252** |
| (2) request | `_apply_reviewer_reassignment` | `src/mcp_handlers/dialectic/handlers.py` | 933 | 1028 | **1031** |
| (2) request | `check_timeout` | `src/dialectic_protocol.py` | 1216 | 1224 | **1245** |

`_apply_reviewer_reassignment` call sites: signed as 1589/2508/3138, then 1706/2681/3485, now
**1749/2753/3561**. The **count** of three is stable; the blast-radius finding stands.

⚠️**The last two columns are seven days and roughly two hours apart.** The middle column was
verified while drafting this document; `master` then advanced 48 commits — among them #1993, a
dialectic fix — and three of the five symbols moved again before the draft could be committed.
⛔The rows that did *not* move are the ones in files that commit range never touched
(`auto_resolve.py`, `reviewer.py`, `background_tasks.py`), which is the mechanism, not luck.

This is recorded as a property of the artifact, not as a complaint: a scope defined by line number
decays faster than the document defining it can be written. **This gate defines its scope by symbol
and call-graph reachability only**, and any future restatement should do the same. ⛔The table above
is illustration of the decay, not an index to navigate by — re-derive by symbol.

### §1.1 Proposed reduction: gate path (1) only

The go-decision §4 offers a choice — *"estimate and gate these separately, or scope only (1) plus
its dependencies."* **This document proposes: scope only (1).** The reasoning is not cost:

- Path (2)'s centrepiece `_apply_reviewer_reassignment` has **three call sites**, none of which is
  the stuck-session subject. Porting it moves a shared mutation helper used by get / takeover /
  reassign entry points, so the change's blast radius is the whole reassignment surface, not the
  stuck-session hazard. That is a *different* port wearing this one's authorisation.
- Path (1) alone is where the stated justification lives. The sweeper is the second writer; its
  three mutations have terminal-state predicates at the write tail, but no shared reservation
  across the earlier saga check and the later write. Path (2) already routes BEAM-first with
  Python fallback under `UNITARES_DIALECTIC_BEAM_RESOLUTION`.
- `auto_resolve_stuck_sessions` calls none of path (2)'s three mutation symbols. That permits the
  mutation scope to be split, but it does **not** make the resolver a periodic-only island: the
  same function is also entered lazily from `is_agent_in_active_session`, including request-driven
  reviewer selection. The exposure and boundary budget must count both trigger classes.

⛔If the operator prefers to keep (2), this gate does not cover it and a separate estimate is owed.

### §1.2 The unscoped dependency, stated as the central design question

`auto_resolve_stuck_sessions` calls `select_reviewer` (~450 lines: authority scoring, cooldown,
capability filtering), and `select_reviewer` calls `is_agent_in_active_session` once per candidate.
That check can lazily enter the resolver again. Before the post-#2008 correction, its
`ContextVar` was set only by the lazy caller, so a direct/background resolver invocation entered
with the flag clear and could fan out to one nested sweep per candidate. The shared entry-point fix
now makes the resolver own the flag for the full invocation.

⛔The `ContextVar` is a task-local **reentrancy flag**. It is not a critical-section lock, does not
serialize concurrent Python processes, carries no reviewer-selection semantics, and cannot
coordinate with BEAM. The go-decision's unscoped selector dependency therefore remains, but its
risk must not be described as porting an in-process lock. Three options, with a recommendation but
no ruling:

| Option | Shape | Cost | Risk |
|---|---|---|---|
| **(a) Callback** | BEAM owns the sweep timer and the write; calls back into Python for each reviewer decision | smallest port | adds at least one boundary crossing **per decision**, straight into (B)'s budget; the callback must suppress Python's lazy resolver entry |
| **(b) Carry `select_reviewer`** | port the selector too | largest port | ~450 lines of scoring logic is a parity surface, and parity surfaces on this RFC have a bad record; the task-local reentrancy flag itself is not a portable serialization primitive |
| **(c) Split the timer from the decision** | BEAM owns *detection and serialization* (which sessions are stuck, who may write); Python keeps *selection* and calls BEAM to reserve before writing | smallest **semantic** change | reservation, and likely selection handoff, are per-decision boundary operations unless explicitly batched; requires the reassignment serialization design §6.1 reserves |

⚠️**Recommended: (c), conditional on §6.1.** It is the only one that addresses the stated hazard —
ownership of the write — without porting a scoring surface nobody asked to move. It does **not**
avoid per-decision boundary cost; §3.2 must budget that honestly unless the protocol batches it.
⛔Under the settled §6.1 ruling, (c) needs its own reassignment serialization design rather than
inheriting the RFC's reserve-first mechanism.

⛔**Estimate withheld deliberately.** All three options are unestimated. An estimate that named
hours before §6.1 is settled would be an estimate of an undecided design, and the §2 cap deserves
better than a number invented to fill a cell.

---

## §2 Falsifying-evidence question, restated for this scope

> **What evidence would update us away from moving stuck-session detection and reassignment
> serialization to BEAM?**

⛔The original §0's disconfirmers do not transfer verbatim, and the reason is topological, not
cosmetic. (A) and (B) were written against a **per-request** port (handler dispatch): their
thresholds are per-call costs measured against per-call baselines. The reduced resolver has two
live trigger classes: a periodic 10-minute task and a lazy call from
`is_agent_in_active_session`, whose volume follows review/selection traffic. A design that calls
Python for selection or BEAM for reservation can add another per-decision crossing inside either
trigger. One 144-cycles/day denominator therefore does not describe this workload.

### Proposed reduced disconfirmer set

Each is a **proposed prior**, stated as a choice before it is applied, per the measurement-authority
rule. None has been measured. Every measurement cell below is deliberately empty.

**(b1) The hazard is not real in production.** Over a 30-day window, a complete overlap instrument
records zero collisions in **both** writer orderings, every expected periodic cycle is present,
and every lazy invocation is attributed separately. A zero `dialectic_write_refused` count alone
does not fire this disconfirmer: it sees the "other writer won first" ordering but misses a saga
that starts after the early check and loses to a successful sweeper write.

**Measurement source:** ⛔**INSTRUMENTED, NOT YET MEASURED — see §3.1.** All three orderings now
emit: `saga_inflight_skip_count` (BEAM first, caught at the early check),
`dialectic_write_refused` (BEAM first, caught at the write), and `dialectic_write_overlap`
(sweeper first, caught by a post-write probe), each denominated by `dialectic_sweep_cycle`.
⛔**This does not make (b1) firable on a clean window.** Three conditions are unmet:

1. ⛔**No window has been read.** W_pre started 2026-09-28 05:47:32 UTC (start record: §7 step 2);
   no §7 step 4 reading is recorded.
2. ⛔**The probe bounds the interval rather than closing it.** A saga starting after the probe is
   unobserved, so a clean window is evidence over a bounded interval. §6.7 rules that this bound
   is insufficient: a clean window does **not** fire (b1). The remaining tail must be observed
   continuously or correlated from the saga/reservation side before a zero can carry that
   authority.
3. ⛔**`overlap_probe_failed_count` must be read beside the detected count.** Any failed probe on
   a successful guarded write breaks absence evidence; it is not an observed zero and cannot be
   averaged away by clean probes elsewhere in the window.

**(b2) The in-place fix closes it.** A Python-side change during the implementation window makes
the sweeper's write path safe without porting — e.g. an explicit row/advisory lock or a shared
reservation honored by **both** writers across the saga check and status write. Merely putting the
two statements in one ordinary PostgreSQL transaction does not close the TOCTOU window: at normal
isolation, another transaction can still insert/start the saga between them. If a real
serialization primitive lands and holds for 30 days under complete overlap telemetry, the port is
redundant. **Measurement source:** same channel as (b1), same prerequisite.
⚠️This disconfirmer is the analogue of the original (A.2), and it is **more likely to fire here
than (A.2) ever was**: the reduced scope's hazard is a serialization bug, and serialization bugs
have in-process fixes. ⛔Naming that honestly is the point of a disconfirmer set.

**(b3) Boundary cost exceeds the coordination bought.** ⛔**Deliberately left without a numeric
threshold — see §3.2.** The original (B)'s ×2 / ×3 multipliers against lease-plane Phase A
(resident surface: p50 28ms, p99 5,146ms, n=44,535, window 2026-05-06→05-20) were derived for
per-request marshalling. They cannot be inherited. §3.2 proposes what replaces them and why the
number is the operator's to set.

**(b4) Reentrancy or selection semantics prove irreducible.** The port surfaces selection state
that cannot be preserved across the proposed boundary, or its callback/handoff causes the Python
lazy resolver to re-enter. The `ContextVar` itself is only the known task-local recursion
suppression mechanism; it is not evidence of locking or an irreducible selection semantic.
**Measurement source:** design pass on §1.2's chosen option, before build. ⛔This is the reduced
scope's structural analogue of (D), and unlike (D) it has a subject.

**(b5) Opportunity cost.** Per §6.3, a projected slip exceeding 25% of the original deadline
window for either named calendar item is a **standalone halt**, regardless of projected Wave 3
duration. The §2 cap (~112h38m) remains required reporting and may compel rescoping, but cannot
excuse a named-item halt. Exceeding the cap is not, by this ruling alone, an independent halt; that
would require a separate amendment.

⛔**Not carried forward, with reasons:** (A.1)'s ODE-floor gate (its subject is
`process_agent_update` p99, an axis struck 2026-06-24 and belonging to a port this scope excludes);
(C)'s MCP SDK gate (the sweeper is not an MCP transport surface — ⚠️but see §6.4, the owed
artifact is a separate debt and is not discharged by irrelevance here); (D) (dissolved for this
scope by the signature, not cleared).

---

## §3 What must exist before this gate can be read

### §3.1 ⛔PREREQUISITE: all three orderings are now instrumented; the interval is bounded, not closed

**This remains the gate's central prerequisite and blocks disconfirmers (b1) and (b2).** The
instrument now has two complementary pieces:

- PR #2011 added `dialectic_write_refused` at the three guarded write sites
  (`reviewer_reassignment`, `awaiting_facilitation`, `reap_failed`) and retained `skipped_count` in
  the periodic log. A row is positive evidence that the sweeper attempted a write and the
  terminal predicate refused it.
- The post-#2008 follow-up attempts one `dialectic_sweep_cycle` row for every real resolver
  invocation, including all-zero cycles. Audit writes are fail-soft, so an unavailable audit sink
  leaves a heartbeat gap rather than blocking maintenance. A present row records `trigger_source`
  (`periodic`, `active_session_check`, or an explicit direct caller), scanned active/stuck counts,
  whether the 100-row maintenance batch was truncated, invalid rows, early saga-inflight skips,
  guarded write attempts/refusals, outcomes, duration, and errors. The sweeper requests
  least-recently-updated rows first and fetches one overflow sentinel, so a full batch cannot
  silently masquerade as a table-wide denominator or continually hide the oldest stuck rows behind
  newer activity. A reentrant call suppressed by the shared `ContextVar` emits no cycle because it
  performed no scan. If a later row aborts a cycle after earlier writes committed, the error-bearing
  cycle preserves those earlier outcome counts rather than reporting a false all-zero result.

Together those events distinguish "the producer ran and observed zero guarded refusals" from "no
producer evidence exists." Coverage is still a predicate, not an assumption: a periodic window
must account for the expected fixed-delay heartbeats and treat any unexplained gap as missing
evidence, while lazy cycles are denominated by their own emitted rows rather than by 144/day.

The three dual-writer orderings, and which of them is now observed:

- An early `saga_inflight_skip_count` sees BEAM already owning the session when Python checks.
- A `dialectic_write_refused` row sees another writer finish before Python's guarded write.
- ✅**The sweeper-first ordering is now instrumented.** A `dialectic_write_overlap` row is emitted
  when a probe taken immediately after a *successful* guarded write finds a non-terminal saga the
  early check did not. This was the case the previous revision recorded as seen by nothing.

⛔**That third instrument narrows the unmeasured interval; it does not empty it.** The probe closes
the window between the early check and just after the write. It cannot close the window after
itself, so a saga starting later is still unobserved. **A zero overlap count is therefore evidence
about a bounded interval, not proof of a collision-free system.** §6.7 rules that the bound is
insufficient to fire (b1). Only continuous/correlated observation of the remaining tail makes (b1)
readable; a serialization primitive both writers honour removes the interval instead of measuring
it — that is (b2), still unbuilt, and the instrument-first ruling does not authorise it.

⛔**A failed probe is not an observed absence, and the counts are separate for that reason.**
`has_inflight_saga` fails open — correct for a write gate, since no saga infrastructure means
nothing to race — and an instrument inheriting that would report "no saga" when it could not look.
`probe_inflight_saga` returns `None` in that case, and the cycle event carries
`overlap_probe_failed_count` beside `overlap_detected_count`. ⛔Read the pair or neither: any
failed probe on a successful guarded write is missing absence evidence, whatever the detected
count says.

⚠️A positive refusal can still also mean a missing row or a competing Python writer; the DB helper
returns one `False` for all of them and only logs the distinction. That ambiguity is unchanged.

Therefore a zero refusal count, even with complete cycle coverage and complete probe coverage,
remains a measured zero over a bounded interval rather than proof the hazard is absent. No §7
window starts before probe coverage and deployment provenance are both present.

⚠️The reassignment-success emitter remains useful for the separate historical metric gap, but the
guard-refusal/cycle streams measure coordination. They are not a substitute measure of reviewer
reassignment behavior; see §4, R3.

### §3.2 The (B) boundary budget must be re-derived, and its denominator changes

⛔**Do not inherit the ×2 / ×3 multipliers.** They compare a per-request payload against a
per-acquire lease ack. The reduced resolver has a mixed periodic, lazy and potentially
per-decision shape.

The periodic task uses a 10-minute **fixed-delay** loop after a 90s startup delay: one invocation
finishes before the next sleep begins, so the current Python task cannot stack its own cycles.
That is only one cost surface. The same resolver also runs lazily on active-session checks, and
options (a) and (c) add per-decision callbacks/reservations unless batched. Proposed reframing, for
the operator to set numbers against:

| Original (B) | Proposed reduced (b3) |
|---|---|
| per-call p50 vs Phase A p50 × 2 | periodic **per-cycle wall-clock** plus lazy **per-invocation request overhead** |
| per-call p99 vs Phase A p99 × 3 | periodic p99 as an interval/utilisation input; per-decision p99 for every unbatched callback or reservation |
| 14-day window before thresholds settable | ⛔unchanged — a complete channel and deployment window are still owed (§3.1) |

⚠️The periodic component may be cheap when amortised over 600-second intervals, but that does not
discount request-triggered work or per-decision crossings. The threshold shape and denominator
depend on the §1.2 choice, so §1.2 must be settled before (b3) can be numeric. A future BEAM
scheduler must also state whether it is fixed-delay or fixed-rate; only the latter can stack
overlapping cycles when runtime exceeds cadence.

---

## §4 Exit criteria — rederived

⛔The go-decision §4 is explicit that criteria **2, 3 and 5 cannot stand verbatim and must be
replaced or rederived, not inherited**. Criterion 2 measures handler dispatch (excluded); the
reduced scope generates zero rows for 3 and 5 as written. Proposed replacements, numbered `R`
to keep them distinguishable from the originals:

**R1 (replaces 2 — production exposure).** The BEAM-owned sweep path has run in production for
≥30 days continuous, at the live 10-minute interval, with **both** Python entry points disabled —
the periodic background task and the lazy `is_agent_in_active_session` trigger — not shadowed.
⛔**30 days, not 21.** The original 21 was sized against continuous request traffic; at 144
scheduled cycles/day the sweeper needs calendar time, not request volume, and a task that mostly
finds nothing is not exposure. **Source:** deploy record + complete sweep/overlap channel (§3.1).

**R2 (replaces 3 — coordination incidents).** Over R1's window: complete heartbeat coverage, zero
overlaps in either writer ordering, zero guarded refusals on any explicitly permitted Python
fallback, and no new substrate-tax pattern at the sweeper's boundary. **Source:** the complete
§3.1 channel plus `audit.coordination_events` filtered to the sweeper's boundary. A positive-only
event stream or a bounded post-write probe with an unobserved tail is insufficient; R2 must not
pass by silence.

**R3 (disposition of criterion 10's reassignment half).** ⛔The go-decision records the
reassignment-rate test as *"unpinnable in principle until reassignments actually
occur"*: two reassignments in the entire dialectic history (2026-04-19, 2026-04-30), zero
`dialectic_reviewer_reassigned` rows all-time against 4.7M events, and the clean window still not
started because **no deploy timestamp has ever been recorded** for the
`events.py::emit_reviewer_reassigned` change. Verified 2026-08-29: no such line exists in any doc.
The go-decision requires the smaller gate to *"either supply a different reassignment measure or
state that (F) rests on the resolution-rate half alone."*

**Disposition: (F) rests on the resolution-rate half alone until a genuine reviewer-behavior
measure is defined and can accrue.** Guard refusals and sweep cycles belong to R2: they measure
writer coordination, aggregate reviewer/facilitation/reap attempts, and miss successful
reassignment churn. Reusing them here would duplicate R2 while leaving criterion 10's behavioral
question unanswered. ⛔The reassignment metric is unmeasured, not disproven or retired.

**R4 (replaces 5 — boundary cost).** Per §3.2, and ⛔not numeric until §1.2 is chosen. It must
separately budget periodic cycles, lazy invocations, and unbatched per-decision crossings.

**Inherited unchanged:** 11 (behavioral parity — the sweeper's externally visible effect on
`core.dialectic_sessions` must be byte-equivalent) and 12 (test-class green: ExUnit + Python +
integration).

**Explicitly still halting, and not this gate's to lift:**
- **Criterion 10, resolution-rate half.** Last measured 2026-08-22: eligible cohort **5** against a
  floor of 30, canary-excluded, computed through `classify_outcome` / `get_outcome_breakdown()`.
  ⛔The go-decision is emphatic that it must be pinned **before** implementation and that pinning
  it afterwards measures the change against itself. ⛔It is not pinnable today and no figure in
  this document may be read as pinning it. ⛔The window slides; the 2026-08-22 numbers are quoted
  with their as-of date and must not be re-quoted without it.
- ~~**Criterion 6.**~~ ✅ **No longer halting — ruled 2026-08-29 (§6.2).** Retained as telemetry
  with its halt authority removed. `process_agent_update` p99 (795ms as of the ruling, on the axis
  struck 2026-06-24) is still measured and still reported; it can no longer stop anything. ⛔It was
  not retired — do not cite it as removed.
- **Criterion 7.** The `docs/handoffs/wave-3-mcp-sdk-spike-<date>.md` artifact exists on no ref.
  Does not fire on the merits; the artifact is owed (§6.4). ⚠️**Desk evidence refreshed
  2026-08-30, and the supporting fact had gone stale:** `anubis-mcp` is **v2.0.0 (2026-08-07)**,
  not v1.6.2 — HTTP+SSE transports removed, protocol floor moved to 2025-03-26. ⛔The verdict is
  unchanged and now better evidenced (five releases in late July 2026 plus a major in August is
  decisive against "no maintainer responsiveness"), but **desk evidence cannot discharge
  criterion 7**, which requires a hands-on streaming spike. Full refresh in
  `beam-wave-3-handler-dispatch.md` §0 (C); the original v0.3.5 item 3 is at [commit `20cf4efe9`](https://github.com/cirwel/unitares/blob/20cf4efe964766e0a10764a960c2e42a14b3daf8/docs/proposals/active/beam-wave-3-handler-dispatch.md).

---

## §5 Stop signs, revised for this scope

Inheriting #7 (503 rate during cutover/rollback) and #10 (cross-session shared-agent invariant).
⛔Retired as out-of-subject for the reduced scope: #5 (identity middleware — no subject), #8 and
#11 (§9/§10 saga and ETS designs, both scoped out). Added:

- **#13** The BEAM sweeper writes a row that was already terminal. Halt immediately — this is the
  exact defect the port exists to remove, reproduced by the port.
- **#14** Sweep-cycle p99 consumes the operator-set interval budget, lazy invocation overhead
  exceeds its request-path budget, or a future scheduler permits cycles to overlap. Halt; (b3)
  has fired. The current Python fixed-delay loop cannot stack itself.
- **#15** Python's lazy resolver entry remains enabled after BEAM takes ownership, or a
  callback/handoff causes reviewer candidate checks to re-enter the resolver. Halt; this is (b4).
  The task-local flag is recursion suppression, not the serialization design.
- **#16** Any change to `select_reviewer`'s selection outcomes during the port. Selection was not
  authorised to move or change; a behavioural diff there is scope creep wearing a port's clothes.

---

## §6 Operator rulings — six settled 2026-08-29, one still owed

⛔**Settled by the operator on 2026-08-29**, in session, as choices stated before application
rather than method reported afterwards. §6.1, §6.2, §6.3, §6.6 and §6.7 carry rulings;
§6.5 is deferred by §6.6's ruling. §6.4 remains owed.

**§6.1 Does reserve-first extend to the reassignment path? — ✅ RULED: NO.** _(operator,
2026-08-29)_ **The reassignment writes get their own serialization design.** (B) reserve-first
stays specified for Invariant 5, `SYNTHESIS→RESOLVED` only, and is not stretched over a path with
different write sequences and a different critical section.

⛔**Consequence for the RFC, which must not be lost:** the RFC's write table *asserts* (B) as the
fix for the reassignment writes. That assertion is now **overruled** — it was never derived for
that path. Any future reader of `beam-wave-3-handler-dispatch.md` reaching for reserve-first there
is reaching for a mechanism this ruling declined to extend.

⛔**Consequence for §1.2:** option (c) survives, and it now carries a named design debt — the
reassignment serialization must be *specified*, not inherited. It does not collapse into (a).
⛔That specification is **not** authorised by this ruling and is not owed yet; see §6.5.

**§6.2 Criterion 6 — ✅ RULED: RETAINED, NON-HALTING.** _(operator, 2026-08-29)_ The measurement
stays; its **halt authority is removed**. `process_agent_update` p99 is recorded as telemetry with
no gate authority attached — the treatment the measurement-authority rule prescribes for a number
that informs rather than decides.

⛔It was **not** retired, and the distinction is load-bearing: retiring it would have deleted a
measurement, and the rule permits retiring an *instrument* but never on the strength of what it
reported. Keeping it non-halting removes the authority without discarding the datum. ⛔No future
reading of criterion 6 may halt Wave 3, and no future reading may cite its removal either — it is
still there, still measured.

**§6.3 The §11.9 conjunction ambiguity — ✅ RULED: THE STANDALONE SLIP HALT GOVERNS.**
_(operator, 2026-08-29)_ A projected slip exceeding 25% of the original deadline window for either
named calendar item halts Wave 3 regardless of projected Wave 3 duration. The v0.3 fold stated
that rule explicitly in response to an architect BLOCK; the stale conjunction in §0(E) cannot let
a shorter implementation excuse a sacrificed item.

⛔The `Wave 1 elapsed × 3` comparison remains required reporting and may compel rescoping. This
ruling does **not** make an over-cap projection an independent halt; doing that would require a
separate amendment. Neither the cap nor an acceptance memorandum can waive the named-item halt.

**§6.4 The two missing handoff artifacts.** `wave-3-mcp-sdk-spike-<date>.md` (criterion 7) and the
`wave-3-state-ownership-redteam-<date>.md` / `-prep-` contradiction (criterion 8, original scope).
Both are non-gating for the reduced scope and both are still owed. ⛔Applying the
missing-source halt to 8 and not to 7 remains inconsistent.

⛔**CORRECTION 2026-08-30 — "exists on no ref" is not evidence about these artifacts, and three
documents rest on it as though it were.** `docs/handoffs/` is **gitignored**
(`.gitignore:186`, under a comment declaring "retired/handoff docs" deliberately local-only). A
file at that path **can never appear on any ref**, by repo policy.

That makes the observation unfalsifiable in one direction:

- `git log --all` returning nothing for `docs/handoffs/wave-3-*` is **guaranteed**, not found.
- A GitHub API 404 for that path is **guaranteed**, not found.
- ⛔Neither distinguishes *"the red-team never happened"* from *"the red-team happened and its
  artifact sits on the operator's machine, exactly where repo policy says handoff docs live."*

⚠️**This is the four-state confusion the measurement-authority rule exists to prevent**, applied to
the gate's own reasoning: a policy artifact read as evidence about work. State 3 (*not recorded,
and by design cannot be*) presented as state 4 (*genuinely absent*).

**Where it propagates.** `beam-wave-3-handler-dispatch.md` §"Why criterion 8 is halted today" and
`../archive/wave-3-go-decision-2026-08-16.md` both say the (D) halt "is satisfied by its first clause
alone" **on exactly this observation** — the latter citing `git log --all` across 245 remote
branches and a GitHub API 404 as two independent verifications. They are not independent; they
are two ways of observing the same `.gitignore` line.

⛔**What this does NOT establish.** It does not show the red-team happened, and it does not lift
the (D) halt — whose other clauses are untouched, and which criterion 8's dissolution made
historical for the reduced scope anyway. It establishes only that **the first clause's evidence
was never capable of bearing the weight put on it**, and that anyone re-reading (D) must ask the
operator whether the artifact exists locally rather than re-running a query whose answer is fixed.

⛔**Both artifacts remain owed.** Criterion 7 wants a hands-on spike, which no desk pass can
supply; criterion 8's contradiction is an adjudication, not a file.

⚠️**CORRECTION 2026-08-30 (second) — criterion 7's spike is blocked on network policy, not on the
absence of a toolchain.** The refresh above said, and PR #2031's body repeated, that there is "no
Elixir toolchain in the session." That was an assumption stated as a fact, and it is false: a
working toolchain was built in-session — **Elixir 1.18.4 on Erlang/OTP 25** — verified by
executing a program, not by reading a version string. (Distro `apt` ships Elixir 1.14, below
`anubis_mcp` 2.0.0's `~> 1.18` floor; the upstream release zip clears it.)

Two blockers survive the toolchain, and both are environment policy rather than facts about the
SDK:

| Blocker | Observed | Consequence |
|---|---|---|
| **Hex package hosts unreachable** | `hex.pm` → **200**; `repo.hex.pm` → **000**; `builds.hex.pm` → **000**. The agent proxy's status endpoint records `connect_rejected` — *"gateway answered 403 to CONNECT (policy denial or upstream failure)"* — for both. Its direct-allow list carries `pypi.org`, `registry.npmjs.org`, `index.crates.io`, `proxy.golang.org`, `jsr.io`; **no hex host**. | `mix local.hex`, `mix local.rebar` and `mix deps.get` all fail. `anubis_mcp` cannot be fetched, so it cannot be compiled or exercised. |
| **Third-party source not attachable** | `add_repo cloudwalk/anubis-mcp` refused — *"cross-tier adds are not supported in v1"*, the session already holding `cirwel` sources. A direct `git clone` of the same public repo is refused by the session's git proxy. | The fallback of vendoring the dependency tree from git instead of hex is closed too. |

⛔**What this does NOT change.** (C)'s verdict is untouched, and criterion 7's status is untouched:
the streaming clause is still untested and the artifact is still owed. Nothing here is spike
evidence, and no artifact at `wave-3-mcp-sdk-spike-<date>.md` was written — writing one on this
session's work would be fabrication, which is why none exists.

⛔**What it does change is the reason on record**, and that is the difference between a dead end
and a request: the spike needs **`repo.hex.pm` and `builds.hex.pm` added to the environment's
network policy**, or a session started with **`cloudwalk/anubis-mcp` as its initial source**.
Either is an operator action of minutes. The previous phrasing implied a capability gap that does
not exist, and would have left criterion 7 looking permanently unreachable from any agent session.

⚠️A near relative of the `.gitignore` finding above: *not reachable* (state 2) reported as though
the capability were simply absent. The first was caught by reading the policy; this one only by
testing the assumption instead of restating it.

⛔**CORRECTION 2026-08-30 (third, superseding the ask in the second) — the project already has an
Elixir CI lane with hex access, so the spike never needed an operator network-policy change.**
The correction above asked for `repo.hex.pm` / `builds.hex.pm` on the agent proxy's allow list. That
ask was **wrong**, and wrong in the same way as the two errors it was correcting: a limitation of
the session reported as a limitation of the project, without reading the repository.

`.github/workflows/elixir-tests.yml` runs `mix deps.get` + `mix test` on GitHub runners for five
apps — `unitares_sdk` (Elixir 1.15 **and** 1.19, OTP 27), `agent_orchestrator`, `dialectic_live`,
`sentinel`, `lease_plane` — pulling `phoenix`, `req`, `finch`, `postgrex`, `bandit` and the rest
from hex. It is green on `master`. **Hex is reachable from CI; only the authoring session's proxy blocks it.**

⛔**So criterion 7's ask is a CI job, not a policy grant.** A spike lands as a scratch mix app plus
a job in that workflow, on the lane that already exists. ⚠️One design constraint the gate should
record now rather than at the spike: (C)'s streaming clause names *Anthropic* streaming, and the
execution-cost policy forbids a metered API on the required path — so the spike must exercise
`anubis_mcp` against a local or stubbed peer, or run as an opt-in job that no-ops without a key.
**Which of those is a choice, and it is the operator's.**

⚠️**Found while verifying this: `elixir/wave3a_handlers` is in no workflow at all.** 83 tests, a
live service (`scripts/ops/com.unitares.wave3a-handlers.plist.template`) with a Python-side proxy
(`src/wave3a_beam_proxy.py`), and **zero** CI references — every other app under `elixir/` has a
job. That is precisely the drift gap `elixir-tests.yml`'s own header says it was written to close.
⛔Recorded here as a finding, not fixed here: it is a CI change, not a gate document's business.
**Re-read 2026-09-23 (proposals audit):** since fixed — #2043 (merged 2026-08-30) added
`wave3a_handlers` to `elixir-tests.yml`.

**§6.5 Scope: path (1) only, or (1) and (2)? — ⏸️ DEFERRED, with a named reopen condition.**
_(operator, 2026-08-29)_ ⛔**Not answered, and deliberately not sent to council either.** §6.6's
instrument-first ruling removes this question's urgency entirely: the §3.1 instrumentation is
Python-only and requires no scope decision to build. §6.7 now makes the clean-window exit more
specific: a clean **bounded** window does not fire (b1), so it neither reopens this scope question
nor dissolves it. A later continuously/correlated instrument may make (b1) readable; a shared
serialization primitive may instead fire (b2) and dissolve the port question.

⛔Spending a council round on the shape of a port that may not happen is precisely the cap spend
criterion 9's apparatus exists to prevent. **Reopen condition** (⛔first clause amended by §10 A4:
read "an adjudicated harm-class collision" for "a nonzero overlap/refusal"): a nonzero overlap/refusal is
observed, the operator elects the port on other grounds, or a tail-complete replacement instrument
makes (b1) readable. ⛔§1.1's recommendation of path (1) stands as a recommendation only and has
**not** been ratified.

⚠️The council round that *is* owed regardless is the one on this document as a whole (§8) — not
on this question in isolation.

**§6.6 Is the reduced scope worth its own cap spend? — ✅ RULED: INSTRUMENT FIRST, DECIDE ON THE
DATA.** _(operator, 2026-08-29)_ **The port is neither authorised nor declined.** What is
authorised is the §3.1 guard-refusal emitter: Python-only, no BEAM, and — because it builds nothing
in the reduced scope — **it needs no gate and does not consume the §4 build authorisation.**

⛔**This is not a deferral dressed as a decision.** It settles the question the gate could not
answer honestly: instrumentation must precede a verdict on the port. PR #2011 implemented the
positive refusal half; the post-#2008 follow-up adds the cycle denominator and early-saga skip
count; PR #2022 adds the post-write sweeper-first probe. Per §3.1 and §6.7, that probe bounds the
unmeasured interval but leaves a post-probe tail, so no no-port verdict follows from clean bounded
counts.

**What it commits to:** building the instrument, and deciding afterwards on what it reports.
**What it declines to commit to:** the port, the scope (§6.5), the §1.2 design option, and the
serialization spec §6.1 authorised the *direction* of.

⛔**Both exits stay live and neither is prejudiced.** A window of real collisions makes the
ownership case on data rather than on the structural argument alone. A genuine zero can fire
**(b1)** only after the remaining tail is observed continuously or correlated from the
saga/reservation side. **(b2)** remains available throughout: that in-place fix requires an
explicit lock or shared reservation honored by both writers; an ordinary transaction alone does
not close the check/write race.

**§6.7 Is the bounded post-write interval sufficient for (b1)? — ✅ RULED: NO.** _(operator,
2026-08-29)_ `dialectic_write_overlap` is useful incidence telemetry, but its point probe cannot
establish that the production hazard is absent: a saga can still begin after the probe. A clean
30-day window therefore means *no collision observed inside the sampled interval*, not *the
hazard is not real*.

⛔A zero `dialectic_write_overlap` count may not fire (b1) or close the reduced scope while the
post-probe tail remains unobserved. Any failed probe on a successful guarded write is also missing
absence evidence, not a zero. (b1) becomes readable only when the remaining tail is covered
continuously or correlated from the saga/reservation side. A shared serialization primitive is
the separate (b2) exit, not evidence that retrospectively makes the bounded probe complete.

⚠️This ruling does not discard the probe. Positive overlaps still answer the instrument-first
question, and clean bounded counts remain useful telemetry. It removes only the authority of that
bounded zero to prove absence.

---

## §7 Sequencing

**Rewritten 2026-08-29 after the §6 rulings.** The old order led with two design questions; both
are now deferred, and the instrument moved to the front.

**Now — authorised and unblocked:**

1. **Complete the §3.1 instrument.** PR #2011 built `dialectic_write_refused` at all three refusal
   sites and stopped dropping the positive counter from periodic logs. The post-#2008 follow-up
   builds `dialectic_sweep_cycle`, including all-zero cycles, trigger source, early saga skips,
   attempts, outcomes, duration and error state; it also closes the direct/background reentrancy
   fan-out. PR #2022 adds the post-write `dialectic_write_overlap` point probe. ⛔Still owed for
   a firable (b1): continuous or correlated observation from the saga/reservation side covering
   the post-probe tail. These Python-only observability changes build nothing in the reduced port
   scope and do not spend the §4 build authorisation.
2. **Deploy the complete instrument and record its timestamp and commit.** The reassignment metric
   has been stuck since 2026-06-11 for exactly this omission (§4, R3); do not repeat it. The
   window starts at *deploy*, not merge.

   ⚠️**The slot is below, empty, because that is the failure this step exists to prevent.** The
   2026-06-11 omission was not a refusal to record — it was that nobody had anywhere obvious to
   write it, so the value was never captured and the window never started. An instruction without
   a destination is how that repeats.

   | | |
   |---|---|
   | **Deployed commit** | `cc397e3b69add1567c1dd15102e3aa6bb46b508c` (on `master`, after Amendment 1 `ec8edd279`) |
   | **Wall-clock deploy time (UTC)** | 2026-09-28 05:47:32 UTC: the first periodic `dialectic_sweep_cycle` row with `instrument_version = "wave3-instrument-v2"` (`process_boot_id` `4f2a2c3f-4928-45a5-b318-c3fb2d624535`, `cycle_seq` 1). Per §10 A6 this row and its `code_commit` are the start record; it is the first observation of the deployed instrument, not a deploy-completion event. |
   | **Denominator / coverage predicate** | §10 A8 heartbeat coverage (periodic rows, gaps ≤22 min, no unexplained gap >60 min, uncovered time extends W_pre) and A12 completeness; `active_session_check` rows are lazy and carry no coverage; gap classes per A5 and Amendment 2 B1. Filled 2026-10-01 from `audit.events`, not from memory. |

   ⛔**No incident or cycle row predating that timestamp may be counted**, and until the row above
   is filled no window has started and none may be cited. ⛔Whoever runs the deploy fills
   this in; it is not derivable afterwards — verified 2026-08-22 that the `governance` database has
   no deploy table and no deploy-completion event, `deploy-apply.sh` is human-triggered with no
   automation, and process-start time is not a proxy because the service is `KeepAlive`-restarted
   independently of deploys.

3. **Accrue the window.** ⛔≥30 days proposed, matching R1 — a proposed prior, not a settled one.
   Neither merge nor a clean bounded window starts or closes (b1); deployment provenance starts
   the clock, and §6.7 limits what its eventual zeros may decide.

**Then — the decision this gate was built to inform:**

4. **Read the window against (b1) and (b2)** (⛔as amended by §10: the collision classes of A4, the
   window of A6, and A7's scope; (b2) cannot fire before step 5, A9). Collisions make the ownership case on data. Clean
   bounded zeros remain informational and do not close the reduced scope; only a tail-complete
   observation can fire (b1), while a shared serialization primitive may independently fire (b2).
   ⛔Whichever result is cited, name which of the four states it rules out and how.
5. **Only if the port becomes eligible** (⛔trigger amended by §10 A10; nothing is built before this step and a new signature): reopen §6.5 (scope), choose the §1.2 option, and specify the
   reassignment serialization §6.1 authorised the direction of. ⛔None of these is owed before
   step 4, and none may be started on the strength of this document.

**Independent of the above, and owed regardless:**

6. **Council round on this document** (§8) — held 2026-09-27; adopted as §10, Amendment 1.
7. **Pin criterion 10's resolution half** — needs a `resolved+failed` denominator ≥30, upstream of
   this gate and of anything in it.
8. **§6.4** — the two missing handoff artifacts remain owed; §6.3 is settled above.

⛔**Nothing in the reduced scope may be built until steps 4–5 have run and this gate is signed as
amended.** An observability prerequisite is not an implementation start, and step 1 is authorised
precisely because it is not one.

---

## §8 Review round — held; design pass owed

The council round was held on 2026-09-27 and adopted as §10 (A10 splits this section). The §4
authorisation names "its design pass and council review" alongside this document; the design pass
is defined on §1.2's chosen option and runs at §7 step 5, on the pro-port branch only; a no-port
reading completes the gate at step 4 without it (A10).

---

## §9 Signature

**Signed by the operator, 2026-09-27.** Recorded by Claude at the operator's instruction ("i sign
gate doc"), against this document as it stood on `master` with no amendment in flight.

What the signature does:

- It ratifies this document **as the reduced-scope gate** that the 2026-08-22 go-decision (§4)
  required: the inventory in §1 of the two paths the gate may cover, the disconfirmers in §2, the prerequisites in §3, the exit criteria
  in §4, the stop signs in §5, the six settled §6 dispositions as recorded (the rulings in
  §6.1, §6.2, §6.3, §6.6 and §6.7, and §6.5's deferral), and the §7 sequence. ⛔§6.4 is not
  among them: it is still owed, and the signature does not decide it. ⛔Nor does it choose
  the scope or the design: §1.1's path-(1)-only reduction is a proposal §6.5 deferred, and
  §1.2's option is open until §7 step 5.
- ⛔**It does not set the numeric standards.** Every threshold this document labels a proposed
  prior stays proposed: the §2 disconfirmer priors, the §4 exit criteria's numbers (R1's
  ≥30-day production window, which §7 step 3 repeats, and R4's boundary-cost threshold), and the
  (b3) boundary budget; R4 and (b3) cannot be numeric until §1.2 is settled. The operator sets each one
  before the window is read against it; a standard chosen after the data is in is not a gate.
- From now on, changing any of those is an amendment to a signed gate. ⛔An amendment must land
  before any reading that relies on it, never after. The 2026-08-22 order (the RFC amendment
  first, then the signature) is the precedent.

What it does not do:

- ⛔**It does not authorise building.** §7 still governs: nothing in the reduced scope may be
  built until steps 4–5 have run and this gate is signed again as amended.
- ⛔**It does not meet the gate.** §8 says the gate is not met until its design pass and council
  review have run, and at signing neither had (the council has since been held; see §10).
- It does not start the §7 window. The window starts at the recorded deploy of the complete
  instrument, and that slot is still empty.
- It does not answer §6.4 (non-gating for this scope, still owed), and it does not lift or
  re-read the (D) halt on the original scope.

---

## §10 Amendment 1 (2026-09-27): adopted from the §8 council round, before any window

**Authority.** The §8 council round was held on 2026-09-27 on the document as signed (its record
is kept in the operator's local notes archive, since the repository keeps review deliberation out of
tree). Its verdict was unanimous: the §7 window must not start on the instrument as it then stood.
The operator adopted its recommendations the same day by delegation ("proceed best", 2026-09-27),
which includes setting the priors below. This amendment lands **before any window starts**; no
window has started, and the instrument change it depends on (A5) had not been deployed when it was
written. Per §9, nothing here is read retroactively.

**A1 — the probe does not close the interval it was credited with (§3.1).** The early saga check and
the post-write probe matched only in-flight sagas, but sagas commit in milliseconds (p50 6.5 ms,
p99 84 ms, n=138 at amendment time). A saga that starts after the early check and commits before the
probe was invisible to both, so the pilot's zero overlaps are *not recordable*, not *genuinely zero*.
§3.1's description of the probe as covering the interval up to just after the write is withdrawn.
Overlap evidence comes from the time-correlated check (any saga on the session, in any state,
created at or after the early check) and from the A2 report.

**A2 — collision defined causally, with a bound.** A **collision** is a write by any A3 writer
whose cause precedes the sweeper's guarded commit and whose effect lands after it, within a
**correlation bound of 6 hours** (a session id can be reused by a reopen); or that lands between the
sweeper's decision read and its commit, so the sweeper acts on stale state. A write's cause is its
decision time (when its writer read the state it acts on, carried in its A12 attempt record), or a
saga's `created_at`. A BEAM resolve that meets an already-terminal row
returns `already_terminal` with no saga row, so collisions are measured from the A12 records and the
pre-registered read-only report `scripts/ops/wave3_collision_report.py` (including a saga-versus-row
status join), never from the session row alone, which a reap overwrites. "Observed continuously or
correlated" in §6.7 and §7 step 1 means this definition.

**A3 — the writer inventory is defined by rule.** A **writer** is every code path, in either
runtime, that writes a session's `status`, `phase`, `reviewer_agent_id` or `awaiting_facilitation`,
or moves its `updated_at` (which decides sweep eligibility). That includes the sweeper, the BEAM
resolve and reviewer paths, BEAM liveness (33 sessions carry `liveness_timeout`), protocol-message
inserts, and every Python fallback. The set lives in a checked-in inventory that a test compares
against the code, failing on any unlisted writer. "Both writers" and "either/both writer orderings"
in §2, §4 and §6 mean every inventory writer; A9's coverage includes all of them; a guarded refusal
names the winner (`winner_status`, `winner_reason`).

**A4 — contention is not harm.** Every guarded sweeper write that meets a competing writer is
classified once, in this order of precedence: **harm** (a collision under A2 with an adverse
consequence: the sweeper overwrote or contradicted the other write's effect or acted on state it had
changed, or the other write invalidated the sweeper's committed effect, such as a message accepted on
a session the sweeper had failed), then **contention-divergent** (the final status differs from the sweeper's intent) or
**contention-benign** (it is the same, including same-value overlaps). A refusal is the terminal
guard working and is never counted as harm by itself. The first clause of §6.5's reopen condition,
and "collisions" in §7 step 4, mean an **adjudicated harm-class collision**. This narrows a clause of
the operator's 2026-08-29 §6.5 ruling, by the operator's 2026-09-27 delegation; the other two
clauses stand.

**A5 — heartbeats must be classifiable.** Each `dialectic_sweep_cycle` row carries
`process_boot_id`, a per-boot `cycle_seq` and `instrument_version`, and each periodic cycle is
bounded by a timeout that still emits a row with `error="timeout"`. A sequence gap inside one boot
is a lost audit write, a boot change is a restart, and an in-boot silence with no sequence gap is a
hung loop. The complete instrument is `instrument_version = "wave3-instrument-v2"`.

**A6 — the window, named and denominated in exposure.** The §7 step 3 window is **W_pre**, distinct
from R1's post-port window. W_pre starts at the first periodic `dialectic_sweep_cycle` row with
`instrument_version = "wave3-instrument-v2"` written after this amendment is on `master`. The start
record is that row **together with its `code_commit`** (the running checkout's commit, carried in the
payload), which must be a commit on `master` at or after this amendment; §7 step 2's slot is filled
from that pair, not from memory, and a row without a resolvable commit cannot start W_pre. W_pre closes
when **both** hold: at least **30 calendar days**, and at least **60 guarded sweeper reaps**. Pilot
rows before that start may inform priors and are never counted.

**A7 — what (b1) can speak for.** Reaps only. Facilitation (about one per month) and reassignment
(none by the sweeper in the pilot, two in the whole history) will not accrue exposure at any
practical window length; (b1) makes no claim about them, and they are not evidence either way.

**A8 — priors, set.** Set by the operator's delegation before any window, as choices stated before
they are applied:

| Standard | Setting |
|---|---|
| (b1) window | W_pre (A6): ≥30 days and ≥60 guarded reaps |
| (b1) heartbeat coverage | ≥95% of W_pre covered by periodic rows with gaps ≤22 min; no unexplained gap >60 min; W_pre extends by any uncovered time; restart gaps are explained by `process_boot_id` |
| (b1) harm-class collisions | 0 |
| (b1) failed probes | 0 unadjudicated; a failed probe counts only if the A2 report covers that write |
| Pro-port threshold (§7 step 4; §6.5) | ≥1 adjudicated harm-class collision makes the port eligible for step 5; contention-divergent is reviewed; contention-benign is telemetry |
| Correlation bound (A2) | 6 hours |
| R1 production window | Not settable yet; shape fixed now: ≥30 days, ≥60 BEAM-owned guarded writes, ≥95% BEAM heartbeat coverage |
| R4, (b3), stop sign #14 | Not settable until §1.2; Python baselines are recorded pre-window (periodic cycle p50 6 ms, p99 31 ms; lazy p50 2 ms, p99 14 ms) |
| (b5) 25% | Already settled by §6.3; §9's "the §2 priors stay proposed" does not include it |

**A9 — (b2) and R2.** A (b2) serialization primitive is a build item under §7's bar, so (b2) cannot
fire before step 5; the step 4 reading is against (b1) only. When it is built it must be honoured by
every A3 writer, and it is measured by writer coverage (a static inventory, 100%, and zero runtime
bypasses), not by (b1)'s channel. R2's evidence needs a BEAM-side emitter with the §3.1 schema,
specified at step 5, because R1 disables the Python resolver that emits the current channel.

**A10 — §8, split, and how the gate completes.** The council round is held (2026-09-27). The §7
step 4 reading has two outcomes. If W_pre fires (b1), it concludes **no port for the reap path**;
facilitation and reassignment, which (b1) cannot speak for (A7), get an operator disposition
recorded at step 4, stated as a judgment and not as evidence. With both, the gate is met at step 4
and no §1.2 option is chosen, so the design pass is not owed. If the pro-port threshold is met
instead, the port only becomes **eligible**: the gate is met after step 5, when the design pass has
run on the chosen §1.2 option and the gate has been signed again as amended. Nothing is built before
then. If W_pre reaches its bound with neither outcome available (coverage below A8, an unexplained
gap, an unadjudicated failed probe, or any unmatched record under A12), the reading is
**inconclusive**:
the named defect is fixed, W_pre extends by the uncovered time, and if the fix changes the
instrument (a new `instrument_version`), W_pre restarts from the first row at the new version. Hours against the §4
projection were not tracked for either round and are reported as not measured.

**A11 — consistency.** §9 inventories both paths; §2 and §4 cover path (1) only. The status note's
"six … closed" counts §6.5's deferral, which is not an answer. "Three orderings" means two
BEAM-first and one sweeper-first; A3 widens "writer" beyond them.

**A12 — no zero from an incomplete record.** Every inventory writer that runs in Python, or is
started from Python over HTTP, emits an attempt record before its write and a response record after,
and the inventory test fails on any writer that does not; BEAM liveness only writes `failed`, so its
outcomes are benign by construction. Each stream carries its own denominator (responses against
attempts, the sweeper's per-write records against each cycle's `write_attempt_count`, cycle rows
against `cycle_seq` within a boot). Every failed emission is counted in-process and reported on the
next cycle row, and appended (fsynced) to a local file outside the audit database before the process
continues, so a failure survives the process; the A2 report must read that file for every
deployment in W_pre, and a missing or unreadable file is inconclusive. A recorded failure makes the
span from the last complete cycle before it to the first after it **uncovered**, like a heartbeat
gap: its exposure does not count and W_pre extends. Each response carries the write's effect time
from the database clock where Python performs the write; a BEAM write started over HTTP is bounded
by its attempt and response, and one whose bounds straddle the sweeper's commit is **ambiguous**,
never harm and never a zero. Completeness is 100%: any unmatched unit or ambiguous ordering makes
the reading inconclusive (A10).
