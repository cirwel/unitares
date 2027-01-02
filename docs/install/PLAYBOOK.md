# UNITARES Advanced Bare-Metal Install Playbook (macOS)

> **This is the advanced source-checkout path for working on UNITARES itself.**
> For a regular desktop install on macOS or Linux, use the one-command install
> (`uvx unitares`) in the [installation manual](../manual/02-install.md#on-your-own-machine).
> For containers or shared servers, use the
> [Docker quickstart](../manual/02-install.md#on-a-server). For packaged native
> `launchd` services on Apple Silicon Macs, see the optional
> [Homebrew preview](https://github.com/cirwel/homebrew-unitares). Do not apply
> this page's manual extension builds or pip commands inside a Homebrew keg.

**Goal:** take a blank macOS install to a state where the governance MCP server is serving on `http://localhost:8767`, an MCP client can perform a check-in successfully, and the dashboard is reachable.

**Audience:** anyone with admin on a Mac and shell familiarity. No prior knowledge of Unitares, EISV, AGE, or the project's history is assumed.

**This doc is grep-verifiable** against `docs/install/cross-machine-surface.md`. If a step claims a value that isn't either (a) the canonical default in source or (b) something the playbook tells you to set, it's a bug — file an issue.

---

## What you'll have when you're done

- Homebrew PostgreSQL 17 (`pgcrypto`, `pg_trgm`; optional `pgvector` for `bge-m3`/HNSW) with a `governance` database initialized and Apache AGE retired (source of truth for identities, session bindings, onboard pins, identity anchors, OAuth state, and cooldowns).
- Pure-NumPy local semantic search (`UNITARES_EMBEDDING_RUNTIME=numpy`) requiring no PyTorch or compiled PostgreSQL extensions.
- (Optional) Redis running locally as an opt-in acceleration cache (disabled by default unless `REDIS_URL` or `REDIS_ENABLED=1` is set).
- `python src/mcp_server.py` running on `127.0.0.1:8767`, listening on the MCP transport (`/mcp/`), REST (`/v1/tools/call`), and the dashboard (`/dashboard`).
- A successful round-trip: fresh session → check-in → verdict.
- (Optional) A LaunchAgent so the server restarts at login.

---

## Prerequisites

| Requirement | Why | How to check |
|------------|-----|--------------|
| macOS 12+ (Monterey or newer) | Homebrew formulae for PG 17 + Apple Silicon support | `sw_vers -productVersion` |
| Homebrew | Package manager | `brew --version` (if missing, see [brew.sh](https://brew.sh)) |
| Xcode Command Line Tools *(optional)* | Only needed if compiling optional `pgvector` from source for `bge-m3`/HNSW | `xcode-select -p` (should print a path; if not, `xcode-select --install`) |
| ~2 GB free disk | Postgres data dir + Python venv | `df -h ~` |
| Network access to GitHub + PyPI + Homebrew | For installs | — |

**Architecture note:** the playbook works on both Apple Silicon (`arm64`) and Intel (`x86_64`). It uses `$(brew --prefix postgresql@17)` everywhere instead of hardcoding `/opt/homebrew/...`, so you don't need to know which machine you're on.

---

## Step 1 — Install Homebrew packages

```bash
brew install postgresql@17 python@3.14 git
export PATH="$(brew --prefix postgresql@17)/bin:$PATH"
brew services start postgresql@17
# Optional acceleration cache (off by default):
# brew install redis && brew services start redis
```

The [Homebrew core pgvector formula](https://github.com/Homebrew/homebrew-core/blob/HEAD/Formula/p/pgvector.rb)
supports PostgreSQL 17 and 18 and currently declares both as build/test
dependencies. Building or testing that formula can install PostgreSQL 18 as
well. If you opt into `pgvector` in Step 2, this playbook builds it against
PostgreSQL 17 explicitly so it does not pull a second major version.
PostgreSQL 17's bin directory also selects the matching `psql` and `createdb`
commands for the later steps.

**Expected:**

```bash
pg_isready -h localhost -p 5432
# /tmp:5432 - accepting connections
```

**If `pg_isready` says "no response":** wait 5 seconds (Postgres takes a moment to start) and retry. If still failing, `brew services list | grep postgresql` should show `started`. If it says `error`, run `brew services restart postgresql@17` and check `~/Library/Logs/Homebrew/postgresql@17/server.log`.

**Optional Redis cache:** PostgreSQL holds durable session bindings, onboard
pins, identity anchors, OAuth state, and provider cooldowns without Redis. Only
install and start Redis if you want the optional acceleration cache (enable it
with `REDIS_URL=redis://127.0.0.1:6379/0` or `REDIS_ENABLED=1`, and verify with
`redis-cli ping` → `PONG`).

**Upgrading an existing native / Homebrew install with Redis:** if your prior
install ran Redis on `localhost:6379` with `REDIS_URL` unset, **stop all
UNITARES server writers first** (e.g. `brew services stop unitares` — plus
`brew services stop unitares-lease-plane` if running — or
`launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/com.unitares.governance-mcp.plist`)
while keeping PostgreSQL and Redis running so live OAuth refresh rotations
cannot race the scan. Then apply database migrations, run the migration tool,
start the upgraded PostgreSQL-primary server, and stop/retire Redis:

```bash
# 1. Stop UNITARES server writers first (keep PostgreSQL & Redis running)
#    e.g. brew services stop unitares && brew services stop unitares-lease-plane  (or launchctl bootout ...)
# 2. Apply migrations 090 and 091 (idempotent), then migrate live Redis keys into PostgreSQL:
psql "$DB_POSTGRES_URL" -v ON_ERROR_STOP=1 -f db/postgres/migrations/090_durable_runtime_state.sql
psql "$DB_POSTGRES_URL" -v ON_ERROR_STOP=1 -f db/postgres/migrations/091_identity_anchors.sql
python3 scripts/migration/migrate_redis_to_postgres.py \
  --redis-url redis://127.0.0.1:6379/0 \
  --database-url "$DB_POSTGRES_URL" \
  --delete-migrated
# 3. Start the upgraded PostgreSQL-primary server (e.g. brew services start unitares), then stop/retire Redis.
```

If keeping `REDIS_URL=redis://127.0.0.1:6379/0` in `native.env` (or `.env`)
during a rolling cutover, **still** quiesce writers, apply migrations, and run
that pre-start reconciliation pass **without** `--delete-migrated` (adding
`--prefer-redis` if pre-cutover `SHADOW=1` divergence is reported) before
starting the PostgreSQL-primary server so stale PostgreSQL shadow rows cannot
outrank Redis on restart. (On Docker Compose installs, `./scripts/unitares
update` performs this reconciliation automatically.)

---

## Step 2 — (Optional) Build pgvector against PostgreSQL 17

Standard PostgreSQL 17 (`pgcrypto`, `pg_trgm`, both shipped in stock contrib)
plus `UNITARES_EMBEDDING_RUNTIME=numpy` requires **no compiled extensions** —
Apache AGE is retired, and pure-NumPy MiniLM runs semantic search over plain
PostgreSQL `real[]` columns. Skip straight to Step 3 unless you want `pgvector`
for `bge-m3` / HNSW semantic search.

If you do want `pgvector`, build pgvector 0.8.7 against PostgreSQL 17's
`pg_config`, following its
[source installation instructions](https://github.com/pgvector/pgvector/tree/v0.8.7#installation).
Use a new source directory; the following path is a suggested durable build
location, not a managed UNITARES installation:

```bash
export PG_CONFIG="$(brew --prefix postgresql@17)/bin/pg_config"
mkdir -p "$HOME/src"
git clone --depth 1 --branch v0.8.7 https://github.com/pgvector/pgvector.git "$HOME/src/pgvector-0.8.7"
(
  cd "$HOME/src/pgvector-0.8.7" &&
  make PG_CONFIG="$PG_CONFIG" &&
  make install PG_CONFIG="$PG_CONFIG"
)
```

**Expected:** the build and install finish successfully, and PostgreSQL 17's
extension files exist:

```bash
ls "$("$PG_CONFIG" --pkglibdir)/vector.dylib"
ls "$("$PG_CONFIG" --sharedir)/extension/vector.control"
```

These steps install extension files only. Step 3 enables the extensions in the
new database. On an existing installation, inspect any installed vector files
before replacing them; do not mix a Homebrew-managed extension with a manual
install. A PostgreSQL major-version upgrade requires rebuilding `pgvector`
against that version's `pg_config`.

---

## Step 3 — Create the database, install extensions, apply schema

Use bootstrap only for a new, empty database. It is not an upgrade or retry
command: the base schema contains objects that cannot be created twice. If
initialization stops after applying some SQL, preserve the log and follow
[interrupted bootstrap recovery](#recovering-an-interrupted-native-bootstrap)
instead of repeating this step.

```bash
set -e
git clone https://github.com/cirwel/unitares.git
cd unitares

createdb -h localhost -p 5432 governance

export DB_POSTGRES_URL="postgresql://localhost:5432/governance"
export UNITARES_KNOWLEDGE_BACKEND=postgres
export UNITARES_EMBEDDING_RUNTIME=numpy

# Mark only the database just created successfully above, never an existing DB.
export UNITARES_INSTALL_ID="$(python3 -c 'import uuid; print(uuid.uuid4())')"
psql -X "$DB_POSTGRES_URL" -v ON_ERROR_STOP=1 -v install_id="$UNITARES_INSTALL_ID" <<'SQL'
SELECT format('COMMENT ON DATABASE %I IS %L', current_database(),
              'unitares-install:' || :'install_id' || ':prepared') \gexec
SQL
./scripts/install/bootstrap_postgres.sh --apply --install-id "$UNITARES_INSTALL_ID"
```

**Expected:** each `psql` prints zero errors. Verify:

```bash
psql "$DB_POSTGRES_URL" -c "SELECT extname, extversion FROM pg_extension WHERE extname IN ('pgcrypto', 'pg_trgm', 'vector') ORDER BY extname;"
#  extname  | extversion
# ----------+-----------
#  pg_trgm  | <installed version>
#  pgcrypto | <installed version>
#  vector   | <optional; present if Step 2 was run>
```

**On Homebrew Postgres**, the `postgres` superuser doesn't exist by default — your macOS username is the superuser, and the connection above (no user, no password) uses local trust auth. If you see `role "postgres" does not exist`, that's the reason; the URL above already omits the user/password.

> **Upgrading a pre-retirement Homebrew install:** Fresh packaged Homebrew
> installs write `UNITARES_EMBEDDING_RUNTIME=numpy` into `native.env` out of
> the box, whereas `unitares update` intentionally preserves existing
> `native.env` files untouched — add `UNITARES_EMBEDDING_RUNTIME=numpy` to
> `$(brew --prefix)/etc/unitares/native.env` if you want pure-NumPy MiniLM
> enabled after upgrading. If your database still has Apache AGE in
> `pg_extension`, keep `apache-age` installed until you verify migration `089`
> and a backup, then run `psql -X -d unitares -c "DROP EXTENSION IF EXISTS age CASCADE;"`
> before `brew uninstall apache-age` (otherwise future `pg_dump` backups fail).

---

## Step 4 — Python virtualenv and dependencies

```bash
python3.14 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements/full.txt -c constraints.txt
```

`-c constraints.txt` pins the dependencies where CI/production drift has
actually bitten, so a fresh install resolves what the project is tested and
deployed against rather than whatever is newest on PyPI today. The `mcp` pin
is the one that bites: omit `-c` and pip resolves whatever the declared range
allows, and an `mcp` release other than the one `constraints.txt` carries can
break the client transport the server and SDK connect over while the install
itself still reports success. The `mcp==` line in `constraints.txt` is the
source of truth for that version. If you are installing over an existing
environment, note that a constraint does not downgrade an already-present
package — see the header of `constraints.txt`.

**Expected:** all packages install cleanly. The EISV ODE engine (`governance_core/`) lives directly in this repo — no separate install step.

The ODE engine and its numerical dependencies are required by the current runtime.
There is no supported behavioral-only startup mode. The previously documented
`UNITARES_DISABLE_ODE` variable is not read by the runtime and has no effect;
setting it does not skip the engine or its dependencies.

Behavioral assessment owns the post-warmup verdict, but ODE-derived inputs,
warmup fallback, and structural pause gates remain part of the pipeline. See
[How EISV is actually computed](../EISV_COMPUTATION.md) for the current coupling.

---

## Step 5 — Start the server

```bash
python src/mcp_server.py --port 8767
```

**Expected:** within 3 seconds you see log lines ending with something like:

```
Uvicorn running on http://127.0.0.1:8767
```

The server binds to `127.0.0.1` only by default — it is not reachable from your LAN. That's intentional; see the *Optional: expose on LAN* section if you need otherwise.

---

## Step 6 — Verify (the acceptance test)

In a second terminal:

```bash
# Health
curl -s http://127.0.0.1:8767/health/live
# {"status":"alive"}

# Exercise the real REST wrapper and preserve its returned session binding
./scripts/unitares health
./scripts/unitares onboard install-smoke "bare-metal install verification" force
./scripts/unitares call process_agent_update '{"response_text": "bare-metal install verified", "complexity": 0.2, "confidence": 0.9}'

# Dashboard
open http://127.0.0.1:8767/dashboard
```

**You're done when:** the dashboard loads, the CLI prints a UUID and a verdict,
and there are no error log lines from the server in your first terminal (and if
you enabled the optional Redis cache, `redis-cli ping` prints `PONG`).

---

## Step 7 — (Optional) Connect an MCP client (Claude Code, Codex, Claude Desktop, …)

Follow [`docs/integration/MCP_CLIENTS.md`](../integration/MCP_CLIENTS.md) for the
current client-specific command or configuration. That document is the one
canonical source; this playbook intentionally does not duplicate client JSON.

Once the client connects and calls `start_session`, the server logs record that
fresh process identity. That is the full acceptance: stranger box → working
governance fleet of one.

---

## Optional: install as a LaunchAgent (auto-start at login)

```bash
# 1. Render the template with your paths and a generated secret token
sed -e "s|/PATH/TO/UNITARES|$PWD|g" \
    -e "s|/PATH/TO/PYTHON3|$PWD/.venv/bin/python|g" \
    -e "s|/YOUR/HOME|$HOME|g" \
    -e "s|GENERATE_YOUR_OWN_TOKEN|$(openssl rand -hex 32)|g" \
    -e "s|GENERATE_YOUR_OWN_SECRET|$(openssl rand -hex 32)|g" \
    -e "s|postgresql://postgres:postgres@localhost:5432/governance|postgresql://localhost:5432/governance|g" \
    scripts/ops/com.unitares.governance-mcp.plist \
    > ~/Library/LaunchAgents/com.unitares.governance-mcp.plist

# 2. Load it
launchctl load ~/Library/LaunchAgents/com.unitares.governance-mcp.plist

# 3. Verify
launchctl list | grep unitares
curl -s http://127.0.0.1:8767/health/live
```

The plist's other tunables (DB DSN, allowed hosts, log paths) are inline in the rendered file, most of them in the `EnvironmentVariables` block at the bottom. Defaults bind loopback-only; the last `sed` expression above swaps the template's `postgres:postgres` DSN for the trust-auth Postgres connection from Step 3.

---

## Optional: expose on LAN or via a tunnel

The server defaults to `127.0.0.1`. To expose:

```bash
# LAN — bind all interfaces, allow your LAN's Host header
export UNITARES_BIND_ALL_INTERFACES=1
export UNITARES_MCP_ALLOWED_HOSTS="<your-lan-ip>:*,<your-hostname>.local"
export UNITARES_MCP_ALLOWED_ORIGINS="http://<your-lan-ip>:*"
python src/mcp_server.py --port 8767
```

For a Cloudflare tunnel: see `docs/operations/OPERATOR_RUNBOOK.md`. Anything beyond loopback should also have `UNITARES_MCP_BEARER_TOKENS` set; otherwise REST is open. Note that REST posture follows `UNITARES_REST_STRICT`, which defaults to that bearer being configured — so setting the bearer closes REST too *unless* you deliberately set `UNITARES_REST_STRICT=0` to keep the trusted-network branch for local callers.

---

## Troubleshooting

| Symptom | Likely cause | Fix |
|---------|-------------|-----|
| `pg_isready: no response` | Postgres not started | `brew services restart postgresql@17`, wait, retry |
| `redis-cli ping` does not return `PONG` (optional Redis enabled) | Redis not started | `brew services restart redis`, wait, retry |
| `psql: error: connection to server ... failed: FATAL: role "postgres" does not exist` | Homebrew Postgres uses your username | Export the trust-auth DSN from Step 3; do not add a synthetic `postgres` role just to satisfy a stale default |
| `Address already in use` on port 8767 | Server already running | `lsof -i :8767` — stop the duplicate or use `--port 18767` and set `UNITARES_URL=http://127.0.0.1:18767` |
| `relation "agents" does not exist` on first call | Wrong database or incomplete initialization | Confirm the configured database; use Step 3 only for an empty database, otherwise follow [interrupted bootstrap recovery](#recovering-an-interrupted-native-bootstrap) |
| Syntax error at `:` after migration 062 commits | The 3.4.0 bootstrap used `psql -c` for a variable-expanded checksum update | Preserve the committed schema and follow [interrupted bootstrap recovery](#recovering-an-interrupted-native-bootstrap); the bootstrap fix ships in 3.5.0 |
| Dashboard loads but is empty | Expected — no agents yet | Run the CLI onboarding commands in Step 6 |

For more, see `docs/guides/TROUBLESHOOTING.md`.

### Recovering an interrupted native bootstrap

Do not rerun bootstrap, drop the database, or delete migration records to make
initialization start again. A failure after a migration's `COMMIT` can leave
that migration applied even though the bootstrap command exited nonzero.
Repeating the base schema can fail on an existing trigger before reaching any
pending migrations.

Keep the bootstrap log and identify the exact source release or installed
package that produced it. Confirm `DB_POSTGRES_URL` names the affected database.
Stop both the server and lease plane, verify their processes and listening
ports are gone, and take a successful database backup as described in
[the native update procedure](../manual/06-operating.md#updating-a-bare-metal-or-launchagent-install).
Do not start either writer until recovery and verification succeed.

For the known 3.4.0 failure immediately after migration 062, the base schema and
062 have committed; the subsequent checksum update failed. Inspect the log and
`core.schema_migrations` to confirm that state before continuing. Use the
affected release's migration runner to apply only pending migrations. For a
source install, prepare the Python environment in Step 4 first; from that
checkout, with its virtualenv active:

```bash
python3 scripts/dev/apply_migrations.py --db-url "$DB_POSTGRES_URL" &&
python3 scripts/dev/apply_migrations.py --db-url "$DB_POSTGRES_URL" --apply --dialectic-writers-quiesced &&
python3 scripts/dev/apply_migrations.py --db-url "$DB_POSTGRES_URL" --check
```

The quiescence flag attests that both writers are stopped; the tool does not
stop them for you. For a packaged install, use the installed package's Python
environment and `scripts/dev/apply_migrations.py`, not an unrelated checkout.
The interrupted migration's checksum can remain NULL: that means its content
cannot be verified from the registry. Do not backfill it from today's file and
claim it proves what originally ran. A successful drift check does not remove
that uncertainty. Resume installation and run the Step 6 acceptance checks only
after recovery succeeds.

If initialization failed earlier, the registry is missing, or the runner reports
drift or a partially applied migration, keep the writers stopped and diagnose
that specific state before applying more SQL. This procedure is not a general
repair for an incomplete base schema.

Release maintainers must also run the [native bootstrap and installed-package
acceptance gates](../operations/RELEASE_PROCESS.md#server-release-checklist). These
exercise fresh initialization and interruption recovery on disposable databases;
they are not commands to run against an operator's existing database.

---

## What this playbook deliberately does NOT cover

- **Pi / Lumen side (anima-mcp).** That's a separate install and a separate audit; deferred until cross-machine surface for anima-mcp is grep-checked.
- **Multi-host fleet deployments.** This is a single-host install. Coordinated multi-host setups (governance on one Mac, anima on a Pi, dashboard on a third) require additional networking decisions outside the scope of "smooth install."
- **Custom pgvector versions.** Optional Step 2 pins pgvector `v0.8.7` because that is what the PG17 bare-metal build was tested against; Apache AGE is retired.
- **Production hardening** (TLS, bearer rotation, multi-tenant isolation). Those belong in a separate ops runbook, not in a stranger's first install.

---

## Acceptance test (one-liner)

If you trust the playbook and just want to know it worked:

```bash
./scripts/unitares health \
  && ./scripts/unitares onboard install-smoke "bare-metal smoke" force \
  && ./scripts/unitares call process_agent_update '{"response_text": "bare-metal smoke passed", "complexity": 0.2, "confidence": 0.9}'
```

If those commands print a healthy status, a UUID, and a verdict, the install is
correct (if you enabled the optional Redis cache, also verify `redis-cli ping`
prints `PONG`).
