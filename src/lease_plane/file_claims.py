"""File claims for the server that ``unitares`` runs: who is editing which file.

The coding-agent plugin claims a file before an edit and lets it go afterwards.
It asks ``127.0.0.1:8788``, where the BEAM lease plane (``elixir/lease_plane``)
answers in the larger installs. A single install has no BEAM, so its own server
answers there, with the same table, replies and bearer.

Only the four requests the plugin makes are here (claim, keep, release, look
up), and only for files. Presence, handoffs and governed effects stay with the
BEAM lease plane.

The top of this module imports only the standard library: ``src.lease_plane``
loads it for every caller of that package.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import functools
import hmac
import json
import logging
import os
import socket
import tempfile
from typing import Any, AsyncIterator
import uuid

logger = logging.getLogger(__name__)

PROTOCOL_VERSION = "v1.0"
# The names and defaults that docker-compose.yml gives the BEAM lease plane. The
# bearer is published, so it proves nothing: loopback is the boundary, and the
# header keeps web pages out, which cannot send it without permission.
DEFAULT_PORT = 8788
DEFAULT_BEARER = "unitares-local-lease-plane"
MAX_TTL_S = 3600
MAX_PATH = 4096

_COLUMNS = """
    lease_id::text AS lease_id, surface_id, surface_kind,
    holder_agent_uuid::text AS holder_agent_uuid, holder_issuer, holder_subject,
    holder_class, holder_kind, holder_pid, heartbeat_required, intent,
    acquired_at, expires_at, last_heartbeat_at, released_at, release_reason,
    audit_session, original_ttl_s, earned_status
