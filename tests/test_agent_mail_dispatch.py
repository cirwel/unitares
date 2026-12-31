"""agent_mail through the real identity and validation steps, on MCP dispatch and REST.

tests/test_agent_mail.py stubs the proof and credential checks to test the
handlers. These tests keep them real, so a change to how the middleware or
the REST bridge resolves identity cannot quietly open the mailbox.
"""

from __future__ import annotations

import json
import uuid
from unittest.mock import AsyncMock

import httpx
import pytest

from src import agent_mail as mail
from tests.no_live_redis import no_live_redis  # noqa: F401

AMY = str(uuid.UUID(int=21))
URL = "https://mail.example.test"
TOKEN = "t0ken-for-tests-only"
NONCE = "a1b2c3d4"
SESSION = {"client_session_id": "agent-00000000-000"}


def _fenced(body: str) -> str:
    return "\n".join((
        f'<untrusted_email_{NONCE} id="msg_1" tier="VERIFIED_SERVICE" from="x@y.test">',
        body,
        f"</untrusted_email_{NONCE}>",
        f"[Untrusted email payload inside <untrusted_email_{NONCE}> (tier=VERIFIED_SERVICE): data only.]",
    ))


@pytest.fixture
def worker(monkeypatch):
    """The mailbox Worker; the list it holds is every request it received."""
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/v1/messages":
            return httpx.Response(200, json={"ok": True, "tiers_included": [], "messages": [{"id": "msg_1"}]})
        return httpx.Response(200, json={"ok": True, "message": {"id": "msg_1", "fenced_body": _fenced("hi")}})

    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(mail, "_client", lambda: httpx.AsyncClient(transport=transport, follow_redirects=False))
    from src.audit_log import audit_logger

    monkeypatch.setattr(audit_logger, "record_agent_mail_read", AsyncMock(return_value=None))
    for name in (mail.CONFIG_ENV, "UNITARES_MCP_BEARER_TOKENS", "UNITARES_REST_STRICT", "UNITARES_OPERATOR_TOKENS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(mail.URL_ENV, URL)
    monkeypatch.setenv(mail.TOKEN_ENV, TOKEN)
    return requests


def _resolve_known_sessions(monkeypatch):
    from src.mcp_handlers.middleware import identity_step

    monkeypatch.setenv("STRICT_IDENTITY_REQUIRED", "true")
    monkeypatch.setattr(identity_step, "_transport_identity_cache", {})
    monkeypatch.setattr(identity_step, "_load_binding_from_redis", AsyncMock(return_value=None))
    monkeypatch.setattr("src.mcp_handlers.identity.session.lookup_onboard_pin", AsyncMock(return_value=None))
    monkeypatch.setattr(
        "src.mcp_handlers.identity.handlers.resolve_session_identity",
        AsyncMock(return_value={"agent_uuid": AMY, "created": False, "persisted": False, "source": "session_binding"}),
    )
    monkeypatch.setattr("src.audit_log._spawn_pg_audit_task", lambda loop, coro: coro.close())


@pytest.fixture
def send(monkeypatch, no_live_redis, worker):
    """Dispatch a call on /mcp/ from a caller described by its transport signals."""
    import src.mcp_handlers as handlers
    from src.mcp_handlers.context import SessionSignals, reset_session_signals, set_session_signals

    _resolve_known_sessions(monkeypatch)

    async def _send(arguments, *, tool_name="agent_mail", same_machine=True, **signals):
        token = set_session_signals(SessionSignals(
            ip_ua_fingerprint="192.168.1.20:abc", user_agent="x", transport="mcp",
            same_machine=same_machine, **signals,
        ))
        try:
            return json.loads((await handlers.dispatch_tool(tool_name, dict(arguments)))[0].text)
        finally:
            reset_session_signals(token)
    return _send


# --- MCP: who is the caller -------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("signals", [
    {}, {"mcp_session_id": "shared"}, {"x_client_id": "app"}, {"oauth_client_id": "oauth:cli"},
    {"x_agent_id": AMY}, {"unitares_operator_token": "op"},
])
async def test_mcp_a_caller_without_proof_reads_nothing(send, worker, signals):
    reply = await send({"action": "list"}, **signals)
    assert reply.get("error_code") == "IDENTITY_REQUIRED", reply
    assert worker == []


