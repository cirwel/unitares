"""REST tool surface: /v1/tools listing and /v1/tools/call execution.

Split out of src/http_api.py (see that module for route registration).
"""

from __future__ import annotations

import json
import os
from typing import Any, Awaitable, Callable

from starlette.responses import JSONResponse


from src.logging_utils import get_logger
from src.mcp_handlers.middleware.params_step import remove_reserved_dispatch_keys
from src.services.http_tool_service import (
    execute_http_tool,
    get_direct_http_tool_handler,
)
from src.services.http_request_parser import (
    HttpToolRequestError,
    deprecated_http_tool_payload,
    enrich_http_client_context,
    normalize_http_tool_name,
    parse_http_tool_request,
    read_bounded_json_body,
)
from src.mcp_compat import get_tool_input_schema
from src.interface_contract import (
    get_interface_contract_summary,
    get_public_tool_definitions,
)
from src.tool_annotations import annotation_payload

from src import http_agent_tokens
from src.http_routes import access

logger = get_logger(__name__)


def _serialize_mcp_content_item(item):
    """Convert MCP content items into JSON-serializable dicts."""
    if hasattr(item, "model_dump"):
        # by_alias keeps the MCP wire format (camelCase, e.g. `mimeType`). mcp
        # 1.x named the fields that way; 2.x renamed them to snake_case with the
        # camelCase kept as a serialization alias, so without by_alias the REST
        # surface would silently start emitting `mime_type`.
        return item.model_dump(exclude_none=True, by_alias=True)
    if isinstance(item, dict):
        return item
    if hasattr(item, "__dict__"):
        return {k: v for k, v in vars(item).items() if v is not None}
    return {"type": "unknown", "value": str(item)}


def _build_http_tool_response(tool_name: str, result) -> dict:
    """Normalize MCP handler output into the HTTP API response contract."""
    if result is None:
        return {
            "name": tool_name,
            "result": None,
            "success": False,
            "error": f"Tool '{tool_name}' returned no result"
        }

    if isinstance(result, (list, tuple)):
        if len(result) == 0:
            return {
                "name": tool_name,
                "result": None,
                "success": False,
                "error": f"Tool '{tool_name}' returned empty result"
            }

        if len(result) == 1 and hasattr(result[0], "text"):
            try:
                parsed = json.loads(result[0].text)
                return {"name": tool_name, "result": parsed, "success": True}
            except json.JSONDecodeError:
                text_result = result[0].text if result[0].text else "{}"
                return {"name": tool_name, "result": text_result, "success": True}

        return {
            "name": tool_name,
            "result": {"content": [_serialize_mcp_content_item(item) for item in result]},
            "success": True,
        }

    if isinstance(result, dict):
        return {"name": tool_name, "result": result, "success": True}

    result_str = str(result) if result else "null"
    return {"name": tool_name, "result": result_str, "success": True}


def _normalize_http_tool_name(body: dict, mcp_server_name: str) -> str:
    """Compatibility wrapper for callers importing the former local helper."""
    return normalize_http_tool_name(body, mcp_server_name)


def _serialize_tool_annotations(tool) -> dict | None:
    """MCP annotations for one tool in wire spelling, or None when it has none.

    Prefers what the definition itself carries, so a surface that overrode a
    hint keeps its override, and falls back to the table for a ``Tool`` built
    without them. ``by_alias`` for the same reason
    :func:`_serialize_mcp_content_item` uses it: mcp 2.x renamed these fields
    to snake_case and kept camelCase only as a serialization alias, so without
    it this route would start emitting ``read_only_hint`` on a version bump.
    """
    annotations = getattr(tool, "annotations", None)
    if annotations is not None and hasattr(annotations, "model_dump"):
        dumped = annotations.model_dump(exclude_none=True, by_alias=True)
        if dumped:
            return dumped
    if isinstance(annotations, dict) and annotations:
        return dict(annotations)
    return annotation_payload(tool.name)


# ---------------------------------------------------------------------------
# Endpoint handlers
# ---------------------------------------------------------------------------

