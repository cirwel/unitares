"""``unitares``: the whole server from one install, with its own database.

One command does everything a person needs:

- An agent runs it as a local (stdio) MCP server. The first agent starts the
  shared server; later ones join it. If UNITARES is already running on this
  machine, however it was installed, the agent joins that one instead.
- Typed in a terminal, it starts the server and prints the dashboard address.

``unitares status``, ``unitares stop``, ``unitares connect`` and ``unitares doctor`` are the other commands.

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
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
from typing import Any, Iterator, NamedTuple
import urllib.error
import urllib.parse
import urllib.request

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


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None


def _health(port: int, timeout: float = 1.0) -> dict[str, Any] | None:
    """The /health answer of a UNITARES server on this port, or None."""
    opener = urllib.request.build_opener(_NoRedirect())
    try:
        try:
            reply = opener.open(f"http://127.0.0.1:{port}/health", timeout=timeout)
        except urllib.error.HTTPError as exc:
            if 300 <= exc.code < 400:
                exc.close()
                return None
            reply = exc  # A starting server answers 503 with the same kind of body.
        with reply:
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
        True, "Offer short edit leases. Automatic checks before edits require optional client hooks.\n"
        "# The file_claim tool works independently. It shares plans and never blocks an edit.",
        "UNITARES_FILE_LEASES_ENABLED", "1", "0",
    ),
    "other_models": _Switch(
        True, "Let `consult` ask Claude, Codex, Antigravity, Hermes, Muse, Grok or OpenCode through the apps signed in here.\n"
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


# pixeltable_pgserver falls back to runtime_path / <10-char sha256> when pgdata
# cannot hold a PostgreSQL Unix socket. Leaving 11 bytes for "/<10-char-hash>"
# keeps the resulting socket directory at or below _MAX_PGDATA_BYTES.
_PGSERVER_HASH_SUFFIX_BYTES = 11


def _private_socket_parent_candidates() -> list[Path]:
    """Short parent directories where a private 0700 socket dir can be created."""
    candidates: list[Path] = []
    xdg_runtime = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    if xdg_runtime:
        runtime_path = Path(xdg_runtime)
        try:
            st = runtime_path.lstat()
            if (
                stat.S_ISDIR(st.st_mode)
                and not stat.S_ISLNK(st.st_mode)
                and st.st_uid == os.geteuid()
                and (st.st_mode & 0o077) == 0
            ):
                candidates.append(runtime_path)
        except OSError:
            pass
    for raw in (Path(tempfile.gettempdir()), Path("/tmp")):
        if raw not in candidates:
            candidates.append(raw)
    return candidates


def _prepare_pg_socket_root(home: Path) -> tuple[Path, Path | None]:
    """Return ``(pgdata, private_socket_root)`` for embedded PostgreSQL.

    When ``home / "database"`` fits within ``_MAX_PGDATA_BYTES``, the socket
    lives directly inside it and ``private_socket_root`` is ``None``.

    When it is longer (for example under macOS ``/private/var/folders/...`` or
    a deep ``XDG_DATA_HOME``), create an atomic owner-only (``0700``) short
    runtime directory for ``pixeltable_pgserver`` so the socket never lands in
    a shared world-writable temporary directory. Root refuses long paths rather
    than letting ``pixeltable_pgserver`` chmod a fallback socket directory to
    ``0777`` for its ``pgserver`` user.
    """
    pgdata = home / "database"
    if len(os.fsencode(pgdata)) <= _MAX_PGDATA_BYTES:
        return pgdata, None
    if os.geteuid() == 0:
        _check_pgdata_path(home)
    # mkdtemp(prefix="u-") adds "/u-" + 8 random chars = 11 bytes; pgserver
    # appends "/<10-char-hash>" = 11 bytes.
    max_parent_bytes = _MAX_PGDATA_BYTES - _PGSERVER_HASH_SUFFIX_BYTES - 11
    for parent in _private_socket_parent_candidates():
        if len(os.fsencode(parent)) > max_parent_bytes or not parent.is_dir():
            continue
        try:
            created = Path(tempfile.mkdtemp(prefix="u-", dir=str(parent)))
        except OSError:
            continue
        if len(os.fsencode(created)) + _PGSERVER_HASH_SUFFIX_BYTES <= _MAX_PGDATA_BYTES:
            return pgdata, created
        with contextlib.suppress(OSError):
            created.rmdir()
    _check_pgdata_path(home)
    return pgdata, None  # pragma: no cover - _check_pgdata_path always raises above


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
        # Check/prepare the socket root before read_settings or install_program
        # so callers that must refuse (root or no short parent) fail fast
        # without writing settings.toml or copying the program tree.
        pgdata, private_socket_root = _prepare_pg_socket_root(home)
        database = None
        try:
            settings = read_settings(home)  # Before anything is started for a file that cannot be read.
            program = install_program(home)
            if stopping:
                return 0
            if private_socket_root is not None:
                pixeltable_pgserver.PostgresServer.runtime_path = private_socket_root
            database = pixeltable_pgserver.get_server(pgdata)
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
            if database is not None:
                database.cleanup()
            if private_socket_root is not None:
                shutil.rmtree(private_socket_root, ignore_errors=True)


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


async def _join(port: int, workspace=None) -> None:
    """Pass MCP messages between this agent's stdio and the shared server."""
    import anyio
    from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client
    from mcp.server.stdio import stdio_server

    if workspace is None:
        from src.workspace_bridge import WorkspaceBridge

        workspace = WorkspaceBridge()
    failure: list[str] = []

    async with (
        stdio_server() as (from_agent, to_agent),
        create_mcp_http_client(headers=_authorization()) as http,
        streamable_http_client(f"http://127.0.0.1:{port}/mcp/", http_client=http) as streams,
        anyio.create_task_group() as tasks,
    ):
        from_server, to_server = streams[0], streams[1]

        async def agent_to_server() -> None:
            async for message in from_agent:
                # An unreadable line from the agent has no request to answer.
                if isinstance(message, Exception):
                    continue
                try:
                    reply = await workspace.from_client(message)
                    if reply is not None:
                        await to_agent.send(reply)
                        continue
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
                    workspace.from_server(message)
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
    _Tool("OpenCode", "opencode", ("debug", "config", "--standalone")),
)
_PLUGIN_URL = "https://github.com/cirwel/unitares-governance-plugin"
_REMOVE = {
    "claude": "claude mcp remove unitares -s user",
    "codex": "codex mcp remove unitares",
    "agy": "agy mcp remove unitares",
    "opencode": "remove unitares from your OpenCode config (e.g. ~/.config/opencode/opencode.json)",
}
# Ways to reach a server that asks for a token. The entries do not carry them.
_TOKENS = ("UNITARES_MCP_BEARER_TOKEN", "UNITARES_STDIO_PROXY_HTTP_BEARER_TOKEN")
_TURN_ON = {
    "codex": "to turn it on: set enabled = true under [mcp_servers.{name}] in ~/.codex/config.toml",
    "agy": "to turn it on: agy mcp enable {name}",
    "opencode": "to turn it on: enable {name} in your OpenCode config (e.g. ~/.config/opencode/opencode.json)",
}


class _Registration(NamedTuple):
    name: str
    state: str  # "configured", "off", "failing", "auth"
    connection: str
    launcher: bool
    connected: bool = False
    transport: str | None = None
    target: str | None = None
    auth_configured: bool | None = None
    env: tuple[tuple[str, str], ...] = ()


def _is_plugin_name(name: str) -> bool:
    return name.lower() == "unitares-governance" or name.lower().startswith("plugin:unitares-governance:")


def _is_plugin_entry(entry: _Registration) -> bool:
    return _is_plugin_name(entry.name)


def _has_bearer_header(headers: Any) -> bool:
    """True when a static HTTP header map supplies an Authorization: Bearer value."""
    if not isinstance(headers, dict):
        return False
    for k, v in headers.items():
        if str(k).strip().lower() == "authorization" and isinstance(v, str):
            val = v.strip()
            if val.lower().startswith("bearer ") and len(val) > 7:
                return True
    return False


def _auth_env_header_var(headers: Any) -> str | None:
    """Return the env var name bound to Authorization in an env-backed header map, if any."""
    if not isinstance(headers, dict):
        return None
    for k, v in headers.items():
        if str(k).strip().lower() == "authorization" and isinstance(v, str) and v.strip():
            return v.strip()
    return None


def _env_var_populated(var_name: Any, entry_env: dict[str, Any]) -> bool:
    if not isinstance(var_name, str) or not var_name.strip():
        return False
    key = var_name.strip()
    raw_val = entry_env.get(key)
    if isinstance(raw_val, (str, int, float)) and str(raw_val).strip():
        return True
    return bool(os.environ.get(key, "").strip())


