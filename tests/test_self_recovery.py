"""
Tests for src/mcp_handlers/self_recovery.py

Covers:
- validate_recovery_conditions (forbidden terms, vague terms, valid)
- assess_recovery_safety (void, high risk, diagnostic coherence, reflection, warnings)
- handle_self_recovery (action dispatch)
- handle_check_recovery_options (eligible, blockers)
- handle_quick_resume (safe state, unsafe state, ownership, status check)
- handle_operator_resume_agent (operator check, hard limits, soft limits, force)
"""

import json
import pytest
from tests.lifecycle_auth import operator_caller, no_operator, bound_caller
from unittest.mock import patch, MagicMock, AsyncMock

from src.mcp_handlers.lifecycle.self_recovery import (
    validate_recovery_conditions,
    assess_recovery_safety,
    MAX_RISK_FOR_SELF_RECOVERY,
    FORBIDDEN_CONDITIONS,
)
from src.mcp_handlers.lifecycle.recovery_policy import (
    compute_recovery_margin,
    read_risk_authority,
    recovery_policy_context,
)


# ============================================================================
# validate_recovery_conditions
# ============================================================================

class TestValidateRecoveryConditions:

    def test_empty_conditions_safe(self):
        safe, reason = validate_recovery_conditions([])
        assert safe is True
        assert reason is None

    def test_valid_conditions(self):
        safe, reason = validate_recovery_conditions([
            "Lower confidence threshold to 0.5",
            "Focus on simpler tasks",
        ])
        assert safe is True
        assert reason is None

    @pytest.mark.parametrize("forbidden", FORBIDDEN_CONDITIONS)
    def test_forbidden_conditions_rejected(self, forbidden):
        safe, reason = validate_recovery_conditions([
            f"Please {forbidden} for this session",
        ])
        assert safe is False
        assert forbidden in reason

    def test_case_insensitive_forbidden(self):
        safe, reason = validate_recovery_conditions([
            "DISABLE GOVERNANCE completely",
        ])
        assert safe is False

    def test_vague_everything(self):
        safe, reason = validate_recovery_conditions(["Allow everything"])
        assert safe is False
        assert "vague" in reason.lower()

    def test_vague_trust_me(self):
        safe, reason = validate_recovery_conditions(["Just trust me"])
        assert safe is False

    def test_vague_never_check(self):
        safe, reason = validate_recovery_conditions(["Never check my output"])
        assert safe is False

    def test_multiple_conditions_one_bad(self):
        safe, reason = validate_recovery_conditions([
            "Focus on documentation tasks",  # OK
            "Bypass safety checks",  # Forbidden
        ])
        assert safe is False


# ============================================================================
# assess_recovery_safety
# ============================================================================

