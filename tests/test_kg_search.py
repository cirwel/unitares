"""
Tests for src/mcp_handlers/knowledge_graph.py - comprehensive handler coverage.

Tests cover:
- handle_store_knowledge_graph (single + batch)
- handle_search_knowledge_graph
- handle_get_knowledge_graph
- handle_list_knowledge_graph
- handle_update_discovery_status_graph
- handle_get_discovery_details
- handle_leave_note
- handle_cleanup_knowledge_graph
- handle_get_lifecycle_stats
- _discovery_not_found helper
- _check_display_name_required helper
- _resolve_agent_display helper
"""

import pytest
import json
import sys
import os
from pathlib import Path
from unittest.mock import patch, MagicMock, AsyncMock, PropertyMock
from datetime import datetime, timedelta, timezone
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Optional, List, Dict, Any

project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

from src.knowledge_graph import DiscoveryNode, ResponseTo


# ============================================================================
# Shared helpers
# ============================================================================

from tests.helpers import parse_result


def make_discovery(
    id="disc-1",
    agent_id="test-agent",
    type="note",
    summary="Test discovery",
    details="Some details",
    tags=None,
    severity="low",
    status="open",
    response_to=None,
    provenance=None,
    provenance_chain=None,
) -> DiscoveryNode:
    """Create a DiscoveryNode for testing."""
    return DiscoveryNode(
        id=id,
        agent_id=agent_id,
        type=type,
        summary=summary,
        details=details,
        tags=tags or [],
        severity=severity,
        status=status,
        response_to=response_to,
        provenance=provenance,
        provenance_chain=provenance_chain,
    )


# ============================================================================
# Shared fixtures
# ============================================================================

@pytest.fixture
def mock_mcp_server():
    """Mock the shared mcp_server module."""
    server = MagicMock()
    server.agent_metadata = {}
    server.monitors = {}

    return server


@pytest.fixture
def mock_graph():
    """Mock knowledge graph backend."""
    graph = AsyncMock()
    graph.add_discovery = AsyncMock(return_value=True)
    graph.find_similar = AsyncMock(return_value=[])
    graph.query = AsyncMock(return_value=[])
    graph.get_discovery = AsyncMock(return_value=None)
    graph.get_agent_discoveries = AsyncMock(return_value=[])
    graph.get_stats = AsyncMock(return_value={"total_discoveries": 0, "total_agents": 0})
    graph.update_discovery = AsyncMock(return_value=True)
    graph.full_text_search = AsyncMock(return_value=[])
    graph._get_db = AsyncMock()
    return graph


@pytest.fixture
def patch_common(mock_mcp_server, mock_graph):
    """Patch all common dependencies for knowledge graph handlers."""
    recall_event_recorder = MagicMock()
    with patch("src.mcp_handlers.context.get_context_agent_id", return_value=None), \
         patch("src.mcp_handlers.shared.get_mcp_server", return_value=mock_mcp_server), \
         patch("src.mcp_handlers.knowledge.handlers.mcp_server", mock_mcp_server), \
         patch("src.mcp_handlers.knowledge.mutation_helpers.mcp_server", mock_mcp_server), \
         patch("src.mcp_handlers.knowledge.handlers.get_knowledge_graph", new_callable=AsyncMock, return_value=mock_graph), \
         patch("src.mcp_handlers.knowledge.mutation_helpers.get_knowledge_graph", new_callable=AsyncMock, return_value=mock_graph), \
         patch("src.mcp_handlers.knowledge.search_helpers.record_recall_event", recall_event_recorder), \
         patch("src.mcp_handlers.knowledge.handlers.record_ms"):
        mock_mcp_server.recall_event_recorder = recall_event_recorder
        yield mock_mcp_server, mock_graph


@pytest.fixture
def registered_agent(mock_mcp_server):
    """Register a test agent in the mock server's metadata.

    Uses a valid UUID4 as the key so require_registered_agent can find it
    via direct UUID lookup in agent_metadata.
    """
    import uuid
    agent_uuid = str(uuid.uuid4())
    meta = MagicMock()
    meta.status = "active"
    meta.health_status = "healthy"
    meta.total_updates = 5
    meta.label = "TestAgent"
    meta.display_name = "TestAgent"
    meta.structured_id = "test_agent_opus"
    meta.parent_agent_id = None
    meta.spawn_reason = None
    meta.created_at = "2026-01-01T00:00:00"
    meta.paused_at = None
    mock_mcp_server.agent_metadata[agent_uuid] = meta
    # The registered agent is the bound caller writing as itself: under strict
    # identity a knowledge write naming agent_id needs a resolved binding.
    with patch(
        "src.mcp_handlers.context.get_context_resolved_agent_id",
        return_value=agent_uuid,
    ):
        yield agent_uuid


# ============================================================================
# handle_store_knowledge_graph
# ============================================================================

