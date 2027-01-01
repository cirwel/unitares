"""Step 1: Resolve Session Identity."""

import asyncio
import time as _time
from dataclasses import dataclass
from typing import Any, Dict, Optional

from src.logging_utils import get_logger
from src.tool_call_sets import call_set

logger = get_logger(__name__)

# =============================================================================
# STICKY TRANSPORT BINDING CACHE
# =============================================================================
# Once identity resolves on the first tool call from a transport fingerprint,
# reuse it for all subsequent calls. This prevents identity fragmentation
# caused by derive_session_key() producing different keys for different tools
# when using the IP:UA fingerprint path.

_TRANSPORT_CACHE_TTL = 7200  # 2 hours
_TRANSPORT_CACHE_MAX = 10_000


@dataclass
class TransportBinding:
    """Cached identity binding for a transport fingerprint.

    `source` is load-provenance — where this in-memory binding came from
    (e.g. "redis", "postgres", "agent_uuid_passthrough", "warmup",
    "post_handler:<tool>"). It is NOT the original proof tier.

    `original_session_source` is the proof source at mint time — the value
    that fed `_compute_identity_assurance` when this binding was first
    created. On cache hits, downstream code reads this field via the
    `sticky_cache:<original>` marker so tier-decay (strong→medium,
    medium→weak, weak→weak) can be applied honestly. Default "unknown"
    flows from pre-S3 Redis entries and decays as weak.
    """
    agent_uuid: str
    session_key: str
    bound_at: float  # monotonic timestamp
    source: str
    original_session_source: str = "unknown"


_transport_identity_cache: Dict[str, TransportBinding] = {}

_MIDDLEWARE_IDENTITY_ARG_KEYS = (
    "_middleware_identity_session_key",
    "_middleware_identity_result",
    "_core_agent_row_status",
)

# Identity-lifecycle tools are `pre_onboard` but are NOT pure reads — they
# establish/inspect identity and own their own resolution downstream. The
# pre_onboard read short-circuit (#945 §1) must skip these so onboard/identity
# still receive the dispatch-threaded resolution they rely on.
_IDENTITY_LIFECYCLE_TOOLS = frozenset({"identity", "onboard", "bind_session"})

# Operator/admin surfaces eligible for /mcp/ X-Unitares-Operator identity
# binding when no explicit per-process session proof is present. Agent-authored
# writes and self-service calls (process_agent_update, leave_note, knowledge,
# outcome_event, record_progress_pulse, mark_response_complete, agent(update),
# agent(release_presence), export, dialectic debate moves, self_recovery,
# delegate_inference, consult, etc.) are excluded so an MCP client carrying
# X-Unitares-Operator never silently reattributes an agent's own work (or
# overrides an exempt resident's sticky binding) onto the operator UUID.
_MCP_OPERATOR_IDENTITY_CALLS = call_set(
    "identity_step.mcp_operator_identity",
    tools=(
        "admin",
        "archive_old_test_agents",
        "archive_orphan_agents",
        "calibration",
        "config",
        "dashboard",
        "get_thresholds",
        "get_workspace_health",
        "list_process_bindings",
        "observe",
        "operator_resume_agent",
        "set_thresholds",
    ),
    actions=(
        ("agent", "archive"),
        ("agent", "delete"),
        ("agent", "resume"),
        ("dialectic", "reassign"),
        ("dialectic", "reconcile_effect"),
    ),
)


def _is_mcp_operator_identity_call(
    canonical_name: str, name: str, arguments: Optional[Dict[str, Any]]
) -> bool:
    """True when every unwrapped ``kwargs`` view targets an operator/admin
    surface on /mcp/.

    Checking every unwrapped view prevents a wrapped self-service action (e.g.
    ``agent(action='archive', kwargs={'action': 'update'})``) from entering
    the operator binding path.
    """
    if canonical_name in _MCP_OPERATOR_IDENTITY_CALLS.tools:
        return True
    from .params_step import unwrapped_views

    views = unwrapped_views(arguments) if isinstance(arguments, dict) else [arguments or {}]
    if not views:
        return False
    for view in views:
        if not _MCP_OPERATOR_IDENTITY_CALLS.matches(name, view):
            return False
    return True

def _hard_resume_refusal_response(
    tool_name: str,
    identity_result: Dict[str, Any],
) -> Any:
    """Return an identity-neutral response for a terminal resolver refusal."""
    from src.mcp_handlers.identity_bootstrap import (
        hard_resume_refusal_options,
        strict_identity_refusal_payload,
    )
    from src.mcp_handlers.response_base import success_response

    resolve_error = identity_result.get("error") or "resume_failed"
    # The hint (the resolver's own message) and the substrate resident's UDS
    # options are single-sourced with the REST gate's refusal for the same
    # resolver result (identity_bootstrap.unbound_call_refusal).
    payload_options: Dict[str, Any] = hard_resume_refusal_options(identity_result)

    return success_response(
        strict_identity_refusal_payload(
            tool_name,
            surface_context={
                "transport_surface": "mcp_dispatch",
                "lifecycle_automation": "not_confirmed",
                "resume_rejected_reason": resolve_error,
                "hard_refusal": True,
                "handler_invoked": False,
                "enforced_independent_of_rollout": True,
                "note": (
                    "Identity resolution returned a terminal refusal; dispatch "
                    "stopped before context binding or tool execution."
                ),
            },
            **payload_options,
        )
    )


def _clear_middleware_identity(arguments: Optional[Dict[str, Any]]) -> None:
    """Remove caller-provided internal identity handoff fields."""
    if arguments is None:
        return
    for key in _MIDDLEWARE_IDENTITY_ARG_KEYS:
        arguments.pop(key, None)


def _attach_middleware_identity(
    arguments: Dict[str, Any],
    *,
    session_key: Optional[str],
    identity_result: Optional[dict],
) -> None:
    """Thread dispatch-time identity resolution to handlers/auth."""
    _clear_middleware_identity(arguments)
    if arguments is None or identity_result is None:
        return
    arguments["_middleware_identity_session_key"] = session_key
    arguments["_middleware_identity_result"] = dict(identity_result)


def _transport_cache_key(signals) -> Optional[str]:
    """Compute sticky cache key from transport signals.

    Uses IP:UA fingerprint as the stable anchor, combined with MCP session ID
    when available. This prevents multiple MCP sessions from the same host
    (e.g. parallel Claude Code processes) from collapsing onto one identity.

    Returns None for explicit session/client headers (x_session_id, x_client_id)
    and shared OAuth application principals (oauth_client_id), where a
    fingerprint sticky cache must not collapse distinct callers.
    """
    if not signals:
        return None
    # Explicit session/client headers or shared OAuth principals — never sticky-cached
    if signals.x_session_id or signals.x_client_id or signals.oauth_client_id:
        return None
    if not signals.ip_ua_fingerprint:
        return None
    # Include mcp_session_id in the key when present so parallel MCP sessions
    # from the same IP:UA (e.g. multiple Claude Code processes on localhost)
    # each get their own cached identity instead of converging to one UUID.
    if signals.mcp_session_id:
        return f"sticky:{signals.ip_ua_fingerprint}:{signals.mcp_session_id}"
    # MCP transport without mcp_session_id is NEVER cached: two MCP processes on
    # the same host share IP:UA, so a fingerprint-only key would cross-bind their
    # identities (e.g. cron-launched Vigil siphoning a Hermes/Claude session into
    # its UUID). Force fresh identity resolution instead — the agent's onboard
    # call will mint or recover correctly.
    if signals.transport == "mcp":
        return None
    # Fingerprint-only for REST/SSE/stdio callers — these transports don't carry
    # an mcp-session-id header and would otherwise lose all caching.
    return f"sticky:{signals.ip_ua_fingerprint}"


def transport_cache_key(signals) -> Optional[str]:
    """Public accessor computing the sticky transport cache key from signals."""
    return _transport_cache_key(signals)


def update_transport_binding(
    key: str,
    agent_uuid: str,
    session_key: str,
    source: str,
    *,
    original_session_source: str = "unknown",
) -> None:
    """Set or update a sticky transport binding (in-memory + Redis).

    `original_session_source` should be the proof source at mint time
    (the value the tier mapper would consume — e.g. "x_session_id",
    "agent_uuid_direct"). Callers updating an existing binding without a
    fresh proof should leave it at the default; S3 cache-hit decay treats
    "unknown" as weak.
    """
    _transport_identity_cache[key] = TransportBinding(
        agent_uuid=agent_uuid,
        session_key=session_key,
        bound_at=_time.monotonic(),
        source=source,
        original_session_source=original_session_source,
    )
    _evict_stale_entries()
    # Persist to Redis so bindings survive server restarts
    _persist_binding_to_redis(key, agent_uuid, session_key, source, original_session_source)


