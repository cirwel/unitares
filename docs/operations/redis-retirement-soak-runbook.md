# Redis Retirement — Shadow Soak Runbook

**Audience:** operator. **Purpose:** drive the Phase 1 shadow soak that gates the read flip, and decide whether `core.session_bindings` earns its place. Companion to `docs/proposals/archive/redis-retirement-v0.md` (inventory) and `redis-retirement-phase-1-plan.md` (design, v1.1).

**Status correction, 2026-10-12.** The binding mirror is no longer entirely inert.
`resolution._keyed_bind_fingerprint` reads `core.session_bindings` when Redis does
not supply a matching keyed-session binding with a fingerprint, then passes that
fingerprint to `_fingerprint_hijack_check`. This read is not gated by either mirror
flag. A substrate-attested resume also schedules a fingerprint refresh on existing
matching mirror bindings through `_refresh_bind_fingerprint_stores`, without
consulting the mirror flags. Under the global `log` mode observed in the loaded service configuration,
a mismatch produces suspected-hijack telemetry; under `strict` it can refuse a
keyed resume. Existing tests cover the strict case. `core.onboard_pins` still has
no production read caller found in this inspection. The general session-resolution
read flip remains unwired, but "nothing reads the mirror" is no longer true.

The June 28 topology decision in the parent proposal also changed the objective:
retain Redis for ephemeral coordination and move appropriate durable bindings to
PostgreSQL, **not remove Redis entirely**. Treat this historical runbook as migration
context with the correction above. No activation, deactivation, restart or migration
is authorized by this review. See the
[follow-up review](../analysis/shadow-overhead-and-mirror-review-2026-10-12.md).

## Historical PR stack and installation sequence

| PR | What it lands | Status |
|---|---|---|
| #1122 | Prep fix: PG session-collision → `pg_session_collision` event | ✅ merged |
| #1123 | Migration 051 (`core.session_bindings`, `core.onboard_pins`) + DB methods | ✅ merged |
| #1132 | Hijack-check helper extracted from PATH 1 | ✅ merged |
| #1129 | Shadow dual-write (writes the mirror when the flag is on) | ✅ merged |
| #1130 | Birth-cohort parity checker (`scripts/ops/session_mirror_parity_check.py`) | ✅ merged |
| #1135 | TTL/NX parity fix + reaper (Codex review #1, #4) | ✅ merged |
| #1137 | Parity flip-gate (`--gate`) + api_key_hash note (Codex review #2, #3) | ✅ merged |

**Merge order now:** the whole stack is merged. The TTL/NX guard fix is on `SessionMixin`'s NX-claim path (`src/db/mixins/session.py`, the `Codex review #1: TTL/NX parity` note), the reaper is in `core.cleanup_expired_sessions()` inside `db/postgres/migrations/051_session_mirror_tables.sql`, and the flip-gate flags (`--gate`, `--min-cohort`, `--min-ratio`) are in `scripts/ops/session_mirror_parity_check.py`. The installation steps below are historical instructions, not a finding that this deployment still needs migration 051. Verify deployment state before repeating them.

## Step 1 — apply migration 051 (manual)

Migrations are MANUAL in this repo (diff vs `core.schema_migrations` on every deploy). **Apply 051 only after #1135 is merged** — #1135 edits 051 to add the reaper (extends `core.cleanup_expired_sessions()`). If you already applied the pre-#1135 051, just re-run the file: it's idempotent (`CREATE TABLE IF NOT EXISTS`, `CREATE OR REPLACE FUNCTION`, `INSERT … ON CONFLICT DO NOTHING`).

```bash
psql "$GOVERNANCE_DATABASE_URL" -f db/postgres/migrations/051_session_mirror_tables.sql
# verify table + reaper:
psql "$GOVERNANCE_DATABASE_URL" -Atqc "SELECT version||'|'||name FROM core.schema_migrations WHERE version=51"
#   expect: 51|session_mirror_tables
psql "$GOVERNANCE_DATABASE_URL" -Atqc "SELECT pg_get_functiondef('core.cleanup_expired_sessions()'::regprocedure) LIKE '%session_bindings%'"
#   expect: t  (reaper present)
```

`unitares_doctor.py` reports `missing 51:session_mirror_tables` until this runs — that's the expected pending state, not drift.

## Step 2 — enable the shadow dual-write

Set the flag in the governance-mcp LaunchAgent env and restart (plist env changes need bootout+bootstrap, not just reload):

