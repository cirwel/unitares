#!/usr/bin/env python3
"""Tool registration + dispatch-wrapping layer for the governance MCP server.

Extracted from ``src/mcp_server.py`` to keep the server entry point legible.
This module owns everything that turns the handler registry into
FastMCP-registered tools:

- ``get_tool_wrapper`` — the per-tool dispatch wrapper (the request hot path):
  Wave 3a BEAM routing + Python fallback, metrics, and TextContent unwrapping.
- ``auto_register_all_tools`` / ``_register_common_aliases`` — build typed
  FastMCP wrappers from the schema/alias registries and register them on the
  FastMCP instance.
- ``_mcp_wire_result`` — render the wrapper's dict as the one compact text
  block ``/mcp/`` sends, instead of letting FastMCP indent it.
- ``_advertise_catalog_schema`` — after registration, replace the schema
  FastMCP derived from the typed wrapper with the catalog schema, so ``/mcp/``
  advertises the same bounds, defaults and ``$defs`` as stdio and REST.
- ``_session_id_from_ctx`` — resolve a stable per-client session id for the
  session-injection wrappers.
- ``TOOLS_NEEDING_SESSION_INJECTION`` / ``EXTRA_ARGUMENT_PASSTHROUGH_TOOLS`` —
  the per-tool policy sets the registrars consult.

Dependency-injection note: ``auto_register_all_tools(mcp)`` and
``_register_common_aliases(mcp)`` take the FastMCP instance as a parameter
rather than importing it from ``mcp_server``. That is deliberate — it breaks
what would otherwise be a circular import (``mcp_server`` creates ``mcp`` and
calls these; these would need ``mcp`` back). The call sites in
``mcp_server`` pass the freshly-constructed instance.

Patch-location note for tests: ``get_tool_wrapper``'s closure binds the module
globals of THIS module (``dispatch_tool``, ``_wave3a_proxy_to_beam``, ...). A
test that monkeypatches dispatch/proxy must patch ``src.tool_registration.*``
and clear ``src.tool_registration._tool_wrappers_cache`` — not ``mcp_server``.
"""

from __future__ import annotations

import copy
import json
import time
from typing import Dict

import pydantic_core
from mcp.types import TextContent

from src.mcp_compat import (
    Context,
    get_tool_input_schema,
    tool_decorator_supports_kwarg,
)
from src.alias_schema import (
    ALIAS_SCHEMA_DROP,
    ALIAS_SCHEMA_KEEP,
    ALIAS_SCHEMA_PROPERTY_OVERRIDES,
    _ALIAS_ALWAYS_KEEP,
    build_alias_input_schema,
)
from src.tool_annotations import tool_annotations
from src.tool_call_sets import call_set
from src.mcp_handlers.middleware.params_step import remove_reserved_dispatch_keys, review_action_error
from src.mcp_handlers.support.wrapper_generator import DROPPED_ARGUMENTS_KEY

from src.logging_utils import get_logger
from src.metrics_registry import TOOL_CALLS_TOTAL, TOOL_CALL_DURATION

# Import dispatch_tool from handlers (reuse all existing tool logic)
from src.mcp_handlers import dispatch_tool
# Wave 3a per-tool routing table imports — hoisted to module load time so
# (a) the per-call ~200-500ns import cost vanishes from the dispatch hot
# path, and (b) ``patch("src.tool_registration.get_route")`` style mocks
# affect the wrapper (a function-local import re-resolves the name from the
# source module on each call, so it bypasses a patch on this module's
# namespace). FIND-A3 review fold.
from src.wave3a_routing import get_route as _wave3a_get_route, probe_supports_call
from src.wave3a_beam_proxy import proxy_to_beam as _wave3a_proxy_to_beam
# tool_usage telemetry (#1387). Module-level for the same two reasons as the
# Wave 3a imports: zero per-call import cost on the dispatch hot path, and
# `patch("src.tool_registration.record_tool_usage")` works in tests.
from src.services.tool_usage_recorder import (
    build_tool_usage_payload,
    classify_tool_result,
    is_inferred_identity_refusal,
    record_tool_usage,
    resolve_dispatch_bound_agent_id,
    resolve_minted_agent_id,
)

__all__ = [
    "ALIAS_SCHEMA_DROP",
    "ALIAS_SCHEMA_KEEP",
    "ALIAS_SCHEMA_PROPERTY_OVERRIDES",
    "_ALIAS_ALWAYS_KEEP",
    "build_alias_input_schema",
]

logger = get_logger(__name__)

# FastMCP does not carry a tools/list Tool through from get_tool_definitions();
# it rebuilds its own from the registered function, so the annotations applied
# in src/tool_schemas.py never reach /mcp/. They have to ride the registration
# call itself, which is why both registrars below pass this.
_TOOL_ACCEPTS_ANNOTATIONS = tool_decorator_supports_kwarg("annotations")


def _annotation_kwargs(tool_name: str) -> dict:
    """``annotations=`` for ``mcp.tool()``, or nothing to pass.

    Empty when the tool has no record and when the installed SDK's ``tool()``
    would not accept the kwarg — an unannotated tool is the spec's default, so
    dropping the hints degrades discovery rather than breaking registration.
    """
    if not _TOOL_ACCEPTS_ANNOTATIONS:
        return {}
    annotations = tool_annotations(tool_name)
    return {"annotations": annotations} if annotations is not None else {}


