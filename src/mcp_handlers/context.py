"""
Session Context Module

Uses Python contextvars to propagate session context through the call stack
without threading arguments through every function call.

This solves the session key mismatch issue where:
- SSE transport binds under client_session_id (e.g., "34.162.136.91:0")
- But handlers call get_bound_agent_id(arguments=None) which falls back to stdio:{pid}

With contextvars, session context is set once at dispatch entry and accessible everywhere.
"""

from contextvars import ContextVar
from dataclasses import dataclass
import re
from typing import Any, Awaitable, Callable, Dict, Optional
# =============================================================================
# SESSION SIGNALS (unified transport signal capture)
# =============================================================================

@dataclass(frozen=True)
class SessionSignals:
    """Frozen snapshot of all transport-level signals for session key derivation.

    Captured once at the ASGI/HTTP layer, stored in a contextvar, and read by
    the single ``derive_session_key()`` function in identity_v2.py.

    No priority decisions happen here — this is a pure data capture object.
    """
    mcp_session_id: Optional[str] = None      # mcp-session-id header
    x_session_id: Optional[str] = None        # X-Session-ID header
    x_client_id: Optional[str] = None         # X-Client-Id / X-MCP-Client-Id header
    oauth_client_id: Optional[str] = None     # oauth:CLIENT_ID from Bearer token
    ip_ua_fingerprint: Optional[str] = None   # IP:MD5(UA)[:6] fallback
    user_agent: Optional[str] = None          # raw User-Agent
    client_hint: Optional[str] = None         # detected client type (cursor, claude_desktop, etc.)
    # Descriptive runtime provenance supplied by the transport/harness.  These
    # fields never participate in session-key or identity resolution; S22 state
    # persistence normalizes and bounds them before storage.
    reported_model: Optional[str] = None
    model_provider: Optional[str] = None
    model_provenance_source: Optional[str] = None
    reported_harness_type: Optional[str] = None
    harness_version: Optional[str] = None
    harness_provenance_source: Optional[str] = None
    adapter_type: Optional[str] = None
    adapter_version: Optional[str] = None
    x_agent_name: Optional[str] = None        # X-Agent-Name header
    x_agent_id: Optional[str] = None          # X-Agent-Id header
    transport: str = "unknown"                # "mcp", "rest", "sse", "stdio", "uds"
    # S19 substrate attestation: kernel-attested peer PID for UDS connections
    # only. Populated by the UDS listener (PR3c) at accept time via
    # LOCAL_PEERPID; left None for HTTP/SSE/stdio transports. Read by the
    # substrate-claim verification path in src/substrate/verification.py.
    peer_pid: Optional[int] = None
    # Operator-tier credential (X-Unitares-Operator header). Application-level
    # bearer token presented by trusted infrastructure (Discord bridge,
    # dashboard, ollama bridge) to opt into operator-class privileges in
    # specific handlers (initially: list_agents UUID disclosure). Compared
    # against UNITARES_OPERATOR_TOKENS env-var allowlist by
    # ``is_operator_caller`` in ``src/mcp_handlers/identity/operator.py``.
    # Distinct from transport fingerprints — see KG 2026-04-20T00:57:45 and
 # for why
    # client_session_id cannot serve this role.
    unitares_operator_token: Optional[str] = None
    # Set by the REST bridge after a credential check, never from tool input.
    # Allows diagnostic reads only. Grants no operator or identity privileges.
    diagnostic_reader: bool = False
    # The request came from a process on this machine (trusted_networks.
    # from_this_machine). Set by the transport, never from tool input; False
    # wherever a transport does not say.
    same_machine: bool = False

# Contextvar for SessionSignals — set once per request at the transport layer
_session_signals: ContextVar[Optional[SessionSignals]] = ContextVar('session_signals', default=None)

def set_session_signals(signals: SessionSignals) -> object:
    """Store SessionSignals for the current request. Returns token for reset."""
    return _session_signals.set(signals)

def get_session_signals() -> Optional[SessionSignals]:
    """Get SessionSignals for the current request, or None if not set."""
    return _session_signals.get()

def reset_session_signals(token: object) -> None:
    """Reset SessionSignals using token from set_session_signals."""
    _session_signals.reset(token)


