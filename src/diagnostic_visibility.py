"""Publication boundary for tool diagnostics, including the BEAM shortcuts."""

from __future__ import annotations


def diagnostic_caller_id() -> str | None:
    """Only a resolver-owned, non-inferred binding identifies the caller."""
    from src.mcp_handlers.context import get_context_resolved_agent_id, get_session_proof_origin

    if get_session_proof_origin() == "server_inferred":
        return None
    return get_context_resolved_agent_id()


def diagnostic_response(formatter, *args, **kwargs):
    """Keep the automatic response signature subject to the same proof rule."""
    from src.mcp_handlers.context import get_context_agent_id, reset_session_context, set_session_context

    if not get_context_agent_id() or diagnostic_caller_id():
        return formatter(*args, **kwargs)
    # A direct handler may inherit an asserted or inferred identity. Hide it
    # only while formatting the reply, leaving the dispatch context intact.
    token = set_session_context()
    try:
        return formatter(*args, **kwargs)
    finally:
        reset_session_context(token)


def can_read_diagnostics() -> bool:
    from src.mcp_handlers.context import get_session_signals
    from src.mcp_handlers.identity.operator import is_operator_caller

    signals = get_session_signals()
    return bool(
        diagnostic_caller_id()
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