async def http_list_tools(request):
    """List all tools in OpenAI-compatible format

    Query params:
        mode: ``progressive`` (default) or ``full``. Legacy values retain the
            process default so old configuration cannot select a stale profile.
    """
    http_api_token = os.getenv("UNITARES_HTTP_API_TOKEN")
    try:
        if not access._check_http_auth(request, http_api_token=http_api_token):
            return access._http_unauthorized()
        from src.tool_modes import TOOL_MODE

        requested_mode = str(request.query_params.get("mode", TOOL_MODE)).lower()
        query_mode = (
            requested_mode
            if requested_mode in {"progressive", "full"}
            else TOOL_MODE
        )

        filtered_tools = get_public_tool_definitions(query_mode)
        all_tools = get_public_tool_definitions("full")
        try:
            from src.checkin_experiment import (
                apply_listed_tools_wording,
                warm_experiment_ledger_async,
            )

            await warm_experiment_ledger_async()
            filtered_tools = apply_listed_tools_wording(
                filtered_tools,
                surface="http_tools_list",
                signals=access._build_http_session_signals(request),
            )
        except Exception as exc:  # pragma: no cover - telemetry never breaks discovery
            logger.debug("GET /v1/tools exposure telemetry skipped: %s", exc)

        openai_tools = []
        for tool in filtered_tools:
            description = tool.description.split("\n")[0] if tool.description else f"Tool: {tool.name}"
            entry = {
                "type": "function",
                "function": {
                    "name": tool.name,
                    "description": description,
                    "parameters": get_tool_input_schema(tool)
                }
            }
            # MCP annotations ride BESIDE the OpenAI function object, never
            # inside it: `function` has no `annotations` member and no
            # extension point, so burying them there would invent a field for a
            # schema that does not have one. A client reading this route as
            # OpenAI tools sees the same three keys it always did.
            #
            # They are here because this route is not only an OpenAI surface.
            # The deployed Glama container runs stdio as a proxy over it
            # (docker/glama/supervise.py sets UNITARES_STDIO_PROXY_HTTP_URL),
            # so _proxy_http_list_tools in src/mcp_server_std.py rebuilds every
            # Tool a scoring client ever sees from exactly this payload. Before
            # this member existed, 50 annotated definitions arrived there as 50
            # unannotated ones, with nothing failing. Removing it silently
            # restores that.
            annotations = _serialize_tool_annotations(tool)
            if annotations:
                entry["annotations"] = annotations
            openai_tools.append(entry)
        return JSONResponse({
            "tools": openai_tools,
            "count": len(openai_tools),
            "mode": query_mode,
            "total_available": len(all_tools),
            "interface_contract": get_interface_contract_summary(),
            "note": (
                "Progressive advertisement; discover the complete catalog with "
                "list_tools and invoke omitted names through use_tool."
                if query_mode == "progressive"
                else "Complete tool catalog advertised up front."
            ),
        })
    except Exception as e:
        logger.error(f"Error listing tools: {e}", exc_info=True)
        return JSONResponse({
            "tools": [],
            "count": 0,
            "error": str(e)
        }, status_code=500)


async def _inject_http_client_session(
    request, arguments: dict, tool_name: str | None = None
) -> str | None:
    from src.mcp_handlers.context import (
        get_session_resolution_source,
        set_csid_injected_source,
        set_csid_transport_injected,
        set_session_proof_origin,
        set_session_resolution_source,
    )

    set_csid_transport_injected(False)
    set_csid_injected_source(None)
    if "client_session_id" in arguments:
        set_session_proof_origin(None)
        set_session_resolution_source(None)
        return arguments.get("client_session_id")

    refresh_pin = True
    if tool_name is not None:
        from src.mcp_handlers.identity_bootstrap import (
            centralized_inferred_gate_policy,
            is_strict_identity_required,
        )

        if (
            is_strict_identity_required()
            and centralized_inferred_gate_policy(tool_name, arguments) is not None
        ):
            refresh_pin = False

    if refresh_pin:
        client_session_id, is_caller_asserted = await access._extract_client_session_id(
            request
        )
    else:
        client_session_id, is_caller_asserted = await access._extract_client_session_id(
            request, refresh_pin_ttl=False
        )
    arguments["client_session_id"] = client_session_id
    # Only a value the caller actually asserted (per `get_session_proof_origin`,
    # single-sourced in `_extract_client_session_id`) is NOT transport-injected.
    # A real signal — e.g. the documented X-Session-ID header — counts; a
    # fingerprint-only onboard-pin hit does not, even though it isn't the
    # purely-random fallback either, because the pin key (IP+UA) can be
    # shared by unrelated callers behind the same proxy pool or client string.
    set_csid_transport_injected(not is_caller_asserted)
    # Which signal produced the id, for the pre-onboard read gate: a
    # caller-asserted X-Client-Id is not flagged above, but it names a client,
    # not a process, and must not prove a read (see
    # identity/session.transport_session_is_read_proof).
    set_csid_injected_source(get_session_resolution_source())
    return client_session_id


