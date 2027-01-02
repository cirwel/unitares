"""End-to-end and transport unit tests for /mcp/full/ and ?mode=full|progressive."""

from __future__ import annotations

import contextlib
import json
from unittest.mock import AsyncMock, MagicMock

import anyio
import pytest
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.types import ListToolsResult
from starlette.applications import Starlette
from starlette.routing import Mount

from src import mcp_server, tool_modes
from src.interface_contract import get_public_tool_definitions
from src.mcp_compat import FastMCP, lowlevel_server, mcp_httpx
from src.mcp_handlers.identity.handlers import _build_tool_mode_info
from src.mcp_listen_config import build_streamable_session_manager
from src.services.mcp_transport_service import (
    McpAuthConfig,
    make_streamable_mcp_asgi,
    resolve_mcp_request_mode,
)
from src.tool_mode_listing import (
    effective_tool_mode,
    get_request_advertisement_mode,
    mode_filtered_server_class,
    reset_request_advertisement_mode,
    set_request_advertisement_mode,
)
from src.tool_modes import PROGRESSIVE_MODE_TOOLS, build_server_instructions

pytestmark = pytest.mark.usefixtures("first_party_tool_surface")

BASE_URL = "http://localhost:8767"


@pytest.fixture(autouse=True)
def _hermetic_mcp_env(monkeypatch):
    """Keep tests independent of ambient bearer env vars and audit DB writes."""
    monkeypatch.delenv("UNITARES_MCP_BEARER_TOKENS", raising=False)
    monkeypatch.delenv("WAVE_3A_LIST_TOOLS_ON_BEAM", raising=False)
    monkeypatch.setattr(tool_modes, "TOOL_MODE", "progressive")
    monkeypatch.setattr(
        "src.audit_db.append_tool_usage_async",
        AsyncMock(return_value=True),
    )
    monkeypatch.setattr(
        "src.tool_usage_tracker.get_tool_usage_tracker",
        lambda: MagicMock(),
    )
    yield
    assert get_request_advertisement_mode() is None


@contextlib.asynccontextmanager
async def _mounted_mcp_app(auth_config: McpAuthConfig | None = None):
    session_manager = build_streamable_session_manager(
        lowlevel_server(mcp_server.mcp)
    )
    app = Starlette(
        routes=[
            Mount(
                "/mcp",
                app=make_streamable_mcp_asgi(
                    session_manager,
                    auth_config=auth_config or McpAuthConfig(),
                ),
            )
        ]
    )
    async with session_manager.run():
        yield app


@contextlib.asynccontextmanager
async def _open_mcp_session(
    app: Starlette,
    path: str,
    *,
    headers: dict[str, str] | None = None,
):
    httpx = mcp_httpx()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url=BASE_URL,
        headers=headers,
        timeout=15,
    ) as http_client:
        async with streamable_http_client(
            f"{BASE_URL}{path}",
            http_client=http_client,
        ) as streams:
            read_stream, write_stream = streams[0], streams[1]
            async with ClientSession(read_stream, write_stream) as session:
                yield session


@pytest.mark.parametrize(
    ("raw_path", "raw_qs", "expected_mode"),
    [
        ("", b"", None),
        ("/", b"", None),
        ("/mcp", b"", None),
        ("/mcp/", b"", None),
        ("/full", b"", "full"),
        ("/full/", b"", "full"),
        ("/mcp/full", b"", "full"),
        ("/mcp/full/", b"", "full"),
        ("/progressive", b"", "progressive"),
        ("/progressive/", b"", "progressive"),
        ("/mcp/progressive", b"", "progressive"),
        ("/mcp/progressive/", b"", "progressive"),
        ("/", b"mode=full", "full"),
        ("/mcp/", b"mode=progressive", "progressive"),
        ("/mcp/full/", b"mode=full", "full"),
        ("/progressive", b"mode=progressive", "progressive"),
    ],
)
def test_resolve_mcp_request_mode_accepts_stripped_and_unstripped_paths(
    raw_path: str,
    raw_qs: bytes,
    expected_mode: str | None,
):
    mode, err = resolve_mcp_request_mode({"path": raw_path, "query_string": raw_qs})
    assert err is None
    assert mode == expected_mode


