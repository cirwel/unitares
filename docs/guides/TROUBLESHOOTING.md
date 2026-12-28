# Troubleshooting Guide

Status: canonical symptom and recovery guide. The user-manual troubleshooting
chapter points here instead of maintaining a second copy. Use this for failure
diagnosis and operator recovery, not as the primary architecture reference.

**Last Updated:** 2026-12-16 (re-verified against master `f4bb86ed5`: commands, flags, parameters, `unitares update` messages, error codes and links resolve; the database symptom now quotes the bootstrap's current error text)

---

## Quick Diagnostics

> **Which install is this?** Commands below that use `launchctl`,
> `~/Library/LaunchAgents/` or `data/logs/` are for a launchd source install
> on macOS. Under the Docker Compose quickstart, the equivalents are:
>
> | Launchd source install | Docker Compose |
> | --- | --- |
> | `tail -f data/logs/mcp_server.log` | `docker compose logs -f governance-mcp` |
> | `launchctl unload …` then `launchctl load …` | `docker compose restart governance-mcp` |
> | `launchctl print gui/$(id -u)/com.unitares.governance-mcp` | `docker compose ps governance-mcp` |
> | environment in the plist | `.env` for a variable `docker-compose.yml` passes through; any other variable goes in the `governance-mcp` `environment:` block. Then `docker compose up -d` |

### Check Server Status
```bash
# Health check
curl http://localhost:8767/health | python3 -m json.tool

# Check processes
ps aux | grep -E "(mcp_server|cloudflared)"

# Check logs
tail -f data/logs/mcp_server.log
tail -f data/logs/mcp_server_error.log
```

---

## Common Issues

### Issue 1: Server Won't Start

**Symptoms:**
- Error: "Port 8767 already in use"
- Server process not responding

**Solutions:**

1. **Check what's using the port:**
   ```bash
   lsof -i :8767
   ```

2. **Kill existing processes:**
   ```bash
   pkill -f "mcp_server"
   ```

3. **Restart via launchd (macOS LaunchAgent install; under Docker Compose use `docker compose restart governance-mcp`):**
   ```bash
   launchctl unload ~/Library/LaunchAgents/com.unitares.governance-mcp.plist
   launchctl load ~/Library/LaunchAgents/com.unitares.governance-mcp.plist
   ```

4. **Force start:**
   ```bash
   python3 src/mcp_server.py --port 8767 --host 0.0.0.0 --force
   ```

---

### Issue 2: Remote Tunnel Not Connecting

**Symptoms:**
- Remote URL returns connection error
- Tunnel process (`cloudflared`, etc.) logs show failures

**Solutions:**

1. **Check local server is running:**
   ```bash
   curl http://localhost:8767/health
   ```

2. **Check tunnel process logs** for your tunnel provider

3. **Restart the tunnel service** (e.g., via launchd, systemd, or manually)

---

### Issue 3: MCP Tools Not Loading in Client

**Symptoms:**
- Client shows "MCP server not connected"
- Tools don't appear

**Solutions:**

1. **Verify MCP config:**
   ```bash
   # Claude Code
   cat ~/.claude.json | python3 -m json.tool

   # Codex
   cat ~/.codex/config.toml

   # Other clients: check the client's MCP config for an entry pointing at
   # http://localhost:8767/mcp/ (shapes in docs/integration/MCP_CLIENTS.md)
   ```

2. **Check server is accessible:**
   ```bash
   curl http://localhost:8767/health
   ```

3. **Restart your client** (fully quit and reopen; for CLI clients, start a new session)

4. **Check client logs** for connection errors

---

### Issue 4: Database Connection Errors

**Symptoms:**
- PostgreSQL connection errors
- Error: "Failed to initialize server dependencies" in the log, and the server
  exits with "Server initialization failed: …" naming the database error

**Solutions:**

1. **Check the configured PostgreSQL target:**
   ```bash
   echo "$DB_POSTGRES_URL"
   pg_isready -d "$DB_POSTGRES_URL"
   psql "$DB_POSTGRES_URL" -c "SELECT 1"
   ```

2. **Start PostgreSQL if not running:**
   ```bash
   brew services start postgresql@17
   ```

3. **Check environment variables:**
   ```bash
   echo $DB_POSTGRES_URL  # Should be set
   ```

4. **Check logs:**
   ```bash
   tail -50 data/logs/mcp_server_error.log
   ```

---

### Issue 5: Optional Redis Connection Errors

**Symptoms:**
- Warning: "Redis unavailable" when `REDIS_URL` or `REDIS_ENABLED=1` is configured

**Solutions:**

1. **Check Redis (if you opted in):**
   ```bash
   redis-cli ping  # Should return PONG
   ```

2. **Restart Redis (if using Homebrew):**
   ```bash
   brew services restart redis
   ```

3. **Or disable optional Redis:** PostgreSQL is the primary durable store for identities, session bindings, onboard pins, identity anchors, OAuth state, and provider cooldowns. Unset `REDIS_URL` (or set `REDIS_ENABLED=0`) if you do not need the optional Redis cache.

---

### Issue 6: High Memory Usage

**Symptoms:**
- Server becomes slow
- High memory consumption

**Solutions:**

1. **Check memory usage:**
   ```bash
   ps aux | grep mcp_server | awk '{print $4, $11}'
   ```

2. **Restart server:**
   ```bash
   launchctl unload ~/Library/LaunchAgents/com.unitares.governance-mcp.plist
   launchctl load ~/Library/LaunchAgents/com.unitares.governance-mcp.plist
   ```

---

### Issue 7: Checked-In Agent Not Visible on Dashboard

**Symptoms:**
- `identity()` or `process_agent_update()` succeeds.
- `observe(action='agent', target_agent_id='<uuid>')` returns current state.
- The browser dashboard does not show the agent.

**Most common causes:**
- Agent search box still contains a previous query.
- Status filter is not set to `All`.
- Metrics-only, production-only, trust-tier, or pagination state is hiding the row.
- Browser cache/state is stale after a dashboard refresh.
- The browser is pointed at a different server instance than the MCP session.

**Verify backend ingestion first:**

```bash
curl -s -X POST http://127.0.0.1:8767/v1/tools/call \
  -H "Authorization: Bearer $UNITARES_HTTP_API_TOKEN" \
  -H "Content-Type: application/json" \
  --data '{"name":"agent","arguments":{"action":"list","include_metrics":true,"recent_days":30,"limit":200,"min_updates":0,"status_filter":"all"}}'
```

Search the response for the agent UUID or label. If present, the backend and Postgres state are good; clear dashboard filters and hard refresh the browser.

If the agent is absent from the API response but `observe()` works, check whether the dashboard's HTTP server and the MCP transport are the same running instance:

```bash
curl http://127.0.0.1:8767/health
lsof -nP -iTCP:8767 -sTCP:LISTEN
launchctl print gui/$(id -u)/com.unitares.governance-mcp
```

Also verify the shell token matches the running service token. Launchd deployments may use the token from `~/Library/LaunchAgents/com.unitares.governance-mcp.plist`, not the repo-local `.env`.

---

### Issue 8: Check-In (or Other Write Tool) Fails From a Web / Streamable-HTTP Session

**Symptoms:**
- A governance tool call fails with:
  ```
  Streamable HTTP error: Error POSTing to endpoint: MCP tool call requires approval
  ```
- It fails on every retry, even though a matching `permissions.allow` entry exists in `.claude/settings.local.json`.
- Read-only / non-gated tools (e.g. `onboard`) succeed on the **same** connection, so the MCP server and transport are healthy.
- Most often hits the stateful/write tools (`process_agent_update` / check-ins, operator actions) while reads pass.

**Cause:** This is a Claude Code **harness / remote-transport** limitation, *not* a UNITARES server defect — the governance server processes check-ins normally (residents and local/plugin clients are unaffected). When an MCP tool requires per-call approval, the **streamable HTTP transport in the web/remote environment has no way to surface and resolve the approval prompt**, so the tool-call POST hard-errors instead of pausing for approval. The gate is enforced at the **remote environment's MCP gateway, above Claude Code's local permission engine** — confirmed empirically: the call still returns `requires approval` even with `permissions.defaultMode: "bypassPermissions"` and an `mcp__<server>__*` wildcard set in `.claude/settings.local.json`. No repo-local setting overrides it. Two further facts make a settings-based workaround impossible even in principle:
- environment-injected MCP servers have **ephemeral per-session IDs** (`mcp__<uuid>__…`), so an allow rule can't persist across sessions;
- allow rules can't wildcard the server-name segment (`mcp__*__tool` is invalid), so there's no stable rule to write.

The only place to "allow all" for the injected server is the **environment's permission policy** (chosen when the environment is created — see https://code.claude.com/docs/en/claude-code-on-the-web), not anything in the repo.

**Workarounds:**

1. **Use a transport that supports approval / pre-exemption.** Local stdio or direct-loopback MCP (the plugin / `~/.claude.json` config against `http://localhost:8767`) handles the approval handshake. The `unitares-governance-plugin` session-start path calls the governance REST API directly and is unaffected.
2. **Drive check-ins over REST instead of the gated MCP tool** when in a web session:
   ```bash
   curl -s -X POST http://127.0.0.1:8767/v1/tools/call \
     -H "Authorization: Bearer $UNITARES_HTTP_API_TOKEN" \
     -H "Content-Type: application/json" \
     --data '{"name":"process_agent_update","arguments":{"client_session_id":"<sid>","response_text":"...","complexity":0.5}}'
   ```
3. **Pre-exempt the tool at the environment's MCP gateway** (the same mechanism that already lets `onboard` through), if you control the remote environment config.
4. **Report it upstream** via `/feedback` in your Claude Code client — it is a transport-layer bug (approval handshake unsupported over streamable HTTP), not specific to this repo.

**Note on governance coverage:** because of this, agents working in web/streamable-HTTP sessions **cannot complete check-ins through the MCP tool** and will run ungoverned unless they fall back to REST or a local transport. Onboard in-conversation (there is no plugin hook to auto-onboard a server-only/web session — that is the expected default), and use a REST/local path for the check-in loop.


---

### Issue 9: `consult` Says "Standard advisory consultation is unavailable"

**Symptoms:**
- `consult` fails with `Standard advisory consultation is unavailable` and the code `MODEL_NOT_CONFIGURED` (no model named) or `MODEL_PROVIDER_UNAVAILABLE` (the named server does not answer).
- `request_review` records the thesis, but no reviewer takes it.

**Cause:** No model is named, or the named one is not reachable. UNITARES bundles none and names none; `consult` and the local reviewer use the model server and model named by `UNITARES_MODEL_BASE_URL` and `UNITARES_MODEL_ID` (any OpenAI-compatible server; Ollama is the tested one). On a fresh install neither is set, which is expected: reviews then wait for a peer or the operator.

**Solutions:**

1. From a Docker checkout, run `./scripts/unitares model`. It lists the models your model server has, writes the choice to `.env`, rebuilds the server, and checks that the server reaches the model.
2. If the model is set but still unreachable from Docker on Linux, Ollama is listening only on 127.0.0.1: set `OLLAMA_HOST=0.0.0.0` for the Ollama service and allow port 11434 from the Docker bridge only.
3. If `consult` reports a missing dependency instead, the image predates the model client: `docker compose up -d --build governance-mcp`.

See [Choose a model](../manual/02-install.md#choose-a-model-optional).

---

### Issue 10: The Hermes Plugin Logs "the UNITARES server refused Host … (HTTP 421)"

**Symptoms:**
- The Hermes log shows `UNITARES Hermes <step> failed (ServerRejectedHostError: the UNITARES server refused Host '<host>' (HTTP 421); add it to the server's UNITARES_MCP_ALLOWED_HOSTS)`.
- Nothing from Hermes reaches the server, although `curl http://localhost:8767/health` from the server's own machine succeeds.

**Cause:** Hermes reaches the server under a hostname the server does not list. The server answers only the Host names in its allowlist, and the default stack lists loopback only, so a server addressed from another machine or container (for example `http://host.docker.internal:8767/mcp/` or a LAN name) is refused.

**Solutions:**

1. Add that host to `UNITARES_MCP_ALLOWED_HOSTS` in the server's `.env` and recreate the server: `docker compose up -d governance-mcp`.
2. A server reachable beyond loopback should also require a token: set `UNITARES_MCP_BEARER_TOKENS` on the server and `UNITARES_BEARER` in Hermes. See [Exposing beyond loopback](../manual/03-running-the-server.md#35-exposing-beyond-loopback).

If the reason is `MissingServerURLError` instead, `UNITARES_MCP_URL` is unset: set it to the server's endpoint, for example `http://localhost:8767/mcp/`.

---

### Issue 11: `unitares update` Refuses, or Rolls Back

**Symptoms and fixes:**

| Message | What to do |
|---|---|
| `has local changes to tracked files` | Commit or discard them (`git status` shows them), then re-run. |
| `untracked files under db/postgres would reach the database` | Move or delete the listed files; the database container reads that directory. |
| `the database is at schema N, newer than anything vX.Y.Z knows` | You asked for an older release. Moving back is not supported; choose the current or a newer release. |
| `this machine runs UNITARES as a launchd service` | The LaunchAgent install (§3.7) updates through its own procedure, not this command. |
| `could not reach` the repository, or `could not read the published version` | Check the network, or name the release with `--to vX.Y.Z`. |
| `not a terminal; re-run with --yes to proceed` | No terminal was attached to answer the question; pass `--yes`. |
| `migrations did not complete` or `the stack did not come up`, followed by a rollback | The previous release's code is back and rebuilt. Migrations that applied stay applied, and the message names the backup taken before them. Read `./scripts/unitares logs` for the cause, fix it, then re-run `update`. |

A run that ends with a deep-health result other than healthy or moderate exits non-zero even though the update itself completed; `./scripts/unitares logs` shows why the server reports it.

---

## Debugging Steps

### Step 1: Check Basic Connectivity

```bash
# Server health
curl http://localhost:8767/health

# Dashboard
curl http://localhost:8767/dashboard | head -20
```

### Step 2: Check Processes

```bash
# List all related processes
ps aux | grep -E "(mcp_server|cloudflared|python.*governance)"

# Check port usage
lsof -i :8767
```

### Step 3: Check Logs

```bash
# Server logs
tail -50 data/logs/mcp_server.log

# Error logs
tail -50 data/logs/mcp_server_error.log

# Look for errors
grep -i error data/logs/mcp_server.log | tail -20
```

### Step 4: Verify Configuration

```bash
# MCP config
cat ~/.claude.json | python3 -m json.tool

# Environment variables
env | grep -E "(DB_|UNITARES_)"

# Python path
which python3
python3 --version
```

---

## Recovery Procedures

### Interrupted Native Database Initialization

If bootstrap fails after applying SQL, preserve the log and database. Do not
rerun bootstrap or use the database reset below as a retry procedure. Follow
[interrupted native bootstrap recovery](../install/PLAYBOOK.md#recovering-an-interrupted-native-bootstrap)
to verify the committed state, stop both writers, back up, and resume pending
migrations. This includes the 3.4.0 checksum-update failure after migration 062;
the bootstrap fix ships in 3.5.0. An existing NULL checksum must not be replaced
with an invented record of what ran.

### Service Restart

```bash
# macOS LaunchAgent install (Docker Compose: docker compose restart governance-mcp)
launchctl unload ~/Library/LaunchAgents/com.unitares.governance-mcp.plist
launchctl load ~/Library/LaunchAgents/com.unitares.governance-mcp.plist

# Verify
curl http://localhost:8767/health
```

### Database Reset (DANGEROUS)

**WARNING: This deletes all agent data. This procedure is only for the advanced
bare-metal install.** A Docker operator should restore the named Postgres volume
from a verified backup instead of mixing host and container database commands.

The commands below assume the local `governance` database is owned by your
current OS user's PostgreSQL role. If you set `DB_POSTGRES_ADMIN_URL`, it must
use that same role and local server: `CREATE DATABASE` makes that role the owner,
and bootstrap requires the connecting role to own the database. Use your
deployment's restore procedure for a separate application role or remote server.

```bash
set -euo pipefail

# Backup first!
umask 077
UNITARES_BACKUP_PATH="backup_$(date +%Y%m%d_%H%M%S).dump"
pg_dump --format=custom --file "$UNITARES_BACKUP_PATH" "$DB_POSTGRES_URL"
pg_restore --list "$UNITARES_BACKUP_PATH" >/dev/null

# Stop the server so it cannot reconnect while the database is replaced
launchctl unload ~/Library/LaunchAgents/com.unitares.governance-mcp.plist

# Reset PostgreSQL (use an admin DB on the same server)
psql "${DB_POSTGRES_ADMIN_URL:-postgresql://localhost:5432/postgres}" -c "DROP DATABASE IF EXISTS governance WITH (FORCE);"
psql "${DB_POSTGRES_ADMIN_URL:-postgresql://localhost:5432/postgres}" -c "CREATE DATABASE governance;"

# Reinitialize explicitly. The server refuses an uninitialized schema; it does
# not auto-create one.
export DB_POSTGRES_URL="postgresql://localhost:5432/governance"
# Mark only the database just created successfully above, never an existing DB.
export UNITARES_INSTALL_ID="$(python3 -c 'import uuid; print(uuid.uuid4())')"
psql -X "$DB_POSTGRES_URL" -v ON_ERROR_STOP=1 -v install_id="$UNITARES_INSTALL_ID" <<'SQL'
SELECT format('COMMENT ON DATABASE %I IS %L', current_database(),
              'unitares-install:' || :'install_id' || ':prepared') \gexec
SQL
./scripts/install/bootstrap_postgres.sh --apply --install-id "$UNITARES_INSTALL_ID"
python3 scripts/dev/unitares_doctor.py --mode local --db-url "$DB_POSTGRES_URL"

# Restart only after the bootstrap and doctor succeed
launchctl load ~/Library/LaunchAgents/com.unitares.governance-mcp.plist
```

---

## Getting Help

### Documentation

1. [User Manual](../manual/README.md) — Setup, agent integration, and operator reference
2. [database_architecture.md](../operations/database_architecture.md) — Database details

### Health Monitoring

```bash
# MCP health check tool
curl http://localhost:8767/health | python3 -m json.tool
```