def _registered_tool(mcp, tool_name: str):
    """The internal FastMCP Tool registered under ``tool_name``, or ``None``.

    ``None`` means the server object exposes no tool manager (a stand-in in
    tests) or the name is not there; either way there is nothing to adjust.
    """
    manager = getattr(mcp, "_tool_manager", None)
    if manager is None or not hasattr(manager, "get_tool"):
        return None
    return manager.get_tool(tool_name)


def _advertise_catalog_schema(registered_tool, schema: dict) -> bool:
    """Make the registered tool advertise ``schema`` — the catalog's — verbatim.

    FastMCP derives ``Tool.parameters`` once, at registration, from the typed
    wrapper's argument model. That derivation is lossy: bounds (``minimum``,
    ``maxLength``, ...), concrete defaults, ``items``, ``additionalProperties``
    and the ``$defs`` of nested models do not survive the signature round trip.
    So until 2026-09-11 a ``/mcp/`` client saw 106 catalog defaults as ``null``
    and no bound on ``delegate_inference.timeout_s``, while stdio and REST
    clients, which are served the catalog, saw all of it — finding F12 of
    docs/operations/tool-surface-audit-2026-09-12.md.

    Replacing the dict makes ``/mcp/`` advertise the bytes the interface
    contract hashes, and changes nothing about what the transport accepts: the
    argument model is untouched, so ``enable_extra_argument_passthrough`` still
    applies to it, and the advertised bounds are enforced where they always
    were, by the handler's Pydantic model in ``validate_params``. Pinned by
    tests/test_mcp_schema_parity.py.

    WHY THAT IS SAFE, stated precisely, because the obvious version of this
    sentence is false. Dispatch never consults this dict on either major:
    ``Tool.run()`` validates through ``fn_metadata``, and FastMCP registers its
    low-level ``call_tool`` with ``validate_input=False``. On mcp 1.x
    ``list_tools()`` is then the only reader. On mcp 2.x it is NOT — the
    streamable-HTTP modern path replays the server's own tools/list and hands
    the advertised schema to ``validate_mcp_param_headers``
    (``_streamable_http_modern.py`` -> ``mcp/shared/inbound.py``), which can
    reject a call before dispatch. That path is inert here for a reason that is
    a property of the SCHEMA'S CONTENT rather than of the transport or the
    negotiated protocol version: it iterates only schema positions carrying an
    ``x-mcp-header`` key, and no UNITARES schema has one, so the loop body
    never runs. Prefer that reason to a protocol-version argument, which erodes
    as clients upgrade.

    The consequence to keep in mind before adding a keyword to the catalog:
    Pydantic's regeneration used to DROP unknown keywords, so before this
    change nothing a catalog declared could reach that path at all. Now the
    catalog is the advertised schema, so a future ``x-mcp-header`` in it would
    arm a live rejection path rather than being silently discarded.

    Mutated in place only for symmetry with
    ``apply_alias_schema_property_overrides``, which already edited this dict.
    ``Tool`` is a plain unfrozen pydantic model on both majors, so assigning a
    new dict would work identically; nothing here depends on the object's
    identity. The ``deepcopy`` is likewise insurance rather than load-bearing —
    ``advertised_input_schema`` already returns a fresh object graph per call —
    and it is kept so that a future caching change upstream cannot alias the
    catalog into FastMCP's tool.
    """
    parameters = getattr(registered_tool, "parameters", None)
    if not isinstance(parameters, dict) or not isinstance(schema, dict):
        return False
    replacement = copy.deepcopy(schema)
    parameters.clear()
    parameters.update(replacement)
    return True


def _session_id_from_ctx(ctx: Context | None) -> str | None:
    """
    Resolve a stable per-client session identifier for identity binding.

    Uses SessionSignals when available (set by ASGI wrapper), otherwise
    falls back to legacy extraction paths.
    """
    # Check SessionSignals first (set by ASGI wrapper / ConnectionTrackingMiddleware)
    try:
        from src.mcp_handlers.context import get_session_signals
        signals = get_session_signals()
        if signals:
            # Same priority as derive_session_key, minus async pin lookup
            return (
                signals.x_session_id
                or (f"mcp:{signals.mcp_session_id}" if signals.mcp_session_id else None)
                or signals.oauth_client_id
                or signals.x_client_id
                or signals.ip_ua_fingerprint
            )
    except Exception:
        pass

    # Fallback: legacy extraction (for callers before signals are set)
    try:
        from src.mcp_handlers.context import get_mcp_session_id
        mcp_sid = get_mcp_session_id()
        if mcp_sid:
            return f"mcp:{mcp_sid}"
    except Exception:
        pass

    if ctx is None:
        return None

    try:
        req = ctx.request_context.request
        if req is not None:
            client_id = getattr(req.state, "governance_client_id", None)
            if client_id:
                return client_id
    except Exception:
        pass

    try:
        if ctx.client_id:
            return ctx.client_id
    except Exception:
        pass
    return None


