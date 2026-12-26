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
from types import SimpleNamespace
from unittest.mock import patch, MagicMock, AsyncMock, PropertyMock
from datetime import datetime
from dataclasses import dataclass, field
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


def strong_signature(agent_uuid: str) -> Dict[str, Any]:
    """Proof-aware identity signature used by KG response regression tests."""
    assurance = {
        "tier": "strong",
        "score": 1.0,
        "session_source": "continuity_token",
        "caller_proven": True,
    }
    return {
        "uuid": agent_uuid,
        "agent_id": "test_agent_opus",
        "structured_agent_id": "test_agent_opus",
        "display_name": "TestAgent",
        "identity_assurance": assurance,
        "identity_context": {
            "schema": "s22.identity_response.v1",
            "identity_assurance": assurance,
        },
    }


def test_anonymous_writer_pseudonym_is_keyed_and_stable(monkeypatch):
    """Session-derived writer IDs use deterministic keyed pseudonyms."""
    from src.mcp_handlers.knowledge.handlers import (
        _pseudonymize_anonymous_writer_source,
    )

    monkeypatch.setenv(
        "UNITARES_CONTINUITY_TOKEN_SECRET",
        "test-anonymous-writer-secret",
    )
    first = _pseudonymize_anonymous_writer_source("session-sensitive-value")
    repeated = _pseudonymize_anonymous_writer_source("session-sensitive-value")
    different = _pseudonymize_anonymous_writer_source("another-session")

    assert first == repeated
    assert first != different
    assert len(first) == 12
    assert "session" not in first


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
    with patch("src.mcp_handlers.context.get_context_agent_id", return_value=None), \
         patch("src.mcp_handlers.shared.get_mcp_server", return_value=mock_mcp_server), \
         patch("src.mcp_handlers.knowledge.handlers.mcp_server", mock_mcp_server), \
         patch("src.mcp_handlers.knowledge.mutation_helpers.mcp_server", mock_mcp_server), \
         patch("src.mcp_handlers.knowledge.handlers.get_knowledge_graph", new_callable=AsyncMock, return_value=mock_graph), \
         patch("src.mcp_handlers.knowledge.mutation_helpers.get_knowledge_graph", new_callable=AsyncMock, return_value=mock_graph), \
         patch("src.mcp_handlers.knowledge.handlers.record_ms"):
        yield mock_mcp_server, mock_graph


