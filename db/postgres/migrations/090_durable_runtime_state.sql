-- 090_durable_runtime_state.sql
--
-- Move OAuth token/client state, observed provider cooldowns, and fallback
-- identity anchors to durable PostgreSQL tables (plain SQL, zero extensions)
-- and extend core.cleanup_expired_sessions() to physically reap expired rows
-- across all durable runtime-state tables.
BEGIN;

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

CREATE TABLE IF NOT EXISTS core.identity_anchors (
    fingerprint       TEXT PRIMARY KEY,
    agent_uuid        TEXT NOT NULL CHECK (agent_uuid ~ '^[0-9a-fA-F-]{36}$'),
    client_session_id TEXT NOT NULL,
    expires_at        TIMESTAMPTZ NOT NULL,
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_identity_anchors_expires
    ON core.identity_anchors (expires_at);

COMMENT ON TABLE core.oauth_state IS
    'Durable OAuth 2.1 token and DCR client state keyed by SHA-256 digests (no raw tokens).';

COMMENT ON TABLE core.provider_cooldowns IS
    'Observed provider quota/auth cooldowns shared across restarts without requiring Redis.';

COMMENT ON TABLE core.identity_anchors IS
    'Durable fingerprint -> (agent_uuid, client_session_id) fallback identity anchors.';

-- Extend migration 051's reaper so expired rows across sessions, mirrors, and
-- the three new durable runtime-state tables are physically deleted.
-- Permanent session_bindings rows (expires_at IS NULL) are never reaped.
CREATE OR REPLACE FUNCTION core.cleanup_expired_sessions()
RETURNS INTEGER AS $$
DECLARE
    v_count INTEGER;
BEGIN
    WITH deleted_sessions AS (
        DELETE FROM core.sessions
        WHERE expires_at < now() OR (is_active = FALSE AND last_active < now() - INTERVAL '1 hour')
        RETURNING 1
    ),
    deleted_bindings AS (
        DELETE FROM core.session_bindings
        WHERE expires_at IS NOT NULL AND expires_at < now()
        RETURNING 1
    ),
    deleted_pins AS (
        DELETE FROM core.onboard_pins
        WHERE expires_at < now()
        RETURNING 1
    ),
    deleted_oauth AS (
        DELETE FROM core.oauth_state
        WHERE expires_at < now()
        RETURNING 1
    ),
    deleted_cooldowns AS (
        DELETE FROM core.provider_cooldowns
        WHERE expires_at < now()
        RETURNING 1
    ),
    deleted_anchors AS (
        DELETE FROM core.identity_anchors
        WHERE expires_at < now()
        RETURNING 1
    )
    SELECT (SELECT COUNT(*) FROM deleted_sessions)
         + (SELECT COUNT(*) FROM deleted_bindings)
         + (SELECT COUNT(*) FROM deleted_pins)
         + (SELECT COUNT(*) FROM deleted_oauth)
         + (SELECT COUNT(*) FROM deleted_cooldowns)
         + (SELECT COUNT(*) FROM deleted_anchors)
      INTO v_count;
    RETURN v_count;
END;
$$ LANGUAGE plpgsql;

INSERT INTO core.schema_migrations (version, name, applied_at)
VALUES (90, 'durable_runtime_state', NOW())
ON CONFLICT (version) DO NOTHING;

COMMIT;
