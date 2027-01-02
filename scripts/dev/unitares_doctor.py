#!/usr/bin/env python3
"""Diagnose a UNITARES install.

Usage:
    python3 scripts/dev/unitares_doctor.py
    python3 scripts/dev/unitares_doctor.py --mode local
    python3 scripts/dev/unitares_doctor.py --mode operator
    python3 scripts/dev/unitares_doctor.py --json

Modes:
    local      Checks needed for local adoption (postgres + schema + optional
               Redis status + anchor dir). Sufficient for a fresh-machine
               bring-up where the agent client spawns governance directly.
    operator   Adds HTTP/launchd checks: governance port listening, PID file,
               LaunchAgent loaded, resident-agent plists, cloudflared sidecar.
               The launchd checks SKIP on a host with no UNITARES LaunchAgent
               (Docker Compose, Linux, stdio). Resident LaunchAgents are
               checked only when declared, e.g.
               UNITARES_DOCTOR_RESIDENT_LAUNCHD="name,other|other-beam".
    all        local + operator. Default.

Stdlib-only. Safe to run before `pip install -e .` finishes — used to verify
that the install can finish.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import re
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from enum import Enum
from pathlib import Path
from typing import Callable

DEFAULT_DB_URL = "postgresql://postgres:postgres@localhost:5432/governance"
DEFAULT_REDIS_URL = "redis://localhost:6379/0"
# Mirrors REQUIRED_EXTENSIONS in src/db/postgres_backend.py (this script stays
# stdlib-only); tests/test_required_stack_docs.py keeps the two equal.
REQUIRED_PG_EXTENSIONS = ("pgcrypto", "pg_trgm")
# Which resident LaunchAgents this host is expected to run is deployment
# configuration, not something the doctor can know: a fresh install has none.
# Declare them as comma-separated slots; a slot may name alternatives with
# "|" (e.g. a Python agent and its BEAM port), and each name expands to the
# launchd label com.unitares.<name>. Unset means no resident is expected, and
# resident_agents SKIPs rather than warning about agents nobody installed.
RESIDENT_LAUNCHD_ENV = "UNITARES_DOCTOR_RESIDENT_LAUNCHD"
LAUNCHD_LABEL_PREFIX = "com.unitares."
ANCHOR_DIR = Path.home() / ".unitares"
# Optional helper-script secrets source; the server reads its process environment.
SECRETS_ENV_VAR = "UNITARES_SECRETS_ENV"


def resolve_secrets_file(environ: dict | None = None) -> Path | None:
    """Return only an explicitly selected source; never discover a home file."""
    env = os.environ if environ is None else environ
    override = (env.get(SECRETS_ENV_VAR) or "").strip()
    return Path(override) if override else None


def resident_launchd_slots(
    environ: dict | None = None,
) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """Parse RESIDENT_LAUNCHD_ENV into (slot, (label, ...)) pairs."""
    env = os.environ if environ is None else environ
    slots: list[tuple[str, tuple[str, ...]]] = []
    for part in (env.get(RESIDENT_LAUNCHD_ENV) or "").split(","):
        names = [n.strip() for n in part.split("|") if n.strip()]
        if names:
            slots.append((names[0], tuple(LAUNCHD_LABEL_PREFIX + n for n in names)))
    return tuple(slots)
# Path to the port registry, as a module attribute so the degraded path can be
# exercised. A fallback nothing can reach is a fallback nobody has tested.
PORTS_CATALOG_PATH = Path(__file__).resolve().parent / "ports_catalog.py"


def _governance_port(default: int = 8767, path: Path | None = None) -> int:
    """The governance port, from the repo's declared registry.

    `scripts/dev/ports_catalog.py` exists precisely because each service's port
    lives somewhere different and the documentation drifted to listing two of
    five live ports. This file held a fourth copy of the literal across four
    sites, which is the same drift one layer down, so it reads the registry
    instead of re-declaring the number.

    Falls back to the literal rather than failing: the doctor is stdlib-only and
    must run on a half-installed tree, so a missing or renamed registry has to
    degrade to a working check rather than to no check.

    Deliberately NOT read from `UNITARES_MCP_PORT`. That variable exists only in
    `scripts/ops/deploy-mcp.sh`, where it builds that script's own health-probe
    URL; the server takes `--port`, the LaunchAgent passes 8767 literally, and
    `src/mcp_server.py` defaults to 8767. Honouring it here would invent a
    deployment-wide contract that does not exist and would point this check at a
    port nothing binds.
    """
    try:
        # Loaded by explicit path, not `import ports_catalog`. A bare import
        # only resolves when this file runs AS a script, because that is what
        # puts its own directory on sys.path — so the registry would be read in
        # production and silently skipped under any other loader, including the
        # tests. A check that reads the source of truth only sometimes is worse
        # than one that never does, because nothing reports the difference.
        import importlib.util as _ilu
        registry = path or PORTS_CATALOG_PATH
        if not registry.exists():
            return default
        _spec = _ilu.spec_from_file_location("_ports_catalog", registry)
        if _spec is None or _spec.loader is None:
            return default
        _mod = _ilu.module_from_spec(_spec)
        _spec.loader.exec_module(_mod)
        PORTS = _mod.PORTS
    except Exception:
        return default
    for entry in PORTS:
        if entry.get("service", "").startswith("UNITARES governance"):
            port = entry.get("port")
            if isinstance(port, int):
                return port
    return default


MCP_PORT = _governance_port()
HTTP_HEALTH_URL = f"http://127.0.0.1:{MCP_PORT}/health/live"
HTTP_RESIDENTS_URL = f"http://127.0.0.1:{MCP_PORT}/v1/residents"
HTTP_DEEP_HEALTH_URL = f"http://127.0.0.1:{MCP_PORT}/health/deep"
# The streamable-HTTP MCP route. Unlike the custom routes above it is the one
# path the SDK's DNS-rebinding protection validates the Host on, which is why
# check_mcp_route_gate probes it specifically.
MCP_ROUTE_PATH = "/mcp/"
PID_FILE_REL = "data/.mcp_server.pid"
GOVERNANCE_LAUNCHD_LABEL = "com.unitares.governance-mcp"
KNOWN_SCHEMA_MIGRATION_EXCEPTIONS = {
    # 2026-04-26: applied out-of-band before the source-file repair landed.
    # Keep this as accepted history, but still fail any new unexpected rows.
    #
    # This dict SUPPRESSES an "unexpected" finding for a row a database already
    # carries. It does NOT declare the version required. No 018_*.sql exists
    # (the source set jumps 017 -> 020), so folding these into `expected` — as
    # check_schema_migrations did until 2026-09-09 — made "missing 18" the
    # verdict on any database holding exactly the source migrations, i.e. on
    # every correctly provisioned fresh install. apply_migrations.py, which
    # imports this dict precisely so detection cannot fork from the CI gate, has
    # always read it the other way: its compute_plan gates "unexpected" on
    # `{**exceptions, **expected}` and computes "pending" from `expected` alone.
    #
    # The cost, stated rather than hidden: version 18 is now neither expected nor
    # flagged, so if the phantom row ever DISAPPEARS from the operator's
    # production database, nothing here reports it. That is the deliberate trade
    # — a check that cannot pass on a clean install is worse than one blind to
    # the removal of a row no source file claims.
    18: "progress flat telemetry tables",
}


class Status(str, Enum):
    PASS = "pass"
    FAIL = "fail"
    WARN = "warn"
    SKIP = "skip"
    # A note for the operator, never a finding: nothing is wrong yet.
    INFO = "info"


@dataclass
class CheckResult:
    name: str
    mode: str
    status: Status
    message: str
    detail: str = ""


@dataclass
class Check:
    name: str
    mode: str  # "local" or "operator"
    fn: Callable[[], CheckResult]


# ---------------------------------------------------------------------------
# Local-mode checks
# ---------------------------------------------------------------------------


def check_python_version() -> CheckResult:
    name, mode = "python_version", "local"
    v = sys.version_info
    if v >= (3, 14):
        return CheckResult(name, mode, Status.PASS, f"Python {v.major}.{v.minor}.{v.micro}")
    return CheckResult(
        name, mode, Status.FAIL,
        f"Python 3.14+ required (got {v.major}.{v.minor}.{v.micro})",
    )


def check_postgres_running(db_url: str) -> CheckResult:
    name, mode = "postgres_running", "local"
    if shutil.which("pg_isready") is None:
        return CheckResult(name, mode, Status.WARN,
                           "pg_isready not on PATH; install postgresql@17")
    rc = subprocess.run(
        ["pg_isready", "-d", db_url],
        capture_output=True, text=True, timeout=5,
    ).returncode
    if rc == 0:
        return CheckResult(name, mode, Status.PASS, f"reachable at {_redact(db_url)}")
    return CheckResult(name, mode, Status.FAIL,
                       f"pg_isready failed (rc={rc}) against {_redact(db_url)}; if this is a "
                       f"`docker compose up` install, its postgres-age container doesn't publish "
                       f"a host port by default (see docs/DEPLOYMENT_SECURITY.md) — check "
                       f"`docker compose ps` instead of this probe, or use "
                       f"docker-compose.admin.yml to make it reachable here too. Otherwise, "
                       f"`brew services start postgresql@17` on a Homebrew install")


def _parse_sentinel_hosts(raw: str) -> list[tuple[str, int]]:
    """Parse comma-separated REDIS_SENTINEL_HOSTS into (host, port) pairs."""
    hosts: list[tuple[str, int]] = []
    for item in raw.split(","):
        entry = item.strip()
        if not entry:
            continue
        if entry.startswith("["):
            bracket_end = entry.find("]")
            if bracket_end == -1:
                raise ValueError(f"invalid IPv6 sentinel host: {entry!r}")
            host = entry[1:bracket_end].strip()
            rest = entry[bracket_end + 1:].strip()
            if not host:
                raise ValueError(f"empty sentinel host: {entry!r}")
            if not rest:
                port = 26379
            elif rest.startswith(":"):
                port = int(rest[1:])
            else:
                raise ValueError(f"invalid IPv6 sentinel port: {entry!r}")
        elif ":" in entry:
            host, port_str = entry.rsplit(":", 1)
            host = host.strip()
            if not host:
                raise ValueError(f"empty sentinel host: {entry!r}")
            port = int(port_str.strip())
        else:
            host, port = entry, 26379
        if port <= 0 or port > 65535:
            raise ValueError(f"invalid sentinel port {port} for host {host!r}")
        hosts.append((host, port))
    if not hosts:
        raise ValueError("no valid sentinel hosts configured")
    return hosts


def _probe_redis_sentinel(
    name: str,
    mode: str,
    raw_sentinel_hosts: str,
    effective_url: str = "",
) -> CheckResult:
    """Probe Redis Sentinel master reachability without exposing credentials."""
    try:
        parsed_hosts = _parse_sentinel_hosts(raw_sentinel_hosts)
    except ValueError as exc:
        return CheckResult(
            name,
            mode,
            Status.WARN,
            "optional Redis Sentinel configured with invalid REDIS_SENTINEL_HOSTS; PostgreSQL remains authoritative",
            detail=str(exc),
        )

    master_name = os.environ.get("REDIS_SENTINEL_MASTER", "").strip() or "mymaster"
    parsed_url = urllib.parse.urlsplit(effective_url) if effective_url else None
    password = os.environ.get("REDIS_PASSWORD") or (
        urllib.parse.unquote(parsed_url.password)
        if parsed_url is not None and parsed_url.password
        else None
    )
    raw_db = os.environ.get("REDIS_DB", "").strip()
    if not raw_db and parsed_url is not None and parsed_url.path:
        raw_db = parsed_url.path.lstrip("/").strip()
    db_index: int | None = None
    if raw_db:
        try:
            db_index = int(raw_db)
        except ValueError:
            db_index = None

    try:
        from redis.sentinel import Sentinel
    except ImportError:
        Sentinel = None

    if Sentinel is not None:
        master_client = None
        try:
            sentinel = Sentinel(
                parsed_hosts,
                socket_timeout=3.0,
                socket_connect_timeout=3.0,
            )
            master_kwargs: dict[str, object] = {
                "socket_timeout": 3.0,
                "socket_connect_timeout": 3.0,
            }
            if password:
                master_kwargs["password"] = password
            if db_index is not None:
                master_kwargs["db"] = db_index
            master_client = sentinel.master_for(master_name, **master_kwargs)
            if master_client.ping():
                return CheckResult(
                    name,
                    mode,
                    Status.PASS,
                    f"optional Redis Sentinel cache reachable (master={master_name}, sentinels={len(parsed_hosts)})",
                )
            return CheckResult(
                name,
                mode,
                Status.WARN,
                "optional Redis Sentinel cache configured but ping returned falsy; PostgreSQL remains authoritative",
            )
        except Exception as exc:
            return CheckResult(
                name,
                mode,
                Status.WARN,
                "optional Redis Sentinel cache configured but unavailable; PostgreSQL remains authoritative",
                detail=f"{type(exc).__name__}: {exc}",
            )
        finally:
            if master_client is not None:
                try:
                    master_client.close()
                except Exception:
                    pass

    # Fallback when the python `redis` package is unavailable: probe via redis-cli.
    if shutil.which("redis-cli") is None:
        return CheckResult(
            name,
            mode,
            Status.WARN,
            "neither python redis package nor redis-cli available; optional Redis Sentinel cache cannot be probed",
            detail="PostgreSQL remains authoritative for durable session and identity state.",
        )

    last_err = ""
    master_addr: tuple[str, str] | None = None
    for host, port in parsed_hosts:
        try:
            proc = subprocess.run(
                [
                    "redis-cli", "-h", host, "-p", str(port),
                    "SENTINEL", "get-master-addr-by-name", master_name,
                ],
                capture_output=True,
                text=True,
                timeout=5,
            )
        except subprocess.TimeoutExpired:
            last_err = f"sentinel {host}:{port} timed out"
            continue
        lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
        if proc.returncode == 0 and len(lines) >= 2:
            master_addr = (lines[0], lines[1])
            break
        last_err = (proc.stderr or proc.stdout or f"rc={proc.returncode}").strip()

    if master_addr is None:
        return CheckResult(
            name,
            mode,
            Status.WARN,
            "optional Redis Sentinel cache configured but unavailable; PostgreSQL remains authoritative",
            detail=last_err or f"could not resolve sentinel master {master_name!r}",
        )

    mhost, mport = master_addr
    cmd = ["redis-cli", "-h", mhost, "-p", mport, "--no-auth-warning"]
    if db_index is not None:
        cmd.extend(["-n", str(db_index)])
    cmd.append("ping")
    env = os.environ.copy()
    if password:
        env["REDISCLI_AUTH"] = password
    try:
        ping_proc = subprocess.run(cmd, capture_output=True, text=True, timeout=5, env=env)
    except subprocess.TimeoutExpired:
        return CheckResult(
            name,
            mode,
            Status.WARN,
            "optional Redis Sentinel cache configured but master ping timed out; PostgreSQL remains authoritative",
        )
    if ping_proc.returncode == 0 and ping_proc.stdout.strip().upper() == "PONG":
        return CheckResult(
            name,
            mode,
            Status.PASS,
            f"optional Redis Sentinel cache reachable (master={master_name}, sentinels={len(parsed_hosts)})",
        )
    return CheckResult(
        name,
        mode,
        Status.WARN,
        "optional Redis Sentinel cache configured but unavailable; PostgreSQL remains authoritative",
        detail=(ping_proc.stderr or ping_proc.stdout).strip(),
    )


_LOCAL_LEGACY_REDIS_PATTERNS = (
    "session:*",
    "recent_onboard:*",
    "unitares:oauth:*",
    "oauth:*",
    "identity_anchor:*",
)


def _probe_unconfigured_local_redis_legacy_keys(
    host: str = "127.0.0.1",
    port: int = 6379,
    timeout: float = 0.3,
) -> list[str]:
    """Bounded probe of unconfigured local Redis (127.0.0.1:6379) for legacy UNITARES keys.

    Returns the list of matched prefix patterns (empty when Redis is not
    listening, unreachable, auth-protected, empty, or the redis package is
    absent). Strictly bounded to <= ``timeout`` seconds so doctor stays fast.
    """
    try:
        import redis
    except ImportError:
        return []

    deadline = time.monotonic() + max(0.05, timeout)
    client = None
    found: list[str] = []
    try:
        remaining = max(0.05, deadline - time.monotonic())
        client = redis.Redis(
            host=host,
            port=port,
            db=0,
            socket_connect_timeout=remaining,
            socket_timeout=remaining,
            decode_responses=True,
        )
        for pattern in _LOCAL_LEGACY_REDIS_PATTERNS:
            if time.monotonic() >= deadline:
                break
            cursor = 0
            for _ in range(10):
                if time.monotonic() >= deadline:
                    break
                cursor, keys = client.scan(cursor=cursor, match=pattern, count=100)
                if keys:
                    found.append(pattern)
                    break
                if cursor == 0:
                    break
    except Exception:
        return found
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass
    return found


def _redis_env_file_candidates(repo_root: Path | None = None) -> list[Path]:
    """Return canonical native.env and project .env paths that may configure Redis."""
    candidates: list[Path] = []
    override = os.environ.get("UNITARES_NATIVE_ENV", "").strip()
    if override:
        candidates.append(Path(override))
    candidates.extend([
        Path.home() / ".config" / "unitares" / "native.env",
        Path("/opt/homebrew/etc/unitares/native.env"),
        Path("/usr/local/etc/unitares/native.env"),
    ])
    root = repo_root if repo_root is not None else Path(__file__).resolve().parent.parent.parent
    candidates.append(root / ".env")
    # Deduplicate preserving order.
    deduped: list[Path] = []
    seen: set[Path] = set()
    for p in candidates:
        if p not in seen:
            seen.add(p)
            deduped.append(p)
    return deduped


def _parse_env_file_redis_state(path: Path) -> str | None:
    """Inspect a single env file for Redis configuration.

    Returns:
      - ``"disabled"`` if ``REDIS_ENABLED`` is explicitly off (0/false/no/off)
      - ``"configured"`` if ``REDIS_ENABLED`` is on, or ``REDIS_URL`` /
        ``REDIS_SENTINEL_HOSTS`` is non-empty
      - ``None`` if the file does not exist, cannot be read, or does not configure Redis
    """
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    env: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        if key not in ("REDIS_ENABLED", "REDIS_URL", "REDIS_SENTINEL_HOSTS"):
            continue
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        elif "#" in val:
            # Strip unquoted inline comments (matching docker compose / shell env files).
            for idx, ch in enumerate(val):
                if ch == "#" and (idx == 0 or val[idx - 1].isspace()):
                    val = val[:idx].rstrip()
                    break
        env[key] = val.strip()
    raw_enabled = env.get("REDIS_ENABLED", "").lower()
    if raw_enabled:
        return "disabled" if raw_enabled in ("0", "false", "no", "off") else "configured"
    if env.get("REDIS_URL") or env.get("REDIS_SENTINEL_HOSTS"):
        return "configured"
    return None


def _configured_redis_env_file(repo_root: Path | None = None) -> tuple[Path, str] | None:
    """Return ``(path, state)`` for the first canonical env file configuring or disabling Redis."""
    for candidate in _redis_env_file_candidates(repo_root):
        state = _parse_env_file_redis_state(candidate)
        if state is not None:
            return candidate, state
    return None


def _probe_pg_redis_reconciliation_warning(db_url: str) -> CheckResult | None:
    """When Redis is configured and PG-primary sessions are enabled, warn if
    PostgreSQL's ``core.runtime_state`` exists without ``session_primary_mode = 'postgres_reconciled'``.

    Best-effort and silent (returns ``None``) when ``db_url`` is empty,
    ``UNITARES_SESSION_MIRROR_APPLY=0``, ``psql`` is missing, or PostgreSQL is
    unreachable / lacks ``core.runtime_state``.
    """
    effective_db_url = (db_url or "").strip()
    if not effective_db_url or shutil.which("psql") is None:
        return None
    raw_apply = os.environ.get("UNITARES_SESSION_MIRROR_APPLY", "").strip().lower()
    if raw_apply in ("0", "false", "no", "off"):
        return None
    query = (
        "SELECT CASE WHEN to_regclass('core.runtime_state') IS NULL THEN 'no_table' "
        "ELSE COALESCE((SELECT value FROM core.runtime_state WHERE key = 'session_primary_mode'), 'absent') END"
    )
    try:
        proc = subprocess.run(
            ["psql", effective_db_url, "-Atqc", query],
            capture_output=True,
            text=True,
            timeout=3,
        )
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    if proc.stdout.strip() == "absent":
        return CheckResult(
            "redis_continuity",
            "local",
            Status.WARN,
            "optional Redis cache is reachable, but PostgreSQL session_primary_mode is not yet reconciled",
            detail=(
                "Stop all UNITARES writers and run scripts/migration/migrate_redis_to_postgres.py "
                "(or `./scripts/unitares update` / `unitares update --homebrew`) before serving "
                "PG-primary traffic, or set UNITARES_SESSION_MIRROR_APPLY=0 for Redis-primary rollback."
            ),
        )
    return None


def check_redis_continuity(
    redis_url: str = "",
    *,
    repo_root: Path | None = None,
    db_url: str = "",
) -> CheckResult:
    """Report optional Redis cache status when configured.

    PostgreSQL is the primary durable store for identities, session bindings,
    onboard pins, identity anchors, OAuth state, and provider cooldowns. When
    Redis is explicitly disabled (REDIS_ENABLED=0/false/no/off), report PASS
    without probing. When Redis is completely unconfigured in the current shell,
    check canonical ``native.env`` / ``.env`` files first so installs that
    already configure Redis in an unloaded env file do not get a false
    migration warning; otherwise perform a fast bounded probe of 127.0.0.1:6379
    to alert bare-metal source upgraders if a populated local Redis still holds
    legacy UNITARES keys. When Redis IS explicitly configured (via REDIS_URL,
    REDIS_SENTINEL_HOSTS, or REDIS_ENABLED), probe reachability.
    """
    name, mode = "redis_continuity", "local"
    raw_enabled = os.environ.get("REDIS_ENABLED", "").strip().lower()
    explicitly_disabled = raw_enabled in ("0", "false", "no", "off")
    explicitly_enabled = bool(raw_enabled) and not explicitly_disabled
    effective_url = (redis_url or "").strip()
    sentinel_hosts = os.environ.get("REDIS_SENTINEL_HOSTS", "").strip()

    if explicitly_disabled:
        return CheckResult(
            name,
            mode,
            Status.PASS,
            "Redis not configured (optional; PostgreSQL holds durable sessions, pins, anchors, OAuth, and cooldowns)",
        )

    if not effective_url and not sentinel_hosts and not explicitly_enabled:
        env_file_hit = _configured_redis_env_file(repo_root)
        if env_file_hit is not None:
            env_path, env_state = env_file_hit
            if env_state == "disabled":
                return CheckResult(
                    name,
                    mode,
                    Status.PASS,
                    f"Redis explicitly disabled in {env_path} (optional; PostgreSQL holds durable runtime state)",
                )
            return CheckResult(
                name,
                mode,
                Status.PASS,
                f"Redis configured in {env_path} (not set in current shell); load that env file to probe live continuity",
            )
        legacy_patterns = _probe_unconfigured_local_redis_legacy_keys()
        if legacy_patterns:
            matched = ", ".join(legacy_patterns)
            return CheckResult(
                name,
                mode,
                Status.WARN,
                f"populated local Redis detected at 127.0.0.1:6379 ({matched}) while Redis is now opt-in",
                detail=(
                    "Set REDIS_URL=redis://localhost:6379/0 to keep local Redis attached, "
                    "or stop all UNITARES writers and run "
                    "scripts/migration/migrate_redis_to_postgres.py --delete-migrated "
                    "to migrate legacy keys into PostgreSQL (or set REDIS_ENABLED=0 to silence)."
                ),
            )
        return CheckResult(
            name,
            mode,
            Status.PASS,
            "Redis not configured (optional; PostgreSQL holds durable sessions, pins, anchors, OAuth, and cooldowns)",
        )

    if sentinel_hosts:
        sentinel_res = _probe_redis_sentinel(name, mode, sentinel_hosts, effective_url)
        if sentinel_res.status == Status.PASS:
            rec_warn = _probe_pg_redis_reconciliation_warning(db_url)
            if rec_warn is not None:
                return rec_warn
        return sentinel_res

    probe_url = effective_url or DEFAULT_REDIS_URL
    if shutil.which("redis-cli") is None:
        return CheckResult(
            name,
            mode,
            Status.WARN,
            "redis-cli not on PATH; optional Redis cache is configured but cannot be probed",
            detail="PostgreSQL remains authoritative for durable session and identity state.",
        )

    parsed = urllib.parse.urlsplit(probe_url)
    host = parsed.hostname or "localhost"
    host_for_url = f"[{host}]" if ":" in host else host
    port = parsed.port or 6379
    safe_url = urllib.parse.urlunsplit(
        (parsed.scheme or "redis", f"{host_for_url}:{port}", parsed.path or "/0", "", "")
    )
    cmd = ["redis-cli", "-u", safe_url, "--no-auth-warning"]
    if parsed.username:
        cmd.extend(["--user", urllib.parse.unquote(parsed.username)])
    cmd.append("ping")
    env = os.environ.copy()
    if parsed.password:
        env["REDISCLI_AUTH"] = urllib.parse.unquote(parsed.password)

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=5,
            env=env,
        )
    except subprocess.TimeoutExpired:
        return CheckResult(
            name,
            mode,
            Status.WARN,
            "optional Redis cache configured but ping timed out; PostgreSQL remains authoritative",
        )
    if proc.returncode == 0 and proc.stdout.strip().upper() == "PONG":
        rec_warn = _probe_pg_redis_reconciliation_warning(db_url)
        if rec_warn is not None:
            return rec_warn
        return CheckResult(name, mode, Status.PASS, f"optional Redis cache reachable at {safe_url}")
    return CheckResult(
        name,
        mode,
        Status.WARN,
        "optional Redis cache configured but unavailable; PostgreSQL remains authoritative",
        detail=(proc.stderr or proc.stdout).strip(),
    )


def check_governance_database(db_url: str) -> CheckResult:
    name, mode = "governance_database", "local"
    if shutil.which("psql") is None:
        return CheckResult(name, mode, Status.SKIP, "psql not on PATH")
    proc = subprocess.run(
        ["psql", db_url, "-Atqc", "SELECT 1"],
        capture_output=True, text=True, timeout=5,
    )
    if proc.returncode == 0 and proc.stdout.strip() == "1":
        return CheckResult(name, mode, Status.PASS, "governance database accepts queries")
    return CheckResult(name, mode, Status.FAIL,
                       "cannot query governance database",
                       detail=proc.stderr.strip())


def check_pg_extensions(db_url: str) -> CheckResult:
    name, mode = "pg_extensions", "local"
    if shutil.which("psql") is None:
        return CheckResult(name, mode, Status.SKIP, "psql not on PATH")
    proc = subprocess.run(
        ["psql", db_url, "-Atqc", "SELECT extname FROM pg_extension ORDER BY extname"],
        capture_output=True, text=True, timeout=5,
    )
    if proc.returncode != 0:
        return CheckResult(name, mode, Status.FAIL,
                           "could not list extensions", detail=proc.stderr.strip())
    present = {line.strip() for line in proc.stdout.splitlines() if line.strip()}
    missing = [e for e in REQUIRED_PG_EXTENSIONS if e not in present]
    if not missing:
        return CheckResult(name, mode, Status.PASS,
                           f"all required extensions present ({len(REQUIRED_PG_EXTENSIONS)})")
    return CheckResult(name, mode, Status.FAIL,
                       f"missing extensions: {', '.join(missing)}")


def _source_schema_migrations(repo_root: Path) -> dict[int, str]:
    migrations_dir = repo_root / "db" / "postgres" / "migrations"
    source: dict[int, str] = {}
    if not migrations_dir.is_dir():
        return source

    insert_re = re.compile(
        r"INSERT\s+INTO\s+core\.schema_migrations\s*\([^)]*version[^)]*\)"
        r"\s*VALUES\s*(.*?)(?:ON\s+CONFLICT|;)",
        re.IGNORECASE | re.DOTALL,
    )
    value_re = re.compile(r"\(\s*(\d+)\s*,\s*'([^']+)'", re.DOTALL)

    for path in sorted(migrations_dir.glob("[0-9][0-9][0-9]_*.sql")):
        text = path.read_text()
        for block in insert_re.findall(text):
            for version_raw, name in value_re.findall(block):
                version = int(version_raw)
                previous = source.get(version)
                if previous is not None and previous != name:
                    raise ValueError(
                        f"source files claim version {version} as both "
                        f"{previous!r} and {name!r}"
                    )
                source[version] = name
    return source


def _parse_schema_migration_rows(stdout: str) -> dict[int, str]:
    rows: dict[int, str] = {}
    for line in stdout.splitlines():
        if not line.strip():
            continue
        version_raw, sep, name = line.partition("|")
        if not sep:
            raise ValueError(f"unexpected schema_migrations row: {line!r}")
        rows[int(version_raw)] = name
    return rows


def _file_checksum(path: Path) -> str:
    """sha256 (hex) of a migration file's bytes.

    Hashes bytes, not decoded text, so an encoding or line-ending change is a
    different migration — which is the honest reading: psql would feed different
    bytes to the server.
    """
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _query_applied_checksums(db_url: str) -> dict[int, str | None]:
    """Return {version: checksum-or-None} from core.schema_migrations.

    Returns ``{}`` ONLY when the checksum column does not exist yet, which is
    the pre-migration-062 state and not an error — callers treat an empty result
    as "content anchoring not yet available on this database".

    Any other psql failure RAISES. Swallowing it would return ``{}`` too, and
    every caller reads that as "nothing to verify" — so a dropped connection or
    a timeout would silently disarm the drift guard and report clean. That is
    the same shape as the bug this whole mechanism exists to prevent: a check
    that stops checking without saying so. A guard must fail loudly or not at
    all.
    """
    proc = subprocess.run(
        ["psql", db_url, "-X", "-Atqc",
         "SELECT version || '|' || COALESCE(checksum, '') "
         "FROM core.schema_migrations ORDER BY version"],
        capture_output=True, text=True, timeout=10,
    )
    if proc.returncode != 0:
        stderr = proc.stderr.strip()
        # 42703 undefined_column — the only benign failure. Matched on both the
        # SQLSTATE and the message text because psql only emits the code when
        # VERBOSITY is raised, and the default is terse.
        if "42703" in stderr or (
            "checksum" in stderr and "does not exist" in stderr
        ):
            return {}
        raise RuntimeError(
            f"core.schema_migrations checksums not queryable at "
            f"{_redact(db_url)}: {stderr}"
        )
    out: dict[int, str | None] = {}
    for line in proc.stdout.splitlines():
        if not line.strip():
            continue
        version_raw, sep, checksum = line.partition("|")
        if not sep:
            raise ValueError(f"unexpected schema_migrations row: {line!r}")
        out[int(version_raw)] = checksum or None
    return out


def _checksum_drift(
    recorded: dict[int, str | None],
    migrations_dir: Path,
) -> tuple[list[str], list[int]]:
    """Classify recorded checksums against the files on disk.

    Returns ``(mismatches, unverifiable)``.

    * ``mismatches`` — a recorded checksum that disagrees with the current file.
      The file changed after it was applied, so the deployed schema and the
      source no longer describe the same thing. This is the 034 failure mode,
      and it is a hard error.
    * ``unverifiable`` — versions with no recorded checksum. Applied before
      migration 062, so what actually ran is unknowable. Reported, never
      "repaired" by writing today's hash in (see 062's header).
    """
    mismatches: list[str] = []
    unverifiable: list[int] = []
    for version in sorted(recorded):
        checksum = recorded[version]
        if checksum is None:
            unverifiable.append(version)
            continue
        matches = sorted(migrations_dir.glob(f"{version:03d}_*.sql"))
        if not matches:
            # A DB version with no source file is already reported by
            # _schema_migration_drift as "unexpected"; not re-reported here.
            continue
        actual = _file_checksum(matches[0])
        if actual != checksum:
            mismatches.append(
                f"version {version} ({matches[0].name}): "
                f"recorded {checksum[:12]}… but file is {actual[:12]}… "
                f"— the file changed after it was applied"
            )
    return mismatches, unverifiable


def _schema_migration_drift(
    actual: dict[int, str],
    expected: dict[int, str],
    accepted: dict[int, str],
) -> list[str]:
    """Compare a database's registry against the source manifest.

    ``expected`` is what the source files REQUIRE; it alone decides "missing"
    and "mismatch". ``accepted`` is what a database is ALLOWED to carry, and it
    alone decides "unexpected". Callers widen it with
    KNOWN_SCHEMA_MIGRATION_EXCEPTIONS. Keeping the two separate is what
    apply_migrations.compute_plan already does with the same inputs. Both are
    required: a default would have to pick one meaning for a dict whose whole
    defect was being read with two.
    """
    issues: list[str] = []
    for version in sorted(expected):
        if version not in actual:
            issues.append(f"missing {version}:{expected[version]}")
        elif actual[version] != expected[version]:
            issues.append(
                f"mismatch {version}: db={actual[version]!r} source={expected[version]!r}"
            )
    for version in sorted(set(actual) - set(accepted)):
        issues.append(f"unexpected {version}:{actual[version]}")
    return issues


def check_schema_migrations(db_url: str, repo_root: Path | None = None) -> CheckResult:
    name, mode = "schema_migrations", "local"
    if shutil.which("psql") is None:
        return CheckResult(name, mode, Status.SKIP, "psql not on PATH")
    proc = subprocess.run(
        ["psql", db_url, "-Atqc",
         "SELECT version || '|' || name FROM core.schema_migrations ORDER BY version"],
        capture_output=True, text=True, timeout=5,
    )
    if proc.returncode != 0:
        return CheckResult(name, mode, Status.FAIL,
                           "core.schema_migrations not queryable",
                           detail=proc.stderr.strip())
    if not proc.stdout.strip():
        return CheckResult(name, mode, Status.FAIL,
                           "core.schema_migrations is empty (run migrations)")
    try:
        actual = _parse_schema_migration_rows(proc.stdout)
        if repo_root is not None:
            expected = _source_schema_migrations(repo_root)
            # Exceptions widen what a database MAY carry; they never add to what
            # it MUST carry. See KNOWN_SCHEMA_MIGRATION_EXCEPTIONS for why, and
            # for the cost. Mirrors apply_migrations.compute_plan.
            accepted = {**KNOWN_SCHEMA_MIGRATION_EXCEPTIONS, **expected}
            drift = _schema_migration_drift(actual, expected, accepted)
            if drift:
                return CheckResult(
                    name, mode, Status.FAIL,
                    f"schema registry drift detected ({len(drift)} issue(s))",
                    detail="\n".join(drift),
                )
    except Exception as exc:
        return CheckResult(name, mode, Status.FAIL,
                           "could not validate schema_migrations against source",
                           detail=str(exc))

    version = max(actual)
    return CheckResult(name, mode, Status.PASS,
                       f"schema at version {version}; registry matches source manifest")


_SQL_INSERT_COLUMNS_RE = re.compile(
    r"INSERT\s+INTO\s+(\w+)\.(\w+)\s*\(([^)]+)\)",
    re.IGNORECASE | re.DOTALL,
)
_SQL_IDENT_RE = re.compile(r"^([a-z_][a-z0-9_]*)", re.IGNORECASE)


def _scan_insert_column_refs(src_dirs: list[Path]) -> dict[tuple[str, str], set[str]]:
    """Scan Python source for ``INSERT INTO schema.table (...)`` SQL fragments.

    Returns ``{(schema, table): {col1, col2, ...}}`` for each table whose
    INSERT column list could be parsed. Only handles bare-identifier column
    lists (no function calls in the column position) — that covers every
    INSERT in the current codebase, where function calls live in VALUES.
    """
    refs: dict[tuple[str, str], set[str]] = {}
    for src_dir in src_dirs:
        if not src_dir.is_dir():
            continue
        for path in src_dir.rglob("*.py"):
            try:
                text = path.read_text()
            except Exception:
                continue
            for match in _SQL_INSERT_COLUMNS_RE.finditer(text):
                schema, table, col_list = match.group(1), match.group(2), match.group(3)
                cleaned = re.sub(r"--[^\n]*", "", col_list)
                cols: set[str] = set()
                for tok in cleaned.split(","):
                    tok = tok.strip()
                    if not tok:
                        continue
                    m = _SQL_IDENT_RE.match(tok)
                    if m:
                        cols.add(m.group(1).lower())
                if cols:
                    refs.setdefault((schema.lower(), table.lower()), set()).update(cols)
    return refs


def _fetch_table_columns(db_url: str, schema: str, table: str) -> set[str] | None:
    """Return the set of column names for a table, or None when it is absent.

    RAISES ``RuntimeError`` when the lookup itself failed (psql rc != 0:
    unreachable database, bad DSN, permission denied).

    Until 2026-09-09 that case also returned None, which collapsed "the table is
    not there" into "I could not look" — and the caller skipped both. Against an
    unreachable database every table was therefore skipped and ``column_drift``
    reported a green PASS over zero verified columns. That is instrumentation
    failing toward "healthy", which .github/workflows/tests.yml states twice is
    forbidden here: the check must fail toward "unknown". Raising matches
    ``_query_applied_checksums``, which already fails loudly on the same
    condition rather than returning an empty result a caller reads as clean.
    """
    proc = subprocess.run(
        ["psql", db_url, "-Atqc",
         f"SELECT column_name FROM information_schema.columns "
         f"WHERE table_schema='{schema}' AND table_name='{table}'"],
        capture_output=True, text=True, timeout=5,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"column lookup for {schema}.{table} failed at {_redact(db_url)}: "
            f"{proc.stderr.strip()}"
        )
    cols = {line.strip().lower() for line in proc.stdout.splitlines() if line.strip()}
    return cols or None


def check_column_drift(db_url: str, repo_root: Path) -> CheckResult:
    """Verify columns in INSERT INTO statements exist in the running DB.

    Catches code-vs-DB drift the schema_migrations check misses: code
    references a column the migration never added, INSERT fails at runtime
    with "column ... does not exist". Same blind-spot class as the
    2026-04-17 last_activity_at incident, the 2026-04-19 trigger_source
    outage, and the 2026-05-07 discoveries.provenance_chain bug.
    """
    name, mode = "column_drift", "local"
    if shutil.which("psql") is None:
        return CheckResult(name, mode, Status.SKIP, "psql not on PATH")
    src_dirs = [repo_root / "src", repo_root / "governance_core"]
    refs = _scan_insert_column_refs(src_dirs)
    if not refs:
        return CheckResult(name, mode, Status.SKIP, "no INSERT statements found")

    missing: list[str] = []
    total_refs = 0
    resolved_tables = 0
    for (schema, table), cols in sorted(refs.items()):
        try:
            existing = _fetch_table_columns(db_url, schema, table)
        except RuntimeError as exc:
            # Not a SKIP and not a PASS: we could not determine whether the code
            # matches the DB, and "could not check" must never render as
            # "checked, fine". Same posture as check_migration_checksum_drift
            # and check_schema_migrations on an unreachable database.
            return CheckResult(
                name, mode, Status.FAIL,
                "could not read table columns — column drift state is UNKNOWN",
                detail=str(exc),
            )
        if existing is None:
            # Table genuinely absent (psql succeeded, returned nothing). No check
            # here verifies table existence, so this is a gap, not a handoff.
            continue
        resolved_tables += 1
        total_refs += len(cols)
        for col in sorted(cols):
            if col not in existing:
                missing.append(f"{schema}.{table}.{col}")

    if missing:
        return CheckResult(
            name, mode, Status.FAIL,
            f"code references {len(missing)} column(s) missing from DB",
            detail="\n".join(missing),
        )
    # Count the tables actually resolved, not the tables referenced. The old
    # wording ("across {len(refs)} table(s)") claimed to have checked every
    # referenced table even when it had verified none of them.
    return CheckResult(
        name, mode, Status.PASS,
        f"all {total_refs} INSERT-referenced columns exist across "
        f"{resolved_tables} table(s)",
    )


_SQL_LINE_COMMENT = re.compile(r"--[^\n]*")
_SQL_BLOCK_COMMENT = re.compile(r"/\*.*?\*/", re.S)
_ALTER_TABLE = re.compile(r"\bALTER\s+TABLE\s+(?:ONLY\s+)?([A-Za-z_][\w.]*)", re.I)
_ADD_CONSTRAINT = re.compile(r"\bADD\s+CONSTRAINT\s+([A-Za-z_]\w*)", re.I)
_DROP_CONSTRAINT = re.compile(
    r"\bDROP\s+CONSTRAINT\s+(?:IF\s+EXISTS\s+)?([A-Za-z_]\w*)", re.I
)


def _declared_constraints(migrations_dir: Path) -> dict[tuple[str, str], str]:
    """Map (qualified_table, constraint_name) -> migration file that last ADDed it.

    Replays every ADD/DROP CONSTRAINT across the migration set in apply order
    (version, then position within the file) and keeps only constraints whose
    LAST action is an ADD. That is what makes drop-then-re-add
    (056_lease_release_reason_reclaimed) and deliberate retirement
    (047_knowledge_check_constraints_widen) read correctly instead of as drift.

    Comments are stripped first — 034's own header contains the words "ADD
    CONSTRAINT IF NOT EXISTS" in prose, which a naive scan reports as a
    constraint literally named "IF".

    Scope limit: only ALTER TABLE ... ADD CONSTRAINT is tracked. Constraints
    written inline in a CREATE TABLE body are owned by schema.sql, not by the
    migration replay, so they are out of scope here.
    """
    live: dict[tuple[str, str], str] = {}
    for path in sorted(migrations_dir.glob("*.sql"), key=lambda p: p.name):
        sql = _SQL_BLOCK_COMMENT.sub(" ", path.read_text(encoding="utf-8"))
        sql = _SQL_LINE_COMMENT.sub(" ", sql)

        # Each ADD/DROP belongs to the nearest preceding ALTER TABLE, since the
        # two clauses routinely sit on different lines.
        tables = [(m.start(), m.group(1).lower()) for m in _ALTER_TABLE.finditer(sql)]

        def table_at(pos: int) -> str | None:
            prior = [t for off, t in tables if off < pos]
            return prior[-1] if prior else None

        events: list[tuple[int, str, str]] = []
        for m in _ADD_CONSTRAINT.finditer(sql):
            events.append((m.start(), "add", m.group(1).lower()))
        for m in _DROP_CONSTRAINT.finditer(sql):
            events.append((m.start(), "drop", m.group(1).lower()))

        for pos, action, cname in sorted(events):
            tbl = table_at(pos)
            if tbl is None:
                continue
            if action == "add":
                live[(tbl, cname)] = path.name
            else:
                live.pop((tbl, cname), None)
    return live


def _fetch_live_constraints(db_url: str) -> set[tuple[str, str]] | None:
    """Every constraint in the DB as (qualified_table, constraint_name), or None."""
    proc = subprocess.run(
        ["psql", db_url, "-Atqc",
         "SELECT n.nspname || '.' || cl.relname || '|' || c.conname "
         "FROM pg_constraint c "
         "JOIN pg_class cl ON cl.oid = c.conrelid "
         "JOIN pg_namespace n ON n.oid = cl.relnamespace"],
        capture_output=True, text=True, timeout=10,
    )
    if proc.returncode != 0:
        return None
    out: set[tuple[str, str]] = set()
    for line in proc.stdout.splitlines():
        if "|" in line:
            tbl, cname = line.strip().rsplit("|", 1)
            out.add((tbl.lower(), cname.lower()))
    return out


def schema_attestation(
    applied: dict[int, str],
    recorded: dict[int, str | None],
) -> dict[str, object]:
    """Reduce a database's migration registry to a comparable digest.

    ``constraint_drift`` and ``column_drift`` answer "is THIS database intact?".
    This answers a different question: "do two databases carry the same schema
    contract?" — which is the one that matters once more than one principal runs
    governance and they need to interoperate without a shared administrative
    root. Comparing digests is attestation: each side computes over its own
    state and the values either agree or they do not. Nothing here consults a
    central registry, and no principal's answer is authoritative over another's.

    The digest chains ``version:name:checksum`` in version order, so it is
    sensitive to a missing migration, a renamed one, and — because the checksum
    is in the chain — to a migration whose content differs from a peer's at the
    same version.

    ``coverage`` is the part that must not be dropped. A digest over rows whose
    checksums are NULL says far less than one over fully anchored rows: two
    databases could agree on every ``version:name`` pair and still have run
    different SQL, which is exactly how 034 stayed invisible. So ``verified`` /
    ``total`` travels WITH the digest and ``fully_anchored`` is false whenever
    any row is unverifiable. A digest whose coverage is partial is a weaker
    claim, and callers must be able to see that rather than read equality as
    proof of agreement.

    WHAT THIS DOES NOT DO
    ---------------------
    The digest is self-computed and unsigned. It detects *accidental* divergence
    between cooperating peers — the failure mode that actually happens, and the
    one that produced 034 — and it is not evidence against a peer that
    misreports its own state. Nothing here binds the digest to anything
    unforgeable, so a principal that wants to claim a schema it does not run
    can. Treat agreement as a cheap consistency check between parties already
    trusted to answer honestly, not as an adversarial proof.

    A second, quieter limit: an all-NULL registry is cheap to match, since the
    chain then reduces to ``version:name`` pairs anyone can reproduce. That is
    the concrete reason ``fully_anchored`` exists rather than a bare digest —
    a partially-anchored match is close to no evidence at all.
    """
    chain = []
    for version in sorted(applied):
        checksum = recorded.get(version)
        chain.append(f"{version}:{applied[version]}:{checksum or '-'}")
    body = "\n".join(chain)
    verified = sum(1 for v in applied if recorded.get(v))
    total = len(applied)
    return {
        "digest": hashlib.sha256(body.encode()).hexdigest(),
        "migrations": total,
        "verified": verified,
        "unverifiable": total - verified,
        "fully_anchored": total > 0 and verified == total,
    }


def check_migration_checksum_drift(db_url: str, repo_root: Path) -> CheckResult:
    """FAIL when a migration file changed after it was applied.

    ``constraint_drift`` and ``column_drift`` are symptom detectors: each knows
    one DDL family and notices when that specific kind of change went missing.
    They caught the 034 instance only because someone went looking. This is the
    cause detector — it does not care what the migration did, only whether the
    bytes that ran match the bytes on disk now.

    The gap it closes: ``core.schema_migrations`` recorded only
    ``(version, name, applied_at)``, so a registered version was a claim about
    WHICH migration ran and never about WHAT ran. ``apply_migrations.py`` plans
    by registered version, so once a version is in the table its file is never
    read again — edit it afterwards and nothing anywhere notices. Migration 062
    adds the checksum column that makes the two comparable.

    Versions applied before 062 have no recorded checksum. Those are reported as
    unverifiable rather than repaired: writing today's hash into an old row would
    assert that the applied content matched the current file, which is precisely
    the false-green being eliminated. See 062's header.
    """
    name, mode = "migration_checksum_drift", "local"
    if shutil.which("psql") is None:
        return CheckResult(name, mode, Status.SKIP, "psql not on PATH")

    migrations_dir = repo_root / "db" / "postgres" / "migrations"
    if not migrations_dir.is_dir():
        return CheckResult(name, mode, Status.SKIP, "no db/postgres/migrations directory")

    try:
        recorded = _query_applied_checksums(db_url)
    except RuntimeError as exc:
        # Not a SKIP: we could not determine whether the schema drifted, and
        # "could not check" must never render as "checked, fine".
        return CheckResult(
            name, mode, Status.FAIL,
            "could not read migration checksums — drift state is UNKNOWN",
            detail=str(exc),
        )
    if not recorded:
        return CheckResult(
            name, mode, Status.SKIP,
            "checksum column absent — database predates migration 062",
        )

    mismatches, unverifiable = _checksum_drift(recorded, migrations_dir)

    if mismatches:
        return CheckResult(
            name, mode, Status.FAIL,
            f"{len(mismatches)} migration file(s) changed after being applied",
            detail="\n".join(mismatches) + (
                "\n\nThe deployed schema and the source no longer describe the "
                "same thing, and re-running is a no-op because the version is "
                "already registered. Do NOT edit the checksum to match. Land a "
                "NEW forward migration that makes the deployed schema agree with "
                "the file, following the shape of "
                "061_lease_plane_sensor_status_check_repair.sql."
            ),
        )

    anchored = len(recorded) - len(unverifiable)
    if unverifiable:
        return CheckResult(
            name, mode, Status.PASS,
            f"{anchored}/{len(recorded)} migrations content-anchored; "
            f"{len(unverifiable)} pre-062 and unverifiable",
            detail=(
                "Unverifiable versions: "
                + ", ".join(str(v) for v in unverifiable[:20])
                + ("…" if len(unverifiable) > 20 else "")
                + "\n\nThese were applied before checksums existed, so what ran "
                  "is unknowable. This is the honest state, not a defect to fix "
                  "— never back-fill from source files. The count falls only "
                  "when migrations are legitimately applied to a fresh database."
            ),
        )

    return CheckResult(
        name, mode, Status.PASS,
        f"all {anchored} applied migrations match their source files",
    )


def check_constraint_drift(db_url: str, repo_root: Path) -> CheckResult:
    """FAIL when a migration declares a constraint the live DB does not have.

    The companion to ``column_drift``: that one catches code referencing a
    column the DB lacks, this one catches the DB lacking an *enforcement rule*
    the migrations claim to have installed. Nothing else can see it — a missing
    CHECK does not crash anything, it just silently stops rejecting the writes
    it exists to reject.

    Found live on 2026-08-10: ``substrate_state_has_sensor_status`` (migration
    034) was absent from the governance DB for three months. Root cause is the
    general hazard this check exists to catch — ``core.schema_migrations``
    recorded version 34 applied at 2026-05-03T21:28:22Z, but the commit that
    finished the file landed 74 minutes LATER, so prod was migrated from an
    in-progress working tree and ``apply_migrations.py``, which plans by
    registered version and never by file content, never revisited it. Any
    migration applied from an uncommitted tree can half-land the same way.

    Tests cannot cover this: ``ensure_test_database_schema`` re-executes
    migration files IN FULL against the test DB, so the test population is
    correct by construction while production stays wrong. This is a property of
    the deployed database, and only a check against that database can see it.
    """
    name, mode = "constraint_drift", "local"
    if shutil.which("psql") is None:
        return CheckResult(name, mode, Status.SKIP, "psql not on PATH")

    migrations_dir = repo_root / "db" / "postgres" / "migrations"
    if not migrations_dir.is_dir():
        return CheckResult(name, mode, Status.SKIP, "no db/postgres/migrations directory")

    declared = _declared_constraints(migrations_dir)
    if not declared:
        return CheckResult(name, mode, Status.SKIP, "no ADD CONSTRAINT statements found")

    live = _fetch_live_constraints(db_url)
    if live is None:
        return CheckResult(name, mode, Status.SKIP, "pg_constraint not queryable")

    live_tables = {tbl for tbl, _ in live}
    # A table absent entirely is a different failure; schema_migrations and
    # column_drift own that, and reporting it here would just double-count. But
    # what was skipped has to be subtracted from what the verdict claims, or the
    # PASS asserts every declared constraint is present having compared none of
    # them — the same overclaim column_drift's "across {len(refs)} table(s)"
    # wording carried before #2149, one level worse because it survives a
    # database in which nothing exists at all.
    comparable = {
        key: src for key, src in declared.items() if key[0] in live_tables
    }
    missing = [
        f"{tbl}.{cname}  (declared by {src})"
        for (tbl, cname), src in sorted(comparable.items())
        if (tbl, cname) not in live
    ]

    if missing:
        return CheckResult(
            name, mode, Status.FAIL,
            f"{len(missing)} constraint(s) declared by migrations are missing from the DB",
            detail="\n".join(missing) + (
                "\n\nThe migration that declares it is almost certainly already "
                "registered in core.schema_migrations, so re-running it is a no-op "
                "— apply_migrations.py plans by version, not by file content. "
                "Repair with a NEW forward migration that re-adds the constraint "
                "(see 061_lease_plane_sensor_status_check_repair.sql for the shape, "
                "including the post-condition that refuses to register a repair it "
                "did not actually make). Check for violating rows first: adding the "
                "constraint re-validates the whole table."
            ),
        )
    if not comparable:
        # Nothing was compared. SKIP rather than PASS: doctor_findings' own
        # blindness guard thresholds on SKIP, so an honest non-answer is visible
        # to it and a green is not.
        return CheckResult(
            name, mode, Status.SKIP,
            f"none of the {len(declared)} declared constraint(s) could be compared "
            "— no declaring table exists in this DB",
        )
    return CheckResult(
        name, mode, Status.PASS,
        f"{len(comparable)} of {len(declared)} migration-declared constraint(s) "
        f"compared and present ({len(declared) - len(comparable)} skipped: table absent)",
    )


def check_elixir_deprecated_scheme_lint(db_url: str, repo_root: Path) -> CheckResult:
    """Phase B prep (RFC §7.11.8): WARN if any Elixir source mentions a
    surface_kind currently in lease_plane.deprecated_schemes.

    Phase 0 deprecation marks a kind, Phase 2 sweeps surviving leases, Phase 3
    finalizes. Between Phase 0 and Phase 3 the operator (and CI) needs a way
    to verify no Elixir source still bakes the deprecated scheme into pattern
    matches or hardcoded strings — otherwise the post-Phase-3 grammar CHECK
    migration breaks the Elixir router on first acquire.

    Match heuristic: `f'"{kind}:'` matches double-quoted scheme prefix
    literals (`"file:"`, `"dialectic:/"`, etc.) — covers both pattern-match
    arms (`"dialectic:" <> rest -> ...`) and concatenated string literals.
    Comments mentioning the kind are also flagged (acceptable false positive;
    operator review is the recovery path).

    SKIP if psql missing, deprecated_schemes table absent (lease plane not
    installed), or no `elixir/` directory in the repo. PASS if no kinds are
    deprecated. PASS if kinds are deprecated but no Elixir source mentions
    them. WARN with a per-file detail listing if hits exist.
    """
    name, mode = "elixir_deprecated_scheme_lint", "local"

    if shutil.which("psql") is None:
        return CheckResult(name, mode, Status.SKIP, "psql not on PATH")

    proc = subprocess.run(
        ["psql", db_url, "-Atqc",
         "SELECT surface_kind FROM lease_plane.deprecated_schemes ORDER BY surface_kind"],
        capture_output=True, text=True, timeout=5,
    )
    if proc.returncode != 0:
        return CheckResult(
            name, mode, Status.SKIP,
            "deprecated_schemes not queryable (lease plane not installed?)",
        )

    deprecated_kinds = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    if not deprecated_kinds:
        return CheckResult(name, mode, Status.PASS, "no deprecated schemes")

    elixir_root = repo_root / "elixir"
    if not elixir_root.is_dir():
        return CheckResult(name, mode, Status.SKIP, "no elixir/ directory")

    hits: list[str] = []
    for ex_file in sorted(elixir_root.glob("**/*.ex")):
        # Skip vendored deps — they're third-party and out of scope.
        # Path.parts is OS-neutral (council CONCERN 1: string-comparison on
        # str(Path) breaks on Windows separators; not a live bug since the
        # repo is macOS-only, but every other check in this file uses Path
        # operations — keep style consistent).
        if "deps" in ex_file.parts or "_build" in ex_file.parts:
            continue
        try:
            text = ex_file.read_text(errors="replace")
        except OSError:
            continue
        for kind in deprecated_kinds:
            if f'"{kind}:' in text:
                hits.append(f"{ex_file.relative_to(repo_root)}: mentions deprecated {kind!r}")

    if hits:
        return CheckResult(
            name, mode, Status.WARN,
            f"{len(hits)} Elixir source mention(s) of deprecated scheme(s) "
            f"({', '.join(deprecated_kinds)})",
            detail="\n".join(hits),
        )
    return CheckResult(
        name, mode, Status.PASS,
        f"no Elixir source mentions deprecated schemes ({', '.join(deprecated_kinds)})",
    )


def check_elixir_scheme_grammar_lint(db_url: str, repo_root: Path) -> CheckResult:
    """Phase B prep (RFC §7.11.8 inverse): FAIL if canonicalize.ex mentions a
    surface scheme NOT in the live `surface_id_grammar` CHECK constraint.

    Catches the inverse drift from `elixir_deprecated_scheme_lint`. That lint
    catches schemes deprecated-but-still-mentioned in Elixir; this one catches
    schemes mentioned-by-Elixir-but-not-in-grammar. If Elixir ships a
    `dispatch("foo:/" <> rest)` arm but the migration-026 CHECK doesn't allow
    `foo:/`, every acquire of that scheme fails the storage-layer constraint
    and the Elixir router 422s on first traffic — silent until then.

    Sources of truth:
      - Grammar: live `pg_constraint.surface_id_grammar` regex, parsed for
        the alternation list and reduced to scheme names.
      - Elixir mentions: `elixir/lease_plane/lib/unitares_lease_plane/canonicalize.ex`.
        Extracts both the `@canonical_schemes ~w(...)` wordlist and `defp
        dispatch("<scheme>:..." <> rest)` arms.

    SKIP if psql missing, surface_id_grammar absent (lease plane not
    installed), or canonicalize.ex absent. PASS if Elixir-mentioned schemes
    are a subset of grammar schemes. FAIL with the offending scheme(s)
    otherwise.
    """
    name, mode = "elixir_scheme_grammar_lint", "local"

    if shutil.which("psql") is None:
        return CheckResult(name, mode, Status.SKIP, "psql not on PATH")

    proc = subprocess.run(
        ["psql", db_url, "-Atqc",
         "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
         "WHERE conname = 'surface_id_grammar'"],
        capture_output=True, text=True, timeout=5,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        return CheckResult(
            name, mode, Status.SKIP,
            "surface_id_grammar constraint not queryable (lease plane not installed?)",
        )

    constraint_def = proc.stdout.strip()
    # Extract the alternation body, e.g. `file://|dialectic:/|resident:/|capture:/|td:/`.
    m = re.search(r"\^\(([^)]+)\)", constraint_def)
    if not m:
        return CheckResult(
            name, mode, Status.SKIP,
            "could not parse scheme list from surface_id_grammar constraint",
            detail=constraint_def,
        )
    grammar_schemes: set[str] = set()
    for alt in m.group(1).split("|"):
        scheme = alt.split(":", 1)[0].strip()
        if scheme:
            grammar_schemes.add(scheme)

    canonicalize_path = (
        repo_root / "elixir" / "lease_plane" / "lib"
        / "unitares_lease_plane" / "canonicalize.ex"
    )
    if not canonicalize_path.is_file():
        return CheckResult(name, mode, Status.SKIP, "canonicalize.ex not present")

    try:
        text = canonicalize_path.read_text(errors="replace")
    except OSError as exc:
        return CheckResult(name, mode, Status.SKIP,
                           "canonicalize.ex unreadable", detail=str(exc))

    # scheme -> short site descriptor used in FAIL detail.
    elixir_mentions: dict[str, str] = {}

    # 1. Wordlist: `@canonical_schemes ~w(file dialectic resident maintenance capture td agent)`.
    for match in re.finditer(r"@canonical_schemes\s+~w\(([^)]+)\)", text):
        for scheme in match.group(1).split():
            if scheme:
                elixir_mentions.setdefault(scheme, "@canonical_schemes wordlist")

    # 2. Dispatch arms: `defp dispatch("<scheme>:..." <> rest)`. Scheme name is
    #    everything before the first `:`. Covers `"file://"`, `"dialectic:/"`,
    #    `"resident:/"`, `"capture:/"`, `"td:/"` consistently.
    for match in re.finditer(
        r'defp\s+dispatch\(\s*"([a-z][a-z0-9_-]*):', text
    ):
        scheme = match.group(1)
        elixir_mentions.setdefault(scheme, f'defp dispatch("{scheme}:..." <> rest)')

    drift = sorted(s for s in elixir_mentions if s not in grammar_schemes)
    if drift:
        detail_lines = [f"  {s}: {elixir_mentions[s]}" for s in drift]
        detail_lines.append(
            f"\nGrammar allows: {', '.join(sorted(grammar_schemes))}"
        )
        return CheckResult(
            name, mode, Status.FAIL,
            f"{len(drift)} Elixir scheme(s) not in grammar CHECK: "
            f"{', '.join(drift)}",
            detail="\n".join(detail_lines),
        )

    return CheckResult(
        name, mode, Status.PASS,
        f"canonicalize.ex schemes match grammar "
        f"({', '.join(sorted(grammar_schemes))})",
    )


def check_anchor_dir() -> CheckResult:
    name, mode = "anchor_directory", "local"
    if ANCHOR_DIR.is_dir():
        return CheckResult(name, mode, Status.PASS, f"{ANCHOR_DIR} exists")
    return CheckResult(name, mode, Status.WARN,
                       f"{ANCHOR_DIR} missing — first onboard() will create it")


def check_secrets_file(path: Path | None = None) -> CheckResult:
    name, mode = "secrets_file", "local"
    secrets_file = resolve_secrets_file() if path is None else path
    if secrets_file is None:
        return CheckResult(name, mode, Status.SKIP,
                           f"{SECRETS_ENV_VAR} is unset; helper scripts use their environment")
    if not secrets_file.is_absolute():
        return CheckResult(name, mode, Status.FAIL,
                           f"{SECRETS_ENV_VAR} must name an absolute path")
    if not secrets_file.exists():
        # Optional: the server never reads this file, so its absence is not a
        # finding. Only the mode of a file that exists is worth checking.
        return CheckResult(name, mode, Status.SKIP,
                           f"{secrets_file} not present (optional; only helper "
                           f"scripts source it — set {SECRETS_ENV_VAR} to relocate)")
    actual = stat.S_IMODE(secrets_file.stat().st_mode)
    if actual == 0o600:
        return CheckResult(name, mode, Status.PASS, f"{secrets_file} (0600)")
    return CheckResult(name, mode, Status.FAIL,
                       f"{secrets_file} mode is {oct(actual)} — must be 0600",
                       detail=f"chmod 600 {shlex.quote(str(secrets_file))}")


# ---------------------------------------------------------------------------
# Operator-mode checks
# ---------------------------------------------------------------------------


def check_http_listening() -> CheckResult:
    """Is something accepting TCP connections on the governance port? Fast
    signal, separate from HTTP responsiveness so a slow event loop doesn't
    masquerade as a dead server."""
    name, mode = "http_listening", "operator"
    try:
        with socket.create_connection(("127.0.0.1", MCP_PORT), timeout=1):
            return CheckResult(name, mode, Status.PASS,
                               f"TCP listener on 127.0.0.1:{MCP_PORT}")
    except (ConnectionError, socket.timeout, OSError) as e:
        return CheckResult(name, mode, Status.FAIL,
                           f"no TCP listener on {MCP_PORT}", detail=str(e))


def check_http_health() -> CheckResult:
    """Does /health/live respond within 5s? A slow event loop (e.g., a
    process_agent_update holding a per-agent lock) can stall this even when
    the listener is up — that's a *latency* finding, not a *down* finding."""
    name, mode = "http_health", "operator"
    try:
        with urllib.request.urlopen(HTTP_HEALTH_URL, timeout=5) as resp:
            if resp.status == 200:
                return CheckResult(name, mode, Status.PASS,
                                   f"{HTTP_HEALTH_URL} returned 200")
            return CheckResult(name, mode, Status.FAIL,
                               f"{HTTP_HEALTH_URL} returned {resp.status}")
    except socket.timeout:
        return CheckResult(name, mode, Status.WARN,
                           "/health/live did not respond within 5s",
                           detail="event loop may be saturated by a slow handler — check mcp_server_error.log for `lock_timeout` lines")
    except (urllib.error.URLError, ConnectionError, OSError) as e:
        return CheckResult(name, mode, Status.FAIL,
                           "HTTP health endpoint unreachable",
                           detail=str(e))