def _deep_merge_dict(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for k, v in overlay.items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = _deep_merge_dict(merged[k], v)
        else:
            merged[k] = v
    return merged


def _display_command(target: str) -> list[str]:
    """Read a CLI display, which can contain literal spaces and apostrophes."""
    import shlex

    try:
        words = shlex.split(target)
    except ValueError:
        # Client displays need not be shell-quoted, e.g. /Users/O'Brien/bin/tool.
        words = target.split()
    # An unquoted path with spaces and a wrapper with arguments can look
    # identical. Only join words if the full local executable exists.
    if target.startswith("/") and target.endswith(("/uvx unitares", "/unitares")):
        executable = target.removesuffix(" unitares")
        if " " in executable and shutil.which(executable):
            return [executable] if executable == target else [executable, "unitares"]
    return words


def _connection(target: str | list[str], port: int) -> tuple[bool, str]:
    """Recognize standard targets under custom names. Never display URLs, arguments or env."""
    if isinstance(target, str) and target.lower().startswith(("http://", "https://")):
        url = urllib.parse.urlsplit(target)
        if url.hostname in ("localhost", "127.0.0.1", "::1"):
            current = url.port == port and url.path in ("/mcp", "/mcp/")
            where = f" on port {url.port}" if url.port else ""
            return current, f"local HTTP{where}, needs a running server"
        return False, "remote HTTP"
    if not isinstance(target, str) and not (isinstance(target, list) and all(isinstance(v, str) for v in target)):
        raise ValueError("invalid server command")
    words = _display_command(target) if isinstance(target, str) else target
    if words:
        command = [Path(words[0]).name, *words[1:]]
        for prefix in (["uvx", "unitares"], ["unitares"]):
            if command[:len(prefix)] != prefix:
                continue
            args = command[len(prefix):]
            options = iter(args)
            paths = {}
            for arg in options:
                if arg in {"--workspace-inspect", "--workspace-record"}:
                    continue
                name, equals, path = arg.partition("=")
                if name not in {"--workspace", "--workspace-registry"}:
                    return False, ""
                value = path if equals else next(options, "")
                if not Path(value).is_absolute():
                    return False, ""
                paths[name] = value
            if not args or "--workspace" in paths:
                return True, "stdio, starts or joins UNITARES"
    return False, ""


def _opencode_servers(output: str) -> dict[str, dict[str, Any]]:
    """Resolve v2 server replacements and v1 flag/header overlays before matching targets."""
    parsed = json.loads(output)
    docs = parsed if isinstance(parsed, list) else [parsed]
    by_name: dict[str, dict[str, Any]] = {}
    for doc in docs:
        if not isinstance(doc, dict):
            raise ValueError("invalid config document")
        info = doc.get("info", doc)
        if not isinstance(info, dict) or not isinstance(info.get("mcp", {}), dict):
            raise ValueError("invalid MCP config")
        mcp = info.get("mcp", {})
        servers = mcp.get("servers", {})
        if not isinstance(servers, dict) or not all(isinstance(cfg, dict) for cfg in servers.values()):
            raise ValueError("invalid server list")
        for name, cfg in servers.items():
            by_name[name] = dict(cfg)
        for name, cfg in mcp.items():
            if name == "servers":
                continue
            if isinstance(cfg, dict):
                previous = dict(by_name.get(name, {}))
                if "enabled" in cfg or "disabled" in cfg:
                    previous.pop("disabled", None)
                    previous.pop("enabled", None)
                by_name[name] = _deep_merge_dict(previous, cfg)
            elif name.lower() == "unitares" or _is_plugin_name(name):
                raise ValueError("invalid server entry")
    return by_name


def _target(config: dict[str, Any]) -> str | list[str]:
    """Read a structured URL or argv without tokenizing paths with spaces."""
    if config.get("url"):
        return config["url"]
    command = config.get("command") or ""
    args = config.get("args") or []
    if not isinstance(args, list):
        raise ValueError("invalid server arguments")
    return [*command, *args] if isinstance(command, list) else [command, *args]


def _reported_state(status: str) -> str | None:
    """Recognize the same client status when locating and interpreting it."""
    status = status.strip().lower()
    if "disabled" in status:
        return "off"
    if "needs auth" in status or status in ("unauthenticated", "needs_auth", "expired", "not_logged_in"):
        return "auth"
    if "fail" in status or status.startswith(("✘", "✗")):
        return "failing"
    if status.startswith(("✓", "✔", "!", "⚠", "connected")):
        return "configured"
    return None


def _reported_connected(status: str) -> bool:
    """True only when a client explicitly reports a verified live connection."""
    low = status.strip().lower()
    if _reported_state(low) in ("off", "auth", "failing"):
        return False
    cleaned = low.lstrip("✓✔ ").strip()
    return cleaned == "connected" or cleaned.startswith("connected ")


def _format_target(target: str | list[str]) -> str | None:
    import shlex

    if isinstance(target, str):
        return target.strip() or None
    parts = [p for p in target if p]
    return shlex.join(parts) if parts else None


def _servers(tool: _Tool, output: str, port: int = DEFAULT_PORT) -> list[_Registration]:
    """Return recognizable registrations. Raise on unreadable lists so setup skips that client."""
    entries: list[_Registration] = []

    def add(
        name: str,
        target: str | list[str],
        enabled: bool,
        status: str = "",
        settings: dict[str, Any] | None = None,
        *,
        transport: str | None = None,
        connected: bool = False,
        auth_configured: bool | None = None,
    ) -> None:
        if not isinstance(name, str) or not name.strip():
            raise ValueError("missing server name")
        known, connection = _connection(target, port)
        if not (known or name.lower() == "unitares" or _is_plugin_name(name)):
            return
        if not isinstance(status, str):
            raise ValueError("invalid server status")
        state = (_reported_state(status) or "configured") if enabled else "off"
        launcher = known and not (isinstance(target, str) and target.lower().startswith(("http://", "https://")))
        if launcher and isinstance(settings, dict):
            configured_port = str(settings.get("UNITARES_LOCAL_PORT", ""))
            if configured_port.isascii() and configured_port.isdigit() and len(configured_port) <= 5:
                connection += f", port {configured_port}"
            if settings.get("UNITARES_LOCAL_HOME"):
                connection += ", custom data folder"
        raw_env = settings if isinstance(settings, dict) else {}
        env_items = tuple(
            (str(k), str(v))
            for k, v in raw_env.items()
            if isinstance(k, str) and isinstance(v, (str, int, float))
        )
        entries.append(_Registration(
            name=name,
            state=state,
            connection=connection,
            launcher=launcher,
            connected=connected and state == "configured",
            transport=transport,
            target=_format_target(target),
            auth_configured=auth_configured,
            env=env_items,
        ))

    if tool.program == "codex":
        servers = json.loads(output)
        if not isinstance(servers, list):
            raise ValueError("invalid server list")
        for server in servers:
            if not isinstance(server, dict):
                raise ValueError("invalid server entry")
            transport = server.get("transport", server)
            if not isinstance(transport, dict):
                raise ValueError("invalid transport")
            if "transport" in server and not transport:
                raise ValueError("missing transport details")
            raw_type = str(transport.get("type") or "").lower()
            raw_target = _target(transport)
            if raw_type in ("streamable_http", "http", "sse") or (
                isinstance(raw_target, str) and raw_target.lower().startswith(("http://", "https://"))
            ):
                transport_kind: str | None = "http"
            elif raw_type == "stdio" or (isinstance(raw_target, list) and any(raw_target)):
                transport_kind = "stdio"
            else:
                transport_kind = None
            auth_configured: bool | None = None
            if transport_kind == "http":
                raw_env_dict = transport.get("env") if isinstance(transport.get("env"), dict) else {}
                bearer_env = transport.get("bearer_token_env_var")
                auth_env_var = _auth_env_header_var(transport.get("env_http_headers"))
                helper = transport.get("http_headers_helper")
                if _has_bearer_header(transport.get("http_headers")):
                    auth_configured = True
                elif isinstance(bearer_env, str) and bearer_env.strip():
                    auth_configured = True if _env_var_populated(bearer_env, raw_env_dict) else None
                elif auth_env_var is not None:
                    auth_configured = True if _env_var_populated(auth_env_var, raw_env_dict) else None
                elif isinstance(helper, str) and helper.strip():
                    auth_configured = None  # Helper output cannot be inspected statically.
                else:
                    auth_configured = False
            add(
                server["name"],
                raw_target,
                server.get("enabled") is not False,
                server.get("auth_status") or "",
                transport.get("env"),
                transport=transport_kind,
                auth_configured=auth_configured,
            )
    elif tool.program == "opencode":
        for name, cfg in _opencode_servers(output).items():
            if not any(k in cfg for k in ("type", "command", "url", "enabled", "disabled")):
                if name.lower() == "unitares" or _is_plugin_name(name):
                    raise ValueError("incomplete server entry")
                continue
            raw_type = str(cfg.get("type") or "").lower()
            raw_target = _target(cfg)
            if raw_type in ("remote", "http", "sse") or (
                isinstance(raw_target, str) and raw_target.lower().startswith(("http://", "https://"))
            ):
                transport_kind = "http"
            elif raw_type in ("local", "stdio") or (isinstance(raw_target, list) and any(raw_target)):
                transport_kind = "stdio"
            else:
                transport_kind = None
            auth_configured = _has_bearer_header(cfg.get("headers")) if transport_kind == "http" else None
            add(
                name,
                raw_target,
                cfg.get("disabled") is not True and cfg.get("enabled") is not False,
                settings=cfg.get("environment"),
                transport=transport_kind,
                auth_configured=auth_configured,
            )
    elif tool.program in ("agy", "claude"):
        output = re.sub(r"\x1b\[[0-9;]*m", "", output)
        lines = [line.strip() for line in output.splitlines() if line.strip()]
        if tool.program == "claude" and lines and lines[0].startswith("Checking MCP server health"):
            lines.pop(0)
        if len(lines) == 1 and lines[0].startswith("No MCP servers configured"):
            return []
        if tool.program == "agy":
            if not lines or lines[0].split()[:3] != ["NAME", "TYPE", "STATUS"]:
                raise ValueError("missing server table")
            for line in lines[1:]:
                if not line.strip("- "):
                    continue
                name, raw_type, status, target = line.split(None, 3)
                if status.lower() == "needs":
                    suffix, target = target.split(None, 1)
                    status += " " + suffix
                low_t = raw_type.lower()
                transport_kind = "http" if low_t in ("http", "streamable_http", "sse") else (low_t or None)
                add(name, target, status.lower() != "disabled", status, transport=transport_kind)
        else:
            if not lines:
                raise ValueError("incomplete server list")
            records: list[str] = []
            for line in lines:
                if re.match(r"^\S+: ", line):
                    records.append(line)
                elif records:
                    records[-1] = f"{records[-1]} {line}"
                else:
                    raise ValueError("unrecognized server line")
            for record in records:
                name, sep, body = record.partition(": ")
                # Both arguments and diagnostics may contain " - ". Stop at
                # the first reported state and leave the error details out.
                parts = body.split(" - ")
                boundary = next((i for i in range(1, len(parts)) if _reported_state(parts[i])), None)
                if boundary is None:
                    if len(parts) != 2:
                        raise ValueError("ambiguous server status")
                    boundary = 1
                raw_target, status = " - ".join(parts[:boundary]), parts[boundary]
                if not sep or not raw_target or not status:
                    raise ValueError("unrecognized server line")
                low_target = raw_target.lower()
                clean_target = re.sub(r"\s+\((HTTP|SSE|stdio)\)$", "", raw_target, flags=re.I)
                is_http = (
                    "(http)" in low_target
                    or "(sse)" in low_target
                    or clean_target.lower().startswith(("http://", "https://"))
                )
                transport_kind = "http" if is_http else ("stdio" if clean_target else None)
                add(
                    name,
                    clean_target,
                    True,
                    status,
                    transport=transport_kind,
                    connected=_reported_connected(status),
                )
    else:
        raise ValueError("unknown client")
    return entries


def _listing(path: str, tool: _Tool, home: Path, port: int = DEFAULT_PORT) -> list[_Registration] | None:
    """Only a readable list with no matches permits an offer. None means unknown."""
    try:
        # Run from this install's directory (or `/` on read-only checks when
        # `home` does not exist) rather than loading project-local config or creating dirs.
        cwd = home if home.is_dir() else Path("/")
        done = subprocess.run(
            [path, *tool.list_args], cwd=cwd, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=30,
        )
        return _servers(tool, done.stdout, port) if done.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError):
        return None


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


