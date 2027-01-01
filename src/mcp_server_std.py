#!/usr/bin/env python3
"""
UNITARES Governance MCP Server - STDIO Transport

Thin STDIO transport layer for MCP clients (Claude Desktop, Cursor).
All business logic lives in src.agent_state. This module only handles:
- STDIO MCP transport (stdin/stdout)
- Proxy mode (forwarding to HTTP governance server)
- MCP resource registration
- Tool dispatch via handler registry

Usage:
    python src/mcp_server_std.py

Configuration:
    Add to Cursor MCP config (for Composer) or Claude Desktop MCP config
"""

from __future__ import annotations

import sys
import json
import asyncio
import os
import time
from pathlib import Path
from typing import Any, Sequence
from datetime import datetime

# -----------------------------------------------------------------------------
# BOOTSTRAP IMPORT PATH (critical for Claude Desktop / script execution)
# -----------------------------------------------------------------------------
_PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

def _dotenv_disabled() -> bool:
    return os.getenv("PYTHON_DOTENV_DISABLED", "").strip().lower() in {"1", "true", "yes", "on"}


def _load_env_file_fallback(env_path: Path) -> None:
    """Minimal .env parser so trial flags work even without optional python-dotenv."""
    if _dotenv_disabled():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] in {"'", '"'}:
            end = val.find(val[0], 1)
            if end != -1:
                val = val[1:end]
        elif " #" in val:
            val = val.split(" #", 1)[0].rstrip()
        if key:
            os.environ.setdefault(key, val)


# Load .env before checking UNITARES_TRIAL_MODE / UNITARES_TRIAL_DB so trial
# flags configured in a local .env take effect prior to full-stack imports.
_env_path = _PROJECT_ROOT / ".env"
if _env_path.is_file() and not _dotenv_disabled():
    try:
        from dotenv import load_dotenv

        load_dotenv(_env_path)
    except ImportError:
        _load_env_file_fallback(_env_path)