```bash
# add to com.unitares.governance-mcp.plist EnvironmentVariables:
#   UNITARES_SESSION_MIRROR_SHADOW = 1
launchctl bootout gui/$(id -u)/com.unitares.governance-mcp
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.unitares.governance-mcp.plist
```

**Precondition: #1135 merged and migration 051 (with the reaper) applied** — otherwise the expired-row guard bug skews the soak parity you're about to measure.

What this does: `_cache_session` and `set_onboard_pin` also write to
`core.session_bindings` / `core.onboard_pins` alongside Redis. The binding mirror
already supplies fallback fingerprint evidence as described above; it is not the
general authoritative session resolver. Write failures are swallowed and waits are
bounded, but the writes are awaited: `_cache_session` allows an additional 1.0 s
mirror-write timeout and pin-setting allows 0.5 s. Those are configured timeout
budgets, not measured latency or strict wall-clock ceilings (cancellation can take
longer). Best-effort does not mean no latency or no downstream consumer.

Confirm it's populating (after a few minutes of traffic):

```bash
psql "$GOVERNANCE_DATABASE_URL" -Atqc "SELECT count(*) FROM core.session_bindings"   # should climb from 0
psql "$GOVERNANCE_DATABASE_URL" -Atqc "SELECT count(*) FROM core.onboard_pins"
```

## Step 3 — soak

Let it run long enough to capture a full session-TTL cycle of real traffic — **at least 24h** (the session TTL), ideally a few days to cover weekday/weekend traffic shapes and at least one service restart. The mirror only reflects bindings created *while the flag was on*, so parity climbs over the first 24h as the pre-existing Redis bindings age out and new ones get dual-written.

## Step 4 — measure parity (gates the read flip)

```bash
# informational (cron-friendly, always exit 0):
python3 scripts/ops/session_mirror_parity_check.py | tee /tmp/parity.json

# enforceable flip-gate (#1137 — exits non-zero unless decision-grade):
python3 scripts/ops/session_mirror_parity_check.py --gate --min-cohort 100 --min-ratio 0.99
#   exit 0 only if status=ran, cohort>=100, parity>=0.99, zero uuid_mismatch.
```

Reads a JSON summary. What the fields mean:

- `parity_ratio` — of the **birth cohort** (bindings 5–60 min old: committed, not yet expired), the fraction whose Redis `agent_id` matches the PG mirror. **This is the gate.** A faithful dual-writer should sit near **1.0**. Sustained < ~0.99 means the writer is dropping or corrupting writes — investigate before flipping.
- `missing_in_pg` — birth-cohort Redis bindings absent from PG (dropped writes).
- `uuid_mismatch` — present in both but bound to different UUIDs (corruption — should be ~0).
- `sample_missing` / `sample_mismatch` — up to 10 examples to investigate.
- `status: "inert"` — the mirror is empty; you haven't enabled the shadow flag (Step 2) or no traffic yet.

Why birth-cohort and not a full snapshot: comparing all keys conflates real dropped writes with expiry-race noise (independent Redis/PG TTL clocks) and never converges to 1.0. The cohort window excludes the mid-flight and freshly-reaped tails. Run it a few times across the soak; look for a stable high ratio, not one reading.

## Phase 1B keep/drop resolution (2026-12-29 operator decision)

