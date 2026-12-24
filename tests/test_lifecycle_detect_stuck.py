"""
Tests for src/mcp_handlers/lifecycle.py - _detect_stuck_agents function.

Tests the pure detection logic by mocking mcp_server state and monitors.
"""

import pytest
import sys
from pathlib import Path
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch, PropertyMock
from types import SimpleNamespace

project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))


def _make_agent_meta(
    status="active",
    last_update=None,
    created_at=None,
    total_updates=5,
    tags=None,
    parent_agent_id=None,
    agent_uuid=None,
    spawn_reason=None,
):
    """Create mock agent metadata."""
    now = datetime.now(timezone.utc)
    meta = SimpleNamespace(
        status=status,
        last_update=(last_update or now).isoformat(),
        created_at=(created_at or now).isoformat(),
        total_updates=total_updates,
        tags=tags or [],
        parent_agent_id=parent_agent_id,
        agent_uuid=agent_uuid,
        spawn_reason=spawn_reason,
    )
    return meta


def _make_monitor(
    coherence=0.55,
    risk=0.3,
    void_active=False,
    void_value=0.0,
    S=0.1,
    coherence_history=None,
):
    """Create mock UNITARESMonitor."""
    state = SimpleNamespace(
        coherence=coherence,
        V=void_value,
        void_active=void_active,
        S=S,
        coherence_history=coherence_history if coherence_history is not None else [],
    )
    monitor = MagicMock()
    monitor.state = state
    monitor.get_metrics.return_value = {
        "risk_score": risk,
        "risk_score_source": "resolved",
        "mean_risk": risk,
    }
    return monitor


def _cadence_profile(now, *, first_min_ago, last_min_ago, report_count):
    return {
        "report_count": report_count,
        "first_report_at": now - timedelta(minutes=first_min_ago),
        "last_report_at": now - timedelta(minutes=last_min_ago),
    }


def _margin_info(margin="comfortable", nearest_edge=None, distance=0.5):
    return {
        "margin": margin,
        "nearest_edge": nearest_edge,
        "distance_to_edge": distance,
    }


# Patches needed for every test (lifecycle_stuck has its own mcp_server)
_PATCHES = {
    "mcp_server": "src.mcp_handlers.lifecycle.stuck.mcp_server",
    "recovery_margin": "src.mcp_handlers.lifecycle.stuck.compute_recovery_margin",
}


class TestDetectStuckAgentsEmpty:

    @patch(_PATCHES["mcp_server"])
    def test_no_agents_returns_empty(self, mock_server):
        mock_server.agent_metadata = {}
        from src.mcp_handlers.lifecycle.stuck import _detect_stuck_agents
        result = _detect_stuck_agents()
        assert result == []


class TestDetectStuckAgentsFiltering:

    @patch(_PATCHES["mcp_server"])
    def test_archived_agents_skipped(self, mock_server):
        mock_server.agent_metadata = {
            "a1": _make_agent_meta(status="archived"),
        }
        from src.mcp_handlers.lifecycle.stuck import _detect_stuck_agents
        result = _detect_stuck_agents()
        assert result == []

    @patch(_PATCHES["mcp_server"])
    def test_deleted_agents_skipped(self, mock_server):
        mock_server.agent_metadata = {
            "a1": _make_agent_meta(status="deleted"),
        }
        from src.mcp_handlers.lifecycle.stuck import _detect_stuck_agents
        result = _detect_stuck_agents()
        assert result == []

    @patch(_PATCHES["mcp_server"])
    def test_non_active_agents_skipped(self, mock_server):
        mock_server.agent_metadata = {
            "a1": _make_agent_meta(status="paused"),
        }
        from src.mcp_handlers.lifecycle.stuck import _detect_stuck_agents
        result = _detect_stuck_agents()
        assert result == []

    @patch(_PATCHES["mcp_server"])
    def test_autonomous_agents_skipped(self, mock_server):
        old_time = datetime.now(timezone.utc) - timedelta(hours=2)
        mock_server.agent_metadata = {
            "lumen": _make_agent_meta(last_update=old_time, tags=["autonomous"]),
        }
        from src.mcp_handlers.lifecycle.stuck import _detect_stuck_agents
        result = _detect_stuck_agents()
        assert result == []

    @patch(_PATCHES["mcp_server"])
    def test_embodied_agents_skipped(self, mock_server):
        old_time = datetime.now(timezone.utc) - timedelta(hours=2)
        mock_server.agent_metadata = {
            "creature": _make_agent_meta(last_update=old_time, tags=["embodied"]),
        }
        from src.mcp_handlers.lifecycle.stuck import _detect_stuck_agents
        result = _detect_stuck_agents()
        assert result == []

    @patch(_PATCHES["mcp_server"])
    def test_anima_tag_skipped(self, mock_server):
        old_time = datetime.now(timezone.utc) - timedelta(hours=2)
        mock_server.agent_metadata = {
            "x": _make_agent_meta(last_update=old_time, tags=["anima"]),
        }
        from src.mcp_handlers.lifecycle.stuck import _detect_stuck_agents
        result = _detect_stuck_agents()
        assert result == []

    @patch(_PATCHES["mcp_server"])
    def test_low_update_count_skipped(self, mock_server):
        old_time = datetime.now(timezone.utc) - timedelta(hours=2)
        mock_server.agent_metadata = {
            "a1": _make_agent_meta(last_update=old_time, total_updates=0),
        }
        from src.mcp_handlers.lifecycle.stuck import _detect_stuck_agents
        result = _detect_stuck_agents(min_updates=1)
        assert result == []

    @patch(_PATCHES["mcp_server"])
    def test_custom_min_updates(self, mock_server):
        old_time = datetime.now(timezone.utc) - timedelta(hours=2)
        mock_server.agent_metadata = {
            "a1": _make_agent_meta(last_update=old_time, total_updates=3),
        }
        mock_server.monitors = {}
        mock_server.load_monitor_state.return_value = None
        from src.mcp_handlers.lifecycle.stuck import _detect_stuck_agents
        result = _detect_stuck_agents(min_updates=5)
        assert result == []


class TestDetectStuckAgentsTimeout:

    @patch(_PATCHES["mcp_server"])
    def test_no_monitor_no_stuck(self, mock_server):
        """Agent with no monitor state is NOT flagged as stuck (can't determine margin)."""
        old_time = datetime.now(timezone.utc) - timedelta(minutes=45)
        mock_server.agent_metadata = {
            "a1": _make_agent_meta(last_update=old_time),
        }
        mock_server.monitors = {}
        mock_server.load_monitor_state.return_value = None

        from src.mcp_handlers.lifecycle.stuck import _detect_stuck_agents
        result = _detect_stuck_agents(max_age_minutes=30)
        # Without margin info, we can't determine if agent is stuck
        # Inactivity alone does NOT mean stuck
        assert len(result) == 0

    @patch(_PATCHES["mcp_server"])
    def test_recent_agent_not_stuck(self, mock_server):
        """Agent with recent update is not stuck."""
        recent = datetime.now(timezone.utc) - timedelta(minutes=5)
        mock_server.agent_metadata = {
            "a1": _make_agent_meta(last_update=recent),
        }
        mock_server.monitors = {}
        mock_server.load_monitor_state.return_value = None

        from src.mcp_handlers.lifecycle.stuck import _detect_stuck_agents
        result = _detect_stuck_agents(max_age_minutes=30)
        assert result == []

    @patch(_PATCHES["recovery_margin"])
    @patch(_PATCHES["mcp_server"])
    def test_comfortable_margin_not_stuck(self, mock_server, mock_margin):
        """Agent past max_age with comfortable margin → NOT stuck (inactivity ≠ stuck)."""
        old_time = datetime.now(timezone.utc) - timedelta(minutes=45)
        mock_server.agent_metadata = {
            "a1": _make_agent_meta(last_update=old_time),
        }
        monitor = _make_monitor()
        mock_server.monitors = {"a1": monitor}
        mock_margin.return_value = _margin_info("comfortable")

        from src.mcp_handlers.lifecycle.stuck import _detect_stuck_agents
        result = _detect_stuck_agents(max_age_minutes=30, include_pattern_detection=False)
        # Inactivity alone does NOT mean stuck - comfortable margin means healthy
        assert len(result) == 0