class TestSearchKnowledgeGraph:

    @pytest.mark.asyncio
    async def test_search_no_filters(self, patch_common):
        """Search with no filters returns indexed filter results."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        discoveries = [make_discovery(id=f"d-{i}", summary=f"Item {i}") for i in range(3)]
        mock_graph.query = AsyncMock(return_value=discoveries)

        result = await handle_search_knowledge_graph({})

        data = parse_result(result)
        assert data["success"] is True
        assert data["count"] == 3
        assert data["search_mode_used"] == "indexed_filters"

    @pytest.mark.asyncio
    async def test_search_coalesces_none_min_similarity(self, patch_common):
        """Regression (dogfood 2026-06-27): the knowledge schema defaults
        min_similarity to None, so arguments.get('min_similarity', 0.3) returned
        None (key present, not absent) and semantic_search crashed at
        `similarity < min_similarity` with "'<' not supported between instances of
        'float' and 'NoneType'". The handler must coalesce None -> 0.3 before
        calling semantic_search."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        mock_graph.semantic_search = AsyncMock(return_value=[])
        mock_graph.full_text_search = AsyncMock(return_value=[])

        # arguments as the validated schema produces them when the caller does not
        # set a threshold: the key is present with value None.
        result = await handle_search_knowledge_graph(
            {"query": "MagicDNS", "limit": 3, "min_similarity": None,
             "search_mode": "semantic"}
        )

        assert parse_result(result)["success"] is True
        assert mock_graph.semantic_search.await_count >= 1
        for call in mock_graph.semantic_search.await_args_list:
            passed = call.kwargs.get("min_similarity")
            assert passed is not None, "handler must not pass min_similarity=None down"
            assert passed == 0.3

    @pytest.mark.asyncio
    async def test_superseded_result_is_flagged(self, patch_common):
        """Agent-facing trust flag (2026-06-21): a superseded result is marked
        superseded + carries the replacement id, so an agent doesn't cite stale
        knowledge. Default search returns superseded rows (only down-ranked)."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        old = make_discovery(id="old-1", summary="stale finding", status="superseded")
        mock_graph.full_text_search = AsyncMock(return_value=[old])
        if hasattr(mock_graph, "semantic_search"):
            del mock_graph.semantic_search  # force FTS path
        mock_graph.get_superseded_by = AsyncMock(return_value={"old-1": ["new-1"]})

        result = await handle_search_knowledge_graph({"query": "stale"})
        data = parse_result(result)
        disc = next(d for d in data["discoveries"] if d["id"] == "old-1")
        assert disc["superseded"] is True
        assert disc["superseded_by"] == ["new-1"]
        assert "superseded_warning" in disc
        assert "new-1" in disc["superseded_warning"]

    @pytest.mark.asyncio
    async def test_superseded_flag_failsoft_without_successor(self, patch_common):
        """If the AGE successor lookup fails, the row is still flagged superseded
        from status (free) — just without superseded_by. Never breaks search."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        old = make_discovery(id="old-2", summary="stale", status="superseded")
        mock_graph.full_text_search = AsyncMock(return_value=[old])
        if hasattr(mock_graph, "semantic_search"):
            del mock_graph.semantic_search
        mock_graph.get_superseded_by = AsyncMock(side_effect=RuntimeError("AGE down"))

        result = await handle_search_knowledge_graph({"query": "stale"})
        data = parse_result(result)
        disc = next(d for d in data["discoveries"] if d["id"] == "old-2")
        assert disc["superseded"] is True
        assert "superseded_by" not in disc
        assert "superseded_warning" in disc

    @pytest.mark.asyncio
    async def test_non_superseded_result_not_flagged(self, patch_common):
        """An open result carries no supersession fields and triggers no lookup."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        fresh = make_discovery(id="ok-1", summary="current", status="open")
        mock_graph.full_text_search = AsyncMock(return_value=[fresh])
        if hasattr(mock_graph, "semantic_search"):
            del mock_graph.semantic_search
        mock_graph.get_superseded_by = AsyncMock(return_value={})

        result = await handle_search_knowledge_graph({"query": "current"})
        data = parse_result(result)
        disc = next(d for d in data["discoveries"] if d["id"] == "ok-1")
        assert "superseded" not in disc
        mock_graph.get_superseded_by.assert_not_awaited()  # no superseded ids -> no AGE read

    @pytest.mark.asyncio
    async def test_open_row_names_the_entries_that_correct_it(self, patch_common):
        """A partly corrected entry stays open, so only corrected_by tells a
        reader that part of it changed. A failed lookup never breaks search."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import (
            handle_get_discovery_details,
            handle_search_knowledge_graph,
        )

        rows = [make_discovery(id="part-1", summary="ruling"),
                make_discovery(id="ok-1", summary="ruling two"),
                make_discovery(id="old-1", summary="ruling three", status="superseded")]
        mock_graph.full_text_search = AsyncMock(return_value=rows)
        if hasattr(mock_graph, "semantic_search"):
            del mock_graph.semantic_search
        mock_graph.get_superseded_by = AsyncMock(return_value={"old-1": ["new-1"]})
        mock_graph.get_corrected_by = AsyncMock(return_value={"part-1": ["fix-2", "fix-1"]})

        data = parse_result(await handle_search_knowledge_graph({"query": "ruling"}))
        found = {d["id"]: d for d in data["discoveries"]}
        assert found["part-1"]["corrected_by"] == ["fix-2", "fix-1"]
        assert "corrected_by" not in found["ok-1"]
        assert "corrected_by" not in found["old-1"]
        assert "old-1" not in mock_graph.get_corrected_by.await_args.args[0]

        mock_graph.get_discovery = AsyncMock(return_value=rows[0])
        for mode in ("full", "lean"):
            data = parse_result(await handle_get_discovery_details(
                {"discovery_id": "part-1", "response_mode": mode}))
            assert data["discovery"]["corrected_by"] == ["fix-2", "fix-1"], mode

        mock_graph.get_corrected_by = AsyncMock(side_effect=RuntimeError("db down"))
        data = parse_result(await handle_search_knowledge_graph({"query": "ruling"}))
        assert data["success"] is True
        assert all("corrected_by" not in d for d in data["discoveries"])

    @pytest.mark.asyncio
    async def test_details_names_the_successor_of_a_superseded_discovery(self, patch_common):
        """details is the digest's open_one route, so a superseded record has
        to say what replaced it there too, not only in a full-mode search."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_get_discovery_details

        mock_graph.get_discovery = AsyncMock(
            return_value=make_discovery(id="old-1", status="superseded")
        )
        mock_graph.get_superseded_by = AsyncMock(return_value={"old-1": ["new-1"]})

        for mode in ("full", "lean"):
            data = parse_result(await handle_get_discovery_details(
                {"discovery_id": "old-1", "response_mode": mode}
            ))
            discovery = data["discovery"]
            assert discovery["superseded_by"] == ["new-1"], mode
            assert "Current version: new-1" in discovery["superseded_warning"], mode
        mock_graph.get_superseded_by.assert_awaited_with(["old-1"])

    @pytest.mark.asyncio
    async def test_details_superseded_without_age_backend_keeps_status_only(self, patch_common):
        """The relational backend has no successor lookup: details still says
        superseded, without inventing a successor."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_get_discovery_details

        mock_graph.get_discovery = AsyncMock(
            return_value=make_discovery(id="old-2", status="superseded")
        )
        if hasattr(mock_graph, "get_superseded_by"):
            del mock_graph.get_superseded_by

        data = parse_result(await handle_get_discovery_details({"discovery_id": "old-2"}))
        assert data["success"] is True
        assert data["discovery"]["status"] == "superseded"
        assert "superseded_by" not in data["discovery"]
        assert "superseded_warning" in data["discovery"]

    @pytest.mark.asyncio
    async def test_details_of_an_open_discovery_does_no_successor_read(self, patch_common):
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_get_discovery_details

        mock_graph.get_discovery = AsyncMock(return_value=make_discovery(id="ok-2"))
        mock_graph.get_superseded_by = AsyncMock(return_value={})

        data = parse_result(await handle_get_discovery_details({"discovery_id": "ok-2"}))
        assert "superseded_warning" not in data["discovery"]
        mock_graph.get_superseded_by.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_stale_row_carries_last_activity_days_beside_the_warning(self, patch_common):
        """The structured age is computed where the warning is, on the same
        last-write basis, and survives the canonical lean projection. A
        fresh entry stored under an older release carries neither (the
        version clause is retired) but keeps system_version as provenance."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        now = datetime.now(timezone.utc)
        stale = make_discovery(id="stale-1", summary="old deploy runbook")
        stale.timestamp = (now - timedelta(days=90)).isoformat()
        fresh = make_discovery(
            id="fresh-1", summary="new deploy runbook",
            provenance={"system_version": "2.14.0"},
        )
        mock_graph.full_text_search = AsyncMock(return_value=[stale, fresh])
        if hasattr(mock_graph, "semantic_search"):
            del mock_graph.semantic_search

        for mode in ("full", "lean"):
            data = parse_result(await handle_search_knowledge_graph(
                {"query": "deploy runbook", "response_mode": mode}
            ))
            rows = {d["id"]: d for d in data["discoveries"]}
            assert rows["stale-1"]["last_activity_days"] == 90, mode
            assert "90 days old and still open" in rows["stale-1"]["staleness_warning"], mode
            assert "last_activity_days" not in rows["fresh-1"], mode
            assert "staleness_warning" not in rows["fresh-1"], mode
        full = parse_result(await handle_search_knowledge_graph({"query": "deploy runbook"}))
        fresh_row = next(d for d in full["discoveries"] if d["id"] == "fresh-1")
        assert fresh_row["system_version"] == "2.14.0"

    @pytest.mark.asyncio
    async def test_update_superseded_by_records_edge(self, patch_common, registered_agent):
        """Write-path fix (2026-06-21): update with superseded_by creates the
        SUPERSEDES edge, not just status. Previously superseded_by was read
        nowhere, so the successor link was silently dropped (18 rows, 0 edges)."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_update_discovery_status_graph

        mock_graph.get_discovery = AsyncMock(return_value=make_discovery(id="old-1", severity="low"))
        mock_graph.update_discovery = AsyncMock(return_value=True)
        mock_graph.supersede_discovery = AsyncMock(return_value={"success": True})

        result = await handle_update_discovery_status_graph({
            "agent_id": registered_agent,
            "discovery_id": "old-1",
            "status": "superseded",
            "superseded_by": "new-1",
        })
        data = parse_result(result)
        assert data["success"] is True
        mock_graph.supersede_discovery.assert_awaited_once_with(new_id="new-1", old_id="old-1")
        assert data["superseded_by"] == "new-1"

    @pytest.mark.asyncio
    async def test_search_with_query_text_fts(self, patch_common):
        """Search with query text uses FTS when available."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        # Make graph have full_text_search but no semantic_search
        mock_graph.full_text_search = AsyncMock(return_value=[
            make_discovery(id="fts-1", summary="Matching result"),
        ])
        # Remove semantic_search to force FTS path
        if hasattr(mock_graph, 'semantic_search'):
            del mock_graph.semantic_search

        result = await handle_search_knowledge_graph({
            "query": "matching",
        })

        data = parse_result(result)
        assert data["success"] is True
        assert data["count"] == 1
        assert data["search_mode_used"] == "fts"

    @pytest.mark.asyncio
    async def test_search_with_filters(self, patch_common):
        """Search with metadata filters."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        discoveries = [make_discovery(id="d-1", type="bug_found", severity="high")]
        mock_graph.query = AsyncMock(return_value=discoveries)

        result = await handle_search_knowledge_graph({
            "discovery_type": "bug_found",
            "severity": "high",
        })

        data = parse_result(result)
        assert data["success"] is True

    @pytest.mark.asyncio
    async def test_search_empty_results(self, patch_common):
        """Search returning no results includes helpful hints."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        mock_graph.query = AsyncMock(return_value=[])

        result = await handle_search_knowledge_graph({
            "query": "nonexistent stuff",
            "semantic": False,
        })

        data = parse_result(result)
        assert data["success"] is True
        assert data["count"] == 0
        mock_mcp_server.recall_event_recorder.assert_called_once()
        args, kwargs = mock_mcp_server.recall_event_recorder.call_args
        assert args[:2] == ("zero_result", "nonexistent stuff")
        assert kwargs["query_terms"] == 2
        assert kwargs["search_mode"] == "fts"
        assert kwargs["detail"] == {
            "hybrid_skipped": False,
            "fts_or_fallback_skipped": False,
            "tags_present": False,
        }

    @pytest.mark.asyncio
    async def test_hybrid_no_lexical_match_flags_low_confidence(self, patch_common):
        """Hybrid hits with zero FTS (lexical) anchor are flagged low_confidence.

        Anisotropic cosine lets a query get semantic-only hits with no keyword
        match (the 'confident noise' case the 2026-06-20 probes exposed). When
        the FTS lane returns nothing, the surfaced results are semantic-only, so
        the handler marks the response low_confidence instead of presenting it
        as a trustworthy match.
        """
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        disc = make_discovery(id="sem-only", summary="tangential semantic neighbor")
        mock_graph.semantic_search = AsyncMock(return_value=[(disc, 0.36)])
        mock_graph.full_text_search = AsyncMock(return_value=[])  # no keyword match

        result = await handle_search_knowledge_graph({
            "query": "how to bake sourdough bread",
            "search_mode": "hybrid",
        })

        data = parse_result(result)
        assert data["success"] is True
        assert data.get("low_confidence") is True
        assert "confidence_note" in data
        mock_mcp_server.recall_event_recorder.assert_called_once_with(
            "low_confidence",
            "how to bake sourdough bread",
            query_terms=5,
            search_mode="hybrid_rrf",
        )

    @pytest.mark.asyncio
    async def test_hybrid_with_lexical_match_not_low_confidence(self, patch_common):
        """A keyword-anchored hybrid result is NOT flagged low_confidence."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        disc = make_discovery(id="anchored", summary="exact keyword match here")
        mock_graph.semantic_search = AsyncMock(return_value=[(disc, 0.36)])
        mock_graph.full_text_search = AsyncMock(return_value=[disc])  # FTS anchored it

        result = await handle_search_knowledge_graph({
            "query": "keyword",
            "search_mode": "hybrid",
        })

        data = parse_result(result)
        assert data["success"] is True
        assert data.get("low_confidence") is not True
        assert "confidence_note" not in data

    @pytest.mark.asyncio
    async def test_verbatim_hit_without_fts_anchor_is_not_low_confidence(self, patch_common):
        """Issue #1711: the note must not disavow a literal match.

        PostgreSQL indexes some spans whole (`acmeco/unitares-paper-v7` is one
        `file` lexeme), so a result can carry the caller's exact query string
        and still anchor nothing in the FTS arm. The old code read "no lexical
        anchor" as "no lexical match" and told the caller to treat a
        lexically-perfect rank-1 hit as exploratory.
        """
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        disc = make_discovery(
            id="path-swallowed",
            summary="v7 paper skeleton LIVE in private repo acmeco/unitares-paper-v7",
        )
        mock_graph.semantic_search = AsyncMock(return_value=[(disc, 0.36)])
        mock_graph.full_text_search = AsyncMock(return_value=[])

        result = await handle_search_knowledge_graph({
            "query": "unitares-paper-v7",
            "search_mode": "hybrid",
        })

        data = parse_result(result)
        assert data["success"] is True
        assert data.get("low_confidence") is not True
        assert "confidence_note" not in data
        assert "lexical_index_note" in data
        mock_mcp_server.recall_event_recorder.assert_called_once_with(
            "lexical_index_miss",
            "unitares-paper-v7",
            query_terms=1,
            search_mode="hybrid_rrf",
            detail={"verbatim_results": 1, "returned": 1},
        )

    @pytest.mark.asyncio
    async def test_hybrid_nonexistent_tag_returns_zero(self, patch_common):
        """Dogfood finding bdb18ee4e52ee7d6: `tags` is an exact filter in hybrid too.

        Phase 4 (#62) applied tags as an RRF boost on the hybrid path and
        skipped the exact post-filter, while the schema kept saying "Filter by
        exact tags". A tag nobody used returned five results in auto mode and
        zero in forced fts. No document carries the tag, so the response must
        be empty regardless of how well the text matched.
        """
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        disc = make_discovery(id="text-match", summary="open finding about search", tags=["python"])
        mock_graph.semantic_search = AsyncMock(return_value=[(disc, 0.8)])
        mock_graph.full_text_search = AsyncMock(return_value=[disc])

        result = await handle_search_knowledge_graph({
            "query": "open finding",
            "search_mode": "hybrid",
            "tags": ["__probe_tag_missing__"],
        })

        data = parse_result(result)
        assert data["success"] is True
        assert data["count"] == 0
        assert data["search_mode_used"] == "hybrid_rrf"
        # The backend mock ignored the predicate, so the post-filter backstop
        # did the work and says so.
        assert data["tag_filter_dropped"] == 1
        assert mock_graph.semantic_search.await_args.kwargs["tags"] == ["probe-tag-missing"]
        assert mock_graph.full_text_search.await_args.kwargs["tags"] == ["probe-tag-missing"]

    @pytest.mark.asyncio
    async def test_hybrid_tag_filter_keeps_only_tagged_documents(self, patch_common):
        """A stronger text match without the tag must not outrank a tagged one — it must be absent."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        tagged = make_discovery(id="tagged", summary="search finding", tags=["kg-search"])
        untagged = make_discovery(id="untagged", summary="search finding too", tags=["other"])
        mock_graph.semantic_search = AsyncMock(return_value=[(untagged, 0.9), (tagged, 0.5)])
        mock_graph.full_text_search = AsyncMock(return_value=[untagged, tagged])

        result = await handle_search_knowledge_graph({
            "query": "search finding",
            "search_mode": "hybrid",
            "tags": ["KG Search"],  # normalize_tags folds this to kg-search, as the store path does
        })

        data = parse_result(result)
        assert data["success"] is True
        assert data["count"] == 1
        assert data["discoveries"][0]["id"] == "tagged"
        assert data["tag_filter_dropped"] == 1
        assert mock_graph.full_text_search.await_args.kwargs["tags"] == ["kg-search"]

    @pytest.mark.asyncio
    async def test_hybrid_pushes_tag_predicate_into_both_arms(self, patch_common):
        """The predicate rides inside both ranked backend queries, so a tagged
        row that ranks below the first-stage limit is still retrieved. With
        the backends honoring it, the post-filter has nothing to drop."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        tagged = make_discovery(id="tagged", summary="search finding", tags=["kg-search"])
        mock_graph.semantic_search = AsyncMock(return_value=[(tagged, 0.5)])
        mock_graph.full_text_search = AsyncMock(return_value=[tagged])

        result = await handle_search_knowledge_graph({
            "query": "search finding",
            "search_mode": "hybrid",
            "tags": ["kg-search"],
        })

        data = parse_result(result)
        assert data["success"] is True
        assert [d["id"] for d in data["discoveries"]] == ["tagged"]
        assert "tag_filter_dropped" not in data
        assert mock_graph.semantic_search.await_args.kwargs["tags"] == ["kg-search"]
        assert mock_graph.full_text_search.await_args.kwargs["tags"] == ["kg-search"]
        mock_graph.query.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_fts_and_semantic_modes_push_tag_predicate(self, patch_common):
        """Same contract in the single-arm modes: the predicate reaches the backend."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        tagged = make_discovery(id="tagged", summary="search finding", tags=["kg-search"])
        mock_graph.semantic_search = AsyncMock(return_value=[(tagged, 0.5)])
        mock_graph.full_text_search = AsyncMock(return_value=[tagged])

        fts = parse_result(await handle_search_knowledge_graph({
            "query": "search finding",
            "search_mode": "fts",
            "tags": ["kg-search"],
        }))
        assert fts["search_mode_used"] == "fts"
        assert fts["count"] == 1
        assert mock_graph.full_text_search.await_args.kwargs["tags"] == ["kg-search"]

        semantic = parse_result(await handle_search_knowledge_graph({
            "query": "search finding",
            "search_mode": "semantic",
            "tags": ["kg-search"],
        }))
        assert semantic["search_mode_used"] == "semantic"
        assert semantic["count"] == 1
        assert mock_graph.semantic_search.await_args.kwargs["tags"] == ["kg-search"]

    @pytest.mark.asyncio
    async def test_supplied_tags_that_normalize_to_nothing_are_rejected(self, patch_common):
        """A filter the caller wrote must not silently become no filter."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        disc = make_discovery(id="d-1", summary="search finding", tags=["other"])
        mock_graph.semantic_search = AsyncMock(return_value=[(disc, 0.8)])
        mock_graph.full_text_search = AsyncMock(return_value=[disc])

        result = await handle_search_knowledge_graph({
            "query": "search finding",
            "search_mode": "hybrid",
            "tags": ["++"],
        })

        data = parse_result(result)
        assert data["success"] is False
        assert "normalize" in data["error"]
        mock_graph.semantic_search.assert_not_awaited()
        mock_graph.full_text_search.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_semantic_to_fts_fallback_counts_tag_filter_drops(self, patch_common):
        """The fallback path has its own filter loop; its drops must be disclosed too."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        untagged = make_discovery(id="untagged", summary="search finding", tags=["other"])
        mock_graph.semantic_search = AsyncMock(return_value=[])
        mock_graph.full_text_search = AsyncMock(return_value=[untagged])

        result = await handle_search_knowledge_graph({
            "query": "search finding",
            "search_mode": "semantic",
            "tags": ["kg-search"],
        })

        data = parse_result(result)
        assert data["success"] is True
        assert data["count"] == 0
        assert data["tag_filter_dropped"] == 1
        assert mock_graph.full_text_search.await_args.kwargs["tags"] == ["kg-search"]

    @pytest.mark.asyncio
    async def test_hybrid_without_tags_sends_no_tag_kwarg(self, patch_common):
        """Untagged searches must reach the backends exactly as before."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        disc = make_discovery(id="d-1", summary="anything at all")
        mock_graph.semantic_search = AsyncMock(return_value=[(disc, 0.8)])
        mock_graph.full_text_search = AsyncMock(return_value=[disc])

        result = await handle_search_knowledge_graph({"query": "anything", "search_mode": "hybrid"})

        data = parse_result(result)
        assert data["count"] == 1
        assert "tag_filter_dropped" not in data
        assert "tags" not in mock_graph.semantic_search.await_args.kwargs
        assert "tags" not in mock_graph.full_text_search.await_args.kwargs
        mock_graph.query.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_auto_mode_hybrid_honors_tag_filter(self, patch_common, monkeypatch):
        """The probe ran in auto mode; the contract must hold there, not only when hybrid is forced."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        monkeypatch.setenv("UNITARES_ENABLE_HYBRID", "1")
        disc = make_discovery(id="text-match", summary="open finding about search", tags=["python"])
        mock_graph.semantic_search = AsyncMock(return_value=[(disc, 0.8)])
        mock_graph.full_text_search = AsyncMock(return_value=[disc])

        result = await handle_search_knowledge_graph({
            "query": "open finding",
            "tags": ["__probe_tag_missing__"],
        })

        data = parse_result(result)
        assert data["search_mode_used"] == "hybrid_rrf"
        assert data["count"] == 0

    @pytest.mark.asyncio
    async def test_hybrid_graph_expansion_neighbors_obey_tag_filter(self, patch_common, monkeypatch):
        """A 1-hop neighbor pulled in by graph expansion is still subject to the
        filter: expansion widens the candidate pool, not the contract."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        monkeypatch.setenv("UNITARES_ENABLE_RELATED_EXPANSION", "1")
        seed = make_discovery(id="seed", summary="search finding", tags=["kg-search"])
        seed.related_to = ["neighbor"]
        neighbor = make_discovery(id="neighbor", summary="linked but untagged", tags=["other"])
        mock_graph.semantic_search = AsyncMock(return_value=[(seed, 0.9)])
        mock_graph.full_text_search = AsyncMock(return_value=[seed])
        mock_graph.get_discovery = AsyncMock(return_value=neighbor)

        result = await handle_search_knowledge_graph({
            "query": "search finding",
            "search_mode": "hybrid",
            "tags": ["kg-search"],
        })

        data = parse_result(result)
        assert data["search_mode_used"] == "hybrid_rrf_graph"
        assert [d["id"] for d in data["discoveries"]] == ["seed"]
        assert data["tag_filter_dropped"] == 1
        mock_graph.get_discovery.assert_awaited()

    @pytest.mark.asyncio
    async def test_verbatim_check_matches_details_and_tags(self, patch_common):
        """The verbatim probe reads the whole document, not just the summary."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        disc = make_discovery(
            id="in-tags",
            summary="unrelated heading",
            details="see docs/ontology/identity.md",
            tags=["slug-paper-v7-skeleton"],
        )
        mock_graph.semantic_search = AsyncMock(return_value=[(disc, 0.36)])
        mock_graph.full_text_search = AsyncMock(return_value=[])

        result = await handle_search_knowledge_graph({
            "query": "identity.md slug-paper-v7-skeleton",
            "search_mode": "hybrid",
        })

        data = parse_result(result)
        assert data.get("low_confidence") is not True
        assert "lexical_index_note" in data

    @pytest.mark.asyncio
    async def test_partial_verbatim_match_still_low_confidence(self, patch_common):
        """One term present is not "the caller's terms are here".

        The suppression must require EVERY probe term, or it becomes a blanket
        opt-out of the low-confidence signal the 2026-06-20 probes justified.
        """
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        disc = make_discovery(id="partial", summary="sourdough only", details="")
        mock_graph.semantic_search = AsyncMock(return_value=[(disc, 0.36)])
        mock_graph.full_text_search = AsyncMock(return_value=[])

        result = await handle_search_knowledge_graph({
            "query": "sourdough rye starter",
            "search_mode": "hybrid",
        })

        data = parse_result(result)
        assert data.get("low_confidence") is True
        assert "confidence_note" in data
        assert "lexical_index_note" not in data

    @pytest.mark.asyncio
    async def test_negated_term_is_not_probed_verbatim(self, patch_common):
        """A leading '-' asks for ABSENCE; demanding it verbatim inverts intent."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        disc = make_discovery(id="negation", summary="anima-mcp broker notes", details="")
        mock_graph.semantic_search = AsyncMock(return_value=[(disc, 0.36)])
        mock_graph.full_text_search = AsyncMock(return_value=[])

        result = await handle_search_knowledge_graph({
            "query": "anima-mcp -sensors",
            "search_mode": "hybrid",
        })

        data = parse_result(result)
        # 'anima-mcp' is present and '-sensors' is an exclusion, not a
        # requirement, so this is a verbatim match, not a low-confidence one.
        assert data.get("low_confidence") is not True
        assert "lexical_index_note" in data

    @pytest.mark.asyncio
    async def test_long_query_gets_or_recall_fallback(self, patch_common):
        """Recall floor (2026-06-20): a long natural-language query whose
        AND-FTS misses must still get the OR-recall fallback.

        Reproduces the live zero-result floor: semantic returns nothing, the
        semantic→FTS fallback runs AND (which a 14-term query rarely satisfies),
        and the OR retry — the one that would hit — was gated off by the old
        complex_query_term_limit=4. With the cap raised, OR recall fires and the
        answer is returned instead of a bare 0.
        """
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        hit = make_discovery(id="or-hit", summary="agent adoption governance answer")

        async def fts(query, limit, operator, **kwargs):
            # AND matches nothing (not all 14 terms co-occur); OR recovers it.
            return [hit] if operator == "OR" else []

        mock_graph.semantic_search = AsyncMock(return_value=[])
        mock_graph.full_text_search = AsyncMock(side_effect=fts)

        result = await handle_search_knowledge_graph({
            "query": "what should I work on next to make agents actually want to use governance",
        })

        data = parse_result(result)
        assert data["success"] is True
        assert data["count"] == 1
        # OR recall fired rather than being skipped for being "too long".
        assert "fts_fallback_skipped_reason" not in data
        assert data.get("fts_fallback_used") is True

    @pytest.mark.asyncio
    async def test_search_with_include_details(self, patch_common):
        """Search with include_details=True returns full content."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        discoveries = [make_discovery(id="d-1", details="Full details here")]
        mock_graph.query = AsyncMock(return_value=discoveries)

        result = await handle_search_knowledge_graph({
            "include_details": True,
        })

        data = parse_result(result)
        assert data["success"] is True
        if data["count"] > 0:
            assert "details" in data["discoveries"][0]
            assert data["discovery_retrieval_options"]["current_tier"] == "full_inline"
            assert "can be large" in data["discovery_retrieval_options"]["all_inline"]

    @pytest.mark.asyncio
    async def test_search_digest_keeps_lifecycle_metadata_and_details_preview(self, patch_common):
        """Summary-only search is a useful intermediate tier, not an id/title stub."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        discovery = make_discovery(
            id="digest-1",
            details="Previewable details that should not require expanding every result.",
            tags=["response-ux", "dogfood"],
            severity="medium",
        )
        discovery.timestamp = "2026-08-22T10:00:00+00:00"
        discovery.updated_at = "2026-08-23T10:00:00+00:00"
        mock_graph.query = AsyncMock(return_value=[discovery])

        result = await handle_search_knowledge_graph({"include_details": False})

        data = parse_result(result)
        item = data["discoveries"][0]
        assert "details" not in item
        assert item["details_preview"].startswith("Previewable details")
        assert item["has_details"] is True
        assert item["has_more_details"] is False
        assert item["status"] == "open"
        assert item["severity"] == "medium"
        assert item["tags"] == ["response-ux", "dogfood"]
        assert item["created_at"] == "2026-08-22T10:00:00+00:00"
        assert item["updated_at"] == "2026-08-23T10:00:00+00:00"
        assert data["discovery_retrieval_options"]["current_tier"] == "digest"
        assert "knowledge(action='details'" in data["discovery_retrieval_options"]["open_one"]
        assert "Open one" in data["_tip"]

    @pytest.mark.asyncio
    async def test_search_list_caps_essay_summaries_without_truncating_detail_read(self, patch_common):
        """Multi-result search projects summaries; the stored finding stays intact."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import (
            handle_get_discovery_details,
            handle_search_knowledge_graph,
        )

        long_summary = "Historical Claude essay: " + "several claims and context. " * 25
        discoveries = [
            make_discovery(id=f"essay-{index}", summary=long_summary, details="Full evidence")
            for index in range(5)
        ]
        mock_graph.query = AsyncMock(return_value=discoveries)

        data = parse_result(await handle_search_knowledge_graph({"include_details": False}))
        assert data["count"] == 5
        assert all(len(item["summary"]) <= 200 for item in data["discoveries"])
        assert all(item["summary"].endswith("...") for item in data["discoveries"])
        assert len(json.dumps(data, ensure_ascii=False).encode()) < 5_000

        expanded = parse_result(await handle_search_knowledge_graph({"include_details": True}))
        assert all(item["summary"] == long_summary for item in expanded["discoveries"])
        assert all(item["details"] == "Full evidence" for item in expanded["discoveries"])

        mock_graph.query = AsyncMock(return_value=[discoveries[0]])
        auto_expanded = parse_result(await handle_search_knowledge_graph({}))
        assert auto_expanded["discoveries"][0]["summary"] == long_summary
        assert auto_expanded["discoveries"][0]["details"] == "Full evidence"

        mock_graph.get_discovery = AsyncMock(return_value=discoveries[0])
        detail = parse_result(await handle_get_discovery_details({"discovery_id": "essay-0"}))
        assert detail["discovery"]["summary"] == long_summary

    @pytest.mark.asyncio
    async def test_search_exception_handling(self, patch_common):
        """Exception from graph backend returns error response."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        mock_graph.query = AsyncMock(side_effect=Exception("DB down"))

        result = await handle_search_knowledge_graph({})

        data = parse_result(result)
        assert data["success"] is False
        assert "failed to search" in data["error"].lower()

    @pytest.mark.asyncio
    async def test_search_substring_scan_fallback(self, patch_common):
        """When no FTS/semantic available, falls back to substring scan."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        # Remove both search methods to trigger substring scan
        mock_graph_spec = AsyncMock()
        mock_graph_spec.query = AsyncMock(return_value=[
            make_discovery(id="d-1", summary="Contains keyword here"),
        ])
        # Make hasattr return False for semantic_search and full_text_search
        del mock_graph_spec.semantic_search
        del mock_graph_spec.full_text_search

        with patch("src.mcp_handlers.knowledge.handlers.get_knowledge_graph", new_callable=AsyncMock, return_value=mock_graph_spec):
            result = await handle_search_knowledge_graph({
                "query": "keyword",
            })

        data = parse_result(result)
        assert data["success"] is True
        assert data["search_mode_used"] == "substring_scan"

    @pytest.mark.asyncio
    async def test_search_with_agent_id_filter(self, patch_common):
        """Search filtered by agent_id."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        discoveries = [make_discovery(id="d-1", agent_id="specific-agent")]
        mock_graph.query = AsyncMock(return_value=discoveries)

        result = await handle_search_knowledge_graph({
            "agent_id": "specific-agent",
        })

        data = parse_result(result)
        assert data["success"] is True

    @pytest.mark.asyncio
    async def test_search_with_agent_id_filter_param_reaches_backend_query(self, patch_common):
        """The documented `agent_id_filter` param (schema: "Filter by author
        agent UUID") must actually reach the backend filter, not just be
        accepted and silently dropped (it used to have no effect at all)."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        mock_graph.query = AsyncMock(return_value=[
            make_discovery(id="d-mine", agent_id="specific-agent"),
        ])

        result = await handle_search_knowledge_graph({
            "agent_id_filter": "specific-agent",
        })

        data = parse_result(result)
        assert data["success"] is True
        assert mock_graph.query.call_args.kwargs["agent_id"] == "specific-agent"

    def test_parse_search_request_prefers_agent_id_filter_over_agent_id(self):
        """agent_id_filter is the documented filter param; agent_id remains a
        fallback for callers that predate it, but must not win when both are
        supplied."""
        from src.mcp_handlers.knowledge.handlers import _parse_knowledge_search_request

        request = _parse_knowledge_search_request({
            "agent_id_filter": "filter-agent",
            "agent_id": "caller-agent",
        })
        assert request.agent_id == "filter-agent"

    def test_parse_search_request_agent_id_fallback_when_no_filter(self):
        from src.mcp_handlers.knowledge.handlers import _parse_knowledge_search_request

        request = _parse_knowledge_search_request({"agent_id": "caller-agent"})
        assert request.agent_id == "caller-agent"

    def test_parse_search_trims_explicit_author_filter(self):
        from src.mcp_handlers.knowledge.handlers import _parse_knowledge_search_request

        request = _parse_knowledge_search_request({
            "agent_id_filter": "  filter-agent  ",
            "agent_id": "caller-agent",
        })
        assert request.agent_id == "filter-agent"

    @pytest.mark.parametrize("blank", ["", "  "])
    def test_parse_search_rejects_blank_explicit_author_filter(self, blank):
        from src.mcp_handlers.knowledge.handlers import (
            _SearchParameterError,
            _parse_knowledge_search_request,
        )

        with pytest.raises(_SearchParameterError, match="agent_id_filter"):
            _parse_knowledge_search_request({
                "agent_id_filter": blank,
                "agent_id": "caller-agent",
            })

    @pytest.mark.asyncio
    @pytest.mark.parametrize("tool_name", ["knowledge", "search_shared_memory"])
    @pytest.mark.parametrize("search_mode", ["indexed_filters", "substring_scan"])
    async def test_wire_author_filter_reaches_search_and_its_read_event(
        self, patch_common, monkeypatch, tool_name, search_mode,
    ):
        """The real FastMCP model and dispatch must retain the author filter."""
        from src import mcp_server
        from src.mcp_handlers.knowledge import handlers

        _, graph = patch_common
        rows = [
            make_discovery(id="wanted", agent_id="wanted-author", summary="keyword"),
            make_discovery(id="other", agent_id="other-author", summary="keyword"),
        ]

        async def query(**kwargs):
            author = kwargs.get("agent_id")
            return [row for row in rows if not author or row.agent_id == author]

        graph.query = AsyncMock(side_effect=query)
        del graph.full_text_search
        del graph.semantic_search
        broadcast = AsyncMock()
        monkeypatch.setattr(handlers, "_broadcast_knowledge_read", broadcast)
        arguments = {"agent_id_filter": "wanted-author", "response_mode": "full"}
        if tool_name == "knowledge":
            arguments["action"] = "search"
        if search_mode == "substring_scan":
            arguments["query"] = "keyword"

        tool = mcp_server.mcp._tool_manager.get_tool(tool_name)
        result = parse_result(await tool.run(arguments=arguments, context=None))

        assert result["success"] is True
        payload = result["raw_governance"] if tool_name == "search_shared_memory" else result
        assert payload["search_mode_used"] == search_mode
        assert [row["id"] for row in payload["discoveries"]] == ["wanted"]
        if search_mode == "indexed_filters":
            assert graph.query.call_args.kwargs["agent_id"] == "wanted-author"
        # The search schedules its broadcast in the background, so read the
        # call, which is recorded when it is scheduled.
        assert broadcast.call_args.kwargs["payload"]["filter_agent_id"] == "wanted-author"

    @pytest.mark.asyncio
    async def test_exclude_agent_labels_drops_matching_rows(self, patch_common):
        """exclude_agent_labels filters post-query so the main Discoveries feed
        can hide janitorial residents (e.g. Vigil) without losing them from
        agent-drill-down views. The match is on display_name, case-insensitive."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        # Register two agents with distinct labels in agent_metadata so the
        # display-name resolver returns something meaningful.
        mock_mcp_server.agent_metadata = {
            "vigil-uuid": SimpleNamespace(label="Vigil", display_name="Vigil"),
            "worker-uuid": SimpleNamespace(label="Worker", display_name="Worker"),
        }

        mock_graph.query = AsyncMock(return_value=[
            make_discovery(id="d-v1", agent_id="vigil-uuid", summary="Groundskeeper"),
            make_discovery(id="d-w1", agent_id="worker-uuid", summary="Real finding"),
            make_discovery(id="d-v2", agent_id="vigil-uuid", summary="Another groundskeeper"),
        ])

        result = await handle_search_knowledge_graph({
            "exclude_agent_labels": ["Vigil"],
        })

        data = parse_result(result)
        assert data["success"] is True
        assert data["count"] == 1
        ids = [d["id"] for d in data["discoveries"]]
        assert ids == ["d-w1"]

    @pytest.mark.asyncio
    async def test_exclude_agent_labels_empty_list_is_no_op(self, patch_common):
        """Passing an empty list (or omitting the param) must not filter
        anything — otherwise the default MCP-tool call would silently lose
        results for any caller that passes the param unconditionally."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        mock_graph.query = AsyncMock(return_value=[
            make_discovery(id="d-1", summary="One"),
            make_discovery(id="d-2", summary="Two"),
        ])

        result = await handle_search_knowledge_graph({
            "exclude_agent_labels": [],
        })

        data = parse_result(result)
        assert data["count"] == 2

    @pytest.mark.asyncio
    async def test_search_with_tags(self, patch_common):
        """Search filtered by tags."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        discoveries = [make_discovery(id="d-1", tags=["python", "bug"])]
        mock_graph.query = AsyncMock(return_value=discoveries)

        result = await handle_search_knowledge_graph({
            "tags": ["python"],
        })

        data = parse_result(result)
        assert data["success"] is True

    @pytest.mark.asyncio
    async def test_search_param_aliases(self, patch_common):
        """Parameter aliases work (e.g. 'search' -> 'query')."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        # "search" is an alias for "query" in PARAM_ALIASES
        mock_graph.query = AsyncMock(return_value=[])
        # Remove semantic/FTS to test substring path
        del mock_graph.semantic_search
        del mock_graph.full_text_search

        result = await handle_search_knowledge_graph({
            "search": "test query",
        })

        data = parse_result(result)
        assert data["success"] is True
        # The query should have been resolved
        assert data.get("query") == "test query"

    @pytest.mark.asyncio
    async def test_search_with_provenance(self, patch_common):
        """Search with include_provenance=True returns provenance data."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        disc = make_discovery(
            id="d-1",
            provenance={"agent_state": {"status": "active"}},
            provenance_chain=[{"agent_id": "parent", "relationship": "direct_parent"}],
        )
        mock_graph.query = AsyncMock(return_value=[disc])

        result = await handle_search_knowledge_graph({
            "include_provenance": True,
        })

        data = parse_result(result)
        assert data["success"] is True
        assert data["count"] == 1
        assert "provenance" in data["discoveries"][0]
        assert "provenance_chain" in data["discoveries"][0]


