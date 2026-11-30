"""Experimental canonical JSON and SHA-256 hash-chain envelope primitives.

Provides one stdlib-only canonical JSON serializer (reusing
``unitares_sdk.lease_plane.canonical``) and linear SHA-256 hash-chain helpers
compatible with ``countersign.trail.v1`` commitments.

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


def _validate_safe_ints(value: Any, *, context: str) -> None:
    if isinstance(value, bool):
        return
    if isinstance(value, int):
        if abs(value) > MAX_SAFE_INT:
            raise CanonicalizationError(
                f"integer {value} in {context} exceeds IEEE-754 safe integer bound ±{MAX_SAFE_INT}"
            )
        return
    if isinstance(value, Mapping):
        for k, v in value.items():
            _validate_safe_ints(v, context=f"{context}.{k}")
        return
    if isinstance(value, (list, tuple)):
        for i, item in enumerate(value):
            _validate_safe_ints(item, context=f"{context}[{i}]")


def canonical_json_bytes(
    payload: Mapping[str, Any], *, strict_safe_int: bool = False
) -> bytes:
    """Serialize ``payload`` to canonical UTF-8 JSON bytes.

    When ``strict_safe_int=True``, rejects integers outside ``±(2^53 - 1)`` so
    hashes remain identical across Python and JavaScript verifiers.
    """
    if strict_safe_int:
        _validate_safe_ints(payload, context="payload")
    return canonical_payload_bytes(payload)


def canonical_json_sha256(
    payload: Mapping[str, Any], *, strict_safe_int: bool = False
) -> str:
    """Return lowercase-hex SHA-256 of canonical JSON bytes."""
    if strict_safe_int:
        _validate_safe_ints(payload, context="payload")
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