@pytest.mark.parametrize(
    ("raw_path", "raw_qs", "expected_status", "expected_error"),
    [
        ("/unknown", b"", 404, "Not found"),
        ("/mcp/unknown", b"", 404, "Not found"),
        ("/mcp/full/extra", b"", 404, "Not found"),
        ("/", b"mode=bogus", 400, "Invalid mode parameter; expected 'progressive' or 'full'"),
        ("/mcp/", b"mode=", 400, "Invalid mode parameter; expected 'progressive' or 'full'"),
        (
            "/mcp/",
            b"mode=full&mode=progressive",
            400,
            "Invalid mode parameter; expected 'progressive' or 'full'",
        ),
        (
            "/full/",
            b"mode=progressive",
            400,
            "Conflicting advertisement mode in path and query",
        ),
        (
            "/mcp/progressive/",
            b"mode=full",
            400,
            "Conflicting advertisement mode in path and query",
        ),
    ],
)
def test_resolve_mcp_request_mode_rejects_invalid_routes_and_queries(
    raw_path: str,
    raw_qs: bytes,
    expected_status: int,
    expected_error: str,
):
    mode, err = resolve_mcp_request_mode({"path": raw_path, "query_string": raw_qs})
    assert mode is None
    assert err == (expected_status, {"error": expected_error})


