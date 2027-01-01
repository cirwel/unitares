"""
Tests for knowledge graph audit functionality.

Tests run_kg_audit() scoring/bucketing logic and the MCP handler wrapper.
"""

import json
import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Dict, List, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))


def _make_discovery(
    id: str = "disc-1",
    summary: str = "Test discovery",
    type: str = "note",
    status: str = "open",
    agent_id: str = "agent-1",
    tags: List[str] = None,
    age_days: int = 0,
    updated_days_ago: int = None,
    responses_from: List[str] = None,
    related_to: List[str] = None,
) -> SimpleNamespace:
    """Create a mock discovery node."""
    now = datetime.now()
    created = now - timedelta(days=age_days)
    updated = now - timedelta(days=(updated_days_ago if updated_days_ago is not None else age_days))
    return SimpleNamespace(
        id=id,
        summary=summary,
        type=type,
        status=status,
        agent_id=agent_id,
        tags=tags or [],
        timestamp=created.isoformat(),
        updated_at=updated.isoformat(),
        resolved_at=None,
        responses_from=responses_from or [],
        related_to=related_to or [],
    )


def _make_mock_graph(discoveries_by_status: Dict[str, list] = None):
    """Create a mock knowledge graph that returns discoveries by status."""
    if discoveries_by_status is None:
        discoveries_by_status = {"open": [], "resolved": [], "archived": []}

    async def mock_query(status=None, limit=None):
        return discoveries_by_status.get(status, [])

    graph = AsyncMock()
    graph.query = mock_query
    return graph


async def _mock_get_graph(graph):
    """Async factory returning mock graph, for patching get_knowledge_graph."""
    return graph


# =============================================================================
# Tests: _score_discovery
# =============================================================================

