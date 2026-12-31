"""
Tests for src/mcp_handlers/observability.py

Covers:
- handle_observe_agent: Observe a specific agent's governance state
- handle_compare_agents: Compare governance patterns across agents
- handle_compare_me_to_similar: Compare self to similar agents
- handle_detect_anomalies: Detect anomalous agent behavior
- handle_aggregate_metrics: Fleet-level health overview

Each handler is tested for:
- Happy path
- Missing/invalid required arguments
- Error paths (agent not found, etc.)
- Edge cases (no agents, single agent, empty metadata)
"""

import pytest
import json
import asyncio
from typing import Dict, Any, List, Optional, Sequence
from unittest.mock import patch, MagicMock, AsyncMock, PropertyMock
from types import SimpleNamespace
from enum import Enum


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

from tests.helpers import parse_result


# ---------------------------------------------------------------------------
# Mock state factory
# ---------------------------------------------------------------------------

class FakeHealthStatus(Enum):
    HEALTHY = "healthy"
    MODERATE = "moderate"
    CRITICAL = "critical"


def _make_state(
    E: float = 0.75,
    I: float = 0.85,
    S: float = 0.15,
    V: float = -0.02,
    coherence: float = 0.65,
    lambda1: float = 0.1,
    update_count: int = 5,
    risk_history: Optional[List[float]] = None,
    void_active: bool = False,
):
    """Build a SimpleNamespace that mimics GovernanceState."""
    return SimpleNamespace(
        E=E,
        I=I,
        S=S,
        V=V,
        coherence=coherence,
        lambda1=lambda1,
        update_count=update_count,
        risk_history=risk_history if risk_history is not None else [0.3, 0.25, 0.2],
        void_active=void_active,
    )


def _make_monitor(agent_id: str = "agent-1", state: Optional[object] = None, metrics: Optional[Dict] = None):
    """Build a mock monitor with a state and get_metrics()."""
    monitor = MagicMock()
    monitor.state = state or _make_state()
    default_metrics = {
        "risk_score": 0.25,
        "current_risk": 0.22,
        "mean_risk": 0.23,
        "phi": 0.6,
        "verdict": "caution",
        "regime": "nominal",
        "status": "healthy",
        "decision_statistics": {
            "proceed": 3,
            "pause": 1,
            "approve": 2,
            "reflect": 1,
            "reject": 0,
            "revise": 0,
        },
    }
    if metrics:
        default_metrics.update(metrics)
    monitor.get_metrics.return_value = default_metrics
    return monitor


def _make_metadata(
    agent_id: str = "agent-1",
    status: str = "active",
    total_updates: int = 5,
    label: Optional[str] = None,
    structured_id: Optional[str] = None,
    tags: Optional[List[str]] = None,
):
    """Build a SimpleNamespace that mimics AgentMetadata."""
    return SimpleNamespace(
        agent_id=agent_id,
        status=status,
        total_updates=total_updates,
        label=label,
        structured_id=structured_id,
        display_name=label,
        tags=tags or [],
        paused_at=None,
        archived_at=None,
    )


def _build_mock_server(
    agent_ids: Optional[List[str]] = None,
    monitors_dict: Optional[Dict] = None,
    metadata_dict: Optional[Dict] = None,
):
    """
    Build a mock mcp_server module with the attributes referenced by observability.py:
    - agent_metadata (dict)
    - monitors (dict)
    - get_or_create_monitor(agent_id)
    - load_metadata()
    - load_metadata_async(force=True)
    - load_monitor_state(agent_id)
    - analyze_agent_patterns(monitor, include_history)
    - health_checker.get_health_status(...)
    """
    server = MagicMock()

    ids = agent_ids or []
    _monitors = monitors_dict or {}
    _metadata = metadata_dict or {}

    # Build defaults if only ids were given
    for aid in ids:
        if aid not in _monitors:
            _monitors[aid] = _make_monitor(aid)
        if aid not in _metadata:
            _metadata[aid] = _make_metadata(aid)

    server.monitors = _monitors
    server.agent_metadata = _metadata

    def _get_or_create_monitor(aid):
        if aid not in _monitors:
            _monitors[aid] = _make_monitor(aid)
        return _monitors[aid]

    server.get_or_create_monitor = MagicMock(side_effect=_get_or_create_monitor)
    server.load_metadata = MagicMock()
    server.load_metadata_async = AsyncMock()
    server.load_monitor_state = MagicMock(return_value=None)

    # analyze_agent_patterns returns an observation dict
    server.analyze_agent_patterns = MagicMock(return_value={
        "current_state": {"E": 0.75, "I": 0.85, "S": 0.15, "V": -0.02},
        "patterns": ["stable"],
        "anomalies": [],
    })

    # health_checker
    server.health_checker = MagicMock()
    server.health_checker.get_health_status.return_value = (FakeHealthStatus.HEALTHY, "healthy")

    return server


# ---------------------------------------------------------------------------
# Patch targets
# ---------------------------------------------------------------------------

# The observability module captures `mcp_server` at import-time via
#   `from .shared import get_mcp_server; mcp_server = get_mcp_server()`
# So we must patch the module-level `mcp_server` attribute.
_OBS_MOD = "src.mcp_handlers.observability.handlers"
_PATCH_SERVER = f"{_OBS_MOD}.mcp_server"
_PATCH_ANALYTICS_SERVER = "src.mcp_handlers.observability.analytics_helpers.mcp_server"
_PATCH_CTX = "src.mcp_handlers.context.get_context_agent_id"
# require_registered_agent (used by compare_me_to_similar) calls get_mcp_server()
# internally.  We must also patch that so it sees our mock server.
_PATCH_GET_MCP_SERVER = "src.mcp_handlers.shared.get_mcp_server"


# ---------------------------------------------------------------------------
# handle_observe_agent
# ---------------------------------------------------------------------------

def _resolves_back(server, identifier):
    """Resolve an identifier observe returned, the way a caller's next call would."""
    with patch(_PATCH_SERVER, server):
        from src.mcp_handlers.observability.handlers import _resolve_agent_from_memory
        return _resolve_agent_from_memory(identifier)


