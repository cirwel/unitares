"""The `unitares` command: one install, its own database (src/local_install.py)."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading

import pytest

from src import local_install
from src.db import postgres_backend

REPO = Path(__file__).resolve().parents[1]
SQL = REPO / "db" / "postgres"


@pytest.fixture
def answering_server():
    """A throwaway HTTP server whose /health body the test chooses."""
    servers = []

    def start(body: object, status: int = 200) -> int:
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                payload = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return server.server_port

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


@pytest.fixture(autouse=True)
def _no_real_server(monkeypatch):
    """Never find, join or start a server this machine is really running."""
    monkeypatch.setattr(local_install, "DEFAULT_PORT", 1)
    monkeypatch.delenv("UNITARES_LOCAL_PORT", raising=False)


def test_joins_a_server_that_is_already_running_however_it_was_installed(tmp_path, monkeypatch, answering_server):
    port = answering_server({"status": "ok", "server_version": "5.0.0"})
    monkeypatch.setattr(local_install, "DEFAULT_PORT", port)
    assert local_install.running_port(tmp_path) == port


def test_something_else_on_the_port_is_not_mistaken_for_unitares(tmp_path, monkeypatch, answering_server):
    monkeypatch.setattr(local_install, "DEFAULT_PORT", answering_server({"status": "ok"}))
    assert local_install.running_port(tmp_path) is None


def test_a_warming_up_server_is_found_but_not_ready(tmp_path, answering_server):
    port = answering_server({"status": "warming_up", "server_version": "5.0.0"}, status=503)
    (tmp_path / "server.json").write_text(json.dumps({"port": port, "pid": 1}))
    assert local_install.running_port(tmp_path) == port
    assert local_install._ready(port) is False


def test_a_stale_record_is_ignored(tmp_path):
    (tmp_path / "server.json").write_text(json.dumps({"port": 1, "pid": 1}))
    assert local_install.running_port(tmp_path) is None


def test_every_extension_the_schema_asks_for_is_either_carried_or_skipped():
    """A migration that needs a new extension must fail here, not on a user's machine."""
    asked = re.compile(r'^[ \t]*CREATE EXTENSION[^;]*?"?([a-z_-]+)"?\s*(?:WITH[^;]*)?;', re.IGNORECASE | re.MULTILINE)
    files = [p for p in SQL.rglob("*.sql") if p.name != "init-extensions.sql"]
    left = {name for path in files for name in asked.findall(local_install._bundled_sql(path))}
    assert left == {"vector"}


def test_the_server_is_tied_to_its_own_database_and_keeps_the_persons_settings(monkeypatch):
    monkeypatch.setenv("DB_POSTGRES_URL", "postgresql://elsewhere/governance")
    monkeypatch.setenv("REDIS_ENABLED", "1")
    monkeypatch.setenv("UNITARES_CHECKIN_ASSESSOR", "eisv")
    env = local_install.server_environment("postgresql:///unitares?host=/tmp/x")
    assert env["DB_POSTGRES_URL"] == "postgresql:///unitares?host=/tmp/x"
    assert env["REDIS_ENABLED"] == "0"
    assert env["UNITARES_CHECKIN_ASSESSOR"] == "eisv"
    monkeypatch.delenv("UNITARES_CHECKIN_ASSESSOR")
    assert local_install.server_environment("x")["UNITARES_CHECKIN_ASSESSOR"] == "none"


def test_only_the_embedded_database_is_excused_from_the_full_extension_set(monkeypatch):
    monkeypatch.delenv("UNITARES_EMBEDDED_DATABASE", raising=False)
    assert postgres_backend.required_extensions() == postgres_backend.REQUIRED_EXTENSIONS
    monkeypatch.setenv("UNITARES_EMBEDDED_DATABASE", "1")
    assert postgres_backend.required_extensions() == ("vector",)


def test_an_update_replaces_the_program_and_keeps_the_data(tmp_path):
    root = tmp_path / "package"
    for tree in local_install._PROGRAM_TREES:
        (root / tree).mkdir(parents=True)
        (root / tree / "file.txt").write_text("one")
    home = tmp_path / "home"
    first = local_install.install_program(home, root)
    (first / "data" / "kept.txt").write_text("mine")
    assert local_install.install_program(home, root) == first

    (root / "src" / "file.txt").write_text("two")
    second = local_install.install_program(home, root)
    assert second != first and not first.exists()
    assert (second / "src" / "file.txt").read_text() == "two"
    assert (second / "data" / "kept.txt").read_text() == "mine"


def test_an_incomplete_install_says_what_is_missing(tmp_path):
    (tmp_path / "src").mkdir()
    with pytest.raises(local_install.LocalInstallError, match="db/postgres"):
        local_install.install_program(tmp_path / "home", tmp_path)


# --- with the real private database -------------------------------------------


@pytest.fixture
def short_home():
    """A path short enough for a socket address; pytest's tmp_path is not."""
    path = Path(tempfile.mkdtemp(prefix="uni", dir="/tmp"))
    yield path
    shutil.rmtree(path, ignore_errors=True)


@pytest.fixture
def private_database(short_home):
    pgserver = pytest.importorskip("pixeltable_pgserver")
    server = pgserver.get_server(short_home / "database")
    yield server
    server.cleanup()