@pytest.fixture
def registered_agent(mock_mcp_server):
    """Register a test agent in the mock server's metadata and bind it.

    Uses a valid UUID4 as the key so require_registered_agent can find it
    via direct UUID lookup in agent_metadata.

    Tests that take this fixture write as the registered agent itself, so the
    agent is also this call's RESOLVED binding (``get_context_resolved_agent_id``),
    which is what identity resolution stamps for a bound caller. Under strict
    identity a knowledge write naming an agent_id with no resolved binding is
    refused as unproven, so a test that means an UNBOUND named writer must not
    take this fixture and must say so itself.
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
    with patch(
        "src.mcp_handlers.context.get_context_resolved_agent_id",
        return_value=agent_uuid,
    ):
        yield agent_uuid


# ============================================================================
# handle_store_knowledge_graph
# ============================================================================

class TestStoreKnowledgeGraph:

    @pytest.mark.asyncio
    async def test_store_happy_path(self, patch_common, registered_agent):
        """Store a single discovery successfully."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        result = await handle_store_knowledge_graph({
            "agent_id": registered_agent,
            "summary": "Found a caching bug",
            "discovery_type": "bug_found",
            "tags": ["cache", "perf"],
            "severity": "medium",
        })

        data = parse_result(result)
        assert data["success"] is True
        assert "discovery_id" in data
        assert "Discovery stored" in data["message"]
        mock_graph.add_discovery.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_store_preserves_writer_confidence_without_coherence_clamp(
        self, patch_common, registered_agent
    ):
        """Legacy ODE feedback cannot cap confidence in shared knowledge."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        mock_mcp_server.monitors[registered_agent] = SimpleNamespace(
            state=SimpleNamespace(coherence=0.1)
        )
        result = await handle_store_knowledge_graph({
            "agent_id": registered_agent,
            "summary": "Outcome-backed federation finding",
            "confidence": 0.95,
        })

        data = parse_result(result)
        assert data["success"] is True
        discovery = mock_graph.add_discovery.await_args.args[0]
        assert discovery.confidence == 0.95
        assert discovery.provenance["confidence_authority"] == {
            "schema": "knowledge.confidence.authority.v2",
            "source": "writer_supplied",
            "validation": "range_only",
            "legacy_coherence_clamp": "retired",
            "coherence_used": False,
        }
        assert "confidence_clamped" not in discovery.provenance

    @pytest.mark.asyncio
    async def test_store_agent_block_reuses_agent_signature_assurance(
        self, patch_common, registered_agent
    ):
        """Top-level KG agent proof must not contradict agent_signature (#1049)."""
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        signature = strong_signature(registered_agent)
        with patch(
            "src.mcp_handlers.support.agent_auth.compute_agent_signature",
            return_value=signature,
        ):
            result = await handle_store_knowledge_graph({
                "agent_id": registered_agent,
                "summary": "Identity assurance regression",
            })

        data = parse_result(result)
        assert data["success"] is True
        assert data["agent"]["uuid"] == data["agent_signature"]["uuid"]
        assert (
            data["agent"]["identity_assurance"]
            == data["agent_signature"]["identity_assurance"]
        )

    @pytest.mark.asyncio
    async def test_store_missing_summary(self, patch_common, registered_agent):
        """Store fails when summary is missing."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        result = await handle_store_knowledge_graph({
            "agent_id": registered_agent,
            "discovery_type": "insight",
        })

        data = parse_result(result)
        assert data["success"] is False
        assert "summary" in data["error"].lower() or "missing" in data["error"].lower()

    @pytest.mark.asyncio
    async def test_store_rejects_toolcall_markup_in_content(self, patch_common, registered_agent):
        """KG 2026-06-13 footgun: a write whose content absorbed tool-call markup
        (because the harness folded the `tags` arg into it and tags arrived empty)
        must be rejected loudly, not stored as a corrupt, unsearchable row."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        result = await handle_store_knowledge_graph({
            "agent_id": registered_agent,
            "summary": "A real finding",
            "content": 'details here <parameter name="tags">["a","b"]</parameter>',
            # tags arrived empty because they were folded into content above
        })

        data = parse_result(result)
        assert data["success"] is False
        assert data["error_code"] == "degenerate_write_rejected"
        mock_graph.add_discovery.assert_not_awaited()
        # Recovery names the matched marker and the contamination workaround.
        recovery = json.dumps(data.get("recovery", {}))
        assert "contaminated" in recovery
        assert "parameter name" in recovery

    @pytest.mark.asyncio
    async def test_store_rejects_toolcall_markup_in_summary(self, patch_common, registered_agent):
        """The same guard covers the summary field."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        result = await handle_store_knowledge_graph({
            "agent_id": registered_agent,
            "summary": "Finding </invoke>",
        })

        data = parse_result(result)
        assert data["success"] is False
        assert data["error_code"] == "degenerate_write_rejected"
        mock_graph.add_discovery.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_store_allows_brackets_and_angle_text_in_prose(self, patch_common, registered_agent):
        """Low false-positive: legit prose with JSON-ish brackets or comparison
        operators (not tool-call markup) must still store."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        result = await handle_store_knowledge_graph({
            "agent_id": registered_agent,
            "summary": "Config takes a list like [\"a\", \"b\"] and x < y holds",
            "content": "Saw payload {\"tags\": [\"x\"]} and a<b in the diff — all fine.",
            "tags": ["config"],
        })

        data = parse_result(result)
        assert data["success"] is True
        mock_graph.add_discovery.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_store_defaults_to_note_type(self, patch_common, registered_agent):
        """Discovery type defaults to 'note' when not specified."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        result = await handle_store_knowledge_graph({
            "agent_id": registered_agent,
            "summary": "Quick note about something",
        })

        data = parse_result(result)
        assert data["success"] is True
        # The stored discovery should have type "note"
        call_args = mock_graph.add_discovery.call_args
        discovery = call_args[0][0]
        assert discovery.type == "note"

    @pytest.mark.asyncio
    async def test_store_defaults_null_discovery_type_to_note(
        self, patch_common, registered_agent
    ):
        """A present discovery_type=None is the same as omitting the field."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        result = await handle_store_knowledge_graph({
            "agent_id": registered_agent,
            "summary": "Quick note about something",
            "discovery_type": None,
        })

        data = parse_result(result)
        assert data["success"] is True
        discovery = mock_graph.add_discovery.call_args[0][0]
        assert discovery.type == "note"

    @pytest.mark.asyncio
    async def test_store_accepts_bug_alias(self, patch_common, registered_agent):
        """Shorthand discovery_type='bug' normalizes to bug_found."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        result = await handle_store_knowledge_graph({
            "agent_id": registered_agent,
            "summary": "Found issue in auth middleware",
            "discovery_type": "bug",
        })

        data = parse_result(result)
        assert data["success"] is True
        call_args = mock_graph.add_discovery.call_args
        discovery = call_args[0][0]
        assert discovery.type == "bug_found"

    @pytest.mark.asyncio
    async def test_store_truncates_long_summary(self, patch_common, registered_agent):
        """Long summaries are truncated at MAX_SUMMARY_LEN."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph
        from src.mcp_handlers.knowledge.limits import MAX_SUMMARY_LEN

        long_summary = "A" * (MAX_SUMMARY_LEN + 100)
        result = await handle_store_knowledge_graph({
            "agent_id": registered_agent,
            "summary": long_summary,
        })

        data = parse_result(result)
        assert data["success"] is True
        assert "_truncated" in data
        assert "summary" in data["_truncated"]

    @pytest.mark.asyncio
    async def test_store_truncates_long_details(self, patch_common, registered_agent):
        """Long details are truncated at MAX_DETAILS_LEN."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph
        from src.mcp_handlers.knowledge.limits import MAX_DETAILS_LEN

        long_details = "B" * (MAX_DETAILS_LEN + 500)
        result = await handle_store_knowledge_graph({
            "agent_id": registered_agent,
            "summary": "Test",
            "details": long_details,
        })

        data = parse_result(result)
        assert data["success"] is True
        assert "_truncated" in data
        assert "details" in data["_truncated"]
        assert f"{MAX_DETAILS_LEN} char limit" in data["_tip"]

    @pytest.mark.asyncio
    async def test_store_with_related_discoveries(self, patch_common, registered_agent):
        """Similar discoveries are linked when auto_link_related is True."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        similar = make_discovery(id="related-1", summary="Related item")
        mock_graph.find_similar = AsyncMock(return_value=[similar])

        result = await handle_store_knowledge_graph({
            "agent_id": registered_agent,
            "summary": "Something related",
            "auto_link_related": True,
        })

        data = parse_result(result)
        assert data["success"] is True
        assert "related_discoveries" in data
        assert len(data["related_discoveries"]) == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("flag", [None, "true", "1"])
    async def test_store_links_when_flag_unset_null_or_truthy_string(
        self, patch_common, registered_agent, flag
    ):
        """An unsent flag reaches the handler as None after params validation.

        validate_params merges the Pydantic model's dump back into the
        arguments, and the store schema defaults auto_link_related to None, so
        a store that never mentioned the flag used to skip linking entirely.
        """
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        mock_graph.find_similar = AsyncMock(return_value=[make_discovery(id="related-1")])
        result = await handle_store_knowledge_graph({
            "agent_id": registered_agent,
            "summary": "Something related",
            "auto_link_related": flag,
        })

        data = parse_result(result)
        assert data["success"] is True
        mock_graph.find_similar.assert_awaited()
        assert [d["id"] for d in data["related_discoveries"]] == ["related-1"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("flag", [False, "false", "0"])
    async def test_store_skips_linking_only_when_explicitly_false(
        self, patch_common, registered_agent, flag
    ):
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        mock_graph.find_similar = AsyncMock(return_value=[make_discovery(id="related-1")])
        result = await handle_store_knowledge_graph({
            "agent_id": registered_agent,
            "summary": "No linking",
            "auto_link_related": flag,
        })

        assert parse_result(result)["success"] is True
        mock_graph.find_similar.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_validated_store_arguments_still_link(self):
        """The real validation step: what it hands the store handler must link."""
        from src.mcp_handlers.knowledge.handlers import _auto_link_requested
        from src.mcp_handlers.middleware.params_step import validate_params

        _name, arguments, _ctx = await validate_params(
            "knowledge",
            {"action": "store", "summary": "Validated store"},
            SimpleNamespace(),
        )
        # The dump carries the unsent flag as a present None ...
        assert "auto_link_related" in arguments and arguments["auto_link_related"] is None
        # ... which must still mean "link".
        assert _auto_link_requested(arguments.get("auto_link_related")) is True

    @pytest.mark.asyncio
    async def test_store_auto_link_excludes_rollup_rows(self, patch_common, registered_agent):
        """Auto-linking drops system-generated topic_rollup rows (#44 follow-up).

        A rollup is a summary OF discoveries, not a peer; linking a fresh write to
        one would pollute related_to edges and let rollups accrete inbound peer
        edges. find_similar has no rollup awareness, so the store handler filters.
        """
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        real = make_discovery(id="2026-06-04T00:00:00", summary="Real peer")
        rollup = make_discovery(id="rollup::auth", type="topic_rollup", summary="[rollup] auth")
        mock_graph.find_similar = AsyncMock(return_value=[real, rollup])

        captured = {}
        orig_add = mock_graph.add_discovery

        async def _capture(node, **kwargs):
            captured["related_to"] = list(node.related_to or [])
            return await orig_add(node) if orig_add else None

        mock_graph.add_discovery = AsyncMock(side_effect=_capture)

        result = await handle_store_knowledge_graph({
            "agent_id": registered_agent,
            "summary": "Something related",
            "auto_link_related": True,
        })

        data = parse_result(result)
        assert data["success"] is True
        # The rollup is excluded from both the stored edges and the surfaced set.
        assert "rollup::auth" not in captured.get("related_to", [])
        assert "2026-06-04T00:00:00" in captured.get("related_to", [])
        related_ids = {d.get("id") for d in data.get("related_discoveries", [])}
        assert "rollup::auth" not in related_ids
        assert "2026-06-04T00:00:00" in related_ids

    @pytest.mark.asyncio
    async def test_store_defaults_status_to_open(self, patch_common, registered_agent):
        """Status-less writes land as "open" at the source, not null.

        The unified knowledge(action="store") path arrives via
        params_step.model_dump(), which injects status=None into arguments. A bare
        .get("status", "open") would then yield None (key present), persisting a
        status-less row. The handler must fold both an absent key and an explicit
        None back to "open" so the in-memory node and the response agree with the
        storage-layer coercion instead of surfacing a null.
        """
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        captured = {}
        orig_add = mock_graph.add_discovery

        async def _capture(node, **kwargs):
            captured["status"] = node.status
            return await orig_add(node) if orig_add else None

        mock_graph.add_discovery = AsyncMock(side_effect=_capture)

        # Explicit None mirrors what model_dump() produces for an omitted status.
        result = await handle_store_knowledge_graph({
            "agent_id": registered_agent,
            "summary": "A finding with no status",
            "discovery_type": "insight",
            "status": None,
        })

        data = parse_result(result)
        assert data["success"] is True
        assert captured["status"] == "open"
        assert data["discovery"]["status"] == "open"

    @pytest.mark.asyncio
    async def test_store_preserves_explicit_status(self, patch_common, registered_agent):
        """An explicit, meaningful status is not clobbered by the default."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        captured = {}
        orig_add = mock_graph.add_discovery

        async def _capture(node, **kwargs):
            captured["status"] = node.status
            return await orig_add(node) if orig_add else None

        mock_graph.add_discovery = AsyncMock(side_effect=_capture)

        result = await handle_store_knowledge_graph({
            "agent_id": registered_agent,
            "summary": "A finding that is already resolved",
            "discovery_type": "insight",
            "status": "resolved",
        })

        data = parse_result(result)
        assert data["success"] is True
        assert captured["status"] == "resolved"

    @pytest.mark.asyncio
    async def test_store_graph_exception(self, patch_common, registered_agent):
        """Exception from graph backend returns error response."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        mock_graph.add_discovery = AsyncMock(side_effect=Exception("Database connection lost"))

        result = await handle_store_knowledge_graph({
            "agent_id": registered_agent,
            "summary": "This will fail",
        })

        data = parse_result(result)
        assert data["success"] is False
        assert "failed to store" in data["error"].lower()

    @pytest.mark.asyncio
    async def test_store_rate_limit_error(self, patch_common, registered_agent):
        """ValueError with 'rate limit' triggers rate limit error response."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        mock_graph.add_discovery = AsyncMock(side_effect=ValueError("Rate limit exceeded: max 10 per minute"))

        result = await handle_store_knowledge_graph({
            "agent_id": registered_agent,
            "summary": "Rate limited",
        })

        data = parse_result(result)
        assert data["success"] is False
        assert "rate limit" in data["error"].lower()
        assert "recovery" in data

    @pytest.mark.asyncio
    async def test_store_invalid_discovery_type(self, patch_common, registered_agent):
        """Invalid discovery_type returns validation error."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        result = await handle_store_knowledge_graph({
            "agent_id": registered_agent,
            "summary": "Test",
            "discovery_type": "invalid_type_xyz",
        })

        data = parse_result(result)
        assert data["success"] is False
        assert "invalid discovery_type" in data["error"].lower()
        assert "invalid_type_xyz" in data["error"]

    @pytest.mark.asyncio
    async def test_store_with_param_aliases(self, patch_common, registered_agent):
        """Parameter aliases (e.g. 'insight' -> 'summary') work correctly."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        result = await handle_store_knowledge_graph({
            "agent_id": registered_agent,
            "insight": "My key insight about the system",
        })

        data = parse_result(result)
        assert data["success"] is True

    @pytest.mark.asyncio
    async def test_store_no_agent_id_auto_generates(self, patch_common):
        """When no agent_id and no session binding, use a stable anonymous writer."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        result = await handle_store_knowledge_graph({
            "summary": "Note without agent",
        })

        data = parse_result(result)
        assert data["success"] is True
        assert data["agent_mode"] == "anonymous"
        discovery = mock_graph.add_discovery.call_args[0][0]
        assert discovery.agent_id.startswith("anonkg_")

    @pytest.mark.asyncio
    async def test_store_high_severity_requires_registered_agent(self, patch_common):
        """High severity discoveries require registered agent."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        # No agent registered - high severity should require registration
        result = await handle_store_knowledge_graph({
            "agent_id": "unregistered-agent",
            "summary": "Critical issue found",
            "severity": "high",
        })

        data = parse_result(result)
        # Under strict identity the unproven agent_id is refused before the
        # registered-writer check (typed, success-shaped #425 refusal).
        from src.mcp_handlers.identity_bootstrap import identity_refusal_status
        assert identity_refusal_status(data) == "identity_required"

    @pytest.mark.asyncio
    @pytest.mark.legacy_identity_defaults
    async def test_store_high_severity_requires_registered_agent_legacy(self, patch_common):
        """With strict identity off, high severity still requires a registered agent."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        result = await handle_store_knowledge_graph({
            "agent_id": "unregistered-agent",
            "summary": "Critical issue found",
            "severity": "high",
        })

        data = parse_result(result)
        assert data["success"] is False

    @pytest.mark.asyncio
    async def test_store_with_response_to(self, patch_common, registered_agent):
        """Store with response_to linking to parent discovery."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        result = await handle_store_knowledge_graph({
            "agent_id": registered_agent,
            "summary": "Follow-up to parent",
            "response_to": {
                "discovery_id": "2026-01-01T00:00:00.000000",
                "response_type": "extend",
            },
        })

        data = parse_result(result)
        assert data["success"] is True

    @pytest.mark.asyncio
    async def test_store_answer_link_replaces_dormant_handler(
        self, patch_common, registered_agent
    ):
        """Answer links remain supported by the consolidated store contract."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import (
            handle_store_knowledge_graph,
        )

        result = await handle_store_knowledge_graph({
            "agent_id": registered_agent,
            "discovery_type": "note",
            "summary": "Use the shared cache key.",
            "response_to": {
                "discovery_id": "2026-01-01T00:00:00.000000",
                "response_type": "answer",
            },
        })

        data = parse_result(result)
        assert data["success"] is True
        discovery = mock_graph.add_discovery.await_args.args[0]
        assert discovery.type == "note"
        assert discovery.response_to.discovery_id == (
            "2026-01-01T00:00:00.000000"
        )
        assert discovery.response_to.response_type == "answer"

    @pytest.mark.asyncio
    async def test_store_batch_happy_path(self, patch_common, registered_agent):
        """Batch store multiple discoveries successfully."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        result = await handle_store_knowledge_graph({
            "agent_id": registered_agent,
            "discoveries": [
                {"discovery_type": "note", "summary": "Note 1"},
                {"discovery_type": "insight", "summary": "Insight 1"},
            ],
        })

        data = parse_result(result)
        assert data["success"] is True
        assert data["success_count"] == 2
        assert data["error_count"] == 0

    @pytest.mark.asyncio
    async def test_store_batch_empty_list(self, patch_common, registered_agent):
        """Batch store with empty list returns error."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        result = await handle_store_knowledge_graph({
            "agent_id": registered_agent,
            "discoveries": [],
        })

        data = parse_result(result)
        assert data["success"] is False
        assert "empty" in data["error"].lower()

    @pytest.mark.asyncio
    async def test_store_batch_too_many(self, patch_common, registered_agent):
        """Batch store with >10 items returns error."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        discoveries = [{"discovery_type": "note", "summary": f"Note {i}"} for i in range(11)]
        result = await handle_store_knowledge_graph({
            "agent_id": registered_agent,
            "discoveries": discoveries,
        })

        data = parse_result(result)
        assert data["success"] is False
        assert "10" in data["error"]

    @pytest.mark.asyncio
    async def test_store_batch_partial_failure(self, patch_common, registered_agent):
        """Batch store with some invalid items stores valid ones and reports errors."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        result = await handle_store_knowledge_graph({
            "agent_id": registered_agent,
            "discoveries": [
                {"discovery_type": "note", "summary": "Good one"},
                {"discovery_type": "note"},  # Missing summary
                "not a dict",  # Invalid type
            ],
        })

        data = parse_result(result)
        assert data["success"] is True
        assert data["success_count"] == 1
        assert data["error_count"] == 2

    @pytest.mark.asyncio
    async def test_store_batch_not_a_list(self, patch_common, registered_agent):
        """Batch store with non-list value returns error."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        result = await handle_store_knowledge_graph({
            "agent_id": registered_agent,
            "discoveries": "not a list",
        })

        data = parse_result(result)
        assert data["success"] is False
        assert "list" in data["error"].lower()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("cold_cache", [False, True])
    async def test_store_paused_agent_blocked(self, patch_common, registered_agent, mock_mcp_server, cold_cache, monkeypatch):
        """Paused agents cannot store knowledge (circuit breaker)."""
        _, mock_graph = patch_common
        mock_mcp_server.agent_metadata[registered_agent].status = "paused"
        # Fresh paused_at — pause TTL auto-expires stale ones (>72h default)
        from datetime import datetime as _dt
        mock_mcp_server.agent_metadata[registered_agent].paused_at = _dt.now().isoformat()

        if cold_cache:
            persisted = mock_mcp_server.agent_metadata.pop(registered_agent)
            monkeypatch.setattr(
                "src.agent_metadata_persistence.load_agent_lifecycle_from_postgres",
                AsyncMock(return_value=persisted),
            )

        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        result = await handle_store_knowledge_graph({
            "agent_id": registered_agent,
            "summary": "Should be blocked",
        })

        data = parse_result(result)
        assert data["success"] is False
        assert data["error_code"] == "AGENT_PAUSED"
        mock_graph.add_discovery.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("cold_cache", [False, True])
    async def test_store_batch_paused_agent_blocked(self, patch_common, registered_agent, mock_mcp_server, cold_cache, monkeypatch):
        """The batch path is behind the same circuit breaker as a single store."""
        _, mock_graph = patch_common
        mock_mcp_server.agent_metadata[registered_agent].status = "paused"
        from datetime import datetime as _dt
        mock_mcp_server.agent_metadata[registered_agent].paused_at = _dt.now().isoformat()

        if cold_cache:
            persisted = mock_mcp_server.agent_metadata.pop(registered_agent)
            monkeypatch.setattr(
                "src.agent_metadata_persistence.load_agent_lifecycle_from_postgres",
                AsyncMock(return_value=persisted),
            )

        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        result = await handle_store_knowledge_graph({
            "agent_id": registered_agent,
            "discoveries": [
                {"discovery_type": "note", "summary": "Should be blocked 1"},
                {"discovery_type": "insight", "summary": "Should be blocked 2"},
            ],
        })

        data = parse_result(result)
        assert data["success"] is False
        assert data["error_code"] == "AGENT_PAUSED"
        mock_graph.add_discovery.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_store_archived_agent_blocked(self, patch_common, registered_agent, mock_mcp_server):
        """Archived agents cannot store knowledge either."""
        _, mock_graph = patch_common
        mock_mcp_server.agent_metadata[registered_agent].status = "archived"

        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        result = await handle_store_knowledge_graph({
            "agent_id": registered_agent,
            "summary": "Should be blocked",
        })

        data = parse_result(result)
        assert data["success"] is False
        assert data["error_code"] == "AGENT_ARCHIVED"
        mock_graph.add_discovery.assert_not_awaited()


# ============================================================================
# handle_search_knowledge_graph
# ============================================================================

class TestStoreKnowledgeGraphAdditional:

    @pytest.mark.asyncio
    async def test_store_with_display_name_warning(self, patch_common, registered_agent, mock_mcp_server):
        """Store with auto-generated display name includes _name_hint (line 425)."""
        mock_mcp_server.agent_metadata[registered_agent].display_name = None
        mock_mcp_server.agent_metadata[registered_agent].label = None

        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        result = await handle_store_knowledge_graph({
            "agent_id": registered_agent,
            "summary": "Test with auto name",
            "severity": "high",
        })

        data = parse_result(result)
        # Whether it succeeds or errors depends on verify_agent_ownership,
        # but we're testing that display_name logic runs
        # For low severity, display_name_warning is not checked
        # so test with low severity instead
        result2 = await handle_store_knowledge_graph({
            "agent_id": registered_agent,
            "summary": "Test with auto name low severity",
        })

        data2 = parse_result(result2)
        assert data2["success"] is True

    @pytest.mark.asyncio
    async def test_store_high_severity_requires_auth(self, patch_common, registered_agent):
        """High severity store requires auth ownership (lines 393-395)."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        with patch("src.mcp_handlers.utils.verify_agent_ownership", return_value=False):
            result = await handle_store_knowledge_graph({
                "agent_id": registered_agent,
                "summary": "Critical security issue",
                "severity": "high",
            })

            data = parse_result(result)
            assert data["success"] is False
            assert "auth" in data["error"].lower()

    @pytest.mark.asyncio
    async def test_store_high_severity_has_no_review_theater(self, patch_common, registered_agent):
        """High severity stores cleanly with NO human_review_required flag.

        The flag was removed 2026-08-02: it decorated only the store response
        (nothing persisted or queued it, no reviewer workflow existed), so it
        claimed a verification process that wasn't happening. This test guards
        against re-adding a review gate without building the review path.
        """
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        with patch("src.mcp_handlers.utils.verify_agent_ownership", return_value=True):
            result = await handle_store_knowledge_graph({
                "agent_id": registered_agent,
                "summary": "Critical issue",
                "severity": "high",
            })

            data = parse_result(result)
            assert data["success"] is True
            assert "human_review_required" not in data
            assert "review_message" not in data

    @pytest.mark.asyncio
    async def test_store_value_error_non_rate_limit(self, patch_common, registered_agent):
        """ValueError without rate limit in message returns generic error (line 454)."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        mock_graph.add_discovery = AsyncMock(side_effect=ValueError("Invalid data format"))

        result = await handle_store_knowledge_graph({
            "agent_id": registered_agent,
            "summary": "Test",
        })

        data = parse_result(result)
        assert data["success"] is False
        assert "Invalid data format" in data["error"]

    @pytest.mark.asyncio
    async def test_store_with_provenance_capture(self, patch_common, registered_agent):
        """Store captures provenance from agent metadata (lines 313-315)."""
        mock_mcp_server, mock_kg = patch_common

        # Set up monitor state
        mock_state = MagicMock()
        mock_state.regime = "active"
        mock_state.coherence = 0.85
        mock_state.E = 0.5
        mock_state.S = 0.2
        mock_state.void_active = False

        mock_monitor = MagicMock()
        mock_monitor.state = mock_state
        mock_monitor.get_metrics.return_value = {
            "coherence_source": "manifold",
            "coherence_role": "eis_structural_measurement",
        }
        mock_mcp_server.monitors = {registered_agent: mock_monitor}

        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        with patch("src.mcp_handlers.identity.shared._get_lineage", return_value=[registered_agent]):
            result = await handle_store_knowledge_graph({
                "agent_id": registered_agent,
                "summary": "Provenance test",
            })

            data = parse_result(result)
            assert data["success"] is True

            # Verify provenance was captured
            call_args = mock_kg.add_discovery.call_args
            discovery = call_args[0][0]
            assert discovery.provenance is not None
            assert "agent_state" in discovery.provenance
            assert discovery.provenance["agent_state"]["coherence_source"] == "manifold"
            assert discovery.provenance["agent_state"]["coherence_role"] == "eis_structural_measurement"
            assert discovery.provenance["agent_state"]["coherence_health_evidence"] is False
            assert discovery.provenance["agent_state"][
                "coherence_knowledge_confidence_evidence"
            ] is False

    @pytest.mark.asyncio
    async def test_store_with_provenance_chain(self, patch_common, registered_agent):
        """Store captures provenance chain for lineage (lines 338-367)."""
        mock_mcp_server, mock_graph = patch_common
        # Set up parent agent
        parent_meta = MagicMock()
        parent_meta.spawn_reason = "split"
        parent_meta.created_at = "2026-01-01T00:00:00"
        mock_mcp_server.agent_metadata["parent-id"] = parent_meta

        # The authoritative DB snapshot should be attempted even when
        # in-memory metadata has not been hydrated with parentage.
        current_meta = mock_mcp_server.agent_metadata[registered_agent]
        current_meta.parent_agent_id = None

        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        authoritative_chain = [{
            "schema": "s7.lineage_link.v1",
            "source": "core.identities",
            "parent_agent_id": "parent-id",
            "successor_agent_id": registered_agent,
            "relationship": "lineage_parent",
            "lineage_state": "confirmed",
            "provisional_lineage": False,
            "aggregation_eligible_at_write": True,
        }]
        with patch(
            "src.identity.provenance_chain.build_lineage_provenance_chain",
            AsyncMock(return_value=authoritative_chain),
        ):
            result = await handle_store_knowledge_graph({
                "agent_id": registered_agent,
                "summary": "Lineage test",
            })

            data = parse_result(result)
            assert data["success"] is True
            discovery = mock_graph.add_discovery.await_args.args[0]
            assert discovery.provenance_chain == authoritative_chain

    @pytest.mark.asyncio
    async def test_store_provenance_chain_falls_back_when_db_snapshot_fails(
        self, patch_common, registered_agent
    ):
        mock_mcp_server, mock_graph = patch_common
        parent_meta = MagicMock()
        parent_meta.spawn_reason = "split"
        parent_meta.created_at = "2026-01-01T00:00:00"
        mock_mcp_server.agent_metadata["parent-id"] = parent_meta
        current_meta = mock_mcp_server.agent_metadata[registered_agent]
        current_meta.parent_agent_id = "parent-id"
        current_meta.spawn_reason = "new_session"

        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        with patch(
            "src.identity.provenance_chain.build_lineage_provenance_chain",
            AsyncMock(side_effect=RuntimeError("db unavailable")),
        ), patch(
            "src.mcp_handlers.identity.shared._get_lineage",
            return_value=["parent-id", registered_agent],
        ):
            result = await handle_store_knowledge_graph({
                "agent_id": registered_agent,
                "summary": "Lineage fallback test",
            })

        data = parse_result(result)
        assert data["success"] is True
        discovery = mock_graph.add_discovery.await_args.args[0]
        assert discovery.provenance_chain[-1]["relationship"] == "direct_parent"
        assert discovery.provenance_chain[-1]["source"] == "agent_metadata_fallback"

    @pytest.mark.asyncio
    async def test_store_with_s22_provenance_context(
        self, patch_common, registered_agent
    ):
        _, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        result = await handle_store_knowledge_graph({
            "agent_id": registered_agent,
            "summary": "S22 context test",
            "harness": "codex-cli",
            "transport": "mcp-stdio",
            "model_provider": "openai",
            "model": "gpt-5.5",
            "tool_surface": ["terminal", "mcp:unitares", "terminal"],
            "memory_context": "repo+kg",
            "locus": {"workspace": "/repo"},
            "affordance_state": {"shell": True},
            "episode_id": "episode-1",
            "process_instance_id": "opaque-process",
        })

        data = parse_result(result)
        assert data["success"] is True
        discovery = mock_graph.add_discovery.await_args.args[0]
        context = discovery.provenance["s22_context"]
        assert context["schema"] == "s22.write_context.v1"
        assert context["context_source"] == "knowledge.store"
        assert context["harness_type"] == "codex-cli"
        assert context["transport"] == "mcp-stdio"
        assert context["model_provider"] == "openai"
        assert context["model"] == "gpt-5.5"
        assert context["tool_surface"] == ["terminal", "mcp:unitares"]
        assert context["memory_context"] == "repo+kg"
        assert context["governance_mode"] == "explicit"

    @pytest.mark.asyncio
    async def test_store_persists_r6_fork_discriminators_in_s22_context(
        self, mock_mcp_server, mock_graph, patch_common
    ):
        """KG-side counterpart to the process_agent_update fork-persist regression.

        Plan-row R6/S22 follow-up: the 2026-05-08 envelope audit showed 0/3 KG
        rows carried episode_fork_kind / identity_lineage_fork. This pins that
        knowledge.store flows server-side classification into the durable
        provenance.s22_context envelope alongside the rest of S22 fields.
        """
        from types import SimpleNamespace
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        agent_uuid = "00000000-0000-4000-8000-000000000001"
        meta = SimpleNamespace(
            status="active",
            health_status="healthy",
            total_updates=5,
            label="ForkChild",
            display_name="ForkChild",
            structured_id="fork_child_test",
            agent_id=agent_uuid,
            agent_uuid=agent_uuid,
            thread_id="thread-fork",
            node_index=1,
            parent_agent_id="00000000-0000-4000-8000-000000000000",
            spawn_reason="new_session",
            created_at="2026-01-01T00:00:00",
            paused_at=None,
        )
        mock_mcp_server.agent_metadata[agent_uuid] = meta

        # The fork child writes as itself: it is this call's resolved binding.
        with patch(
            "src.mcp_handlers.context.get_context_resolved_agent_id",
            return_value=agent_uuid,
        ):
            result = await handle_store_knowledge_graph({
                "agent_id": agent_uuid,
                "summary": "S22 fork-discriminator test",
                "harness": "claude-code",
            })

        data = parse_result(result)
        assert data["success"] is True
        discovery = mock_graph.add_discovery.await_args.args[0]
        context = discovery.provenance["s22_context"]
        assert context["episode_fork_kind"] == "identity_lineage"
        assert context["identity_lineage_fork"] is True


# ============================================================================
# handle_search_knowledge_graph - additional coverage
# ============================================================================

class TestBatchStoreAdditional:

    @pytest.mark.asyncio
    async def test_batch_store_truncation(self, patch_common, registered_agent):
        """Batch store truncates long content (lines 1213-1219)."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        result = await handle_store_knowledge_graph({
            "agent_id": registered_agent,
            "discoveries": [
                {
                    "discovery_type": "note",
                    "summary": "A" * 500,  # Will be truncated
                    "details": "B" * 3000,  # Will be truncated
                },
            ],
        })

        data = parse_result(result)
        assert data["success"] is True
        assert data["success_count"] == 1
        if data["stored"] and "_truncated" in data["stored"][0]:
            assert len(data["stored"][0]["_truncated"]) > 0

    @pytest.mark.asyncio
    async def test_batch_store_invalid_severity_uses_default(self, patch_common, registered_agent):
        """Batch store with invalid severity falls back to None (lines 1245-1247)."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        result = await handle_store_knowledge_graph({
            "agent_id": registered_agent,
            "discoveries": [
                {
                    "discovery_type": "note",
                    "summary": "Test with bad severity",
                    "severity": "ultra_critical",  # Invalid
                },
            ],
        })

        data = parse_result(result)
        assert data["success"] is True
        assert data["success_count"] == 1

    @pytest.mark.asyncio
    async def test_batch_store_rate_limit_error(self, patch_common, registered_agent):
        """Batch store with rate limit ValueError (lines 1284-1292)."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        # First add succeeds, second raises rate limit
        call_count = 0

        async def add_side_effect(disc, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 2:
                raise ValueError("Rate limit exceeded")
            return True

        mock_graph.add_discovery = AsyncMock(side_effect=add_side_effect)

        result = await handle_store_knowledge_graph({
            "agent_id": registered_agent,
            "discoveries": [
                {"discovery_type": "note", "summary": "First"},
                {"discovery_type": "note", "summary": "Second"},
            ],
        })

        data = parse_result(result)
        assert data["success"] is True
        assert data["success_count"] == 1
        assert data["error_count"] == 1
        assert any("rate limit" in e.lower() for e in data.get("errors", []))

    @pytest.mark.asyncio
    async def test_batch_store_general_exception(self, patch_common, registered_agent):
        """Batch store with general exception per item (line 1292)."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        mock_graph.add_discovery = AsyncMock(side_effect=RuntimeError("disk full"))

        result = await handle_store_knowledge_graph({
            "agent_id": registered_agent,
            "discoveries": [
                {"discovery_type": "note", "summary": "Will fail"},
            ],
        })

        data = parse_result(result)
        assert data["success"] is True
        assert data["error_count"] == 1

    @pytest.mark.asyncio
    async def test_batch_store_overall_exception(self, patch_common, registered_agent):
        """Batch store overall exception (line 1313-1314)."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        with patch("src.mcp_handlers.knowledge.mutation_helpers.get_knowledge_graph",
                    new_callable=AsyncMock, side_effect=RuntimeError("KG unavailable")):
            result = await handle_store_knowledge_graph({
                "agent_id": registered_agent,
                "discoveries": [
                    {"discovery_type": "note", "summary": "Will fail overall"},
                ],
            })

            data = parse_result(result)
            assert data["success"] is False

    @pytest.mark.asyncio
    async def test_batch_store_high_severity_auth_check(self, patch_common, registered_agent):
        """Batch store high severity checks auth (lines 1268-1271)."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        with patch("src.mcp_handlers.utils.verify_agent_ownership", return_value=False):
            result = await handle_store_knowledge_graph({
                "agent_id": registered_agent,
                "discoveries": [
                    {"discovery_type": "note", "summary": "Critical", "severity": "high"},
                ],
            })

            data = parse_result(result)
            assert data["success"] is True
            assert data["error_count"] == 1

    @pytest.mark.asyncio
    async def test_batch_store_with_truncation_tip(self, patch_common, registered_agent):
        """Batch store with truncation shows tip (line 1309)."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph
        from src.mcp_handlers.knowledge.limits import (
            MAX_DETAILS_LEN,
            MAX_SUMMARY_LEN,
        )

        result = await handle_store_knowledge_graph({
            "agent_id": registered_agent,
            "discoveries": [
                {
                    "discovery_type": "note",
                    "summary": "C" * (MAX_SUMMARY_LEN + 1),
                },
            ],
        })

        data = parse_result(result)
        assert data["success"] is True
        assert any("_truncated" in s for s in data["stored"])
        assert f"summary={MAX_SUMMARY_LEN}" in data["_tip"]
        assert f"details={MAX_DETAILS_LEN}" in data["_tip"]

    @pytest.mark.asyncio
    async def test_batch_store_missing_discovery_type(self, patch_common, registered_agent):
        """Batch store with missing discovery_type (lines 1194-1195)."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        result = await handle_store_knowledge_graph({
            "agent_id": registered_agent,
            "discoveries": [
                {"summary": "No type specified"},  # Missing discovery_type
            ],
        })

        data = parse_result(result)
        assert data["success"] is True
        assert data["error_count"] == 1

    @pytest.mark.asyncio
    async def test_batch_store_invalid_discovery_type(self, patch_common, registered_agent):
        """Batch store with invalid discovery_type (lines 1199-1200)."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        result = await handle_store_knowledge_graph({
            "agent_id": registered_agent,
            "discoveries": [
                {"discovery_type": "invalid_xyz_type", "summary": "Bad type"},
            ],
        })

        data = parse_result(result)
        assert data["success"] is True
        assert data["error_count"] == 1

    @pytest.mark.asyncio
    async def test_batch_store_missing_summary(self, patch_common, registered_agent):
        """Batch store with missing summary (lines 1203-1205)."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        result = await handle_store_knowledge_graph({
            "agent_id": registered_agent,
            "discoveries": [
                {"discovery_type": "note", "summary": ""},  # Empty summary
            ],
        })

        data = parse_result(result)
        assert data["success"] is True
        assert data["error_count"] == 1

    @pytest.mark.asyncio
    async def test_batch_store_with_response_to(self, patch_common, registered_agent):
        """Batch store with response_to (lines 1227-1237)."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        result = await handle_store_knowledge_graph({
            "agent_id": registered_agent,
            "discoveries": [
                {
                    "discovery_type": "note",
                    "summary": "Response to parent",
                    "response_to": {
                        "discovery_id": "2026-01-01T00:00:00.000000",
                        "response_type": "extend",
                    },
                },
            ],
        })

        data = parse_result(result)
        assert data["success"] is True
        assert data["success_count"] == 1

    @pytest.mark.asyncio
    async def test_batch_store_auto_link_disabled(self, patch_common, registered_agent):
        """Batch store with auto_link_related=False (line 1281)."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        result = await handle_store_knowledge_graph({
            "agent_id": registered_agent,
            "discoveries": [
                {
                    "discovery_type": "note",
                    "summary": "No linking",
                    "auto_link_related": False,
                },
            ],
        })

        data = parse_result(result)
        assert data["success"] is True
        # find_similar should not have been called for this discovery
        # Since auto_link_related defaults to True, but we set False explicitly


# ============================================================================
# Broadcaster integration — knowledge_write must fire for leave_note and store
# ============================================================================
# Before this coverage existed, Vigil and Sentinel notes landed in the KG but
# never reached the dashboard timeline or the Discord bridge WS subscriber
# because no code emitted a knowledge_write broadcaster event. Macs got a
# transient notify() and the KG got a new row, but neither live surface saw
# anything. These tests pin the broadcast so that path cannot silently regress
# again.


class TestKnowledgeWriteBroadcast:

    @pytest.mark.asyncio
    async def test_leave_note_emits_knowledge_write(self, patch_common, registered_agent):
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_leave_note

        with patch(
            "src.mcp_handlers.knowledge.handlers.broadcaster_instance.broadcast_event",
            new_callable=AsyncMock,
        ) as bc:
            result = await handle_leave_note({
                "agent_id": registered_agent,
                "summary": "Governance recovered after brief outage",
                "tags": ["vigil", "recovery", "governance"],
            })

        data = parse_result(result)
        assert data["success"] is True
        bc.assert_awaited()
        call = bc.await_args
        assert call.args[0] == "knowledge_write"
        assert call.kwargs["agent_id"] == registered_agent
        payload = call.kwargs["payload"]
        assert payload["discovery_type"] == "note"
        assert "Governance recovered" in payload["summary"]
        assert "vigil" in payload["tags"]

    @pytest.mark.asyncio
    async def test_note_agent_block_reuses_agent_signature_assurance(
        self, patch_common, registered_agent
    ):
        from src.mcp_handlers.knowledge.handlers import handle_leave_note

        signature = strong_signature(registered_agent)
        with patch(
            "src.mcp_handlers.support.agent_auth.compute_agent_signature",
            return_value=signature,
        ):
            result = await handle_leave_note({
                "agent_id": registered_agent,
                "summary": "Identity assurance note regression",
            })

        data = parse_result(result)
        assert data["success"] is True
        assert data["agent"]["uuid"] == data["agent_signature"]["uuid"]
        assert (
            data["agent"]["identity_assurance"]
            == data["agent_signature"]["identity_assurance"]
        )

    @pytest.mark.asyncio
    async def test_store_knowledge_graph_emits_knowledge_write(
        self, patch_common, registered_agent,
    ):
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        with patch(
            "src.mcp_handlers.knowledge.handlers.broadcaster_instance.broadcast_event",
            new_callable=AsyncMock,
        ) as bc:
            result = await handle_store_knowledge_graph({
                "agent_id": registered_agent,
                "summary": "[Sentinel] coordinated coherence drop across 3 agents",
                "discovery_type": "observation",
                "severity": "medium",
                "tags": ["sentinel", "coordinated_coherence_drop"],
            })

        data = parse_result(result)
        assert data["success"] is True
        # Two events may fire if confidence gets clamped; find the write event.
        write_calls = [
            c for c in bc.await_args_list
            if c.args and c.args[0] == "knowledge_write"
        ]
        assert write_calls, "expected knowledge_write to be emitted"
        payload = write_calls[0].kwargs["payload"]
        assert payload["discovery_type"] == "observation"
        assert payload["severity"] == "medium"
        assert "sentinel" in payload["tags"]

    @pytest.mark.asyncio
    async def test_broadcast_failure_does_not_break_write(
        self, patch_common, registered_agent,
    ):
        """A dead broadcaster must never fail the KG write path.

        This is load-bearing: the broadcaster is a secondary concern and
        must not become a new failure mode for the primary KG path.
        """
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_leave_note

        with patch(
            "src.mcp_handlers.knowledge.handlers.broadcaster_instance.broadcast_event",
            new_callable=AsyncMock,
            side_effect=RuntimeError("broadcaster dead"),
        ):
            result = await handle_leave_note({
                "agent_id": registered_agent,
                "summary": "note that should persist even with dead broadcaster",
            })

        data = parse_result(result)
        assert data["success"] is True

    @pytest.mark.asyncio
    async def test_knowledge_note_preserves_s22_context(
        self, patch_common, registered_agent,
    ):
        """Unified knowledge(note) must not drop S22 provenance fields."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.consolidated import handle_knowledge

        result = await handle_knowledge({
            "action": "note",
            "agent_id": registered_agent,
            "content": "S22 note provenance test",
            "comparison_key": "s22-note-2026-05-31",
            "task_label": "Exercise knowledge note provenance",
            "task_outcome": "note-recorded",
            "memory_context": "repo+kg",
        })

        data = parse_result(result)
        assert data["success"] is True
        discovery = mock_graph.add_discovery.await_args.args[0]
        provenance = discovery.provenance
        assert provenance["source"] == "explicit_leave_note"
        context = provenance["s22_context"]
        assert context["schema"] == "s22.write_context.v1"
        assert context["context_source"] == "knowledge.note"
        assert context["comparison_key"] == "s22-note-2026-05-31"
        assert context["task_label"] == "Exercise knowledge note provenance"
        assert context["task_outcome"] == "note-recorded"
        assert context["memory_context"] == "repo+kg"
        assert context["governance_mode"] == "explicit"


