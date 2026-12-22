"""An anchor whose continuity_token has expired resumes by its saved
client_session_id, so a server that refuses expired tokens does not strand it."""
from __future__ import annotations

import base64
import json
import time
from unittest.mock import AsyncMock

import pytest

from unitares_sdk.agent import GovernanceAgent, _token_expired_locally
from unitares_sdk.client import GovernanceClient
from unitares_sdk.errors import IdentityDriftError
from unitares_sdk.models import IdentityResult


class _Agent(GovernanceAgent):
    def __init__(self, **kwargs):
        super().__init__("TestAgent", **kwargs)

    async def run_cycle(self, client):  # pragma: no cover - not exercised
        return None


def _token(aid: str, *, exp: int | None) -> str:
    claims = {"aid": aid}
    if exp is not None:
        claims["exp"] = exp
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"v1.{payload}.sig"


def _client(uuid: str = "uuid-test"):
    client = AsyncMock(spec=GovernanceClient)
    client.client_session_id = "sid-test"
    client.continuity_token = None
    client.agent_uuid = None
    result = IdentityResult(
        client_session_id="sid-test",
        uuid=uuid,
        continuity_token=_token(uuid, exp=int(time.time()) + 3600),
    )

    async def _identity(**kwargs):
        # The real client captures the response's token and uuid.
        client.continuity_token = result.continuity_token
        client.agent_uuid = result.uuid
        return result

    client.identity = AsyncMock(side_effect=_identity)
    client.call_tool = AsyncMock(return_value={"success": True, "agent": {"tags": []}})
    return client


def _agent(tmp_path, *, exp: int | None):
    agent = _Agent(session_file=tmp_path / ".session")
    agent.agent_uuid = "uuid-test"
    agent.client_session_id = "sid-test"
    agent.continuity_token = _token("uuid-test", exp=exp)
    agent._load_session = lambda: None
    return agent


def test_token_expired_locally():
    now = int(time.time())
    assert _token_expired_locally(_token("a", exp=now - 3600)) is True
    assert _token_expired_locally(_token("a", exp=now + 3600)) is False
    # Inside the clock-skew allowance.
    assert _token_expired_locally(_token("a", exp=now - 10)) is False
    # Unreadable tokens are left to the server.
    assert _token_expired_locally(_token("a", exp=None)) is False
    assert _token_expired_locally("not-a-token") is False
    assert _token_expired_locally(None) is False


@pytest.mark.asyncio
async def test_expired_token_resumes_by_session_id(tmp_path):
    agent = _agent(tmp_path, exp=int(time.time()) - 2 * 3600)
    client = _client()

    await agent._ensure_identity(client)

    client.identity.assert_awaited_once()
    kwargs = client.identity.call_args.kwargs
    assert kwargs.get("client_session_id") == "sid-test"
    assert "agent_uuid" not in kwargs
    assert "continuity_token" not in kwargs
    assert not _token_expired_locally(agent.continuity_token)


@pytest.mark.asyncio
async def test_fresh_token_keeps_the_uuid_fast_path(tmp_path):
    agent = _agent(tmp_path, exp=int(time.time()) + 3600)
    client = _client()

    await agent._ensure_identity(client)

    kwargs = client.identity.call_args.kwargs
    assert kwargs.get("agent_uuid") == "uuid-test"


@pytest.mark.asyncio
async def test_session_id_naming_another_agent_raises(tmp_path):
    agent = _agent(tmp_path, exp=int(time.time()) - 2 * 3600)
    client = _client(uuid="uuid-other")

    with pytest.raises(IdentityDriftError):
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
    assert client.identity.call_args.kwargs.get("agent_uuid") == "uuid-test"