class TestHandleObserveAgent:
    """Tests for handle_observe_agent."""

    @pytest.mark.asyncio
    async def test_happy_path_with_uuid(self):
        """Observe an agent by UUID -- success path."""
        uuid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        server = _build_mock_server(agent_ids=[uuid])

        with patch(_PATCH_SERVER, server), \
             patch(_PATCH_CTX, return_value="other-caller-uuid"):
            from src.mcp_handlers.observability.handlers import handle_observe_agent
            result = await handle_observe_agent({"target_agent_id": uuid})

        data = parse_result(result)
        assert data["success"] is True
        # An unrelated caller who passes the UUID is answered under the public
        # identifier like any other: one disclosure rule, no carve-out.
        assert data["uuid_redacted"] is True
        assert data["agent_id"] != uuid
        assert _resolves_back(server, data["agent_id"]) == uuid
        assert "observation" in data
        assert data["eisv_labels"]["V"]["label"] == "Valence"
        server.load_metadata_async.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("fails", [False, True])
    async def test_tool_outcomes_sit_beside_the_observation(self, fails):
        """Host tool counts are returned unscored; a failed read drops only them."""
        uuid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        server = _build_mock_server(agent_ids=[uuid])
        reading = {"turns_recorded": 2, "tool_calls": 7, "marked_errors": 1}
        read = AsyncMock(side_effect=RuntimeError("db down") if fails else None, return_value=reading)

        with patch(_PATCH_SERVER, server), \
             patch(_PATCH_CTX, return_value=uuid), \
             patch("src.runtime_observations.read_tool_outcomes", read):
            from src.mcp_handlers.observability.handlers import handle_observe_agent
            data = parse_result(await handle_observe_agent({}))

        assert data["success"] is True
        read.assert_awaited_once_with(uuid)
        assert "tool_outcomes" not in data["observation"]
        assert data.get("tool_outcomes") == (None if fails else reading)

    @pytest.mark.asyncio
    async def test_resolves_the_handle_the_listing_prints(self):
        """The id agent(action='list') shows a non-operator caller must observe.

        The listing redacts the UUID and prints the disambiguated handle
        ({public_agent_id}_{uuid8}). Two agents minted the same day share the
        stored bucket public_agent_id, so the handle is the only public id
        that tells them apart, and each must resolve to its own row.
        """
        from src.mcp_handlers.lifecycle.query import _public_agent_identifier

        first = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        second = "bbbbbbbb-bbbb-cccc-dddd-eeeeeeeeeeee"
        metadata = {}
        for uuid in (first, second):
            meta = _make_metadata(uuid)
            meta.public_agent_id = "mcp_20260416"
            metadata[uuid] = meta
        server = _build_mock_server(
            monitors_dict={uuid: _make_monitor(uuid) for uuid in metadata},
            metadata_dict=metadata,
        )
        listed = _public_agent_identifier(second, metadata[second])
        assert listed == "mcp_20260416_bbbbbbbb"

        with patch(_PATCH_SERVER, server), \
             patch(_PATCH_CTX, return_value="other-caller-uuid"):
            from src.mcp_handlers.observability.handlers import handle_observe_agent
            result = await handle_observe_agent({"target_agent_id": listed})

        data = parse_result(result)
        assert data["success"] is True
        # The handle that comes back is built from the row that resolved, so
        # the first agent's would end in its own uuid8.
        assert data["agent_id"] == listed
        assert data["uuid_redacted"] is True
        assert second not in json.dumps(data)

    @pytest.mark.asyncio
    async def test_label_lookup_does_not_hand_a_stranger_the_uuid(self):
        """agent(action='list') withholds the UUID from a non-operator caller.

        Observe must not give it back to the same caller for the price of one
        more read: resolving a label or a handle returns the public handle.
        """
        uuid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        meta = _make_metadata(uuid, label="Lumen")
        meta.public_agent_id = "mcp_20260416"
        server = _build_mock_server(
            monitors_dict={uuid: _make_monitor(uuid)}, metadata_dict={uuid: meta},
        )

        with patch(_PATCH_SERVER, server), \
             patch(_PATCH_CTX, return_value="other-caller-uuid"):
            from src.mcp_handlers.observability.handlers import handle_observe_agent
            result = await handle_observe_agent({"target_agent_id": "Lumen"})

        data = parse_result(result)
        assert data["success"] is True
        assert data["agent_id"] == "mcp_20260416_aaaaaaaa"
        assert data["uuid_redacted"] is True
        assert uuid not in json.dumps(data)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("who", ["operator", "self"])
    async def test_label_lookup_gives_the_uuid_to_whoever_the_listing_would(self, who):
        """Same rule as the listing: the operator and the agent itself see it."""
        uuid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        meta = _make_metadata(uuid, label="Lumen")
        meta.public_agent_id = "mcp_20260416"
        server = _build_mock_server(
            monitors_dict={uuid: _make_monitor(uuid)}, metadata_dict={uuid: meta},
        )
        caller = uuid if who == "self" else "other-caller-uuid"

        with patch(_PATCH_SERVER, server), \
             patch(_PATCH_CTX, return_value=caller), \
             patch("src.mcp_handlers.lifecycle.query._context_agent_id", return_value=caller), \
             patch("src.mcp_handlers.lifecycle.query._is_operator_request",
                   return_value=(who == "operator")):
            from src.mcp_handlers.observability.handlers import handle_observe_agent
            result = await handle_observe_agent({"target_agent_id": "Lumen"})

        data = parse_result(result)
        assert data["agent_id"] == uuid
        assert "uuid_redacted" not in data

    @pytest.mark.asyncio
    async def test_every_identifier_the_listing_prints_resolves_to_its_agent(self):
        """Handle, label fallback and the agent-redacted digest all round-trip.

        The resolver compares against what the listing prints, so the digest
        fallback (an agent with no handle, label or display name) resolves too.
        """
        from src.mcp_handlers.lifecycle.disclosure import listed_agent_identifier

        with_handle = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        label_only = "bbbbbbbb-bbbb-cccc-dddd-eeeeeeeeeeee"
        bare = "cccccccc-bbbb-cccc-dddd-eeeeeeeeeeee"
        metadata = {
            with_handle: _make_metadata(with_handle),
            label_only: _make_metadata(label_only, label="Quill"),
            bare: _make_metadata(bare),
        }
        metadata[with_handle].public_agent_id = "mcp_20260416"
        server = _build_mock_server(
            monitors_dict={u: _make_monitor(u) for u in metadata}, metadata_dict=metadata,
        )

        printed = {u: listed_agent_identifier(u, m) for u, m in metadata.items()}
        assert printed[with_handle] == "mcp_20260416_aaaaaaaa"
        assert printed[label_only] == "Quill"
        assert printed[bare].startswith("agent-redacted-")
        for uuid, identifier in printed.items():
            assert _resolves_back(server, identifier) == uuid

    @pytest.mark.asyncio
    async def test_label_set_to_another_agents_handle_neither_takes_nor_blocks_it(self):
        """A label is chosen by the agent that wears it; a handle is composed
        by the server. An agent that labels itself with another agent's handle
        must not receive that agent's lookups, and must not be able to make
        the handle unusable either. The handle keeps naming its own agent,
        whichever row the registry happens to iterate first."""
        victim = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        squatter = "bbbbbbbb-bbbb-cccc-dddd-eeeeeeeeeeee"
        for order in ((squatter, victim), (victim, squatter)):
            metadata = {u: _make_metadata(u) for u in order}
            metadata[squatter].label = metadata[squatter].display_name = "mcp_20260416_aaaaaaaa"
            metadata[victim].public_agent_id = "mcp_20260416"
            server = _build_mock_server(
                monitors_dict={u: _make_monitor(u) for u in metadata}, metadata_dict=metadata,
            )

            with patch(_PATCH_SERVER, server), \
                 patch(_PATCH_CTX, return_value="other-caller-uuid"):
                from src.mcp_handlers.observability.handlers import handle_observe_agent
                result = await handle_observe_agent({"target_agent_id": "mcp_20260416_aaaaaaaa"})

            data = parse_result(result)
            assert data["success"] is True
            assert data["agent_id"] == "mcp_20260416_aaaaaaaa"
            assert _resolves_back(server, "mcp_20260416_aaaaaaaa") == victim

    @pytest.mark.asyncio
    async def test_two_agents_sharing_a_listed_id_are_refused(self):
        """uuid8 is the first block of the UUID, not a uniqueness guarantee."""
        first = "aaaaaaaa-1111-cccc-dddd-eeeeeeeeeeee"
        second = "aaaaaaaa-2222-cccc-dddd-eeeeeeeeeeee"
        metadata = {u: _make_metadata(u) for u in (first, second)}
        for meta in metadata.values():
            meta.public_agent_id = "mcp_20260416"
        server = _build_mock_server(
            monitors_dict={u: _make_monitor(u) for u in metadata}, metadata_dict=metadata,
        )

        with patch(_PATCH_SERVER, server), \
             patch(_PATCH_CTX, return_value="other-caller-uuid"):
            from src.mcp_handlers.observability.handlers import handle_observe_agent
            result = await handle_observe_agent({"target_agent_id": "mcp_20260416_aaaaaaaa"})

        data = parse_result(result)
        assert data["success"] is False
        assert data["error_code"] == "AMBIGUOUS_TARGET"
        body = json.dumps(data)
        assert first not in body and second not in body
        # The caller is sent to an identifier it can obtain, not to a UUID the
        # listing withholds from it.
        assert "agent(action='list')" in data["recovery"]["action"]

    @staticmethod
    def _labelled(statuses, label="Quill", public_agent_id="mcp_20260416"):
        """A registry of agents sharing one label, in the given status order."""
        uuids = [f"{chr(ord('a') + i) * 8}-bbbb-cccc-dddd-eeeeeeeeeeee" for i in range(len(statuses))]
        metadata = {}
        for uuid, status in zip(uuids, statuses):
            meta = _make_metadata(uuid, status=status, label=label)
            meta.public_agent_id = public_agent_id
            metadata[uuid] = meta
        server = _build_mock_server(
            monitors_dict={u: _make_monitor(u) for u in metadata}, metadata_dict=metadata,
        )
        return server, uuids

    @pytest.mark.parametrize("statuses,winner", [
        (("archived", "active"), 1),
        (("active", "archived"), 0),
        (("deleted", "archived", "paused"), 2),
        (("archived",), 0),
    ])
    def test_a_label_names_its_one_live_holder(self, statuses, winner):
        """An archived predecessor and its live successor share a label by
        design. The label names the live one whatever order the registry
        holds them in; with no live holder, a lone retired one still
        resolves. Holds with or without a handle on the rows."""
        for public_agent_id in ("mcp_20260416", None):
            server, uuids = self._labelled(statuses, public_agent_id=public_agent_id)
            assert _resolves_back(server, "Quill") == uuids[winner]

    @pytest.mark.parametrize("statuses", [
        ("active", "active"),
        ("active", "paused", "archived"),
        ("archived", "archived"),
    ])
    def test_a_label_with_no_single_holder_is_refused(self, statuses):
        """Two live holders, or only retired ones and more than one of them:
        nothing in the label says which is meant, so no row is chosen."""
        from src.mcp_handlers.observability.handlers import AmbiguousAgentTarget

        for public_agent_id in ("mcp_20260416", None):
            server, _ = self._labelled(statuses, public_agent_id=public_agent_id)
            with pytest.raises(AmbiguousAgentTarget) as refused:
                _resolves_back(server, "Quill")
            assert refused.value.count == 2

    def test_the_bare_bucket_id_shared_by_two_agents_is_refused(self):
        """public_agent_id is a {model}_{date} bucket. Every agent minted in
        it stores the same value, so the bare bucket names all of them; the
        suffixed handle the listing prints is what names one."""
        from src.mcp_handlers.observability.handlers import AmbiguousAgentTarget

        first = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        second = "bbbbbbbb-bbbb-cccc-dddd-eeeeeeeeeeee"
        metadata = {u: _make_metadata(u) for u in (first, second)}
        for meta in metadata.values():
            meta.public_agent_id = "mcp_20260416"
        server = _build_mock_server(
            monitors_dict={u: _make_monitor(u) for u in metadata}, metadata_dict=metadata,
        )

        with pytest.raises(AmbiguousAgentTarget):
            _resolves_back(server, "mcp_20260416")
        assert _resolves_back(server, "mcp_20260416_aaaaaaaa") == first
        assert _resolves_back(server, "mcp_20260416_bbbbbbbb") == second

    @pytest.mark.asyncio
    async def test_decision_distribution_overridden_from_postgres(self):
        """Regression: a paused agent whose live updates land in another process
        must not report decision_distribution.pause=0.

        The in-memory monitor's decision_history only refreshes when the monitor
        is cold (update_count==0), so a cross-process observer freezes at the
        last counts it warmed with. handle_observe_agent recounts from the
        persisted state_json rows and overrides the stale summary.
        """
        import types
        uuid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        server = _build_mock_server(agent_ids=[uuid])
        # Simulate the STALE monitor-derived summary: all proceed, zero pauses.
        server.analyze_agent_patterns = MagicMock(return_value={
            "current_state": {"E": 0.78, "I": 0.67, "S": 0.26, "V": 0.12},
            "patterns": {"trend": "stable"},
            "anomalies": [],
            "summary": {
                "decision_distribution": {"proceed": 28, "pause": 0},
                "verdict_distribution": {"safe": 28, "caution": 0, "high-risk": 0, "total": 28},
            },
        })
        # Postgres truth: 8 proceeds then 2 pauses (matches the agent record).
        pg_rows = [types.SimpleNamespace(state_json={"action": a, "verdict": v}) for a, v in (
            [("pause", "high-risk"), ("pause", "high-risk")] + [("proceed", "safe")] * 8
        )]

        with patch(_PATCH_SERVER, server), \
             patch(_PATCH_CTX, return_value="other-caller-uuid"), \
             patch("src.agent_storage.get_agent_state_history",
                   new=AsyncMock(return_value=pg_rows)), \
             patch("src.audit_db.query_audit_events_async",
                   new=AsyncMock(return_value=[])):
            from src.mcp_handlers.observability.handlers import handle_observe_agent
            result = await handle_observe_agent({"target_agent_id": uuid})

        data = parse_result(result)
        summary = data["observation"]["summary"]
        assert summary["decision_distribution"]["pause"] == 2
        assert summary["decision_distribution"]["proceed"] == 8
        assert summary["verdict_distribution"]["high-risk"] == 2
        assert summary["distribution_source"] == "postgres"

    @pytest.mark.asyncio
    async def test_decision_distribution_includes_circuit_breaker_pauses(self):
        """Regression: circuit-breaker / CIRS pauses are recorded as
        audit.events 'lifecycle_paused', NOT state_json.action='pause'. The
        state_json recount alone reports pause=0 for an agent the fleet paused
        (the live symptom that survived the first cut of the fix). The override
        must fold the lifecycle pause count in.
        """
        import types
        uuid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        server = _build_mock_server(agent_ids=[uuid])
        server.analyze_agent_patterns = MagicMock(return_value={
            "current_state": {"E": 0.78, "I": 0.67, "S": 0.26, "V": 0.12},
            "patterns": {"trend": "stable"},
            "anomalies": [],
            "summary": {"decision_distribution": {"proceed": 27, "pause": 0}},
        })
        # state_json has ONLY proceeds — the breaker pause never wrote action=pause
        pg_rows = [types.SimpleNamespace(state_json={"action": "proceed", "verdict": "safe"})
                   for _ in range(27)]
        # ...but audit.events has 2 lifecycle_paused rows for this agent.
        pause_events = [{"event_type": "lifecycle_paused"}, {"event_type": "lifecycle_paused"}]

        with patch(_PATCH_SERVER, server), \
             patch(_PATCH_CTX, return_value="other-caller-uuid"), \
             patch("src.agent_storage.get_agent_state_history",
                   new=AsyncMock(return_value=pg_rows)), \
             patch("src.audit_db.query_audit_events_async",
                   new=AsyncMock(return_value=pause_events)):
            from src.mcp_handlers.observability.handlers import handle_observe_agent
            result = await handle_observe_agent({"target_agent_id": uuid})

        data = parse_result(result)
        summary = data["observation"]["summary"]
        assert summary["decision_distribution"]["proceed"] == 27
        assert summary["decision_distribution"]["pause"] == 2  # from lifecycle_paused
        assert summary["distribution_source"] == "postgres"

    @pytest.mark.asyncio
    async def test_observe_survives_postgres_read_failure(self):
        """Fail-open: if the PG recount raises, observe still returns the
        monitor-derived summary rather than erroring."""
        uuid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        server = _build_mock_server(agent_ids=[uuid])
        server.analyze_agent_patterns = MagicMock(return_value={
            "current_state": {"E": 0.78, "I": 0.67, "S": 0.26, "V": 0.12},
            "patterns": {"trend": "stable"},
            "anomalies": [],
            "summary": {"decision_distribution": {"proceed": 5, "pause": 0}},
        })
        with patch(_PATCH_SERVER, server), \
             patch(_PATCH_CTX, return_value="other-caller-uuid"), \
             patch("src.agent_storage.get_agent_state_history",
                   new=AsyncMock(side_effect=RuntimeError("db down"))):
            from src.mcp_handlers.observability.handlers import handle_observe_agent
            result = await handle_observe_agent({"target_agent_id": uuid})

        data = parse_result(result)
        assert data["success"] is True
        summary = data["observation"]["summary"]
        assert summary["decision_distribution"]["pause"] == 0
        assert "distribution_source" not in summary

    @pytest.mark.asyncio
    async def test_happy_path_without_pattern_analysis(self):
        """Observe an agent with analyze_patterns=False -- returns raw state."""
        uuid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        server = _build_mock_server(agent_ids=[uuid])

        with patch(_PATCH_SERVER, server), \
             patch(_PATCH_CTX, return_value="other-caller-uuid"):
            from src.mcp_handlers.observability.handlers import handle_observe_agent
            result = await handle_observe_agent({
                "target_agent_id": uuid,
                "analyze_patterns": False,
            })

        data = parse_result(result)
        assert data["success"] is True
        obs = data["observation"]
        assert "current_state" in obs
        state = obs["current_state"]
        assert "E" in state
        assert "coherence" in state

    @pytest.mark.asyncio
    async def test_verdict_wrapped_with_meaning(self):
        """#428: observe_agent's current_state.verdict carries meaning + next_action inline."""
        uuid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        server = _build_mock_server(agent_ids=[uuid])

        with patch(_PATCH_SERVER, server), \
             patch(_PATCH_CTX, return_value="other-caller-uuid"):
            from src.mcp_handlers.observability.handlers import handle_observe_agent
            result = await handle_observe_agent({
                "target_agent_id": uuid,
                "analyze_patterns": False,  # raw-state branch is the one we wrap
            })

        data = parse_result(result)
        verdict = data["observation"]["current_state"]["verdict"]
        assert isinstance(verdict, dict), "verdict must be glossary-wrapped, not bare"
        assert verdict["value"] == "caution"
        assert "meaning" in verdict
        assert "next_action" in verdict

    @pytest.mark.asyncio
    @pytest.mark.parametrize("risk,source", [(0.0, "resolved"), (0.8, "resolved"), (None, None)])
    @pytest.mark.parametrize("phi_metrics", [{}, {"phi_risk_latest": None}, {"phi_risk_latest": 0.4}])
    async def test_analysis_toggle_preserves_risk_semantics(self, risk, source, phi_metrics):
        from src.pattern_analysis import analyze_agent_patterns
        from src.mcp_handlers.observability.handlers import handle_observe_agent

        uuid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        state = _make_state(risk_history=[0.918] * 10)
        for dimension in ("E", "I", "S", "V"):
            setattr(state, dimension + "_history", [getattr(state, dimension)] * 10)
        state.coherence_history = [state.coherence] * 10
        state.timestamp_history = [str(i) for i in range(10)]
        state.decision_history = ["proceed"] * 10
        state.verdict_history = ["safe"] * 10
        monitor = _make_monitor(uuid, state=state, metrics={
            "risk_score": risk, "risk_score_source": source,
            **phi_metrics,
        })
        server = _build_mock_server(agent_ids=[uuid], monitors_dict={uuid: monitor})
        server.analyze_agent_patterns.side_effect = analyze_agent_patterns
        with patch(_PATCH_SERVER, server), \
             patch(_PATCH_CTX, return_value="other-caller-uuid"), \
             patch("src.agent_storage.get_agent_state_history", new=AsyncMock(return_value=[])), \
             patch("src.audit_db.query_audit_events_async", new=AsyncMock(return_value=[])):
            observations = []
            for enabled in (True, False):
                result = await handle_observe_agent({"target_agent_id": uuid, "analyze_patterns": enabled})
                observations.append(parse_result(result)["observation"]["current_state"])
        for current in observations:
            assert current["risk_score"] == risk
            assert current["risk_score_source"] == source
            assert current["phi_risk_latest"] == phi_metrics.get("phi_risk_latest")

    @pytest.mark.asyncio
    async def test_missing_target_agent_id(self):
        """No target_agent_id and no fallback -> error."""
        server = _build_mock_server()

        with patch(_PATCH_SERVER, server), \
             patch(_PATCH_CTX, return_value=None):
            from src.mcp_handlers.observability.handlers import handle_observe_agent
            result = await handle_observe_agent({})

        data = parse_result(result)
        assert data["success"] is False
        assert "target_agent_id" in data["error"].lower()

    @pytest.mark.asyncio
    async def test_agent_id_fallback_when_differs_from_caller(self):
        """agent_id parameter used when it differs from caller's session UUID."""
        uuid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        server = _build_mock_server(agent_ids=[uuid])

        with patch(_PATCH_SERVER, server), \
             patch(_PATCH_CTX, return_value="different-caller-uuid-0000-000000000000"):
            from src.mcp_handlers.observability.handlers import handle_observe_agent
            result = await handle_observe_agent({"agent_id": uuid})

        data = parse_result(result)
        assert data["success"] is True
        assert _resolves_back(server, data["agent_id"]) == uuid

    @pytest.mark.asyncio
    async def test_agent_id_same_as_caller_returns_error(self):
        """agent_id matching caller's session ID should not be used as target."""
        caller_uuid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        server = _build_mock_server()

        with patch(_PATCH_SERVER, server), \
             patch(_PATCH_CTX, return_value=caller_uuid):
            from src.mcp_handlers.observability.handlers import handle_observe_agent
            result = await handle_observe_agent({"agent_id": caller_uuid})

        data = parse_result(result)
        # agent_id == caller UUID means no target resolved
        assert data["success"] is False

    @pytest.mark.asyncio
    async def test_agent_not_in_metadata(self):
        """Target UUID not in metadata -> error after loading."""
        uuid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        server = _build_mock_server()  # empty metadata

        with patch(_PATCH_SERVER, server), \
             patch(_PATCH_CTX, return_value="caller-uuid"):
            from src.mcp_handlers.observability.handlers import handle_observe_agent
            result = await handle_observe_agent({"target_agent_id": uuid})

        data = parse_result(result)
        assert data["success"] is False
        assert "not found" in data["error"].lower()

    @pytest.mark.asyncio
    async def test_label_resolution(self):
        """When target is a label, resolve from in-memory metadata."""
        uuid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        meta = _make_metadata(uuid, label="Lumen")
        server = _build_mock_server(
            monitors_dict={uuid: _make_monitor(uuid)},
            metadata_dict={uuid: meta},
        )

        with patch(_PATCH_SERVER, server), \
             patch(_PATCH_CTX, return_value="caller-uuid"):
            from src.mcp_handlers.observability.handlers import handle_observe_agent
            result = await handle_observe_agent({"target_agent_id": "Lumen"})

        data = parse_result(result)
        assert data["success"] is True
        # Resolved, and returned under the public name: this caller is neither
        # the operator nor the agent, so the UUID stays withheld.
        assert data["agent_id"] == "Lumen"
        assert data["uuid_redacted"] is True
        server.load_metadata_async.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_label_resolution_metadata_fallback(self):
        """Observe does not call async label lookup; metadata label search is enough."""
        uuid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        meta = _make_metadata(uuid, label="Lumen")
        server = _build_mock_server(
            monitors_dict={uuid: _make_monitor(uuid)},
            metadata_dict={uuid: meta},
        )

        with patch(_PATCH_SERVER, server), \
             patch(_PATCH_CTX, return_value="caller-uuid"), \
             patch(
                 "src.mcp_handlers.identity.handlers._find_agent_by_label",
                 new_callable=AsyncMock,
                 return_value=None,
             ) as mock_find:
            from src.mcp_handlers.observability.handlers import handle_observe_agent
            result = await handle_observe_agent({"target_agent_id": "Lumen"})

        data = parse_result(result)
        assert data["success"] is True
        assert data["agent_id"] == "Lumen"
        assert data["uuid_redacted"] is True
        mock_find.assert_not_awaited()
        server.load_metadata_async.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_label_not_found(self):
        """Label lookup returns None and no metadata match -> error."""
        server = _build_mock_server()

        with patch(_PATCH_SERVER, server), \
             patch(_PATCH_CTX, return_value="caller-uuid"), \
             patch(
                 "src.mcp_handlers.identity.handlers._find_agent_by_label",
                 new_callable=AsyncMock,
                 return_value=None,
             ):
            from src.mcp_handlers.observability.handlers import handle_observe_agent
            result = await handle_observe_agent({"target_agent_id": "NoSuchAgent"})

        data = parse_result(result)
        assert data["success"] is False
        assert "not found" in data["error"].lower()


# ---------------------------------------------------------------------------
# handle_compare_agents
# ---------------------------------------------------------------------------

