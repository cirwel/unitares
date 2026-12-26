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
        # No binding route in the handler reads a token's agent expiry-blind.
        assert "extract_token_agent_uuid(" not in source


# --- PATH 0 ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_path0_refuses_expired_token_with_its_own_reason(monkeypatch):
    monkeypatch.setenv("UNITARES_IDENTITY_STRICT", "strict")
    monkeypatch.setenv("UNITARES_EXPIRED_TOKENS", "refuse")

    data, _audit = await _resume_fastpath(_expired())

    assert data.get("success") is False
    assert data["recovery"]["reason"] == "continuity_token_expired"
    # The repair names the session id to pass; identity(resume=true) alone,
    # with no session header, would mint a fresh agent.
    assert "client_session_id=<saved id>" in data["error"]


@pytest.mark.asyncio
async def test_path0_expired_own_token_raises_no_hijack_alert(monkeypatch):
    """An agent's own signed token that merely expired is not a hijack attempt:
    PATH 0 refuses it without broadcasting identity_hijack_suspected."""
    monkeypatch.setenv("UNITARES_IDENTITY_STRICT", "strict")
    monkeypatch.setenv("UNITARES_EXPIRED_TOKENS", "refuse")

    with patch(
        "src.mcp_handlers.identity.handlers._emit_identity_hijack_event"
    ) as emit:
        data, _audit = await _resume_fastpath(_expired())

    assert data["recovery"]["reason"] == "continuity_token_expired"
    emit.assert_not_called()


@pytest.mark.asyncio
async def test_path0_log_mode_expired_own_token_raises_no_hijack_alert(monkeypatch):
    """Identity strictness at log, expired tokens at refuse: the caller's own
    expired token is stale proof, not a hijack attempt."""
    monkeypatch.setenv("UNITARES_IDENTITY_STRICT", "log")
    monkeypatch.setenv("UNITARES_EXPIRED_TOKENS", "refuse")

    with patch(
        "src.mcp_handlers.identity.handlers._emit_identity_hijack_event"
    ) as emit:
        await _resume_fastpath(_expired())

    emit.assert_not_called()


@pytest.mark.asyncio
async def test_path0_log_mode_bare_uuid_still_raises_the_hijack_alert(monkeypatch):
    monkeypatch.setenv("UNITARES_IDENTITY_STRICT", "log")
    monkeypatch.setenv("UNITARES_EXPIRED_TOKENS", "refuse")

    with patch(
        "src.mcp_handlers.identity.handlers._emit_identity_hijack_event"
    ) as emit:
        await _resume_fastpath(None)

    emit.assert_called_once()


@pytest.mark.asyncio
async def test_path0_bare_uuid_still_raises_the_hijack_alert(monkeypatch):
    monkeypatch.setenv("UNITARES_IDENTITY_STRICT", "strict")
    monkeypatch.setenv("UNITARES_EXPIRED_TOKENS", "refuse")

    with patch(
        "src.mcp_handlers.identity.handlers._emit_identity_hijack_event"
    ) as emit:
        data, _audit = await _resume_fastpath(None)

    assert data["recovery"]["reason"] == "bare_uuid_resume_denied"
    emit.assert_called_once()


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


# --- one decode, no fail-open ----------------------------------------------


def test_rule_reads_agent_and_expiry_from_one_decode(monkeypatch):
    """A second verification that failed used to read as "not expired"."""
    from src.mcp_handlers.identity import session

    monkeypatch.setenv("UNITARES_EXPIRED_TOKENS", "refuse")
    token = _expired()
    real = session._decode_token_payload
    calls = []

    def _once(t):
        calls.append(t)
        return real(t) if len(calls) == 1 else None

    monkeypatch.setattr(session, "_decode_token_payload", _once)
    assert session.proven_token_agent_uuid(token, route="t") is None
    assert len(calls) == 1