class TestKnowledgeReadBroadcast:
    """Read-side audit coverage. Without these emits the central usage
    question for the KG ("is anyone pulling from this?") is unanswerable
    from audit.events — only writes show up. Pin the four read paths."""

    @pytest.mark.asyncio
    async def test_get_emits_knowledge_read(self, patch_common, registered_agent):
        mock_mcp_server, mock_graph = patch_common
        mock_graph.get_agent_discoveries.return_value = [
            make_discovery(id="d1", agent_id=registered_agent),
            make_discovery(id="d2", agent_id=registered_agent),
        ]
        from src.mcp_handlers.knowledge.handlers import handle_get_knowledge_graph

        with patch(
            "src.mcp_handlers.knowledge.handlers.broadcaster_instance.broadcast_event",
            new_callable=AsyncMock,
        ) as bc:
            await handle_get_knowledge_graph({"agent_id": registered_agent})

        read_calls = [c for c in bc.await_args_list if c.args and c.args[0] == "knowledge_read"]
        assert read_calls, "expected knowledge_read to be emitted on get"
        payload = read_calls[0].kwargs["payload"]
        assert payload["action"] == "get"
        assert payload["target_agent_id"] == registered_agent
        assert payload["result_count"] == 2

    @pytest.mark.asyncio
    async def test_get_agent_block_reuses_agent_signature_assurance(
        self, patch_common, registered_agent
    ):
        _, mock_graph = patch_common
        mock_graph.get_agent_discoveries.return_value = [
            make_discovery(id="d1", agent_id=registered_agent),
        ]
        from src.mcp_handlers.knowledge.handlers import handle_get_knowledge_graph

        signature = strong_signature(registered_agent)
        with patch(
            "src.mcp_handlers.support.agent_auth.compute_agent_signature",
            return_value=signature,
        ):
            result = await handle_get_knowledge_graph({"agent_id": registered_agent})

        data = parse_result(result)
        assert data["success"] is True
        assert data["agent"]["uuid"] == data["agent_signature"]["uuid"]
        assert (
            data["agent"]["identity_assurance"]
            == data["agent_signature"]["identity_assurance"]
        )

    @pytest.mark.asyncio
    async def test_get_with_discovery_id_reads_details_unbound(self, patch_common):
        _, mock_graph = patch_common
        mock_graph.get_discovery.return_value = make_discovery(
            id="disc-xyz",
            agent_id="11111111-1111-4111-8111-111111111111",
            summary="Search result readback",
            details="Full details",
        )
        from src.mcp_handlers.knowledge.handlers import handle_get_knowledge_graph

        result = await handle_get_knowledge_graph({"discovery_id": "disc-xyz"})

        data = parse_result(result)
        assert data["success"] is True
        assert data["discovery"]["id"] == "disc-xyz"
        assert data["discovery"]["details"] == "Full details"
        mock_graph.get_discovery.assert_awaited_once_with("disc-xyz")
        mock_graph.get_agent_discoveries.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_get_rejects_ambiguous_agent_and_discovery_targets(
        self, patch_common, registered_agent,
    ):
        _, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_get_knowledge_graph

        result = await handle_get_knowledge_graph({
            "agent_id": registered_agent,
            "discovery_id": "disc-xyz",
        })

        data = parse_result(result)
        assert data["success"] is False
        assert data["error_code"] == "AMBIGUOUS_KNOWLEDGE_GET_TARGET"
        assert "either discovery_id or agent_id" in data["error"]
        mock_graph.get_discovery.assert_not_awaited()
        mock_graph.get_agent_discoveries.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_list_emits_knowledge_read(self, patch_common):
        mock_mcp_server, mock_graph = patch_common
        mock_graph.get_stats.return_value = {
            "total_discoveries": 7,
            "total_agents": 3,
            "scope": {"epoch_scope": "current", "including_cold": False},
        }
        from src.mcp_handlers.knowledge.handlers import handle_list_knowledge_graph

        with patch(
            "src.mcp_handlers.knowledge.handlers.broadcaster_instance.broadcast_event",
            new_callable=AsyncMock,
        ) as bc:
            await handle_list_knowledge_graph({})

        read_calls = [c for c in bc.await_args_list if c.args and c.args[0] == "knowledge_read"]
        assert read_calls, "expected knowledge_read to be emitted on list"
        payload = read_calls[0].kwargs["payload"]
        assert payload["action"] == "list"

    @pytest.mark.asyncio
    async def test_details_emits_knowledge_read_with_writer_agent(
        self, patch_common, registered_agent,
    ):
        mock_mcp_server, mock_graph = patch_common
        writer_uuid = "11111111-1111-4111-8111-111111111111"
        mock_graph.get_discovery.return_value = make_discovery(
            id="disc-xyz", agent_id=writer_uuid, summary="something",
        )
        from src.mcp_handlers.knowledge.handlers import handle_get_discovery_details

        with patch(
            "src.mcp_handlers.knowledge.handlers.broadcaster_instance.broadcast_event",
            new_callable=AsyncMock,
        ) as bc, patch(
            "src.mcp_handlers.context.get_context_agent_id",
            return_value=registered_agent,
        ):
            await handle_get_discovery_details({"discovery_id": "disc-xyz"})

        read_calls = [c for c in bc.await_args_list if c.args and c.args[0] == "knowledge_read"]
        assert read_calls, "expected knowledge_read to be emitted on details"
        call = read_calls[0]
        payload = call.kwargs["payload"]
        assert payload["action"] == "details"
        assert payload["discovery_id"] == "disc-xyz"
        assert payload["writer_agent_id"] == writer_uuid

    @pytest.mark.asyncio
    async def test_broadcast_failure_does_not_break_read(
        self, patch_common, registered_agent,
    ):
        """A dead broadcaster on the read path must not fail the read."""
        mock_mcp_server, mock_graph = patch_common
        mock_graph.get_agent_discoveries.return_value = [
            make_discovery(id="d1", agent_id=registered_agent),
        ]
        from src.mcp_handlers.knowledge.handlers import handle_get_knowledge_graph

        with patch(
            "src.mcp_handlers.knowledge.handlers.broadcaster_instance.broadcast_event",
            new_callable=AsyncMock,
            side_effect=RuntimeError("broadcaster dead"),
        ):
            result = await handle_get_knowledge_graph({"agent_id": registered_agent})

        data = parse_result(result)
        assert data["success"] is True


