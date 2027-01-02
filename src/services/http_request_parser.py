"""Request parsing and client-context inference for the REST tool endpoint."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Mapping, MutableMapping


MAX_HTTP_TOOL_REQUEST_SIZE = 10 * 1024 * 1024
MAX_HTTP_TOOL_ARGUMENTS = 100
# Caps for the other JSON REST routes. Auth and control bodies (passkey
# assertions, hub exchanges, lease and effect proofs) are a few KB; ingest
# bodies (findings, metrics, bridge and observation events) stay well under
# a megabyte.
MAX_HTTP_SMALL_JSON_BODY = 64 * 1024
MAX_HTTP_INGEST_JSON_BODY = 1024 * 1024


@dataclass(frozen=True)
class ParsedHttpToolRequest:
    body: dict[str, Any]
    tool_name: str
    arguments: MutableMapping[str, Any]


class HttpToolRequestError(ValueError):
    """Validation failure carrying the exact REST response contract."""

    def __init__(self, payload: dict[str, Any], *, status_code: int = 400):
        super().__init__(str(payload.get("error") or "Invalid request"))
        self.payload = payload
        self.status_code = status_code


def normalize_http_tool_name(body: Mapping[str, Any], mcp_server_name: str) -> str:
    """Resolve HTTP tool aliases to the canonical dispatch name."""
    tool_name = body.get("name") or body.get("tool_name") or "unknown"
    if not isinstance(tool_name, str) or not tool_name or tool_name == "unknown":
        return "unknown"
    mcp_prefix = f"mcp_{mcp_server_name}_"
    return (
        tool_name[len(mcp_prefix) :] if tool_name.startswith(mcp_prefix) else tool_name
    )


def _body_too_large(max_bytes: int) -> HttpToolRequestError:
    payload: dict[str, Any] = {
        "success": False,
        "error": "Request body too large",
        "max_bytes": max_bytes,
    }
    if max_bytes >= 1024 * 1024:
        payload["max_size_mb"] = max_bytes // (1024 * 1024)
    return HttpToolRequestError(payload, status_code=413)


def validate_http_tool_content_length(
    content_length: str | None, max_bytes: int | None = None
) -> int | None:
    """Validate a declared body length, returning it when present."""
    limit = MAX_HTTP_TOOL_REQUEST_SIZE if max_bytes is None else max_bytes
    if content_length is None:
        return None
    try:
        size = int(content_length)
    except (TypeError, ValueError):
        raise HttpToolRequestError(
            {"success": False, "error": "Invalid Content-Length header"}
        )
    if size < 0:
        raise HttpToolRequestError(
            {"success": False, "error": "Invalid Content-Length header"}
        )
    if size > limit:
        raise _body_too_large(limit)
    return size


async def read_bounded_json_body(request: Any, max_bytes: int | None = None) -> Any:
    """Read and decode JSON while enforcing the byte cap on the actual stream.

    ``Content-Length`` is only an early rejection hint. Chunked requests and
    requests with a missing declaration are counted as they arrive so Starlette
    never buffers an arbitrarily large body before this boundary can reject it.
    ``max_bytes`` defaults to the REST tool cap; routes with small bodies pass
    a tighter one.
    """
    limit = MAX_HTTP_TOOL_REQUEST_SIZE if max_bytes is None else max_bytes
    validate_http_tool_content_length(request.headers.get("content-length"), limit)
    chunks: list[bytes] = []
    received = 0
    async for chunk in request.stream():
        received += len(chunk)
        if received > limit:
            raise _body_too_large(limit)
        chunks.append(chunk)
    return json.loads(b"".join(chunks))


async def read_bounded_asgi_body(
    scope: Mapping[str, Any], receive: Any, max_bytes: int | None = None
) -> Any:
    """Read a raw ASGI request body under a byte cap and return a replaying receive.

    For handlers that read the whole body themselves (the MCP SDK's
    transport and client registration). Raises the 413 ``HttpToolRequestError``
    as soon as the declared or counted length passes the cap, so at most the
    cap plus one server-delivered message is held. A disconnect mid-body
    ends the read early and is replayed after the body received so far.

    The body is coalesced as it arrives and replayed as one message, so
    holding and replaying it costs time and memory linear in its bytes, not
    in how many messages it came in.
    """
    limit = MAX_HTTP_TOOL_REQUEST_SIZE if max_bytes is None else max_bytes
    for key, value in scope.get("headers") or ():
        if key.lower() == b"content-length":
            try:
                declared = int(value)
            except (TypeError, ValueError):
                break
            if declared > limit:
                raise _body_too_large(limit)
            break
    body = bytearray()
    saw_body = False
    terminal: Any = None
    while True:
        message = await receive()
        if message.get("type") != "http.request":
            terminal = message
            break
        saw_body = True
        body += message.get("body", b"")
        if len(body) > limit:
            raise _body_too_large(limit)
        if not message.get("more_body", False):
            break

    pending: list[Any] = []
    if saw_body:
        pending.append(
            {
                "type": "http.request",
                "body": bytes(body),
                "more_body": terminal is not None,
            }
        )
    if terminal is not None:
        pending.append(terminal)
    del body
    position = 0

    async def replay() -> Any:
        nonlocal position
        if position < len(pending):
            message = pending[position]
            pending[position] = None
            position += 1
            return message
        return await receive()

    return replay


def parse_http_tool_request(
    body: Any,
    *,
    mcp_server_name: str,
) -> ParsedHttpToolRequest:
    """Validate the decoded JSON body and return normalized dispatch inputs."""
    if not isinstance(body, dict):
        raise HttpToolRequestError(
            {"success": False, "error": "Request body must be a JSON object"}
        )

    arguments = body.get("arguments", {})
    if not isinstance(arguments, dict):
        raise HttpToolRequestError(
            {"success": False, "error": "'arguments' must be a JSON object"}
        )
    if len(arguments) > MAX_HTTP_TOOL_ARGUMENTS:
        raise HttpToolRequestError(
            {
                "success": False,
                "error": "Too many arguments",
                "max_arguments": MAX_HTTP_TOOL_ARGUMENTS,
            }
        )

    tool_name = normalize_http_tool_name(body, mcp_server_name)
    if tool_name == "unknown":
        raise HttpToolRequestError(
            {
                "success": False,
                "error": (
                    "Missing 'name' field — pass the tool name as 'name', e.g. "
                    '{"name": "start_session", "arguments": {...}}'
                ),
            }
        )
    if len(tool_name) > 100:
        raise HttpToolRequestError(
            {"success": False, "error": "Invalid tool name format"}
        )
    return ParsedHttpToolRequest(body=body, tool_name=tool_name, arguments=arguments)


def deprecated_http_tool_payload(tool_name: str) -> dict[str, Any] | None:
    """Return the compatibility response for retired SSE-only tools."""
    messages = {
        "get_connected_clients": (
            "Tool deprecated. SSE transport deprecated by MCP. Use Streamable HTTP."
        ),
        "get_connection_diagnostics": (
            "Tool deprecated. SSE transport deprecated by MCP. Use Streamable HTTP."
        ),
    }
    if tool_name not in messages:
        return None
    return {
        "name": tool_name,
        "result": {"error": messages[tool_name]},
        "success": False,
    }


def enrich_http_client_context(
    headers: Mapping[str, str],
    arguments: MutableMapping[str, Any],
) -> tuple[str | None, str | None]:
    """Infer client/model hints without mutating caller-supplied values."""
    user_agent = (headers.get("user-agent") or "").lower()
    detected_client = None
    detected_model = None

    if "client_hint" not in arguments:
        from src.mcp_handlers.context import detect_client_from_user_agent

        detected_client = detect_client_from_user_agent(user_agent)
        if detected_client:
            arguments["client_hint"] = detected_client

    if "model_type" not in arguments:
        model_header = headers.get("x-model") or headers.get("X-Model")
        detected_model = model_header.strip().lower() if model_header else None
        if not detected_model:
            patterns = (
                ("gpt-5.3", "gpt-5.3-codex", "codex"),
                ("gpt-5.4", "gpt-5.4-codex", "codex"),
                ("gpt-5", "gpt-5-codex", "codex"),
                ("composer", "composer", None),
                ("codex", "codex", None),
                ("chatgpt", "gpt", None),
                ("openai", "gpt", None),
                ("gpt-5", "gpt", None),
                ("gpt-4", "gpt", None),
                ("gpt-3", "gpt", None),
                ("claude", "claude", None),
                ("gemini", "gemini", None),
            )
            for marker, value, required_marker in patterns:
                if marker not in user_agent:
                    continue
                if required_marker and required_marker not in user_agent:
                    continue
                if value == "claude" and any(
                    marker in user_agent for marker in ("codex", "gpt", "openai")
                ):
                    continue
                detected_model = value
                break
        if detected_model:
            arguments["model_type"] = detected_model

    return detected_client, detected_model
