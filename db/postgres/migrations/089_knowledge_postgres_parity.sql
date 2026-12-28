-- Unify PostgreSQL knowledge graph parity before Apache AGE retirement:
-- 1. Add missing canonical metadata columns (confidence, archived_at, archive_reason)
--    to knowledge.discoveries and assert expected column types.
-- 2. Add text_pattern_ops index for SQL prefix-suggestion lookups (starts_with).
-- 3. Add canonical SQL concept tables (knowledge.concepts,
--    knowledge.discovery_concepts, knowledge.concept_relations) so
--    ConceptExtractor operates without Apache AGE.
-- 4. Idempotently backfill missing SQL discovery_edges from discoveries.related_to
--    and discoveries.response_to_id, and conditionally backfill AGE-only vertex
--    metadata (confidence, archived_at, archive_reason, legacy provenance_chain)
--    and AGE-only RELATED_TO / RESPONDS_TO edges while preserving historical
--    updated_at timestamps and suppressing change-notice churn (no-op without AGE).
BEGIN;

ALTER TABLE knowledge.discoveries
    ADD COLUMN IF NOT EXISTS confidence REAL,
    ADD COLUMN IF NOT EXISTS archived_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS archive_reason TEXT;

DO $$
DECLARE
    v_conf_type TEXT;
    v_arch_at_type TEXT;
    v_arch_reason_type TEXT;
BEGIN
    SELECT udt_name INTO v_conf_type
    FROM information_schema.columns
    WHERE table_schema = 'knowledge' AND table_name = 'discoveries' AND column_name = 'confidence';

    SELECT udt_name INTO v_arch_at_type
    FROM information_schema.columns
    WHERE table_schema = 'knowledge' AND table_name = 'discoveries' AND column_name = 'archived_at';

    SELECT udt_name INTO v_arch_reason_type
    FROM information_schema.columns
    WHERE table_schema = 'knowledge' AND table_name = 'discoveries' AND column_name = 'archive_reason';

    IF v_conf_type NOT IN ('float4', 'float8', 'numeric') THEN
        RAISE EXCEPTION 'knowledge.discoveries.confidence has unexpected type: %', v_conf_type;
    END IF;
    IF v_arch_at_type NOT IN ('timestamptz', 'timestamp') THEN
        RAISE EXCEPTION 'knowledge.discoveries.archived_at has unexpected type: %', v_arch_at_type;
    END IF;
    IF v_arch_reason_type NOT IN ('text', 'varchar') THEN
        RAISE EXCEPTION 'knowledge.discoveries.archive_reason has unexpected type: %', v_arch_reason_type;
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS idx_knowledge_discoveries_id_pattern
    ON knowledge.discoveries (id text_pattern_ops);