"""


class ClaimRequestError(ValueError):
    """The request is malformed; the message says how."""


# --- the claims themselves ----------------------------------------------------


@functools.cache
def _names_ignore_case() -> bool:
    with tempfile.TemporaryDirectory(prefix="unitares-case-") as folder:
        open(os.path.join(folder, "PROBE"), "w").close()
        return os.path.exists(os.path.join(folder, "probe"))


def file_key(surface_id: Any) -> str:
    """One name per file, as ``unitares_sdk.lease_plane.canonicalize`` gives it."""
    if not isinstance(surface_id, str) or not surface_id.startswith("file:///"):
        raise ClaimRequestError("surface_id must be file:// and an absolute path; only files can be claimed here")
    if "\x00" in surface_id or len(surface_id) > MAX_PATH:
        raise ClaimRequestError("surface_id is too long or contains a NUL byte")
    # Twice: on macOS one pass can leave /var for /private/var.
    path = os.path.realpath(os.path.realpath(surface_id.removeprefix("file://")))
    return "file://" + (path.lower() if _names_ignore_case() else path)


def _public(row: Any) -> dict[str, Any]:
    return {name: value.isoformat() if hasattr(value, "isoformat") else value for name, value in dict(row).items()}


async def _record(conn: Any, event: str, row: Any, payload: dict[str, Any] | None = None) -> None:
    await conn.execute(
        """
        INSERT INTO lease_plane.lease_plane_events
          (event_type, lease_id, surface_id, surface_kind, holder_agent_uuid,
           holder_class, advisory_mode, payload, earned_status)
        VALUES ($1, $2::text::uuid, $3, $4, $5::text::uuid, $6, true, $7::text::jsonb, $8)
        """,
        event, row["lease_id"], row["surface_id"], row["surface_kind"], row["holder_agent_uuid"],
        row["holder_class"], json.dumps(payload or _public(row)), row["earned_status"],
    )


async def claim(
    conn: Any, *, surface_id: str, holder: str, ttl_s: int,
    pid: str | None = None, intent: str | None = None, session: str | None = None,
) -> tuple[str, Any]:
    """Return ("new" | "same", the claim) or ("held", the other holder's claim)."""
    async with conn.transaction():
        # Another round only when the claim in the way ended between two statements.
        for _ in range(4):
            ended = await conn.fetchrow(
                f"""
                UPDATE lease_plane.surface_leases
                SET released_at = now(), release_reason = 'reaped_remote_ttl'
                WHERE surface_id = $1 AND released_at IS NULL AND expires_at < now()
                RETURNING {_COLUMNS}
                """,
                surface_id,
            )
            if ended is not None:
                await _record(conn, "reaped_remote_ttl", ended)
            row = await conn.fetchrow(
                f"""
                INSERT INTO lease_plane.surface_leases
                  (surface_id, holder_agent_uuid, holder_class, holder_kind, holder_pid,
                   heartbeat_required, intent, expires_at, original_ttl_s, audit_session, earned_status)
                VALUES ($1, $2::text::uuid, 'process_instance', 'remote_heartbeat', $3,
                        true, $4, now() + make_interval(secs => $5::int), $5::int, $6, 'provisional')
                ON CONFLICT (surface_id) WHERE released_at IS NULL DO NOTHING
                RETURNING {_COLUMNS}
                """,
                surface_id, holder, pid, intent, ttl_s, session,
            )
            if row is not None:
                await _record(conn, "acquire", row)
                return "new", row
            row = await conn.fetchrow(
                f"SELECT {_COLUMNS} FROM lease_plane.surface_leases WHERE surface_id = $1 AND released_at IS NULL",
                surface_id,
            )
            if row is None:
                continue
            if row["holder_agent_uuid"] == holder:
                return "same", row
            await _record(conn, "conflict_held_by_other", row, {
                "requested_holder_agent_uuid": holder,
                "held_by_uuid": row["holder_agent_uuid"],
                "expires_at": row["expires_at"].isoformat(),
                "audit_session": session,
            })
            return "held", row
    raise RuntimeError("the file's claim kept changing")


async def keep(conn: Any, lease_id: str) -> bool:
    """Give a claim its full time again. False when it is no longer held."""
    async with conn.transaction():
        row = await conn.fetchrow(
            f"""
            UPDATE lease_plane.surface_leases
            SET expires_at = now() + make_interval(secs => original_ttl_s), last_heartbeat_at = now()
            WHERE lease_id = $1::text::uuid AND released_at IS NULL AND expires_at >= now()
            RETURNING {_COLUMNS}
            """,
            lease_id,
        )
        if row is not None:
            await _record(conn, "renew", row)
    return row is not None


async def release(conn: Any, lease_id: str) -> bool:
    """End a claim. False when it had ended already, by its time running out too."""
    async with conn.transaction():
        row = await conn.fetchrow(
            f"""
            UPDATE lease_plane.surface_leases
            SET released_at = now(), release_reason = 'normal'
            WHERE lease_id = $1::text::uuid AND released_at IS NULL AND expires_at >= now()
            RETURNING {_COLUMNS}
            """,
            lease_id,
        )
        if row is not None:
            await _record(conn, "release", row)
    return row is not None


async def holder(conn: Any, surface_id: str) -> Any:
    """The claim that is in force on a file, or None."""
    return await conn.fetchrow(
        f"""
        SELECT {_COLUMNS} FROM lease_plane.surface_leases
        WHERE surface_id = $1 AND released_at IS NULL AND expires_at >= now()
        """,
        surface_id,
    )


# --- the plugin's requests ----------------------------------------------------


def _uuid(body: dict[str, Any], name: str) -> str:
    try:
        return str(uuid.UUID(body.get(name)))
    except (TypeError, ValueError, AttributeError):
        raise ClaimRequestError(f"{name} must be a UUID") from None


def _text(body: dict[str, Any], name: str) -> str | None:
    value = body.get(name)
    if value is not None and (not isinstance(value, str) or "\x00" in value):
        raise ClaimRequestError(f"{name} must be a string")
    return value


async def _acquire(conn: Any, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    ttl_s = body.get("ttl_s")
    if type(ttl_s) is not int or not 0 < ttl_s <= MAX_TTL_S:
        raise ClaimRequestError(f"ttl_s must be a whole number from 1 to {MAX_TTL_S}")
    outcome, row = await claim(
        conn, surface_id=await asyncio.to_thread(file_key, body.get("surface_id")),
        holder=_uuid(body, "holder_agent_uuid"), ttl_s=ttl_s, pid=_text(body, "holder_pid"),
        intent=_text(body, "intent"), session=_text(body, "audit_session"),
    )
    if outcome != "held":
        return 200, {"ok": True, "lease": _public(row), "idempotent": outcome == "same", "drift_warning": []}
    return 409, {
        "ok": False, "error": "held_by_other", "surface_id": row["surface_id"],
        "blocking_lease_id": row["lease_id"], "held_by_uuid": row["holder_agent_uuid"],
        "expires_at": row["expires_at"].isoformat(), "retry_after_hint_ms": 5000,
    }


async def _keep(conn: Any, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    kept = await keep(conn, _uuid(body, "lease_id"))
    return (200, {"ok": True}) if kept else (404, {"ok": False, "error": "not_found"})


async def _release(conn: Any, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    if body.get("release_reason", "normal") != "normal":
        raise ClaimRequestError("release_reason must be normal")
    ended = await release(conn, _uuid(body, "lease_id"))
    return (200, {"ok": True}) if ended else (404, {"ok": False, "error": "not_found"})


async def _status(conn: Any, query: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    row = await holder(conn, await asyncio.to_thread(file_key, query.get("surface_id")))
    return 200, {"ok": True, "lease": None if row is None else _public(row)}


def build_app(bearer: str) -> Any:
    from starlette.applications import Starlette
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    from src.db import get_db
    from src.services.http_request_parser import (
        MAX_HTTP_SMALL_JSON_BODY,
        HttpToolRequestError,
        read_bounded_json_body,
    )

    expected = f"Bearer {bearer}".encode()

    def reply(code: int, body: dict[str, Any]) -> Any:
        return JSONResponse({**body, "protocol_version": PROTOCOL_VERSION}, status_code=code)

    def endpoint(handler: Any) -> Any:
        async def answer(request: Any) -> Any:
            if not hmac.compare_digest(request.headers.get("authorization", "").encode(), expected):
                return reply(401, {"ok": False, "error": "permission_denied", "reason": "bearer token missing or invalid"})
            if handler is None:
                return reply(200, {"ok": True, "status": "ok"})
            try:
                if request.method == "GET":
                    asked = dict(request.query_params)
                else:
                    asked = await read_bounded_json_body(request, MAX_HTTP_SMALL_JSON_BODY)
                if not isinstance(asked, dict):
                    raise ClaimRequestError("body must be a JSON object")
                async with get_db().acquire() as conn:
                    return reply(*await handler(conn, asked))
            except HttpToolRequestError as exc:
                return reply(exc.status_code, {"ok": False, "error": "schema_invalid"})
            except ValueError as exc:  # Also what is not JSON.
                return reply(422, {"ok": False, "error": "schema_invalid", "detail": str(exc)})
            except Exception:
                logger.exception("file claims: a request failed")
                return reply(503, {"ok": False, "error": "service_unavailable", "reason": "internal error"})
        return answer

    return Starlette(routes=[
        Route("/v1/health", endpoint(None), methods=["GET"]),
        Route("/v1/lease/acquire", endpoint(_acquire), methods=["POST"]),
        Route("/v1/lease/heartbeat", endpoint(_keep), methods=["POST"]),
        Route("/v1/lease/renew", endpoint(_keep), methods=["POST"]),
        Route("/v1/lease/release", endpoint(_release), methods=["POST"]),
        Route("/v1/lease/status", endpoint(_status), methods=["GET"]),
    ])


# --- listening ----------------------------------------------------------------


def _listening_socket(port: int) -> tuple[socket.socket | None, str | None]:
    """Bind loopback ``port`` and return ``(sock, None)``, or ``(None, reason)``."""
    # On macOS a bind to 127.0.0.1 succeeds beside a listener on every address and
    # would take over its local traffic. So ask first whether anyone answers.
    try:
        with socket.socket() as caller:
            caller.settimeout(1)
            if caller.connect_ex(("127.0.0.1", port)) == 0:
                return None, f"port {port} is already in use"
        sock = socket.socket()
    except OSError as exc:
        return None, f"could not bind port {port} ({exc.strerror or exc})"
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", port))
        sock.listen(128)
        sock.setblocking(False)
    except OSError as exc:
        sock.close()
        if exc.errno == errno.EADDRINUSE:
            return None, f"port {port} is already in use"
        return None, f"could not bind port {port} ({exc.strerror or exc})"
    return sock, None


@contextlib.asynccontextmanager
async def answering(*, main_port: int | None = None) -> AsyncIterator[None]:
    """Answer the plugin while the main server runs, on a private database only.

    Never raises for its own trouble: without claims an edit goes ahead.
    """
    from src.db.postgres_backend import embedded_database

    # The plugin's own switch, so that one setting turns claims off on both sides.
    wanted = os.getenv("UNITARES_FILE_LEASES_ENABLED", "1").strip().lower() not in {"0", "false", "off"}
    if not wanted or not embedded_database():
        yield
        return
    raw_port = os.getenv("UNITARES_LEASE_PLANE_HTTP_PORT", "").strip()
    try:
        port = int(raw_port) if raw_port else DEFAULT_PORT
    except ValueError:
        logger.warning(
            "file claims are off: UNITARES_LEASE_PLANE_HTTP_PORT must be a port number (1-65535); got %r",
            raw_port,
        )
        yield
        return
    if not 0 < port < 65536:
        logger.warning(
            "file claims are off: UNITARES_LEASE_PLANE_HTTP_PORT must be a port number (1-65535); got %r",
            raw_port,
        )
        yield
        return
    # The main server binds after this; taking its port would stop it starting.
    if port == main_port:
        logger.warning(
            "file claims are off: port %d is used by the main server; "
            "set UNITARES_LEASE_PLANE_HTTP_PORT to another port",
            port,
        )
        yield
        return
    sock, reason = _listening_socket(port)
    if sock is None:
        logger.warning(
            "file claims are off: %s; set UNITARES_LEASE_PLANE_HTTP_PORT to another port",
            reason,
        )
        yield
        return

    try:
        import uvicorn

        class Beside(uvicorn.Server):
            def capture_signals(self) -> Any:
                return contextlib.nullcontext()  # They are the main server's.

        server = Beside(uvicorn.Config(
            build_app(os.getenv("LEASE_PLANE_BEARER_TOKEN", "").strip() or DEFAULT_BEARER),
            # log_config=None: configuring again would undo the main server's redaction.
            lifespan="off", ws="none", log_config=None, timeout_keep_alive=5, timeout_graceful_shutdown=5,
        ))
        task = asyncio.create_task(server.serve(sockets=[sock]), name="unitares-file-claims")
    except Exception:
        sock.close()
        logger.exception("file claims are off: the listener could not be set up")
        yield
        return
    logger.info("file claims: answering the coding-agent plugin on 127.0.0.1:%d", port)
    try:
        yield
    finally:
        server.should_exit = True
        try:
            await task
        except (SystemExit, Exception):
            logger.exception("file claims: the listener failed")
        # A server told to stop before it had started leaves its socket open.
        sock.close()