def populate_transport_binding_from_recovery(
    key: str,
    agent_uuid: str,
    session_key: str,
    source: str,
    *,
    original_session_source: str = "unknown",
) -> None:
    """Populate the in-memory cache without triggering a Redis write-back.

    Used by startup warmup to hydrate from Redis without creating a loop where
    recovered entries get re-written to Redis on every boot.
    """
    _transport_identity_cache[key] = TransportBinding(
        agent_uuid=agent_uuid,
        session_key=session_key,
        bound_at=_time.monotonic(),
        source=source,
        original_session_source=original_session_source,
    )
    _evict_stale_entries()


def _persist_binding_to_redis(
    key: str,
    agent_uuid: str,
    session_key: str,
    source: str,
    original_session_source: str,
) -> None:
    """Best-effort fire-and-forget write of transport binding to Redis."""
    try:
        asyncio.get_running_loop()  # raises RuntimeError if no loop
        from src.background_tasks import create_tracked_task
        create_tracked_task(
            _persist_binding_to_redis_async(
                key, agent_uuid, session_key, source, original_session_source
            ),
            name="redis_persist_binding",
        )
    except RuntimeError:
        pass  # No event loop — skip Redis persist


async def _persist_binding_to_redis_async(
    key: str,
    agent_uuid: str,
    session_key: str,
    source: str,
    original_session_source: str,
) -> None:
    """Write transport binding to Redis."""
    try:
        from src.cache.redis_client import get_redis
        import json
        redis = await get_redis()
        if not redis:
            return
        redis_key = f"transport_binding:{key}"
        await redis.setex(redis_key, _TRANSPORT_CACHE_TTL, json.dumps({
            "agent_uuid": agent_uuid,
            "session_key": session_key,
            "source": source,
            "original_session_source": original_session_source,
        }))
    except Exception as e:
        logger.debug(f"[STICKY] Redis persist failed: {e}")


# Budget for in-band Redis recovery from the dispatch path. Short by design:
# the anyio-asyncio deadlock (see CLAUDE.md "Known Issue") can stall awaits
# indefinitely, so we degrade to a cold miss rather than hang the pipeline.
_REDIS_RECOVERY_TIMEOUT = 0.5


async def _lookup_core_agent_row_status(agent_uuid: str, source: str) -> Optional[str]:
    """Best-effort bounded lookup of the persisted lifecycle status."""
    try:
        from ..identity.handlers import get_agent_status
        return await asyncio.wait_for(
            get_agent_status(agent_uuid),
            timeout=_REDIS_RECOVERY_TIMEOUT,
        )
    except asyncio.TimeoutError:
        logger.warning(
            "[%s] core agent row status lookup timed out after %.3fs for %s...",
            source,
            _REDIS_RECOVERY_TIMEOUT,
            agent_uuid[:8],
        )
    except Exception as e:
        logger.debug(f"[{source}] core agent row status lookup failed: {e}")
    return None


async def _load_binding_from_redis(key: str) -> Optional[TransportBinding]:
    """Try to recover a transport binding from Redis after restart.

    Guarded by asyncio.wait_for: on timeout (typically the anyio-asyncio
    deadlock) we return None so the caller resolves identity fresh instead of
    blocking every subsequent MCP tool call.
    """
    try:
        return await asyncio.wait_for(
            _load_binding_from_redis_inner(key),
            timeout=_REDIS_RECOVERY_TIMEOUT,
        )
    except asyncio.TimeoutError:
        logger.warning(
            f"[STICKY] Redis recovery timed out after {_REDIS_RECOVERY_TIMEOUT}s "
            f"for {key} — falling back to cold path"
        )
        return None
    except Exception as e:
        logger.debug(f"[STICKY] Redis recovery failed: {e}")
        return None


async def _load_binding_from_redis_inner(key: str) -> Optional[TransportBinding]:
    from src.cache.redis_client import get_redis
    import json
    redis = await get_redis()
    if not redis:
        return None
    data = await redis.get(f"transport_binding:{key}")
    if not data:
        return None
    parsed = json.loads(data)
    binding = TransportBinding(
        agent_uuid=parsed["agent_uuid"],
        session_key=parsed["session_key"],
        bound_at=_time.monotonic(),  # Treat as fresh since Redis TTL handles expiry
        source=parsed.get("source", "redis_recovery"),
        # Pre-S3 Redis entries lack this field; default decays as weak.
        original_session_source=parsed.get("original_session_source", "unknown"),
    )
    # Warm the in-memory cache
    _transport_identity_cache[key] = binding
    logger.debug("[STICKY] Redis transport-binding recovery succeeded")
    return binding


def invalidate_transport_binding(key: str) -> None:
    """Remove a sticky transport binding (e.g. on force_new)."""
    _transport_identity_cache.pop(key, None)
    try:
        asyncio.get_running_loop()
        from src.background_tasks import create_tracked_task
        create_tracked_task(_invalidate_binding_redis_async(key), name="redis_invalidate_binding")
    except RuntimeError:
        pass


async def _invalidate_binding_redis_async(key: str) -> None:
    try:
        from src.cache.redis_client import get_redis
        redis = await get_redis()
        if redis:
            await redis.delete(f"transport_binding:{key}")
    except Exception:
        pass


@dataclass
class StickyConsult:
    """Result of `consult_sticky_binding` — the single-sourced sticky-cache
    consult shared by the MCP dispatch middleware (`resolve_identity`) and
    the REST prebind path (`http_api._resolve_http_bound_agent`).

    `transport_key` is the raw cache key for the signals (None when the
    transport is uncacheable). `cacheable` is True only when the consult
    guard passed — no force_new / client_session_id / continuity_token /
    explicit UUID on the request — i.e. when a caller that resolves
    identity afterwards may write the result back under `transport_key`.
    The REST path writes back only when `cacheable`; the middleware
    deliberately writes back on the raw key even for proof-carrying
    requests (e.g. PATH 0 agent_uuid passthrough).
    """
    transport_key: Optional[str]
    binding: Optional[TransportBinding]
    cacheable: bool


async def consult_sticky_binding(
    signals,
    arguments: Optional[Dict[str, Any]],
    *,
    has_explicit_uuid: bool = False,
    redis_recovery: bool = True,
) -> StickyConsult:
    """Consult the sticky transport-binding cache (MCP middleware + REST).

    Single-sources the consult guard, the TTL check, and (optionally) the
    Redis restart-recovery fallback so the two transports cannot drift —
    the REST copy of this logic had already diverged silently (no Redis
    recovery, no explicit-UUID guard) before consolidation.
    `redis_recovery=False` preserves the REST path's historical behavior:
    it only ever consulted the in-memory cache, never Redis after a
    restart. The divergence is now an explicit parameter instead of a
    drifting copy.
    """
    from ..support.coerce import coerce_bool

    transport_key = _transport_cache_key(signals)
    args = arguments if isinstance(arguments, dict) else {}
    cacheable = bool(
        transport_key
        and not coerce_bool(args.get("force_new"), default=False)
        and not args.get("client_session_id")
        and not args.get("continuity_token")
        and not has_explicit_uuid
    )
    if not cacheable:
        return StickyConsult(transport_key, None, False)
    cached = _transport_identity_cache.get(transport_key)
    if not cached and redis_recovery:
        cached = await _load_binding_from_redis(transport_key)
    if cached and (_time.monotonic() - cached.bound_at) < _TRANSPORT_CACHE_TTL:
        return StickyConsult(transport_key, cached, True)
    return StickyConsult(transport_key, None, True)


def sticky_resolution_source(binding: TransportBinding) -> str:
    """The S3 cache-hit envelope ``sticky_cache:<original>``, single-sourced.

    Both transports must emit the identical envelope so
    `_compute_identity_assurance` applies the same decay-by-one against the
    original proof tier regardless of which surface served the hit.
    """
    return f"sticky_cache:{binding.original_session_source}"


def _evict_stale_entries() -> None:
    """Lazy TTL eviction + max size enforcement."""
    now = _time.monotonic()
    # TTL eviction
    stale = [k for k, v in _transport_identity_cache.items()
             if (now - v.bound_at) > _TRANSPORT_CACHE_TTL]
    for k in stale:
        del _transport_identity_cache[k]
    # Max size eviction (oldest first)
    if len(_transport_identity_cache) > _TRANSPORT_CACHE_MAX:
        sorted_keys = sorted(_transport_identity_cache, key=lambda k: _transport_identity_cache[k].bound_at)
        for k in sorted_keys[:len(_transport_identity_cache) - _TRANSPORT_CACHE_MAX]:
            del _transport_identity_cache[k]