# ============================================================================
# Tool Registration Helper (Optimized)
# ============================================================================

# Cache tool wrappers to avoid recreating functions on every call
# Max size: 100 tools (future-proofing for dynamic tool registration)
# Every public capability is registered and stays directly dispatchable. The
# listing layer may advertise only the progressive entry set; ``use_tool`` is
# the callable gateway to the rest of this mounted table. The cache still needs
# headroom for the complete registered surface, not just its initial listing.
_MAX_TOOL_WRAPPER_CACHE_SIZE = 100
_tool_wrappers_cache: Dict[str, callable] = {}

def get_tool_wrapper(tool_name: str):
    """
    Get cached tool wrapper or create new one.

    Optimized version that caches wrappers to avoid function creation overhead.
    Each wrapper calls dispatch_tool which routes to @mcp_tool decorated handlers.

    Cache has size limit (100 tools) to prevent unbounded growth if dynamic
    tool registration is added in the future.
    """
    if tool_name not in _tool_wrappers_cache:
        # Check cache size limit (future-proofing)
        if len(_tool_wrappers_cache) >= _MAX_TOOL_WRAPPER_CACHE_SIZE:
            logger.warning(
                f"Tool wrapper cache size limit reached ({_MAX_TOOL_WRAPPER_CACHE_SIZE}). "
                f"Cache contains {len(_tool_wrappers_cache)} tools. "
                f"Consider increasing _MAX_TOOL_WRAPPER_CACHE_SIZE if dynamic tool registration is used."
            )
            # Don't fail - allow cache to grow slightly beyond limit
            # But log warning for visibility
        async def wrapper(**kwargs):
            start_time = time.time()
            logger.info(f"[TOOL_WRAPPER] {tool_name}: called with keys={list(kwargs.keys())}")
            # #1387: this wrapper is the ONLY path MCP-protocol clients take
            # (FastMCP /mcp streamable-HTTP and /sse). Until now it incremented
            # Prometheus counters and wrote NOTHING to audit.tool_usage, so
            # every MCP tool call in the fleet's history — including every
            # `request_review` / `dialectic(action="request")` an agent ever
            # made, and every identity refusal — was invisible to the table
            # that the adoption question is asked of. Never wired; not a
            # regression.
            #
            # The payload is built here, before dispatch, because dispatch_tool
            # runs params_step.resolve_alias which mutates `kwargs` in place.
            # `session_id` is read before dispatch for stable telemetry. Actor
            # identity is resolved only from the middleware-owned handoff at
            # the exit point; a raw request agent_id may be a target, legacy
            # reference, or rejected impersonation attempt.
            # Caller copies of reserved dispatch keys go before anything reads
            # kwargs: the Wave-3a BEAM branch below returns without
            # dispatch_tool (whose pipeline strips them), and _record reads
            # the middleware handoff for audit attribution.
            usage_payload = {}
            session_id = None
            dispatch_metadata_sanitized = False
            nested_delegated = False

            def _record(success, error_type=None, result=None):
                """Fire-and-forget audit row.

                ``record_tool_usage`` is contractually non-raising, but this
                sits INSIDE the wrapper's try/except: an unexpected raise here
                would be caught below and turned into an error envelope, i.e.
                telemetry would have broken a working tool call. Guarded so
                that cannot happen at any exit point, including the exception
                handler (where a raise would propagate to the client).
                """
                try:
                    # Actor attribution accepts only the dispatch middleware's
                    # resolver-owned handoff. Raw kwargs["agent_id"] may name a
                    # target or a rejected impersonation attempt, so it must
                    # never outrank (or substitute for) caller proof.
                    #
                    # The handoff is load-bearing, not a nicety: `dialectic` is in
                    # inject_identity's `browsable_data_tools`, so no public
                    # agent_id is injected for it, and the handler's own
                    # `arguments["agent_id"]` write lands in validate_params'
                    # COPY. Without it a strongly-bound agent's
                    # `request_review` audits as agent_id=NULL — countable but
                    # not attributed, which is exactly the question #1387 was
                    # opened to answer. Same for knowledge(action="search").
                    # If sanitation itself unexpectedly failed, the raw kwargs
                    # are not safe for attribution.  Still emit an anonymous
                    # error row rather than trusting a forged handoff.
                    if is_inferred_identity_refusal(error_type):
                        agent_id = None
                    else:
                        agent_id = (
                            resolve_dispatch_bound_agent_id(kwargs)
                            if dispatch_metadata_sanitized
                            else None
                        )
                        if result is not None:
                            agent_id = resolve_minted_agent_id(tool_name, agent_id, result)
                    record_tool_usage(
                        tool_name=tool_name,
                        agent_id=agent_id,
                        success=success,
                        error_type=error_type,
                        latency_ms=int((time.time() - start_time) * 1000),
                        session_id=session_id,
                        payload=usage_payload,
                        # This wrapper wrote NOTHING before #1387. Adding an
                        # audit row must not also enrol a whole transport in
                        # the JSONL behavioural-sensor feed or start it
                        # refreshing agent:/ presence leases — neither is a
                        # telemetry change and neither was measured here.
                        audit_only=True,
                        actor_verified=bool(agent_id),
                    )
                except Exception as telemetry_error:  # pragma: no cover - defensive
                    logger.debug(
                        "[TOOL_WRAPPER] %s: tool_usage record failed (non-fatal): %s",
                        tool_name,
                        telemetry_error,
                    )

            try:
                # Keep untrusted JSON/resource-limit failures inside the
                # wrapper's normal error envelope and audit path.  Expected
                # malformed wrapper shapes are treated as opaque by the
                # sanitizer and the dispatch pipeline.
                remove_reserved_dispatch_keys(kwargs)
                dispatch_metadata_sanitized = True
                # Only typed calls carry the argument model's dropped names.
                # use_tool validates after unwrapping in the dispatch pipeline.
                error = None
                if tool_name == "request_review":
                    dropped = kwargs.pop(DROPPED_ARGUMENTS_KEY, None)
                    if isinstance(dropped, list):
                        error = review_action_error(tool_name, kwargs, dropped=dropped)
                usage_payload = build_tool_usage_payload(tool_name, kwargs)
                session_id = kwargs.get("client_session_id")

                # Wave 3a per-tool routing table (RFC docs/proposals/
                # beam-wave-3a-read-only-handlers.md v0.2 §3.1). If the
                # tool has been cut over to BEAM, attempt the BEAM proxy
                # with §3.2's 500ms hard timeout. On any BEAM failure mode
                # we fall back to the existing Python dispatch — silent
                # skip is the worst possible outcome per §3.2.
                #
                # Hot-path discipline: the lookup is O(1) and cheap. For a
                # tool NOT in the routing table -- every tool, until an
                # explicit cutover adds a row -- the lookup returns None and
                # the existing dispatch fires unchanged. Imports
                # are at module top-level (FIND-A3 review fold) so the
                # per-call cost is zero and ``patch()``-style mocks work.
                beam_url = _wave3a_get_route(tool_name)
                if beam_url is not None and probe_supports_call(tool_name, kwargs):
                    proxy_result = await _wave3a_proxy_to_beam(
                        tool_name=tool_name,
                        beam_url=beam_url,
                        kwargs=kwargs,
                    )
                    if proxy_result.ok:
                        # BEAM succeeded — return its response unchanged.
                        # Python implementation MUST NOT be touched.
                        duration = time.time() - start_time
                        TOOL_CALLS_TOTAL.labels(
                            tool_name=tool_name, status="success"
                        ).inc()
                        TOOL_CALL_DURATION.labels(tool_name=tool_name).observe(
                            duration
                        )
                        _record(True)
                        return proxy_result.response
                    # Only failed attempts emit §4.2 events.
                    reason = proxy_result.fallback_reason
                    logger.info(
                        "[TOOL_WRAPPER] %s: BEAM %s (reason=%s)",
                        tool_name,
                        "bypass" if reason == "resolve_session" else "fallback",
                        reason,
                    )

                # Dispatch to existing handler (which has @mcp_tool timeout protection)
                from src.mcp_handlers.context import (
                    reset_nested_tool_invoker,
                    set_nested_tool_invoker,
                )

                async def _nested_invoker(target_name, target_arguments):
                    nonlocal nested_delegated
                    nested_delegated = True
                    return await _invoke_mcp_nested_tool(
                        target_name,
                        target_arguments,
                        outer_arguments=kwargs,
                    )

                invoker_token = set_nested_tool_invoker(_nested_invoker)
                try:
                    result = [error] if error is not None else await dispatch_tool(tool_name, kwargs)
                finally:
                    reset_nested_tool_invoker(invoker_token)

                # Record successful call metrics
                duration = time.time() - start_time
                if not nested_delegated:
                    TOOL_CALLS_TOTAL.labels(tool_name=tool_name, status="success").inc()
                    TOOL_CALL_DURATION.labels(tool_name=tool_name).observe(duration)

                if result is None:
                    TOOL_CALLS_TOTAL.labels(tool_name=tool_name, status="not_found").inc()
                    _record(False, error_type="unknown_tool")
                    return {"success": False, "error": f"Tool '{tool_name}' not found"}

                # classify_tool_result reads the handler payload, so it sees
                # both plain error_response() failures AND the #425 typed
                # identity refusal (which is deliberately success-SHAPED —
                # see _identity_refusal_status). A refused call is now
                # countable instead of auditing as a succeeding anonymous one.
                success, error_type = classify_tool_result(result)
                if not nested_delegated:
                    _record(success, error_type=error_type, result=result)

                # Handlers return JSON in TextContent.text; parse it and return
                # the object. use_tool's nested invoker reads this dict, and the
                # /mcp/ registration renders it back into one compact text block
                # (_mcp_wire_result). No tool declares an outputSchema: both
                # registrars pass structured_output=False.
                if isinstance(result, (list, tuple)) and len(result) > 0:
                    first_result = result[0]
                    if hasattr(first_result, 'text'):
                        text = first_result.text
                        try:
                            return json.loads(text)
                        except Exception:
                            return {"success": True, "text": text}

                return {"success": True, "result": str(result)}

            except (KeyboardInterrupt, SystemExit):
                # Let system exceptions propagate (for proper shutdown)
                # These should not be caught by error handlers
                raise
            except Exception as e:
                # Record error metrics
                duration = time.time() - start_time
                if not nested_delegated:
                    TOOL_CALLS_TOTAL.labels(tool_name=tool_name, status="error").inc()
                    TOOL_CALL_DURATION.labels(tool_name=tool_name).observe(duration)

                # Log error for visibility
                # Note: @mcp_tool decorator on handlers also catches exceptions,
                # but dispatch_tool may raise before reaching handler (e.g., rate limit)
                logger.error(f"Error in tool wrapper {tool_name}: {e}", exc_info=True)
                if not nested_delegated:
                    _record(False, error_type=type(e).__name__)
                return {"success": False, "error": str(e), "error_type": type(e).__name__}

        wrapper.__name__ = tool_name
        wrapper.__doc__ = f"Wrapper for {tool_name} tool"
        _tool_wrappers_cache[tool_name] = wrapper

    return _tool_wrappers_cache[tool_name]


