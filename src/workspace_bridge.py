"""Project-scoped MCP tools in the local stdio relay, never in the HTTP daemon."""

from __future__ import annotations

import json
from pathlib import Path

from mcp import types
from mcp.shared.message import SessionMessage


_LOCAL = frozenset(
    {
        "workspace_status",
        "workspace_find",
        "workspace_resume",
        "study_start",
        "study_finish",
    }
)


_ORIENTATION = "It keeps your memory and credit across sessions."


def _wrapped_local(args) -> str | None:
    """Recognize use_tool targets before sending any nested arguments to HTTP."""
    # Match params_step.unwrapped_views without loading the handler registry.
    for _ in range(5):
        if not isinstance(args, dict):
            return None
        target = args.get("tool_name")
        if isinstance(target, str) and target.strip() in _LOCAL:
            return target.strip()
        args = args.get("kwargs")
        if isinstance(args, str):
            args = json.loads(args)
    if args is not None:
        raise ValueError("too many kwargs levels")
    return None


def _reply(request, result: dict) -> SessionMessage:
    response = types.JSONRPCResponse(jsonrpc="2.0", id=request.id, result=result)
    if hasattr(types.JSONRPCMessage, "model_fields"):  # 1.x uses a RootModel
        response = types.JSONRPCMessage(root=response)
    return SessionMessage(response)


def _error(request, text: str) -> SessionMessage:
    return _reply(
        request, {"isError": True, "content": [{"type": "text", "text": text}]}
    )


class WorkspaceBridge:
    def __init__(
        self,
        root: Path | None = None,
        *,
        inspect: bool = False,
        record: bool = False,
        registry: Path | None = None,
    ):
        self.app = None
        if root is not None:
            from src._workspace.workspace_agent import server

            self.app = server(root, inspect=inspect, record=record, registry=registry)
        self.pending: dict[int | str, str] = {}
        self.tools: dict[str, dict] = {}
        self.ready = False

    async def from_client(self, message: SessionMessage) -> SessionMessage | None:
        """Return a local reply, or None to relay the original message."""
        request = getattr(message.message, "root", message.message)
        if not isinstance(request, types.JSONRPCRequest):
            return None
        params = request.params or {}
        if not isinstance(params, dict):
            return None
        if request.method == "initialize":
            self.pending[request.id] = "initialize"
            if self.app is not None:
                try:
                    self.tools = {
                        tool.name: tool.model_dump(
                            mode="json", by_alias=True, exclude_none=True
                        )
                        for tool in await self.app.list_tools()
                    }
                except Exception:
                    # Preserve governance while keeping reserved calls local.
                    self.tools = {}
            return None
        if self.app is None and request.method != "tools/call":
            return None
        if request.method == "tools/list":
            self.pending[request.id] = "next" if params.get("cursor") else "first"
            return None
        if request.method != "tools/call":
            return None
        name = params.get("name")
        args = params.get("arguments", {})
        if not isinstance(name, str):
            return None
        wrapped = None
        if name.strip() == "use_tool":
            try:
                wrapped = _wrapped_local(args)
            except (ValueError, RecursionError):
                return _error(request, "Invalid use_tool kwargs. Pass a JSON object.")
            if wrapped is None:
                return None
            name = wrapped
        elif name.strip() not in _LOCAL:
            return None
        if self.app is None:
            return _error(
                request, "Reconnect with --workspace and the required local options."
            )
        if not self.ready or name not in self.tools:
            return _error(request, "Workspace tool unavailable on this connection.")
        if wrapped is not None:
            return _error(request, "Call local workspace tools directly.")
        if not isinstance(args, dict):
            return _error(request, "Expected an argument object.")
        try:
            result = await self.app.call_tool(name, args)
            if isinstance(result, tuple):  # MCP 1.x structured tool result
                content, structured = result
                body = {
                    "content": [
                        item.model_dump(mode="json", by_alias=True, exclude_none=True)
                        for item in content
                    ],
                    "structuredContent": structured,
                }
            else:
                body = result.model_dump(mode="json", by_alias=True, exclude_none=True)
                if body.get("isError"):
                    return _error(
                        request, "Check workspace tool arguments and local records."
                    )
        except Exception:
            # Never forward rejected local input or expose validation details.
            return _error(request, "Check workspace tool arguments and local records.")
        return _reply(request, body)

    def from_server(self, message: SessionMessage) -> None:
        """Only decorate matched responses. Preserve pagination and unrelated payloads."""
        response = getattr(message.message, "root", message.message)
        if not isinstance(response, (types.JSONRPCResponse, types.JSONRPCError)):
            return
        kind = self.pending.pop(response.id, None)
        if kind is None or isinstance(response, types.JSONRPCError):
            return
        payload = response.result
        if kind == "initialize":
            self.ready = True
            text = payload.get("instructions") or ""
            if not isinstance(text, str):
                return
            if self.app is None:
                hint = "Add --workspace /project for local tools."
            elif not self.tools:
                hint = "Local workspace tools unavailable."
            else:
                marker = self.app.instructions.partition(".")[0]
                if "workspace_find" in self.tools:
                    # Fit both tool names in the original 47-byte orientation.
                    status = {
                        "Local workspace found": "Markers seen",
                        "No local workspace markers found": "No markers",
                    }.get(marker, "Marker error")
                    hint = f"{status}. workspace_status, workspace_find."
                else:
                    marker = marker.replace(
                        "No local workspace markers found", "No workspace markers"
                    ).replace("Workspace markers unavailable", "Markers unavailable")
                    hint = f"{marker}. See workspace_status."
            # Only the launcher can offer this choice. Preserve every lifecycle cue.
            if _ORIENTATION in text:
                text = text.replace(_ORIENTATION, hint, 1)
            elif len((text + "\n" + hint).encode()) <= 1400:
                text = (text + "\n" + hint).strip()
            payload["instructions"] = text
        elif self.ready and isinstance(payload.get("tools"), list):
            # This connection reserves even the names with disabled permissions.
            remote = [
                tool
                for tool in payload["tools"]
                if isinstance(tool, dict) and tool.get("name") not in _LOCAL
            ]
            payload["tools"] = remote + (
                list(self.tools.values()) if kind == "first" else []
            )
