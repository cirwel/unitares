"""
Identity V2 - Simplified Session-to-UUID Resolution

Re-export facade — functions have moved to focused modules.
Existing imports continue to work unchanged.

Modules:
  identity_session      — session key derivation, fingerprinting, pin operations
  identity_persistence  — agent persistence, caching, label management
  identity_resolution   — core identity resolution, agent ID generation
"""

from typing import Optional, Dict, Any, Sequence
from datetime import datetime, timedelta
import asyncio
import os
import re
import uuid

from mcp.types import TextContent
from . import credential_issuance as _credential_issuance  # noqa: F401  (load operator.py at import time)

from src.logging_utils import get_logger
from src.db import get_db
from ..utils import success_response, error_response
from ..decorators import mcp_tool
from ..support.coerce import coerce_bool

from config.governance_config import GovernanceConfig
from src.identity.onboard_provenance import (
    normalize_onboard_origin,
    normalize_onboard_origin_basis,
)
from src.services.identity_payloads import (
    build_identity_diag_payload,
    build_identity_response_data,
    build_onboard_response_data,
)

logger = get_logger(__name__)

# --- identity_session (leaf) ---
from .session import (
    FOREIGN_DESTINATION_SOURCES,
    FOREIGN_STABLE_SESSION_ID,
    UNDECLARED_DESTINATION_PROVENANCE,
    bind_destination_refusal,
    derive_session_key,
    derive_session_key_with_source,
    _extract_base_fingerprint,
    ua_hash_from_header,
    _PIN_TTL,
    lookup_onboard_pin,
    set_onboard_pin,
    create_continuity_token,
    resolve_continuity_token,
    extract_token_agent_uuid,
    proven_token_agent_uuid,
    extract_token_iat,
    normalize_client_session_id,
    normalize_client_session_id_argument,
    continuity_token_support_status,
    build_token_deprecation_block,
)

# --- identity_persistence ---
from .persistence import (
    _redis_cache,
    _get_redis,
    _cache_session,
    _agent_exists_in_postgres,
    _get_agent_status,
    _get_agent_label,
    _get_agent_id_from_metadata,
    _find_agent_by_label,
    ensure_agent_persisted,
    set_agent_label,
    set_agent_label_resolved,
)


async def agent_exists_in_postgres(agent_uuid: str) -> bool:
    """Public check for whether ``agent_uuid`` exists in PostgreSQL."""
    return await _agent_exists_in_postgres(agent_uuid)


async def get_agent_status(agent_uuid: str) -> Optional[str]:
    """Public lookup for an agent's persisted lifecycle status."""
    return await _get_agent_status(agent_uuid)


async def cache_session(*args, **kwargs) -> None:
    """Public wrapper caching a session -> agent UUID binding."""
    return await _cache_session(*args, **kwargs)


async def find_agent_by_label(label: str) -> Optional[str]:
    """Public lookup resolving an agent label to its canonical UUID."""
    return await _find_agent_by_label(label)


def _broadcaster():
    """Lazy accessor for the process-wide broadcaster (``broadcaster_instance``),
    wrapped so the caller never waits on the fan-out (see
    persistence._ScheduledBroadcaster). Returns None only when src.broadcaster
    fails to import. Mirrors the helper in persistence.py; kept at module level
    here so tests patching handlers._broadcaster can intercept cleanly. The
    import name is held by tests/test_identity_broadcaster_accessor.py: a wrong
    one is swallowed here and silently drops every identity event this
    accessor gates."""
    try:
        from src.broadcaster import broadcaster_instance as _b
        from .persistence import _ScheduledBroadcaster
    except Exception:
        return None
    return _ScheduledBroadcaster(_b)


def get_broadcaster():
    """Public lazy accessor for the scheduled process-wide broadcaster."""
    return _broadcaster()


_s1d_false_reached_logged = False


def _log_s1d_false_observation_once() -> None:
    """S1-d telemetry (council 2026-06-24; docs/ontology/plan.md S20 follow-up).

    The cross-process ``continuity_token`` resume path is believed dead: the
    S1-c reject gate (``_continuity_token_resume_rejected``) provably precedes
    both ``_emit_continuity_token_deprecation`` call sites, so
    ``used_token_for_resume`` is expected to always be False at runtime. But that
    cannot be proven from this repo against an untested cross-repo (gov-plugin /
    HTTP shim) dispatch path.

    The True case is already audited (``log_continuity_token_deprecated_accept``).
    The False case was *silent*, so "observed False" could only be inferred from
    the absence of accept events — which is weaker, since absence could equally
    mean the surface is never reached at all. This log-once (one line per
    process) positively records that the deprecation surface WAS reached with
    ``used_token_for_resume=False``. A clean telemetry window is therefore: this
    line present AND zero ``continuity_token.deprecated_accept`` audits =>
    the deprecation residue is safe to retire (S1-d). Bounded to one emission per
    process so the common path adds no per-onboard log noise.
    """
    global _s1d_false_reached_logged
    if _s1d_false_reached_logged:
        return
    _s1d_false_reached_logged = True
    logger.info(
        "[S1-d] continuity_token deprecation surface reached with "
        "used_token_for_resume=False (expected — confirms the S1-c reject gate "
        "holds). Zero continuity_token.deprecated_accept audits over a telemetry "
        "window => the deprecation residue is safe to retire."
    )


def _emit_continuity_token_deprecation(
    *,
    response_dict: Dict[str, Any],
    used_token_for_resume: bool,
    token_str: Optional[str],
    agent_uuid: str,
    response_agent_id: str,
    client_hint: Optional[str] = None,
    model_type: Optional[str] = None,
) -> None:
    """S1-a grace-period surface: warn + audit when a caller resumes across
    process-instance boundaries via continuity_token.

    Mutates ``response_dict["deprecations"]`` in place (creating the list if
    absent). The audit emit is best-effort — failures are logged at debug and
    never propagate.

    Ontology: only cross-process-instance resume is the deprecating path.
    Intra-session token use (request auth on process_agent_update, mid-session
    identity() rebind) is the Part-C anti-hijack proof and stays load-bearing.
    Each caller is responsible for deciding which case it's in via
 ``used_token_for_resume``. .
    """
    if not used_token_for_resume:
        _log_s1d_false_observation_once()
        return
    issued_at = extract_token_iat(str(token_str)) if token_str else None
    dep_block = build_token_deprecation_block(
        used_token_for_resume=True,
        token_issued_at=issued_at,
    )
    if dep_block is not None:
        response_dict.setdefault("deprecations", []).append(dep_block)
    # Audit emit is independent of dep_block presence: today
    # build_token_deprecation_block always returns a block when used_token_for_resume
    # is True, but if that contract ever changes (e.g., config-disabled surface,
    # localized severity gating), grace-period telemetry must still record the
    # accept event. The two side-effects are deliberately decoupled.
    try:
        import time as _time
        from src.audit_log import audit_logger as _audit
        _audit.log_continuity_token_deprecated_accept(
            agent_id=response_agent_id,
            caller_channel=client_hint,
            caller_model_type=model_type,
            issued_at=issued_at if issued_at is not None else 0,
            accepted_at=int(_time.time()),
            agent_uuid=agent_uuid,
        )
    except Exception as _audit_err:
        logger.debug(
            f"[S1-a] deprecated-accept audit write failed (non-fatal): {_audit_err}"
        )


def _continuity_token_resume_rejected(
    *,
    tool: str,
    token_str: Optional[str],
) -> TextContent:
    """S1-c post-grace gate for the retired token-as-resume path.

    ``continuity_token`` remains a PATH 0 ownership proof when paired with an
    explicit ``agent_uuid``. It is no longer accepted as a cross-process
    resume or bind credential. Callers should mint a fresh process identity and
    declare lineage through ``parent_agent_id``.
    """
    details: Dict[str, Any] = {
        "status": "continuity_token_resume_rejected",
        "tool": tool,
        "ontology_ref": "docs/ontology/s1-continuity-token-retirement.md#s1-c-post-grace-cross-process-instance-reject",
    }
    if token_str:
        issued_at = extract_token_iat(str(token_str))
        if issued_at is not None:
            details["token_issued_at"] = issued_at
    return error_response(
        (
            "Cross-process-instance resume via continuity_token is no longer "
            "accepted. Mint a fresh process identity and declare lineage with "
            "parent_agent_id."
        ),
        details=details,
        recovery={
            "reason": "continuity_token_resume_retired",
            "action": (
                "Call start_session(force_new=true, parent_agent_id=<prior UUID>, "
                "spawn_reason='explicit') instead of resuming by token. The prior "
                "process must have exited; a live one is a sibling, not a predecessor."
            ),
            "preserved_path": (
                "Same-live-process PATH 0 remains available as "
                "identity(agent_uuid=<uuid>, continuity_token=<token>, resume=true)."
            ),
        },
        error_code="CONTINUITY_TOKEN_RESUME_RETIRED",
        error_category="auth_error",
    )


async def _emit_identity_hijack_event(
    direct_uuid: str,
    mode: str,
    token_aid: Optional[str],
) -> None:
    """Surface a suspected identity hijack on the shared broadcast channel.

    Fires when PATH 0 detects a bare-UUID resume without a matching
    continuity_token (see Part C gate). Dashboards and the Discord bridge
    subscribe to this event and surface it within one broadcast cycle,
    mirroring the `resident_fork_detected` pattern (#70).
    """
    b = _broadcaster()
    if b is None:
        return
    try:
        await b.broadcast_event(
            event_type="identity_hijack_suspected",
            agent_id=direct_uuid,
            payload={
                "mode": mode,
                "proof": "matching_token" if token_aid == direct_uuid else "none",
                "token_aid_mismatch": token_aid if (token_aid and token_aid != direct_uuid) else None,
            },
        )
    except Exception as e:
        logger.warning(f"[IDENTITY_HIJACK] broadcast_event failed: {e}")


async def _path2_ipua_pin_check(
    *,
    arguments: Dict[str, Any],
    base_session_key: str,
    force_new: bool,
    resume: bool,
) -> bool:
    """PATH 2 IP:UA pin cross-check.

    `derive_session_key` step 7 resolves an unauthenticated onboard() call to
    a previously-pinned session by IP:UA fingerprint alone. Multiple same-
    family agents on one machine silently adopt the first agent's UUID.
    Observation phase emits `identity_hijack_suspected` with
    `path="path2_ipua_pin"`; strict mode additionally forces a fresh mint by
    returning resume=False. Suppressed when the caller supplied any ownership
    proof (token, explicit session id, agent_uuid) or when force_new is set
    (a deliberate fresh ask).

    Returns the (possibly-flipped) `resume` flag the caller should use.
    """
    from ..context import get_session_resolution_source
    if get_session_resolution_source() != "pinned_onboard_session":
        return resume

    has_proof = bool(
        arguments.get("continuity_token")
        or arguments.get("client_session_id")
        or arguments.get("agent_id")
        or arguments.get("agent_uuid")
    )
    if has_proof or force_new:
        return resume

    from config.governance_config import ipua_pin_check_mode
    pin_mode = ipua_pin_check_mode()
    if pin_mode == "off":
        return resume

    logger.warning(
        "[PATH2_IPUA_PIN_RESUME] onboard() with no ownership proof resolved "
        "to pinned session via IP:UA fingerprint (mode=%s)",
        pin_mode,
    )
    try:
        b = _broadcaster()
        if b is not None:
            await b.broadcast_event(
                event_type="identity_hijack_suspected",
                agent_id=None,
                payload={
                    "path": "path2_ipua_pin",
                    "mode": pin_mode,
                    "source": "onboard_pin_fallback",
                    "session_key_length": len(str(base_session_key)),
                },
            )
    except Exception as _be:
        logger.warning(f"[PATH2_IPUA_PIN_RESUME] broadcast failed: {_be}")

    # Strict mode: force fresh mint. The pin entry is left intact so the
    # legitimate owner can still resume by presenting a continuity_token or
    # agent_uuid.
    if pin_mode == "strict":
        return False
    return resume


# --- identity_resolution ---
from .resolution import (
    _generate_agent_id,
    _generate_auto_label,
    _normalize_model_type,
    resolve_session_identity,
)
from src.mcp_handlers.shared import lazy_mcp_server as mcp_server


async def _assign_thread_for_new_agent(
    *,
    arguments: Dict[str, Any],
    session_key: str,
    agent_uuid: Optional[str],
    parent_agent_id: Optional[str],
    spawn_reason: Optional[str],
    thread_id_hint: Optional[str],
) -> tuple[Optional[str], Optional[int], Optional[str]]:
    """Claim thread membership for a newly minted agent.

    Policy: explicit thread_id wins; otherwise a declared parent's thread is
    inherited; otherwise derive a thread from the current session key.
    """
    from src.thread_identity import generate_thread_id, infer_spawn_reason

    db = get_db()
    thread_id = thread_id_hint
    thread_source = "hint" if thread_id_hint else "session"

    if not thread_id and parent_agent_id:
        try:
            parent_thread = await db.get_agent_thread_info(parent_agent_id)
            if parent_thread and parent_thread.get("thread_id"):
                thread_id = parent_thread["thread_id"]
                thread_source = "parent"
        except Exception as e:
            logger.debug(f"[THREAD] Could not read parent thread (non-fatal): {e}")

    if not thread_id:
        thread_id = generate_thread_id(session_key)

    await db.create_or_get_thread(thread_id)
    thread_position = await db.claim_thread_position(thread_id)

    existing_nodes = await db.get_thread_nodes(thread_id)
    prior_nodes = [
        n for n in existing_nodes
        if not agent_uuid or n.get("agent_id") != agent_uuid
    ]
    if not spawn_reason:
        spawn_reason = infer_spawn_reason(arguments, prior_nodes)

    logger.info(
        "[THREAD] Assigned new-agent thread position=%s source=%s reason_present=%s",
        thread_position,
        thread_source,
        bool(spawn_reason),
    )
    return thread_id, thread_position, spawn_reason


# =============================================================================
# SYSTEM EVIDENCE HELPER (real data for onboard response)
# =============================================================================

def _get_system_evidence() -> dict:
    """Compute system activity summary from real data.

    Iterates in-memory agent_metadata and loaded monitors.
    No DB calls — fast, read-only, graceful fallback.
    """
    try:
        counts = {"active": 0, "paused": 0, "archived": 0, "other": 0}
        total_checkins = 0
        pauses_issued = 0

        for _aid, meta in mcp_server.agent_metadata.items():
            status = getattr(meta, "status", None)
            if status in counts:
                counts[status] += 1
            else:
                counts["other"] += 1
            total_checkins += getattr(meta, "total_updates", 0) or 0

            # Count pause lifecycle events
            for evt in getattr(meta, "lifecycle_events", []) or []:
                evt_type = evt.get("event") if isinstance(evt, dict) else None
                if evt_type in ("paused", "pause"):
                    pauses_issued += 1

        # Aggregate verdict distribution from loaded monitors
        verdicts: dict[str, int] = {}
        for _mid, monitor in mcp_server.monitors.items():
            for entry in getattr(monitor, "decision_history", []) or []:
                action = entry.get("action") if isinstance(entry, dict) else None
                if action:
                    verdicts[action] = verdicts.get(action, 0) + 1

        # Count dialectic sessions (if accessible)
        dialectic_sessions = 0
        try:
            if hasattr(mcp_server, "dialectic_sessions"):
                dialectic_sessions = len(mcp_server.dialectic_sessions)
        except Exception:
            pass

        result = {
            "agents": {k: v for k, v in counts.items() if v > 0},
            "total_checkins": total_checkins,
        }
        if verdicts:
            result["verdicts"] = verdicts
        if pauses_issued:
            result["pauses_issued"] = pauses_issued
        if dialectic_sessions:
            result["dialectic_sessions"] = dialectic_sessions
        return result
    except Exception:
        return {}

# =============================================================================
# DATE CONTEXT HELPER (only used by onboard handler)
# =============================================================================

def _get_date_context() -> dict:
    """Generate date context for onboard response (replaces separate date-context MCP)."""
    now = datetime.now()
    from datetime import timezone
    utc_now = datetime.now(timezone.utc)
    return {
        "full": now.strftime('%B %d, %Y'),
        "short": now.strftime('%Y-%m-%d'),
        "compact": now.strftime('%Y%m%d'),
        "iso": now.isoformat(),
        "iso_utc": utc_now.isoformat().replace('+00:00', 'Z'),
        "year": now.strftime('%Y'),
        "month": now.strftime('%B'),
        "weekday": now.strftime('%A'),
    }


def _infer_model_type_from_signals(explicit_model_type: Optional[str]) -> Optional[str]:
    """Infer model type from transport User-Agent when caller omits model_type."""
    if explicit_model_type:
        return explicit_model_type
    try:
        from ..context import get_session_signals
        signals = get_session_signals()
        ua = (signals.user_agent or "").lower() if signals else ""
        if not ua:
            return explicit_model_type

        # Prefer Codex-specific matches first.
        if re.search(r"gpt[-\s_]?5\.3", ua) and "codex" in ua:
            return "gpt-5.3-codex"
        if re.search(r"gpt[-\s_]?5\.4", ua) and "codex" in ua:
            return "gpt-5.4-codex"
        if re.search(r"gpt[-\s_]?5", ua) and "codex" in ua:
            return "gpt-5-codex"
        if "codex" in ua:
            return "codex"
        if "gpt" in ua or "openai" in ua or "chatgpt" in ua:
            return "gpt"
        if "claude" in ua or "anthropic" in ua:
            return "claude"
        if "gemini" in ua or "google" in ua:
            return "gemini"
    except Exception:
        pass
    return explicit_model_type


def _model_family(model_type: Optional[str]) -> Optional[str]:
    if not model_type:
        return None
    raw = model_type.lower()
    if "gpt" in raw or "openai" in raw or "chatgpt" in raw or "codex" in raw:
        return "gpt"
    if "claude" in raw or "anthropic" in raw:
        return "claude"
    if "gemini" in raw or "google" in raw:
        return "gemini"
    return None


def _should_rebadge_agent_id(current_agent_id: Optional[str], model_type: Optional[str], client_hint: Optional[str]) -> bool:
    """Return True when legacy structured IDs clearly mismatch current runtime."""
    if not current_agent_id or not model_type:
        return False
    aid = current_agent_id.lower()
    family = _model_family(model_type)
    if family == "gpt" and ("gpt" not in aid and "codex" not in aid):
        return True
    if family == "claude" and "claude" not in aid:
        return True
    if family == "gemini" and "gemini" not in aid:
        return True
    if family == "gpt" and "claude" in aid:
        return True
    if family == "claude" and ("gpt" in aid or "codex" in aid):
        return True
    if client_hint and client_hint.lower() == "cursor" and "claude_code" in aid and family == "gpt":
        return True
    return False


async def _persist_rebadged_agent_id(agent_uuid: str, new_agent_id: str) -> None:
    """Best-effort sync of refreshed structured agent_id to memory + DB.

    Updates both `agent_id` and `public_agent_id` in the in-memory metadata
    so lifecycle events and any other readers of `meta.agent_id` see the
    current identity — not the stale pre-rebadge value.
    """
    try:
        if agent_uuid in mcp_server.agent_metadata:
            meta = mcp_server.agent_metadata[agent_uuid]
            meta.agent_id = new_agent_id
            meta.public_agent_id = new_agent_id
    except Exception:
        pass
    try:
        db = get_db()
        await db.upsert_identity(
            agent_id=agent_uuid,
            api_key_hash="",
            metadata={"public_agent_id": new_agent_id, "agent_id": new_agent_id},
        )
    except Exception as e:
        logger.debug(f"[ONBOARD] Could not persist rebadged agent_id: {e}")


async def _collect_identity_aliases(
    agent_uuid: str,
    *,
    primary_agent_id: Optional[str] = None,
    label: Optional[str] = None,
) -> set[str]:
    """Collect acceptable aliases for one canonical UUID."""
    aliases = {str(agent_uuid)}
    for value in (primary_agent_id, label):
        if value:
            aliases.add(str(value))

    try:
        meta = mcp_server.agent_metadata.get(agent_uuid)
        if meta:
            for attr in ("public_agent_id", "structured_id", "label"):
                value = getattr(meta, attr, None)
                if value:
                    aliases.add(str(value))
    except Exception:
        pass

    try:
        from .shared import _session_identities

        for binding in _session_identities.values():
            if binding.get("bound_agent_id") == agent_uuid or binding.get("agent_uuid") == agent_uuid:
                for key in ("display_agent_id", "public_agent_id", "agent_label", "label"):
                    value = binding.get(key)
                    if value:
                        aliases.add(str(value))
    except Exception:
        pass

    try:
        db = get_db()
        identity = await db.get_identity(agent_uuid)
        metadata = getattr(identity, "metadata", None) or {}
        for key in ("public_agent_id", "agent_id", "structured_id", "label"):
            value = metadata.get(key)
            if value:
                aliases.add(str(value))
    except Exception:
        pass

    return aliases

# =============================================================================
# TOOL HANDLER (replaces identity() tool)
# =============================================================================

def _label_write_allowed(agent_uuid: Optional[str]) -> bool:
    """May this request rename ``agent_uuid``? Renaming writes to the agent,
    so it needs the proof that receiving its credentials needs
    (identity/credential_issuance.py); a caller matched by inference may not."""
    from .credential_issuance import credentials_issuable, log_withheld

    allowed, basis = credentials_issuable(agent_uuid)
    if not allowed:
        log_withheld("identity(name)", agent_uuid, basis)
    return allowed


