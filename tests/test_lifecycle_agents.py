"""
Comprehensive tests for src/mcp_handlers/lifecycle.py - Agent lifecycle handlers.

Covers: handle_list_agents, handle_get_agent_metadata, handle_update_agent_metadata,
        handle_archive_agent, handle_delete_agent, handle_archive_old_test_agents,
        handle_archive_orphan_agents, handle_mark_response_complete,
        handle_self_recovery_review,
        handle_detect_stuck_agents, handle_ping_agent.
"""

import pytest
from tests.lifecycle_auth import operator_caller, no_operator, bound_caller
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from datetime import datetime, timezone, timedelta
from unittest.mock import patch, MagicMock, AsyncMock

project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

from tests.helpers import parse_result as _parse, make_agent_meta, make_mock_server, patch_lifecycle_server, patch_agent_storage


# ============================================================================
# lifecycle schemas
# ============================================================================

class TestAgentListSchemas:
    """Schema regressions for dashboard/MCP agent list arguments."""

    def test_consolidated_agent_schema_exposes_list_options(self):
        from src.mcp_handlers.schemas.lifecycle import AgentParams

        for field in (
            "include_metrics",
            "recent_days",
            "limit",
            "min_updates",
            "status_filter",
            "grouped",
        ):
            assert field in AgentParams.model_fields

    def test_agent_list_advanced_options_imply_full_mode(self):
        from src.mcp_handlers.schemas.lifecycle import AgentParams

        params = AgentParams.model_validate({
            "action": "list",
            "include_metrics": True,
            "recent_days": "30",
            "limit": "200",
            "min_updates": "0",
            "status_filter": "all",
            "grouped": "false",
        }).model_dump()

        assert params["lite"] is False
        assert params["include_metrics"] is True
        assert params["recent_days"] == 30
        assert params["limit"] == 200
        assert params["min_updates"] == 0
        assert params["status_filter"] == "all"
        assert params["grouped"] is False

    def test_explicit_lite_true_is_respected_with_list_options(self):
        from src.mcp_handlers.schemas.lifecycle import AgentParams

        params = AgentParams.model_validate({
            "action": "list",
            "lite": "true",
            "include_metrics": True,
            "limit": 200,
        }).model_dump()

        assert params["lite"] is True


# ============================================================================
# handle_list_agents - Lite Mode
# ============================================================================

