# Check-in intake on BEAM (v0): the cut that moves first

**Status:** **APPROVED by the operator on 2026-12-24** (§1). The approval covers this plan change
and the build of a version that runs alongside Python without affecting agents (§5, stages 0 and 1).
It does **not** cover routing real check-ins through the intake: stage 2 returns to the operator with
the stage 0 and stage 1 results. The §1 approval is this cut's authorisation; no separate
§11-style gate document is owed for stages 0 and 1. Stage 0 is built and drilled,
and stage 1 is built. Both are off by default, and no real check-in has gone through either.

**Reviewed 2026-12-24, before any code:** three independent lanes (code against design, live
system against stated facts, framing) and one second-family critique. Their findings changed §2,
§4 and §5 and are folded in; §8 lists what changed.

**Parent:** [`beam-footprint-roadmap-v0.md`](beam-footprint-roadmap-v0.md) (destination A′,
committed 2026-05-05; Wave 3 committed 2026-06-25).
**Sibling:** [`beam-wave-3-handler-dispatch.md`](beam-wave-3-handler-dispatch.md). Its V0.5 block
retired the (γ) cut at `process_agent_update` and asked a resumption to bring a different cut. This
is that cut.
**Not amended:** [`wave-3-reduced-scope-gate-v0.md`](wave-3-reduced-scope-gate-v0.md). That signed
gate governs the dialectic stuck-session slice and keeps running for it. It does not gate this cut
(§6).

## 1. The decision as it was put to the operator

The proposal, quoted from the session in which it was approved:

> **What changes:** Elixir receives each check-in, saves it, keeps each agent's check-ins in order,
> and retries when something is down. Python still confirms who the agent is and works out the
> result.
>
> **If Python or the database stalls:** the agent hears "received, result pending" instead of
> getting an error. The check-in is processed when things recover.
>
> **Why this isn't the design dropped in June:** that one moved the calculation itself. It was
> dropped because the calculation wasn't the slow part and was too tied to Python's memory and
> identity records. This design leaves both in Python.
>
> **Conditions that would no longer hold it up:** the dialectic measurement, not expected before
> about March 2027 (it keeps running for its own part of the plan); any speed target; the
> identity-ownership review, since identity isn't moving; any new argument for why Elixir is worth
> it.
>
> **Safety checks that stay:** it runs alongside Python first, without affecting agents; no check-in
> is lost, duplicated or credited to the wrong agent, including when Python or the database is
> stopped mid-test; one switch puts everything back.

Asked "Do you approve this change? If so, I'll add it to the plan and start building the version
that runs alongside Python. Switching real check-ins over would come back to you with the test
results", the operator answered **"yes"**.

The same proposal said the outage showed no failed calls to the lease service. That statement was
wrong (§2) and the operator was told so the same day.

## 2. What the 2026-12-24 outage showed

Between about 02:30 and 03:30 UTC the reference deployment's host was overloaded and PostgreSQL
connection attempts stalled intermittently. From `audit.tool_usage`, `core.checkpoints` and
`assessment.checkpoint_deliveries` on that deployment:

| Measure | Value |
|---|---|
| Non-lease tool calls failed, 02:15 to 02:30 | 0 of 695 |
| Same, 02:30 to 02:45 / 02:45 to 03:00 / 03:00 to 03:14 | 18 of 184 / 26 of 70 / 15 of 83 |
| Check-ins (`process_agent_update`, `sync_state`), 02:30 to 03:30 | 22, of which 15 failed |
| Checkpoints recorded in that hour by assessment status | 7 `completed`, 16 `started` |
| Checkpoints left `started` in the other seven days | 3 |

Three things follow.

1. **Acceptance mostly worked; assessment is what died.** Most failed check-ins had a checkpoint
   committed and then ran into the 60 s handler limit. The cancellation left the delivery row at
   `started`, which Python never retries, and a replay with the same key returns the receipt with
   the assessment "not repeated". Those check-ins are recorded and will never be assessed. A minority
   failed before any checkpoint existed.
