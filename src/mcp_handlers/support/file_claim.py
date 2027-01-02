"""file_claim: say which files you are working on, and see who else has said so."""

from __future__ import annotations

from typing import Any, Dict, Sequence

from mcp.types import TextContent

from src import agent_file_claims as claims
from src.logging_utils import get_logger

from ..context import (
    get_context_agent_id,
    get_context_client_session_id,
    get_csid_injected_source,
    get_session_proof_origin,
    get_session_resolution_source,
)
from ..decorators import action_router
from ..identity.session import READ_PROOF_TRANSPORT_SOURCES
from ..utils import error_response, success_response

logger = get_logger(__name__)

_NEEDS_PROOF = "This needs an identity you prove on the call: pass the client_session_id that start_session returned."
_COVERAGE = "Shows declared claims only. Work nobody declared, and other spellings of a path, do not appear."


_SESSION_ARGUMENT = frozenset({"explicit_client_session_id", "explicit_client_session_id_scoped"})
# Several agents can share the rest: a connection's Mcp-Session-Id, an
# X-Client-Id or OAuth client, an address. A new source is refused until listed.
_NAMES_ONE_AGENT = _SESSION_ARGUMENT | READ_PROOF_TRANSPORT_SOURCES | {"continuity_token", "operator_token"}


def _caller() -> str | None:
    """The agent the caller proved it is; an inferred binding may be a neighbour's."""
    if get_session_proof_origin() != "caller_asserted":
        return None
    source = get_session_resolution_source()
    if source in _SESSION_ARGUMENT:
        # REST copies a session header into the arguments; judge the header.
        source = get_csid_injected_source() or source
    # No source: REST matched a named agent_id against the caller's own session.
    if source is not None and source not in _NAMES_ONE_AGENT:
        return None
    return get_context_agent_id()


def _shown(row: Dict[str, Any], caller: str) -> Dict[str, Any]:
    return {
        "path": row["path"],
        "holder": {"uuid": row["holder_id"], "name": row["holder_name"]},
        "yours": row["holder_id"] == caller,
        "reason": row["reason"],
        "work": row["work"],
        "claimed_at": row["claimed_at"].isoformat(),
        "expires_at": row["expires_at"].isoformat(),
    }


async def _with_connection(operation: Any) -> Any:
    from src.db import get_db

    async with get_db().acquire() as conn:
        return await operation(conn)


def _unavailable(exc: Exception) -> Sequence[TextContent]:
    if type(exc).__name__ == "UndefinedTableError":
        return [error_response(
            "File claims are not available on this server: its database does not have migration 088 yet. Nothing was recorded.",
            error_code="FILE_CLAIMS_UNAVAILABLE",
        )]
    logger.warning("file_claim failed", exc_info=exc)
    return [error_response(
        "File claims could not be read or changed. Do not take this as meaning the files are unclaimed.",
        error_code="FILE_CLAIMS_ERROR",
    )]


async def handle_check_file_claims(arguments: Dict[str, Any]) -> Sequence[TextContent]:
    caller = _caller()
    work = (arguments.get("work") or "").strip() or None
    try:
        paths = claims.normalize_paths(arguments["paths"]) if arguments.get("paths") is not None else None
    except ValueError as exc:
        return [error_response(str(exc), error_code="INVALID_PATHS")]
    if caller is None and (paths is None or work is not None):
        return [error_response(
            "Without a proven identity, check answers only about paths you name. " + _NEEDS_PROOF,
            error_code="IDENTITY_REQUIRED",
        )]
    try:
        rows, more = await _with_connection(lambda conn: claims.active(conn, paths=paths, work=work))
    except Exception as exc:
        return _unavailable(exc)
    if caller is None:
        # Holders, reasons and other paths describe private work.
        shown = [{"path": row["path"], "expires_at": row["expires_at"].isoformat()} for row in rows]
    else:
        shown = [_shown(row, caller) for row in rows]
    return success_response({
        "claims": shown,
        "has_more": more,
        "message": f"{len(shown)} declared claim(s)." if shown else "No declared claims.",
        "coverage": _COVERAGE,
    })


