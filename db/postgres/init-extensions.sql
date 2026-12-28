-- Initialize extensions for governance database
-- This runs automatically when the container starts with an empty data volume

-- Required core extensions (ship in stock PostgreSQL contrib)
CREATE EXTENSION IF NOT EXISTS pgcrypto;
CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE EXTENSION IF NOT EXISTS "uuid-ossp";

-- Optional: pgvector for vector similarity search (e.g. bge-m3 / HNSW)
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_available_extensions WHERE name = 'vector') THEN
        CREATE EXTENSION IF NOT EXISTS vector;
    END IF;
END $$;

-- Log success
DO $$ BEGIN RAISE NOTICE 'Extensions initialized: pgcrypto, pg_trgm, uuid-ossp (+ optional vector)'; END $$;