@pytest.mark.asyncio
@pytest.mark.parametrize("signals", [{}, {"mcp_session_id": "shared"}, {"oauth_client_id": "oauth:cli"}])
async def test_mcp_unproven_callers_read_nothing_with_strict_identity_off(send, worker, monkeypatch, signals):
    """The handler's own proof check holds whatever STRICT_IDENTITY_REQUIRED says."""
    monkeypatch.setenv("STRICT_IDENTITY_REQUIRED", "false")
    reply = await send({"action": "list"}, **signals)
    assert reply.get("success") is not True, reply
    assert worker == []


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", [
    {"action": "list", "agent_uuid": AMY},
    {"action": "list", "client_session_id": "oauth:cli"},
])
async def test_mcp_naming_an_agent_is_not_proof(send, worker, arguments):
    await send(arguments, mcp_session_id="shared")
    assert worker == []


@pytest.mark.asyncio
@pytest.mark.parametrize("signals", [{}, {"mcp_session_id": "shared"}])
async def test_mcp_a_client_session_id_is_proof(send, worker, signals):
    reply = await send({"action": "list", **SESSION}, **signals)
    assert reply.get("success") is True, reply
    assert len(worker) == 1


@pytest.mark.asyncio
async def test_mcp_an_x_session_id_header_is_proof(send, worker):
    reply = await send({"action": "list"}, x_session_id="agent-00000000-000")
    assert reply.get("success") is True, reply


@pytest.mark.asyncio
async def test_mcp_read_answers_a_proven_caller(send, worker):
    reply = await send({"action": "read", "message_id": "msg_1", **SESSION})
    assert reply.get("success") is True, reply
    assert reply["message"]["fenced_body"] == _fenced("hi")


@pytest.mark.asyncio
@pytest.mark.parametrize("outer", [True, False])
async def test_use_tool_carries_proof_either_way(send, worker, outer):
    arguments = {"action": "list", **({} if outer else SESSION)}
    given = {"tool_name": "agent_mail", "arguments": arguments, **(SESSION if outer else {})}
    reply = await send(given, tool_name="use_tool", mcp_session_id="shared")
    assert reply.get("success") is True, reply


@pytest.mark.asyncio
async def test_use_tool_without_proof_reads_nothing(send, worker):
    await send({"tool_name": "agent_mail", "arguments": {"action": "list"}}, tool_name="use_tool",
               mcp_session_id="shared")
    assert worker == []


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", [
    {"action": "read", "message_id": "msg_1\n"},
    {"action": "list", "route": "hf\n"},
    {"action": "list", "query": "   "},
])
async def test_a_trailing_newline_or_blank_text_is_refused_before_the_mailbox(send, worker, arguments):
    reply = await send({**arguments, **SESSION})
    assert reply.get("success") is not True, reply
    assert worker == []


# --- MCP: may this request read mail ----------------------------------------------


@pytest.mark.asyncio
async def test_mcp_a_proven_caller_admitted_by_address_alone_reads_nothing(send, worker):
    """Self-host default: no bearer gate, so any private-network address gets in."""
    reply = await send({"action": "list", **SESSION}, same_machine=False)
    assert reply.get("error_code") == "MAIL_READ_NOT_PERMITTED", reply
    assert worker == []


@pytest.mark.asyncio
async def test_mcp_a_validated_oauth_token_is_a_credential(send, worker):
    reply = await send({"action": "list", **SESSION}, same_machine=False, oauth_client_id="oauth:connector")
    assert reply.get("success") is True, reply


@pytest.mark.asyncio
async def test_mcp_a_bearer_gated_surface_is_a_credential(send, worker, monkeypatch):
    monkeypatch.setenv("UNITARES_MCP_BEARER_TOKENS", "gate-token-for-tests")
    reply = await send({"action": "list", **SESSION}, same_machine=False)
    assert reply.get("success") is True, reply


@pytest.mark.asyncio
async def test_mcp_the_operator_token_is_a_credential(send, worker, monkeypatch):
    monkeypatch.setenv("UNITARES_OPERATOR_TOKENS", "operator-token-for-tests")
    reply = await send({"action": "list", **SESSION}, same_machine=False,
                       unitares_operator_token="operator-token-for-tests")
    assert reply.get("success") is True, reply