# True only while the stdio server dispatches a call it serves itself (not
# proxied), so the caller is the process that spawned it over a pipe on this
# machine. Set by src/mcp_server_std.py, never from tool input. Kept apart from
# SessionSignals on purpose: stdio sets no signals, and identity code reads
# "no signals" as an in-process caller.
_local_stdio_call: ContextVar[bool] = ContextVar('local_stdio_call', default=False)


def set_local_stdio_call(value: bool) -> object:
    """Mark the current call as served by the local stdio server. Returns token for reset."""
    return _local_stdio_call.set(value)


def reset_local_stdio_call(token: object) -> None:
    """Reset the stdio marker using token from set_local_stdio_call."""
    _local_stdio_call.reset(token)


def is_local_stdio_call() -> bool:
    """Whether the stdio server is dispatching this call itself."""
    return _local_stdio_call.get()

# Session context - set at request entry, accessible throughout the request lifecycle
_session_context: ContextVar[Optional[Dict[str, Any]]] = ContextVar('session_context', default=None)

# Transport-level client hint - set at ASGI/HTTP layer, before MCP SDK processing
# This allows auto-detection of client type (e.g., "cursor") even when MCP SDK
# doesn't expose HTTP headers to tool handlers
_transport_client_hint: ContextVar[Optional[str]] = ContextVar('transport_client_hint', default=None)

# MCP session ID - extracted from mcp-session-id header at ASGI layer
# This enables implicit identity binding without clients manually passing client_session_id
_mcp_session_id: ContextVar[Optional[str]] = ContextVar('mcp_session_id', default=None)
_session_resolution_source: ContextVar[Optional[str]] = ContextVar('session_resolution_source', default=None)

# Transport-owned re-entry callback for nested public-tool gateways. The
# transport installs this only while its dispatcher is executing a handler;
# ``use_tool`` calls it instead of guessing how MCP, REST, or stdio would have
# prepared and observed a directly named target.
NestedToolInvoker = Callable[[str, Dict[str, Any]], Awaitable[Any]]
_nested_tool_invoker: ContextVar[Optional[NestedToolInvoker]] = ContextVar(
    'nested_tool_invoker', default=None
)


def set_nested_tool_invoker(invoker: NestedToolInvoker) -> object:
    """Install the active transport's direct-call re-entry callback."""
    return _nested_tool_invoker.set(invoker)


def get_nested_tool_invoker() -> Optional[NestedToolInvoker]:
    """Return the active transport's nested direct-call callback, if any."""
    return _nested_tool_invoker.get()


def reset_nested_tool_invoker(token: object) -> None:
    """Restore the previous nested callback after a transport dispatch."""
    _nested_tool_invoker.reset(token)

def set_session_context(
    session_key: Optional[str] = None,
    client_session_id: Optional[str] = None,
    agent_id: Optional[str] = None,
    **extra: Any
) -> object:
    """
    Set session context for the current request.

    Call at SSE/REST dispatch entry point. Returns a token for reset.

    Args:
        session_key: The resolved session key for identity binding
        client_session_id: Raw client session ID from transport
        agent_id: The bound agent ID if known
        **extra: Additional context (e.g., request metadata)

    Returns:
        Token for resetting context (use in finally block)
    """
    ctx = {
        'session_key': session_key or client_session_id,
        'client_session_id': client_session_id,
        'agent_id': agent_id,
        'agent_id_middleware_injected': False,
        **extra
    }
    return _session_context.set(ctx)

def mark_agent_id_middleware_injected(value: bool = True) -> None:
    """Record whether params_step.inject_identity copied agent_id into arguments.

    Stored inside the per-request session context dict so it resets
    automatically with ``reset_session_context``. ``compute_agent_signature``
    reads this flag so middleware-injected ``arguments["agent_id"]`` does not
    masquerade as a caller-supplied explicit identity and defeat the
    ``server_inferred`` UUID suppression guard.
    """
    ctx = _session_context.get()
    if ctx is None:
        return
    _session_context.set({**ctx, 'agent_id_middleware_injected': bool(value)})

