"""
Core identity resolution logic.

Houses resolve_session_identity and agent ID generation. Name-claim
resolution (resolve_by_name_claim) was removed 2026-04-17 — `name` is a
cosmetic label, not an identity key.
"""

from __future__ import annotations

from contextvars import ContextVar
from typing import Optional, Dict, Any
from datetime import datetime, timedelta, timezone
import asyncio
import inspect
import uuid
import re
import time

from src.logging_utils import get_logger
from src.db import get_db
from src.identity.onboard_provenance import (
    OnboardOrigin,
    OnboardOriginBasis,
    normalize_onboard_origin,
    normalize_onboard_origin_basis,
)
from .persistence import (
    _get_redis,
    _cache_session,
    _shadow_mirror_session_binding,
    _redis_enabled,
    _agent_exists_in_postgres,
    _get_agent_label,
    _get_agent_status,
    _get_agent_id_from_metadata,
)

from config.governance_config import GovernanceConfig

logger = get_logger(__name__)

_PG_READ_TIMEOUT = 2.0

# Request-scoped deferred session-renewal descriptor captured when
# resolve_session_identity(..., refresh_activity=False) suppresses live writes
# ahead of the centralized caller-proof exemption gate, then consumed by
# refresh_resolved_session_activity(...) only if the call is admitted.
_deferred_session_renewal_ctx: ContextVar[Optional[Dict[str, Any]]] = ContextVar(
    "deferred_session_renewal", default=None
)


def _pg_session_primary_enabled() -> bool:
    """Whether PostgreSQL is the primary session-binding read source."""
    try:
        from config.governance_config import session_mirror_apply_enabled
        return bool(session_mirror_apply_enabled())
    except Exception:
        return True


# Spawn reasons that mark a mint as following a FAILED resume rather than a
# declared fresh start. These are the phantom-mint candidates: some caller
# already believed it had an identity when it arrived here.
_POST_RESUME_MISS_SPAWN_REASONS = frozenset({
    "dispatch_auto_mint",
    "auto_onboard_no_session",
    "orchestrated_thread_anchor",
})


def _created_identity_outcome(*, force_new: bool, spawn_reason: Optional[str]) -> str:
    """Classify a successful PATH 3 mint separately from the input lane."""
    if spawn_reason in _POST_RESUME_MISS_SPAWN_REASONS:
        return "minted_after_resume_miss"
    if force_new:
        return "minted_force_new"
    return "minted_fresh"


# Per-(session_key, reason) throttle for the fail-closed miss audit row.
#
# A long-lived client that keeps echoing a client_session_id whose binding is
# gone misses on EVERY call, and read tools still succeed unbound, so nothing
# tells the client to stop. Live 2026-09-16 → 09-24: one discord-bridge key
# missed ~140k times/day (50 calls per 30s HUD cycle), >75% of all audit rows.
#
# One row per key per window. The first miss is always written; a later row
# for the key carries ``suppressed_since_last``. A pending count is attached to
# the key's next row only if its last suppressed miss is less than one window
# old; otherwise, and for a key that went quiet (flushed at the next admitted
# miss on ANY key) or was evicted, it gets its own ``throttle_flush`` row
# carrying ``suppressed_last_at`` (wall time of its last suppressed miss), so
# time-bucketed trends can place the count where it happened. The row's own
# timestamp stays append time: backward-scanning readers of the JSONL stop at
# the first pre-cutoff row, so a backdated row would hide newer ones. A flush row stands for no miss of its own, so the
# total is ``count(*) FILTER (WHERE resolution_source IS DISTINCT FROM
# 'throttle_flush') + sum(suppressed_since_last)``. Counts pending at process
# exit, or for a key no later miss ever flushes, are lost, so that total is a
# lower bound, short by at most one window per key.
_RESOLVE_MISS_AUDIT_WINDOW_SECONDS = 600.0
_RESOLVE_MISS_AUDIT_MAX_KEYS = 4096
# Each audit write fsyncs on the request path, so one admission flushes at
# most this many closed keys; the rest stay pending for the next admission.
_RESOLVE_MISS_AUDIT_MAX_FLUSHES = 16
# (session_key, reason) -> {"written": monotonic, "pending": int, "fields":
# dict, "last_mono": monotonic, "last_at": iso wall time} (last = last
# suppressed miss)
_resolve_miss_audit_state: Dict[tuple, Dict[str, Any]] = {}
_resolve_miss_clock = time.monotonic


def _resolve_miss_wallclock() -> str:
    # Same clock AuditEntry uses for its own timestamp, but with the local UTC
    # offset attached, so a reader in a different time zone (or across a DST
    # change) places the suppressed misses at the right instant.
    return datetime.now().astimezone().isoformat()


def _reset_resolve_miss_audit_throttle() -> None:
    """Test hook: forget all throttle state."""
    _resolve_miss_audit_state.clear()


def _resolve_miss_audit_admit(
    session_key: str, reason: str, fields: Optional[Dict[str, Any]] = None,
) -> Optional[tuple]:
    """Decide whether this miss gets an audit row.

    Returns None when it falls inside the window of an already-written miss
    for the same key (the count is kept). Otherwise returns
    ``(suppressed_since_last, flushes)`` where ``flushes`` lists
    ``(session_key, reason, suppressed, fields, observed_at)`` for pending
    counts that get their own row: closed windows of other keys, an evicted
    key, or this key's own count when its last suppressed miss is stale.
    """
    now = _resolve_miss_clock()
    window = _RESOLVE_MISS_AUDIT_WINDOW_SECONDS
    key = (session_key, reason)
    state = _resolve_miss_audit_state.get(key)
    if state is not None and now - state["written"] < window:
        state["pending"] += 1
        state["last_mono"] = now
        state["last_at"] = _resolve_miss_wallclock()
        return None

    def _flush(k: tuple, st: Dict[str, Any]) -> tuple:
        return (k[0], k[1], st["pending"], st["fields"], st["last_at"])

    flushes = []
    suppressed = 0
    if state is not None and state["pending"]:
        if now - state["last_mono"] < window:
            suppressed = state["pending"]
        else:
            flushes.append(_flush(key, state))

    for other, st in list(_resolve_miss_audit_state.items()):
        if other == key or now - st["written"] < window:
            continue
        # Window closed: the next miss for this key would start a fresh row
        # anyway, so emit its pending count now rather than wait for one.
        if st["pending"]:
            if len(flushes) >= _RESOLVE_MISS_AUDIT_MAX_FLUSHES:
                continue  # stays pending; a later admission flushes it
            flushes.append(_flush(other, st))
        del _resolve_miss_audit_state[other]

    if key not in _resolve_miss_audit_state and len(_resolve_miss_audit_state) >= _RESOLVE_MISS_AUDIT_MAX_KEYS:
        # Bounded memory: evict the stalest entry, flushing its pending count.
        oldest = min(_resolve_miss_audit_state, key=lambda k: _resolve_miss_audit_state[k]["written"])
        st = _resolve_miss_audit_state.pop(oldest)
        if st["pending"]:
            flushes.append(_flush(oldest, st))
    _resolve_miss_audit_state[key] = {
        "written": now, "pending": 0, "fields": dict(fields or {}),
        "last_mono": now, "last_at": None,
    }
    return suppressed, flushes


def _audit_session_resolve_miss(
    *,
    session_key: str,
    reason: str,
    resume: bool,
    force_new: bool,
    token_agent_uuid: Optional[str],
    client_hint: Optional[str],
    model_type: Optional[str],
) -> None:
    fields = {
        "resume": resume,
        "force_new": force_new,
        "token_agent_uuid_present": bool(token_agent_uuid),
        "client_hint": client_hint,
        "model_type": model_type,
    }
    admitted = _resolve_miss_audit_admit(session_key, reason, fields)
    if admitted is None:
        return
    suppressed, flushes = admitted
    for f_key, f_reason, f_pending, f_fields, f_observed_at in flushes:
        try:
            from src.audit_log import audit_logger as _audit
            _audit.log_session_resolve_miss_observed(
                session_key=f_key,
                resolution_source="throttle_flush",
                reason=f_reason,
                resume=bool(f_fields.get("resume", True)),
                force_new=bool(f_fields.get("force_new", False)),
                token_agent_uuid_present=bool(f_fields.get("token_agent_uuid_present", False)),
                client_hint=f_fields.get("client_hint"),
                model_type=f_fields.get("model_type"),
                suppressed_since_last=f_pending,
                suppressed_last_at=f_observed_at,
            )
        except Exception as e:
            logger.debug(f"[PATH2_RESUME_MISS] audit flush failed (non-fatal): {e}")
    try:
        from src.audit_log import audit_logger as _audit
        try:
            from ..context import get_session_resolution_source
            resolution_source = get_session_resolution_source()
        except Exception:
            resolution_source = None
        _audit.log_session_resolve_miss_observed(
            session_key=session_key,
            resolution_source=resolution_source,
            reason=reason,
            resume=resume,
            force_new=force_new,
            token_agent_uuid_present=bool(token_agent_uuid),
            client_hint=client_hint,
            model_type=model_type,
            suppressed_since_last=suppressed,
        )
    except Exception as e:
        logger.debug(f"[PATH2_RESUME_MISS] audit write failed (non-fatal): {e}")


# =============================================================================
# AGENT ID GENERATION (model+date format)
# =============================================================================

_CLIENT_HINT_SHAPE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")


def _has_reserved_leading_token(value: str) -> bool:
    """True when a generated identifier component would enter reserved space."""
    from ..validators import RESERVED_NAMES, RESERVED_PREFIXES

    normalized = value.lower().replace("-", "_")
    leading_token = normalized.split("_", 1)[0]
    reserved_roots = {prefix.rstrip("_") for prefix in RESERVED_PREFIXES}
    return normalized in RESERVED_NAMES or leading_token in reserved_roots


def _format_agent_id_component(value: str, *, reserved_prefix: str) -> str:
    """Format a caller-derived component and neutralize reserved leading tokens."""
    component = value.strip()
    component = component.replace("-", " ").replace(".", " ").replace("_", " ")
    component = "_".join(word.capitalize() for word in component.split())
    if component and _has_reserved_leading_token(component):
        return f"{reserved_prefix}_{component}"
    return component


def _is_valid_client_hint(client_hint: Optional[str]) -> bool:
    """Validate client_hint is a short identifier, not free text.

    `client_hint` is meant to identify the client *type* (cursor, vscode,
    claude_desktop). Free-form descriptions ("Anthropic Claude, mobile app,
    dogfooding UX review") must not become identifier fragments — descriptors
    are not handles. Privileged namespace roots are also rejected here; the
    caller falls back to an anonymous/detected identity instead of minting an id
    that validate_agent_id_reserved_names later refuses.
    """
    if not client_hint:
        return False
    stripped = client_hint.strip()
    if stripped.lower() in ("unknown", "mcp", ""):
        return False
    if _has_reserved_leading_token(stripped):
        return False
    return bool(_CLIENT_HINT_SHAPE.match(stripped))


def _client_differs_from_model(client_hint: str, model_type: str) -> bool:
    """True if the client is a third-party wrapper, not native to the model vendor.

    Prevents e.g. Cursor using Claude from being labeled as 'Claude_Opus_20260313'
    instead of 'Cursor_Claude_Opus_20260313'.
    """
    hint = client_hint.lower()
    model = model_type.lower()

    if hint in ("unknown", ""):
        return False

    # Claude/Anthropic models: native clients contain "claude" or "anthropic"
    if "claude" in model or "anthropic" in model:
        return "claude" not in hint and "anthropic" not in hint

    # Gemini models: native clients contain "gemini" or "google"
    if "gemini" in model or "google" in model:
        return "gemini" not in hint and "google" not in hint

    # GPT/OpenAI models: native clients contain "chatgpt" or "openai"
    if "gpt" in model or "openai" in model:
        return "chatgpt" not in hint and "openai" not in hint

    return False


def _generate_agent_id(model_type: Optional[str] = None, client_hint: Optional[str] = None) -> str:
    """
    Generate agent_id in model+client+date format.

    When a third-party client uses a model from a different vendor,
    the client is prefixed to prevent identity confusion:
        ("claude-opus-4-5", "cursor") -> "Cursor_Claude_Opus_4_5_20251227"
        ("claude-opus-4-5", "claude_desktop") -> "Claude_Opus_4_5_20251227"

    Priority:
    1. model_type with third-party client -> "Client_Model_20251227"
    2. model_type alone -> "Model_20251227"
    3. client_hint -> "client_20251227"
    4. fallback -> "anon_20251227"

    Args:
        model_type: Model identifier (e.g., "claude-opus-4-5", "gemini-pro")
        client_hint: Client identifier (e.g., "cursor", "vscode", "claude_desktop")

    Returns:
        Human-readable agent_id string
    """
    timestamp = datetime.now().strftime("%Y%m%d")

    # Reject free-text client_hint before it can leak into the identifier.
    # Descriptors are not handles. Invalid shapes fall through as if no hint
    # was given.
    valid_hint = _is_valid_client_hint(client_hint)

    if model_type:
        # Normalize and format model name
        model = _format_agent_id_component(model_type, reserved_prefix="Model")

        # Third-party clients get prefixed to prevent identity confusion
        if valid_hint and _client_differs_from_model(client_hint, model_type):
            client = _format_agent_id_component(client_hint, reserved_prefix="Client")
            return f"{client}_{model}_{timestamp}"

        return f"{model}_{timestamp}"
    elif valid_hint:
        # Use client as fallback identifier (validator already restricts to
        # [A-Za-z0-9_-], so .strip().lower() is sufficient).
        client = client_hint.strip().lower()
        return f"{client}_{timestamp}"
    else:
        # Anonymous fallback. MUST NOT use a reserved prefix — the historical
        # f"mcp_{timestamp}" mint collided with validators.
        # validate_agent_id_reserved_names (RESERVED_PREFIXES includes 'mcp_'),
        # so every anonymous session's tool calls were rejected with
        # error_type=reserved_prefix. Invisible while tool_usage.success was
        # hardcoded-true; surfaced 2026-06-10 after PR #543 made recording
        # honest (~22-26k failure rows/day, all from auto-minted callers).
        # The mint↔gate coupling is pinned by tests/test_identity_core.py::
        # TestGenerateAgentId::test_auto_minted_names_pass_reserved_names_gate.
        return f"anon_{timestamp}"


def _generate_auto_label(model_type: Optional[str] = None, client_hint: Optional[str] = None) -> Optional[str]:
    """
    Generate a stable, deterministic label from client signals.

    Unlike _generate_agent_id (which includes date), this produces a
    time-independent label so repeated sessions converge to one identity.

    Examples:
        ("claude-opus-4", "claude-code") -> "claude-code-opus"
        ("claude-sonnet-4", None) -> "sonnet"
        (None, "cursor") -> "cursor"
        (None, None) -> None (can't generate)
    """
    parts = []

    # Client type first (if meaningful — same shape gate as _generate_agent_id)
    if _is_valid_client_hint(client_hint):
        parts.append(client_hint.strip().lower())

    # Model family (extract short name, drop version numbers)
    if model_type:
        model = model_type.strip().lower()
        # Extract model family: "claude-opus-4-5" -> "opus"
        for family in ["opus", "sonnet", "haiku"]:
            if family in model:
                parts.append(family)
                break
        else:
            # Non-Claude model: use full name
            parts.append(model.replace(" ", "-"))

    if not parts:
        return None

    return "-".join(parts)


def _normalize_model_type(model_type: str) -> str:
    """Normalize model_type to a canonical family name for session key suffixing.

    Used by handle_identity_adapter and handle_onboard_v2 to prevent identity
    collision across different models from the same transport.

    Examples:
        "claude-opus-4-5" -> "claude"
        "gemini-pro" -> "gemini"
        "gpt-4o" -> "gpt"
    """
    normalized = model_type.lower().replace("-", "_").replace(".", "_")
    if "claude" in normalized:
        return "claude"
    elif "gemini" in normalized:
        return "gemini"
    elif "gpt" in normalized or "chatgpt" in normalized:
        return "gpt"
    elif "composer" in normalized or "cursor" in normalized:
        return "composer"
    elif "llama" in normalized:
        return "llama"
    return normalized


# =============================================================================
# SOFT TRAJECTORY VERIFICATION (v2.8)
# =============================================================================

async def _soft_verify_trajectory(
    agent_uuid: str,
    trajectory_signature: Optional[dict],
    source: str,
) -> Dict[str, Any]:
    """Soft trajectory verification for PATH 1/2 resumption.

    Checks whether a resumed identity can be verified via trajectory signature.
    Fail-open: exceptions or missing data never block resumption.

    Returns:
        {"verified": bool, "warning": str|None, "checked": bool}
    """
    try:
        from src.trajectory_identity import get_trajectory_status
        traj_status = await get_trajectory_status(agent_uuid)

        has_genesis = bool(
            traj_status
            and not traj_status.get("error")
            and traj_status.get("has_genesis")
        )

        if not has_genesis:
            # Nothing to verify against
            return {"verified": True, "checked": False, "warning": None}

        if not trajectory_signature or not isinstance(trajectory_signature, dict):
            logger.info(
                f"[TRAJECTORY] Soft warning on {source} resume for {agent_uuid[:8]}... — "
                f"genesis exists but no signature provided"
            )
            return {"verified": False, "checked": False, "warning": "trajectory_unverified"}

        # Signature provided — verify it
        from src.trajectory_identity import TrajectorySignature, verify_trajectory_identity
        sig = TrajectorySignature.from_dict(trajectory_signature)
        verification = await verify_trajectory_identity(agent_uuid, sig)

        if verification and verification.get("checked") is False:
            # The supplied signature is of another schema or instrument era
            # than the stored ones, so nothing could be compared: the same
            # standing as supplying no signature.
            logger.info(
                f"[TRAJECTORY] Soft warning on {source} resume for {agent_uuid[:8]}... — "
                f"signature not comparable with the stored signatures"
            )
            return {"verified": False, "checked": False, "warning": "trajectory_unverified"}

        if verification and not verification.get("verified", True):
            lineage_sim = verification.get("tiers", {}).get("lineage", {}).get("similarity", 1.0)
            logger.info(
                f"[TRAJECTORY] Soft verification failed on {source} resume for {agent_uuid[:8]}... "
                f"(lineage={lineage_sim:.3f})"
            )
            return {
                "verified": False,
                "checked": True,
                "warning": "trajectory_mismatch",
                "lineage_similarity": lineage_sim,
            }

        logger.debug(f"[TRAJECTORY] Soft verification passed on {source} resume for {agent_uuid[:8]}...")
        return {"verified": True, "checked": True, "warning": None}

    except Exception as e:
        logger.debug(f"[TRAJECTORY] Soft verification exception on {source} resume: {e}")
        return {"verified": True, "checked": False, "warning": None}


