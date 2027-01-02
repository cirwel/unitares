"""The `unitares` command: one install, its own database (src/local_install.py)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import types
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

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


@pytest.mark.parametrize("body", [{"status": "ok"}, {"status": "ok", "version": "1.0"}, ["ok"], "ok"])
def test_something_else_on_the_port_is_not_mistaken_for_unitares(tmp_path, monkeypatch, answering_server, body):
    monkeypatch.setattr(local_install, "DEFAULT_PORT", answering_server(body))
    assert local_install.running_port(tmp_path) is None


def test_an_empty_port_setting_means_unset_and_a_wrong_one_says_so(tmp_path, monkeypatch, answering_server):
    port = answering_server(READY)
    monkeypatch.setattr(local_install, "DEFAULT_PORT", port)
    monkeypatch.setenv("UNITARES_LOCAL_PORT", "")
    assert local_install.running_port(tmp_path) == port
    monkeypatch.setenv("UNITARES_LOCAL_PORT", "eighty")
    with pytest.raises(local_install.LocalInstallError, match="must be a port number"):
        local_install.running_port(tmp_path)


def test_status_does_not_claim_a_server_installed_another_way(tmp_path, monkeypatch, capsys, answering_server):
    port = answering_server(READY)
    monkeypatch.setattr(local_install, "DEFAULT_PORT", port)
    (tmp_path / "server.json").write_text(json.dumps({"port": port}))  # Left by a crash.
    assert local_install._show_status(tmp_path) == 0
    assert "Installed another way" in capsys.readouterr().out
    with local_install._only_server(tmp_path):
        assert local_install._show_status(tmp_path) == 0
    assert f"Your data: {tmp_path}" in capsys.readouterr().out


@pytest.mark.parametrize("name", ["UNITARES_MCP_BEARER_TOKEN", "UNITARES_STDIO_PROXY_HTTP_BEARER_TOKEN"])
def test_a_token_for_an_existing_server_is_sent(monkeypatch, name):
    for other in ("UNITARES_MCP_BEARER_TOKEN", "UNITARES_STDIO_PROXY_HTTP_BEARER_TOKEN"):
        monkeypatch.delenv(other, raising=False)
    assert local_install._authorization() == {}
    monkeypatch.setenv(name, "abc")
    assert local_install._authorization() == {"Authorization": "Bearer abc"}


def test_a_relative_home_means_the_callers_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("UNITARES_LOCAL_HOME", "mine")
    assert local_install.server_home() == tmp_path.resolve() / "mine"
    monkeypatch.delenv("UNITARES_LOCAL_HOME")
    monkeypatch.setenv("XDG_DATA_HOME", "data")
    assert local_install.server_home() == tmp_path.resolve() / "data" / "unitares" / "server"


def test_stop_never_signals_a_process_a_crashed_server_left_on_record(tmp_path, monkeypatch, capsys):
    """After a crash the old pid may belong to anything."""
    (tmp_path / "server.lock").write_text(str(os.getpid()))
    (tmp_path / "server.json").write_text(json.dumps({"port": 1, "pid": os.getpid()}))
    monkeypatch.setattr(local_install.os, "kill", lambda *a: pytest.fail("signalled a stranger"))
    assert local_install._stop(tmp_path) == 1
    assert "nothing to stop" in capsys.readouterr().out


def test_the_lock_names_its_holder_only_while_it_is_held(tmp_path):
    with local_install._only_server(tmp_path) as mine:
        assert mine is True
        assert local_install._server_pid(tmp_path) == os.getpid()
        with local_install._only_server(tmp_path) as second:
            assert second is False
        assert local_install._server_pid(tmp_path) == os.getpid()
    assert local_install._server_pid(tmp_path) is None


READY = {"status": "ok", "version": "5.0.0", "onboarding": {}, "transports": {}}


def test_a_warming_up_server_is_found_but_not_ready(tmp_path, answering_server):
    port = answering_server({"status": "warming_up", "server_version": "5.0.0"}, status=503)
    (tmp_path / "server.json").write_text(json.dumps({"port": port}))
    with local_install._only_server(tmp_path):
        assert local_install.running_port(tmp_path) == port
    assert local_install._ready(port) is False


def test_a_stale_record_is_ignored(tmp_path, answering_server):
    (tmp_path / "server.json").write_text(json.dumps({"port": answering_server(READY)}))
    assert local_install.running_port(tmp_path) is None  # Nobody holds the lock.


def test_a_named_port_joins_the_server_there_instead_of_starting_a_second_store(
    tmp_path, monkeypatch, answering_server
):
    port = answering_server(READY)
    monkeypatch.setenv("UNITARES_LOCAL_PORT", str(port))
    assert local_install.running_port(tmp_path) == port


def test_a_named_port_is_used_or_refused_never_swapped(tmp_path, monkeypatch, answering_server):
    stranger = answering_server({"status": "ok"})
    monkeypatch.setenv("UNITARES_LOCAL_PORT", str(stranger))
    assert local_install.running_port(tmp_path) is None
    with pytest.raises(local_install.LocalInstallError, match=f"port {stranger} is in use"):
        local_install._choose_port()

    own = answering_server(READY)
    (tmp_path / "server.json").write_text(json.dumps({"port": own}))
    with local_install._only_server(tmp_path):
        with pytest.raises(local_install.LocalInstallError, match=f"already running on port {own}, not {stranger}"):
            local_install.running_port(tmp_path)


def test_a_listener_on_every_address_is_not_taken_over(monkeypatch):
    """`docker run -p` and `python -m http.server` listen on 0.0.0.0."""
    with socket.socket() as listener:
        listener.bind(("0.0.0.0", 0))
        listener.listen()
        taken = listener.getsockname()[1]
        monkeypatch.setenv("UNITARES_LOCAL_PORT", str(taken))
        with pytest.raises(local_install.LocalInstallError, match=f"port {taken} is in use"):
            local_install._choose_port()
        monkeypatch.delenv("UNITARES_LOCAL_PORT")
        monkeypatch.setattr(local_install, "DEFAULT_PORT", taken)
        assert local_install._choose_port() != taken


def test_a_stranger_that_stalls_or_hangs_up_is_just_not_unitares():

    for reply in (b"HTTP/1.1 503 Busy\r\nContent-Length: 50\r\n\r\nhalf", b"HTTP/1.1 200 OK\r\nContent-Length: 50\r\n\r\n", b"no"):
        for hang_up in (True, False):
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                listener.listen()
                held = []

                def answer(listener=listener, held=held, reply=reply, hang_up=hang_up):
                    connection, _ = listener.accept()
                    connection.recv(4096)
                    connection.sendall(reply)
                    connection.close() if hang_up else held.append(connection)

                thread = threading.Thread(target=answer, daemon=True)
                thread.start()
                assert local_install._health(listener.getsockname()[1], timeout=0.3) is None
                thread.join(timeout=5)
                for connection in held:
                    connection.close()


class _Started:
    """A `serve` process this agent started, with the exit it will have."""

    def __init__(self, returncode):
        self.returncode = returncode

    def poll(self):
        return self.returncode


def _scripted(monkeypatch, tmp_path, passes, exits):
    """Run ensure_running against a scripted world: one (port, ready, lock held) per pass."""
    world = iter(passes)
    now: dict = {}

    def running_port(home):
        now["port"], now["ready"], now["held"] = next(world)
        return now["port"]

    spawned = []
    monkeypatch.setattr(local_install, "server_home", lambda: tmp_path)
    monkeypatch.setattr(local_install, "running_port", running_port)
    monkeypatch.setattr(local_install, "_ready", lambda port: now["ready"])
    monkeypatch.setattr(local_install, "_server_pid", lambda home: 1 if now["held"] else None)
    monkeypatch.setattr(local_install, "_spawn", lambda home: spawned.append(_Started(exits[len(spawned)])) or spawned[-1])
    monkeypatch.setattr(local_install.time, "sleep", lambda seconds: None)
    return local_install.ensure_running(), len(spawned)


NOBODY, STOPPING, WARMING, UP = (None, False, False), (None, False, True), (7, False, True), (7, True, True)


@pytest.mark.parametrize(("passes", "exits", "starts"), [
    ([UP], [], 0),
    ([WARMING, WARMING, UP], [], 0),
    ([NOBODY, STOPPING, WARMING, UP], [None], 1),
    # The one this agent was waiting for crashed: start another.
    ([WARMING, NOBODY, WARMING, UP], [None], 1),
    # An old server is still closing: wait for it, then start.
    ([STOPPING, STOPPING, NOBODY, WARMING, UP], [None], 1),
    # Ours met a closing server's lock and left; try again once it is gone.
    ([NOBODY, STOPPING, NOBODY, WARMING, UP], [0, None], 2),
])
def test_an_agent_ends_up_on_a_ready_server(monkeypatch, tmp_path, passes, exits, starts):
    assert _scripted(monkeypatch, tmp_path, passes, exits) == (7, starts)


def test_a_server_that_fails_to_start_is_not_retried_forever(monkeypatch, tmp_path):
    (tmp_path / "server.log").write_text("the reason\n")
    with pytest.raises(local_install.LocalInstallError, match="the reason"):
        _scripted(monkeypatch, tmp_path, [NOBODY, NOBODY], [1])


def test_an_agent_that_hangs_up_mid_reply_ends_quietly(answering_server):
    """Several replies are on their way when the agent's end closes."""
    port = answering_server(READY)
    home = Path(tempfile.mkdtemp(prefix="uni", dir="/tmp"))
    try:
        command, env = _command(home, port)
        for _ in range(3):  # Which write meets the closed pipe varies.
            agent = subprocess.Popen(
                command, env=env, cwd=REPO, text=True,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            agent.stdout.close()
            for number in range(1, 9):
                request = json.loads(_initialize()) | {"id": number}
                try:
                    agent.stdin.write(json.dumps(request) + "\n")
                    agent.stdin.flush()
                except BrokenPipeError:
                    break
            _, errors = agent.communicate(timeout=20)
            assert agent.returncode == 0 and "Traceback" not in errors, errors[-1500:]
    finally:
        shutil.rmtree(home, ignore_errors=True)


def test_an_agent_that_goes_away_mid_reply_is_not_a_crash(monkeypatch):
    def leaves(*args):
        raise BaseExceptionGroup("tasks", [ExceptionGroup("writer", [BrokenPipeError()])])

    def breaks(*args):
        raise BaseExceptionGroup("tasks", [BrokenPipeError(), RuntimeError("bug")])

    import anyio

    monkeypatch.setattr(local_install, "ensure_running", lambda: 7)
    monkeypatch.setattr(sys, "stdin", open(os.devnull))
    monkeypatch.setattr(anyio, "run", leaves)
    assert local_install.cli_main([]) == 0
    monkeypatch.setattr(anyio, "run", breaks)
    with pytest.raises(BaseExceptionGroup):
        local_install.cli_main([])


def test_a_stranger_on_the_usual_port_moves_the_server_to_a_free_one(monkeypatch, answering_server):
    stranger = answering_server({"status": "ok"})
    monkeypatch.setattr(local_install, "DEFAULT_PORT", stranger)
    assert local_install._choose_port() not in (stranger, 0)


def _needs(path: Path) -> list[str]:
    """What a schema file would still ask of the private database's extensions."""
    sql = "\n".join(line.split("--")[0] for line in local_install._bundled_sql(path).splitlines())
    return re.findall(
        r"CREATE EXTENSION[^;]*|\bvector\(|\bhnsw\b|\bivfflat\b|vector_\w+_ops|::vector\b|<=>", sql, re.IGNORECASE
    )


@pytest.mark.parametrize("sql", [
    "CREATE EXTENSION IF NOT EXISTS fuzzystrmatch;",
    "CREATE EXTENSION unaccent;",
    'CREATE EXTENSION IF NOT EXISTS "vector_extra";',
    "SELECT embedding <=> '[1]'::vector;",
])
def test_the_extension_check_notices_a_new_need(tmp_path, sql):
    (tmp_path / "new.sql").write_text(sql)
    assert _needs(tmp_path / "new.sql")


def test_the_private_database_needs_no_extension():
    """A migration that needs one must fail here, not on a user's machine.

    pgvector is in the package but crashes the database on x86 Linux without
    AVX-512, so its types and indexes may not reach the private database either.
    """
    skipped = {"init-extensions.sql", "graph_schema.sql", "embeddings_schema.sql", "embeddings_bge_m3_schema.sql"}
    for path in SQL.rglob("*.sql"):
        if path.name in skipped:
            continue
        assert not _needs(path), f"{path.name}: {_needs(path)}"


def test_the_server_is_tied_to_its_own_database_and_keeps_the_persons_settings(monkeypatch):
    monkeypatch.setenv("DB_POSTGRES_URL", "postgresql://elsewhere/governance")
    monkeypatch.setenv("REDIS_ENABLED", "1")
    monkeypatch.setenv("UNITARES_EMBEDDING_MODEL", "bge-m3")
    monkeypatch.setenv("UNITARES_CHECKIN_ASSESSOR", "eisv")
    from_file = {"UNITARES_CHECKIN_ASSESSOR": "none"}
    env = local_install.server_environment("postgresql:///unitares?host=/tmp/x", from_file)
    assert env["DB_POSTGRES_URL"] == "postgresql:///unitares?host=/tmp/x"
    assert env["REDIS_ENABLED"] == "0"
    assert "UNITARES_EMBEDDING_MODEL" not in env
    assert env["UNITARES_CHECKIN_ASSESSOR"] == "eisv"
    monkeypatch.delenv("UNITARES_CHECKIN_ASSESSOR")
    assert local_install.server_environment("x", from_file)["UNITARES_CHECKIN_ASSESSOR"] == "none"


def test_the_settings_file_explains_itself_and_starts_with_the_defaults(tmp_path):
    chosen = local_install.read_settings(tmp_path)
    assert chosen == {
        "UNITARES_FILE_LEASES_ENABLED": "1", "UNITARES_HOST_ADAPTER_ENABLED": "1", "UNITARES_CHECKIN_ASSESSOR": "eisv",
        "UNITARES_EMBEDDING_RUNTIME": "numpy",
    }
    text = local_install.settings_file(tmp_path).read_text(encoding="utf-8")
    assert "unitares stop" in text
    assert "edit leases" in text and "file_claim tool works independently" in text
    # Everything in it is a comment or one of the switches, each explained just above.
    lines = text.splitlines()
    switches = [number for number, line in enumerate(lines) if line and not line.startswith("#")]
    assert [lines[number].split(" = ")[0] for number in switches] == list(local_install._SWITCHES)
    assert all(lines[number - 1].startswith("# ") for number in switches)
    assert local_install.read_settings(tmp_path) == chosen  # What it wrote, it can read.


def test_a_changed_setting_counts_and_the_file_stays_the_persons(tmp_path):
    path = local_install.settings_file(tmp_path)
    path.write_text("# mine\ncheck_in_scores = true\nfile_claims = false\n", encoding="utf-8")
    chosen = local_install.read_settings(tmp_path)
    assert (chosen["UNITARES_CHECKIN_ASSESSOR"], chosen["UNITARES_FILE_LEASES_ENABLED"]) == ("eisv", "0")
    assert chosen["UNITARES_HOST_ADAPTER_ENABLED"] == "1"  # Not in the file: as shipped.
    assert path.read_text(encoding="utf-8") == "# mine\ncheck_in_scores = true\nfile_claims = false\n"


@pytest.mark.parametrize(("text", "says"), [
    ("file_claim = false", "no setting 'file_claim'; the settings are file_claims, other_models"),
    ("file_claims = 0", "file_claims must be true or false"),
    ("file_claims = off", "cannot read"),
])
def test_a_mistake_in_the_settings_is_named_instead_of_ignored(tmp_path, text, says):
    local_install.settings_file(tmp_path).write_text(text, encoding="utf-8")
    with pytest.raises(local_install.LocalInstallError, match=says) as caught:
        local_install.read_settings(tmp_path)
    assert "settings.toml" in str(caught.value)


def test_only_the_embedded_database_is_excused_from_the_full_extension_set(monkeypatch):
    monkeypatch.delenv("UNITARES_EMBEDDED_DATABASE", raising=False)
    assert postgres_backend.required_extensions() == postgres_backend.REQUIRED_EXTENSIONS
    monkeypatch.setenv("UNITARES_EMBEDDED_DATABASE", "1")
    assert postgres_backend.required_extensions() == ()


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

    moved = home.rename(tmp_path / "moved")
    again = local_install.install_program(moved, root)
    assert (again / "data" / "kept.txt").read_text() == "mine"
    assert (again / "data").resolve() == (moved / "data").resolve()


def test_an_incomplete_install_says_what_is_missing(tmp_path):
    (tmp_path / "src").mkdir()
    with pytest.raises(local_install.LocalInstallError, match="db/postgres"):
        local_install.install_program(tmp_path / "home", tmp_path)


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _claim(port: str, holder: int) -> int:
    """Ask for a file as the coding-agent plugin does; return the HTTP status."""
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/v1/lease/acquire", method="POST",
        headers={"Authorization": "Bearer unitares-local-lease-plane", "Content-Type": "application/json"},
        data=json.dumps({"surface_id": "file:///srv/login.py", "holder_agent_uuid": str(uuid.UUID(int=holder)),
                         "holder_class": "process_instance", "holder_kind": "remote_heartbeat", "ttl_s": 30}).encode(),
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as reply:
            return reply.status
    except urllib.error.HTTPError as exc:
        return exc.code


def _command(home: Path, port: int) -> tuple[list[str], dict[str, str]]:
    env = {
        "PATH": os.environ["PATH"], "HOME": str(home),
        "UNITARES_LOCAL_HOME": str(home / "s"), "UNITARES_LOCAL_PORT": str(port),
        "UNITARES_LEASE_PLANE_HTTP_PORT": str(_free_port()),  # Not this machine's own.
    }
    return [sys.executable, "-m", "src.local_install"], env


def _initialize() -> str:
    return json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"},
    }}) + "\n"