async def _maybe_recover_via_x_agent_id(
    identity_result: Dict[str, Any],
    x_agent_id_header: Optional[str],
    session_key: str,
    *,
    signals: Any = None,
    token_agent_uuid: Optional[str] = None,
) -> Optional[str]:
    """PATH 2.75: rebind a freshly-created session to an existing UUID supplied
    via the ``X-Agent-Id`` header (reconnection when the session key changed,
    e.g. a Pi restart), UNLESS that UUID is substrate-anchored arriving over
    HTTP.

    #802 parity (council 2026-06-24): PATH 2.75 was the one sibling resume path
    missing the ``_substrate_http_reject`` gate that PATH 1 (cache/prefix) and
    PATH 2 (PG session) already enforce. A copyable ``X-Agent-Id`` header bearing
    a substrate resident's UUID must not rebind the session to it over HTTP —
    only a UDS peer (kernel-attested, ``peer_pid`` present) may recover a
    substrate UUID. The gate is self-scoping: non-substrate UUIDs and UDS callers
    pass through untouched, so legitimate Pi/Lumen reconnection over UDS is
    unaffected; only the same-host copyable-header exfiltration path is denied.

    The header names an agent; it proves nothing about the caller. A rebind
    also needs proof of ownership: a verified continuity token for the named
    agent (``token_agent_uuid``), or a UDS peer whose substrate attestation for
    that agent is accepted (``verify_substrate_at_resume``, the check the
    identity handler runs). A UDS peer alone is not proof: an agent with no
    substrate claim, or a peer the attestation rejects, still needs the token.
    Without proof the freshly-created identity stays and no binding is cached,
    since a cached binding would later resolve as the caller's own session.

    Mutates ``identity_result`` in place on a successful rebind and returns the
    (possibly rebound) bound agent UUID. On refusal or any error it leaves the
    freshly-created identity in place — the safe denial — and never raises.
    """
    bound_agent_id = identity_result.get("agent_uuid")
    if not (identity_result.get("created") and x_agent_id_header):
        return bound_agent_id
    is_uuid = len(x_agent_id_header) == 36 and x_agent_id_header.count("-") == 4
    if not is_uuid:
        return bound_agent_id
    _peer_pid = getattr(signals, "peer_pid", None) if signals else None
    _uds_peer = (
        getattr(signals, "transport", None) == "uds" and isinstance(_peer_pid, int)
    ) if signals else False
    _token_proof = bool(token_agent_uuid) and token_agent_uuid == x_agent_id_header
    if not (_uds_peer or _token_proof):
        logger.warning(
            "[DISPATCH] X-Agent-Id recovery refused: the header carries no proof "
            "of ownership (no matching continuity token, no UDS peer); keeping "
            "the freshly-created identity."
        )
        return bound_agent_id
    try:
        from ..identity.handlers import agent_exists_in_postgres, cache_session
        if not await agent_exists_in_postgres(x_agent_id_header):
            return bound_agent_id
        if not _token_proof:
            # UDS peer without a token: only an accepted substrate attestation
            # for the named agent proves ownership. None means the agent has
            # no substrate claim (or the lookup failed), so there is no proof.
            from src.substrate.handler_gate import verify_substrate_at_resume
            _attestation = await verify_substrate_at_resume(x_agent_id_header, _peer_pid)
            if _attestation is None or not _attestation.accepted:
                logger.warning(
                    "[DISPATCH] X-Agent-Id recovery refused: UDS peer without a "
                    "matching continuity token and no accepted substrate "
                    "attestation; keeping the freshly-created identity."
                )
                return bound_agent_id
        # Substrate-over-HTTP gate — same one PATH 1/2 apply.
        from ..identity.resolution import substrate_http_reject
        if await substrate_http_reject(
            x_agent_id_header, source="path2_75_x_agent_id_recovery"
        ) is not None:
            # Do not log the header-derived UUID (CodeQL: clear-text logging of
            # header data). The refused substrate UUID is already recorded by
            # _substrate_http_reject's own [SUBSTRATE_HTTP_REJECT] warning.
            logger.warning(
                "[DISPATCH] X-Agent-Id recovery refused: a substrate-anchored "
                "UUID may not be recovered over HTTP; keeping the freshly-created "
                "identity (resident must connect via UNITARES_UDS_SOCKET)."
            )
            return bound_agent_id
        logger.info(
            "[DISPATCH] X-Agent-Id recovery: rebinding the freshly-created "
            "session to the existing agent named in the X-Agent-Id header."
        )
        identity_result["agent_uuid"] = x_agent_id_header
        identity_result["created"] = False
        identity_result["persisted"] = True
        identity_result["source"] = "x_agent_id_recovery"
        # Ownership was proven via verified continuity token or accepted UDS
        # substrate attestation; upgrade proof_origin so downstream strict
        # gates recognize caller proof even if the initial session key was
        # server-inferred.
        try:
            from ..context import (
                set_credential_proof_uuid,
                set_session_proof_origin,
                set_session_resolution_source,
            )
            set_session_proof_origin("caller_asserted")
            set_credential_proof_uuid(x_agent_id_header)
            set_session_resolution_source(
                "continuity_token" if _token_proof else "agent_uuid_direct"
            )
        except Exception:
            pass
        # Cache this session → UUID binding for future requests (never bare oauth:* in strict mode)
        from ..identity.session import oauth_bare_key_disallowed
        if not oauth_bare_key_disallowed(session_key):
            await cache_session(session_key, x_agent_id_header)
        return x_agent_id_header
    except Exception as e:
        logger.debug(f"[DISPATCH] X-Agent-Id recovery failed: {e}")
        return bound_agent_id


def _anchor_resolved_identity(
    signals,
    agent_uuid: str,
    session_key: str,
    *,
    client_session_id: Optional[str] = None,
    client_hint: Optional[str] = None,
    model_type: Optional[str] = None,
) -> None:
    """Schedule a fingerprint -> identity anchor write. Never raises, never awaits.

    Called at the tail of a SUCCESSFUL resume so a later session-key rotation
    (pin expiry, transport restart) has something to recover from instead of
    minting. See `identity/session.py::set_identity_anchor` for why the anchor
    exists alongside the shorter-lived onboard pin.

    Fire-and-forget for the same reason `_persist_binding_to_redis` is: this
    runs on EVERY resumed dispatch, and up to three Redis round-trips on the
    request path is a latency tax the anyio-asyncio coupling amplifies (see
    CLAUDE.md "Substrate Tax"). Nothing in this request reads the anchor back —
    it is only ever consulted by a LATER call's pre-mint ladder.
    """
    fingerprint = getattr(signals, "ip_ua_fingerprint", None) if signals else None
    if not fingerprint:
        return
    try:
        from ..identity.session import (
            extract_base_fingerprint,
            set_identity_anchor,
        )
        base_fp = extract_base_fingerprint(fingerprint)
        if not base_fp:
            return
        asyncio.get_running_loop()  # raises RuntimeError if no loop
        from src.background_tasks import create_tracked_task
        create_tracked_task(
            set_identity_anchor(
                base_fp,
                agent_uuid,
                session_key,
                client_session_id=client_session_id,
                client_hint=client_hint or getattr(signals, "client_hint", None),
                model_type=model_type,
                user_agent=getattr(signals, "user_agent", None),
            ),
            name="identity_anchor_write",
        )
    except Exception as e:
        logger.debug(f"[IDENTITY_ANCHOR] anchor write skipped: {e}")


