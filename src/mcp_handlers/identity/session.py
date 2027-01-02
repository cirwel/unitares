"""
Session key derivation, fingerprinting, and onboard pin operations.

Leaf module — no imports from stateful identity_* sub-modules. The pure
``src.identity.lineage_semantics`` registry is safe here.
"""

from __future__ import annotations

from typing import Optional, Dict, Any
from datetime import datetime
import asyncio
import inspect
import os
import hashlib
import base64
import hmac
import secrets
import json
import re
import time

from src.logging_utils import get_logger
from src.identity.lineage_semantics import DISPATCHED_CHILD_SPAWN_REASONS

logger = get_logger(__name__)

_S1_DEPRECATION_SUNSET = "2026-Q4"  # operator-set placeholder; see s1 doc §11
_PIN_TTL = 1800  # 30 minutes — refresh on use
# Tight dispatch-path read budget — anyio task group or saturated DB pool must
# degrade to cold-miss rather than stalling the MCP request pipeline. See
# CLAUDE.md "anyio-asyncio Conflict" and _load_binding_from_redis.
_PIN_REDIS_TIMEOUT = 0.5
_ONBOARD_PIN_PG_READ_TIMEOUT = 0.5
_ONBOARD_PIN_PG_WRITE_TIMEOUT = 2.0
_PIN_PG_TIMEOUT = _ONBOARD_PIN_PG_WRITE_TIMEOUT


def _session_redis_enabled() -> bool:
    """Whether optional Redis caching is configured and enabled."""
    try:
        from src.cache.redis_client import is_redis_enabled
        return bool(is_redis_enabled())
    except Exception:
        return False


def _session_pg_shadow_enabled() -> bool:
    try:
        from config.governance_config import session_mirror_shadow_enabled
        return bool(session_mirror_shadow_enabled())
    except Exception:
        return True


def _session_pg_apply_enabled() -> bool:
    try:
        from config.governance_config import session_mirror_apply_enabled
        return bool(session_mirror_apply_enabled())
    except Exception:
        return True
# S1-a (2026-04-24): shrunk from 30 days to 1 hour as part of continuity_token
# retirement-via-narrowing.
# TTL-only is not process-instance binding; this is honestly "performative, narrowed".
# A′ (PID/nonce binding) is the follow-on for actual earned process-scope.
_CONTINUITY_TTL = 3600  # 1 hour
# S1-a (2026-04-29): clock-skew tolerance applied at resolve_continuity_token.
# 30s is the typical upper bound of well-managed NTP drift on the public
# internet; bounded below by min TTL (60s) so it can't swallow a whole token's
# validity. Surfaced by s1 doc §7.2 as a new code path under the shrunk TTL —
# a 1s-fast caller would otherwise repeatedly invalidate fresh tokens.
_CLOCK_SKEW_TOLERANCE = 30
_OWNERSHIP_PROOF_VERSION = 1  # bump to 2 when A′ lands; to 3 when R1-composite ships
_MAX_CLIENT_SESSION_ID_LENGTH = 256
_CLIENT_SESSION_ID_SAFE_RE = re.compile(r"[^A-Za-z0-9_.:@-]")
_CLIENT_SESSION_ID_HAS_ALNUM_RE = re.compile(r"[A-Za-z0-9]")


def normalize_client_session_id(value: Any) -> Optional[str]:
    """Return a bounded, safe explicit client session id or None.

    Explicit IDs are caller-controlled and can reach cache/database keys before
    deeper identity resolution. Keep derivation honest: whitespace-only values
    are not proof signals, overlong values are bounded, and path/control shapes
    are reduced to inert key text.
    """
    if value is None:
        return None

    explicit = str(value).strip()
    if not explicit:
        return None

    if len(explicit) > _MAX_CLIENT_SESSION_ID_LENGTH:
        logger.warning(
            "[SECURITY] client_session_id too long (%s chars), truncating",
            len(explicit),
        )
        explicit = explicit[:_MAX_CLIENT_SESSION_ID_LENGTH]

    sanitized = _CLIENT_SESSION_ID_SAFE_RE.sub("_", explicit)
    sanitized = re.sub(r"\.{2,}", "_", sanitized)
    if not _CLIENT_SESSION_ID_HAS_ALNUM_RE.search(sanitized):
        return None

    if sanitized != explicit:
        logger.warning(
            "[SECURITY] client_session_id sanitized "
            "(input_length=%s, output_length=%s)",
            len(explicit),
            len(sanitized),
        )
    return sanitized


# Keys session_id_reference(). Random per process, so a reference is opaque
# to anyone outside the server: it cannot be computed from a guessed id.
_SESSION_REFERENCE_KEY = secrets.token_bytes(32)


def session_id_reference(value: Any) -> Optional[str]:
    """A display form of a session id that cannot be used as one.

    A client_session_id is a bearer credential: whoever presents it acts as
    the session it names. Diagnostics that show other sessions show this
    instead. It reveals no character of the id, and it is keyed with a secret
    held only by this process, so it is no oracle for guessing ids offline.
    References are stable for the life of the process, which is enough to tell
    rows apart and to follow one session across calls.
    """
    if not value:
        return None
    digest = hmac.new(_SESSION_REFERENCE_KEY, str(value).encode("utf-8"), hashlib.sha256)
    return "ref-" + digest.hexdigest()[:16]


def normalize_client_session_id_argument(arguments: Dict[str, Any]) -> Optional[str]:
    """Normalize ``arguments['client_session_id']`` in place."""
    normalized = normalize_client_session_id(arguments.get("client_session_id"))
    if normalized:
        arguments["client_session_id"] = normalized
    else:
        arguments.pop("client_session_id", None)
    return normalized


def continuity_token_support_status() -> Dict[str, Any]:
    """Return continuity token support details for diagnostics."""
    from src.continuity_secret import resolve

    resolved = resolve()
    if resolved is None:
        return {"enabled": False, "secret_source": None}
    return {
        "enabled": True,
        "secret_source": resolved[1],
        "ownership_proof_version": _OWNERSHIP_PROOF_VERSION,
    }


def build_token_deprecation_block(
    *,
    used_token_for_resume: bool,
    token_issued_at: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """Return a deprecation-warning dict for cross-instance resume, or None.

    S1-a (2026-04-24): onboard() called with continuity_token (without
    force_new=true) is the retired cross-process-instance resume path. During
    the grace period the server still accepts these but emits a warning in
    the response so callers can migrate.

    Intra-session uses (mid-session identity() rebind, request auth via
    continuity_token on process_agent_update, etc.) are NOT deprecated —
    they're role (3) from s1 doc §1, the anti-hijack proof-of-ownership
    surface that Part-C relies on.

    Args:
        used_token_for_resume: True iff onboard was called with
            continuity_token and without force_new=true.
        token_issued_at: Token's `iat` claim. Optional; carried through for
            grace-period telemetry if the caller has it handy.
    """
    if not used_token_for_resume:
        return None
    block: Dict[str, Any] = {
        "field": "continuity_token",
        "severity": "warning",
        "message": (
            "cross-process-instance resume via continuity_token is deprecated; "
            "declare lineage via parent_agent_id on force_new=true. "
 "."
        ),
        "sunset": _S1_DEPRECATION_SUNSET,
    }
    if token_issued_at is not None:
        block["token_issued_at"] = int(token_issued_at)
    return block


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _b64url_decode(data: str) -> bytes:
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + padding)


def _get_continuity_secret() -> Optional[bytes]:
    """Get the HMAC secret used for continuity tokens (see src/continuity_secret.py)."""
    from src.continuity_secret import resolve

    resolved = resolve()
    return resolved[0] if resolved else None


def get_continuity_secret() -> Optional[bytes]:
    """Public accessor for the HMAC secret used for continuity tokens and grants."""
    return _get_continuity_secret()


_SID_KEY_DOMAIN = b"unitares.token.sid.v1"
_SID_AAD = b"unitares.continuity_token.esid"
_SID_NONCE_BYTES = 12


def _sid_key(secret: bytes) -> bytes:
    return hmac.new(secret, _SID_KEY_DOMAIN, hashlib.sha256).digest()


