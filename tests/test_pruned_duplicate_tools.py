"""Pruned duplicate spellings: retired public names must not dispatch.

Two names were pure public duplicates of a surviving capability and were
pruned outright (single-operator server, no independent federation clients):

- ``search_knowledge_graph`` — the ``knowledge`` router's ``search`` action
  delegates to the same handler, and ``search_shared_memory`` is the
  advertised workflow name for that read.
- ``call_model`` — deprecated 2026-10-16 in favour of ``consult``; its
  HF/sampling controls retired with it (operator decision recorded in
  src/mcp_handlers/introspection/tool_catalog.py at deprecation time).

The internal handler functions stay importable for the router and for
internal callers; only the public registrations are gone.
"""

import sys
from pathlib import Path

project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

import pytest

import src.mcp_handlers  # noqa: F401  registers every @mcp_tool handler
from src.interface_contract import build_interface_contract
from src.mcp_handlers.decorators import get_tool_registry
from src.tool_meta import TOOL_META_BY_NAME

RETIRED = ("search_knowledge_graph", "call_model", "onboard")
SURVIVORS = ("search_shared_memory", "knowledge", "consult", "start_session")


def test_retired_names_are_not_registered():
    registry = get_tool_registry()
    for name in RETIRED:
        assert name not in registry, f"{name} still dispatchable"


def test_retired_names_have_no_catalog_record():
    for name in RETIRED:
        assert name not in TOOL_META_BY_NAME, f"{name} still in TOOL_META"


def test_retired_names_are_absent_from_the_interface_contract():
    contract = build_interface_contract()
    names = {cap["name"] for cap in contract["capabilities"]}
    for name in RETIRED:
        assert name not in names, f"{name} still in interface contract"


@pytest.mark.asyncio
@pytest.mark.parametrize("name", RETIRED)
async def test_pruned_names_are_not_describable(name):
    import json

    from src.mcp_handlers.introspection.tool_introspection import handle_describe_tool

    result = await handle_describe_tool({"tool_name": name})
    parsed = json.loads(result[0].text)
    assert parsed["success"] is False


def test_start_session_envelope_carries_agent_uuid_without_raw_governance():
    """The promoted name's envelope lifts agent_uuid on a routine mint.

    SDK callers read agent_uuid (and rebind.continuity_token) from the
    envelope, so the lift must survive even when raw_governance is omitted.
    """
    from src.mcp_handlers.middleware.envelope_step import build_experience_envelope

    payload = {
        "success": True,
        "uuid": "660ba42a-baca-501c-ab2a-110f348bab92",
        "client_session_id": "agent-s-1",
        "is_new": True,
    }
    envelope = build_experience_envelope("start_session", "start_session", payload, {})
    assert envelope["agent_uuid"] == payload["uuid"]
    assert envelope["client_session_id"] == "agent-s-1"


def test_pruned_names_skip_rest_prebind():
    """A pruned REST name must not consult or write sticky session state.

    Dispatch refuses these names; pre-binding them anyway could bind the
    transport to an agent for a call that can never run.
    """
    from src.http_routes.access import _skips_http_prebind

    for name in RETIRED:
        assert _skips_http_prebind(name) is True, name
    assert _skips_http_prebind("start_session") is True
    assert _skips_http_prebind("identity") is True
    assert _skips_http_prebind("process_agent_update") is False


def test_tool_annotations_have_no_shadowed_start_session():
    from src.tool_annotations import TOOL_ANNOTATIONS

    assert TOOL_ANNOTATIONS["start_session"]["title"] == "Start Governed Session"


def test_survivors_remain_dispatchable():
    from src.mcp_handlers.tool_stability import list_all_aliases

    registry = get_tool_registry()
    aliases = list_all_aliases()
    for name in SURVIVORS:
        assert name in registry or name in aliases, f"{name} not dispatchable"


def test_internal_search_handler_still_importable_for_the_router():
    from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

    assert callable(handle_search_knowledge_graph)


