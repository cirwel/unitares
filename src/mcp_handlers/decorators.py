"""
MCP Tool Decorators - Auto-registration and utilities

Reduces boilerplate and enables auto-discovery of tools.
"""

from dataclasses import dataclass, replace
from typing import Dict, Any, Callable, Optional, Sequence
from functools import wraps
import asyncio
import inspect
import time
from mcp.types import TextContent

from src.logging_utils import get_logger
from src.tool_call_sets import call_set
from .utils import error_response

logger = get_logger(__name__)


# --- Unified Tool Registry ---

@dataclass
class ToolDefinition:
    """Single source of truth for a registered MCP tool."""
    name: str
    handler: Callable
    timeout: Optional[float] = 30.0
    description: str = ""
    deprecated: bool = False
    hidden: bool = False
    superseded_by: Optional[str] = None
    # Identity-bootstrap declaration (#425). One of:
    #   "required"     — default; tool needs a bound identity.
    #   "pre_onboard"  — protocol-inspection or identity-lifecycle tool;
    #                    callable without a bound identity.
    #   "scoped"       — admin-token gated; separate auth path.
    requires_identity: str = "required"
    # Action-level identity exemptions for consolidated (action_router)
    # tools whose tool-level requirement is "required" but whose READ
    # actions may serve unbound (e.g. knowledge.search vs knowledge.store).
    # Consulted by get_call_identity_requirement — both #425 gates (MCP
    # middleware + REST) resolve at CALL granularity, not tool granularity,
    # because tool-level classification of a mixed read-write tool either
    # opens its writes (pre_onboard) or refuses its browsable reads
    # (required). None for single-purpose tools.
    pre_onboard_actions: Optional[frozenset] = None
    # Mirror of action_router's default_action so the call-level resolver
    # treats an action-less call exactly as the router will route it.
    default_action: Optional[str] = None
    # Stakes-gate override (#775). One of:
    #   "baseline" — default; observed by the substrate sink, not pre-gated.
    #   "high"     — every call to this tool is a high-consequence boundary.
    # Per-action classification for mixed-action (action_router) tools lives in
    # stakes_table.py, the standalone authoritative table; this field is the
    # tool-level escape hatch for a single-purpose tool that wants to declare
    # its stakes inline. The table still wins for any (tool, action) it lists.
    requires_verdict: str = "baseline"
    # The tool's complete sub-action vocabulary, lowercase. Populated
    # automatically by ``action_router`` from its own ``actions={}`` routing
    # map (so it can never drift from what actually routes), and declarable by
    # hand on a non-router tool that still takes a bounded ``action`` literal
    # (self_recovery). ``None`` means "single-purpose tool, no sub-action".
    #
    # Consumed by the tool_usage telemetry payload builder as the CLAMP: an
    # action token that is not in this set is recorded as the literal
    # ``action_unlisted`` rather than as the caller's string, so a caller can
    # never inject unbounded cardinality (or free text) into
    # ``audit.tool_usage.payload``. Not a gate — nothing refuses on it.
    known_actions: Optional[frozenset] = None
    # Whether the handler reads ``op`` as a synonym for ``action``. True only
    # for ``action_router`` tools, whose generated router reads
    # ``action or op``. A tool that declares ``known_actions`` by hand
    # (self_recovery, cirs_protocol) routes on ``action`` alone, so the call
    # resolver must not let ``op`` name an action there.
    reads_op_as_action: bool = False
    # Import path of the module that DECLARED this tool, e.g.
    # ``src.mcp_handlers.consolidated`` or ``third_party_plugin.handlers``.
    # Populated automatically: ``func.__module__`` for ``@mcp_tool``, and the
    # CALLING module for ``action_router`` — a router's generated handler is
    # defined in this file, so ``handler.__module__`` names governance for
    # every router, including a plugin's.
    #
    # This is the only reliable way to tell the shipped surface apart from an
    # entry-point plugin's. Consumers: ``tool_schemas._is_core_handler`` (which
    # tools must appear in TOOL_ORDER) and the test-suite fixture that asserts
    # governance invariants against the first-party surface alone.
    source_module: str = ""

_TOOL_DEFINITIONS: Dict[str, ToolDefinition] = {}

# Each action_router's routing map, keyed by router name: action -> the
# handler it dispatches to. The ToolDefinition carries only the action names
# (known_actions); a timeout needs the handler behind an action to say whether
# the interrupted call reads or writes (resolve_call_operation).
_ROUTER_ACTION_HANDLERS: Dict[str, Dict[str, Callable]] = {}

