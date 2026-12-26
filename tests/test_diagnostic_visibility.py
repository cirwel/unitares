"""Diagnostic access on the Python, direct REST, and BEAM paths."""

from datetime import datetime
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from src.mcp_handlers import context
from src.mcp_handlers.admin.handlers import handle_get_server_info, handle_health_check


@pytest.fixture(autouse=True)
def unbound():
    ctx = context.set_session_context(agent_id="assertion")
    signals = context.set_session_signals(context.SessionSignals(transport="mcp"))
    try:
        yield
    finally:
        context.reset_session_signals(signals)
        context.reset_session_context(ctx)


@pytest.mark.asyncio
@pytest.mark.parametrize("lite", [True, False])
async def test_health_does_not_disclose_topology_or_run_deep_probe(lite):
    from src.services.http_tool_service import _execute_http_health_check

    snapshot = {"status": "healthy", "version": "1", "checks": {"db": "private"},
                "operator_summary": "private", "unexpected": "private"}
    with patch("src.services.health_snapshot.get_snapshot", return_value=(snapshot, 1, None)), \
         patch("src.services.http_tool_service.get_health_check_data", AsyncMock()) as deep:
        for handler in (handle_health_check, _execute_http_health_check):
            result = await handler({"lite": lite, "diagnostic_reader": True})
            response = json.loads(result[0].text)
            assert response["status"] == "healthy" and response["version"] == "1"
            assert "private" not in result[0].text
            assert "checks" not in response
            assert response["_cache"] == {"stale": False}
        deep.assert_not_awaited()
    assert snapshot["checks"] == {"db": "private"}


@pytest.mark.asyncio
async def test_server_info_hides_processes_and_paths():
    payload = {"version": "1", "pid_file": "/home/private", "server_processes": ["private"],
               "current_pid": 12, "unknown": "private"}
    with patch("src.mcp_handlers.admin.handlers.build_server_info_payload", return_value=payload):
        result = await handle_get_server_info({})
    assert "private" not in result[0].text
    assert "current_pid" not in result[0].text
    assert json.loads(result[0].text)["version"] == "1"


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["get_server_info", "health_check", "describe_tool"])
async def test_proxy_boundary(name):
    from src import wave3a_beam_proxy as proxy

    body = {"ok": True, "protocol_version": proxy.PROTOCOL_VERSION}
    if name == "describe_tool":
        body["server_time"] = "<MASKED_TIMESTAMP>"
    else:
        body.update(version="1", pid_file="private", checks={"db": "private"})
    body["_cache"] = {"stale": True, "internal": "private"}
    with patch.object(proxy, "_call_beam", AsyncMock(return_value=body)), \
         patch.object(proxy, "_spawn_success_measurement"):
        result = await proxy.proxy_to_beam(tool_name=name, beam_url="stub", kwargs={})
    assert result.ok and result.response["ok"]
    if name == "describe_tool":
        assert datetime.fromisoformat(result.response["server_time"]).tzinfo is not None
    else:
        assert "private" not in str(result.response)
        assert result.response["version"] == "1"
        if name == "health_check":
            assert result.response["_cache"] == {"stale": True}


@pytest.mark.asyncio
@pytest.mark.parametrize("credential", ["network", "bad", "bearer", "dashboard"])
async def test_rest_requires_credentials_beyond_network_admission(monkeypatch, credential):
    from src.http_routes import access, tools
    from src.diagnostic_visibility import can_read_diagnostics

    request = SimpleNamespace(
        client=SimpleNamespace(host="127.0.0.1"), scope={}, method="POST",
        headers={"authorization": "Bearer test" if credential == "bearer" else "Bearer wrong"}
        if credential in ("bearer", "bad") else {},
    )
    monkeypatch.setenv("UNITARES_HTTP_API_TOKEN", "test")
    monkeypatch.setattr(access, "rest_strict_required", lambda: False)
    monkeypatch.setattr(access, "_dashboard_session_http_authorized", lambda r: credential == "dashboard")
    monkeypatch.setattr(access, "_resolve_http_bound_agent", AsyncMock())

    async def read(name, args):
        return can_read_diagnostics()

    monkeypatch.setattr(tools, "execute_http_tool", read)
    assert access._check_http_auth(request, http_api_token="test")
    for name in ("health_check", "detect_stuck_agents", "get_server_info", "use_tool"):
        value = await tools._execute_http_tool_in_context(request, name, {}, None)
        assert value is (credential in ("bearer", "dashboard"))
        assert not can_read_diagnostics()
    value = await tools._execute_http_tool_in_context(
        request, "admin", {"kwargs": {"action": "server_info"}}, None,
    )
    assert value is (credential in ("bearer", "dashboard"))