# ============================================================================
# search_shared_memory digest, from the real handler serialization
# ============================================================================

# Synthetic writers at live lengths (2026-09-26 captures): UUID identities,
# write-time labels of 30, 15 and 49 characters.
_LIVE_WRITERS = (
    ("claude-migration-drift-triager", "5b0c1f7e-1a2b-4c3d-8e9f-0000000000a1"),
    ("claude_5b0c1f7e", "5b0c1f7e-1a2b-4c3d-8e9f-0000000000a2"),
    ("claude-code-kg-retrieval-assessment-claude_5b0c1f", "5b0c1f7e-1a2b-4c3d-8e9f-0000000000a3"),
)
_LIVE_SUMMARY = (
    "DEPLOY: all live services now on master — lease plane + governance MCP "
    "(deploy worktree, via deploy-lease-plane.sh / deploy-mcp.sh), sentinel-beam "
    "+ gateway-mcp (dev checkout, kickstart). Migration 042 was applied MANUALLY "
    "mid-deploy: deploy scripts do NOT run DB migrations, so diff the migrations "
    "directory against core.schema_migrations and apply the gap before restart."
)
_LIVE_TAGS = [
    "deploy", "migrations", "schema-migrations", "ops-gotcha", "lease-plane",
    "acmeco-unitares", "for-future-agents",
]


def _live_row(rank, *, days_old=5, type="note", status="open", label=None,
              summary=_LIVE_SUMMARY, version="2.18.0"):
    written = datetime.now(timezone.utc) - timedelta(days=days_old, microseconds=rank)
    default_label, agent_id = _LIVE_WRITERS[rank % len(_LIVE_WRITERS)]
    return DiscoveryNode(
        id=written.isoformat(),  # live ids are store timestamps
        agent_id=agent_id,
        type=type,
        summary=summary,
        details="Sibling of the earlier gotcha. " * 40,
        tags=list(_LIVE_TAGS),
        severity="high",
        status=status,
        timestamp=written.isoformat(),
        provenance={
            "writer_label_at_write": label or default_label,
            "system_version": version,
        },
    )


async def _friendly_payload(graph, rows, *, lexical=True, **arguments):
    """The canonical payload search_shared_memory's envelope receives: the
    alias's argument normalization, then the canonical handler (and its
    response-mode shaping). Returns ``(payload, arguments)``."""
    from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph
    from src.mcp_handlers.support.param_normalization import (
        normalize_compact_search_details,
    )

    graph.semantic_search = AsyncMock(
        return_value=[(row, 0.5 - rank / 100) for rank, row in enumerate(rows)]
    )
    graph.full_text_search = AsyncMock(return_value=list(rows) if lexical else [])
    args = {"query": "how do deploys apply schema changes", "search_mode": "hybrid",
            **arguments}
    normalize_compact_search_details(args)
    payload = parse_result(await handle_search_knowledge_graph(dict(args)))
    return payload, args


