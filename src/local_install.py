"""``unitares``: the whole server from one install, with its own database.

One command does everything a person needs:

- An agent runs it as a local (stdio) MCP server. The first agent starts the
  shared server; later ones join it. If UNITARES is already running on this
  machine, however it was installed, the agent joins that one instead.
- Typed in a terminal, it starts the server and prints the dashboard address.

``unitares connect`` registers a running server. See also ``status`` and ``stop``.

Everything lives in one directory (``$XDG_DATA_HOME/unitares/server``): the
database, the settings, the server's own data and its log. The database is a private
PostgreSQL from the ``pixeltable-pgserver`` package. It listens on a socket
inside that directory and on no network port.

This module imports only the standard library at the top, so joining a running
server does not load it.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import time
import tomllib
from typing import Any, Iterator, NamedTuple

try:
    import fcntl
    import pwd
except ImportError:  # Windows: cli_main says so.
    fcntl = pwd = None  # type: ignore[assignment]

DEFAULT_PORT = 8767
DATABASE = "unitares"
START_TIMEOUT_S = 120.0
PACKAGE_ROOT = Path(__file__).resolve().parent.parent

# What the server needs beside its code. It is copied into the home directory
# because the server keeps its data next to itself, and a package environment is
# replaced on every update.
_PROGRAM_TREES = ("src", "config", "governance_core", "db/postgres", "dashboard", "skills")
# Present in a checkout. An installed package has none and reports the version
# from its own metadata (src/versioning.py).
_PROGRAM_FILES = ("VERSION",)
_IGNORED = shutil.ignore_patterns("__pycache__", "*.pyc", "node_modules", "tests")

# The private PostgreSQL uses no extension, so it runs wherever PostgreSQL does.
# It carries none of these but pgvector, and its x86 Linux build of pgvector
# needs AVX-512: on a processor without it, the database crashes.
#   pg_trgm, uuid-ossp  nothing in the schema uses them
#   pgcrypto            only two API-key functions, which nothing here calls
#   age                 graph traversal; the postgres knowledge backend has none
#   vector              search by meaning, which compares its vectors in memory
#                       here (src/storage/knowledge_graph_local_search.py)
# Named, not matched as a class: a migration that asks for another one must fail
# until someone has checked what needs it.
_DONE_WITHOUT = ("age", "pgcrypto", "pg_trgm", "uuid-ossp", "vector")
_CREATE_EXTENSION = re.compile(
    r"^[ \t]*CREATE EXTENSION\s+(?:IF NOT EXISTS\s+)?\"?(?:" + "|".join(_DONE_WITHOUT) + r")\"?(?=[\s;])[^;]*;",
    re.IGNORECASE | re.MULTILINE,
)
_VECTOR_COLUMN = re.compile(r"\bvector\(\d+\)", re.IGNORECASE)
_VECTOR_INDEX = re.compile(
    r"^[ \t]*CREATE INDEX\b[^;]*\bUSING\s+(?:hnsw|ivfflat)\b[^;]*;", re.IGNORECASE | re.MULTILINE
)


# Tells the server process that the person chose UNITARES_LOCAL_HOME; it is
# always set there, so that both processes use the same directory.
_HOME_WAS_SET = "_UNITARES_LOCAL_HOME_CHOSEN"
_MAX_PGDATA_BYTES = 80


class LocalInstallError(RuntimeError):
    """Something the person running the command can read and act on."""


def server_home() -> Path:
    override = os.environ.get("UNITARES_LOCAL_HOME", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    base = os.environ.get("XDG_DATA_HOME", "").strip()
    root = Path(base).expanduser() if base else Path.home() / ".local" / "share"
    return root.resolve() / "unitares" / "server"


# --- finding a running server -------------------------------------------------


def _health(port: int, timeout: float = 1.0) -> dict[str, Any] | None:
    """The /health answer of a UNITARES server on this port, or None."""
    try:
        # Discovery stays on loopback even with a proxy configured. A warming
        # server may return 503 with a useful body, but never follow redirects.
        with contextlib.closing(http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)) as client:
            client.request("GET", "/health")
            with client.getresponse() as reply:
                if 300 <= reply.status < 400:
                    return None
                body = reply.read(65536)
    except (OSError, ValueError, http.client.HTTPException):
        return None
    try:
        data = json.loads(body)
    except ValueError:
        return None
    # Something else can own the port. While starting, UNITARES answers with its
    # server_version; once ready, with its own onboarding and transport entries.
    if isinstance(data, dict) and ("server_version" in data or {"version", "onboarding", "transports"} <= data.keys()):
        return data
    return None


def _ready(port: int) -> bool:
    data = _health(port)
    return data is not None and data.get("status") != "warming_up"


def _record(home: Path) -> dict[str, Any]:
    try:
        data = json.loads((home / "server.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _wanted_port() -> int | None:
    """The one port to use, when the person names it."""
    text = os.environ.get("UNITARES_LOCAL_PORT", "").strip()
    if not text:
        return None
    if not text.isdigit() or not 0 < int(text) < 65536:
        raise LocalInstallError(f"UNITARES_LOCAL_PORT must be a port number; got {text!r}")
    return int(text)


def _own_port(home: Path) -> int | None:
    """Port of the server this install is running, or None."""
    port = _record(home).get("port")
    if isinstance(port, int) and _server_pid(home) is not None and _health(port) is not None:
        return port
    return None


def running_port(home: Path) -> int | None:
    """Port of the server to join: this install's, else one already answering.

    There is one store per machine unless the person asks otherwise, so a server
    installed another way is joined rather than started beside.
    """
    own = _own_port(home)
    wanted = _wanted_port()
    if own is not None:
        if wanted not in (None, own):
            raise LocalInstallError(
                f"UNITARES is already running on port {own}, not {wanted}. Run `unitares stop` first, "
                "or unset UNITARES_LOCAL_PORT to join it"
            )
        return own
    port = wanted or DEFAULT_PORT
    return port if _health(port) is not None else None


# --- starting the server ------------------------------------------------------


def _program_digest(root: Path) -> str:
    digest = hashlib.sha256()
    for name in _PROGRAM_FILES:
        if (root / name).is_file():
            digest.update((root / name).read_bytes())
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
        # Relative, so that the whole home can be moved or restored elsewhere.
        (partial / "data").symlink_to(Path("..", "..", "data"), target_is_directory=True)
        partial.rename(target)
    for old in apps.iterdir():
        if old != target:
            shutil.rmtree(old, ignore_errors=True)
    return target


def _postgres_tool(name: str) -> str:
    import pixeltable_pgserver

    return str(Path(pixeltable_pgserver.__file__).parent / "pginstall" / "bin" / name)


def _why_it_stopped(server: Any) -> str:
    """What the database logged if it crashed; psql only sees the line go dead."""
    try:
        log = (Path(server.pgdata) / "log").read_text(encoding="utf-8", errors="replace")
    except (AttributeError, OSError):
        return ""
    telling = [line for line in log.splitlines()[-200:] if re.search(r"terminated by|PANIC|FATAL|could not load", line)]
    return "\nThe database's log says:\n" + "\n".join(telling[-4:]) if telling else ""


def _psql(server: Any, sql: str, *, database: str = DATABASE, label: str = "") -> str:
    result = subprocess.run(
        [_postgres_tool("psql"), "-X", "-q", "-At", "-v", "ON_ERROR_STOP=1", server.get_uri(database)],
        input=sql, text=True, capture_output=True, check=False,
    )
    if result.returncode != 0:
        errors = [line for line in result.stderr.splitlines() if "ERROR" in line] or [result.stderr.strip()]
        raise LocalInstallError(
            f"database step failed{f' ({label})' if label else ''}: {errors[0][:300]}{_why_it_stopped(server)}"
        )
    return result.stdout.strip()


def _bundled_sql(path: Path) -> str:
    sql = _CREATE_EXTENSION.sub("-- not in the private database", path.read_text(encoding="utf-8"))
    sql = _VECTOR_INDEX.sub("-- not in the private database", sql)
    # Search by meaning keeps its vectors in this table as plain numbers.
    sql = _VECTOR_COLUMN.sub("real[]", sql)
    # Function bodies that name an absent extension are stored, not checked.
    return "SET check_function_bodies = off;\n" + sql


def _numbered(migrations: Path) -> list[tuple[int, Path]]:
    found = []
    for path in migrations.glob("*.sql"):
        prefix = path.name.split("_", 1)[0]
        if prefix.isdigit():
            found.append((int(prefix), path))
    return sorted(found)


def _checksum(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _record_checksums(server: Any, applied: list[tuple[int, Path]], *, database: str = DATABASE) -> None:
    """Record what was applied, in the run that applied it (migration 062)."""
    _psql(server, "\n".join(
        f"UPDATE core.schema_migrations SET checksum = '{_checksum(path)}' WHERE version = {version} AND checksum IS NULL;"
        for version, path in applied
    ), database=database, label="recording migrations")


def _apply_migration(server: Any, version: int, path: Path, home: Path) -> None:
    """Run one migration and record its checksum, even across a crash.

    A migration commits by itself, so its checksum is written down first. If
    this is interrupted in between, _finish_recording completes the record with
    what really ran, not with whatever the file says by then.
    """
    note = home / "migrating.json"
    partial = note.with_suffix(".tmp")
    partial.write_text(json.dumps({"version": version, "checksum": _checksum(path)}), encoding="utf-8")
    partial.replace(note)
    _psql(server, _bundled_sql(path), label=path.name)
    _record_checksums(server, [(version, path)])
    note.unlink(missing_ok=True)


def _finish_recording(server: Any, home: Path) -> None:
    note = home / "migrating.json"
    if not note.is_file():
        return
    ran = json.loads(note.read_text(encoding="utf-8"))
    version, checksum = int(ran["version"]), str(ran["checksum"])
    if re.fullmatch(r"[0-9a-f]{64}", checksum):
        _psql(server, (
            f"UPDATE core.schema_migrations SET checksum = '{checksum}' "
            f"WHERE version = {version} AND checksum IS NULL;"
        ), label="recording migrations")
    note.unlink()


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
        _finish_recording(server, home)
        recorded = dict(
            line.split("|", 1)
            for line in _psql(server, "SELECT version, coalesce(checksum, '') FROM core.schema_migrations;").splitlines()
        )
        changed = [p.name for v, p in migrations if recorded.get(str(v)) not in (None, "", _checksum(p))]
        if changed:
            # Same rule as scripts/dev/apply_migrations.py: later migrations
            # assume the content that ran, and this is no longer that content.
            raise LocalInstallError(
                f"this version changed a database step your data already went through ({', '.join(changed)}). "
                "Nothing was changed. Please report it: https://github.com/cirwel/unitares/issues"
            )
        pending = [(v, p) for v, p in migrations if v >= 3 and str(v) not in recorded]
        if pending:
            _dump(server, home / f"before-update-{time.strftime('%Y%m%dT%H%M%S')}.dump")
            for version, path in pending:
                _apply_migration(server, version, path, home)
        return

    # Built under another name and renamed last, so a first start that was
    # interrupted leaves only a scratch database, which is built again.
    building = f"{DATABASE}_building"
    _psql(server, f'DROP DATABASE IF EXISTS "{building}";', database="postgres")
    _psql(server, f'CREATE DATABASE "{building}";', database="postgres")
    # Without embeddings_schema.sql and embeddings_bge_m3_schema.sql: all
    # pgvector, and search by meaning here uses only the table in schema.sql.
    steps = [sql_root / name for name in ("schema.sql", "knowledge_schema.sql")]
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
    _record_checksums(server, [(v, p) for v, p in migrations if v >= 3], database=building)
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

    from src.storage.knowledge_graph_postgres import findings_import_sql

    return int(_psql(server, findings_import_sql(findings, links, source="unitares-trial"), label="trial findings"))


class _Switch(NamedTuple):
    """One part of the server that the settings file turns on or off."""

    default: bool
    meaning: str
    variable: str
    on: str
    off: str


# Agents share one server, so what is on cannot depend on the environment of the
# agent that happened to start it. Names in people's files: do not rename them.
_SWITCHES = {
    "file_claims": _Switch(
        True, "Stop two agents editing the same file at once. Their UNITARES plugin asks before each edit.",
        "UNITARES_FILE_LEASES_ENABLED", "1", "0",
    ),
    "other_models": _Switch(
        True, "Let `consult` ask Claude, Codex or Antigravity through the apps signed in here.\n"
        "# A question goes to one only when the agent asking allows an outside model.",
        "UNITARES_HOST_ADAPTER_ENABLED", "1", "0",
    ),
    "check_in_scores": _Switch(
        True, "Score each agent's check-ins over time (EISV).",
        "UNITARES_CHECKIN_ASSESSOR", "eisv", "none",
    ),
    "search_by_meaning": _Switch(
        True, "Find saved findings by meaning, not only by the same words.\n"
        "# The first start downloads the model from huggingface.co in the background, about 91 MB, once.",
        "UNITARES_EMBEDDING_RUNTIME", "numpy", "none",
    ),
}


def settings_file(home: Path) -> Path:
    return home / "settings.toml"


def read_settings(home: Path) -> dict[str, str]:
    """The person's switches as environment settings; writes the file if there is none."""
    path = settings_file(home)
    if not path.exists():
        lines = ["# UNITARES settings. A change counts from the next start: run `unitares stop`,",
                 "# and the next agent that connects starts it again."]
        for name, switch in _SWITCHES.items():
            lines += ["", f"# {switch.meaning}", f"{name} = {str(switch.default).lower()}"]
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    try:
        chosen = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:  # A TOML or text error is a ValueError.
        raise LocalInstallError(f"cannot read {path}: {exc}") from exc
    for name, value in chosen.items():
        if name not in _SWITCHES:
            raise LocalInstallError(f"{path}: there is no setting {name!r}; the settings are {', '.join(_SWITCHES)}")
        if not isinstance(value, bool):
            raise LocalInstallError(f"{path}: {name} must be true or false")
    return {
        switch.variable: switch.on if chosen.get(name, switch.default) else switch.off
        for name, switch in _SWITCHES.items()
    }


