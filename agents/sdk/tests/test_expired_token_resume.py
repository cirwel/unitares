"""An anchor whose continuity_token is expired, or about to be, resumes by its
saved keyed client_session_id, so a server that refuses expired tokens does
not strand it, and resuming that way can never mint a new agent."""
from __future__ import annotations

import base64
import json
import time
from unittest.mock import AsyncMock

import pytest

from unitares_sdk.agent import GovernanceAgent, _keyed_session_id_for, _token_usable_locally
from unitares_sdk.client import GovernanceClient
from unitares_sdk.errors import AgentArchivedError, IdentityDriftError
from unitares_sdk.models import IdentityResult

UUID = "eeeeeeee-1111-2222-3333-444444444444"
OTHER = "ffffffff-1111-2222-3333-444444444444"
KEYED = "agent-eeeeeeee-111-abcdefghijklmnopqrst"


class _Agent(GovernanceAgent):
    def __init__(self, **kwargs):
        super().__init__("TestAgent", **kwargs)

    async def run_cycle(self, client):  # pragma: no cover - not exercised
        return None


def _token(aid: str, *, exp) -> str:
    claims = {"aid": aid}
    if exp is not None:
        claims["exp"] = exp
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"v1.{payload}.sig"


def _client(uuid: str = UUID, *, archived=None):
    client = AsyncMock(spec=GovernanceClient)
    client.client_session_id = KEYED
    client.continuity_token = None
    client.agent_uuid = None
    result = IdentityResult(
        client_session_id=KEYED,
        uuid=uuid,
        continuity_token=_token(uuid, exp=int(time.time()) + 3600),
        archived=archived,
    )

    async def _identity(**kwargs):
        # The real client captures the response's token and uuid.
        client.continuity_token = result.continuity_token
        client.agent_uuid = result.uuid
        return result

    client.identity = AsyncMock(side_effect=_identity)
    client.call_tool = AsyncMock(return_value={"success": True, "agent": {"tags": []}})
    return client


def _agent(tmp_path, *, exp, session_id: str = KEYED):
    agent = _Agent(session_file=tmp_path / ".session")
    agent.agent_uuid = UUID
    agent.client_session_id = session_id
    agent.continuity_token = _token(UUID, exp=exp)
    agent._load_session = lambda: None
    return agent


def test_token_usable_locally():
    now = int(time.time())
    assert _token_usable_locally(_token("a", exp=now + 3600)) is True
    assert _token_usable_locally(_token("a", exp=now - 3600)) is False
    # Inside the skew window the token is about to fail on the server: switch early.
    assert _token_usable_locally(_token("a", exp=now + 10)) is False
    assert _token_usable_locally(_token("a", exp=now - 10)) is False
    # Longer-lived than any token the server mints: the server reads it as expired.
    assert _token_usable_locally(_token("a", exp=now + 30 * 86400)) is False
    # Unreadable exp, unreadable token, no token.
    assert _token_usable_locally(_token("a", exp=None)) is False
    assert _token_usable_locally(_token("a", exp=float(now + 600))) is False
    assert _token_usable_locally("not-a-token") is False
    assert _token_usable_locally(None) is False


def test_keyed_session_id_for():
    assert _keyed_session_id_for(KEYED, UUID) is True
    assert _keyed_session_id_for(KEYED, OTHER) is False
    assert _keyed_session_id_for("agent-eeeeeeee-111", UUID) is False  # legacy
    assert _keyed_session_id_for("sid-test", UUID) is False
    assert _keyed_session_id_for(None, UUID) is False


@pytest.mark.asyncio
async def test_expired_token_resumes_by_keyed_session_id(tmp_path):
    agent = _agent(tmp_path, exp=int(time.time()) - 2 * 3600)
    client = _client()

    await agent._ensure_identity(client)

    client.identity.assert_awaited_once()
    kwargs = client.identity.call_args.kwargs
    assert kwargs.get("client_session_id") == KEYED
    assert "agent_uuid" not in kwargs
    assert "continuity_token" not in kwargs
    assert _token_usable_locally(agent.continuity_token)


@pytest.mark.asyncio
async def test_unkeyed_session_id_never_takes_the_session_path(tmp_path):
    """A legacy or client-chosen id can miss and mint; only keyed ids are used."""
    agent = _agent(tmp_path, exp=int(time.time()) - 2 * 3600, session_id="agent-eeeeeeee-111")
    client = _client()

    await agent._ensure_identity(client)

    client.identity.assert_awaited_once()
    assert client.identity.call_args.kwargs.get("agent_uuid") == UUID


@pytest.mark.asyncio
async def test_fresh_token_keeps_the_uuid_fast_path(tmp_path):
    agent = _agent(tmp_path, exp=int(time.time()) + 3600)
    client = _client()

    await agent._ensure_identity(client)

    client.identity.assert_awaited_once()
    assert client.identity.call_args.kwargs.get("agent_uuid") == UUID


