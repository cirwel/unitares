# Unitares Operator Runbook

Status: live operator guide. Use for local operational procedures and triage, not for architecture truth.

Local operator procedures for a single host.

**Docker Compose install** (the default in the [manual](../manual/02-install.md)):
`./scripts/unitares start`, `./scripts/unitares stop` (stops the containers;
it does not remove them) and `./scripts/unitares logs [service]`.
`./scripts/unitares status`, `health` and `diag` are read-only checks; see
[Status at a Glance](#status-at-a-glance).

**Native install** (for example macOS with Homebrew PostgreSQL): use the
scripts below. Most of the remaining sections apply to both.

## Start

From the repo root:

```bash
./scripts/ops/start_with_deps.sh
```

This probes a hardcoded `localhost:5432` with the Homebrew `postgresql@17`
binaries, runs `brew services start postgresql@17` if nothing answers, then
launches the governance server on port `8767`. Note that it does **not** read
`DB_POSTGRES_URL`: if you point that variable at another host, port or
container, this script still checks and starts the local Homebrew instance.
To verify the database the server actually uses, run
`./scripts/diagnostics/check_health.sh` below, with one caveat. It reads
`DB_POSTGRES_URL` only from the shell environment and falls back to localhost.
It does not load `.env`, which `start_server.sh` does. If the URL is set only in
`.env`, load it into a subshell with the same loop `start_server.sh` uses, so
the check sees exactly what the server sees:

```bash
(
  # Same parsing as scripts/ops/start_server.sh: skip comments and blank
  # lines, trim whitespace around the key, keep everything after the first "=".
  while IFS='=' read -r key value; do
    [[ "$key" =~ ^#.*$ || -z "$key" ]] && continue
    key=$(echo "$key" | xargs); [[ -z "$key" ]] && continue
    export "$key=$value"
  done < .env
  ./scripts/diagnostics/check_health.sh
)
```

A hand-written `grep` for the variable is not a substitute. It misses forms the
server accepts, such as whitespace around the key, and an empty result makes
the check fall back to localhost without saying so.

If you already know dependencies are ready and only want the server:

```bash
./scripts/ops/start_server.sh
```

## Stop

```bash
./scripts/ops/stop_unitares.sh
```

This attempts a graceful stop first, then force-kills only if needed, and cleans up the `data/.mcp_server.*` files in the repo root. It matches by process name: it signals **every** `mcp_server.py` process on the host, not only this checkout's. It also ignores `UNITARES_SERVER_PID_FILE` / `UNITARES_SERVER_LOCK_FILE` overrides. When the server runs under a service manager that restarts it (the shipped LaunchAgent template sets `KeepAlive`), stop it through that service manager instead.

## Health Check

```bash
./scripts/diagnostics/check_health.sh
```

This verifies:

- local HTTP health on `http://127.0.0.1:8767/health`
- whether `data/.mcp_server.pid` maps to a live process (a ⚠ rather than ✗ when HTTP is healthy: another checkout or service may own the server)
- whether PostgreSQL is reachable at `DB_POSTGRES_URL`
- whether the durable `knowledge.discoveries` count matches the AGE `Discovery` vertex count. This comparison is meaningful only with `UNITARES_KNOWLEDGE_BACKEND=age`. Under the default backend (`auto`, which selects `postgres`), discoveries are not written to AGE, so once any discovery exists the script reports `Knowledge graph drift` and exits 1 even on a healthy install.

Call `health_check(client_session_id=<your client_session_id>)` for component status and the following `operator_summary` fields. An unbound call returns only a public summary.

- `overall_status`
- `failing_checks`
- `degraded_checks`
- `not_configured_checks`
- `first_action`

Use `first_action` as the initial remediation hint instead of reading every component block first.

`not_configured_checks` lists components that are neither healthy nor failing, and they do not move `overall_status`. A check reports `not_configured` when an optional part is not set up, for example no embedder installed and no `UNITARES_EMBEDDING_MODEL` named, so knowledge search uses Postgres full-text search. It reports `no_data_yet` when there is nothing to read yet, for example an audit log that no event has written. An embedder that was asked for and is missing is still `degraded`, and an audit log whose directory cannot be written is still a `warning`.

With diagnostic access, MCP reads the cached snapshot and the direct REST tool API runs live checks. The shell script is meant to answer "is the local instance up at all?" while `health_check` is the better source for component-level diagnosis, such as Redis, calibration DB, the knowledge graph and the lease plane. It reports only this server's own components; services outside it belong to the deployment's own monitoring. The authoritative list is whatever `get_health_check_data` in `src/services/runtime_queries.py` assembles into `checks[...]`; read it there rather than trusting an enumeration in prose.

## Status at a Glance

```bash
./scripts/unitares status          # one operator screen
watch -n30 ./scripts/unitares status  # live view (Linux; watch is not stock macOS)
while :; do clear; ./scripts/unitares status; sleep 30; done   # macOS equivalent
./scripts/unitares status --json   # machine-readable, for scripts
```

One screen: server health/version/build from `/health`, release currency
against the newest server release on GitHub, agent tier distribution, and
the resident roster with liveness and verdicts. Pure reads — it never
onboards, never checks in, and creates no governance identity, so it is
safe to leave running in a loop. A 30-second cadence is the honest
recommendation, not a limit: `/v1/residents` does a couple of database
round-trips per configured resident on every call, so a tight loop is
real load for no extra information.

During the post-restart warmup window `/health` answers 503; `status`
renders that as "warming up" and exits 0 rather than erroring, so a loop
rides through a deploy cleanly.

The release check is a 3-second unauthenticated GitHub API call that fails
silently (offline or rate-limited prints nothing rather than guessing), and
its result is cached for 30 minutes so a polling loop does not burn the
60-requests/hour unauthenticated GitHub quota. It picks the newest release
whose tag looks like a server version (`vX.Y.Z`), skipping the repo's
separately-versioned `sdk-v*` release line. Disable it with `--no-release`
or `UNITARES_RELEASE_CHECK=off` (air-gapped installs); forks should set
`UNITARES_RELEASE_REPO` or disable it.

The two panels behind `/v1/residents` and `/v1/agents/tier_distribution`
degrade per-endpoint instead of failing the screen, and the message names
the cause: an auth rejection (hosted posture without `UNITARES_TOKEN`)
renders "(auth required — set UNITARES_TOKEN)", while a route that does not
exist on an older server renders "(unavailable on this server)". The two
remediations are different — set a token versus upgrade — so the lines are
kept distinct.

## Identity Continuity

UUID is an identity anchor, not sufficient proof that the current execution context owns that identity. The `identity()` response includes:

- `identity_status` (`created`, `resumed`, or `reactivated`)
- `bound_identity` (`uuid`, `agent_id`, `display_name`)
- `session_resolution_source` (for diagnosing unexpected forks)

Standard agent workflow:

1. Fresh process: `start_session(force_new=true)` — save the returned `agent_uuid` / `client_session_id`
2. Fresh process inheriting from an **exited** predecessor: `start_session(force_new=true, parent_agent_id=<prior uuid>, spawn_reason="explicit")` — a succession claim naming a live parent is rejected and cleared
3. Same live owner / proof-owned rebind: `identity(agent_uuid=..., continuity_token=..., resume=true)`
4. `sync_state()` for work logging
5. `check_working_state()` for read-only state
6. `identity(client_session_id=...)` to confirm current binding — with no proof argument the call is gated to a fresh mint and confirms nothing

Canonical/raw equivalents are `onboard(...)`, `process_agent_update(...)`, and
`get_governance_metrics(...)`. Use them for older clients or when inspecting
the unwrapped handler payload directly.

`continuity_token` is now a short-lived ownership proof for PATH 0 anti-hijack, not indefinite cross-process continuity. `client_session_id` remains in-session transport continuity metadata. For fresh process instances, prefer lineage declaration over silent UUID resume.

If an agent forks identity unexpectedly, inspect `session_resolution_source` first.

### Legacy Flat Cache Cleanup

S20 retired the shared workspace cache as a taught identity surface. New client
cache writes should use `.unitares/session-<slot>.json`; the flat
`.unitares/session.json` file is read-only legacy unless an operator has
explicitly chosen `--allow-shared` for a substrate-earned single-tenant
deployment.

After upgrading clients past the S20 helper/command changes, inspect each
workspace that may have old cache state:

```bash
WORKSPACE=/path/to/workspace
python3 scripts/client/session_cache.py list --workspace "$WORKSPACE"
```

Entries with `"legacy_flat": true` point at the flat legacy file. If
`"has_legacy_token": true`, the inventory has detected an old token-bearing
cache without printing the token value. Treat that UUID only as a lineage
candidate; do not copy or reuse any token from the file.

If the flat file is not an intentional `--allow-shared` single-tenant cache,
remove only that file:

```bash
rm "$WORKSPACE/.unitares/session.json"
python3 scripts/client/session_cache.py list --workspace "$WORKSPACE"
```

Leave `.unitares/session-*.json` files in place. They are the slotted lineage
inventory used by current startup paths; stale slot pruning is separate from the
S20 migration.

## Expected Endpoints

- MCP: `http://127.0.0.1:8767/mcp/`
- Health: `http://127.0.0.1:8767/health`
- Dashboard: `http://127.0.0.1:8767/dashboard`

## Common Failure Modes

### Stale PID file

Symptom:

- `check_health.sh` reports `✗ PID file: stale or unreadable` with HTTP down

A `⚠` with HTTP healthy is not this failure: another checkout or a service
manager owns the running server, so leave it alone.

Fix (native install, server not under a restarting service manager; see
[Stop](#stop) for what the stop script signals):

```bash
./scripts/ops/stop_unitares.sh
./scripts/ops/start_with_deps.sh
```

### PostgreSQL not reachable

Symptom:

- `check_health.sh` reports PostgreSQL unreachable

Fix:

```bash
pg_isready -d "$DB_POSTGRES_URL"
# Docker Compose install:
./scripts/unitares start
# Native Homebrew install:
brew services start postgresql@17
./scripts/ops/start_with_deps.sh
```

### HTTP health down

Symptom:

- `check_health.sh` reports `HTTP: Not responding`

Fix:

```bash
./scripts/ops/start_with_deps.sh
```

If that still fails, read the server's log. Where it is depends on how the
server was started:

```bash
make logs        # LaunchAgent deployment — tails data/logs/mcp_server.log
make logs-err    # ... and data/logs/mcp_server_error.log
```

Those are the paths `scripts/ops/com.unitares.governance-mcp.plist` sets via
`StandardOutPath` / `StandardErrorPath`, so they are the right ones whenever the
server runs under launchd — the macOS LaunchAgent install option. A Docker
Compose install logs through its container runtime instead
(`./scripts/unitares logs governance-mcp`).

If instead you started it by hand with `start_with_deps.sh`, there is no log
file: that path execs `start_server.sh`, which execs `python3 src/mcp_server.py`
with no redirection, so output goes to that terminal. Capture it when you start:

```bash
./scripts/ops/start_with_deps.sh 2>&1 | tee /tmp/unitares-debug.log
```

`/tmp/unitares.log` is written by `./scripts/ops/start_unitares.sh` only. If the
server was last started any other way, that file is absent or stale — do not
diagnose from it.

### Knowledge graph degraded

Symptom:

- `health_check` reports `knowledge_graph` as degraded or warning
- `operator_summary.degraded_checks` includes `knowledge_graph`

Interpretation:

- The `health_check` knowledge graph check does not touch the database or AGE. It reports capability only: `degraded` means semantic search is unreachable (no embedder loaded while `UNITARES_EMBEDDING_MODEL` asks for one, an embedder with a backend that has no semantic search, or an unknown `UNITARES_KNOWLEDGE_BACKEND`). Its `warning` field names which.
- AGE drift does not show up there. If server logs mention `graph with oid ... does not exist`, the AGE catalog and schema drifted out of sync; the query path repairs the stale graph by recreating it empty. It does not refill it: `KnowledgeGraphAGE.load()` rehydrates AGE from durable PostgreSQL tables only when the AGE knowledge backend (`UNITARES_KNOWLEDGE_BACKEND=age`) initializes (first KG access after a server restart), so drift persists until then. Under the default postgres backend nothing refills AGE, so a restart does not clear the drift.
- If recovery succeeds after that restart (AGE backend only), `./scripts/diagnostics/check_health.sh` reports the durable and AGE counts as matching, and the server log shows a `Rehydrated AGE graph ...` or `Rehydrated missing AGE rows ...` line.

What to check:

- `health_check(client_session_id=<your client_session_id>, lite=false).checks.knowledge_graph` (`backend`, `embedder_available`, `semantic_backend_available`, `warning`)
- `./scripts/diagnostics/check_health.sh` for `Knowledge graph drift: durable=N AGE=M`
- server logs during startup or first KG access

### Weak continuity

Symptom:

- `identity()` shows `session_resolution_source="ip_ua_fingerprint"`
- agents appear to "resume" into unexpected identities

Fix:

- rerun `start_session(force_new=true)` (raw implementation: `onboard(...)`)
- if the process is taking over from a predecessor that has exited, include `parent_agent_id=<prior uuid>` and `spawn_reason="explicit"`; co-location with a live agent is not lineage and is rejected
- avoid bare `identity(agent_uuid=..., resume=true)`; use a matching `continuity_token` only for same-owner rebinding

## Practical Triage Order

When something feels wrong, do the checks in this order:

1. Run `./scripts/diagnostics/check_health.sh` (under the default knowledge backend, ignore its `Knowledge graph drift` line; see [Health Check](#health-check))
2. If HTTP is up, call `health_check(client_session_id=<your client_session_id>)`
3. If an agent identity looks wrong, read it with `agent(action="get", agent_id=...)` — never with that agent's `client_session_id`, which is its possession proof and would bind you as it; a bare `identity()` is no better, since it proves nothing and names no agent (with strict identity off it mints a fresh one)
4. If the issue is governance-state related, call `check_working_state()` (raw implementation: `get_governance_metrics(...)`)
5. Only after that inspect logs or restart services

This order matters because many apparent "agent bugs" are actually continuity or process issues, and many apparent "graph bugs" are observable directly through `check_health.sh` and `health_check` without guessing from symptoms.
