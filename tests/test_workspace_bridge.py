"""Actual stdio clients and a local HTTP fixture. No installed server or database."""

from __future__ import annotations

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from src import local_install
from src.tool_modes import build_server_instructions

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def upstream():
    messages = []

    class Handler(BaseHTTPRequestHandler):
        def reply(self, status, data):
            raw = json.dumps(data).encode() if data else b""
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if self.path == "/health":
                self.reply(200, {"status": "ok", "server_version": "6.0.0"})
            else:
                self.reply(405, None)

        def do_POST(self):
            msg = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            messages.append(msg)
            method = msg["method"]
            if "id" not in msg:
                self.reply(202, None)
                return
            if method == "initialize":
                result = {
                    "protocolVersion": msg["params"]["protocolVersion"],
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "fixture", "version": "1"},
                    "instructions": build_server_instructions("progressive"),
                }
            elif method == "tools/list":
                result = {
                    "tools": [{"name": "list_tools", "inputSchema": {"type": "object"}}]
                }
            elif method == "tools/call":
                result = {"content": [{"type": "text", "text": "upstream"}]}
            else:
                result = {}
            self.reply(200, {"jsonrpc": "2.0", "id": msg["id"], "result": result})

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as http:
        worker = threading.Thread(target=http.serve_forever, daemon=True)
        worker.start()
        try:
            yield http.server_port, messages
        finally:
            http.shutdown()
            worker.join()


def launcher(tmp_path, port, *args):
    return StdioServerParameters(
        command=sys.executable,
        args=[
            "-I",
            "-c",
            "import sys;sys.path.insert(0,sys.argv.pop(1));"
            "from unitares.cli import main;sys.exit(main())",
            str(ROOT),
            *args,
        ],
        cwd=str(tmp_path),
        env={
            "UNITARES_LOCAL_HOME": str(tmp_path / "home"),
            "UNITARES_LOCAL_PORT": str(port),
        },
    )


async def call(client, name, **args):
    reply = (await client.call_tool(name, args)).model_dump(by_alias=True)
    assert not reply.get("isError"), reply
    return reply["structuredContent"]


@pytest.mark.asyncio
async def test_two_connections_do_not_share_local_authority(tmp_path, upstream):
    port, messages = upstream
    a, b = tmp_path / "project with spaces", tmp_path / "second"
    a.mkdir()
    b.mkdir()
    (a / ".unitares-brief.json").write_text("private invalid text")
    first = launcher(tmp_path, port, "--workspace", str(a))
    second = launcher(
        tmp_path,
        port,
        "--workspace",
        str(b),
        "--workspace-inspect",
        "--workspace-record",
    )
    async with stdio_client(first) as streams, ClientSession(*streams) as c1:
        hello = await c1.initialize()
        assert "Local workspace found" in hello.instructions
        assert (
            "private" not in hello.instructions
            and len(hello.instructions.encode()) <= 1400
        )
        assert [t.name for t in (await c1.list_tools()).tools] == [
            "list_tools",
            "workspace_status",
        ]
        assert (await call(c1, "workspace_status"))["brief"]
        assert (await c1.call_tool("list_tools", {"lite": True})).content[
            0
        ].text == "upstream"
        for name, args in [
            ("study_start", {"study": "private"}),
            ("study_start ", {"study": "private"}),
            (
                "use_tool",
                {
                    "kwargs": {
                        "tool_name": " study_start ",
                        "arguments": {"study": "private"},
                    }
                },
            ),
            (
                "use_tool",
                {
                    "kwargs": json.dumps(
                        {"kwargs": {"tool_name": "study_finish", "attempt": "private"}}
                    )
                },
            ),
            (
                "use_tool",
                {"tool_name": "study_start", "arguments": {"study": "private"}},
            ),
        ]:
            assert (await c1.call_tool(name, args)).model_dump(by_alias=True)["isError"]
        invalid = await c1.call_tool(
            "use_tool", {"tool_name": "knowledge", "kwargs": "{"}
        )
        assert "Invalid use_tool kwargs" in invalid.content[0].text
        async with stdio_client(second) as other, ClientSession(*other) as c2:
            assert "No workspace markers" in (await c2.initialize()).instructions
            assert {t.name for t in (await c2.list_tools()).tools} == {
                "list_tools",
                "workspace_status",
                "workspace_resume",
                "study_start",
                "study_finish",
            }
            attempt = await call(c2, "study_start", study="private")
            assert (await call(c2, "workspace_resume"))["open_attempts"] == 1
            (b / attempt["report"]).write_text("local report")
            result = await call(
                c2, "study_finish", attempt=attempt["attempt"], outcome="completed"
            )
            assert result["outcome"] == "completed"
            assert not (await call(c1, "workspace_status"))["attempts"]
    assert [m["params"]["name"] for m in messages if m["method"] == "tools/call"] == [
        "list_tools"
    ]
    assert all(
        text not in json.dumps(messages)
        for text in (str(tmp_path), "private", attempt["attempt"])
    )
    assert not (a / ".unitares-runs").exists()