def _add_command(tool: _Tool, path: str, entry: list[str], env: dict[str, str]) -> list[str]:
    settings = [f"{name}={value}" for name, value in env.items()]
    if tool.program == "claude":
        # The name comes first: `-e` takes every value up to the next option.
        return [path, "mcp", "add", "unitares", "--scope", "user",
                *[part for setting in settings for part in ("-e", setting)], "--", *entry]
    if tool.program == "codex":
        return [path, "mcp", "add", "unitares",
                *[part for setting in settings for part in ("--env", setting)], "--", *entry]
    if tool.program == "opencode":
        # OpenCode v2.6+: non-interactive `mcp add --global` writes to global
        # opencode.json with `stdin=DEVNULL` and reads local stdio args after `--`.
        return [path, "mcp", "add", "--global",
                *[part for setting in settings for part in ("--env", setting)], "unitares", "--", *entry]
    if tool.program == "agy":
        # Antigravity reads its options only before the name.
        return [path, "mcp", "add", *[part for setting in settings for part in ("--env", setting)], "unitares", *entry]
    raise LocalInstallError(f"unsupported tool: {tool.program}")
def _remove_command(tool: _Tool, path: str, name: str = "unitares") -> list[str] | None:
    if tool.program == "claude":
        return [path, "mcp", "remove", name, "-s", "user"]
    if tool.program == "codex":
        return [path, "mcp", "remove", name]
    if tool.program == "agy":
        return [path, "mcp", "remove", name]
    return None


def _inspect_claude_manual_entry(path: str, home: Path, name: str = "unitares") -> tuple[list[str], dict[str, str]] | None:
    """Inspect a user-scoped Claude Code stdio MCP entry before removing it so
    restoration reproduces the exact deleted command and non-secret env vars.
    Returns None if the entry cannot be read, is not user-scoped stdio, or
    carries custom/secret environment settings."""
    try:
        done = subprocess.run(
            [path, "mcp", "get", name], cwd=home, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if done.returncode != 0:
        return None
    scope = entry_type = command = None
    args: list[str] = []
    captured_env: dict[str, str] = {}
    in_env = False
    for raw_line in done.stdout.splitlines():
        line = raw_line.replace("\r", "")
        stripped = line.strip()
        if not stripped:
            in_env = False
            continue
        if in_env:
            if line.startswith("    ") and "=" in stripped:
                k, _, v = stripped.partition("=")
                key = k.strip()
                if key not in ("UNITARES_LOCAL_PORT", "UNITARES_LOCAL_HOME"):
                    return None
                captured_env[key] = v.strip()
                continue
            in_env = False
        if stripped.startswith("Scope:"):
            scope = stripped.partition(":")[2].strip()
        elif stripped.startswith("Type:"):
            entry_type = stripped.partition(":")[2].strip().lower()
        elif stripped.startswith("Command:"):
            command = stripped.partition(":")[2].strip()
        elif stripped.startswith("Args:"):
            raw_args = stripped.partition(":")[2].strip()
            if raw_args:
                import shlex
                try:
                    args = shlex.split(raw_args)
                except ValueError:
                    return None
        elif stripped.startswith("Environment:"):
            rest = stripped.partition(":")[2].strip()
            if rest:
                return None
            in_env = True
        elif stripped.startswith(("URL:", "Headers:")):
            return None
    if not scope or "user config" not in scope.lower():
        return None
    if entry_type != "stdio" or not command:
        return None
    argv = [command, *args]
    base_cmd = Path(argv[0]).name
    if not ((base_cmd == "uvx" and argv[1:] == ["unitares"]) or (base_cmd == "unitares" and not argv[1:])):
        return None
    return argv, captured_env


def _shown(command: list[str], tool: _Tool) -> str:
    """A command as the person would type it."""
    import shlex

    return shlex.join([tool.program, *command[1:]])


def _entry_answers(entry: list[str], env: dict[str, str]) -> str | None:
    """Start the agents' command the way an agent does and ask it to begin an
    MCP session. None when the server answers; otherwise what went wrong."""
    import select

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
    try:
        agent = subprocess.Popen(
            entry, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env={**started_with, **env}, start_new_session=True,
        )
    except OSError:
        return "could not start the command"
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
    if isinstance(answer, dict) and isinstance(answer.get("result"), dict) and answer["result"].get("serverInfo"):
        return None
    return "no MCP initialization reply"


def _listed(names: list[str]) -> str:
    return " and ".join(names) if len(names) < 3 else f"{', '.join(names[:-1])} and {names[-1]}"


def _ask(question: str, wait: float = 120.0) -> str | None:
    """Read one complete line. An unattended terminal must not wait forever."""
    import select

    print(question, end=" ", flush=True)
    stdin = sys.stdin.fileno()
    deadline = time.monotonic() + wait
    typed = b""
    while b"\n" not in typed:
        left = deadline - time.monotonic()
        ready, _, _ = select.select([stdin], [], [], max(left, 0))
        if not ready:
            print("\n(no answer, so nothing was changed)")
            return None
        chunk = os.read(stdin, 1024)
        if not chunk:  # The end of input, before a whole line.
            print()
            return None
        typed += chunk
    return typed.split(b"\n", 1)[0].decode(errors="replace").strip().lower()


def _choose_clients(missing: list[tuple[_Tool, str]]) -> list[tuple[_Tool, str]]:
    """Resolve the entire selection before running any add command."""
    if len(missing) == 1:
        answer = _ask(f"Set up {missing[0][0].name} now? [Y/n]")
        return missing if answer in ("", "y", "yes") else []
    choices = {str(i): pair for i, pair in enumerate(missing, 1)}
    menu = "  ".join(f"{i}) {tool.name}" for i, (tool, _) in choices.items())
    answer = _ask(f"{menu}\nChoose clients by number (e.g. 1,2), all, or Enter to skip:")
    if answer == "all":
        return missing
    if not answer or answer in ("n", "no"):
        return []
    selected = {number.strip() for number in answer.split(",")}
    if not selected <= choices.keys():
        print("Invalid selection. No clients changed.")
        return []
    return [pair for i, pair in choices.items() if i in selected]


def _show_registration(tool: _Tool, entry: _Registration, width: int) -> None:
    state = {
        "configured": "set up", "off": "set up, but turned off in its settings",
        "failing": "set up, but it did not connect when last checked",
        "auth": "set up, but needs authentication",
    }[entry.state]
    print(f"  {tool.name:<{width}}  {state}")
    # Only simple entry names are safe to include in a suggested shell command.
    name = entry.name if re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.:-]*", entry.name) else ""
    detail = " — ".join(filter(None, [name, entry.connection]))
    if detail:
        print(f"  {'':<{width}}  {detail}")
    if entry.state == "off" and name:
        key = json.dumps(name) if tool.program == "codex" and not re.fullmatch(r"[\w-]+", name) else name
        hint = _TURN_ON.get(tool.program, "turn it on in its settings").format(name=key)
        print(f"  {'':<{width}}  {hint}")
    if entry.state == "failing" and name and tool.program == "claude":
        print(f"  {'':<{width}}  to see why: claude mcp get {name}")


def _verify_claude_dedupe(
    path: str,
    home: Path,
    port: int,
    enabled_ours: list[_Registration],
) -> tuple[str, tuple[str, str, int] | None, tuple[list[str], dict[str, str]] | None]:
    """Verify whether Claude's manual `unitares` entry safely duplicates a live plugin entry.

    Returns ``(status, plugin_ep, snapshot)`` where status is one of
    ``"safe"``, ``"custom"``, ``"mismatch"``, or ``"unverified"``.
    """
    plugin_entries = [r for r in enabled_ours if _is_plugin_entry(r)]
    verified_plugin = next(
        (r for r in plugin_entries if r.connected and r.state == "configured"),
        None,
    )
    if verified_plugin is None or not any(
        r.name == "unitares" and not _is_plugin_entry(r) for r in enabled_ours
    ):
        return "unverified", None, None
    plugin_ep = _extract_url_endpoint(verified_plugin.target)
    snapshot = _inspect_claude_manual_entry(path, home, "unitares")
    if snapshot is None:
        return "custom", plugin_ep, None
    _, orig_env = snapshot
    manual_port_raw = orig_env.get("UNITARES_LOCAL_PORT", "").strip()
    manual_port = int(manual_port_raw) if manual_port_raw.isdigit() else (
        None if manual_port_raw else DEFAULT_PORT
    )
    manual_home_raw = orig_env.get("UNITARES_LOCAL_HOME", "").strip()
    env_xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    default_home = (
        Path(env_xdg).expanduser().resolve() / "unitares" / "server"
        if env_xdg
        else (Path.home() / ".local" / "share").resolve() / "unitares" / "server"
    )
    manual_home = (
        Path(manual_home_raw).expanduser().resolve()
        if manual_home_raw
        else default_home
    )
    same_endpoint = (
        plugin_ep is not None
        and _is_loopback_host(plugin_ep[1])
        and manual_port is not None
        and plugin_ep[2] == manual_port == port
        and manual_home == home.resolve()
    )
    if not same_endpoint:
        return "mismatch", plugin_ep, snapshot
    return "safe", plugin_ep, snapshot


