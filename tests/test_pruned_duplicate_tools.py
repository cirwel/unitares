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

import src.mcp_handlers  # noqa: F401  registers every @mcp_tool handler
from src.interface_contract import build_interface_contract
from src.mcp_handlers.decorators import get_tool_registry
from src.tool_meta import TOOL_META_BY_NAME

RETIRED = ("search_knowledge_graph", "call_model")
SURVIVORS = ("search_shared_memory", "knowledge", "consult")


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


def test_survivors_remain_dispatchable():
    registry = get_tool_registry()
    for name in SURVIVORS:
        assert name in registry or name in TOOL_META_BY_NAME


def test_internal_search_handler_still_importable_for_the_router():
    from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

    assert callable(handle_search_knowledge_graph)


import json
import pytest


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("retired_name", "expected_target"),
    [
        ("search_knowledge_graph", "knowledge"),
        ("call_model", "consult"),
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