class TestLeaveNoteTagPassthrough:
    """leave_note must not auto-inject `ephemeral` into caller-supplied tags.

    Pre-fix, every non-permanent leave_note call silently had `ephemeral`
    appended, which scheduled the note for 7-day auto-archive. Design-gap
    notes from real dogfooding sessions were swept as a side effect.
    """

    @pytest.mark.asyncio
    async def test_leave_note_does_not_auto_inject_ephemeral(
        self, patch_common, registered_agent,
    ):
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_leave_note

        with patch(
            "src.mcp_handlers.knowledge.handlers.broadcaster_instance.broadcast_event",
            new_callable=AsyncMock,
        ) as bc:
            result = await handle_leave_note({
                "agent_id": registered_agent,
                "summary": "Design gap: dialectic auto-assigns non-responsive reviewers",
                "tags": ["design-gap", "dialectic"],
            })

        data = parse_result(result)
        assert data["success"] is True
        payload = bc.await_args.kwargs["payload"]
        assert "ephemeral" not in payload["tags"], (
            "leave_note must not auto-tag ephemeral; caller did not opt in"
        )
        assert set(payload["tags"]) == {"design-gap", "dialectic"}

    @pytest.mark.asyncio
    async def test_leave_note_respects_explicit_ephemeral_opt_in(
        self, patch_common, registered_agent,
    ):
        """Callers can still opt in to ephemeral lifecycle explicitly."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_leave_note

        with patch(
            "src.mcp_handlers.knowledge.handlers.broadcaster_instance.broadcast_event",
            new_callable=AsyncMock,
        ) as bc:
            result = await handle_leave_note({
                "agent_id": registered_agent,
                "summary": "scratch thought, don't keep this around",
                "tags": ["scratch", "ephemeral"],
            })

        data = parse_result(result)
        assert data["success"] is True
        payload = bc.await_args.kwargs["payload"]
        assert "ephemeral" in payload["tags"]


# ============================================================================
# Archived filtering in search
# ============================================================================


# ============================================================================
# Provenance bugs (2026-04-25 dogfood)
#   Bug A: writer display_name resolved at read time overwrites historical label
#   Bug B: discovery id generated in local TZ while created_at is UTC
# ============================================================================

class TestProvenanceWriterLabel:
    """Bug A: capture writer label + session_id at write time."""

    @pytest.mark.asyncio
    async def test_store_captures_writer_label_at_write(
        self, patch_common, registered_agent
    ):
        """Discovery provenance records the writer's display_name at write time."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        result = await handle_store_knowledge_graph({
            "agent_id": registered_agent,
            "summary": "Provenance test write",
            "discovery_type": "note",
            "client_session_id": "agent-test-session-001",
        })

        data = parse_result(result)
        assert data["success"] is True
        discovery = mock_graph.add_discovery.call_args[0][0]
        assert discovery.provenance is not None
        assert discovery.provenance.get("writer_label_at_write") == "TestAgent"
        assert discovery.provenance.get("writer_session_id_at_write") == "agent-test-session-001"

    @pytest.mark.asyncio
    async def test_search_prefers_writer_label_at_write_over_live(
        self, patch_common, registered_agent
    ):
        """Search returns the writer label from provenance, not the current display_name.

        Resuming the same agent UUID under a different display_name must not
        rewrite history — the `by` field on past discoveries should reflect
        who wrote them.
        """
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        # Agent's CURRENT display_name has changed since the historical write
        mock_mcp_server.agent_metadata[registered_agent].display_name = "RenamedAgent"

        # Historical row: provenance pinned to original writer
        historical = make_discovery(
            id="2026-04-25T06:00:00.000000+00:00",
            agent_id=registered_agent,
            provenance={
                "system_version": "2.13.0",
                "writer_label_at_write": "OriginalSession",
                "writer_session_id_at_write": "agent-original-001",
                "captured_at": "2026-04-25T06:00:00.000000+00:00",
            },
        )
        mock_graph.full_text_search = AsyncMock(return_value=[historical])

        result = await handle_search_knowledge_graph({
            "agent_id": registered_agent,
            "query": "anything",
        })

        data = parse_result(result)
        assert data["success"] is True
        assert len(data["discoveries"]) == 1
        assert data["discoveries"][0]["by"] == "OriginalSession"
        assert data["discoveries"][0].get("session_id_at_write") == "agent-original-001"

    @pytest.mark.asyncio
    async def test_a_keyed_writer_session_is_stored_and_shown_by_reference(
        self, patch_common, registered_agent, monkeypatch
    ):
        """A keyed client_session_id is a bearer credential; search output goes
        to any reader, so provenance keeps only its audit reference."""
        monkeypatch.setenv("UNITARES_CONTINUITY_TOKEN_SECRET", "kg-provenance-test-secret")
        from src.mcp_handlers.identity.shared import make_client_session_id
        from src.mcp_handlers.identity.stable_session import audit_reference
        from src.mcp_handlers.knowledge.handlers import (
            handle_search_knowledge_graph,
            handle_store_knowledge_graph,
        )

        mock_mcp_server, mock_graph = patch_common
        csid = make_client_session_id("5e728ecb-1234-4abc-8def-0123456789ab")
        result = await handle_store_knowledge_graph({
            "agent_id": registered_agent,
            "summary": "Keyed provenance write",
            "discovery_type": "note",
            "client_session_id": csid,
        })
        assert parse_result(result)["success"] is True
        stored = mock_graph.add_discovery.call_args[0][0].provenance["writer_session_id_at_write"]
        assert stored == audit_reference(csid) and csid not in stored

        # A row written before the change still shows only the reference.
        old_row = make_discovery(
            id="2026-10-05T06:00:00.000000+00:00",
            agent_id=registered_agent,
            provenance={"writer_label_at_write": "Writer", "writer_session_id_at_write": csid},
        )
        mock_graph.full_text_search = AsyncMock(return_value=[old_row])
        data = parse_result(await handle_search_knowledge_graph({
            "agent_id": registered_agent,
            "query": "anything",
        }))
        assert data["discoveries"][0]["session_id_at_write"] == audit_reference(csid)
        assert csid not in json.dumps(data)

        # Nor inside the full provenance, on search or on any to_dict read.
        data = parse_result(await handle_search_knowledge_graph({
            "agent_id": registered_agent,
            "query": "anything",
            "include_provenance": True,
            "include_details": True,
        }))
        shown = data["discoveries"][0]["provenance"]["writer_session_id_at_write"]
        assert shown == audit_reference(csid)
        assert csid not in json.dumps(data)
        assert csid not in json.dumps(old_row.to_dict(include_details=True))
        assert old_row.provenance["writer_session_id_at_write"] == csid  # stored row untouched

    @pytest.mark.asyncio
    async def test_search_falls_back_to_live_for_legacy_rows(
        self, patch_common, registered_agent
    ):
        """Legacy rows without writer_label_at_write fall back to live resolution."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_search_knowledge_graph

        legacy = make_discovery(
            id="2025-12-01T12:00:00",
            agent_id=registered_agent,
            provenance={"system_version": "2.10.0"},  # no writer_label_at_write
        )
        mock_graph.full_text_search = AsyncMock(return_value=[legacy])

        result = await handle_search_knowledge_graph({
            "agent_id": registered_agent,
            "query": "anything",
        })

        data = parse_result(result)
        assert data["success"] is True
        assert data["discoveries"][0]["by"] == "TestAgent"  # live-resolved fallback


class TestUtcTimestamps:
    """Bug B: write-path timestamps must be UTC, not local TZ."""

    @pytest.mark.asyncio
    async def test_store_emits_utc_timestamps(
        self, patch_common, registered_agent
    ):
        """Discovery id, timestamp, and provenance.captured_at are all UTC-aware."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph
        from datetime import datetime

        result = await handle_store_knowledge_graph({
            "agent_id": registered_agent,
            "summary": "UTC timestamp test",
            "discovery_type": "note",
        })

        data = parse_result(result)
        assert data["success"] is True
        discovery = mock_graph.add_discovery.call_args[0][0]

        # All three timestamps must parse as UTC-aware (offset present)
        for label, value in (
            ("id", discovery.id),
            ("timestamp", discovery.timestamp),
            ("captured_at", discovery.provenance.get("captured_at")),
        ):
            assert value, f"{label} is empty"
            parsed = datetime.fromisoformat(value)
            assert parsed.tzinfo is not None, f"{label} is TZ-naive: {value}"
            assert parsed.utcoffset().total_seconds() == 0, (
                f"{label} is not UTC: {value}"
            )

        # id and captured_at represent the same instant (within a few ms)
        id_dt = datetime.fromisoformat(discovery.id)
        captured_dt = datetime.fromisoformat(discovery.provenance["captured_at"])
        assert abs((id_dt - captured_dt).total_seconds()) < 1.0