def test_start_session_is_the_canonical_registration():
    """start_session was promoted from workflow alias to the registered
    tool; onboard is gone as a public name."""
    from src.mcp_handlers.tool_stability import AGENT_WORKFLOW_ALIASES, list_all_aliases

    assert "start_session" in get_tool_registry()
    assert "start_session" not in list_all_aliases()
    assert "start_session" not in AGENT_WORKFLOW_ALIASES
    meta = TOOL_META_BY_NAME["start_session"]
    assert meta.workflow_alias is False
    contract = build_interface_contract()
    cap = {c["name"]: c for c in contract["capabilities"]}["start_session"]
    assert cap["kind"] == "canonical_tool"


import json
import pytest


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("retired_name", "expected_target"),
    [
        ("search_knowledge_graph", "knowledge"),
        ("call_model", "consult"),
        ("onboard", "start_session"),
    ],
)
async def test_describe_tool_refuses_retired_names(retired_name, expected_target):
    from src.mcp_handlers.introspection.tool_introspection import handle_describe_tool

    result = await handle_describe_tool({"tool_name": retired_name})
    payload = json.loads(result[0].text)
    assert payload.get("success") is False
    assert payload.get("error_code") == "TOOL_NOT_FOUND"
    assert expected_target in str(payload.get("recovery") or "")


@pytest.mark.asyncio
@pytest.mark.parametrize("retired_name", RETIRED)
async def test_use_tool_and_dispatch_refuse_retired_names(retired_name):
    from src.mcp_handlers import dispatch_tool
    from src.mcp_handlers.introspection.tool_introspection import handle_use_tool

    use_res = await handle_use_tool({"tool_name": retired_name, "arguments": {}})
    use_payload = json.loads(use_res[0].text)
    assert use_payload.get("success") is False

    disp_res = await dispatch_tool(retired_name, {})
    disp_payload = json.loads(disp_res[0].text)
    assert disp_payload.get("success") is False


@pytest.mark.asyncio
@pytest.mark.parametrize("retired_name", RETIRED)
async def test_rest_http_call_tool_returns_tool_not_found_for_retired_names(
    retired_name, monkeypatch
):
    """REST POST /v1/tools/call must return TOOL_NOT_FOUND for pruned names
    under strict identity, never identity_required advising callers to retry
    a nonexistent tool."""
    from unittest.mock import AsyncMock, patch
    from starlette.requests import Request
    from src.http_routes import tools

    monkeypatch.setenv("STRICT_IDENTITY_REQUIRED", "true")
    monkeypatch.delenv("UNITARES_HTTP_API_TOKEN", raising=False)
    body = json.dumps({"name": retired_name, "arguments": {"force_new": True}}).encode()
    sent = False

    async def receive():
        nonlocal sent
        if sent:
            return {"type": "http.request", "body": b"", "more_body": False}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/v1/tools/call",
        "raw_path": b"/v1/tools/call",
        "headers": [(b"content-type", b"application/json")],
        "query_string": b"",
        "client": ("127.0.0.1", 12345),
        "scheme": "http",
        "server": ("127.0.0.1", 8767),
    }

    req = Request(scope, receive=receive)
    req.state._http_api_mcp_server_name = "governance-mcp-v1"
    with patch.object(
        tools, "_inject_http_client_session", new_callable=AsyncMock
    ) as inject_spy:
        response = await tools.http_call_tool(req)

    assert response.status_code == 200
    payload = json.loads(response.body)
    assert payload["name"] == retired_name
    inner = payload["result"]
    assert inner["success"] is False
    assert inner["error_code"] == "TOOL_NOT_FOUND"
    assert inner.get("status") != "identity_required"
    inject_spy.assert_not_awaited()


@pytest.mark.asyncio
async def test_list_tools_lite_leads_with_start_session():
    """Promoting start_session to canonical keeps it #1 in list_tools(lite=True)."""
    from src.mcp_handlers.introspection.tool_introspection import handle_list_tools

    result = await handle_list_tools({"lite": True})
    payload = json.loads(result[0].text)
    assert payload["tools"][0]["name"] == "start_session"
