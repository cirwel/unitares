"""``unitares``: the whole server from one install, with its own database.

One command does everything a person needs:

- An agent runs it as a local (stdio) MCP server. The first agent starts the
  shared server; later ones join it. If UNITARES is already running on this
  machine, however it was installed, the agent joins that one instead.
- Typed in a terminal, it starts the server and prints the dashboard address.

``unitares status`` and ``unitares stop`` are the only other commands.

Everything lives in one directory (``$XDG_DATA_HOME/unitares/server``): the
database, the server's own data and its log. The database is a private
PostgreSQL from the ``pixeltable-pgserver`` package. It listens on a socket
inside that directory and on no network port.

This module imports only the standard library at the top, so joining a running
server does not load it.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import time
from typing import Any, Iterator
import urllib.error
import urllib.request

DEFAULT_PORT = 8767
DATABASE = "unitares"
START_TIMEOUT_S = 120.0
PACKAGE_ROOT = Path(__file__).resolve().parent.parent

# What the server needs beside its code. It is copied into the home directory
# because the server keeps its data next to itself, and a package environment is
# replaced on every update.
_PROGRAM_TREES = ("src", "config", "governance_core", "db/postgres", "dashboard", "skills")
_PROGRAM_FILES = ("VERSION",)
_IGNORED = shutil.ignore_patterns("__pycache__", "*.pyc", "node_modules", "tests")

# Extensions the private PostgreSQL does not carry. pg_trgm and uuid-ossp have no
# user in the schema. pgcrypto is called by two API-key functions nothing uses on
# this route. age backs graph traversal, which the postgres knowledge backend
# does without.
_ABSENT_EXTENSIONS = ("age", "pgcrypto", "pg_trgm", "uuid-ossp")
_CREATE_ABSENT_EXTENSION = re.compile(
    r'^[ \t]*CREATE EXTENSION IF NOT EXISTS[ \t]+"?(?:' + "|".join(_ABSENT_EXTENSIONS) + r')"?[^;]*;',
    re.IGNORECASE | re.MULTILINE,
)


class LocalInstallError(RuntimeError):
    """Something the person running the command can read and act on."""


def server_home() -> Path:
    override = os.environ.get("UNITARES_LOCAL_HOME", "").strip()
    if override:
        return Path(override).expanduser()
    base = os.environ.get("XDG_DATA_HOME", "").strip()
    root = Path(base).expanduser() if base else Path.home() / ".local" / "share"
    return root / "unitares" / "server"


# --- finding a running server -------------------------------------------------


def _health(port: int, timeout: float = 1.0) -> dict[str, Any] | None:
    """The /health answer of a UNITARES server on this port, or None."""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=timeout) as reply:
            body = reply.read(65536)
    except urllib.error.HTTPError as exc:
        body = exc.read(65536)
    except (OSError, ValueError):
        return None
    try:
        data = json.loads(body)
    except ValueError:
        return None
    # Something else can own the port; only UNITARES names its server version.
    return data if isinstance(data, dict) and ("server_version" in data or "version" in data) else None


def _ready(port: int) -> bool:
    data = _health(port)
    return data is not None and data.get("status") != "warming_up"


def _record(home: Path) -> dict[str, Any]:
    try:
        data = json.loads((home / "server.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def running_port(home: Path) -> int | None:
    """Port of the server to join: this install's, else one already on 8767."""
    port = _record(home).get("port")
    if isinstance(port, int) and _health(port) is not None:
        return port
    if "UNITARES_LOCAL_PORT" not in os.environ and _health(DEFAULT_PORT) is not None:
        return DEFAULT_PORT
    return None


# --- starting the server ------------------------------------------------------


def _program_digest(root: Path) -> str:
    digest = hashlib.sha256()
    for tree in _PROGRAM_TREES:
        for path in sorted((root / tree).rglob("*")):
            if path.is_file() and "__pycache__" not in path.parts and "node_modules" not in path.parts:
                digest.update(str(path.relative_to(root)).encode())
                digest.update(path.read_bytes())
    return digest.hexdigest()[:16]


