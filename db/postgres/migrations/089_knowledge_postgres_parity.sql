-- Unify PostgreSQL knowledge graph parity before Apache AGE retirement:
-- 1. Add missing canonical metadata columns (confidence, archived_at, archive_reason)
--    to knowledge.discoveries and assert expected column types.
-- 2. Add text_pattern_ops index for SQL prefix-suggestion lookups (starts_with).
-- 3. Add canonical SQL concept tables (knowledge.concepts,
--    knowledge.discovery_concepts, knowledge.concept_relations) so
--    ConceptExtractor operates without Apache AGE.
-- 4. Conditionally backfill AGE-only confidence, archived_at, archive_reason,
--    and legacy provenance_chain values from governance_graph."Discovery" when
--    Apache AGE is present (complete no-op on plain PostgreSQL installs).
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

-- Conditional backfill of AGE-only vertex metadata into knowledge.discoveries.
-- Matches migration 086's single-graph auto-detection and skips cleanly when
-- AGE is absent.
DO $$
DECLARE
    v_graph TEXT;
    v_graph_count INTEGER := 0;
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

    IF v_graph IS NOT NULL THEN
        EXECUTE format($q$
            WITH raw_vertices AS (
                SELECT
                    properties::text::jsonb AS props
                FROM %I."Discovery"
            ),
            parsed AS (
                SELECT
                    props ->> 'id' AS disc_id,
                    CASE
                        WHEN NULLIF(btrim(props ->> 'archived_at'), '') IS NOT NULL
                             AND (props ->> 'archived_at') ~ '^\d{4}-\d{2}-\d{2}'
                        THEN (props ->> 'archived_at')::timestamptz
                        ELSE NULL
                    END AS age_archived_at,
                    NULLIF(btrim(props ->> 'archive_reason'), '') AS age_archive_reason,
                    CASE
                        WHEN jsonb_typeof(props -> 'metadata') = 'object'
                            THEN props -> 'metadata'
                        WHEN jsonb_typeof(props -> 'metadata') = 'string'
                             AND left(btrim(props ->> 'metadata'), 1) = '{'
                            THEN (props ->> 'metadata')::jsonb
                        ELSE NULL
                    END AS meta_json
                FROM raw_vertices
                WHERE props ->> 'id' IS NOT NULL
            ),
            extracted AS (
                SELECT
                    disc_id,
                    age_archived_at,
                    age_archive_reason,
                    CASE
                        WHEN meta_json IS NOT NULL
                             AND (meta_json ->> 'confidence') ~ '^-?[0-9]+(\.[0-9]+)?$'
                        THEN (meta_json ->> 'confidence')::real
                        ELSE NULL
                    END AS age_confidence,
                    CASE
                        WHEN meta_json IS NOT NULL
                             AND jsonb_typeof(meta_json -> 'provenance_chain') = 'array'
                             AND jsonb_array_length(meta_json -> 'provenance_chain') > 0
                        THEN meta_json -> 'provenance_chain'
                        ELSE NULL
                    END AS age_provenance_chain
                FROM parsed
            )
            UPDATE knowledge.discoveries d
            SET
                confidence = COALESCE(d.confidence, e.age_confidence),
                archived_at = COALESCE(d.archived_at, e.age_archived_at),
                archive_reason = COALESCE(d.archive_reason, e.age_archive_reason),
                provenance_chain = COALESCE(d.provenance_chain, e.age_provenance_chain)
            FROM extracted e
            WHERE d.id = e.disc_id
              AND (
                  (d.confidence IS NULL AND e.age_confidence IS NOT NULL)
                  OR (d.archived_at IS NULL AND e.age_archived_at IS NOT NULL)
                  OR (d.archive_reason IS NULL AND e.age_archive_reason IS NOT NULL)
                  OR (d.provenance_chain IS NULL AND e.age_provenance_chain IS NOT NULL)
              )
        $q$, v_graph);
    END IF;
END $$;

INSERT INTO core.schema_migrations(version, name)
VALUES (89, 'knowledge_postgres_parity')
ON CONFLICT (version) DO NOTHING;

COMMIT;
