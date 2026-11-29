"""Unit tests for check-in KG recall resilience, 13-tool discovery details readback,
and KnowledgeGraphLifecycle mechanical cleanup policies + pagination.
"""

from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, List, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.knowledge_graph import DiscoveryNode
from src.knowledge_graph_lifecycle import (
    EPHEMERAL_TYPES,
    PERMANENT_TAGS,
    KnowledgeGraphLifecycle,
)
from src.mcp_handlers.introspection.tool_introspection import handle_describe_tool
from src.mcp_handlers.knowledge.handlers import (
    handle_get_discovery_details,
    handle_search_knowledge_graph,
)
from src.mcp_handlers.middleware.envelope_helpers import _is_routine_proceed
from src.mcp_handlers.middleware.envelope_step import build_experience_envelope
from src.mcp_handlers.response_formatter import format_response
from src.mcp_handlers.updates import enrichment_helpers
from src.mcp_handlers.updates.enrichment_helpers import _search_kg_by_checkin_text
from src.tool_modes import PROGRESSIVE_MODE_TOOLS


def _checkin_ctx(response_text: str = "Investigating coherence gate soak recovery path"):
    return SimpleNamespace(
        response_text=response_text,
        response_data={},
    )


def _sync_source(**extra) -> dict[str, Any]:
    base: dict[str, Any] = {
        "success": True,
        "status": "healthy",
        "health_status": "healthy",
        "decision": {
            "action": "proceed",
            "sub_action": "approve",
            "reason": "Low risk (24.0%) - healthy operating range",
            "margin": "comfortable",
            "nearest_edge": None,
            "unmeasurable_edges": ["coherence"],
            "margin_scope": "measured_edges_only",
        },
        "metrics": {
            "E": 0.72,
            "I": 0.79,
            "S": 0.21,
            "V": -0.02,
            "coherence": 0.48,
            "coherence_source": "legacy_tanh_v",
            "coherence_role": "ode_control_feedback",
            "risk_score": 0.24,
            "verdict": "safe",
            "health_status": "healthy",
        },
    }
    base.update(extra)
    return base


# ============================================================================
# Task 1: Check-in KG recall timeout, degraded 2-tuple, FTS fallback & envelope
# ============================================================================


class TestCheckinRecallResilience:
    def test_default_timeouts_give_semantic_and_fts_bounded_headroom(self):
        assert enrichment_helpers._KG_SEARCH_TIMEOUT >= 1.0
        assert 0.1 <= enrichment_helpers._KG_FTS_FALLBACK_TIMEOUT <= 1.0

    @pytest.mark.asyncio
    async def test_degraded_semantic_tuple_falls_back_to_fts_without_marking_degraded(self):
        fts_node = DiscoveryNode(
            id="disc-fts-1",
            agent_id="agent-writer",
            type="insight",
            summary="Coherence gate soak recovery pattern",
        )
        # Normalized PostgreSQL ts_rank_cd(..., 32) = rank / (rank + 1) score
        fts_node.relevance = 0.24

        fts_noise = DiscoveryNode(
            id="disc-fts-noise",
            agent_id="agent-writer",
            type="note",
            summary="Sub-floor lexical noise",
        )
        fts_noise.relevance = 0.04

        graph = MagicMock()
        graph.semantic_search = AsyncMock(
            return_value=([], {"error": "embeddings_unavailable", "message": "model offline"})
        )
        graph.full_text_search = AsyncMock(return_value=[fts_node, fts_noise])

        ctx = _checkin_ctx()
        with patch("src.knowledge_graph.get_knowledge_graph", AsyncMock(return_value=graph)):
            results = await _search_kg_by_checkin_text(ctx)

        assert [r["discovery_id"] for r in results] == ["disc-fts-1"]
        assert results[0]["relevance"] == pytest.approx(0.24)
        assert "knowledge_surfacing_degraded" not in ctx.response_data

    @pytest.mark.asyncio
    async def test_semantic_timeout_plus_fts_hit_recovers_without_degraded_flag(self, monkeypatch):
        monkeypatch.setattr(enrichment_helpers, "_KG_SEARCH_TIMEOUT", 0.05)
        monkeypatch.setattr(enrichment_helpers, "_KG_FTS_FALLBACK_TIMEOUT", 0.2)

        async def _slow_semantic(*args, **kwargs):
            await asyncio.sleep(2.0)
            return []

        # DiscoveryNode without `.relevance` set (id-only hydration / stub)
        fts_node = DiscoveryNode(
            id="disc-fts-stub",
            agent_id="agent-writer",
            type="bug_fix",
            summary="Recovered via FTS when semantic timed out",
        )

        graph = MagicMock()
        graph.semantic_search = _slow_semantic
        graph.full_text_search = AsyncMock(return_value=[fts_node])

        ctx = _checkin_ctx()
        with patch("src.knowledge_graph.get_knowledge_graph", AsyncMock(return_value=graph)):
            results = await _search_kg_by_checkin_text(ctx)

        assert [r["discovery_id"] for r in results] == ["disc-fts-stub"]
        assert "knowledge_surfacing_degraded" not in ctx.response_data

    @pytest.mark.asyncio
    async def test_degraded_semantic_and_empty_fts_marks_surfacing_degraded(self):
        graph = MagicMock()
        graph.semantic_search = AsyncMock(
            return_value=([], {"error": "embeddings_failed", "message": "timeout"})
        )
        graph.full_text_search = AsyncMock(return_value=[])

        ctx = _checkin_ctx()
        with patch("src.knowledge_graph.get_knowledge_graph", AsyncMock(return_value=graph)):
            results = await _search_kg_by_checkin_text(ctx)

        assert results == []
        assert ctx.response_data.get("knowledge_surfacing_degraded") is True

    @pytest.mark.asyncio
    async def test_clean_zero_matches_on_semantic_and_fts_leaves_degraded_absent(self):
        graph = MagicMock()
        graph.semantic_search = AsyncMock(return_value=[])
        graph.full_text_search = AsyncMock(return_value=[])

        ctx = _checkin_ctx()
        with patch("src.knowledge_graph.get_knowledge_graph", AsyncMock(return_value=graph)):
            results = await _search_kg_by_checkin_text(ctx)

        assert results == []
        assert "knowledge_surfacing_degraded" not in ctx.response_data


