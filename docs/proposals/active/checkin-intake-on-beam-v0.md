# Check-in intake on BEAM (v0): the cut that moves first

**Status:** **APPROVED by the operator on 2026-12-24** (§1). The approval covers this plan change
and the build of a version that runs alongside Python without affecting agents (§5, stages 0 and 1).
It does **not** cover routing real check-ins through the intake: stage 2 returns to the operator with
the stage 0 and stage 1 results. Nothing in this document is built yet.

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

## 2. Why now

On 2026-12-24, between about 02:30 and 03:29 UTC, the reference deployment's host ran at a load
average of 165 to 300 on 16 cores. PostgreSQL connection attempts stalled intermittently for up to
20 seconds. The Python server cancelled each attempt at its 5 s and 10 s limits and started over, so
it held zero connections and check-ins failed: 18 of 184 non-lease tool calls failed in 02:30 to
02:45, and 15 of 83 in 03:00 to 03:14, against 0 of 695 in the quarter hour before. The audit table
shows no failed lease-plane calls in the same window.

The Python fault is repaired separately (#3639: a shared background connect, longer attempt limit,
degraded health). What that repair cannot change is the shape of the path: a check-in is accepted
only after identity resolution, an advisory lock and a checkpoint transaction, all on the same
database, inside the request. When that database stalls, the agent's report is refused and lost
unless the agent retries.

**What this evidence does and does not show.** It shows that the check-in path fails closed on a
database stall and that the BEAM lease plane kept answering through the same stall. It does not show
that a BEAM intake would have prevented the outage: the lease plane uses the same PostgreSQL, and
its calls in that window were few. The case for the cut is the path's shape, not a measured
comparison.

## 3. What the code does today

Read at `0a9280513`. Paths are repository-relative.

- **One handler, two names.** `sync_state` is an alias of `process_agent_update`
  (`src/mcp_handlers/tool_stability.py`). Agents reach it at the Python server only; no BEAM service
  sits in front of the socket.
- **An acceptance ledger already exists, inside the request.** Migration 081 adds
  `core.checkpoints` with `UNIQUE (identity_id, idempotency_key_digest)` and
  `UNIQUE (identity_id, seq)`. `accept_before_assessment`
  (`src/services/checkpoint_service.py`) commits the checkpoint before the assessment runs. It runs
  after identity resolution, admission and the per-agent lock. It stores digests and a scrubbed
  excerpt, not the request, so a check-in cannot be re-run from it.
- **A retry key already exists.** `ProcessAgentUpdateParams.idempotency_key`
  (`src/mcp_handlers/schemas/core.py`): identical content with the same key returns the original
  checkpoint without repeating the assessment; changed content conflicts. Without a key every call
  is a new record.
- **A reply with no verdict already exists.** `checkpoint_recorded_response` returns the checkpoint
  receipt and no verdict, risk or policy action, for a server running with no assessor.
- **Some identity proof exists only while the request is open**: the kernel-attested `peer_pid` on
  the Unix socket, the session headers, the bearer and per-agent grant, and the flag recording that
  the server injected the session id. `client_session_id` and `continuity_token` travel in the
  arguments and act as credentials.
- **No BEAM component keeps a queue on local disk.** Every durable queue under `elixir/` is a
  PostgreSQL table. The one outbox forwarder (`audit_outbox_forwarder.ex`) copies PostgreSQL to
  PostgreSQL; its comment records that strict ordering once let 2,199 stuck rows block forwarding
  for 11 days.
- **A BEAM check-in client exists.** Sentinel's `governance_checkin.ex` posts
  `process_agent_update` to `POST /v1/tools/call` with `client_session_id`. It neither queues nor
  retries.

## 4. Design

### 4.1 Division of work

| Concern | Owner |
|---|---|
| Receive, store durably, acknowledge | **BEAM intake** |
| Keep one agent's check-ins in arrival order; retry delivery | **BEAM intake** |
| Decide who the caller is; write gate; pause and lifecycle refusals | **Python**, unchanged |
| Checkpoint ledger, sequence numbers, assessment, EISV, reply content | **Python**, unchanged |

The intake makes no identity or authorization decision and holds no copy of identity state. It
delivers each item to Python through the existing REST entry, and Python applies every check it
applies today. That keeps this cut outside the handler-dispatch RFC's criterion 8: no identity
surface changes owner.

### 4.2 Where it lives

A supervised subtree inside the existing `elixir/lease_plane` application, started only when
`UNITARES_CHECKIN_INTAKE=1`. The lease plane already has the HTTP listener, bearer auth, launchd
job, deploy path and CI job. The subtree is started `restart: :temporary` under its own supervisor,
so an intake fault that exhausts its restart budget stops the intake and cannot stop the lease
plane.

### 4.3 The journal

The intake's first durable store is a **local append-only journal file**, synced to disk before the
acknowledgement is sent. PostgreSQL cannot be the first store: surviving a PostgreSQL stall is the
point. The journal uses OTP's `:disk_log` (no new dependency), mode 0600, under the lease plane's
state directory.

- One record per accepted item: intake id, agent key, per-key sequence, received-at time (UTC),
  content digest, and the delivery payload.
- A second record marks each item delivered, refused or parked. Recovery at boot replays the
  journal and rebuilds the in-memory queues; compaction rewrites the file without settled items.
- Stage 1 journals carry digests only (§5), so no credential or report text is written to disk
  before stage 2. What stage 2 writes, how long it is kept and how it is scrubbed is an open
  question (§7.2), settled before stage 2 is proposed.
