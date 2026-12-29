-- 091_identity_anchors.sql
--
-- Persist identity anchors (fingerprint -> last resumed identity) in
-- PostgreSQL so pre-mint recovery survives restarts without Redis, and
-- extend core.cleanup_expired_sessions() to physically reap expired rows.
BEGIN;

CREATE TABLE IF NOT EXISTS core.identity_anchors (
    fingerprint       TEXT PRIMARY KEY,
    agent_uuid        TEXT NOT NULL,
    session_key       TEXT NOT NULL,
    client_session_id TEXT,
    expires_at        TIMESTAMPTZ NOT NULL,
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Idempotent shape convergence for databases carrying an earlier draft table.
ALTER TABLE core.identity_anchors
    ADD COLUMN IF NOT EXISTS session_key TEXT NOT NULL DEFAULT '';
ALTER TABLE core.identity_anchors
    ALTER COLUMN session_key DROP DEFAULT;
ALTER TABLE core.identity_anchors
    ALTER COLUMN client_session_id DROP NOT NULL;

CREATE INDEX IF NOT EXISTS idx_identity_anchors_expires
    ON core.identity_anchors (expires_at);

COMMENT ON TABLE core.identity_anchors IS
    'Durable fingerprint -> last resumed identity anchors for pre-mint recovery without requiring Redis.';

-- Durable deployment-wide runtime state markers (e.g. session_primary_mode =
-- 'postgres_reconciled'). Intentionally left unseeded by migration 091 so
-- pre-cutover databases upgraded via 091 remain visibly unreconciled when
-- Redis is configured until migrate_redis_to_postgres.py (or fresh schema.sql
-- bootstrap) records it.
CREATE TABLE IF NOT EXISTS core.runtime_state (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

COMMENT ON TABLE core.runtime_state IS
    'Durable deployment-wide runtime state markers (e.g. session_primary_mode reconciliation state).';

-- Preserve labels for lazy (persist=False) session bindings across restarts
-- without requiring Redis. Guarded for fresh/minimal databases.
DO $$
BEGIN
    IF to_regclass('core.session_bindings') IS NOT NULL THEN
        EXECUTE 'ALTER TABLE core.session_bindings ADD COLUMN IF NOT EXISTS agent_label TEXT NULL';
    END IF;
END
$$;

-- Extend migration 090's reaper so expired rows across sessions, mirrors,
-- durable runtime-state tables, and identity_anchors are physically deleted.
-- Guard optional/later-migration tables with to_regclass() + dynamic EXECUTE so
-- calling core.cleanup_expired_sessions() during fresh-DB bootstrap never fails
-- on missing relations. Permanent session_bindings rows (expires_at IS NULL)
-- are never reaped.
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

    IF to_regclass('core.identity_anchors') IS NOT NULL THEN
        EXECUTE 'DELETE FROM core.identity_anchors WHERE expires_at < now()';
        GET DIAGNOSTICS v_sub = ROW_COUNT;
        v_count := v_count + v_sub;
    END IF;

    RETURN v_count;
END;
$$ LANGUAGE plpgsql;

INSERT INTO core.schema_migrations (version, name, applied_at)
VALUES (91, 'identity_anchors', NOW())
ON CONFLICT (version) DO NOTHING;

COMMIT;
