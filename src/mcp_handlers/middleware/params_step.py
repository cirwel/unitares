"""Steps 3-6: Parameter handling (unwrap kwargs, resolve alias, inject identity, validate)."""

import json
import re
from difflib import get_close_matches
from typing import Any, Dict

from src.logging_utils import get_logger
from src.tool_call_sets import call_set
from ..utils import error_response
from ..shared import lazy_mcp_server as mcp_server
from ..support.param_normalization import ALIAS_RESPONSE_MODE_KEY, SYNC_STATE_ALIAS_KEY

logger = get_logger(__name__)


# inject_identity runs after resolve_alias, so `name` is the canonical tool and
# an alias's action is already in the arguments. These sets are matched on
# the call, which gives the same answer whichever name a caller used.
#
# Reads that must not be filtered to the bound agent: search_knowledge_graph,
# every dialectic action, and the browse actions of knowledge. Writes on
# knowledge (store / note / update / supersede) still need attribution.
_BROWSABLE_CALLS = call_set(
    "inject_identity.browsable",
    tools={"search_knowledge_graph", "dialectic"},
    actions={("knowledge", action) for action in ("search", "list", "stats", "details", "get")},
)



# The knowledge subset of _BROWSABLE_CALLS, where an omitted agent_id must stay
# omitted because the handler reads agent_id as an AUTHOR FILTER. The REST
# prebind uses this narrower set: dialectic list/get treat an omitted agent_id
# as "the caller's sessions" there, and changing that is a separate decision.
_KNOWLEDGE_READS = call_set(
    "rest_prebind.knowledge_reads",
    tools={"search_knowledge_graph"},
    actions={("knowledge", action) for action in ("search", "list", "stats", "details", "get")},
)


def is_knowledge_read(name: str, arguments: dict) -> bool:
    """Whether this call is a knowledge read that must not be author-filtered
    to the bound agent. Public for the REST prebind (http_routes/access.py)."""
    return _KNOWLEDGE_READS.matches(name, arguments)


# Tools that act on OTHER agents (dashboard resume/archive/observe), so a
# different agent_id is a target, not impersonation. Until 2026-09 this set
# also named observe_agent and archive_agent, and a separate set named
# submit_thesis / submit_antithesis / submit_synthesis /
# request_dialectic_review and status. None of those names ever reached this
# step after the router consolidation (they arrive as observe, agent,
# dialectic and get_governance_metrics), so the exemptions they described did
# not apply. archive_agent's survives through agent. The 2026-09-13 council on
# identity posture decided against exemptions for observe(action='agent') and
# the dialectic phases (#2234): in the dialectic phases agent_id names the
# actor, so an exemption would let a bound caller submit as another
# participant, and observe names another agent through target_agent_id, which
# this guard does not inspect. tests/test_identity_guard_teaching.py pins both.
_OPERATOR_TARGET_CALLS = call_set(
    "inject_identity.operator_targets",
    tools={
        "agent", "detect_stuck_agents", "archive_old_test_agents",
        "operator_resume_agent", "dashboard",
    },
)

# Agent actions that end or remove an agent: the caller must name the target in
# agent_id, and the session's own id is never written in for them. Injecting it
# turned agent(action='delete', confirm=true) with no agent_id into a deletion
# of the caller's own agent. The handlers refuse a call that names no target
# (lifecycle/mutation.py, _require_named_target), and AgentParams declares
# agent_id required at call time for the same actions;
# tests/test_agent_destructive_explicit_target.py holds the three together.
_EXPLICIT_TARGET_CALLS = call_set(
    "inject_identity.explicit_target",
    actions={("agent", "archive"), ("agent", "delete")},
)
EXPLICIT_TARGET_CALLS = _EXPLICIT_TARGET_CALLS