@pytest.mark.asyncio
async def test_mcp_default_mount_serves_progressive_surface_within_budget():
    async with _mounted_mcp_app() as app:
        async with _open_mcp_session(app, "/mcp/") as session:
            init = await session.initialize()
            listed = await session.list_tools()
            introspection = await session.call_tool("list_tools", {"lite": True})

    names = {tool.name for tool in listed.tools}
    assert len(listed.tools) == 14
    assert names == PROGRESSIVE_MODE_TOOLS
    assert init.instructions == build_server_instructions("progressive")

    wire_bytes = len(
        ListToolsResult(tools=listed.tools)
        .model_dump_json(by_alias=True, exclude_none=True)
        .encode("utf-8")
    )
    assert wire_bytes <= 42_500

    payload = json.loads(introspection.content[0].text)
    assert payload["advertisement"]["mode"] == "progressive"
    assert payload["advertisement"]["direct_count"] == 14
    assert payload["total_available"] == 53


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/mcp/full/", "/mcp/full", "/mcp/?mode=full"])
async def test_mcp_full_routes_serve_complete_catalog_and_full_instructions(path: str):
    expected_full_names = {
        tool.name for tool in get_public_tool_definitions("full")
    }
    assert len(expected_full_names) == 53

    async with _mounted_mcp_app() as app:
        async with _open_mcp_session(app, path) as session:
            init = await session.initialize()
            listed = await session.list_tools()
            lite_res = await session.call_tool("list_tools", {"lite": True})
            rich_res = await session.call_tool("list_tools", {"lite": False})

    names = {tool.name for tool in listed.tools}
    assert len(listed.tools) == 53
    assert names == expected_full_names
    assert init.instructions == build_server_instructions("full")

    lite_payload = json.loads(lite_res.content[0].text)
    assert lite_payload["advertisement"]["mode"] == "full"
    assert lite_payload["advertisement"]["direct_count"] == 53

    rich_payload = json.loads(rich_res.content[0].text)
    assert rich_payload["not_advertised"]["mode"] == "full"
    assert rich_payload["not_advertised"]["count"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/mcp/progressive/", "/mcp/?mode=progressive"])
async def test_mcp_progressive_override_narrows_when_process_default_is_full(
    monkeypatch,
    path: str,
):
    monkeypatch.setattr(tool_modes, "TOOL_MODE", "full")

    async with _mounted_mcp_app() as app:
        async with _open_mcp_session(app, path) as session:
            init = await session.initialize()
            listed = await session.list_tools()
            lite_res = await session.call_tool("list_tools", {"lite": True})

    assert len(listed.tools) == 14
    assert {tool.name for tool in listed.tools} == PROGRESSIVE_MODE_TOOLS
    assert init.instructions == build_server_instructions("progressive")
    lite_payload = json.loads(lite_res.content[0].text)
    assert lite_payload["advertisement"]["mode"] == "progressive"
    assert lite_payload["advertisement"]["direct_count"] == 14


@pytest.mark.asyncio
async def test_progressive_client_can_discover_and_call_an_omitted_tool(monkeypatch):
    # Supply the background probe's snapshot. Exercise both real handlers and
    # the mounted transport without depending on live infrastructure.
    monkeypatch.delenv("WAVE_3A_HEALTH_CHECK_ON_BEAM", raising=False)
    monkeypatch.delenv("WAVE_3A_DESCRIBE_TOOL_ON_BEAM", raising=False)
    monkeypatch.setattr(
        "src.services.health_snapshot.get_snapshot",
        lambda: ({"status": "healthy"}, 1.0, 123.0),
    )
    async with _mounted_mcp_app() as app:
        async with _open_mcp_session(app, "/mcp/") as session:
            await session.initialize()
            listing = await session.list_tools()
            direct = {t.name for t in listing.tools}
            assert "health_check" not in direct
            assert {"list_tools", "describe_tool", "use_tool"} <= direct
            index = await session.call_tool("list_tools", {"lite": True})
            assert "health_check" in {t["name"] for t in json.loads(index.content[0].text)["tools"]}
            description = await session.call_tool(
                "describe_tool", {"tool_name": "health_check", "lite": True}
            )
            detail = json.loads(description.content[0].text)
            assert detail["tool"] == "health_check"
            assert detail["parameters"]
            result = await session.call_tool(
                "use_tool", {"tool_name": "health_check", "arguments": {"lite": True}}
            )
            assert json.loads(result.content[0].text)["status"] == "healthy"


def test_identity_tool_mode_info_reflects_request_advertisement_mode():
    assert _build_tool_mode_info(verbose=True)["current_mode"] == "progressive"
    assert _build_tool_mode_info(verbose=True)["visible_tools"] == 14

    token = set_request_advertisement_mode("full")
    try:
        info = _build_tool_mode_info(verbose=True)
        assert info["current_mode"] == "full"
        assert info["visible_tools"] == 53
        assert info["total_tools"] == 53
    finally:
        reset_request_advertisement_mode(token)

    assert get_request_advertisement_mode() is None
    assert effective_tool_mode() == "progressive"


def test_mode_filtered_server_preserves_custom_and_explicit_instructions():
    server_cls = mode_filtered_server_class(FastMCP)
    custom_server = server_cls(name="custom-test", instructions="custom test instructions")
    default_server = server_cls(
        name="default-test",
        instructions=build_server_instructions("progressive"),
    )

    token = set_request_advertisement_mode("full")
    try:
        assert (
            lowlevel_server(custom_server).create_initialization_options().instructions
            == "custom test instructions"
        )
        assert (
            lowlevel_server(default_server).create_initialization_options().instructions
            == build_server_instructions("full")
        )
        assert (
            lowlevel_server(default_server)
            .create_initialization_options(instructions="explicit call override")
            .instructions
            == "explicit call override"
        )
        # On MCP 2.x, custom server instructions must also survive server/discover.
        custom_ll = lowlevel_server(custom_server)
        custom_handlers = getattr(custom_ll, "_request_handlers", {})
        if "server/discover" in custom_handlers:
            import asyncio

            entry = custom_handlers["server/discover"]
            ctx = type("Ctx", (), {"protocol_version": "2026-07-28"})()
            discovered = asyncio.run(entry.handler(ctx, None))
            assert discovered.instructions == "custom test instructions"
    finally:
        reset_request_advertisement_mode(token)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mcp_session_id", [None, "shared-connection"], ids=["shim-only", "both-headers"]
)
async def test_mcp_shim_caller_proof_after_onboarding(
    monkeypatch, _isolate_db_backend, mcp_session_id
):
    """Verify record_result attribution with the headers a shim forwards."""
    from src.mcp_handlers.context import (
        get_session_resolution_source,
        get_session_signals,
    )
    from src.mcp_handlers.identity import stable_session
    from src.mcp_handlers.middleware import identity_step

    monkeypatch.setenv("STRICT_IDENTITY_REQUIRED", "true")
    monkeypatch.setenv("UNITARES_CONTINUITY_TOKEN_SECRET", "t" * 32)
    monkeypatch.setattr(identity_step, "_transport_identity_cache", {})
    db = _isolate_db_backend
    db.is_substrate_earned.return_value = False
    db.create_or_get_thread.return_value = {"thread_id": "test", "created": True}
    db.claim_thread_position.return_value = 1
    _bindings: dict[str, dict] = {}

    async def _upsert_binding(session_key, agent_uuid, **kwargs):
        _bindings[session_key] = {
            "session_key": session_key,
            "agent_uuid": agent_uuid,
            "display_agent_id": kwargs.get("display_agent_id") or kwargs.get("public_agent_id"),
            "bind_ip_ua": kwargs.get("bind_ip_ua"),
            "agent_label": kwargs.get("agent_label"),
        }
        return "inserted"

    async def _get_binding(session_key, **_kwargs):
        return _bindings.get(session_key)

    db.upsert_session_binding.side_effect = _upsert_binding
    db.get_session_binding.side_effect = _get_binding
    headers = {"X-Session-ID": "uhaa-shim:owner"}
    if mcp_session_id:
        headers["Mcp-Session-Id"] = mcp_session_id
    writes = []

    async def record(arguments):
        signals = get_session_signals()
        assert signals.x_session_id == headers["X-Session-ID"]
        assert signals.mcp_session_id == mcp_session_id
        writes.append((arguments["agent_id"], get_session_resolution_source()))
        return {"success": True, "outcome_id": "test", "agent_id": arguments["agent_id"]}

    monkeypatch.setattr("src.outcomes.record_outcome", record)

    async def call(client, tool, **arguments):
        result = await client.call_tool(tool, arguments)
        assert not result.model_dump(by_alias=True)["isError"]
        return json.loads(result.content[0].text)

    outcome = {"outcome_type": "task_completed"}
    async with (
        _mounted_mcp_app() as app,
        _open_mcp_session(app, "/mcp/", headers=headers) as owner,
    ):
        await owner.initialize()
        bound = await call(owner, "start_session", force_new=True)
        assert bound["success"] and bound["is_new"]
        uid, proof = bound["agent_uuid"], bound["client_session_id"]
        assert proof and proof not in headers.values()
        # Supply the single database row. Core verifies the actual onboarding ID.
        monkeypatch.setattr(
            stable_session, "_candidates", AsyncMock(return_value=[{"agent_id": uid}])
        )

        plain = await call(owner, "record_result", **outcome)
        if not mcp_session_id:
            assert plain["success"] and plain["agent_uuid"] == uid
            assert writes == [(uid, "x_session_id")]
            return

        assert writes == []
        assert plain["status"] == "identity_required" and plain["refused"] is True

        payload = await call(owner, "record_result", client_session_id=proof, **outcome)
        assert payload["success"] and payload["agent_uuid"] == uid
        assert writes == [(uid, "explicit_client_session_id")]

        # A successful write must leave a sibling sharing both headers unproven.
        async with _open_mcp_session(app, "/mcp/", headers=headers) as sibling:
            await sibling.initialize()
            refused = await call(sibling, "record_result", **outcome)
            assert len(writes) == 1
            assert refused["status"] == "identity_required" and refused["refused"] is True