class TestHandleCompareAgents:
    """Tests for handle_compare_agents."""

    @pytest.mark.asyncio
    async def test_happy_path_two_agents(self):
        """Compare two agents -> success with comparison data."""
        id1 = "aaaaaaaa-bbbb-cccc-dddd-111111111111"
        id2 = "aaaaaaaa-bbbb-cccc-dddd-222222222222"
        server = _build_mock_server(agent_ids=[id1, id2])

        with patch(_PATCH_SERVER, server), \
             patch(_PATCH_CTX, return_value=None):
            from src.mcp_handlers.observability.handlers import handle_compare_agents
            result = await handle_compare_agents({"agent_ids": [id1, id2]})

        data = parse_result(result)
        assert data["success"] is True
        comparison = data["comparison"]
        assert len(comparison["agents"]) == 2
        assert "similarities" in comparison
        assert "outliers" in comparison
        assert "coherence" not in data["comparison_policy"]["compared_metrics"]
        assert data["eisv_labels"]["V"]["label"] == "Valence"

    @pytest.mark.asyncio
    async def test_fewer_than_two_agent_ids(self):
        """Less than 2 agent_ids -> error."""
        server = _build_mock_server()

        with patch(_PATCH_SERVER, server), \
             patch(_PATCH_CTX, return_value=None):
            from src.mcp_handlers.observability.handlers import handle_compare_agents
            result = await handle_compare_agents({"agent_ids": ["only-one"]})

        data = parse_result(result)
        assert data["success"] is False
        assert "at least 2" in data["error"].lower()

    @pytest.mark.asyncio
    async def test_empty_agent_ids(self):
        """Empty agent_ids list -> error."""
        server = _build_mock_server()

        with patch(_PATCH_SERVER, server), \
             patch(_PATCH_CTX, return_value=None):
            from src.mcp_handlers.observability.handlers import handle_compare_agents
            result = await handle_compare_agents({"agent_ids": []})

        data = parse_result(result)
        assert data["success"] is False

    @pytest.mark.asyncio
    async def test_no_agent_ids_key(self):
        """Missing agent_ids key entirely -> error."""
        server = _build_mock_server()

        with patch(_PATCH_SERVER, server), \
             patch(_PATCH_CTX, return_value=None):
            from src.mcp_handlers.observability.handlers import handle_compare_agents
            result = await handle_compare_agents({})

        data = parse_result(result)
        assert data["success"] is False

    @pytest.mark.asyncio
    async def test_agents_not_found_returns_error(self):
        """2 agent_ids given but neither has data -> error (< 2 with data)."""
        server = _build_mock_server()  # empty monitors and metadata

        with patch(_PATCH_SERVER, server), \
             patch(_PATCH_CTX, return_value=None):
            from src.mcp_handlers.observability.handlers import handle_compare_agents
            result = await handle_compare_agents({
                "agent_ids": [
                    "aaaaaaaa-bbbb-cccc-dddd-111111111111",
                    "aaaaaaaa-bbbb-cccc-dddd-222222222222",
                ]
            })

        data = parse_result(result)
        assert data["success"] is False
        assert "could not load" in data["error"].lower()

    @pytest.mark.asyncio
    async def test_custom_compare_metrics(self):
        """Custom compare_metrics parameter."""
        id1 = "aaaaaaaa-bbbb-cccc-dddd-111111111111"
        id2 = "aaaaaaaa-bbbb-cccc-dddd-222222222222"
        server = _build_mock_server(agent_ids=[id1, id2])

        with patch(_PATCH_SERVER, server), \
             patch(_PATCH_CTX, return_value=None):
            from src.mcp_handlers.observability.handlers import handle_compare_agents
            result = await handle_compare_agents({
                "agent_ids": [id1, id2],
                "compare_metrics": ["coherence", "E"],
            })

        data = parse_result(result)
        assert data["success"] is True
        assert len(data["comparison"]["agents"]) == 2
        assert data["comparison_policy"]["requested_metrics"] == [
            "coherence",
            "E",
        ]
        assert data["comparison_policy"]["compared_metrics"] == ["E"]
        assert all(
            item["metric"] != "coherence"
            for item in data["comparison"]["similarities"]
        )

    @pytest.mark.asyncio
    async def test_three_agents_with_outlier(self):
        """Three agents with one outlier in risk_score."""
        id1 = "aaaaaaaa-bbbb-cccc-dddd-111111111111"
        id2 = "aaaaaaaa-bbbb-cccc-dddd-222222222222"
        id3 = "aaaaaaaa-bbbb-cccc-dddd-333333333333"

        # id3 has wildly different metrics -> potential outlier
        m3 = _make_monitor(id3, metrics={"risk_score": 0.95, "current_risk": 0.95})
        m3.state = _make_state(E=0.1, I=0.2, S=0.9, coherence=0.1)

        monitors = {
            id1: _make_monitor(id1),
            id2: _make_monitor(id2),
            id3: m3,
        }
        metadata = {
            id1: _make_metadata(id1),
            id2: _make_metadata(id2),
            id3: _make_metadata(id3),
        }
        server = _build_mock_server(monitors_dict=monitors, metadata_dict=metadata)

        with patch(_PATCH_SERVER, server), \
             patch(_PATCH_CTX, return_value=None):
            from src.mcp_handlers.observability.handlers import handle_compare_agents
            result = await handle_compare_agents({"agent_ids": [id1, id2, id3]})

        data = parse_result(result)
        assert data["success"] is True
        assert len(data["comparison"]["agents"]) == 3

    @pytest.mark.asyncio
    async def test_label_resolution_in_compare(self):
        """Labels in agent_ids list get resolved to UUIDs."""
        uuid = "aaaaaaaa-bbbb-cccc-dddd-111111111111"
        id2 = "aaaaaaaa-bbbb-cccc-dddd-222222222222"
        server = _build_mock_server(agent_ids=[uuid, id2])

        with patch(_PATCH_SERVER, server), \
             patch(_PATCH_CTX, return_value=None), \
             patch(
                 "src.mcp_handlers.identity.handlers._find_agent_by_label",
                 new_callable=AsyncMock,
                 return_value=uuid,
             ):
            from src.mcp_handlers.observability.handlers import handle_compare_agents
            result = await handle_compare_agents({"agent_ids": ["Lumen", id2]})

        data = parse_result(result)
        assert data["success"] is True


# ---------------------------------------------------------------------------
# handle_compare_me_to_similar
# ---------------------------------------------------------------------------

class TestHandleCompareMeToSimilar:
    """Tests for handle_compare_me_to_similar."""

    def _setup_server_with_similar(
        self,
        my_uuid: str,
        others: Optional[Dict[str, Dict[str, float]]] = None,
    ):
        """
        Build a server where `my_uuid` has active metadata and monitors,
        plus optionally other agents with custom EISV values.
        """
        monitors_dict = {}  # type: Dict[str, Any]
        metadata_dict = {}  # type: Dict[str, Any]

        # Me
        my_monitor = _make_monitor(my_uuid)
        my_monitor.state = _make_state(E=0.75, I=0.85, S=0.15, coherence=0.65)
        my_monitor.get_metrics.return_value = {
            "E": 0.75, "I": 0.85, "S": 0.15, "coherence": 0.65,
            "phi": 0.6, "verdict": "caution", "regime": "nominal",
            "risk_score": 0.25,
        }
        monitors_dict[my_uuid] = my_monitor
        metadata_dict[my_uuid] = _make_metadata(
            my_uuid, status="active", total_updates=10,
            label="TestAgent", structured_id="test_agent_id",
        )

        if others:
            for oid, vals in others.items():
                om = _make_monitor(oid)
                om.state = _make_state(
                    E=vals.get("E", 0.75),
                    I=vals.get("I", 0.85),
                    S=vals.get("S", 0.15),
                    coherence=vals.get("coherence", 0.65),
                )
                om.get_metrics.return_value = {
                    "E": vals.get("E", 0.75),
                    "I": vals.get("I", 0.85),
                    "S": vals.get("S", 0.15),
                    "coherence": vals.get("coherence", 0.65),
                    "phi": vals.get("phi", 0.6),
                    "verdict": vals.get("verdict", "caution"),
                    "regime": vals.get("regime", "nominal"),
                    "risk_score": vals.get("risk_score", 0.25),
                }
                monitors_dict[oid] = om
                metadata_dict[oid] = _make_metadata(
                    oid, status="active", total_updates=int(vals.get("total_updates", 5)),
                )

        return _build_mock_server(monitors_dict=monitors_dict, metadata_dict=metadata_dict)

    def _patches(self, server, ctx_return):
        """Return a combined context manager patching mcp_server, get_mcp_server, and context."""
        from contextlib import ExitStack
        stack = ExitStack()
        stack.enter_context(patch(_PATCH_SERVER, server))
        stack.enter_context(patch(_PATCH_GET_MCP_SERVER, return_value=server))
        stack.enter_context(patch(_PATCH_CTX, return_value=ctx_return))
        return stack

    @pytest.mark.asyncio
    async def test_happy_path_with_similar_agents(self):
        """Find similar agents and compare."""
        my_uuid = "aaaaaaaa-bbbb-cccc-dddd-000000000000"
        others = {
            "aaaaaaaa-bbbb-cccc-dddd-111111111111": {
                "E": 0.76, "I": 0.84, "S": 0.16, "coherence": 0.64,
                "total_updates": 8,
            },
        }
        server = self._setup_server_with_similar(my_uuid, others)

        with self._patches(server, my_uuid):
            from src.mcp_handlers.observability.handlers import handle_compare_me_to_similar
            result = await handle_compare_me_to_similar({"agent_id": my_uuid})

        data = parse_result(result)
        assert data["success"] is True
        assert "similar_agents" in data
        assert len(data["similar_agents"]) >= 1
        assert data["eisv_labels"]["V"]["label"] == "Valence"
        assert "V" in data["my_metrics"]
        assert "V" in data["similar_agents"][0]["metrics"]

    @pytest.mark.asyncio
    async def test_legacy_coherence_difference_does_not_affect_peer_score(self):
        my_uuid = "aaaaaaaa-bbbb-cccc-dddd-000000000000"
        others = {
            "aaaaaaaa-bbbb-cccc-dddd-111111111111": {
                "E": 0.75,
                "I": 0.85,
                "S": 0.15,
                "coherence": 0.05,
            },
        }
        server = self._setup_server_with_similar(my_uuid, others)

        with self._patches(server, my_uuid):
            from src.mcp_handlers.observability.handlers import handle_compare_me_to_similar

            result = await handle_compare_me_to_similar({"agent_id": my_uuid})

        data = parse_result(result)
        assert data["similar_agents"][0]["similarity_score"] == pytest.approx(1.0)
        provenance = data["similarity_provenance"]
        assert provenance["included_components"] == ["E", "I", "S"]
        assert provenance["excluded_components"]["coherence"][
            "health_evidence"
        ] is False

    @pytest.mark.asyncio
    async def test_no_similar_agents(self):
        """No other agents match -> returns message about no similar agents."""
        my_uuid = "aaaaaaaa-bbbb-cccc-dddd-000000000000"
        # Very different other agent
        others = {
            "aaaaaaaa-bbbb-cccc-dddd-111111111111": {
                "E": 0.1, "I": 0.1, "S": 0.9, "coherence": 0.1,
            },
        }
        server = self._setup_server_with_similar(my_uuid, others)

        with self._patches(server, my_uuid):
            from src.mcp_handlers.observability.handlers import handle_compare_me_to_similar
            result = await handle_compare_me_to_similar({"agent_id": my_uuid})

        data = parse_result(result)
        assert data["success"] is True
        # Should either have no similar_agents or a message
        if "similar_agents" in data:
            assert len(data["similar_agents"]) == 0 or "no similar" in data.get("message", "").lower()
        else:
            assert "no similar" in data.get("message", "").lower()

    @pytest.mark.asyncio
    async def test_no_other_agents_at_all(self):
        """Only the calling agent exists -> no similar found."""
        my_uuid = "aaaaaaaa-bbbb-cccc-dddd-000000000000"
        server = self._setup_server_with_similar(my_uuid, others=None)

        with self._patches(server, my_uuid):
            from src.mcp_handlers.observability.handlers import handle_compare_me_to_similar
            result = await handle_compare_me_to_similar({"agent_id": my_uuid})

        data = parse_result(result)
        assert data["success"] is True
        assert "no similar" in data.get("message", "").lower()

    @pytest.mark.legacy_identity_defaults
    @pytest.mark.asyncio
    async def test_unregistered_agent_returns_error(self):
        """Agent not in metadata -> require_registered_agent fails."""
        server = _build_mock_server()  # empty

        with patch(_PATCH_SERVER, server), \
             patch(_PATCH_GET_MCP_SERVER, return_value=server), \
             patch(_PATCH_CTX, return_value=None):
            from src.mcp_handlers.observability.handlers import handle_compare_me_to_similar
            result = await handle_compare_me_to_similar({})

        data = parse_result(result)
        assert data["success"] is False

    @pytest.mark.asyncio
    async def test_custom_similarity_threshold(self):
        """Wider threshold includes more agents."""
        my_uuid = "aaaaaaaa-bbbb-cccc-dddd-000000000000"
        # Agent with moderate difference
        others = {
            "aaaaaaaa-bbbb-cccc-dddd-111111111111": {
                "E": 0.6, "I": 0.7, "S": 0.3, "coherence": 0.5,
                "total_updates": 5,
            },
        }
        server = self._setup_server_with_similar(my_uuid, others)

        with self._patches(server, my_uuid):
            from src.mcp_handlers.observability.handlers import handle_compare_me_to_similar
            # Very wide threshold should include the agent
            result = await handle_compare_me_to_similar({
                "agent_id": my_uuid,
                "similarity_threshold": 0.5,
            })

        data = parse_result(result)
        assert data["success"] is True
        if "similar_agents" in data:
            assert len(data["similar_agents"]) >= 1

    @pytest.mark.asyncio
    async def test_insights_generated(self):
        """When similar agents exist, insights list is populated."""
        my_uuid = "aaaaaaaa-bbbb-cccc-dddd-000000000000"
        others = {
            "aaaaaaaa-bbbb-cccc-dddd-111111111111": {
                "E": 0.76, "I": 0.84, "S": 0.16, "coherence": 0.64,
                "verdict": "caution", "phi": 0.6, "total_updates": 8,
            },
            "aaaaaaaa-bbbb-cccc-dddd-222222222222": {
                "E": 0.74, "I": 0.86, "S": 0.14, "coherence": 0.66,
                "verdict": "caution", "phi": 0.62, "total_updates": 12,
            },
        }
        server = self._setup_server_with_similar(my_uuid, others)

        with self._patches(server, my_uuid):
            from src.mcp_handlers.observability.handlers import handle_compare_me_to_similar
            result = await handle_compare_me_to_similar({"agent_id": my_uuid})

        data = parse_result(result)
        assert data["success"] is True
        # insights is always present -- may contain pattern, individual, or summary insights
        assert "insights" in data
        assert isinstance(data["insights"], list)

    @pytest.mark.asyncio
    async def test_compare_me_returns_success(self):
        """Response is successful with comparison data."""
        my_uuid = "aaaaaaaa-bbbb-cccc-dddd-000000000000"
        others = {
            "aaaaaaaa-bbbb-cccc-dddd-111111111111": {
                "E": 0.76, "I": 0.84, "S": 0.16, "coherence": 0.64,
                "total_updates": 8,
            },
        }
        server = self._setup_server_with_similar(my_uuid, others)

        with self._patches(server, my_uuid):
            from src.mcp_handlers.observability.handlers import handle_compare_me_to_similar
            result = await handle_compare_me_to_similar({"agent_id": my_uuid})

        data = parse_result(result)
        assert data["success"] is True

    @pytest.mark.asyncio
    async def test_none_metrics_use_defaults_instead_of_crashing(self):
        """Sparse hydrated state can return explicit None values for metrics."""
        my_uuid = "aaaaaaaa-bbbb-cccc-dddd-000000000000"
        other_uuid = "aaaaaaaa-bbbb-cccc-dddd-111111111111"
        none_metrics = {
            "E": None,
            "I": None,
            "S": None,
            "coherence": None,
            "phi": None,
            "risk_score": None,
        }
        monitors = {
            my_uuid: _make_monitor(my_uuid, metrics=none_metrics),
            other_uuid: _make_monitor(other_uuid, metrics=none_metrics),
        }
        metadata = {
            my_uuid: _make_metadata(my_uuid, status="active", total_updates=1),
            other_uuid: _make_metadata(other_uuid, status="active", total_updates=1),
        }
        server = _build_mock_server(monitors_dict=monitors, metadata_dict=metadata)

        with self._patches(server, my_uuid):
            from src.mcp_handlers.observability.handlers import handle_compare_me_to_similar
            result = await handle_compare_me_to_similar({"agent_id": my_uuid})

        data = parse_result(result)
        assert data["success"] is True
        assert data["my_metrics"]["E"] == 0.7
        assert data["my_metrics"]["I"] == 0.8
        assert data["my_metrics"]["S"] == 0.2
        assert data["my_metrics"]["coherence"] == 0.5
        assert data["my_metrics"]["phi"] == 0.0
        assert data["my_metrics"]["risk_score"] == 0.4
        assert data["similar_agents"][0]["metrics"]["risk_score"] == 0.4

    @pytest.mark.asyncio
    async def test_consolidated_similar_uses_session_bound_identity(self):
        """observe(action='similar') works without explicit agent_id when context is bound."""
        my_uuid = "aaaaaaaa-bbbb-cccc-dddd-000000000000"
        others = {
            "aaaaaaaa-bbbb-cccc-dddd-111111111111": {
                "E": 0.76, "I": 0.84, "S": 0.16, "coherence": 0.64,
                "total_updates": 8,
            },
        }
        server = self._setup_server_with_similar(my_uuid, others)

        with self._patches(server, my_uuid):
            from src.mcp_handlers.consolidated import handle_observe
            result = await handle_observe({"action": "similar"})

        data = parse_result(result)
        assert data["success"] is True
        assert data["agent_id"] == my_uuid