def check_background_task_failures() -> CheckResult:
    """WARN while a server background loop's latest run failed.

    Several loops (matview refresh, audit partition maintenance, the silence
    probe and its KG finding writes) catch their own exceptions. They used to
    log them at DEBUG, which the server never writes, so a loop could fail on
    every run with nothing on record: concept extraction did exactly that for
    months. The server now keeps a per-task record (last success, last error,
    failures in a row) in ``src/background_task_health.py``; this reads it from
    the ``background_tasks`` entry of the cached ``/health/deep`` snapshot.

    The record is in server memory, so it has to come over HTTP, and
    ``/health/deep`` is gated. Loopback passes in local posture; in strict
    posture the request needs a bearer this shell can see. When it cannot get
    the snapshot the check SKIPs and says why: it never reads an unreadable
    record as healthy.
    """
    name, mode = "background_task_failures", "operator"
    headers = {"User-Agent": "unitares-doctor"}
    token = _doctor_visible_bearer_token() or os.environ.get("UNITARES_HTTP_API_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(HTTP_DEEP_HEALTH_URL, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=5) as resp:
            payload = json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            return CheckResult(
                name, mode, Status.SKIP,
                "/health/deep refused this shell (strict posture, no visible token)",
                detail="Export UNITARES_MCP_BEARER_TOKENS or UNITARES_HTTP_API_TOKEN "
                       "in this shell to read the background-task record.",
            )
        if e.code == 503:
            return CheckResult(name, mode, Status.INFO,
                               "deep health snapshot not populated yet; re-run shortly")
        return CheckResult(name, mode, Status.SKIP, f"/health/deep returned {e.code}")
    except (urllib.error.URLError, ConnectionError, OSError, ValueError) as e:
        return CheckResult(name, mode, Status.SKIP,
                           "server not reachable; http_health reports why", detail=str(e))

    entry = ((payload or {}).get("checks") or {}).get("background_tasks")
    if not isinstance(entry, dict):
        return CheckResult(name, mode, Status.SKIP,
                           "running server predates the background-task record")
    tasks = entry.get("tasks") or {}
    failing = sorted(n for n, t in tasks.items() if isinstance(t, dict) and t.get("status") == "failing")
    # /health/deep serves the last good snapshot, flagged stale, when later
    # probes time out or fail. A stale record still shows failures that were
    # real, but it cannot show that every task's latest run succeeded.
    cache = (payload or {}).get("_cache") or {}
    stale_note = (
        f"deep-health snapshot is stale (produced {cache.get('produced_at') or 'unknown'}, "
        f"{cache.get('age_seconds')}s old); this is the record as of then"
        if cache.get("stale") else ""
    )
    if failing:
        lines = []
        for task_name in failing:
            t = tasks[task_name]
            lines.append(
                f"{task_name}: {t.get('consecutive_failures')} failed run(s) in a row, "
                f"last success {t.get('last_success_at') or 'never in this process'}, "
                f"last error: {t.get('last_error')}"
            )
        if stale_note:
            lines.insert(0, stale_note)
        return CheckResult(name, mode, Status.WARN,
                           f"{len(failing)} background task(s) failing: {', '.join(failing)}",
                           detail="\n".join(lines))
    if stale_note:
        return CheckResult(name, mode, Status.WARN,
                           "background-task record is stale; current runs unconfirmed",
                           detail=stale_note + ". The deep-health probe itself is not "
                                  "refreshing; http_health and the server log say why.")
    if not tasks:
        return CheckResult(name, mode, Status.INFO,
                           "no background task has recorded a run since the server started")
    return CheckResult(name, mode, Status.PASS,
                       f"{len(tasks)} background task(s) recorded; latest run of each succeeded")


def _http_health_available(timeout: float = 1.0) -> bool:
    try:
        with urllib.request.urlopen(HTTP_HEALTH_URL, timeout=timeout) as resp:
            return resp.status == 200
    except Exception:
        return False


def _configured_external_host() -> tuple[str, str] | None:
    """The public authority this deployment expects clients to arrive on.

    Returned as ``(host, source_env_var)``. ``UNITARES_DOCTOR_PUBLIC_URL`` wins
    so an operator can probe a tunnel hostname that is not the OAuth issuer;
    otherwise the issuer URL is the one place the public authority is already
    written down. A bare hostname is accepted and read as https.

    Built from ``parsed.hostname`` rather than ``parsed.netloc``: netloc retains
    userinfo, so a tunnel URL carrying basic-auth credentials would be echoed
    into this check's message and detail — which the new docs tell operators to
    read and paste while debugging a lockout — and sent as a malformed ``Host``
    value besides. ``hostname`` also lowercases, which matters because the
    allowlist comparison downstream is exact.
    """
    for var in ("UNITARES_DOCTOR_PUBLIC_URL", "UNITARES_OAUTH_ISSUER_URL"):
        raw = os.environ.get(var, "").strip()
        if not raw:
            continue
        parsed = urllib.parse.urlsplit(raw if "://" in raw else f"https://{raw}")
        host = parsed.hostname
        if not host:
            continue
        if ":" in host:          # IPv6 literal — re-bracket for the header
            host = f"[{host}]"
        try:
            port = parsed.port
        except ValueError:       # non-numeric port in the configured value
            port = None
        return (f"{host}:{port}" if port else host), var
    return None


def _doctor_visible_bearer_token() -> str | None:
    """First token from the bearer allowlist, if this process can see it.

    Usually it cannot: the server gets ``UNITARES_MCP_BEARER_TOKENS`` from its
    LaunchAgent plist, not from the operator's shell. That asymmetry is the
    reason the 401 branch below has to stay honest instead of guessing.
    """
    for tok in os.environ.get("UNITARES_MCP_BEARER_TOKENS", "").split(","):
        tok = tok.strip()
        if tok:
            return tok
    return None


def _health_identity(port: int) -> "tuple[str, str] | None":
    """(build_sha, started_at) from /health on a loopback port, or None.

    Together they name one running server process, which is what lets the
    doctor tell this server's public listener from another service that
    happens to hold the same port.
    """
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
        try:
            conn.request("GET", "/health", headers={"User-Agent": "unitares-doctor"})
            resp = conn.getresponse()
            if resp.status != 200:
                return None
            data = json.loads(resp.read(65536).decode("utf-8", "replace"))
        finally:
            conn.close()
        sha = data.get("build_sha")
        started = (data.get("uptime") or {}).get("started_at")
    except (OSError, http.client.HTTPException, ValueError, AttributeError):
        return None
    if not sha or not started:
        return None
    return str(sha), str(started)


def _public_listener_port() -> "int | None":
    """The server's public OAuth listener port, if it is actually serving.

    The doctor's shell need not match the server's (the server reads its
    LaunchAgent plist), so the issuer is not required here. An exported
    UNITARES_OAUTH_PUBLIC_PORT is probed only when its /health names the same
    server process as the main listener's. Anything else — nothing listening,
    a server with no issuer, or another service holding the port (the server
    then falls back to gating main) — probes the main listener instead.
    """
    raw = os.environ.get("UNITARES_OAUTH_PUBLIC_PORT", "").strip()
    try:
        port = int(raw)
    except ValueError:
        return None
    if not 0 < port < 65536 or port == MCP_PORT:
        return None
    public = _health_identity(port)
    if public is None or public != _health_identity(MCP_PORT):
        return None
    return port


_MCP_PROBE_BODY = json.dumps({
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-03-26",
        "capabilities": {},
        "clientInfo": {"name": "unitares-doctor", "version": "0"},
    },
})