def test_a_refused_agent_is_told_and_leaves_no_process_behind(tmp_path):
    class Refuses(BaseHTTPRequestHandler):
        def _send(self, status: int, body: dict) -> None:
            payload = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self):  # noqa: N802
            self._send(200, {"status": "ok", "version": "5.0.0", "onboarding": {}, "transports": {}})

        def do_POST(self):  # noqa: N802
            self._send(401, {"error": "invalid_token"})

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Refuses)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        command, env = _command(tmp_path, server.server_port)
        agent = subprocess.Popen(
            command, env=env, cwd=REPO, text=True,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        agent.stdin.write(_initialize())
        agent.stdin.flush()
        answer = json.loads(agent.stdout.readline())
        assert answer["id"] == 1 and "error" in answer
        # The agent closes. A client that does not kill its servers must not
        # collect one process per session.
        agent.stdin.close()
        agent.wait(timeout=10)
    finally:
        server.shutdown()
        server.server_close()


def test_a_failed_start_is_reported_quickly_to_every_waiting_agent(tmp_path):
    pytest.importorskip("pixeltable_pgserver")
    server_dir = tmp_path / "s"
    server_dir.mkdir(parents=True)
    # Invalid settings fail inside serve() before PostgreSQL starts.
    local_install.settings_file(server_dir).write_text("file_claims = 0\n", encoding="utf-8")
    command, env = _command(tmp_path, 1)
    begin = time.monotonic()
    agents = [
        subprocess.Popen(command, env=env, cwd=REPO, text=True, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
        for _ in range(2)
    ]
    for agent in agents:
        _, errors = agent.communicate(timeout=60)
        assert agent.returncode == 1 and "file_claims must be true or false" in errors
    assert time.monotonic() - begin < 45


@pytest.mark.parametrize("moment", ["install_program", "prepare_database", "_choose_port"])
def test_a_stop_during_startup_is_never_lost(tmp_path, monkeypatch, moment):
    """Whichever step the signal lands in, serve() ends and leaves nothing running."""
    events: list[str] = []

    class Database:
        def get_uri(self, name):
            return name

        def cleanup(self):
            events.append("database stopped")

    class Child:
        def __init__(self, *args, **kwargs):
            self.ended = False

        def poll(self):
            return 0 if self.ended else None

        def terminate(self):
            self.ended = True

        def wait(self, timeout=None):
            assert self.ended, "would wait forever for a server nobody stopped"
            return 0

    handlers = {}
    monkeypatch.setitem(sys.modules, "pixeltable_pgserver", types.SimpleNamespace(get_server=lambda path: Database()))
    monkeypatch.setattr(local_install.signal, "signal", lambda number, handler: handlers.__setitem__(number, handler))
    monkeypatch.setattr(local_install.subprocess, "Popen", Child)
    monkeypatch.setattr(local_install, "server_home", lambda: Path("/tmp") / f"uni-stop-{os.getpid()}")
    monkeypatch.setattr(local_install, "trial_database", lambda: tmp_path / "no-trial.sqlite3")
    steps = {"install_program": tmp_path, "prepare_database": None, "_choose_port": 9}
    for name, result in steps.items():
        def step(*args, _name=name, _result=result):
            if _name == moment:
                handlers[local_install.signal.SIGTERM]()
            return _result
        monkeypatch.setattr(local_install, name, step)
    try:
        assert local_install.serve() == 0
        assert events == ([] if moment == "install_program" else ["database stopped"])
        assert local_install._server_pid(local_install.server_home()) is None
    finally:
        shutil.rmtree(local_install.server_home(), ignore_errors=True)


def test_a_server_never_outlives_its_database(tmp_path, monkeypatch):
    """The disk fills after the server starts and before it is on record."""
    events: list[str] = []

    class Child:
        def __init__(self, *args, **kwargs):
            self.ended = False

        def poll(self):
            return 0 if self.ended else None

        def terminate(self):
            self.ended = True
            events.append("server stopped")

        def wait(self, timeout=None):
            return 0

    def full_disk(*args, **kwargs):
        raise OSError(28, "No space left on device")

    home = Path("/tmp") / f"uni-full-{os.getpid()}"
    database = types.SimpleNamespace(get_uri=lambda name: name, cleanup=lambda: events.append("database stopped"))
    monkeypatch.setitem(sys.modules, "pixeltable_pgserver", types.SimpleNamespace(get_server=lambda path: database))
    monkeypatch.setattr(local_install.signal, "signal", lambda *args: None)
    monkeypatch.setattr(local_install.subprocess, "Popen", Child)
    monkeypatch.setattr(local_install, "server_home", lambda: home)
    monkeypatch.setattr(local_install, "install_program", lambda home: tmp_path)
    monkeypatch.setattr(local_install, "prepare_database", lambda *args: None)
    monkeypatch.setattr(local_install, "trial_database", lambda: tmp_path / "no-trial.sqlite3")
    monkeypatch.setattr(local_install, "_choose_port", lambda: 9)
    monkeypatch.setattr(local_install.json, "dumps", full_disk)
    try:
        with pytest.raises(OSError, match="No space left"):
            local_install.serve()
        assert events == ["server stopped", "database stopped"]
    finally:
        shutil.rmtree(home, ignore_errors=True)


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
    assert local_install._psql(private_database, "SELECT string_agg(extname, ',') FROM pg_extension;") == "plpgsql"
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

    # A step that changed after it ran: later steps assume what really ran.
    recorded = "SELECT count(*) FROM core.schema_migrations WHERE version >= 3 AND checksum IS NULL;"
    assert local_install._psql(private_database, recorded) == "0"
    # Interrupted after a step ran and before its checksum was recorded.
    example = root / "migrations" / f"{newest + 1:03d}_example.sql"
    ran = local_install._checksum(example)
    local_install._psql(private_database, f"UPDATE core.schema_migrations SET checksum = NULL WHERE version = {newest + 1};")
    (short_home / "migrating.json").write_text(json.dumps({"version": newest + 1, "checksum": ran}))
    with open(example, "a") as step:
        step.write("-- edited later\n")
    with pytest.raises(local_install.LocalInstallError, match=f"{newest + 1:03d}_example.sql"):
        local_install.prepare_database(private_database, root, short_home)
    assert len(list(short_home.glob("before-update-*.dump"))) == 1


def test_a_crash_of_the_database_is_explained(short_home):
    (short_home / "log").write_text("LOG:  ready\nLOG:  server process (PID 9) was terminated by signal 4: Illegal instruction\n")
    server = types.SimpleNamespace(pgdata=short_home, get_uri=lambda name: "postgresql://127.0.0.1:1/x?connect_timeout=1")
    pytest.importorskip("pixeltable_pgserver")
    with pytest.raises(local_install.LocalInstallError, match="terminated by signal 4"):
        local_install._psql(server, "SELECT 1;")
def test_trial_findings_come_across_once_with_their_history(private_database, short_home):
    from src.trial_mcp import TrialSessionState, TrialStore

    trial = short_home / "trial.sqlite3"
    assert local_install.bring_trial_findings(private_database, trial) == 0  # Never used the trial.
    store = TrialStore(trial)
    agent = TrialSessionState()
    tricky = """It's a "port" clash; $$ :name \\echo ✓\n\\q and a written \\u0000" too"""
    old = store.store_finding(agent, {"summary": "Login test is flaky", "details": tricky, "tags": ["ci", "login"]})
    new = store.store_finding(agent, {
        "summary": "Login test shares a port", "discovery_type": "bug_found", "severity": "high",
        "supersedes": old["discovery_id"],
    })
    done = store.store_finding(agent, {"summary": "Docs typo"})
    store.update_finding(agent, {
        "discovery_id": done["discovery_id"], "status": "resolved", "closure_class": "fix_verified",
    })
    # A real NUL, which PostgreSQL cannot store, goes; the written one above stays.
    store._conn.execute("UPDATE trial_discoveries SET summary = 'Docs' || char(0) || ' typo' WHERE id = ?", (done["discovery_id"],))
    store._conn.commit()
    before = store._conn.execute("SELECT * FROM trial_discoveries ORDER BY id").fetchall()

    local_install.prepare_database(private_database, SQL, short_home)
    # The trial may still be open in an agent while this runs.
    assert local_install.bring_trial_findings(private_database, trial) == 3
    assert local_install.bring_trial_findings(private_database, trial) == 0
    # A trial session still running resolves one later; the next start brings that over too.
    edited = datetime.now(timezone.utc)
    store._conn.execute("UPDATE trial_discoveries SET status = 'resolved', closure_class = 'fix_verified', "
                        "updated_at = ? WHERE id = ?", (edited.isoformat(), new["discovery_id"]))
    store._conn.commit()
    before = store._conn.execute("SELECT * FROM trial_discoveries ORDER BY id").fetchall()
    assert local_install.bring_trial_findings(private_database, trial) == 0
    resolved = "SELECT status || ' ' || closure_class FROM knowledge.discoveries WHERE id = '{}';"
    assert local_install._psql(private_database, resolved.format(new["discovery_id"])) == "resolved fix_verified"
    # An edit timed before the server stamped that copy, as one made while it ran would be, still counts.
    store._conn.execute("UPDATE trial_discoveries SET details = 'and a note', updated_at = ? WHERE id = ?",
                        ((edited + timedelta(microseconds=1)).isoformat(), new["discovery_id"]))
    store._conn.commit()
    before = store._conn.execute("SELECT * FROM trial_discoveries ORDER BY id").fetchall()
    assert local_install.bring_trial_findings(private_database, trial) == 0
    noted = f"SELECT details FROM knowledge.discoveries WHERE id = '{new['discovery_id']}';"
    assert local_install._psql(private_database, noted) == "and a note"
    # A change made on the server after the trial's last edit is kept.
    local_install._psql(private_database, f"UPDATE knowledge.discoveries SET status = 'open', closure_class = NULL, "
                                          f"resolved_at = NULL, updated_at = now() "
                                          f"WHERE id = '{new['discovery_id']}';")
    # ...even when the trial edits it once more afterwards.
    store._conn.execute("UPDATE trial_discoveries SET details = 'later', updated_at = ? WHERE id = ?",
                        (datetime.now(timezone.utc).isoformat(), new["discovery_id"]))
    store._conn.commit()
    before = store._conn.execute("SELECT * FROM trial_discoveries ORDER BY id").fetchall()
    assert local_install.bring_trial_findings(private_database, trial) == 0
    assert local_install._psql(private_database, f"SELECT status FROM knowledge.discoveries WHERE id = '{new['discovery_id']}';") == "open"
    assert local_install._psql(private_database, noted) == "and a note"

    rows = json.loads(local_install._psql(private_database, """
        SELECT json_agg(json_build_object('id', id, 'summary', summary, 'who', agent_id, 'details', details, 'tags', tags, 'status', status,
               'severity', severity, 'closure', closure_class, 'at', created_at) ORDER BY id) FROM knowledge.discoveries;
    """))
    by_id = {row["id"]: row for row in rows}
    assert set(by_id) == {old["discovery_id"], new["discovery_id"], done["discovery_id"]}
    assert by_id[old["discovery_id"]]["details"] == tricky
    assert sorted(by_id[old["discovery_id"]]["tags"]) == ["ci", "login"]
    assert by_id[old["discovery_id"]]["status"] == "superseded"
    assert by_id[new["discovery_id"]]["severity"] == "high"
    assert by_id[done["discovery_id"]]["closure"] == "fix_verified"
    assert by_id[done["discovery_id"]]["summary"] == "Docs typo"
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

    command, env = _command(short_home, port := _free_port())
    # Settings for the person's own databases must not reach the private one.
    env |= {"PGPORT": "1", "PGSSLMODE": "require", "PGHOST": "db.invalid", "PGUSER": "someone"}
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
                # Plain MCP, two checkouts, no plugin or edit lease. An unlabelled
                # claim is discoverable even before the second agent knows a path.
                tools = {t.name: t for t in (await second.list_tools()).tools}
                assert "without paths" in tools["file_claim"].description
                second_id = (await call(second, "start_session", {"force_new": True}))["client_session_id"]
                assert second_id != session_id
                a = {"client_session_id": session_id, "action": "claim",
                     "paths": ["/one/login.py"], "reason": "fix port collision"}
                assert (await call(first, "file_claim", a))["claimed"]
                listing = await call(second, "file_claim", {"client_session_id": second_id})
                assert listing["claims"][0]["reason"] == a["reason"]
                assert listing["claims"][0]["yours"] is False
                work = "demo/shop//login.py"
                assert (await call(first, "file_claim", {**a, "work": work}))["claimed"]
                other = await call(second, "file_claim", {
                    **a, "client_session_id": second_id, "paths": ["/two/login.py"], "work": work,
                })
                assert other["claimed"] and other["related_claims"][0]["path"] == "/one/login.py"
                for client, sid in ((first, session_id), (second, second_id)):
                    released = await call(client, "file_claim", {
                        "action": "release", "all": True, "client_session_id": sid,
                    })
                    assert len(released["released"]) == 1
                claims = env["UNITARES_LEASE_PLANE_HTTP_PORT"]
                assert [await asyncio.to_thread(_claim, claims, holder) for holder in (1, 2, 1)] == [200, 409, 200]
        leaving = subprocess.Popen(
            command, env=env, cwd=REPO, text=True,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        leaving.stdin.write(_initialize())
        leaving.stdin.flush()
        assert "result" in json.loads(leaving.stdout.readline())
        leaving.stdin.close()
        assert leaving.wait(timeout=10) == 0
        status = subprocess.run([*command, "status"], env=env, cwd=REPO, text=True, capture_output=True)
        assert status.returncode == 0 and f":{port}/dashboard" in status.stdout
        assert "Your data:" in status.stdout
        # What tells UNITARES from a stranger on the port is in the real reply.
        assert {"version", "onboarding", "transports"} <= local_install._health(port).keys()
    finally:
        stopped = subprocess.run([*command, "stop"], env=env, cwd=REPO, text=True, capture_output=True)
    assert "Your data is kept" in stopped.stdout, stopped.stdout + stopped.stderr


@pytest.mark.parametrize(("uid", "container", "people", "refused"), [
    (0, False, ["ana"], True), (0, False, [], False), (0, True, ["ana"], False), (1000, False, ["ana"], False),
])
@pytest.mark.parametrize(("platform", "first"), [("darwin", 501), ("linux", 1000)])
def test_root_is_refused_only_where_it_would_expose_something(
    monkeypatch, tmp_path, uid, container, people, refused, platform, first,
):
    monkeypatch.setattr(local_install, "_FIRST_PERSON_UID", first)
    service = ("_spotlight", 89) if platform == "darwin" else ("systemd-network", 998)
    accounts = [("root", 0), ("nobody", 65534), ("pgserver", 1001), service, *((name, first) for name in people)]
    monkeypatch.setattr(local_install.os, "geteuid", lambda: uid)
    monkeypatch.setattr(local_install, "_in_a_container", lambda: container)
    monkeypatch.setattr(local_install.pwd, "getpwall", lambda: [
        types.SimpleNamespace(pw_name=name, pw_uid=number) for name, number in accounts
    ])
    monkeypatch.setattr(local_install.subprocess, "Popen", lambda *args, **kwargs: "started")
    if refused:
        with pytest.raises(local_install.LocalInstallError, match="ordinary user"):
            local_install._spawn(tmp_path)
    else:
        assert local_install._spawn(tmp_path) == "started"


def test_starting_the_server_by_hand_as_root_is_refused_too(monkeypatch, tmp_path):
    monkeypatch.setenv("UNITARES_LOCAL_HOME", str(tmp_path))
    monkeypatch.setattr(local_install.os, "geteuid", lambda: 0)
    monkeypatch.setattr(local_install, "_in_a_container", lambda: False)
    monkeypatch.setattr(local_install.pwd, "getpwall", lambda: [types.SimpleNamespace(pw_name="ana", pw_uid=1000)])
    monkeypatch.setattr(local_install, "_FIRST_PERSON_UID", 1000)
    with pytest.raises(local_install.LocalInstallError, match="ordinary user"):
        local_install.serve()


def test_it_says_which_version_it_is(capsys):
    with pytest.raises(SystemExit) as ended:
        local_install.cli_main(["--version"])
    assert ended.value.code == 0
    assert capsys.readouterr().out == f"unitares {(REPO / 'VERSION').read_text().strip()}\n"


def test_windows_is_told_what_to_do(monkeypatch, capsys):
    monkeypatch.setattr(local_install, "fcntl", None)
    assert local_install.cli_main([]) == 1
    assert "WSL" in capsys.readouterr().err


def test_help_lists_the_commands_a_user_can_type(capsys):
    with pytest.raises(SystemExit) as exit_info:
        local_install.cli_main(["--help"])

    assert exit_info.value.code == 0
    text = capsys.readouterr().out
    assert "{status,stop,connect,doctor}" in text
    assert "stop the server and keep your data" in " ".join(text.split())
    assert "detect installed agents" in " ".join(text.split())
    assert "registration, reachability, auth, trust, enforcement" in " ".join(text.split())
    assert "serve" not in text.replace(",", " ").replace("{", " ").replace("}", " ").split()


def test_interactive_startup_announces_once_and_non_tty_stays_quiet(monkeypatch, tmp_path, capsys):
    # First run (no database dir yet): announces database creation once to stderr, nothing to stdout.
    world = iter([NOBODY, WARMING, UP])
    now: dict = {}

    def running_port(home):
        now["port"], now["ready"], now["held"] = next(world)
        return now["port"]

    monkeypatch.setattr(local_install, "server_home", lambda: tmp_path)
    monkeypatch.setattr(local_install, "running_port", running_port)
    monkeypatch.setattr(local_install, "_ready", lambda port: now["ready"])
    monkeypatch.setattr(local_install, "_server_pid", lambda home: 1 if now["held"] else None)
    monkeypatch.setattr(local_install, "_spawn", lambda home: _Started(None))
    monkeypatch.setattr(local_install.time, "sleep", lambda seconds: None)

    # Waiting on an already-starting server (e.g. Docker/Homebrew warming up) does not claim DB creation.
    world = iter([WARMING, UP])
    assert local_install.ensure_running(announce=True) == 7
    out, err = capsys.readouterr()
    assert out == ""
    assert err == "Waiting for UNITARES to be ready...\n"

    # First run (no database dir yet): announces database creation once to stderr, nothing to stdout.
    world = iter([NOBODY, WARMING, UP])
    assert local_install.ensure_running(announce=True) == 7
    out, err = capsys.readouterr()
    assert out == ""
    assert err == "Starting UNITARES (creating database on first run)...\n"

    # Warm start (database dir exists): shorter message, still once.
    (tmp_path / "database").mkdir()
    world = iter([NOBODY, WARMING, UP])
    assert local_install.ensure_running(announce=True) == 7
    out, err = capsys.readouterr()
    assert out == ""
    assert err == "Starting UNITARES...\n"

    # Already running: no starting banner at all.
    world = iter([UP])
    assert local_install.ensure_running(announce=True) == 7
    assert capsys.readouterr() == ("", "")

    # Non-TTY (default announce=False, used by stdio MCP clients): completely silent.
    world = iter([NOBODY, WARMING, UP])
    assert local_install.ensure_running() == 7
    assert capsys.readouterr() == ("", "")


def test_long_pgdata_path_error_names_the_byte_limit(monkeypatch, tmp_path):
    long_home = tmp_path / ("a" * 80)
    expected_bytes = f"{len(os.fsencode(long_home / 'database'))} bytes"

    # Spawned server: verify _spawn() itself writes _HOME_WAS_SET="0" or "1" into child env.
    captured_envs: list[dict[str, str]] = []
    monkeypatch.setattr(local_install, "_refuse_root_where_others_have_accounts", lambda: None)
    monkeypatch.setattr(
        local_install.subprocess,
        "Popen",
        lambda *args, **kwargs: captured_envs.append(kwargs["env"]) or "started",
    )

    monkeypatch.delenv("UNITARES_LOCAL_HOME", raising=False)
    monkeypatch.delenv(local_install._HOME_WAS_SET, raising=False)
    local_install._spawn(tmp_path)
    assert captured_envs[-1][local_install._HOME_WAS_SET] == "0"
    monkeypatch.setenv("UNITARES_LOCAL_HOME", captured_envs[-1]["UNITARES_LOCAL_HOME"])
    monkeypatch.setenv(local_install._HOME_WAS_SET, captured_envs[-1][local_install._HOME_WAS_SET])
    with pytest.raises(local_install.LocalInstallError) as caught:
        local_install._check_pgdata_path(long_home)
    assert "is too long; set XDG_DATA_HOME to a shorter one" in str(caught.value)
    assert expected_bytes in str(caught.value) and "80" in str(caught.value)

    monkeypatch.setenv("UNITARES_LOCAL_HOME", str(long_home))
    monkeypatch.delenv(local_install._HOME_WAS_SET, raising=False)
    local_install._spawn(tmp_path)
    assert captured_envs[-1][local_install._HOME_WAS_SET] == "1"
    monkeypatch.setenv("UNITARES_LOCAL_HOME", captured_envs[-1]["UNITARES_LOCAL_HOME"])
    monkeypatch.setenv(local_install._HOME_WAS_SET, captured_envs[-1][local_install._HOME_WAS_SET])
    with pytest.raises(local_install.LocalInstallError) as caught:
        local_install._check_pgdata_path(long_home)
    assert "is too long; set UNITARES_LOCAL_HOME to a shorter one" in str(caught.value)
    assert expected_bytes in str(caught.value) and "80" in str(caught.value)

    # Hand-typed `serve` with no launcher marker falls back to whether UNITARES_LOCAL_HOME is set.
    monkeypatch.delenv(local_install._HOME_WAS_SET)
    with pytest.raises(local_install.LocalInstallError) as caught:
        local_install._check_pgdata_path(long_home)
    assert "is too long; set UNITARES_LOCAL_HOME to a shorter one" in str(caught.value)
    monkeypatch.delenv("UNITARES_LOCAL_HOME")
    with pytest.raises(local_install.LocalInstallError) as caught:
        local_install._check_pgdata_path(long_home)
    assert "is too long; set XDG_DATA_HOME to a shorter one" in str(caught.value)


def test_long_pgdata_path_uses_private_0700_socket_root_for_non_root(monkeypatch, tmp_path):
    short_home = Path("/tmp/u-short")
    pgdata, sock_root = local_install._prepare_pg_socket_root(short_home)
    assert pgdata == short_home / "database"
    assert sock_root is None

    long_home = tmp_path / ("a" * 90)
    monkeypatch.setattr(local_install.os, "geteuid", lambda: 1000)

    # Non-root with long path gets a short owner-only 0700 socket root.
    pgdata, sock_root = local_install._prepare_pg_socket_root(long_home)
    try:
        assert pgdata == long_home / "database"
        assert sock_root is not None and sock_root.is_dir()
        assert (sock_root.stat().st_mode & 0o777) == 0o700
        assert len(os.fsencode(sock_root)) + local_install._PGSERVER_HASH_SUFFIX_BYTES <= local_install._MAX_PGDATA_BYTES
    finally:
        if sock_root is not None:
            sock_root.rmdir()

    # Prefers an existing short 0700 XDG_RUNTIME_DIR owned by the caller.
    short_xdg = Path(local_install.tempfile.mkdtemp(prefix="ux-", dir="/tmp"))
    try:
        short_xdg.chmod(0o700)
        owner_uid = short_xdg.stat().st_uid
        monkeypatch.setattr(local_install.os, "geteuid", lambda: owner_uid)
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(short_xdg))
        _, xdg_sock = local_install._prepare_pg_socket_root(long_home)
        try:
            assert xdg_sock is not None and xdg_sock.parent == short_xdg
            assert (xdg_sock.stat().st_mode & 0o777) == 0o700
        finally:
            if xdg_sock is not None:
                xdg_sock.rmdir()

        # Ignores a group/world-accessible XDG_RUNTIME_DIR.
        short_xdg.chmod(0o755)
        _, fallback_sock = local_install._prepare_pg_socket_root(long_home)
        try:
            assert fallback_sock is not None and fallback_sock.parent != short_xdg
            assert (fallback_sock.stat().st_mode & 0o777) == 0o700
        finally:
            if fallback_sock is not None:
                fallback_sock.rmdir()
    finally:
        short_xdg.rmdir()

    # Multibyte path: few characters (< 90), but > 80 UTF-8 bytes.
    multibyte_home = Path("/tmp") / f"u{os.getpid()}" / ("\u6587" * 25)
    assert len(str(multibyte_home)) < 90
    assert len(os.fsencode(multibyte_home / "database")) > local_install._MAX_PGDATA_BYTES
    _, mb_sock = local_install._prepare_pg_socket_root(multibyte_home)
    try:
        assert mb_sock is not None and mb_sock.is_dir()
        assert (mb_sock.stat().st_mode & 0o777) == 0o700
        assert len(os.fsencode(mb_sock)) + local_install._PGSERVER_HASH_SUFFIX_BYTES <= local_install._MAX_PGDATA_BYTES
    finally:
        if mb_sock is not None:
            mb_sock.rmdir()

    # Root still refuses long pgdata paths (pixeltable_pgserver chmods fallback to 0777 for pgserver).
    monkeypatch.setattr(local_install.os, "geteuid", lambda: 0)
    with pytest.raises(local_install.LocalInstallError, match="is too long"):
        local_install._prepare_pg_socket_root(long_home)
    with pytest.raises(local_install.LocalInstallError, match="is too long"):
        local_install._prepare_pg_socket_root(multibyte_home)

    # No short candidate parent falls back to the same clear byte-limit error.
    monkeypatch.setattr(local_install.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(local_install, "_private_socket_parent_candidates", lambda: [])
    with pytest.raises(local_install.LocalInstallError, match="is too long"):
        local_install._prepare_pg_socket_root(long_home)


def test_serve_wires_and_cleans_private_socket_root_and_refuses_root_before_install(
    monkeypatch, tmp_path
):
    long_home = tmp_path / ("a" * 90)
    seen: dict[str, object] = {}

    class FakePostgresServer:
        runtime_path = None

    class FakeDatabase:
        def get_uri(self, name):
            return f"postgresql:///{name}"

        def cleanup(self):
            seen["cleaned_db"] = True

    class FakeChild:
        def __init__(self, *args, **kwargs):
            pass

        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

    def fake_get_server(pgdata):
        seen["pgdata"] = pgdata
        seen["runtime_path"] = FakePostgresServer.runtime_path
        seen["runtime_exists_during_start"] = (
            FakePostgresServer.runtime_path is not None
            and Path(FakePostgresServer.runtime_path).is_dir()
        )
        seen["runtime_mode"] = (
            Path(FakePostgresServer.runtime_path).stat().st_mode & 0o777
            if FakePostgresServer.runtime_path is not None
            else None
        )
        return FakeDatabase()

    monkeypatch.setitem(
        sys.modules,
        "pixeltable_pgserver",
        types.SimpleNamespace(PostgresServer=FakePostgresServer, get_server=fake_get_server),
    )
    monkeypatch.setattr(local_install, "_refuse_root_where_others_have_accounts", lambda: None)
    monkeypatch.setattr(local_install.signal, "signal", lambda *args: None)
    monkeypatch.setattr(local_install.subprocess, "Popen", FakeChild)
    monkeypatch.setattr(local_install, "server_home", lambda: long_home)
    monkeypatch.setattr(local_install, "prepare_database", lambda *args: None)
    monkeypatch.setattr(local_install, "trial_database", lambda: tmp_path / "no-trial.sqlite3")
    monkeypatch.setattr(local_install, "_choose_port", lambda: 9)

    install_calls: list[Path] = []
    monkeypatch.setattr(
        local_install, "install_program", lambda h: install_calls.append(h) or tmp_path
    )

    # Root refuses before install_program runs or settings.toml is written.
    monkeypatch.setattr(local_install.os, "geteuid", lambda: 0)
    with pytest.raises(local_install.LocalInstallError, match="is too long"):
        local_install.serve()
    assert install_calls == []
    assert not local_install.settings_file(long_home).exists()

    # Non-root wires PostgresServer.runtime_path to a 0700 dir and removes it on exit.
    monkeypatch.setattr(local_install.os, "geteuid", lambda: 1000)
    assert local_install.serve() == 0
    assert seen["pgdata"] == long_home / "database"
    assert seen["runtime_exists_during_start"] is True
    assert seen["runtime_mode"] == 0o700
    assert seen["cleaned_db"] is True
    assert not Path(seen["runtime_path"]).exists()


def test_real_pgserver_starts_on_long_pgdata_with_private_socket_root(tmp_path):
    pgserver = pytest.importorskip("pixeltable_pgserver")
    if os.geteuid() == 0:
        pytest.skip("non-root private socket root test")
    long_home = tmp_path / ("long-pgdata-" + "x" * 75)
    long_home.mkdir(parents=True)
    assert len(os.fsencode(long_home / "database")) > local_install._MAX_PGDATA_BYTES

    pgdata, sock_root = local_install._prepare_pg_socket_root(long_home)
    assert sock_root is not None and (sock_root.stat().st_mode & 0o777) == 0o700
    previous_runtime_path = pgserver.PostgresServer.runtime_path
    server = None
    try:
        pgserver.PostgresServer.runtime_path = sock_root
        server = pgserver.get_server(pgdata)
        assert local_install._psql(server, "SELECT 1;", database="postgres") == "1"
        sock_dir = Path(server.pgdata_socket_dir if hasattr(server, "pgdata_socket_dir") else sock_root)
        assert str(sock_dir).startswith(str(sock_root))
    finally:
        pgserver.PostgresServer.runtime_path = previous_runtime_path
        if server is not None:
            server.cleanup()
        shutil.rmtree(sock_root, ignore_errors=True)


# --- after a start typed in a terminal ----------------------------------------


def _fake_tools(tmp_path, monkeypatch, listings: dict[str, str]) -> Path:
    """Stand-ins for the agents' command-line tools, each printing the server
    list it is given and noting every call; plus uvx. Only these are on PATH."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls.txt"
    for program, listing in listings.items():
        (tmp_path / f"{program}.list").write_text(listing)
        script = bin_dir / program
        if program == "opencode":
            script.write_text(
                "#!/bin/sh\n"
                f'echo "{program} $*" >> "{calls}"\n'
                f'if [ "$2" = config ]; then /bin/cat "{tmp_path / (program + ".list")}"; fi\n'
                f'if [ "$2" = add ]; then\n'
                f'  printf \'%s\\n\' \'[{{"type":"document","info":{{"mcp":{{"servers":{{"unitares":{{"type":"local","command":["uvx","unitares"]}}}}}}}}}}]\' > "{tmp_path / (program + ".list")}"\n'
                'fi\n'
            )
        else:
            script.write_text(
                "#!/bin/sh\n"
                f'echo "{program} $*" >> "{calls}"\n'
                f'if [ "$2" = list ]; then /bin/cat "{tmp_path / (program + ".list")}"; fi\n'
            )
        script.chmod(0o755)
    uvx = bin_dir / "uvx"
    uvx.write_text("#!/bin/sh\nexit 0\n")
    uvx.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setenv("HOME", str(tmp_path / "user"))  # So _home(tmp_path) is the default data folder.
    monkeypatch.delenv("UNITARES_LOCAL_HOME", raising=False)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.delenv("LEASE_PLANE_BEARER_TOKEN", raising=False)
    monkeypatch.setattr(local_install, "_entry_answers", lambda entry, env: None)
    return calls


def _home(tmp_path) -> Path:
    """The default data folder under _fake_tools' user home."""
    home = tmp_path / "user" / ".local" / "share" / "unitares" / "server"
    home.mkdir(parents=True, exist_ok=True)
    return home


def _calls(calls: Path) -> list[str]:
    return calls.read_text().splitlines() if calls.exists() else []


def _added(calls: Path) -> list[str]:
    return [call for call in _calls(calls) if " add " in call]


def _answers(monkeypatch, answer: str | None) -> list[str]:
    asked: list[str] = []
    monkeypatch.setattr(local_install, "_ask", lambda question: asked.append(question) or answer)
    return asked


def _never_asked(monkeypatch) -> None:
    monkeypatch.setattr(local_install, "_ask", lambda question: pytest.fail(f"asked {question!r}"))


def test_a_first_terminal_start_sets_up_the_agents_it_finds_and_says_what_to_try(tmp_path, monkeypatch, capsys):
    calls = _fake_tools(tmp_path, monkeypatch, {
        "claude": "No MCP servers configured. Use `claude mcp add` to add a server.\n",
        "agy": "No MCP servers configured.\n",
    })
    asked = _answers(monkeypatch, "all")

    local_install._welcome(_home(tmp_path), 7)

    uvx = str(tmp_path / "bin" / "uvx")
    assert len(asked) == 1 and "1) Claude Code  2) Antigravity" in asked[0]
    # Claude Code: for every folder, and the name before -e, which takes values up to the next option.
    assert _added(calls) == [
        f"claude mcp add unitares --scope user -- {uvx} unitares",
        f"agy mcp add unitares {uvx} unitares",
    ]
    out = capsys.readouterr().out
    assert "Claude Code  not set up" in out and "Antigravity  not set up" in out
    assert "  Codex " not in out  # Not installed here, so not offered.
    assert "for every folder" in out
    assert "To undo: claude mcp remove unitares -s user" in out and "To undo: agy mcp remove unitares" in out
    assert "Claude Code: set up." in out and "Antigravity: set up." in out
    assert "Checked: `uvx unitares` reaches this server, as an agent starts it.\n" in out
    assert "were not checked here" not in out  # Both were set up just now.
    assert '"What notes are in unitares?"' in out
    assert "UNITARES file_claim" in out and "across checkouts" in out
    assert "under Discoveries: http://127.0.0.1:7/dashboard" in out
    assert local_install._PLUGIN_URL in out
    assert "MCP tools work without hooks" in out
    assert "on their own" not in out
    plugin_note = out.split("governance plugin:", 1)[1]
    assert "agy mcp remove" not in plugin_note and "opencode mcp remove" not in plugin_note
    assert "claude mcp remove unitares -s user" in plugin_note
    assert "codex mcp remove unitares" in plugin_note
    assert "`uvx unitares` after each restart" in out


def test_later_terminal_starts_show_only_what_still_needs_doing(tmp_path, monkeypatch, capsys):
    calls = _fake_tools(tmp_path, monkeypatch, {"claude": "No MCP servers configured.", "codex": json.dumps([{"name": "unitares"}])})
    _answers(monkeypatch, "n")
    local_install._welcome(_home(tmp_path), 7)
    capsys.readouterr()

    _never_asked(monkeypatch)
    local_install._welcome(_home(tmp_path), 7)

    assert not _added(calls)
    out = capsys.readouterr().out
    assert "Claude Code  not set up" in out and "Codex        set up" in out
    assert f"To set up by hand:\n  claude mcp add unitares --scope user -- {tmp_path / 'bin' / 'uvx'} unitares\n" in out
    for said_once in ("Checked:", "Try it", "UNITARES file_claim", local_install._PLUGIN_URL):
        assert said_once not in out

    # A check that fails is said every time.
    monkeypatch.setattr(local_install, "_entry_answers", lambda entry, env: "boom")
    local_install._welcome(_home(tmp_path), 7)
    assert "Check failed: `uvx unitares` got no answer (boom)." in capsys.readouterr().out


def test_set_up_agents_and_the_plugin_are_left_alone(tmp_path, monkeypatch, capsys):
    calls = _fake_tools(tmp_path, monkeypatch, {
        "claude": "plugin:unitares-governance:unitares: http://localhost:8767/mcp/ (HTTP) - ✔ Connected\n",
        "codex": json.dumps([{"name": "unitares", "transport": {"type": "stdio", "command": "uvx"}}]),
    })
    _never_asked(monkeypatch)

    local_install._welcome(_home(tmp_path), 7)

    assert not _added(calls)
    out = capsys.readouterr().out
    assert "Claude Code  set up" in out and "Codex        set up" in out
    assert local_install._PLUGIN_URL not in out  # The plugin is in already.


def test_declining_shows_the_commands_to_type_instead(tmp_path, monkeypatch, capsys):
    calls = _fake_tools(tmp_path, monkeypatch, {"codex": "[]"})
    _answers(monkeypatch, "n")

    local_install._welcome(_home(tmp_path), 7)

    assert not _added(calls)
    out = capsys.readouterr().out
    assert f"To set up by hand:\n  codex mcp add unitares -- {tmp_path / 'bin' / 'uvx'} unitares\n" in out


def test_a_tool_that_cannot_list_its_servers_is_not_changed(tmp_path, monkeypatch, capsys):
    calls = _fake_tools(tmp_path, monkeypatch, {"claude": "No MCP servers configured."})
    (tmp_path / "bin" / "claude").write_text(f'#!/bin/sh\necho "claude $*" >> "{calls}"\nexit 3\n')
    _never_asked(monkeypatch)

    local_install._welcome(_home(tmp_path), 7)

    assert _calls(calls) == ["claude mcp list"]
    out = capsys.readouterr().out
    assert "Claude Code  could not check" in out
    assert "claude mcp add" not in out and "check" in out


def test_each_agent_is_told_the_port_and_home_this_server_uses(tmp_path, monkeypatch):
    calls = _fake_tools(tmp_path, monkeypatch, {"claude": "No MCP servers configured.", "codex": "[]", "agy": "No MCP servers configured."})
    monkeypatch.setenv("UNITARES_LOCAL_PORT", "18767")
    elsewhere = tmp_path / "data" / "unitares" / "server"
    elsewhere.mkdir(parents=True)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    asked = _answers(monkeypatch, "all")

    local_install._welcome(elsewhere, 18767)

    assert len(asked) == 1 and "1) Claude Code  2) Codex  3) Antigravity" in asked[0]
    uvx = str(tmp_path / "bin" / "uvx")
    port, home = "UNITARES_LOCAL_PORT=18767", f"UNITARES_LOCAL_HOME={elsewhere}"
    assert _added(calls) == [
        f"claude mcp add unitares --scope user -e {port} -e {home} -- {uvx} unitares",
        f"codex mcp add unitares --env {port} --env {home} -- {uvx} unitares",
        f"agy mcp add --env {port} --env {home} unitares {uvx} unitares",
    ]


def test_without_uv_nothing_is_offered_but_the_way_to_get_it(tmp_path, monkeypatch, capsys):
    _fake_tools(tmp_path, monkeypatch, {"claude": "No MCP servers configured."})
    (tmp_path / "bin" / "uvx").unlink()
    _never_asked(monkeypatch)

    local_install._welcome(_home(tmp_path), 7)

    assert "install uv (https://docs.astral.sh/uv/) and run this again" in capsys.readouterr().out
    # Nothing was set up, so the next start, after uv is installed, offers it again.
    assert not (_home(tmp_path) / "welcomed").exists()


def test_only_a_server_named_for_unitares_counts_and_one_turned_off_is_said(tmp_path, monkeypatch, capsys):
    _fake_tools(tmp_path, monkeypatch, {
        # Another server that runs from a folder named after the plugin, and the
        # SQLite trial, which is a different server.
        "claude": (
            "tools: python /home/x/unitares-governance-plugin/serve.py - ✔ Connected\n"
            "unitares-trial: uvx unitares-trial - ✔ Connected\n"
        ),
        "codex": json.dumps([{"name": "unitares", "enabled": False, "transport": {"type": "stdio"}}]),
        "agy": "NAME      TYPE   STATUS    COMMAND/URL\nUNITARES  stdio  disabled  uvx unitares\n",
    })
    asked = _answers(monkeypatch, "n")

    local_install._welcome(_home(tmp_path), 7)

    out = capsys.readouterr().out
    assert asked == ["Set up Claude Code now? [Y/n]"]
    assert "Codex        set up, but turned off in its settings" in out
    assert "Antigravity  set up, but turned off in its settings" in out
    # Each hint names the entry that is turned off.
    assert "to turn it on: agy mcp enable UNITARES" in out
    assert "enabled = true under [mcp_servers.unitares]" in out
    assert local_install._PLUGIN_URL in out  # A folder name is not the plugin.


def test_a_server_installed_another_way_still_gets_its_agents_set_up(tmp_path, monkeypatch, capsys):
    # Joining Docker's server leaves this install's own folder unmade.
    calls = _fake_tools(tmp_path, monkeypatch, {"claude": "No MCP servers configured."})
    _answers(monkeypatch, "y")
    home = tmp_path / "not-made-yet"

    local_install._welcome(home, 8767)

    assert home.is_dir()
    assert any(" add unitares " in call for call in _calls(calls))
    assert "could not check" not in capsys.readouterr().out


def test_another_mcp_client_is_told_the_settings_too(tmp_path, monkeypatch, capsys):
    _fake_tools(tmp_path, monkeypatch, {})
    monkeypatch.setenv("UNITARES_LOCAL_PORT", "18767")

    local_install._welcome(_home(tmp_path), 18767)

    out = capsys.readouterr().out
    assert f"server command: {tmp_path / 'bin' / 'uvx'} unitares\n" in out
    assert "with these environment settings: UNITARES_LOCAL_PORT=18767\n" in out


@pytest.mark.parametrize(
    ("typed", "answer"),
    [("\n", ""), ("y\n", "y"), ("YES\n", "yes"), ("1,2\n", "1,2"), ("n\n", "n"),
     ("", None), (None, None), ("y", None), ("y<eof>", None)],
)
def test_setup_reads_one_complete_line_or_times_out(monkeypatch, capsys, typed, answer):
    # "y" alone: typed but never ended, so the time limit still holds. "<eof>": the
    # terminal went away (Ctrl-D) before a whole line.
    read, write = os.pipe()
    if typed is not None:
        os.write(write, typed.replace("<eof>", "").encode())
    if typed is not None and (typed == "" or typed.endswith("<eof>")):
        os.close(write)
    with os.fdopen(read) as stdin:
        monkeypatch.setattr(local_install.sys, "stdin", stdin)
        assert local_install._ask("Set up Codex now? [Y/n]", wait=0.2) == answer
    out = capsys.readouterr().out
    assert out.startswith("Set up Codex now? [Y/n] ")
    if typed in (None, "y"):  # Nobody finished an answer, as with an agent's own terminal.
        assert "(no answer, so nothing was changed)" in out
    with contextlib.suppress(OSError):
        os.close(write)


def test_entries_carry_only_settings_that_differ_from_the_defaults(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    default = (tmp_path / ".local" / "share").resolve() / "unitares" / "server"
    # XDG_DATA_HOME set to its usual value, as many Linux profiles do, and the usual port named.
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / ".local" / "share"))
    monkeypatch.setenv("UNITARES_LOCAL_PORT", str(local_install.DEFAULT_PORT))
    assert local_install._entry_environment(default) == {}

    # The usual folder named while XDG_DATA_HOME points elsewhere: an agent that
    # inherits XDG_DATA_HOME would find another folder.
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "srv"))
    assert local_install._entry_environment(default) == {"UNITARES_LOCAL_HOME": str(default)}

    monkeypatch.delenv("XDG_DATA_HOME")
    monkeypatch.setenv("UNITARES_LOCAL_PORT", "18767")
    assert local_install._entry_environment(tmp_path / "elsewhere") == {
        "UNITARES_LOCAL_PORT": "18767", "UNITARES_LOCAL_HOME": str(tmp_path / "elsewhere"),
    }


