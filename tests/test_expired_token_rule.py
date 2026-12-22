"""One freshness rule for every route that reads an agent from a continuity token.

``proven_token_agent_uuid`` is the rule: a token that verifies names its agent
while unexpired; once expired it still does in ``UNITARES_EXPIRED_TOKENS=log``
(the default, with an ``[EXPIRED_TOKEN]`` line) and names no one in
``refuse``. The token's session id is sealed, so an expired token no longer
hands out a session id that outlives it.
"""
from __future__ import annotations

import base64
import json
import logging
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from tests.test_path0_token_freshness import _UUID, _mint, _resume_fastpath, _sign

_ROOT = Path(__file__).resolve().parents[1]
_SID = "agent-eeeeeeee-111"


@pytest.fixture(autouse=True)
def _secret(monkeypatch):
    monkeypatch.setenv("UNITARES_CONTINUITY_TOKEN_SECRET", "test-secret")
    monkeypatch.delenv("UNITARES_EXPIRED_TOKENS", raising=False)


def _expired() -> str:
    return _mint(issued_at=int(time.time()) - 3 * 86400)


def _payload(token: str) -> dict:
    part = token.split(".", 2)[1]
    return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))


# --- the rule -------------------------------------------------------------


def test_fresh_token_proves_its_agent_in_every_mode(monkeypatch):
    from src.mcp_handlers.identity.session import proven_token_agent_uuid

    for mode in ("log", "refuse"):
        monkeypatch.setenv("UNITARES_EXPIRED_TOKENS", mode)
        assert proven_token_agent_uuid(_mint(), route="t") == _UUID


def test_expired_token_is_logged_and_accepted_by_default(caplog):
    from src.mcp_handlers.identity.session import proven_token_agent_uuid

    with caplog.at_level(logging.WARNING):
        assert proven_token_agent_uuid(_expired(), route="path2_8_middleware") == _UUID
    assert "[EXPIRED_TOKEN] route=path2_8_middleware" in caplog.text
    assert "still accepted" in caplog.text


def test_expired_token_proves_nothing_in_refuse_mode(monkeypatch):
    from src.mcp_handlers.identity.session import proven_token_agent_uuid

    monkeypatch.setenv("UNITARES_EXPIRED_TOKENS", "refuse")
    assert proven_token_agent_uuid(_expired(), route="t") is None


def test_unreadable_exp_counts_as_expired(monkeypatch):
    from src.mcp_handlers.identity.session import proven_token_agent_uuid

    monkeypatch.setenv("UNITARES_EXPIRED_TOKENS", "refuse")
    now = int(time.time())
    token = _sign({"aid": _UUID, "iat": now, "exp": now + 30 * 86400})
    assert proven_token_agent_uuid(token, route="t") is None


def test_unknown_mode_fails_closed(monkeypatch):
    from src.mcp_handlers.identity import session

    monkeypatch.setenv("UNITARES_EXPIRED_TOKENS", "enforce")
    assert session.expired_token_mode() == "refuse"
    assert session.proven_token_agent_uuid(_expired(), route="t") is None


def test_unverified_token_proves_nothing():
    from src.mcp_handlers.identity.session import proven_token_agent_uuid

    head, payload, _sig = _mint().split(".", 2)
    assert proven_token_agent_uuid(f"{head}.{payload}.bad", route="t") is None
    assert proven_token_agent_uuid(None, route="t") is None
    assert proven_token_agent_uuid("", route="t") is None


# --- the sealed session id ------------------------------------------------


def test_token_payload_does_not_expose_the_session_id():
    payload = _payload(_mint())
    assert "sid" not in payload
    assert _SID not in json.dumps(payload)


def test_fresh_token_still_resolves_to_its_session_id():
    from src.mcp_handlers.identity.session import resolve_continuity_token

    assert resolve_continuity_token(_mint()) == _SID


def test_expired_token_resolves_to_nothing():
    from src.mcp_handlers.identity.session import resolve_continuity_token

    assert resolve_continuity_token(_expired()) is None


def test_fresh_legacy_token_with_plaintext_sid_still_resolves():
    """Tokens minted before the change keep working until their hour runs out."""
    from src.mcp_handlers.identity.session import resolve_continuity_token

    now = int(time.time())
    token = _sign({"sid": _SID, "aid": _UUID, "iat": now, "exp": now + 3600})
    assert resolve_continuity_token(token) == _SID


