"""Tests for unitares_sdk.envelope canonical JSON and hash-chain commitments."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from unitares_sdk.envelope import (
    MAX_SAFE_INT,
    CanonicalizationError,
    canonical_json_bytes,
    canonical_json_sha256,
    compute_trail_commitment,
    trail_genesis_digest,
    trail_step_digest,
)

_VECTORS_DIR = Path(__file__).resolve().parents[3] / "tests" / "vectors"
_EFFECT_VECTORS = json.loads((_VECTORS_DIR / "effect_payload_canonical.json").read_text(encoding="utf-8"))
_CHAIN_VECTORS = json.loads((_VECTORS_DIR / "canonical_chain_envelope.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    "vector", _EFFECT_VECTORS["vectors"], ids=[v["name"] for v in _EFFECT_VECTORS["vectors"]]
)
def test_envelope_matches_effect_payload_canonical_vectors(vector):
    assert canonical_json_bytes(vector["payload"]) == vector["canonical"].encode("utf-8")
    assert canonical_json_sha256(vector["payload"]) == vector["sha256"]


@pytest.mark.parametrize(
    "reject", _EFFECT_VECTORS["rejects"], ids=[r["name"] for r in _EFFECT_VECTORS["rejects"]]
)
def test_envelope_rejects_non_canonical_vectors(reject):
    with pytest.raises(CanonicalizationError):
        canonical_json_sha256(reject["payload"])


def test_trail_commitment_reproduces_countersign_vectors():
    domain = _CHAIN_VECTORS["domain"]
    header = _CHAIN_VECTORS["header"]
    records = _CHAIN_VECTORS["records"]
    expected = _CHAIN_VECTORS["expected_steps"]

    h0 = trail_genesis_digest(domain, header)
    assert h0.hex() == _CHAIN_VECTORS["h0"]

    cur = h0
    for rec, want in zip(records, expected, strict=True):
        cur = trail_step_digest(cur, rec)
        assert cur.hex() == want

    assert compute_trail_commitment(domain, header, records) == expected[-1]
    assert compute_trail_commitment(domain, header, []) == _CHAIN_VECTORS["h0"]


def test_strict_safe_int_and_input_validation():
    assert canonical_json_bytes({"n": MAX_SAFE_INT}, strict_safe_int=True)
    with pytest.raises(CanonicalizationError, match="safe integer"):
        canonical_json_bytes({"n": MAX_SAFE_INT + 1}, strict_safe_int=True)
    with pytest.raises(CanonicalizationError, match="safe integer"):
        canonical_json_bytes({"nested": [-(MAX_SAFE_INT + 1)]}, strict_safe_int=True)
    with pytest.raises(ValueError, match="32-byte"):
        trail_step_digest(b"short", {"seq": 1})
    with pytest.raises(ValueError, match="domain"):
        trail_genesis_digest("bad\ndomain", {"seq": 1})
    with pytest.raises(CanonicalizationError, match="surrogate"):
        canonical_json_bytes({"s": "\ud800"})
    with pytest.raises(CanonicalizationError, match="surrogate"):
        canonical_json_sha256({"\udfff": 1})
    with pytest.raises(CanonicalizationError, match="surrogate"):
        compute_trail_commitment("countersign.trail.v1", {"h": "\ud800"}, [])
