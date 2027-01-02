# PostgreSQL Setup

This directory contains the schema, migrations, and setup files for the unified PostgreSQL backend. Apache AGE is retired as a required extension; standard PostgreSQL (`pgcrypto`, `pg_trgm`) is the sole canonical store, with `pgvector` optional for `bge-m3` / HNSW semantic search (pure-NumPy `UNITARES_EMBEDDING_RUNTIME=numpy` requires no extensions).

## Files

- `init-extensions.sql` - Enables required contrib extensions (`pgcrypto`, `pg_trgm`) and optional `vector` when available
- `schema.sql` - PostgreSQL relational schema (agents, identities, sessions, dialectic, embeddings)
- `knowledge_schema.sql` - Canonical knowledge graph tables (`knowledge.discoveries`, `knowledge.discovery_tags`, `knowledge.discovery_edges`)
- `embeddings_schema.sql` - 384d embeddings table (`vector(384)` + HNSW when `pgvector` is installed, else `real[]`)
- `embeddings_bge_m3_schema.sql` - Optional 1024d `bge-m3` embeddings table (created only when `pgvector` is installed)
- `partitions.sql` - Partition management for audit tables
- `migrations/` - Schema versioning migrations
- `graph_schema.sql` / `graph_schema.cypher` - Legacy Apache AGE graph DDL (retired; not applied by fresh installs)

## Setup Instructions

### PostgreSQL 17 on macOS

#### 1. Install PostgreSQL 17 (optional: pgvector)

```bash
brew install postgresql@17
# Optional, only if running bge-m3 / HNSW semantic search instead of pure-NumPy MiniLM:
# brew install pgvector
brew services start postgresql@17
```

If your Homebrew instance is not listening on `5432`, either reconfigure it or set `DB_POSTGRES_URL` to the actual host/port.

#### 2. Create database, extensions, and relational schema

```bash
set -e
createdb -h localhost -p 5432 -U postgres governance

export DB_POSTGRES_URL=postgresql://postgres:postgres@localhost:5432/governance

# Dry-run by default; --apply executes the DDL
# Mark only the database just created successfully above, never an existing DB.
export UNITARES_INSTALL_ID="$(python3 -c 'import uuid; print(uuid.uuid4())')"
psql -X "$DB_POSTGRES_URL" -v ON_ERROR_STOP=1 -v install_id="$UNITARES_INSTALL_ID" <<'SQL'
SELECT format('COMMENT ON DATABASE %I IS %L', current_database(),
              'unitares-install:' || :'install_id' || ':prepared') \gexec
SQL
scripts/install/bootstrap_postgres.sh --apply --install-id "$UNITARES_INSTALL_ID" --db-url "$DB_POSTGRES_URL"
```

The bootstrap applies, in order: `init-extensions.sql`, `schema.sql`, `knowledge_schema.sql`, both embeddings schemas, the pre-partition numbered migrations, `partitions.sql`, the remaining numbered migrations, and finally `scripts/dev/apply_migrations.py --check`. Applying only a subset of these files leaves the server able to boot but missing tables and columns it depends on.

Required extensions: `pgcrypto`, `pg_trgm`. The list is
`REQUIRED_EXTENSIONS` in `src/db/postgres_backend.py`; the server logs any that
are missing at startup. Run
`health_check(client_session_id=<your client_session_id>, lite=false)`
and inspect `checks.primary_db.info` for `status: degraded` and
`missing_extensions`. `tests/test_required_stack_docs.py` fails if this line or
`init-extensions.sql` falls out of step with that tuple.

### Configure Environment

```bash
export DB_POSTGRES_URL=postgresql://postgres:postgres@localhost:5432/governance
export UNITARES_KNOWLEDGE_BACKEND=postgres
export UNITARES_EMBEDDING_RUNTIME=numpy
```

### Knowledge Graph Backend Selection

PostgreSQL is the sole runtime backend (the SQLite, dual, and Apache AGE backends are retired). `UNITARES_KNOWLEDGE_BACKEND` resolves to the unified PostgreSQL backend:

| Value | Description |
|-------|-------------|
| `postgres` | Canonical unified PostgreSQL backend: relational rows, tags, edges (`related`, `responds_to`, `supersedes`), concepts, FTS, and semantic/hybrid search |
| `auto` | Default when unset: resolves to `postgres` |
| `age` | Deprecated 1-release alias routed to `postgres` with a startup warning (Apache AGE is no longer required) |

Semantic search runtime is selected via `UNITARES_EMBEDDING_RUNTIME`:

- `numpy` — pure-NumPy `all-MiniLM-L6-v2` (384d; requires no PyTorch and no `pgvector`).
- `none` — disables semantic search (PostgreSQL FTS only).
- unset — uses `sentence-transformers` when installed: `all-MiniLM-L6-v2` works on both plain PostgreSQL (`real[]`, Python cosine similarity) and `pgvector` (`vector(384)` HNSW), while `UNITARES_EMBEDDING_MODEL=bge-m3` requires optional `pgvector` (`vector(1024)` HNSW).

### Upgrading an existing Apache AGE volume (two-step Compose cutover)

On an existing Compose deployment whose `postgres-age` container still has `age.so`
and `age` installed in `pg_extension`, swapping to the no-AGE PostgreSQL 18 image
before migration `089` runs (or while `age` remains in `pg_extension`) would prevent
`089` from reading `governance_graph` and break subsequent `pg_dump` runs.

`scripts/unitares update` enforces a fail-closed two-step cutover whenever a
pre-existing `postgres-age` container is present (running or stopped — a stopped
container is started in place with `docker compose start`, never rebuilt first):

1. **Step 1 — Backup & migrate on the existing container:** `unitares update` stops
   `governance-mcp` and `lease-plane`, backs up the database, and applies pending
   migrations (including `086` for `SUPERSEDES` and `089` for `RELATED_TO` and
   `RESPONDS_TO`) while the existing container still has `age.so`. Migrations
   `086` and `089` backfill discovery edges from `governance_graph` (or the sole
   auto-detected AGE graph schema) into `knowledge.discovery_edges` and add
   metadata columns to `knowledge.discoveries`; relational lineage lives in
   `core.identities`, and `089` creates empty `knowledge.concepts` tables
   without backfilling AGE `Concept`/`ABOUT`/`RELATES_TO` vertices. Before
   rebuilding `postgres-age`, `unitares update` checks `pg_extension` across
   every non-`template0` database in the cluster (failing closed if any
   non-`template0` database has `datallowconn = false` or cannot be queried),
   `session_preload_libraries` (cluster-wide and across all databases, roles,
   and role-in-database overrides in `pg_db_role_setting`), and
   `shared_preload_libraries` (including `pg_file_settings` when readable) and
   fails closed if `age` is still
   installed or preloaded (taking a safety backup first if `age` is installed
   and no pending migrations triggered one), leaving `postgres-age` running on
   its current image with writers stopped. Note that unattended
   `unitares update --yes` intentionally pauses here with writers stopped until
   the operator completes Step 2 (or defers the cutover by checking out the
   prior release tag and running `unitares start`).
2. **Step 2 — Verify, drop the retired extension, and finish the cutover:**
   Verify `knowledge.discovery_edges` and confirm your pre-drop backup
   (especially if you used a custom or multi-graph `DB_AGE_GRAPH` setup), then
   drop `age` and remove `age` from `session_preload_libraries` across database,
   role, and role-in-database scopes inside the still-running container
   (using your configured `POSTGRES_USER` / `POSTGRES_DB`, defaulting to
   `postgres` / `governance`; if other libraries are configured in
   `session_preload_libraries`, use `SET session_preload_libraries = '<lib1>', '<lib2>'`
   instead of `RESET`; if `age` was configured server-wide, also run
   `ALTER SYSTEM RESET session_preload_libraries; ALTER SYSTEM RESET shared_preload_libraries; SELECT pg_reload_conf();`
   and restart `postgres-age` if `shared_preload_libraries` was set, or remove
   it from `postgresql.conf`), then re-run `unitares update --to <target>`
   to switch `postgres-age` to the no-AGE PostgreSQL 18 image and bring the stack
   back up. If `unitares update` reports Apache AGE installed in a non-UNITARES
   database sharing the container, note that UNITARES migrations and automatic
   backups cover only `${POSTGRES_DB:-governance}` — separately back up and
   export/migrate any non-UNITARES database before removing AGE from it or
   moving it to its own PostgreSQL instance:

```bash
docker compose exec -T postgres-age sh -c 'psql -U "${POSTGRES_USER:-postgres}" -d "${POSTGRES_DB:-governance}" -c "DROP EXTENSION IF EXISTS age CASCADE;"'
docker compose exec -T postgres-age sh -c 'psql -U "${POSTGRES_USER:-postgres}" -d "${POSTGRES_DB:-governance}" -c "ALTER DATABASE \"${POSTGRES_DB:-governance}\" RESET session_preload_libraries; ALTER ROLE \"${POSTGRES_USER:-postgres}\" RESET session_preload_libraries; ALTER ROLE \"${POSTGRES_USER:-postgres}\" IN DATABASE \"${POSTGRES_DB:-governance}\" RESET session_preload_libraries;"'
# If other roles or databases in this instance still preload 'age', inspect them with:
docker compose exec -T postgres-age sh -c 'psql -U "${POSTGRES_USER:-postgres}" -d "${POSTGRES_DB:-governance}" -c "SELECT d.datname, r.rolname, s.setconfig FROM pg_db_role_setting s LEFT JOIN pg_database d ON d.oid = s.setdatabase LEFT JOIN pg_roles r ON r.oid = s.setrole WHERE array_to_string(s.setconfig, '\'','\'') LIKE '\''%age%'\'';"'
./scripts/unitares update --to <target>
```

> **Important — direct `docker compose up` bypasses this guard:** Running
> `docker compose up -d --wait --build` directly skips `scripts/unitares`'s
> pre-swap AGE check and volume stamp. Existing v5.2.0 AGE Compose deployments
> **must** upgrade via `./scripts/unitares update` (or manually complete Step 1
> and Step 2 inside the running AGE container before running `docker compose up --build`).

If you ran `docker compose down` before updating (removing containers while
preserving the persistent `postgres-age` volume), both `unitares start` and
`unitares update` refuse to mount the new no-AGE image directly onto an
unverified existing volume until you either recreate `postgres-age` from your
prior AGE-enabled release checkout (e.g.
`git checkout <prior-tag> && docker compose up -d --build --wait postgres-age`,
or pull the prior immutable image digest) to run migration `089` and drop `age`,
or explicitly confirm `age` was already dropped with
`UNITARES_AGE_VOLUME_VERIFIED=1 unitares update --to <target>` (or
`UNITARES_AGE_VOLUME_VERIFIED=1 unitares start`). Once an install is verified
AGE-free via `unitares start` or `unitares update`, `scripts/unitares` writes a
local stamp under `${UNITARES_STATE_DIR:-~/.unitares}/no-age-verified/` bound
to the inspected Docker volume identity (`Name|CreatedAt`) so future
`docker compose down && unitares start` cycles work without setting
`UNITARES_AGE_VOLUME_VERIFIED=1` again (while deleting and restoring a volume
from an AGE-era backup produces a new `CreatedAt` and fails closed). Note that
fresh installs started via direct `docker compose up` instead of `unitares start`
will not have a host stamp yet, so after a subsequent `docker compose down` pass
`UNITARES_AGE_VOLUME_VERIFIED=1` once (or start via `unitares start`).

### Upgrading an existing Homebrew Apache AGE installation

On Homebrew installs upgraded from v5.2.0 or earlier:

1. **Drop `age` before uninstalling `apache-age`:** `unitares update` strips
   `age` from `session_preload_libraries` (preserving any other configured
   libraries), applies migration `089`, and warns if `age` is still present in
   `pg_extension`. Keep the `apache-age` Homebrew formula installed until you
   have verified migration `089` and a backup, then drop the extension before
   running `brew uninstall apache-age` (otherwise future `pg_dump` backups will
   fail when dumping `governance_graph` label tables):

```bash
psql -X -d unitares -c "DROP EXTENSION IF EXISTS age CASCADE;"
brew uninstall apache-age
```