def _mcp_wire_result(result):
    """Render a tool wrapper's dict as the one compact text block /mcp/ sends.

    Handed a dict, FastMCP renders it itself with
    ``pydantic_core.to_json(result, fallback=str, indent=2)``
    (``_convert_to_content`` in ``func_metadata``, on both SDK majors). The
    indentation told no reader anything: it was 13.5% of Claude Code
    governance tool-result bytes over the 14 days to 2026-09-28. This renders
    the same value with the same serializer and fallback, minus the indent, so
    the text differs from before only in whitespace outside strings. FastMCP
    passes a returned content block through unchanged. REST already answers
    with compact JSON.

    The text block is all an /mcp/ caller receives. Both registrars pass
    ``structured_output=False``, so no tool advertises an outputSchema and no
    result carries structuredContent on either major: compacting the text drops
    nothing a client reads. Anything other than a dict (a handler whose text
    parses to a JSON array or scalar) goes to FastMCP as before.
    """
    if isinstance(result, dict):
        return TextContent(
            type="text",
            text=pydantic_core.to_json(result, fallback=str).decode(),
        )
    return result


def _mcp_wire_handlers(get_handler):
    """``get_handler`` for the /mcp/ registrars: the same call, then
    :func:`_mcp_wire_result`.

    Only the FastMCP-registered typed wrappers take this. ``get_tool_wrapper``
    keeps returning the dict, because use_tool's nested invoker reads it, and
    ``get_handler`` is still called per call, as the typed wrapper always did,
    so a cleared wrapper cache takes effect on the next call.
    """

    def get_wire_handler(tool_name: str):
        handler = get_handler(tool_name)

        async def wire_handler(**kwargs):
            return _mcp_wire_result(await handler(**kwargs))

        return wire_handler

    return get_wire_handler