def check_mcp_route_gate() -> CheckResult:
    """Which gate, if any, is closed on /mcp/ for a client arriving externally.

    This is the check /health cannot be: DNS-rebinding protection validates the
    request ``Host`` on the MCP route only, so a deployment whose allowlist does
    not carry the public hostname answers 421 on every MCP call while /health
    and every other custom route keeps returning 200. Both the deploy check and
    the status table then read healthy against a server nothing can reach, which
    is the failure documented in ``src/mcp_compat.py``.

    The probe goes to the LOCAL listener carrying the external Host, so it needs
    neither egress nor the tunnel to be up.

    **The gate ordering is load-bearing and is not the SDK's.** This repo mounts
    its own adapter (``src/services/mcp_transport_service.py``), which runs
    ``authorize_mcp_request`` BEFORE ``session_manager.handle_request`` — and the
    421 lives inside the latter. So an unauthenticated probe against a gated
    deployment stops at 401 having learned nothing about the Host allowlist. A
    credential is sent when this process can see one; when it cannot, 401 is
    reported as inconclusive rather than as health. Grading it PASS would print
    green over exactly the population this check exists for: public, tunneled,
    authenticated deployments are the ones that can be 421-locked-out, and they
    are the ones that can only answer 401 to an anonymous probe.

    Statuses are whitelisted, not blacklisted. 400 is the healthy answer here
    (a request the session layer refused), 200 is an accepted initialize, and
    either way the Host was accepted; 404 and 5xx are failures, not "some other status".

    **Not in conflict with the health watchdog, which counts 401 as alive.**
    `scripts/ops/health_watchdog.sh` probes bearer-gated surfaces and treats a
    401 as healthy, correctly: it asks whether a service is *up*, and a gate
    that answers proves that it is. This check asks whether a *named host* is
    accepted, which a 401 cannot answer because it is returned before the Host
    is ever examined. Same status, two questions, two right answers. Do not
    "reconcile" them by making either match the other.
    """
    name, mode = "mcp_route_gate", "operator"
    configured = _configured_external_host()
    if configured is None:
        return CheckResult(
            name, mode, Status.SKIP,
            "no public hostname configured — nothing to validate the Host against",
            detail="set UNITARES_DOCTOR_PUBLIC_URL (or UNITARES_OAUTH_ISSUER_URL) "
                   "to the authority external clients connect on",
        )
    external_host, source = configured
    token = _doctor_visible_bearer_token()
    headers = {
        "Host": external_host,
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        "User-Agent": "unitares-doctor",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    # With a public OAuth listener the tunnel reaches that port, not the main
    # one, and only that port carries the OAuth gate.
    port = _public_listener_port() or MCP_PORT
    listener = "public OAuth listener" if port != MCP_PORT else "loopback listener"
    url = f"http://127.0.0.1:{port}{MCP_ROUTE_PATH}"
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            # POST initialize, not GET: a GET on a healthy /mcp/ opens the SSE
            # stream and never completes, so the probe timed out into a WARN.
            # An initialize answers with a bounded response and, like the GET,
            # is only reachable once the Host has been accepted.
            conn.request("POST", MCP_ROUTE_PATH, body=_MCP_PROBE_BODY, headers=headers)
            resp = conn.getresponse()
            status = resp.status
            # Bounded, and only for error statuses: a 503 from the closed-gate
            # path names itself in the body, and a 503 from session exhaustion
            # does not. A 2xx body is never read (it may be an open stream).
            body = resp.read(512).decode("utf-8", "replace") if status >= 500 else ""
        finally:
            conn.close()
    except socket.timeout:
        # Mirrors check_http_health: a stalled event loop is a latency finding,
        # not a down finding, and calling it "unreachable" sends the operator to
        # launchd instead of the error log.
        return CheckResult(
            name, mode, Status.WARN,
            f"{MCP_ROUTE_PATH} did not respond within 5s",
            detail="event loop may be saturated by a slow handler — check "
                   "mcp_server_error.log before suspecting the listener",
        )
    except (ConnectionError, OSError, http.client.HTTPException, ValueError) as e:
        return CheckResult(
            name, mode, Status.FAIL,
            f"{url} unreachable on the {listener}",
            detail=str(e),
        )

    origin = f"{external_host} came from {source}."
    if status == 421:
        return CheckResult(
            name, mode, Status.FAIL,
            f"MCP route returns 421 for Host {external_host} — DNS-rebinding allowlist rejects it",
            detail=f"{origin} /health stays 200 through this, so every health surface "
                   "reads green. Add the host to UNITARES_MCP_ALLOWED_HOSTS and restart. "
                   "An allowlist entry without a port does not match a Host that carries "
                   "one; use an explicit host:port or a host:* wildcard. "
                   "UNITARES_MCP_DNS_REBIND_PROTECTION=off is the blunt escape hatch, "
                   "not the fix.",
        )
    if status == 401:
        if token:
            return CheckResult(
                name, mode, Status.FAIL,
                f"MCP route rejected the doctor's bearer token as {external_host}",
                detail=f"{origin} The token in this process's UNITARES_MCP_BEARER_TOKENS is "
                       "not one the server accepts, so the Host allowlist could not be "
                       "reached. Reconcile the token with the server's own value.",
            )
        return CheckResult(
            name, mode, Status.WARN,
            f"inconclusive — the auth gate answered 401 for {external_host} before the Host was validated",
            detail=f"{origin} This repo's adapter runs the bearer/OAuth gate ahead of the "
                   "SDK's Host check, so an anonymous probe learns nothing about the "
                   "allowlist. Put a valid token in this process's "
                   "UNITARES_MCP_BEARER_TOKENS and re-run, or compare the host against "
                   "UNITARES_MCP_ALLOWED_HOSTS by hand. On an OAuth-only deployment there "
                   "is no token to borrow and the hand check is the only route.",
        )
    if status in (200, 400):
        # Past Host validation: 200 is the initialize being served; 400 is the
        # session layer refusing the request, which also means the Host passed.
        if token:
            return CheckResult(
                name, mode, Status.PASS,
                f"MCP route accepts Host {external_host} past the auth gate (status {status})",
            )
        return CheckResult(
            name, mode, Status.WARN,
            f"MCP route answers {status} as {external_host} without challenging an anonymous caller",
            detail=f"{origin} The Host allowlist is fine, but nothing gated the request on "
                   f"{listener} :{port}: no bearer allowlist is active and no OAuth gate "
                   "applied. Either no OAuth provider was constructed (if "
                   "UNITARES_OAUTH_ISSUER_URL is set on the server, check stderr for the "
                   "NO AUTH GATE warning), or the server confines OAuth to a public "
                   "listener (UNITARES_OAUTH_PUBLIC_PORT) and this probed the main one, "
                   "which is ungated by design; export that port here to probe it.",
        )
    if status == 503 and "auth_unavailable" in body:
        return CheckResult(
            name, mode, Status.FAIL,
            f"MCP route is CLOSED for {external_host} — its configured OAuth gate failed to build",
            detail=f"{origin} The route answers 503 rather than serving unauthenticated. "
                   "This is the server refusing to answer a question it cannot gate, not a "
                   "Host problem. Set UNITARES_MCP_BEARER_TOKENS to reopen it with a "
                   "credential that does not depend on OAuth, or fix the OAuth "
                   "configuration and restart; stderr names the exception type.",
        )
    if status == 403 or status == 404 or status >= 500:
        return CheckResult(
            name, mode, Status.FAIL,
            f"MCP route answers {status} as {external_host}",
            detail=f"{origin} Not a Host-allowlist verdict: the SDK answers 421 for a "
                   "rejected Host and 403 only for a rejected Origin, which this probe "
                   "does not send. A 403 here points at a proxy or a scope rule, 404 at a "
                   "route that is not mounted, 5xx at the adapter or the session manager.",
        )
    return CheckResult(
        name, mode, Status.WARN,
        f"MCP route answers an unclassified {status} as {external_host}",
        detail=origin,
    )


def _pid_file_context(service_active: bool) -> str:
    if service_active:
        return (
            "live service detected; this checkout may not be the launchd "
            "working directory"
        )
    return "server not running, or stdio mode"


def check_pid_file(
    repo_root: Path, service_active: bool = False, launchd_host: bool = True,
) -> CheckResult:
    name, mode = "pid_file", "operator"
    pid_file = repo_root / PID_FILE_REL
    if not pid_file.exists() and not launchd_host:
        # The PID file is written into the checkout the server runs from. A
        # containerised server writes it inside the container, so a missing
        # file on a host with no launchd deployment says nothing.
        return CheckResult(name, mode, Status.SKIP,
                           f"{pid_file} missing; {_GOVERNANCE_NOT_LAUNCHD}")
    service_active = service_active or _http_health_available()
    if not pid_file.exists():
        return CheckResult(name, mode, Status.WARN,
                           f"{pid_file} missing — {_pid_file_context(service_active)}")
    try:
        pid = int(pid_file.read_text().strip())
    except ValueError:
        return CheckResult(name, mode, Status.FAIL,
                           f"{pid_file} is not a valid PID")
    try:
        os.kill(pid, 0)
        return CheckResult(name, mode, Status.PASS, f"pid {pid} alive")
    except ProcessLookupError:
        if service_active:
            return CheckResult(
                name, mode, Status.WARN,
                f"pid {pid} not running (stale file) — {_pid_file_context(True)}",
            )
        return CheckResult(name, mode, Status.FAIL, f"pid {pid} not running (stale file)")
    except PermissionError:
        return CheckResult(name, mode, Status.PASS, f"pid {pid} alive (not signalable)")


def _launchctl_loaded() -> set[str]:
    if shutil.which("launchctl") is None:
        return set()
    proc = subprocess.run(["launchctl", "list"],
                          capture_output=True, text=True, timeout=5)
    if proc.returncode != 0:
        return set()
    out = set()
    for line in proc.stdout.splitlines()[1:]:  # skip header
        parts = line.split(None, 2)
        if len(parts) == 3:
            out.add(parts[2])
    return out


# Where an installed LaunchAgent's plist lives. A module attribute so tests can
# point it at an empty or populated directory.
LAUNCH_AGENTS_DIR = Path.home() / "Library" / "LaunchAgents"


def _launchd_deployment(loaded: set[str]) -> bool:
    """Whether this host is a UNITARES launchd deployment.

    True when any com.unitares.* label is loaded OR any com.unitares.* plist is
    installed. The installed-plist half matters: a stopped server, a sole
    unloaded LaunchAgent, or a failing ``launchctl list`` all produce an empty
    loaded set, and those are exactly the states the launchd checks exist to
    report. A Docker Compose, Linux or stdio install has neither, and launchd
    checks on such a host can only report the absence of a deployment shape it
    never chose, so they SKIP there instead of warning.
    """
    if any(label.startswith(LAUNCHD_LABEL_PREFIX) for label in loaded):
        return True
    try:
        return any(LAUNCH_AGENTS_DIR.glob(f"{LAUNCHD_LABEL_PREFIX}*.plist"))
    except OSError:
        return False


_NO_LAUNCHD = ("no UNITARES LaunchAgent loaded or installed on this host "
               "(Docker Compose, Linux and stdio installs do not use launchd)")


def _governance_under_launchd(loaded: set[str]) -> bool:
    """Whether the governance server itself is launchd-managed on this host.

    Narrower than _launchd_deployment on purpose: a host can run governance in
    Docker or stdio next to auxiliary UNITARES LaunchAgents (lease plane,
    dialectic-live, a watchdog), and those say nothing about how governance
    runs. Loaded label OR installed plist, so a stopped server is still seen.
    """
    if GOVERNANCE_LAUNCHD_LABEL in loaded:
        return True
    try:
        return (LAUNCH_AGENTS_DIR / f"{GOVERNANCE_LAUNCHD_LABEL}.plist").exists()
    except OSError:
        return False


_GOVERNANCE_NOT_LAUNCHD = (f"{GOVERNANCE_LAUNCHD_LABEL} is neither loaded nor "
                           "installed; governance is not launchd-managed on this "
                           "host (Docker Compose, Linux and stdio installs)")


def check_launchagent(loaded: set[str]) -> CheckResult:
    name, mode = "launchagent_loaded", "operator"
    label = GOVERNANCE_LAUNCHD_LABEL
    if label in loaded:
        return CheckResult(name, mode, Status.PASS, f"{label} loaded")
    if not _governance_under_launchd(loaded):
        return CheckResult(name, mode, Status.SKIP, _GOVERNANCE_NOT_LAUNCHD)
    return CheckResult(name, mode, Status.WARN,
                       f"{label} is installed but not loaded — "
                       f"the launchd-managed server is down")


def check_resident_agents(
    loaded: set[str],
    slots: tuple[tuple[str, tuple[str, ...]], ...] | None = None,
) -> CheckResult:
    name, mode = "resident_agents", "operator"
    slots = resident_launchd_slots() if slots is None else slots
    if not slots:
        return CheckResult(name, mode, Status.SKIP,
                           f"no resident LaunchAgents declared "
                           f"({RESIDENT_LAUNCHD_ENV} unset)")
    # A declared slot is itself the evidence that these LaunchAgents are
    # expected, so no "is this a launchd host" test gates it: every resident
    # down or deleted must reach the missing-slot warning, not a SKIP.
    missing: list[str] = []
    resolved: list[str] = []
    for slot_name, labels in slots:
        present = [label for label in labels if label in loaded]
        if present:
            resolved.append(f"{slot_name}={'+'.join(present)}")
        else:
            missing.append(f"{slot_name} ({' or '.join(labels)})")
    if not missing:
        return CheckResult(name, mode, Status.PASS,
                           f"resident agents loaded: {', '.join(resolved)}")
    return CheckResult(name, mode, Status.WARN,
                       f"resident agents not loaded: {', '.join(missing)}")


# Host binaries this deployment depends on that NO manifest covers.
#
# Dependabot watches pip, docker, github-actions and npm; constraints.txt
# governs the Python resolution; check_ci_python_matrix_sync.py holds the
# interpreter. None of them can see a Homebrew formula, because there is no
# file to read. That blind spot is not hypothetical: cloudflared sat on
# 2026.3.0 until 2026-09-13 -- six months stale, with a known 2026.3.x bug
# that scripts/ops/ipv6_loopback_proxy.py already carries a workaround for --
# and nothing reported it. check_ipv6_sidecar below even hardcodes a
# "cloudflared 2026.3+" assumption while checking only whether the sidecar is
# loaded, so the one check that named a version could not notice the version.
#
# Currency is advisory, so this WARNs and never FAILs: an outdated formula is
# a thing to schedule, not a broken deployment. Add a formula here when the
# deployment starts depending on it; there is no manifest to derive it from,
# which is the whole reason this check exists.
HOST_BINARIES: tuple[str, ...] = (
    "cloudflared",      # the tunnel that fronts /mcp for remote connectors
    "postgresql@17",    # primary store (CLAUDE.md Setup step 1)
    "redis",            # optional acceleration cache
    "ollama",           # the free/self-hosted inference default
)


def check_host_binary_currency() -> CheckResult:
    """Report Homebrew formulae this deployment depends on that are outdated.

    Reads `brew outdated --json=v2` rather than shelling per-formula so one
    subprocess answers for all of them. A formula that is not installed simply
    does not appear in the outdated set and is not reported -- this check
    answers "is what you have current", not "is everything installed", which
    is check_postgres_running's and check_redis_continuity's job.
    """
    name, mode = "host_binary_currency", "operator"

    brew = shutil.which("brew")
    if brew is None:
        return CheckResult(name, mode, Status.SKIP,
                           "brew not on PATH (non-Homebrew host); "
                           "host binaries are tracked manually here")

    # `outdated` is in Homebrew's own AUTO_UPDATE_COMMANDS list: unless we say
    # otherwise, brew's preflight silently runs `brew update --auto-update`
    # first, mutating the tap/API cache and hitting the network from what this
    # check advertises as a read-only diagnostic. Force the override into the
    # subprocess env ourselves rather than trust the caller's environment
    # already has it set the way we need.
    #
    # HOMEBREW_FORCE_API_AUTO_UPDATE is a separate escape hatch:
    # Homebrew::API.fetch_api_files! forces a formula/cask API refresh when
    # that variable is set, REGARDLESS of HOMEBREW_NO_AUTO_UPDATE. A caller or
    # launch environment carrying it would still make this check fetch and
    # rewrite API cache state, so it must be stripped from the copied
    # environment rather than merely overridden -- setting it to "0" or ""
    # does not un-set it for Homebrew's own `ENV.fetch(...)`-style checks.
    env = {**os.environ, "HOMEBREW_NO_AUTO_UPDATE": "1"}
    env.pop("HOMEBREW_FORCE_API_AUTO_UPDATE", None)
    try:
        proc = subprocess.run(
            [brew, "outdated", "--json=v2"],
            capture_output=True, text=True, timeout=60, env=env,
        )
    except subprocess.TimeoutExpired:
        return CheckResult(name, mode, Status.WARN,
                           "brew outdated timed out after 60s")
    except OSError as exc:
        return CheckResult(name, mode, Status.WARN, f"could not run brew outdated: {exc}")

    if proc.returncode != 0:
        return CheckResult(name, mode, Status.WARN,
                           f"brew outdated exited {proc.returncode}",
                           detail=proc.stderr.strip()[:400])
    try:
        payload = json.loads(proc.stdout or "{}")
    except (json.JSONDecodeError, ValueError, RecursionError):
        return CheckResult(name, mode, Status.WARN,
                           "brew outdated returned unparseable JSON")

    if not isinstance(payload, dict):
        return CheckResult(name, mode, Status.WARN,
                           "brew outdated returned an unexpected JSON shape "
                           "(top level is not an object)")
    _missing = object()
    formulae = payload.get("formulae", _missing)
    formulae = [] if formulae is _missing else formulae
    casks = payload.get("casks", _missing)
    casks = [] if casks is _missing else casks
    if (
        not isinstance(formulae, list)
        or not isinstance(casks, list)
        or not all(isinstance(e, dict) for e in (*formulae, *casks))
    ):
        return CheckResult(name, mode, Status.WARN,
                           "brew outdated returned an unexpected JSON shape")

    tracked = set(HOST_BINARIES)
    stale: list[str] = []
    for entry in (*formulae, *casks):
        entry_name = entry.get("name", "")
        if not isinstance(entry_name, str):
            return CheckResult(name, mode, Status.WARN,
                               "brew outdated returned an unexpected JSON shape")
        # brew reports taps as "org/tap/formula"; match the bare formula too.
        if entry_name not in tracked and entry_name.rpartition("/")[2] not in tracked:
            continue
        versions = entry.get("installed_versions", [])
        current_version = entry.get("current_version", "?")
        if (
            not isinstance(versions, list)
            or not all(isinstance(v, str) for v in versions)
            or not isinstance(current_version, str)
        ):
            return CheckResult(name, mode, Status.WARN,
                               "brew outdated returned an unexpected JSON shape")
        installed = ", ".join(versions) or "?"
        stale.append(f"{entry_name} {installed} -> {current_version}")

    if not stale:
        return CheckResult(name, mode, Status.PASS,
                           f"{len(tracked)} tracked host binaries current (or absent)")
    return CheckResult(name, mode, Status.WARN,
                       f"{len(stale)} tracked host binary/binaries outdated",
                       detail="; ".join(sorted(stale)))


def check_ipv6_sidecar(loaded: set[str]) -> CheckResult:
    name, mode = "ipv6_sidecar", "operator"
    label = "com.unitares.ipv6-loopback-proxy"
    if label in loaded:
        return CheckResult(name, mode, Status.PASS, f"{label} loaded")
    return CheckResult(name, mode, Status.SKIP,
                       f"{label} not loaded (only needed if cloudflared 2026.3+ is exposing /ws/eisv)")


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------


def _redact(db_url: str) -> str:
    if "@" in db_url:
        creds, _, rest = db_url.partition("@")
        scheme, _, _ = creds.partition("://")
        return f"{scheme}://***@{rest}"
    return db_url


def check_dockerfile_pinned_tags(repo_root: Path) -> CheckResult:
    """FAIL if any Dockerfile base image or compose `image:` uses a floating
    tag (`:latest`, or no tag at all).

    Why this is a gate: `apache/age:latest` silently floated PG17 -> PG18
    upstream and broke the documented `docker compose up && make demo`
    quickstart (pgvector compiled against the wrong PG headers, the PG18
    entrypoint rejected the old volume mount). Nothing caught it because the
    base image was unpinned and the quickstart was never built in CI. A pinned
    digest/tag turns "upstream moved under us" into an explicit, reviewable
    version bump (which Dependabot's docker ecosystem then proposes).

    A `:latest` literal or a tagless `FROM image` / `image: name` is a FAIL.
    Pinned tags (`:release_PG18_1.7.0`), digests (`@sha256:...`), and build
    references to other stages (`FROM builder`) are fine. Local build stage
    names declared earlier in the same file are not flagged.
    """
    name, mode = "dockerfile_pinned_tags", "local"

    # Dockerfiles anywhere + root compose files. Skip vendored/build trees.
    skip_parts = {"node_modules", "deps", "_build", ".git", ".venv", "venv"}
    targets: list[Path] = []
    for pat in ("**/Dockerfile", "**/Dockerfile.*"):
        targets += repo_root.glob(pat)
    for pat in ("docker-compose.yml", "docker-compose.yaml",
                "docker-compose.*.yml", "docker-compose.*.yaml"):
        targets += repo_root.glob(pat)
    targets = [p for p in sorted(set(targets))
               if not (skip_parts & set(p.parts))]

    def _is_floating(ref: str) -> bool:
        ref = ref.strip()
        if "@sha256:" in ref:           # digest-pinned
            return False
        # Strip a registry-host:port prefix so its colon isn't read as a tag.
        last = ref.rsplit("/", 1)[-1]
        if ":" not in last:             # no tag at all -> floats to :latest
            return True
        return last.rsplit(":", 1)[1] == "latest"

    offenders: list[str] = []
    for f in targets:
        try:
            lines = f.read_text(errors="replace").splitlines()
        except OSError:
            continue
        stage_names: set[str] = set()
        for i, raw in enumerate(lines, 1):
            line = raw.strip()
            if line.startswith("FROM "):
                parts = line[5:].split()
                if not parts:
                    continue
                image = parts[0]
                # `FROM x AS name` registers a local stage; later `FROM name`
                # referencing it is not an external image.
                if image in stage_names:
                    pass
                elif _is_floating(image):
                    offenders.append(f"{f.relative_to(repo_root)}:{i} FROM {image}")
                if len(parts) >= 3 and parts[1].upper() == "AS":
                    stage_names.add(parts[2])
            elif line.startswith("image:"):
                ref = line.split(":", 1)[1].strip().strip('"').strip("'")
                if ref and _is_floating(ref):
                    offenders.append(f"{f.relative_to(repo_root)}:{i} image: {ref}")

    if not targets:
        return CheckResult(name, mode, Status.SKIP, "no Dockerfiles or compose files found")
    if offenders:
        return CheckResult(
            name, mode, Status.FAIL,
            f"{len(offenders)} floating base image tag(s) — pin to a version or digest",
            detail="\n".join(offenders),
        )
    return CheckResult(name, mode, Status.PASS,
                       f"all base images pinned ({len(targets)} file(s) scanned)")


# --- generated-doc freshness: exit code is a verdict, a crash is not ---------
#
# A freshness check runs the doc's generator with `--check` and reads the exit
# code as a verdict:
#
#   0  fresh        the generator rendered the doc and it matched
#   1  stale        the generator rendered the doc and it did NOT match
#   2  cannot look  the generator declined: something it needs is absent
#
# Anything else is not a verdict — and neither is exit 1 carrying an interpreter
# traceback. Python exits 1 both on an unhandled exception and on a SyntaxError,
# so a generator that died before rendering anything is indistinguishable by
# return code alone from one that rendered and found drift. Calling that "the
# doc is stale" asserts something about the document that the run never
# established: nothing was compared, so nothing is known. It is the same
# conflation `check_tool_edge_index_fresh` already refuses for its own
# "cannot look" case ("cannot look" is not "looked and found drift").
#
# This has teeth past cosmetics. The `doctor` collector in
# scripts/ci/surface_findings.py turns every doctor FAIL into a high-severity,
# deduped `ci-finding` issue, so a crashed generator would put a false claim
# about the doc on the issue board and hold the fingerprint there until someone
# closed it by hand.
#
# Observed 2026-08-29: run under Python 3.11, scripts/dev/flag_catalog.py dies
# on a 3.12-only f-string, and the doctor reported "docs/FLAGS.md is stale".
_TRACEBACK_MARKER = "Traceback (most recent call last)"
_EXCEPTION_LINE_RE = re.compile(r"(?:\w+\.)*\w*(?:Error|Exception|Interrupt)\b.*:")


def _generator_crashed(stderr: str) -> bool:
    """True if `stderr` ends in an interpreter traceback rather than a verdict.

    Two shapes, because the two failures print differently: an unhandled
    exception carries the `Traceback` header, while a SyntaxError raised while
    *compiling* the generator prints only the offending line, a caret, and the
    exception line — no header, and nothing the generator itself could have
    caught, since it never began executing.

    Only the LAST non-empty line is matched against the exception pattern.
    A generator's own stale verdict is the last thing it prints, and
    tool_edge_index.py prints a diff of the drifted doc; matching anywhere in
    the stream would let a documented exception name inside that content read as
    a crash and downgrade a real drift verdict.
    """
    if _TRACEBACK_MARKER in stderr:
        return True
    lines = [ln for ln in stderr.splitlines() if ln.strip()]
    return bool(lines and _EXCEPTION_LINE_RE.match(lines[-1].strip()))


def _check_generated_doc_fresh(
    name: str,
    repo_root: Path,
    script_rel: str,
    doc_rel: str,
    cannot_look_message: str = "",
    refused_remedy: str = "",
) -> CheckResult:
    """Run a generator's `--check` and report its verdict under the contract above.

    `cannot_look_message` is the SKIP message for exit 2. A generator with no
    documented exit-2 path leaves it empty, and an exit 2 from it lands in the
    UNKNOWN branch rather than being read as a decision it never made.

    `refused_remedy` is the advice for exit 3, a generator that read its input
    and refused to publish it. That is still UNKNOWN, since nothing was
    compared, but the cause is named in the generator's output and is usually
    not the generator, so the generic "fix the generator" would misdirect.
    """
    mode = "local"
    script = repo_root / script_rel
    if not script.exists():
        return CheckResult(name, mode, Status.SKIP, f"{script.name} not present")
    proc = subprocess.run(
        [sys.executable, str(script), "--check"],
        cwd=str(repo_root), capture_output=True, text=True,
    )
    output = (proc.stderr or proc.stdout or "").strip()
    if proc.returncode == 0:
        return CheckResult(name, mode, Status.PASS, f"{doc_rel} is up to date")
    if proc.returncode == 2 and cannot_look_message:
        return CheckResult(name, mode, Status.SKIP, cannot_look_message, detail=output)
    if (proc.returncode == 3 and refused_remedy
            and not _generator_crashed(proc.stderr or "")):
        return CheckResult(
            name, mode, Status.WARN,
            f"{doc_rel} freshness UNKNOWN — {script.name} refused to publish",
            detail=f"{output}\n  -> exited 3 without comparing {doc_rel}; {refused_remedy}",
        )
    if proc.returncode != 1 or _generator_crashed(proc.stderr or ""):
        return CheckResult(
            name, mode, Status.WARN,
            f"{doc_rel} freshness UNKNOWN — {script.name} never reached a verdict",
            detail=(f"{output}\n  -> exited {proc.returncode} without comparing "
                    f"{doc_rel}; fix the generator, then re-run the doctor"),
        )
    return CheckResult(
        name, mode, Status.FAIL, f"{doc_rel} is stale",
        detail=f"{output}  -> run: python3 {script_rel}",
    )


def check_flags_catalog_fresh(repo_root: Path) -> CheckResult:
    """FAIL if docs/FLAGS.md is out of date vs the source flags; WARN if unknown.

    docs/FLAGS.md is generated by scripts/dev/flag_catalog.py from supported
    UNITARES_*/GOVERNANCE_* Python env-read forms in its bounded scan roots. A
    supported read added or removed without regenerating leaves the catalog
    silently wrong — the exact discoverability rot the catalog exists to prevent.
    Re-run the generator to refresh, then commit.

    The generator has no "cannot look" exit: it is stdlib-only and scans the
    tree with `ast`, so there is no prerequisite it can find missing. A nonzero
    exit that is not a drift verdict is therefore a crash, and reports UNKNOWN.
    """
    return _check_generated_doc_fresh(
        "flags_catalog_fresh", repo_root,
        "scripts/dev/flag_catalog.py", "docs/FLAGS.md",
    )


def check_tool_edge_index_fresh(repo_root: Path) -> CheckResult:
    """FAIL if docs/dev/TOOL_EDGE_INDEX.md has drifted from the live registries.

    The index resolves every tool -> handler -> action delegate -> params schema
    edge by importing the handler package, because none of those edges are
    written down anywhere statically (decorator registration, router closures, a
    string list of schema modules). A tool, action, or alias added without
    regenerating leaves the only readable map of dispatch silently wrong.

    SKIPs on exit 2 — the generator needs the handler package and the
    production registrar importable (requirements/full.txt; a core-only install
    lacks the registrar's `prometheus_client`, and until 2026-09-11 the
    generator folded that into a false stale verdict — tool-surface audit
    2026-09-12, F3). "Cannot look" is not "looked and found drift", and this
    check must stay honest on a pre-install tree like the rest of the doctor.
    A crash reports UNKNOWN rather than drift, per the contract above: the
    import this generator needs can fail in ways it does not catch, so exit 1
    from it is not automatically a verdict either.
    """
    return _check_generated_doc_fresh(
        "tool_edge_index_fresh", repo_root,
        "scripts/dev/tool_edge_index.py", "docs/dev/TOOL_EDGE_INDEX.md",
        # Covers BOTH exit-2 causes. Naming only the dependency one would
        # assert "not installed" about a machine whose real problem is an
        # unimportable handler package; the detail line carries which it was.
        cannot_look_message=(
            "generator could not look — missing dependency "
            "(requirements/full.txt) or unimportable handler package"
        ),
    )


def check_tool_reference_fresh(repo_root: Path) -> CheckResult:
    """FAIL if docs/dev/TOOL_REFERENCE.md has drifted from the live registries.

    The reference states every registered tool's identity class, its timeout
    and a ceiling on each action's, the names that still reach it, and the
    description describe_tool serves, all read from the registries after
    import. A tool, timeout, alias or description changed without regenerating
    leaves the reference describing a surface that no longer exists.

    Same exit contract as the tool edge index, whose registry loader it shares:
    exit 2 means the generator could not look and SKIPs, and a crash reports
    UNKNOWN rather than drift. So does its exit 3, a registry it read but
    refused to publish (a handler module that did not import, a router action
    table it could not read, or no first-party tool): nothing was compared, so
    calling the committed reference stale would be a claim the run never
    established.
    """
    return _check_generated_doc_fresh(
        "tool_reference_fresh", repo_root,
        "scripts/diagnostics/generate_tool_docs.py", "docs/dev/TOOL_REFERENCE.md",
        cannot_look_message=(
            "generator could not look — missing dependency "
            "(requirements/full.txt) or unimportable handler package"
        ),
        refused_remedy=(
            "fix the cause it names (usually a handler module that does not "
            "import), then re-run the doctor"
        ),
    )


def check_class_anchors_fresh(repo_root: Path) -> CheckResult:
    """WARN if the per-class anchors have gone stale, or if the two tables desync.

    `DELTA_NORM_MAX_BY_CLASS` and `HEALTHY_OPERATING_POINT_BY_CLASS`
    (config/governance_config.py) are ONE artifact, not two. A single
    `scripts/calibrate_class_conditional.py` run computes one `measured_on` and
    renders both tables from it, so a date read off the first is the date of the
    pair. Only the first carries `ScaleConstant` metadata — the second is a bare
    `Dict[str, Tuple[float, float, float]]` with nowhere to put a date — which is
    why this check reads dates from `DELTA_NORM_MAX_BY_CLASS` and asserts key
    parity rather than reading each table separately.

    That parity assertion is the load-bearing part. Before 2026-08-19 this check
    iterated `DELTA_NORM_MAX_BY_CLASS` alone and said nothing about the other
    table, while its docstring claimed to cover both. That mattered because the
    two feed different-liveness paths:

      DELTA_NORM_MAX_BY_CLASS      -> _compute_manifold denominator
                                      (grounding; shadow unless
                                       UNITARES_GROUNDING_APPLY is on)
      HEALTHY_OPERATING_POINT_BY_CLASS -> healthy_S -> get_s_setpoint
                                      (LIVE: UNITARES_S_SETPOINT defaults ON)

    i.e. the table that was checked is the shadow one, and the table that was not
    is the live one. If the key sets ever diverge, the co-generation invariant
    this check relies on is broken and the dates stop describing the live table —
    so divergence is reported rather than assumed away.

    WARN, never FAIL: staleness degrades a signal, it does not break the build.
    Keys on the OLDEST measured class, so a fresh refresh of one class cannot
    mask a stale neighbour (the Lumen 2026-06 case, where a stale anchor pinned
    manifold coherence at 0 on every check-in).

    Remediation is deliberately NOT a bare command. The generator is monolithic
    (no per-class selector), so refreshing one stale class recomputes every class
    in the window, and any class falling under `--n-min` is emitted as a comment
    rather than a value — which REMOVES it and routes its agents to the
    `DELTA_NORM_MAX_DEFAULT` / `HEALTHY_OPERATING_POINT_DEFAULT` placeholders.
    For `default` (N=16 in the 2026-06-27 window, against `--n-min 30`) that
    makes "refresh" a deletion. Whether a re-fit is authorised at all is a
    governance question, not a doctor question: see
    docs/ontology/eisv-proprioception-contract.md.
    """
    name, mode = "class_anchors_fresh", "local"
    stale_days = 90
    try:
        if str(repo_root) not in sys.path:
            sys.path.insert(0, str(repo_root))
        from config.governance_config import (
            DELTA_NORM_MAX_BY_CLASS,
            HEALTHY_OPERATING_POINT_BY_CLASS,
        )
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc)

        # Co-generation invariant. If these diverge, the dates below no longer
        # describe HEALTHY_OPERATING_POINT_BY_CLASS and this check would be
        # silently reporting on only half of what it claims to cover.
        delta_keys = set(DELTA_NORM_MAX_BY_CLASS)
        healthy_keys = set(HEALTHY_OPERATING_POINT_BY_CLASS)
        if delta_keys != healthy_keys:
            only_delta = sorted(delta_keys - healthy_keys)
            only_healthy = sorted(healthy_keys - delta_keys)
            return CheckResult(
                name, mode, Status.WARN,
                "class anchor tables have diverged — dates no longer describe both",
                detail=(f"only in DELTA_NORM_MAX: {only_delta or 'none'}; "
                        f"only in HEALTHY_OPERATING_POINT: {only_healthy or 'none'}. "
                        "They are co-generated by one calibrate_class_conditional.py "
                        "run; a divergence means one was hand-edited."),
            )

        # Per-class, measured-only: an alias (provenance!='measured') is
        # deliberately not a measurement, so it never counts as stale.
        stale = []
        future = []
        undated = []
        for cls, sc in DELTA_NORM_MAX_BY_CLASS.items():
            if getattr(sc, "provenance", None) != "measured":
                continue
            mo = getattr(sc, "measured_on", None)
            if not mo:
                undated.append(cls)
                continue
            try:
                age = (now - datetime.strptime(mo, "%Y-%m-%d").replace(tzinfo=timezone.utc)).days
            except ValueError:
                # A measured constant whose date cannot be parsed is not "fine";
                # it is unverifiable. Surfaced rather than skipped.
                undated.append(cls)
                continue
            if age < 0:
                # Future-dated: a typo or clock skew. Without this branch the
                # entry passes the `age > stale_days` test forever, and reads as
                # indistinguishable from genuinely fresh.
                future.append((cls, age))
                continue
            if age > stale_days:
                stale.append((cls, age))

        problems = []
        if future:
            problems.append("future-dated: " + ", ".join(f"{c}({a}d)" for c, a in future))
        if undated:
            problems.append("measured but undated/unparseable: " + ", ".join(undated))
        if stale:
            stale.sort(key=lambda x: -x[1])
            problems.append("stale: " + ", ".join(f"{c}({a}d)" for c, a in stale))

        if not problems:
            return CheckResult(name, mode, Status.PASS,
                               f"all measured class anchors within {stale_days}d "
                               f"(both tables, {len(delta_keys)} classes)")

        if stale:
            worst = stale[0]
            summary = (f"{len(stale)} class anchor(s) stale "
                       f"(oldest {worst[0]} {worst[1]}d > {stale_days}d)")
        elif future:
            summary = f"{len(future)} class anchor(s) future-dated (clock skew or typo)"
        else:
            summary = f"{len(undated)} measured class anchor(s) carry no usable date"

        return CheckResult(
            name, mode, Status.WARN, summary,
            detail=("; ".join(problems)
                    + "  -> a refresh (scripts/calibrate_class_conditional.py) has no "
                      "per-class selector: it regenerates EVERY class in the window and "
                      "emits any class below --n-min as a comment, removing it. For "
                      "`default` (N=16 < 30) that is a deletion, not a refresh. Whether "
                      "a re-fit is authorised is a governance question: "
                      "docs/ontology/eisv-proprioception-contract.md"),
        )
    except Exception as e:
        return CheckResult(name, mode, Status.SKIP, f"anchor freshness check skipped: {e}")


