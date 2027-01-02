-- PostgreSQL Schema for Governance MCP
-- Version: 1.0.0
--
-- Architecture:
--   core.*   - Operational tables (identities, sessions, calibration, agent_state)
--   audit.*  - Time-series event data (partitioned by month)
--
-- Run order: 1) init-extensions.sql  2) This file  3) knowledge_schema.sql  4) partitions.sql

-- =============================================================================
-- EXTENSIONS
-- =============================================================================

CREATE EXTENSION IF NOT EXISTS pgcrypto;      -- Required contrib extension (retained in stack contract; core.verify_api_key uses crypt() only for historical bcrypt rows when installed)
CREATE EXTENSION IF NOT EXISTS pg_trgm;       -- Trigram similarity for FTS
-- Optional extensions (enabled conditionally by init-extensions.sql / embeddings_schema.sql):
--   vector  - pgvector for HNSW / bge-m3 similarity search
--   pg_cron - scheduled partition management

-- =============================================================================
-- CORE SCHEMA - Operational Data
-- =============================================================================

CREATE SCHEMA IF NOT EXISTS core;

-- -----------------------------------------------------------------------------
-- Agents (core agent identity - matches ticket requirements)
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS core.agents (
    id                  TEXT PRIMARY KEY,
    api_key             TEXT NOT NULL,
    label               TEXT,                               -- Display name; cosmetic only (name-claim identity recovery removed 2026-04-17, identity-invariant #4)
    status              TEXT DEFAULT 'active'
                        CHECK (status IN ('active', 'paused', 'archived', 'waiting_input')),
    purpose             TEXT,
    notes               TEXT,
    tags                TEXT[],
    created_at          TIMESTAMPTZ DEFAULT NOW(),
    updated_at          TIMESTAMPTZ DEFAULT NOW(),
    archived_at         TIMESTAMPTZ,
    parent_agent_id     TEXT REFERENCES core.agents(id),
    spawn_reason        TEXT
);

CREATE INDEX IF NOT EXISTS idx_agents_status ON core.agents(status) WHERE status = 'active';
CREATE INDEX IF NOT EXISTS idx_agents_parent ON core.agents(parent_agent_id) WHERE parent_agent_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_agents_created_at ON core.agents(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_agents_label ON core.agents(label) WHERE label IS NOT NULL;

-- Helper function for updated_at triggers (must be defined before triggers)
CREATE OR REPLACE FUNCTION core.update_timestamp()
RETURNS TRIGGER AS $$
BEGIN
    NEW.updated_at = now();
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

-- Trigger to update updated_at
CREATE TRIGGER trg_agents_updated_at
    BEFORE UPDATE ON core.agents
    FOR EACH ROW EXECUTE FUNCTION core.update_timestamp();

-- -----------------------------------------------------------------------------
-- Identities (migrated from agent_metadata) - kept for backward compatibility
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS core.identities (
    identity_id         BIGSERIAL PRIMARY KEY,
    agent_id            TEXT NOT NULL UNIQUE REFERENCES core.agents(id) ON DELETE CASCADE,
    api_key_hash        TEXT NOT NULL,                    -- SHA-256 hex digest ('' when keyless)
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    disabled_at         TIMESTAMPTZ NULL,
    last_activity_at    TIMESTAMPTZ NULL,

    -- Lineage (canonical; traversed via recursive CTE in lineage_reachability.py)
    parent_agent_id     TEXT NULL REFERENCES core.agents(id),
    spawn_reason        TEXT NULL,

    -- Status
    status              TEXT NOT NULL DEFAULT 'active'
                        CHECK (status IN ('active', 'archived', 'disabled', 'deleted', 'waiting_input', 'paused')),

    -- Flexible metadata (tags, lifecycle_events, etc.)
    metadata            JSONB NOT NULL DEFAULT '{}'::jsonb,

    -- For FTS on metadata
    metadata_tsv        TSVECTOR GENERATED ALWAYS AS (
                            to_tsvector('english', coalesce(agent_id, '') || ' ' ||
                                        coalesce(metadata->>'description', '') || ' ' ||
                                        coalesce(metadata->>'tags', ''))
                        ) STORED
);

CREATE INDEX IF NOT EXISTS idx_identities_agent_id ON core.identities(agent_id);
CREATE INDEX IF NOT EXISTS idx_identities_status ON core.identities(status) WHERE status = 'active';
CREATE INDEX IF NOT EXISTS idx_identities_parent ON core.identities(parent_agent_id) WHERE parent_agent_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_identities_created_at ON core.identities(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_identities_last_activity_at ON core.identities(last_activity_at DESC NULLS LAST);
CREATE INDEX IF NOT EXISTS idx_identities_metadata_gin ON core.identities USING GIN (metadata jsonb_path_ops);
CREATE INDEX IF NOT EXISTS idx_identities_metadata_tsv ON core.identities USING GIN (metadata_tsv);

-- Trigger to update updated_at (function already defined above)
CREATE TRIGGER trg_identities_updated_at
    BEFORE UPDATE ON core.identities
    FOR EACH ROW EXECUTE FUNCTION core.update_timestamp();

-- -----------------------------------------------------------------------------
-- Agent Sessions (session binding - matches ticket requirements)
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS core.agent_sessions (
    agent_id            TEXT PRIMARY KEY REFERENCES core.agents(id) ON DELETE CASCADE,
    session_key         TEXT,
    bound_at            TIMESTAMPTZ,
    last_activity       TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_session_key ON core.agent_sessions(session_key);

-- -----------------------------------------------------------------------------
-- Sessions (migrated from session_identities) - kept for backward compatibility
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS core.sessions (
    session_id          TEXT PRIMARY KEY,
    identity_id         BIGINT NOT NULL REFERENCES core.identities(identity_id) ON DELETE CASCADE,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_active         TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at          TIMESTAMPTZ NOT NULL,

    -- Client info
    client_type         TEXT NULL,                        -- sse, stdio, http
    client_info         JSONB NOT NULL DEFAULT '{}'::jsonb,

    -- Session state
    is_active           BOOLEAN NOT NULL DEFAULT TRUE,
    metadata            JSONB NOT NULL DEFAULT '{}'::jsonb
);

CREATE INDEX IF NOT EXISTS idx_sessions_identity_id ON core.sessions(identity_id);
CREATE INDEX IF NOT EXISTS idx_sessions_expires_at ON core.sessions(expires_at) WHERE is_active = TRUE;
CREATE INDEX IF NOT EXISTS idx_sessions_active ON core.sessions(is_active, last_active DESC);

-- -----------------------------------------------------------------------------
-- Durable runtime state (migration 090): OAuth state and provider cooldowns
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS core.oauth_state (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_oauth_state_expires
    ON core.oauth_state (expires_at);

CREATE TABLE IF NOT EXISTS core.provider_cooldowns (
    host_id            TEXT PRIMARY KEY,
    reason             TEXT,
    retry_after        DOUBLE PRECISION NOT NULL,
    retry_after_source TEXT NOT NULL CHECK (retry_after_source IN ('provider', 'backoff')),
    failures           INTEGER NOT NULL DEFAULT 1,
    detail             TEXT NOT NULL DEFAULT '',
    recorded_at        DOUBLE PRECISION NOT NULL DEFAULT 0,
    expires_at         TIMESTAMPTZ NOT NULL,
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_provider_cooldowns_expires
    ON core.provider_cooldowns (expires_at);

-- -----------------------------------------------------------------------------
-- Agent State (EISV metrics, regime, coherence)
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS core.agent_state (
    state_id            BIGSERIAL PRIMARY KEY,
    identity_id         BIGINT NOT NULL REFERENCES core.identities(identity_id) ON DELETE CASCADE,
    recorded_at         TIMESTAMPTZ NOT NULL DEFAULT now(),

    -- EISV metrics (denormalized for fast queries)
    entropy             REAL NOT NULL DEFAULT 0.5,
    integrity           REAL NOT NULL DEFAULT 0.5,
    -- RETIRED 2026-03-26 (commit 20684dd1); was 1.0 - S. Nullable so a
    -- dead field can read as UNKNOWN rather than as a measured value.
    -- See migration 058. Writers already OMIT the column entirely (#1525) —
    -- omission is order-safe in both directions: pre-058 the old DEFAULT 0.5
    -- absorbs the insert, post-058 omitted lands as NULL. Do NOT "finish"
    -- this by writing explicit NULLs — that breaks inserts wherever the
    -- manual migration lags the code deploy.
    stability_index     REAL,
    volatility          REAL NOT NULL DEFAULT 0.1,

    -- Derived
    -- TRANSITION admitted + 'unknown' coercion sink: migration 063. 'unknown'
    -- has no producer other than the record_agent_state fallback, so a row
    -- carrying it is a coercion event by construction (raw value preserved at
    -- state_json.regime_raw). Rows with regime='nominal' AND synthetic IS NOT
    -- TRUE predate 063 and are unrecoverable coercion casualties.
    regime              TEXT NOT NULL DEFAULT 'nominal'
                        CHECK (regime IN ('nominal', 'warning', 'critical', 'recovery', 'EXPLORATION', 'CONVERGENCE', 'DIVERGENCE', 'STABLE', 'TRANSITION', 'unknown')),
    coherence           REAL NOT NULL DEFAULT 1.0,

    -- Full state snapshot (for complex queries)
    state_json          JSONB NOT NULL DEFAULT '{}'::jsonb,

    -- Forward-only warrant label. Historical rows may be NULL because
    -- pre-040 process_agent_update inputs were not recoverably persisted.
    epistemic_class     TEXT
                        CHECK (epistemic_class IS NULL OR epistemic_class IN (
                            'agent_report',
                            'substrate_observation',
                            'substrate_interpretation',
                            'prediction',
                            'synthetic'
                        )),

    -- Epoch (added by migration 007; backported here so base DDL is honest
    -- under R1 v3.3-F. Bumped when EISV coupling constants, coherence formulas,
    -- or calibration logic change in a way that invalidates existing rows.)
    epoch               INTEGER NOT NULL DEFAULT 1,

    -- Optional link to the neutral checkpoint that produced this assessed state
    -- row (migration 095 adds FK to core.checkpoints(checkpoint_id) ON DELETE
    -- SET NULL after migration 081 creates core.checkpoints).
    checkpoint_id       UUID,

    -- Unique constraint: one state per identity per timestamp
    UNIQUE (identity_id, recorded_at)
);

CREATE INDEX IF NOT EXISTS idx_agent_state_identity_time ON core.agent_state(identity_id, recorded_at DESC);
CREATE INDEX IF NOT EXISTS idx_agent_state_regime ON core.agent_state(regime) WHERE regime != 'nominal';
CREATE INDEX IF NOT EXISTS idx_agent_state_epoch ON core.agent_state(epoch);
CREATE INDEX IF NOT EXISTS idx_agent_state_epistemic_class
    ON core.agent_state(epistemic_class, recorded_at DESC)
    WHERE epistemic_class IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_agent_state_checkpoint_id
    ON core.agent_state(checkpoint_id)
    WHERE checkpoint_id IS NOT NULL;

-- -----------------------------------------------------------------------------
-- Substrate Observations (identity-free check-in floor; migration 048)
-- -----------------------------------------------------------------------------
-- A measurement that a session ran but never onboarded — NOT an identity claim.
-- Nothing in the trajectory/trust/calibration/EISV/similarity path reads this
-- table. No FK to core.identities by design: the sink stays identity-free.
CREATE TABLE IF NOT EXISTS core.substrate_observations (
    observation_id   BIGSERIAL PRIMARY KEY,
    slot_key         TEXT        NOT NULL,
    fingerprint      TEXT,
    event            TEXT        NOT NULL DEFAULT 'turn_stop',
    tool_count       INTEGER     NOT NULL DEFAULT 0,
    summary_excerpt  TEXT,
    plugin_version   TEXT,
    claimed_by_uuid  UUID,  -- nullable forward hook; set if an onboarded identity later claims this slot. No FK by design.
    observed_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_substrate_obs_slot
    ON core.substrate_observations (slot_key);
CREATE INDEX IF NOT EXISTS idx_substrate_obs_observed_at
    ON core.substrate_observations (observed_at DESC);
CREATE INDEX IF NOT EXISTS idx_substrate_obs_unclaimed
    ON core.substrate_observations (observed_at DESC)
    WHERE claimed_by_uuid IS NULL;

-- -----------------------------------------------------------------------------
-- Schema Migrations (track applied migrations)
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS core.schema_migrations (
    version             INTEGER PRIMARY KEY,
    name                TEXT NOT NULL,
    applied_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Insert initial migration marker
INSERT INTO core.schema_migrations (version, name, applied_at)
VALUES (1, 'initial_schema', NOW())
ON CONFLICT (version) DO NOTHING;

-- -----------------------------------------------------------------------------
-- Calibration (single-row config)
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS core.calibration (
    id                  BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (id = TRUE),  -- Ensures single row
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    version             INTEGER NOT NULL DEFAULT 1,
    data                JSONB NOT NULL DEFAULT '{}'::jsonb
);

-- Insert default row
INSERT INTO core.calibration (id, data)
VALUES (TRUE, '{"lambda1_threshold": 0.3, "lambda2_threshold": 0.7}'::jsonb)
ON CONFLICT (id) DO NOTHING;

-- -----------------------------------------------------------------------------
-- Dialectic Sessions
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS core.dialectic_sessions (
    session_id              TEXT PRIMARY KEY,
    paused_agent_id         TEXT NOT NULL,
    reviewer_agent_id       TEXT,
    phase                   TEXT NOT NULL DEFAULT 'awaiting_thesis',
    status                  TEXT NOT NULL DEFAULT 'active',
    created_at              TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at              TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    -- Session metadata
    reason                  TEXT,                       -- why the session was created
    discovery_id            TEXT,                       -- link to disputed discovery
    dispute_type            TEXT,                       -- dispute, correction, verification
    session_type            TEXT,                       -- recovery, dispute, exploration, design_review
    topic                   TEXT,                       -- exploration topic / root cause summary
    max_synthesis_rounds    INTEGER,
    synthesis_round         INTEGER DEFAULT 0,
    transcript_revision     BIGINT NOT NULL DEFAULT 0,
    resolution_saga_revision BIGINT NOT NULL DEFAULT 0,
    paused_agent_state_json JSONB,                      -- state snapshot at session creation
    trigger_source          TEXT,                       -- circuit_breaker, manual, loop_detection, etc.

    -- Resolution
    resolution_json         JSONB,                      -- canonical Resolution.to_dict()

    -- Quorum voting
    quorum_reviewer_ids     JSONB,                      -- JSON array of reviewer agent IDs
    quorum_deadline         TIMESTAMPTZ,
    quorum_result           JSONB,                      -- voting results

    -- Constraints
    CONSTRAINT dialectic_sessions_transcript_revision_nonnegative
        CHECK (transcript_revision >= 0),
    CONSTRAINT dialectic_sessions_resolution_saga_revision_nonnegative
        CHECK (resolution_saga_revision >= 0),
    CHECK (phase IN ('awaiting_thesis', 'thesis', 'antithesis', 'synthesis',
                     'resolved', 'escalated', 'failed', 'quorum_voting')),
    CHECK (status IN ('active', 'resolved', 'escalated', 'failed', 'quorum_voting'))
);

CREATE INDEX IF NOT EXISTS idx_dialectic_sessions_paused_agent ON core.dialectic_sessions(paused_agent_id);
CREATE INDEX IF NOT EXISTS idx_dialectic_sessions_reviewer ON core.dialectic_sessions(reviewer_agent_id);
CREATE INDEX IF NOT EXISTS idx_dialectic_sessions_status ON core.dialectic_sessions(status);
CREATE INDEX IF NOT EXISTS idx_dialectic_sessions_phase ON core.dialectic_sessions(phase);
CREATE INDEX IF NOT EXISTS idx_dialectic_sessions_created_at ON core.dialectic_sessions(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_dialectic_paused ON core.dialectic_sessions(paused_agent_id, status);
CREATE INDEX IF NOT EXISTS idx_dialectic_reviewer ON core.dialectic_sessions(reviewer_agent_id, status);

-- Trigger to update updated_at
CREATE TRIGGER trg_dialectic_sessions_updated_at
    BEFORE UPDATE ON core.dialectic_sessions
    FOR EACH ROW EXECUTE FUNCTION core.update_timestamp();

-- -----------------------------------------------------------------------------
-- Dialectic Messages
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS core.dialectic_messages (
    message_id            BIGSERIAL PRIMARY KEY,
    session_id            TEXT NOT NULL REFERENCES core.dialectic_sessions(session_id) ON DELETE CASCADE,
    agent_id              TEXT NOT NULL,
    message_type          TEXT NOT NULL,          -- thesis, antithesis, synthesis, system, quorum_vote, failed
    timestamp             TIMESTAMPTZ NOT NULL DEFAULT now(),

    -- Message content
    root_cause            TEXT,
    proposed_conditions   JSONB,                 -- JSON array
    reasoning             TEXT,
    observed_metrics      JSONB,                  -- JSON object (for antithesis)
    concerns              JSONB,                  -- JSON array (for antithesis)
    agrees                BOOLEAN,                -- for synthesis convergence
    signature             TEXT
);

CREATE INDEX IF NOT EXISTS idx_dialectic_messages_session ON core.dialectic_messages(session_id);
CREATE INDEX IF NOT EXISTS idx_dialectic_messages_type ON core.dialectic_messages(message_type);
CREATE INDEX IF NOT EXISTS idx_dialectic_messages_timestamp ON core.dialectic_messages(timestamp DESC);

-- -----------------------------------------------------------------------------
-- Discovery Embeddings (vector(384) when pgvector is installed, else real[])
-- -----------------------------------------------------------------------------
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'vector') THEN
        CREATE TABLE IF NOT EXISTS core.discovery_embeddings (
            discovery_id        TEXT PRIMARY KEY,
            embedding           vector(384) NOT NULL,       -- all-MiniLM-L6-v2 outputs 384 dims
            model_name          TEXT DEFAULT 'all-MiniLM-L6-v2',
            created_at          TIMESTAMPTZ DEFAULT NOW(),
            updated_at          TIMESTAMPTZ DEFAULT NOW()
        );

        -- HNSW index for fast cosine similarity search (only when the existing
        -- embedding column is actually pgvector's `vector`, not a pre-pgvector `real[]`).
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
            NULL;
            CREATE INDEX IF NOT EXISTS idx_discovery_embeddings_cosine
                ON core.discovery_embeddings
                USING hnsw (embedding vector_cosine_ops);
        ELSE
            RAISE NOTICE 'Skipping vector cosine index on core.discovery_embeddings: existing embedding column is not pgvector (table predates pgvector).';
        END IF;
    ELSE
        CREATE TABLE IF NOT EXISTS core.discovery_embeddings (
            discovery_id        TEXT PRIMARY KEY,
            embedding           real[] NOT NULL,            -- all-MiniLM-L6-v2 outputs 384 dims (pure-NumPy runtime)
            model_name          TEXT DEFAULT 'all-MiniLM-L6-v2',
            created_at          TIMESTAMPTZ DEFAULT NOW(),
            updated_at          TIMESTAMPTZ DEFAULT NOW()
        );
    END IF;
END $$;

COMMENT ON TABLE core.discovery_embeddings IS 'Vector embeddings for semantic search over knowledge graph discoveries';

-- =============================================================================
-- AUDIT SCHEMA - Time-Series Event Data (Partitioned)
-- =============================================================================

CREATE SCHEMA IF NOT EXISTS audit;

-- -----------------------------------------------------------------------------
-- Rate Limits (for knowledge graph rate limiting)
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS audit.rate_limits (
    agent_id            TEXT NOT NULL,
    timestamp           TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (agent_id, timestamp)
);

CREATE INDEX IF NOT EXISTS idx_rate_limits_agent_timestamp ON audit.rate_limits(agent_id, timestamp);

-- -----------------------------------------------------------------------------
-- Audit Events (partitioned by month)
-- Migrated from audit_events SQLite table
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS audit.events (
    ts                  TIMESTAMPTZ NOT NULL,
    event_id            UUID NOT NULL DEFAULT gen_random_uuid(),
    agent_id            TEXT NULL,
    session_id          TEXT NULL,
    event_type          TEXT NOT NULL,
    confidence          REAL NOT NULL DEFAULT 1.0,
    payload             JSONB NOT NULL DEFAULT '{}'::jsonb,

    -- Deduplication hash (matches SQLite raw_hash)
    raw_hash            TEXT NULL,

    PRIMARY KEY (ts, event_id)
) PARTITION BY RANGE (ts);

-- FTS on payload
ALTER TABLE audit.events ADD COLUMN IF NOT EXISTS payload_tsv TSVECTOR;

-- Note: Indexes are created per-partition in partitions.sql

-- -----------------------------------------------------------------------------
-- External Event Fingerprints (durable dedup for POST /v1/external/events)
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS audit.external_event_fingerprints (
    fingerprint TEXT PRIMARY KEY,
    event_type  TEXT NOT NULL,
    agent_id    TEXT NOT NULL,
    event_id    UUID NOT NULL,
    event_ts    TIMESTAMPTZ NOT NULL,
    producer    TEXT NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_external_event_fingerprints_agent_ts
    ON audit.external_event_fingerprints (agent_id, event_ts DESC);

-- -----------------------------------------------------------------------------
-- Tool Usage (partitioned by month)
-- Migrated from tool_usage.jsonl
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS audit.tool_usage (
    ts                  TIMESTAMPTZ NOT NULL,
    usage_id            UUID NOT NULL DEFAULT gen_random_uuid(),
    agent_id            TEXT NULL,
    session_id          TEXT NULL,
    tool_name           TEXT NOT NULL,
    latency_ms          INTEGER NULL,
    success             BOOLEAN NOT NULL DEFAULT TRUE,
    error_type          TEXT NULL,
    payload             JSONB NOT NULL DEFAULT '{}'::jsonb,

    PRIMARY KEY (ts, usage_id)
) PARTITION BY RANGE (ts);

-- =============================================================================
-- HELPER FUNCTIONS
-- =============================================================================

-- Hash API key for storage (canonical SHA-256 lowercase hex; matches src/agent_storage.py)
CREATE OR REPLACE FUNCTION core.hash_api_key(raw_key TEXT)
RETURNS TEXT AS $$
BEGIN
    IF raw_key IS NULL THEN
        RETURN NULL;
    END IF;
    IF raw_key = '' THEN
        RETURN '';
    END IF;
    RETURN pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(raw_key, 'UTF8')), 'hex');
END;
$$ LANGUAGE plpgsql STABLE SET search_path = pg_catalog;

-- Verify API key against canonical SHA-256 hex, legacy SHA-256 base64,
-- legacy non-digest raw tokens, or historical bcrypt hashes (via pgcrypto
-- crypt() when pgcrypto is installed; failing closed without it so embedded
-- extensionless databases work too). Blocks empty inputs and pass-the-hash.
CREATE OR REPLACE FUNCTION core.verify_api_key(raw_key TEXT, stored_hash TEXT)
RETURNS BOOLEAN AS $$
DECLARE
    v_raw_bytes       BYTEA;
    v_digest          BYTEA;
    v_pgcrypto_schema TEXT;
    v_bcrypt_hash     TEXT;
    v_crypted         TEXT;
BEGIN
    IF raw_key IS NULL OR raw_key = '' OR stored_hash IS NULL OR stored_hash = '' THEN
        RETURN FALSE;
    END IF;

    v_raw_bytes := pg_catalog.convert_to(raw_key, 'UTF8');

    -- Historical bcrypt hashes ($2a$, $2b$, $2x$, $2y$, $2$): never fall through
    -- to raw equality (blocks pass-the-hash). When pgcrypto is installed, verify
    -- valid 60-char $2a$/$2b$/$2x$/$2y$ hashes (keys <= 72 UTF-8 bytes) via its
    -- extension-owned crypt(text, text); fail closed when absent or malformed.
    IF pg_catalog.left(stored_hash, 4) IN ('$2a$', '$2b$', '$2x$', '$2y$')
        OR pg_catalog.left(stored_hash, 3) = '$2$' THEN
        IF pg_catalog.left(stored_hash, 3) = '$2$'
            OR pg_catalog.length(stored_hash) <> 60
            OR pg_catalog.octet_length(v_raw_bytes) > 72 THEN
            RETURN FALSE;
        END IF;

        SELECT n.nspname
          INTO v_pgcrypto_schema
          FROM pg_catalog.pg_extension e
          JOIN pg_catalog.pg_depend d
            ON d.refclassid = 'pg_catalog.pg_extension'::pg_catalog.regclass
           AND d.refobjid = e.oid
           AND d.classid = 'pg_catalog.pg_proc'::pg_catalog.regclass
           AND d.deptype = 'e'
          JOIN pg_catalog.pg_proc p ON p.oid = d.objid
          JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
         WHERE e.extname = 'pgcrypto'
           AND p.proname = 'crypt'
           AND pg_catalog.oidvectortypes(p.proargtypes) = 'text, text'
         LIMIT 1;

        IF v_pgcrypto_schema IS NULL THEN
            RETURN FALSE;
        END IF;

        -- pgcrypto's OpenBSD crypt_blowfish recognizes $2a$ and $2x$ (not $2b$/$2y$);
        -- $2b$ and $2y$ are algorithmically identical to $2a$ in pgcrypto's implementation.
        v_bcrypt_hash := CASE
            WHEN pg_catalog.left(stored_hash, 4) IN ('$2b$', '$2y$')
                THEN '$2a$' || pg_catalog.substr(stored_hash, 5)
            ELSE stored_hash
        END;

        BEGIN
            EXECUTE pg_catalog.format('SELECT %I.crypt($1, $2)', v_pgcrypto_schema)
               INTO v_crypted
              USING raw_key, v_bcrypt_hash;
        EXCEPTION WHEN OTHERS THEN
            RETURN FALSE;
        END;

        IF v_crypted IS NULL THEN
            RETURN FALSE;
        END IF;

        RETURN pg_catalog.sha256(pg_catalog.convert_to(v_crypted, 'UTF8'))
             = pg_catalog.sha256(pg_catalog.convert_to(v_bcrypt_hash, 'UTF8'));
    END IF;

    v_digest := pg_catalog.sha256(v_raw_bytes);
    IF pg_catalog.encode(v_digest, 'hex') = stored_hash
        OR pg_catalog.encode(v_digest, 'base64') = stored_hash THEN
        RETURN TRUE;
    END IF;

    -- Legacy rows holding a raw token verify by digest equality (avoiding
    -- length/prefix timing leaks), except when the stored value has a digest's
    -- shape (preventing pass-the-hash).
    IF (pg_catalog.length(stored_hash) = 64 AND stored_hash ~ '^[0-9a-fA-F]{64}$')
        OR (pg_catalog.length(stored_hash) = 44 AND stored_hash ~ '^[A-Za-z0-9+/]{43}=$') THEN
        RETURN FALSE;
    END IF;

    RETURN v_digest = pg_catalog.sha256(pg_catalog.convert_to(stored_hash, 'UTF8'));
END;
$$ LANGUAGE plpgsql STABLE SET search_path = pg_catalog;

-- Get or create identity (for migration)
CREATE OR REPLACE FUNCTION core.upsert_identity(
    p_agent_id TEXT,
    p_api_key_hash TEXT,
    p_parent_agent_id TEXT DEFAULT NULL,
    p_metadata JSONB DEFAULT '{}'::jsonb,
    p_created_at TIMESTAMPTZ DEFAULT now()
)
RETURNS BIGINT AS $$
DECLARE
    v_identity_id BIGINT;
BEGIN
    INSERT INTO core.identities (agent_id, api_key_hash, parent_agent_id, metadata, created_at)
    VALUES (p_agent_id, p_api_key_hash, p_parent_agent_id, p_metadata, p_created_at)
    ON CONFLICT (agent_id) DO UPDATE SET
        metadata = core.identities.metadata || p_metadata,
        updated_at = now()
    RETURNING identity_id INTO v_identity_id;

    RETURN v_identity_id;
END;
$$ LANGUAGE plpgsql;

-- Session cleanup (call periodically or via pg_cron)
CREATE OR REPLACE FUNCTION core.cleanup_expired_sessions()
RETURNS INTEGER AS $$
DECLARE
    v_count INTEGER := 0;
    v_sub   INTEGER := 0;
BEGIN
    DELETE FROM core.sessions
    WHERE expires_at < now() OR (is_active = FALSE AND last_active < now() - INTERVAL '1 hour');
    GET DIAGNOSTICS v_sub = ROW_COUNT;
    v_count := v_count + v_sub;

    IF to_regclass('core.session_bindings') IS NOT NULL THEN
        EXECUTE 'DELETE FROM core.session_bindings WHERE expires_at IS NOT NULL AND expires_at < now()';
        GET DIAGNOSTICS v_sub = ROW_COUNT;
        v_count := v_count + v_sub;
    END IF;

    IF to_regclass('core.onboard_pins') IS NOT NULL THEN
        EXECUTE 'DELETE FROM core.onboard_pins WHERE expires_at < now()';
        GET DIAGNOSTICS v_sub = ROW_COUNT;
        v_count := v_count + v_sub;
    END IF;

    IF to_regclass('core.oauth_state') IS NOT NULL THEN
        EXECUTE 'DELETE FROM core.oauth_state WHERE expires_at < now()';
        GET DIAGNOSTICS v_sub = ROW_COUNT;
        v_count := v_count + v_sub;
    END IF;

    IF to_regclass('core.provider_cooldowns') IS NOT NULL THEN
        EXECUTE 'DELETE FROM core.provider_cooldowns WHERE expires_at < now()';
        GET DIAGNOSTICS v_sub = ROW_COUNT;
        v_count := v_count + v_sub;
    END IF;

    RETURN v_count;
END;
$$ LANGUAGE plpgsql;

-- Delete agent_state rows older than retention_days, keeping the most recent
-- row per identity regardless of age (so we never lose the latest snapshot).
CREATE OR REPLACE FUNCTION core.cleanup_old_agent_state(
    p_retention_days INTEGER DEFAULT 90
)
RETURNS INTEGER AS $$
DECLARE
    v_count INTEGER;
BEGIN
    WITH latest AS (
        SELECT DISTINCT ON (identity_id) state_id
        FROM core.agent_state
        ORDER BY identity_id, recorded_at DESC
    ),
    deleted AS (
        DELETE FROM core.agent_state
        WHERE recorded_at < now() - (p_retention_days || ' days')::INTERVAL
          AND state_id NOT IN (SELECT state_id FROM latest)
        RETURNING 1
    )
    SELECT COUNT(*) INTO v_count FROM deleted;

    RETURN v_count;
END;
$$ LANGUAGE plpgsql;

-- =============================================================================
-- VIEWS
-- =============================================================================

-- Active identities with latest state
CREATE OR REPLACE VIEW core.v_active_identities AS
SELECT
    i.identity_id,
    i.agent_id,
    i.status,
    i.created_at,
    i.parent_agent_id,
    i.metadata,
    s.entropy,
    s.integrity,
    s.stability_index,
    s.volatility,
    s.regime,
    s.coherence,
    s.recorded_at as state_recorded_at
FROM core.identities i
LEFT JOIN LATERAL (
    SELECT * FROM core.agent_state
    WHERE identity_id = i.identity_id
    ORDER BY recorded_at DESC
    LIMIT 1
) s ON TRUE
WHERE i.status = 'active';

-- Session activity summary
CREATE OR REPLACE VIEW core.v_session_activity AS
SELECT
    i.agent_id,
    COUNT(s.session_id) as total_sessions,
    COUNT(s.session_id) FILTER (WHERE s.is_active) as active_sessions,
    MAX(s.last_active) as last_active,
    MIN(s.created_at) as first_session
FROM core.identities i
LEFT JOIN core.sessions s ON i.identity_id = s.identity_id
GROUP BY i.identity_id, i.agent_id;

-- =============================================================================
-- MATERIALIZED VIEWS
-- =============================================================================

-- Latest agent state per identity (dashboard performance)
CREATE MATERIALIZED VIEW core.mv_latest_agent_states AS
SELECT DISTINCT ON (s.identity_id)
       s.state_id, s.identity_id, i.agent_id, s.recorded_at,
       s.entropy, s.integrity, s.stability_index, s.volatility,
       s.regime, s.coherence, s.epistemic_class, s.state_json
FROM core.agent_state s
JOIN core.identities i ON i.identity_id = s.identity_id
ORDER BY s.identity_id, s.recorded_at DESC;

CREATE UNIQUE INDEX idx_mv_latest_states_identity
    ON core.mv_latest_agent_states (identity_id);
CREATE INDEX idx_mv_latest_states_agent
    ON core.mv_latest_agent_states (agent_id);

-- =============================================================================
-- GRANTS (adjust for your roles)
-- =============================================================================

-- Example: GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA core TO governance_app;
-- Example: GRANT SELECT, INSERT ON ALL TABLES IN SCHEMA audit TO governance_app;

COMMENT ON SCHEMA core IS 'Core operational tables for governance system';
COMMENT ON SCHEMA audit IS 'Partitioned audit/event tables with retention policy';
