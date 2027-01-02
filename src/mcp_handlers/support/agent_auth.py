"""Agent authentication and identity verification for MCP handlers."""
from typing import Dict, Any, Tuple, Optional
from mcp.types import TextContent
from datetime import datetime

from src.logging_utils import get_logger

logger = get_logger(__name__)

_REGISTERED_AGENT_ALLOWED_STATUSES = ("active", "paused", "waiting_input")


def _identity_result_aliases(identity: Dict[str, Any]) -> set[str]:
    aliases = set()
    for key in ("agent_uuid", "agent_id", "public_agent_id", "display_name", "label"):
        value = identity.get(key)
        if value:
            aliases.add(str(value))
    return aliases


def _identity_result_row_status(identity: Optional[Dict[str, Any]]) -> Optional[str]:
    if not isinstance(identity, dict):
        return None
    status = identity.get("core_agent_row_status")
    if status:
        return str(status)
    if identity.get("archived"):
        return "archived"
    return None


def _select_trusted_identity_result(
    *,
    arguments: Dict[str, Any],
    context_identity: Optional[Dict[str, Any]],
    requested_agent_id: str,
    bound_uuid: Optional[str],
) -> Optional[Dict[str, Any]]:
    """Choose middleware/core identity data matching this request."""
    candidates = []
    if isinstance(context_identity, dict):
        candidates.append(context_identity)
    arg_identity = arguments.get("_middleware_identity_result") if arguments else None
    if isinstance(arg_identity, dict):
        candidates.append(arg_identity)

    for identity in candidates:
        agent_uuid = identity.get("agent_uuid")
        if not agent_uuid:
            continue
        aliases = _identity_result_aliases(identity)
        if requested_agent_id in aliases or (bound_uuid and bound_uuid == agent_uuid):
            return identity
    return None