def is_agent_id_middleware_injected() -> bool:
    """True when params_step.inject_identity wrote arguments['agent_id']."""
    ctx = _session_context.get()
    return bool(ctx.get('agent_id_middleware_injected')) if ctx else False

def reset_session_context(token: object) -> None:
    """Reset session context using token from set_session_context."""
    _session_context.reset(token)

def get_session_context() -> Dict[str, Any]:
    """Get the current session context dict."""
    return _session_context.get() or {}

def get_context_session_key() -> Optional[str]:
    """
    Get session key from context.

    Returns None if no context is set (caller should use fallback).
    """
    ctx = _session_context.get()
    return ctx.get('session_key') if ctx else None

def get_context_client_session_id() -> Optional[str]:
    """Get raw client_session_id from context."""
    ctx = _session_context.get()
    return ctx.get('client_session_id') if ctx else None

def get_context_agent_id() -> Optional[str]:
    """Get bound agent_id from context if known."""
    ctx = _session_context.get()
    return ctx.get('agent_id') if ctx else None

def update_context_agent_id(agent_id: str) -> None:
    """Update agent_id in context (e.g., after binding).

    Also stamps ``agent_id_resolved`` — this function is the SOLE write path
    identity resolution uses, so the marker separates "a resolver wrote this"
    from "the transport seeded the slot". See
    ``get_context_resolved_agent_id``.
    """
    ctx = _session_context.get()
    if ctx is None:
        return
    # Create a new dict to avoid mutating shared state
    _session_context.set({**ctx, 'agent_id': agent_id, 'agent_id_resolved': True})


def clear_context_agent_id() -> None:
    """Clear any resolved agent_id from the current session context.

    Used when a pre-dispatch gate refuses an inferred binding so response
    signing and audit telemetry never attribute the refusal to the inferred
    agent.
    """
    ctx = _session_context.get()
    if ctx is None:
        return
    _session_context.set({**ctx, 'agent_id': None, 'agent_id_resolved': False})


def get_context_resolved_agent_id() -> Optional[str]:
    """Return the context agent_id ONLY when identity resolution wrote it.

    ``get_context_agent_id`` is appropriate only when the caller already owns
    the context value's provenance. ``set_session_context`` is a general
    request primitive and can carry an asserted value; REST therefore starts
    its identity slot empty and requires ``update_context_agent_id`` to stamp a
    verified binding (#1431). This accessor keeps that condition explicit for
    context-only consumers such as the REST fallback and audit attribution.

    On REST's context-only path, ``update_context_agent_id`` is the accepted
    resolution write path (operator token, sticky binding, session resolve,
    and the identity/onboard handlers funnel through it), so the marker it
    stamps is the difference between an attributed row and a forged one.
    Callers that want the legacy "whatever is in the slot" behaviour keep using
    ``get_context_agent_id``. Full MCP dispatch also carries its verified
    binding directly on ``DispatchContext.bound_agent_id``; this accessor is
    for consumers that have only the request context and must not trust an
    asserted slot value.
    """
    ctx = _session_context.get()
    if not ctx or not ctx.get('agent_id_resolved'):
        return None
    return ctx.get('agent_id')

def get_context_client_hint() -> Optional[str]:
    """
    Get client_hint from context (e.g., 'cursor', 'chatgpt').

    Checks in order:
    1. Session context (set by dispatch_tool from arguments)
    2. Transport-level contextvar (set by ASGI handler from User-Agent)
    """
    # First check session context
    ctx = _session_context.get()
    hint = ctx.get('client_hint') if ctx else None
    if hint:
        return hint

    # Fall back to transport-level contextvar
    return _transport_client_hint.get()

def set_transport_client_hint(hint: str) -> object:
    """
    Set transport-level client hint (call from ASGI handler).

    Returns token for reset.
    """
    return _transport_client_hint.set(hint)

def reset_transport_client_hint(token: object) -> None:
    """Reset transport-level client hint."""
    _transport_client_hint.reset(token)

def set_mcp_session_id(session_id: str) -> object:
    """
    Set MCP session ID from mcp-session-id header (call from ASGI handler).

    Returns token for reset.
    """
    return _mcp_session_id.set(session_id)