class TestDetectStuckAgentsMarginBased:

    @patch(_PATCHES["recovery_margin"])
    @patch(_PATCHES["mcp_server"])
    def test_critical_margin_timeout(self, mock_server, mock_margin):
        """Critical margin + timeout → critical_margin_timeout."""
        old_time = datetime.now(timezone.utc) - timedelta(minutes=10)
        mock_server.agent_metadata = {
            "a1": _make_agent_meta(last_update=old_time),
        }
        monitor = _make_monitor(risk=0.8, coherence=0.42)
        mock_server.monitors = {"a1": monitor}
        mock_margin.return_value = _margin_info(
            "critical", nearest_edge="risk", distance=0.02
        )

        from src.mcp_handlers.lifecycle.stuck import _detect_stuck_agents
        result = _detect_stuck_agents(
            critical_margin_timeout_minutes=5,
            include_pattern_detection=False,
        )
        assert len(result) == 1
        assert result[0]["reason"] == "critical_margin_timeout"
        assert result[0]["margin"] == "critical"
        assert result[0]["nearest_edge"] == "risk"

    @patch(_PATCHES["recovery_margin"])
    @patch(_PATCHES["mcp_server"])
    def test_critical_margin_below_timeout_not_stuck(self, mock_server, mock_margin):
        """Critical margin but within timeout → not stuck."""
        recent = datetime.now(timezone.utc) - timedelta(minutes=3)
        mock_server.agent_metadata = {
            "a1": _make_agent_meta(last_update=recent),
        }
        monitor = _make_monitor(risk=0.8)
        mock_server.monitors = {"a1": monitor}
        mock_margin.return_value = _margin_info("critical")

        from src.mcp_handlers.lifecycle.stuck import _detect_stuck_agents
        result = _detect_stuck_agents(
            critical_margin_timeout_minutes=5,
            max_age_minutes=30,
            include_pattern_detection=False,
        )
        assert result == []

    @patch(_PATCHES["recovery_margin"])
    @patch(_PATCHES["mcp_server"])
    def test_tight_margin_timeout(self, mock_server, mock_margin):
        """Tight margin + inactivity + degraded state → tight_margin_timeout."""
        old_time = datetime.now(timezone.utc) - timedelta(minutes=90)
        mock_server.agent_metadata = {
            "a1": _make_agent_meta(last_update=old_time, total_updates=100),
        }
        # Use degraded metrics (risk > 0.45) so the stuck check fires
        monitor = _make_monitor(risk=0.5, coherence=0.45)
        mock_server.monitors = {"a1": monitor}
        mock_margin.return_value = _margin_info(
            "tight", nearest_edge="risk_score", distance=0.08
        )

        from src.mcp_handlers.lifecycle.stuck import _detect_stuck_agents
        result = _detect_stuck_agents(
            tight_margin_timeout_minutes=15,
            max_age_minutes=30,
            include_pattern_detection=False,
        )
        assert len(result) == 1
        assert result[0]["reason"] == "tight_margin_timeout"
        assert result[0]["margin"] == "tight"

    @patch(_PATCHES["recovery_margin"])
    @patch(_PATCHES["mcp_server"])
    def test_tight_margin_below_timeout_not_stuck(self, mock_server, mock_margin):
        """Tight margin within timeout → not stuck."""
        recent = datetime.now(timezone.utc) - timedelta(minutes=10)
        mock_server.agent_metadata = {
            "a1": _make_agent_meta(last_update=recent),
        }
        monitor = _make_monitor()
        mock_server.monitors = {"a1": monitor}
        mock_margin.return_value = _margin_info("tight")

        from src.mcp_handlers.lifecycle.stuck import _detect_stuck_agents
        result = _detect_stuck_agents(
            tight_margin_timeout_minutes=15,
            max_age_minutes=30,
            include_pattern_detection=False,
        )
        assert result == []


class TestDetectStuckAgentsMultiple:

    @patch(_PATCHES["recovery_margin"])
    @patch(_PATCHES["mcp_server"])
    def test_multiple_agents_mixed(self, mock_server, mock_margin):
        """Multiple agents with different states - only margin-based issues = stuck."""
        old_45 = datetime.now(timezone.utc) - timedelta(minutes=45)
        old_10 = datetime.now(timezone.utc) - timedelta(minutes=10)
        recent_2 = datetime.now(timezone.utc) - timedelta(minutes=2)

        mock_server.agent_metadata = {
            "idle": _make_agent_meta(last_update=old_45),  # Inactive but healthy margin = NOT stuck
            "critical": _make_agent_meta(last_update=old_10),  # Critical margin = stuck
            "healthy": _make_agent_meta(last_update=recent_2),
            "archived": _make_agent_meta(status="archived", last_update=old_45),
        }
        mock_server.monitors = {
            "idle": _make_monitor(),
            "critical": _make_monitor(risk=0.9),
            "healthy": _make_monitor(),
        }
        mock_server.load_monitor_state.return_value = None

        def margin_side_effect(*, risk_score, **_kwargs):
            if risk_score > 0.7:
                return _margin_info("critical", "risk")
            return _margin_info("comfortable")

        mock_margin.side_effect = margin_side_effect

        from src.mcp_handlers.lifecycle.stuck import _detect_stuck_agents
        result = _detect_stuck_agents(include_pattern_detection=False)

        ids = {r["agent_id"] for r in result}
        # "idle" has comfortable margin - inactivity alone is NOT stuck
        assert "idle" not in ids
        # "critical" has critical margin + timeout - IS stuck
        assert "critical" in ids  # critical_margin_timeout
        assert "healthy" not in ids
        assert "archived" not in ids