def install_program(home: Path, root: Path = PACKAGE_ROOT) -> Path:
    """Copy this version's program into the home directory, once per version."""
    missing = [tree for tree in _PROGRAM_TREES if not (root / tree).is_dir()]
    if missing:
        raise LocalInstallError(f"this install is incomplete; missing: {', '.join(missing)}")
    data = home / "data"
    data.mkdir(parents=True, exist_ok=True)
    apps = home / "app"
    target = apps / _program_digest(root)
    if not target.is_dir():
        partial = apps / f".{target.name}.{os.getpid()}"
        shutil.rmtree(partial, ignore_errors=True)
        for tree in _PROGRAM_TREES:
            shutil.copytree(root / tree, partial / tree, ignore=_IGNORED)
        for name in _PROGRAM_FILES:
            if (root / name).is_file():
                shutil.copy2(root / name, partial / name)
        (partial / "data").symlink_to(data, target_is_directory=True)
        partial.rename(target)
    for old in apps.iterdir():
        if old != target:
            shutil.rmtree(old, ignore_errors=True)
    return target


def _postgres_tool(name: str) -> str:
    import pixeltable_pgserver

    return str(Path(pixeltable_pgserver.__file__).parent / "pginstall" / "bin" / name)


def _psql(server: Any, sql: str, *, database: str = DATABASE, label: str = "") -> str:
    result = subprocess.run(
        [_postgres_tool("psql"), "-X", "-q", "-At", "-v", "ON_ERROR_STOP=1", server.get_uri(database)],
        input=sql, text=True, capture_output=True, check=False,
    )
    if result.returncode != 0:
        errors = [line for line in result.stderr.splitlines() if "ERROR" in line] or [result.stderr.strip()]
        raise LocalInstallError(f"database step failed{f' ({label})' if label else ''}: {errors[0][:300]}")
    return result.stdout.strip()


def _bundled_sql(path: Path) -> str:
    # Function bodies that name an absent extension are stored, not checked.
    return "SET check_function_bodies = off;\n" + _CREATE_ABSENT_EXTENSION.sub(
        "-- not in the private database", path.read_text(encoding="utf-8")
    )


def _numbered(migrations: Path) -> list[tuple[int, Path]]:
    found = []
    for path in migrations.glob("*.sql"):
        prefix = path.name.split("_", 1)[0]
        if prefix.isdigit():
            found.append((int(prefix), path))
    return sorted(found)


def prepare_database(server: Any, sql_root: Path, home: Path) -> None:
    """Create the schema on first use; apply new migrations after an update.

    Same order as db/postgres/docker-initdb.sh. The server is not running, so
    nothing else writes while a migration does.
    """
    migrations = _numbered(sql_root / "migrations")
    if _psql(server, f"SELECT 1 FROM pg_database WHERE datname = '{DATABASE}';", database="postgres"):
        if _psql(server, "SELECT to_regclass('core.schema_migrations') IS NOT NULL;") != "t":
            raise LocalInstallError(
                f"the database in {home} is not one this command created. Nothing was changed; "
                "move that directory aside to start fresh"
            )
        applied = {int(v) for v in _psql(server, "SELECT version FROM core.schema_migrations;").split()}
        pending = [(v, p) for v, p in migrations if v >= 3 and v not in applied]
        if pending:
            _dump(server, home / f"before-update-{time.strftime('%Y%m%dT%H%M%S')}.dump")
            for _, path in pending:
                _psql(server, _bundled_sql(path), label=path.name)
        return

    # Built under another name and renamed last, so a first start that was
    # interrupted leaves only a scratch database, which is built again.
    building = f"{DATABASE}_building"
    _psql(server, f'DROP DATABASE IF EXISTS "{building}";', database="postgres")
    _psql(server, f'CREATE DATABASE "{building}";', database="postgres")
    steps = [sql_root / name for name in (
        "schema.sql", "knowledge_schema.sql", "embeddings_schema.sql", "embeddings_bge_m3_schema.sql",
    )]
    steps += [path for version, path in migrations if 3 <= version <= 30]
    steps.append(sql_root / "partitions.sql")
    steps += [path for version, path in migrations if version >= 31]
    for path in steps:
        _psql(server, _bundled_sql(path), database=building, label=path.name)
        if path.name == "knowledge_schema.sql":
            _psql(
                server,
                "INSERT INTO core.schema_migrations (version, name, applied_at) "
                "VALUES (2, 'knowledge_schema', NOW()) ON CONFLICT (version) DO NOTHING;",
                database=building,
            )
    _psql(server, f'ALTER DATABASE "{building}" RENAME TO "{DATABASE}";', database="postgres")