**What was measured vs. what changed:** The shadow soak in Steps 2–4 and a
standalone Phase 1B pins-only design review were **not** run to completion.
Under the operator's explicit decision (KG `2026-12-28T07:39:22.587940+00:00`,
updated `2026-12-29T00:13:07Z`, `operator-decision`: *"(Recommended) Make Redis
optional opt-in by default and flip UNITARES_SESSION_MIRROR_SHADOW/APPLY
default-ON without a 24h soak, keeping Redis modules and --profile redis
available for multi-process opt-in (approve PR #3760)"*), durable runtime state
moves to PostgreSQL (`core.session_bindings`, `core.onboard_pins`,
`core.identity_anchors`, `core.oauth_state`, and `core.provider_cooldowns`)
while retaining the Redis multi-process modules (`redis_client.py`,
`metadata_cache.py`, `distributed_lock.py`, `rate_limiter.py`) and Compose
`--profile redis` rather than deleting Redis, so Redis defaults to optional
opt-in without losing non-keyed session continuity or binding-time fingerprint
checks (`#802`).

**Revisit trigger:** re-evaluate default-on Redis if multi-process shared-cache
or cross-worker rate-limit/lock scaling becomes the default deployment shape.

## Step 5 — the read flip (completed)

`UNITARES_SESSION_MIRROR_SHADOW` and `UNITARES_SESSION_MIRROR_APPLY` default
to ON (`"1"` when unset). Session resolution, onboard pins, identity anchors,
OAuth state, and provider cooldowns are PostgreSQL-primary; Redis is an optional
opt-in cache (`REDIS_URL` / `REDIS_SENTINEL_HOSTS` / `REDIS_ENABLED=1`) with
transitional read-through on clean PostgreSQL miss during rolling upgrades.

### Upgrading from pre-cutover `UNITARES_SESSION_MIRROR_SHADOW=1`

Deployments that ran best-effort `UNITARES_SESSION_MIRROR_SHADOW=1` (with
`UNITARES_SESSION_MIRROR_APPLY=0`) prior to this cutover can have stale
PostgreSQL shadow rows in `core.session_bindings`, `core.onboard_pins`, or
`core.identity_anchors` that diverged from authoritative Redis (for example via
historical `unbind`, sliding-TTL, or `mint_guard` differences — including
unmatched PostgreSQL-only shadow rows left behind when legacy `SessionCache.unbind()`
deleted a Redis key without deleting its shadow row). By default,
`scripts/migration/migrate_redis_to_postgres.py` fails closed with exit code `4`
(rolling back PostgreSQL cleanly and pruning nothing from Redis; generic
pre-commit connectivity/schema failures exit `3`) when an
unexpired PostgreSQL shadow row disagrees on owner with Redis **or** exists only
in PostgreSQL without a matching live Redis key.

To cut over cleanly from a `SHADOW=1` deployment where Redis was authoritative:

- **Compose (`unitares` CLI — recommended):**
  - *Rolling cutover keeping optional Redis attached (`REDIS_URL` / `REDIS_ENABLED=1`):*
    `unitares update` performs a one-time PG-primary reconciliation from Redis
    (without pruning or stopping Redis) and records
    `session_primary_mode = 'postgres_reconciled'` in `core.runtime_state`
    (plus a local `pg-primary-reconciled-<project>.stamp` cache) once the
    upgraded stack starts. If stale pre-cutover `SHADOW=1` rows trigger an
    exit-4 conflict on that first upgrade, re-run
    `UNITARES_PREFER_REDIS_MIGRATION=1 unitares update`. Subsequent updates
    while Redis stays attached skip reconciliation cleanly.
  - *Later detaching optional Redis after running PG-primary:*
    remove `REDIS_URL` / `REDIS_ENABLED=1` and run `unitares update`. Because
    `scripts/unitares` reads the durable PostgreSQL marker (`core.runtime_state`,
    `session_primary_mode = 'postgres_reconciled'`) rather than relying on a
    host-local `pg-primary-reconciled-<project>.stamp` file, moving
    `UNITARES_STATE_DIR` or starting via `docker compose --profile redis up -d`
    works automatically: the updater passes `--prefer-postgres` (preserving
    every live PostgreSQL binding/pin/anchor untouched while importing any
    remaining Redis-only keys), prunes Redis in Phase 2, stops the retired
    `redis` container, and writes `redis-retired-<project>.stamp`. An
    `UNITARES_SESSION_MIRROR_APPLY=0` rollback clears the `core.runtime_state`
    marker so returning to PG-primary re-reconciles. If a host was already
    running PostgreSQL as primary without that database marker, run
    `UNITARES_PREFER_POSTGRES_MIGRATION=1 unitares update` (never
    `UNITARES_PREFER_REDIS_MIGRATION=1`, which treats Redis as authoritative).
  - *Direct one-shot upgrade straight to detached Redis from pre-cutover `SHADOW=1`:*
    if exit-4 conflict triggers, run
    `UNITARES_PREFER_REDIS_MIGRATION=1 unitares update`. The updater stops
    writers, passes `--prefer-redis` during Phase 1 (overwriting conflicting
    shadow rows and pruning unmatched PostgreSQL-only shadow rows in
    `core.session_bindings` / `core.onboard_pins`), starts the upgraded stack,
    prunes migrated Redis keys in Phase 2, stops the retired `redis` container,
    and records `session_primary_mode = 'postgres_reconciled'` in
    `core.runtime_state` alongside `redis-retired-<project>.stamp` so future
    `unitares update` runs skip legacy migration cleanly.
- **Raw manual `docker compose` or native / Homebrew installs:**
  1. Stop all UNITARES writers (`governance-mcp` and `lease-plane` / LaunchAgent /
     `brew services stop unitares`, plus `unitares-lease-plane` if running) while
     keeping PostgreSQL and Redis running.
  2. Run the migration **once** (before Redis keys are deleted) with the flag
     matching which store was authoritative:
     - `--prefer-redis --delete-migrated` **only** when upgrading from
       pre-cutover Redis-primary (`SHADOW=1`, `APPLY=0`) so conflicting shadow
       rows are overwritten and unmatched PG-only shadow rows are pruned;
     - `--prefer-postgres --delete-migrated` when detaching optional Redis from
       a host already running PostgreSQL as primary (`APPLY=1`) so all live
       PostgreSQL rows are preserved untouched while remaining Redis-only keys
       are imported and pruned:
     - Compose (raw):
       `docker compose run --rm --no-deps -T -v "$PWD/scripts/migration/migrate_redis_to_postgres.py:/tmp/migrate_redis_to_postgres.py:ro" governance-mcp python /tmp/migrate_redis_to_postgres.py --redis-url redis://redis:6379/0 --prefer-redis --delete-migrated`
       (substitute `--prefer-postgres` if PostgreSQL was already primary)
     - Native / Homebrew:
       `python3 scripts/migration/migrate_redis_to_postgres.py --prefer-redis --delete-migrated`
       (substitute `--prefer-postgres` if PostgreSQL was already primary)
  3. On raw Compose, stop and remove the retired `redis` container
     (`docker compose --profile redis stop redis && docker compose --profile redis rm -f redis`)
     and remove the emptied `redis-data` named volume (check the exact name via
     `docker volume ls --filter name=redis-data`, then run
     `docker volume rm <project>_redis-data`). `scripts/unitares` intentionally
     fails closed on `start`/`update` whenever an unretired `redis-data` volume
     remains without a `redis-retired` stamp, and removing the retired container
     and volume prevents a later `unitares update` from re-scanning now-empty
     Redis against the newly authoritative PostgreSQL rows. **Never** run
     `--prefer-redis` a second time after `--delete-migrated` has emptied Redis.
  4. Start the upgraded PostgreSQL-primary server.

## Rollback

Emergency rollback off PostgreSQL-primary sessions requires setting **both**
`UNITARES_SESSION_MIRROR_APPLY=0` **and** enabling Redis (`REDIS_ENABLED=1` or
`REDIS_URL`) **before** setting `UNITARES_SESSION_MIRROR_SHADOW=0` (which
disables PG binding/pin/anchor writes). Do not set
`UNITARES_SESSION_MIRROR_SHADOW=0` alone while `UNITARES_SESSION_MIRROR_APPLY=1`
— that leaves session continuity misconfigured (`degraded-postgres`: PG reads
without PG writes). Plan any flag change as an identity change with its
existing review requirements.

Rollback limitations to expect:
- **No PostgreSQL-to-Redis backfill:** Rolling back to
  `UNITARES_SESSION_MIRROR_APPLY=0` + Redis resolves Redis -> `core.sessions`,
  so any `persist=False` lazy sessions, onboard pins, or identity anchors
  created while Redis was disabled will not resolve after rollback. Persisted
  `core.sessions` identities still resolve, and lazy clients re-onboard cleanly.
- **Re-reconciliation on return to `APPLY=1`:** Running with
  `UNITARES_SESSION_MIRROR_APPLY=0` automatically clears `core.runtime_state`
  (`session_primary_mode`) and host stamps so returning to `APPLY=1` triggers
  re-reconciliation. Any PostgreSQL-only rows left over from before rollback
  surface as `pg_only_shadow` (exit `4`) and require explicit `--prefer-redis`
  (`UNITARES_PREFER_REDIS_MIGRATION=1`) or `--prefer-postgres`
  (`UNITARES_PREFER_POSTGRES_MIGRATION=1`) depending on which store should win.

## Invariant

PostgreSQL is the durable primary store for identities, session bindings,
onboard pins, identity anchors, OAuth state, and provider cooldowns. Ephemeral
sticky transport bindings (`transport_binding:*`) remain Redis-only when Redis
is enabled (falling back to cold resolution across restarts when Redis is
disabled). Redis is optional and never required for durable session continuity.
