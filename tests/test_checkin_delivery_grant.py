"""Unit tests for Stage 2 opaque signed check-in delivery grants."""

from __future__ import annotations

import base64
import hashlib
import json
from types import SimpleNamespace

import pytest

from src import continuity_secret
from src.services.checkin_delivery_grant import (
    GRANT_AUDIENCE,
    GRANT_SECRET_ENV,
    GRANT_TTL_ENV,
    DeliveryGrantConfigError,
    canonical_checkin_content_digest,
    contains_delivery_grant,
    delivery_grant_ttl_seconds,
    derive_grant_signing_key,
    mint_delivery_grant,
    strip_delivery_grant,
    verify_delivery_grant,
)
from src.services.checkpoint_service import capture_checkpoint_request


def _env(secret: str = "test-delivery-grant-secret-0123456789abcdef") -> dict[str, str]:
    return {GRANT_SECRET_ENV: secret}


def test_hkdf_domain_separation_and_fallback_to_continuity_secret(tmp_path):
    shared = "shared-master-secret-9876543210fedcba"
    dedicated_key = derive_grant_signing_key({GRANT_SECRET_ENV: shared})
    fallback_key = derive_grant_signing_key(
        {
            continuity_secret.ENV: shared,
            continuity_secret.FILE_ENV: str(tmp_path / "nonexistent"),
        }
    )
    assert dedicated_key is not None
    assert dedicated_key == fallback_key
    assert len(dedicated_key) == 32
    # Must be domain-separated from raw secret and continuity token key material.
    assert dedicated_key != hashlib.sha256(shared.encode()).digest()

    # Dedicated env var overrides continuity token secret when both are set.
    override_key = derive_grant_signing_key(
        {
            GRANT_SECRET_ENV: "dedicated-grant-secret-aaa",
            continuity_secret.ENV: shared,
        }
    )
    assert override_key is not None
    assert override_key != fallback_key


def test_fail_closed_when_no_secret_configured(monkeypatch, tmp_path):
    monkeypatch.setattr(continuity_secret, "_held", None)
    empty_env = {continuity_secret.FILE_ENV: str(tmp_path / "missing_secret")}
    assert derive_grant_signing_key(empty_env) is None

    with pytest.raises(DeliveryGrantConfigError):
        mint_delivery_grant(
            agent_uuid="agent-1",
            queue_key="agent-1",
            idempotency_key="k1",
            arguments={"response_text": "hi", "idempotency_key": "k1"},
            proof_origin="session_cache",
            csid_transport_injected=False,
            environ=empty_env,
        )

    res = verify_delivery_grant(
        "cdg.v1.e30.abc",
        arguments={"response_text": "hi", "idempotency_key": "k1"},
        environ=empty_env,
    )
    assert not res.ok
    assert res.error_code == "INVALID_DELIVERY_GRANT"
    assert res.reason == "grant_secret_unconfigured"


def test_content_digest_matches_capture_checkpoint_request_exactly():
    args = {
        "response_text": "Completed stage 2 handoff check",
        "complexity": 0.42,
        "confidence": 0.85,
        "task_type": "feature",
        "idempotency_key": "key-parity-1",
        "client_session_id": "agent-secret-session-should-be-excluded",
        "continuity_token": "v1.should-also-be-excluded",
        "response_mode": "compact",
        "provenance_context": {"harness_type": "antigravity", "api_key": "sk-secret"},
    }
    ctx = SimpleNamespace(arguments=dict(args))
    capture_checkpoint_request(ctx)
    expected_digest = hashlib.sha256(ctx.checkpoint_request).hexdigest()
    assert canonical_checkin_content_digest(args) == expected_digest

    # Changing proof or reply-shape fields must not alter content_digest.
    altered_proof = {
        **args,
        "client_session_id": "agent-other-session",
        "response_mode": "full",
        "lite": True,
        "delivery_grant": "cdg.v1.ignored.ignored",
    }
    assert canonical_checkin_content_digest(altered_proof) == expected_digest


def test_mint_and_verify_roundtrip_and_claims():
    env = _env()
    args = {
        "response_text": "Milestone report",
        "complexity": 0.5,
        "idempotency_key": "idem-123",
        "client_session_id": "agent-sess-1",
    }
    token, minted = mint_delivery_grant(
        agent_uuid="uuid-agent-1",
        queue_key="uuid-agent-1",
        idempotency_key="idem-123",
        arguments=args,
        proof_origin="session_cache",
        csid_transport_injected=True,
        received_at="2027-01-02T14:00:00+00:00",
        now=1_800_000_000.0,
        environ=env,
    )
    assert token.startswith("cdg.v1.")
    assert minted.v == 1
    assert minted.aud == GRANT_AUDIENCE
    assert minted.iat == 1_800_000_000
    assert minted.exp == 1_800_000_000 + 14_400
    assert minted.csid_transport_injected is True

    verified = verify_delivery_grant(
        token, arguments=args, now=1_800_000_100.0, environ=env
    )
    assert verified.ok is True
    assert verified.claims == minted
    assert verified.error_code is None