def _dump(server: Any, target: Path) -> None:
    result = subprocess.run(
        [_postgres_tool("pg_dump"), "-Fc", "-f", str(target), server.get_uri(DATABASE)],
        text=True, capture_output=True, check=False,
    )
    if result.returncode != 0:
        raise LocalInstallError(f"could not back up the database before updating: {result.stderr.strip()[:300]}")


def trial_database() -> Path:
    from src.trial_mcp import default_db_path

    return default_db_path()


def bring_trial_findings(server: Any, trial: Path) -> int:
    """Copy findings from `unitares-trial` that this database does not have yet.

    Each keeps its id, author, dates, status and correction links. The trial's
    file is only read. Its check-ins and results stay there: they belong to
    sessions this server never had.
    """
    if not trial.is_file():
        return 0
    with contextlib.closing(sqlite3.connect(trial, timeout=5)) as source:
        source.row_factory = sqlite3.Row
        source.execute("PRAGMA query_only = ON")
        findings = [
            {**dict(row), "tags": json.loads(row["tags"] or "[]")}
            for row in source.execute(
                "SELECT id, agent_uuid AS agent_id, type, summary, details, tags_json AS tags, severity, "
                "status, closure_class, created_at, updated_at, resolved_at FROM trial_discoveries"
            )
        ]
        links = [dict(row) for row in source.execute(
            "SELECT replacement_id AS src_id, target_id AS dst_id, created_at FROM trial_supersedes"
        )]
    if not findings:
        return 0

    def literal(rows: list[dict[str, Any]]) -> str:
        # PostgreSQL text cannot hold a NUL. The random tag cannot occur in it.
        tag = f"$f{secrets.token_hex(8)}$"
        return f"{tag}{json.dumps(rows, ensure_ascii=False).replace(chr(92) + 'u0000', '')}{tag}::jsonb"

    added = _psql(server, f"""
        BEGIN;
        WITH added AS (
            INSERT INTO knowledge.discoveries (
                id, agent_id, type, summary, details, tags, severity, status, closure_class,
                created_at, updated_at, resolved_at, provenance
            )
            SELECT f.id, f.agent_id, f.type, f.summary, f.details,
                   ARRAY(SELECT jsonb_array_elements_text(f.tags)),
                   f.severity, f.status, f.closure_class, f.created_at, f.updated_at, f.resolved_at,
                   jsonb_build_object('source', 'unitares-trial')
            FROM jsonb_to_recordset({literal(findings)}) AS f(
                id text, agent_id text, type text, summary text, details text, tags jsonb, severity text,
                status text, closure_class text, created_at timestamptz, updated_at timestamptz,
                resolved_at timestamptz
            )
            ON CONFLICT (id) DO NOTHING
            RETURNING 1
        )
        SELECT count(*) FROM added;
        INSERT INTO knowledge.discovery_edges (
            src_id, dst_id, edge_type, response_type, weight, created_by, created_at
        )
        SELECT l.src_id, l.dst_id, 'supersedes', 'supersedes', 1.0, newer.agent_id, l.created_at
        FROM jsonb_to_recordset({literal(links)}) AS l(src_id text, dst_id text, created_at timestamptz)
        JOIN knowledge.discoveries newer ON newer.id = l.src_id
        JOIN knowledge.discoveries older ON older.id = l.dst_id
        ON CONFLICT (src_id, dst_id, edge_type) DO NOTHING;
        COMMIT;
    """, label="trial findings")
    return int(added)