# Tools that settle the caller's identity themselves, so the session-bound id
# is never written into their agent_id. bind_session resolves its own target.
# use_tool forwards only the identity keys the caller put on the outer call
# (tool_introspection.merge_use_tool_outer_identity): writing bound_id there
# would turn a session binding into an explicit outer agent_id argument.
_SELF_RESOLVING_IDENTITY_CALLS = call_set(
    "inject_identity.self_resolving",
    tools={"bind_session", "use_tool", "onboard", "identity"},
)
SELF_RESOLVING_IDENTITY_CALLS = _SELF_RESOLVING_IDENTITY_CALLS


def treats_agent_id_as_filter_or_target(
    canonical_name: str, arguments: Dict[str, Any]
) -> bool:
    """Return True when ``agent_id`` on ``canonical_name`` is an author filter
    or another-agent target rather than the caller's own identity."""
    return (
        canonical_name == "bind_session"
        or _BROWSABLE_CALLS.matches(canonical_name, arguments)
        or _OPERATOR_TARGET_CALLS.matches(canonical_name, arguments)
        or _EXPLICIT_TARGET_CALLS.matches(canonical_name, arguments)
    )


# Reserved dispatch metadata must never be trusted merely because a caller used
# the right private-looking key. ``validate_params`` strips these values and
# reconstructs the trusted subset from DispatchContext after public validation.
_VALIDATION_CONTEXT_KEYS = frozenset({
    "_middleware_identity_session_key",
    "_middleware_identity_result",
    "_core_agent_row_status",
    "_mangled_s22_recovery_warnings",
    "_param_coercions",
    "_agent_uuid",
    "trigger_source",
    "_expected_pause_token",
    ALIAS_RESPONSE_MODE_KEY,
    SYNC_STATE_ALIAS_KEY,
})


# How many ``kwargs`` wrappers deep the strip looks. unwrap_kwargs removes one
# level, and some handlers unwrap a JSON-string ``kwargs`` again themselves.
_RESERVED_KEY_KWARGS_DEPTH = 4

# JSON wrappers are untrusted input.  Besides malformed JSON, Python's decoder
# can reject oversized integer literals with ValueError and deeply nested input
# with RecursionError.  Neither shape should escape a transport error boundary.
_JSON_KWARGS_ERRORS = (ValueError, TypeError, RecursionError)


def remove_reserved_dispatch_keys(arguments: Any, _depth: int = 0) -> None:
    """Drop caller-supplied middleware handoff keys, including inside ``kwargs``.

    Only dispatch middleware may write these keys, after it has verified a
    proof, and handlers read them as trusted. Every transport entry removes
    caller-supplied copies before anything reads them. A ``kwargs`` wrapper, as
    a dict or as a JSON-object string, is cleaned in place too.
    """
    if not isinstance(arguments, dict):
        return
    for key in _VALIDATION_CONTEXT_KEYS:
        arguments.pop(key, None)
    if _depth >= _RESERVED_KEY_KWARGS_DEPTH or "kwargs" not in arguments:
        return
    wrapped = arguments["kwargs"]
    if isinstance(wrapped, dict):
        remove_reserved_dispatch_keys(wrapped, _depth + 1)
    elif isinstance(wrapped, str):
        try:
            parsed = json.loads(wrapped)
            if isinstance(parsed, dict):
                remove_reserved_dispatch_keys(parsed, _depth + 1)
                arguments["kwargs"] = json.dumps(parsed)
        except _JSON_KWARGS_ERRORS:
            return


async def strip_untrusted_dispatch_metadata(
    name: str,
    arguments: Dict[str, Any],
    ctx,
) -> Any:
    """Remove caller-forged middleware handoff fields before any proof step."""
    remove_reserved_dispatch_keys(arguments)
    return name, arguments, ctx