def server_environment(db_url: str, settings: dict[str, str]) -> dict[str, str]:
    """The server's environment. Values the person set there themselves win over
    the settings file, except the ones that tie this server to its own database."""
    env = dict(os.environ)
    for name, value in {
        **settings,
        "UNITARES_DIALECTIC_BEAM_RESOLUTION": "0",
        "UNITARES_LEASE_IDENTITY_BINDING": "off",
        # Results by meaning and by words together: names and error codes need the words.
        "UNITARES_ENABLE_HYBRID": "1",
        "UNITARES_EMBEDDING_MODEL_DIR": str(server_home() / "models"),
    }.items():
        env.setdefault(name, value)
    env.update({
        "DB_BACKEND": "postgres",
        "DB_POSTGRES_URL": db_url,
        "REDIS_ENABLED": "0",
        "UNITARES_KNOWLEDGE_BACKEND": "postgres",
        "UNITARES_EMBEDDED_DATABASE": "1",
        "UNITARES_HOST_ADAPTER_DIRECT": "1",
    })
    for name in (
        "UNITARES_TRIAL_MODE", "UNITARES_PROXY_URL", "UNITARES_STDIO_PROXY_HTTP_URL", "PYTHONPATH",
        "UNITARES_EMBEDDING_MODEL",  # This install has one model, and its table fits only that.
    ):
        env.pop(name, None)
    return env


