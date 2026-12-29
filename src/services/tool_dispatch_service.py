"""Shared tool-dispatch pipeline runner."""

from __future__ import annotations

import json
from typing import Any, Dict, Optional, Sequence

from mcp.types import TextContent


def _disclose_normalized_parameters(result: Any, normalized: Dict[str, Any]) -> Any:
    """Add the alias-layer normalized_parameters record to the response payload.

    Best-effort: only JSON-object payloads are annotated; anything else is
    returned untouched so disclosure can never break a working response.
    """
    try:
        if not result or not isinstance(result, (list, tuple)):
            return result
        first = result[0]
        text = getattr(first, "text", None)
        if not text:
            return result
        payload = json.loads(text)
        if not isinstance(payload, dict):
            return result
        payload["normalized_parameters"] = normalized
        first.text = json.dumps(payload, indent=2, ensure_ascii=False)
    except Exception:
        pass
    return result


def _assessor_disabled_refusal(
    tool_name: str, arguments: Dict[str, Any]
) -> Optional[Sequence[TextContent]]:
    """ASSESSOR_DISABLED for an assessor-only call when UNITARES_CHECKIN_ASSESSOR=none.

    ``tool_name`` may be the invoked name; the call set resolves aliases and
    router actions. None on the default (eisv) server and for every other call.
    """
    from src.checkin_assessor import (
        ASSESSOR_DISABLED_CODE,
        ASSESSOR_ONLY_CALLS,
        assessor_disabled_message,
        assessor_enabled,
        assessor_only_call,
    )

    if not assessor_only_call(tool_name, arguments) or assessor_enabled():
        return None
    from src.mcp_handlers.decorators import resolve_canonical_action_and_source
    from src.mcp_handlers.utils import error_response

    canonical_name, action, _source = resolve_canonical_action_and_source(tool_name, arguments)
    label = (
        canonical_name if canonical_name in ASSESSOR_ONLY_CALLS.tools
        else f"{canonical_name}(action='{action}')"
    )
    if not ASSESSOR_ONLY_CALLS.matches(tool_name, arguments):
        # The history-only file export; the complete package stays available.
        label += " without complete_package=true"
    return [error_response(
        assessor_disabled_message(label),
        error_code=ASSESSOR_DISABLED_CODE,
        # A deployment setting, not a fault of the caller or the server.
        error_category="state_error",
        details={"assessor": "none", "tool": canonical_name},
        arguments=arguments,
    )]


