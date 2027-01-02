-- 094_canonical_sha256_api_key_functions.sql
--
-- Align core.hash_api_key and core.verify_api_key across fresh schema.sql
-- bootstraps, existing databases, and Python's canonical SHA-256 hex writer
-- (src/agent_storage.py) and verifier (src/agent_identity_auth.py).
--
-- Previously:
--   * db/postgres/schema.sql defined bcrypt helpers via pgcrypto crypt()/gen_salt().
--   * Live databases defined core.verify_api_key(input_key, stored_hash) with
--     SHA-256 hex/base64 or raw equality (permitting pass-the-hash and matching
--     empty strings) while keeping bcrypt core.hash_api_key.
--   * Python (src/agent_storage.py) has always written lowercase SHA-256 hex
--     for non-empty 256-bit API keys and '' when keyless.
--
-- Both functions now use PostgreSQL's built-in pg_catalog.sha256() (zero
-- extension dependency, so embedded local_install databases work too).
-- DROP FUNCTION IF EXISTS precedes recreation inside the transaction because
-- existing live databases carry the parameter name `input_key` on
-- core.verify_api_key while schema.sql uses `raw_key` (CREATE OR REPLACE
-- rejects input parameter renames). Neither function has dependent objects.

BEGIN;
SET LOCAL lock_timeout = '5s';

DROP FUNCTION IF EXISTS core.hash_api_key(TEXT);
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
$$ LANGUAGE plpgsql IMMUTABLE SET search_path = pg_catalog;

DROP FUNCTION IF EXISTS core.verify_api_key(TEXT, TEXT);
CREATE OR REPLACE FUNCTION core.verify_api_key(raw_key TEXT, stored_hash TEXT)
RETURNS BOOLEAN AS $$
DECLARE
    v_digest BYTEA;
BEGIN
    IF raw_key IS NULL OR raw_key = '' OR stored_hash IS NULL OR stored_hash = '' THEN
        RETURN FALSE;
    END IF;

    -- Historical bcrypt rows fail closed here (no pgcrypto dependency and no pass-the-hash).
    IF pg_catalog.left(stored_hash, 4) IN ('$2a$', '$2b$', '$2y$') THEN
        RETURN FALSE;
    END IF;

    v_digest := pg_catalog.sha256(pg_catalog.convert_to(raw_key, 'UTF8'));
    IF pg_catalog.encode(v_digest, 'hex') = stored_hash
        OR pg_catalog.encode(v_digest, 'base64') = stored_hash THEN
        RETURN TRUE;
    END IF;

    -- Legacy rows holding a raw token verify by exact match, except when the
    -- stored value has a digest's shape (preventing pass-the-hash).
    IF (pg_catalog.length(stored_hash) = 64 AND stored_hash ~ '^[0-9a-fA-F]{64}$')
        OR (pg_catalog.length(stored_hash) = 44 AND stored_hash ~ '^[A-Za-z0-9+/]{43}=$') THEN
        RETURN FALSE;
    END IF;

    RETURN raw_key = stored_hash;
END;
$$ LANGUAGE plpgsql IMMUTABLE SET search_path = pg_catalog;

COMMENT ON FUNCTION core.hash_api_key(TEXT) IS
    'Canonical lowercase SHA-256 hex digest for API keys ('''' when keyless, NULL for NULL); matches src/agent_storage.py (migration 094).';

COMMENT ON FUNCTION core.verify_api_key(TEXT, TEXT) IS
    'Verify an API key against canonical SHA-256 hex, legacy SHA-256 base64, or legacy non-digest raw tokens; blocks empty inputs, pass-the-hash, and historical bcrypt hashes (migration 094).';

INSERT INTO core.schema_migrations (version, name)
VALUES (94, 'canonical_sha256_api_key_functions')
ON CONFLICT (version) DO NOTHING;

COMMIT;
