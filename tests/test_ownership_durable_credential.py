"""Ownership checks after a registry reload use the durable credential.

The registry stores an agent's key as ``core.identities.api_key_hash`` (a
SHA-256 digest; ``agent_storage`` writes it) and never returns the plaintext
on read. The cache loader therefore cannot repopulate ``meta.api_key``; if
ownership consulted only that field, every reloaded agent would read as
keyless and accept any key. These tests pin the hash fallback.
"""

from __future__ import annotations

import base64
import hashlib
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from src import agent_identity_auth
from src.agent_metadata_model import AgentMetadata, agent_metadata
from src.agent_metadata_persistence import _metadata_from_agent_record

KEY = "k" * 43


def _record(api_key_hash: str) -> SimpleNamespace:
    now = datetime.now(timezone.utc)
    return SimpleNamespace(
        agent_id="owner-test-agent",
        api_key="",
        api_key_hash=api_key_hash,
        status="active",
        created_at=now,
        updated_at=now,
        last_activity_at=now,
        tags=[],
        notes="",
        purpose=None,
        parent_agent_id=None,
        spawn_reason=None,
        health_status="unknown",
        metadata={},
    )


@pytest.fixture
def reloaded():
    def install(api_key_hash: str) -> AgentMetadata:
        meta = _metadata_from_agent_record(_record(api_key_hash), "2027-01-01T00:00:00+00:00")
        agent_metadata["owner-test-agent"] = meta
        return meta

    yield install
    agent_metadata.pop("owner-test-agent", None)


def test_loader_carries_the_durable_hash(reloaded):
    digest = hashlib.sha256(KEY.encode()).hexdigest()
    assert reloaded(digest).api_key_hash == digest


@pytest.mark.parametrize(
    "stored",
    [
        hashlib.sha256(KEY.encode()).hexdigest(),
        base64.b64encode(hashlib.sha256(KEY.encode()).digest()).decode(),
        KEY,  # legacy rows that hold the key itself, as core.verify_api_key accepts
    ],
)
def test_reloaded_agent_rejects_a_wrong_key_and_accepts_its_own(reloaded, stored):
    reloaded(stored)
    ok, _ = agent_identity_auth.verify_agent_ownership("owner-test-agent", "not-the-key")
    assert ok is False
    ok, err = agent_identity_auth.verify_agent_ownership("owner-test-agent", KEY)
    assert ok is True, err


def test_reloaded_agent_requires_a_key(reloaded):
    reloaded(hashlib.sha256(KEY.encode()).hexdigest())
    ok, _ = agent_identity_auth.verify_agent_ownership("owner-test-agent", "")
    assert ok is False
    ok, _ = agent_identity_auth.require_agent_auth("owner-test-agent", {})
    assert ok is False
    ok, _ = agent_identity_auth.require_agent_auth("owner-test-agent", {"api_key": "wrong"})
    assert ok is False
    ok, _ = agent_identity_auth.require_agent_auth("owner-test-agent", {"api_key": KEY})
    assert ok is True


def test_keyless_reloaded_agent_needs_no_key_unless_enforced(reloaded):
    reloaded("")
    assert agent_identity_auth.require_agent_auth("owner-test-agent", {})[0] is True
    assert agent_identity_auth.require_agent_auth("owner-test-agent", {}, enforce=True)[0] is False


@pytest.mark.parametrize(
    "encode",
    [
        lambda d: d.hex(),
        lambda d: base64.b64encode(d).decode(),
    ],
)
def test_submitting_the_stored_digest_does_not_authenticate(reloaded, encode):
    stored = encode(hashlib.sha256(KEY.encode()).digest())
    reloaded(stored)
    assert agent_identity_auth.verify_agent_ownership("owner-test-agent", stored)[0] is False


def test_redaction_scrubs_a_legacy_key_held_in_the_hash_column(reloaded):
    from src.agent_metadata_redaction import redacted_metadata

    meta = reloaded(KEY)
    meta.notes = f"pasted by mistake: {KEY}"
    assert KEY not in str(redacted_metadata(meta))