# ============================================================================
# AUTO-REGISTRATION SYSTEM
# ============================================================================
# Instead of manually decorating each tool, we auto-register from tool_schemas.py
# This prevents tools from getting out of sync between schemas and SSE server.

# Tools whose typed wrapper is built with a session extractor, which would
# inject client_session_id from the FastMCP Context when a client omits it.
# On a real /mcp/ call that injection never runs: FastMCP None-fills the
# declared argument first (see the comment at the wrapper's inject site), and
# the nested use_tool path (_invoke_mcp_nested_tool) does not inject either,
# so membership changes nothing a caller can observe today. Matched on the
# call: the tool registrar asks about each registered tool and the alias
# registrar about each workflow alias, and an alias gets the extractor exactly
# when its tool does. The set named thirteen
# pre-consolidation names until 2026-09 (store_knowledge_graph, observe_agent,
# export_to_file, ...); both registrars only ever ask about registered tools
# and aliases of them, so those entries were never read, and the routers that
# absorbed them (knowledge, agent, observe, export) are not members. Which
# routers should be is an open decision (tool-surface audit F5), not a repair.
TOOLS_NEEDING_SESSION_INJECTION = call_set(
    "registrar.session_injection",
    tools={
        "onboard",
        "identity",
        "process_agent_update",
        "get_governance_metrics",
        "search_knowledge_graph",
        "leave_note",
        "mark_response_complete",
        "dialectic",
    },
)