# ---------------------------------------------------------------------------
# Telemetry-liveness checks (operator mode)
#
# Four incidents share one failure class: a telemetry channel that stops
# meaning anything without announcing it. tool_usage.success hardcoded true
# across 3.12M rows (2026-05); grounding enrichment silently no-op'd by
# pipeline ordering for weeks (2026-06); the 06-13 validation oneshot
# reporting 0.000 in every cohort because its join spanned disjoint identity
# namespaces; the Jul-09 broker cutover leaving Lumen governance-dark 10.5h.
# Each check below encodes one fingerprint: "this stream was alive, and now
# it is silent (or flat)". WARN, not FAIL — a dead sensor degrades evidence,
# it doesn't break the install.
# ---------------------------------------------------------------------------


def _psql_row(db_url: str, sql: str, timeout: int = 20) -> list[str] | None:
    """Run a single-row query via psql; return |-split fields or None on any error."""
    if shutil.which("psql") is None:
        return None
    proc = subprocess.run(
        ["psql", db_url, "-Atqc", sql],
        capture_output=True, text=True, timeout=timeout,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    return proc.stdout.strip().splitlines()[0].split("|")


def check_failure_label_live(db_url: str) -> CheckResult:
    """WARN if tool telemetry flows at volume but records zero failures.

    audit.tool_usage.success is the one EISV-blind external outcome label the
    schema holds. It sat hardcoded-true across 3.12M rows until 2026-05-30
    (PR #543) — making every discrimination test structurally impossible. A
    week of real traffic with 0 failures means the classifier regressed to
    that state, not that nothing failed.
    """
    name, mode = "failure_label_live", "operator"
    # Forwarded lease.* rows carry a hardcoded success=true from the BEAM
    # outbox forwarder — structurally incapable of failing, so they can
    # neither evidence a live classifier nor trip it. Counted here they
    # inflate the denominator, and in a partial outage (instrumented traffic
    # dead, forwarder still projecting) heartbeat volume alone clears the
    # 10k floor and fires this WARN on rows that cannot be false.
    row = _psql_row(db_url, (
        "SELECT count(*), count(*) FILTER (WHERE success = false) "
        "FROM audit.tool_usage WHERE ts > now() - interval '7 days' "
        "AND tool_name NOT LIKE 'lease.%'"
    ))
    if row is None:
        return CheckResult(name, mode, Status.SKIP, "audit.tool_usage not queryable")
    calls, failures = int(row[0]), int(row[1])
    if calls == 0:
        return CheckResult(name, mode, Status.SKIP, "no tool telemetry in 7d (fresh install?)")
    if calls >= 10_000 and failures == 0:
        return CheckResult(
            name, mode, Status.WARN,
            f"0 failures across {calls} tool calls in 7d — failure classifier "
            "looks dead (hardcoded-true regression)",
            detail="see src/services/tool_usage_recorder.py classify_tool_result()",
        )
    return CheckResult(name, mode, Status.PASS,
                       f"{failures} failures / {calls} calls in 7d")


def check_checkin_stream_live(db_url: str) -> CheckResult:
    """WARN if the fleet-wide governance check-in stream has gone silent.

    Residents check in on minutes-to-30min cadences, so hours of zero
    process_agent_update/sync_state across the whole fleet is a transport or
    broker outage (Jul-09 Elixir-cutover class: Lumen governance-dark 10.5h
    while everything else looked healthy), not a quiet fleet.
    """
    name, mode = "checkin_stream_live", "operator"
    row = _psql_row(db_url, (
        "SELECT count(*) FILTER (WHERE ts > now() - interval '6 hours'), count(*) "
        "FROM audit.tool_usage "
        "WHERE tool_name IN ('process_agent_update', 'sync_state') "
        "AND ts > now() - interval '7 days'"
    ))
    if row is None:
        return CheckResult(name, mode, Status.SKIP, "audit.tool_usage not queryable")
    recent, week = int(row[0]), int(row[1])
    if week == 0:
        return CheckResult(name, mode, Status.SKIP, "no check-in history in 7d")
    if recent == 0:
        return CheckResult(
            name, mode, Status.WARN,
            f"0 check-ins in 6h (vs {week} over 7d) — fleet governance-dark; "
            "check broker/transport before anything else",
        )
    return CheckResult(name, mode, Status.PASS, f"{recent} check-ins in last 6h")


RESIDENT_MIN_CHECKINS = 20    # below this there is no cadence to be silent against
RESIDENT_MIN_ACTIVE_DAYS = 3  # a burst over one or two days is a task, not a resident
# ⛔Distinct calendar dates are NOT a duration, and counting them in UTC
# inflates evening work by one. Measured 2026-08-23: `opus_1a0de9ed`
# (purpose='deployment', 36 check-ins) worked the afternoon of Aug 20 and the
# evening of Aug 21 — TWO days — but Denver evening is next-day UTC, so it
# registered THREE UTC dates (08-20/21/22), cleared RESIDENT_MIN_ACTIVE_DAYS by
# exactly one, and was scored as a resident. It then warned forever, since a
# finished agent's last_seen only recedes: precisely the permanent-false-warning
# class the day threshold exists to prevent.
#
# Span is the timezone-independent form of the same intent. Measured the same
# day, the separation is far wider than the day count's: that task agent spanned
# 1.32 days while every real resident spanned 6.98-7.00. ⛔Both conditions are
# kept — days alone admits a long-running burst, span alone admits an agent that
# checked in twice a week apart.
RESIDENT_MIN_ACTIVE_SPAN_DAYS = 3


def _host_awake_s() -> float | None:
    """Seconds since this host last woke from sleep, None when unknowable.

    Central Postgres runs on this host, so while it sleeps NO agent can check
    in — every resident's ``last_seen`` recedes together, and the doctor jobs
    themselves coalesce and fire minutes after wake, sampling exactly the
    post-wake worst case. Silence that accrued during host sleep is therefore
    not attributable to any agent. macOS only (``kern.waketime``); any parse
    failure returns None so the caller fails open toward judging real silence.
    """
    out = _run_sysctl_waketime()
    m = re.search(r"sec\s*=\s*(\d+)", out)
    if not m:
        return None
    wake = float(m.group(1))
    if wake <= 0:
        return None
    return max(0.0, time.time() - wake)


def _run_sysctl_waketime() -> str:
    """Isolated for tests; returns raw ``sysctl -n kern.waketime`` output.

    Caveat measured 2026-08-05: DarkWakes bump ``kern.waketime`` too, so on a
    lid-closed TCPKeepAlive-churn night the derived awake time UNDER-counts.
    The error direction is safe for the clamp below (extra suppression while
    the host is not meaningfully serving), but it means the clamp re-arms
    from the most recent wake of any kind, not the last full wake.
    """
    if shutil.which("sysctl") is None:
        return ""
    try:
        proc = subprocess.run(
            ["sysctl", "-n", "kern.waketime"],
            capture_output=True, text=True, timeout=5,
        )
    except (subprocess.SubprocessError, OSError):
        return ""
    return proc.stdout if proc.returncode == 0 else ""


def _db_is_local(db_url: str) -> bool:
    """True only when the DB host is demonstrably this machine.

    The awake-time clamp's whole premise is "the DB slept when this host
    slept". A doctor run from a just-woken laptop against a remote always-on
    Postgres would cap every resident's silence at the laptop's awake seconds
    — masking real outages on infrastructure that never slept — so the clamp
    must apply ONLY to a co-located DB and fail toward wall-clock silence
    everywhere else.
    """
    try:
        host = urllib.parse.urlsplit(db_url).hostname
    except ValueError:
        return False
    return host in (None, "", "localhost", "127.0.0.1", "::1")


def _event_driven_labels(timeout: float = 3.0) -> set[str]:
    """Resident labels the SERVER reports as event-driven.

    Asked of the server rather than decided here, because the disagreement is
    the defect: on 2026-08-15 `/v1/residents` reported Watcher healthy at 110s
    silence against a 48h threshold while this check warned it had been silent
    98min. Two surfaces answering "is this agent inactive?" about the same
    agent at the same instant, differently. Reading the answer from the one
    that owns the concept makes them structurally unable to diverge.

    Two rejected alternatives, both of which look right and are not:

    * A hardcoded event-driven roster — this check's own docstring argues at
      length against rosters, because they go stale silently. That argument
      does not stop applying just because the roster would be short.
    * Importing ``src.resident_progress.registry.is_event_driven_label`` —
      it resolves against a manifest named by
      ``UNITARES_RESIDENT_PROGRESS_MANIFEST``, and the doctor plists set only
      ``PATH``. The import would return False for every label and the
      exemption would be permanently, invisibly inert: a fix that reads as
      correct in review and does nothing in production.

    Fails OPEN — an empty set means every resident is judged, exactly as
    before. A doctor that goes quiet because the server it monitors is
    unreachable would be the worst possible failure mode for this check.
    """
    try:
        with urllib.request.urlopen(HTTP_RESIDENTS_URL, timeout=timeout) as resp:
            if resp.status != 200:
                return set()
            payload = json.loads(resp.read().decode("utf-8"))
    except Exception:  # noqa: BLE001 — availability of the exemption is optional
        return set()
    residents = payload.get("residents")
    if not isinstance(residents, list):
        return set()
    return {
        str(r.get("label"))
        for r in residents
        if isinstance(r, dict) and r.get("event_driven") is True and r.get("label")
    }


def _sql_string_list(values: set[str]) -> str:
    """Render labels as a SQL literal list. Labels arrive over HTTP, so quote."""
    return ", ".join("'" + v.replace("'", "''") + "'" for v in sorted(values))


def check_resident_checkin_stale(db_url: str) -> CheckResult:
    """WARN if an INDIVIDUAL agent has gone silent, against its OWN cadence.

    ``checkin_stream_live`` above is fleet-aggregate and only fires at exactly
    zero, so a single dead resident hides behind its healthy peers — which is
    precisely what happened on 2026-07-29: Sentinel stopped checking in for
    24h (lease-blocked upstream of GovernanceCheckin) while four other
    residents checked in every few minutes and every aggregate read PASS.

    Each agent is scored against a baseline derived from its own history
    rather than a fleet-wide cadence constant: hardcoded per-agent intervals
    go stale silently, and judging an agent against its own normal is the
    same posture the behavioral path takes. 6x an agent's own median gap is
    deliberately loose — a check that cries wolf gets ignored, and the failure
    mode being caught here is "stopped", not "a bit late". The 30-minute floor
    keeps fast residents from tripping on a single slow cycle.

    Ephemeral harness sessions are excluded structurally rather than by a
    hardcoded roster (rosters go stale silently — see the class-anchor
    calibration gap): a session identity carries a ``#`` fragment marker or a
    harness prefix, while residents are bare names. A finished session is
    *supposed* to stop, so scoring it here would generate exactly the
    permanent-warning noise that trains an operator to ignore the check.

    That marker test is necessary but not sufficient, and the gap it left is
    the reason for ``RESIDENT_MIN_ACTIVE_DAYS``: a **bare-named** task agent
    passes all three markers, and ``RESIDENT_MIN_CHECKINS`` alone does not
    exclude it because a short burst easily clears 20. Once scored it can never
    recover — a finished agent's ``last_seen`` only recedes, so ``silent_s``
    grows without bound and the test can never return to PASS. It ages out only
    when the 7-day window drops it, and the next named task agent recreates it.
    Measured 2026-08-02: ``SchmidtPacketAudit`` (32 check-ins, 1 active day) and
    ``fable-lease-triage`` (33 check-ins, 2 active days) were both permanently
    WARN while all five real residents read healthy — every warning the check
    emitted was false.

    Requiring activity on several distinct days is the same fix
    ``finding_producer_live`` already applies via ``PRODUCER_MIN_ACTIVE_DAYS``,
    for the same reason: a burst yields a tiny median gap, so the burst
    masquerades as high cadence and its perfectly healthy silence reads as
    death. Measured margin on the same day: task agents 1-2 active days, real
    residents 5-8 — the threshold sits in an empty band with no overlap.

    The cost is a stated warm-up: a genuinely new resident is unjudged for its
    first ``RESIDENT_MIN_ACTIVE_DAYS`` days. That is a bounded blind spot at the
    start of an agent's life, and it is preferable to an unbounded stream of
    false positives on the one check that exists because a real resident outage
    hid behind healthy peers.

    The threshold is the agent's own IDLE ENVELOPE, not just a multiple of its
    median: ``greatest(6 x median, 2 x p95, 30min)``. A hook-fired resident's
    cadence tracks operator activity, so its gap distribution is bimodal —
    measured on Watcher 2026-08-05 (635 check-ins/7d): p50=3.4min from editing
    bursts but p90=40min, p95=80min, max=256min from routine idle evenings. A
    median-only threshold (30min here) sits at ~p87 of that agent's NORMAL
    distribution, so every quiet evening warned: five times over 08-03..08-05,
    silent 50-115min, while Watcher's log showed clean check-ins and zero
    errors — it was not failing, it was not being invoked. 2 x p95 (~160min)
    suppresses all five from the agent's own history, no roster; for timer
    residents p95 ~ median so nothing changes, and the motivating incident
    (Sentinel silent 24h on 2026-07-29) still fires with a 9x margin even
    against Watcher's wide envelope — against Sentinel's OWN envelope
    (~36min) the margin is ~40x.

    Silence is also clamped to time since the HOST last woke — applied only
    when the DB is co-located (``_db_is_local``): central Postgres lives on
    this machine, so during host sleep no resident can check in and the
    interval-coalesced doctor fires minutes after wake — sampling the
    post-wake worst case. Two of the five Watcher warnings were mostly
    host-sleep (107 of 115 and 38 of 50 silent minutes asleep), and the same
    runs flagged Lumen and Steward as 94-163min silent for the sole reason
    that the laptop lid was closed. On hosts without ``kern.waketime`` (or
    with a remote DB) the clamp fails open to judging wall-clock silence.

    Stated mechanism, so nobody re-derives it optimistically: the clamp
    RE-ARMS FROM ZERO at each wake (including DarkWakes) — it does not
    accumulate awake time across sleep cycles. A dead resident is therefore
    caught on the first awake stretch longer than its envelope (30-160min
    across today's fleet — any normal working session), and until such a
    stretch occurs detection is deferred, not lost. The p95 term and the
    clamp are COMPLEMENTARY, both needed: the five 50-115min warnings fall
    inside 2 x p95 alone, but Watcher's raw 7d envelope also contains
    168-256min gaps which are all sleep-attributable — on a fully-awake day
    a genuine >160min Watcher idle would still warn until its own p95
    adapts, and the clamp is what absorbs the sleep-era tail meanwhile.
    """
    name, mode = "resident_checkin_stale", "operator"
    awake_s = _host_awake_s() if _db_is_local(db_url) else None
    # An event-driven resident has no cadence to be stale against: it fires on
    # external triggers, so silence measures operator activity, not health.
    # Worse, its envelope is self-referential -- a busy session compresses its
    # own median/p95, TIGHTENING the threshold until an ordinary quiet stretch
    # trips it. Measured on Watcher: p95 80min (2026-08-05, per the envelope
    # rationale above) -> 28min (2026-08-15), so 2 x p95 fell 160min -> 56min
    # and routine 98min gaps began warning. The envelope fix narrowed this
    # class; it cannot close it, because the premise it rests on does not hold
    # for a producer with no cadence of its own.
    exempt = _event_driven_labels()
    exempt_clause = (
        f" AND label NOT IN ({_sql_string_list(exempt)})" if exempt else ""
    )
    attributable_silence = (
        f"least(EXTRACT(epoch FROM (now() - last_seen)), {awake_s:.0f})"
        if awake_s is not None
        else "EXTRACT(epoch FROM (now() - last_seen))"
    )
    row = _psql_row(db_url, (
        "WITH gaps AS ("
        "  SELECT a.label, s.recorded_at,"
        "         s.recorded_at - lag(s.recorded_at) OVER "
        "           (PARTITION BY a.label ORDER BY s.recorded_at) AS gap"
        "  FROM core.identities i"
        "  JOIN core.agent_state s ON s.identity_id = i.identity_id"
        "  JOIN core.agents a ON a.id = i.agent_id"
        "  WHERE s.synthetic IS NOT TRUE AND a.label IS NOT NULL"
        "    AND a.label NOT LIKE '%#%'"
        "    AND a.label NOT ILIKE 'claude%' AND a.label NOT ILIKE 'codex%'"
        "    AND s.recorded_at > now() - interval '7 days'), "
        "stats AS ("
        # ⛔Aggregate over ALL rows; restrict only the percentiles to non-null
        # gaps. `lag()` leaves each label's FIRST row with gap IS NULL, so the
        # old `WHERE gap IS NOT NULL` on the whole CTE dropped it from every
        # aggregate — count(*), the day count, and (once added) min(). The span
        # measured was second-check-in→last, understating the real window by
        # one gap and making the gate quietly stricter than documented.
        # Measured 2026-08-23: Vigil 6.9598 as-coded vs 6.9811 true. Small
        # today, wrong in principle, and it biases the one direction that
        # matters — toward dropping a real resident from tracking, whose outage
        # then goes undetected.
        "  SELECT label, count(*) AS n, max(recorded_at) AS last_seen,"
        "         percentile_cont(0.5) WITHIN GROUP "
        "           (ORDER BY EXTRACT(epoch FROM gap)) "
        "           FILTER (WHERE gap IS NOT NULL) AS med_gap,"
        "         percentile_cont(0.95) WITHIN GROUP "
        "           (ORDER BY EXTRACT(epoch FROM gap)) "
        "           FILTER (WHERE gap IS NOT NULL) AS p95_gap"
        "  FROM gaps"
        "  GROUP BY label"
        f"  HAVING count(*) >= {RESIDENT_MIN_CHECKINS}"
        "     AND count(DISTINCT (recorded_at AT TIME ZONE 'UTC')::date) "
        f"         >= {RESIDENT_MIN_ACTIVE_DAYS}"
        "     AND max(recorded_at) - min(recorded_at) "
        f"         >= interval '{RESIDENT_MIN_ACTIVE_SPAN_DAYS} days'), "
        "stale AS ("
        "  SELECT label, med_gap, p95_gap,"
        "         EXTRACT(epoch FROM (now() - last_seen)) AS silent_s,"
        f"         {attributable_silence} AS attr_s"
        "  FROM stats"
        f"  WHERE {attributable_silence} "
        "        > greatest(med_gap * 6, p95_gap * 2, 1800)"
        f"{exempt_clause}) "
        "SELECT (SELECT count(*) FROM stats), (SELECT count(*) FROM stale), "
        "       coalesce((SELECT string_agg("
        "         label || ' silent ' || round(silent_s/60.0) || 'min "
        "(attributable ' || round(attr_s/60.0) || 'min, own median ' "
        "|| round(med_gap/60.0) || 'min, p95 ' "
        "|| round(p95_gap/60.0) || 'min)', '; ' "
        "         ORDER BY silent_s DESC) FROM stale), '')"
    ))
    if row is None:
        return CheckResult(name, mode, Status.SKIP, "core.agent_state not queryable")
    tracked, stale, detail = int(row[0]), int(row[1]), row[2]
    exempt_note = (
        f" ({len(exempt)} event-driven, exempt: {', '.join(sorted(exempt))})"
        if exempt else ""
    )
    if tracked == 0:
        return CheckResult(
            name, mode, Status.SKIP,
            f"no agent has {RESIDENT_MIN_CHECKINS}+ check-ins across "
            f"{RESIDENT_MIN_ACTIVE_DAYS}+ distinct days spanning "
            f"{RESIDENT_MIN_ACTIVE_SPAN_DAYS}+ days in 7d (fresh install?)")
    if stale:
        return CheckResult(
            name, mode, Status.WARN,
            f"{stale} of {tracked} residents silent past their own idle "
            f"envelope: {detail}{exempt_note}",
            detail="a live PID proves nothing — check the agent's log for an "
                   "upstream gate (see immortal_lease) before assuming a crash",
        )
    return CheckResult(
        name, mode, Status.PASS,
        f"{tracked} residents all within their own idle envelope{exempt_note}")


def check_immortal_lease(db_url: str) -> CheckResult:
    """WARN on live leases renewed far past any sane TTL — the orphan signature.

    An acquire that succeeds server-side but misses the client's
    ``lease_plane_timeout_ms`` leaves the client without a ``lease_id``, so it
    can never release. The lease-plane-side holder then auto-renews every
    TTL/3 forever with ``holder_pid`` NULL, and ``Reaper.perform`` only sweeps
    leases whose ``expires_at`` is already past — which never happens. The TTL
    becomes decorative and the lease is immortal, silently blocking every
    later acquire on that surface (2026-07-29: Sentinel's check-in emitter,
    291 consecutive skipped ticks, nothing escalated).

    Detection is span-based rather than holder-based because the orphan's
    tell is that ``expires_at - acquired_at`` keeps growing past the TTL it
    was granted with, while a healthy lease's span stays at its TTL. The
    35-minute threshold sits above the longest legitimate TTL in use (the
    30-minute dispatch surface) so a normal long-lived lease does not trip it.

    Span alone is NOT sufficient: the router routes every ``resident:/``
    acquire onto the local_beam auto-renew path regardless of the client's
    requested holder_kind (``http_router.ex acquire_for_surface`` — residents
    rely on server-side auto-renew for continuity), so a HEALTHY resident
    presence lease also grows span >> TTL for the gov-mcp process's lifetime.
    Across 2026-07-31/08-01 ``resident:/steward`` — actively client-renewed
    every sync cycle — was flagged by this check and force-released SEVEN
    times; at every kill the client had renewed 0.1-3.9 minutes earlier.
    Each release was followed by a next-cycle re-acquire and a re-flag ~35
    minutes later (the false-positive kill loop this exclusion closes).

    The discriminator is client contact: resident client renews carry a
    substrate observation, so they refresh ``substrate_state_observed_at``;
    the plane-side auto-renew never touches it. A lease whose observation
    timestamp is fresh has a live renewer and is excluded. True orphans
    (never any substrate payload, or the client died) have it NULL or stale
    and still warn — verified against the 2026-08-01 incident set: the
    genuinely stranded ``resident:/ship_sh_claude/adjudication-evidence`` and
    ``resident:/sentinel_cycle`` leases carry NULL, live steward carried a
    seconds-old timestamp.

    ``remote_heartbeat`` holders are excluded outright: that path has no
    plane-side renew timer, only a TTL row the client must heartbeat before
    ``expires_at`` or the Reaper ends it (``reaped_remote_ttl``), so it cannot
    produce this orphan. Their span grows past 35 minutes only while a live
    client keeps renewing, and ``agent:/`` presence renews carry no substrate
    observation, so without the exclusion every long-running agent presence
    lease warned (2026-12-19: Sentinel's ``agent:/f92dcea8-…``, renewed by its
    client every ~300 s, flagged on every doctor run).
    """
    name, mode = "immortal_lease", "operator"
    row = _psql_row(db_url, (
        "SELECT count(*), coalesce(string_agg(DISTINCT surface_id, ', '), '') "
        "FROM lease_plane.surface_leases "
        "WHERE released_at IS NULL AND expires_at > now() "
        "AND holder_kind IS DISTINCT FROM 'remote_heartbeat' "
        "AND (expires_at - acquired_at) > interval '35 minutes' "
        "AND (substrate_state_observed_at IS NULL "
        "     OR substrate_state_observed_at < now() - interval '35 minutes')"
    ))
    if row is None:
        return CheckResult(name, mode, Status.SKIP,
                           "lease_plane.surface_leases not queryable "
                           "(lease plane not installed?)")
    count, surfaces = int(row[0]), row[1]
    if count:
        return CheckResult(
            name, mode, Status.WARN,
            f"{count} lease(s) renewed past any sane TTL with no recent "
            f"client contact: {surfaces}",
            detail="confirm the holder is really gone before acting — a fresh "
                   "substrate_state_observed_at or renew events off the TTL/3 "
                   "grid mean a LIVE client (do NOT release); only then "
                   "force-release via POST /v1/lease/force-release on the "
                   "lease plane (LEASE_FORCE_RELEASE_TOKEN, a separate "
                   "per-path token) — releasing kills the renew timer and the "
                   "next tick acquires cleanly",
        )
    return CheckResult(name, mode, Status.PASS, "no immortal leases")


def check_grounding_stage_live(db_url: str) -> CheckResult:
    """WARN if grounding shadow events were flowing and have stopped.

    The grounding enrichment ran as a silent no-op for weeks in 2026-06
    because it executed after persist/response-build — no error, no signal
    (PR #1095). With UNITARES_GROUNDING_SHADOW on, every check-in emits a
    grounding_shadow audit event; a stream that was alive over the week but
    empty for a day means the stage detached again.
    """
    name, mode = "grounding_stage_live", "operator"
    row = _psql_row(db_url, (
        "SELECT count(*) FILTER (WHERE ts > now() - interval '24 hours'), count(*) "
        "FROM audit.events WHERE event_type = 'grounding_shadow' "
        "AND ts > now() - interval '7 days'"
    ))
    if row is None:
        return CheckResult(name, mode, Status.SKIP, "audit.events not queryable")
    day, week = int(row[0]), int(row[1])
    if week == 0:
        return CheckResult(name, mode, Status.SKIP,
                           "no grounding_shadow events in 7d (shadow flag off?)")
    if day == 0:
        return CheckResult(
            name, mode, Status.WARN,
            f"grounding_shadow went silent (0 in 24h vs {week} over 7d) — "
            "enrichment stage likely detached from the check-in pipeline again",
        )
    return CheckResult(name, mode, Status.PASS,
                       f"{day} grounding_shadow events in 24h")


def check_verification_floor_shadow_recorded(db_url: str) -> CheckResult:
    """WARN if check-ins are flowing but the verification-floor shadow is not recorded.

    ``GOVERNANCE_VERIFICATION_FLOOR_SHADOW`` defaults ON while the floor itself
    defaults off, so a deployment that did not opt out is computing the signal on
    every check-in. Between the Phase-2 wiring and #2169 none of it was stored,
    and the failure was invisible: a shadow that records nothing looks exactly
    like a shadow that found nothing.

    This check exists so it cannot look like that again. ``auto_attest`` is
    emitted once per check-in on the same pass, so it is the denominator that
    says traffic existed. Traffic with no rows is the "not recorded" state, which
    is not a false-positive rate of zero.

    The sink records under BOTH flag states (``applied`` distinguishes them), so
    enabling the floor -- the goal state -- does not silence it. A check that
    could only pass while the floor stayed off would WARN forever the moment the
    work it supports succeeded.
    """
    name, mode = "verification_floor_shadow_recorded", "operator"
    # event_type is filtered in the predicate, not only in FILTER clauses, so
    # this uses idx_events_type_ts instead of scanning the whole 7-day window.
    row = _psql_row(db_url, (
        "SELECT "
        "count(*) FILTER (WHERE event_type = 'verification_floor_shadow'), "
        "count(*) FILTER (WHERE event_type = 'auto_attest') "
        "FROM audit.events "
        "WHERE event_type IN ('verification_floor_shadow', 'auto_attest') "
        "AND ts > now() - interval '7 days'"
    ))
    if row is None:
        return CheckResult(name, mode, Status.SKIP, "audit.events not queryable")
    recorded, checkins = int(row[0]), int(row[1])
    if checkins == 0:
        return CheckResult(name, mode, Status.SKIP,
                           "no check-ins in 7d — nothing for the instrument to read")
    if recorded == 0:
        return CheckResult(
            name, mode, Status.WARN,
            f"0 verification_floor_shadow rows against {checkins} check-in(s) "
            "in 7d — the instrument records under both flag states, so this "
            "reads NOT RECORDED, not 'no firings'",
            detail="GOVERNANCE_VERIFICATION_FLOOR_SHADOW is false and the floor "
                   "is off, GOVERNANCE_VERIFICATION_FLOOR_SHADOW_RECORD is "
                   "'off', or the sink detached — establish which before "
                   "reading any rate from "
                   "scripts/analysis/verification_floor_shadow_read.py",
        )
    return CheckResult(name, mode, Status.PASS,
                       f"{recorded} verification_floor_shadow row(s) over "
                       f"{checkins} check-in(s) in 7d")


def check_cold_start_pause_canary(db_url: str) -> CheckResult:
    """WARN if a Phi cold-start pause fires again after #1819 (and its extension).

    A brand-new identity has no behavioral evidence, so the verdict is owned by
    the Phi cold-start prior, which the result envelope itself labels
    non-discriminative. Before #1819 that prior could still deliver a
    circuit-breaker pause on an agent's first or second turn -- 15 of them
    across 14 identities in the 12 days to 2026-08-22, 7 of which were that
    session's last recorded act. #1819 downgrades a *proven* risk-only
    cold-start hard stop to guidance, so the expected steady state is zero.

    Every cold-start pause counts, with one exception. Until 2026-09-24 the
    guard was ineligible, by design, for an agent's own report (`epistemic_class
    = 'agent_report'`), and counting those pauses made the canary warn for days
    on 2026-09-21's single pause. The guard now covers authored reports
    (COLD_START_GUARD_INCLUDE_AUTHORED). An authored pause is therefore left
    uncounted only when its row shows the guard evaluated it WITHOUT that
    extension: an `epistemic_gate` record whose `include_authored` is absent
    (written before the change) or false (flag off). Those are reported, never
    dropped. An authored pause with no `epistemic_gate` at all was not
    risk-routed (void, coherence, basin, non-risk CIRS), so it counts exactly as
    a non-authored one does. The denominator is every cold-start decision
    except the same known-unwatched rows the numerator leaves uncounted: an
    authored row whose gate record shows the guard evaluated it without the
    extension. The guard attaches its record only to risk-routed pauses, so a
    cold start that never produced a pause verdict has none and is counted,
    authored or not; a PASS then means "cold starts happened and none of them
    paused". Under the rollback flag, a window whose only cold starts are
    authored pause verdicts SKIPs, with those pauses named in the note.

    Zero is also what this check sees when nothing is looking, which is the
    whole reason it exists. The denominator is cold-start *decisions* of any
    action: if no identity has been through cold start at all in the window,
    the population is empty and the check SKIPs rather than reporting a clean
    zero. A pass therefore means "cold starts happened and none of them
    paused", never "no evidence either way".

    Detection only -- it reports a finding and stops. It must never re-check
    itself and post an outcome: `build_resolution_outcome_args` hardcodes
    `verification_source='external_signal'`, which tiers TRUSTED_EXTERNAL, and
    a signal derived from the loop cannot anchor the loop (Invariant 4).
    """
    name, mode = "cold_start_pause_canary", "operator"
    row = _psql_row(db_url, (
        "WITH d AS ("
        "  SELECT state_json->'eisv_telemetry'#>>'{policy_evaluation,action}' AS act,"
        "         state_json->'eisv_telemetry'#>>'{policy_evaluation,inputs,verdict_source}' AS vsrc,"
        "         state_json->>'epistemic_class' AS eclass,"
        "         state_json->'eisv_telemetry'#>>'{policy_evaluation,epistemic_gate,include_authored}' AS incl,"
        "         (state_json->'eisv_telemetry'#>'{policy_evaluation,epistemic_gate}') IS NOT NULL AS gated"
        "  FROM core.agent_state"
        "  WHERE recorded_at > now() - interval '7 days'"
        "    AND state_json ? 'eisv_telemetry')"
        "SELECT count(*) FILTER (WHERE vsrc = 'phi_cold_start'"
        "                          AND NOT (eclass IS NOT DISTINCT FROM 'agent_report'"
        "                                   AND gated"
        "                                   AND incl IS DISTINCT FROM 'true')),"
        "       count(*) FILTER (WHERE vsrc = 'phi_cold_start' AND act = 'pause'"
        "                          AND NOT (eclass IS NOT DISTINCT FROM 'agent_report'"
        "                                   AND gated"
        "                                   AND incl IS DISTINCT FROM 'true')),"
        "       count(*) FILTER (WHERE vsrc = 'phi_cold_start' AND act = 'pause'"
        "                          AND eclass IS NOT DISTINCT FROM 'agent_report'"
        "                          AND gated AND incl IS DISTINCT FROM 'true')"
        " FROM d"
    ))
    if row is None or len(row) < 3:
        return CheckResult(name, mode, Status.SKIP, "core.agent_state not queryable")
    cold_starts, pauses, authored = int(row[0]), int(row[1]), int(row[2])
    authored_note = (
        f" ({authored} agent-authored cold-start pause(s) not counted: their "
        "rows predate the guard's extension to authored reports, or it is off)"
        if authored else ""
    )
    if cold_starts == 0:
        return CheckResult(
            name, mode, Status.SKIP,
            "no watched phi_cold_start decisions in 7d — nothing to "
            "observe, so a zero here would not mean the guard is working"
            + authored_note,
        )
    if pauses:
        return CheckResult(
            name, mode, Status.WARN,
            f"{pauses} phi_cold_start pause(s) in 7d across "
            f"{cold_starts} cold-start decisions — the cold-start "
            "guard downgrades a proven risk-only cold start to guidance, so "
            "check in order: is the guard actually DEPLOYED (compare the running "
            "build_sha, not master), are GOVERNANCE_NON_AUTHORED_COLD_START_GUARD "
            "and GOVERNANCE_COLD_START_GUARD_INCLUDE_AUTHORED on, and did an "
            "independent hard stop legitimately fire" + authored_note,
        )
    return CheckResult(name, mode, Status.PASS,
                       f"0 pauses across {cold_starts} cold-start "
                       f"decisions in 7d" + authored_note)


def check_label_join_overlap(db_url: str) -> CheckResult:
    """WARN if the failure-labeled and check-in populations are fully disjoint.

    Validating EISV against the exogenous failure label requires agents that
    BOTH check in AND have recorded failures. The 06-13 scheduled validation
    returned 0.000 in every cohort because the two populations lived in
    disjoint identity namespaces — a broken join that read as a clean result.
    Overlap is expected to be small (participation is low); zero, with both
    sides populated, is the broken-join fingerprint.
    """
    name, mode = "label_join_overlap", "operator"
    row = _psql_row(db_url, (
        "WITH failers AS (SELECT DISTINCT agent_id FROM audit.tool_usage "
        "  WHERE success = false AND ts > now() - interval '30 days'), "
        "checkers AS (SELECT DISTINCT agent_id FROM audit.tool_usage "
        "  WHERE tool_name IN ('process_agent_update', 'sync_state') "
        "  AND ts > now() - interval '30 days') "
        "SELECT (SELECT count(*) FROM failers), (SELECT count(*) FROM checkers), "
        "(SELECT count(*) FROM failers f JOIN checkers c USING (agent_id))"
    ), timeout=30)
    if row is None:
        return CheckResult(name, mode, Status.SKIP, "audit.tool_usage not queryable")
    failers, checkers, overlap = int(row[0]), int(row[1]), int(row[2])
    if failers == 0 or checkers == 0:
        return CheckResult(name, mode, Status.SKIP,
                           f"one side empty (failers={failers}, checkers={checkers})")
    if overlap == 0:
        return CheckResult(
            name, mode, Status.WARN,
            f"failure-labeled and check-in populations disjoint "
            f"(failers={failers}, checkers={checkers}, overlap=0) — "
            "EISV-vs-outcome validation join is structurally impossible",
        )
    return CheckResult(
        name, mode, Status.PASS,
        f"{overlap} of {failers} failure-bearing agents also check in "
        f"({checkers} checkers, 30d)",
    )


# Metric columns on core.agent_state whose fleet-level dynamic range is useful
# to screen. All are bounded in [0, 1] (or [-1, 1]), so one absolute floor is a
# practical operator heuristic. It is not an information-theoretic test: low
# population SD can hide useful within-agent or outcome-linked structure.
DEGENERACY_METRICS = ("coherence", "entropy", "integrity", "risk_score")
DEGENERACY_MIN_N = 500      # below this, flatness is small-sample, not a defect
DEGENERACY_SD = 0.01        # measured margin: nearest healthy metric is 4x above
DEGENERACY_FIELDS_PER_METRIC = 5  # sd, distinct, n, min, max


def _eisv_era_note(days: int) -> str:
    """Sentence naming the EISV instrument changes inside the last ``days`` days.

    Hourly checks keep running across a maths change, so instead of refusing
    the window they say its statistics pool instruments. Empty inside one era,
    or when the registry cannot be read (provenance must not fail a check).
    """
    try:
        root = Path(__file__).resolve().parents[2]
        if str(root) not in sys.path:
            sys.path.insert(0, str(root))
        from datetime import datetime, timedelta, timezone

        from src import eisv_eras

        end = datetime.now(timezone.utc)
        return eisv_eras.crossing_note(
            eisv_eras.crossing_report(end - timedelta(days=days), end)
        )
    except Exception:
        return ""


def check_signal_degeneracy(db_url: str) -> CheckResult:
    """WARN when a live metric needs a producer/consumer dynamic-range review.

    The sibling checks above ask "is this stream still flowing?". This one asks
    the other half of the same question — "does this signal have enough fleet
    dynamic range for its consumers?" — which the section header has always
    claimed ("silent *or flat*") but nothing implemented. A metric pinned to
    one value, or wobbling only in its fourth decimal, keeps flowing forever and
    can leave a fixed-threshold consumer effectively inert.

    Two degeneracy modes, both seen in production:
      * constant  — exactly one distinct value
      * collapsed — many distinct values but dispersion near zero (coherence,
        which moves only in the 4th decimal)

    Calibration, measured on live data over 7d (n=6232) rather than chosen:
        stability_index  sd 0.000000, 1 distinct   <- constant
        coherence        sd 0.005262               <- collapsed
        integrity        sd 0.043202               <- healthy, 4x the floor
        risk_score       sd 0.061173               <- healthy
        entropy          sd 0.080398               <- healthy

    `stability_index` was the original `constant` exemplar and is no longer
    checked: it was a dead field (retired 20684dd1) that the INSERT path kept
    writing as a hardcoded 0.0. Migration 058 finished that retirement — the
    column is nullable, the sentinels are NULL, and the writer omits it — so
    there is no longer a signal there to be degenerate. Dropping it from this
    tuple is the point of the fix, not a weakening of the check: a permanent
    expected-WARN trains operators to ignore the check that carries it.

    KNOWN GAP, stated so nobody over-trusts this: population dispersion does not
    catch every degenerate metric. `lineage_similarity` is saturated — pinned
    near 0.633 for any long-lived agent — yet its stored population sd is 0.096,
    because reseeds write 1.0 and short-lived agents spread out. Its degeneracy
    is only visible by recomputing the metric against a covariate that should
    drive it (observation_count spanning 1520x moves it 0.0095). Catching that
    class needs a per-metric hypothesis about what *should* vary the signal, and
    is deliberately out of scope here.

    Important limit: population SD is a screening statistic, not mutual
    information and not predictive validity. A low-SD metric may still encode
    within-agent, cohort, temporal, or outcome-linked structure. This check
    therefore asks for contract review; it does not declare the producer dead.

    WARN, not FAIL — insufficient dynamic range can degrade a consumer without
    breaking the install. It is still expected to fire on arrival: coherence
    has low fleet dispersion as of 2026-07-30 and remains so.
    """
    name, mode = "signal_degeneracy", "operator"
    cols = ", ".join(
        f"stddev({m}::numeric), count(DISTINCT {m}), count({m}), "
        f"min({m}::numeric), max({m}::numeric)" for m in DEGENERACY_METRICS
    )
    # Exclude server-authored bootstrap rows. They are labelled `synthetic`
    # precisely because they are not measurements — the onboarding contract
    # already excludes them from calibration, outcome correlation, trust-tier
    # observation counts and real-check-in counts, and `resident_checkin_stale`
    # above filters them for the same reason. This check did not, and one row
    # is enough to wreck the statistic it exists to compute: on 2026-08-21 a
    # single synthetic row carrying coherence=1.0000 moved the reported range
    # from [0.4659, 0.5039] to [0.4659, 1.0000] and sd from 0.006818 to
    # 0.008601 over n=9930. A dynamic-range check that counts non-measurements
    # reports 14x the range the consumers actually see, and it errs toward
    # "healthy" — the direction that retires an alarm that should stand.
    row = _psql_row(db_url, (
        f"SELECT {cols} FROM core.agent_state "
        "WHERE recorded_at > now() - interval '7 days' "
        "AND synthetic IS NOT TRUE"
    ), timeout=30)
    if row is None or len(row) < DEGENERACY_FIELDS_PER_METRIC * len(DEGENERACY_METRICS):
        return CheckResult(name, mode, Status.SKIP, "core.agent_state not queryable")

    review, healthy, thin = [], [], []
    for i, metric in enumerate(DEGENERACY_METRICS):
        offset = DEGENERACY_FIELDS_PER_METRIC * i
        sd_raw, distinct_raw, n_raw, min_raw, max_raw = row[offset:offset + 5]
        try:
            n, distinct = int(n_raw), int(distinct_raw)
        except ValueError:
            continue
        if n < DEGENERACY_MIN_N:
            thin.append(f"{metric} (n={n})")
            continue
        if distinct <= 1:
            review.append(f"{metric}: constant in 7d (n={n})")
            continue
        try:
            sd, low, high = float(sd_raw), float(min_raw), float(max_raw)
        except ValueError:
            continue
        if sd < DEGENERACY_SD:
            review.append(
                f"{metric}: low fleet dispersion sd={sd:.6f}, "
                f"range=[{low:.4f}, {high:.4f}] over {distinct} values (n={n})"
            )
        else:
            healthy.append(f"{metric} sd={sd:.4f}")

    if not review and not healthy:
        return CheckResult(name, mode, Status.SKIP,
                           f"insufficient state rows in 7d ({', '.join(thin) or 'none'})")
    # In the detail, not the message: the message is what an operator compares
    # run to run, and a maths change does not make the dispersion verdict new.
    era_note = _eisv_era_note(7)
    if review:
        return CheckResult(
            name, mode, Status.WARN,
            f"{len(review)} metric(s) need dynamic-range review: " + "; ".join(review),
            detail=(
                "Low population SD is a screening heuristic, not proof of zero "
                "information. Compare the observed range with every configured "
                "consumer threshold; then check producer provenance, within-agent "
                "and cohort variation, autocorrelation/effective sample size, and "
                "outcome association. Retire or repair a field only from that full "
                "contract review, and do not recalibrate merely to force crossings. "
                + (f"Other metrics: {', '.join(healthy)}." if healthy else "")
                + (f" {era_note}" if era_note else "")
            ),
        )
    return CheckResult(name, mode, Status.PASS,
                       f"all {len(healthy)} metrics vary: {', '.join(healthy)}",
                       detail=era_note)


# An adjudication family must produce BOTH verdicts. The retired operator queue
# (src/http_routes/sentinel.py, removed 2026-09-27) stated the invariant: "After
# adding a family, watch that it still produces DISMISSALS. A family that only ever confirms has
# become the all-positive generator Invariant 4 forbids, and it poisons the
# anchor channel rather than feeding it." Nothing watched, because "watch that"
# was a comment. This check is the watcher.
#
# Measured 2026-08-28: sentinel_finding is 17 confirmed / 0 dismissed and has
# been since 2026-07-02 — the forbidden shape, live, undetected for ~8 weeks.
# The contrast is the point: watcher_finding ran 2 confirmed / 55 dismissed over
# the same channel, so a ~96% dismissal rate is what a healthy family looks like
# here and 0-of-17 is not small-sample noise.
ALL_POSITIVE_MIN_N = 10   # below this, "no dismissals yet" is cadence, not shape


def check_anchor_all_positive_generator(db_url: str) -> CheckResult:
    """WARN when an adjudication family has stopped producing dismissals.

    Adjudication rows are the exogenous-anchor channel the EISV falsifier reads.
    A family that only ever confirms is not evidence that the detector is right —
    it is a channel that cannot disagree, and a label source that cannot disagree
    contributes no discrimination while still inflating the anchor count.

    Deliberately reports SHAPE, not correctness: this check cannot know whether a
    given confirmation was right. It knows only that a family which has never
    once dismissed is not behaving like a verification channel. That is exactly
    the condition the sentinel.py invariant names, and it is falsifiable from the
    data alone — no operator testimony required.

    WARN, not FAIL: the install works, the channel is degraded. Escalating to
    FAIL here would gate deploys on a research-integrity signal, which is the
    wrong lever.
    """
    name, mode = "anchor_all_positive_generator", "operator"
    # Audits labels ALREADY in the anchor channel (every family). The operator
    # adjudication queue was removed 2026-09-27; its historical rows remain and
    # Watcher's resolve/dismiss path still writes *_confirmed / *_dismissed.
    rows = _psql_rows(db_url, (
        "SELECT regexp_replace(outcome_type, '_(confirmed|dismissed)$', '') AS family, "
        "count(*) FILTER (WHERE outcome_type LIKE '%_confirmed') AS confirmed, "
        "count(*) FILTER (WHERE outcome_type LIKE '%_dismissed') AS dismissed "
        "FROM audit.outcome_events "
        "WHERE outcome_type LIKE '%_confirmed' OR outcome_type LIKE '%_dismissed' "
        "GROUP BY 1 ORDER BY 1"
    ), timeout=30)
    if rows is None:
        return CheckResult(name, mode, Status.SKIP, "audit.outcome_events not queryable")
    if not rows:
        return CheckResult(name, mode, Status.SKIP, "no adjudication rows recorded yet")

    degenerate, healthy, thin = [], [], []
    for row in rows:
        if len(row) < 3:
            continue
        family = row[0]
        try:
            confirmed, dismissed = int(row[1]), int(row[2])
        except ValueError:
            continue
        total = confirmed + dismissed
        if total < ALL_POSITIVE_MIN_N:
            thin.append(f"{family} (n={total})")
        elif dismissed == 0:
            degenerate.append(f"{family}: {confirmed} confirmed, 0 dismissed")
        elif confirmed == 0:
            # The mirror failure. Rarer, equally disqualifying: a family that
            # only ever dismisses is also unable to disagree with itself.
            degenerate.append(f"{family}: 0 confirmed, {dismissed} dismissed")
        else:
            healthy.append(f"{family} {confirmed}/{dismissed}")

    if degenerate:
        return CheckResult(
            name, mode, Status.WARN,
            f"{len(degenerate)} adjudication family(ies) produce only one verdict: "
            + "; ".join(degenerate),
            detail=(
                "A family that has never produced the opposite verdict is the "
                "all-positive (or all-negative) generator the exogenous-anchor "
                "contract forbids (the invariant the retired operator queue "
                "stated, 2026-09-27). "
                "Before treating this as detector quality, rule out that the "
                "opposite verdict is UNREACHABLE on every surface: check that the "
                "outcome_type is present in VALID_OUTCOME_TYPES and in the "
                "schemas/core.py Literal, and that some surface can actually "
                "submit it. 'Never disagreed' and 'cannot disagree' look "
                "identical from this row count and have opposite meanings. "
                + (f"Healthy families: {', '.join(healthy)}." if healthy else "")
                + (f" Too few to judge: {', '.join(thin)}." if thin else "")
            ),
        )
    if not healthy:
        return CheckResult(name, mode, Status.SKIP,
                           f"no family above n={ALL_POSITIVE_MIN_N} "
                           f"({', '.join(thin) or 'none'})")
    return CheckResult(name, mode, Status.PASS,
                       f"all {len(healthy)} family(ies) produce both verdicts: "
                       + ", ".join(healthy))


PRODUCER_MIN_N = 10          # below this there is no cadence to be silent against
PRODUCER_MIN_ACTIVE_DAYS = 3  # a single-day burst is an incident, not a cadence
PRODUCER_REGULAR_GAP_H = 72  # a producer must have reported at least this often
PRODUCER_FLOOR_H = 168       # never warn before a week of silence
PRODUCER_GAP_MULTIPLE = 10   # silence this many times its own median gap


def _psql_rows(db_url: str, sql: str, timeout: int = 20) -> list[list[str]] | None:
    """Run a multi-row query via psql; return |-split rows or None on any error."""
    if shutil.which("psql") is None:
        return None
    proc = subprocess.run(
        ["psql", db_url, "-Atqc", sql],
        capture_output=True, text=True, timeout=timeout,
    )
    if proc.returncode != 0:
        return None
    return [line.split("|") for line in proc.stdout.strip().splitlines() if line]


def check_finding_producer_live(db_url: str) -> CheckResult:
    """WARN when a detector that used to report regularly has gone silent.

    The checks above ask whether a *stream* is flowing and whether a *metric*
    can move. This one asks the question that covers both from the outside: is
    the thing that produces findings still producing any? A detector that dies
    emits nothing, and nothing is exactly what a healthy detector emits on a
    quiet day — so its death is invisible by construction. Every other signal
    stays green: the process runs, its state files update, its check-ins report
    stale counts.

    The incident this encodes (2026-06-29 → 2026-07-30): PR #1276 pointed
    Watcher's default detector at an ollama tag that was never pulled. Every
    hook-fired scan died with `model call failed: HTTP Error 404` into a log
    nobody reads — 420 of them — while the hook kept firing, the pattern floor
    kept updating, and zero findings reached governance for 31 days. #1403 fixed
    the tag; nothing had reported the outage.

    Self-relative by design, so no cadence table has to be maintained and
    event-driven producers do not get punished for being quiet:
      * only producers with >= PRODUCER_MIN_N findings are judged at all
      * only those active on >= PRODUCER_MIN_ACTIVE_DAYS distinct days. A
        fire-on-failure producer emits a burst during one incident and nothing
        for months; the burst gives it a tiny median gap, so without this it
        masquerades as a high-cadence producer and its healthy silence reads as
        death. Measured: lease_plane_health_finding is 14 findings across ONE
        day (a 66x consecutive-failure incident plus its RECOVERED notice), and
        warned on arrival until this gate was added. Judged producers span
        13-48 distinct days; every excluded one spans <= 3.
      * only those whose own median inter-finding gap is <= PRODUCER_REGULAR_GAP_H
        (i.e. they demonstrably reported on a regular cadence)
      * only those whose LAST word was not an all-clear. A fire-on-failure
        producer that recovers posts an info-severity RECOVERED notice and then
        goes correctly silent — silence after an all-clear is its designed
        healthy state. The active-days gate cannot catch the multi-incident
        version: bridge_liveness_finding spans 13 active days (the July 11-24
        wedge storms), so it passed every gate, and on 2026-08-05 this check
        called it "silent 8.4d (usually every 1.7h)" while the watchdog was
        running green every 120s and the bridge heartbeat was seconds fresh.
        Its cadence baseline was wedge-burst re-alerts, not a heartbeat; its
        last finding was "RECOVERED: Discord bridge is alive again". Judged by
        last severity, not by name, so no producer roster is introduced.
      * warn when silence exceeds both PRODUCER_FLOOR_H and
        PRODUCER_GAP_MULTIPLE x that producer's own median gap

    WARN, not FAIL — a dead detector degrades evidence, it doesn't break the
    install. A retired producer will also warn; the fix there is to stop
    counting it, which is a decision, not a defect.

    Stated blind spot, wider than the fire-on-failure case: ANY producer whose
    most recent row is an info all-clear becomes unjudged, including a
    continuous-cadence producer that dies immediately after posting one — and
    info all-clears are incident-correlated, so that coincidence is less rare
    than it sounds (sentinel_finding posted 'lease starvation CLEARED' on
    2026-08-01; had its emitter wedged right then, this check would not have
    said so). Accepted deliberately: for the live fleet the flagship producer
    has a twin on the SAME emit path with zero info rows ever
    (sentinel_alarm_finding, 0.09h median) — a dead findings path silences the
    twin too and the twin still trips this check within the week floor. The
    residual (a producer with no non-info twin dying exactly inside its
    info-last window) cannot be separated from designed health by finding
    cadence at all; its liveness signal is host-level (the watchdog's own log
    mtime / launchd state), not the finding stream — wiring that is the
    follow-up, not another cadence knob here.
    """
    name, mode = "finding_producer_live", "operator"
    rows = _psql_rows(db_url, (
        "SELECT event_type, count(*), "
        "  round(extract(epoch FROM (now() - max(ts))) / 3600.0, 1), "
        "  round(extract(epoch FROM percentile_cont(0.5) WITHIN GROUP (ORDER BY gap))"
        "        / 3600.0, 2), "
        "  count(DISTINCT ts::date), "
        "  coalesce((array_agg(severity ORDER BY ts DESC))[1], '') "
        "FROM (SELECT event_type, ts, payload->>'severity' AS severity, "
        "             ts - lag(ts) OVER (PARTITION BY event_type ORDER BY ts) AS gap "
        "      FROM audit.events "
        "      WHERE ts > now() - interval '90 days' AND event_type LIKE '%\\_finding') s "
        "GROUP BY 1"
    ), timeout=30)
    if rows is None:
        return CheckResult(name, mode, Status.SKIP, "audit.events not queryable")
    if not rows:
        return CheckResult(name, mode, Status.SKIP, "no finding producers in 90d")

    silent, live, unjudged = [], [], 0
    for row in rows:
        if len(row) < 5:
            continue
        producer, n_raw, silent_raw, median_raw, days_raw = row[:5]
        last_severity = row[5] if len(row) > 5 else ""
        try:
            n, silent_h = int(n_raw), float(silent_raw)
            median_h, active_days = float(median_raw), int(days_raw)
        except ValueError:
            unjudged += 1
            continue
        if (n < PRODUCER_MIN_N or active_days < PRODUCER_MIN_ACTIVE_DAYS
                or median_h > PRODUCER_REGULAR_GAP_H
                or last_severity == "info"):
            unjudged += 1
            continue
        threshold = max(PRODUCER_FLOOR_H, PRODUCER_GAP_MULTIPLE * median_h)
        if silent_h > threshold:
            silent.append(
                f"{producer}: silent {silent_h / 24:.1f}d "
                f"(n={n}, usually every {median_h:.1f}h)"
            )
        else:
            live.append(f"{producer} ({silent_h:.0f}h)")

    if not silent and not live:
        return CheckResult(name, mode, Status.SKIP,
                           f"no producer has a regular cadence to judge ({unjudged} skipped)")
    if silent:
        return CheckResult(
            name, mode, Status.WARN,
            f"{len(silent)} finding producer(s) went quiet: " + "; ".join(silent),
            detail=("Silence from a detector is not evidence of health — it is the same "
                    "output a dead one produces. Run the producer's own self-test before "
                    "assuming the codebase simply got clean. "
                    + (f"Reporting: {', '.join(live)}." if live else "")),
        )
    return CheckResult(name, mode, Status.PASS,
                       f"all {len(live)} regular producer(s) reporting: {', '.join(live)}")


#: Files whose finding declarations are fixtures, not producers.
_PRODUCER_SCAN_EXCLUDE = ("/tests/", "test_", "conftest")
#: Where a real producer declares the event_type it will post.
_PRODUCER_DECL = re.compile(
    r'(?:FINDING_KIND\s*=\s*|event_type\s*=\s*)["\']([a-z0-9_]+_finding)["\']'
)


def declared_finding_producers(repo_root: Path) -> set[str]:
    """Event types the source says something will post.

    Deliberately source-derived rather than registry-derived: a registry is
    another thing that can go stale, and the declaration site cannot lie about
    its own intent to post.
    """
    declared: set[str] = set()
    for events in finding_producer_files(repo_root).values():
        declared.update(events)
    return declared


def finding_producer_files(repo_root: Path) -> dict[str, set[str]]:
    """Each source file that declares a finding producer, relative to
    repo_root, with the event types it declares."""
    files: dict[str, set[str]] = {}
    for sub in ("agents", "scripts"):
        base = repo_root / sub
        if not base.is_dir():
            continue
        for path in base.rglob("*.py"):
            # Match the path RELATIVE to repo_root. Matching the absolute path
            # would let any ancestor directory containing "test_" (a pytest
            # tmp_path, a checkout under ~/test_repos) silently exclude the
            # entire tree and make this check pass by seeing nothing.
            rel = path.relative_to(repo_root).as_posix()
            if any(x in rel for x in _PRODUCER_SCAN_EXCLUDE):
                continue
            try:
                found = set(_PRODUCER_DECL.findall(path.read_text(errors="ignore")))
            except OSError:
                continue
            if found:
                files[rel] = found
    return files


def _producer_label_stems(events: set[str]) -> set[str]:
    """The label stem each declared event names: its first word.

    ``sentinel_alarm_finding`` -> ``sentinel``, ``deploy_drift_finding`` ->
    ``deploy``. A producer's LaunchAgent is labelled for what it runs, and a
    runtime outside the scanned Python trees (a BEAM port launched by a shell
    script) is only recognisable by that label.
    """
    stems = set()
    for event in events:
        head = event.removesuffix("_finding").split("_", 1)[0]
        if head:
            stems.add(head.replace("_", "-"))
    return stems


def _label_runs_producer(label: str, stems: set[str]) -> bool:
    """Exact match only: ``com.unitares.<stem>``, or ``<stem>-beam`` for the
    BEAM port of that producer. A prefix match is too loose: a maintenance
    job named for the same resident (``<stem>-hygiene``) emits no findings.
    Producers launched from a Python file are caught by ProgramArguments."""
    if not label.startswith("com.unitares.") or label == GOVERNANCE_LAUNCHD_LABEL:
        return False
    slug = label[len("com.unitares."):]
    return any(slug in (s, f"{s}-beam") for s in stems)


def _producer_agents_present(
    producer_files: set[str],
    agents_dir: Path | None = None,
    events: set[str] = frozenset(),
    loaded: set[str] = frozenset(),
) -> bool:
    """Whether a LaunchAgent on this host runs one of the declared producers.

    Evidence is specific on purpose. A UNITARES agent counts when:

    - its label is exactly a declared event's stem, or that stem's BEAM port
      (``com.unitares.sentinel-beam`` for ``sentinel_finding``), loaded or
      installed, which is the only handle on a producer runtime outside the
      scanned Python trees; or
    - its installed plist's ProgramArguments name a file that declares a
      finding producer, or, for a resident package under ``agents/``, any file
      in that package (its own entry point).

    ``scripts/ops/`` is one flat directory of unrelated jobs, so sharing it
    proves nothing: a backup job there says nothing about producers and must
    not turn a fresh install's empty history into a warning.
    """
    import plistlib

    stems = _producer_label_stems(set(events))
    if any(_label_runs_producer(label, stems) for label in loaded):
        return True
    directory = agents_dir if agents_dir is not None else (
        Path.home() / "Library" / "LaunchAgents")
    producer_dirs = {Path(rel).parent.as_posix() for rel in producer_files
                     if rel.startswith("agents/")}
    try:
        plists = list(directory.glob("com.unitares.*.plist"))
    except OSError:
        return False
    for plist in plists:
        if _label_runs_producer(plist.name.removesuffix(".plist"), stems):
            return True
        try:
            with plist.open("rb") as fh:
                args = plistlib.load(fh).get("ProgramArguments") or []
        except (OSError, ValueError, plistlib.InvalidFileException):
            continue
        for arg in args:
            if not isinstance(arg, str):
                continue
            posix = arg.replace("\\", "/")
            if any(posix == rel or posix.endswith("/" + rel) for rel in producer_files):
                return True
            parent = Path(posix).parent.as_posix()
            if any(d and (parent == d or parent.endswith("/" + d))
                   for d in producer_dirs):
                return True
    return False


def check_producer_never_reported(
    db_url: str, repo_root: Path, producers_expected: bool | None = None,
) -> CheckResult:
    """WARN when source declares a finding producer that has NEVER posted once.

    ``finding_producer_live`` is self-relative: it judges a producer against its
    own past cadence, so it detects *died* and is structurally blind to
    *never-born*. A producer with zero rows is absent from its result set
    entirely — not judged and found healthy, simply invisible.

    That blind spot is not theoretical. ``deploy_drift_doctor`` ran hourly for
    its entire life posting nothing: its interpreter could not import the
    escalation module, the exception was swallowed by a bare ``except``, and
    ``finding_producer_live`` never had a cadence to measure it against. It was
    found by a human asking "has this ever actually fired?" — which is the
    question this check asks on a timer.

    WARN, not FAIL: a genuinely new producer legitimately sits here until its
    first real condition fires. The fix for that is time or a self-test, not a
    code change — so this must not block CI or page anyone.
    """
    name, mode = "producer_never_reported", "operator"
    declared = declared_finding_producers(repo_root)
    if not declared:
        return CheckResult(name, mode, Status.SKIP,
                           "no finding producers declared in source")

    rows = _psql_rows(db_url, (
        "SELECT DISTINCT event_type FROM audit.events "
        "WHERE event_type LIKE '%\\_finding'"
    ))
    if rows is None:
        return CheckResult(name, mode, Status.SKIP, "audit.events not queryable")

    seen = {r[0] for r in rows if r and r[0]}
    if not seen and producers_expected is None:
        producers_expected = _producer_agents_present(
            set(finding_producer_files(repo_root)), events=declared,
            loaded=_launchctl_loaded())
    if not seen and not producers_expected:
        # No finding has ever been posted AND nothing on this host runs a
        # producer: a fresh install, not a fleet of never-born producers. The
        # declarations scanned above live in the reference residents (agents/)
        # and one operator's control plane (scripts/ops/), which such an
        # install does not run, so "which of these never fired" would only
        # list somebody else's fleet. With producer agents present, an empty
        # history is exactly the all-broken case this check exists for, and
        # it falls through to the warning.
        return CheckResult(
            name, mode, Status.SKIP,
            f"no finding has ever been posted on this database and no installed "
            f"LaunchAgent runs a declared producer; the {len(declared)} declared "
            f"producer(s) are reference residents and operator scripts",
        )
    never = sorted(declared - seen)
    if not never:
        return CheckResult(
            name, mode, Status.PASS,
            f"all {len(declared)} declared producer(s) have reported at least once",
        )
    return CheckResult(
        name, mode, Status.WARN,
        f"{len(never)} declared producer(s) have NEVER posted a finding: "
        + ", ".join(never),
        detail=("Zero findings is not the same as nothing to report — it is also "
                "what a broken escalation path looks like, and the two are "
                "indistinguishable from the outside. Check the producer can "
                "import agents.common.findings under the interpreter its plist "
                "actually uses, then confirm end-to-end with a real condition. "
                "A newly added producer will appear here until it first fires."),
    )


# The transform this check asserts: every real (non-test) forced lease release
# MUST become a sentinel finding. Sentinel builds the finding's
# fingerprint as "forced_release:ad_hoc:{lease_plane_events.event_id}", so the
# two substrates join deterministically on that UUID.
#
# ⛔ The finding PAYLOAD also carries a key named `event_id`, and it is NOT the
# join key. Both producers (agents/sentinel/forced_release_alarm.py:220 and
# elixir/.../forced_release_poller/logic.ex:98) write the lease UUID into
# `extra.event_id`, yet the rows that actually landed in audit.events carry a
# small integer there instead (47, 62, 58, 24 ...). Something between the
# producer and the audit row overwrites it; that mechanism was NOT traced, and
# it does not need to be — the lesson is only that the payload field is not
# trustworthy as a key. Join on the FINGERPRINT, whose UUID suffix is written
# identically by both producers and is verified to match 21/21 over 90 days.
# Joining on the payload integer matches nothing, silently, forever — the same
# failure class as the emitter-keyed dedup fingerprint fixed in #1708.
FORCED_TRANSFORM_FINGERPRINT_PREFIX = "forced_release:ad_hoc:"

# Mirrored from agents/sentinel/forced_release_alarm.py
# (_SUPPRESSED_TEST_SURFACE_PREFIXES). Duplicated for the same reason as the
# queue definition above: the doctor runs against a DEPLOYED database from a
# checkout that may not be the deployed tree.
#
# ⛔ BOTH prefixes are load-bearing. The producer suppresses the legacy
# pre-#1102 naming as well as the reserved namespace, and the governance DB
# forbids DELETE so those rows are permanent: 257 of them, 2026-06-03 to
# 06-27. Excluding only "td:/test/" counts every one of them as a real forced
# release that never alarmed, i.e. 257 false FAILs — this check reporting a
# broken transform while the transform is fine, which is the exact failure it
# exists to prevent.
FORCED_TRANSFORM_TEST_SURFACE_PREFIXES = (
    "td:/test/",
    "td:/force-release-contract-test-",
    "dialectic:/test_elixir_",
    "resident:/test_elixir_",
)
FORCED_TRANSFORM_DAYS = 30        # lookback for the ABSENCE arm
FORCED_TRANSFORM_LATENCY_DAYS = 7  # lookback for the LATENCY arm (see docstring)
FORCED_TRANSFORM_SETTLE_S = 300   # too fresh to have alarmed yet; do not judge
FORCED_TRANSFORM_LATENCY_WARN_S = 900  # normal is 25-36s; see docstring


def _forced_transform_surface_filter() -> str:
    """SQL excluding every suppressed test-surface prefix, from the one tuple."""
    return " AND ".join(
        f"surface_id NOT LIKE '{prefix}%'"
        for prefix in FORCED_TRANSFORM_TEST_SURFACE_PREFIXES
    )


def check_forced_release_transform(db_url: str) -> CheckResult:
    """FAIL when a real forced lease release produced no Sentinel finding.

    A quiet finding stream cannot tell "nothing happened" from "the alarm path
    broke and no finding will ever arrive again". Both look like zero. This
    check reads the UPSTREAM substrate and asserts the transform.

    Deliberately a CONDITIONAL INVARIANT, not a heartbeat. When no real forced
    release happened it is vacuously satisfied and SKIPs — that is correct, not
    a blind spot, and it is why this cannot be folded into a fixed-window
    "has anything arrived lately" test. Real forced releases are bursty and
    rare: measured over 60 days there is a 33-day gap (2026-06-27 -> 07-30),
    then 9.1 days (08-01 -> 08-10). Any 7d window over that process reads dry
    most of the time in perfect health.

    Backtest at introduction (90d, genuinely-real surfaces only): n=21, 21
    alarmed, 0 unmatched, 0 false positives. ⚠️An earlier version of this
    number said 128/128 over 60d; that filtered only "td:/test/" and so counted
    100 legacy fixtures as real forced releases. Corrected 2026-08-19 — the
    real n is 21, and it is small because genuine forced releases are rare.

    Two arms, because presence alone is not enough:

    1. ABSENCE — an unmatched non-test forced release means the transform is
       broken. FAIL.
    2. LATENCY — matched, but slow, scoped to the last
       ``FORCED_TRANSFORM_LATENCY_DAYS`` days. The two arms need different
       windows: absence is a permanently lost adjudication and stays worth
       surfacing across the sparse event process, but a latency excursion is a
       statement about health NOW. Scoped to 30d this arm re-reported the
       resolved 2026-07-30 degradation for ten consecutive days — "an open
       finding nobody closes is how a detector decays into noise."
       Measured transform latency is tightly
       n=21 over 90d with p50 26.7s and min 0.6s. Two of those 21 sit at
       26,581s (7.4h) — both the same 2026-07-30 23:53:47 incident, on
       `resident:/steward` and `resident:/steward_eisv_sync`. They DID
       eventually match, so an absence-only check reads green over a real
       outage. WARN above ``FORCED_TRANSFORM_LATENCY_WARN_S`` (900s: ~34x p50,
       ~30x below the known excursion). ⚠️n is small — treat 900s as a
       separating value between two well-clustered groups, not as a fitted
       percentile.
       ⚠️Known confound: if the host slept between the lease event and the
       alarm, the delay is real but is not Sentinel's fault (see
       ``_host_awake_s`` and the 2026-08-03 mobile/sleep class). That is why
       this arm is WARN and names sleep in its detail rather than FAILing.

    Events newer than ``FORCED_TRANSFORM_SETTLE_S`` are excluded: at ~28s
    typical latency, judging a 10-second-old event would flap.

    Reads two tables and writes nothing. It mints no identity and emits no
    finding, so unlike a synthetic canary it books nothing against Sentinel's
    EISV — which is why it, and not a canary, is the primary control here
    (dialectic ce6f53ad3e0f404e, 2026-08-19).
    """
    name, mode = "forced_release_transform", "operator"
    prefix = FORCED_TRANSFORM_FINGERPRINT_PREFIX

    rows = _psql_rows(db_url, (
        "WITH real_forced AS ("
        "  SELECT event_id, ts, surface_id"
        "  FROM lease_plane.lease_plane_events"
        "  WHERE event_type = 'forced'"
        f"   AND {_forced_transform_surface_filter()}"
        f"   AND ts > now() - interval '{FORCED_TRANSFORM_DAYS} days'"
        f"   AND ts < now() - interval '{FORCED_TRANSFORM_SETTLE_S} seconds'"
        "), alarms AS ("
        "  SELECT payload->>'fingerprint' AS fp, ts AS alarm_ts"
        "  FROM audit.events"
        "  WHERE event_type IN ('sentinel_finding', 'sentinel_alarm_finding')"
        f"   AND ts > now() - interval '{FORCED_TRANSFORM_DAYS + 1} days'"
        ") "
        "SELECT r.surface_id,"
        "       to_char(r.ts, 'YYYY-MM-DD HH24:MI:SS'),"
        "       (a.fp IS NOT NULL),"
        "       coalesce(round(extract(epoch FROM (a.alarm_ts - r.ts))::numeric, 1), -1),"
        f"      (r.ts > now() - interval '{FORCED_TRANSFORM_LATENCY_DAYS} days') "
        "FROM real_forced r "
        f"LEFT JOIN alarms a ON a.fp = '{prefix}' || r.event_id::text "
        "ORDER BY r.ts DESC"
    ))
    if rows is None:
        return CheckResult(name, mode, Status.SKIP,
                           "lease_plane.lease_plane_events not queryable")
    if not rows:
        # Vacuously satisfied. The invariant has nothing to say, and saying
        # nothing is the honest result — see the docstring on why this is not
        # a heartbeat.
        return CheckResult(
            name, mode, Status.SKIP,
            f"no real forced releases in {FORCED_TRANSFORM_DAYS}d — invariant "
            "vacuously satisfied, nothing to assert",
            detail=("Test-surface fixtures are excluded by design (both the "
                    "reserved and the legacy pre-#1102 prefix): they are "
                    "suppressed before the alarm, so they exercise the lease "
                    "plane and prove nothing about alarm->queue."),
        )

    unmatched = [r for r in rows if len(r) > 2 and r[2] not in ("t", "true")]
    matched = [r for r in rows if len(r) > 2 and r[2] in ("t", "true")]

    if unmatched:
        worst = ", ".join(f"{r[0]} @ {r[1]}" for r in unmatched[:4])
        return CheckResult(
            name, mode, Status.FAIL,
            f"{len(unmatched)} of {len(rows)} real forced release(s) in "
            f"{FORCED_TRANSFORM_DAYS}d produced NO sentinel finding",
            detail=(
                f"unmatched: {worst}"
                f"{' ...' if len(unmatched) > 4 else ''}. The forced-release "
                "alarm path is not transforming lease events into "
                "findings, so a quiet finding stream means a broken alarm "
                "path, not a quiet fleet. Check the Sentinel forced-release "
                "poller and agents/sentinel/forced_release_alarm.py. Join key "
                f"is '{prefix}' || lease_plane_events.event_id (UUID) — NOT the "
                "finding payload's integer event_id field."
            ),
        )

    # Recency is decided by Postgres (column 5), not by parsing the rendered
    # timestamp here — the doctor and the DB have disagreed about timezone
    # before, and a retention/window compare is exactly where that bites.
    recent = [r for r in matched
              if len(r) > 4 and r[4] in ("t", "true") and float(r[3]) >= 0]
    latencies = [float(r[3]) for r in recent]
    slow = [r for r in recent
            if float(r[3]) > FORCED_TRANSFORM_LATENCY_WARN_S]
    worst_s = max(latencies) if latencies else 0.0

    if slow:
        return CheckResult(
            name, mode, Status.WARN,
            f"transform is intact but SLOW: {len(slow)} of {len(rows)} forced "
            f"release(s) alarmed later than {FORCED_TRANSFORM_LATENCY_WARN_S}s "
            f"(worst {worst_s:.0f}s)",
            detail=(
                f"slowest: {slow[0][0]} @ {slow[0][1]} took {float(slow[0][3]):.0f}s. "
                "Every event matched, so an absence-only check reads green here; "
                "normal transform latency is 25-36s. ⚠️Confound: if the host "
                "slept between the lease event and the alarm the delay is real "
                "but not Sentinel's fault — check pmset -g log before treating "
                "this as a Sentinel defect."
            ),
        )

    if recent:
        latency_note = (f"worst latency {worst_s:.0f}s over {len(recent)} "
                        f"event(s) in {FORCED_TRANSFORM_LATENCY_DAYS}d")
    else:
        latency_note = (f"no forced releases in the last "
                        f"{FORCED_TRANSFORM_LATENCY_DAYS}d, so latency is "
                        "unjudged this window")
    return CheckResult(
        name, mode, Status.PASS,
        f"{len(matched)}/{len(rows)} real forced release(s) in "
        f"{FORCED_TRANSFORM_DAYS}d each produced a sentinel finding "
        f"({latency_note})",
        detail=("Transform invariant holds, so a quiet finding stream is "
                "quiet, not broken."),
    )


# ---------------------------------------------------------------------------
# PR owner footer
# ---------------------------------------------------------------------------

_OWNER_FOOTER = re.compile(
    r"UNITARES agent:\s*([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})",
    re.IGNORECASE,
)
_AGENT_BRANCH_PREFIXES = Path(__file__).with_name("agent_branch_prefixes.txt")
_GITHUB_REMOTE = re.compile(r"github\.com[:/]+([^/\s]+/[^/\s]+?)(?:\.git)?/?$")


def _github_runner() -> str | None:
    """The App runner, which a launchd PATH may not include."""
    found = shutil.which("unitares-github")
    if found:
        return found
    fallback = Path.home() / ".local" / "bin" / "unitares-github"
    return str(fallback) if fallback.exists() else None


def _open_agent_prs(runner: str, repo_root: Path) -> list[dict] | None:
    try:
        prefixes = tuple(p + "/" for p in _AGENT_BRANCH_PREFIXES.read_text(encoding="utf-8").splitlines() if p)
        if not prefixes:
            return None
        url = subprocess.run(
            ["git", "-C", str(repo_root), "remote", "get-url", "origin"],
            capture_output=True, text=True, timeout=10, check=True,
        ).stdout.strip()
        match = _GITHUB_REMOTE.search(url)
        if not match:
            return None
        out = subprocess.run(
            [runner, "--read-only", "--", "gh", "pr", "list",
             "--repo", match.group(1), "--state", "open", "--limit", "200",
             "--json", "number,headRefName,body"],
            cwd=repo_root, capture_output=True, text=True, timeout=60, check=True,
        ).stdout
        prs = json.loads(out)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return [p for p in prs if str(p.get("headRefName", "")).startswith(prefixes)]


def check_pr_owner_footer(db_url: str, repo_root: Path) -> CheckResult:
    """Can a later session find the opening author attribution on every open agent PR?

    The contract ends every agent PR body with ``UNITARES agent: <uuid>`` so a
    later session can find the opening author attribution and check it against
    the server (delivery handovers record ``Delivery mode: manual`` and grant
    comments separately). Local sessions get it stamped by the App runner. Hosted
    cloud sessions type it by hand, so it goes missing or names an identity the
    server never minted. This reads open PRs under registered client prefixes:
    attribution matters while a PR is open, and a merged PR is already landed.

    A footer uuid can resolve and still be the wrong session (one mobile-app
    identity footered cloud PRs on three days in October 2026); the detail
    lists the uuids so a reader can check that, but nothing here judges it.
    SKIPs on a host without the App runner.
    """
    name, mode = "pr_owner_footer", "operator"
    runner = _github_runner()
    if runner is None:
        return CheckResult(name, mode, Status.SKIP,
                           "no unitares-github runner on this host")
    prs = _open_agent_prs(runner, repo_root)
    if prs is None:
        return CheckResult(name, mode, Status.WARN,
                           "could not list open PRs through the App runner",
                           detail="the footer check did not run; this is not a pass")
    if not prs:
        return CheckResult(name, mode, Status.PASS, "no open agent PRs")

    missing: list[int] = []
    footers: dict[str, list[int]] = {}
    for pr in prs:
        uuids = {u.lower() for u in _OWNER_FOOTER.findall(pr.get("body") or "")}
        if not uuids:
            missing.append(pr["number"])
        for uuid in uuids:
            footers.setdefault(uuid, []).append(pr["number"])

    unknown: dict[str, list[int]] = {}
    if footers:
        listed = ",".join(f"'{u}'" for u in sorted(footers))
        rows = _psql_rows(db_url, (
            "SELECT agent_id::text FROM core.identities "
            f"WHERE agent_id::text IN ({listed})"
        ))
        if rows is None:
            return CheckResult(name, mode, Status.WARN,
                               "could not read core.identities",
                               detail="footer uuids were not checked; this is not a pass")
        known = {r[0].lower() for r in rows if r}
        unknown = {u: n for u, n in footers.items() if u not in known}

    owners = "; ".join(f"{u[:8]}: #{', #'.join(map(str, sorted(n)))}"
                       for u, n in sorted(footers.items()))
    if not missing and not unknown:
        return CheckResult(name, mode, Status.PASS,
                           f"{len(prs)} open agent PR(s), every footer resolves",
                           detail=owners)
    problems = []
    if missing:
        problems.append("no footer: #" + ", #".join(map(str, sorted(missing))))
    if unknown:
        problems.append("footer uuid unknown to the server: " + "; ".join(
            f"{u} (#{', #'.join(map(str, sorted(n)))})"
            for u, n in sorted(unknown.items())))
    return CheckResult(
        name, mode, Status.WARN,
        f"{len(missing) + sum(len(n) for n in unknown.values())} open agent "
        "PR(s) without a resolvable owner footer",
        detail=" | ".join(problems + ([f"owners: {owners}"] if owners else [])),
    )


# ---------------------------------------------------------------------------
# Local model endpoint
# ---------------------------------------------------------------------------


def _local_inference_env(repo_root: Path):
    """``src.local_inference_env`` (stdlib only), or None if it cannot load.

    The doctor reads the same resolver and alias table as the server, so it
    cannot describe a different endpoint than the one the server would use.
    It sees THIS process's environment: run it where the server's settings are
    exported (a source install's shell), or it reports what it can see.
    """
    try:
        if str(repo_root) not in sys.path:
            sys.path.insert(0, str(repo_root))
        from src import local_inference_env
        return local_inference_env
    except Exception:
        return None


#: The agent orchestrator's control surface (elixir/agent_orchestrator).
ORCHESTRATOR_URL_ENV = "AGENT_ORCHESTRATOR_URL"
ORCHESTRATOR_TOKEN_ENV = "AGENT_ORCHESTRATOR_BEARER_TOKEN"
#: The optional second bearer a write-capable profile asks for (http_auth.ex).
#: Only its name is used here: the orchestrator reports whether it is set.
ORCHESTRATOR_WRITE_TOKEN_ENV = "AGENT_ORCHESTRATOR_WRITE_BEARER_TOKEN"
DEFAULT_ORCHESTRATOR_URL = "http://127.0.0.1:8789"
#: What scripts/ops/orchestrator-profiles.py records beside each file it
#: writes (INPUTS_SUFFIX there).
PROFILES_INPUTS_SUFFIX = ".inputs.json"
#: A file written just before the check is loaded within the orchestrator's
#: reload interval (profiles.ex @default_reload_ms, 5 s); wait that once.
PROFILES_RELOAD_WAIT_S = 6.0


def _orchestrator_bearer() -> str | None:
    """The orchestrator's bearer from this process, else from the explicitly
    selected secrets file, read as KEY=VALUE lines (never sourced), the last
    assignment winning as it would in the shell that sources it."""
    token = os.environ.get(ORCHESTRATOR_TOKEN_ENV, "").strip()
    if token:
        return token
    secrets = resolve_secrets_file()
    if secrets is None:
        return None
    try:
        text = secrets.read_text(encoding="utf-8")
    except OSError:
        return None
    found = None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, sep, value = line.partition("=")
        if not sep or key.strip() != ORCHESTRATOR_TOKEN_ENV:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        found = value or None
    return found


def _orchestrator_health(url: str, token: str) -> dict:
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(request, timeout=5) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _run_replay(argv: list[str]) -> subprocess.CompletedProcess:
    # An empty environment but PATH, as start.sh runs the generator.
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    return subprocess.run(argv, env=env, capture_output=True, text=True, timeout=60)


def _file_sha256(path: str) -> str | None:
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return None


def _profiles_freshness(file: str, digest: str, *, run) -> tuple[Status, str]:
    """Whether the loaded profiles are the file on disk, and the file is what
    its recorded inputs generate today."""
    on_disk = _file_sha256(file)
    if on_disk is None:
        return Status.FAIL, f"the loaded profiles file {file} cannot be read"
    if on_disk != digest:
        return Status.FAIL, (
            f"{file} is not what the orchestrator loaded (sha256 {on_disk[:12]} on disk, "
            f"{digest[:12]} loaded)"
        )
    inputs_path = f"{file}{PROFILES_INPUTS_SUFFIX}"
    try:
        inputs = json.loads(Path(inputs_path).read_text(encoding="utf-8"))
        generator = Path(inputs["repo_root"]) / "scripts" / "ops" / "orchestrator-profiles.py"
        python = inputs["python"]
    except FileNotFoundError:
        return Status.WARN, (
            f"no {Path(inputs_path).name} beside the file, so its freshness cannot be "
            "checked: it was written by hand or by a generator that records no inputs. "
            "Regenerate it through start.sh (AGENT_ORCHESTRATOR_PROFILES_GENERATE=1)"
        )
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return Status.WARN, f"cannot read {inputs_path} ({type(exc).__name__})"
    recorded_out = inputs.get("out")
    if not (isinstance(recorded_out, str)
            and os.path.realpath(recorded_out) == os.path.realpath(file)):
        # A replay checks the file the record names, so a record copied
        # beside another file would vouch for the wrong one.
        return Status.WARN, (
            f"{Path(inputs_path).name} records {recorded_out!r}, not the loaded file {file}, "
            "so freshness cannot be checked; regenerate the file where it is loaded"
        )
    replay = [python, "-I", str(generator), "--replay", inputs_path]
    try:
        result = run([*replay, "--check"])
    except (OSError, subprocess.SubprocessError) as exc:
        return Status.WARN, f"cannot run the generator ({type(exc).__name__})"
    # The generator's verdict is its exit status and the end of its last
    # line; the path before it is the operator's and may say anything.
    lines = result.stdout.strip().splitlines()
    verdict = lines[-1] if lines else ""
    if result.returncode == 0 and verdict.endswith(" is current"):
        return Status.PASS, "the loaded profiles match a fresh generation"
    if result.returncode == 1 and verdict.endswith(" is stale"):
        return Status.FAIL, (
            "the loaded profiles differ from a fresh generation from their recorded "
            "inputs (an input changed: the inference hosts file, the server's settings, "
            "a CLI, or the generator); regenerate with: " + shlex.join(replay)
        )
    tail = (result.stderr or result.stdout).strip().splitlines()[-1:] or ["no output"]
    return Status.WARN, f"the generator could not check the file: {tail[0][:200]}"


def _profiles_unsettled(profiles: dict) -> bool:
    """A reading the next reload may change: an error, or a file on disk that
    is not the loaded one (written just now, or put back)."""
    file, digest = profiles.get("file"), profiles.get("digest")
    if profiles.get("error"):
        return True
    return isinstance(file, str) and bool(file) and _file_sha256(file) != digest


def check_orchestrator_profiles(*, fetch=_orchestrator_health, run=_run_replay,
                                sleep=time.sleep) -> CheckResult:
    """Are the orchestrator's launch profiles loaded, current and enforced?

    inference-hosts-config-v0 step 4b. A stale profile is a stale egress
    policy, so the loaded set (its digest on the authenticated /v1/health) is
    compared with the file on disk and the file with a fresh generation from
    the inputs recorded beside it. It fails while the orchestrator, which
    regenerates a file the generator owns, cannot (it then refuses profile
    spawns), and warns while an explicit AGENT_ORCHESTRATOR_RAW_SPAWN=allow
    stands beside a profiles file, on profiles whose bound secret is
    unset, and while a profile marked write-capable is loaded with no write
    token configured, so the shared bearer starts it. A reading the next
    reload may
    change is taken again once, a reload interval later, before it counts."""
    name, mode = "orchestrator_profiles", "operator"
    token = _orchestrator_bearer()
    if not token:
        return CheckResult(name, mode, Status.SKIP,
                           f"{ORCHESTRATOR_TOKEN_ENV} not visible; the orchestrator "
                           "extension is not configured for this shell")
    base = (os.environ.get(ORCHESTRATOR_URL_ENV) or DEFAULT_ORCHESTRATOR_URL).rstrip("/")

    def read_profiles():
        health = fetch(f"{base}/v1/health", token)
        if not isinstance(health, dict):
            return None, None
        return health.get("profiles"), health.get("write_token")

    try:
        profiles, write_token = read_profiles()
        if isinstance(profiles, dict) and profiles.get("state") != "off" \
                and _profiles_unsettled(profiles):
            sleep(PROFILES_RELOAD_WAIT_S)
            profiles, write_token = read_profiles()
    except urllib.error.HTTPError as e:
        return CheckResult(name, mode, Status.WARN,
                           f"the orchestrator at {base} answered {e.code}; is the bearer current?")
    except (urllib.error.URLError, OSError, ValueError) as e:
        return CheckResult(name, mode, Status.SKIP,
                           f"the orchestrator at {base} is not reachable ({type(e).__name__})")
    if not isinstance(profiles, dict):
        return CheckResult(name, mode, Status.WARN,
                           "this orchestrator reports no launch-profile state; it predates profiles")
    state = profiles.get("state")
    if state == "off":
        return CheckResult(name, mode, Status.SKIP,
                           "no launch profiles file (AGENT_ORCHESTRATOR_PROFILES_FILE unset)")

    findings: list[tuple[Status, str]] = []
    if state == "invalid":
        findings.append((Status.FAIL, "no profiles are loaded, so every profile spawn is "
                                      f"refused: {profiles.get('error')}"))
    elif profiles.get("error"):
        findings.append((Status.FAIL, "a replacement file does not validate and the last good "
                                      f"set stays in force: {profiles.get('error')}"))
    generation = profiles.get("generation")
    if isinstance(generation, dict) and generation.get("error"):
        findings.append((Status.FAIL, "the orchestrator cannot regenerate the profiles, so it "
                                      f"refuses profile spawns: {generation.get('error')}"))
    if profiles.get("raw_spawn") == "allow":
        findings.append((Status.WARN, "AGENT_ORCHESTRATOR_RAW_SPAWN=allow stands beside the "
                                      "profiles file; remove it once every caller sends profiles"))
    unconfigured = profiles.get("unconfigured") or []
    if unconfigured:
        findings.append((Status.WARN, "unconfigured, so refusing their spawns (a bound secret "
                                      f"is unset in the orchestrator): {', '.join(unconfigured)}"))
    # By the attribute the orchestrator reports, never by a profile's name.
    write_capable = [n for n in profiles.get("write_capable") or [] if isinstance(n, str)]
    if write_capable and write_token != "set":
        findings.append((Status.WARN, f"write-capable, and startable with the shared bearer "
                                      f"({ORCHESTRATOR_WRITE_TOKEN_ENV} is not set in the "
                                      f"orchestrator): {', '.join(write_capable)}"))
    file, digest = profiles.get("file"), profiles.get("digest")
    if state != "invalid" and isinstance(digest, str):
        if isinstance(file, str) and file:
            findings.append(_profiles_freshness(file, digest, run=run))
        else:
            findings.append((Status.WARN, "this orchestrator does not report its profiles "
                                          "file, so freshness is not checked; upgrade it"))

    worst = next((level for level in (Status.FAIL, Status.WARN)
                  if any(status is level for status, _ in findings)), Status.PASS)
    loaded = ", ".join(profiles.get("profiles") or []) or "none"
    managed = isinstance(generation, dict) and generation.get("managed")
    detail = "\n".join([f"loaded: {loaded}", f"file: {file}", f"digest: {digest}",
                        f"raw spawns: {profiles.get('raw_spawn')}",
                        f"write-capable: {', '.join(write_capable) or 'none'}"
                        f" (write token {'set' if write_token == 'set' else 'not set'})",
                        "regenerated by the orchestrator, staleness enforced" if managed
                        else "not regenerated by the orchestrator: staleness is reported only"])
    if worst is Status.PASS:
        message = f"{len(profiles.get('profiles') or [])} launch profiles loaded and current"
    else:
        message = "; ".join(text for status, text in findings if status is worst)
    return CheckResult(name, mode, worst, message, detail)


def check_inference_hosts_file(repo_root: Path) -> CheckResult:
    """Does the operator's inference hosts file load, and what would it configure?

    SKIPs when no file is named (the shipped defaults apply). A named file that
    does not load FAILs with the line or field at fault: the jobs it would
    configure refuse until it loads (inference-hosts-config-v0 2.9). The detail
    lists the effective hosts and job orders.
    """
    name, mode = "inference_hosts_file", "local"
    try:
        if str(repo_root) not in sys.path:
            sys.path.insert(0, str(repo_root))
        from src import inference_config
    except Exception as e:
        return CheckResult(name, mode, Status.SKIP, f"src/inference_config.py could not be loaded ({e})")
    result = inference_config.load()
    detail = "\n".join(inference_config.describe(result))
    if result.state == "defaults":
        return CheckResult(
            name, mode, Status.SKIP,
            f"no inference hosts file named ({inference_config.HOSTS_FILE_ENV}); built-in defaults apply",
            detail)
    if result.state == "error":
        return CheckResult(name, mode, Status.FAIL, f"inference hosts file does not load: {result.error}", detail)
    return CheckResult(name, mode, Status.PASS, f"inference hosts file loads ({result.path})", detail)


def check_model_endpoint(repo_root: Path, timeout: float = 3.0) -> CheckResult:
    """Does the configured model endpoint answer ``GET {base}/models`` and list
    the configured model?

    SKIPs when this environment names no endpoint or model (the server then
    uses Ollama on localhost, which the doctor does not assume is installed)
    and when the endpoint does not answer: an unreachable endpoint is an
    install choice the doctor cannot see, not a broken install.
    """
    name, mode = "model_endpoint", "local"
    lie = _local_inference_env(repo_root)
    if lie is None:
        return CheckResult(name, mode, Status.SKIP, "src/local_inference_env.py could not be loaded")

    def _named(new: str) -> bool:
        return any(
            os.environ.get(n, "").strip()
            for n in (new, *(a.old for a in lie.aliases_for(new)))
        )

    base_named = _named(lie.MODEL_BASE_URL_ENV)
    model_named = _named(lie.MODEL_ENV)
    if not (base_named or model_named):
        return CheckResult(
            name, mode, Status.SKIP,
            f"no model endpoint configured here (set {lie.MODEL_BASE_URL_ENV} and "
            f"{lie.MODEL_ENV}; the server default is {lie.DEFAULT_MODEL_BASE_URL})",
        )

    base = lie.model_base_url()
    model = lie.default_local_model()
    shown = lie.display_url(base)
    privacy = lie.classify_endpoint(base).privacy
    try:
        # Reach the endpoint the way the server does: a local one directly,
        # ignoring HTTP_PROXY, or a healthy local model can read as down.
        opener = lie.direct_urlopen if privacy == lie.LOCAL else urllib.request.urlopen
        with opener(base + "/models", timeout=timeout) as resp:
            payload = json.load(resp)
    except (urllib.error.URLError, OSError, ValueError) as e:
        # A named endpoint that does not answer is a problem with the
        # configuration the operator chose (consult and reviews cannot work),
        # not an optional feature left off, so it warns rather than skips.
        return CheckResult(
            name, mode, Status.WARN,
            f"{shown}/models did not answer; the configured model server is "
            "unreachable, so consult and local reviews cannot use it",
            detail=str(e),
        )
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list):
        return CheckResult(
            name, mode, Status.WARN,
            f"{shown}/models answered, but not with an OpenAI-compatible model list",
            detail=f"{lie.MODEL_BASE_URL_ENV} must be the base URL including /v1",
        )
    ids = sorted({m.get("id") for m in data if isinstance(m, dict) and isinstance(m.get("id"), str)})
    if not model_named:
        return CheckResult(
            name, mode, Status.WARN,
            f"{shown} answers, but no model is named, so consult and local "
            "reviews refuse with MODEL_NOT_CONFIGURED",
            detail=f"set {lie.MODEL_ENV} to one of: {', '.join(ids[:10]) or '(none listed)'}",
        )
    if model not in ids:
        return CheckResult(
            name, mode, Status.WARN,
            f"{shown} does not list {model}",
            detail=f"listed: {', '.join(ids[:10]) or '(none)'}",
        )
    return CheckResult(
        name, mode, Status.PASS,
        f"{shown} lists {model} (endpoint classified {privacy})",
    )