# Packages that ship in this repo. A tool declared anywhere else was registered
# by an externally-installed plugin (or by a test) and is not part of the
# governance surface this repo's contracts describe.
#
# What ships is declared once, by ``[tool.setuptools.packages.find].include`` in
# pyproject.toml. This tuple mirrors it rather than reading it because the built
# wheel does not carry pyproject.toml, and tests/test_decorators.py fails unless
# the two name exactly the same top-level packages. ``config`` joined the wheel
# in #1745 and was missing here until 2026-09-12, which would have classified a
# tool declared under it as a plugin's and exempted it from the TOOL_ORDER guard.
_FIRST_PARTY_ROOTS = ("src", "governance_core", "config", "db", "dashboard", "skills", "unitares")


def _is_first_party_module(module: str) -> bool:
    """Whether ``module`` is one of this repo's shipped packages."""
    return any(
        module == root or module.startswith(f"{root}.")
        for root in _FIRST_PARTY_ROOTS
    )


def is_first_party_module(module: str) -> bool:
    """Public check for whether ``module`` is one of this repo's shipped packages."""
    return _is_first_party_module(module)


def mcp_tool(
    name: Optional[str] = None,
    timeout: Optional[float] = 30.0,
    description: Optional[str] = None,
    deprecated: bool = False,
    hidden: bool = False,
    superseded_by: Optional[str] = None,
    register: bool = True,
    requires_identity: str = "required",
    pre_onboard_actions: Optional[set] = None,
    default_action: Optional[str] = None,
    requires_verdict: str = "baseline",
    known_actions: Optional[set] = None,
    source_module: Optional[str] = None,
    reads_op_as_action: bool = False,
):
    """
    Decorator for MCP tool handlers with auto-registration and timeout protection.

    Provides:
    - Automatic timeout protection
    - Performance timing/observability (warns if >80% of timeout)
    - Error handling with recovery guidance
    - Tool registration for discovery
    - Deprecation and hiding support

    Usage:
        @mcp_tool("process_agent_update", timeout=60.0)
        async def handle_process_agent_update(arguments: Dict[str, Any]) -> Sequence[TextContent]:
            ...

        @mcp_tool("old_tool", deprecated=True, superseded_by="new_tool")
        async def handle_old_tool(...): ...

        @mcp_tool("internal_helper", register=False)  # Not exposed to MCP clients
        async def handle_internal_helper(...): ...

    Args:
        name: Tool name (defaults to function name without 'handle_' prefix)
        timeout: Timeout in seconds (default: 30.0), or ``None`` when a
            gateway delegates timeout enforcement to the selected handler.
        description: Tool description (defaults to function docstring)
        deprecated: If True, tool still works but warns users to use superseded_by
        hidden: If True, tool is not shown in list_tools (internal use only)
        superseded_by: Name of tool that replaces this one (for deprecation messages)
        register: If False, tool is NOT registered (for internal handlers called by consolidated tools)
        source_module: Overrides the recorded declaring module. Only
            ``action_router`` passes it, because the handler it decorates is
            defined in this file rather than in the caller's module.
        reads_op_as_action: Whether the handler reads ``op`` as a synonym for
            ``action``. Only ``action_router`` passes True.
    """
    def decorator(func: Callable) -> Callable:
        tool_name = name or func.__name__.replace('handle_', '')
        tool_description = description or (func.__doc__ and func.__doc__.strip().split('\n')[0].strip()) or ""

        if requires_identity not in ("required", "pre_onboard", "scoped"):
            raise ValueError(
                f"Tool {tool_name!r}: requires_identity must be one of "
                f"'required', 'pre_onboard', 'scoped'; got {requires_identity!r}"
            )
        if pre_onboard_actions is not None and requires_identity != "required":
            raise ValueError(
                f"Tool {tool_name!r}: pre_onboard_actions only applies to "
                f"requires_identity='required' tools (a 'pre_onboard' tool "
                f"already exempts every action); got {requires_identity!r}"
            )
        if requires_verdict not in ("baseline", "high"):
            raise ValueError(
                f"Tool {tool_name!r}: requires_verdict must be one of "
                f"'baseline', 'high'; got {requires_verdict!r}"
            )
        _pre_onboard_actions = (
            frozenset(a.lower() for a in pre_onboard_actions)
            if pre_onboard_actions
            else None
        )
        _default_action = default_action.lower() if default_action else None
        _known_actions = (
            frozenset(str(a).lower() for a in known_actions)
            if known_actions
            else None
        )
        if _known_actions is not None and _default_action is not None:
            if _default_action not in _known_actions:
                raise ValueError(
                    f"Tool {tool_name!r}: default_action {_default_action!r} is not "
                    f"in known_actions {sorted(_known_actions)!r} — a default that "
                    f"cannot route would audit as 'action_unlisted' on every "
                    f"action-less call."
                )

        # Attach metadata to function for introspection
        func._mcp_tool_name = tool_name
        func._mcp_timeout = timeout
        func._mcp_deprecated = deprecated
        func._mcp_hidden = hidden
        func._mcp_superseded_by = superseded_by
        func._mcp_requires_identity = requires_identity

        @wraps(func)
        async def wrapper(arguments: Dict[str, Any]):
            # #429: log every call to a deprecated tool so the operator can
            # tell when usage drops to ~0 and removal is safe. structured
            # prefix `deprecated_tool_called:` makes the log line greppable.
            # Once-per-call (not once-per-process) — duplicate volume is the
            # signal, not noise. No DB write here to keep the hot path off
            # asyncpg per CLAUDE.md's anyio coupling notes.
            if deprecated:
                _superseded = superseded_by or "(no replacement registered)"
                logger.warning(
                    f"deprecated_tool_called: tool={tool_name} "
                    f"superseded_by={_superseded}"
                )
            start_time = time.time()
            try:
                result = (
                    await func(arguments)
                    if timeout is None
                    else await asyncio.wait_for(func(arguments), timeout=timeout)
                )
                elapsed = time.time() - start_time
                if timeout is not None and elapsed > timeout * 0.8:
                    logger.warning(
                        f"Tool '{tool_name}' took {elapsed:.2f}s "
                        f"({elapsed/timeout*100:.1f}% of {timeout}s timeout)"
                    )
                # Normalize: MCP SDK 1.26.0 calls list() on return value.
                # Pydantic v2 models are iterable (yield field tuples), so a
                # bare TextContent would be destructured into invalid tuples,
                # causing 20 CallToolResult validation errors.
                if isinstance(result, TextContent):
                    result = [result]
                return result
            except asyncio.TimeoutError:
                if timeout is None:
                    raise
                logger.warning(f"Tool '{tool_name}' timed out after {timeout}s")
                # Wave 0 step 2A (RFC roadmap §86): emit coordination_failure
                # via the SYNC audit_logger path. Avoids the anyio task-group
                # conflict (CLAUDE.md "Known Issue") that would deadlock if we
                # awaited asyncpg from inside the wrapper's except clause.
                # emit_coordination_failure_sync is failure-safe by contract —
                # never raises — so it cannot mask the original TimeoutError
                # that the response below reports to the caller.
                from src.coordination_failure_emit import (
                    emit_coordination_failure_sync,
                )
                from src.mcp_handlers.context import (
                    get_context_agent_id,
                    get_context_session_key,
                )

                # Caller agent_id: prefer arguments-supplied (target/explicit) but
                # fall back to the session contextvar so consolidated tools like
                # observe(action=aggregate) — which carry no agent_id arg — still
                # attribute to the bound caller. Without the fallback, ~100% of
                # observed timeouts since 2A merged had agent_id NULL.
                args_agent_id = (
                    arguments.get("agent_id") if isinstance(arguments, dict) else None
                )
                effective_agent_id = args_agent_id or get_context_agent_id()
                session_id = get_context_session_key()

                from uuid import uuid4

                emit_payload: Dict[str, Any] = {
                    "tool_name": tool_name,
                    "timeout_s": timeout,
                    "elapsed_s": round(time.time() - start_time, 3),
                    # Wave 0 step 2 dedup contract (wave-0-step-2-call-site-scoping.md §"Dedup contract"):
                    # §129 evaluates `COUNT(DISTINCT payload->>'incident_id')`. The other four wired
                    # emit sites carry this field; this site was the gap (see
 # Caveat 1).
                    "incident_id": str(uuid4()),
                }
                if isinstance(arguments, dict) and arguments.get("action"):
                    emit_payload["action"] = arguments["action"]

                emit_coordination_failure_sync(
                    service="governance_mcp",
                    event_type="coordination_failure.mcp_handler_timeout.tool_decorator",
                    payload=emit_payload,
                    agent_id=effective_agent_id,
                    session_id=session_id,
                )
                # The timeout ends the wait for the reply, not the work. A
                # write can already have committed (the handler was past its
                # transaction), or commit anyway on the ExecutorPool loop:
                # cancelling this await cannot undo a COMMIT the server is
                # already executing. Only a call known to change nothing may
                # be told to try again.
                call = resolve_call_operation(tool_name, arguments)
                if not call.retry_safe:
                    from .error_helpers import unknown_outcome_timeout_error

                    return [unknown_outcome_timeout_error(
                        tool_name,
                        timeout,
                        call=call,
                        arguments=arguments if isinstance(arguments, dict) else {},
                        started_at=start_time,
                    )]
                return [error_response(
                    f"Tool '{tool_name}' timed out after {timeout} seconds.",
                    recovery={
                        "action": "Try again with simpler parameters or check system health.",
                        "related_tools": ["health_check"],
                    }
                )]
            except Exception as e:
                logger.error(f"Tool '{tool_name}' error: {e}", exc_info=True)
                return [error_response(
                    f"Error executing tool '{tool_name}': {str(e)}",
                    recovery={
                        "action": "Check tool parameters and try again",
                        "related_tools": ["health_check", "list_tools"],
                    }
                )]

        if register:
            _TOOL_DEFINITIONS[tool_name] = ToolDefinition(
                name=tool_name,
                handler=wrapper,
                timeout=timeout,
                description=tool_description,
                deprecated=deprecated,
                hidden=hidden,
                superseded_by=superseded_by,
                requires_identity=requires_identity,
                pre_onboard_actions=_pre_onboard_actions,
                default_action=_default_action,
                requires_verdict=requires_verdict,
                known_actions=_known_actions,
                source_module=source_module or getattr(func, "__module__", "") or "",
                reads_op_as_action=reads_op_as_action,
            )

        return wrapper
    return decorator


