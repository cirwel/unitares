-- Backfill existing Apache AGE SUPERSEDES edges into canonical SQL
-- knowledge.discovery_edges without mutating historical discovery statuses.
BEGIN;

DO $$
BEGIN
    IF to_regclass('governance_graph."SUPERSEDES"') IS NOT NULL
       AND to_regclass('governance_graph."Discovery"') IS NOT NULL THEN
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
            FROM governance_graph."SUPERSEDES" s
            JOIN governance_graph."Discovery" newer ON newer.id::text = s.start_id::text
            JOIN governance_graph."Discovery" older ON older.id::text = s.end_id::text
        ) pairs
        JOIN knowledge.discoveries d_new ON d_new.id = pairs.newer_id
        JOIN knowledge.discoveries d_old ON d_old.id = pairs.older_id
        WHERE pairs.newer_id IS NOT NULL
          AND pairs.older_id IS NOT NULL
          AND pairs.newer_id <> pairs.older_id
        ON CONFLICT (src_id, dst_id, edge_type) DO NOTHING;
    END IF;
END $$;

INSERT INTO core.schema_migrations(version, name)
VALUES (86, 'backfill_supersedes_edges')
ON CONFLICT (version) DO NOTHING;

COMMIT;