async def resolve_identity(name: str, arguments: Dict[str, Any], ctx) -> Any:
    """Extract session identity, resolve onboard pin, bind agent."""
    _clear_middleware_identity(arguments)

    # Per-request hygiene for the sticky invalid-token flag (#1351): the
    # contextvar default only covers a fresh context; a long-lived dispatch
    # task must not leak one request's invalid-token fact into the next.
    from ..context import clear_continuity_token_invalid, set_unbound_resolution
    clear_continuity_token_invalid()
    # Same hygiene for why resolution bound nothing: the unbound metrics read
    # keys its recovery on it (core.unbound_read_cause).
    set_unbound_resolution(None)
    # And for credential proof (identity/credential_issuance.py): proof is for
    # one request. A reused dispatch task must not carry an earlier call's
    # proof of an agent into a later call that only infers it. The proof
    # origin is cleared with it; this request's derivation stamps it again.
    from ..context import (
        set_caller_proof_exemption,
        set_credential_proof_uuid,
        set_deferred_pin_refresh_candidate,
        set_session_proof_origin,
        set_verified_token_proof_uuid,
    )
    set_credential_proof_uuid(None)
    set_verified_token_proof_uuid(None)
    set_session_proof_origin(None)
    set_deferred_pin_refresh_candidate(None)
    set_caller_proof_exemption(None)

    # Unified session key derivation via SessionSignals + derive_session_key()
    from ..context import get_session_signals
    from ..identity.handlers import derive_session_key

    from ..support.coerce import coerce_bool

    signals = get_session_signals()
    client_session_id = arguments.get("client_session_id")
    force_new = coerce_bool(arguments.get("force_new"), default=False)
    continuity_token = arguments.get("continuity_token")
    try:
        from ..tool_stability import resolve_tool_alias
        canonical_name, _alias_info = resolve_tool_alias(name)
    except Exception:
        canonical_name = name
    # Judge the call by the name the caller INVOKED, as the REST gate does.
    # This step runs before resolve_alias, so an alias's inject_action is not
    # in `arguments` yet; the resolver supplies it only from the alias name.
    # Handing it canonical_name drops the action and falls back to the
    # router's default_action — search_shared_memory was judged as a knowledge
    # write and request_review as a dialectic read.
    from src.mcp_handlers.decorators import get_call_identity_requirement
    call_identity_requirement = get_call_identity_requirement(name, arguments)

    # A pre_onboard read other than the identity-lifecycle tools. It is
    # answered only on proof the caller sent in this request (#945 §1 below).
    is_pre_onboard_read = (
        call_identity_requirement == "pre_onboard"
        and canonical_name not in _IDENTITY_LIFECYCLE_TOOLS
    )

    from src.mcp_handlers.identity_bootstrap import (
        centralized_inferred_gate_policy,
        is_strict_identity_required,
        is_unproven_for_centralized_gate,
        resolve_caller_proof_exemption,
    )
    _centralized_policy = (
        centralized_inferred_gate_policy(name, arguments)
        if is_strict_identity_required()
        else None
    )

    # --- Operator-token identity parity on /mcp/ ---
    # Mirrors REST's _resolve_http_operator strictly for operator/admin
    # surfaces (`_MCP_OPERATOR_IDENTITY_CALLS` under `reject_no_exempt`).
    # Skips pre_onboard reads (including outer `use_tool` so nested identity
    # arguments forward cleanly), handler_owned check-ins/notes,
    # resident-routine (`reject`) tools, and agent-authored calls
    # (`outcome_event`, `dialectic(request)`, `self_recovery`, etc.) so an MCP
    # client carrying X-Unitares-Operator never silently reattributes an
    # agent's own work or overrides an exempt resident's sticky binding onto
    # the operator UUID. Counts X-Session-ID as explicit proof only when
    # Mcp-Session-Id will not outrank it in derive_session_key. Deliberately
    # skips sticky cache and fingerprint anchor writes so operator identity
    # never leaks onto shared connections.
    _operator_token = (
        getattr(signals, "unitares_operator_token", None) if signals else None
    )
    _x_session_id_wins = bool(
        signals
        and getattr(signals, "x_session_id", None)
        and not getattr(signals, "mcp_session_id", None)
    )
    _has_explicit_session_proof = bool(
        client_session_id
        or continuity_token
        or (arguments and arguments.get("agent_uuid"))
        or _x_session_id_wins
    )
    if (
        _operator_token
        and not is_pre_onboard_read
        and _centralized_policy == "reject_no_exempt"
        and _is_mcp_operator_identity_call(canonical_name, name, arguments)
        and not force_new
        and not _has_explicit_session_proof
        and canonical_name not in _IDENTITY_LIFECYCLE_TOOLS
    ):
        from ..identity.operator import resolve_operator_identity

        try:
            _operator_identity = await resolve_operator_identity(signals)
        except Exception as _op_exc:
            logger.warning("[OPERATOR-MCP] identity resolution failed: %s", _op_exc)
            _operator_identity = None
        if _operator_identity:
            _op_uuid = _operator_identity["agent_uuid"]
            _op_session_key = _operator_identity["session_key"]
            from ..context import (
                set_session_context,
                set_session_proof_origin,
                set_session_resolution_source,
                update_context_agent_id,
            )

            set_session_resolution_source("operator_token")
            set_session_proof_origin("caller_asserted")
            client_hint = arguments.get("client_hint") if arguments else None
            _op_result = {
                "agent_uuid": _op_uuid,
                "source": "operator_token",
                "core_agent_row_status": "active",
            }
            context_token = set_session_context(
                session_key=_op_session_key,
                client_session_id=client_session_id,
                agent_id=_op_uuid,
                client_hint=client_hint,
                identity_result=_op_result,
            )
            update_context_agent_id(_op_uuid)
            ctx.session_key = _op_session_key
            ctx.client_session_id = client_session_id
            ctx.bound_agent_id = _op_uuid
            ctx.context_token = context_token
            ctx.client_hint = client_hint
            ctx.identity_result = _op_result
            ctx._transport_key = None
            _attach_middleware_identity(
                arguments,
                session_key=_op_session_key,
                identity_result=_op_result,
            )
            return name, arguments, ctx

    _direct_uuid = arguments.get("agent_uuid") if arguments else None
    # Self-resolving fresh-mint lifecycle calls without an explicit credential
    # (start_session/onboard with force_new or parent_agent_id, or identity with
    # force_new) do not consume a middleware resume. Skipping sticky-cache
    # lookup and pre-resolution avoids sliding TTLs on stale transport/oauth
    # bindings and avoids re-populating the sticky cache that force_new just
    # invalidated (while keeping forged client_session_id validation on
    # force_new, header-bound onboard(resume=false) proof, identity(resume=false)
    # schema reads, and bind_session parity intact).
    _is_path0_passthrough = bool(_direct_uuid and name in ("identity", "onboard"))
    _skip_lifecycle_preresolve = (
        not _is_path0_passthrough
        and not client_session_id
        and not continuity_token
        and canonical_name in _IDENTITY_LIFECYCLE_TOOLS
        and canonical_name != "bind_session"
        and (
            force_new
            or (
                canonical_name == "onboard"
                and bool(arguments.get("parent_agent_id"))
            )
        )
    )

    # --- Sticky transport binding: early return if cached ---
    # Never for a pre_onboard read or a fresh-mint lifecycle call. A sticky
    # binding is the server's inference: its key is the IP:UA fingerprint plus,
    # on /mcp/, a client-sent Mcp-Session-Id, which Claude Code subagents share
    # with their parent connection (over UDS it is the bare fingerprint).
    if is_pre_onboard_read or _skip_lifecycle_preresolve:
        consult = StickyConsult(_transport_cache_key(signals), None, False)
    else:
        consult = await consult_sticky_binding(
            signals,
            arguments,
            has_explicit_uuid=bool(arguments and arguments.get("agent_uuid")),
        )
    transport_key = consult.transport_key
    ctx._transport_key = transport_key

    # A cached binding with no agent_uuid attributes nothing. Taking the early
    # return below with it would bind None and run the handler unbound, which
    # under STRICT_IDENTITY_REQUIRED is the same fail-open the resolver-exception
    # branch further down closes. Treat it as a cache miss so normal, strict-aware
    # resolution decides; a successful resolution re-populates the cache entry.
    if consult.binding is not None and not consult.binding.agent_uuid:
        logger.warning(
            "[STICKY] ignoring a cached transport binding with no agent_uuid "
            "(source=%s); resolving normally",
            consult.binding.source,
        )
    elif consult.binding is not None:
        cached = consult.binding
        logger.debug(
            "[STICKY] Cache hit for transport binding (source=%s)",
            cached.source,
        )
        core_status = await _lookup_core_agent_row_status(
            cached.agent_uuid,
            "STICKY",
        )
        # Reuse cached binding — set context and return early.
        # S3: mark session_resolution_source with the cache-hit envelope
        # `sticky_cache:<original>` so the tier mapper can apply
        # decay-by-one (strong→medium, medium→weak, weak→weak) against
        # the original proof, instead of treating every cache hit as
        # uniformly weak. See `_compute_identity_assurance`.
        from ..context import (
            set_session_context,
            set_session_resolution_source,
            set_session_proof_origin,
            update_context_agent_id,
        )
        set_session_resolution_source(sticky_resolution_source(cached))
        # Sticky-cache hit = fingerprint/connection reuse with no per-call
        # proof (including shared Mcp-Session-Id connections where subagents
        # ride the parent's connection). Stamp server_inferred so strict gates
        # always refuse proofless sticky hits unless explicitly exempt. Mirror
        # of the REST sticky path in http_routes/access._consult_http_sticky_binding.
        set_session_proof_origin("server_inferred")
        client_hint = arguments.get("client_hint") if arguments else None
        identity_result = {
            "agent_uuid": cached.agent_uuid,
            "source": "sticky_cache",
            "original_session_source": cached.original_session_source,
            "core_agent_row_status": core_status,
        }
        context_token = set_session_context(
            session_key=cached.session_key,
            client_session_id=client_session_id,
            agent_id=cached.agent_uuid,
            client_hint=client_hint,
            identity_result=identity_result,
        )
        update_context_agent_id(cached.agent_uuid)
        ctx.session_key = cached.session_key
        ctx.client_session_id = client_session_id
        ctx.bound_agent_id = cached.agent_uuid
        ctx.context_token = context_token
        ctx.client_hint = client_hint
        ctx.identity_result = identity_result
        _attach_middleware_identity(
            arguments,
            session_key=cached.session_key,
            identity_result=identity_result,
        )
        return name, arguments, ctx

    # Invalidate cache on force_new or fresh-mint lifecycle bypass
    if (force_new or _skip_lifecycle_preresolve) and transport_key:
        invalidate_transport_binding(transport_key)

    if _skip_lifecycle_preresolve:
        from ..context import set_session_context
        # Derive the transport session key with stamp=False so the post-handler
        # sticky-binding writeback records the same transport key (e.g. mcp:M)
        # that a follow-up bare identity()/start_session() derives, without
        # mutating provenance contextvars, sliding pin TTLs, or resuming a prior
        # identity through resolve_session_identity.
        _transport_session_key = (
            client_session_id
            or await derive_session_key(signals, arguments, stamp=False)
        )
        client_hint = arguments.get("client_hint") if arguments else None
        context_token = set_session_context(
            session_key=_transport_session_key,
            client_session_id=client_session_id,
            agent_id=None,
            client_hint=client_hint,
            identity_result=None,
        )
        ctx.session_key = _transport_session_key
        ctx.client_session_id = client_session_id
        ctx.bound_agent_id = None
        ctx.context_token = context_token
        ctx.client_hint = client_hint
        ctx.identity_result = None
        ctx._transport_key = transport_key
        _attach_middleware_identity(
            arguments,
            session_key=_transport_session_key,
            identity_result=None,
        )
        return name, arguments, ctx

    if _centralized_policy is not None:
        session_key = await derive_session_key(
            signals, arguments, refresh_pin_ttl=False
        )
    else:
        session_key = await derive_session_key(signals, arguments)
    # Re-read after derive_session_key, which pops caller-supplied inferred key
    # shapes (oauth:*, IP:ua6, ua:*, stdio:*) so they cannot satisfy #945 below.
    client_session_id = arguments.get("client_session_id")

    logger.debug(
        "[SESSION] dispatch entry: tool=%s session_key_present=%s "
        "client_session_id_present=%s transport=%s",
        name,
        bool(session_key),
        bool(client_session_id),
        signals.transport if signals else "None",
    )

    # Resolve identity (Redis → PostgreSQL → Token Rebind → Create).
    # Name-claim lookup removed 2026-04-17 — middleware no longer passes
    # agent_name into resolution. Label is set by onboard/identity handlers.
    from ..identity.handlers import resolve_session_identity

    # Extract X-Agent-Id from SessionSignals (set at transport layer) or fallback to request headers
    x_agent_id_header = signals.x_agent_id if signals else None
    if not x_agent_id_header:
        try:
            from ..context import get_session_context
            ctx_data = get_session_context()
            req = ctx_data.get('request')
            if req and hasattr(req, 'headers'):
                x_agent_id_header = req.headers.get("x-agent-id") or req.headers.get("X-Agent-Id")
        except Exception:
            pass

    # X-Agent-Name auto-resume REMOVED (identity honesty refactor):
    # Silent name claims from transport headers bypass consent. All
    # name-claim resolution paths were removed 2026-04-17 — a non-UUID
    # X-Agent-Id header is ignored (only UUID values are used for PATH
    # 2.75 UUID recovery below).
    trajectory_sig = arguments.get("trajectory_signature") if arguments else None

    # PATH 0 passthrough: when caller supplies agent_uuid, skip session
    # resolution entirely. The identity/onboard handler will verify the UUID
    # exists; the middleware just needs to bind the session to it so context
    # is set correctly. This prevents ghost creation for resident agents.
    _direct_uuid = arguments.get("agent_uuid") if arguments else None
    if _direct_uuid and name in ("identity", "onboard"):
        # Identity Honesty Part C: require matching continuity_token.
        # Matches the handler-layer gate in identity/handlers.py PATH 0.
        from ..identity.session import proven_token_agent_uuid
        _partc_token_aid = proven_token_agent_uuid(
            arguments.get("continuity_token") if arguments else None,
            route="path0_middleware",
        )
        _partc_owned = _partc_token_aid == _direct_uuid

        if not _partc_owned:
            _peer_pid = getattr(signals, "peer_pid", None) if signals else None
            _transport = getattr(signals, "transport", None) if signals else None
            _defer_to_substrate_handler = (
                _transport == "uds" and isinstance(_peer_pid, int)
            )
            _partc_mode = None

            async def _emit_middleware_hijack(mode: str) -> None:
                """Mirror the handlers.py event emission so middleware-path
                hijack attempts surface on the same broadcast channel as
                handler-path attempts. Source tag distinguishes them."""
                try:
                    from ..identity.handlers import get_broadcaster
                except Exception:
                    return
                b = get_broadcaster()
                if b is None:
                    return
                try:
                    await b.broadcast_event(
                        event_type="identity_hijack_suspected",
                        agent_id=_direct_uuid,
                        payload={
                            "mode": mode,
                            "source": "middleware",
                            "proof": "matching_token" if _partc_token_aid == _direct_uuid else "none",
                            "token_aid_mismatch": (
                                _partc_token_aid
                                if (_partc_token_aid and _partc_token_aid != _direct_uuid)
                                else None
                            ),
                        },
                    )
                except Exception as e:
                    logger.warning(f"[IDENTITY_HIJACK] middleware broadcast_event failed: {e}")

            if _defer_to_substrate_handler:
                logger.debug(
                    "[SUBSTRATE_GATE] Middleware PATH 0 saw UDS peer_pid=%d "
                    "for %s...; deferring ownership decision to identity handler",
                    _peer_pid,
                    _direct_uuid[:8],
                )
            else:
                from config.governance_config import identity_strict_mode
                _partc_mode = identity_strict_mode()

            from ..identity.session import (
                EXPIRED_TOKEN_REFUSAL_MESSAGE,
                EXPIRED_TOKEN_REFUSAL_REASON,
                token_expired_for_agent,
            )
            _expired_own_token = token_expired_for_agent(
                arguments.get("continuity_token") if arguments else None, _direct_uuid,
            )
            if not _defer_to_substrate_handler and _partc_mode == "strict" and _expired_own_token:
                # Same refusal the identity handler gives: the caller holds
                # this agent's token, which has expired under refuse mode.
                ctx.strict_reject = True
                ctx.identity_result = {
                    "error": EXPIRED_TOKEN_REFUSAL_MESSAGE,
                    "reason": EXPIRED_TOKEN_REFUSAL_REASON,
                    "agent_uuid": _direct_uuid,
                }
                logger.warning(
                    "[IDENTITY_STRICT] Middleware rejected PATH 0 passthrough: "
                    "agent_uuid=%s... presented an expired continuity_token",
                    _direct_uuid[:8],
                )
                return name, arguments, ctx
            if not _defer_to_substrate_handler and _partc_mode == "strict":
                ctx.strict_reject = True
                ctx.identity_result = {
                    "error": (
                        "Bare agent_uuid passthrough denied. The same live "
                        "process rebinds with identity(agent_uuid=<uuid>, "
                        "continuity_token=<token>, resume=true); otherwise "
                        "call start_session(force_new=true)."
                    ),
                    "reason": "bare_uuid_resume_denied",
                    "agent_uuid": _direct_uuid,
                }
                logger.warning(
                    "[IDENTITY_STRICT] Middleware rejected PATH 0 passthrough: "
                    "agent_uuid=%s... without matching token",
                    _direct_uuid[:8],
                )
                await _emit_middleware_hijack("strict")
                return name, arguments, ctx
            elif not _defer_to_substrate_handler and _partc_mode == "log" and _expired_own_token:
                # The caller's own token, expired under refuse mode: stale
                # proof, not a hijack attempt, so no hijack broadcast.
                logger.warning(
                    "[IDENTITY_STRICT] Would reject middleware PATH 0 passthrough: "
                    "agent_uuid=%s... presented an expired continuity_token",
                    _direct_uuid[:8],
                )
            elif not _defer_to_substrate_handler and _partc_mode == "log":
                logger.warning(
                    "[IDENTITY_STRICT] Would reject middleware PATH 0 passthrough: "
                    "agent_uuid=%s... token_aid=%s",
                    _direct_uuid[:8],
                    (_partc_token_aid[:8] + "...") if _partc_token_aid else "none",
                )
                await _emit_middleware_hijack("log")
            # mode == "off": unchanged behavior, no log, no broadcast

        # The agent this request resolves to now comes from the agent_uuid
        # claim, not from the caller's session, so a caller-asserted session
        # derived earlier says nothing about it. Only a matching token proves
        # it; otherwise the request is inferred for credential issuance
        # (identity/credential_issuance.py). A UDS caller's substrate proof is
        # recorded by the identity handler when it verifies.
        try:
            from ..context import set_credential_proof_uuid, set_session_proof_origin
            if _partc_owned:
                set_credential_proof_uuid(_direct_uuid)
            else:
                set_session_proof_origin("server_inferred")
        except Exception:
            pass
        from ..context import set_session_context, update_context_agent_id
        client_hint = arguments.get("client_hint") if arguments else None
        core_status = await _lookup_core_agent_row_status(_direct_uuid, "PATH0")
        identity_result = {
            "agent_uuid": _direct_uuid,
            "source": "agent_uuid_passthrough",
            "core_agent_row_status": core_status,
        }
        context_token = set_session_context(
            session_key=session_key,
            client_session_id=client_session_id,
            agent_id=_direct_uuid,
            client_hint=client_hint,
            identity_result=identity_result,
        )
        update_context_agent_id(_direct_uuid)
        ctx.session_key = session_key
        ctx.client_session_id = client_session_id
        ctx.bound_agent_id = _direct_uuid
        ctx.context_token = context_token
        ctx.client_hint = client_hint
        ctx.identity_result = identity_result
        ctx._transport_key = transport_key
        _attach_middleware_identity(
            arguments,
            session_key=session_key,
            identity_result=identity_result,
        )
        # Populate sticky cache so subsequent tool calls reuse this UUID
        if transport_key:
            update_transport_binding(
                transport_key,
                _direct_uuid,
                session_key,
                "agent_uuid_passthrough",
                original_session_source="agent_uuid_passthrough",
            )
        logger.info(f"[DISPATCH] PATH 0 passthrough: agent_uuid={_direct_uuid[:8]}... (skipped resolution)")
        return name, arguments, ctx

    # Extract agent UUID from continuity token for PATH 2.8 direct lookup
    from ..identity.session import proven_token_agent_uuid
    _token_agent_uuid = proven_token_agent_uuid(
        arguments.get("continuity_token") if arguments else None,
        route="path2_8_middleware",
    )

    # #945 §1: short-circuit identity resolution for pre_onboard READ calls
    # that present no proof. The old shape resolved-then-guarded — EVERY tool
    # ran resolve_session_identity(resume=True) and pre_onboard tools were only
    # spared the force_new auto-mint *retry* below. But the resume itself can
    # fingerprint-bind to an existing identity, which then gets written into the
    # sticky transport cache at the tail of this function, so a pure read by an
    # unbound caller still PRODUCED a cacheable identity as a side effect.
    # Guarding-first instead: when the call resolves to pre_onboard, is not an
    # identity-lifecycle tool, and the caller supplied no proof (a verified
    # continuity token, a client_session_id, or an X-Session-ID header),
    # skip resolution entirely and leave the request unbound. Reads that DO
    # carry proof still resume-resolve — reading an existing identity is
    # legitimate, not "producing" one — preserving the
    # test_read_only_*_session_miss contract.
    #
    # An agent_uuid argument and a UUID X-Agent-Id header are not read proof.
    # Each names an agent without proving who is calling, and the derivation
    # ignores both, so a read carrying only one of them resolved on the
    # transport's own signals (the onboard pin, or a connection-scoped
    # Mcp-Session-Id) and served that binding's state, not the named agent's.
    # The REST gate never counted them. The argument reaches a metrics read
    # only through use_tool: the /mcp/ schema of those tools drops it.
    #
    # X-Session-ID is transmitted by the caller in this request, and
    # derive_session_key already keyed the call on it (step 4) and marked it
    # caller_asserted, exactly as it does for a header-only write on the same
    # connection and as the REST read gate honours it. Counting it only when it
    # won the derivation keeps the read on the key a write would use: a
    # client-sent Mcp-Session-Id outranks it (step 3) and is connection-scoped
    # — Claude Code subagents share the parent's connection — so it is not
    # proof here, and neither are oauth_client_id / x_client_id, which name a
    # client rather than a process. The REST prebind judges a header through
    # the same predicate (identity/session.transport_session_is_read_proof),
    # so the two read gates cannot drift on which transport sources count.
    from ..context import get_session_resolution_source
    from ..identity.credential_issuance import is_inferred_session_key
    from ..identity.session import transport_session_is_read_proof
    _header_session_proof = bool(
        signals
        and signals.x_session_id
        and transport_session_is_read_proof(get_session_resolution_source())
    )
    _caller_csid = arguments.get("client_session_id") if arguments else None
    _usable_csid_proof = bool(
        _caller_csid
        and not is_inferred_session_key(str(_caller_csid).strip())
    )
    _has_identity_proof = bool(
        _token_agent_uuid
        or _usable_csid_proof
        or _header_session_proof
    )
    if not _has_identity_proof and is_pre_onboard_read:
        logger.info(
            "[DISPATCH] pre_onboard read %s with no proof — short-circuiting "
            "identity resolution (no resolve, no mint, no sticky cache)",
            name,
        )
        from ..context import set_session_context
        client_hint = arguments.get("client_hint") if arguments else None
        context_token = set_session_context(
            session_key=session_key,
            client_session_id=client_session_id,
            agent_id=None,
            client_hint=client_hint,
            identity_result=None,
        )
        ctx.session_key = session_key
        ctx.client_session_id = client_session_id
        ctx.bound_agent_id = None
        ctx.context_token = context_token
        ctx.client_hint = client_hint
        ctx.identity_result = None
        _attach_middleware_identity(
            arguments,
            session_key=session_key,
            identity_result=None,
        )
        return name, arguments, ctx

    bound_agent_id = None
    identity_result = None
    resolution_exception = None
    try:
        # Middleware resolves the CURRENT session's binding (established by
        # onboard/identity earlier). resume=True is correct here — we are NOT
        # creating new identities, we are looking up the existing one.
        # On strict centralized-gate calls (both reject and reject_no_exempt)
        # with an unproven binding, defer resolver-level Redis/PG TTL refreshes
        # until admission is known (even if a continuity_token was supplied,
        # since a mismatched/rejected token must not prolong an inferred row).
        _suppress_resolver_refresh = (
            _centralized_policy is not None
            and is_unproven_for_centralized_gate()
        )
        if _suppress_resolver_refresh:
            identity_result = await resolve_session_identity(
                session_key,
                trajectory_signature=trajectory_sig,
                resume=True,
                token_agent_uuid=_token_agent_uuid,
                refresh_activity=False,
            )
        else:
            identity_result = await resolve_session_identity(
                session_key,
                trajectory_signature=trajectory_sig,
                resume=True,
                token_agent_uuid=_token_agent_uuid,
            )
        # S21-a: PATH 2 now fail-closes when there is no PG session row, so
        # tools called without a prior onboard arrive here with a
        # session_resolve_miss instead of a silent PATH-3 ghost. Retry with
        # force_new=True so the handler chain still has an identity to work
        # with; the mint_guard in _cache_session ensures the fresh UUID
        # cannot overwrite a concurrently-bound legitimate session.
        # The retry declares spawn_reason="dispatch_auto_mint" so these
        # mints carry lineage instead of contributing to the no-lineage
        # ghost rate (the underlying motivation for the S21 incident).
        # Without this, S21-a would stop the Redis-overwrite bleed but
        # leave the lineage-declaration bleed open.
        # #1319: resume_rejected_hijack_guard joins session_resolve_miss here.
        # Resolution now fails closed instead of PATH-3-minting when a hijack
        # guard (strict fingerprint mismatch / token mismatch) rejected the
        # resume — without this, the 2026-07-01 dogfood incident bound a
        # record_result write to a phantom uuid4 with success:true. Strict
        # deployments get the typed refusal below; non-strict deployments
        # keep the auto-mint retry (spawn_reason makes the mint legible).
        if (identity_result.get("resume_failed")
                and identity_result.get("error") in (
                    "session_resolve_miss", "resume_rejected_hijack_guard")):
            # #425: identity-requirement is now a per-tool attribute on the
            # tool registry (`requires_identity` on the @mcp_tool decorator).
            # pre_onboard tools are exempt from auto-mint at this layer; the
            # request proceeds unbound. Behavior matches the prior hardcoded
            # allowlist exactly — switching to attribute lookup so adding a
            # new pre_onboard tool no longer requires editing this file.
            # The previous allowlist {health_check, get_server_info,
            # list_tools, describe_tool, get_governance_metrics, skills,
            # identity, onboard, bind_session} now lives as decorator
            # arguments on those handlers.
            # Call-level resolution (#425 action-level fold): mixed
            # read-write tools (knowledge/dialectic/agent/...) declare
            # pre_onboard_actions so their browsable READ actions serve
            # unbound while writes stay identity-gated — tool-level
            # classification can't express that split.
            if call_identity_requirement == "pre_onboard":
                logger.info(
                    "[DISPATCH] session_resolve_miss for %s "
                    "— leaving request unbound (no middleware auto-mint, "
                    "call resolved to pre_onboard)",
                    name,
                )
            else:
                # #425 contract: when STRICT_IDENTITY_REQUIRED is on (the
                # default; identity_bootstrap.is_strict_identity_required),
                # return a typed-refusal response instead of auto-minting an
                # ephemeral identity. The refusal is
                # a structured success-shape, not an MCP error: error
                # responses invite retry-with-mint catch paths and would
                # reintroduce the leak.
                from src.mcp_handlers.identity_bootstrap import (
                    is_strict_identity_required,
                    strict_identity_refusal_payload,
                )
                if is_strict_identity_required():
                    _resolve_error = identity_result.get("error")
                    logger.info(
                        "[DISPATCH] %s "
                        "— STRICT_IDENTITY_REQUIRED=true; returning typed "
                        "refusal (no auto-mint).",
                        _resolve_error,
                    )
                    from src.mcp_handlers.response_base import success_response
                    # Single-sourced payload — the REST gate returns the
                    # same dict, so the two transports cannot drift
                    # (stage-1 burn-in fold, 2026-06-11).
                    _surface_context = {
                        "transport_surface": "mcp_dispatch",
                        "lifecycle_automation": "not_confirmed",
                        "note": (
                            "Direct MCP dispatch refusal; tool exposure does "
                            "not prove client lifecycle-hook automation."
                        ),
                    }
                    # Keyed on why nothing resolved, by the builder the REST
                    # gate uses for the same resolver result, so the
                    # transports cannot drift. A session_resolve_miss most
                    # often comes from a process that called start_session
                    # and did not send its id on this call, so its recovery
                    # leads with that id, not with a second mint; it keys
                    # only on what the caller itself sent. A resume the
                    # hijack guard rejected (#1319) says precisely why: the
                    # whole point of failing closed is that the old silent
                    # phantom mint told the caller nothing. A session lookup
                    # that raised (pg_lookup_exception) is a server failure,
                    # not a miss.
                    from src.mcp_handlers.identity_bootstrap import (
                        caller_sent_usable_session_id,
                        unbound_call_refusal,
                    )
                    _token_presented = bool(
                        arguments and arguments.get("continuity_token")
                    )
                    _refusal_options, _surface_extra = unbound_call_refusal(
                        name,
                        identity_result,
                        # One rule with the REST gate and the unbound reads.
                        caller_sent_session_id=caller_sent_usable_session_id(
                            arguments
                        ),
                        token_failed_verification=(
                            _token_presented and not _token_agent_uuid
                        ),
                    )
                    _surface_context.update(_surface_extra)
                    return success_response(strict_identity_refusal_payload(
                        name,
                        surface_context=_surface_context,
                        **_refusal_options,
                    ))
                # Pre-mint recovery: a rotated session key is not a new agent.
                # Only a genuine session_resolve_miss is recoverable — a resume
                # that a hijack guard REFUSED (#1319) must stay refused, or this
                # rung becomes the guard's bypass.
                _recovered = None
                if identity_result.get("error") == "session_resolve_miss":
                    try:
                        from ..identity.resolution import recover_identity_before_mint
                        _recovered = await recover_identity_before_mint(
                            session_key,
                            signals=signals,
                            client_hint=(
                                arguments.get("client_hint") if arguments else None
                            ),
                            model_type=(
                                arguments.get("model_type") if arguments else None
                            ),
                        )
                    except Exception as e:
                        logger.warning(
                            f"[DISPATCH] pre-mint identity recovery failed "
                            f"(falling through to mint): {e}"
                        )

                if _recovered is not None:
                    identity_result = _recovered
                    # Re-thread the client_session_id the recovered identity was
                    # onboarded under, so the REST of this call — and every
                    # handler downstream — carries the stable proof string
                    # instead of re-deriving from the fingerprint. Marked as
                    # transport-injected: recovery is server inference, and must
                    # not be laundered into caller-asserted proof for the strict
                    # write gate.
                    _recovered_csid = _recovered.get("recovered_client_session_id")
                    if _recovered_csid and not client_session_id:
                        client_session_id = _recovered_csid
                        if arguments is not None:
                            arguments["client_session_id"] = _recovered_csid
                        try:
                            from ..context import set_csid_transport_injected
                            set_csid_transport_injected(True)
                        except Exception:
                            pass
                        logger.info(
                            "[DISPATCH] Re-threaded client_session_id from "
                            "recovered identity %s... (was absent from this call)",
                            _recovered["agent_uuid"][:8],
                        )
                else:
                    # session_key stays OUT of this clear-text line — it is a
                    # write-proof string and its name trips CodeQL's
                    # clear-text-logging heuristic (same convention as the PATH1
                    # fingerprint and PATH3 refusal warnings in resolution.py).
                    # PATH 2 already recorded it on the structured
                    # session_resolve_miss audit event before returning here, and
                    # the mint itself is logged at WARNING by [MID_SESSION_MINT].
                    logger.info(
                        "[DISPATCH] %s for tool=%s — minting ephemeral dispatch "
                        "identity (S21-a, spawn_reason=dispatch_auto_mint)",
                        identity_result.get("error"), name,
                    )
                    identity_result = await resolve_session_identity(
                        session_key,
                        trajectory_signature=trajectory_sig,
                        force_new=True,
                        token_agent_uuid=_token_agent_uuid,
                        spawn_reason="dispatch_auto_mint",
                    )

        _resolve_error = identity_result.get("error")
        if (
            identity_result.get("resume_failed")
            and _resolve_error not in (
                "session_resolve_miss",
                "resume_rejected_hijack_guard",
            )
        ):
            # #1579: a resolver refusal is an authorization decision, not a
            # partially-resolved identity.  The old fall-through read the
            # refusal's ``agent_uuid``, bound it, populated sticky state, and
            # invoked the target handler.  Stop before every one of those
            # side effects.  Keeping the two dispatch-owned outcomes as an
            # allowlist makes future hard refusal types fail closed by default.
            logger.warning(
                "[DISPATCH] hard identity resume refusal %s for tool=%s — "
                "stopping before binding and handler execution.",
                _resolve_error or "resume_failed",
                name,
            )
            return _hard_resume_refusal_response(name, identity_result)

        # PATH 2.75: X-Agent-Id UUID recovery (substrate-over-HTTP gated, #802).
        bound_agent_id = await _maybe_recover_via_x_agent_id(
            identity_result, x_agent_id_header, session_key,
            signals=signals, token_agent_uuid=_token_agent_uuid,
        )

        # Mark dispatch-created identities as ephemeral
        if identity_result.get("created") and not identity_result.get("persisted"):
            identity_result["ephemeral"] = True
            identity_result["created_via"] = "dispatch"
            logger.info(f"[DISPATCH] Ephemeral identity created (not persisted): {bound_agent_id[:8]}...")

        # Admission-gated renewal for strict centralized-gate calls:
        # - if PATH 1/2/2.75/2.8 upgraded the binding to caller-proven, apply
        #   deferred resolver session renewal and proceed normally;
        # - reject_no_exempt + unproven: never renew (refusal guaranteed);
        # - reject + unproven: evaluate the ONE request-scoped exemption
        #   decision and renew pin, resolver TTL, PG activity, anchor, and
        #   sticky cache ONLY if admitted.
        from ..identity.session import oauth_bare_key_disallowed

        _skip_inferred_persistence = False
        if bound_agent_id and _centralized_policy is not None:
            if not is_unproven_for_centralized_gate(bound_agent_id):
                if (
                    _suppress_resolver_refresh
                    and identity_result
                    and not oauth_bare_key_disallowed(session_key)
                ):
                    from ..identity.resolution import refresh_resolved_session_activity

                    await refresh_resolved_session_activity(
                        session_key,
                        agent_uuid=bound_agent_id,
                        display_agent_id=identity_result.get("agent_id"),
                        from_postgres=(identity_result.get("source") == "postgres"),
                        trajectory_required=bool(
                            identity_result.get("trajectory_checked", False)
                        ),
                    )
            elif _centralized_policy == "reject_no_exempt":
                _skip_inferred_persistence = True
            else:
                _exempt_admitted = await resolve_caller_proof_exemption(bound_agent_id)
                if _exempt_admitted:
                    from ..context import get_deferred_pin_refresh_candidate
                    from ..identity.resolution import refresh_resolved_session_activity
                    from ..identity.session import refresh_onboard_pin_ttl

                    _deferred_pin = get_deferred_pin_refresh_candidate()
                    if _deferred_pin:
                        await refresh_onboard_pin_ttl(_deferred_pin)
                    if (
                        _suppress_resolver_refresh
                        and identity_result
                        and not oauth_bare_key_disallowed(session_key)
                    ):
                        await refresh_resolved_session_activity(
                            session_key,
                            agent_uuid=bound_agent_id,
                            display_agent_id=identity_result.get("agent_id"),
                            from_postgres=(identity_result.get("source") == "postgres"),
                            trajectory_required=bool(
                                identity_result.get("trajectory_checked", False)
                            ),
                        )
                else:
                    _skip_inferred_persistence = True

        # Update session TTL for persisted identities — skip when the call will
        # be refused by the centralized gate or for bare oauth:* in strict mode.
        if (
            identity_result.get("persisted")
            and not _skip_inferred_persistence
            and not oauth_bare_key_disallowed(session_key)
        ):
            for attempt in range(2):
                try:
                    from src.db import get_db
                    result = await get_db().update_session_activity(session_key)
                    break
                except Exception as e:
                    if attempt == 0:
                        await asyncio.sleep(0.05)
                    else:
                        logger.warning(f"[DISPATCH] Session TTL update failed: {e}")
    except Exception as e:
        resolution_exception = e
        logger.debug(f"Could not resolve session identity: {e}")

    if not bound_agent_id:
        # Why resolution bound nothing, in the shape the REST prebind records
        # for its own resolver result. A pre_onboard read continues unbound
        # below, and its handler keys the recovery it offers on this record
        # (core.unbound_read_cause), so a session lookup that raised or a
        # hijack-guard rejection is not reported as an id that names no
        # identity. A resolver exception records no error: a server failure.
        from src.mcp_handlers.identity_bootstrap import (
            caller_sent_usable_session_id,
            unbound_resolution_record,
        )
        from ..context import set_unbound_resolution

        set_unbound_resolution(
            unbound_resolution_record(
                None if resolution_exception is not None else identity_result,
                token_failed_verification=bool(
                    arguments
                    and arguments.get("continuity_token")
                    and not _token_agent_uuid
                ),
                caller_sent_session_id=caller_sent_usable_session_id(arguments),
                resolution_raised=resolution_exception is not None,
            )
        )

    # The strict gate is a success invariant, not an error-shape allowlist: a
    # required call may continue only when resolution produced a usable binding.
    # A resolver exception, an error dict without ``resume_failed``, an empty
    # dict, and an empty agent_uuid are all the same security outcome here.
    # Reads/pre-onboard calls may still run unbound, and non-strict deployments
    # retain their compatibility behavior.
    if not bound_agent_id and call_identity_requirement != "pre_onboard":
        from src.mcp_handlers.identity_bootstrap import (
            is_strict_identity_required,
            strict_identity_refusal_payload,
        )
        if is_strict_identity_required():
            if resolution_exception is not None:
                logger.warning(
                    "[DISPATCH] identity resolution raised %s for tool=%s under "
                    "STRICT_IDENTITY_REQUIRED — refusing rather than running "
                    "the handler unbound.",
                    type(resolution_exception).__name__,
                    name,
                )
                failure_kind = "exception"
            else:
                logger.warning(
                    "[DISPATCH] identity resolution returned no usable agent_uuid "
                    "for tool=%s under STRICT_IDENTITY_REQUIRED — refusing rather "
                    "than running the handler unbound.",
                    name,
                )
                failure_kind = "unusable_result"

            from src.mcp_handlers.identity_bootstrap import (
                resolution_failed_refusal_options,
            )
            from src.mcp_handlers.response_base import success_response
            return success_response(strict_identity_refusal_payload(
                name,
                **resolution_failed_refusal_options(),
                surface_context={
                    "transport_surface": "mcp_dispatch",
                    "lifecycle_automation": "not_confirmed",
                    "identity_resolution": "failed",
                    "identity_resolution_failure": failure_kind,
                    "note": (
                        "Identity resolution produced no usable binding; the call "
                        "was refused before context binding or handler execution."
                    ),
                },
            ))

    # Set context for this request
    from ..context import set_session_context, update_context_agent_id
    client_hint = arguments.get("client_hint") if arguments else None
    context_token = set_session_context(
        session_key=session_key,
        client_session_id=client_session_id,
        agent_id=bound_agent_id,
        client_hint=client_hint,
        spawn_reason=identity_result.get("spawn_reason") if identity_result else None,
        identity_result=identity_result,
    )
    if bound_agent_id:
        # ``set_session_context`` can also carry transport assertions, so its
        # generic agent_id slot is intentionally not proof-bearing. This value
        # came from the resolver-owned MCP identity path; stamp that provenance
        # explicitly for context-only consumers such as consult.
        update_context_agent_id(bound_agent_id)

    logger.info(
        f"[DISPATCH_ENTRY] tool={name}, has_kwargs={'kwargs' in arguments}, "
        f"arg_keys={list(arguments.keys())[:5]}, "
        f"bound_agent_id={bound_agent_id[:8] + '...' if bound_agent_id else 'None'}"
    )

    ctx.session_key = session_key
    ctx.client_session_id = client_session_id
    ctx.bound_agent_id = bound_agent_id
    ctx.context_token = context_token
    ctx.client_hint = client_hint
    ctx.identity_result = identity_result
    _attach_middleware_identity(
        arguments,
        session_key=session_key,
        identity_result=identity_result,
    )

    # --- Anchor the resolved identity to this transport fingerprint ---
    # Deliberately NOT gated on transport_key: the sticky cache refuses to key
    # on a bare fingerprint for `transport == "mcp"` (co-resident processes
    # share IP:UA), which is precisely the path that had no bridge at all once
    # the onboard pin expired. The anchor fills that gap under the pin's own
    # scoping rules, and is read only at the pre-mint moment.
    #
    # Invariant: anchor RESUMED identities only, and do not reinforce an anchor
    # or sticky binding from a strict server-inferred required call that is
    # about to face the centralized caller-proof gate.
    _skip_inferred_cache_writes = bool(
        bound_agent_id
        and _centralized_policy is not None
        and is_unproven_for_centralized_gate(bound_agent_id)
        and locals().get("_skip_inferred_persistence", False)
    )
    if (
        bound_agent_id
        and identity_result
        and not identity_result.get("created")
        and not _skip_inferred_cache_writes
    ):
        _anchor_resolved_identity(
            signals,
            bound_agent_id,
            session_key,
            client_session_id=client_session_id,
            client_hint=client_hint,
            model_type=arguments.get("model_type") if arguments else None,
        )

    # --- Populate sticky cache after successful resolution ---
    if transport_key and bound_agent_id and not _skip_inferred_cache_writes:
        source = identity_result.get("source", "unknown") if identity_result else "unknown"
        # identity_result.source IS the proof source the tier mapper consumes,
        # so original_session_source mirrors it at mint time. On future cache
        # hits the decay function reads this value and applies tier-decay.
        update_transport_binding(
            transport_key,
            bound_agent_id,
            session_key,
            source,
            original_session_source=source,
        )

    return name, arguments, ctx