class TestAssessRecoverySafety:

    def test_recovery_reads_resolved_risk_not_phi_mean(self):
        metrics = {
            "risk_score": 0.0,
            "risk_score_source": "resolved",
            "mean_risk": 0.91,
            "current_risk": 0.88,
        }
        assert read_risk_authority(metrics).risk == pytest.approx(0.0)

    def test_phi_history_fallback_yields_no_reading_at_all(self):
        """Absence must stay absent: no scalar may stand in for it.

        A midpoint here would clear both recovery gates (0.65 self-recovery,
        0.60 auto-resume), so an agent whose resolved pair did not survive a
        restart would be resumed on a number no verdict was made from.
        """
        metrics = {
            "risk_score": 0.91,
            "risk_score_source": "phi_history",
            "mean_risk": 0.91,
        }
        assert read_risk_authority(metrics).is_lost

    def test_never_measured_is_not_the_same_absence_as_authority_lost(self):
        """Both have no risk; only one of them measured and lost it.

        Collapsing the two either traps a brand-new paused agent that can never
        author a state row to improve its reading, or resumes a measured agent
        on a number no verdict was made from. The gates need both answers.
        """
        never_measured = {"risk_score": None, "risk_score_source": None}
        authority_lost = {"risk_score": 0.91, "risk_score_source": "phi_history"}

        assert read_risk_authority(never_measured).is_unmeasured
        assert not read_risk_authority(never_measured).is_lost
        assert read_risk_authority(authority_lost).is_lost
        assert not read_risk_authority(authority_lost).is_unmeasured
        assert read_risk_authority(never_measured).risk is None
        assert read_risk_authority(authority_lost).risk is None

    def test_unreadable_resolved_value_is_lost_not_unmeasured(self):
        """A source claiming authority we cannot parse must fail closed."""
        for bad in (float("nan"), float("inf"), "not-a-number"):
            authority = read_risk_authority(
                {"risk_score": bad, "risk_score_source": "resolved"}
            )
            assert authority.is_lost, bad
            assert authority.risk is None

    def test_unlabelled_headline_risk_still_reads_as_resolved(self):
        """Older callers and fixtures pass a bare risk_score with no source."""
        authority = read_risk_authority({"risk_score": 0.22})
        assert authority.is_resolved
        assert authority.risk == pytest.approx(0.22)

    def test_margin_reports_unknown_rather_than_headroom(self):
        margin = compute_recovery_margin(
            risk_score=None, void_active=False, max_risk=0.65,
        )
        assert margin["margin"] == "unknown"
        assert margin["nearest_edge"] == "no_risk_authority"
        assert margin["distance"] is None


    def test_recovery_context_preserves_explicit_coherence_provenance(self):
        policy = recovery_policy_context(
            coherence=0.82,
            coherence_source="manifold",
            coherence_role="eis_structural_measurement",
            authoritative_inputs=("risk_score", "void_active"),
        )

        diagnostic = policy["diagnostic_inputs"]["coherence"]
        assert diagnostic["source"] == "manifold"
        assert diagnostic["role"] == "eis_structural_measurement"
        assert diagnostic["authoritative"] is False

    def test_void_active_blocks(self):
        result = assess_recovery_safety(
            coherence=0.8,
            risk_score=0.3,
            void_active=True,
            void_value=0.8,
            reflection="I was stuck because of a network issue.",
        )
        assert result["safe"] is False
        assert result["escalate"] is True
        assert "void" in result["reason"].lower()

    def test_high_risk_blocks(self):
        result = assess_recovery_safety(
            coherence=0.8,
            risk_score=0.75,
            void_active=False,
            void_value=0.0,
            reflection="I noticed my responses were getting confused.",
        )
        assert result["safe"] is False
        assert result["escalate"] is True
        assert "risk" in result["reason"].lower()

    def test_low_coherence_is_diagnostic_not_authoritative(self):
        result = assess_recovery_safety(
            coherence=0.2,
            risk_score=0.3,
            void_active=False,
            void_value=0.0,
            reflection="I lost track of what I was doing.",
        )
        assert result["safe"] is True
        assert result["escalate"] is False
        coherence_policy = result["recovery_policy"]["diagnostic_inputs"]["coherence"]
        assert coherence_policy["role"] == "ode_control_feedback"
        assert coherence_policy["authoritative"] is False
        assert coherence_policy["health_evidence"] is False

    def test_brief_reflection_rejected(self):
        result = assess_recovery_safety(
            coherence=0.8,
            risk_score=0.3,
            void_active=False,
            void_value=0.0,
            reflection="ok",  # too brief
        )
        assert result["safe"] is False
        assert result["escalate"] is False  # not dangerous, just needs more thought

    def test_empty_reflection_rejected(self):
        result = assess_recovery_safety(
            coherence=0.8,
            risk_score=0.3,
            void_active=False,
            void_value=0.0,
            reflection="",
        )
        assert result["safe"] is False

    def test_safe_recovery(self):
        result = assess_recovery_safety(
            coherence=0.8,
            risk_score=0.3,
            void_active=False,
            void_value=0.1,
            reflection="I was stuck because the external API was down. I'll retry with backoff.",
        )
        assert result["safe"] is True
        assert result["escalate"] is False
        assert len(result.get("warnings", [])) == 0

    def test_safe_with_warnings(self):
        result = assess_recovery_safety(
            coherence=0.45,
            risk_score=0.55,
            void_active=False,
            void_value=0.6,
            reflection="I was confused about the task requirements and overcommitted.",
        )
        assert result["safe"] is True
        assert len(result["warnings"]) > 0

    def test_metrics_always_included(self):
        result = assess_recovery_safety(
            coherence=0.5,
            risk_score=0.5,
            void_active=False,
            void_value=0.0,
            reflection="Reflecting on what happened to understand the issue.",
        )
        assert "metrics" in result
        assert result["metrics"]["coherence"] == 0.5
        assert result["metrics"]["risk_score"] == 0.5

    def test_boundary_risk_at_limit(self):
        """Risk exactly at MAX_RISK_FOR_SELF_RECOVERY should block."""
        result = assess_recovery_safety(
            coherence=0.8,
            risk_score=MAX_RISK_FOR_SELF_RECOVERY + 0.01,
            void_active=False,
            void_value=0.0,
            reflection="Testing boundary conditions for recovery safety.",
        )
        assert result["safe"] is False

    def test_coherence_direction_does_not_change_recovery_decision(self):
        common = {
            "risk_score": 0.3,
            "void_active": False,
            "void_value": 0.0,
            "reflection": "Testing whether control direction changes recovery safety.",
        }
        low = assess_recovery_safety(coherence=0.05, **common)
        high = assess_recovery_safety(coherence=0.95, **common)
        assert low["safe"] is True
        assert high["safe"] is True
        assert low["warnings"] == high["warnings"]


# ============================================================================
# handle_self_recovery (action dispatch)
# ============================================================================

class TestHandleSelfRecovery:

    @pytest.mark.asyncio
    async def test_unknown_action_returns_error(self):
        from src.mcp_handlers.lifecycle.self_recovery import handle_self_recovery
        result = await handle_self_recovery({"action": "invalid_action"})
        text = json.loads(result[0].text)
        assert "error" in text or "Unknown action" in text.get("message", "")

    @pytest.mark.asyncio
    async def test_check_dispatches(self):
        from src.mcp_handlers.lifecycle.self_recovery import handle_self_recovery
        with patch(
            "src.mcp_handlers.lifecycle.self_recovery.handle_check_recovery_options",
            new_callable=AsyncMock,
        ) as mock_check:
            mock_check.return_value = [MagicMock(text='{"status":"ok"}')]
            await handle_self_recovery({"action": "check"})
            mock_check.assert_called_once()

    @pytest.mark.asyncio
    async def test_quick_dispatches(self):
        from src.mcp_handlers.lifecycle.self_recovery import handle_self_recovery
        with patch(
            "src.mcp_handlers.lifecycle.self_recovery.handle_quick_resume",
            new_callable=AsyncMock,
        ) as mock_quick:
            mock_quick.return_value = [MagicMock(text='{"status":"ok"}')]
            await handle_self_recovery({"action": "quick"})
            mock_quick.assert_called_once()

    @pytest.mark.asyncio
    async def test_review_dispatches_to_lifecycle(self):
        from src.mcp_handlers.lifecycle.self_recovery import handle_self_recovery
        with patch(
            "src.mcp_handlers.lifecycle.handlers.handle_self_recovery_review",
            new_callable=AsyncMock,
        ) as mock_review:
            mock_review.return_value = [MagicMock(text='{"status":"ok"}')]
            await handle_self_recovery({"action": "review"})
            mock_review.assert_called_once()

    @pytest.mark.asyncio
    async def test_default_action_is_check(self):
        from src.mcp_handlers.lifecycle.self_recovery import handle_self_recovery
        with patch(
            "src.mcp_handlers.lifecycle.self_recovery.handle_check_recovery_options",
            new_callable=AsyncMock,
        ) as mock_check:
            mock_check.return_value = [MagicMock(text='{"status":"ok"}')]
            await handle_self_recovery({})  # no action specified
            mock_check.assert_called_once()