class TestScoreDiscovery:
    """Tests for the staleness scoring function."""

    def test_healthy_recent_entry(self):
        """Entry created 2 days ago should be 'healthy'."""
        from src.knowledge_graph_lifecycle import _score_discovery, KnowledgeGraphLifecycle
        d = _make_discovery(age_days=2)
        lifecycle = KnowledgeGraphLifecycle()
        result = _score_discovery(d, lifecycle)
        assert result["bucket"] == "healthy"
        assert result["age_days"] == 2

    def test_healthy_with_responses(self):
        """Entry with responses should be 'healthy' regardless of age."""
        from src.knowledge_graph_lifecycle import _score_discovery, KnowledgeGraphLifecycle
        d = _make_discovery(age_days=20, responses_from=["agent-2"])
        lifecycle = KnowledgeGraphLifecycle()
        result = _score_discovery(d, lifecycle)
        assert result["bucket"] == "healthy"

    def test_healthy_with_related_links(self):
        """Entry with related_to links should be 'healthy' regardless of age.

        Related-to is a structural anchor — entries cited via related_to are
        load-bearing even without replies. Symmetric with responses_from.
        """
        from src.knowledge_graph_lifecycle import _score_discovery, KnowledgeGraphLifecycle
        d = _make_discovery(age_days=60, related_to=["disc-anchor"])
        lifecycle = KnowledgeGraphLifecycle()
        result = _score_discovery(d, lifecycle)
        assert result["bucket"] == "healthy"

    def test_aging_entry(self):
        """Entry 10 days old with no activity should be 'aging'."""
        from src.knowledge_graph_lifecycle import _score_discovery, KnowledgeGraphLifecycle
        d = _make_discovery(age_days=10)
        lifecycle = KnowledgeGraphLifecycle()
        result = _score_discovery(d, lifecycle)
        assert result["bucket"] == "aging"

    def test_stale_entry(self):
        """Entry 20 days old with no activity should be 'stale'."""
        from src.knowledge_graph_lifecycle import _score_discovery, KnowledgeGraphLifecycle
        d = _make_discovery(age_days=20)
        lifecycle = KnowledgeGraphLifecycle()
        result = _score_discovery(d, lifecycle)
        assert result["bucket"] == "stale"

    def test_archive_candidate(self):
        """Entry 45 days old should be 'candidate_for_archive'."""
        from src.knowledge_graph_lifecycle import _score_discovery, KnowledgeGraphLifecycle
        d = _make_discovery(age_days=45)
        lifecycle = KnowledgeGraphLifecycle()
        result = _score_discovery(d, lifecycle)
        assert result["bucket"] == "candidate_for_archive"

    def test_permanent_always_healthy(self):
        """Permanent-type entries should always be 'healthy' regardless of age.

        This test used to pass `type="architecture_decision"`, which is not a
        value DiscoveryType can hold — the storable type is
        `architectural_decision`. It passed because PERMANENT_TYPES carried the
        same misspelling, so the test agreed with the bug and protected it: the
        assertion "permanent types stay healthy" was true of a string no
        discovery could ever have, while every real architectural decision aged
        into candidate_for_archive.
        """
        from src.knowledge_graph_lifecycle import _score_discovery, KnowledgeGraphLifecycle
        d = _make_discovery(age_days=90, type="architectural_decision")
        lifecycle = KnowledgeGraphLifecycle()
        result = _score_discovery(d, lifecycle)
        assert result["bucket"] == "healthy"

    def test_permanent_tag_always_healthy(self):
        """Entries tagged 'permanent' should always be 'healthy'."""
        from src.knowledge_graph_lifecycle import _score_discovery, KnowledgeGraphLifecycle
        d = _make_discovery(age_days=60, tags=["permanent"])
        lifecycle = KnowledgeGraphLifecycle()
        result = _score_discovery(d, lifecycle)
        assert result["bucket"] == "healthy"

    def test_long_summary_is_bounded_and_marked_truncated(self):
        """Historical multi-KB summaries are bounded at a whitespace boundary."""
        from src.knowledge_graph_lifecycle import (
            AUDIT_SUMMARY_MAX_CHARS,
            KnowledgeGraphLifecycle,
            _score_discovery,
        )
        long_summary = " ".join(["verbose"] * 80)  # 639 chars
        d = _make_discovery(age_days=45, summary=long_summary)
        result = _score_discovery(d, KnowledgeGraphLifecycle())
        assert len(result["summary"]) <= AUDIT_SUMMARY_MAX_CHARS
        assert result["summary"].endswith("…")
        assert result["summary_truncated"] is True

    def test_long_summary_hard_cuts_when_no_late_whitespace_exists(self):
        """Long unbroken tokens (URLs/hashes) fall back to a hard cut at limit - 1 + ellipsis."""
        from src.knowledge_graph_lifecycle import (
            AUDIT_SUMMARY_MAX_CHARS,
            KnowledgeGraphLifecycle,
            _score_discovery,
        )
        # Early space at index 10 (< limit // 2), followed by a 300-char unbroken token.
        unbroken = "prefixword " + ("a" * 300)
        d = _make_discovery(age_days=45, summary=unbroken)
        result = _score_discovery(d, KnowledgeGraphLifecycle())
        assert len(result["summary"]) == AUDIT_SUMMARY_MAX_CHARS
        assert result["summary"] == unbroken[: AUDIT_SUMMARY_MAX_CHARS - 1] + "…"
        assert result["summary_truncated"] is True

    def test_long_summary_cuts_at_newline_or_unicode_whitespace_boundary(self):
        """Newlines and Unicode whitespace in the second half act as cut boundaries."""
        from src.knowledge_graph_lifecycle import (
            AUDIT_SUMMARY_MAX_CHARS,
            KnowledgeGraphLifecycle,
            _score_discovery,
        )
        summary = ("a" * 180) + "\n" + ("b" * 100)
        d = _make_discovery(age_days=45, summary=summary)
        result = _score_discovery(d, KnowledgeGraphLifecycle())
        assert result["summary"] == ("a" * 180) + "…"
        assert result["summary_truncated"] is True

        nbsp_summary = ("c" * 190) + "\u00a0" + ("d" * 100)
        d2 = _make_discovery(age_days=45, summary=nbsp_summary)
        result2 = _score_discovery(d2, KnowledgeGraphLifecycle())
        assert len(result2["summary"]) <= AUDIT_SUMMARY_MAX_CHARS
        assert result2["summary"] == ("c" * 190) + "…"
        assert result2["summary_truncated"] is True

    def test_short_summary_is_verbatim_including_whitespace(self):
        """Short summaries stay byte-for-byte verbatim (including newlines/double spaces) without a marker."""
        from src.knowledge_graph_lifecycle import KnowledgeGraphLifecycle, _score_discovery
        raw = "Line one\nLine  two\tindented"
        d = _make_discovery(age_days=45, summary=raw)
        result = _score_discovery(d, KnowledgeGraphLifecycle())
        assert result["summary"] == raw
        assert "summary_truncated" not in result

    def test_none_summary_coerces_to_empty_string(self):
        """Missing/None summary on a discovery node does not raise."""
        from src.knowledge_graph_lifecycle import KnowledgeGraphLifecycle, _score_discovery
        d = _make_discovery(age_days=45)
        d.summary = None
        result = _score_discovery(d, KnowledgeGraphLifecycle())
        assert result["summary"] == ""
        assert "summary_truncated" not in result