def check_model_setting_alias(repo_root: Path, old: str) -> "CheckResult | None":
    """One INFO line while an older setting name is in use; nothing otherwise."""
    lie = _local_inference_env(repo_root)
    if lie is None:
        return None
    for alias in lie.SETTING_ALIASES:
        if alias.old == old and os.environ.get(old, "").strip():
            return CheckResult(
                f"setting_alias:{old}", "local", Status.INFO,
                f"{old} is an alias of {alias.new} until v{alias.removed_in}; "
                f"rename it to {alias.new}",
            )
    return None


def _model_alias_checks(repo_root: Path) -> list[Check]:
    lie = _local_inference_env(repo_root)
    if lie is None:
        return []
    return [
        Check(f"setting_alias:{a.old}", "local",
              lambda old=a.old: check_model_setting_alias(repo_root, old))
        for a in lie.SETTING_ALIASES
    ]


def build_checks(
    repo_root: Path,
    db_url: str,
    redis_url: str = "",
) -> list[Check]:
    loaded_cache: dict[str, set[str]] = {}

    def loaded() -> set[str]:
        if "v" not in loaded_cache:
            loaded_cache["v"] = _launchctl_loaded()
        return loaded_cache["v"]

    return [
        Check("python_version", "local", check_python_version),
        Check("postgres_running", "local", lambda: check_postgres_running(db_url)),
        Check("redis_continuity", "local", lambda: check_redis_continuity(redis_url, repo_root=repo_root, db_url=db_url)),
        Check("governance_database", "local", lambda: check_governance_database(db_url)),
        Check("pg_extensions", "local", lambda: check_pg_extensions(db_url)),
        Check("schema_migrations", "local", lambda: check_schema_migrations(db_url, repo_root)),
        Check("column_drift", "local", lambda: check_column_drift(db_url, repo_root)),
        # Companion to the above: column_drift catches code naming a column the
        # DB lacks, this one catches the DB lacking an enforcement rule the
        # migrations claim to have installed. Neither sees the other's case.
        Check("constraint_drift", "local",
              lambda: check_constraint_drift(db_url, repo_root)),
        # Cause detector under both of the above: they each know one DDL family
        # and notice when that kind of change went missing, this one notices
        # when the applied bytes and the file stopped agreeing at all.
        Check("migration_checksum_drift", "local",
              lambda: check_migration_checksum_drift(db_url, repo_root)),
        Check("elixir_deprecated_scheme_lint", "local",
              lambda: check_elixir_deprecated_scheme_lint(db_url, repo_root)),
        Check("elixir_scheme_grammar_lint", "local",
              lambda: check_elixir_scheme_grammar_lint(db_url, repo_root)),
        Check("dockerfile_pinned_tags", "local",
              lambda: check_dockerfile_pinned_tags(repo_root)),
        Check("flags_catalog_fresh", "local",
              lambda: check_flags_catalog_fresh(repo_root)),
        Check("tool_edge_index_fresh", "local",
              lambda: check_tool_edge_index_fresh(repo_root)),
        Check("tool_reference_fresh", "local",
              lambda: check_tool_reference_fresh(repo_root)),
        Check("class_anchors_fresh", "local",
              lambda: check_class_anchors_fresh(repo_root)),
        Check("anchor_directory", "local", check_anchor_dir),
        Check("secrets_file", "local", check_secrets_file),
        Check("model_endpoint", "local", lambda: check_model_endpoint(repo_root)),
        Check("inference_hosts_file", "local", lambda: check_inference_hosts_file(repo_root)),
        *_model_alias_checks(repo_root),
        Check("http_listening", "operator", check_http_listening),
        Check("http_health", "operator", check_http_health),
        Check("background_task_failures", "operator", check_background_task_failures),
        Check("mcp_route_gate", "operator", check_mcp_route_gate),
        Check("orchestrator_profiles", "operator", check_orchestrator_profiles),
        Check("pid_file", "operator",
              lambda: check_pid_file(repo_root, GOVERNANCE_LAUNCHD_LABEL in loaded(),
                                     launchd_host=_governance_under_launchd(loaded()))),
        Check("launchagent_loaded", "operator", lambda: check_launchagent(loaded())),
        Check("resident_agents", "operator", lambda: check_resident_agents(loaded())),
        Check("ipv6_sidecar", "operator", lambda: check_ipv6_sidecar(loaded())),
        Check("host_binary_currency", "operator", check_host_binary_currency),
        Check("failure_label_live", "operator", lambda: check_failure_label_live(db_url)),
        Check("checkin_stream_live", "operator", lambda: check_checkin_stream_live(db_url)),
        Check("resident_checkin_stale", "operator", lambda: check_resident_checkin_stale(db_url)),
        Check("immortal_lease", "operator", lambda: check_immortal_lease(db_url)),
        Check("grounding_stage_live", "operator", lambda: check_grounding_stage_live(db_url)),
        Check("verification_floor_shadow_recorded", "operator",
              lambda: check_verification_floor_shadow_recorded(db_url)),
        Check("cold_start_pause_canary", "operator",
              lambda: check_cold_start_pause_canary(db_url)),
        Check("label_join_overlap", "operator", lambda: check_label_join_overlap(db_url)),
        Check("signal_degeneracy", "operator", lambda: check_signal_degeneracy(db_url)),
        Check("anchor_all_positive_generator", "operator",
              lambda: check_anchor_all_positive_generator(db_url)),
        Check("finding_producer_live", "operator",
              lambda: check_finding_producer_live(db_url)),
        # Companion to the above: that one catches DIED, this one catches
        # NEVER-BORN. Neither sees the other's case.
        Check("producer_never_reported", "operator",
              lambda: check_producer_never_reported(db_url, repo_root)),
        # Reads the UPSTREAM substrate and asserts the transform, the only
        # thing that separates a quiet finding stream from a broken alarm path.
        Check("forced_release_transform", "operator",
              lambda: check_forced_release_transform(db_url)),
        # Hosted cloud sessions type the owner footer by hand; this is the only
        # place a missing or unminted one is noticed.
        Check("pr_owner_footer", "operator",
              lambda: check_pr_owner_footer(db_url, repo_root)),
    ]