@pytest.mark.asyncio
async def test_auth_gate_parity_across_mcp_routes(monkeypatch):
    monkeypatch.setenv("UNITARES_MCP_BEARER_TOKENS", "secret-test-token")
    httpx = mcp_httpx()

    async with _mounted_mcp_app() as app:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url=BASE_URL,
            timeout=15,
        ) as unauth_client:
            for route in (
                "/mcp/",
                "/mcp/full/",
                "/mcp/full",
                "/mcp/?mode=full",
                "/mcp/unknown",
                "/mcp/?mode=bogus",
            ):
                resp = await unauth_client.post(route, json={})
                assert resp.status_code == 401, route
                assert "WWW-Authenticate" in resp.headers
                assert resp.json()["error"] == "unauthorized"

        async with _open_mcp_session(
            app,
            "/mcp/full/",
            headers={"Authorization": "Bearer secret-test-token"},
        ) as authed_session:
            await authed_session.initialize()
            listed = await authed_session.list_tools()
            assert len(listed.tools) == 53


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("route", "expected_status", "expected_error"),
    [
        ("/mcp/unknown", 404, "Not found"),
        ("/mcp/?mode=bogus", 400, "Invalid mode parameter; expected 'progressive' or 'full'"),
        (
            "/mcp/full/?mode=progressive",
            400,
            "Conflicting advertisement mode in path and query",
        ),
    ],
)
async def test_mounted_http_error_responses(
    route: str,
    expected_status: int,
    expected_error: str,
):
    httpx = mcp_httpx()
    async with _mounted_mcp_app() as app:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url=BASE_URL,
            timeout=15,
        ) as client:
            resp = await client.post(route, json={})
            assert resp.status_code == expected_status
            assert resp.json() == {"error": expected_error}


