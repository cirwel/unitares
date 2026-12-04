-- Backfill existing Apache AGE SUPERSEDES edges into canonical SQL
-- knowledge.discovery_edges without mutating historical discovery statuses.
-- Note: apply_migrations.py invokes `psql -X -f` without host environment
-- variables, so deployments overriding DB_AGE_GRAPH alongside governance_graph
-- or multiple AGE graphs should run:
--   python3 scripts/diagnostics/reconcile_supersedes_edges.py --apply --graph "$DB_AGE_GRAPH"
BEGIN;

DO $$
DECLARE
    v_graph TEXT;
    v_graph_count INTEGER := 0;
BEGIN
    IF to_regclass('governance_graph."SUPERSEDES"') IS NOT NULL
       AND to_regclass('governance_graph."Discovery"') IS NOT NULL THEN
        v_graph := 'governance_graph';
    ELSE
        SELECT COUNT(DISTINCT t_sup.table_schema)
        INTO v_graph_count
        FROM information_schema.tables t_sup
        JOIN information_schema.tables t_disc
          ON t_disc.table_schema = t_sup.table_schema
         AND t_disc.table_name = 'Discovery'
        WHERE t_sup.table_name = 'SUPERSEDES';

        IF v_graph_count = 1 THEN
            SELECT DISTINCT t_sup.table_schema
            INTO v_graph
            FROM information_schema.tables t_sup
            JOIN information_schema.tables t_disc
              ON t_disc.table_schema = t_sup.table_schema
             AND t_disc.table_name = 'Discovery'
            WHERE t_sup.table_name = 'SUPERSEDES';
        ELSIF v_graph_count > 1 THEN
            RAISE NOTICE 'Multiple AGE graphs found (%); skipping automatic migration 086 backfill. Run reconcile_supersedes_edges.py --apply --graph "$DB_AGE_GRAPH".', v_graph_count;
        END IF;
    END IF;

    IF v_graph IS NOT NULL THEN
        EXECUTE format($q$
            INSERT INTO knowledge.discovery_edges (
                src_id, dst_id, edge_type, response_type, weight, created_by
            )
            SELECT DISTINCT
                pairs.newer_id,
                pairs.older_id,
                'supersedes',
                'supersedes',
                1.0,
                d_new.agent_id
            FROM (
                SELECT
                    newer.properties::text::jsonb ->> 'id' AS newer_id,
                    older.properties::text::jsonb ->> 'id' AS older_id
                FROM %I."SUPERSEDES" s
                JOIN %I."Discovery" newer ON newer.id::text = s.start_id::text
                JOIN %I."Discovery" older ON older.id::text = s.end_id::text
            ) pairs
            JOIN knowledge.discoveries d_new ON d_new.id = pairs.newer_id
            JOIN knowledge.discoveries d_old ON d_old.id = pairs.older_id
            WHERE pairs.newer_id IS NOT NULL
              AND pairs.older_id IS NOT NULL
              AND pairs.newer_id <> pairs.older_id
            ON CONFLICT (src_id, dst_id, edge_type) DO NOTHING
        $q$, v_graph, v_graph, v_graph);
    END IF;
END $$;

INSERT INTO core.schema_migrations(version, name)
VALUES (86, 'backfill_supersedes_edges')
ON CONFLICT (version) DO NOTHING;

COMMIT;