def server_environment(db_url: str) -> dict[str, str]:
    """The server's settings. Values the person set themselves win, except the
    ones that tie this server to its own database."""
    env = dict(os.environ)
    for name, value in {
        "UNITARES_CHECKIN_ASSESSOR": "none",
        "UNITARES_DIALECTIC_BEAM_RESOLUTION": "0",
        "UNITARES_LEASE_IDENTITY_BINDING": "off",
    }.items():
        env.setdefault(name, value)
    env.update({
        "DB_BACKEND": "postgres",
        "DB_POSTGRES_URL": db_url,
        "REDIS_ENABLED": "0",
        "UNITARES_KNOWLEDGE_BACKEND": "postgres",
        "UNITARES_EMBEDDED_DATABASE": "1",
    })
    for name in ("UNITARES_TRIAL_MODE", "UNITARES_PROXY_URL", "UNITARES_STDIO_PROXY_HTTP_URL", "PYTHONPATH"):
        env.pop(name, None)
    return env


def _choose_port() -> int:
    wanted = int(os.environ.get("UNITARES_LOCAL_PORT", "") or DEFAULT_PORT)
    for candidate in (wanted, 0):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            with contextlib.suppress(OSError):
                probe.bind(("127.0.0.1", candidate))
                return int(probe.getsockname()[1])
    raise LocalInstallError("no free port on this machine")


@contextlib.contextmanager
def _only_server(home: Path) -> Iterator[bool]:
    """Yield True to the one process that may run this home's server."""
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(home / "server.lock", "a+") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        yield True


def serve() -> int:
    """Run the database and the server until told to stop."""
    home = server_home()
    with _only_server(home) as mine:
        if not mine:
            return 0  # Another agent got here first; its server is the shared one.
        import pixeltable_pgserver

        home.chmod(0o700)
        program = install_program(home)
        pgdata = home / "database"
        if len(str(pgdata)) > 80:
            # A longer path does not fit a socket address, and the package would
            # then put the socket in a shared temporary directory.
            raise LocalInstallError(f"the path {pgdata} is too long; set XDG_DATA_HOME to a shorter one")
        database = pixeltable_pgserver.get_server(pgdata)
        child: subprocess.Popen[bytes] | None = None
        stopping = False

        def stop(*_: Any) -> None:
            nonlocal stopping
            stopping = True
            if child is not None and child.poll() is None:
                child.terminate()

        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        try:
            prepare_database(database, program / "db" / "postgres", home)
            try:
                brought = bring_trial_findings(database, trial_database())
                if brought:
                    print(f"unitares: brought {brought} finding(s) over from the trial", flush=True)
            except (LocalInstallError, sqlite3.Error, ValueError) as exc:
                # They are still in the trial's file; the next start tries again.
                print(f"unitares: could not bring the trial's findings over: {exc}", file=sys.stderr, flush=True)
            port = _choose_port()
            if not stopping:
                child = subprocess.Popen(
                    [sys.executable, str(program / "src" / "mcp_server.py"), "--host", "127.0.0.1", "--port", str(port)],
                    cwd=program, env=server_environment(database.get_uri(DATABASE)),
                )
                record = home / "server.json"
                partial = record.with_suffix(".tmp")
                partial.write_text(json.dumps({"port": port, "pid": os.getpid()}), encoding="utf-8")
                partial.replace(record)
                code = child.wait()
                return 0 if stopping else code
            return 0
        finally:
            (home / "server.json").unlink(missing_ok=True)
            database.cleanup()