def test_database_is_created_once_updated_with_a_backup_and_never_replaced(private_database, short_home):
    root = short_home / "sql"
    shutil.copytree(SQL, root)
    newest = max(version for version, _ in local_install._numbered(root / "migrations"))

    local_install.prepare_database(private_database, root, short_home)
    applied = local_install._psql(private_database, "SELECT max(version) FROM core.schema_migrations;")
    assert int(applied) == newest
    local_install._psql(private_database, "CREATE TABLE public.mine AS SELECT 42 AS answer;")

    local_install.prepare_database(private_database, root, short_home)
    assert not list(short_home.glob("before-update-*.dump"))

    (root / "migrations" / f"{newest + 1:03d}_example.sql").write_text(
        "CREATE TABLE public.added_later (id int);\n"
        f"INSERT INTO core.schema_migrations (version, name) VALUES ({newest + 1}, 'example');\n"
    )
    local_install.prepare_database(private_database, root, short_home)
    assert local_install._psql(private_database, "SELECT to_regclass('public.added_later') IS NOT NULL;") == "t"
    assert local_install._psql(private_database, "SELECT answer FROM public.mine;") == "42"
    assert len(list(short_home.glob("before-update-*.dump"))) == 1


def test_trial_findings_come_across_once_with_their_history(private_database, short_home):
    from src.trial_mcp import TrialSessionState, TrialStore

    trial = short_home / "trial.sqlite3"
    assert local_install.bring_trial_findings(private_database, trial) == 0  # Never used the trial.
    store = TrialStore(trial)
    agent = TrialSessionState()
    tricky = """It's a "port" clash; $$ :name \\echo ✓\n\\q"""
    old = store.store_finding(agent, {"summary": "Login test is flaky", "details": tricky, "tags": ["ci", "login"]})
    new = store.store_finding(agent, {
        "summary": "Login test shares a port", "discovery_type": "bug_found", "severity": "high",
        "supersedes": old["discovery_id"],
    })
    done = store.store_finding(agent, {"summary": "Docs typo"})
    store.update_finding(agent, {
        "discovery_id": done["discovery_id"], "status": "resolved", "closure_class": "fix_verified",
    })
    before = store._conn.execute("SELECT * FROM trial_discoveries ORDER BY id").fetchall()

    local_install.prepare_database(private_database, SQL, short_home)
    # The trial may still be open in an agent while this runs.
    assert local_install.bring_trial_findings(private_database, trial) == 3
    assert local_install.bring_trial_findings(private_database, trial) == 0

    rows = json.loads(local_install._psql(private_database, """
        SELECT json_agg(json_build_object('id', id, 'who', agent_id, 'details', details, 'tags', tags, 'status', status,
               'severity', severity, 'closure', closure_class, 'at', created_at) ORDER BY id) FROM knowledge.discoveries;
    """))
    by_id = {row["id"]: row for row in rows}
    assert set(by_id) == {old["discovery_id"], new["discovery_id"], done["discovery_id"]}
    assert by_id[old["discovery_id"]]["details"] == tricky
    assert sorted(by_id[old["discovery_id"]]["tags"]) == ["ci", "login"]
    assert by_id[old["discovery_id"]]["status"] == "superseded"
    assert by_id[new["discovery_id"]]["severity"] == "high"
    assert by_id[done["discovery_id"]]["closure"] == "fix_verified"
    assert {row["who"] for row in rows} == {before[0]["agent_uuid"]}
    link = local_install._psql(private_database, "SELECT src_id || '>' || dst_id FROM knowledge.discovery_edges;")
    assert link == f"{new['discovery_id']}>{old['discovery_id']}"
    assert [tuple(r) for r in store._conn.execute("SELECT * FROM trial_discoveries ORDER BY id")] == [tuple(r) for r in before]
    store.close()


def test_an_unfamiliar_database_is_left_alone(private_database, short_home):
    local_install._psql(private_database, 'CREATE DATABASE "unitares";', database="postgres")
    local_install._psql(private_database, "CREATE TABLE public.theirs AS SELECT 1 AS x;")
    with pytest.raises(local_install.LocalInstallError, match="Nothing was changed"):
        local_install.prepare_database(private_database, SQL, short_home)
    assert local_install._psql(private_database, "SELECT x FROM public.theirs;") == "1"


@pytest.mark.asyncio
async def test_two_agents_share_one_server_from_nothing(short_home):
    pytest.importorskip("pixeltable_pgserver")
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    with __import__("socket").socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    env = {
        "PATH": os.environ["PATH"], "HOME": str(short_home),
        "UNITARES_LOCAL_HOME": str(short_home / "s"), "UNITARES_LOCAL_PORT": str(port),
    }
    command = [sys.executable, "-m", "src.local_install"]
    params = StdioServerParameters(command=command[0], args=command[1:], env=env, cwd=str(REPO))

    async def call(session, name, arguments):
        return json.loads((await session.call_tool(name, arguments)).content[0].text)

    try:
        async with stdio_client(params) as (r1, w1), ClientSession(r1, w1) as first:
            await first.initialize()
            async with stdio_client(params) as (r2, w2), ClientSession(r2, w2) as second:
                await second.initialize()
                session_id = (await call(first, "start_session", {"force_new": True}))["client_session_id"]
                saved = await call(first, "store_finding", {
                    "summary": "The login test shares a port", "discovery_type": "bug_found",
                    "client_session_id": session_id,
                })
                assert saved["success"] is True
                found = await call(second, "search_shared_memory", {"query": "login test port"})
                assert "shares a port" in json.dumps(found)
        status = subprocess.run([*command, "status"], env=env, cwd=REPO, text=True, capture_output=True)
        assert status.returncode == 0 and f":{port}/dashboard" in status.stdout
    finally:
        stopped = subprocess.run([*command, "stop"], env=env, cwd=REPO, text=True, capture_output=True)
    assert "Your data is kept" in stopped.stdout, stopped.stdout + stopped.stderr