async def _recorded_identity_pin_scope(
    agent_uuid: str,
) -> tuple[Optional[str], Optional[str], bool]:
    """The ``(model_type, client_hint, ok)`` an identity was onboarded with.

    ``ok`` is True only when the durable identity record's metadata dict was
    read cleanly; on a database failure or missing metadata record ``ok`` is
    False so OAuth ``bind_session`` fails closed rather than refreshing only an
    unscoped pin and leaving a sibling chat's scoped pin active.
    """
    try:
        record = await get_db().get_identity(agent_uuid)
    except Exception as e:
        logger.warning(f"[BIND_SESSION] pin scope lookup failed: {e}")
        return None, None, False
    metadata = getattr(record, "metadata", None)
    if not isinstance(metadata, dict):
        return None, None, False
    raw_model = metadata.get("model_type")
    raw_hint = metadata.get("client_hint")
    model_val = raw_model if isinstance(raw_model, str) and raw_model.strip() else None
    hint_val = raw_hint if isinstance(raw_hint, str) and raw_hint.strip() else None
    return model_val, hint_val, True


def _onboard_key_source(derived_source: Optional[str], arguments: Dict[str, Any]) -> Optional[str]:
    """The source of the onboard's base key, seen through a REST injection.

    The REST route copies the current onboard pin (or ``oauth:<client>``) into
    ``client_session_id`` when the caller sent no session of its own, and flags
    the value as transport-injected with the source it came from. Deriving
    again here then reports ``explicit_client_session_id`` / ``_scoped``, which
    would let a fresh onboard reuse the pinned agent's key as its thread seed
    or scope ``oauth:<client>:<model>`` away from the canonical ``oauth:<client>``
    pin base. The underlying injected source is what this onboard stands on.
    """
    try:
        from ..context import get_csid_injected_source, get_csid_transport_injected
        injected_source = get_csid_injected_source()
        if (
            arguments.get("client_session_id")
            and get_csid_transport_injected()
            and injected_source in ("pinned_onboard_session", "oauth_client_id")
        ):
            return injected_source
    except Exception:
        pass
    return derived_source


async def _choose_fresh_persist_session_key(session_key: str, agent_uuid: str) -> str:
    """Select the session key to persist for a newly created identity (#2707).

    When ``session_key`` was already bound to another agent (or is another
    agent's stable id), persist under the new agent's own ``client_session_id``
    so a ``force_new`` mint does not collide with or hydrate handles from the
    previous agent's session; when ``session_key`` is a fresh transport key
    that just bound to this agent, persist under ``session_key`` so the
    transport retains its durable PostgreSQL session row.
    """
    from .persistence import _REDIS_WRITE_TIMEOUT, _cache_session, _get_redis
    from .shared import _session_identities, make_client_session_id
    from .stable_session import classify as _csid_kind, verifies_for as _csid_verifies

    own_session_key = make_client_session_id(agent_uuid)
    from .session import oauth_bare_key_disallowed
    if not session_key or session_key == own_session_key or oauth_bare_key_disallowed(session_key):
        return own_session_key

    sk_entry = _session_identities.get(session_key)
    sk_foreign_stable = (
        (_csid_kind(session_key) == "keyed" and not _csid_verifies(session_key, agent_uuid))
        or (
            _csid_kind(session_key) == "legacy"
            and session_key != f"agent-{str(agent_uuid).lower()[:12]}"
        )
    )
    sk_redis_conflict = False
    try:
        rc = _get_redis()
        if rc is not None:
            rc_entry = await asyncio.wait_for(
                rc.get(session_key), timeout=_REDIS_WRITE_TIMEOUT
            )
            if isinstance(rc_entry, dict):
                rc_owner = (
                    rc_entry.get("agent_uuid")
                    or rc_entry.get("bound_agent_id")
                    or rc_entry.get("agent_id")
                )
                if rc_owner and rc_owner != agent_uuid:
                    sk_redis_conflict = True
    except Exception:
        pass

    sk_pg_conflict = False
    pg_owner = None
    try:
        db = get_db()
        if db is not None:
            from .resolution import _pg_session_is_resumable
            pg_sess = await db.get_session(session_key)
            pg_owner = (
                getattr(pg_sess, "agent_id", None)
                if _pg_session_is_resumable(pg_sess)
                else None
            )
            if pg_owner and pg_owner != agent_uuid:
                sk_pg_conflict = True
    except Exception:
        pass

    sk_bound_to_new = (
        not sk_foreign_stable
        and not sk_redis_conflict
        and not sk_pg_conflict
        and isinstance(sk_entry, dict)
        and (sk_entry.get("bound_agent_id") or sk_entry.get("agent_uuid")) == agent_uuid
    )
    if not sk_bound_to_new:
        own_entry = _session_identities.get(own_session_key)
        own_bound = (
            isinstance(own_entry, dict)
            and (own_entry.get("bound_agent_id") or own_entry.get("agent_uuid")) == agent_uuid
        )
        if (
            isinstance(sk_entry, dict)
            and (sk_entry.get("bound_agent_id") or sk_entry.get("agent_uuid")) == agent_uuid
        ):
            if sk_pg_conflict and not sk_redis_conflict and pg_owner:
                await _cache_session(session_key, str(pg_owner), mint_guard=False)
            if sk_redis_conflict or sk_pg_conflict or sk_foreign_stable:
                _session_identities.pop(session_key, None)
            if not own_bound:
                await _cache_session(
                    own_session_key,
                    agent_uuid,
                    display_agent_id=sk_entry.get("display_agent_id") or sk_entry.get("public_agent_id"),
                    label=sk_entry.get("agent_label") or sk_entry.get("label"),
                    spawn_reason=sk_entry.get("spawn_reason"),
                    mint_guard=True,
                )
    return session_key if sk_bound_to_new else own_session_key


async def handle_identity_v2(
    arguments: Dict[str, Any],
    session_key: str,
    model_type: Optional[str] = None
) -> Dict[str, Any]:
    """
    identity() tool handler - simplified.

    Usage:
        identity(client_session_id=...)           -> your UUID and label
        identity(client_session_id=..., name="X") -> sets your label to X

    A call that reaches here without resolving an existing agent creates one,
    and handle_identity_adapter persists it before answering. Under strict
    identity the adapter answers a call with no proof signal itself; such a
    call gets here only when force_new asked for the mint.
    A call that carried a signal resolving to no agent still gets here.

    This tool does NOT look up other agents. Use agent(action='get') for that.
    """
    # Resolve session to identity (lazy — doesn't persist yet).
    # Name-claim was removed 2026-04-17: `name` is now a cosmetic label,
    # set via set_agent_label after the session resolves normally.
    name = arguments.get("name")

    # Pass model_type to generate proper agent_id (model+date format).
    # force_new rides through (#2692): the adapter skipped the session-key
    # resume for it, so the resolver must skip its lookups too, or a key that
    # already maps to an agent (or a session id the resolver refuses) would
    # answer a request for a fresh identity.
    identity = await resolve_session_identity(
        session_key,
        persist=False,
        model_type=model_type or arguments.get("model_type"),
        force_new=coerce_bool(arguments.get("force_new"), default=False),
    )
    agent_id = identity.get("agent_id", identity["agent_uuid"])
    agent_uuid = identity["agent_uuid"]
    persisted = identity.get("persisted", False)

    # Set label if requested (this will persist the agent). Renaming is a
    # write on the agent, so a caller matched only by inference may not do it
    # (identity/credential_issuance.py); its response also withholds credentials.
    if name and not identity.get("created") and not _label_write_allowed(agent_uuid):
        name = None
    if name:
        label_session_key = (
            await _choose_fresh_persist_session_key(session_key, agent_uuid)
            if identity.get("created")
            else session_key
        )
        success = await set_agent_label(agent_uuid, name, session_key=label_session_key)
        if success:
            identity["label"] = name
            identity["label_set"] = True
            persisted = True  # set_agent_label calls ensure_agent_persisted

    display_name = identity.get("label")  # label is stored internally, exposed as display_name
    return {
        "success": True,
        "agent_id": agent_id,  # model+date format (e.g., "Claude_Opus_20251227")
        "agent_uuid": agent_uuid,  # internal UUID
        "display_name": display_name,  # user-chosen name (three-tier identity)
        "label": display_name,  # DEPRECATED alias for display_name (backward compat)
        "bound": True,
        "persisted": persisted,
        "source": identity.get("source"),
        "created": identity.get("created", False),
        "identity_resolution_outcome": identity.get("identity_resolution_outcome"),
        "message": f"Identity: {display_name or agent_id}",
    }

# =============================================================================
# DECORATOR-COMPATIBLE ADAPTER
# =============================================================================

def _resolve_response_client_hint(arguments: Optional[Dict[str, Any]]) -> Optional[str]:
    """Resolve client_hint for the response harness_context, matching onboard().

    identity() previously reported ``harness_context.harness_type="unknown"``
    on resume because its response builders received only
    ``arguments.get("client_hint")`` — callers rarely repeat the hint on a
    resume. onboard() falls back to the transport-bound hint
    (handle_onboard_adapter, see get_context_client_hint). Mirror that
    fallback so the descriptive harness_context is consistent across the two
    surfaces within one session. Response-shape only — never feeds the
    continuity-token pin or assurance tier.
    """
    hint = (arguments or {}).get("client_hint")
    if not hint or hint == "unknown":
        try:
            from ..context import get_context_client_hint
            hint = get_context_client_hint() or hint
        except Exception:
            pass
    return hint


def _build_identity_diag_payload_for_request(
    arguments: Dict[str, Any],
    model_type: Optional[str],
    *,
    agent_uuid: str,
    agent_id: str,
    label: Optional[str],
    status: str,
    identity_resolution_outcome: Optional[str] = None,
    provisional_lineage: bool = False,
    lineage_state: Optional[str] = None,
) -> Dict[str, Any]:
    """Build the standard identity-success diag payload for `arguments` + `model_type`.

    Extracted from handle_identity_adapter so per-PATH resolvers can produce
    the same payload shape without the inner-function closure.

    Fast-path callers (monitor cache, archived warning) MUST omit
    ``lineage_state`` (default ``None``) — those paths skip the DB read
    that would derive it. Slow paths derive via
    ``derive_lineage_state(read_lineage_state(uuid))``.
    """
    from .shared import make_client_session_id

    from .credential_issuance import WITHHELD_HINT, credentials_issuable, log_withheld

    stable_session_id = make_client_session_id(agent_uuid)
    try:
        from ..context import get_session_resolution_source, get_session_proof_origin
        continuity_source = get_session_resolution_source()
        proof_origin = get_session_proof_origin()
    except Exception:
        continuity_source = None
        proof_origin = None
    continuity_support = continuity_token_support_status()
    issuable, basis = credentials_issuable(agent_uuid)
    continuity_token = create_continuity_token(
        agent_uuid,
        stable_session_id,
        model_type=model_type,
        client_hint=arguments.get("client_hint"),
    ) if issuable else None
    if not issuable:
        log_withheld("identity", agent_uuid, basis)
    payload = build_identity_diag_payload(
        agent_uuid=agent_uuid,
        agent_id=agent_id,
        display_name=label,
        client_session_id=stable_session_id if issuable else None,
        continuity_source=continuity_source,
        continuity_support=continuity_support,
        continuity_token=continuity_token,
        identity_status=status,
        identity_resolution_outcome=identity_resolution_outcome,
        provisional_lineage=provisional_lineage,
        lineage_state=lineage_state,
        client_hint=_resolve_response_client_hint(arguments),
        model_type=model_type,
        proof_origin=proof_origin,
    )
    if not issuable:
        payload["credentials_withheld"] = {"basis": basis, "hint": WITHHELD_HINT}
    return payload


def _identity_success_for_request(
    arguments: Dict[str, Any],
    payload: Dict[str, Any],
    *,
    agent_uuid: Optional[str] = None,
) -> Sequence[TextContent]:
    """Wrap an identity payload in a lite success response.

    Extracted from handle_identity_adapter. Does NOT mutate `arguments`.
    """
    response_arguments = dict(arguments)
    response_arguments["lite_response"] = True
    return success_response(payload, agent_id=agent_uuid, arguments=response_arguments)