# =============================================================================
# CORE IDENTITY RESOLUTION (3 paths)
# =============================================================================

def _substrate_check_unavailable(agent_uuid: str, uuid_key: str, source: str) -> Dict[str, Any]:
    """Refusal for an HTTP resume when the claims lookup itself failed and the
    UUID may be substrate-anchored (#2682): it was last seen with a claim, or
    this process has not loaded the claims table yet.

    Once the table has loaded, a UUID not seen with a claim falls through, so
    an unreachable claims table blocks ordinary agents only until the first
    load succeeds (a restart during an outage); an enrolled resident, which
    must come over UDS anyway, is not let in over HTTP by the outage.
    """
    from src.substrate.verification import substrate_claims_loaded

    loaded = substrate_claims_loaded()
    logger.warning(
        "[SUBSTRATE_HTTP_REJECT] %s claims lookup failed for %s... (%s) — "
        "refusing the HTTP resume",
        source, agent_uuid[:8],
        "last seen substrate-anchored" if loaded else "claims not loaded yet",
    )
    if loaded:
        message = (
            f"Agent {agent_uuid[:8]}... is substrate-anchored and its claim "
            f"could not be checked. Resume over HTTP is refused; connect via "
            f"the UNITARES_UDS_SOCKET path, or retry when the server recovers."
        )
    else:
        message = (
            "The server could not check whether this agent is substrate-"
            "anchored (its claims are not loaded yet), so resume over HTTP is "
            "refused for now. Retry shortly."
        )
    return {
        "resume_failed": True,
        "error": "substrate_check_unavailable",
        uuid_key: agent_uuid,
        "message": message,
    }


async def substrate_http_reject(*args, **kwargs):
    """Public gate rejecting HTTP resume for substrate-anchored UUIDs."""
    return await _substrate_http_reject(*args, **kwargs)


async def _substrate_http_reject(agent_uuid: str, source: str):
    """S19 extension (#802): a substrate-anchored UUID must not resume over a
    non-UDS (HTTP) transport via ANY session path — not just continuity_token.

    The original S19 gate (PATH 2.8 / the pre-PATH-1 token gate) only fires when
    the caller presents a `continuity_token` (`token_agent_uuid`). A caller who
    knows a substrate resident's UUID can EVADE it by resuming through the
    `agent-{uuid12}` prefix-bind form (PATH 1 cache hit) or a PG session row
    (PATH 2) with NO token — `token_agent_uuid` is None, so the gate is skipped
    and the resident's UUID is returned. On a shared-fingerprint localhost host
    the scope-(a) per-path fingerprint check also passes, so this is the
    same-fingerprint co-resident residual called out in #802.

    This helper applies the same substrate-claims gate to a session-resolved
    `agent_uuid`. It is self-scoping: a UUID with no `core.substrate_claims` row
    returns None (no rejection), so non-substrate and non-enrolled agents are
    unaffected and future enrollment extends coverage with no code change. A
    legitimate resident connects over UDS (peer_pid present) and via PATH 0
    (agent_uuid direct), never the prefix/session path over HTTP, so a substrate
    UUID arriving here without a kernel-attested peer PID is never legitimate.

    Returns a `resume_failed` refusal dict when rejected, else None. If the
    claims lookup fails over HTTP, a UUID last seen with a claim, or any UUID
    before this process has loaded the claims table, is refused
    (`substrate_check_unavailable`); otherwise the error fails OPEN (returns
    None) so it does not break resolution for ordinary agents.
    """
    # Only a proven UDS caller (a peer PID) returns before the lookup, so a
    # failure below, including reading the signals, comes from a request not
    # shown to be UDS.
    try:
        from src.mcp_handlers.context import get_session_signals
        _signals = get_session_signals()
        _peer_pid = _signals.peer_pid if _signals else None
        if _peer_pid is not None:
            # UDS path — the kernel can attest the peer; let normal
            # substrate verification (handler_gate) judge it.
            return None
        from src.substrate.verification import fetch_substrate_claim
        _claim = await fetch_substrate_claim(agent_uuid)
        if _claim is None:
            return None  # not substrate-anchored — unaffected
        logger.warning(
            "[SUBSTRATE_HTTP_REJECT] %s resume for substrate-anchored UUID "
            "%s... over HTTP — refusing. Resident must connect via "
            "UNITARES_UDS_SOCKET.",
            source, agent_uuid[:8],
        )
        return {
            "resume_failed": True,
            "error": "substrate_anchored_uuid_requires_uds",
            "agent_uuid": agent_uuid,
            "message": (
                f"Agent {agent_uuid[:8]}... is substrate-anchored "
                f"({_claim.expected_launchd_label}). Session/prefix resume is "
                f"not accepted over HTTP. Connect via the UNITARES_UDS_SOCKET "
                f"path so the kernel can attest peer credentials."
            ),
        }
    except Exception as exc:
        from src.substrate.verification import known_substrate_claimed

        if known_substrate_claimed(agent_uuid):
            return _substrate_check_unavailable(agent_uuid, "agent_uuid", source)
        logger.warning(
            "[SUBSTRATE_HTTP_REJECT] %s gate raised for %s...: %s; falling "
            "through to existing resolution",
            source, agent_uuid[:8], exc, exc_info=True,
        )
        return None


async def _keyed_redis_binding(session_key: str) -> tuple[Optional[str], Optional[str]]:
    """(agent_uuid, bind_ip_ua) of the verified session binding for a keyed id, or Nones.

    Returns ``(None, None)`` immediately when optional Redis is disabled:
    ``_resolve_keyed`` already failed against PostgreSQL ``core.identities``,
    which lives in the same PostgreSQL database as ``core.session_bindings``,
    so there is no separate store to degrade to unless optional Redis is
    enabled (default Redis-off installs fail closed with
    ``lookup_unavailable`` without issuing a redundant second PG query).
    When optional Redis is enabled, ``SessionCache.get()`` is consulted — under
    ``UNITARES_SESSION_MIRROR_APPLY=1`` it fails closed on PostgreSQL outage
    (degrading only if identity-table lookup failed while session-binding
    lookup succeeded), and under ``UNITARES_SESSION_MIRROR_APPLY=0`` rollback
    it degrades to the verified Redis binding.
    """
    if not _redis_enabled():
        return None, None
    try:
        redis = _get_redis()
        # Redis is not ExecutorPool-wrapped: bound the await (AGENTS.md).
        cached = await asyncio.wait_for(redis.get(session_key), timeout=2.0) if redis else None
        if cached and cached.get("agent_id"):
            cached_uuid, _ = await _decode_stored_identity(
                cached["agent_id"], cached.get("display_agent_id")
            )
            return cached_uuid, cached.get("bind_ip_ua")
    except Exception as e:
        logger.debug("[STABLE_SESSION] redis binding read failed (%s)", type(e).__name__)
    return None, None


class _KeyedBindFingerprintLookupError(RuntimeError):
    """Raised when PostgreSQL bind-fingerprint lookup fails on a keyed session."""


async def _keyed_bind_fingerprint(session_key: str, agent_uuid: str) -> Optional[str]:
    """The fingerprint recorded when this keyed id was bound to ``agent_uuid``.

    When ``session_mirror_apply_enabled()`` is True (default), checks PG
    ``core.session_bindings`` FIRST and falls back to Redis only on a clean PG
    miss when ``is_redis_enabled()`` is True (never on PG error/timeout).
    A PG lookup exception raises ``_KeyedBindFingerprintLookupError`` so strict
    fingerprint guards fail closed instead of treating an outage as an absent
    fingerprint.
    When rollback ``UNITARES_SESSION_MIRROR_APPLY=0`` is set, preserves legacy
    Redis-first lookup (gated on ``is_redis_enabled()``).
    """
    if _pg_session_primary_enabled():
        try:
            get_binding_fn = getattr(get_db(), "get_session_binding", None)
            if callable(get_binding_fn):
                binding_res = get_binding_fn(session_key)
                binding = (
                    await asyncio.wait_for(binding_res, timeout=_PG_READ_TIMEOUT)
                    if inspect.isawaitable(binding_res)
                    else binding_res
                )
                if isinstance(binding, dict) and str(binding.get("agent_uuid")) == agent_uuid:
                    pg_fp = binding.get("bind_ip_ua")
                    if pg_fp:
                        return pg_fp
        except Exception as e:
            logger.warning(f"[STABLE_SESSION] PG binding fingerprint read failed: {e}")
            raise _KeyedBindFingerprintLookupError(str(e)) from e
        if _redis_enabled():
            bound_uuid, bound_fp = await _keyed_redis_binding(session_key)
            if bound_uuid == agent_uuid and bound_fp:
                return bound_fp
        return None

    if _redis_enabled():
        bound_uuid, bound_fp = await _keyed_redis_binding(session_key)
        if bound_uuid == agent_uuid and bound_fp:
            return bound_fp
    try:
        get_binding_fn = getattr(get_db(), "get_session_binding", None)
        if callable(get_binding_fn):
            binding_res = get_binding_fn(session_key)
            binding = (
                await asyncio.wait_for(binding_res, timeout=_PG_READ_TIMEOUT)
                if inspect.isawaitable(binding_res)
                else binding_res
            )
            if isinstance(binding, dict) and str(binding.get("agent_uuid")) == agent_uuid:
                return binding.get("bind_ip_ua")
    except Exception as e:
        logger.warning(f"[STABLE_SESSION] binding fingerprint read failed: {e}")
        raise _KeyedBindFingerprintLookupError(str(e)) from e
    return None


from .session import (
    attach_oauth_bind_ip_ua,
    maybe_refresh_oauth_bind_ip_ua,
    oauth_bare_key_disallowed,
)


def _parse_utc_timestamp(value: Any) -> Optional[datetime]:
    """Normalize a datetime or ISO-8601 string to timezone-aware UTC, or None."""
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            return parsed.astimezone(timezone.utc) if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
        except Exception:
            return None
    return None


def _select_freshest_oauth_bind_fp(
    session_fp: Optional[str],
    session_ts: Any,
    mirror_fp: Optional[str],
    mirror_ts: Any,
) -> Optional[str]:
    """Pick the fresher durable OAuth bind fingerprint between
    ``core.sessions.client_info`` and the ``core.session_bindings`` mirror."""
    if not session_fp:
        return mirror_fp
    if not mirror_fp or mirror_fp == session_fp:
        return session_fp
    s_dt = _parse_utc_timestamp(session_ts)
    m_dt = _parse_utc_timestamp(mirror_ts)
    if m_dt is not None and s_dt is not None:
        return mirror_fp if m_dt > s_dt else session_fp
    if m_dt is not None and s_dt is None:
        return mirror_fp
    return session_fp


def _pg_session_is_resumable(session: Any) -> bool:
    """True iff a PostgreSQL SessionRecord is active and not expired."""
    if not session or not getattr(session, "agent_id", None):
        return False
    if getattr(session, "is_active", True) is False:
        return False
    expires_at = getattr(session, "expires_at", None)
    if isinstance(expires_at, datetime):
        now = (
            datetime.now(expires_at.tzinfo)
            if getattr(expires_at, "tzinfo", None) is not None
            else datetime.now()
        )
        if expires_at <= now:
            return False
    return True


async def _fingerprint_hijack_check(
    session_key: str,
    bound_bind_ip_ua: Optional[str],
    agent_uuid: str,
    *,
    path_label: str = "path1_session_id",
    source_label: str = "path1_fingerprint_mismatch",
) -> bool:
    """Shared fingerprint hijack check for PATH 1 (Redis) and PATH 2 (PG mirror).

    Compares the binding-time fingerprint (``bound_bind_ip_ua``) against the
    current request's ip_ua_fingerprint and, on a violation, fires the
    ``identity_hijack_suspected`` broadcast. Returns True **iff strict mode says
    the caller should fall through to a fresh session** — the helper does NOT
    mutate caller state (B1: it cannot set the caller's ``resume``; the caller
    applies ``resume = False`` on a True return).

    Mode resolution (unchanged from the inline PATH 1 logic): the global
    ``session_fingerprint_check_mode()`` and, for ``agent-``-prefix keys, the
    stricter-of ``prefix_bind_fingerprint_mode()`` (#802). Under the per-path
    (prefix) mode an absent binding-time OR current fingerprint is itself
    non-authorizing; the global check never penalizes a missing fingerprint
    (legacy-cache backward-compat contract).

    Extracted so PATH 2 can run the identical check on the PG-mirror binding's
    bind_ip_ua. Redis-retirement Phase 1A — docs/proposals/archive/redis-retirement-phase-1-plan.md.
    """
    from config.governance_config import (
        session_fingerprint_check_mode,
        prefix_bind_fingerprint_mode,
    )
    # A keyed agent-{uuid12}-{tag} id is not UUID-derivable, so it is exempt;
    # every other agent- key keeps the stricter per-path mode.
    from .stable_session import classify as _csid_kind
    from .stable_session import same_host_ua_shift as _same_host_ua_shift
    from .stable_session import same_ua_hash as _same_ua_hash
    from .stable_session import verifies_for as _verifies_for
    _kind = _csid_kind(session_key)
    _is_keyed = _kind == "keyed"
    _is_verified_keyed = _is_keyed and _verifies_for(session_key, agent_uuid)
    _is_prefix_key = session_key.startswith("agent-") and not _is_keyed
    _global_fp_mode = session_fingerprint_check_mode()
    _prefix_fp_mode = prefix_bind_fingerprint_mode() if _is_prefix_key else "off"
    _FP_RANK = {"off": 0, "log": 1, "strict": 2}
    _fp_mode = _global_fp_mode
    if _FP_RANK.get(_prefix_fp_mode, 0) > _FP_RANK.get(_global_fp_mode, 0):
        _fp_mode = _prefix_fp_mode
    _prefix_active = _is_prefix_key and _prefix_fp_mode != "off"

    if _fp_mode == "off":
        return False

    cached_bind_fp = bound_bind_ip_ua
    try:
        from ..context import get_session_signals
        _sig = get_session_signals()
        current_fp = getattr(_sig, "ip_ua_fingerprint", None) if _sig else None
    except Exception:
        current_fp = None

    _violation = None
    if cached_bind_fp and current_fp and current_fp != cached_bind_fp:
        # In log mode, companion processes on loopback (e.g. an IDE/CLI MCP
        # client and a plugin hook script over urllib) legitimately share a
        # cryptographically verified keyed session with different User-Agent
        # strings. Strict mode keeps the full fingerprint guard so a headerless
        # loopback forwarder (SSH tunnel / socat) cannot bypass strict enforcement.
        if not (
            _is_verified_keyed
            and _fp_mode == "log"
            and _same_host_ua_shift(cached_bind_fp, current_fp)
        ):
            _violation = "fingerprint_mismatch"
    elif _prefix_active and not cached_bind_fp:
        _violation = "no_bind_fingerprint"
    elif _prefix_active and not current_fp:
        _violation = "no_current_fingerprint"

    if not _violation:
        return False

    # session_key and fingerprint prefixes ride the structured broadcast event,
    # not this clear-text warning (DB-sourced fields from session/binding rows
    # trip CodeQL py/clear-text-logging-sensitive-data); agent_uuid already
    # identifies the subject.
    logger.warning(
        "[PATH1_FINGERPRINT_MISMATCH] reason=%s "
        "— suspected hijack of agent=%s... (mode=%s)",
        _violation,
        agent_uuid[:8],
        _fp_mode,
    )
    try:
        from .handlers import _broadcaster
        _b = _broadcaster()
        if _b is not None:
            await _b.broadcast_event(
                event_type="identity_hijack_suspected",
                agent_id=agent_uuid,
                payload={
                    "path": path_label,
                    "mode": _fp_mode,
                    "source": source_label,
                    "reason": _violation,
                    "prefix_scoped": _prefix_active,
                    "session_key_prefix": session_key[:20],
                    "bind_fp_prefix": (cached_bind_fp or "")[:8],
                    "current_fp_prefix": (current_fp or "")[:8],
                },
            )
    except Exception as _be:
        logger.warning(f"[PATH1_FINGERPRINT_MISMATCH] broadcast failed: {_be}")

    if (
        _is_verified_keyed
        and path_label == "keyed_session"
        and _fp_mode == "log"
        and _violation == "fingerprint_mismatch"
        and _same_ua_hash(cached_bind_fp, current_fp)
    ):
        # A route change (e.g. loopback -> Tailscale) on a cryptographically
        # verified keyed_session with the same User-Agent hash in log mode has
        # just emitted identity_hijack_suspected once above. Re-record the bind
        # fingerprint (in-memory, Redis, and PG) so sliding TTL on the session
        # does not re-fire the same mismatch on every subsequent heartbeat.
        # Requiring path_label == "keyed_session", verifies_for, and matching
        # ua_hash prevents unverified keys or foreign clients with a different
        # User-Agent from overwriting the stored baseline.
        from .persistence import schedule_attested_bind_fingerprint_refresh
        schedule_attested_bind_fingerprint_refresh(session_key, agent_uuid)

    if (
        session_key.startswith("oauth:")
        and _violation == "fingerprint_mismatch"
        and cached_bind_fp
        and current_fp
        and not _same_ua_hash(cached_bind_fp, current_fp)
    ):
        # Cross-User-Agent mismatch on a shared OAuth client (e.g. Claude.ai vs
        # Grok authenticating through one legacy static client) fails closed
        # even in log mode whenever a stored bind fingerprint is available
        # (Redis hit, core.sessions.client_info, or PG session_binding mirror);
        # same-UA cloud egress IP rotation still follows _fp_mode in non-strict
        # deployments.
        return True

    return _fp_mode == "strict"