def test_rule_proves_nothing_when_decoding_raises(monkeypatch):
    from src.mcp_handlers.identity import session

    def _boom(t):
        raise RuntimeError("secret unavailable")

    monkeypatch.setattr(session, "_decode_token_payload", _boom)
    assert session.proven_token_agent_uuid(_mint(), route="t") is None


# --- PATH 0 through the full dispatcher ------------------------------------


@pytest.mark.asyncio
async def test_dispatched_path0_with_expired_token_gets_continuity_token_expired(monkeypatch):
    """The middleware runs before the handler; the caller must still get the
    expired-token refusal, not bare_uuid_resume_denied."""
    from unittest.mock import AsyncMock, MagicMock

    from src.mcp_handlers import dispatch_tool
    from src.mcp_handlers.middleware import identity_step

    monkeypatch.setenv("UNITARES_IDENTITY_STRICT", "strict")
    monkeypatch.setenv("UNITARES_EXPIRED_TOKENS", "refuse")
    fake_server = MagicMock(monitors={_UUID: object()}, agent_metadata={})
    with patch("src.mcp_handlers.shared.get_mcp_server", return_value=fake_server), \
         patch.object(identity_step, "_load_binding_from_redis", AsyncMock(return_value=None)), \
         patch("src.mcp_handlers.identity.handlers._schedule_path0_audit_write", side_effect=lambda w: None):
        result = await dispatch_tool(
            "identity", {"agent_uuid": _UUID, "continuity_token": _expired(), "resume": True}
        )
    data = json.loads(result[0].text)
    assert data.get("success") is False
    assert data["recovery"]["reason"] == "continuity_token_expired"


@pytest.mark.asyncio
async def test_middleware_names_the_expired_token_refusal(monkeypatch):
    from unittest.mock import MagicMock

    from src.mcp_handlers.middleware import identity_step

    monkeypatch.setenv("UNITARES_IDENTITY_STRICT", "strict")
    monkeypatch.setenv("UNITARES_EXPIRED_TOKENS", "refuse")
    ctx = MagicMock()
    ctx.strict_reject = False
    ctx.identity_result = None
    with patch("src.mcp_handlers.context.get_session_signals", return_value=None):
        _, _, out = await identity_step.resolve_identity(
            "identity",
            {"agent_uuid": _UUID, "continuity_token": _expired(), "resume": True},
            ctx,
        )
    assert out.strict_reject is True
    assert out.identity_result["reason"] == "continuity_token_expired"


@pytest.mark.parametrize(
    ("token", "alerts"),
    [("expired", 0), (None, 1)],
    ids=["expired-own-token", "bare-uuid"],
)
@pytest.mark.asyncio
async def test_middleware_log_mode_alerts_only_on_a_bare_uuid(monkeypatch, token, alerts):
    from unittest.mock import AsyncMock, MagicMock

    from src.mcp_handlers.middleware import identity_step

    monkeypatch.setenv("UNITARES_IDENTITY_STRICT", "log")
    monkeypatch.setenv("UNITARES_EXPIRED_TOKENS", "refuse")
    ctx = MagicMock()
    ctx.strict_reject = False
    ctx.identity_result = None
    broadcaster = MagicMock()
    broadcaster.broadcast_event = AsyncMock()
    args = {"agent_uuid": _UUID, "resume": True}
    if token == "expired":
        args["continuity_token"] = _expired()
    with patch("src.mcp_handlers.context.get_session_signals", return_value=None), \
         patch(
             "src.mcp_handlers.identity.handlers.get_broadcaster",
             return_value=broadcaster,
         ):
        try:
            await identity_step.resolve_identity("identity", args, ctx)
        except Exception:
            pass  # later resolution steps need a server; only the alert matters
    hijack = [
        c for c in broadcaster.broadcast_event.await_args_list
        if "identity_hijack_suspected" in repr(c)
    ]
    assert len(hijack) == alerts
