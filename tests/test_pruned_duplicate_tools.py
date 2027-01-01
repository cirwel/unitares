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