class TestDetectStuckAgentsEdgeCases:

    @patch(_PATCHES["mcp_server"])
    def test_invalid_timestamp_skipped(self, mock_server):
        """Agent with unparseable last_update is skipped."""
        meta = _make_agent_meta()
        meta.last_update = "not-a-timestamp"
        mock_server.agent_metadata = {"a1": meta}

        from src.mcp_handlers.lifecycle.stuck import _detect_stuck_agents
        result = _detect_stuck_agents()
        assert result == []

    @patch(_PATCHES["recovery_margin"])
    @patch(_PATCHES["mcp_server"])
    def test_none_last_update_uses_created_at_with_margin(self, mock_server, mock_margin):
        """When last_update is None, uses created_at for age calculation."""
        old_time = datetime.now(timezone.utc) - timedelta(minutes=10)
        meta = _make_agent_meta(created_at=old_time)
        meta.last_update = None
        meta.created_at = old_time.isoformat()
        mock_server.agent_metadata = {"a1": meta}
        mock_server.monitors = {"a1": _make_monitor(risk=0.9)}
        mock_server.load_monitor_state.return_value = None
        mock_margin.return_value = _margin_info("critical", "risk")

        from src.mcp_handlers.lifecycle.stuck import _detect_stuck_agents
        result = _detect_stuck_agents(critical_margin_timeout_minutes=5)
        assert len(result) == 1
        assert result[0]["reason"] == "critical_margin_timeout"

    @patch(_PATCHES["recovery_margin"])
    @patch(_PATCHES["mcp_server"])
    def test_z_suffix_timestamp_handled(self, mock_server, mock_margin):
        """Timestamps with Z suffix are correctly parsed."""
        old_time = datetime.now(timezone.utc) - timedelta(minutes=10)
        meta = _make_agent_meta()
        meta.last_update = old_time.strftime("%Y-%m-%dT%H:%M:%S") + "Z"
        mock_server.agent_metadata = {"a1": meta}
        mock_server.monitors = {"a1": _make_monitor(risk=0.9)}
        mock_server.load_monitor_state.return_value = None
        mock_margin.return_value = _margin_info("critical", "risk")

        from src.mcp_handlers.lifecycle.stuck import _detect_stuck_agents
        result = _detect_stuck_agents(critical_margin_timeout_minutes=5)
        assert len(result) == 1
        assert result[0]["reason"] == "critical_margin_timeout"

    @patch(_PATCHES["recovery_margin"])
    @patch(_PATCHES["mcp_server"])
    def test_monitor_exception_does_not_flag_stuck(self, mock_server, mock_margin):
        """If monitor.get_metrics raises, agent is NOT flagged as stuck (can't determine margin)."""
        old_time = datetime.now(timezone.utc) - timedelta(minutes=45)
        mock_server.agent_metadata = {
            "a1": _make_agent_meta(last_update=old_time),
        }
        monitor = MagicMock()
        monitor.get_metrics.side_effect = RuntimeError("broken")
        mock_server.monitors = {"a1": monitor}

        from src.mcp_handlers.lifecycle.stuck import _detect_stuck_agents
        result = _detect_stuck_agents(max_age_minutes=30, include_pattern_detection=False)
        # Without margin info, we can't know if agent is stuck - don't assume
        assert len(result) == 0

    @patch(_PATCHES["mcp_server"])
    def test_none_tags_handled(self, mock_server):
        """Agent with tags=None should not crash.

        Also verifies that without monitor state (and therefore no margin info),
        we don't spuriously flag agents as stuck. Inactivity ≠ stuck.
        """
        old_time = datetime.now(timezone.utc) - timedelta(minutes=45)
        meta = _make_agent_meta(last_update=old_time)
        meta.tags = None
        mock_server.agent_metadata = {"a1": meta}
        mock_server.monitors = {}
        mock_server.load_monitor_state.return_value = None

        from src.mcp_handlers.lifecycle.stuck import _detect_stuck_agents
        # Function should not crash with tags=None
        result = _detect_stuck_agents(max_age_minutes=30)
        # Without margin info, can't determine if stuck - don't assume
        assert len(result) == 0

    @patch(_PATCHES["recovery_margin"])
    @patch(_PATCHES["mcp_server"])
    def test_persisted_state_used_when_no_monitor(self, mock_server, mock_margin):
        """When no in-memory monitor, loads persisted state via the cached factory."""
        old_time = datetime.now(timezone.utc) - timedelta(minutes=10)
        mock_server.agent_metadata = {
            "a1": _make_agent_meta(last_update=old_time),
        }
        mock_server.monitors = {}

        # Persisted state exists (truthy sentinel); the fix gates on `is not None`
        persisted_state = MagicMock()
        mock_server.load_monitor_state.return_value = persisted_state

        # stuck.py should now call mcp_server.get_or_create_monitor (cached path)
        # instead of constructing a transient UNITARESMonitor.
        monitor_instance = _make_monitor(risk=0.7, coherence=0.42)
        mock_server.get_or_create_monitor.return_value = monitor_instance

        mock_margin.return_value = _margin_info(
            "critical", "risk_score"
        )

        from src.mcp_handlers.lifecycle.stuck import _detect_stuck_agents
        result = _detect_stuck_agents(
            critical_margin_timeout_minutes=5,
            include_pattern_detection=False,
        )
        assert len(result) == 1
        assert result[0]["reason"] == "critical_margin_timeout"
        # Regression: must use the caching factory, not a transient constructor.
        mock_server.get_or_create_monitor.assert_called_once_with("a1")

    @patch(_PATCHES["recovery_margin"])
    @patch(_PATCHES["mcp_server"])
    def test_no_persisted_state_skips_without_calling_factory(self, mock_server, mock_margin):
        """Regression: when load_monitor_state returns None, we must skip the agent
        WITHOUT calling get_or_create_monitor (which would otherwise synthesize a
        fresh zero-state monitor and cache it permanently)."""
        old_time = datetime.now(timezone.utc) - timedelta(minutes=45)
        mock_server.agent_metadata = {
            "a1": _make_agent_meta(last_update=old_time),
        }
        mock_server.monitors = {}
        mock_server.load_monitor_state.return_value = None

        from src.mcp_handlers.lifecycle.stuck import _detect_stuck_agents
        result = _detect_stuck_agents(
            max_age_minutes=30,
            include_pattern_detection=False,
        )
        assert result == []
        mock_server.get_or_create_monitor.assert_not_called()


class TestLegacyProprioceptiveMargin:
    """Lock the legacy margin still used by monitor-decision policy, not recovery."""

    def test_steady_state_agent_comfortable(self):
        """Agent at ODE steady state (~0.49) with stable history → comfortable, not tight."""
        from config.governance_config import GovernanceConfig
        history = [0.49] * 20
        result = GovernanceConfig.compute_proprioceptive_margin(
            risk_score=0.3,
            coherence=0.49,
            void_active=False,
            void_value=0.0,
            coherence_history=history,
            # The adaptive band is the interpretable-producer branch;
            # name that precondition rather than relying on a default.
            coherence_role=GovernanceConfig.COHERENCE_INTERPRETABLE_ROLE,
            coherence_history_role=GovernanceConfig.COHERENCE_INTERPRETABLE_ROLE,
        )
        # absolute_margin = 0.49 - 0.40 = 0.09
        # baseline = 0.49, tight_threshold = max(0.049, 0.03) = 0.049
        # 0.09 > 0.049 → comfortable
        assert result["margin"] == "comfortable"
        assert result["details"]["coherence_tight_threshold"] == pytest.approx(0.049, abs=0.001)

    def test_dropping_agent_tight(self):
        """Agent dropped from 0.80 baseline to 0.44 → tight (absolute margin < adaptive threshold)."""
        from config.governance_config import GovernanceConfig
        history = [0.80] * 20
        result = GovernanceConfig.compute_proprioceptive_margin(
            risk_score=0.3,
            coherence=0.44,
            void_active=False,
            void_value=0.0,
            coherence_history=history,
            # The adaptive band is the interpretable-producer branch;
            # name that precondition rather than relying on a default.
            coherence_role=GovernanceConfig.COHERENCE_INTERPRETABLE_ROLE,
            coherence_history_role=GovernanceConfig.COHERENCE_INTERPRETABLE_ROLE,
        )
        # absolute_margin = 0.44 - 0.40 = 0.04
        # baseline = 0.80, tight_threshold = max(0.08, 0.03) = 0.08
        # 0.04 < 0.08 → tight
        assert result["margin"] == "tight"
        assert result["nearest_edge"] == "coherence"
        assert result["details"]["coherence_tight_threshold"] == pytest.approx(0.08, abs=0.001)

    def test_no_history_returns_settling(self):
        """Without coherence_history, returns 'settling' (warmup grace period)."""
        from config.governance_config import GovernanceConfig
        result = GovernanceConfig.compute_proprioceptive_margin(
            risk_score=0.3,
            coherence=0.49,
            void_active=False,
            void_value=0.0,
            coherence_history=None,
        )
        # No history → warmup grace period
        assert result["margin"] == "settling"
        assert result["nearest_edge"] is None

    def test_short_history_leaves_the_coherence_edge_unjudged(self):
        """With < 10 history entries there is no band for the coherence edge.

        This test previously asserted the opposite -- that a 0.15 fixed band was
        used, and that a healthy agent therefore read "tight". That assertion
        pinned the defect rather than a requirement: clearing a 0.15 band means
        `coherence > 0.55`, which none of the 1,674 rows across the 173
        non-resident identities reached in 7 days. It made "tight" unconditional
        for every agent between its 3rd and 10th check-in, and the identical
        state flipped to "comfortable" on the 10th. The gate is now provenance,
        not history length. See
        tests/test_proprioceptive_margin_coherence_band.py for the full cover.
        """
        from config.governance_config import GovernanceConfig
        history = [0.49] * 5
        result = GovernanceConfig.compute_proprioceptive_margin(
            risk_score=0.3,
            coherence=0.49,
            void_active=False,
            void_value=0.0,
            coherence_history=history,
            coherence_role="ode_control_feedback",
        )
        assert result["unmeasurable_edges"] == ["coherence"]
        assert result["details"]["coherence_tight_threshold"] is None
        # Assert the exclusion positively. `nearest_edge != "coherence"` would
        # pass vacuously here, because nearest_edge is None on every comfortable
        # result -- it would still pass if the edge were deleted outright.
        assert result["details"]["coherence_margin"] == pytest.approx(0.09)
        assert result["margin"] == "comfortable"

    def test_threshold_floor_at_003(self):
        """Adaptive threshold has a floor of 0.03 even with very low baseline."""
        from config.governance_config import GovernanceConfig
        history = [0.20] * 20  # very low baseline
        result = GovernanceConfig.compute_proprioceptive_margin(
            risk_score=0.3,
            coherence=0.42,
            void_active=False,
            void_value=0.0,
            coherence_history=history,
            # The adaptive band is the interpretable-producer branch;
            # name that precondition rather than relying on a default.
            coherence_role=GovernanceConfig.COHERENCE_INTERPRETABLE_ROLE,
            coherence_history_role=GovernanceConfig.COHERENCE_INTERPRETABLE_ROLE,
        )
        # baseline = 0.20, 10% = 0.02, floor = 0.03
        assert result["details"]["coherence_tight_threshold"] == 0.03

    def test_risk_edge_uses_fixed_threshold(self):
        """When risk is the nearest edge, fixed 0.15 is used regardless of coherence history."""
        from config.governance_config import GovernanceConfig
        history = [0.80] * 20
        result = GovernanceConfig.compute_proprioceptive_margin(
            risk_score=0.60,  # risk_margin = 0.70 - 0.60 = 0.10 (nearest edge)
            coherence=0.80,   # coherence_margin = 0.40 (far away)
            void_active=False,
            void_value=0.0,
            coherence_history=history,
        )
        # risk is nearest edge at 0.10, uses fixed 0.15 → 0.10 < 0.15 → tight
        assert result["margin"] == "tight"
        assert result["nearest_edge"] == "risk"

    def test_crossed_threshold_unaffected(self):
        """Crossed thresholds (negative margins) still produce warning/critical as before."""
        from config.governance_config import GovernanceConfig
        history = [0.80] * 20
        result = GovernanceConfig.compute_proprioceptive_margin(
            risk_score=0.3,
            coherence=0.38,  # below 0.40 critical threshold
            void_active=False,
            void_value=0.0,
            coherence_history=history,
        )
        assert result["margin"] == "warning"
        assert result["nearest_edge"] == "coherence"
        assert result["distance_to_edge"] < 0