def _agent_command(tmp_path, body: str) -> list[str]:
    script = tmp_path / "agent.py"
    script.write_text("import json, sys\n" + body)
    return [sys.executable, str(script)]


def test_the_check_starts_the_agents_command_and_asks_it_to_begin_a_session(tmp_path):
    answers = _agent_command(tmp_path, (
        "request = json.loads(sys.stdin.readline())\n"
        "assert request['method'] == 'initialize'\n"
        "print(json.dumps({'jsonrpc': '2.0', 'id': request['id'],"
        " 'result': {'serverInfo': {'name': 'unitares'}}}), flush=True)\n"
        "sys.stdin.read()\n"  # An agent's connection stays open until it is ended.
    ))
    assert local_install._entry_answers(answers, {}) is None

    fails = _agent_command(tmp_path, "print('unitares: the server did not start', file=sys.stderr)\nsys.exit(1)\n")
    assert local_install._entry_answers(fails, {}) == "no MCP initialization reply"

    wrong = _agent_command(tmp_path, "sys.stdin.readline()\nprint('{\"jsonrpc\": \"2.0\", \"id\": 1, \"error\": {}}')\n")
    assert local_install._entry_answers(wrong, {}) == "no MCP initialization reply"


def test_the_check_uses_what_the_entries_carry_and_leaves_nothing_running(tmp_path, monkeypatch):
    # Settings only this terminal has are not in the entries, so the check runs without them.
    monkeypatch.setenv("UNITARES_MCP_BEARER_TOKEN", "only-in-this-terminal")
    monkeypatch.setenv("UNITARES_LOCAL_PORT", "18767")
    child = tmp_path / "child.pid"
    # The child ignores a request to stop, and says so only once it does.
    stubborn = (
        "import os, signal, sys, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "open(sys.argv[1], 'w').write(str(os.getpid())); time.sleep(60)"
    )
    agent = _agent_command(tmp_path, (
        "import os, subprocess, time\n"
        "if os.environ.get('UNITARES_MCP_BEARER_TOKEN') or os.environ.get('UNITARES_LOCAL_PORT'):\n"
        "    sys.exit('a setting came from the terminal')\n"
        # A launcher such as uvx runs the bridge as its child; this launcher stops when asked.
        f"subprocess.Popen([sys.executable, '-c', {stubborn!r}, {str(child)!r}])\n"
        f"while not os.path.exists({str(child)!r}) or not open({str(child)!r}).read(): time.sleep(0.05)\n"
        "request = json.loads(sys.stdin.readline())\n"
        "print(json.dumps({'jsonrpc': '2.0', 'id': 1, 'result': {'serverInfo': {'name': 'unitares'}}}), flush=True)\n"
        "sys.stdin.read()\n"
    ))

    assert local_install._entry_answers(agent, {"UNITARES_LOCAL_PORT": "1"}) == "no MCP initialization reply"
    child.unlink(missing_ok=True)
    assert local_install._entry_answers(agent, {}) is None

    helper = int(child.read_text())
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            os.kill(helper, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        os.kill(helper, 9)
        pytest.fail("the launcher's child outlived the check")


def test_only_a_terminal_start_that_found_a_server_goes_on_to_set_up_agents(monkeypatch, tmp_path):
    welcomed = []
    monkeypatch.setattr(local_install, "server_home", lambda: tmp_path)
    monkeypatch.setattr(local_install, "ensure_running", lambda announce=False: 7)
    monkeypatch.setattr(local_install, "_welcome", lambda home, port: welcomed.append((home, port)))
    monkeypatch.setattr(local_install.sys.stdin, "isatty", lambda: True)

    monkeypatch.setattr(local_install, "_show_status", lambda home: 1)
    assert local_install.cli_main([]) == 1
    assert welcomed == []

    monkeypatch.setattr(local_install, "_show_status", lambda home: 0)
    assert local_install.cli_main([]) == 0
    assert welcomed == [(tmp_path, 7)]


def test_a_name_that_only_starts_like_the_plugin_is_not_the_plugin(tmp_path, monkeypatch, capsys):
    _fake_tools(tmp_path, monkeypatch, {"codex": json.dumps([{"name": "unitares-governance-dev"}])})
    _answers(monkeypatch, "n")

    local_install._welcome(_home(tmp_path), 7)

    out = capsys.readouterr().out
    assert "  Codex  not set up" in out and local_install._PLUGIN_URL in out


def test_failed_setup_does_not_echo_private_client_output(tmp_path, monkeypatch, capsys):
    calls = _fake_tools(tmp_path, monkeypatch, {"codex": "[]"})
    (tmp_path / "bin" / "codex").write_text(
        f'#!/bin/sh\necho "codex $*" >> "{calls}"\n'
        'if [ "$2" = list ]; then echo "[]"; exit 0; fi\n'
        'echo "secret in config.toml"; echo "private key" >&2; exit 1\n'
    )
    _answers(monkeypatch, "y")

    local_install._welcome(_home(tmp_path), 7)

    out = capsys.readouterr().out
    assert "Codex: setup failed (exit 1)" in out and "Check its MCP settings" in out
    assert "secret" not in out and "private key" not in out


def test_without_uv_the_welcome_is_still_done_once_if_nothing_waits_on_it(tmp_path, monkeypatch, capsys):
    _fake_tools(tmp_path, monkeypatch, {"codex": json.dumps([{"name": "unitares"}])})
    (tmp_path / "bin" / "uvx").unlink()
    _never_asked(monkeypatch)

    local_install._welcome(_home(tmp_path), 7)

    assert (_home(tmp_path) / "welcomed").exists()


def test_an_entry_that_was_there_before_is_not_called_checked(tmp_path, monkeypatch, capsys):
    _fake_tools(tmp_path, monkeypatch, {
        # Claude Code tried it and could not connect, say to a port that is gone.
        "claude": "unitares: /usr/bin/uvx unitares - ✗ Failed to connect\n",
        "codex": json.dumps([{"name": "unitares"}]),
    })
    _never_asked(monkeypatch)

    local_install._welcome(_home(tmp_path), 7)

    out = capsys.readouterr().out
    assert "Claude Code  set up, but it did not connect when last checked" in out
    assert "to see why: claude mcp get unitares" in out
    assert "Checked: `uvx unitares` reaches this server, as an agent starts it." in out
    assert "Entries already in Claude Code and Codex were not checked here;" in out


def test_opencode_is_detected_and_added_on_first_terminal_start(tmp_path, monkeypatch, capsys):
    # OpenCode v2 debug config with no unitares server yet
    calls = _fake_tools(tmp_path, monkeypatch, {
        "opencode": json.dumps([
            {"type": "document", "path": "/x/opencode.json", "info": {"mcp": {"servers": {"browse": {"type": "local"}}}}},
        ]),
    })
    monkeypatch.setenv("UNITARES_LOCAL_PORT", "18767")
    asked = _answers(monkeypatch, "y")

    local_install._welcome(_home(tmp_path), 18767)

    uvx = str(tmp_path / "bin" / "uvx")
    assert asked == ["Set up OpenCode now? [Y/n]"]
    assert _calls(calls)[0] == "opencode debug config --standalone"
    assert _added(calls) == [
        f"opencode mcp add --global --env UNITARES_LOCAL_PORT=18767 unitares -- {uvx} unitares",
    ]
    out = capsys.readouterr().out
    assert "OpenCode  not set up" in out
    assert "remove unitares from your OpenCode config (e.g. ~/.config/opencode/opencode.json)" in out
    assert "OpenCode: set up." in out


def test_opencode_existing_and_disabled_servers_cover_v2_v1_and_deep_merge(tmp_path, monkeypatch, capsys):
    # v2 shape with unitares connected -> left alone
    calls = _fake_tools(tmp_path, monkeypatch, {
        "opencode": json.dumps([
            {"type": "document", "path": "/x/opencode.json", "info": {
                "mcp": {"servers": {"unitares": {"type": "remote", "url": "http://localhost:8767/mcp/"}}},
            }},
        ]),
    })
    _never_asked(monkeypatch)
    local_install._welcome(_home(tmp_path), 8767)
    assert not _added(calls)
    assert "OpenCode  set up\n" in capsys.readouterr().out

    # v2 shape with disabled=true reports turned off with hint.
    v2_off = tmp_path / "v2_off"
    v2_off.mkdir()
    calls_v2_off = _fake_tools(v2_off, monkeypatch, {
        "opencode": json.dumps([
            {"type": "document", "path": "/global/opencode.json", "info": {
                "mcp": {"servers": {"unitares": {"type": "remote", "url": "http://localhost:8767/mcp/", "disabled": True}}},
            }},
        ]),
    })
    _never_asked(monkeypatch)
    local_install._welcome(_home(v2_off), 8767)
    assert not _added(calls_v2_off)
    out_v2_off = capsys.readouterr().out
    assert "OpenCode  set up, but turned off in its settings" in out_v2_off
    assert "enable unitares in your OpenCode config (e.g. ~/.config/opencode/opencode.json)" in out_v2_off

    # v2 higher-priority document supplying a complete server object without disabled
    # replaces the earlier disabled entry and reports set up.
    v2_override = tmp_path / "v2_override"
    v2_override.mkdir()
    calls_v2_override = _fake_tools(v2_override, monkeypatch, {
        "opencode": json.dumps([
            {"type": "document", "path": "/global/opencode.json", "info": {
                "mcp": {"servers": {"unitares": {"type": "remote", "url": "http://localhost:8767/mcp/", "disabled": True}}},
            }},
            {"type": "document", "path": "/project/opencode.json", "info": {
                "mcp": {"servers": {"unitares": {"type": "remote", "url": "http://localhost:8767/mcp/"}}},
            }},
        ]),
    })
    _never_asked(monkeypatch)
    local_install._welcome(_home(v2_override), 8767)
    assert not _added(calls_v2_override)
    assert "OpenCode  set up\n" in capsys.readouterr().out

    # v1 fallback: deep-merge preserves enabled=false across docs in either order
    # (flag after definition, or flag before definition, or definition without flag).
    for sub, docs in (
        ("v1_flag_after", [
            {"type": "document", "path": "/global/opencode.json", "info": {
                "mcp": {"unitares": {"type": "local", "command": ["uvx", "unitares"]}},
            }},
            {"type": "document", "path": "/project/opencode.json", "info": {
                "mcp": {"unitares": {"enabled": False}},
            }},
        ]),
        ("v1_flag_before", [
            {"type": "document", "path": "/global/opencode.json", "info": {
                "mcp": {"unitares": {"enabled": False}},
            }},
            {"type": "document", "path": "/project/opencode.json", "info": {
                "mcp": {"unitares": {"type": "local", "command": ["uvx", "unitares"]}},
            }},
        ]),
        ("v1_redefined_without_flag", [
            {"type": "document", "path": "/global/opencode.json", "info": {
                "mcp": {"unitares": {"type": "local", "enabled": False}},
            }},
            {"type": "document", "path": "/project/opencode.json", "info": {
                "mcp": {"unitares": {"type": "local", "command": ["uvx", "unitares"]}},
            }},
        ]),
    ):
        v1_dir = tmp_path / sub
        v1_dir.mkdir()
        calls2 = _fake_tools(v1_dir, monkeypatch, {"opencode": json.dumps(docs)})
        _never_asked(monkeypatch)
        local_install._welcome(_home(v1_dir), 8767)
        assert not _added(calls2)
        out2 = capsys.readouterr().out
        assert "OpenCode  set up, but turned off in its settings" in out2
        assert "enable unitares in your OpenCode config (e.g. ~/.config/opencode/opencode.json)" in out2

    # Even a partial config at the reserved name must not be overwritten.
    meta_dir = tmp_path / "meta"
    meta_dir.mkdir()
    _fake_tools(meta_dir, monkeypatch, {
        "opencode": json.dumps([
            {"type": "document", "path": "/global/opencode.json", "info": {
                "mcp": {"unitares": {"timeout": 30}},
            }},
        ]),
    })
    _never_asked(monkeypatch)
    local_install._welcome(_home(meta_dir), 8767)
    assert "OpenCode  could not check" in capsys.readouterr().out

    # Interactive/no-op opencode `add` that exits 0 without writing config is caught
    # without repeating the failing command.
    noop_dir = tmp_path / "noop"
    noop_dir.mkdir()
    noop_calls = _fake_tools(noop_dir, monkeypatch, {"opencode": json.dumps([])})
    (noop_dir / "bin" / "opencode").write_text(
        f'#!/bin/sh\necho "opencode $*" >> "{noop_calls}"\n'
        'if [ "$2" = config ]; then echo "[]"; fi\nexit 0\n'
    )
    (noop_dir / "bin" / "opencode").chmod(0o755)
    _answers(monkeypatch, "y")
    local_install._welcome(_home(noop_dir), 8767)
    noop_out = capsys.readouterr().out
    assert "OpenCode: could not confirm the unitares launch command. Check opencode.json." in noop_out
    assert "By hand:" not in noop_out


def test_connect_subcommand_offers_newly_installed_agent_after_welcome(tmp_path, monkeypatch, capsys):
    home = _home(tmp_path)
    (home / "welcomed").write_text("already welcomed\n")
    calls = _fake_tools(tmp_path, monkeypatch, {
        "codex": json.dumps([{"name": "unitares"}]),
        "opencode": json.dumps([]),
    })
    asked = _answers(monkeypatch, "y")
    monkeypatch.setattr(local_install, "server_home", lambda: home)
    monkeypatch.setattr(local_install, "ensure_running", lambda announce=False: 7)
    monkeypatch.setattr(local_install, "_show_status", lambda h: 0)
    monkeypatch.setattr(local_install.sys.stdin, "isatty", lambda: True)

    assert local_install.cli_main(["connect"]) == 0

    uvx = str(tmp_path / "bin" / "uvx")
    assert asked == ["Set up OpenCode now? [Y/n]"]
    assert _added(calls) == [f"opencode mcp add --global unitares -- {uvx} unitares"]
    out = capsys.readouterr().out
    assert "Codex     set up" in out and "OpenCode  not set up" in out
    assert "Checked: `uvx unitares` reaches this server, as an agent starts it." in out
    assert "Try it:" not in out  # Not repeated after first welcome.


def test_connect_non_tty_and_unhealthy_status_never_consume_first_welcome(tmp_path, monkeypatch, capsys):
    home = _home(tmp_path)
    calls = _fake_tools(tmp_path, monkeypatch, {"opencode": json.dumps([])})
    _never_asked(monkeypatch)
    monkeypatch.setattr(local_install, "server_home", lambda: home)
    monkeypatch.setattr(local_install, "ensure_running", lambda announce=False: 7)
    monkeypatch.setattr(local_install.sys.stdin, "isatty", lambda: False)

    # Unhealthy server: _welcome is skipped entirely.
    monkeypatch.setattr(local_install, "_show_status", lambda h: 1)
    assert local_install.cli_main(["connect"]) == 1
    assert not _calls(calls)
    assert not (home / "welcomed").exists()

    # Non-TTY connect prints by-hand commands, never prompts, and leaves `welcomed` unwritten.
    monkeypatch.setattr(local_install, "_show_status", lambda h: 0)
    assert local_install.cli_main(["connect"]) == 0
    assert not _added(calls)
    assert not (home / "welcomed").exists()
    out = capsys.readouterr().out
    assert "To set up by hand:" in out
    assert "opencode mcp add --global unitares --" in out

    # Interactive connect that attempts `mcp add` and fails (or OpenCode no-ops) MUST exit 1.
    fail_dir = tmp_path / "connect_fail"
    fail_dir.mkdir()
    fail_calls = _fake_tools(fail_dir, monkeypatch, {"opencode": json.dumps([])})
    (fail_dir / "bin" / "opencode").write_text(
        f'#!/bin/sh\necho "opencode $*" >> "{fail_calls}"\n'
        'if [ "$2" = config ]; then echo "[]"; fi\nexit 0\n'
    )
    (fail_dir / "bin" / "opencode").chmod(0o755)
    _answers(monkeypatch, "y")
    monkeypatch.setattr(local_install.sys.stdin, "isatty", lambda: True)
    assert local_install.cli_main(["connect"]) == 1
    assert "OpenCode: could not confirm the unitares launch command. Check opencode.json." in capsys.readouterr().out


def test_duplicate_plugin_and_manual_entry_offers_reversible_removal_only_when_plugin_healthy(
    tmp_path, monkeypatch, capsys
):
    # Healthy verified Claude plugin + standard user-scoped manual `unitares` ->
    # captures exact original command/env via `mcp get`, removes on consent,
    # re-checks, and prints the exact restore command.
    state = tmp_path / "removed"
    calls = tmp_path / "calls"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    orig_uvx = str(bin_dir / "uvx")
    orig_home = _home(tmp_path).resolve()
    (bin_dir / "uvx").write_text("#!/bin/sh\nexit 0\n")
    (bin_dir / "uvx").chmod(0o755)
    (bin_dir / "claude").write_text(
        f'#!/bin/sh\necho "claude $*" >> "{calls}"\n'
        'if [ "$2" = get ]; then\n'
        '  printf "unitares:\\n"\n'
        '  printf "  Scope: User config (available in all your projects)\\n"\n'
        '  printf "  Type: stdio\\n"\n'
        f'  printf "  Command: {orig_uvx}\\n"\n'
        '  printf "  Args: unitares\\n"\n'
        '  printf "  Environment:\\n"\n'
        '  printf "    UNITARES_LOCAL_PORT=8767\\n"\n'
        f'  printf "    UNITARES_LOCAL_HOME={orig_home}\\n"\n'
        '  exit 0\n'
        'fi\n'
        'if [ "$2" = remove ]; then\n'
        f'  : > "{state}"\n'
        '  exit 0\n'
        'fi\n'
        f'if [ -f "{state}" ]; then\n'
        '  printf "plugin:unitares-governance:unitares: http://localhost:8767/mcp/ (HTTP) - ✔ Connected\\n"\n'
        'else\n'
        '  printf "plugin:unitares-governance:unitares: http://localhost:8767/mcp/ (HTTP) - ✔ Connected\\n"\n'
        f'  printf "unitares: {orig_uvx} unitares - - Not checked\\n"\n'
        'fi\n'
    )
    (bin_dir / "claude").chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setattr(local_install, "_entry_answers", lambda entry, env: None)
    # Pressing Enter on `[y/N]` MUST default to No and leave the manual entry intact.
    asked_default = _answers(monkeypatch, "")
    local_install._welcome(orig_home, 8767, offer_missing=True, interactive=True, record_welcome=False)
    assert asked_default == ["Remove the duplicate manual `unitares` entry from Claude Code? [y/N]"]
    assert not state.exists()
    assert "To remove duplicate entries by hand" in capsys.readouterr().out

    asked = _answers(monkeypatch, "y")

    local_install._welcome(orig_home, 8767, offer_missing=True, interactive=True, record_welcome=False)

    out = capsys.readouterr().out
    assert asked == ["Remove the duplicate manual `unitares` entry from Claude Code? [y/N]"]
    assert "duplicate entries (plugin:unitares-governance:unitares, unitares)" in out
    assert "does not start UNITARES after a reboot" in out
    assert "removed duplicate manual entry" in out
    # Restore command preserves the original entry's port and home!
    assert (
        f"To restore it: claude mcp add unitares --scope user -e UNITARES_LOCAL_PORT=8767 "
        f"-e UNITARES_LOCAL_HOME={orig_home} -- {orig_uvx} unitares"
    ) in out
    assert any("claude mcp remove unitares -s user" in line for line in _calls(calls))

    # Manual entry pointing to a DIFFERENT port (18767 vs plugin 8767) MUST NOT be auto-removed.
    diff_port_dir = tmp_path / "diff_port"
    diff_port_dir.mkdir()
    diff_calls = _fake_tools(diff_port_dir, monkeypatch, {"claude": ""})
    (diff_port_dir / "bin" / "claude").write_text(
        f'#!/bin/sh\necho "claude $*" >> "{diff_calls}"\n'
        'if [ "$2" = get ]; then\n'
        '  printf "unitares:\\n  Scope: User config\\n  Type: stdio\\n'
        f'  Command: {orig_uvx}\\n  Args: unitares\\n  Environment:\\n    UNITARES_LOCAL_PORT=18767\\n"\n'
        '  exit 0\n'
        'fi\n'
        'printf "plugin:unitares-governance:unitares: http://localhost:8767/mcp/ (HTTP) - ✔ Connected\\n"\n'
        f'printf "unitares: {orig_uvx} unitares - - Not checked\\n"\n'
    )
    (diff_port_dir / "bin" / "claude").chmod(0o755)
    _never_asked(monkeypatch)
    local_install._welcome(_home(diff_port_dir), 8767, offer_missing=True, interactive=True, record_welcome=False)
    assert "different server/store" in capsys.readouterr().out
    assert not any("remove" in line for line in _calls(diff_calls))

    # Custom manual entry (e.g. HTTP URL or custom auth env) MUST NOT be auto-removed.
    custom_dir = tmp_path / "custom_manual"
    custom_dir.mkdir()
    custom_calls = _fake_tools(custom_dir, monkeypatch, {
        "claude": (
            "plugin:unitares-governance:unitares: http://localhost:8767/mcp/ (HTTP) - ✔ Connected\n"
            "unitares: https://custom.example/mcp/ (HTTP) - ✔ Connected\n"
        ),
    })
    (custom_dir / "bin" / "claude").write_text(
        f'#!/bin/sh\necho "claude $*" >> "{custom_calls}"\n'
        'if [ "$2" = get ]; then\n'
        '  printf "unitares:\\n  Scope: User config\\n  Type: http\\n  URL: https://custom.example/mcp/\\n"\n'
        '  exit 0\n'
        'fi\n'
        'printf "plugin:unitares-governance:unitares: http://localhost:8767/mcp/ (HTTP) - ✔ Connected\\n"\n'
        'printf "unitares: https://custom.example/mcp/ (HTTP) - ✔ Connected\\n"\n'
    )
    (custom_dir / "bin" / "claude").chmod(0o755)
    _never_asked(monkeypatch)
    local_install._welcome(_home(custom_dir), 8767, offer_missing=True, interactive=True, record_welcome=False)
    assert "custom or unreadable settings" in capsys.readouterr().out
    assert not any("remove" in line for line in _calls(custom_calls))

    # Codex duplicate has no positive reachability proof from `codex mcp list --json` ->
    # MUST NOT offer automatic removal (only advises verifying plugin first).
    codex_dir = tmp_path / "codex_dup"
    codex_dir.mkdir()
    codex_calls = _fake_tools(codex_dir, monkeypatch, {
        "codex": json.dumps([
            {"name": "unitares-governance", "enabled": True, "transport": {"type": "streamable_http", "url": "http://localhost:8767/mcp/"}},
            {"name": "unitares", "enabled": True, "transport": {"type": "stdio", "command": "uvx", "args": ["unitares"]}},
        ]),
    })
    _never_asked(monkeypatch)
    local_install._welcome(_home(codex_dir), 8767, offer_missing=True, interactive=True, record_welcome=False)
    codex_out = capsys.readouterr().out
    assert "keep the working manual entry until the plugin entry is verified reachable" in codex_out
    assert "codex mcp remove unitares" in codex_out
    assert not any("remove" in line for line in _calls(codex_calls))

    # Unchecked Claude plugin + working manual entry also MUST NOT offer removal.
    unchecked_dir = tmp_path / "unchecked_plugin"
    unchecked_dir.mkdir()
    unchecked_calls = _fake_tools(unchecked_dir, monkeypatch, {
        "claude": (
            "plugin:unitares-governance:unitares: http://localhost:8767/mcp/ (HTTP) - - Not checked\n"
            "unitares: uvx unitares - ✔ Connected\n"
        ),
    })
    _never_asked(monkeypatch)
    local_install._welcome(_home(unchecked_dir), 8767, offer_missing=True, interactive=True, record_welcome=False)
    assert "keep the working manual entry until the plugin entry is verified reachable" in capsys.readouterr().out
    assert not any("remove" in line for line in _calls(unchecked_calls))

    # Failing plugin + working manual `unitares` -> MUST NOT offer removal.
    bad_dir = tmp_path / "bad_plugin"
    bad_dir.mkdir()
    bad_calls = _fake_tools(bad_dir, monkeypatch, {
        "claude": (
            "plugin:unitares-governance:unitares: http://localhost:8767/mcp/ (HTTP) - ✘ Failed to connect\n"
            "unitares: uvx unitares - ✔ Connected\n"
        ),
    })
    _never_asked(monkeypatch)
    local_install._welcome(_home(bad_dir), 8767, offer_missing=True, interactive=True, record_welcome=False)
    bad_out = capsys.readouterr().out
    assert "keep the working manual entry until the plugin entry is verified reachable" in bad_out
    assert not any("remove" in line for line in _calls(bad_calls))


@pytest.mark.parametrize("mutation", ["remote_manual", "plugin_port"])
def test_duplicate_removal_revalidates_targets_and_snapshot_after_prompt(
    tmp_path, monkeypatch, capsys, mutation
):
    race_dir = tmp_path / mutation
    race_dir.mkdir()
    bin_dir = race_dir / "bin"
    bin_dir.mkdir()
    calls = race_dir / "calls"
    mutated = race_dir / "mutated"
    orig_uvx = str(bin_dir / "uvx")
    orig_home = _home(race_dir).resolve()
    (bin_dir / "uvx").write_text("#!/bin/sh\nexit 0\n")
    (bin_dir / "uvx").chmod(0o755)
    if mutation == "remote_manual":
        mutated_get = (
            '  printf "unitares:\\n  Scope: User config\\n  Type: http\\n'
            '  URL: https://remote.example/mcp/\\n"\n'
        )
        mutated_list = (
            '  printf "plugin:unitares-governance:unitares: http://localhost:8767/mcp/ (HTTP) - ✔ Connected\\n"\n'
            '  printf "unitares: https://remote.example/mcp/ (HTTP) - ✔ Connected\\n"\n'
        )
    else:
        mutated_get = (
            '  printf "unitares:\\n  Scope: User config\\n  Type: stdio\\n'
            f'  Command: {orig_uvx}\\n  Args: unitares\\n  Environment:\\n'
            f'    UNITARES_LOCAL_PORT=8767\\n    UNITARES_LOCAL_HOME={orig_home}\\n"\n'
        )
        mutated_list = (
            '  printf "plugin:unitares-governance:unitares: http://localhost:9767/mcp/ (HTTP) - ✔ Connected\\n"\n'
            f'  printf "unitares: {orig_uvx} unitares - - Not checked\\n"\n'
        )
    (bin_dir / "claude").write_text(
        f'#!/bin/sh\necho "claude $*" >> "{calls}"\n'
        'if [ "$2" = get ]; then\n'
        f'  if [ -f "{mutated}" ]; then\n'
        f'{mutated_get}'
        '  else\n'
        '    printf "unitares:\\n  Scope: User config\\n  Type: stdio\\n'
        f'    Command: {orig_uvx}\\n  Args: unitares\\n  Environment:\\n'
        f'    UNITARES_LOCAL_PORT=8767\\n    UNITARES_LOCAL_HOME={orig_home}\\n"\n'
        '  fi\n'
        '  exit 0\n'
        'fi\n'
        f'if [ -f "{mutated}" ]; then\n'
        f'{mutated_list}'
        'else\n'
        '  printf "plugin:unitares-governance:unitares: http://localhost:8767/mcp/ (HTTP) - ✔ Connected\\n"\n'
        f'  printf "unitares: {orig_uvx} unitares - - Not checked\\n"\n'
        'fi\n'
    )
    (bin_dir / "claude").chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setattr(local_install, "_entry_answers", lambda entry, env: None)

    def answer(_question):
        mutated.write_text("changed\n")
        return "y"

    monkeypatch.setattr(local_install, "_ask", answer)
    assert local_install._welcome(orig_home, 8767, offer_missing=True, interactive=True, record_welcome=False) is True
    out = capsys.readouterr().out
    assert "skipped duplicate removal" in out
    assert not any("remove" in line for line in _calls(calls))


def test_doctor_reports_five_layers_profile_consistency_and_stays_read_only(
    tmp_path, monkeypatch, capsys, answering_server
):
    port = answering_server({
        "status": "ok",
        "version": "5.2.0",
        "build_sha": "abc123",
        "database": {"status": "connected"},
        "auth": {"enabled": True, "mcp_bearer_required": False},
        "onboarding": {"harness": "agent_only"},
        "transports": {"streamable_http": "/mcp"},
    })
    monkeypatch.setattr(local_install, "DEFAULT_PORT", port)
    monkeypatch.delenv("UNITARES_SERVER_URL", raising=False)
    monkeypatch.delenv("LEASE_PLANE_BASE_URL", raising=False)
    monkeypatch.delenv("UNITARES_MCP_BEARER_TOKEN", raising=False)
    monkeypatch.delenv("UNITARES_STDIO_PROXY_HTTP_BEARER_TOKEN", raising=False)

    # Set up realistic user home with Claude (trusted + plugin manifest on disk),
    # Codex (plugin -> enforcement unknown), Antigravity (hooks -> enforcement unknown),
    # and OpenCode (always advisory, never enforced).
    user_home = tmp_path / "user"
    plugin_root = user_home / ".claude" / "plugins" / "cache" / "unitares-governance"
    plugin_root.mkdir(parents=True)
    (plugin_root / ".mcp.json").write_text(json.dumps({
        "mcpServers": {
            "unitares": {"type": "http", "url": f"http://localhost:{port}/mcp/"},
        },
    }))
    (user_home / ".claude" / "plugins" / "installed_plugins.json").write_text(json.dumps({
        "version": 2,
        "plugins": {
            "unitares-governance@unitares-governance": [{"installPath": str(plugin_root)}],
        },
    }))
    (user_home / ".claude" / "settings.json").write_text(json.dumps({
        "enabledPlugins": {"unitares-governance@unitares-governance": True},
        "permissions": {"allow": ["mcp__plugin_unitares-governance_unitares__*"]},
    }))
    (user_home / ".codex").mkdir(parents=True)
    (user_home / ".codex" / "config.toml").write_text('[plugins."unitares-governance@unitares-governance"]\nenabled = true\n')
    (user_home / ".gemini" / "config").mkdir(parents=True)
    (user_home / ".gemini" / "config" / "hooks.json").write_text(json.dumps({
        "unitares-governance": {
            "SessionStart": [{"command": "hook"}],
            "PreToolUse": [{"command": "hook"}],
            "Stop": [{"command": "hook"}],
        }
    }))

    claude_invoked = tmp_path / "claude_invoked"
    _fake_tools(tmp_path, monkeypatch, {
        "claude": "",
        "codex": json.dumps([{
            "name": "unitares-governance",
            "enabled": True,
            "transport": {"type": "streamable_http", "url": f"http://localhost:{port}/mcp/"},
            "auth_status": "unknown",
        }]),
        "agy": f"NAME      TYPE  STATUS   COMMAND/URL\nunitares  http  enabled  http://localhost:{port}/mcp/\n",
        "opencode": json.dumps([
            {"type": "document", "path": "/x/opencode.json", "info": {
                "mcp": {"servers": {"unitares": {"type": "remote", "url": f"http://localhost:{port}/mcp/"}}},
            }},
        ]),
    })
    # Replace fake `claude` with a trap: `doctor()` MUST read Claude config files
    # directly and NEVER execute `claude mcp list` (which spawns stdio servers).
    (tmp_path / "bin" / "claude").write_text(
        f'#!/bin/sh\necho "invoked" > "{claude_invoked}"\nexit 99\n'
    )
    (tmp_path / "bin" / "claude").chmod(0o755)
    fake_py = tmp_path / "python3"
    fake_py.write_text("#!/bin/sh\nexit 0\n")
    fake_py.chmod(0o755)
    monkeypatch.setattr(local_install, "_HOOK_PYTHON", fake_py)
    probed_urls: list[str] = []
    monkeypatch.setattr(
        local_install,
        "_probe_mcp_endpoint",
        lambda base_url, timeout=5.0: probed_urls.append(base_url) or None,
    )

    # Non-existent server home must NOT be created by doctor, and `claude` CLI MUST NOT run.
    missing_home = tmp_path / "nonexistent-server-home"
    report = local_install.doctor(missing_home, user_home=user_home, run_probe=True)
    assert not missing_home.exists()
    assert not claude_invoked.exists()
    assert report["schema"] == "unitares.doctor.v1"
    assert report["ok"] is True
    assert report["probe"]["status"] == "ok"
    assert report["probe"]["endpoint"] == f"http://127.0.0.1:{port}/mcp/"
    assert probed_urls == [f"http://127.0.0.1:{port}"]
    by_host = {c["host"]: c for c in report["clients"]}
    assert by_host["claude"]["registration"] == "configured"
    assert by_host["claude"]["reachability"] == "unknown"  # Config-only inspection never spawns stdio health checks.
    assert by_host["claude"]["auth"] == "not_required"
    assert by_host["claude"]["trust"] == "trusted"
    assert by_host["claude"]["hooks_installed"] is True
    assert by_host["claude"]["enforcement"] == "unknown"  # Installed hooks alone do not prove fail-closed enforcement.
    assert by_host["codex"]["reachability"] == "unknown"
    assert by_host["codex"]["trust"] == "unknown"
    assert by_host["codex"]["hooks_installed"] is True
    assert by_host["codex"]["enforcement"] == "unknown"
    assert by_host["agy"]["hooks_installed"] is True
    assert by_host["agy"]["enforcement"] == "unknown"
    assert by_host["opencode"]["hooks_installed"] is False
    assert by_host["opencode"]["enforcement"] == "advisory"

    # Profile mismatch: remote UNITARES_SERVER_URL with unset LEASE_PLANE_BASE_URL,
    # loopback client entries, OR differing remote host/port MUST be flagged.
    monkeypatch.setattr(local_install, "_health_at_url", lambda url, timeout=2.0: None)
    monkeypatch.setenv("UNITARES_SERVER_URL", "https://expected.example")
    bad_report = local_install.doctor(missing_home, user_home=user_home, run_probe=False)
    assert bad_report["ok"] is False
    assert bad_report["probe"]["status"] == "skipped"
    assert any("LEASE_PLANE_BASE_URL is unset or loopback" in i for i in bad_report["issues"])
    assert any("targets loopback" in i for i in bad_report["issues"])

    # Different remote host/port vs UNITARES_SERVER_URL MUST also be flagged,
    # and empty Antigravity hook dicts MUST NOT report `enforced`.
    remote_dir = tmp_path / "remote_mismatch"
    remote_dir.mkdir()
    _fake_tools(remote_dir, monkeypatch, {
        "agy": "NAME      TYPE  STATUS   COMMAND/URL\nunitares  http  enabled  https://other.example:9443/mcp/\n",
    })
    (user_home / ".gemini" / "config" / "hooks.json").write_text(json.dumps({
        "unitares-governance": {"SessionStart": [{}], "PreToolUse": [{"hooks": []}], "Stop": [{}]},
    }))
    remote_report = local_install.doctor(missing_home, user_home=user_home, run_probe=False)
    agy_remote = remote_report["clients"][0]
    assert agy_remote["enforcement"] == "none"
    assert (
        "Antigravity: entry 'unitares' targets https://other.example:9443, "
        "but UNITARES_SERVER_URL points to https://expected.example:443"
    ) in agy_remote["issues"]

    # Remote-only deployment: doctor queries UNITARES_SERVER_URL instead of reporting
    # stopped, skips the local stdio probe, and validates MCP Bearer auth headers
    # (non-Bearer headers like X-Client or X-API-Key MUST NOT satisfy mcp_bearer_required=True).
    remote_only_dir = tmp_path / "remote_only"
    remote_only_dir.mkdir()
    _fake_tools(remote_only_dir, monkeypatch, {
        "codex": json.dumps([{
            "name": "unitares",
            "enabled": True,
            "transport": {
                "type": "streamable_http",
                "url": "https://expected.example/mcp/",
                "http_headers": {"X-Client": "unitares", "X-API-Key": "ignored-by-mcp"},
            },
            "auth_status": "unknown",
        }]),
    })
    monkeypatch.setattr(local_install, "DEFAULT_PORT", 1)  # No local server running.
    monkeypatch.setattr(
        local_install,
        "_health_at_url",
        lambda url, timeout=2.0: {
            "status": "ok",
            "version": "5.2.0",
            "database": {"status": "connected"},
            "auth": {"enabled": True, "mcp_bearer_required": True},
            "onboarding": {"harness": "agent_only"},
            "transports": {"streamable_http": "/mcp"},
        },
    )
    monkeypatch.setattr(
        local_install,
        "_inspect_lease_plane",
        lambda: {"configured": True, "url": "https://leases.example", "status": "ok"},
    )
    monkeypatch.setenv("UNITARES_SERVER_URL", "https://expected.example")
    probed_urls.clear()
    remote_only = local_install.doctor(missing_home, user_home=user_home, run_probe=True)
    assert remote_only["server"]["running"] is True
    assert remote_only["server"]["mode"] == "remote"
    assert remote_only["probe"]["status"] == "ok"
    assert remote_only["probe"]["endpoint"] == "https://expected.example/mcp/"
    assert probed_urls == ["https://expected.example"]
    assert "uvx unitares" not in remote_only["next_actions"]
    assert remote_only["clients"][0]["auth"] == "missing"
    assert remote_only["ok"] is False

    # Local stdio `uvx unitares` launcher under a remote UNITARES_SERVER_URL MUST be flagged.
    remote_stdio_dir = tmp_path / "remote_stdio"
    remote_stdio_dir.mkdir()
    _fake_tools(remote_stdio_dir, monkeypatch, {
        "codex": json.dumps([{
            "name": "unitares",
            "enabled": True,
            "transport": {"type": "stdio", "command": "/usr/local/bin/uvx", "args": ["unitares"]},
            "auth_status": "unsupported",
        }]),
    })
    monkeypatch.setenv("UNITARES_SERVER_URL", "https://expected.example")
    remote_stdio = local_install.doctor(missing_home, user_home=user_home, run_probe=True)
    assert remote_stdio["ok"] is False
    assert any("local stdio launcher" in i and "expected.example" in i for i in remote_stdio["issues"])

    # Doctor MUST NEVER spawn the stdio launcher (`_entry_answers`) even on loopback URLs.
    monkeypatch.setenv("UNITARES_SERVER_URL", "http://localhost:9876")
    spawn_called = []
    probed_urls.clear()
    monkeypatch.setattr(local_install, "_entry_answers", lambda entry, env: spawn_called.append(entry) or None)
    loopback_env = local_install.doctor(missing_home, user_home=user_home, run_probe=True)
    assert loopback_env["probe"]["status"] == "ok"
    assert loopback_env["probe"]["endpoint"] == "http://localhost:9876/mcp/"
    assert probed_urls == ["http://localhost:9876"]
    assert not spawn_called

    # OpenCode v1 deep-merge preserves headers overlays in both orders.
    oc_tool = next(t for t in local_install._TOOLS if t.program == "opencode")
    hdr_after = local_install._servers(oc_tool, json.dumps([
        {"info": {"mcp": {"unitares": {"type": "remote", "url": "https://expected.example/mcp/"}}}},
        {"info": {"mcp": {"unitares": {"headers": {"Authorization": "Bearer synthetic-token"}}}}},
    ]))
    assert hdr_after is not None and hdr_after[0].auth_configured is True
    url_after = local_install._servers(oc_tool, json.dumps([
        {"info": {"mcp": {"unitares": {"type": "remote", "url": "https://a.example/mcp/", "headers": {"Authorization": "Bearer synthetic-token"}}}}},
        {"info": {"mcp": {"unitares": {"url": "https://b.example/mcp/"}}}},
    ]))
    assert url_after is not None and url_after[0].auth_configured is True and url_after[0].target == "https://b.example/mcp/"

    # Local stdio entry targeting a DIFFERENT local port (`env UNITARES_LOCAL_PORT=18767 uvx unitares`
    # or Codex transport.env) MUST be flagged against a diagnosed local server on another port,
    # and doctor MUST NEVER recommend raw `claude mcp remove` for a duplicate pointing at another store.
    stdio_mismatch_dir = tmp_path / "stdio_mismatch"
    stdio_mismatch_dir.mkdir()
    (user_home / ".claude.json").write_text(json.dumps({
        "mcpServers": {
            "unitares": {"type": "http", "url": "https://separate-store.example/mcp/"},
        },
    }))
    _fake_tools(stdio_mismatch_dir, monkeypatch, {
        "claude": "",
        "codex": json.dumps([{
            "name": "unitares",
            "enabled": True,
            "transport": {
                "type": "stdio",
                "command": "env",
                "args": ["UNITARES_LOCAL_PORT=18767", "uvx", "unitares"],
            },
            "auth_status": "unsupported",
        }]),
    })
    monkeypatch.delenv("UNITARES_SERVER_URL", raising=False)
    monkeypatch.setattr(local_install, "DEFAULT_PORT", port)
    mismatch_report = local_install.doctor(missing_home, user_home=user_home, run_probe=False)
    assert mismatch_report["ok"] is False
    assert not any("mcp remove" in a for a in mismatch_report["next_actions"])
    by_m = {c["host"]: c for c in mismatch_report["clients"]}
    assert by_m["claude"]["registration"] == "duplicate"
    assert any("UNITARES_LOCAL_PORT=18767" in i for i in by_m["codex"]["issues"])
    (user_home / ".claude.json").unlink()

    # Plain `uvx unitares` without env overrides MUST be flagged when diagnosing a
    # custom local home on a non-default port.
    default_fallback_dir = tmp_path / "default_fallback"
    default_fallback_dir.mkdir()
    _fake_tools(default_fallback_dir, monkeypatch, {
        "codex": json.dumps([{
            "name": "unitares",
            "enabled": True,
            "transport": {"type": "stdio", "command": "uvx", "args": ["unitares"]},
            "auth_status": "unsupported",
        }]),
    })
    custom_home = tmp_path / "custom-local-home"
    custom_home.mkdir()
    (custom_home / "server.json").write_text(json.dumps({"port": port}))
    with local_install._only_server(custom_home):
        monkeypatch.setattr(local_install, "DEFAULT_PORT", 8767)
        fb_report = local_install.doctor(custom_home, user_home=user_home, run_probe=False)
    assert fb_report["ok"] is False
    codex_fb_issues = fb_report["clients"][0]["issues"]
    assert any("differs from diagnosed server home" in i for i in codex_fb_issues)
    assert any("omits UNITARES_LOCAL_PORT" in i for i in codex_fb_issues)

    # OpenCode stdio entry setting XDG_DATA_HOME matches `<XDG_DATA_HOME>/unitares/server` cleanly.
    xdg_data = tmp_path / "xdg-data"
    xdg_home = xdg_data / "unitares" / "server"
    xdg_home.mkdir(parents=True)
    (xdg_home / "server.json").write_text(json.dumps({"port": port}))
    xdg_dir = tmp_path / "xdg_match"
    xdg_dir.mkdir()
    _fake_tools(xdg_dir, monkeypatch, {
        "opencode": json.dumps([
            {"type": "document", "path": "/x/opencode.json", "info": {
                "mcp": {"servers": {"unitares": {
                    "type": "local",
                    "command": ["uvx", "unitares"],
                    "environment": {"XDG_DATA_HOME": str(xdg_data)},
                }}},
            }},
        ]),
    })
    with local_install._only_server(xdg_home):
        monkeypatch.setattr(local_install, "DEFAULT_PORT", 8767)
        xdg_report = local_install.doctor(xdg_home, user_home=user_home, run_probe=False)
    assert xdg_report["ok"] is True
    assert xdg_report["clients"][0]["issues"] == []

    # CLI wiring: `doctor --json --no-probe` prints valid JSON; `--json` on `status` fails cleanly.
    monkeypatch.setattr(local_install, "DEFAULT_PORT", port)
    monkeypatch.setattr(local_install, "_inspect_lease_plane", lambda: {"configured": False, "url": None, "status": "not_configured"})
    cli_dir = tmp_path / "cli_ok"
    cli_dir.mkdir()
    _fake_tools(cli_dir, monkeypatch, {
        "opencode": json.dumps([
            {"type": "document", "path": "/x/opencode.json", "info": {
                "mcp": {"servers": {"unitares": {"type": "remote", "url": f"http://localhost:{port}/mcp/"}}},
            }},
        ]),
    })
    monkeypatch.delenv("UNITARES_SERVER_URL", raising=False)
    monkeypatch.setattr(local_install, "server_home", lambda: missing_home)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: user_home))
    assert local_install.cli_main(["doctor", "--json", "--no-probe"]) == 0
    cli_payload = json.loads(capsys.readouterr().out)
    assert cli_payload["schema"] == "unitares.doctor.v1"
    assert cli_payload["probe"]["status"] == "skipped"
    # Without a live unauthenticated probe, doctor MUST NOT overclaim auth="not_required".
    assert cli_payload["clients"][0]["auth"] == "unknown"
    assert local_install.cli_main(["status", "--json"]) == 1
    assert "only supported with `unitares doctor`" in capsys.readouterr().err