def _bound_identity_aliases(bound_id: str) -> set[str]:
    """Collect accepted aliases for a bound UUID from runtime/session caches."""
    aliases = {str(bound_id)}

    try:
        meta = mcp_server.agent_metadata.get(bound_id)
        if meta:
            for attr in ("label", "public_agent_id", "structured_id"):
                value = getattr(meta, attr, None)
                if value:
                    aliases.add(str(value))
    except Exception:
        pass

    try:
        from ..identity.shared import get_session_identities

        for binding in get_session_identities().values():
            if binding.get("bound_agent_id") == bound_id or binding.get("agent_uuid") == bound_id:
                for key in ("display_agent_id", "public_agent_id", "agent_label", "label"):
                    value = binding.get(key)
                    if value:
                        aliases.add(str(value))
    except Exception:
        pass

    return aliases


def unwrapped_view(
    arguments: Dict[str, Any], depth: int = _RESERVED_KEY_KWARGS_DEPTH,
) -> Dict[str, Any]:
    """The call as dispatch will see it once ``kwargs`` is unwrapped ``depth`` deep.

    A copy: the outer keys, then each ``kwargs`` level (a dict or a JSON-object
    string) merged over them the way unwrap_kwargs merges, inner keys winning.
    ``depth`` 0 is the outer dict alone. For a decision that must be made
    before dispatch unwraps, such as the REST prebind's.
    """
    view = {k: v for k, v in arguments.items() if k != "kwargs"}
    wrapped = arguments.get("kwargs")
    for _ in range(depth):
        if isinstance(wrapped, str):
            try:
                wrapped = json.loads(wrapped)
            except _JSON_KWARGS_ERRORS:
                break
        if not isinstance(wrapped, dict):
            break
        view.update({k: v for k, v in wrapped.items() if k != "kwargs"})
        wrapped = wrapped.get("kwargs")
    return view


def unwrapped_views(
    arguments: Dict[str, Any], depth: int = _RESERVED_KEY_KWARGS_DEPTH,
) -> list:
    """``unwrapped_view`` at every depth from 0 to ``depth``, outermost first.

    For a gate that runs before dispatch unwraps and must hold whichever
    depth a call is finally acted on at.
    """
    return [unwrapped_view(arguments, level) for level in range(depth + 1)]


# A call's runtime provenance (and the subagent marker) is taken from its own
# top-level arguments only: that is where a harness adapter stamps it (the
# governance plugin's pre-governance-call hook, after removing any copy the
# caller put there). A copy inside a kwargs wrapper is dropped before the
# wrapper is merged, so it can neither override the stamp nor stand in for one.
# Best effort, not proof: arguments are written by the caller, and this
# guards the dispatch merge only (a typed check-in wrapper that flattens
# kwargs before dispatch, for one, is not covered).
_TOP_LEVEL_ONLY_PROVENANCE_KEYS = (
    "runtime_provenance", "model_provenance", "execution_scope", "subagent_type",
)


def _drop_wrapped_provenance(wrapped: Dict[str, Any], _depth: int = 0) -> None:
    """Remove top-level-only provenance from a kwargs wrapper in place,
    including from wrappers nested inside it (dict or JSON-object string)."""
    for key in _TOP_LEVEL_ONLY_PROVENANCE_KEYS:
        wrapped.pop(key, None)
    context = wrapped.get("provenance_context")
    if isinstance(context, dict):
        wrapped["provenance_context"] = {
            key: value for key, value in context.items()
            if key not in _TOP_LEVEL_ONLY_PROVENANCE_KEYS
        }
    if _depth >= _RESERVED_KEY_KWARGS_DEPTH or "kwargs" not in wrapped:
        return
    inner = wrapped["kwargs"]
    if isinstance(inner, dict):
        inner = dict(inner)
        _drop_wrapped_provenance(inner, _depth + 1)
        wrapped["kwargs"] = inner
    elif isinstance(inner, str):
        try:
            parsed = json.loads(inner)
        except _JSON_KWARGS_ERRORS:
            return
        if isinstance(parsed, dict):
            _drop_wrapped_provenance(parsed, _depth + 1)
            wrapped["kwargs"] = json.dumps(parsed)