# Pre-import dispatch: --trial / UNITARES_TRIAL_MODE runs on the single-process
# SQLite trial path without loading PostgreSQL/Redis/full-stack modules.
if __name__ == "__main__":
    _trial_flag = "--trial" in sys.argv[1:]
    _trial_env = os.getenv("UNITARES_TRIAL_MODE", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    if _trial_flag or _trial_env:
        from src.trial_mcp import cli_main as _trial_cli_main

        _forwarded = [arg for arg in sys.argv[1:] if arg != "--trial"]
        raise SystemExit(_trial_cli_main(_forwarded))

from src.logging_utils import get_logger
from src.services.identity_continuity import (
    format_identity_continuity_startup_message,
    probe_identity_continuity_status,
)
logger = get_logger(__name__)

try:
    from mcp.server.stdio import stdio_server
    from mcp.types import Tool, TextContent
    # make_lowlevel_server builds the low-level Server with request handlers on
    # both mcp 1.x (decorator API) and 2.x (on_* constructor callbacks);
    # mcp_httpx resolves which HTTP client library this mcp's client transport
    # expects, for the proxy paths below that inject one.
    from src.mcp_compat import make_lowlevel_server, mcp_httpx
except ImportError as e:
    print(f"Error: MCP SDK not available: {e}", file=sys.stderr)
    print(f"Install with: pip install mcp", file=sys.stderr)
    sys.exit(1)

# Import business logic from the canonical module (only what this transport layer needs)
from src.agent_state import (
    project_root,
    agent_metadata,
    process_mgr,
    load_metadata_async,
    load_metadata,  # noqa: F401 - public compatibility export
    get_or_create_metadata,
    generate_api_key,
    init_server_process,
    remove_pid_file,
    _normalize_http_proxy_base,
)

from src.interface_contract import get_public_tool_definitions
from src.lock_cleanup import cleanup_stale_state_locks
from src.services.tool_usage_recorder import (
    build_tool_usage_payload,
    classify_tool_result,
    record_tool_usage,
    resolve_minted_agent_id,
)
from src.background_tasks import create_tracked_task  # noqa: F401 — re-exported for consumers of this module

# ============================================================================
# MCP Server Instance
# ============================================================================

# ============================================================================
# MCP Resource Registration (SKILL.md)
# ============================================================================
# Handlers are plain functions here; the low-level Server that dispatches to
# them is built via make_lowlevel_server() once all four are defined (below),
# so the same bodies register on both mcp 1.x and 2.x.

async def list_resources():
    from mcp.types import Resource
    return [
        Resource(
            uri="unitares://skill",
            name="UNITARES Governance SKILL",
            description="Governance framework orientation document for agents",
            mimeType="text/markdown",
        )
    ]

async def read_resource(uri):
    if str(uri) == "unitares://skill":
        skill_path = Path(project_root) / "skills" / "unitares-governance" / "SKILL.md"
        if skill_path.exists():
            content = skill_path.read_text()
        else:
            content = "# UNITARES Governance\n\nSKILL.md not found. Use onboard() to get started."
        return content
    raise ValueError(f"Unknown resource: {uri}")

# ============================================================================
# STDIO -> Server Proxy Mode
#
# When UNITARES_PROXY_URL or UNITARES_STDIO_PROXY_HTTP_URL is set, this
# server becomes a thin proxy forwarding list_tools/call_tool to the
# already-running HTTP governance server.
# ============================================================================

STDIO_PROXY_HTTP_URL = os.getenv("UNITARES_STDIO_PROXY_HTTP_URL")
STDIO_PROXY_URL = (os.getenv("UNITARES_PROXY_URL")
                    or os.getenv("UNITARES_STDIO_PROXY_URL")
                    or os.getenv("UNITARES_STDIO_PROXY_SSE_URL"))
STDIO_PROXY_STRICT = os.getenv("UNITARES_STDIO_PROXY_STRICT", "1").strip().lower() not in ("0", "false", "no")
STDIO_PROXY_HTTP_BEARER_TOKEN = os.getenv("UNITARES_STDIO_PROXY_HTTP_BEARER_TOKEN")


def _mcp_proxy_headers() -> dict[str, str]:
    """Authorization for the MCP-native proxy hop, when the gate is on.

    STDIO_PROXY_HTTP_BEARER_TOKEN above covers only the REST proxy functions.
    This path speaks /mcp, which is gated by UNITARES_MCP_BEARER_TOKENS, so it
    needs that token — otherwise turning the gate on 401s every Claude Desktop
    and Cursor session that reaches the server through this bridge, which is
    the production path for both. Falls back to the STDIO-specific variable so
    an operator who set only that one is not left stranded.
    """
    token = (
        os.getenv("UNITARES_MCP_BEARER_TOKEN")
        or STDIO_PROXY_HTTP_BEARER_TOKEN
        or None
    )
    return {"Authorization": f"Bearer {token}"} if token else {}


def _proxied_tool_annotations(entry: dict[str, Any]) -> Any:
    """``ToolAnnotations`` from one /v1/tools entry, or None when it has none.

    The deployed Glama container runs this proxy — docker/glama/supervise.py
    sets ``UNITARES_STDIO_PROXY_HTTP_URL``, so ``list_tools`` below takes the
    HTTP branch and everything a scoring client learns about a tool arrives
    through this rebuild. An annotation the REST payload omits, or that this
    function drops, is invisible on that surface no matter how carefully
    src/tool_annotations.py records it.

    The member sits beside ``function`` rather than inside it, because the
    OpenAI function shape has no room for it. Read defensively: an older
    server, or any non-UNITARES one, simply does not send it, and a malformed
    one must cost that tool its hints rather than cost the client its listing.
    """
    raw = entry.get("annotations")
    if not isinstance(raw, dict) or not raw:
        return None
    try:
        from mcp.types import ToolAnnotations

        return ToolAnnotations(**raw)
    except Exception as e:
        logger.warning(f"Ignoring unusable tool annotations from proxy payload: {e}")
        return None


async def _proxy_http_list_tools() -> list[Tool]:
    """Proxy list_tools to HTTP (/v1/tools) and convert to MCP Tool objects."""
    import urllib.request

    base = _normalize_http_proxy_base(STDIO_PROXY_HTTP_URL)
    # Always fetch the complete backend catalog, then apply this stdio
    # process's advertisement mode below.  The proxy and backend can be
    # configured independently; asking for the backend default would make a
    # locally configured ``full`` proxy unable to restore schemas omitted by
    # a progressive backend.
    url = f"{base}/v1/tools?mode=full"

    headers = {"Accept": "application/json", "X-Session-ID": f"stdio:{os.getpid()}"}
    if STDIO_PROXY_HTTP_BEARER_TOKEN:
        headers["Authorization"] = f"Bearer {STDIO_PROXY_HTTP_BEARER_TOKEN}"

    def _fetch_sync() -> dict[str, Any]:
        req = urllib.request.Request(url, headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=15) as r:
            data = r.read().decode("utf-8")
        return json.loads(data)

    loop = asyncio.get_running_loop()
    payload = await loop.run_in_executor(None, _fetch_sync)

    tools = []
    for entry in payload.get("tools", []) or []:
        fn = entry.get("function") if isinstance(entry, dict) else None
        if not isinstance(fn, dict):
            continue
        name = fn.get("name")
        if not name:
            continue
        tools.append(Tool(
            name=name,
            description=fn.get("description") or "",
            inputSchema=fn.get("parameters") or {"type": "object", "properties": {}},
            annotations=_proxied_tool_annotations(entry),
        ))
    try:
        from src.tool_modes import TOOL_MODE, should_include_tool
        # The backend already applied its public/hidden policy.  Preserve its
        # complete catalog in full mode so a newer backend or backend-only
        # plugin remains discoverable through an older stdio bridge.  Only the
        # progressive profile needs the bridge's local entrypoint allowlist.
        if TOOL_MODE == "full":
            return tools
        return [t for t in tools if should_include_tool(t.name, mode=TOOL_MODE)]
    except Exception:
        return tools


async def _proxy_http_call_tool(name: str, arguments: dict[str, Any]) -> Sequence[TextContent]:
    """Proxy call_tool to HTTP (/v1/tools/call)."""
    import urllib.request

    base = _normalize_http_proxy_base(STDIO_PROXY_HTTP_URL)
    url = f"{base}/v1/tools/call"

    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "X-Session-ID": f"stdio:{os.getpid()}",
    }
    if STDIO_PROXY_HTTP_BEARER_TOKEN:
        headers["Authorization"] = f"Bearer {STDIO_PROXY_HTTP_BEARER_TOKEN}"

    body = json.dumps({"name": name, "arguments": arguments or {}}).encode("utf-8")

    def _post_sync() -> dict[str, Any]:
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=30) as r:
            data = r.read().decode("utf-8")
        return json.loads(data)

    loop = asyncio.get_running_loop()
    payload = await loop.run_in_executor(None, _post_sync)

    if isinstance(payload, dict) and payload.get("success") is True and "result" in payload:
        out = payload["result"]
    else:
        out = payload
    return [TextContent(type="text", text=json.dumps(out, indent=2))]