def _log_tail(home: Path, lines: int = 6) -> str:
    try:
        text = (home / "server.log").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return "\n".join(text.splitlines()[-lines:])


def ensure_running() -> int:
    """Port of a server that is ready to answer, starting one if there is none."""
    home = server_home()
    port = running_port(home)
    started: subprocess.Popen[bytes] | None = None
    if port is None:
        home.mkdir(parents=True, exist_ok=True, mode=0o700)
        with open(home / "server.log", "ab") as log:
            started = subprocess.Popen(
                [sys.executable, "-m", "src.local_install", "serve"],
                cwd=PACKAGE_ROOT, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True,
            )
    deadline = time.monotonic() + START_TIMEOUT_S
    while time.monotonic() < deadline:
        port = running_port(home)
        if port is not None and _ready(port):
            return port
        if started is not None and started.poll() not in (None, 0):
            raise LocalInstallError(f"the server did not start. Last lines of {home / 'server.log'}:\n{_log_tail(home)}")
        time.sleep(0.2)
    raise LocalInstallError(f"the server was not ready after {START_TIMEOUT_S:.0f}s; see {home / 'server.log'}")


# --- connecting an agent ------------------------------------------------------


async def _join(port: int) -> None:
    """Pass MCP messages between this agent's stdio and the shared server."""
    import anyio
    from mcp.client.streamable_http import streamable_http_client
    from mcp.server.stdio import stdio_server

    async with stdio_server() as (from_agent, to_agent):
        async with streamable_http_client(f"http://127.0.0.1:{port}/mcp/") as streams:
            from_server, to_server = streams[0], streams[1]

            async with anyio.create_task_group() as tasks:

                async def forward(source: Any, target: Any) -> None:
                    async for message in source:
                        if not isinstance(message, Exception):
                            await target.send(message)
                    tasks.cancel_scope.cancel()

                tasks.start_soon(forward, from_agent, to_server)
                tasks.start_soon(forward, from_server, to_agent)


# --- the command --------------------------------------------------------------


def _show_status(home: Path) -> int:
    port = running_port(home)
    if port is None:
        print("UNITARES is not running. An agent starts it when it connects, or run: unitares")
        return 1
    print(f"UNITARES is running.\n  Dashboard: http://127.0.0.1:{port}/dashboard")
    print(f"  Your data: {home}" if _record(home).get("port") == port else "  Installed another way (Docker, Homebrew or source).")
    return 0


def _stop(home: Path) -> int:
    pid = _record(home).get("pid")
    with _only_server(home) as nobody_running:
        if nobody_running or not isinstance(pid, int):
            print("UNITARES was not started by this install; nothing to stop.")
            return 1
    # The lock is held, so the recorded process is this home's server.
    os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        with _only_server(home) as stopped:
            if stopped:
                print("UNITARES stopped. Your data is kept.")
                return 0
        time.sleep(0.2)
    print("UNITARES is still shutting down.", file=sys.stderr)
    return 1


def cli_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="unitares",
        description="Run UNITARES, or connect an agent to it. With no command it does whichever is needed.",
    )
    parser.add_argument("command", nargs="?", choices=("status", "stop", "serve"), help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    try:
        if args.command == "serve":
            return serve()
        if args.command == "status":
            return _show_status(server_home())
        if args.command == "stop":
            return _stop(server_home())
        port = ensure_running()
        if sys.stdin.isatty():
            return _show_status(server_home())
        import anyio

        anyio.run(_join, port)
        return 0
    except LocalInstallError as exc:
        print(f"unitares: {exc}", file=sys.stderr)
        return 1
    except (BrokenPipeError, KeyboardInterrupt):
        return 0


if __name__ == "__main__":
    raise SystemExit(cli_main())
