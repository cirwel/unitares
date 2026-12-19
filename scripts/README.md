# Scripts Directory

**Last Updated:** 2026-05-27

> **Note:** Most functionality is available via MCP tools. Scripts are for CLI-only interfaces, operations, and maintenance.
>
> **Status:** specialized local-ops reference. This directory supports running and maintaining a deployment; it is not the primary architecture or product entrypoint for the repo.

---

## `dev/` — Development & CI Scripts

| Script | Description |
|--------|-------------|
| `autopilot_closeout.py` | Policy-bounded workflow wrapper for Watcher diagnostics, optional test-cache, closeout, branch hygiene, and explicit ship.sh plan/delivery |
| `bump_epoch.py` | Bump governance epoch |
| `check-wave3-prereq-data-window.sh` | Wave 3 §14 data-window gate over `audit.coordination_measurements` |
| `check_ci_python_version_sync.py` | Verify CI Python version matches project |
| `doc_audit.sh` | Check all three Unitares repos for stale docs |
| `file_lease.py` | Claim BEAM lease-plane `file://` surfaces before code edits; `guard --changed` wraps commands, `hold --changed` refreshes and heartbeats during agent work |
| `parse_update_phase_logs.py` | Parse `[checkin_phases]` and `[enrichment_phases]` timing lines from MCP logs |
| `process_update_loadgen.py` | Drive concurrent `process_agent_update` load against the local governance MCP server |
| `test-cache.sh` | Tree-hash pytest cache (skips if tests already passed against this exact working tree) |
| `version_manager.py` | Deprecated forwarding shim — use `ops/version_manager.py` |
| `with_checkin.py` | Run a command and emit a best-effort `process_agent_update` check-in with command outcome evidence |

### BEAM File Lease Helper

`scripts/dev/file_lease.py` is the local bridge from code-editing sessions to the Elixir lease plane. It claims canonical `file://` surfaces for paths in this worktree.

Common patterns:

```bash
# Hold current and future changed paths while an agent edits.
python3 scripts/dev/file_lease.py hold --changed

# Guard a command with the current changed paths.
python3 scripts/dev/file_lease.py guard --changed -- ./scripts/dev/test-cache.sh

# Check or explicitly claim one file.
python3 scripts/dev/file_lease.py status src/foo.py
python3 scripts/dev/file_lease.py acquire src/foo.py --enforce
```

`hold --changed` refreshes on every heartbeat and releases on interrupt. `guard --changed` snapshots the current changed paths, blocks on contention, runs the command, then releases.

---

## `ops/` — Operational Scripts

The bulk of operational scripts live in `scripts/ops/`.

### Agents & CLI

| Script | Description |
|--------|-------------|
| `mcp_agent.py` | Autonomous MCP agent |
| `enroll_resident.py` | Enroll resident identity anchors |

### Server Lifecycle

| Script / file | Description |
|----------------|-------------|
| `ops/com.unitares.governance-backup.plist.template` | LaunchAgent template: daily DB backup at 03:00 (copy to `~/Library/LaunchAgents/`, adjust paths) |
| `start_unitares.sh` | Start the governance MCP server |
| `stop_unitares.sh` | Stop the governance MCP server |
| `start_server.sh` | Alternative server start |
| `start_with_deps.sh` | Start server with all dependencies |

### Backup

| Script | Description |
|--------|-------------|
| `backup_governance.sh` | Backup governance database (auto-starts container, retries, status JSON, optional macOS alert on failure) |
| `check_governance_backup_health.sh` | Exit non-zero if backups are older than `MAX_AGE_SEC` (default 26h); for cron/monitoring |

### Export