def _create_http1_only_client_factory():
    """Create an HTTP/1.1-only client factory for sse_client (fixes reverse proxy 421 errors).

    Built from mcp_httpx() rather than a direct ``import httpx``: mcp 2.x's
    sse_client types httpx_client_factory as returning an ``httpx2`` client and
    its auth objects as ``httpx2.Auth``, so a factory that hands back an httpx
    0.x client injects the wrong library into the same seam the streamable
    transport has.
    """
    httpx = mcp_httpx()
    def http1_client_factory(**kwargs):
        return httpx.AsyncClient(http2=False, **kwargs)
    return http1_client_factory


async def _proxy_list_tools() -> list[Tool]:
    """Proxy list_tools to remote MCP server (auto-detects Streamable HTTP vs legacy SSE)."""
    from mcp.client.session import ClientSession
    http1_factory = _create_http1_only_client_factory()

    if "/mcp" in STDIO_PROXY_URL:
        from mcp.client.streamable_http import streamable_http_client
        async with mcp_httpx().AsyncClient(
            http2=False, timeout=15, headers=_mcp_proxy_headers(),
        ) as http_client:
            # mcp 1.x yields (read, write, get_session_id); 2.x drops the third.
            async with streamable_http_client(STDIO_PROXY_URL, http_client=http_client) as streams:
                async with ClientSession(streams[0], streams[1]) as session:
                    await session.initialize()
                    res = await session.list_tools()
                    return res.tools
    else:
        from mcp.client.sse import sse_client
        async with sse_client(STDIO_PROXY_URL, httpx_client_factory=http1_factory) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                res = await session.list_tools()
                return res.tools