@pytest.mark.asyncio
async def test_concurrent_requests_isolate_advertisement_mode_contextvar():
    results: list[tuple[str, int, str, str]] = []

    async with _mounted_mcp_app() as app:
        async def exercise(path: str, expected_mode: str) -> None:
            async with _open_mcp_session(app, path) as session:
                init = await session.initialize()
                await anyio.sleep(0)
                listed = await session.list_tools()
                await anyio.sleep(0)
                lite_res = await session.call_tool("list_tools", {"lite": True})
                payload = json.loads(lite_res.content[0].text)
                results.append(
                    (
                        expected_mode,
                        len(listed.tools),
                        init.instructions or "",
                        payload["advertisement"]["mode"],
                    )
                )

        async with anyio.create_task_group() as tg:
            for _ in range(4):
                tg.start_soon(exercise, "/mcp/", "progressive")
                tg.start_soon(exercise, "/mcp/full/", "full")
                tg.start_soon(exercise, "/mcp/?mode=full", "full")

    assert len(results) == 12
    for expected_mode, count, instructions, reported_mode in results:
        if expected_mode == "progressive":
            assert count == 14
            assert instructions == build_server_instructions("progressive")
            assert reported_mode == "progressive"
        else:
            assert count == 53
            assert instructions == build_server_instructions("full")
            assert reported_mode == "full"

    assert get_request_advertisement_mode() is None


@pytest.mark.parametrize(
    ("root_path", "raw_path", "expected_mode", "expected_error"),
    [
        ("/gov/mcp", "/gov/mcp/", None, None),
        ("/gov/mcp", "/gov/mcp", None, None),
        ("/gov/mcp", "/gov/mcp/full/", "full", None),
        ("/gov/mcp", "/gov/mcp/full", "full", None),
        ("/gov", "/gov/mcp/full/", "full", None),
        ("/gov/mcp", "/gov/mcp/progressive/", "progressive", None),
        ("/gov/mcp", "/gov/mcp/unknown", None, (404, {"error": "Not found"})),
        ("/gov", "/governance/mcp/", None, (404, {"error": "Not found"})),
    ],
)
def test_resolve_mcp_request_mode_strips_asgi_root_path_prefix(
    root_path: str,
    raw_path: str,
    expected_mode: str | None,
    expected_error: tuple[int, dict[str, str]] | None,
):
    mode, err = resolve_mcp_request_mode(
        {"root_path": root_path, "path": raw_path, "query_string": b""}
    )
    assert mode == expected_mode
    assert err == expected_error


