# Choose one primary UNITARES installation

There is one UNITARES server; configuration switches and Compose overlays turn
optional parts on or off rather than creating separate editions. The one-command
install (`uvx unitares`) starts the local server with its own embedded
PostgreSQL database, semantic search, and file lease service. The Docker
Compose stack runs PostgreSQL, the server, and the separate lease plane in
containers (with Redis strictly opt-in via `--profile redis` and
`REDIS_URL=redis://redis:6379/0`). Choose one
primary installation per machine and connect clients to its endpoint.
Installing a second copy does not migrate the first copy's data or switch its
clients.

## Available paths

- **One command, recommended on your own machine:** `uvx unitares`, on macOS or
  Linux (including WSL). Follow the
  [installation manual](../manual/02-install.md#on-your-own-machine).
- **Docker Compose, recommended on a shared server or CI:** runs PostgreSQL,
  the lease plane, and the server together and keeps data in Docker volumes
  (optional overlays: `docker-compose.core.yml` turns off check-in scoring and
  the lease plane; `docker-compose.full.yml` adds `bge-m3` with `pgvector`
  HNSW; `--profile redis` with `REDIS_URL=redis://redis:6379/0` in `.env`
  enables the optional Redis cache). Follow the
  [installation manual](../manual/02-install.md#on-a-server).
- **Homebrew preview (advanced native `launchd` path for Apple Silicon Macs):**
  the published [cirwel/unitares tap](https://github.com/cirwel/homebrew-unitares)
  installs the native server, lease plane, and PostgreSQL 17 (`pgcrypto` and
  `pg_trgm`, plus optional `pgvector` and optional Redis; Apache AGE is
  retired) without Docker. New desktop Mac users should prefer `uvx unitares`
  above unless they specifically want standalone `launchd` services; follow the
  tap's first-time database steps and [native setup guide](HOMEBREW_SETUP.md)
  when provisioning or maintaining a native Homebrew install. Services run in
  the Homebrew owner's logged-in macOS account. Intel macOS and Linux are
  outside this preview.
- **Native source checkout:** the advanced contributor/developer path for
  working on UNITARES itself, maintained in the
  [source install playbook](PLAYBOOK.md). Its manual extension builds and
  Python environment are separate from the packaged Homebrew installation.

Homebrew provides package installation, private configuration, native service
control and an explicit coordinated updater. Fresh database creation/bootstrap
is an explicit opt-in through `unitares setup --homebrew --provision-db --apply`;
existing databases are never adopted. `unitares update --check` reads the locally cached tap and
database migration plan; `unitares update` refreshes the tap, stops both writers,
writes and verifies a private database backup, upgrades the managed formulae,
re-executes the new package's updater, applies migrations, restores the previous
running/stopped state, and verifies deep health when it restarts writers (or the
schema when they were already stopped). Formula hooks never migrate the database.
The tap still builds from source and does not publish bottles, so it remains a
preview. Choose the path whose operating procedure fits your host.

Search defaults depend on the **version** as well as the installation method.
[Compare the promoted release with current source](../manual/02-install.md#what-your-version-supports)
before configuring local or Docker search. For Homebrew, check the installed
formula and its `native.env`. Upgrades keep existing settings. The search model
cannot answer consultations. [Choose a model](../manual/02-install.md#choose-a-model-optional)
for that separately.

## Before creating another installation

The [managed Docker launcher](../../scripts/install/launch.sh) checks for a
Homebrew `unitares` installation, a native environment file, and the standard
native LaunchAgent. It reports discovered paths. A configured native service
blocks creation of a new Docker checkout; a package alone does not, because
its CLI can be used with Docker. An existing managed Docker checkout with its
own `.env` can still be reused after the usual ownership, origin, release and
clean-checkout validation. Its configuration is preserved. The launcher does
not read credentials from native configuration, stop that installation, or
move its data.

Homebrew is located through `PATH` or its standard macOS/Linuxbrew executable
locations. `UNITARES_NATIVE_ENV` can identify a custom native configuration.
These checks do not discover every source checkout, custom service manager,
remote Docker context, or remote server. Review those explicitly before choosing
an installation. An installed package is reported as installed, not as proof
that its service is running.

Existing UNITARES Docker containers also have an owner checkout. The launcher
refuses containers owned by another checkout, or whose ownership is unknown,
before creating its managed directory. Reuse the owning checkout for updates;
changing directories is not a database migration.

For a deliberate native-plus-Docker test, choose two free alternate ports and
pass `--separate` explicitly:

```sh
curl -fsSL https://raw.githubusercontent.com/cirwel/unitares/master/scripts/install/launch.sh \
  -o launch.sh
GOVERNANCE_HOST_PORT=18767 LEASE_PLANE_HOST_PORT=18788 \
  sh launch.sh --separate
```

Both ports must be distinct, between 1 and 65535, and different from the native
defaults 8767 and 8788. Pick different values if a custom installation already
uses these example ports. This option does not permit taking over another
Docker checkout's fixed container names or volumes.

For a new managed checkout the launcher saves these ports in `.env`, so later
CLI updates keep them. For an existing checkout it requires matching numeric
port assignments in `.env`, optionally surrounded by single or double quotes,
and never rewrites the file. Use `KEY=value` with no `export` prefix or spaces
around `=` or the value. Inline comments and variable expressions are also
rejected because the CLI's port reader does not resolve them. Repeat the same
explicit command to rerun the launcher alongside the native installation.

## Know which server answered

`unitares status` and `unitares status --json` report the endpoint they queried
alongside the running version. A Homebrew CLI can connect to a Docker server or
a remote server; the CLI's package version does not identify that server.
URL credentials and query parameters are omitted from the displayed endpoint.

```sh
UNITARES_URL=http://localhost:18767 unitares status
```

## Control a configured Homebrew installation

The CLI bundled in a Homebrew package selects its native services for `start`,
`stop`, and `logs`. From a source checkout, select them explicitly:

```sh
unitares start --homebrew --check
unitares start --homebrew
unitares logs --homebrew server --no-follow
unitares logs --homebrew lease-plane
unitares stop --homebrew
```

This controls the current macOS user's local Homebrew installation. The
formulae, a private `$(brew --prefix)/etc/unitares/native.env`, and the database
must already be configured. Startup checks port ownership, starts missing
PostgreSQL (and Redis when configured in `native.env`) services, verifies the installed package's schema without
applying migrations, then starts the lease plane and server and checks deep
health. Existing services are reused. `--check` reports the plan without
changing services; it does not claim that an offline database passed its schema
check.

Stop shuts down the server and lease plane and leaves PostgreSQL (and Redis, if running) running.
If startup fails, only writers newly started by that invocation are stopped;
shared dependencies and pre-existing writers are retained. Inspect the error
and logs before retrying. Neither start nor stop upgrades packages, creates a
database, changes configuration, or runs migrations.

This native path uses local PostgreSQL on 5432, the packaged server on 8767,
the lease plane on 8788, and optional Redis on 6379 when configured. Both writers must name the same database with an
explicit URL-encoded username and password. Configure the lease-plane port
consistently in its bind setting and both client URLs. Configuration values
must be single-line literal shell assignments, optionally quoted; shell
expansion is refused. Custom Homebrew per-service environment files and custom
writer commands require their existing service procedure. A shell-only
`UNITARES_NATIVE_ENV` override cannot select a different launchd configuration.

Native upgrades use the packaged coordinated updater:

```sh
unitares update --check
unitares update
```

The apply command refreshes tap metadata, manages the pin set, stops and verifies
both writers, creates a verified custom-format backup, installs the package set,
applies migrations and restores the previous running/stopped state. An
interruption is recorded outside the keg and continues with `unitares update
--resume`. A migration failure leaves the new package installed and both writers
stopped for forward repair; reinstalling an old keg never reverses a migration.
If an interrupted link step removes the CLI from `PATH`, run
`$(brew --prefix)/opt/unitares/bin/unitares update --resume`. A newer tap target
requires renewed confirmation before the retry adopts it.
If the installed keg predates this updater, first use the tap's
[manual transition procedure](https://github.com/cirwel/homebrew-unitares#upgrades-and-recovery).
The updater indexes verified backups; `unitares update --cleanup-backups`
dry-runs its fail-closed retention policy, counting only backups that still
exist and reverify; `--yes` applies it and reconciles stale missing-file index
records. UNITARES does not delete old Homebrew kegs.
Docker model configuration still requires the owning Docker checkout.

Before switching the primary installation, identify its database and connected
clients, take and verify a backup, stop its writers, and validate the replacement
before moving clients. Retain the old data until that validation passes. Do not
delete Docker volumes or point native services at an existing database as a
shortcut around this process.