def _choose_port() -> int:
    wanted = _wanted_port()
    # Without a request, a stranger on the usual port moves this server to any free one.
    for candidate in (wanted,) if wanted else (DEFAULT_PORT, 0):
        # On macOS a bind to 127.0.0.1 succeeds beside a listener on every address,
        # and would take over its local traffic. So ask whether anyone answers.
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as caller:
            caller.settimeout(1)
            if candidate and caller.connect_ex(("127.0.0.1", candidate)) == 0:
                continue
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            with contextlib.suppress(OSError):
                probe.bind(("127.0.0.1", candidate))
                return int(probe.getsockname()[1])
    raise LocalInstallError(f"port {wanted} is in use by something else" if wanted else "no free port on this machine")


@contextlib.contextmanager
def _only_server(home: Path, wait: float = 0.0) -> Iterator[bool]:
    """Yield True to the one process that may run this home's server.

    The holder's pid is in the lock file, so the pid there is a live server's
    exactly while the lock is held. A crash releases the lock.
    """
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    deadline = time.monotonic() + wait
    with open(home / "server.lock", "a+", encoding="utf-8") as handle:
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    yield False
                    return
                time.sleep(0.05)
        handle.seek(0)
        handle.truncate()
        handle.write(str(os.getpid()))
        handle.flush()
        try:
            yield True
        finally:
            handle.seek(0)
            handle.truncate()


def _server_pid(home: Path) -> int | None:
    """Pid of the process running this home's server, or None if there is none."""
    path = home / "server.lock"
    for _ in range(20):
        try:
            with open(path, encoding="utf-8") as handle:
                try:
                    fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    return None  # Nobody holds it.
                except OSError:
                    text = handle.read().strip()
        except FileNotFoundError:
            return None
        if text.isdigit():
            return int(text)
        time.sleep(0.05)  # Taken a moment ago; its pid is not written yet.
    return None


def _check_pgdata_path(home: Path) -> Path:
    pgdata = home / "database"
    size = len(os.fsencode(pgdata))
    if size > _MAX_PGDATA_BYTES:
        # A longer path does not fit a socket address, and the package would
        # then put the socket in a shared temporary directory.
        chosen = os.environ.get(_HOME_WAS_SET)
        if chosen is not None:
            user_set_local_home = chosen == "1"
        else:
            user_set_local_home = bool(os.environ.get("UNITARES_LOCAL_HOME", "").strip())
        setting = "UNITARES_LOCAL_HOME" if user_set_local_home else "XDG_DATA_HOME"
        raise LocalInstallError(
            f"the path {pgdata} is too long; set {setting} to a shorter one "
            f"({size} bytes; PostgreSQL sockets allow at most {_MAX_PGDATA_BYTES})"
        )
    return pgdata


