"""Static and live PostgreSQL tests for migration 094 (canonical SHA-256 API-key functions)."""

from __future__ import annotations

import base64
from contextlib import asynccontextmanager
import hashlib
import re
from pathlib import Path

import pytest

from src import agent_identity_auth, local_install

ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "db/postgres/migrations/094_canonical_sha256_api_key_functions.sql"
SCHEMA = ROOT / "db/postgres/schema.sql"


def _extract_function_ddl(sql: str, qualified_name: str) -> str:
    pattern = re.compile(
        rf"CREATE OR REPLACE FUNCTION {re.escape(qualified_name)}\([^)]*\).*?\$\$\s*LANGUAGE plpgsql[^;]*;",
        re.DOTALL,
    )
    match = pattern.search(sql)
    assert match is not None, f"Could not find {qualified_name} definition"
    return match.group(0)


# ---------------------------------------------------------------------------
# Static contract checks (always run without DB)
# ---------------------------------------------------------------------------


def test_migration_094_is_transactional_and_registered():
    sql = MIGRATION.read_text(encoding="utf-8")
    assert sql.index("BEGIN;") < sql.index("SET LOCAL lock_timeout")
    assert sql.index("SET LOCAL lock_timeout") < sql.index("CREATE OR REPLACE FUNCTION core.hash_api_key")
    assert "proargnames IS DISTINCT FROM ARRAY['raw_key', 'stored_hash']" in sql
    assert "proargnames IS DISTINCT FROM ARRAY['raw_key']" in sql
    assert sql.index("INSERT INTO core.schema_migrations") < sql.index("COMMIT;")
    assert "VALUES (94, 'canonical_sha256_api_key_functions')" in sql
    assert "ON CONFLICT (version) DO NOTHING" in sql


def test_migration_094_requires_zero_postgres_extensions():
    """Raw migration 094 and its bundled form require no CREATE EXTENSION or static pgcrypto calls."""
    raw_sql = MIGRATION.read_text(encoding="utf-8")
    raw_code = "\n".join(line.split("--")[0] for line in raw_sql.splitlines())
    raw_needs = re.findall(
        r"CREATE EXTENSION[^;]*|\bgen_salt\(|\bdigest\(|\bvector\(",
        raw_code,
        re.IGNORECASE,
    )
    assert not raw_needs, f"094 raw SQL unexpectedly references extensions: {raw_needs}"

    # Static DDL must not call bare crypt(); dynamic lookup is only via pg_extension at runtime.
    hash_ddl = _extract_function_ddl(raw_sql, "core.hash_api_key")
    assert "crypt(" not in hash_ddl.lower()
    assert "pgcrypto" not in hash_ddl.lower()

    bundled = local_install._bundled_sql(MIGRATION)
    bundled_code = "\n".join(line.split("--")[0] for line in bundled.splitlines())
    bundled_needs = re.findall(
        r"CREATE EXTENSION[^;]*|\bvector\(|\bhnsw\b|\bivfflat\b",
        bundled_code,
        re.IGNORECASE,
    )
    assert not bundled_needs, f"094 bundled SQL unexpectedly references extensions: {bundled_needs}"


def test_schema_sql_and_migration_094_api_key_functions_are_identical():
    mig_sql = MIGRATION.read_text(encoding="utf-8")
    schema_sql = SCHEMA.read_text(encoding="utf-8")

    for fn in ("core.hash_api_key", "core.verify_api_key"):
        ddl = _extract_function_ddl(schema_sql, fn)
        assert ddl == _extract_function_ddl(mig_sql, fn)
        assert "LANGUAGE plpgsql STABLE SET search_path = pg_catalog;" in ddl

    schema_code = "\n".join(line.split("--")[0] for line in schema_sql.splitlines())
    assert "gen_salt(" not in schema_code
    assert "bcrypt hash, never raw" not in schema_sql


# ---------------------------------------------------------------------------
# Live PostgreSQL integration tests (against governance_test)
# ---------------------------------------------------------------------------