def _connect_client(tool: _Tool, path: str, home: Path, port: int, entry: list[str], env: dict[str, str]) -> bool:
    # A client can change while the prompt is open. Only a known empty result permits a write.
    if _listing(path, tool, home, port) != []:
        print(f"  {tool.name}: skipped. Its settings changed or could not be checked.")
        return True
    command = _add_command(tool, path, entry, env)
    try:
        # Client diagnostics can contain the raw configuration, including credentials.
        done = subprocess.run(command, cwd=home, stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        print(f"  {tool.name}: could not finish setup. Check its MCP settings before retrying.")
        return False
    if done.returncode:
        print(f"  {tool.name}: setup failed (exit {done.returncode}). Check its MCP settings before retrying.")
        return False
    if tool.program == "opencode":
        # Older interactive OpenCode releases can cancel on closed stdin and exit 0.
        recheck = _listing(path, tool, home, port)
        if recheck is None:
            print("  OpenCode: could not verify setup. Check its MCP settings before retrying.")
            return False
        if not any(r.name == "unitares" and r.state == "configured" and r.launcher for r in recheck):
            print("  OpenCode: could not confirm the unitares launch command. Check opencode.json.")
            return False
    print(f"  {tool.name}: set up. Try UNITARES in a new session.")
    print(f"    To undo: {_REMOVE[tool.program]}")
    return True


def _welcome(
    home: Path,
    port: int,
    *,
    offer_missing: bool = False,
    interactive: bool = True,
    record_welcome: bool = True,
) -> bool:
    """Set up this computer's agents, check the connection, say what to try.

    The first time in full. With `offer_missing=True` (`unitares connect`),
    re-checks installed agents and offers to connect any missing ones without
    repeating or consuming the first-run walkthrough when `record_welcome=False`.
    After the first run, bare `unitares` shows only what still needs doing.
    Returns True unless an attempted add/remove operation failed.
    """
    from concurrent.futures import ThreadPoolExecutor

    # A server installed another way leaves this install's folder unmade, and
    # the tools are run from it.
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    first = not (home / "welcomed").exists()
    should_offer = interactive and (first or offer_missing)
    entry = _agent_entry()
    env = _entry_environment(home)
    found = [(tool, path) for tool in _TOOLS if (path := shutil.which(tool.program))]
    print()
    plugin = waiting_for_uv = had_failure = False
    already: list[str] = []  # Tools whose entry was there before; the check does not run it.
    if not found:
        print("No Claude Code, Codex, Antigravity or OpenCode on this computer. In another MCP client,")
        print(f"add this as a local (stdio) server command: {' '.join(entry or ['uvx', 'unitares'])}")
        if env:
            print(f"with these environment settings: {' '.join(f'{name}={value}' for name, value in env.items())}")
    else:
        print("Checking which agents are set up...", flush=True)
        with ThreadPoolExecutor(len(found)) as pool:
            listings = list(pool.map(lambda pair: _listing(pair[1], pair[0], home, port), found))
        width = max(len(tool.name) for tool, _ in found)
        missing = []
        dedupe_candidates: list[
            tuple[_Tool, str, list[str], list[str], tuple[str, str, int], tuple[list[str], dict[str, str]]]
        ] = []
        for (tool, path), registrations in zip(found, listings):
            if registrations is None:
                print(f"  {tool.name:<{width}}  could not check. Inspect its MCP settings before adding UNITARES.")
                continue
            if not registrations:
                print(f"  {tool.name:<{width}}  not set up")
                missing.append((tool, path))
                continue
            already.append(tool.name)
            for registration in registrations:
                plugin |= _is_plugin_name(registration.name)
            enabled_ours = [r for r in registrations if r.state != "off"]
            is_duplicate = len(enabled_ours) > 1 and any(r.state != "failing" for r in enabled_ours)
            if not is_duplicate:
                for registration in registrations:
                    _show_registration(tool, registration, width)
                continue
            names = ", ".join(r.name for r in enabled_ours)
            print(f"  {tool.name:<{width}}  duplicate entries ({names}) — every tool shows twice")
            plugin_entries = [r for r in enabled_ours if _is_plugin_entry(r)]
            manual_entries = [r for r in enabled_ours if not _is_plugin_entry(r)]
            plugin_verified = any(r.connected and r.state == "configured" for r in plugin_entries)
            has_manual_unitares = any(r.name == "unitares" for r in manual_entries)
            remove_cmd = _remove_command(tool, path, "unitares") if tool.program in ("claude", "codex") else None
            if plugin_entries and not plugin_verified:
                print(
                    f"  {'':<{width}}  keep the working manual entry until the plugin entry is verified reachable"
                )
                if remove_cmd is not None and has_manual_unitares and not any(r.state == "failing" for r in plugin_entries):
                    print(f"  {'':<{width}}  once verified, remove the duplicate by hand: {_shown(remove_cmd, tool)}")
            elif plugin_entries and plugin_verified and has_manual_unitares and remove_cmd is not None:
                if tool.program == "claude":
                    verdict, plugin_ep, snapshot = _verify_claude_dedupe(path, home, port, enabled_ours)
                else:
                    verdict, plugin_ep, snapshot = "custom", None, None
                if verdict == "custom" or snapshot is None:
                    print(
                        f"  {'':<{width}}  manual `unitares` entry has custom or unreadable settings; "
                        f"inspect `{tool.program} mcp get unitares` before removing by hand"
                    )
                elif verdict != "safe" or plugin_ep is None:
                    print(
                        f"  {'':<{width}}  manual `unitares` entry may target a different server/store than the plugin; "
                        f"inspect `{tool.program} mcp get unitares` before removing by hand"
                    )
                else:
                    orig_argv, orig_env = snapshot
                    restore_cmd = _add_command(tool, path, orig_argv, orig_env)
                    print(
                        f"  {'':<{width}}  the plugin's HTTP entry does not start UNITARES after a reboot; "
                        "the manual entry does"
                    )
                    dedupe_candidates.append((tool, path, remove_cmd, restore_cmd, plugin_ep, snapshot))
            else:
                print(f"  {'':<{width}}  remove one entry in {tool.name}'s settings so tools do not appear twice")
        if dedupe_candidates:
            answer = (
                _ask(
                    f"Remove the duplicate manual `unitares` entry from "
                    f"{_listed([tool.name for tool, _, _, _, _, _ in dedupe_candidates])}? [y/N]"
                )
                if should_offer
                else None
            )
            if answer in ("y", "yes"):
                for tool, path, remove_cmd, restore_cmd, approved_ep, approved_snapshot in dedupe_candidates:
                    current = _listing(path, tool, home, port)
                    current_enabled = [r for r in (current or ()) if r.state != "off"]
                    if current is not None and tool.program == "claude":
                        recheck_verdict, current_ep, current_snapshot = _verify_claude_dedupe(
                            path, home, port, current_enabled
                        )
                    else:
                        recheck_verdict, current_ep, current_snapshot = "unverified", None, None
                    still_safe = (
                        recheck_verdict == "safe"
                        and current_ep == approved_ep
                        and current_snapshot == approved_snapshot
                    )
                    if not still_safe:
                        print(f"  {tool.name}: skipped duplicate removal. Its settings changed or could not be checked.")
                        continue
                    try:
                        done = subprocess.run(
                            remove_cmd, cwd=home, stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60,
                        )
                        failure = None if done.returncode == 0 else f"exit {done.returncode}"
                    except (OSError, subprocess.TimeoutExpired):
                        failure = "could not finish removal"
                    restore = _shown(restore_cmd, tool)
                    if failure is not None:
                        had_failure = True
                        print(f"  {tool.name}: could not remove duplicate ({failure}). By hand: {_shown(remove_cmd, tool)}")
                        continue
                    recheck = _listing(path, tool, home, port)
                    enabled_after = [r for r in (recheck or ()) if r.state != "off"]
                    if (
                        recheck is not None
                        and len(enabled_after) == 1
                        and _is_plugin_entry(enabled_after[0])
                        and enabled_after[0].state == "configured"
                    ):
                        if enabled_after[0].connected:
                            print(f"  {tool.name}: removed duplicate manual entry. After a reboot, run `uvx unitares` to start the server.")
                        else:
                            print(
                                f"  {tool.name}: removed duplicate manual entry "
                                "(remaining plugin entry was not live-checked; verify in a new session). "
                                "After a reboot, run `uvx unitares` to start the server."
                            )
                        print(f"  To restore it: {restore}")
                    elif recheck is not None and len(enabled_after) > 1:
                        had_failure = True
                        print(f"  {tool.name}: duplicate entry still present. By hand: {_shown(remove_cmd, tool)}")
                    else:
                        had_failure = True
                        print(f"  {tool.name}: warning — UNITARES is no longer verified connected after removal.")
                        print(f"  To restore it: {restore}")
            else:
                print("To remove duplicate entries by hand (after a reboot, run `uvx unitares` to start the server):")
                for tool, _, remove_cmd, _, _, _ in dedupe_candidates:
                    print(f"  {_shown(remove_cmd, tool)}")
        if missing and entry is None:
            waiting_for_uv = True
            print("To set them up, install uv (https://docs.astral.sh/uv/) and run this again.")
        elif missing:
            selected = []
            if should_offer:
                print("Skip clients already connected through a plugin or another entry.")
                print("Setup adds unitares for every folder. Selected clients start or join it over stdio.")
                selected = _choose_clients(missing)
                for tool, path in selected:
                    if not _connect_client(tool, path, home, port, entry, env):
                        had_failure = True
            later = [pair for pair in missing if pair not in selected]
            if later:
                print("To choose clients later, run `uvx unitares connect`.")
                if not selected:
                    print("To set up by hand:")
                    for tool, path in later:
                        print(f"  {_shown(_add_command(tool, path, entry, env), tool)}")
    if entry is not None:
        problem = _entry_answers(entry, env)
        command = " ".join([Path(entry[0]).name, *entry[1:]])
        if problem is not None:
            log = home / "server.log"
            print(f"Check failed: `{command}` got no answer ({problem})." + (f" See {log}." if log.exists() else ""))
            if any(os.environ.get(name, "").strip() for name in _TOKENS):
                print("The entries do not carry this terminal's token; add it to each with its tool's env option.")
        elif should_offer or offer_missing:
            print(f"Checked: `{command}` reaches this server, as an agent starts it.")
            if already:
                print(f"Entries already in {_listed(already)} were not checked here;"
                      " their tool's `mcp list` shows how each is set.")
    if not first or not record_welcome:
        return not had_failure
    if not waiting_for_uv and not had_failure:  # Otherwise the next start offers setup again.
        (home / "welcomed").write_text("The first terminal start showed its welcome.\n", encoding="utf-8")
    print()
    print("Try it: in a new agent session, ask")
    print('  "Save a note in unitares: hello from my first session."')
    print("then, in another new session,")
    print('  "What notes are in unitares?"')
    print(f"Saved notes also show on the dashboard, under Discoveries: http://127.0.0.1:{port}/dashboard")
    print()
    print("If the server lists file_claim, try this in any connected client. No plugin needed.")
    print('  "Use UNITARES file_claim to claim the file I plan to edit and explain why."')
    print('  In another session, ask "List active file claims across checkouts before editing."')
    print("Ask the first agent to release its claim when done. Activity shows counts by default.")
    if not plugin:
        print()
        print("MCP tools work without hooks. For optional skills in Claude Code or Codex,")
        print(f"see the governance plugin: {_PLUGIN_URL}")
        print("Use one connection per client. If you switch to the plugin's connection, remove")
        print("the entry set up here (`claude mcp remove unitares -s user`, `codex mcp remove unitares`).")
        print("The plugin needs a running server. Start `uvx unitares` after each restart.")
    return not had_failure


def _installed_version() -> str:
    """The version the server will report: a checkout's VERSION, else the package's own."""
    from src.versioning import load_version_from_file

    return load_version_from_file(PACKAGE_ROOT)


# --- doctor (read-only structured diagnostics) --------------------------------

_DOCTOR_SCHEMA = "unitares.doctor.v1"
_HOOK_PYTHON = Path("/usr/bin/python3")
_SAFE_ENTRY_NAME = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9_.:-]*")
_VALID_MCP_PATHS = frozenset({
    "/mcp",
    "/mcp/",
    "/mcp/full",
    "/mcp/full/",
    "/mcp/progressive",
    "/mcp/progressive/",
})