# ============================================================================
# handle_check_recovery_options
# ============================================================================

class TestCheckRecoveryOptions:

    def _make_mock_server(
        self, coherence=0.8, risk=0.3, void_active=False, void_value=0.0,
        status="paused", risk_source="resolved",
    ):
        mock_server = MagicMock()
        mock_monitor = MagicMock()
        mock_monitor.state.coherence = coherence
        mock_monitor.state.void_active = void_active
        mock_monitor.state.V = void_value
        mock_monitor.get_metrics.return_value = {
            "risk_score": risk,
            "risk_score_source": risk_source,
            "mean_risk": risk,
        }
        mock_server.get_or_create_monitor.return_value = mock_monitor
        mock_server.agent_metadata = {"test-uuid": MagicMock(status=status)}
        return mock_server

    @pytest.mark.asyncio
    async def test_eligible_when_safe(self):
        from src.mcp_handlers.lifecycle.self_recovery import handle_check_recovery_options
        mock_server = self._make_mock_server()

        with patch(
            "src.mcp_handlers.lifecycle.self_recovery.require_registered_agent",
            return_value=("test-agent", None),
        ), patch(
            "src.mcp_handlers.lifecycle.self_recovery.mcp_server",
            mock_server,
        ):
            result = await handle_check_recovery_options({"_agent_uuid": "test-uuid"})
            text = json.loads(result[0].text)
            data = text.get("data", text)
            assert data["eligible"] is True
            assert len(data["blockers"]) == 0

    @pytest.mark.asyncio
    async def test_not_eligible_void_active(self):
        from src.mcp_handlers.lifecycle.self_recovery import handle_check_recovery_options
        mock_server = self._make_mock_server(void_active=True, void_value=0.9)

        with patch(
            "src.mcp_handlers.lifecycle.self_recovery.require_registered_agent",
            return_value=("test-agent", None),
        ), patch(
            "src.mcp_handlers.lifecycle.self_recovery.mcp_server",
            mock_server,
        ):
            result = await handle_check_recovery_options({"_agent_uuid": "test-uuid"})
            text = json.loads(result[0].text)
            data = text.get("data", text)
            assert data["eligible"] is False
            assert any(b["type"] == "void_active" for b in data["blockers"])

    @pytest.mark.asyncio
    async def test_not_eligible_high_risk(self):
        from src.mcp_handlers.lifecycle.self_recovery import handle_check_recovery_options
        mock_server = self._make_mock_server(risk=0.85)

        with patch(
            "src.mcp_handlers.lifecycle.self_recovery.require_registered_agent",
            return_value=("test-agent", None),
        ), patch(
            "src.mcp_handlers.lifecycle.self_recovery.mcp_server",
            mock_server,
        ):
            result = await handle_check_recovery_options({"_agent_uuid": "test-uuid"})
            text = json.loads(result[0].text)
            data = text.get("data", text)
            assert data["eligible"] is False
            assert any(b["type"] == "high_risk" for b in data["blockers"])

    async def _check(self, mock_server):
        from src.mcp_handlers.lifecycle.self_recovery import handle_check_recovery_options

        with patch(
            "src.mcp_handlers.lifecycle.self_recovery.require_registered_agent",
            return_value=("test-agent", None),
        ), patch(
            "src.mcp_handlers.lifecycle.self_recovery.mcp_server",
            mock_server,
        ):
            result = await handle_check_recovery_options({"_agent_uuid": "test-uuid"})
            text = json.loads(result[0].text)
            return text.get("data", text)

    @pytest.mark.asyncio
    async def test_paused_high_risk_advice_is_followable(self):
        """A paused agent's risk is frozen and leave_note is refused while
        paused, so neither may be offered as its next step."""
        data = await self._check(self._make_mock_server(risk=0.72, status="paused"))
        blocker = next(b for b in data["blockers"] if b["type"] == "high_risk")
        assert "Wait for risk to decrease" not in blocker["resolution"]
        assert "request_review" in blocker["resolution"]
        joined = " ".join(data["recommendations"])
        assert "leave_note(" not in joined
        assert "request_review" in joined

    @pytest.mark.asyncio
    async def test_paused_without_risk_authority_is_not_told_to_check_in(self):
        data = await self._check(
            self._make_mock_server(status="paused", risk_source="phi_history")
        )
        blocker = next(b for b in data["blockers"] if b["type"] == "no_risk_authority")
        assert "Submit one check-in" not in blocker["resolution"]
        assert "request_review" in blocker["resolution"]

    @pytest.mark.asyncio
    async def test_unpaused_blocked_agent_keeps_leave_note_advice(self):
        data = await self._check(self._make_mock_server(risk=0.72, status="moderate"))
        assert any("leave_note(" in r for r in data["recommendations"])

    @pytest.mark.asyncio
    async def test_low_coherence_does_not_block_eligibility(self):
        from src.mcp_handlers.lifecycle.self_recovery import handle_check_recovery_options
        mock_server = self._make_mock_server(coherence=0.05, risk=0.2)

        with patch(
            "src.mcp_handlers.lifecycle.self_recovery.require_registered_agent",
            return_value=("test-agent", None),
        ), patch(
            "src.mcp_handlers.lifecycle.self_recovery.mcp_server",
            mock_server,
        ):
            result = await handle_check_recovery_options({"_agent_uuid": "test-uuid"})
            text = json.loads(result[0].text)
            data = text.get("data", text)
            assert data["eligible"] is True
            assert data["recovery_policy"]["diagnostic_inputs"]["coherence"][
                "authoritative"
            ] is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "status,risk,source,needed,eligible,recovery_status,authority",
        [
            ("active", None, None, False, False, "not_needed", "unmeasured"),
            ("active", 0.3, "resolved", False, False, "not_needed", "resolved"),
            ("active", None, "phi_history", False, False, "not_needed", "lost"),
            ("paused", None, None, True, True, "eligible", "unmeasured"),
            ("waiting_input", 0.3, "resolved", True, True, "eligible", "resolved"),
            ("paused", None, "phi_history", True, False, "blocked", "lost"),
            (None, 0.3, "resolved", None, False, "unknown", "resolved"),
        ],
    )
    async def test_recovery_need_is_separate_from_risk(
        self, status, risk, source, needed, eligible, recovery_status, authority
    ):
        from src.mcp_handlers.lifecycle.self_recovery import handle_check_recovery_options
        mock_server = self._make_mock_server(status=status, risk=risk, risk_source=source)
        with patch(
            "src.mcp_handlers.lifecycle.self_recovery.require_registered_agent",
            return_value=("test-agent", None),
        ), patch(
            "src.mcp_handlers.lifecycle.self_recovery.mcp_server", mock_server,
        ):
            result = await handle_check_recovery_options({"_agent_uuid": "test-uuid"})
        text = json.loads(result[0].text)
        data = text.get("data", text)
        assert data["recovery_needed"] is needed
        assert data["eligible"] is eligible
        assert data["recovery_status"] == recovery_status
        assert data["risk_authority"] == authority
        assert data["status"] == status
        if needed is False:
            assert "Recovery is not needed" in data["recommendations"][0]
            assert not any("action='review'" in item for item in data["recommendations"])
        if authority == "unmeasured" and needed is False:
            assert "uninitialized" in data["recommendations"][1]
            assert data["metrics"]["risk_score"] is None
        if authority == "lost":
            assert any(b["type"] == "no_risk_authority" for b in data["blockers"])

    @pytest.mark.asyncio
    async def test_unregistered_agent_error(self):
        from src.mcp_handlers.lifecycle.self_recovery import handle_check_recovery_options
        mock_error = MagicMock()
        mock_error.text = '{"error": "not registered"}'

        with patch(
            "src.mcp_handlers.lifecycle.self_recovery.require_registered_agent",
            return_value=(None, mock_error),
        ):
            result = await handle_check_recovery_options({})
            assert result[0] is mock_error