async def _execute_http_tool_in_context(
    request,
    tool_name: str,
    arguments: dict,
    client_session_id: str | None,
    agent_scope: str | None = None,
    execute: Callable[[str, dict], Awaitable[Any]] | None = None,
):
    from src.mcp_handlers.context import (
        clear_continuity_token_invalid,
        get_deferred_pin_refresh_candidate,
        get_session_proof_origin,
        get_session_resolution_source,
        reset_caller_proof_exemption,
        reset_continuity_token_invalid,
        reset_credential_proof_uuid,
        reset_deferred_pin_refresh_candidate,
        reset_session_context,
        reset_session_proof_origin,
        reset_session_resolution_source,
        reset_session_signals,
        reset_unbound_resolution,
        reset_verified_token_proof_uuid,
        set_caller_proof_exemption,
        set_credential_proof_uuid,
        set_deferred_pin_refresh_candidate,
        set_session_context,
        set_session_proof_origin,
        set_session_resolution_source,
        set_session_signals,
        set_unbound_resolution,
        set_verified_token_proof_uuid,
    )

    signals = access._build_http_session_signals(request)
    from src.services.checkin_intake_handoff import (
        enrich_receipt_only_reply,
        finalize_intake_delivery_reply,
        get_active_intake_delivery,
        is_checkin_tool,
        make_grant_error_reply,
        verify_live_pg_agent_lifecycle,
    )

    active_delivery = get_active_intake_delivery()
    # Preserve the Python-signed original caller IP:UA fingerprint across BEAM
    # replay so UNITARES_SESSION_FINGERPRINT_CHECK=strict verifies the real
    # caller's fingerprint rather than BEAM's local HTTP client fingerprint.
    # Also scrub BEAM's own HTTP User-Agent/client_hint/provenance headers so
    # they neither perturb session-key derivation nor leak into runtime_provenance.
    # The original caller's descriptive transport_provenance is installed right
    # after live identity resolution succeeds (before phases.py:1079 runs), so a
    # caller's User-Agent cannot double-scope canonical mcp:*/x_session_id keys.
    if active_delivery is not None and active_delivery.claims is not None:
        from dataclasses import replace
        from src.services.checkin_delivery_grant import (
            TRANSPORT_PROVENANCE_OPTIONAL_FIELDS,
        )

        scrub_kwargs: dict[str, Any] = {
            field_name: None for field_name in TRANSPORT_PROVENANCE_OPTIONAL_FIELDS
        }
        if active_delivery.claims.client_fingerprint:
            scrub_kwargs["ip_ua_fingerprint"] = (
                active_delivery.claims.client_fingerprint
            )
        signals = replace(signals, **scrub_kwargs)

    if agent_scope is None and access._is_http_diagnostic_call(tool_name, arguments):
        from dataclasses import replace

        # A dashboard session or configured bearer can read diagnostics.
        # Admission on the local network alone conveys no such credential.
        signals = replace(signals, diagnostic_reader=access._check_http_auth(
            request, http_api_token=os.getenv("UNITARES_HTTP_API_TOKEN"),
            allow_trusted_network=False,
        ))
    signals_token = set_session_signals(signals)
    proof_token = set_session_proof_origin(get_session_proof_origin())
    resolution_source_token = set_session_resolution_source(
        get_session_resolution_source()
    )
    credential_proof_token = set_credential_proof_uuid(None)
    verified_token_proof_token = set_verified_token_proof_uuid(None)
    deferred_pin_token = set_deferred_pin_refresh_candidate(
        get_deferred_pin_refresh_candidate()
    )
    exemption_token = set_caller_proof_exemption(None)
    token_invalid_token = clear_continuity_token_invalid()
    unbound_res_token = set_unbound_resolution(None)
    # Start the identity context unbound. ``X-Agent-Id`` remains available in
    # SessionSignals as a compatibility/recovery hint, but it is caller input —
    # never a binding. Only access._resolve_http_bound_agent may stamp the context via
    # update_context_agent_id after it verifies a supported proof path (#1431).
    context_token = set_session_context(
        session_key=client_session_id,
        client_session_id=client_session_id,
    )
    try:
        from src.mcp_handlers.context import (
            get_context_resolved_agent_id,
            get_unbound_resolution,
        )

        if active_delivery is not None and active_delivery.claims is not None:
            # Defense-in-depth v0 UDS exclusion at delivery boundary (both live
            # request transport and signed original caller transport provenance).
            orig_transport = (
                active_delivery.claims.transport_provenance.get("transport")
                if isinstance(active_delivery.claims.transport_provenance, dict)
                else None
            )
            if (
                signals.transport == "uds"
                or signals.peer_pid is not None
                or orig_transport == "uds"
            ):
                uds_refusal = make_grant_error_reply(
                    "UDS substrate-claimed residents are excluded from check-in intake delivery in v0",
                    error_code="DELIVERY_GRANT_SUBSTRATE_EXCLUDED",
                    reason="substrate_resident_excluded",
                )
                return finalize_intake_delivery_reply(
                    uds_refusal,
                    delivery_ctx=active_delivery,
                    resolved_agent_id=None,
                    idempotency_key=arguments.get("idempotency_key"),
                )
            # Mandatory live PG re-validation BEFORE identity resolution so a PG
            # outage always returns retryable REGISTRY_UNAVAILABLE (even for
            # continuity_token / keyed sessions) and pauses/archives/revoked
            # non-keyed sessions/substrate claims are always enforced live.
            # On receipt_only lookups, pause/archive/substrate are skipped (so a
            # paused agent can still confirm an already-accepted checkpoint), while
            # non-keyed session revocation returns the same AUTHENTICATION_FAILED
            # as delivery so BEAM Forwarder parks cleanly at max_refusals.
            lifecycle_refusal = await verify_live_pg_agent_lifecycle(
                active_delivery.claims.agent_uuid,
                arguments=arguments,
                receipt_only=active_delivery.receipt_only,
            )
            if lifecycle_refusal is not None:
                return finalize_intake_delivery_reply(
                    lifecycle_refusal,
                    delivery_ctx=active_delivery,
                    resolved_agent_id=active_delivery.claims.agent_uuid,
                    idempotency_key=arguments.get("idempotency_key"),
                )

        await access._resolve_http_bound_agent(tool_name, arguments, signals)
        resolved = get_context_resolved_agent_id()
        if active_delivery is not None and active_delivery.claims is not None:
            if resolved is None:
                from src.mcp_handlers.identity_bootstrap import unbound_cause

                unbound = get_unbound_resolution()
                cause = unbound_cause(unbound)
                transient_reason = (
                    (unbound or {}).get("reason")
                    if isinstance(unbound, dict)
                    else None
                )
                if cause == "resolution_failed" or transient_reason in {
                    "substrate_check_unavailable",
                    "lookup_unavailable",
                }:
                    transient_reply = make_grant_error_reply(
                        "Live session identity lookup transiently failed; retry delivery",
                        error_code="REGISTRY_UNAVAILABLE",
                        error_category="system_error",
                        reason=transient_reason or "identity_resolution_failed",
                    )
                    return finalize_intake_delivery_reply(
                        transient_reply,
                        delivery_ctx=active_delivery,
                        resolved_agent_id=None,
                        idempotency_key=arguments.get("idempotency_key"),
                    )
                unresolved_reply = make_grant_error_reply(
                    "Live session identity could not be verified at delivery time",
                    error_code="AUTHENTICATION_FAILED",
                    reason="delivery_live_identity_unresolved",
                )
                return finalize_intake_delivery_reply(
                    unresolved_reply,
                    delivery_ctx=active_delivery,
                    resolved_agent_id=None,
                    idempotency_key=arguments.get("idempotency_key"),
                )
            if resolved is not None and resolved != active_delivery.claims.agent_uuid:
                mismatch_reply = make_grant_error_reply(
                    "Delivery grant identity does not match live session identity",
                    error_code="DELIVERY_GRANT_IDENTITY_MISMATCH",
                    reason="delivery_grant_identity_mismatch",
                )
                return finalize_intake_delivery_reply(
                    mismatch_reply,
                    delivery_ctx=active_delivery,
                    resolved_agent_id=resolved,
                    idempotency_key=arguments.get("idempotency_key"),
                )

        if agent_scope is not None:
            # An agent token authorizes its own agent's calls only. The caller
            # is resolved the normal way first; the token never binds it.
            if resolved is None:
                # The session's binding is gone from every store (an outage
                # longer than the session TTL). No client call can recreate
                # it, so say what can, instead of a bare scope refusal.
                raise HttpToolRequestError(
                    {
                        "success": False,
                        "error": "No live session binding for this client_session_id",
                        "error_type": "AgentTokenUnbound",
                        "recovery": (
                            "operator: scripts/ops/rebind-resident-session.sh "
                            "<agent_uuid> <client_session_id>"
                        ),
                    },
                    status_code=403,
                )
            if resolved != agent_scope:
                raise HttpToolRequestError(
                    {
                        "success": False,
                        "error": "This agent token does not belong to the resolved caller",
                        "error_type": "AgentTokenScope",
                    },
                    status_code=403,
                )
        prov_signals_token = None
        if active_delivery is not None and active_delivery.claims is not None:
            from dataclasses import replace
            from src.services.checkin_delivery_grant import (
                TRANSPORT_PROVENANCE_OPTIONAL_FIELDS,
            )

            tp = active_delivery.claims.transport_provenance
            if isinstance(tp, dict):
                prov_kwargs: dict[str, Any] = {
                    "transport": tp.get("transport") or "unknown",
                    **{
                        field_name: tp.get(field_name)
                        for field_name in TRANSPORT_PROVENANCE_OPTIONAL_FIELDS
                    },
                }
            else:
                prov_kwargs = {
                    "transport": "unknown",
                    **{
                        field_name: None
                        for field_name in TRANSPORT_PROVENANCE_OPTIONAL_FIELDS
                    },
                }
            prov_signals_token = set_session_signals(replace(signals, **prov_kwargs))
        try:
            result = await (execute or execute_http_tool)(tool_name, arguments)
        finally:
            if prov_signals_token is not None:
                reset_session_signals(prov_signals_token)
        if active_delivery is not None:
            result = finalize_intake_delivery_reply(
                result,
                delivery_ctx=active_delivery,
                resolved_agent_id=resolved,
                idempotency_key=arguments.get("idempotency_key"),
            )
        elif (
            arguments.get("receipt_only") is True
            and is_checkin_tool(tool_name)
        ):
            result = enrich_receipt_only_reply(
                result,
                agent_uuid=resolved,
                idempotency_key=arguments.get("idempotency_key"),
            )
        return result
    finally:
        reset_session_context(context_token)
        reset_unbound_resolution(unbound_res_token)
        reset_continuity_token_invalid(token_invalid_token)
        reset_caller_proof_exemption(exemption_token)
        reset_deferred_pin_refresh_candidate(deferred_pin_token)
        reset_verified_token_proof_uuid(verified_token_proof_token)
        reset_credential_proof_uuid(credential_proof_token)
        reset_session_resolution_source(resolution_source_token)
        reset_session_proof_origin(proof_token)
        reset_session_signals(signals_token)