# ---------------------------------------------------------------------------
# handle_detect_anomalies
# ---------------------------------------------------------------------------

class TestAnomalyChangeToken:
    """The emit-on-change dedup token must key on data, not the description string."""

    def _anomaly(self, *, ts, prev=0.33, cur=0.55, agent="a", typ="risk_spike"):
        return {
            "type": typ,
            "agent_id": agent,
            "timestamp": ts,
            "description": f"Risk increased from {prev:.2f} to {cur:.2f}",
            "context": {"previous_risk": prev, "current_risk": cur, "change": cur - prev},
        }

    def test_frozen_history_yields_stable_token(self):
        from src.mcp_handlers.observability.handlers import anomaly_change_token
        a = self._anomaly(ts="2026-06-11T15:25:00")
        # Same underlying data evaluated twice (e.g. two sweeps over a frozen
        # idle agent) must produce an identical token -> suppressed downstream.
        assert anomaly_change_token(a) == anomaly_change_token(dict(a))

    def test_recover_then_respike_to_same_values_emits(self):
        from src.mcp_handlers.observability.handlers import anomaly_change_token
        # Identical rounded values, but a NEW newest-sample timestamp (the agent
        # recovered and genuinely re-spiked). Token must differ so it is NOT
        # silently suppressed — the over-suppression failure mode.
        first = self._anomaly(ts="2026-06-11T15:25:00")
        respike = self._anomaly(ts="2026-06-12T09:00:00")
        assert anomaly_change_token(first) != anomaly_change_token(respike)

    def test_token_independent_of_description_wording(self):
        from src.mcp_handlers.observability.handlers import anomaly_change_token
        a = self._anomaly(ts="2026-06-11T15:25:00")
        b = dict(a, description="completely different wording, same data")
        # A future edit to the description f-string must not change the token
        # (else every idle agent re-fires once on deploy).
        assert anomaly_change_token(a) == anomaly_change_token(b)

    def test_distinct_agents_get_distinct_tokens(self):
        from src.mcp_handlers.observability.handlers import anomaly_change_token
        a = self._anomaly(ts="2026-06-11T15:25:00", agent="a")
        b = self._anomaly(ts="2026-06-11T15:25:00", agent="b")
        assert anomaly_change_token(a) != anomaly_change_token(b)


class TestHandleDetectAnomalies:
    """Tests for handle_detect_anomalies."""

    @pytest.mark.asyncio
    async def test_happy_path_no_anomalies(self):
        """Scan agents, find no anomalies."""
        id1 = "aaaaaaaa-bbbb-cccc-dddd-111111111111"
        server = _build_mock_server(agent_ids=[id1])

        with patch(_PATCH_ANALYTICS_SERVER, server), \
             patch(_PATCH_CTX, return_value=None), \
             patch(
                 "src.pattern_analysis.analyze_agent_patterns",
                 return_value={"anomalies": []},
             ):
            from src.mcp_handlers.observability.handlers import handle_detect_anomalies
            result = await handle_detect_anomalies({})

        data = parse_result(result)
        assert data["success"] is True
        assert data["summary"]["total_anomalies"] == 0
        assert data["eisv_labels"]["V"]["label"] == "Valence"
        assert data["anomaly_policy"]["excluded_roles"][
            "ode_control_feedback"
        ] == "directional_control_signal_not_health_evidence"

    @pytest.mark.asyncio
    async def test_happy_path_with_anomalies(self):
        """Scan agents, find anomalies that match type and severity."""
        id1 = "aaaaaaaa-bbbb-cccc-dddd-111111111111"
        server = _build_mock_server(agent_ids=[id1])

        anomaly_data = {
            "anomalies": [
                {"type": "risk_spike", "severity": "high", "description": "Risk spiked"},
                {"type": "coherence_drop", "severity": "medium", "description": "Coherence dropped"},
                {"type": "risk_spike", "severity": "low", "description": "Minor risk spike"},
            ]
        }

        with patch(_PATCH_ANALYTICS_SERVER, server), \
             patch(_PATCH_CTX, return_value=None), \
             patch(
                 "src.pattern_analysis.analyze_agent_patterns",
                 return_value=anomaly_data,
             ):
            from src.mcp_handlers.observability.handlers import handle_detect_anomalies
            result = await handle_detect_anomalies({
                "anomaly_types": ["risk_spike", "coherence_drop"],
                "min_severity": "medium",
            })

        data = parse_result(result)
        assert data["success"] is True
        # Only high and medium should pass the filter
        assert data["summary"]["total_anomalies"] == 2
        assert data["summary"]["by_severity"]["high"] == 1
        assert data["summary"]["by_severity"]["medium"] == 1

    # --- anomalies are never withheld from the caller who asked for them
    # (dogfood finding f4cee149705d3e93: `limit` was advertised for this action
    # and ignored; the fix removed the claim rather than adding truncation) ---

    _UNPAGED_ANOMALIES = [
        {"type": "risk_spike", "severity": "low", "description": "low spike"},
        {"type": "coherence_drop", "severity": "high", "description": "hard drop"},
        {"type": "risk_spike", "severity": "medium", "description": "mid spike"},
    ]

    async def _detect(self, arguments):
        id1 = "aaaaaaaa-bbbb-cccc-dddd-111111111111"
        server = _build_mock_server(agent_ids=[id1])
        with patch(_PATCH_ANALYTICS_SERVER, server), \
             patch(_PATCH_CTX, return_value=None), \
             patch(
                 "src.pattern_analysis.analyze_agent_patterns",
                 side_effect=lambda *a, **k: {
                     "anomalies": [dict(x) for x in self._UNPAGED_ANOMALIES]
                 },
             ):
            from src.mcp_handlers.observability.handlers import handle_detect_anomalies
            result = await handle_detect_anomalies(arguments)
        return parse_result(result)

    @pytest.mark.asyncio
    async def test_every_matching_anomaly_is_returned(self):
        data = await self._detect({"min_severity": "low"})
        assert data["success"] is True
        assert len(data["anomalies"]) == 3
        assert data["summary"]["total_anomalies"] == 3

    @pytest.mark.asyncio
    async def test_a_stray_limit_cannot_withhold_findings(self):
        """No count silently drops a finding the caller asked to see.

        A caller may still send `limit` — old clients exist and the flat
        `observe` schema carries the field for other actions. It must be inert
        here: the returned list is the whole list, not a page of it.
        """
        for stray in (1, 0, "1", None):
            data = await self._detect({"min_severity": "low", "limit": stray})
            assert len(data["anomalies"]) == 3, f"limit={stray!r} truncated the findings"
            assert data["summary"]["total_anomalies"] == len(data["anomalies"]), (
                "summary and returned list must describe the same set"
            )

    # --- the scan says what it looked at, so an empty list is never mistaken
    # for an all-clear over a fleet the scan never reached ---

    @pytest.mark.asyncio
    async def test_a_truncated_fleet_scan_says_so(self):
        from src.mcp_handlers.observability.handlers import DEFAULT_ANOMALY_SCAN_CAP

        ids = [f"aaaaaaaa-bbbb-cccc-dddd-{i:012d}" for i in range(DEFAULT_ANOMALY_SCAN_CAP + 7)]
        server = _build_mock_server(agent_ids=ids)
        with patch(_PATCH_ANALYTICS_SERVER, server), \
             patch(_PATCH_CTX, return_value=None), \
             patch("src.pattern_analysis.analyze_agent_patterns",
                   return_value={"anomalies": []}):
            from src.mcp_handlers.observability.handlers import handle_detect_anomalies
            result = await handle_detect_anomalies({})

        scan = parse_result(result)["scan"]
        assert scan["truncated"] is True
        assert scan["agents_active"] == DEFAULT_ANOMALY_SCAN_CAP + 7
        assert scan["agents_scanned"] == DEFAULT_ANOMALY_SCAN_CAP
        assert "7 active agents were not analyzed" in scan["note"]

    @pytest.mark.asyncio
    async def test_a_complete_fleet_scan_is_marked_complete(self):
        server = _build_mock_server(agent_ids=["aaaaaaaa-bbbb-cccc-dddd-111111111111"])
        with patch(_PATCH_ANALYTICS_SERVER, server), \
             patch(_PATCH_CTX, return_value=None), \
             patch("src.pattern_analysis.analyze_agent_patterns",
                   return_value={"anomalies": []}):
            from src.mcp_handlers.observability.handlers import handle_detect_anomalies
            result = await handle_detect_anomalies({})

        scan = parse_result(result)["scan"]
        assert scan["truncated"] is False
        assert scan["agents_scanned"] == scan["agents_active"] == 1
        assert "note" not in scan

    @pytest.mark.asyncio
    async def test_the_scan_reports_the_filters_that_excluded_findings(self):
        """A default call hides low-severity anomalies; the response admits it."""
        server = _build_mock_server(agent_ids=["aaaaaaaa-bbbb-cccc-dddd-111111111111"])
        with patch(_PATCH_ANALYTICS_SERVER, server), \
             patch(_PATCH_CTX, return_value=None), \
             patch("src.pattern_analysis.analyze_agent_patterns",
                   return_value={"anomalies": []}):
            from src.mcp_handlers.observability.handlers import handle_detect_anomalies
            result = await handle_detect_anomalies({})

        assert parse_result(result)["scan"]["filters"] == {
            "anomaly_types": ["risk_spike", "coherence_drop"],
            "min_severity": "medium",
        }

    @pytest.mark.asyncio
    async def test_caller_supplied_agent_ids_are_not_capped(self):
        from src.mcp_handlers.observability.handlers import DEFAULT_ANOMALY_SCAN_CAP

        ids = [f"aaaaaaaa-bbbb-cccc-dddd-{i:012d}" for i in range(DEFAULT_ANOMALY_SCAN_CAP + 3)]
        server = _build_mock_server(agent_ids=ids)
        with patch(_PATCH_ANALYTICS_SERVER, server), \
             patch(_PATCH_CTX, return_value=None), \
             patch("src.pattern_analysis.analyze_agent_patterns",
                   return_value={"anomalies": []}):
            from src.mcp_handlers.observability.handlers import handle_detect_anomalies
            result = await handle_detect_anomalies({"agent_ids": ids})

        scan = parse_result(result)["scan"]
        assert scan["selection"] == "caller_supplied"
        assert scan["agents_scanned"] == len(ids)
        # The cap describes the default selection only, so it is not reported here.
        assert "scan_cap" not in scan and "truncated" not in scan

    @pytest.mark.asyncio
    async def test_agents_skipped_for_no_activity_are_counted(self):
        active = "aaaaaaaa-bbbb-cccc-dddd-111111111111"
        idle = "aaaaaaaa-bbbb-cccc-dddd-222222222222"
        metadata = {
            active: _make_metadata(active, total_updates=5),
            idle: _make_metadata(idle, total_updates=0),
        }
        server = _build_mock_server(agent_ids=[active, idle], metadata_dict=metadata)
        with patch(_PATCH_ANALYTICS_SERVER, server), \
             patch(_PATCH_CTX, return_value=None), \
             patch("src.pattern_analysis.analyze_agent_patterns",
                   return_value={"anomalies": []}):
            from src.mcp_handlers.observability.handlers import handle_detect_anomalies
            result = await handle_detect_anomalies({})

        scan = parse_result(result)["scan"]
        assert scan["agents_scanned"] == 2
        assert scan["agents_skipped_no_activity"] == 1

    def test_the_schema_does_not_advertise_a_limit_for_anomalies(self):
        """The two machine-readable statements of the contract must agree.

        The original defect was one saying yes and the other saying nothing:
        the `limit` description named `anomalies` while ACTION_FIELDS declared
        no fields for it, and the handler read neither. (ACTION_FIELDS now
        declares agent_ids, which the handler does read.)
        """
        from src.mcp_handlers.schemas.observability import ObserveParams

        assert "limit" not in ObserveParams.ACTION_FIELDS["anomalies"]
        description = ObserveParams.model_fields["limit"].description
        applies_to = description.split(").", 1)[0]
        assert "anomalies" not in applies_to, (
            f"limit still advertises itself for anomalies: {applies_to!r}"
        )

    @pytest.mark.asyncio
    async def test_audit_writes_per_agent_fanout(self):
        """Each detected anomaly writes its own audit entry with the affected
        agent_id — not a single batch entry with agent_id='system'.

        Regression guard for the PPV pipeline: the Schmidt-proposal figure
        and future v7 correlation work join audit.events.agent_id against
        lifecycle_paused. The prior batched-write shape collapsed every
        anomaly into one `agent_id='system'` row and truncated details at 10.
        """
        ids = [
            "aaaaaaaa-bbbb-cccc-dddd-000000000001",
            "aaaaaaaa-bbbb-cccc-dddd-000000000002",
            "aaaaaaaa-bbbb-cccc-dddd-000000000003",
        ]
        server = _build_mock_server(agent_ids=ids)

        # Fresh anomaly dicts per call — handlers.py mutates anomaly["agent_id"]
        # in-place (line ~581), so a shared dict would get overwritten.
        # Types must match the filter accepted by the handler (risk_spike /
        # coherence_drop).
        def patterns_side_effect(*_args, **_kwargs):
            return {
                "anomalies": [
                    {"type": "risk_spike", "severity": "high",
                     "description": "spike 1"},
                    {"type": "risk_spike", "severity": "high",
                     "description": "spike 2"},
                    {"type": "coherence_drop", "severity": "high",
                     "description": "drop 1"},
                    {"type": "coherence_drop", "severity": "high",
                     "description": "drop 2"},
                ]
            }

        from src.audit_log import AuditEntry

        written: list[AuditEntry] = []

        with patch(_PATCH_ANALYTICS_SERVER, server), \
             patch(_PATCH_CTX, return_value=None), \
             patch(
                 "src.pattern_analysis.analyze_agent_patterns",
                 side_effect=patterns_side_effect,
             ), \
             patch("src.event_detector.event_detector.record_event",
                   side_effect=lambda ev: ev), \
             patch("src.audit_log.audit_logger._write_entry",
                   side_effect=lambda entry: written.append(entry)):
            from src.mcp_handlers.observability.handlers import handle_detect_anomalies
            result = await handle_detect_anomalies({})

        data = parse_result(result)
        assert data["success"] is True
        assert data["summary"]["total_anomalies"] == 12  # 3 agents × 4

        # One audit entry per anomaly — no truncation at 10.
        assert len(written) == 12, f"expected 12 fan-out entries, got {len(written)}"

        # Every entry carries the real affected agent_id, not 'system'.
        assert all(e.event_type == "anomaly_detected" for e in written)
        assert all(e.agent_id in ids for e in written), (
            f"audit entries must carry the affected agent_id: "
            f"{[e.agent_id for e in written]}"
        )
        assert not any(e.agent_id == "system" for e in written)

        # Each entry's details describe a single anomaly (not a list).
        for e in written:
            assert "type" in e.details
            assert "severity" in e.details
            assert "anomalies" not in e.details, (
                "details should be per-anomaly, not a batch list"
            )

    @pytest.mark.asyncio
    async def test_specific_agent_ids(self):
        """Scan only specified agent_ids."""
        id1 = "aaaaaaaa-bbbb-cccc-dddd-111111111111"
        id2 = "aaaaaaaa-bbbb-cccc-dddd-222222222222"
        server = _build_mock_server(agent_ids=[id1, id2])

        with patch(_PATCH_ANALYTICS_SERVER, server), \
             patch(_PATCH_CTX, return_value=None), \
             patch(
                 "src.pattern_analysis.analyze_agent_patterns",
                 return_value={"anomalies": []},
             ):
            from src.mcp_handlers.observability.handlers import handle_detect_anomalies
            result = await handle_detect_anomalies({"agent_ids": [id1]})

        data = parse_result(result)
        assert data["success"] is True

    @pytest.mark.asyncio
    async def test_no_active_agents(self):
        """No active agents -> empty anomalies."""
        server = _build_mock_server()

        with patch(_PATCH_ANALYTICS_SERVER, server), \
             patch(_PATCH_CTX, return_value=None):
            from src.mcp_handlers.observability.handlers import handle_detect_anomalies
            result = await handle_detect_anomalies({})

        data = parse_result(result)
        assert data["success"] is True
        assert data["summary"]["total_anomalies"] == 0

    @pytest.mark.asyncio
    async def test_anomaly_type_filtering(self):
        """Only anomalies matching requested types are returned."""
        id1 = "aaaaaaaa-bbbb-cccc-dddd-111111111111"
        server = _build_mock_server(agent_ids=[id1])

        anomaly_data = {
            "anomalies": [
                {"type": "risk_spike", "severity": "high", "description": "Risk spiked"},
                {"type": "coherence_drop", "severity": "high", "description": "Coherence dropped"},
            ]
        }

        with patch(_PATCH_ANALYTICS_SERVER, server), \
             patch(_PATCH_CTX, return_value=None), \
             patch(
                 "src.pattern_analysis.analyze_agent_patterns",
                 return_value=anomaly_data,
             ):
            from src.mcp_handlers.observability.handlers import handle_detect_anomalies
            result = await handle_detect_anomalies({
                "anomaly_types": ["risk_spike"],
                "min_severity": "low",
            })

        data = parse_result(result)
        assert data["success"] is True
        # Only risk_spike should pass
        assert data["summary"]["total_anomalies"] == 1
        assert data["summary"]["by_type"].get("risk_spike", 0) == 1

    @pytest.mark.asyncio
    async def test_anomalies_sorted_by_severity(self):
        """Anomalies should be sorted high -> medium -> low."""
        id1 = "aaaaaaaa-bbbb-cccc-dddd-111111111111"
        server = _build_mock_server(agent_ids=[id1])

        anomaly_data = {
            "anomalies": [
                {"type": "risk_spike", "severity": "low", "description": "Low"},
                {"type": "risk_spike", "severity": "high", "description": "High"},
                {"type": "risk_spike", "severity": "medium", "description": "Medium"},
            ]
        }

        with patch(_PATCH_ANALYTICS_SERVER, server), \
             patch(_PATCH_CTX, return_value=None), \
             patch(
                 "src.pattern_analysis.analyze_agent_patterns",
                 return_value=anomaly_data,
             ):
            from src.mcp_handlers.observability.handlers import handle_detect_anomalies
            result = await handle_detect_anomalies({
                "min_severity": "low",
            })

        data = parse_result(result)
        assert data["success"] is True
        severities = [a["severity"] for a in data["anomalies"]]
        # High should be first
        assert severities[0] == "high"

    @pytest.mark.asyncio
    async def test_monitor_loaded_from_persisted_state(self):
        """When monitor is not in memory, load from persisted state."""
        id1 = "aaaaaaaa-bbbb-cccc-dddd-111111111111"
        # Server with metadata but no in-memory monitor
        metadata = {id1: _make_metadata(id1)}
        server = _build_mock_server(metadata_dict=metadata)
        # Simulate persisted state being found
        server.load_monitor_state = MagicMock(return_value=_make_state())

        with patch(_PATCH_ANALYTICS_SERVER, server), \
             patch(_PATCH_CTX, return_value=None), \
             patch(
                 "src.pattern_analysis.analyze_agent_patterns",
                 return_value={"anomalies": []},
             ), \
             patch("src.governance_monitor.UNITARESMonitor") as MockMonitor:
            mock_instance = _make_monitor(id1)
            MockMonitor.return_value = mock_instance
            from src.mcp_handlers.observability.handlers import handle_detect_anomalies
            result = await handle_detect_anomalies({"agent_ids": [id1]})

        data = parse_result(result)
        assert data["success"] is True

    @pytest.mark.asyncio
    async def test_exception_in_agent_processing_continues(self):
        """Exceptions in individual agent processing are caught; other agents still processed."""
        id1 = "aaaaaaaa-bbbb-cccc-dddd-111111111111"
        id2 = "aaaaaaaa-bbbb-cccc-dddd-222222222222"
        server = _build_mock_server(agent_ids=[id1, id2])

        call_count = [0]

        def _patched_analyze(monitor, include_history):
            call_count[0] += 1
            if call_count[0] == 1:
                raise RuntimeError("Boom!")
            return {"anomalies": []}

        with patch(_PATCH_ANALYTICS_SERVER, server), \
             patch(_PATCH_CTX, return_value=None), \
             patch(
                 "src.pattern_analysis.analyze_agent_patterns",
                 side_effect=_patched_analyze,
             ):
            from src.mcp_handlers.observability.handlers import handle_detect_anomalies
            result = await handle_detect_anomalies({"agent_ids": [id1, id2]})

        data = parse_result(result)
        assert data["success"] is True

    @pytest.mark.asyncio
    async def test_dedup_suppresses_repeated_audit_writes(self):
        """Calling detect_anomalies twice with the same condition should write to audit only once."""
        id1 = "aaaaaaaa-bbbb-cccc-dddd-111111111111"
        server = _build_mock_server(agent_ids=[id1])

        anomaly_data = {
            "anomalies": [
                {"type": "risk_spike", "severity": "medium", "description": "Risk spiked"},
            ]
        }

        with patch(_PATCH_ANALYTICS_SERVER, server), \
             patch(_PATCH_CTX, return_value=None), \
             patch(
                 "src.pattern_analysis.analyze_agent_patterns",
                 return_value=anomaly_data,
             ), \
             patch("src.audit_log.audit_logger") as mock_audit:
            from src.mcp_handlers.observability.handlers import handle_detect_anomalies

            # First call — anomaly is new, should write audit entry
            result1 = await handle_detect_anomalies({})
            data1 = parse_result(result1)
            assert data1["success"] is True
            assert data1["summary"]["total_anomalies"] == 1
            first_audit_count = mock_audit._write_entry.call_count

            # Second call — same fingerprint within dedup window, no new audit write
            result2 = await handle_detect_anomalies({})
            data2 = parse_result(result2)
            assert data2["success"] is True
            # Response still shows all current anomalies
            assert data2["summary"]["total_anomalies"] == 1
            # Audit write count should not have increased
            assert mock_audit._write_entry.call_count == first_audit_count

    @pytest.mark.asyncio
    async def test_anomaly_event_payload_includes_agent_name_and_message(self):
        """Anomaly broadcast payloads carry display data for Discord embeds."""
        id1 = "aaaaaaaa-bbbb-cccc-dddd-111111111111"
        metadata = {id1: _make_metadata(id1, label="Iris")}
        server = _build_mock_server(agent_ids=[id1], metadata_dict=metadata)
        recorded = []

        anomaly_data = {
            "anomalies": [
                {
                    "type": "coherence_drop",
                    "severity": "high",
                    "description": "Coherence dropped from 0.48 to 0.36 (0.12 change)",
                },
            ]
        }

        with patch(_PATCH_ANALYTICS_SERVER, server), \
             patch(_PATCH_CTX, return_value=None), \
             patch(
                 "src.pattern_analysis.analyze_agent_patterns",
                 return_value=anomaly_data,
             ), \
             patch(
                 "src.event_detector.event_detector.record_event",
                 side_effect=lambda event: recorded.append(event) or event,
             ), \
             patch("src.audit_log.audit_logger"):
            from src.mcp_handlers.observability.handlers import handle_detect_anomalies
            result = await handle_detect_anomalies({"agent_ids": [id1]})

        data = parse_result(result)
        assert data["success"] is True
        assert recorded
        assert recorded[0]["agent_id"] == id1
        assert recorded[0]["agent_name"] == "Iris"
        assert recorded[0]["message"] == (
            "Iris: Coherence dropped from 0.48 to 0.36 (0.12 change)"
        )

    @pytest.mark.asyncio
    async def test_does_not_force_full_metadata_reload(self):
        """Regression: handle_detect_anomalies MUST NOT call load_metadata_async
        with force=True. Same anti-pattern as handle_aggregate_metrics; see
        Wave 0 follow-up to PR #348."""
        id1 = "aaaaaaaa-bbbb-cccc-dddd-111111111111"
        server = _build_mock_server(agent_ids=[id1])

        with patch(_PATCH_ANALYTICS_SERVER, server), \
             patch(_PATCH_CTX, return_value=None), \
             patch(
                 "src.pattern_analysis.analyze_agent_patterns",
                 return_value={"anomalies": []},
             ):
            from src.mcp_handlers.observability.handlers import handle_detect_anomalies
            await handle_detect_anomalies({})

        for call in server.load_metadata_async.await_args_list:
            assert call.kwargs.get("force", False) is False, (
                f"handle_detect_anomalies called load_metadata_async with "
                f"force=True (kwargs={call.kwargs})"
            )
            for arg in call.args:
                assert arg is not True, (
                    f"handle_detect_anomalies called load_metadata_async "
                    f"with positional True (args={call.args})"
                )