# =============================================================================
# Tests: run_kg_audit
# =============================================================================

class TestRunKgAudit:
    """Tests for the run_kg_audit() function."""

    @pytest.mark.asyncio
    async def test_audit_returns_structured_report(self):
        """Audit should return a report with required fields."""
        graph = _make_mock_graph({"open": [
            _make_discovery(id="d1", age_days=2),
            _make_discovery(id="d2", age_days=10),
            _make_discovery(id="d3", age_days=25),
        ]})

        with patch("src.knowledge_graph.get_knowledge_graph", new_callable=AsyncMock, return_value=graph):
            from src.knowledge_graph_lifecycle import run_kg_audit
            result = await run_kg_audit(scope="open")

        assert "timestamp" in result
        assert "buckets" in result
        assert "top_stale" in result
        assert "total_audited" in result
        assert result["total_audited"] == 3

    @pytest.mark.asyncio
    async def test_audit_bucket_counts(self):
        """Audit should correctly count entries per bucket."""
        discoveries = [
            _make_discovery(id="healthy1", age_days=1),
            _make_discovery(id="healthy2", age_days=5),
            _make_discovery(id="aging1", age_days=10),
            _make_discovery(id="stale1", age_days=20),
            _make_discovery(id="archive1", age_days=40),
        ]
        graph = _make_mock_graph({"open": discoveries})

        with patch("src.knowledge_graph.get_knowledge_graph", new_callable=AsyncMock, return_value=graph):
            from src.knowledge_graph_lifecycle import run_kg_audit
            result = await run_kg_audit(scope="open")

        assert result["buckets"]["healthy"] == 2
        assert result["buckets"]["aging"] == 1
        assert result["buckets"]["stale"] == 1
        assert result["buckets"]["candidate_for_archive"] == 1

    @pytest.mark.asyncio
    async def test_audit_top_n_stale(self):
        """Should return top_n stale entries sorted by staleness."""
        discoveries = [
            _make_discovery(id="s1", age_days=25),
            _make_discovery(id="s2", age_days=50),
            _make_discovery(id="s3", age_days=35),
            _make_discovery(id="h1", age_days=2),
        ]
        graph = _make_mock_graph({"open": discoveries})

        with patch("src.knowledge_graph.get_knowledge_graph", new_callable=AsyncMock, return_value=graph):
            from src.knowledge_graph_lifecycle import run_kg_audit
            result = await run_kg_audit(scope="open", top_n=2)

        assert len(result["top_stale"]) == 2
        # Most stale first
        assert result["top_stale"][0]["id"] == "s2"
        assert result["top_stale"][1]["id"] == "s3"

    @pytest.mark.asyncio
    async def test_audit_top_n_clamps_negative_without_breaking_serializer_overflow(self):
        """Negative top_n returns [] instead of Python negative slicing; top_n > 100 passes through
        so the shared MCP serializer emits its documented truncation marker."""
        from src.knowledge_graph_lifecycle import run_kg_audit

        discoveries = [
            _make_discovery(id=f"s{i}", age_days=40 + i)
            for i in range(115)
        ]
        graph = _make_mock_graph({"open": discoveries})

        with patch("src.knowledge_graph.get_knowledge_graph", new_callable=AsyncMock, return_value=graph):
            neg = await run_kg_audit(scope="open", top_n=-1)
            zero = await run_kg_audit(scope="open", top_n=0)
            over = await run_kg_audit(scope="open", top_n=120)

        assert neg["top_stale"] == []
        assert zero["top_stale"] == []
        assert len(over["top_stale"]) == 115

    @pytest.mark.asyncio
    async def test_audit_use_model_receives_bounded_summary(self):
        """Optional local-LLM prompt also uses the bounded summary."""
        from src.knowledge_graph_lifecycle import AUDIT_SUMMARY_MAX_CHARS, run_kg_audit

        long_summary = " ".join(["overflow"] * 100)
        graph = _make_mock_graph({
            "open": [_make_discovery(id="stale-long", age_days=45, summary=long_summary)],
        })

        with patch("src.knowledge_graph.get_knowledge_graph", new_callable=AsyncMock, return_value=graph), \
             patch("src.mcp_handlers.support.llm_delegation.call_local_llm",
                   new_callable=AsyncMock, return_value="ARCHIVE") as mock_llm:
            result = await run_kg_audit(use_model=True)

        assert len(result["top_stale"][0]["summary"]) <= AUDIT_SUMMARY_MAX_CHARS
        assert result["top_stale"][0]["summary_truncated"] is True
        prompt = mock_llm.call_args.kwargs["prompt"]
        assert long_summary not in prompt
        assert result["top_stale"][0]["summary"] in prompt

    @pytest.mark.asyncio
    async def test_audit_use_model_caps_prompt_entries_when_top_n_exceeds_serializer_cap(self):
        """Optional local-LLM prompt inspects at most AUDIT_MODEL_MAX_ENTRIES rows."""
        from src.knowledge_graph_lifecycle import AUDIT_MODEL_MAX_ENTRIES, run_kg_audit

        discoveries = [
            _make_discovery(id=f"entry-{i:03d}-id", age_days=40 + i, summary=f"Item {i}")
            for i in range(AUDIT_MODEL_MAX_ENTRIES + 20)
        ]
        graph = _make_mock_graph({"open": discoveries})

        with patch("src.knowledge_graph.get_knowledge_graph", new_callable=AsyncMock, return_value=graph), \
             patch("src.mcp_handlers.support.llm_delegation.call_local_llm",
                   new_callable=AsyncMock, return_value="OK") as mock_llm:
            result = await run_kg_audit(scope="open", top_n=AUDIT_MODEL_MAX_ENTRIES + 20, use_model=True)

        assert len(result["top_stale"]) == AUDIT_MODEL_MAX_ENTRIES + 20
        prompt = mock_llm.call_args.kwargs["prompt"]
        bullet_lines = [line for line in prompt.splitlines() if line.startswith("- [")]
        assert len(bullet_lines) == AUDIT_MODEL_MAX_ENTRIES

    @pytest.mark.asyncio
    async def test_audit_scope_all(self):
        """scope='all' should audit open + resolved + archived."""
        graph = _make_mock_graph({
            "open": [_make_discovery(id="o1", age_days=2)],
            "resolved": [_make_discovery(id="r1", age_days=5)],
            "archived": [_make_discovery(id="a1", age_days=10)],
        })

        with patch("src.knowledge_graph.get_knowledge_graph", new_callable=AsyncMock, return_value=graph):
            from src.knowledge_graph_lifecycle import run_kg_audit
            result = await run_kg_audit(scope="all")

        assert result["total_audited"] == 3

    @pytest.mark.asyncio
    async def test_audit_scope_by_agent(self):
        """scope='by_agent' should only include entries from that agent."""
        graph = _make_mock_graph({
            "open": [
                _make_discovery(id="mine", agent_id="agent-A", age_days=2),
                _make_discovery(id="theirs", agent_id="agent-B", age_days=5),
            ],
        })

        with patch("src.knowledge_graph.get_knowledge_graph", new_callable=AsyncMock, return_value=graph):
            from src.knowledge_graph_lifecycle import run_kg_audit
            result = await run_kg_audit(scope="by_agent", agent_id="agent-A")

        assert result["total_audited"] == 1

    @pytest.mark.asyncio
    async def test_audit_is_read_only(self):
        """Audit should never call update_discovery or any write method."""
        graph = _make_mock_graph({
            "open": [_make_discovery(id="d1", age_days=50)],
        })

        with patch("src.knowledge_graph.get_knowledge_graph", new_callable=AsyncMock, return_value=graph):
            from src.knowledge_graph_lifecycle import run_kg_audit
            await run_kg_audit(scope="open")

        # Ensure no writes happened
        graph.update_discovery.assert_not_called()

    @pytest.mark.asyncio
    async def test_audit_empty_graph(self):
        """Audit should handle empty knowledge graph gracefully."""
        graph = _make_mock_graph({"open": []})

        with patch("src.knowledge_graph.get_knowledge_graph", new_callable=AsyncMock, return_value=graph):
            from src.knowledge_graph_lifecycle import run_kg_audit
            result = await run_kg_audit()

        assert result["total_audited"] == 0
        assert result["top_stale"] == []
        assert all(v == 0 for v in result["buckets"].values())

    @pytest.mark.asyncio
    async def test_audit_use_model_calls_local_llm(self):
        """When use_model=True and stale entries exist, the internal local lane is used.

        Not the deprecated call_model handler: an audit about the graph is
        housekeeping, so it must not bill the caller's Energy.
        """
        graph = _make_mock_graph({
            "open": [_make_discovery(id="stale1", age_days=25)],
        })

        with patch("src.knowledge_graph.get_knowledge_graph", new_callable=AsyncMock, return_value=graph), \
             patch("src.mcp_handlers.support.llm_delegation.call_local_llm",
                   new_callable=AsyncMock, return_value="ARCHIVE: stale entry") as mock_llm, \
             patch("src.mcp_handlers.support.model_inference.handle_call_model",
                   new_callable=AsyncMock) as mock_call_model:
            from src.knowledge_graph_lifecycle import run_kg_audit
            result = await run_kg_audit(use_model=True)

        mock_llm.assert_called_once()
        mock_call_model.assert_not_called()
        # Under audit_knowledge_graph's 60s handler timeout, with executor slack.
        assert mock_llm.call_args.kwargs["timeout"] + 5 < 60
        assert result["model_assessment"] == "ARCHIVE: stale entry"

    @pytest.mark.asyncio
    async def test_audit_local_llm_unavailable_leaves_assessment_none(self):
        graph = _make_mock_graph({
            "open": [_make_discovery(id="stale1", age_days=25)],
        })

        with patch("src.knowledge_graph.get_knowledge_graph", new_callable=AsyncMock, return_value=graph), \
             patch("src.mcp_handlers.support.llm_delegation.call_local_llm",
                   new_callable=AsyncMock, return_value=None):
            from src.knowledge_graph_lifecycle import run_kg_audit
            result = await run_kg_audit(use_model=True)

        assert result["model_assessment"] is None
        assert result["total_audited"] == 1

    @pytest.mark.asyncio
    async def test_audit_use_model_false_skips_model(self):
        """When use_model=False, no model is invoked."""
        graph = _make_mock_graph({
            "open": [_make_discovery(id="stale1", age_days=25)],
        })

        with patch("src.knowledge_graph.get_knowledge_graph", new_callable=AsyncMock, return_value=graph):
            from src.knowledge_graph_lifecycle import run_kg_audit
            result = await run_kg_audit(use_model=False)

        assert result["model_assessment"] is None