def serve() -> int:
    """Run the database and the server until told to stop."""
    _refuse_root_where_others_have_accounts()  # Also for `unitares serve` typed by hand.
    home = server_home()
    # The short wait outlasts a moment's look at the lock by _server_pid.
    with _only_server(home, wait=1.0) as mine:
        if not mine:
            return 0  # Another agent got here first; its server is the shared one.
        child: subprocess.Popen[bytes] | None = None
        stopping = False

        def stop(*_: Any) -> None:
            nonlocal stopping
            stopping = True
            if child is not None and child.poll() is None:
                child.terminate()

        # Before the database starts, so a stop during startup still ends it cleanly.
        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        (home / "server.json").unlink(missing_ok=True)
        # PGPORT, PGSSLMODE and the like are for the person's own databases.
        for name in [name for name in os.environ if name.startswith("PG")]:
            del os.environ[name]
        import pixeltable_pgserver

        home.chmod(0o700)
        pgdata = _check_pgdata_path(home)
        settings = read_settings(home)  # Before anything is started for a file that cannot be read.
        program = install_program(home)
        if stopping:
            return 0
        database = pixeltable_pgserver.get_server(pgdata)
        try:
            if not stopping:
                # A stop that arrives during this waits for it: half a migration
                # is worse than a slow stop.
                prepare_database(database, program / "db" / "postgres", home)
                try:
                    brought = bring_trial_findings(database, trial_database())
                    if brought:
                        print(f"unitares: brought {brought} finding(s) over from the trial", flush=True)
                except (LocalInstallError, sqlite3.Error, ValueError) as exc:
                    # They are still in the trial's file; the next start tries again.
                    print(f"unitares: could not bring the trial's findings over: {exc}", file=sys.stderr, flush=True)
            if stopping:
                return 0
            port = _choose_port()
            child = subprocess.Popen(
                [sys.executable, str(program / "src" / "mcp_server.py"), "--host", "127.0.0.1", "--port", str(port)],
                cwd=program, env=server_environment(database.get_uri(DATABASE), settings),
            )
            if stopping:  # It arrived before there was a child to pass it to.
                child.terminate()
            record = home / "server.json"
            partial = record.with_suffix(".tmp")
            partial.write_text(json.dumps({"port": port}), encoding="utf-8")
            partial.replace(record)
            code = child.wait()
            return 0 if stopping else code
        finally:
            # Normally the server has ended by now. If something here failed
            # instead, it must not outlive its database and this lock.
            if child is not None and child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()
            (home / "server.json").unlink(missing_ok=True)
            database.cleanup()


def _log_tail(home: Path, lines: int = 6) -> str:
    try:
        text = (home / "server.log").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return "\n".join(text.splitlines()[-lines:])


def _in_a_container() -> bool:
    return any(os.path.exists(mark) for mark in ("/.dockerenv", "/run/.containerenv"))


# Where people's accounts start: macOS gives them 501 and up, Linux 1000 and up.
_FIRST_PERSON_UID = 501 if sys.platform == "darwin" else 1000


def _refuse_root_where_others_have_accounts() -> None:
    """PostgreSQL will not run as root, so for root its package runs it as a new
    user, and opens every folder on the way there, /root included, to all users.
    That harms nobody in a container or where root is the only person."""
    if os.geteuid() != 0 or _in_a_container():
        return
    people = [
        entry.pw_name for entry in pwd.getpwall()
        if _FIRST_PERSON_UID <= entry.pw_uid < 60000 and entry.pw_name not in ("pgserver", "nobody")
    ]
    if people:
        raise LocalInstallError(
            "start it as an ordinary user, not as root: its database cannot run as root, "
            "and working around that would let every user on this machine look into root's folders"
        )


def _spawn(home: Path) -> subprocess.Popen[bytes]:
    _refuse_root_where_others_have_accounts()
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    env = {**os.environ, "UNITARES_LOCAL_HOME": str(home)}
    env[_HOME_WAS_SET] = "1" if os.environ.get("UNITARES_LOCAL_HOME", "").strip() else "0"
    # In an installed package `src` is found only from here. Named on the path,
    # since PYTHONSAFEPATH keeps the working directory off it.
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(PACKAGE_ROOT), os.environ.get("PYTHONPATH", ""))))
    with open(home / "server.log", "ab") as log:
        return subprocess.Popen(
            [sys.executable, "-m", "src.local_install", "serve"],
            cwd=PACKAGE_ROOT, env=env,
            stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True,
        )


def ensure_running(*, announce: bool = False) -> int:
    """Port of a server that is ready to answer, starting one if there is none.

    Several agents can be here at once, and a server can be starting, stopping
    or crashing meanwhile. So each pass asks the same questions afresh: is one
    ready, does anyone hold the lock, and did the server this agent started fail?
    """
    home = server_home()
    started: subprocess.Popen[bytes] | None = None
    announced = False
    deadline = time.monotonic() + START_TIMEOUT_S
    while time.monotonic() < deadline:
        port = running_port(home)
        if port is not None:
            if _ready(port):
                return port
        elif started is None or started.poll() is not None:
            if started is not None and started.returncode != 0:
                raise LocalInstallError(
                    f"the server did not start. Last lines of {home / 'server.log'}:\n{_log_tail(home)}"
                )
            # A held lock is a server on its way up or down; wait for it.
            if _server_pid(home) is None:
                started = _spawn(home)
        if announce and not announced:
            announced = True
            if port is not None:
                print("Waiting for UNITARES to be ready...", file=sys.stderr, flush=True)
            elif not (home / "database").exists():
                print("Starting UNITARES (creating database on first run)...", file=sys.stderr, flush=True)
            else:
                print("Starting UNITARES...", file=sys.stderr, flush=True)
        time.sleep(0.2)
    raise LocalInstallError(f"the server was not ready after {START_TIMEOUT_S:.0f}s; see {home / 'server.log'}")


# --- connecting an agent ------------------------------------------------------


def _authorization() -> dict[str, str]:
    """For joining a server that asks for a token, as the stdio bridge does."""
    token = (
        os.environ.get("UNITARES_MCP_BEARER_TOKEN", "").strip()
        or os.environ.get("UNITARES_STDIO_PROXY_HTTP_BEARER_TOKEN", "").strip()
    )
    return {"Authorization": f"Bearer {token}"} if token else {}


