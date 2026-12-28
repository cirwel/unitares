"""Unit tests for scripts/dev/apply_migrations.py.

The script's I/O (psql subprocess calls) touches the live machine, which is
brittle in CI. These tests exercise the pure planning logic — ``compute_plan``,
which decides what is pending vs. drifted — using fake registry dicts.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_DIR = REPO_ROOT / "scripts" / "dev"
SCRIPT = SCRIPT_DIR / "apply_migrations.py"


@pytest.fixture(scope="module")
def mod():
    # The script does `from unitares_doctor import ...` at top level; make that
    # resolvable the same way running it as a script (sys.path[0]) would.
    sys.path.insert(0, str(SCRIPT_DIR))
    spec = importlib.util.spec_from_file_location("apply_migrations", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["apply_migrations"] = module
    spec.loader.exec_module(module)
    return module


def test_clean_registry_has_no_pending_or_drift(mod):
    expected = {1: "a", 2: "b"}
    actual = {1: "a", 2: "b"}
    pending, mismatches, unexpected = mod.compute_plan(expected, actual)
    assert pending == []
    assert mismatches == []
    assert unexpected == []


def test_pending_is_source_versions_absent_from_db(mod):
    expected = {1: "a", 2: "b", 3: "c"}
    actual = {1: "a", 2: "b"}
    pending, mismatches, unexpected = mod.compute_plan(expected, actual)
    assert pending == [3]
    assert mismatches == []
    assert unexpected == []


def test_pending_is_sorted(mod):
    expected = {1: "a", 5: "e", 3: "c", 2: "b"}
    actual = {1: "a"}
    pending, _, _ = mod.compute_plan(expected, actual)
    assert pending == [2, 3, 5]


def test_name_mismatch_is_flagged_not_pending(mod):
    expected = {1: "a", 2: "renamed"}
    actual = {1: "a", 2: "old_name"}
    pending, mismatches, unexpected = mod.compute_plan(expected, actual)
    assert pending == []
    assert mismatches == [2]
    assert unexpected == []


def test_db_version_with_no_source_file_is_unexpected(mod):
    expected = {1: "a"}
    actual = {1: "a", 99: "mystery"}
    pending, mismatches, unexpected = mod.compute_plan(expected, actual)
    assert unexpected == [99]
    assert pending == []
    assert mismatches == []


def test_known_exception_is_not_reported_unexpected(mod):
    expected = {1: "a"}
    actual = {1: "a", 18: "progress flat telemetry tables"}
    exceptions = {18: "progress flat telemetry tables"}
    pending, mismatches, unexpected = mod.compute_plan(expected, actual, exceptions)
    assert unexpected == []
    assert pending == []
    assert mismatches == []


def test_empty_db_makes_all_source_pending(mod):
    expected = {1: "a", 2: "b"}
    actual: dict[int, str] = {}
    pending, mismatches, unexpected = mod.compute_plan(expected, actual)
    assert pending == [1, 2]
    assert mismatches == []
    assert unexpected == []


# ── --check preflight gate ───────────────────────────────────────────────────
# --check must exit non-zero on ANYTHING the DB-is-not-ready-for-this-code: a
# pending migration (which the default dry-run treats as exit 0), a name
# mismatch, or a DB version with no source file. It exits 0 only when fully in
# sync. We drive main() with stubbed registry I/O so no live DB is needed.


def _run_check(mod, monkeypatch, expected, actual, content_drift=()):
    monkeypatch.setattr(mod, "_source_schema_migrations", lambda _root: expected)
    monkeypatch.setattr(mod, "query_applied", lambda _url: actual)
    monkeypatch.setattr(mod, "KNOWN_SCHEMA_MIGRATION_EXCEPTIONS", {})
    # Content anchoring reads the registry a second time; stub it too or the
    # run does live I/O against the fake DSN.
    monkeypatch.setattr(mod, "checksum_refusals", lambda _url: list(content_drift))
    return mod.main(["--check", "--db-url", "postgresql://x/y"])


def test_check_passes_when_in_sync(mod, monkeypatch):
    assert _run_check(mod, monkeypatch, {1: "a", 2: "b"}, {1: "a", 2: "b"}) == 0


def test_print_db_version_is_a_read_only_numeric_probe(mod, monkeypatch, capsys):
    monkeypatch.setattr(mod, "query_applied", lambda _url: {77: "x", 78: "y"})
    monkeypatch.setattr(
        mod,
        "_source_schema_migrations",
        lambda _root: (_ for _ in ()).throw(AssertionError("source scan not needed")),
    )
    assert mod.main(["--print-db-version", "--db-url", "postgresql://x/y"]) == 0
    assert capsys.readouterr().out.strip() == "78"


def test_check_fails_on_pending(mod, monkeypatch):
    # The default dry-run returns 0 here; --check must block instead.
    assert _run_check(mod, monkeypatch, {1: "a", 2: "b"}, {1: "a"}) == 1


def test_check_fails_on_name_mismatch(mod, monkeypatch):
    assert _run_check(mod, monkeypatch, {1: "a", 2: "renamed"}, {1: "a", 2: "old"}) == 1


def test_check_fails_on_unexpected_db_version(mod, monkeypatch):
    assert _run_check(mod, monkeypatch, {1: "a"}, {1: "a", 99: "mystery"}) == 1


# ── content drift (migration 062 checksums) ──────────────────────────────────
# A registered version whose FILE has since changed. Distinct from a name
# mismatch: the name can agree while the SQL does not, which is exactly how
# migration 034 shipped 3-of-4 CHECK constraints to production for three months.


def test_check_fails_on_content_drift(mod, monkeypatch):
    """In sync by version AND name, but a file changed after it was applied."""
    assert _run_check(
        mod, monkeypatch, {1: "a"}, {1: "a"},
        content_drift=["version 1 (001_a.sql): recorded aaa… but file is bbb…"],
    ) == 1


def test_check_passes_when_content_anchored(mod, monkeypatch):
    assert _run_check(mod, monkeypatch, {1: "a"}, {1: "a"}, content_drift=[]) == 0


def _run_apply(
    mod, monkeypatch, tmp_path, pending, *, quiesced=False, inflight=0
):
    expected = {version: f"m{version}" for version in pending}
    actual = {}
    applied = []
    paths = {}
    for version in pending:
        path = tmp_path / f"{version:03d}_m{version}.sql"
        path.write_text("SELECT 1;\n")
        paths[version] = path

    monkeypatch.setattr(mod, "_source_schema_migrations", lambda _root: expected)
    monkeypatch.setattr(mod, "query_applied", lambda _url: dict(actual))
    monkeypatch.setattr(mod, "KNOWN_SCHEMA_MIGRATION_EXCEPTIONS", {})
    monkeypatch.setattr(mod, "checksum_refusals", lambda _url: [])
    monkeypatch.setattr(mod, "file_for_version", paths.get)
    monkeypatch.setattr(
        mod, "query_dialectic_inflight_count", lambda _url: inflight
    )

    def _apply(_url, path):
        version = int(path.name[:3])
        applied.append(version)
        actual[version] = expected[version]
        return True

    monkeypatch.setattr(mod, "apply_file", _apply)
    monkeypatch.setattr(mod, "record_checksum", lambda *_args: True)
    args = ["--apply", "--db-url", "postgresql://x/y"]
    if quiesced:
        args.append("--dialectic-writers-quiesced")
    return mod.main(args), applied


def test_dialectic_frontier_migrations_refuse_without_quiescence_attestation(
    mod, monkeypatch, tmp_path
):
    rc, applied = _run_apply(mod, monkeypatch, tmp_path, [77, 78])
    assert rc == 1
    assert applied == []


def test_dialectic_frontier_migrations_apply_from_quiesced_window(
    mod, monkeypatch, tmp_path
):
    rc, applied = _run_apply(
        mod, monkeypatch, tmp_path, [77, 78], quiesced=True
    )
    assert rc == 0
    assert applied == [77, 78]


def test_dialectic_frontier_migrations_refuse_legacy_inflight_saga(
    mod, monkeypatch, tmp_path
):
    rc, applied = _run_apply(
        mod, monkeypatch, tmp_path, [77, 78], quiesced=True, inflight=1
    )
    assert rc == 1
    assert applied == []


def test_unrelated_migration_does_not_require_dialectic_attestation(
    mod, monkeypatch, tmp_path
):
    rc, applied = _run_apply(mod, monkeypatch, tmp_path, [76])
    assert rc == 0
    assert applied == [76]


def test_sql_literal_escapes_quotes(mod):
    assert mod._sql_literal("ab'c") == "'ab''c'"


def test_record_checksum_tolerates_pre_062_database(mod, monkeypatch, tmp_path):
    """An older deployment has no checksum column; that must not fail the apply."""
    class _Proc:
        returncode = 1
        stdout = ""
        stderr = 'ERROR:  column "checksum" of relation "schema_migrations" does not exist'

    p = tmp_path / "010_x.sql"
    p.write_text("SELECT 1;")
    monkeypatch.setattr(mod.subprocess, "run", lambda *a, **k: _Proc())
    assert mod.record_checksum("postgresql://x/y", 10, p) is True


def test_record_checksum_reports_other_failures(mod, monkeypatch, tmp_path):
    class _Proc:
        returncode = 1
        stdout = ""
        stderr = "could not connect to server"

    p = tmp_path / "010_x.sql"
    p.write_text("SELECT 1;")
    monkeypatch.setattr(mod.subprocess, "run", lambda *a, **k: _Proc())
    assert mod.record_checksum("postgresql://x/y", 10, p) is False


class TestEveryMigrationRegistersItself:
    """A migration file that does not INSERT its own schema_migrations row is
    INERT — and silently so, which is the dangerous part.

    `unitares_doctor._source_schema_migrations` builds the expected version set
    by parsing `INSERT INTO core.schema_migrations ... VALUES (n, 'name')` out
    of each file. A migration with no such INSERT is never in the expected set,
    so it is never reported pending, never applied by `--apply`, and `--check`
    happily reports "in sync" while the schema change it carries is absent.

    2026-08-14: migration 063 shipped without the INSERT. deploy-mcp.sh's
    preflight passed ("DB at version 62 ... max 62 — OK") and restarted the
    governance MCP onto code that writes regime='TRANSITION' and coerces
    out-of-set values to 'unknown', against a CHECK constraint that allowed
    neither. The preflight exists precisely to stop a code/schema half-deploy
    and it could not see the gap, because the gap was in its own input.
    """

    def test_every_migration_file_inserts_its_own_version_row(self):
        import re
        from pathlib import Path

        migrations = Path(__file__).resolve().parents[1] / "db" / "postgres" / "migrations"
        insert_re = re.compile(
            r"INSERT\s+INTO\s+core\.schema_migrations", re.IGNORECASE
        )

        missing = [
            p.name
            for p in sorted(migrations.glob("[0-9][0-9][0-9]_*.sql"))
            if not insert_re.search(p.read_text())
        ]
        assert not missing, (
            "these migrations never register themselves, so the deploy preflight "
            "cannot see them and they will never be applied: " + ", ".join(missing)
        )

    def test_registered_version_matches_the_filename_number(self):
        """A registration row whose version disagrees with the filename is the
        same failure wearing a disguise: the file looks registered, but it
        claims a slot the deploy tooling maps to different SQL."""
        import re
        from pathlib import Path

        migrations = Path(__file__).resolve().parents[1] / "db" / "postgres" / "migrations"
        value_re = re.compile(r"VALUES\s*\(\s*(\d+)\s*,", re.IGNORECASE)

        mismatched = []
        for p in sorted(migrations.glob("[0-9][0-9][0-9]_*.sql")):
            text = p.read_text()
            if "core.schema_migrations" not in text:
                continue
            declared = {int(m) for m in value_re.findall(text)}
            from_name = int(p.name[:3])
            if declared and from_name not in declared:
                mismatched.append(f"{p.name} registers {sorted(declared)}")
        assert not mismatched, "filename/registration mismatch: " + "; ".join(mismatched)


def test_apply_file_resolves_includes_from_its_repository(mod, monkeypatch, tmp_path, capsys):
    """A caller's other checkout must not supply the SQL behind a psql include."""
    reviewed = tmp_path / "reviewed"
    caller = tmp_path / "caller"
    for root, marker in ((reviewed, "REVIEWED SQL"), (caller, "UNREVIEWED SQL")):
        (root / "db/postgres").mkdir(parents=True)
        (root / "db/postgres/knowledge_schema.sql").write_text(marker)
    migration = reviewed / "002_knowledge_schema.sql"
    migration.write_text("\\i db/postgres/knowledge_schema.sql\n")
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    psql = fake_bin / "psql"
    psql.write_text(
        f"#!{sys.executable}\n"
        "import pathlib, sys\n"
        "assert '-X' in sys.argv, 'startup SQL must be disabled'\n"
        "source = pathlib.Path(sys.argv[sys.argv.index('-f') + 1]).read_text()\n"
        "include = source.strip().split(maxsplit=1)[1]\n"
        "print(pathlib.Path(include).read_text())\n"
    )
    psql.chmod(0o755)
    monkeypatch.setenv("PATH", str(fake_bin) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setattr(mod, "REPO_ROOT", reviewed)
    monkeypatch.chdir(caller)
    assert mod.apply_file("postgresql://unused/test", migration)
    assert capsys.readouterr().out.strip() == "REVIEWED SQL"


def test_apply_file_sets_the_graph_search_path_in_the_migration_session(mod, monkeypatch, tmp_path):
    """Before the file and on the same connection, so no connection option overrides it."""
    seen = tmp_path / "argv"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    psql = fake_bin / "psql"
    psql.write_text(
        f"#!{sys.executable}\n"
        "import json, pathlib, sys\n"
        f"pathlib.Path({str(seen)!r}).write_text(json.dumps(sys.argv[1:]))\n"
    )
    psql.chmod(0o755)
    monkeypatch.setenv("PATH", str(fake_bin) + os.pathsep + os.environ.get("PATH", ""))
    migration = tmp_path / "001_x.sql"
    migration.write_text("SELECT 1;\n")
    assert mod.apply_file("postgresql://unused/test?options=-c%20lock_timeout%3D5s", migration)

    argv = json.loads(seen.read_text())
    assert argv.count("-c") == 1 and argv.count("-f") == 1
    assert argv[argv.index("-c") + 1] == mod.GRAPH_SEARCH_PATH_SQL
    assert argv.index("-c") < argv.index("-f")
    assert argv[argv.index("-f") + 1] == str(migration.resolve())


def _psql(database: str, *args: str) -> subprocess.CompletedProcess:
    if shutil.which("psql") is None:
        pytest.skip("psql is not installed")
    return subprocess.run(
        ["psql", database, "-X", "-v", "ON_ERROR_STOP=1", "-Atq", *args],
        capture_output=True, text=True, timeout=20,
    )


@pytest.mark.parametrize("before, after", [
    # Without the graph schema the path is left as it was, whatever it was.
    ('"$user", public', '"$user", public'),
    ("", ""),
])
def test_graph_search_path_statement_is_a_no_op_without_the_graph(mod, before, after):
    from tests.test_db_utils import TEST_DB_URL

    database = TEST_DB_URL
    probe = _psql(database, "-c", "SELECT to_regnamespace('ag_catalog') IS NULL")
    if probe.returncode != 0:
        pytest.skip("no test database")
    if probe.stdout.strip() != "t":
        pytest.skip("the test database has the graph schema")
    result = _psql(
        database, "-c", f"SET search_path = {before or "''"}", "-c", mod.GRAPH_SEARCH_PATH_SQL,
        "-c", "SHOW search_path",
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == (after or '""')


def test_migration_lifecycle_ignores_startup_database_redirect(mod, monkeypatch, tmp_path):
    """Model a psqlrc reconnect: every read/write must use the explicit DSN."""
    state = tmp_path / "databases.json"
    state.write_text(json.dumps({"requested": {}, "redirected": {"99": "other"}}))
    migration = tmp_path / "001_test.sql"
    migration.write_text("-- fixture migration\n")
    psql = tmp_path / "psql"
    psql.write_text(
        f"#!{sys.executable}\n"
        "import json, os, pathlib, sys\n"
        "state = pathlib.Path(os.environ['TEST_DATABASES'])\n"
        "dbs = json.loads(state.read_text())\n"
        "db = sys.argv[1] if '-X' in sys.argv else 'redirected'\n"
        "rows = dbs[db]\n"
        "if '-f' in sys.argv:\n"
        "    rows['1'] = 'test'\n"
        "elif sys.argv[-1].startswith('UPDATE'):\n"
        "    dbs[db + '_checksum_written'] = True\n"
        "elif 'COALESCE(checksum' in sys.argv[-1]:\n"
        "    print(''.join(v + '|\\n' for v in rows), end='')\n"
        "else:\n"
        "    print(''.join(v + '|' + name + '\\n' for v, name in rows.items()), end='')\n"
        "state.write_text(json.dumps(dbs))\n"
    )
    psql.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setenv("TEST_DATABASES", str(state))
    monkeypatch.setattr(mod, "MIGRATIONS_DIR", tmp_path)
    monkeypatch.setattr(mod, "_source_schema_migrations", lambda _root: {1: "test"})
    assert mod.main(["--apply", "--db-url", "requested"]) == 0
    assert json.loads(state.read_text()) == {
        "requested": {"1": "test"}, "redirected": {"99": "other"},
        "requested_checksum_written": True,
    }