def _claude_config_paths(user_home: Path) -> tuple[Path, Path]:
    """Return ``(claude_json_path, claude_dir)``, honoring ``CLAUDE_CONFIG_DIR``."""
    raw = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    if raw:
        claude_dir = Path(raw).expanduser()
        return claude_dir / ".claude.json", claude_dir
    return user_home / ".claude.json", user_home / ".claude"


def _codex_config_dir(user_home: Path) -> Path:
    """Return Codex config directory, honoring ``CODEX_HOME``."""
    raw = os.environ.get("CODEX_HOME", "").strip()
    return Path(raw).expanduser() if raw else user_home / ".codex"


def _configured_server_url() -> str:
    """Base URL of an external or remote UNITARES server for diagnostics (without /mcp)."""
    return os.environ.get("UNITARES_SERVER_URL", "").strip()


def _read_json_readonly(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _inspect_settings_readonly(home: Path) -> tuple[dict[str, bool] | None, str | None]:
    """Read settings.toml without creating `home` or writing defaults."""
    path = settings_file(home)
    if not path.is_file():
        return None, None
    try:
        chosen = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return None, f"cannot read {path}: {exc}"
    parsed: dict[str, bool] = {}
    for name, value in chosen.items():
        if name not in _SWITCHES:
            return None, f"{path}: unknown setting {name!r}"
        if not isinstance(value, bool):
            return None, f"{path}: {name} must be true or false"
        parsed[name] = value
    return {name: parsed.get(name, switch.default) for name, switch in _SWITCHES.items()}, None


def _extract_url_endpoint(raw: str | None) -> tuple[str, str, int] | None:
    if not raw or not isinstance(raw, str):
        return None
    try:
        parsed = urllib.parse.urlsplit(raw.strip())
        port = parsed.port
    except ValueError:
        return None
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        return None
    scheme = parsed.scheme.lower()
    return scheme, parsed.hostname.lower(), port or (443 if scheme == "https" else 80)


def _parse_strict_origin(raw: str) -> tuple[tuple[str, str, int] | None, str | None, str | None]:
    """Validate a base-origin URL (no path beyond `/`, no credentials, query, or fragment)."""
    try:
        parsed = urllib.parse.urlsplit(raw.strip())
        explicit_port = parsed.port
    except ValueError:
        return None, None, "is not a valid HTTP(S) URL"
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https") or not parsed.hostname:
        return None, None, "is not a valid HTTP(S) URL"
    if parsed.username is not None or parsed.password is not None:
        return None, None, "must not contain embedded credentials"
    if parsed.query or parsed.fragment:
        return None, None, "must not contain a query string or fragment"
    if parsed.path not in ("", "/"):
        return None, None, "must be a base origin URL without a path (e.g. remove /mcp)"
    host = parsed.hostname.lower()
    default_port = 443 if scheme == "https" else 80
    port = explicit_port or default_port
    host_fmt = f"[{host}]" if ":" in host else host
    origin = f"{scheme}://{host_fmt}" if explicit_port is None else f"{scheme}://{host_fmt}:{explicit_port}"
    return (scheme, host, port), origin, None


def _is_loopback_host(host: str) -> bool:
    return host.lower() in ("localhost", "127.0.0.1", "::1")


def _launcher_tokens(target: str | None) -> list[str]:
    if not target:
        return []
    import shlex
    try:
        tokens = shlex.split(target)
    except ValueError:
        tokens = target.split()
    if tokens and Path(tokens[0]).name == "env":
        idx = 1
        while idx < len(tokens) and ("=" in tokens[idx] or tokens[idx].startswith("-")):
            idx += 1
        tokens = tokens[idx:]
    return tokens


def _is_local_stdio_launcher(entry: _Registration) -> bool:
    """True when a stdio entry launches the local `unitares` / `uvx unitares` loopback bridge."""
    if entry.transport != "stdio" or not entry.target:
        return False
    tokens = _launcher_tokens(entry.target)
    if not tokens:
        return False
    prog = Path(tokens[0]).name
    if prog == "unitares":
        return True
    if prog == "uvx":
        rest = [t for t in tokens[1:] if not t.startswith("-")]
        return bool(rest) and rest[0] == "unitares"
    return False


def _redacted_target(entry: _Registration) -> str | None:
    """Sanitize a registration target so diagnostics never disclose credentials, queries, or env values."""
    if not entry.target:
        return None
    if entry.transport == "http" or entry.target.lower().startswith(("http://", "https://")):
        try:
            parsed = urllib.parse.urlsplit(entry.target.strip())
            explicit_port = parsed.port
        except ValueError:
            return None
        scheme = parsed.scheme.lower()
        if scheme not in ("http", "https") or not parsed.hostname:
            return None
        host = parsed.hostname.lower()
        host_fmt = f"[{host}]" if ":" in host else host
        port_part = f":{explicit_port}" if explicit_port is not None else ""
        return f"{scheme}://{host_fmt}{port_part}{parsed.path}"
    if _is_local_stdio_launcher(entry):
        tokens = _launcher_tokens(entry.target)
        return "uvx unitares" if tokens and Path(tokens[0]).name == "uvx" else "unitares"
    tokens = _launcher_tokens(entry.target)
    return Path(tokens[0]).name if tokens else None


def _extract_stdio_launcher_env(entry: _Registration) -> dict[str, str] | None:
    """Return effective env vars for a local stdio `unitares`/`uvx unitares` launcher."""
    if not _is_local_stdio_launcher(entry):
        return None
    env = dict(entry.env)
    import shlex
    try:
        tokens = shlex.split(entry.target or "")
    except ValueError:
        tokens = (entry.target or "").split()
    if tokens and Path(tokens[0]).name == "env":
        idx = 1
        while idx < len(tokens) and (tokens[idx].startswith("-") or "=" in tokens[idx]):
            if "=" in tokens[idx] and not tokens[idx].startswith("-"):
                k, _, v = tokens[idx].partition("=")
                env[k] = v
            idx += 1
    return env


def _claude_config_entry(
    name: str,
    cfg: dict[str, Any],
    port: int,
    *,
    require_match: bool = True,
) -> _Registration | None:
    raw_target = _target(cfg)
    known, connection = _connection(raw_target, port)
    if require_match and not (known or name.lower() == "unitares" or _is_plugin_name(name)):
        return None
    raw_type = str(cfg.get("type") or "").lower()
    if raw_type in ("http", "sse", "streamable_http") or (
        isinstance(raw_target, str) and raw_target.lower().startswith(("http://", "https://"))
    ):
        transport_kind: str | None = "http"
    elif raw_type == "stdio" or (isinstance(raw_target, list) and any(raw_target)):
        transport_kind = "stdio"
    else:
        transport_kind = None
    auth_configured = _has_bearer_header(cfg.get("headers")) if transport_kind == "http" else None
    raw_env = cfg.get("env") if isinstance(cfg.get("env"), dict) else {}
    env_items = tuple(
        (str(k), str(v))
        for k, v in raw_env.items()
        if isinstance(k, str) and isinstance(v, (str, int, float))
    )
    enabled = cfg.get("disabled") is not True
    launcher = known and not (isinstance(raw_target, str) and raw_target.lower().startswith(("http://", "https://")))
    return _Registration(
        name=name,
        state="configured" if enabled else "off",
        connection=connection,
        launcher=launcher,
        connected=False,
        transport=transport_kind,
        target=_format_target(raw_target),
        auth_configured=auth_configured,
        env=env_items,
    )


def _claude_config_registrations(user_home: Path, port: int) -> list[_Registration] | None:
    """Strictly read-only Claude Code MCP inspection from config files on disk.

    Never invokes `claude mcp list`, which executes live health checks that
    spawn configured stdio MCP servers (including `uvx unitares`).
    """
    entries: list[_Registration] = []
    claude_json_path, claude_dir = _claude_config_paths(user_home)
    if claude_json_path.is_file():
        claude_json = _read_json_readonly(claude_json_path)
        if not isinstance(claude_json, dict):
            return None
        mcp_servers = claude_json.get("mcpServers")
        if mcp_servers is not None and not isinstance(mcp_servers, dict):
            return None
        for name, cfg in (mcp_servers or {}).items():
            if not isinstance(cfg, dict):
                if str(name).lower() == "unitares" or _is_plugin_name(str(name)):
                    return None
                continue
            try:
                reg = _claude_config_entry(str(name), cfg, port)
            except ValueError:
                return None
            if reg is not None:
                entries.append(reg)

    settings_path = claude_dir / "settings.json"
    if settings_path.is_file():
        settings = _read_json_readonly(settings_path)
        if not isinstance(settings, dict):
            return None
        enabled_plugins = settings.get("enabledPlugins")
        enabled_keys = [
            str(k) for k, v in enabled_plugins.items()
            if _exact_governance_plugin_id(k) and v is True
        ] if isinstance(enabled_plugins, dict) else []
        if enabled_keys:
            installed_path = claude_dir / "plugins" / "installed_plugins.json"
            installed_data = _read_json_readonly(installed_path) if installed_path.is_file() else None
            plugins_map = installed_data.get("plugins") if isinstance(installed_data, dict) else None
            plugin_added = False
            if isinstance(plugins_map, dict):
                for plugin_key in enabled_keys:
                    record = plugins_map.get(plugin_key)
                    candidates = record if isinstance(record, list) else ([record] if isinstance(record, dict) else [])
                    for item in candidates:
                        install_path = item.get("installPath") if isinstance(item, dict) else None
                        if not isinstance(install_path, str) or not install_path.strip():
                            continue
                        mcp_file = Path(install_path) / ".mcp.json"
                        mcp_data = _read_json_readonly(mcp_file) if mcp_file.is_file() else None
                        if not isinstance(mcp_data, dict):
                            continue
                        raw_servers = mcp_data.get("mcpServers") if isinstance(mcp_data.get("mcpServers"), dict) else mcp_data
                        for srv_name, cfg in raw_servers.items():
                            if not isinstance(cfg, dict):
                                continue
                            full_name = f"plugin:unitares-governance:{srv_name}"
                            try:
                                reg = _claude_config_entry(full_name, cfg, port, require_match=False)
                            except ValueError:
                                continue
                            if reg is not None:
                                entries.append(reg)
                                plugin_added = True
            if not plugin_added:
                entries.append(_Registration(
                    name="plugin:unitares-governance:unitares",
                    state="configured",
                    connection="local HTTP, needs a running server",
                    launcher=False,
                    connected=False,
                    transport="http",
                    target=None,
                    auth_configured=None,
                ))
    return entries


def _inspect_lease_plane() -> dict[str, Any]:
    raw = os.environ.get("LEASE_PLANE_BASE_URL", "").strip()
    if not raw:
        return {"configured": False, "url": None, "status": "not_configured"}
    parsed, origin, err = _parse_strict_origin(raw)
    if parsed is None or origin is None:
        return {"configured": True, "url": None, "status": "invalid", "error": err}
    _, host, _ = parsed
    opener = urllib.request.build_opener(_NoRedirect())
    # 1. BEAM lease plane serves unauthenticated GET /health.
    try:
        with opener.open(f"{origin}/health", timeout=1.0) as reply:
            if 200 <= getattr(reply, "status", 200) < 300:
                return {"configured": True, "url": origin, "status": "ok"}
    except (OSError, ValueError, http.client.HTTPException):
        pass
    # 2. Built-in Python lease plane (`src/lease_plane/file_claims.py`) serves
    # bearer-gated GET /v1/health. Only send the published loopback default token
    # to loopback hosts; honor LEASE_PLANE_BEARER_TOKEN when configured.
    token = os.environ.get("LEASE_PLANE_BEARER_TOKEN", "").strip()
    if not token and _is_loopback_host(host):
        token = "unitares-local-lease-plane"
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    req = urllib.request.Request(f"{origin}/v1/health", headers=headers)
    try:
        try:
            reply = opener.open(req, timeout=1.0)
        except urllib.error.HTTPError as exc:
            if 300 <= exc.code < 400:
                exc.close()
                return {"configured": True, "url": origin, "status": "unreachable"}
            reply = exc
        with reply:
            status_code = getattr(reply, "status", 200)
            body = reply.read(65536)
        if 200 <= status_code < 300:
            return {"configured": True, "url": origin, "status": "ok"}
        if status_code == 401:
            try:
                data = json.loads(body)
            except ValueError:
                data = None
            if isinstance(data, dict) and "protocol_version" in data:
                return {"configured": True, "url": origin, "status": "auth_required"}
    except (OSError, ValueError, http.client.HTTPException):
        pass
    return {"configured": True, "url": origin, "status": "unreachable"}


def _agy_event_has_command(entries: Any) -> bool:
    if not isinstance(entries, list):
        return False
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        cmd = entry.get("command")
        if isinstance(cmd, str) and cmd.strip():
            return True
        nested = entry.get("hooks")
        if isinstance(nested, list) and any(
            isinstance(h, dict) and isinstance(h.get("command"), str) and h["command"].strip()
            for h in nested
        ):
            return True
    return False


def _claude_entry_trusted(entry_name: str, allow_rules: list[Any]) -> bool:
    low = entry_name.lower()
    if low.startswith("plugin:unitares-governance:"):
        server_part = low.split(":", 2)[2]
        prefix = f"mcp__plugin_unitares-governance_{server_part}__"
    else:
        prefix = f"mcp__{low}__"
    return any(isinstance(rule, str) and rule.lower().startswith(prefix) for rule in allow_rules)


def _exact_governance_plugin_id(name: Any) -> bool:
    return str(name).strip().lower().partition("@")[0] == "unitares-governance"


def _entry_auth_configured(tool: _Tool, entry: _Registration) -> bool | None:
    """Whether an entry carries MCP bearer auth (HTTP headers or stdio bridge token env)."""
    if entry.transport == "http":
        return entry.auth_configured
    stdio_env = _extract_stdio_launcher_env(entry)
    if stdio_env is not None:
        if any(stdio_env.get(tok, "").strip() for tok in _TOKENS):
            return True
        if tool.program in ("claude", "codex", "opencode"):
            return False
        return None
    return entry.auth_configured


def _inspect_client_report(
    tool: _Tool,
    path: str,
    registrations: list[_Registration] | None,
    *,
    user_home: Path,
    server_home_path: Path,
    server_mode: str,
    hook_python_ok: bool,
    mcp_bearer_required: bool | None,
    unauthenticated_probe_ok: bool,
    active_port: int | None,
    server_url_origin: str | None,
) -> tuple[dict[str, Any], list[str]]:
    """Build one client's 5-layer doctor report (registration, reachability, auth, trust, enforcement)."""
    entries: tuple[_Registration, ...] = tuple(registrations) if registrations is not None else ()
    enabled_ours = [e for e in entries if e.state != "off"]
    plugin_registered = any(_is_plugin_entry(e) for e in entries)
    issues: list[str] = []
    actions: list[str] = []

    focus_name = "unitares"
    if registrations is None:
        registration = "unknown"
    elif len(enabled_ours) > 1 and any(e.state != "failing" for e in enabled_ours):
        registration = "duplicate"
        manual = [e for e in enabled_ours if not _is_plugin_entry(e)]
        focus_name = manual[0].name if manual else enabled_ours[0].name
    elif enabled_ours:
        registration = "configured"
        focus_name = enabled_ours[0].name
    elif entries:
        registration = "disabled"
        focus_name = entries[0].name
    else:
        registration = "missing"

    if registrations is None or not enabled_ours:
        reachability = "unknown"
    elif any(e.state == "failing" for e in enabled_ours):
        reachability = "failing"
    elif any(e.connected for e in enabled_ours):
        reachability = "ok"
    else:
        reachability = "unknown"

    auth_states = [_entry_auth_configured(tool, e) for e in enabled_ours]
    if any(e.state == "auth" for e in enabled_ours):
        auth = "missing"
    elif mcp_bearer_required is True:
        if any(s is False for s in auth_states):
            auth = "missing"
        elif enabled_ours and all(s is True for s in auth_states):
            auth = "configured"
        else:
            auth = "unknown"
    elif any(s is True for s in auth_states):
        auth = "configured"
    elif mcp_bearer_required is False and unauthenticated_probe_ok and enabled_ours:
        auth = "not_required"
    else:
        auth = "unknown"

    trust = "unknown"
    enforcement = "unknown"
    hooks_installed = False

    if tool.program == "claude":
        _, claude_dir = _claude_config_paths(user_home)
        settings = _read_json_readonly(claude_dir / "settings.json")
        if isinstance(settings, dict):
            perms = settings.get("permissions")
            allow_rules = perms.get("allow") if isinstance(perms, dict) and isinstance(perms.get("allow"), list) else []
            if enabled_ours:
                trust = "trusted" if any(_claude_entry_trusted(e.name, allow_rules) for e in enabled_ours) else "untrusted"
            enabled_plugins = settings.get("enabledPlugins")
            hooks_installed = isinstance(enabled_plugins, dict) and any(
                _exact_governance_plugin_id(k) and v is True for k, v in enabled_plugins.items()
            )
            # Pre-edit hooks default to fail-open (UNITARES_FILE_LEASES_REQUIRED=0),
            # so installed hooks alone do not prove fail-closed enforcement.
            enforcement = ("unknown" if hook_python_ok else "none") if hooks_installed else "none"
        elif plugin_registered and enabled_ours:
            hooks_installed = True
            enforcement = "unknown" if hook_python_ok else "none"
        elif registration == "missing":
            enforcement = "none"
    elif tool.program == "codex":
        cfg_path = _codex_config_dir(user_home) / "config.toml"
        try:
            codex_cfg = tomllib.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.is_file() else None
        except (OSError, ValueError):
            codex_cfg = None
        plugins = codex_cfg.get("plugins") if isinstance(codex_cfg, dict) else None
        hooks_installed = isinstance(plugins, dict) and any(
            _exact_governance_plugin_id(k) and (v is True or (isinstance(v, dict) and v.get("enabled") is not False))
            for k, v in plugins.items()
        )
        if hooks_installed:
            enforcement = "unknown" if hook_python_ok else "none"
        elif registration in ("configured", "duplicate", "missing"):
            enforcement = "none"
    elif tool.program == "agy":
        hooks_cfg = _read_json_readonly(user_home / ".gemini" / "config" / "hooks.json")
        ug = hooks_cfg.get("unitares-governance") if isinstance(hooks_cfg, dict) else None
        hooks_installed = isinstance(ug, dict) and all(
            _agy_event_has_command(ug.get(ev)) for ev in ("SessionStart", "PreToolUse", "Stop")
        )
        if hooks_installed:
            # Installed hooks alone do not prove fail-closed enforcement (default fail-open).
            enforcement = "unknown" if hook_python_ok else "none"
        elif registration in ("configured", "duplicate", "missing"):
            enforcement = "none"
    elif tool.program == "opencode":
        # OpenCode relies on AGENTS.md, permissions, and skills (no pre-write
        # lease interception proof), so advertise it honestly as advisory.
        enforcement = "advisory" if enabled_ours else "none"

    safe_focus = focus_name if _SAFE_ENTRY_NAME.fullmatch(focus_name) else ""
    if registration == "duplicate":
        names = ", ".join(e.name for e in enabled_ours)
        issues.append(f"{tool.name}: duplicate UNITARES entries ({names})")
        plugin_entries = [e for e in enabled_ours if _is_plugin_entry(e)]
        plugin_verified = any(e.connected and e.state == "configured" for e in plugin_entries)
        if plugin_entries and not plugin_verified:
            issues.append(f"{tool.name}: keep the working manual entry until the plugin entry is verified reachable")
        if tool.program in ("claude", "codex") and safe_focus:
            actions.append(f"{tool.program} mcp get {safe_focus}")
        actions.append("uvx unitares connect")
    elif registration == "disabled":
        issues.append(f"{tool.name}: UNITARES entry {focus_name!r} is disabled")
        hint = _TURN_ON.get(tool.program)
        if hint and safe_focus:
            key = json.dumps(safe_focus) if tool.program == "codex" and not re.fullmatch(r"[\w-]+", safe_focus) else safe_focus
            actions.append(hint.format(name=key))
    elif registration == "unknown":
        issues.append(f"{tool.name}: could not inspect MCP registrations")

    if reachability == "failing":
        failing_name = next((e.name for e in enabled_ours if e.state == "failing"), focus_name)
        issues.append(f"{tool.name}: UNITARES entry {failing_name!r} failed its last connection check")
        if _SAFE_ENTRY_NAME.fullmatch(failing_name):
            actions.append(f"{tool.program} mcp get {failing_name}")
    if auth == "missing":
        issues.append(f"{tool.name}: server requires authentication that the client entry does not carry")
    elif mcp_bearer_required is True and enabled_ours and auth == "unknown":
        issues.append(f"{tool.name}: server requires MCP bearer auth, which could not be verified from client config")
    if hooks_installed and not hook_python_ok:
        issues.append(f"{tool.name}: plugin hooks require {_HOOK_PYTHON} on the reset PATH")

    expected_ep = _extract_url_endpoint(server_url_origin) if server_url_origin else (
        ("http", "127.0.0.1", active_port) if active_port is not None else None
    )
    if expected_ep is not None:
        exp_scheme, exp_host, exp_port = expected_ep
        exp_loopback = _is_loopback_host(exp_host)
        for entry in enabled_ours:
            safe_target = _redacted_target(entry)
            ep = _extract_url_endpoint(entry.target)
            if ep is None:
                stdio_env = _extract_stdio_launcher_env(entry)
                if stdio_env is not None:
                    if not exp_loopback:
                        issues.append(
                            f"{tool.name}: entry {entry.name!r} runs the local stdio launcher ({safe_target or 'stdio'}), "
                            f"which connects only to loopback, not remote UNITARES_SERVER_URL ({exp_host})"
                        )
                    else:
                        env_exposed = tool.program in ("claude", "codex", "opencode")
                        env_xdg = os.environ.get("XDG_DATA_HOME", "").strip()
                        default_home = (
                            Path(env_xdg).expanduser().resolve() / "unitares" / "server"
                            if env_xdg
                            else (user_home / ".local" / "share").resolve() / "unitares" / "server"
                        )
                        home_raw = stdio_env.get("UNITARES_LOCAL_HOME", "").strip()
                        xdg_raw = stdio_env.get("XDG_DATA_HOME", "").strip()
                        if home_raw:
                            effective_home: Path | None = Path(home_raw).expanduser().resolve()
                        elif xdg_raw:
                            effective_home = Path(xdg_raw).expanduser().resolve() / "unitares" / "server"
                        elif env_exposed:
                            effective_home = default_home
                        else:
                            effective_home = None
                        same_local_home = (
                            server_mode == "local"
                            and effective_home is not None
                            and effective_home == server_home_path.resolve()
                        )
                        if server_mode == "local" and effective_home is not None and not same_local_home:
                            issues.append(
                                f"{tool.name}: entry {entry.name!r} uses server home {effective_home}, "
                                f"which differs from diagnosed server home {server_home_path}"
                            )
                        port_raw = stdio_env.get("UNITARES_LOCAL_PORT", "").strip()
                        if port_raw:
                            if not port_raw.isdigit() or not 0 < int(port_raw) < 65536:
                                issues.append(
                                    f"{tool.name}: entry {entry.name!r} has invalid UNITARES_LOCAL_PORT={port_raw!r}"
                                )
                            elif int(port_raw) != exp_port:
                                issues.append(
                                    f"{tool.name}: entry {entry.name!r} sets UNITARES_LOCAL_PORT={port_raw}, "
                                    f"but diagnosed UNITARES is on port {exp_port}"
                                )
                        # When `same_local_home` is True for a local install,
                        # `running_port(home)` reads `home/server.json` via
                        # `_own_port(home)` and joins that port even without
                        # `UNITARES_LOCAL_PORT`. External servers (e.g. Docker)
                        # have `same_local_home=False` and require the port var.
                        elif env_exposed and not same_local_home and exp_port != DEFAULT_PORT:
                            issues.append(
                                f"{tool.name}: entry {entry.name!r} omits UNITARES_LOCAL_PORT "
                                f"(defaults to port {DEFAULT_PORT}), but diagnosed UNITARES is on port {exp_port}"
                            )
                continue
            c_scheme, c_host, c_port = ep
            c_loopback = _is_loopback_host(c_host)
            c_path = urllib.parse.urlsplit((entry.target or "").strip()).path
            if c_path not in _VALID_MCP_PATHS:
                issues.append(
                    f"{tool.name}: entry {entry.name!r} uses unsupported MCP path {c_path or '/'!r} "
                    "(expected /mcp/ or /mcp/full/)"
                )
            if exp_loopback and c_loopback:
                if c_port != exp_port or (server_url_origin and c_scheme != exp_scheme):
                    issues.append(
                        f"{tool.name}: entry {entry.name!r} targets {c_scheme}://{c_host}:{c_port}, "
                        f"but expected UNITARES endpoint is {exp_scheme}://localhost:{exp_port}"
                    )
            elif not exp_loopback and c_loopback:
                issues.append(
                    f"{tool.name}: entry {entry.name!r} targets loopback ({safe_target or f'{c_scheme}://{c_host}:{c_port}'}), "
                    f"but UNITARES_SERVER_URL points to remote host {exp_host}"
                )
            elif exp_loopback and not c_loopback:
                issues.append(
                    f"{tool.name}: entry {entry.name!r} targets remote host {c_host}:{c_port}, "
                    f"but local UNITARES is running on port {exp_port}"
                )
            elif (c_scheme, c_host, c_port) != (exp_scheme, exp_host, exp_port):
                issues.append(
                    f"{tool.name}: entry {entry.name!r} targets {c_scheme}://{c_host}:{c_port}, "
                    f"but UNITARES_SERVER_URL points to {exp_scheme}://{exp_host}:{exp_port}"
                )

    report = {
        "host": tool.program,
        "name": tool.name,
        "cli": path,
        "registration": registration,
        "reachability": reachability,
        "auth": auth,
        "trust": trust,
        "enforcement": enforcement,
        "hooks_installed": hooks_installed,
        "plugin_present": plugin_registered or hooks_installed,
        "entries": [
            {
                "name": e.name,
                "enabled": e.state != "off",
                "failed": e.state == "failing",
                "transport": e.transport,
                "target": _redacted_target(e),
            }
            for e in entries
        ],
        "issues": issues,
    }
    return report, actions


def _health_at_url(base_url: str, timeout: float = 2.0) -> dict[str, Any] | None:
    """The /health answer of a UNITARES server at an explicit base URL, or None.

    Refuses HTTP redirects so an Authorization header is never forwarded to another origin.
    """
    url = f"{base_url.rstrip('/')}/health"
    req = urllib.request.Request(url, headers=_authorization())
    opener = urllib.request.build_opener(_NoRedirect())
    try:
        try:
            reply = opener.open(req, timeout=timeout)
        except urllib.error.HTTPError as exc:
            if 300 <= exc.code < 400:
                exc.close()
                return None
            reply = exc
        with reply:
            body = reply.read(65536)
    except (OSError, ValueError, http.client.HTTPException):
        return None
    try:
        data = json.loads(body)
    except ValueError:
        return None
    if isinstance(data, dict) and ("server_version" in data or {"version", "onboarding", "transports"} <= data.keys()):
        return data
    return None


def _probe_mcp_endpoint(base_url: str, timeout: float = 5.0) -> str | None:
    """Send a strictly read-only MCP JSON-RPC `initialize` request to `<base_url>/mcp/`.

    Never spawns a local server process, never creates files, and refuses HTTP
    redirects so bearer tokens cannot leak across origins.
    """
    endpoint = f"{base_url.rstrip('/')}/mcp/"
    payload = json.dumps({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "unitares-doctor", "version": "1"},
        },
    }).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        **_authorization(),
    }
    req = urllib.request.Request(endpoint, data=payload, headers=headers, method="POST")
    opener = urllib.request.build_opener(_NoRedirect())
    try:
        with opener.open(req, timeout=timeout) as reply:
            raw = reply.read(131072).decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        code = exc.code
        exc.close()
        if 300 <= code < 400:
            return f"unexpected HTTP {code} redirect"
        return f"HTTP {code}"
    except (OSError, ValueError, http.client.HTTPException) as exc:
        return str(exc) or type(exc).__name__

    candidates: list[str] = [raw]
    for line in raw.splitlines():
        stripped = line.strip()
        if stripped.startswith("data:"):
            candidates.append(stripped[5:].strip())
    for chunk in candidates:
        if not chunk:
            continue
        try:
            answer = json.loads(chunk)
        except ValueError:
            continue
        if isinstance(answer, dict) and isinstance(answer.get("result"), dict) and answer["result"].get("serverInfo"):
            return None
    return "unexpected MCP initialize response"