async def run_tool_dispatch_pipeline(
    *,
    name: str,
    arguments: Optional[Dict[str, Any]],
    pre_steps,
    post_steps,
    post_execution_steps=(),
) -> Sequence[TextContent] | None:
    """Run a configurable middleware pipeline and execute the resolved handler.

    ``post_execution_steps`` run over the handler RESULT
    ((name, arguments, ctx, result) -> result) and are best-effort:
    a raising step is logged and skipped, never breaking the response.
    """
    from src.mcp_handlers import TOOL_HANDLERS
    from src.mcp_handlers.context import reset_session_context, reset_trajectory_confidence
    from src.mcp_handlers.error_helpers import tool_not_found_error
    from src.mcp_handlers.middleware import DispatchContext
    from src.mcp_handlers.middleware.identity_step import update_transport_binding
    from src.logging_utils import get_logger

    logger = get_logger(__name__)

    if arguments is None:
        arguments = {}

    ctx = DispatchContext()

    # Normalize wrappers at the runner boundary so identity/continuity logic
    # sees explicit inputs regardless of how a caller orders pre_steps.
    if "kwargs" in arguments:
        from src.mcp_handlers.middleware.params_step import unwrap_kwargs

        name, arguments, ctx = await unwrap_kwargs(name, arguments, ctx)

    # Refuse a name nothing answers before any pre-step runs. resolve_identity
    # treats an unknown name as identity-required (fail-closed) and, on a
    # session miss, auto-mints, so an unknown name used to leave a fresh
    # identity behind and only then return TOOL_NOT_FOUND.
    from src.mcp_handlers.tool_stability import resolve_tool_alias

    if resolve_tool_alias(name)[0] not in TOOL_HANDLERS:
        return tool_not_found_error(name, list(TOOL_HANDLERS.keys()))

    # On a server with no assessor, a tool that only reads or changes EISV
    # state says so before any pre-step can bind an identity or the handler
    # can create a monitor and report its seed values.
    assessor_refusal = _assessor_disabled_refusal(name, arguments)
    if assessor_refusal is not None:
        return assessor_refusal

    try:
        from src.checkin_experiment import warm_experiment_ledger_async

        await warm_experiment_ledger_async()
    except Exception:
        pass

    for step in pre_steps:
        result = await step(name, arguments, ctx)
        if isinstance(result, list):
            if ctx.context_token is not None:
                reset_session_context(ctx.context_token)
            if ctx.trajectory_confidence_token is not None:
                reset_trajectory_confidence(ctx.trajectory_confidence_token)
            return result
        name, arguments, ctx = result

    handler = TOOL_HANDLERS.get(name)
    if handler is None:
        if ctx.context_token is not None:
            reset_session_context(ctx.context_token)
        if ctx.trajectory_confidence_token is not None:
            reset_trajectory_confidence(ctx.trajectory_confidence_token)
        return tool_not_found_error(name, list(TOOL_HANDLERS.keys()))

    if ctx.migration_note:
        logger.info(f"Tool alias used: '{ctx.original_name}' → '{name}'. Migration: {ctx.migration_note}")

    for step in post_steps:
        result = await step(name, arguments, ctx)
        if isinstance(result, list):
            if ctx.context_token is not None:
                reset_session_context(ctx.context_token)
            if ctx.trajectory_confidence_token is not None:
                reset_trajectory_confidence(ctx.trajectory_confidence_token)
            return result
        name, arguments, ctx = result

    try:
        from contextlib import nullcontext
        from src.checkin_experiment import (
            checkin_dispatch_observation_scope,
            flush_scoped_checkin_observation,
        )

        obs_ctx = (
            checkin_dispatch_observation_scope(ctx.original_name or name)
            if name == "process_agent_update"
            else nullcontext(None)
        )
        with obs_ctx as checkin_scope:
            result = await handler(arguments)
            if ctx.normalized_parameters:
                result = _disclose_normalized_parameters(result, ctx.normalized_parameters)
            if result:
                if isinstance(result, (list, tuple)) and len(result) > 0:
                    if hasattr(result[0], "text") and "Handler not yet extracted" in result[0].text:
                        return None
                elif hasattr(result, "text"):
                    if "Handler not yet extracted" in result.text:
                        return None

            if ctx._transport_key:
                try:
                    from src.mcp_handlers.context import (
                        get_context_agent_id,
                        get_context_session_key,
                        get_session_resolution_source,
                    )
                    from src.mcp_handlers.identity.shared import make_client_session_id
                    current_agent = get_context_agent_id()
                    if current_agent and current_agent != ctx.bound_agent_id:
                        # S3: read whichever proof source the handler established
                        # for the rebound identity (the handler will have called
                        # set_session_resolution_source as part of its mint/bind).
                        # Strip any prior `sticky_cache:` envelope so the new
                        # binding records the underlying proof, not the cache-hit
                        # marker that brought us into this request.
                        _rebind_original = get_session_resolution_source() or "unknown"
                        if _rebind_original.startswith("sticky_cache:"):
                            _rebind_original = _rebind_original[len("sticky_cache:"):]
                        _rebind_session_key = (
                            get_context_session_key()
                            or ctx.session_key
                            or make_client_session_id(current_agent)
                        )
                        update_transport_binding(
                            ctx._transport_key,
                            current_agent,
                            _rebind_session_key,
                            f"post_handler:{name}",
                            original_session_source=_rebind_original,
                        )
                except Exception:
                    pass

            for exec_step in post_execution_steps:
                try:
                    result = await exec_step(name, arguments, ctx, result)
                except Exception:
                    logger.warning(
                        "post-execution step %s failed for tool %r - response returned unmodified",
                        getattr(exec_step, "__name__", exec_step),
                        name,
                        exc_info=True,
                    )

            flush_scoped_checkin_observation(checkin_scope, result)
            return result
    finally:
        if ctx.context_token is not None:
            reset_session_context(ctx.context_token)
        if ctx.trajectory_confidence_token is not None:
            reset_trajectory_confidence(ctx.trajectory_confidence_token)
