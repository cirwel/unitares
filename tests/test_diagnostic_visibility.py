"""Diagnostic access on the Python, direct REST, and BEAM paths."""

from datetime import datetime
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from src.mcp_handlers import context
from src.mcp_handlers.admin.handlers import handle_get_server_info, handle_health_check
from tests.no_live_redis import no_live_redis  # noqa: F401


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
    with patch.object(proxy, "_call_beam", AsyncMock()) as send, \
         patch.object(proxy, "_spawn_emit") as emit, \
         patch.object(proxy, "_record_proxy_metric") as metric:
        result = await proxy.proxy_to_beam(
            tool_name="health_check", beam_url="stub", kwargs={"client_session_id": "example"},
        )
    assert not result.ok and result.fallback_reason == "resolve_session"
    send.assert_not_awaited()
    emit.assert_not_called()
    metric.assert_not_called()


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


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_live_redis")
@pytest.mark.parametrize("target", ["detect_stuck_agents", "health_check"])
@pytest.mark.parametrize("route", ["direct", "wrapped", "nested"])
@pytest.mark.parametrize("proof", [
    "none", "bare", "csid", "token", "other_csid", "other_token", "inferred", "sticky",
    "invalid", "expired",
])
async def test_rest_explicit_diagnostic_proof(monkeypatch, target, route, proof):
    from mcp.types import TextContent
    from src.mcp_handlers.identity import session
    from src.mcp_handlers.lifecycle import stuck
    from tests.helpers import read_transport as rt

    monkeypatch.setenv("UNITARES_CONTINUITY_TOKEN_SECRET", "test-secret")
    monkeypatch.setenv("UNITARES_EXPIRED_TOKENS", "refuse")
    args = {"agent_id": rt.AGENT_UUID}
    owner = rt.OTHER_UUID if proof.startswith("other_") else rt.AGENT_UUID
    sticky = {}
    if proof in ("token", "expired", "other_token"):
        if proof == "expired":
            with patch.object(session.time, "time", return_value=session.time.time() - 86400):
                args["continuity_token"] = session.create_continuity_token(owner, "test-session")
            assert session.token_expired_for_agent(args["continuity_token"], owner)
        else:
            args["continuity_token"] = session.create_continuity_token(owner, "test-session")
    elif proof == "invalid":
        args["continuity_token"] = "invalid"
    elif proof in ("csid", "other_csid"):
        args["client_session_id"] = "test-session"
    elif proof == "sticky":
        args["client_session_id"] = ""
        sticky[f"sticky:{rt.REST_FINGERPRINT}"] = rt.sticky_binding()
    elif proof in ("none", "inferred"):
        args.pop("agent_id")

    name = target
    if route == "wrapped":
        args = {"kwargs": args}
    elif route == "nested":
        name, args = "use_tool", {"tool_name": name, "arguments": args}

    async def private_result(arguments, *, auto_recover=False):
        payload = {
            "success": True,
            "caller": context.get_context_resolved_agent_id(),
            "origin": context.get_session_proof_origin(),
        }
        return [TextContent(type="text", text=json.dumps(payload))]

    probe = AsyncMock(side_effect=private_result)
    monkeypatch.setattr(stuck, "run_stuck_agent_sweep", probe)
    monkeypatch.setattr("src.services.http_tool_service.get_health_check_data", probe)
    snapshot = {"status": "healthy", "checks": {"db": "private"}}
    with patch("src.services.health_snapshot.get_snapshot", return_value=(snapshot, 1, None)):
        result, _, _ = await rt.rest_call(
            monkeypatch, name, args, sticky=sticky, strict=True,
            resolve_result={} if proof == "none" else rt.hit(owner),
        )
    # REST prebind reads proof before kwargs is unpacked.
    if route != "wrapped" and proof in ("token", "csid"):
        probe.assert_awaited_once()
        assert result["caller"] == rt.AGENT_UUID
        assert result["origin"] == "caller_asserted"
    else:
        probe.assert_not_awaited()
        if target == "health_check":
            assert result["status"] == "healthy" and "checks" not in result
        else:
            assert result["error_code"] == "DIAGNOSTICS_RESTRICTED"


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_live_redis")
@pytest.mark.parametrize("route", ["direct", "use_tool"])
@pytest.mark.parametrize("proof", ["csid", "token", "mcp_session_id"])
async def test_mcp_gateway_diagnostic_probe(monkeypatch, route, proof, caplog):
    from src import wave3a_beam_proxy as proxy
    from src.mcp_handlers.identity.session import create_continuity_token
    from tests.helpers import read_transport as rt

    monkeypatch.setenv("UNITARES_CONTINUITY_TOKEN_SECRET", "test-secret")
    args = {}
    signals = rt.signals()
    if proof == "csid":
        args["kwargs"] = {"client_session_id": "test-session"}
    elif proof == "token":
        token = create_continuity_token(rt.AGENT_UUID, "test-session")
        args["kwargs"] = json.dumps({"continuity_token": token})
    else:
        signals = rt.signals(mcp_session_id=rt.CONNECTION)
    snapshot = {"status": "healthy", "checks": {"db": {"status": "healthy"}}}
    body = dict(snapshot, ok=True, protocol_version=proxy.PROTOCOL_VERSION)
    with caplog.at_level("INFO", logger="src.tool_registration"), \
         patch.object(proxy, "_call_beam", AsyncMock(return_value=body)) as probe, \
         patch.object(proxy, "_spawn_success_measurement"), \
         patch("src.services.health_snapshot.get_snapshot", return_value=(snapshot, 1, None)):
        seen = await rt.mcp_call(
            monkeypatch, route, "health_check", signals, target_arguments=args, beam_url="stub",
        )
    if route == "direct" or proof == "mcp_session_id":
        if "kwargs" in args:
            assert seen["result"]["unknown_parameters"]["names"] == ["kwargs"]
        probe.assert_awaited_once()
        assert seen["result"]["status"] == "healthy"
        assert "checks" not in seen["result"]
    else:
        probe.assert_not_awaited()
        assert "BEAM bypass (reason=resolve_session)" in caplog.text
        assert "BEAM fallback" not in caplog.text
        assert seen["result"]["checks"] == snapshot["checks"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_live_redis")
@pytest.mark.parametrize("guide", [
    "commands/diagnose.md", "agents/governance-reviewer.md", "docs/guides/CODEX_START.md", "AGENTS.md",
])
async def test_diagnose_health_call_can_read_operator_summary(monkeypatch, guide):
    import re
    from pathlib import Path
    from tests.helpers import read_transport as rt

    command = (Path(__file__).resolve().parents[1] / guide).read_text()
    call = re.search(r"`health_check\((.*?)\)`", command)
    args = {}
    assert call is not None
    if call[1]:
        assert call[1] == "client_session_id=<your client_session_id>"
        args["client_session_id"] = rt.AGENT_SESSION
    summary = {"degraded_checks": ["db"], "first_action": "check db"}
    snapshot = {"status": "degraded", "operator_summary": summary}
    with patch("src.services.health_snapshot.get_snapshot", return_value=(snapshot, 1, None)):
        seen = await rt.mcp_call(monkeypatch, "direct", "health_check", rt.signals(), target_arguments=args)
    assert seen["result"]["operator_summary"] == summary


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_live_redis")
async def test_postgres_guide_requests_full_database_details(monkeypatch):
    from pathlib import Path
    from tests.helpers import read_transport as rt

    guide = (Path(__file__).resolve().parents[1] / "db/postgres/README.md").read_text()
    assert "health_check(client_session_id=<your client_session_id>, lite=false)" in guide
    info = {"schema_version": 42, "missing_extensions": ["age"]}
    snapshot = {"checks": {"primary_db": {"status": "warning", "info": info}}}
    with patch("src.services.health_snapshot.get_snapshot", return_value=(snapshot, 1, None)):
        seen = await rt.mcp_call(monkeypatch, "direct", "health_check", rt.signals(),
                                 target_arguments={"client_session_id": rt.AGENT_SESSION, "lite": False})
    assert seen["result"]["checks"]["primary_db"]["info"] == info


@pytest.mark.parametrize("summary", [
    {"success": True, "status": "healthy"},
    {"ok": True, "protocol_version": "wave3a.v1", "status": "moderate"},
])
def test_unbound_health_drill_reports_only_public_fields(monkeypatch, capsys, summary):
    from tests.drills import test_failure_modes as drills

    reply = {"result": {"content": [{"text": json.dumps(summary)}]}}
    monkeypatch.setattr(drills, "make_mcp_request", lambda *args: reply)
    drills.TestGovernanceHealth().test_health_check_responds()
    output = capsys.readouterr().out
    assert summary["status"] in output
    assert "checks: 0" not in output


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_live_redis")
@pytest.mark.parametrize("transport", ["rest", "mcp"])
@pytest.mark.parametrize("route", ["direct", "use_tool"])
@pytest.mark.parametrize("target", ["server_info", "connections", "health_check", "detect_stuck_agents"])
async def test_shared_principal_is_not_diagnostic_proof(monkeypatch, transport, route, target):
    from src.mcp_handlers.lifecycle import stuck
    from tests.helpers import read_transport as rt

    name = "admin" if target in ("server_info", "connections") else target
    args = {"action": target} if name == "admin" else {}
    args["agent_id"] = rt.AGENT_UUID
    snapshot = {"status": "healthy", "checks": {"db": "private"}}
    info = {"version": "1", "current_pid": 42, "pid_file": "/private/server"}
    with patch("src.services.health_snapshot.get_snapshot", return_value=(snapshot, 1, None)), \
         patch("src.mcp_handlers.admin.handlers.build_server_info_payload", return_value=info), \
         patch("src.services.http_tool_service.get_health_check_data", AsyncMock()) as deep, \
         patch.object(stuck, "run_stuck_agent_sweep", AsyncMock()) as sweep:
        if transport == "rest":
            if route == "use_tool":
                name, args = "use_tool", {"tool_name": name, "arguments": args}
            result, _, resolve = await rt.rest_call(
                monkeypatch, name, args, headers={"X-Client-Id": "shared-client"}, strict=True,
            )
            resolve.assert_not_awaited()
        else:
            signals = rt.signals(oauth_client_id="oauth:shared-client")
            seen = await rt.mcp_call(monkeypatch, route, name, signals, target_arguments=args, strict=True)
            assert not seen["resolve_calls"]
            result = seen["result"]
    deep.assert_not_awaited()
    sweep.assert_not_awaited()
    assert result.get("agent_signature", {}).get("uuid") is None
    assert "shared-client" not in json.dumps(result)
    if target == "connections":
        if transport == "rest":
            assert result["binding_status"] == "unchecked_without_session_proof"
            assert result["session_bound"] is None
        else:
            assert result["binding_status"] == "unbound"
            assert result["session_bound"] is False
        assert result["resolved_agent_id"] is result["resolved_uuid"] is None
    elif target == "server_info":
        assert result["version"] == "1" and "current_pid" not in result and "pid_file" not in result
    elif target == "health_check":
        assert result["status"] == "healthy" and "checks" not in result
    else:
        assert result["error_code"] == "DIAGNOSTICS_RESTRICTED"


@pytest.mark.asyncio
@pytest.mark.parametrize("inferred", [False, True])
async def test_diagnostic_replies_omit_unproven_context_identity(monkeypatch, inferred):
    from src.mcp_handlers.admin.handlers import handle_get_connection_status
    from src.mcp_handlers.lifecycle.stuck import handle_detect_stuck_agents

    if inferred:
        context.update_context_agent_id("assertion")
        monkeypatch.setattr(context, "get_session_proof_origin", lambda: "server_inferred")
    args = {"agent_id": "assertion"}
    with patch("src.services.health_snapshot.get_snapshot", return_value=({"status": "healthy"}, 1, None)), \
         patch("src.mcp_handlers.admin.handlers.build_server_info_payload", return_value={"version": "1"}):
        for handler in (handle_get_connection_status, handle_get_server_info,
                        handle_health_check, handle_detect_stuck_agents):
            result = json.loads((await handler(args))[0].text)
            assert result["agent_signature"] == {"uuid": None}
            assert result.get("resolved_uuid") is None
            assert result.get("resolved_agent_id") is None
            assert context.get_context_agent_id() == "assertion"


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_live_redis")
@pytest.mark.parametrize("route", ["direct", "use_tool"])
async def test_connection_status_keeps_proven_binding_private_to_caller(monkeypatch, route):
    from tests.helpers import read_transport as rt

    args = {"action": "connections", "client_session_id": "process-session"}
    signals = rt.signals(oauth_client_id="oauth:shared-client")
    seen = await rt.mcp_call(monkeypatch, route, "admin", signals, target_arguments=args, strict=True)
    name = "admin"
    if route == "use_tool":
        name, args = "use_tool", {"tool_name": name, "arguments": args}
    rest, _, _ = await rt.rest_call(
        monkeypatch, name, args, headers={"X-Client-Id": "shared-client"}, strict=True,
    )
    for result in (seen["result"], rest):
        assert result["session_bound"] is True
        assert result["resolved_uuid"] == rt.AGENT_UUID[:8] + "..."
        assert "process-session" not in json.dumps(result)
        assert "shared-client" not in json.dumps(result)


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_live_redis")
@pytest.mark.parametrize("target", ["get_server_info", "get_connection_status", "server_info"])
async def test_legacy_diagnostic_names_do_not_disclose_identity(monkeypatch, target):
    from tests.helpers import read_transport as rt

    headers = {"X-Client-Id": "shared-client"}
    with patch("src.mcp_handlers.admin.handlers.build_server_info_payload",
               return_value={"version": "1", "current_pid": 42}):
        direct, _, _ = await rt.rest_call(monkeypatch, target, {}, headers=headers, strict=True)
        gateway, _, _ = await rt.rest_call(
            monkeypatch, "use_tool", {"tool_name": target, "arguments": {}}, headers=headers, strict=True,
        )
        mcp = await rt.mcp_call(monkeypatch, "use_tool", target, rt.signals(oauth_client_id="oauth:shared-client"))
    for reply in (direct, gateway, mcp["result"]):
        assert reply.get("agent_signature", {}).get("uuid") is None
        assert "resolved_agent_id" not in reply and "current_pid" not in reply
        assert "shared-client" not in json.dumps(reply)
    if target == "get_server_info":
        assert direct["version"] == "1"
    else:
        assert direct.get("refused") or direct.get("error_code") == "TOOL_NOT_FOUND"
