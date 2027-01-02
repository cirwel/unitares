#!/bin/bash
# Quick database status check

set -euo pipefail

DB_POSTGRES_URL="${DB_POSTGRES_URL:-postgresql://postgres:postgres@localhost:5432/governance}"

echo "📊 Database Status Check"
echo "======================="
echo ""

# PostgreSQL
echo "🐘 PostgreSQL:"
if command -v psql >/dev/null 2>&1 && psql "$DB_POSTGRES_URL" -Atqc "SELECT 1" >/dev/null 2>&1; then
    echo "  ✅ Reachable via DB_POSTGRES_URL"
    echo "  URL: $DB_POSTGRES_URL"
    psql "$DB_POSTGRES_URL" -c "
        SELECT 
            count(*) as connections,
            count(*) FILTER (WHERE state = 'active') as active,
            count(*) FILTER (WHERE state = 'idle') as idle
        FROM pg_stat_activity
        WHERE datname = current_database();
    " 2>/dev/null || echo "  ⚠️  Connection issue"
    
    echo ""
    echo "  Extensions:"
    psql "$DB_POSTGRES_URL" -c "
        SELECT extname, extversion 
        FROM pg_extension 
        WHERE extname IN ('pgcrypto', 'pg_trgm', 'vector')
        ORDER BY extname;
    " 2>/dev/null | grep -E "(pgcrypto|pg_trgm|vector)" || echo "  ⚠️  Required extensions not found"

    echo ""
    echo "  Knowledge Graph (PostgreSQL):"
    KG_COUNTS="$(
        psql "$DB_POSTGRES_URL" -Atq <<'SQL' 2>/dev/null
SELECT
    (SELECT count(*)::bigint FROM knowledge.discoveries) || '|' ||
    (SELECT count(*)::bigint FROM knowledge.discovery_edges) || '|' ||
    (SELECT count(*)::bigint FROM knowledge.discovery_tags) || '|' ||
    COALESCE((SELECT max(created_at)::text FROM knowledge.discoveries), '');
SQL
    )"
    if [ -n "$KG_COUNTS" ]; then
        IFS='|' read -r DURABLE_COUNT EDGE_COUNT TAG_COUNT DURABLE_MAX <<<"$KG_COUNTS"
        echo "  Discoveries: $DURABLE_COUNT"
        echo "  Edges: $EDGE_COUNT"
        echo "  Tag assignments: $TAG_COUNT"
        echo "  Latest created_at: ${DURABLE_MAX:-unknown}"
    else
        echo "  ⚠️  Could not query knowledge.* counts"
    fi
else
    echo "  ❌ PostgreSQL not reachable at $DB_POSTGRES_URL"
fi

echo ""
echo "🔴 Redis:"
if redis-cli ping > /dev/null 2>&1; then
    echo "  ✅ Running"
    echo "  Keys: $(redis-cli --scan --pattern 'session:*' 2>/dev/null | wc -l | tr -d ' ') session keys"
else
    echo "  ⚠️  Not running (using in-memory fallback)"
fi

echo ""
echo "✅ Check complete"