def _seal_sid(secret: bytes, client_session_id: str) -> str:
    """Encrypt a session id for a token payload (AES-256-GCM, key from the
    continuity secret). The token's payload is only base64, so a plaintext
    ``sid`` let anyone holding a token, expired or not, read the keyed
    session id out of it and present that id directly, which never expires.
    Rotating the continuity key rotates this key with it."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    nonce = secrets.token_bytes(_SID_NONCE_BYTES)
    sealed = AESGCM(_sid_key(secret)).encrypt(nonce, client_session_id.encode(), _SID_AAD)
    return _b64url_encode(nonce + sealed)


def _open_sid(secret: bytes, esid: object) -> Optional[str]:
    """The session id sealed by ``_seal_sid``, or None if absent or invalid."""
    if not esid or not isinstance(esid, str):
        return None
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        raw = _b64url_decode(esid)
        nonce, sealed = raw[:_SID_NONCE_BYTES], raw[_SID_NONCE_BYTES:]
        if len(nonce) != _SID_NONCE_BYTES or not sealed:
            return None
        return AESGCM(_sid_key(secret)).decrypt(nonce, sealed, _SID_AAD).decode()
    except Exception:
        return None


EXPIRED_TOKENS_ENV = "UNITARES_EXPIRED_TOKENS"
_EXPIRED_TOKEN_MODES = ("log", "refuse")
_warned_bad_expired_mode = False


def expired_token_mode() -> str:
    """``UNITARES_EXPIRED_TOKENS``: ``log`` (default) or ``refuse``.

    ``log`` keeps today's behaviour for a token whose ``exp`` has passed and
    logs ``[EXPIRED_TOKEN]`` for each one, so the operator can see who still
    presents one before switching. ``refuse`` makes an expired token prove
    nothing at any route that reads an agent from a token
    (``proven_token_agent_uuid``). Any other value is read as ``refuse``.
    """
    global _warned_bad_expired_mode
    raw = os.environ.get(EXPIRED_TOKENS_ENV, "log").strip().lower() or "log"
    if raw in _EXPIRED_TOKEN_MODES:
        return raw
    if not _warned_bad_expired_mode:
        _warned_bad_expired_mode = True
        logger.warning(
            "[EXPIRED_TOKEN] %s=%r is not log or refuse; treating it as refuse",
            EXPIRED_TOKENS_ENV, raw,
        )
    return "refuse"


def token_is_expired(token: object, *, now: Optional[int] = None) -> Optional[bool]:
    """True/False for a token that verifies; None for one that does not."""
    if not token or not isinstance(token, str):
        return None
    try:
        payload = _decode_token_payload(token)
    except Exception:
        return None
    if payload is None:
        return None
    return _payload_expired(payload, now=now)


def _payload_expired(payload: Dict[str, Any], *, now: Optional[int] = None) -> bool:
    current = int(time.time()) if now is None else int(now)
    exp = _token_exp_claim(payload, current)
    return exp is None or exp + _CLOCK_SKEW_TOLERANCE < current


EXPIRED_TOKEN_REFUSAL_REASON = "continuity_token_expired"
EXPIRED_TOKEN_REFUSAL_MESSAGE = (
    "continuity_token has expired, so it no longer proves this agent_uuid. "
    "Resume with your saved client_session_id: "
    "identity(resume=true, client_session_id=<saved id>), without agent_uuid "
    "or continuity_token. Then store the fresh continuity_token it returns."
)
EXPIRED_TOKEN_REFUSAL_HINT = (
    "Tokens last one hour. Keep the client_session_id from onboard in the "
    "anchor and resume by it after a gap."
)


def token_expired_for_agent(token: object, agent_uuid: object) -> bool:
    """True when ``token`` verifies, names ``agent_uuid`` and has expired:
    the case a PATH 0 refusal should name as ``continuity_token_expired``."""
    if not token or not agent_uuid:
        return False
    try:
        payload = _decode_token_payload(str(token))
    except Exception:
        return False
    if payload is None or payload.get("aid") != agent_uuid:
        return False
    return _payload_expired(payload)


def proven_token_agent_uuid(token: object, *, route: str) -> Optional[str]:
    """The agent a continuity token proves, under the one freshness rule.

    Every route that binds a session or vouches for an agent from a token's
    ``aid`` reads it through here, so the token's lifetime means the same
    thing everywhere. A token that does not verify proves nothing. One that
    verifies but has expired (or has an unreadable ``exp``) proves its agent
    in ``log`` mode, with an ``[EXPIRED_TOKEN]`` line naming ``route``, and
    proves nothing in ``refuse`` mode. ``extract_token_agent_uuid`` stays the
    expiry-blind primitive for telemetry and for callers that check freshness
    themselves (``recertify_strong_tier``).
    """
    if not token:
        return None
    # One decode for both the agent and the expiry, so the two cannot
    # disagree: a second verification that failed would read as "not
    # expired" and let the token through in refuse mode.
    try:
        payload = _decode_token_payload(str(token))
    except Exception:
        return None
    if payload is None:
        return None
    aid = payload.get("aid")
    if not aid or not isinstance(aid, str):
        return None
    if not _payload_expired(payload):
        return aid
    mode = expired_token_mode()
    logger.warning(
        "[EXPIRED_TOKEN] route=%s agent=%s... mode=%s: an expired continuity_token "
        "named this agent%s",
        route, aid[:8], mode, "; refused" if mode == "refuse" else "; still accepted",
    )
    return None if mode == "refuse" else aid


def create_continuity_token(
    agent_uuid: str,
    client_session_id: str,
    *,
    model_type: Optional[str] = None,
    client_hint: Optional[str] = None,
    ttl_seconds: int = _CONTINUITY_TTL,
) -> Optional[str]:
    """Create a signed continuity token for robust session resumption.

    ``ttl_seconds`` can shorten a token's life, never lengthen it past
    ``_CONTINUITY_TTL``: ``_token_exp_claim`` treats any ``exp`` further ahead
    than that as one this server did not issue.
    """
    secret = _get_continuity_secret()
    if not secret or not client_session_id or not agent_uuid:
        return None

    now = int(time.time())
    payload = {
        "v": 1,
        "opv": _OWNERSHIP_PROOF_VERSION,  # S1-a: forward-compat ownership-proof schema version
        # The session id is sealed, not readable: an expired token must not
        # hand its holder a session id that outlives the token (see
        # ``_seal_sid``). Only this server can open it, and only through
        # ``resolve_continuity_token``, which checks ``exp`` first.
        "esid": _seal_sid(secret, str(client_session_id)),
        "aid": str(agent_uuid),
        "mf": _normalize_pin_model_type(model_type),
        "ch": _normalize_pin_client_hint(client_hint),
        "iat": now,
        "exp": now + min(_CONTINUITY_TTL, max(60, int(ttl_seconds))),
    }
    payload_json = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
    payload_b64 = _b64url_encode(payload_json)
    sig_b64 = _b64url_encode(hmac.new(secret, payload_b64.encode(), hashlib.sha256).digest())
    return f"v1.{payload_b64}.{sig_b64}"


def _decode_token_payload(token: str) -> Optional[Dict[str, Any]]:
    """Verify a continuity token's HMAC and return its decoded payload.

    Single source of truth for token decoding. `extract_token_iat` and
    `extract_token_exp` go through this so a token presented to both
    accessors is signature-verified exactly once per call.

    Does NOT check expiry — callers needing freshness must consult the
    `exp` claim themselves (or use `resolve_continuity_token`).
    """
    if not token or not isinstance(token, str):
        return None
    secret = _get_continuity_secret()
    if not secret:
        return None
    try:
        version, payload_b64, sig_b64 = token.split(".", 2)
        if version != "v1":
            return None
        expected_sig = _b64url_encode(hmac.new(secret, payload_b64.encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(expected_sig, sig_b64):
            return None
        payload = json.loads(_b64url_decode(payload_b64).decode())
        if not isinstance(payload, dict):
            return None
        return payload
    except Exception:
        return None


def _as_int(value: Any) -> Optional[int]:
    """A timestamp claim as decoded from JSON, or None unless it is an integer.

    ``create_continuity_token`` writes ``iat``/``exp`` as integers, so a float
    (whole or not, finite or not), a string, or a bool is not a claim this
    server wrote. Rejecting them, rather than coercing with ``int()``, keeps
    1.5 from reading as 1 and ``true`` from reading as 1.
    """
    return value if type(value) is int else None


def _token_exp_claim(payload: Dict[str, Any], now: int) -> Optional[int]:
    """The payload's ``exp`` claim, or None when it is unreadable.

    Unreadable means missing, not an integer (see ``_as_int``), or further
    ahead of ``now`` than any token this server mints: ``create_continuity_token``
    never sets ``exp`` more than ``_CONTINUITY_TTL`` past ``iat``, and the clock
    skew tolerance covers a minting clock that ran ahead. ``resolve_continuity_token``
    refuses a token with an unreadable ``exp`` and ``continuity_token_freshness``
    reports it as expired, so both read the claim through this one function.
    """
    exp = _as_int(payload.get("exp"))
    if exp is None or exp - now > _CONTINUITY_TTL + _CLOCK_SKEW_TOLERANCE:
        return None
    return exp


def extract_token_iat(token: str) -> Optional[int]:
    """Extract the `iat` (issued-at) claim from a continuity token.

    Signature-verified like `extract_token_agent_uuid`; does NOT check expiry.
    Returned for grace-period telemetry under S1-a — callers need `iat`
    to compute token lifetime at accept-time. None when the claim is
    missing or not an integer.
    """
    payload = _decode_token_payload(token)
    if payload is None:
        return None
    return _as_int(payload.get("iat"))


def extract_token_exp(token: str) -> Optional[int]:
    """Extract the `exp` (expiry) claim from a continuity token.

    Symmetric with `extract_token_iat`: signature-verified, does NOT check
    whether the token has actually expired. Callers wanting that should use
    `resolve_continuity_token`. This accessor exists so observation-only
    instrumentation can record token lifetime / observed-staleness even on
    tokens that resolution rejected. None when the claim is missing or not an
    integer; unlike ``_token_exp_claim`` it applies no upper bound, so it
    reports what the token claims.
    """
    payload = _decode_token_payload(token)
    if payload is None:
        return None
    return _as_int(payload.get("exp"))


def continuity_token_freshness(
    token: str, *, now: Optional[int] = None
) -> Optional[Dict[str, Any]]:
    """Report a signature-verified token's age and expiry, without enforcing it.

    Observation only. Whether PATH 0 accepts an expired token as ownership
    proof is decided by ``proven_token_agent_uuid`` and
    ``UNITARES_EXPIRED_TOKENS`` (``log`` accepts and logs it, ``refuse``
    refuses it). This helper feeds the count of who presents expired tokens
    and tells the caller; it never changes acceptance.

    Returns None when the token does not verify. ``expired`` applies the same
    clock-skew tolerance ``resolve_continuity_token`` uses, and, like it,
    treats a missing or unreadable ``exp`` as expired: one that is not an
    integer, or that lies further ahead than any token this server mints
    (``_token_exp_claim``). An unreadable ``exp`` is reported as
    ``token_exp`` None, and an ``iat`` that is not an integer as
    ``token_iat`` None.
    """
    payload = _decode_token_payload(token)
    if payload is None:
        return None
    current = int(time.time()) if now is None else int(now)

    iat = _as_int(payload.get("iat"))
    exp = _token_exp_claim(payload, current)
    expired = exp is None or exp + _CLOCK_SKEW_TOLERANCE < current
    return {
        "token_iat": iat,
        "token_exp": exp,
        "token_age_seconds": max(0, current - iat) if iat is not None else None,
        "expired": expired,
        "seconds_past_exp": (current - exp) if expired and exp is not None else None,
    }


def extract_token_agent_uuid(token: str) -> Optional[str]:
    """Extract agent UUID from a continuity token after signature verification.

    This does NOT check expiry: it only reads which agent a verified token
    names. It is not a proof of ownership on its own. Every route that binds
    or resumes an agent from a token reads it through
    ``proven_token_agent_uuid``, which applies the one freshness rule
    (``UNITARES_EXPIRED_TOKENS``: ``log`` accepts and logs an expired token,
    ``refuse`` refuses it). The remaining callers check freshness first,
    with ``resolve_continuity_token``, and use this only to read the ``aid``.

    Routes through `_decode_token_payload` (like `extract_token_iat`/`_exp`) so
    the HMAC/version/decode verify lives in exactly one place.
    """
    payload = _decode_token_payload(token)
    if payload is None:
        return None
    aid = payload.get("aid")
    if not aid or not isinstance(aid, str):
        return None
    return aid


def extract_token_agent_uuid_safe(token: object) -> Optional[str]:
    """Best-effort `extract_token_agent_uuid`: None for falsy or invalid input.

    Expiry-blind like ``extract_token_agent_uuid``. Binding routes do not use
    it: they read a token's agent through ``proven_token_agent_uuid``. Its
    callers check freshness first and need only "token → agent UUID, or
    None" without exception handling at the call site.
    """
    if not token:
        return None
    try:
        return extract_token_agent_uuid(str(token))
    except Exception:
        return None


def resolve_continuity_token(
    token: str,
    *,
    model_type: Optional[str] = None,
    user_agent: Optional[str] = None,
) -> Optional[str]:
    """Verify and resolve continuity token to client_session_id.

    Refuses an expired token and one whose ``exp`` is unreadable
    (``_token_exp_claim``), so a signed but absurd ``exp`` never reads as
    "never expires".
    """
    if not token or not isinstance(token, str):
        return None
    secret = _get_continuity_secret()
    if not secret:
        return None

    try:
        version, payload_b64, sig_b64 = token.split(".", 2)
        if version != "v1":
            return None

        expected_sig = _b64url_encode(hmac.new(secret, payload_b64.encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(expected_sig, sig_b64):
            return None

        payload = json.loads(_b64url_decode(payload_b64).decode())
        if not isinstance(payload, dict):
            return None
        current = int(time.time())
        exp = _token_exp_claim(payload, current)
        if exp is None or exp + _CLOCK_SKEW_TOLERANCE < current:
            return None

        sid = _open_sid(secret, payload.get("esid"))
        if sid is None:
            # A token minted before session ids were sealed. It still has to
            # be unexpired (checked above), so this branch closes by itself
            # one TTL after deploy.
            sid = payload.get("sid")
        if not sid or not isinstance(sid, str):
            return None

        expected_model = _normalize_pin_model_type(model_type, user_agent)
        token_model = payload.get("mf")
        if expected_model and token_model and token_model != expected_model:
            return None

        return sid
    except Exception:
        return None


def recertify_strong_tier(token: object, proposer_uuid: object) -> bool:
    """Governed-effect §7 server-side strong-tier re-certification.

    Returns ``True`` iff ``token`` is a valid, UNEXPIRED continuity token whose
    ``aid`` claim equals ``proposer_uuid`` — i.e. the proposer cryptographically
    proves a ``continuity_token``-sourced identity, which is in
    ``_STRONG_IDENTITY_SOURCES`` (``updates.phases``) and so maps to the
    ``strong`` tier. Every other input — missing/blank token or proposer, a
    malformed/tampered token, an expired token, or an ``aid`` that does not
    match the claimed proposer — returns ``False`` so the §7 gate fails CLOSED.

    This is the single source of the §7 security invariant: "fresh HMAC AND
    aid == claimed proposer." It is deliberately built from the canonical token
    primitives rather than the full transport identity-resolution pipeline —
    a fresh transport resolution stamps ``server_inferred`` → weak (the trap
    that would block every effect). Reusing the primitives keeps the
    HMAC/secret/expiry logic single-sourced so a future caller cannot
    re-derive the gate wrong (``extract_*`` alone drops the expiry check;
    ``resolve_*`` alone returns ``sid`` and ignores ``aid``).

    Freshness IS required here: an ``agent_spawn`` is irreversible, so
    ``resolve_continuity_token`` (HMAC + ``exp``) gates it — NOT the
    resume-after-idle ``extract_token_agent_uuid`` path that intentionally
    skips expiry.
    """
    if not token or not isinstance(token, str):
        return False
    if not proposer_uuid or not isinstance(proposer_uuid, str):
        return False
    # Freshness + signature: resolve_continuity_token verifies the HMAC AND the
    # `exp` claim (returns None on either failure). Its return value is the
    # `sid`, which we deliberately discard — the §7 binding is on `aid`.
    if resolve_continuity_token(token) is None:
        return False
    # Ownership binding: the token must attest the CLAIMED proposer, closing the
    # confused-deputy path (present A's token while claiming proposer=B).
    aid = extract_token_agent_uuid(token)
    return bool(aid) and aid == proposer_uuid


def _normalize_pin_client_hint(client_hint: Optional[str]) -> Optional[str]:
    """Normalize client hint for scoped pin keys."""
    if not client_hint:
        return None
    normalized = str(client_hint).strip().lower().replace("-", "_").replace(" ", "_")
    return normalized or None


def _normalize_pin_model_type(
    model_type: Optional[str],
    user_agent: Optional[str] = None,
) -> Optional[str]:
    """Normalize model family for scoped pin keys.

    Falls back to coarse user-agent inference when explicit model_type is absent.
    """
    raw = (model_type or "").strip().lower()

    # Coarse UA fallback keeps pinning deterministic without importing identity resolution.
    if not raw and user_agent:
        ua = user_agent.lower()
        if "codex" in ua or "chatgpt" in ua or "openai" in ua or "gpt" in ua:
            raw = "gpt"
        elif "claude" in ua or "anthropic" in ua:
            raw = "claude"
        elif "gemini" in ua or "google" in ua:
            raw = "gemini"
        elif re.search(r"(?<![a-z0-9])(grok|xai)(?![a-z0-9])", ua):
            raw = "grok"
        elif "llama" in ua:
            raw = "llama"

    if not raw:
        return None

    normalized = raw.replace("-", "_").replace(".", "_")
    if "claude" in normalized:
        return "claude"
    if "gemini" in normalized:
        return "gemini"
    if "gpt" in normalized or "chatgpt" in normalized or "codex" in normalized or "openai" in normalized:
        return "gpt"
    if re.search(r"(?<![a-z0-9])(grok|xai)(?![a-z0-9])", normalized):
        return "grok"
    if "llama" in normalized:
        return "llama"
    if "composer" in normalized or "cursor" in normalized:
        return "composer"
    return normalized


def _build_pin_fingerprint_candidates(
    base_fingerprint: str,
    *,
    client_hint: Optional[str] = None,
    model_type: Optional[str] = None,
    user_agent: Optional[str] = None,
    include_unscoped_fallback: bool = True,
) -> list[str]:
    """Build pin-key candidates ordered from most to least specific."""
    if not base_fingerprint:
        return []

    client = _normalize_pin_client_hint(client_hint)
    model = _normalize_pin_model_type(model_type, user_agent)
    candidates: list[str] = []

    if client and model:
        candidates.append(f"{base_fingerprint}|{client}|{model}")
    if client:
        candidates.append(f"{base_fingerprint}|{client}")
    if model:
        candidates.append(f"{base_fingerprint}|{model}")
    if include_unscoped_fallback:
        candidates.append(base_fingerprint)

    # Preserve order while deduplicating
    seen = set()
    ordered = []
    for item in candidates:
        if item not in seen:
            seen.add(item)
            ordered.append(item)
    return ordered


# Sources that resolve to a key belonging to SOMEONE ELSE rather than to this
# caller's own transport. `pinned_onboard_session` is a store lookup keyed on a
# fingerprint that `_extract_base_fingerprint` reduces to the User-Agent alone
# ("we pin by UA_hash ONLY"), so unrelated callers behind one proxy pool or a
# common client string share the slot. A key from this source must never be used
# as the DESTINATION of a session bind: it would attach this agent's uuid to a
# stranger's session.
FOREIGN_DESTINATION_SOURCES = frozenset({"pinned_onboard_session"})

# Explicit allowlist of ladder sources that name the caller's own request or
# transport slot rather than a store lookup of another agent's session (#2147):
# - Caller-supplied transport/argument sources (`mcp_session_id`, `x_session_id`,
#   `x_client_id`, `explicit_client_session_id`,
#   `explicit_client_session_id_scoped`, `continuity_token`): if a caller places
#   another agent's `agent-{uuid12}` into one of these, `FOREIGN_STABLE_SESSION_ID`
#   below still refuses it independent of source.
# - Transport-slot fallbacks (`oauth_client_id`, `ip_ua_fingerprint`,
#   `context_mcp_session_id`, `context_session_key`, `stdio_fallback`):
#   `bind_session` derives its destination with `arguments=None` after verifying
#   `credentials_issuable` to bridge headerless transports onto the caller's slot.
# Any new ladder step not added here fails closed in `bind_destination_refusal`.
OWN_TRANSPORT_SOURCES = frozenset({
    "mcp_session_id",
    "x_session_id",
    "oauth_client_id",
    "x_client_id",
    "ip_ua_fingerprint",
    "context_mcp_session_id",
    "context_session_key",
    "stdio_fallback",
    "explicit_client_session_id",
    "explicit_client_session_id_scoped",
    "continuity_token",
})

# Transport-carried session sources that a pre-onboard read accepts as proof
# that the caller named its OWN process session. Only X-Session-ID qualifies:
# a client sets it per process. The other caller-asserted transport sources
# name something wider than a process: a client-sent Mcp-Session-Id is scoped
# to a connection (Claude Code subagents share the parent's connection), and
# the OAuth client id and an X-Client-Id header name a client, so two
# processes of one client present the same value. Such a read stays unbound
# instead of serving another process's state.
#
# Both read gates judge a session header through this one predicate, applied
# to the source that produced the session key: the /mcp/ short-circuit
# (middleware/identity_step.py) and the REST prebind (http_routes/access.py).
# They drifted before it existed: REST accepted any caller-asserted
# derivation, X-Client-Id included, while /mcp/ accepted only X-Session-ID.
# The predicate covers session headers only. Argument-level proof is judged
# by each gate on its own, because only the transport knows whether an id in
# the arguments was sent or put there, and the two gates do not count the
# same arguments: both count a client_session_id the caller sent and a
# verified continuity_token, and /mcp/ also counts an agent_uuid argument and
# a UUID X-Agent-Id header, which REST does not. The derivation ignores those
# two, so such a read resolves on the transport's own signals (the onboard
# pin, for example) and is server-inferred.
READ_PROOF_TRANSPORT_SOURCES = frozenset({"x_session_id"})


def transport_session_is_read_proof(source: Optional[str]) -> bool:
    """Whether a session the transport carried proves a pre-onboard read.

    ``source`` is the ``derive_session_key`` ladder source that produced the
    key from transport signals (never ``explicit_client_session_id``: an id
    in the arguments is judged by the gate that knows who put it there).
    """
    return source in READ_PROOF_TRANSPORT_SOURCES

# Refusal reason for a destination whose provenance the caller did not declare.
# Not a ladder source; named so a log line or payload can be told apart from a
# source-label refusal without knowing the helper's internals.
UNDECLARED_DESTINATION_PROVENANCE = "undeclared_provenance"

# Refusal reason for a stable ``agent-{uuid12}`` key that is not the caller's
# own. Resolution maps any ``agent-`` key to the identity whose uuid it
# prefixes, so such a key belongs to that agent whatever ladder source
# delivered it (for bind_session, whose destination is derived from transport
# signals only, an ``X-Session-ID`` header can carry another agent's stable
# id). This guards the bind DESTINATION only; it does not govern which
# identity a caller resolves to.
FOREIGN_STABLE_SESSION_ID = "foreign_stable_session_id"


def oauth_bare_key_disallowed(session_key: Optional[str]) -> bool:
    """True when bare ``oauth:<client_id>`` must never persist, bind, or resume.

    An OAuth client_id names a shared application/connector principal rather
    than a per-chat session. Under ``STRICT_IDENTITY_REQUIRED=true`` (the
    default), persisting or resuming a durable binding on bare
    ``oauth:<client_id>`` can never authorize a write and only creates a
    cross-chat / cross-harness zombie identity trap.
    """
    if not isinstance(session_key, str) or not session_key.startswith("oauth:"):
        return False
    from ..identity_bootstrap import is_strict_identity_required

    return is_strict_identity_required()


def attach_oauth_bind_ip_ua(
    session_id: Optional[str],
    client_info: Dict[str, Any],
) -> Dict[str, Any]:
    """Record the caller's IP:UA fingerprint inside ``core.sessions.client_info``
    when persisting or rebinding a bare ``oauth:<client_id>`` row (non-strict
    deployments).

    PATH 2 selects the fresher timestamped fingerprint between
    ``SessionRecord.client_info`` and the ``core.session_bindings`` mirror, so
    cross-UA OAuth hijack rejection works for newly persisted and proven-rebound
    rows even when Redis is evicted and ``UNITARES_SESSION_MIRROR_SHADOW`` is
    disabled. Pre-existing rows created before this change carry no
    ``bind_ip_ua`` until rebound or rotated.
    """
    if isinstance(session_id, str) and session_id.startswith("oauth:"):
        try:
            from datetime import datetime, timezone
            from ..context import get_session_signals
            signals = get_session_signals()
            bind_fp = getattr(signals, "ip_ua_fingerprint", None) if signals else None
            if bind_fp and "bind_ip_ua" not in client_info:
                client_info["bind_ip_ua"] = bind_fp
                client_info["bind_ip_ua_at"] = datetime.now(timezone.utc).isoformat()
        except Exception:
            pass
    return client_info


async def maybe_refresh_oauth_bind_ip_ua(
    db: Any,
    session_id: Optional[str],
    identity_id: Any,
    client_info: Dict[str, Any],
) -> None:
    """Refresh ``client_info.bind_ip_ua`` on an active same-identity bare
    ``oauth:*`` row after a proven rebind (e.g. UA upgrade via continuity_token),
    since ``create_session`` leaves active unexpired rows unchanged."""
    bind_fp = client_info.get("bind_ip_ua") if isinstance(client_info, dict) else None
    if not (isinstance(session_id, str) and session_id.startswith("oauth:") and bind_fp):
        return
    refresh = getattr(db, "refresh_session_bind_fingerprint", None)
    if not callable(refresh):
        return
    try:
        import inspect

        res = refresh(session_id, identity_id, bind_fp)
        if inspect.isawaitable(res):
            await res
    except Exception as e:
        logger.debug(f"[OAUTH_BIND_FP] refresh skipped: {e}")


def bind_destination_refusal(
    agent_uuid: str,
    session_key: Optional[str],
    key_source: Optional[str],
) -> Optional[str]:
    """Return why ``session_key`` must NOT be bound to ``agent_uuid``, or None.

    This is the ownership predicate every safe bind caller already applies
    (#2147). It lives in one place so a bind helper can enforce it for ALL
    callers instead of each caller having to know the ladder taxonomy:

    - The agent's own stable session id (``make_client_session_id``) is owned
      by construction, whatever a caller says about its source.
    - A key that resolved via a source in ``FOREIGN_DESTINATION_SOURCES``
      belongs to someone else and is refused, naming the source.
    - A key that is neither, with NO declared source, is refused as
      ``UNDECLARED_DESTINATION_PROVENANCE``. The #2142 bind reached its
      helper with exactly this shape, so an undeclared destination fails
      closed rather than repeating it.
    - Any source not explicitly classified in ``OWN_TRANSPORT_SOURCES`` fails
      closed, returning the source name (#2147).
    - A key in stable-id shape (``agent-...``) that is not the caller's own
      is refused as ``FOREIGN_STABLE_SESSION_ID`` whatever its declared
      source: resolution maps it to the agent whose uuid it prefixes.

    Any other key under a declared ``OWN_TRANSPORT_SOURCES`` ladder source is
    taken as the caller's own transport key. This is a provenance check, not a
    live-owner lookup.
    """
    if session_key:
        from .shared import make_client_session_id
        try:
            if session_key == make_client_session_id(agent_uuid):
                return None
        except ValueError:
            # A malformed (<12-char) uuid cannot own a stable id; fall through
            # to the source check. Only this error is expected here -- anything
            # else would silently degrade the own-key short-circuit into a
            # source-only check, so it is left to raise.
            pass
    if key_source in FOREIGN_DESTINATION_SOURCES:
        return key_source
    if key_source is None:
        return UNDECLARED_DESTINATION_PROVENANCE
    if key_source not in OWN_TRANSPORT_SOURCES:
        return key_source
    if session_key and session_key.startswith("agent-"):
        return FOREIGN_STABLE_SESSION_ID
    if session_key and session_key.startswith("oauth:"):
        if key_source != "oauth_client_id" or oauth_bare_key_disallowed(session_key):
            return "oauth_shared_principal"
    return None


async def refresh_onboard_pin_ttl(candidate: str) -> None:
    """Renew an onboard pin's sliding TTL after an exempt call is admitted."""
    if not candidate:
        return
    try:
        await lookup_onboard_pin(candidate, refresh_ttl=True)
    except Exception:
        pass


async def derive_session_key(
    signals: "Optional[SessionSignals]" = None,
    arguments: Optional[Dict[str, Any]] = None,
    *,
    stamp: bool = True,
    refresh_pin_ttl: bool = True,
) -> str:
    """Resolve a session key from transport signals and call arguments.

    Always returns the key as a string. Use
    :func:`derive_session_key_with_source` when the caller also needs to know
    HOW it resolved — the return type is deliberately not conditional on a
    flag, because a mocked or flag-unaware caller would otherwise unpack a
    string into characters instead of failing loudly.

    ``stamp=False`` marks an AUXILIARY derivation: one computing a key for its
    own use rather than resolving who is acting. It suppresses the identity
    provenance side effects so the load-bearing derivation stays the single
    stamper. The default is True so that a future identity-resolving caller
    which forgets the flag lands on the old, fail-CLOSED behaviour rather than
    leaving ``proof_origin`` unset, which ``updates/phases.py`` passes through
    by design.
    """
    key, _ = await derive_session_key_with_source(
        signals, arguments, stamp=stamp, refresh_pin_ttl=refresh_pin_ttl
    )
    return key


async def derive_session_key_with_source(
    signals: "Optional[SessionSignals]" = None,
    arguments: Optional[Dict[str, Any]] = None,
    *,
    stamp: bool = True,
    refresh_pin_ttl: bool = True,
) -> "tuple[str, Optional[str]]":
    """Resolve a session key AND report which ladder source won.

    The source is reported out-of-band rather than read back from
    ``get_session_resolution_source()`` because under ``stamp=False`` nothing
    is written, so that contextvar still holds the PREVIOUS derivation's source
    and would mis-gate any decision made on it. Callers deciding whether a key
    is a safe bind DESTINATION need this (see ``FOREIGN_DESTINATION_SOURCES``).

    Under ``stamp=False`` every request-scoped side effect is suppressed, not
    just the provenance stamp: the shadow observation below is skipped and the
    pin lookup does not refresh its TTL. An auxiliary derivation observes.

    Also fires — when stamping, after the winning path is decided — a shadow
    pin lookup when the IP/UA pin path *didn't* win but the request carried an
    IP/UA fingerprint signal. The shadow lookup answers "would the pin have hit
    if we'd checked it?" without altering resolution order, and exists so later
    analysis can distinguish (a) pin expired absolutely from (b) pin alive but
    bypassed by ordering / fingerprint shift.
    """
    arguments = arguments or {}
    sink: Dict[str, Any] = {}
    resolved = await _derive_session_key_impl(
        signals,
        arguments,
        stamp=stamp,
        sink=sink,
        refresh_pin_ttl=refresh_pin_ttl,
    )
    source = sink.get("source")
    try:
        # Skip the shadow lookup when the pin path either won
        # ("pinned_onboard_session") or already ran and missed
        # ("ip_ua_fingerprint" — fingerprint signal present but no pin
        # candidate matched). In both cases re-running it tells us nothing
        # new and just spends a Redis call.
        if stamp and source not in ("pinned_onboard_session", "ip_ua_fingerprint"):
            await _shadow_pin_observe(signals, arguments, resolved)
    except Exception:
        # Shadow lookup is best-effort and never fatal — its job is
        # observation, not resolution. Failure leaves the shadow
        # contextvars at default (all None).
        pass
    return resolved, source


async def _shadow_pin_observe(
    signals: "Optional[SessionSignals]",
    arguments: Dict[str, Any],
    resolved_key: str,
) -> None:
    """Run an observation-only pin lookup and record the result on contextvars.

    No TTL refresh, never alters resolution. Reuses the same candidate
    construction as PATH 7 so the lookup probes exactly the keys the live
    path would have probed. Checks PostgreSQL core.onboard_pins first when
    session_mirror_apply_enabled() is True, falling through to legacy Redis
    only on clean PG miss when is_redis_enabled() is True.
    """
    if not signals or not signals.ip_ua_fingerprint:
        return
    base_fp = _extract_base_fingerprint(signals.ip_ua_fingerprint)
    if not base_fp:
        return
    hint = (arguments.get("client_hint") if arguments else None) or signals.client_hint
    model = arguments.get("model_type") if arguments else None
    candidates = _build_pin_fingerprint_candidates(
        base_fp,
        client_hint=hint,
        model_type=model,
        user_agent=signals.user_agent,
        include_unscoped_fallback=not bool(hint or model),
    )
    if not candidates:
        return
    from ..context import set_shadow_pin_observation

    loop = asyncio.get_running_loop()
    budget_deadline = loop.time() + _ONBOARD_PIN_PG_READ_TIMEOUT

    if _session_pg_apply_enabled():
        pg_ok = True
        try:
            pg_obs = await asyncio.wait_for(
                _shadow_pin_observe_pg(candidates, resolved_key),
                timeout=max(0.05, budget_deadline - loop.time()),
            )
            if pg_obs is not None:
                present, match, age = pg_obs
                set_shadow_pin_observation(
                    present=present, match=match, age_seconds=age
                )
                return
        except asyncio.TimeoutError:
            pg_ok = False
            logger.debug("[SHADOW_PIN] PG observation lookup timed out")
        except Exception as e:  # noqa: BLE001 — best-effort observation
            pg_ok = False
            logger.debug(f"[SHADOW_PIN] PG observation lookup failed: {e}")
        if not pg_ok:
            return
        if not _session_redis_enabled():
            set_shadow_pin_observation(present=False, match=False, age_seconds=None)
            return

    if not _session_redis_enabled():
        return
    remaining = budget_deadline - loop.time()
    if remaining <= 0.02:
        logger.debug("[SHADOW_PIN] observation wall budget exhausted before Redis fallback")
        return
    try:
        redis_obs = await asyncio.wait_for(
            _shadow_pin_observe_inner(candidates, resolved_key),
            timeout=min(_PIN_REDIS_TIMEOUT, remaining),
        )
        if redis_obs is not None:
            present, match, age = redis_obs
            set_shadow_pin_observation(
                present=present, match=match, age_seconds=age
            )
    except asyncio.TimeoutError:
        logger.debug("[SHADOW_PIN] observation lookup timed out")
    except Exception as e:  # noqa: BLE001 — best-effort observation
        logger.debug(f"[SHADOW_PIN] observation lookup failed: {e}")


async def _shadow_pin_observe_pg(
    candidates: list,
    resolved_key: str,
) -> Optional[tuple[bool, bool, Optional[int]]]:
    """Probe core.onboard_pins for shadow observation.

    Returns ``(present, match, age_seconds)`` on hit, else ``None``. ContextVar
    writes happen in the caller (outside ``asyncio.wait_for``'s child Task).
    """
    from src.db import get_db

    db = get_db()
    lookup_fn = getattr(db, "lookup_onboard_pin_record_pg", None)
    if not callable(lookup_fn):
        return None
    for fp in candidates:
        res = lookup_fn(fp, refresh_ttl=False)
        rec = await res if inspect.isawaitable(res) else res
        if not (isinstance(rec, dict) and rec.get("client_session_id")):
            continue
        pinned_session_id = rec.get("client_session_id")
        expires_at = rec.get("expires_at")
        age: Optional[int] = None
        if isinstance(expires_at, datetime):
            now_dt = (
                datetime.now(expires_at.tzinfo)
                if getattr(expires_at, "tzinfo", None) is not None
                else datetime.now()
            )
            ttl_remaining = int((expires_at - now_dt).total_seconds())
            if ttl_remaining > 0:
                age = max(0, _PIN_TTL - ttl_remaining)
        return (True, pinned_session_id == resolved_key, age)
    return None


async def _shadow_pin_observe_inner(
    candidates: list,
    resolved_key: str,
) -> Optional[tuple[bool, bool, Optional[int]]]:
    """Probe legacy Redis onboard pins for shadow observation.

    Returns ``(present, match, age_seconds)`` (or ``None`` when Redis is
    unavailable). ContextVar writes happen in the caller outside
    ``asyncio.wait_for``.
    """
    from src.cache.redis_client import get_redis
    import json as _json

    raw = await get_redis()
    if not raw:
        return None
    for fp in candidates:
        pin_key = f"recent_onboard:{fp}"
        pin_data = await raw.get(pin_key)
        if not pin_data:
            continue
        ttl_remaining = await raw.ttl(pin_key)
        try:
            pin = _json.loads(pin_data if isinstance(pin_data, str) else pin_data.decode())
        except Exception:
            continue
        pinned_session_id = pin.get("client_session_id")
        age: Optional[int] = None
        if isinstance(ttl_remaining, int) and ttl_remaining > 0:
            age = max(0, _PIN_TTL - ttl_remaining)
        return (True, pinned_session_id == resolved_key, age)
    return (False, False, None)


async def _derive_session_key_impl(
    signals: "Optional[SessionSignals]" = None,
    arguments: Optional[Dict[str, Any]] = None,
    *,
    stamp: bool = True,
    sink: Optional[Dict[str, Any]] = None,
    refresh_pin_ttl: bool = True,
) -> str:
    """Single source of truth for session key derivation.

    Priority (highest to lowest):
    1. arguments["continuity_token"]   — signed resume token (preferred)
    2. arguments["client_session_id"]  — explicit from caller
    3. MCP protocol session ID         — stable, no pin needed
    4. Explicit HTTP session header     — stable, no pin needed
    5. OAuth client identity + pin      — shared per client; checks recent onboard pin first
    6. Explicit client ID header        — stable-ish
    7. IP:UA fingerprint + pin lookup   — unstable, needs pin
    8. Contextvars fallback             — backward compat (remove once all callers pass signals)
    9. stdio fallback                   — single-user / Claude Desktop
    """

    arguments = arguments or {}

    def _mark_pin_scope(
        candidate: str,
        base_fp: str,
        client_hint: Optional[str],
        model_type: Optional[str],
        user_agent: Optional[str],
    ) -> None:
        """Identify which scoped pin form matched and record it on a
        side-channel contextvar. Kept off ``session_resolution_source`` so the
        load-bearing exact-match comparison at handlers.py:128 is not affected.

        Normalizes ``client_hint``/``model_type`` the same way
        ``_build_pin_fingerprint_candidates`` does so the comparison matches
        the candidates that were actually probed.
        """
        try:
            from ..context import set_pin_match_scope
            client_norm = _normalize_pin_client_hint(client_hint)
            model_norm = _normalize_pin_model_type(model_type, user_agent)
            scope: Optional[str]
            if client_norm and model_norm and candidate == f"{base_fp}|{client_norm}|{model_norm}":
                scope = "client_model"
            elif client_norm and candidate == f"{base_fp}|{client_norm}":
                scope = "client"
            elif model_norm and candidate == f"{base_fp}|{model_norm}":
                scope = "model"
            elif candidate == base_fp:
                scope = "unscoped"
            else:
                scope = None
            set_pin_match_scope(scope)
        except Exception:
            pass

    # Sources where the caller TRANSMITTED per-session or explicit client-header
    # proof in this request. x_client_id stays caller_asserted at medium tier for
    # explicit X-Client-Id header callers; oauth_client_id is excluded (as in
    # credential_issuance._PER_SESSION_SOURCES) because an OAuth bearer
    # identifies a shared connector principal across every chat/tab/model rather
    # than a caller-chosen session header, so stateless OAuth requests omitting
    # client_session_id, continuity_token, Mcp-Session-Id, and X-Session-ID are
    # server_inferred and must not cross-write under strict.
    _CALLER_ASSERTED_SOURCES = {
        "continuity_token",
        "mcp_session_id",
        "x_session_id",
        "x_client_id",
    }

    def _mark(source: str) -> None:
        # `sink` reports the winning source to the caller out-of-band, so a
        # derivation can be read without being allowed to SPEAK for the
        # request's identity. It is recorded even under stamp=False.
        if sink is not None:
            sink["source"] = source
        if not stamp:
            # stamp=False marks an AUXILIARY derivation — one computing a key
            # for its own use, not resolving who is acting. Such a call must
            # not restate the request's identity provenance: the load-bearing
            # derivation is the single stamper. Default stays True so that a
            # future identity-resolving caller which forgets the flag lands on
            # the old, fail-CLOSED behaviour rather than leaving proof_origin
            # unset, which `updates/phases.py` passes through by design.
            return
        try:
            from ..context import (
                set_session_resolution_source,
                set_session_proof_origin,
                get_csid_transport_injected,
            )
            set_session_resolution_source(source)
            if source in ("explicit_client_session_id", "explicit_client_session_id_scoped"):
                # Caller-proven ONLY if the CSID was not transport-injected.
                proof = "server_inferred" if get_csid_transport_injected() else "caller_asserted"
            elif source in _CALLER_ASSERTED_SOURCES:
                proof = "caller_asserted"
            else:
                proof = "server_inferred"
            set_session_proof_origin(proof)
        except Exception:
            pass

    # 1. Signed continuity token (preferred over raw IDs when provided)
    if arguments.get("continuity_token"):
        resolved = resolve_continuity_token(
            str(arguments["continuity_token"]),
            model_type=arguments.get("model_type"),
            user_agent=signals.user_agent if signals else None,
        )
        if resolved:
            _mark("continuity_token")
            # A token issued before keyed stable ids embeds the legacy
            # agent-{uuid12} id. The token itself is verified and names its
            # agent, so convert to that agent's keyed id rather than present a
            # legacy id the server may refuse (identity/stable_session.py).
            from .stable_session import classify as _csid_kind

            if _csid_kind(resolved) == "legacy":
                _aid = extract_token_agent_uuid_safe(str(arguments["continuity_token"]))
                if _aid and _aid.lower()[:12] == resolved[6:18]:
                    from .shared import make_client_session_id

                    resolved = make_client_session_id(_aid)
            return resolved
        _mark("continuity_token_invalid")
        # Sticky per-request flag (#1351): _mark records only the proof that
        # WINS, so when a fallback proof succeeds below the invalid-token fact
        # is overwritten and the caller never learns their token is bad until
        # the fallback rotates (the #1319 incident). The post-execution
        # warning step reads this flag and surfaces it on the response.
        try:
            from ..context import mark_continuity_token_invalid
            mark_continuity_token_invalid()
        except Exception:
            pass

    # 2. Explicit from arguments
    if arguments.get("client_session_id"):
        explicit = normalize_client_session_id_argument(arguments)
        from .credential_issuance import is_inferred_session_key
        from ..context import get_csid_transport_injected
        if not explicit:
            logger.warning("[SECURITY] Ignoring invalid client_session_id")
        elif not get_csid_transport_injected() and is_inferred_session_key(explicit):
            # Shared/inferred key shapes (oauth:<client>, IP:ua6, ua:...,
            # stdio:...) identify a connector or network slot, never a
            # caller-proven session. Popping and ignoring them prevents a caller
            # from laundering oauth:<client> into caller_asserted proof or
            # defeating #945 / S13 checks that read arguments["client_session_id"].
            logger.warning(
                "[SECURITY] Ignoring caller-supplied inferred key shape in client_session_id"
            )
            arguments.pop("client_session_id", None)
        else:
            # agent-{uuid} IDs are globally unique by construction — skip model-
            # family scoping.  Appending ":claude" creates a key mismatch between
            # REST-onboarded sessions (curl UA → no suffix) and MCP lookups
            # (Claude UA → ":claude" suffix), breaking bind_session.
            if explicit.startswith("agent-"):
                _mark("explicit_client_session_id")
                return explicit
            explicit_model = _normalize_pin_model_type(
                arguments.get("model_type"),
                signals.user_agent if signals else None,
            )
            # Harden against cross-model identity bleed when a caller reuses the
            # same client_session_id across multiple model families.
            if explicit_model:
                if explicit.endswith(f":{explicit_model}"):
                    _mark("explicit_client_session_id")
                    return explicit
                _mark("explicit_client_session_id_scoped")
                return f"{explicit}:{explicit_model}"
            _mark("explicit_client_session_id")
            return explicit

    # 3. MCP protocol session ID (stable, no pin needed)
    if signals and signals.mcp_session_id:
        _mark("mcp_session_id")
        return f"mcp:{signals.mcp_session_id}"

    # 4. Explicit HTTP session header (stable, no pin needed)
    if signals and signals.x_session_id:
        from .credential_issuance import is_inferred_session_key
        if is_inferred_session_key(signals.x_session_id):
            logger.warning("[SECURITY] Ignoring inferred key shape in X-Session-ID header")
        else:
            _mark("x_session_id")
            return signals.x_session_id

    # 5. OAuth client identity (shared client principal; check recent onboard pin first)
    if signals and signals.oauth_client_id:
        hint = (arguments.get("client_hint") or signals.client_hint) if arguments else signals.client_hint
        model = arguments.get("model_type") if arguments else None
        oauth_candidates = _build_pin_fingerprint_candidates(
            signals.oauth_client_id,
            client_hint=hint,
            model_type=model,
            user_agent=signals.user_agent,
            include_unscoped_fallback=not bool(hint or model),
        )
        for candidate in oauth_candidates:
            pinned = await lookup_onboard_pin(
                candidate, refresh_ttl=(stamp and refresh_pin_ttl)
            )
            if pinned:
                _mark("pinned_onboard_session")
                if stamp:
                    _mark_pin_scope(candidate, signals.oauth_client_id, hint, model, signals.user_agent)
                    if not refresh_pin_ttl:
                        from ..context import set_deferred_pin_refresh_candidate
                        set_deferred_pin_refresh_candidate(candidate)
                return pinned
        _mark("oauth_client_id")
        return signals.oauth_client_id

    # 6. Explicit client ID header
    if signals and signals.x_client_id:
        from .credential_issuance import is_inferred_session_key
        if is_inferred_session_key(signals.x_client_id):
            logger.warning("[SECURITY] Ignoring inferred key shape in X-Client-Id header")
        else:
            _mark("x_client_id")
            return signals.x_client_id

    # 7. IP:UA fingerprint with integrated pin lookup
    if signals and signals.ip_ua_fingerprint:
        base_fp = _extract_base_fingerprint(signals.ip_ua_fingerprint)
        if base_fp:
            hint = (arguments.get("client_hint") or signals.client_hint) if arguments else signals.client_hint
            model = arguments.get("model_type") if arguments else None
            scoped_candidates = _build_pin_fingerprint_candidates(
                base_fp,
                client_hint=hint,
                model_type=model,
                user_agent=signals.user_agent,
                # If we have scope signals, do NOT fall back to unscoped pin to
                # avoid cross-model/session identity bleed.
                include_unscoped_fallback=not bool(hint or model),
            )
            for candidate in scoped_candidates:
                # refresh_ttl=stamp: an auxiliary derive (stamp=False) reads
                # the pin to decide something about itself; it must not keep a
                # slot alive. Refreshing here would let a caller that merely
                # LOOKED at a foreign pin extend its 30-minute sliding window.
                pinned = await lookup_onboard_pin(
                    candidate, refresh_ttl=(stamp and refresh_pin_ttl)
                )
                if pinned:
                    _mark("pinned_onboard_session")
                    if stamp:
                        _mark_pin_scope(candidate, base_fp, hint, model, signals.user_agent)
                        if not refresh_pin_ttl:
                            from ..context import set_deferred_pin_refresh_candidate
                            set_deferred_pin_refresh_candidate(candidate)
                    # S13: emit passive observation event distinct from the
                    # active-alert identity_hijack_suspected. Caller may still
                    # have proof signals; this fires regardless to build the
                    # dataset of co-resident multi-agent concurrency.
                    try:
                        from src.audit_log import audit_logger as _audit
                        _audit.log_concurrent_session_binding_observed(
                            session_key_prefix=str(pinned)[:16],
                            candidate_fingerprint_prefix=str(candidate)[:16],
                            client_hint=hint,
                            model_type=model,
                        )
                    except Exception:
                        # Audit-write failure is never fatal to identity resolution
                        pass
                    return pinned
        _mark("ip_ua_fingerprint")
        return signals.ip_ua_fingerprint

    # 8. Fallback: contextvars (for callers without signals)
    # Backward compat — remove once all callers pass signals
    try:
        from ..context import get_mcp_session_id, get_context_session_key
        mcp_sid = get_mcp_session_id()
        if mcp_sid:
            _mark("context_mcp_session_id")
            return f"mcp:{mcp_sid}"
        ctx_key = get_context_session_key()
        if ctx_key:
            _mark("context_session_key")
            return str(ctx_key)
    except Exception:
        pass

    # 9. stdio fallback
    _mark("stdio_fallback")
    return f"stdio:{os.getpid()}"


def _extract_base_fingerprint(session_key: str, *, allow_oauth: bool = False) -> Optional[str]:
    """Extract stable base fingerprint from a session key.

    For HTTP transports, session keys follow the pattern IP:UA_hash or
    IP:UA_hash:random_suffix. Claude.ai's proxy pool rotates IPs per
    request, so we pin by UA_hash ONLY — the UA string is stable across
    requests from the same conversation/model.

    Returns None for keys that already provide stable identity (mcp:*,
    stdio:*, agent-*) since those don't need onboard pinning. Also returns
    None for ``oauth:*`` keys unless ``allow_oauth=True`` so caller-supplied
    ``client_session_id="oauth:..."`` cannot read or overwrite a shared
    OAuth application principal's onboard pin; only server-authenticated
    ``signals.oauth_client_id`` passes ``allow_oauth=True``.
    """
    if not session_key:
        return None
    # Keys with per-session stable identity don't need pinning
    if session_key.startswith(("mcp:", "stdio:", "agent-")):
        logger.debug(
            "[ONBOARD_PIN] Skipping stable key (length=%s)", len(session_key)
        )
        return None
    # Shared OAuth application principals (oauth:<client_id>) only pin when
    # explicitly trusted from server-authenticated OAuth signals.
    if session_key.startswith("oauth:"):
        return session_key if allow_oauth else None
    # Pattern: IP:UA_hash or IP:UA_hash:random_suffix or IP:UA_hash:model_hint
    # Pin by UA_hash only (parts[1]) — IP rotates across Claude.ai proxy pool
    parts = session_key.split(":")
    if len(parts) >= 2:
        ua_hash = parts[1]
        logger.debug(
            "[ONBOARD_PIN] extracted rotating-transport fingerprint "
            "(key_length=%s, parts=%s)",
            len(session_key),
            len(parts),
        )
        return f"ua:{ua_hash}"
    # Single-part key (unusual) — return as-is
    logger.debug(
        "[ONBOARD_PIN] retained single-part fingerprint (key_length=%s)",
        len(session_key),
    )
    return session_key


def extract_base_fingerprint(session_key: str, *, allow_oauth: bool = False) -> Optional[str]:
    """Public accessor extracting a stable base fingerprint from a session key."""
    return _extract_base_fingerprint(session_key, allow_oauth=allow_oauth)


def ua_hash_from_header(user_agent: str) -> Optional[str]:
    """Compute the canonical UA hash from a raw User-Agent string.

    This is the SINGLE SOURCE OF TRUTH for UA hash computation.
    Both REST and MCP paths must use this to ensure pin keys match.

    Returns: "ua:{md5_prefix}" or None if no user_agent.
    """
    if not user_agent:
        return None
    ua_hash = hashlib.md5(user_agent.encode()).hexdigest()[:6]
    return f"ua:{ua_hash}"


async def lookup_onboard_pin(base_fingerprint: str, *, refresh_ttl: bool = True) -> Optional[str]:
    """Look up a pinned client_session_id from a recent onboard.

    Shared by REST path (_extract_client_session_id) and MCP dispatcher
    (dispatch_tool) to eliminate duplication and divergence risk. Reads
    PostgreSQL core.onboard_pins first when session_mirror_apply_enabled() is
    True, with transitional Redis read-through only on clean PG miss when
    is_redis_enabled() is True.
    """
    record = await lookup_onboard_pin_record(base_fingerprint, refresh_ttl=refresh_ttl)
    if not record:
        return None
    return record.get("client_session_id")


async def _lookup_onboard_pin_inner(base_fingerprint: str, *, refresh_ttl: bool) -> Optional[str]:
    record = await asyncio.wait_for(
        _lookup_onboard_pin_record_inner(base_fingerprint, refresh_ttl=refresh_ttl),
        timeout=_PIN_REDIS_TIMEOUT,
    )
    if not record:
        return None
    return record.get("client_session_id")


async def _lookup_onboard_pin_record_pg(
    base_fingerprint: str, *, refresh_ttl: bool
) -> Optional[Dict[str, Any]]:
    from src.db import get_db

    db = get_db()
    lookup_fn = getattr(db, "lookup_onboard_pin_record_pg", None)
    if not callable(lookup_fn):
        return None
    res = lookup_fn(base_fingerprint, refresh_ttl=refresh_ttl, ttl_seconds=_PIN_TTL)
    rec = await res if inspect.isawaitable(res) else res
    if isinstance(rec, dict) and rec.get("client_session_id"):
        return rec
    return None


async def _lookup_onboard_pin_record_inner(
    base_fingerprint: str, *, refresh_ttl: bool
) -> Optional[Dict[str, Any]]:
    from src.cache.redis_client import get_redis
    import json as _json
    raw_redis = await get_redis()
    if not raw_redis:
        return None
    pin_key = f"recent_onboard:{base_fingerprint}"
    pin_data = await raw_redis.get(pin_key)
    if not pin_data:
        logger.debug("[ONBOARD_PIN] Pin miss")
        return None
    pin = _json.loads(pin_data if isinstance(pin_data, str) else pin_data.decode())
    if not isinstance(pin, dict):
        return None
    if pin.get("client_session_id") and refresh_ttl:
        await raw_redis.expire(pin_key, _PIN_TTL)
    return pin


async def lookup_onboard_pin_record(
    base_fingerprint: str, *, refresh_ttl: bool = False
) -> Optional[Dict[str, Any]]:
    """Look up the FULL pin payload (``agent_uuid`` + ``client_session_id``).

    Reads PostgreSQL ``core.onboard_pins`` first when
    ``session_mirror_apply_enabled()`` is True; falls through to legacy Redis
    ONLY on clean PG miss when ``is_redis_enabled()`` is True (never on PG
    error/timeout). Defaults to ``refresh_ttl=False``.
    """
    if not base_fingerprint:
        return None
    if _session_pg_apply_enabled():
        pg_ok = True
        try:
            pg_rec = await asyncio.wait_for(
                _lookup_onboard_pin_record_pg(base_fingerprint, refresh_ttl=refresh_ttl),
                timeout=_ONBOARD_PIN_PG_READ_TIMEOUT,
            )
            if pg_rec:
                return pg_rec
        except asyncio.TimeoutError:
            pg_ok = False
            logger.warning(
                f"[ONBOARD_PIN] PG lookup timed out after {_ONBOARD_PIN_PG_READ_TIMEOUT}s"
            )
        except Exception as e:
            pg_ok = False
            logger.debug(f"[ONBOARD_PIN] PG pin lookup failed: {e}")
        if not pg_ok or not _session_redis_enabled():
            return None

    if not _session_redis_enabled():
        return None
    try:
        return await asyncio.wait_for(
            _lookup_onboard_pin_record_inner(base_fingerprint, refresh_ttl=refresh_ttl),
            timeout=_PIN_REDIS_TIMEOUT,
        )
    except asyncio.TimeoutError:
        logger.warning(
            f"[ONBOARD_PIN] Record lookup timed out after {_PIN_REDIS_TIMEOUT}s"
        )
        return None
    except Exception as e:
        logger.debug(f"[ONBOARD_PIN] Pin record lookup failed: {e}")
        return None


# =============================================================================
# IDENTITY ANCHOR (fingerprint -> last RESUMED identity, long TTL)
# =============================================================================
# The onboard pin bridges argument-less calls back to the onboarded identity,
# but its TTL is short (30 min) by design — it is a *routing* hint scoped to a
# recent onboard. When it lapses, session-key derivation drops from
# `pinned_onboard_session` to the raw `ip_ua_fingerprint` (step 7 tail), the
# derived key has no session row, and dispatch used to mint a phantom UUID.
# That is the fragmentation this anchor closes: a longer-lived, identically
# scoped record of the last identity that RESUMED under this fingerprint,
# consulted only at the pre-mint moment.
#
# Two invariants keep it honest:
#   1. Only a resumed (or explicitly onboarded) identity is ever anchored —
#      never a dispatch_auto_mint. Anchoring a phantom would make the phantom
#      sticky, which is worse than the bug.
#   2. It is never consulted ahead of a real resolution path, and never when a
#      hijack guard rejected the resume (#1319). It is strictly a last stop
#      before `uuid.uuid4()`.
_IDENTITY_ANCHOR_TTL = 14400  # 4 hours — must outlive _PIN_TTL to be useful


def identity_anchor_ttl() -> int:
    """Anchor TTL in seconds (UNITARES_IDENTITY_ANCHOR_TTL). 0 disables writes."""
    raw = os.getenv("UNITARES_IDENTITY_ANCHOR_TTL", "").strip()
    if not raw:
        return _IDENTITY_ANCHOR_TTL
    try:
        return max(0, int(raw))
    except ValueError:
        return _IDENTITY_ANCHOR_TTL


def identity_anchor_recovery_enabled() -> bool:
    """Whether pre-mint anchor/pin recovery runs (UNITARES_IDENTITY_ANCHOR_RECOVERY).

    Default ON: minting a phantom UUID is the failure mode we are fixing, and a
    recovered resume is verified against PostgreSQL (exists + active) and the
    substrate-over-HTTP gate before it is adopted. Operators who prefer the old
    mint-on-miss behavior can set the flag to 0/false/off.
    """
    return os.getenv("UNITARES_IDENTITY_ANCHOR_RECOVERY", "1").strip().lower() not in {
        "0", "false", "off", "no",
    }


async def set_identity_anchor(
    base_fingerprint: str,
    agent_uuid: str,
    session_key: str,
    *,
    client_session_id: Optional[str] = None,
    client_hint: Optional[str] = None,
    model_type: Optional[str] = None,
    user_agent: Optional[str] = None,
) -> bool:
    """Record `fingerprint -> agent_uuid` for pre-mint recovery. Best-effort.

    Writes to PostgreSQL ``core.identity_anchors`` first when
    ``session_mirror_shadow_enabled()`` is True (default ON), and mirrors to
    Redis only when ``is_redis_enabled()`` is True. Uses the same scoped-
    candidate construction as the onboard pin so recovery probes exactly the
    keys a legitimate caller would land on, and so the cross-model/cross-client
    bleed protections apply identically.
    """
    ttl = identity_anchor_ttl()
    if not base_fingerprint or not agent_uuid or ttl <= 0:
        return False
    candidates = _build_pin_fingerprint_candidates(
        base_fingerprint,
        client_hint=client_hint,
        model_type=model_type,
        user_agent=user_agent,
        include_unscoped_fallback=(
            base_fingerprint.startswith("oauth:")
            or not bool(client_hint or model_type)
        ),
    )
    if not candidates:
        return False

    pg_ok = False
    if _session_pg_shadow_enabled():
        try:
            pg_ok = await asyncio.wait_for(
                _set_identity_anchor_pg(
                    candidates, agent_uuid, session_key, client_session_id, ttl
                ),
                timeout=_PIN_PG_TIMEOUT,
            )
        except asyncio.TimeoutError:
            logger.debug("[IDENTITY_ANCHOR] PG write timed out — skipped")
        except Exception as e:
            logger.debug(f"[IDENTITY_ANCHOR] PG write skipped: {e}")

    redis_ok = False
    if _session_redis_enabled():
        try:
            redis_ok = await asyncio.wait_for(
                _set_identity_anchor_inner(
                    candidates, agent_uuid, session_key, client_session_id, ttl
                ),
                timeout=_PIN_REDIS_TIMEOUT,
            )
        except asyncio.TimeoutError:
            logger.debug("[IDENTITY_ANCHOR] Redis write timed out — skipped")
        except Exception as e:
            logger.debug(f"[IDENTITY_ANCHOR] Redis write skipped: {e}")

    return bool(pg_ok or redis_ok)


async def _set_identity_anchor_pg(
    candidates: list,
    agent_uuid: str,
    session_key: str,
    client_session_id: Optional[str],
    ttl: int,
) -> bool:
    from src.db import get_db

    db = get_db()
    set_fn = getattr(db, "set_identity_anchor_pg", None)
    if not callable(set_fn):
        return False
    wrote_any = False
    for fp in candidates:
        try:
            raw_res = set_fn(
                fp,
                agent_uuid,
                session_key,
                client_session_id=client_session_id,
                ttl_seconds=ttl,
            )
            res = await raw_res if inspect.isawaitable(raw_res) else raw_res
            if res is True:
                wrote_any = True
        except Exception as e:
            logger.debug(f"[IDENTITY_ANCHOR] PG write skipped for candidate: {e}")
    return wrote_any


async def _set_identity_anchor_inner(
    candidates: list,
    agent_uuid: str,
    session_key: str,
    client_session_id: Optional[str],
    ttl: int,
) -> bool:
    from src.cache.redis_client import get_redis
    import json as _json
    raw_redis = await get_redis()
    if not raw_redis:
        return False
    payload = _json.dumps({
        "agent_uuid": agent_uuid,
        "session_key": session_key,
        "client_session_id": client_session_id,
    })
    for fp in candidates:
        await raw_redis.setex(f"identity_anchor:{fp}", ttl, payload)
    return True


async def _lookup_identity_anchor_pg(base_fingerprint: str) -> Optional[Dict[str, Any]]:
    from src.db import get_db

    db = get_db()
    lookup_fn = getattr(db, "lookup_identity_anchor_pg", None)
    if not callable(lookup_fn):
        return None
    raw_rec = lookup_fn(base_fingerprint)
    rec = await raw_rec if inspect.isawaitable(raw_rec) else raw_rec
    if isinstance(rec, dict) and rec.get("agent_uuid"):
        return rec
    return None


async def lookup_identity_anchor(base_fingerprint: str) -> Optional[Dict[str, Any]]:
    """Return the anchored identity record for a fingerprint, or None.

    Reads PostgreSQL ``core.identity_anchors`` first when
    ``session_mirror_apply_enabled()`` is True; falls through to legacy Redis
    ONLY on clean PG miss when ``is_redis_enabled()`` is True (never on PG
    error/timeout). Zero Redis calls when Redis is disabled.
    """
    if not base_fingerprint:
        return None
    if _session_pg_apply_enabled():
        pg_ok = True
        try:
            pg_rec = await asyncio.wait_for(
                _lookup_identity_anchor_pg(base_fingerprint),
                timeout=_ONBOARD_PIN_PG_READ_TIMEOUT,
            )
            if pg_rec:
                return pg_rec
        except asyncio.TimeoutError:
            pg_ok = False
            logger.warning(
                f"[IDENTITY_ANCHOR] PG lookup timed out after {_ONBOARD_PIN_PG_READ_TIMEOUT}s"
            )
        except Exception as e:
            pg_ok = False
            logger.debug(f"[IDENTITY_ANCHOR] PG lookup failed: {e}")
        if not pg_ok or not _session_redis_enabled():
            return None

    if not _session_redis_enabled():
        return None
    try:
        return await asyncio.wait_for(
            _lookup_identity_anchor_inner(base_fingerprint),
            timeout=_PIN_REDIS_TIMEOUT,
        )
    except asyncio.TimeoutError:
        logger.warning(
            f"[IDENTITY_ANCHOR] lookup timed out after {_PIN_REDIS_TIMEOUT}s"
        )
        return None
    except Exception as e:
        logger.debug(f"[IDENTITY_ANCHOR] lookup failed: {e}")
        return None


async def _lookup_identity_anchor_inner(base_fingerprint: str) -> Optional[Dict[str, Any]]:
    from src.cache.redis_client import get_redis
    import json as _json
    raw_redis = await get_redis()
    if not raw_redis:
        return None
    data = await raw_redis.get(f"identity_anchor:{base_fingerprint}")
    if not data:
        return None
    parsed = _json.loads(data if isinstance(data, str) else data.decode())
    return parsed if isinstance(parsed, dict) else None


# Spawn reasons whose onboards must NOT displace an existing pin. The pin
# bridges argument-less calls from ONE long-lived client per fingerprint
# (the driver) back to its onboarded identity; in-process-spawned helpers
# (Task/Agent-tool subagents) share the driver's exact fingerprint (same
# host, same binary → same IP:UA, same client_hint, usually same model
# scope), so an unconditional pin write at their onboard CAPTURES the
# driver's fallback resolution. Incident 2026-06-10: across one operator
# session, each council dispatch's last-onboarded subagent took the pin —
# ~50 of the driver's check-ins scattered over seven subagent identities
# while the driver's own trajectory froze at its first hour. Dispatched children
# keep identity continuity the documented way (echoing the
# client_session_id their onboard returned); the NX write below only
# matters for the argument-less fallback they should not win.
#
# Matched against the EXPLICITLY-DECLARED spawn_reason argument only,
# not a descriptive default. A parent or prior thread nodes do not
# declare dispatch; an omitted reason defaults to "new_session".
# A fresh driver's succession onboard must be able to replace its dead
# predecessor's still-live pin.
# Honor-system boundary, accepted deliberately: a dispatched child that omits
# spawn_reason keeps the displacing write (today's behavior). The
# authoritative continuity path was never the pin — it is echoing
# client_session_id (resolution step 2, tier strong).
DISPATCHED_CHILD_PIN_NX_SPAWN_REASONS = DISPATCHED_CHILD_SPAWN_REASONS


async def set_onboard_pin(
    base_fingerprint: str,
    agent_uuid: str,
    client_session_id: str,
    *,
    client_hint: Optional[str] = None,
    model_type: Optional[str] = None,
    user_agent: Optional[str] = None,
    if_absent: bool = False,
    extra_candidates: Optional[list[str]] = None,
) -> bool:
    """Set a pin mapping a transport fingerprint to an onboarded agent.

    Called by handle_onboard_v2() after successful onboard. Writes to
    PostgreSQL ``core.onboard_pins`` first when ``session_mirror_shadow_enabled()``
    is True (default ON, preserving atomic NX semantics for dispatched children),
    and mirrors to Redis ONLY when ``is_redis_enabled()`` is True.

    Returns: True if the pin was set successfully (with ``if_absent``,
    True when at least one candidate slot was claimed).
    """
    if not base_fingerprint:
        logger.debug("[ONBOARD_PIN] No fingerprint — skip pin-set")
        return False

    candidates = _build_pin_fingerprint_candidates(
        base_fingerprint,
        client_hint=client_hint,
        model_type=model_type,
        user_agent=user_agent,
        include_unscoped_fallback=(
            base_fingerprint.startswith("oauth:")
            or not bool(client_hint or model_type)
        ),
    )
    if extra_candidates:
        prefix = f"{base_fingerprint}|"
        seen = set(candidates)
        for item in extra_candidates:
            if (
                isinstance(item, str)
                and (item == base_fingerprint or item.startswith(prefix))
                and item not in seen
            ):
                seen.add(item)
                candidates.append(item)
    if not candidates:
        return False

    # Rolling-upgrade NX guard: when if_absent=True and optional Redis is
    # enabled, inspect existing Redis onboard pins BEFORE writing PostgreSQL.
    # Otherwise a pre-cutover Redis-only driver pin would be displaced once the
    # child writes into an empty PG slot and PG-first reads take precedence.
    redis_preblocked: set[str] = set()
    if if_absent and _session_redis_enabled():
        from .persistence import _nx_fail_closed_enabled

        try:
            redis_preblocked = await asyncio.wait_for(
                _find_existing_redis_onboard_pins(candidates),
                timeout=_PIN_REDIS_TIMEOUT,
            )
        except asyncio.TimeoutError:
            if _nx_fail_closed_enabled():
                logger.warning(
                    "[ONBOARD_PIN] pre-PG Redis pin check timed out; failing closed "
                    "(UNITARES_NX_FAIL_CLOSED=1)"
                )
                return False
            logger.debug("[ONBOARD_PIN] pre-PG Redis pin check timed out — proceeding")
        except Exception as e:
            if _nx_fail_closed_enabled():
                logger.warning(
                    "[ONBOARD_PIN] pre-PG Redis pin check failed; failing closed "
                    "(UNITARES_NX_FAIL_CLOSED=1): %s",
                    e,
                )
                return False
            logger.debug(f"[ONBOARD_PIN] pre-PG Redis pin check skipped: {e}")

    pg_candidates = (
        [fp for fp in candidates if fp not in redis_preblocked]
        if redis_preblocked
        else candidates
    )

    # Primary write: PostgreSQL core.onboard_pins (default ON).
    pg_ok = False
    pg_failed = False
    pg_nx_blocked: set[str] = set()
    if pg_candidates and _session_pg_shadow_enabled():
        try:
            pg_ok, pg_nx_blocked = await asyncio.wait_for(
                _set_onboard_pins_pg(
                    pg_candidates, agent_uuid, client_session_id, if_absent=if_absent,
                ),
                timeout=_PIN_PG_TIMEOUT,
            )
        except asyncio.TimeoutError:
            pg_failed = True
            if _session_pg_apply_enabled():
                logger.warning(
                    f"[ONBOARD_PIN] PG pin-set timed out after {_PIN_PG_TIMEOUT}s"
                )
            else:
                logger.debug("[ONBOARD_PIN] PG pin-set timed out — skipped")
        except Exception as e:
            pg_failed = True
            if _session_pg_apply_enabled():
                logger.warning(f"[ONBOARD_PIN] PG pin-set failed: {e}")
            else:
                logger.debug(f"[ONBOARD_PIN] PG pin-set skipped: {e}")

    # When PostgreSQL is the primary pin store and the transactional PG write
    # failed (rolled back), do NOT mirror the new binding into Redis or claim
    # success — keep both stores consistent with the prior binding.
    if pg_failed and _session_pg_apply_enabled():
        return False

    # Optional mirror: Redis recent_onboard:* (zero Redis calls when disabled).
    redis_ok = False
    if _session_redis_enabled():
        if if_absent:
            # Only let PG NX conflicts veto Redis when PostgreSQL is authoritative
            # (APPLY=1). In rollback mode (APPLY=0), Redis is authoritative and a
            # stale PG shadow row must not block writing the Redis pin.
            redis_candidates = (
                [fp for fp in pg_candidates if fp not in pg_nx_blocked]
                if _session_pg_apply_enabled()
                else list(pg_candidates)
            )
        else:
            redis_candidates = candidates
        if redis_candidates:
            try:
                redis_ok = await asyncio.wait_for(
                    _set_onboard_pin_candidates_redis(
                        redis_candidates,
                        agent_uuid,
                        client_session_id,
                        if_absent=if_absent,
                    ),
                    timeout=_PIN_REDIS_TIMEOUT,
                )
            except asyncio.TimeoutError:
                logger.warning(
                    f"[ONBOARD_PIN] Redis pin-set timed out after {_PIN_REDIS_TIMEOUT}s"
                )
            except Exception as e:
                logger.warning(f"[ONBOARD_PIN] Could not mirror pin to Redis: {e}")

    return bool(pg_ok or redis_ok)


async def _find_existing_redis_onboard_pins(candidates: list[str]) -> set[str]:
    """Return candidate fingerprints already held by a live Redis onboard pin."""
    from src.cache.redis_client import get_redis

    raw_redis = await get_redis()
    if not raw_redis:
        return set()
    held: set[str] = set()
    for fp in candidates:
        pin_key = f"recent_onboard:{fp}"
        existing = await raw_redis.get(pin_key)
        if isinstance(existing, (str, bytes)) and len(existing) > 0:
            held.add(fp)
    return held


async def _set_onboard_pins_pg(
    candidates: list[str],
    agent_uuid: str,
    client_session_id: str,
    *,
    if_absent: bool = False,
) -> tuple[bool, set[str]]:
    """Atomically write candidate onboard pins to PostgreSQL core.onboard_pins.

    Uses ``db.set_onboard_pins_pg(...)`` (single PostgreSQL transaction) so
    multi-alias updates never leave partial splits on mid-batch failure.
    Returns ``(wrote_any, nx_blocked_fps)``. ``nx_blocked_fps`` records
    candidates where PostgreSQL explicitly returned ``False`` under
    ``if_absent=True`` (a live pin already holds the slot), so optional Redis
    mirroring does not displace the driver's slot either.
    """
    from unittest.mock import NonCallableMock
    from src.db import get_db

    db = get_db()
    if db is None:
        return False, set()

    def _explicit_db_method(name: str):
        if isinstance(db, NonCallableMock):
            if (
                name not in getattr(db, "__dict__", {})
                and name not in getattr(db, "_mock_children", {})
            ):
                return None
        fn = getattr(db, name, None)
        return fn if callable(fn) else None

    batch_fn = _explicit_db_method("set_onboard_pins_pg")
    if batch_fn is not None:
        raw_res = batch_fn(
            candidates,
            agent_uuid,
            client_session_id,
            ttl_seconds=_PIN_TTL,
            if_absent=if_absent,
        )
        res = await raw_res if inspect.isawaitable(raw_res) else raw_res
        if isinstance(res, tuple) and len(res) == 2:
            return bool(res[0]), set(res[1])
        if isinstance(res, bool):
            return res, set()
        return False, set()

    set_fn = _explicit_db_method("set_onboard_pin_pg")
    if set_fn is None:
        return False, set()

    if len(candidates) > 1 and not if_absent:
        raise RuntimeError(
            "Atomic multi-key onboard pin updates require db.set_onboard_pins_pg()"
        )

    # Single-key write (inherently atomic) or single-candidate fallback:
    # propagate any exception rather than swallowing partial failures.
    wrote_any = False
    nx_blocked: set[str] = set()
    for fp in candidates:
        raw_claimed = set_fn(
            fp,
            agent_uuid,
            client_session_id,
            ttl_seconds=_PIN_TTL,
            if_absent=if_absent,
        )
        claimed = await raw_claimed if inspect.isawaitable(raw_claimed) else raw_claimed
        if claimed is True:
            wrote_any = True
        elif claimed is False:
            if if_absent:
                nx_blocked.add(fp)
            else:
                raise RuntimeError(
                    f"onboard-pin PG write returned False for fingerprint {fp!r}"
                )
    return wrote_any, nx_blocked


async def _set_onboard_pin_inner(
    base_fingerprint: str,
    agent_uuid: str,
    client_session_id: str,
    *,
    client_hint: Optional[str] = None,
    model_type: Optional[str] = None,
    user_agent: Optional[str] = None,
    if_absent: bool = False,
    extra_candidates: Optional[list[str]] = None,
) -> bool:
    candidates = _build_pin_fingerprint_candidates(
        base_fingerprint,
        client_hint=client_hint,
        model_type=model_type,
        user_agent=user_agent,
        include_unscoped_fallback=(
            base_fingerprint.startswith("oauth:")
            or not bool(client_hint or model_type)
        ),
    )
    if extra_candidates:
        prefix = f"{base_fingerprint}|"
        seen = set(candidates)
        for item in extra_candidates:
            if (
                isinstance(item, str)
                and (item == base_fingerprint or item.startswith(prefix))
                and item not in seen
            ):
                seen.add(item)
                candidates.append(item)
    if not candidates:
        return False
    return await asyncio.wait_for(
        _set_onboard_pin_candidates_redis(
            candidates, agent_uuid, client_session_id, if_absent=if_absent
        ),
        timeout=_PIN_REDIS_TIMEOUT,
    )


async def _set_onboard_pin_candidates_redis(
    candidates: list[str],
    agent_uuid: str,
    client_session_id: str,
    *,
    if_absent: bool = False,
) -> bool:
    from src.cache.redis_client import get_redis
    import json as _json
    raw_redis = await get_redis()
    if not raw_redis:
        logger.warning("[ONBOARD_PIN] Redis not available for pin-setting")
        return False

    pin_data = _json.dumps({
        "agent_uuid": agent_uuid,
        "client_session_id": client_session_id,
    })
    if if_absent:
        wrote_any = False
        for fp in candidates:
            pin_key = f"recent_onboard:{fp}"
            # SET NX + EX: claim the slot only when empty. A standing pin
            # (the driver's) is left untouched — including its TTL, which
            # the driver's own lookups refresh.
            claimed = await raw_redis.set(pin_key, pin_data, ex=_PIN_TTL, nx=True)
            if claimed:
                wrote_any = True
                logger.info(
                    f"[ONBOARD_PIN] Claimed empty pin slot for agent "
                    f"{agent_uuid[:8]}... (nx)"
                )
            else:
                logger.info(
                    f"[ONBOARD_PIN] Pin slot already held — subagent "
                    f"{agent_uuid[:8]}... does not displace it (nx)"
                )
        return wrote_any

    pin_keys = [f"recent_onboard:{fp}" for fp in candidates]
    if len(pin_keys) == 1:
        await raw_redis.setex(pin_keys[0], _PIN_TTL, pin_data)
        logger.info(f"[ONBOARD_PIN] Set pin for agent {agent_uuid[:8]}...")
        return True

    from unittest.mock import NonCallableMock
    has_pipeline = (
        callable(getattr(raw_redis, "pipeline", None))
        and (
            not isinstance(raw_redis, NonCallableMock)
            or "pipeline" in getattr(raw_redis, "__dict__", {})
        )
    )
    if has_pipeline:
        async with raw_redis.pipeline(transaction=True) as pipe:
            for pin_key in pin_keys:
                queued = pipe.setex(pin_key, _PIN_TTL, pin_data)
                if asyncio.iscoroutine(queued):
                    await queued
            results = await pipe.execute()
        if results is None or len(results) != len(pin_keys) or not all(results):
            raise RuntimeError("Redis transactional pin pipeline did not commit all keys")
        logger.info(
            f"[ONBOARD_PIN] Set {len(pin_keys)} pins atomically for agent {agent_uuid[:8]}..."
        )
        return True

    if not isinstance(raw_redis, NonCallableMock):
        raise RuntimeError(
            "Atomic multi-key onboard pin updates require Redis pipeline(transaction=True)"
        )

    # Fallback for unittest.mock.AsyncMock doubles in unit tests: snapshot prior
    # values and roll back any partial prefix writes if a mocked setex fails.
    prior_values: Dict[str, Any] = {}
    prior_ttls: Dict[str, int] = {}
    if callable(getattr(raw_redis, "get", None)):
        for pin_key in pin_keys:
            prev = await raw_redis.get(pin_key)
            if isinstance(prev, (str, bytes)):
                prior_values[pin_key] = prev
                if callable(getattr(raw_redis, "ttl", None)):
                    rem = await raw_redis.ttl(pin_key)
                    if isinstance(rem, int) and rem > 0:
                        prior_ttls[pin_key] = rem
    written_keys: list[str] = []
    try:
        for pin_key in pin_keys:
            await raw_redis.setex(pin_key, _PIN_TTL, pin_data)
            written_keys.append(pin_key)
    except BaseException:
        for written_key in reversed(written_keys):
            try:
                if written_key in prior_values:
                    await asyncio.shield(
                        raw_redis.setex(
                            written_key,
                            prior_ttls.get(written_key, _PIN_TTL),
                            prior_values[written_key],
                        )
                    )
                elif callable(getattr(raw_redis, "delete", None)):
                    await asyncio.shield(raw_redis.delete(written_key))
            except Exception:
                pass
        raise
    logger.info(f"[ONBOARD_PIN] Set {len(pin_keys)} pins for agent {agent_uuid[:8]}...")
    return True