def reset_mcp_session_id(token: object) -> None:
    """Reset MCP session ID."""
    _mcp_session_id.reset(token)

def get_mcp_session_id() -> Optional[str]:
    """
    Get MCP session ID from context.

    This is the implicit session identifier from the MCP protocol's
    mcp-session-id header. Use for identity binding when available.
    """
    return _mcp_session_id.get()


def set_session_resolution_source(source: str) -> object:
    """Set session resolution source for current request."""
    return _session_resolution_source.set(source)


def reset_session_resolution_source(token: object) -> None:
    """Reset session resolution source."""
    _session_resolution_source.reset(token)


def get_session_resolution_source() -> Optional[str]:
    """Get session resolution source for current request."""
    return _session_resolution_source.get()


# proof_origin: distinguishes a binding the CALLER proved in this request
# ("caller_asserted") from one the SERVER inferred from a shared transport
# fingerprint / pin / context fallback ("server_inferred"). The strict gate
# keys on this — NOT on mere presence of a resolved binding — so a fingerprint
# fallback to a concurrent same-host sibling can no longer satisfy strict for a
# write. Set alongside session_resolution_source in derive_session_key.
_session_proof_origin: ContextVar[Optional[str]] = ContextVar('session_proof_origin', default=None)


def set_session_proof_origin(origin: Optional[str]) -> object:
    """Set proof origin ('caller_asserted' | 'server_inferred' | None) for this request."""
    return _session_proof_origin.set(origin)


def reset_session_proof_origin(token: object) -> None:
    """Reset proof origin using token from set_session_proof_origin."""
    _session_proof_origin.reset(token)


def get_session_proof_origin() -> Optional[str]:
    """Get proof origin for this request (None if resolution did not run)."""
    return _session_proof_origin.get()


# The agent UUID this request PROVED it owns by a route that does not go
# through session-key derivation: a continuity token bound to that UUID or a
# verified UDS substrate attestation on a direct UUID resume. It gates handing
# out that agent's client_session_id and continuity_token
# (identity/credential_issuance.py).
_credential_proof_uuid: ContextVar[Optional[str]] = ContextVar('credential_proof_uuid', default=None)


def set_credential_proof_uuid(agent_uuid: Optional[str]) -> object:
    return _credential_proof_uuid.set(agent_uuid)


def reset_credential_proof_uuid(token: object) -> None:
    """Reset credential proof UUID using token from set_credential_proof_uuid."""
    _credential_proof_uuid.reset(token)


def get_credential_proof_uuid() -> Optional[str]:
    return _credential_proof_uuid.get()


# The agent UUID proven specifically by a verified continuity token on this
# request. Distinct from _credential_proof_uuid (which credential_issuance's
# note_session_proof also sets for connection-scoped mcp_session_id) so the
# centralized strict gate can distinguish a matching verified continuity token
# from a bare Mcp-Session-Id fallback while preserving session_resolution_source
# for #1351 invalid-token warnings.
_verified_token_proof_uuid: ContextVar[Optional[str]] = ContextVar(
    'verified_token_proof_uuid', default=None
)


def set_verified_token_proof_uuid(agent_uuid: Optional[str]) -> object:
    return _verified_token_proof_uuid.set(agent_uuid)


def reset_verified_token_proof_uuid(token: object) -> None:
    """Reset verified continuity-token proof UUID."""
    _verified_token_proof_uuid.reset(token)


def get_verified_token_proof_uuid() -> Optional[str]:
    return _verified_token_proof_uuid.get()


# Set True when the caller PRESENTED a continuity_token that failed
# verification, regardless of whether the call later succeeded via another
# proof (client_session_id, fingerprint pin, ...). session_resolution_source
# can't carry this: it records the proof that WON, so a valid fallback
# overwrites the invalid-token fact and the caller never learns their token
# is bad until the fallback rotates (the #1319 incident). A dedicated sticky
# flag lets the post-execution warning step (#1351) surface it on every
# successful response. Cleared at resolve_identity entry for per-request
# hygiene (same lifecycle as session_resolution_source).
_continuity_token_invalid: ContextVar[bool] = ContextVar('continuity_token_invalid', default=False)


