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
    assert sql.index("BEGIN;") < sql.index("DROP FUNCTION IF EXISTS core.hash_api_key(TEXT);")
    assert sql.index("SET LOCAL lock_timeout") < sql.index("DROP FUNCTION IF EXISTS core.hash_api_key(TEXT);")
    assert sql.index("DROP FUNCTION IF EXISTS core.verify_api_key(TEXT, TEXT);") < sql.index(
        "CREATE OR REPLACE FUNCTION core.verify_api_key(raw_key TEXT, stored_hash TEXT)"
    )
    assert sql.index("INSERT INTO core.schema_migrations") < sql.index("COMMIT;")
    assert "VALUES (94, 'canonical_sha256_api_key_functions')" in sql
    assert "ON CONFLICT (version) DO NOTHING" in sql


def test_migration_094_uses_zero_postgres_extensions():
    """Plain built-in SQL only so embedded local_install databases run 094 cleanly."""
    bundled = local_install._bundled_sql(MIGRATION)
    code_only = "\n".join(line.split("--")[0] for line in bundled.splitlines())
    needs = re.findall(
        r"CREATE EXTENSION[^;]*|\bcrypt\(|\bgen_salt\(|\bdigest\(|\bvector\(",
        code_only,
        re.IGNORECASE,
    )
    assert not needs, f"094 unexpectedly references extension functions: {needs}"


