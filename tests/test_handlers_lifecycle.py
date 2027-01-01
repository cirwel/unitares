"""
Tests for src/mcp_handlers/lifecycle.py - Agent lifecycle handler functions.

Tests list_agents (lite mode), archive_agent, delete_agent, ping_agent
with mocked mcp_server and agent_storage.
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

from tests.helpers import make_agent_meta, make_mock_server, patch_lifecycle_server, patch_agent_storage


# ============================================================================
# list_agents (lite mode)
# ============================================================================

class TestListAgentsLite:

    @pytest.fixture
    def mock_mcp_server(self):
        return make_mock_server()

    @pytest.mark.asyncio
    async def test_empty_metadata(self, mock_mcp_server):
        mock_mcp_server.agent_metadata = {}

        with patch_lifecycle_server(mock_mcp_server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({"lite": True})

            data = json.loads(result[0].text)
            assert data["agents"] == []
            assert data["total_all"] == 0

    @pytest.mark.asyncio
    async def test_lists_active_agents(self, mock_mcp_server):
        mock_mcp_server.agent_metadata = {
            "a1": make_agent_meta(label="Alpha", total_updates=10),
            "a2": make_agent_meta(label="Beta", total_updates=3),
        }

        with patch_lifecycle_server(mock_mcp_server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({"lite": True})

            data = json.loads(result[0].text)
            assert data["total_all"] == 2
            assert len(data["agents"]) == 2

    @pytest.mark.asyncio
    async def test_filters_test_agents(self, mock_mcp_server):
        mock_mcp_server.agent_metadata = {
            "real-agent": make_agent_meta(label="Real"),
            "test_agent_1": make_agent_meta(label="Test"),
        }

        with patch_lifecycle_server(mock_mcp_server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({"lite": True, "include_test_agents": False})

            data = json.loads(result[0].text)
            ids = [a["id"] for a in data["agents"]]
            assert "real-agent" in ids
            assert "test_agent_1" not in ids

    @pytest.mark.asyncio
    async def test_identity_health_buckets_test_agents_separately(self, mock_mcp_server):
        mock_mcp_server.agent_metadata = {
            "real-agent": make_agent_meta(label="Real", total_updates=10),
            # itest-labeled with zero updates: must land in "test", not "real"
            "11111111-aaaa-bbbb-cccc-000000000001": make_agent_meta(
                label="itest-plugin#deadbeef_11111111", total_updates=0
            ),
            "22222222-aaaa-bbbb-cccc-000000000002": make_agent_meta(
                label="cli-pytest-worker", total_updates=1
            ),
            # Unlabeled zero-update artifact: ghost, even though nothing test-y
            "33333333-aaaa-bbbb-cccc-000000000003": make_agent_meta(
                label=None, total_updates=0
            ),
        }

        with patch_lifecycle_server(mock_mcp_server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({"lite": True})

            data = json.loads(result[0].text)
            health = data["identity_health"]
            assert health["test"] == 2
            assert health["ghosts"] == 1
            assert health["real"] == 1  # total 4 - 1 ghost - 2 test

    @pytest.mark.asyncio
    async def test_identity_health_ghost_wins_over_test_pattern(self, mock_mcp_server):
        # Unlabeled zero-update agent whose id matches the test pattern:
        # buckets are mutually exclusive and ghost classification wins.
        mock_mcp_server.agent_metadata = {
            "test_orphan_1": make_agent_meta(label=None, total_updates=0),
        }

        with patch_lifecycle_server(mock_mcp_server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({"lite": True})

            data = json.loads(result[0].text)
            health = data["identity_health"]
            assert health["ghosts"] == 1
            assert health["test"] == 0
            assert health["real"] == 0

    @pytest.mark.asyncio
    async def test_includes_test_agents_when_requested(self, mock_mcp_server):
        mock_mcp_server.agent_metadata = {
            "real-agent": make_agent_meta(label="Real"),
            "test_agent_1": make_agent_meta(label="Test"),
        }

        with patch_lifecycle_server(mock_mcp_server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({"lite": True, "include_test_agents": True})

            data = json.loads(result[0].text)
            ids = [a["id"] for a in data["agents"]]
            assert "test_agent_1" in ids

    @pytest.mark.asyncio
    async def test_filters_archived_agents(self, mock_mcp_server):
        mock_mcp_server.agent_metadata = {
            "active-1": make_agent_meta(status="active"),
            "archived-1": make_agent_meta(status="archived"),
        }

        with patch_lifecycle_server(mock_mcp_server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({"lite": True, "status_filter": "active"})

            data = json.loads(result[0].text)
            ids = [a["id"] for a in data["agents"]]
            assert "active-1" in ids
            assert "archived-1" not in ids

    @pytest.mark.asyncio
    async def test_respects_limit(self, mock_mcp_server):
        mock_mcp_server.agent_metadata = {
            f"agent-{i}": make_agent_meta(label=f"Agent {i}", total_updates=i)
            for i in range(10)
        }

        with patch_lifecycle_server(mock_mcp_server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({"lite": True, "limit": 3})

            data = json.loads(result[0].text)
            assert data["shown"] == 3
            assert len(data["agents"]) == 3

    @pytest.mark.asyncio
    async def test_limit_none_does_not_crash(self, mock_mcp_server):
        """Regression: the MCP/Pydantic layer injects limit=None when the caller
        omits it. The 'more' hint did `int(limit)` unconditionally, crashing the
        whole list call with int(NoneType) and taking the dashboard read sweep
        dark. limit=None must list all agents without raising. Incident 2026-06-16."""
        mock_mcp_server.agent_metadata = {
            f"agent-{i}": make_agent_meta(label=f"Agent {i}", total_updates=i)
            for i in range(5)
        }

        with patch_lifecycle_server(mock_mcp_server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents(
                {"lite": True, "limit": None, "recent_days": 0, "status_filter": "all"}
            )

            data = json.loads(result[0].text)
            assert len(data["agents"]) == 5
            assert data["shown"] == 5
            assert "more" not in data  # no limit => no truncation hint

    @pytest.mark.asyncio
    async def test_filters_stale_agents_by_recency(self, mock_mcp_server):
        recent = datetime.now(timezone.utc).isoformat()
        old = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()

        mock_mcp_server.agent_metadata = {
            "recent-agent": make_agent_meta(last_update=recent),
            "old-agent": make_agent_meta(last_update=old),
        }

        with patch_lifecycle_server(mock_mcp_server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({"lite": True, "recent_days": 7})

            data = json.loads(result[0].text)
            ids = [a["id"] for a in data["agents"]]
            assert "recent-agent" in ids
            assert "old-agent" not in ids

    @pytest.mark.asyncio
    async def test_event_driven_flag_set_for_watcher(self, mock_mcp_server):
        # The dashboard's "Inactive" badge in agents.js gates on this flag —
        # without it Watcher gets badged Inactive between hook firings.
        mock_mcp_server.agent_metadata = {
            "uuid-watcher": make_agent_meta(label="watcher"),
            "uuid-vigil": make_agent_meta(label="vigil"),
            "uuid-anon": make_agent_meta(label="not-a-resident"),
        }

        with patch_lifecycle_server(mock_mcp_server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({"lite": True})

            data = json.loads(result[0].text)
            by_id = {a["id"]: a for a in data["agents"]}
            assert by_id["uuid-watcher"]["event_driven"] is True
            assert by_id["uuid-vigil"]["event_driven"] is False
            assert by_id["uuid-anon"]["event_driven"] is False


# ============================================================================
# archive_agent
# ============================================================================

class TestArchiveAgent:

    @pytest.fixture(autouse=True)
    def _as_operator(self):
        """These calls target another agent, so the caller holds the operator token."""
        with operator_caller():
            yield


    @pytest.fixture
    def mock_mcp_server(self):
        return make_mock_server()

    @pytest.mark.asyncio
    async def test_archive_success(self, mock_mcp_server):
        meta = make_agent_meta(status="active")
        mock_mcp_server.agent_metadata = {"aaaaaaaa-0000-4000-8000-000000000001": meta}

        with patch_lifecycle_server(mock_mcp_server, require_registered=("aaaaaaaa-0000-4000-8000-000000000001", None)), \
             patch_agent_storage() as mock_storage, \
             patch("src.mcp_handlers.utils.verify_agent_ownership", return_value=True):

            mock_storage.archive_agent = AsyncMock()

            from src.mcp_handlers.lifecycle.handlers import handle_archive_agent
            result = await handle_archive_agent({"agent_id": "aaaaaaaa-0000-4000-8000-000000000001"})

            data = json.loads(result[0].text)
            assert data["success"] is True
            mock_storage.archive_agent.assert_awaited_once()
            assert data["lifecycle_status"] == "archived"

    @pytest.mark.asyncio
    async def test_archive_already_archived(self, mock_mcp_server):
        meta = make_agent_meta(status="archived")
        mock_mcp_server.agent_metadata = {"aaaaaaaa-0000-4000-8000-000000000001": meta}

        with patch_lifecycle_server(mock_mcp_server, require_registered=("aaaaaaaa-0000-4000-8000-000000000001", None)):

            from src.mcp_handlers.lifecycle.handlers import handle_archive_agent
            result = await handle_archive_agent({"agent_id": "aaaaaaaa-0000-4000-8000-000000000001"})

            text = result[0].text
            assert "already archived" in text.lower()

    @pytest.mark.asyncio
    async def test_archive_not_found(self, mock_mcp_server):
        mock_mcp_server.agent_metadata = {}

        with patch_lifecycle_server(mock_mcp_server, require_registered=("aaaaaaaa-0000-4000-8000-000000000001", None)):

            from src.mcp_handlers.lifecycle.handlers import handle_archive_agent
            result = await handle_archive_agent({"agent_id": "aaaaaaaa-0000-4000-8000-000000000001"})

            text = result[0].text
            assert "not found" in text.lower() or "error" in text.lower()

    @pytest.mark.asyncio
    async def test_archive_operator_token_may_target_another_agent(self, mock_mcp_server):
        """An operator token (the dashboard, the Lumen doctor) may archive another agent."""
        meta = make_agent_meta(status="active")
        mock_mcp_server.agent_metadata = {"aaaaaaaa-0000-4000-8000-000000000001": meta}

        with patch_lifecycle_server(mock_mcp_server, require_registered=("aaaaaaaa-0000-4000-8000-000000000001", None)):

            from src.mcp_handlers.lifecycle.handlers import handle_archive_agent
            result = await handle_archive_agent({"agent_id": "aaaaaaaa-0000-4000-8000-000000000001"})

            text = result[0].text
            assert "archived successfully" in text.lower()


# ============================================================================
# delete_agent
# ============================================================================

class TestDeleteAgent:

    @pytest.fixture(autouse=True)
    def _as_operator(self):
        """These calls target another agent, so the caller holds the operator token."""
        with operator_caller():
            yield


    @pytest.fixture
    def mock_mcp_server(self):
        server = MagicMock()
        server.agent_metadata = {}
        server.monitors = {}
        server.load_metadata = MagicMock()
        server.load_metadata_async = AsyncMock()
        server.project_root = str(project_root)
        return server

    @pytest.mark.asyncio
    async def test_delete_requires_confirm(self, mock_mcp_server):
        with patch_lifecycle_server(mock_mcp_server, require_registered=("aaaaaaaa-0000-4000-8000-000000000001", None)):

            from src.mcp_handlers.lifecycle.handlers import handle_delete_agent
            result = await handle_delete_agent({"agent_id": "aaaaaaaa-0000-4000-8000-000000000001", "confirm": False})

            text = result[0].text
            assert "confirm" in text.lower()

    @pytest.mark.asyncio
    async def test_delete_pioneer_blocked(self, mock_mcp_server):
        meta = make_agent_meta(status="active", tags=["pioneer"])
        mock_mcp_server.agent_metadata = {"aaaaaaaa-0000-4000-8000-000000000001": meta}

        with patch_lifecycle_server(mock_mcp_server, require_registered=("aaaaaaaa-0000-4000-8000-000000000001", None)):

            from src.mcp_handlers.lifecycle.handlers import handle_delete_agent
            result = await handle_delete_agent({"agent_id": "aaaaaaaa-0000-4000-8000-000000000001", "confirm": True})

            text = result[0].text
            assert "pioneer" in text.lower() or "cannot delete" in text.lower()

    @pytest.mark.asyncio
    async def test_delete_success(self, mock_mcp_server):
        meta = make_agent_meta(status="active", tags=[])
        mock_mcp_server.agent_metadata = {"aaaaaaaa-0000-4000-8000-000000000001": meta}

        with patch_lifecycle_server(mock_mcp_server, require_registered=("aaaaaaaa-0000-4000-8000-000000000001", None)), \
             patch_agent_storage() as mock_storage, \
             patch("src.mcp_handlers.utils.verify_agent_ownership", return_value=True):

            mock_storage.delete_agent = AsyncMock()

            from src.mcp_handlers.lifecycle.handlers import handle_delete_agent
            result = await handle_delete_agent({
                "agent_id": "aaaaaaaa-0000-4000-8000-000000000001", "confirm": True, "backup_first": False,
            })

            data = json.loads(result[0].text)
            assert data["success"] is True
            mock_storage.delete_agent.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_delete_not_found(self, mock_mcp_server):
        mock_mcp_server.agent_metadata = {}

        with patch_lifecycle_server(mock_mcp_server, require_registered=("aaaaaaaa-0000-4000-8000-000000000001", None)):

            from src.mcp_handlers.lifecycle.handlers import handle_delete_agent
            result = await handle_delete_agent({"agent_id": "aaaaaaaa-0000-4000-8000-000000000001", "confirm": True})

            text = result[0].text
            assert "not found" in text.lower() or "error" in text.lower()


# ============================================================================
# mark_response_complete
# ============================================================================

class TestMarkResponseComplete:

    @pytest.fixture
    def mock_mcp_server(self):
        server = MagicMock()
        server.agent_metadata = {}
        server.monitors = {}
        server.load_metadata = MagicMock()
        server.load_metadata_async = AsyncMock()
        return server

    @pytest.mark.asyncio
    async def test_missing_metadata_does_not_commit_completion(self, mock_mcp_server):
        from src.mcp_handlers.lifecycle.operations import handle_mark_response_complete

        with patch_lifecycle_server(mock_mcp_server, require_registered=("agent-1", None)), \
             patch_agent_storage() as storage, \
             patch("src.mcp_handlers.utils.verify_agent_ownership", return_value=True):
            result = await handle_mark_response_complete({"agent_id": "agent-1"})
            assert json.loads(result[0].text)["success"] is False
            storage.transition_response_state.assert_not_called()

    @pytest.mark.asyncio
    async def test_mark_complete_success(self, mock_mcp_server):
        meta = make_agent_meta(_registry_version=1, status="active")
        mock_mcp_server.agent_metadata = {"agent-1": meta}

        with patch_lifecycle_server(mock_mcp_server, require_registered=("agent-1", None)), \
             patch("src.agent_metadata_persistence.agent_metadata", mock_mcp_server.agent_metadata), \
             patch_agent_storage() as mock_storage, \
             patch("src.mcp_handlers.utils.verify_agent_ownership", return_value=True), \
             patch("src.knowledge_graph.get_knowledge_graph", new_callable=AsyncMock, side_effect=Exception("no graph")):

            mock_storage.transition_response_state = AsyncMock(return_value="active")

            from src.mcp_handlers.lifecycle.handlers import handle_mark_response_complete
            result = await handle_mark_response_complete({"agent_id": "agent-1"})

            data = json.loads(result[0].text)
            assert data["success"] is True
            assert data["status"] == "waiting_input"
            assert "agent(action='resume')" in data["next_action"]
            assert mock_storage.transition_response_state.await_args.kwargs["transition"] == "complete"

    @pytest.mark.asyncio
    async def test_mark_complete_with_summary(self, mock_mcp_server):
        meta = make_agent_meta(_registry_version=1, status="active")
        mock_mcp_server.agent_metadata = {"agent-1": meta}

        with patch_lifecycle_server(mock_mcp_server, require_registered=("agent-1", None)), \
             patch("src.agent_metadata_persistence.agent_metadata", mock_mcp_server.agent_metadata), \
             patch_agent_storage() as mock_storage, \
             patch("src.mcp_handlers.utils.verify_agent_ownership", return_value=True), \
             patch("src.knowledge_graph.get_knowledge_graph", new_callable=AsyncMock, side_effect=Exception("no graph")):

            mock_storage.transition_response_state = AsyncMock(return_value="active")

            from src.mcp_handlers.lifecycle.handlers import handle_mark_response_complete
            result = await handle_mark_response_complete({"agent_id": "agent-1", "summary": "Finished refactoring"})

            data = json.loads(result[0].text)
            assert data["success"] is True
            # lifecycle event should have been called with summary
            assert mock_storage.transition_response_state.await_args.kwargs["lifecycle_event"]["reason"] == "Finished refactoring"

    @pytest.mark.asyncio
    async def test_mark_complete_requires_registration(self, mock_mcp_server):
        from mcp.types import TextContent
        error = TextContent(type="text", text='{"error": "not registered"}')

        with patch_lifecycle_server(mock_mcp_server, require_registered=(None, error)):

            from src.mcp_handlers.lifecycle.handlers import handle_mark_response_complete
            result = await handle_mark_response_complete({})

            assert "not registered" in result[0].text

    @pytest.mark.asyncio
    async def test_mark_complete_ownership_denied(self, mock_mcp_server):
        meta = make_agent_meta(status="active")
        mock_mcp_server.agent_metadata = {"agent-1": meta}

        with patch_lifecycle_server(mock_mcp_server, require_registered=("agent-1", None)), \
             patch("src.mcp_handlers.utils.verify_agent_ownership", return_value=False):

            from src.mcp_handlers.lifecycle.handlers import handle_mark_response_complete
            result = await handle_mark_response_complete({"agent_id": "agent-1"})

            text = result[0].text
            assert "auth" in text.lower()


# ============================================================================
# ping_agent
# ============================================================================

class TestPingAgent:

    @pytest.fixture
    def mock_mcp_server(self):
        server = MagicMock()
        server.agent_metadata = {}
        server.monitors = {}
        server.load_metadata_async = AsyncMock()
        server.get_or_create_monitor = MagicMock()
        return server

    @pytest.mark.asyncio
    async def test_ping_alive_agent(self, mock_mcp_server):
        recent = datetime.now(timezone.utc).isoformat()
        meta = make_agent_meta(status="active", last_update=recent)
        meta.created_at = recent
        mock_mcp_server.agent_metadata = {"agent-1": meta}

        mock_monitor = MagicMock()
        mock_monitor.get_metrics.return_value = {"E": 0.7}
        mock_mcp_server.get_or_create_monitor.return_value = mock_monitor

        with patch_lifecycle_server(mock_mcp_server):
            from src.mcp_handlers.lifecycle.handlers import handle_ping_agent
            result = await handle_ping_agent({"agent_id": "agent-1"})

            data = json.loads(result[0].text)
            assert data["responsive"] is True
            assert data["status"] == "alive"
            assert data["agent_id"] == "agent-1"

    @pytest.mark.asyncio
    async def test_ping_stuck_agent(self, mock_mcp_server):
        old = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        meta = make_agent_meta(status="active", last_update=old)
        meta.created_at = old
        mock_mcp_server.agent_metadata = {"agent-1": meta}

        mock_monitor = MagicMock()
        mock_monitor.get_metrics.return_value = {"E": 0.7}
        mock_mcp_server.get_or_create_monitor.return_value = mock_monitor

        with patch_lifecycle_server(mock_mcp_server):
            from src.mcp_handlers.lifecycle.handlers import handle_ping_agent
            result = await handle_ping_agent({"agent_id": "agent-1"})

            data = json.loads(result[0].text)
            assert data["responsive"] is True
            assert data["status"] == "stuck"  # >30 min old

    @pytest.mark.asyncio
    async def test_ping_not_found(self, mock_mcp_server):
        mock_mcp_server.agent_metadata = {}

        with patch_lifecycle_server(mock_mcp_server):
            from src.mcp_handlers.lifecycle.handlers import handle_ping_agent
            result = await handle_ping_agent({"agent_id": "nonexistent"})

            text = result[0].text
            assert "not found" in text.lower()

    @pytest.mark.asyncio
    async def test_ping_unresponsive_agent(self, mock_mcp_server):
        recent = datetime.now(timezone.utc).isoformat()
        meta = make_agent_meta(status="active", last_update=recent)
        meta.created_at = recent
        mock_mcp_server.agent_metadata = {"agent-1": meta}

        mock_monitor = MagicMock()
        mock_monitor.get_metrics.side_effect = RuntimeError("cannot get metrics")
        mock_mcp_server.get_or_create_monitor.return_value = mock_monitor

        with patch_lifecycle_server(mock_mcp_server):
            from src.mcp_handlers.lifecycle.handlers import handle_ping_agent
            result = await handle_ping_agent({"agent_id": "agent-1"})

            data = json.loads(result[0].text)
            assert data["responsive"] is False
            assert data["status"] == "unresponsive"

    @pytest.mark.asyncio
    async def test_ping_no_agent_id(self, mock_mcp_server):
        with patch_lifecycle_server(mock_mcp_server), \
             patch("src.mcp_handlers.identity.shared.get_bound_agent_id", return_value=None):
            from src.mcp_handlers.lifecycle.handlers import handle_ping_agent
            result = await handle_ping_agent({})

            text = result[0].text
            assert "agent_id" in text.lower()


# ============================================================================
# archive_old_test_agents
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
    def mock_mcp_server(self):
        server = MagicMock()
        server.agent_metadata = {}
        server.monitors = {}
        server.load_metadata = MagicMock()
        server.load_metadata_async = AsyncMock()
        return server

    @pytest.mark.asyncio
    async def test_archive_test_agents_dry_run(self, mock_mcp_server):
        # Use naive datetimes (no timezone) - handler strips timezone before comparing
        from datetime import datetime as dt
        recent = dt.now().isoformat()
        old = (dt.now() - timedelta(hours=12)).isoformat()

        mock_mcp_server.agent_metadata = {
            "test_agent_1": make_agent_meta(status="active", last_update=old, total_updates=5),
            "real_agent": make_agent_meta(status="active", last_update=recent, total_updates=10),
        }

        with patch_lifecycle_server(mock_mcp_server), \
             patch("src.mcp_handlers.lifecycle.handlers.agent_storage") as mock_storage:
            mock_storage.archive_agent = AsyncMock()

            from src.mcp_handlers.lifecycle.handlers import handle_archive_old_test_agents
            result = await handle_archive_old_test_agents({"dry_run": True})

            data = json.loads(result[0].text)
            assert data["dry_run"] is True
            # test_agent_1 should be found (12h old > 6h default)
            assert data["archived_count"] == 0
            assert data["would_archive_count"] >= 1
            # But dry_run means nothing was actually archived
            mock_storage.archive_agent.assert_not_called()

    @pytest.mark.asyncio
    async def test_archive_low_update_test_agents(self, mock_mcp_server):
        recent = datetime.now(timezone.utc).isoformat()
        mock_mcp_server.agent_metadata = {
            "test_ping_1": make_agent_meta(status="active", last_update=recent, total_updates=1),
        }

        with patch_lifecycle_server(mock_mcp_server), \
             patch("src.mcp_handlers.lifecycle.handlers.agent_storage") as mock_storage:
            mock_storage.archive_agent = AsyncMock()

            from src.mcp_handlers.lifecycle.handlers import handle_archive_old_test_agents
            result = await handle_archive_old_test_agents({})

            data = json.loads(result[0].text)
            # Low-update test agent (<=2 updates) should be reported, not archived.
            assert data["archived_count"] == 0
            assert data["would_archive_count"] >= 1
            would_archive_ids = [a["id"] for a in data["would_archive_agents"]]
            assert "test_ping_1" in would_archive_ids
            mock_storage.archive_agent.assert_not_called()

    @pytest.mark.asyncio
    async def test_archive_matches_on_label_not_just_agent_id(self, mock_mcp_server):
        """
        Test agents from tests/test_unitares_cli_script.py have auto-generated
        agent_ids like "Claude_20260414" but labels like "cli-pytest-...".
        Operator flagged 2026-04-14 that these accumulate because the filter
        was agent_id-only. Filter must match label/display_name too.
        """
        recent = datetime.now(timezone.utc).isoformat()
        mock_mcp_server.agent_metadata = {
            # pytest-label agent — should archive
            "Claude_20260414_a": make_agent_meta(
                status="active", label="cli-pytest-1776222514065-984b2ebb",
                last_update=recent, total_updates=1,
            ),
            # test- label — should archive
            "Claude_20260414_b": make_agent_meta(
                status="active", label="test-probe-resume-fixture",
                last_update=recent, total_updates=2,
            ),
            # itest-plugin label from plugin integration suite — should archive
            # (see unitares-governance-plugin tests/test_onboard_slot_isolation.py;
            # operator flagged 2026-04-17 that these accumulate pair-wise per run)
            "Claude_Code_20260417_d": make_agent_meta(
                status="active", label="itest-plugin#cbbc29d1_edd06485",
                last_update=recent, total_updates=1,
            ),
            # dogfood / genuine work — must NOT archive
            "Claude_20260414_c": make_agent_meta(
                status="active", label="dogfood-kg-contributor",
                last_update=recent, total_updates=1,
            ),
            # production without a label — must NOT archive
            "Claude_Opus_20260414": make_agent_meta(
                status="active", label=None, last_update=recent, total_updates=1,
            ),
        }

        with patch_lifecycle_server(mock_mcp_server), \
             patch("src.mcp_handlers.lifecycle.handlers.agent_storage") as mock_storage:
            mock_storage.archive_agent = AsyncMock()

            from src.mcp_handlers.lifecycle.handlers import handle_archive_old_test_agents
            result = await handle_archive_old_test_agents({})
            data = json.loads(result[0].text)

        assert data["archived_count"] == 0
        would_archive_ids = {a["id"] for a in data["would_archive_agents"]}
        assert would_archive_ids == {
            "Claude_20260414_a", "Claude_20260414_b", "Claude_Code_20260417_d",
        }, (
            f"expected label-based matches only, got {would_archive_ids}"
        )
        assert "Claude_20260414_c" not in would_archive_ids, "dogfood label must not match"
        assert "Claude_Opus_20260414" not in would_archive_ids, "no-label production must not match"
        mock_storage.archive_agent.assert_not_called()

    @pytest.mark.asyncio
    async def test_archive_skips_already_archived(self, mock_mcp_server):
        mock_mcp_server.agent_metadata = {
            "test_archived": make_agent_meta(status="archived", total_updates=1),
        }

        with patch_lifecycle_server(mock_mcp_server), \
             patch("src.mcp_handlers.lifecycle.handlers.agent_storage") as mock_storage:
            mock_storage.archive_agent = AsyncMock()

            from src.mcp_handlers.lifecycle.handlers import handle_archive_old_test_agents
            result = await handle_archive_old_test_agents({})

            data = json.loads(result[0].text)
            assert data["archived_count"] == 0

    @pytest.mark.asyncio
    async def test_archive_skips_non_test_agents(self, mock_mcp_server):
        old = (datetime.now(timezone.utc) - timedelta(hours=12)).isoformat()
        mock_mcp_server.agent_metadata = {
            "production-agent": make_agent_meta(status="active", last_update=old, total_updates=5),
        }

        with patch_lifecycle_server(mock_mcp_server), \
             patch("src.mcp_handlers.lifecycle.handlers.agent_storage") as mock_storage:
            mock_storage.archive_agent = AsyncMock()

            from src.mcp_handlers.lifecycle.handlers import handle_archive_old_test_agents
            result = await handle_archive_old_test_agents({})

            data = json.loads(result[0].text)
            assert data["archived_count"] == 0  # Not a test agent

    @pytest.mark.asyncio
    async def test_archive_include_all_flag(self, mock_mcp_server):
        old = (datetime.now(timezone.utc) - timedelta(days=5)).isoformat()
        mock_mcp_server.agent_metadata = {
            "production-agent": make_agent_meta(status="active", last_update=old, total_updates=5),
        }

        with patch_lifecycle_server(mock_mcp_server), \
             patch("src.mcp_handlers.lifecycle.handlers.agent_storage") as mock_storage:
            mock_storage.archive_agent = AsyncMock()

            from src.mcp_handlers.lifecycle.handlers import handle_archive_old_test_agents
            result = await handle_archive_old_test_agents({"include_all": True})

            data = json.loads(result[0].text)
            assert data["include_all"] is True
            # 5 days old > 3 day default for include_all
            assert data["archived_count"] == 0
            assert data["would_archive_count"] >= 1
            mock_storage.archive_agent.assert_not_called()


# ============================================================================
# list_agents participation split (summary surface — count consumers)
# ============================================================================

class TestListAgentsParticipation:

    @pytest.fixture
    def mock_mcp_server(self):
        return make_mock_server()

    @pytest.mark.asyncio
    async def test_summary_splits_participated_vs_never(self, mock_mcp_server):
        # 2 agents have state observations, 2 have no measured rows.
        mock_mcp_server.agent_metadata = {
            "p1": make_agent_meta(label="Worker1", total_updates=5),
            "p2": make_agent_meta(label="Worker2", total_updates=1),
            "n1": make_agent_meta(label="Never1", total_updates=0),
            "n2": make_agent_meta(label="Never2", total_updates=0),
        }

        with patch_lifecycle_server(mock_mcp_server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({"summary_only": True})

            data = json.loads(result[0].text)
            assert data["participated"] == 2
            assert data["never_participated"] == 2
            assert data["observed"] == 2
            assert data["unobserved"] == 2
            # total accounts for both buckets — never-participated are not hidden
            assert data["total"] == data["participated"] + data["never_participated"]

    @pytest.mark.asyncio
    async def test_summary_all_participated(self, mock_mcp_server):
        mock_mcp_server.agent_metadata = {
            "p1": make_agent_meta(label="Worker1", total_updates=4),
            "p2": make_agent_meta(label="Worker2", total_updates=9),
        }

        with patch_lifecycle_server(mock_mcp_server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({"summary_only": True})

            data = json.loads(result[0].text)
            assert data["participated"] == 2
            assert data["never_participated"] == 0

    @pytest.mark.asyncio
    async def test_participated_agents_not_starved_by_ghost_onboards(self, mock_mcp_server):
        """Regression: a flood of never-checked-in ghost onboards must not push
        genuinely-participated agents out of the paginated `limit` window.

        Never-checked-in agents carry last_update == created (onboard time), so
        on a pure-recency sort a burst of freshly-onboarded sessions outranks
        older real participants. With a small `limit`, that left only the
        always-on residents visible. The full-path sort must order participated
        agents (total_updates >= 1) ahead of ghosts so the window fills with
        real work first.
        """
        now = datetime.now(timezone.utc)
        older = (now - timedelta(hours=6)).isoformat()
        # Two real participants that last checked in 6h ago.
        meta = {
            "real1": make_agent_meta(label="Real1", total_updates=12, last_update=older),
            "real2": make_agent_meta(label="Real2", total_updates=8, last_update=older),
        }
        # A flood of ghosts onboarded "just now" — last_update == created == now.
        fresh = now.isoformat()
        for i in range(10):
            meta[f"ghost{i}"] = make_agent_meta(
                label=f"claude-thread-{i}", total_updates=0,
                last_update=fresh, created_at=fresh,
            )
        mock_mcp_server.agent_metadata = meta

        with patch_lifecycle_server(mock_mcp_server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            # Full path (include_metrics) with a limit smaller than the ghost flood.
            result = await handle_list_agents({
                "include_metrics": True, "grouped": True,
                "status_filter": "all", "limit": 3,
            })

            data = json.loads(result[0].text)
            returned = [a for bucket in data["agents"].values() for a in bucket]
            returned_labels = {a["label"] for a in returned}
            # Both real participants survive the limit despite the ghost flood.
            assert "Real1" in returned_labels
            assert "Real2" in returned_labels
            # Counts stay truthful — ghosts are not dropped, just ordered last.
            assert data["summary"]["participated"] == 2
            assert data["summary"]["never_participated"] == 10


class TestListAgentsPresence:

    @pytest.fixture
    def mock_mcp_server(self):
        return make_mock_server()

    @pytest.mark.asyncio
    async def test_list_separates_registry_lifecycle_from_runtime_presence(
        self, mock_mcp_server
    ):
        mock_mcp_server.agent_metadata = {
            "live-1": make_agent_meta(
                label="Live", status="active", total_updates=5
            ),
            "unknown-1": make_agent_meta(
                label="Unknown", status="active", total_updates=42
            ),
        }
        profiles = {
            "live-1": {
                "status": "live",
                "signals": ["process_binding"],
                "binding_last_seen": "2026-08-10T20:00:00+00:00",
                "lease_expires_at": None,
            },
            "unknown-1": {
                "status": "unknown",
                "signals": [],
                "binding_last_seen": None,
                "lease_expires_at": None,
            },
        }

        with patch_lifecycle_server(mock_mcp_server), patch(
            "src.mcp_handlers.lifecycle.query._load_presence_profiles",
            new=AsyncMock(return_value=profiles),
        ):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({
                "include_metrics": False,
                "grouped": False,
                "status_filter": "all",
            })

        data = json.loads(result[0].text)
        by_label = {agent["label"]: agent for agent in data["agents"]}
        assert by_label["Live"]["lifecycle_status"] == "active"
        assert by_label["Live"]["presence"]["status"] == "live"
        assert by_label["Unknown"]["lifecycle_status"] == "active"
        assert by_label["Unknown"]["presence"]["status"] == "unknown"
        assert by_label["Unknown"]["observation_count"] == 42
        assert data["summary"]["by_presence"] == {
            "live": 1,
            "unknown": 1,
            "unavailable": 0,
        }

    @pytest.mark.asyncio
    async def test_presence_loader_batches_bindings_and_leases(self):
        from src.mcp_handlers.lifecycle.query import _load_presence_profiles

        seen = datetime(2026, 8, 10, 20, 0, tzinfo=timezone.utc)
        expires = datetime(2026, 8, 10, 20, 15, tzinfo=timezone.utc)
        conn = MagicMock()
        conn.fetch = AsyncMock(return_value=[
            {
                "agent_id": "agent-1",
                "binding_last_seen": seen,
                "lease_expires_at": None,
                "has_agent_lease": False,
                "has_resident_lease": False,
            },
            {
                "agent_id": "agent-2",
                "binding_last_seen": None,
                "lease_expires_at": expires,
                "has_agent_lease": False,
                "has_resident_lease": True,
            },
            {
                "agent_id": "agent-3",
                "binding_last_seen": None,
                "lease_expires_at": None,
                "has_agent_lease": False,
                "has_resident_lease": False,
            },
        ])

        class Acquire:
            async def __aenter__(self):
                return conn

            async def __aexit__(self, *_args):
                return False

        db = MagicMock()
        db.acquire.return_value = Acquire()
        with patch("src.db.get_db", return_value=db):
            profiles = await _load_presence_profiles(
                ["agent-1", "agent-2", "agent-3", "agent-1"]
            )

        assert profiles["agent-1"] == {
            "status": "live",
            "signals": ["process_binding"],
            "binding_last_seen": seen.isoformat(),
            "lease_expires_at": None,
        }
        assert profiles["agent-2"]["signals"] == ["resident_lease"]
        assert profiles["agent-2"]["lease_expires_at"] == expires.isoformat()
        assert profiles["agent-3"]["status"] == "unknown"
        assert conn.fetch.await_args.args[1] == ["agent-1", "agent-2", "agent-3"]
        assert "agent_process_bindings" in conn.fetch.await_args.args[0]
        assert "surface_leases" in conn.fetch.await_args.args[0]


# ============================================================================
# list_agents — no per-agent DB hydration (timeout fix)
# ============================================================================

class TestListAgentsNoHydration:
    """The full list path must not hydrate a monitor per agent.

    Hydrating every un-loaded monitor turned the include_metrics list into N
    synchronous DB round-trips (anyio/asyncpg amplification), blowing the 15s
    timeout on a large fleet. Non-resident agents may use one batch read of the
    latest durable states, but must never create/hydrate monitors individually.
    """

    @pytest.fixture
    def mock_mcp_server(self):
        return make_mock_server()

    @pytest.mark.asyncio
    async def test_uses_cached_health_without_loading_monitors(self, mock_mcp_server):
        # An agent that is NOT resident (monitors is empty) but has cached health.
        mock_mcp_server.monitors = {}
        mock_mcp_server.agent_metadata = {
            "crit-1": make_agent_meta(label="Critical1", total_updates=5, health_status="critical"),
            "well-1": make_agent_meta(label="Healthy1", total_updates=5, health_status="healthy"),
        }

        with patch_lifecycle_server(mock_mcp_server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({
                "include_metrics": True, "grouped": True, "status_filter": "all",
            })

            data = json.loads(result[0].text)
            by_label = {
                a["label"]: a
                for bucket in data["agents"].values() for a in bucket
            }
            # Cached health is surfaced verbatim, metrics are None (not hydrated).
            assert by_label["Critical1"]["health_status"] == "critical"
            assert by_label["Critical1"]["metrics"] is None
            assert by_label["Healthy1"]["health_status"] == "healthy"
            # by_health rollup still reflects the cached criticals.
            assert data["summary"]["by_health"]["critical"] == 1
            # The hot path: NO monitor was created/hydrated for any agent.
            mock_mcp_server.get_or_create_monitor.assert_not_called()

    @pytest.mark.asyncio
    async def test_batch_persisted_state_fills_unloaded_monitor_metrics(
        self, mock_mcp_server
    ):
        from src.db.base import AgentStateRecord

        recorded_at = datetime.now(timezone.utc) - timedelta(hours=2)
        mock_mcp_server.monitors = {}
        mock_mcp_server.agent_metadata = {
            "agent-1": make_agent_meta(
                label="Persisted",
                total_updates=42,
                health_status=None,
                trust_tier="emerging",
            ),
        }
        state = AgentStateRecord(
            state_id=1,
            identity_id=10,
            agent_id="agent-1",
            recorded_at=recorded_at,
            energy=0.70,
            integrity=0.74,
            entropy=0.28,
            void=-0.04,
            coherence=0.48,
            regime="EXPLORATION",
            epistemic_class="substrate_interpretation",
            state_json={
                "E": 0.70,
                "risk_score": 0.0,
                "phi": 0.2,
                "verdict": "safe",
                "health_status": "healthy",
            },
        )
        mock_db = MagicMock()
        mock_db.get_all_latest_agent_states = AsyncMock(return_value=[state])

        with patch_lifecycle_server(mock_mcp_server), \
             patch("src.db.get_db", return_value=mock_db):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({
                "include_metrics": True,
                "grouped": True,
                "status_filter": "all",
            })

        data = json.loads(result[0].text)
        agent = [a for bucket in data["agents"].values() for a in bucket][0]
        assert agent["health_status"] == "healthy"
        assert agent["metrics"]["E"] == pytest.approx(0.70)
        assert agent["metrics"]["I"] == pytest.approx(0.74)
        assert agent["metrics"]["S"] == pytest.approx(0.28)
        assert agent["metrics"]["V"] == pytest.approx(-0.04)
        assert agent["metrics"]["risk_score"] == pytest.approx(0.0)
        assert agent["metrics"]["risk_score_source"] == "resolved"
        assert agent["metrics"]["verdict_resolution_source"] == "resolved"
        assert agent["metrics"]["current_risk"] is None
        assert agent["metrics"]["coherence_source"] == "legacy_tanh_v"
        assert agent["metrics"]["coherence_role"] == "ode_control_feedback"
        assert agent["metrics"]["coherence_health_evidence"] is False
        assert agent["metrics"]["source"] == "persisted_state"
        assert agent["metrics"]["recorded_at"] == recorded_at.isoformat()
        assert agent["metrics"]["rolling_metrics_available"] is False
        mock_db.get_all_latest_agent_states.assert_awaited_once()
        mock_mcp_server.get_or_create_monitor.assert_not_called()

    @pytest.mark.asyncio
    async def test_batch_persisted_state_replaces_legacy_phi_only_monitor(
        self, mock_mcp_server
    ):
        """A restored monitor must not outrank the durable decision row."""
        from src.db.base import AgentStateRecord

        monitor = MagicMock()
        monitor.state = SimpleNamespace(
            E=0.70, I=0.74, S=0.28, V=-0.04, coherence=0.48,
            lambda1=0.1, void_active=False,
        )
        monitor.get_metrics.return_value = {
            "risk_score": 0.91,
            "risk_score_source": "phi_history",
            "current_risk": 0.91,
            "mean_risk": 0.88,
            "phi_risk_current": 0.91,
            "verdict": "caution",
        }
        mock_mcp_server.monitors = {"agent-1": monitor}
        mock_mcp_server.agent_metadata = {
            "agent-1": make_agent_meta(label="Legacy", total_updates=42),
        }
        state = AgentStateRecord(
            state_id=1, identity_id=10, agent_id="agent-1",
            recorded_at=datetime.now(timezone.utc),
            energy=0.70, integrity=0.74, entropy=0.28, void=-0.04,
            coherence=0.48, regime="EXPLORATION",
            epistemic_class="agent_report",
            state_json={
                "risk_score": 0.0,
                "risk_score_source": "resolved",
                "verdict": "safe",
                "health_status": "healthy",
            },
        )
        mock_db = MagicMock()
        mock_db.get_all_latest_agent_states = AsyncMock(return_value=[state])

        with patch_lifecycle_server(mock_mcp_server), \
             patch("src.db.get_db", return_value=mock_db):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({
                "include_metrics": True,
                "grouped": True,
                "status_filter": "all",
            })

        data = json.loads(result[0].text)
        agent = [a for bucket in data["agents"].values() for a in bucket][0]
        assert agent["metrics"]["risk_score"] == pytest.approx(0.0)
        assert agent["metrics"]["risk_score_source"] == "resolved"
        assert agent["metrics"]["verdict_resolution_source"] == "resolved"
        assert agent["metrics"]["verdict"] == "safe"
        assert agent["metrics"]["source"] == "persisted_state"

    @pytest.mark.asyncio
    async def test_missing_cached_health_falls_back_to_unknown(self, mock_mcp_server):
        mock_mcp_server.monitors = {}
        meta = make_agent_meta(label="NoHealth", total_updates=1)
        meta.health_status = None  # nothing cached yet
        mock_mcp_server.agent_metadata = {"a-1": meta}

        with patch_lifecycle_server(mock_mcp_server):
            from src.mcp_handlers.lifecycle.handlers import handle_list_agents
            result = await handle_list_agents({
                "include_metrics": True, "grouped": True, "status_filter": "all",
            })
            data = json.loads(result[0].text)
            agent = [a for bucket in data["agents"].values() for a in bucket][0]
            assert agent["health_status"] == "unknown"
            mock_mcp_server.get_or_create_monitor.assert_not_called()