def run_checks(checks: list[Check], mode: str) -> list[CheckResult]:
    selected = [c for c in checks if mode == "all" or c.mode == mode]
    results = []
    for c in selected:
        try:
            result = c.fn()
            # A check with nothing to say (an unused alias) returns None.
            if result is not None:
                results.append(result)
        except Exception as e:  # never crash the whole run
            results.append(CheckResult(c.name, c.mode, Status.FAIL,
                                       "check raised exception", detail=repr(e)))
    return results


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------

_GLYPH = {
    Status.PASS: ("✓", "\033[32m"),
    Status.FAIL: ("✗", "\033[31m"),
    Status.WARN: ("⚠", "\033[33m"),
    Status.SKIP: ("·", "\033[90m"),
    Status.INFO: ("i", "\033[36m"),
}
_RESET = "\033[0m"


def render_text(results: list[CheckResult], use_color: bool) -> str:
    lines = []
    by_mode: dict[str, list[CheckResult]] = {}
    for r in results:
        by_mode.setdefault(r.mode, []).append(r)
    for mode in ("local", "operator"):
        if mode not in by_mode:
            continue
        lines.append(f"\n=== {mode} ===")
        for r in by_mode[mode]:
            glyph, color = _GLYPH[r.status]
            prefix = f"{color}{glyph}{_RESET}" if use_color else glyph
            lines.append(f"  {prefix} {r.name}: {r.message}")
            if r.detail:
                lines.append(f"      {r.detail}")
    fails = sum(1 for r in results if r.status == Status.FAIL)
    warns = sum(1 for r in results if r.status == Status.WARN)
    passes = sum(1 for r in results if r.status == Status.PASS)
    lines.append(f"\n{passes} pass · {fails} fail · {warns} warn")
    return "\n".join(lines)