def doctor(
    home: Path,
    *,
    user_home: Path | None = None,
    run_probe: bool = True,
) -> dict[str, Any]:
    """Read-only diagnostics across server, deployment profile, prerequisites, and clients."""
    from concurrent.futures import ThreadPoolExecutor

    resolved_user_home = user_home or Path.home()
    server_url_env = _configured_server_url()
    issues: list[str] = []
    next_actions: list[str] = []
    profile_issues: list[str] = []
    is_remote_target = False
    server_url_origin: str | None = None

    if server_url_env:
        srv_ep, origin, url_err = _parse_strict_origin(server_url_env)
        if srv_ep is None or origin is None:
            port: int | None = None
            health: dict[str, Any] | None = None
            running = False
            mode = "invalid"
            server_url: str | None = None
            dashboard_url: str | None = None
            profile_issues.append(f"UNITARES_SERVER_URL {url_err or 'is not a valid HTTP(S) URL'}")
        else:
            _, srv_host, srv_port = srv_ep
            server_url_origin = origin
            is_remote_target = not _is_loopback_host(srv_host)
            health = _health_at_url(origin)
            running = health is not None
            port = srv_port
            server_url = origin
            dashboard_url = f"{origin}/dashboard"
            if is_remote_target:
                mode = "remote" if running else "stopped"
            else:
                own = _own_port(home)
                local_port = running_port(home)
                mode = "stopped" if not running else ("local" if own == srv_port else "external")
                if local_port is not None and local_port != srv_port:
                    profile_issues.append(
                        f"UNITARES_SERVER_URL ({origin}) points to port {srv_port}, "
                        f"but local server is on port {local_port}"
                    )
    else:
        port = running_port(home)
        own = _own_port(home)
        health = _health(port) if port is not None else None
        running = port is not None and health is not None
        mode = "stopped" if not running else ("local" if own == port else "external")
        server_url = f"http://127.0.0.1:{port}" if running else None
        dashboard_url = f"http://127.0.0.1:{port}/dashboard" if running else None

    parsed_settings, settings_error = _inspect_settings_readonly(home)
    auth_block = health.get("auth") if isinstance(health, dict) and isinstance(health.get("auth"), dict) else {}
    mcp_bearer_required = auth_block.get("mcp_bearer_required") if isinstance(auth_block.get("mcp_bearer_required"), bool) else None
    db_block = health.get("database") if isinstance(health, dict) and isinstance(health.get("database"), dict) else {}

    server_info = {
        "running": running,
        "mode": mode,
        "port": port,
        "url": server_url,
        "dashboard": dashboard_url,
        "status": health.get("status") if isinstance(health, dict) else "stopped",
        "version": (health.get("version") or health.get("server_version")) if isinstance(health, dict) else None,
        "build_sha": health.get("build_sha") if isinstance(health, dict) else None,
        "database": db_block.get("status", "unknown") if running else "stopped",
        "mcp_bearer_required": mcp_bearer_required,
        "home": str(home),
        "settings_path": str(settings_file(home)),
        "settings": parsed_settings,
        "settings_error": settings_error,
    }

    if mode != "invalid":
        if not running:
            if server_url_origin:
                issues.append(f"configured UNITARES_SERVER_URL ({server_url}) is unreachable")
            else:
                issues.append("UNITARES server is not running")
                next_actions.append("uvx unitares")
        elif server_info["status"] != "ok":
            issues.append(f"UNITARES server status is {server_info['status']!r}")
    if settings_error:
        issues.append(settings_error)

    lease_plane = _inspect_lease_plane()
    if lease_plane["status"] == "invalid":
        lp_err = lease_plane.get("error") or "is invalid"
        issues.append(f"LEASE_PLANE_BASE_URL {lp_err}")
    elif lease_plane["status"] == "auth_required":
        issues.append(f"LEASE_PLANE_BASE_URL ({lease_plane['url']}) requires LEASE_PLANE_BEARER_TOKEN")
    elif lease_plane["status"] == "unreachable":
        issues.append(f"LEASE_PLANE_BASE_URL ({lease_plane['url']}) is unreachable")

    if is_remote_target and server_url_origin:
        srv_ep = _extract_url_endpoint(server_url_origin)
        assert srv_ep is not None
        lp_ep = _extract_url_endpoint(lease_plane["url"])
        if not lease_plane["configured"] or (lp_ep is not None and _is_loopback_host(lp_ep[1])):
            profile_issues.append(
                f"UNITARES_SERVER_URL targets remote host {srv_ep[1]}, "
                "but LEASE_PLANE_BASE_URL is unset or loopback (hooks would silently fall back to localhost)"
            )
    issues.extend(profile_issues)

    entry = _agent_entry()
    hook_python_ok = _HOOK_PYTHON.is_file() and os.access(_HOOK_PYTHON, os.X_OK)
    prerequisites = {
        "launcher": {"available": entry is not None, "command": entry},
        "hook_python": {"available": hook_python_ok, "path": str(_HOOK_PYTHON)},
    }

    if not running or not server_url:
        probe: dict[str, Any] = {"status": "skipped", "reason": "server not running"}
    elif not run_probe:
        probe = {"status": "skipped", "reason": "disabled via --no-probe"}
    else:
        endpoint = f"{server_url.rstrip('/')}/mcp/"
        problem = _probe_mcp_endpoint(server_url)
        if problem is None:
            probe = {"status": "ok", "endpoint": endpoint}
        else:
            probe = {"status": "failed", "endpoint": endpoint, "error": problem}
            issues.append(f"MCP initialize probe `POST {endpoint}` failed: {problem}")
    unauthenticated_probe_ok = probe["status"] == "ok" and not _authorization()

    found = [(tool, path) for tool in _TOOLS if (path := shutil.which(tool.program))]
    clients: list[dict[str, Any]] = []
    if found:
        probe_port = port if port is not None else (_wanted_port() or DEFAULT_PORT)

        def _inspect_tool_readonly(item: tuple[_Tool, str]) -> list[_Registration] | None:
            tool, cli_path = item
            if tool.program == "claude":
                return _claude_config_registrations(resolved_user_home, probe_port)
            return _listing(cli_path, tool, home, probe_port)

        with ThreadPoolExecutor(len(found)) as pool:
            listings = list(pool.map(_inspect_tool_readonly, found))
        for (tool, path), registrations in zip(found, listings):
            client_report, client_actions = _inspect_client_report(
                tool,
                path,
                registrations,
                user_home=resolved_user_home,
                server_home_path=home,
                server_mode=mode,
                hook_python_ok=hook_python_ok,
                mcp_bearer_required=mcp_bearer_required,
                unauthenticated_probe_ok=unauthenticated_probe_ok,
                active_port=port if running else None,
                server_url_origin=server_url_origin,
            )
            clients.append(client_report)
            issues.extend(client_report["issues"])
            for action in client_actions:
                if action not in next_actions:
                    next_actions.append(action)

        if not any(c["registration"] in ("configured", "duplicate") for c in clients):
            issues.append("no installed coding agent is connected to UNITARES")
            if "uvx unitares connect" not in next_actions:
                next_actions.append("uvx unitares connect")

    return {
        "schema": _DOCTOR_SCHEMA,
        "ok": not issues,
        "server": server_info,
        "lease_plane": lease_plane,
        "prerequisites": prerequisites,
        "probe": probe,
        "clients": clients,
        "issues": issues,
        "next_actions": next_actions,
    }