class TestMonotonicDiscoveryId:
    """Discovery ids must be collision-free: a bare timestamp PK + the
    storage layer's ON CONFLICT (id) DO UPDATE silently overwrote any two
    writes that landed in the same microsecond (batch loops, rapid stores)."""

    def test_new_discovery_id_strictly_monotonic_under_same_microsecond(self):
        """Even when wall-clock now() repeats, ids are unique, increasing, ISO/UTC."""
        from datetime import datetime, timezone
        from unittest.mock import patch as _patch
        import src.mcp_handlers.knowledge.mutation_helpers as h

        frozen = datetime(2026, 6, 13, 20, 36, 40, 123456, tzinfo=timezone.utc)
        with _patch.object(h, "_last_discovery_id_dt", None):
            with _patch("src.mcp_handlers.knowledge.mutation_helpers.datetime") as mock_dt:
                # now() always returns the same instant; fromisoformat/etc. pass through
                mock_dt.now.return_value = frozen
                ids = [h._new_discovery_id() for _ in range(5)]

        assert len(set(ids)) == 5, f"ids collided: {ids}"
        assert ids == sorted(ids), "ids must be strictly increasing"
        for value in ids:
            parsed = datetime.fromisoformat(value)
            assert parsed.tzinfo is not None and parsed.utcoffset().total_seconds() == 0

    @pytest.mark.asyncio
    async def test_add_new_discovery_requests_an_insert_only_write(self):
        import src.mcp_handlers.knowledge.mutation_helpers as h

        graph = MagicMock()
        graph.add_discovery = AsyncMock()
        node = make_discovery(id=h._new_discovery_id())
        minted = node.id

        await h._add_new_discovery(graph, node)

        graph.add_discovery.assert_awaited_once_with(node, must_be_new=True)
        assert node.id == minted

    @pytest.mark.asyncio
    async def test_add_new_discovery_mints_a_later_id_after_a_collision(self):
        """Two processes (or a stepped-back clock) minted the same id: the
        second writer keeps its entry under a new id instead of replacing the
        first writer's."""
        from datetime import datetime
        from src.knowledge_graph import DiscoveryIdCollision
        import src.mcp_handlers.knowledge.mutation_helpers as h

        attempted: list[str] = []

        async def add(node, **kwargs):
            assert kwargs == {"must_be_new": True}
            attempted.append(node.id)
            if len(attempted) == 1:
                raise DiscoveryIdCollision(node.id)

        graph = MagicMock()
        graph.add_discovery = AsyncMock(side_effect=add)
        node = make_discovery(id=h._new_discovery_id())

        await h._add_new_discovery(graph, node)

        assert len(attempted) == 2 and attempted[0] != attempted[1]
        assert node.id == attempted[1], "callers must see the id that was stored"
        assert datetime.fromisoformat(attempted[1]) > datetime.fromisoformat(attempted[0])

    @pytest.mark.asyncio
    async def test_add_new_discovery_gives_up_loudly(self):
        from src.knowledge_graph import DiscoveryIdCollision
        import src.mcp_handlers.knowledge.mutation_helpers as h

        graph = MagicMock()
        graph.add_discovery = AsyncMock(side_effect=lambda node, **kw: (_ for _ in ()).throw(
            DiscoveryIdCollision(node.id)
        ))
        node = make_discovery(id=h._new_discovery_id())

        with pytest.raises(DiscoveryIdCollision):
            await h._add_new_discovery(graph, node)

        assert graph.add_discovery.await_count == h._NEW_DISCOVERY_ATTEMPTS

    @pytest.mark.asyncio
    async def test_store_reports_the_id_that_was_stored_after_a_collision(
        self, patch_common, registered_agent
    ):
        """The response and the write must name the same, re-minted id."""
        mock_mcp_server, mock_graph = patch_common
        from src.knowledge_graph import DiscoveryIdCollision
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        attempted: list[str] = []

        async def add(node, **kwargs):
            attempted.append(node.id)
            if len(attempted) == 1:
                raise DiscoveryIdCollision(node.id)

        mock_graph.add_discovery = AsyncMock(side_effect=add)

        result = await handle_store_knowledge_graph({
            "agent_id": registered_agent,
            "summary": "Written by the second of two colliding writers",
        })

        data = parse_result(result)
        assert data["success"] is True
        assert len(attempted) == 2
        assert attempted[0] != attempted[1]
        assert attempted[1] in json.dumps(data)
        assert attempted[0] not in json.dumps(data)

    @pytest.mark.asyncio
    async def test_batch_store_produces_unique_ids(self, patch_common, registered_agent):
        """A batch of discoveries never reuses a discovery_id."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        result = await handle_store_knowledge_graph({
            "agent_id": registered_agent,
            "discoveries": [
                {"discovery_type": "note", "summary": f"Note {i}"}
                for i in range(5)
            ],
        })

        data = parse_result(result)
        assert data["success"] is True
        assert data["success_count"] == 5
        stored_ids = [d.id for (d,), _ in
                      (c for c in mock_graph.add_discovery.call_args_list)]
        assert len(set(stored_ids)) == 5, f"batch ids collided: {stored_ids}"


class TestBatchStoreBroadcastAndSeverity:
    @pytest.mark.asyncio
    async def test_batch_store_emits_knowledge_write_per_item(
        self, patch_common, registered_agent
    ):
        """Batch writes reach the live timeline (parity with single-write path)."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        with patch(
            "src.mcp_handlers.knowledge.handlers.broadcaster_instance.broadcast_event",
            new_callable=AsyncMock,
        ) as bc:
            result = await handle_store_knowledge_graph({
                "agent_id": registered_agent,
                "discoveries": [
                    {"discovery_type": "note", "summary": "First"},
                    {"discovery_type": "note", "summary": "Second"},
                ],
            })

        data = parse_result(result)
        assert data["success"] is True
        write_calls = [
            c for c in bc.await_args_list
            if c.args and c.args[0] == "knowledge_write"
        ]
        assert len(write_calls) == 2, "expected one knowledge_write per stored item"

    @pytest.mark.asyncio
    async def test_batch_store_invalid_severity_stored_unset_with_warning(
        self, patch_common, registered_agent
    ):
        """Invalid severity is dropped (not fabricated as 'medium') and warned."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        result = await handle_store_knowledge_graph({
            "agent_id": registered_agent,
            "discoveries": [
                {
                    "discovery_type": "note",
                    "summary": "Bad severity",
                    "severity": "ultra_critical",
                },
            ],
        })

        data = parse_result(result)
        assert data["success"] is True
        assert data["success_count"] == 1
        stored_discovery = mock_graph.add_discovery.call_args[0][0]
        assert stored_discovery.severity is None, "invalid severity must not become 'medium'"
        assert any("ultra_critical" in w for w in data.get("warnings", []))


# ============================================================================
# superseded_by field round-trip (KG hygiene v1)
# ============================================================================

def test_discovery_node_superseded_by_round_trip():
    """superseded_by field round-trips through to_dict/from_dict."""
    d = DiscoveryNode(
        id="disc-new",
        agent_id="a",
        type="note",
        summary="replaces older",
    )
    assert d.superseded_by is None  # default

    d2 = DiscoveryNode(
        id="disc-old",
        agent_id="a",
        type="note",
        summary="superseded by disc-new",
        status="superseded",
        superseded_by="disc-new",
    )
    serialized = d2.to_dict()
    assert serialized["status"] == "superseded"
    assert serialized["superseded_by"] == "disc-new"

    rehydrated = DiscoveryNode.from_dict(serialized)
    assert rehydrated.status == "superseded"
    assert rehydrated.superseded_by == "disc-new"


def test_discovery_node_superseded_by_omitted_when_none():
    """to_dict does not emit superseded_by key when None (keeps payload lean)."""
    d = DiscoveryNode(id="x", agent_id="a", type="note", summary="s")
    assert "superseded_by" not in d.to_dict()


# ============================================================================
# supersedes: parameter on knowledge action=store (KG hygiene v1)
# ============================================================================


class TestSupersedes:

    @pytest.mark.asyncio
    async def test_supersedes_flips_predecessor_status(
        self, patch_common, registered_agent,
    ):
        """supersedes=<old_id> flips old discovery's status to 'superseded'
        and sets superseded_by pointing at the new discovery."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        predecessor = DiscoveryNode(
            id="old-disc-1",
            agent_id="other-agent",
            type="note",
            summary="original",
            status="open",
            tags=["routine"],
        )
        mock_graph.get_discovery = AsyncMock(return_value=predecessor)
        mock_graph.supersede_discovery = AsyncMock(return_value={"success": True})

        result = await handle_store_knowledge_graph({
            "agent_id": registered_agent,
            "summary": "replaces old-disc-1",
            "supersedes": "old-disc-1",
        })

        data = parse_result(result)
        assert data["success"] is True
        new_id = data["discovery_id"]

        # Predecessor must have been flipped
        mock_graph.update_discovery.assert_awaited_once()
        call_args = mock_graph.update_discovery.await_args
        assert call_args[0][0] == "old-disc-1"
        updates = call_args[0][1]
        assert updates["status"] == "superseded"
        assert updates["superseded_by"] == new_id

        # Write-path fix (2026-06-21): the directed SUPERSEDES edge is recorded,
        # not just the status — new supersedes old.
        mock_graph.supersede_discovery.assert_awaited_once_with(
            new_id=new_id, old_id="old-disc-1"
        )

        # Response surfaces the supersession
        assert data.get("superseded") == "old-disc-1"

    @pytest.mark.asyncio
    async def test_supersedes_vetoed_for_permanent_predecessor(
        self, patch_common, registered_agent,
    ):
        """Permanent-tagged predecessors cannot be auto-flipped to superseded."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        # tag "permanent" → get_lifecycle_policy returns "permanent"
        # (This note used to record the type/handler mismatch as an "existing
        # inconsistency" to route around. It was a bug: PERMANENT_TYPES named a
        # value DiscoveryType cannot hold, so type-based permanence was dead
        # for every architectural decision. Fixed 2026-09-08; the tag path is
        # still the right fixture here because this test is about tags.)
        permanent_predecessor = DiscoveryNode(
            id="perm-1",
            agent_id="other-agent",
            type="note",
            summary="ADR: schema choice",
            status="open",
            tags=["permanent"],
        )
        mock_graph.get_discovery = AsyncMock(return_value=permanent_predecessor)

        result = await handle_store_knowledge_graph({
            "agent_id": registered_agent,
            "summary": "tries to supersede ADR",
            "supersedes": "perm-1",
        })

        data = parse_result(result)
        # Veto must come BEFORE the new discovery is stored
        mock_graph.add_discovery.assert_not_awaited()
        mock_graph.update_discovery.assert_not_awaited()
        # Error response, not success
        assert data.get("success") is False
        assert "permanent" in data.get("error", "").lower()

    @pytest.mark.asyncio
    async def test_supersedes_missing_predecessor_warns_not_errors(
        self, patch_common, registered_agent,
    ):
        """Missing predecessor surfaces as warning; new discovery still stored."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        mock_graph.get_discovery = AsyncMock(return_value=None)  # not found

        result = await handle_store_knowledge_graph({
            "agent_id": registered_agent,
            "summary": "thinks it supersedes a ghost",
            "supersedes": "ghost-id",
        })

        data = parse_result(result)
        assert data["success"] is True
        assert "discovery_id" in data  # new entry was still stored
        mock_graph.add_discovery.assert_awaited_once()
        mock_graph.update_discovery.assert_not_awaited()
        assert "_supersedes_warning" in data

    @pytest.mark.asyncio
    async def test_supersedes_empty_string_rejected(
        self, patch_common, registered_agent,
    ):
        """supersedes='' is a parameter error, not silently ignored."""
        mock_mcp_server, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        result = await handle_store_knowledge_graph({
            "agent_id": registered_agent,
            "summary": "tries with empty",
            "supersedes": "",
        })

        data = parse_result(result)
        assert data.get("success") is False
        mock_graph.add_discovery.assert_not_awaited()