async def _proxy_call_tool(name: str, arguments: dict[str, Any]) -> Sequence[TextContent]:
    """Proxy call_tool to remote MCP server (per-request connection for teardown safety)."""
    from mcp.client.session import ClientSession
    http1_factory = _create_http1_only_client_factory()

    if "/mcp" in STDIO_PROXY_URL:
        from mcp.client.streamable_http import streamable_http_client
        async with mcp_httpx().AsyncClient(
            http2=False, timeout=15, headers=_mcp_proxy_headers(),
        ) as http_client:
            # mcp 1.x yields (read, write, get_session_id); 2.x drops the third.
            async with streamable_http_client(STDIO_PROXY_URL, http_client=http_client) as streams:
                async with ClientSession(streams[0], streams[1]) as session:
                    await session.initialize()
                    res = await session.call_tool(name, arguments)
                    return res.content
    else:
        from mcp.client.sse import sse_client
        async with sse_client(STDIO_PROXY_URL, httpx_client_factory=http1_factory) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                res = await session.call_tool(name, arguments)
                return res.content


# ============================================================================
# Activity Tracking (for auto-heartbeat injection)
# ============================================================================

from src.activity_tracker import get_activity_tracker, HeartbeatConfig
from src.tool_call_sets import call_set

HEARTBEAT_CONFIG = HeartbeatConfig(
    conversation_turn_threshold=5,
    tool_call_threshold=10,
    time_threshold_minutes=15,
    complexity_threshold=3.0,
    file_modification_threshold=3,
    enabled=True,
    track_conversation_turns=True,
    track_tool_calls=True,
    track_complexity=True
)

activity_tracker = get_activity_tracker(HEARTBEAT_CONFIG)

# Calls that never trigger the stdio auto-heartbeat. Matched on the call, so
# sync_state is lightweight because process_agent_update is, and request_review
# because dialectic is; the list used to name the pre-consolidation names only.
_HEARTBEAT_LIGHTWEIGHT_CALLS = call_set(
    "stdio.heartbeat_lightweight",
    tools={"process_agent_update", "leave_note", "search_knowledge_graph", "dialectic"},
    actions={("knowledge", "details"), ("knowledge", "get"), ("knowledge", "list")},
)


# ============================================================================
# MCP Tool Handlers
# ============================================================================

async def list_tools() -> list[Tool]:
    """List all available MCP tools"""
    def _filtered_local_tools() -> list[Tool]:
        try:
            from src.tool_modes import TOOL_MODE
            return get_public_tool_definitions(TOOL_MODE)
        except Exception:
            return get_public_tool_definitions("full")

    if STDIO_PROXY_HTTP_URL:
        try:
            return await _proxy_http_list_tools()
        except Exception as e:
            logger.error(f"STDIO proxy list_tools failed (HTTP {STDIO_PROXY_HTTP_URL}): {e}", exc_info=True)
            if STDIO_PROXY_STRICT:
                raise
            return _filtered_local_tools()
    if STDIO_PROXY_URL:
        try:
            return await _proxy_list_tools()
        except Exception as e:
            logger.error(f"STDIO proxy list_tools failed ({STDIO_PROXY_URL}): {e}", exc_info=True)
            if STDIO_PROXY_STRICT:
                raise
            return _filtered_local_tools()

    return _filtered_local_tools()


async def inject_lightweight_heartbeat(
    agent_id: str,
    trigger_reason: str,
    activity_summary: dict,
    tracker
) -> None:
    """Inject a lightweight governance heartbeat (non-blocking, fire-and-forget)."""
    try:
        from src.agent_metadata_persistence import fill_registry
        if await fill_registry(agent_id, cache=agent_metadata) is None:
            # #425 Path E: when STRICT_IDENTITY_REQUIRED is on, do NOT
            # auto-create metadata for an unknown agent. Heartbeat for
            # an unbound agent_id is itself a side-effect of an upstream
            # auto-mint that the contract refuses; minting metadata here
            # would re-introduce the leak outside the middleware. Default
            # off; gated by env flag for staged rollout.
            from src.mcp_handlers.identity_bootstrap import is_strict_identity_required
            if is_strict_identity_required():
                logger.debug(
                    "[HEARTBEAT] STRICT_IDENTITY_REQUIRED=true and "
                    "agent_id %s... not in metadata cache — skipping "
                    "heartbeat (#425 Path E)",
                    (agent_id or "")[:12],
                )
                return
            get_or_create_metadata(agent_id)

        meta = agent_metadata.get(agent_id)
        if not meta:
            return

        api_key = meta.api_key
        if not api_key:
            api_key = generate_api_key()
            meta.api_key = api_key
            try:
                from src import agent_storage
                await agent_storage.update_agent(agent_id, api_key=api_key)
            except Exception as e:
                logger.debug(f"PostgreSQL API key update failed: {e}")

        from src.mcp_handlers.core import handle_process_agent_update

        heartbeat_args = {
            'agent_id': agent_id,
            'api_key': api_key,
            'heartbeat': True,
            'trigger_reason': trigger_reason,
            'activity_summary': activity_summary,
            'response_text': f"Auto-heartbeat ({trigger_reason})",
            'complexity': activity_summary.get('average_complexity', 0.5)
        }

        await handle_process_agent_update(heartbeat_args)
        tracker.reset_after_governance_update(agent_id)

    except Exception as e:
        logger.error(f"Error injecting heartbeat for {agent_id}: {e}", exc_info=True)