async def _invoke_mcp_nested_tool(
    tool_name: str,
    arguments: Dict[str, object],
    *,
    outer_arguments: Dict[str, object],
):
    """Re-enter the MCP target wrapper with direct-call session semantics.

    A target named through ``use_tool`` must resolve its session exactly as
    the same target named directly with the same credentials. On a direct
    /mcp/ call nothing copies the transport session into
    ``client_session_id``: FastMCP None-fills the declared argument before
    the typed wrapper runs, so the wrapper's inject branch never fires (see
    the comment at its inject site), and ``derive_session_key`` resolves an
    omitted id from the transport signals themselves. This path therefore
    injects nothing either.

    It used to reproduce the typed wrapper's per-target injection for the
    session-injected set (``TOOLS_NEEDING_SESSION_INJECTION``), flagged as
    transport-injected (b79f737e). The same credentials then resolved
    differently through ``use_tool``: a header-only ``sync_state`` derived
    ``x_session_id`` / caller_asserted directly but was refused under strict
    identity through ``use_tool`` (the injected header read as
    server_inferred); a proof-less ``check_working_state`` short-circuited to
    unbound directly, while through ``use_tool`` the injected id counted as
    proof and the read resolved; and a fingerprint-only write was keyed on the
    raw fingerprint instead of reaching the step-7 pin. Pinned by
    tests/test_use_tool_session_parity.py.

    Session parity is all this path gives. It does not apply the target's
    FastMCP argument schema, so an argument that schema drops on a direct
    call (``agent_id`` or ``agent_uuid`` on the metrics tools) still reaches
    a nested target.
    """
    from src.mcp_handlers.context import (
        reset_csid_transport_injected,
        set_csid_transport_injected,
    )
    from src.mcp_handlers.introspection.tool_introspection import (
        merge_use_tool_outer_identity,
    )

    # ``use_tool`` itself is not session-injected, so every outer identity key
    # reached these arguments only because the caller sent it. It is caller
    # input and behaves exactly as if it had appeared on a directly named
    # target, which is why the flag starts down, as the typed wrapper sets it
    # on every direct call. An explicit nested client_session_id, including an
    # explicit empty one, wins.
    nested, conflict_error = merge_use_tool_outer_identity(
        tool_name,
        dict(arguments or {}),
        dict(outer_arguments or {}),
        csid_transport_injected=False,
    )
    if conflict_error is not None:
        return json.loads(conflict_error[0].text)
    csid_token = set_csid_transport_injected(False)
    try:
        return await get_tool_wrapper(tool_name)(**nested)
    finally:
        reset_csid_transport_injected(csid_token)

# FastMCP validates tool arguments before dispatch_tool sees them. For these
# internal/provenance-heavy tools, UNITARES dispatch middleware is the source of
# truth and must receive caller-supplied extra fields unchanged.
EXTRA_ARGUMENT_PASSTHROUGH_TOOLS = {
    "process_agent_update",
}

# Knowledge-graph creation keeps exactly these unadvertised extras: the
# harness-stamped runtime provenance of the call and the subagent marker
# (provenance_context.py records them in the row's write context). They stay
# out of the listed schema so agents are not invited to fill them in; any
# other unknown argument is still dropped. An alias gets it by its own name,
# not through its target: search_shared_memory also targets `knowledge`.
_KG_WRITE_PROVENANCE_KEYS = frozenset(
    {"runtime_provenance", "execution_scope", "subagent_type"}
)
SELECTED_ARGUMENT_PASSTHROUGH_TOOLS: Dict[str, frozenset] = {
    # The advertised alias stays focused on opening a review. Explicit
    # reads must keep their selectors and filters through FastMCP as well.
    "request_review": frozenset({
        "action", "op", "session_id", "check_timeout", "fields", "status", "limit", "include_transcript",
    }),
    "knowledge": _KG_WRITE_PROVENANCE_KEYS,
    "store_finding": _KG_WRITE_PROVENANCE_KEYS,
    "leave_note": _KG_WRITE_PROVENANCE_KEYS,
}

