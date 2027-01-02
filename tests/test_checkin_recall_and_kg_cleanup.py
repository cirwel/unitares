"""Unit tests for check-in KG recall resilience, update_finding field briefs,
and KnowledgeGraphLifecycle R1 30-day archival + bounded 5,000-row pagination.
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

from src.checkpoints import CHECKPOINT_SCHEMA
from src.knowledge_graph import DiscoveryNode
from src.knowledge_graph_lifecycle import (
    EPHEMERAL_TAGS,
    PERMANENT_TAGS,
    KnowledgeGraphLifecycle,
)
from src.mcp_handlers.introspection.tool_introspection import handle_describe_tool
from src.mcp_handlers.middleware.envelope_helpers import _is_routine_proceed
from src.mcp_handlers.middleware.envelope_step import build_experience_envelope
from src.mcp_handlers.response_formatter import format_response
from src.mcp_handlers.updates import enrichment_helpers, enrichments
from src.mcp_handlers.updates.enrichment_helpers import (
    _cached_kg_search_by_checkin_text,
    _search_kg_by_checkin_text,
)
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
# Task 1: Check-in KG recall timeouts, 0.5x damped FTS, proactive gate & envelope
# ============================================================================


class TestCheckinRecallResilience:
    def test_default_timeouts_bound_all_three_legs_to_1_75s(self):
        assert enrichment_helpers._KG_SEARCH_TIMEOUT == pytest.approx(1.0)
        assert enrichment_helpers._KG_FTS_FALLBACK_TIMEOUT == pytest.approx(0.5)
        assert enrichments._KG_TAG_FALLBACK_TIMEOUT == pytest.approx(0.25)
        total_budget = (
            enrichment_helpers._KG_SEARCH_TIMEOUT
            + enrichment_helpers._KG_FTS_FALLBACK_TIMEOUT
            + enrichments._KG_TAG_FALLBACK_TIMEOUT
        )
        assert total_budget == pytest.approx(1.75)

    @pytest.mark.asyncio
    async def test_degraded_semantic_tuple_damps_fts_scores_and_filters_weak_or_noise(self):
        fts_p50 = DiscoveryNode(
            id="disc-fts-p50",
            agent_id="agent-writer",
            type="insight",
            summary="Coherence gate soak recovery pattern",
        )
        # Realistic p50 normalized ts_rank_cd score: 0.55 * 0.5 = 0.275 >= 0.1
        fts_p50.relevance = 0.55

        fts_multi = DiscoveryNode(
            id="disc-fts-multi",
            agent_id="agent-writer",
            type="bug_fix",
            summary="Multi-term title match at boundary",
        )
        # Raw rank 0.25 -> normalized 0.20 -> damped 0.10 >= 0.1
        fts_multi.relevance = 0.20

        fts_weak_or = DiscoveryNode(
            id="disc-fts-weak-or",
            agent_id="agent-writer",
            type="note",
            summary="Single-term OR lexical noise",
        )
        # Raw rank 0.20 -> normalized 0.167 -> damped 0.0835 < 0.1 (dropped!)
        fts_weak_or.relevance = 0.167

        graph = MagicMock()
        graph.semantic_search = AsyncMock(
            return_value=([], {"error": "embeddings_unavailable", "message": "model offline"})
        )
        graph.full_text_search = AsyncMock(
            return_value=[fts_p50, fts_multi, fts_weak_or]
        )

        ctx = _checkin_ctx()
        with patch("src.knowledge_graph.get_knowledge_graph", AsyncMock(return_value=graph)):
            results = await _search_kg_by_checkin_text(ctx)

        assert [r["discovery_id"] for r in results] == ["disc-fts-p50", "disc-fts-multi"]
        assert results[0]["relevance"] == pytest.approx(0.275)
        assert results[0]["match_source"] == "fts_fallback"
        assert results[1]["relevance"] == pytest.approx(0.10)
        assert results[1]["match_source"] == "fts_fallback"
        assert "knowledge_surfacing_degraded" not in ctx.response_data

    @pytest.mark.asyncio
    async def test_semantic_timeout_plus_fts_hit_recovers_without_degraded_flag(self, monkeypatch):
        monkeypatch.setattr(enrichment_helpers, "_KG_SEARCH_TIMEOUT", 0.05)
        monkeypatch.setattr(enrichment_helpers, "_KG_FTS_FALLBACK_TIMEOUT", 0.2)

        async def _slow_semantic(*args, **kwargs):
            await asyncio.sleep(2.0)
            return []

        fts_node = DiscoveryNode(
            id="disc-fts-stub",
            agent_id="agent-writer",
            type="bug_fix",
            summary="Recovered via FTS when semantic timed out",
        )
        fts_node.relevance = 0.55

        graph = MagicMock()
        graph.semantic_search = _slow_semantic
        graph.full_text_search = AsyncMock(return_value=[fts_node])

        ctx = _checkin_ctx()
        with patch("src.knowledge_graph.get_knowledge_graph", AsyncMock(return_value=graph)):
            results = await _search_kg_by_checkin_text(ctx)

        assert [r["discovery_id"] for r in results] == ["disc-fts-stub"]
        assert results[0]["relevance"] == pytest.approx(0.275)
        assert results[0]["match_source"] == "fts_fallback"
        assert "knowledge_surfacing_degraded" not in ctx.response_data

    @pytest.mark.asyncio
    async def test_proactive_floor_skips_fts_fallback_and_excludes_cached_fts_hits(self):
        fts_strong = DiscoveryNode(
            id="disc-fts-high",
            agent_id="agent-writer",
            type="insight",
            summary="High lexical score that would clear 0.35 even after 0.5x damping",
        )
        fts_strong.relevance = 0.90  # damped 0.45 >= 0.35, but lexical!

        graph = MagicMock()
        graph.semantic_search = AsyncMock(return_value=[])
        graph.full_text_search = AsyncMock(return_value=[fts_strong])

        # 1. Direct proactive call (floor = 0.35) does not invoke FTS fallback at all.
        proactive_ctx = _checkin_ctx()
        with patch("src.knowledge_graph.get_knowledge_graph", AsyncMock(return_value=graph)):
            direct = await _search_kg_by_checkin_text(
                proactive_ctx, floor=enrichment_helpers._KG_PROACTIVE_FLOOR
            )
        assert direct == []
        graph.full_text_search.assert_not_awaited()

        # 2. Shared per-context cache: reactive lookup (floor = 0.1) caches the
        # damped FTS hit (0.45), then proactive lookup (floor = 0.35) excludes it.
        shared_ctx = _checkin_ctx()
        with patch("src.knowledge_graph.get_knowledge_graph", AsyncMock(return_value=graph)):
            reactive_hits = await _cached_kg_search_by_checkin_text(shared_ctx)
            assert [r["discovery_id"] for r in reactive_hits] == ["disc-fts-high"]
            assert reactive_hits[0]["relevance"] == pytest.approx(0.45)

            proactive_hits = await _cached_kg_search_by_checkin_text(
                shared_ctx, floor=enrichment_helpers._KG_PROACTIVE_FLOOR
            )
            assert proactive_hits == []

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
    def test_explicit_memory_opt_in_emits_empty_list_on_bounded_non_replay_envelopes(self):
        formatted = format_response(deepcopy(_sync_source()), {"response_mode": "auto"})
        env = build_experience_envelope(
            "sync_state",
            "process_agent_update",
            formatted,
            {
                "response_mode": "auto",
                "response_text": "short",  # <10 chars with no topical tags -> []
                "include_memory_suggestions": True,
            },
        )
        assert env["memory_suggestions"] == []

    def test_explicit_memory_opt_in_omits_empty_list_on_full_mode_and_checkpoint_replay(self):
        # 1. response_mode='full' includes raw_governance and omits empty memory_suggestions
        full_formatted = format_response(deepcopy(_sync_source()), {"response_mode": "full"})
        full_env = build_experience_envelope(
            "sync_state",
            "process_agent_update",
            full_formatted,
            {"response_mode": "full", "include_memory_suggestions": True},
        )
        assert "memory_suggestions" not in full_env

        # 2. Checkpoint-only idempotent replay returns neutral acknowledgement without memory_suggestions
        chk_id = "11111111-1111-4111-8111-111111111111"
        att_id = "22222222-2222-4222-8222-222222222222"
        replay_source = {
            "success": True,
            "checkpoint": {
                "schema": CHECKPOINT_SCHEMA,
                "status": "accepted",
                "acceptance_retry_idempotent": True,
                "checkpoint_id": chk_id,
                "event_id": chk_id,
                "prev_checkpoint_id": None,
                "identity_id": 42,
                "seq": 7,
                "recorded_at": "2026-11-28T12:00:00+00:00",
                "accepted_attempt_id": att_id,
                "idempotent_replay": True,
            },
        }
        replay_env = build_experience_envelope(
            "sync_state",
            "process_agent_update",
            replay_source,
            {"response_mode": "compact", "include_memory_suggestions": True},
        )
        assert replay_env["checkpoint"]["idempotent_replay"] is True
        assert "memory_suggestions" not in replay_env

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

    def test_fts_fallback_preserves_match_source_and_relevance_basis_across_formatters_and_envelope(self):
        fts_hit = {
            "discovery_id": "disc-fts-provenance",
            "summary": "Coherence gate soak recovery pattern",
            "agent_id": "writer-1",
            "relevance": 0.275,
            "match_source": "fts_fallback",
        }
        source = _sync_source(
            relevant_discoveries={
                "message": "Found 1 relevant discovery/discoveries matching your check-in text",
                "discoveries": [fts_hit],
                "match_basis": "your check-in text",
            }
        )

        # 1. Compact mode -> build_experience_envelope preserves match_source + relevance_basis="fts_fallback"
        compact_formatted = format_response(deepcopy(source), {"response_mode": "compact"})
        compact_env = build_experience_envelope(
            "sync_state",
            "process_agent_update",
            compact_formatted,
            {"response_mode": "compact", "include_memory_suggestions": True},
        )
        assert compact_env["memory_suggestions"][0]["discovery_id"] == "disc-fts-provenance"
        assert compact_env["memory_suggestions"][0]["relevance"] == pytest.approx(0.275)
        assert compact_env["memory_suggestions"][0]["match_source"] == "fts_fallback"
        assert compact_env["memory_suggestions"][0]["relevance_basis"] == "fts_fallback"

        # 2. Mirror formatter preserves match_source on relevant_prior_work, and routing strictly
        # via relevant_prior_work into build_experience_envelope preserves both fields too.
        mirror_formatted = format_response(deepcopy(source), {"response_mode": "mirror"})
        assert mirror_formatted["relevant_prior_work"][0]["match_source"] == "fts_fallback"

        mirror_only_prior = deepcopy(mirror_formatted)
        mirror_only_prior.pop("relevant_discoveries", None)
        mirror_env = build_experience_envelope(
            "sync_state",
            "process_agent_update",
            mirror_only_prior,
            {"response_mode": "mirror", "include_memory_suggestions": True},
        )
        assert mirror_env["memory_suggestions"][0]["discovery_id"] == "disc-fts-provenance"
        assert mirror_env["memory_suggestions"][0]["relevance"] == pytest.approx(0.275)
        assert mirror_env["memory_suggestions"][0]["match_source"] == "fts_fallback"
        assert mirror_env["memory_suggestions"][0]["relevance_basis"] == "fts_fallback"


# ============================================================================
# Task 2: Progressive surface write-lure guard & update_finding field briefs
# ============================================================================


class TestProgressiveSurfaceAndUpdateBriefs:
    def test_progressive_surface_exposes_discovery_id_while_dropping_pagination_fields(self):
        assert len(PROGRESSIVE_MODE_TOOLS) == 14
        schema_resp = json.loads(
            asyncio.run(handle_describe_tool({"tool_name": "search_shared_memory", "lite": False}))[0].text
        )
        props = schema_resp["tool"]["inputSchema"]["properties"]
        # Interface 3.18.0 re-admitted `discovery_id` on search_shared_memory for
        # direct single-finding detail reads, while keeping pagination & write lures dropped.
        assert "discovery_id" in props
        assert {"offset", "length", "content", "summary", "superseded_by"}.isdisjoint(props)

    def test_update_finding_carries_clean_alias_specific_descriptions(self):
        from src.alias_schema import ALIAS_SCHEMA_PROPERTY_OVERRIDES

        schema_resp = json.loads(
            asyncio.run(handle_describe_tool({"tool_name": "update_finding", "lite": False}))[0].text
        )
        props = schema_resp["tool"]["inputSchema"]["properties"]
        overrides = ALIAS_SCHEMA_PROPERTY_OVERRIDES["update_finding"]
        assert "closure_class" not in overrides
        assert "closure_evidence" not in overrides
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
        ):
            assert field in overrides
            for text in (
                props[field]["description"],
                overrides[field]["description"],
            ):
                assert "for action=store or promote" not in text, (field, text)
                assert "for get/details/update" not in text, (field, text)
        assert props["closure_evidence"]["description"]


# ============================================================================
# Task 3: KG lifecycle 30-day R1 archiver & bounded 5,000-row pagination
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


class TestKgLifecycleR1AndPagination:
    def test_policy_stays_tag_driven_for_ephemeral_and_bounds_pages_to_5000_rows(self):
        lifecycle = KnowledgeGraphLifecycle()
        assert lifecycle.QUERY_PAGE_LIMIT == 1000
        assert lifecycle.MAX_QUERY_PAGES == 5
        assert lifecycle.QUERY_PAGE_LIMIT * lifecycle.MAX_QUERY_PAGES == 5000

        # Untyped / untagged R1 and reflection rows are NOT 7-day ephemeral; R1 uses its dedicated 30d sweep
        for dtype in ("recovery_reflection", "trajectory_continuity_score"):
            doc = _LifecycleDoc(id=f"d-{dtype}", type=dtype, tags=[])
            assert lifecycle.get_lifecycle_policy(doc) == "standard"
            for etag in EPHEMERAL_TAGS:
                tagged = _LifecycleDoc(id=f"e-{dtype}", type=dtype, tags=[etag])
                assert lifecycle.get_lifecycle_policy(tagged) == "ephemeral"
            for ptag in PERMANENT_TAGS:
                protected = _LifecycleDoc(id=f"p-{dtype}", type=dtype, tags=[ptag])
                assert lifecycle.get_lifecycle_policy(protected) == "permanent"

    @pytest.mark.asyncio
    async def test_cleanup_archives_stale_r1_scores_respecting_permanent_tags_and_failed_updates(self):
        now = datetime.now(timezone.utc)
        d_45d = (now - timedelta(days=45)).isoformat()
        d_10d = (now - timedelta(days=10)).isoformat()
        d_5d = (now - timedelta(days=5)).isoformat()

        open_rows = [
            # Eligible >30d R1 score -> archived
            _LifecycleDoc(
                id="r1-ok",
                type="trajectory_continuity_score",
                tags=[],
                timestamp=d_45d,
            ),
            # Eligible >30d R1 score whose backend update fails -> failed_updates["r1_scores_archived"]
            _LifecycleDoc(
                id="r1-fail",
                type="trajectory_continuity_score",
                tags=[],
                timestamp=d_45d,
            ),
            # >30d R1 score tagged permanent -> must NOT be archived
            _LifecycleDoc(
                id="r1-permanent",
                type="trajectory_continuity_score",
                tags=["permanent"],
                timestamp=d_45d,
            ),
            # >30d R1 score tagged decision -> must NOT be archived
            _LifecycleDoc(
                id="r1-decision",
                type="trajectory_continuity_score",
                tags=["decision"],
                timestamp=d_45d,
            ),
            # Old created timestamp (45d) but recently updated (5d) -> must NOT be archived
            _LifecycleDoc(
                id="r1-recently-rescored",
                type="trajectory_continuity_score",
                tags=[],
                timestamp=d_45d,
                updated_at=d_5d,
            ),
            # Fresh (10d) R1 score -> must NOT be archived
            _LifecycleDoc(
                id="r1-fresh",
                type="trajectory_continuity_score",
                tags=[],
                timestamp=d_10d,
            ),
            # Non-R1 open note >30d -> must NOT be archived by R1 sweep
            _LifecycleDoc(
                id="note-old",
                type="note",
                tags=[],
                timestamp=d_45d,
            ),
        ]

        async def _update_discovery(did: str, updates: dict[str, Any]) -> bool:
            del updates
            return did != "r1-fail"

        graph = AsyncMock()
        graph.query = AsyncMock(
            side_effect=lambda status=None, limit=1000, **kw: open_rows if status == "open" else []
        )
        graph.update_discovery = AsyncMock(side_effect=_update_discovery)
        lifecycle = KnowledgeGraphLifecycle(graph=graph)

        with patch("src.knowledge_graph_lifecycle.datetime") as mock_dt:
            mock_dt.now.return_value = now.replace(tzinfo=None)
            mock_dt.fromisoformat = datetime.fromisoformat
            dry_summary = await lifecycle.run_cleanup(dry_run=True)

        assert dry_summary["r1_scores_archived"] == 2
        assert dry_summary["failed_updates"] == {}
        graph.update_discovery.assert_not_awaited()

        with patch("src.knowledge_graph_lifecycle.datetime") as mock_dt:
            mock_dt.now.return_value = now.replace(tzinfo=None)
            mock_dt.fromisoformat = datetime.fromisoformat
            apply_summary = await lifecycle.run_cleanup(dry_run=False)

        attempted_ids = [call.args[0] for call in graph.update_discovery.await_args_list]
        assert attempted_ids == ["r1-ok", "r1-fail"]
        assert "r1-permanent" not in attempted_ids
        assert "r1-decision" not in attempted_ids
        assert "r1-recently-rescored" not in attempted_ids
        assert apply_summary["r1_scores_archived"] == 1
        assert apply_summary["failed_updates"] == {
            "r1_scores_archived": {"count": 1, "ids": ["r1-fail"]},
        }
        assert apply_summary["errors"] == []

    @pytest.mark.asyncio
    async def test_newest_first_pagination_reaches_older_pages_within_5_page_cap(self):
        """When >page_limit newer rows sit ahead of older candidates, cleanup paginates
        via created_before up to MAX_QUERY_PAGES (5 pages)."""
        # Cleanup compares rows with the real clock, so a fixed date here expires.
        base = datetime.now(timezone.utc)

        fresh_open = [
            _LifecycleDoc(
                id=f"fresh-open-{i}",
                type="note",
                tags=[],
                timestamp=(base - timedelta(hours=i + 1)).isoformat(),
            )
            for i in range(4)
        ]
        older_open = [
            _LifecycleDoc(
                id="older-ephemeral",
                type="note",
                tags=["ephemeral", "db"],  # synonym -> 'database' + ephemeral > 7d
                timestamp=(base - timedelta(days=12)).isoformat(),
            ),
        ]
        # Beyond 5 pages (at QUERY_PAGE_LIMIT = 2 -> max 10 rows), row #11 is outside cap
        beyond_cap_open = [
            _LifecycleDoc(
                id=f"filler-open-{i}",
                type="note",
                tags=[],
                timestamp=(base - timedelta(days=13, hours=i + 1)).isoformat(),
            )
            for i in range(5)
        ] + [
            _LifecycleDoc(
                id="beyond-5-page-cap",
                type="note",
                tags=["ephemeral"],
                timestamp=(base - timedelta(days=40)).isoformat(),
            )
        ]

        fresh_resolved = [
            _LifecycleDoc(
                id=f"fresh-res-{i}",
                type="bug_found",
                status="resolved",
                timestamp=(base - timedelta(hours=i + 1)).isoformat(),
                resolved_at=(base - timedelta(days=2)).isoformat(),
            )
            for i in range(3)
        ]
        older_resolved = [
            _LifecycleDoc(
                id="older-resolved",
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
            for i in range(3)
        ]
        older_archived = [
            _LifecycleDoc(
                id="older-archived",
                type="note",
                status="archived",
                timestamp=(base - timedelta(days=130)).isoformat(),
                updated_at=(base - timedelta(days=120)).isoformat(),
            )
        ]

        by_status = {
            "open": fresh_open + older_open + beyond_cap_open,
            "resolved": fresh_resolved + older_resolved,
            "archived": fresh_archived + older_archived,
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
        lifecycle.QUERY_PAGE_LIMIT = 2  # MAX_QUERY_PAGES=5 -> 10 rows per status bucket

        summary = await lifecycle.run_cleanup(dry_run=False)

        assert summary["tags_canonicalized"] == 1
        assert summary["ephemeral_archived"] == 1
        assert summary["discoveries_archived"] == 1
        assert summary["discoveries_to_cold"] == 1
        updated_ids = [call.args[0] for call in graph.update_discovery.await_args_list]
        assert "older-ephemeral" in updated_ids
        assert "beyond-5-page-cap" not in updated_ids

    @pytest.mark.asyncio
    async def test_boundary_timestamp_ties_and_multi_page_tie_groups_skip_zero_rows(self):
        """Rows sharing an exact microsecond timestamp across a page boundary —
        including a bulk-import tie-group larger than QUERY_PAGE_LIMIT — are
        never skipped by strict `created_at < created_before` pagination."""
        now = datetime.now(timezone.utc)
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
            _LifecycleDoc(id="split-0", type="note", tags=["ephemeral"], timestamp=t_split),
            _LifecycleDoc(id="split-1", type="note", tags=["ephemeral"], timestamp=t_split),
            _LifecycleDoc(id="split-2", type="note", tags=["ephemeral"], timestamp=t_split),
            *[
                _LifecycleDoc(
                    id=f"bulk-{i}",
                    type="note",
                    tags=["temp"],
                    timestamp=t_bulk,
                )
                for i in range(7)
            ],
            _LifecycleDoc(
                id="tail-ephemeral",
                type="note",
                tags=["scratch"],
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
        lifecycle.QUERY_PAGE_LIMIT = 4  # MAX_QUERY_PAGES=5 -> max_total_limit=20 covers all 13 rows

        with patch("src.knowledge_graph_lifecycle.datetime") as mock_dt:
            mock_dt.now.return_value = now.replace(tzinfo=None)
            mock_dt.fromisoformat = datetime.fromisoformat
            summary = await lifecycle.run_cleanup(dry_run=False)

        expected_archived = [
            "split-0",
            "split-1",
            "split-2",
            *[f"bulk-{i}" for i in range(7)],
            "tail-ephemeral",
        ]
        actual_archived = [call.args[0] for call in graph.update_discovery.await_args_list]
        assert actual_archived == expected_archived
        assert summary["ephemeral_archived"] == 11

    @pytest.mark.asyncio
    async def test_query_status_candidates_hard_caps_at_5000_rows_across_timestamp_ties(self):
        """999 newer rows followed by 5,000 rows sharing one timestamp must return
        at most 5,000 candidates (MAX_QUERY_PAGES * QUERY_PAGE_LIMIT), never 5,999."""
        now = datetime.now(timezone.utc)
        tie_ts = (now - timedelta(days=20)).isoformat()

        newer_rows = [
            _LifecycleDoc(
                id=f"newer-{i}",
                type="note",
                timestamp=(now - timedelta(seconds=i + 1)).isoformat(),
            )
            for i in range(999)
        ]
        tie_rows = [
            _LifecycleDoc(
                id=f"tie-{i}",
                type="note",
                timestamp=tie_ts,
            )
            for i in range(5000)
        ]
        all_rows = newer_rows + tie_rows
        assert len(all_rows) == 5999

        # Precompute parsed timestamps once so 5,999-row mock slices run in <10ms
        row_dts = [datetime.fromisoformat(r.timestamp) for r in all_rows]

        async def _strict_lt_query(status=None, limit=1000, created_before=None):
            if status != "open":
                return []
            if created_before is None:
                return all_rows[:limit]
            out = []
            for r, dt in zip(all_rows, row_dts):
                if dt < created_before:
                    out.append(r)
                    if len(out) >= limit:
                        break
            return out

        graph = AsyncMock()
        graph.query = AsyncMock(side_effect=_strict_lt_query)
        lifecycle = KnowledgeGraphLifecycle(graph=graph)

        candidates = await lifecycle._query_status_candidates(graph, "open")
        assert len(candidates) == 5000
        assert len({c.id for c in candidates}) == 5000
