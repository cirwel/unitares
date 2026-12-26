"""Publication boundary for tool diagnostics, including the BEAM shortcuts."""

from __future__ import annotations


def can_read_diagnostics() -> bool:
    from src.mcp_handlers.context import (
        get_context_resolved_agent_id, get_session_proof_origin, get_session_signals,
    )
    from src.mcp_handlers.identity.operator import is_operator_caller

    signals = get_session_signals()
    return bool(
        (get_context_resolved_agent_id() and get_session_proof_origin() != "server_inferred")
        or (signals and signals.diagnostic_reader is True)
        or is_operator_caller()
    )


def visible_diagnostics(tool_name: str, payload: dict) -> dict:
    """Allowlist public fields. Never copy nested checks, errors or process state."""
    if tool_name == "health_check":
        fields = ("status", "version", "timestamp")
    elif tool_name == "get_server_info":
        fields = ("transport", "server_version", "version", "tool_count", "health")
    else:
        return payload
    if can_read_diagnostics():
        return payload
    public = {
        key: payload[key] for key in (*fields, "ok", "protocol_version", "success")
        if key in payload and isinstance(payload[key], (str, int, bool))
    }
    cache = payload.get("_cache")
    if tool_name == "health_check" and isinstance(cache, dict) and isinstance(cache.get("stale"), bool):
        public["_cache"] = {"stale": cache["stale"]}
    return public