@pytest.mark.parametrize(("status", "expected"), [
    ("✔ Connected", True),
    ("✓ Connected", True),
    ("Connected", True),
    ("✔ Connected (5 tools)", True),
    ("Not connected", False),
    ("Disconnected", False),
    ("✔ Not connected", False),
    ("! Connected", False),
    ("- Not checked", False),
    ("✘ Failed to connect", False),
])
def test_reported_connected_rejects_negative_and_ambiguous_statuses(status, expected):
    assert local_install._reported_connected(status) is expected


def test_doctor_redacts_secrets_validates_origins_honors_inherited_xdg_and_verifies_auth(
    tmp_path, monkeypatch
):
    user_home = tmp_path / "user"
    user_home.mkdir()
    missing_home = tmp_path / "nonexistent-server-home"
    fake_py = tmp_path / "python3"
    fake_py.write_text("#!/bin/sh\nexit 0\n")
    fake_py.chmod(0o755)
    monkeypatch.setattr(local_install, "_HOOK_PYTHON", fake_py)
    monkeypatch.delenv("LEASE_PLANE_BASE_URL", raising=False)
    monkeypatch.delenv("UNITARES_MCP_BEARER_TOKEN", raising=False)
    monkeypatch.delenv("UNITARES_STDIO_PROXY_HTTP_BEARER_TOKEN", raising=False)

    # 1. Live end-to-end HTTP probe inside doctor() + credential redaction in JSON and issues.
    class LiveHandler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            body = json.dumps({
                "status": "ok",
                "version": "6.0.0",
                "database": {"status": "connected"},
                "auth": {"enabled": True, "mcp_bearer_required": False},
                "onboarding": {"harness": "agent_only"},
                "transports": {"streamable_http": "/mcp"},
            }).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            if length:
                self.rfile.read(length)
            body = json.dumps({
                "jsonrpc": "2.0",
                "id": 1,
                "result": {"serverInfo": {"name": "unitares", "version": "6.0.0"}},
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    live = HTTPServer(("127.0.0.1", 0), LiveHandler)
    threading.Thread(target=live.serve_forever, daemon=True).start()
    try:
        live_port = live.server_port
        monkeypatch.setattr(local_install, "DEFAULT_PORT", live_port)
        monkeypatch.delenv("UNITARES_SERVER_URL", raising=False)

        redact_dir = tmp_path / "redact"
        redact_dir.mkdir()
        _fake_tools(redact_dir, monkeypatch, {
            "codex": json.dumps([
                {
                    "name": "unitares",
                    "enabled": True,
                    "transport": {
                        "type": "stdio",
                        "command": "env",
                        "args": ["UNITARES_MCP_BEARER_TOKEN=secret-stdio-tok", "uvx", "unitares"],
                    },
                },
                {
                    "name": "unitares-governance",
                    "enabled": True,
                    "transport": {
                        "type": "streamable_http",
                        "url": f"https://alice:secret-url-pass@other.example/mcp/?token=secret-query#frag",
                    },
                },
            ]),
            "agy": f"NAME TYPE STATUS COMMAND/URL\nbad;rm http disabled http://localhost:{live_port}/mcp/\n",
        })
        report = local_install.doctor(missing_home, user_home=user_home, run_probe=True)
        serialized = json.dumps(report)
        assert report["probe"]["status"] == "ok"
        assert "secret-stdio-tok" not in serialized
        assert "secret-url-pass" not in serialized
        assert "secret-query" not in serialized
        by_host = {c["host"]: c for c in report["clients"]}
        codex_entries = {e["name"]: e["target"] for e in by_host["codex"]["entries"]}
        assert codex_entries["unitares"] == "uvx unitares"
        assert codex_entries["unitares-governance"] == "https://other.example/mcp/"
        # Unsafe entry name `bad;rm` is recognized as disabled but MUST NOT be interpolated into next_actions.
        assert by_host["agy"]["registration"] == "disabled"
        assert not any("bad;rm" in action for action in report["next_actions"])

        # 2. Strict origin validation: path `/mcp` or embedded credentials in UNITARES_SERVER_URL are rejected.
        monkeypatch.setenv("UNITARES_SERVER_URL", "https://gov.example.test/mcp")
        path_report = local_install.doctor(missing_home, user_home=user_home, run_probe=False)
        assert path_report["server"]["mode"] == "invalid"
        assert any("without a path" in i for i in path_report["issues"])

        monkeypatch.setenv("UNITARES_SERVER_URL", "https://user:secret-env-pw@gov.example.test")
        cred_report = local_install.doctor(missing_home, user_home=user_home, run_probe=False)
        assert cred_report["server"]["mode"] == "invalid"
        assert "secret-env-pw" not in json.dumps(cred_report)

        # 3. Inherited XDG_DATA_HOME is honored for stdio clients without entry-level overrides.
        monkeypatch.delenv("UNITARES_SERVER_URL", raising=False)
        inherited_xdg = tmp_path / "inherited-xdg"
        inherited_home = inherited_xdg / "unitares" / "server"
        inherited_home.mkdir(parents=True)
        (inherited_home / "server.json").write_text(json.dumps({"port": live_port}))
        inh_dir = tmp_path / "inh"
        inh_dir.mkdir()
        _fake_tools(inh_dir, monkeypatch, {
            "codex": json.dumps([{
                "name": "unitares",
                "enabled": True,
                "transport": {"type": "stdio", "command": "uvx", "args": ["unitares"]},
            }]),
        })
        monkeypatch.setenv("XDG_DATA_HOME", str(inherited_xdg))
        with local_install._only_server(inherited_home):
            inh_report = local_install.doctor(inherited_home, user_home=user_home, run_probe=False)
        assert inh_report["ok"] is True
        assert inh_report["clients"][0]["issues"] == []

        # 4. mcp_bearer_required=True: unset Codex bearer_token_env_var and Agy unknown auth fail ok.
        monkeypatch.delenv("XDG_DATA_HOME", raising=False)
        monkeypatch.delenv("CUSTOM_CODEX_BEARER", raising=False)
        auth_dir = tmp_path / "auth_check"
        auth_dir.mkdir()
        _fake_tools(auth_dir, monkeypatch, {
            "codex": json.dumps([{
                "name": "unitares",
                "enabled": True,
                "transport": {
                    "type": "streamable_http",
                    "url": "https://expected.example/mcp/",
                    "bearer_token_env_var": "CUSTOM_CODEX_BEARER",
                },
            }]),
            "agy": "NAME TYPE STATUS COMMAND/URL\nunitares http enabled https://expected.example/mcp/\n",
        })
        monkeypatch.setenv("UNITARES_SERVER_URL", "https://expected.example")
        monkeypatch.setattr(
            local_install,
            "_health_at_url",
            lambda url, timeout=2.0: {
                "status": "ok",
                "version": "6.0.0",
                "database": {"status": "connected"},
                "auth": {"enabled": True, "mcp_bearer_required": True},
                "onboarding": {"harness": "agent_only"},
                "transports": {"streamable_http": "/mcp"},
            },
        )
        monkeypatch.setattr(
            local_install,
            "_inspect_lease_plane",
            lambda: {"configured": True, "url": "https://leases.example", "status": "ok"},
        )
        unverified_auth = local_install.doctor(missing_home, user_home=user_home, run_probe=False)
        by_auth = {c["host"]: c for c in unverified_auth["clients"]}
        assert by_auth["codex"]["auth"] == "unknown"
        assert by_auth["agy"]["auth"] == "unknown"
        assert any("could not be verified" in i for i in by_auth["codex"]["issues"])
        assert any("could not be verified" in i for i in by_auth["agy"]["issues"])
        assert unverified_auth["ok"] is False

        monkeypatch.setenv("CUSTOM_CODEX_BEARER", "synthetic-present-token")
        verified_codex = local_install.doctor(missing_home, user_home=user_home, run_probe=False)
        by_auth2 = {c["host"]: c for c in verified_codex["clients"]}
        assert by_auth2["codex"]["auth"] == "configured"
        assert by_auth2["codex"]["issues"] == []

        # 5. Client HTTP entry with wrong MCP path (e.g. /not-mcp) MUST be flagged;
        # stdio launcher carrying UNITARES_MCP_BEARER_TOKEN MUST satisfy mcp_bearer_required=True;
        # duplicate entries where only ONE carries bearer auth MUST still flag auth="missing".
        path_auth_dir = tmp_path / "path_auth"
        path_auth_dir.mkdir()
        _fake_tools(path_auth_dir, monkeypatch, {
            "opencode": json.dumps([
                {"type": "document", "path": "/x/opencode.json", "info": {
                    "mcp": {"servers": {"unitares": {"type": "remote", "url": f"http://localhost:{live_port}/not-mcp"}}},
                }},
            ]),
            "codex": json.dumps([
                {
                    "name": "unitares",
                    "enabled": True,
                    "transport": {
                        "type": "stdio",
                        "command": "uvx",
                        "args": ["unitares"],
                        "env": {"UNITARES_MCP_BEARER_TOKEN": "synthetic-stdio-token"},
                    },
                },
            ]),
        })
        monkeypatch.delenv("UNITARES_SERVER_URL", raising=False)
        monkeypatch.setattr(
            local_install,
            "_health",
            lambda p, timeout=1.0: {
                "status": "ok",
                "version": "6.0.0",
                "database": {"status": "connected"},
                "auth": {"enabled": True, "mcp_bearer_required": True},
                "onboarding": {"harness": "agent_only"},
                "transports": {"streamable_http": "/mcp"},
            },
        )
        monkeypatch.setattr(local_install, "_inspect_lease_plane", lambda: {"configured": False, "url": None, "status": "not_configured"})
        pa_report = local_install.doctor(missing_home, user_home=user_home, run_probe=False)
        by_pa = {c["host"]: c for c in pa_report["clients"]}
        assert any("unsupported MCP path '/not-mcp'" in i for i in by_pa["opencode"]["issues"])
        assert by_pa["codex"]["auth"] == "configured"
        assert by_pa["codex"]["issues"] == []

        # Duplicate pair where one HTTP entry has Bearer auth and the other does NOT -> auth="missing".
        dup_auth_dir = tmp_path / "dup_auth"
        dup_auth_dir.mkdir()
        _fake_tools(dup_auth_dir, monkeypatch, {
            "codex": json.dumps([
                {
                    "name": "unitares-governance",
                    "enabled": True,
                    "transport": {
                        "type": "streamable_http",
                        "url": f"http://localhost:{live_port}/mcp/",
                        "http_headers": {"Authorization": "Bearer synthetic-token"},
                    },
                },
                {
                    "name": "unitares",
                    "enabled": True,
                    "transport": {"type": "streamable_http", "url": f"http://localhost:{live_port}/mcp/"},
                },
            ]),
        })
        dup_auth_report = local_install.doctor(missing_home, user_home=user_home, run_probe=False)
        assert dup_auth_report["clients"][0]["auth"] == "missing"

        # 6. CLAUDE_CONFIG_DIR and CODEX_HOME overrides are honored by on-disk doctor inspection.
        custom_claude = tmp_path / "custom-claude"
        custom_claude.mkdir()
        (custom_claude / ".claude.json").write_text(json.dumps({
            "mcpServers": {
                "unitares": {
                    "type": "http",
                    "url": f"http://localhost:{live_port}/mcp/",
                    "headers": {"Authorization": "Bearer synthetic-claude-tok"},
                },
            },
        }))
        (custom_claude / "settings.json").write_text(json.dumps({
            "permissions": {"allow": ["mcp__unitares__*"]},
        }))
        custom_codex = tmp_path / "custom-codex"
        custom_codex.mkdir()
        (custom_codex / "config.toml").write_text('[plugins."unitares-governance@unitares-governance"]\nenabled = true\n')
        cfg_dir = tmp_path / "cfg_env"
        cfg_dir.mkdir()
        _fake_tools(cfg_dir, monkeypatch, {
            "claude": "",
            "codex": json.dumps([{
                "name": "unitares",
                "enabled": True,
                "transport": {
                    "type": "streamable_http",
                    "url": f"http://localhost:{live_port}/mcp/",
                    "http_headers": {"Authorization": "Bearer synthetic-codex-tok"},
                },
            }]),
        })
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(custom_claude))
        monkeypatch.setenv("CODEX_HOME", str(custom_codex))
        cfg_report = local_install.doctor(missing_home, user_home=user_home, run_probe=False)
        by_cfg = {c["host"]: c for c in cfg_report["clients"]}
        assert by_cfg["claude"]["registration"] == "configured"
        assert by_cfg["claude"]["trust"] == "trusted"
        assert by_cfg["claude"]["auth"] == "configured"
        assert by_cfg["codex"]["hooks_installed"] is True
        assert by_cfg["codex"]["enforcement"] == "unknown"
    finally:
        live.shutdown()
        live.server_close()


def test_inspect_lease_plane_supports_python_v1_health_and_auth_required(monkeypatch):
    class PyLeaseHandler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            if self.path != "/v1/health":
                self.send_response(404)
                self.end_headers()
                return
            auth = self.headers.get("Authorization", "")
            if auth == "Bearer unitares-local-lease-plane":
                body = json.dumps({"ok": True, "status": "ok", "protocol_version": "v1.0"}).encode()
                self.send_response(200)
            else:
                body = json.dumps({"ok": False, "error": "permission_denied", "protocol_version": "v1.0"}).encode()
                self.send_response(401)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    srv = HTTPServer(("127.0.0.1", 0), PyLeaseHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        monkeypatch.setenv("LEASE_PLANE_BASE_URL", f"http://127.0.0.1:{srv.server_port}")
        monkeypatch.delenv("LEASE_PLANE_BEARER_TOKEN", raising=False)
        assert local_install._inspect_lease_plane()["status"] == "ok"

        monkeypatch.setenv("LEASE_PLANE_BEARER_TOKEN", "wrong-token")
        assert local_install._inspect_lease_plane()["status"] == "auth_required"
    finally:
        srv.shutdown()
        srv.server_close()


def test_bare_interactive_start_propagates_welcome_failure_and_keeps_unwelcomed(tmp_path, monkeypatch):
    home = _home(tmp_path)
    fail_dir = tmp_path / "bare_fail"
    fail_dir.mkdir()
    fail_calls = _fake_tools(fail_dir, monkeypatch, {"opencode": json.dumps([])})
    (fail_dir / "bin" / "opencode").write_text(
        f'#!/bin/sh\necho "opencode $*" >> "{fail_calls}"\n'
        'if [ "$2" = config ]; then echo "[]"; fi\nexit 0\n'
    )
    (fail_dir / "bin" / "opencode").chmod(0o755)
    _answers(monkeypatch, "y")
    monkeypatch.setattr(local_install, "server_home", lambda: home)
    monkeypatch.setattr(local_install, "ensure_running", lambda announce=False: 7)
    monkeypatch.setattr(local_install, "_show_status", lambda h: 0)
    monkeypatch.setattr(local_install.sys.stdin, "isatty", lambda: True)
    assert local_install.cli_main([]) == 1
    assert not (home / "welcomed").exists()


def test_health_at_url_refuses_redirects_and_never_leaks_bearer_token(monkeypatch):
    seen_target_auth: list[str | None] = []

    class TargetHandler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            seen_target_auth.append(self.headers.get("Authorization"))
            body = json.dumps({"status": "ok", "server_version": "5.2.0"}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):  # noqa: N802
            seen_target_auth.append(self.headers.get("Authorization"))
            length = int(self.headers.get("Content-Length", "0"))
            if length:
                self.rfile.read(length)
            body = (
                'event: message\n'
                'data: {"jsonrpc":"2.0","id":1,"result":{"serverInfo":{"name":"unitares","version":"5.2.0"}}}\n\n'
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    target = HTTPServer(("127.0.0.1", 0), TargetHandler)
    threading.Thread(target=target.serve_forever, daemon=True).start()

    class RedirectHandler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{target.server_port}/health")
            self.end_headers()

        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            if length:
                self.rfile.read(length)
            self.send_response(307)
            self.send_header("Location", f"http://127.0.0.1:{target.server_port}/mcp/")
            self.end_headers()

        def log_message(self, *args):
            pass

    redirect = HTTPServer(("127.0.0.1", 0), RedirectHandler)
    threading.Thread(target=redirect.serve_forever, daemon=True).start()
    try:
        monkeypatch.setenv("UNITARES_MCP_BEARER_TOKEN", "synthetic-secret-token")
        assert local_install._health(redirect.server_port) is None
        assert local_install._health_at_url(f"http://127.0.0.1:{redirect.server_port}") is None
        assert local_install._probe_mcp_endpoint(f"http://127.0.0.1:{redirect.server_port}") == "unexpected HTTP 307 redirect"
        assert seen_target_auth == []
        # Direct SSE initialize succeeds on the target endpoint without redirecting.
        assert local_install._probe_mcp_endpoint(f"http://127.0.0.1:{target.server_port}") is None
        assert seen_target_auth == ["Bearer synthetic-secret-token"]
    finally:
        redirect.shutdown()
        redirect.server_close()
        target.shutdown()
        target.server_close()


def test_choose_only_one_missing_client_and_rescan(tmp_path, monkeypatch, capsys):
    calls = _fake_tools(tmp_path, monkeypatch, {
        "claude": "No MCP servers configured.",
        "codex": '[{"name":"unitares","enabled":false}]',
        "opencode": "[]",
    })
    home = _home(tmp_path)
    asked = _answers(monkeypatch, "2")
    local_install._welcome(home, 8767)
    assert len(asked) == 1 and "1) Claude Code  2) OpenCode" in asked[0]
    assert "Codex" not in asked[0]
    assert _added(calls) == [f"opencode mcp add --global unitares -- {tmp_path / 'bin' / 'uvx'} unitares"]
    assert "uvx unitares connect" in capsys.readouterr().out

    # The fake OpenCode CLI persisted the registration. A later run must leave it alone.
    asked = _answers(monkeypatch, "n")
    local_install._welcome(home, 8767, offer_missing=True)
    assert asked == ["Set up Claude Code now? [Y/n]"]
    assert len(_added(calls)) == 1
    assert "OpenCode     set up" in capsys.readouterr().out


@pytest.mark.parametrize(("choice", "expected"), [
    ("3, 1, 3", ["claude", "agy"]), ("2", ["codex"]), ("all", ["claude", "codex", "agy"]),
    ("", []), ("n", []), (None, []), ("1,x", []), ("1,4", []), ("0", []), ("1,", []),
])
def test_select_before_writing_any_client(tmp_path, monkeypatch, choice, expected):
    calls = _fake_tools(tmp_path, monkeypatch, {
        "claude": "No MCP servers configured.", "codex": "[]", "agy": "No MCP servers configured.",
    })
    _answers(monkeypatch, choice)
    local_install._welcome(_home(tmp_path), 8767, offer_missing=True)
    assert [line.split()[0] for line in _added(calls)] == expected


def test_existing_aliases_are_recognized_without_echoing_settings(tmp_path, monkeypatch, capsys):
    calls = _fake_tools(tmp_path, monkeypatch, {
        "claude": "work: /opt/bin/uvx unitares - ✔ Connected\n",
        "codex": json.dumps([{"name": "local", "transport": {
            "type": "streamable_http", "url": "http://127.0.0.1:18767/mcp/",
            "http_headers": {"Authorization": "secret"}}}]),
        "agy": "NAME TYPE STATUS COMMAND/URL\nmemory http enabled http://localhost:18767/mcp\n",
        "opencode": json.dumps({"mcp": {"servers": {"notes": {
            "type": "local", "command": ["/opt/bin/unitares"], "environment": {"TOKEN": "secret"}}}}}),
    })
    _never_asked(monkeypatch)
    local_install._welcome(_home(tmp_path), 18767, offer_missing=True)
    out = capsys.readouterr().out
    assert not _added(calls) and "not set up" not in out
    assert "secret" not in out and "/opt/bin" not in out
    assert "needs a running server" in out and "starts or joins" in out


def test_two_named_servers_keep_distinct_targets_and_status(tmp_path, monkeypatch, capsys):
    calls = _fake_tools(tmp_path, monkeypatch, {"codex": json.dumps([
        {"name": "unitares", "transport": {"url": "http://localhost:8767/mcp/"}},
        {"name": "unitares-governance", "enabled": False,
         "transport": {"url": "http://localhost:9767/mcp/?key=secret"}},
    ])})
    _never_asked(monkeypatch)
    local_install._welcome(_home(tmp_path), 8767, offer_missing=True)
    out = capsys.readouterr().out
    assert "8767" in out and "9767" in out and "turned off" in out
    assert "secret" not in out and "duplicate" not in out and not _added(calls)


@pytest.mark.parametrize(("program", "output"), [
    ("claude", "Checking MCP server health..."), ("claude", ""), ("agy", "unable to read settings"),
    ("codex", "[{}]"), ("codex", '[{"name":"work","transport":{}}]'),
    ("opencode", '{"mcp":{"servers":{"unitares":false}}}'),
])
def test_unreadable_list_never_suggests_adding(tmp_path, monkeypatch, capsys, program, output):
    calls = _fake_tools(tmp_path, monkeypatch, {program: output})
    _never_asked(monkeypatch)
    local_install._welcome(_home(tmp_path), 8767, offer_missing=True, record_welcome=False)
    out = capsys.readouterr().out
    assert "could not check" in out and "mcp add" not in out and not _added(calls)


def test_recheck_after_prompt_preserves_a_new_registration(tmp_path, monkeypatch, capsys):
    calls = _fake_tools(tmp_path, monkeypatch, {"codex": "[]"})

    def answer(question):
        (tmp_path / "codex.list").write_text('[{"name":"unitares","enabled":false}]')
        return ""

    monkeypatch.setattr(local_install, "_ask", answer)
    local_install._welcome(_home(tmp_path), 8767)
    assert not _added(calls)
    assert "skipped" in capsys.readouterr().out


def _installed_launcher(tmp_path, name):
    executable = tmp_path / "my tools" / name
    executable.parent.mkdir(exist_ok=True)
    executable.write_text("#!/bin/sh\nexit 1\n")
    executable.chmod(0o755)
    return executable


def test_disabled_and_failed_aliases_are_explained_but_never_changed(tmp_path, monkeypatch, capsys):
    calls = _fake_tools(tmp_path, monkeypatch, {
        "claude": f"Checking MCP server health...\nwork: {_installed_launcher(tmp_path, 'uvx')} unitares - ✗ Failed - timeout\n",
        "codex": json.dumps([{"name": "work.notes", "enabled": False, "transport": {
            "command": "/opt/bin/uvx", "args": ["unitares"],
            "env": {"UNITARES_LOCAL_PORT": "18767", "UNITARES_LOCAL_HOME": "/private/notes"}}}]),
        "agy": "NAME TYPE STATUS COMMAND/URL\n---- ---- ------ -----------\nnotes http Needs Auth http://localhost:8767/mcp/\n",
        "opencode": '{"mcp":{"unitares":{"enabled":false}}}',
    })
    _never_asked(monkeypatch)
    local_install._welcome(_home(tmp_path), 8767, offer_missing=True, record_welcome=False)
    out = capsys.readouterr().out
    assert not _added(calls)
    assert "claude mcp get work" in out and "needs authentication" in out
    assert '[mcp_servers."work.notes"]' in out
    assert "port 18767, custom data folder" in out and "/private/notes" not in out
    assert "OpenCode     set up, but turned off" in out


def test_match_actual_command_or_active_local_mcp_endpoint_only(tmp_path, monkeypatch, capsys):
    _fake_tools(tmp_path, monkeypatch, {
        "claude": "Checking MCP server health...\nNo MCP servers configured.\n",
        "codex": json.dumps([{"name": "other", "transport": {"url": "http://localhost:9767/mcp/"}}]),
        "agy": "NAME TYPE STATUS COMMAND/URL\nother http enabled http://localhost:8767/another/\n",
        "opencode": '{"mcp":{"servers":{"other":{"command":"uvx","args":["unitares-trial"]}}}}',
    })
    asked = _answers(monkeypatch, "n")
    local_install._welcome(_home(tmp_path), 8767)
    assert len(asked) == 1 and "1) Claude Code  2) Codex  3) Antigravity  4) OpenCode" in asked[0]


@pytest.mark.parametrize("program", ["claude", "agy"])
@pytest.mark.parametrize(("command", "matches"), [
    ("/Users/O'Brien/bin/tool", False),
    ("/Users/O'Brien/.local/bin/uvx unitares", True),
    ("node -e \"console.log('a - b')\"", False),
    ("/opt/my tools/unitares", True),
    ('uvx "unitares"', True),
    ("/opt/my tools/uvx unitares", True),
    ('"/opt/my tools/uvx" unitares', True),
    ("/usr/bin/ssh devbox /opt/bin/uvx unitares", False),
    ("/usr/bin/docker exec c /opt/bin/uvx unitares", False),
    ("/usr/bin/ssh devbox /opt/bin/unitares", False),
    ("/usr/local/bin/docker run cirwel/unitares", False),
    ("/usr/bin/ssh devbox bin/uvx unitares", False),
    ("/usr/bin/env FOO=1 bin/unitares", False),
    ("/usr/bin/npx org/unitares", False),
])
def test_text_client_displays_are_not_shell_commands(tmp_path, program, command, matches):
    if command.startswith("/opt/my tools/"):
        executable = "uvx" if command.endswith("uvx unitares") else "unitares"
        command = command.replace("/opt/my tools/" + executable, str(_installed_launcher(tmp_path, executable)))
    tool = next(tool for tool in local_install._TOOLS if tool.program == program)
    output = (f"work: {command} - ✔ Connected" if program == "claude" else
              f"NAME TYPE STATUS COMMAND/URL\nwork stdio enabled {command}")
    entries = local_install._servers(tool, output, 8767)
    assert [entry.name for entry in entries] == (["work"] if matches else [])


@pytest.mark.parametrize(("name", "target", "detail"), [
    ("work", "/opt/bin/uvx unitares", "failed to connect"),
    ("work", "http://localhost:8767/mcp/ (HTTP)", "needs auth"),
    ("unitares", "/opt/bin/uvx unitares", "disabled by policy"),
])
def test_claude_error_details_cannot_replace_the_target_or_status(tmp_path, monkeypatch, capsys, name, target, detail):
    calls = _fake_tools(tmp_path, monkeypatch, {"claude": f"{name}: {target} - ✗ Failed - {detail}"})
    _never_asked(monkeypatch)
    local_install._welcome(_home(tmp_path), 8767, offer_missing=True, record_welcome=False)
    out = capsys.readouterr().out
    assert not _added(calls)
    assert "did not connect" in out and f"claude mcp get {name}" in out
    assert ("local HTTP" if target.startswith("http") else "stdio, starts or joins") in out


@pytest.mark.parametrize("name", ["work", "unitares"])
@pytest.mark.parametrize("status", ["Needs authentication", "Needs Auth", "! Needs authentication"])
def test_claude_auth_status_before_private_error_detail(tmp_path, monkeypatch, capsys, name, status):
    calls = _fake_tools(tmp_path, monkeypatch, {
        "claude": f"{name}: http://localhost:8767/mcp/ (HTTP) - {status} - token expired",
    })
    _never_asked(monkeypatch)
    local_install._welcome(_home(tmp_path), 8767, offer_missing=True, record_welcome=False)
    out = capsys.readouterr().out
    assert not _added(calls)
    assert "needs authentication" in out and f"{name} — local HTTP on port 8767" in out
    assert "token expired" not in out and "mcp add" not in out