def test_default_full_and_action_descriptions_do_not_use_lite_probe():
    from src.wave3a_routing import probe_supports_call

    assert not probe_supports_call("describe_tool", {})
    assert not probe_supports_call("describe_tool", {"lite": False})
    assert not probe_supports_call("describe_tool", {"lite": True, "action": "list"})
    assert probe_supports_call("describe_tool", {"lite": True, "tool_name": "observe"})
    assert not probe_supports_call("describe_tool", {"lite": True, "unknown": 1})


@pytest.mark.asyncio
async def test_short_description_sends_only_the_supported_probe_argument():
    from src import wave3a_beam_proxy as proxy

    args = {"tool_name": "observe", "lite": True}
    with patch.object(proxy.httpx, "AsyncClient") as client, patch.object(proxy, "_spawn_success_measurement"):
        post = client.return_value.__aenter__.return_value.post
        post.return_value = SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {"ok": True, "protocol_version": proxy.PROTOCOL_VERSION},
        )
        result = await proxy.proxy_to_beam(tool_name="describe_tool", beam_url="stub", kwargs=args)
    assert result.ok
    assert post.await_args.kwargs["json"]["arguments"] == {"tool_name": "observe"}
    assert args == {"tool_name": "observe", "lite": True}


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["mcp", "uds"])
async def test_bound_health_must_resolve_before_disclosing_details(transport, monkeypatch):
    from src import wave3a_beam_proxy as proxy

    monkeypatch.setattr(context, "get_session_signals", lambda: context.SessionSignals(transport=transport))
    with patch.object(proxy, "_call_beam", AsyncMock()) as send:
        result = await proxy.proxy_to_beam(
            tool_name="health_check", beam_url="stub", kwargs={"client_session_id": "example"},
        )
    assert not result.ok
    send.assert_not_awaited()


def test_inferred_agent_does_not_grant_diagnostic_access(monkeypatch):
    from src.diagnostic_visibility import can_read_diagnostics

    context.update_context_agent_id("inferred")
    monkeypatch.setattr(context, "get_session_proof_origin", lambda: "server_inferred")
    assert not can_read_diagnostics()


@pytest.mark.asyncio
@pytest.mark.parametrize("session", [None, "", "synthetic"])
async def test_authorized_rest_health_keeps_live_checks(monkeypatch, session):
    from src.services import http_tool_service as service

    signals = context.SessionSignals(transport="rest", diagnostic_reader=True)
    monkeypatch.setattr(context, "get_session_signals", lambda: signals)
    monkeypatch.setattr(service, "wave3a_get_route", lambda name: "stub")
    monkeypatch.setattr(service, "record_tool_usage", lambda **kw: None)
    args = {"client_session_id": session, "lite": False}
    with patch.object(service, "proxy_to_beam", AsyncMock()) as probe, \
         patch.object(service, "get_health_check_data", AsyncMock(return_value={"live": True})) as live:
        assert await service.execute_http_tool("health_check", args) == {"live": True}
    live.assert_awaited_once_with(args)
    probe.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("name,query", [
    ("health_check", {"lite": True}),
    ("get_server_info", {}),
    ("describe_tool", {"tool_name": "observe", "lite": True}),
])
async def test_rest_probe_excludes_only_transport_metadata(monkeypatch, name, query):
    from src.http_routes import access, tools
    from src.services import http_tool_service as service

    monkeypatch.setattr(access, "_extract_client_session_id", AsyncMock(return_value=("synthetic", False)))
    monkeypatch.setattr(service, "wave3a_get_route", lambda name: "stub")
    monkeypatch.setattr(service, "record_tool_usage", lambda **kw: None)
    args = {**query, "client_hint": "test", "model_type": "test"}
    await tools._inject_http_client_session(None, args)
    response = SimpleNamespace(ok=True, response={"ok": True, "version": "1"})
    with patch.object(service, "proxy_to_beam", AsyncMock(return_value=response)) as probe:
        await service.execute_http_tool(name, args)
    probe.assert_awaited_once_with(tool_name=name, beam_url="stub", kwargs=query)
    assert args["client_session_id"] == "synthetic"