# ============================================================================
# response_to: one contract for store, batch store and note
# ============================================================================

_PARENT_ID = "2026-01-01T00:00:00.000000"

# Each value is a response_to the caller supplied but that cannot become a
# typed link. Before the shared parser, the batch path stored the item
# unthreaded for the unknown type, and every path did so for the rest.
_UNTHREADABLE_RESPONSE_TO = {
    "unknown_type": {"discovery_id": _PARENT_ID, "response_type": "not_a_type"},
    "missing_type": {"discovery_id": _PARENT_ID},
    "missing_id": {"response_type": "extend"},
    "none_id": {"discovery_id": None, "response_type": "extend"},
    "blank_id": {"discovery_id": "   ", "response_type": "extend"},
    "bare_string": _PARENT_ID,
}


class TestResponseToContract:

    async def _write(self, path, agent, response_to):
        from src.mcp_handlers.knowledge.handlers import (
            handle_leave_note,
            handle_store_knowledge_graph,
        )

        if path == "store":
            return await handle_store_knowledge_graph({
                "agent_id": agent, "summary": "reply", "discovery_type": "note",
                "response_to": response_to,
            })
        if path == "note":
            return await handle_leave_note({
                "agent_id": agent, "summary": "reply", "response_to": response_to,
            })
        return await handle_store_knowledge_graph({
            "agent_id": agent,
            "discoveries": [
                {"discovery_type": "note", "summary": "reply", "response_to": response_to},
            ],
        })

    @pytest.mark.asyncio
    @pytest.mark.parametrize("path", ["store", "batch", "note"])
    async def test_valid_link_threads_on_every_path(self, path, patch_common, registered_agent):
        _, mock_graph = patch_common

        result = await self._write(
            path, registered_agent,
            {"discovery_id": f"  {_PARENT_ID} ", "response_type": "EXTEND"},
        )

        assert parse_result(result)["success"] is True
        stored = mock_graph.add_discovery.await_args.args[0]
        assert stored.response_to.discovery_id == _PARENT_ID
        assert stored.response_to.response_type == "extend"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("path", ["store", "note"])
    @pytest.mark.parametrize("case", sorted(_UNTHREADABLE_RESPONSE_TO))
    async def test_single_write_refuses_an_unthreadable_link(
        self, path, case, patch_common, registered_agent
    ):
        _, mock_graph = patch_common

        result = await self._write(path, registered_agent, _UNTHREADABLE_RESPONSE_TO[case])

        data = parse_result(result)
        assert data["success"] is False
        assert "response_to" in data["error"] or "response_type" in data["error"]
        mock_graph.add_discovery.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("case", sorted(_UNTHREADABLE_RESPONSE_TO))
    async def test_batch_fails_only_the_unthreadable_item(
        self, case, patch_common, registered_agent
    ):
        _, mock_graph = patch_common
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        result = await handle_store_knowledge_graph({
            "agent_id": registered_agent,
            "discoveries": [
                {"discovery_type": "note", "summary": "bad link",
                 "response_to": _UNTHREADABLE_RESPONSE_TO[case]},
                {"discovery_type": "note", "summary": "plain sibling"},
            ],
        })

        data = parse_result(result)
        assert data["success_count"] == 1
        assert data["error_count"] == 1
        assert data["errors"][0].startswith("Discovery 0:")
        mock_graph.add_discovery.assert_awaited_once()
        assert mock_graph.add_discovery.await_args.args[0].summary == "plain sibling"


