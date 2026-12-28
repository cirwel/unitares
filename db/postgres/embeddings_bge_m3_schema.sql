-- BGE-M3 Embeddings Table (Phase 2 of KG retrieval rebuild)
-- Version: 1.1.0
--
-- Optional parallel table for BGE-M3 (1024d) embeddings when pgvector is
-- available. Default `core.discovery_embeddings` remains 384d for MiniLM.
-- On stock PostgreSQL without pgvector this script is a safe no-op.
--
-- See docs/plans/2026-04-20-kg-retrieval-rebuild.md Phase 2.

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_available_extensions WHERE name = 'vector') THEN
        CREATE EXTENSION IF NOT EXISTS vector;
    END IF;
END $$;

-- =============================================================================
-- BGE-M3 EMBEDDINGS TABLE (1024d, created only when pgvector is installed)
-- =============================================================================

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'vector') THEN
        EXECUTE $ddl$
            CREATE TABLE IF NOT EXISTS core.discovery_embeddings_bge_m3 (
                discovery_id        TEXT PRIMARY KEY,
                embedding           vector(1024) NOT NULL,
                model_name          TEXT NOT NULL DEFAULT 'BAAI/bge-m3',
                created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
                updated_at          TIMESTAMPTZ NOT NULL DEFAULT now()
            )
        $ddl$;

        IF EXISTS (
            SELECT 1
            FROM pg_attribute a
            JOIN pg_class c ON c.oid = a.attrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            JOIN pg_type t ON t.oid = a.atttypid
            WHERE n.nspname = 'core'
              AND c.relname = 'discovery_embeddings_bge_m3'
              AND a.attname = 'embedding'
              AND NOT a.attisdropped
              AND t.typname = 'vector'
        ) THEN
            EXECUTE $ddl$
                CREATE INDEX IF NOT EXISTS idx_discovery_embeddings_bge_m3_hnsw
                    ON core.discovery_embeddings_bge_m3
                    USING hnsw (embedding vector_cosine_ops)
                    WITH (m = 16, ef_construction = 64)
            $ddl$;
        ELSE
            RAISE NOTICE 'Skipping vector cosine index on core.discovery_embeddings_bge_m3: existing embedding column is not pgvector (table predates pgvector).';
        END IF;

        IF EXISTS (
            SELECT 1 FROM pg_proc p
            JOIN pg_namespace n ON n.oid = p.pronamespace
            WHERE n.nspname = 'core' AND p.proname = 'update_timestamp'
        ) AND NOT EXISTS (
            SELECT 1 FROM pg_trigger
            WHERE tgname = 'trg_discovery_embeddings_bge_m3_updated_at'
        ) THEN
            EXECUTE $TRG$
                CREATE TRIGGER trg_discovery_embeddings_bge_m3_updated_at
                    BEFORE UPDATE ON core.discovery_embeddings_bge_m3
                    FOR EACH ROW EXECUTE FUNCTION core.update_timestamp()
            $TRG$;
        END IF;
    END IF;
END $$;