def _mcp_url(port: int) -> str:
    return f"http://127.0.0.1:{port}/mcp/"


async def _join(port: int) -> None:
    """Pass MCP messages between this agent's stdio and the shared server."""
    import anyio
    from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client
    from mcp.server.stdio import stdio_server

    failure: list[str] = []

    async with (
        stdio_server() as (from_agent, to_agent),
        create_mcp_http_client(headers=_authorization()) as http,
        streamable_http_client(_mcp_url(port), http_client=http) as streams,
        anyio.create_task_group() as tasks,
    ):
        from_server, to_server = streams[0], streams[1]

        async def agent_to_server() -> None:
            async for message in from_agent:
                # An unreadable line from the agent has no request to answer.
                if isinstance(message, Exception):
                    continue
                try:
                    await to_server.send(message)
                except (anyio.BrokenResourceError, anyio.ClosedResourceError):
                    failure.append("the server closed the connection")
                    break
            tasks.cancel_scope.cancel()  # The agent is done, or the server is.

        async def server_to_agent() -> None:
            async for message in from_server:
                if isinstance(message, Exception):
                    failure.append(str(message) or type(message).__name__)
                    break
                try:
                    await to_agent.send(message)
                except (anyio.BrokenResourceError, anyio.ClosedResourceError):
                    break  # The agent is gone; nobody is left to tell.
            else:
                failure.append("the server closed the connection")
            tasks.cancel_scope.cancel()

        tasks.start_soon(agent_to_server)
        tasks.start_soon(server_to_agent)
        try:
            await anyio.sleep_forever()
        finally:
            # stdio_server waits for its output stream to close before it ends.
            to_agent.close()
            if failure:
                # It also waits for a line from the agent, which may never come.
                print(
                    f"unitares: lost the connection to UNITARES on port {port}: {failure[0]}",
                    file=sys.stderr, flush=True,
                )
                os._exit(1)


# --- the command --------------------------------------------------------------


def _show_status(home: Path) -> int:
    port = running_port(home)
    if port is None:
        print("UNITARES is not running. An agent starts it when it connects, or run: unitares")
        return 1
    print(f"UNITARES is running.\n  Dashboard: http://127.0.0.1:{port}/dashboard")
    if _own_port(home) == port:
        print(f"  Your data: {home}\n  Settings:  {settings_file(home)}")
    else:
        print("  Installed another way (Docker, Homebrew or source).")
    return 0


def _stop(home: Path) -> int:
    pid = _server_pid(home)
    if pid is None:
        print("UNITARES was not started by this install; nothing to stop.")
        return 1
    with contextlib.suppress(ProcessLookupError):  # It ended by itself just now.
        os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if _server_pid(home) is None:
            print("UNITARES stopped. Your data is kept.")
            return 0
        time.sleep(0.2)
    print("UNITARES is still shutting down.", file=sys.stderr)
    return 1


# --- after a start typed in a terminal ------------------------------------------
#
# A person who typed `unitares` has a server and no sign that anything can use
# it. So it says which agents on this computer are connected, offers to connect
# the others, checks that an agent's command reaches the server, and says what
# to ask an agent first.


class _Tool(NamedTuple):
    name: str
    program: str
    list_args: tuple[str, ...]


_TOOLS = (
    _Tool("Claude Code", "claude", ("mcp", "list")),
    _Tool("Codex", "codex", ("mcp", "list", "--json")),
    _Tool("Antigravity", "agy", ("mcp", "list")),
)
_PLUGIN_URL = "https://github.com/cirwel/unitares-governance-plugin"
_REMOVE = {
    "claude": "claude mcp remove unitares -s user",
    "codex": "codex mcp remove unitares",
    "agy": "agy mcp remove unitares",
}
# Ways to reach a server that asks for a token. The entries do not carry them.
_TOKENS = ("UNITARES_MCP_BEARER_TOKEN", "UNITARES_STDIO_PROXY_HTTP_BEARER_TOKEN")
_TURN_ON = {
    "codex": "to turn it on: set enabled = true under [mcp_servers.{name}] in ~/.codex/config.toml",
    "agy": "to turn it on: agy mcp enable {name}",
}


class _Server(NamedTuple):
    name: str
    enabled: bool
    failed: bool
    launcher: bool


class _Listing(NamedTuple):
    state: str | None  # "connected", "failing", "off" or "missing"; None: the tool could not say.
    plugin: bool
    off: str = "unitares"  # The name of an entry that is turned off or failing.
    launcher: str | None = None


def _ours(name: str) -> bool:
    """An entry for this server: the person's own, or the plugin's under its
    old name or its new one. The SQLite trial (`unitares-trial`) is another
    server, so a tool that has only that is offered this one."""
    name = name.lower()
    return name in ("unitares", "unitares-governance") or name.startswith("plugin:unitares-governance:")


def _launcher(command: str) -> bool:
    # Claude Code and Antigravity print the executable path without quoting
    # spaces. Match the whole invocation, never a URL or a longer argument list.
    if "://" in command or re.search(r"\s+(?:/|-\S)", command):
        return False
    return re.fullmatch(r"(?:/.*/)?(?:uvx\s+unitares|unitares)", command.strip()) is not None


def _codex_launcher(entry: dict) -> bool:
    transport = entry.get("transport")
    if not isinstance(transport, dict) or transport.get("type") != "stdio":
        return False
    command = transport.get("command")
    if not isinstance(command, str):
        return False
    args = transport.get("args") or []
    return (Path(command).name, args) in (("uvx", ["unitares"]), ("unitares", []))