async def enforce_caller_proven_identity(
    name: str, arguments: Dict[str, Any], ctx
) -> Any:
    """Centralized strict gate for server-inferred bindings on /mcp/.

    Runs immediately after ``resolve_identity`` (and before the dispatch
    ``verify_trajectory`` step, ``resolve_alias``, ``inject_identity``, and
    ``validate_params``) so refused calls never run the dispatch
    ``verify_trajectory`` step, mutate arguments, charge rate limits, or
    attribute audit rows to the inferred agent.
    """
    from src.mcp_handlers.identity_bootstrap import inferred_binding_gate_refusal

    refusal = await inferred_binding_gate_refusal(
        name,
        arguments,
        bound_agent_id=ctx.bound_agent_id,
        transport_surface="mcp_dispatch",
    )
    if refusal is None:
        # Synchronous registration checks consume the bound row at dispatch.
        key = ctx.bound_agent_id
        if key:
            from src.agent_metadata_persistence import fill_registry
            try:
                await fill_registry(key)
            except Exception as exc:
                logger.warning("Registration lookup unavailable: %s", type(exc).__name__)
        return name, arguments, ctx

    logger.info(
        "[DISPATCH] STRICT refusing %s on server-inferred binding "
        "(policy=%s, source=%s)",
        name,
        (refusal.get("surface_context") or {}).get("policy_class"),
        (refusal.get("surface_context") or {}).get("session_resolution_source"),
    )
    _clear_middleware_identity(arguments)
    ctx.bound_agent_id = None
    try:
        from ..context import clear_context_agent_id
        clear_context_agent_id()
    except Exception:
        pass
    from src.mcp_handlers.response_base import success_response

    return success_response(refusal)