def _merge_unwrapped(arguments: Dict[str, Any], wrapped: Dict[str, Any]) -> None:
    """Merge a cleaned kwargs wrapper over ``arguments``, inner keys winning,
    except that a top-level provenance_context keeps its own top-level-only
    keys when the wrapper brings a provenance_context of its own."""
    outer_context = arguments.get("provenance_context")
    del arguments["kwargs"]
    arguments.update(wrapped)
    if not isinstance(outer_context, dict) or "provenance_context" not in wrapped:
        return
    kept = {
        key: outer_context[key]
        for key in _TOP_LEVEL_ONLY_PROVENANCE_KEYS
        if key in outer_context
    }
    if not kept:
        return
    inner_context = wrapped["provenance_context"]
    # A wrapped provenance_context that is not a mapping cannot hold the stamp,
    # so it does not get to erase it either.
    base = inner_context if isinstance(inner_context, dict) else {}
    arguments["provenance_context"] = {**base, **kept}


async def unwrap_kwargs(name: str, arguments: Dict[str, Any], ctx) -> Any:
    """Handle MCP clients that wrap arguments in kwargs."""
    if "kwargs" in arguments:
        kwargs_val = arguments["kwargs"]
        if isinstance(kwargs_val, str):
            try:
                kwargs_parsed = json.loads(kwargs_val)
                if isinstance(kwargs_parsed, dict):
                    _drop_wrapped_provenance(kwargs_parsed)
                    _merge_unwrapped(arguments, kwargs_parsed)
                    logger.info(f"[DISPATCH_KWARGS] Unwrapped from string: {list(kwargs_parsed.keys())}")
            except _JSON_KWARGS_ERRORS as e:
                logger.warning(f"Failed to parse kwargs string: {e}")
        elif isinstance(kwargs_val, dict):
            kwargs_val = dict(kwargs_val)
            _drop_wrapped_provenance(kwargs_val)
            _merge_unwrapped(arguments, kwargs_val)
            logger.info(f"[DISPATCH_KWARGS] Unwrapped from dict: {list(kwargs_val.keys())}")

    return name, arguments, ctx


def review_action_error(name: str, arguments: dict, *, dropped=()):
    """Apply the same shortcut contract on typed MCP and shared dispatch."""
    if name != "request_review":
        return None
    # The alias injects request before the router reads action or op.
    # Never silently override a different operation, even another read.
    action = arguments.get("action", "request")
    if "kwargs" in dropped:
        message = "For request_review, pass the parameters directly without kwargs."
    elif action not in ("request", "list", "get") or arguments.get("op", action) != action:
        message = (
            "For other actions, inspect describe_tool(tool_name='dialectic') and call "
            "use_tool(tool_name='dialectic', arguments={...})."
        )
    else:
        return None
    return error_response(
        "No review was opened. " + message,
        error_code="USE_DIALECTIC",
        error_category="validation_error",
    )