# --- Backward-Compatible Accessors ---
# These delegate to _TOOL_DEFINITIONS so existing callers don't need to change.

def get_tool_registry() -> Dict[str, Callable]:
    """Get the registered tool handlers."""
    return {name: td.handler for name, td in _TOOL_DEFINITIONS.items()}


def get_tool_timeout(tool_name: str) -> Optional[float]:
    """Get timeout for a tool, resolving workflow/legacy aliases to their canonical target."""
    td = _TOOL_DEFINITIONS.get(tool_name)
    if td is None:
        from .tool_stability import resolve_tool_alias

        canonical, _ = resolve_tool_alias(tool_name)
        if canonical != tool_name:
            td = _TOOL_DEFINITIONS.get(canonical)
    return td.timeout if td else 30.0


def get_tool_description(tool_name: str) -> str:
    """Get description for a tool."""
    td = _TOOL_DEFINITIONS.get(tool_name)
    return td.description if td else ""


def get_tool_metadata(tool_name: str) -> Dict[str, Any]:
    """Get metadata for a tool (deprecated, hidden, superseded_by)."""
    td = _TOOL_DEFINITIONS.get(tool_name)
    if not td:
        return {}
    return {
        "deprecated": td.deprecated,
        "hidden": td.hidden,
        "superseded_by": td.superseded_by,
    }