@asynccontextmanager
async def _live_test_db_conn():
    try:
        import asyncpg
    except ImportError:
        pytest.skip("asyncpg not installed")

    from tests.test_db_utils import (
        TEST_DB_URL,
        can_connect_to_test_db,
        ensure_test_database_schema,
        test_db_lock,
    )

    if not can_connect_to_test_db():
        pytest.skip("governance_test database not available")

    with test_db_lock():
        await ensure_test_database_schema()
        conn = await asyncpg.connect(TEST_DB_URL)
        try:
            yield conn
        finally:
            await conn.close()


@pytest.mark.asyncio
async def test_live_pg_migration_094_converges_from_legacy_live_db_state():
    """Simulate a live database with legacy `input_key` verify_api_key + bcrypt hash_api_key,
    verify migration 094 converges cleanly, and verify idempotent re-run preserves OIDs."""
    mig_sql = MIGRATION.read_text(encoding="utf-8")
    async with _live_test_db_conn() as conn:
        try:
            # Install exact pre-094 live DB shape: bcrypt hash_api_key + input_key verify_api_key.
            await conn.execute(
                """
                CREATE OR REPLACE FUNCTION core.hash_api_key(raw_key TEXT)
                RETURNS TEXT AS $$
                BEGIN
                    RETURN crypt(raw_key, gen_salt('bf', 4));
                END;
                $$ LANGUAGE plpgsql IMMUTABLE;

                DROP FUNCTION IF EXISTS core.verify_api_key(TEXT, TEXT);
                CREATE FUNCTION core.verify_api_key(input_key TEXT, stored_hash TEXT)
                RETURNS BOOLEAN AS $$
                BEGIN
                    RETURN input_key = stored_hash;
                END;
                $$ LANGUAGE plpgsql IMMUTABLE;
                """
            )
            legacy_hash_oid = await conn.fetchval(
                "SELECT 'core.hash_api_key(text)'::regprocedure::oid"
            )

            # First apply: converges input_key -> raw_key without dropping hash_api_key's OID.
            await conn.execute(mig_sql)

            after_first = await conn.fetch(
                """
                SELECT p.proname, p.oid, pg_get_function_arguments(p.oid) AS args, p.provolatile::text AS provolatile
                  FROM pg_proc p
                  JOIN pg_namespace n ON n.oid = p.pronamespace
                 WHERE n.nspname = 'core'
                   AND p.proname IN ('hash_api_key', 'verify_api_key')
                 ORDER BY p.proname
                """
            )
            assert [(r["proname"], r["args"], r["provolatile"]) for r in after_first] == [
                ("hash_api_key", "raw_key text", "s"),
                ("verify_api_key", "raw_key text, stored_hash text", "s"),
            ]
            assert after_first[0]["oid"] == legacy_hash_oid

            # Second apply: idempotent re-run preserves BOTH function OIDs (no drop).
            await conn.execute(mig_sql)
            after_second = await conn.fetch(
                """
                SELECT p.proname, p.oid
                  FROM pg_proc p
                  JOIN pg_namespace n ON n.oid = p.pronamespace
                 WHERE n.nspname = 'core'
                   AND p.proname IN ('hash_api_key', 'verify_api_key')
                 ORDER BY p.proname
                """
            )
            assert [(r["proname"], r["oid"]) for r in after_second] == [
                (r["proname"], r["oid"]) for r in after_first
            ]

            name = await conn.fetchval(
                "SELECT name FROM core.schema_migrations WHERE version = 94"
            )
            assert name == "canonical_sha256_api_key_functions"
        finally:
            if conn.is_in_transaction():
                await conn.execute("ROLLBACK")
            await conn.execute(mig_sql)