def test_schema_sql_and_migration_094_api_key_functions_are_identical():
    mig_sql = MIGRATION.read_text(encoding="utf-8")
    schema_sql = SCHEMA.read_text(encoding="utf-8")

    for fn in ("core.hash_api_key", "core.verify_api_key"):
        assert _extract_function_ddl(schema_sql, fn) == _extract_function_ddl(mig_sql, fn)

    schema_code = "\n".join(line.split("--")[0] for line in schema_sql.splitlines())
    assert "crypt(" not in schema_code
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
async def test_live_pg_migration_094_converges_from_legacy_input_key_signature():
    """Simulate a live database with legacy `input_key` parameter + bcrypt hash_api_key
    and verify migration 094 converges cleanly without parameter-rename errors."""
    mig_sql = MIGRATION.read_text(encoding="utf-8")
    async with _live_test_db_conn() as conn:
        try:
            # Install the exact pre-094 live DB shape (different param name `input_key`).
            await conn.execute(
                """
                DROP FUNCTION IF EXISTS core.verify_api_key(TEXT, TEXT);
                CREATE FUNCTION core.verify_api_key(input_key TEXT, stored_hash TEXT)
                RETURNS BOOLEAN AS $$
                BEGIN
                    RETURN input_key = stored_hash;
                END;
                $$ LANGUAGE plpgsql IMMUTABLE;
                """
            )
            # Re-applying migration 094 twice must succeed idempotently.
            await conn.execute(mig_sql)
            await conn.execute(mig_sql)

            args = await conn.fetch(
                """
                SELECT p.proname, pg_get_function_arguments(p.oid) AS args
                  FROM pg_proc p
                  JOIN pg_namespace n ON n.oid = p.pronamespace
                 WHERE n.nspname = 'core'
                   AND p.proname IN ('hash_api_key', 'verify_api_key')
                 ORDER BY p.proname
                """
            )
            assert [(r["proname"], r["args"]) for r in args] == [
                ("hash_api_key", "raw_key text"),
                ("verify_api_key", "raw_key text, stored_hash text"),
            ]
            name = await conn.fetchval(
                "SELECT name FROM core.schema_migrations WHERE version = 94"
            )
            assert name == "canonical_sha256_api_key_functions"
        finally:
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
    """SQL core.verify_api_key and Python _matches_stored_hash agree across every format."""
    key = "k" * 43
    utf8_key = "clé" + "k" * 40
    key_digest = hashlib.sha256(key.encode("utf-8")).digest()
    key_hex = key_digest.hex()
    key_hex_upper = key_hex.upper()
    key_b64 = base64.b64encode(key_digest).decode("ascii")
    utf8_digest = hashlib.sha256(utf8_key.encode("utf-8")).digest()
    utf8_hex = utf8_digest.hex()
    utf8_b64 = base64.b64encode(utf8_digest).decode("ascii")
    legacy_43 = "legacy_url_safe_raw_token_0123456789ABCDEFG"
    legacy_44_non_b64 = "legacy-url_safe-44-char-token-with-hyphen-ab"
    legacy_64_hex_raw = "a" * 64
    bcrypt_fake_2a = "$2a$08$" + "a" * 53
    bcrypt_fake_2b = "$2b$04$" + "b" * 53
    bcrypt_fake_2y = "$2y$10$" + "c" * 53

    cases = [
        # Canonical SHA-256 lowercase hex
        (key, key_hex, True),
        ("wrong-key", key_hex, False),
        (key_hex, key_hex, False),  # pass-the-hash blocked
        # Uppercase 64-hex (neither matches lowercase digest nor raw equality)
        (key, key_hex_upper, False),
        (key_hex_upper, key_hex_upper, False),
        # Legacy SHA-256 standard base64
        (key, key_b64, True),
        ("wrong-key", key_b64, False),
        (key_b64, key_b64, False),  # pass-the-hash blocked
        # Non-ASCII UTF-8 keys
        (utf8_key, utf8_hex, True),
        (utf8_key, utf8_b64, True),
        ("clé-wrong", utf8_hex, False),
        # Legacy non-digest raw tokens (e.g., 43-char secrets.token_urlsafe(32))
        (legacy_43, legacy_43, True),
        ("wrong-key", legacy_43, False),
        (legacy_44_non_b64, legacy_44_non_b64, True),
        # Digest-shaped 64-hex raw value is blocked against pass-the-hash
        (legacy_64_hex_raw, legacy_64_hex_raw, False),
        # Empty credentials always rejected
        ("", "", False),
        (key, "", False),
        ("", key_hex, False),
        # Bcrypt pass-the-hash always rejected
        (bcrypt_fake_2a, bcrypt_fake_2a, False),
        (bcrypt_fake_2b, bcrypt_fake_2b, False),
        (bcrypt_fake_2y, bcrypt_fake_2y, False),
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

        # Historical bcrypt row with valid key: SQL fails closed (zero pgcrypto dep);
        # Python #3882 fallback still verifies when bcrypt package is installed.
        bcrypt = pytest.importorskip("bcrypt")
        real_bcrypt = bcrypt.hashpw(key.encode("utf-8"), bcrypt.gensalt(rounds=4)).decode("ascii")
        assert await conn.fetchval("SELECT core.verify_api_key($1, $2)", key, real_bcrypt) is False
        assert await conn.fetchval("SELECT core.verify_api_key($1, $2)", real_bcrypt, real_bcrypt) is False
        assert agent_identity_auth._matches_stored_hash(key, real_bcrypt) is True
        assert agent_identity_auth._matches_stored_hash(real_bcrypt, real_bcrypt) is False


@pytest.mark.asyncio
async def test_live_pg_schema_sql_functions_run_with_empty_search_path():
    """Fresh schema.sql DDL executes cleanly even with search_path = '' (no pgcrypto lookup)."""
    schema_sql = SCHEMA.read_text(encoding="utf-8")
    hash_ddl = _extract_function_ddl(schema_sql, "core.hash_api_key").replace(
        "core.hash_api_key", "pg_temp.test_hash_api_key"
    )
    verify_ddl = _extract_function_ddl(schema_sql, "core.verify_api_key").replace(
        "core.verify_api_key", "pg_temp.test_verify_api_key"
    )
    key = "fresh-schema-key-0123456789"
    async with _live_test_db_conn() as conn:
        tr = conn.transaction()
        await tr.start()
        try:
            await conn.execute("SET LOCAL search_path = ''")
            await conn.execute(hash_ddl)
            await conn.execute(verify_ddl)
            digest = await conn.fetchval("SELECT pg_temp.test_hash_api_key($1)", key)
            assert digest == hashlib.sha256(key.encode("utf-8")).hexdigest()
            assert await conn.fetchval("SELECT pg_temp.test_verify_api_key($1, $2)", key, digest) is True
            assert await conn.fetchval("SELECT pg_temp.test_verify_api_key($1, $2)", digest, digest) is False
        finally:
            await tr.rollback()