def is_tool_deprecated(tool_name: str) -> bool:
    """Check if a tool is deprecated."""
    td = _TOOL_DEFINITIONS.get(tool_name)
    return td.deprecated if td else False


def is_tool_hidden(tool_name: str) -> bool:
    """Check if a tool is hidden from list_tools."""
    td = _TOOL_DEFINITIONS.get(tool_name)
    return td.hidden if td else False


def get_tool_identity_requirement(tool_name: str) -> str:
    """Get the identity requirement for a tool: 'required', 'pre_onboard', or 'scoped'.

    Defaults to 'required' for unknown tools (fail-closed). Used by the
    identity-bootstrap middleware to decide whether the tool may run
    without a bound identity.
    """
    td = _TOOL_DEFINITIONS.get(tool_name)
    return td.requires_identity if td else "required"


def get_call_identity_requirement(tool_name: str, arguments) -> str:
    """Identity requirement for a CALL: tool + action, alias-aware.

    The #425 gates (MCP dispatch middleware and the REST gate in
    http_tool_service) resolve at call granularity because the mixed
    read-write tools (knowledge/dialectic/agent/...) cannot be honestly
    classified at tool level — 'pre_onboard' would open their writes,
    'required' refuses their browsable reads.

    Resolution order:
    1. Alias-canonicalize the tool name (tool_stability) — legacy names
       like detect_anomalies route to observe(anomalies) at dispatch, so
       the gate must judge the canonical call, not the alias string. The
       alias's inject_action stands in when the caller sent no action.
    2. Tool-level 'pre_onboard' or 'scoped' wins outright.
    3. For 'required' tools with pre_onboard_actions: resolve the action
       exactly as action_router will (explicit `action`/`op`, else the
       tool's default_action); membership → 'pre_onboard'.
    4. Otherwise the tool-level value; unknown tools fail closed to
       'required'.
    """
    canonical, action = _resolve_canonical_and_action(tool_name, arguments)
    td = _TOOL_DEFINITIONS.get(canonical)
    if td is None:
        return "required"
    if td.requires_identity != "required":
        return td.requires_identity
    if not td.pre_onboard_actions:
        return td.requires_identity

    # _resolve_canonical_and_action lowercases explicit/injected actions and
    # applies the tool default_action, so this membership check has one
    # canonical source of truth shared with the stakes resolver.
    if action and action in td.pre_onboard_actions:
        return "pre_onboard"
    return td.requires_identity


