"""Smoke tests for scripts/dev/unitares_doctor.py.

The doctor itself probes the live machine (postgres, launchctl, the HTTP
endpoint), which is brittle in CI and not what we want to test. These tests
exercise the runner harness — the part that aggregates check results, filters
by mode, sets exit codes, and renders output — using fake checks.
"""

from __future__ import annotations

import ast
import importlib.util
import inspect
import json
import os
import re
import sys
import textwrap
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "dev" / "unitares_doctor.py"


@pytest.fixture(scope="module")
def doctor():
    spec = importlib.util.spec_from_file_location("unitares_doctor", SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["unitares_doctor"] = mod  # Python 3.14 dataclass needs this
    spec.loader.exec_module(mod)
    return mod


def _fake(doctor, name: str, mode: str, status):
    return doctor.Check(
        name, mode,
        lambda: doctor.CheckResult(name, mode, status, f"{name} message"),
    )


def test_run_checks_filters_by_mode(doctor):
    checks = [
        _fake(doctor, "a", "local", doctor.Status.PASS),
        _fake(doctor, "b", "operator", doctor.Status.PASS),
    ]
    local = doctor.run_checks(checks, "local")
    assert [r.name for r in local] == ["a"]
    op = doctor.run_checks(checks, "operator")
    assert [r.name for r in op] == ["b"]
    all_r = doctor.run_checks(checks, "all")
    assert [r.name for r in all_r] == ["a", "b"]


def test_exit_code_zero_when_no_failures(doctor):
    results = [
        doctor.CheckResult("a", "local", doctor.Status.PASS, "ok"),
        doctor.CheckResult("b", "local", doctor.Status.WARN, "meh"),
        doctor.CheckResult("c", "local", doctor.Status.SKIP, "skipped"),
    ]
    assert doctor.exit_code(results) == 0


def test_exit_code_nonzero_on_failure(doctor):
    results = [
        doctor.CheckResult("a", "local", doctor.Status.PASS, "ok"),
        doctor.CheckResult("b", "local", doctor.Status.FAIL, "broken"),
    ]
    assert doctor.exit_code(results) == 1


def test_check_exception_becomes_fail(doctor):
    def boom():
        raise RuntimeError("kaboom")

    results = doctor.run_checks([doctor.Check("explodes", "local", boom)], "all")
    assert len(results) == 1
    assert results[0].status == doctor.Status.FAIL
    assert "kaboom" in results[0].detail


def test_render_text_includes_all_results(doctor):
    results = [
        doctor.CheckResult("a", "local", doctor.Status.PASS, "all good"),
        doctor.CheckResult("b", "operator", doctor.Status.FAIL, "nope",
                           detail="hint here"),
    ]
    text = doctor.render_text(results, use_color=False)
    assert "=== local ===" in text
    assert "=== operator ===" in text
    assert "all good" in text
    assert "nope" in text
    assert "hint here" in text
    assert "1 pass" in text and "1 fail" in text


def test_render_text_no_color_does_not_emit_ansi(doctor):
    results = [doctor.CheckResult("a", "local", doctor.Status.PASS, "ok")]
    text = doctor.render_text(results, use_color=False)
    assert "\033[" not in text


def test_redact_strips_password(doctor):
    redacted = doctor._redact("postgresql://postgres:secretpass@localhost:5432/governance")
    assert "secretpass" not in redacted
    assert "postgres" not in redacted.split("@")[0].split("://")[1]
    assert "@localhost:5432/governance" in redacted


def test_redis_continuity_passes_when_unconfigured(doctor, monkeypatch):
    monkeypatch.delenv("REDIS_ENABLED", raising=False)
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.delenv("REDIS_SENTINEL_HOSTS", raising=False)
    monkeypatch.setattr(doctor, "_redis_env_file_candidates", lambda repo_root=None: [])
    monkeypatch.setattr(doctor, "_probe_unconfigured_local_redis_legacy_keys", lambda: [])
    result = doctor.check_redis_continuity("")
    assert result.status == doctor.Status.PASS
    assert "optional" in result.message.lower()


def test_redis_continuity_warns_when_unconfigured_local_redis_holds_legacy_keys(doctor, monkeypatch):
    """Round-34 Claude [P3] #4: bare-metal source upgraders with an unconfigured
    populated local Redis (127.0.0.1:6379) get a WARN naming REDIS_URL and
    migrate_redis_to_postgres.py --delete-migrated; empty/unreachable or
    explicit REDIS_ENABLED=0 stays PASS without probing."""
    import types

    monkeypatch.delenv("REDIS_ENABLED", raising=False)
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.delenv("REDIS_SENTINEL_HOSTS", raising=False)
    monkeypatch.setattr(doctor, "_redis_env_file_candidates", lambda repo_root=None: [])

    probe_calls: list[tuple] = []

    class _FakeRedis:
        def __init__(self, **kwargs):
            probe_calls.append(("init", kwargs.get("host"), kwargs.get("port")))
            self.closed = False

        def scan(self, cursor=0, match=None, count=100):
            if match == "session:*":
                return (0, ["session:mcp-legacy-1"])
            return (0, [])

        def close(self):
            self.closed = True

    fake_redis_mod = types.ModuleType("redis")
    fake_redis_mod.Redis = _FakeRedis
    monkeypatch.setitem(sys.modules, "redis", fake_redis_mod)

    # 1. Populated unconfigured local Redis -> WARN with migration & opt-in commands.
    warn = doctor.check_redis_continuity("")
    assert warn.status == doctor.Status.WARN
    assert "127.0.0.1:6379" in warn.message
    assert "session:*" in warn.message
    assert "REDIS_URL=redis://localhost:6379/0" in warn.detail
    assert "scripts/migration/migrate_redis_to_postgres.py --delete-migrated" in warn.detail
    assert probe_calls == [("init", "127.0.0.1", 6379)]

    # 2. Explicit REDIS_ENABLED=0 -> PASS immediately WITHOUT probing local Redis!
    probe_calls.clear()
    monkeypatch.setenv("REDIS_ENABLED", "0")
    disabled = doctor.check_redis_continuity("")
    assert disabled.status == doctor.Status.PASS
    assert probe_calls == []

    # 3. Unreachable local Redis (connection error) -> PASS cleanly.
    monkeypatch.delenv("REDIS_ENABLED", raising=False)

    class _ClosedRedis:
        def __init__(self, **kwargs):
            pass

        def scan(self, cursor=0, match=None, count=100):
            raise ConnectionRefusedError("connection refused")

        def close(self):
            pass

    fake_redis_mod.Redis = _ClosedRedis
    closed_res = doctor.check_redis_continuity("")
    assert closed_res.status == doctor.Status.PASS
    assert "optional" in closed_res.message.lower()


def test_redis_continuity_skips_legacy_warning_when_env_file_configures_redis(
    doctor, monkeypatch, tmp_path
):
    """Round-35 Claude [P3] #2: when native.env (or project .env) configures
    Redis (or explicitly disables it), a populated local Redis must NOT emit
    a false '--delete-migrated' warning when the current shell omits REDIS_URL."""
    monkeypatch.delenv("REDIS_ENABLED", raising=False)
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.delenv("REDIS_SENTINEL_HOSTS", raising=False)

    probed = {"called": False}

    def _fail_if_probed():
        probed["called"] = True
        return ["session:*"]

    monkeypatch.setattr(doctor, "_probe_unconfigured_local_redis_legacy_keys", _fail_if_probed)

    # 1. native.env configures REDIS_URL -> PASS referencing native.env, no false migration warning.
    native_env = tmp_path / "native.env"
    native_env.write_text("REDIS_URL=redis://127.0.0.1:6379/0 # keep redis attached\n")
    monkeypatch.setattr(doctor, "_redis_env_file_candidates", lambda repo_root=None: [native_env])
    res_native = doctor.check_redis_continuity("")
    assert res_native.status == doctor.Status.PASS
    assert str(native_env) in res_native.message
    assert "--delete-migrated" not in (res_native.message + (res_native.detail or ""))
    assert probed["called"] is False

    # 2. native.env explicitly sets REDIS_ENABLED=0 -> PASS without probing.
    native_env.write_text("REDIS_ENABLED=0 # explicitly off\nREDIS_URL=redis://127.0.0.1:6379/0\n")
    res_disabled = doctor.check_redis_continuity("")
    assert res_disabled.status == doctor.Status.PASS
    assert "explicitly disabled" in res_disabled.message.lower()
    assert probed["called"] is False

    # 3. Project .env configures REDIS_SENTINEL_HOSTS -> PASS referencing .env.
    dotenv = tmp_path / ".env"
    dotenv.write_text("export REDIS_SENTINEL_HOSTS=sentinel1:26379\n")
    monkeypatch.setattr(doctor, "_redis_env_file_candidates", lambda repo_root=None: [dotenv])
    res_dotenv = doctor.check_redis_continuity("")
    assert res_dotenv.status == doctor.Status.PASS
    assert str(dotenv) in res_dotenv.message
    assert probed["called"] is False


def test_redis_continuity_passes_when_explicitly_disabled(doctor, monkeypatch):
    monkeypatch.setenv("REDIS_ENABLED", "0")
    result = doctor.check_redis_continuity("redis://localhost:6379/0")
    assert result.status == doctor.Status.PASS
    assert "optional" in result.message.lower()


def test_redis_continuity_warns_when_cli_is_missing(doctor, monkeypatch):
    monkeypatch.delenv("REDIS_ENABLED", raising=False)
    monkeypatch.setattr(doctor.shutil, "which", lambda _: None)
    result = doctor.check_redis_continuity("redis://localhost:6379/0")
    assert result.status == doctor.Status.WARN
    assert "optional Redis cache" in result.message
    assert "PostgreSQL remains authoritative" in result.detail


def test_redis_continuity_passes_without_exposing_credentials(doctor, monkeypatch):
    monkeypatch.delenv("REDIS_ENABLED", raising=False)
    captured = {}

    class Proc:
        returncode = 0
        stdout = "PONG\n"
        stderr = ""

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["env"] = kwargs["env"]
        return Proc()

    monkeypatch.setattr(doctor.shutil, "which", lambda _: "/usr/bin/redis-cli")
    monkeypatch.setattr(doctor.subprocess, "run", fake_run)
    result = doctor.check_redis_continuity(
        "redis://operator:secret-value@cache.example:6380/2"
    )

    assert result.status == doctor.Status.PASS
    assert "secret-value" not in " ".join(captured["cmd"])
    assert captured["env"]["REDISCLI_AUTH"] == "secret-value"
    assert "secret-value" not in result.message
    assert "redis://cache.example:6380/2" in result.message


def test_redis_continuity_warns_when_pg_runtime_state_unreconciled(doctor, monkeypatch):
    """Round-37 Claude [P2]: when Redis is configured & reachable and APPLY=1,
    unitares_doctor warns if PostgreSQL core.runtime_state exists without
    session_primary_mode='postgres_reconciled' (silent when reconciled or APPLY=0)."""
    from types import SimpleNamespace

    monkeypatch.delenv("REDIS_ENABLED", raising=False)
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_APPLY", raising=False)
    pg_out = {"stdout": "absent\n"}

    def _fake_run(cmd, **kwargs):
        if cmd[0] == "redis-cli":
            return SimpleNamespace(returncode=0, stdout="PONG\n", stderr="")
        if cmd[0] == "psql":
            return SimpleNamespace(returncode=0, stdout=pg_out["stdout"], stderr="")
        raise AssertionError(f"Unexpected cmd: {cmd}")

    monkeypatch.setattr(doctor.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(doctor.subprocess, "run", _fake_run)

    # 1. PG core.runtime_state has session_primary_mode absent -> WARN!
    warn = doctor.check_redis_continuity(
        "redis://localhost:6379/0", db_url="postgresql://localhost:5432/governance"
    )
    assert warn.status == doctor.Status.WARN
    assert "not yet reconciled" in warn.message
    assert "migrate_redis_to_postgres.py" in warn.detail

    # 2. PG core.runtime_state has postgres_reconciled -> PASS!
    pg_out["stdout"] = "postgres_reconciled\n"
    ok = doctor.check_redis_continuity(
        "redis://localhost:6379/0", db_url="postgresql://localhost:5432/governance"
    )
    assert ok.status == doctor.Status.PASS

    # 3. APPLY=0 rollback -> PASS without warning even when absent!
    pg_out["stdout"] = "absent\n"
    monkeypatch.setenv("UNITARES_SESSION_MIRROR_APPLY", "0")
    rb = doctor.check_redis_continuity(
        "redis://localhost:6379/0", db_url="postgresql://localhost:5432/governance"
    )
    assert rb.status == doctor.Status.PASS


def test_redis_continuity_warns_when_ping_fails(doctor, monkeypatch):
    monkeypatch.delenv("REDIS_ENABLED", raising=False)

    class Proc:
        returncode = 1
        stdout = ""
        stderr = "connection refused"

    monkeypatch.setattr(doctor.shutil, "which", lambda _: "/usr/bin/redis-cli")
    monkeypatch.setattr(doctor.subprocess, "run", lambda *args, **kwargs: Proc())
    result = doctor.check_redis_continuity("redis://localhost:6379/0")
    assert result.status == doctor.Status.WARN
    assert "PostgreSQL remains authoritative" in result.message
    assert "connection refused" in result.detail


def test_redis_continuity_sentinel_only_probes_master(doctor, monkeypatch):
    """Round-13 Codex #1: REDIS_SENTINEL_HOSTS alone enables Redis and must
    probe Sentinel (PASS on ping success, WARN on error — never reporting
    'Redis not configured'); explicit REDIS_ENABLED=0 still disables it."""
    import types

    monkeypatch.delenv("REDIS_ENABLED", raising=False)
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.setenv("REDIS_SENTINEL_HOSTS", "sentinel1:26379,sentinel2")
    monkeypatch.setenv("REDIS_SENTINEL_MASTER", "unitares-ha")

    seen: dict[str, object] = {}

    class _FakeMaster:
        def __init__(self, should_fail: bool):
            self.should_fail = should_fail
            self.closed = False

        def ping(self):
            if self.should_fail:
                raise ConnectionError("sentinel unreachable")
            return True

        def close(self):
            self.closed = True

    def _install_fake_sentinel(*, should_fail: bool):
        class _FakeSentinel:
            def __init__(self, sentinels, **kwargs):
                seen["sentinels"] = sentinels
                seen["sentinel_kwargs"] = kwargs

            def master_for(self, service_name, **kwargs):
                seen["service_name"] = service_name
                seen["master_kwargs"] = kwargs
                master = _FakeMaster(should_fail)
                seen["master"] = master
                return master

        fake_mod = types.ModuleType("redis.sentinel")
        fake_mod.Sentinel = _FakeSentinel
        fake_pkg = types.ModuleType("redis")
        fake_pkg.sentinel = fake_mod
        monkeypatch.setitem(sys.modules, "redis", fake_pkg)
        monkeypatch.setitem(sys.modules, "redis.sentinel", fake_mod)

    # 1. Reachable Sentinel master -> PASS with Sentinel summary (NOT "not configured").
    _install_fake_sentinel(should_fail=False)
    ok = doctor.check_redis_continuity("")
    assert ok.status == doctor.Status.PASS
    assert "Sentinel" in ok.message
    assert "master=unitares-ha" in ok.message
    assert "not configured" not in ok.message.lower()
    assert seen["sentinels"] == [("sentinel1", 26379), ("sentinel2", 26379)]
    assert seen["service_name"] == "unitares-ha"
    assert seen["master"].closed is True

    # 2. Unreachable Sentinel master -> WARN (never silently PASS).
    _install_fake_sentinel(should_fail=True)
    warn = doctor.check_redis_continuity("")
    assert warn.status == doctor.Status.WARN
    assert "Sentinel" in warn.message
    assert "PostgreSQL remains authoritative" in warn.message
    assert "sentinel unreachable" in warn.detail

    # 3. Explicit REDIS_ENABLED=0 overrides REDIS_SENTINEL_HOSTS (matches redis_client.py).
    monkeypatch.setenv("REDIS_ENABLED", "0")
    disabled = doctor.check_redis_continuity("")
    assert disabled.status == doctor.Status.PASS
    assert "not configured" in disabled.message.lower()


def test_redis_continuity_sentinel_invalid_hosts_and_cli_fallback(doctor, monkeypatch):
    """Malformed REDIS_SENTINEL_HOSTS warns; ImportError falls back to redis-cli."""
    monkeypatch.delenv("REDIS_ENABLED", raising=False)
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.delenv("REDIS_SENTINEL_MASTER", raising=False)

    monkeypatch.setenv("REDIS_SENTINEL_HOSTS", "sentinel1:notaport")
    bad = doctor.check_redis_continuity("")
    assert bad.status == doctor.Status.WARN
    assert "invalid REDIS_SENTINEL_HOSTS" in bad.message

    # Simulate missing python `redis` package -> falls back to redis-cli.
    monkeypatch.setenv("REDIS_SENTINEL_HOSTS", "sentinel1:26379")
    monkeypatch.setitem(sys.modules, "redis", None)
    monkeypatch.setitem(sys.modules, "redis.sentinel", None)
    monkeypatch.setattr(doctor.shutil, "which", lambda _: None)
    no_cli = doctor.check_redis_continuity("")
    assert no_cli.status == doctor.Status.WARN
    assert "cannot be probed" in no_cli.message


def test_check_pid_file_warns_on_stale_pid_when_service_active(doctor, monkeypatch, tmp_path):
    root = tmp_path / "repo"
    data_dir = root / "data"
    data_dir.mkdir(parents=True)
    (data_dir / ".mcp_server.pid").write_text("12345")
    monkeypatch.setattr(doctor.os, "kill", lambda *_: (_ for _ in ()).throw(ProcessLookupError()))

    result = doctor.check_pid_file(root, service_active=True)

    assert result.status == doctor.Status.WARN
    assert "stale file" in result.message
    assert "live service detected" in result.message


def test_check_pid_file_fails_on_stale_pid_without_live_service(doctor, monkeypatch, tmp_path):
    root = tmp_path / "repo"
    data_dir = root / "data"
    data_dir.mkdir(parents=True)
    (data_dir / ".mcp_server.pid").write_text("12345")
    monkeypatch.setattr(doctor.os, "kill", lambda *_: (_ for _ in ()).throw(ProcessLookupError()))
    monkeypatch.setattr(doctor, "_http_health_available", lambda: False)

    result = doctor.check_pid_file(root)

    assert result.status == doctor.Status.FAIL
    assert "stale file" in result.message


def _migration_root(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    migrations = root / "db" / "postgres" / "migrations"
    migrations.mkdir(parents=True)
    (migrations / "001_initial_schema.sql").write_text(
        "INSERT INTO core.schema_migrations (version, name) "
        "VALUES (1, 'initial_schema') ON CONFLICT (version) DO NOTHING;\n"
    )
    return root


def test_check_schema_migrations_allows_known_slot_18_exception(doctor, monkeypatch, tmp_path):
    root = _migration_root(tmp_path)

    class Proc:
        returncode = 0
        stdout = "1|initial_schema\n18|progress flat telemetry tables\n"
        stderr = ""

    monkeypatch.setattr(doctor.shutil, "which", lambda _: "/usr/bin/psql")
    monkeypatch.setattr(doctor.subprocess, "run", lambda *args, **kwargs: Proc())

    result = doctor.check_schema_migrations("postgresql://example", root)

    assert result.status == doctor.Status.PASS
    assert "registry matches source manifest" in result.message


def test_check_schema_migrations_passes_on_a_db_without_the_slot_18_row(doctor, monkeypatch, tmp_path):
    """The case nothing pinned before 2026-09-09: a database holding EXACTLY the
    source migrations and not the out-of-band row.

    KNOWN_SCHEMA_MIGRATION_EXCEPTIONS used to be folded into `expected`, which
    made version 18 required — but no 018_*.sql exists, so a correctly
    provisioned fresh install reported "missing 18" and the check could not pass.
    The exception suppresses an `unexpected` finding; it never adds a
    requirement.
    """
    root = _migration_root(tmp_path)

    class Proc:
        returncode = 0
        stdout = "1|initial_schema\n"  # no phantom 18 row
        stderr = ""

    monkeypatch.setattr(doctor.shutil, "which", lambda _: "/usr/bin/psql")
    monkeypatch.setattr(doctor.subprocess, "run", lambda *args, **kwargs: Proc())

    result = doctor.check_schema_migrations("postgresql://example", root)

    assert result.status == doctor.Status.PASS
    assert "missing 18" not in result.detail


def test_check_schema_migrations_detects_unexpected_out_of_band_row(doctor, monkeypatch, tmp_path):
    root = _migration_root(tmp_path)

    class Proc:
        returncode = 0
        stdout = "1|initial_schema\n24|manual hotfix\n"
        stderr = ""

    monkeypatch.setattr(doctor.shutil, "which", lambda _: "/usr/bin/psql")
    monkeypatch.setattr(doctor.subprocess, "run", lambda *args, **kwargs: Proc())

    result = doctor.check_schema_migrations("postgresql://example", root)

    assert result.status == doctor.Status.FAIL
    assert "schema registry drift detected" in result.message
    assert "unexpected 24:manual hotfix" in result.detail


def _src_root_with_insert(tmp_path: Path, sql: str) -> Path:
    """Create a tmp_path/repo with src/fake.py containing the given SQL string."""
    root = tmp_path / "repo"
    src_dir = root / "src"
    src_dir.mkdir(parents=True)
    (src_dir / "fake.py").write_text(
        'async def insert():\n'
        f'    await conn.execute("""\n{sql}\n""")\n'
    )
    return root


def test_check_column_drift_skips_when_no_inserts(doctor, monkeypatch, tmp_path):
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    monkeypatch.setattr(doctor.shutil, "which", lambda _: "/usr/bin/psql")
    result = doctor.check_column_drift("postgresql://example", root)
    assert result.status == doctor.Status.SKIP
    assert "no INSERT" in result.message


def test_check_column_drift_passes_when_all_columns_exist(doctor, monkeypatch, tmp_path):
    sql = "INSERT INTO core.identities (id, name, status) VALUES ($1, $2, $3)"
    root = _src_root_with_insert(tmp_path, sql)

    class Proc:
        returncode = 0
        stdout = "id\nname\nstatus\n"
        stderr = ""

    monkeypatch.setattr(doctor.shutil, "which", lambda _: "/usr/bin/psql")
    monkeypatch.setattr(doctor.subprocess, "run", lambda *args, **kwargs: Proc())

    result = doctor.check_column_drift("postgresql://example", root)
    assert result.status == doctor.Status.PASS
    assert "3 INSERT-referenced columns" in result.message


def test_check_column_drift_fails_when_column_missing(doctor, monkeypatch, tmp_path):
    """Reproduces the 2026-05-07 discoveries.provenance_chain class of bug:
    code references a column the running DB doesn't have."""
    sql = (
        "INSERT INTO knowledge.discoveries (\n"
        "    id, summary, provenance_chain\n"
        ") VALUES ($1, $2, $3)"
    )
    root = _src_root_with_insert(tmp_path, sql)

    class Proc:
        returncode = 0
        stdout = "id\nsummary\n"  # provenance_chain column missing from DB
        stderr = ""

    monkeypatch.setattr(doctor.shutil, "which", lambda _: "/usr/bin/psql")
    monkeypatch.setattr(doctor.subprocess, "run", lambda *args, **kwargs: Proc())

    result = doctor.check_column_drift("postgresql://example", root)
    assert result.status == doctor.Status.FAIL
    assert "missing from DB" in result.message
    assert "knowledge.discoveries.provenance_chain" in result.detail


def test_check_column_drift_skips_table_lookup_failure(doctor, monkeypatch, tmp_path):
    """If a referenced table doesn't exist (psql lookup returns empty),
    that's another check's concern — column_drift just skips."""
    sql = "INSERT INTO some.notable_table (a, b) VALUES ($1, $2)"
    root = _src_root_with_insert(tmp_path, sql)

    class Proc:
        returncode = 0
        stdout = ""  # table absent
        stderr = ""

    monkeypatch.setattr(doctor.shutil, "which", lambda _: "/usr/bin/psql")
    monkeypatch.setattr(doctor.subprocess, "run", lambda *args, **kwargs: Proc())

    result = doctor.check_column_drift("postgresql://example", root)
    # Pass with 0 refs counted (table skipped)
    assert result.status == doctor.Status.PASS
    assert "0 INSERT-referenced columns" in result.message


def test_check_column_drift_does_not_pass_when_every_lookup_fails(doctor, monkeypatch, tmp_path):
    """The inverse of the neighbour above: psql rc != 0 is "I could not look",
    not "the table is absent".

    Both returned None until 2026-09-09, so against an unreachable database every
    table was skipped, total_refs stayed 0, and the check reported a green PASS
    claiming all zero referenced columns existed. That is failing toward
    "healthy"; .github/workflows/tests.yml states twice that this repo's checks
    must fail toward "unknown" instead.
    """
    sql = "INSERT INTO core.identities (id, name, status) VALUES ($1, $2, $3)"
    root = _src_root_with_insert(tmp_path, sql)

    class Proc:
        returncode = 2  # connection refused / bad DSN / permission denied
        stdout = ""
        stderr = 'psql: error: connection to server at "127.0.0.1" failed'

    monkeypatch.setattr(doctor.shutil, "which", lambda _: "/usr/bin/psql")
    monkeypatch.setattr(doctor.subprocess, "run", lambda *args, **kwargs: Proc())

    result = doctor.check_column_drift("postgresql://example", root)

    assert result.status is not doctor.Status.PASS
    assert result.status == doctor.Status.FAIL
    assert "UNKNOWN" in result.message
    assert "core.identities" in result.detail


def test_check_column_drift_skips_when_psql_missing(doctor, monkeypatch, tmp_path):
    monkeypatch.setattr(doctor.shutil, "which", lambda _: None)
    result = doctor.check_column_drift("postgresql://example", tmp_path)
    assert result.status == doctor.Status.SKIP


def test_main_json_output(doctor, monkeypatch, capsys, tmp_path):
    # Replace build_checks so we don't probe the live system.
    fake_checks = [_fake(doctor, "always_pass", "local", doctor.Status.PASS)]
    monkeypatch.setattr(
        doctor, "build_checks", lambda root, url, redis_url: fake_checks
    )

    rc = doctor.main(["--json", "--mode", "local"])
    assert rc == 0
    out = capsys.readouterr().out
    payload = json.loads(out)
    assert payload["mode"] == "local"
    assert payload["exit_code"] == 0
    assert payload["results"][0]["name"] == "always_pass"
    assert payload["results"][0]["status"] == "pass"


def test_main_returns_failure_when_check_fails(doctor, monkeypatch, capsys):
    fake_checks = [_fake(doctor, "always_fail", "local", doctor.Status.FAIL)]
    monkeypatch.setattr(
        doctor, "build_checks", lambda root, url, redis_url: fake_checks
    )

    rc = doctor.main(["--json", "--no-color"])
    assert rc == 1


# ---------- resident_agents ----------


# A slot table in the shape UNITARES_DOCTOR_RESIDENT_LAUNCHD="a,b|b-beam,c"
# parses to. The names are placeholders: which residents a host runs is
# deployment configuration, and the doctor ships with none declared.
_SLOTS_ENV = "alpha,bravo|bravo-beam,charlie"


def test_resident_launchd_slots_parse_alternatives(doctor):
    slots = doctor.resident_launchd_slots({doctor.RESIDENT_LAUNCHD_ENV: _SLOTS_ENV})

    assert slots == (
        ("alpha", ("com.unitares.alpha",)),
        ("bravo", ("com.unitares.bravo", "com.unitares.bravo-beam")),
        ("charlie", ("com.unitares.charlie",)),
    )


def test_resident_launchd_slots_empty_by_default(doctor):
    assert doctor.resident_launchd_slots({}) == ()


def test_resident_agents_accepts_first_alternative(doctor):
    slots = doctor.resident_launchd_slots({doctor.RESIDENT_LAUNCHD_ENV: _SLOTS_ENV})
    loaded = {"com.unitares.alpha", "com.unitares.bravo", "com.unitares.charlie"}

    result = doctor.check_resident_agents(loaded, slots)

    assert result.status == doctor.Status.PASS
    assert "bravo=com.unitares.bravo" in result.message


def test_resident_agents_accepts_second_alternative(doctor):
    slots = doctor.resident_launchd_slots({doctor.RESIDENT_LAUNCHD_ENV: _SLOTS_ENV})
    loaded = {"com.unitares.alpha", "com.unitares.bravo-beam", "com.unitares.charlie"}

    result = doctor.check_resident_agents(loaded, slots)

    assert result.status == doctor.Status.PASS
    assert "bravo=com.unitares.bravo-beam" in result.message


def test_resident_agents_reports_missing_slot_with_alternatives(doctor):
    slots = doctor.resident_launchd_slots({doctor.RESIDENT_LAUNCHD_ENV: _SLOTS_ENV})
    loaded = {"com.unitares.alpha", "com.unitares.charlie"}

    result = doctor.check_resident_agents(loaded, slots)

    assert result.status == doctor.Status.WARN
    assert "bravo (com.unitares.bravo or com.unitares.bravo-beam)" in result.message


def test_resident_agents_skips_when_no_resident_declared(doctor):
    # The fresh-install default: nobody declared a resident, so an unloaded
    # one is not a finding. This used to warn about three named agents on
    # every install that was not the original operator's.
    result = doctor.check_resident_agents({"com.unitares.governance-mcp"}, ())

    assert result.status == doctor.Status.SKIP
    assert doctor.RESIDENT_LAUNCHD_ENV in result.message


@pytest.fixture
def no_launch_agents(doctor, monkeypatch, tmp_path):
    """A host with no installed LaunchAgent plists (Linux, Docker, stdio)."""
    empty = tmp_path / "LaunchAgents"
    empty.mkdir()
    monkeypatch.setattr(doctor, "LAUNCH_AGENTS_DIR", empty)
    return empty


def test_resident_agents_warns_when_every_declared_slot_is_gone(doctor, no_launch_agents):
    # Declared, yet nothing loaded or installed (all unloaded, or plists
    # deleted): the declaration is the evidence, so this warns, never SKIPs.
    slots = doctor.resident_launchd_slots({doctor.RESIDENT_LAUNCHD_ENV: _SLOTS_ENV})

    result = doctor.check_resident_agents(set(), slots)

    assert result.status == doctor.Status.WARN
    assert "alpha" in result.message and "charlie" in result.message


# ---------- launchagent_loaded / pid_file on hosts without launchd ----------


def test_launchagent_skips_on_host_without_launchd_deployment(doctor, no_launch_agents):
    # Docker Compose, Linux (no launchctl -> empty set) and stdio installs.
    result = doctor.check_launchagent(set())

    assert result.status == doctor.Status.SKIP


def test_launchagent_passes_when_loaded(doctor):
    result = doctor.check_launchagent({doctor.GOVERNANCE_LAUNCHD_LABEL})

    assert result.status == doctor.Status.PASS


def test_launchagent_skips_when_only_auxiliary_agents_are_loaded(doctor, no_launch_agents):
    # Governance in Docker or stdio next to a lease-plane / dialectic-live /
    # watchdog LaunchAgent: those say nothing about how governance runs.
    result = doctor.check_launchagent({"com.unitares.some-sidecar"})

    assert result.status == doctor.Status.SKIP


def test_launchagent_skips_when_only_auxiliary_plists_are_installed(doctor, no_launch_agents):
    (no_launch_agents / "com.unitares.lease-plane.plist").write_text("")

    result = doctor.check_launchagent(set())

    assert result.status == doctor.Status.SKIP


def test_check_pid_file_skips_missing_file_without_launchd(doctor, tmp_path):
    result = doctor.check_pid_file(tmp_path, launchd_host=False)

    assert result.status == doctor.Status.SKIP


def test_launchagent_warns_when_installed_but_unloaded(doctor, no_launch_agents):
    # A stopped server, a sole unloaded LaunchAgent, or a failing
    # `launchctl list` all give an empty loaded set. An installed plist still
    # marks the host as a launchd deployment, so the stopped server is
    # reported rather than hidden behind a SKIP.
    (no_launch_agents / f"{doctor.GOVERNANCE_LAUNCHD_LABEL}.plist").write_text("")

    assert doctor._launchd_deployment(set()) is True
    result = doctor.check_launchagent(set())

    assert result.status == doctor.Status.WARN


def test_launchd_deployment_false_with_nothing_loaded_or_installed(doctor, no_launch_agents):
    assert doctor._launchd_deployment(set()) is False


def test_launchd_deployment_tolerates_missing_agents_dir(doctor, monkeypatch, tmp_path):
    monkeypatch.setattr(doctor, "LAUNCH_AGENTS_DIR", tmp_path / "absent")

    assert doctor._launchd_deployment(set()) is False


# ---------- secrets_file ----------


def test_resolve_secrets_file_prefers_override(doctor, tmp_path):
    target = tmp_path / "elsewhere.env"
    assert doctor.resolve_secrets_file({doctor.SECRETS_ENV_VAR: str(target)}) == target


def test_resolve_secrets_file_requires_explicit_selection(doctor, monkeypatch):
    monkeypatch.delenv(doctor.SECRETS_ENV_VAR, raising=False)
    assert doctor.resolve_secrets_file({}) is None
    assert doctor.check_secrets_file().status == doctor.Status.SKIP


def test_secrets_file_absent_is_skip_not_warn(doctor, tmp_path):
    result = doctor.check_secrets_file(tmp_path / "missing.env")

    assert result.status == doctor.Status.SKIP


def test_secrets_file_wrong_mode_fails(doctor, tmp_path):
    target = tmp_path / "secrets.env"
    target.write_text("X=1\n")
    target.chmod(0o644)

    result = doctor.check_secrets_file(target)

    assert result.status == doctor.Status.FAIL


def test_secrets_file_remediation_quotes_the_path(doctor, tmp_path):
    target = tmp_path / "Application Support" / "secrets.env"
    target.parent.mkdir()
    target.write_text("X=1\n")
    target.chmod(0o644)

    result = doctor.check_secrets_file(target)

    assert result.detail == f"chmod 600 '{target}'"


# ---------- elixir_deprecated_scheme_lint (RFC §7.11.8 — Phase B prep) ----------


class _Proc:
    """Tiny stand-in for subprocess.CompletedProcess. Tests pass returncode + stdout."""

    def __init__(self, returncode: int, stdout: str = "", stderr: str = ""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def test_elixir_lint_skips_when_psql_missing(doctor, monkeypatch, tmp_path):
    monkeypatch.setattr(doctor.shutil, "which", lambda _: None)
    result = doctor.check_elixir_deprecated_scheme_lint("postgresql://example", tmp_path)
    assert result.status == doctor.Status.SKIP
    assert "psql not on PATH" in result.message


def test_elixir_lint_skips_when_deprecated_schemes_table_absent(doctor, monkeypatch, tmp_path):
    monkeypatch.setattr(doctor.shutil, "which", lambda _: "/usr/bin/psql")
    monkeypatch.setattr(doctor.subprocess, "run",
                        lambda *a, **kw: _Proc(returncode=1, stderr="relation does not exist"))
    result = doctor.check_elixir_deprecated_scheme_lint("postgresql://example", tmp_path)
    assert result.status == doctor.Status.SKIP
    assert "deprecated_schemes not queryable" in result.message


def test_elixir_lint_passes_when_no_deprecated_schemes(doctor, monkeypatch, tmp_path):
    monkeypatch.setattr(doctor.shutil, "which", lambda _: "/usr/bin/psql")
    monkeypatch.setattr(doctor.subprocess, "run",
                        lambda *a, **kw: _Proc(returncode=0, stdout=""))
    result = doctor.check_elixir_deprecated_scheme_lint("postgresql://example", tmp_path)
    assert result.status == doctor.Status.PASS
    assert "no deprecated schemes" in result.message


def test_elixir_lint_passes_when_psql_returns_trailing_newline_only(doctor, monkeypatch, tmp_path):
    """Council CONCERN 2: psql -Atq sometimes emits a trailing newline even
    on zero-row results. The `if line.strip()` guard handles it correctly;
    this test pins that behavior so a refactor doesn't break the PASS gate.
    """
    monkeypatch.setattr(doctor.shutil, "which", lambda _: "/usr/bin/psql")
    monkeypatch.setattr(doctor.subprocess, "run",
                        lambda *a, **kw: _Proc(returncode=0, stdout="\n"))
    result = doctor.check_elixir_deprecated_scheme_lint("postgresql://example", tmp_path)
    assert result.status == doctor.Status.PASS
    assert "no deprecated schemes" in result.message


def test_elixir_lint_skips_when_no_elixir_directory(doctor, monkeypatch, tmp_path):
    monkeypatch.setattr(doctor.shutil, "which", lambda _: "/usr/bin/psql")
    monkeypatch.setattr(doctor.subprocess, "run",
                        lambda *a, **kw: _Proc(returncode=0, stdout="dialectic\n"))
    result = doctor.check_elixir_deprecated_scheme_lint("postgresql://example", tmp_path)
    assert result.status == doctor.Status.SKIP
    assert "no elixir/ directory" in result.message


def test_elixir_lint_passes_when_elixir_does_not_mention_deprecated_kind(doctor, monkeypatch, tmp_path):
    monkeypatch.setattr(doctor.shutil, "which", lambda _: "/usr/bin/psql")
    monkeypatch.setattr(doctor.subprocess, "run",
                        lambda *a, **kw: _Proc(returncode=0, stdout="dialectic\n"))
    elixir_dir = tmp_path / "elixir" / "lease_plane" / "lib"
    elixir_dir.mkdir(parents=True)
    (elixir_dir / "router.ex").write_text(
        '''defmodule Router do
          def dispatch("file://" <> rest), do: rest
          def dispatch("resident:/" <> rest), do: rest
        end
        '''
    )
    result = doctor.check_elixir_deprecated_scheme_lint("postgresql://example", tmp_path)
    assert result.status == doctor.Status.PASS
    assert "dialectic" in result.message


def test_elixir_lint_warns_when_elixir_mentions_deprecated_kind(doctor, monkeypatch, tmp_path):
    monkeypatch.setattr(doctor.shutil, "which", lambda _: "/usr/bin/psql")
    monkeypatch.setattr(doctor.subprocess, "run",
                        lambda *a, **kw: _Proc(returncode=0, stdout="dialectic\n"))
    elixir_dir = tmp_path / "elixir" / "lease_plane" / "lib"
    elixir_dir.mkdir(parents=True)
    (elixir_dir / "canonicalize.ex").write_text(
        '''defmodule Canonicalize do
          defp dispatch("dialectic:" <> rest), do: rest
        end
        '''
    )
    result = doctor.check_elixir_deprecated_scheme_lint("postgresql://example", tmp_path)
    assert result.status == doctor.Status.WARN
    assert "1 Elixir source mention" in result.message
    assert "dialectic" in result.message
    assert "canonicalize.ex" in result.detail


def test_elixir_lint_excludes_deps_and_build_dirs(doctor, monkeypatch, tmp_path):
    """Vendored deps + _build artifacts mention scheme strings (e.g., bandit
    docs) but they're third-party; lint must skip them to avoid noise."""
    monkeypatch.setattr(doctor.shutil, "which", lambda _: "/usr/bin/psql")
    monkeypatch.setattr(doctor.subprocess, "run",
                        lambda *a, **kw: _Proc(returncode=0, stdout="dialectic\n"))
    deps_dir = tmp_path / "elixir" / "lease_plane" / "deps" / "bandit"
    deps_dir.mkdir(parents=True)
    (deps_dir / "vendored.ex").write_text('"dialectic:" — incidental string in vendored dep')

    result = doctor.check_elixir_deprecated_scheme_lint("postgresql://example", tmp_path)
    assert result.status == doctor.Status.PASS, (
        f"vendored deps/ mentions must not trigger WARN; got {result.status}: {result.message}"
    )


# ---------- elixir_scheme_grammar_lint (RFC §7.11.8 inverse — Phase B prep) ----------


_GRAMMAR_CHECK_DEF = (
    "CHECK ((surface_id ~ "
    "'^(file://|dialectic:/|resident:/|maintenance:/|capture:/|td:/|agent:/)'::text))"
)


def _write_canonicalize(tmp_path: Path, body: str) -> None:
    canonicalize = (
        tmp_path / "elixir" / "lease_plane" / "lib"
        / "unitares_lease_plane" / "canonicalize.ex"
    )
    canonicalize.parent.mkdir(parents=True)
    canonicalize.write_text(body)


def test_grammar_lint_skips_when_psql_missing(doctor, monkeypatch, tmp_path):
    monkeypatch.setattr(doctor.shutil, "which", lambda _: None)
    result = doctor.check_elixir_scheme_grammar_lint("postgresql://example", tmp_path)
    assert result.status == doctor.Status.SKIP
    assert "psql not on PATH" in result.message


def test_grammar_lint_skips_when_constraint_absent(doctor, monkeypatch, tmp_path):
    monkeypatch.setattr(doctor.shutil, "which", lambda _: "/usr/bin/psql")
    monkeypatch.setattr(doctor.subprocess, "run",
                        lambda *a, **kw: _Proc(returncode=0, stdout=""))
    result = doctor.check_elixir_scheme_grammar_lint("postgresql://example", tmp_path)
    assert result.status == doctor.Status.SKIP
    assert "surface_id_grammar" in result.message


def test_grammar_lint_skips_when_canonicalize_ex_missing(doctor, monkeypatch, tmp_path):
    monkeypatch.setattr(doctor.shutil, "which", lambda _: "/usr/bin/psql")
    monkeypatch.setattr(doctor.subprocess, "run",
                        lambda *a, **kw: _Proc(returncode=0, stdout=_GRAMMAR_CHECK_DEF))
    result = doctor.check_elixir_scheme_grammar_lint("postgresql://example", tmp_path)
    assert result.status == doctor.Status.SKIP
    assert "canonicalize.ex" in result.message


def test_grammar_lint_passes_when_elixir_matches_grammar(doctor, monkeypatch, tmp_path):
    monkeypatch.setattr(doctor.shutil, "which", lambda _: "/usr/bin/psql")
    monkeypatch.setattr(doctor.subprocess, "run",
                        lambda *a, **kw: _Proc(returncode=0, stdout=_GRAMMAR_CHECK_DEF))
    _write_canonicalize(tmp_path, '''defmodule Canonicalize do
      @canonical_schemes ~w(file dialectic resident maintenance capture td agent)
      defp dispatch("file://" <> rest), do: rest
      defp dispatch("dialectic:/" <> rest), do: rest
      defp dispatch("resident:/" <> rest), do: rest
      defp dispatch("maintenance:/" <> rest), do: rest
      defp dispatch("capture:/" <> rest), do: rest
      defp dispatch("td:/" <> rest), do: rest
      defp dispatch("agent:/" <> rest), do: rest
    end
    ''')
    result = doctor.check_elixir_scheme_grammar_lint("postgresql://example", tmp_path)
    assert result.status == doctor.Status.PASS, result.message
    for scheme in ("file", "dialectic", "resident", "maintenance", "capture", "td", "agent"):
        assert scheme in result.message


def test_grammar_lint_fails_when_dispatch_arm_not_in_grammar(doctor, monkeypatch, tmp_path):
    """Inverse drift: Elixir ships a dispatch arm for `foo:/` but the
    migration-026 CHECK doesn't allow it. Every acquire would 422 in prod."""
    monkeypatch.setattr(doctor.shutil, "which", lambda _: "/usr/bin/psql")
    monkeypatch.setattr(doctor.subprocess, "run",
                        lambda *a, **kw: _Proc(returncode=0, stdout=_GRAMMAR_CHECK_DEF))
    _write_canonicalize(tmp_path, '''defmodule Canonicalize do
      @canonical_schemes ~w(file dialectic resident maintenance capture td agent)
      defp dispatch("file://" <> rest), do: rest
      defp dispatch("foo:/" <> rest), do: rest
    end
    ''')
    result = doctor.check_elixir_scheme_grammar_lint("postgresql://example", tmp_path)
    assert result.status == doctor.Status.FAIL
    assert "foo" in result.message
    assert "foo" in result.detail
    assert "Grammar allows" in result.detail


def test_grammar_lint_fails_when_wordlist_has_extra_scheme(doctor, monkeypatch, tmp_path):
    """The `@canonical_schemes ~w(...)` wordlist is itself a scheme declaration
    surface — adding a scheme there without a matching grammar update is the
    same drift class as adding a dispatch arm."""
    monkeypatch.setattr(doctor.shutil, "which", lambda _: "/usr/bin/psql")
    monkeypatch.setattr(doctor.subprocess, "run",
                        lambda *a, **kw: _Proc(returncode=0, stdout=_GRAMMAR_CHECK_DEF))
    _write_canonicalize(tmp_path, '''defmodule Canonicalize do
      @canonical_schemes ~w(file dialectic resident maintenance capture td agent bar)
    end
    ''')
    result = doctor.check_elixir_scheme_grammar_lint("postgresql://example", tmp_path)
    assert result.status == doctor.Status.FAIL
    assert "bar" in result.message


def test_grammar_lint_reports_all_drifting_schemes_sorted(doctor, monkeypatch, tmp_path):
    monkeypatch.setattr(doctor.shutil, "which", lambda _: "/usr/bin/psql")
    monkeypatch.setattr(doctor.subprocess, "run",
                        lambda *a, **kw: _Proc(returncode=0, stdout=_GRAMMAR_CHECK_DEF))
    _write_canonicalize(tmp_path, '''defmodule Canonicalize do
      defp dispatch("zeta:/" <> rest), do: rest
      defp dispatch("alpha:/" <> rest), do: rest
    end
    ''')
    result = doctor.check_elixir_scheme_grammar_lint("postgresql://example", tmp_path)
    assert result.status == doctor.Status.FAIL
    # Sorted: alpha before zeta.
    assert result.message.index("alpha") < result.message.index("zeta")


def test_dockerfile_pinned_tags_passes_on_pinned_images(doctor, tmp_path):
    (tmp_path / "Dockerfile").write_text("FROM python:3.12-slim\n")
    (tmp_path / "db" / "postgres").mkdir(parents=True)
    (tmp_path / "db" / "postgres" / "Dockerfile.age-vector").write_text(
        "FROM apache/age:release_PG18_1.7.0\n"
    )
    (tmp_path / "docker-compose.yml").write_text(
        'services:\n  redis:\n    image: "redis:7-alpine"\n'
    )
    result = doctor.check_dockerfile_pinned_tags(tmp_path)
    assert result.status == doctor.Status.PASS


def test_dockerfile_pinned_tags_flags_floating_from(doctor, tmp_path):
    (tmp_path / "Dockerfile.age-vector").write_text("FROM apache/age:latest\n")
    result = doctor.check_dockerfile_pinned_tags(tmp_path)
    assert result.status == doctor.Status.FAIL
    assert "apache/age:latest" in result.detail


def test_dockerfile_pinned_tags_flags_tagless_image_and_compose(doctor, tmp_path):
    # No tag at all floats to :latest implicitly.
    (tmp_path / "Dockerfile").write_text("FROM ubuntu\n")
    (tmp_path / "docker-compose.yml").write_text(
        "services:\n  cache:\n    image: redis:latest\n"
    )
    result = doctor.check_dockerfile_pinned_tags(tmp_path)
    assert result.status == doctor.Status.FAIL
    assert "FROM ubuntu" in result.detail
    assert "redis:latest" in result.detail


def test_dockerfile_pinned_tags_ignores_build_stage_refs(doctor, tmp_path):
    # `FROM builder` references an earlier stage, not a floating external image.
    (tmp_path / "Dockerfile").write_text(
        "FROM python:3.12-slim AS builder\n"
        "RUN echo build\n"
        "FROM builder\n"
        "RUN echo final\n"
    )
    result = doctor.check_dockerfile_pinned_tags(tmp_path)
    assert result.status == doctor.Status.PASS


# --- generated-doc freshness -------------------------------------------------
#
# The contract these pin: a generator's exit code is a verdict only when the
# generator actually reached one. "The producer ran and found drift" and "the
# producer never ran" must not be reported with the same sentence — and they
# cannot be told apart by return code, since Python exits 1 on an unhandled
# exception and on a SyntaxError alike.


def _generator(tmp_path: Path, body: str) -> Path:
    """Write a fake `--check` generator into an otherwise empty repo root."""
    (tmp_path / "scripts" / "dev").mkdir(parents=True, exist_ok=True)
    script = tmp_path / "scripts" / "dev" / "gen.py"
    script.write_text(textwrap.dedent(body), encoding="utf-8")
    return script


def _freshness(doctor, tmp_path: Path, **kwargs):
    return doctor._check_generated_doc_fresh(
        "gen_fresh", tmp_path, "scripts/dev/gen.py", "docs/GEN.md", **kwargs
    )


def test_generated_doc_fresh_passes_on_exit_zero(doctor, tmp_path):
    _generator(tmp_path, """
        print("docs/GEN.md is up to date.")
    """)
    result = _freshness(doctor, tmp_path)
    assert result.status == doctor.Status.PASS
    assert result.message == "docs/GEN.md is up to date"


def test_generated_doc_fresh_fails_on_drift_verdict(doctor, tmp_path):
    _generator(tmp_path, """
        import sys
        print("docs/GEN.md is stale — run: python3 scripts/dev/gen.py", file=sys.stderr)
        sys.exit(1)
    """)
    result = _freshness(doctor, tmp_path)
    assert result.status == doctor.Status.FAIL
    assert result.message == "docs/GEN.md is stale"
    assert "run: python3 scripts/dev/gen.py" in result.detail


def test_generated_doc_fresh_reports_unknown_when_generator_raises(doctor, tmp_path):
    """An unhandled exception exits 1 — the same code as a drift verdict.

    Reporting it as staleness would claim the doc was compared. It was not.
    """
    _generator(tmp_path, """
        raise RuntimeError("boom")
    """)
    result = _freshness(doctor, tmp_path)
    assert result.status == doctor.Status.WARN
    assert "UNKNOWN" in result.message
    assert "stale" not in result.message
    assert "RuntimeError" in result.detail


def test_generated_doc_fresh_reports_unknown_on_syntax_error(doctor, tmp_path):
    """The 2026-08-29 case: the generator never began executing.

    A SyntaxError raised while *compiling* the generator prints no `Traceback`
    header, so the crash has to be recognised from the trailing exception line.
    Nothing inside the generator could have caught this, which is exactly why
    the caller has to.
    """
    _generator(tmp_path, """
        def broken(:
    """)
    result = _freshness(doctor, tmp_path)
    assert result.status == doctor.Status.WARN
    assert "UNKNOWN" in result.message
    assert "SyntaxError" in result.detail


def test_generated_doc_fresh_skips_on_documented_cannot_look(doctor, tmp_path):
    _generator(tmp_path, """
        import sys
        print("cannot import the handler package", file=sys.stderr)
        sys.exit(2)
    """)
    result = _freshness(doctor, tmp_path, cannot_look_message="handler package not importable")
    assert result.status == doctor.Status.SKIP
    assert result.message == "handler package not importable"


def test_generated_doc_fresh_exit_two_is_unknown_without_a_documented_meaning(doctor, tmp_path):
    """A generator with no exit-2 path has not declined; it has malfunctioned."""
    _generator(tmp_path, """
        import sys
        sys.exit(2)
    """)
    result = _freshness(doctor, tmp_path)
    assert result.status == doctor.Status.WARN
    assert "UNKNOWN" in result.message


def test_generated_doc_fresh_unrecognised_exit_code_is_unknown(doctor, tmp_path):
    _generator(tmp_path, """
        import sys
        sys.exit(7)
    """)
    result = _freshness(doctor, tmp_path)
    assert result.status == doctor.Status.WARN
    assert "exited 7" in result.detail


def test_generated_doc_fresh_skips_when_generator_absent(doctor, tmp_path):
    result = _freshness(doctor, tmp_path)
    assert result.status == doctor.Status.SKIP
    assert "gen.py not present" == result.message


def test_generator_crashed_ignores_exception_names_inside_a_verdict(doctor):
    """Only the trailing line decides.

    tool_edge_index.py prints a diff of the drifted document, and that document
    legitimately names exception types. Matching anywhere in the stream would
    turn a real drift verdict into a false UNKNOWN.
    """
    verdict = (
        "-  ValueError: raised when the action is unknown\n"
        "+  KeyError: raised when the action is unknown\n"
        "docs/dev/TOOL_EDGE_INDEX.md is stale — run: python3 scripts/dev/tool_edge_index.py\n"
    )
    assert doctor._generator_crashed(verdict) is False
    assert doctor._generator_crashed("Traceback (most recent call last):\n  ...\n") is True


def test_freshness_checks_stay_registered(doctor):
    names = {c.name for c in doctor.build_checks(REPO_ROOT, "postgresql://x/y")}
    assert "flags_catalog_fresh" in names
    assert "tool_edge_index_fresh" in names
    assert "tool_reference_fresh" in names


def test_check_class_anchors_fresh_runs_and_classifies(doctor):
    """Against the real anchor dicts the freshness check returns a valid result
    (PASS/WARN), is registered, and reports per-class age."""
    result = doctor.check_class_anchors_fresh(REPO_ROOT)
    assert result.name == "class_anchors_fresh"
    assert result.status in {doctor.Status.PASS, doctor.Status.WARN}
    # WARN must name the stale classes so the operator knows what to regenerate.
    if result.status == doctor.Status.WARN:
        assert "stale" in result.message
        assert "calibrate_class_conditional.py" in (result.detail or "")


def test_class_anchors_fresh_is_registered(doctor):
    names = {c.name for c in doctor.build_checks(REPO_ROOT, "postgresql://x/y")}
    assert "class_anchors_fresh" in names
    assert "redis_continuity" in names


# --- telemetry-liveness checks ---------------------------------------------


def _psql_proc(stdout: str):
    class Proc:
        returncode = 0
        stderr = ""

    Proc.stdout = stdout
    return Proc()


def _mock_psql(doctor, monkeypatch, stdout: str):
    monkeypatch.setattr(doctor.shutil, "which", lambda _: "/usr/bin/psql")
    monkeypatch.setattr(doctor.subprocess, "run",
                        lambda *a, **k: _psql_proc(stdout))


def test_failure_label_live_warns_on_flatline(doctor, monkeypatch):
    _mock_psql(doctor, monkeypatch, "500000|0\n")
    result = doctor.check_failure_label_live("postgresql://x/y")
    assert result.status == doctor.Status.WARN
    assert "hardcoded-true" in result.message


def test_failure_label_live_passes_with_failures(doctor, monkeypatch):
    _mock_psql(doctor, monkeypatch, "461512|146\n")
    result = doctor.check_failure_label_live("postgresql://x/y")
    assert result.status == doctor.Status.PASS


def test_failure_label_live_skips_low_volume_flatline(doctor, monkeypatch):
    # A quiet install with 200 calls and 0 failures is not evidence of a dead
    # classifier — only flatline-at-volume warns.
    _mock_psql(doctor, monkeypatch, "200|0\n")
    result = doctor.check_failure_label_live("postgresql://x/y")
    assert result.status == doctor.Status.PASS


def test_failure_label_live_skips_fresh_install(doctor, monkeypatch):
    _mock_psql(doctor, monkeypatch, "0|0\n")
    result = doctor.check_failure_label_live("postgresql://x/y")
    assert result.status == doctor.Status.SKIP


def test_checkin_stream_live_warns_when_dark(doctor, monkeypatch):
    _mock_psql(doctor, monkeypatch, "0|4200\n")
    result = doctor.check_checkin_stream_live("postgresql://x/y")
    assert result.status == doctor.Status.WARN
    assert "governance-dark" in result.message


def test_checkin_stream_live_passes_when_flowing(doctor, monkeypatch):
    _mock_psql(doctor, monkeypatch, "239|4200\n")
    result = doctor.check_checkin_stream_live("postgresql://x/y")
    assert result.status == doctor.Status.PASS


def test_checkin_stream_live_skips_without_history(doctor, monkeypatch):
    _mock_psql(doctor, monkeypatch, "0|0\n")
    result = doctor.check_checkin_stream_live("postgresql://x/y")
    assert result.status == doctor.Status.SKIP


def test_grounding_stage_live_warns_when_silent(doctor, monkeypatch):
    _mock_psql(doctor, monkeypatch, "0|3144\n")
    result = doctor.check_grounding_stage_live("postgresql://x/y")
    assert result.status == doctor.Status.WARN
    assert "silent" in result.message


def test_grounding_stage_live_skips_when_shadow_off(doctor, monkeypatch):
    _mock_psql(doctor, monkeypatch, "0|0\n")
    result = doctor.check_grounding_stage_live("postgresql://x/y")
    assert result.status == doctor.Status.SKIP


def test_grounding_stage_live_passes_when_flowing(doctor, monkeypatch):
    _mock_psql(doctor, monkeypatch, "450|3144\n")
    result = doctor.check_grounding_stage_live("postgresql://x/y")
    assert result.status == doctor.Status.PASS


def test_verification_floor_shadow_recorded_warns_on_traffic_with_no_rows(
    doctor, monkeypatch
):
    # The failure this exists to catch (#2169): the shadow ran on every check-in
    # and stored nothing, which looks exactly like a shadow that found nothing.
    _mock_psql(doctor, monkeypatch, "0|3144\n")
    result = doctor.check_verification_floor_shadow_recorded("postgresql://x/y")
    assert result.status == doctor.Status.WARN
    assert "NOT RECORDED" in result.message


def test_verification_floor_shadow_recorded_skips_without_checkins(doctor, monkeypatch):
    # No traffic is not a silent instrument; there was nothing to read.
    _mock_psql(doctor, monkeypatch, "0|0\n")
    result = doctor.check_verification_floor_shadow_recorded("postgresql://x/y")
    assert result.status == doctor.Status.SKIP


def test_verification_floor_shadow_recorded_passes_when_flowing(doctor, monkeypatch):
    _mock_psql(doctor, monkeypatch, "3144|3144\n")
    result = doctor.check_verification_floor_shadow_recorded("postgresql://x/y")
    assert result.status == doctor.Status.PASS


def test_label_join_overlap_warns_on_disjoint_populations(doctor, monkeypatch):
    _mock_psql(doctor, monkeypatch, "26|126|0\n")
    result = doctor.check_label_join_overlap("postgresql://x/y")
    assert result.status == doctor.Status.WARN
    assert "disjoint" in result.message


def test_label_join_overlap_passes_on_any_overlap(doctor, monkeypatch):
    _mock_psql(doctor, monkeypatch, "26|126|2\n")
    result = doctor.check_label_join_overlap("postgresql://x/y")
    assert result.status == doctor.Status.PASS


def test_label_join_overlap_skips_when_one_side_empty(doctor, monkeypatch):
    _mock_psql(doctor, monkeypatch, "0|126|0\n")
    result = doctor.check_label_join_overlap("postgresql://x/y")
    assert result.status == doctor.Status.SKIP


def test_telemetry_checks_skip_without_psql(doctor, monkeypatch):
    monkeypatch.setattr(doctor.shutil, "which", lambda _: None)
    for fn in (doctor.check_failure_label_live, doctor.check_checkin_stream_live,
               doctor.check_grounding_stage_live, doctor.check_label_join_overlap,
               doctor.check_signal_degeneracy):
        assert fn("postgresql://x/y").status == doctor.Status.SKIP


def test_telemetry_checks_are_registered_as_operator(doctor):
    checks = {c.name: c for c in doctor.build_checks(REPO_ROOT, "postgresql://x/y")}
    for name in ("failure_label_live", "checkin_stream_live",
                 "grounding_stage_live", "label_join_overlap", "signal_degeneracy"):
        assert name in checks
        assert checks[name].mode == "operator"


# --- signal_degeneracy -----------------------------------------------------
# Row layout is (stddev, distinct, count, min, max) per metric, in DEGENERACY_METRICS
# order: coherence, entropy, integrity, risk_score.
# stability_index left the tuple with migration 058 — the retired column is
# NULL now, so there is no signal there to be degenerate.

def _degeneracy_row(*metric_stats):
    return "|".join(str(v) for stats in metric_stats for v in stats) + "\n"


_HEALTHY = (
    (0.0432, 6192, 6232, 0.12, 0.71),
    (0.0612, 833, 6232, 0.55, 0.91),
    (0.0804, 5815, 6232, 0.01, 0.72),
)


def test_signal_degeneracy_warns_on_constant_metric(doctor, monkeypatch):
    """A metric pinned to a single value.

    Was the live 2026-07-30 stability_index case; that column is retired and
    NULL since migration 058, so the shape is asserted on entropy instead —
    the check must still catch a constant wherever one appears.
    """
    _mock_psql(doctor, monkeypatch, _degeneracy_row(
        (0.0432, 6192, 6232, 0.1, 0.8), ("", 1, 6232, 0.4, 0.4), *_HEALTHY[:2]))
    result = doctor.check_signal_degeneracy("postgresql://x/y")
    assert result.status == doctor.Status.WARN
    assert "entropy: constant in 7d" in result.message


def test_signal_degeneracy_warns_on_collapsed_dispersion(doctor, monkeypatch):
    """coherence: 5632 distinct values but sd 0.005 — moves only in the 4th decimal."""
    _mock_psql(doctor, monkeypatch, _degeneracy_row(
        (0.005262, 5632, 6233, 0.4696, 0.5039), *_HEALTHY))
    result = doctor.check_signal_degeneracy("postgresql://x/y")
    assert result.status == doctor.Status.WARN
    assert "coherence: low fleet dispersion" in result.message
    assert "range=[0.4696, 0.5039]" in result.message
    # many distinct values must NOT be mistaken for a healthy signal
    assert "constant" not in result.message
    # SD alone is not an information-theoretic verdict.
    assert "not proof of zero information" in result.detail
    assert "effective sample size" in result.detail


def test_signal_degeneracy_excludes_synthetic_bootstrap_rows(doctor, monkeypatch):
    """Server-authored bootstrap rows are not measurements and must not count.

    2026-08-21: ONE synthetic row carrying coherence=1.0000 moved the reported
    range from [0.4659, 0.5039] to [0.4659, 1.0000] and sd from 0.006818 to
    0.008601 over n=9930 — a dynamic-range check reporting 14x the range its
    consumers actually see, erring toward "healthy". The onboarding contract
    already excludes `synthetic` rows from calibration, outcome correlation and
    trust-tier counts, and `resident_checkin_stale` filters them too; this
    check did not.

    The mock returns a fixed row, so the assertion is on the QUERY — that is
    where the defect lived.
    """
    captured = {}

    def _capture(*args, **kwargs):
        captured["sql"] = args[1] if len(args) > 1 else kwargs.get("sql", "")
        return None

    monkeypatch.setattr(doctor, "_psql_row", _capture)
    doctor.check_signal_degeneracy("postgresql://x/y")

    sql = captured["sql"]
    assert "core.agent_state" in sql
    assert "synthetic IS NOT TRUE" in sql, (
        "signal_degeneracy must exclude synthetic bootstrap rows; without this "
        "one non-measurement can dominate the range it reports"
    )


def test_signal_degeneracy_passes_when_all_metrics_vary(doctor, monkeypatch):
    _mock_psql(doctor, monkeypatch, _degeneracy_row(
        (0.0217, 5000, 6232, 0.35, 0.66), *_HEALTHY))
    result = doctor.check_signal_degeneracy("postgresql://x/y")
    assert result.status == doctor.Status.PASS


def test_signal_degeneracy_names_instrument_changes_in_detail_only(doctor, monkeypatch):
    note = "The window spans EISV instrument change(s) X1 (config/eisv_instrument_eras.json), ..."
    monkeypatch.setattr(doctor, "_eisv_era_note", lambda days: note)
    _mock_psql(doctor, monkeypatch, _degeneracy_row(
        (0.0432, 6192, 6232, 0.1, 0.8), ("", 1, 6232, 0.4, 0.4), *_HEALTHY[:2]))
    warned = doctor.check_signal_degeneracy("postgresql://x/y")
    assert warned.status == doctor.Status.WARN
    assert note in warned.detail and "X1" not in warned.message
    _mock_psql(doctor, monkeypatch, _degeneracy_row(
        (0.0217, 5000, 6232, 0.35, 0.66), *_HEALTHY))
    passed = doctor.check_signal_degeneracy("postgresql://x/y")
    assert passed.status == doctor.Status.PASS and passed.detail == note


def test_eisv_era_note_never_raises(doctor, monkeypatch):
    import src.eisv_eras as eras

    def boom(*_a, **_k):
        raise OSError("registry unreadable")

    monkeypatch.setattr(eras, "crossing_report", boom)
    assert doctor._eisv_era_note(7) == ""


def test_signal_degeneracy_skips_thin_data(doctor, monkeypatch):
    """A flat metric on 10 rows is small-sample, not a defect."""
    _mock_psql(doctor, monkeypatch, _degeneracy_row(
        ("", 1, 10, 0.5, 0.5), ("", 1, 10, 0.2, 0.2),
        ("", 1, 10, 0.7, 0.7), ("", 1, 10, 0.1, 0.1)))
    result = doctor.check_signal_degeneracy("postgresql://x/y")
    assert result.status == doctor.Status.SKIP


def test_signal_degeneracy_skips_on_short_row(doctor, monkeypatch):
    """A truncated/malformed row must not be read as 'everything healthy'."""
    _mock_psql(doctor, monkeypatch, "0.02|100|6232|0.4|0.6\n")
    result = doctor.check_signal_degeneracy("postgresql://x/y")
    assert result.status == doctor.Status.SKIP


# --- finding_producer_live -------------------------------------------------
# Row layout is (event_type, n, hours_silent, median_gap_hours, active_days,
# last_severity), one per producer. Fixtures use the real 2026-07 numbers so
# the calibration is pinned to measured cadence rather than invented ones.

def _producer_rows(*rows):
    return "".join("|".join(str(v) for v in r) + "\n" for r in rows)


_LIVE_PRODUCERS = (
    ("sentinel_finding", 402, 29.3, 0.58, 48, "medium"),
    ("sentinel_alarm_finding", 598, 0.0, 0.09, 34, "medium"),
    ("bridge_liveness_finding", 136, 71.4, 1.73, 13, "critical"),
)


def test_finding_producer_live_warns_on_the_watcher_outage(doctor, monkeypatch):
    """The 2026-06-29 case, measured as of 07-25: 612h silent, 0.32h cadence.

    This is the check's reason for existing — a detector whose model call was
    404ing on every scan while every other liveness indicator stayed green.
    """
    _mock_psql(doctor, monkeypatch, _producer_rows(
        ("watcher_finding", 98, 612.0, 0.32, 22, "high"), *_LIVE_PRODUCERS))
    result = doctor.check_finding_producer_live("postgresql://x/y")
    assert result.status == doctor.Status.WARN
    assert "watcher_finding" in result.message
    assert "silent 25.5d" in result.message


def test_finding_producer_live_passes_when_all_report(doctor, monkeypatch):
    _mock_psql(doctor, monkeypatch, _producer_rows(
        ("watcher_finding", 99, 30.0, 0.33, 22, "high"), *_LIVE_PRODUCERS))
    result = doctor.check_finding_producer_live("postgresql://x/y")
    assert result.status == doctor.Status.PASS


def test_finding_producer_live_ignores_event_driven_producers(doctor, monkeypatch):
    """vigil fires 4x in 90d — quiet is its normal state, not a fault."""
    _mock_psql(doctor, monkeypatch, _producer_rows(
        ("vigil_finding", 4, 172.7, 13.75, 3, "medium"), *_LIVE_PRODUCERS))
    result = doctor.check_finding_producer_live("postgresql://x/y")
    assert result.status == doctor.Status.PASS
    assert "vigil" not in result.message


def test_finding_producer_live_ignores_slow_cadence_producers(doctor, monkeypatch):
    """A producer that reports every ~16 days has no weekly cadence to miss."""
    _mock_psql(doctor, monkeypatch, _producer_rows(
        ("sentinel_build_finding", 30, 800.0, 396.24, 12, "medium"), *_LIVE_PRODUCERS))
    result = doctor.check_finding_producer_live("postgresql://x/y")
    assert result.status == doctor.Status.PASS


def test_finding_producer_live_holds_fire_below_the_week_floor(doctor, monkeypatch):
    """10x a 1.7h cadence is 17h — far too tight to page on. The floor wins."""
    _mock_psql(doctor, monkeypatch, _producer_rows(
        ("bridge_liveness_finding", 136, 100.0, 1.73, 13, "critical"),))
    result = doctor.check_finding_producer_live("postgresql://x/y")
    assert result.status == doctor.Status.PASS


def test_finding_producer_live_skips_when_nothing_is_judgeable(doctor, monkeypatch):
    _mock_psql(doctor, monkeypatch, _producer_rows(
        ("healthcheck_selftest_finding", 1, 995.0, "", 1, "info"),))
    result = doctor.check_finding_producer_live("postgresql://x/y")
    assert result.status == doctor.Status.SKIP


def test_finding_producer_live_skips_without_psql(doctor, monkeypatch):
    monkeypatch.setattr(doctor.shutil, "which", lambda _: None)
    assert doctor.check_finding_producer_live("postgresql://x/y").status == doctor.Status.SKIP


def test_finding_producer_live_is_registered_as_operator(doctor):
    checks = {c.name: c for c in doctor.build_checks(REPO_ROOT, "postgresql://x/y")}
    assert "finding_producer_live" in checks
    assert checks["finding_producer_live"].mode == "operator"


def test_finding_producer_live_ignores_single_incident_bursts(doctor, monkeypatch):
    """lease_plane_health: 14 findings across ONE day, then 33 days quiet.

    A fire-on-failure producer emits a burst during an incident (here 66
    consecutive synthetic-acquire failures plus the RECOVERED notice) and
    nothing while things are healthy. The burst gives it a 0.5h median gap, so
    without the active-days gate it looks like a high-cadence producer whose
    healthy silence is death — it warned on arrival for exactly that reason.
    """
    _mock_psql(doctor, monkeypatch, _producer_rows(
        ("lease_plane_health_finding", 14, 799.2, 0.50, 1, "info"), *_LIVE_PRODUCERS))
    result = doctor.check_finding_producer_live("postgresql://x/y")
    assert result.status == doctor.Status.PASS
    assert "lease_plane_health" not in result.message


def test_finding_producer_live_trusts_a_recovered_all_clear(doctor, monkeypatch):
    """The 2026-08-05 false positive: bridge_liveness silent 8.4d = health.

    bridge_liveness_finding spans 13 active days (the July 11-24 wedge storms,
    10-22 re-alerts/day), so the single-incident-burst gate does not exclude
    it and its 1.7h "cadence" baseline is wedge-burst contamination. Its last
    finding was the info-severity "RECOVERED: Discord bridge is alive again"
    (07-28) — and while this check called it silent-dead, the watchdog was
    logging OK every 120s and the bridge heartbeat file was seconds fresh. A
    fire-on-failure producer whose last word was an all-clear is healthy BY
    DESIGN when silent; only a producer whose last word was a problem still
    owes us findings.
    """
    _mock_psql(doctor, monkeypatch, _producer_rows(
        ("bridge_liveness_finding", 136, 201.6, 1.73, 13, "info"),
        *_LIVE_PRODUCERS[:2]))
    result = doctor.check_finding_producer_live("postgresql://x/y")
    assert result.status == doctor.Status.PASS
    assert "bridge_liveness" not in result.message


def test_resident_checkin_stale_warns_on_single_dead_resident(doctor, monkeypatch):
    # The 2026-07-29 Sentinel case: one resident silent 24h while the fleet
    # aggregate stayed healthy. checkin_stream_live cannot see this.
    _mock_psql(doctor, monkeypatch,
               "5|1|Sentinel silent 632min (attributable 632min, "
               "own median 5min, p95 18min)\n")
    result = doctor.check_resident_checkin_stale("postgresql://x/y")
    assert result.status == doctor.Status.WARN
    assert "Sentinel" in result.message
    assert "1 of 5" in result.message


def test_resident_checkin_stale_passes_when_all_current(doctor, monkeypatch):
    _mock_psql(doctor, monkeypatch, "5|0|\n")
    result = doctor.check_resident_checkin_stale("postgresql://x/y")
    assert result.status == doctor.Status.PASS


def test_resident_checkin_stale_skips_fresh_install(doctor, monkeypatch):
    # No agent has enough history to have a cadence yet.
    _mock_psql(doctor, monkeypatch, "0|0|\n")
    result = doctor.check_resident_checkin_stale("postgresql://x/y")
    assert result.status == doctor.Status.SKIP
    # The skip reason must name BOTH gates; naming only the check-in count sent
    # an operator looking for the wrong thing once the day gate could also skip.
    assert "distinct days" in result.message


def test_resident_checkin_stale_requires_multi_day_activity(doctor, monkeypatch):
    """#1486: a bare-named task agent clears 20 check-ins in a single burst,
    passes every marker test (no '#', not claude/codex-prefixed), and is then
    scored as a resident forever — last_seen only recedes, so it can never
    return to PASS. Measured 2026-08-02: SchmidtPacketAudit (32 check-ins,
    1 active day) and fable-lease-triage (33, 2 days) were permanently WARN
    while all five real residents (5-8 active days) read healthy.

    Asserted at the SQL level because the gate IS the SQL — a mocked row count
    would pass whether or not the predicate survived an edit.
    """
    captured = {}

    def capture_psql_row(db_url, sql):
        captured["sql"] = sql
        return ("0", "0", "")

    monkeypatch.setattr(doctor, "_psql_row", capture_psql_row)
    doctor.check_resident_checkin_stale("postgresql://x/y")
    sql = captured["sql"]
    assert "count(DISTINCT (recorded_at AT TIME ZONE 'UTC')::date)" in sql
    assert f">= {doctor.RESIDENT_MIN_ACTIVE_DAYS}" in sql
    assert f"count(*) >= {doctor.RESIDENT_MIN_CHECKINS}" in sql


def test_resident_checkin_stale_requires_a_real_span_not_just_calendar_dates(doctor, monkeypatch):
    """Distinct calendar dates are not a duration, and counting them in UTC
    inflates evening work by one.

    Measured 2026-08-23: `opus_1a0de9ed` (purpose='deployment', 36 check-ins)
    worked the afternoon of Aug 20 and the evening of Aug 21 — TWO days — but
    Denver evening is next-day UTC, so it registered THREE UTC dates
    (08-20/21/22), cleared RESIDENT_MIN_ACTIVE_DAYS by exactly one, and was
    scored as a resident. It warned forever after, which is the exact
    permanent-false-warning class the day gate exists to prevent: the gate was
    the right idea in a unit that a timezone can shift.

    Span is the timezone-independent form of the same intent, and separates the
    populations far more widely than the day count does — that task agent
    spanned 1.32 days against every real resident at 6.98-7.00.

    Asserted at the SQL level because the gate IS the SQL.
    """
    captured = {}

    def capture_psql_row(db_url, sql):
        captured["sql"] = sql
        return ("0", "0", "")

    monkeypatch.setattr(doctor, "_psql_row", capture_psql_row)
    doctor.check_resident_checkin_stale("postgresql://x/y")
    sql = captured["sql"]
    # ⛔Bind the OPERATOR, not just the substrings either side of it. An
    # earlier draft asserted the two halves separately, so flipping `>=` to
    # `<=` — which re-admits every short burst the gate exists to exclude —
    # left both assertions passing. Caught in review 2026-08-23.
    assert "max(recorded_at) - min(recorded_at)" in sql
    assert f">= interval '{doctor.RESIDENT_MIN_ACTIVE_SPAN_DAYS} days'" in " ".join(sql.split())
    # ⛔Both conditions, not one. Days alone admits a long-running burst;
    # span alone admits an agent that checked in twice a week apart.
    assert "count(DISTINCT (recorded_at AT TIME ZONE 'UTC')::date)" in sql


def test_resident_span_gate_sits_in_the_measured_gap(doctor):
    """Measured 2026-08-23: the one false positive spanned 1.32 days, every
    real resident spanned 6.98-7.00. A threshold outside that band would either
    re-admit the burst or start dropping residents on a slow week."""
    assert 1.32 < doctor.RESIDENT_MIN_ACTIVE_SPAN_DAYS < 6.98


def test_resident_day_gate_sits_in_the_measured_gap(doctor):
    """The threshold is only defensible if it separates the two populations
    measured on 2026-08-02: task bursts at 1-2 active days, real residents at
    5-8. A value outside that band would either re-admit the bursts or start
    dropping residents."""
    assert 2 < doctor.RESIDENT_MIN_ACTIVE_DAYS < 5


def test_resident_stale_threshold_is_the_idle_envelope(doctor, monkeypatch):
    """The predicate must carry the 2x-p95 term, not median alone.

    Watcher is hook-fired, so its cadence tracks operator activity: measured
    2026-08-05 over 7d, p50=3.4min but p95=80min and max=256min. A
    median-only threshold (30min) sat at ~p87 of its NORMAL distribution and
    warned five times over 08-03..08-05 (silent 50-115min) with zero errors in
    Watcher's log — it was not failing, it was not being invoked. 2x p95
    (~160min) clears all five from the agent's own history; the 2026-07-29
    Sentinel outage (1440min) still fires with a 9x margin. Asserted at the
    SQL level because the envelope IS the SQL.
    """
    captured = {}

    def capture_psql_row(db_url, sql):
        captured["sql"] = sql
        return ("0", "0", "")

    monkeypatch.setattr(doctor, "_psql_row", capture_psql_row)
    doctor.check_resident_checkin_stale("postgresql://x/y")
    sql = captured["sql"]
    assert "percentile_cont(0.95)" in sql
    assert "greatest(med_gap * 6, p95_gap * 2, 1800)" in sql


def test_resident_stale_silence_is_clamped_to_host_awake_time(doctor, monkeypatch):
    """Silence accrued while THIS host slept is not attributable to any agent.

    Central Postgres lives here: during host sleep every resident's last_seen
    recedes together, and the interval-coalesced doctor job fires minutes
    after wake — sampling the post-wake worst case. Measured 2026-08-04/05:
    two Watcher warnings were 107/115 and 38/50 minutes host-asleep, and the
    same runs flagged Lumen and Steward 94-163min silent because the laptop
    lid was closed. The clamp caps the judged silence at awake time; when the
    wake time is unknowable it must fail OPEN to wall-clock silence.
    """
    captured = {}

    def capture_psql_row(db_url, sql):
        captured["sql"] = sql
        return ("0", "0", "")

    monkeypatch.setattr(doctor, "_psql_row", capture_psql_row)
    local_db = "postgresql://postgres@localhost:5432/governance"

    monkeypatch.setattr(doctor, "_host_awake_s", lambda: 120.0)
    doctor.check_resident_checkin_stale(local_db)
    assert "least(EXTRACT(epoch FROM (now() - last_seen)), 120)" in captured["sql"]

    # A remote DB never slept with this laptop: the clamp must not apply even
    # when the local wake time is known — else a just-woken doctor masks real
    # outages on always-on infrastructure.
    doctor.check_resident_checkin_stale("postgresql://postgres@db.example.com/gov")
    assert "least(" not in captured["sql"]

    monkeypatch.setattr(doctor, "_host_awake_s", lambda: None)
    doctor.check_resident_checkin_stale(local_db)
    assert "least(" not in captured["sql"]


def test_host_awake_s_parses_waketime_and_fails_open(doctor, monkeypatch):
    monkeypatch.setattr(doctor.time, "time", lambda: 1_785_942_000.0)
    monkeypatch.setattr(
        doctor, "_run_sysctl_waketime",
        lambda: "{ sec = 1785941495, usec = 682499 } Tue Aug  5 11:31:35 2026\n")
    assert doctor._host_awake_s() == pytest.approx(505.0)
    # Parse miss and sec=0 (never slept / non-macOS) both mean "unknowable".
    monkeypatch.setattr(doctor, "_run_sysctl_waketime", lambda: "")
    assert doctor._host_awake_s() is None
    monkeypatch.setattr(
        doctor, "_run_sysctl_waketime", lambda: "{ sec = 0, usec = 0 }")
    assert doctor._host_awake_s() is None


def test_immortal_lease_warns_on_renewed_orphan(doctor, monkeypatch):
    _mock_psql(doctor, monkeypatch,
               "2|resident:/sentinel_fleet_emit, resident:/ship_sh_claude/adjudication-evidence\n")
    result = doctor.check_immortal_lease("postgresql://x/y")
    assert result.status == doctor.Status.WARN
    assert "sentinel_fleet_emit" in result.message
    assert "force-release" in result.detail
    # The remedy must lead with the liveness check, not the release: across
    # 2026-07-31/08-01 the unconditional "force-release each id" text walked
    # operators into killing steward's live presence lease seven times.
    assert "LIVE client" in result.detail
    assert result.detail.index("really gone") < result.detail.index("force-release")


def test_immortal_lease_excludes_leases_with_fresh_client_contact(doctor, monkeypatch):
    """The 2026-08-01 false-positive class: resident:/ presence leases.

    The router puts every resident:/ acquire on the local_beam auto-renew
    path, so a healthy resident presence lease grows span >> TTL by design.
    Client renews refresh substrate_state_observed_at (the plane-side
    auto-renew never does), so the query MUST exclude leases with a fresh
    observation timestamp — otherwise a live steward is flagged ~35min after
    every acquire, forever.
    """
    captured = {}

    def capture_psql_row(db_url, sql):
        captured["sql"] = sql
        return ("0", "")

    monkeypatch.setattr(doctor, "_psql_row", capture_psql_row)
    result = doctor.check_immortal_lease("postgresql://x/y")
    assert result.status == doctor.Status.PASS
    sql = captured["sql"]
    assert "substrate_state_observed_at IS NULL" in sql
    assert "substrate_state_observed_at < now() - interval '35 minutes'" in sql
    # Span predicate retained — the exclusion narrows, never widens.
    assert "(expires_at - acquired_at) > interval '35 minutes'" in sql


def test_immortal_lease_passes_when_clean(doctor, monkeypatch):
    _mock_psql(doctor, monkeypatch, "0|\n")
    result = doctor.check_immortal_lease("postgresql://x/y")
    assert result.status == doctor.Status.PASS


def test_immortal_lease_skips_without_lease_plane(doctor, monkeypatch):
    monkeypatch.setattr(doctor.shutil, "which", lambda _: None)
    result = doctor.check_immortal_lease("postgresql://x/y")
    assert result.status == doctor.Status.SKIP


def test_liveness_gap_checks_are_registered_as_operator(doctor):
    checks = {c.name: c for c in doctor.build_checks(REPO_ROOT, "postgresql://x/y")}
    for name in ("resident_checkin_stale", "immortal_lease"):
        assert name in checks
        assert checks[name].mode == "operator"


# --- producer_never_reported -----------------------------------------------
# Companion to finding_producer_live: that one is self-relative and so detects
# DIED; a producer with zero rows has no cadence and is absent from its result
# set entirely. This one catches NEVER-BORN.

def _write_producer(tmp_path, rel: str, body: str):
    p = tmp_path / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(body)
    return p


def test_declared_producers_are_read_from_source(doctor, tmp_path):
    _write_producer(tmp_path, "scripts/ops/a.py", 'FINDING_KIND = "alpha_finding"\n')
    _write_producer(tmp_path, "agents/b/agent.py", 'post(event_type="beta_finding")\n')
    assert doctor.declared_finding_producers(tmp_path) == {"alpha_finding", "beta_finding"}


def test_declared_producers_ignore_test_fixtures(doctor, tmp_path):
    """Fixtures name event types they never post; counting them would mint
    permanent false positives that train the operator to ignore this check."""
    _write_producer(tmp_path, "agents/b/agent.py", 'post(event_type="real_finding")\n')
    _write_producer(tmp_path, "agents/b/tests/test_x.py", 'post(event_type="fake_finding")\n')
    _write_producer(tmp_path, "scripts/ops/test_y.py", 'FINDING_KIND = "alsofake_finding"\n')
    assert doctor.declared_finding_producers(tmp_path) == {"real_finding"}


def test_producer_never_reported_warns_on_the_drift_doctor_case(
        doctor, monkeypatch, tmp_path):
    """The 2026-08-01 case: declared, scheduled hourly, never posted once.

    deploy_drift_doctor's interpreter could not import the escalation module;
    the failure was swallowed and it had no cadence for finding_producer_live
    to judge it against. A human found it by asking whether it had ever fired.
    """
    _write_producer(tmp_path, "scripts/ops/deploy_drift_doctor.py",
                    'FINDING_KIND = "deploy_drift_finding"\n')
    _write_producer(tmp_path, "agents/sentinel/agent.py",
                    'post(event_type="sentinel_finding")\n')
    _mock_psql(doctor, monkeypatch, "sentinel_finding\n")
    result = doctor.check_producer_never_reported("postgresql://x/y", tmp_path)
    assert result.status == doctor.Status.WARN
    assert "deploy_drift_finding" in result.message
    assert "sentinel_finding" not in result.message


def test_producer_never_reported_passes_when_all_have_fired(
        doctor, monkeypatch, tmp_path):
    _write_producer(tmp_path, "agents/sentinel/agent.py",
                    'post(event_type="sentinel_finding")\n')
    _mock_psql(doctor, monkeypatch, "sentinel_finding\nvigil_finding\n")
    result = doctor.check_producer_never_reported("postgresql://x/y", tmp_path)
    assert result.status == doctor.Status.PASS


def test_producer_never_reported_skips_without_db(doctor, monkeypatch, tmp_path):
    _write_producer(tmp_path, "agents/sentinel/agent.py",
                    'post(event_type="sentinel_finding")\n')
    monkeypatch.setattr(doctor.shutil, "which", lambda _: None)
    result = doctor.check_producer_never_reported("postgresql://x/y", tmp_path)
    assert result.status == doctor.Status.SKIP


def test_producer_never_reported_skips_with_no_declarations(
        doctor, monkeypatch, tmp_path):
    result = doctor.check_producer_never_reported("postgresql://x/y", tmp_path)
    assert result.status == doctor.Status.SKIP


def test_producer_never_reported_skips_on_a_database_no_producer_posted_to(
        doctor, monkeypatch, tmp_path):
    """A fresh install: the declarations are the reference residents and one
    operator's scripts, none of which it runs. Listing them as never-born would
    report somebody else's fleet on every new install."""
    _write_producer(tmp_path, "agents/sentinel/agent.py",
                    'post(event_type="sentinel_finding")\n')
    _write_producer(tmp_path, "scripts/ops/deploy_drift_doctor.py",
                    'FINDING_KIND = "deploy_drift_finding"\n')
    _mock_psql(doctor, monkeypatch, "")
    result = doctor.check_producer_never_reported(
        "postgresql://x/y", tmp_path, producers_expected=False)
    assert result.status == doctor.Status.SKIP
    assert "sentinel_finding" not in result.message


def test_producer_never_reported_warns_when_every_producer_is_never_born(
        doctor, monkeypatch, tmp_path):
    """Producer agents run here, yet nothing has ever posted: every producer
    broke before its first post (a shared import or scheduling failure). That
    is the case this check exists for, so an empty history must still warn."""
    _write_producer(tmp_path, "agents/sentinel/agent.py",
                    'post(event_type="sentinel_finding")\n')
    _mock_psql(doctor, monkeypatch, "")
    result = doctor.check_producer_never_reported(
        "postgresql://x/y", tmp_path, producers_expected=True)
    assert result.status == doctor.Status.WARN
    assert "sentinel_finding" in result.message


def _write_agent_plist(directory, label, args):
    import plistlib
    with (directory / f"{label}.plist").open("wb") as fh:
        plistlib.dump({"Label": label, "ProgramArguments": args}, fh)


def test_producer_agents_present_matches_only_plists_that_run_a_producer(doctor, tmp_path):
    agents = tmp_path / "LaunchAgents"
    agents.mkdir()
    producers = {"agents/sentinel/agent.py", "scripts/ops/doctor_findings.py"}
    # Governance and an unrelated UNITARES job (backups) are not producers.
    _write_agent_plist(agents, doctor.GOVERNANCE_LAUNCHD_LABEL,
                       ["/usr/bin/python3", "/opt/u/src/mcp_server.py"])
    _write_agent_plist(agents, "com.unitares.governance-backup",
                       ["/bin/bash", "/opt/u/scripts/ops/backup_governance.sh"])
    assert not doctor._producer_agents_present(producers, agents)
    # A plist that runs a declaring file is.
    _write_agent_plist(agents, "com.unitares.doctor-findings",
                       ["/usr/bin/python3", "/opt/u/scripts/ops/doctor_findings.py"])
    assert doctor._producer_agents_present(producers, agents)


def test_producer_agents_present_matches_a_residents_own_directory(doctor, tmp_path):
    agents = tmp_path / "LaunchAgents"
    agents.mkdir()
    _write_agent_plist(agents, "com.unitares.some-resident",
                       ["/usr/bin/python3", "/opt/u/agents/sentinel/run.py"])
    assert doctor._producer_agents_present({"agents/sentinel/agent.py"}, agents)


def test_producer_agents_present_recognises_a_beam_producer_by_its_label(doctor, tmp_path):
    """A BEAM port launched by a shell script names no Python producer file;
    its label (the event's stem) is the only handle on it."""
    agents = tmp_path / "LaunchAgents"
    agents.mkdir()
    _write_agent_plist(agents, "com.unitares.sentinel-beam",
                       ["/opt/u/elixir/sentinel/scripts/start.sh"])
    events = {"sentinel_finding", "sentinel_alarm_finding"}
    assert doctor._producer_agents_present(set(), agents, events=events)
    # Loaded but with no plist in the directory counts too.
    assert doctor._producer_agents_present(
        set(), tmp_path / "absent", events=events,
        loaded={"com.unitares.sentinel-beam"})


def test_producer_label_stems_do_not_match_unrelated_jobs(doctor):
    stems = doctor._producer_label_stems(
        {"deploy_drift_finding", "vigil_finding", "sentinel_alarm_finding"})
    assert stems == {"deploy", "vigil", "sentinel"}
    assert doctor._label_runs_producer("com.unitares.sentinel", stems)
    assert doctor._label_runs_producer("com.unitares.sentinel-beam", stems)
    assert doctor._label_runs_producer("com.unitares.vigil", stems)
    # Same resident, different job: a maintenance agent emits no findings.
    assert not doctor._label_runs_producer("com.unitares.vigil-hygiene", stems)
    # Script producers are matched by ProgramArguments, not by label prefix.
    assert not doctor._label_runs_producer("com.unitares.deploy-drift-doctor", stems)
    assert not doctor._label_runs_producer("com.unitares.governance-backup", stems)
    assert not doctor._label_runs_producer("com.unitares.dep-sweep", stems)
    assert not doctor._label_runs_producer(doctor.GOVERNANCE_LAUNCHD_LABEL, stems)


def test_producer_agents_present_ignores_a_same_named_maintenance_job(doctor, tmp_path):
    agents = tmp_path / "LaunchAgents"
    agents.mkdir()
    _write_agent_plist(agents, "com.unitares.vigil-hygiene",
                       ["/usr/bin/python3", "/opt/u/agents/vigil_hygiene/agent.py"])
    assert not doctor._producer_agents_present(
        {"agents/vigil/agent.py"}, agents, events={"vigil_finding"})


def test_producer_agents_present_tolerates_missing_dir_and_bad_plists(doctor, tmp_path):
    assert not doctor._producer_agents_present({"agents/x/a.py"}, tmp_path / "absent")
    agents = tmp_path / "LaunchAgents"
    agents.mkdir()
    (agents / "com.unitares.broken.plist").write_text("not a plist")
    assert not doctor._producer_agents_present({"agents/x/a.py"}, agents)


# --- constraint_drift -------------------------------------------------------
# The parser is the risky half: it must replay drop-then-re-add correctly and
# must not read SQL comments as declarations. Both mistakes were live hazards —
# 056 drops and re-adds the same constraint, and 034's header contains the
# words "ADD CONSTRAINT IF NOT EXISTS" in prose.

def _migrations(tmp_path: Path, files: dict[str, str]) -> Path:
    root = tmp_path / "repo"
    mig = root / "db" / "postgres" / "migrations"
    mig.mkdir(parents=True, exist_ok=True)
    for name, body in files.items():
        (mig / name).write_text(body)
    return root


def test_declared_constraints_keeps_readded_constraint(doctor, tmp_path):
    """Drop-then-re-add in one file ends as ADDed, not as retired (cf. 056)."""
    root = _migrations(tmp_path, {"010_x.sql": """
        ALTER TABLE lease_plane.surface_leases DROP CONSTRAINT reason_check;
        ALTER TABLE lease_plane.surface_leases ADD CONSTRAINT reason_check CHECK (x IN ('a'));
    """})
    declared = doctor._declared_constraints(root / "db" / "postgres" / "migrations")
    assert ("lease_plane.surface_leases", "reason_check") in declared


def test_declared_constraints_drops_retired_constraint(doctor, tmp_path):
    """A later migration's DROP retires it — absence from the DB is correct."""
    root = _migrations(tmp_path, {
        "010_x.sql": "ALTER TABLE k.t ADD CONSTRAINT old_check CHECK (x > 0);",
        "011_y.sql": "ALTER TABLE k.t DROP CONSTRAINT IF EXISTS old_check;",
    })
    declared = doctor._declared_constraints(root / "db" / "postgres" / "migrations")
    assert ("k.t", "old_check") not in declared


def test_declared_constraints_ignores_comments(doctor, tmp_path):
    """Prose mentioning ADD CONSTRAINT must not register a constraint."""
    root = _migrations(tmp_path, {"010_x.sql": """
        -- PG has no ADD CONSTRAINT IF NOT EXISTS syntax, so we use a DO block.
        /* also ADD CONSTRAINT block_comment_check here */
        ALTER TABLE k.t ADD CONSTRAINT real_check CHECK (x > 0);
    """})
    declared = doctor._declared_constraints(root / "db" / "postgres" / "migrations")
    assert set(declared) == {("k.t", "real_check")}


def test_declared_constraints_binds_to_nearest_alter_table(doctor, tmp_path):
    """ALTER TABLE and ADD CONSTRAINT routinely sit on separate lines."""
    root = _migrations(tmp_path, {"010_x.sql": """
        ALTER TABLE a.one
            ADD CONSTRAINT c_one CHECK (x > 0);
        ALTER TABLE b.two
            ADD CONSTRAINT c_two CHECK (y > 0);
    """})
    declared = doctor._declared_constraints(root / "db" / "postgres" / "migrations")
    assert declared.keys() == {("a.one", "c_one"), ("b.two", "c_two")}


def test_constraint_drift_fails_on_missing_constraint(doctor, monkeypatch, tmp_path):
    root = _migrations(tmp_path, {
        "010_x.sql": "ALTER TABLE k.t ADD CONSTRAINT missing_check CHECK (x > 0);"})
    monkeypatch.setattr(doctor.shutil, "which", lambda _: "/usr/bin/psql")
    # The table exists in the DB but carries only an unrelated constraint.
    monkeypatch.setattr(doctor, "_fetch_live_constraints", lambda _: {("k.t", "other_check")})
    result = doctor.check_constraint_drift("postgresql://x/y", root)
    assert result.status == doctor.Status.FAIL
    assert "missing_check" in result.detail


def test_constraint_drift_passes_when_present(doctor, monkeypatch, tmp_path):
    root = _migrations(tmp_path, {
        "010_x.sql": "ALTER TABLE k.t ADD CONSTRAINT c CHECK (x > 0);"})
    monkeypatch.setattr(doctor.shutil, "which", lambda _: "/usr/bin/psql")
    monkeypatch.setattr(doctor, "_fetch_live_constraints", lambda _: {("k.t", "c")})
    result = doctor.check_constraint_drift("postgresql://x/y", root)
    assert result.status == doctor.Status.PASS


def test_constraint_drift_ignores_absent_table(doctor, monkeypatch, tmp_path):
    """A table missing entirely is schema_migrations' failure, not this one — so
    it must not FAIL. It must also not be counted as verified: the verdict says
    how many were compared and how many were skipped.

    This assertion used to be made with a single constraint on an absent table,
    which made PASS-over-nothing the pinned behaviour. The intent was right and
    the fixture could not express it, because with one declared constraint
    "absent tables do not fail" and "a verdict over zero comparisons" are the
    same case. Two constraints separate them.
    """
    root = _migrations(tmp_path, {"010_x.sql": """
        ALTER TABLE k.t ADD CONSTRAINT here_check CHECK (x > 0);
        ALTER TABLE gone.t ADD CONSTRAINT c CHECK (x > 0);
    """})
    monkeypatch.setattr(doctor.shutil, "which", lambda _: "/usr/bin/psql")
    monkeypatch.setattr(doctor, "_fetch_live_constraints", lambda _: {("k.t", "here_check")})
    result = doctor.check_constraint_drift("postgresql://x/y", root)
    assert result.status == doctor.Status.PASS
    assert "1 of 2" in result.message
    assert "1 skipped" in result.message


def test_constraint_drift_does_not_pass_over_zero_comparisons(doctor, monkeypatch, tmp_path):
    """The empty database is the case that produced the false green: every
    declaring table absent, nothing compared, and a PASS reporting the
    source-side count as if it had been verified. SKIP is what an instrument
    that checked nothing owes the reader, and it is the status doctor_findings'
    blindness guard can actually see.
    """
    root = _migrations(tmp_path, {
        "010_x.sql": "ALTER TABLE gone.t ADD CONSTRAINT c CHECK (x > 0);"})
    monkeypatch.setattr(doctor.shutil, "which", lambda _: "/usr/bin/psql")
    monkeypatch.setattr(doctor, "_fetch_live_constraints", lambda _: {("k.other", "z")})
    result = doctor.check_constraint_drift("postgresql://x/y", root)
    assert result.status == doctor.Status.SKIP
    assert "none of the" in result.message and "could be compared" in result.message


def test_constraint_drift_verdict_never_claims_more_than_it_compared(doctor, monkeypatch, tmp_path):
    """A PASS may not name a count larger than the number of constraints whose
    table was present. Pinned as an invariant rather than a string so a reworded
    message cannot quietly restore the overclaim."""
    root = _migrations(tmp_path, {"010_x.sql": """
        ALTER TABLE k.t ADD CONSTRAINT a_check CHECK (x > 0);
        ALTER TABLE gone.one ADD CONSTRAINT b_check CHECK (x > 0);
        ALTER TABLE gone.two ADD CONSTRAINT c_check CHECK (x > 0);
    """})
    monkeypatch.setattr(doctor.shutil, "which", lambda _: "/usr/bin/psql")
    monkeypatch.setattr(doctor, "_fetch_live_constraints", lambda _: {("k.t", "a_check")})
    result = doctor.check_constraint_drift("postgresql://x/y", root)
    assert result.status == doctor.Status.PASS
    assert "3" not in result.message.split("of")[0]


def test_constraint_drift_skips_without_psql(doctor, monkeypatch, tmp_path):
    root = _migrations(tmp_path, {
        "010_x.sql": "ALTER TABLE k.t ADD CONSTRAINT c CHECK (x > 0);"})
    monkeypatch.setattr(doctor.shutil, "which", lambda _: None)
    result = doctor.check_constraint_drift("postgresql://x/y", root)
    assert result.status == doctor.Status.SKIP


# --- migration_checksum_drift -----------------------------------------------
# The cause detector under column_drift / constraint_drift. Those know one DDL
# family each; this one only compares bytes, so it catches any post-apply edit.
# The load-bearing behaviour is what it does with a NULL checksum: a row applied
# before content anchoring existed must read as UNVERIFIABLE, never as agreeing.
# Back-filling those from source would re-create the exact false-green that let
# migration 034 run 3-of-4 CHECK constraints in production for three months.

def test_file_checksum_is_sha256_of_bytes(doctor, tmp_path):
    import hashlib
    p = tmp_path / "010_x.sql"
    p.write_bytes(b"SELECT 1;\n")
    assert doctor._file_checksum(p) == hashlib.sha256(b"SELECT 1;\n").hexdigest()


def test_file_checksum_sees_line_ending_change(doctor, tmp_path):
    """Bytes, not decoded text — psql would feed the server different bytes."""
    a = tmp_path / "a.sql"
    b = tmp_path / "b.sql"
    a.write_bytes(b"SELECT 1;\n")
    b.write_bytes(b"SELECT 1;\r\n")
    assert doctor._file_checksum(a) != doctor._file_checksum(b)


def test_checksum_drift_flags_edited_file(doctor, tmp_path):
    """A recorded checksum disagreeing with the file is the 034 failure mode."""
    root = _migrations(tmp_path, {"010_x.sql": "SELECT 1;"})
    mig = root / "db" / "postgres" / "migrations"
    mismatches, unverifiable = doctor._checksum_drift({10: "b" * 64}, mig)
    assert len(mismatches) == 1
    assert "010_x.sql" in mismatches[0]
    assert "changed after it was applied" in mismatches[0]
    assert unverifiable == []


def test_checksum_drift_accepts_matching_file(doctor, tmp_path):
    root = _migrations(tmp_path, {"010_x.sql": "SELECT 1;"})
    mig = root / "db" / "postgres" / "migrations"
    actual = doctor._file_checksum(mig / "010_x.sql")
    assert doctor._checksum_drift({10: actual}, mig) == ([], [])


def test_checksum_drift_reports_null_as_unverifiable_not_mismatch(doctor, tmp_path):
    """NULL is 'unknowable', not 'wrong' — and never silently treated as OK."""
    root = _migrations(tmp_path, {"010_x.sql": "SELECT 1;"})
    mig = root / "db" / "postgres" / "migrations"
    mismatches, unverifiable = doctor._checksum_drift({10: None}, mig)
    assert mismatches == []
    assert unverifiable == [10]


def test_checksum_drift_ignores_version_with_no_source_file(doctor, tmp_path):
    """schema_migrations already reports that as 'unexpected'; no double-count."""
    root = _migrations(tmp_path, {"010_x.sql": "SELECT 1;"})
    mig = root / "db" / "postgres" / "migrations"
    mismatches, _ = doctor._checksum_drift({99: "c" * 64}, mig)
    assert mismatches == []


def test_checksum_check_fails_on_mismatch(doctor, monkeypatch, tmp_path):
    root = _migrations(tmp_path, {"010_x.sql": "SELECT 1;"})
    monkeypatch.setattr(doctor.shutil, "which", lambda _: "/usr/bin/psql")
    monkeypatch.setattr(doctor, "_query_applied_checksums", lambda _: {10: "d" * 64})
    result = doctor.check_migration_checksum_drift("postgresql://x/y", root)
    assert result.status == doctor.Status.FAIL
    # The remedy must not be "edit the checksum to match" — that would launder
    # the drift into agreement while leaving the deployed schema wrong.
    assert "Do NOT edit the checksum" in result.detail
    assert "NEW forward migration" in result.detail


def test_checksum_check_passes_with_unverifiable_note(doctor, monkeypatch, tmp_path):
    root = _migrations(tmp_path, {"010_x.sql": "SELECT 1;"})
    monkeypatch.setattr(doctor.shutil, "which", lambda _: "/usr/bin/psql")
    monkeypatch.setattr(doctor, "_query_applied_checksums", lambda _: {10: None})
    result = doctor.check_migration_checksum_drift("postgresql://x/y", root)
    assert result.status == doctor.Status.PASS
    assert "unverifiable" in result.message
    assert "never back-fill" in result.detail


def test_checksum_check_skips_before_migration_062(doctor, monkeypatch, tmp_path):
    """A DB without the column is pre-062, not broken."""
    root = _migrations(tmp_path, {"010_x.sql": "SELECT 1;"})
    monkeypatch.setattr(doctor.shutil, "which", lambda _: "/usr/bin/psql")
    monkeypatch.setattr(doctor, "_query_applied_checksums", lambda _: {})
    result = doctor.check_migration_checksum_drift("postgresql://x/y", root)
    assert result.status == doctor.Status.SKIP


# --- schema_attestation -----------------------------------------------------
# The federation primitive: two principals compare digests computed over their
# own registries. No shared root, no central registry, neither answer
# authoritative. The property that must hold is that coverage travels WITH the
# digest — equal digests over unverifiable rows are a weak claim, and callers
# have to be able to tell.

def test_attestation_digest_is_stable(doctor):
    a = doctor.schema_attestation({1: "x", 2: "y"}, {1: "a" * 64, 2: "b" * 64})
    b = doctor.schema_attestation({2: "y", 1: "x"}, {2: "b" * 64, 1: "a" * 64})
    assert a["digest"] == b["digest"], "digest must not depend on dict order"


def test_attestation_digest_differs_on_content_not_just_name(doctor):
    """Same versions, same names, different SQL — must NOT attest as equal."""
    peer_a = doctor.schema_attestation({1: "x"}, {1: "a" * 64})
    peer_b = doctor.schema_attestation({1: "x"}, {1: "b" * 64})
    assert peer_a["digest"] != peer_b["digest"]


def test_attestation_marks_partial_coverage(doctor):
    partial = doctor.schema_attestation({1: "x", 2: "y"}, {1: "a" * 64, 2: None})
    assert partial["fully_anchored"] is False
    assert partial["verified"] == 1
    assert partial["unverifiable"] == 1


def test_attestation_full_coverage_is_marked(doctor):
    full = doctor.schema_attestation({1: "x"}, {1: "a" * 64})
    assert full["fully_anchored"] is True
    assert full["unverifiable"] == 0


def test_attestation_empty_registry_is_not_fully_anchored(doctor):
    """An empty DB must not read as 'fully verified' — it has verified nothing."""
    empty = doctor.schema_attestation({}, {})
    assert empty["fully_anchored"] is False


def test_checksum_query_raises_on_real_failure(doctor, monkeypatch):
    """A dropped connection must NOT look like 'pre-062, nothing to verify'.

    Both states would otherwise return {}, and every caller reads {} as "no
    content anchoring here" — so an unreachable DB would silently disarm the
    drift guard and report clean.
    """
    class _Proc:
        returncode = 1
        stdout = ""
        stderr = "could not connect to server: Connection refused"

    monkeypatch.setattr(doctor.subprocess, "run", lambda *a, **k: _Proc())
    with pytest.raises(RuntimeError):
        doctor._query_applied_checksums("postgresql://x/y")


def test_checksum_query_returns_empty_only_for_missing_column(doctor, monkeypatch):
    class _Proc:
        returncode = 1
        stdout = ""
        stderr = 'ERROR:  column "checksum" does not exist'

    monkeypatch.setattr(doctor.subprocess, "run", lambda *a, **k: _Proc())
    assert doctor._query_applied_checksums("postgresql://x/y") == {}


def test_checksum_check_fails_loudly_when_state_unknown(doctor, monkeypatch, tmp_path):
    """'Could not check' must render as FAIL, never as SKIP or PASS."""
    root = _migrations(tmp_path, {"010_x.sql": "SELECT 1;"})
    monkeypatch.setattr(doctor.shutil, "which", lambda _: "/usr/bin/psql")

    def _boom(_):
        raise RuntimeError("connection refused")

    monkeypatch.setattr(doctor, "_query_applied_checksums", _boom)
    result = doctor.check_migration_checksum_drift("postgresql://x/y", root)
    assert result.status == doctor.Status.FAIL
    assert "UNKNOWN" in result.message


# ---------------------------------------------------------------------------
# resident_checkin_stale — event-driven exemption
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _no_live_residents_probe(monkeypatch, doctor):
    """Keep the resident checks hermetic.

    `check_resident_checkin_stale` asks the running server which residents are
    event-driven. Left unpatched, a unit test makes a real call to
    127.0.0.1:8767 and behaves differently depending on whether a server
    happens to be up on the developer's machine — passing locally, exercising a
    different path in CI. Default to the fail-open answer; the tests that care
    override it.
    """
    # Stash the real function first: the tests that exercise IT must not get
    # the stub. Two of them expect set() and so passed vacuously against the
    # stub before this was added.
    monkeypatch.setattr(
        doctor, "_event_driven_labels_real", doctor._event_driven_labels, raising=False
    )
    monkeypatch.setattr(doctor, "_event_driven_labels", lambda *a, **k: set())


class TestEventDrivenExemption:
    """An event-driven resident has no cadence to be stale against.

    Measured 2026-08-15: `/v1/residents` reported Watcher event_driven, healthy,
    110s silent against a 48h threshold, while this check warned it had been
    silent 98min — two surfaces disagreeing about one agent at one instant.
    """

    def _sql(self, doctor, monkeypatch) -> str:
        captured = {}

        def capture(db_url, sql):
            captured["sql"] = sql
            return ("0", "0", "")

        monkeypatch.setattr(doctor, "_psql_row", capture)
        doctor.check_resident_checkin_stale("postgresql://x/y")
        return captured["sql"]

    def test_event_driven_label_is_excluded_from_the_stale_predicate(self, doctor, monkeypatch):
        """Asserted at the SQL level because the gate IS the SQL — a mocked row
        count would pass whether or not the predicate survived an edit."""
        monkeypatch.setattr(doctor, "_event_driven_labels", lambda *a, **k: {"Watcher"})
        assert "AND label NOT IN ('Watcher')" in self._sql(doctor, monkeypatch)

    def test_timer_residents_are_still_judged(self, doctor, monkeypatch):
        """The founding incident — Sentinel silent 24h, 2026-07-29 — must still
        fire. An exemption that quietly widened to every resident would remove
        the only check built to catch a resident hiding behind healthy peers."""
        monkeypatch.setattr(doctor, "_event_driven_labels", lambda *a, **k: {"Watcher"})
        sql = self._sql(doctor, monkeypatch)
        assert "'Sentinel'" not in sql
        # The envelope predicate itself is untouched.
        assert "greatest(med_gap * 6, p95_gap * 2, 1800)" in sql

    def test_no_exemption_clause_when_server_reports_none(self, doctor, monkeypatch):
        monkeypatch.setattr(doctor, "_event_driven_labels", lambda *a, **k: set())
        assert "NOT IN (" not in self._sql(doctor, monkeypatch)

    def test_labels_are_quoted_against_injection(self, doctor, monkeypatch):
        """Labels arrive over HTTP and are interpolated into SQL."""
        monkeypatch.setattr(
            doctor, "_event_driven_labels", lambda *a, **k: {"O'Brien"}
        )
        assert "'O''Brien'" in self._sql(doctor, monkeypatch)

    def test_exemption_is_stated_in_the_message(self, doctor, monkeypatch):
        """A silent exemption is how a check quietly stops covering something."""
        monkeypatch.setattr(doctor, "_event_driven_labels", lambda *a, **k: {"Watcher"})
        monkeypatch.setattr(doctor, "_psql_row", lambda *a: ("5", "0", ""))
        result = doctor.check_resident_checkin_stale("postgresql://x/y")
        assert result.status is doctor.Status.PASS
        assert "1 event-driven, exempt: Watcher" in result.message


class TestEventDrivenLabelsFailsOpen:
    """A doctor that goes quiet because the server it monitors is unreachable
    would be the worst possible failure mode for this check."""

    def test_unreachable_server_yields_no_exemption(self, doctor, monkeypatch):
        def boom(*a, **k):
            raise OSError("connection refused")

        monkeypatch.setattr(doctor.urllib.request, "urlopen", boom)
        assert doctor._event_driven_labels_real() == set()

    def test_malformed_payload_yields_no_exemption(self, doctor, monkeypatch):
        class FakeResp:
            status = 200

            def read(self):
                return b"not json"

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        monkeypatch.setattr(doctor.urllib.request, "urlopen", lambda *a, **k: FakeResp())
        assert doctor._event_driven_labels_real() == set()

    def test_only_event_driven_true_is_collected(self, doctor, monkeypatch):
        payload = {
            "residents": [
                {"label": "Watcher", "event_driven": True},
                {"label": "Sentinel", "event_driven": False},
                {"label": "Vigil"},
            ]
        }

        class FakeResp:
            status = 200

            def read(self):
                return json.dumps(payload).encode()

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        monkeypatch.setattr(doctor.urllib.request, "urlopen", lambda *a, **k: FakeResp())
        assert doctor._event_driven_labels_real() == {"Watcher"}


# ---------------------------------------------------------------------------
# check_class_anchors_fresh
#
# Before 2026-08-19 this check iterated DELTA_NORM_MAX_BY_CLASS alone while its
# docstring claimed to cover HEALTHY_OPERATING_POINT_BY_CLASS too, and it had no
# floor on `age`. The tests below pin the three states it used to swallow:
# future-dated (passed forever), unparseable (silently skipped), and the two
# tables desyncing (invisible). The tables are co-generated by one
# calibrate_class_conditional.py run, which is what lets one date describe both.
# ---------------------------------------------------------------------------

from types import SimpleNamespace  # noqa: E402


def _anchor(measured_on: str, provenance: str = "measured"):
    return SimpleNamespace(provenance=provenance, measured_on=measured_on)


@pytest.fixture
def anchor_tables(monkeypatch):
    """Patch both anchor tables; yields a setter taking (delta, healthy_keys)."""
    import config.governance_config as gc

    def _set(delta: dict, healthy_keys=None):
        keys = delta.keys() if healthy_keys is None else healthy_keys
        monkeypatch.setattr(gc, "DELTA_NORM_MAX_BY_CLASS", delta, raising=True)
        monkeypatch.setattr(
            gc, "HEALTHY_OPERATING_POINT_BY_CLASS",
            {k: (0.7, 0.7, 0.2) for k in keys}, raising=True,
        )
    return _set


def _today_minus(days: int) -> str:
    from datetime import datetime, timedelta, timezone
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")


def test_class_anchors_fresh_passes_when_all_recent(doctor, anchor_tables):
    anchor_tables({"embodied": _anchor(_today_minus(10))})
    r = doctor.check_class_anchors_fresh(REPO_ROOT)
    assert r.status is doctor.Status.PASS
    assert "both tables" in r.message


def test_class_anchors_fresh_warns_when_stale(doctor, anchor_tables):
    anchor_tables({"default": _anchor(_today_minus(123))})
    r = doctor.check_class_anchors_fresh(REPO_ROOT)
    assert r.status is doctor.Status.WARN
    assert "stale" in r.message
    # Remediation must not be a bare command: regenerating drops sub-n-min
    # classes, which for `default` is a deletion rather than a refresh.
    assert "deletion" in r.detail


def test_class_anchors_fresh_flags_future_dated(doctor, anchor_tables):
    """A future date used to satisfy `age > stale_days` forever, reading as fresh."""
    anchor_tables({"embodied": _anchor(_today_minus(-400))})
    r = doctor.check_class_anchors_fresh(REPO_ROOT)
    assert r.status is doctor.Status.WARN
    assert "future-dated" in r.detail


def test_class_anchors_fresh_flags_unparseable_date(doctor, anchor_tables):
    anchor_tables({"embodied": _anchor("27-06-2026")})
    r = doctor.check_class_anchors_fresh(REPO_ROOT)
    assert r.status is doctor.Status.WARN
    assert "undated/unparseable" in r.detail


def test_class_anchors_fresh_flags_table_divergence(doctor, anchor_tables):
    """Co-generation invariant: a key in one table and not the other means one
    was hand-edited, so the shared date no longer describes both."""
    anchor_tables({"embodied": _anchor(_today_minus(5))},
                  healthy_keys=["embodied", "resident_persistent"])
    r = doctor.check_class_anchors_fresh(REPO_ROOT)
    assert r.status is doctor.Status.WARN
    assert "diverged" in r.message
    assert "resident_persistent" in r.detail


def test_class_anchors_fresh_ignores_non_measured_provenance(doctor, anchor_tables):
    anchor_tables({"embodied": _anchor(_today_minus(900), provenance="alias")})
    r = doctor.check_class_anchors_fresh(REPO_ROOT)
    assert r.status is doctor.Status.PASS


def test_provisioning_script_it_points_at_actually_exists_and_runs(tmp_path):
    """Assert the FILE, not the filename string, and run it HERMETICALLY.

    Two hazards in the obvious version of this test, both real:

    - Inheriting the ambient environment means an EXISTING anchor short-circuits
      to exit 0 before the dry-run branch is reached, so the test can pass
      without exercising what it claims to. Point UNITARES_DOCTOR_ANCHOR at
      tmp_path so the absent-anchor path is the one under test.
    - If --dry-run ever regresses to the apply path, an ambient run would
      contact the live governance service and WRITE THE REAL ANCHOR — a test
      that mints a fleet identity. The tmp anchor plus an unroutable URL make
      that impossible rather than unlikely.

    Asserts on OUTPUT, not just exit status: exit 0 is what a short-circuit and
    a real dry run have in common.
    """
    import subprocess
    root = Path(__file__).resolve().parents[1]
    script = root / "scripts" / "ops" / "provision_doctor_identity.py"
    assert script.exists(), "guidance points at a script that does not exist"

    env = dict(os.environ)
    env["UNITARES_DOCTOR_ANCHOR"] = str(tmp_path / "doctor.json")
    env["UNITARES_GOV_URL"] = "http://127.0.0.1:9"  # discard port; nothing listens
    env.pop("UNITARES_HTTP_API_TOKEN", None)

    r = subprocess.run([sys.executable, str(script), "--dry-run"],
                       capture_output=True, text=True, timeout=60, env=env)
    assert r.returncode == 0, (
        f"the documented first step fails: {(r.stderr or r.stdout).strip()[:200]}"
    )
    assert "Dry run" in r.stdout, (
        "exited 0 without reaching the dry-run branch — a short-circuit and a "
        f"real dry run are indistinguishable by exit code alone. stdout={r.stdout!r}"
    )
    assert not (tmp_path / "doctor.json").exists(), (
        "--dry-run wrote an anchor; it must change nothing"
    )


# --- cold_start_pause_canary -------------------------------------------------
# The point of this check is that a zero must be earned. Each branch is pinned
# so a later refactor cannot quietly turn "nothing observed" into "all clear".


def test_cold_start_canary_warns_when_a_cold_start_pause_fires(doctor, monkeypatch):
    monkeypatch.setattr(doctor, "_psql_row", lambda *a, **k: ["340", "3", "0"])
    result = doctor.check_cold_start_pause_canary("postgresql:///x")
    assert result.status is doctor.Status.WARN
    assert "3 phi_cold_start pause(s)" in result.message
    # Deployment is the first thing to rule out: merged is not deployed.
    assert "DEPLOYED" in result.message


def test_cold_start_canary_skips_when_no_cold_starts_happened(doctor, monkeypatch):
    """An empty population must never read as a clean bill of health."""
    monkeypatch.setattr(doctor, "_psql_row", lambda *a, **k: ["0", "0", "0"])
    result = doctor.check_cold_start_pause_canary("postgresql:///x")
    assert result.status is doctor.Status.SKIP
    assert result.status is not doctor.Status.PASS
    assert "nothing to observe" in result.message


def test_cold_start_canary_passes_only_with_a_live_denominator(doctor, monkeypatch):
    monkeypatch.setattr(doctor, "_psql_row", lambda *a, **k: ["340", "0", "0"])
    result = doctor.check_cold_start_pause_canary("postgresql:///x")
    assert result.status is doctor.Status.PASS
    assert "0 pauses across 340 cold-start decisions" in result.message


def test_cold_start_canary_does_not_warn_on_pre_extension_authored_pauses(doctor, monkeypatch):
    """An authored pause from a row that predates the guard's extension to
    authored reports (or a deployment with it off) is not a guard failure. It
    is still named, so it is never silently dropped."""
    monkeypatch.setattr(doctor, "_psql_row", lambda *a, **k: ["367", "0", "1"])
    result = doctor.check_cold_start_pause_canary("postgresql:///x")
    assert result.status is doctor.Status.PASS
    assert "1 agent-authored cold-start pause(s) not counted" in result.message
    assert "predate the guard's extension" in result.message


def test_cold_start_canary_warns_on_non_authored_even_beside_authored(doctor, monkeypatch):
    monkeypatch.setattr(doctor, "_psql_row", lambda *a, **k: ["367", "2", "1"])
    result = doctor.check_cold_start_pause_canary("postgresql:///x")
    assert result.status is doctor.Status.WARN
    assert "2 phi_cold_start pause(s)" in result.message
    assert "1 agent-authored" in result.message


def _canary_sql(doctor, monkeypatch):
    seen = {}
    monkeypatch.setattr(doctor, "_psql_row",
                        lambda url, sql, *a, **k: seen.setdefault("sql", sql) and None)
    doctor.check_cold_start_pause_canary("postgresql:///x")
    return seen["sql"]


@pytest.mark.parametrize(
    ("eclass", "action", "gate", "expected"),
    [
        # (decisions, counted, uncounted)
        # non-authored, risk-routed: the guard should have deferred it
        ("substrate_interpretation", "pause", {"include_authored": True}, (1, 1, 0)),
        # non-authored, no gate (pre-guard row or non-risk stop): counted
        ("substrate_interpretation", "pause", None, (1, 1, 0)),
        # authored, extended guard evaluated it and still paused: a failure
        ("agent_report", "pause", {"include_authored": True}, (1, 1, 0)),
        # authored, evaluated before the extension (key absent): uncounted
        ("agent_report", "pause", {"applied": False}, (0, 0, 1)),
        # authored, extension switched off: uncounted, and not observed
        ("agent_report", "pause", {"include_authored": False}, (0, 0, 1)),
        # authored, not risk-routed (no gate): an independent stop, counted
        ("agent_report", "pause", None, (1, 1, 0)),
        # no recorded class, gate present (guard failed closed): counts
        (None, "pause", {"applied": False}, (1, 1, 0)),
        (None, "pause", {"include_authored": False}, (1, 1, 0)),
        # authored and deferred by the extended guard: observed, no pause
        ("agent_report", "proceed", {"include_authored": True, "applied": True}, (1, 0, 0)),
        # authored cold start that never produced a pause verdict: a cold
        # start that did not pause, counted in the denominator (flag on or off)
        ("agent_report", "proceed", None, (1, 0, 0)),
    ],
)
def test_cold_start_canary_sql_classifies_each_row_shape(
    doctor, monkeypatch, eclass, action, gate, expected
):
    """Run the canary's own SQL over one synthetic row per shape (a VALUES
    CTE in place of core.agent_state), so the populations are checked by
    Postgres semantics rather than by matching SQL text."""
    import json
    import subprocess

    sql = _canary_sql(doctor, monkeypatch)
    policy = {"action": action, "inputs": {"verdict_source": "phi_cold_start"}}
    if gate is not None:
        policy["epistemic_gate"] = gate
    state = {"eisv_telemetry": {"policy_evaluation": policy}}
    if eclass is not None:
        state["epistemic_class"] = eclass
    row = json.dumps(state)
    fake = (
        "WITH core_agent_state AS (SELECT now() AS recorded_at, "
        f"'{row}'::jsonb AS state_json) "
    )
    probe = fake + sql.replace("WITH d AS (", ", d AS (", 1).replace(
        "FROM core.agent_state", "FROM core_agent_state", 1)
    # Same connection the rest of the suite uses (CI runs Postgres as a TCP
    # service container; a bare socket connection would silently skip there).
    from tests.test_db_utils import TEST_DB_URL as dsn
    try:
        out = subprocess.run(["psql", dsn, "-Atc", probe],
                             capture_output=True, text=True, timeout=20)
    except FileNotFoundError:
        pytest.skip("psql not available")
    # Connection-level failures only: a query error ("column ... does not
    # exist") must fail, so the bare "does not exist" is not a marker.
    unreachable = re.compile(
        r'could not connect|connection to server|Connection refused'
        r'|password authentication failed|database "[^"]+" does not exist'
    )
    if out.returncode != 0 and unreachable.search(out.stderr):
        pytest.skip(f"test database not reachable: {out.stderr[:120]}")
    # Anything else (a syntax error in the canary query) must fail, not skip.
    assert out.returncode == 0, out.stderr
    got = tuple(int(x) for x in out.stdout.strip().split("|"))
    assert got == expected


def test_cold_start_canary_skips_an_all_authored_window_under_rollback(doctor, monkeypatch):
    """With the extension off, a window whose only cold starts are authored
    pause verdicts (gated, include_authored false) has no watched decision:
    it must SKIP with those pauses named, not report a clean zero."""
    monkeypatch.setattr(doctor, "_psql_row", lambda *a, **k: ["0", "0", "3"])
    result = doctor.check_cold_start_pause_canary("postgresql:///x")
    assert result.status is doctor.Status.SKIP
    assert "3 agent-authored" in result.message
    # The lead must not deny the decisions the suffix reports.
    assert "no watched phi_cold_start decisions" in result.message

def test_cold_start_canary_skips_when_db_unreachable(doctor, monkeypatch):
    monkeypatch.setattr(doctor, "_psql_row", lambda *a, **k: None)
    assert (
        doctor.check_cold_start_pause_canary("postgresql:///x").status
        is doctor.Status.SKIP
    )


def test_cold_start_canary_is_detection_only(doctor):
    """Invariant 4: a doctor must not anchor the loop on its own re-check."""
    fn = doctor.check_cold_start_pause_canary
    # The docstring names the invariant on purpose; check the code, not the prose.
    tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
    func = tree.body[0]
    if (
        func.body
        and isinstance(func.body[0], ast.Expr)
        and isinstance(func.body[0].value, ast.Constant)
        and isinstance(func.body[0].value.value, str)
    ):
        func.body = func.body[1:]
    body = ast.unparse(func)
    assert "external_signal" not in body
    assert "post_outcome" not in body
    assert "outcome_events" not in body


# ---------------------------------------------------------------------------
# anchor_all_positive_generator
# ---------------------------------------------------------------------------
#
# src/http_routes/sentinel.py states the invariant on _SENTINEL_FINDING_EVENT_TYPES:
# "watch that it still produces DISMISSALS. A family that only ever confirms has
# become the all-positive generator Invariant 4 forbids." Nothing watched it,
# because "watch that" was a comment. Measured live 2026-08-28:
# sentinel_finding 17 confirmed / 0 dismissed since 2026-07-02, against
# watcher_finding 2 / 55 on the same channel.

def _rows(doctor, monkeypatch, rows):
    monkeypatch.setattr(doctor, "_psql_rows", lambda *a, **k: rows)


def test_all_positive_generator_warns_on_a_family_that_never_dismisses(doctor, monkeypatch):
    """The live sentinel_finding shape, with a healthy family alongside it."""
    _rows(doctor, monkeypatch, [
        ["sentinel_finding", "17", "0"],
        ["watcher_finding", "2", "55"],
    ])
    result = doctor.check_anchor_all_positive_generator("postgresql://x/y")
    assert result.status == doctor.Status.WARN
    assert "sentinel_finding: 17 confirmed, 0 dismissed" in result.message
    # The healthy family must not be flagged, and should be named for contrast.
    assert "watcher_finding" not in result.message
    assert "watcher_finding 2/55" in result.detail


def test_all_positive_generator_catches_the_mirror_failure(doctor, monkeypatch):
    """A family that only ever dismisses also cannot disagree with itself."""
    _rows(doctor, monkeypatch, [["some_finding", "0", "31"]])
    result = doctor.check_anchor_all_positive_generator("postgresql://x/y")
    assert result.status == doctor.Status.WARN
    assert "0 confirmed, 31 dismissed" in result.message


def test_all_positive_generator_does_not_fire_on_small_samples(doctor, monkeypatch):
    """Below the floor, 'no dismissals yet' is cadence, not shape — a check that
    cries wolf at n=3 trains operators to ignore it."""
    _rows(doctor, monkeypatch, [["new_finding", "4", "0"]])
    result = doctor.check_anchor_all_positive_generator("postgresql://x/y")
    assert result.status == doctor.Status.SKIP
    assert "n=4" in result.message


def test_all_positive_generator_passes_when_both_verdicts_appear(doctor, monkeypatch):
    _rows(doctor, monkeypatch, [["watcher_finding", "2", "55"]])
    result = doctor.check_anchor_all_positive_generator("postgresql://x/y")
    assert result.status == doctor.Status.PASS
    assert "watcher_finding 2/55" in result.message


def test_all_positive_generator_tells_the_operator_to_rule_out_unreachability(doctor, monkeypatch):
    """'Never disagreed' and 'cannot disagree' are indistinguishable from a row
    count and mean opposite things. The Sentinel CLI arm cannot in fact write a
    dismissal (the outcome types are absent from VALID_OUTCOME_TYPES), so this
    warning must not be read as detector quality."""
    _rows(doctor, monkeypatch, [["sentinel_finding", "17", "0"]])
    result = doctor.check_anchor_all_positive_generator("postgresql://x/y")
    assert "UNREACHABLE" in result.detail
    assert "VALID_OUTCOME_TYPES" in result.detail


def test_all_positive_generator_skips_when_table_unavailable(doctor, monkeypatch):
    _rows(doctor, monkeypatch, None)
    result = doctor.check_anchor_all_positive_generator("postgresql://x/y")
    assert result.status == doctor.Status.SKIP


def test_all_positive_generator_is_registered_as_an_operator_check(doctor, tmp_path):
    names = {c.name: c.mode for c in doctor.build_checks(tmp_path, "postgresql://x/y")}
    assert names.get("anchor_all_positive_generator") == "operator"


# ---------------------------------------------------------------------------
# host_binary_currency — the Homebrew blind spot
# ---------------------------------------------------------------------------
#
# Dependabot covers pip, docker, github-actions and npm. A Homebrew formula has
# no manifest for it to read, so nothing reported cloudflared sitting six months
# stale on 2026.3.0 while check_ipv6_sidecar hardcoded a "cloudflared 2026.3+"
# assumption two lines away. These pin the check that closes that gap.


def _brew_payload(*formulae):
    return json.dumps({"formulae": list(formulae), "casks": []})


def _fake_run(payload, returncode=0, stderr=""):
    import subprocess as _sp

    return _sp.CompletedProcess([], returncode, payload, stderr)


def test_host_binary_currency_warns_on_a_tracked_stale_formula(doctor, monkeypatch):
    """The regression this exists for, with the real observed versions."""
    monkeypatch.setattr(doctor.shutil, "which", lambda _: "/opt/homebrew/bin/brew")
    monkeypatch.setattr(
        doctor.subprocess, "run",
        lambda *a, **k: _fake_run(_brew_payload(
            {"name": "cloudflared", "installed_versions": ["2026.3.0"],
             "current_version": "2026.9.1"},
        )),
    )
    result = doctor.check_host_binary_currency()
    # WARN, never FAIL: currency is a thing to schedule, not a broken deploy.
    assert result.status is doctor.Status.WARN
    assert "2026.3.0" in result.detail and "2026.9.1" in result.detail


def test_host_binary_currency_ignores_formulae_this_deployment_does_not_use(
    doctor, monkeypatch
):
    """An outdated formula that is not ours is not this check's business."""
    monkeypatch.setattr(doctor.shutil, "which", lambda _: "/opt/homebrew/bin/brew")
    monkeypatch.setattr(
        doctor.subprocess, "run",
        lambda *a, **k: _fake_run(_brew_payload(
            {"name": "jq", "installed_versions": ["1.6"], "current_version": "1.7"},
        )),
    )
    assert doctor.check_host_binary_currency().status is doctor.Status.PASS


def test_host_binary_currency_matches_a_tapped_formula_name(doctor, monkeypatch):
    """brew reports taps as org/tap/formula; the bare name must still match."""
    monkeypatch.setattr(doctor.shutil, "which", lambda _: "/opt/homebrew/bin/brew")
    monkeypatch.setattr(
        doctor.subprocess, "run",
        lambda *a, **k: _fake_run(_brew_payload(
            {"name": "cloudflare/cloudflare/cloudflared",
             "installed_versions": ["2026.3.0"], "current_version": "2026.9.1"},
        )),
    )
    assert doctor.check_host_binary_currency().status is doctor.Status.WARN


def test_host_binary_currency_skips_without_homebrew(doctor, monkeypatch):
    """A Linux or Docker host has no brew; that is not a finding."""
    monkeypatch.setattr(doctor.shutil, "which", lambda _: None)
    result = doctor.check_host_binary_currency()
    assert result.status is doctor.Status.SKIP
    assert "brew" in result.message


def test_host_binary_currency_degrades_rather_than_raising_on_bad_brew_output(
    doctor, monkeypatch
):
    monkeypatch.setattr(doctor.shutil, "which", lambda _: "/opt/homebrew/bin/brew")
    monkeypatch.setattr(
        doctor.subprocess, "run", lambda *a, **k: _fake_run("not json at all")
    )
    assert doctor.check_host_binary_currency().status is doctor.Status.WARN


@pytest.mark.parametrize("stdout", [
    "[]",
    json.dumps({"formulae": None, "casks": []}),
    json.dumps({"formulae": "cloudflared", "casks": []}),
    json.dumps({"formulae": [1, 2, 3], "casks": []}),
    json.dumps({"formulae": [], "casks": "nope"}),
])
def test_host_binary_currency_warns_rather_than_raising_on_valid_json_wrong_shape(
    doctor, monkeypatch, stdout
):
    """Valid JSON that doesn't match the expected `{formulae: [...], casks:
    [...]}` shape must degrade to WARN, not raise inside run_checks (a bare
    `[]`, `formulae` not a list, or non-dict entries all crashed the old
    unconditional payload.get(...) indexing)."""
    monkeypatch.setattr(doctor.shutil, "which", lambda _: "/opt/homebrew/bin/brew")
    monkeypatch.setattr(doctor.subprocess, "run", lambda *a, **k: _fake_run(stdout))
    assert doctor.check_host_binary_currency().status is doctor.Status.WARN


def test_host_binary_currency_tolerates_a_missing_casks_key(doctor, monkeypatch):
    """A `formulae`-only payload (no `casks` key at all) is a normal shape,
    not a schema mismatch -- only an explicit wrong-typed value should WARN."""
    monkeypatch.setattr(doctor.shutil, "which", lambda _: "/opt/homebrew/bin/brew")
    monkeypatch.setattr(
        doctor.subprocess, "run",
        lambda *a, **k: _fake_run(json.dumps({"formulae": []})),
    )
    assert doctor.check_host_binary_currency().status is doctor.Status.PASS


@pytest.mark.parametrize("installed_versions", [None, "2026.3.0", {"version": "2026.3.0"}])
def test_host_binary_currency_warns_on_wrong_typed_installed_versions(
    doctor, monkeypatch, installed_versions
):
    """A malformed tracked entry must not raise while formatting its version."""
    monkeypatch.setattr(doctor.shutil, "which", lambda _: "/opt/homebrew/bin/brew")
    monkeypatch.setattr(
        doctor.subprocess,
        "run",
        lambda *a, **k: _fake_run(_brew_payload({
            "name": "cloudflared",
            "installed_versions": installed_versions,
            "current_version": "2026.9.1",
        })),
    )
    result = doctor.check_host_binary_currency()
    assert result.status is doctor.Status.WARN
    assert "unexpected JSON shape" in result.message


def test_host_binary_currency_warns_on_json_integer_over_decoder_limit(
    doctor, monkeypatch
):
    """json.loads raises ValueError, not JSONDecodeError, on huge integers."""
    monkeypatch.setattr(doctor.shutil, "which", lambda _: "/opt/homebrew/bin/brew")
    stdout = '{"formulae": [9' + ('9' * 5000) + '], "casks": []}'
    monkeypatch.setattr(doctor.subprocess, "run", lambda *a, **k: _fake_run(stdout))
    assert doctor.check_host_binary_currency().status is doctor.Status.WARN


def test_host_binary_currency_disables_brew_auto_update(doctor, monkeypatch):
    """brew classifies `outdated` as an auto-update command: without
    HOMEBREW_NO_AUTO_UPDATE=1 forced into the subprocess env, brew's own
    preflight silently runs `brew update --auto-update` first -- network
    access and cache mutation from what this check advertises as read-only."""
    monkeypatch.setattr(doctor.shutil, "which", lambda _: "/opt/homebrew/bin/brew")
    monkeypatch.setenv("HOMEBREW_NO_AUTO_UPDATE", "0")
    captured = {}

    def _capture_run(*args, **kwargs):
        captured["env"] = kwargs.get("env")
        return _fake_run(_brew_payload())

    monkeypatch.setattr(doctor.subprocess, "run", _capture_run)
    doctor.check_host_binary_currency()

    assert captured["env"] is not None
    assert captured["env"].get("HOMEBREW_NO_AUTO_UPDATE") == "1"


def test_host_binary_currency_strips_the_force_api_update_escape_hatch(doctor, monkeypatch):
    """HOMEBREW_FORCE_API_AUTO_UPDATE forces a formula/cask API refresh in
    Homebrew::API.fetch_api_files! regardless of HOMEBREW_NO_AUTO_UPDATE --
    a caller or launch environment carrying it would still make this
    supposedly read-only check fetch and rewrite API cache state. It must
    be removed from the subprocess env entirely, not merely overridden."""
    monkeypatch.setattr(doctor.shutil, "which", lambda _: "/opt/homebrew/bin/brew")
    monkeypatch.setenv("HOMEBREW_FORCE_API_AUTO_UPDATE", "1")
    captured = {}

    def _capture_run(*args, **kwargs):
        captured["env"] = kwargs.get("env")
        return _fake_run(_brew_payload())

    monkeypatch.setattr(doctor.subprocess, "run", _capture_run)
    doctor.check_host_binary_currency()

    assert captured["env"] is not None
    assert "HOMEBREW_FORCE_API_AUTO_UPDATE" not in captured["env"]


def test_host_binary_currency_tracks_the_tunnel_that_went_stale(doctor):
    """cloudflared must stay in the tracked set — it is the case that
    motivated the check, and dropping it would silently reopen the gap."""
    assert "cloudflared" in doctor.HOST_BINARIES


def test_host_binary_currency_is_registered_as_an_operator_check(doctor, tmp_path):
    names = {c.name: c.mode for c in doctor.build_checks(tmp_path, "postgresql://x/y")}
    assert names.get("host_binary_currency") == "operator"