async def call_tool(name: str, arguments: dict[str, Any] | None) -> Sequence[TextContent]:
    """Handle a stdio call, using a configured remote proxy when available."""
    process_mgr.write_heartbeat()

    if arguments is None:
        arguments = {}

    # Proxy mode: forward to HTTP server
    if STDIO_PROXY_HTTP_URL:
        try:
            return await _proxy_http_call_tool(name, arguments)
        except Exception as e:
            logger.error(f"STDIO proxy call_tool failed (HTTP {STDIO_PROXY_HTTP_URL}) name={name}: {e}", exc_info=True)
            if STDIO_PROXY_STRICT:
                return [TextContent(
                    type="text",
                    text=json.dumps({
                        "success": False,
                        "error": f"STDIO proxy mode enabled but HTTP server unavailable for tool '{name}'.",
                        "details": {"proxy_url": STDIO_PROXY_HTTP_URL, "tool": name, "exception": str(e)}
                    }, indent=2)
                )]

    # Proxy mode: forward to MCP server
    if STDIO_PROXY_URL:
        try:
            return await _proxy_call_tool(name, arguments)
        except Exception as e:
            logger.error(f"STDIO proxy call_tool failed ({STDIO_PROXY_URL}) name={name}: {e}", exc_info=True)
            if STDIO_PROXY_STRICT:
                return [TextContent(
                    type="text",
                    text=json.dumps({
                        "success": False,
                        "error": f"STDIO proxy mode enabled but server unavailable for tool '{name}'.",
                        "details": {"proxy_url": STDIO_PROXY_URL, "tool": name, "exception": str(e)}
                    }, indent=2)
                )]

    return await _call_local_tool(name, arguments)


