# 6 · Operating

[← Reading the record](05-reading-the-signals.md) · [Manual index](README.md) · [Next: Troubleshooting →](../guides/TROUBLESHOOTING.md)

Operator orientation and everyday maintenance. For full production procedures,
use [`../operations/OPERATOR_RUNBOOK.md`](../operations/OPERATOR_RUNBOOK.md).

## 6.1 Database ownership

**PostgreSQL is the durable system of record for governance data** —
identity records, session bindings, onboard pins, identity anchors, OAuth state,
provider cooldowns, agent state, audit events, discoveries, dialectic,
calibration, tool usage, and lease-plane state. There is no SQLite. Redis is an
optional opt-in acceleration cache (disabled unless `REDIS_URL` or
`REDIS_ENABLED=1` is set).

```
PostgreSQL (5432)                Redis (6379, optional opt-in)
  durable identity rows            optional acceleration cache
  core.session_bindings / core.onboard_pins / core.identity_anchors
  core.oauth_state / core.provider_cooldowns
  core.agent_state
  audit.events / audit.outcome_events
  knowledge.discoveries / knowledge.discovery_edges
  core.dialectic_sessions / core.dialectic_messages
  core.calibration
  audit.tool_usage
  lease_plane.* (lease plane state)
```

Keep the single-Postgres / schema-isolation model — do **not** add extra
PostgreSQL instances, databases, or migration layers
([`../operations/database_architecture.md`](../operations/database_architecture.md)).
Current schema: [`db/postgres/schema.sql`](../../db/postgres/schema.sql) and
[`db/postgres/migrations/`](../../db/postgres/migrations/) (archived 2026-04-10
snapshot: [`../operations/archive/DATA_NOTES.md`](../operations/archive/DATA_NOTES.md)).

## 6.2 Resident agents

A fresh install has **no configured resident fleet**. Optional residents
integrate via MCP, REST, or [`unitares-sdk`](../../agents/sdk/); the
[reference implementations](../../agents/README.md) in the repo are examples
only and are not enabled by checkout. Configure your deployed set through
`UNITARES_RESIDENTS` and an optional progress manifest
([`../operations/resident-roster.md`](../operations/resident-roster.md)),
keeping names, hosts, schedules, and service configs in your deployment repo.

## 6.3 Security posture