async def handle_claim_files(arguments: Dict[str, Any]) -> Sequence[TextContent]:
    caller = _caller()
    if caller is None:
        return [error_response(_NEEDS_PROOF, error_code="IDENTITY_REQUIRED")]
    reason = (arguments.get("reason") or "").strip()
    if not reason:
        return [error_response("Say what you are changing in reason; other agents read it.", error_code="REASON_REQUIRED")]
    try:
        paths = claims.normalize_paths(arguments.get("paths"))
    except ValueError as exc:
        return [error_response(str(exc), error_code="INVALID_PATHS")]
    try:
        result = await _with_connection(lambda conn: claims.claim(
            conn, paths=paths, holder=caller,
            session=claims.session_hash(get_context_client_session_id()),
            reason=reason, work=(arguments.get("work") or "").strip() or None,
            ttl_minutes=int(arguments.get("ttl_minutes") or 30),
            override=bool(arguments.get("override")),
        ))
    except Exception as exc:
        return _unavailable(exc)
    if not result["claimed"]:
        return success_response({
            "claimed": False,
            "conflicts": [_shown(row, caller) for row in result["conflicts"]],
            "message": "Nothing was claimed: another agent has one or more of these files.",
            "next_action": "Work on something else, wait for expires_at, or claim again with override=true if that work is finished or abandoned.",
        })
    related = result["related"]
    return success_response({
        "claimed": True,
        "paths": paths,
        "expires_at": result["expires_at"].isoformat(),
        "overridden": [_shown(row, caller) for row in result["overridden"]],
        **({
            "related_claims": [_shown(row, caller) for row in related],
            "has_more_related": result["more_related"],
        } if related else {}),
        "message": (
            "Files claimed. Other agents declared the same work label. Coordinate before editing."
            if related else "Other agents can see this claim. It does not stop them from editing."
        ),
        "next_action": "Release when done: file_claim(action='release', paths=[...]), or all=true for every claim of this session. Claim again to extend.",
    })


async def handle_release_file_claims(arguments: Dict[str, Any]) -> Sequence[TextContent]:
    caller = _caller()
    if caller is None:
        return [error_response(_NEEDS_PROOF, error_code="IDENTITY_REQUIRED")]
    everything = bool(arguments.get("all"))
    if everything == (arguments.get("paths") is not None):
        return [error_response("Pass either paths or all=true.", error_code="INVALID_PATHS")]
    session = claims.session_hash(get_context_client_session_id())
    if everything and session is None:
        # A header can prove the agent without naming its session. all=true
        # would then miss this session's claims or end another's.
        return [error_response(
            "all=true ends the claims of one session, so it needs your client_session_id. Pass it, or name the paths.",
            error_code="SESSION_REQUIRED",
        )]
    try:
        paths = None if everything else claims.normalize_paths(arguments["paths"])
    except ValueError as exc:
        return [error_response(str(exc), error_code="INVALID_PATHS")]
    try:
        ended = await _with_connection(lambda conn: claims.release(
            conn, holder=caller, paths=paths, session=session,
        ))
    except Exception as exc:
        return _unavailable(exc)
    return success_response({
        "released": ended,
        "not_held": [path for path in paths or [] if path not in ended],
        "message": f"Released {len(ended)} claim(s).",
    })


handle_file_claim = action_router(
    "file_claim",
    actions={
        "check": handle_check_file_claims,
        "claim": handle_claim_files,
        "release": handle_release_file_claims,
    },
    timeout=15.0,
    description="Say which files you are working on, and see what other agents have claimed",
    default_action="check",
    pre_onboard_actions={"check"},
    examples=[
        "file_claim(action='claim', paths=['/srv/app/client.py'], reason='fixing the connection pool')",
        "file_claim(action='check', paths=['/srv/app/client.py'])",
        "file_claim(action='release', all=true)",
    ],
)