class TestDetectStuckAgentsCadenceSilence:
    """Rule 5 (soft): an agent that HAD an active cadence then went silent."""

    def _silent_meta(self, now, *, created_min_ago, last_update_min_ago, total_updates):
        return _make_agent_meta(
            created_at=now - timedelta(minutes=created_min_ago),
            last_update=now - timedelta(minutes=last_update_min_ago),
            total_updates=total_updates,
        )

    @patch(_PATCHES["mcp_server"])
    def test_active_cadence_then_silent_flags_soft(self, mock_server):
        # 13 updates over ~10 min (avg gap ~0.8 min => active), then silent 50 min.
        now = datetime.now(timezone.utc)
        mock_server.agent_metadata = {
            "a1": self._silent_meta(now, created_min_ago=60, last_update_min_ago=50, total_updates=13),
        }
        mock_server.monitors = {}
        mock_server.load_monitor_state.return_value = None
        from src.mcp_handlers.lifecycle.stuck import _detect_stuck_agents
        result = _detect_stuck_agents(cadence_profiles={
            "a1": _cadence_profile(
                now, first_min_ago=60, last_min_ago=50, report_count=13
            ),
        })
        cadence = [r for r in result if r["reason"] == "cadence_silence"]
        assert len(cadence) == 1
        assert cadence[0]["soft"] is True
        assert cadence[0]["agent_id"] == "a1"

    @patch(_PATCHES["mcp_server"])
    def test_orphan_below_min_updates_not_flagged(self, mock_server):
        # Only 3 updates => below CADENCE_MIN_UPDATES (5) => no active cadence.
        now = datetime.now(timezone.utc)
        mock_server.agent_metadata = {
            "a1": self._silent_meta(now, created_min_ago=60, last_update_min_ago=50, total_updates=3),
        }
        mock_server.monitors = {}
        mock_server.load_monitor_state.return_value = None
        from src.mcp_handlers.lifecycle.stuck import _detect_stuck_agents
        result = _detect_stuck_agents(cadence_profiles={
            "a1": _cadence_profile(
                now, first_min_ago=60, last_min_ago=50, report_count=3
            ),
        })
        assert [r for r in result if r["reason"] == "cadence_silence"] == []

    @patch(_PATCHES["mcp_server"])
    def test_slow_cron_cadence_not_flagged(self, mock_server):
        # 6 updates over ~24h => avg gap ~270 min >> 30 => not an active cadence.
        now = datetime.now(timezone.utc)
        mock_server.agent_metadata = {
            "a1": self._silent_meta(now, created_min_ago=24 * 60, last_update_min_ago=90, total_updates=6),
        }
        mock_server.monitors = {}
        mock_server.load_monitor_state.return_value = None
        from src.mcp_handlers.lifecycle.stuck import _detect_stuck_agents
        result = _detect_stuck_agents(cadence_profiles={
            "a1": _cadence_profile(
                now, first_min_ago=24 * 60, last_min_ago=90, report_count=6
            ),
        })
        assert [r for r in result if r["reason"] == "cadence_silence"] == []

    @patch(_PATCHES["mcp_server"])
    def test_active_cadence_recent_silence_not_flagged(self, mock_server):
        # Active cadence but only silent 10 min (< 30 min floor) => not yet flagged.
        now = datetime.now(timezone.utc)
        mock_server.agent_metadata = {
            "a1": self._silent_meta(now, created_min_ago=60, last_update_min_ago=10, total_updates=13),
        }
        mock_server.monitors = {}
        mock_server.load_monitor_state.return_value = None
        from src.mcp_handlers.lifecycle.stuck import _detect_stuck_agents
        result = _detect_stuck_agents(cadence_profiles={
            "a1": _cadence_profile(
                now, first_min_ago=60, last_min_ago=10, report_count=13
            ),
        })
        assert [r for r in result if r["reason"] == "cadence_silence"] == []

    @patch(_PATCHES["mcp_server"])
    def test_stale_silence_beyond_cap_not_flagged(self, mock_server):
        # Active cadence but silent ~25h (> 24h stale cap) => abandoned, not a
        # fresh hang => suppressed (the false-positive-noise guard).
        now = datetime.now(timezone.utc)
        mock_server.agent_metadata = {
            "a1": self._silent_meta(now, created_min_ago=26 * 60, last_update_min_ago=25 * 60, total_updates=13),
        }
        mock_server.monitors = {}
        mock_server.load_monitor_state.return_value = None
        from src.mcp_handlers.lifecycle.stuck import _detect_stuck_agents
        result = _detect_stuck_agents(cadence_profiles={
            "a1": _cadence_profile(
                now,
                first_min_ago=26 * 60,
                last_min_ago=25 * 60,
                report_count=13,
            ),
        })
        assert [r for r in result if r["reason"] == "cadence_silence"] == []

    @patch(_PATCHES["mcp_server"])
    def test_substrate_only_updates_do_not_establish_authored_cadence(
        self, mock_server
    ):
        """42 automatic hook rows are observations, not authored check-ins."""
        now = datetime.now(timezone.utc)
        mock_server.agent_metadata = {
            "a1": self._silent_meta(
                now,
                created_min_ago=12 * 60,
                last_update_min_ago=8 * 60,
                total_updates=42,
            ),
        }
        mock_server.monitors = {}
        mock_server.load_monitor_state.return_value = None
        from src.mcp_handlers.lifecycle.stuck import _detect_stuck_agents

        result = _detect_stuck_agents(cadence_profiles={})
        assert [r for r in result if r["reason"] == "cadence_silence"] == []

    @patch(_PATCHES["recovery_margin"])
    @patch(_PATCHES["mcp_server"])
    def test_silent_agent_not_double_listed_with_margin(self, mock_server, mock_margin):
        # Fires cadence_silence AND has a (stale) critical-margin monitor: must
        # appear ONCE (cadence_silence), not also as a margin entry — the
        # `continue` after the cadence append is what guarantees this.
        now = datetime.now(timezone.utc)
        mock_server.agent_metadata = {
            "a1": self._silent_meta(now, created_min_ago=60, last_update_min_ago=50, total_updates=13),
        }
        mock_server.monitors = {"a1": _make_monitor(risk=0.8, coherence=0.42)}
        mock_margin.return_value = _margin_info(
            "critical", nearest_edge="risk", distance=0.02
        )
        from src.mcp_handlers.lifecycle.stuck import _detect_stuck_agents
        result = [r for r in _detect_stuck_agents(
            critical_margin_timeout_minutes=5,
            cadence_profiles={
                "a1": _cadence_profile(
                    now, first_min_ago=60, last_min_ago=50, report_count=13
                ),
            },
        ) if r["agent_id"] == "a1"]
        assert len(result) == 1
        assert result[0]["reason"] == "cadence_silence"