# =============================================================================
# PRE-MINT RECOVERY (fingerprint anchor / onboard pin)
# =============================================================================


async def _adopt_recovered_identity(
    agent_uuid: str,
    session_key: str,
    *,
    recovery_via: str,
    client_session_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Verify a recovery candidate and rebind the current session to it.

    A candidate is adopted only when it is a real, live, non-substrate-gated
    agent. Every rejection returns None so the caller falls to the next rung
    (and ultimately to an honest mint) rather than binding writes to a UUID
    that cannot be resolved later.

    The rebind mirrors PATH 2.8's token-rebind: refresh the Redis binding and
    (best-effort) the PG session row, so the NEXT call resolves through the
    ordinary PATH 1/2 resume instead of arriving here again.
    """
    if not agent_uuid or not isinstance(agent_uuid, str):
        return None
    if len(agent_uuid) != 36 or agent_uuid.count("-") != 4:
        return None

    try:
        if not await _agent_exists_in_postgres(agent_uuid):
            logger.debug(
                "[IDENTITY_RECOVERY] candidate %s... via %s not in PG — skipping",
                agent_uuid[:8], recovery_via,
            )
            return None
        status = await _get_agent_status(agent_uuid)
        if status != "active":
            logger.info(
                "[IDENTITY_RECOVERY] candidate %s... via %s is %s, not resumable",
                agent_uuid[:8], recovery_via, status,
            )
            return None
    except Exception as e:
        logger.warning(f"[IDENTITY_RECOVERY] candidate verification failed: {e}")
        return None

    # Same substrate-over-HTTP gate PATH 1 / PATH 2 / PATH 2.75 apply (#802).
    # This rung resolves from a copyable transport fingerprint, so it must not
    # become the one path that hands out a substrate resident's UUID over HTTP.
    if await _substrate_http_reject(agent_uuid, source=f"premint_{recovery_via}") is not None:
        return None

    try:
        agent_id = await _get_agent_id_from_metadata(agent_uuid) or agent_uuid
        label = await _get_agent_label(agent_uuid)
    except Exception:
        agent_id, label = agent_uuid, None

    # Rebind so subsequent calls resume normally. Not a mint site — this is a
    # corrective write from a verified source, so mint_guard stays False
    # (same posture as PATH 2 warm-back and PATH 2.8 token rebind).
    # Under strict identity, never attach a recovered identity to bare
    # oauth:<client_id>; bind the agent's own stable key instead.
    from .shared import make_client_session_id
    _rebind_key = (
        make_client_session_id(agent_uuid)
        if oauth_bare_key_disallowed(session_key)
        else session_key
    )
    try:
        await _cache_session(_rebind_key, agent_uuid, display_agent_id=agent_id)
    except Exception as e:
        logger.debug(f"[IDENTITY_RECOVERY] Redis rebind failed (non-fatal): {e}")
    try:
        db = get_db()
        identity = await db.get_identity(agent_uuid)
        if identity:
            _rebind_info = attach_oauth_bind_ip_ua(
                _rebind_key,
                {
                    "agent_uuid": agent_uuid,
                    "rebound_from_recovery": recovery_via,
                },
            )
            _rebind_created = await db.create_session(
                session_id=_rebind_key,
                identity_id=identity.identity_id,
                expires_at=datetime.now() + timedelta(hours=GovernanceConfig.SESSION_TTL_HOURS),
                client_type="mcp",
                client_info=_rebind_info,
            )
            if not _rebind_created:
                await maybe_refresh_oauth_bind_ip_ua(
                    db, _rebind_key, identity.identity_id, _rebind_info
                )
    except Exception as e:
        logger.debug(f"[IDENTITY_RECOVERY] PG session rebind failed (non-fatal): {e}")

    logger.info(
        "[IDENTITY_RECOVERY] Recovered %s... via %s instead of minting a fresh "
        "UUID (session key rotated; identity did not)",
        agent_uuid[:8], recovery_via,
    )
    return {
        "agent_id": agent_id,
        "public_agent_id": agent_id,
        "agent_uuid": agent_uuid,
        "display_name": label,
        "label": label,
        "created": False,
        "persisted": True,
        "core_agent_row_status": "active",
        "source": f"fingerprint_recovery:{recovery_via}",
        "identity_resolution_outcome": "resumed",
        "recovered_via": recovery_via,
        "recovered_client_session_id": client_session_id,
    }


async def recover_identity_before_mint(
    session_key: str,
    *,
    signals: Any = None,
    client_hint: Optional[str] = None,
    model_type: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Last stop before `uuid.uuid4()`: resume rather than fragment.

    `session_key` stability depends on `client_session_id` being threaded on
    every call. When it is not, derivation falls to the pin (step 7) and then
    to the bare IP:UA fingerprint — so an expired pin, a transport restart, or
    a co-residency reshuffle rotates the key, PATH 1/2 miss, and dispatch used
    to mint a phantom UUID with `success: true` (2026-07-01 incident, outcome
    524032fd). The identity did not change; only the key did.

    This ladder consults the two fingerprint-anchored records that survive a
    key rotation, strongest proof first:

      1. the live onboard pin's ``agent_uuid`` — written by an explicit
         onboard, so it is a declared identity, not an inferred one;
      2. the identity anchor — written only after a genuine resume, with a
         TTL that deliberately outlives the pin's.

    Returns an adopted, resumed-shaped identity result, or None when nothing
    recoverable exists (in which case minting is the honest answer).

    Callers MUST NOT invoke this when a hijack guard rejected the resume: a
    refused resume is not a missing one, and recovering there would re-open the
    #1319 hole from the other side.
    """
    from .session import (
        _extract_base_fingerprint,
        _build_pin_fingerprint_candidates,
        identity_anchor_recovery_enabled,
        lookup_identity_anchor,
        lookup_onboard_pin_record,
    )

    if not identity_anchor_recovery_enabled():
        return None

    fingerprint = getattr(signals, "ip_ua_fingerprint", None) if signals else None
    if not fingerprint:
        return None
    base_fp = _extract_base_fingerprint(fingerprint)
    if not base_fp:
        return None

    hint = client_hint or (getattr(signals, "client_hint", None) if signals else None)
    candidates = _build_pin_fingerprint_candidates(
        base_fp,
        client_hint=hint,
        model_type=model_type,
        user_agent=getattr(signals, "user_agent", None) if signals else None,
        # Same scoping discipline as pin lookup: with scope signals present,
        # do NOT fall back to the unscoped key — that is the cross-model bleed.
        include_unscoped_fallback=not bool(hint or model_type),
    )
    if not candidates:
        return None

    # Rung 1 — the live onboard pin. `lookup_onboard_pin` (step 7) already
    # consumed its client_session_id; what we want here is the UUID it pinned,
    # which stays valid even when that session id's row has expired.
    for candidate in candidates:
        try:
            record = await lookup_onboard_pin_record(candidate)
        except Exception:
            record = None
        if not record:
            continue
        adopted = await _adopt_recovered_identity(
            record.get("agent_uuid"),
            session_key,
            recovery_via="onboard_pin",
            client_session_id=record.get("client_session_id"),
        )
        if adopted:
            return adopted

    # Rung 2 — the identity anchor (outlives the pin).
    for candidate in candidates:
        try:
            record = await lookup_identity_anchor(candidate)
        except Exception:
            record = None
        if not record:
            continue
        adopted = await _adopt_recovered_identity(
            record.get("agent_uuid"),
            session_key,
            recovery_via="identity_anchor",
            client_session_id=record.get("client_session_id"),
        )
        if adopted:
            return adopted

    logger.info(
        "[IDENTITY_RECOVERY] no recoverable identity for this fingerprint "
        "(%d candidate scopes probed) — mint is the honest answer",
        len(candidates),
    )
    return None


def _validate_session_key(session_key: str) -> str:
    """Validate and sanitize a session key (pure string transform).

    SECURITY (Feb 2026): session keys should be a reasonable length and
    contain only safe characters, so an injection payload cannot ride in on
    the key. Truncation and sanitization each emit a [SECURITY] warning.

    Extracted verbatim from resolve_session_identity (2026-09-08). The
    empty-key ValueError deliberately stays in the caller: it is an argument
    contract, not a sanitization step.
    """
    MAX_SESSION_KEY_LENGTH = 256
    if len(session_key) > MAX_SESSION_KEY_LENGTH:
        logger.warning(f"[SECURITY] Session key too long ({len(session_key)} chars), truncating")
        session_key = session_key[:MAX_SESSION_KEY_LENGTH]

    # Sanitize: Replace potentially dangerous characters
    # Allow: alphanumeric, dash, underscore, colon, dot, at-sign (for email-like IDs)
    if not re.match(r'^[\w\-.:@]+$', session_key):
        # Contains characters outside allowed set - sanitize
        original = session_key
        session_key = re.sub(r'[^\w\-.:@]', '_', session_key)
        logger.warning(
            "[SECURITY] Session key sanitized (input_length=%s, output_length=%s)",
            len(original),
            len(session_key),
        )
    return session_key


def _stamp_verified_token_proof(token_agent_uuid: str) -> None:
    """Upgrade request provenance when a verified continuity token matches the
    resolved agent UUID (whether via keyed/PATH 1/PATH 2 hit or PATH 2.8
    token_rebind).

    When ``derive_session_key`` flagged ``continuity_token_invalid`` (e.g.
    model-family mismatch or expired token under ``log`` mode) and fell through
    to another source, preserve that fallback ``session_resolution_source`` so
    ``apply_identity_warnings`` (#1351) still names the real fallback instead
    of contradicting itself ("failed verification … succeeded via
    'continuity_token' instead"). ``verified_token_proof_uuid`` +
    ``caller_asserted`` still satisfy ``is_unproven_for_centralized_gate``.
    """
    try:
        from ..context import (
            get_continuity_token_invalid,
            set_credential_proof_uuid,
            set_session_proof_origin,
            set_session_resolution_source,
            set_verified_token_proof_uuid,
        )
        set_credential_proof_uuid(token_agent_uuid)
        set_verified_token_proof_uuid(token_agent_uuid)
        set_session_proof_origin("caller_asserted")
        if not get_continuity_token_invalid():
            set_session_resolution_source("continuity_token")
    except Exception:
        pass


async def _refresh_session_ttl(
    session_key: str,
    *,
    expected_agent_uuid: Optional[str] = None,
) -> bool:
    """SLIDING TTL: refresh PostgreSQL binding expiry (and optional Redis expiry)
    on every session hit.

    When ``expected_agent_uuid`` is provided under PostgreSQL-primary mode, the
    PostgreSQL TTL refresh is fenced to rows still owned by that UUID so a
    deferred renewal after a concurrent rebind or unbind cannot prolong or
    resurrect a superseded binding, and optional Redis expiry is skipped when
    PostgreSQL reports the binding no longer belongs to that owner.

    Best-effort side effect. Swallows errors so a transient refresh failure
    never turns a successful resume into a failure. Zero Redis calls when
    Redis is disabled.
    """
    pg_primary = _pg_session_primary_enabled()
    pg_refreshed: Optional[bool] = None
    if pg_primary:
        try:
            from src.cache.session_cache import fn_accepts_kwarg

            db = get_db()
            refresh_pg = getattr(db, "refresh_session_binding_ttl", None)
            if callable(refresh_pg):
                if expected_agent_uuid is not None and fn_accepts_kwarg(
                    refresh_pg, "expected_agent_uuid"
                ):
                    ref_res = refresh_pg(
                        session_key, expected_agent_uuid=expected_agent_uuid
                    )
                else:
                    ref_res = refresh_pg(session_key)
                if inspect.isawaitable(ref_res):
                    pg_refreshed = bool(
                        await asyncio.wait_for(
                            ref_res,
                            timeout=_PG_READ_TIMEOUT,
                        )
                    )
                elif isinstance(ref_res, bool):
                    pg_refreshed = ref_res
        except Exception:
            pg_refreshed = None
    if _redis_enabled():
        if not (pg_primary and expected_agent_uuid is not None and pg_refreshed is False):
            try:
                from src.cache.redis_client import get_redis

                raw_redis = await asyncio.wait_for(get_redis(), timeout=1.0)
                if raw_redis:
                    await asyncio.wait_for(
                        raw_redis.expire(f"session:{session_key}", GovernanceConfig.SESSION_TTL_SECONDS),
                        timeout=1.0,
                    )
            except Exception:
                pass
    return bool(pg_refreshed)


async def refresh_resolved_session_activity(
    session_key: str,
    *,
    agent_uuid: str,
    display_agent_id: Optional[str] = None,
    from_postgres: bool = False,
    trajectory_required: bool = False,
) -> None:
    """Apply deferred resolver-level Redis/PG renewal once an exempt call is admitted.

    Used when ``resolve_session_identity(..., refresh_activity=False)`` ran
    ahead of the resident-exemption check so refused calls never prolong
    inferred sessions while admitted exempt residents keep full sliding TTLs
    and guarded fallback promotions without overwriting a newer authoritative
    binding or resurrecting an unbound/tombstoned session.
    """
    from .session import oauth_bare_key_disallowed

    candidate = _deferred_session_renewal_ctx.get()
    _deferred_session_renewal_ctx.set(None)

    if oauth_bare_key_disallowed(session_key):
        return

    if (
        not isinstance(candidate, dict)
        or candidate.get("session_key") != session_key
        or candidate.get("agent_uuid") != agent_uuid
    ):
        candidate = None

    mode = candidate.get("mode") if candidate is not None else None

    if mode == "noop":
        return

    if mode == "heal_failed_rebind":
        try:
            from src.cache.session_cache import (
                get_in_memory_fallback,
                reconcile_pg_binding_with_fallback,
            )

            live_fb = get_in_memory_fallback(session_key)
            orig_pg_binding = candidate.get("pg_binding") if candidate else None
            if (
                isinstance(live_fb, dict)
                and live_fb.get("pg_write_failed")
                and live_fb.get("agent_id")
                and isinstance(orig_pg_binding, dict)
            ):
                fb_uuid, _ = await _decode_stored_identity(
                    live_fb["agent_id"], live_fb.get("display_agent_id")
                )
                if fb_uuid == agent_uuid:
                    _, healed_source = await reconcile_pg_binding_with_fallback(
                        session_key,
                        orig_pg_binding,
                        heal=True,
                    )
                    if healed_source == "postgres":
                        await _refresh_session_ttl(
                            session_key, expected_agent_uuid=agent_uuid
                        )
        except Exception:
            pass
        return

    if mode == "ttl_only":
        try:
            await _refresh_session_ttl(session_key, expected_agent_uuid=agent_uuid)
        except Exception:
            pass
        return

    if mode == "promote_memory_fallback" or (mode is None and not from_postgres):
        live_fb: Optional[Dict[str, Any]] = None
        try:
            from src.cache.session_cache import (
                clear_in_memory_fallback,
                clear_observed_pg_binding,
                get_in_memory_fallback,
            )

            live_fb = get_in_memory_fallback(session_key)
        except Exception:
            live_fb = None

        matched_fb = False
        if live_fb and live_fb.get("agent_id"):
            try:
                fb_uuid, _ = await _decode_stored_identity(
                    live_fb["agent_id"], live_fb.get("display_agent_id")
                )
                matched_fb = fb_uuid == agent_uuid
            except Exception:
                matched_fb = False

        if mode == "promote_memory_fallback":
            if not matched_fb or live_fb is None:
                return
            try:
                promoted_mem = await asyncio.wait_for(
                    _shadow_mirror_session_binding(
                        session_key,
                        agent_uuid,
                        display_agent_id=(
                            (candidate.get("display_agent_id") if candidate else None)
                            or live_fb.get("display_agent_id")
                            or display_agent_id
                        ),
                        spawn_reason=(
                            (candidate.get("spawn_reason") if candidate else None)
                            or live_fb.get("spawn_reason")
                        ),
                        bind_ip_ua=(
                            (candidate.get("bind_ip_ua") if candidate else None)
                            or live_fb.get("bind_ip_ua")
                        ),
                        trajectory_required=bool(
                            (candidate.get("trajectory_required") if candidate else False)
                            or live_fb.get("trajectory_required", False)
                            or trajectory_required
                        ),
                        mint_guard=True,
                        respect_tombstone=True,
                        agent_label=(
                            (candidate.get("agent_label") if candidate else None)
                            or live_fb.get("label")
                            or live_fb.get("agent_label")
                        ),
                    ),
                    timeout=_PG_READ_TIMEOUT,
                )
                if promoted_mem in ("inserted", "updated"):
                    clear_in_memory_fallback(session_key)
                elif promoted_mem == "blocked":
                    if not live_fb.get("pg_write_failed"):
                        clear_in_memory_fallback(session_key)
                    clear_observed_pg_binding(session_key)
            except Exception:
                pass
            return

        if matched_fb and live_fb is not None and not live_fb.get("pg_write_failed"):
            try:
                promoted_mem = await asyncio.wait_for(
                    _shadow_mirror_session_binding(
                        session_key,
                        agent_uuid,
                        display_agent_id=live_fb.get("display_agent_id") or display_agent_id,
                        spawn_reason=live_fb.get("spawn_reason"),
                        bind_ip_ua=live_fb.get("bind_ip_ua"),
                        trajectory_required=bool(
                            live_fb.get("trajectory_required", False) or trajectory_required
                        ),
                        mint_guard=True,
                        respect_tombstone=True,
                        agent_label=live_fb.get("label") or live_fb.get("agent_label"),
                    ),
                    timeout=_PG_READ_TIMEOUT,
                )
                if promoted_mem in ("inserted", "updated"):
                    clear_in_memory_fallback(session_key)
                elif promoted_mem == "blocked":
                    clear_in_memory_fallback(session_key)
                    clear_observed_pg_binding(session_key)
            except Exception:
                pass
            return

        try:
            await _refresh_session_ttl(session_key, expected_agent_uuid=agent_uuid)
        except Exception:
            pass
        return

    if mode == "promote_redis":
        try:
            from src.cache.session_cache import (
                clear_in_memory_fallback,
                clear_observed_pg_binding,
                get_in_memory_fallback,
            )

            promoted_redis = await asyncio.wait_for(
                _shadow_mirror_session_binding(
                    session_key,
                    agent_uuid,
                    display_agent_id=(
                        (candidate.get("display_agent_id") if candidate else None)
                        or display_agent_id
                    ),
                    spawn_reason=candidate.get("spawn_reason") if candidate else None,
                    bind_ip_ua=candidate.get("bind_ip_ua") if candidate else None,
                    trajectory_required=bool(
                        (candidate.get("trajectory_required") if candidate else False)
                        or trajectory_required
                    ),
                    mint_guard=True,
                    respect_tombstone=True,
                    agent_label=candidate.get("agent_label") if candidate else None,
                ),
                timeout=_PG_READ_TIMEOUT,
            )
            if promoted_redis == "blocked":
                cur_fb = get_in_memory_fallback(session_key)
                if not (isinstance(cur_fb, dict) and cur_fb.get("pg_write_failed")):
                    clear_in_memory_fallback(session_key)
                clear_observed_pg_binding(session_key)
                return
            if promoted_redis in ("inserted", "updated"):
                clear_in_memory_fallback(session_key)
            await _refresh_session_ttl(session_key, expected_agent_uuid=agent_uuid)
        except Exception:
            pass
        return

    # mode == "promote_core_sessions" or direct fallback with from_postgres=True:
    # preserve guarded promotion semantics so deferred renewal can never
    # overwrite a newer authoritative owner or resurrect an unbind tombstone.
    cache_outcome: Optional[str] = None
    try:
        cache_kwargs: Dict[str, Any] = {
            "display_agent_id": (
                (candidate.get("display_agent_id") if candidate else None)
                or display_agent_id
            ),
            "trajectory_required": bool(
                (candidate.get("trajectory_required") if candidate else False)
                or trajectory_required
            ),
            "mint_guard": True,
            "respect_tombstone": True,
        }
        cand_label = candidate.get("label") if candidate else None
        if cand_label is not None:
            cache_kwargs["label"] = cand_label
        cache_outcome = await _cache_session(
            session_key,
            agent_uuid,
            **cache_kwargs,
        )
    except Exception:
        pass
    if cache_outcome == "blocked":
        return
    try:
        db = get_db()
        if hasattr(db, "init"):
            init_res = db.init()
            if inspect.isawaitable(init_res):
                await asyncio.wait_for(init_res, timeout=_PG_READ_TIMEOUT)
        await asyncio.wait_for(
            db.update_session_activity(session_key),
            timeout=_PG_READ_TIMEOUT,
        )
    except Exception:
        pass


async def _decode_stored_identity(
    stored_id: str, display_agent_id: Optional[str] = None
) -> tuple[str, str]:
    """Decode a stored session identity into (agent_uuid, agent_id).

    Two storage formats exist. A 36-character, 4-dash value is the correct
    post-v2.5.2 UUID form; the human-readable agent_id then comes from the
    caller's cached display_agent_id when it has one (v2.5.2+), else from a
    metadata lookup, else falls back to the UUID itself. Anything else is the
    legacy model+date format, where the single value serves as both —
    v1 identity deleted Feb 2026, so no new entries arrive in that format.

    Shared by PATH 1 (Redis cache; passes display_agent_id) and PATH 2 (PG
    session row; has none). Extracted from resolve_session_identity
    2026-09-08 — the metadata lookup stays short-circuited behind a present
    display_agent_id, exactly as before.
    """
    is_uuid = len(stored_id) == 36 and stored_id.count("-") == 4

    if is_uuid:
        agent_uuid = stored_id
        agent_id = display_agent_id or (
            await _get_agent_id_from_metadata(agent_uuid) or agent_uuid
        )
    else:
        agent_uuid = agent_id = stored_id

    return agent_uuid, agent_id


def _resumed_identity_result(
    *,
    agent_id,
    agent_uuid,
    label,
    persisted: bool,
    is_archived,
    agent_status,
    source: str,
    traj_result: dict,
    session_key: Optional[str] = None,
) -> Dict[str, Any]:
    """Build the resumed-identity result shared by PATH 1 and PATH 2.

    Both paths returned the same 13 keys in the same order and differed only
    in `persisted` (PATH 1 has to look it up, PATH 2 found the row in PG so
    it is True by construction) and `source`. Extracted 2026-09-08.

    Deliberately NOT shared with the token-rebind result or
    _adopt_recovered_identity's: those omit `archived` and the trajectory_*
    keys, and folding them in here would hand their callers keys they do not
    see today.
    """
    # A stored binding for the session key resolved to this agent; if the key
    # came from the caller (caller_asserted), that proves ownership for
    # credential issuance (credential_issuance.py).
    try:
        from .credential_issuance import note_session_proof
        note_session_proof(agent_uuid, session_key)
    except Exception:
        pass
    return {

        "agent_id": agent_id,   # Human-readable (model+date). UUID for lookup is agent_uuid.
        "public_agent_id": agent_id,

        "agent_uuid": agent_uuid,

        "display_name": label,

        "label": label,  # backward compat

        "created": False,

        "persisted": persisted,

        "archived": is_archived,
        "core_agent_row_status": agent_status,

        "source": source,
        "identity_resolution_outcome": "resumed",

        "trajectory_verified": traj_result.get("verified"),
        "trajectory_checked": bool(traj_result.get("checked", False)),

        "trajectory_warning": traj_result.get("warning"),

    }


def _armed_rebind_conflict_response(
    *,
    session_key: str,
    candidate_agent_uuid: str,
    resume: bool,
    force_new: bool,
    token_agent_uuid: Optional[str],
    client_hint: Optional[str],
    model_type: Optional[str],
    path_label: str,
) -> Optional[Dict[str, Any]]:
    """Fail closed if a fallback resolution path (keyed PATH 3, PATH 2
    ``core.sessions``, or optional Redis read-through) proposes a different
    UUID than an armed in-process ``pg_write_failed=True`` rebind.

    Prevents a missing ``core.session_bindings`` row from letting a stale
    ``core.sessions`` / Redis / keyed fallback silently revert to old owner A
    and overwrite/clear owner B's pending rebind recovery state. Fails closed
    once (evicting the un-healable fallback so a retry can resolve cleanly
    instead of locking out the session for ``SESSION_TTL_SECONDS``). When the
    candidate UUID matches the armed fallback (or an explicit continuity token
    proves the candidate owner), returns ``None`` so resolution and PG heal
    proceed normally.
    """
    if not session_key or session_key.startswith("oauth:"):
        return None
    if token_agent_uuid and token_agent_uuid == candidate_agent_uuid:
        return None
    try:
        from src.cache.session_cache import (
            clear_in_memory_fallback,
            get_in_memory_fallback,
        )
        mem = get_in_memory_fallback(session_key)
    except Exception:
        return None
    if not isinstance(mem, dict) or not mem.get("pg_write_failed"):
        return None
    fb_uuid = str(mem.get("agent_id") or "")
    if not fb_uuid or fb_uuid == candidate_agent_uuid:
        return None
    logger.warning(
        "[REBIND_RECOVERY_CONFLICT] %s proposed agent=%s... while armed "
        "pg_write_failed fallback holds %s... — refusing fallback resume and "
        "evicting un-healable fallback",
        path_label,
        candidate_agent_uuid[:8],
        fb_uuid[:8],
    )
    clear_in_memory_fallback(session_key)
    _audit_session_resolve_miss(
        session_key=session_key,
        reason="pg_lookup_exception",
        resume=resume,
        force_new=force_new,
        token_agent_uuid=token_agent_uuid,
        client_hint=client_hint,
        model_type=model_type,
    )
    return {
        "resume_failed": True,
        "error": "session_resolve_miss",
        "session_key": session_key,
        "reason": "pg_lookup_exception",
        "message": (
            f"Session binding reconciliation failed for "
            f"session_key={session_key[:20]}... due to an unresolved prior "
            f"rebind write failure. Retry or re-present continuity_token."
        ),
    }


def _promotion_blocked_response(
    *,
    session_key: str,
    resume: bool,
    force_new: bool,
    token_agent_uuid: Optional[str],
    client_hint: Optional[str],
    model_type: Optional[str],
    path_label: str,
) -> Dict[str, Any]:
    """Fail closed when ``mint_guard=True`` promotion from Redis read-through
    or in-memory fallback returns ``"blocked"`` (another worker atomically
    committed a different live owner in PostgreSQL between initial miss and
    promotion). Clears any stale non-``pg_write_failed`` fallback entry and
    observed PG coordinates so the client retries against authoritative PG.
    """
    try:
        from src.cache.session_cache import (
            clear_in_memory_fallback,
            clear_observed_pg_binding,
            get_in_memory_fallback,
        )
        cur_fb = get_in_memory_fallback(session_key)
        if not (isinstance(cur_fb, dict) and cur_fb.get("pg_write_failed")):
            clear_in_memory_fallback(session_key)
        clear_observed_pg_binding(session_key)
    except Exception:
        pass
    logger.warning(
        "[FALLBACK_PROMOTE_BLOCKED] %s promotion returned blocked — PostgreSQL "
        "holds a different live owner; refusing stale fallback resume",
        path_label,
    )
    _audit_session_resolve_miss(
        session_key=session_key,
        reason="pg_lookup_exception",
        resume=resume,
        force_new=force_new,
        token_agent_uuid=token_agent_uuid,
        client_hint=client_hint,
        model_type=model_type,
    )
    return {
        "resume_failed": True,
        "error": "session_resolve_miss",
        "session_key": session_key,
        "reason": "pg_lookup_exception",
        "message": (
            "Session binding changed concurrently in PostgreSQL during fallback "
            "promotion. Retry the call to resolve against the authoritative binding."
        ),
    }


async def resolve_session_identity(

    session_key: str,

    persist: bool = False,

    model_type: Optional[str] = None,

    client_hint: Optional[str] = None,

    force_new: bool = False,

    trajectory_signature: Optional[dict] = None,

    resume: bool = False,

    token_agent_uuid: Optional[str] = None,

    parent_agent_id: Optional[str] = None,

    spawn_reason: Optional[str] = None,

    thread_id: Optional[str] = None,

    thread_position: Optional[int] = None,

    onboard_origin: Optional[OnboardOrigin] = None,

    onboard_origin_basis: Optional[OnboardOriginBasis] = None,

    refresh_activity: bool = True,

) -> Dict[str, Any]:

    """

    Resolve session to agent identity. Optionally creates new agent in PostgreSQL.



    This is the ONLY identity resolution function. All tools use this.



    Args:

        session_key: The session identifier (from SSE connection or stdio PID)

        persist: If True, create agent in PostgreSQL. If False (default),

                 return UUID without persisting (lazy creation).

        model_type: Model identifier (e.g., "claude-opus-4", "gemini"). Used to

                    generate agent_id in model+date format.

        client_hint: Client/interface hint (e.g., "cursor", "vscode"). Used in

                     agent_id generation.

        force_new: If True, ignore existing binding and create fresh identity.

        thread_id: Thread this agent belongs to, when the caller has claimed
                   membership before persistence.

        thread_position: Node position in the thread, when already claimed.

        onboard_origin: Descriptive onboard entry path. Persisted only when
                        this call creates an identity; never used as proof.

        onboard_origin_basis: Whether the origin was explicitly supplied by
                              an adapter or inferred from an unmarked call.

        resume: If True, reuse existing identity from cache/DB (PATH 1/2).

                If False (default), skip to PATH 3 and create a fresh identity.
                Fingerprint match is a routing hint, not a succession claim —
                no predecessor link is recorded (see 2026-04-16 spec).



    Returns:

        {

            "agent_id": str,        # The agent's ID (model+date format, e.g., "claude_20251227")

            "agent_uuid": str,      # Internal UUID (immutable)

            "label": str | None,    # Display name (if set)

            "created": bool,        # True if newly created this call

            "persisted": bool,      # True if agent exists in PostgreSQL

            "source": str,          # "redis" | "postgres" | "created" | "memory_only"

        }

    """

    if not session_key:
        raise ValueError("session_key is required")

    # SECURITY (Feb 2026): Validate and sanitize session_key to prevent injection attacks
    session_key = _validate_session_key(session_key)
    _deferred_session_renewal_ctx.set(None)

    # S19 defense-in-depth: a substrate resident's copied continuity token
    # must not resume over non-UDS transport even when the token's embedded
    # session id still has a live Redis/PG binding. Check before PATH 1/2.
    if token_agent_uuid and not force_new:
        # Only a proven UDS caller returns before the lookup (see _substrate_http_reject).
        try:
            from src.mcp_handlers.context import get_session_signals
            _signals = get_session_signals()
            _peer_pid = _signals.peer_pid if _signals else None
            if _peer_pid is None:
                from src.substrate.verification import fetch_substrate_claim
                _claim = await fetch_substrate_claim(token_agent_uuid)
                if _claim is not None:
                    logger.warning(
                        "[SUBSTRATE_HTTP_REJECT] token/session resume for "
                        "substrate-anchored UUID %s... over HTTP — refusing. "
                        "Resident must connect via UNITARES_UDS_SOCKET.",
                        token_agent_uuid[:8],
                    )
                    return {
                        "resume_failed": True,
                        "error": "substrate_anchored_uuid_requires_uds",
                        "token_agent_uuid": token_agent_uuid,
                        "message": (
                            f"Agent {token_agent_uuid[:8]}... is substrate-"
                            f"anchored ({_claim.expected_launchd_label}). "
                            f"Token-based resume is not accepted over HTTP. "
                            f"Connect via the UNITARES_UDS_SOCKET path so the "
                            f"kernel can attest peer credentials. See "
 f"."
                        ),
                    }
        except Exception as exc:
            from src.substrate.verification import known_substrate_claimed

            if known_substrate_claimed(token_agent_uuid):
                return _substrate_check_unavailable(
                    token_agent_uuid, "token_agent_uuid", "pre_session_token",
                )
            logger.warning(
                "[SUBSTRATE_HTTP_REJECT] pre-session gate raised for %s...: %s; "
                "falling through to existing resolution",
                token_agent_uuid[:8], exc, exc_info=True,
            )

    # Stable session ids (identity/stable_session.py). A keyed id
    # agent-{uuid12}-{tag} authenticates itself: it resolves when exactly one
    # identity that is not deleted has that uuid prefix and the tag verifies
    # for it (an archived one resolves as archived), with no
    # stored binding and nothing written (F3 holds: verification is not a
    # bind). A forged tag or an ambiguous prefix is terminal, never a fall
    # through to PATH 1/2. A legacy agent-{uuid12} id, computable from the
    # UUID, follows UNITARES_LEGACY_SESSION_IDS (refused by default).
    #
    # A keyed id is a credential that can be copied, so it still meets the
    # hijack guards PATH 1 applies: a continuity_token naming another agent
    # rejects the resume in favour of the token rebind, and a strict fingerprint mismatch
    # against the id's recorded binding rejects the resume (#1319 refusal).
    #
    # #1319: when a hijack guard (token mismatch / strict fingerprint mismatch)
    # flips resume=False, both the PATH 2 resume and the S21-a fail-close are
    # keyed on `resume` and silently disarm — the call then falls through to a
    # PATH 3 mint bound to a phantom UUID while the tool proceeds success:true
    # (2026-07-01 dogfood incident, outcome 524032fd). Track WHY resume was
    # rejected so PATH 3 can refuse instead of minting.
    resume_rejected_reason: Optional[str] = None
    if not force_new:
        from .stable_session import classify as _csid_kind
        from .stable_session import legacy_refused as _legacy_refused
        from .stable_session import refusal as _csid_refusal
        from .stable_session import resolve_keyed as _resolve_keyed

        _kind = _csid_kind(session_key)
        if _kind == "legacy" and _legacy_refused(session_key):
            return _csid_refusal("legacy_session_id")
        _keyed_degraded_from_redis = False
        _keyed_degraded_fp: Optional[str] = None
        if _kind == "keyed":
            # Validated whether or not the caller resumes: a forged, ambiguous
            # or deleted id is refused, never quietly replaced by a fresh mint.
            try:
                _keyed_uuid, _keyed_refusal = await _resolve_keyed(session_key)
            except Exception as e:
                # Identity-table lookup failed. When optional Redis is disabled
                # (the default), _keyed_redis_binding is not consulted and this
                # path returns lookup_unavailable without degrading. Only when
                # optional Redis is enabled is SessionCache.get() consulted —
                # under UNITARES_SESSION_MIRROR_APPLY=1 it reads PostgreSQL
                # core.session_bindings first (failing closed on PostgreSQL
                # outage, degrading only if identity-table lookup failed while
                # session-binding lookup succeeded) and under
                # UNITARES_SESSION_MIRROR_APPLY=0 rollback it degrades to the
                # verified Redis binding.
                from .stable_session import verifies_for as _csid_verifies

                _bound_uuid, _bound_fp = (
                    await _keyed_redis_binding(session_key)
                    if _redis_enabled()
                    else (None, None)
                )
                if _bound_uuid and _csid_verifies(session_key, _bound_uuid):
                    logger.warning(
                        "[STABLE_SESSION] identity lookup failed (%s); resuming %s... "
                        "from its verified session binding",
                        type(e).__name__,
                        _bound_uuid[:8],
                    )
                    _keyed_uuid, _keyed_refusal = _bound_uuid, None
                    _keyed_degraded_from_redis = True
                    _keyed_degraded_fp = _bound_fp
                else:
                    logger.warning(
                        "[STABLE_SESSION] identity lookup failed (%s); no verified binding",
                        type(e).__name__,
                    )
                    _keyed_uuid, _keyed_refusal = None, _csid_refusal("lookup_unavailable")
            if _keyed_refusal is not None:
                logger.warning(
                    "[STABLE_SESSION] refused keyed session id (%s)", _keyed_refusal.get("reason"),
                )
                return _keyed_refusal
        if _kind == "keyed" and resume:
            _sub_reject = await _substrate_http_reject(_keyed_uuid, source="keyed_session")
            if _sub_reject is not None:
                return _sub_reject
            if token_agent_uuid and token_agent_uuid != _keyed_uuid:
                # A token naming another agent is proof of a different owner,
                # as in PATH 1: no PATH 1/2 resume of the id's agent; the
                # token rebind (PATH 2.8) takes over or the #1319 refusal holds.
                logger.warning(
                    "[STABLE_SESSION] keyed id names %s... but the token names %s...; "
                    "deferring to token rebind",
                    _keyed_uuid[:8],
                    token_agent_uuid[:8],
                )
                resume = False
                resume_rejected_reason = "token_mismatch"
                _keyed_uuid = None
            else:
                _keyed_fp: Optional[str] = _keyed_degraded_fp
                if not _keyed_degraded_from_redis:
                    try:
                        _keyed_fp = await _keyed_bind_fingerprint(session_key, _keyed_uuid)
                    except _KeyedBindFingerprintLookupError as _fp_err:
                        from config.governance_config import session_fingerprint_check_mode

                        if session_fingerprint_check_mode() == "strict":
                            logger.warning(
                                "[STABLE_SESSION] PG bind-fingerprint lookup failed under "
                                "strict mode (%s); refusing keyed resume",
                                _fp_err,
                            )
                            return _csid_refusal("lookup_unavailable")
                        logger.warning(
                            "[STABLE_SESSION] PG bind-fingerprint lookup failed (%s); "
                            "continuing in non-strict mode",
                            _fp_err,
                        )
                        _keyed_fp = None
                if await _fingerprint_hijack_check(
                    session_key,
                    _keyed_fp,
                    _keyed_uuid,
                    path_label="keyed_session",
                    source_label="keyed_session_fingerprint_mismatch",
                ):
                    resume = False
                    resume_rejected_reason = "fingerprint_mismatch"
                    _keyed_uuid = None
        if _kind == "keyed" and resume and _keyed_uuid:
            _rebind_conflict = _armed_rebind_conflict_response(
                session_key=session_key,
                candidate_agent_uuid=_keyed_uuid,
                resume=resume,
                force_new=force_new,
                token_agent_uuid=token_agent_uuid,
                client_hint=client_hint,
                model_type=model_type,
                path_label="keyed_session",
            )
            if _rebind_conflict is not None:
                return _rebind_conflict
            # Sliding TTL, as on a PATH 1 hit: the binding keeps its recorded
            # fingerprint, which the strict check above compares against.
            if token_agent_uuid and token_agent_uuid == _keyed_uuid:
                _stamp_verified_token_proof(token_agent_uuid)
            if refresh_activity:
                await _refresh_session_ttl(session_key, expected_agent_uuid=_keyed_uuid)
            else:
                _deferred_session_renewal_ctx.set({
                    "mode": "ttl_only",
                    "session_key": session_key,
                    "agent_uuid": _keyed_uuid,
                })
            _keyed_status = await _get_agent_status(_keyed_uuid)
            return _resumed_identity_result(
                agent_id=await _get_agent_id_from_metadata(_keyed_uuid) or _keyed_uuid,
                agent_uuid=_keyed_uuid,
                label=await _get_agent_label(_keyed_uuid),
                persisted=True,
                is_archived=_keyed_status == "archived",
                agent_status=_keyed_status,
                source="keyed_session",
                traj_result=await _soft_verify_trajectory(
                    _keyed_uuid, trajectory_signature, "keyed_session",
                ),
                session_key=session_key,
            )


    # If force_new is requested, skip lookup paths and go straight to creation

    _skip_path12_for_oauth = oauth_bare_key_disallowed(session_key)
    if not force_new and _skip_path12_for_oauth and resume and not token_agent_uuid:
        # Bare oauth:<client_id> identifies an application/connector, never a
        # per-chat session. Under strict identity, refuse resuming any legacy
        # bare oauth:* Redis/PG row without touching its TTL.
        logger.info(
            "[OAUTH_RESUME_REFUSED] refusing bare oauth:<client_id> resume "
            "under strict identity"
        )
        _audit_session_resolve_miss(
            session_key=session_key,
            reason="oauth_shared_principal_non_resumable",
            resume=resume,
            force_new=force_new,
            token_agent_uuid=token_agent_uuid,
            client_hint=client_hint,
            model_type=model_type,
        )
        return {
            "resume_failed": True,
            "error": "session_resolve_miss",
            "reason": "oauth_shared_principal_non_resumable",
            "session_key": session_key,
            "message": (
                "OAuth client credentials identify a shared connector, not a "
                "resumable session. Pass your client_session_id or call "
                "start_session(force_new=true)."
            ),
        }

    # Even when token_agent_uuid is present (e.g. an expired token in log mode),
    # never enter PATH 1 or PATH 2 on a disallowed bare oauth:<client_id> key;
    # fall straight through to PATH 2.8 token rebind.
    if not force_new and not _skip_path12_for_oauth and resume:

        if _pg_session_primary_enabled():
            # PostgreSQL-primary PATH 1/2 resolution (default ON):
            #   1. core.session_bindings (covers persisted & lazy sessions, plus
            #      authoritative unbind tombstones when optional Redis is enabled)
            #   2. Transitional Redis read-through (via get_redis_only, zero
            #      redundant PG read) ONLY when is_redis_enabled() is True AND
            #      core.session_bindings returned a clean non-tombstoned miss —
            #      checked BEFORE core.sessions so live Redis-only rebinds
            #      outrank stale core.sessions rows during rolling upgrade
            #   3. core.sessions (covers persisted sessions written only to
            #      core.sessions when no core.session_bindings/Redis row exists)
            #   4. Never consult Redis on PG error/timeout (fail closed).
            from src.cache.session_cache import (
                clear_in_memory_fallback,
                clear_observed_pg_binding,
                fn_accepts_kwarg,
                is_session_tombstone,
                scrub_stale_redis_session_key,
            )

            pg_reachable = True
            pg_tombstone = False
            pg_binding = None
            session = None
            db = None
            try:
                db = get_db()
                init_fn = getattr(db, "init", None)
                if callable(init_fn):
                    init_res = init_fn()
                    if inspect.isawaitable(init_res):
                        await asyncio.wait_for(init_res, timeout=_PG_READ_TIMEOUT)
                raw_binding = None
                get_binding_fn = getattr(db, "get_session_binding", None)
                if callable(get_binding_fn):
                    if fn_accepts_kwarg(get_binding_fn, "include_tombstone"):
                        binding_res = get_binding_fn(session_key, include_tombstone=True)
                    else:
                        binding_res = get_binding_fn(session_key)
                    if inspect.isawaitable(binding_res):
                        raw_binding = await asyncio.wait_for(
                            binding_res,
                            timeout=_PG_READ_TIMEOUT,
                        )
                    elif isinstance(binding_res, dict):
                        raw_binding = binding_res
                if is_session_tombstone(raw_binding):
                    pg_tombstone = True
                    clear_in_memory_fallback(session_key)
                    clear_observed_pg_binding(session_key)
                    await scrub_stale_redis_session_key(session_key)
                elif isinstance(raw_binding, dict) and raw_binding.get("agent_uuid"):
                    pg_binding = raw_binding
            except Exception as e:
                pg_reachable = False
                logger.warning(
                    "[PATH2_DB_FAIL] PostgreSQL session lookup failed (%s)",
                    type(e).__name__,
                )

            pg_source = "postgres"
            orig_pg_binding: Optional[Dict[str, Any]] = (
                dict(pg_binding) if isinstance(pg_binding, dict) else None
            )
            if pg_binding is not None and not session_key.startswith("oauth:"):
                try:
                    from src.cache.session_cache import reconcile_pg_binding_with_fallback
                    # Always inspect read-only first (heal=False) so fingerprint
                    # checks and caller-proof admission complete BEFORE any
                    # durable PostgreSQL recovery write runs. Keep
                    # allow_evict_unhealable=True even when refresh_activity=False:
                    # evicting a permanently un-healable cold-process local
                    # fallback performs zero PG writes, still fails closed on
                    # this call (pg_lookup_exception), and prevents a 24h
                    # lockout under strict centralized middleware where
                    # admission never runs after a failed lookup.
                    reconciled_binding, pg_source = await reconcile_pg_binding_with_fallback(
                        session_key,
                        pg_binding,
                        heal=False,
                    )
                    if pg_source == "pg_lookup_exception":
                        pg_binding = None
                        pg_reachable = False
                    elif reconciled_binding is None:
                        # Clean miss after rejected heal (concurrently expired/unbound):
                        # never return superseded pg_binding or read through to stale Redis.
                        pg_binding = None
                        pg_tombstone = True
                    else:
                        pg_binding = reconciled_binding
                except Exception as _rec_err:
                    logger.warning(
                        "[PATH2_DB_FAIL] PostgreSQL session reconciliation failed (%s)",
                        type(_rec_err).__name__,
                    )
                    pg_binding = None
                    pg_reachable = False

            if pg_binding is not None:
                agent_uuid, agent_id = await _decode_stored_identity(
                    str(pg_binding["agent_uuid"]),
                    pg_binding.get("display_agent_id") or pg_binding.get("public_agent_id"),
                )
                _sub_reject = await _substrate_http_reject(
                    agent_uuid, source="path1_prefix_session"
                )
                if _sub_reject is not None:
                    return _sub_reject

                if token_agent_uuid and token_agent_uuid != agent_uuid:
                    logger.warning(
                        "[PATH1_TOKEN_MISMATCH] cached_uuid=%s... "
                        "token_uuid=%s... — "
                        "binding hijacked, deferring to token rebind",
                        agent_uuid[:8],
                        token_agent_uuid[:8],
                    )
                    try:
                        from .handlers import _broadcaster
                        _b = _broadcaster()
                        if _b is not None:
                            await _b.broadcast_event(
                                event_type="identity_hijack_suspected",
                                agent_id=agent_uuid,
                                payload={
                                    "path": "path1_token_mismatch",
                                    "source": "path1_token_mismatch",
                                    "cached_uuid_prefix": agent_uuid[:8],
                                    "token_uuid_prefix": token_agent_uuid[:8],
                                },
                            )
                    except Exception as _be:
                        logger.warning(
                            "[PATH1_TOKEN_MISMATCH] broadcast failed (%s)",
                            type(_be).__name__,
                        )
                    resume = False
                    resume_rejected_reason = "token_mismatch"

                _pg_bind_fp = pg_binding.get("bind_ip_ua")
                if resume and session_key.startswith("oauth:") and db is not None:
                    try:
                        _oauth_sess = await asyncio.wait_for(
                            db.get_session(session_key),
                            timeout=_PG_READ_TIMEOUT,
                        )
                        if (
                            _pg_session_is_resumable(_oauth_sess)
                            and str(_oauth_sess.agent_id) == agent_uuid
                        ):
                            _s_info = getattr(_oauth_sess, "client_info", None)
                            _s_fp = (
                                _s_info.get("bind_ip_ua")
                                if isinstance(_s_info, dict)
                                else None
                            )
                            _s_ts = (
                                _s_info.get("bind_ip_ua_at")
                                if isinstance(_s_info, dict)
                                else None
                            ) or getattr(_oauth_sess, "created_at", None)
                            _pg_bind_fp = _select_freshest_oauth_bind_fp(
                                _s_fp, _s_ts, _pg_bind_fp, pg_binding.get("bound_at")
                            )
                    except Exception:
                        pass

                if resume and await _fingerprint_hijack_check(
                    session_key, _pg_bind_fp, agent_uuid,
                ):
                    resume = False
                    resume_rejected_reason = "fingerprint_mismatch"

                if resume:
                    persisted = await _agent_exists_in_postgres(agent_uuid)
                    label = (
                        (await _get_agent_label(agent_uuid) if persisted else None)
                        or pg_binding.get("agent_label")
                    )
                    if not label:
                        try:
                            from .shared import _session_identities
                            _mem = _session_identities.get(session_key)
                            if (
                                isinstance(_mem, dict)
                                and (_mem.get("bound_agent_id") or _mem.get("agent_uuid")) == agent_uuid
                            ):
                                label = _mem.get("label") or _mem.get("agent_label")
                        except Exception:
                            pass
                    agent_status = await _get_agent_status(agent_uuid) if persisted else None
                    is_archived = agent_status == "archived"
                    traj_result = await _soft_verify_trajectory(
                        agent_uuid, trajectory_signature, pg_source
                    )
                    if token_agent_uuid and token_agent_uuid == agent_uuid:
                        _stamp_verified_token_proof(token_agent_uuid)
                    if pg_source == "memory_fallback_pending_heal":
                        if refresh_activity and orig_pg_binding is not None:
                            try:
                                from src.cache.session_cache import reconcile_pg_binding_with_fallback

                                healed_binding, healed_source = await reconcile_pg_binding_with_fallback(
                                    session_key, orig_pg_binding, heal=True,
                                )
                            except Exception as _heal_err:
                                logger.warning(
                                    "[PATH2_DB_FAIL] PostgreSQL session heal failed (%s)",
                                    type(_heal_err).__name__,
                                )
                                healed_binding, healed_source = None, "pg_lookup_exception"

                            if healed_source == "pg_lookup_exception":
                                _audit_session_resolve_miss(
                                    session_key=session_key,
                                    reason="pg_lookup_exception",
                                    resume=resume,
                                    force_new=force_new,
                                    token_agent_uuid=token_agent_uuid,
                                    client_hint=client_hint,
                                    model_type=model_type,
                                )
                                return {
                                    "resume_failed": True,
                                    "error": "session_resolve_miss",
                                    "session_key": session_key,
                                    "reason": "pg_lookup_exception",
                                    "message": (
                                        f"PostgreSQL session reconciliation failed for "
                                        f"session_key={session_key[:20]}.... Retry once "
                                        "PostgreSQL is reachable."
                                    ),
                                }
                            if healed_binding is None:
                                _audit_session_resolve_miss(
                                    session_key=session_key,
                                    reason="pg_session_missing",
                                    resume=resume,
                                    force_new=force_new,
                                    token_agent_uuid=token_agent_uuid,
                                    client_hint=client_hint,
                                    model_type=model_type,
                                )
                                return {
                                    "resume_failed": True,
                                    "error": "session_resolve_miss",
                                    "session_key": session_key,
                                    "message": (
                                        f"No active session binding for "
                                        f"session_key={session_key[:20]}.... Pass "
                                        f"force_new=true to mint a fresh identity, or "
                                        f"onboard with declared parent_agent_id."
                                    ),
                                }
                            healed_uuid = str(
                                healed_binding.get("agent_uuid")
                                or healed_binding.get("agent_id")
                                or ""
                            )
                            if healed_uuid and healed_uuid != agent_uuid:
                                # Intervening writer committed concurrent owner C
                                # in PostgreSQL between initial read and exact-row
                                # CAS heal. Re-verify C's substrate, token, and
                                # fingerprint guards before returning C.
                                c_uuid, c_agent_id = await _decode_stored_identity(
                                    healed_uuid,
                                    healed_binding.get("display_agent_id")
                                    or healed_binding.get("public_agent_id"),
                                )
                                _c_sub_reject = await _substrate_http_reject(
                                    c_uuid, source="path1_prefix_session"
                                )
                                if _c_sub_reject is not None:
                                    return _c_sub_reject
                                if token_agent_uuid and token_agent_uuid != c_uuid:
                                    return _promotion_blocked_response(
                                        session_key=session_key,
                                        resume=resume,
                                        force_new=force_new,
                                        token_agent_uuid=token_agent_uuid,
                                        client_hint=client_hint,
                                        model_type=model_type,
                                        path_label="path1_5_rebind_heal",
                                    )
                                if await _fingerprint_hijack_check(
                                    session_key,
                                    healed_binding.get("bind_ip_ua"),
                                    c_uuid,
                                ):
                                    return _promotion_blocked_response(
                                        session_key=session_key,
                                        resume=resume,
                                        force_new=force_new,
                                        token_agent_uuid=token_agent_uuid,
                                        client_hint=client_hint,
                                        model_type=model_type,
                                        path_label="path1_5_rebind_heal",
                                    )
                                c_persisted = await _agent_exists_in_postgres(c_uuid)
                                c_label = (
                                    (await _get_agent_label(c_uuid) if c_persisted else None)
                                    or healed_binding.get("agent_label")
                                )
                                c_status = (
                                    await _get_agent_status(c_uuid) if c_persisted else None
                                )
                                c_traj = await _soft_verify_trajectory(
                                    c_uuid, trajectory_signature, "postgres"
                                )
                                if token_agent_uuid and token_agent_uuid == c_uuid:
                                    _stamp_verified_token_proof(token_agent_uuid)
                                await _refresh_session_ttl(
                                    session_key, expected_agent_uuid=c_uuid
                                )
                                return _resumed_identity_result(
                                    agent_id=c_agent_id,
                                    agent_uuid=c_uuid,
                                    label=c_label,
                                    persisted=c_persisted,
                                    is_archived=(c_status == "archived"),
                                    agent_status=c_status,
                                    source="postgres",
                                    traj_result=c_traj,
                                    session_key=session_key,
                                )
                            pg_source = healed_source
                            if pg_source == "postgres":
                                await _refresh_session_ttl(
                                    session_key, expected_agent_uuid=agent_uuid
                                )
                        else:
                            pg_source = "memory_fallback"
                            if orig_pg_binding is not None:
                                _deferred_session_renewal_ctx.set({
                                    "mode": "heal_failed_rebind",
                                    "session_key": session_key,
                                    "agent_uuid": agent_uuid,
                                    "pg_binding": orig_pg_binding,
                                })
                    elif pg_source == "postgres":
                        if refresh_activity:
                            # Record observed PG coordinates / clear stale fallback
                            # only after fingerprint & token checks passed.
                            if orig_pg_binding is not None and not session_key.startswith("oauth:"):
                                try:
                                    from src.cache.session_cache import (
                                        reconcile_pg_binding_with_fallback,
                                    )
                                    await reconcile_pg_binding_with_fallback(
                                        session_key, orig_pg_binding, heal=True,
                                    )
                                except Exception:
                                    pass
                            await _refresh_session_ttl(session_key, expected_agent_uuid=agent_uuid)
                        else:
                            _deferred_session_renewal_ctx.set({
                                "mode": "ttl_only",
                                "session_key": session_key,
                                "agent_uuid": agent_uuid,
                            })
                    elif not refresh_activity:
                        _deferred_session_renewal_ctx.set({
                            "mode": "noop",
                            "session_key": session_key,
                            "agent_uuid": agent_uuid,
                        })
                    return _resumed_identity_result(
                        agent_id=agent_id,
                        agent_uuid=agent_uuid,
                        label=label,
                        persisted=persisted,
                        is_archived=is_archived,
                        agent_status=agent_status,
                        source=pg_source,
                        traj_result=traj_result,
                        session_key=session_key,
                    )

            else:
                # 2. Clean non-tombstoned core.session_bindings miss with optional
                # Redis enabled: check Redis FIRST (before core.sessions) via
                # get_redis_only() so live pre-cutover Redis-only rebinds outrank
                # stale core.sessions rows without issuing a second PG query.
                if pg_reachable and not pg_tombstone and _redis_enabled():
                    redis = _get_redis()
                    if redis:
                        try:
                            _has_redis_only = callable(
                                getattr(type(redis), "get_redis_only", None)
                            ) or (
                                not hasattr(redis, "_mock_name")
                                and callable(getattr(redis, "get_redis_only", None))
                            )
                            if _has_redis_only:
                                cached = await asyncio.wait_for(
                                    redis.get_redis_only(session_key),
                                    timeout=2.0,
                                )
                            else:
                                cached = await asyncio.wait_for(
                                    redis.get(session_key),
                                    timeout=2.0,
                                )
                            if cached and cached.get("agent_id"):
                                agent_uuid, agent_id = await _decode_stored_identity(
                                    cached["agent_id"], cached.get("display_agent_id")
                                )
                                _sub_reject = await _substrate_http_reject(
                                    agent_uuid, source="path1_prefix_session"
                                )
                                if _sub_reject is not None:
                                    return _sub_reject

                                if token_agent_uuid and token_agent_uuid != agent_uuid:
                                    logger.warning(
                                        "[PATH1_TOKEN_MISMATCH] cached_uuid=%s... "
                                        "token_uuid=%s... — "
                                        "cache hijacked, deferring to token rebind",
                                        agent_uuid[:8],
                                        token_agent_uuid[:8],
                                    )
                                    try:
                                        from .handlers import _broadcaster
                                        _b = _broadcaster()
                                        if _b is not None:
                                            await _b.broadcast_event(
                                                event_type="identity_hijack_suspected",
                                                agent_id=agent_uuid,
                                                payload={
                                                    "path": "path1_token_mismatch",
                                                    "source": "path1_token_mismatch",
                                                    "cached_uuid_prefix": agent_uuid[:8],
                                                    "token_uuid_prefix": token_agent_uuid[:8],
                                                },
                                            )
                                    except Exception as _be:
                                        logger.warning(
                                            "[PATH1_TOKEN_MISMATCH] broadcast failed (%s)",
                                            type(_be).__name__,
                                        )
                                    resume = False
                                    resume_rejected_reason = "token_mismatch"

                                if resume and await _fingerprint_hijack_check(
                                    session_key, cached.get("bind_ip_ua"), agent_uuid,
                                ):
                                    resume = False
                                    resume_rejected_reason = "fingerprint_mismatch"

                                if resume:
                                    _rebind_conflict = _armed_rebind_conflict_response(
                                        session_key=session_key,
                                        candidate_agent_uuid=agent_uuid,
                                        resume=resume,
                                        force_new=force_new,
                                        token_agent_uuid=token_agent_uuid,
                                        client_hint=client_hint,
                                        model_type=model_type,
                                        path_label="path1_5_redis_readthrough",
                                    )
                                    if _rebind_conflict is not None:
                                        return _rebind_conflict
                                    persisted = await _agent_exists_in_postgres(agent_uuid)
                                    label = await _get_agent_label(agent_uuid) if persisted else None
                                    if not label:
                                        label = cached.get("label")
                                    agent_status = await _get_agent_status(agent_uuid) if persisted else None
                                    is_archived = agent_status == "archived"
                                    traj_result = await _soft_verify_trajectory(
                                        agent_uuid, trajectory_signature, "redis"
                                    )
                                    if token_agent_uuid and token_agent_uuid == agent_uuid:
                                        _stamp_verified_token_proof(token_agent_uuid)
                                    if refresh_activity:
                                        # Best-effort promote transitional Redis hit
                                        # into PostgreSQL core.session_bindings.
                                        _promoted: Optional[str] = None
                                        try:
                                            _promoted = await asyncio.wait_for(
                                                _shadow_mirror_session_binding(
                                                    session_key,
                                                    agent_uuid,
                                                    display_agent_id=cached.get("display_agent_id"),
                                                    spawn_reason=cached.get("spawn_reason"),
                                                    bind_ip_ua=cached.get("bind_ip_ua"),
                                                    trajectory_required=bool(cached.get("trajectory_required", False)),
                                                    mint_guard=True,
                                                    respect_tombstone=True,
                                                    agent_label=label or cached.get("label") or cached.get("agent_label"),
                                                ),
                                                timeout=_PG_READ_TIMEOUT,
                                            )
                                        except Exception:
                                            pass
                                        if _promoted == "blocked":
                                            return _promotion_blocked_response(
                                                session_key=session_key,
                                                resume=resume,
                                                force_new=force_new,
                                                token_agent_uuid=token_agent_uuid,
                                                client_hint=client_hint,
                                                model_type=model_type,
                                                path_label="path1_5_redis_readthrough",
                                            )
                                        if _promoted in ("inserted", "updated"):
                                            clear_in_memory_fallback(session_key)
                                        await _refresh_session_ttl(session_key, expected_agent_uuid=agent_uuid)
                                    else:
                                        _deferred_session_renewal_ctx.set({
                                            "mode": "promote_redis",
                                            "session_key": session_key,
                                            "agent_uuid": agent_uuid,
                                            "display_agent_id": cached.get("display_agent_id"),
                                            "spawn_reason": cached.get("spawn_reason"),
                                            "bind_ip_ua": cached.get("bind_ip_ua"),
                                            "trajectory_required": bool(cached.get("trajectory_required", False)),
                                            "agent_label": label or cached.get("label") or cached.get("agent_label"),
                                        })
                                    return _resumed_identity_result(
                                        agent_id=agent_id,
                                        agent_uuid=agent_uuid,
                                        label=label,
                                        persisted=persisted,
                                        is_archived=is_archived,
                                        agent_status=agent_status,
                                        source="redis",
                                        traj_result=traj_result,
                                        session_key=session_key,
                                    )
                        except Exception as e:
                            if "PostgreSQL" in str(e):
                                pg_reachable = False
                                logger.warning(
                                    "[PATH2_DB_FAIL] PostgreSQL session lookup failed (%s)",
                                    type(e).__name__,
                                )
                            else:
                                logger.info(
                                    "Redis session lookup failed (%s)",
                                    type(e).__name__,
                                )

                # 3. Clean non-tombstoned miss after Redis read-through (or with
                # Redis disabled): consult core.sessions (PATH 2).
                if resume and pg_reachable and not pg_tombstone and db is not None:
                    try:
                        session = await asyncio.wait_for(
                            db.get_session(session_key),
                            timeout=_PG_READ_TIMEOUT,
                        )
                    except Exception as e:
                        pg_reachable = False
                        logger.warning(
                            "[PATH2_DB_FAIL] PostgreSQL session lookup failed (%s)",
                            type(e).__name__,
                        )

                if resume and pg_reachable and not pg_tombstone and _pg_session_is_resumable(session):
                    agent_uuid, agent_id = await _decode_stored_identity(session.agent_id)
                    _sub_reject = await _substrate_http_reject(
                        agent_uuid, source="path2_pg_session"
                    )
                    if _sub_reject is not None:
                        return _sub_reject

                    if token_agent_uuid and token_agent_uuid != agent_uuid:
                        logger.warning(
                            "[PATH1_TOKEN_MISMATCH] cached_uuid=%s... "
                            "token_uuid=%s... — "
                            "session hijacked, deferring to token rebind",
                            agent_uuid[:8],
                            token_agent_uuid[:8],
                        )
                        try:
                            from .handlers import _broadcaster
                            _b = _broadcaster()
                            if _b is not None:
                                await _b.broadcast_event(
                                    event_type="identity_hijack_suspected",
                                    agent_id=agent_uuid,
                                    payload={
                                        "path": "path1_token_mismatch",
                                        "source": "path1_token_mismatch",
                                        "cached_uuid_prefix": agent_uuid[:8],
                                        "token_uuid_prefix": token_agent_uuid[:8],
                                    },
                                )
                        except Exception as _be:
                            logger.warning(
                                "[PATH1_TOKEN_MISMATCH] broadcast failed (%s)",
                                type(_be).__name__,
                            )
                        resume = False
                        resume_rejected_reason = "token_mismatch"

                    if resume:
                        _session_info = getattr(session, "client_info", None)
                        _session_fp = (
                            _session_info.get("bind_ip_ua")
                            if isinstance(_session_info, dict)
                            else None
                        )
                        if session_key.startswith("oauth:"):
                            if _session_fp and await _fingerprint_hijack_check(
                                session_key, _session_fp, agent_uuid,
                                path_label="path2_pg_session",
                            ):
                                resume = False
                                resume_rejected_reason = "fingerprint_mismatch"
                        elif session_key.startswith("agent-") and _csid_kind(session_key) != "keyed":
                            # #802: UUID-derivable agent- prefix keys arriving via
                            # PATH 2 (core.sessions without a core.session_bindings
                            # row) must still pass the prefix fingerprint guard
                            # before resuming or populating core.session_bindings.
                            if await _fingerprint_hijack_check(
                                session_key, _session_fp, agent_uuid,
                                path_label="path2_pg_session",
                            ):
                                resume = False
                                resume_rejected_reason = "fingerprint_mismatch"

                    if resume:
                        _rebind_conflict = _armed_rebind_conflict_response(
                            session_key=session_key,
                            candidate_agent_uuid=agent_uuid,
                            resume=resume,
                            force_new=force_new,
                            token_agent_uuid=token_agent_uuid,
                            client_hint=client_hint,
                            model_type=model_type,
                            path_label="path2_pg_session",
                        )
                        if _rebind_conflict is not None:
                            return _rebind_conflict
                        label = await _get_agent_label(agent_uuid)
                        agent_status = await _get_agent_status(agent_uuid)
                        is_archived = agent_status == "archived"
                        traj_result = await _soft_verify_trajectory(
                            agent_uuid, trajectory_signature, "postgres"
                        )
                        if token_agent_uuid and token_agent_uuid == agent_uuid:
                            _stamp_verified_token_proof(token_agent_uuid)
                        if refresh_activity:
                            # Promote core.sessions fallback into core.session_bindings
                            # with mint_guard=True unless an explicit continuity_token
                            # proves this agent (prevents overwriting a concurrent
                            # worker's newer live binding B).
                            _use_p2_mint_guard = not (token_agent_uuid and token_agent_uuid == agent_uuid)
                            _p2_outcome = await _cache_session(
                                session_key,
                                agent_uuid,
                                display_agent_id=agent_id,
                                label=label,
                                trajectory_required=traj_result.get("checked", False),
                                mint_guard=_use_p2_mint_guard,
                                respect_tombstone=_use_p2_mint_guard,
                            )
                            if _use_p2_mint_guard and _p2_outcome == "blocked":
                                return _promotion_blocked_response(
                                    session_key=session_key,
                                    resume=resume,
                                    force_new=force_new,
                                    token_agent_uuid=token_agent_uuid,
                                    client_hint=client_hint,
                                    model_type=model_type,
                                    path_label="path2_core_sessions",
                                )
                            try:
                                await asyncio.wait_for(
                                    db.update_session_activity(session_key),
                                    timeout=_PG_READ_TIMEOUT,
                                )
                            except Exception:
                                pass
                        else:
                            _deferred_session_renewal_ctx.set({
                                "mode": "promote_core_sessions",
                                "session_key": session_key,
                                "agent_uuid": agent_uuid,
                                "display_agent_id": agent_id,
                                "label": label,
                                "trajectory_required": bool(traj_result.get("checked", False)),
                            })
                        return _resumed_identity_result(
                            agent_id=agent_id,
                            agent_uuid=agent_uuid,
                            label=label,
                            persisted=True,
                            is_archived=is_archived,
                            agent_status=agent_status,
                            source="postgres",
                            traj_result=traj_result,
                            session_key=session_key,
                        )

                elif not pg_reachable:
                    # Fail closed on PG error/timeout — NEVER fall through to Redis
                    # or silent PATH 3 when PostgreSQL is unreachable. Return
                    # error="session_resolve_miss" with reason="pg_lookup_exception"
                    # (matching identity_step.py's dispatch allowlist): pre_onboard
                    # tools (health_check, list_tools, identity, onboard) continue
                    # unbound with unbound_cause="resolution_failed", while strict-mode
                    # writes receive retryable resolution_failed (no auto-mint).
                    if not token_agent_uuid:
                        _audit_session_resolve_miss(
                            session_key=session_key,
                            reason="pg_lookup_exception",
                            resume=resume,
                            force_new=force_new,
                            token_agent_uuid=token_agent_uuid,
                            client_hint=client_hint,
                            model_type=model_type,
                        )
                        return {
                            "resume_failed": True,
                            "error": "session_resolve_miss",
                            "session_key": session_key,
                            "reason": "pg_lookup_exception",
                            "message": (
                                f"PostgreSQL session lookup failed for "
                                f"session_key={session_key[:20]}.... Retry the call "
                                f"once PostgreSQL is reachable."
                            ),
                        }

                elif resume and not pg_tombstone and not session_key.startswith("oauth:"):
                    # Clean PG miss (with Redis disabled OR optional Redis
                    # configured-but-unavailable): consult pure in-memory
                    # fallback (populated only when a prior primary PG write
                    # timed out/errored in this process), enforcing all #802
                    # fingerprint and token-mismatch guards verbatim.
                    try:
                        from src.cache.session_cache import get_in_memory_fallback
                        mem_cached = get_in_memory_fallback(session_key)
                    except Exception:
                        mem_cached = None
                    if mem_cached and mem_cached.get("agent_id"):
                        agent_uuid, agent_id = await _decode_stored_identity(
                            mem_cached["agent_id"], mem_cached.get("display_agent_id")
                        )
                        _sub_reject = await _substrate_http_reject(
                            agent_uuid, source="path1_prefix_session"
                        )
                        if _sub_reject is not None:
                            return _sub_reject

                        if token_agent_uuid and token_agent_uuid != agent_uuid:
                            logger.warning(
                                "[PATH1_TOKEN_MISMATCH] fallback_uuid=%s... "
                                "token_uuid=%s... — "
                                "cache hijacked, deferring to token rebind",
                                agent_uuid[:8],
                                token_agent_uuid[:8],
                            )
                            try:
                                from .handlers import _broadcaster
                                _b = _broadcaster()
                                if _b is not None:
                                    await _b.broadcast_event(
                                        event_type="identity_hijack_suspected",
                                        agent_id=agent_uuid,
                                        payload={
                                            "path": "path1_token_mismatch",
                                            "source": "path1_token_mismatch",
                                            "cached_uuid_prefix": agent_uuid[:8],
                                            "token_uuid_prefix": token_agent_uuid[:8],
                                        },
                                    )
                            except Exception as _be:
                                logger.warning(
                                    "[PATH1_TOKEN_MISMATCH] broadcast failed (%s)",
                                    type(_be).__name__,
                                )
                            resume = False
                            resume_rejected_reason = "token_mismatch"

                        if resume and await _fingerprint_hijack_check(
                            session_key, mem_cached.get("bind_ip_ua"), agent_uuid,
                        ):
                            resume = False
                            resume_rejected_reason = "fingerprint_mismatch"

                        if resume:
                            persisted = await _agent_exists_in_postgres(agent_uuid)
                            label = await _get_agent_label(agent_uuid) if persisted else None
                            if not label:
                                label = mem_cached.get("label")
                            agent_status = await _get_agent_status(agent_uuid) if persisted else None
                            is_archived = agent_status == "archived"
                            traj_result = await _soft_verify_trajectory(
                                agent_uuid, trajectory_signature, "memory_fallback"
                            )
                            if token_agent_uuid and token_agent_uuid == agent_uuid:
                                _stamp_verified_token_proof(token_agent_uuid)
                            if refresh_activity:
                                # Best-effort self-heal into PG core.session_bindings.
                                _promoted_mem: Optional[str] = None
                                try:
                                    _promoted_mem = await asyncio.wait_for(
                                        _shadow_mirror_session_binding(
                                            session_key,
                                            agent_uuid,
                                            display_agent_id=mem_cached.get("display_agent_id"),
                                            spawn_reason=mem_cached.get("spawn_reason"),
                                            bind_ip_ua=mem_cached.get("bind_ip_ua"),
                                            trajectory_required=bool(mem_cached.get("trajectory_required", False)),
                                            mint_guard=True,
                                            respect_tombstone=True,
                                            agent_label=label or mem_cached.get("label") or mem_cached.get("agent_label"),
                                        ),
                                        timeout=_PG_READ_TIMEOUT,
                                    )
                                except Exception:
                                    pass
                                if _promoted_mem == "blocked":
                                    return _promotion_blocked_response(
                                        session_key=session_key,
                                        resume=resume,
                                        force_new=force_new,
                                        token_agent_uuid=token_agent_uuid,
                                        client_hint=client_hint,
                                        model_type=model_type,
                                        path_label="path1_5_memory_fallback",
                                    )
                                if _promoted_mem in ("inserted", "updated"):
                                    try:
                                        from src.cache.session_cache import clear_in_memory_fallback
                                        clear_in_memory_fallback(session_key)
                                    except Exception:
                                        pass
                            else:
                                _deferred_session_renewal_ctx.set({
                                    "mode": "promote_memory_fallback",
                                    "session_key": session_key,
                                    "agent_uuid": agent_uuid,
                                    "display_agent_id": mem_cached.get("display_agent_id"),
                                    "spawn_reason": mem_cached.get("spawn_reason"),
                                    "bind_ip_ua": mem_cached.get("bind_ip_ua"),
                                    "trajectory_required": bool(mem_cached.get("trajectory_required", False)),
                                    "agent_label": label or mem_cached.get("label") or mem_cached.get("agent_label"),
                                })
                            return _resumed_identity_result(
                                agent_id=agent_id,
                                agent_uuid=agent_uuid,
                                label=label,
                                persisted=persisted,
                                is_archived=is_archived,
                                agent_status=agent_status,
                                source="memory_fallback",
                                traj_result=traj_result,
                                session_key=session_key,
                            )

                # S21-a fail-closed when both PG and transitional Redis miss
                # (unless a hijack guard rejected the resume above, which the
                # #1319 gate handles below, or a continuity_token defers to 2.8).
                if resume and not token_agent_uuid:
                    logger.info(
                        "[PATH2_RESUME_MISS] no active unexpired PG session row; refusing silent "
                        "PATH 3 fall-through (S21-a)",
                    )
                    _audit_session_resolve_miss(
                        session_key=session_key,
                        reason="pg_session_missing",
                        resume=resume,
                        force_new=force_new,
                        token_agent_uuid=token_agent_uuid,
                        client_hint=client_hint,
                        model_type=model_type,
                    )
                    return {
                        "resume_failed": True,
                        "error": "session_resolve_miss",
                        "session_key": session_key,
                        "message": (
                            f"No active session binding for "
                            f"session_key={session_key[:20]}.... Pass "
                            f"force_new=true to mint a fresh identity, or "
                            f"onboard with declared parent_agent_id."
                        ),
                    }

        else:
            # Legacy rollback mode (UNITARES_SESSION_MIRROR_APPLY=0): Redis-first
            # PATH 1 -> PostgreSQL core.sessions PATH 2.
            redis = _get_redis() if _redis_enabled() else None

            if redis:

                try:

                    cached = await asyncio.wait_for(redis.get(session_key), timeout=2.0)

                    if cached and cached.get("agent_id"):

                        agent_uuid, agent_id = await _decode_stored_identity(
                            cached["agent_id"], cached.get("display_agent_id")
                        )

                        if resume:

                            _sub_reject = await _substrate_http_reject(
                                agent_uuid, source="path1_prefix_session"
                            )
                            if _sub_reject is not None:
                                return _sub_reject

                            if token_agent_uuid and token_agent_uuid != agent_uuid:
                                logger.warning(
                                    "[PATH1_TOKEN_MISMATCH] cached_uuid=%s... "
                                    "token_uuid=%s... — "
                                    "cache hijacked, deferring to token rebind",
                                    agent_uuid[:8],
                                    token_agent_uuid[:8],
                                )
                                try:
                                    from .handlers import _broadcaster
                                    _b = _broadcaster()
                                    if _b is not None:
                                        await _b.broadcast_event(
                                            event_type="identity_hijack_suspected",
                                            agent_id=agent_uuid,
                                            payload={
                                                "path": "path1_token_mismatch",
                                                "source": "path1_token_mismatch",
                                                "cached_uuid_prefix": agent_uuid[:8],
                                                "token_uuid_prefix": token_agent_uuid[:8],
                                            },
                                        )
                                except Exception as _be:
                                    logger.warning(
                                        f"[PATH1_TOKEN_MISMATCH] broadcast failed: {_be}"
                                    )
                                resume = False
                                resume_rejected_reason = "token_mismatch"

                            if await _fingerprint_hijack_check(
                                session_key, cached.get("bind_ip_ua"), agent_uuid,
                            ):
                                resume = False
                                resume_rejected_reason = "fingerprint_mismatch"

                            if not resume:
                                pass
                            else:
                                persisted = await _agent_exists_in_postgres(agent_uuid)
                                label = await _get_agent_label(agent_uuid) if persisted else None
                                if not label:
                                    label = cached.get("label")
                                agent_status = await _get_agent_status(agent_uuid) if persisted else None
                                is_archived = agent_status == "archived"
                                traj_result = await _soft_verify_trajectory(agent_uuid, trajectory_signature, "redis")
                                if token_agent_uuid and token_agent_uuid == agent_uuid:
                                    _stamp_verified_token_proof(token_agent_uuid)
                                if refresh_activity:
                                    await _refresh_session_ttl(session_key, expected_agent_uuid=agent_uuid)
                                else:
                                    _deferred_session_renewal_ctx.set({
                                        "mode": "ttl_only",
                                        "session_key": session_key,
                                        "agent_uuid": agent_uuid,
                                    })
                                return _resumed_identity_result(
                                    agent_id=agent_id,
                                    agent_uuid=agent_uuid,
                                    label=label,
                                    persisted=persisted,
                                    is_archived=is_archived,
                                    agent_status=agent_status,
                                    source="redis",
                                    traj_result=traj_result,
                                    session_key=session_key,
                                )

                except Exception as e:
                    logger.info(f"Redis session lookup failed: {e}")

            try:

                db = get_db()

                if hasattr(db, "init"):

                    await asyncio.wait_for(db.init(), timeout=_PG_READ_TIMEOUT)

                session = await asyncio.wait_for(db.get_session(session_key), timeout=_PG_READ_TIMEOUT)
                _session_resumable = _pg_session_is_resumable(session)

                if resume and not _session_resumable and not token_agent_uuid:
                    logger.info(
                        "[PATH2_RESUME_MISS] no active unexpired PG session row; refusing silent "
                        "PATH 3 fall-through (S21-a)",
                    )
                    _audit_session_resolve_miss(
                        session_key=session_key,
                        reason="pg_session_missing",
                        resume=resume,
                        force_new=force_new,
                        token_agent_uuid=token_agent_uuid,
                        client_hint=client_hint,
                        model_type=model_type,
                    )
                    return {
                        "resume_failed": True,
                        "error": "session_resolve_miss",
                        "session_key": session_key,
                        "message": (
                            f"No active session binding for "
                            f"session_key={session_key[:20]}.... Pass "
                            f"force_new=true to mint a fresh identity, or "
                            f"onboard with declared parent_agent_id."
                        ),
                    }

                if _session_resumable and resume:

                    agent_uuid, agent_id = await _decode_stored_identity(session.agent_id)

                    _sub_reject = await _substrate_http_reject(
                        agent_uuid, source="path2_pg_session"
                    )
                    if _sub_reject is not None:
                        return _sub_reject

                    if session_key.startswith("oauth:"):
                        _session_info = getattr(session, "client_info", None)
                        _session_fp = (
                            _session_info.get("bind_ip_ua")
                            if isinstance(_session_info, dict)
                            else None
                        )
                        _session_ts = (
                            _session_info.get("bind_ip_ua_at")
                            if isinstance(_session_info, dict)
                            else None
                        ) or getattr(session, "created_at", None)
                        _mirror_fp = None
                        _mirror_ts = None
                        try:
                            _pg_binding = await asyncio.wait_for(
                                db.get_session_binding(session_key),
                                timeout=_PG_READ_TIMEOUT,
                            )
                            if isinstance(_pg_binding, dict) and str(_pg_binding.get("agent_uuid")) == agent_uuid:
                                _mirror_fp = _pg_binding.get("bind_ip_ua")
                                _mirror_ts = _pg_binding.get("bound_at")
                        except Exception as _mb_err:
                            logger.debug(f"[PATH2_PG_BINDING] mirror lookup skipped: {_mb_err}")
                        _pg_bind_fp = _select_freshest_oauth_bind_fp(
                            _session_fp, _session_ts, _mirror_fp, _mirror_ts
                        )
                        if _pg_bind_fp and await _fingerprint_hijack_check(
                            session_key, _pg_bind_fp, agent_uuid,
                            path_label="path2_pg_session",
                        ):
                            resume = False
                            resume_rejected_reason = "fingerprint_mismatch"
                    elif session_key.startswith("agent-") and _csid_kind(session_key) != "keyed":
                        _session_info = getattr(session, "client_info", None)
                        _session_fp = (
                            _session_info.get("bind_ip_ua")
                            if isinstance(_session_info, dict)
                            else None
                        )
                        if not _session_fp:
                            try:
                                _pg_binding = await asyncio.wait_for(
                                    db.get_session_binding(session_key),
                                    timeout=_PG_READ_TIMEOUT,
                                )
                                if isinstance(_pg_binding, dict) and str(_pg_binding.get("agent_uuid")) == agent_uuid:
                                    _session_fp = _pg_binding.get("bind_ip_ua")
                            except Exception as _mb_err:
                                logger.debug(f"[PATH2_PG_BINDING] prefix mirror lookup skipped: {_mb_err}")
                        if await _fingerprint_hijack_check(
                            session_key, _session_fp, agent_uuid,
                            path_label="path2_pg_session",
                        ):
                            resume = False
                            resume_rejected_reason = "fingerprint_mismatch"

                    if resume:
                        label = await _get_agent_label(agent_uuid)
                        agent_status = await _get_agent_status(agent_uuid)
                        is_archived = agent_status == "archived"
                        traj_result = await _soft_verify_trajectory(agent_uuid, trajectory_signature, "postgres")
                        if token_agent_uuid and token_agent_uuid == agent_uuid:
                            _stamp_verified_token_proof(token_agent_uuid)
                        if refresh_activity:
                            await _cache_session(
                                session_key, agent_uuid, display_agent_id=agent_id,
                                trajectory_required=traj_result.get("checked", False),
                            )
                            try:
                                await asyncio.wait_for(
                                    db.update_session_activity(session_key),
                                    timeout=_PG_READ_TIMEOUT,
                                )
                            except Exception:
                                pass
                        else:
                            _deferred_session_renewal_ctx.set({
                                "mode": "promote_core_sessions",
                                "session_key": session_key,
                                "agent_uuid": agent_uuid,
                                "display_agent_id": agent_id,
                                "label": label,
                                "trajectory_required": bool(traj_result.get("checked", False)),
                            })
                        return _resumed_identity_result(
                            agent_id=agent_id,
                            agent_uuid=agent_uuid,
                            label=label,
                            persisted=True,
                            is_archived=is_archived,
                            agent_status=agent_status,
                            source="postgres",
                            traj_result=traj_result,
                            session_key=session_key,
                        )

            except Exception as e:
                logger.warning(f"[PATH2_DB_FAIL] PostgreSQL session lookup failed: {e}")
                if resume and not token_agent_uuid:
                    _audit_session_resolve_miss(
                        session_key=session_key,
                        reason="pg_lookup_exception",
                        resume=resume,
                        force_new=force_new,
                        token_agent_uuid=token_agent_uuid,
                        client_hint=client_hint,
                        model_type=model_type,
                    )
                    return {
                        "resume_failed": True,
                        "error": "session_resolve_miss",
                        "session_key": session_key,
                        "reason": "pg_lookup_exception",
                        "message": (
                            f"PostgreSQL session lookup failed for "
                            f"session_key={session_key[:20]}.... Retry the call "
                            f"once PostgreSQL is reachable."
                        ),
                    }



    # NAME-CLAIM REMOVED (2026-04-17)
    # PATH 2.5 (explicit agent_name) and PATH 2.75 (auto-name) used to
    # resolve identity by label. They were the original source of the
    # "ghost siphon" — multiple distinct sessions colliding on one UUID
    # because they happened to send the same human-readable label. Name
    # is now strictly a cosmetic attribute stored at creation or updated
    # via set_agent_label. Identity resumption must go through a
    # cryptographic signal: PATH 0 (agent_uuid), PATH 2.8
    # (continuity_token), or explicit session binding via PATH 1/2.
    # Callers with only a label and no UUID/token get a fresh identity.
    # Do not reintroduce label lookup: labels are not unique, so any
    # name-based resume merges unrelated sessions into one UUID.

    # PATH 2.8: Direct agent lookup from continuity token
    # The token embeds the agent UUID. If session bindings expired but the
    # agent still exists in PG, rebind the session and return — no fork.
    if token_agent_uuid and not force_new:
        # S19 PR4: substrate-anchored UUIDs cannot resume over HTTP via
        # token alone. The token is a copyable bearer; the substrate
        # commitment lives in the resident's process attestation over
        # UDS. If a core.substrate_claims row exists for this UUID AND
        # this request arrived without a kernel-attested peer PID
        # (i.e. HTTP path), refuse the resume with an explicit pointer
        # to UDS. Closes the Hermes-incident leak path in production.
        # The gate is self-scoping by the substrate_claims table —
        # non-substrate UUIDs are unaffected (no row, no rejection).
        # Only a proven UDS caller returns before the lookup (see _substrate_http_reject).
        try:
            from src.mcp_handlers.context import get_session_signals
            _signals = get_session_signals()
            _peer_pid = _signals.peer_pid if _signals else None
            if _peer_pid is None:
                from src.substrate.verification import fetch_substrate_claim
                _claim = await fetch_substrate_claim(token_agent_uuid)
                if _claim is not None:
                    logger.warning(
                        "[SUBSTRATE_HTTP_REJECT] PATH 2.8 token resume for "
                        "substrate-anchored UUID %s... over HTTP — refusing. "
                        "Resident must connect via UNITARES_UDS_SOCKET.",
                        token_agent_uuid[:8],
                    )
                    return {
                        "resume_failed": True,
                        "error": "substrate_anchored_uuid_requires_uds",
                        "token_agent_uuid": token_agent_uuid,
                        "message": (
                            f"Agent {token_agent_uuid[:8]}... is substrate-"
                            f"anchored ({_claim.expected_launchd_label}). "
                            f"Token-based resume is not accepted over HTTP. "
                            f"Connect via the UNITARES_UDS_SOCKET path so the "
                            f"kernel can attest peer credentials. See "
 f"."
                        ),
                    }
        except Exception as exc:
            # A failed claims lookup still refuses a UUID last seen with a
            # claim (#2682); for any other UUID the error falls through to
            # the existing PATH 2.8 behavior rather than breaking the flow.
            from src.substrate.verification import known_substrate_claimed

            if known_substrate_claimed(token_agent_uuid):
                return _substrate_check_unavailable(
                    token_agent_uuid, "token_agent_uuid", "path2_8_token",
                )
            logger.warning(
                "[SUBSTRATE_HTTP_REJECT] gate raised for %s...: %s; falling "
                "through to existing PATH 2.8 (HTTP path unchanged)",
                token_agent_uuid[:8], exc, exc_info=True,
            )

        try:
            if await _agent_exists_in_postgres(token_agent_uuid):
                status = await _get_agent_status(token_agent_uuid)
                if status == "active":
                    agent_id = await _get_agent_id_from_metadata(token_agent_uuid) or token_agent_uuid
                    label = await _get_agent_label(token_agent_uuid)

                    # Rebind session in Redis + PG, unless the key is another
                    # agent's keyed id: that id stays that agent's (as in PATH 3).
                    from .stable_session import classify as _csid_kind
                    from .stable_session import verifies_for as _csid_verifies

                    _bind_key = not (
                        (
                            _csid_kind(session_key) == "keyed"
                            and not _csid_verifies(session_key, token_agent_uuid)
                        )
                        or oauth_bare_key_disallowed(session_key)
                    )
                    if _bind_key:
                        await _cache_session(session_key, token_agent_uuid, display_agent_id=agent_id)
                    try:
                        db = get_db()
                        identity = await db.get_identity(token_agent_uuid) if _bind_key else None
                        if identity:
                            _tok_info = attach_oauth_bind_ip_ua(
                                session_key,
                                {"agent_uuid": token_agent_uuid, "rebound_from_token": True},
                            )
                            _tok_created = await db.create_session(
                                session_id=session_key,
                                identity_id=identity.identity_id,
                                expires_at=datetime.now() + timedelta(hours=GovernanceConfig.SESSION_TTL_HOURS),
                                client_type="mcp",
                                client_info=_tok_info,
                            )
                            if not _tok_created:
                                await maybe_refresh_oauth_bind_ip_ua(
                                    db, session_key, identity.identity_id, _tok_info
                                )
                    except Exception as e:
                        logger.debug(f"[TOKEN_REBIND] PG session rebind failed (non-fatal): {e}")

                    logger.info(
                        f"[TOKEN_REBIND] Rebound {token_agent_uuid[:8]}... via direct agent lookup "
                        f"(session binding had expired)"
                    )
                    # A verified token named this agent: proof for credential
                    # issuance and for caller-proven write gates on both MCP
                    # and REST (the underlying session key may have been
                    # server-inferred before PATH 2.8 token_rebind took over).
                    _stamp_verified_token_proof(token_agent_uuid)
                    return {
                        "agent_id": agent_id,
                        "public_agent_id": agent_id,
                        "agent_uuid": token_agent_uuid,
                        "display_name": label,
                        "label": label,
                        "created": False,
                        "persisted": True,
                        "core_agent_row_status": status,
                        "source": "token_rebind",
                        "identity_resolution_outcome": "resumed",
                    }
                else:
                    logger.info(f"[TOKEN_REBIND] Agent {token_agent_uuid[:8]}... is {status}, not resumable")
        except Exception as e:
            logger.warning(f"[TOKEN_REBIND] Direct agent lookup failed: {e}")

        # Token was provided but agent not found/resumable — don't silently fork
        logger.warning(
            f"[IDENTITY] resume with token but agent {token_agent_uuid[:8]}... "
            f"not found or not active — refusing to create fork"
        )
        return {
            "resume_failed": True,
            "error": "resume_failed",
            "token_agent_uuid": token_agent_uuid,
            "message": (
                f"Continuity token references agent {token_agent_uuid[:8]}... "
                f"which is not active. Use force_new=true or onboard() to create a new identity."
            ),
        }

    # PATH 3 gate (#1319): a resume that was actively REJECTED by a hijack
    # guard must not decay into a fresh mint — the caller asked to be an
    # existing agent and was refused; minting here binds their write to a
    # phantom UUID nobody can ever resolve, with success:true masking the
    # refusal. Fail closed instead; the caller can re-onboard (force_new)
    # or rebind with agent_uuid plus continuity_token via identity(). A token
    # alone is refused. force_new callers never set the
    # reason (guards live inside the `not force_new` block), so ordinary
    # fresh onboards are untouched.
    if resume_rejected_reason is not None:
        # session_key rides the audit event's structured payload, not this
        # clear-text warning — its name trips CodeQL's clear-text-logging
        # heuristic (same convention as the PATH1 fingerprint warning above).
        logger.warning(
            "[PATH3_MINT_REFUSED] resume rejected (%s) "
            "— refusing silent PATH 3 mint (#1319)",
            resume_rejected_reason,
        )
        _audit_session_resolve_miss(
            session_key=session_key,
            reason=f"resume_rejected_{resume_rejected_reason}",
            resume=True,  # original caller intent; the guard flipped the local
            force_new=force_new,
            token_agent_uuid=token_agent_uuid,
            client_hint=client_hint,
            model_type=model_type,
        )
        return {
            "resume_failed": True,
            "error": "resume_rejected_hijack_guard",
            "reason": resume_rejected_reason,
            "session_key": session_key,
            "message": (
                f"Resume for session_key={session_key[:20]}... was rejected "
                f"by the identity hijack guard ({resume_rejected_reason}); "
                f"refusing to silently mint a fresh identity in its place. "
                f"Re-onboard with force_new=true (declaring parent_agent_id "
                f"if this continues prior work). If this is the same live "
                f"process, rebind with identity(agent_uuid=<uuid>, "
                f"continuity_token=<token>, resume=true)."
            ),
        }

    # PATH 3: Create new agent

    # UUID is the true identity (for lookup/persistence)
    # agent_id is human-readable label (model+date format, for display)
    agent_uuid = str(uuid.uuid4())

    # Mid-session mints are the fragmentation event, so make them LOUD.
    # A mint that carries a post-resume-miss spawn_reason means some caller
    # already believed it had an identity and we handed it a different one:
    # EISV trajectories restart, KG entries from one agent look like strangers'.
    # The 2026-07-01 incident was invisible precisely because this was silent.
    # An ordinary declared onboard (force_new with no post-miss reason) stays at
    # info — that mint is the caller's stated intent, not a surprise.
    if spawn_reason in _POST_RESUME_MISS_SPAWN_REASONS:
        logger.warning(
            "[MID_SESSION_MINT] Minting fresh UUID %s... after a resume miss "
            "(spawn_reason=%s, parent_declared=%s). No recoverable identity was "
            "found for this transport; any prior trajectory for this caller does "
            "NOT continue into this UUID.",
            agent_uuid[:8], spawn_reason, bool(parent_agent_id),
        )
        try:
            from src.audit_log import audit_logger as _audit
            _audit.log_session_resolve_miss_observed(
                session_key=session_key,
                resolution_source="path3_mint",
                reason=f"mid_session_mint_{spawn_reason}",
                resume=False,
                force_new=force_new,
                token_agent_uuid_present=bool(token_agent_uuid),
                client_hint=client_hint,
                model_type=model_type,
            )
        except Exception as e:
            logger.debug(f"[MID_SESSION_MINT] audit write failed (non-fatal): {e}")
    agent_id = _generate_agent_id(model_type, client_hint)
    # Auto-assign a cosmetic default label from client signals. The label is
    # NOT used for lookup (name-claim removed 2026-04-17); operators can
    # override later via set_agent_label / identity(name=X), at which point
    # the explicit path's own collision rename at persistence.py:467 applies.
    #
    # Appended with the UUID prefix for operator-facing disambiguation: the
    # auto-label stem ("claude_desktop-claude", "cursor-opus") is shared by
    # every session of the same client+model, so bare labels in dashboards
    # and logs can't tell 16 concurrent "claude_desktop-claude" agents apart.
    # The suffix is purely display — UUID remains the real identity key, so
    # adding it here does not re-introduce the lookup-by-name primitive.
    label = _generate_auto_label(model_type, client_hint)
    if label:
        label = f"{label}_{agent_uuid[:8]}"

    if persist:
        # Persist immediately to PostgreSQL
        try:
            db = get_db()

            # Create agent in PostgreSQL with UUID as key (label set atomically).
            # parent_agent_id / spawn_reason are the descriptive-stance lineage
            # declaration (identity ontology v2 §Worked examples). They arrive
            # from onboard(force_new=true, parent_agent_id=..., spawn_reason=...)
            # and must be persisted or the ontology's only earned cross-process
            # signal is theater — dogfood regression 2026-04-21.
            await db.upsert_agent(
                agent_id=agent_uuid,  # UUID is the primary key
                api_key="",  # Legacy field, not used
                status="active",
                label=label,  # Set auto-label at creation time
                parent_agent_id=parent_agent_id,
                spawn_reason=spawn_reason,
                thread_id=thread_id,
                thread_position=thread_position,
            )

            if label:
                logger.info(f"[AUTO_NAME] New agent '{label}' (uuid: {agent_uuid[:8]}...)")

            # Create identity record with agent_id (display name) in metadata
            identity_metadata = {
                "source": "identity_v2",
                "created_at": datetime.now().isoformat(),
                "public_agent_id": agent_id,
                "agent_id": agent_id,  # Human-readable label (model+date)
                "model_type": model_type,
                "client_hint": client_hint,
                "total_updates": 0,  # Initialize counter for persistence
            }
            if onboard_origin is not None:
                identity_metadata["onboard_origin"] = normalize_onboard_origin(
                    onboard_origin
                )
                if onboard_origin_basis is not None:
                    identity_metadata["onboard_origin_basis"] = (
                        normalize_onboard_origin_basis(onboard_origin_basis)
                    )
            if thread_id:
                identity_metadata["thread_id"] = thread_id
            if thread_position is not None:
                identity_metadata["thread_position"] = thread_position
                identity_metadata["node_index"] = thread_position
            if label:
                identity_metadata["label"] = label
                # Write-once record that the server chose this label, so
                # agent_signature can report it as label_source "auto" rather
                # than "claimed". Nothing updates it: a later claim changes
                # the label and leaves this behind, and upsert_identity merges
                # metadata, so later writes keep it.
                identity_metadata["auto_label"] = label
            await db.upsert_identity(
                agent_id=agent_uuid,
                api_key_hash="",
                parent_agent_id=parent_agent_id,
                spawn_reason=spawn_reason,
                metadata=identity_metadata,
            )

            # S21-b §1: hydrate the in-memory dict so require_registered_agent
            # sees this UUID in the same request that minted it. Without this,
            # the caller's next tool call gets "not registered" until the next
            # bulk reload (axiom-#3 violation H14, review pass-2).
            try:
                from src.agent_metadata_persistence import register_minted_agent_in_dict
                register_minted_agent_in_dict(
                    agent_uuid,
                    status="active",
                    label=label,
                    auto_label=label,
                    public_agent_id=agent_id,
                    parent_agent_id=parent_agent_id,
                    spawn_reason=spawn_reason,
                    thread_id=thread_id,
                    node_index=thread_position or 1,
                )
            except Exception as e:
                logger.warning(f"Eager dict hydration failed for {agent_uuid[:8]}: {e}")

            # Create session binding, unless the key is another agent's stable
            # id or already belongs to another agent in PostgreSQL (a force_new
            # mint that skipped PATH 1/2): binding it to this new uuid would
            # either record a mapping the resolver never uses or diverge Redis
            # from the durable PG session row.
            from .shared import _session_identities, make_client_session_id
            from .stable_session import classify as _csid_kind
            from .stable_session import verifies_for as _csid_verifies

            _foreign_stable_mint = (
                (_csid_kind(session_key) == "keyed" and not _csid_verifies(session_key, agent_uuid))
                or (
                    _csid_kind(session_key) == "legacy"
                    and session_key != f"agent-{str(agent_uuid).lower()[:12]}"
                )
            )
            _mem_entry = _session_identities.get(session_key)
            _mem_owner = (
                (_mem_entry.get("bound_agent_id") or _mem_entry.get("agent_uuid"))
                if isinstance(_mem_entry, dict)
                else None
            )
            _mem_mint_conflict = bool(_mem_owner and _mem_owner != agent_uuid)
            _pg_mint_conflict = False
            if force_new and not _foreign_stable_mint:
                try:
                    _existing_pg_sess = await db.get_session(session_key)
                    _existing_pg_owner = (
                        getattr(_existing_pg_sess, "agent_id", None)
                        if _pg_session_is_resumable(_existing_pg_sess)
                        else None
                    )
                    if _existing_pg_owner and _existing_pg_owner != agent_uuid:
                        _pg_mint_conflict = True
                except Exception:
                    if isinstance(session_key, str) and session_key.startswith("oauth:"):
                        _pg_mint_conflict = True
                if not _pg_mint_conflict and _pg_session_primary_enabled():
                    _get_binding_fn = getattr(db, "get_session_binding", None)
                    if callable(_get_binding_fn):
                        try:
                            _binding_res = _get_binding_fn(session_key)
                            _existing_pg_binding = (
                                await asyncio.wait_for(_binding_res, timeout=_PG_READ_TIMEOUT)
                                if inspect.isawaitable(_binding_res)
                                else _binding_res
                            )
                            if isinstance(_existing_pg_binding, dict):
                                _existing_binding_owner = _existing_pg_binding.get("agent_uuid")
                                if (
                                    _existing_binding_owner
                                    and str(_existing_binding_owner) != agent_uuid
                                ):
                                    _pg_mint_conflict = True
                        except Exception:
                            # Fail closed on core.session_bindings lookup error/timeout
                            # so persisted force_new cannot overwrite an unseen live lazy binding.
                            _pg_mint_conflict = True
            from ..context import (
                get_csid_injected_source,
                get_csid_transport_injected,
                get_session_resolution_source,
                get_session_signals,
            )
            _res_signals = get_session_signals()
            _res_source = get_session_resolution_source()
            if (
                get_csid_transport_injected()
                and get_csid_injected_source() in ("pinned_onboard_session", "oauth_client_id")
            ):
                _res_source = get_csid_injected_source()
            _is_oauth_mint_fallback = str(session_key or "").startswith("oauth:") or (
                _res_source == "pinned_onboard_session"
                and bool(getattr(_res_signals, "oauth_client_id", None))
            )
            _bind_mint_key = not (
                _foreign_stable_mint
                or _pg_mint_conflict
                or _mem_mint_conflict
                or oauth_bare_key_disallowed(session_key)
            )
            _persist_mint_key = (
                session_key
                if _bind_mint_key
                else (
                    make_client_session_id(agent_uuid)
                    if _is_oauth_mint_fallback
                    else None
                )
            )
            identity = await db.get_identity(agent_uuid) if _persist_mint_key else None
            if identity:
                await db.create_session(
                    session_id=_persist_mint_key,
                    identity_id=identity.identity_id,
                    expires_at=datetime.now() + timedelta(hours=GovernanceConfig.SESSION_TTL_HOURS),
                    client_type="mcp",
                    client_info=attach_oauth_bind_ip_ua(
                        _persist_mint_key,
                        {"agent_uuid": agent_uuid, "agent_id": agent_id},
                    ),
                )

            # Cache in Redis (session -> UUID + display agent_id).
            # mint_guard=True: PATH 3 must not silently overwrite an
            # existing live binding for the same session_key (S21-a).
            if _persist_mint_key:
                _persist_cache_outcome = await _cache_session(
                    _persist_mint_key, agent_uuid, display_agent_id=agent_id,
                    label=label,
                    spawn_reason=spawn_reason,
                    mint_guard=True,
                )
                _own_persist_key = make_client_session_id(agent_uuid)
                if (
                    _persist_cache_outcome == "blocked"
                    and _persist_mint_key != _own_persist_key
                ):
                    if identity:
                        await db.create_session(
                            session_id=_own_persist_key,
                            identity_id=identity.identity_id,
                            expires_at=datetime.now() + timedelta(hours=GovernanceConfig.SESSION_TTL_HOURS),
                            client_type="mcp",
                            client_info=attach_oauth_bind_ip_ua(
                                _own_persist_key,
                                {"agent_uuid": agent_uuid, "agent_id": agent_id},
                            ),
                        )
                    await _cache_session(
                        _own_persist_key, agent_uuid, display_agent_id=agent_id,
                        label=label,
                        spawn_reason=spawn_reason,
                        mint_guard=True,
                    )

            logger.info(f"Created new agent: {agent_id} (uuid: {agent_uuid[:8]}...)")

            result = {
                "agent_id": agent_id,   # Human-readable (model+date). UUID for lookup is agent_uuid.
                "public_agent_id": agent_id,
                "agent_uuid": agent_uuid,
                "display_name": label,
                "label": label,
                "created": True,
                "persisted": True,
                "core_agent_row_status": "active",
                "source": "created",
                "spawn_reason": spawn_reason,
                "thread_id": thread_id,
                "thread_position": thread_position,
                "identity_resolution_outcome": _created_identity_outcome(
                    force_new=force_new,
                    spawn_reason=spawn_reason,
                ),
            }
            return result

        except Exception as e:
            logger.warning(f"Failed to persist new agent: {e}")
            # Fall through to memory-only path

    # Lazy creation: just cache in Redis, don't write to PostgreSQL.
    # mint_guard=True: PATH 3 lazy mint must not silently overwrite an
    # existing live binding for the same session_key (S21-a). When session_key
    # is another agent's stable id, a disallowed bare oauth:* key, a bare
    # oauth:* key already owned by another agent in PG (so a non-strict retry
    # after Redis eviction cannot overwrite the PG owner's shared key), or
    # already owned in memory/Redis, cache under the new agent's own stable id
    # through _cache_session (recording the bind fingerprint) so
    # ensure_agent_persisted finds it (#2707).
    from .stable_session import classify as _csid_kind
    from .stable_session import verifies_for as _csid_verifies
    from .shared import make_client_session_id, _session_identities

    _own_lazy_key = make_client_session_id(agent_uuid)
    _foreign_stable_session = (
        (_csid_kind(session_key) == "keyed" and not _csid_verifies(session_key, agent_uuid))
        or (
            _csid_kind(session_key) == "legacy"
            and session_key != f"agent-{str(agent_uuid).lower()[:12]}"
        )
    )
    _pg_lazy_conflict = False
    if (
        not _foreign_stable_session
        and not oauth_bare_key_disallowed(session_key)
        and isinstance(session_key, str)
        and session_key.startswith("oauth:")
    ):
        try:
            _existing_pg_sess = await get_db().get_session(session_key)
            _existing_pg_owner = (
                getattr(_existing_pg_sess, "agent_id", None)
                if _pg_session_is_resumable(_existing_pg_sess)
                else None
            )
            if _existing_pg_owner and _existing_pg_owner != agent_uuid:
                _pg_lazy_conflict = True
        except Exception:
            # Fail closed when PostgreSQL ownership cannot be verified so a
            # lazy retry cannot claim a shared bare oauth:* slot over an
            # unseen PG owner after Redis eviction.
            _pg_lazy_conflict = True
    _lazy_cache_key = (
        _own_lazy_key
        if (
            _foreign_stable_session
            or oauth_bare_key_disallowed(session_key)
            or _pg_lazy_conflict
        )
        else session_key
    )
    _lazy_outcome = await _cache_session(
        _lazy_cache_key, agent_uuid, display_agent_id=agent_id, label=label,
        spawn_reason=spawn_reason,
        mint_guard=True,
    )
    _retry_outcome: Optional[str] = None
    _cached_after = _session_identities.get(_lazy_cache_key)
    if (
        _lazy_cache_key != _own_lazy_key
        and not (
            _lazy_outcome != "blocked"
            and isinstance(_cached_after, dict)
            and (_cached_after.get("bound_agent_id") or _cached_after.get("agent_uuid")) == agent_uuid
        )
    ):
        _retry_outcome = await _cache_session(
            _own_lazy_key, agent_uuid, display_agent_id=agent_id, label=label,
            spawn_reason=spawn_reason,
            mint_guard=True,
        )
    if _lazy_outcome == "blocked" and (
        _lazy_cache_key == _own_lazy_key or _retry_outcome == "blocked"
    ):
        logger.warning(
            "[IDENTITY] Lazy bind refused (blocked) for session_key=%s... — "
            "propagating retryable failure instead of reporting created=True",
            session_key[:20],
        )
        return {
            "created": False,
            "persisted": False,
            "error": "session_bind_unavailable",
            "reason": "session_bind_blocked",
            "retryable": True,
            "session_key": session_key,
            "message": (
                "Could not establish a durable session binding (storage write "
                "blocked or unavailable under fail-closed guard). Retry once "
                "PostgreSQL is reachable."
            ),
        }
    for _lazy_key in (_lazy_cache_key, _own_lazy_key):
        _mem_lazy = _session_identities.get(_lazy_key)
        if (
            isinstance(_mem_lazy, dict)
            and (_mem_lazy.get("bound_agent_id") or _mem_lazy.get("agent_uuid")) == agent_uuid
        ):
            if model_type is not None:
                _mem_lazy["model_type"] = model_type
            if client_hint is not None:
                _mem_lazy["client_hint"] = client_hint
    logger.debug(f"Created new agent (lazy): {agent_id} (uuid: {agent_uuid[:8]}...) label={label}")

    result = {
        "agent_id": agent_id,   # Human-readable (model+date). UUID for lookup is agent_uuid.
        "public_agent_id": agent_id,
        "agent_uuid": agent_uuid,
        "display_name": label,
        "label": label,
        "created": True,
        "persisted": False,
        "source": "memory_only",
        "spawn_reason": spawn_reason,
        "identity_resolution_outcome": _created_identity_outcome(
            force_new=force_new,
            spawn_reason=spawn_reason,
        ),
    }
    return result


# resolve_by_name_claim and _audit_identity_claim removed 2026-04-17.
# Name is now a cosmetic label set at agent creation or via set_agent_label;
# identity resolution goes through cryptographic signals only (UUID, token,
# or explicit session binding). Label-based resume was removed because
# non-unique labels let distinct sessions collide on one UUID.