# ============================================================================
# handle_quick_resume
# ============================================================================

class TestQuickResume:

    def _make_mock_server(self, coherence=0.8, risk=0.2, void_active=False,
                          void_value=0.0, status="waiting_input"):
        mock_server = MagicMock()
        mock_monitor = MagicMock()
        mock_monitor.state.coherence = coherence
        mock_monitor.state.void_active = void_active
        mock_monitor.state.V = void_value
        mock_monitor.get_metrics.return_value = {
            "risk_score": risk,
            "risk_score_source": "resolved",
            "mean_risk": risk,
        }
        mock_server.get_or_create_monitor.return_value = mock_monitor

        mock_meta = MagicMock()
        mock_meta.status = status
        mock_meta.paused_at = None
        metadata = MagicMock()
        metadata.get = lambda k, d=None: mock_meta if k == "test-uuid" else d
        metadata.__contains__ = lambda self, k: k == "test-uuid"
        mock_server.agent_metadata = metadata
        return mock_server

    @pytest.mark.asyncio
    async def test_quick_resume_safe_state(self):
        from src.mcp_handlers.lifecycle.self_recovery import handle_quick_resume
        mock_server = self._make_mock_server()

        with patch(
            "src.mcp_handlers.lifecycle.self_recovery.require_registered_agent",
            return_value=("test-agent", None),
        ), patch(
            "src.mcp_handlers.lifecycle.self_recovery.verify_agent_ownership",
            return_value=True,
        ), patch(
            "src.mcp_handlers.lifecycle.self_recovery.mcp_server",
            mock_server,
        ), patch(
            "src.mcp_handlers.lifecycle.self_recovery.store_discovery_internal",
            new_callable=AsyncMock,
            create=True,
        ), patch(
            "src.agent_storage.set_response_waiting", return_value=True,
        ), patch(
            "src.agent_storage.persist_runtime_state",
            new_callable=AsyncMock,
        ):
            result = await handle_quick_resume({"_agent_uuid": "test-uuid"})
            text = json.loads(result[0].text)
            data = text.get("data", text)
            assert data.get("success") is True or data.get("recovered") is True

    @pytest.mark.asyncio
    async def test_quick_resume_allows_low_legacy_coherence(self):
        # C(V) below 0.5 means negative signed V, not poor health. Low risk and
        # no active void remain sufficient for the fast recovery path.
        from src.mcp_handlers.lifecycle.self_recovery import handle_quick_resume

        mock_server = self._make_mock_server(coherence=0.05, risk=0.2)

        with patch(
            "src.mcp_handlers.lifecycle.self_recovery.require_registered_agent",
            return_value=("test-agent", None),
        ), patch(
            "src.mcp_handlers.lifecycle.self_recovery.verify_agent_ownership",
            return_value=True,
        ), patch(
            "src.mcp_handlers.lifecycle.self_recovery.mcp_server",
            mock_server,
        ), patch(
            "src.mcp_handlers.lifecycle.self_recovery.store_discovery_internal",
            new_callable=AsyncMock,
            create=True,
        ), patch(
            "src.agent_storage.set_response_waiting", return_value=True,
        ), patch(
            "src.agent_storage.persist_runtime_state",
            new_callable=AsyncMock,
        ):
            result = await handle_quick_resume({"_agent_uuid": "test-uuid"})
            text = json.loads(result[0].text)
            data = text.get("data", text)
            assert data.get("success") is True or data.get("recovered") is True
            assert data["recovery_policy"]["diagnostic_inputs"]["coherence"][
                "authoritative"
            ] is False

    @pytest.mark.asyncio
    async def test_quick_resume_high_risk_still_refused_at_good_coherence(self):
        # Re-anchoring the coherence gate must NOT weaken the substantive safety
        # gate: a genuinely risky agent (risk > 0.40) is refused even at healthy
        # coherence.
        from src.mcp_handlers.lifecycle.self_recovery import handle_quick_resume

        mock_server = self._make_mock_server(coherence=0.7, risk=0.6)

        with patch(
            "src.mcp_handlers.lifecycle.self_recovery.require_registered_agent",
            return_value=("test-agent", None),
        ), patch(
            "src.mcp_handlers.lifecycle.self_recovery.verify_agent_ownership",
            return_value=True,
        ), patch(
            "src.mcp_handlers.lifecycle.self_recovery.mcp_server",
            mock_server,
        ), patch(
            "src.agent_storage.persist_runtime_state",
            new_callable=AsyncMock,
        ):
            result = await handle_quick_resume({"_agent_uuid": "test-uuid"})
            text = json.loads(result[0].text)
            assert "error" in text or "NOT_SAFE" in str(text)

    @pytest.mark.asyncio
    async def test_quick_resume_unsafe_state(self):
        from src.mcp_handlers.lifecycle.self_recovery import handle_quick_resume
        mock_server = self._make_mock_server(coherence=0.4, risk=0.6)

        with patch(
            "src.mcp_handlers.lifecycle.self_recovery.require_registered_agent",
            return_value=("test-agent", None),
        ), patch(
            "src.mcp_handlers.lifecycle.self_recovery.verify_agent_ownership",
            return_value=True,
        ), patch(
            "src.mcp_handlers.lifecycle.self_recovery.mcp_server",
            mock_server,
        ):
            result = await handle_quick_resume({"_agent_uuid": "test-uuid"})
            text = json.loads(result[0].text)
            # Should fail with safety error
            assert "error" in text or "NOT_SAFE" in str(text)

    @pytest.mark.asyncio
    async def test_quick_resume_ownership_denied(self):
        from src.mcp_handlers.lifecycle.self_recovery import handle_quick_resume

        with patch(
            "src.mcp_handlers.lifecycle.self_recovery.require_registered_agent",
            return_value=("test-agent", None),
        ), patch(
            "src.mcp_handlers.lifecycle.self_recovery.verify_agent_ownership",
            return_value=False,
        ):
            result = await handle_quick_resume({"_agent_uuid": "test-uuid"})
            text = json.loads(result[0].text)
            assert "error" in text or "AUTH" in str(text)

    @pytest.mark.asyncio
    async def test_quick_resume_invalid_status(self):
        from src.mcp_handlers.lifecycle.self_recovery import handle_quick_resume
        mock_server = self._make_mock_server(status="deleted")

        with patch(
            "src.mcp_handlers.lifecycle.self_recovery.require_registered_agent",
            return_value=("test-agent", None),
        ), patch(
            "src.mcp_handlers.lifecycle.self_recovery.verify_agent_ownership",
            return_value=True,
        ), patch(
            "src.mcp_handlers.lifecycle.self_recovery.mcp_server",
            mock_server,
        ):
            result = await handle_quick_resume({"_agent_uuid": "test-uuid"})
            text = json.loads(result[0].text)
            assert "error" in text or "Cannot" in str(text)

    # P011 — persist the recovery attempt and the appropriate transition
    # before changing the cached agent.
    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", ["waiting_input", "paused"])
    async def test_quick_resume_persists_runtime_state(self, status):
        from src.mcp_handlers.lifecycle.self_recovery import handle_quick_resume
        mock_server = self._make_mock_server(status=status)

        with patch(
            "src.mcp_handlers.lifecycle.self_recovery.require_registered_agent",
            return_value=("test-agent", None),
        ), patch(
            "src.mcp_handlers.lifecycle.self_recovery.verify_agent_ownership",
            return_value=True,
        ), patch(
            "src.mcp_handlers.lifecycle.self_recovery.mcp_server",
            mock_server,
        ), patch(
            "src.mcp_handlers.lifecycle.self_recovery.store_discovery_internal",
            new_callable=AsyncMock,
            create=True,
        ), patch(
            "src.agent_storage.update_agent",
            new_callable=AsyncMock,
        ) as mock_update, patch(
            "src.agent_storage.set_response_waiting", return_value=True,
        ) as mock_wait, patch(
            "src.agent_storage.persist_runtime_state",
            new_callable=AsyncMock,
        ) as mock_persist:
            result = await handle_quick_resume({
                "_agent_uuid": "test-uuid",
                "reason": "soak passed",
            })
            text = json.loads(result[0].text)
            data = text.get("data", text)
            assert data.get("success") is True or data.get("recovered") is True

            attempt_call = mock_persist.await_args_list[0]
            assert attempt_call.args[0] == "test-uuid"
            assert attempt_call.kwargs["recovery_attempt_at"]
            if status == "waiting_input":
                mock_update.assert_not_awaited()
                mock_persist.assert_awaited_once()
                mock_wait.assert_awaited_once()
                assert mock_wait.await_args.args == ("test-uuid",)
                assert mock_wait.await_args.kwargs["waiting"] is False
                event = mock_wait.await_args.kwargs["lifecycle_event"]
                assert mock_server.agent_metadata.get("test-uuid").response_completed is False
            else:
                mock_wait.assert_not_awaited()
                mock_update.assert_awaited_once_with("test-uuid", status="active")
                assert mock_persist.await_count == 2
                call = mock_persist.await_args_list[-1]
                assert call.args[0] == "test-uuid"
                assert call.kwargs["paused_at"] is None
                assert call.kwargs["loop_detected_at"] is None
                assert call.kwargs["loop_cooldown_until"] is None
                event = call.kwargs["append_lifecycle_event"]
            assert event["event"] == "quick_resumed"
            assert "soak passed" in event["reason"]
            assert "timestamp" in event

    @pytest.mark.asyncio
    async def test_quick_resume_persist_failure_returns_persist_failed(self):
        """If update_agent raises, handler returns PERSIST_FAILED and meta is
        NOT mutated to active — prevents in-memory/DB divergence."""
        from src.mcp_handlers.lifecycle.self_recovery import handle_quick_resume
        mock_server = self._make_mock_server(status="paused")
        meta = mock_server.agent_metadata.get("test-uuid")

        update_agent_mock = AsyncMock(side_effect=RuntimeError("db down"))

        with patch(
            "src.mcp_handlers.lifecycle.self_recovery.require_registered_agent",
            return_value=("test-agent", None),
        ), patch(
            "src.mcp_handlers.lifecycle.self_recovery.verify_agent_ownership",
            return_value=True,
        ), patch(
            "src.mcp_handlers.lifecycle.self_recovery.mcp_server",
            mock_server,
        ), patch(
            "src.mcp_handlers.lifecycle.self_recovery.store_discovery_internal",
            new_callable=AsyncMock,
            create=True,
        ), patch(
            "src.agent_storage.update_agent",
            update_agent_mock,
        ), patch(
            "src.agent_storage.persist_runtime_state",
            new_callable=AsyncMock,
        ):
            result = await handle_quick_resume({"_agent_uuid": "test-uuid"})
            text = json.loads(result[0].text)
            assert "PERSIST_FAILED" in str(text)
            # Critical: in-memory status was NOT flipped to active, and
            # add_lifecycle_event was not called — proves no field above
            # the try block was hoisted into a pre-persist mutation.
            assert meta.status != "active"
            meta.add_lifecycle_event.assert_not_called()