UNITARES has run in production since November 2025 on a **single-operator
fleet**. Defaults assume a trusted operator network; multi-tenant or
internet-facing deployments require stronger auth (set bearer/OAuth gates and
host allowlists before exposing anything). See
[`../SCOPE_AND_THREAT_MODEL.md`](../SCOPE_AND_THREAT_MODEL.md#scope-and-threat-model)
for adversarial boundaries and the open gap in sustained adversarial testing,
and [`SECURITY.md`](../../.github/SECURITY.md) for vulnerability
reports.

- Services bind `127.0.0.1` by default; network exposure is explicit
  ([§3.5](03-running-the-server.md#35-exposing-beyond-loopback)).
- The lease plane **fails closed** when `LEASE_PLANE_BEARER_TOKEN` is unset.
  Compose ships a fixed development token — replace it before exposing port
  `8788`.
- Agent identity uses keyed `client_session_id` bindings and HMAC-signed
  `continuity_token` proofs (with Ed25519 attestations on lease-plane
  mutations), separate from transport bearer auth
  (`UNITARES_MCP_BEARER_TOKENS`).
- The dashboard at `/dashboard` reads through the server's REST API, never
  PostgreSQL directly, authenticating via REST token or passkey
  ([§3.4](03-running-the-server.md)).

For a shared deployment, replace Compose's development Ed25519 seed in
`UNITARES_LEASE_ATTESTATION_SIGNING_KEY`, set a stable
`UNITARES_LEASE_ATTESTATION_ISSUER`, and list each trusted peer's issuer-to-HTTPS
`/v1/lease-holder/keys` entry in `UNITARES_LEASE_TRUSTED_ISSUERS` (up to 32 for
`/v1/lease/*`; `/v1/msg/*` and `/v1/dialectic/*` stay single-issuer until their
tables persist issuer). Never copy private seeds or continuity tokens into the
lease plane.

## 6.4 Tuning governance thresholds

In default progressive mode, read thresholds with
`use_tool(tool_name="config", arguments={"action": "get"})` and adjust them
with `use_tool(tool_name="config", arguments={"action": "set", "thresholds": {...}})`
(writes require a bound session carrying the operator-granted `admin` tag;
overrides live in memory and reset on restart). Defaults and margin math live
in [`config/governance_config.py`](../../config/governance_config.py). Leave
defaults alone until the falsifiability harness
([chapter 5](05-reading-the-signals.md#reading-the-instrument-and-evaluating-its-uses))
shows a change helps on your fleet.

## 6.5 The operations doc map

| Doc | When you need it |
|---|---|
| [`README.md`](../operations/README.md) | Full index of operations docs |
| [`OPERATOR_RUNBOOK.md`](../operations/OPERATOR_RUNBOOK.md) | Primary production runbook |
| [`OFFLINE_EXPORT.md`](../operations/OFFLINE_EXPORT.md) | Offline record export format, deviations, verification, and OTLP replay |
| [`deployment-env-overlay.md`](../operations/deployment-env-overlay.md) | Keeping deployment-specific settings outside the checkout |
| [`cloud-deploy-runbook.md`](../operations/cloud-deploy-runbook.md) | Hosting the server on a cloud machine |
| [`RELEASE_PROCESS.md`](../operations/RELEASE_PROCESS.md) | Cutting and promoting releases |
| [`DEFINITIVE_PORTS.md`](../operations/DEFINITIVE_PORTS.md) | Service port assignments |
| [`database_architecture.md`](../operations/database_architecture.md) | Single-Postgres / schema-isolation ownership |
| [`schema.sql`](../../db/postgres/schema.sql) | Current schema (archived 2026-04-10 snapshot: [`archive/DATA_NOTES.md`](../operations/archive/DATA_NOTES.md)) |
| [`DEPLOYMENT_DATA_CAVEAT.md`](../operations/DEPLOYMENT_DATA_CAVEAT.md) | Limits of cited deployment counts |
| [`resident-roster.md`](../operations/resident-roster.md) | Configuring the resident set |
| [`branch-hygiene-runbook.md`](../operations/branch-hygiene-runbook.md) | Resident branch-hygiene sweep |
| [`lease-plane-operator-runbook.md`](../operations/lease-plane-operator-runbook.md) | Elixir lease-plane operations |
| [`github-workflow-conventions.md`](../operations/github-workflow-conventions.md) | Branch naming and draft-PR delivery contract |

## 6.6 Multi-agent coordination (advanced)

Fleets that coordinate across writers use the **CIRS protocol**
([`../guides/CIRS_PROTOCOL.md`](../guides/CIRS_PROTOCOL.md)) for handoff
messages and the Elixir/OTP **lease plane** (port `8788`) for single-writer
surfaces. Neither is required for a basic governed fleet.

- **Verify the coordination boundary:** `make coordination-demo` onboards two
  participants, rejecting A's request-bound attestation when it claims B's
  UUID, refusing replay of a captured attestation, acquiring `maintenance:/`,
  refusing a second holder, transferring ownership via identity-checked
  mutations, and releasing it. Give it both governance and lease-plane ports
  when non-default: if only one port is overridden and the other is unset, it
  exits `2` rather than silently targeting a default port.
- **Multi-issuer lease boundaries:** lease rows (`/v1/lease/*`) persist
  verified `(holder_issuer, holder_subject)` principals across up to 32 trusted
  issuers in `UNITARES_LEASE_TRUSTED_ISSUERS`. With multiple issuers
  configured, `POST /v1/lease/handoff/offer` requires `to_holder_issuer`
  (optional on single-issuer installs), while `/v1/msg/*` and `/v1/dialectic/*`
  still permit at most one trusted issuer for `lat.v1.` attestations (returning
  `503 identity_verification_unavailable` otherwise) until their tables persist
  issuer attribution. Multi-issuer lease checks do not establish cross-operator
  trust or outcome benefit.
- **File leases in agent clients:** with the
  [governance plugin](https://github.com/cirwel/unitares-governance-plugin),
  Claude Code and Codex claim and release a lease around each file edit so
  concurrent writers cannot overwrite each other. Compose defaults work out of
  the box; if you override `LEASE_PLANE_BEARER_TOKEN` in `.env`, mirror it in
  `~/.config/unitares/secrets.env` (or `UNITARES_SECRETS_ENV`).
- **Additional live checks:** `make demo` sends six warmup check-ins to verify
  identity and telemetry wiring (not self-relative scoring or predictive
  value); `make demo-record` walks the three-agent shared-record flow (finding,
  supersede, graded outcome, unbound search, declared lineage).

## 6.7 Updates and backups

One-command installs update with `uvx unitares stop`, then
`uvx --refresh unitares` (taking an automatic pre-migration backup). Homebrew
uses its own
[updater](../install/CHOOSING_INSTALLATION.md#control-a-configured-homebrew-installation).

### Docker

Check for a newer published release and upgrade:

```bash
./scripts/unitares update --check
./scripts/unitares update
```

`update` resolves the latest release (or `--to <tag>`), prints current and
target versions, and prompts before modifying anything (`--yes` skips the
prompt; `--check` only reports). It manages only this checkout's Compose stack
and refuses without modifying code or schema when:

- tracked files have local changes, or `db/postgres` contains untracked files;
- the database schema is newer than the target release (downgrades are
  unsupported; checked after fetching the tag and starting PostgreSQL);
- this machine runs a macOS LaunchAgent
  ([§3.7](03-running-the-server.md#37-run-at-login-macos-launchagent)).

On confirmation, `update` checks out the target, stops `governance-mcp` and
`lease-plane`, starts PostgreSQL, and — if migrations are pending — writes a
`0600` gzipped SQL dump to
`~/.unitares/backups/unitares-<time>-before-<tag>.sql.gz` (or
`UNITARES_BACKUP_DIR`) before running `scripts/dev/apply_migrations.py` inside
the DB container, then rebuilds, restarts, and verifies `/health/deep`
(`healthy` or `moderate`). If the dump fails, nothing migrates. On migration or
rebuild failure before crossing the protected dialectic schema frontier
(migrations 077 and 078), `update` rolls back and rebuilds the previous
release; if 077 or 078 was crossed (or the schema version cannot be read), it
leaves the target checked out with writers stopped for forward repair.

Upgrading from v3.3.0 or earlier requires checking out the target tag first so
the new `update` script supplies the 077/078 quiescence attestation:

```bash
git fetch --depth 1 --no-tags origin "+refs/tags/vX.Y.Z:refs/tags/vX.Y.Z"
git checkout --detach vX.Y.Z
docker compose up -d --build --wait postgres-age   # only from a release before v3.0.0
./scripts/unitares update --to vX.Y.Z
```

On this manual path, if `update` stops before protected migrations (077/078 for
v3.4.0), it restarts from the checked-out Compose file; check out the previous
release and run `docker compose up -d --wait` to roll back.

Pre-migration dumps are created only when migrations run, are never pruned
automatically, and do not replace a scheduled `pg_dump` backup routine.

### Updating a bare-metal or LaunchAgent install

Run the equivalent steps manually from a clean checkout with no untracked files
under `db/postgres` (the runner applies every `NNN_*.sql` in
`db/postgres/migrations/`):

```bash
export DB_POSTGRES_URL="postgresql://localhost:5432/governance"
git status --porcelain --untracked-files=no     # must print nothing
git ls-files --others --exclude-standard -- db/postgres   # must print nothing
PREV=$(git rev-parse HEAD)                      # the release you are leaving
TAG="v$(curl -fsSL https://raw.githubusercontent.com/cirwel/unitares/master/PUBLISHED_VERSION)"
echo "$TAG"                                     # the newest release; set TAG yourself to pick another
git fetch --depth 1 --no-tags origin "+refs/tags/$TAG:refs/tags/$TAG"
```

Verify this is not a downgrade (stop if the DB version on line 1 exceeds the
target's newest migration on line 2):

```bash
psql "$DB_POSTGRES_URL" -Atqc "SELECT COALESCE(MAX(version), 0) FROM core.schema_migrations"
git ls-tree --name-only "$TAG" -- db/postgres/migrations/ \
  | sed -n 's|.*/\([0-9][0-9]*\)_[^/]*\.sql$|\1|p' | sort -n | tail -n 1 | sed 's/^0*//'
```

Stop both services, confirm no LaunchAgent, process, or listener remains, then
check out `$TAG` and update dependencies:

```bash
launchctl unload ~/Library/LaunchAgents/com.unitares.governance-mcp.plist   # if you use it
launchctl unload ~/Library/LaunchAgents/com.unitares.lease-plane.plist      # if you use it
launchctl list | grep -E 'com\.unitares\.(governance-mcp|lease-plane)'    # must print nothing
pgrep -fl 'src/mcp_server\.py|mix run --no-halt'                          # must print nothing
lsof -nP -iTCP:8767 -iTCP:8788 -sTCP:LISTEN                               # must print nothing
git checkout --detach "$TAG"
source .venv/bin/activate
# Releases before the requirements/ folder keep this file at the root.
requirements=requirements/full.txt
[ -f "$requirements" ] || requirements=requirements-full.txt
pip install -r "$requirements" -c constraints.txt
```

Back up, dry-run, and apply migrations (do not migrate unless `backup ok`
prints; pass `--dialectic-writers-quiesced` only with all writers stopped):

```bash
mkdir -p ~/.unitares/backups && chmod 700 ~/.unitares/backups
( set -o pipefail; umask 077
  pg_dump "$DB_POSTGRES_URL" | gzip > ~/.unitares/backups/unitares-$(date +%Y%m%d-%H%M%S)-before-$TAG.sql.gz ) \
  && echo "backup ok"
python3 scripts/dev/apply_migrations.py --db-url "$DB_POSTGRES_URL"
python3 scripts/dev/apply_migrations.py --db-url "$DB_POSTGRES_URL" --apply --dialectic-writers-quiesced
```

If upgrading a pre-cutover LaunchAgent or bare-metal install that used Redis for
sessions, onboard pins, or OAuth state (including owner-local `deploy-mcp.sh`
restarts), reconcile Redis into PostgreSQL while writers are still stopped
before loading the plist or restarting (pass `--delete-migrated` only when
retiring Redis rather than keeping `REDIS_URL` configured; add `--prefer-redis`
if pre-cutover `SHADOW=1` rows diverge):

```bash
python3 scripts/migration/migrate_redis_to_postgres.py            # keeping Redis configured
# or, when retiring Redis:
python3 scripts/migration/migrate_redis_to_postgres.py --delete-migrated
```

Merge any `git diff "$PREV" "$TAG" -- scripts/ops/com.unitares.governance-mcp.plist`
changes into your installed plist by hand — re-rendering from
[§3.7](03-running-the-server.md#37-run-at-login-macos-launchagent) overwrites
tokens, secrets, and `DB_POSTGRES_URL`. If the lease plane runs from a separate
deploy checkout ([runbook](../operations/lease-plane-operator-runbook.md)),
advance it to `$TAG` before loading its plist:

```bash
plutil -extract WorkingDirectory raw ~/Library/LaunchAgents/com.unitares.lease-plane.plist
LP=$(git -C "$(plutil -extract WorkingDirectory raw ~/Library/LaunchAgents/com.unitares.lease-plane.plist)" rev-parse --show-toplevel)
git -C "$LP" fetch --depth 1 --no-tags origin "+refs/tags/$TAG:refs/tags/$TAG"
git -C "$LP" checkout --detach "$TAG"
```

Restart and verify deep health (`healthy` or `moderate`) plus lease-plane
`build_sha`:

```bash
launchctl load ~/Library/LaunchAgents/com.unitares.governance-mcp.plist   # or: python src/mcp_server.py --port 8767
launchctl load ~/Library/LaunchAgents/com.unitares.lease-plane.plist      # if you stopped it
./scripts/unitares health
curl -s http://localhost:8767/health/deep
curl -s http://127.0.0.1:8788/health; git rev-parse --short "$TAG^{commit}"   # if you run the lease plane
```

On migration failure, check the schema version with the `psql` query above
before restarting anything: if neither 077 nor 078 was crossed during this
update, roll back with `git checkout --detach "$PREV"`, reinstall dependencies,
and restart; if either was crossed (or the version cannot be read), stay on
`$TAG`, fix the error, and rerun `--apply` (or restore the backup).

### The agent plugin

Update the [governance plugin](https://github.com/cirwel/unitares-governance-plugin)
in each client after upgrading the server, then start a new session (or run
`/reload-plugins` in Claude Code; review updated hooks under `/hooks` in Codex):

```bash
# Claude Code
claude plugin marketplace update unitares-governance
claude plugin update unitares-governance@unitares-governance

# Codex
codex plugin marketplace upgrade unitares-governance
```

### Reinstalling and side-by-side installs

Compose keeps volumes under the checkout's project name (`unitares`):

- **Switch checkouts (keep data):** run `docker compose down` (without `-v`) in
  the old checkout.
- **Clean wipe:** run `docker compose down -v` in the old checkout first.
- **Side-by-side install:** set `COMPOSE_PROJECT_NAME` in the new checkout's
  `.env` and run `docker compose down` (without `-v`) in the first checkout so
  fixed `container_name` values do not collide (`stop` is insufficient because
  stopped containers keep their names and `restart: unless-stopped` revives
  them on Docker daemon restart).

## 6.8 Exporting the record for offline reading

`unitares export` writes an offline, read-only export of the governance record
directly from PostgreSQL via `psql` (safe with the server stopped; never
selects credential columns or EISV values). Each bundle emits two legibility
formats — hash-chained sessions shaped after the individual Internet-Draft
`draft-sharif-agent-audit-trail-11` (not a standard) and OTLP/JSON traces/logs
under OpenTelemetry GenAI semantic conventions v0.1.0 (status Development) —
alongside scrubbed `content.jsonl` text and a `MANIFEST.json` sha256 index:

```bash
./scripts/unitares export --agent <uuid> --out ./record-export
./scripts/unitares export --all --since 2026-12-01 --until 2026-12-08 --out ./week-export
./scripts/unitares export verify ./record-export
```

Homebrew installs run the same commands as `unitares export`.

**Integrity boundary:** a passing `verify` shows only that the files match
`MANIFEST.json` and each chain is internally consistent. Nothing is signed, so
anyone who edits a bundle can recompute every hash and pass `verify`. Post-export
edits appear only when `MANIFEST.json`'s sha256 (printed by both `export` and
`verify`) or a chain's `session_hash` is compared with a copy kept elsewhere
since the export; neither shows that database rows were complete or accurate.

Full specification — scope flags, DSN/password forwarding, bundle layout, row
mappings, declared AAT/OTLP deviations, scrubbing rules, verification checks,
and Collector replay backends (Jaeger/Tempo, Langfuse, Arize Phoenix) — lives
in [`../operations/OFFLINE_EXPORT.md`](../operations/OFFLINE_EXPORT.md).

---

[← Reading the record](05-reading-the-signals.md) · [Manual index](README.md) · [Next: Troubleshooting →](../guides/TROUBLESHOOTING.md)