-- Canonical SQL concept tables (replaces AGE Concept / ABOUT / RELATES_TO)
CREATE TABLE IF NOT EXISTS knowledge.concepts (
    concept_id          TEXT PRIMARY KEY,
    label               TEXT NOT NULL,
    source_tags         TEXT[] NOT NULL DEFAULT '{}',
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS knowledge.discovery_concepts (
    discovery_id        TEXT NOT NULL REFERENCES knowledge.discoveries(id) ON DELETE CASCADE,
    concept_id          TEXT NOT NULL REFERENCES knowledge.concepts(concept_id) ON DELETE CASCADE,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (discovery_id, concept_id)
);

CREATE INDEX IF NOT EXISTS idx_knowledge_discovery_concepts_concept
    ON knowledge.discovery_concepts(concept_id);

CREATE TABLE IF NOT EXISTS knowledge.concept_relations (
    src_concept_id      TEXT NOT NULL REFERENCES knowledge.concepts(concept_id) ON DELETE CASCADE,
    dst_concept_id      TEXT NOT NULL REFERENCES knowledge.concepts(concept_id) ON DELETE CASCADE,
    strength            REAL NOT NULL DEFAULT 1.0,
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (src_concept_id, dst_concept_id)
);

CREATE INDEX IF NOT EXISTS idx_knowledge_concept_relations_dst
    ON knowledge.concept_relations(dst_concept_id);

-- Backfill missing canonical SQL edges from existing discoveries.related_to and
-- discoveries.response_to_id columns so stats, orphan detection, connectivity,
-- and knowledge_flow all agree on legacy Postgres-written rows.
INSERT INTO knowledge.discovery_edges (
    src_id, dst_id, edge_type, response_type, weight, created_at, created_by
)
SELECT
    d.id,
    dst.id,
    'related',
    NULL,
    1.0,
    COALESCE(d.created_at, now()),
    d.agent_id
FROM knowledge.discoveries d
CROSS JOIN LATERAL unnest(COALESCE(d.related_to, ARRAY[]::text[])) AS rel(target_id)
JOIN knowledge.discoveries dst ON dst.id = rel.target_id
WHERE d.id <> dst.id
ON CONFLICT (src_id, dst_id, edge_type) DO NOTHING;

INSERT INTO knowledge.discovery_edges (
    src_id, dst_id, edge_type, response_type, weight, created_at, created_by
)
SELECT
    d.id,
    dst.id,
    'responds_to',
    CASE
        WHEN d.response_type IN (
            'extend', 'question', 'disagree', 'support', 'answer',
            'follow_up', 'correction', 'elaboration', 'supersedes'
        ) THEN d.response_type
        ELSE NULL
    END,
    1.0,
    COALESCE(d.created_at, now()),
    d.agent_id
FROM knowledge.discoveries d
JOIN knowledge.discoveries dst ON dst.id = d.response_to_id
WHERE d.response_to_id IS NOT NULL
  AND d.id <> dst.id
ON CONFLICT (src_id, dst_id, edge_type) DO NOTHING;

-- Conditional backfill of AGE-only vertex metadata and AGE-only RELATED_TO /
-- RESPONDS_TO edges into canonical SQL tables. Disables updated_at and
-- change-notice triggers around the backfill UPDATE (same single-transaction
-- precedent as migration 065) so historical timestamps and unread notices are
-- untouched. Skips cleanly when Apache AGE is absent.
DO $$
DECLARE
    v_graph TEXT;
    v_graph_count INTEGER := 0;
    v_has_ts_trigger BOOLEAN := FALSE;
    v_has_notice_trigger BOOLEAN := FALSE;
    v_rec RECORD;
    v_props JSONB;
    v_meta JSONB;
    v_disc_id TEXT;
    v_dst_id TEXT;
    v_archived_at TIMESTAMPTZ;
    v_archive_reason TEXT;
    v_confidence REAL;
    v_prov_chain JSONB;
    v_edge_props JSONB;
    v_weight REAL;
    v_edge_meta JSONB;
    v_resp_type TEXT;
BEGIN
    IF to_regclass('governance_graph."Discovery"') IS NOT NULL THEN
        v_graph := 'governance_graph';
    ELSE
        SELECT COUNT(DISTINCT t_disc.table_schema)
        INTO v_graph_count
        FROM information_schema.tables t_disc
        JOIN information_schema.tables t_tag
          ON t_tag.table_schema = t_disc.table_schema
         AND t_tag.table_name = 'Tag'
        WHERE t_disc.table_name = 'Discovery';

        IF v_graph_count = 1 THEN
            SELECT DISTINCT t_disc.table_schema
            INTO v_graph
            FROM information_schema.tables t_disc
            JOIN information_schema.tables t_tag
              ON t_tag.table_schema = t_disc.table_schema
             AND t_tag.table_name = 'Tag'
            WHERE t_disc.table_name = 'Discovery';
        END IF;
    END IF;

    IF v_graph IS NULL THEN
        RETURN;
    END IF;

    SELECT EXISTS (
        SELECT 1 FROM pg_trigger
        WHERE tgrelid = 'knowledge.discoveries'::regclass
          AND tgname = 'trg_knowledge_discoveries_updated_at'
          AND NOT tgisinternal
    ) INTO v_has_ts_trigger;

    SELECT EXISTS (
        SELECT 1 FROM pg_trigger
        WHERE tgrelid = 'knowledge.discoveries'::regclass
          AND tgname = 'discoveries_change_notice'
          AND NOT tgisinternal
    ) INTO v_has_notice_trigger;

    IF v_has_ts_trigger THEN
        EXECUTE 'ALTER TABLE knowledge.discoveries DISABLE TRIGGER trg_knowledge_discoveries_updated_at';
    END IF;
    IF v_has_notice_trigger THEN
        EXECUTE 'ALTER TABLE knowledge.discoveries DISABLE TRIGGER discoveries_change_notice';
    END IF;

    -- 1. Backfill AGE-only vertex metadata safely row-by-row so malformed JSON
    --    or unparseable legacy timestamps never abort the migration.
    FOR v_rec IN EXECUTE format(
        'SELECT properties::text AS raw_props FROM %I."Discovery"',
        v_graph
    ) LOOP
        BEGIN
            v_props := v_rec.raw_props::jsonb;
        EXCEPTION WHEN OTHERS THEN
            CONTINUE;
        END;

        v_disc_id := v_props ->> 'id';
        IF v_disc_id IS NULL OR v_disc_id = '' THEN
            CONTINUE;
        END IF;

        v_archived_at := NULL;
        IF NULLIF(btrim(v_props ->> 'archived_at'), '') IS NOT NULL THEN
            BEGIN
                v_archived_at := (v_props ->> 'archived_at')::timestamptz;
            EXCEPTION WHEN OTHERS THEN
                v_archived_at := NULL;
            END;
        END IF;

        v_archive_reason := NULLIF(btrim(v_props ->> 'archive_reason'), '');

        v_meta := NULL;
        IF jsonb_typeof(v_props -> 'metadata') = 'object' THEN
            v_meta := v_props -> 'metadata';
        ELSIF jsonb_typeof(v_props -> 'metadata') = 'string'
              AND left(btrim(v_props ->> 'metadata'), 1) = '{' THEN
            BEGIN
                v_meta := (v_props ->> 'metadata')::jsonb;
            EXCEPTION WHEN OTHERS THEN
                v_meta := NULL;
            END;
        END IF;

        v_confidence := NULL;
        IF v_meta IS NOT NULL AND NULLIF(btrim(v_meta ->> 'confidence'), '') IS NOT NULL THEN
            BEGIN
                v_confidence := (v_meta ->> 'confidence')::real;
            EXCEPTION WHEN OTHERS THEN
                v_confidence := NULL;
            END;
        END IF;

        v_prov_chain := NULL;
        IF v_meta IS NOT NULL
           AND jsonb_typeof(v_meta -> 'provenance_chain') = 'array'
           AND jsonb_array_length(v_meta -> 'provenance_chain') > 0 THEN
            v_prov_chain := v_meta -> 'provenance_chain';
        END IF;

        IF v_confidence IS NOT NULL
           OR v_archived_at IS NOT NULL
           OR v_archive_reason IS NOT NULL
           OR v_prov_chain IS NOT NULL THEN
            UPDATE knowledge.discoveries d
            SET
                confidence = COALESCE(d.confidence, v_confidence),
                archived_at = COALESCE(d.archived_at, v_archived_at),
                archive_reason = COALESCE(d.archive_reason, v_archive_reason),
                provenance_chain = COALESCE(d.provenance_chain, v_prov_chain)
            WHERE d.id = v_disc_id
              AND (
                  (d.confidence IS NULL AND v_confidence IS NOT NULL)
                  OR (d.archived_at IS NULL AND v_archived_at IS NOT NULL)
                  OR (d.archive_reason IS NULL AND v_archive_reason IS NOT NULL)
                  OR (d.provenance_chain IS NULL AND v_prov_chain IS NOT NULL)
              );
        END IF;
    END LOOP;

    -- Graph ids are compared as text, as in migration 086: their equality
    -- operator lives in ag_catalog, which is not on a migration's search_path.
    -- 2. Backfill AGE-only RELATED_TO edges (including manual link_discoveries
    --    weight/reason metadata) into knowledge.discovery_edges and related_to.
    IF to_regclass(format('%I."RELATED_TO"', v_graph)) IS NOT NULL THEN
        FOR v_rec IN EXECUTE format(
            $q$
            SELECT
                s.properties::text AS src_props,
                t.properties::text AS dst_props,
                e.properties::text AS edge_props
            FROM %I."RELATED_TO" e
            JOIN %I."Discovery" s ON s.id::text = e.start_id::text
            JOIN %I."Discovery" t ON t.id::text = e.end_id::text
            $q$,
            v_graph, v_graph, v_graph
        ) LOOP
            BEGIN
                v_disc_id := (v_rec.src_props::jsonb) ->> 'id';
                v_dst_id := (v_rec.dst_props::jsonb) ->> 'id';
                v_edge_props := COALESCE(v_rec.edge_props::jsonb, '{}'::jsonb);
            EXCEPTION WHEN OTHERS THEN
                CONTINUE;
            END;

            IF v_disc_id IS NULL OR v_dst_id IS NULL OR v_disc_id = v_dst_id THEN
                CONTINUE;
            END IF;

            v_weight := 1.0;
            IF NULLIF(btrim(v_edge_props ->> 'strength'), '') IS NOT NULL THEN
                BEGIN
                    v_weight := (v_edge_props ->> 'strength')::real;
                EXCEPTION WHEN OTHERS THEN
                    v_weight := 1.0;
                END;
            END IF;

            v_edge_meta := NULL;
            IF NULLIF(btrim(v_edge_props ->> 'reason'), '') IS NOT NULL THEN
                v_edge_meta := jsonb_build_object('reason', v_edge_props ->> 'reason');
            END IF;

            IF EXISTS (SELECT 1 FROM knowledge.discoveries WHERE id = v_disc_id)
               AND EXISTS (SELECT 1 FROM knowledge.discoveries WHERE id = v_dst_id) THEN
                INSERT INTO knowledge.discovery_edges (
                    src_id, dst_id, edge_type, response_type, weight, metadata
                ) VALUES (
                    v_disc_id, v_dst_id, 'related', NULL, v_weight, v_edge_meta
                )
                ON CONFLICT (src_id, dst_id, edge_type) DO UPDATE SET
                    weight = CASE
                        WHEN knowledge.discovery_edges.weight = 1.0 AND EXCLUDED.weight <> 1.0
                        THEN EXCLUDED.weight
                        ELSE knowledge.discovery_edges.weight
                    END,
                    metadata = COALESCE(knowledge.discovery_edges.metadata, EXCLUDED.metadata);

                UPDATE knowledge.discoveries
                SET related_to = array_append(COALESCE(related_to, ARRAY[]::text[]), v_dst_id)
                WHERE id = v_disc_id
                  AND NOT (v_dst_id = ANY(COALESCE(related_to, ARRAY[]::text[])));
            END IF;
        END LOOP;
    END IF;

    -- 3. Backfill AGE-only RESPONDS_TO edges into both knowledge.discovery_edges
    --    and knowledge.discoveries.response_to_id (when NULL) so SQL response-chain
    --    traversal and kg_link_counts see imported replies.
    IF to_regclass(format('%I."RESPONDS_TO"', v_graph)) IS NOT NULL THEN
        FOR v_rec IN EXECUTE format(
            $q$
            SELECT
                s.properties::text AS src_props,
                t.properties::text AS dst_props,
                e.properties::text AS edge_props
            FROM %I."RESPONDS_TO" e
            JOIN %I."Discovery" s ON s.id::text = e.start_id::text
            JOIN %I."Discovery" t ON t.id::text = e.end_id::text
            $q$,
            v_graph, v_graph, v_graph
        ) LOOP
            BEGIN
                v_disc_id := (v_rec.src_props::jsonb) ->> 'id';
                v_dst_id := (v_rec.dst_props::jsonb) ->> 'id';
                v_edge_props := COALESCE(v_rec.edge_props::jsonb, '{}'::jsonb);
            EXCEPTION WHEN OTHERS THEN
                CONTINUE;
            END;

            IF v_disc_id IS NULL OR v_dst_id IS NULL OR v_disc_id = v_dst_id THEN
                CONTINUE;
            END IF;

            v_resp_type := NULLIF(btrim(v_edge_props ->> 'type'), '');
            IF v_resp_type NOT IN (
                'extend', 'question', 'disagree', 'support', 'answer',
                'follow_up', 'correction', 'elaboration', 'supersedes'
            ) THEN
                v_resp_type := NULL;
            END IF;

            IF EXISTS (SELECT 1 FROM knowledge.discoveries WHERE id = v_disc_id)
               AND EXISTS (SELECT 1 FROM knowledge.discoveries WHERE id = v_dst_id) THEN
                INSERT INTO knowledge.discovery_edges (
                    src_id, dst_id, edge_type, response_type, weight
                ) VALUES (
                    v_disc_id, v_dst_id, 'responds_to', v_resp_type, 1.0
                )
                ON CONFLICT (src_id, dst_id, edge_type) DO NOTHING;

                UPDATE knowledge.discoveries
                SET response_to_id = v_dst_id,
                    response_type = COALESCE(response_type, v_resp_type)
                WHERE id = v_disc_id
                  AND response_to_id IS NULL;
            END IF;
        END LOOP;
    END IF;

    IF v_has_ts_trigger THEN
        EXECUTE 'ALTER TABLE knowledge.discoveries ENABLE TRIGGER trg_knowledge_discoveries_updated_at';
    END IF;
    IF v_has_notice_trigger THEN
        EXECUTE 'ALTER TABLE knowledge.discoveries ENABLE TRIGGER discoveries_change_notice';
    END IF;
END $$;

INSERT INTO core.schema_migrations(version, name)
VALUES (89, 'knowledge_postgres_parity')
ON CONFLICT (version) DO NOTHING;

COMMIT;