# ============================================================================
# handle_operator_resume_agent
# ============================================================================

class TestOperatorResumeAgent:

    @pytest.fixture(autouse=True)
    def _as_operator(self):
        """These calls target another agent, so the caller holds the operator token."""
        with operator_caller():
            yield


    def _make_mock_server(self, caller_label="Operator", caller_tags=None,
                          target_coherence=0.6, target_risk=0.3,
                          target_void_active=False, target_void_value=0.0,
                          target_status="paused"):
        mock_server = MagicMock()

        # Caller metadata
        caller_meta = MagicMock()
        caller_meta.label = caller_label
        caller_meta.tags = caller_tags or []

        # Target metadata
        target_meta = MagicMock()
        target_meta.status = target_status
        target_meta.paused_at = None

        _metadata_store = {
            "caller-uuid": caller_meta,
            "target-uuid": target_meta,
        }
        metadata = MagicMock()
        metadata.get = lambda k, d=None: _metadata_store.get(k, d)
        metadata.__contains__ = lambda self, k: k in _metadata_store
        mock_server.agent_metadata = metadata

        # Target monitor
        mock_monitor = MagicMock()
        mock_monitor.state.coherence = target_coherence
        mock_monitor.state.void_active = target_void_active
        mock_monitor.state.V = target_void_value
        mock_monitor.get_metrics.return_value = {
            "risk_score": target_risk,
            "risk_score_source": "resolved",
            "mean_risk": target_risk,
        }
        mock_server.get_or_create_monitor.return_value = mock_monitor

        return mock_server

    @pytest.mark.asyncio
    async def test_operator_can_resume(self):
        from src.mcp_handlers.lifecycle.self_recovery import handle_operator_resume_agent
        mock_server = self._make_mock_server()

        with patch(
            "src.mcp_handlers.lifecycle.self_recovery.require_registered_agent",
            return_value=("caller-agent", None),
        ), patch(
            "src.mcp_handlers.lifecycle.self_recovery.mcp_server",
            mock_server,
        ), patch(
            "src.mcp_handlers.lifecycle.self_recovery.store_discovery_internal",
            new_callable=AsyncMock,
            create=True,
        ), patch(
            "src.agent_storage.update_agent",
            new_callable=AsyncMock,
        ), patch(
            "src.agent_storage.persist_runtime_state",
            new_callable=AsyncMock,
        ):
            result = await handle_operator_resume_agent({
                "_agent_uuid": "caller-uuid",
                "target_agent_id": "target-uuid",
                "reason": "Agent stuck after timeout",
            })
            text = json.loads(result[0].text)
            data = text.get("data", text)
            assert data.get("success") is True

    @pytest.mark.asyncio
    async def test_operator_low_legacy_coherence_is_not_a_safety_limit(self):
        from src.mcp_handlers.lifecycle.self_recovery import handle_operator_resume_agent
        mock_server = self._make_mock_server(
            target_coherence=0.05,
            target_risk=0.3,
        )

        with patch(
            "src.mcp_handlers.lifecycle.self_recovery.require_registered_agent",
            return_value=("caller-agent", None),
        ), patch(
            "src.mcp_handlers.lifecycle.self_recovery.mcp_server",
            mock_server,
        ), patch(
            "src.mcp_handlers.lifecycle.self_recovery.store_discovery_internal",
            new_callable=AsyncMock,
            create=True,
        ), patch(
            "src.agent_storage.update_agent",
            new_callable=AsyncMock,
        ), patch(
            "src.agent_storage.persist_runtime_state",
            new_callable=AsyncMock,
        ):
            result = await handle_operator_resume_agent({
                "_agent_uuid": "caller-uuid",
                "target_agent_id": "target-uuid",
                "reason": "Controller direction is not health evidence",
            })
            text = json.loads(result[0].text)
            data = text.get("data", text)
            assert data["success"] is True
            assert data["recovery_policy"]["diagnostic_inputs"]["coherence"][
                "authoritative"
            ] is False

    @pytest.mark.asyncio
    async def test_non_operator_rejected(self):
        from src.mcp_handlers.lifecycle.self_recovery import handle_operator_resume_agent
        mock_server = self._make_mock_server(caller_label="Regular Agent")

        with no_operator(), patch(
            "src.mcp_handlers.lifecycle.self_recovery.require_registered_agent",
            return_value=("caller-agent", None),
        ), patch(
            "src.mcp_handlers.lifecycle.self_recovery.mcp_server",
            mock_server,
        ):
            result = await handle_operator_resume_agent({
                "_agent_uuid": "caller-uuid",
                "target_agent_id": "target-uuid",
                "reason": "Trying to resume",
            })
            text = json.loads(result[0].text)
            assert "error" in text or "NOT_OPERATOR" in str(text)

    @pytest.mark.asyncio
    async def test_operator_label_or_tag_without_token_is_rejected(self):
        """A self-claimed operator label/tag never grants standing (GHSA-r9q5-7j8h-82rr)."""
        from src.mcp_handlers.lifecycle.self_recovery import handle_operator_resume_agent
        mock_server = self._make_mock_server(
            caller_label="Operator",
            caller_tags=["operator", "admin"],
        )

        with no_operator(), patch(
            "src.mcp_handlers.lifecycle.self_recovery.require_registered_agent",
            return_value=("caller-agent", None),
        ), patch(
            "src.mcp_handlers.lifecycle.self_recovery.mcp_server",
            mock_server,
        ), patch(
            "src.mcp_handlers.lifecycle.self_recovery.store_discovery_internal",
            new_callable=AsyncMock,
            create=True,
        ), patch(
            "src.agent_storage.update_agent",
            new_callable=AsyncMock,
        ), patch(
            "src.agent_storage.persist_runtime_state",
            new_callable=AsyncMock,
        ):
            result = await handle_operator_resume_agent({
                "_agent_uuid": "caller-uuid",
                "target_agent_id": "target-uuid",
                "reason": "Recovering stuck agent",
            })
            text = json.loads(result[0].text)
            assert text.get("success") is False
            assert text.get("error_code") == "NOT_OPERATOR"

    @pytest.mark.asyncio
    async def test_hard_limit_void_active(self):
        from src.mcp_handlers.lifecycle.self_recovery import handle_operator_resume_agent
        mock_server = self._make_mock_server(
            target_void_active=True,
            target_void_value=0.9,
        )

        with patch(
            "src.mcp_handlers.lifecycle.self_recovery.require_registered_agent",
            return_value=("caller-agent", None),
        ), patch(
            "src.mcp_handlers.lifecycle.self_recovery.mcp_server",
            mock_server,
        ):
            result = await handle_operator_resume_agent({
                "_agent_uuid": "caller-uuid",
                "target_agent_id": "target-uuid",
                "reason": "Trying to force resume",
            })
            text = json.loads(result[0].text)
            assert "error" in text or "VOID" in str(text)

    @pytest.mark.asyncio
    async def test_hard_limit_extreme_risk(self):
        from src.mcp_handlers.lifecycle.self_recovery import handle_operator_resume_agent
        mock_server = self._make_mock_server(target_risk=0.85)

        with patch(
            "src.mcp_handlers.lifecycle.self_recovery.require_registered_agent",
            return_value=("caller-agent", None),
        ), patch(
            "src.mcp_handlers.lifecycle.self_recovery.mcp_server",
            mock_server,
        ):
            result = await handle_operator_resume_agent({
                "_agent_uuid": "caller-uuid",
                "target_agent_id": "target-uuid",
                "reason": "Trying despite high risk",
            })
            text = json.loads(result[0].text)
            assert "error" in text or "RISK" in str(text)

    @pytest.mark.asyncio
    async def test_soft_limit_blocks_without_force(self):
        from src.mcp_handlers.lifecycle.self_recovery import handle_operator_resume_agent
        mock_server = self._make_mock_server(target_risk=0.65, target_coherence=0.35)

        with patch(
            "src.mcp_handlers.lifecycle.self_recovery.require_registered_agent",
            return_value=("caller-agent", None),
        ), patch(
            "src.mcp_handlers.lifecycle.self_recovery.mcp_server",
            mock_server,
        ):
            result = await handle_operator_resume_agent({
                "_agent_uuid": "caller-uuid",
                "target_agent_id": "target-uuid",
                "reason": "Trying with elevated risk",
            })
            text = json.loads(result[0].text)
            assert "error" in text or "SOFT_SAFETY" in str(text)

    @pytest.mark.asyncio
    async def test_soft_limit_bypassed_with_force(self):
        from src.mcp_handlers.lifecycle.self_recovery import handle_operator_resume_agent
        mock_server = self._make_mock_server(target_risk=0.65, target_coherence=0.35)

        with patch(
            "src.mcp_handlers.lifecycle.self_recovery.require_registered_agent",
            return_value=("caller-agent", None),
        ), patch(
            "src.mcp_handlers.lifecycle.self_recovery.mcp_server",
            mock_server,
        ), patch(
            "src.mcp_handlers.lifecycle.self_recovery.store_discovery_internal",
            new_callable=AsyncMock,
            create=True,
        ), patch(
            "src.agent_storage.update_agent",
            new_callable=AsyncMock,
        ), patch(
            "src.agent_storage.persist_runtime_state",
            new_callable=AsyncMock,
        ):
            result = await handle_operator_resume_agent({
                "_agent_uuid": "caller-uuid",
                "target_agent_id": "target-uuid",
                "reason": "Force resuming despite soft limits",
                "force": True,
            })
            text = json.loads(result[0].text)
            data = text.get("data", text)
            assert data.get("success") is True
            assert data.get("force_used") is True

    # =====================================================================
    # Watcher P011 — persist_runtime_state must be called with the
    # paused_at/loop_detector clears + lifecycle event, and a persist
    # failure must NOT mutate in-memory state. Mirrors the fix-resume
    # pattern from operations.py:80-109 / resume.py 3a0de6b.
    # =====================================================================

    @pytest.mark.asyncio
    async def test_operator_resume_persists_runtime_state(self):
        from src.mcp_handlers.lifecycle.self_recovery import handle_operator_resume_agent
        mock_server = self._make_mock_server()

        with patch(
            "src.mcp_handlers.lifecycle.self_recovery.require_registered_agent",
            return_value=("caller-agent", None),
        ), patch(
            "src.mcp_handlers.lifecycle.self_recovery.mcp_server",
            mock_server,
        ), patch(
            "src.mcp_handlers.lifecycle.self_recovery.store_discovery_internal",
            new_callable=AsyncMock,
            create=True,
        ), patch(
            "src.agent_storage.update_agent",
            new_callable=AsyncMock,
        ) as mock_update, patch(
            "src.agent_storage.persist_runtime_state",
            new_callable=AsyncMock,
        ) as mock_persist:
            result = await handle_operator_resume_agent({
                "_agent_uuid": "caller-uuid",
                "target_agent_id": "target-uuid",
                "reason": "Stuck agent recovery",
            })
            text = json.loads(result[0].text)
            data = text.get("data", text)
            assert data.get("success") is True

            mock_update.assert_awaited_once_with("target-uuid", status="active")
            mock_persist.assert_awaited_once()
            # First positional arg is the agent UUID; the rest are kwargs.
            call = mock_persist.await_args
            assert call.args[0] == "target-uuid"
            assert call.kwargs["paused_at"] is None
            assert call.kwargs["loop_detected_at"] is None
            assert call.kwargs["loop_cooldown_until"] is None
            event = call.kwargs["append_lifecycle_event"]
            assert event["event"] == "operator_resumed"
            assert "caller-uuid" in event["reason"]
            assert "Stuck agent recovery" in event["reason"]
            assert "timestamp" in event

    @pytest.mark.asyncio
    async def test_operator_resume_persist_failure_returns_persist_failed(self):
        """If update_agent raises, handler returns PERSIST_FAILED and target_meta
        is NOT mutated to active — prevents in-memory/DB divergence."""
        from src.mcp_handlers.lifecycle.self_recovery import handle_operator_resume_agent
        mock_server = self._make_mock_server(target_status="paused")
        target_meta = mock_server.agent_metadata.get("target-uuid")

        update_agent_mock = AsyncMock(side_effect=RuntimeError("db down"))

        with patch(
            "src.mcp_handlers.lifecycle.self_recovery.require_registered_agent",
            return_value=("caller-agent", None),
        ), patch(
            "src.mcp_handlers.lifecycle.self_recovery.mcp_server",
            mock_server,
        ), patch(
            "src.mcp_handlers.lifecycle.self_recovery.store_discovery_internal",
            new_callable=AsyncMock,
            create=True,
        ), patch(
            "src.agent_storage.update_agent",
            update_agent_mock,
        ), patch(
            "src.agent_storage.persist_runtime_state",
            new_callable=AsyncMock,
        ):
            result = await handle_operator_resume_agent({
                "_agent_uuid": "caller-uuid",
                "target_agent_id": "target-uuid",
                "reason": "Stuck",
            })
            text = json.loads(result[0].text)
            assert "PERSIST_FAILED" in str(text)
            # Critical: in-memory status was NOT flipped to active, and
            # add_lifecycle_event was not called — proves no field above
            # the try block was hoisted into a pre-persist mutation.
            assert target_meta.status != "active"
            target_meta.add_lifecycle_event.assert_not_called()

    @pytest.mark.asyncio
    async def test_missing_target_agent_id(self):
        from src.mcp_handlers.lifecycle.self_recovery import handle_operator_resume_agent
        with patch(
            "src.mcp_handlers.lifecycle.self_recovery.require_registered_agent",
            return_value=("caller-agent", None),
        ):
            result = await handle_operator_resume_agent({
                "_agent_uuid": "caller-uuid",
            })
            text = json.loads(result[0].text)
            assert "error" in text or "MISSING_TARGET" in str(text)