class TestSyncStateRecallEnvelope:
    def test_explicit_memory_opt_in_emits_empty_list_when_zero_matches(self):
        formatted = format_response(deepcopy(_sync_source()), {"response_mode": "auto"})
        env = build_experience_envelope(
            "sync_state",
            "process_agent_update",
            formatted,
            {"response_mode": "auto", "include_memory_suggestions": True},
        )
        assert env["memory_suggestions"] == []

    def test_default_sync_state_omits_memory_suggestions_when_not_requested(self):
        formatted = format_response(deepcopy(_sync_source()), {"response_mode": "auto"})
        env = build_experience_envelope(
            "sync_state",
            "process_agent_update",
            formatted,
            {"response_mode": "auto"},
        )
        assert "memory_suggestions" not in env

    def test_degraded_checkin_recall_lifts_flag_and_note_and_blocks_routine_trim(self):
        source = _sync_source(knowledge_surfacing_degraded=True)
        formatted = format_response(deepcopy(source), {"response_mode": "auto"})
        env = build_experience_envelope(
            "sync_state",
            "process_agent_update",
            formatted,
            {"response_mode": "auto", "include_memory_suggestions": True},
        )
        assert env["memory_suggestions"] == []
        assert env["knowledge_surfacing_degraded"] is True
        assert env["knowledge_surfacing_note"] == (
            "Check-in memory lookup timed out or degraded; "
            "call search_shared_memory(query='...') directly."
        )
        assert _is_routine_proceed(env) is False
        assert env.get("response_shape") != "routine"


# ============================================================================
# Task 2: 13-tool discovery_id details readback & update_finding field briefs
# ============================================================================


