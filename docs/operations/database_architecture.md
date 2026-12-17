# Database Architecture

Status: thin infrastructure reference. Use this for storage/backing-service facts only. For runtime semantics see [UNIFIED_ARCHITECTURE.md](../UNIFIED_ARCHITECTURE.md); for operational procedures see [OPERATOR_RUNBOOK.md](OPERATOR_RUNBOOK.md).

## Canonical Rule

The canonical Unitares database is whatever instance `DB_POSTGRES_URL` points to. Query that instance directly.

## Current Storage Model

- PostgreSQL is the sole durable database backend
- Apache AGE lives inside PostgreSQL for graph data
- Redis is the de-facto primary runtime session and identity store in the
  maintainer deployment. The server can boot without it only in degraded
  local-only mode; PostgreSQL remains the durable system of record.
- `audit_log.jsonl` is a raw append-only audit artifact, not a second source of truth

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
export DB_AGE_GRAPH="governance_graph"  # optional but recommended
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

**Last Updated:** 2026-12-16 (re-verified against master `f4bb86ed5`: `DB_POSTGRES_URL`/`DB_AGE_GRAPH` and their defaults resolve in `src/db/postgres_backend.py`, the audit JSONL is rotated with PostgreSQL holding the durable copy, and Redis's degraded local-only mode is unchanged; thin infrastructure reference since 2026-04-04)