def _format_doctor(report: dict[str, Any]) -> str:
    srv = report["server"]
    lines: list[str] = []
    if srv["running"]:
        ver = f" v{srv['version']}" if srv.get("version") else ""
        lines.append(f"Server:   running ({srv['mode']}{ver}, port {srv['port']}, status={srv['status']})")
        lines.append(f"  Dashboard: {srv['dashboard']}")
    else:
        lines.append("Server:   not running")
    lp = report["lease_plane"]
    if lp["configured"]:
        lines.append(f"Leases:   {lp['status']} ({lp['url']})")
    probe = report["probe"]
    if probe["status"] == "ok":
        lines.append(f"Probe:    ok (POST {probe['endpoint']} completed MCP initialize)")
    elif probe["status"] == "failed":
        lines.append(f"Probe:    FAILED (POST {probe['endpoint']}: {probe['error']})")
    else:
        lines.append(f"Probe:    skipped ({probe['reason']})")
    clients = report["clients"]
    if not clients:
        lines.append("Clients:  none of Claude Code, Codex, Antigravity or OpenCode found on PATH")
    else:
        lines.append("Clients:")
        width = max(len(c["name"]) for c in clients)
        for c in clients:
            lines.append(
                f"  {c['name']:<{width}}  reg={c['registration']}  reach={c['reachability']}  "
                f"auth={c['auth']}  trust={c['trust']}  enforce={c['enforcement']}"
            )
    if report["issues"]:
        lines.append("Issues:")
        for issue in report["issues"]:
            lines.append(f"  - {issue}")
    if report["next_actions"]:
        lines.append("Next:")
        for action in report["next_actions"]:
            lines.append(f"  {action}")
    return "\n".join(lines)