# ---------------------------------------------------------------------------
# handle_aggregate_metrics
# ---------------------------------------------------------------------------

class _FakeAggregateConn:
    """Routes the queries handle_aggregate_metrics issues to canned rows.

    The handler issues:
      1. epoch lookup (fetchrow)
      2. state rollup (fetchrow)        — fields: total_agents, agents_with_data, ...
      3. paused_now (fetchval)          — count of core.agents WHERE status='paused',
                                          computed outside the active and waiting scope
      4. total_updates (fetchval)
      5. pauses_this_epoch (fetchval)   — lifecycle_paused count
      6. proceed_this_epoch (fetchval)  — trajectory_validated count
      7. verdict distribution (fetch)
    """

    def __init__(
        self,
        *,
        epoch: int = 3,
        epoch_started_at=None,
        state_row=None,
        total_updates: int = 0,
        paused_now: int = 0,
        pauses_this_epoch: int = 0,
        proceed_this_epoch: int = 0,
        verdict_rows=None,
    ):
        from datetime import datetime, timezone
        self._epoch = epoch
        self._epoch_started_at = epoch_started_at or datetime(
            2026, 4, 27, tzinfo=timezone.utc
        )
        self._state_row = state_row or {
            "total_agents": 0,
            "agents_with_data": 0,
            "mean_risk_score": 0.0,
            "mean_coherence": 0.0,
            "healthy": 0,
            "moderate": 0,
            "critical": 0,
            "unknown_health": 0,
            "paused_now": 0,
            "staleness_oldest_seconds": 0,
            "staleness_newest_seconds": 0,
        }
        self._total_updates = total_updates
        self._paused_now = paused_now
        self._pauses_this_epoch = pauses_this_epoch
        self._proceed_this_epoch = proceed_this_epoch
        self._verdict_rows = verdict_rows or []
        # captured args so tests can assert scoping
        self.fetchrow_calls = []
        self.fetchval_calls = []
        self.fetch_calls = []

    async def fetchrow(self, sql, *args):
        self.fetchrow_calls.append((sql, args))
        if "core.epochs" in sql:
            return {
                "epoch": self._epoch,
                "started_at": self._epoch_started_at,
            }
        # state rollup
        return self._state_row

    async def fetchval(self, sql, *args):
        self.fetchval_calls.append((sql, args))
        if "metadata->>'total_updates'" in sql or "total_updates" in sql:
            return self._total_updates
        if "core.agents" in sql and "status = 'paused'" in sql:
            return self._paused_now
        if "lifecycle_paused" in sql:
            return self._pauses_this_epoch
        if "trajectory_validated" in sql:
            return self._proceed_this_epoch
        return 0

    async def fetch(self, sql, *args):
        self.fetch_calls.append((sql, args))
        return self._verdict_rows


class _FakeAcquire:
    def __init__(self, conn):
        self._conn = conn

    async def __aenter__(self):
        return self._conn

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _FakeDB:
    def __init__(self, conn):
        self._conn = conn

    def acquire(self):
        return _FakeAcquire(self._conn)


def _patch_db(conn):
    """Patch get_db at its source so the in-function import resolves to fake."""
    fake_db = _FakeDB(conn)
    return patch("src.db.get_db", return_value=fake_db)