@pytest.mark.asyncio
async def test_token_refused_by_the_server_falls_back_to_the_session_id(tmp_path):
    """The client thought the token was fine; the server's clock said no."""
    agent = _agent(tmp_path, exp=int(time.time()) + 3600)
    client = _client()
    real = client.identity.side_effect
    calls = []

    async def _token_refused(**kwargs):
        calls.append(kwargs)
        if "agent_uuid" in kwargs:
            raise Exception("continuity_token_expired")
        return await real(**kwargs)

    client.identity = AsyncMock(side_effect=_token_refused)

    await agent._ensure_identity(client)

    assert [("agent_uuid" in c) for c in calls] == [True, False]
    assert calls[1].get("client_session_id") == KEYED


@pytest.mark.asyncio
async def test_session_id_naming_another_agent_raises(tmp_path):
    agent = _agent(tmp_path, exp=int(time.time()) - 2 * 3600)
    client = _client(uuid=OTHER)

    with pytest.raises(IdentityDriftError):
        await agent._ensure_identity(client)


@pytest.mark.asyncio
async def test_archived_answer_stops_without_trying_the_token_path(tmp_path):
    """The server said the agent is archived. Going on to PATH 0 would hide
    that behind a token refusal or resume it from a stale monitor."""
    agent = _agent(tmp_path, exp=int(time.time()) - 2 * 3600)
    client = _client(archived=True)

    with pytest.raises(AgentArchivedError):
        await agent._ensure_identity(client)

    assert client.identity.await_count == 1
    assert "agent_uuid" not in client.identity.call_args.kwargs


@pytest.mark.asyncio
async def test_archived_reply_leaves_no_fresh_token_on_the_client(tmp_path):
    """The archived warning still carries a fresh token. Declining it puts the
    client back as it was, so nothing later can send that token."""
    agent = _agent(tmp_path, exp=None)
    agent.continuity_token = None
    client = _client(archived=True)

    with pytest.raises(AgentArchivedError):
        await agent._resume_by_session_id(client)

    assert client.continuity_token is None
    assert client.agent_uuid is None
    assert client.client_session_id == KEYED


@pytest.mark.asyncio
async def test_archived_answer_after_a_token_refusal_names_the_archive(tmp_path):
    """A fresh-looking token that the server refuses falls back to the session
    id; an archived answer there is what the caller sees."""
    agent = _agent(tmp_path, exp=int(time.time()) + 3600)
    client = _client(archived=True)
    real = client.identity.side_effect

    async def _uuid_path_refused(**kwargs):
        if kwargs.get("agent_uuid"):
            raise Exception("continuity_token_expired")
        return await real(**kwargs)

    client.identity = AsyncMock(side_effect=_uuid_path_refused)

    with pytest.raises(AgentArchivedError):
        await agent._ensure_identity(client)


@pytest.mark.asyncio
async def test_failed_session_id_resume_falls_back_to_the_token_path(tmp_path):
    agent = _agent(tmp_path, exp=int(time.time()) - 2 * 3600)
    client = _client()
    real = client.identity.side_effect
    calls = []

    async def _first_fails(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise Exception("no binding")
        return await real(**kwargs)

    client.identity = AsyncMock(side_effect=_first_fails)

    await agent._ensure_identity(client)

    assert client.identity.await_count == 2
    assert client.identity.call_args.kwargs.get("agent_uuid") == UUID


@pytest.mark.asyncio
async def test_drift_reply_leaves_no_foreign_credentials_on_the_client(tmp_path):
    agent = _agent(tmp_path, exp=int(time.time()) - 2 * 3600)
    client = _client(uuid=OTHER)

    with pytest.raises(IdentityDriftError):
        await agent._resume_by_session_id(client)

    assert client.agent_uuid is None
    assert client.continuity_token is None
    assert client.client_session_id == KEYED


@pytest.mark.asyncio
async def test_drift_from_the_client_on_the_session_path_is_raised(tmp_path):
    """The real client raises IdentityDriftError itself when the reply names
    another agent; the session path must not read that as a miss."""
    agent = _agent(tmp_path, exp=int(time.time()) - 2 * 3600)
    client = _client()
    client.identity = AsyncMock(side_effect=IdentityDriftError(UUID, OTHER))

    with pytest.raises(IdentityDriftError):
        await agent._resume_by_session_id(client)


@pytest.mark.asyncio
async def test_uuid_path_drift_is_not_papered_over_by_the_session_path(tmp_path):
    """A fresh token's PATH 0 reply that names another agent raises at once;
    the session-id path is for refusals, not for a different agent."""
    agent = _agent(tmp_path, exp=int(time.time()) + 3600)
    client = _client()
    real = client.identity.side_effect

    async def _uuid_path_drifts(**kwargs):
        if kwargs.get("agent_uuid"):
            raise IdentityDriftError(UUID, OTHER)
        return await real(**kwargs)

    client.identity = AsyncMock(side_effect=_uuid_path_drifts)

    with pytest.raises(IdentityDriftError):
        await agent._ensure_identity(client)
    assert client.identity.await_count == 1


@pytest.mark.asyncio
async def test_local_save_error_does_not_retry_by_session_id(tmp_path):
    agent = _agent(tmp_path, exp=int(time.time()) + 3600)
    client = _client()

    def _boom():
        raise OSError("disk full")

    agent._save_session = _boom

    with pytest.raises(OSError):
        await agent._ensure_identity(client)
    assert client.identity.await_count == 1