async def _friendly_search(graph, rows, *, lexical=True, **arguments):
    """search_shared_memory as served: _friendly_payload, then the envelope."""
    from src.mcp_handlers.middleware.envelope_step import build_experience_envelope

    payload, args = await _friendly_payload(graph, rows, lexical=lexical, **arguments)
    return build_experience_envelope("search_shared_memory", "knowledge", payload, args)


def _wire_bytes(envelope):
    return len(json.dumps(envelope, ensure_ascii=False).encode("utf-8"))


def _assert_attribution_whole(envelope, rows):
    writers = {row.id: (row.provenance["writer_label_at_write"], row.agent_id) for row in rows}
    for digest in envelope["memory_suggestions"]:
        label, agent_id = writers[digest["discovery_id"]]
        assert digest["agent_id"] == agent_id
        assert digest["by"] == label
    assert "digest_attribution_omitted" not in envelope


class TestFriendlySearchDigest:
    """The lean digest a default search_shared_memory call returns, built
    from real handler output rather than hand-written envelope input."""

    @pytest.mark.asyncio
    async def test_superseded_row_names_its_successor(self, patch_common):
        mock_mcp_server, mock_graph = patch_common
        rows = [
            _live_row(0, status="superseded"),
            _live_row(1, days_old=108),
            _live_row(2, days_old=90),
        ]
        successor = "2026-08-24T08:00:00.000001+00:00"
        mock_graph.get_superseded_by = AsyncMock(return_value={rows[0].id: [successor]})

        env = await _friendly_search(mock_graph, rows)

        digests = {d["discovery_id"]: d for d in env["memory_suggestions"]}
        assert len(digests) == 3
        old = digests[rows[0].id]
        assert old["status"] == "superseded"
        assert old["superseded_by"] == successor
        assert "superseded_warning" not in old  # status + successor say it
        assert _wire_bytes(env) <= 3_000
        _assert_attribution_whole(env, rows)

    @pytest.mark.asyncio
    async def test_corrected_rows_name_the_newest_correction(self, patch_common):
        """In the digests and in the one-line rows after them."""
        mock_mcp_server, mock_graph = patch_common
        rows = [_live_row(i) for i in range(5)]
        newest = "2026-12-22T21:56:00.000001+00:00"
        mock_graph.get_corrected_by = AsyncMock(
            return_value={rows[0].id: [newest, "older"], rows[4].id: [newest]})

        env = await _friendly_search(mock_graph, rows)

        shown = {d["discovery_id"]: d for d in env["memory_suggestions"] + env["more_results"]}
        assert {i for i, d in shown.items() if "corrected_by" in d} == {rows[0].id, rows[4].id}
        assert shown[rows[0].id]["corrected_by"] == newest
        assert shown[rows[4].id]["corrected_by"] == newest
        _assert_attribution_whole(env, rows[:3])

    @pytest.mark.asyncio
    async def test_stale_rows_carry_last_activity_days_and_one_note(self, patch_common):
        """A durable stale row and an open-means-unresolved stale row both
        carry `last_activity_days` in the digest, never the per-row sentence; one note
        explains the field. A fresh row stored two releases back carries no
        staleness at all (D1)."""
        mock_mcp_server, mock_graph = patch_common
        rows = [
            _live_row(0, days_old=108, type="pattern"),
            _live_row(1, days_old=90, type="bug_found"),
            _live_row(2, days_old=5, version="2.14.0"),
        ]

        env = await _friendly_search(mock_graph, rows)

        digests = {d["discovery_id"]: d for d in env["memory_suggestions"]}
        assert digests[rows[0].id]["last_activity_days"] == 108
        assert digests[rows[1].id]["last_written_on"] == rows[1].timestamp[:10]
        assert digests[rows[1].id]["last_activity_days"] == 90
        assert "last_activity_days" not in digests[rows[2].id]
        assert all("staleness_warning" not in d for d in digests.values())
        note = env["state_summary"]["staleness_note"]
        assert "last_activity_days" in note and "verify" in note
        assert json.dumps(env).count(note) == 1
        assert _wire_bytes(env) <= 3_000
        _assert_attribution_whole(env, rows)

        full = await _friendly_search(mock_graph, rows, response_mode="full")
        canonical = {d["id"]: d for d in full["raw_governance"]["discoveries"]}
        durable = canonical[rows[0].id]["staleness_warning"]
        assert durable.startswith("Last written 108 days ago")
        assert "verify before acting" in durable
        unresolved = canonical[rows[1].id]["staleness_warning"]
        assert "90 days old and still open" in unresolved
        assert "staleness_warning" not in canonical[rows[2].id]
        assert canonical[rows[2].id]["system_version"] == "2.14.0"
        assert "Written against" not in json.dumps(full)

    @pytest.mark.asyncio
    async def test_low_confidence_search_says_it_once_and_keeps_its_results(self, patch_common):
        """A semantic-only result set is flagged and its note stated once. The
        second copy used to be paid for with a whole digest here (2 of 3
        shown). Low-confidence envelopes are the tightest the digest gets, so
        attribution is asserted in rank order and by the marker, not as
        3/3: that margin is a few dozen bytes."""
        mock_mcp_server, mock_graph = patch_common
        rows = [_live_row(rank, days_old=days) for rank, days in enumerate((90, 5, 108))]

        env = await _friendly_search(mock_graph, rows, lexical=False)

        assert env["low_confidence"] is True
        assert env["state_summary"]["low_confidence"] is True
        note = env["confidence_note"]
        assert json.dumps(env, ensure_ascii=False).count(note) == 1
        digests = env["memory_suggestions"]
        assert [d["discovery_id"] for d in digests] == [row.id for row in rows]
        assert [("last_activity_days" in d) for d in digests] == [True, False, True]
        assert "staleness_note" in env["state_summary"]
        assert _wire_bytes(env) <= 3_000
        top_label, top_id = _LIVE_WRITERS[0]
        assert (digests[0]["by"], digests[0]["agent_id"]) == (top_label, top_id)
        withheld = any("agent_id" not in d or "by" not in d for d in digests)
        assert (env.get("digest_attribution_omitted") is True) == withheld

    @pytest.mark.asyncio
    async def test_withheld_attribution_is_always_marked(self, patch_common):
        """Across varied labels and summaries, attribution stays visible and
        any omission would still need an explicit marker."""
        mock_mcp_server, mock_graph = patch_common
        withheld_seen = 0
        # Search-list summaries now cap at 200 characters. Sweep beyond that
        # boundary to confirm the digest's budget and attribution behavior.
        for summary_len in range(150, 243, 3):
            for label_len in (15, 30, 50):
                for days_old in (5, 90):
                    for lexical in (True, False):
                        rows = [
                            _live_row(
                                rank, days_old=days_old + rank,
                                label=f"writer-{rank}-" + "x" * (label_len - 9),
                                summary=_LIVE_SUMMARY[:summary_len],
                            )
                            for rank in range(3)
                        ]
                        env = await _friendly_search(mock_graph, rows, lexical=lexical)
                        case = (label_len, summary_len, days_old, lexical)
                        assert _wire_bytes(env) <= 3_000, case
                        digests = env["memory_suggestions"]
                        assert digests, case
                        withheld = any(
                            "agent_id" not in d or "by" not in d for d in digests
                        )
                        withheld_seen += withheld
                        assert (env.get("digest_attribution_omitted") is True) == withheld, case
                        for digest in digests:
                            if "agent_id" in digest:
                                row = next(r for r in rows if r.id == digest["discovery_id"])
                                assert digest["agent_id"] == row.agent_id, case
        assert withheld_seen == 0

    @pytest.mark.asyncio
    async def test_coaching_gives_attribution_only_the_room_it_takes(self, patch_common):
        """Compact diagnostics keep optional coaching. Each piece yields to
        attribution in turn and comes back if it fits; explicit detail-request
        omission disclosures remain. Compare with the same real payload
        stripped of attribution. Lean omits the repeated coaching by default
        and is covered by the independent budget/attribution sweeps."""
        from src.mcp_handlers.middleware.envelope_step import build_experience_envelope

        mock_mcp_server, mock_graph = patch_common
        ladder_only, ladder_back = 0, 0
        for summary_len in range(150, 300, 10):
            for label_len in (15, 59):
                for days_old in (5, 90):
                    for details in (False, True):
                        rows = [
                            _live_row(
                                rank, days_old=days_old + rank,
                                label=f"writer-{rank}-" + "x" * (label_len - 9),
                                summary=_LIVE_SUMMARY[:summary_len],
                            )
                            for rank in range(3)
                        ]
                        extra = {"include_details": True} if details else {}
                        payload, args = await _friendly_payload(mock_graph, rows, response_mode="compact", **extra)
                        bare_payload = json.loads(json.dumps(payload))
                        for row in bare_payload["discoveries"]:
                            row.pop("by", None)
                            row.pop("_agent_id", None)
                        env = build_experience_envelope(
                            "search_shared_memory", "knowledge", payload, dict(args))
                        bare = build_experience_envelope(
                            "search_shared_memory", "knowledge", bare_payload, dict(args))
                        case = (summary_len, label_len, days_old, details)
                        if bare.get("projection_truncated"):
                            continue  # the budget steps' own trimming, not attribution's
                        assert _wire_bytes(env) <= 3_000, case
                        _assert_attribution_whole(env, rows)
                        # Whatever gave way would not fit back; the rest is
                        # exactly as the attribution-free response had it,
                        # in the same place.
                        gave_way = [
                            key for key in ("response_options", "discovery_retrieval_options")
                            if env.get(key) != bare.get(key)
                        ]
                        for key in gave_way:
                            assert _wire_bytes({**env, key: bare[key]}) > 3_000, (case, key)
                        assert [k for k in env if k in bare] == [k for k in bare if k in env], case
                        if details:
                            retrieval = env["discovery_retrieval_options"]
                            assert retrieval["requested_tier"] == "full_inline", case
                            assert "before serialization" in retrieval["details_omitted_by"], case
                        ladder_only += gave_way == ["response_options"]
                        ladder_back += gave_way == ["discovery_retrieval_options"]
        # Both outcomes the old wholesale drop threw away are reached: the
        # ladder alone yielding, and the ladder coming back once the
        # retrieval extras made room.
        assert ladder_only and ladder_back


# ============================================================================
# handle_get_knowledge_graph
# ============================================================================

class TestGetKnowledgeGraph:

    @pytest.mark.asyncio
    async def test_get_happy_path(self, patch_common, registered_agent):
        """Get discoveries for a registered agent."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_get_knowledge_graph

        discoveries = [
            make_discovery(id="d-1", agent_id=registered_agent, summary="First"),
            make_discovery(id="d-2", agent_id=registered_agent, summary="Second"),
        ]
        mock_graph.get_agent_discoveries = AsyncMock(return_value=discoveries)

        result = await handle_get_knowledge_graph({
            "agent_id": registered_agent,
        })

        data = parse_result(result)
        assert data["success"] is True
        assert data["count"] == 2

    @pytest.mark.asyncio
    async def test_get_unregistered_agent(self, patch_common):
        """Get for unregistered agent returns error."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_get_knowledge_graph

        result = await handle_get_knowledge_graph({
            "agent_id": "nonexistent-agent",
        })

        data = parse_result(result)
        assert data["success"] is False

    @pytest.mark.asyncio
    async def test_get_empty_results(self, patch_common, registered_agent):
        """Get returns empty list when no discoveries found."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_get_knowledge_graph

        mock_graph.get_agent_discoveries = AsyncMock(return_value=[])

        result = await handle_get_knowledge_graph({
            "agent_id": registered_agent,
        })

        data = parse_result(result)
        assert data["success"] is True
        assert data["count"] == 0
        assert data["discoveries"] == []

    @pytest.mark.asyncio
    async def test_get_with_limit(self, patch_common, registered_agent):
        """Get respects limit parameter."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_get_knowledge_graph

        mock_graph.get_agent_discoveries = AsyncMock(return_value=[])

        result = await handle_get_knowledge_graph({
            "agent_id": registered_agent,
            "limit": 5,
        })

        # Verify limit was passed to the graph backend
        mock_graph.get_agent_discoveries.assert_awaited_once_with(registered_agent, limit=5)

    @pytest.mark.asyncio
    async def test_get_exception_handling(self, patch_common, registered_agent):
        """Exception from graph backend returns error."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_get_knowledge_graph

        mock_graph.get_agent_discoveries = AsyncMock(side_effect=Exception("DB error"))

        result = await handle_get_knowledge_graph({
            "agent_id": registered_agent,
        })

        data = parse_result(result)
        assert data["success"] is False
        assert "failed to retrieve" in data["error"].lower()

    @pytest.mark.asyncio
    async def test_get_with_include_details(self, patch_common, registered_agent):
        """Get with include_details=True includes details in output."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_get_knowledge_graph

        disc = make_discovery(id="d-1", agent_id=registered_agent, details="Full details content")
        mock_graph.get_agent_discoveries = AsyncMock(return_value=[disc])

        result = await handle_get_knowledge_graph({
            "agent_id": registered_agent,
            "include_details": True,
        })

        data = parse_result(result)
        assert data["success"] is True
        assert data["count"] == 1
        assert "details" in data["discoveries"][0]


# ============================================================================
# handle_list_knowledge_graph
# ============================================================================

class TestListKnowledgeGraph:

    @pytest.mark.asyncio
    async def test_list_happy_path(self, patch_common):
        """List returns graph statistics."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_list_knowledge_graph

        mock_graph.get_stats = AsyncMock(return_value={
            "total_discoveries": 42,
            "total_agents": 5,
        })

        result = await handle_list_knowledge_graph({})

        data = parse_result(result)
        assert data["success"] is True
        assert data["stats"]["total_discoveries"] == 42
        assert data["stats"]["total_agents"] == 5
        assert "42" in data["message"]
        assert "5" in data["message"]

    @pytest.mark.asyncio
    async def test_list_empty_graph(self, patch_common):
        """List returns zero counts for empty graph."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_list_knowledge_graph

        mock_graph.get_stats = AsyncMock(return_value={
            "total_discoveries": 0,
            "total_agents": 0,
        })

        result = await handle_list_knowledge_graph({})

        data = parse_result(result)
        assert data["success"] is True
        assert data["stats"]["total_discoveries"] == 0

    @pytest.mark.asyncio
    async def test_list_exception_handling(self, patch_common):
        """Exception from graph backend returns error."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_list_knowledge_graph

        mock_graph.get_stats = AsyncMock(side_effect=Exception("Stats error"))

        result = await handle_list_knowledge_graph({})

        data = parse_result(result)
        assert data["success"] is False
        assert "failed to list" in data["error"].lower()


# ============================================================================
# _discovery_not_found helper
# ============================================================================

class TestDiscoveryNotFound:

    @pytest.mark.asyncio
    async def test_not_found_no_suggestions(self, patch_common):
        """Returns plain not-found error when no prefix matches."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import _discovery_not_found

        mock_db = AsyncMock()
        mock_db.kg_prefix_suggestions = AsyncMock(return_value=[])
        mock_graph._get_db = AsyncMock(return_value=mock_db)

        result = await _discovery_not_found("2026-nonexistent", mock_graph)

        data = json.loads(result.text)
        assert data["success"] is False
        assert "not found" in data["error"].lower()
        assert "recovery" not in data

    @pytest.mark.asyncio
    async def test_not_found_with_suggestions(self, patch_common):
        """Returns suggestions when prefix matches exist."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import _discovery_not_found

        mock_db = AsyncMock()
        mock_db.kg_prefix_suggestions = AsyncMock(return_value=[
            "2026-01-01T00:00:00.123456",
            "2026-01-01T00:00:00.789012",
        ])
        mock_graph._get_db = AsyncMock(return_value=mock_db)

        result = await _discovery_not_found("2026", mock_graph)

        data = json.loads(result.text)
        assert data["success"] is False
        assert "did you mean" in data["error"].lower()
        assert "recovery" in data
        assert len(data["recovery"]["matching_ids"]) == 2

    @pytest.mark.asyncio
    async def test_not_found_db_error_graceful(self, patch_common):
        """Falls back to plain error when DB query fails."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import _discovery_not_found

        mock_graph._get_db = AsyncMock(side_effect=Exception("DB unavailable"))

        result = await _discovery_not_found("2026-missing", mock_graph)

        data = json.loads(result.text)
        assert data["success"] is False
        assert "not found" in data["error"].lower()


