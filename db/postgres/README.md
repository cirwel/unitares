# PostgreSQL + Apache AGE Setup

This directory contains the schema, migrations, and setup files for the PostgreSQL backend with Apache AGE available for graph-specific traversal work.

## Files

- `schema.sql` - PostgreSQL relational schema (agents, sessions, dialectic, etc.)
- `knowledge_schema.sql` - Knowledge graph relational tables (PostgreSQL FTS fallback)
- `graph_schema.cypher` - AGE graph schema documentation and setup
- `embeddings_schema.sql` - pgvector embeddings for semantic search
- `partitions.sql` - (Optional) Partition management for audit tables
- `migrations/` - Schema versioning migrations

## Setup Instructions

### PostgreSQL 17 on macOS

#### 1. Install PostgreSQL 17 and pgvector

```bash
brew install postgresql@17 pgvector
brew services start postgresql@17
```

If your Homebrew instance is not listening on `5432`, either reconfigure it or set `DB_POSTGRES_URL` to the actual host/port.

#### 2. Build/install Apache AGE against the same PostgreSQL 17

Point `PG_CONFIG` at the `pg_config` of the PostgreSQL 17 you installed — e.g.
on Homebrew/macOS `$(brew --prefix postgresql@17)/bin/pg_config`; elsewhere,
`command -v pg_config` (or your distribution's PostgreSQL 17 `bin/` directory).

```bash
export PG_CONFIG=/opt/homebrew/opt/postgresql@17/bin/pg_config   # e.g. on Homebrew/macOS
git clone https://github.com/apache/age.git
cd age
make PG_CONFIG="$PG_CONFIG"
make install PG_CONFIG="$PG_CONFIG"
```

#### 3. Create database, extensions, relational schema, and graph

```bash
set -e
createdb -h localhost -p 5432 -U postgres governance

export DB_POSTGRES_URL=postgresql://postgres:postgres@localhost:5432/governance
export DB_AGE_GRAPH=governance_graph

# Dry-run by default; --apply executes the DDL
# Mark only the database just created successfully above, never an existing DB.
export UNITARES_INSTALL_ID="$(python3 -c 'import uuid; print(uuid.uuid4())')"
psql -X "$DB_POSTGRES_URL" -v ON_ERROR_STOP=1 -v install_id="$UNITARES_INSTALL_ID" <<'SQL'
SELECT format('COMMENT ON DATABASE %I IS %L', current_database(),
              'unitares-install:' || :'install_id' || ':prepared') \gexec
SQL
scripts/install/bootstrap_postgres.sh --apply --install-id "$UNITARES_INSTALL_ID" --db-url "$DB_POSTGRES_URL"
```

The bootstrap applies, in order: `init-extensions.sql`, `schema.sql`, `knowledge_schema.sql`, both embeddings schemas, the pre-partition numbered migrations, `partitions.sql`, `graph_schema.sql`, the remaining numbered migrations, and finally `scripts/dev/apply_migrations.py --check`. Applying only a subset of these files leaves the server able to boot but missing tables and columns it depends on.

Required extensions: `age`, `vector`, `pgcrypto`, `pg_trgm`. The list is
`REQUIRED_EXTENSIONS` in `src/db/postgres_backend.py`; the server logs any that
are missing at startup. Run
`health_check(client_session_id=<your client_session_id>, lite=false)`
and inspect `checks.primary_db.info` for `status: degraded` and
`missing_extensions`. `tests/test_required_stack_docs.py` fails if this line or
`init-extensions.sql` falls out of step with that tuple.

### Configure Environment

```bash
export DB_POSTGRES_URL=postgresql://postgres:postgres@localhost:5432/governance
export DB_AGE_GRAPH=governance_graph
```

### 4.1 Graph name convention (important)

This repo standardizes on the AGE graph name **`governance_graph`**.

- **Why**: the Postgres backend uses `DB_AGE_GRAPH` (defaulting to `governance_graph`) when calling `cypher(...)`.
- **Rule**: if you create a different graph name locally, set `DB_AGE_GRAPH` accordingly or graph queries will fail.

### 4.2 Knowledge Graph Backend Selection

PostgreSQL is the sole runtime backend (the SQLite and dual backends were removed). The **knowledge graph** store can be selected via `UNITARES_KNOWLEDGE_BACKEND`:

| Backend | Value | Description |
|---------|-------|-------------|
| **AGE** | `age` | The relational rows plus the graph over them in Apache AGE (`AUTHORED`, `RELATED_TO`, `TAGGED`, `RESPONDS_TO`, `SUPERSEDES`). The Docker quickstart and `.env.example` set it. Semantic search and replacement links need it |
| **PostgreSQL FTS** | `postgres` | The relational rows and tsvector full-text search, without the graph |
| **Auto** | `auto` | The value when the variable is unset, as on a native install: resolves to PostgreSQL FTS |

```bash
# Quickstart default: rows plus the graph
export UNITARES_KNOWLEDGE_BACKEND=age

# Rows and full-text search only
export UNITARES_KNOWLEDGE_BACKEND=postgres
```

**Note:** This setting selects the *knowledge-graph* store only. On this
revision (until PR `#3759` retires AGE), the AGE extension itself is still
**required** because `REQUIRED_EXTENSIONS` in `src/db/postgres_backend.py`
lists `age`, connection setup runs `LOAD 'age'`, and the opt-in
`UNITARES_KNOWLEDGE_BACKEND=age` backend runs Cypher through `graph_query`
(`src/db/mixins/graph.py`). Agent lineage (`core.identities`), concept
extraction, and `/v1/knowledge/flow` now use relational SQL and no longer
read AGE.

### Migrations / Backfills

The repo no longer has a single monolithic `migrate_to_postgres_age.py` entrypoint.
Current maintenance utilities are targeted scripts under `scripts/migration/` and
`scripts/age/`.

Example:

```bash
# Embed discoveries that have no vector in the active pgvector table
python scripts/migration/reembed_corpus.py --dry-run
# Rewrite every vector (model migration)
python scripts/migration/reembed_corpus.py --rebuild --dry-run
```

## Schema Overview

### Relational Tables (core schema)

- `core.agents` - Agent identity and metadata
- `core.sessions` - Persistent session bindings (live bindings are held mainly in Redis)
- `core.dialectic_sessions` - Dialectic recovery sessions
- `core.dialectic_messages` - Dialectic session messages (thesis/antithesis/synthesis)
- `core.identities` - Identity registry (api_key_hash, lineage via parent_agent_id/spawn_reason, status, metadata), one row per `core.agents` row
- `core.schema_migrations` - Schema version tracking

### Knowledge Schema (knowledge schema)

Written under either knowledge backend; the `age` backend also writes the AGE graph over these rows:

- `knowledge.discoveries` - Knowledge discoveries with native tsvector FTS
- `knowledge.discovery_tags` - Normalized tag storage
- `knowledge.discovery_edges` - Graph-like edges (related_to, response_to)

### Graph (AGE)

- **Nodes:**
  - `:Discovery` - Knowledge discoveries (insights, questions, self_observations)
  - `:Agent` - Agent nodes (mirror of relational table)
  - `:Tag` - Tag nodes for efficient traversal

- **Edges:**
  - `:AUTHORED` - (Agent)-[:AUTHORED]->(Discovery)
  - `:RESPONDS_TO` - (Discovery)-[:RESPONDS_TO]->(Discovery)
  - `:RELATED_TO` - (Discovery)-[:RELATED_TO]->(Discovery)
  - `:TAGGED` - (Discovery)-[:TAGGED]->(Tag)
  - `:TEMPORALLY_NEAR` - (Discovery)-[:TEMPORALLY_NEAR]->(Discovery)

## Example Queries

See `db/postgres/graph_schema.cypher` for example Cypher queries.

## Sanity checks (quick validation)

After running the schema, these checks catch 90% of setup mistakes:

```bash
# 1) Confirm Postgres connectivity
psql "$DB_POSTGRES_URL" -c "SELECT 1"

# 2) Confirm AGE extension exists
psql "$DB_POSTGRES_URL" -c "SELECT name, installed_version FROM pg_available_extensions WHERE name='age'"

# 2b) Confirm pgvector exists
psql "$DB_POSTGRES_URL" -c "SELECT extname, extversion FROM pg_extension WHERE extname IN ('age', 'vector') ORDER BY extname"

# 3) Confirm the graph exists
psql "$DB_POSTGRES_URL" -c "SELECT graphid, name FROM ag_catalog.ag_graph WHERE name='governance_graph'"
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
| 2 | `knowledge_schema` | Knowledge graph tables for PostgreSQL FTS |
| 3 | `dialectic_messages` | Dialectic messages table (migrated from SQLite) |
| 15 | `agent_process_bindings` | Concurrent identity binding invariant (#123): `core.agent_process_bindings` + `allow_rebind_after_exit` / `allow_concurrent_contexts` flags on `core.agents` |
| 24 | `lease_plane` | Surface lease-plane contract anchor |
| 31 | `r1_provisional_lineage` | R1 provisional-lineage columns and audit table |
| 35 | `coordination_events` | Wave 0 coordination-event instrumentation |
| 36 | `r2_lineage_lifecycle` | R2 lineage lifecycle columns |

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

1. PostgreSQL is the canonical runtime store for agents, identities, sessions, dialectic, audit events, outcome events, and resident/coordination telemetry.
2. Knowledge findings live in relational tables under every backend. The Docker quickstart runs `UNITARES_KNOWLEDGE_BACKEND=age`, which also writes the graph over those rows; with the variable unset, a native install resolves to `postgres` and has no graph.
3. The AGE extension is still required on this revision (until PR #3759 retires it): `REQUIRED_EXTENSIONS` in `src/db/postgres_backend.py` still lists `age`, connection setup still runs `LOAD 'age'`, and the opt-in `UNITARES_KNOWLEDGE_BACKEND=age` backend (`knowledge_graph_age.py` / `knowledge_graph_age_search.py`) calls `graph_query`. Agent lineage (`core.identities`), concept extraction, and `/v1/knowledge/flow` now use relational SQL and no longer read AGE.
4. SQLite/JSON files under `data/` are legacy or local runtime artifacts, not the source of truth for current production state.

## Troubleshooting

### AGE query errors / “cypher function not found”

- Ensure the extension is installed and loaded:
  - `CREATE EXTENSION IF NOT EXISTS age;`
- In some setups you may need to load AGE per-session:
  - `LOAD 'age';`
  - `SET search_path = ag_catalog, "$user", public;`

### AGE Extension Not Found

```sql
-- Check if AGE is installed
SELECT * FROM pg_available_extensions WHERE name = 'age';

-- If not installed, follow AGE installation guide
```

### Graph Already Exists

```sql
-- Drop and recreate (WARNING: deletes all graph data)
SELECT * FROM ag_catalog.drop_graph('governance_graph', true);
SELECT * FROM ag_catalog.create_graph('governance_graph');
```

### Connection Issues

```bash
# Test connection
psql "$DB_POSTGRES_URL" -c "SELECT 1"

# Check pool settings
export DB_POSTGRES_MIN_CONN=2
export DB_POSTGRES_MAX_CONN=10
```

### Common pitfalls

- **Graph name mismatch**: your graph is not `governance_graph` but `DB_AGE_GRAPH` wasn’t updated.
- **Extension not enabled in the DB**: you installed AGE on the host but didn’t run `CREATE EXTENSION age;` inside the target database.
- **pgvector missing**: the relational schema creates `core.discovery_embeddings`, so `CREATE EXTENSION vector;` must succeed too.
- **Running graph/data migration before schema**: apply `db/postgres/schema.sql` before running any AGE backfill or migration tooling.
