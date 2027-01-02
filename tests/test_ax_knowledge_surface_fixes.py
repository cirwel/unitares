"""Knowledge-surface fixes from the 2026-10-16 AX dogfood read.

docs/evaluations/ax-dogfood/read-2026-10-16.md, accidental-burden items 2, 3,
6 and 9. Item 1 (more_results without an explicit limit) is pinned in
tests/test_agent_experience_envelope.py next to the rows' other tests.
"""

import re

import pytest

from src.knowledge_graph import VALID_RESPONSE_TYPES
from src.mcp_handlers.middleware.envelope_step import build_experience_envelope
from src.mcp_handlers.schemas.knowledge import KnowledgeParams
from src.tool_modes import progressive_aware_hint

pytestmark = pytest.mark.usefixtures("first_party_tool_surface")


def _search_payload(bases):
    return {
        "success": True,
        "results": [
            {
                "id": f"d{i}",
                "summary": f"finding {i}",
                "type": "note",
                "status": "open",
                "relevance": 0.5 if basis == "semantic_similarity" else 0.016,
                "relevance_basis": basis,
            }
            for i, basis in enumerate(bases)
        ],
        "total_count": len(bases),
    }


# Item 2: two relevance scales in one list.

def test_mixed_relevance_bases_get_one_note():
    env = build_experience_envelope(
        "search_shared_memory",
        "knowledge",
        _search_payload(["semantic_similarity", "lexical_rank_only", "semantic_similarity"]),
    )
    assert "not comparable" in env["state_summary"]["relevance_note"]


def test_single_relevance_basis_has_no_note():
    env = build_experience_envelope(
        "search_shared_memory",
        "knowledge",
        _search_payload(["semantic_similarity"] * 3),
    )
    assert "relevance_note" not in env["state_summary"]


# Item 3: hints must name a route the progressive surface can take.

@pytest.mark.parametrize(
    "hint, expected",
    [
        (
            "Open one with knowledge(action='details', discovery_id='...').",
            "Open one with use_tool(tool_name='knowledge', arguments="
            '{"action": "details", "discovery_id": "..."}).',
        ),
        (
            "knowledge(action='details', discovery_id=..., offset=latest_offset)",
            "use_tool(tool_name='knowledge', arguments="
            '{"action": "details", "discovery_id": "...", "offset": latest_offset})',
        ),
        (
            "knowledge(action='details')",
            "use_tool(tool_name='knowledge', arguments={\"action\": \"details\"})",
        ),
    ],
)
def test_knowledge_hints_name_use_tool(hint, expected):
    assert progressive_aware_hint(hint) == expected


def test_prose_that_is_not_a_call_is_left_alone():
    assert progressive_aware_hint("the knowledge(graph) grows") == "the knowledge(graph) grows"


def test_lifted_resolution_notes_hint_is_routed():
    payload = _search_payload(["semantic_similarity"] * 3)
    # The hint is kept only while a shown row carries notes.
    payload["results"][0]["resolution_notes"] = {
        "source": "details_text", "count": 1, "first_offset": 5, "latest_offset": 5,
    }
    payload["resolution_notes_hint"] = (
        "Read with knowledge(action='details', discovery_id=..., offset=latest_offset)."
    )
    env = build_experience_envelope("search_shared_memory", "knowledge", payload)
    hint = env["resolution_notes_hint"]
    assert "knowledge(action=" not in hint
    assert "use_tool(tool_name='knowledge'" in hint


# Item 6: response_to lists its response_type values.

def test_response_to_description_lists_every_response_type():
    description = KnowledgeParams.model_fields["response_to"].description
    listed = set(re.findall(r"[a-z_]+", description.split("response_type is one of", 1)[1]))
    assert listed == set(VALID_RESPONSE_TYPES)


# Item 9: no router vocabulary on the store alias.

def test_store_finding_fields_carry_no_router_vocabulary():
    from scripts.diagnostics import tool_surface_cost as cost

    for definition in cost._definitions("progressive", "catalog"):
        data = definition if isinstance(definition, dict) else definition.model_dump(
            by_alias=True, exclude_none=True
        )
        if data.get("name") != "store_finding":
            continue
        for name, prop in data["inputSchema"]["properties"].items():
            text = prop.get("description", "")
            assert "action=" not in text, (name, text)
            assert "S22" not in text, (name, text)
        return
    pytest.fail("store_finding is not on the progressive surface")


@pytest.mark.asyncio
async def test_search_shared_memory_opens_full_details_by_discovery_id():
    import json
    from unittest.mock import AsyncMock, patch
    from mcp.types import TextContent
    from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

    fake_details = {
        "success": True,
        "discovery": {
            "id": "disc-123",
            "summary": "Root cause found",
            "details": "Full untruncated evidence body.",
            "status": "open",
        },
        "message": "Full details for discovery 'disc-123'",
    }
    mock_details = AsyncMock(
        return_value=[TextContent(type="text", text=json.dumps(fake_details))]
    )
    with patch(
        "src.mcp_handlers.knowledge.handlers.handle_get_discovery_details",
        mock_details,
    ):
        res = await handle_search_knowledge_graph({
            "discovery_id": "  disc-123  ",
            "client_session_id": "agent-abc-123",
            "agent_id": "00000000-0000-0000-0000-000000000001",
            "offset": 99,
        })
    mock_details.assert_awaited_once_with({
        "discovery_id": "disc-123",
        "client_session_id": "agent-abc-123",
        "agent_id": "00000000-0000-0000-0000-000000000001",
    })
    payload = json.loads(res[0].text)
    assert payload["discovery"]["id"] == "disc-123"
    assert payload["discovery"]["details"] == "Full untruncated evidence body."

    env = build_experience_envelope(
        "search_shared_memory",
        "knowledge",
        payload,
        arguments={"discovery_id": "disc-123"},
    )
    assert env["discovery"]["details"] == "Full untruncated evidence body."
    assert "raw_governance" not in env
    assert "raw_governance_available" not in env
    assert "response_options" not in env
    assert "memory_suggestions" not in env
    assert "disc-123" in env["next_action"]
    assert "use_tool(tool_name='update_finding'" in env["next_action"]
    assert not re.search(r"(?<!['\"])update_finding\(", env["next_action"])

    # arguments=None must not crash when discovery has no id.
    env_no_args = build_experience_envelope(
        "search_shared_memory",
        "knowledge",
        {"success": True, "discovery": {"summary": "no id"}},
        arguments=None,
    )
    assert env_no_args["discovery"]["summary"] == "no id"