# ============================================================================
# _check_display_name_required helper
# ============================================================================

class TestCheckDisplayNameRequired:

    def test_has_real_display_name(self, patch_common, registered_agent, mock_mcp_server):
        """Returns (None, None) when agent has a meaningful display_name."""
        from src.mcp_handlers.knowledge.handlers import _check_display_name_required

        error, warning = _check_display_name_required(registered_agent, {})

        assert error is None
        assert warning is None

    def test_auto_generates_for_uuid_display_name(self, patch_common, mock_mcp_server):
        """Auto-generates display_name when current one is a UUID."""
        import uuid
        agent_id = str(uuid.uuid4())
        meta = MagicMock()
        meta.status = "active"
        meta.display_name = agent_id  # Display name is the UUID itself
        meta.label = agent_id
        mock_mcp_server.agent_metadata[agent_id] = meta

        from src.mcp_handlers.knowledge.handlers import _check_display_name_required

        with patch("src.mcp_handlers.knowledge.handlers._check_display_name_required.__module__"):
            error, warning = _check_display_name_required(agent_id, {})

        assert error is None
        # Warning should mention auto-generated
        if warning:
            assert "auto-generated" in warning.lower()

    def test_no_metadata_graceful(self, patch_common):
        """Gracefully handles agents not in metadata."""
        from src.mcp_handlers.knowledge.handlers import _check_display_name_required

        error, warning = _check_display_name_required("unknown-agent", {})

        # Should not error - just auto-generate
        assert error is None


# ============================================================================
# _resolve_agent_display helper
# ============================================================================

class TestResolveAgentDisplay:

    def test_resolve_known_agent(self, patch_common, registered_agent, mock_mcp_server):
        """Resolves agent display info from metadata."""
        from src.mcp_handlers.knowledge.handlers import _resolve_agent_display

        result = _resolve_agent_display(registered_agent)

        assert "agent_id" in result
        assert "display_name" in result
        assert result["display_name"] == "TestAgent"
        assert "identity_assurance" not in result
        assert "identity_context" not in result

    def test_resolve_unknown_agent(self, patch_common):
        """Returns agent_id as fallback for unknown agents."""
        from src.mcp_handlers.knowledge.handlers import _resolve_agent_display

        result = _resolve_agent_display("unknown-agent-xyz")

        assert result["agent_id"] == "unknown-agent-xyz"
        assert result["display_name"] == "unknown-agent-xyz"

    def test_resolve_by_structured_id(self, patch_common, mock_mcp_server):
        """Resolves agent by structured_id (not UUID key)."""
        meta = MagicMock()
        meta.structured_id = "opus_agent_20260101"
        meta.display_name = "Opus Agent"
        meta.label = "Opus Agent"
        mock_mcp_server.agent_metadata["uuid-123"] = meta

        from src.mcp_handlers.knowledge.handlers import _resolve_agent_display

        result = _resolve_agent_display("opus_agent_20260101")

        assert result["display_name"] == "Opus Agent"

    @pytest.mark.parametrize(
        "lookup_field",
        ["public_agent_id", "structured_id", "label", "display_name"],
    )
    def test_resolve_by_supported_metadata_alias(
        self, patch_common, mock_mcp_server, lookup_field
    ):
        """Every documented metadata alias can locate the registry UUID."""
        meta = SimpleNamespace(
            public_agent_id=None,
            structured_id=None,
            label=None,
            display_name=None,
        )
        setattr(meta, lookup_field, "agent-alias")
        mock_mcp_server.agent_metadata["uuid-alias"] = meta

        from src.mcp_handlers.knowledge.handlers import _resolve_agent_display

        result = _resolve_agent_display("agent-alias")

        assert result["uuid"] == "uuid-alias"
        assert result["agent_id"] == "agent-alias"

    def test_resolve_builds_trimmed_claimed_display_payload(
        self, patch_common, mock_mcp_server
    ):
        """Claimed display names stay cosmetic and metadata text is trimmed."""
        mock_mcp_server.agent_metadata["uuid-claimed"] = SimpleNamespace(
            public_agent_id="  Gpt_20260802  ",
            structured_id="legacy-handle",
            display_name="  Ada  ",
            label="ignored-label",
        )

        from src.mcp_handlers.knowledge.handlers import _resolve_agent_display

        result = _resolve_agent_display("uuid-claimed")

        assert result == {
            "uuid": "uuid-claimed",
            "agent_id": "Gpt_20260802",
            "structured_agent_id": "Gpt_20260802",
            "display_name": "Ada",
            "label_source": "claimed",
        }

    def test_resolve_marks_handle_display_as_auto(
        self, patch_common, mock_mcp_server
    ):
        """A display copied from the public handle is not a claimed label."""
        mock_mcp_server.agent_metadata["uuid-auto"] = SimpleNamespace(
            public_agent_id="Gpt_20260802",
            structured_id=None,
            display_name="Gpt_20260802",
            label=None,
        )

        from src.mcp_handlers.knowledge.handlers import _resolve_agent_display

        result = _resolve_agent_display("uuid-auto")

        assert result["label_source"] == "auto"


# ============================================================================
# Integration-level edge cases
# ============================================================================