async def resolve_alias(name: str, arguments: Dict[str, Any], ctx) -> Any:
    """Resolve tool aliases, inject action parameters, normalize alias params."""
    from ..tool_stability import resolve_tool_alias

    ctx.original_name = name
    actual_name, alias_info = resolve_tool_alias(name)

    if alias_info:
        ctx.migration_note = alias_info.migration_note
        name = actual_name

        if alias_info.inject_action and "action" not in arguments:
            arguments["action"] = alias_info.inject_action
            logger.debug(f"[ALIAS] Injected action='{alias_info.inject_action}' for consolidated tool '{actual_name}'")

        if alias_info.default_response_mode and not arguments.get("response_mode"):
            # Read below the agent's verbosity preference and the server-wide
            # override (response_formatter.format_response), so it is a private
            # hint rather than a response_mode argument. Not disclosed: it is
            # the documented default, not a reinterpretation of caller input.
            # validate_params rebuilds it from ctx as trusted context.
            ctx.alias_response_mode = alias_info.default_response_mode

        if alias_info.inject_defaults and (
            not alias_info.inject_action or arguments.get("action") == alias_info.inject_action
        ):
            from copy import deepcopy

            injected_records = {}
            for parameter, value in alias_info.inject_defaults.items():
                if parameter in arguments:
                    continue
                arguments[parameter] = deepcopy(value)
                injected_records[parameter] = {
                    "from": "omitted",
                    "to": value,
                    "interpretation": "alias_default",
                }
            if injected_records:
                ctx.normalized_parameters = {
                    **(ctx.normalized_parameters or {}),
                    **injected_records,
                }
                logger.info(
                    f"[ALIAS] Injected defaults for '{ctx.original_name}' → "
                    f"'{actual_name}': {injected_records}"
                )

        if alias_info.param_normalizer:
            from ..support.param_normalization import ParamNormalizationError

            try:
                records = alias_info.param_normalizer(arguments)
            except ParamNormalizationError as exc:
                return [error_response(
                    str(exc),
                    error_code="PARAMETER_ERROR",
                    error_category="validation_error",
                    details={
                        "error_type": "ambiguous_parameter_value",
                        "tool_name": ctx.original_name,
                        "canonical_tool": actual_name,
                        "parameter": exc.parameter,
                        "provided_value": exc.provided,
                    },
                    recovery={
                        "action": (
                            f"Re-call {ctx.original_name} with {exc.parameter} as a 0-1 float, "
                            f"a named level (e.g. 'medium'); for other scales, divide to 0-1 first"
                        ),
                        "related_tools": ["describe_tool"],
                    },
                )]
            if records:
                ctx.normalized_parameters = {
                    **(ctx.normalized_parameters or {}),
                    **records,
                }
                logger.info(
                    f"[ALIAS] Normalized parameters for '{ctx.original_name}' → '{actual_name}': {records}"
                )

    return name, arguments, ctx


async def inject_identity(name: str, arguments: Dict[str, Any], ctx) -> Any:
    """Auto-inject agent_id from session, prevent impersonation."""
    try:
        # Full MCP dispatch carries the identity step's verified result on ctx.
        # REST fallback deliberately skips that step, so it may use only the
        # context value stamped by update_context_agent_id. Reading the generic
        # context slot here let a raw X-Agent-Id header impersonate a binding.
        bound_id = getattr(ctx, "bound_agent_id", None)
        if not bound_id:
            from ..context import get_context_resolved_agent_id

            bound_id = get_context_resolved_agent_id()
        provided_id = arguments.get("agent_id")

        if bound_id:
            if not provided_id:
                # Browsable reads should NOT auto-filter by agent, so agents
                # can learn from each other's discoveries.
                is_browsable = _BROWSABLE_CALLS.matches(name, arguments)
                logger.info(
                    f"[DISPATCH] name={name}, action={arguments.get('action', '')!r}, "
                    f"browsable={is_browsable}, "
                    f"bound_id={bound_id[:8] if bound_id else None}..."
                )
                if (
                    not is_browsable
                    and not _SELF_RESOLVING_IDENTITY_CALLS.matches(name, arguments)
                    and not _EXPLICIT_TARGET_CALLS.matches(name, arguments)
                ):
                    arguments["agent_id"] = bound_id
                    from ..context import mark_agent_id_middleware_injected
                    mark_agent_id_middleware_injected(True)
                    logger.debug(f"Injected session-bound agent_id: {bound_id}")
            elif provided_id != bound_id:
                # Prevent impersonation
                accepted_aliases = _bound_identity_aliases(bound_id)
                is_alias_match = str(provided_id) in accepted_aliases
                if is_alias_match:
                    logger.debug(f"Identity alias match allowed: {provided_id} -> {bound_id}")

                if not _OPERATOR_TARGET_CALLS.matches(name, arguments) and not is_alias_match:
                    return [error_response(
                        f"Session mismatch: you are bound as '{bound_id}' but requested '{provided_id}'",
                        details={
                            "error_type": "identity_mismatch",
                            "bound_agent_id": bound_id,
                            "requested_agent_id": provided_id,
                            "accepted_aliases": sorted(accepted_aliases),
                        },
                        recovery={
                            "action": "Remove agent_id parameter (session binding handles identity)",
                            "note": (
                                "Each session is bound to one agent, and on this call agent_id "
                                "names the caller, so another agent's id is refused. To read "
                                "another agent's governance state, name it as the target: "
                                f"observe(action='agent', target_agent_id='{provided_id}'). "
                                "knowledge(action='search') without agent_id searches every "
                                "agent's entries. Removing agent_id from an observe call turns "
                                "it into a self-observe."
                            ),
                            "read_path": f"observe(action='agent', target_agent_id='{provided_id}')",
                            "related_tools": ["identity", "observe", "knowledge"]
                        }
                    )]
        elif provided_id:
            # Explicit agent_id argument with no session binding. This remains a
            # target/reference value; the REST transport header is never copied
            # into arguments (#1431).
            logger.warning(f"[IDENTITY] No session binding but agent_id provided: {provided_id}. V2 may have failed.")
            arguments["agent_id"] = provided_id
        else:
            # No binding and no agent_id: expected for a call that may run
            # unbound, so warn only about calls that require an identity.
            from ..decorators import get_call_identity_requirement

            if get_call_identity_requirement(name, arguments) != "pre_onboard":
                logger.warning(f"[IDENTITY] No identity for tool {name}. V2 should have created one.")
    except Exception as e:
        logger.debug(f"Session identity check skipped: {e}")

    return name, arguments, ctx


