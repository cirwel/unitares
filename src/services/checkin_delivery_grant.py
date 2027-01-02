"""Opaque signed delivery grants for Stage 2 BEAM check-in intake hand-off.

Implements the Python-only delivery grant contract from
``docs/proposals/active/checkin-intake-on-beam-v0.md`` §6 (Criterion 8) and §7.2:

- **Python-only signing and verification:** BEAM carries ``delivery_grant`` as
  opaque bytes and never mints, parses, or verifies it.
- **HKDF-SHA256 domain separation:** Signing keys are derived via RFC 5869
  HKDF-SHA256 using the distinct label ``unitares-checkin-delivery-grant-v1``
  from ``UNITARES_CHECKIN_DELIVERY_GRANT_SECRET`` when set, otherwise from
  ``src.continuity_secret.resolve()`` (``UNITARES_CONTINUITY_TOKEN_SECRET`` or
  the server's generated continuity secret file). Fails closed if no secret is
  configured — never uses an empty or hardcoded fallback key.
- **Arrival/delivery evidence ONLY, NEVER acceptance:** A valid delivery grant
  proves that Python accepted the caller's request at ingress with a specific
  identity, idempotency key, canonical content digest, and proof origin. On
  delivery, Python still performs full live PostgreSQL identity, pause,
  archive, revocation, and checkpoint admission checks.
- **Expiry parks, never silently drops:** An expired grant whose signature,
  audience, idempotency key, and content digest otherwise verify returns
  ``DELIVERY_GRANT_EXPIRED`` (``authorization_error``) so BEAM parks it for
  inspection/recovery rather than silently discarding it.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from typing import Any, Mapping, MutableMapping

from src import continuity_secret
from src.logging_utils import get_logger

logger = get_logger(__name__)

GRANT_SECRET_ENV = "UNITARES_CHECKIN_DELIVERY_GRANT_SECRET"
GRANT_TTL_ENV = "UNITARES_CHECKIN_INTAKE_GRANT_TTL_SECONDS"

DEFAULT_GRANT_TTL_SECONDS = 14_400  # 4 hours
MIN_GRANT_TTL_SECONDS = 1
MAX_GRANT_TTL_SECONDS = 7 * 86_400  # 7 days

GRANT_VERSION = 1
GRANT_PREFIX = "cdg.v1"
GRANT_AUDIENCE = "unitares.checkin_delivery.v1"
HKDF_DOMAIN_LABEL = b"unitares-checkin-delivery-grant-v1"
MAX_GRANT_BYTES = 8_192
MAX_CLOCK_SKEW_SECONDS = 60

DELIVERY_GRANT_FIELD = "delivery_grant"
_KWARGS_MAX_DEPTH = 4
_JSON_KWARGS_ERRORS = (ValueError, TypeError, RecursionError)

# Allowlisted descriptive transport-provenance fields copied from the original
# caller's SessionSignals into the Python-signed delivery grant and restored on
# authenticated delivery before phases.py:1079 builds S22 runtime_provenance.
# Identity, session, and privilege fields (mcp_session_id, x_session_id,
# oauth_client_id, peer_pid, unitares_operator_token, diagnostic_reader,
# same_machine) are strictly excluded.
TRANSPORT_PROVENANCE_OPTIONAL_FIELDS = (
    "user_agent",
    "client_hint",
    "reported_model",
    "model_provider",
    "model_provenance_source",
    "reported_harness_type",
    "harness_version",
    "harness_provenance_source",
    "adapter_type",
    "adapter_version",
)
TRANSPORT_PROVENANCE_FIELDS = ("transport",) + TRANSPORT_PROVENANCE_OPTIONAL_FIELDS
_TRANSPORT_PROVENANCE_ALLOWED_KEYS = frozenset(TRANSPORT_PROVENANCE_FIELDS)
_TRANSPORT_PROVENANCE_VALUE_MAX = 256
_TRANSPORT_PROVENANCE_SENSITIVE_RE = re.compile(
    r"(?i)(?:\bbearer\s+|\bapi[_-]?key\b|\bpassword\b|\bpasswd\b|"
    r"\bsecret\b|\btoken\s*[:=]|\bsk-[A-Za-z0-9_-]{8,})"
)


def _has_control_chars(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in text)


def extract_transport_provenance(
    signals: Any,
    *,
    fallback_client_hint: str | None = None,
    local_stdio: bool = False,
) -> dict[str, str] | None:
    """Extract a bounded, secret-free descriptive provenance snapshot from caller signals."""
    out: dict[str, str] = {}
    if signals is not None:
        for field in TRANSPORT_PROVENANCE_FIELDS:
            raw = getattr(signals, field, None)
            if not isinstance(raw, str):
                continue
            text = raw.strip()
            if not text or _has_control_chars(text) or _TRANSPORT_PROVENANCE_SENSITIVE_RE.search(text):
                continue
            if field == "user_agent":
                text = text[:_TRANSPORT_PROVENANCE_VALUE_MAX]
            elif len(text) > _TRANSPORT_PROVENANCE_VALUE_MAX:
                continue
            out[field] = text
    elif local_stdio:
        out["transport"] = "stdio"

    if (
        "client_hint" not in out
        and isinstance(fallback_client_hint, str)
        and fallback_client_hint.strip()
    ):
        hint = fallback_client_hint.strip()
        if (
            len(hint) <= _TRANSPORT_PROVENANCE_VALUE_MAX
            and not _has_control_chars(hint)
            and not _TRANSPORT_PROVENANCE_SENSITIVE_RE.search(hint)
        ):
            out["client_hint"] = hint

    return out or None


def _validate_transport_provenance_claim(raw: Any) -> tuple[bool, dict[str, str] | None]:
    """Fail-closed validation of ``transport_provenance`` decoded from a grant."""
    if raw is None:
        return True, None
    if not isinstance(raw, dict):
        return False, None
    cleaned: dict[str, str] = {}
    for k, v in raw.items():
        if k not in _TRANSPORT_PROVENANCE_ALLOWED_KEYS:
            return False, None
        if not isinstance(v, str):
            return False, None
        text = v.strip()
        if (
            not text
            or len(text) > _TRANSPORT_PROVENANCE_VALUE_MAX
            or _has_control_chars(text)
        ):
            return False, None
        cleaned[k] = text
    return True, cleaned or None

# Canonical check-in request projection imported read-only from
# `src.services.checkpoint_service` so grant digests can never drift from
# `capture_checkpoint_request`.
from src.services.checkpoint_service import (
    _EXTRA_SEMANTICS,
    _REQUEST_DEFAULTS,
    _scrub,
)


class DeliveryGrantConfigError(RuntimeError):
    """Raised when delivery grant signing/verification has no configured secret."""


@dataclass(frozen=True)
class DeliveryGrantClaims:
    """Verified claims carried inside a Python-signed delivery grant."""

    v: int
    aud: str
    jti: str
    iat: int
    exp: int
    agent_uuid: str
    queue_key: str
    idempotency_key: str
    content_digest: str
    proof_origin: str
    csid_transport_injected: bool
    received_at: str
    client_fingerprint: str | None = None
    alias_response_mode: str | None = None
    sync_state_alias: bool = False
    transport_provenance: dict[str, str] | None = None


@dataclass(frozen=True)
class DeliveryGrantVerification:
    """Fail-closed result of verifying a delivery grant against delivered args."""

    ok: bool
    claims: DeliveryGrantClaims | None = None
    error_code: str | None = None
    error_category: str | None = None
    reason: str | None = None


def delivery_grant_ttl_seconds(environ: Mapping[str, str] | None = None) -> int:
    """TTL in seconds for Stage 2 check-in delivery grants (default 14400 = 4 h)."""
    raw = (
        os.getenv("UNITARES_CHECKIN_INTAKE_GRANT_TTL_SECONDS", "14400")
        if environ is None
        else environ.get(GRANT_TTL_ENV, "")
    )
    raw = (raw or "").strip()
    if not raw:
        return DEFAULT_GRANT_TTL_SECONDS
    try:
        parsed = int(raw)
    except ValueError:
        logger.warning(
            "%s must be an integer in [%d, %d], got %r; using default %d",
            GRANT_TTL_ENV,
            MIN_GRANT_TTL_SECONDS,
            MAX_GRANT_TTL_SECONDS,
            raw,
            DEFAULT_GRANT_TTL_SECONDS,
        )
        return DEFAULT_GRANT_TTL_SECONDS
    if parsed < MIN_GRANT_TTL_SECONDS or parsed > MAX_GRANT_TTL_SECONDS:
        logger.warning(
            "%s=%d outside allowed [%d, %d]; using default %d",
            GRANT_TTL_ENV,
            parsed,
            MIN_GRANT_TTL_SECONDS,
            MAX_GRANT_TTL_SECONDS,
            DEFAULT_GRANT_TTL_SECONDS,
        )
        return DEFAULT_GRANT_TTL_SECONDS
    return parsed


def _hkdf_sha256(ikm: bytes, *, salt: bytes, info: bytes, length: int = 32) -> bytes:
    """RFC 5869 HKDF-SHA256 using stdlib hmac/hashlib."""
    if length <= 0 or length > 255 * hashlib.sha256().digest_size:
        raise ValueError("invalid HKDF output length")
    prk = hmac.new(salt, ikm, hashlib.sha256).digest()
    okm = bytearray()
    prev = b""
    counter = 1
    while len(okm) < length:
        prev = hmac.new(prk, prev + info + bytes([counter]), hashlib.sha256).digest()
        okm.extend(prev)
        counter += 1
    return bytes(okm[:length])


def _resolve_master_secret(
    environ: Mapping[str, str] | None = None,
) -> tuple[bytes, str] | None:
    """Optional dedicated HMAC/HKDF master secret for Stage 2 check-in delivery grants; falls back to UNITARES_CONTINUITY_TOKEN_SECRET."""
    dedicated = (
        os.getenv("UNITARES_CHECKIN_DELIVERY_GRANT_SECRET", "")
        if environ is None
        else (environ.get(GRANT_SECRET_ENV) or "")
    )
    if dedicated.strip():
        if continuity_secret.is_retired_compose_default(dedicated):
            logger.warning(
                "Check-in delivery grant env setting matches the retired compose default "
                "and will be ignored; configure a dedicated key or unset it to fall back "
                "to the continuity key"
            )
        else:
            return dedicated.encode("utf-8"), GRANT_SECRET_ENV
    return continuity_secret.resolve(environ)


def derive_grant_signing_key(
    environ: Mapping[str, str] | None = None,
) -> bytes | None:
    """Derive the 32-byte HKDF-SHA256 delivery-grant signing key, or None.

    Uses ``UNITARES_CHECKIN_DELIVERY_GRANT_SECRET`` when configured, falling
    back to the continuity secret (``UNITARES_CONTINUITY_TOKEN_SECRET`` or the
    server's generated secret file). Returns ``None`` when no usable secret is
    configured (fail-closed).
    """
    resolved = _resolve_master_secret(environ)
    if resolved is None:
        return None
    master_bytes, _source = resolved
    return _hkdf_sha256(
        master_bytes,
        salt=HKDF_DOMAIN_LABEL,
        info=HKDF_DOMAIN_LABEL,
        length=32,
    )


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(encoded: str) -> bytes:
    if not encoded or not encoded.isascii():
        raise ValueError("non-ascii base64url segment")
    padding = "=" * (-len(encoded) % 4)
    return base64.urlsafe_b64decode(encoded + padding)


def canonical_checkin_request_bytes(arguments: Mapping[str, Any]) -> bytes:
    """Build canonical check-in request bytes matching ``capture_checkpoint_request``."""
    from src.mcp_handlers.validators import apply_param_aliases

    normalized = dict(apply_param_aliases("process_agent_update", dict(arguments)))
    try:
        from src.provenance_context import recover_mangled_s22_provenance

        recover_mangled_s22_provenance(normalized)
    except Exception:
        pass
    request = {
        name: normalized.get(name, default)
        for name, default in _REQUEST_DEFAULTS.items()
    }
    request.update({name: normalized.get(name) for name in _EXTRA_SEMANTICS})
    return json.dumps(
        {"schema": "checkin.request.v1", "submitted": _scrub(request)},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8", errors="backslashreplace")


def canonical_checkin_content_digest(arguments: Mapping[str, Any]) -> str:
    """SHA-256 hex digest of canonical check-in arguments."""
    return hashlib.sha256(canonical_checkin_request_bytes(arguments)).hexdigest()


def mint_delivery_grant(
    *,
    agent_uuid: str,
    queue_key: str,
    idempotency_key: str,
    arguments: Mapping[str, Any],
    proof_origin: str,
    csid_transport_injected: bool,
    received_at: str | None = None,
    client_fingerprint: str | None = None,
    alias_response_mode: str | None = None,
    sync_state_alias: bool = False,
    transport_provenance: Mapping[str, Any] | None = None,
    ttl_seconds: int | None = None,
    now: float | None = None,
    environ: Mapping[str, str] | None = None,
) -> tuple[str, DeliveryGrantClaims]:
    """Mint an opaque signed delivery grant for one check-in hand-off.

    Raises ``DeliveryGrantConfigError`` if no signing secret is configured.
    """
    key = derive_grant_signing_key(environ)
    if key is None:
        raise DeliveryGrantConfigError(
            "Check-in delivery grant secret is not configured "
            f"(set {GRANT_SECRET_ENV} or {continuity_secret.ENV})"
        )

    for label, val in (
        ("agent_uuid", agent_uuid),
        ("queue_key", queue_key),
        ("idempotency_key", idempotency_key),
        ("proof_origin", proof_origin),
    ):
        if not isinstance(val, str) or not val.strip():
            raise ValueError(f"{label} must be a non-empty string")
    if len(idempotency_key.encode("utf-8")) > 200:
        raise ValueError("idempotency_key must be at most 200 UTF-8 bytes")

    ttl = delivery_grant_ttl_seconds(environ) if ttl_seconds is None else int(ttl_seconds)
    if ttl < MIN_GRANT_TTL_SECONDS or ttl > MAX_GRANT_TTL_SECONDS:
        raise ValueError(
            f"ttl_seconds must be in [{MIN_GRANT_TTL_SECONDS}, {MAX_GRANT_TTL_SECONDS}]"
        )

    now_ts = time.time() if now is None else float(now)
    iat = int(now_ts)
    exp = iat + ttl
    received_iso = received_at or datetime.fromtimestamp(now_ts, tz=timezone.utc).isoformat()
    digest = canonical_checkin_content_digest(arguments)
    jti = secrets.token_hex(16)

    clean_fingerprint = (
        client_fingerprint.strip()
        if isinstance(client_fingerprint, str) and client_fingerprint.strip()
        else None
    )
    clean_alias_mode = (
        alias_response_mode.strip()
        if isinstance(alias_response_mode, str) and alias_response_mode.strip()
        else None
    )
    clean_tp: dict[str, str] | None = None
    if transport_provenance is not None:
        tp_ok, clean_tp = _validate_transport_provenance_claim(dict(transport_provenance))
        if not tp_ok:
            raise ValueError("transport_provenance contains invalid fields or values")
    claims = DeliveryGrantClaims(
        v=GRANT_VERSION,
        aud=GRANT_AUDIENCE,
        jti=jti,
        iat=iat,
        exp=exp,
        agent_uuid=agent_uuid,
        queue_key=queue_key,
        idempotency_key=idempotency_key,
        content_digest=digest,
        proof_origin=proof_origin,
        csid_transport_injected=bool(csid_transport_injected),
        received_at=received_iso,
        client_fingerprint=clean_fingerprint,
        alias_response_mode=clean_alias_mode,
        sync_state_alias=bool(sync_state_alias),
        transport_provenance=clean_tp,
    )
    payload_dict: dict[str, Any] = {
        "v": claims.v,
        "aud": claims.aud,
        "jti": claims.jti,
        "iat": claims.iat,
        "exp": claims.exp,
        "agent_uuid": claims.agent_uuid,
        "queue_key": claims.queue_key,
        "idempotency_key": claims.idempotency_key,
        "content_digest": claims.content_digest,
        "proof_origin": claims.proof_origin,
        "csid_transport_injected": claims.csid_transport_injected,
        "received_at": claims.received_at,
    }
    if clean_fingerprint is not None:
        payload_dict["client_fingerprint"] = clean_fingerprint
    if clean_alias_mode is not None:
        payload_dict["alias_response_mode"] = clean_alias_mode
    if claims.sync_state_alias:
        payload_dict["sync_state_alias"] = True
    if clean_tp is not None:
        payload_dict["transport_provenance"] = clean_tp
    payload_bytes = json.dumps(
        payload_dict, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    payload_b64 = _b64url_encode(payload_bytes)
    signing_input = f"{GRANT_PREFIX}.{payload_b64}".encode("ascii")
    sig_b64 = _b64url_encode(hmac.new(key, signing_input, hashlib.sha256).digest())
    token = f"{GRANT_PREFIX}.{payload_b64}.{sig_b64}"
    if len(token.encode("ascii")) > MAX_GRANT_BYTES:
        raise ValueError("Minted delivery grant exceeds maximum byte bound")
    return token, claims


def _invalid(reason: str) -> DeliveryGrantVerification:
    return DeliveryGrantVerification(
        ok=False,
        claims=None,
        error_code="INVALID_DELIVERY_GRANT",
        error_category="authorization_error",
        reason=reason,
    )


def verify_delivery_grant(
    grant: Any,
    *,
    arguments: Mapping[str, Any],
    now: float | None = None,
    environ: Mapping[str, str] | None = None,
) -> DeliveryGrantVerification:
    """Verify an opaque delivery grant against the delivered check-in arguments.

    Checks in fail-closed order:
    1. Signing key present.
    2. Format, size bound, and constant-time HMAC-SHA256 signature (before JSON decode).
    3. Claim structure, version, audience, and ``received_at`` ISO timestamp.
    4. Exact ``idempotency_key`` and canonical ``content_digest`` match.
    5. Expiry (``now > exp``) -> returns ``DELIVERY_GRANT_EXPIRED`` with the
       otherwise-verified ``claims`` attached so ``receipt_only`` lookups can
       verify whether an earlier in-time attempt already landed.
    """
    key = derive_grant_signing_key(environ)
    if key is None:
        return _invalid("grant_secret_unconfigured")

    if not isinstance(grant, str) or not grant or not grant.isascii():
        return _invalid("grant_not_ascii_string")
    if len(grant) > MAX_GRANT_BYTES:
        return _invalid("grant_too_large")

    parts = grant.split(".")
    if len(parts) != 4 or f"{parts[0]}.{parts[1]}" != GRANT_PREFIX:
        return _invalid("grant_malformed_envelope")

    payload_b64, sig_b64 = parts[2], parts[3]
    if not payload_b64 or not sig_b64:
        return _invalid("grant_empty_segment")

    signing_input = f"{GRANT_PREFIX}.{payload_b64}".encode("ascii")
    expected_sig = _b64url_encode(hmac.new(key, signing_input, hashlib.sha256).digest())
    if not hmac.compare_digest(sig_b64, expected_sig):
        return _invalid("grant_signature_mismatch")

    try:
        raw_payload = _b64url_decode(payload_b64)
        payload = json.loads(raw_payload.decode("utf-8"))
    except Exception:
        return _invalid("grant_payload_unreadable")

    if not isinstance(payload, dict):
        return _invalid("grant_payload_not_object")

    if payload.get("v") != GRANT_VERSION:
        return _invalid("grant_unsupported_version")
    if payload.get("aud") != GRANT_AUDIENCE:
        return _invalid("grant_audience_mismatch")

    jti = payload.get("jti")
    iat = payload.get("iat")
    exp = payload.get("exp")
    agent_uuid = payload.get("agent_uuid")
    queue_key = payload.get("queue_key")
    idempotency_key = payload.get("idempotency_key")
    content_digest = payload.get("content_digest")
    proof_origin = payload.get("proof_origin")
    csid_transport_injected = payload.get("csid_transport_injected")
    received_at = payload.get("received_at")
    client_fingerprint = payload.get("client_fingerprint")
    alias_response_mode = payload.get("alias_response_mode")
    sync_state_alias_raw = payload.get("sync_state_alias", False)
    tp_ok, parsed_tp = _validate_transport_provenance_claim(
        payload.get("transport_provenance")
    )

    if (
        not tp_ok
        or not isinstance(sync_state_alias_raw, bool)
        or not isinstance(jti, str)
        or not jti.strip()
        or isinstance(iat, bool)
        or not isinstance(iat, int)
        or isinstance(exp, bool)
        or not isinstance(exp, int)
        or exp < iat
        or (exp - iat) > MAX_GRANT_TTL_SECONDS
        or not isinstance(agent_uuid, str)
        or not agent_uuid.strip()
        or not isinstance(queue_key, str)
        or not queue_key.strip()
        or not isinstance(idempotency_key, str)
        or not idempotency_key.strip()
        or len(idempotency_key.encode("utf-8")) > 200
        or not isinstance(content_digest, str)
        or len(content_digest) != 64
        or not isinstance(proof_origin, str)
        or not proof_origin.strip()
        or not isinstance(csid_transport_injected, bool)
        or not isinstance(received_at, str)
        or not received_at.strip()
        or (
            client_fingerprint is not None
            and (
                not isinstance(client_fingerprint, str)
                or not client_fingerprint.strip()
                or len(client_fingerprint) > 256
            )
        )
        or (
            alias_response_mode is not None
            and (
                not isinstance(alias_response_mode, str)
                or not alias_response_mode.strip()
                or len(alias_response_mode) > 64
            )
        )
    ):
        return _invalid("grant_claims_invalid")

    try:
        parsed_received = datetime.fromisoformat(received_at)
        if parsed_received.tzinfo is None:
            return _invalid("grant_received_at_naive")
    except ValueError:
        return _invalid("grant_received_at_invalid")

    delivered_key = arguments.get("idempotency_key")
    if not isinstance(delivered_key, str) or not hmac.compare_digest(
        delivered_key.encode("utf-8"), idempotency_key.encode("utf-8")
    ):
        return _invalid("grant_idempotency_key_mismatch")

    try:
        actual_digest = canonical_checkin_content_digest(arguments)
    except Exception:
        return _invalid("grant_arguments_not_canonicalizable")

    if not hmac.compare_digest(
        actual_digest.encode("ascii"), content_digest.encode("ascii")
    ):
        return _invalid("grant_content_digest_mismatch")

    claims = DeliveryGrantClaims(
        v=GRANT_VERSION,
        aud=GRANT_AUDIENCE,
        jti=jti,
        iat=iat,
        exp=exp,
        agent_uuid=agent_uuid,
        queue_key=queue_key,
        idempotency_key=idempotency_key,
        content_digest=content_digest,
        proof_origin=proof_origin,
        csid_transport_injected=csid_transport_injected,
        received_at=received_at,
        client_fingerprint=client_fingerprint.strip() if client_fingerprint is not None else None,
        alias_response_mode=(
            alias_response_mode.strip() if alias_response_mode is not None else None
        ),
        sync_state_alias=sync_state_alias_raw,
        transport_provenance=parsed_tp,
    )

    now_ts = time.time() if now is None else float(now)
    if iat > now_ts + MAX_CLOCK_SKEW_SECONDS:
        return _invalid("grant_issued_in_future")
    if now_ts > exp:
        return DeliveryGrantVerification(
            ok=False,
            claims=claims,
            error_code="DELIVERY_GRANT_EXPIRED",
            error_category="authorization_error",
            reason="delivery_grant_expired",
        )

    return DeliveryGrantVerification(ok=True, claims=claims)


def contains_delivery_grant(arguments: Any, _depth: int = 0) -> bool:
    """True when ``delivery_grant`` appears in ``arguments`` or nested ``kwargs``."""
    if not isinstance(arguments, Mapping):
        return False
    if DELIVERY_GRANT_FIELD in arguments:
        return True
    if _depth >= _KWARGS_MAX_DEPTH:
        return False
    for wrapper_key in ("kwargs", "arguments"):
        if wrapper_key not in arguments:
            continue
        wrapped = arguments[wrapper_key]
        if isinstance(wrapped, Mapping):
            if contains_delivery_grant(wrapped, _depth + 1):
                return True
        elif isinstance(wrapped, str):
            try:
                parsed = json.loads(wrapped)
                if isinstance(parsed, Mapping) and contains_delivery_grant(
                    parsed, _depth + 1
                ):
                    return True
            except _JSON_KWARGS_ERRORS:
                continue
    return False


def strip_delivery_grant(arguments: Any, _depth: int = 0) -> Any:
    """Remove and return top-level ``delivery_grant`` (also stripping nested copies)."""
    if not isinstance(arguments, MutableMapping):
        return None
    top = arguments.pop(DELIVERY_GRANT_FIELD, None)
    if _depth < _KWARGS_MAX_DEPTH:
        for wrapper_key in ("kwargs", "arguments"):
            if wrapper_key not in arguments:
                continue
            wrapped = arguments[wrapper_key]
            if isinstance(wrapped, MutableMapping):
                strip_delivery_grant(wrapped, _depth + 1)
            elif isinstance(wrapped, str):
                try:
                    parsed = json.loads(wrapped)
                    if isinstance(parsed, dict) and contains_delivery_grant(
                        parsed, _depth + 1
                    ):
                        strip_delivery_grant(parsed, _depth + 1)
                        arguments[wrapper_key] = json.dumps(parsed)
                except _JSON_KWARGS_ERRORS:
                    continue
    return top
