# Surface Lease Plane Operator Runbook

Status: **Shipped component** (Phase A landed in PR #305 on 2026-05-03). Where a deployment runs it, the lease plane is a separate BEAM service listening on `127.0.0.1:8788` by default: the `lease-plane` service in the Compose stack, or the `com.unitares.lease-plane` launchd template on a native macOS install. Bearer auth fails closed (HTTPAuth → 503 while `LEASE_PLANE_BEARER_TOKEN` is unset).

This runbook teaches what the BEAM node does, not Elixir-the-language. PRs will read clearly enough without prior fluency once these terms are familiar.

## What the lease plane is

A standalone Elixir/OTP application running on the governance MCP host (a Mac on the reference deployment). It owns coordination state for shared mutable surfaces (file paths, dialectic sessions, resident lifecycles, capture windows). Backed by Postgres for durable truth. Single-node by design — there is no Erlang clustering across Mac↔Pi.

It does not own EISV, calibration, KG, or identity issuance. Those stay in Python. (RFC §2 invariant.)

## Vocabulary you'll see in PRs

- **GenServer** — a process that holds state and serves messages from its mailbox one at a time. The "process as actor" primitive. Mailbox-serialized = no two callers stomping its state.
- **DynamicSupervisor** — a supervisor that starts and stops child processes at runtime. The lease plane uses one for per-lease holder processes.
- **Registry** — a process directory. "Find me the holder process for surface X."
- **`:DOWN`** — the message a supervisor or monitor receives when a watched process dies. The lease path does not rely on it: when a `LeaseHolder` goes down, its own `terminate/2` writes the `down_local` release row.
- **`PeriodicWorker`** — an in-process GenServer scheduler. Reaper sweeps, handoff timeouts and audit-outbox drains each run in their own `PeriodicWorker` instance, supervised by `UnitaresLeasePlane.Supervisor`, which calls the worker's `perform/1` in that process. Its moduledoc notes that the `perform/1` shape matches Oban's worker boundary, but **Oban is not a dependency**: the schedule is `Process.send_after` state, so a BEAM node restart re-arms from `initial_delay_ms` and starts the cadence over. Nothing is lost by that, because there is no queue to resume — durable state is the Postgres rows, and the next sweep re-derives its work from them. There are also **no retries**: a failed run logs and waits for the next tick.
- **Postgrex** — the Postgres driver, used directly against raw SQL. **Not Ecto**, deliberately: `UnitaresLeasePlane.Repo` and `EffectRepo` both say so in their moduledocs, to keep this v0 app's dependency set minimal. The lease plane talks to the same `governance` database UNITARES uses.
- **Metrics** — there is no metrics exporter. The lease plane emits no `:telemetry` events of its own (`:telemetry` reaches `mix.lock` only transitively, via Bandit, Plug, db_connection and thousand_island), and PromEx is not a dependency anywhere in `elixir/`. Operator-visible numbers come from the Postgres rows: both Sentinels read `lease_plane.lease_plane_events` directly (`elixir/sentinel/lib/unitares_sentinel/forced_release_poller.ex`, `agents/sentinel/agent.py`) rather than polling an HTTP endpoint.

## Start

The service runs from a **dedicated deploy worktree pinned to `origin/master`** — e.g. `$HOME/projects/unitares-deploy` on the reference host, named by `UNITARES_LEASE_PLANE_DEPLOY` for `scripts/ops/deploy-lease-plane.sh` (which also needs `UNITARES_REPO`, the source checkout; neither has a default) — **never the dev checkout**. Running `mix run` against a developer tree drifts: stale feature branches, uncommitted edits to the very files being served. See "Updating the running code" below.

One-time install (macOS LaunchAgent install; substitute your own checkout paths):

```bash
# 1. Create the dedicated deploy worktree (clean, on master)
git -C "$HOME/projects/unitares" worktree add "$HOME/projects/unitares-deploy" master

# 2. Render the plist pointing at the DEPLOY worktree (not the dev checkout)
sed -e "s|__UNITARES_ROOT__|$HOME/projects/unitares-deploy|g" \
    -e "s|__HOME__|$HOME|g" \
    scripts/ops/com.unitares.lease-plane.plist.template \
    > ~/Library/LaunchAgents/com.unitares.lease-plane.plist
# 3. Before loading, add UNITARES_SECRETS_ENV to the plist's EnvironmentVariables:
#    the template does not set it, and without it the bearer is unset and every
#    route except GET /health answers 503.
launchctl load ~/Library/LaunchAgents/com.unitares.lease-plane.plist
```

Service auto-starts on boot (`RunAtLoad=true`, `KeepAlive=true`, `ThrottleInterval=10`). Verify:

```bash
launchctl list | grep com.unitares.lease-plane
tail -f ~/Library/Logs/unitares-lease-plane.log

# Health probe (sources LEASE_PLANE_BEARER_TOKEN from the secrets env file; see "Where the token lives")
curl -s -H "Authorization: Bearer $LEASE_PLANE_BEARER_TOKEN" \
     "http://127.0.0.1:8788/v1/health"
```

## Updating the running code (deploy)

Two paths now exist: full-restart (always correct) and hot-code-reload (no restart, no dropped leases — for stateless modules; see "Hot code reload" below). To deploy merged `master` changes with a restart:

```bash
scripts/ops/deploy-lease-plane.sh
```

The deploy script checks the live migration manifest before compiling or
restarting. It refuses a schema gap by default; an operator may deliberately
run its schema-only apply mode with:

```bash
scripts/ops/deploy-lease-plane.sh --apply-migrations --dialectic-writers-quiesced
```

That invocation applies and verifies the schema, then exits without compiling
or restarting the lease plane. The second flag is an explicit operator
attestation and the wrapper also refuses while either writer LaunchAgent is
still loaded. Run the script again without either flag only when the rollout
order below reaches the BEAM restart step.

`UNITARES_DEPLOY_APPLY_MIGRATIONS=1`, as a `deploy-apply.sh` sweep exports it,
does not select the schema-only mode on its own here: the script deploys code
when the schema is in sync and still refuses over a gap. Only together with
`--dialectic-writers-quiesced` does the variable stand in for
`--apply-migrations`.

For the dialectic resolution-effect/frontier rollout, the safe order is:

1. Quiesce dialectic writers: block new dialectic submissions and stop/drain
   the old Python governance MCP workers and the old lease-plane process. Do
   not run either liveness sweeper during the maintenance window.
2. With both writer runtimes stopped, apply migrations 075, 077, and 078 with
   the schema-only command above. It also refuses until every legacy
   resolution saga is out of all in-flight states.
3. Restart the Python governance MCP on the new revision.
4. Restart the lease plane on the same revision, verify both revisions, then
   restore dialectic traffic.

The normal deploy commands in steps 3 and 4 detect that quiescence booted the
LaunchAgents out and bootstrap their installed plists. Do not substitute a
bare `launchctl kickstart`: kickstart cannot register an unloaded job.

The quiescence is required, not advisory. Old Python does not compare the saga
generation and old BEAM does not increment it, so either mixed-version order
reopens the maintenance-write/terminal-claim race. New Python calls the distinct
`/v2/dialectic/resolve-with-effect` route; an old BEAM returns 404 without a
write, allowing the guarded Python fallback. The v1 route is retained for
protocol compatibility and offline diagnosis, not as an online rollback claim.
After migration 078 there is no traffic-bearing rollback to old Python: its
maintenance writers do not bind the saga generation, even with the new lease
plane beside it. Migration 078 also removes the permanent same-payload
uniqueness constraint that a pre-078 lease plane assumes, so older BEAM code is
below the rollback floor. Any code rollback must keep dialectic submissions and
both liveness sweepers quiesced until this generation-aware pair is restored;
leave the additive migrations in place. New code with old schema is refused by
both deploy gates. Do not hot-reload a change that depends on a new database
migration.

To deploy a stateless-module change (router, plugs, pure logic) *without* a restart, `git pull` in the deploy worktree then:

```bash
elixir/lease_plane/scripts/ops/hot-reload.sh --changed
# or name modules explicitly
elixir/lease_plane/scripts/ops/hot-reload.sh UnitaresLeasePlane.HTTPRouter
```

The full deploy command above fast-forwards the deploy worktree
(`UNITARES_LEASE_PLANE_DEPLOY`) to `origin/master`, verifies the schema,
recompiles, restarts the LaunchAgent, and verifies `/v1/health`. The hot-reload
helper does only the in-place compile/module swap: it neither applies or checks
migrations nor restarts the service, so never use it for schema-dependent or
supervision-tree changes. Because the service runs from the dedicated
worktree, "is the merged fix actually live?" has a clean answer:
`git -C "$HOME/projects/unitares-deploy" rev-parse HEAD`.

> Incident 2026-06-02: a merged fix (#568) was **not** live because the service ran from the dev checkout, which sat on a feature branch with uncommitted edits to the same file. The dedicated worktree exists to make running-code == `origin/master` by construction. This is the running-process-vs-master-commit drift class.

## Governed agent spawns: the launch-profile list

This applies only if the plist sets `UNITARES_GOVERNED_EFFECT_EXECUTE_AGENT_SPAWN=1`.
The shipped template does not.

An `agent_spawn` that names a launch profile is forwarded to the orchestrator
only when `UNITARES_GOVERNED_EFFECT_SPAWN_PROFILES` lists the profile: names
separated by `,`. Any other profile gets a 422 `spawn_profile_not_allowed`
before the governance veto runs and before anything is sent to the
orchestrator. A retry of a spawn that already committed still returns its
stored record.

- **Unset:** the list is `dialectic.reviewer` alone, the one profile the
  dialectic reviewer dispatch sends. Nothing needs setting for that producer.
- **Set:** the list is exactly the names in the value. Set to empty, it lists
  nothing and every profile spawn is refused. To add a profile, name
  `dialectic.reviewer` too if the reviewer should keep working.

The dialectic reviewer dispatch treats `spawn_profile_not_allowed` as a
refusal: it does not fall back to spawning the profile directly on the
orchestrator. The dispatch names a profile only with launch profiles on
(`UNITARES_ORCHESTRATOR_PROFILES=1`), and in that mode the in-process reviewer
does not stand in either: the session is left awaiting facilitation with the
reason `reviewer_profile_refused`, and the reply names the profile under
`reviewer_profile`. The specific refusal is in the governance server's log.

**Order when narrowing the list.** The governance server learned this reply in
the same release as the list. Upgrade and restart the governance server to
that release before setting the variable to a list that leaves out a profile a
producer sends. With the variable unset there is no order to keep: the default
lists the profile the producer sends.

The plane logs one warning at boot for each entry it ignores (one that is not
a profile name), and one when agent spawns are on and the list is empty.

The list covers profile payloads only. A raw spawn (a payload with `cmd` and
no `profile`) is governed by the orchestrator's own raw-spawn setting.

The value is read at boot. After changing it in the plist, reload the job in
full (bootout, then bootstrap); a kickstart or a hot code reload does not
re-read the plist.

## Governed file writes: the allowed directories

This applies if the plist or the selected environment file sets
`UNITARES_GOVERNED_EFFECT_EXECUTE_FILE_WRITE=1`.
The shipped template does not.

A `file_write` is accepted only under a directory named in
`UNITARES_GOVERNED_EFFECT_FILE_WRITE_ROOTS`: absolute directories separated by
`:`, no `~`. The list is empty by default, and then every `file_write` gets a
422 `path_outside_allowed_roots`. The plane logs one warning at boot when file
writes are on and no directory is usable, and one for each entry it ignores
(a relative path, `/`, or one it cannot resolve).

Create the approved data directories before deploying. The lease-plane deploy
script checks the plist and selected environment file before restarting. With
dispatch enabled, at least one root must resolve to an existing directory,
including for dry runs. To disable writes, turn off both dispatch and commit.

A directory that holds code, hooks, service
definitions or credentials turns a file write back into host execution.

Use absolute paths independent of the invoking shell and working directory.
The value is read at boot. After changing it in the plist, reload the job in
full (bootout, then bootstrap); a kickstart or a hot code reload does not
re-read the plist.

## Stop

Graceful stop releases all *local-holder* leases (the BEAM-monitored ones) by writing release rows. *Remote-holder* leases are unaffected and continue to be tracked via Postgres heartbeat-TTL until their holders re-heartbeat or expire naturally.

```bash
launchctl unload ~/Library/LaunchAgents/com.unitares.lease-plane.plist
# Re-load with launchctl load to restart
```

## Health check

`GET /health` (root, unversioned) is the **unauthenticated** liveness probe: `curl -s http://127.0.0.1:8788/health` returns a static `{"ok": true, "status": "ok", "service": "lease-plane", "build_sha": "<boot commit>", "protocol_version": "v1.0"}` with no bearer — use it to tell "up and fail-closed" apart from "down." `scripts/ops/deploy-status.sh` reads `build_sha` from it to report the running code as CURRENT or STALE. It is the single deliberate exception to the bearer gate and exposes nothing but liveness and that boot commit; `/v1/health` remains bearer-gated (its payload carries identity-binding metrics).

The governance MCP's background deep-health probe calls `GET /v1/health` every 30s when `LEASE_PLANE_BEARER_TOKEN` is set (`checks["lease_plane"]`, built by `_probe_lease_plane_boundary` in `src/services/runtime_queries.py`), and the Docker Compose healthcheck polls it every 10s. `scripts/ops/deploy-lease-plane.sh` polls it after a restart, and `scripts/ops/nudge-lease-plane.sh` calls it as well.

**What the probe is**

A successful `/v1/health` probe returns HTTP 200 with `ok`, `status`,
`protocol_version`, and an `identity_binding` object carrying `mode`,
`bound_surface_kinds`, `warning`, `proof_format` and `metrics` (from
`IdentityMetrics.snapshot()`). `mode` is `log` when
`UNITARES_LEASE_IDENTITY_BINDING` is unset. `warning` is `null` only when the
mode is `enforce` and every surface kind is bound; otherwise it names what is
accepted without a verified identity proof, and the same text is logged at boot.
`protocol_version` is not in the route's own map: the shared `json/3` helper
injects it into every response, and `elixir/lease_plane/test/health_test.exs`
pins it for this route. A 200 here proves:
1. Bandit/Plug router is up
2. `HTTPAuth` plug accepts the configured `LEASE_PLANE_BEARER_TOKEN`
3. The JSON envelope round-trips

It does **not** prove the Postgres `governance` connection is alive. The handler
does no database work — it returns a literal map plus `Application.get_env/3`
reads and an `IdentityMetrics.snapshot()`. The router says so of the
unauthenticated `/health` sibling: the static payload "cannot 503 when Postgres
is down, which is exactly what a liveness probe wants." Treat a 200 here as
"the boundary is up" and nothing more. For database health, query Postgres
directly (`pg_isready`, `pg_stat_activity`) or read the `lease_plane.*` tables;
a lease write failing with `service_unavailable` is the signal that the
database is in trouble, not the health probe.

**What monitors the lease plane**

- **Synthetic acquire check** — the `com.unitares.lease-plane-acquire-healthcheck` LaunchAgent runs `elixir/lease_plane/scripts/ops/lease_plane_acquire_healthcheck.sh` every 300s. Each run does a real acquire and release against a dedicated probe surface, so it catches "process up, acquires failing," which neither health route can. Consecutive-failure state persists across runs: it alerts to `$UNITARES_ALERT_LOG` (and posts a governance finding) only after `MAX_FAILURES` failures in a row, and notes recovery once. Restart-on-failure is opt-in via `LEASE_PLANE_HEALTHCHECK_AUTORESTART=1`.
- **Deep-health snapshot** — `checks["lease_plane"]` reports `healthy`, `warning` (with the client's reason), `unavailable` (no bearer configured) or `error` (the probe itself raised) from the `/v1/health` call above, refreshed every 30s.
- **Sentinel reference resident (optional)** — if a deployment runs it, either Sentinel implementation polls for forced-release alarms: the Elixir one (`elixir/sentinel/lib/unitares_sentinel/forced_release_poller.ex`) reads `lease_plane.lease_plane_events`, or the governance route when so configured, and the Python one (`agents/sentinel/agent.py`) reads `GET /v1/lease-plane/alarm-events` on governance; neither probes an HTTP health route. Without it, nothing alarms on forced releases.

**What none of these cover**

- Reaper liveness (stale `expires_at < now() - interval '60s' AND released_at IS NULL` rows); no alarm queries this, so check it by hand
- Audit-outbox forwarding (`lease_plane_events WHERE forwarded_at IS NULL` growing); likewise unalarmed
- Per-surface_kind acquire success rate

For restart, `launchctl kickstart -k gui/$(id -u)/com.unitares.lease-plane`; for database trouble, `pg_isready -h localhost -p 5432` and `pg_stat_activity` on `lease_plane.surface_leases`.

## Live introspection (the BEAM superpower)

This is the part most worth learning. Requires the node started named +
cookied (set `LEASE_PLANE_NODE_COOKIE` in `secrets.env` — see `start.sh`).
The node is `unitares-lease-plane@<short-hostname>` and distribution is pinned
to loopback, so attach from the same host:

```bash
# Connect to the running BEAM node interactively
scripts/ops/beam-attach.sh lease-plane
```

Do not pass the cookie with `--cookie`: it lands in `beam.smp`'s command line,
where any process listing reads it, and node access is arbitrary code
execution. `beam-attach.sh` gives the client a private `~/.erlang.cookie`
instead, and the services read theirs from the environment at boot.

Once attached, useful commands:

```elixir
# GUI: full supervision tree, mailbox depths, ETS tables, message rates
:observer.start()

# Quick: show the supervision tree as text
:observer_cli.start()    # if observer_cli is added as a dep

# Inspect a specific GenServer's state without restarting it
:sys.get_state(UnitaresLeasePlane.HandoffServer)

# Trace a process's messages live (sparingly — it's heavy)
:dbg.tracer()
:dbg.p(pid, [:m, :c])

# Count the local_beam lease holders alive right now (remote-heartbeat
# leases are DB rows with no holder process)
UnitaresLeasePlane.LeaseSupervisor.count_holders()
```

The point: when something is wrong, you don't add print statements and redeploy. You attach, look, and decide.

## Deprecating a surface_kind (RFC §7.11.2 — R1 canonical path)

The 4-phase deprecation procedure runs through the Python CLI at
`scripts/dev/lease_plane_deprecate.py`. R1 (PR #284) introduced
`deprecate-and-finalize` as the canonical Phase 2+3 super-command; the
standalone `deprecation-sweep` and `deprecation-finalize` subcommands remain
as **operator escape hatches** for emergency partial recovery only.

### Canonical sequence (production deprecation)

```bash
# Phase 0: mark the scheme deprecated (writes deprecated_schemes row,
#   emits lease.deprecation_marked event)
python3 scripts/dev/lease_plane_deprecate.py deprecate <kind> --days 30

# Phase 1 (operator-driven): wait the drain window; verify no Elixir source
#   still references the deprecated scheme (unitares_doctor lint — Phase B prep)

# Phase 2+3: atomic on a single connection, correlated under shared run_id
python3 scripts/dev/lease_plane_deprecate.py deprecate-and-finalize <kind>
```

Finalizing records `check_migrated_at` only; it does not stop storage accepting
the scheme. The operator must also remove it from the `surface_id_grammar` CHECK
by migration in the same session. The order of the two steps is not settled: read
the [RFC's open items](../proposals/active/surface-lease-plane-v0.md#deprecating-a-surface-kind)
before the first production deprecation.

The super-command runs Phase 2 (sweep — force-release surviving leases) and
Phase 3 (finalize — record `check_migrated_at`) on a single asyncpg
connection in two transactions. Both phases share a `run_id` (uuid4) that
appears in every emitted event payload + every log line, so partial
completion is correlatable in audit queries:

```sql
SELECT event_type, ts FROM lease_plane.lease_plane_events
WHERE payload->>'run_id' = '<uuid-from-stderr-log>'
ORDER BY ts;
```

### Recovery from partial failure

The super-command uses **two transactions on one connection** (operator
decision 2026-05-02): if Phase 3 fails after Phase 2 succeeded, the swept
rows STAY released (no rollback of operator work). The super-command:

1. Emits `lease.deprecation_aborted` event with run_id + reason payload
2. Logs clear "rerun deprecation-finalize <kind>" guidance to stderr
3. Returns exit code 3

The §7.11.4 idempotent-sweep predicate makes the rerun safe. To recover:

```bash
# Fix the underlying issue that caused Phase 3 to fail, then:
python3 scripts/dev/lease_plane_deprecate.py deprecation-finalize <kind>
```

### Escape-hatch sub-commands (DO NOT use in routine deprecation)

Use ONLY when the super-command itself is unavailable or has failed in
ways that prevent normal recovery:

- `deprecation-sweep <kind>` — Phase 2 standalone. Requires
  `LEASE_FORCE_RELEASE_TOKEN`. Idempotent.
- `deprecation-finalize <kind>` — Phase 3 standalone. Used as the canonical
  recovery path after a failed super-command (see "Recovery from partial
  failure" above).

### Audit query: any abandoned deprecations?

Two queries — run both. The first catches abandons where the super-command
emitted the abort event before exiting. The second catches the
SIGKILL-between-phases case (Phase 2 committed, super-command was killed
before Phase 3 could run, no abort event was written).

```sql
-- (1) Explicit abandon: abort event emitted
SELECT
  payload->>'kind' AS kind,
  payload->>'run_id' AS run_id,
  payload->>'reason' AS reason,
  ts
FROM lease_plane.lease_plane_events
WHERE event_type = 'lease.deprecation_aborted'
ORDER BY ts DESC;

-- (2) Implicit abandon: Phase 2 committed but Phase 3 never ran
-- (SIGKILL / power loss / OOM mid-super-command)
SELECT
  surface_kind,
  sweep_completed_at,
  check_migrated_at
FROM lease_plane.deprecated_schemes
WHERE sweep_completed_at IS NOT NULL
  AND check_migrated_at IS NULL
ORDER BY sweep_completed_at DESC;
```

If a row appears in either query for `<kind>`, that deprecation is in
"swept but unfinalized" state. Recovery: rerun
`deprecation-finalize <kind>` (the §7.11.4 idempotent-sweep predicate
makes this safe even if Phase 2 is also re-attempted via the super-command).

### Recovery from SIGKILL mid-Phase-2

The sweep takes no row locks and has no enclosing transaction: it force-releases
each lease over HTTP, and each release commits on its own. If
`deprecate-and-finalize` is killed (SIGKILL, OOM, parent-process death) during
Phase 2, the releases already made stand. Rerun `deprecate-and-finalize <kind>`:
it sweeps only what is still unreleased, then finalizes. The lease being released
at the moment of the kill may be missing its `lease.deprecation_swept` event.

A rerun that exits 4 means a database session still holds the advisory lock for
that kind. Find the killed run's session, and end it with
`pg_terminate_backend(<pid>)`:

```sql
SELECT l.pid, a.state, a.query_start, a.query
FROM pg_locks l JOIN pg_stat_activity a USING (pid)
WHERE l.locktype = 'advisory' AND l.granted;
```

## LEASE_FORCE_RELEASE_TOKEN — provisioning and rotation (RFC §7.10)

Force-release is a separate authority from regular lease access. It uses its own bearer token, **never** the standard `LEASE_PLANE_BEARER_TOKEN` or `GOVERNANCE_TOKEN`. Spec rationale: a caller with the regular bearer can free its own leases; a caller with the elevated token can free *anyone's* leases. The two privileges are distinct and the tokens must not collapse.

**Where the token lives**

```
$SECRETS_FILE                   # mode 600, local-host-only (resolved below)
export LEASE_FORCE_RELEASE_TOKEN=<32-byte-random-hex>
```

`$SECRETS_FILE` is the file the lease plane's job names in `UNITARES_SECRETS_ENV`
(an absolute path to a regular, readable file). The launchers read only that file:
no default or legacy location is discovered, and with the variable unset the
lease plane starts without its tokens and answers 503. Write the token to the
file the job names, so it never lands in a file nothing reads:

```bash
SECRETS_FILE="$(/usr/libexec/PlistBuddy -c 'Print :EnvironmentVariables:UNITARES_SECRETS_ENV' \
    ~/Library/LaunchAgents/com.unitares.lease-plane.plist)"
```

The `export` is **required**, not cosmetic: `start.sh` does `source secrets.env` then `exec mix run`, and a sourced-but-not-exported variable is a shell local the exec'd BEAM process never sees — so without `export`, force-release silently stays 503 even though the line is present. Every key in `secrets.env` already uses `export` for this reason.

This follows the existing secrets env file convention (noun-first, `_TOKEN` suffix; cf. `ZENODO_TOKEN`, `CLOUDFLARE_API_TOKEN`). Mode 600. v0 is **local-host-only by design** — there is no off-host force-release path. An operator away from the host SSHes to it or waits for the lease's TTL.

**Initial provisioning**

```bash
# 1. Generate a fresh 32-byte hex token (no Anthropic-style 'sk-' prefix; this is internal)
TOKEN=$(openssl rand -hex 32)

# 2. Add to secrets.env (preserve existing keys; do NOT overwrite the file).
#    NOTE the `export` — start.sh sources this file then execs mix; a
#    non-exported var never reaches the BEAM process (force-release stays 503).
printf 'export LEASE_FORCE_RELEASE_TOKEN=%s\n' "$TOKEN" >> "$SECRETS_FILE"

# 3. Verify mode is still 600
chmod 600 "$SECRETS_FILE"
ls -la "$SECRETS_FILE"

# 4. Reload the lease-plane LaunchAgent so it picks up the new env
launchctl kickstart -k gui/$(id -u)/com.unitares.lease-plane

# 5. Confirm the lease plane is back up
curl -fsS -H "Authorization: Bearer $LEASE_PLANE_BEARER_TOKEN" \
  http://127.0.0.1:8788/v1/health
```

**Rotation cadence**

Same as other operator-scoped tokens in `$SECRETS_FILE`. No special rotation infrastructure for v0 — it's manual:

```bash
# 1. Rotate
NEW_TOKEN=$(openssl rand -hex 32)
sed -i.bak "s/^export LEASE_FORCE_RELEASE_TOKEN=.*$/export LEASE_FORCE_RELEASE_TOKEN=$NEW_TOKEN/" "$SECRETS_FILE"
rm "$SECRETS_FILE.bak"

# 2. Reload
launchctl kickstart -k gui/$(id -u)/com.unitares.lease-plane

# 3. Update any local Python clients that had the old token cached
# (LeasePlaneClientConfig.force_release_token — see
#  agents/sdk/src/unitares_sdk/lease_plane/client.py; src/lease_plane/ is a
#  back-compat alias shim holding only __init__.py)
```

**Recovery from accidental token leak**

If the token appears in shell history, a screenshot, a pasted log, or anywhere outside `secrets.env`:

1. Rotate immediately (steps above)
2. Audit the force-release event log for unexpected entries:
   ```sql
   SELECT lease_id, surface_id, ts, payload
   FROM lease_plane.lease_plane_events
   WHERE event_type = 'forced'
     AND ts > now() - interval '24 hours'
   ORDER BY ts DESC;
   ```
3. If unexpected force-releases appear, file a `multi-agent-git-reset-incident.md`-style incident note

**What invalidates a token**: only changing the value in `secrets.env` and restarting the lease plane. There is no revocation list, no JWT-style expiry — the lease plane copies `LEASE_FORCE_RELEASE_TOKEN` into `Application.get_env(:lease_plane, :force_release_token)` at application start, and `HTTPAuth` reads that key on each request, so only a restart picks up a new value.

## Renames and orphan leases (RFC §7.9)

A file rename, dialectic-session ID rotation, or resident relabel changes a surface's canonical `surface_id`. v0 explicitly does **not** handle rename-aware relocation. Active leases keyed on the old ID become *orphan leases* — the index thinks each entry is unique, but the underlying surface is the same.

**Failure mode**

Agent A holds `file:///home/user/x.py`. Operator (or another tool) renames `x.py` → `y.py`. Agent A's lease still references `file:///home/user/x.py` — that path no longer exists. Agent B can now `acquire(file:///home/user/y.py)` and succeed; the "same surface semantically" is double-leased. An orphan on a `remote_heartbeat` kind such as `file://` ends at most 1h after its last heartbeat. An orphan on a kind the plane renews itself (`resident:/`, `dialectic:/`, `capture:/`, `td:/`, `topic:/`) does not age out: release it.

**Detection**

```sql
-- Orphan candidates: file:// leases pointing at non-existent paths.
-- Run as the operator (paths must be readable by the running shell).
SELECT lease_id, surface_id, holder_agent_uuid, acquired_at
FROM lease_plane.surface_leases
WHERE released_at IS NULL
  AND surface_kind = 'file'
ORDER BY acquired_at;
```

For each row, check if the path exists:

```bash
psql -h localhost -d governance -t -A -c \
  "SELECT replace(surface_id, 'file://', '') FROM lease_plane.surface_leases \
   WHERE released_at IS NULL AND surface_kind = 'file'" \
  | while read path; do
      [ -e "$path" ] || echo "ORPHAN: $path"
    done
```

**Manual release (operator path)**

If an orphan is blocking work and waiting for TTL is unacceptable:

```bash
# Force-release with the elevated token. The release_reason='forced' in the
# audit record makes this distinguishable from natural release.
curl -fsS -X POST \
  -H "Authorization: Bearer $LEASE_FORCE_RELEASE_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"lease_id":"<lease-uuid-from-query-above>"}' \
  http://127.0.0.1:8788/v1/lease/force-release
```

Or via the Python client (preferred — contract-layer rejection if the token is misconfigured):

```python
from unitares_sdk.lease_plane import (
    LeasePlaneClient, LeasePlaneClientConfig, ForceReleaseRequest,
)
import os
config = LeasePlaneClientConfig(
    bearer_token=os.environ["LEASE_PLANE_BEARER_TOKEN"],
    force_release_token=os.environ["LEASE_FORCE_RELEASE_TOKEN"],
)
client = LeasePlaneClient(config=config)
# ForceReleaseRequest carries lease_id ALONE. The router pins
# release_reason='forced' server-side, so passing it here is an error —
# use ReleaseRequest only for the ordinary /v1/lease/release path.
result = client.force_release(ForceReleaseRequest(
    lease_id="<lease-uuid>",
))
print(result)  # SimpleOk on success, SimpleError otherwise
```

**Why no automatic rename detection in v0**

Content-derived `surface_id` (e.g., file inode + ctime, dialectic-session content-hash) would make renames invisible to the lease layer, but it trades simplicity for robustness and warrants its own RFC. v0 treats the rename gap as a *known and bounded* operational hazard, not an unresolved design question. v1 may revisit.

## Common operations

TBD. Will include:

- **Drain a surface kind** (e.g. release all `dialectic:/` leases held by a specific UUID — for a stuck-agent recovery)
- **Promote a surface kind from advisory to enforcement** (set `LEASE_PLANE_ENFORCED_SURFACE_KINDS` for every caller, then restart long-running callers; see [the reference](lease-plane-reference.md#enforcement-per-surface-kind))
- **Demote a surface kind back to advisory** (single config flag flip; the reversal must be cheap, never a code change)
- **Inspect the audit-outbox backlog** (`SELECT count(*) FROM lease_plane_events WHERE forwarded_at IS NULL`)

## Hot code reload (the BEAM thing that matters operationally)

When a new version of a module is deployed, the BEAM node can swap it in place without dropping leases. This directly addresses the running-process-vs-master-commit drift class:

- Old: `ps -o etime` + `git log --since=` to figure out if the resident has the fix you think it has
- New: deploy = module swap = the running node *has the fix*. The "is this code running?" question becomes "what version is loaded?", which `:application.loaded_applications/0` answers directly.

### How it works now

Enable once (a single restart pays for itself): set a strong random
`LEASE_PLANE_NODE_COOKIE` in the secrets env file (`$SECRETS_FILE`), then restart the
plane (`launchctl kickstart -k gui/$(id -u)/com.unitares.lease-plane`). From
then on the node runs named + cookied, distribution pinned to loopback.

Reload after pulling new code into the deploy worktree:

```bash
cd "$HOME/projects/unitares-deploy" && git pull --ff-only   # your deploy worktree
elixir/lease_plane/scripts/ops/hot-reload.sh --changed
# or name modules:
elixir/lease_plane/scripts/ops/hot-reload.sh UnitaresLeasePlane.HTTPRouter
```

The helper recompiles in the worktree and `:code.purge` + `:code.load_file`s
each module into the running node via a short-lived `:rpc` peer — no restart,
no dropped leases. Verify with `/v1/health` or `:application.loaded_applications/0`.

### Scope — what reloads cleanly, and the frontier

- **Stateless modules reload cleanly**: `HTTPRouter`, plugs, `Canonicalize`,
  pure logic. Requests run in transient processes that pick up new code on the
  next call. Proven end-to-end 2026-06-03 (isolated node, `/v1/health` swapped
  with no restart).
- **Long-lived stateful GenServers are the relup / `code_change` frontier**:
  `LeaseHolder` (per-lease, auto-renew state), `HandoffServer`, the periodic
  workers. `:code.purge` *kills* any process still executing the old module,
  and a changed state shape needs `code_change/3`. Reload these in place only
  when the state shape is unchanged; otherwise full-restart that change. Full
  `appup`/`relup` release upgrades remain deliberately out of scope until a
  stateful change actually demands them.

## When things go wrong

TBD. Will include incident-class playbooks for:

- Lease plane unreachable (callers fall through to advisory-skip; no work blocked, but conflict telemetry stops)
- Postgres flapping (the synchronous lease writes return `service_unavailable` to callers; the audit-outbox drain does **not** retry — `AuditOutboxForwarder` runs under a `PeriodicWorker`, which logs the failed run and waits for the next tick, so the backlog clears on a later sweep rather than immediately)
- Reaper falling behind (active-lease count grows, expired-but-not-released count grows; nothing alarms on this)
- Audit-outbox backlog growing (UNITARES-side worker stalled or DB partition issue)
- Phantom local holder (`:observer` shows the process alive, but Postgres has no lease row for it — schema invariant violated, file an incident)

## Related

- Existing operator runbook: `docs/operations/OPERATOR_RUNBOOK.md` (Python governance MCP)
