"""POST /v1/file-claims/check: who has declared these files, for an edit hook.

The answer is that of ``file_claim(action='check')``. A hook asks before every
edit, so this calls that check directly: the read is not recorded as tool use
and does not count as the agent's activity.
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
