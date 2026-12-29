# Database Architecture

Status: thin infrastructure reference. Use this for storage/backing-service facts only. For runtime semantics see [UNIFIED_ARCHITECTURE.md](../UNIFIED_ARCHITECTURE.md); for operational procedures see [OPERATOR_RUNBOOK.md](OPERATOR_RUNBOOK.md).

## Canonical Rule

The canonical Unitares database is whatever instance `DB_POSTGRES_URL` points to. Query that instance directly.

## Current Storage Model

- PostgreSQL is the sole durable database backend (`pgcrypto` and `pg_trgm` required; `pgvector` optional for `bge-m3`/HNSW; Apache AGE is retired, and discovery edges live in relational `knowledge.discovery_edges`; PostgreSQL also owns session bindings, onboard pins, identity anchors, OAuth state, and provider cooldowns)
- Redis is an optional opt-in acceleration cache (off by default; Compose: set
  `REDIS_URL=redis://redis:6379/0` in `.env` and start with
  `docker compose --profile redis up -d` or `COMPOSE_PROFILES=redis`;
  native/Homebrew: set `REDIS_URL=redis://127.0.0.1:6379/0` or `REDIS_ENABLED=1`).
- `data/audit_log.jsonl` is the append-only local audit record. Each entry is
  also written to PostgreSQL `audit.events` for indexed queries, but that write
  is best-effort (fire-and-forget, a failure is logged and not retried), so an
  event can exist only in the JSONL. Daily rotation moves entries older than 7
  days into `data/audit_log_archive/`; keep that archive, since it may hold the
  only copy of an event

## What Lives Where

### PostgreSQL

Stores the durable system of record:

- agent metadata, identity state, session bindings, onboard pins, identity anchors
- OAuth token/client state and provider cooldowns
- governance state and history
- dialectic sessions
- knowledge graph data
- calibration data
- audit/event records

### Redis (optional opt-in)

Off unless configured (Compose: `REDIS_URL=redis://redis:6379/0` + `docker compose --profile redis up -d` / `COMPOSE_PROFILES=redis`; native/Homebrew: `REDIS_URL=redis://127.0.0.1:6379/0` or `REDIS_ENABLED=1`; Sentinel: `REDIS_SENTINEL_HOSTS`):

- optional metadata acceleration cache (`agent_meta:*`) and rolling-cutover read-through / mirror (`session:*`)
- ephemeral sticky transport bindings (`transport_binding:*`; falls back to cold resolution across restarts when Redis is disabled)
- transitional read-through for pre-cutover Redis keys during rolling upgrades

Without Redis, all durable session and runtime state stays in PostgreSQL.

## Required Configuration

```bash
export DB_POSTGRES_URL="postgresql://postgres:postgres@localhost:5432/governance"
```

## Quick Checks

```bash
# PostgreSQL connectivity
pg_isready -d "$DB_POSTGRES_URL"
psql "$DB_POSTGRES_URL" -c "SELECT 1;"

# Local health endpoint
curl http://127.0.0.1:8767/health

# Optional Redis cache check (only if REDIS_URL / REDIS_ENABLED=1 is configured)
redis-cli PING
```

## Read Next

- [../UNIFIED_ARCHITECTURE.md](../UNIFIED_ARCHITECTURE.md): runtime architecture
- [OPERATOR_RUNBOOK.md](OPERATOR_RUNBOOK.md): startup, health, triage
- [../dev/CANONICAL_SOURCES.md](../dev/CANONICAL_SOURCES.md): authority ordering

**Last Updated:** 2026-12-29 (Apache AGE retired as a required extension — standard `pgcrypto` + `pg_trgm` are required with `pgvector` optional; PostgreSQL owns durable session bindings, onboard pins, identity anchors, OAuth state, and provider cooldowns; Redis is optional opt-in; thin infrastructure reference since 2026-04-04)