def resolve_canonical_action_and_source(tool_name: str, arguments):
    """Canonical tool name + resolved action + WHERE the action came from.

    Superset of ``_resolve_canonical_and_action``: same precedence, one extra
    return value. ``source`` is one of:

      "explicit"       — the caller passed ``action`` (or, on an
                         action_router, its ``op`` synonym)
      "alias_injected" — a friendly alias supplied it (request_review →
                         dialectic(action="request")); as in dispatch, it
                         wins over a caller's ``op`` and yields to a
                         caller's ``action``
      "default"        — neither; the tool's ``default_action`` filled in
      None             — no action resolved at all

    ``source`` is load-bearing for telemetry and for the REST strict-identity
    gate (``http_tool_service._strict_identity_refusal_or_none``), which
    checks every ``kwargs`` depth whose action is "explicit" or
    "alias_injected": reclassifying a source (the ``op`` synonym, say) changes
    which wrapped actions that gate judges. ``dialectic``
    has ``default_action="list"``, so a bare ``dialectic()`` and an explicit
    ``dialectic(action="list")`` produce identical (canonical, action) pairs;
    only the source separates "an agent asked" from "the router defaulted".
    It is derived HERE, inside the resolver that owns the precedence order,
    rather than at the call site — a second implementation of the precedence
    is exactly the drift this shared seam exists to prevent.
    """
    canonical = tool_name
    implied_action = None
    try:
        from src.mcp_handlers.tool_stability import resolve_tool_alias
        canonical, alias = resolve_tool_alias(tool_name)
        if alias is not None:
            implied_action = getattr(alias, "inject_action", None)
            if implied_action:
                implied_action = str(implied_action).lower()
    except ImportError:
        pass
    except Exception:
        logger.warning(
            "_resolve_canonical_and_action: alias resolution failed for %r — "
            "judging on the raw name (fails closed)",
            tool_name,
            exc_info=True,
        )

    # Precedence is dispatch's own, step by step. params_step.resolve_alias
    # injects the alias's action whenever the caller sent no `action` key, and
    # the router then reads `action` before `op`. So an injected action beats
    # a caller's `op`, and a present-but-empty `action` suppresses injection.
    # Reading `action or op` first judged store_finding(op="search") as a
    # knowledge search while dispatch ran the store.
    # `op` names an action only where the handler reads it: an action_router.
    td = _TOOL_DEFINITIONS.get(canonical)
    has_action_key = isinstance(arguments, dict) and "action" in arguments
    if implied_action and not has_action_key:
        action = implied_action
        source = "alias_injected"
    else:
        raw = None
        if isinstance(arguments, dict):
            raw = arguments.get("action")
            if not raw and td is not None and td.reads_op_as_action:
                raw = arguments.get("op")
        action = str(raw).lower() if raw else None
        source = "explicit" if action else None
    if action is None and td is not None:
        action = td.default_action
        source = "default" if action else None
    return canonical, action, source


def _resolve_canonical_and_action(tool_name: str, arguments):
    """Canonical tool name + resolved action for a CALL — the shared seam.

    Both the #425 identity resolver and the #775 stakes resolver MUST agree on
    which canonical (tool, action) a call maps to, or their decisions diverge on
    aliased calls. This helper is the single canonicalization point used by both
    resolvers; `test_action_level_identity.py` and `test_stakes_table.py` pin
    the important alias/default-action behavior from each gate's perspective.

    Thin projection of ``resolve_canonical_action_and_source`` so the telemetry
    consumer (#1387) shares the precedence with both gates instead of forking it.
    """
    canonical, action, _source = resolve_canonical_action_and_source(tool_name, arguments)
    return canonical, action


def get_call_stakes_requirement(tool_name: str, arguments) -> str:
    """Stakes level for a CALL: "high" or "baseline" (#775).

    Mirrors `get_call_identity_requirement`'s call-granular, alias-aware shape so
    the future stakes gate judges the canonical call, not the alias string.

    Resolution:
      1. Alias-canonicalize the tool name and resolve the action (shared helper).
      2. A tool-level `requires_verdict="high"` declaration on the ToolDefinition
         wins outright (the inline escape hatch for single-purpose tools).
      3. Otherwise delegate to the standalone `stakes_table`, which is the
         authoritative per-action classification and FAILS CLOSED to "high" for
         any unknown tool/action.

    Pure and synchronous — no I/O, safe to call on the dispatch path. This
    resolver does NOT gate anything on its own; it is the classification half of
    #775. The gate mechanism that consumes it is parked (see the proposal doc).
    """
    from src.mcp_handlers import stakes_table

    canonical, action = _resolve_canonical_and_action(tool_name, arguments)
    td = _TOOL_DEFINITIONS.get(canonical)
    if td is not None and td.requires_verdict == "high":
        return "high"
    return stakes_table.get_action_stakes(canonical, action)


_OPERATION_RANK = {"read": 0, "write": 1, "admin": 2}

# Calls that can create an agent identity. A timeout on one is never answered
# with plain retry advice: a repeat creates another identity. Matched on the
# resolved call, so start_session and the other onboard aliases are members.
_IDENTITY_MINTING_CALLS = call_set("timeout.identity_minting", tools={"start_session", "identity"})


