# Database Architecture

Status: thin infrastructure reference. Use this for storage/backing-service facts only. For runtime semantics see [UNIFIED_ARCHITECTURE.md](../UNIFIED_ARCHITECTURE.md); for operational procedures see [OPERATOR_RUNBOOK.md](OPERATOR_RUNBOOK.md).

## Canonical Rule

The canonical Unitares database is whatever instance `DB_POSTGRES_URL` points to. Query that instance directly.

## Current Storage Model

- PostgreSQL is the sole durable database backend (`pgcrypto` and `pg_trgm` required; `pgvector` optional for `bge-m3`/HNSW; Apache AGE is retired, and discovery edges live in relational `knowledge.discovery_edges`)
- Redis is the de-facto primary runtime session and identity store in the
  maintainer deployment. The server can boot without it only in degraded
  local-only mode; PostgreSQL remains the durable system of record.
- `data/audit_log.jsonl` is the append-only local audit record. Each entry is
  also written to PostgreSQL `audit.events` for indexed queries, but that write
  is best-effort (fire-and-forget, a failure is logged and not retried), so an
  event can exist only in the JSONL. Daily rotation moves entries older than 7
  days into `data/audit_log_archive/`; keep that archive, since it may hold the
  only copy of an event

## What Lives Where

### PostgreSQL

Stores the durable system of record:

- agent metadata and identity state
- governance state and history
- dialectic sessions
- knowledge graph data
- calibration data
- audit/event records

### Redis

Stores runtime state, not just cache, in the production posture:

- session/identity bindings (the primary store for these; most live sessions
  exist only in Redis, so back it up as state)
- metadata cache
- distributed-lock helpers
- other short-lived cache/coordination entries

If Redis is unavailable, the system starts in degraded local-only mode with
weaker continuity guarantees. Treat that mode as a demo fallback, not a healthy
production posture.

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

# Redis continuity check (required for the production posture)
redis-cli PING
```

## Read Next

- [../UNIFIED_ARCHITECTURE.md](../UNIFIED_ARCHITECTURE.md): runtime architecture
- [OPERATOR_RUNBOOK.md](OPERATOR_RUNBOOK.md): startup, health, triage
- [../dev/CANONICAL_SOURCES.md](../dev/CANONICAL_SOURCES.md): authority ordering

**Last Updated:** 2026-12-28 (Apache AGE retired as a required extension — `DB_POSTGRES_URL` resolves in `src/db/postgres_backend.py`, standard `pgcrypto` + `pg_trgm` are required with `pgvector` optional; the audit JSONL is the local record with a best-effort PostgreSQL copy and a 7-day rotation into an archive, and Redis's degraded local-only mode is unchanged; thin infrastructure reference since 2026-04-04)
