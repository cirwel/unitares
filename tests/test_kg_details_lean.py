"""Tests for paginated details duplicate-preview removal and response_mode='lean' on knowledge(action='details')."""

import json
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest

from src.knowledge_graph import DiscoveryNode, ResponseTo
from src.mcp_handlers.knowledge import handlers as kg_handlers


def _parse(result):
    return json.loads(result[0].text)


def _sample_provenance():
    return {
        "system_version": "4.1.0",
        "agent_state": {
            "status": "active",
            "health": "healthy",
            "coherence": 0.92,
            "E": 0.78,
            "I": 0.81,
            "S": 0.14,
            "V": 0.02,
            "verdict": "continue",
            "risk_score": 0.05,
        },
        "writer_metadata": {"model": "gemini-4-carbon-high", "client": "antigravity"},
        "extra_padding": "x" * 600,
    }


@pytest.fixture
def details_graph():
    graph = AsyncMock()
    with patch.object(kg_handlers, "get_knowledge_graph", AsyncMock(return_value=graph)), \
         patch.object(kg_handlers, "_broadcast_knowledge_read", AsyncMock()):
        yield graph


@pytest.mark.asyncio
async def test_paginated_details_drops_duplicate_preview_and_stale_has_more_flag(details_graph):
    long_body = ("Alpha line. " * 250)[:2500]
    disc = DiscoveryNode(
        id="d-page",
        agent_id="writer-1",
        type="observation",
        summary="Long paginated discovery",
        details=long_body,
        status="resolved",
        closure_class="fix_verified",
        closure_evidence={"pr": 3470},
        provenance=_sample_provenance(),
    )
    details_graph.get_discovery = AsyncMock(return_value=disc)

    page0 = _parse(
        await kg_handlers.handle_get_discovery_details({"discovery_id": "d-page"})
    )
    for forbidden in ("details_preview", "has_details", "details_length", "has_more_details"):
        assert forbidden not in page0["discovery"]
    assert page0["details"] == long_body[:2000]
    assert page0["pagination"]["has_more"] is True
    assert page0["pagination"]["total_length"] == 2500
    assert page0["discovery"]["closure_class"] == "fix_verified"
    assert page0["discovery"]["closure_evidence"] == {"pr": 3470}

    terminal_page = _parse(
        await kg_handlers.handle_get_discovery_details(
            {"discovery_id": "d-page", "offset": 2000}
        )
    )
    for forbidden in ("details_preview", "has_details", "details_length", "has_more_details"):
        assert forbidden not in terminal_page["discovery"]
    assert terminal_page["details"] == long_body[2000:]
    assert terminal_page["pagination"]["has_more"] is False


@pytest.mark.asyncio
async def test_lean_details_strips_provenance_and_envelope_bloat_unpaginated(details_graph):
    now_iso = datetime(2026, 12, 1, 1, 0, tzinfo=timezone.utc).isoformat()
    disc = DiscoveryNode(
        id="d-lean-full",
        agent_id="writer-1",
        type="bug_found",
        summary="Important detail record\nwith second line",
        details="Exact full body that must remain untruncated.",
        tags=["kg", "budget"],
        severity="medium",
        timestamp=now_iso,
        updated_at=now_iso,
        status="resolved",
        response_to=ResponseTo(discovery_id="d-parent", response_type="follow_up"),
        provenance=_sample_provenance(),
        provenance_chain=["a", "b"],
    )
    details_graph.get_discovery = AsyncMock(return_value=disc)

    sig = {
        "uuid": "11111111-2222-4333-8444-555555555555",
        "agent_id": "Reader",
        "identity_context": {"schema": "s22.identity_response.v1", "pad": "y" * 200},
        "identity_assurance": {
            "tier": "strong",
            "caller_proven": True,
            "reason": "verbose explanation",
        },
    }

    with patch("src.mcp_handlers.support.agent_auth.compute_agent_signature", return_value=sig):
        full_raw = (
            await kg_handlers.handle_get_discovery_details(
                {"discovery_id": "d-lean-full", "response_mode": "full"}
            )
        )[0].text
        default_raw = (
            await kg_handlers.handle_get_discovery_details({"discovery_id": "d-lean-full"})
        )[0].text
        lean_raw = (
            await kg_handlers.handle_get_discovery_details(
                {"discovery_id": "d-lean-full", "response_mode": "lean"}
            )
        )[0].text

    full_data = json.loads(full_raw)
    default_data = json.loads(default_raw)
    lean_data = json.loads(lean_raw)

    # Full and default modes retain full fields verbatim.
    assert "provenance" in full_data["discovery"]
    assert "provenance" in default_data["discovery"]
    assert full_data["agent_signature"]["identity_context"]["schema"] == "s22.identity_response.v1"

    # Lean drops provenance, duplicate timestamp, empty arrays, resolved_at=None, server_time, message.
    assert "server_time" not in lean_data
    assert "message" not in lean_data
    assert "agent_signature" not in lean_data
    assert lean_data["caller"] == {
        "uuid": "11111111-2222-4333-8444-555555555555",
        "tier": "strong",
        "caller_proven": True,
    }
    lean_disc = lean_data["discovery"]
    for dropped in (
        "provenance",
        "provenance_chain",
        "timestamp",
        "updated_at",
        "related_to",
        "references_files",
        "resolved_at",
    ):
        assert dropped not in lean_disc

    assert lean_disc["id"] == "d-lean-full"
    assert lean_disc["summary"] == "Important detail record\nwith second line"
    assert lean_disc["details"] == "Exact full body that must remain untruncated."
    assert lean_disc["closure_standard"] == "undeclared"
    assert lean_disc["response_to"] == {
        "discovery_id": "d-parent",
        "response_type": "follow_up",
    }
    assert len(lean_raw.encode("utf-8")) < len(full_raw.encode("utf-8")) - 800