@dataclass(frozen=True)
class CallOperation:
    """What a call does, as the tool metadata says.

    operation: "read", "write" or "admin", the class describe_tool reports
        (src/tool_meta.py, or a legacy alias's narrower ``operation``). None
        when no metadata names the handler, as for a plugin's or a test's
        tool. Only "read" says the call changes nothing.
    tool: the name an agent calls: ``knowledge`` for the handler behind
        ``knowledge(action='update')``.
    action: the router action, when the call has one.
    mints_identity: the call can create an agent identity: onboard and its
        aliases on every call, identity when no binding is proven. The catalog
        lists both as ``read``; their annotations say neither is read-only or
        idempotent, and a repeat can create another identity.
    """

    operation: Optional[str]
    tool: str
    action: Optional[str] = None
    mints_identity: bool = False

    @property
    def retry_safe(self) -> bool:
        """Whether a timeout may be answered with plain retry advice."""
        return self.operation == "read" and not self.mints_identity


def resolve_call_operation(tool_name: str, arguments) -> CallOperation:
    """The read/write class of the call a handler is running. Never raises.

    ``tool_name`` is the name a timing-out wrapper carries: a registered tool,
    a router, or the per-action handler a router dispatches to
    (``update_discovery_status_graph`` for ``knowledge(action='update')``).

    1. A router resolves the action as dispatch does and classifies the
       handler behind it. An action whose handler has no class of its own, or
       no name, takes the router's class, which is the most privileged among
       its actions, so the fallback errs toward write.
    2. A roster tool carries its own class.
    3. A router action declared in ``tool_meta.ACTION_OPERATIONS`` takes that
       class, whether the call names the router or the handler behind it.
    4. A per-action handler named by a legacy alias takes the alias's class,
       else its router's.
    5. A per-action handler with none of these takes the class of the router
       that routes to it.
    6. Anything else is unknown: ``operation`` None.
    """
    try:
        call = _resolve_call_operation(tool_name, arguments)
        if _IDENTITY_MINTING_CALLS.matches(tool_name, arguments):
            call = replace(call, mints_identity=True)
        return call
    except Exception:
        logger.warning(
            "resolve_call_operation failed for %r; treating the call as unclassified",
            tool_name,
            exc_info=True,
        )
        return CallOperation(operation=None, tool=tool_name)


def _resolve_call_operation(tool_name: str, arguments) -> CallOperation:
    from src.tool_modes import TOOL_OPERATIONS

    actions = _ROUTER_ACTION_HANDLERS.get(tool_name)
    if actions is None:
        return _handler_operation(tool_name)

    _canonical, action = _resolve_canonical_and_action(tool_name, arguments)
    from src.tool_meta import ACTION_OPERATIONS

    declared = ACTION_OPERATIONS.get((tool_name, action)) if action else None
    if declared:
        return CallOperation(operation=declared, tool=tool_name, action=action)
    handler = actions.get(action) if action else None
    inner = getattr(handler, "_mcp_tool_name", None)
    operation = None
    if inner and inner != tool_name:
        operation = _handler_operation(inner).operation
    return CallOperation(
        operation=operation or TOOL_OPERATIONS.get(tool_name),
        tool=tool_name,
        action=action,
    )


def _handler_operation(name: str) -> CallOperation:
    from src.tool_modes import TOOL_OPERATIONS

    if name in TOOL_OPERATIONS:
        return CallOperation(operation=TOOL_OPERATIONS[name], tool=name)

    # No fallback here: a failure reaches resolve_call_operation, which logs it
    # and answers with an unclassified call, never a retry-safe one.
    from src.mcp_handlers.tool_stability import resolve_tool_alias

    canonical, alias = resolve_tool_alias(name)
    if alias is not None:
        injected = getattr(alias, "inject_action", None)
        return CallOperation(
            operation=alias.operation or TOOL_OPERATIONS.get(canonical),
            tool=canonical,
            action=str(injected).lower() if injected else None,
        )

    routes = [
        (router, action)
        for router, handlers in _ROUTER_ACTION_HANDLERS.items()
        for action, handler in handlers.items()
        if getattr(handler, "_mcp_tool_name", None) == name
    ]
    if not routes:
        return CallOperation(operation=None, tool=name)
    from src.tool_meta import ACTION_OPERATIONS

    router, action = routes[0]
    declared = [ACTION_OPERATIONS[route] for route in routes if route in ACTION_OPERATIONS]
    if len(declared) == len(routes):
        return CallOperation(
            operation=max(declared, key=lambda c: _OPERATION_RANK.get(c, 1)),
            tool=router,
            action=action,
        )
    classes = [TOOL_OPERATIONS[router] for router, _ in routes if router in TOOL_OPERATIONS]
    return CallOperation(
        operation=(
            max(classes, key=lambda c: _OPERATION_RANK.get(c, 1)) if classes else None
        ),
        tool=router,
        action=action,
    )


def get_tool_definition(tool_name: str) -> Optional[ToolDefinition]:
    """Get the full ToolDefinition for a registered tool."""
    return _TOOL_DEFINITIONS.get(tool_name)