class TestHandleAggregateMetrics:
    """Tests for handle_aggregate_metrics — Postgres-canonical path.

    The handler queries core.mv_latest_agent_states, core.agents,
    core.identities.metadata, audit.events (lifecycle_paused),
    audit.outcome_events (trajectory_validated), and audit.r1_score_audit.
    These tests mock the DB connection — the prior in-memory monitor
    iteration was replaced because it produced "0 pauses" reports while
    audit.events had hundreds.
    """

    @pytest.mark.asyncio
    async def test_happy_path(self):
        conn = _FakeAggregateConn(
            state_row={
                "total_agents": 2,
                "agents_with_data": 2,
                "mean_risk_score": 0.25,
                "mean_coherence": 0.5,
                "healthy": 1,
                "moderate": 1,
                "critical": 0,
                "unknown_health": 0,
                "paused_now": 0,
                "staleness_oldest_seconds": 100,
                "staleness_newest_seconds": 10,
            },
            total_updates=137000,
            pauses_this_epoch=81,
            proceed_this_epoch=13000,
        )
        with _patch_db(conn):
            from src.mcp_handlers.observability.handlers import handle_aggregate_metrics
            result = await handle_aggregate_metrics({})

        data = parse_result(result)
        assert data["success"] is True
        agg = data["aggregate"]
        assert agg["total_agents"] == 2
        assert agg["agents_with_data"] == 2
        assert agg["mean_risk_score"] == pytest.approx(0.25)
        assert agg["mean_coherence"] == pytest.approx(0.5)
        assert agg["mean_coherence_provenance"]["health_evidence"] is False
        assert agg["total_updates"] == 137000
        # Completing a response keeps the agent and its updates in the fleet.
        state_sql = next(sql for sql, _ in conn.fetchrow_calls if "WITH scope" in sql)
        updates_sql = next(sql for sql, _ in conn.fetchval_calls if "total_updates" in sql)
        for sql in (state_sql, updates_sql):
            assert "a.status IN ('active', 'waiting_input')" in sql
        assert agg["pauses_this_epoch"] == 81
        assert agg["paused_now"] == 0
        assert agg["epoch"] == 3
        assert "as_of" in agg
        assert "staleness" in agg
        assert agg["decision_distribution"]["pause"] == 81
        assert agg["decision_distribution"]["proceed"] == 13000

    @pytest.mark.asyncio
    async def test_paused_now_counted_outside_active_scope(self):
        """Regression: paused_now must come from a dedicated count of
        status='paused' agents, NOT from a FILTER over the active-only scope
        CTE. The old code filtered `scope.status='paused'` where scope was
        `WHERE a.status='active'`, so it was structurally always 0 even while
        the fleet had paused agents.
        """
        conn = _FakeAggregateConn(
            state_row={
                "total_agents": 5,
                "agents_with_data": 5,
                "mean_risk_score": 0.3,
                "mean_coherence": 0.5,
                "healthy": 3,
                "moderate": 2,
                "critical": 0,
                "unknown_health": 0,
                # The active-scoped rollup cannot see paused agents — emulate
                # the real matview/scope behavior: zero here.
                "paused_now": 0,
                "staleness_oldest_seconds": 100,
                "staleness_newest_seconds": 10,
            },
            paused_now=4,  # dedicated count of status='paused' agents
        )
        with _patch_db(conn):
            from src.mcp_handlers.observability.handlers import handle_aggregate_metrics
            result = await handle_aggregate_metrics({})
        data = parse_result(result)
        agg = data["aggregate"]
        assert agg["paused_now"] == 4
        # The dedicated paused count query was actually issued.
        assert any(
            "core.agents" in sql and "status = 'paused'" in sql
            for sql, _ in conn.fetchval_calls
        )

    @pytest.mark.asyncio
    async def test_no_active_agents(self):
        conn = _FakeAggregateConn()  # all zeros by default
        with _patch_db(conn):
            from src.mcp_handlers.observability.handlers import handle_aggregate_metrics
            result = await handle_aggregate_metrics({})
        data = parse_result(result)
        agg = data["aggregate"]
        assert agg["total_agents"] == 0
        assert agg["agents_with_data"] == 0
        assert agg["mean_risk_score"] == 0.0
        assert agg["mean_coherence"] == 0.0
        assert agg["pauses_this_epoch"] == 0

    @pytest.mark.asyncio
    async def test_specific_agent_ids_scopes_query(self):
        """When agent_ids passed, every rollup and current-epoch distribution
        query filters by agent_ids, and scope_note documents the restriction."""
        conn = _FakeAggregateConn(
            state_row={**_FakeAggregateConn().__dict__["_state_row"], "total_agents": 1, "agents_with_data": 1},
            pauses_this_epoch=2,
            proceed_this_epoch=5,
            verdict_rows=[{"verdict": "plausible", "n": 3}],
        )
        ids = ["aaaaaaaa-bbbb-cccc-dddd-111111111111"]
        with _patch_db(conn):
            from src.mcp_handlers.observability.handlers import handle_aggregate_metrics
            result = await handle_aggregate_metrics({"agent_ids": ids})

        # First fetchrow after epoch lookup is the state rollup with the scope
        state_call = [c for c in conn.fetchrow_calls if "scope" in c[0]][0]
        assert "ANY($1::text[])" in state_call[0]
        assert state_call[1] == (ids,)

        # Pauses, proceed outcomes, and R1 verdicts must also be scoped to agent_ids
        pause_call = [c for c in conn.fetchval_calls if "lifecycle_paused" in c[0]][0]
        assert "agent_id = ANY($2::text[])" in pause_call[0]
        assert pause_call[1][1] == ids

        proceed_call = [c for c in conn.fetchval_calls if "trajectory_validated" in c[0]][0]
        assert "agent_id = ANY($2::text[])" in proceed_call[0]
        assert proceed_call[1][1] == ids

        verdict_call = [c for c in conn.fetch_calls if "r1_score_audit" in c[0]][0]
        assert "ANY($2::text[])" in verdict_call[0]
        assert verdict_call[1][1] == ids

        agg = parse_result(result)["aggregate"]
        assert agg["pauses_this_epoch"] == 2
        assert agg["decision_distribution"] == {"proceed": 5, "pause": 2, "total": 7}
        assert agg["verdict_distribution"] == {
            "safe": 3,
            "caution": 0,
            "high-risk": 0,
            "total": 3,
        }
        assert "restricted to the 1 requested agent_ids" in agg["scope_note"]

    @pytest.mark.asyncio
    async def test_ignored_window_parameters_disclosed_in_scope_note(self):
        """Passing since/until/window_hours to action='aggregate' surfaces
        ignored_parameters and a scope_note rather than silently dropping them."""
        conn = _FakeAggregateConn()
        with _patch_db(conn):
            from src.mcp_handlers.observability.handlers import handle_aggregate_metrics
            result = await handle_aggregate_metrics({"since": "1h"})

        agg = parse_result(result)["aggregate"]
        assert agg["ignored_parameters"] == ["since"]
        assert "Ignored since" in agg["scope_note"]
        assert "always summarizes the current epoch" in agg["scope_note"]

    @pytest.mark.asyncio
    async def test_health_breakdown_excluded(self):
        conn = _FakeAggregateConn()
        with _patch_db(conn):
            from src.mcp_handlers.observability.handlers import handle_aggregate_metrics
            result = await handle_aggregate_metrics({"include_health_breakdown": False})
        data = parse_result(result)
        assert "health_breakdown" not in data["aggregate"]

    @pytest.mark.asyncio
    async def test_pauses_persist_even_when_agents_freshly_loaded(self):
        """Regression: this is the load-bearing fix. The prior in-memory path
        reported pauses=0 when no agent in this process had been written-through
        since startup, despite audit.events showing real pauses. The new path
        always reads audit.events directly, so pauses surface regardless of
        process state."""
        conn = _FakeAggregateConn(
            state_row={
                "total_agents": 100,
                "agents_with_data": 0,  # nothing in matview for this scope
                "mean_risk_score": 0.0,
                "mean_coherence": 0.0,
                "healthy": 0, "moderate": 0, "critical": 0, "unknown_health": 100,
                "staleness_oldest_seconds": 0,
                "staleness_newest_seconds": 0,
            },
            paused_now=5,  # dedicated status='paused' count, independent of scope
            pauses_this_epoch=83,  # the real audit.events count from the bug report
        )
        with _patch_db(conn):
            from src.mcp_handlers.observability.handlers import handle_aggregate_metrics
            result = await handle_aggregate_metrics({})
        data = parse_result(result)
        agg = data["aggregate"]
        assert agg["pauses_this_epoch"] == 83
        assert agg["paused_now"] == 5
        assert agg["decision_distribution"]["pause"] == 83

    @pytest.mark.asyncio
    async def test_verdict_mapping_r1_to_legacy(self):
        """r1_score_audit verdicts (plausible/inconclusive/unsupported) map to
        legacy verdict_distribution keys (safe/caution/high-risk)."""
        conn = _FakeAggregateConn(
            verdict_rows=[
                {"verdict": "plausible", "n": 10},
                {"verdict": "inconclusive", "n": 4},
                {"verdict": "unsupported", "n": 1},
            ],
        )
        with _patch_db(conn):
            from src.mcp_handlers.observability.handlers import handle_aggregate_metrics
            result = await handle_aggregate_metrics({})
        v = parse_result(result)["aggregate"]["verdict_distribution"]
        assert v["safe"] == 10
        assert v["caution"] == 4
        assert v["high-risk"] == 1
        assert v["total"] == 15

    @pytest.mark.asyncio
    async def test_response_includes_freshness_metadata(self):
        """as_of, epoch, and staleness must be present so callers know the
        freshness window. The prior handler reported in-memory state as fleet
        truth with no freshness signal — that's the ontology bug being fixed."""
        conn = _FakeAggregateConn(
            state_row={
                "total_agents": 1, "agents_with_data": 1,
                "mean_risk_score": 0.3, "mean_coherence": 0.5,
                "healthy": 1, "moderate": 0, "critical": 0, "unknown_health": 0,
                "paused_now": 0,
                "staleness_oldest_seconds": 42,
                "staleness_newest_seconds": 5,
            },
        )
        with _patch_db(conn):
            from src.mcp_handlers.observability.handlers import handle_aggregate_metrics
            result = await handle_aggregate_metrics({})
        agg = parse_result(result)["aggregate"]
        assert agg["epoch"] == 3
        assert "as_of" in agg and agg["as_of"]
        assert agg["staleness"]["oldest_state_seconds"] == 42
        assert agg["staleness"]["newest_state_seconds"] == 5


# ---------------------------------------------------------------------------
# handle_observe (unified router) -- test via consolidated module
# ---------------------------------------------------------------------------

class TestHandleObserveRouter:
    """Tests for the unified handle_observe action router."""

    @pytest.mark.asyncio
    async def test_missing_action_returns_error(self):
        """No action parameter -> error listing available actions."""
        server = _build_mock_server()

        with patch(_PATCH_SERVER, server), \
             patch(_PATCH_CTX, return_value=None):
            from src.mcp_handlers.consolidated import handle_observe
            result = await handle_observe({})

        data = parse_result(result)
        assert data["success"] is False

    @pytest.mark.asyncio
    async def test_invalid_action_returns_error(self):
        """Unknown action -> error."""
        server = _build_mock_server()

        with patch(_PATCH_SERVER, server), \
             patch(_PATCH_CTX, return_value=None):
            from src.mcp_handlers.consolidated import handle_observe
            result = await handle_observe({"action": "nonexistent"})

        data = parse_result(result)
        assert data["success"] is False

    @pytest.mark.asyncio
    async def test_agent_action_delegates_to_observe_agent(self):
        """action='agent' routes to handle_observe_agent."""
        uuid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        server = _build_mock_server(agent_ids=[uuid])

        with patch(_PATCH_SERVER, server), \
             patch(_PATCH_CTX, return_value="other-caller-uuid"):
            from src.mcp_handlers.consolidated import handle_observe
            result = await handle_observe({
                "action": "agent",
                "target_agent_id": uuid,
            })

        data = parse_result(result)
        assert data["success"] is True
        assert _resolves_back(server, data["agent_id"]) == uuid

    @pytest.mark.asyncio
    async def test_aggregate_action_delegates(self):
        """action='aggregate' routes to handle_aggregate_metrics."""
        id1 = "aaaaaaaa-bbbb-cccc-dddd-111111111111"
        server = _build_mock_server(agent_ids=[id1])
        conn = _FakeAggregateConn()

        with patch(_PATCH_SERVER, server), \
             patch(_PATCH_CTX, return_value=None), \
             _patch_db(conn):
            from src.mcp_handlers.consolidated import handle_observe
            result = await handle_observe({"action": "aggregate"})

        data = parse_result(result)
        assert data["success"] is True
        assert "aggregate" in data

    @pytest.mark.asyncio
    async def test_compare_action_delegates(self):
        """action='compare' routes to handle_compare_agents."""
        id1 = "aaaaaaaa-bbbb-cccc-dddd-111111111111"
        id2 = "aaaaaaaa-bbbb-cccc-dddd-222222222222"
        server = _build_mock_server(agent_ids=[id1, id2])

        with patch(_PATCH_SERVER, server), \
             patch(_PATCH_CTX, return_value=None):
            from src.mcp_handlers.consolidated import handle_observe
            result = await handle_observe({
                "action": "compare",
                "agent_ids": [id1, id2],
            })

        data = parse_result(result)
        assert data["success"] is True
        assert "comparison" in data

    @pytest.mark.asyncio
    async def test_anomalies_action_delegates(self):
        """action='anomalies' routes to handle_detect_anomalies."""
        server = _build_mock_server()

        with patch(_PATCH_ANALYTICS_SERVER, server), \
             patch(_PATCH_CTX, return_value=None), \
             patch(
                 "src.pattern_analysis.analyze_agent_patterns",
                 return_value={"anomalies": []},
             ):
            from src.mcp_handlers.consolidated import handle_observe
            result = await handle_observe({"action": "anomalies"})

        data = parse_result(result)
        assert data["success"] is True
        assert "summary" in data


# ---------------------------------------------------------------------------
# Audit events (issue #422)
# ---------------------------------------------------------------------------