def mark_continuity_token_invalid() -> object:
    """Record that this request presented a continuity_token that failed verification."""
    return _continuity_token_invalid.set(True)


def clear_continuity_token_invalid() -> object:
    """Clear the invalid-token flag (call at request entry)."""
    return _continuity_token_invalid.set(False)


def reset_continuity_token_invalid(token: object) -> None:
    """Restore the invalid-token flag using token from mark/clear."""
    _continuity_token_invalid.reset(token)


def get_continuity_token_invalid() -> bool:
    """Did this request present a continuity_token that failed verification?"""
    return _continuity_token_invalid.get()


# Set True at every point the transport INJECTS a synthetic client_session_id
# into the arguments (REST: http_api; typed MCP wrapper: wrapper_generator).
# An injected CSID is indistinguishable from a caller-sent one once in
# arguments, so derive_session_key reads this flag to classify
# explicit_client_session_id as caller_asserted vs server_inferred.
_csid_transport_injected: ContextVar[bool] = ContextVar('csid_transport_injected', default=False)


def set_csid_transport_injected(value: bool = True) -> object:
    """Mark that the client_session_id in arguments was transport-injected, not caller-sent."""
    return _csid_transport_injected.set(value)


def reset_csid_transport_injected(token: object) -> None:
    """Restore whether the active request's client session was transport-injected."""
    _csid_transport_injected.reset(token)


def get_csid_transport_injected() -> bool:
    """True if the client_session_id was injected by transport (not caller-proven)."""
    return _csid_transport_injected.get()


# The derive_session_key source behind a client_session_id the REST transport
# put on the call itself (http_routes/tools._inject_http_client_session), or
# None when the caller sent the id. The transport-injected flag above cannot
# carry this: an id derived from a caller-asserted header (X-Session-ID or
# X-Client-Id) is correctly NOT flagged, yet once it sits in the arguments a
# later derivation sees only explicit_client_session_id and can no longer tell
# a process-scoped header from a client-scoped one. The REST pre-onboard read
# gate needs that distinction to judge the header the way /mcp/ does.
_csid_injected_source: ContextVar[Optional[str]] = ContextVar(
    'csid_injected_source', default=None
)


def set_csid_injected_source(source: Optional[str]) -> object:
    """Record which derivation source produced a transport-put client_session_id."""
    return _csid_injected_source.set(source)


def reset_csid_injected_source(token: object) -> None:
    """Restore the previous transport-put session source."""
    _csid_injected_source.reset(token)


def get_csid_injected_source() -> Optional[str]:
    """Derivation source of a transport-put client_session_id; None if caller-sent."""
    return _csid_injected_source.get()


# What identity resolution returned for this call when it bound nothing, as
# identity_bootstrap.unbound_resolution_record shapes it: the refusal or error
# keys, plus whether the caller sent a usable client_session_id and whether a
# presented continuity_token failed. A record without an error key means
# resolution ran and produced nothing usable (or raised). None means no
# resolution ran: a pre_onboard read without proof short-circuits before it.
#
# Written on both transports: by the REST prebind
# (http_routes/access._resolve_http_session_binding), reset at the start of
# every prebind, nested ones included; and by the /mcp/ identity step
# (middleware/identity_step.resolve_identity), reset at the start of every
# dispatch. Read by the REST strict gate (services/http_tool_service), which
# must tell a session miss from a refused or failed resolution because the
# prebind itself returns only "no binding", and by both unbound metrics reads
# (core.unbound_read_cause), so an unbound read and a strict refusal give the
# same recovery for the same resolver result.
_unbound_resolution: ContextVar[Optional[Dict[str, Any]]] = ContextVar(
    'unbound_resolution', default=None
)


def set_unbound_resolution(result: Optional[Dict[str, Any]]) -> object:
    """Record why this call's identity resolution bound nothing (None: none ran)."""
    return _unbound_resolution.set(result)


def reset_unbound_resolution(token: object) -> None:
    """Restore the previous unbound-resolution record."""
    _unbound_resolution.reset(token)


def get_unbound_resolution() -> Optional[Dict[str, Any]]:
    """Why this call's identity resolution bound nothing, or None when none ran."""
    return _unbound_resolution.get()