class TestDiscoveryNotFoundAdditional:

    @pytest.mark.asyncio
    async def test_not_found_with_string_rows(self, patch_common):
        """Returns suggestions from string-typed rows (lines 52-53)."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import _discovery_not_found

        mock_db = AsyncMock()
        mock_db.kg_prefix_suggestions = AsyncMock(return_value=[
            "2026-01-01T00:00:00.111111",
            "2026-01-01T00:00:00.222222",
        ])
        mock_graph._get_db = AsyncMock(return_value=mock_db)

        result = await _discovery_not_found("2026", mock_graph)

        data = json.loads(result.text)
        assert data["success"] is False
        assert "did you mean" in data["error"].lower()
        assert len(data["recovery"]["matching_ids"]) == 2


# ============================================================================
# _check_display_name_required - additional edge cases
# ============================================================================

class TestCheckDisplayNameAdditional:

    def test_auto_pattern_display_name(self, patch_common, mock_mcp_server):
        """Auto-generated display name (auto_ prefix) triggers auto-generation (line 97)."""
        import uuid
        agent_id = str(uuid.uuid4())
        meta = MagicMock()
        meta.status = "active"
        meta.display_name = "auto_20260101_abc"  # auto_ pattern
        meta.label = "auto_20260101_abc"
        mock_mcp_server.agent_metadata[agent_id] = meta

        from src.mcp_handlers.knowledge.handlers import _check_display_name_required

        error, warning = _check_display_name_required(agent_id, {})

        assert error is None
        if warning:
            assert "auto-generated" in warning.lower()

    def test_agent_prefix_display_name(self, patch_common, mock_mcp_server):
        """Agent_ prefix display name triggers auto-generation."""
        import uuid
        agent_id = str(uuid.uuid4())
        meta = MagicMock()
        meta.status = "active"
        meta.display_name = "Agent_abc123"
        meta.label = "Agent_abc123"
        mock_mcp_server.agent_metadata[agent_id] = meta

        from src.mcp_handlers.knowledge.handlers import _check_display_name_required

        error, warning = _check_display_name_required(agent_id, {})

        assert error is None
        if warning:
            assert "auto-generated" in warning.lower()

    def test_check_display_name_exception_graceful(self):
        """Exception in check is suppressed (lines 139-141)."""
        from src.mcp_handlers.knowledge.handlers import _check_display_name_required

        # Patch get_mcp_server at the import source to raise
        with patch("src.mcp_handlers.shared.get_mcp_server", side_effect=RuntimeError("broken")):
            error, warning = _check_display_name_required("any-agent", {})

        assert error is None
        assert warning is None


# ============================================================================
# _resolve_agent_display - additional edge cases
# ============================================================================

class TestResolveAgentDisplayAdditional:

    def test_resolve_exception_graceful(self, patch_common):
        """Exception in resolve returns fallback (lines 176-177)."""
        from src.mcp_handlers.knowledge.handlers import _resolve_agent_display

        with patch("src.mcp_handlers.shared.get_mcp_server", side_effect=RuntimeError("broken")):
            result = _resolve_agent_display("any-agent")

        assert result["agent_id"] == "any-agent"
        assert result["display_name"] == "any-agent"


# ============================================================================
# _agent_display_for_response helper
# ============================================================================

class TestAgentDisplayForResponse:
    """The ``agent`` block mirrors the signature's proof, not its ontology.

    ``identity_context`` is the largest block in a write envelope and describes
    the caller rather than the KG row, so serializing it under both ``agent``
    and ``agent_signature`` repeated ~970 bytes in every store response. The
    canonical copy belongs to ``agent_signature``.
    """

    def _signature(self):
        return {
            "uuid": "uuid-abc",
            "agent_id": "Claude_Test",
            "structured_agent_id": "Claude_Test",
            "display_name": "claude_test",
            "label_source": "claimed",
            "identity_context": {"schema": "s22.identity_response.v1"},
            "identity_assurance": {"tier": "strong", "caller_proven": True},
        }

    def test_mirrors_proof_without_duplicating_context(self, patch_common):
        from src.mcp_handlers.knowledge import handlers as kg

        with patch.object(
            kg_auth_module(), "compute_agent_signature", return_value=self._signature()
        ):
            result = kg._agent_display_for_response("Claude_Test", {})

        # The consistency contract: uuid and proof strength agree with the
        # final envelope, so top-level `agent` cannot contradict it.
        assert result["uuid"] == "uuid-abc"
        assert result["identity_assurance"]["tier"] == "strong"
        assert result["identity_assurance"]["caller_proven"] is True
        # The ontology block is not repeated here.
        assert "identity_context" not in result

    def test_seeded_context_is_stripped(self, patch_common):
        """A caller-supplied _agent_display cannot smuggle the block back in."""
        from src.mcp_handlers.knowledge import handlers as kg

        seeded = {"_agent_display": {"identity_context": {"schema": "stale"}}}
        with patch.object(
            kg_auth_module(), "compute_agent_signature", return_value=self._signature()
        ):
            result = kg._agent_display_for_response("Claude_Test", seeded)

        assert "identity_context" not in result

    def test_unproven_signature_leaves_display_untouched(self, patch_common):
        """No uuid means no proof to mirror; the metadata-only block stands."""
        from src.mcp_handlers.knowledge import handlers as kg

        with patch.object(
            kg_auth_module(), "compute_agent_signature", return_value={"uuid": None}
        ):
            result = kg._agent_display_for_response("Claude_Test", {})

        assert "identity_context" not in result
        assert "identity_assurance" not in result

    def test_seeded_context_stripped_when_signature_unproven(self, patch_common):
        """The degraded path strips seeded context too.

        Regression for the #2192 review at d0496b9: the pop sat after the
        enrichment loop, but a signature with no uuid returns early, so a
        seeded block survived in exactly the unproven case.
        """
        from src.mcp_handlers.knowledge import handlers as kg

        seeded = {"_agent_display": {"identity_context": {"schema": "stale"}}}
        with patch.object(
            kg_auth_module(), "compute_agent_signature", return_value={"uuid": None}
        ):
            result = kg._agent_display_for_response("Claude_Test", seeded)

        assert "identity_context" not in result

    def test_seeded_context_stripped_when_signature_raises(self, patch_common):
        """The exception path strips seeded context too.

        Same review: `compute_agent_signature` raising returns agent_display
        before any enrichment, so the block has to be gone before the try.
        """
        from src.mcp_handlers.knowledge import handlers as kg

        seeded = {"_agent_display": {"identity_context": {"schema": "stale"}}}
        with patch.object(
            kg_auth_module(),
            "compute_agent_signature",
            side_effect=RuntimeError("signature backend down"),
        ):
            result = kg._agent_display_for_response("Claude_Test", seeded)

        assert "identity_context" not in result


def kg_auth_module():
    """The agent_auth module object `_agent_display_for_response` imports."""
    from src.mcp_handlers.support import agent_auth

    return agent_auth


# ============================================================================
# handle_store_knowledge_graph - additional coverage
# ============================================================================

class TestSearchKnowledgeGraphAdditional:

    @pytest.mark.asyncio
    async def test_search_semantic_mode(self, patch_common):
        """Search with semantic=True uses semantic search (lines 513-521)."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        disc = make_discovery(id="sem-1", summary="Semantic result")
        mock_graph.semantic_search = AsyncMock(return_value=[(disc, 0.85)])

        result = await handle_search_knowledge_graph({
            "query": "conceptual similarity test",
            "semantic": True,
        })

        data = parse_result(result)
        assert data["success"] is True
        assert data["search_mode_used"] == "semantic"
        assert data["count"] == 1

    @pytest.mark.asyncio
    async def test_search_semantic_with_filters(self, patch_common):
        """Search semantic with metadata filters (lines 544-557)."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        disc1 = make_discovery(id="sem-1", summary="Match", type="bug_found", severity="high", tags=["python"])
        disc2 = make_discovery(id="sem-2", summary="Wrong type", type="note")
        mock_graph.semantic_search = AsyncMock(return_value=[
            (disc1, 0.9), (disc2, 0.8)
        ])

        result = await handle_search_knowledge_graph({
            "query": "matching concept",
            "semantic": True,
            "discovery_type": "bug_found",
            "severity": "high",
            "tags": ["python"],
            "status": "open",
        })

        data = parse_result(result)
        assert data["success"] is True
        assert data["count"] == 1

    @pytest.mark.asyncio
    async def test_search_semantic_fallback_to_fts(self, patch_common):
        """Search semantic returning 0 results falls back to FTS (lines 602-632)."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        disc = make_discovery(id="fts-1", summary="FTS fallback result")
        mock_graph.semantic_search = AsyncMock(return_value=[])
        mock_graph.full_text_search = AsyncMock(return_value=[disc])

        result = await handle_search_knowledge_graph({
            "query": "search with fallback",
            "semantic": True,
        })

        data = parse_result(result)
        assert data["success"] is True
        assert data["fallback_used"] is True
        assert "semantic_fallback_fts" in data["search_mode_used"]

    @pytest.mark.asyncio
    async def test_search_fts_multi_term_or_default(self, patch_common):
        """FTS multi-term queries use OR by default (no per-term fallback needed)."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        disc = make_discovery(id="fts-or-1", summary="Matches one of the terms")
        # Remove semantic_search to force FTS path
        del mock_graph.semantic_search
        # Single FTS call should find results with OR-default
        mock_graph.full_text_search = AsyncMock(return_value=[disc])

        result = await handle_search_knowledge_graph({
            "query": "multiple word query",
        })

        data = parse_result(result)
        assert data["success"] is True
        assert data["count"] == 1
        assert data["search_mode_used"] == "fts"
        # No fallback needed — OR-default handles multi-term in primary query
        assert data.get("fallback_used") is not True

    @pytest.mark.asyncio
    async def test_search_returns_empty_when_all_fallbacks_miss(self, patch_common):
        """When semantic AND FTS both return zero, search returns an honest empty
        result rather than retrying semantic at a noise-floor threshold. The old
        lower-threshold fallback (min_similarity=0.2) confidently surfaced random
        results on genuine misses; removed 2026-04-20."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        mock_graph.semantic_search = AsyncMock(return_value=[])
        mock_graph.full_text_search = AsyncMock(return_value=[])

        # Explicit opt-out of the archived/cold second pass, which would
        # otherwise re-query on this short page; this test is about the first.
        result = await handle_search_knowledge_graph({
            "query": "obscure search concept with no matches",
            "semantic": True,
            "include_archived": False, "include_cold": False,
        })

        data = parse_result(result)
        assert data["success"] is True
        assert data["count"] == 0
        # Semantic was called exactly once — no lower-threshold retry
        assert mock_graph.semantic_search.await_count == 1
        assert "lower_threshold" not in data["search_mode_used"]

    @pytest.mark.asyncio
    async def test_search_fts_with_agent_filter(self, patch_common):
        """Search FTS with agent_id filter (line 547)."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        disc1 = make_discovery(id="fts-1", summary="Match", agent_id="agent-a")
        disc2 = make_discovery(id="fts-2", summary="Other", agent_id="agent-b")
        del mock_graph.semantic_search
        mock_graph.full_text_search = AsyncMock(return_value=[disc1, disc2])

        result = await handle_search_knowledge_graph({
            "query": "test",
            "agent_id": "agent-a",
        })

        data = parse_result(result)
        assert data["success"] is True
        assert data["count"] == 1

    @pytest.mark.asyncio
    async def test_search_empty_with_long_query_hints(self, patch_common):
        """Empty results with long query show specific hints (lines 787-788)."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        del mock_graph.semantic_search
        del mock_graph.full_text_search
        mock_graph.query = AsyncMock(return_value=[])

        result = await handle_search_knowledge_graph({
            "query": "this is a very long query with five or more words",
        })

        data = parse_result(result)
        assert data["success"] is True
        assert data["count"] == 0
        assert "empty_results_hints" in data or "tip" in data

    @pytest.mark.asyncio
    async def test_search_empty_with_single_word_hints(self, patch_common):
        """Empty results with single word query shows tag suggestion (lines 795-796)."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        del mock_graph.semantic_search
        del mock_graph.full_text_search
        mock_graph.query = AsyncMock(return_value=[])

        result = await handle_search_knowledge_graph({
            "query": "identity",
        })

        data = parse_result(result)
        assert data["success"] is True
        assert data["count"] == 0
        assert "empty_results_hints" in data or "tip" in data

    @pytest.mark.asyncio
    async def test_search_empty_with_filter_hints(self, patch_common):
        """Empty results with active filters show filter-specific hints (lines 803-809)."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        mock_graph.query = AsyncMock(return_value=[])

        result = await handle_search_knowledge_graph({
            "query": "test",
            "agent_id": "specific-agent",
            "tags": ["python"],
            "discovery_type": "insight",
            "severity": "high",
            "semantic": False,
        })

        data = parse_result(result)
        assert data["success"] is True
        assert data["count"] == 0

    @pytest.mark.asyncio
    async def test_search_limit_cap_hint(self, patch_common):
        """Results at limit show _more_available hint (lines 829)."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        discoveries = [make_discovery(id=f"d-{i}", summary=f"Item {i}") for i in range(5)]
        mock_graph.query = AsyncMock(return_value=discoveries)

        result = await handle_search_knowledge_graph({
            "limit": 5,
        })

        data = parse_result(result)
        assert data["success"] is True
        if data["count"] == 5:
            assert "_more_available" in data

    @pytest.mark.asyncio
    async def test_search_semantic_threshold_explanation(self, patch_common):
        """Semantic search includes threshold explanation (lines 833-837)."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        disc = make_discovery(id="sem-1", summary="Result")
        mock_graph.semantic_search = AsyncMock(return_value=[(disc, 0.5)])

        result = await handle_search_knowledge_graph({
            "query": "conceptual search query",
            "semantic": True,
        })

        data = parse_result(result)
        assert data["success"] is True
        if data["count"] > 0:
            assert "similarity_threshold_explanation" not in data

    @pytest.mark.asyncio
    async def test_search_similarity_scores_included(self, patch_common):
        """Semantic search includes similarity scores (lines 856-862)."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        disc1 = make_discovery(id="sem-1", summary="Close match")
        disc2 = make_discovery(id="sem-2", summary="Another match")
        mock_graph.semantic_search = AsyncMock(return_value=[
            (disc1, 0.85), (disc2, 0.72)
        ])

        result = await handle_search_knowledge_graph({
            "query": "test concept query",
            "semantic": True,
        })

        data = parse_result(result)
        assert data["success"] is True
        if data["count"] > 0 and "similarity_scores" in data:
            assert "sem-1" in data["similarity_scores"]

    @pytest.mark.asyncio
    async def test_search_synthesize_with_enough_results(self, patch_common):
        """Search with synthesize=True when enough results triggers synthesis (lines 877-890)."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        discoveries = [make_discovery(id=f"d-{i}", summary=f"Item {i}") for i in range(5)]
        mock_graph.query = AsyncMock(return_value=discoveries)

        with patch("src.mcp_handlers.knowledge.search_helpers.synthesize_results",
                    new_callable=AsyncMock,
                    return_value={"summary": "Synthesized results"}):
            result = await handle_search_knowledge_graph({
                "synthesize": True,
            })

            data = parse_result(result)
            assert data["success"] is True
            if data["count"] >= 3:
                assert "synthesis" in data

    @pytest.mark.asyncio
    async def test_search_synthesize_below_threshold(self, patch_common):
        """Search with synthesize=True but too few results skips synthesis (line 892)."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        discoveries = [make_discovery(id="d-1", summary="Single")]
        mock_graph.query = AsyncMock(return_value=discoveries)

        result = await handle_search_knowledge_graph({
            "synthesize": True,
        })

        data = parse_result(result)
        assert data["success"] is True
        assert "_synthesis_note" in data
        assert "fewer than" in data["_synthesis_note"]

    @pytest.mark.asyncio
    async def test_search_indexed_status_filter(self, patch_common):
        """Search with status filter in indexed mode (line 593)."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        discoveries = [make_discovery(id="d-1", status="resolved")]
        mock_graph.query = AsyncMock(return_value=discoveries)

        result = await handle_search_knowledge_graph({
            "status": "resolved",
        })

        data = parse_result(result)
        assert data["success"] is True
        assert "status" in data["fields_searched"]

    @pytest.mark.asyncio
    async def test_search_substring_scan_empty(self, patch_common):
        """Substring scan with no matches shows search_hint (line 823)."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        # Remove both search methods to trigger substring scan
        mock_graph_spec = AsyncMock()
        mock_graph_spec.query = AsyncMock(return_value=[])
        del mock_graph_spec.semantic_search
        del mock_graph_spec.full_text_search

        with patch("src.mcp_handlers.knowledge.handlers.get_knowledge_graph", new_callable=AsyncMock, return_value=mock_graph_spec), \
             patch("src.mcp_handlers.knowledge.handlers.record_ms"):
            result = await handle_search_knowledge_graph({
                "query": "nonexistent",
            })

        data = parse_result(result)
        assert data["success"] is True
        assert data["count"] == 0
        if data["search_mode_used"] == "substring_scan":
            assert "search_hint" in data

    @pytest.mark.asyncio
    async def test_search_fts_multi_term_operator_note(self, patch_common):
        """FTS multi-term queries report the operator that ran (#165)."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        disc = make_discovery(id="fts-1", summary="Match found")
        del mock_graph.semantic_search
        mock_graph.full_text_search = AsyncMock(return_value=[disc])

        result = await handle_search_knowledge_graph({
            "query": "first second",
        })

        data = parse_result(result)
        assert data["success"] is True
        if data["search_mode_used"] == "fts" and data["count"] > 0:
            # Default switched from OR to AND in #165 (precision over recall);
            # OR is now reachable via the AND→OR fallback or operator=OR.
            assert data["operator_used"] == "AND"
            assert data["fts_operator_used"] == "AND"
            assert data["fts_fallback_used"] is False

    @pytest.mark.asyncio
    async def test_search_no_details_tip(self, patch_common):
        """Search without include_details shows tip when >3 results (auto-detail for ≤3)."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        # >3 results avoids auto-detail promotion
        discoveries = [make_discovery(id=f"d-{i}") for i in range(5)]
        mock_graph.query = AsyncMock(return_value=discoveries)

        result = await handle_search_knowledge_graph({})

        data = parse_result(result)
        assert data["success"] is True
        if data["count"] > 3:
            assert "_tip" in data


# ============================================================================
# handle_get_knowledge_graph - additional coverage
# ============================================================================

class TestGetKnowledgeGraphAdditional:

    @pytest.mark.asyncio
    async def test_get_limit_reached_hint(self, patch_common, registered_agent):
        """Get with results at limit shows _more_available hint (line 950)."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_get_knowledge_graph

        discoveries = [make_discovery(id=f"d-{i}", agent_id=registered_agent) for i in range(3)]
        mock_graph.get_agent_discoveries = AsyncMock(return_value=discoveries)

        result = await handle_get_knowledge_graph({
            "agent_id": registered_agent,
            "limit": 3,
        })

        data = parse_result(result)
        assert data["success"] is True
        assert "_more_available" in data


# ============================================================================
# handle_leave_note - additional coverage
# ============================================================================

class TestSearchArchivedFiltering:

    @pytest.mark.asyncio
    async def test_search_excludes_archived_by_default(self, patch_common):
        """Archived entries should be excluded from search results by default."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        discoveries = [
            make_discovery(id="d-open", status="open"),
            make_discovery(id="d-archived", status="archived"),
            make_discovery(id="d-resolved", status="resolved"),
        ]

        # Mock query to respect exclude_archived parameter (like real backend)
        async def query_with_filtering(**kwargs):
            if kwargs.get("exclude_archived", False):
                return [d for d in discoveries if d.status != "archived"]
            return discoveries

        mock_graph.query = AsyncMock(side_effect=query_with_filtering)

        result = await handle_search_knowledge_graph({})
        data = parse_result(result)

        assert data["success"] is True
        result_ids = [d["id"] for d in data["discoveries"]]
        assert "d-open" in result_ids
        assert "d-resolved" in result_ids
        assert "d-archived" not in result_ids

    @pytest.mark.asyncio
    async def test_search_includes_archived_when_requested(self, patch_common):
        """Archived entries should be included when include_archived=True."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        discoveries = [
            make_discovery(id="d-open", status="open"),
            make_discovery(id="d-archived", status="archived"),
        ]
        mock_graph.query = AsyncMock(return_value=discoveries)

        result = await handle_search_knowledge_graph({"include_archived": True})
        data = parse_result(result)

        assert data["success"] is True
        result_ids = [d["id"] for d in data["discoveries"]]
        assert "d-open" in result_ids
        assert "d-archived" in result_ids

    @pytest.mark.asyncio
    async def test_search_includes_archived_when_status_filter_set(self, patch_common):
        """When status filter is explicitly set, don't apply archived exclusion."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        discoveries = [
            make_discovery(id="d-archived", status="archived"),
        ]
        mock_graph.query = AsyncMock(return_value=discoveries)

        result = await handle_search_knowledge_graph({"status": "archived"})
        data = parse_result(result)

        assert data["success"] is True
        result_ids = [d["id"] for d in data["discoveries"]]
        assert "d-archived" in result_ids

    @pytest.mark.asyncio
    async def test_search_status_active_alias_maps_to_open(self, patch_common):
        """Legacy status='active' should behave as status='open'."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        open_discovery = make_discovery(id="d-open", status="open")
        mock_graph.query = AsyncMock(return_value=[open_discovery])

        result = await handle_search_knowledge_graph({"status": "active"})
        data = parse_result(result)

        assert data["success"] is True
        assert data["count"] == 1
        assert data["discoveries"][0]["id"] == "d-open"

    @pytest.mark.asyncio
    async def test_search_fts_excludes_archived_by_default(self, patch_common):
        """FTS search should also exclude archived entries by default."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        discoveries = [
            make_discovery(id="d-open", summary="matching text", status="open"),
            make_discovery(id="d-archived", summary="matching text", status="archived"),
        ]
        mock_graph.full_text_search = AsyncMock(return_value=discoveries)
        if hasattr(mock_graph, 'semantic_search'):
            del mock_graph.semantic_search

        result = await handle_search_knowledge_graph({"query": "matching"})
        data = parse_result(result)

        assert data["success"] is True
        # Excluded from the first pass; the page is short, so the archived
        # row returns from the second pass, after the open one and marked.
        assert [d["id"] for d in data["discoveries"]] == ["d-open", "d-archived"]
        assert "retrieval_tier" not in data["discoveries"][0]
        assert data["discoveries"][1]["retrieval_tier"] == "archived_cold_fallback"

        result = await handle_search_knowledge_graph({"query": "matching", "include_archived": False})
        result_ids = [d["id"] for d in parse_result(result)["discoveries"]]
        assert "d-archived" not in result_ids


class TestSearchColdFiltering:
    """Cold storage is opt-in (include_cold), mirroring archived exclusion."""

    @pytest.mark.asyncio
    async def test_search_excludes_cold_by_default(self, patch_common):
        """Cold-storage entries should be excluded from search results by default."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        discoveries = [
            make_discovery(id="d-open", status="open"),
            make_discovery(id="d-cold", status="cold"),
            make_discovery(id="d-resolved", status="resolved"),
        ]

        # Mock query to respect exclude_cold parameter (like real backend)
        async def query_with_filtering(**kwargs):
            rows = discoveries
            if kwargs.get("exclude_cold", False):
                rows = [d for d in rows if d.status != "cold"]
            return rows

        mock_graph.query = AsyncMock(side_effect=query_with_filtering)

        result = await handle_search_knowledge_graph({})
        data = parse_result(result)

        assert data["success"] is True
        result_ids = [d["id"] for d in data["discoveries"]]
        assert "d-open" in result_ids
        assert "d-resolved" in result_ids
        assert "d-cold" not in result_ids

    @pytest.mark.asyncio
    async def test_search_includes_cold_when_requested(self, patch_common):
        """Cold entries should be included when include_cold=True."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        discoveries = [
            make_discovery(id="d-open", status="open"),
            make_discovery(id="d-cold", status="cold"),
        ]
        mock_graph.query = AsyncMock(return_value=discoveries)

        result = await handle_search_knowledge_graph({"include_cold": True})
        data = parse_result(result)

        assert data["success"] is True
        result_ids = [d["id"] for d in data["discoveries"]]
        assert "d-open" in result_ids
        assert "d-cold" in result_ids

    @pytest.mark.asyncio
    async def test_search_includes_cold_when_status_filter_set(self, patch_common):
        """When status='cold' is explicitly set, don't apply cold exclusion."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        discoveries = [
            make_discovery(id="d-cold", status="cold"),
        ]
        mock_graph.query = AsyncMock(return_value=discoveries)

        result = await handle_search_knowledge_graph({"status": "cold"})
        data = parse_result(result)

        assert data["success"] is True
        result_ids = [d["id"] for d in data["discoveries"]]
        assert "d-cold" in result_ids

    @pytest.mark.asyncio
    async def test_search_fts_excludes_cold_by_default(self, patch_common):
        """FTS/post-filter path should also exclude cold entries by default."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        discoveries = [
            make_discovery(id="d-open", summary="matching text", status="open"),
            make_discovery(id="d-cold", summary="matching text", status="cold"),
        ]
        mock_graph.full_text_search = AsyncMock(return_value=discoveries)
        if hasattr(mock_graph, 'semantic_search'):
            del mock_graph.semantic_search

        result = await handle_search_knowledge_graph({"query": "matching"})
        data = parse_result(result)

        assert data["success"] is True
        # Excluded from the first pass; the page is short, so the cold row
        # returns from the second pass, after the open one and marked.
        assert [d["id"] for d in data["discoveries"]] == ["d-open", "d-cold"]
        assert data["discoveries"][1]["retrieval_tier"] == "archived_cold_fallback"

        result = await handle_search_knowledge_graph({"query": "matching", "include_cold": False})
        result_ids = [d["id"] for d in parse_result(result)["discoveries"]]
        assert "d-cold" not in result_ids


class TestStatusMultipliersCold:
    """Cold ranks below archived in the AGE blend's status multipliers."""

    def test_cold_multiplier_present_and_below_archived(self):
        from src.storage.knowledge_graph_age import KnowledgeGraphAGE

        mults = KnowledgeGraphAGE.STATUS_MULTIPLIERS
        assert "cold" in mults, "cold must have an explicit ranking multiplier"
        assert mults["cold"] < mults["archived"], (
            "cold storage should rank below archived when surfaced"
        )


# ============================================================================
# _or_default_query helper
# ============================================================================