class TestHandleAuditEvents:
    """Tests for observe(action='audit_events') — issue #422."""

    @staticmethod
    def _fake_event(ts: str, agent_id: str, event_type: str = "continuity_token_deprecated_accept", **payload):
        return {
            "timestamp": ts,
            "agent_id": agent_id,
            "event_type": event_type,
            "confidence": 1.0,
            "details": payload or {},
            "event_id": f"evt-{ts}-{agent_id}",
        }

    @staticmethod
    def _fake_groups(events):
        """Derive the window aggregate the DB would return for these events.

        The handler now summarises the window via aggregate_audit_events_async
        instead of iterating the LIMIT-ed page, so tests must supply both. Pass
        a SMALLER event list than the group counts to simulate a truncated page
        -- that divergence is the bug these aggregates exist to prevent.
        """
        groups: dict = {}
        for e in events:
            key = (e["agent_id"], e["event_type"])
            g = groups.setdefault(key, {
                "agent_id": e["agent_id"],
                "event_type": e["event_type"],
                "count": 0,
                "first_ts": e["timestamp"],
                "last_ts": e["timestamp"],
            })
            g["count"] += 1
            g["first_ts"] = min(g["first_ts"], e["timestamp"])
            g["last_ts"] = max(g["last_ts"], e["timestamp"])
        return list(groups.values())

    @pytest.mark.asyncio
    async def test_missing_event_type_returns_error(self):
        from src.mcp_handlers.observability.handlers import handle_audit_events
        result = await handle_audit_events({})
        data = parse_result(result)
        assert data["success"] is False
        assert "event_type" in data.get("error", "").lower()
        assert data["next_step"].startswith("Retry observe(action='audit_events')")
        assert data["safe_options"]
        assert data["recovery"]["required_one_of"] == ["event_type", "event_types"]

    @pytest.mark.asyncio
    async def test_shorthand_window_resolves_correctly(self):
        """'14d' → start_time exactly 14 days ago (UTC)."""
        captured: Dict[str, Any] = {}

        async def fake_query(**kwargs):
            captured.update(kwargs)
            return []

        async def fake_aggregate(**kwargs):
            return self._fake_groups(await fake_query())

        with patch("src.audit_db.query_audit_events_async", new=fake_query), \
             patch("src.audit_db.aggregate_audit_events_async", new=fake_aggregate):
            from src.mcp_handlers.observability.handlers import handle_audit_events
            result = await handle_audit_events({
                "event_type": "continuity_token_deprecated_accept",
                "since": "14d",
            })

        from datetime import datetime, timezone, timedelta
        start = datetime.fromisoformat(captured["start_time"])
        expected = datetime.now(timezone.utc) - timedelta(days=14)
        # Allow small drift between the call and now()
        assert abs((start - expected).total_seconds()) < 5
        assert captured["event_type"] == "continuity_token_deprecated_accept"
        data = parse_result(result)
        assert data["success"] is True
        assert data["total_emits"] == 0
        assert data["raw_row_count"] == 0

    @pytest.mark.asyncio
    async def test_negative_shorthand_rejected(self):
        """`since='-14d'` would silently query a future window — reject."""
        from src.mcp_handlers.observability.handlers import handle_audit_events
        result = await handle_audit_events({"event_type": "x", "since": "-14d"})
        data = parse_result(result)
        assert data["success"] is False
        assert "negative" in data.get("error", "").lower()

    @pytest.mark.asyncio
    async def test_default_window_is_seven_days(self):
        """Default since= → 7d window (matches primary grace-window use case)."""
        captured: Dict[str, Any] = {}

        async def fake_query(**kwargs):
            captured.update(kwargs)
            return []

        async def fake_aggregate(**kwargs):
            return self._fake_groups(await fake_query())

        with patch("src.audit_db.query_audit_events_async", new=fake_query), \
             patch("src.audit_db.aggregate_audit_events_async", new=fake_aggregate):
            from src.mcp_handlers.observability.handlers import handle_audit_events
            result = await handle_audit_events({"event_type": "x"})

        from datetime import datetime, timezone, timedelta
        start = datetime.fromisoformat(captured["start_time"])
        expected = datetime.now(timezone.utc) - timedelta(days=7)
        assert abs((start - expected).total_seconds()) < 5
        data = parse_result(result)
        assert data["window"]["defaulted"] is True

    @pytest.mark.asyncio
    async def test_event_types_wins_when_both_provided(self):
        """When both event_type and event_types are passed, event_types wins.

        The response payload echoes the *effective* filter, not the raw inputs,
        so callers see what was actually queried.
        """
        captured: Dict[str, Any] = {}

        async def fake_query(**kwargs):
            captured.update(kwargs)
            return []

        async def fake_aggregate(**kwargs):
            return self._fake_groups(await fake_query())

        with patch("src.audit_db.query_audit_events_async", new=fake_query), \
             patch("src.audit_db.aggregate_audit_events_async", new=fake_aggregate):
            from src.mcp_handlers.observability.handlers import handle_audit_events
            result = await handle_audit_events({
                "event_type": "foo",
                "event_types": ["bar", "baz"],
                "since": "7d",
            })

        assert captured["event_type"] is None
        assert captured["event_types"] == ["bar", "baz"]
        data = parse_result(result)
        assert data["event_type"] is None
        assert data["event_types"] == ["bar", "baz"]

    @pytest.mark.asyncio
    async def test_grouping_by_agent(self):
        events = [
            self._fake_event("2026-05-19T10:00:00+00:00", "real-agent-uuid-1"),
            self._fake_event("2026-05-19T11:00:00+00:00", "real-agent-uuid-1"),
            self._fake_event("2026-05-19T12:00:00+00:00", "Test_Agent_S9"),
        ]

        async def fake_query(**kwargs):
            return events

        async def fake_aggregate(**kwargs):
            return self._fake_groups(await fake_query())

        with patch("src.audit_db.query_audit_events_async", new=fake_query), \
             patch("src.audit_db.aggregate_audit_events_async", new=fake_aggregate):
            from src.mcp_handlers.observability.handlers import handle_audit_events
            result = await handle_audit_events({
                "event_type": "continuity_token_deprecated_accept",
                "since": "7d",
            })

        data = parse_result(result)
        assert data["success"] is True
        assert data["raw_row_count"] == 3
        assert data["total_emits"] == 3  # include_test_fixtures default True
        assert data["test_fixture_emits"] == 1
        assert data["by_agent_id"] == {"real-agent-uuid-1": 2, "Test_Agent_S9": 1}
        assert data["first_ts"] == "2026-05-19T10:00:00+00:00"
        assert data["last_ts"] == "2026-05-19T12:00:00+00:00"

    @pytest.mark.asyncio
    async def test_exclude_test_fixtures(self):
        # Mixed-case `test_` prefix variants verified against live audit.events
        # 2026-05-20 — handler should catch all of them.
        events = [
            self._fake_event("2026-05-19T10:00:00+00:00", "real-agent-uuid-1"),
            self._fake_event("2026-05-19T11:00:00+00:00", "Test_Agent_S9"),       # title case
            self._fake_event("2026-05-19T12:00:00+00:00", "test_agent"),         # lowercase
            self._fake_event("2026-05-19T13:00:00+00:00", "test_stress"),        # lowercase variant
        ]

        async def fake_query(**kwargs):
            return events

        async def fake_aggregate(**kwargs):
            return self._fake_groups(await fake_query())

        with patch("src.audit_db.query_audit_events_async", new=fake_query), \
             patch("src.audit_db.aggregate_audit_events_async", new=fake_aggregate):
            from src.mcp_handlers.observability.handlers import handle_audit_events
            result = await handle_audit_events({
                "event_type": "continuity_token_deprecated_accept",
                "since": "7d",
                "include_test_fixtures": False,
            })

        data = parse_result(result)
        assert data["raw_row_count"] == 4
        assert data["total_emits"] == 1
        assert data["test_fixture_emits"] == 3
        for tid in ("Test_Agent_S9", "test_agent", "test_stress"):
            assert tid not in data["by_agent_id"]

    @pytest.mark.asyncio
    async def test_include_events_payload(self):
        events = [self._fake_event("2026-05-19T10:00:00+00:00", "agent-1", caller_channel="rest")]

        async def fake_query(**kwargs):
            return events

        async def fake_aggregate(**kwargs):
            return self._fake_groups(await fake_query())

        with patch("src.audit_db.query_audit_events_async", new=fake_query), \
             patch("src.audit_db.aggregate_audit_events_async", new=fake_aggregate):
            from src.mcp_handlers.observability.handlers import handle_audit_events
            result = await handle_audit_events({
                "event_type": "continuity_token_deprecated_accept",
                "since": "7d",
                "include_events": True,
            })

        data = parse_result(result)
        assert "events" in data
        assert len(data["events"]) == 1
        assert data["events"][0]["details"]["caller_channel"] == "rest"

    @pytest.mark.asyncio
    async def test_iso_window_parsing(self):
        """ISO 8601 since/until pass through unchanged."""
        captured: Dict[str, Any] = {}

        async def fake_query(**kwargs):
            captured.update(kwargs)
            return []

        async def fake_aggregate(**kwargs):
            return self._fake_groups(await fake_query())

        with patch("src.audit_db.query_audit_events_async", new=fake_query), \
             patch("src.audit_db.aggregate_audit_events_async", new=fake_aggregate):
            from src.mcp_handlers.observability.handlers import handle_audit_events
            await handle_audit_events({
                "event_type": "x",
                "since": "2026-04-24T00:00:00Z",
                "until": "2026-05-08T00:00:00Z",
            })

        from datetime import datetime
        assert datetime.fromisoformat(captured["start_time"]).isoformat().startswith("2026-04-24")
        assert datetime.fromisoformat(captured["end_time"]).isoformat().startswith("2026-05-08")

    @pytest.mark.asyncio
    async def test_limit_clamped(self):
        captured: Dict[str, Any] = {}

        async def fake_query(**kwargs):
            captured.update(kwargs)
            return []

        async def fake_aggregate(**kwargs):
            return self._fake_groups(await fake_query())

        with patch("src.audit_db.query_audit_events_async", new=fake_query), \
             patch("src.audit_db.aggregate_audit_events_async", new=fake_aggregate):
            from src.mcp_handlers.observability.handlers import handle_audit_events
            await handle_audit_events({"event_type": "x", "limit": 99999})

        assert captured["limit"] == 5000

    @pytest.mark.asyncio
    async def test_routed_through_observe(self):
        """action='audit_events' routes through the unified observe tool."""
        async def fake_query(**kwargs):
            return [self._fake_event("2026-05-19T10:00:00+00:00", "agent-1")]

        async def fake_aggregate(**kwargs):
            return self._fake_groups(await fake_query())

        with patch("src.audit_db.query_audit_events_async", new=fake_query), \
             patch("src.audit_db.aggregate_audit_events_async", new=fake_aggregate):
            from src.mcp_handlers.consolidated import handle_observe
            with patch(
                "src.mcp_handlers.context.get_context_agent_id",
                return_value="operator-agent",
            ), patch(
                "src.mcp_handlers.context.get_session_proof_origin",
                return_value="caller_asserted",
            ):
                result = await handle_observe({
                    "action": "audit_events",
                    "event_type": "continuity_token_deprecated_accept",
                    "since": "14d",
                })

        data = parse_result(result)
        assert data["success"] is True
        assert data["total_emits"] == 1

    @pytest.mark.asyncio
    async def test_caller_agent_id_not_injected_as_filter(self):
        """Regression: auto-injected `agent_id` (caller UUID) must NOT scope the
        query. The handler should ignore it and use `target_agent_id` only.

        Bug history (2026-05-20): The Pydantic AgentIdentityMixin auto-fills
        `agent_id` with the calling agent's UUID. The first cut of this handler
        read `arguments.get("agent_id")` and passed it to the audit query,
        silently scoping all results to the caller — every fleet-wide query
        returned zero rows in production despite live data being present.
        """
        captured: Dict[str, Any] = {}

        async def fake_query(**kwargs):
            captured.update(kwargs)
            return []

        async def fake_aggregate(**kwargs):
            return self._fake_groups(await fake_query())

        with patch("src.audit_db.query_audit_events_async", new=fake_query), \
             patch("src.audit_db.aggregate_audit_events_async", new=fake_aggregate):
            from src.mcp_handlers.observability.handlers import handle_audit_events
            await handle_audit_events({
                "event_type": "cross_device_call",
                "since": "1d",
                # Identity middleware-style injection: caller UUID lands here.
                "agent_id": "dafab7a3-da46-5827-9ac5-e84e71193680",
            })

        # `agent_id` must NOT be forwarded to the audit query.
        assert captured["agent_id"] is None

    @pytest.mark.asyncio
    async def test_target_agent_id_scopes_query(self):
        """`target_agent_id` is the intentional per-agent scope (not `agent_id`)."""
        captured: Dict[str, Any] = {}

        async def fake_query(**kwargs):
            captured.update(kwargs)
            return []

        async def fake_aggregate(**kwargs):
            return self._fake_groups(await fake_query())

        with patch("src.audit_db.query_audit_events_async", new=fake_query), \
             patch("src.audit_db.aggregate_audit_events_async", new=fake_aggregate):
            from src.mcp_handlers.observability.handlers import handle_audit_events
            await handle_audit_events({
                "event_type": "cross_device_call",
                "since": "1d",
                "target_agent_id": "Hermes_Gpt_5_4_20260519",
                # Identity-mixin auto-injected caller UUID; must be ignored.
                "agent_id": "dafab7a3-da46-5827-9ac5-e84e71193680",
            })

        assert captured["agent_id"] == "Hermes_Gpt_5_4_20260519"


# ---------------------------------------------------------------------------
# Outcome evidence diagnostics
# ---------------------------------------------------------------------------

    # ---- window-vs-page aggregates (regression: page-local aggregates) ----
    #
    # Aggregates used to be computed by iterating the LIMIT-ed event page. With
    # rows arriving in ascending ts order, observe(audit_events, limit=1) then
    # reported total_emits=1 and a last_ts that was the OLDEST event in the
    # window -- 24 days stale on the live server, under field names that promise
    # window-wide totals. These tests pin the page and the window apart.

    @staticmethod
    def _truncated_page_and_window():
        """One-row page (the oldest event) against a 19-row, 2-agent window."""
        page = [
            TestHandleAuditEvents._fake_event(
                "2026-07-24T20:02:24+00:00", "cron-unitares-dogfood-pulse"
            )
        ]
        window = [
            {
                "agent_id": "cron-unitares-dogfood-pulse",
                "event_type": "continuity_token_deprecated_accept",
                "count": 18,
                "first_ts": "2026-07-24T20:02:24+00:00",
                "last_ts": "2026-08-17T02:03:35+00:00",
            },
            {
                "agent_id": "cron-unitares-ablation-watchdog",
                "event_type": "continuity_token_deprecated_accept",
                "count": 1,
                "first_ts": "2026-08-01T00:00:00+00:00",
                "last_ts": "2026-08-01T00:00:00+00:00",
            },
        ]
        return page, window

    async def _run_truncated(self, **extra):
        page, window = self._truncated_page_and_window()

        async def fake_query(**kwargs):
            return page

        async def fake_aggregate(**kwargs):
            return window

        with patch("src.audit_db.query_audit_events_async", new=fake_query), \
             patch("src.audit_db.aggregate_audit_events_async", new=fake_aggregate):
            from src.mcp_handlers.observability.handlers import handle_audit_events
            args = {
                "event_type": "continuity_token_deprecated_accept",
                "since": "30d",
                "limit": 1,
            }
            args.update(extra)
            result = await handle_audit_events(args)
        return parse_result(result)

    @pytest.mark.asyncio
    async def test_total_counts_the_window_not_the_page(self):
        data = await self._run_truncated()
        assert data["total_emits"] == 19       # was 1: the page size
        assert data["raw_row_count"] == 19

    @pytest.mark.asyncio
    async def test_last_ts_is_newest_in_window_not_oldest_in_page(self):
        """The sharpest edge of the bug: ascending order made last_ts the
        oldest row, so a caller polling for recency got a stale answer that
        looked authoritative."""
        data = await self._run_truncated()
        assert data["last_ts"] == "2026-08-17T02:03:35+00:00"
        assert data["first_ts"] == "2026-07-24T20:02:24+00:00"
        assert data["last_ts"] != data["first_ts"]

    @pytest.mark.asyncio
    async def test_by_agent_id_does_not_lose_agents_outside_the_page(self):
        data = await self._run_truncated()
        assert data["by_agent_id"] == {
            "cron-unitares-dogfood-pulse": 18,
            "cron-unitares-ablation-watchdog": 1,
        }

    @pytest.mark.asyncio
    async def test_limit_reached_compares_window_to_limit(self):
        data = await self._run_truncated()
        assert data["limit_reached"] is True

    @pytest.mark.asyncio
    async def test_returned_event_count_stays_page_local(self):
        """The one field that should still describe the page."""
        data = await self._run_truncated()
        assert data["returned_event_count"] == 1
        assert data["total_emits"] == 19

    @pytest.mark.asyncio
    async def test_limit_not_reached_when_window_fits(self):
        page, window = self._truncated_page_and_window()

        async def fake_query(**kwargs):
            return page

        async def fake_aggregate(**kwargs):
            return window

        with patch("src.audit_db.query_audit_events_async", new=fake_query), \
             patch("src.audit_db.aggregate_audit_events_async", new=fake_aggregate):
            from src.mcp_handlers.observability.handlers import handle_audit_events
            result = await handle_audit_events({
                "event_type": "continuity_token_deprecated_accept",
                "since": "30d",
                "limit": 200,
            })
        assert parse_result(result)["limit_reached"] is False

    @pytest.mark.asyncio
    async def test_window_bounds_correct_across_mixed_utc_offsets(self):
        """The DB hands back datetimes; combining group bounds by ISO-string
        comparison picks the wrong one whenever offsets differ. These two
        instants are ordered OPPOSITE to their string forms."""
        from datetime import datetime, timedelta, timezone

        # 01:00 UTC
        early = datetime(2026, 5, 20, 1, 0, tzinfo=timezone.utc)
        # 20:00-06:00 == 02:00 UTC the next day: later instant, earlier string
        late = datetime(2026, 5, 19, 20, 0, tzinfo=timezone(timedelta(hours=-6)))

        assert early < late                              # chronologically
        assert early.isoformat() > late.isoformat()      # ...but not as strings

        async def fake_query(**kwargs):
            return [self._fake_event("2026-05-19T10:00:00+00:00", "agent-a")]

        async def fake_aggregate(**kwargs):
            return [
                {"agent_id": "agent-a", "event_type": "e", "count": 1,
                 "first_ts": early, "last_ts": early},
                {"agent_id": "agent-b", "event_type": "e", "count": 1,
                 "first_ts": late, "last_ts": late},
            ]

        with patch("src.audit_db.query_audit_events_async", new=fake_query), \
             patch("src.audit_db.aggregate_audit_events_async", new=fake_aggregate):
            from src.mcp_handlers.observability.handlers import handle_audit_events
            result = await handle_audit_events({
                "event_type": "e", "since": "7d", "limit": 1,
            })

        data = parse_result(result)
        # String comparison would invert both of these.
        assert data["first_ts"] == early.isoformat()
        assert data["last_ts"] == late.isoformat()
        assert data["total_emits"] == 2

    @pytest.mark.asyncio
    async def test_fixture_exclusion_applies_window_wide(self):
        """Fixtures outside the page must still be excluded from the total."""
        async def fake_query(**kwargs):
            return [self._fake_event("2026-05-19T10:00:00+00:00", "real-agent-1")]

        async def fake_aggregate(**kwargs):
            return [
                {
                    "agent_id": "real-agent-1",
                    "event_type": "continuity_token_deprecated_accept",
                    "count": 5,
                    "first_ts": "2026-05-19T10:00:00+00:00",
                    "last_ts": "2026-05-20T10:00:00+00:00",
                },
                {
                    "agent_id": "Test_Agent_S9",
                    "event_type": "continuity_token_deprecated_accept",
                    "count": 7,
                    "first_ts": "2026-05-19T09:00:00+00:00",
                    "last_ts": "2026-05-21T10:00:00+00:00",
                },
            ]

        with patch("src.audit_db.query_audit_events_async", new=fake_query), \
             patch("src.audit_db.aggregate_audit_events_async", new=fake_aggregate):
            from src.mcp_handlers.observability.handlers import handle_audit_events
            result = await handle_audit_events({
                "event_type": "continuity_token_deprecated_accept",
                "since": "7d",
                "limit": 1,
                "include_test_fixtures": False,
            })

        data = parse_result(result)
        assert data["total_emits"] == 5          # fixtures removed window-wide
        assert data["test_fixture_emits"] == 7
        assert data["raw_row_count"] == 12       # before fixture filtering
        assert "Test_Agent_S9" not in data["by_agent_id"]