class TestLoadAgentReportCadences:

    @pytest.mark.asyncio
    async def test_loads_only_authored_report_profile(self):
        first = datetime(2026, 8, 9, 18, 0, tzinfo=timezone.utc)
        last = datetime(2026, 8, 9, 18, 10, tzinfo=timezone.utc)
        conn = MagicMock()
        conn.fetch = AsyncMock(
            side_effect=[
                [
                    {
                        "identity_id": 42,
                        "report_count": 13,
                        "first_report_at": first,
                        "last_report_at": last,
                    }
                ],
                [{"identity_id": 42, "agent_id": "agent-1"}],
            ]
        )

        class Acquire:
            async def __aenter__(self):
                return conn

            async def __aexit__(self, *_args):
                return False

        db = MagicMock()
        db.acquire.return_value = Acquire()
        with patch("src.db.get_db", return_value=db):
            from src.mcp_handlers.lifecycle.stuck import (
                _load_agent_report_cadences,
            )
            profiles = await _load_agent_report_cadences()

        assert profiles == {
            "agent-1": {
                "report_count": 13,
                "first_report_at": first,
                "last_report_at": last,
            },
        }
        state_sql = conn.fetch.await_args_list[0].args[0]
        assert "= 'agent_report'" in state_sql
        assert "s.synthetic = false" in state_sql
        identity_sql = conn.fetch.await_args_list[1].args[0]
        assert "core.identities" in identity_sql

    @pytest.mark.asyncio
    async def test_merges_multiple_identities_for_same_agent(self):
        t0 = datetime(2026, 8, 9, 17, 0, tzinfo=timezone.utc)
        t1 = datetime(2026, 8, 9, 18, 0, tzinfo=timezone.utc)
        t2 = datetime(2026, 8, 9, 19, 0, tzinfo=timezone.utc)
        conn = MagicMock()
        conn.fetch = AsyncMock(
            side_effect=[
                [
                    {"identity_id": 1, "report_count": 5, "first_report_at": t1, "last_report_at": t2},
                    {"identity_id": 2, "report_count": 8, "first_report_at": t0, "last_report_at": t1},
                ],
                [
                    {"identity_id": 1, "agent_id": "agent-1"},
                    {"identity_id": 2, "agent_id": "agent-1"},
                ],
            ]
        )

        class Acquire:
            async def __aenter__(self):
                return conn

            async def __aexit__(self, *_args):
                return False

        db = MagicMock()
        db.acquire.return_value = Acquire()
        with patch("src.db.get_db", return_value=db):
            from src.mcp_handlers.lifecycle.stuck import _load_agent_report_cadences

            profiles = await _load_agent_report_cadences()

        assert profiles == {
            "agent-1": {
                "report_count": 13,
                "first_report_at": t0,
                "last_report_at": t2,
            }
        }

    @pytest.mark.asyncio
    async def test_should_add_stuck_note_delegates_open_tag_lookup_to_kg_mixin(self):
        conn = MagicMock()
        conn.fetchval = AsyncMock(return_value=1)

        class Acquire:
            async def __aenter__(self):
                return conn

            async def __aexit__(self, *_args):
                return False

        db = MagicMock()
        db._pool = object()
        db.acquire.return_value = Acquire()
        with patch("src.db.get_db", return_value=db):
            from src.mcp_handlers.lifecycle.stuck import _should_add_stuck_note

            allowed = await _should_add_stuck_note("agent-1", None, 30.0)

        assert allowed is False
        sql, agent_arg, tag_arg = conn.fetchval.await_args.args
        assert "knowledge.discoveries" in sql
        assert agent_arg == "agent-1"
        assert tag_arg == "stuck-agent"


class TestMarginStaleCap:
    """Margin timeout rules must not fire on abandoned identities (> 24h idle).

    An abandoned agent's margin is computed from its frozen state — no new
    check-ins ever arrive to move it off critical — so without the cap it is
    "stuck" forever (observed 2026-06-12: ~24 day-old identities pinned the
    stuck KPI and re-fired the audit trail on every sweep).
    """

    @patch(_PATCHES["recovery_margin"])
    @patch(_PATCHES["mcp_server"])
    def test_abandoned_critical_margin_suppressed(self, mock_server, mock_margin):
        """Critical margin but idle > MARGIN_STUCK_STALE_CAP_MINUTES → not stuck."""
        old_time = datetime.now(timezone.utc) - timedelta(hours=25)
        mock_server.agent_metadata = {
            "a1": _make_agent_meta(last_update=old_time),
        }
        mock_server.monitors = {"a1": _make_monitor(risk=0.8, coherence=0.42)}
        mock_margin.return_value = _margin_info(
            "critical", nearest_edge="risk", distance=0.02
        )

        from src.mcp_handlers.lifecycle.stuck import _detect_stuck_agents
        result = _detect_stuck_agents(
            critical_margin_timeout_minutes=5,
            include_pattern_detection=False,
        )
        assert result == []

    @patch(_PATCHES["recovery_margin"])
    @patch(_PATCHES["mcp_server"])
    def test_old_but_under_cap_still_stuck(self, mock_server, mock_margin):
        """Idle 23h (< cap) with critical margin → still detected."""
        old_time = datetime.now(timezone.utc) - timedelta(hours=23)
        mock_server.agent_metadata = {
            "a1": _make_agent_meta(last_update=old_time),
        }
        mock_server.monitors = {"a1": _make_monitor(risk=0.8, coherence=0.42)}
        mock_margin.return_value = _margin_info(
            "critical", nearest_edge="risk", distance=0.02
        )

        from src.mcp_handlers.lifecycle.stuck import _detect_stuck_agents
        result = _detect_stuck_agents(
            critical_margin_timeout_minutes=5,
            include_pattern_detection=False,
        )
        assert len(result) == 1
        assert result[0]["reason"] == "critical_margin_timeout"


@pytest.mark.usefixtures("resolved_diagnostic_reader")
class TestStuckAuditDedupe:
    """stuck_detected audit writes are emit-on-change (stuck_change_token).

    The handler runs on every dashboard refresh plus a 5-min background sweep;
    unconditional writes produced ~250 identical audit rows/hour (2026-06-12).
    """

    def setup_method(self):
        import src.mcp_handlers.lifecycle.stuck as stuck_module
        stuck_module._last_stuck_audit_token = None

    def _stuck_set(self, *ids_reasons):
        return [
            {"agent_id": aid, "reason": reason, "age_minutes": 10.0}
            for aid, reason in ids_reasons
        ]

    def test_token_stable_across_order(self):
        from src.mcp_handlers.lifecycle.stuck import stuck_change_token
        a = self._stuck_set(("a1", "critical_margin_timeout"), ("a2", "cadence_silence"))
        b = self._stuck_set(("a2", "cadence_silence"), ("a1", "critical_margin_timeout"))
        assert stuck_change_token(a) == stuck_change_token(b)

    def test_token_changes_on_membership_and_reason(self):
        from src.mcp_handlers.lifecycle.stuck import stuck_change_token
        base = self._stuck_set(("a1", "critical_margin_timeout"))
        grown = self._stuck_set(("a1", "critical_margin_timeout"), ("a2", "cadence_silence"))
        reasoned = self._stuck_set(("a1", "tight_margin_timeout"))
        assert stuck_change_token(base) != stuck_change_token(grown)
        assert stuck_change_token(base) != stuck_change_token(reasoned)

    @pytest.mark.asyncio
    async def test_unchanged_set_writes_audit_once(self):
        stuck_set = self._stuck_set(("a1", "critical_margin_timeout"))
        with patch(_PATCHES["mcp_server"]) as mock_server, \
             patch("src.mcp_handlers.lifecycle.stuck._load_agent_report_cadences", new=AsyncMock(return_value={})), \
             patch("src.mcp_handlers.lifecycle.stuck._detect_stuck_agents", return_value=stuck_set) as mock_detect, \
             patch("src.audit_log.audit_logger._write_entry") as mock_write:
            mock_server.load_metadata_async = MagicMock(return_value=_async_none())
            from src.mcp_handlers.lifecycle.stuck import handle_detect_stuck_agents
            await handle_detect_stuck_agents({})
            # Pin the executor argument order: (max_age, critical_timeout,
            # tight_timeout, include_patterns, min_updates, authored cadences)
            mock_detect.assert_called_once_with(30.0, 5.0, 15.0, True, 1, {})
            mock_server.load_metadata_async = MagicMock(return_value=_async_none())
            await handle_detect_stuck_agents({})
            assert mock_write.call_count == 1

    @pytest.mark.asyncio
    async def test_changed_set_writes_again(self):
        first = self._stuck_set(("a1", "critical_margin_timeout"))
        second = self._stuck_set(("a1", "critical_margin_timeout"), ("a2", "cadence_silence"))
        with patch(_PATCHES["mcp_server"]) as mock_server, \
             patch("src.mcp_handlers.lifecycle.stuck._load_agent_report_cadences", new=AsyncMock(return_value={})), \
             patch("src.mcp_handlers.lifecycle.stuck._detect_stuck_agents", side_effect=[first, second]), \
             patch("src.audit_log.audit_logger._write_entry") as mock_write:
            mock_server.load_metadata_async = MagicMock(side_effect=lambda: _async_none())
            from src.mcp_handlers.lifecycle.stuck import handle_detect_stuck_agents
            await handle_detect_stuck_agents({})
            await handle_detect_stuck_agents({})
            assert mock_write.call_count == 2

    @pytest.mark.asyncio
    async def test_cleared_set_resets_token(self):
        """non-empty → empty → same non-empty set again must log twice."""
        stuck_set = self._stuck_set(("a1", "critical_margin_timeout"))
        with patch(_PATCHES["mcp_server"]) as mock_server, \
             patch("src.mcp_handlers.lifecycle.stuck._load_agent_report_cadences", new=AsyncMock(return_value={})), \
             patch("src.mcp_handlers.lifecycle.stuck._detect_stuck_agents", side_effect=[stuck_set, [], stuck_set]), \
             patch("src.audit_log.audit_logger._write_entry") as mock_write:
            mock_server.load_metadata_async = MagicMock(side_effect=lambda: _async_none())
            from src.mcp_handlers.lifecycle.stuck import handle_detect_stuck_agents
            await handle_detect_stuck_agents({})
            await handle_detect_stuck_agents({})
            await handle_detect_stuck_agents({})
            assert mock_write.call_count == 2