def test_verify_rejects_tampering_mismatched_key_and_digest():
    env = _env()
    args = {"response_text": "Original text", "complexity": 0.3, "idempotency_key": "k-1"}
    token, _ = mint_delivery_grant(
        agent_uuid="uuid-1",
        queue_key="uuid-1",
        idempotency_key="k-1",
        arguments=args,
        proof_origin="continuity_token",
        csid_transport_injected=False,
        now=1_800_000_000.0,
        environ=env,
    )

    # Tampered signature
    tampered_sig = token[:-1] + ("A" if token[-1] != "A" else "B")
    res = verify_delivery_grant(tampered_sig, arguments=args, now=1_800_000_010.0, environ=env)
    assert not res.ok
    assert res.error_code == "INVALID_DELIVERY_GRANT"
    assert res.error_category == "authorization_error"
    assert res.claims is None

    # Wrong signing secret
    wrong_secret = verify_delivery_grant(
        token, arguments=args, now=1_800_000_010.0, environ=_env("different-secret")
    )
    assert not wrong_secret.ok
    assert wrong_secret.error_code == "INVALID_DELIVERY_GRANT"

    # Mismatched idempotency_key
    wrong_key = verify_delivery_grant(
        token,
        arguments={**args, "idempotency_key": "k-2"},
        now=1_800_000_010.0,
        environ=env,
    )
    assert not wrong_key.ok
    assert wrong_key.error_code == "INVALID_DELIVERY_GRANT"
    assert wrong_key.reason == "grant_idempotency_key_mismatch"

    # Mismatched content_digest
    wrong_content = verify_delivery_grant(
        token,
        arguments={**args, "response_text": "Mutated text"},
        now=1_800_000_010.0,
        environ=env,
    )
    assert not wrong_content.ok
    assert wrong_content.error_code == "INVALID_DELIVERY_GRANT"
    assert wrong_content.reason == "grant_content_digest_mismatch"

    # Wrong audience crafted even with valid key
    parts = token.split(".")
    decoded = json.loads(base64.urlsafe_b64decode(parts[2] + "=="))
    decoded["aud"] = "wrong.aud"
    bad_payload = base64.urlsafe_b64encode(
        json.dumps(decoded, sort_keys=True, separators=(",", ":")).encode()
    ).rstrip(b"=").decode()
    import hmac as _hmac

    key = derive_grant_signing_key(env)
    assert key is not None
    sig = base64.urlsafe_b64encode(
        _hmac.new(key, f"cdg.v1.{bad_payload}".encode(), hashlib.sha256).digest()
    ).rstrip(b"=").decode()
    bad_aud = verify_delivery_grant(
        f"cdg.v1.{bad_payload}.{sig}",
        arguments=args,
        now=1_800_000_010.0,
        environ=env,
    )
    assert not bad_aud.ok
    assert bad_aud.error_code == "INVALID_DELIVERY_GRANT"
    assert bad_aud.reason == "grant_audience_mismatch"


def test_expired_grant_returns_delivery_grant_expired_only_when_digest_and_sig_match():
    env = _env()
    args = {"response_text": "Delayed check-in", "complexity": 0.4, "idempotency_key": "k-exp"}
    token, claims = mint_delivery_grant(
        agent_uuid="uuid-exp",
        queue_key="uuid-exp",
        idempotency_key="k-exp",
        arguments=args,
        proof_origin="session_cache",
        csid_transport_injected=False,
        ttl_seconds=10,
        now=1_800_000_000.0,
        environ=env,
    )

    expired = verify_delivery_grant(
        token, arguments=args, now=1_800_000_011.0, environ=env
    )
    assert not expired.ok
    assert expired.error_code == "DELIVERY_GRANT_EXPIRED"
    assert expired.error_category == "authorization_error"
    assert expired.claims == claims

    # Tampered content on an expired grant must fail as INVALID_DELIVERY_GRANT, not EXPIRED.
    expired_tampered = verify_delivery_grant(
        token,
        arguments={**args, "response_text": "Tampered"},
        now=1_800_000_011.0,
        environ=env,
    )
    assert not expired_tampered.ok
    assert expired_tampered.error_code == "INVALID_DELIVERY_GRANT"
    assert expired_tampered.claims is None


def test_ttl_env_validation():
    assert delivery_grant_ttl_seconds({}) == 14_400
    assert delivery_grant_ttl_seconds({GRANT_TTL_ENV: "300"}) == 300
    assert delivery_grant_ttl_seconds({GRANT_TTL_ENV: "0"}) == 14_400
    assert delivery_grant_ttl_seconds({GRANT_TTL_ENV: "not-an-int"}) == 14_400