2. **Optional pure-NumPy semantic search on preserved `native.env`:** Fresh
   Homebrew installs write `UNITARES_EMBEDDING_RUNTIME=numpy` into `native.env`
   out of the box. Because `unitares update` intentionally preserves existing
   `native.env` files untouched, upgraded Homebrew installs can add
   `UNITARES_EMBEDDING_RUNTIME=numpy` to `$(brew --prefix)/etc/unitares/native.env`
   to enable zero-PyTorch MiniLM semantic search.

### Migrations / Backfills

Current maintenance utilities are targeted scripts under `scripts/migration/`.

Example:

```bash
# Embed discoveries that have no vector in the active embeddings table
python scripts/migration/reembed_corpus.py --dry-run
# Rewrite every vector (model migration)
python scripts/migration/reembed_corpus.py --rebuild --dry-run
```

## Schema Overview

### Relational Tables (core schema)

- `core.agents` - Agent identity and metadata
- `core.sessions` - Persistent session records (live session bindings are authoritative in `core.session_bindings`; Redis is an optional cache)
- `core.dialectic_sessions` - Dialectic recovery sessions
- `core.dialectic_messages` - Dialectic session messages (thesis/antithesis/synthesis)
- `core.identities` - Identity registry (api_key_hash, lineage via parent_agent_id/spawn_reason, status, metadata), one row per `core.agents` row
- `core.discovery_embeddings` - 384d MiniLM embeddings (`vector(384)` when `pgvector` is installed, else `real[]`)
- `core.registry_versions` - Commit-ordered per-agent version of `core.agents` + `core.identities` (migration 093). Order registry rows by `version`, read in the same statement as the row; `updated_at` is the transaction start time and cannot order commits. PostgreSQL refuses an `ALTER` of these tables while deferred version triggers are pending, so a migration that both alters and writes them must run the `ALTER` first, or in its own transaction. Never use `SET CONSTRAINTS ... IMMEDIATE` for this outside a single-connection test. It moves the version-row locks into the statement, where they can deadlock with concurrent writers (`tests/test_migration_093_registry_commit_versions.py` fails if runtime code or a migration uses it).
- `core.schema_migrations` - Schema version tracking

### Knowledge Schema (knowledge schema)

Canonical store for all discoveries, tags, links, and concepts:

- `knowledge.discoveries` - Knowledge discoveries with native tsvector FTS
- `knowledge.discovery_tags` - Normalized tag storage
- `knowledge.discovery_edges` - Typed edges (`related`, `responds_to`, `supersedes`)
- `knowledge.concepts`, `knowledge.discovery_concepts`, `knowledge.concept_relations` - SQL concept tables

## Sanity checks (quick validation)

After running the schema, these checks catch 90% of setup mistakes:

```bash
# 1) Confirm Postgres connectivity
psql "$DB_POSTGRES_URL" -c "SELECT 1"

# 2) Confirm required extensions (and optional pgvector if installed)
psql "$DB_POSTGRES_URL" -c "SELECT extname, extversion FROM pg_extension WHERE extname IN ('pgcrypto', 'pg_trgm', 'vector') ORDER BY extname"

# 3) Confirm canonical knowledge tables exist
psql "$DB_POSTGRES_URL" -c "SELECT count(*) FROM knowledge.discoveries"
```

## Schema Versioning

Schema versions are tracked in `core.schema_migrations`:

```sql
SELECT version, name, applied_at, checksum FROM core.schema_migrations ORDER BY version;
```

### Content anchoring (migration 062)

A registered version says *which* migration ran. `checksum` — sha256 of the file
as applied — says *what* ran. The two came apart once already: 034 registered at
`2026-05-03T21:28:22Z` while the commit finishing its file landed 74 minutes
later, so production ran a 3-of-4-constraint version of that migration for three
months and nothing could see it, because `apply_migrations.py` plans by
registered version and never re-reads an applied file.

With a checksum recorded, a file edited after its apply is a hard failure in both
`apply_migrations.py` (refuses to apply anything further) and the doctor's
`migration_checksum_drift` check.

**`checksum IS NULL` means unverifiable, not OK.** Rows applied before 062 have
no anchor and what actually ran is unknowable. Never back-fill them from the
current source files: that asserts the applied content matched the file, which is
the precise false-green being eliminated. The NULL count falls only when
migrations are legitimately applied to a fresh database.