# An action-injecting alias inherits its router's WHOLE schema, so the alias
# advertises capabilities its own name disclaims. `search_shared_memory` injects
# action="search" but shipped all 47 `knowledge` parameters, `content`,
# `summary`, `discovery_id` and `superseded_by` among them. A caller that wants
# to *update* an entry reads the schema — where the real affordances are — sees
# `discovery_id` on a tool called "search", and picks it. Measured 2026-08-11: a
# local gemma4 handed the live tool list picked `search_shared_memory` for an
# update task in 3 of 3 trials. It is also the shape of the largest live
# validation-error bucket (`knowledge` action=update/store, 73 rows since 08-01).
#
# ⚠️ This narrowing does NOT fix that model's tool choice, and must not be sold
# as if it does. Re-running the same probe against the narrowed surface: still
# 3 of 3 for `search_shared_memory`. So were two follow-ups — spelling "UPDATE"
# into the router's first description line, and renaming the alias to
# `search_only_shared_memory`. What DID move it was removing the workflow
# aliases entirely: 0/3 -> 3/3, the model reaching `knowledge` directly. The
# aliases occupy the router's semantic space, so an action no alias names gets
# absorbed by the nearest-sounding one. That is a surface-design question for
# the operator, not something a schema edit settles.
#
# This change is kept on its own merit: a tool whose name says "search" should
# not advertise how to store and supersede. Same class as the host-adapter fix —
# stop misdescribing, independent of whether any given model notices.
#
# These are SUBTRACTED from the router's schema rather than replaced by the
# narrow handler's, because the narrow handler's own schema is incomplete: the
# search path reads `include_archived` and `include_cold`, which
# `search_knowledge_graph` never declares. Replacing would have silently dropped
# working parameters. Subtracting cannot.
#
# Membership rule: a parameter belongs here only if the action's code path never
# reads it — verified against the handler source, and pinned by
# tests/test_alias_schema_narrowing.py so the list cannot rot into a lie. Every
# name below belongs to another action; no filter is removed. FastMCP validates
# alias arguments before dispatch. Without extra-argument passthrough its
# argument model silently discards undeclared fields, so dropping a real filter
# would silently remove its effect — hence "never read", not "rarely used".
#
# Keep-lists define friendly task verbs whose wire contract intentionally spans
# fewer fields than their implementation router. ``request_review`` combines
# request fields and the thesis fields used by its one-call experience; it must
# not advertise get/list/antithesis/synthesis controls merely because dialectic
# implements them too.
#
# Names are the ROUTER's, not the narrow tool's — `knowledge(action='update')`
# routes to `update_discovery_status_graph`, but that handler's own schema says
# `new_status` while the code path reads `status`. Verified against
# `_parse_knowledge_update_request`. Identity params are added back below.
# Alias-specific advertised schema overrides. The canonical knowledge router
# remains full-by-default for compatibility; the task-verb read alias returns
# its compact experience envelope unless the caller explicitly requests full.
# The overrides are applied once, when build_alias_input_schema builds the
# catalog alias schema; the registrar then advertises that schema verbatim
# (_advertise_catalog_schema) instead of re-applying them to whatever FastMCP
# reconstructed from the wrapper signature.
def auto_register_all_tools(mcp, *, only_missing: bool = False):
    """
    Auto-register tools from tool_schemas.py with typed signatures.

    Only registers tools that are in the decorator registry (register=True).
    Tools with register=False in @mcp_tool decorator are skipped. Every
    registered tool is discoverable; legacy mode settings have no effect.

    This generates wrappers with explicit parameter signatures from JSON schemas,
    allowing FastMCP to infer correct schemas without kwargs wrapping.

    Benefits:
    - Claude.ai sends parameters directly (no kwargs wrapper needed)
    - CLI's kwargs wrapping still works (dispatch_tool unwraps)
    - Proper client autocomplete from typed signatures
    - Compact schema annotations keep discovery descriptions bounded

    Adding a tool: one ToolMeta record in src/tool_meta.py, its *Params
    model, its description in src/tool_descriptions.py, and the @mcp_tool
    handler under mcp_handlers/ (docs/dev/TOOL_REGISTRATION.md, step 1).

    The SSE server will automatically pick it up.
    """
    from src.tool_schemas import get_tool_definitions
    from src.mcp_handlers.support.wrapper_generator import (
        create_typed_wrapper,
        enable_extra_argument_passthrough,
    )
    from src.mcp_handlers.decorators import get_tool_registry
    from src.tool_mode_listing import advertised_tool_names
    from src.tool_modes import TOOL_MODE

    # Titles are kept here on purpose. The registered schema is what /mcp/
    # advertises (see _advertise_catalog_schema), and the listing applies the
    # generated-annotation policy on every tools/list
    # (src/tool_mode_listing.py); stripping at registration would make the
    # title/null-default restore switches no-ops on this transport.
    tools = get_tool_definitions(property_titles="keep", null_defaults="keep")
    registered_count = 0
    skipped_count = 0
    unadvertised_count = 0

    # Get tools that are registered (register=True in @mcp_tool decorator)
    registered_tools = get_tool_registry()

    # The mode is NOT applied here. Every register=True handler is registered
    # so it dispatches by name on /mcp/ exactly as it does on REST and stdio;
    # Legacy mode settings no longer filter discovery either.
    # The advertised set is computed once, for the log line only.
    try:
        advertised = advertised_tool_names(TOOL_MODE)
    except Exception:  # pragma: no cover - logging aid only
        advertised = None

    # /mcp/ sends the wrapper's dict as compact text, not FastMCP's indent=2.
    wire_handlers = _mcp_wire_handlers(get_tool_wrapper)

    for tool in tools:
        tool_name = tool.name
        if only_missing:
            manager = getattr(mcp, "_tool_manager", None)
            if manager is not None and manager.get_tool(tool_name) is not None:
                continue

        # Skip tools not in registry (register=False in decorator)
        if tool_name not in registered_tools:
            skipped_count += 1
            continue

        if advertised is not None and tool_name not in advertised:
            unadvertised_count += 1

        description = tool.description or f"Tool: {tool_name}"
        input_schema = get_tool_input_schema(tool, {}) or {}
        inject_session = TOOLS_NEEDING_SESSION_INJECTION.matches(tool_name)

        try:
            # Create typed wrapper with explicit parameter signature
            wrapper = create_typed_wrapper(
                tool_name=tool_name,
                input_schema=input_schema,
                get_handler=wire_handlers,
                inject_session=inject_session,
                session_extractor=_session_id_from_ctx,
            )

            # Register with FastMCP. It infers an argument model (what the
            # transport accepts) from the signature; the schema it derives
            # from that model is then replaced by the catalog's (what the
            # transport advertises).
            mcp.tool(
                description=description,
                structured_output=False,
                **_annotation_kwargs(tool_name),
            )(wrapper)
            registered_tool = _registered_tool(mcp, tool_name)
            if registered_tool is None:
                logger.warning(
                    "Registered %s but the FastMCP tool manager does not expose "
                    "it: /mcp/ will advertise the regenerated schema instead of "
                    "the catalog's, and extra argument passthrough cannot be "
                    "enabled",
                    tool_name,
                )
            else:
                _advertise_catalog_schema(registered_tool, input_schema)
                if tool_name in EXTRA_ARGUMENT_PASSTHROUGH_TOOLS:
                    if enable_extra_argument_passthrough(registered_tool):
                        logger.info(
                            "Enabled extra argument passthrough for %s",
                            tool_name,
                        )
                elif tool_name in SELECTED_ARGUMENT_PASSTHROUGH_TOOLS:
                    enable_extra_argument_passthrough(
                        registered_tool,
                        SELECTED_ARGUMENT_PASSTHROUGH_TOOLS[tool_name],
                    )
                else:
                    # Nothing passes through; a name the schema lacks is still
                    # dropped, and now the response says so.
                    enable_extra_argument_passthrough(registered_tool, frozenset())
            registered_count += 1

        except Exception as e:
            logger.warning(f"Failed to auto-register tool {tool_name}: {e}")

    logger.info(
        f"[AUTO_REGISTER] Registered {registered_count} tools, "
        f"skipped {skipped_count} (not in registry); "
        f"{unadvertised_count} registered but not advertised in tools/list "
        f"(mode={TOOL_MODE})"
    )
    return registered_count