def _http_tool_error_response(exc: Exception, body: Any) -> JSONResponse:
    if isinstance(exc, HttpToolRequestError):
        return JSONResponse(exc.payload, status_code=exc.status_code)
    if isinstance(exc, json.JSONDecodeError):
        logger.error("Invalid JSON in request: %s", exc, exc_info=True)
        return JSONResponse(
            {
                "success": False,
                "error": "Invalid JSON format",
                "error_type": "JSONDecodeError",
            },
            status_code=400,
        )
    if isinstance(exc, ValueError):
        logger.warning("Validation error: %s", exc)
        return JSONResponse(
            {
                "success": False,
                "error": str(exc),
                "error_type": "ValidationError",
            },
            status_code=400,
        )
    if isinstance(exc, KeyError):
        logger.warning("Missing required field: %s", exc)
        return JSONResponse(
            {
                "success": False,
                "error": f"Missing required field: {exc}",
                "error_type": "KeyError",
            },
            status_code=400,
        )

    tool_name = body.get("name", "unknown") if isinstance(body, dict) else "unknown"
    logger.error("Error calling tool '%s': %s", tool_name, exc, exc_info=True)
    error_message = "An error occurred processing your request"
    if isinstance(exc, (AttributeError, TypeError)):
        error_message = "Invalid request format"
    elif isinstance(exc, RuntimeError):
        error_message = "Service temporarily unavailable"
    return JSONResponse(
        {
            "name": tool_name if isinstance(tool_name, str) else None,
            "result": None,
            "success": False,
            "error": error_message,
            "error_type": type(exc).__name__,
        },
        status_code=500,
    )