class TestListAgentsLite:

    @pytest.fixture
    def server(self):
        return make_mock_server()

    @pytest.mark.asyncio
    async def test_empty_returns_empty_agents(self, server):
        with patch_lifecycle_server(server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({"lite": True})
            data = _parse(result)
            assert data["agents"] == []
            assert data["total_all"] == 0
            assert data["shown"] == 0
            assert data["matching"] == 0

    @pytest.mark.asyncio
    async def test_lists_active_agents_with_labels(self, server):
        server.agent_metadata = {
            "a1": make_agent_meta(label="Alpha", total_updates=10),
            "a2": make_agent_meta(label="Beta", total_updates=3),
        }
        with patch_lifecycle_server(server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({"lite": True})
            data = _parse(result)
            assert data["total_all"] == 2
            assert len(data["agents"]) == 2
            labels = [a["label"] for a in data["agents"]]
            assert "Alpha" in labels
            assert "Beta" in labels

    @pytest.mark.asyncio
    async def test_filters_test_agents_by_default(self, server):
        server.agent_metadata = {
            "real-agent": make_agent_meta(label="Real", total_updates=5),
            "test_agent_1": make_agent_meta(label="Tester", total_updates=5),
        }
        with patch_lifecycle_server(server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({"lite": True, "include_test_agents": False})
            data = _parse(result)
            ids = [a["id"] for a in data["agents"]]
            assert "real-agent" in ids
            assert "test_agent_1" not in ids

    @pytest.mark.asyncio
    async def test_includes_test_agents_when_requested(self, server):
        server.agent_metadata = {
            "real-agent": make_agent_meta(label="Real", total_updates=5),
            "test_agent_1": make_agent_meta(label="Tester", total_updates=5),
        }
        with patch_lifecycle_server(server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({"lite": True, "include_test_agents": True})
            data = _parse(result)
            ids = [a["id"] for a in data["agents"]]
            assert "test_agent_1" in ids

    @pytest.mark.asyncio
    async def test_filters_archived_agents_by_default(self, server):
        server.agent_metadata = {
            "active-1": make_agent_meta(status="active", total_updates=5),
            "archived-1": make_agent_meta(status="archived", total_updates=5),
        }
        with patch_lifecycle_server(server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({"lite": True})
            data = _parse(result)
            ids = [a["id"] for a in data["agents"]]
            assert "active-1" in ids
            assert "archived-1" not in ids

    @pytest.mark.asyncio
    async def test_respects_limit_parameter(self, server):
        server.agent_metadata = {
            f"agent-{i}": make_agent_meta(label=f"Agent{i}", total_updates=i + 1)
            for i in range(10)
        }
        with patch_lifecycle_server(server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({"lite": True, "limit": 3})
            data = _parse(result)
            assert data["shown"] == 3
            assert len(data["agents"]) == 3

    @pytest.mark.asyncio
    async def test_filters_by_recency(self, server):
        recent = datetime.now(timezone.utc).isoformat()
        old = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
        server.agent_metadata = {
            "recent-one": make_agent_meta(last_update=recent, total_updates=5),
            "old-one": make_agent_meta(last_update=old, total_updates=5),
        }
        with patch_lifecycle_server(server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({"lite": True, "recent_days": 7})
            data = _parse(result)
            ids = [a["id"] for a in data["agents"]]
            assert "recent-one" in ids
            assert "old-one" not in ids

    @pytest.mark.asyncio
    async def test_recent_days_zero_shows_all(self, server):
        old = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
        server.agent_metadata = {
            "old-agent": make_agent_meta(last_update=old, total_updates=5),
        }
        with patch_lifecycle_server(server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({"lite": True, "recent_days": 0})
            data = _parse(result)
            ids = [a["id"] for a in data["agents"]]
            assert "old-agent" in ids

    @pytest.mark.asyncio
    async def test_min_updates_filter(self, server):
        server.agent_metadata = {
            "active-agent": make_agent_meta(total_updates=10),
            "ghost-agent": make_agent_meta(total_updates=0),
        }
        with patch_lifecycle_server(server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({"lite": True, "min_updates": 5})
            data = _parse(result)
            ids = [a["id"] for a in data["agents"]]
            assert "active-agent" in ids
            assert "ghost-agent" not in ids

    @pytest.mark.asyncio
    async def test_named_only_true_filters_unlabeled(self, server):
        server.agent_metadata = {
            "labeled-agent": make_agent_meta(label="Named", total_updates=5),
            "unlabeled-agent": make_agent_meta(label=None, total_updates=5),
        }
        with patch_lifecycle_server(server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({"lite": True, "named_only": True})
            data = _parse(result)
            ids = [a["id"] for a in data["agents"]]
            assert "labeled-agent" in ids
            assert "unlabeled-agent" not in ids

    @pytest.mark.asyncio
    async def test_lite_exposes_lineage_fields(self, server):
        """Lite mode must surface parent_agent_id + spawn_reason so the
        dashboard can render lineage. Without these fields the DB-level
        parent/child relationship is invisible downstream (#lineage-visibility).
        """
        server.agent_metadata = {
            "parent-agent": make_agent_meta(label="Parent", total_updates=20),
            "child-agent": make_agent_meta(
                label="Child",
                total_updates=3,
                parent_agent_id="parent-agent",
                spawn_reason="new_session",
            ),
            "orphan-agent": make_agent_meta(label="Orphan", total_updates=2),
        }
        with patch_lifecycle_server(server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({"lite": True})
            data = _parse(result)
            by_id = {a["id"]: a for a in data["agents"]}
            assert by_id["child-agent"]["parent_agent_id"] == "parent-agent"
            assert by_id["child-agent"]["spawn_reason"] == "new_session"
            assert by_id["parent-agent"]["parent_agent_id"] is None
            assert by_id["parent-agent"]["spawn_reason"] is None
            assert by_id["orphan-agent"]["parent_agent_id"] is None

    @pytest.mark.asyncio
    async def test_lite_exposes_compact_supersession_metadata(self, server):
        meta = make_agent_meta(status="archived", label="Parent", total_updates=20)
        meta.lifecycle_events = [{
            "event": "archived",
            "reason": "lineage_succession",
            "timestamp": "2026-06-14T01:23:12+00:00",
        }]
        server.agent_metadata = {"parent-agent": meta}

        with patch_lifecycle_server(server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({
                "lite": True,
                "status_filter": "all",
                "recent_days": 0,
            })
            data = _parse(result)

        agent = data["agents"][0]
        assert agent["last_lifecycle_event"] == "archived"
        assert agent["last_lifecycle_reason"] == "lineage_succession"
        assert agent["last_lifecycle_at"] == "2026-06-14T01:23:12+00:00"
        assert agent["superseded"] is True
        assert agent["superseded_reason"] == "lineage_succession"
        assert "identity_view" not in agent

    @pytest.mark.asyncio
    async def test_lite_redacts_uuid_ids_for_non_operator(self, server):
        parent_uuid = "11111111-2222-3333-4444-555555555555"
        child_uuid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        server.agent_metadata = {
            parent_uuid: make_agent_meta(label="Parent", total_updates=20),
            child_uuid: make_agent_meta(
                label="Child",
                total_updates=3,
                parent_agent_id=parent_uuid,
                spawn_reason="new_session",
            ),
        }
        with patch_lifecycle_server(server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({"lite": True})
            data = _parse(result)

        by_label = {a["label"]: a for a in data["agents"]}
        assert by_label["Child"]["id"] == "Child"
        assert by_label["Child"]["uuid_redacted"] is True
        assert by_label["Child"]["parent_agent_id"] == "Parent"
        assert by_label["Child"]["parent_agent_id_redacted"] is True
        assert by_label["Parent"]["id"] == "Parent"

    @pytest.mark.asyncio
    async def test_lite_operator_can_see_uuid_ids(self, server, monkeypatch):
        parent_uuid = "11111111-2222-3333-4444-555555555555"
        child_uuid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        server.agent_metadata = {
            parent_uuid: make_agent_meta(label="Parent", total_updates=20),
            child_uuid: make_agent_meta(
                label="Child",
                total_updates=3,
                parent_agent_id=parent_uuid,
            ),
        }
        monkeypatch.setenv("UNITARES_OPERATOR_TOKENS", "test-operator-token")

        from src.mcp_handlers.context import (
            SessionSignals,
            reset_session_signals,
            set_session_signals,
        )

        token = set_session_signals(
            SessionSignals(unitares_operator_token="test-operator-token")
        )
        try:
            with patch_lifecycle_server(server):
                from src.mcp_handlers.lifecycle.handlers import handle_list_agents
                result = await handle_list_agents({"lite": True})
                data = _parse(result)
        finally:
            reset_session_signals(token)

        by_label = {a["label"]: a for a in data["agents"]}
        assert by_label["Child"]["id"] == child_uuid
        assert by_label["Child"]["parent_agent_id"] == parent_uuid
        assert "uuid_redacted" not in by_label["Child"]
        assert by_label["Parent"]["id"] == parent_uuid

    @pytest.mark.asyncio
    async def test_lite_non_operator_still_sees_own_uuid(self, server):
        self_uuid = "11111111-2222-3333-4444-555555555555"
        other_uuid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        server.agent_metadata = {
            self_uuid: make_agent_meta(label="Self", total_updates=20),
            other_uuid: make_agent_meta(label="Other", total_updates=3),
        }
        with patch_lifecycle_server(server), \
             patch("src.mcp_handlers.context.get_context_agent_id", return_value=self_uuid):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({"lite": True})
            data = _parse(result)

        by_label = {a["label"]: a for a in data["agents"]}
        assert by_label["Self"]["id"] == self_uuid
        assert by_label["Self"]["you"] is True
        assert by_label["Other"]["id"] == "Other"
        assert by_label["Other"]["uuid_redacted"] is True


# ============================================================================
# handle_list_agents - Non-Lite (Full) Mode
# ============================================================================

class TestListAgentsFull:

    @pytest.fixture
    def server(self):
        return make_mock_server()

    @pytest.mark.asyncio
    async def test_full_mode_with_grouped_output(self, server):
        server.agent_metadata = {
            "a1": make_agent_meta(status="active", label="One", total_updates=5, notes=""),
        }
        # Mock health_checker and get_or_create_monitor
        mock_monitor = MagicMock()
        mock_monitor.state = SimpleNamespace(
            E=0.7, I=0.3, S=0.5, V=0.0, coherence=0.8,
            lambda1=0.1, void_active=False, coherence_history=[]
        )
        mock_monitor.get_metrics.return_value = {
            "risk_score": 0.3, "current_risk": 0.3,
            "phi": 0.5, "verdict": "safe", "mean_risk": 0.3,
        }
        server.monitors = {"a1": mock_monitor}
        health_status = MagicMock()
        health_status.value = "healthy"
        server.health_checker = MagicMock()
        server.health_checker.get_health_status.return_value = (health_status, {})

        with patch_lifecycle_server(server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({
                "lite": False, "grouped": True, "include_metrics": True,
            })
            data = _parse(result)
            assert data["success"] is True
            assert "agents" in data
            assert "summary" in data

    @pytest.mark.asyncio
    async def test_full_mode_summary_only(self, server):
        server.agent_metadata = {
            "a1": make_agent_meta(status="active", label="One", total_updates=5, notes=""),
        }
        health_status = MagicMock()
        health_status.value = "healthy"
        server.health_checker = MagicMock()
        server.health_checker.get_health_status.return_value = (health_status, {})

        mock_monitor = MagicMock()
        mock_monitor.state = SimpleNamespace(
            E=0.7, I=0.3, S=0.5, V=0.0, coherence=0.8,
            lambda1=0.1, void_active=False, coherence_history=[]
        )
        mock_monitor.get_metrics.return_value = {
            "risk_score": 0.3, "current_risk": 0.3,
            "phi": 0.5, "verdict": "safe", "mean_risk": 0.3,
        }
        server.get_or_create_monitor.return_value = mock_monitor

        with patch_lifecycle_server(server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({
                "lite": False, "summary_only": True, "include_metrics": False,
            })
            data = _parse(result)
            assert "total" in data

    @pytest.mark.asyncio
    async def test_full_mode_pagination(self, server):
        server.agent_metadata = {
            f"a{i}": make_agent_meta(
                status="active", label=f"Agent{i}", total_updates=5, notes=""
            )
            for i in range(10)
        }
        health_status = MagicMock()
        health_status.value = "healthy"
        server.health_checker = MagicMock()
        server.health_checker.get_health_status.return_value = (health_status, {})

        mock_monitor = MagicMock()
        mock_monitor.state = SimpleNamespace(
            E=0.7, I=0.3, S=0.5, V=0.0, coherence=0.8,
            lambda1=0.1, void_active=False, coherence_history=[]
        )
        mock_monitor.get_metrics.return_value = {
            "risk_score": 0.3, "current_risk": 0.3,
            "phi": 0.5, "verdict": "safe", "mean_risk": 0.3,
        }
        server.get_or_create_monitor.return_value = mock_monitor

        with patch_lifecycle_server(server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({
                "lite": False, "grouped": False, "include_metrics": False,
                "limit": 3, "offset": 2,
            })
            data = _parse(result)
            assert data["summary"]["returned"] == 3
            assert data["summary"]["total"] == 10
            assert data["summary"]["offset"] == 2
            assert data["summary"]["limit"] == 3

    @pytest.mark.asyncio
    async def test_full_mode_trust_tier_batches_provisional_and_runs_after_pagination(self, server):
        """Trust-tier resolution runs after pagination and batches provisional lineage checks."""
        server.agent_metadata = {
            f"a{i}": make_agent_meta(
                status="active",
                label=f"Agent{i}",
                total_updates=10 - i,
                notes="",
                last_update=f"2026-11-20T00:0{9 - i}:00+00:00",
                trust_tier=None,
            )
            for i in range(5)
        }
        health_status = MagicMock()
        health_status.value = "healthy"
        server.health_checker = MagicMock()
        server.health_checker.get_health_status.return_value = (health_status, {})
        server.monitors = {}

        mock_conn = AsyncMock()
        mock_conn.fetch = AsyncMock(return_value=[])
        mock_db = MagicMock()
        mock_db.acquire = MagicMock(return_value=AsyncMock(
            __aenter__=AsyncMock(return_value=mock_conn),
            __aexit__=AsyncMock(return_value=False),
        ))
        mock_db.get_all_latest_agent_states = AsyncMock(return_value={})
        mock_db.get_identities_batch = AsyncMock(side_effect=lambda ids: {
            aid: SimpleNamespace(metadata={"trust_tier_anchor": True})
            for aid in ids
        })
        mock_db.get_provisional_lineage_set = AsyncMock(return_value={"a0"})
        mock_db.is_lineage_provisional = AsyncMock(
            side_effect=AssertionError("per-agent is_lineage_provisional N+1 must not run")
        )

        with patch_lifecycle_server(server), patch("src.db.get_db", return_value=mock_db):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({
                "lite": False,
                "grouped": False,
                "include_metrics": False,
                "limit": 2,
                "offset": 0,
            })
            data = _parse(result)

        assert data["summary"]["total"] == 5
        assert data["summary"]["returned"] == 2
        mock_db.get_identities_batch.assert_awaited_once_with(["a0", "a1"])
        mock_db.get_provisional_lineage_set.assert_awaited_once_with(["a0", "a1"])
        mock_db.is_lineage_provisional.assert_not_called()
        by_id = {a["agent_id"]: a for a in data["agents"]}
        assert by_id["a0"]["trust_tier"] == "provisional"
        assert by_id["a1"]["trust_tier"] != "provisional"
        assert server.agent_metadata["a0"].trust_tier == "provisional"
        assert server.agent_metadata["a2"].trust_tier is None

    @pytest.mark.asyncio
    async def test_full_mode_summary_only_skips_trust_tier_db_lookups(self, server):
        """summary_only returns only aggregates and must not query DB for trust tiers."""
        server.agent_metadata = {
            "a1": make_agent_meta(status="active", label="One", total_updates=5, notes="", trust_tier=None),
            "a2": make_agent_meta(status="active", label="Two", total_updates=2, notes="", trust_tier=None),
        }
        health_status = MagicMock()
        health_status.value = "healthy"
        server.health_checker = MagicMock()
        server.health_checker.get_health_status.return_value = (health_status, {})
        server.monitors = {}

        mock_conn = AsyncMock()
        mock_conn.fetch = AsyncMock(return_value=[])
        mock_db = MagicMock()
        mock_db.acquire = MagicMock(return_value=AsyncMock(
            __aenter__=AsyncMock(return_value=mock_conn),
            __aexit__=AsyncMock(return_value=False),
        ))
        mock_db.get_all_latest_agent_states = AsyncMock(return_value={})
        mock_db.get_identities_batch = AsyncMock(return_value={})
        mock_db.get_provisional_lineage_set = AsyncMock(return_value=set())

        with patch_lifecycle_server(server), patch("src.db.get_db", return_value=mock_db):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({
                "lite": False,
                "summary_only": True,
                "include_metrics": False,
            })
            data = _parse(result)

        assert data["total"] == 2
        mock_db.get_identities_batch.assert_not_awaited()
        mock_db.get_provisional_lineage_set.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_full_mode_exposes_lineage_fields(self, server):
        """Full mode agent_info must surface parent_agent_id + spawn_reason."""
        server.agent_metadata = {
            "parent-agent": make_agent_meta(
                status="active", label="Parent", total_updates=20, notes=""
            ),
            "child-agent": make_agent_meta(
                status="active",
                label="Child",
                total_updates=3,
                notes="",
                parent_agent_id="parent-agent",
                spawn_reason="new_session",
            ),
        }
        health_status = MagicMock()
        health_status.value = "healthy"
        server.health_checker = MagicMock()
        server.health_checker.get_health_status.return_value = (health_status, {})
        server.monitors = {}

        with patch_lifecycle_server(server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({
                "lite": False, "grouped": False, "include_metrics": False,
            })
            data = _parse(result)
            agents = data["agents"]
            by_id = {a["agent_id"]: a for a in agents}
            assert by_id["child-agent"]["parent_agent_id"] == "parent-agent"
            assert by_id["child-agent"]["spawn_reason"] == "new_session"
            assert by_id["parent-agent"]["parent_agent_id"] is None

    @pytest.mark.asyncio
    async def test_full_mode_redacts_uuid_ids_for_non_operator(self, server):
        parent_uuid = "11111111-2222-3333-4444-555555555555"
        child_uuid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        server.agent_metadata = {
            parent_uuid: make_agent_meta(
                status="active", label="Parent", total_updates=20, notes="", trust_tier="known"
            ),
            child_uuid: make_agent_meta(
                status="active",
                label="Child",
                total_updates=3,
                notes="",
                parent_agent_id=parent_uuid,
                spawn_reason="new_session",
                trust_tier="known",
            ),
        }
        health_status = MagicMock()
        health_status.value = "healthy"
        server.health_checker = MagicMock()
        server.health_checker.get_health_status.return_value = (health_status, {})
        server.monitors = {}

        with patch_lifecycle_server(server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({
                "lite": False, "grouped": False, "include_metrics": False,
            })
            data = _parse(result)

        by_label = {a["label"]: a for a in data["agents"]}
        assert by_label["Child"]["agent_id"] == "Child"
        assert by_label["Child"]["agent_id_redacted"] is True
        assert by_label["Child"]["parent_agent_id"] == "Parent"
        assert by_label["Child"]["parent_agent_id_redacted"] is True
        assert by_label["Parent"]["agent_id"] == "Parent"

    @pytest.mark.asyncio
    async def test_full_mode_status_filter_all(self, server):
        server.agent_metadata = {
            "active-1": make_agent_meta(status="active", total_updates=3, notes=""),
            "archived-1": make_agent_meta(status="archived", total_updates=3, notes=""),
        }
        health_status = MagicMock()
        health_status.value = "healthy"
        server.health_checker = MagicMock()
        server.health_checker.get_health_status.return_value = (health_status, {})

        mock_monitor = MagicMock()
        mock_monitor.state = SimpleNamespace(
            E=0.7, I=0.3, S=0.5, V=0.0, coherence=0.8,
            lambda1=0.1, void_active=False, coherence_history=[]
        )
        mock_monitor.get_metrics.return_value = {
            "risk_score": 0.3, "current_risk": 0.3,
            "phi": 0.5, "verdict": "safe", "mean_risk": 0.3,
        }
        server.get_or_create_monitor.return_value = mock_monitor

        with patch_lifecycle_server(server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({
                "lite": False, "status_filter": "all", "include_metrics": False,
            })
            data = _parse(result)
            assert data["summary"]["total"] == 2


# ============================================================================
# handle_get_agent_metadata
# ============================================================================

class TestGetAgentMetadata:

    @pytest.fixture
    def server(self):
        return make_mock_server()

    @pytest.mark.asyncio
    async def test_get_own_metadata(self, server):
        meta = make_agent_meta(label="TestAgent", total_updates=10)
        server.agent_metadata = {"agent-1": meta}
        server.monitors = {}

        with patch_lifecycle_server(server, require_registered=("agent-1", None)):
            from src.mcp_handlers.lifecycle.handlers import handle_get_agent_metadata
            result = await handle_get_agent_metadata({})
            data = _parse(result)
            assert data["status"] == "active"

    @pytest.mark.asyncio
    async def test_get_metadata_by_target_uuid(self, server):
        meta = make_agent_meta(label="Alpha", total_updates=10)
        server.agent_metadata = {"agent-1": meta}
        server.monitors = {}

        with patch_lifecycle_server(server), \
             patch("src.cache.get_metadata_cache", side_effect=Exception("no cache")):
            from src.mcp_handlers.lifecycle.handlers import handle_get_agent_metadata
            result = await handle_get_agent_metadata({"target_agent": "agent-1"})
            data = _parse(result)
            assert data["status"] == "active"

    @pytest.mark.asyncio
    async def test_get_metadata_by_label(self, server):
        meta = make_agent_meta(label="Alpha", total_updates=10)
        server.agent_metadata = {"uuid-123": meta}
        server.monitors = {}

        with patch_lifecycle_server(server), \
             patch("src.cache.get_metadata_cache", side_effect=Exception("no cache")):
            from src.mcp_handlers.lifecycle.handlers import handle_get_agent_metadata
            result = await handle_get_agent_metadata({"target_agent": "Alpha"})
            data = _parse(result)
            assert data["status"] == "active"

    @pytest.mark.asyncio
    async def test_get_metadata_target_not_found(self, server):
        server.agent_metadata = {}

        with patch_lifecycle_server(server), \
             patch("src.cache.get_metadata_cache", side_effect=Exception("no cache")):
            from src.mcp_handlers.lifecycle.handlers import handle_get_agent_metadata
            result = await handle_get_agent_metadata({"target_agent": "nonexistent"})
            data = _parse(result)
            assert data.get("success") is False or "not found" in data.get("error", "").lower()

    @pytest.mark.asyncio
    async def test_get_metadata_not_registered(self, server):
        from mcp.types import TextContent
        error = TextContent(type="text", text='{"error": "not registered"}')

        with patch_lifecycle_server(server, require_registered=(None, error)):
            from src.mcp_handlers.lifecycle.handlers import handle_get_agent_metadata
            result = await handle_get_agent_metadata({})
            assert "not registered" in result[0].text

    @pytest.mark.asyncio
    async def test_get_metadata_with_monitor_state(self, server):
        meta = make_agent_meta(label="Agent", total_updates=10)
        server.agent_metadata = {"agent-1": meta}

        mock_monitor = MagicMock()
        mock_monitor.state = SimpleNamespace(
            lambda1=0.1, coherence=0.8, void_active=False,
            E=0.7, I=0.3, S=0.5, V=0.0, coherence_history=[],
        )
        server.monitors = {"agent-1": mock_monitor}

        with patch_lifecycle_server(server, require_registered=("agent-1", None)):
            from src.mcp_handlers.lifecycle.handlers import handle_get_agent_metadata
            result = await handle_get_agent_metadata({})
            data = _parse(result)
            assert "current_state" in data
            assert data["current_state"]["coherence"] == 0.8

    @pytest.mark.asyncio
    async def test_get_metadata_days_since_update(self, server):
        old_date = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()
        meta = make_agent_meta(label="Agent", total_updates=10, last_update=old_date)
        meta.to_dict.return_value["last_update"] = old_date
        server.agent_metadata = {"agent-1": meta}
        server.monitors = {}

        with patch_lifecycle_server(server, require_registered=("agent-1", None)):
            from src.mcp_handlers.lifecycle.handlers import handle_get_agent_metadata
            result = await handle_get_agent_metadata({})
            data = _parse(result)
            assert data.get("days_since_update") is not None
            assert data["days_since_update"] >= 2

    @pytest.mark.asyncio
    async def test_get_metadata_identity_view_redacts_non_operator_target(self, server):
        parent_uuid = "11111111-2222-3333-4444-555555555555"
        child_uuid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        child_meta = make_agent_meta(
            label="Child",
            total_updates=3,
            parent_agent_id=parent_uuid,
            spawn_reason="new_session",
            active_session_key="mcp:secret-session",
        )
        child_meta.to_dict.return_value.update({
            "agent_id": child_uuid,
            "parent_agent_id": parent_uuid,
            "active_session_key": "mcp:secret-session",
        })
        server.agent_metadata = {
            parent_uuid: make_agent_meta(label="Parent", total_updates=20),
            child_uuid: child_meta,
        }
        server.monitors = {}

        with patch_lifecycle_server(server), \
             patch("src.cache.get_metadata_cache", side_effect=Exception("no cache")):
            from src.mcp_handlers.lifecycle.handlers import handle_get_agent_metadata
            result = await handle_get_agent_metadata({"target_agent": child_uuid})
            data = _parse(result)

        view = data["identity_view"]
        assert data["agent_id"] == "Child"
        assert data["agent_id_redacted"] is True
        assert data["parent_agent_id"] == "Parent"
        assert data["parent_agent_id_redacted"] is True
        assert "active_session_key" not in data
        assert data["active_session_key_redacted"] is True
        assert view["current"]["id"] == "Child"
        assert view["current"]["id_redacted"] is True
        assert "session_key" not in view["current"]
        assert view["lineage"]["parent_agent_id"] == "Parent"
        assert view["lineage"]["parent_agent_id_redacted"] is True
        assert view["lineage"]["spawn_reason"] == "new_session"
        assert view["lineage"]["lineage_state"] == "declared"
        assert view["lineage"]["lineage_state_source"] == "derived"

    @pytest.mark.asyncio
    async def test_get_metadata_identity_view_self_includes_session_key(self, server):
        self_uuid = "11111111-2222-3333-4444-555555555555"
        meta = make_agent_meta(
            label="Self",
            total_updates=20,
            active_session_key="mcp:self-session",
        )
        meta.to_dict.return_value.update({
            "agent_id": self_uuid,
            "active_session_key": "mcp:self-session",
        })
        server.agent_metadata = {self_uuid: meta}
        server.monitors = {}

        with patch_lifecycle_server(server, require_registered=(self_uuid, None)), \
             patch("src.mcp_handlers.context.get_context_agent_id", return_value=self_uuid):
            from src.mcp_handlers.lifecycle.handlers import handle_get_agent_metadata
            result = await handle_get_agent_metadata({})
            data = _parse(result)

        view = data["identity_view"]
        assert data["agent_id"] == self_uuid
        assert data["active_session_key"] == "mcp:self-session"
        assert view["current"]["id"] == self_uuid
        assert view["current"]["id_redacted"] is False
        assert view["current"]["session_key"] == "mcp:self-session"
        assert view["lineage"]["lineage_state"] == "no_lineage_declared"

    @pytest.mark.asyncio
    async def test_get_metadata_identity_view_marks_lineage_succession(self, server):
        meta = make_agent_meta(status="archived", label="Parent", total_updates=20)
        meta.lifecycle_events = [{
            "event": "archived",
            "reason": "lineage_succession",
            "timestamp": "2026-06-14T01:23:12+00:00",
        }]
        server.agent_metadata = {"agent-1": meta}
        server.monitors = {}

        with patch_lifecycle_server(server, require_registered=("agent-1", None)):
            from src.mcp_handlers.lifecycle.handlers import handle_get_agent_metadata
            result = await handle_get_agent_metadata({})
            data = _parse(result)

        lifecycle = data["identity_view"]["lifecycle"]
        assert lifecycle["latest_event"] == "archived"
        assert lifecycle["latest_reason"] == "lineage_succession"
        assert lifecycle["latest_at"] == "2026-06-14T01:23:12+00:00"
        assert lifecycle["superseded"] is True
        assert lifecycle["superseded_reason"] == "lineage_succession"


# ============================================================================
# handle_update_agent_metadata
# ============================================================================

class TestUpdateAgentMetadata:

    @pytest.fixture
    def server(self):
        return make_mock_server()

    @pytest.mark.asyncio
    async def test_update_tags(self, server):
        meta = make_agent_meta(tags=["old-tag"])
        server.agent_metadata = {"agent-1": meta}

        with patch_lifecycle_server(server, require_registered=("agent-1", None)), \
             patch_agent_storage() as mock_storage, \
             patch("src.mcp_handlers.identity.shared.require_write_permission", return_value=(True, None)), \
             patch("src.mcp_handlers.utils.verify_agent_ownership", return_value=True):
            mock_storage.update_agent = AsyncMock()
            mock_storage.persist_runtime_state = AsyncMock()
            from src.mcp_handlers.lifecycle.handlers import handle_update_agent_metadata
            result = await handle_update_agent_metadata({
                "agent_id": "agent-1", "tags": ["new-tag"],
            })
            data = _parse(result)
            assert data["success"] is True
            assert data["tags"] == ["new-tag"]
            assert meta.tags == ["new-tag"]

    @pytest.mark.asyncio
    async def test_update_notes(self, server):
        meta = make_agent_meta(notes="old notes")
        server.agent_metadata = {"agent-1": meta}

        with patch_lifecycle_server(server, require_registered=("agent-1", None)), \
             patch_agent_storage() as mock_storage, \
             patch("src.mcp_handlers.identity.shared.require_write_permission", return_value=(True, None)), \
             patch("src.mcp_handlers.utils.verify_agent_ownership", return_value=True):
            mock_storage.update_agent = AsyncMock()
            mock_storage.persist_runtime_state = AsyncMock()
            from src.mcp_handlers.lifecycle.handlers import handle_update_agent_metadata
            result = await handle_update_agent_metadata({
                "agent_id": "agent-1", "notes": "new notes",
            })
            data = _parse(result)
            assert data["success"] is True
            assert data["notes"] == "new notes"
            assert meta.notes == "new notes"

    @pytest.mark.asyncio
    async def test_update_notes_append_mode(self, server):
        meta = make_agent_meta(notes="existing notes")
        server.agent_metadata = {"agent-1": meta}

        with patch_lifecycle_server(server, require_registered=("agent-1", None)), \
             patch_agent_storage() as mock_storage, \
             patch("src.mcp_handlers.identity.shared.require_write_permission", return_value=(True, None)), \
             patch("src.mcp_handlers.utils.verify_agent_ownership", return_value=True):
            mock_storage.update_agent = AsyncMock()
            mock_storage.persist_runtime_state = AsyncMock()
            from src.mcp_handlers.lifecycle.handlers import handle_update_agent_metadata
            result = await handle_update_agent_metadata({
                "agent_id": "agent-1", "notes": "appended", "append_notes": True,
            })
            data = _parse(result)
            assert data["success"] is True
            assert "existing notes" in meta.notes
            assert "appended" in meta.notes

    @pytest.mark.asyncio
    async def test_update_purpose(self, server):
        meta = make_agent_meta(purpose=None)
        server.agent_metadata = {"agent-1": meta}

        with patch_lifecycle_server(server, require_registered=("agent-1", None)), \
             patch_agent_storage() as mock_storage, \
             patch("src.mcp_handlers.identity.shared.require_write_permission", return_value=(True, None)), \
             patch("src.mcp_handlers.utils.verify_agent_ownership", return_value=True):
            mock_storage.update_agent = AsyncMock()
            mock_storage.persist_runtime_state = AsyncMock()
            from src.mcp_handlers.lifecycle.handlers import handle_update_agent_metadata
            result = await handle_update_agent_metadata({
                "agent_id": "agent-1", "purpose": "Code review agent",
            })
            data = _parse(result)
            assert data["success"] is True
            assert data["purpose"] == "Code review agent"
            assert meta.purpose == "Code review agent"

    @pytest.mark.asyncio
    async def test_update_purpose_null_clears(self, server):
        meta = make_agent_meta(purpose="Old purpose")
        server.agent_metadata = {"agent-1": meta}

        with patch_lifecycle_server(server, require_registered=("agent-1", None)), \
             patch_agent_storage() as mock_storage, \
             patch("src.mcp_handlers.identity.shared.require_write_permission", return_value=(True, None)), \
             patch("src.mcp_handlers.utils.verify_agent_ownership", return_value=True):
            mock_storage.update_agent = AsyncMock()
            mock_storage.persist_runtime_state = AsyncMock()
            from src.mcp_handlers.lifecycle.handlers import handle_update_agent_metadata
            result = await handle_update_agent_metadata({
                "agent_id": "agent-1", "purpose": None,
            })
            data = _parse(result)
            assert data["success"] is True
            assert meta.purpose is None

    @pytest.mark.asyncio
    async def test_update_preferences_valid(self, server):
        meta = make_agent_meta(preferences=None)
        server.agent_metadata = {"agent-1": meta}

        with patch_lifecycle_server(server, require_registered=("agent-1", None)), \
             patch_agent_storage() as mock_storage, \
             patch("src.mcp_handlers.identity.shared.require_write_permission", return_value=(True, None)), \
             patch("src.mcp_handlers.utils.verify_agent_ownership", return_value=True):
            mock_storage.update_agent = AsyncMock()
            mock_storage.persist_runtime_state = AsyncMock()
            from src.mcp_handlers.lifecycle.handlers import handle_update_agent_metadata
            result = await handle_update_agent_metadata({
                "agent_id": "agent-1", "preferences": {"verbosity": "minimal"},
            })
            data = _parse(result)
            assert data["success"] is True
            assert meta.preferences == {"verbosity": "minimal"}

    @pytest.mark.asyncio
    async def test_update_preferences_invalid_verbosity(self, server):
        meta = make_agent_meta()
        server.agent_metadata = {"agent-1": meta}

        with patch_lifecycle_server(server, require_registered=("agent-1", None)), \
             patch_agent_storage() as mock_storage, \
             patch("src.mcp_handlers.identity.shared.require_write_permission", return_value=(True, None)), \
             patch("src.mcp_handlers.utils.verify_agent_ownership", return_value=True):
            mock_storage.update_agent = AsyncMock()
            mock_storage.persist_runtime_state = AsyncMock()
            from src.mcp_handlers.lifecycle.handlers import handle_update_agent_metadata
            result = await handle_update_agent_metadata({
                "agent_id": "agent-1", "preferences": {"verbosity": "INVALID"},
            })
            data = _parse(result)
            assert data.get("success") is False or "invalid" in data.get("error", "").lower()

    @pytest.mark.asyncio
    async def test_update_write_permission_denied(self, server):
        from mcp.types import TextContent
        perm_error = TextContent(type="text", text='{"error": "write permission denied"}')

        with patch_lifecycle_server(server), \
             patch("src.mcp_handlers.identity.shared.require_write_permission", return_value=(False, perm_error)):
            from src.mcp_handlers.lifecycle.handlers import handle_update_agent_metadata
            result = await handle_update_agent_metadata({"agent_id": "agent-1"})
            assert "write permission denied" in result[0].text

    @pytest.mark.asyncio
    async def test_update_ownership_denied(self, server):
        meta = make_agent_meta()
        server.agent_metadata = {"agent-1": meta}

        with patch_lifecycle_server(server, require_registered=("agent-1", None)), \
             patch("src.mcp_handlers.identity.shared.require_write_permission", return_value=(True, None)), \
             patch("src.mcp_handlers.utils.verify_agent_ownership", return_value=False):
            from src.mcp_handlers.lifecycle.handlers import handle_update_agent_metadata
            result = await handle_update_agent_metadata({"agent_id": "agent-1"})
            data = _parse(result)
            assert data.get("success") is False or "auth" in result[0].text.lower()

    @pytest.mark.asyncio
    async def test_update_not_registered(self, server):
        from mcp.types import TextContent
        error = TextContent(type="text", text='{"error": "not registered"}')

        with patch_lifecycle_server(server, require_registered=(None, error)), \
             patch("src.mcp_handlers.identity.shared.require_write_permission", return_value=(True, None)):
            from src.mcp_handlers.lifecycle.handlers import handle_update_agent_metadata
            result = await handle_update_agent_metadata({})
            assert "not registered" in result[0].text

    @pytest.mark.asyncio
    async def test_update_kwargs_unwrapping(self, server):
        meta = make_agent_meta(notes="")
        server.agent_metadata = {"agent-1": meta}

        with patch_lifecycle_server(server, require_registered=("agent-1", None)), \
             patch_agent_storage() as mock_storage, \
             patch("src.mcp_handlers.identity.shared.require_write_permission", return_value=(True, None)), \
             patch("src.mcp_handlers.utils.verify_agent_ownership", return_value=True):
            mock_storage.update_agent = AsyncMock()
            mock_storage.persist_runtime_state = AsyncMock()
            from src.mcp_handlers.lifecycle.handlers import handle_update_agent_metadata
            result = await handle_update_agent_metadata({
                "agent_id": "agent-1",
                "kwargs": json.dumps({"notes": "from kwargs"}),
            })
            data = _parse(result)
            assert data["success"] is True
            assert meta.notes == "from kwargs"

    @pytest.mark.asyncio
    async def test_update_status_reactivate_archived(self, server):
        """status='active' reactivates an archived agent."""
        meta = make_agent_meta(status="archived")
        server.agent_metadata = {"agent-1": meta}

        with patch_lifecycle_server(server, require_registered=("agent-1", None)), \
             patch_agent_storage() as mock_storage, \
             patch("src.mcp_handlers.identity.shared.require_write_permission", return_value=(True, None)), \
             patch("src.mcp_handlers.utils.verify_agent_ownership", return_value=True):
            mock_storage.update_agent = AsyncMock()
            mock_storage.persist_runtime_state = AsyncMock()
            from src.mcp_handlers.lifecycle.handlers import handle_update_agent_metadata
            result = await handle_update_agent_metadata({
                "agent_id": "agent-1", "status": "active",
            })
            data = _parse(result)
            assert data["success"] is True
            assert meta.status == "active"

    @pytest.mark.asyncio
    async def test_update_status_invalid_transition(self, server):
        """status='active' on an already-active agent returns error."""
        meta = make_agent_meta(status="active")
        server.agent_metadata = {"agent-1": meta}

        with patch_lifecycle_server(server, require_registered=("agent-1", None)), \
             patch_agent_storage() as mock_storage, \
             patch("src.mcp_handlers.identity.shared.require_write_permission", return_value=(True, None)), \
             patch("src.mcp_handlers.utils.verify_agent_ownership", return_value=True):
            mock_storage.update_agent = AsyncMock()
            mock_storage.persist_runtime_state = AsyncMock()
            from src.mcp_handlers.lifecycle.handlers import handle_update_agent_metadata
            result = await handle_update_agent_metadata({
                "agent_id": "agent-1", "status": "active",
            })
            data = _parse(result)
            assert "already" in data.get("error", "").lower()

    @pytest.mark.asyncio
    async def test_update_status_invalid_value(self, server):
        """Only status='active' is accepted."""
        meta = make_agent_meta(status="archived")
        server.agent_metadata = {"agent-1": meta}

        with patch_lifecycle_server(server, require_registered=("agent-1", None)), \
             patch_agent_storage() as mock_storage, \
             patch("src.mcp_handlers.identity.shared.require_write_permission", return_value=(True, None)), \
             patch("src.mcp_handlers.utils.verify_agent_ownership", return_value=True):
            mock_storage.update_agent = AsyncMock()
            mock_storage.persist_runtime_state = AsyncMock()
            from src.mcp_handlers.lifecycle.handlers import handle_update_agent_metadata
            result = await handle_update_agent_metadata({
                "agent_id": "agent-1", "status": "paused",
            })
            data = _parse(result)
            assert "only" in data.get("error", "").lower()


# ============================================================================
# handle_archive_agent
# ============================================================================

class TestArchiveAgent:

    @pytest.fixture(autouse=True)
    def _as_operator(self):
        """These calls target another agent, so the caller holds the operator token."""
        with operator_caller():
            yield


    @pytest.fixture
    def server(self):
        return make_mock_server()

    @pytest.mark.asyncio
    async def test_archive_success(self, server):
        meta = make_agent_meta(status="active")
        server.agent_metadata = {"aaaaaaaa-0000-4000-8000-000000000001": meta}

        with patch_lifecycle_server(server, require_registered=("aaaaaaaa-0000-4000-8000-000000000001", None)), \
             patch_agent_storage() as mock_storage, \
             patch("src.mcp_handlers.utils.verify_agent_ownership", return_value=True):
            mock_storage.archive_agent = AsyncMock()
            from src.mcp_handlers.lifecycle.handlers import handle_archive_agent
            result = await handle_archive_agent({"agent_id": "aaaaaaaa-0000-4000-8000-000000000001"})
            data = _parse(result)
            assert data["success"] is True
            assert data["lifecycle_status"] == "archived"
            assert meta.status == "archived"
            assert meta.archived_at is not None
            meta.add_lifecycle_event.assert_called_once()

    @pytest.mark.asyncio
    async def test_archive_already_archived(self, server):
        meta = make_agent_meta(status="archived")
        server.agent_metadata = {"aaaaaaaa-0000-4000-8000-000000000001": meta}

        with patch_lifecycle_server(server, require_registered=("aaaaaaaa-0000-4000-8000-000000000001", None)):
            from src.mcp_handlers.lifecycle.handlers import handle_archive_agent
            result = await handle_archive_agent({"agent_id": "aaaaaaaa-0000-4000-8000-000000000001"})
            text = result[0].text
            assert "already archived" in text.lower()

    @pytest.mark.asyncio
    async def test_archive_not_found(self, server):
        server.agent_metadata = {}

        with patch_lifecycle_server(server, require_registered=("aaaaaaaa-0000-4000-8000-000000000001", None)):
            from src.mcp_handlers.lifecycle.handlers import handle_archive_agent
            result = await handle_archive_agent({"agent_id": "aaaaaaaa-0000-4000-8000-000000000001"})
            text = result[0].text
            assert "not found" in text.lower()

    @pytest.mark.asyncio
    async def test_archive_operator_token_may_target_another_agent(self, server):
        """An operator token (the dashboard, the Lumen doctor) may archive another agent."""
        meta = make_agent_meta(status="active")
        server.agent_metadata = {"aaaaaaaa-0000-4000-8000-000000000001": meta}

        with patch_lifecycle_server(server, require_registered=("aaaaaaaa-0000-4000-8000-000000000001", None)):
            from src.mcp_handlers.lifecycle.handlers import handle_archive_agent
            result = await handle_archive_agent({"agent_id": "aaaaaaaa-0000-4000-8000-000000000001"})
            text = result[0].text
            assert "archived successfully" in text.lower()

    @pytest.mark.asyncio
    async def test_archive_not_registered(self, server):
        from mcp.types import TextContent
        error = TextContent(type="text", text='{"error": "not registered"}')

        with patch_lifecycle_server(server, require_registered=(None, error)):
            from src.mcp_handlers.lifecycle.handlers import handle_archive_agent
            # A named target that is not registered; with no agent_id at all
            # the call is refused earlier (test_agent_destructive_explicit_target.py).
            result = await handle_archive_agent({"agent_id": "bbbbbbbb-0000-4000-8000-000000000002"})
            assert "not registered" in result[0].text

    @pytest.mark.asyncio
    async def test_archive_with_custom_reason(self, server):
        meta = make_agent_meta(status="active")
        server.agent_metadata = {"aaaaaaaa-0000-4000-8000-000000000001": meta}

        with patch_lifecycle_server(server, require_registered=("aaaaaaaa-0000-4000-8000-000000000001", None)), \
             patch_agent_storage() as mock_storage, \
             patch("src.mcp_handlers.utils.verify_agent_ownership", return_value=True):
            mock_storage.archive_agent = AsyncMock()
            from src.mcp_handlers.lifecycle.handlers import handle_archive_agent
            result = await handle_archive_agent({
                "agent_id": "aaaaaaaa-0000-4000-8000-000000000001", "reason": "Session ended",
            })
            data = _parse(result)
            assert data["reason"] == "Session ended"

    @pytest.mark.asyncio
    async def test_archive_keep_in_memory(self, server):
        meta = make_agent_meta(status="active")
        server.agent_metadata = {"aaaaaaaa-0000-4000-8000-000000000001": meta}
        server.monitors = {"aaaaaaaa-0000-4000-8000-000000000001": MagicMock()}

        with patch_lifecycle_server(server, require_registered=("aaaaaaaa-0000-4000-8000-000000000001", None)), \
             patch_agent_storage() as mock_storage, \
             patch("src.mcp_handlers.utils.verify_agent_ownership", return_value=True):
            mock_storage.archive_agent = AsyncMock()
            from src.mcp_handlers.lifecycle.handlers import handle_archive_agent
            result = await handle_archive_agent({
                "agent_id": "aaaaaaaa-0000-4000-8000-000000000001", "keep_in_memory": True,
            })
            data = _parse(result)
            assert data["kept_in_memory"] is True
            assert "aaaaaaaa-0000-4000-8000-000000000001" in server.monitors  # kept

    @pytest.mark.asyncio
    async def test_archive_unloads_monitor(self, server):
        meta = make_agent_meta(status="active")
        server.agent_metadata = {"aaaaaaaa-0000-4000-8000-000000000001": meta}
        server.monitors = {"aaaaaaaa-0000-4000-8000-000000000001": MagicMock()}

        with patch_lifecycle_server(server, require_registered=("aaaaaaaa-0000-4000-8000-000000000001", None)), \
             patch_agent_storage() as mock_storage, \
             patch("src.mcp_handlers.utils.verify_agent_ownership", return_value=True):
            mock_storage.archive_agent = AsyncMock()
            from src.mcp_handlers.lifecycle.handlers import handle_archive_agent
            result = await handle_archive_agent({
                "agent_id": "aaaaaaaa-0000-4000-8000-000000000001", "keep_in_memory": False,
            })
            data = _parse(result)
            assert data["kept_in_memory"] is False
            assert "aaaaaaaa-0000-4000-8000-000000000001" not in server.monitors  # removed


# ============================================================================
# handle_delete_agent
# ============================================================================

class TestDeleteAgent:

    @pytest.fixture(autouse=True)
    def _as_operator(self):
        """These calls target another agent, so the caller holds the operator token."""
        with operator_caller():
            yield


    @pytest.fixture
    def server(self):
        return make_mock_server()

    @pytest.mark.asyncio
    async def test_delete_requires_confirm(self, server):
        with patch_lifecycle_server(server, require_registered=("aaaaaaaa-0000-4000-8000-000000000001", None)):
            from src.mcp_handlers.lifecycle.handlers import handle_delete_agent
            result = await handle_delete_agent({"agent_id": "aaaaaaaa-0000-4000-8000-000000000001", "confirm": False})
            text = result[0].text
            assert "confirm" in text.lower()

    @pytest.mark.asyncio
    async def test_delete_default_no_confirm(self, server):
        with patch_lifecycle_server(server, require_registered=("aaaaaaaa-0000-4000-8000-000000000001", None)):
            from src.mcp_handlers.lifecycle.handlers import handle_delete_agent
            result = await handle_delete_agent({"agent_id": "aaaaaaaa-0000-4000-8000-000000000001"})
            text = result[0].text
            assert "confirm" in text.lower()

    @pytest.mark.asyncio
    async def test_delete_pioneer_blocked(self, server):
        meta = make_agent_meta(status="active", tags=["pioneer"])
        server.agent_metadata = {"aaaaaaaa-0000-4000-8000-000000000001": meta}

        with patch_lifecycle_server(server, require_registered=("aaaaaaaa-0000-4000-8000-000000000001", None)):
            from src.mcp_handlers.lifecycle.handlers import handle_delete_agent
            result = await handle_delete_agent({"agent_id": "aaaaaaaa-0000-4000-8000-000000000001", "confirm": True})
            text = result[0].text
            assert "pioneer" in text.lower() or "cannot delete" in text.lower()

    @pytest.mark.asyncio
    async def test_delete_success_no_backup(self, server):
        meta = make_agent_meta(status="active", tags=[])
        server.agent_metadata = {"aaaaaaaa-0000-4000-8000-000000000001": meta}

        with patch_lifecycle_server(server, require_registered=("aaaaaaaa-0000-4000-8000-000000000001", None)), \
             patch_agent_storage() as mock_storage, \
             patch("src.mcp_handlers.utils.verify_agent_ownership", return_value=True):
            mock_storage.delete_agent = AsyncMock()
            from src.mcp_handlers.lifecycle.handlers import handle_delete_agent
            result = await handle_delete_agent({
                "agent_id": "aaaaaaaa-0000-4000-8000-000000000001", "confirm": True, "backup_first": False,
            })
            data = _parse(result)
            assert data["success"] is True
            assert meta.status == "deleted"
            meta.add_lifecycle_event.assert_called_once()

    @pytest.mark.asyncio
    async def test_delete_not_found(self, server):
        server.agent_metadata = {}

        with patch_lifecycle_server(server, require_registered=("aaaaaaaa-0000-4000-8000-000000000001", None)):
            from src.mcp_handlers.lifecycle.handlers import handle_delete_agent
            result = await handle_delete_agent({"agent_id": "aaaaaaaa-0000-4000-8000-000000000001", "confirm": True})
            text = result[0].text
            assert "not found" in text.lower()

    @pytest.mark.asyncio
    async def test_delete_operator_token_may_target_another_agent(self, server, tmp_path):
        """An operator token may delete another agent."""
        meta = make_agent_meta(status="active", tags=[])
        server.agent_metadata = {"aaaaaaaa-0000-4000-8000-000000000001": meta}
        # backup_first defaults to true: keep the backup out of the checkout.
        server.project_root = str(tmp_path)

        with patch_lifecycle_server(server, require_registered=("aaaaaaaa-0000-4000-8000-000000000001", None)):
            from src.mcp_handlers.lifecycle.handlers import handle_delete_agent
            result = await handle_delete_agent({
                "agent_id": "aaaaaaaa-0000-4000-8000-000000000001", "confirm": True,
            })
            text = result[0].text
            assert "deleted successfully" in text.lower()

    @pytest.mark.asyncio
    async def test_delete_removes_monitor(self, server):
        meta = make_agent_meta(status="active", tags=[])
        server.agent_metadata = {"aaaaaaaa-0000-4000-8000-000000000001": meta}
        server.monitors = {"aaaaaaaa-0000-4000-8000-000000000001": MagicMock()}

        with patch_lifecycle_server(server, require_registered=("aaaaaaaa-0000-4000-8000-000000000001", None)), \
             patch_agent_storage() as mock_storage, \
             patch("src.mcp_handlers.utils.verify_agent_ownership", return_value=True):
            mock_storage.delete_agent = AsyncMock()
            from src.mcp_handlers.lifecycle.handlers import handle_delete_agent
            result = await handle_delete_agent({
                "agent_id": "aaaaaaaa-0000-4000-8000-000000000001", "confirm": True, "backup_first": False,
            })
            assert "aaaaaaaa-0000-4000-8000-000000000001" not in server.monitors

    @pytest.mark.asyncio
    async def test_delete_not_registered(self, server):
        from mcp.types import TextContent
        error = TextContent(type="text", text='{"error": "not registered"}')

        with patch_lifecycle_server(server, require_registered=(None, error)):
            from src.mcp_handlers.lifecycle.handlers import handle_delete_agent
            result = await handle_delete_agent(
                {"agent_id": "bbbbbbbb-0000-4000-8000-000000000002", "confirm": True}
            )
            assert "not registered" in result[0].text


# ============================================================================
# handle_archive_old_test_agents
# ============================================================================

class TestArchiveOldTestAgents:

    @pytest.fixture(autouse=True)
    def _as_operator(self):
        # Fleet-wide sweeps archive other agents and list their ids, so they
        # run as an operator; the non-operator refusal and redaction are
        # covered in tests/test_archival_sweep_operator_gate.py.
        with operator_caller():
            yield

    @pytest.fixture
    def server(self):
        return make_mock_server()

    @pytest.mark.asyncio
    async def test_dry_run_returns_preview(self, server):
        old = (datetime.now() - timedelta(hours=12)).isoformat()
        server.agent_metadata = {
            "test_agent_1": make_agent_meta(status="active", last_update=old, total_updates=5),
        }
        with patch_lifecycle_server(server), \
             patch_agent_storage() as mock_storage:
            mock_storage.archive_agent = AsyncMock()
            from src.mcp_handlers.lifecycle.handlers import handle_archive_old_test_agents
            result = await handle_archive_old_test_agents({"dry_run": True})
            data = _parse(result)
            assert data["dry_run"] is True
            assert data["archived_count"] == 0
            assert data["would_archive_count"] >= 1
            mock_storage.archive_agent.assert_not_called()

    @pytest.mark.asyncio
    async def test_archives_low_update_test_agents(self, server):
        recent = datetime.now(timezone.utc).isoformat()
        server.agent_metadata = {
            "test_ping_1": make_agent_meta(status="active", last_update=recent, total_updates=1),
        }
        with patch_lifecycle_server(server), \
             patch_agent_storage() as mock_storage:
            mock_storage.archive_agent = AsyncMock()
            from src.mcp_handlers.lifecycle.handlers import handle_archive_old_test_agents
            result = await handle_archive_old_test_agents({})
            data = _parse(result)
            assert data["archived_count"] == 0
            assert data["would_archive_count"] >= 1
            would_archive_ids = [a["id"] for a in data["would_archive_agents"]]
            assert "test_ping_1" in would_archive_ids
            mock_storage.archive_agent.assert_not_called()

    @pytest.mark.asyncio
    async def test_skips_already_archived(self, server):
        server.agent_metadata = {
            "test_old": make_agent_meta(status="archived", total_updates=1),
        }
        with patch_lifecycle_server(server), \
             patch_agent_storage() as mock_storage:
            mock_storage.archive_agent = AsyncMock()
            from src.mcp_handlers.lifecycle.handlers import handle_archive_old_test_agents
            result = await handle_archive_old_test_agents({})
            data = _parse(result)
            assert data["archived_count"] == 0

    @pytest.mark.asyncio
    async def test_skips_non_test_agents(self, server):
        old = (datetime.now() - timedelta(hours=12)).isoformat()
        server.agent_metadata = {
            "production-agent": make_agent_meta(status="active", last_update=old, total_updates=5),
        }
        with patch_lifecycle_server(server), \
             patch_agent_storage() as mock_storage:
            mock_storage.archive_agent = AsyncMock()
            from src.mcp_handlers.lifecycle.handlers import handle_archive_old_test_agents
            result = await handle_archive_old_test_agents({})
            data = _parse(result)
            assert data["archived_count"] == 0

    @pytest.mark.asyncio
    async def test_include_all_archives_non_test(self, server):
        old = (datetime.now() - timedelta(days=5)).isoformat()
        server.agent_metadata = {
            "production-agent": make_agent_meta(status="active", last_update=old, total_updates=5),
        }
        with patch_lifecycle_server(server), \
             patch_agent_storage() as mock_storage:
            mock_storage.archive_agent = AsyncMock()
            from src.mcp_handlers.lifecycle.handlers import handle_archive_old_test_agents
            result = await handle_archive_old_test_agents({"include_all": True})
            data = _parse(result)
            assert data["include_all"] is True
            assert data["archived_count"] == 0
            assert data["would_archive_count"] >= 1
            mock_storage.archive_agent.assert_not_called()

    @pytest.mark.asyncio
    async def test_max_age_hours_too_small_returns_error(self, server):
        with patch_lifecycle_server(server):
            from src.mcp_handlers.lifecycle.handlers import handle_archive_old_test_agents
            result = await handle_archive_old_test_agents({"max_age_hours": 0.01})
            text = result[0].text
            assert "must be at least" in text.lower() or "0.1" in text

    @pytest.mark.asyncio
    async def test_max_age_days_conversion(self, server):
        old = (datetime.now() - timedelta(days=10)).isoformat()
        server.agent_metadata = {
            "test_old": make_agent_meta(status="active", last_update=old, total_updates=5),
        }
        with patch_lifecycle_server(server), \
             patch_agent_storage() as mock_storage:
            mock_storage.archive_agent = AsyncMock()
            from src.mcp_handlers.lifecycle.handlers import handle_archive_old_test_agents
            result = await handle_archive_old_test_agents({"max_age_days": 7})
            data = _parse(result)
            assert data["max_age_days"] == 7.0
            assert data["archived_count"] == 0
            assert data["would_archive_count"] >= 1
            mock_storage.archive_agent.assert_not_called()


# ============================================================================
# handle_archive_orphan_agents
# ============================================================================

class TestArchiveOrphanAgents:

    @pytest.fixture(autouse=True)
    def _as_operator(self):
        # Fleet-wide sweeps archive other agents and list their ids, so they
        # run as an operator; the non-operator refusal and redaction are
        # covered in tests/test_archival_sweep_operator_gate.py.
        with operator_caller():
            yield

    @pytest.fixture
    def server(self):
        return make_mock_server()

    @pytest.mark.asyncio
    async def test_preserves_uuid_zero_update_agents(self, server):
        """Initializing agents (UUID-named, 0 updates) are ghosts, not orphans.

        Regression against the 2026-04-19 aggressive-sweep fix: UUID + 0 updates
        used to archive after 1h (tier-1). Now such agents stay visible so
        onboarding/check-in bugs surface instead of getting swept under the rug.
        """
        old = (datetime.now(timezone.utc) - timedelta(hours=5)).isoformat()
        server.agent_metadata = {
            "12345678-1234-1234-1234-123456789abc": make_agent_meta(
                status="active", total_updates=0, last_update=old, label=None
            ),
        }
        with patch_lifecycle_server(server), \
             patch_agent_storage() as mock_storage:
            mock_storage.archive_agent = AsyncMock()
            from src.mcp_handlers.lifecycle.handlers import handle_archive_orphan_agents
            result = await handle_archive_orphan_agents({})
            data = _parse(result)
            assert data["archived_count"] == 0
            mock_storage.archive_agent.assert_not_called()

    @pytest.mark.asyncio
    async def test_preserves_labeled_agents_with_updates(self, server):
        """Labeled UUID agents with 2+ updates are preserved (Rule 3 requires unlabeled)."""
        old = (datetime.now(timezone.utc) - timedelta(hours=50)).isoformat()
        server.agent_metadata = {
            "12345678-1234-1234-1234-123456789abc": make_agent_meta(
                status="active", total_updates=5, last_update=old, label="Important"
            ),
        }
        with patch_lifecycle_server(server), \
             patch_agent_storage() as mock_storage:
            mock_storage.archive_agent = AsyncMock()
            from src.mcp_handlers.lifecycle.handlers import handle_archive_orphan_agents
            result = await handle_archive_orphan_agents({})
            data = _parse(result)
            assert data["archived_count"] == 0

    @pytest.mark.asyncio
    async def test_preserves_pioneer_agents(self, server):
        old = (datetime.now(timezone.utc) - timedelta(hours=50)).isoformat()
        server.agent_metadata = {
            "12345678-1234-1234-1234-123456789abc": make_agent_meta(
                status="active", total_updates=0, last_update=old, tags=["pioneer"]
            ),
        }
        with patch_lifecycle_server(server), \
             patch_agent_storage() as mock_storage:
            mock_storage.archive_agent = AsyncMock()
            from src.mcp_handlers.lifecycle.handlers import handle_archive_orphan_agents
            result = await handle_archive_orphan_agents({})
            data = _parse(result)
            assert data["archived_count"] == 0

    @pytest.mark.asyncio
    async def test_dry_run_does_not_archive(self, server):
        # Use tier-2 case (non-UUID, unlabeled, 1 update, 5h old) since tier-1
        # (UUID + 0 updates) no longer classifies as archivable.
        old = (datetime.now(timezone.utc) - timedelta(hours=5)).isoformat()
        server.agent_metadata = {
            "some-non-uuid-agent": make_agent_meta(
                status="active", total_updates=1, last_update=old, label=None
            ),
        }
        with patch_lifecycle_server(server), \
             patch_agent_storage() as mock_storage:
            mock_storage.archive_agent = AsyncMock()
            from src.mcp_handlers.lifecycle.handlers import handle_archive_orphan_agents
            result = await handle_archive_orphan_agents({"dry_run": True})
            data = _parse(result)
            assert data["dry_run"] is True
            assert data["archived_count"] == 0
            assert data["would_archive_count"] >= 1
            mock_storage.archive_agent.assert_not_called()

    @pytest.mark.asyncio
    async def test_skips_already_archived(self, server):
        old = (datetime.now(timezone.utc) - timedelta(hours=50)).isoformat()
        server.agent_metadata = {
            "12345678-1234-1234-1234-123456789abc": make_agent_meta(
                status="archived", total_updates=0, last_update=old, label=None
            ),
        }
        with patch_lifecycle_server(server), \
             patch_agent_storage() as mock_storage:
            mock_storage.archive_agent = AsyncMock()
            from src.mcp_handlers.lifecycle.handlers import handle_archive_orphan_agents
            result = await handle_archive_orphan_agents({})
            data = _parse(result)
            assert data["archived_count"] == 0

    @pytest.mark.asyncio
    async def test_unlabeled_low_update_agents(self, server):
        old = (datetime.now(timezone.utc) - timedelta(hours=15)).isoformat()
        server.agent_metadata = {
            "some-non-uuid-agent": make_agent_meta(
                status="active", total_updates=1, last_update=old, label=None
            ),
        }
        with patch_lifecycle_server(server), \
             patch_agent_storage() as mock_storage:
            mock_storage.archive_agent = AsyncMock()
            from src.mcp_handlers.lifecycle.handlers import handle_archive_orphan_agents
            result = await handle_archive_orphan_agents({})
            data = _parse(result)
            assert data["archived_count"] == 0
            assert data["would_archive_count"] >= 1
            mock_storage.archive_agent.assert_not_called()

    @pytest.mark.asyncio
    async def test_stale_uuid_with_many_updates(self, server):
        old = (datetime.now(timezone.utc) - timedelta(hours=30)).isoformat()
        server.agent_metadata = {
            "12345678-1234-1234-1234-123456789abc": make_agent_meta(
                status="active", total_updates=5, last_update=old, label=None
            ),
        }
        with patch_lifecycle_server(server), \
             patch_agent_storage() as mock_storage:
            mock_storage.archive_agent = AsyncMock()
            from src.mcp_handlers.lifecycle.handlers import handle_archive_orphan_agents
            result = await handle_archive_orphan_agents({"max_updates": 10})
            data = _parse(result)
            # UUID-named, unlabeled, 5 updates, 30h old > unlabeled_hours threshold
            assert data["archived_count"] == 0
            assert data["would_archive_count"] >= 1
            mock_storage.archive_agent.assert_not_called()

    @pytest.mark.asyncio
    async def test_max_updates_skips_high_update_agents(self, server):
        old = (datetime.now(timezone.utc) - timedelta(hours=30)).isoformat()
        server.agent_metadata = {
            "12345678-1234-1234-1234-123456789abc": make_agent_meta(
                status="active", total_updates=5, last_update=old, label=None
            ),
        }
        with patch_lifecycle_server(server), \
             patch_agent_storage() as mock_storage:
            mock_storage.archive_agent = AsyncMock()
            from src.mcp_handlers.lifecycle.handlers import handle_archive_orphan_agents
            # Default max_updates=3, agent has 5 updates — should be skipped
            result = await handle_archive_orphan_agents({})
            data = _parse(result)
            assert data["archived_count"] == 0

    @pytest.mark.asyncio
    async def test_max_updates_blocks_env_enabled_mutation(self, server, monkeypatch):
        monkeypatch.setenv("UNITARES_ENABLE_AUTO_AGENT_ARCHIVAL", "true")
        old = (datetime.now(timezone.utc) - timedelta(hours=30)).isoformat()
        high_update_id = "12345678-1234-1234-1234-123456789abc"
        low_update_id = "low-id"
        server.agent_metadata = {
            high_update_id: make_agent_meta(
                status="active", total_updates=5, last_update=old, label=None
            ),
            low_update_id: make_agent_meta(
                status="active", total_updates=1, last_update=old, label=None
            ),
        }
        server.monitors = {
            high_update_id: MagicMock(),
            low_update_id: MagicMock(),
        }
        with patch_lifecycle_server(server), \
             patch_agent_storage() as mock_storage:
            mock_storage.archive_agent = AsyncMock()
            from src.mcp_handlers.lifecycle.handlers import handle_archive_orphan_agents
            result = await handle_archive_orphan_agents({"dry_run": False})
            data = _parse(result)

        archived_ids = [
            call.args[0] for call in mock_storage.archive_agent.await_args_list
        ]
        assert archived_ids == [low_update_id]
        assert data["archived_count"] == 1
        assert server.agent_metadata[high_update_id].status == "active"
        assert server.agent_metadata[low_update_id].status == "archived"

    @pytest.mark.asyncio
    async def test_max_age_hours_scales_thresholds(self, server):
        # Tier-2 (non-UUID, unlabeled, 1 update): with max_age_hours=2 the
        # low_update_hours tier fires at 1.0h, agent is 2h old → archived.
        old = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        server.agent_metadata = {
            "some-non-uuid-agent": make_agent_meta(
                status="active", total_updates=1, last_update=old, label=None
            ),
        }
        with patch_lifecycle_server(server), \
             patch_agent_storage() as mock_storage:
            mock_storage.archive_agent = AsyncMock()
            from src.mcp_handlers.lifecycle.handlers import handle_archive_orphan_agents
            result = await handle_archive_orphan_agents({"max_age_hours": 2})
            data = _parse(result)
            assert data["archived_count"] == 0
            assert data["would_archive_count"] >= 1
            assert data["thresholds"]["max_age_hours"] == 2.0
            mock_storage.archive_agent.assert_not_called()

    @pytest.mark.asyncio
    async def test_thresholds_in_response(self, server):
        server.agent_metadata = {}
        with patch_lifecycle_server(server), \
             patch_agent_storage() as mock_storage:
            mock_storage.archive_agent = AsyncMock()
            from src.mcp_handlers.lifecycle.handlers import handle_archive_orphan_agents
            result = await handle_archive_orphan_agents({})
            data = _parse(result)
            assert "thresholds" in data
            assert "low_update_hours" in data["thresholds"]
            assert "unlabeled_hours" in data["thresholds"]
            # zero_update_hours removed — tier-1 (UUID + 0 updates) no longer
            # classifies as archivable.
            assert "zero_update_hours" not in data["thresholds"]


# ============================================================================
# handle_mark_response_complete
# ============================================================================

class TestMarkResponseComplete:

    @pytest.fixture
    def server(self):
        return make_mock_server()

    @pytest.mark.asyncio
    async def test_mark_complete_success(self, server):
        meta = make_agent_meta(_registry_version=1, status="active")
        server.agent_metadata = {"agent-1": meta}

        with patch_lifecycle_server(server, require_registered=("agent-1", None)), \
             patch("src.agent_metadata_persistence.agent_metadata", server.agent_metadata), \
             patch_agent_storage() as mock_storage, \
             patch("src.mcp_handlers.utils.verify_agent_ownership", return_value=True), \
             patch("src.knowledge_graph.get_knowledge_graph", new_callable=AsyncMock, side_effect=Exception("no graph")):
            mock_storage.transition_response_state = AsyncMock(return_value="active")
            from src.mcp_handlers.lifecycle.handlers import handle_mark_response_complete
            result = await handle_mark_response_complete({"agent_id": "agent-1"})
            data = _parse(result)
            assert data["success"] is True
            assert data["status"] == "waiting_input"
            assert meta.status == "waiting_input"

    @pytest.mark.asyncio
    async def test_mark_complete_with_summary(self, server):
        meta = make_agent_meta(_registry_version=1, status="active")
        server.agent_metadata = {"agent-1": meta}

        with patch_lifecycle_server(server, require_registered=("agent-1", None)), \
             patch("src.agent_metadata_persistence.agent_metadata", server.agent_metadata), \
             patch_agent_storage() as mock_storage, \
             patch("src.mcp_handlers.utils.verify_agent_ownership", return_value=True), \
             patch("src.knowledge_graph.get_knowledge_graph", new_callable=AsyncMock, side_effect=Exception("no graph")):
            mock_storage.transition_response_state = AsyncMock(return_value="active")
            from src.mcp_handlers.lifecycle.handlers import handle_mark_response_complete
            result = await handle_mark_response_complete({
                "agent_id": "agent-1", "summary": "Done with refactoring",
            })
            data = _parse(result)
            assert data["success"] is True
            meta.add_lifecycle_event.assert_called_once()
            call_args = meta.add_lifecycle_event.call_args
            assert "Done with refactoring" in str(call_args)

    @pytest.mark.asyncio
    async def test_mark_complete_not_registered(self, server):
        from mcp.types import TextContent
        error = TextContent(type="text", text='{"error": "not registered"}')

        with patch_lifecycle_server(server, require_registered=(None, error)):
            from src.mcp_handlers.lifecycle.handlers import handle_mark_response_complete
            result = await handle_mark_response_complete({})
            assert "not registered" in result[0].text

    @pytest.mark.asyncio
    async def test_mark_complete_ownership_denied(self, server):
        meta = make_agent_meta(status="active")
        server.agent_metadata = {"agent-1": meta}

        with patch_lifecycle_server(server, require_registered=("agent-1", None)), \
             patch("src.mcp_handlers.utils.verify_agent_ownership", return_value=False):
            from src.mcp_handlers.lifecycle.handlers import handle_mark_response_complete
            result = await handle_mark_response_complete({"agent_id": "agent-1"})
            text = result[0].text
            assert "auth" in text.lower()

    @pytest.mark.asyncio
    async def test_persist_failure_does_not_mutate_meta(self, server):
        """If completion raises, in-memory meta must NOT change (prevents clobber-on-load)."""
        meta = make_agent_meta(status="active")
        meta.last_response_at = None
        meta.response_completed = False
        server.agent_metadata = {"agent-1": meta}

        with patch_lifecycle_server(server, require_registered=("agent-1", None)), \
             patch_agent_storage() as mock_storage, \
             patch("src.mcp_handlers.utils.verify_agent_ownership", return_value=True):
            mock_storage.transition_response_state = AsyncMock(side_effect=RuntimeError("DB offline"))
            from src.mcp_handlers.lifecycle.handlers import handle_mark_response_complete
            result = await handle_mark_response_complete({"agent_id": "agent-1"})

            assert "PERSIST_FAILED" in result[0].text
            assert meta.status == "active"  # unchanged
            assert meta.last_response_at is None  # unchanged
            assert meta.response_completed is False  # unchanged
            meta.add_lifecycle_event.assert_not_called()


# ============================================================================
# handle_resume_agent (dashboard resume path)
# ============================================================================

class TestResumeAgent:

    @pytest.fixture(autouse=True)
    def _as_operator(self):
        """These calls target another agent, so the caller holds the operator token."""
        with operator_caller():
            yield


    @pytest.fixture
    def server(self):
        return make_mock_server()

    @pytest.mark.asyncio
    async def test_resume_paused_agent(self, server):
        meta = make_agent_meta(_registry_version=1, status="paused", paused_at="2026-01-01T00:00:00+00:00")
        server.agent_metadata = {"agent-1": meta}

        with patch_lifecycle_server(server, require_registered=("agent-1", None)), \
             patch("src.agent_metadata_persistence.agent_metadata", server.agent_metadata), \
             patch_agent_storage() as mock_storage:
            mock_storage.transition_response_state = AsyncMock(return_value="paused")
            mock_storage.persist_runtime_state = AsyncMock()
            from src.mcp_handlers.lifecycle.operations import handle_resume_agent
            result = await handle_resume_agent({"agent_id": "agent-1"})

            data = _parse(result)
            assert data["success"] is True
            assert data["lifecycle_status"] == "active"
            assert meta.status == "active"
            assert meta.paused_at is None
            meta.add_lifecycle_event.assert_called_once()

    @pytest.mark.asyncio
    async def test_rejects_non_resumable_agent(self, server):
        meta = make_agent_meta(status="active")
        server.agent_metadata = {"agent-1": meta}

        with patch_lifecycle_server(server, require_registered=("agent-1", None)), \
             patch_agent_storage() as mock_storage:
            mock_storage.transition_response_state = AsyncMock(return_value=False)
            from src.mcp_handlers.lifecycle.operations import handle_resume_agent
            result = await handle_resume_agent({"agent_id": "agent-1"})

            assert "AGENT_NOT_RESUMABLE" in result[0].text
            mock_storage.transition_response_state.assert_awaited_once()
            # No mutation, no persist call
            mock_storage.update_agent.assert_not_called()
            meta.add_lifecycle_event.assert_not_called()

    @pytest.mark.asyncio
    async def test_persist_failure_does_not_mutate_meta(self, server):
        """If the transition raises, in-memory meta must NOT change."""
        meta = make_agent_meta(status="paused", paused_at="2026-01-01T00:00:00+00:00")
        server.agent_metadata = {"agent-1": meta}

        with patch_lifecycle_server(server, require_registered=("agent-1", None)), \
             patch_agent_storage() as mock_storage:
            mock_storage.transition_response_state = AsyncMock(side_effect=RuntimeError("DB offline"))
            mock_storage.persist_runtime_state = AsyncMock()
            from src.mcp_handlers.lifecycle.operations import handle_resume_agent
            result = await handle_resume_agent({"agent_id": "agent-1"})

            assert "PERSIST_FAILED" in result[0].text
            assert meta.status == "paused"  # unchanged
            assert meta.paused_at == "2026-01-01T00:00:00+00:00"  # unchanged
            meta.add_lifecycle_event.assert_not_called()


class TestListAgentsLiteImplicit:
    """Tests for implicit lite=False when advanced params are used without explicit lite flag."""

    @pytest.fixture
    def server(self):
        server = make_mock_server()
        meta = make_agent_meta(status="active", label="Agent1", total_updates=5, notes="")
        server.agent_metadata = {"a1": meta}

        mock_monitor = MagicMock()
        mock_monitor.state = SimpleNamespace(
            E=0.7, I=0.3, S=0.5, V=0.0, coherence=0.8,
            lambda1=0.1, void_active=False, coherence_history=[]
        )
        mock_monitor.get_metrics.return_value = {
            "risk_score": 0.3, "current_risk": 0.3,
            "phi": 0.5, "verdict": "safe", "mean_risk": 0.3,
        }
        server.get_or_create_monitor.return_value = mock_monitor
        server.monitors = {"a1": mock_monitor}

        health_status = MagicMock()
        health_status.value = "healthy"
        server.health_checker = MagicMock()
        server.health_checker.get_health_status.return_value = (health_status, {})
        return server

    @pytest.mark.asyncio
    async def test_include_metrics_triggers_full_mode(self, server):
        """Line 65: include_metrics=True triggers full mode even without explicit lite=False."""
        with patch_lifecycle_server(server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({"include_metrics": True})
            data = _parse(result)
            # Full mode returns 'summary' with 'total' key
            assert "summary" in data
            assert "total" in data["summary"]

    @pytest.mark.asyncio
    async def test_limit_triggers_full_mode(self, server):
        """Line 67: limit param triggers full mode without explicit lite flag."""
        with patch_lifecycle_server(server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({"limit": 10})
            data = _parse(result)
            assert "summary" in data

    @pytest.mark.asyncio
    async def test_offset_triggers_full_mode(self, server):
        """Line 67: offset param triggers full mode without explicit lite flag."""
        with patch_lifecycle_server(server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({"offset": 5})
            data = _parse(result)
            assert "summary" in data

    @pytest.mark.asyncio
    async def test_status_filter_non_active_triggers_full_mode(self, server):
        """Line 69: status_filter != 'active' triggers full mode."""
        server.agent_metadata["a1"].status = "archived"
        with patch_lifecycle_server(server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({"status_filter": "all"})
            data = _parse(result)
            assert "summary" in data

    @pytest.mark.asyncio
    async def test_include_test_agents_triggers_full_mode(self, server):
        """Line 71: include_test_agents=True triggers full mode."""
        with patch_lifecycle_server(server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({"include_test_agents": True})
            data = _parse(result)
            assert "summary" in data

    @pytest.mark.asyncio
    async def test_summary_only_triggers_full_mode(self, server):
        """Line 73: summary_only=True triggers full mode."""
        with patch_lifecycle_server(server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({"summary_only": True})
            data = _parse(result)
            assert "total" in data

    @pytest.mark.asyncio
    async def test_grouped_false_triggers_full_mode(self, server):
        """Line 73: grouped=False triggers full mode."""
        with patch_lifecycle_server(server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({"grouped": False})
            data = _parse(result)
            assert "summary" in data


# ============================================================================
# handle_list_agents - Lite Mode: named_only and edge cases (lines 117, 121, 128, 131-132)
# ============================================================================

class TestListAgentsLiteEdgeCases:

    @pytest.fixture
    def server(self):
        return make_mock_server()

    @pytest.mark.asyncio
    async def test_named_only_false_shows_all(self, server):
        """Line 117: named_only=False (explicit) passes through without filtering."""
        server.agent_metadata = {
            "agent-labeled": make_agent_meta(label="Named", total_updates=5),
            "agent-unlabeled": make_agent_meta(label=None, total_updates=5),
        }
        with patch_lifecycle_server(server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({"lite": True, "named_only": False})
            data = _parse(result)
            ids = [a["id"] for a in data["agents"]]
            assert "agent-labeled" in ids
            assert "agent-unlabeled" in ids

    @pytest.mark.asyncio
    async def test_named_only_none_filters_ghosts(self, server):
        """Line 121: named_only=None (auto) skips unlabeled agents with 0 updates."""
        server.agent_metadata = {
            "agent-labeled": make_agent_meta(label="Named", total_updates=5),
            "ghost-agent": make_agent_meta(label=None, total_updates=0),
        }
        with patch_lifecycle_server(server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({"lite": True, "recent_days": 0})
            data = _parse(result)
            ids = [a["id"] for a in data["agents"]]
            assert "agent-labeled" in ids
            assert "ghost-agent" not in ids

    @pytest.mark.asyncio
    async def test_naive_datetime_last_update(self, server):
        """Line 128: last_update without timezone info gets UTC applied."""
        # Create a naive datetime (no 'Z', no timezone offset)
        naive_recent = datetime.now().isoformat()  # naive, no tz
        server.agent_metadata = {
            "naive-agent": make_agent_meta(last_update=naive_recent, total_updates=5),
        }
        with patch_lifecycle_server(server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({"lite": True, "recent_days": 7})
            data = _parse(result)
            ids = [a["id"] for a in data["agents"]]
            assert "naive-agent" in ids

    @pytest.mark.asyncio
    async def test_unparseable_last_update_kept(self, server):
        """Lines 131-132: Agents with unparseable date are kept (exception caught)."""
        server.agent_metadata = {
            "bad-date-agent": make_agent_meta(last_update="NOT-A-DATE", total_updates=5),
        }
        with patch_lifecycle_server(server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({"lite": True, "recent_days": 7})
            data = _parse(result)
            ids = [a["id"] for a in data["agents"]]
            assert "bad-date-agent" in ids


# ============================================================================
# handle_list_agents - Full Mode: status inference and metrics edge cases
# (lines 196, 200, 204, 208-209, 215-241, 279, 282-283, 299-359, 364,
#  384-386, 417, 465-469, 480-481)
# ============================================================================

class TestListAgentsFullModeEdgeCases:

    @pytest.fixture
    def server(self):
        server = make_mock_server()
        health_status = MagicMock()
        health_status.value = "healthy"
        server.health_checker = MagicMock()
        server.health_checker.get_health_status.return_value = (health_status, {})
        return server

    def _make_monitor(self):
        mock_monitor = MagicMock()
        mock_monitor.state = SimpleNamespace(
            E=0.7, I=0.3, S=0.5, V=0.0, coherence=0.8,
            lambda1=0.1, void_active=False, coherence_history=[]
        )
        mock_monitor.get_metrics.return_value = {
            "risk_score": 0.3, "current_risk": 0.3,
            "phi": 0.5, "verdict": "safe", "mean_risk": 0.3,
        }
        return mock_monitor

    @pytest.mark.asyncio
    async def test_full_mode_filters_by_status(self, server):
        """Line 196: status_filter != 'all' filters by status."""
        server.agent_metadata = {
            "active-1": make_agent_meta(status="active", total_updates=3, notes=""),
            "paused-1": make_agent_meta(status="paused", total_updates=3, notes=""),
        }
        server.get_or_create_monitor.return_value = self._make_monitor()
        with patch_lifecycle_server(server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({
                "lite": False, "grouped": False, "include_metrics": False,
                "status_filter": "active",
            })
            data = _parse(result)
            assert data["summary"]["total"] == 1

    @pytest.mark.asyncio
    async def test_full_mode_filters_test_agents(self, server):
        """Line 200: test agents filtered by default in full mode."""
        server.agent_metadata = {
            "real-agent": make_agent_meta(status="active", total_updates=5, notes=""),
            "test_foo": make_agent_meta(status="active", total_updates=5, notes=""),
        }
        server.get_or_create_monitor.return_value = self._make_monitor()
        with patch_lifecycle_server(server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({
                "lite": False, "grouped": False, "include_metrics": False,
            })
            data = _parse(result)
            assert data["summary"]["total"] == 1

    @pytest.mark.asyncio
    async def test_full_mode_min_updates_filter(self, server):
        """Line 204: min_updates filter in full mode."""
        server.agent_metadata = {
            "active-agent": make_agent_meta(status="active", total_updates=10, notes=""),
            "low-agent": make_agent_meta(status="active", total_updates=0, notes=""),
        }
        server.get_or_create_monitor.return_value = self._make_monitor()
        with patch_lifecycle_server(server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({
                "lite": False, "grouped": False, "include_metrics": False,
                "min_updates": 5,
            })
            data = _parse(result)
            assert data["summary"]["total"] == 1

    @pytest.mark.asyncio
    async def test_full_mode_loaded_only_filter(self, server):
        """Lines 208-209: loaded_only=True only shows agents with monitors in memory."""
        server.agent_metadata = {
            "loaded": make_agent_meta(status="active", total_updates=5, notes=""),
            "unloaded": make_agent_meta(status="active", total_updates=5, notes=""),
        }
        mock_monitor = self._make_monitor()
        server.monitors = {"loaded": mock_monitor}
        server.get_or_create_monitor.return_value = mock_monitor
        with patch_lifecycle_server(server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({
                "lite": False, "grouped": False, "include_metrics": False,
                "loaded_only": True,
            })
            data = _parse(result)
            assert data["summary"]["total"] == 1

    @pytest.mark.asyncio
    async def test_full_mode_handles_unknown_status(self, server):
        """Agents with unrecognized status are handled gracefully (timezone is imported)."""
        recent = datetime.now(timezone.utc).isoformat()
        meta_unknown = make_agent_meta(status="unknown_status", total_updates=5, notes="", last_update=recent)
        server.agent_metadata = {"unknown-agent": meta_unknown}
        server.get_or_create_monitor.return_value = self._make_monitor()

        with patch_lifecycle_server(server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({
                "lite": False, "grouped": False, "include_metrics": False,
                "status_filter": "all",
            })
            data = _parse(result)
            assert data["success"] is True

    @pytest.mark.asyncio
    async def test_full_mode_metrics_error_in_monitor(self, server):
        """Lines 299-302: metrics error when monitor is in memory but get_metrics fails."""
        server.agent_metadata = {
            "agent-err": make_agent_meta(status="active", total_updates=5, notes=""),
        }
        error_monitor = MagicMock()
        error_monitor.state = SimpleNamespace(
            E=0.7, I=0.3, S=0.5, V=0.0, coherence=0.8,
            lambda1=0.1, void_active=False, coherence_history=[]
        )
        error_monitor.get_metrics.side_effect = RuntimeError("metrics broken")
        server.monitors = {"agent-err": error_monitor}
        server.get_or_create_monitor.return_value = error_monitor
        with patch_lifecycle_server(server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({
                "lite": False, "grouped": False, "include_metrics": True,
            })
            data = _parse(result)
            agent = data["agents"][0]
            assert agent["health_status"] == "error"
            assert agent["metrics"] is None

    @pytest.mark.asyncio
    async def test_full_mode_metrics_not_in_memory_uses_cached_health(self, server):
        """Non-resident monitors are not hydrated from list_agents."""
        server.agent_metadata = {
            "agent-load": make_agent_meta(status="active", total_updates=5, notes="", health_status=None),
        }
        # No monitor in memory
        server.monitors = {}
        mock_monitor = self._make_monitor()
        server.get_or_create_monitor.return_value = mock_monitor
        with patch_lifecycle_server(server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({
                "lite": False, "grouped": False, "include_metrics": True,
            })
            data = _parse(result)
            agent = data["agents"][0]
            assert agent["health_status"] == "unknown"
            assert agent["metrics"] is None
            server.get_or_create_monitor.assert_not_called()

    @pytest.mark.asyncio
    async def test_full_mode_cached_health_status_used(self, server):
        """Lines 311-312: cached health_status used when available and not 'unknown'."""
        server.agent_metadata = {
            "agent-cached": make_agent_meta(status="active", total_updates=5, notes="", health_status="moderate"),
        }
        server.monitors = {}
        mock_monitor = self._make_monitor()
        server.get_or_create_monitor.return_value = mock_monitor
        with patch_lifecycle_server(server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({
                "lite": False, "grouped": False, "include_metrics": True,
            })
            data = _parse(result)
            agent = data["agents"][0]
            # Uses cached "moderate" rather than recalculating
            assert agent["health_status"] == "moderate"

    @pytest.mark.asyncio
    async def test_full_mode_no_metrics_uses_cached_health(self, server):
        """Line 364: when not requesting metrics, uses cached health_status."""
        server.agent_metadata = {
            "agent-cached": make_agent_meta(status="active", total_updates=5, notes="", health_status="critical"),
        }
        server.monitors = {}
        server.get_or_create_monitor.return_value = self._make_monitor()
        with patch_lifecycle_server(server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({
                "lite": False, "grouped": False, "include_metrics": False,
            })
            data = _parse(result)
            agent = data["agents"][0]
            assert agent["health_status"] == "critical"
            assert agent["metrics"] is None

    @pytest.mark.asyncio
    async def test_full_mode_no_metrics_without_cached_health_stays_unknown(self, server):
        """No-metrics list_agents uses cached health only and never hydrates."""
        meta = make_agent_meta(status="active", total_updates=5, notes="", health_status=None)
        server.agent_metadata = {"agent-calc": meta}
        server.monitors = {}
        mock_monitor = self._make_monitor()
        server.get_or_create_monitor.return_value = mock_monitor
        with patch_lifecycle_server(server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({
                "lite": False, "grouped": False, "include_metrics": False,
            })
            data = _parse(result)
            agent = data["agents"][0]
            assert agent["health_status"] == "unknown"
            assert meta.health_status is None
            server.get_or_create_monitor.assert_not_called()

    @pytest.mark.asyncio
    async def test_full_mode_no_metrics_calculation_error(self, server):
        """Lines 384-386: error calculating health sets 'unknown'."""
        meta = make_agent_meta(status="active", total_updates=5, notes="", health_status=None)
        server.agent_metadata = {"agent-err": meta}
        server.monitors = {}
        server.get_or_create_monitor.side_effect = RuntimeError("no monitor")
        with patch_lifecycle_server(server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({
                "lite": False, "grouped": False, "include_metrics": False,
            })
            data = _parse(result)
            agent = data["agents"][0]
            assert agent["health_status"] == "unknown"

    @pytest.mark.asyncio
    async def test_full_mode_offset_only_no_limit(self, server):
        """Line 417: offset without limit slices from offset to end."""
        server.agent_metadata = {
            f"a{i}": make_agent_meta(status="active", label=f"Agent{i}", total_updates=5, notes="")
            for i in range(5)
        }
        server.monitors = {}
        server.get_or_create_monitor.return_value = self._make_monitor()
        with patch_lifecycle_server(server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({
                "lite": False, "grouped": False, "include_metrics": False,
                "offset": 2,
            })
            data = _parse(result)
            assert data["summary"]["total"] == 5
            assert data["summary"]["returned"] == 3

    @pytest.mark.asyncio
    async def test_full_mode_ungrouped_with_metrics_health_breakdown(self, server):
        """Lines 465-469: ungrouped mode with include_metrics includes by_health."""
        server.agent_metadata = {
            "a1": make_agent_meta(status="active", total_updates=5, notes=""),
        }
        mock_monitor = self._make_monitor()
        server.monitors = {"a1": mock_monitor}
        server.get_or_create_monitor.return_value = mock_monitor
        with patch_lifecycle_server(server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({
                "lite": False, "grouped": False, "include_metrics": True,
            })
            data = _parse(result)
            assert "by_health" in data["summary"]
            assert "healthy" in data["summary"]["by_health"]

    @pytest.mark.asyncio
    async def test_full_mode_exception_returns_error(self, server):
        """Lines 480-481: top-level exception returns system error."""
        # Make agent_metadata iteration raise
        server.agent_metadata = MagicMock()
        server.agent_metadata.items.side_effect = RuntimeError("DB connection failed")
        with patch_lifecycle_server(server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({"lite": False})
            text = result[0].text
            assert "error" in text.lower()

    @pytest.mark.asyncio
    async def test_full_mode_metrics_safe_float_none_value(self, server):
        """Lines 279, 282-283: safe_float handles None and invalid values."""
        server.agent_metadata = {
            "a1": make_agent_meta(status="active", total_updates=5, notes=""),
        }
        mock_monitor = MagicMock()
        mock_monitor.state = SimpleNamespace(
            E=None, I=0.3, S=0.5, V=0.0, coherence=0.8,
            lambda1=None, void_active=None, coherence_history=[]
        )
        mock_monitor.get_metrics.return_value = {
            "risk_score": None, "current_risk": None,
            "phi": None, "verdict": None, "mean_risk": None,
        }
        server.monitors = {"a1": mock_monitor}
        with patch_lifecycle_server(server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({
                "lite": False, "grouped": False, "include_metrics": True,
            })
            data = _parse(result)
            agent = data["agents"][0]
            assert agent["metrics"]["E"] == 0.0  # safe_float(None) -> 0.0


# ============================================================================
# handle_get_agent_metadata - Redis cache hit and edge cases
# (lines 506-531, 553, 557-561, 620-623, 647-648, 667)
# ============================================================================

class TestGetAgentMetadataEdgeCases:

    @pytest.fixture
    def server(self):
        return make_mock_server()

    @pytest.mark.asyncio
    async def test_get_metadata_redis_cache_hit(self, server):
        """Lines 506-531: Redis cache hit returns directly without in-memory lookup.

        NOTE: The source imports AgentMetadata from src.metadata_db (line 509) but
        the class is actually AgentMetadataDB. We patch it at the import target to
        exercise the cache-hit code path.
        """
        from src.mcp_handlers.lifecycle.handlers import handle_get_agent_metadata

        cached_data = {
            "_registry_version": 1, "status": "active",
            "label": "CachedAgent",
            "tags": [],
            "notes": "",
            "purpose": None,
            "total_updates": 10,
            "last_update": datetime.now(timezone.utc).isoformat(),
            "created_at": datetime.now(timezone.utc).isoformat(),
        }

        mock_cache = AsyncMock()
        mock_cache.get = AsyncMock(return_value=cached_data)

        # Mock AgentMetadata class at the target location
        mock_meta = MagicMock()
        mock_meta.to_dict.return_value = cached_data

        server.monitors = {}

        # Patch AgentMetadata at the import target (src.mcp_server_std)
        with patch("src.agent_state.AgentMetadata", MagicMock(return_value=mock_meta)), \
             patch_lifecycle_server(server), \
             patch("src.cache.get_metadata_cache", return_value=mock_cache), \
             patch("src.governance_monitor.UNITARESMonitor") as mock_um:
            mock_um.get_eisv_labels.return_value = {"E": "Entropy"}
            result = await handle_get_agent_metadata({"target_agent": "agent-uuid-123"})
            data = _parse(result)
            assert data["status"] == "active"

    @pytest.mark.asyncio
    async def test_get_metadata_redis_cache_hit_with_monitor(self, server):
        """Lines 517-526: Cache hit with monitor state."""
        cached_data = {
            "_registry_version": 1, "status": "active", "label": "Cached", "tags": [], "notes": "",
            "purpose": None, "total_updates": 10,
            "last_update": datetime.now(timezone.utc).isoformat(),
            "created_at": datetime.now(timezone.utc).isoformat(),
        }

        mock_cache = AsyncMock()
        mock_cache.get = AsyncMock(return_value=cached_data)

        mock_meta = MagicMock()
        mock_meta.to_dict.return_value = cached_data.copy()

        mock_monitor = MagicMock()
        mock_monitor.state = SimpleNamespace(
            lambda1=0.1, coherence=0.9, void_active=False,
            E=0.8, I=0.2, S=0.6, V=0.0, coherence_history=[],
        )
        server.monitors = {"agent-uuid-123": mock_monitor}

        with patch("src.agent_state.AgentMetadata", MagicMock(return_value=mock_meta)), \
             patch_lifecycle_server(server), \
             patch("src.cache.get_metadata_cache", return_value=mock_cache), \
             patch("src.governance_monitor.UNITARESMonitor") as mock_um:
            mock_um.get_eisv_labels.return_value = {"E": "Entropy"}
            from src.mcp_handlers.lifecycle.handlers import handle_get_agent_metadata
            result = await handle_get_agent_metadata({"target_agent": "agent-uuid-123"})
            data = _parse(result)
            assert "current_state" in data
            assert data["current_state"]["coherence"] == 0.9

    @pytest.mark.asyncio
    async def test_get_metadata_live_record_beats_stale_cache(self, server):
        """A snapshot cached before a check-in must not be served, or written
        back over the live record, once this process holds a newer one.

        Seen live 2026-11-12: agent(action='get') cached total_updates=0, a
        check-in moved the database and the live record to 1, and every get
        for the rest of the TTL still answered 0 with the old last_update.
        """
        live = make_agent_meta(_registry_version=1, label="Live", total_updates=1)
        server.agent_metadata = {"agent-uuid-123": live}
        server.monitors = {}

        stale = {
            "status": "active", "label": "Live", "tags": [], "notes": "",
            "purpose": None, "total_updates": 0,
            "last_update": "2026-01-01T00:00:00+00:00",
            "created_at": "2026-01-01T00:00:00+00:00",
        }
        mock_cache = AsyncMock()
        mock_cache.get = AsyncMock(return_value=stale)
        # What the cache-hit path would rebuild from the stale snapshot.
        stale_meta = make_agent_meta(
            label="Live", total_updates=0, last_update=stale["last_update"]
        )

        with patch("src.agent_state.AgentMetadata", MagicMock(return_value=stale_meta)), \
             patch_lifecycle_server(server), \
             patch("src.cache.get_metadata_cache", return_value=mock_cache):
            from src.mcp_handlers.lifecycle.handlers import handle_get_agent_metadata
            result = await handle_get_agent_metadata({"target_agent": "agent-uuid-123"})
            data = _parse(result)

        assert data["total_updates"] == 1
        assert server.agent_metadata["agent-uuid-123"] is live
        mock_cache.get.assert_not_awaited()
        # The slow path refreshes the cache from the live record.
        mock_cache.set.assert_awaited_once()
        assert mock_cache.set.await_args.args[0] == "agent-uuid-123"

    @pytest.mark.asyncio
    async def test_get_metadata_invalidates_fill_that_raced_completion(self, server):
        from src.mcp_handlers.lifecycle.handlers import handle_get_agent_metadata

        agent_id = "agent-uuid-123"
        live = make_agent_meta(_registry_version=1, status="active")
        server.agent_metadata = {agent_id: live}
        server.monitors = {}
        cache = AsyncMock()
        redis = {}

        async def delayed_set(key, payload, ttl):
            live.status = "waiting_input"
            await cache.invalidate(key)
            redis[key] = payload

        cache.set.side_effect = delayed_set
        cache.invalidate.side_effect = lambda key: redis.pop(key, None)
        with patch_lifecycle_server(server), patch("src.cache.get_metadata_cache", return_value=cache):
            await handle_get_agent_metadata({"target_agent": agent_id})
        cache.set.assert_awaited_once()
        assert agent_id not in redis

    @pytest.mark.asyncio
    async def test_get_metadata_live_record_installed_during_cache_read_wins(self, server):
        """A live record that appears while the cache read is awaited must win:
        the stale snapshot is neither returned nor written over it.

        Interleaving from the #3242 review: the mapping starts empty, so the
        cache is read; during that await a check-in installs total_updates=1,
        and the read then returns the older total_updates=0.
        """
        live = make_agent_meta(label="Live", total_updates=1)
        server.agent_metadata = {}
        server.monitors = {}

        stale = {
            "status": "active", "label": "Live", "tags": [], "notes": "",
            "purpose": None, "total_updates": 0,
            "last_update": "2026-01-01T00:00:00+00:00",
            "created_at": "2026-01-01T00:00:00+00:00",
        }

        async def get_while_checkin_lands(key):
            server.agent_metadata[key] = live
            return stale

        mock_cache = AsyncMock()
        mock_cache.get = AsyncMock(side_effect=get_while_checkin_lands)
        stale_meta = make_agent_meta(
            label="Live", total_updates=0, last_update=stale["last_update"]
        )

        with patch("src.agent_state.AgentMetadata", MagicMock(return_value=stale_meta)), \
             patch_lifecycle_server(server), \
             patch("src.cache.get_metadata_cache", return_value=mock_cache):
            from src.mcp_handlers.lifecycle.handlers import handle_get_agent_metadata
            result = await handle_get_agent_metadata({"target_agent": "agent-uuid-123"})
            data = _parse(result)

        mock_cache.get.assert_awaited_once()
        assert data["total_updates"] == 1
        assert server.agent_metadata["agent-uuid-123"] is live

    @pytest.mark.asyncio
    async def test_get_metadata_label_lookup_in_memory(self, server):
        """Label lookup resolves against in-memory cache (reload path removed for anyio deadlock fix)."""
        meta = make_agent_meta(label="FoundInMemory", total_updates=10)

        server.agent_metadata = {"uuid-456": meta}
        server.monitors = {}

        with patch_lifecycle_server(server), \
             patch("src.cache.get_metadata_cache", side_effect=Exception("no cache")):
            from src.mcp_handlers.lifecycle.handlers import handle_get_agent_metadata
            result = await handle_get_agent_metadata({"target_agent": "FoundInMemory"})
            data = _parse(result)
            assert data["status"] == "active"

    @pytest.mark.asyncio
    async def test_get_metadata_no_last_update(self, server):
        """Lines 620-621: days_since_update is None when no last_update."""
        meta = make_agent_meta(label="NoUpdate", total_updates=10)
        # Explicitly clear last_update to trigger the else branch at line 619-620
        meta.last_update = None
        meta.to_dict.return_value["last_update"] = None
        server.agent_metadata = {"agent-1": meta}
        server.monitors = {}

        with patch_lifecycle_server(server, require_registered=("agent-1", None)):
            from src.mcp_handlers.lifecycle.handlers import handle_get_agent_metadata
            result = await handle_get_agent_metadata({})
            data = _parse(result)
            assert data["days_since_update"] is None

    @pytest.mark.asyncio
    async def test_get_metadata_bad_last_update_format(self, server):
        """Lines 622-623: unparseable last_update sets days_since_update to None."""
        meta = make_agent_meta(label="BadDate", total_updates=10, last_update="not-a-date")
        meta.to_dict.return_value["last_update"] = "not-a-date"
        server.agent_metadata = {"agent-1": meta}
        server.monitors = {}

        with patch_lifecycle_server(server, require_registered=("agent-1", None)):
            from src.mcp_handlers.lifecycle.handlers import handle_get_agent_metadata
            result = await handle_get_agent_metadata({})
            data = _parse(result)
            assert data["days_since_update"] is None

    @pytest.mark.asyncio
    async def test_get_metadata_agent_not_found_in_metadata(self, server):
        """Line 667: agent_id from require_registered_agent but not in agent_metadata."""
        server.agent_metadata = {}
        with patch_lifecycle_server(server, require_registered=("agent-1", None)):
            from src.mcp_handlers.lifecycle.handlers import handle_get_agent_metadata
            # This should raise KeyError since meta = mcp_server.agent_metadata[agent_id]
            # but the handler doesn't protect against that - let's see what happens
            try:
                result = await handle_get_agent_metadata({})
                # If it gets here, we expect an error
            except KeyError:
                pass  # Expected - agent_id not in metadata dict


# ============================================================================
# handle_update_agent_metadata - Redis cache invalidation (lines 712, 741-744)
# ============================================================================

class TestUpdateAgentMetadataEdgeCases:

    @pytest.fixture
    def server(self):
        return make_mock_server()

    @pytest.mark.asyncio
    async def test_update_purpose_empty_string_clears(self, server):
        """Line 712: empty string purpose gets cleared to None."""
        meta = make_agent_meta(purpose="Old purpose")
        server.agent_metadata = {"agent-1": meta}

        with patch_lifecycle_server(server, require_registered=("agent-1", None)), \
             patch_agent_storage() as mock_storage, \
             patch("src.mcp_handlers.identity.shared.require_write_permission", return_value=(True, None)), \
             patch("src.mcp_handlers.utils.verify_agent_ownership", return_value=True):
            mock_storage.update_agent = AsyncMock()
            mock_storage.persist_runtime_state = AsyncMock()
            from src.mcp_handlers.lifecycle.handlers import handle_update_agent_metadata
            result = await handle_update_agent_metadata({
                "agent_id": "agent-1", "purpose": "   ",  # Whitespace only
            })
            data = _parse(result)
            assert data["success"] is True
            assert meta.purpose is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("raises", [False, True])
    async def test_update_postgres_failure_preserves_cached_fields(self, server, raises):
        meta = make_agent_meta(tags=["old"], notes="old", purpose="old", status="archived")
        server.agent_metadata = {"agent-1": meta}

        with patch_lifecycle_server(server, require_registered=("agent-1", None)), \
             patch_agent_storage() as mock_storage, \
             patch("src.mcp_handlers.identity.shared.require_write_permission", return_value=(True, None)), \
             patch("src.mcp_handlers.utils.verify_agent_ownership", return_value=True):
            mock_storage.update_agent = AsyncMock(return_value=False)
            if raises:
                mock_storage.update_agent.side_effect = RuntimeError("PG down")
            from src.mcp_handlers.lifecycle.handlers import handle_update_agent_metadata
            result = await handle_update_agent_metadata({
                "agent_id": "agent-1", "tags": ["new"], "notes": "new notes",
                "purpose": "new", "status": "active",
            })
            data = _parse(result)
            mock_storage.update_agent.assert_awaited_once()
            assert data["success"] is False
            assert "not saved" in data["error"]
            assert (meta.tags, meta.notes, meta.purpose, meta.status) == (["old"], "old", "old", "archived")


# ============================================================================
# handle_archive_agent - Redis cache and DB edge cases (lines 831-834)
# ============================================================================

class TestArchiveAgentEdgeCases:

    @pytest.fixture(autouse=True)
    def _as_operator(self):
        """These calls target another agent, so the caller holds the operator token."""
        with operator_caller():
            yield


    @pytest.fixture
    def server(self):
        return make_mock_server()

    @pytest.mark.asyncio
    async def test_archive_postgres_failure_returns_error(self, server):
        """Persist-first: if DB write fails, archival returns an error and
        in-memory state is NOT mutated (prevents P011 desync)."""
        meta = make_agent_meta(status="active")
        server.agent_metadata = {"aaaaaaaa-0000-4000-8000-000000000001": meta}

        with patch_lifecycle_server(server, require_registered=("aaaaaaaa-0000-4000-8000-000000000001", None)), \
             patch_agent_storage() as mock_storage, \
             patch("src.mcp_handlers.utils.verify_agent_ownership", return_value=True):
            mock_storage.archive_agent = AsyncMock(side_effect=RuntimeError("PG down"))
            from src.mcp_handlers.lifecycle.handlers import handle_archive_agent
            result = await handle_archive_agent({"agent_id": "aaaaaaaa-0000-4000-8000-000000000001"})
            data = _parse(result)
            assert data.get("error_code") == "ARCHIVE_PERSIST_FAILED"
            # In-memory state must NOT be mutated when DB write fails
            assert meta.status == "active"


# ============================================================================
# handle_delete_agent - Backup path (lines 906-932, 951-954)
# ============================================================================

class TestDeleteAgentEdgeCases:

    @pytest.fixture(autouse=True)
    def _as_operator(self):
        """These calls target another agent, so the caller holds the operator token."""
        with operator_caller():
            yield


    @pytest.fixture
    def server(self):
        return make_mock_server()

    @pytest.mark.asyncio
    async def test_delete_with_backup(self, server, tmp_path):
        """backup_first=True writes a backup file before deletion."""
        meta = make_agent_meta(status="active", tags=[])
        server.agent_metadata = {"aaaaaaaa-0000-4000-8000-000000000001": meta}
        server.project_root = str(tmp_path)

        with patch_lifecycle_server(server, require_registered=("aaaaaaaa-0000-4000-8000-000000000001", None)), \
             patch_agent_storage() as mock_storage, \
             patch("src.mcp_handlers.utils.verify_agent_ownership", return_value=True):
            mock_storage.delete_agent = AsyncMock()
            from src.mcp_handlers.lifecycle.handlers import handle_delete_agent
            result = await handle_delete_agent({
                "agent_id": "aaaaaaaa-0000-4000-8000-000000000001", "confirm": True, "backup_first": True,
            })
            data = _parse(result)
            assert data["success"] is True
            assert data["archived"] is True
            assert data["backup_path"] is not None
            backup = Path(data["backup_path"])
            assert backup.parent == tmp_path / "data" / "archives"
            assert json.loads(backup.read_text(encoding="utf-8"))["metadata"]["status"] == "active"

    @pytest.mark.asyncio
    async def test_delete_backup_failure_continues(self, server, tmp_path):
        """A backup that cannot be written doesn't prevent deletion."""
        meta = make_agent_meta(status="active", tags=[])
        server.agent_metadata = {"aaaaaaaa-0000-4000-8000-000000000001": meta}
        # data/ is a file, so the archive directory cannot be created.
        (tmp_path / "data").write_text("not a directory", encoding="utf-8")
        server.project_root = str(tmp_path)

        with patch_lifecycle_server(server, require_registered=("aaaaaaaa-0000-4000-8000-000000000001", None)), \
             patch_agent_storage() as mock_storage, \
             patch("src.mcp_handlers.utils.verify_agent_ownership", return_value=True):
            mock_storage.delete_agent = AsyncMock()
            from src.mcp_handlers.lifecycle.handlers import handle_delete_agent
            result = await handle_delete_agent({
                "agent_id": "aaaaaaaa-0000-4000-8000-000000000001", "confirm": True, "backup_first": True,
            })
            data = _parse(result)
            assert data["success"] is True
            assert data["archived"] is False  # backup failed
            assert data["backup_path"] is None

    @pytest.mark.asyncio
    async def test_delete_backup_write_failure_leaves_no_partial_file(self, server, tmp_path):
        """A backup that fails mid-write is removed, so backup_path=None is accurate."""
        meta = make_agent_meta(status="active", tags=[])
        server.agent_metadata = {"aaaaaaaa-0000-4000-8000-000000000001": meta}
        server.project_root = str(tmp_path)

        with patch_lifecycle_server(server, require_registered=("aaaaaaaa-0000-4000-8000-000000000001", None)), \
             patch_agent_storage() as mock_storage, \
             patch("src.mcp_handlers.utils.verify_agent_ownership", return_value=True), \
             patch("json.dump", side_effect=OSError("disk full")):
            mock_storage.delete_agent = AsyncMock()
            from src.mcp_handlers.lifecycle.handlers import handle_delete_agent
            result = await handle_delete_agent({
                "agent_id": "aaaaaaaa-0000-4000-8000-000000000001", "confirm": True, "backup_first": True,
            })
            data = _parse(result)
            assert data["success"] is True
            assert data["backup_path"] is None
            assert list((tmp_path / "data" / "archives").iterdir()) == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("raises", [True, False])
    async def test_delete_postgres_failure_preserves_live_state(self, server, raises):
        """A failed durable delete must not claim success or remove live state."""
        meta = make_agent_meta(status="active", tags=[])
        agent_id = "aaaaaaaa-0000-4000-8000-000000000001"
        monitor = object()
        server.agent_metadata = {agent_id: meta}
        server.monitors = {agent_id: monitor}

        with patch_lifecycle_server(server, require_registered=("aaaaaaaa-0000-4000-8000-000000000001", None)), \
             patch_agent_storage() as mock_storage, \
             patch("src.mcp_handlers.utils.verify_agent_ownership", return_value=True), \
             patch("src.mcp_handlers.lifecycle.mutation._invalidate_agent_cache", new_callable=AsyncMock) as invalidate, \
             patch("src.audit_log.audit_logger._write_entry") as audit:
            mock_storage.delete_agent = AsyncMock(
                side_effect=RuntimeError("PG down") if raises else None,
                return_value=False,
            )
            from src.mcp_handlers.lifecycle.handlers import handle_delete_agent
            result = await handle_delete_agent({
                "agent_id": "aaaaaaaa-0000-4000-8000-000000000001", "confirm": True, "backup_first": False,
            })
            data = _parse(result)
            assert data["success"] is False
            assert data["error_code"] == "DELETE_PERSIST_FAILED"
            assert meta.status == "active"
            assert server.monitors[agent_id] is monitor
            meta.add_lifecycle_event.assert_not_called()
            invalidate.assert_not_awaited()
            audit.assert_not_called()

    @pytest.mark.asyncio
    async def test_delete_persists_before_mutating_live_state(self, server):
        agent_id = "aaaaaaaa-0000-4000-8000-000000000001"
        meta = make_agent_meta(status="active", tags=[])
        monitor = object()
        server.agent_metadata = {agent_id: meta}
        server.monitors = {agent_id: monitor}

        async def persist(target):
            assert target == agent_id
            assert meta.status == "active"
            assert server.monitors[agent_id] is monitor
            meta.add_lifecycle_event.assert_not_called()
            return True

        with patch_lifecycle_server(server, require_registered=(agent_id, None)), \
             patch_agent_storage() as mock_storage, \
             patch("src.mcp_handlers.lifecycle.mutation._invalidate_agent_cache", new_callable=AsyncMock) as invalidate:
            mock_storage.delete_agent = AsyncMock(side_effect=persist)
            from src.mcp_handlers.lifecycle.handlers import handle_delete_agent
            result = await handle_delete_agent({
                "agent_id": agent_id, "confirm": True, "backup_first": False,
            })
            assert _parse(result)["success"] is True
            mock_storage.delete_agent.assert_awaited_once_with(agent_id)
            assert meta.status == "deleted"
            assert agent_id not in server.monitors
            meta.add_lifecycle_event.assert_called_once_with("deleted", "Manual deletion")
            invalidate.assert_awaited_once_with(agent_id)


# ============================================================================
# handle_archive_old_test_agents - dry_run, monitors, PG failures
# (lines 1013, 1017-1018, 1025-1026, 1037, 1041-1042)
# ============================================================================

class TestArchiveOldTestAgentsEdgeCases:

    @pytest.fixture(autouse=True)
    def _as_operator(self):
        # Fleet-wide sweeps archive other agents and list their ids, so they
        # run as an operator; the non-operator refusal and redaction are
        # covered in tests/test_archival_sweep_operator_gate.py.
        with operator_caller():
            yield

    @pytest.fixture
    def server(self):
        return make_mock_server()

    @pytest.mark.asyncio
    async def test_unloads_monitor_on_low_update_archive(self, server, monkeypatch):
        """Lines 1013, 1017-1018: archiving unloads monitor and handles PG failure."""
        monkeypatch.setenv("UNITARES_ENABLE_AUTO_AGENT_ARCHIVAL", "true")
        recent = datetime.now(timezone.utc).isoformat()
        meta = make_agent_meta(status="active", last_update=recent, total_updates=1)
        server.agent_metadata = {"test_ping": meta}
        server.monitors = {"test_ping": MagicMock()}

        with patch_lifecycle_server(server), \
             patch_agent_storage() as mock_storage:
            mock_storage.archive_agent = AsyncMock()
            from src.mcp_handlers.lifecycle.handlers import handle_archive_old_test_agents
            result = await handle_archive_old_test_agents({"dry_run": False})
            data = _parse(result)
            assert data["archived_count"] >= 1
            assert "test_ping" not in server.monitors  # Monitor unloaded

    @pytest.mark.asyncio
    async def test_stale_agent_unloads_monitor(self, server, monkeypatch):
        """Lines 1037, 1041-1042: stale agent archival unloads monitor."""
        monkeypatch.setenv("UNITARES_ENABLE_AUTO_AGENT_ARCHIVAL", "true")
        old = (datetime.now() - timedelta(hours=12)).isoformat()
        meta = make_agent_meta(status="active", last_update=old, total_updates=10)
        server.agent_metadata = {"test_stale": meta}
        server.monitors = {"test_stale": MagicMock()}

        with patch_lifecycle_server(server), \
             patch_agent_storage() as mock_storage:
            mock_storage.archive_agent = AsyncMock()
            from src.mcp_handlers.lifecycle.handlers import handle_archive_old_test_agents
            result = await handle_archive_old_test_agents({"dry_run": False})
            data = _parse(result)
            assert data["archived_count"] >= 1
            assert "test_stale" not in server.monitors

    @pytest.mark.asyncio
    async def test_include_all_default_max_age_3_days(self, server, monkeypatch):
        """Lines 1025-1026: include_all with no explicit age uses 3 days default."""
        monkeypatch.setenv("UNITARES_ENABLE_AUTO_AGENT_ARCHIVAL", "true")
        old = (datetime.now() - timedelta(days=5)).isoformat()
        server.agent_metadata = {
            "non-test-stale": make_agent_meta(status="active", last_update=old, total_updates=5),
        }
        with patch_lifecycle_server(server), \
             patch_agent_storage() as mock_storage:
            mock_storage.archive_agent = AsyncMock()
            from src.mcp_handlers.lifecycle.handlers import handle_archive_old_test_agents
            result = await handle_archive_old_test_agents({"include_all": True})
            data = _parse(result)
            assert data["max_age_days"] == 3.0
            assert data["archived_count"] == 0
            assert data["would_archive_count"] >= 1
            mock_storage.archive_agent.assert_not_called()


# ============================================================================
# handle_archive_orphan_agents - edge cases
# (lines 1113, 1115-1116, 1144, 1148-1149)
# ============================================================================

class TestArchiveOrphanAgentsEdgeCases:

    @pytest.fixture(autouse=True)
    def _as_operator(self):
        # Fleet-wide sweeps archive other agents and list their ids, so they
        # run as an operator; the non-operator refusal and redaction are
        # covered in tests/test_archival_sweep_operator_gate.py.
        with operator_caller():
            yield

    @pytest.fixture
    def server(self):
        return make_mock_server()

    @pytest.mark.asyncio
    async def test_timezone_aware_age_calculation(self, server):
        """Line 1113: when last_update has tzinfo, uses timezone-aware calculation."""
        # Tier-2 case (non-UUID, 1 update) since tier-1 no longer classifies.
        old = (datetime.now(timezone.utc) - timedelta(hours=5)).isoformat()
        server.agent_metadata = {
            "some-non-uuid-agent": make_agent_meta(
                status="active", total_updates=1, last_update=old, label=None
            ),
        }
        with patch_lifecycle_server(server), \
             patch_agent_storage() as mock_storage:
            mock_storage.archive_agent = AsyncMock()
            from src.mcp_handlers.lifecycle.handlers import handle_archive_orphan_agents
            result = await handle_archive_orphan_agents({})
            data = _parse(result)
            assert data["archived_count"] == 0
            assert data["would_archive_count"] >= 1
            mock_storage.archive_agent.assert_not_called()

    @pytest.mark.asyncio
    async def test_unparseable_date_skipped(self, server):
        """Lines 1115-1116: ValueError/TypeError on date parsing skips agent."""
        # Use tier-2-shaped fixture so that a parseable date would otherwise
        # classify as archivable — proves the date guard is what's skipping.
        server.agent_metadata = {
            "some-non-uuid-agent": make_agent_meta(
                status="active", total_updates=1, last_update="NOT-A-DATE",
                label=None, created_at="NOT-A-DATE"
            ),
        }
        with patch_lifecycle_server(server), \
             patch_agent_storage() as mock_storage:
            mock_storage.archive_agent = AsyncMock()
            from src.mcp_handlers.lifecycle.handlers import handle_archive_orphan_agents
            result = await handle_archive_orphan_agents({})
            data = _parse(result)
            assert data["archived_count"] == 0

    @pytest.mark.asyncio
    async def test_archive_unloads_monitor(self, server, monkeypatch):
        """Line 1144: archiving orphan unloads monitor from memory."""
        monkeypatch.setenv("UNITARES_ENABLE_AUTO_AGENT_ARCHIVAL", "true")
        # Tier-2 case (non-UUID, 1 update) since tier-1 no longer classifies.
        old = (datetime.now(timezone.utc) - timedelta(hours=5)).isoformat()
        agent_id = "some-non-uuid-agent"
        server.agent_metadata = {
            agent_id: make_agent_meta(
                status="active", total_updates=1, last_update=old, label=None
            ),
        }
        server.monitors = {agent_id: MagicMock()}
        with patch_lifecycle_server(server), \
             patch_agent_storage() as mock_storage:
            mock_storage.archive_agent = AsyncMock()
            from src.mcp_handlers.lifecycle.handlers import handle_archive_orphan_agents
            result = await handle_archive_orphan_agents({"dry_run": False})
            data = _parse(result)
            assert data["archived_count"] >= 1
            assert agent_id not in server.monitors

    @pytest.mark.asyncio
    async def test_archive_postgres_failure(self, server, monkeypatch):
        """Lines 1148-1149: PG failure on orphan archive is logged but continues."""
        monkeypatch.setenv("UNITARES_ENABLE_AUTO_AGENT_ARCHIVAL", "true")
        # Tier-2 case since tier-1 (UUID + 0 updates) no longer classifies.
        old = (datetime.now(timezone.utc) - timedelta(hours=5)).isoformat()
        server.agent_metadata = {
            "some-non-uuid-agent": make_agent_meta(
                status="active", total_updates=1, last_update=old, label=None
            ),
        }
        with patch_lifecycle_server(server), \
             patch_agent_storage() as mock_storage:
            mock_storage.archive_agent = AsyncMock(side_effect=RuntimeError("PG down"))
            from src.mcp_handlers.lifecycle.handlers import handle_archive_orphan_agents
            result = await handle_archive_orphan_agents({"dry_run": False})
            data = _parse(result)
            # Persist-first: PG failure means archival is skipped
            assert data["archived_count"] == 0


# ============================================================================
# handle_mark_response_complete - open discoveries (lines 1241-1253, 1270)
# ============================================================================

class TestMarkResponseCompleteEdgeCases:

    @pytest.fixture
    def server(self):
        return make_mock_server()

    @pytest.mark.asyncio
    async def test_mark_complete_with_open_discoveries(self, server):
        """Lines 1241-1253, 1270: open discoveries are surfaced in response."""
        meta = make_agent_meta(status="active")
        server.agent_metadata = {"agent-1": meta}

        # Create mock discoveries
        mock_discovery = SimpleNamespace(
            id="disc-1", summary="Bug in auth module",
            type="bug_found", severity="high",
            timestamp=datetime.now().isoformat()
        )
        mock_discovery2 = SimpleNamespace(
            id="disc-2", summary="Missing test case",
            type="insight", severity="medium",
            timestamp=datetime.now().isoformat()
        )

        mock_graph = AsyncMock()
        mock_graph.query = AsyncMock(return_value=[mock_discovery, mock_discovery2])

        with patch_lifecycle_server(server, require_registered=("agent-1", None)), \
             patch_agent_storage() as mock_storage, \
             patch("src.mcp_handlers.utils.verify_agent_ownership", return_value=True), \
             patch("src.knowledge_graph.get_knowledge_graph", new_callable=AsyncMock, return_value=mock_graph):
            mock_storage.transition_response_state = AsyncMock(return_value="active")
            from src.mcp_handlers.lifecycle.handlers import handle_mark_response_complete
            result = await handle_mark_response_complete({"agent_id": "agent-1"})
            data = _parse(result)
            assert data["success"] is True
            assert "maintenance_prompt" in data
            assert len(data["maintenance_prompt"]["open_discoveries"]) == 2


# ============================================================================
# Defaults and the serializer page cap (measured 2026-09-25: a default agent
# list built 3,974 agents, the serializer cut them to 100, and shown said 3974)
# ============================================================================

def _schema_args(**provided):
    """Arguments as the params step hands them to the handler: validated and
    dumped, so every omitted Optional field arrives as an explicit None."""
    from src.mcp_handlers.schemas.lifecycle import AgentParams

    dumped = AgentParams.model_validate({"action": "list", **provided}).model_dump()
    dumped.pop("action", None)
    dumped.pop("op", None)
    return dumped


class TestListAgentsDefaultsSurviveTheSchema:

    @pytest.fixture
    def server(self):
        return make_mock_server()

    @pytest.mark.asyncio
    async def test_lite_default_limit_applies_through_the_schema(self, server):
        recent = datetime.now(timezone.utc).isoformat()
        server.agent_metadata = {
            f"agent-{i}": make_agent_meta(label=f"Agent{i}", total_updates=i + 1, last_update=recent)
            for i in range(30)
        }
        args = _schema_args()
        assert args["limit"] is None and args["recent_days"] is None  # the trap
        with patch_lifecycle_server(server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            data = _parse(await handle_list_agents(args))
        assert len(data["agents"]) == data["shown"] == 20
        assert data["matching"] == 30
        # Following the hint must keep the call in lite mode: a bare `limit`
        # would flip it to full (coerce_list_options).
        assert "lite=true" in data["more"]
        followed = _schema_args(lite=True, limit=100)
        assert followed["lite"] is True

    @pytest.mark.asyncio
    async def test_lite_default_recency_applies_through_the_schema(self, server):
        recent = datetime.now(timezone.utc).isoformat()
        old = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
        server.agent_metadata = {
            "recent-one": make_agent_meta(label="Recent", last_update=recent, total_updates=5),
            "old-one": make_agent_meta(label="Old", last_update=old, total_updates=5),
        }
        with patch_lifecycle_server(server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            data = _parse(await handle_list_agents(_schema_args()))
        ids = [a["id"] for a in data["agents"]]
        assert "recent-one" in ids and "old-one" not in ids

    @pytest.mark.asyncio
    async def test_lite_limit_above_the_page_cap_is_capped_and_counted_honestly(self, server):
        recent = datetime.now(timezone.utc).isoformat()
        server.agent_metadata = {
            f"agent-{i}": make_agent_meta(label=f"Agent{i}", total_updates=1, last_update=recent)
            for i in range(150)
        }
        with patch_lifecycle_server(server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            data = _parse(await handle_list_agents({"lite": True, "limit": 500}))
        assert len(data["agents"]) == data["shown"] == 100
        assert all(isinstance(a, dict) for a in data["agents"])  # no "... more" marker
        assert data["matching"] == 150

    @pytest.mark.asyncio
    async def test_the_caller_survives_the_default_page(self, server):
        """A fresh caller (few updates) sorts last; with the limit now live it
        would be cut. "Always include the requesting agent" must hold."""
        recent = datetime.now(timezone.utc).isoformat()
        self_uuid = "11111111-2222-3333-4444-555555555555"
        server.agent_metadata = {
            f"agent-{i}": make_agent_meta(label=f"Agent{i}", total_updates=50 + i, last_update=recent)
            for i in range(30)
        }
        server.agent_metadata[self_uuid] = make_agent_meta(
            label="Self", total_updates=0, last_update=recent
        )
        with patch_lifecycle_server(server), \
             patch("src.mcp_handlers.context.get_context_agent_id", return_value=self_uuid):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            data = _parse(await handle_list_agents(_schema_args()))
        assert len(data["agents"]) == data["shown"] == 20
        assert data["agents"][0]["id"] == self_uuid
        assert data["agents"][0]["you"] is True

    @pytest.mark.asyncio
    async def test_capped_lite_hint_points_to_paging_not_a_smaller_limit(self, server):
        recent = datetime.now(timezone.utc).isoformat()
        server.agent_metadata = {
            f"agent-{i}": make_agent_meta(label=f"Agent{i}", total_updates=1, last_update=recent)
            for i in range(150)
        }
        with patch_lifecycle_server(server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            data = _parse(await handle_list_agents({"lite": True, "limit": 500}))
        assert "lite=false" in data["more"] and "offset" in data["more"]
        assert "limit=50" not in data["more"]

    @pytest.mark.asyncio
    async def test_full_mode_without_limit_returns_what_it_counts(self, server):
        server.agent_metadata = {
            f"a{i}": make_agent_meta(status="active", label=f"Agent{i}", total_updates=5, notes="")
            for i in range(130)
        }
        health_status = MagicMock()
        health_status.value = "healthy"
        server.health_checker = MagicMock()
        server.health_checker.get_health_status.return_value = (health_status, {})
        mock_monitor = MagicMock()
        mock_monitor.state = SimpleNamespace(
            E=0.7, I=0.3, S=0.5, V=0.0, coherence=0.8,
            lambda1=0.1, void_active=False, coherence_history=[]
        )
        mock_monitor.get_metrics.return_value = {
            "risk_score": 0.3, "current_risk": 0.3,
            "phi": 0.5, "verdict": "safe", "mean_risk": 0.3,
        }
        server.get_or_create_monitor.return_value = mock_monitor
        with patch_lifecycle_server(server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            flat = _parse(await handle_list_agents(
                {"lite": False, "grouped": False, "include_metrics": False}
            ))
            grouped = _parse(await handle_list_agents(
                {"lite": False, "grouped": True, "include_metrics": False}
            ))
        assert flat["summary"]["total"] == 130
        assert flat["summary"]["returned"] == len(flat["agents"]) == 100
        assert all(isinstance(a, dict) for a in flat["agents"])
        # Grouped: one page of 100 in total across groups (not 100 per group),
        # and every group list is intact rows, no in-band truncation marker.
        rows = [a for group in grouped["agents"].values() for a in group]
        assert grouped["summary"]["returned"] == len(rows) == 100
        assert all(isinstance(a, dict) for a in rows)

        # summary_only sends no rows, so the default page must not apply: its
        # by_health would otherwise describe 100 agents beside totals for 130.
        with patch_lifecycle_server(server):
            summary = _parse(await handle_list_agents(
                {"summary_only": True, "include_metrics": True}
            ))  # summary_only returns the summary object itself
        assert summary["total"] == 130
        assert sum(summary["by_health"].values()) == 130


@pytest.mark.asyncio
async def test_full_mode_by_health_counts_the_same_population_as_total():
    """by_health used to be counted over the returned page; with a default page
    of 100 it would sum to 100 beside a total of thousands."""
    server = make_mock_server()
    server.agent_metadata = {
        f"a{i}": make_agent_meta(status="active", label=f"Agent{i}", total_updates=5, notes="")
        for i in range(130)
    }
    health_status = MagicMock()
    health_status.value = "healthy"
    server.health_checker = MagicMock()
    server.health_checker.get_health_status.return_value = (health_status, {})
    mock_monitor = MagicMock()
    mock_monitor.state = SimpleNamespace(
        E=0.7, I=0.3, S=0.5, V=0.0, coherence=0.8,
        lambda1=0.1, void_active=False, coherence_history=[]
    )
    mock_monitor.get_metrics.return_value = {
        "risk_score": 0.3, "current_risk": 0.3, "phi": 0.5, "verdict": "safe", "mean_risk": 0.3,
    }
    server.get_or_create_monitor.return_value = mock_monitor
    with patch_lifecycle_server(server):
        from src.mcp_handlers.lifecycle.handlers import handle_list_agents
        for grouped in (True, False):
            summary = _parse(await handle_list_agents(
                {"lite": False, "grouped": grouped, "include_metrics": True}
            ))["summary"]
            assert summary["returned"] == 100
            assert sum(summary["by_health"].values()) == summary["total"] == 130