def _async_none():
    async def _coro():
        return None
    return _coro()


class TestLineageSuccession:
    """A parent whose declared-lineage child is actively checking in is not
    stuck — the process rotated, lineage continuous (KG 2026-05-06)."""

    @patch(_PATCHES["recovery_margin"])
    @patch(_PATCHES["mcp_server"])
    def test_parent_with_live_child_suppressed(self, mock_server, mock_margin):
        """Parent would fire critical_margin_timeout, but a live lineage child
        checking in suppresses it entirely."""
        old_time = datetime.now(timezone.utc) - timedelta(minutes=10)
        recent = datetime.now(timezone.utc) - timedelta(minutes=2)
        mock_server.agent_metadata = {
            "p1": _make_agent_meta(last_update=old_time),
            "c1": _make_agent_meta(last_update=recent, parent_agent_id="p1"),
        }
        monitor = _make_monitor(risk=0.8, coherence=0.42)
        mock_server.monitors = {"p1": monitor, "c1": _make_monitor()}
        mock_margin.return_value = _margin_info(
            "critical", nearest_edge="risk", distance=0.02
        )

        from src.mcp_handlers.lifecycle.stuck import _detect_stuck_agents
        result = _detect_stuck_agents(
            critical_margin_timeout_minutes=5, include_pattern_detection=False
        )
        # p1 suppressed by lineage; c1 is recent + healthy → neither stuck.
        assert result == []

    @patch(_PATCHES["recovery_margin"])
    @patch(_PATCHES["mcp_server"])
    def test_parent_matched_by_agent_uuid(self, mock_server, mock_margin):
        """Child declares the parent's agent_uuid (not the dict key) → suppressed."""
        old_time = datetime.now(timezone.utc) - timedelta(minutes=10)
        recent = datetime.now(timezone.utc) - timedelta(minutes=2)
        mock_server.agent_metadata = {
            "p1": _make_agent_meta(last_update=old_time, agent_uuid="uuid-parent"),
            "c1": _make_agent_meta(last_update=recent, parent_agent_id="uuid-parent"),
        }
        mock_server.monitors = {"p1": _make_monitor(risk=0.8), "c1": _make_monitor()}
        mock_margin.return_value = _margin_info("critical")

        from src.mcp_handlers.lifecycle.stuck import _detect_stuck_agents
        result = _detect_stuck_agents(
            critical_margin_timeout_minutes=5, include_pattern_detection=False
        )
        assert result == []

    @patch(_PATCHES["recovery_margin"])
    @patch(_PATCHES["mcp_server"])
    def test_stale_child_does_not_suppress(self, mock_server, mock_margin):
        """A child that itself went silent (beyond the freshness window) does NOT
        explain the parent's silence → parent still flagged."""
        old_time = datetime.now(timezone.utc) - timedelta(minutes=10)
        stale_child = datetime.now(timezone.utc) - timedelta(minutes=90)
        mock_server.agent_metadata = {
            "p1": _make_agent_meta(last_update=old_time),
            "c1": _make_agent_meta(
                last_update=stale_child, parent_agent_id="p1", total_updates=2
            ),
        }
        mock_server.monitors = {"p1": _make_monitor(risk=0.8, coherence=0.42)}
        mock_server.load_monitor_state.return_value = None
        mock_margin.return_value = _margin_info(
            "critical", nearest_edge="risk", distance=0.02
        )

        from src.mcp_handlers.lifecycle.stuck import _detect_stuck_agents
        result = _detect_stuck_agents(
            critical_margin_timeout_minutes=5, include_pattern_detection=False
        )
        assert len(result) == 1
        assert result[0]["agent_id"] == "p1"
        assert result[0]["reason"] == "critical_margin_timeout"

    @patch(_PATCHES["recovery_margin"])
    @patch(_PATCHES["mcp_server"])
    def test_inactive_child_does_not_suppress(self, mock_server, mock_margin):
        """A non-active (paused/archived) child is not a live successor."""
        old_time = datetime.now(timezone.utc) - timedelta(minutes=10)
        recent = datetime.now(timezone.utc) - timedelta(minutes=2)
        mock_server.agent_metadata = {
            "p1": _make_agent_meta(last_update=old_time),
            "c1": _make_agent_meta(
                status="paused", last_update=recent, parent_agent_id="p1"
            ),
        }
        mock_server.monitors = {"p1": _make_monitor(risk=0.8, coherence=0.42)}
        mock_margin.return_value = _margin_info(
            "critical", nearest_edge="risk", distance=0.02
        )

        from src.mcp_handlers.lifecycle.stuck import _detect_stuck_agents
        result = _detect_stuck_agents(
            critical_margin_timeout_minutes=5, include_pattern_detection=False
        )
        assert len(result) == 1
        assert result[0]["agent_id"] == "p1"

    @patch(_PATCHES["mcp_server"])
    def test_self_referential_parent_id_ignored(self, mock_server):
        """A child whose parent_agent_id points at its own id is not a successor
        of itself — must not be added to the live-parent set."""
        recent = datetime.now(timezone.utc) - timedelta(minutes=2)
        mock_server.agent_metadata = {
            "a1": _make_agent_meta(
                last_update=recent, parent_agent_id="a1", agent_uuid="a1"
            ),
        }
        from src.mcp_handlers.lifecycle.stuck import _live_lineage_parent_ids
        live = _live_lineage_parent_ids(datetime.now(timezone.utc))
        assert live == set()

    @patch(_PATCHES["mcp_server"])
    def test_subagent_child_does_not_supersede_parent(self, mock_server):
        """A dispatched subagent has a LIVE parent by definition (the
        dispatcher mid-dispatch) — its presence must not mark that parent
        superseded. Regression for 2026-06-16: a council of subagents archived
        the live main session, which had ~12.9k updates and had checked in
        seconds before, because each subagent declared it as parent."""
        recent = datetime.now(timezone.utc) - timedelta(minutes=2)
        mock_server.agent_metadata = {
            "sub1": _make_agent_meta(
                last_update=recent, parent_agent_id="main", spawn_reason="subagent"
            ),
        }
        from src.mcp_handlers.lifecycle.stuck import _live_lineage_parent_ids
        live = _live_lineage_parent_ids(datetime.now(timezone.utc))
        assert live == set()

    @patch(_PATCHES["mcp_server"])
    def test_compaction_child_does_not_supersede_parent(self, mock_server):
        """A compaction fork also has a live parent by design — same exemption."""
        recent = datetime.now(timezone.utc) - timedelta(minutes=2)
        mock_server.agent_metadata = {
            "fork1": _make_agent_meta(
                last_update=recent, parent_agent_id="main", spawn_reason="compaction"
            ),
        }
        from src.mcp_handlers.lifecycle.stuck import _live_lineage_parent_ids
        live = _live_lineage_parent_ids(datetime.now(timezone.utc))
        assert live == set()

    @patch(_PATCHES["mcp_server"])
    def test_dialectic_reviewer_does_not_supersede_parent(self, mock_server):
        """The live paused agent is the reviewer's dispatcher, not predecessor."""
        recent = datetime.now(timezone.utc) - timedelta(minutes=2)
        mock_server.agent_metadata = {
            "reviewer": _make_agent_meta(
                last_update=recent,
                parent_agent_id="paused-agent",
                spawn_reason="dialectic_reviewer",
                agent_uuid="reviewer",
            ),
        }
        from src.mcp_handlers.lifecycle.stuck import (
            _live_child_uuids,
            _live_lineage_parent_ids,
        )

        now = datetime.now(timezone.utc)
        assert _live_lineage_parent_ids(now) == set()
        assert _live_child_uuids(now) == set()

    @patch(_PATCHES["mcp_server"])
    def test_explicit_handoff_child_still_supersedes_parent(self, mock_server):
        """A genuine serial handoff (spawn_reason='explicit', from an EXITED
        predecessor) is still a real succession — it must NOT be exempted, or
        we'd never retire legitimately-handed-off predecessors."""
        recent = datetime.now(timezone.utc) - timedelta(minutes=2)
        mock_server.agent_metadata = {
            "succ": _make_agent_meta(
                last_update=recent, parent_agent_id="pred", spawn_reason="explicit"
            ),
        }
        from src.mcp_handlers.lifecycle.stuck import _live_lineage_parent_ids
        live = _live_lineage_parent_ids(datetime.now(timezone.utc))
        assert live == {"pred"}

    @pytest.mark.asyncio
    async def test_archive_superseded_parents_disabled_by_default(self, monkeypatch):
        """auto_recover no longer archives lineage-superseded parents by default."""
        monkeypatch.delenv("UNITARES_ENABLE_AUTO_AGENT_ARCHIVAL", raising=False)
        old_time = datetime.now(timezone.utc) - timedelta(minutes=45)
        recent = datetime.now(timezone.utc) - timedelta(minutes=2)
        with patch(_PATCHES["mcp_server"]) as mock_server, \
             patch("src.mcp_handlers.lifecycle.helpers._archive_one_agent") as mock_arch:
            mock_server.agent_metadata = {
                "p1": _make_agent_meta(last_update=old_time),
                "c1": _make_agent_meta(last_update=recent, parent_agent_id="p1"),
            }
            mock_server.monitors = {}

            from src.mcp_handlers.lifecycle.stuck import _archive_superseded_parents
            results = await _archive_superseded_parents(datetime.now(timezone.utc))

        assert results == []
        assert mock_arch.call_args_list == []

    @pytest.mark.asyncio
    async def test_archive_superseded_parents_env_opt_in_archives_parent(self, monkeypatch):
        """Explicit env opt-in retires a superseded parent as lineage_succession."""
        monkeypatch.setenv("UNITARES_ENABLE_AUTO_AGENT_ARCHIVAL", "true")
        old_time = datetime.now(timezone.utc) - timedelta(minutes=45)
        recent = datetime.now(timezone.utc) - timedelta(minutes=2)
        with patch(_PATCHES["mcp_server"]) as mock_server, \
             patch("src.mcp_handlers.lifecycle.helpers._archive_one_agent") as mock_arch, \
             patch("src.mcp_handlers.identity.process_binding.get_live_bindings") as mock_live:
            mock_server.agent_metadata = {
                "p1": _make_agent_meta(last_update=old_time),
                "c1": _make_agent_meta(last_update=recent, parent_agent_id="p1"),
            }
            mock_server.monitors = {}

            async def _ok(*a, **k):
                return True
            mock_arch.side_effect = _ok

            async def _no_bindings(*a, **k):
                return []
            mock_live.side_effect = _no_bindings

            from src.mcp_handlers.lifecycle.stuck import _archive_superseded_parents
            results = await _archive_superseded_parents(datetime.now(timezone.utc))

        assert len(results) == 1
        assert results[0]["agent_id"] == "p1"
        assert results[0]["reason"] == "lineage_succession"
        # The child must never be archived — it is the live successor.
        archived_ids = [c.args[0] for c in mock_arch.call_args_list]
        assert archived_ids == ["p1"]

    @pytest.mark.asyncio
    async def test_archive_superseded_parents_skips_freshly_active_parent(self, monkeypatch):
        """A parent that checked in recently is not safe to retire.

        Regression for 2026-06-28: a Codex session checked in, continued a long
        local test/PR workflow, and was archived four minutes later by
        lineage_succession because binding/lease liveness was absent.
        """
        monkeypatch.setenv("UNITARES_ENABLE_AUTO_AGENT_ARCHIVAL", "true")
        recent = datetime.now(timezone.utc) - timedelta(minutes=2)
        with patch(_PATCHES["mcp_server"]) as mock_server, \
             patch("src.mcp_handlers.lifecycle.helpers._archive_one_agent") as mock_arch, \
             patch("src.mcp_handlers.identity.process_binding.get_live_bindings") as mock_live, \
             patch("src.mcp_handlers.identity.process_binding.has_live_agent_lease") as mock_lease:
            mock_server.agent_metadata = {
                "parent": _make_agent_meta(last_update=recent, total_updates=7),
                "child": _make_agent_meta(
                    last_update=recent,
                    parent_agent_id="parent",
                    spawn_reason="new_session",
                ),
            }
            mock_server.monitors = {}

            async def _ok(*a, **k):
                return True
            mock_arch.side_effect = _ok

            async def _no_bindings(*a, **k):
                return []
            mock_live.side_effect = _no_bindings

            async def _no_lease(*a, **k):
                return False
            mock_lease.side_effect = _no_lease

            from src.mcp_handlers.lifecycle.stuck import _archive_superseded_parents
            results = await _archive_superseded_parents(datetime.now(timezone.utc))

        assert mock_arch.call_args_list == []
        assert results == []

    @pytest.mark.asyncio
    async def test_archive_superseded_parents_skips_initializing_ghost(self, monkeypatch):
        """A parent that has never checked in (total_updates == 0) is an
        initializing ghost and must NOT be archived even when a live child
        declares it — declaring parent_agent_id attests ancestry, not exit.

        Regression for the 2026-06-14 incident: a fresh session working but
        not yet checked in was archived out from under itself the moment a
        concurrent same-workspace sibling onboarded declaring it parent.
        Mirrors classify_for_archival's ghost protection.
        """
        monkeypatch.setenv("UNITARES_ENABLE_AUTO_AGENT_ARCHIVAL", "true")
        recent = datetime.now(timezone.utc) - timedelta(minutes=2)
        stale = datetime.now(timezone.utc) - timedelta(minutes=45)
        with patch(_PATCHES["mcp_server"]) as mock_server, \
             patch("src.mcp_handlers.lifecycle.helpers._archive_one_agent") as mock_arch, \
             patch("src.mcp_handlers.identity.process_binding.get_live_bindings") as mock_live:
            mock_server.agent_metadata = {
                # ghost: superseded by a live child but 0 check-ins → protected
                "ghost": _make_agent_meta(last_update=recent, total_updates=0),
                "c_ghost": _make_agent_meta(
                    last_update=recent, parent_agent_id="ghost"
                ),
                # checked-in parent superseded by a live child → still archived
                "done": _make_agent_meta(last_update=stale, total_updates=4),
                "c_done": _make_agent_meta(
                    last_update=recent, parent_agent_id="done"
                ),
            }
            mock_server.monitors = {}

            async def _ok(*a, **k):
                return True
            mock_arch.side_effect = _ok

            async def _no_bindings(*a, **k):
                return []
            mock_live.side_effect = _no_bindings

            from src.mcp_handlers.lifecycle.stuck import _archive_superseded_parents
            results = await _archive_superseded_parents(datetime.now(timezone.utc))

        archived_ids = [c.args[0] for c in mock_arch.call_args_list]
        # ghost protected; only the checked-in superseded parent retired.
        assert archived_ids == ["done"]
        assert [r["agent_id"] for r in results] == ["done"]

    @pytest.mark.asyncio
    async def test_archive_superseded_parents_skips_parent_of_subagents(self, monkeypatch):
        """End-to-end regression for the 2026-06-16 incident: a live parent
        whose only 'superseding' children are dispatched subagents must NOT be
        archived — even with no live process binding (the parent's fingerprint
        was churning, so the binding signal alone didn't protect it). The
        spawn_reason exemption keeps the parent out of the superseded set
        entirely, before the binding gate is ever consulted."""
        monkeypatch.setenv("UNITARES_ENABLE_AUTO_AGENT_ARCHIVAL", "true")
        recent = datetime.now(timezone.utc) - timedelta(minutes=1)
        with patch(_PATCHES["mcp_server"]) as mock_server, \
             patch("src.mcp_handlers.lifecycle.helpers._archive_one_agent") as mock_arch, \
             patch("src.mcp_handlers.identity.process_binding.get_live_bindings") as mock_live:
            mock_server.agent_metadata = {
                # the main session — actively working, many updates
                "main": _make_agent_meta(last_update=recent, total_updates=12900),
                "sub1": _make_agent_meta(
                    last_update=recent, parent_agent_id="main", spawn_reason="subagent"
                ),
                "sub2": _make_agent_meta(
                    last_update=recent, parent_agent_id="main", spawn_reason="subagent"
                ),
            }
            mock_server.monitors = {}

            async def _ok(*a, **k):
                return True
            mock_arch.side_effect = _ok

            async def _no_bindings(*a, **k):
                return []  # fingerprint churn → no live binding seen
            mock_live.side_effect = _no_bindings

            from src.mcp_handlers.lifecycle.stuck import _archive_superseded_parents
            results = await _archive_superseded_parents(datetime.now(timezone.utc))

        # The parent of subagents is never superseded → nothing archived.
        assert mock_arch.call_args_list == []
        assert results == []

    @pytest.mark.asyncio
    async def test_archive_superseded_parents_skips_live_process_binding(self, monkeypatch):
        """A checked-in parent that is STILL a running process (live process
        binding) must NOT be archived even when a live child declares it —
        lineage declaration attests ancestry, not that the parent exited.

        Covers the residual hole the updates==0 guard alone leaves: a parent
        that checked in (total_updates >= 1) then works silently past the
        succession window (long tool call / subagent dispatch) while a sibling
        onboards declaring it parent. The live process binding is the
        conceptually-correct liveness signal (architect council finding).
        """
        monkeypatch.setenv("UNITARES_ENABLE_AUTO_AGENT_ARCHIVAL", "true")
        recent = datetime.now(timezone.utc) - timedelta(minutes=2)
        stale = datetime.now(timezone.utc) - timedelta(minutes=45)
        with patch(_PATCHES["mcp_server"]) as mock_server, \
             patch("src.mcp_handlers.lifecycle.helpers._archive_one_agent") as mock_arch, \
             patch("src.mcp_handlers.identity.process_binding.get_live_bindings") as mock_live:
            mock_server.agent_metadata = {
                # checked-in parent, superseded by a live child, but its own
                # process is still alive → must survive.
                "alive": _make_agent_meta(last_update=stale, total_updates=7),
                "c_alive": _make_agent_meta(
                    last_update=recent, parent_agent_id="alive"
                ),
            }
            mock_server.monitors = {}

            async def _ok(*a, **k):
                return True
            mock_arch.side_effect = _ok

            async def _live_for_alive(agent_id, *a, **k):
                return [{"pid": 123, "last_seen": recent.isoformat()}] if agent_id == "alive" else []
            mock_live.side_effect = _live_for_alive

            from src.mcp_handlers.lifecycle.stuck import _archive_superseded_parents
            results = await _archive_superseded_parents(datetime.now(timezone.utc))

        # The parent's live binding protects it — nothing archived.
        assert mock_arch.call_args_list == []
        assert results == []