@pytest.mark.asyncio
async def test_wave3a_list_tools_on_beam_bypasses_beam_on_request_mode_override(
    monkeypatch,
):
    from types import SimpleNamespace
    from src import tool_registration, wave3a_routing

    beam_calls: list[str] = []

    async def fake_proxy_to_beam(*, tool_name, beam_url, kwargs):
        beam_calls.append(f"{tool_name}@{beam_url}")
        return SimpleNamespace(
            ok=True,
            response={
                "success": True,
                "served_by": "beam_stub",
                "advertisement": {"mode": "progressive", "direct_count": 14},
            },
            fallback_reason=None,
        )

    for env_var in wave3a_routing._ENV_FLAG_ROUTES:
        monkeypatch.delenv(env_var, raising=False)
    monkeypatch.setenv("WAVE_3A_LIST_TOOLS_ON_BEAM", "1")
    monkeypatch.setattr(tool_registration, "_wave3a_proxy_to_beam", fake_proxy_to_beam)
    prior_routes = wave3a_routing.list_routes()
    wave3a_routing.clear_routes()
    try:
        added = wave3a_routing.apply_env_flag_routes()
        assert added == ["list_tools"]

        async with _mounted_mcp_app() as app:
            # Default /mcp/ matches process TOOL_MODE ('progressive'), so BEAM serves it.
            async with _open_mcp_session(app, "/mcp/") as default_session:
                await default_session.initialize()
                default_res = await default_session.call_tool("list_tools", {"lite": True})
            default_payload = json.loads(default_res.content[0].text)
            assert default_payload["served_by"] == "beam_stub"
            assert len(beam_calls) == 1

            # /mcp/full/ overrides advertisement mode to 'full' (!= TOOL_MODE),
            # so wave3a_routing.get_route('list_tools') falls back to Python.
            async with _open_mcp_session(app, "/mcp/full/") as full_session:
                await full_session.initialize()
                full_res = await full_session.call_tool("list_tools", {"lite": True})
            full_payload = json.loads(full_res.content[0].text)
            assert len(beam_calls) == 1
            assert "served_by" not in full_payload
            assert full_payload["advertisement"]["mode"] == "full"
            assert full_payload["advertisement"]["direct_count"] == 53
    finally:
        wave3a_routing.clear_routes()
        for name, url in prior_routes.items():
            wave3a_routing.set_route(name, url)


@pytest.mark.asyncio
async def test_streamable_mcp_asgi_resets_advertisement_mode_in_same_task():
    observed_in_handler: list[str | None] = []
    should_raise = False

    class InlineSessionManager:
        async def handle_request(self, _scope, _receive, send):
            observed_in_handler.append(get_request_advertisement_mode())
            if should_raise:
                raise RuntimeError("simulated transport failure")
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

    async def receive():
        return {"type": "http.request", "body": b"{}", "more_body": False}

    sent: list[dict] = []

    async def send(msg):
        sent.append(msg)

    asgi_app = make_streamable_mcp_asgi(
        InlineSessionManager(),
        auth_config=McpAuthConfig(),
    )
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/mcp/full/",
        "query_string": b"",
        "headers": [(b"content-type", b"application/json")],
        "client": ("127.0.0.1", 50000),
    }

    assert get_request_advertisement_mode() is None
    await asgi_app(scope, receive, send)
    assert observed_in_handler == ["full"]
    assert sent[0]["status"] == 200
    assert get_request_advertisement_mode() is None

    # Exception path inside the same task must also reset via finally.
    sent.clear()
    should_raise = True
    outer_token = set_request_advertisement_mode("progressive")
    try:
        await asgi_app(scope, receive, send)
        assert observed_in_handler == ["full", "full"]
        assert sent[0]["status"] == 500
        assert get_request_advertisement_mode() == "progressive"
    finally:
        reset_request_advertisement_mode(outer_token)
    assert get_request_advertisement_mode() is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "expected_mode"),
    [
        ("/mcp/", "progressive"),
        ("/mcp/full/", "full"),
        ("/mcp/full", "full"),
        ("/mcp/?mode=full", "full"),
    ],
)
async def test_mcp_modern_server_discover_returns_mode_aware_instructions(
    path: str,
    expected_mode: str,
):
    """MCP 2.x modern `server/discover` skips `create_initialization_options()`.

    Without wrapping `server/discover`, `/mcp/full/` clients receive the static
    process-default progressive instructions while `tools/list` serves all 53
    tools.
    """
    ll = lowlevel_server(mcp_server.mcp)
    handlers = getattr(ll, "_request_handlers", {})
    if "server/discover" not in handlers:
        pytest.skip("Installed mcp package does not expose server/discover")

    httpx = mcp_httpx()
    async with _mounted_mcp_app() as app:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url=BASE_URL,
            timeout=15,
        ) as http_client:
            resp = await http_client.post(
                path,
                headers={
                    "Accept": "application/json, text/event-stream",
                    "Content-Type": "application/json",
                    "MCP-Protocol-Version": "2026-07-28",
                    "MCP-Method": "server/discover",
                },
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "server/discover",
                    "params": {
                        "_meta": {
                            "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                            "io.modelcontextprotocol/clientCapabilities": {},
                        }
                    },
                },
            )
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["result"]["instructions"] == build_server_instructions(expected_mode)
