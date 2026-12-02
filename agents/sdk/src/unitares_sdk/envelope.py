"""Experimental canonical JSON and SHA-256 hash-chain envelope primitives.

Provides one stdlib-only canonical JSON serializer (reusing
``unitares_sdk.lease_plane.canonical``) and linear SHA-256 hash-chain helpers
following the ``countersign.trail.v1`` ``domain || 0x0A`` framing convention
(pinned against Watcher trail regression vectors in
``tests/vectors/canonical_chain_envelope.json``).

Experimental: public signatures may evolve while cross-repo envelopes converge.
"""

from __future__ import annotations

import hashlib
from typing import Any, Iterable, Mapping

from unitares_sdk.lease_plane.canonical import (
    CanonicalizationError,
    canonical_payload_bytes,
    canonical_payload_sha256,
)

__all__ = [
    "CanonicalizationError",
    "MAX_SAFE_INT",
    "canonical_json_bytes",
    "canonical_json_sha256",
    "trail_genesis_digest",
    "trail_step_digest",
    "compute_trail_commitment",
]

MAX_SAFE_INT = (1 << 53) - 1


def _validate_envelope_values(
    value: Any, *, context: str, strict_safe_int: bool
) -> None:
    if isinstance(value, bool):
        return
    if isinstance(value, str):
        if any(0xD800 <= ord(ch) <= 0xDFFF for ch in value):
            raise CanonicalizationError(
                f"string in {context} contains an invalid lone UTF-16 surrogate"
            )
        return
    if isinstance(value, int):
        if strict_safe_int and abs(value) > MAX_SAFE_INT:
            raise CanonicalizationError(
                f"integer {value} in {context} exceeds IEEE-754 safe integer bound ±{MAX_SAFE_INT}"
            )
        return
    if isinstance(value, Mapping):
        for k, v in value.items():
            if isinstance(k, str):
                _validate_envelope_values(
                    k, context=f"{context}.<key>", strict_safe_int=strict_safe_int
                )
            _validate_envelope_values(
                v, context=f"{context}.{k}", strict_safe_int=strict_safe_int
            )
        return
    if isinstance(value, (list, tuple)):
        for i, item in enumerate(value):
            _validate_envelope_values(
                item, context=f"{context}[{i}]", strict_safe_int=strict_safe_int
            )


def canonical_json_bytes(
    payload: Mapping[str, Any], *, strict_safe_int: bool = False
) -> bytes:
    """Serialize ``payload`` to canonical UTF-8 JSON bytes.

    Uses ``unitares_sdk.lease_plane.canonical`` (Unicode code-point key order,
    matching the Elixir canonicalizer). When ``strict_safe_int=True``, rejects
    integers outside ``±(2^53 - 1)`` for IEEE-754 JavaScript number safety;
    keys above ``U+FFFF`` still sort by Unicode code point rather than UTF-16
    code units.
    """
    _validate_envelope_values(payload, context="payload", strict_safe_int=strict_safe_int)
    return canonical_payload_bytes(payload)


def canonical_json_sha256(
    payload: Mapping[str, Any], *, strict_safe_int: bool = False
) -> str:
    """Return lowercase-hex SHA-256 of canonical JSON bytes."""
    _validate_envelope_values(payload, context="payload", strict_safe_int=strict_safe_int)
    return canonical_payload_sha256(payload)


def trail_genesis_digest(
    domain: str,
    header: Mapping[str, Any],
    *,
    strict_safe_int: bool = True,
) -> bytes:
    """Compute ``h_0 = SHA-256(domain || 0x0A || canonical(header))``."""
    if not isinstance(domain, str) or not domain or "\n" in domain or "\r" in domain:
        raise ValueError("domain must be a non-empty single-line string")
    prefix = domain.encode("utf-8") + b"\n"
    return hashlib.sha256(
        prefix + canonical_json_bytes(header, strict_safe_int=strict_safe_int)
    ).digest()


def trail_step_digest(
    prev_digest: bytes,
    record: Mapping[str, Any],
    *,
    strict_safe_int: bool = True,
) -> bytes:
    """Compute ``h_i = SHA-256(h_{i-1} || SHA-256(canonical(record_i)))``."""
    if not isinstance(prev_digest, (bytes, bytearray)) or len(prev_digest) != 32:
        raise ValueError("prev_digest must be a 32-byte SHA-256 digest")
    record_digest = hashlib.sha256(
        canonical_json_bytes(record, strict_safe_int=strict_safe_int)
    ).digest()
    return hashlib.sha256(bytes(prev_digest) + record_digest).digest()


def compute_trail_commitment(
    domain: str,
    header: Mapping[str, Any],
    records: Iterable[Mapping[str, Any]],
    *,
    strict_safe_int: bool = True,
) -> str:
    """Compute lowercase-hex ``h_n`` across ``header`` and ``records``."""
    digest = trail_genesis_digest(domain, header, strict_safe_int=strict_safe_int)
    for record in records:
        digest = trail_step_digest(digest, record, strict_safe_int=strict_safe_int)
    return digest.hex()