async def _call_local_tool(
    name: str, arguments: dict[str, Any]
) -> Sequence[TextContent]:
    """Run the local stdio boundary after proxy selection has settled."""
    # Activity tracking for auto-heartbeat
    from src.mcp_handlers.middleware.params_step import (
        remove_reserved_dispatch_keys,
        unwrapped_view,
    )
    from src.mcp_handlers.decorators import resolve_canonical_action_and_source
    from src.services.tool_usage_recorder import (
        is_inferred_identity_refusal,
        resolve_audit_agent_id,
        resolve_dispatch_bound_agent_id,
    )
    # The runner and parameter middleware each unwrap one kwargs layer.
    tracking_args = unwrapped_view(arguments, depth=2) if isinstance(arguments, dict) else {}
    agent_id = tracking_args.get('agent_id')
    session_id = tracking_args.get('client_session_id')
    if agent_id and HEARTBEAT_CONFIG.enabled:
        canonical, action, _source = resolve_canonical_action_and_source(name, tracking_args)
        should_trigger, trigger_reason = activity_tracker.track_tool_call(
            agent_id, canonical, action
        )

        if should_trigger and not _HEARTBEAT_LIGHTWEIGHT_CALLS.matches(name, tracking_args):
            try:
                activity = activity_tracker.get_or_create(agent_id)
                activity_summary = {
                    "conversation_turns": activity.conversation_turns,
                    "tool_calls": activity.tool_calls,
                    "files_modified": activity.files_modified,
                    "average_complexity": (
                        activity.cumulative_complexity / len(activity.complexity_samples)
                        if activity.complexity_samples else 0.5
                    ),
                    "duration_minutes": (
                        (datetime.now() - datetime.fromisoformat(activity.session_start))
                        .total_seconds() / 60
                        if activity.session_start else 0
                    )
                }
                from src.background_tasks import create_tracked_task
                create_tracked_task(
                    inject_lightweight_heartbeat(agent_id, trigger_reason, activity_summary, activity_tracker),
                    name="inject_lightweight_heartbeat",
                )
                logger.info(f"Auto-triggered heartbeat for {agent_id}: {trigger_reason}")
            except Exception as e:
                logger.warning(f"Could not inject heartbeat: {e}", exc_info=True)

    # Dispatch to handler registry; record tool_usage at each exit point
    # (JSONL tracker + fire-and-forget write to audit.tool_usage)
    t0 = time.monotonic()
    remove_reserved_dispatch_keys(arguments)
    # #1387 action discriminator — built BEFORE dispatch. dispatch_tool runs
    # params_step.resolve_alias, which mutates `arguments` in place to inject
    # an alias's implied action; building afterwards would misreport every
    # aliased call as action_source="explicit".
    usage_payload = build_tool_usage_payload(name, arguments)
    nested_delegated = False
    try:
        from src.mcp_handlers import dispatch_tool
        from src.mcp_handlers.context import (
            reset_local_stdio_call,
            reset_nested_tool_invoker,
            set_local_stdio_call,
            set_nested_tool_invoker,
        )

        async def _nested_invoker(target_name, target_arguments):
            nonlocal nested_delegated
            nested_delegated = True
            nested = dict(target_arguments or {})
            if (
                "client_session_id" not in nested
                and "client_session_id" in arguments
            ):
                nested["client_session_id"] = session_id
            # Re-enter this exact module object's local boundary so target
            # activity tracking, JSONL/presence telemetry, and error handling
            # are identical to the direct call after the already-settled proxy
            # decision. A failed optional proxy is not retried per nested hop.
            return await _call_local_tool(target_name, nested)

        invoker_token = set_nested_tool_invoker(_nested_invoker)
        # This process serves the call itself, so its caller is the local
        # process on the other end of the stdio pipe (agent_mail reads this).
        stdio_token = set_local_stdio_call(True)
        try:
            result = await dispatch_tool(name, arguments)
        finally:
            reset_local_stdio_call(stdio_token)
            reset_nested_tool_invoker(invoker_token)
        latency_ms = int((time.monotonic() - t0) * 1000)
        caller_id = resolve_dispatch_bound_agent_id(arguments) or resolve_audit_agent_id(None)
        if result is not None:
            success, error_type = classify_tool_result(result)
            if is_inferred_identity_refusal(error_type):
                final_caller = None
                recorded_agent_id = None
            else:
                final_caller = resolve_minted_agent_id(name, caller_id, result)
                recorded_agent_id = resolve_minted_agent_id(name, agent_id, result)
            if not nested_delegated:
                record_tool_usage(tool_name=name,
                                  agent_id=recorded_agent_id,
                                  success=success,
                                  error_type=error_type, latency_ms=latency_ms,
                                  session_id=session_id, payload=usage_payload,
                                  audit_agent_id=final_caller,
                                  actor_verified=bool(final_caller))
            return result
        record_tool_usage(tool_name=name, agent_id=agent_id, success=False,
                          error_type="unknown_tool", latency_ms=latency_ms,
                          session_id=session_id, payload=usage_payload,
                          audit_agent_id=caller_id,
                          actor_verified=bool(caller_id))
        return [TextContent(type="text", text=json.dumps({"success": False, "error": f"Unknown tool: {name}"}, indent=2))]
    except ImportError:
        # Previously the one exit point with no row: a handler-registry import
        # failure returned an error to the caller and left audit.tool_usage
        # silent, so a broken deploy looked like "no traffic" rather than
        # "every call failed".
        caller_id = resolve_audit_agent_id(None)
        if not nested_delegated:
            record_tool_usage(tool_name=name, agent_id=agent_id, success=False,
                              error_type="handler_registry_unavailable",
                              latency_ms=int((time.monotonic() - t0) * 1000),
                              session_id=session_id, payload=usage_payload,
                              audit_agent_id=caller_id,
                              actor_verified=bool(caller_id))
        return [TextContent(type="text", text=json.dumps({"success": False, "error": f"Handler registry not available for tool '{name}'"}, indent=2))]
    except Exception as e:
        latency_ms = int((time.monotonic() - t0) * 1000)
        logger.error(f"Tool '{name}' execution error: {e}", exc_info=True)
        from src.mcp_handlers.utils import error_response as create_error_response
        sanitized_error = create_error_response(
            f"Error executing tool '{name}': {str(e)}",
            recovery={"action": "Check tool parameters and try again"}
        )
        caller_id = resolve_dispatch_bound_agent_id(arguments) or resolve_audit_agent_id(None)
        if not nested_delegated:
            record_tool_usage(tool_name=name, agent_id=agent_id, success=False,
                              error_type="execution_error", latency_ms=latency_ms,
                              session_id=session_id, payload=usage_payload,
                              audit_agent_id=caller_id,
                              actor_verified=bool(caller_id))
        return [sanitized_error]