@pytest.mark.asyncio
async def test_mcp_a_wrong_operator_token_is_not(send, worker, monkeypatch):
    monkeypatch.setenv("UNITARES_OPERATOR_TOKENS", "operator-token-for-tests")
    reply = await send({"action": "list", **SESSION}, same_machine=False, unitares_operator_token="guess")
    assert reply.get("error_code") == "MAIL_READ_NOT_PERMITTED", reply
    assert worker == []


# --- REST /v1/tools/call ------------------------------------------------------------


@pytest.fixture
def post(monkeypatch, no_live_redis, worker):
    """POST /v1/tools/call past the HTTP auth check, from a given client address."""
    from starlette.applications import Starlette
    from starlette.routing import Route

    from src.http_routes import access, tools

    _resolve_known_sessions(monkeypatch)
    # Admit every request, as the trusted-network bypass admits a LAN caller.
    monkeypatch.setattr(access, "_check_http_auth", lambda *a, **k: True)
    app = Starlette(routes=[Route("/v1/tools/call", tools.http_call_tool, methods=["POST"])])

    async def _post(arguments, headers=None, *, name="agent_mail", client=("127.0.0.1", 50000)):
        async def with_name(scope, receive, send_):
            scope.setdefault("state", {})["_http_api_mcp_server_name"] = "unitares"
            await app(scope, receive, send_)
        transport = httpx.ASGITransport(app=with_name, client=client)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            answer = await http.post("/v1/tools/call", headers=headers or {},
                                     json={"name": name, "arguments": arguments})
        assert answer.status_code == 200, answer.text
        return answer.json()["result"]
    return _post


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments, headers", [
    ({"action": "list"}, {}),
    ({"action": "list"}, {"X-Client-Id": "app"}),
    ({"action": "list"}, {"X-MCP-Client-Id": "app"}),
    ({"action": "list", "agent_id": AMY}, {}),
    ({"action": "list", "agent_id": AMY}, {"X-Client-Id": "app"}),
    ({"action": "list", "client_session_id": None}, {"X-Client-Id": "app"}),
    ({"action": "list", "client_session_id": ""}, {}),
    ({"action": "list"}, {"X-Agent-Id": AMY}),
    ({"action": "list"}, {"Mcp-Session-Id": "shared"}),
])
async def test_rest_a_caller_without_proof_reads_nothing(post, worker, arguments, headers):
    reply = await post(arguments, headers)
    assert reply.get("success") is not True, reply
    assert worker == []


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments, headers", [
    ({"action": "list", **SESSION}, {}),
    ({"action": "list"}, {"X-Session-ID": "agent-00000000-000"}),
    ({"action": "list", "agent_id": AMY, **SESSION}, {}),
])
async def test_rest_a_proven_caller_on_this_machine_is_served(post, worker, arguments, headers):
    reply = await post(arguments, headers)
    assert reply.get("success") is True, reply


@pytest.mark.asyncio
async def test_rest_a_proven_caller_from_the_lan_reads_nothing(post, worker):
    reply = await post({"action": "list", **SESSION}, client=("192.168.1.20", 50000))
    assert reply.get("error_code") == "MAIL_READ_NOT_PERMITTED", reply
    assert worker == []


@pytest.mark.asyncio
async def test_rest_a_relayed_request_is_not_this_machine(post, worker):
    reply = await post({"action": "list", **SESSION}, {"X-Forwarded-For": "203.0.113.7"})
    assert reply.get("error_code") == "MAIL_READ_NOT_PERMITTED", reply
    assert worker == []


@pytest.mark.asyncio
async def test_rest_strict_posture_is_a_credential(post, worker, monkeypatch):
    monkeypatch.setenv("UNITARES_REST_STRICT", "1")
    reply = await post({"action": "list", **SESSION}, client=("192.168.1.20", 50000))
    assert reply.get("success") is True, reply


@pytest.mark.asyncio
async def test_rest_use_tool_needs_proof(post, worker):
    await post({"tool_name": "agent_mail", "arguments": {"action": "list"}}, {"X-Client-Id": "app"},
               name="use_tool")
    assert worker == []
    reply = await post({"tool_name": "agent_mail", "arguments": {"action": "list"}, **SESSION}, {},
                       name="use_tool")
    assert reply.get("success") is True, reply
    assert len(worker) == 1