@pytest.mark.asyncio
async def test_lean_details_preserves_pagination_notes_relations_supersession_and_chain(details_graph):
    created_iso = "2026-11-30T10:00:00+00:00"
    updated_iso = "2026-12-01T00:00:00+00:00"
    details_body = (
        "A" * 2100
        + "\n\nResolution notes (2026-12-01T00:00:00+00:00):\nVerified against main."
    )
    root = DiscoveryNode(
        id="d-root",
        agent_id="writer-1",
        type="bug_found",
        summary="Root issue",
        details=details_body,
        timestamp=created_iso,
        updated_at=updated_iso,
        status="superseded",
        related_to=["d-rel"],
        references_files=["src/example.py"],
        provenance=_sample_provenance(),
    )
    child = DiscoveryNode(
        id="d-child",
        agent_id="writer-2",
        type="note",
        summary="Followup note",
        details="Child body details",
        timestamp=updated_iso,
        status="open",
        provenance=_sample_provenance(),
    )
    details_graph.get_discovery = AsyncMock(return_value=root)
    details_graph.get_response_chain = AsyncMock(return_value=[root, child])

    with patch(
        "src.mcp_handlers.knowledge.handlers._annotate_supersession",
        AsyncMock(side_effect=lambda rows, _g: rows[0].update({"superseded_by": ["d-new"]})),
    ), patch(
        "src.mcp_handlers.support.agent_auth.compute_agent_signature",
        return_value={"uuid": None},
    ):
        lean_data = _parse(
            await kg_handlers.handle_get_discovery_details(
                {
                    "discovery_id": "d-root",
                    "include_response_chain": True,
                    "response_mode": "lean",
                }
            )
        )

    assert "caller" not in lean_data
    assert lean_data["details"] == details_body[:2000]
    assert lean_data["pagination"]["has_more"] is True
    assert lean_data["resolution_notes_hint"]
    assert lean_data["discovery"]["updated_at"] == updated_iso
    assert lean_data["discovery"]["related_to"] == ["d-rel"]
    assert lean_data["discovery"]["references_files"] == ["src/example.py"]
    assert lean_data["discovery"]["superseded_by"] == ["d-new"]
    assert lean_data["discovery"]["resolution_notes"]["count"] == 1

    chain = lean_data["response_chain"]
    assert chain["count"] == 2
    assert len(chain["discoveries"]) == 2
    for item in chain["discoveries"]:
        assert "provenance" not in item
        assert "timestamp" not in item
        assert item["has_details"] is True


@pytest.mark.asyncio
async def test_lean_details_preserves_chain_error_object(details_graph):
    disc = DiscoveryNode(
        id="d-err-chain",
        agent_id="writer-1",
        type="note",
        summary="Chain unavailable",
        details="Body text",
        status="open",
        provenance=_sample_provenance(),
    )
    details_graph.get_discovery = AsyncMock(return_value=disc)
    del details_graph.get_response_chain

    lean_data = _parse(
        await kg_handlers.handle_get_discovery_details(
            {
                "discovery_id": "d-err-chain",
                "include_response_chain": True,
                "response_mode": "lean",
                "_param_coercions": {"offset": {"from": "0", "to": 0}},
            }
        )
    )
    assert lean_data["response_chain"]["error"].startswith("Response chain traversal not supported")
    assert lean_data["_param_coercions"]["applied"] == {"offset": {"from": "0", "to": 0}}
