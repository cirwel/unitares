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
    assert len(listed.tools) == 13
    assert names == PROGRESSIVE_MODE_TOOLS
    assert init.instructions == build_server_instructions("progressive")

    wire_bytes = len(
        ListToolsResult(tools=listed.tools)
        .model_dump_json(by_alias=True, exclude_none=True)
        .encode("utf-8")
    )
    assert wire_bytes <= 42_200

    payload = json.loads(introspection.content[0].text)
    assert payload["advertisement"]["mode"] == "progressive"
    assert payload["advertisement"]["direct_count"] == 13
    assert payload["total_available"] == 51


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/mcp/full/", "/mcp/full", "/mcp/?mode=full"])
async def test_mcp_full_routes_serve_complete_catalog_and_full_instructions(path: str):
    expected_full_names = {
        tool.name for tool in get_public_tool_definitions("full")
    }
    assert len(expected_full_names) == 51

    async with _mounted_mcp_app() as app:
        async with _open_mcp_session(app, path) as session:
            init = await session.initialize()
            listed = await session.list_tools()
            lite_res = await session.call_tool("list_tools", {"lite": True})
            rich_res = await session.call_tool("list_tools", {"lite": False})

    names = {tool.name for tool in listed.tools}
    assert len(listed.tools) == 51
    assert names == expected_full_names
    assert init.instructions == build_server_instructions("full")

    lite_payload = json.loads(lite_res.content[0].text)
    assert lite_payload["advertisement"]["mode"] == "full"
    assert lite_payload["advertisement"]["direct_count"] == 51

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

    assert len(listed.tools) == 13
    assert {tool.name for tool in listed.tools} == PROGRESSIVE_MODE_TOOLS
    assert init.instructions == build_server_instructions("progressive")
    lite_payload = json.loads(lite_res.content[0].text)
    assert lite_payload["advertisement"]["mode"] == "progressive"
    assert lite_payload["advertisement"]["direct_count"] == 13


def test_identity_tool_mode_info_reflects_request_advertisement_mode():
    assert _build_tool_mode_info(verbose=True)["current_mode"] == "progressive"
    assert _build_tool_mode_info(verbose=True)["visible_tools"] == 13

    token = set_request_advertisement_mode("full")
    try:
        info = _build_tool_mode_info(verbose=True)
        assert info["current_mode"] == "full"
        assert info["visible_tools"] == 51
        assert info["total_tools"] == 51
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
    finally:
        reset_request_advertisement_mode(token)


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
            assert len(listed.tools) == 51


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
            assert count == 13
            assert instructions == build_server_instructions("progressive")
            assert reported_mode == "progressive"
        else:
            assert count == 51
            assert instructions == build_server_instructions("full")
            assert reported_mode == "full"

    assert get_request_advertisement_mode() is None