# ============================================================================
# Server-inferred bindings (#2695): the strict check-in gate's exemption
# ============================================================================


@pytest.fixture
def inferred_env(patch_common, registered_agent):
    """The handler sees ``registered_agent`` as this session's binding.

    ``set_origin`` sets the proof origin; ``set_exempt`` drives the shared
    exemption predicate through the two sources it reads (``exempt`` True or
    False, or "error" to make the first predicate raise). Strict identity is
    on unless a test turns it off.
    """
    from src.mcp_handlers.context import set_session_proof_origin

    mock_mcp_server, mock_graph = patch_common
    state = {"earned": False, "asked": []}

    class _DB:
        async def is_substrate_earned(self, agent_id):
            state["asked"].append(agent_id)
            if state["earned"] == "error":
                raise RuntimeError("substrate_claims unavailable")
            return state["earned"]

    async def _verify(agent_uuid, **kwargs):
        # After a first-predicate error the second one would say exempt, so a
        # test passes only if the error itself fails closed.
        return {"conditions": {"dedicated_substrate": state["earned"] == "error"}}

    def set_exempt(value):
        state["earned"] = value

    with patch("src.mcp_handlers.context.get_context_agent_id", return_value=registered_agent), \
         patch("src.db.get_db", return_value=_DB()), \
         patch(
             "src.identity.substrate.verify_substrate_earned",
             AsyncMock(side_effect=_verify),
         ), \
         patch(
             "src.mcp_handlers.identity_bootstrap.is_strict_identity_required",
             return_value=True,
         ) as strict:
        try:
            yield SimpleNamespace(
                agent=registered_agent,
                graph=mock_graph,
                set_origin=set_session_proof_origin,
                set_exempt=set_exempt,
                asked=state["asked"],
                strict=strict,
            )
        finally:
            set_session_proof_origin(None)


def _assert_response_does_not_credit(data, agent):
    """No author field of an anonymous write's response names ``agent``."""
    for block in (data.get("agent") or {}, data.get("agent_signature") or {}):
        for key in ("uuid", "agent_id", "structured_agent_id", "display_name"):
            assert block.get(key) != agent, (key, block)
    assert agent not in data.get("message", "")


