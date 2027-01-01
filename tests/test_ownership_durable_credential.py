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