class TestStuckEntryIdentifierEnrichment:
    """Every stuck entry must be joinable to a rendered agent row.

    `agent_id` is the registry UUID, but `agent(action=list)` redacts it for
    non-operator callers, so a UUID alone cannot be matched against a listed
    agent. `public_agent_id` carries the SAME handle the list emits, and
    `agent_name` fixes a latent audit bug (the stuck_detected audit row has
    always read a key nothing wrote, logging an empty agent_name).
    """

    def _silent_meta(self, now, **kw):
        meta = _make_agent_meta(
            created_at=now - timedelta(minutes=60),
            last_update=now - timedelta(minutes=50),
            total_updates=13,
        )
        for k, v in kw.items():
            setattr(meta, k, v)
        return meta

    @patch(_PATCHES["mcp_server"])
    def test_entry_carries_name_and_public_handle(self, mock_server):
        now = datetime.now(timezone.utc)
        uid = "11111111-2222-3333-4444-555555555555"
        mock_server.agent_metadata = {
            uid: self._silent_meta(now, label="Sentinel", agent_uuid=uid),
        }
        mock_server.monitors = {}
        mock_server.load_monitor_state.return_value = None
        from src.mcp_handlers.lifecycle.stuck import _detect_stuck_agents
        entry = _detect_stuck_agents(cadence_profiles={
            uid: _cadence_profile(
                now, first_min_ago=60, last_min_ago=50, report_count=13
            ),
        })[0]
        assert entry["agent_id"] == uid           # UUID preserved for recovery
        assert entry["agent_name"] == "Sentinel"  # was never set → empty audit rows
        assert entry["public_agent_id"]           # joinable by a redacted client

    @patch(_PATCHES["mcp_server"])
    def test_public_handle_matches_the_agent_list(self, mock_server):
        """The join key must be produced by the SAME function the list uses."""
        now = datetime.now(timezone.utc)
        uid = "11111111-2222-3333-4444-555555555555"
        meta = self._silent_meta(
            now, label="claude-unitares#abc", agent_uuid=uid,
            public_agent_id="Claude_Code_20260731", structured_id=None,
        )
        mock_server.agent_metadata = {uid: meta}
        mock_server.monitors = {}
        mock_server.load_monitor_state.return_value = None
        from src.mcp_handlers.lifecycle.stuck import _detect_stuck_agents
        from src.mcp_handlers.lifecycle.query import _public_agent_identifier
        entry = _detect_stuck_agents(cadence_profiles={
            uid: _cadence_profile(
                now, first_min_ago=60, last_min_ago=50, report_count=13
            ),
        })[0]
        assert entry["public_agent_id"] == _public_agent_identifier(uid, meta)

    @patch(_PATCHES["mcp_server"])
    def test_enrichment_does_not_perturb_the_audit_change_token(self, mock_server):
        """Additive keys must not make the emit-on-change audit re-fire."""
        now = datetime.now(timezone.utc)
        mock_server.agent_metadata = {
            "a1": self._silent_meta(now, label="Vigil"),
        }
        mock_server.monitors = {}
        mock_server.load_monitor_state.return_value = None
        from src.mcp_handlers.lifecycle.stuck import _detect_stuck_agents, stuck_change_token
        entry = _detect_stuck_agents(cadence_profiles={
            "a1": _cadence_profile(
                now, first_min_ago=60, last_min_ago=50, report_count=13
            ),
        })[0]
        legacy = {"agent_id": entry["agent_id"], "reason": entry["reason"]}
        assert stuck_change_token([entry]) == stuck_change_token([legacy])

    @patch(_PATCHES["mcp_server"])
    def test_identifier_failure_never_breaks_detection(self, mock_server):
        """Enrichment is best-effort — a hostile meta must not lose a detection."""
        now = datetime.now(timezone.utc)
        base = self._silent_meta(now)

        class ExplodingMeta:
            """Every identity attribute raises; the timing attributes do not."""

            def __init__(self, src):
                self.status = src.status
                self.last_update = src.last_update
                self.created_at = src.created_at
                self.total_updates = src.total_updates
                self.tags = src.tags
                self.parent_agent_id = None
                self.spawn_reason = None

            @property
            def label(self):
                raise RuntimeError("no label for you")

            @property
            def agent_uuid(self):
                raise RuntimeError("no uuid for you")

        mock_server.agent_metadata = {"a1": ExplodingMeta(base)}
        mock_server.monitors = {}
        mock_server.load_monitor_state.return_value = None
        from src.mcp_handlers.lifecycle.stuck import _detect_stuck_agents
        result = _detect_stuck_agents(cadence_profiles={
            "a1": _cadence_profile(
                now, first_min_ago=60, last_min_ago=50, report_count=13
            ),
        })
        assert len(result) == 1
        assert result[0]["reason"] == "cadence_silence"
        assert result[0]["agent_id"] == "a1"