class _FakeOutcomeAcquire:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _FakeOutcomeEvidenceDB:
    """Serves the page query and the aggregate walk separately.

    handle_outcome_evidence issues two different queries: a LIMIT-ed page for
    the returned events, and a keyset-paginated walk for the window
    aggregates. Pass `window_rows` to make them diverge -- that divergence is
    the bug the aggregates exist to prevent. Defaults to the same rows for
    both, which is what a small window looks like.
    """

    def __init__(self, rows, window_rows=None):
        self.rows = rows
        self.window_rows = rows if window_rows is None else window_rows
        self.captured = {}
        self.aggregate_fetches = 0

    def acquire(self):
        return _FakeOutcomeAcquire(self)

    @staticmethod
    def _is_aggregate_query(sql):
        return "outcome_id) <" in sql

    async def fetch(self, sql, *args):
        if self._is_aggregate_query(sql):
            self.aggregate_fetches += 1
            self.captured["aggregate_sql"] = sql
            # Honour the keyset cursor and the requested LIMIT the way the real
            # query does, so the walk's cursor advance and its termination
            # condition are genuinely exercised rather than short-circuited.
            cursor_ts, cursor_id, requested = args[4], args[5], args[6]
            ordered = sorted(
                self.window_rows,
                key=lambda r: (r["ts"], r["outcome_id"]),
                reverse=True,
            )
            if cursor_ts is not None:
                ordered = [
                    r for r in ordered
                    if (r["ts"], r["outcome_id"]) < (cursor_ts, cursor_id)
                ]
            return ordered[:requested]
        self.captured["sql"] = sql
        self.captured["args"] = args
        return self.rows


class TestHandleOutcomeEvidence:
    @staticmethod
    def _row(
        *,
        outcome_id="outcome-1",
        agent_id="agent-1",
        outcome_type="task_completed",
        verification_source="agent_reported_tool_result",
        detail=None,
    ):
        from datetime import datetime, timezone

        return {
            "outcome_id": outcome_id,
            "ts": datetime(2026, 6, 13, 12, 0, tzinfo=timezone.utc),
            "agent_id": agent_id,
            "session_id": "sess-1",
            "outcome_type": outcome_type,
            "outcome_score": 1.0,
            "is_bad": False,
            "verification_source": verification_source,
            "detail": detail or {},
        }

    @pytest.mark.asyncio
    async def test_claim_only_task_completed_lists_low_grade_rows(self):
        rows = [
            self._row(
                outcome_id="claim-1",
                detail={"summary": "Completed the task."},
            ),
            self._row(
                outcome_id="refs-1",
                detail={"pr": 661, "commit_sha": "abc123"},
            ),
        ]
        db = _FakeOutcomeEvidenceDB(rows)

        with patch("src.db.get_db", return_value=db):
            from src.mcp_handlers.observability.handlers import handle_outcome_evidence
            result = await handle_outcome_evidence({
                "diagnostic": "claim_only_task_completed",
                "since": "7d",
            })

        data = parse_result(result)
        assert data["success"] is True
        assert data["returned_event_count"] == 1
        assert data["events"][0]["outcome_id"] == "claim-1"
        assert data["events"][0]["corroboration_grade"] == "claim_only"
        assert data["events"][0]["claim_fields"]["unverified"] == []
        # Default diagnostic scopes SQL to task_completed before Python grading.
        assert db.captured["args"][3] == "task_completed"

    @pytest.mark.asyncio
    async def test_field_verification_shows_unverified_and_verified_claims(self):
        evidence_block = {
            "pr": 124,
            "commit_sha": "def",
            "evidence": [{
                "source": "github",
                "verified": True,
                "pr": 124,
                "commit_sha": "def",
            }],
        }
        rows = [
            self._row(
                outcome_id="untrusted-pr",
                detail={"pr": 123, "commit_sha": "abc"},
            ),
            # Same evidence block, agent-attested provenance (the _row default).
            # Both the "verified" marker and the "github" source are values the
            # submitting agent wrote itself.
            self._row(
                outcome_id="self-labelled-pr",
                detail=dict(evidence_block),
            ),
            # Same block again, but recorded with server-controlled provenance.
            self._row(
                outcome_id="verified-pr",
                verification_source="external_signal",
                detail=dict(evidence_block),
            ),
        ]
        db = _FakeOutcomeEvidenceDB(rows)

        with patch("src.db.get_db", return_value=db):
            from src.mcp_handlers.observability.handlers import handle_outcome_evidence
            result = await handle_outcome_evidence({
                "diagnostic": "field_verification",
                "since": "7d",
            })

        data = parse_result(result)
        by_id = {event["outcome_id"]: event for event in data["events"]}
        assert set(by_id["untrusted-pr"]["claim_fields"]["unverified"]) == {"commit", "pr"}
        assert by_id["untrusted-pr"]["claim_fields"]["verified"] == []
        # An agent-attested row cannot verify its OWN claims by writing a
        # verified marker and a trusted source string into its detail. This
        # assertion inverted when the audit began applying the recorded
        # provenance ceiling; before that, an agent could self-label here.
        assert by_id["self-labelled-pr"]["claim_fields"]["verified"] == []
        assert set(by_id["self-labelled-pr"]["claim_fields"]["unverified"]) == {"commit", "pr"}
        # Server-controlled provenance still verifies the same claims.
        assert set(by_id["verified-pr"]["claim_fields"]["verified"]) == {"commit", "pr"}
        assert by_id["verified-pr"]["claim_fields"]["unverified"] == []

    @pytest.mark.asyncio
    async def test_audit_keeps_the_ceiling_the_write_path_applied(self):
        """A public tool-shaped report is stored at self_report_with_refs; the
        audit must not re-grade it to tool_observed with the provenance
        ceiling. A vouched row keeps the grade it was awarded."""
        rows = [
            self._row(
                outcome_id="public-tool-shaped",
                outcome_type="test_passed",
                detail={
                    "kind": "test", "tool": "pytest", "exit_code": 0,
                    "corroboration_grade": "self_report_with_refs",
                    "evidence_weight": 0.35,
                },
            ),
            self._row(
                outcome_id="vouched-server",
                outcome_type="test_passed",
                verification_source="server_observation",
                detail={
                    "kind": "test", "tool": "pytest", "exit_code": 0,
                    "corroboration_grade": "substrate_observed",
                    "evidence_weight": 0.85,
                },
            ),
            self._row(
                outcome_id="legacy-ungraded",
                outcome_type="test_passed",
                detail={"kind": "test", "tool": "pytest", "exit_code": 0},
            ),
        ]
        db = _FakeOutcomeEvidenceDB(rows)

        with patch("src.db.get_db", return_value=db):
            from src.mcp_handlers.observability.handlers import handle_outcome_evidence
            result = await handle_outcome_evidence({
                "diagnostic": "field_verification",
                "since": "7d",
            })

        data = parse_result(result)
        by_id = {event["outcome_id"]: event for event in data["events"]}
        assert by_id["public-tool-shaped"]["corroboration_grade"] == "self_report_with_refs"
        assert by_id["vouched-server"]["corroboration_grade"] == "substrate_observed"
        # No stored grade (pre-grader row): the provenance ceiling is unchanged.
        assert by_id["legacy-ungraded"]["corroboration_grade"] == "tool_observed"
        assert data["by_grade"].get("tool_observed") == 1

    @pytest.mark.asyncio
    async def test_agent_summary_flags_high_completion_low_corroboration(self):
        rows = [
            self._row(outcome_id="a1", agent_id="agent-low", detail={"summary": "Done 1"}),
            self._row(outcome_id="a2", agent_id="agent-low", detail={"summary": "Done 2"}),
            self._row(outcome_id="a3", agent_id="agent-low", detail={"summary": "Done 3"}),
            self._row(
                outcome_id="b1",
                agent_id="agent-verified",
                verification_source="external_signal",
                detail={"pr": 12, "commit_sha": "abc"},
            ),
            self._row(
                outcome_id="b2",
                agent_id="agent-verified",
                outcome_type="test_passed",
                detail={"phase5_emitter": True, "kind": "test", "tool": "pytest", "exit_code": 0},
            ),
        ]
        db = _FakeOutcomeEvidenceDB(rows)

        with patch("src.db.get_db", return_value=db):
            from src.mcp_handlers.observability.handlers import handle_outcome_evidence
            result = await handle_outcome_evidence({
                "diagnostic": "agent_summary",
                "since": "7d",
                "min_completions": 3,
            })

        data = parse_result(result)
        low = {agent["agent_id"] for agent in data["low_corroboration_agents"]}
        assert low == {"agent-low"}
        agent_low = next(a for a in data["agents"] if a["agent_id"] == "agent-low")
        assert agent_low["claim_only_task_completed"] == 3
        assert agent_low["low_corroboration"] is True
        assert "events" not in data

    @pytest.mark.asyncio
    async def test_routed_through_observe(self):
        db = _FakeOutcomeEvidenceDB([
            self._row(outcome_id="claim-1", detail={"summary": "Done"}),
        ])

        with patch("src.db.get_db", return_value=db):
            from src.mcp_handlers.consolidated import handle_observe
            with patch(
                "src.mcp_handlers.context.get_context_agent_id",
                return_value="operator-agent",
            ), patch(
                "src.mcp_handlers.context.get_session_proof_origin",
                return_value="caller_asserted",
            ):
                result = await handle_observe({
                    "action": "outcome_evidence",
                    "diagnostic": "claim_only_task_completed",
                    "since": "7d",
                })

        data = parse_result(result)
        assert data["success"] is True
        assert data["events"][0]["outcome_id"] == "claim-1"

    # ---- window-vs-page aggregates (regression) ----
    #
    # by_grade and the per-agent stats used to be derived from the LIMIT-ed
    # page, so they were a function of `limit`: raising it changed the reported
    # corroboration profile of the fleet, and low_corroboration flags fired or
    # not depending on how many rows a caller happened to ask for.

    def _window(self, n_claim, n_verified, agent="agent-w"):
        rows = []
        for i in range(n_claim):
            rows.append(self._row(
                outcome_id=f"claim-{i:03d}", agent_id=agent,
                detail={"summary": "Completed the task."},
            ))
        for i in range(n_verified):
            rows.append(self._row(
                outcome_id=f"refs-{i:03d}", agent_id=agent,
                detail={"pr": 661, "commit_sha": "abc123"},
            ))
        return rows

    @pytest.mark.asyncio
    async def test_by_grade_counts_window_not_page(self):
        page = self._window(1, 0)               # one row visible
        window = self._window(8, 4)             # twelve in the window
        db = _FakeOutcomeEvidenceDB(page, window_rows=window)

        with patch("src.db.get_db", return_value=db):
            from src.mcp_handlers.observability.handlers import handle_outcome_evidence
            result = await handle_outcome_evidence({
                "diagnostic": "agent_summary", "since": "7d", "limit": 1,
            })

        data = parse_result(result)
        assert data["raw_row_count"] == 12          # was 1: the page size
        assert sum(data["by_grade"].values()) == 12
        assert data["by_grade"]["claim_only"] == 8

    @pytest.mark.asyncio
    async def test_agent_stats_count_window_not_page(self):
        page = self._window(1, 0)
        window = self._window(8, 4)
        db = _FakeOutcomeEvidenceDB(page, window_rows=window)

        with patch("src.db.get_db", return_value=db):
            from src.mcp_handlers.observability.handlers import handle_outcome_evidence
            result = await handle_outcome_evidence({
                "diagnostic": "agent_summary", "since": "7d", "limit": 1,
            })

        agents = {a["agent_id"]: a for a in parse_result(result)["agents"]}
        assert agents["agent-w"]["total_events"] == 12
        assert agents["agent-w"]["claim_only_task_completed"] == 8

    @pytest.mark.asyncio
    async def test_low_corroboration_flag_does_not_depend_on_limit(self):
        """The sharpest consequence: a fleet-health flag that flipped with the
        caller's page size. Same window, two limits, same verdict."""
        window = self._window(9, 1)   # 90% claim_only -> low_corroboration

        verdicts = []
        for limit in (1, 500):
            page = window[:limit]
            db = _FakeOutcomeEvidenceDB(page, window_rows=window)
            with patch("src.db.get_db", return_value=db):
                from src.mcp_handlers.observability.handlers import handle_outcome_evidence
                result = await handle_outcome_evidence({
                    "diagnostic": "agent_summary", "since": "7d", "limit": limit,
                })
            data = parse_result(result)
            verdicts.append((
                data["raw_row_count"],
                [a["agent_id"] for a in data["low_corroboration_agents"]],
                data["agents"][0]["avg_evidence_weight"],
            ))

        assert verdicts[0] == verdicts[1], (
            f"limit changed the fleet verdict: {verdicts[0]} vs {verdicts[1]}"
        )

    @pytest.mark.asyncio
    async def test_returned_event_count_stays_page_local(self):
        page = self._window(2, 0)
        window = self._window(8, 4)
        db = _FakeOutcomeEvidenceDB(page, window_rows=window)

        with patch("src.db.get_db", return_value=db):
            from src.mcp_handlers.observability.handlers import handle_outcome_evidence
            result = await handle_outcome_evidence({
                "diagnostic": "claim_only_task_completed", "since": "7d", "limit": 2,
            })

        data = parse_result(result)
        assert data["returned_event_count"] == 2   # the page
        assert data["raw_row_count"] == 12         # the window
        assert data["limit_reached"] is True

    @pytest.mark.asyncio
    async def test_limit_reached_false_when_window_fits(self):
        window = self._window(3, 1)
        db = _FakeOutcomeEvidenceDB(window, window_rows=window)

        with patch("src.db.get_db", return_value=db):
            from src.mcp_handlers.observability.handlers import handle_outcome_evidence
            result = await handle_outcome_evidence({
                "diagnostic": "agent_summary", "since": "7d", "limit": 500,
            })

        assert parse_result(result)["limit_reached"] is False

    @pytest.mark.asyncio
    async def test_keyset_walk_pages_through_the_whole_window(self):
        """Exercises the cursor advance and termination with a batch size
        smaller than the window, so a broken cursor would loop or truncate."""
        window = self._window(30, 15)          # 45 rows
        db = _FakeOutcomeEvidenceDB(window[:1], window_rows=window)

        with patch("src.db.get_db", return_value=db), \
             patch(
                 "src.mcp_handlers.observability.analytics_helpers._OUTCOME_AGGREGATE_BATCH",
                 7,
             ):
            from src.mcp_handlers.observability.handlers import handle_outcome_evidence
            result = await handle_outcome_evidence({
                "diagnostic": "agent_summary", "since": "7d", "limit": 1,
            })

        data = parse_result(result)
        assert data["raw_row_count"] == 45
        assert data["by_grade"]["claim_only"] == 30
        assert db.aggregate_fetches >= 7        # 45/7 -> multiple round trips

    @pytest.mark.asyncio
    async def test_until_is_pinned_so_both_queries_see_one_snapshot(self):
        """With `until` unset the upper bound used to mean 'now', evaluated
        separately per query -- rows landing mid-call would be counted by one
        and not the other."""
        window = self._window(4, 2)
        db = _FakeOutcomeEvidenceDB(window, window_rows=window)

        with patch("src.db.get_db", return_value=db):
            from src.mcp_handlers.observability.handlers import handle_outcome_evidence
            await handle_outcome_evidence({
                "diagnostic": "agent_summary", "since": "7d",
            })

        page_until = db.captured["args"][1]
        assert page_until is not None, "upper bound must be pinned, not left as NULL/now()"