@pytest.mark.asyncio
async def test_live_pg_hash_api_key_matches_python_agent_storage():
    """core.hash_api_key matches src/agent_storage.py for ASCII, 256-bit tokens, UTF-8, empty, NULL."""
    samples = [
        "my_secret_key",
        "k" * 43,
        "token_with-URL_safe-chars_0123456789ABCDEFG",
        "clé-utf8-🚀-secret",
    ]
    async with _live_test_db_conn() as conn:
        for raw in samples:
            expected = hashlib.sha256(raw.encode("utf-8")).hexdigest()
            actual = await conn.fetchval("SELECT core.hash_api_key($1)", raw)
            assert actual == expected
        assert await conn.fetchval("SELECT core.hash_api_key('')") == ""
        assert await conn.fetchval("SELECT core.hash_api_key(NULL)") is None


@pytest.mark.asyncio
async def test_live_pg_verify_api_key_parity_with_python():
    """SQL core.verify_api_key and Python _matches_stored_hash agree across every non-bcrypt & malformed-bcrypt format."""
    key = "k" * 43
    utf8_key = "clé" + "k" * 40
    key_digest = hashlib.sha256(key.encode("utf-8")).digest()
    key_hex = key_digest.hex()
    key_hex_upper = key_hex.upper()
    key_hex_mixed = key_hex[:32].upper() + key_hex[32:]
    key_b64 = base64.b64encode(key_digest).decode("ascii")
    utf8_digest = hashlib.sha256(utf8_key.encode("utf-8")).digest()
    utf8_hex = utf8_digest.hex()
    utf8_b64 = base64.b64encode(utf8_digest).decode("ascii")
    legacy_43 = "legacy_url_safe_raw_token_0123456789ABCDEFG"
    legacy_44_eq_non_b64 = "legacy-url_safe-44-char-token-with-hyphen-a="
    legacy_44_double_pad = "A" * 42 + "=="  # 31 bytes decoded, not a 32-byte SHA-256 digest
    non_canonical_b64_32 = "A" * 42 + "B="  # 32 bytes decoded, looks like a digest -> pass-the-hash blocked
    legacy_64_hex_raw = "a" * 64
    bcrypt_fake_2a = "$2a$08$" + "a" * 53
    bcrypt_fake_2b = "$2b$04$" + "b" * 53
    bcrypt_fake_2x = "$2x$04$" + "d" * 53
    bcrypt_fake_2y = "$2y$10$" + "c" * 53
    bcrypt_fake_2 = "$2$08$" + "e" * 53
    bcrypt_short = "$2b$04$short"

    cases = [
        # Canonical SHA-256 lowercase hex
        (key, key_hex, True),
        ("wrong-key", key_hex, False),
        (key + "\n", key_hex, False),
        (" " + key, key_hex, False),
        (key_hex, key_hex, False),  # pass-the-hash blocked
        # Uppercase & mixed-case 64-hex (neither matches lowercase digest nor raw equality)
        (key, key_hex_upper, False),
        (key_hex_upper, key_hex_upper, False),
        (key, key_hex_mixed, False),
        (key_hex_mixed, key_hex_mixed, False),
        # Legacy SHA-256 standard base64
        (key, key_b64, True),
        ("wrong-key", key_b64, False),
        (key_b64, key_b64, False),  # pass-the-hash blocked
        # 44-char base64 edge shapes
        (non_canonical_b64_32, non_canonical_b64_32, False),
        (legacy_44_double_pad, legacy_44_double_pad, True),
        (legacy_44_eq_non_b64, legacy_44_eq_non_b64, True),
        ("wrong-key", legacy_44_eq_non_b64, False),
        # Non-ASCII UTF-8 keys
        (utf8_key, utf8_hex, True),
        (utf8_key, utf8_b64, True),
        ("clé-wrong", utf8_hex, False),
        # Legacy non-digest raw tokens (e.g., 43-char secrets.token_urlsafe(32))
        (legacy_43, legacy_43, True),
        ("wrong-key", legacy_43, False),
        # Digest-shaped 64-hex raw value is blocked against pass-the-hash
        (legacy_64_hex_raw, legacy_64_hex_raw, False),
        # Empty credentials always rejected
        ("", "", False),
        (key, "", False),
        ("", key_hex, False),
        # Bcrypt pass-the-hash & malformed bcrypt always rejected across all prefixes
        (bcrypt_fake_2a, bcrypt_fake_2a, False),
        (bcrypt_fake_2b, bcrypt_fake_2b, False),
        (bcrypt_fake_2x, bcrypt_fake_2x, False),
        (bcrypt_fake_2y, bcrypt_fake_2y, False),
        (bcrypt_fake_2, bcrypt_fake_2, False),
        (bcrypt_short, bcrypt_short, False),
        (key, bcrypt_fake_2, False),
        (key, bcrypt_short, False),
    ]

    async with _live_test_db_conn() as conn:
        for raw_key, stored_hash, expected in cases:
            sql_ok = await conn.fetchval(
                "SELECT core.verify_api_key($1, $2)", raw_key, stored_hash
            )
            py_ok = agent_identity_auth._matches_stored_hash(raw_key, stored_hash)
            assert sql_ok is expected, f"SQL mismatch for ({raw_key!r}, {stored_hash!r})"
            assert py_ok is expected, f"Python mismatch for ({raw_key!r}, {stored_hash!r})"

        # SQL NULL handling (fails closed, never returns NULL)
        assert await conn.fetchval("SELECT core.verify_api_key(NULL, $1)", key_hex) is False
        assert await conn.fetchval("SELECT core.verify_api_key($1, NULL)", key) is False
        assert await conn.fetchval("SELECT core.verify_api_key(NULL, NULL)") is False