# =============================================================================
# Tests: handle_audit_knowledge_graph (MCP handler)
class TestAuditExclusions:
    """exclude_types / exclude_tags shape top_stale before it is cut."""

    @staticmethod
    def _graph():
        mirrors = [
            _make_discovery(id=f"mirror-{i}", age_days=300 - i, tags=["source-claude-memory", "host"])
            for i in range(5)
        ]
        rules = [_make_discovery(id=f"rule-{i}", type="rule", age_days=200 - i) for i in range(3)]
        notes = [_make_discovery(id=f"note-{i}", age_days=100 - i) for i in range(2)]
        return _make_mock_graph({"open": mirrors + rules + notes})

    @staticmethod
    async def _audit(graph, **kwargs):
        with patch("src.knowledge_graph.get_knowledge_graph", new_callable=AsyncMock, return_value=graph):
            from src.knowledge_graph_lifecycle import run_kg_audit
            return await run_kg_audit(scope="open", **kwargs)

    @pytest.mark.asyncio
    async def test_without_exclusions_old_rows_fill_the_list(self):
        result = await self._audit(self._graph(), top_n=3)
        assert [e["id"] for e in result["top_stale"]] == ["mirror-0", "mirror-1", "mirror-2"]
        assert result["top_stale_matching_total"] == 10
        assert result["top_stale_truncated"] is True
        # Always present, so a caller can tell this server reads exclusions.
        assert result["top_stale_exclusions"] == {
            "excluded_count": 0, "applied_types": [], "applied_tags": [],
        }

    @pytest.mark.asyncio
    async def test_exclusions_apply_before_the_cut(self):
        """The rows behind the excluded ones are reached, however short the list."""
        result = await self._audit(
            self._graph(), top_n=3,
            exclude_types=["Rule"], exclude_tags=["source-*-memory"],
        )
        assert [e["id"] for e in result["top_stale"]] == ["note-0", "note-1"]
        assert result["top_stale_matching_total"] == 2
        assert result["top_stale_truncated"] is False
        assert result["top_stale_exclusions"] == {
            "excluded_count": 8, "applied_types": ["rule"], "applied_tags": ["source-*-memory"],
        }

    @pytest.mark.asyncio
    async def test_counts_add_up_and_buckets_still_include_excluded_rows(self):
        graph = self._graph()
        plain = await self._audit(graph, top_n=3)
        filtered = await self._audit(
            graph, top_n=1, exclude_types=["rule"], exclude_tags=["source-*-memory", "host"],
        )
        assert filtered["buckets"] == plain["buckets"]
        assert filtered["total_audited"] == plain["total_audited"] == 10
        # A row matching two filters is counted once.
        assert filtered["top_stale_exclusions"]["excluded_count"] == 8
        assert (
            filtered["top_stale_matching_total"]
            + filtered["top_stale_exclusions"]["excluded_count"]
            == filtered["buckets"]["stale"] + filtered["buckets"]["candidate_for_archive"]
        )
        assert filtered["top_stale_truncated"] is True

    @pytest.mark.asyncio
    async def test_exact_tag_and_wildcard_tag(self):
        graph = _make_mock_graph({"open": [
            _make_discovery(id="exact", age_days=90, tags=["operator-decision"]),
            _make_discovery(id="near", age_days=80, tags=["operator-decision-pending"]),
            _make_discovery(id="hermes", age_days=70, tags=["hermes-memory-mirror"]),
            _make_discovery(id="codex", age_days=60, tags=["Source-Codex-Memory"]),
        ]})
        result = await self._audit(
            graph, top_n=10, exclude_tags=["operator-decision", "source-*-memory"]
        )
        assert [e["id"] for e in result["top_stale"]] == ["near", "hermes"]

    @pytest.mark.parametrize("pattern, tag, expected", [
        ("source-*-memory", "source-claude-memory", True),
        ("source-*-memory", "source--memory", True),
        ("source-*-memory", "source-memory", False),
        ("source-*-memory", "xsource-a-memory", False),
        ("source-*-memory", "source-a-memory-x", False),
        ("a*b*c", "a-b-b-c", True),
        ("a*b*c", "acb", False),
        ("*-memory", "claude-memory", True),
        ("slug-*", "slug-", True),
        ("a?c*", "abc", False),
        ("a?c*", "a?cd", True),
        ("x[1]*", "x1", False),
        ("x[1]*", "x[1]y", True),
        ("a.c*", "abc", False),
        ("ab*ab", "ab", False),
        ("ab*ab", "abab", True),
    ])
    def test_star_is_the_only_wildcard_and_matches_a_whole_tag(self, pattern, tag, expected):
        from src.knowledge_graph_lifecycle import _star_match
        assert _star_match(pattern, tag) is expected

    def test_matching_a_long_tag_against_many_stars_is_quick(self):
        import time
        from src.knowledge_graph_lifecycle import _star_match
        started = time.perf_counter()
        assert _star_match("a*" * 60 + "b", "a" * 128) is False
        assert time.perf_counter() - started < 0.5

    @pytest.mark.parametrize("name, bad", [
        ("exclude_types", "rule"),
        ("exclude_types", {"rule": 1}),
        ("exclude_types", ["rule", 3]),
        ("exclude_types", ["rule", "  "]),
        ("exclude_types", ["x" * 129]),
        ("exclude_types", [f"t{i}" for i in range(51)]),
        ("exclude_types", ["ru*"]),
        ("exclude_tags", "source-*-memory"),
        ("exclude_tags", [None]),
        ("exclude_tags", [""]),
        ("exclude_tags", ["*"]),
        ("exclude_tags", ["***"]),
        ("exclude_tags", [" * "]),
        ("exclude_tags", [f"t{i}" for i in range(51)]),
    ])
    @pytest.mark.asyncio
    async def test_an_unusable_exclusion_is_refused_not_dropped(self, name, bad):
        from src.knowledge_graph_lifecycle import AuditExclusionError
        with pytest.raises(AuditExclusionError):
            await self._audit(self._graph(), top_n=3, **{name: bad})

    @pytest.mark.asyncio
    async def test_empty_or_absent_exclusions_exclude_nothing(self):
        for value in (None, [], ()):
            result = await self._audit(
                self._graph(), top_n=3, exclude_types=value, exclude_tags=value
            )
            assert result["top_stale_matching_total"] == 10
            assert result["top_stale_exclusions"]["excluded_count"] == 0

    @pytest.mark.asyncio
    async def test_values_are_normalized_and_repeated_stars_collapse(self):
        result = await self._audit(
            self._graph(), top_n=10,
            exclude_types=[" Rule ", "rule"], exclude_tags=["SOURCE-**-memory"],
        )
        assert result["top_stale_exclusions"] == {
            "excluded_count": 8, "applied_types": ["rule"], "applied_tags": ["source-*-memory"],
        }

    @pytest.mark.asyncio
    async def test_rows_with_malformed_tags_are_not_excluded_and_do_not_raise(self):
        odd = _make_discovery(id="odd", age_days=90)
        odd.tags = [None, 5]
        untyped = _make_discovery(id="untyped", age_days=80)
        untyped.type = None
        result = await self._audit(
            _make_mock_graph({"open": [odd, untyped]}),
            top_n=10, exclude_types=["rule"], exclude_tags=["a*"],
        )
        assert [e["id"] for e in result["top_stale"]] == ["odd", "untyped"]

    @staticmethod
    async def _handle(arguments, graph=None, audit=None):
        from src.mcp_handlers.knowledge.handlers import handle_audit_knowledge_graph
        with patch("src.mcp_handlers.context.get_context_resolved_agent_id",
                   return_value="test-agent"):
            if audit is not None:
                with patch("src.knowledge_graph_lifecycle.run_kg_audit", audit):
                    result = await handle_audit_knowledge_graph(arguments)
            else:
                with patch("src.knowledge_graph.get_knowledge_graph",
                           new_callable=AsyncMock, return_value=graph):
                    result = await handle_audit_knowledge_graph(arguments)
        return json.loads(result[0].text if hasattr(result[0], "text") else result[0])

    @pytest.mark.asyncio
    async def test_handler_passes_exclusions_through(self):
        mock_audit = AsyncMock(return_value={
            "timestamp": "", "scope": "open", "total_audited": 0,
            "buckets": {}, "top_stale": [], "model_assessment": None, "thresholds": {},
        })
        await self._handle({
            "scope": "open", "top_n": 100,
            "exclude_types": ["rule"], "exclude_tags": ["source-*-memory"],
        }, audit=mock_audit)
        assert mock_audit.call_args.kwargs["exclude_types"] == ["rule"]
        assert mock_audit.call_args.kwargs["exclude_tags"] == ["source-*-memory"]

    @pytest.mark.asyncio
    async def test_handler_refuses_an_unusable_exclusion(self):
        parsed = await self._handle(
            {"scope": "open", "exclude_tags": ["*"]}, graph=self._graph()
        )
        assert parsed.get("success") is False
        assert "Invalid audit exclusion" in parsed.get("error", "")
        assert "audit" not in parsed

    @pytest.mark.asyncio
    async def test_handler_marks_truncation_by_the_serializer_cap(self):
        """Asked for more than the response can carry, the list is cut again
        after the audit's own cut; the flag has to say so."""
        graph = _make_mock_graph({"open": [
            _make_discovery(id=f"n{i}", age_days=400 - i) for i in range(130)
        ]})
        parsed = await self._handle({"scope": "open", "top_n": 500}, graph=graph)
        audit = parsed["audit"]
        assert audit["top_stale_matching_total"] == 130
        assert audit["top_stale_truncated"] is True
        assert sum(1 for e in audit["top_stale"] if isinstance(e, dict)) == 100

        parsed = await self._handle({"scope": "open", "top_n": 100}, graph=_make_mock_graph({
            "open": [_make_discovery(id=f"n{i}", age_days=400 - i) for i in range(100)]
        }))
        assert parsed["audit"]["top_stale_truncated"] is False

    def test_schema_declares_the_exclusions_for_audit(self):
        from src.mcp_handlers.schemas.knowledge import KnowledgeParams
        params = KnowledgeParams(
            action="audit", exclude_types=["rule"], exclude_tags=["source-*-memory"]
        )
        assert params.exclude_types == ["rule"]
        assert params.exclude_tags == ["source-*-memory"]
        with pytest.raises(Exception):
            KnowledgeParams(action="audit", exclude_types=[f"t{i}" for i in range(51)])
        with pytest.raises(Exception):
            KnowledgeParams(action="audit", exclude_tags="source-*-memory")