# Pin scope detail. Set by derive_session_key when an onboard-pin lookup hits,
# distinguishing which candidate form matched (client_model / client / model /
# unscoped). Kept as a side-channel so the load-bearing exact-match comparison
# at handlers.py against `session_resolution_source == "pinned_onboard_session"`
# continues to work unchanged.
_pin_match_scope: ContextVar[Optional[str]] = ContextVar('pin_match_scope', default=None)


def set_pin_match_scope(scope: Optional[str]) -> object:
    """Set pin match scope for current request. Returns token for reset."""
    return _pin_match_scope.set(scope)


def reset_pin_match_scope(token: object) -> None:
    """Reset pin match scope."""
    _pin_match_scope.reset(token)


def get_pin_match_scope() -> Optional[str]:
    """Get pin match scope for current request, or None if no pin matched."""
    return _pin_match_scope.get()


# Candidate key for an onboard pin matched while ``refresh_pin_ttl=False`` so
# an admitted resident-exempt call can renew the pin AFTER the exemption check
# succeeds, while refused calls never extend the pin's sliding TTL.
_deferred_pin_refresh_candidate: ContextVar[Optional[str]] = ContextVar(
    'deferred_pin_refresh_candidate', default=None
)


def set_deferred_pin_refresh_candidate(candidate: Optional[str]) -> object:
    """Record a matched pin candidate whose TTL refresh was deferred."""
    return _deferred_pin_refresh_candidate.set(candidate)


def reset_deferred_pin_refresh_candidate(token: object) -> None:
    """Restore the deferred pin refresh candidate."""
    _deferred_pin_refresh_candidate.reset(token)


def get_deferred_pin_refresh_candidate() -> Optional[str]:
    """Return the deferred pin candidate key, if any."""
    return _deferred_pin_refresh_candidate.get()


# Request-scoped memo of ``(agent_uuid, is_exempt)`` from
# ``identity_bootstrap.resolve_caller_proof_exemption`` so pre-dispatch renewal
# and the final centralized gate always act on ONE exemption decision instead
# of querying the DB twice and risking disagreeing outcomes.
_caller_proof_exemption: ContextVar[Optional[tuple[str, bool]]] = ContextVar(
    'caller_proof_exemption', default=None
)


def set_caller_proof_exemption(decision: Optional[tuple[str, bool]]) -> object:
    """Record the request-scoped caller-proof exemption decision."""
    return _caller_proof_exemption.set(decision)


def reset_caller_proof_exemption(token: object) -> None:
    """Restore the request-scoped caller-proof exemption decision."""
    _caller_proof_exemption.reset(token)


def get_caller_proof_exemption() -> Optional[tuple[str, bool]]:
    """Return the cached ``(agent_uuid, is_exempt)`` decision for this request."""
    return _caller_proof_exemption.get()


# Shadow pin lookup observation. Set by derive_session_key after-hook when a
# non-pin path won despite an IP/UA fingerprint signal being present — answers
# "would the pin have hit if we'd looked it up?" without changing resolution
# order. None on all three keys means no shadow lookup ran.
_shadow_pin_present: ContextVar[Optional[bool]] = ContextVar('shadow_pin_present', default=None)
_shadow_pin_match: ContextVar[Optional[bool]] = ContextVar('shadow_pin_match', default=None)
_shadow_pin_age_seconds: ContextVar[Optional[int]] = ContextVar('shadow_pin_age_seconds', default=None)


def set_shadow_pin_observation(
    *,
    present: Optional[bool],
    match: Optional[bool],
    age_seconds: Optional[int],
) -> None:
    """Record an observation-only shadow pin lookup result."""
    _shadow_pin_present.set(present)
    _shadow_pin_match.set(match)
    _shadow_pin_age_seconds.set(age_seconds)


def get_shadow_pin_observation() -> Dict[str, Optional[Any]]:
    """Get the shadow pin observation as a dict; all-None if not run."""
    return {
        "pin_entry_present": _shadow_pin_present.get(),
        "pin_fingerprint_match": _shadow_pin_match.get(),
        "pin_entry_age_seconds": _shadow_pin_age_seconds.get(),
    }

