-- Embeddings Schema for Semantic Search
-- Version: 1.1.0
--
-- Creates core.discovery_embeddings for semantic search:
--   - When pgvector is available, installs extension `vector`, stores 384d
--     `vector(384)` with an HNSW index and pgvector SQL helper functions.
--   - On stock PostgreSQL without pgvector, stores 384d `real[]` arrays for
--     the pure-NumPy local runtime (UNITARES_EMBEDDING_RUNTIME=numpy).
--
-- Run AFTER schema.sql

-- =============================================================================
-- OPTIONAL PGVECTOR EXTENSION
-- =============================================================================

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_available_extensions WHERE name = 'vector') THEN
        CREATE EXTENSION IF NOT EXISTS vector;
    END IF;
END $$;

-- =============================================================================
-- EMBEDDINGS TABLE & INDEXES
-- =============================================================================

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'vector') THEN
        EXECUTE $ddl$
            CREATE TABLE IF NOT EXISTS core.discovery_embeddings (
                discovery_id        TEXT PRIMARY KEY,
                embedding           vector(384) NOT NULL,
                model_name          TEXT NOT NULL DEFAULT 'all-MiniLM-L6-v2',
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
              AND c.relname = 'discovery_embeddings'
              AND a.attname = 'embedding'
              AND NOT a.attisdropped
              AND t.typname = 'vector'
        ) THEN
            EXECUTE $ddl$
                CREATE INDEX IF NOT EXISTS idx_discovery_embeddings_hnsw
                    ON core.discovery_embeddings
                    USING hnsw (embedding vector_cosine_ops)
                    WITH (m = 16, ef_construction = 64)
            $ddl$;
        ELSE
            RAISE NOTICE 'Skipping vector cosine index on core.discovery_embeddings: existing embedding column is not pgvector (table predates pgvector).';
        END IF;
    ELSE
        CREATE TABLE IF NOT EXISTS core.discovery_embeddings (
            discovery_id        TEXT PRIMARY KEY,
            embedding           real[] NOT NULL,
            model_name          TEXT NOT NULL DEFAULT 'all-MiniLM-L6-v2',
            created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at          TIMESTAMPTZ NOT NULL DEFAULT now()
        );
    END IF;
END $$;

-- Trigger to update updated_at (idempotent)
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_proc p
        JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE n.nspname = 'core' AND p.proname = 'update_timestamp'
    ) AND NOT EXISTS (
        SELECT 1 FROM pg_trigger
        WHERE tgname = 'trg_discovery_embeddings_updated_at'
    ) THEN
        EXECUTE $TRG$
            CREATE TRIGGER trg_discovery_embeddings_updated_at
                BEFORE UPDATE ON core.discovery_embeddings
                FOR EACH ROW EXECUTE FUNCTION core.update_timestamp()
        $TRG$;
    END IF;
END $$;

-- =============================================================================
-- HELPER FUNCTIONS (pgvector functions created only when vector column exists)
-- =============================================================================

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'vector')
       AND EXISTS (
           SELECT 1
           FROM pg_attribute a
           JOIN pg_class c ON c.oid = a.attrelid
           JOIN pg_namespace n ON n.oid = c.relnamespace
           JOIN pg_type t ON t.oid = a.atttypid
           WHERE n.nspname = 'core'
             AND c.relname = 'discovery_embeddings'
             AND a.attname = 'embedding'
             AND NOT a.attisdropped
             AND t.typname = 'vector'
       ) THEN
        -- Semantic search function
        -- Returns discovery_ids with similarity scores, ordered by similarity desc
        EXECUTE $fn$
            CREATE OR REPLACE FUNCTION core.semantic_search(
                query_embedding vector(384),
                limit_count INTEGER DEFAULT 10,
                min_similarity REAL DEFAULT 0.3
            )
            RETURNS TABLE (
                discovery_id TEXT,
                similarity REAL
            ) AS $body$
            BEGIN
                RETURN QUERY
                SELECT
                    de.discovery_id,
                    (1 - (de.embedding <=> query_embedding))::REAL AS similarity
                FROM core.discovery_embeddings de
                WHERE (1 - (de.embedding <=> query_embedding)) >= min_similarity
                ORDER BY de.embedding <=> query_embedding
                LIMIT limit_count;
            END;
            $body$ LANGUAGE plpgsql STABLE
        $fn$;

        -- Upsert embedding
        EXECUTE $fn$
            CREATE OR REPLACE FUNCTION core.upsert_embedding(
                p_discovery_id TEXT,
                p_embedding vector(384),
                p_model_name TEXT DEFAULT 'all-MiniLM-L6-v2'
            )
            RETURNS VOID AS $body$
            BEGIN
                INSERT INTO core.discovery_embeddings (discovery_id, embedding, model_name)
                VALUES (p_discovery_id, p_embedding, p_model_name)
                ON CONFLICT (discovery_id) DO UPDATE SET
                    embedding = EXCLUDED.embedding,
                    model_name = EXCLUDED.model_name,
                    updated_at = now();
            END;
            $body$ LANGUAGE plpgsql
        $fn$;

        -- Batch upsert embeddings (for backfill)
        EXECUTE $fn$
            CREATE OR REPLACE FUNCTION core.batch_upsert_embeddings(
                p_ids TEXT[],
                p_embeddings vector(384)[],
                p_model_name TEXT DEFAULT 'all-MiniLM-L6-v2'
            )
            RETURNS INTEGER AS $body$
            DECLARE
                v_count INTEGER;
            BEGIN
                INSERT INTO core.discovery_embeddings (discovery_id, embedding, model_name)
                SELECT unnest(p_ids), unnest(p_embeddings), p_model_name
                ON CONFLICT (discovery_id) DO UPDATE SET
                    embedding = EXCLUDED.embedding,
                    model_name = EXCLUDED.model_name,
                    updated_at = now();

                GET DIAGNOSTICS v_count = ROW_COUNT;
                RETURN v_count;
            END;
            $body$ LANGUAGE plpgsql
        $fn$;
    END IF;
END $$;

-- Get embeddings stats
CREATE OR REPLACE FUNCTION core.embeddings_stats()
RETURNS TABLE (
    total_embeddings BIGINT,
    model_name TEXT,
    oldest_embedding TIMESTAMPTZ,
    newest_embedding TIMESTAMPTZ
) AS $$
BEGIN
    RETURN QUERY
    SELECT
        COUNT(*)::BIGINT,
        de.model_name,
        MIN(de.created_at),
        MAX(de.created_at)
    FROM core.discovery_embeddings de
    GROUP BY de.model_name;
END;
$$ LANGUAGE plpgsql STABLE;