| Script | Description |
|--------|-------------|
| `export_record.py` | Offline, read-only export of the record as AAT-shaped audit chains and OTLP/JSON traces, plus `verify`; run it as `unitares export` ([manual §6.8](../docs/manual/06-operating.md#68-exporting-the-record-for-offline-reading)) |

### Health & Monitoring

| Script | Description |
|--------|-------------|
| `monitor_health.sh` | Health monitoring loop |
| `health_watchdog.sh` | Process watchdog with auto-restart |

### Database & Connections

| Script | Description |
|--------|-------------|
| `emergency_fix_postgres.sh` | Emergency PostgreSQL fixes |
| `cleanup_stale.sh` | General stale data cleanup |
| `backfill_calibration.py` | Calibration maintenance/backfill helper |

### Git & CI

| Script | Description |
|--------|-------------|
| `install_git_hooks.sh` | Install git hooks |
| `update_changelog.py` | Update changelog from commits |
| `version_manager.py` | Version management (ops copy) |

### Launchd Plists (local only)

LaunchAgent plists under `scripts/ops/*.plist` are intentionally untracked because
they contain machine-specific paths and may contain secrets. Keep local copies in
`scripts/ops/` while developing, and install the active versions to:

`~/Library/LaunchAgents/`

---

## Subdirectories

### `age/`
AGE (Apache Graph Extension) utilities — bootstrap SQL, export scripts, sample Cypher queries.

### `analysis/`
Analysis and reporting scripts, including outcome / calibration reporting, tool
counting, EISV PCA analysis, and offline dataset export for validation studies.
Notable validation reports:

| Script | Description |
|--------|-------------|
| `eisv_skeptic_report.py` | Falsifiable report comparing EISV/prior-state predictive lift against simple outcome baselines. |
| `eisv_incremental_value_contract.py` | Validates prospective 12-arm decision episodes and enforces immutable analysis-read receipts. |
| `eisv_incremental_value_pilot.py` | Operates the disabled-by-default, immutable local pilot store and score-free inventory. |
| `eisv_incremental_value_federation.py` | Signs score-free site packages and combines them with registry-bound cross-site independence/task linkage. |
| `eisv_incremental_value_power.py` | Produces planning-only sample-size sensitivity estimates from declared assumptions. |

### `client/`
Client-side utilities including the Ollama MCP bridge and session/freshness helpers.
`verify_resolution_receipt.py` verifies a deployment-signed dialectic resolution
receipt (`drr.v1`) offline from a record and a JWKS — no server, database, or agent
key — and exports the public JWKS for a configured attestation key.

### `diagnostics/`
Diagnostic scripts for debugging server and agent issues. Notable operator
checks:

| Script | Description |
|--------|-------------|
| `agent_fragmentation.py` | Read-only report for identities with zero or sparse real check-ins, grouped by model/session/thread so fresh-UUID fragmentation is visible. |
| `count_tools.py` | Canonical tool counter — counts from the runtime decorator registry (`--json`, `--by-module`); `count_tools.resolve_advertised_tool_count` counts the full-mode catalog (registry plus workflow aliases) under the same available-or-not rule. A mounted server in a narrower mode may list fewer names. Without runtime deps it reports *unavailable* rather than a number (`available: false` in JSON, the `unavailable` sentinel on stdout); `--require-registry` makes that an exit-2 failure. |
| `update_docs_tool_count.py` | Check (`--check`) or update (`--update`) tool-count references in docs against two distinct quantities from `count_tools.py`: the registry count (`NN registered tools`, or the older `**NN tools**` shapes) and the full-mode catalog (`NN advertised tools`, registry plus workflow aliases). Each guarded file declares which quantities it must state; a missing one fails, and a file with no recognised count is reported as unenforced. Without runtime deps `--check` skips and says so — it enforces nothing; `--require-registry` (used by the CI `smoke` gate) turns that skip into a failure. |
| `generate_tool_docs.py` | Writes `docs/dev/TOOL_REFERENCE.md`, the reader's reference to every registered tool (tier, identity class, the tool's timeout and a ceiling per action, workflow and older names, served description), from the runtime registry. `--check` exits 1 when the committed file is stale and is wired into the CI `smoke` gate. Exit 2 means it could not look (a missing dependency, or the handler package did not import); exit 3 means it read the registry but refused to publish it (a handler module failed to import, a router's action table could not be read, or no first-party tool registered). `make docs` runs it with the other generated-doc generators. |
| `check_ci_python_matrix_sync.py` | Interpreter contract: the tests.yml `test_shard` matrix (parsed, and its setup-python step must consume it) includes pyproject's `requires-python` floor and the `# production-python:` marker in `constraints.txt`, which must equal the Dockerfile base image and any framework interpreter hardcoded in `scripts/ops` templates. Unreadable input is a failure, not a pass. Wired into the CI `smoke` gate. |
| `validate_tool_modes.py` | Asserts `TOOL_CATEGORIES` partitions the advertised roster (registered tools + workflow aliases) exactly, that every `tool_stability` alias resolves to a schema tool, that `full` equals the roster, and that every legacy mode (`minimal`, `standard`, `lite`, `operator_readonly`, `operator_recovery`) and category setting resolves to that same complete roster — legacy modes no longer select a narrower surface | `python3 scripts/diagnostics/validate_tool_modes.py` |

### `migration/`
Database maintenance scripts (corpus re-embedding, ghost agent cleanup, knowledge graph maintenance).

### `git-hooks/`
Git hook scripts.

- `pre-commit-combined` is the only hook script here, and is what `scripts/ops/install_git_hooks.sh` copies to `.git/hooks/pre-commit`

### `archive/`
Archived scripts organized by type — completed migrations, deprecated CLI tools, one-off session scripts.

---

## Adding New Scripts

1. **Is it operational?** Put it in `ops/`
2. **Is it a dev/CI utility?** Put it in `dev/`
3. **Is it a test?** Put it in `tests/`
4. **Is it one-off?** Plan to archive after use
5. **Document it** in this README
6. **Consider MCP** — Can this be an MCP tool instead?

---

## Service Management

On a macOS LaunchAgent install (under Docker Compose, use
`docker compose restart governance-mcp` and `docker compose logs -f governance-mcp`):

```bash
# Restart governance-mcp
launchctl unload ~/Library/LaunchAgents/com.unitares.governance-mcp.plist
launchctl load ~/Library/LaunchAgents/com.unitares.governance-mcp.plist

# Check logs
tail -f data/logs/mcp_server.log
tail -f data/logs/mcp_server_error.log
```