# ============================================================================
# COMMON ALIASES - Register most-guessed tool names as thin MCP wrappers
# ============================================================================
# Aliases are resolved at dispatch time (tool_stability.py), but FastMCP rejects
# unknown tool names before dispatch runs. These register the top aliases so
# agents can use intuitive names like status() without "Unknown tool" errors.

def _register_common_aliases(mcp):
    from src.interface_contract import (
        build_alias_tool_definition,
        workflow_alias_names_for_mode,
    )
    from src.mcp_handlers.tool_stability import (
        resolve_tool_alias,
    )
    from src.mcp_handlers.support.wrapper_generator import (
        create_typed_wrapper,
        enable_extra_argument_passthrough,
    )
    from src.tool_modes import TOOL_MODE
    from src.tool_schemas import get_tool_definitions

    # One catalog build for every alias, titles kept for the reason given in
    # auto_register_all_tools. Each alias schema is narrowed from it by
    # build_alias_tool_definition, property overrides included, in the
    # resolved field-description mode — so the schema advertised below is the
    # same object REST and stdio serve, with nothing re-applied on top.
    definitions = get_tool_definitions(
        property_titles="keep",
        null_defaults="keep",
    )

    # Every workflow alias is registered in every mode, for the same reason
    # every handler is: the mode filters tools/list, not dispatch. A lite-only
    # alias such as search_shared_memory therefore still resolves on a
    # minimal-mode /mcp/ mount for a caller that knows the name.
    common = workflow_alias_names_for_mode("full")
    advertised_aliases = set(workflow_alias_names_for_mode(TOOL_MODE))
    wire_handlers = _mcp_wire_handlers(get_tool_wrapper)
    count = 0
    for alias_name in common:
        actual, info = resolve_tool_alias(alias_name)
        if not info:
            continue

        try:
            # The transport-neutral contract owns the alias schema. REST and
            # stdio discovery consume the same Tool definition. A missing
            # implementation schema leaves the alias unadvertised.
            alias_tool = build_alias_tool_definition(
                alias_name, definitions=definitions
            )
            actual_schema = get_tool_input_schema(alias_tool, {}) or {}
            wrapper = create_typed_wrapper(
                tool_name=alias_name,
                input_schema=actual_schema,
                get_handler=wire_handlers,
                inject_session=TOOLS_NEEDING_SESSION_INJECTION.matches(alias_name),
                session_extractor=_session_id_from_ctx,
            )
            desc = alias_tool.description or f"Alias for {actual}"
            mcp.tool(
                description=desc,
                structured_output=False,
                **_annotation_kwargs(alias_name),
            )(wrapper)
            registered_tool = _registered_tool(mcp, alias_name)
            if registered_tool is not None:
                _advertise_catalog_schema(registered_tool, actual_schema)
                if actual in EXTRA_ARGUMENT_PASSTHROUGH_TOOLS:
                    enable_extra_argument_passthrough(registered_tool)
                elif alias_name in SELECTED_ARGUMENT_PASSTHROUGH_TOOLS:
                    # By the alias's own name only: search_shared_memory and
                    # update_finding also target `knowledge` and record nothing.
                    enable_extra_argument_passthrough(
                        registered_tool,
                        SELECTED_ARGUMENT_PASSTHROUGH_TOOLS[alias_name],
                    )
                else:
                    enable_extra_argument_passthrough(registered_tool, frozenset())
            count += 1
        except Exception as e:
            logger.debug(f"[ALIAS] Failed to register {alias_name}: {e}")

    if count:
        logger.info(
            f"[AUTO_REGISTER] Registered {count} workflow aliases; "
            f"{len(advertised_aliases)} advertised in tools/list (mode={TOOL_MODE})"
        )
