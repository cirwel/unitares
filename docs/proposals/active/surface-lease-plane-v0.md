# Proposal: Surface Lease Plane v0 (Elixir/OTP coordination kernel)

**Status:** Built (partial): the lease service, API, schema, clients and
advisory mode are built, and `resident` is the one surface kind promoted to
enforcement. Open: promoting other kinds, deprecating a kind safely, and the
other items below.

"Built" means merged and present in this repository (PRs #305, #322, #328, #330
and #476 are merged). It does not say what an install has deployed or switched
on.

- **What is true now:**
  [Surface Lease Plane Reference](../../operations/lease-plane-reference.md).
  It replaces the contract sections of this document.
- **Operating it:**
  [operator runbook](../../operations/lease-plane-operator-runbook.md).
- **The full original design**, with its reasoning and review record:

  ```bash
  git show dc37bf781:docs/proposals/active/surface-lease-plane-v0.md
  ```

This file keeps two things: what is still open, and where each original section
now lives. Code, tests and migrations cite those section numbers.

## Open items

"RFC amendment" means a reviewed change to this file and the reference. "Not
stated" means the original names no decider or trigger; it is not permission to
choose one silently.

### Promotion to enforcement

| Item | Gate, trigger or condition | Who decides |
|---|---|---|
| **Promote `dialectic`** (section 6.2). Next in the planned order: lowest external blast radius, and manual fallbacks exist | All six section 6.1 criteria pass for `dialectic` on its own evidence. Criteria 5 and 6 do not apply. See the next item for criterion 4 | Operator, as a separate decision |
| **Confirm what counts as proof that enforcement would have prevented a real bug** (sections 6.1, 9) | Criterion 4 gives a working rule: a blocked caller's session joined to a knowledge-graph entry within one hour that describes the collision. The checklist still deferred the final decision. Trigger: the conflict log holds real `dialectic` entries. No closing decision was found | Not stated |
| **Promote `file`** (section 6.2). Last in the planned order: highest blast radius | All six criteria pass, which needs the two items below, and every code-edit caller path is integrated first | Operator, as a separate decision |
| **Make criterion 5 measurable for `file`, `capture`, `td`** (section 6.1) | Write-class audit events (`tool_name` `write.*`) must carry a canonical `surface_id` in the payload. Nothing in the repository emits them. This must land before any write-heavy kind is promoted; until then the evaluator returns `NOT_YET_EVALUABLE`, which blocks promotion. The evaluator must also count acquires from `lease_plane_events`, as section 7.6 requires: it reads the forwarded copies in `audit.tool_usage`, so a forwarding backlog understates coverage | Not stated |
| **Build criterion 6** (section 6.1) | Needs an observation table (`lease_plane.mtime_observations` or `bypass_observations`) and the SQL that reconciles it with lease windows. Neither exists, so `file`, `capture` and `td` cannot be promoted | Not stated |
| **Does the boundary-cost ratio still bind?** (section 8.3) | The original required the count of old bugs prevented to compare favourably with new bugs caused by the Python/Elixir boundary. No criterion measures it, and `resident` was promoted without a recorded ratio | Not stated |
| **Criterion 2 measures nothing** (section 6.1) | The decision was at least 99.5% uptime over the window. The evaluator counts `lease_plane_down` and `service_down` events, which nothing in the repository writes, so it always passes | Not stated |
| **Document the outage hazard** (section 7.7) | The runbook had to cover it before any kind reached enforcement. `resident` was promoted while the runbook's "Common operations" and "When things go wrong" were marked TBD, and they still are | Overdue; no waiver found |
| **Per-kind conflict behaviour** (section 7.3.1) | A `conflict_default` setting (`abort`, `wait_with_deadline=<N>ms`, `handoff_offer`), set when a kind is promoted. Not built; every kind aborts. `dialectic` at 2 s was anticipated, not committed. `file`, `resident` and `capture` stay `abort`. `td` is undecided | At promotion |
| **Bounded queueing, and per-call wait with a deadline** (section 7.3.1) | Deferred to v1. Trigger: real telemetry showing that abort plus the per-kind setting is not enough | Not stated |

### Deprecating a surface kind

| Item | Gate, trigger or condition | Who decides |
|---|---|---|
| **First production deprecation** (sections 7.11, 9) | Blocked until the 30-day drain procedure has had an independent review. No record of one was found, and no kind has been marked | Operator runs it; the review must come first |
| **Stop new acquires on a marked kind** (section 7.11.2) | Decided but not built: acquire should return `permission_denied` with reason `surface_kind_deprecated` from the moment of marking, in both the router and the SDK, fed by a deprecated-kind list on the health route. Block acquire only: leases already held must keep renewing and releasing normally until the sweep | Decided; needs building |
| **Reject the scheme in storage at finalize** (section 7.11.2) | Decided but not built: the grammar CHECK change must land in the same operator session as the sweep, so there is no gap. The tool only records that finalize ran. Settle the order before the first deprecation: `OPERATOR_NOTE 1` puts the CHECK change before the sweep, but the phase table puts it after. By reasoning, not by a test, a CHECK added first would make the sweep's own release UPDATE fail, and a validated CHECK would also fail on old released rows of that kind, which stay in the table | Decided; needs building |
| **Nightly lint and automatic pause during the drain** (sections 7.11.2, 7.11.8) | Decided but not built: the doctor lint runs nightly from the day after marking, and a hit alerts the operator and pauses the deprecation. Nothing schedules the lint, and the tool does not consult it | Decided; needs building |
| **One alarm per sweep** (section 7.11.5) | Decided but not met: each swept lease also writes a `forced` event, so by code reading a sweep raises one high alarm per lease plus the summary | Decided; needs a fix |
| **Smaller gaps in the tool** (section 7.11) | `agent` has no row in `surface_kind_catalog`, so it cannot be marked. The drain period is stored but not checked. The secrets-file parser misses `export` lines | Not stated |

### Substrate state

| Item | Gate, trigger or condition | Who decides |
|---|---|---|
| **Which source is authoritative for resident observations** (sections 7.13.4, 7.13.6) | Until a resident's flip, `audit.events` `eisv_sync` rows are authoritative and `substrate_state` is observational. The flip needed at least 7 days of sustained operation after the canary, one resident at a time. Call sites were to go only after every resident had flipped and `AUDIT_EISV_SYNC_ENABLED_RESIDENTS` stayed empty across two operator validation cycles. That path has no live writer: the Steward loop was retired, `log_eisv_sync` was removed from the server, and nothing here reads that variable. The SDK still describes its writes as observational. The item must be closed or restated | Operator, or an RFC amendment |
| **Canary expansion criterion** (section 7.13.4), never shown as met. All must hold over a 7-day window the operator selects | (1) At least 6.5 of 7 days have at least one row per 300 s interval, except reboots under 6 h or planned maintenance the operator names at the time. (2) The standard deviation of `eisv_mapped` V is at least 0.005 over the window **and** in every rolling 24 h sub-window. (3) No `auto_attest` row for that resident has `decision='pause'` and `void_active=true`. (4) Infrastructure pauses are exempt, but the operator must classify each one when it happens, in a structured log, and an ambiguous classification blocks expansion until resolved. Each resident is a separate decision with its own dual-run window. As written it needs `eisv_sync` history, which nothing writes now | Operator |
| **Remove the class-aware void threshold** (section 7.13.6) | Sunset: it shall be removed once **all** residents emit `substrate_state` through the lease plane **and** no resident remains in the `monitor_decision` pipeline. Neither is met. Keeping it for good would treat the threshold as the fault, when the fault was the routing | Condition-based |
| **Take residents out of the check-in and `monitor_decision` path** (sections 7.13.1, 7.13.3) | Decided, not done: residents were to stop writing `core.agent_state` once their port landed, leaving that table to other agents. They still check in. The void-threshold sunset above depends on this | Decided; needs building |
| **Derived statistics** (section 7.13.1.1) | Whether a figure such as "my p99 error rate over the last hour" is an observation or a self-summary is left open on purpose. Trigger: an incident caused by a wrong classification; then amend the test | RFC amendment after the incident |
| **What counts as an automated decision class** (section 7.13.1.1) | No precise rubric; a reviewer judges. Candidate wording: automated if and only if the code path can act without a human acknowledgement in the same loop iteration. Trigger: a real ambiguous case | Reviewer until then |
| **Enforce more of the JSON shape** (section 7.13.7, Q2) | `sensor.status` is now enforced. The default is to enforce nothing more, because requiring E, I, S and V would exclude other sensors; the cost is that a malformed payload shows up only in reader tooling. No trigger stated | Not stated |
| **Dual writes in one transaction** (section 7.13.7, Q4) | Wrap both writes with rollback, or accept drift of up to one cycle and let the operator detect it. Moot for the retired loop; returns if any resident dual-writes again | Not stated |
| **Alarm on degraded sensors** (section 7.13.1.2) | Described as future tooling. Nothing in the repository reads `sensor.status` | Not stated |

### Limits, retention and monitoring

| Item | Gate, trigger or condition | Who decides |
|---|---|---|
| **Retention** (sections 7.2.6, 7.6) | The design pruned leases 30 days after `released_at`, and events 30 days after `forwarded_at` (configurable), so an event that is not yet forwarded must never be pruned. No pruning exists. Lease-plane code must never prune `audit.tool_usage`. The design relied on that table to keep the history, but its old months are now exported to files and dropped (`scripts/ops/archive-audit-partitions.py`), so check that again before pruning events. The forced-release check in `src/http_routes/findings.py` assumes the lease row is never deleted, so change it before pruning leases | Undecided |
| **Alert on many leases per holder** (section 7.2.5) | Designed at 100 concurrent leases, tunable. Not built | Decided; needs building |
| **Per-holder rate limit** (section 7.2.5) | Deferred to v1. Trigger: telemetry showing real holders routinely above 100 concurrent leases | Not stated |
| **Alarms on the event backlog and reaper lag** (sections 7.4, 7.6) | Designed at more than 10,000 unforwarded events or one older than 1 h, and at any lease more than 60 s past expiry and still open. Not built. A lease with `effect_fence` set must be excluded from the second | Decided; needs building |
| **Health alarms** (sections 7.7, 9) | A Sentinel check for more than 5 minutes unreachable, and rules `lease_plane.unreachable`, `.auth_drift`, `.db_degraded` and `.slow`. None exists. A synthetic acquire job covers part of this. Acquire success per kind is also unalarmed | Not stated |
| **Heartbeat timing on the Mac path** (section 7.5) | The 90 s TTL and 25 s heartbeat were provisional and unmeasured, and no code uses them. Before a Mac-resident `remote_heartbeat` surface is enforced, derive its TTL from at least 7 days of real gaps (p99 times 1.5) | At promotion |
| **TTL for `local_beam` surfaces** (sections 4.4.2, 7.4) | Decided: a 30 s default renewed every 10 s, so a dead holder blocks a surface for at most 60 s. No default was built, and the Sentinel cycle and `ship.sh` use 300 s, so after a plane crash a surface is normally blocked for up to about 330 s once the plane is running again, and longer if more than 100 leases expired together. Restate the bound or lower the TTLs | Not stated |
| **Truthful `advisory_mode`, and the other conflict types** (sections 4.4, 6.1) | The column was to say whether the caller was in advisory mode for that kind. The plane cannot know that and always writes true, so criteria 1, 3 and 4, which filter on it, also count traffic from an enforced kind. Make it truthful or drop the filter. `expired` and `not_holder` conflicts were also to be logged; only `held_by_other` is | Not stated |
| **Same-key retry of a rolled-back `file_write`** ([governed-effect plane](governed-effect-plane-v0.md) section 5b) | That design re-executes it, because the payload row is tombstoned. Found by reading the code, not by running it: the retry path never consults the tombstone, and replays the stored `rejected` record as 202 with `ok: true`. Fix the code or amend that design | Not stated |
| **Report discarded values on a repeat acquire** (section 4.5) | `drift_warning` was to list them. The router always returns an empty list | Not stated |
| **Malformed UUIDs on lease routes** | They are not shape-checked, so they return 503 instead of 422 | Not stated |

### Identity and authority

| Item | Gate, trigger or condition | Who decides |
|---|---|---|
| **Require proof at acquire from `process_instance` holders** (section 7.1) | Decided. The switch exists (`UNITARES_LEASE_IDENTITY_BINDING`) but defaults to `log`, which allows a failure; Compose enforces only `maintenance` and `dialectic_beam`. The decision let `substrate_earned` holders acquire on UUID alone; that exemption is not implemented, because binding ignores `holder_class` | Not stated |
| **Record who force-released** (section 7.10) | Decided: the `forced` event carries the operator's session id. Not built: the route reads only `lease_id` | Decided; needs building |
| **Validated `evidence_ref` on leases** (section 3.4) | Part of the primitive this RFC took as its specification, and still a field in [the coordination kernel](../../ontology/beam-coordination-kernel.md). It was never in this RFC's schema and is not built. No decision to drop it was found | Not stated |
| **Move `earned_status` from `provisional` to `earned`** (section 7.8) | At least 30 days of stable operation, then an explicit migration that affects new acquisitions only. The clock restarts if the plane is rebuilt on new substrate, such as a new Mac. No such migration exists, and nobody has recorded whether the gate was met | Not stated |
| **The plane's own identity** (section 7.8) | The tentative choice, a hardcoded substrate-earned UUID on its audit rows, was not built; rows carry the holder's UUID | Never resolved |
| **A `BypassAgent` class for system services** (section 7.8) | Trigger: several system-level services that genuinely need to be one class. Needs an amendment to `docs/ontology/identity.md` | Ontology amendment |
| **Restricted database role** (sections 4.4, 7.6, 7.8) | The design enforced the BEAM boundary with an INSERT-only role. None exists, and INSERT-only would break the forwarder, which updates events. Section 7.6 also gave the projection into `audit.tool_usage` to a Python drainer, to keep BEAM out of that table. It was built in BEAM instead (`AuditOutboxForwarder`), and section 7.2.8 describes it that way. A role would need a new design that covers that write | Not stated |
| **Off-host force-release** (section 7.10) | May be revisited in v1. Trigger: real incidents that justify distributing the token | Not stated |
| **Use handoff in production** (section 7.3.4) | Planned first uses: `resident:/` during a planned restart, and `dialectic:/` when a reviewer changes. The gate was the first `resident` promotion, which has happened; no production caller uses handoff yet | Not stated |

### Surface ids and canonicalization

| Item | Gate, trigger or condition | Who decides |
|---|---|---|
| **Content addressing for files** (section 7.12.4) | Needs a v1 RFC that explicitly weighs both: (a) a new scheme `file-inode://`, cleaner, but it forces a drain of `file://` and is acceptable only if the operator accepts migrating every caller first; or (b) `file:///x?canon=inode`, which keeps `file://` but makes the unique index aware of the modifier. Until then the storage CHECK must not ban `?` | v1 RFC; the operator on the cost of (a) |
| **Rename-proof ids** (section 7.9) | Content-derived ids that make renames invisible, for example inode plus ctime, or a session content hash. Deferred to v1 | Its own RFC |
| **Reject `surface_kind` in an acquire body** (sections 7.2.3, 9) | Decided as HTTP 400, chosen over silently dropping the field. The router drops it and returns 200, and a router test pins that. Build the refusal or amend the decision | Decided; needs building or an amendment |
| **Client-side checks** (sections 7.2.2, 7.2.7) | The SDK was to canonicalize the id in `status()` as well as acquire, and to check the scheme on `LeaseRecord`. Neither was built. The server canonicalizes both routes, so the risk is low | Not stated |
| **Validate and reject instead of silently canonicalizing** (section 7.12.5) | v1 may switch if silent canonicalization starts hiding caller bugs. No measured trigger is defined | Not stated |
| **`realpath` fixed at compile time** (section 7.12.1) | Trigger: the build host ever differs from the deploy host. Then detect at run time | Not stated |
| **One case-sensitivity probe for all paths** (section 7.12.1) | Trigger: a host ever mixes case-sensitive and case-insensitive filesystems | Not stated |
| **TouchDesigner `td:/`** (section 3.3) | The scheme is reserved so ids need no retrofit. No bridge exists | Not stated |

### Scope and placement

| Item | Gate, trigger or condition | Who decides |
|---|---|---|
| **Lease operations over MCP** (section 3.1) | Deferred to v1 with no trigger date. Exposing leases as an agent-facing capability also stays deferred in [the capability proposal](beam-verbs-as-contract-capabilities-v0.md) | Not stated |
| **Deferred work, each needing its own RFC** (sections 3.2, 6.3) | Per-agent runtime state in BEAM; a basin coordinator; a resident supervision tree; moving the dashboard to Phoenix LiveView; moving the broadcaster, Discord bridge and dashboard WebSocket to Phoenix PubSub. LiveView was deferred for scope, not refused. Each cites this one as the substrate-fit precedent. Dialectic session ownership, also on this list, has since been built on this node behind switches | Its own RFC |
| **Design-review dialectic with a third-party facilitator** (section 1) | This RFC is silent on it on purpose; it needs its own RFC and work item. If none existed by Phase B promotion, that counts as a sequencing failure. Promotion happened on 2026-05-20, and no item was found in the proposals index | Not stated |
| **Extract to a separate repository** | Triggers and the current decision are in [the coordination kernel](../../ontology/beam-coordination-kernel.md). By its text, trigger 1 looks met and trigger 3 partly met, but no later decision is recorded, so placement is unchanged | Recorded there |
| **Wave 3 write path** (3b/3c, handler dispatch) | Not started. The [reduced-scope gate](wave-3-reduced-scope-gate-v0.md) authorizes nothing to be built; a port needs that gate's step 5 and a new signature | Operator |
| **Expand Plexus beyond its first slice** | All the conditions under "Expansion path" in [Plexus scope](plexus-scope.md). They do not replace section 6.1. The port now also serves messages, dialectic sessions and effects, which that scope excludes; no amendment to it was found | Reviewer, per that document |

## Section map

Section numbers refer to the original document. "Open items" means the tables
above. "History only" means nothing there binds now: see the original.

Some comments in the lease-plane code cite other documents by bare number. The
governed-effect modules cite the
[governed-effect plane](governed-effect-plane-v0.md) (sections 2, 4, 5a, 5b, 6, 7
and 8), and `coordination_payloads.ex` cites the
[Wave 3 RFC](beam-wave-3-handler-dispatch.md) (6.3, 6.4, 8.4 and 14). In
`dialectic_saga.ex`, section 11 is also the Wave 3 RFC. In the SDK's `client.py`,
sections 0(B) and 14 are the Wave 3 RFC, and 6 and 7 are the governed-effect
plane.

Line numbers in citations refer to older versions of this file. Use the section
number.

| Original section | Now |
|---|---|
| 1 Problem | History only. The facilitator item is in [Scope and placement](#scope-and-placement) |
| 2 Decision, and the invariant | [What it is and what it is not](../../operations/lease-plane-reference.md#what-it-is-and-what-it-is-not) |
| 3 Scope | [What it is and what it is not](../../operations/lease-plane-reference.md#what-it-is-and-what-it-is-not) |
| 3.1 In scope | [Process, listeners and health](../../operations/lease-plane-reference.md#process-listeners-and-health); MCP exposure is in Open items |
| 3.2 Out of scope | [What it is and what it is not](../../operations/lease-plane-reference.md#what-it-is-and-what-it-is-not); [Scope and placement](#scope-and-placement) |
| 3.3 Surfaces | [Surface ids and kinds](../../operations/lease-plane-reference.md#surface-ids-and-kinds) |
| 3.4 Provenance | History only, except `evidence_ref` in [Identity and authority](#identity-and-authority) |
| 3.5 Substrate side-benefits, hot reload | [Rules for changing it](../../operations/lease-plane-reference.md#rules-for-changing-it) |
| 4 Architecture | [Process, listeners and health](../../operations/lease-plane-reference.md#process-listeners-and-health) |
| 4.1 Storage modes | [Lease lifecycle, TTL and heartbeats](../../operations/lease-plane-reference.md#lease-lifecycle-ttl-and-heartbeats) |
| 4.2 Supervision tree | [Process, listeners and health](../../operations/lease-plane-reference.md#process-listeners-and-health) |
| 4.3 Wire and auth | [Authentication](../../operations/lease-plane-reference.md#authentication); [Python client](../../operations/lease-plane-reference.md#python-client) |
| 4.4 Schema, including role holders | [Storage and audit events](../../operations/lease-plane-reference.md#storage-and-audit-events); roles in [Holders and identity](../../operations/lease-plane-reference.md#holders-and-identity) |
| 4.4.1 `release_reason` | [Release reasons](../../operations/lease-plane-reference.md#release-reasons) |
| 4.4.2 Heartbeat and renew | [Lease lifecycle, TTL and heartbeats](../../operations/lease-plane-reference.md#lease-lifecycle-ttl-and-heartbeats) |
| 4.5 Typed absence | [Envelope and error handling](../../operations/lease-plane-reference.md#envelope-and-error-handling); [Acquire](../../operations/lease-plane-reference.md#acquire) |
| 5 API surface | [HTTP API](../../operations/lease-plane-reference.md#http-api) |
| 6 Rollout | [Enforcement per surface kind](../../operations/lease-plane-reference.md#enforcement-per-surface-kind) |
| 6.1 Advisory phase and promotion gate. 6.1.1 to 6.1.6 cite its six numbered criteria | [Enforcement per surface kind](../../operations/lease-plane-reference.md#enforcement-per-surface-kind); [Promotion to enforcement](#promotion-to-enforcement) |
| 6.2 Selective enforcement | [Enforcement per surface kind](../../operations/lease-plane-reference.md#enforcement-per-surface-kind); [Promotion to enforcement](#promotion-to-enforcement) |
| 6.3 Phase C | [Scope and placement](#scope-and-placement) |
| 7 Open questions | [Open items](#open-items) |
| 7.1 Holder identity | [Holders and identity](../../operations/lease-plane-reference.md#holders-and-identity); [Identity and authority](#identity-and-authority) |
| 7.2 Surface id schema | [Surface ids and kinds](../../operations/lease-plane-reference.md#surface-ids-and-kinds) |
| 7.2.1 Scheme list | [Surface ids and kinds](../../operations/lease-plane-reference.md#surface-ids-and-kinds) |
| 7.2.2 Grammar enforcement | [Surface ids and kinds](../../operations/lease-plane-reference.md#surface-ids-and-kinds) |
| 7.2.3 Generated `surface_kind` | [Surface ids and kinds](../../operations/lease-plane-reference.md#surface-ids-and-kinds) |
| 7.2.4 `file://` canonicalization | [Canonicalization](../../operations/lease-plane-reference.md#canonicalization) |
| 7.2.5 Cardinality | [Lease rows](../../operations/lease-plane-reference.md#lease-rows); [Limits, retention and monitoring](#limits-retention-and-monitoring) |
| 7.2.6 Pruning | [Limits, retention and monitoring](#limits-retention-and-monitoring) |
| 7.2.7 Status and release normalization | [Canonicalization](../../operations/lease-plane-reference.md#canonicalization) |
| 7.2.8 Audit payload shape | [Audit events](../../operations/lease-plane-reference.md#audit-events) (payload contract) |
| 7.2.9 Adding schemes | [Rules for changing it](../../operations/lease-plane-reference.md#rules-for-changing-it) |
| 7.3 Conflict semantics | [Conflicts and retry](../../operations/lease-plane-reference.md#conflicts-and-retry) |
| 7.3.1 Default and override | [Conflicts and retry](../../operations/lease-plane-reference.md#conflicts-and-retry); [Promotion to enforcement](#promotion-to-enforcement) |
| 7.3.2 `held_by_other` shape | [Conflicts and retry](../../operations/lease-plane-reference.md#conflicts-and-retry) |
| 7.3.3 Backoff | [Conflicts and retry](../../operations/lease-plane-reference.md#conflicts-and-retry) |
| 7.3.4 Handoff opt-in | [Handoff](../../operations/lease-plane-reference.md#handoff); [Identity and authority](#identity-and-authority) |
| 7.3.5 HTTP status | [Envelope and error handling](../../operations/lease-plane-reference.md#envelope-and-error-handling) |
| 7.4 Reaper authority | [Lease lifecycle, TTL and heartbeats](../../operations/lease-plane-reference.md#lease-lifecycle-ttl-and-heartbeats) |
| 7.5 Cadence and TTL maths | [Lease lifecycle, TTL and heartbeats](../../operations/lease-plane-reference.md#lease-lifecycle-ttl-and-heartbeats); [Limits, retention and monitoring](#limits-retention-and-monitoring) |
| 7.6 Audit wire | [Audit events](../../operations/lease-plane-reference.md#audit-events) |
| 7.7 Plane is down | [Enforcement per surface kind](../../operations/lease-plane-reference.md#enforcement-per-surface-kind); [Monitoring](../../operations/lease-plane-reference.md#monitoring) |
| 7.8 The plane's identity, `earned_status` | [Lease rows](../../operations/lease-plane-reference.md#lease-rows); [Identity and authority](#identity-and-authority) |
| 7.9 Renames | [Surface ids and kinds](../../operations/lease-plane-reference.md#surface-ids-and-kinds) |
| 7.10 Force-release | [Force-release](../../operations/lease-plane-reference.md#force-release); [Identity and authority](#identity-and-authority) |
| 7.11 Deprecation | [Deprecating a surface kind](../../operations/lease-plane-reference.md#deprecating-a-surface-kind); [open work](#deprecating-a-surface-kind) |
| 7.11.1 `deprecated_schemes` | [Deprecating a surface kind](../../operations/lease-plane-reference.md#deprecating-a-surface-kind) |
| 7.11.2 Four phases | [Deprecating a surface kind](../../operations/lease-plane-reference.md#deprecating-a-surface-kind); [open work](#deprecating-a-surface-kind) |
| 7.11.3 Event vocabulary | [Deprecating a surface kind](../../operations/lease-plane-reference.md#deprecating-a-surface-kind); [Audit events](../../operations/lease-plane-reference.md#audit-events) |
| 7.11.4 Sweep predicate | [Deprecating a surface kind](../../operations/lease-plane-reference.md#deprecating-a-surface-kind) |
| 7.11.5 Sentinel batching | [Monitoring](../../operations/lease-plane-reference.md#monitoring); [open work](#deprecating-a-surface-kind) |
| 7.11.6 Changing meaning within a kind | [Canonicalization](../../operations/lease-plane-reference.md#canonicalization) |
| 7.11.7 Race at marking | [Deprecating a surface kind](../../operations/lease-plane-reference.md#deprecating-a-surface-kind). Acquires are not blocked |
| 7.11.8 Doctor lint | [Monitoring](../../operations/lease-plane-reference.md#monitoring) |
| 7.12 Canonicalization | [Canonicalization](../../operations/lease-plane-reference.md#canonicalization) |
| 7.12.0 Vocabulary | History only |
| 7.12.1 Rules by scheme | [Canonicalization](../../operations/lease-plane-reference.md#canonicalization) |
| 7.12.2 Error semantics | [Canonicalization](../../operations/lease-plane-reference.md#canonicalization) |
| 7.12.3 Symlinks and worktrees | [Canonicalization](../../operations/lease-plane-reference.md#canonicalization) |
| 7.12.4 Content addressing, and `OPERATOR_NOTE 3` on `?` | [Canonicalization](../../operations/lease-plane-reference.md#canonicalization); [Surface ids and canonicalization](#surface-ids-and-canonicalization) |
| 7.12.5 Validator on `AcquireRequest` | [Canonicalization](../../operations/lease-plane-reference.md#canonicalization); [Surface ids and canonicalization](#surface-ids-and-canonicalization) |
| 7.13 Substrate state | [Substrate state](../../operations/lease-plane-reference.md#substrate-state) |
| 7.13.1 Motivation | [Substrate state](../../operations/lease-plane-reference.md#substrate-state) |
| 7.13.1.1 Observation or disposition | [Substrate state](../../operations/lease-plane-reference.md#substrate-state) |
| 7.13.1.2 Sensor status | [Substrate state](../../operations/lease-plane-reference.md#substrate-state) |
| 7.13.2 Wire shape | [Substrate state](../../operations/lease-plane-reference.md#substrate-state) |
| 7.13.3 No pausing consumer | [Substrate state](../../operations/lease-plane-reference.md#substrate-state) |
| 7.13.4 Canary and dual-run | [Substrate state, open](#substrate-state) |
| 7.13.5 Migration 034 and typed errors | [Substrate state](../../operations/lease-plane-reference.md#substrate-state); [Rules for changing it](../../operations/lease-plane-reference.md#rules-for-changing-it) |
| 7.13.6 Implementation arc: PR 1 storage and routes, PR 2 Steward, PR 3 void threshold, PRs 4 to 7 SDK emission, PR 8 authority flip | [Substrate state](../../operations/lease-plane-reference.md#substrate-state); PR 3 sunset and PR 8 in [Substrate state, open](#substrate-state) |
| 7.13.7 Questions Q1 to Q5 | Q2 and Q4 in [Substrate state, open](#substrate-state); Q1, Q3 and Q5 are settled |
| 8 Counter-arguments | History only, except 8.3 and 8.4 |
| 8.1 Null bugs | History only |
| 8.2 Scope creep | History only |
| 8.3 Cost of two languages | [Promotion to enforcement](#promotion-to-enforcement) |
| 8.4 Why not Postgres locks | [What it is and what it is not](../../operations/lease-plane-reference.md#what-it-is-and-what-it-is-not) |
| 8.5 Why not Python | [File claims without BEAM](../../operations/lease-plane-reference.md#file-claims-without-beam) |
| 9 Checklist and named test gates | History only. The tests that cite it are the live record. It has four unchecked rows: 6.1 (criterion 4), 7.11 and 7.12.4 are in Open items, and 7.13 is satisfied by migrations 034 and 061 in the tree |
| 10 Scheduling | History only |
| 11 Changelog | History only |