def get_registered_tool_definitions() -> Dict[str, ToolDefinition]:
    """Return a shallow copy of all registered ToolDefinition records."""
    return dict(_TOOL_DEFINITIONS)


def get_router_action_handlers() -> Dict[str, Dict[str, Callable]]:
    """Return a shallow copy of registered action-router handler maps."""
    return {
        router: dict(actions)
        for router, actions in _ROUTER_ACTION_HANDLERS.items()
    }


def list_plugin_registered_tools() -> list[str]:
    """Registered tools that were declared outside this repo's packages.

    An entry-point plugin (``governance_mcp.plugins``) registers straight into
    ``_TOOL_DEFINITIONS``, so the decorator registry describes "this process"
    rather than "this repo". Callers that reason about the shipped governance
    surface — the schema/TOOL_ORDER guard, the drift tests — need to subtract
    these. Tools declared from a test module count as external too, which is
    what a test that registers a probe tool wants.
    """
    return sorted(
        name
        for name, td in _TOOL_DEFINITIONS.items()
        if not _is_first_party_module(td.source_module)
    )


def list_registered_tools(include_hidden: bool = False, include_deprecated: bool = True) -> list[str]:
    """List all registered tool names, optionally filtering hidden/deprecated."""
    tools = []
    for name in sorted(_TOOL_DEFINITIONS.keys()):
        td = _TOOL_DEFINITIONS[name]
        if td.hidden and not include_hidden:
            continue
        if td.deprecated and not include_deprecated:
            continue
        tools.append(name)
    return tools


# --- Action Router ---

def _unused_parameters_for(name: str, action: str, arguments: Dict[str, Any]) -> tuple:
    """Parameters the caller set that ``name(action=...)`` does not read.

    Never raises: a notice that cannot be computed is left out, and the call
    proceeds.
    """
    try:
        from src.tool_schemas import get_pydantic_schemas
        from .schemas.router_actions import supplied_fields_unused_by_action

        model = get_pydantic_schemas().get(name)
        if model is None:
            return ()
        return supplied_fields_unused_by_action(model, action, arguments)
    except Exception as exc:
        logger.debug("unused-parameter check skipped for %s: %s", name, exc)
        return ()


def _attach_unused_parameters(result, name: str, action: str, unused: tuple):
    """Name the unused parameters on a response that reports success.

    A refusal already tells the caller nothing was recorded, and its shape is
    a contract of its own, so only a success-shaped JSON object is annotated.
    On any failure the handler's result is returned untouched.
    """
    if not unused:
        return result
    try:
        import json

        if not (isinstance(result, (list, tuple)) and result and hasattr(result[0], "text")):
            return result
        payload = json.loads(result[0].text)
        if (
            not isinstance(payload, dict)
            or payload.get("success") is False
            or "error" in payload
            or "unused_parameters" in payload
        ):
            return result
        payload["unused_parameters"] = {
            "action": action,
            "names": list(unused),
            "note": (
                f"{name}(action='{action}') does not read these parameters, so "
                "nothing was recorded from them. "
                f"describe_tool(tool_name='{name}', action='{action}') lists "
                "the parameters this action reads."
            ),
        }
        return [
            TextContent(type="text", text=json.dumps(payload, ensure_ascii=False)),
            *result[1:],
        ]
    except Exception as exc:
        logger.debug("unused-parameter notice skipped for %s: %s", name, exc)
        return result