2. **The BEAM lease plane failed too.** It uses the same PostgreSQL, and its own log shows
   connection errors and failed acquires in the same hour. The audit table could not have shown
   this: its lease rows are copied from events already committed, so it records no failed lease
   request. The outage is therefore no evidence that BEAM coped better.
3. **What would have helped is a store that does not need the stalled database, and a retry that
   holds the report.** Python's ledger keeps digests, not the request, so it cannot re-run an
   abandoned assessment even if it wanted to. Something has to hold the payload until the result
   exists.

The Python connection fault is being repaired separately (#3639). That repair shortens such an
outage; it does not change the three points above.

## 3. What the code does today

Read at `0a9280513`. Paths are repository-relative.

- **One handler, two names.** `sync_state` is an alias of `process_agent_update`
  (`src/mcp_handlers/tool_stability.py`). Agents reach it at the Python server only; no BEAM service
  sits in front of the socket.
- **An acceptance ledger exists, inside the request.** Migration 081: `core.checkpoints` with
  `UNIQUE (identity_id, idempotency_key_digest)` and `UNIQUE (identity_id, seq)`.
  `accept_before_assessment` (`src/services/checkpoint_service.py`) commits the checkpoint after
  identity resolution, admission and the per-agent lock, and before the assessment.
- **A retry key exists.** `ProcessAgentUpdateParams.idempotency_key`: identical content with the
  same key returns the original checkpoint without repeating the assessment; changed content
  conflicts. With the same identity, key and content there is never a second checkpoint. Pause,
  archive and loop checks run before the ledger lookup, so a replay can be refused even though its
  checkpoint exists. `lookup_checkpoint` (`src/db/mixins/checkpoint.py`) has no caller.
- **A reply with no verdict exists.** `checkpoint_recorded_response`, for a server with no assessor.
- **The REST entry is not the MCP path.** `POST /v1/tools/call` with `process_agent_update` goes to
  a direct handler that skips the parameter-validation and rate-limit steps. It returns HTTP 200
  with an outer `success: true` for any handler result, including `LOCK_TIMEOUT`,
  `CHECKPOINT_UNCONFIRMED`, `REGISTRY_UNAVAILABLE`, the handler timeout, and identity refusals
  caused by a database failure. Several refusals have no stable code.
- **Some identity proof exists only while the request is open:** the kernel-attested `peer_pid`,
  session headers, the bearer and per-agent grant, and the flag recording that the server injected
  the session id. Re-posting stored arguments loses that flag, so an injected session id would read
  as caller-asserted. Substrate-anchored agents are refused over HTTP without `peer_pid`
  (`src/mcp_handlers/identity/resolution.py`); on the reference deployment they produced more than
  half of a day's checkpoints.
- **No BEAM component keeps a queue on local disk.** Every durable queue under `elixir/` is a
  PostgreSQL table. A comment in `elixir/lease_plane/lib/unitares_lease_plane/repo/messaging.ex`
  records that oldest-first forwarding once let 2,199 failing rows block the audit forwarder for 11
  days.
- **The plugin's automatic check-ins** post `process_agent_update` to `/v1/tools/call` with
  `client_session_id`, once, with no queue.

## 4. Design

### 4.1 Division of work

| Concern | Owner |
|---|---|
| Hold the report durably until a result exists or it is explicitly settled | **BEAM intake** |
| Keep one identity's reports in order; drive retries | **BEAM intake** |
| Decide who the caller is; write gate; pause and lifecycle refusals | **Python** |
| Checkpoint ledger, sequence numbers, assessment, EISV, reply content | **Python** |

The intake makes no identity or authorization decision and holds no identity state. Python stays
the owner of every row it owns today. Three additions on the Python side are needed for the intake
to do its job; none moves ownership, and each is listed with the stage that needs it:

- **(P1) Receipt lookup.** A read that takes an authenticated identity, a key and the report's
  content, and returns the checkpoint receipt with its assessment status only when the stored
  content digest matches, without passing the admission gates. A key that exists with different
  content is reported as a conflict, never as a receipt. It wires the
  existing `lookup_checkpoint`. *Stage 0.*
- **(P2) Machine-readable outcomes.** Every check-in refusal and failure carries a stable code, and
  the REST reply distinguishes a dependency failure from a deliberate refusal. *Stage 0.*
- **(P3) Finishing an abandoned assessment.** A safe way to complete a checkpoint whose delivery is
  stuck at `started`, given its payload again. The state write is not idempotent today, so this
  needs its own design and review. Until it exists the receipt promises "received", not "result
  pending". *Stage 2.*

### 4.2 Where it lives

A supervised subtree inside the existing `elixir/lease_plane` application, off unless
`UNITARES_CHECKIN_INTAKE=1`. It starts after the application has started, so a journal that fails
to open cannot fail the lease plane's boot. It is `restart: :temporary` under its own supervisor,
so exhausting its restart budget stops the intake and leaves the lease plane's budget untouched. A
stopped intake stays stopped until restarted, so the lease plane's authenticated health route
reports intake state and the age of the oldest pending item. Queued bytes and concurrent deliveries
are capped, because a shared node isolates restarts, not memory.

### 4.3 The journal

The first durable store is a **local append-only journal**, synced before the acknowledgement.
PostgreSQL cannot be the first store: surviving its stall is the point. This adds no database
instance or migration layer.

- OTP `:disk_log`, `halt` type, one owner process. Appends are followed by an explicit `sync`
  (group commit); only a successful sync is acknowledged. On macOS OTP syncs with a write barrier,
  which covers a process or operating-system crash and not a power loss. That limit is stated in the
  receipt contract.
- Directory mode 0700, files 0600, set by the owner on every file it creates, including the
  temporary file `:disk_log` writes during repair.
- Records: an accepted item (intake id, effective key, queue key, arrival ordinal, received-at UTC,
  content digest, payload) and a settlement (delivered with checkpoint id, refused with code,
  parked with reason).
- Opening a log that reports repaired or discarded bytes raises an alarm and keeps the damaged file;
  it is never treated as a clean start.
- The journal is bounded, with headroom reserved for settlements. At the bound new items are
  refused with an explicit "intake full". Compaction is done by the owner process, which pauses
  appends, writes and syncs the replacement, and renames it into place.

### 4.4 Keys, order, retries

- **One effective key per report, fixed before the first attempt.** The caller's
  `idempotency_key` when present, otherwise one the intake generates. Every attempt on every path
  uses it. The intake never replaces a caller's key. A generated key protects retries made by the
  intake, after it has stored the report. It cannot protect a caller that sent no key, lost the
  intake's acknowledgement and sends the report again: that second send is a new report, as it is
  today. Callers that need that protection send their own key, and the plugin's automatic
  check-ins will (stage 3).
- **Order.** Items carry a global arrival ordinal. Delivery is serialized per queue key, which in
  stage 0 is the identity the load generator assigns and in stage 2 is the identity Python resolved
  at hand-off. Once an identity has a pending item, later reports for it queue behind that item
  instead of going straight through. Order is checked against checkpoint `seq` per identity.
- **Outcome classification is an allowlist on the inner reply, never on HTTP status or the outer
  `success`.** *Delivered:* a checkpoint receipt is present. *Final:* a short list of named codes
  (key conflict, malformed request). *Retry with the same key:* named dependency codes, the handler
  timeout, HTTP 5xx, transport failure. *Anything else is parked*, with the reply kept, and counts
  as a failure of the drill that produced it. P2 exists to shrink the "anything else" set.
- **Before recording a refusal, ask.** After any refusal or ambiguous reply the forwarder calls P1
  for the effective key and content. If a checkpoint with matching content exists, the item is
  delivered, whatever the refusal said. A key conflict stays a refusal.
- **Limits.** Capped exponential backoff with jitter, a retry ceiling after which the item is
  parked and the next proceeds, a global cap on concurrent deliveries so a recovering database is
  not hit by every queue at once, and an HTTP timeout above Python's 60 s handler limit.
- **Assessment status is tracked separately from acceptance.** "Accepted, not assessed" is its own
  settled state, reported as such, until P3 exists.

### 4.5 What the agent is told (stage 2)

When the assessment completes in time, today's reply. When it does not, a receipt that says exactly
three things: the report is stored; identity and admission checks may still refuse it; no verdict,
risk score or `prediction_id` exists yet. Compared with today the agent gains a report that is
held and retried without its help. It gives up, for that report, an immediate refusal, the
`prediction_id` that `record_result` binds to, and assessment at the time of the report: a late
item is assessed when delivered, and several late items are assessed close together. Those costs
are stated in the stage 2 proposal with the measured numbers.

## 5. Stages

| Stage | What runs | Effect on agents | Authorised |
|---|---|---|---|
| **0. Build and drill** | The journal, endpoint and forwarder (§4.2 to §4.4), P1 and P2, all off by default. Drills against a test Python server, the test database and a separate Redis, with a fault proxy in front of the database that stalls and drops connections. A load generator owns the ground truth: which identity sent which payload in which order. | None | Yes (§1) |
| **1. Observe real traffic** | With a second flag, Python sends the intake a notice when a check-in arrives and another with its outcome (checkpoint id, identity, `seq`), fire-and-forget and counted when dropped. The journal records them; nothing is delivered. | None: Python's path and reply are unchanged | Yes (§1) |
| **2. Hold and retry real check-ins** | Python hands each check-in to the intake before its first database wait, carrying a delivery grant (§7.2), and answers with a receipt when the assessment does not finish within a set deadline. Needs P3 for "result pending". | Receipt instead of an error | **No. Operator, with stage 0 and 1 results** |
| **3. Callers that post to the intake directly** | The plugin's automatic check-ins post to the intake; Python verifies identity at delivery. | Automatic check-ins survive a Python restart | **No. Operator, after stage 2** |

**How stage 1 is switched on.** Two flags, one on each side. `UNITARES_CHECKIN_INTAKE=observe`
starts a journal and an observer on the lease plane, with no forwarder and the submit route closed,
so that tree cannot deliver. Its files are in an `observe` directory the delivering intake never
opens. `UNITARES_CHECKIN_INTAKE_NOTICES=1` makes Python send the notices. A notice holds the report's
size and no text, session id or agent id; the journal stores that many empty bytes, so it grows as it
would with the reports. The identity in an outcome is the database's identity number. Counts are
under `checkin_intake.observed` on the authenticated `/v1/health`, and in one file per run; the
observer's module documentation says what each does and does not mean. The arrival notice is sent
when the tool call reaches the server, before its identity is resolved, because a stalled database
holds a check-in there first. The server's own heartbeats are not tool calls and are not seen.

**Before the counts are used.** Compare the accepted check-ins with the checkpoints the ledger
recorded over the same time. Notices lost with a stopped process, or never acknowledged because the
address or the token is wrong, appear in no count on the lease plane; the second also logs a warning
on the Python side.

**What stage 1 does and does not show.** It shows report sizes and arrival rate, notice loss, how
often check-ins of one identity overlap, and how long callers wait, on real traffic. The rate and an
outage length size the journal's bound; the observing journal's own size does not, since outcomes
clear it. It does not test delivery, retry or attribution: Python supplies both sides
of that comparison. Loss, duplication and attribution rest on the stage 0 drills, and the stage 2
proposal says so.

**Who stage 2 would not cover.** An agent's own `sync_state` call travels over its MCP connection
to Python; if Python is down, no intake can answer it. An agent with no verified session binding in
Redis cannot be identified while the database is stalled, and new agents cannot onboard.
Substrate-anchored agents cannot have a stored report delivered over HTTP at all; covering them
needs the grant to carry their proof, which is part of §7.2.

### Exit checks for stages 0 and 1

Each is a test that runs. Results go to the operator with the stage 2 proposal.

1. **No loss.** Across every drill, each acknowledged item ends with exactly one checkpoint, or
   with a refusal the load generator expected. Parked items and unexpected refusals fail the drill.
2. **No duplicate.** For each payload the load generator sent, at most one checkpoint exists across
   all identities, including after a lost delivery acknowledgement from Python, a replay after
   settlement, a caller retry that carries its own key, and a restart at each commit boundary.
3. **No misattribution.** Each checkpoint's identity equals the identity the load generator used
   for that payload. The drills include two sessions for one identity and a session rebound between
   attempts.
4. **Order.** Per identity, checkpoint `seq` order equals arrival-ordinal order, including when
   reports arrive on two sessions.
5. **Isolation.** Killing intake processes, filling the journal and failing its open each leave
   lease-plane routes answering and the health route reporting the intake's state.
6. **One switch.** With the flags off, no intake process runs, no journal is written, and Python
   makes no outbound intake call and returns the same reply as before. Switching off with a
   non-empty journal means: stop accepting, deliver or export what is held, then stop.
7. **Outcome table.** Every reply code a check-in can return appears in a drill with its expected
   classification.

## 6. What this cut carries and does not carry

Not carried, recorded so they are not re-attached later:

- **The reduced-scope gate's measurement windows.** Its build restriction covers "the reduced
  scope", the dialectic slice, and its windows keep running for that slice.
- **Any latency target.** Retired as a Wave 3 decision axis on 2026-06-24 and in the V0.4
  resolution.
- **A fresh justification for BEAM.** The commitment is the premise (handler-dispatch RFC, V0.5).

Carried:

- **Criterion 8's boundary.** V0.6 reopens the identity state-ownership review for any design that
  gives BEAM identity authority "or treats copied attestation as authority". The delivery grant
  (§7.2) is therefore issued and verified by Python only, bound to one identity, one content digest
  and an expiry; BEAM carries it and cannot mint or read it.
- **The roadmap's standing rules** from V0.4: a rollback procedure per surface (exit check 6), and
  stop sign #4, more than one distinct workaround pattern at the BEAM and Python boundary halts the
  work.
- **Correctness.** The seven exit checks, review at the repository's normal tier, and the
  operator's decision before stage 2.

## 7. Stage 2 design items

Build work for the stage 2 proposal, with the default each starts from:

1. **Assessment time.** Default: assess at delivery, record received-at beside it, and mark the
   result as late. No EISV input changes. Support for an observed-at time is a separate question.
2. **The delivery grant.** Issued by Python at the open request, verifiable later without the
   database, preserving the original proof origin (including the injected-session flag and
   substrate proof). Its expiry must outlast an outage; an expired grant is a parked item, not a
   silent loss.
3. **P3, finishing an abandoned assessment.**
4. **The receipt deadline** and where a pending result is read (P1 is the starting point; the
   checkpoint stores no verdict today).
5. **Journal bound and retention,** sized from stage 1.

## 8. Changes from the first draft (2026-12-24 review)

- §2 rewritten: the lease plane also failed; most failed check-ins were accepted and never
  assessed. The first draft said the audit table showed no failed lease calls and that failed
  check-ins left no record. Both were wrong.
- P1, P2 and P3 added. The first draft said Python was unchanged.
- Retry classification moved from HTTP status to an allowlist on the inner reply, with a lookup
  before any refusal is recorded.
- The intake no longer replaces a caller's `idempotency_key`.
- Stage 1 renamed and narrowed to what it can show; arrival and outcome notices replace a single
  accepted-only notice.
- Stage 2 hands off before the first database wait instead of after authentication, and lists who
  it would not cover.
- Drills use a fault proxy instead of stopping the shared PostgreSQL.
- Exit checks rewritten against load-generator ground truth; "byte-identical" replaced; rollback
  with a non-empty journal defined.
- The first draft's "stage 2 cannot be proposed without an answer" on assessment time is replaced
  by a default.