- The journal is bounded. At the bound the intake refuses new items with an explicit
  "intake full" answer; it never drops an accepted item silently.

### 4.4 Ordering, retries, duplicates

- **Order.** One lightweight process per agent key (Registry plus DynamicSupervisor, the pattern
  `dialectic_liveness` uses) delivers that key's items one at a time in journal order. Keys do not
  block each other, so the head-of-line failure recorded for the audit forwarder is confined to one
  agent.
- **Retry.** Transport failures, timeouts and 5xx answers are retried with capped exponential
  backoff and jitter. A refusal Python gives on purpose (identity, pause, archived, key conflict) is
  final: the item is marked refused with Python's reason and the next item proceeds.
- **Duplicates.** The intake id is sent as the check-in's `idempotency_key`. A delivery whose
  acknowledgement was lost is therefore retried safely: Python's ledger returns the original
  checkpoint. The intake itself refuses a second submission of an id it already holds unless the
  content digest matches.
- **Ambiguous outcomes.** Python documents an assessment left at `started` as crash-ambiguous and
  never retried automatically. The intake does not change that: a replay recovers the checkpoint,
  and whether its assessment completed is reported as Python reports it.

### 4.5 What the agent is told

When the assessment completes in time, the reply is today's reply. When it cannot, the agent gets a
receipt: the intake id, "received, result pending", and where to read the result later. That
receipt carries no verdict, risk score or `prediction_id`, because none has been computed. This
removes nothing agents sense today: in the same situation they currently get an error and no
record.

## 5. Stages

| Stage | What runs | Effect on agents | Authorised |
|---|---|---|---|
| **0. Build and drill** | Journal, intake endpoint, per-key forwarder, flag off. Drills run against a test Python server and the test database: stop PostgreSQL mid-run, stop Python mid-run, kill the intake mid-write, restart each. | None | Yes (§1) |
| **1. Alongside** | With a second flag on, Python sends the intake a digest-only notice of each check-in it accepts (fire-and-forget, bounded, failure ignored). A comparator reconciles the journal against `core.checkpoints` per identity: missing, extra, out of order, wrong identity. | None: Python's path and reply are unchanged | Yes (§1) |
| **2. Cover the database stall** | Python authenticates from the open request, hands the check-in to the intake, and answers "received, result pending" when the assessment cannot finish. | Receipt instead of an error during a stall | **No. Operator, with stage 0 and 1 results** |
| **3. Cover a Python stop** | Clients that can post to the intake directly (the plugin's automatic check-ins) do so; Python verifies identity at delivery. | Automatic check-ins survive a Python restart | **No. Operator, after stage 2** |

**Limit, stated plainly.** An agent's own `sync_state` call travels over its MCP connection to the
Python server. If Python is down, that connection is down, and no intake behind it can answer.
Stage 2 therefore covers a stalled database with Python up, which is what happened on 2026-12-24.
Covering a stopped Python (stage 3) is possible only for callers that post to the intake directly,
and only with proof that can be checked later; `peer_pid` attestation cannot be.

### Exit checks for stages 0 and 1

Each is a test or a query that runs, with its result attached to the stage 2 proposal:

1. **No loss.** Every item acknowledged by the intake is delivered or carries an explicit refused
   or parked record, across each drill in stage 0.
2. **No duplicate.** No drill produces two checkpoints for one intake id.
3. **No misattribution.** Every delivered item's checkpoint belongs to the identity Python resolved
   for that item's credentials; the stage 1 comparator reports zero wrong-identity rows.
4. **Order.** For each agent key, checkpoint `seq` order matches journal order.
5. **Isolation.** Killing the intake subtree repeatedly leaves lease-plane routes answering.
6. **One switch.** With both flags off, no intake process runs, no journal is written, and
   Python's check-in path is byte-identical to the path before this work.

## 6. Conditions this cut does not carry

Recorded so they are not re-attached later:

- **The reduced-scope gate's measurement windows.** They measure dialectic sweep collisions and
  answer a question about the dialectic slice. They keep running for that slice.
- **Any latency target.** Latency was retired as a Wave 3 decision axis on 2026-06-24 and again in
  the V0.4 resolution.
- **Criterion 8, the identity state-ownership review.** No identity surface moves (§4.1). A later
  design that gives the intake any identity authority reopens it.
- **A fresh justification for BEAM.** The commitment is the premise (handler-dispatch RFC, V0.5,
  "On resuming").

What stays owed is correctness: the six exit checks, review of the code at the repository's normal
tier, and the operator's decision before stage 2.

## 7. Open questions

1. **Assessment time for a late delivery.** A check-in delivered after a stall is assessed when it
   arrives, not when it was reported. Whether Python should accept an observed-at time, and what
   that does to time-dependent state, touches EISV inputs and is not decided here. Stage 2 cannot be
   proposed without an answer.
2. **What the stage 2 journal holds.** Delivering a real check-in later needs its text and a
   credential. Options are the session credential as sent, or a short-lived delivery grant Python
   issues when it authenticates the open request. The second keeps reusable credentials off disk and
   is preferred; it needs a Python design.
3. **Where a pending result is read.** `lookup_checkpoint` exists with no caller. Whether the
   receipt points at it, or at a new read, is decided with stage 2.
4. **Journal bound and retention.** Sized from stage 1 volumes.
5. **Comparator home.** A query run on demand, or a periodic worker. Stage 1 starts with a script.
