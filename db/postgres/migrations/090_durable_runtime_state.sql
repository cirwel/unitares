-- 090_durable_runtime_state.sql
--
-- Move OAuth token/client state and observed provider cooldowns to durable
-- PostgreSQL tables (plain SQL, zero extensions) and extend
-- core.cleanup_expired_sessions() to physically reap expired rows across
-- sessions, mirrors, and durable runtime-state tables.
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

COMMENT ON TABLE core.oauth_state IS
    'Durable OAuth 2.1 token and DCR client state keyed by SHA-256 digests (no raw tokens).';

COMMENT ON TABLE core.provider_cooldowns IS
    'Observed provider quota/auth cooldowns shared across restarts without requiring Redis.';

-- Extend migration 051's reaper so expired rows across sessions, mirrors, and
-- the two durable runtime-state tables are physically deleted.
-- Guard optional/later-migration tables with to_regclass() + dynamic EXECUTE so
-- calling core.cleanup_expired_sessions() during fresh-DB bootstrap (e.g. from
-- migration 045 before migration 051 creates session_bindings/onboard_pins)
-- never fails on missing relations. Permanent session_bindings rows
-- (expires_at IS NULL) are never reaped.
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

INSERT INTO core.schema_migrations (version, name, applied_at)
VALUES (90, 'durable_runtime_state', NOW())
ON CONFLICT (version) DO NOTHING;

COMMIT;