# ============================================================================
# MCP Server Instance
# ============================================================================
# Built after the handlers so make_lowlevel_server can register all four on the
# low-level Server (decorator API on mcp 1.x, on_* callbacks on 2.x).

# `instructions` reaches every MCP client in the initialize response, once, at
# no per-call cost, and is the only in-band channel that can carry prose about
# the surface a mode does NOT list. src/mcp_server.py has always passed it on
# the /mcp/ mount; stdio passed nothing, so a stdio client on a narrow profile
# had no way to learn what the server still does.
from src.tool_modes import build_server_instructions
from src.versioning import load_version_from_file

server = make_lowlevel_server(
    "unitares",
    list_tools=list_tools,
    call_tool=call_tool,
    list_resources=list_resources,
    read_resource=read_resource,
    instructions=build_server_instructions(),
    version=load_version_from_file(_PROJECT_ROOT),
)


# ============================================================================
# Main Entry Point
# ============================================================================

async def main():
    """Main entry point for STDIO MCP server"""
    # Initialize server process (PID file, signal handlers, heartbeat)
    init_server_process()

    _proxied = bool(STDIO_PROXY_URL or STDIO_PROXY_HTTP_URL)
    if _proxied:
        logger.info("Identity continuity mode: proxied (delegated to upstream HTTP server)")
    if not _proxied or not STDIO_PROXY_STRICT:
        # Local handlers sign continuity tokens here, as the HTTP server does.
        # With a non-strict proxy they run whenever the upstream call fails.
        from src.continuity_secret import hold_for_server, no_secret_allowed

        try:
            hold_for_server()
        except OSError as exc:
            if not no_secret_allowed():
                logger.error(
                    "Refusing to start: no usable continuity token secret (%s). Set "
                    "UNITARES_CONTINUITY_TOKEN_SECRET or make the secret file writable and "
                    "private to the server's user. UNITARES_ALLOW_NO_CONTINUITY_SECRET=1 "
                    "runs without one.", exc,
                )
                raise SystemExit(1)
            logger.warning(
                "Running without a continuity token secret (%s), as "
                "UNITARES_ALLOW_NO_CONTINUITY_SECRET allows. Continuity tokens and effect "
                "grants are disabled, and session ids are derivable from agent UUIDs.", exc,
            )
        # Local handlers run check-ins here too, so the same assessor
        # configuration the HTTP server refuses is refused here.
        from src.checkin_assessor import assessor_startup_refusal

        _assessor_refusal = assessor_startup_refusal()
        if _assessor_refusal:
            logger.error(_assessor_refusal)
            raise SystemExit(1)
    if not _proxied:
        continuity_status = await probe_identity_continuity_status()
        continuity_message = format_identity_continuity_startup_message(continuity_status)
        if continuity_status.get("mode") == "redis":
            logger.info(continuity_message)
        else:
            logger.warning(continuity_message)
    if not _proxied or not STDIO_PROXY_STRICT:
        try:
            from src.checkin_experiment import warm_experiment_ledger_async

            await warm_experiment_ledger_async()
        except Exception as exc:
            logger.debug("Check-in experiment ledger preload skipped: %s", exc)

    async def startup_background_tasks():
        """Run startup tasks in background after server starts"""
        await asyncio.sleep(0.5)

        # The substrate HTTP-reject gates read the claimed set when a claims
        # lookup fails; until it has loaded they refuse every UUID (#2682).
        try:
            from src.background_tasks import create_tracked_task, substrate_claims_refresh
            create_tracked_task(substrate_claims_refresh(), name="substrate_claims_refresh")
        except Exception as e:
            logger.warning(f"Could not start the substrate claims refresh: {e}", exc_info=True)

        try:
            from src.background_tasks import create_tracked_task, tactical_prediction_cleanup_task

            create_tracked_task(
                tactical_prediction_cleanup_task(interval_hours=6.0),
                name="tactical_prediction_cleanup",
            )
        except Exception as e:
            logger.warning(f"Could not start tactical prediction cleanup: {e}", exc_info=True)

        try:
            await load_metadata_async()
        except Exception as e:
            logger.warning(f"Could not load metadata in background: {e}", exc_info=True)

        # Startup orphan sweep removed 2026-04-19 — it was part of the
        # auto-archive behavior that hid initializing-agent bugs. Call the
        # archive_orphan_agents MCP tool manually (defaults to preview-only) if
        # wanted.

        try:
            # The collector grades the assessor's logged decisions; a server
            # with no assessor (UNITARES_CHECKIN_ASSESSOR=none) has none, so
            # it does not start, as in background_tasks.start_all_background_tasks.
            from src.checkin_assessor import assessor_enabled

            if assessor_enabled():
                from src.auto_ground_truth import collect_ground_truth_automatically, auto_ground_truth_collector_task
                result = await collect_ground_truth_automatically(min_age_hours=2.0, max_decisions=50, dry_run=False)
                if result.get('updated', 0) > 0:
                    logger.info(f"Auto-collected ground truth: {result['updated']} decisions updated")
                from src.background_tasks import create_tracked_task
                create_tracked_task(
                    auto_ground_truth_collector_task(interval_hours=6.0),
                    name="auto_ground_truth_collector",
                )
        except Exception as e:
            logger.warning(f"Could not auto-collect ground truth: {e}", exc_info=True)

        try:
            loop = asyncio.get_running_loop()
            # project_root=None: sweep the directory StateLockManager writes to.
            result = await loop.run_in_executor(None, cleanup_stale_state_locks, None, 300, False)
            if result.get('cleaned', 0) > 0:
                logger.info(f"Cleaned {result['cleaned']} stale lock files")
        except Exception as e:
            logger.warning(f"Could not clean up stale locks: {e}", exc_info=True)

        try:
            from src.mcp_handlers.dialectic.handlers import load_all_sessions
            loaded_sessions = await load_all_sessions()
            if loaded_sessions > 0:
                logger.info(f"Restored {loaded_sessions} active dialectic session(s) from disk")
        except Exception as e:
            logger.warning(f"Could not load dialectic sessions: {e}", exc_info=True)

        try:
            from src.mcp_handlers.dialectic.session import run_startup_consolidation
            consolidation_result = await run_startup_consolidation()
            if consolidation_result.get('exported', 0) > 0:
                logger.info(f"Dialectic consolidation: exported {consolidation_result['exported']} sessions")
            if consolidation_result.get('synced', 0) > 0:
                logger.info(f"Dialectic consolidation: synced {consolidation_result['synced']} sessions")
        except Exception as e:
            logger.warning(f"Could not run dialectic consolidation: {e}", exc_info=True)

    try:
        async with stdio_server() as (read_stream, write_stream):
            async def safe_startup_background_tasks():
                try:
                    await startup_background_tasks()
                except Exception as e:
                    logger.warning(f"Background task error (non-critical): {e}", exc_info=True)

            # Only run background tasks in non-proxy mode
            if not (STDIO_PROXY_URL or STDIO_PROXY_HTTP_URL):
                from src.background_tasks import create_tracked_task
                create_tracked_task(
                    safe_startup_background_tasks(),
                    name="stdio_startup_background_tasks",
                )

            await server.run(
                read_stream,
                write_stream,
                server.create_initialization_options()
            )
    except ExceptionGroup as eg:
        def _flatten(ex):
            if isinstance(ex, ExceptionGroup):
                for sub in ex.exceptions:
                    yield from _flatten(sub)
            else:
                yield ex
        flat = list(_flatten(eg))
        normal_disconnect_types = (BrokenPipeError, ConnectionResetError, asyncio.CancelledError)
        if not any(isinstance(e, normal_disconnect_types) for e in flat):
            logger.error(f"TaskGroup error: {eg}")
    except (BrokenPipeError, KeyboardInterrupt):
        pass
    except Exception as e:
        logger.error(f"Error: {e}", exc_info=True)
    finally:
        remove_pid_file()


if __name__ == "__main__":
    asyncio.run(main())