def test_agent_without_any_credential_keeps_keyless_behaviour(reloaded):
    reloaded("")
    ok, _ = agent_identity_auth.verify_agent_ownership("owner-test-agent", "anything")
    assert ok is True


def test_session_bound_still_skips_the_key(reloaded):
    reloaded(hashlib.sha256(KEY.encode()).hexdigest())
    ok, _ = agent_identity_auth.verify_agent_ownership("owner-test-agent", "", session_bound=True)
    assert ok is True


def test_in_process_plaintext_key_still_wins(reloaded):
    meta = reloaded("")
    meta.api_key = KEY
    assert agent_identity_auth.verify_agent_ownership("owner-test-agent", KEY)[0] is True
    assert agent_identity_auth.verify_agent_ownership("owner-test-agent", "wrong")[0] is False


@pytest.mark.parametrize("operator_caller", [False, True])
def test_metadata_responses_never_carry_the_hash(reloaded, operator_caller):
    from src.mcp_handlers.lifecycle.query import _metadata_dict_for_response

    meta = reloaded(KEY)  # a legacy row whose "hash" column holds the key
    payload = _metadata_dict_for_response(
        "owner-test-agent",
        meta,
        caller_uuid="owner-test-agent",
        operator_caller=operator_caller,
    )
    assert "api_key_hash" not in payload
    assert KEY not in str(payload)


def test_reloaded_agent_accepts_a_bcrypt_hash(reloaded):
    bcrypt = pytest.importorskip("bcrypt")
    reloaded(bcrypt.hashpw(KEY.encode(), bcrypt.gensalt(rounds=4)).decode())
    assert agent_identity_auth.verify_agent_ownership("owner-test-agent", KEY)[0] is True
    assert agent_identity_auth.verify_agent_ownership("owner-test-agent", "wrong")[0] is False


def test_bcrypt_hash_is_refused_without_the_library(reloaded, monkeypatch):
    import builtins

    real_import = builtins.__import__

    def no_bcrypt(name, *args, **kwargs):
        if name == "bcrypt":
            raise ImportError("bcrypt unavailable")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_bcrypt)
    bcrypt_hash = "$2b$04$" + "a" * 53
    reloaded(bcrypt_hash)
    assert agent_identity_auth.verify_agent_ownership("owner-test-agent", KEY)[0] is False
    assert agent_identity_auth.verify_agent_ownership("owner-test-agent", bcrypt_hash)[0] is False


@pytest.mark.parametrize(
    ("api_key", "stored_hash"),
    [
        ("", ""),
        (KEY, ""),
        ("", hashlib.sha256(KEY.encode()).hexdigest()),
        ("$2b$04$" + "a" * 53, "$2b$04$" + "a" * 53),
        ("$2x$04$" + "a" * 53, "$2x$04$" + "a" * 53),
        ("$2$04$" + "a" * 53, "$2$04$" + "a" * 53),
        ("\ud800", hashlib.sha256(KEY.encode()).hexdigest()),
    ],
)
def test_matches_stored_hash_rejects_empty_and_bcrypt_pass_the_hash(api_key, stored_hash):
    assert agent_identity_auth._matches_stored_hash(api_key, stored_hash) is False


def test_surrogate_key_is_rejected_not_raised(reloaded):
    meta = reloaded("")
    meta.api_key = KEY
    assert agent_identity_auth.verify_agent_ownership("owner-test-agent", "\ud800")[0] is False


@pytest.mark.parametrize("stored_plain", [False, True])
def test_non_ascii_keys_are_rejected_not_raised(reloaded, stored_plain):
    meta = reloaded(hashlib.sha256(KEY.encode()).hexdigest())
    if stored_plain:
        meta.api_key = KEY
    ok, _ = agent_identity_auth.verify_agent_ownership("owner-test-agent", "clé-incorrecte")
    assert ok is False


def test_non_ascii_key_matches_its_own_hash(reloaded):
    key = "clé" + "k" * 40
    reloaded(hashlib.sha256(key.encode()).hexdigest())
    assert agent_identity_auth.verify_agent_ownership("owner-test-agent", key)[0] is True