def _store_args(agent_id, severity):
    return {"agent_id": agent_id, "summary": f"a {severity} finding", "severity": severity}


class TestInferredBindingWriter:
    """Every cell: proof origin x exemption x severity band."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("severity", ["low", "medium", "high", "critical"])
    @pytest.mark.parametrize("exempt", [True, False])
    async def test_caller_proven_binding_keeps_its_agent(self, inferred_env, exempt, severity):
        """A caller-proven binding writes as its agent, exempt or not."""
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        inferred_env.set_origin("caller_asserted")
        inferred_env.set_exempt(exempt)
        data = parse_result(
            await handle_store_knowledge_graph(_store_args(inferred_env.agent, severity))
        )

        assert data["success"] is True
        assert data.get("agent_mode") != "anonymous"
        assert inferred_env.graph.add_discovery.call_args[0][0].agent_id == inferred_env.agent

    @pytest.mark.asyncio
    @pytest.mark.parametrize("severity", ["low", "medium", "high", "critical"])
    async def test_exempt_resident_on_inferred_binding_keeps_its_agent(self, inferred_env, severity):
        """A substrate-earned resident resolves by fingerprint by design: the
        check-in gate lets it through, and so does the knowledge write."""
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        inferred_env.set_origin("server_inferred")
        inferred_env.set_exempt(True)
        data = parse_result(
            await handle_store_knowledge_graph(_store_args(inferred_env.agent, severity))
        )

        assert data["success"] is True
        assert data.get("agent_mode") != "anonymous"
        assert inferred_env.graph.add_discovery.call_args[0][0].agent_id == inferred_env.agent

    @pytest.mark.asyncio
    async def test_unexempt_inferred_batch_response_does_not_credit_the_agent(self, inferred_env):
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        inferred_env.set_origin("server_inferred")
        inferred_env.set_exempt(False)
        data = parse_result(
            await handle_store_knowledge_graph({
                "agent_id": inferred_env.agent,
                "discoveries": [{"summary": "one", "discovery_type": "note"}],
            })
        )

        written = inferred_env.graph.add_discovery.call_args[0][0].agent_id
        assert written.startswith("anonkg_")
        _assert_response_does_not_credit(data, inferred_env.agent)

    @pytest.mark.asyncio
    async def test_unexempt_inferred_low_update_response_does_not_credit_the_agent(self, inferred_env):
        from src.mcp_handlers.knowledge.handlers import handle_update_discovery_status_graph

        inferred_env.set_origin("server_inferred")
        inferred_env.set_exempt(False)
        inferred_env.graph.get_discovery = AsyncMock(
            return_value=make_discovery(id="d1", agent_id="someone-else", severity="low")
        )
        data = parse_result(
            await handle_update_discovery_status_graph({
                "agent_id": inferred_env.agent,
                "discovery_id": "d1",
                "status": "resolved",
            })
        )

        assert data["success"] is True
        inferred_env.graph.update_discovery.assert_awaited()
        _assert_response_does_not_credit(data, inferred_env.agent)

    @pytest.mark.asyncio
    async def test_dedicated_substrate_resident_is_exempt_too(self, inferred_env):
        """The second source of the exemption: dedicated_substrate."""
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        inferred_env.set_origin("server_inferred")
        inferred_env.set_exempt(False)
        with patch(
            "src.identity.substrate.verify_substrate_earned",
            AsyncMock(return_value={"conditions": {"dedicated_substrate": True}}),
        ):
            data = parse_result(
                await handle_store_knowledge_graph(_store_args(inferred_env.agent, "high"))
            )

        assert data["success"] is True
        assert inferred_env.graph.add_discovery.call_args[0][0].agent_id == inferred_env.agent

    @pytest.mark.asyncio
    @pytest.mark.parametrize("exempt", [False, "error"])
    @pytest.mark.parametrize("severity", ["low", "medium"])
    async def test_unexempt_inferred_low_write_goes_anonymous(self, inferred_env, exempt, severity):
        """The fingerprint matched some agent; the write does not credit it.
        A predicate error counts as not exempt."""
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        inferred_env.set_origin("server_inferred")
        inferred_env.set_exempt(exempt)
        data = parse_result(
            await handle_store_knowledge_graph(_store_args(inferred_env.agent, severity))
        )

        assert data["success"] is True
        assert data["agent_mode"] == "anonymous"
        written = inferred_env.graph.add_discovery.call_args[0][0].agent_id
        assert written.startswith("anonkg_") and written != inferred_env.agent
        _assert_response_does_not_credit(data, inferred_env.agent)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("exempt", [False, "error"])
    @pytest.mark.parametrize("severity", ["high", "critical"])
    async def test_unexempt_inferred_gated_write_is_refused(self, inferred_env, exempt, severity):
        """A gated write needs a proven agent: refused the way the strict
        check-in gate refuses, pointing at the caller's client_session_id.
        A predicate error fails closed."""
        from src.mcp_handlers.identity_bootstrap import identity_refusal_status
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        inferred_env.set_origin("server_inferred")
        inferred_env.set_exempt(exempt)
        data = parse_result(
            await handle_store_knowledge_graph(_store_args(inferred_env.agent, severity))
        )

        assert identity_refusal_status(data) == "identity_required"
        assert data["refused"] is True
        assert "client_session_id" in data["next_step"]
        assert data["safe_options"][0]["action"] == "retry_with_client_session_id"
        assert data["safe_options"][0]["call"].startswith("store_finding(")
        read_only = next(o for o in data["safe_options"] if o["action"] == "stay_read_only")
        assert read_only["call"].startswith("search_shared_memory(")
        assert data["surface_context"]["proof_origin"] == "server_inferred"
        inferred_env.graph.add_discovery.assert_not_called()

    @pytest.mark.asyncio
    async def test_gated_refusal_follows_the_strict_switch(self, inferred_env):
        """With strict identity off the registered-agent path runs as before."""
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        inferred_env.strict.return_value = False
        inferred_env.set_origin("server_inferred")
        inferred_env.set_exempt(False)
        data = parse_result(
            await handle_store_knowledge_graph(_store_args(inferred_env.agent, "high"))
        )

        assert data["success"] is True
        assert inferred_env.graph.add_discovery.call_args[0][0].agent_id == inferred_env.agent

    @pytest.mark.asyncio
    async def test_exemption_ignores_a_named_agent_id(self, inferred_env, mock_mcp_server):
        """The predicate is asked of the session's binding, not of an agent_id
        the call names, so naming a resident does not borrow its exemption."""
        from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

        inferred_env.set_origin("server_inferred")
        inferred_env.set_exempt(False)
        data = parse_result(
            await handle_store_knowledge_graph(_store_args("some-resident", "low"))
        )

        assert data["agent_mode"] == "anonymous"
        assert inferred_env.asked == [inferred_env.agent]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "origin, exempt, anonymous",
        [
            ("server_inferred", True, False),
            ("server_inferred", False, True),
            ("server_inferred", "error", True),
            ("caller_asserted", False, False),
        ],
    )
    async def test_note_follows_the_same_rule(self, inferred_env, origin, exempt, anonymous):
        from src.mcp_handlers.knowledge.handlers import handle_knowledge_note

        inferred_env.set_origin(origin)
        inferred_env.set_exempt(exempt)
        data = parse_result(
            await handle_knowledge_note({"agent_id": inferred_env.agent, "summary": "a note"})
        )

        assert data["success"] is True
        written = inferred_env.graph.add_discovery.call_args[0][0].agent_id
        if anonymous:
            assert written.startswith("anonkg_")
            _assert_response_does_not_credit(data, inferred_env.agent)
        else:
            assert written == inferred_env.agent

    @pytest.mark.parametrize(
        "exempt, expect",
        [(True, "agent"), (False, "refused"), (None, "refused")],
    )
    def test_gated_update_follows_the_same_rule(self, inferred_env, exempt, expect):
        """Escalating or editing a high finding on an inferred binding is the
        same gated write; None (not asked) fails closed."""
        from src.mcp_handlers.knowledge.handlers import (
            _KnowledgeUpdateRequest,
            _UpdateResponseError,
            _resolve_update_writer,
        )

        inferred_env.set_origin("server_inferred")
        request = _KnowledgeUpdateRequest(
            arguments={"agent_id": inferred_env.agent},
            discovery_id="d1", status=None, details=None, resolution_note=None,
            summary=None, severity="high", discovery_type=None, tags=None,
            superseded_by=None,
        )
        discovery = make_discovery(agent_id=inferred_env.agent, severity="low")
        if expect == "agent":
            assert _resolve_update_writer(request, discovery, inferred_exempt=exempt) == inferred_env.agent
        else:
            with pytest.raises(_UpdateResponseError) as raised:
                _resolve_update_writer(request, discovery, inferred_exempt=exempt)
            payload = json.loads(raised.value.response.text)
            assert payload["status"] == "identity_required"
            # A refused update is pointed at the update tool, never the store
            # tool, which would mint a second finding.
            calls = " ".join(option["call"] for option in payload["safe_options"])
            assert "update_finding(" in calls and "store_finding(" not in calls
            assert "update_finding" in payload["next_step"]

    def test_timeout_recovery_does_not_guess_an_inferred_author(self, inferred_env):
        from src.mcp_handlers.knowledge.handlers import resolve_knowledge_write_author

        inferred_env.set_origin("server_inferred")
        assert resolve_knowledge_write_author({"summary": "s"}, store=True) is None


class TestCallerProofExemptionPredicate:
    """The one predicate the check-in gate and the knowledge path share."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "earned, conditions, expected",
        [
            (True, {}, True),
            (False, {"dedicated_substrate": True}, True),
            (False, {"dedicated_substrate": False}, False),
            (False, None, False),
        ],
    )
    async def test_sources(self, earned, conditions, expected):
        from src.mcp_handlers.identity_bootstrap import is_exempt_from_caller_proof

        db = SimpleNamespace(is_substrate_earned=AsyncMock(return_value=earned))
        with patch("src.db.get_db", return_value=db), patch(
            "src.identity.substrate.verify_substrate_earned",
            AsyncMock(return_value={"conditions": conditions}),
        ):
            assert await is_exempt_from_caller_proof("u-1") is expected

    @pytest.mark.asyncio
    @pytest.mark.parametrize("which", ["earned", "verify"])
    async def test_predicate_error_fails_closed(self, which):
        from src.mcp_handlers.identity_bootstrap import is_exempt_from_caller_proof

        boom = AsyncMock(side_effect=RuntimeError("down"))
        db = SimpleNamespace(
            is_substrate_earned=boom if which == "earned" else AsyncMock(return_value=False)
        )
        # When the first predicate raises, the second would say exempt: the
        # test passes only if the error fails closed rather than falling through.
        with patch("src.db.get_db", return_value=db), patch(
            "src.identity.substrate.verify_substrate_earned",
            boom if which == "verify"
            else AsyncMock(return_value={"conditions": {"dedicated_substrate": True}}),
        ):
            assert await is_exempt_from_caller_proof("u-1") is False

    @pytest.mark.asyncio
    async def test_no_agent_is_not_exempt(self):
        from src.mcp_handlers.identity_bootstrap import is_exempt_from_caller_proof

        assert await is_exempt_from_caller_proof(None) is False

    def test_the_check_in_gate_uses_the_shared_predicate(self):
        """No second definition: the gate calls the shared helper."""
        import inspect
        from src.mcp_handlers.updates import phases

        source = inspect.getsource(phases.resolve_identity_and_guards)
        assert "is_exempt_from_caller_proof" in source
        assert "is_substrate_earned" not in source