@pytest.mark.asyncio
async def test_plain_stdio_adds_only_a_setup_hint(tmp_path, upstream):
    (tmp_path / ".unitares-brief.json").write_text("unselected")
    async with (
        stdio_client(launcher(tmp_path, upstream[0])) as streams,
        ClientSession(*streams) as client,
    ):
        hello = await client.initialize()
        assert "--workspace" not in build_server_instructions("progressive")
        assert "--workspace" not in build_server_instructions("full")
        assert "workspace_status" not in hello.instructions
        assert "--workspace" in hello.instructions
        for name, args in [
            ("workspace_find", {"query": "sensitive"}),
            ("use_tool", {"tool_name": "workspace_find"}),
        ]:
            rejected = (await client.call_tool(name, args)).model_dump(by_alias=True)
            assert (
                rejected["isError"] and "--workspace" in rejected["content"][0]["text"]
            )
        assert not any(m["method"] == "tools/call" for m in upstream[1])
        assert [t.name for t in (await client.list_tools()).tools] == ["list_tools"]


@pytest.mark.parametrize(
    "args",
    [
        ["--workspace-inspect"],
        ["--workspace-record"],
        ["--workspace", "."],
        ["connect", "--workspace", "/"],
        ["serve", "--workspace", "/"],
        ["--workspace", "/", "--workspace-rec"],
    ],
)
def test_bad_configuration_never_starts_the_daemon(monkeypatch, args):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.setattr(
        local_install, "ensure_running", lambda: pytest.fail("unexpected launch")
    )
    with pytest.raises(SystemExit) as exc:
        local_install.cli_main(args)
    assert exc.value.code == 2


def test_connection_detection_does_not_display_root():
    for command in (["uvx", "unitares"], ["unitares"]):
        matched, description = local_install._connection(
            [*command, "--workspace", "/private path", "--workspace-inspect"], 8767
        )
        assert matched and "private" not in description
        assert local_install._connection(
            [*command, "--workspace-record", "--workspace=/work"], 8767
        )[0]
        assert not local_install._connection(
            [*command, "--workspace", "/project", "stop"], 8767
        )[0]


@pytest.mark.asyncio
async def test_matched_responses_only_and_no_duplicate_local_names(tmp_path):
    from mcp import types
    from mcp.shared.message import SessionMessage
    from src.workspace_bridge import WorkspaceBridge

    def wrap(obj):
        if hasattr(types.JSONRPCMessage, "model_fields"):
            obj = types.JSONRPCMessage(root=obj)
        return SessionMessage(obj)

    def receive(uid, data):
        response = types.JSONRPCResponse(jsonrpc="2.0", id=uid, result=data)
        bridge.from_server(wrap(response))
        return response.result

    async def send(uid, method, **params):
        return await bridge.from_client(
            wrap(
                types.JSONRPCRequest(
                    jsonrpc="2.0", id=uid, method=method, params=params
                )
            )
        )

    bridge = WorkspaceBridge(tmp_path, inspect=False, record=False)
    assert await send(1, "initialize") is None
    assert await send(2, "tools/call", name="workspace_status") is not None
    assert receive("1", {"instructions": "other"})["instructions"] == "other"
    assert (
        "workspace_status"
        in receive(1, {"instructions": "older server"})["instructions"]
    )
    assert await send(2, "tools/list") is None
    assert await send(3, "tools/list", cursor="page") is None
    names = [{"name": name} for name in ("other", "workspace_status", "study_start")]
    assert receive(3, {"tools": names})["tools"] == [{"name": "other"}]
    first = receive(2, {"tools": names, "nextCursor": "page"})
    assert first["nextCursor"] == "page"
    assert [tool["name"] for tool in first["tools"]] == ["other", "workspace_status"]
    assert receive(2, {"tools": names})["tools"] == names