def _servers(tool: _Tool, output: str) -> list[_Server] | None:
    """Keep launcher detection tied to each entry, without retaining its arguments."""
    if tool.program == "codex":
        try:
            entries = json.loads(output)
        except ValueError:
            return None
        if not isinstance(entries, list) or any(
            not isinstance(e, dict) or not isinstance(e.get("name"), str) or not e["name"] for e in entries
        ):
            return None
        return [_Server(e["name"], e.get("enabled") is not False, False, _codex_launcher(e)) for e in entries]
    # These tools can overwrite entries. Only a recognized listing establishes
    # absence, especially when an unattended caller accepts all proposed adds.
    if output.strip() in (
        "No MCP servers configured.",
        "No MCP servers configured. Use `claude mcp add` to add a server.",
    ):
        return []
    if tool.program == "agy":
        rows = [line.split(maxsplit=3) for line in output.splitlines() if line.strip()]
        if not rows or rows[0][:3] != ["NAME", "TYPE", "STATUS"] or any(len(row) < 3 for row in rows[1:]):
            return None
        return [
            _Server(row[0], row[2].lower() != "disabled", False,
                    len(row) == 4 and row[1].lower() == "stdio" and _launcher(row[3]))
            for row in rows[1:]
        ]
    # Claude Code: one "name: command - status" line per server.
    servers = []
    for line in output.splitlines():
        if not line.strip() or line.strip() in ("Checking MCP server health…", "Checking MCP server health..."):
            continue
        match = re.match(r"(\S+): (.*) - (.*)", line)
        if not match:
            return None
        name, command, status = match.groups()
        if status.startswith("Not checked"):
            command = command.removesuffix(" -")  # Claude prints " - - Not checked".
        servers.append(_Server(name, True, "failed" in status.lower(), _launcher(command)))
    return servers or None


def _listing(path: str, tool: _Tool, home: Path) -> _Listing:
    """What a tool's own server list says about UNITARES."""
    try:
        done = subprocess.run(
            [path, *tool.list_args], cwd=home, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=30,
        )
    except (OSError, UnicodeError, subprocess.TimeoutExpired):
        return _Listing(None, False)
    servers = _servers(tool, done.stdout) if done.returncode == 0 else None
    if servers is None:
        return _Listing(None, False)
    ours = [s for s in servers if _ours(s.name)]
    plugin = any(s.name.lower() != "unitares" for s in ours)
    enabled = [s for s in ours if s.enabled]
    launcher = next((s.name for s in enabled if s.launcher), None)
    if any(not s.failed for s in enabled):
        return _Listing("connected", plugin, launcher=launcher)
    if enabled:
        return _Listing("failing", plugin, enabled[0].name, launcher)
    if ours:
        return _Listing("off", plugin, ours[0].name, ours[0].name if ours[0].launcher else None)
    return _Listing("missing", plugin)


def _agent_entry() -> list[str] | None:
    """The command an agent runs to reach this server, by full path, since an
    app opened from the Dock does not get the terminal's PATH."""
    uvx = shutil.which("uvx")
    if uvx:
        return [uvx, "unitares"]
    own = shutil.which("unitares")
    return [own] if own else None


def _entry_environment(home: Path) -> dict[str, str]:
    """Settings an agent's command needs to find this same server and data."""
    env = {}
    port = _wanted_port()
    if port is not None and port != DEFAULT_PORT:
        env["UNITARES_LOCAL_PORT"] = str(port)
    # Agents may inherit this terminal's XDG_DATA_HOME, or not, so the folder is
    # left out only where it is the default either way.
    usual = (Path.home() / ".local" / "share").resolve()
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    if home.resolve() != usual / "unitares" / "server" or (xdg and Path(xdg).expanduser().resolve() != usual):
        env["UNITARES_LOCAL_HOME"] = str(home)
    return env


# A URL pins an independently managed server. Only a local install gets a
# launcher, which can create a new store when no server answers.
_Entry = str | list[str]


def _add_command(tool: _Tool, path: str, entry: _Entry, env: dict[str, str]) -> list[str]:
    if isinstance(entry, str):
        if tool.program == "claude":
            return [path, "mcp", "add", "--scope", "user", "--transport", "http", "unitares", entry]
        if tool.program == "codex":
            return [path, "mcp", "add", "unitares", "--url", entry]
        return [path, "mcp", "add", "--type", "http", "unitares", entry]

    settings = [f"{name}={value}" for name, value in env.items()]
    if tool.program == "claude":
        # The name comes first: `-e` takes every value up to the next option.
        return [path, "mcp", "add", "unitares", "--scope", "user",
                *[part for setting in settings for part in ("-e", setting)], "--", *entry]
    if tool.program == "codex":
        return [path, "mcp", "add", "unitares",
                *[part for setting in settings for part in ("--env", setting)], "--", *entry]
    # Antigravity reads its options only before the name.
    return [path, "mcp", "add", *[part for setting in settings for part in ("--env", setting)], "unitares", *entry]


def _shown(command: list[str], tool: _Tool) -> str:
    """A command as the person would type it."""
    import shlex

    return shlex.join([tool.program, *command[1:]])


def _entry_answers(entry: list[str], env: dict[str, str]) -> str | None:
    """Start the agents' command the way an agent does and ask it to begin an
    MCP session. None when the server answers; otherwise what went wrong."""
    import select
    import tempfile

    request = {
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                   "clientInfo": {"name": "unitares-setup-check", "version": "1"}},
    }
    # With the settings the entries carry, not the ones only this terminal has.
    started_with = {
        name: value for name, value in os.environ.items()
        if name not in (*_TOKENS, "UNITARES_LOCAL_HOME", "UNITARES_LOCAL_PORT", _HOME_WAS_SET)
    }
    with tempfile.TemporaryFile() as errors:
        try:
            agent = subprocess.Popen(
                entry, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors,
                env={**started_with, **env}, start_new_session=True,
            )
        except OSError as exc:
            return str(exc)
        reply = b""
        try:
            agent.stdin.write(json.dumps(request).encode() + b"\n")
            agent.stdin.flush()
            deadline = time.monotonic() + 60
            while b"\n" not in reply and time.monotonic() < deadline:
                ready, _, _ = select.select([agent.stdout], [], [], 0.5)
                if ready:
                    chunk = os.read(agent.stdout.fileno(), 65536)
                    if not chunk:
                        break
                    reply += chunk
        except OSError:
            pass
        finally:
            # Its own process group: a launcher such as uvx may have started a
            # child, and none of them may outlive the check.
            with contextlib.suppress(OSError):
                agent.stdin.close()
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(agent.pid, signal.SIGTERM)
            with contextlib.suppress(subprocess.TimeoutExpired):
                agent.wait(timeout=10)
            # Whatever is left of the group, the launcher gone or not: a child
            # may ignore the request to stop.
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(agent.pid, signal.SIGKILL)
            agent.wait()
            agent.stdout.close()
        try:
            answer = json.loads(reply.split(b"\n", 1)[0])
        except ValueError:
            answer = None
        if isinstance(answer, dict) and answer.get("id") == request["id"] and isinstance(answer.get("result"), dict):
            info = answer["result"].get("serverInfo")
            if isinstance(info, dict) and info.get("name") == "unitares":
                return None
            return "the reply was not from UNITARES"
        errors.seek(0)
        said = [line for line in errors.read().decode(errors="replace").splitlines() if line.strip()]
    return said[-1].strip() if said else "it did not answer"