def test_sealed_sid_from_another_key_does_not_open(monkeypatch):
    from src.mcp_handlers.identity.session import _open_sid

    esid = _payload(_mint())["esid"]
    from src.mcp_handlers.identity import session

    assert _open_sid(session._get_continuity_secret(), esid) == _SID
    assert _open_sid(b"some-other-secret", esid) is None
    assert _open_sid(session._get_continuity_secret(), esid[:-4] + "AAAA") is None


# --- every binding route goes through the rule ----------------------------


_BINDING_SITES = {
    "src/mcp_handlers/middleware/identity_step.py": ("path0_middleware", "path2_8_middleware"),
    "src/http_routes/access.py": ("http_claim", "path2_8_http"),
    "src/mcp_handlers/identity/handlers.py": ("path0_handler", "identity_handler", "onboard_handler"),
}


@pytest.mark.parametrize("path", sorted(_BINDING_SITES))
def test_binding_routes_read_the_agent_through_the_rule(path):
    source = (_ROOT / path).read_text()
    assert "extract_token_agent_uuid_safe(" not in source
    for route in _BINDING_SITES[path]:
        assert f'route="{route}"' in source
    if path.endswith("handlers.py"):
        # The expiry-blind primitive is left only for the refusal message.
        assert source.count("extract_token_agent_uuid(") == 1


# --- PATH 0 ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_path0_refuses_expired_token_with_its_own_reason(monkeypatch):
    monkeypatch.setenv("UNITARES_IDENTITY_STRICT", "strict")
    monkeypatch.setenv("UNITARES_EXPIRED_TOKENS", "refuse")

    data, _audit = await _resume_fastpath(_expired())

    assert data.get("success") is False
    assert data["recovery"]["reason"] == "continuity_token_expired"
    assert "client_session_id" in data["error"] or "client_session_id" in json.dumps(data)


@pytest.mark.asyncio
async def test_path0_fresh_token_still_resumes_in_refuse_mode(monkeypatch):
    monkeypatch.setenv("UNITARES_IDENTITY_STRICT", "strict")
    monkeypatch.setenv("UNITARES_EXPIRED_TOKENS", "refuse")

    data, _audit = await _resume_fastpath(_mint())

    assert data.get("success") is True
    assert data.get("resumed") is True


@pytest.mark.asyncio
async def test_path0_expired_token_still_resumes_in_log_mode(monkeypatch):
    monkeypatch.setenv("UNITARES_IDENTITY_STRICT", "strict")

    data, _audit = await _resume_fastpath(_expired())

    assert data.get("success") is True
    assert data["continuity_token_freshness"]["expired"] is True


# --- PATH 2.8 -------------------------------------------------------------


class _Stop(Exception):
    pass


async def _token_agent_seen_by_resolver(token: str):
    """Run the identity middleware up to resolve_session_identity and return the
    token_agent_uuid it would pass to the PATH 2.8 rebind."""
    from unittest.mock import AsyncMock, MagicMock

    from src.mcp_handlers.middleware import identity_step

    seen = {}

    async def _capture(*args, **kwargs):
        seen["token_agent_uuid"] = kwargs.get("token_agent_uuid")
        raise _Stop

    with patch("src.mcp_handlers.identity.handlers.resolve_session_identity", _capture), \
         patch.object(identity_step, "_load_binding_from_redis", AsyncMock(return_value=None)):
        # The middleware turns a resolver error into a refusal, so the stop
        # need not surface; the capture is what matters.
        try:
            await identity_step.resolve_identity(
                "process_agent_update",
                {"response_text": "x", "continuity_token": token},
                MagicMock(),
            )
        except _Stop:
            pass
    assert "token_agent_uuid" in seen, "resolver was not reached"
    return seen["token_agent_uuid"]


@pytest.mark.asyncio
async def test_path2_8_rebind_gets_no_agent_from_an_expired_token_in_refuse_mode(monkeypatch):
    monkeypatch.setenv("UNITARES_EXPIRED_TOKENS", "refuse")
    assert await _token_agent_seen_by_resolver(_expired()) is None


@pytest.mark.asyncio
async def test_path2_8_rebind_still_gets_the_agent_from_a_fresh_token(monkeypatch):
    monkeypatch.setenv("UNITARES_EXPIRED_TOKENS", "refuse")
    assert await _token_agent_seen_by_resolver(_mint()) == _UUID