@pytest.mark.asyncio
async def test_legacy_instructions_at_capacity(tmp_path):
    from src.workspace_bridge import WorkspaceBridge
    from mcp import types
    from mcp.shared.message import SessionMessage

    bridge = WorkspaceBridge(tmp_path, inspect=False, record=False)
    bridge.tools["workspace_status"] = {}
    bridge.pending[0] = "initialize"
    old = "It keeps your memory and credit across sessions."
    suffix = "x" * (1394 - len(old))
    response = types.JSONRPCResponse(
        jsonrpc="2.0", id=0, result={"instructions": old + suffix}
    )
    bridge.from_server(SessionMessage(response))
    text = response.result["instructions"]
    assert "workspace_status" in text and text.endswith(suffix)
    assert len(text.encode()) <= 1400


@pytest.mark.asyncio
async def test_catalog_failure_preserves_governance_and_blocks_local_calls(
    tmp_path, monkeypatch
):
    from mcp import types
    from mcp.shared.message import SessionMessage
    from src.workspace_bridge import WorkspaceBridge

    async def unavailable():
        raise RuntimeError("private details")

    bridge = WorkspaceBridge(tmp_path, inspect=True, record=True)
    monkeypatch.setattr(bridge.app, "list_tools", unavailable)

    async def send(uid, method, **params):
        return await bridge.from_client(
            SessionMessage(
                types.JSONRPCRequest(
                    jsonrpc="2.0", id=uid, method=method, params=params
                )
            )
        )

    assert await send(0, "initialize") is None
    result = types.JSONRPCResponse(
        jsonrpc="2.0", id=0, result={"instructions": "server"}
    )
    bridge.from_server(SessionMessage(result))
    assert "Local workspace tools unavailable" in result.result["instructions"]
    assert await send(1, "tools/call", name="list_tools") is None
    assert (
        await send(2, "tools/call", name="study_start", arguments={"study": "sample"})
        is not None
    )
    assert not (tmp_path / ".unitares-runs").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("inspect", [False, True])
@pytest.mark.parametrize("status", ["Markers seen", "No markers", "Marker error"])
async def test_registry_is_per_connection_and_read_only(
    tmp_path, upstream, inspect, status
):
    port, messages = upstream
    root = tmp_path / "lab"
    root.mkdir()
    (root / "project").mkdir()
    marker = root / ".unitares-brief.json"
    if status == "Markers seen":
        marker.write_text("private")
    elif status == "Marker error":
        marker.mkdir()
    manifest = tmp_path / "private-map.json"
    manifest.write_text(
        json.dumps(
            {
                "version": 1,
                "workspace": "lab",
                "studies": [
                    {
                        "id": "sample",
                        "title": "Local observations",
                        "links": [{"kind": "repo", "path": "project"}],
                    }
                ],
            }
        )
    )
    args = ["--workspace", str(root), "--workspace-registry", str(manifest)]
    if inspect:
        args.append("--workspace-inspect")
    assert local_install._connection(["uvx", "unitares", *args], port)[0]
    async with (
        stdio_client(launcher(tmp_path, port, *args)) as streams,
        ClientSession(*streams) as client,
    ):
        hello = await client.initialize()
        assert (
            f"{status}. workspace_status, workspace_find." in hello.instructions
            and len(hello.instructions.encode()) <= 1400
        )
        tools = {t.name for t in (await client.list_tools()).tools}
        assert "workspace_find" in tools and "study_start" not in tools
        found = await call(client, "workspace_find", query="observations")
        assert not found["inspected"] and found["matches"][0]["id"] == "sample"
        assert "project" not in json.dumps(found)
        manifest.write_text("changed after initialization")
        result = await call(client, "workspace_find", study="sample")
        assert result["inspected"] is inspect
        assert ("links" in result["matches"][0]) is inspect
        assert str(root) not in json.dumps(result)
    async with (
        stdio_client(launcher(tmp_path, port, "--workspace", str(root))) as streams,
        ClientSession(*streams) as other,
    ):
        await other.initialize()
        assert "workspace_find" not in {
            t.name for t in (await other.list_tools()).tools
        }
        for name, args in [
            ("workspace_find", {"study": "sample"}),
            ("use_tool", {"tool_name": "workspace_find"}),
        ]:
            rejected = (await other.call_tool(name, args)).model_dump(by_alias=True)
            assert (
                rejected["isError"] and "unavailable" in rejected["content"][0]["text"]
            )
    assert all(
        "workspace_find" not in str(m) and "sample" not in str(m) for m in messages
    )