def _schedule_path0_audit_write(write: Any) -> None:
    """Run a PATH 0 observation write off the request thread.

    The audit JSONL append takes a blocking ``flock`` and ``fsync``; the
    monitor-cache fast path must never wait on it. Hand it to the default
    executor without awaiting; with no running loop, write inline.
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        write()
        return
    try:
        loop.run_in_executor(None, write)
    except Exception as exc:
        # Executor shutting down or out of threads: drop the observation.
        # Telemetry must never change whether a resume is accepted.
        logger.debug(f"[PATH0_TOKEN] observation dropped, executor refused: {exc}")


def _observe_path0_token_accept(
    arguments: Dict[str, Any],
    agent_uuid: str,
    *,
    resume_source: str,
) -> Optional[Dict[str, Any]]:
    """Record and surface the age of the token that proved a PATH 0 resume.

    Observation only: it never changes acceptance. Whether an expired-but-signed
    token still proves ownership here is decided by ``proven_token_agent_uuid``
    (accepted and logged under ``UNITARES_EXPIRED_TOKENS=log``, refused under
    ``refuse``). Returns the caller-facing
    ``continuity_token_freshness`` block, or None when no token proved
    ownership (substrate attestation, or no token at all).
    """
    token = arguments.get("continuity_token")
    if not token:
        return None
    try:
        from .session import continuity_token_freshness
        fresh = continuity_token_freshness(str(token))
    except Exception:
        return None
    if fresh is None:
        return None
    def _write() -> None:
        try:
            from src.audit_log import audit_logger
            audit_logger.log_path0_token_accept_observed(
                agent_uuid=agent_uuid,
                resume_source=resume_source,
                **fresh,
            )
        except Exception as exc:  # pragma: no cover - defensive
            logger.debug(f"[PATH0_TOKEN] observation write failed (non-fatal): {exc}")

    _schedule_path0_audit_write(_write)
    block: Dict[str, Any] = {
        "expired": fresh["expired"],
        "token_age_seconds": fresh["token_age_seconds"],
    }
    if fresh["expired"]:
        block["seconds_past_exp"] = fresh["seconds_past_exp"]
        block["note"] = (
            "This continuity_token is expired (or carries no valid expiry). It was still accepted "
            "as ownership proof for this same-process rebind; use the fresh "
            "continuity_token returned in this response from now on."
        )
    return block


async def _try_resume_by_agent_uuid_direct(
    arguments: Dict[str, Any],
    *,
    resume: bool,
    base_session_key: str,
    model_type: Optional[str],
) -> Optional[Sequence[TextContent]]:
    """PATH 0: Resolve identity directly by agent_uuid when supplied.

    Returns a TextContent response if this path handled the request, or None
    to let the dispatcher continue to the session-key pipeline. Order of
    attempts within the path is preserved exactly from the pre-refactor
    implementation so behavior is unchanged:

      1. Part C ownership gate (strict/log/off modes)
      2. Monitor-cache fast path (anyio-deadlock-safe, no DB)
      3. DB-backed verification (exists + active)

    Never creates a ghost — missing/archived UUIDs return explicit errors.
    """
    _direct_uuid = arguments.get("agent_uuid")
    if not isinstance(_direct_uuid, str) or not _direct_uuid.strip():
        return None
    # A named UUID always goes through the ownership check below. The /mcp/
    # schema fills an omitted `resume` with False, so keying this on `resume`
    # let identity(agent_uuid=X) skip the check and mint a second agent. Only
    # an explicit force_new, a request for a different agent, steps past it,
    # and only when the caller did not also send a true `resume`. Read from
    # the arguments, coerced: REST fills no default, so `resume` there is True
    # when omitted, and a string "false" would otherwise be truthy.
    if coerce_bool(arguments.get("force_new"), default=False) and not coerce_bool(
        arguments.get("resume"), default=False
    ):
        return None

    # Identity Honesty Part C: PATH 0 must prove UUID ownership.
    # Bare agent_uuid without a matching signed continuity_token would
    # let any caller resurrect any known UUID — effectively making UUIDs
    # lookup keys in disguise (invariant #4 violation). Require a token
    # whose `aid` claim matches the requested UUID.
    _partc_token_aid = None
    if arguments.get("continuity_token"):
        _partc_token_aid = proven_token_agent_uuid(
            str(arguments["continuity_token"]), route="path0_handler"
        )
    _partc_owned = _partc_token_aid == _direct_uuid

    # S19 substrate-attestation gate (PR3e): when the resume request arrives
    # over UDS (peer_pid set by PeerCredHTTPProtocol) AND the UUID has a
    # core.substrate_claims row, kernel-attested peer match is treated as
    # ownership proof equivalent to the continuity_token. Verification
    # rejection short-circuits to an explicit error pointing at the cause
    # (label/exec/start-time mismatch). HTTP requests (peer_pid is None)
    # and non-substrate UUIDs (no claim row) fall through unchanged.
    if not _partc_owned:
        try:
            from ..context import get_session_signals
            _signals = get_session_signals()
            _peer_pid = _signals.peer_pid if _signals else None
            if _peer_pid is not None:
                from src.substrate.handler_gate import verify_substrate_at_resume
                _substrate_result = await verify_substrate_at_resume(
                    _direct_uuid, _peer_pid,
                )
                if _substrate_result is not None:
                    if _substrate_result.accepted:
                        _partc_owned = True
                        logger.info(
                            "[SUBSTRATE_VERIFIED] %s... via UDS peer attestation "
                            "(pid=%d)", _direct_uuid[:8], _peer_pid,
                        )
                        # The stable session may still carry the fingerprint
                        # it was first bound with (HTTP, before this resident
                        # moved to UDS); take the attested caller's instead.
                        from .shared import make_client_session_id
                        from .persistence import schedule_attested_bind_fingerprint_refresh
                        schedule_attested_bind_fingerprint_refresh(
                            make_client_session_id(_direct_uuid), _direct_uuid,
                        )
                    else:
                        # Verification fired and rejected — return an
                        # explicit error naming the failure mode rather
                        # than falling through to the generic strict-mode
                        # message. The specific reason helps operators
                        # diagnose deployment issues (label mismatch,
                        # binary substitution, PID reuse).
                        return error_response(
                            _substrate_result.reason,
                            recovery={
                                "reason": _substrate_result.failure_code,
                                "agent_uuid": _direct_uuid,
                                "hint": (
                                    "Substrate-anchored UUIDs require "
                                    "kernel-attested peer match over UDS. "
 "."
                                ),
                            },
                        )
        except Exception as _exc:
            # Defense-in-depth: handler_gate is designed to fail-closed
            # within itself. This except catches truly unexpected errors
            # (e.g., import failures) and falls through to the existing
            # strict-mode behavior. Never default-accepts.
            logger.warning(
                "[SUBSTRATE_GATE] unexpected error for %s...: %s",
                _direct_uuid[:8], _exc, exc_info=True,
            )

    # A token bound to this UUID or a verified substrate attestation lets this
    # request receive the agent's credentials (credential_issuance.py). Without
    # either, the agent comes from a bare UUID claim (allowed only outside
    # strict mode), and a caller-asserted session derived earlier in the
    # request must not vouch for it.
    try:
        from ..context import set_credential_proof_uuid, set_session_proof_origin
        if _partc_owned:
            set_credential_proof_uuid(_direct_uuid)
        else:
            set_session_proof_origin("server_inferred")
    except Exception:
        pass

    if not _partc_owned:
        from config.governance_config import identity_strict_mode
        _partc_mode = identity_strict_mode()
        from .session import (
            EXPIRED_TOKEN_REFUSAL_HINT,
            EXPIRED_TOKEN_REFUSAL_MESSAGE,
            EXPIRED_TOKEN_REFUSAL_REASON,
            token_expired_for_agent,
        )
        _expired_own_token = token_expired_for_agent(
            arguments.get("continuity_token"), _direct_uuid,
        )
        if _partc_mode == "strict":
            if _expired_own_token:
                # The token is this agent's and verifies, but it has expired
                # and UNITARES_EXPIRED_TOKENS=refuse. A new token comes from
                # resuming by the saved client_session_id, not from the
                # anchor's old token. This is the agent's own stale proof,
                # not a hijack attempt, so no identity_hijack_suspected event
                # (the middleware's expired-own-token branch does the same).
                return error_response(
                    EXPIRED_TOKEN_REFUSAL_MESSAGE,
                    recovery={
                        "reason": EXPIRED_TOKEN_REFUSAL_REASON,
                        "agent_uuid": _direct_uuid,
                        "hint": EXPIRED_TOKEN_REFUSAL_HINT,
                    },
                )
            await _emit_identity_hijack_event(_direct_uuid, "strict", _partc_token_aid)
            return error_response(
                (
                    "Bare agent_uuid resume is not permitted. Include "
                    "continuity_token (bound to this UUID) or call "
                    "identity(force_new=true) / onboard(force_new=true) to create a new identity."
                ),
                recovery={
                    "reason": "bare_uuid_resume_denied",
                    "agent_uuid": _direct_uuid,
                    "hint": (
                        "Resident agents should load continuity_token from their "
                        "anchor file and pass it on every identity() call."
                    ),
                },
            )
        elif _partc_mode == "log" and _expired_own_token:
            # The caller's own token, expired under refuse mode: stale proof,
            # not a hijack attempt, so no hijack broadcast.
            logger.warning(
                "[IDENTITY_STRICT] Would reject PATH 0: agent_uuid=%s... presented "
                "an expired continuity_token. Resume by the saved client_session_id "
                "to get a fresh one.",
                _direct_uuid[:8],
            )
        elif _partc_mode == "log":
            logger.warning(
                "[IDENTITY_STRICT] Would reject PATH 0: agent_uuid=%s... without "
                "matching continuity_token (token_aid=%s). Caller would fork a "
                "session bound to a UUID it has not proven it owns. Upgrade caller "
                "to pass continuity_token.",
                _direct_uuid[:8],
                (_partc_token_aid[:8] + "...") if _partc_token_aid else "none",
            )
            await _emit_identity_hijack_event(_direct_uuid, "log", _partc_token_aid)
        # mode == "off": unchanged behavior, no log, no broadcast

    # PATH 0 FAST: if the UUID has a live in-process monitor, trust it
    # and skip DB verification entirely. Anyio-deadlock-safe (no awaits).
    # Rationale: monitors are loaded at startup for all persisted agents,
    # so a hit here means the agent is known to governance. Worst case
    # is we briefly serve an agent that was just archived, which the
    # next full check-in will surface via the archival log path.
    #
    # This is the structural fix for the 34-Watcher-fork incident:
    # transient governance slowness can't cascade into forks when
    # UUID-direct resume has a synchronous fallback.
    try:
        from ..shared import get_mcp_server
        srv = get_mcp_server()
        monitors = getattr(srv, "monitors", None) if srv is not None else None
        if monitors is not None and _direct_uuid in monitors:
            try:
                from ..context import update_context_agent_id, set_session_resolution_source
                update_context_agent_id(_direct_uuid)
                set_session_resolution_source("agent_uuid_direct_fastpath")
            except Exception:
                pass
            payload = _build_identity_diag_payload_for_request(
                arguments, model_type,
                agent_uuid=_direct_uuid,
                agent_id=_direct_uuid,
                label=None,
                status="resumed",
                identity_resolution_outcome="resumed",
            )
            payload.update({
                "resumed": True,
                "resumed_by_uuid": True,
                "source": "monitor_cache",
                "message": f"Resumed identity {_direct_uuid[:12]}... via in-process monitor cache",
            })
            if _partc_token_aid == _direct_uuid:
                _freshness = _observe_path0_token_accept(
                    arguments, _direct_uuid, resume_source="monitor_cache"
                )
                if _freshness is not None:
                    payload["continuity_token_freshness"] = _freshness
            if _partc_owned and isinstance(base_session_key, str) and base_session_key.startswith("oauth:"):
                from .session import oauth_bare_key_disallowed
                if not oauth_bare_key_disallowed(base_session_key):
                    from .persistence import schedule_attested_bind_fingerprint_refresh
                    schedule_attested_bind_fingerprint_refresh(base_session_key, _direct_uuid)
            return _identity_success_for_request(arguments, payload, agent_uuid=_direct_uuid)
    except Exception:
        # Any fast-path failure falls through to the DB-backed slow path.
        pass

    exists = await _agent_exists_in_postgres(_direct_uuid)
    if not exists:
        return error_response(
            f"Agent UUID {_direct_uuid[:12]}... not found",
            recovery={"reason": "uuid_not_found", "agent_uuid": _direct_uuid},
        )
    status = await _get_agent_status(_direct_uuid)
    if status != "active":
        return error_response(
            f"Agent UUID {_direct_uuid[:12]}... is not active (status={status})",
            recovery={"reason": "uuid_not_found", "agent_uuid": _direct_uuid, "status": status},
        )
    agent_id = await _get_agent_id_from_metadata(_direct_uuid) or _direct_uuid
    label = await _get_agent_label(_direct_uuid)
    # Update label if requested
    requested_name = arguments.get("name")
    if requested_name and requested_name != label and _label_write_allowed(_direct_uuid):
        if await set_agent_label(_direct_uuid, requested_name, session_key=base_session_key):
            label = requested_name
    # Bind the caller's session to this agent only when the request proved it
    # owns the agent: a bare UUID claim (allowed outside strict mode) must not
    # leave the caller's key resolving to the agent on later calls.
    from .credential_issuance import credentials_issuable as _issuable
    from .session import oauth_bare_key_disallowed

    _is_oauth_path0_key = isinstance(base_session_key, str) and base_session_key.startswith("oauth:")
    if (
        _issuable(_direct_uuid)[0]
        and not oauth_bare_key_disallowed(base_session_key)
        and (not _is_oauth_path0_key or _partc_owned)
    ):
        await _cache_session(base_session_key, _direct_uuid, display_agent_id=agent_id)
        if _is_oauth_path0_key:
            try:
                from .session import attach_oauth_bind_ip_ua, maybe_refresh_oauth_bind_ip_ua
                _path0_db = get_db()
                _path0_ident = await _path0_db.get_identity(_direct_uuid)
                if _path0_ident:
                    _path0_info = attach_oauth_bind_ip_ua(base_session_key, {})
                    await maybe_refresh_oauth_bind_ip_ua(
                        _path0_db, base_session_key, _path0_ident.identity_id, _path0_info
                    )
            except Exception:
                pass
    try:
        from ..context import update_context_agent_id, set_session_resolution_source
        update_context_agent_id(_direct_uuid)
        set_session_resolution_source("agent_uuid_direct")
    except Exception:
        pass
    # R2 PR 3: surface provisional_lineage + lineage_state on the slow
    # PATH 0 resume. Slow path is already DB-bound, so the
    # `read_lineage_state` read is in budget and lets us derive
    # lineage_state from the same row (single round-trip, consistent
    # snapshot). Council fix: identity() now matches onboard()'s
    # field surface.
    _r2_prov = False
    _r2_state: Optional[str] = None
    try:
        _row = await get_db().read_lineage_state(_direct_uuid)
        if isinstance(_row, dict):
            _r2_prov = bool(_row.get("provisional_lineage"))
            from src.identity.lineage_lifecycle import derive_lineage_state
            _r2_state = derive_lineage_state(_row)
    except Exception:
        pass
    payload = _build_identity_diag_payload_for_request(
        arguments, model_type,
        agent_uuid=_direct_uuid,
        agent_id=agent_id,
        label=label,
        status="resumed",
        identity_resolution_outcome="resumed",
        provisional_lineage=_r2_prov,
        lineage_state=_r2_state,
    )
    payload.update({
        "resumed": True,
        "resumed_by_uuid": True,
        "message": f"Welcome back! Resumed identity '{label or agent_id}' via UUID",
    })
    if _partc_token_aid == _direct_uuid:
        _freshness = _observe_path0_token_accept(
            arguments, _direct_uuid, resume_source="db"
        )
        if _freshness is not None:
            payload["continuity_token_freshness"] = _freshness
    return _identity_success_for_request(arguments, payload, agent_uuid=_direct_uuid)


def _middleware_identity_for_session(
    arguments: Dict[str, Any],
    base_session_key: str,
) -> Optional[Dict[str, Any]]:
    """Return dispatch-resolved identity when it belongs to this session."""
    if not arguments:
        return None
    identity = arguments.get("_middleware_identity_result")
    if not isinstance(identity, dict):
        return None
    if arguments.get("_middleware_identity_session_key") != base_session_key:
        return None
    return dict(identity)


async def _try_resume_by_session_key(
    arguments: Dict[str, Any],
    *,
    base_session_key: str,
    force_new: bool,
    resume: bool,
    token_agent_uuid: Optional[str],
    model_type: Optional[str],
    resolved_identity: Optional[Dict[str, Any]] = None,
) -> "tuple[Optional[Sequence[TextContent]], Optional[Dict[str, Any]]]":
    """STEP 1: Resolve identity under the base session key.

    Returns `(response, existing_identity)`. `response` is non-None when:
      - A resume succeeded (returns the success payload)
      - `resolve_session_identity` reported `resume_failed` (returns error)
      - The session maps to an archived agent (returns warning payload)
    Returns `(None, existing_identity)` when the caller should fall through
    to create-via-handle_identity_v2. `existing_identity` is also returned so
    the dispatcher can apply the "skip auto-bind on archived" guard downstream.
    """
    if force_new:
        return None, None

    existing_identity = resolved_identity
    if existing_identity is None:
        existing_identity = await resolve_session_identity(
            base_session_key, persist=False, resume=resume,
            token_agent_uuid=token_agent_uuid,
        )

    # Token-based resume failed — agent not found or not active.
    # S21-a: distinguish session_resolve_miss (PATH 2 fail-closed, no existing
    # session row) from token-rebind failures. The former is the normal path
    # for a fresh session and should fall through to create-finisher exactly
    # as a `created=True` shape did before; the latter remains an error.
    if existing_identity.get("resume_failed"):
        if existing_identity.get("error") == "session_resolve_miss":
            return None, existing_identity
        return (
            error_response(
                existing_identity.get("message", "Could not resume identity"),
                recovery={
                    "reason": "resume_failed",
                    "token_agent_uuid": existing_identity.get("token_agent_uuid"),
                    "hint": "Call start_session(force_new=true) to create a new identity.",
                },
            ),
            existing_identity,
        )

    if existing_identity.get("created"):
        # Not an existing agent — fall through to create-finisher.
        return None, existing_identity

    # EXISTING AGENT FOUND under base key (only happens when resume=True)
    agent_uuid = existing_identity.get("agent_uuid")
    agent_id = existing_identity.get("agent_id", agent_uuid)
    label = existing_identity.get("label")

    # FIX: Don't silently resume archived agents — warn the caller
    if existing_identity.get("archived"):
        logger.info(f"[IDENTITY] Found archived agent {agent_uuid[:8]}... — returning warning instead of silent resume")
        payload = _build_identity_diag_payload_for_request(
            arguments, model_type,
            agent_uuid=agent_uuid,
            agent_id=agent_id,
            label=label,
            status="archived",
            identity_resolution_outcome=existing_identity.get("identity_resolution_outcome") or "resumed",
        )
        payload.update({
            "archived": True,
            "resumed": False,
            "message": f"Session maps to archived agent '{label or agent_id}'. Use onboard() to reactivate or force_new=true for a fresh identity.",
            "hint": "start_session() will auto-reactivate this agent. force_new=true creates a new one.",
            "options": {
                "reactivate": "Call onboard() to resume this archived agent",
                "fresh": "Call identity(force_new=true) or onboard(force_new=true) for a new identity"
            }
        })
        return _identity_success_for_request(arguments, payload, agent_uuid=agent_uuid), existing_identity

    logger.info(f"[IDENTITY] Resuming existing agent {agent_uuid[:8]}... (explicit resume=true)")

    # Update label if requested, and only by a caller that proved ownership.
    if (
        arguments.get("name")
        and arguments.get("name") != label
        and _label_write_allowed(agent_uuid)
    ):
        success = await set_agent_label(agent_uuid, arguments.get("name"), session_key=base_session_key)
        if success:
            label = arguments.get("name")

    # R2 PR 3: surface provisional_lineage + lineage_state at top level.
    # Slow path is already DB-bound here (label set, etc.), so the row
    # read is in budget. The fast resume paths above (monitor cache,
    # archived warning) default to False / None — those callers can
    # re-query via `identity()` slow path if they need the flag.
    # Council fix: identity() now matches onboard()'s field surface.
    _r2_prov = False
    _r2_state: Optional[str] = None
    try:
        _row = await get_db().read_lineage_state(agent_uuid)
        if isinstance(_row, dict):
            _r2_prov = bool(_row.get("provisional_lineage"))
            from src.identity.lineage_lifecycle import derive_lineage_state
            _r2_state = derive_lineage_state(_row)
    except Exception:
        pass

    payload = _build_identity_diag_payload_for_request(
        arguments, model_type,
        agent_uuid=agent_uuid,
        agent_id=agent_id,
        label=label,
        status="resumed",
        identity_resolution_outcome=existing_identity.get("identity_resolution_outcome") or "resumed",
        provisional_lineage=_r2_prov,
        lineage_state=_r2_state,
    )
    payload.update({
        "resumed": True,
        "message": f"Welcome back! Resumed identity '{label or agent_id}'",
        "hint": "Use force_new=true to create a new identity instead"
    })
    return _identity_success_for_request(arguments, payload, agent_uuid=agent_uuid), existing_identity


def _has_valid_header_session(signals: Any) -> bool:
    """True when the request carries a non-inferred X-Session-ID or Mcp-Session-Id.

    Mirrors ``derive_session_key``, which ignores inferred shapes (``oauth:*``,
    IP:UA fingerprints, ``ua:*``, ``stdio:*``) in ``X-Session-ID`` so a spoofed
    header cannot elevate a ``server_inferred`` sibling pin into caller header
    proof.
    """
    from .credential_issuance import is_inferred_session_key
    from ..context import get_mcp_session_id

    x_sid = getattr(signals, "x_session_id", None) if signals else None
    if isinstance(x_sid, str) and x_sid.strip() and not is_inferred_session_key(x_sid.strip()):
        return True
    mcp_sid = (getattr(signals, "mcp_session_id", None) if signals else None) or get_mcp_session_id()
    if isinstance(mcp_sid, str) and mcp_sid.strip() and not is_inferred_session_key(mcp_sid.strip()):
        return True
    return False


def _identity_no_proof_refusal(*, name_requested: bool) -> Sequence[TextContent]:
    """The strict answer to identity() that proves nothing and asks for no mint.

    Nothing is created and no agent is named: the server cannot tell a process
    that never started a session from one that dropped its id on this call
    without naming a binding it only inferred. Recovery leads with the
    caller's own client_session_id, then the rebind for a process that lost
    it, and offers the mint only to a process that never called
    start_session: one that already holds an identity and mints again splits
    its work across two.
    """
    from src.mcp_handlers.identity_bootstrap import (
        DO_NOT_MINT_A_SECOND_IDENTITY,
        FRESH_MINT_STEP,
        REBIND_RETURNS_SESSION_ID,
        SET_DISPLAY_NAME_CALL,
        strict_identity_refusal_payload,
    )

    hint = (
        "This identity() call carried no proof of which agent is asking, so "
        "it names no agent and created none. If this process already called "
        "start_session, repeat with identity(client_session_id=<the id it "
        "returned>); if it no longer has that id but holds its uuid and "
        "continuity_token, " + REBIND_RETURNS_SESSION_ID + ". Only a process "
        "that never called start_session should start one: " + FRESH_MINT_STEP
    )
    if name_requested:
        hint += (
            " The display name was NOT saved: a name is a label for an agent "
            "you already are, not a request for a new one. Set it with "
            + SET_DISPLAY_NAME_CALL + ", or send it with the mint: "
            "start_session(force_new=true, name='YourName')."
        )
    surface_context = {
        "reason": "identity_call_without_proof",
        "bound": False,
        "minted": False,
    }
    if name_requested:
        surface_context["label_saved"] = False
    return success_response(strict_identity_refusal_payload(
        "identity",
        status="identity_required",
        hint=hint,
        next_step=(
            "identity(client_session_id=<the id start_session returned>) to "
            "read your binding; start_session(force_new=true) only if this "
            "process never called start_session."
        ),
        safe_options=(
            {
                "action": "read_own_binding",
                "call": "identity(client_session_id=<the id start_session returned>)",
                "when": "This process already called start_session.",
            },
            {
                "action": "rebind",
                "call": "identity(agent_uuid=..., continuity_token=..., resume=true)",
                "when": (
                    "This process lost its client_session_id but still holds "
                    "its uuid and continuity_token."
                ),
            },
            {
                "action": "start_fresh",
                "call": "start_session(force_new=true)",
                "when": "This process never called start_session on this server.",
            },
            {
                "action": "stay_read_only",
                "call": "check_working_state() or list_tools()",
                "when": (
                    "You only need to read; without your id "
                    "check_working_state answers unbound."
                ),
            },
        ),
        do_not=(
            "Do not repeat identity() without a client_session_id; it will "
            "be answered the same way.",
            DO_NOT_MINT_A_SECOND_IDENTITY,
        ),
        surface_context=surface_context,
    ))


@mcp_tool("identity", timeout=10.0, requires_identity="pre_onboard")
async def handle_identity_adapter(arguments: Dict[str, Any]) -> Sequence[TextContent]:
    """
    IDENTITY - Resolve this session's bound agent or set a cosmetic name.

    Pass client_session_id to read your own binding. mcp_tool registers only
    the first docstring line, so it is kept to one complete sentence.

    Simplified v2 implementation with 3 paths:
    - Redis cache (fast)
    - PostgreSQL lookup
    - Create new agent

    Optional: Pass name='...' to set your display name.
    Optional: Pass model_type='...' to create distinct identity per model.
    Optional: Pass resume=false to force a new identity (with predecessor link);
              with agent_uuid it does not skip the ownership check.
    Optional: Pass force_new=true to create new identity with no predecessor link.
    Optional: Pass agent_uuid='...' plus a matching continuity_token to rebind
              a known identity. Bare UUID resume is hijack-shaped under strict
              identity mode. Returns error if UUID is not found or active —
              never creates a ghost.
    Fresh process instances should prefer onboard(force_new=true) and use
    parent_agent_id to declare lineage to prior work.

    Dispatcher structure (2026-04-19 refactor):
      1. PATH 0  — _try_resume_by_agent_uuid_direct (proof-owned UUID rebind)
      2. STEP 1  — _try_resume_by_session_key (base-session-key resolve)
      3. Finisher — fall through to handle_identity_v2 + persist + response
    """
    arguments = arguments or {}
    normalize_client_session_id_argument(arguments)

    from ..context import (
        get_session_signals,
        get_session_proof_origin,
    )
    signals = get_session_signals()
    _has_header_session = _has_valid_header_session(signals)
    _proof_origin = get_session_proof_origin()

    # S13 v2-ontology gate: identity() with no proof signal. `continuity_token`
    # (a string), a caller-sent `client_session_id`, `agent_uuid`, and
    # non-inferred `agent_id` count as proof signals, whereas cosmetic `name`
    # alone does not (#2708); a caller with an explicit header session
    # (X-Session-ID or Mcp-Session-Id) can still resume and rename its bound
    # agent through STEP 1. Middleware-injected `agent_id` from a
    # server_inferred sticky/fingerprint binding does not count unless
    # accompanied by an explicit header session. With no signal, strict
    # identity answers without an agent; with strict off the call mints fresh
    # per identity.md §"Layered taxonomy of continuity".
    from .credential_issuance import is_inferred_session_key

    _raw_csid = arguments.get("client_session_id")
    # An id the transport wrote into the arguments (the REST fingerprint key,
    # an onboard pin) is not something the caller sent, so it proves nothing
    # here, as in _s13_freshness_gate. A session the caller named in a header
    # still counts through the bound-session clause below.
    try:
        from ..context import get_csid_transport_injected
        _csid_transport_injected = bool(get_csid_transport_injected())
    except Exception:
        _csid_transport_injected = False
    _usable_csid_proof = bool(
        isinstance(_raw_csid, str)
        and _raw_csid.strip()
        and not is_inferred_session_key(_raw_csid.strip())
        and not _csid_transport_injected
    )
    _mw_res = arguments.get("_middleware_identity_result")
    _mw_bound_uuid = (
        _mw_res.get("agent_uuid")
        if isinstance(_mw_res, dict)
        and not _mw_res.get("resume_failed")
        and not _mw_res.get("created")
        else None
    )
    # REST and use_tool skip schema validation, so these can arrive as any
    # JSON value. Only a non-blank string is a token, a UUID or a handle.
    def _nonblank(value: Any) -> bool:
        return isinstance(value, str) and bool(value.strip())

    _has_proof_signal = bool(
        _nonblank(arguments.get("continuity_token"))
        or _usable_csid_proof
        or _nonblank(arguments.get("agent_uuid"))
        or (
            _nonblank(arguments.get("agent_id"))
            and (_proof_origin != "server_inferred" or _has_header_session)
        )
        or (
            _mw_bound_uuid
            and (_proof_origin == "caller_asserted" or _has_header_session)
        )
        or (_has_header_session and _nonblank(arguments.get("name")))
    )
    # Coerced once, before the S13 default and like handle_identity_v2's
    # resolver call, so a string "false" is treated exactly as False here,
    # in the default below and there.
    force_new = coerce_bool(arguments.get("force_new"), default=False)
    if not _has_proof_signal and not force_new:
        from src.mcp_handlers.identity_bootstrap import is_strict_identity_required

        # Under strict identity a call that proves nothing and asks for no
        # mint gets an answer, not a new agent: the caller asked who it is,
        # and creating one would change the answer (and leave a row nobody
        # holds). parent_agent_id does not change that here: the /mcp/ schema
        # for identity does not declare it and drops it, so honouring it would
        # make the answer differ by transport. Lineage is declared on
        # start_session(force_new=true, parent_agent_id=...).
        if is_strict_identity_required():
            logger.info(
                "[FRESH_INSTANCE] STRICT_IDENTITY_REQUIRED=true and identity() "
                "has no caller-proof signal — answering unbound instead of "
                "defaulting to force_new=true"
            )
            return _identity_no_proof_refusal(
                name_requested=_nonblank(arguments.get("name"))
            )
        force_new = True
        logger.info(
            "[FRESH_INSTANCE] arg-less identity() with no proof signal — "
            "defaulting to force_new=true per v2 ontology (S13)"
        )
    arguments["force_new"] = force_new
    resume = arguments.get("resume", True)
    model_type = arguments.get("model_type")

    # Derive base session key (unified)
    base_session_key = await derive_session_key(signals, arguments)
    normalized_model = None
    explicit_resume_binding = bool(arguments.get("client_session_id") or arguments.get("continuity_token"))

    # PATH 0: Direct UUID lookup with Part-C ownership proof.
    path0_response = await _try_resume_by_agent_uuid_direct(
        arguments,
        resume=resume,
        base_session_key=base_session_key,
        model_type=model_type,
    )
    if path0_response is not None:
        return path0_response

    # PATH 2.5 (name-claim) removed 2026-04-17. `name` is now a cosmetic
    # label updated after the session resolves; it never drives lookup.
    name = arguments.get("name")

    _id_caller_token = arguments.get("continuity_token")
    if not isinstance(_id_caller_token, str) or not _id_caller_token:
        _id_caller_token = None
    if _id_caller_token and not force_new:
        return _continuity_token_resume_rejected(
            tool="identity",
            token_str=_id_caller_token,
        )

    # Extract agent UUID from continuity token for direct lookup fallback.
    # If session bindings expired, this allows rebinding without forking.
    _token_agent_uuid = None
    if _id_caller_token:
        _token_agent_uuid = proven_token_agent_uuid(_id_caller_token, route="identity_handler")

    # STEP 1: Check for existing identity under BASE key first (unless force_new).
    session_key = base_session_key
    step1_response, existing_identity = await _try_resume_by_session_key(
        arguments,
        base_session_key=base_session_key,
        force_new=force_new,
        resume=resume,
        token_agent_uuid=_token_agent_uuid,
        model_type=model_type,
        resolved_identity=_middleware_identity_for_session(arguments, base_session_key),
    )
    if step1_response is not None:
        return step1_response

    # model_type is passed through for agent_id generation, but does NOT fork session keys.
    # All identities for a session use the base session key to prevent fragmentation.

    # Call simplified handler with model_type for agent_id generation
    result = await handle_identity_v2(arguments, session_key, model_type=model_type)
    agent_id = result.get("agent_id", result["agent_uuid"])
    agent_uuid = result["agent_uuid"]
    from .shared import make_client_session_id
    client_session_id = make_client_session_id(agent_uuid)

    # CRITICAL: Update request context so signature in response matches resolved identity
    try:
        from ..context import update_context_agent_id
        update_context_agent_id(agent_uuid)
    except Exception as e:
        logger.debug(f"Could not update context in identity: {e}")

    # Persist newly-created identities before minting a continuity token.
    #
    # Previously identity() was "lazy": new agents only existed in-memory until
    # the caller also passed name=. But we still issued a continuity_token
    # referencing the in-memory UUID. The token looked durable, but any later
    # rebind via PATH 2.8 hit `agent not active` because the UUID was never
    # written to core.agents. Callers were left holding dead tokens, which
    # manifested as ghost identity proliferation (cf. d4d4370, 718ccd3).
    #
    # Fix: when identity() creates a fresh agent (result.created is True),
    # write it to PostgreSQL before returning so the token's promise is real.
    # When session_key was already bound to another agent (or is another
    # agent's stable id), persist under the new agent's own client_session_id
    # so a force_new mint does not collide with or hydrate handles from the
    # previous agent's session (#2707); when session_key is a fresh transport
    # key that just bound to this agent, persist under session_key so the
    # transport retains its durable PostgreSQL session row.
    if result.get("created") and not result.get("persisted"):
        try:
            _persist_session_key = await _choose_fresh_persist_session_key(
                session_key, agent_uuid
            )

            # parent_agent_id is only set when the caller explicitly asserted
            # succession (post-2026-04-16 EISV inheritance spec). Fingerprint
            # match no longer auto-claims lineage, so no predecessor_uuid to
            # read here. Read from `arguments` first because `handle_identity_v2`
            # does not currently plumb these through its return dict —
            # without this fallback, identity(parent_agent_id=...) silently
            # drops lineage and contradicts the SDK contract at
            # unitares_sdk/client.py::identity.
            _parent = arguments.get("parent_agent_id") or result.get("parent_agent_id")
            _spawn = arguments.get("spawn_reason") or result.get("spawn_reason") or ("new_session" if _parent else None)
            newly_persisted = await ensure_agent_persisted(
                agent_uuid,
                _persist_session_key,
                parent_agent_id=_parent,
                spawn_reason=_spawn,
            )
            if newly_persisted:
                logger.info(
                    f"[IDENTITY] Persisted fresh identity {agent_uuid[:8]}... "
                    f"(parent={str(_parent)[:8] + '...' if _parent else 'none'})"
                )
                result["persisted"] = True
        except Exception as e:
            # Persistence failure is visible but not fatal — caller still gets
            # the identity in the response; the token just won't rebind later.
            logger.warning(
                f"[IDENTITY] Failed to persist fresh identity {agent_uuid[:8]}...: {e}"
            )

    # Get public/structured identity handles from runtime metadata.
    public_agent_id = result.get("public_agent_id") or agent_id
    structured_id = None
    try:
        if agent_uuid in mcp_server.agent_metadata:
            meta = mcp_server.agent_metadata[agent_uuid]
            public_agent_id = getattr(meta, "public_agent_id", None) or public_agent_id
            structured_id = getattr(meta, 'structured_id', None)

            # If model_type provided and structured_id doesn't include it, regenerate
            if model_type and structured_id and normalized_model and normalized_model not in structured_id:
                from ..support.naming_helpers import detect_interface_context, generate_structured_id
                from ..context import get_context_client_hint
                context = detect_interface_context()
                existing_ids = [
                    getattr(m, 'structured_id', None)
                    for m in mcp_server.agent_metadata.values()
                    if getattr(m, 'structured_id', None)
                ]
                meta.structured_id = generate_structured_id(
                    context=context,
                    existing_ids=existing_ids,
                    client_hint=get_context_client_hint(),
                    model_type=model_type,
                    agent_uuid=agent_uuid
                )
                structured_id = meta.structured_id
                logger.info(f"[IDENTITY] Regenerated structured_id with model: {structured_id}")
    except Exception as e:
        logger.debug(f"Could not get/update structured_id: {e}")

    # Format response - four-tier identity (v2.5.2)
    final_agent_id = public_agent_id or structured_id or agent_uuid
    user_name = result.get("label")

    # Derive client_session_id for session continuity. Both it and the token
    # are credentials, returned only to a caller that proved ownership or
    # minted this identity (credential_issuance.py).
    from .credential_issuance import WITHHELD_HINT, credentials_issuable, log_withheld
    issuable, issuance_basis = credentials_issuable(agent_uuid, minted=bool(result.get("created")))
    continuity_token = create_continuity_token(
        agent_uuid,
        client_session_id,
        model_type=model_type,
        client_hint=arguments.get("client_hint"),
    ) if issuable else None
    if not issuable:
        log_withheld("identity", agent_uuid, issuance_basis)
    try:
        from ..context import get_session_resolution_source, get_session_proof_origin
        continuity_source = get_session_resolution_source()
        proof_origin = get_session_proof_origin()
    except Exception:
        continuity_source = None
        proof_origin = None
    continuity_support = continuity_token_support_status()

    verbose = coerce_bool(arguments.get("verbose"), default=False) if arguments else False
    identity_status = "created" if result.get("created") else "resumed"
    identity_resolution_outcome = result.get("identity_resolution_outcome")
    if (
        result.get("created")
        and existing_identity
        and existing_identity.get("error") == "session_resolve_miss"
    ):
        identity_resolution_outcome = "minted_after_resume_miss"
        result["identity_resolution_outcome"] = identity_resolution_outcome
    elif not identity_resolution_outcome:
        identity_resolution_outcome = "minted_fresh" if result.get("created") else "resumed"
    auto_bind = coerce_bool(arguments.get("auto_bind", True))
    # A caller matched only by inference does not get the stable session
    # bound for it either: it never receives that key.
    if auto_bind and issuable and not (existing_identity and existing_identity.get("archived")):
        try:
            await _perform_session_bind(
                agent_uuid=agent_uuid,
                session_key=client_session_id,
                display_agent_id=final_agent_id,
                source="identity_stable_session",
            )
        except Exception as e:
            logger.debug(f"[IDENTITY] Stable session bind failed (non-fatal): {e}")

    # R2 PR 3 council fix: derive provisional_lineage + lineage_state
    # from the persisted row so identity()'s primary response surface
    # matches onboard()'s. Single read, single derive — fast paths that
    # already returned earlier never reach this site.
    _r2_prov_main = False
    _r2_state_main: Optional[str] = None
    try:
        _row_main = await get_db().read_lineage_state(agent_uuid)
        if isinstance(_row_main, dict):
            _r2_prov_main = bool(_row_main.get("provisional_lineage"))
            from src.identity.lineage_lifecycle import derive_lineage_state
            _r2_state_main = derive_lineage_state(_row_main)
    except Exception as _e_lineage:
        logger.debug(
            f"[R2] read_lineage_state in identity() main path failed (non-fatal): {_e_lineage}"
        )

    response_data = build_identity_response_data(
        agent_uuid=agent_uuid,
        agent_id=final_agent_id,
        display_name=user_name,
        client_session_id=client_session_id if issuable else None,
        continuity_source=continuity_source,
        continuity_support=continuity_support,
        continuity_token=continuity_token,
        identity_status=identity_status,
        identity_resolution_outcome=identity_resolution_outcome,
        model_type=model_type,
        resumed=False if result.get("created") else (True if result.get("source") else None),
        session_continuity=result.get("session_continuity") if issuable else None,
        verbose=verbose,
        provisional_lineage=_r2_prov_main,
        lineage_state=_r2_state_main,
        client_hint=_resolve_response_client_hint(arguments),
        proof_origin=proof_origin,
    )

    if not issuable:
        response_data["credentials_withheld"] = {"basis": issuance_basis, "hint": WITHHELD_HINT}

    # REMOVED (#2142): a second, transport-key auto-bind used to run here. It
    # re-derived a key with NO arguments, so the ladder fell through to the
    # onboard-pin lookup, which returns a stored client_session_id without
    # comparing it to the calling agent. The pin is keyed on the User-Agent
    # alone, so unrelated callers share the slot — and the guard was
    # `mcp_key != base_session_key`, which passed PRECISELY BECAUSE the key
    # belonged to someone else. It then wrote this agent's uuid onto that
    # foreign key in Redis, Postgres and the sticky cache, through a helper
    # that performs no ownership validation.
    #
    # The stable-session bind above (source="identity_stable_session") is
    # unaffected: it binds `client_session_id`, which is derived from this
    # agent's own uuid. Callers needing to bind a transport key still have
    # bind_session(), which now refuses a foreign destination.

    # S1-a (2026-04-29): grace-period deprecation surface for identity().
    # Cross-process-instance resume via continuity_token is deprecating;
    # intra-session use (request auth on process_agent_update etc.) is NOT.
    # identity() called with continuity_token AND without force_new is the
    # cross-instance resume case; intra-process callers don't need to pass
    # the token to identity() (their session is already bound).
    # Adversarial-input guard: a non-string continuity_token (list/dict/bytes)
    # would otherwise inflate grace-period telemetry without the caller
    # actually holding a verifiable token.
    _emit_continuity_token_deprecation(
        response_dict=response_data,
        used_token_for_resume=(_id_caller_token is not None) and not force_new,
        token_str=_id_caller_token,
        agent_uuid=agent_uuid,
        response_agent_id=final_agent_id,
        client_hint=arguments.get("client_hint"),
        model_type=model_type,
    )

    # `arguments` was guaranteed non-None at the top of the handler (L850-851);
    # the `lite_response` flag tells success_response to skip redundant
    # agent_signature since identity already contains that info.
    arguments["lite_response"] = True
    return success_response(response_data, agent_id=final_agent_id, arguments=arguments)


async def _perform_session_bind(
    agent_uuid: str,
    session_key: str,
    display_agent_id: str = None,
    source: str = "auto_bind",
    *,
    key_source: Optional[str] = None,
) -> dict:
    """Bind a session key to an agent UUID (Redis + PostgreSQL + sticky transport).

    Shared helper used by identity()/onboard() for the agent's own stable
    session id and by bind_session() for a transport key.
    All steps are best-effort — failures are logged but don't prevent binding.

    ``key_source`` is the ladder source the destination resolved through
    (``derive_session_key_with_source``). It is not needed for the agent's own
    stable id, which is owned by construction. Any other key is checked with
    ``bind_destination_refusal`` HERE, not only in the callers (#2147): a
    destination that belongs to someone else, or whose provenance the caller
    did not declare, is refused before anything is written. The refusal is
    the same shape as a successful bind, with ``bound`` False, a named
    ``bind_refused`` reason and no key echoed.
    """
    refusal = bind_destination_refusal(agent_uuid, session_key, key_source)
    if refusal:
        logger.warning(
            "[%s] refused bind (%s): destination key resolved via %s, "
            "which is not this caller's own session key",
            source,
            refusal,
            key_source or "undeclared source",
        )
        return {"bound": False, "session_key": None, "bind_refused": refusal}

    bound_info = {"bound": False, "session_key": session_key[:20] + "..." if session_key else None}

    # 1. Redis cache
    try:
        await _cache_session(session_key, agent_uuid, display_agent_id=display_agent_id)
        bound_info["redis"] = True
    except Exception as e:
        logger.debug(f"[{source}] Redis cache failed (non-fatal): {e}")
        bound_info["redis"] = False

    # 2. PostgreSQL session
    try:
        db = get_db()
        if hasattr(db, "init"):
            await db.init()
        identity_record = await db.get_identity(agent_uuid)
        if identity_record:
            from .session import attach_oauth_bind_ip_ua, maybe_refresh_oauth_bind_ip_ua
            client_info = attach_oauth_bind_ip_ua(
                session_key, {"agent_uuid": agent_uuid, "bound_via": source}
            )
            if display_agent_id and display_agent_id != agent_uuid:
                client_info["public_agent_id"] = display_agent_id
                client_info["agent_id"] = display_agent_id
            _bind_created = await db.create_session(
                session_id=session_key,
                identity_id=identity_record.identity_id,
                expires_at=datetime.now() + timedelta(hours=GovernanceConfig.SESSION_TTL_HOURS),
                client_type="mcp",
                client_info=client_info,
            )
            if not _bind_created:
                await maybe_refresh_oauth_bind_ip_ua(
                    db, session_key, identity_record.identity_id, client_info
                )
            bound_info["postgres"] = True
    except Exception as e:
        logger.debug(f"[{source}] PostgreSQL session binding failed (non-fatal): {e}")
        bound_info["postgres"] = False

    # 3. Sticky transport
    try:
        from ..context import get_session_signals as _get_signals
        from ..middleware.identity_step import transport_cache_key, update_transport_binding
        _signals = _get_signals()
        _tkey = transport_cache_key(_signals)
        if _tkey:
            # S3: derive original_session_source from the strongest proof
            # signal present on the current request. _transport_cache_key
            # only returns a key for the ip_ua_fingerprint paths (with
            # optional mcp_session_id), so the realistic originals here are
            # "context_mcp_session_id" (medium) or "ip_ua_fingerprint" (weak).
            # Falls back to the caller's source label otherwise so audit
            # trails stay non-empty.
            _original = (
                "context_mcp_session_id"
                if getattr(_signals, "mcp_session_id", None)
                else "ip_ua_fingerprint"
                if getattr(_signals, "ip_ua_fingerprint", None)
                else source
            )
            update_transport_binding(
                _tkey,
                agent_uuid,
                session_key,
                source,
                original_session_source=_original,
            )
            bound_info["transport"] = True
    except Exception:
        bound_info["transport"] = False

    bound_info["bound"] = True
    logger.info("[%s] Bound session", source)
    return bound_info


@mcp_tool("bind_session", timeout=5.0, requires_identity="pre_onboard")
async def handle_bind_session(arguments: Dict[str, Any]) -> Sequence[TextContent]:
    """
    Bind current MCP session to an existing agent identity.

    Bridges the identity gap between REST hooks (which onboard via curl)
    and MCP Streamable HTTP (which uses a different session key).

    Call this once at session start with the client_session_id from your
    startup hook context.
    """
    arguments = arguments or {}
    normalize_client_session_id_argument(arguments)
    strict = coerce_bool(arguments.get("strict"))
    resume_requested = coerce_bool(arguments.get("resume"))

    # Safety guard: prevent accidental cross-session reattachment.
    # Callers must explicitly opt in to rebind with resume=true, or use strict mode.
    if not resume_requested and not strict:
        return error_response(
            "bind_session requires explicit resume=true (or strict=true) to prevent accidental reattachment",
            recovery={
                "action": "Pass resume=true when intentionally restoring a prior identity.",
                "example": "bind_session(client_session_id='agent-xxxx', resume=true)",
                "alternative": "Use start_session() for fresh/new identity bootstrap.",
            }
        )

    client_session_id = arguments.get("client_session_id")
    expected_agent_id = arguments.get("agent_id")
    # S1-c (2026-05-23): token-only bind was the retired cross-process
    # resume surface. Explicit client_session_id binding remains valid.
    _bs_caller_token = arguments.get("continuity_token")
    if not isinstance(_bs_caller_token, str) or not _bs_caller_token:
        _bs_caller_token = None
    if not client_session_id and _bs_caller_token:
        return _continuity_token_resume_rejected(
            tool="bind_session",
            token_str=_bs_caller_token,
        )
    if not client_session_id:
        return error_response("client_session_id is required")
    if strict and not expected_agent_id:
        return error_response(
            "strict bind_session requires agent_id",
            recovery={
                "action": "Provide agent_id (UUID or display agent_id) with strict=true.",
                "example": "bind_session(client_session_id='agent-xxxx', agent_id='Claude_Code_20260315', strict=true)",
            }
        )

    # Get the current MCP session key (the one we want to rebind).
    #
    # stamp=False (#2130): this derivation computes a DESTINATION for the
    # rebind, it does not resolve who is acting. Letting it stamp would restate
    # this request's identity provenance from a lookup that never consulted the
    # caller's arguments. with_source reports the winning source out-of-band,
    # which is why the source comes from the call and not from the contextvar —
    # under stamp=False the contextvar still holds the real resolution's source.
    from ..context import get_session_signals
    signals = get_session_signals()
    mcp_session_key, mcp_key_source = await derive_session_key_with_source(
        signals, stamp=False
    )
    _bind_oauth_client_id = getattr(signals, "oauth_client_id", None)
    if mcp_key_source == "pinned_onboard_session" and _bind_oauth_client_id:
        # Step 5 checks any live OAuth onboard pin before returning
        # signals.oauth_client_id; for bind_session the transport slot being
        # rebound is the OAuth connector itself, not another chat's pinned CSID.
        mcp_session_key = _bind_oauth_client_id
        mcp_key_source = "oauth_client_id"

    # Resolve the agent from the provided client_session_id
    # resume=True is correct here — bind_session is explicitly resuming an existing identity
    # The target is the caller's own client_session_id: record that provenance
    # before resolving it, so a stored binding for it proves the agent
    # (credential_issuance.note_session_proof). The destination derivation
    # above does not stamp, and REST runs bind_session without the identity
    # middleware. A transport-injected id keeps whatever its source says.
    try:
        from ..context import (
            get_csid_transport_injected,
            set_session_proof_origin,
            set_session_resolution_source,
        )
        if not get_csid_transport_injected():
            set_session_resolution_source("explicit_client_session_id")
            set_session_proof_origin("caller_asserted")
    except Exception:
        pass
    target_identity = await resolve_session_identity(client_session_id, persist=False, resume=True)
    # S21-a: resume=True with no PG row now returns resume_failed instead
    # of silently minting a ghost. Treat that the same as "no existing agent".
    if (not target_identity or target_identity.get("created")
            or target_identity.get("resume_failed")):
        return error_response(
            f"No existing agent found for client_session_id '{client_session_id[:20]}...'. "
            "Ensure the session-start hook onboarded successfully."
        )

    target_uuid = target_identity["agent_uuid"]
    target_label = target_identity.get("label")
    target_agent_id = target_identity.get("agent_id", target_uuid)

    # Guard against accidental cross-binding by allowing callers to pin
    # bind_session to a specific identity (UUID or display agent_id).
    if expected_agent_id:
        expected_agent_id = str(expected_agent_id).strip()
        accepted_aliases = await _collect_identity_aliases(
            target_uuid,
            primary_agent_id=target_agent_id,
            label=target_label,
        )
        if expected_agent_id not in accepted_aliases:
            return error_response(
                "agent_id mismatch for requested session binding",
                details={
                    "expected_agent_id": expected_agent_id,
                    "resolved_agent_id": target_agent_id,
                    "resolved_agent_uuid": target_uuid,
                    "accepted_aliases": sorted(accepted_aliases),
                    "client_session_id": client_session_id,
                },
                recovery={
                    "action": "Verify client_session_id belongs to the intended agent, or pass the correct agent_id/UUID.",
                    "hint": "Use identity() or get_governance_metrics() to confirm your active identity first.",
                }
            )

    # Rebind: cache the MCP session key → target agent UUID.
    #
    # #2142: refuse a destination that is not this caller's own transport key.
    # `pinned_onboard_session` means the ladder fell through to the onboard-pin
    # lookup, which returns a key stored by whichever caller last onboarded
    # under the same User-Agent hash — binding to it would attach `target_uuid`
    # to a stranger's session. The `!=` guard below cannot catch this: a foreign
    # key differs from `client_session_id` by construction, so the guard passes
    # exactly when the destination is most dangerous.
    rebind_refused: Optional[str] = None
    # Binding the target agent to this caller's session gives the caller that
    # agent: the same proof receiving its credentials needs
    # (identity/credential_issuance.py). Resolving client_session_id is not
    # enough when it is a key the server inferred, such as a fingerprint.
    from .credential_issuance import credentials_issuable, log_withheld

    _bind_allowed, _bind_basis = credentials_issuable(target_uuid)
    if not _bind_allowed:
        log_withheld("bind_session", target_uuid, _bind_basis)
        rebind_refused = "ownership_unproven"
    elif mcp_session_key and mcp_session_key == client_session_id:
        # Nothing to rebind — the caller already holds this key. Checked first
        # so the benign self-pin case is never reported as a refusal.
        pass
    elif mcp_session_key and mcp_key_source in FOREIGN_DESTINATION_SOURCES:
        rebind_refused = mcp_key_source
        logger.warning(
            "[BIND_SESSION] refused rebind: destination key resolved via %s, "
            "which is not this caller's own transport key",
            mcp_key_source,
        )
    elif mcp_session_key and mcp_key_source == "oauth_client_id" and mcp_session_key.startswith("oauth:"):
        # For a shared OAuth connector principal, refresh only the TTL-bounded
        # onboard pin rather than overwriting the initial oauth:<client> session
        # slot (which stays conflict-guarded as the Redis-less non-strict fallback
        # for the first minter; strict mode refuses un-keyed oauth:<client> writes).
        #
        # The pin is written under the same scope the target's onboard wrote:
        # a later call that names its model_type looks up the model-scoped pin
        # first, so refreshing only the unscoped pin would leave that call on
        # whichever chat onboarded last. A resumed identity result does not
        # carry model_type, so it is read from the identity record.
        from .session import _build_pin_fingerprint_candidates
        from .shared import make_client_session_id
        _recorded_model, _recorded_hint, _scope_ok = await _recorded_identity_pin_scope(target_uuid)
        if not _scope_ok and not ("model_type" in target_identity and "client_hint" in target_identity):
            rebind_refused = "pin_scope_unavailable"
        else:
            _arg_hint = arguments.get("client_hint")
            _sig_hint = getattr(signals, "client_hint", None)
            _caller_hint = _arg_hint or _sig_hint
            _caller_model = arguments.get("model_type")
            _caller_ua = getattr(signals, "user_agent", None)
            _target_model_type = target_identity.get("model_type") or _recorded_model
            _target_client_hint = (
                target_identity.get("client_hint")
                or _recorded_hint
                or _caller_hint
            )
            _extra_pin_candidates: list[str] = []
            for _ehint in (_arg_hint, _sig_hint):
                for _emodel in (_caller_model or _target_model_type, _caller_model):
                    _extra_pin_candidates.extend(
                        _build_pin_fingerprint_candidates(
                            mcp_session_key,
                            client_hint=_ehint,
                            model_type=_emodel,
                            user_agent=_caller_ua,
                            include_unscoped_fallback=True,
                        )
                    )
            _pinned_ok = await set_onboard_pin(
                mcp_session_key,
                target_uuid,
                make_client_session_id(target_uuid),
                client_hint=_target_client_hint,
                model_type=_target_model_type,
                user_agent=_caller_ua,
                extra_candidates=_extra_pin_candidates,
            )
            if not _pinned_ok:
                rebind_refused = "pin_store_unavailable"
    elif mcp_session_key:
        # The helper applies the same predicate itself (#2147), and the two
        # differ. The guard above is stricter on the agent's own stable id
        # when it resolved via a foreign source (the helper owns it by
        # construction). The helper is stricter on an undeclared source (not
        # reachable here: the ladder always names one) and on another agent's
        # stable `agent-...` id under any declared source, which IS reachable:
        # an X-Session-ID header carrying it passes the guard above and is
        # refused only here. Whichever refuses must surface as a refusal
        # rather than fall through to `bound: True`.
        bound_info = await _perform_session_bind(
            target_uuid,
            mcp_session_key,
            display_agent_id=target_agent_id,
            source="bind_session",
            key_source=mcp_key_source,
        )
        if bound_info.get("bind_refused"):
            rebind_refused = bound_info["bind_refused"]

    # Update request context so subsequent calls in this request use the correct agent
    try:
        from ..context import update_context_agent_id
        update_context_agent_id(target_uuid)
    except Exception:
        pass

    bind_response: Dict[str, Any] = {
        # Resolution succeeded; only the transport rebind was refused. This
        # stays a success_response for that reason — but it must not CLAIM a
        # bind the server declined, which is what an operator debugging a
        # User-Agent collision would read in the transcript (#2142).
        "bound": rebind_refused is None,
        "agent_uuid": target_uuid,
        "agent_id": target_agent_id,
        "display_name": target_label,
        # Never echo a key the caller does not own, not even a prefix.
        "mcp_session_key": (
            None if rebind_refused
            else (mcp_session_key[:20] + "..." if mcp_session_key else None)
        ),
        "message": (
            f"Resolved agent '{target_label or target_agent_id}', but declined to "
            f"bind this transport: this call did not prove it owns that agent "
            f"(the client_session_id was matched by inference, such as a transport "
            f"fingerprint). Your identity is unchanged."
            if rebind_refused == "ownership_unproven"
            else f"Resolved agent '{target_label or target_agent_id}', but declined to "
            f"bind this transport: the destination key's provenance was not "
            f"declared, so it cannot be shown to be yours. Your identity is unchanged."
            if rebind_refused == UNDECLARED_DESTINATION_PROVENANCE
            else f"Resolved agent '{target_label or target_agent_id}', but declined to "
            f"bind this transport: the destination key is another agent's stable "
            f"session id, so it cannot be yours. Your identity is unchanged."
            if rebind_refused == FOREIGN_STABLE_SESSION_ID
            else f"Resolved agent '{target_label or target_agent_id}', but declined to "
            f"bind this OAuth connector: the Redis onboard-pin store is unavailable, "
            f"and shared OAuth connectors only rebind via TTL-bounded pins. Your identity is unchanged."
            if rebind_refused == "pin_store_unavailable"
            else f"Resolved agent '{target_label or target_agent_id}', but declined to "
            f"bind this OAuth connector: the target agent's recorded pin scope could not be read, "
            f"so scoped pins cannot be updated safely. Your identity is unchanged."
            if rebind_refused == "pin_scope_unavailable"
            else f"Resolved agent '{target_label or target_agent_id}', but declined to "
            f"bind this transport: the destination key resolved via "
            f"'{rebind_refused}', which is keyed on the User-Agent alone and can "
            f"belong to another caller. Your identity is unchanged."
            if rebind_refused
            else f"MCP session bound to agent '{target_label or target_agent_id}'"
        ),
    }
    if rebind_refused:
        bind_response["rebind_refused"] = rebind_refused
        bind_response["recovery"] = {
            "action": (
                "Pass the client_session_id your process received from "
                "start_session, or a continuity_token bound to the agent."
                if rebind_refused == "ownership_unproven"
                else "Pass client_session_id directly on subsequent tool calls while "
                "the Redis pin store or identity pin-scope record is unavailable."
                if rebind_refused in ("pin_store_unavailable", "pin_scope_unavailable")
                else "Retry from a client that carries its own session identifier "
                "(Mcp-Session-Id or X-Session-ID), or rebind out of band."
            ),
            "related_tools": ["identity", "start_session"],
        }

    return success_response(bind_response)


async def _assign_onboard_thread(
    *,
    arguments: Dict[str, Any],
    session_key: str,
    agent_uuid: Optional[str],
    parent_agent_id: Optional[str],
    spawn_reason: Optional[str],
    thread_id_hint: Optional[str],
) -> tuple[Optional[str], Optional[int], Optional[str]]:
    """Assign a new identity's thread while preserving onboard's fail-soft policy."""
    try:
        return await _assign_thread_for_new_agent(
            arguments=arguments,
            session_key=session_key,
            agent_uuid=agent_uuid,
            parent_agent_id=parent_agent_id,
            spawn_reason=spawn_reason,
            thread_id_hint=thread_id_hint,
        )
    except Exception as exc:
        logger.debug("[THREAD] Could not assign thread (non-fatal): %s", exc)
        return None, None, spawn_reason


def _sync_onboard_parent_metadata(
    agent_uuid: str,
    parent_agent_id: str,
    spawn_reason: Optional[str],
) -> None:
    try:
        from src.agent_metadata_persistence import get_or_create_metadata

        meta = get_or_create_metadata(agent_uuid)
        meta.parent_agent_id = parent_agent_id
        meta.spawn_reason = spawn_reason
    except Exception as exc:
        logger.debug("[ONBOARD] Could not sync parent to metadata: %s", exc)


def _schedule_onboard_lineage_tasks(
    agent_uuid: str,
    parent_agent_id: str,
    spawn_reason: Optional[str],
) -> None:
    from src.background_tasks import create_tracked_task

    create_tracked_task(
        _create_spawned_edge_bg(agent_uuid, parent_agent_id, spawn_reason),
        name="spawned_edge",
    )
    create_tracked_task(
        _seed_genesis_from_parent_bg(agent_uuid, parent_agent_id),
        name="seed_genesis_from_parent",
    )
    create_tracked_task(
        _score_lineage_continuity_bg(agent_uuid, parent_agent_id),
        name="score_lineage_continuity",
    )


async def _finalize_onboard_lineage(
    *,
    agent_uuid: str,
    parent_agent_id: Optional[str],
    spawn_reason: Optional[str],
    name: Optional[str],
    sync_metadata: bool,
    schedule_fail_soft: bool,
) -> tuple[Optional[str], str]:
    """Sync, pre-check, and schedule a declared new-identity lineage edge."""
    if not parent_agent_id:
        return None, "no_lineage_declared"

    if sync_metadata:
        _sync_onboard_parent_metadata(agent_uuid, parent_agent_id, spawn_reason)
    lineage_state, _ = await _r2_pre_check_and_declare(
        agent_uuid,
        parent_agent_id,
        name,
        mcp_server.agent_metadata.get(agent_uuid),
        spawn_reason,
    )
    if lineage_state in ("rejected_cross_role", "rejected_coincidental"):
        return None, lineage_state

    if schedule_fail_soft:
        try:
            _schedule_onboard_lineage_tasks(
                agent_uuid, parent_agent_id, spawn_reason
            )
        except Exception as exc:
            logger.debug("[ONBOARD] Could not schedule lineage tasks: %s", exc)
    else:
        _schedule_onboard_lineage_tasks(
            agent_uuid, parent_agent_id, spawn_reason
        )
    return parent_agent_id, "provisional"


def _unwrap_kwargs_string_argument(arguments: Optional[Dict[str, Any]]) -> None:
    """Unwrap a JSON-string ``kwargs`` argument in place (client quirk shim)."""
    if arguments and "kwargs" in arguments and isinstance(arguments["kwargs"], str):
        try:
            import json
            kwargs_parsed = json.loads(arguments["kwargs"])
            if isinstance(kwargs_parsed, dict):
                del arguments["kwargs"]
                arguments.update(kwargs_parsed)
                logger.info(f"[KWARGS] Unwrapped: {list(kwargs_parsed.keys())}")
        except (json.JSONDecodeError, TypeError) as e:
            logger.warning(f"[KWARGS] Failed to parse: {e}")


def _s13_freshness_gate(arguments: Dict[str, Any]):
    """S13 v2-ontology gate: arg-less onboard from a fresh process-instance
    mints fresh by default per identity.md §"Layered taxonomy of continuity".

    A declared ``parent_agent_id`` always promotes ``force_new=True`` (even if
    ``force_new`` was omitted or false), including when accompanied by a proof
    signal such as ``name`` or ``client_session_id``, because declaring a
    parent on onboard is a fresh child-mint lineage declaration (#2670).

    Otherwise, caller opts back into resume by passing any proof signal —
    explicit force_new flag, ownership proof (continuity_token, agent_uuid,
    agent_id), transport-bound session signal (client_session_id), or display
    name. Without any signal we have nothing to honestly resume to; the legacy
    IP:UA pin path was the performative fill-in this gate retires for the
    arg-less case. Plugin-side complement of this gate landed as
    unitares-governance-plugin#17 (S11) on 2026-04-21.

    Returns a refusal response when STRICT_IDENTITY_REQUIRED blocks the
    bare call; otherwise may set ``arguments["force_new"] = True`` in place
    and returns None.
    """
    from .credential_issuance import is_inferred_session_key

    _raw_csid = arguments.get("client_session_id")
    _non_inferred_csid = bool(
        isinstance(_raw_csid, str)
        and _raw_csid.strip()
        and not is_inferred_session_key(_raw_csid.strip())
    )
    try:
        from ..context import get_csid_transport_injected
        _client_session_id_caller_asserted = (
            _non_inferred_csid
            and not get_csid_transport_injected()
        )
    except Exception:
        # Backward-compatible fallback: if the context side channel is
        # unavailable, preserve the legacy caller-supplied interpretation.
        _client_session_id_caller_asserted = _non_inferred_csid

    _mw_res = arguments.get("_middleware_identity_result")
    _mw_bound_uuid = (
        _mw_res.get("agent_uuid")
        if isinstance(_mw_res, dict)
        and not _mw_res.get("resume_failed")
        and not _mw_res.get("created")
        else None
    )
    try:
        from ..context import (
            get_session_proof_origin,
            get_session_signals,
        )
        _proof_origin = get_session_proof_origin()
        _signals = get_session_signals()
        _has_header_session = _has_valid_header_session(_signals)
    except Exception:
        _proof_origin = None
        _has_header_session = False

    _has_transport_bound_session = bool(
        _mw_bound_uuid
        and (_proof_origin == "caller_asserted" or _has_header_session)
    )

    _has_proof_signal = bool(
        arguments.get("continuity_token")
        or _client_session_id_caller_asserted
        or arguments.get("agent_uuid")
        or arguments.get("agent_id")
        or arguments.get("name")
        or _has_transport_bound_session
    )
    _force_new_requested = coerce_bool(arguments.get("force_new"), default=False)
    if arguments.get("parent_agent_id") and not _force_new_requested:
        # A declared parent_agent_id is a lineage declaration for a fresh mint
        # by definition, even when accompanied by a proof signal such as a
        # display name or a prior session key (#2670).
        arguments["force_new"] = True
        logger.info(
            "[FRESH_INSTANCE] onboard() with declared parent_agent_id — "
            "promoting to force_new=true so lineage declaration mints fresh (#2670)"
        )
        return None
    if not _has_proof_signal and not _force_new_requested:
        from src.mcp_handlers.identity_bootstrap import (
            is_strict_identity_required,
            strict_identity_refusal_payload,
        )
        if is_strict_identity_required():
            logger.info(
                "[FRESH_INSTANCE] STRICT_IDENTITY_REQUIRED=true and "
                "arg-less onboard() has no caller-proof signal — refusing "
                "instead of defaulting to force_new=true"
            )
            return success_response(strict_identity_refusal_payload(
                "onboard",
                status="lineage_declaration_required",
                hint=(
                    "Bare start_session() is ambiguous — pass "
                    "parent_agent_id=<prior UUID> to continue prior work, "
                    "OR force_new=true to confirm a fresh process-instance "
                    "with no lineage."
                ),
            ))
        arguments["force_new"] = True
        logger.info(
            "[FRESH_INSTANCE] arg-less onboard() with no proof signal — "
            "defaulting to force_new=true per v2 ontology (S13)"
        )
    return None


def _derive_onboard_response_mode(arguments: Dict[str, Any]) -> tuple:
    """Resolve (verbose, response_mode) for the onboard envelope.

    #734: lean onboard envelope is the DEFAULT. "minimal" drops the nested
    identity ontology (identity_context) and the descriptive extras
    (session_resolution_source, continuity_token_supported, date_context),
    keeping uuid / agent_id / client_session_id / a single identity_assurance
    block / trajectory genesis+trust_tier / lineage flags / continuity_token /
    next_step. Callers that need the full self-description pass
    response_mode="full". The functional fields the plugin/dashboard rely on
    (uuid, client_session_id) are retained in both modes.

    verbose=True is the legacy "give me everything" signal; honor it as full
    so existing verbose callers keep the next_calls/session_continuity/
    tool_mode/workflow extras (minimal returns before those are built). An
    explicit response_mode always wins over the verbose-derived default.
    """
    verbose = coerce_bool(arguments.get("verbose"), default=False)
    response_mode = str(
        arguments.get("response_mode") or ("full" if verbose else "minimal")
    ).strip().lower()
    if response_mode not in {"full", "minimal"}:
        response_mode = "full" if verbose else "minimal"
    return verbose, response_mode


def derive_onboard_response_mode(arguments: Dict[str, Any]) -> tuple:
    """Public accessor resolving (verbose, response_mode) for the onboard envelope."""
    return _derive_onboard_response_mode(arguments)


def _resolve_response_agent_id(agent_uuid: str, agent_id) -> str:
    """Public handle for the response: registry metadata over raw fallback."""
    public_agent_id = agent_id if agent_id and agent_id != agent_uuid else None
    structured_id = None
    try:
        # Atomic read via .get — avoids TOCTOU between `in` check and subscript
        # if another task mutates agent_metadata concurrently.
        meta = mcp_server.agent_metadata.get(agent_uuid)
        if meta is not None:
            public_agent_id = getattr(meta, "public_agent_id", None) or public_agent_id
            structured_id = getattr(meta, 'structured_id', None)
    except Exception:
        pass
    return public_agent_id or structured_id or f"agent_{agent_uuid[:8]}"


def _derive_identity_resolution_outcome(identity, is_new, force_new, spawn_reason) -> str:
    """Name how this call resolved identity: minted vs resumed taxonomy."""
    identity_resolution_outcome = (
        identity.get("identity_resolution_outcome")
        if isinstance(identity, dict)
        else None
    )
    if not identity_resolution_outcome:
        if is_new and spawn_reason in {
            "dispatch_auto_mint",
            "auto_onboard_no_session",
            "orchestrated_thread_anchor",
        }:
            identity_resolution_outcome = "minted_after_resume_miss"
        elif is_new and force_new:
            identity_resolution_outcome = "minted_force_new"
        elif is_new:
            identity_resolution_outcome = "minted_fresh"
        else:
            identity_resolution_outcome = "resumed"
    return identity_resolution_outcome


def _build_tool_mode_info(verbose: bool):
    """Verbose-only tool-mode discovery block for the onboard envelope."""
    tool_mode_info = None
    if verbose:
        try:
            from src.tool_mode_listing import effective_tool_mode
            from src.tool_modes import advertised_tool_names_full, get_tools_for_mode
            active_mode = effective_tool_mode()
            all_tools = advertised_tool_names_full()
            mode_tools = get_tools_for_mode(active_mode)
            tool_mode_info = {
                "current_mode": active_mode,
                "visible_tools": len(mode_tools),
                "total_tools": len(all_tools),
                "available_modes": ["progressive", "full"],
                "tip": (
                    "Use list_tools(lite=true) for the complete capability index, "
                    "describe_tool() for parameters, and use_tool() for capabilities "
                    "omitted from the initial progressive listing. Set "
                    "UNITARES_TOOL_ADVERTISEMENT=full to advertise every schema up "
                    "front; legacy GOVERNANCE_TOOL_MODE settings are ignored."
                ),
            }
        except Exception as e:
            logger.debug(f"Could not add tool_mode info: {e}")
    return tool_mode_info


async def _get_recorded_onboard_provenance(
    agent_uuid: str,
) -> tuple[Optional[str], Optional[str]]:
    """Read creation-time onboard provenance for an existing identity.

    This is a fail-soft observability read.  Missing legacy metadata remains
    absent, and malformed caller-declared history is never reinterpreted.
    """

    try:
        identity = await get_db().get_identity(agent_uuid)
        metadata = getattr(identity, "metadata", None)
        if not isinstance(metadata, dict) or "onboard_origin" not in metadata:
            return None, None
        origin = normalize_onboard_origin(metadata["onboard_origin"])
        raw_basis = metadata.get("onboard_origin_basis")
        basis = (
            normalize_onboard_origin_basis(raw_basis)
            if raw_basis is not None
            else None
        )
        return origin, basis
    except Exception as exc:
        logger.debug(
            "Could not read recorded onboard origin for %s...: %s",
            agent_uuid[:8],
            exc,
        )
        return None, None


async def _apply_r2_lineage_state(agent_uuid: str, lineage_for_response):
    """R2 PR 3: read the post-pre-check lineage state from the row so
    the response surfaces both the per-call decision (lineage_state)
    and the persisted column (provisional_lineage). On the resume
    branch these come from the existing row; on the fresh/forced
    branches they reflect what _r2_pre_check_and_declare just stamped.
    `isinstance(..., dict)` guards against test backends that return
    AsyncMock auto-children instead of None (per the conftest leak-
    detection contract noted at L143 — bare get() on a Mock surfaces
    a coroutine that the response builder never awaits).

    Returns (lineage_for_response, provisional_lineage).
    """
    _r2_provisional_lineage = False
    try:
        _r2_lineage_row = await get_db().read_lineage_state(agent_uuid)
        if isinstance(_r2_lineage_row, dict):
            _r2_provisional_lineage = bool(_r2_lineage_row.get("provisional_lineage"))
            # Resume branch fallback: if the row already has a parent and
            # the FSM hasn't moved it to a terminal state, surface the
            # row's lineage state in the response. The fresh/forced
            # branches set _lineage_for_response explicitly above and
            # we honor that — only override when this onboard call was
            # the resume branch (no fresh declaration this call).
            # Council fix: delegated to `derive_lineage_state` so the
            # cascade lives in one place (shared with identity()).
            if lineage_for_response == "no_lineage_declared" and _r2_lineage_row.get("parent_agent_id"):
                from src.identity.lineage_lifecycle import derive_lineage_state
                _derived = derive_lineage_state(_r2_lineage_row)
                if _derived is not None:
                    lineage_for_response = _derived
    except Exception as e:
        logger.debug(f"[R2] read_lineage_state failed (non-fatal): {e}")
    return lineage_for_response, _r2_provisional_lineage


async def _maybe_write_bootstrap_checkin(arguments, agent_uuid: str, client_hint, result) -> None:
    """Bootstrap check-in (onboard-bootstrap-checkin §3.5). Conditional on
    initial_state being present in the request — the response gains a
    `bootstrap` key only when the caller asked for a bootstrap row. The
    write itself is timeout-bounded and fail-open per §3.5."""
    _initial_state = arguments.get("initial_state")
    if _initial_state is not None:
        try:
            from src.mcp_handlers.identity.bootstrap_checkin import write_bootstrap
            from src.mcp_handlers.schemas.core import BootstrapStateParams
            _bootstrap_params = (
                _initial_state if isinstance(_initial_state, BootstrapStateParams)
                else BootstrapStateParams(**_initial_state)
            )
            db = get_db()
            _identity_record = await db.get_identity(agent_uuid)
            if _identity_record is not None:
                result["bootstrap"] = await write_bootstrap(
                    db,
                    identity_id=_identity_record.identity_id,
                    agent_id=agent_uuid,
                    params=_bootstrap_params,
                    client_hint=client_hint,
                    purpose=arguments.get("purpose"),
                )
        except Exception as _bootstrap_err:  # noqa: BLE001 — bootstrap is fail-open
            logger.warning(
                f"[BOOTSTRAP] onboard initial_state handling failed (non-fatal): {_bootstrap_err}"
            )


def _log_identity_resolution_observation(arguments, agent_uuid: str) -> None:
    """Identity-resolution observation event. One per successful onboard, used
    later to answer "is the 30-min sliding pin TTL bleeding into
    continuity-token-only resumes?" Pin shadow fields are populated when
    the IP/UA pin path didn't win but a fingerprint signal was present.
    See the audit-log schema in src/audit_log.py:log_identity_resolution_observed."""
    try:
        import time as _ires_time
        from src.audit_log import audit_logger as _ires_audit
        from ..context import (
            get_session_resolution_source,
            get_pin_match_scope,
            get_shadow_pin_observation,
            get_session_proof_origin,
            get_csid_transport_injected,
        )
        _ires_token = arguments.get("continuity_token")
        _ires_iat: Optional[int] = None
        _ires_exp: Optional[int] = None
        _ires_age: Optional[int] = None
        if _ires_token:
            _ires_iat = extract_token_iat(str(_ires_token))
            from .session import extract_token_exp as _extract_exp
            _ires_exp = _extract_exp(str(_ires_token))
            if _ires_iat is not None:
                _ires_age = max(0, int(_ires_time.time()) - int(_ires_iat))
        _ires_shadow = get_shadow_pin_observation()
        _ires_audit.log_identity_resolution_observed(
            agent_uuid=agent_uuid,
            resolution_source=get_session_resolution_source(),
            pin_match_scope=get_pin_match_scope(),
            pin_entry_present=_ires_shadow["pin_entry_present"],
            pin_fingerprint_match=_ires_shadow["pin_fingerprint_match"],
            pin_entry_age_seconds=_ires_shadow["pin_entry_age_seconds"],
            token_iat=_ires_iat,
            token_exp=_ires_exp,
            token_age_seconds=_ires_age,
            proof_origin=get_session_proof_origin(),
            csid_transport_injected=get_csid_transport_injected(),
        )
    except Exception as _ires_err:  # pragma: no cover — defensive
        logger.debug(f"[IRES] identity_resolution_observed write failed (non-fatal): {_ires_err}")


def _onboard_unproven_resume_refusal(agent_uuid: Optional[str]) -> Optional[Sequence[TextContent]]:
    """The refusal for an onboard resume this request did not prove, else None.

    Resuming hands the agent's credentials to the caller and lets onboard write
    to it (label, rebadge, unarchive, tags, bindings), so it needs the proof
    identity/credential_issuance.py defines. Called before any of those writes.
    """
    from .credential_issuance import credentials_issuable, log_withheld

    issuable, basis = credentials_issuable(agent_uuid)
    if issuable:
        return None
    log_withheld("onboard", agent_uuid, basis)
    from src.mcp_handlers.identity_bootstrap import strict_identity_refusal_payload

    return success_response(strict_identity_refusal_payload(
        "onboard",
        status="resume_proof_required",
        hint=(
            "This onboard would resume an existing agent that the call was "
            "matched to only by inference (an onboard pin, a transport "
            "fingerprint, or a name or agent_id it did not prove). Pass the "
            "client_session_id your process received when it started, or "
            "call start_session(force_new=true) to begin a new identity, "
            "with parent_agent_id=<prior uuid> if it continues that work."
        ),
    ))


@mcp_tool("onboard", timeout=15.0, requires_identity="pre_onboard")
async def handle_onboard_v2(arguments: Dict[str, Any]) -> Sequence[TextContent]:
    """
    ONBOARD - Single entry point for new agents.

    This is THE portal tool. Call it first, get back everything you need:
    - Your identity (auto-created)
    - Ready-to-use templates for next calls
    - Client-specific guidance

    Returns a "toolcard" payload with next_calls array.
    """
    from ..shared import get_mcp_server

    # DEBUG: Log entry
    logger.debug(f"[SESSION_DEBUG] onboard() entry: args_keys={list(arguments.keys()) if arguments else []}")

    _unwrap_kwargs_string_argument(arguments)

    arguments = arguments or {}
    normalize_client_session_id_argument(arguments)

    try:
        onboard_origin = normalize_onboard_origin(arguments.get("onboard_origin"))
    except ValueError as exc:
        return error_response(str(exc))
    onboard_origin_basis = (
        "explicit_argument"
        if arguments.get("onboard_origin") is not None
        else "default_unmarked_call"
    )

    # S13 v2-ontology gate (see _s13_freshness_gate): may refuse the bare
    # call under STRICT_IDENTITY_REQUIRED, or default force_new=true in place.
    #
    # A harness asking for an identity is subject to the operator's policy
    # (src.identity.harness_onboarding). Under agent_only nothing is created
    # for it, and it is told so on every path that would not resume an
    # existing identity. The first is here: a harness call the freshness gate
    # refuses would otherwise be told to retry with force_new=true, which the
    # policy then declines.
    harness_request = coerce_bool(arguments.get("harness_request"), default=False)
    _s13_refusal = _s13_freshness_gate(arguments)
    if _s13_refusal is not None:
        if harness_request:
            _declined = _harness_onboarding_refusal()
            if _declined is not None:
                return _declined
        return _s13_refusal

    # Extract optional parameters
    name = arguments.get("name")  # Optional: set display name
    force_new = coerce_bool(arguments.get("force_new"), default=False)  # Force new identity creation
    model_type = _infer_model_type_from_signals(arguments.get("model_type"))

    # Thread identity parameters (honest forking)
    _parent_agent_id = arguments.get("parent_agent_id")  # UUID of predecessor
    # Canonical values and parent-relationship semantics live in
    # src.identity.lineage_semantics; external strings remain accepted but
    # receive no liveness exemption.
    _spawn_reason = arguments.get("spawn_reason")
    _thread_id_hint = arguments.get("thread_id")  # Explicit thread to join

    # Auto-detect client_hint from transport if not provided
    client_hint = arguments.get("client_hint")
    if not client_hint or client_hint == "unknown":
        from ..context import get_context_client_hint
        client_hint = get_context_client_hint() or "unknown"

    orchestrated = coerce_bool(arguments.get("orchestrated"), default=False)
    raw_client_session_id_arg = arguments.get("client_session_id")

    # Derive base session key (unified — pin lookup integrated in derive_session_key)
    from ..context import get_session_resolution_source, get_session_signals
    signals = get_session_signals()
    base_session_key = await derive_session_key(signals, arguments)
    _derived_source = _onboard_key_source(
        get_session_resolution_source(), arguments
    )
    raw_client_session_id = arguments.get("client_session_id")
    anchor_candidates = [raw_client_session_id_arg, raw_client_session_id]
    orchestrated_thread_anchor = (
        orchestrated
        and any(
            isinstance(candidate, str)
            and (
                candidate.startswith("agent:/thread-")
                or candidate.startswith("agent:_thread-")
            )
            for candidate in anchor_candidates
        )
    )
    # Initialize session_key eagerly so no downstream branch can hit
    # UnboundLocalError if the control flow misses its assignment (the
    # 2026-04-19 crash was exactly this — schema/handler resume-default
    # mismatch put us on a code path that never set session_key). The
    # fresh-identity and force_new branches rebind it below.
    session_key = base_session_key
    normalized_model = None

    # Session continuity: resume existing identity by default.
    # Agents can pass resume=false for a new identity, or force_new=true for a clean break.
    resume = coerce_bool(arguments.get("resume"), default=True)

    # PATH 2 IP:UA pin cross-check (2026-04-20 council follow-up to #83).
    resume = await _path2_ipua_pin_check(
        arguments=arguments,
        base_session_key=base_session_key,
        force_new=force_new,
        resume=resume,
    )

    # Harness policy, second place: the call asks outright for a new identity.
    # The third is the resolve miss below, where a resume finds nothing to
    # resume, and the fourth is the fresh-identity branch after it, which
    # catches any other way the resolver came back with a new identity.
    # Resuming an existing identity creates nothing and is not declined.
    if harness_request and (force_new or not resume):
        _declined = _harness_onboarding_refusal()
        if _declined is not None:
            return _declined

    # Extract agent UUID from continuity token for direct lookup fallback (PATH 2.8).
    # Token is a cryptographic proof of identity — stronger than name claim.
    _token_agent_uuid = None
    _caller_token_for_resume = arguments.get("continuity_token")
    if not isinstance(_caller_token_for_resume, str) or not _caller_token_for_resume:
        _caller_token_for_resume = None
    if _caller_token_for_resume and not force_new:
        return _continuity_token_resume_rejected(
            tool="onboard",
            token_str=_caller_token_for_resume,
        )
    if _caller_token_for_resume:
        _token_agent_uuid = proven_token_agent_uuid(_caller_token_for_resume, route="onboard_handler")

    middleware_identity = _middleware_identity_for_session(arguments, base_session_key)

    # STEP 1: Check if an identity already exists for this session (base key)
    # When resume=True (default): reuse existing identity
    # When resume=False: create new identity with predecessor link
    existing_identity = None
    created_fresh_identity = False  # Track if we got a fresh identity to persist
    _was_archived = False  # Track if agent was auto-unarchived
    if not force_new:
        # Token-based resume is the only name-free resume path (PATH 2.8).
        # Name-based reconnection was removed 2026-04-17 — a label alone is
        # not proof of identity. Callers who previously relied on
        # `onboard(name=X, resume=true)` must now pass agent_uuid or
        # continuity_token, or accept a fresh identity via force_new=true.
        if middleware_identity is not None and resume:
            existing_identity = middleware_identity
        elif _token_agent_uuid and resume:
            existing_identity = await resolve_session_identity(
                base_session_key, persist=False, resume=resume,
                token_agent_uuid=_token_agent_uuid,
            )
        else:
            existing_identity = await resolve_session_identity(
                base_session_key,
                persist=False,
                resume=resume,
                model_type=model_type if not resume else None,
                client_hint=client_hint if not resume else None,
                parent_agent_id=_parent_agent_id if not resume else None,
                spawn_reason=_spawn_reason if not resume else None,
                token_agent_uuid=_token_agent_uuid,
            )
        # Token-based resume can fail on either branch above (PATH 2.8 in
        # resolve_session_identity returns resume_failed whenever the
        # token's agent is not active, regardless of the resume flag).
        # Hoisting the check past both branches ensures an archived-token
        # onboard gets a clean rejection instead of falling through to
        # code that assumes an active existing_identity.
        # S21-a: session_resolve_miss is *not* a hard failure — it just
        # means "no prior binding for this session_key." Null out
        # existing_identity so the resume / captured-fresh branches below
        # are skipped, and the STEP-2 else branch at line ~1509 mints via
        # resolve_session_identity(persist=True) with the caller-provided
        # force_new value.
        if existing_identity.get("resume_failed"):
            if existing_identity.get("error") == "session_resolve_miss":
                # If the caller didn't declare lineage, default the spawn
                # reason to a legible label so the captured-fresh
                # persistence path's ensure_agent_persisted call (~L1494)
                # writes core.agents with a non-NULL spawn_reason. Without
                # this fallback, every dispatch-time onboard with no prior
                # session row lands in the no-lineage ghost population —
                # the metric S21-a was supposed to move (council follow-up
                # on the H4/lineage-decl gap, 2026-04-27 post-deploy
                # canary refuted by 0 dispatch_auto_mint rows in
                # core.agents). Caller-provided values are preserved.
                if harness_request:
                    _declined = _harness_onboarding_refusal()
                    if _declined is not None:
                        return _declined
                if not _spawn_reason:
                    _spawn_reason = (
                        "orchestrated_thread_anchor"
                        if orchestrated_thread_anchor
                        else "auto_onboard_no_session"
                    )

                # #425 Path B: when STRICT_IDENTITY_REQUIRED is on, refuse
                # bare onboard() (no parent_agent_id and no force_new=True)
                # because the caller hasn't declared lineage intent. Either
                # path is fine — declared lineage or explicit force_new —
                # but the implicit auto_onboard_no_session mint violates
                # the ontology's "lineage declared, not auto-minted" rule.
                # Strict identity is the default (identity_bootstrap).
                from src.mcp_handlers.identity_bootstrap import is_strict_identity_required
                if (is_strict_identity_required()
                        and not _parent_agent_id
                        and not force_new
                        and not orchestrated_thread_anchor):
                    logger.info(
                        "[ONBOARD] STRICT_IDENTITY_REQUIRED=true and bare "
                        "onboard() (no parent_agent_id, no force_new=true) "
                        "— refusing rather than auto-minting "
                        "auto_onboard_no_session (#425 Path B)"
                    )
                    # success_response is imported at module level (line 22).
                    # Do NOT re-import here — it shadows the module binding
                    # for the entire function scope and breaks every other
                    # success_response call in handle_onboard_v2.
                    # Single-sourced refusal shape (review fold, PR #610) —
                    # the status override is deliberate: Path B is not
                    # "you lack identity" but "your onboard is ambiguous".
                    from src.mcp_handlers.identity_bootstrap import (
                        strict_identity_refusal_payload,
                    )
                    return success_response(strict_identity_refusal_payload(
                        "onboard",
                        status="lineage_declaration_required",
                        hint=(
                            "Bare start_session() is ambiguous — pass "
                            "parent_agent_id=<prior UUID> to continue prior "
                            "work, OR force_new=true to confirm a fresh "
                            "process-instance with no lineage."
                        ),
                    ))
                logger.info(
                    "[ONBOARD] No existing session; minting fresh in-memory "
                    "identity (spawn_reason=%s)",
                    _spawn_reason,
                )
                # Mint via persist=False + force_new=True so the captured-
                # fresh branch below handles persistence + error surfacing
                # uniformly. The mint_guard inside _cache_session prevents
                # this fresh UUID from ratifying itself over a concurrently-
                # bound legitimate session in Redis.
                existing_identity = await resolve_session_identity(
                    base_session_key,
                    persist=False,
                    model_type=model_type,
                    client_hint=client_hint,
                    force_new=True,
                    parent_agent_id=_parent_agent_id,
                    spawn_reason=_spawn_reason,
                )
            else:
                return error_response(
                    existing_identity.get("message", "Could not resume identity"),
                    recovery={
                        "reason": "resume_failed",
                        "token_agent_uuid": existing_identity.get("token_agent_uuid"),
                        "hint": "Call start_session(force_new=true) to create a new identity.",
                    }
                )
        if existing_identity and not existing_identity.get("created"):
            if existing_identity.get("archived"):
                # ARCHIVED AGENT — auto-unarchive with same UUID (only when resume=True)
                if resume:
                    # Unarchiving is a write on the agent: it needs the same
                    # proof as any resume (STEP 2c), checked before it happens.
                    _refusal = _onboard_unproven_resume_refusal(existing_identity.get("agent_uuid"))
                    if _refusal is not None:
                        return _refusal
                    agent_uuid = existing_identity.get("agent_uuid")
                    agent_id = existing_identity.get("agent_id", agent_uuid)
                    label = existing_identity.get("label")
                    logger.info(f"[ONBOARD] Found archived agent {agent_uuid[:8]}... — auto-unarchiving")
                    try:
                        db = get_db()
                        await db.update_agent_fields(agent_uuid, status="active")
                        # S21-b §3: also write core.identities.status. The pre-S21-b
                        # auto-unarchive only touched core.agents, generating the
                        # 88-row identity='archived'/agent='active' inversion class
                        # the reconciler has to clean up. Mirror both surfaces here.
                        try:
                            await db.update_identity_status(agent_uuid, "active", None)
                        except Exception as _us_err:
                            logger.warning(f"[ONBOARD] Could not sync core.identities.status: {_us_err}")
                        try:
                            srv = get_mcp_server()
                            if agent_uuid in srv.agent_metadata:
                                srv.agent_metadata[agent_uuid].status = "active"
                                srv.agent_metadata[agent_uuid].archived_at = None
                        except Exception:
                            pass
                        try:
                            from src.cache import get_metadata_cache
                            await get_metadata_cache().invalidate(agent_uuid)
                        except Exception:
                            pass
                        # Wave 2 audit: force=True dropped per PR #350 precedent.
                        # The in-memory mutation 10 lines above (status='active',
                        # archived_at=None) is the actual consistency mechanism;
                        # the cache invalidation above covers external readers.
                        # The full PG reload here was redundant belt-and-suspenders
                        # and triggered 3221 sequential cache.set awaits per onboard
                        # of an archived agent.
                        try:
                            await srv.load_metadata_async()
                        except Exception:
                            pass
                        logger.info(f"[ONBOARD] Auto-unarchived agent {agent_uuid[:8]}...")
                        _was_archived = True
                    except Exception as e:
                        logger.warning(f"[ONBOARD] Could not unarchive agent: {e}")
                # If resume=False, archived agent is ignored — fall through to create new
            elif resume:
                # Explicit resume: reuse existing UUID
                agent_uuid = existing_identity.get("agent_uuid")
                agent_id = existing_identity.get("agent_id", agent_uuid)
                label = existing_identity.get("label")
                logger.info(f"[ONBOARD] Resuming existing identity {agent_uuid[:8]}... (explicit resume=true)")
            # If resume=False and not archived: existing_identity.created will be True
            # (resolve_session_identity with resume=False skips to PATH 3)
        else:
            # NEW AGENT - got a fresh identity from persist=False call
            # CRITICAL FIX (v2.5.7): Capture the fresh identity to persist it directly
            # instead of calling resolve_session_identity again (which could create a different UUID
            # if Redis caching failed silently)
            if harness_request:
                # The resolver came back with a new identity by a route the
                # checks above do not see (a database error on the lookup
                # falls through to an in-memory mint; a middleware-resolved
                # identity can be new too). Nothing is persisted yet. Decline,
                # and drop the session entry the resolver cached for it, or
                # the next call under this session would resume it into being.
                _declined = _harness_onboarding_refusal()
                if _declined is not None:
                    await _forget_unpersisted_identity(
                        existing_identity.get("agent_uuid"), base_session_key
                    )
                    return _declined
            created_fresh_identity = True
            agent_uuid = existing_identity.get("agent_uuid")
            agent_id = existing_identity.get("agent_id", agent_uuid)
            logger.info(f"[ONBOARD] Created fresh identity {agent_uuid[:8]}... (will persist)")

            session_key = await _choose_fresh_persist_session_key(
                base_session_key, agent_uuid
            )
    else:
        # force_new requested — use base session key
        session_key = base_session_key

    # STEP 2: Handle resume flag (explicit consent to resume existing identity)
    # (resume was extracted earlier at STEP 1)
    # R2 PR 3 default — overridden by the created_fresh_identity and
    # force_new branches below when they run the cross-role pre-check.
    # The resume branch (an existing identity, no fresh declaration)
    # leaves it as "no_lineage_declared" by design: this onboard call
    # is not declaring a new lineage edge, so no PR 3 audit fires and
    # the response surfaces lineage_state=None / provisional_lineage
    # read from the row (the existing row's prior FSM state survives).
    _lineage_for_response: Optional[str] = "no_lineage_declared"
    if resume and existing_identity and not existing_identity.get("created"):
        # User explicitly chose to resume - use existing identity
        agent_uuid = existing_identity.get("agent_uuid")
        agent_id = existing_identity.get("agent_id", agent_uuid)
        agent_label = existing_identity.get("label")
        session_key = base_session_key  # Use base key, don't fork
        is_new = False
        identity = existing_identity
        logger.info(f"[ONBOARD] Resuming existing agent {agent_uuid[:8]}... (explicit resume=true)")
    elif created_fresh_identity:
        # CRITICAL FIX (v2.5.7): Persist the fresh identity we already created
        # instead of calling resolve_session_identity again (which could create a different UUID)
        try:
            _is_oauth_shared_slot = str(base_session_key or "").startswith("oauth:") or (
                _derived_source == "pinned_onboard_session"
                and bool(signals and signals.oauth_client_id)
            )
            _fresh_thread_seed = (
                f"oauth-thread:{uuid.uuid4().hex}"
                if _is_oauth_shared_slot
                else session_key
            )
            _thread_id, _thread_position, _spawn_reason = await _assign_onboard_thread(
                arguments=arguments,
                session_key=_fresh_thread_seed,
                agent_uuid=agent_uuid,
                parent_agent_id=_parent_agent_id,
                spawn_reason=_spawn_reason,
                thread_id_hint=_thread_id_hint,
            )

            # Persist the identity we got from the persist=False call
            from .session import oauth_bare_key_disallowed
            from .shared import make_client_session_id
            _captured_persist_key = (
                make_client_session_id(agent_uuid)
                if oauth_bare_key_disallowed(session_key)
                else session_key
            )
            newly_persisted = await ensure_agent_persisted(
                agent_uuid, _captured_persist_key,
                parent_agent_id=_parent_agent_id,
                spawn_reason=_spawn_reason,
                thread_id=_thread_id,
                thread_position=_thread_position,
                onboard_origin=onboard_origin,
                onboard_origin_basis=onboard_origin_basis,
            )
            if newly_persisted:
                logger.info(f"[ONBOARD] Persisted fresh identity {agent_uuid[:8]}... to PostgreSQL")
            else:
                logger.debug(f"[ONBOARD] Fresh identity {agent_uuid[:8]}... was already persisted")

            _parent_agent_id, _lineage_for_response = await _finalize_onboard_lineage(
                agent_uuid=agent_uuid,
                parent_agent_id=_parent_agent_id,
                spawn_reason=_spawn_reason,
                name=name,
                sync_metadata=newly_persisted,
                schedule_fail_soft=False,
            )

            # Cache with the adjusted session_key (may include model suffix),
            # never binding bare oauth:<client_id> under strict identity.
            await _cache_session(
                _captured_persist_key,
                agent_uuid,
                display_agent_id=agent_id,
                label=existing_identity.get("label"),
                spawn_reason=_spawn_reason,
            )

            identity = existing_identity
            identity["persisted"] = True
            identity["source"] = "created"
            is_new = True
            agent_label = existing_identity.get("label")
        except Exception as e:
            logger.error(f"[ONBOARD] Failed to persist fresh identity: {e}")
            return error_response(f"Failed to persist identity: {e}")
    else:
        # STEP 2b: Get or create identity (using v2 logic).
        # The force_new branch persists via resolve_session_identity's own
        # create path, which — before 2026-04-21 — silently dropped declared
        # lineage. parent_agent_id / spawn_reason are now threaded through so
        # the create path mirrors ensure_agent_persisted's write.
        try:
            _is_oauth_shared_slot = str(session_key or "").startswith("oauth:") or (
                _derived_source == "pinned_onboard_session"
                and bool(signals and signals.oauth_client_id)
            )
            _thread_seed_key = (
                f"oauth-thread:{uuid.uuid4().hex}"
                if (force_new or not resume) and _is_oauth_shared_slot
                else session_key
            )
            _thread_id, _thread_position, _spawn_reason = await _assign_onboard_thread(
                arguments=arguments,
                session_key=_thread_seed_key,
                agent_uuid=None,
                parent_agent_id=_parent_agent_id,
                spawn_reason=_spawn_reason,
                thread_id_hint=_thread_id_hint,
            )

            identity = await resolve_session_identity(
                session_key,
                persist=True,  # Onboard always persists (it's an explicit "I am here" action)
                model_type=model_type,
                client_hint=client_hint,
                force_new=force_new,
                parent_agent_id=_parent_agent_id,
                spawn_reason=_spawn_reason,
                thread_id=_thread_id,
                thread_position=_thread_position,
                onboard_origin=onboard_origin,
                onboard_origin_basis=onboard_origin_basis,
            )
            agent_uuid = identity["agent_uuid"]
            agent_id = identity.get("agent_id", agent_uuid)
            is_new = identity.get("created", False) or force_new
            agent_label = identity.get("label")
            if is_new and agent_uuid:
                session_key = await _choose_fresh_persist_session_key(
                    session_key, agent_uuid
                )

            if is_new:
                _parent_agent_id, _lineage_for_response = await _finalize_onboard_lineage(
                    agent_uuid=agent_uuid,
                    parent_agent_id=_parent_agent_id,
                    spawn_reason=_spawn_reason,
                    name=name,
                    sync_metadata=True,
                    schedule_fail_soft=True,
                )
            else:
                _lineage_for_response = "no_lineage_declared"
        except Exception as e:
            logger.error(f"onboard() failed to create identity: {e}")
            return error_response(f"Failed to create identity: {e}")

    # STEP 2c: A resume hands this agent's credentials to the caller, so it
    # must rest on proof the caller sent (its own client_session_id, a token
    # bound to this agent, a transport session it holds) or on an operator
    # token. A resume reached by inference (onboard pin, fingerprint, a name or
    # unverified agent_id) is refused here, before the label, rebadge, tag,
    # binding or any other write below touches the agent.
    if not is_new:
        _refusal = _onboard_unproven_resume_refusal(agent_uuid)
        if _refusal is not None:
            return _refusal

    # CRITICAL: Update request context so signature in response matches new identity
    try:
        from ..context import update_context_agent_id
        update_context_agent_id(agent_uuid)
    except Exception as e:
        logger.debug(f"Could not update context in onboard: {e}")

    # Refresh stale structured IDs when runtime model/client clearly changed.
    # Keeps UUID continuity while fixing misattribution (e.g., Claude label in Cursor+Codex).
    if _should_rebadge_agent_id(agent_id, model_type, client_hint):
        refreshed_agent_id = _generate_agent_id(model_type, client_hint)
        if refreshed_agent_id and refreshed_agent_id != agent_id:
            await _persist_rebadged_agent_id(agent_uuid, refreshed_agent_id)
            agent_id = refreshed_agent_id
            identity["agent_id"] = refreshed_agent_id
            logger.info(f"[ONBOARD] Rebadged agent_id -> {refreshed_agent_id}")

    # Set label if requested (and different from current)
    _label_renamed_from: Optional[str] = None
    if name and name != agent_label:
        # Resolved form: a collision renames this agent to `{name}_{uuid8}`,
        # and reporting `name` regardless told the agent it holds a label the
        # database does not have. Verified 2026-08-26 against the live server:
        # a second mint of the same name returned display_name="ZzTestCollision"
        # while core.agents held "ZzTestCollision_4dc58779". Every resident
        # surface resolves by exact label, so that divergence is how a renamed
        # resident goes missing with nothing anywhere reporting it.
        applied = await set_agent_label_resolved(agent_uuid, name, session_key=session_key)
        if applied:
            if applied != name:
                _label_renamed_from = name
                logger.warning(
                    "[ONBOARD] %s requested label %r but was renamed to %r "
                    "(another active agent holds %r)",
                    agent_uuid[:8], name, applied, name,
                )
            agent_label = applied
            # Refresh identity object
            identity["label"] = applied
        else:
            logger.warning(f"[ONBOARD] set_agent_label returned False for {agent_uuid[:8]}... name={name}")
            # Fallback: use the name for this response even if DB persistence failed
            if agent_label is None:
                agent_label = name
                identity["label"] = name

    # S8a Phase-1: default-stamp class tag on fresh identities so the class
    # partition (ephemeral / resident / ...) is populated from onboard rather
    # than left to out-of-band SDK writes that only fire for resident
    # subclasses. Rule lives in src/grounding/onboard_classifier.py; see
 # .
    _stamped_tags: Optional[list] = None
    _stamp_ran = False
    if is_new:
        try:
            _stamped_tags = await _stamp_default_tags_on_onboard(agent_uuid, name)
            _stamp_ran = True
        except Exception as e:
            logger.debug(f"[ONBOARD] default-stamp failed (non-fatal): {e}")

    # HOST SESSION: an adapter may declare which vendor session this identity
    # was minted in. Recorded once, on a fresh identity only (a resume keeps
    # whatever its mint recorded), and never allowed to fail the onboard.
    if is_new and arguments.get("host_session") is not None:
        await _record_host_session(agent_uuid, arguments.get("host_session"))
    if is_new and arguments.get("spawned_under") is not None:
        await _record_spawned_under(agent_uuid, arguments.get("spawned_under"))

    # CONCURRENT IDENTITY BINDING (#123): if the client declared a process
    # fingerprint, record the binding and run audit-only collision detection.
    # Fire-and-forget — declaration-only, never resolves or recovers identity.
    _raw_fp = arguments.get("process_fingerprint")
    if _raw_fp is not None:
        try:
            from .process_binding import validate_fingerprint, record_binding_bg
            _fp = validate_fingerprint(_raw_fp)
            if _fp is not None:
                from src.background_tasks import create_tracked_task

                # PPID LINEAGE VERIFICATION (#128): if parent_agent_id and
                # ppid are both present, sequence the verifier after the
                # binding upsert so the UPDATE has a row to write to.
                # Otherwise just schedule the binding alone.
                _do_verify = bool(_parent_agent_id) and bool(_fp.ppid)
                if _do_verify:
                    from .lineage_verification import verify_lineage_bg

                    async def _record_then_verify(
                        agent_uuid=agent_uuid, fp=_fp,
                        client_session_id=arguments.get("client_session_id"),
                        parent_uuid=_parent_agent_id,
                    ):
                        await record_binding_bg(agent_uuid, fp, client_session_id)
                        await verify_lineage_bg(
                            child_uuid=agent_uuid,
                            parent_uuid=parent_uuid,
                            child_host_id=fp.host_id,
                            child_ppid=fp.ppid,
                            child_pid=fp.pid,
                            child_pid_start_time=fp.pid_start_time,
                            child_transport=fp.transport,
                        )

                    create_tracked_task(
                        _record_then_verify(),
                        name="record_and_verify_process_binding",
                    )
                else:
                    create_tracked_task(
                        record_binding_bg(
                            agent_uuid,
                            _fp,
                            arguments.get("client_session_id"),
                        ),
                        name="record_process_binding",
                    )
        except Exception as e:
            logger.debug(f"[PROCESS_BINDING] onboard scheduling failed (non-fatal): {e}")

    # TRAJECTORY IDENTITY: Store genesis signature if provided (optional, non-blocking)
    # An agent whose runtime computes a trajectory signature (an embodied
    # runtime such as anima-mcp, for one) can include it in its onboard call.
    trajectory_result = None
    trajectory_signature = arguments.get("trajectory_signature")
    if trajectory_signature and isinstance(trajectory_signature, dict):
        try:
            from src.trajectory_identity import (
                TrajectorySignature,
                caller_signature_dict,
                store_genesis_signature,
            )
            # Held to schema 1: a caller may not plant a server-schema genesis.
            sig = TrajectorySignature.from_dict(caller_signature_dict(trajectory_signature))
            stored = await store_genesis_signature(agent_uuid, sig)
            if stored:
                trajectory_result = {
                    "genesis_stored": True,
                    "confidence": sig.identity_confidence,
                    "observations": sig.observation_count,
                }
                logger.info(f"[TRAJECTORY] Stored genesis for {agent_uuid[:8]}... at onboard")
        except Exception as e:
            logger.debug(f"[TRAJECTORY] Could not store genesis at onboard: {e}")
            # Non-blocking - trajectory is optional

    # STEP 3: Generate stable session ID
    # Import helper to ensure consistent format
    from .shared import make_client_session_id
    stable_session_id = make_client_session_id(agent_uuid)

    # STEP 4: Register binding under stable session ID (in v2 cache)
    # This allows future calls using stable_session_id to find the agent
    # even if the transport session key changes
    await _cache_session(stable_session_id, agent_uuid, display_agent_id=agent_id)

    # Persist the stable session ID too, not just the transport/base session key.
    # Otherwise a Redis miss on the returned client_session_id can fall through to
    # PATH 3 and create an unrelated UUID.
    await _perform_session_bind(
        agent_uuid,
        stable_session_id,
        display_agent_id=agent_id,
        source="onboard_stable_session",
    )

    # Also register in O(1) prefix index (legacy support)
    try:
        from .shared import _register_uuid_prefix
        uuid_prefix = agent_uuid[:12]
        _register_uuid_prefix(uuid_prefix, agent_uuid)
    except ImportError:
        pass

    # STEP 4b: Pin onboard identity for transport-level session continuity
    # When Claude.ai doesn't pass client_session_id, dispatch_tool() can
    # use this pin to inject the correct session ID based on transport fingerprint.
    # This prevents knowledge graph attribution from scattering across random UUIDs.
    #
    # Dispatched-child onboards write the pin only-if-absent: a spawned helper
    # shares the driver's exact fingerprint, and an unconditional write
    # here CAPTURES the driver's argument-less resolution for the rest of
    # the session (incident 2026-06-10 — see
    # DISPATCHED_CHILD_PIN_NX_SPAWN_REASONS
    # in identity/session.py for the full mechanism).
    #
    # EXPLICITLY-DECLARED spawn_reason only, not the descriptive
    # `_spawn_reason` default. A parent and prior thread nodes do not
    # declare dispatch; an omitted reason defaults to "new_session".
    # A legitimate fresh DRIVER must be able to replace its dead
    # predecessor's still-live pin (council block, PR #604). The cost:
    # a dispatched child that omits spawn_reason keeps today's displacing write;
    # that boundary is documented on the constant and in
    # docs/ontology/identity.md.
    try:
        logger.debug(
            "[ONBOARD_PIN] base session key present=%s length=%s",
            bool(base_session_key),
            len(base_session_key) if base_session_key else 0,
        )
        _oauth_cid = getattr(signals, "oauth_client_id", None)
        if _derived_source in ("oauth_client_id", "pinned_onboard_session") and _oauth_cid:
            base_fp = _extract_base_fingerprint(_oauth_cid, allow_oauth=True)
        else:
            base_fp = _extract_base_fingerprint(base_session_key)
        from .session import DISPATCHED_CHILD_PIN_NX_SPAWN_REASONS
        await set_onboard_pin(
            base_fp,
            agent_uuid,
            stable_session_id,
            client_hint=client_hint,
            model_type=model_type,
            user_agent=signals.user_agent if signals else None,
            if_absent=(
                arguments.get("spawn_reason")
                in DISPATCHED_CHILD_PIN_NX_SPAWN_REASONS
            ),
        )
        # Longer-lived recovery anchor alongside the pin. The pin's 30-minute
        # TTL is a routing hint scoped to a recent onboard; when it lapses,
        # session-key derivation rotates and dispatch used to mint a phantom
        # UUID. The anchor is read ONLY at that pre-mint moment. A subagent
        # that must not displace the driver's pin must not displace its anchor
        # either, so the NX decision is shared.
        if (
            arguments.get("spawn_reason")
            not in DISPATCHED_CHILD_PIN_NX_SPAWN_REASONS
            and not str(base_fp or "").startswith("oauth:")
        ):
            from .session import set_identity_anchor
            await set_identity_anchor(
                base_fp,
                agent_uuid,
                stable_session_id,
                client_session_id=stable_session_id,
                client_hint=client_hint,
                model_type=model_type,
                user_agent=signals.user_agent if signals else None,
            )
    except Exception as e:
        logger.warning(f"[ONBOARD_PIN] Could not set pin: {e}")

    # STEP 5: Build thread context (async — must happen before sync helper)
    thread_context = None
    try:
        db = get_db()
        thread_info = await db.get_agent_thread_info(agent_uuid)
        if thread_info and thread_info.get("thread_id"):
            _tid = thread_info["thread_id"]
            all_nodes = await db.get_thread_nodes(_tid)
            from src.thread_identity import build_fork_context
            thread_context = build_fork_context(
                thread_id=_tid,
                position=thread_info.get("thread_position", 1),
                parent_uuid=thread_info.get("parent_agent_id") or _parent_agent_id,
                spawn_reason=_spawn_reason,
                all_nodes=all_nodes,
                agent_uuid=agent_uuid,
                minted_fresh=bool(is_new),
            )
    except Exception as e:
        logger.debug(f"[THREAD] Could not build thread context: {e}")

    # STEP 6: Build response
    verbose, response_mode = _derive_onboard_response_mode(arguments)
    try:
        from ..context import get_session_resolution_source, get_session_proof_origin
        continuity_source = get_session_resolution_source()
        proof_origin = get_session_proof_origin()
    except Exception:
        continuity_source = None
        proof_origin = None
    continuity_support = continuity_token_support_status()
    continuity_token = create_continuity_token(
        agent_uuid,
        stable_session_id,
        model_type=model_type,
        client_hint=client_hint,
    )

    from src.model_harness_provenance import build_runtime_provenance

    runtime_provenance = build_runtime_provenance(
        arguments,
        signals=signals,
        fallback_model_identifier=model_type,
        fallback_model_source=(
            "caller_declared"
            if arguments.get("model_type")
            else "transport_inferred"
        ),
        fallback_harness_type=client_hint,
    )

    response_agent_id = _resolve_response_agent_id(agent_uuid, agent_id)
    identity_resolution_outcome = _derive_identity_resolution_outcome(
        identity, is_new, force_new, _spawn_reason
    )
    tool_mode_info = _build_tool_mode_info(verbose)
    _lineage_for_response, _r2_provisional_lineage = await _apply_r2_lineage_state(
        agent_uuid, _lineage_for_response
    )
    # Return storage truth, never merely echo the caller's requested marker.
    # Both creation writers have completed by this point. If persistence
    # failed, raced with a legacy row, or the row lacks provenance, omission is
    # more honest than telling an adapter the value was recorded.
    (
        recorded_onboard_origin,
        recorded_onboard_origin_basis,
    ) = await _get_recorded_onboard_provenance(agent_uuid)

    result = build_onboard_response_data(
        agent_uuid=agent_uuid,
        response_agent_id=response_agent_id,
        agent_label=agent_label,
        stable_session_id=stable_session_id,
        is_new=is_new,
        force_new=force_new,
        client_hint=client_hint,
        was_archived=_was_archived,
        trajectory_result=trajectory_result,
        parent_agent_id=_parent_agent_id,
        thread_context=thread_context,
        verbose=verbose,
        continuity_source=continuity_source,
        continuity_support=continuity_support,
        continuity_token=continuity_token,
        identity_resolution_outcome=identity_resolution_outcome,
        system_activity=_get_system_evidence() if verbose else None,
        tool_mode_info=tool_mode_info,
        lineage_state=_lineage_for_response,
        provisional_lineage=_r2_provisional_lineage,
        proof_origin=proof_origin,
        response_mode=response_mode,
        model_type=model_type,
        runtime_provenance=runtime_provenance,
        onboard_origin=recorded_onboard_origin,
        onboard_origin_basis=recorded_onboard_origin_basis,
    )

    await _maybe_write_bootstrap_checkin(arguments, agent_uuid, client_hint, result)

    # S1-a (2026-04-24): grace-period deprecation surface. onboard() called
    # with continuity_token AND without force_new=true is the retired
    # cross-process-instance resume path. `force_new` is set once at the top
    # of this handler (L1180) from arguments and never reassigned — signal is
    # honest. Non-string token inputs (adversarial list/dict/bytes) would
    # otherwise inflate grace-period telemetry without holding a real token.
 # / §6.
    _caller_token = arguments.get("continuity_token")
    if not isinstance(_caller_token, str) or not _caller_token:
        _caller_token = None
    _emit_continuity_token_deprecation(
        response_dict=result,
        used_token_for_resume=(_caller_token is not None) and not force_new,
        token_str=_caller_token,
        agent_uuid=agent_uuid,
        response_agent_id=response_agent_id,
        client_hint=client_hint,
        model_type=model_type,
    )

    # Resident registration verdict. Registering a resident has two halves --
    # the name must be on this deployment's UNITARES_RESIDENTS roster, and the
    # privileged tags are granted only here, only at mint -- and nothing used
    # to connect them. An off-roster name minted an `ephemeral` identity that
    # reported success and was archived by the orphan sweep days later, with
    # the only signal a per-cycle SDK warning that never named the cause.
    #
    # Reported only on a fresh mint, which is where the decision is actually
    # made and the only point at which it can still be changed: privileged
    # tags cannot be added to an existing identity by that identity.
    if _stamp_ran:
        try:
            from src.grounding.onboard_classifier import resident_registration
            registration = resident_registration(name, _stamped_tags)
            if registration:
                result["resident_registration"] = registration
                if registration["status"] in ("not_on_roster", "no_roster_configured"):
                    logger.warning(
                        "[ONBOARD] %s minted WITHOUT resident tags (%s) — %s",
                        f"{agent_uuid[:8]}...", registration["status"], name,
                    )
        except Exception as e:
            # Never let a response annotation fail a mint -- but this block
            # exists to make an off-roster mint visible, so don't fail silently.
            logger.warning(
                "[ONBOARD] resident_registration check failed for %s (%s): %s",
                f"{agent_uuid[:8]}...", name, e,
            )

    # A collision rename is otherwise invisible to the caller: display_name
    # now carries the applied label, but nothing said the requested one was
    # refused. Report it so an agent (or its operator) can act, rather than
    # discovering weeks later that a resident never matched its roster label.
    if _label_renamed_from:
        result["label_renamed"] = {
            "requested": _label_renamed_from,
            "applied": agent_label,
            "reason": "label_taken_by_active_agent",
            "detail": (
                f"{_label_renamed_from!r} is already held by another active "
                f"agent, so this identity was minted as {agent_label!r}. "
                "Labels are cosmetic and identity is the uuid, but resident "
                "surfaces resolve by exact label — if this agent is meant to "
                "be the resident named "
                f"{_label_renamed_from!r}, free that name (archive or rename "
                "the incumbent) and bootstrap again."
            ),
        }

    # Temporal narrator — contextual time awareness (silence by default)
    try:
        from src.temporal import build_temporal_context
        temporal = await build_temporal_context(agent_uuid, get_db())
        if temporal:
            result["temporal_context"] = temporal
    except Exception:
        pass  # Temporal narrator is non-critical

    logger.info(f"[ONBOARD] Agent {agent_uuid[:8]}... onboarded (is_new={is_new}, label={agent_label})")

    _log_identity_resolution_observation(arguments, agent_uuid)

    # Identity Honesty Part C: onboard-triggered orphan sweep REMOVED.
    # It was the driver of 'agent archived almost immediately' — catching
    # siblings of fresh onboards via the 2h zero_update_hours heuristic.
    # With ghost creation gated upstream (PATH 0 + FALLBACK 2), the nightly
    # sweep in src/background_tasks.py is sufficient. Users who want an
    # immediate sweep can still call the archive_orphan_agents tool.

    # Presence lease: successful onboard is enough proof that this process is
    # live, even before its first check-in. Acquire/heartbeat best-effort so the
    # archival liveness gate does not treat onboard+tool-use agents as dead.
    try:
        from src.mcp_handlers.identity.agent_presence_lease import (
            schedule_agent_presence_heartbeat,
        )

        schedule_agent_presence_heartbeat(agent_uuid, stable_session_id)
    except Exception as _presence_err:  # pragma: no cover - defensive fail-open
        logger.debug(
            f"[AGENT_PRESENCE] onboard scheduling failed (non-fatal): {_presence_err}"
        )

    # Use lite_response to skip redundant signature
    arguments["lite_response"] = True
    return success_response(result, agent_id=agent_uuid, arguments=arguments)

# =============================================================================
# TRAJECTORY IDENTITY VERIFICATION TOOL
# =============================================================================

@mcp_tool("verify_trajectory_identity", timeout=10.0)
async def handle_verify_trajectory_identity(arguments: Dict[str, Any]) -> Sequence[TextContent]:
    """
    VERIFY_TRAJECTORY_IDENTITY - Two-tier identity verification via trajectory signature.

    Verifies agent identity using the Trajectory Identity framework:
    - Tier 1 (Coherence): Compare to recent signature (short-term consistency)
    - Tier 2 (Lineage): Compare to genesis signature (long-term identity continuity)

    Args:
        trajectory_signature: The current trajectory signature to verify (dict with:
            preferences, beliefs, attractor, recovery, relational, stability_score,
            identity_confidence, observation_count)
        coherence_threshold: Optional threshold for Tier 1 (default: 0.7)
        lineage_threshold: Optional threshold for Tier 2 (default: 0.6)

    Returns:
        Verification result with tier details and overall verdict.
    """
    # Get agent UUID from context
    from ..context import get_context_agent_id
    agent_uuid = get_context_agent_id()

    if not agent_uuid:
        return error_response("Identity not resolved. Call identity() or onboard() first.")

    trajectory_signature = arguments.get("trajectory_signature")
    if not trajectory_signature or not isinstance(trajectory_signature, dict):
        return error_response(
            "trajectory_signature is required",
            recovery={
                "action": "Include the trajectory signature your runtime computed (a TrajectorySignature dict)",
                "example": "verify_trajectory_identity(trajectory_signature={...})"
            }
        )

    coherence_threshold = arguments.get("coherence_threshold", 0.7)
    lineage_threshold = arguments.get("lineage_threshold", 0.6)

    try:
        from src.trajectory_identity import TrajectorySignature, verify_trajectory_identity

        sig = TrajectorySignature.from_dict(trajectory_signature)
        result = await verify_trajectory_identity(
            agent_uuid,
            sig,
            coherence_threshold=coherence_threshold,
            lineage_threshold=lineage_threshold
        )

        if result.get("error"):
            return error_response(result["error"])

        return success_response(result, agent_id=agent_uuid, arguments=arguments)

    except Exception as e:
        logger.error(f"[TRAJECTORY] Verification failed: {e}")
        return error_response(f"Trajectory verification failed: {e}")

@mcp_tool("get_trajectory_status", timeout=10.0)
async def handle_get_trajectory_status(arguments: Dict[str, Any]) -> Sequence[TextContent]:
    """
    GET_TRAJECTORY_STATUS - Check trajectory identity status for an agent.

    Returns information about the agent's trajectory identity including:
    - Whether genesis signature exists
    - Current signature details
    - Lineage similarity (if both exist)
    - Drift detection status

    No arguments required - uses current session identity.
    """
    # Get agent UUID from context
    from ..context import get_context_agent_id
    agent_uuid = get_context_agent_id()

    if not agent_uuid:
        return error_response("Identity not resolved. Call identity() or onboard() first.")

    try:
        from src.trajectory_identity import get_trajectory_status

        result = await get_trajectory_status(agent_uuid)

        if result.get("error"):
            return error_response(result["error"])

        # Add trust tier to status response (S6 Option B: substrate-earned routing)
        try:
            from src.identity.trust_tier_routing import resolve_trust_tier
            from src.db import get_db
            identity = await get_db().get_identity(agent_uuid)
            if identity and identity.metadata:
                _meta = mcp_server.agent_metadata.get(agent_uuid)
                result["trust_tier"] = await resolve_trust_tier(
                    agent_uuid,
                    identity.metadata,
                    prefetched_tags=getattr(_meta, "tags", None) if _meta else None,
                    prefetched_label=getattr(_meta, "label", None) if _meta else None,
                )
        except Exception as e:
            logger.warning(
                f"[TRAJECTORY] trust_tier enrichment failed for {agent_uuid[:8]}...: {e}"
            )

        return success_response(result, agent_id=agent_uuid, arguments=arguments)

    except Exception as e:
        logger.error(f"[TRAJECTORY] Status check failed: {e}")
        return error_response(f"Trajectory status check failed: {e}")

async def _create_spawned_edge_bg(
    child_id: str, parent_id: str, reason: str | None
):
    """Create SPAWNED edge in AGE graph (fire-and-forget background task)."""
    try:
        db = get_db()
        from src.db.age_queries import create_spawned_edge, create_agent_node
        # Ensure both Agent nodes exist
        q, p = create_agent_node(parent_id)
        await db.graph_query(q, p)
        q, p = create_agent_node(child_id)
        await db.graph_query(q, p)
        # Create edge
        q, p = create_spawned_edge(parent_id, child_id, spawn_reason=reason)
        await db.graph_query(q, p)
        logger.info(f"[SPAWNED] Created edge {parent_id[:8]}... -> {child_id[:8]}...")
    except Exception as e:
        logger.warning(f"SPAWNED edge creation failed (non-fatal): {e}")


def _harness_onboarding_refusal():
    """The decline for a harness call under ``agent_only``, or None to proceed."""
    from src.identity.harness_onboarding import (
        harness_onboarding_declined_payload,
        harness_onboarding_policy,
    )

    policy, basis = harness_onboarding_policy()
    if policy != "agent_only":
        return None
    logger.info(
        "[ONBOARD] harness request declined: this server accepts agent-claimed "
        "identities only (policy basis=%s)",
        basis,
    )
    return success_response(harness_onboarding_declined_payload("onboard"))


async def _forget_unpersisted_identity(agent_uuid: Any, session_key: str) -> None:
    """Drop the session entries the resolver cached for an identity that is
    being declined before it was persisted. Only entries that name this
    identity are removed. Best effort: a failure here is logged, and the
    decline still stands."""
    if not isinstance(agent_uuid, str) or not agent_uuid:
        return
    from .persistence import _REDIS_WRITE_TIMEOUT
    from .shared import make_client_session_id, _session_identities

    keys = [key for key in {session_key, make_client_session_id(agent_uuid)} if key]
    # The in-process entries first, and all of them: this needs no I/O, so a
    # cache that stalls below cannot leave one behind for the next call to
    # resume.
    for key in keys:
        held = _session_identities.get(key)
        if isinstance(held, dict) and (
            held.get("bound_agent_id") or held.get("agent_uuid")
        ) == agent_uuid:
            _session_identities.pop(key, None)
    # Then the shared cache, each key on its own and each await bounded like
    # every Redis await on this path: a stalled cache must not turn the
    # decline into a timeout of the whole onboard.
    for key in keys:
        try:
            from src.cache import get_session_cache

            cache = get_session_cache()
            cached = await asyncio.wait_for(cache.get(key), timeout=_REDIS_WRITE_TIMEOUT)
            if isinstance(cached, dict) and cached.get("agent_id") == agent_uuid:
                await asyncio.wait_for(cache.unbind(key), timeout=_REDIS_WRITE_TIMEOUT)
        except (Exception, asyncio.TimeoutError) as exc:
            logger.warning(
                f"[ONBOARD] could not drop the cached session for declined identity "
                f"{agent_uuid[:8]}...: {exc}"
            )


async def _record_spawned_under(agent_uuid: str, declared: Any) -> bool:
    """Store a declared ``spawned_under`` on a freshly minted identity.

    See ``src.identity.harness_onboarding``: descriptive context only, never
    lineage. A malformed declaration or a failed write is logged and dropped;
    it never fails the onboard.
    """
    from src.identity.harness_onboarding import normalize_spawned_under

    try:
        record = normalize_spawned_under(declared)
    except ValueError as exc:
        logger.warning(f"[ONBOARD] spawned_under ignored for {agent_uuid[:8]}...: {exc}")
        return False
    if record is None:
        return False
    try:
        return await get_db().update_identity_metadata(
            agent_uuid, {"spawned_under": record}, merge=True
        )
    except Exception as exc:
        logger.warning(f"[ONBOARD] spawned_under not recorded for {agent_uuid[:8]}...: {exc}")
        return False


async def _record_host_session(agent_uuid: str, declared: Any) -> bool:
    """Store a declared vendor session on a fresh identity; never raise.

    See ``src.identity.host_session``: descriptive context only. A malformed
    declaration or a failed write is logged and dropped, because an onboard
    must not fail over optional context.
    """
    from src.identity.host_session import normalize_host_session

    try:
        record = normalize_host_session(declared)
    except ValueError as exc:
        logger.warning(f"[ONBOARD] host_session ignored for {agent_uuid[:8]}...: {exc}")
        return False
    if record is None:
        return False
    try:
        return await get_db().update_identity_metadata(
            agent_uuid, {"host_session": record}, merge=True
        )
    except Exception as exc:
        logger.warning(f"[ONBOARD] host_session not recorded for {agent_uuid[:8]}...: {exc}")
        return False


async def _stamp_default_tags_on_onboard(
    agent_uuid: str, name: Optional[str]
) -> Optional[list]:
    """Stamp default class tags from the onboard handler. Thin wrapper around
    ``stamp_default_class_tags`` in ``src.grounding.onboard_classifier``;
    keeps the original log line shape so onboard-specific log filters keep
    working. Phase-2 (2026-04-30) added the same stamp call to the
    auto-create sites in ``src/mcp_handlers/updates/phases.py`` directly,
    skipping this wrapper.
    """
    from src.grounding.onboard_classifier import stamp_default_class_tags

    meta = mcp_server.agent_metadata.get(agent_uuid)
    stamped = await stamp_default_class_tags(agent_uuid, name, meta=meta)
    if stamped is not None:
        logger.info(
            f"[ONBOARD] S8a default-stamp: {agent_uuid[:8]}... tagged {stamped} (name={name!r})"
        )
    # Returned so the mint response can report what registration actually
    # happened. `None` is meaningful here and distinct from `[]`: it means
    # stamping was SKIPPED because the caller supplied their own tags.
    return stamped


async def _seed_genesis_from_parent_bg(child_id: str, parent_id: str):
    """Seed child's trajectory_genesis from parent's trajectory_current.

 Ontology v2 Q2 reseed — R3-appendix and
    `src/trajectory_identity.seed_genesis_from_parent`. Primitive is
    permissive (no-op if parent lacks trajectory_current, refuses to
    clobber a tier>=2 genesis), so fire-and-forget here is safe.
    """
    try:
        from src.trajectory_identity import seed_genesis_from_parent
        result = await seed_genesis_from_parent(child_id, parent_id)
        if result.get("seeded"):
            logger.info(
                f"[SEED_GENESIS] Seeded {child_id[:8]}... genesis "
                f"from parent {parent_id[:8]}..."
            )
        else:
            logger.debug(
                f"[SEED_GENESIS] Skipped {child_id[:8]}... <- "
                f"{parent_id[:8]}...: {result.get('reason')}"
            )
    except Exception as e:
        logger.warning(f"seed_genesis_from_parent scheduling failed (non-fatal): {e}")


async def _r2_pre_check_and_declare(
    agent_uuid: str,
    parent_id: str,
    name: Optional[str],
    meta: Optional[Any],
    spawn_reason: Optional[str] = None,
) -> tuple[str, Optional[Dict[str, Any]]]:
    """R2 PR 3 — cross-role pre-check + lineage_declared emission.

    Returns ``(lineage_state, rejection_details)``:
      - ``("provisional", None)`` — declaration accepted; the row's
        ``lineage_declared_at`` was stamped (idempotent), the
        ``lineage_declared`` audit fired. Caller continues with
        existing lineage dispatches (R1 score, SPAWNED edge,
        genesis seed).
      - ``("rejected_cross_role", details)`` — class mismatch.
        ``parent_agent_id`` was cleared from ``core.identities`` and
        from in-memory metadata; ``lineage_cross_role_rejected`` audit
        fired. Caller MUST skip the downstream lineage dispatches —
        they would re-declare the lineage we just rejected.
      - ``("provisional", None)`` is also returned on the orphan/charitable
        accept path (parent or successor without a class tag).

    The class for the cross-role check is derived from the same
    classifier the onboard handler uses to stamp default tags later
    (`default_tags_for_onboard`). The classifier returns ``None`` when
    the caller already supplied tags; in that case we use the caller-
    supplied tags directly. The first tag is the "primary class" for
    envelope-comparison purposes (see
    ``src/grounding/onboard_classifier.py``).

    All DB and audit failures are caught + logged; this helper does
    NOT propagate exceptions. The lineage state returned reflects what
    actually committed: if `declare_lineage` raises, we still return
    ``"provisional"`` because the cross-role check passed and the
    caller should still dispatch (the FSM will pick up the missing
    declaration on the next sweep — `read_lineage_state` will return
    the row regardless).

    Awaiting DB calls from inside the handler matches the pattern
    already established in the surrounding onboard flow (e.g.
    ``set_agent_label`` at L1810, ``ensure_agent_persisted`` at
    L1680). Per CLAUDE.md the anyio-asyncpg deadlock is a concern
    for *new* MCP handlers; the onboard handler's existing posture
    on this is the precedent we follow.
    """
    from src.identity.lineage_lifecycle import (
        pre_check_cross_role,
        _emit_audit,
    )
    from src.identity.lineage_semantics import classify_parent_relationship
    from src.grounding.onboard_classifier import default_tags_for_onboard
    from src.db import get_db

    backend = get_db()

    # Liveness pre-check (declaration-time concurrent-sibling guard).
    # Declaring parent_agent_id attests ancestry, not that the parent exited.
    # If the named parent is a CURRENTLY-LIVE process, the declarant is a
    # concurrent sibling, not a successor — minting the edge is what produced
    # the 2026-06-14 false-archival chain (1b4172bb -> ad111882 -> d8c219dd).
    # Reject (clear + audit), mirroring the cross-role path. Symmetric with
    # PR #720's archival-time liveness guard.
    #   - dispatched child: exempt — the dispatcher is alive by design.
    #   - context continuation: exempt — the same live session continuing past
    #     a context boundary legitimately has a live "parent".
    #   - explicit / new_session: a live parent means concurrent sibling → reject.
    #     A dead parent stays provisional and R1 adjudicates (preserves the
    #     genuine serial-handoff signal).
    # The relationship classifier is the canonical registry for in-tree spawn
    # reasons. Unknown values fail closed into the liveness check instead of
    # silently acquiring a live-parent exemption (#1485).
    # Liveness = process binding OR agent:/ presence lease. Bindings only
    # exist for callers that sent process_fingerprint at onboard — ephemeral
    # agents never do, so the binding table is structurally blind to them
    # (the same blindness #720 patched at the archival site by OR-ing in
    # has_live_agent_lease). The lease is the liveness signal those agents
    # DO produce; either signal proves the parent is a live concurrent
    # sibling.
    # Best-effort: get_live_bindings returns [] and has_live_agent_lease
    # returns False on DB error → treated as not-live → allow, same
    # fail-open posture as #720.
    parent_relationship = classify_parent_relationship(spawn_reason)
    if not parent_relationship.allows_live_parent:
        from src.mcp_handlers.identity.process_binding import (
            get_live_bindings,
            has_live_agent_lease,
        )
        parent_uuid = parent_id
        try:
            _prec = await backend.get_identity(parent_id)
            if _prec:
                parent_uuid = (
                    _prec.get("agent_uuid")
                    or _prec.get("id")
                    or _prec.get("uuid")
                    or parent_id
                )
        except Exception as e:
            # Fail open: the liveness check below falls back to the raw
            # parent_id. Debug, not warning: get_identity returns an
            # IdentityRecord (no .get), so this raises on every explicit
            # handoff today; the fallback is the same value either way.
            logger.debug(
                f"[R2] parent uuid lookup failed for {parent_id[:8]}..., "
                f"using raw parent_id: {e}"
            )
        try:
            live_bindings = await get_live_bindings(parent_uuid)
        except Exception as e:
            logger.warning(
                f"[R2] liveness pre-check failed for {agent_uuid[:8]}...: {e}"
            )
            live_bindings = []
        live_lease = False
        if not live_bindings:
            # has_live_agent_lease is fail-soft internally (False on any
            # error), so no try/except is needed here.
            live_lease = await has_live_agent_lease(parent_uuid)
        if live_bindings or live_lease:
            try:
                await backend.clear_lineage_declaration(agent_uuid)
            except Exception as e:
                logger.warning(
                    f"[R2] coincidental: failed to clear lineage declaration "
                    f"for {agent_uuid[:8]}...: {e}"
                )
            if meta is not None:
                try:
                    meta.parent_agent_id = None
                    meta.spawn_reason = None
                except Exception:
                    pass
            try:
                await _emit_audit(
                    "lineage_coincidental_rejected",
                    agent_uuid,
                    details={
                        "claimed_parent_id": parent_id,
                        "reason": "parent_live_at_declaration",
                        "spawn_reason": spawn_reason,
                        "parent_relationship": parent_relationship.value,
                        "live_binding_count": len(live_bindings),
                        "live_lease": live_lease,
                    },
                )
            except Exception as e:
                logger.warning(
                    f"[R2] coincidental audit emit failed for "
                    f"{agent_uuid[:8]}...: {e}"
                )
            logger.info(
                f"[R2] Coincidental lineage rejected: {agent_uuid[:8]}... -> "
                f"{parent_id[:8]}... (parent live: {len(live_bindings)} "
                f"binding(s), lease={live_lease}, spawn_reason={spawn_reason})"
            )
            return "rejected_coincidental", None

    # Determine the successor's would-be primary class. The classifier
    # returns None when existing_tags is non-empty (caller-asserted
    # class) — in that branch use the caller's tags directly so the
    # check still runs with a real class, not a None.
    existing_tags = getattr(meta, "tags", None) if meta is not None else None
    successor_tags = default_tags_for_onboard(name, existing_tags)
    if successor_tags is None and existing_tags:
        successor_tags = list(existing_tags)
    successor_class = successor_tags[0] if successor_tags else None

    rejection = await pre_check_cross_role(parent_id, successor_class)

    if rejection is not None:
        # Clear parent_agent_id AND spawn_reason from the storage row
        # first so the downstream FSM never reads them back. PR 3
        # council fix (reviewer #2): the original rejection path only
        # cleared parent_agent_id; spawn_reason became asymmetric.
        # `clear_lineage_declaration` keeps both columns in sync.
        try:
            await backend.clear_lineage_declaration(agent_uuid)
        except Exception as e:
            logger.warning(
                f"[R2] cross-role: failed to clear lineage declaration for "
                f"{agent_uuid[:8]}...: {e}"
            )
        # Clear in-memory metadata so the same handler call's response
        # reflects the rejection (e.g. predecessor block omitted).
        # Council fix: also clear spawn_reason for symmetry with the
        # storage-side clear above.
        if meta is not None:
            try:
                meta.parent_agent_id = None
                meta.spawn_reason = None
            except Exception:
                pass
        # Emit audit event. _emit_audit is fail-soft inside; this
        # outer try is defense-in-depth against import-time errors.
        try:
            await _emit_audit(
                "lineage_cross_role_rejected",
                agent_uuid,
                details={
                    **rejection,
                    "claimed_parent_id": parent_id,
                },
            )
        except Exception as e:
            logger.warning(
                f"[R2] cross-role audit emit failed for "
                f"{agent_uuid[:8]}...: {e}"
            )
        logger.info(
            f"[R2] Cross-role rejected: {agent_uuid[:8]}... -> "
            f"{parent_id[:8]}... (parent={rejection['parent_class']}, "
            f"successor={rejection['successor_class']})"
        )
        return "rejected_cross_role", rejection

    # PR 3 council fix (architect F1): if the row is already in a
    # terminal state (archived after grace expiry, or demoted), the
    # FSM's terminal-state guard would permanently skip evaluation
    # even after `declare_lineage` stamps a fresh
    # `lineage_declared_at` — `lineage_archived_at` /
    # `lineage_demoted_at` are still set, so the FSM short-circuits
    # to `skipped_reason="terminal_state"` and the lineage is
    # silently dead while the response surfaces "provisional".
    # Reset terminal markers atomically here so re-onboarding actually
    # re-enters the FSM with a clean slate. Audit anchor for the prior
    # terminal state survives in `audit.events` (lineage_grace_expired
    # / lineage_demoted from the FSM's prior tick).
    try:
        existing_state = await backend.read_lineage_state(agent_uuid)
        if existing_state and (
            existing_state.get("lineage_archived_at") is not None
            or existing_state.get("lineage_demoted_at") is not None
        ):
            try:
                reset = await backend.reset_lineage_for_redeclaration(agent_uuid)
                if reset:
                    logger.info(
                        f"[R2] reset_lineage_for_redeclaration: cleared terminal "
                        f"state for {agent_uuid[:8]}... (re-declaring lineage to "
                        f"{parent_id[:8]}...)"
                    )
            except Exception as e:
                logger.warning(
                    f"[R2] reset_lineage_for_redeclaration failed: {e}"
                )
    except Exception as e:
        logger.debug(
            f"[R2] read_lineage_state pre-redeclare check failed (non-fatal): {e}"
        )

    # Accept path — stamp lineage_declared_at (idempotent) + emit
    # the lineage_declared audit. The FSM (PR 2) and sweeper (PR 4)
    # use lineage_declared_at as the grace-window anchor; an unstamped
    # row would archive immediately on first eval.
    try:
        await backend.declare_lineage(agent_uuid)
    except Exception as e:
        logger.warning(
            f"[R2] declare_lineage failed for {agent_uuid[:8]}...: {e}"
        )
    try:
        await _emit_audit(
            "lineage_declared",
            agent_uuid,
            details={
                "parent_id": parent_id,
                "successor_class": successor_class,
            },
        )
    except Exception as e:
        logger.warning(
            f"[R2] declare audit emit failed for {agent_uuid[:8]}...: {e}"
        )
    return "provisional", None


async def _score_lineage_continuity_bg(child_id: str, parent_id: str) -> None:
    """R1 onboard-time lineage scoring with the `marks` policy.

 "Caller policy" and §v3.3-D:
    onboard scores the declared lineage and stamps `provisional_lineage=true`
    on the successor's identity row when the verdict is `inconclusive`.
    `plausible` and `unsupported` are no-ops at this gate — orphan-archival
    is the enforcement path for `unsupported` (see spec §"Caller policy"
    line 256: re-scoring `unsupported` after maturation triggers archival,
    not onboard refusal).

    Fire-and-forget by design: the score does DB work (per-dim trajectory
    reconstruction + audit write), and onboard must not block on it.
    Mirrors `_seed_genesis_from_parent_bg` shape — non-fatal degradation,
    log-only on failure, no exception propagates to the onboard response.

    Almost every fresh successor will land at `inconclusive` until enough
    check-ins accumulate (per `min_observations=5` floor). That's the
    expected shadow-mode signal, not an error.
    """
    try:
        from src.identity.trajectory_continuity import score_trajectory_continuity
        score = await score_trajectory_continuity(parent_id, child_id)
        logger.info(
            f"[R1] Scored {parent_id[:8]}... -> {child_id[:8]}...: "
            f"verdict={score.verdict} plausibility={score.plausibility:.3f} "
            f"n_dims_used={score.n_dims_used} "
            f"calibration_status={score.calibration_status}"
        )
        if score.verdict == "inconclusive":
            backend = get_db()
            marked = await backend.mark_lineage_provisional(child_id, score.score_id)
            if marked:
                logger.info(
                    f"[R1] Marked {child_id[:8]}... provisional "
                    f"(score_id={score.score_id[:8]}..., parent={parent_id[:8]}...)"
                )
            else:
                logger.debug(
                    f"[R1] mark_lineage_provisional matched 0 rows for "
                    f"{child_id[:8]}... — identity row missing?"
                )
    except Exception as e:
        logger.debug(f"score_trajectory_continuity scheduling failed (non-fatal): {e}")