class TestProgressiveDetailsReadbackAndUpdateBriefs:
    def test_progressive_surface_stays_at_13_tools_and_exposes_discovery_id_on_search(self):
        assert len(PROGRESSIVE_MODE_TOOLS) == 13
        schema_resp = json.loads(
            asyncio.run(handle_describe_tool({"tool_name": "search_shared_memory", "lite": False}))[0].text
        )
        props = schema_resp["tool"]["inputSchema"]["properties"]
        assert {"discovery_id", "offset", "length"} <= set(props)
        assert "details" in props["discovery_id"]["description"].lower()

    def test_update_finding_carries_clean_alias_specific_descriptions(self):
        from src.alias_schema import ALIAS_SCHEMA_PROPERTY_OVERRIDES

        schema_resp = json.loads(
            asyncio.run(handle_describe_tool({"tool_name": "update_finding", "lite": False}))[0].text
        )
        props = schema_resp["tool"]["inputSchema"]["properties"]
        overrides = ALIAS_SCHEMA_PROPERTY_OVERRIDES["update_finding"]
        for field in (
            "discovery_id",
            "status",
            "details",
            "content",
            "resolution_notes",
            "summary",
            "severity",
            "discovery_type",
            "tags",
            "superseded_by",
            "closure_class",
            "closure_evidence",
        ):
            assert field in overrides
            for text in (
                props[field]["description"],
                overrides[field]["description"],
            ):
                assert "for action=store or promote" not in text, (field, text)
                assert "for get/details/update" not in text, (field, text)
        assert "At most 8 KiB" in overrides["closure_evidence"]["description"]
        assert "8 KiB" in props["closure_evidence"]["description"]

    @pytest.mark.asyncio
    async def test_search_rejects_simultaneous_discovery_id_and_query(self):
        result = await handle_search_knowledge_graph(
            {"discovery_id": "disc-123", "query": "conflicting query"}
        )
        payload = json.loads(result[0].text)
        assert payload["success"] is False
        assert payload["error_code"] == "INVALID_PARAM"
        assert "Pass discovery_id alone" in payload["error"]

    @pytest.mark.asyncio
    async def test_search_delegates_discovery_id_to_details_and_shapes_envelope(self):
        long_body = (
            "Root cause analysis body.\n\n"
            "---\nResolution notes (2026-11-28T12:00:00):\nVerified fix in staging.\n"
            + ("Detail line padding. " * 140)
        )
        disc = DiscoveryNode(
            id="disc-details-42",
            agent_id="writer-uuid",
            type="bug_found",
            summary="Check-in recall dropped FTS lexical hits",
            details=long_body,
            severity="high",
            status="resolved",
            updated_at="2026-11-28T12:00:00+00:00",
            resolved_at="2026-11-28T12:00:00+00:00",
        )
        graph = AsyncMock()
        graph.get_discovery = AsyncMock(return_value=disc)

        with (
            patch("src.mcp_handlers.knowledge.handlers.get_knowledge_graph", AsyncMock(return_value=graph)),
            patch("src.mcp_handlers.knowledge.handlers._broadcast_knowledge_read", AsyncMock()),
        ):
            raw_res = await handle_search_knowledge_graph(
                {"discovery_id": "disc-details-42", "offset": 0, "length": 1800, "response_mode": "lean"}
            )

        source_payload = json.loads(raw_res[0].text)
        env = build_experience_envelope(
            "search_shared_memory",
            "knowledge",
            source_payload,
            {"discovery_id": "disc-details-42", "offset": 0, "length": 1800, "response_mode": "lean"},
        )

        assert env["success"] is True
        assert "memory_suggestions" not in env
        assert "projection_truncated" not in env
        assert env["state_summary"]["discovery_id"] == "disc-details-42"
        assert env["state_summary"]["status"] == "resolved"
        assert env["state_summary"]["has_more_details"] is True
        assert env["state_summary"]["pagination"]["has_more"] is True
        assert env["state_summary"]["pagination"]["next_offset"] == 1800
        assert len(env["details"]) == 1800
        assert "details" not in env["discovery"]
        assert "resolution_notes_hint" in env
        assert "offset=1800" in env["next_action"]

    @pytest.mark.asyncio
    async def test_unpaginated_details_envelope_reports_loaded(self):
        disc = DiscoveryNode(
            id="disc-short-1",
            agent_id="writer-uuid",
            type="insight",
            summary="Short finding",
            details="Concise details under 2000 chars.",
            severity="medium",
            status="open",
        )
        graph = AsyncMock()
        graph.get_discovery = AsyncMock(return_value=disc)

        with (
            patch("src.mcp_handlers.knowledge.handlers.get_knowledge_graph", AsyncMock(return_value=graph)),
            patch("src.mcp_handlers.knowledge.handlers._broadcast_knowledge_read", AsyncMock()),
        ):
            raw_res = await handle_get_discovery_details({"discovery_id": "disc-short-1"})

        source_payload = json.loads(raw_res[0].text)
        env = build_experience_envelope(
            "search_shared_memory",
            "knowledge",
            source_payload,
            {"discovery_id": "disc-short-1"},
        )
        assert env["details"] == "Concise details under 2000 chars."
        assert env["discovery"]["id"] == "disc-short-1"
        assert "details" not in env["discovery"]
        assert env["next_action"] == "Discovery details loaded."

    @pytest.mark.asyncio
    async def test_final_page_of_paginated_details_sets_has_more_details_false(self):
        disc = DiscoveryNode(
            id="disc-paged-last",
            agent_id="writer-uuid",
            type="bug_found",
            summary="Three-thousand-char finding",
            details="X" * 3000,
            severity="medium",
            status="open",
        )
        graph = AsyncMock()
        graph.get_discovery = AsyncMock(return_value=disc)

        with (
            patch("src.mcp_handlers.knowledge.handlers.get_knowledge_graph", AsyncMock(return_value=graph)),
            patch("src.mcp_handlers.knowledge.handlers._broadcast_knowledge_read", AsyncMock()),
        ):
            raw_res = await handle_search_knowledge_graph(
                {"discovery_id": "disc-paged-last", "offset": 2000, "length": 2000, "response_mode": "lean"}
            )

        source_payload = json.loads(raw_res[0].text)
        env = build_experience_envelope(
            "search_shared_memory",
            "knowledge",
            source_payload,
            {"discovery_id": "disc-paged-last", "offset": 2000, "length": 2000, "response_mode": "lean"},
        )
        assert env["pagination"]["has_more"] is False
        assert env["state_summary"]["pagination"]["has_more"] is False
        assert env["state_summary"]["has_more_details"] is False
        assert len(env["details"]) == 1000
        assert env["next_action"] == "Discovery details loaded."