def _show_doctor(home: Path, *, as_json: bool = False, run_probe: bool = True) -> int:
    report = doctor(home, run_probe=run_probe)
    if as_json:
        print(json.dumps(report, indent=2))
    else:
        print(_format_doctor(report))
    return 0 if report["ok"] else 1


def cli_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="unitares", allow_abbrev=False,
        description="Run UNITARES, or connect an agent to it. With no command it does whichever is needed.",
    )
    # `serve` is what the launcher runs for itself; it is accepted but not listed.
    parser.add_argument(
        "command",
        nargs="?",
        choices=("status", "stop", "connect", "doctor", "serve"),
        metavar="{status,stop,connect,doctor}",
        help="status: show whether it is running and where your data and settings are. "
        "stop: stop the server and keep your data. "
        "connect: start the server if needed, detect installed agents, and offer to connect any missing ones. "
        "doctor: check server, profile consistency, and each installed agent (registration, reachability, auth, trust, enforcement).",
    )
    parser.add_argument("--json", action="store_true", dest="as_json", help="doctor: output diagnostics as JSON.")
    parser.add_argument("--no-probe", action="store_true", help="doctor: skip the live MCP initialize probe.")
    parser.add_argument("--version", action="version", version=f"unitares {_installed_version()}")
    parser.add_argument("--workspace", type=Path, metavar="ROOT",
                        help="stdio only: add local workspace status for one trusted absolute directory")
    parser.add_argument("--workspace-registry", type=Path, metavar="FILE",
                        help="add local study lookup from an absolute trusted JSON map under the selected workspace scope")
    parser.add_argument("--workspace-inspect", action="store_true",
                        help="let this client check briefs, sources, linked run metadata and selected registry evidence offline")
    parser.add_argument("--workspace-record", action="store_true",
                        help="also let this client record local study attempts")
    args = parser.parse_args(argv)
    workspace = None
    if args.workspace is None and (args.workspace_inspect or args.workspace_record or args.workspace_registry):
        parser.error("workspace permissions require --workspace ROOT")
    if args.workspace is not None:
        if args.command or sys.stdin.isatty():
            parser.error("use --workspace only in an MCP client's stdio command")
        if not args.workspace.is_absolute():
            parser.error("--workspace requires an absolute directory")
        from src.workspace_bridge import WorkspaceBridge

        try:
            workspace = WorkspaceBridge(args.workspace, inspect=args.workspace_inspect, record=args.workspace_record,
                                        registry=args.workspace_registry)
        except (ValueError, OSError, RuntimeError):
            parser.error("select an existing, accessible POSIX workspace directory and a valid registry if requested")
    try:
        if fcntl is None:
            raise LocalInstallError("Windows is not supported yet; run it inside WSL, or use the Docker install")
        if (args.as_json or args.no_probe) and args.command != "doctor":
            raise LocalInstallError("--json and --no-probe are only supported with `unitares doctor`")
        if args.command == "serve":
            return serve()
        if args.command == "status":
            return _show_status(server_home())
        if args.command == "stop":
            return _stop(server_home())
        if args.command == "doctor":
            return _show_doctor(server_home(), as_json=args.as_json, run_probe=not args.no_probe)
        if args.command == "connect":
            interactive = sys.stdin.isatty()
            port = ensure_running(announce=interactive)
            code = _show_status(server_home())
            if code == 0:
                ok = _welcome(
                    server_home(),
                    port,
                    offer_missing=True,
                    interactive=interactive,
                    record_welcome=False,
                )
                if not ok:
                    code = 1
            return code
        interactive = sys.stdin.isatty()
        port = ensure_running(announce=True) if interactive else ensure_running()
        if interactive:
            code = _show_status(server_home())
            if code == 0 and _welcome(server_home(), port) is False:
                code = 1
            return code
        import anyio

        anyio.run(_join, port, workspace)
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
