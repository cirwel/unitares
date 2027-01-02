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
-- Canonical hashing and verification now use PostgreSQL's built-in
-- pg_catalog.sha256() (zero extension requirement, so extensionless
-- local_install databases work too). Historical bcrypt rows are still verified
-- when the pgcrypto extension is installed and fail closed otherwise (matching
-- src/agent_identity_auth.py's optional bcrypt fallback).
--
-- Parameter-rename guard: existing live databases carry parameter name
-- `input_key` on core.verify_api_key while schema.sql uses `raw_key`
-- (CREATE OR REPLACE rejects input parameter renames). Drop only when an
-- existing function's argument names differ, preserving OIDs/ACLs/owners on
-- already-converged databases, fresh installs, and idempotent re-runs.

BEGIN;
SET LOCAL lock_timeout = '5s';

DO $$
BEGIN
    IF EXISTS (
        SELECT 1
          FROM pg_catalog.pg_proc p
         WHERE p.oid = pg_catalog.to_regprocedure('core.hash_api_key(text)')
           AND p.proargnames IS DISTINCT FROM ARRAY['raw_key']
    ) THEN
        DROP FUNCTION core.hash_api_key(TEXT);
    END IF;

    IF EXISTS (
        SELECT 1
          FROM pg_catalog.pg_proc p
         WHERE p.oid = pg_catalog.to_regprocedure('core.verify_api_key(text, text)')
           AND p.proargnames IS DISTINCT FROM ARRAY['raw_key', 'stored_hash']
    ) THEN
        DROP FUNCTION core.verify_api_key(TEXT, TEXT);
    END IF;
END
$$;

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

COMMENT ON FUNCTION core.hash_api_key(TEXT) IS
    'Canonical lowercase SHA-256 hex digest for API keys ('''' when keyless, NULL for NULL); matches src/agent_storage.py (migration 094).';

COMMENT ON FUNCTION core.verify_api_key(TEXT, TEXT) IS
    'Verify an API key against canonical SHA-256 hex, legacy SHA-256 base64, legacy non-digest raw tokens, or historical bcrypt hashes (via pgcrypto when installed); blocks empty inputs and pass-the-hash (migration 094).';

INSERT INTO core.schema_migrations (version, name)
VALUES (94, 'canonical_sha256_api_key_functions')
ON CONFLICT (version) DO NOTHING;

COMMIT;