# ============================================================================
# Task 3: KG mechanical lifecycle cleanup policies & newest-first pagination
# ============================================================================


@dataclass
class _LifecycleDoc:
    id: str
    type: str = "note"
    tags: Optional[List[str]] = None
    summary: str = "summary"
    status: str = "open"
    timestamp: Optional[str] = None
    resolved_at: Optional[str] = None
    updated_at: Optional[str] = None


class TestKgLifecyclePoliciesAndPagination:
    def test_ephemeral_types_archive_unless_carrying_permanent_tags(self):
        lifecycle = KnowledgeGraphLifecycle()
        assert EPHEMERAL_TYPES == {"recovery_reflection", "trajectory_continuity_score"}

        for dtype in EPHEMERAL_TYPES:
            doc = _LifecycleDoc(id=f"d-{dtype}", type=dtype, tags=[])
            assert lifecycle.get_lifecycle_policy(doc) == "ephemeral"

            for ptag in PERMANENT_TAGS:
                protected = _LifecycleDoc(id=f"p-{dtype}", type=dtype, tags=[ptag])
                assert lifecycle.get_lifecycle_policy(protected) == "permanent"

    @pytest.mark.asyncio
    async def test_cleanup_archives_ephemeral_types_at_7d_and_channel_messages_at_14d(self):
        now = datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)
        d_8d = (now - timedelta(days=8)).isoformat()
        d_10d = (now - timedelta(days=10)).isoformat()
        d_16d = (now - timedelta(days=16)).isoformat()
        d_3d = (now - timedelta(days=3)).isoformat()

        open_rows = [
            # Legacy untagged reflection > 7d -> archive
            _LifecycleDoc(id="refl-old", type="recovery_reflection", tags=[], timestamp=d_8d),
            # Continuity score > 7d -> archive
            _LifecycleDoc(id="r1-old", type="trajectory_continuity_score", tags=[], timestamp=d_8d),
            # Continuity score carrying permanent tag -> keep
            _LifecycleDoc(
                id="r1-perm",
                type="trajectory_continuity_score",
                tags=["permanent"],
                timestamp=d_16d,
            ),
            # Channel message > 14d -> archive
            _LifecycleDoc(
                id="chan-old-tags",
                type="note",
                tags=["channel-ops", "to-vigil"],
                timestamp=d_16d,
            ),
            # Channel message by [channel:...] prefix > 14d -> archive
            _LifecycleDoc(
                id="chan-old-prefix",
                type="note",
                summary="[channel:handoff] status ping",
                tags=[],
                timestamp=d_16d,
            ),
            # Channel message with recent updated_at (3d ago) despite old timestamp -> keep
            _LifecycleDoc(
                id="chan-recently-updated",
                type="note",
                tags=["channel-ops", "to-vigil"],
                timestamp=d_16d,
                updated_at=d_3d,
            ),
            # Channel message 10d old (< 14d) -> keep
            _LifecycleDoc(
                id="chan-10d",
                type="note",
                tags=["channel-ops", "to-vigil"],
                timestamp=d_10d,
            ),
            # Channel message > 14d with permanent tag -> keep
            _LifecycleDoc(
                id="chan-perm",
                type="note",
                tags=["channel-ops", "to-vigil", "decision"],
                timestamp=d_16d,
            ),
            # Ordinary topic tag `channel-detection` without `to-*` -> NOT a channel message -> keep
            _LifecycleDoc(
                id="ordinary-topic",
                type="note",
                tags=["channel-detection"],
                timestamp=d_16d,
            ),
        ]

        graph = AsyncMock()
        graph.query = AsyncMock(
            side_effect=lambda status=None, limit=1000, **kw: open_rows if status == "open" else []
        )
        graph.update_discovery = AsyncMock(return_value=True)

        lifecycle = KnowledgeGraphLifecycle(graph=graph)
        with patch("src.knowledge_graph_lifecycle.datetime") as mock_dt:
            mock_dt.now.return_value = now.replace(tzinfo=None)
            mock_dt.fromisoformat = datetime.fromisoformat
            summary = await lifecycle.run_cleanup(dry_run=False)

        archived_ids = [call.args[0] for call in graph.update_discovery.await_args_list]
        assert archived_ids == [
            "refl-old",
            "r1-old",
            "chan-old-tags",
            "chan-old-prefix",
        ]
        assert summary["ephemeral_archived"] == 4
        assert summary["coordination_archived"] == 2

    @pytest.mark.asyncio
    async def test_newest_first_pagination_prevents_limit_1000_starvation(self):
        """When >page_limit newer rows sit ahead of older candidates, cleanup paginates
        via created_before across open, resolved, and archived passes."""
        base = datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)

        # Use QUERY_PAGE_LIMIT = 5 so the multi-page cursor walk is exercised fast and deterministically
        fresh_open = [
            _LifecycleDoc(
                id=f"fresh-open-{i}",
                type="note",
                tags=[],
                timestamp=(base - timedelta(hours=i + 1)).isoformat(),
            )
            for i in range(5)
        ]
        starved_open = [
            _LifecycleDoc(
                id="starved-ephemeral",
                type="recovery_reflection",
                tags=["db"],  # synonym -> 'database' + ephemeral > 7d
                timestamp=(base - timedelta(days=12)).isoformat(),
            ),
            _LifecycleDoc(
                id="starved-channel",
                type="note",
                tags=["channel-fleet", "to-sentinel"],
                timestamp=(base - timedelta(days=20)).isoformat(),
            ),
        ]

        fresh_resolved = [
            _LifecycleDoc(
                id=f"fresh-res-{i}",
                type="bug_found",
                status="resolved",
                timestamp=(base - timedelta(hours=i + 1)).isoformat(),
                resolved_at=(base - timedelta(days=2)).isoformat(),
            )
            for i in range(5)
        ]
        starved_resolved = [
            _LifecycleDoc(
                id="starved-resolved",
                type="bug_found",
                status="resolved",
                timestamp=(base - timedelta(days=50)).isoformat(),
                resolved_at=(base - timedelta(days=45)).isoformat(),
            )
        ]

        fresh_archived = [
            _LifecycleDoc(
                id=f"fresh-arch-{i}",
                type="note",
                status="archived",
                timestamp=(base - timedelta(hours=i + 1)).isoformat(),
                updated_at=(base - timedelta(days=5)).isoformat(),
            )
            for i in range(5)
        ]
        starved_archived = [
            _LifecycleDoc(
                id="starved-archived",
                type="note",
                status="archived",
                timestamp=(base - timedelta(days=130)).isoformat(),
                updated_at=(base - timedelta(days=120)).isoformat(),
            )
        ]

        by_status = {
            "open": fresh_open + starved_open,
            "resolved": fresh_resolved + starved_resolved,
            "archived": fresh_archived + starved_archived,
        }

        async def _paged_query(status=None, limit=1000, created_before=None):
            rows = list(by_status.get(status, []))
            if created_before is not None:
                rows = [
                    r for r in rows
                    if datetime.fromisoformat(r.timestamp) < created_before
                ]
            return rows[:limit]

        graph = AsyncMock()
        graph.query = AsyncMock(side_effect=_paged_query)
        graph.update_discovery = AsyncMock(return_value=True)

        lifecycle = KnowledgeGraphLifecycle(graph=graph)
        lifecycle.QUERY_PAGE_LIMIT = 5

        summary = await lifecycle.run_cleanup(dry_run=False)

        assert summary["tags_canonicalized"] == 1
        assert summary["ephemeral_archived"] == 2
        assert summary["coordination_archived"] == 1
        assert summary["discoveries_archived"] == 1
        assert summary["discoveries_to_cold"] == 1

    @pytest.mark.asyncio
    async def test_boundary_timestamp_ties_and_multi_page_tie_groups_skip_zero_rows(self):
        """Rows sharing an exact microsecond timestamp across a page boundary —
        including a bulk-import tie-group larger than QUERY_PAGE_LIMIT — are
        never skipped by strict `created_at < created_before` pagination."""
        now = datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)
        t_recent = (now - timedelta(hours=1)).isoformat()
        # Boundary tie-group of 3 ephemeral rows (>7d) split across page 1 (limit=4):
        # 2 recent + 2 at t_split on page 1, 1 at t_split left for page 2
        t_split = (now - timedelta(days=9)).isoformat()
        # Bulk tie-group of 7 ephemeral rows (>7d) all sharing identical microsecond (> 1 page!)
        t_bulk = (now - timedelta(days=11, microseconds=123456)).isoformat()
        # Tail row strictly older than the bulk tie-group
        t_tail = (now - timedelta(days=15)).isoformat()

        open_rows = [
            _LifecycleDoc(id="recent-0", type="note", timestamp=t_recent),
            _LifecycleDoc(id="recent-1", type="note", timestamp=t_recent),
            _LifecycleDoc(id="split-0", type="recovery_reflection", timestamp=t_split),
            _LifecycleDoc(id="split-1", type="recovery_reflection", timestamp=t_split),
            _LifecycleDoc(id="split-2", type="recovery_reflection", timestamp=t_split),
            *[
                _LifecycleDoc(
                    id=f"bulk-{i}",
                    type="trajectory_continuity_score",
                    timestamp=t_bulk,
                )
                for i in range(7)
            ],
            _LifecycleDoc(
                id="tail-channel",
                type="note",
                tags=["channel-ops", "to-vigil"],
                timestamp=t_tail,
            ),
        ]

        async def _strict_lt_query(status=None, limit=1000, created_before=None):
            if status != "open":
                return []
            rows = list(open_rows)
            if created_before is not None:
                rows = [
                    r for r in rows
                    if datetime.fromisoformat(r.timestamp) < created_before
                ]
            return rows[:limit]

        graph = AsyncMock()
        graph.query = AsyncMock(side_effect=_strict_lt_query)
        graph.update_discovery = AsyncMock(return_value=True)

        lifecycle = KnowledgeGraphLifecycle(graph=graph)
        lifecycle.QUERY_PAGE_LIMIT = 4

        with patch("src.knowledge_graph_lifecycle.datetime") as mock_dt:
            mock_dt.now.return_value = now.replace(tzinfo=None)
            mock_dt.fromisoformat = datetime.fromisoformat
            summary = await lifecycle.run_cleanup(dry_run=False)

        expected_archived = [
            "split-0",
            "split-1",
            "split-2",
            *[f"bulk-{i}" for i in range(7)],
            "tail-channel",
        ]
        actual_archived = [call.args[0] for call in graph.update_discovery.await_args_list]
        assert actual_archived == expected_archived
        assert summary["ephemeral_archived"] == 11
        assert summary["coordination_archived"] == 1

    def test_lifecycle_constants_registered_in_governance_sensitivity_manifest(self):
        from pathlib import Path

        manifest = (
            Path(__file__).resolve().parent.parent
            / "scripts"
            / "dev"
            / "governance_sensitivity_manifest.tsv"
        ).read_text()
        lifecycle_lines = [
            line
            for line in manifest.splitlines()
            if line.startswith("src/knowledge_graph_lifecycle.py\t")
        ]
        assert lifecycle_lines
        symbols = {
            sym
            for line in lifecycle_lines
            for sym in line.split("\t")[1].split("|")
        }
        assert {"EPHEMERAL_TAGS", "EPHEMERAL_TYPES", "COORDINATION_ARCHIVE_DAYS"} <= symbols