@pytest.mark.asyncio
async def test_live_pg_verify_api_key_preserves_historical_bcrypt_hashes():
    """Valid keys against historical $2a$/$2b$/$2x$/$2y$ bcrypt hashes still verify in SQL
    (when pgcrypto is installed), while rejecting wrong keys, >72-byte keys, and pass-the-hash."""
    key = "k" * 43
    utf8_key = "clé" + "k" * 40
    async with _live_test_db_conn() as conn:
        pg_2a = await conn.fetchval("SELECT crypt($1, gen_salt('bf', 4))", key)
        assert pg_2a.startswith("$2a$")
        assert await conn.fetchval("SELECT core.verify_api_key($1, $2)", key, pg_2a) is True
        assert await conn.fetchval("SELECT core.verify_api_key('wrong', $1)", pg_2a) is False
        assert await conn.fetchval("SELECT core.verify_api_key($1, $1)", pg_2a) is False

        pg_2b = "$2b$" + pg_2a[4:]
        pg_2y = "$2y$" + pg_2a[4:]
        pg_2x = "$2x$" + pg_2a[4:]
        pg_utf8_2a = await conn.fetchval("SELECT crypt($1, gen_salt('bf', 4))", utf8_key)
        pg_utf8_2b = "$2b$" + pg_utf8_2a[4:]
        for prefix_hash in (pg_2a, pg_2b, pg_2x, pg_2y):
            assert await conn.fetchval("SELECT core.verify_api_key($1, $2)", key, prefix_hash) is True
            assert await conn.fetchval("SELECT core.verify_api_key($1, $1)", prefix_hash) is False
        assert await conn.fetchval("SELECT core.verify_api_key($1, $2)", utf8_key, pg_utf8_2b) is True

        # >72-byte key must fail closed in SQL (matches pyca/bcrypt >= 4.0 ValueError -> False).
        long_key_72 = "x" * 72
        long_hash = await conn.fetchval("SELECT crypt($1, gen_salt('bf', 4))", long_key_72)
        assert await conn.fetchval("SELECT core.verify_api_key($1, $2)", long_key_72, long_hash) is True
        assert await conn.fetchval("SELECT core.verify_api_key($1, $2)", long_key_72 + "Z", long_hash) is False