def action_router(
    name: str,
    actions: Dict[str, Callable],
    *,
    timeout: float = 30.0,
    description: str = "",
    default_action: Optional[str] = None,
    param_maps: Optional[Dict[str, Dict[str, str]]] = None,
    examples: Optional[list] = None,
    pre_onboard_actions: Optional[set] = None,
    report_unused_parameters: bool = False,
):
    """
    Create a consolidated MCP tool from an action→handler mapping.

    Replaces repetitive if/elif action routing with a declarative definition.
    The generated handler extracts 'action' from arguments, validates it,
    applies parameter mappings, and delegates to the registered handler.

    Args:
        name: Tool name for MCP registration
        actions: Mapping of lowercase action name → async handler function.
            The generated router lowercases ``action``/``op`` before lookup,
            so routing-table keys must use their canonical lowercase spelling.
        timeout: Timeout in seconds
        description: Tool description
        default_action: If set, use this action when 'action' param is missing
        description: Prose summary ONLY (e.g. "Unified knowledge graph
            operations"). Do NOT hand-list the actions — the router appends the
            canonical action list derived from ``actions`` so discovery can
            never drift from the routing table.
        param_maps: Per-action parameter remapping.
            {"search": {"query": "search_query"}} means if action="search"
            and "query" is in arguments but "search_query" is not, copy it.
        examples: Example usage strings for error recovery messages
        report_unused_parameters: Add ``unused_parameters`` to a successful
            response when the caller set a parameter the router's schema
            declares for other actions only. Off by default, and to be turned
            on per router once its ACTION_FIELDS is known to be the whole
            truth for a caller. Two things make it untrue today elsewhere:
            an action that forwards its arguments to another action's handler
            (knowledge get -> details reads five parameters get does not
            declare), and a parameter the response envelope consumes rather
            than the handler (knowledge response_mode on the write aliases).
            tests/test_router_unused_parameters.py holds the opted-in set.

    Returns:
        The registered handler (same as @mcp_tool would return)
    """
    # The router below is defined in THIS module, so its ``__module__`` would
    # attribute every router — a plugin's included — to governance. Record the
    # module that declared it instead; see ToolDefinition.source_module.
    _caller_frame = inspect.currentframe()
    _declared_in = ""
    if _caller_frame is not None and _caller_frame.f_back is not None:
        _declared_in = _caller_frame.f_back.f_globals.get("__name__", "") or ""

    # Calls are normalized to lowercase before lookup, and mcp_tool stores
    # known_actions lowercase. Keep the routing table in that same canonical
    # form. Reject rather than rewrite it: folding case variants into a new
    # dict could silently discard one of two distinct handlers.
    folded_actions = {}
    for action in actions:
        folded = action.lower()
        if folded in folded_actions:
            raise ValueError(
                f"action_router {name!r}: action keys {folded_actions[folded]!r} "
                f"and {action!r} collide when lowercased to {folded!r}"
            )
        folded_actions[folded] = action
    noncanonical = sorted(
        action for action in actions if action != action.lower()
    )
    if noncanonical:
        raise ValueError(
            f"action_router {name!r}: action keys must be lowercase because "
            f"dispatch normalizes caller actions; got {noncanonical!r}"
        )

    canonical_default_action = default_action.lower() if default_action else None
    valid_actions = sorted(actions.keys())
    _param_maps = param_maps or {}
    _examples = examples or [f"{name}(action='{valid_actions[0]}')"]

    # Drift-proof discovery: the authoritative action list is DERIVED from the
    # action map, never a hand-maintained string. Callers pass prose only; the
    # router appends the canonical actions so a newly-wired action can't be
    # silently omitted from list_tools/describe_tool. This had drifted twice —
    # the `dialectic` description dropped `quick`, `knowledge` dropped
    # `synthesize`. Insertion order (not sorted) preserves the author's intended
    # reading order, e.g. dialectic's request -> thesis -> antithesis ->
    # synthesis flow.
    _prose = (description or f"{name} operations").rstrip(" .:")
    _full_description = f"{_prose} — actions: {', '.join(actions.keys())}."

    if pre_onboard_actions:
        # Exemption values are normalized the same way as caller action
        # tokens; routing-table keys above are already canonical lowercase.
        unknown = set(a.lower() for a in pre_onboard_actions) - set(valid_actions)
        if unknown:
            raise ValueError(
                f"action_router {name!r}: pre_onboard_actions contains "
                f"unregistered actions {sorted(unknown)!r} — the exemption "
                f"set must be a subset of the action map so a typo can't "
                f"silently widen or narrow the identity gate."
            )

    @mcp_tool(
        name,
        timeout=timeout,
        description=_full_description,
        pre_onboard_actions=pre_onboard_actions,
        default_action=canonical_default_action,
        # Same drift-proofing as _full_description: the telemetry clamp is
        # DERIVED from the routing map, never hand-listed. A newly wired
        # action is auditable the moment it can route.
        known_actions=frozenset(actions.keys()),
        reads_op_as_action=True,
        source_module=_declared_in,
    )
    async def router(arguments: Dict[str, Any]) -> Sequence[TextContent]:
        # Support both 'action' and 'op' (op is alias for consistency with other tools)
        action = (
            (arguments.get("action") or arguments.get("op") or "").lower()
            or canonical_default_action
        )

        if not action:
            return [error_response(
                "action parameter required",
                recovery={
                    "valid_actions": valid_actions,
                    "examples": _examples,
                }
            )]

        handler = actions.get(action)
        if handler is None:
            return [error_response(
                f"Unknown action: {action}",
                recovery={"valid_actions": valid_actions}
            )]

        # Read before the handler runs: a handler may write into arguments.
        unused = (
            _unused_parameters_for(name, action, arguments)
            if report_unused_parameters
            else ()
        )

        # Apply parameter mappings for this action
        for src_key, dst_key in _param_maps.get(action, {}).items():
            if src_key in arguments and arguments.get(src_key) is not None:
                # Fill dst when absent or None; preserve explicit falsy values.
                if dst_key not in arguments or arguments.get(dst_key) is None:
                    arguments[dst_key] = arguments[src_key]

        result = await handler(arguments)
        return _attach_unused_parameters(result, name, action, unused)

    _ROUTER_ACTION_HANDLERS[name] = dict(actions)
    return router