def exit_code(results: list[CheckResult]) -> int:
    return 1 if any(r.status == Status.FAIL for r in results) else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--mode", choices=("local", "operator", "all"), default="all")
    parser.add_argument("--json", action="store_true", help="emit JSON instead of text")
    parser.add_argument("--no-color", action="store_true")
    parser.add_argument("--db-url", default=os.environ.get("DB_POSTGRES_URL", DEFAULT_DB_URL))
    parser.add_argument("--redis-url", default=os.environ.get("REDIS_URL", ""))
    parser.add_argument(
        "--attest", action="store_true",
        help="emit this database's schema attestation (digest + coverage) as "
             "JSON and exit. Two deployments compare digests to establish that "
             "they carry the same schema contract; neither consults the other, "
             "and a digest whose coverage is partial is a weaker claim — read "
             "fully_anchored before treating equality as agreement.",
    )
    args = parser.parse_args(argv)

    repo_root = Path(__file__).resolve().parent.parent.parent

    if args.attest:
        applied = _parse_schema_migration_rows(
            subprocess.run(
                ["psql", args.db_url, "-Atqc",
                 "SELECT version || '|' || name FROM core.schema_migrations "
                 "ORDER BY version"],
                capture_output=True, text=True, timeout=10,
            ).stdout
        )
        print(json.dumps(
            schema_attestation(applied, _query_applied_checksums(args.db_url)),
            indent=2,
        ))
        return 0

    checks = build_checks(repo_root, args.db_url, args.redis_url)
    results = run_checks(checks, args.mode)

    if args.json:
        payload = {
            "mode": args.mode,
            "results": [
                {**asdict(r), "status": r.status.value} for r in results
            ],
            "exit_code": exit_code(results),
        }
        print(json.dumps(payload, indent=2))
    else:
        use_color = not args.no_color and sys.stdout.isatty()
        print(render_text(results, use_color))

    return exit_code(results)


if __name__ == "__main__":
    sys.exit(main())