async def http_call_tool(request):
    """Execute one canonical MCP tool through the REST transport boundary."""
    body = None
    try:
        # A per-agent token is the fallback when no other credential admits
        # the request (src/http_agent_tokens.py). It admits only its agent's
        # granted scopes, checked below and again once the caller is resolved.
        agent_grant = None
        agent_scope = None
        if not access._check_http_auth(
            request,
            http_api_token=os.getenv("UNITARES_HTTP_API_TOKEN"),
        ):
            agent_grant = http_agent_tokens.grant_for_bearer(
                access._bearer_from_header(request.headers.get("authorization"))
            )
            if agent_grant is None:
                return access._http_unauthorized()
            agent_scope = agent_grant.agent_uuid

        body = await read_bounded_json_body(request)
        parsed = parse_http_tool_request(
            body,
            mcp_server_name=request.state._http_api_mcp_server_name,
        )
        if agent_grant is not None:
            refusal = http_agent_tokens.call_refusal(
                parsed.tool_name,
                parsed.arguments,
                operator_header=request.headers.get("x-unitares-operator"),
                agent_id_header=request.headers.get("x-agent-id"),
                scopes=agent_grant.scopes,
            )
            if refusal:
                return JSONResponse(
                    {
                        "success": False,
                        "error": refusal,
                        "error_type": "AgentTokenScope",
                    },
                    status_code=403,
                )
            logger.info(
                "[HTTP] agent-token tool=%s agent=%s token=%s scopes=%s",
                parsed.tool_name,
                agent_grant.agent_uuid[:8],
                agent_grant.digest_prefix,
                "+".join(sorted(agent_grant.scopes)),
            )
        # Before client enrichment, session injection and prebind read the
        # arguments: only dispatch middleware may write these keys.
        remove_reserved_dispatch_keys(parsed.arguments)

        # Stage 2 internal intake delivery boundary: untrusted callers may never
        # supply `delivery_grant` or internal intake delivery headers.
        from src.services.checkin_intake_handoff import (
            handoff_enabled,
            has_intake_delivery_markers,
            is_authenticated_internal_intake,
            maybe_handoff_checkin,
            prepare_authenticated_intake_delivery,
            reset_active_intake_delivery,
            set_active_intake_delivery,
        )

        delivery_ctx = None
        if has_intake_delivery_markers(request.headers, parsed.arguments):
            if not is_authenticated_internal_intake(
                request.headers, agent_grant=agent_grant
            ):
                raise HttpToolRequestError(
                    {
                        "success": False,
                        "error": (
                            "Internal check-in intake delivery credentials are not "
                            "authorized on this caller"
                        ),
                        "error_code": "DELIVERY_GRANT_FORBIDDEN",
                        "error_category": "authorization_error",
                        "error_type": "AuthorizationError",
                    },
                    status_code=403,
                )
            delivery_ctx, grant_error = prepare_authenticated_intake_delivery(
                tool_name=parsed.tool_name,
                arguments=parsed.arguments,
            )
            if grant_error is not None:
                return JSONResponse(
                    _build_http_tool_response(parsed.tool_name, grant_error)
                )

        deprecated = deprecated_http_tool_payload(parsed.tool_name)
        if deprecated:
            return JSONResponse(deprecated)

        if delivery_ctx is None:
            detected_client, detected_model = enrich_http_client_context(
                request.headers,
                parsed.arguments,
            )
            if detected_client:
                logger.debug(
                    "[HTTP] Auto-detected client_hint=%s from UA", detected_client
                )
            if detected_model:
                logger.debug(
                    "[HTTP] Auto-detected model_type=%s from headers", detected_model
                )

        from src.mcp_handlers.context import (
            clear_continuity_token_invalid,
            get_csid_injected_source,
            get_csid_transport_injected,
            reset_caller_proof_exemption,
            reset_continuity_token_invalid,
            reset_credential_proof_uuid,
            reset_csid_injected_source,
            reset_csid_transport_injected,
            reset_deferred_pin_refresh_candidate,
            reset_session_proof_origin,
            reset_session_resolution_source,
            reset_unbound_resolution,
            reset_verified_token_proof_uuid,
            set_caller_proof_exemption,
            set_credential_proof_uuid,
            set_csid_injected_source,
            set_csid_transport_injected,
            set_deferred_pin_refresh_candidate,
            set_session_proof_origin,
            set_session_resolution_source,
            set_unbound_resolution,
            set_verified_token_proof_uuid,
        )

        proof_token = set_session_proof_origin(None)
        resolution_source_token = set_session_resolution_source(None)
        credential_proof_token = set_credential_proof_uuid(None)
        verified_token_proof_token = set_verified_token_proof_uuid(None)
        deferred_pin_token = set_deferred_pin_refresh_candidate(None)
        exemption_token = set_caller_proof_exemption(None)
        token_invalid_token = clear_continuity_token_invalid()
        unbound_res_token = set_unbound_resolution(None)
        csid_injected_token = set_csid_transport_injected(False)
        csid_source_token = set_csid_injected_source(None)
        delivery_token = set_active_intake_delivery(delivery_ctx)
        try:
            async def _answer():
                client_session_id = await _inject_http_client_session(
                    request, parsed.arguments, tool_name=parsed.tool_name
                )
                if (
                    delivery_ctx is not None
                    and delivery_ctx.claims is not None
                    and delivery_ctx.claims.csid_transport_injected
                ):
                    set_csid_transport_injected(True)

                async def _direct():
                    return await _execute_http_tool_in_context(
                        request,
                        parsed.tool_name,
                        parsed.arguments,
                        client_session_id,
                        agent_scope,
                    )

                if delivery_ctx is None and handoff_enabled():
                    uses_dispatch_pipeline = (
                        get_direct_http_tool_handler(parsed.tool_name) is None
                    )
                    return await maybe_handoff_checkin(
                        tool_name=parsed.tool_name,
                        arguments=parsed.arguments,
                        direct_execute=_direct,
                        signals=access._build_http_session_signals(request),
                        csid_transport_injected=get_csid_transport_injected(),
                        csid_injected_source=get_csid_injected_source(),
                        agent_scope=agent_scope,
                        uses_pydantic_validation=uses_dispatch_pipeline,
                        enforce_rate_limit=uses_dispatch_pipeline,
                    )
                return await _direct()

            # Around the identity prebind, which can wait on the database.
            from src.services.checkin_intake_notices import with_notices

            result = await with_notices(parsed.tool_name, parsed.arguments, _answer)
        finally:
            reset_active_intake_delivery(delivery_token)
            reset_csid_injected_source(csid_source_token)
            reset_csid_transport_injected(csid_injected_token)
            reset_unbound_resolution(unbound_res_token)
            reset_continuity_token_invalid(token_invalid_token)
            reset_caller_proof_exemption(exemption_token)
            reset_deferred_pin_refresh_candidate(deferred_pin_token)
            reset_verified_token_proof_uuid(verified_token_proof_token)
            reset_credential_proof_uuid(credential_proof_token)
            reset_session_resolution_source(resolution_source_token)
            reset_session_proof_origin(proof_token)
        return JSONResponse(
            _build_http_tool_response(parsed.tool_name, result)
        )
    except Exception as exc:
        return _http_tool_error_response(exc, body)