### Attestation

```bash
python3 scripts/dev/unitares_doctor.py --attest --db-url "$DB_POSTGRES_URL"
```

Reduces the registry to a digest over the ordered `version:name:checksum` chain,
plus its coverage. Two deployments compare digests to establish that they carry
the same schema contract — each computes over its own state, neither consults a
registry, and neither answer is authoritative over the other.

Read `fully_anchored` before treating equal digests as agreement. Two databases
whose rows are all unverifiable can produce matching digests while having run
different SQL — the coverage fields are what keep the digest an honest claim
rather than a stronger one than the data supports.

**What it is not.** The digest is self-computed and unsigned. It detects
*accidental* divergence between cooperating peers — the failure mode that
actually happens, and the one that produced 034 — and it is not evidence against
a peer that misreports its own state. Nothing binds it to anything unforgeable.
And an all-NULL registry is cheap to match, because the chain then reduces to
`version:name` pairs anyone can reproduce, which is why a partially-anchored
match is close to no evidence at all.

The table below is a milestone summary, not the full migration ledger; it stops well short of the end of the series. See `db/postgres/migrations/` for every numbered migration — that directory listing, not this table, is the authoritative extent of the checked-in series.

| Version | Migration | Description |
|---------|-----------|-------------|
| 1 | `initial_schema` | Core tables (agents, sessions, dialectic) |
| 2 | `knowledge_schema` | Knowledge graph tables for PostgreSQL |
| 3 | `dialectic_messages` | Dialectic messages table (migrated from SQLite) |
| 15 | `agent_process_bindings` | Concurrent identity binding invariant (#123): `core.agent_process_bindings` + `allow_rebind_after_exit` / `allow_concurrent_contexts` flags on `core.agents` |
| 24 | `lease_plane` | Surface lease-plane contract anchor |
| 31 | `r1_provisional_lineage` | R1 provisional-lineage columns and audit table |
| 35 | `coordination_events` | Wave 0 coordination-event instrumentation |
| 36 | `r2_lineage_lifecycle` | R2 lineage lifecycle columns |
| 89 | `knowledge_postgres_parity` | Knowledge parity columns (`confidence`, `archived_at`, `archive_reason`), SQL concept tables, and AGE edge backfill |

The full database check returns `checks.primary_db.info.schema_version` from this table.

## Health Check Status

The `health_check` tool returns a three-tier aggregate status:

| Status | Condition |
|--------|-----------|
| `healthy` | All components report healthy |
| `moderate` | Some components have warnings/deprecated status, but no errors |
| `critical` | One or more components report error |

Pass your own `client_session_id` for `status_breakdown` and component checks. The public summary shows only aggregate status, version, timestamp and cache staleness when available.

## Current Storage Posture

1. PostgreSQL is the sole canonical runtime store for agents, identities, sessions, dialectic, knowledge findings/edges/concepts, audit events, outcome events, and resident/coordination telemetry.
2. Only standard PostgreSQL contrib extensions (`pgcrypto`, `pg_trgm`) are required; `pgvector` is optional (for `bge-m3`/HNSW) and Apache AGE is retired.
3. SQLite/JSON files under `data/` are legacy or local runtime artifacts, not the source of truth for current production state.

## Troubleshooting

### Connection Issues

```bash
# Test connection
psql "$DB_POSTGRES_URL" -c "SELECT 1"

# Check pool settings
export DB_POSTGRES_MIN_CONN=2
export DB_POSTGRES_MAX_CONN=10
```

### Common pitfalls

- **Required extensions not enabled in the DB**: run `db/postgres/init-extensions.sql` inside the target database so `pgcrypto` and `pg_trgm` are installed.
- **pgvector missing when using `bge-m3`**: either install `pgvector` and apply `db/postgres/embeddings_bge_m3_schema.sql`, or use the zero-extension pure-NumPy runtime (`UNITARES_EMBEDDING_RUNTIME=numpy`).
- **Legacy `UNITARES_KNOWLEDGE_BACKEND=age` setting**: automatically aliased to `postgres` with a startup deprecation warning; update your config to `UNITARES_KNOWLEDGE_BACKEND=postgres`.