# Trajectory identity confidence - set during dispatch if verification runs
_trajectory_confidence: ContextVar[Optional[float]] = ContextVar('trajectory_confidence', default=None)

def set_trajectory_confidence(confidence: float) -> object:
    """Set trajectory confidence for current request. Returns token for reset."""
    return _trajectory_confidence.set(confidence)

def reset_trajectory_confidence(token: object) -> None:
    """Reset trajectory confidence."""
    _trajectory_confidence.reset(token)

def get_trajectory_confidence() -> Optional[float]:
    """Get trajectory confidence from context, or None if not set."""
    return _trajectory_confidence.get()

_logged_ua_fingerprints: set = set()
_MAX_LOGGED_UA_FINGERPRINTS = 512


def note_ua_fingerprint(ua_fingerprint: Optional[str], user_agent: Optional[str]) -> None:
    """Record the fingerprint -> raw User-Agent preimage, once per distinct
    hash per process lifetime.

    Session keys carry only md5(UA)[:6], which is one-way: when an unbound
    caller shows up in the logs as e.g. ``127.0.0.1:f304dd:*`` there is
    nothing in the system that says what client that actually is (the
    stage-1 strict-identity burn-in spent a candidate hunt on exactly that
    and gave up with "revisit with a header capture" — this is that
    capture). One INFO line per distinct fingerprint; the set is capped so
    a UA-randomizing caller cannot grow it unbounded.
    """
    if not ua_fingerprint or ua_fingerprint in _logged_ua_fingerprints:
        return
    if len(_logged_ua_fingerprints) >= _MAX_LOGGED_UA_FINGERPRINTS:
        return
    _logged_ua_fingerprints.add(ua_fingerprint)
    import logging
    logging.getLogger(__name__).info(
        "[UA_FINGERPRINT] %s -> %r", ua_fingerprint, user_agent
    )


def detect_client_from_user_agent(user_agent: str) -> Optional[str]:
    """
    Detect client type from User-Agent string.

    Used for auto-generating meaningful structured_id (e.g., "cursor_20251226").

    Claude-family clients are disambiguated: Claude Code CLI, Claude Desktop app,
    and the generic Anthropic-SDK / unknown-Claude bucket all have distinct
    labels. Previously every "claude"-bearing UA was labeled "claude_desktop",
    which mislabeled Claude Code sessions, Python SDK scripts, and anything else
    using the anthropic libraries.

    Args:
        user_agent: HTTP User-Agent header value

    Returns:
        Client hint string or None if not detected
    """
    if not user_agent:
        return None

    ua = user_agent.lower()

    if "cursor" in ua:
        return "cursor"
    # Prefer OpenAI/Codex detection before Claude in mixed/proxy UAs.
    if "codex" in ua or "chatgpt" in ua or "openai" in ua or "gpt" in ua:
        return "chatgpt"
    # Claude Code CLI — check before generic claude fallthrough. Claude Code
    # UAs include the literal "claude-code" slug.
    if "claude-code" in ua or "claudecode" in ua:
        return "claude_code"
    # Claude Desktop — specific match for the desktop app's UA. Historic Anthropic
    # desktop builds have used "claude desktop", "claude-desktop", and the bare
    # "Claude/<version>" format; match the first two explicitly.
    if "claude-desktop" in ua or "claude desktop" in ua:
        return "claude_desktop"
    # Generic Claude / Anthropic fallback. Covers anthropic-python, anthropic-ts,
    # custom MCP clients, and anything else carrying "claude" or "anthropic" in
    # the UA that we can't narrow further. Honest label: we know it's an
    # Anthropic-family client, we don't know which one.
    if "claude" in ua or "anthropic" in ua:
        return "claude"
    if "antigravity" in ua or ua.startswith("agy/"):
        return "antigravity"
    if re.search(r"(?:^|[^a-z0-9])grok[-_]cli(?:[^a-z0-9]|$)", ua):
        return "grok_cli"
    if re.search(r"(?:^|[^a-z0-9])(?:grok|xai)(?:[^a-z0-9]|$)", ua):
        return "grok"
    if "vscode" in ua or "visual studio code" in ua:
        return "vscode"

    return None