def _listed(names: list[str]) -> str:
    return " and ".join(names) if len(names) < 3 else f"{', '.join(names[:-1])} and {names[-1]}"


def _ask(question: str, wait: float = 120.0) -> bool:
    """A yes-or-no answer, yes by default. No answer in time is a no: an agent
    that runs commands in a terminal of its own could otherwise wait forever."""
    import select

    print(f"{question} [Y/n] ", end="", flush=True)
    stdin = sys.stdin.fileno()
    deadline = time.monotonic() + wait
    typed = b""
    while b"\n" not in typed:
        left = deadline - time.monotonic()
        ready, _, _ = select.select([stdin], [], [], max(left, 0))
        if not ready:
            print("\n(no answer, so nothing was changed)")
            return False
        chunk = os.read(stdin, 1024)
        if not chunk:  # The end of input, before a whole line.
            print()
            return False
        typed += chunk
    return typed.split(b"\n", 1)[0].decode(errors="replace").strip().lower() in ("", "y", "yes")


def _http_answers(url: str) -> str | None:
    """Initialize MCP at the precise address the clients will save, without
    redirects, proxy settings or credentials from this terminal."""
    import anyio
    from mcp.client.session import ClientSession
    from mcp.client.streamable_http import streamable_http_client
    from src.mcp_compat import mcp_httpx

    async def check() -> str:
        with anyio.fail_after(15):
            async with mcp_httpx().AsyncClient(trust_env=False, follow_redirects=False) as http:
                async with streamable_http_client(url, http_client=http) as streams:
                    async with ClientSession(streams[0], streams[1]) as session:
                        # The SDK attribute changed in 2.x, the wire name did not.
                        reply = (await session.initialize()).model_dump(by_alias=True)
                        return reply["serverInfo"]["name"]

    try:
        name = anyio.run(check)
    except Exception:
        return "MCP initialization failed. Check the server address and any required authentication"
    return None if name == "unitares" else "the reply was not from UNITARES"


def _register(tool: _Tool, path: str, entry: _Entry, env: dict[str, str], cwd: Path) -> bool:
    # The user might have added an entry while the prompt was open.
    if _listing(path, tool, cwd).state != "missing":
        print(f"  {tool.name}: could not confirm the entry is still missing. Skipped.")
        return False
    command = _add_command(tool, path, entry, env)
    try:
        done = subprocess.run(
            command, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace", timeout=60,
        )
        if done.returncode == 0:
            print(f"  {tool.name}: set up. Its next new session can use UNITARES.")
            return True
        failure = ((done.stderr.strip() or done.stdout.strip()).splitlines() or [f"exit {done.returncode}"])[-1]
    except (OSError, subprocess.TimeoutExpired) as exc:
        failure = str(exc)
    print(f"  {tool.name}: not set up ({failure}). By hand: {_shown(command, tool)}")
    return False