@pytest.mark.asyncio
async def test_live_pg_verify_api_key_matches_python_bcrypt_package():
    """When optional Python bcrypt is installed, SQL and Python agree across $2a$/$2b$/$2x$/$2y$."""
    bcrypt = pytest.importorskip("bcrypt")
    key = "k" * 43
    long_key_72 = "x" * 72
    py_2b = bcrypt.hashpw(key.encode("utf-8"), bcrypt.gensalt(rounds=4)).decode("ascii")
    long_py_2b = bcrypt.hashpw(long_key_72.encode("utf-8"), bcrypt.gensalt(rounds=4)).decode("ascii")
    async with _live_test_db_conn() as conn:
        for variant in (py_2b, "$2a$" + py_2b[4:], "$2x$" + py_2b[4:], "$2y$" + py_2b[4:]):
            assert await conn.fetchval("SELECT core.verify_api_key($1, $2)", key, variant) is True
            assert agent_identity_auth._matches_stored_hash(key, variant) is True
            assert await conn.fetchval("SELECT core.verify_api_key($1, $1)", variant) is False
            assert agent_identity_auth._matches_stored_hash(variant, variant) is False
        assert await conn.fetchval("SELECT core.verify_api_key($1, $2)", long_key_72 + "Z", long_py_2b) is False
        assert agent_identity_auth._matches_stored_hash(long_key_72 + "Z", long_py_2b) is False


@pytest.mark.asyncio
async def test_live_pg_schema_sql_functions_run_with_empty_search_path_and_fail_closed_without_pgcrypto():
    """Fresh schema.sql DDL executes cleanly with search_path = '' and fails closed on bcrypt
    when pgcrypto is unavailable (embedded local_install PostgreSQL)."""
    schema_sql = SCHEMA.read_text(encoding="utf-8")
    hash_ddl = _extract_function_ddl(schema_sql, "core.hash_api_key").replace(
        "core.hash_api_key", "pg_temp.test_hash_api_key"
    )
    verify_ddl = _extract_function_ddl(schema_sql, "core.verify_api_key").replace(
        "core.verify_api_key", "pg_temp.test_verify_api_key"
    )
    verify_no_ext_ddl = verify_ddl.replace(
        "pg_temp.test_verify_api_key", "pg_temp.test_verify_api_key_no_pgcrypto"
    ).replace("e.extname = 'pgcrypto'", "e.extname = '__absent_pgcrypto_test__'")

    key = "fresh-schema-key-0123456789"
    async with _live_test_db_conn() as conn:
        pg_2a = await conn.fetchval("SELECT crypt($1, gen_salt('bf', 4))", key)
        tr = conn.transaction()
        await tr.start()
        try:
            await conn.execute("SET LOCAL search_path = ''")
            await conn.execute(hash_ddl)
            await conn.execute(verify_ddl)
            await conn.execute(verify_no_ext_ddl)

            digest = await conn.fetchval("SELECT pg_temp.test_hash_api_key($1)", key)
            assert digest == hashlib.sha256(key.encode("utf-8")).hexdigest()
            assert await conn.fetchval("SELECT pg_temp.test_verify_api_key($1, $2)", key, digest) is True
            assert await conn.fetchval("SELECT pg_temp.test_verify_api_key($1, $2)", digest, digest) is False
            assert await conn.fetchval("SELECT pg_temp.test_verify_api_key($1, $2)", key, pg_2a) is True

            # Without pgcrypto installed, SHA-256 still passes and bcrypt fails closed cleanly.
            assert await conn.fetchval(
                "SELECT pg_temp.test_verify_api_key_no_pgcrypto($1, $2)", key, digest
            ) is True
            assert await conn.fetchval(
                "SELECT pg_temp.test_verify_api_key_no_pgcrypto($1, $2)", key, pg_2a
            ) is False
            assert await conn.fetchval(
                "SELECT pg_temp.test_verify_api_key_no_pgcrypto($1, $1)", pg_2a
            ) is False
        finally:
            await tr.rollback()