def test_contains_and_strip_delivery_grant_nested():
    assert contains_delivery_grant({"delivery_grant": "cdg.v1.a.b"}) is True
    assert contains_delivery_grant({"kwargs": {"delivery_grant": "cdg.v1.a.b"}}) is True
    assert (
        contains_delivery_grant(
            {"kwargs": json.dumps({"delivery_grant": "cdg.v1.a.b"})}
        )
        is True
    )
    assert (
        contains_delivery_grant(
            {"tool_name": "process_agent_update", "arguments": {"delivery_grant": "x"}}
        )
        is True
    )
    assert contains_delivery_grant({"response_text": "clean"}) is False

    nested = {"delivery_grant": "top", "kwargs": {"delivery_grant": "inner", "x": 1}}
    popped = strip_delivery_grant(nested)
    assert popped == "top"
    assert not contains_delivery_grant(nested)
    assert nested["kwargs"] == {"x": 1}

    # Double-nested JSON string kwargs must also be detected and stripped cleanly.
    double_nested = {
        "kwargs": json.dumps({"kwargs": {"delivery_grant": "deep-secret", "keep": 2}})
    }
    assert contains_delivery_grant(double_nested) is True
    strip_delivery_grant(double_nested)
    assert contains_delivery_grant(double_nested) is False
    assert json.loads(double_nested["kwargs"])["kwargs"] == {"keep": 2}


def test_verify_rejects_oversized_ttl_and_retired_compose_secret(caplog, monkeypatch, tmp_path):
    env = _env()
    args = {"response_text": "ttl bound", "idempotency_key": "k-ttl"}
    token, _ = mint_delivery_grant(
        agent_uuid="u1",
        queue_key="u1",
        idempotency_key="k-ttl",
        arguments=args,
        proof_origin="session_cache",
        csid_transport_injected=False,
        now=1_800_000_000.0,
        environ=env,
    )
    # Forge a grant signed with the real key whose (exp - iat) exceeds MAX_GRANT_TTL_SECONDS.
    parts = token.split(".")
    decoded = json.loads(base64.urlsafe_b64decode(parts[2] + "=="))
    decoded["exp"] = decoded["iat"] + 30 * 86_400
    bad_payload = (
        base64.urlsafe_b64encode(
            json.dumps(decoded, sort_keys=True, separators=(",", ":")).encode()
        )
        .rstrip(b"=")
        .decode()
    )
    import hmac as _hmac

    key = derive_grant_signing_key(env)
    assert key is not None
    sig = (
        base64.urlsafe_b64encode(
            _hmac.new(key, f"cdg.v1.{bad_payload}".encode(), hashlib.sha256).digest()
        )
        .rstrip(b"=")
        .decode()
    )
    res = verify_delivery_grant(
        f"cdg.v1.{bad_payload}.{sig}",
        arguments=args,
        now=1_800_000_010.0,
        environ=env,
    )
    assert not res.ok
    assert res.error_code == "INVALID_DELIVERY_GRANT"

    # Retired compose default in UNITARES_CHECKIN_DELIVERY_GRANT_SECRET warns and fails closed.
    monkeypatch.setattr(continuity_secret, "_held", None)
    monkeypatch.setattr(
        continuity_secret, "is_retired_compose_default", lambda v: v == "retired-default"
    )
    with caplog.at_level("WARNING"):
        assert (
            derive_grant_signing_key(
                {
                    GRANT_SECRET_ENV: "retired-default",
                    continuity_secret.FILE_ENV: str(tmp_path / "missing"),
                }
            )
            is None
        )
    assert "retired compose default" in caplog.text
    assert "retired-default" not in caplog.text


def test_unicode_idempotency_key_and_client_fingerprint_roundtrip():
    env = _env()
    args = {
        "response_text": "Unicode key check-in",
        "complexity": 0.4,
        "idempotency_key": "café-键-🔑",
    }
    token, minted = mint_delivery_grant(
        agent_uuid="uuid-unicode-1",
        queue_key="uuid-unicode-1",
        idempotency_key="café-键-🔑",
        arguments=args,
        proof_origin="session_cache",
        csid_transport_injected=False,
        client_fingerprint="10.0.0.5:abcdef",
        now=1_800_000_000.0,
        environ=env,
    )
    assert minted.client_fingerprint == "10.0.0.5:abcdef"

    verified = verify_delivery_grant(
        token, arguments=args, now=1_800_000_010.0, environ=env
    )
    assert verified.ok is True
    assert verified.claims == minted

    mismatch = verify_delivery_grant(
        token,
        arguments={**args, "idempotency_key": "café-other"},
        now=1_800_000_010.0,
        environ=env,
    )
    assert not mismatch.ok
    assert mismatch.error_code == "INVALID_DELIVERY_GRANT"
    assert mismatch.reason == "grant_idempotency_key_mismatch"