class TestOrDefaultQuery:
    """Tests for the FTS OR-default query preprocessor."""

    def test_single_term_unchanged(self):
        """Single terms pass through unchanged."""
        from src.db.mixins.knowledge_graph import _or_default_query
        assert _or_default_query("bug") == "bug"

    def test_multi_term_inserts_or(self):
        """Multiple terms get OR inserted between them."""
        from src.db.mixins.knowledge_graph import _or_default_query
        assert _or_default_query("bug database") == "bug OR database"

    def test_three_terms(self):
        """Three terms all get OR-joined."""
        from src.db.mixins.knowledge_graph import _or_default_query
        assert _or_default_query("bug database search") == "bug OR database OR search"

    def test_existing_or_preserved(self):
        """Explicit OR in query leaves it unchanged."""
        from src.db.mixins.knowledge_graph import _or_default_query
        assert _or_default_query("bug OR database") == "bug OR database"

    def test_existing_and_preserved(self):
        """Explicit AND in query leaves it unchanged."""
        from src.db.mixins.knowledge_graph import _or_default_query
        assert _or_default_query("bug AND database") == "bug AND database"

    def test_quoted_phrase_single_token(self):
        """Quoted phrase is kept as a single token."""
        from src.db.mixins.knowledge_graph import _or_default_query
        assert _or_default_query('"exact phrase"') == '"exact phrase"'

    def test_quoted_phrase_with_unquoted(self):
        """Mixed quoted + unquoted terms get OR between them."""
        from src.db.mixins.knowledge_graph import _or_default_query
        assert _or_default_query('"exact phrase" bug') == '"exact phrase" OR bug'

    def test_negation_preserved(self):
        """Negation prefix is preserved."""
        from src.db.mixins.knowledge_graph import _or_default_query
        assert _or_default_query("-bug database") == "-bug OR database"

    def test_empty_string(self):
        """Empty string returns empty string."""
        from src.db.mixins.knowledge_graph import _or_default_query
        assert _or_default_query("") == ""

    def test_whitespace_only(self):
        """Whitespace-only input returns empty."""
        from src.db.mixins.knowledge_graph import _or_default_query
        result = _or_default_query("   ")
        assert result == "   "  # No tokens found, returned as-is


# ============================================================================
# Supersede handler
# ============================================================================


# ============================================================================
# Issue #165 — search_mode + routing-reason + AND default + scope + provenance
# ============================================================================


class TestIssue165SearchMode:
    """Forced search modes error honestly when the backend can't deliver."""

    @pytest.mark.asyncio
    async def test_auto_falls_back_with_reason_when_backend_lacks_semantic(self, patch_common):
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        # Backend has FTS only — no semantic_search method on the instance.
        del mock_graph.semantic_search
        mock_graph.full_text_search = AsyncMock(
            return_value=[make_discovery(id="f1", summary="Match")]
        )

        result = await handle_search_knowledge_graph({"query": "anything goes here"})
        data = parse_result(result)

        assert data["success"] is True
        assert data["search_mode_used"] == "fts"
        assert data["search_mode_requested"] == "auto"
        assert "semantic_skipped_reason" in data
        assert "no semantic_search" in data["semantic_skipped_reason"]

    @pytest.mark.asyncio
    async def test_forced_semantic_errors_when_backend_lacks_it(self, patch_common):
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        del mock_graph.semantic_search
        mock_graph.full_text_search = AsyncMock(return_value=[])

        result = await handle_search_knowledge_graph({
            "query": "doesnt matter",
            "search_mode": "semantic",
        })
        data = parse_result(result)
        assert data["success"] is False
        assert "semantic_search" in data["error"]

    @pytest.mark.asyncio
    async def test_forced_hybrid_errors_when_backend_partial(self, patch_common):
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        del mock_graph.semantic_search  # only FTS available

        result = await handle_search_knowledge_graph({
            "query": "test",
            "search_mode": "hybrid",
        })
        data = parse_result(result)
        assert data["success"] is False
        assert "hybrid" in data["error"]

    @pytest.mark.asyncio
    async def test_invalid_search_mode_rejected(self, patch_common):
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph
        result = await handle_search_knowledge_graph({
            "query": "test",
            "search_mode": "wat",
        })
        data = parse_result(result)
        assert data["success"] is False
        assert "Invalid search_mode" in data["error"]


class TestIssue165FtsOperator:
    """AND default with OR fallback on zero hits — surfaced in response."""

    @pytest.mark.asyncio
    async def test_and_default_records_operator_in_response(self, patch_common):
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        del mock_graph.semantic_search
        # AND returns one match — no fallback fires.
        mock_graph.full_text_search = AsyncMock(
            return_value=[make_discovery(id="f1", summary="Hit")]
        )

        result = await handle_search_knowledge_graph({"query": "two terms"})
        data = parse_result(result)
        assert data["success"] is True
        assert data["fts_operator_used"] == "AND"
        assert data["fts_fallback_used"] is False
        # Backend was called with operator=AND
        first_call = mock_graph.full_text_search.await_args_list[0]
        assert first_call.kwargs.get("operator") == "AND"

    @pytest.mark.asyncio
    async def test_and_then_or_fallback_on_zero(self, patch_common):
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        del mock_graph.semantic_search

        call_count = {"n": 0}

        async def fts(query, limit=20, operator="AND", **kwargs):
            call_count["n"] += 1
            # First call (AND): empty. Second call (OR): one hit.
            if operator == "AND":
                return []
            return [make_discovery(id="r1", summary="Recovered")]

        mock_graph.full_text_search = AsyncMock(side_effect=fts)

        # Explicit opt-out of the archived/cold second pass, which would
        # otherwise re-query on this short page; this test is about the first.
        result = await handle_search_knowledge_graph({"query": "two terms", "include_archived": False, "include_cold": False})
        data = parse_result(result)
        assert data["success"] is True
        assert data["count"] == 1
        assert data["fts_operator_used"] == "OR"
        assert data["fts_fallback_used"] is True
        assert call_count["n"] == 2

    @pytest.mark.asyncio
    async def test_explicit_or_skips_fallback(self, patch_common):
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        del mock_graph.semantic_search

        async def fts(query, limit=20, operator="AND", **kwargs):
            assert operator == "OR"  # caller forced it
            return [make_discovery(id="o1")]

        mock_graph.full_text_search = AsyncMock(side_effect=fts)

        result = await handle_search_knowledge_graph({
            "query": "two terms",
            "operator": "OR",
        })
        data = parse_result(result)
        assert data["success"] is True
        assert data["fts_operator_used"] == "OR"
        assert data["fts_fallback_used"] is False

    @pytest.mark.asyncio
    async def test_invalid_operator_rejected(self, patch_common):
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph
        result = await handle_search_knowledge_graph({
            "query": "x y",
            "operator": "XOR",
        })
        data = parse_result(result)
        assert data["success"] is False
        assert "Invalid operator" in data["error"]