async def validate_params(name: str, arguments: Dict[str, Any], ctx) -> Any:
    """Parameter validation: aliases → Pydantic model_validate (if available)."""
    from ..validators import apply_param_aliases

    # Keep alias resolution in sync with the identity gate. Check the original
    # shortcut before normalization can turn an invalid action into a default.
    error = review_action_error(getattr(ctx, "original_name", None) or name, arguments)
    if error is not None:
        return [error]

    # The MCP protocol wrapper retains this original dict to attribute its
    # post-dispatch audit row. Validation may replace ``arguments`` with a
    # Pydantic-produced copy, so restore only middleware-rebuilt proof to this
    # object after public validation; caller-forged values were stripped first.
    dispatch_arguments = arguments

    # Step 1: Fuzzy parameter aliases (e.g., "content" → "summary")
    arguments = apply_param_aliases(name, arguments)

    # Caller-supplied reserved keys are never proof. Identity middleware clears
    # and re-stamps its handoff before this step, but rebuilding from ``ctx`` is
    # both easier to audit and safe for direct/unit invocation of this function.
    for key in _VALIDATION_CONTEXT_KEYS:
        arguments.pop(key, None)
    trusted_context: Dict[str, Any] = {}
    identity_result = getattr(ctx, "identity_result", None)
    if isinstance(identity_result, dict):
        trusted_context["_middleware_identity_result"] = dict(identity_result)
        trusted_context["_middleware_identity_session_key"] = getattr(
            ctx, "session_key", None
        )
    normalized_parameters = getattr(ctx, "normalized_parameters", None)
    if isinstance(normalized_parameters, dict) and normalized_parameters:
        trusted_context["_param_coercions"] = dict(normalized_parameters)
    alias_response_mode = getattr(ctx, "alias_response_mode", None)
    if alias_response_mode:
        trusted_context[ALIAS_RESPONSE_MODE_KEY] = alias_response_mode
    if getattr(ctx, "original_name", None) == "sync_state":
        trusted_context[SYNC_STATE_ALIAS_KEY] = True

    # Step 3: Pydantic model validation (structural + range + enum validation)
    try:
        from src.tool_schemas import get_pydantic_schemas
        schema_model = get_pydantic_schemas().get(name)
    except Exception:
        schema_model = None

    if name == "process_agent_update":
        try:
            from src.provenance_context import recover_mangled_s22_provenance

            recovery_warnings = recover_mangled_s22_provenance(arguments)
            if recovery_warnings:
                trusted_context["_mangled_s22_recovery_warnings"] = list(
                    recovery_warnings
                )
        except Exception as exc:
            logger.debug("S22 provenance unmangling skipped before validation: %s", exc)

    if schema_model:
        try:
            from pydantic import ValidationError
            validated = schema_model.model_validate(arguments)
            validated_dict = validated.model_dump()
            # Preserve the repository's long-standing pass-through behavior
            # for legacy schemas that ignore extras. Strict schemas such as
            # ConsultParams deliberately reject them instead.
            if schema_model.model_config.get("extra") != "forbid":
                for key, value in arguments.items():
                    if key not in validated_dict:
                        validated_dict[key] = value
            validated_dict.update(trusted_context)
            arguments = validated_dict
        except ValidationError as e:
            dispatch_arguments.update(trusted_context)
            from src.ledger_hygiene import schedule_bound_rejected_audit

            schedule_bound_rejected_audit(
                tool_name=name,
                ctx=ctx,
                error=e,
                schema_model=schema_model,
            )
            # Name the tool the caller invoked: a sync_state caller told to
            # fix process_agent_update cannot act on that (2026-11-28 dogfood).
            return [_format_pydantic_error(
                e, getattr(ctx, "original_name", None) or name
            )]
        except Exception as e:
            # Non-validation errors (import failure, etc.): log and continue with coerced dict
            logger.debug(f"Pydantic validation skipped for {name}: {e}")
    else:
        # Fallback debug log - should not happen if migration 100% successful
        logger.warning(f"[VALIDATION] Schema for {name} not found in Pydantic models!")
        arguments.update(trusted_context)

    dispatch_arguments.update(trusted_context)
    return name, arguments, ctx