# =============================================================================

class TestHandleAuditKnowledgeGraph:
    """Tests for the MCP handler wrapper."""

    @pytest.fixture(autouse=True)
    def _bound_caller(self):
        # Audit refuses an unbound call under strict identity.
        with patch(
            "src.mcp_handlers.context.get_context_resolved_agent_id",
            return_value="test-agent",
        ):
            yield

    @pytest.mark.asyncio
    async def test_handler_returns_success(self):
        """Handler should return success response with audit data."""
        mock_audit = {
            "timestamp": "2026-01-01T00:00:00",
            "scope": "open",
            "total_audited": 5,
            "buckets": {"healthy": 3, "aging": 1, "stale": 1, "candidate_for_archive": 0},
            "top_stale": [],
            "model_assessment": None,
            "thresholds": {"healthy_days": 7, "aging_days": 14, "stale_days": 30},
        }

        with patch("src.knowledge_graph_lifecycle.run_kg_audit",
                   new_callable=AsyncMock, return_value=mock_audit):
            from src.mcp_handlers.knowledge.handlers import handle_audit_knowledge_graph
            result = await handle_audit_knowledge_graph({"scope": "open"})

        # Parse response
        text = result[0].text if hasattr(result[0], "text") else result[0]
        parsed = json.loads(text)
        assert parsed.get("success") is True or "audit" in parsed
        assert "audit" in parsed

    @pytest.mark.asyncio
    async def test_handler_passes_params_correctly(self):
        """Handler should pass scope, top_n, use_model to run_kg_audit."""
        with patch("src.knowledge_graph_lifecycle.run_kg_audit",
                   new_callable=AsyncMock, return_value={
                       "timestamp": "", "scope": "all", "total_audited": 0,
                       "buckets": {}, "top_stale": [], "model_assessment": None,
                       "thresholds": {},
                   }) as mock_audit:
            from src.mcp_handlers.knowledge.handlers import handle_audit_knowledge_graph
            # The caller is bound as test-agent; an unproven agent_id is refused.
            with patch("src.mcp_handlers.context.get_context_resolved_agent_id",
                       return_value="test-agent"):
                await handle_audit_knowledge_graph({
                    "scope": "all",
                    "top_n": "5",
                    "use_model": "true",
                    "agent_id": "test-agent",
                })

        mock_audit.assert_called_once_with(
            scope="all",
            top_n=5,
            use_model=True,
            agent_id="test-agent",
            exclude_types=None,
            exclude_tags=None,
        )

    @pytest.mark.asyncio
    async def test_handler_uses_defaults_for_schema_none_values(self):
        """Unified-tool optional ``None`` values must not erase defaults.

        ``KnowledgeParams.model_dump()`` includes every optional field with a
        value of ``None``.  The MCP path therefore passes ``top_n=None`` even
        when the caller omits it; ``dict.get("top_n", 10)`` does not apply its
        fallback in that case and used to crash at ``int(None)``.
        """
        from src.mcp_handlers.schemas.knowledge import KnowledgeParams

        arguments = KnowledgeParams(action="audit").model_dump()
        mock_audit_result = {
            "timestamp": "",
            "scope": "open",
            "total_audited": 0,
            "buckets": {},
            "top_stale": [],
            "model_assessment": None,
            "thresholds": {},
        }
        with patch(
            "src.knowledge_graph_lifecycle.run_kg_audit",
            new_callable=AsyncMock,
            return_value=mock_audit_result,
        ) as mock_audit:
            from src.mcp_handlers.knowledge.handlers import handle_audit_knowledge_graph

            result = await handle_audit_knowledge_graph(arguments)

        text = result[0].text if hasattr(result[0], "text") else result[0]
        parsed = json.loads(text)
        assert parsed["success"] is True
        mock_audit.assert_called_once_with(
            scope="open",
            top_n=10,
            use_model=False,
            agent_id=None,
            exclude_types=None,
            exclude_tags=None,
        )

    @pytest.mark.asyncio
    async def test_handler_returns_error_on_failure(self):
        """Handler should return error response on exception."""
        with patch("src.knowledge_graph_lifecycle.run_kg_audit",
                   new_callable=AsyncMock, side_effect=RuntimeError("Graph unavailable")):
            from src.mcp_handlers.knowledge.handlers import handle_audit_knowledge_graph
            result = await handle_audit_knowledge_graph({})

        text = result[0].text if hasattr(result[0], "text") else result[0]
        parsed = json.loads(text)
        assert parsed["success"] is False
        assert "Graph unavailable" in parsed["error"]