def test_search_shared_memory_paginated_details_rewrites_hints_to_use_tool():
    paginated_payload = {
        "success": True,
        "discovery": {"id": "disc-big", "summary": "Large finding", "status": "open"},
        "details": "x" * 2000,
        "pagination": {
            "offset": 0,
            "length": 2000,
            "total_length": 5000,
            "has_more": True,
            "next_offset": 2000,
            "hint": "Pass offset=2000 to continue, or increase length (e.g. length=5000) to read more in one call.",
        },
    }
    env = build_experience_envelope(
        "search_shared_memory",
        "knowledge",
        paginated_payload,
        arguments={"discovery_id": "disc-big", "response_mode": "compact"},
    )
    assert "Full details loaded" not in env["next_action"]
    assert "0-2000 of 5000" in env["next_action"]
    assert "use_tool(tool_name='knowledge'" in env["next_action"]
    assert "use_tool(tool_name='knowledge'" in env["pagination"]["hint"]
    assert "Pass offset=2000 to continue" not in env["pagination"]["hint"]
    assert "response_options" not in env
    assert "raw_governance_available" not in env


def test_search_shared_memory_normalizer_skips_detail_suppression_for_discovery_id():
    from src.mcp_handlers.support.param_normalization import normalize_compact_search_details

    args = {"discovery_id": "disc-123", "include_details": True}
    changes = normalize_compact_search_details(args)
    assert changes == {}
    assert args["include_details"] is True


@pytest.mark.asyncio
async def test_search_shared_memory_rejects_discovery_id_with_query_or_blank():
    import json
    from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

    res = await handle_search_knowledge_graph(
        {"discovery_id": "disc-123", "query": "conflict"}
    )
    payload = json.loads(res[0].text)
    assert payload["success"] is False
    assert payload["error_code"] == "INVALID_PARAM"

    blank_res = await handle_search_knowledge_graph({"discovery_id": "   "})
    blank_payload = json.loads(blank_res[0].text)
    assert blank_payload["success"] is False
    assert blank_payload["error_code"] == "INVALID_PARAM"

    filter_res = await handle_search_knowledge_graph(
        {"discovery_id": "disc-123", "tags": ["governance"]}
    )
    filter_payload = json.loads(filter_res[0].text)
    assert filter_payload["success"] is False
    assert filter_payload["error_code"] == "INVALID_PARAM"


@pytest.mark.asyncio
async def test_canonical_knowledge_search_discovery_id_bypasses_alias_envelope():
    """Canonical `knowledge(action='search', discovery_id=...)` is not an
    experience alias, so envelope_step passes its raw discovery payload through
    unchanged."""
    import json
    from types import SimpleNamespace
    from mcp.types import TextContent
    from src.mcp_handlers.middleware.envelope_step import _apply_experience_envelope

    raw = {
        "success": True,
        "discovery": {"id": "disc-canon", "summary": "Canon", "details": "Body"},
    }
    raw_result = [TextContent(type="text", text=json.dumps(raw))]
    ctx = SimpleNamespace(original_name="knowledge", alias_info=None)
    returned = await _apply_experience_envelope(
        "knowledge",
        {"action": "search", "discovery_id": "disc-canon"},
        ctx,
        raw_result,
    )
    assert returned is raw_result
    assert json.loads(returned[0].text)["discovery"]["details"] == "Body"


@pytest.mark.asyncio
async def test_canonical_knowledge_search_discovery_id_rewrites_paginated_hint():
    """Canonical `knowledge(action='search', discovery_id=...)` bypasses the
    alias envelope, so the handler itself rewrites truncated pagination hints to
    name `knowledge(action='details', ...)` instead of dropped offset/length."""
    import json
    from unittest.mock import AsyncMock, patch
    from mcp.types import TextContent
    from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

    paginated = {
        "success": True,
        "discovery": {"id": "disc-big", "summary": "Big"},
        "details": "x" * 2000,
        "pagination": {
            "offset": 0,
            "length": 2000,
            "total_length": 5000,
            "has_more": True,
            "next_offset": 2000,
            "hint": "Pass offset=2000 to continue, or increase length (e.g. length=5000) to read more in one call.",
        },
    }
    mock_details = AsyncMock(
        return_value=[TextContent(type="text", text=json.dumps(paginated))]
    )
    with patch(
        "src.mcp_handlers.knowledge.handlers.handle_get_discovery_details",
        mock_details,
    ):
        res = await handle_search_knowledge_graph({"discovery_id": "disc-big"})
    payload = json.loads(res[0].text)
    hint = payload["pagination"]["hint"]
    assert "knowledge(action='details', discovery_id='disc-big', offset=2000)" in hint
    assert "Pass offset=2000 to continue" not in hint
