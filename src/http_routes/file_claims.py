"""Dashboard overview and POST /v1/file-claims/check for an edit hook.

The answer is that of ``file_claim(action='check')``. A hook asks before every
edit, so this calls that check directly: the read is recorded neither as tool
use nor in the agent's call patterns.
"""

from __future__ import annotations

import os
from typing import Any

from starlette.responses import JSONResponse

from src.http_routes import access
from src.http_routes.tools import _build_http_tool_response, _execute_http_tool_in_context
from src.logging_utils import get_logger
from src.services.http_request_parser import (
    MAX_HTTP_INGEST_JSON_BODY,
    HttpToolRequestError,
    read_bounded_json_body,
)

logger = get_logger(__name__)


async def http_active_file_claims(request):
    """Dashboard readers see totals. Only operators may enumerate private work."""
    from src import agent_file_claims, dashboard_auth
    from src.db import get_db

    if not access._check_http_auth(request, http_api_token=os.getenv("UNITARES_HTTP_API_TOKEN")):
        return access._http_unauthorized()
    details = (
        dashboard_auth.dashboard_session_authenticated(request)
        or dashboard_auth._operator_token_authorized(request)
    )
    headers = {"Cache-Control": "no-store"}
    try:
        async with get_db().acquire() as conn:
            if not details:
                totals = await conn.fetchrow(
                    """SELECT count(*) AS files, count(DISTINCT holder_id) AS holders
                         FROM core.file_claims
                        WHERE released_at IS NULL AND expires_at > clock_timestamp()"""
                )
                return JSONResponse({"totals": dict(totals)}, headers=headers)
            rows, more = await agent_file_claims.active(conn)
    except Exception as exc:
        logger.warning("Dashboard file claims unavailable (%s)", type(exc).__name__)
        return JSONResponse({"error": "File claims unavailable"}, status_code=503, headers=headers)
    return JSONResponse({
        "claims": [{
            "path": row["path"], "work": row["work"], "reason": row["reason"],
            "holder": (f"{row['holder_name']} ({row['holder_id'][:8]})"
                       if row["holder_name"] else row["holder_id"]),
            "expires_at": row["expires_at"].isoformat(),
        } for row in rows],
        "has_more": more,
    }, headers=headers)


async def _check(_tool_name: str, arguments: dict[str, Any]) -> Any:
    from src.mcp_handlers.support.file_claim import handle_check_file_claims

    return await handle_check_file_claims({"paths": arguments["paths"]})


async def http_check_file_claims(request):
    """Body: ``paths``, and ``client_session_id`` to see holders and reasons."""
    if not access._check_http_auth(request, http_api_token=os.getenv("UNITARES_HTTP_API_TOKEN")):
        return access._http_unauthorized()
    try:
        body = await read_bounded_json_body(request, MAX_HTTP_INGEST_JSON_BODY)
    except HttpToolRequestError as exc:
        return JSONResponse(exc.payload, status_code=exc.status_code)
    except Exception:
        body = None
    if not isinstance(body, dict) or not isinstance(body.get("paths"), list):
        return JSONResponse(
            {"success": False, "error": "Send a JSON object with a list of absolute paths in paths."},
            status_code=422,
        )
    arguments: dict[str, Any] = {"paths": body["paths"]}
    session = body.get("client_session_id")
    if not isinstance(session, str) or not session.strip():
        session = None
    else:
        arguments["client_session_id"] = session
    try:
        result = await _execute_http_tool_in_context(
            request, "file_claim", arguments, session, execute=_check,
        )
    except HttpToolRequestError as exc:
        return JSONResponse(exc.payload, status_code=exc.status_code)
    except Exception:
        logger.warning("file claim check failed", exc_info=True)
        return JSONResponse({"success": False, "error": "File claims could not be read."}, status_code=500)
    return JSONResponse(_build_http_tool_response("file_claim", result))