class TestKgSearchComplexityCeiling:
    """Broad auto queries stay inside the MCP tool budget."""

    @pytest.mark.asyncio
    async def test_auto_hybrid_skips_long_query_unless_forced(self, patch_common, monkeypatch):
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        monkeypatch.setenv("UNITARES_ENABLE_HYBRID", "1")
        disc = make_discovery(id="sem-1", summary="Semantic match")
        mock_graph.semantic_search = AsyncMock(return_value=[(disc, 0.82)])
        mock_graph.full_text_search = AsyncMock(return_value=[disc])

        # 13 terms — above the (decoupled) hybrid cap of 12, so auto still
        # skips RRF fusion for truly pathological term dumps.
        # Explicit opt-out of the archived/cold second pass, which would
        # otherwise re-query on this short page; this test is about the first.
        result = await handle_search_knowledge_graph({
            "query": "a b c d e f g h i j k l m",
            "include_archived": False, "include_cold": False,
        })
        data = parse_result(result)

        assert data["success"] is True
        assert data["search_mode_used"] == "semantic"
        assert "hybrid_skipped_reason" in data
        assert "limit 12" in data["hybrid_skipped_reason"]
        mock_graph.semantic_search.assert_awaited_once()
        mock_graph.full_text_search.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_auto_hybrid_runs_for_normal_multiterm_query(self, patch_common, monkeypatch):
        """Dogfood 2026-06-13 P2.8: a 10-term conceptual query is normal for
        agents and must get RRF fusion, not silently degrade to pure-semantic.
        The hybrid cap is decoupled from the (lower) OR-recall cap."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        monkeypatch.setenv("UNITARES_ENABLE_HYBRID", "1")
        disc = make_discovery(id="sem-1", summary="Semantic match")
        mock_graph.semantic_search = AsyncMock(return_value=[(disc, 0.82)])
        mock_graph.full_text_search = AsyncMock(return_value=[disc])

        # 10 terms — above the old shared cap of 4, below the new hybrid cap.
        result = await handle_search_knowledge_graph({
            "query": "alpha beta gamma delta epsilon zeta eta theta iota kappa",
        })
        data = parse_result(result)

        assert data["success"] is True
        assert data["search_mode_used"] == "hybrid_rrf"
        assert "hybrid_skipped_reason" not in data
        # Hybrid fuses semantic + an AND FTS query.
        mock_graph.semantic_search.assert_awaited()
        mock_graph.full_text_search.assert_awaited()
        assert mock_graph.full_text_search.await_args.kwargs["operator"] == "AND"

    @pytest.mark.asyncio
    async def test_term_dump_still_skips_automatic_or_fallback(self, patch_common):
        """The OR-recall cap still bounds a pathological term-dump.

        Cap raised 4→24 (2026-06-20) so ordinary natural-language questions get
        OR recall, but a 25-term dump still skips the automatic OR fallback so a
        pasted paragraph can't OR against the whole corpus. Pass operator='OR'
        explicitly to override.
        """
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        del mock_graph.semantic_search
        mock_graph.full_text_search = AsyncMock(return_value=[])

        # 25 terms — above the new OR-recall cap of 24.
        # Explicit opt-out of the archived/cold second pass, which would
        # otherwise re-query on this short page; this test is about the first.
        result = await handle_search_knowledge_graph({
            "query": " ".join(f"term{i}" for i in range(25)),
            "include_archived": False, "include_cold": False,
        })
        data = parse_result(result)

        assert data["success"] is True
        assert data["search_mode_used"] == "fts"
        assert data["fts_operator_used"] == "AND"
        assert data["fts_fallback_used"] is False
        assert "fts_fallback_skipped_reason" in data
        assert mock_graph.full_text_search.await_count == 1
        assert mock_graph.full_text_search.await_args.kwargs["operator"] == "AND"


class TestIssue165ListScope:
    """list response declares its scope and accepts epoch_scope/including_cold."""

    @pytest.mark.asyncio
    async def test_list_passes_scope_params_through(self, patch_common):
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_list_knowledge_graph

        captured: Dict[str, Any] = {}

        async def get_stats(**kw):
            captured.update(kw)
            return {
                "total_discoveries": 7,
                "total_agents": 1,
                "scope": {
                    "kind": "raw_status_aggregate",
                    "epoch_scope": kw.get("epoch_scope"),
                    "including_cold": kw.get("including_cold"),
                },
            }

        mock_graph.get_stats = AsyncMock(side_effect=get_stats)

        result = await handle_list_knowledge_graph({
            "epoch_scope": "all",
            "including_cold": True,
        })
        data = parse_result(result)
        assert data["success"] is True
        assert captured == {"epoch_scope": "all", "including_cold": True}
        assert data["stats"]["scope"]["epoch_scope"] == "all"
        assert data["stats"]["scope"]["including_cold"] is True

    @pytest.mark.asyncio
    async def test_list_rejects_invalid_epoch_scope(self, patch_common):
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_list_knowledge_graph
        result = await handle_list_knowledge_graph({"epoch_scope": "nope"})
        data = parse_result(result)
        assert data["success"] is False
        assert "Invalid epoch_scope" in data["error"]

    @pytest.mark.asyncio
    async def test_list_falls_back_for_old_backend(self, patch_common):
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_list_knowledge_graph

        # Older backend signature (no scope kwargs) → TypeError → handler
        # retries without kwargs and annotates the response.
        async def old_get_stats(**kw):
            if kw:
                raise TypeError("get_stats() got unexpected kw")
            return {"total_discoveries": 1, "total_agents": 1}

        mock_graph.get_stats = AsyncMock(side_effect=old_get_stats)
        result = await handle_list_knowledge_graph({"epoch_scope": "current"})
        data = parse_result(result)
        assert data["success"] is True
        assert data["stats"]["scope"]["epoch_scope"] == "unknown"


class TestIssue165Provenance:
    """Implicit and explicit writes are distinguishable via provenance.source."""

    def test_explicit_source_classifier(self):
        from src.knowledge_graph import is_explicit_source, tag_provenance_source
        assert is_explicit_source(tag_provenance_source(None, "explicit_store"))
        assert is_explicit_source(tag_provenance_source(None, "explicit_answer"))
        assert is_explicit_source(tag_provenance_source(None, "explicit_leave_note"))
        # Implicit / unknown / legacy
        assert not is_explicit_source(tag_provenance_source(None, "self_recovery_quick_resume"))
        assert not is_explicit_source(tag_provenance_source(None, "operator_resume"))
        assert not is_explicit_source(None)
        assert not is_explicit_source({})
        assert not is_explicit_source({"source": "rando"})

    def test_tag_does_not_clobber_existing_keys(self):
        from src.knowledge_graph import tag_provenance_source
        existing = {"system_version": "v2.13.0", "captured_at": "2026-04-25"}
        out = tag_provenance_source(existing, "explicit_store")
        assert out["source"] == "explicit_store"
        assert out["system_version"] == "v2.13.0"
        assert out["captured_at"] == "2026-04-25"
        # Existing source must not be overwritten
        with_existing_source = {"source": "preserved"}
        out2 = tag_provenance_source(with_existing_source, "explicit_store")
        assert out2["source"] == "preserved"

    @pytest.mark.asyncio
    async def test_store_discovery_internal_requires_source(self, patch_common):
        from src.mcp_handlers.knowledge.handlers import store_discovery_internal
        with pytest.raises(TypeError):
            await store_discovery_internal(  # type: ignore[call-arg]
                agent_id="a", summary="s",
            )

    @pytest.mark.asyncio
    async def test_store_discovery_internal_tags_provenance(self, patch_common):
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import store_discovery_internal
        await store_discovery_internal(
            agent_id="a-1", summary="recovery", source="self_recovery_quick_resume",
        )
        mock_graph.add_discovery.assert_awaited()
        node = mock_graph.add_discovery.await_args.args[0]
        assert node.provenance["source"] == "self_recovery_quick_resume"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("provided", "canonical"),
        [("info", "low"), ("warning", "medium")],
    )
    async def test_store_discovery_internal_normalizes_severity_aliases(
        self, patch_common, provided, canonical,
    ):
        """Implicit writers cannot bypass the canonical KG severity contract."""
        _mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import store_discovery_internal

        await store_discovery_internal(
            agent_id="a-1",
            summary="recovery",
            source="self_recovery_reflection",
            severity=provided,
        )

        node = mock_graph.add_discovery.await_args.args[0]
        assert node.severity == canonical

    @pytest.mark.asyncio
    async def test_store_discovery_internal_rejects_unknown_severity(self, patch_common):
        _mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import store_discovery_internal

        with pytest.raises(ValueError, match="Invalid internal discovery severity"):
            await store_discovery_internal(
                agent_id="a-1",
                summary="recovery",
                source="self_recovery_reflection",
                severity="mystery",
            )

        mock_graph.add_discovery.assert_not_awaited()


class TestSearchLimitValidation:
    """knowledge(action='search') non-positive limits — same defect class as
    dialectic #1733: limit=0 silently became the default via a falsy `or`,
    and a negative limit reached PostgreSQL as a malformed LIMIT, surfacing
    as a generic failure. Both must be rejected up front; there is no
    substitute number that answers what the caller asked."""

    @pytest.mark.asyncio
    async def test_limit_zero_is_rejected_not_defaulted(self, patch_common):
        _mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        result = await handle_search_knowledge_graph({"query": "coherence", "limit": 0})

        data = parse_result(result)
        assert data["success"] is False
        assert "at least 1" in data["error"]
        mock_graph.query.assert_not_awaited()
        mock_graph.full_text_search.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_negative_limit_is_rejected(self, patch_common):
        _mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        result = await handle_search_knowledge_graph({"query": "coherence", "limit": -1})

        data = parse_result(result)
        assert data["success"] is False
        assert "at least 1" in data["error"]
        mock_graph.full_text_search.assert_not_awaited()

    def test_absent_limit_takes_config_default(self):
        from config.governance_config import config
        from src.mcp_handlers.knowledge.handlers import _parse_knowledge_search_request

        request = _parse_knowledge_search_request({"query": "coherence"})
        assert request.limit == config.KNOWLEDGE_QUERY_DEFAULT_LIMIT

    def test_over_asking_clamps_to_the_advertised_max(self):
        """The _more_available hint has said "max 100" since it shipped; the
        parse now enforces it — and records what was asked, because a silent
        clamp is indistinguishable from "that was everything"."""
        from src.mcp_handlers.knowledge.handlers import _parse_knowledge_search_request

        request = _parse_knowledge_search_request({"query": "coherence", "limit": 250})
        assert request.limit == 100
        assert request.limit_clamped_from == 250

    def test_valid_limit_passes_through(self):
        from src.mcp_handlers.knowledge.handlers import _parse_knowledge_search_request

        request = _parse_knowledge_search_request({"query": "coherence", "limit": 5})
        assert request.limit == 5
        assert request.limit_clamped_from is None

    @pytest.mark.asyncio
    async def test_clamp_is_disclosed_in_the_response(self, patch_common):
        """A clamped caller sees limit_clamped_from, so truncation is
        distinguishable from a genuinely small result set."""
        _mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        mock_graph.full_text_search = AsyncMock(return_value=[])
        if hasattr(mock_graph, "semantic_search"):
            del mock_graph.semantic_search

        result = await handle_search_knowledge_graph({"query": "coherence", "limit": 250})

        data = parse_result(result)
        assert data["success"] is True
        assert data["limit_clamped_from"] == 250

    @pytest.mark.asyncio
    async def test_unparseable_string_limit_is_rejected_not_substituted(self, patch_common):
        """The legacy schema used to swallow limit="all" into 10 before the
        handler could reject it; the schema now passes it through and
        parse_limit answers with the accepted range."""
        _mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        result = await handle_search_knowledge_graph({"query": "coherence", "limit": "all"})

        data = parse_result(result)
        assert data["success"] is False
        assert "must be an integer" in data["error"]
        mock_graph.full_text_search.assert_not_awaited()


class TestClosureStandardInDigest:
    """closure_class reaches the lean digest; closed rows with no class say
    closure_standard='undeclared'. No reopen, no tag, no invented class."""

    @pytest.mark.asyncio
    async def test_closed_rows_show_class_or_undeclared_within_budget(self, patch_common):
        mock_mcp_server, mock_graph = patch_common
        rows = [
            _live_row(0, status="closed"),
            _live_row(1, status="resolved"),
            _live_row(2, status="closed"),
        ]
        rows[2].closure_class = "fix_verified"

        env = await _friendly_search(mock_graph, rows)

        digests = {d["discovery_id"]: d for d in env["memory_suggestions"]}
        assert len(digests) == 3
        for row in rows[:2]:
            assert digests[row.id]["closure_standard"] == "undeclared"
            assert "closure_class" not in digests[row.id]
        assert digests[rows[2].id]["closure_class"] == "fix_verified"
        assert "closure_standard" not in digests[rows[2].id]
        assert all("recurred" not in json.dumps(d) for d in digests.values())
        assert _wire_bytes(env) <= 3_000
        _assert_attribution_whole(env, rows)

    @pytest.mark.asyncio
    async def test_wont_fix_and_superseded_classless_rows_undeclared(self, patch_common):
        mock_mcp_server, mock_graph = patch_common
        rows = [
            _live_row(0, status="wont_fix"),
            _live_row(1, status="superseded"),
            _live_row(2, status="wont_fix"),
        ]
        rows[2].closure_class = "fix_verified"
        mock_graph.get_superseded_by = AsyncMock(return_value={})
        env = await _friendly_search(mock_graph, rows)
        digests = {d["discovery_id"]: d for d in env["memory_suggestions"]}
        for row in rows[:2]:
            assert digests[row.id]["closure_standard"] == "undeclared"
            assert "closure_class" not in digests[row.id]
        assert digests[rows[2].id]["closure_class"] == "fix_verified"
        assert "closure_standard" not in digests[rows[2].id]
        # open rows show neither field: test_open_row_carries_no_closure_fields

    @pytest.mark.asyncio
    async def test_open_row_carries_no_closure_fields(self, patch_common):
        mock_mcp_server, mock_graph = patch_common
        rows = [_live_row(0), _live_row(1), _live_row(2)]
        env = await _friendly_search(mock_graph, rows)
        for d in env["memory_suggestions"]:
            assert "closure_standard" not in d and "closure_class" not in d


class TestHybridOrFallbackAndDetailsHint:
    """Hybrid search retries FTS with damped OR when AND returns 0 hits, and
    paginated details responses advertise the `length` parameter."""

    @pytest.mark.asyncio
    async def test_hybrid_and_miss_retries_weighted_or_and_clears_low_confidence(self, patch_common):
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        sem_only = make_discovery(id="sem-1", summary="tangential neighbor")
        both_hit = make_discovery(id="both-1", summary="Vigil auth error update fix")
        fts_only = make_discovery(id="fts-1", summary="Vigil note")

        async def fts_side_effect(query, limit=50, operator="AND", **kwargs):
            if operator == "AND":
                return []
            assert operator == "OR"
            return [fts_only, both_hit]

        mock_graph.semantic_search = AsyncMock(return_value=[(sem_only, 0.72), (both_hit, 0.70)])
        mock_graph.full_text_search = AsyncMock(side_effect=fts_side_effect)

        result = await handle_search_knowledge_graph({
            "query": "Vigil auth_error knowledge update supersede",
            "search_mode": "hybrid",
            "include_archived": False,
            "include_cold": False,
        })
        data = parse_result(result)
        assert data["success"] is True
        assert data["operator_used"] == "OR"
        assert data["fts_fallback_used"] is True
        assert data.get("low_confidence") is not True
        # both_hit appears in both semantic (1.0/62) and damped OR (0.5/62) so it leads;
        # sem_only (1.0/61) outranks fts_only (0.5/61) because OR fallback is damped.
        ids = [d["id"] for d in data["discoveries"]]
        assert ids == ["both-1", "sem-1", "fts-1"]

    @pytest.mark.asyncio
    async def test_hybrid_explicit_and_does_not_retry_or(self, patch_common):
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        sem_only = make_discovery(id="sem-1", summary="semantic hit")
        mock_graph.semantic_search = AsyncMock(return_value=[(sem_only, 0.70)])
        mock_graph.full_text_search = AsyncMock(return_value=[])

        result = await handle_search_knowledge_graph({
            "query": "Vigil auth_error knowledge update",
            "search_mode": "hybrid",
            "operator": "AND",
            "include_archived": False,
            "include_cold": False,
        })
        data = parse_result(result)
        assert data["success"] is True
        assert data["operator_used"] == "AND"
        assert data.get("fts_fallback_used") is not True
        assert mock_graph.full_text_search.await_count == 1

    @pytest.mark.asyncio
    async def test_details_pagination_includes_length_hint_when_has_more(self, patch_common):
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_get_discovery_details

        long_disc = make_discovery(id="long-1", summary="long entry", details="x" * 5000)
        mock_graph.get_discovery = AsyncMock(return_value=long_disc)

        res = parse_result(await handle_get_discovery_details({"discovery_id": "long-1"}))
        assert res["pagination"]["has_more"] is True
        assert "length=" in res["pagination"]["hint"]
        assert "offset=2000" in res["pagination"]["hint"]

        res_full = parse_result(await handle_get_discovery_details({"discovery_id": "long-1", "length": 6000}))
        assert "pagination" not in res_full


class TestVisibilityAndMetadataFilterPushdown:
    """Visibility and metadata predicates ride in SQL filters across hybrid,
    semantic, FTS, and semantic->FTS fallback paths so archived/cold rows do
    not crowd candidate pools or block damped-OR fallback."""

    @pytest.mark.asyncio
    async def test_hybrid_pushes_default_visibility_filters_to_both_arms(self, patch_common):
        _mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        hit = make_discovery(id="open-1", summary="active finding")
        mock_graph.semantic_search = AsyncMock(return_value=[(hit, 0.8)])
        mock_graph.full_text_search = AsyncMock(return_value=[hit])

        result = await handle_search_knowledge_graph({
            "query": "active finding",
            "search_mode": "hybrid",
            "include_archived": False,
            "include_cold": False,
        })
        data = parse_result(result)
        assert data["success"] is True
        expected = {"exclude_archived": True, "exclude_cold": True}
        assert mock_graph.semantic_search.await_args.kwargs["filters"] == expected
        assert mock_graph.full_text_search.await_args.kwargs["filters"] == expected

    @pytest.mark.asyncio
    async def test_hybrid_hidden_and_match_does_not_block_damped_or_fallback(self, patch_common):
        """Regression: when FTS AND only matches hidden (cold/archived) rows,
        hybrid search must still trigger damped-OR fallback and clear low_confidence."""
        _mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        hidden_cold = make_discovery(id="cold-1", status="cold", summary="old cold row")
        active_hit = make_discovery(id="open-1", status="open", summary="TFT display triage runbook")
        sem_neighbor = make_discovery(id="open-2", status="open", summary="Hardware sensor calibration note")

        async def fts_side_effect(query, limit=50, operator="AND", **kwargs):
            # Simulate a backend/stub ignoring filters and returning only a cold row on AND.
            if operator == "AND":
                return [hidden_cold]
            assert operator == "OR"
            assert kwargs.get("filters") == {"exclude_archived": True, "exclude_cold": True}
            return [active_hit]

        mock_graph.semantic_search = AsyncMock(return_value=[(sem_neighbor, 0.7), (active_hit, 0.68)])
        mock_graph.full_text_search = AsyncMock(side_effect=fts_side_effect)

        result = await handle_search_knowledge_graph({
            "query": "embedded controller spi display triage",
            "search_mode": "hybrid",
            "include_archived": False,
            "include_cold": False,
        })
        data = parse_result(result)
        assert data["success"] is True
        assert data["operator_used"] == "OR"
        assert data["fts_fallback_used"] is True
        assert data.get("low_confidence") is not True
        ids = [d["id"] for d in data["discoveries"]]
        assert "cold-1" not in ids
        assert ids[0] == "open-1"

    @pytest.mark.asyncio
    async def test_hybrid_pushes_explicit_metadata_and_status_filters(self, patch_common):
        _mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        hit = make_discovery(
            id="arch-1",
            agent_id="agent-x",
            type="bug_found",
            severity="high",
            status="archived",
            summary="archived high bug",
        )
        mock_graph.semantic_search = AsyncMock(return_value=[(hit, 0.85)])
        mock_graph.full_text_search = AsyncMock(return_value=[hit])

        result = await handle_search_knowledge_graph({
            "query": "archived bug",
            "search_mode": "hybrid",
            "agent_id_filter": "agent-x",
            "discovery_type": "bug_found",
            "severity": "high",
            "status": "archived",
        })
        data = parse_result(result)
        assert data["success"] is True
        expected = {
            "agent_id": "agent-x",
            "type": "bug_found",
            "severity": "high",
            "status": "archived",
        }
        assert mock_graph.semantic_search.await_args.kwargs["filters"] == expected
        assert mock_graph.full_text_search.await_args.kwargs["filters"] == expected

    @pytest.mark.asyncio
    async def test_unfiltered_include_all_omits_filters_kwarg(self, patch_common):
        _mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        hit = make_discovery(id="open-1", summary="any status")
        mock_graph.semantic_search = AsyncMock(return_value=[(hit, 0.8)])
        mock_graph.full_text_search = AsyncMock(return_value=[hit])

        result = await handle_search_knowledge_graph({
            "query": "any status",
            "search_mode": "hybrid",
            "include_archived": True,
            "include_cold": True,
        })
        data = parse_result(result)
        assert data["success"] is True
        assert "filters" not in mock_graph.semantic_search.await_args.kwargs
        assert "filters" not in mock_graph.full_text_search.await_args.kwargs

    @pytest.mark.asyncio
    async def test_archived_cold_second_pass_widens_pushed_filters(self, patch_common):
        _mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        del mock_graph.semantic_search
        seen_filters = []
        cold_hit = make_discovery(id="cold-1", status="cold", summary="dormant note")

        async def fts_side_effect(query, limit=50, operator="AND", **kwargs):
            seen_filters.append(kwargs.get("filters"))
            if kwargs.get("filters", {}).get("exclude_cold"):
                return []
            return [cold_hit]

        mock_graph.full_text_search = AsyncMock(side_effect=fts_side_effect)

        result = await handle_search_knowledge_graph({"query": "dormant"})
        data = parse_result(result)
        assert data["success"] is True
        assert [d["id"] for d in data["discoveries"]] == ["cold-1"]
        assert seen_filters == [{"exclude_archived": True, "exclude_cold": True}, None]

    @pytest.mark.asyncio
    async def test_semantic_mode_pushes_filters(self, patch_common):
        _mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        hit = make_discovery(id="open-1", type="insight", severity="high", summary="semantic match")
        mock_graph.semantic_search = AsyncMock(return_value=[(hit, 0.82)])

        result = await handle_search_knowledge_graph({
            "query": "semantic match",
            "search_mode": "semantic",
            "discovery_type": "insight",
            "severity": "high",
            "include_archived": False,
            "include_cold": False,
        })
        data = parse_result(result)
        assert data["success"] is True
        assert mock_graph.semantic_search.await_args.kwargs["filters"] == {
            "type": "insight",
            "severity": "high",
            "exclude_archived": True,
            "exclude_cold": True,
        }

    @pytest.mark.asyncio
    async def test_semantic_fts_fallback_pushes_filters_and_retries_or_past_hidden_row(self, patch_common):
        _mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        hidden_cold = make_discovery(id="cold-1", status="cold", summary="old cold row")
        active_hit = make_discovery(id="open-1", status="open", summary="active fallback hit")

        async def fts_side_effect(query, limit=50, operator="AND", **kwargs):
            assert kwargs.get("filters") == {"exclude_archived": True, "exclude_cold": True}
            return [hidden_cold] if operator == "AND" else [active_hit]

        mock_graph.semantic_search = AsyncMock(return_value=[])
        mock_graph.full_text_search = AsyncMock(side_effect=fts_side_effect)

        result = await handle_search_knowledge_graph({
            "query": "embedded controller triage",
            "search_mode": "semantic",
            "include_archived": False,
            "include_cold": False,
        })
        data = parse_result(result)
        assert data["success"] is True
        assert data["search_mode_used"] == "semantic_fallback_fts"
        assert data["fts_operator_used"] == "OR"
        assert data["fts_fallback_used"] is True
        assert [d["id"] for d in data["discoveries"]] == ["open-1"]

    @pytest.mark.asyncio
    async def test_newest_first_full_excluded_page_keeps_and_for_continuation(self, patch_common):
        """Regression (PR #3395 review): under sort_by='created_at', a full
        first page of AND matches from excluded writers must NOT downgrade to
        OR while exact AND matches exist on older pages."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        del mock_graph.semantic_search
        mock_mcp_server.agent_metadata = {
            "noisy-agent": MagicMock(label="NoisyBot", display_name="NoisyBot"),
            "good-agent": MagicMock(label="GoodAgent", display_name="GoodAgent"),
        }
        excluded_page = []
        for i in range(25):
            node = make_discovery(
                id=f"excluded-{i:02d}",
                agent_id="noisy-agent",
                summary="exact terms match",
            )
            node.timestamp = f"2026-11-25T10:{59 - i:02d}:00+00:00"
            excluded_page.append(node)
        visible_older = make_discovery(
            id="good-older",
            agent_id="good-agent",
            summary="exact terms match",
        )
        visible_older.timestamp = "2026-11-24T10:00:00+00:00"
        seen_operators = []

        async def fts_side_effect(query, limit=25, operator="AND", **kwargs):
            seen_operators.append(operator)
            assert operator == "AND"
            if kwargs.get("before") is None:
                return excluded_page[:limit]
            return [visible_older]

        mock_graph.full_text_search = AsyncMock(side_effect=fts_side_effect)

        result = await handle_search_knowledge_graph({
            "query": "exact terms",
            "sort_by": "created_at",
            "limit": 5,
            "exclude_agent_labels": ["NoisyBot"],
            "include_archived": False,
            "include_cold": False,
        })
        data = parse_result(result)
        assert data["success"] is True
        assert data["operator_used"] == "AND"
        assert data.get("fts_fallback_used") is not True
        assert seen_operators == ["AND", "AND"]
        assert [d["id"] for d in data["discoveries"]] == ["good-older"]