def compute_agent_signature(
    agent_id: Optional[str] = None,
    arguments: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """
    Centralized agent signature computation.

    Priority order:
    1. Explicit agent_id parameter
    2. Context agent_id (set at dispatch entry)
    3. Session binding lookup
    """
    try:
        from ..context import (
            get_context_agent_id,
            get_context_client_hint,
            get_session_proof_origin,
            get_session_resolution_source,
            is_agent_id_middleware_injected,
        )
        from ..shared import get_mcp_server
        from src.services.identity_payloads import build_identity_signature_payload
        mcp_server = get_mcp_server()

        context_bound_id = get_context_agent_id()
        proof_origin = get_session_proof_origin()
        raw_arg_agent_id = (arguments or {}).get("agent_id")
        caller_supplied_agent_id = (
            bool(raw_arg_agent_id)
            and not is_agent_id_middleware_injected()
            and (
                not context_bound_id
                or str(raw_arg_agent_id) == str(context_bound_id)
            )
        )
        has_explicit_identity = bool(
            agent_id
            or caller_supplied_agent_id
        )
        if proof_origin == "server_inferred" and not has_explicit_identity:
            return {"uuid": None}
        bound_id = agent_id or context_bound_id

        logger.debug(
            "compute_agent_signature resolved identity "
            "(explicit=%s, context=%s, final=%s)",
            agent_id is not None,
            context_bound_id is not None,
            bound_id is not None,
        )

        if not bound_id:
            return {"uuid": None}

        agent_uuid = bound_id

        display_label = None
        public_agent_id = None
        structured_id = None
        auto_label = None
        model_type = None
        if bound_id in mcp_server.agent_metadata:
            meta = mcp_server.agent_metadata[bound_id]
            def _meta_text(name: str) -> Optional[str]:
                value = getattr(meta, name, None)
                if not isinstance(value, str):
                    return None
                value = value.strip()
                return value or None

            display_label = _meta_text('display_name') or _meta_text('label')
            public_agent_id = _meta_text('public_agent_id')
            structured_id = _meta_text('structured_id')
            auto_label = _meta_text('auto_label')
            model_type = _meta_text('model_type')

        # P1.3/S22 contract: `agent_id` is a public structured-handle slot.
        # Claimed labels belong only in `display_name`; if no public handle is
        # known, omit `agent_id` rather than filling it with a label.
        auto_id = public_agent_id or structured_id

        # Dual-label visibility (identity-invariants #4: "Name is cosmetic").
        # label_source says whether the displayed label is one a caller chose
        # ("claimed") or one the server derived or assigned ("auto"), or
        # whether only the uuid is left ("uuid"). The [AUTO_NAME] label the
        # mint assigns (claude_code-opus_1856bb5c) used to read "claimed",
        # because it matches neither public id; the mint now records it as
        # auto_label. Single-sourced with the knowledge display payload.
        from src.services.identity_payloads import label_source_for

        label_source = label_source_for(
            display_label,
            public_agent_id=public_agent_id,
            structured_id=structured_id,
            auto_label=auto_label,
            has_public_handle=bool(auto_id),
        )

        return build_identity_signature_payload(
            agent_uuid=agent_uuid,
            agent_id=auto_id,
            display_name=display_label,
            label_source=label_source,
            session_resolution_source=get_session_resolution_source(),
            client_hint=get_context_client_hint(),
            model_type=model_type,
            proof_origin=proof_origin,
        )

    except Exception as e:
        logger.debug("compute_agent_signature error: %s", type(e).__name__)
        return {"uuid": None}


async def check_agent_can_operate_async(agent_uuid: str) -> Optional[TextContent]:
    """Verify durable status without publishing a possibly stale cache snapshot.

    Every traversal reads the registry, including cache hits: a concurrent bulk
    load may have populated an older active snapshot. Registry failures block
    writes regardless of strict-identity mode. Confirmed absence preserves the
    existing new/anonymous-writer policy; admission remains the caller's job.

    A concurrent resume can cause one conservative refusal from the detached
    read, but cannot re-pause or replace the live cache entry. The next request
    reads again. This is not an atomic lock spanning the later KG write.
    """
    from ..shared import get_mcp_server
    from ..error_handling import error_response
    server = get_mcp_server()
    try:
        from src.agent_metadata_persistence import load_agent_lifecycle_from_postgres
        meta = await load_agent_lifecycle_from_postgres(agent_uuid)
    except Exception:
        logger.warning("Pause-gate registry lookup failed for %s", agent_uuid[:12])
        return error_response(
            "Could not verify agent status; nothing was stored. Retry the same call.",
            error_code="REGISTRY_UNAVAILABLE",
            error_category="system_error",
            recovery={"action": "Retry with the same client_session_id; do not mint a new identity."},
        )
    # A local pause published during the read must still block. Never hydrate
    # or replace the cache here: either snapshot may predate a committed resume.
    if refusal := local_write_refusal(agent_uuid):
        return refusal
    current = server.agent_metadata.get(agent_uuid)
    if current is not None:
        blocked = _check_agent_status(agent_uuid, current)
        if blocked:
            return blocked
    return _check_agent_status(agent_uuid, meta) if meta is not None else None


def check_agent_can_operate(agent_uuid: str) -> Optional[TextContent]:
    """
    Check if agent is allowed to perform operations (circuit breaker enforcement).

    Returns None if agent can operate, or an error TextContent if blocked.
    """
    from ..shared import get_mcp_server
    from ..error_handling import error_response
    mcp_server = get_mcp_server()

    if refusal := local_write_refusal(agent_uuid):
        return refusal
    if agent_uuid not in mcp_server.agent_metadata:
        return error_response(
            "Agent status is not cached; use the registry-aware operation gate.",
            error_code="REGISTRY_UNAVAILABLE",
            error_category="system_error",
        )

    return _check_agent_status(agent_uuid, mcp_server.agent_metadata[agent_uuid])


def local_write_refusal(key: str) -> Optional[TextContent]:
    from src.agent_metadata_persistence import deleted, local_hold
    from ..error_handling import error_response
    if deleted(key):
        return error_response("Agent is deleted", error_code="AGENT_DELETED")
    if local_hold(key).pause:
        return error_response(
            "Agent is paused locally. Use self_recovery before writing.",
            error_code="AGENT_PAUSED", error_category="state_error",
        )
    return None


def _check_agent_status(agent_uuid: str, meta: Any) -> Optional[TextContent]:
    """Apply the existing pause/archival policy to a verified metadata row."""
    from ..error_handling import error_response

    if meta.status == "paused":
        # Pause TTL: this synchronous gate schedules a token-fenced durable
        # resume but keeps the current traversal blocked. The task publishes
        # cache status only after both durable copies commit; a retry then flows
        # through the categorizer, which re-pauses genuinely degraded state.
        # See src/mcp_handlers/support/pause_ttl.py.
        from .pause_ttl import (
            maybe_auto_expire_pause_sync,
            paused_refusal_recovery,
            record_paused_refusal,
        )
        if maybe_auto_expire_pause_sync(agent_uuid, meta):
            return None
        record_paused_refusal(agent_uuid, meta, "shared_memory_write")
        return error_response(
            "Agent is paused - check-ins and new shared-memory entries are refused",
            error_code="AGENT_PAUSED",
            error_category="state_error",
            details={
                "agent_id": agent_uuid[:12],
                "paused_at": meta.paused_at,
                "status": "paused",
            },
            recovery=paused_refusal_recovery(meta, agent_uuid),
        )
    elif meta.status == "archived":
        return error_response(
            "Agent is archived and cannot perform operations",
            error_code="AGENT_ARCHIVED",
            error_category="state_error",
            details={"agent_id": agent_uuid[:12], "status": "archived"},
            recovery={"action": (
                "Reclaim the SAME identity if this is the same live process: "
                "start_session(resume=true) with your client_session_id "
                "(auto-unarchives). Operator restore: "
                "agent(action='update'). Otherwise onboard fresh."
            )}
        )

    return None


def require_argument(arguments: Dict[str, Any], name: str,
                    error_message: str = None) -> Tuple[Any, Optional[TextContent]]:
    """
    Get required argument from arguments dict.

    Uses standardized error taxonomy for better agent self-service debugging.
    """
    value = arguments.get(name)
    if value is None:
        from ..error_helpers import missing_parameter_error
        tool_name = arguments.get("_tool_name")
        if error_message:
            context = {"custom_message": error_message}
            return None, missing_parameter_error(name, tool_name=tool_name, context=context)[0]
        return None, missing_parameter_error(name, tool_name=tool_name)[0]
    return value, None


def require_agent_id(arguments: Dict[str, Any]) -> Tuple[str, Optional[TextContent]]:
    """
    Get or auto-generate agent_id.

    Priority:
    - If agent_id provided: use it (with basic safety validation)
    - If session-bound: use that
    - If neither: auto-generate a UUID-based ID
    """
    agent_id = arguments.get("agent_id")
    explicit_agent_id = agent_id

    # FALLBACK 1: Check session-bound identity
    if not agent_id:
        try:
            from ..context import get_context_agent_id, mark_agent_id_middleware_injected
            bound_id = get_context_agent_id()
            if bound_id:
                agent_id = bound_id
                logger.debug("Using session-bound identity UUID")
                arguments["agent_id"] = agent_id
                mark_agent_id_middleware_injected(True)
        except Exception as e:
            logger.debug(
                "Could not retrieve session-bound identity: %s",
                type(e).__name__,
            )

    # Canonical ID resolution when both explicit agent_id and a session binding exist.
    #
    # Two cases:
    #   1. Self-reference: the explicit agent_id is an alias (label, structured_id,
    #      or public_agent_id) of the session-bound agent itself. Rewrite to the
    #      canonical UUID so downstream lookups use the storage key.
    #   2. Cross-agent reference: the explicit agent_id names a different agent
    #      (e.g. an admin calling `agent.update(agent_id='Lumen', ...)`). Honor
    #      the explicit value and let verify_agent_ownership downstream decide
    #      whether the caller is allowed to touch the target's record. Silently
    #      substituting the bound UUID here would violate the identity invariant
    #      (``never silently substitute identity'') by writing the caller's own
    #      record while reporting success under the requested agent_id.
    if explicit_agent_id:
        try:
            from ..context import get_context_agent_id
            bound_uuid = get_context_agent_id()
            if bound_uuid and explicit_agent_id != bound_uuid:
                try:
                    from ..shared import get_mcp_server
                    mcp_server = get_mcp_server()
                    if bound_uuid in mcp_server.agent_metadata:
                        meta = mcp_server.agent_metadata[bound_uuid]
                        label = getattr(meta, 'label', None)
                        structured_id = getattr(meta, 'structured_id', None)
                        public_agent_id = getattr(meta, 'public_agent_id', None)
                        if explicit_agent_id in (label, public_agent_id, structured_id):
                            # Case 1: alias of the bound agent — rewrite to UUID.
                            logger.debug("Explicit agent_id is a bound identity alias; using UUID")
                            agent_id = bound_uuid
                            arguments["agent_id"] = agent_id
                        else:
                            # Case 2: cross-agent reference — honor the explicit
                            # value; ownership verification runs downstream.
                            logger.debug(
                                "Explicit agent_id differs from bound UUID; "
                                "honoring explicit value"
                            )
                except Exception:
                    pass
        except Exception:
            pass

    # FALLBACK 2: Auto-generate if still missing
    # Identity Honesty Part C: this handler-layer generator was the second
    # ghost-creation path the #32 middleware flag missed. Gated on the same
    # env flag as PATH 0. See config.governance_config.identity_strict_mode.
    if not agent_id:
        from config.governance_config import identity_strict_mode
        _partc_mode = identity_strict_mode()
        if _partc_mode == "strict":
            return None, (
                "No agent_id provided and no session-bound identity. "
                "Call onboard(force_new=true) per v2 ontology — a fresh session "
                "onboards fresh with no parent. Declare parent_agent_id only for a "
                "real causal event: a dispatched child (spawn_reason='subagent' or "
                "'dispatch') or a handoff from an exited prior session "
                "(spawn_reason='explicit'); declaring a live agent as parent is "
                "otherwise rejected. Resume by proof "
                "requires identity(agent_uuid=X, continuity_token=Y) with both signals."
            )
        elif _partc_mode == "log":
            logger.warning(
                "[IDENTITY_STRICT] Would reject handler FALLBACK 2 "
                "auto-generation. Caller has no agent_id and no session binding."
            )

        import uuid
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        short_uuid = str(uuid.uuid4())[:8]
        agent_id = f"auto_{timestamp}_{short_uuid}"
        arguments["agent_id"] = agent_id
        logger.info("Auto-generated agent_id")

    # Validate format and reserved names
    from ..validators import validate_agent_id_format
    validated_id, format_error = validate_agent_id_format(agent_id)
    if format_error:
        return None, format_error

    from ..validators import validate_agent_id_reserved_names
    validated_id, reserved_error = validate_agent_id_reserved_names(validated_id)
    if reserved_error:
        return None, reserved_error

    return validated_id, None


async def require_registered_agent_async(arguments: Dict[str, Any]):
    """Load the registered row before entering the synchronous identity resolver."""
    from ..context import get_context_agent_id
    from ..error_handling import error_response
    from ..shared import get_mcp_server
    from src.agent_metadata_persistence import fill_registry
    key = arguments.get("agent_id") or get_context_agent_id()
    if key:
        try:
            await fill_registry(key, cache=get_mcp_server().agent_metadata)
        except Exception:
            return None, error_response("Could not read agent registry", error_code="REGISTRY_UNAVAILABLE")
    return require_registered_agent(arguments)


def require_registered_agent(arguments: Dict[str, Any]) -> Tuple[str, Optional[TextContent]]:
    """
    Get required agent_id AND verify the agent is registered in the system.

    Returns agent_id (model+date) for storage. Sets arguments["_agent_display"]
    and arguments["_agent_uuid"] for internal use.
    """
    from ..error_handling import error_response

    agent_id, error = require_agent_id(arguments)
    if error:
        return None, error

    try:
        from ..shared import get_mcp_server
        from ..context import get_context_agent_id, get_session_context
        import uuid as uuid_module

        mcp_server = get_mcp_server()

        try:
            ensure_metadata_loaded = getattr(mcp_server, 'ensure_metadata_loaded', None)
            if ensure_metadata_loaded:
                ensure_metadata_loaded()
        except Exception as e:
            logger.debug(f"Could not ensure metadata loaded: {e}")

        is_uuid = False
        try:
            uuid_module.UUID(agent_id, version=4)
            is_uuid = True
        except (ValueError, AttributeError):
            pass

        agent_found = False
        actual_uuid = None
        public_agent_id = None
        structured_id = None
        display_name = None
        label = None
        context_identity = None
        try:
            context_identity = (get_session_context() or {}).get("identity_result")
        except Exception:
            context_identity = None

        if is_uuid:
            if agent_id in mcp_server.agent_metadata:
                agent_found = True
                actual_uuid = agent_id
                meta = mcp_server.agent_metadata[agent_id]
                public_agent_id = getattr(meta, 'public_agent_id', None)
                structured_id = getattr(meta, 'structured_id', None)
                display_name = getattr(meta, 'display_name', None) or getattr(meta, 'label', None)
                label = getattr(meta, 'label', None)
        else:
            for uuid_key, meta in mcp_server.agent_metadata.items():
                if agent_id in (
                    getattr(meta, 'label', None),
                    getattr(meta, 'public_agent_id', None),
                    getattr(meta, 'structured_id', None),
                ):
                    agent_found = True
                    actual_uuid = uuid_key
                    public_agent_id = getattr(meta, 'public_agent_id', None)
                    structured_id = getattr(meta, 'structured_id', None)
                    display_name = getattr(meta, 'display_name', None) or getattr(meta, 'label', None)
                    label = getattr(meta, 'label', None)
                    break

        if not agent_found:
            bound_uuid = get_context_agent_id()
            if bound_uuid and bound_uuid in mcp_server.agent_metadata:
                agent_found = True
                actual_uuid = bound_uuid
                meta = mcp_server.agent_metadata[bound_uuid]
                public_agent_id = getattr(meta, 'public_agent_id', None)
                structured_id = getattr(meta, 'structured_id', None)
                display_name = getattr(meta, 'display_name', None) or getattr(meta, 'label', None)
                label = getattr(meta, 'label', None)

        trusted_identity = _select_trusted_identity_result(
            arguments=arguments,
            context_identity=context_identity,
            requested_agent_id=agent_id,
            bound_uuid=get_context_agent_id(),
        )
        if not agent_found and trusted_identity:
            actual_uuid = trusted_identity.get("agent_uuid")
            agent_found = True
            public_agent_id = (
                trusted_identity.get("public_agent_id")
                or trusted_identity.get("agent_id")
            )
            structured_id = trusted_identity.get("structured_id")
            display_name = (
                trusted_identity.get("display_name")
                or trusted_identity.get("label")
            )
            label = trusted_identity.get("label")

        # S21-b §2: gate on meta.status. update_identity_status writes only PG,
        # so the in-memory dict can hold a stale-active row for an agent that
        # core.identities has marked archived/deleted/disabled. Without this
        # gate, a stale-positive caller passes auth and writes against a row
        # that downstream lifecycle code treats as terminal — the 67-row
        # active/archived inversion observed in review pass-2 (live verification).
        #
        # Allowlist (not blocklist) so a future status value not enumerated
        # below fails closed instead of silently passing through (council
        # pass-2 dialectic finding #1: blocklist is fail-open on unknown).
        if agent_found and actual_uuid:
            core_status = (
                _identity_result_row_status(trusted_identity)
                if (
                    trusted_identity
                    and trusted_identity.get("agent_uuid") == actual_uuid
                )
                else None
            )
            from src.agent_metadata_persistence import deleted, effective_metadata
            current = effective_metadata(actual_uuid, mcp_server.agent_metadata.get(actual_uuid))
            if deleted(actual_uuid) or getattr(current, "status", None) == "deleted":
                agent_status = "deleted"
            elif current is not None and getattr(current, "_local_pause", None) is True and (
                core_status is None or core_status in _REGISTERED_AGENT_ALLOWED_STATUSES
            ):
                # Paused agents can still register to request recovery.
                agent_status = "paused"
            elif core_status is not None:
                agent_status = core_status
            elif actual_uuid in mcp_server.agent_metadata:
                agent_status = getattr(
                    current, "status", "active"
                )
            else:
                agent_status = "active"
            if agent_status not in _REGISTERED_AGENT_ALLOWED_STATUSES:
                # Map to the inferer's keyword so error_code lands in the
                # right category (AGENT_ARCHIVED / AGENT_DELETED / etc.).
                if agent_status == "archived":
                    # Archival is reversible for the SAME live process:
                    # onboard(resume=true) auto-unarchives the same UUID. Route
                    # there first so a (possibly falsely-)archived live agent
                    # reclaims its identity + trajectory rather than being forced
                    # to mint a new one. Forward-lineage is the fallback only
                    # when continuity can't be proven.
                    _recovery = {
                        "error_type": "agent_archived",
                        "agent_status": "archived",
                        "action": (
                            "If this is the same live process, reclaim the SAME "
                            "identity: start_session(resume=true) with your "
                            "client_session_id — this auto-unarchives the "
                            "agent. Only if you cannot prove "
                            "continuity, onboard fresh and declare this UUID as "
                            "parent_agent_id (a new identity succeeding the "
                            "archived one)."
                        ),
                        "related_tools": ["onboard", "self_recovery"],
                    }
                else:
                    _recovery = {
                        "error_type": f"agent_{agent_status}",
                        "agent_status": agent_status,
                        "action": "Onboard a fresh identity with parent_agent_id set to this UUID to declare lineage.",
                        "related_tools": ["onboard"],
                    }
                return None, error_response(
                    f"Agent '{agent_id}' is {agent_status} and cannot accept calls.",
                    recovery=_recovery,
                )

        if not agent_found:
            from .naming_helpers import (
                detect_interface_context,
                generate_name_suggestions,
                format_naming_guidance
            )

            context = detect_interface_context()
            existing_names = [
                getattr(m, 'label', None)
                for m in mcp_server.agent_metadata.values()
                if getattr(m, 'label', None)
            ]
            suggestions = generate_name_suggestions(
                context=context,
                existing_names=existing_names
            )
            naming_guidance = format_naming_guidance(suggestions=suggestions)
            from ..identity_bootstrap import SET_DISPLAY_NAME_CALL

            return None, error_response(
                f"Agent '{agent_id}' is not registered. Identity auto-creates on first tool call.",
                recovery={
                    "error_type": "agent_not_registered",
                    "action": "Call start_session() first to create your identity, or call sync_state() to auto-create",
                    "related_tools": ["onboard", "process_agent_update", "identity", "list_tools"],
                    "workflow": [
                        "1. Call start_session(force_new=true) — a fresh session onboards fresh with no parent",
                        "   — per v2 ontology, fresh process-instances mint fresh identity; declare parent_agent_id only for a real spawn (spawn_reason='subagent' or 'dispatch') or a handoff from an exited session (spawn_reason='explicit'); declaring a live agent as parent is otherwise rejected",
                        "2. Save client_session_id from response",
                        f"3. Call {SET_DISPLAY_NAME_CALL} with that id to set a cosmetic label",
                        "4. Include client_session_id in all future calls within this process-instance",
                        "5. Then call this tool again"
                    ],
                    "naming_suggestions": naming_guidance,
                    "onboarding_sequence": ["onboard", "identity", "process_agent_update", "list_tools"],
 "tip": "onboard registers the current process-instance with governance — for the full v2 ontology"
                }
            )

        resolved_public_id = public_agent_id or structured_id or label or f"Agent_{actual_uuid[:8]}"
        arguments["agent_id"] = resolved_public_id
        arguments["_agent_display"] = {
            "agent_id": resolved_public_id,
            "display_name": display_name or label or resolved_public_id,
            "label": label,
        }
        arguments["_agent_uuid"] = actual_uuid

        return actual_uuid, None

    except Exception as e:
        return None, error_response(
            f"Could not verify agent registration: {str(e)}",
            recovery={
                "action": "Check server health before retrying registration.",
                "related_tools": ["onboard", "health_check", "identity"],
                "workflow": [
                    "1. If you have a session, call health_check(client_session_id=...)",
                    "2. Only if you need a new identity, call start_session(force_new=true)",
                    "3. Save client_session_id and include it in future calls"
                ],
                "note": "Without a session, health_check() returns only the public summary."
            }
        )


def verify_agent_ownership(agent_id: str, arguments: Dict[str, Any]) -> bool:
    """
    Verify that the current session owns/is bound to the given agent_id.

    Uses UUID-based auth via session binding.

    The former ``allow_operator`` parameter has been removed. It granted
    cross-agent access whenever the caller's own metadata carried
    ``label == 'operator'`` or ``'operator'`` in ``tags``. Since labels and
    tags are self-claimed at onboard and never server-verified, that branch
    let any agent self-promote by onboarding with the right string. Name and
    tag are cosmetic per the identity-invariants; lookup by label is not an
    authorization primitive. If cross-agent privilege is needed in future,
    it must come from an explicit server-side ACL, not caller-claimed strings.
    """
    try:
        from ..context import get_context_agent_id
        from ..shared import get_mcp_server

        mcp_server = get_mcp_server()

        bound_id = get_context_agent_id()
        if bound_id == agent_id:
            return True

        if bound_id:
            meta = mcp_server.agent_metadata.get(bound_id)
            if meta and getattr(meta, 'agent_uuid', None) == agent_id:
                return True

        return False
    except Exception as e:
        logger.debug(f"verify_agent_ownership failed: {e}")
        return False