def _format_pydantic_error(error, tool_name: str):
    """Format a Pydantic ValidationError into a helpful TextContent error response."""
    from ..error_helpers import invalid_parameter_type_error, missing_parameter_error

    errors = error.errors()
    if not errors:
        return error_response(f"Validation error for '{tool_name}': {error}")

    first = errors[0]
    loc = ".".join(str(x) for x in first.get("loc", []))
    msg = first.get("msg", "")
    err_type = first.get("type", "")

    # #1322: the specialized branches below render ONLY the first error's
    # violation class. Pydantic already reports every violation in one pass;
    # dispatching on errors[0] threw the rest away, so a caller with e.g. one
    # missing field AND extra_forbidden fields learned the contract one
    # round-trip at a time (2026-07-01 dogfood F5). Keep the specialized
    # shapes for homogeneous error sets; route mixed sets to the general
    # enumerate-everything formatter.
    error_types = {err.get("type", "") for err in errors}
    homogeneous = len(error_types) == 1

    # Map common Pydantic error types to our error taxonomy
    if err_type == "missing" and homogeneous:
        missing_fields = [
            ".".join(str(part) for part in err.get("loc", []))
            for err in errors
            if err.get("type") == "missing"
        ]
        if len(missing_fields) > 1:
            return error_response(
                f"Missing required parameters for '{tool_name}': {', '.join(missing_fields)}",
                error_code="MISSING_PARAMETER",
                error_category="validation_error",
                details={
                    "error_type": "missing_parameter",
                    "tool_name": tool_name,
                    "missing_parameters": missing_fields,
                },
                recovery={
                    "action": f"Add all missing parameters: {', '.join(missing_fields)}",
                    "related_tools": ["describe_tool"],
                    "workflow": [
                        f"1. Use describe_tool(tool_name='{tool_name}') for the full schema",
                        "2. Add the missing parameters listed above",
                        "3. Retry the tool call",
                    ],
                },
            )
        return missing_parameter_error(loc, tool_name=tool_name)[0]

    # Single-error only: the literal/parsing shapes describe one field; with
    # multiple errors (even same-type) the general formatter lists them all.
    if err_type == "literal_error" and len(errors) == 1:
        valid_values = _literal_expected_values(first)
        provided = first.get("input")
        suggestion = _suggest_enum_value(loc, provided, valid_values)
        message = f"Invalid value for '{loc}': {provided!r}. Valid values: {', '.join(valid_values)}"
        recovery_action = f"Use one of: {', '.join(valid_values)}"
        if suggestion:
            message += f". Did you mean '{suggestion}'?"
            recovery_action = f"Use {loc}='{suggestion}' or another valid value"
        return error_response(
            message,
            error_code="PARAMETER_ERROR",
            error_category="validation_error",
            details={
                "error_type": "invalid_enum_value",
                "tool_name": tool_name,
                "parameter": loc,
                "provided_value": provided,
                "valid_values": valid_values,
                "suggested_value": suggestion,
            },
            recovery={
                "action": recovery_action,
                "related_tools": ["describe_tool"],
                "workflow": [
                    f"1. Use describe_tool(tool_name='{tool_name}') for allowed values",
                    f"2. Set {loc} to a valid value",
                    "3. Retry the tool call",
                ],
            },
        )

    if err_type in ("int_parsing", "float_parsing", "bool_parsing") and len(errors) == 1:
        expected = err_type.replace("_parsing", "")
        provided = str(first.get("input", ""))[:50]
        return invalid_parameter_type_error(loc, expected, type(first.get("input")).__name__, tool_name=tool_name)[0]

    # General error: enumerate every violation so one round-trip teaches the
    # whole contract (#1322). Message lines cap at 10 for readability; the
    # structured details always carry the full list.
    detail_lines = []
    for err in errors[:10]:
        err_loc = ".".join(str(x) for x in err.get("loc", []))
        detail_lines.append(f"  - {err_loc}: {err.get('msg', '')}")
    if len(errors) > 10:
        detail_lines.append(f"  … and {len(errors) - 10} more (see details.errors)")
    detail_text = "\n".join(detail_lines)

    return error_response(
        f"Parameter validation error for '{tool_name}':\n{detail_text}",
        error_code="PARAMETER_ERROR",
        error_category="validation_error",
        details={
            "tool_name": tool_name,
            "errors": [
                {
                    "field": ".".join(str(x) for x in e.get("loc", [])),
                    "message": e.get("msg", ""),
                    "type": e.get("type", ""),
                }
                for e in errors
            ],
        },
        recovery={
            "action": "Check parameter types and try again",
            "related_tools": ["describe_tool"],
            "workflow": [
                f"1. Use describe_tool(tool_name='{tool_name}') for full schema",
                "2. Fix the parameters listed above",
                "3. Retry the tool call"
            ]
        }
    )


def _literal_expected_values(error: Dict[str, Any]) -> list[str]:
    """Extract Literal choices from Pydantic's human-readable ctx."""
    expected = (error.get("ctx") or {}).get("expected", "")
    values = re.findall(r"'([^']+)'", expected)
    return values or [expected] if expected else []


def _suggest_enum_value(parameter: str, provided: Any, valid_values: list[str]) -> str | None:
    """Suggest a likely enum value for common caller vocabulary."""
    if provided is None or not valid_values:
        return None

    raw = str(provided).strip()
    lowered = raw.lower()
    aliases = {
        "severity": {
            "info": "low",
            "informational": "low",
            "warn": "medium",
            "warning": "medium",
            "error": "high",
            "fatal": "critical",
            "urgent": "critical",
        },
        "discovery_type": {
            "bug": "bug_found",
            "issue": "bug_found",
            "finding": "insight",
            "idea": "insight",
            "obs": "observation",
        },
    }
    alias = aliases.get(parameter, {}).get(lowered)
    if alias in valid_values:
        return alias

    matches = get_close_matches(lowered, valid_values, n=1, cutoff=0.58)
    return matches[0] if matches else None