def _welcome(
    home: Path, port: int, *, connect: bool = False, yes: bool = False, dry_run: bool = False,
    discovered_pid: int | None = None,
) -> int:
    """Explicit connect can be repeated independently of the first terminal start."""
    import tempfile
    from concurrent.futures import ThreadPoolExecutor

    first = not connect and not (home / "welcomed").exists()
    local = _own_port(home) == port
    original_pid = _server_pid(home)
    if connect and (original_pid != discovered_pid or (original_pid is not None and not local)):
        raise LocalInstallError("The local server changed during discovery. Retry connect.")
    entry = _agent_entry() if local else _mcp_url(port)
    env = _entry_environment(home) if local else {}
    found = [(tool, path) for tool in _TOOLS if (path := shutil.which(tool.program))]
    if dry_run:
        print("Dry run. Listing client settings without adding entries.")
    if not local:
        print(f"Using {entry}. Start this server separately whenever it is offline.")
    if not found:
        print("No Claude Code, Codex or Antigravity on this computer. In another MCP client,")
        if isinstance(entry, str):
            print(f"add this HTTP server: {entry}")
        else:
            print(f"add this as a local (stdio) server command: {' '.join(entry or ['uvx', 'unitares'])}")
            if env:
                print(f"with these environment settings: {' '.join(f'{name}={value}' for name, value in env.items())}")
        if connect:
            return 1

    missing = []
    already: list[str] = []
    plugin = failed = False
    if found:
        print("Checking which agents are set up...", flush=True)
        # Never list from the caller's project (it may be trusted and start
        # stdio servers). A preview doesn't even need a UNITARES home.
        with tempfile.TemporaryDirectory() as folder, ThreadPoolExecutor(len(found)) as pool:
            listings = list(pool.map(lambda t: _listing(t[1], t[0], Path(folder)), found))
        plugin = any(listing.plugin for listing in listings)
        width = max(len(tool.name) for tool, _ in found)
        for (tool, path), listing in zip(found, listings):
            state = {
                "connected": "set up", "off": "set up, but turned off in its settings",
                "failing": "set up, but it did not connect when last checked",
                "missing": "not set up", None: "could not check",
            }[listing.state]
            print(f"  {tool.name:<{width}}  {state}")
            if not local and listing.launcher and listing.state != "off":
                print(f"  Warning: {tool.name} uses a local launcher (`{listing.launcher}`)."
                      " It can start a separate store if this server stops or listens on a different port.")
                print(f"  To switch, point that entry at {entry} over HTTP.")
            if listing.state == "failing":
                print(f"  {'':<{width}}  to see why: {tool.program} mcp get {listing.off}")
            if listing.state == "off":
                if not local and listing.launcher:
                    hint = f"before enabling `{listing.off}`, switch its local launcher to {entry} over HTTP"
                else:
                    hint = _TURN_ON.get(tool.program, "turn it on in its settings").format(name=listing.off)
                print(f"  {'':<{width}}  {hint}")
            if listing.state == "missing":
                missing.append((tool, path))
            elif listing.state is not None:
                already.append(tool.name)
            if listing.state in (None, "failing"):
                failed = True
    if already and (first or connect):
        print(f"Connections for existing entries in {_listed(already)} were not tested here."
              " Use each client's `mcp list` to see its settings.")
    if connect and not missing:
        return int(failed)
    if missing and entry is None:
        print("To set them up, install uv (https://docs.astral.sh/uv/) and run this again.")
        return 1
    if dry_run:
        for tool, path in missing:
            print(f"  Would run: {_shown(_add_command(tool, path, entry, env), tool)}")
        return int(failed)

    if entry is not None:
        # connect must never launch anything that could start a replacement
        # store. Only an interactive local start also exercises the launcher.
        if connect or isinstance(entry, str):
            command = _mcp_url(port)
            problem = _http_answers(command)
        else:
            problem = _entry_answers(entry, env)
            command = " ".join([Path(entry[0]).name, *entry[1:]])
        if local and (_own_port(home) != port or _server_pid(home) != original_pid):
            problem = "the local server changed during setup"
        if problem:
            print(f"Check failed: `{command}` ({problem}). No entries were added.")
            if isinstance(entry, str):
                print(f"If authentication is required, add {entry} manually with credentials in each client.")
            elif any(os.environ.get(name, "").strip() for name in _TOKENS):
                print("The entries do not carry this terminal's token. Configure authentication in each client.")
            return 1
        if first or connect:
            print(f"Checked: UNITARES answered through `{command}`.")

        if missing and (first or connect) and not yes:
            print("This adds a server named unitares to each, for every folder. To take it out again:")
            print("  " + "; ".join(_REMOVE[tool.program] for tool, _ in missing))
            yes = _ask(f"Set up {_listed([tool.name for tool, _ in missing])} now?")
        if yes:
            with tempfile.TemporaryDirectory() as folder:
                for tool, path in missing:
                    if not _register(tool, path, entry, env, Path(folder)):
                        failed = True
        elif missing:
            print("To set up by hand:")
            for tool, path in missing:
                print(f"  {_shown(_add_command(tool, path, entry, env), tool)}")
    if not first:
        return int(failed)
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    (home / "welcomed").write_text("The first terminal start showed its welcome.\n", encoding="utf-8")
    print()
    print("Try it: in a new agent session, ask")
    print('  "Save a note in unitares: hello from my first session."')
    print("then, in another new session,")
    print('  "What notes are in unitares?"')
    print(f"Saved notes also show on the dashboard, under Discoveries: http://127.0.0.1:{port}/dashboard")
    if not plugin:
        print()
        print("Agents use UNITARES when you ask them to. To have them use it on their own,")
        print(f"add the plugin: {_PLUGIN_URL}")
        print("In Claude Code and Codex it brings its own connection, so once it is in, remove the")
        print("entry set up here (`claude mcp remove unitares -s user`, `codex mcp remove unitares`),")
        print("or every tool shows twice. Antigravity keeps its entry.")
        if local:
            print("The plugin does not start the server. Type `uvx unitares` after each restart.")
        else:
            print(f"Make sure the plugin points to {entry} before removing any entry.")
    return int(failed)


def _installed_version() -> str:
    """The version the server will report: a checkout's VERSION, else the package's own."""
    from src.versioning import load_version_from_file

    return load_version_from_file(PACKAGE_ROOT)


def cli_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="unitares",
        description="Run UNITARES, or connect an agent to it. With no command it does whichever is needed.",
    )
    # `serve` is what the launcher runs for itself; it is accepted but not listed.
    parser.add_argument(
        "command",
        nargs="?",
        choices=("status", "stop", "connect", "serve"),
        metavar="{status,stop,connect}",
        help="status: show whether it is running and where your data and settings are. "
        "stop: stop the server and keep your data. connect: add a running server to installed agents.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--yes", action="store_true", help="connect: add missing entries without asking")
    mode.add_argument("--dry-run", action="store_true", help="connect: show planned entries without adding them")
    parser.add_argument("--version", action="version", version=f"unitares {_installed_version()}")
    args = parser.parse_args(argv)
    if args.command != "connect" and (args.yes or args.dry_run):
        parser.error("--yes and --dry-run require connect")
    try:
        if fcntl is None:
            raise LocalInstallError("Windows is not supported yet; run it inside WSL, or use the Docker install")
        if args.command == "serve":
            return serve()
        if args.command == "status":
            return _show_status(server_home())
        if args.command == "stop":
            return _stop(server_home())
        if args.command == "connect":
            if not (args.yes or args.dry_run or sys.stdin.isatty()):
                parser.error("use connect --dry-run or connect --yes without a terminal")
            home = server_home()
            discovered_pid = _server_pid(home)
            port = running_port(home)
            if port is None or not _ready(port):
                raise LocalInstallError("No running UNITARES server ready. Start your server and retry connect.")
            return _welcome(
                home, port, connect=True, yes=args.yes, dry_run=args.dry_run, discovered_pid=discovered_pid,
            )
        interactive = sys.stdin.isatty()
        port = ensure_running(announce=True) if interactive else ensure_running()
        if interactive:
            code = _show_status(server_home())
            if code == 0:
                _welcome(server_home(), port)
            return code
        import anyio

        anyio.run(_join, port)
        return 0
    except LocalInstallError as exc:
        print(f"unitares: {exc}", file=sys.stderr)
        return 1
    except (BrokenPipeError, KeyboardInterrupt):
        return 0
    except BaseExceptionGroup as group:
        # The agent went away while a reply was being written to it.
        if group.split((BrokenPipeError, KeyboardInterrupt))[1] is not None:
            raise
        return 0


if __name__ == "__main__":
    raise SystemExit(cli_main())
