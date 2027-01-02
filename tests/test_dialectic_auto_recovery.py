"""Tests for issue #3888: automated dialectic recovery auth & honest attribution.

Server-initiated automatic dialectic recovery after a circuit-breaker pause must:
1. Work for reloaded / modern identity_v2 agents that carry no plaintext ``meta.api_key``.
2. Authorize strictly via an allowlisted in-process ``AutomatedTrigger`` (never
   forged from JSON/MCP/REST, never subclassed, and stripped by ``params_step``),
   while running in an isolated ContextVar context so the paused agent's request
   binding or BEAM ``lat.v1`` proof is never borrowed or replayed.
3. Attribute automated actions honestly to ``SYSTEM_RECOVERY_ACTOR_ID`` (``"system"``)
   across session metadata, thesis messages, audit events, and KG discoveries
   rather than impersonating the paused agent.
4. Enforce durable pause-generation freshness (stale tasks skip cleanly) and
   fail closed under enforced BEAM dialectic identity binding without invoking
   ``_safety_net_resume``.
5. Preserve strict caller-binding enforcement for manual ``submit_thesis``,
   ``submit_antithesis``, ``submit_synthesis``, and ``request_dialectic_review``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.dialectic_protocol import (
    AUTOMATED_RECOVERY_TRIGGER_SOURCES,
    AutomatedTrigger,
    DialecticMessage,
    DialecticPhase,
    DialecticSession,
    SYSTEM_RECOVERY_ACTOR_ID,
)
from src.mcp_handlers.dialectic.actionability import (
    AUTO_RECOVERY_INITIATION_SCHEMA,
    AUTO_RECOVERY_INITIATION_STATE_KEY,
)
from src.mcp_handlers.dialectic.auth import (
    automated_recovery_trigger_source,
    is_automated_recovery_trigger,
)
from src.mcp_handlers.dialectic.handlers import (
    handle_llm_assisted_dialectic,
    handle_request_dialectic_review,
    handle_submit_antithesis,
    handle_submit_synthesis,
    handle_submit_thesis,
)
from src.mcp_handlers.dialectic.resolution_helpers import _recorded_trigger_source
from src.mcp_handlers.dialectic.session import ACTIVE_SESSIONS
from tests.helpers import parse_result, successful_dialectic_message_append


@pytest.fixture(autouse=True)
def _clear_active_sessions():
    ACTIVE_SESSIONS.clear()
    yield
    ACTIVE_SESSIONS.clear()

PAUSED_UUID = "11111111-1111-4111-8111-111111111111"
PEER_UUID = "22222222-2222-4222-8222-222222222222"
OTHER_UUID = "33333333-3333-4333-8333-333333333333"

PHASE_SUB = "src.mcp_handlers.dialectic.phase_submission"
LLM_MOD = "src.mcp_handlers.dialectic.llm_assisted"
RES_MOD = "src.mcp_handlers.dialectic.resolution_helpers"
AUTH_MOD = "src.mcp_handlers.dialectic.auth"
LLM_DEL = "src.mcp_handlers.support.llm_delegation"


def _reloaded_meta(
    agent_id: str = PAUSED_UUID,
    *,
    status: str = "paused",
    api_key: str | None = "",
    paused_at: str | None = "2027-01-02T00:00:00+00:00",
    tags: list[str] | None = None,
):
    """Build metadata mimicking a PostgreSQL reload / identity_v2 mint (no plaintext api_key)."""
    meta = SimpleNamespace(
        agent_id=agent_id,
        agent_uuid=agent_id,
        status=status,
        api_key=api_key,
        api_key_hash="",
        paused_at=paused_at,
        public_agent_id=f"Agent_{agent_id[:8]}",
        structured_id=f"agent_{agent_id[:8]}",
        display_name=f"agent-{agent_id[:8]}",
        label=f"agent-{agent_id[:8]}",
        auto_label=None,
        model_type="test-model",
        tags=list(tags or []),
        dialectic_conditions=[],
        lifecycle_events=[],
        recent_update_timestamps=[],
        recent_decisions=[],
        loop_cooldown_until=None,
        loop_detected_at=None,
        last_update=None,
        total_updates=1,
        add_lifecycle_event=MagicMock(),
        add_recent_update=MagicMock(),
    )
    return meta


def _mock_server(metadata: dict):
    server = MagicMock()
    server.agent_metadata = metadata
    server.monitors = {}
    server.ensure_metadata_loaded = MagicMock()
    server.load_metadata_async = AsyncMock()
    return server


def _pause_binding(
    *,
    paused: bool = True,
    token: str | None = "2027-01-02T00:00:00+00:00",
):
    return {
        "pause_effect_required": paused,
        "pause_token": token if paused else None,
        "status": "paused" if paused else "active",
    }


def _full_llm_result(recommendation: str = "RESUME"):
    return {
        "success": True,
        "recommendation": recommendation,
        "antithesis": {
            "position": "refine" if recommendation == "RESUME" else "dispute",
            "concerns": ["High complexity spike"],
            "counter_reasoning": "Reduce scope before resuming",
            "grounding_cited": "monitor metrics",
        },
        "synthesis": {
            "recommendation": recommendation,
            "agreed_root_cause": "Looping on elevated risk",
            "merged_conditions": ["Reduce task complexity", "Verify output before retrying"],
            "reasoning": "Conditions bound the next step",
        },
    }


class TestAutomatedTriggerGuard:
    def test_exact_type_and_allowlist_required(self):
        class SubclassTrigger(AutomatedTrigger):
            pass

        assert "circuit_breaker" in AUTOMATED_RECOVERY_TRIGGER_SOURCES
        assert automated_recovery_trigger_source(
            {"trigger_source": AutomatedTrigger("circuit_breaker")}
        ) == "circuit_breaker"
        assert is_automated_recovery_trigger(
            {"trigger_source": AutomatedTrigger("circuit_breaker")}
        ) is True

        # Plain JSON strings, subclasses, empty/whitespace, and unlisted triggers fail closed.
        for bad in (
            "circuit_breaker",
            SubclassTrigger("circuit_breaker"),
            AutomatedTrigger(""),
            AutomatedTrigger("   "),
            AutomatedTrigger("drift_detection"),
            AutomatedTrigger("manual"),
            None,
            123,
        ):
            assert automated_recovery_trigger_source({"trigger_source": bad}) is None
            assert is_automated_recovery_trigger({"trigger_source": bad}) is False

        # _recorded_trigger_source also rejects subclasses and whitespace-only values.
        assert _recorded_trigger_source({"trigger_source": SubclassTrigger("circuit_breaker")}) == "manual"
        assert _recorded_trigger_source({"trigger_source": AutomatedTrigger("   ")}) == "manual"
        assert _recorded_trigger_source({"trigger_source": AutomatedTrigger("drift_detection")}) == "drift_detection"

    def test_params_step_strips_trigger_source_and_expected_pause_token(self):
        from src.mcp_handlers.middleware.params_step import remove_reserved_dispatch_keys

        payload = {
            "action": "request",
            "agent_id": PAUSED_UUID,
            "trigger_source": "circuit_breaker",
            "_expected_pause_token": "tok-1",
            "kwargs": json.dumps({
                "trigger_source": "circuit_breaker",
                "_expected_pause_token": "tok-2",
                "reason": "legit",
            }),
        }
        remove_reserved_dispatch_keys(payload)
        assert "trigger_source" not in payload
        assert "_expected_pause_token" not in payload
        nested = json.loads(payload["kwargs"])
        assert "trigger_source" not in nested
        assert "_expected_pause_token" not in nested
        assert nested["reason"] == "legit"

    def test_protocol_submit_thesis_requires_in_process_trigger_and_system_actor(self):
        class SubclassTrigger(AutomatedTrigger):
            pass

        session = DialecticSession(
            paused_agent_id=PAUSED_UUID,
            reviewer_agent_id="llm-synthetic-reviewer",
            session_type="recovery",
            trigger_source="circuit_breaker",
        )
        now = datetime.now(timezone.utc).isoformat()
        sys_msg = DialecticMessage(
            phase="thesis",
            agent_id=SYSTEM_RECOVERY_ACTOR_ID,
            timestamp=now,
            root_cause="Circuit breaker pause",
            proposed_conditions=["Reduce complexity"],
            reasoning="Server-generated recovery thesis",
        )

        # Without automated_trigger, system actor is rejected.
        assert session.submit_thesis(sys_msg)["success"] is False
        # Plain string or subclass trigger is rejected.
        assert session.submit_thesis(sys_msg, automated_trigger="circuit_breaker")["success"] is False
        assert session.submit_thesis(
            sys_msg, automated_trigger=SubclassTrigger("circuit_breaker")
        )["success"] is False
        # Unlisted trigger is rejected.
        assert session.submit_thesis(
            sys_msg, automated_trigger=AutomatedTrigger("drift_detection")
        )["success"] is False

        # Automated trigger MUST NOT impersonate paused_agent_id.
        impersonating_msg = DialecticMessage(
            phase="thesis",
            agent_id=PAUSED_UUID,
            timestamp=now,
            root_cause="Circuit breaker pause",
            proposed_conditions=["Reduce complexity"],
            reasoning="Impersonated thesis",
        )
        impersonated = session.submit_thesis(
            impersonating_msg, automated_trigger=AutomatedTrigger("circuit_breaker")
        )
        assert impersonated["success"] is False
        assert SYSTEM_RECOVERY_ACTOR_ID in impersonated["error"]

        # Mismatched session.trigger_source is rejected.
        manual_session = DialecticSession(
            paused_agent_id=PAUSED_UUID,
            reviewer_agent_id="llm-synthetic-reviewer",
            session_type="recovery",
            trigger_source="manual",
        )
        assert manual_session.submit_thesis(
            sys_msg, automated_trigger=AutomatedTrigger("circuit_breaker")
        )["success"] is False

        # Valid exact-type AutomatedTrigger + system actor + matching session succeeds.
        ok = session.submit_thesis(
            sys_msg, automated_trigger=AutomatedTrigger("circuit_breaker")
        )
        assert ok["success"] is True
        assert session.phase == DialecticPhase.ANTITHESIS
        assert session.transcript[-1].agent_id == SYSTEM_RECOVERY_ACTOR_ID


class TestReloadedAgentAutoRecoveryEndToEnd:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("api_key", ["", None])
    async def test_reloaded_agent_peer_auto_recovery_succeeds_without_api_key(
        self, monkeypatch, api_key
    ):
        from src import agent_loop_detection as ald
        from src.mcp_handlers import context as mcp_context

        monkeypatch.setenv("UNITARES_DIALECTIC_BEAM_RESOLUTION", "0")
        monkeypatch.setenv("UNITARES_LEASE_IDENTITY_BINDING", "off")

        pause_token = "2027-01-02T01:02:03+00:00"
        paused_meta = _reloaded_meta(
            PAUSED_UUID, status="paused", api_key=api_key, paused_at=pause_token
        )
        peer_meta = _reloaded_meta(
            PEER_UUID, status="active", api_key="", paused_at=None
        )
        metadata = {PAUSED_UUID: paused_meta, PEER_UUID: peer_meta}
        server = _mock_server(metadata)

        pg_create = AsyncMock(return_value={"session_id": "s", "created": True})
        emit = AsyncMock()
        observed_ctx: dict[str, object] = {}

        orig_pg_create = pg_create

        async def _capture_create(**kwargs):
            observed_ctx["agent_id"] = mcp_context.get_context_agent_id()
            observed_ctx["resolved_agent_id"] = mcp_context.get_context_resolved_agent_id()
            observed_ctx["proof_origin"] = mcp_context.get_session_proof_origin()
            observed_ctx["credential_proof"] = mcp_context.get_credential_proof_uuid()
            return await orig_pg_create(**kwargs)

        # Simulate ambient caller ContextVars (as if invoked from a bound check-in request).
        ctx_tok = mcp_context.set_session_context(
            client_session_id="caller-csid", agent_id=PAUSED_UUID
        )
        mcp_context.update_context_agent_id(PAUSED_UUID)
        proof_tok = mcp_context.set_session_proof_origin("caller_asserted")
        cred_tok = mcp_context.set_credential_proof_uuid(PAUSED_UUID)

        try:
            with (
                patch.object(ald, "agent_metadata", metadata),
                patch.object(ald, "monitors", {}),
                patch.object(ald.asyncio, "sleep", new=AsyncMock()),
                patch.object(ald, "load_metadata_async", new=AsyncMock()),
                patch("src.mcp_handlers.shared.get_mcp_server", return_value=server),
                patch(f"{PHASE_SUB}.mcp_server", server),
                patch(f"{RES_MOD}.mcp_server", server),
                patch(f"{PHASE_SUB}.is_agent_in_active_session", new=AsyncMock(return_value=False)),
                patch(
                    "src.mcp_handlers.dialectic.reviewer.select_reviewer",
                    new=AsyncMock(return_value=PEER_UUID),
                ),
                patch(
                    f"{PHASE_SUB}.select_reviewer",
                    new=AsyncMock(return_value=PEER_UUID),
                ),
                patch(
                    "src.agent_storage.read_authoritative_pause_binding",
                    new=AsyncMock(return_value=_pause_binding(paused=True, token=pause_token)),
                ),
                patch(f"{PHASE_SUB}.beam_create_session", new=AsyncMock(return_value=None)),
                patch(f"{PHASE_SUB}.pg_create_session", side_effect=_capture_create),
                patch(f"{PHASE_SUB}._emit_dialectic_event", emit),
            ):
                await ald._auto_initiate_dialectic_recovery(
                    PAUSED_UUID,
                    "High risk score",
                    expected_pause_token=pause_token,
                )

            # Ambient caller ContextVars must be restored after direct call returns.
            assert mcp_context.get_context_resolved_agent_id() == PAUSED_UUID
        finally:
            mcp_context.reset_credential_proof_uuid(cred_tok)
            mcp_context.reset_session_proof_origin(proof_tok)
            mcp_context.reset_session_context(ctx_tok)

        # Handler ran with scrubbed ContextVars (never borrowed caller binding/proof).
        assert observed_ctx == {
            "agent_id": None,
            "resolved_agent_id": None,
            "proof_origin": None,
            "credential_proof": None,
        }

        pg_create.assert_awaited_once()
        create_kwargs = pg_create.await_args.kwargs
        assert create_kwargs["paused_agent_id"] == PAUSED_UUID
        assert create_kwargs["reviewer_agent_id"] == PEER_UUID
        assert create_kwargs["session_type"] == "recovery"
        assert create_kwargs["trigger_source"] == "circuit_breaker"

        auto_init = create_kwargs["paused_agent_state"][AUTO_RECOVERY_INITIATION_STATE_KEY]
        assert auto_init["schema"] == AUTO_RECOVERY_INITIATION_SCHEMA
        assert auto_init["initiated_by"] == SYSTEM_RECOVERY_ACTOR_ID
        assert auto_init["trigger_source"] == "circuit_breaker"
        assert auto_init["on_behalf_of_agent_id"] == PAUSED_UUID
        assert auto_init["auth_mode"] == "in_process_automated_trigger"
        assert auto_init["agent_credential_used"] is False
        assert auto_init["pause_token"] == pause_token

        emit.assert_awaited_once()
        assert emit.await_args.args[0] == "dialectic_opened"
        assert emit.await_args.kwargs["initiated_by"] == SYSTEM_RECOVERY_ACTOR_ID
        assert emit.await_args.kwargs["trigger_source"] == "circuit_breaker"
        assert emit.await_args.kwargs["auth_mode"] == "in_process_automated_trigger"
        assert emit.await_args.kwargs["agent_credential_used"] is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("api_key", ["", None])
    async def test_reloaded_agent_llm_auto_recovery_attributes_thesis_and_discovery_to_system(
        self, monkeypatch, api_key
    ):
        from src import agent_loop_detection as ald
        from src.mcp_handlers.dialectic.actionability import (
            _ResolutionCommitResult,
            _ResolutionEffectResult,
        )

        monkeypatch.setenv("UNITARES_DIALECTIC_BEAM_RESOLUTION", "0")
        monkeypatch.setenv("UNITARES_LEASE_IDENTITY_BINDING", "off")
        monkeypatch.delenv("UNITARES_DIALECTIC_REVIEWER_HOSTS", raising=False)
        monkeypatch.delenv("UNITARES_DIALECTIC_REVIEWER_HOST", raising=False)

        pause_token = "2027-01-02T02:00:00+00:00"
        paused_meta = _reloaded_meta(
            PAUSED_UUID, status="paused", api_key=api_key, paused_at=pause_token
        )
        metadata = {PAUSED_UUID: paused_meta}
        server = _mock_server(metadata)

        pg_create = AsyncMock(return_value={"session_id": "s", "created": True})
        pg_add_msg = AsyncMock(side_effect=successful_dialectic_message_append)
        emit = AsyncMock()
        graph = MagicMock()
        graph.add_discovery = AsyncMock()
        run_llm = AsyncMock(return_value=_full_llm_result("RESUME"))

        with contextlib.ExitStack() as stack:
            for cm in (
                patch.object(ald, "agent_metadata", metadata),
                patch.object(ald, "monitors", {}),
                patch.object(ald.asyncio, "sleep", new=AsyncMock()),
                patch.object(ald, "load_metadata_async", new=AsyncMock()),
                patch("src.mcp_handlers.shared.get_mcp_server", return_value=server),
                patch(f"{PHASE_SUB}.mcp_server", server),
                patch(f"{LLM_MOD}.mcp_server", server),
                patch(f"{RES_MOD}.mcp_server", server),
                patch(f"{PHASE_SUB}.is_agent_in_active_session", new=AsyncMock(return_value=False)),
                patch(
                    "src.mcp_handlers.dialectic.reviewer.is_agent_in_active_session",
                    new=AsyncMock(return_value=False),
                ),
                patch(
                    "src.mcp_handlers.dialectic.reviewer.select_reviewer",
                    new=AsyncMock(return_value=None),
                ),
                patch(
                    "src.agent_storage.read_authoritative_pause_binding",
                    new=AsyncMock(return_value=_pause_binding(paused=True, token=pause_token)),
                ),
                patch(f"{LLM_DEL}.local_endpoint_refusal", return_value=None),
                patch(f"{LLM_DEL}.is_llm_available", new=AsyncMock(return_value=True)),
                patch(f"{LLM_DEL}.run_full_dialectic", run_llm),
                patch(f"{LLM_MOD}.pg_create_session", pg_create),
                patch(f"{RES_MOD}.pg_add_message", pg_add_msg),
                patch(
                    f"{LLM_MOD}._commit_converged_resolution",
                    new=AsyncMock(
                        return_value=_ResolutionCommitResult(True, False, "python_write")
                    ),
                ),
                patch(
                    f"{LLM_MOD}._apply_durable_resolution_effect",
                    new=AsyncMock(
                        return_value=_ResolutionEffectResult(
                            "applied", True, execution_result={"success": True, "status_changed": True}
                        )
                    ),
                ),
                patch(f"{LLM_MOD}._emit_dialectic_event", emit),
                patch("src.knowledge_graph.get_knowledge_graph", new=AsyncMock(return_value=graph)),
            ):
                stack.enter_context(cm)
            await ald._auto_initiate_dialectic_recovery(
                PAUSED_UUID,
                "Repeated high-risk loop",
                expected_pause_token=pause_token,
            )

        # LLM prompt thesis must disclose system authorship, never pretending the paused agent wrote it.
        prompt_thesis = run_llm.await_args.kwargs["thesis"]
        assert prompt_thesis["agent_id"] == SYSTEM_RECOVERY_ACTOR_ID
        assert prompt_thesis["subject_agent_id"] == PAUSED_UUID
        assert prompt_thesis["authored_by"] == "system_auto_recovery"
        assert prompt_thesis["trigger_source"] == "circuit_breaker"

        # Session row keeps paused_agent_id as subject and records server initiation metadata.
        pg_create.assert_awaited_once()
        create_kwargs = pg_create.await_args.kwargs
        assert create_kwargs["paused_agent_id"] == PAUSED_UUID
        assert create_kwargs["session_type"] == "recovery"
        assert create_kwargs["trigger_source"] == "circuit_breaker"
        auto_init = create_kwargs["paused_agent_state"][AUTO_RECOVERY_INITIATION_STATE_KEY]
        assert auto_init["initiated_by"] == SYSTEM_RECOVERY_ACTOR_ID
        assert auto_init["agent_credential_used"] is False
        assert auto_init["pause_token"] == pause_token

        # Thesis message in core.dialectic_messages is authored by "system", NOT PAUSED_UUID.
        thesis_call = pg_add_msg.await_args_list[0].kwargs
        assert thesis_call["message_type"] == "thesis"
        assert thesis_call["agent_id"] == SYSTEM_RECOVERY_ACTOR_ID
        assert thesis_call["agent_id"] != PAUSED_UUID
        prov = thesis_call["observed_metrics"]["thesis_provenance"]
        assert prov["author_kind"] == "server_automated_recovery"
        assert prov["authored_by"] == SYSTEM_RECOVERY_ACTOR_ID
        assert prov["on_behalf_of_agent_id"] == PAUSED_UUID
        assert prov["agent_authored"] is False
        assert prov["trigger_source"] == "circuit_breaker"
        assert prov["pause_token"] == pause_token

        # Audit events include dialectic_opened with explicit system attribution.
        opened_calls = [c for c in emit.await_args_list if c.args[0] == "dialectic_opened"]
        assert len(opened_calls) == 1
        assert opened_calls[0].kwargs["initiated_by"] == SYSTEM_RECOVERY_ACTOR_ID
        assert opened_calls[0].kwargs["trigger_source"] == "circuit_breaker"
        assert opened_calls[0].kwargs["auth_mode"] == "in_process_automated_trigger"
        assert opened_calls[0].kwargs["agent_credential_used"] is False

        # KG DiscoveryNode is authored by "system" with subject_agent_id in details/provenance.
        graph.add_discovery.assert_awaited_once()
        discovery = graph.add_discovery.await_args.args[0]
        assert discovery.agent_id == SYSTEM_RECOVERY_ACTOR_ID
        assert "auto-recovery" in discovery.tags
        details = json.loads(discovery.details)
        assert details["subject_agent_id"] == PAUSED_UUID
        assert details["initiated_by"] == SYSTEM_RECOVERY_ACTOR_ID
        assert details["thesis_author"] == SYSTEM_RECOVERY_ACTOR_ID
        assert details["trigger_source"] == "circuit_breaker"


class TestForgeryAndManualAuthPreservation:
    @pytest.mark.asyncio
    async def test_plain_string_trigger_source_cannot_bypass_request_ownership(self):
        metadata = {PAUSED_UUID: _reloaded_meta(PAUSED_UUID)}
        server = _mock_server(metadata)

        with (
            patch("src.mcp_handlers.shared.get_mcp_server", return_value=server),
            patch(f"{PHASE_SUB}.mcp_server", server),
            patch("src.mcp_handlers.context.get_context_agent_id", return_value=OTHER_UUID),
        ):
            for mode in ("auto", "llm"):
                res = parse_result(await handle_request_dialectic_review({
                    "agent_id": PAUSED_UUID,
                    "reason": "forged auto-recovery",
                    "reviewer_mode": mode,
                    "trigger_source": "circuit_breaker",  # plain JSON string!
                }))
                assert res["success"] is False
                assert res["error_code"] == "AUTH_REQUIRED"

    @pytest.mark.asyncio
    async def test_unlisted_automated_trigger_cannot_bypass_request_ownership(self):
        metadata = {PAUSED_UUID: _reloaded_meta(PAUSED_UUID)}
        server = _mock_server(metadata)

        with (
            patch("src.mcp_handlers.shared.get_mcp_server", return_value=server),
            patch(f"{PHASE_SUB}.mcp_server", server),
            patch("src.mcp_handlers.context.get_context_agent_id", return_value=OTHER_UUID),
        ):
            res = parse_result(await handle_request_dialectic_review({
                "agent_id": PAUSED_UUID,
                "reason": "unlisted trigger",
                "reviewer_mode": "auto",
                "trigger_source": AutomatedTrigger("drift_detection"),
            }))
            assert res["success"] is False
            assert res["error_code"] == "AUTH_REQUIRED"

    @pytest.mark.asyncio
    async def test_automated_peer_request_rejects_self_review_and_one_call_thesis(self):
        metadata = {PAUSED_UUID: _reloaded_meta(PAUSED_UUID)}
        server = _mock_server(metadata)

        with (
            patch("src.mcp_handlers.shared.get_mcp_server", return_value=server),
            patch(f"{PHASE_SUB}.mcp_server", server),
            patch(f"{PHASE_SUB}.is_agent_in_active_session", new=AsyncMock(return_value=False)),
        ):
            self_res = parse_result(await handle_request_dialectic_review({
                "agent_id": PAUSED_UUID,
                "reason": "Auto-recovery",
                "reviewer_mode": "self",
                "trigger_source": AutomatedTrigger("circuit_breaker"),
            }))
            assert self_res["success"] is False
            assert self_res["error_code"] == "AUTOMATED_SELF_REVIEW_NOT_ALLOWED"

            thesis_res = parse_result(await handle_request_dialectic_review({
                "agent_id": PAUSED_UUID,
                "reason": "Auto-recovery",
                "reviewer_mode": "auto",
                "root_cause": "should be rejected",
                "trigger_source": AutomatedTrigger("circuit_breaker"),
            }))
            assert thesis_res["success"] is False
            assert thesis_res["error_code"] == "AUTOMATED_ONE_CALL_THESIS_NOT_ALLOWED"

    @pytest.mark.asyncio
    async def test_submit_thesis_antithesis_synthesis_never_honor_automated_trigger(self):
        """Manual submit handlers remain strictly bound-caller-only even if given AutomatedTrigger."""
        metadata = {PAUSED_UUID: _reloaded_meta(PAUSED_UUID), PEER_UUID: _reloaded_meta(PEER_UUID, status="active")}
        server = _mock_server(metadata)

        with (
            patch(f"{AUTH_MOD}.mcp_server", server),
            patch("src.mcp_handlers.shared.get_mcp_server", return_value=server),
            patch("src.mcp_handlers.context.get_context_agent_id", return_value=None),
            patch("src.mcp_handlers.context.get_context_resolved_agent_id", return_value=None),
        ):
            trigger = AutomatedTrigger("circuit_breaker")
            thesis_res = parse_result(await handle_submit_thesis({
                "session_id": "sess-1",
                "agent_id": PAUSED_UUID,
                "root_cause": "rc",
                "proposed_conditions": ["c"],
                "reasoning": "r",
                "trigger_source": trigger,
            }))
            assert thesis_res["success"] is False
            assert thesis_res["error_code"] == "AUTH_REQUIRED"

            anti_res = parse_result(await handle_submit_antithesis({
                "session_id": "sess-1",
                "agent_id": PEER_UUID,
                "reasoning": "r",
                "trigger_source": trigger,
            }))
            assert anti_res["success"] is False
            assert anti_res["error_code"] == "AUTH_REQUIRED"

            synth_res = parse_result(await handle_submit_synthesis({
                "session_id": "sess-1",
                "agent_id": PAUSED_UUID,
                "agrees": True,
                "root_cause": "rc",
                "proposed_conditions": ["c"],
                "reasoning": "r",
                "trigger_source": trigger,
            }))
            assert synth_res["success"] is False
            assert synth_res["error_code"] == "AUTH_REQUIRED"

    @pytest.mark.asyncio
    async def test_direct_manual_llm_handler_refuses_cross_agent_bound_caller(self):
        metadata = {PAUSED_UUID: _reloaded_meta(PAUSED_UUID), OTHER_UUID: _reloaded_meta(OTHER_UUID, status="active")}
        server = _mock_server(metadata)

        with (
            patch("src.mcp_handlers.shared.get_mcp_server", return_value=server),
            patch(f"{LLM_MOD}.mcp_server", server),
            patch("src.mcp_handlers.context.get_context_agent_id", return_value=OTHER_UUID),
        ):
            res = parse_result(await handle_llm_assisted_dialectic({
                "agent_id": PAUSED_UUID,
                "root_cause": "impersonated llm call",
                "proposed_conditions": ["c"],
                "trigger_source": "circuit_breaker",  # plain string cannot bypass
            }))
            assert res["success"] is False
            assert res["error_code"] == "AUTH_REQUIRED"


class TestDurablePauseFreshnessAndBeamFailClosed:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "binding,expected_token,expected_skip_reason",
        [
            (_pause_binding(paused=False), "tok-1", "pause_not_active"),
            (_pause_binding(paused=True, token="tok-2"), "tok-1", "pause_generation_changed"),
        ],
    )
    async def test_stale_automated_recovery_skips_peer_and_llm_without_writes(
        self, monkeypatch, binding, expected_token, expected_skip_reason
    ):
        monkeypatch.setenv("UNITARES_DIALECTIC_BEAM_RESOLUTION", "0")
        monkeypatch.setenv("UNITARES_LEASE_IDENTITY_BINDING", "off")

        paused_meta = _reloaded_meta(
            PAUSED_UUID,
            status=binding["status"],
            paused_at=binding["pause_token"],
        )
        server = _mock_server({PAUSED_UUID: paused_meta})
        pg_create = AsyncMock()
        run_llm = AsyncMock(side_effect=AssertionError("LLM must not run for stale pause"))

        with (
            patch("src.mcp_handlers.shared.get_mcp_server", return_value=server),
            patch(f"{PHASE_SUB}.mcp_server", server),
            patch(f"{LLM_MOD}.mcp_server", server),
            patch(f"{RES_MOD}.mcp_server", server),
            patch(f"{PHASE_SUB}.is_agent_in_active_session", new=AsyncMock(return_value=False)),
            patch("src.agent_storage.read_authoritative_pause_binding", new=AsyncMock(return_value=binding)),
            patch(f"{PHASE_SUB}.pg_create_session", pg_create),
            patch(f"{LLM_MOD}.pg_create_session", pg_create),
            patch(f"{LLM_DEL}.run_full_dialectic", run_llm),
        ):
            peer_res = parse_result(await handle_request_dialectic_review({
                "agent_id": PAUSED_UUID,
                "reason": "Auto-recovery",
                "reviewer_mode": "auto",
                "trigger_source": AutomatedTrigger("circuit_breaker"),
                "_expected_pause_token": expected_token,
            }))
            assert peer_res["success"] is True
            assert peer_res["skipped"] is True
            assert peer_res["skip_reason"] == expected_skip_reason

            llm_res = parse_result(await handle_request_dialectic_review({
                "agent_id": PAUSED_UUID,
                "reason": "Auto-recovery",
                "reviewer_mode": "llm",
                "root_cause": "loop",
                "proposed_conditions": ["slow down"],
                "trigger_source": AutomatedTrigger("circuit_breaker"),
                "_expected_pause_token": expected_token,
            }))
            assert llm_res["success"] is True
            assert llm_res["skipped"] is True
            assert llm_res["skip_reason"] == expected_skip_reason

        pg_create.assert_not_awaited()
        run_llm.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_llm_auto_recovery_skips_when_pause_ends_during_llm_inference(self, monkeypatch):
        monkeypatch.setenv("UNITARES_DIALECTIC_BEAM_RESOLUTION", "0")
        monkeypatch.setenv("UNITARES_LEASE_IDENTITY_BINDING", "off")

        paused_meta = _reloaded_meta(PAUSED_UUID, status="paused", paused_at="tok-1")
        server = _mock_server({PAUSED_UUID: paused_meta})
        pg_create = AsyncMock()

        bindings = AsyncMock(
            side_effect=[
                _pause_binding(paused=True, token="tok-1"),
                _pause_binding(paused=False, token=None),
            ]
        )

        async def _llm_runs_while_agent_resumes(**kwargs):
            paused_meta.status = "active"
            paused_meta.paused_at = None
            return _full_llm_result("RESUME")

        with (
            patch("src.mcp_handlers.shared.get_mcp_server", return_value=server),
            patch(f"{PHASE_SUB}.mcp_server", server),
            patch(f"{LLM_MOD}.mcp_server", server),
            patch(f"{RES_MOD}.mcp_server", server),
            patch(f"{PHASE_SUB}.is_agent_in_active_session", new=AsyncMock(return_value=False)),
            patch("src.agent_storage.read_authoritative_pause_binding", bindings),
            patch(f"{LLM_DEL}.local_endpoint_refusal", return_value=None),
            patch(f"{LLM_DEL}.is_llm_available", new=AsyncMock(return_value=True)),
            patch(f"{LLM_DEL}.run_full_dialectic", side_effect=_llm_runs_while_agent_resumes),
            patch(f"{LLM_MOD}.pg_create_session", pg_create),
        ):
            res = parse_result(await handle_request_dialectic_review({
                "agent_id": PAUSED_UUID,
                "reason": "Auto-recovery",
                "reviewer_mode": "llm",
                "root_cause": "loop",
                "proposed_conditions": ["slow down"],
                "trigger_source": AutomatedTrigger("circuit_breaker"),
                "_expected_pause_token": "tok-1",
            }))

        assert res["success"] is True
        assert res["skipped"] is True
        assert res["skip_reason"] == "pause_not_active"
        pg_create.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_beam_identity_enforced_fails_closed_without_safety_net_resume(self, monkeypatch):
        from src import agent_loop_detection as ald

        monkeypatch.setenv("UNITARES_DIALECTIC_BEAM_RESOLUTION", "1")
        monkeypatch.setenv("UNITARES_LEASE_IDENTITY_BINDING", "enforce")

        pause_token = "tok-beam-1"
        paused_meta = _reloaded_meta(PAUSED_UUID, status="paused", api_key="", paused_at=pause_token)
        peer_meta = _reloaded_meta(PEER_UUID, status="active", api_key="", paused_at=None)
        metadata = {PAUSED_UUID: paused_meta, PEER_UUID: peer_meta}
        server = _mock_server(metadata)

        pg_create = AsyncMock()
        run_llm = AsyncMock(side_effect=AssertionError("LLM must not run when BEAM identity enforced"))
        safety_net = AsyncMock()

        with (
            patch.object(ald, "agent_metadata", metadata),
            patch.object(ald, "monitors", {}),
            patch.object(ald.asyncio, "sleep", new=AsyncMock()),
            patch.object(ald, "load_metadata_async", new=AsyncMock()),
            patch.object(ald, "_safety_net_resume", safety_net),
            patch("src.mcp_handlers.shared.get_mcp_server", return_value=server),
            patch(f"{PHASE_SUB}.mcp_server", server),
            patch(f"{LLM_MOD}.mcp_server", server),
            patch(f"{RES_MOD}.mcp_server", server),
            patch(f"{PHASE_SUB}.is_agent_in_active_session", new=AsyncMock(return_value=False)),
            patch(f"{PHASE_SUB}.pg_create_session", pg_create),
            patch(f"{LLM_MOD}.pg_create_session", pg_create),
            patch(f"{LLM_DEL}.run_full_dialectic", run_llm),
        ):
            # Direct handler checks: both peer and LLM fail closed with DIALECTIC_IDENTITY_PROOF_INVALID.
            for mode, extra in (
                ("auto", {}),
                ("llm", {"root_cause": "loop", "proposed_conditions": ["slow down"]}),
            ):
                res = parse_result(await handle_request_dialectic_review({
                    "agent_id": PAUSED_UUID,
                    "reason": "Auto-recovery",
                    "reviewer_mode": mode,
                    "trigger_source": AutomatedTrigger("circuit_breaker"),
                    "_expected_pause_token": pause_token,
                    **extra,
                }))
                assert res["success"] is False
                assert res["error_code"] == "DIALECTIC_IDENTITY_PROOF_INVALID"

            # Full background worker run under BEAM enforcement must NOT call _safety_net_resume.
            with patch(
                "src.mcp_handlers.dialectic.reviewer.select_reviewer",
                new=AsyncMock(return_value=None),
            ):
                await ald._auto_initiate_dialectic_recovery(
                    PAUSED_UUID, "loop", expected_pause_token=pause_token
                )
            with patch(
                "src.mcp_handlers.dialectic.reviewer.select_reviewer",
                new=AsyncMock(return_value=PEER_UUID),
            ):
                await ald._auto_initiate_dialectic_recovery(
                    PAUSED_UUID, "loop", expected_pause_token=pause_token
                )

        pg_create.assert_not_awaited()
        run_llm.assert_not_awaited()
        safety_net.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_execute_admitted_update_schedules_auto_recovery_in_isolated_context(
        self, monkeypatch
    ):
        from src import agent_loop_detection as ald
        from src import agent_storage
        from src.mcp_handlers import context as mcp_context

        monkeypatch.setenv("UNITARES_POLICY_ACTUATION", "enforce")
        monkeypatch.setenv("UNITARES_AUTO_DIALECTIC_RECOVERY", "1")

        paused_meta = _reloaded_meta(PAUSED_UUID, status="active", api_key="", paused_at=None)
        metadata = {PAUSED_UUID: paused_meta}
        captured_ctx: dict[str, object] = {}

        async def _fake_auto_recovery(agent_id, reason, *, expected_pause_token=None):
            captured_ctx["agent_id"] = agent_id
            captured_ctx["reason"] = reason
            captured_ctx["expected_pause_token"] = expected_pause_token
            captured_ctx["ctx_agent"] = mcp_context.get_context_agent_id()
            captured_ctx["ctx_resolved"] = mcp_context.get_context_resolved_agent_id()
            captured_ctx["ctx_proof"] = mcp_context.get_session_proof_origin()
            captured_ctx["ctx_cred"] = mcp_context.get_credential_proof_uuid()

        monitor = MagicMock()
        assessment = SimpleNamespace(
            result={
                "decision": {"action": "pause", "reason": "Risk threshold exceeded"},
                "enforcement": {},
            },
            monitor=monitor,
        )
        db = MagicMock()
        db.increment_update_count = AsyncMock(return_value=2)

        ctx_tok = mcp_context.set_session_context(
            client_session_id="caller-csid", agent_id=PAUSED_UUID
        )
        mcp_context.update_context_agent_id(PAUSED_UUID)
        proof_tok = mcp_context.set_session_proof_origin("caller_asserted")
        cred_tok = mcp_context.set_credential_proof_uuid(PAUSED_UUID)

        try:
            with (
                patch.object(ald, "agent_metadata", metadata),
                patch.object(ald, "monitors", {PAUSED_UUID: monitor}),
                patch.object(ald, "save_monitor_state_async", new=AsyncMock()),
                patch.object(ald, "_auto_initiate_dialectic_recovery", side_effect=_fake_auto_recovery),
                patch.object(ald.eisv_instrument, "advance"),
                patch("src.eisv.adapter.assess_eisv", new=AsyncMock(return_value=assessment)),
                patch.object(agent_storage, "get_db", return_value=db),
                patch.object(
                    agent_storage,
                    "pause_agent_with_token",
                    new=AsyncMock(return_value={"applied": True, "pause_token": "committed-tok"}),
                ),
                patch(
                    "src.broadcaster.broadcaster_instance.broadcast_event",
                    new=AsyncMock(),
                ),
            ):
                admission = ald._UpdateAdmission(agent_id=PAUSED_UUID, posture="enforce")
                result = await ald.execute_admitted_update_async(admission, {"response_text": "x"})
                # Let scheduled background task run.
                pending = list(ald._background_tasks)
                if pending:
                    await asyncio.gather(*pending)
        finally:
            mcp_context.reset_credential_proof_uuid(cred_tok)
            mcp_context.reset_session_proof_origin(proof_tok)
            mcp_context.reset_session_context(ctx_tok)

        assert result["auto_recovery_initiated"] is True
        assert captured_ctx["agent_id"] == PAUSED_UUID
        assert captured_ctx["reason"] == "Risk threshold exceeded"
        assert isinstance(captured_ctx["expected_pause_token"], str)
        assert captured_ctx["expected_pause_token"]
        # Scheduled task inherited ZERO caller ContextVars!
        assert captured_ctx["ctx_agent"] is None
        assert captured_ctx["ctx_resolved"] is None
        assert captured_ctx["ctx_proof"] is None
        assert captured_ctx["ctx_cred"] is None

    @pytest.mark.asyncio
    async def test_llm_auto_recovery_refuses_duplicate_if_active_session_opens_during_llm(
        self, monkeypatch
    ):
        monkeypatch.setenv("UNITARES_DIALECTIC_BEAM_RESOLUTION", "0")
        monkeypatch.setenv("UNITARES_LEASE_IDENTITY_BINDING", "off")

        paused_meta = _reloaded_meta(PAUSED_UUID, status="paused", paused_at="tok-1")
        server = _mock_server({PAUSED_UUID: paused_meta})
        pg_create = AsyncMock()

        with (
            patch("src.mcp_handlers.shared.get_mcp_server", return_value=server),
            patch(f"{PHASE_SUB}.mcp_server", server),
            patch(f"{LLM_MOD}.mcp_server", server),
            patch(f"{RES_MOD}.mcp_server", server),
            patch(f"{PHASE_SUB}.is_agent_in_active_session", new=AsyncMock(return_value=False)),
            patch(
                "src.mcp_handlers.dialectic.reviewer.is_agent_in_active_session",
                new=AsyncMock(return_value=True),
            ),
            patch(
                "src.agent_storage.read_authoritative_pause_binding",
                new=AsyncMock(return_value=_pause_binding(paused=True, token="tok-1")),
            ),
            patch(f"{LLM_DEL}.local_endpoint_refusal", return_value=None),
            patch(f"{LLM_DEL}.is_llm_available", new=AsyncMock(return_value=True)),
            patch(f"{LLM_DEL}.run_full_dialectic", new=AsyncMock(return_value=_full_llm_result("RESUME"))),
            patch(f"{LLM_MOD}.pg_create_session", pg_create),
        ):
            res = parse_result(await handle_request_dialectic_review({
                "agent_id": PAUSED_UUID,
                "reason": "Auto-recovery",
                "reviewer_mode": "llm",
                "root_cause": "loop",
                "proposed_conditions": ["slow down"],
                "trigger_source": AutomatedTrigger("circuit_breaker"),
                "_expected_pause_token": "tok-1",
            }))

        assert res["success"] is False
        assert res["error_code"] == "SESSION_EXISTS"
        pg_create.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_manual_session_never_carries_auto_recovery_initiation_metadata(self, monkeypatch):
        monkeypatch.setenv("UNITARES_DIALECTIC_BEAM_RESOLUTION", "0")
        monkeypatch.setenv("UNITARES_LEASE_IDENTITY_BINDING", "off")

        paused_meta = _reloaded_meta(PAUSED_UUID, status="paused", paused_at="tok-1")
        server = _mock_server({PAUSED_UUID: paused_meta})
        pg_create = AsyncMock(return_value={"session_id": "s", "created": True})

        with (
            patch("src.mcp_handlers.shared.get_mcp_server", return_value=server),
            patch(f"{PHASE_SUB}.mcp_server", server),
            patch(f"{RES_MOD}.mcp_server", server),
            patch("src.mcp_handlers.context.get_context_agent_id", return_value=PAUSED_UUID),
            patch(f"{PHASE_SUB}.is_agent_in_active_session", new=AsyncMock(return_value=False)),
            patch(f"{PHASE_SUB}.select_reviewer", new=AsyncMock(return_value=None)),
            patch(
                "src.agent_storage.read_authoritative_pause_binding",
                new=AsyncMock(return_value=_pause_binding(paused=True, token="tok-1")),
            ),
            patch(f"{PHASE_SUB}.beam_create_session", new=AsyncMock(return_value=None)),
            patch(f"{PHASE_SUB}.pg_create_session", pg_create),
            patch(f"{PHASE_SUB}._emit_dialectic_event", new=AsyncMock()),
        ):
            res = parse_result(await handle_request_dialectic_review({
                "agent_id": PAUSED_UUID,
                "reason": "manual request",
                "reviewer_mode": "auto",
                "trigger_source": "circuit_breaker",  # plain string ignored
            }))

        assert res["success"] is True
        assert res["trigger_source"] == "manual"
        assert "initiated_by" not in res
        create_kwargs = pg_create.await_args.kwargs
        assert AUTO_RECOVERY_INITIATION_STATE_KEY not in create_kwargs["paused_agent_state"]

    @pytest.mark.asyncio
    async def test_stale_local_cache_yields_clean_skip_when_durable_pause_ended_or_changed(
        self, monkeypatch
    ):
        """Out-of-band resume/re-pause with stale local cache must return skipped=True, not PAUSE_BINDING_UNAVAILABLE."""
        monkeypatch.setenv("UNITARES_DIALECTIC_BEAM_RESOLUTION", "0")
        monkeypatch.setenv("UNITARES_LEASE_IDENTITY_BINDING", "off")

        # Local cache STILL believes agent is paused under tok-1, while DB says resumed / tok-2.
        stale_cache_meta = _reloaded_meta(PAUSED_UUID, status="paused", paused_at="tok-1")
        server = _mock_server({PAUSED_UUID: stale_cache_meta})
        pg_create = AsyncMock()

        for binding, expected_skip in (
            (_pause_binding(paused=False, token=None), "pause_not_active"),
            (_pause_binding(paused=True, token="tok-2"), "pause_generation_changed"),
        ):
            with (
                patch("src.mcp_handlers.shared.get_mcp_server", return_value=server),
                patch(f"{PHASE_SUB}.mcp_server", server),
                patch(f"{LLM_MOD}.mcp_server", server),
                patch(f"{RES_MOD}.mcp_server", server),
                patch(f"{PHASE_SUB}.is_agent_in_active_session", new=AsyncMock(return_value=False)),
                patch("src.agent_storage.read_authoritative_pause_binding", new=AsyncMock(return_value=binding)),
                patch(f"{PHASE_SUB}.pg_create_session", pg_create),
                patch(f"{LLM_MOD}.pg_create_session", pg_create),
            ):
                res = parse_result(await handle_request_dialectic_review({
                    "agent_id": PAUSED_UUID,
                    "reason": "Auto-recovery",
                    "reviewer_mode": "auto",
                    "trigger_source": AutomatedTrigger("circuit_breaker"),
                    "_expected_pause_token": "tok-1",
                }))
            assert res["success"] is True
            assert res["skipped"] is True
            assert res["skip_reason"] == expected_skip
            assert res["initiated_by"] == SYSTEM_RECOVERY_ACTOR_ID
            assert res["agent_credential_used"] is False

        pg_create.assert_not_awaited()


class TestCouncilHardeningAndWireVerification:
    @pytest.mark.asyncio
    async def test_automated_trigger_missing_or_aliased_agent_id_never_substitutes(self):
        from src.mcp_handlers import context as mcp_context

        paused_meta = _reloaded_meta(PAUSED_UUID, status="paused")
        other_meta = _reloaded_meta(OTHER_UUID, status="active")
        server = _mock_server({PAUSED_UUID: paused_meta, OTHER_UUID: other_meta})

        ctx_tok = mcp_context.set_session_context(client_session_id="s", agent_id=OTHER_UUID)
        mcp_context.update_context_agent_id(OTHER_UUID)
        try:
            with (
                patch("src.mcp_handlers.shared.get_mcp_server", return_value=server),
                patch(f"{PHASE_SUB}.mcp_server", server),
                patch(f"{LLM_MOD}.mcp_server", server),
            ):
                # Missing / blank agent_id must refuse with MISSING_PARAMETER, never fall back to OTHER_UUID.
                missing_peer = parse_result(await handle_request_dialectic_review({
                    "agent_id": "   ",
                    "reason": "Auto-recovery",
                    "trigger_source": AutomatedTrigger("circuit_breaker"),
                }))
                assert missing_peer["success"] is False
                assert missing_peer["error_code"] == "MISSING_PARAMETER"

                missing_llm = parse_result(await handle_llm_assisted_dialectic({
                    "agent_id": "",
                    "root_cause": "loop",
                    "proposed_conditions": ["c"],
                    "trigger_source": AutomatedTrigger("circuit_breaker"),
                }))
                assert missing_llm["success"] is False
                assert missing_llm["error_code"] == "MISSING_PARAMETER"

                # Public handle (non-UUID alias) must not silently substitute under AutomatedTrigger.
                aliased = parse_result(await handle_request_dialectic_review({
                    "agent_id": paused_meta.public_agent_id,
                    "reason": "Auto-recovery",
                    "trigger_source": AutomatedTrigger("circuit_breaker"),
                }))
                assert aliased["success"] is False
                assert aliased["error_code"] == "AGENT_NOT_FOUND"
        finally:
            mcp_context.reset_session_context(ctx_tok)

    @pytest.mark.asyncio
    async def test_unbound_direct_llm_handler_refuses_without_automated_trigger(self):
        metadata = {PAUSED_UUID: _reloaded_meta(PAUSED_UUID)}
        server = _mock_server(metadata)

        with (
            patch("src.mcp_handlers.shared.get_mcp_server", return_value=server),
            patch(f"{LLM_MOD}.mcp_server", server),
            patch("src.mcp_handlers.context.get_context_agent_id", return_value=None),
        ):
            res = parse_result(await handle_llm_assisted_dialectic({
                "agent_id": PAUSED_UUID,
                "root_cause": "unbound direct call",
                "proposed_conditions": ["c"],
            }))
        assert res["success"] is False
        assert res["error_code"] == "AUTH_REQUIRED"

    @pytest.mark.asyncio
    async def test_recovery_llm_rejects_empty_proposed_conditions_before_llm_or_pg(
        self, monkeypatch
    ):
        monkeypatch.setenv("UNITARES_DIALECTIC_BEAM_RESOLUTION", "0")
        monkeypatch.setenv("UNITARES_LEASE_IDENTITY_BINDING", "off")

        paused_meta = _reloaded_meta(PAUSED_UUID, status="paused", paused_at="tok-1")
        server = _mock_server({PAUSED_UUID: paused_meta})
        run_llm = AsyncMock(side_effect=AssertionError("LLM must not run"))
        pg_create = AsyncMock()

        with (
            patch("src.mcp_handlers.shared.get_mcp_server", return_value=server),
            patch(f"{PHASE_SUB}.mcp_server", server),
            patch(f"{LLM_MOD}.mcp_server", server),
            patch(f"{RES_MOD}.mcp_server", server),
            patch("src.mcp_handlers.context.get_context_agent_id", return_value=PAUSED_UUID),
            patch(f"{PHASE_SUB}.is_agent_in_active_session", new=AsyncMock(return_value=False)),
            patch("src.agent_storage.read_authoritative_pause_binding", new=AsyncMock(return_value=_pause_binding(paused=True, token="tok-1"))),
            patch(f"{LLM_DEL}.local_endpoint_refusal", return_value=None),
            patch(f"{LLM_DEL}.is_llm_available", new=AsyncMock(return_value=True)),
            patch(f"{LLM_DEL}.run_full_dialectic", run_llm),
            patch(f"{LLM_MOD}.pg_create_session", pg_create),
        ):
            # Pydantic materializes omitted optional fields as None.
            res = parse_result(await handle_request_dialectic_review({
                "agent_id": PAUSED_UUID,
                "reason": "manual recovery",
                "session_type": "recovery",
                "reviewer_mode": "llm",
                "proposed_conditions": None,
                "reasoning": None,
            }))
        assert res["success"] is False
        assert res["error_code"] == "MISSING_ARGUMENT"
        run_llm.assert_not_awaited()
        pg_create.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("expected_tok", ["tok-1", None])
    async def test_llm_post_inference_pause_generation_drift_skips_without_persist(
        self, monkeypatch, expected_tok
    ):
        monkeypatch.setenv("UNITARES_DIALECTIC_BEAM_RESOLUTION", "0")
        monkeypatch.setenv("UNITARES_LEASE_IDENTITY_BINDING", "off")

        paused_meta = _reloaded_meta(PAUSED_UUID, status="paused", paused_at="tok-1")
        server = _mock_server({PAUSED_UUID: paused_meta})
        pg_create = AsyncMock()
        bindings = AsyncMock(
            side_effect=[
                _pause_binding(paused=True, token="tok-1"),
                _pause_binding(paused=True, token="tok-2"),
            ]
        )

        args = {
            "agent_id": PAUSED_UUID,
            "reason": "Auto-recovery",
            "reviewer_mode": "llm",
            "root_cause": "loop",
            "proposed_conditions": ["slow down"],
            "trigger_source": AutomatedTrigger("circuit_breaker"),
        }
        if expected_tok is not None:
            args["_expected_pause_token"] = expected_tok

        with (
            patch("src.mcp_handlers.shared.get_mcp_server", return_value=server),
            patch(f"{PHASE_SUB}.mcp_server", server),
            patch(f"{LLM_MOD}.mcp_server", server),
            patch(f"{RES_MOD}.mcp_server", server),
            patch(f"{PHASE_SUB}.is_agent_in_active_session", new=AsyncMock(return_value=False)),
            patch("src.agent_storage.read_authoritative_pause_binding", bindings),
            patch(f"{LLM_DEL}.local_endpoint_refusal", return_value=None),
            patch(f"{LLM_DEL}.is_llm_available", new=AsyncMock(return_value=True)),
            patch(f"{LLM_DEL}.run_full_dialectic", new=AsyncMock(return_value=_full_llm_result("RESUME"))),
            patch(f"{LLM_MOD}.pg_create_session", pg_create),
        ):
            res = parse_result(await handle_request_dialectic_review(args))

        assert res["success"] is True
        assert res["skipped"] is True
        assert res["skip_reason"] == "pause_changed_during_llm"
        pg_create.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_llm_pg_create_session_duplicate_returns_session_exists(self, monkeypatch):
        monkeypatch.setenv("UNITARES_DIALECTIC_BEAM_RESOLUTION", "0")
        monkeypatch.setenv("UNITARES_LEASE_IDENTITY_BINDING", "off")

        paused_meta = _reloaded_meta(PAUSED_UUID, status="paused", paused_at="tok-1")
        server = _mock_server({PAUSED_UUID: paused_meta})
        pg_add = AsyncMock()
        emit = AsyncMock()

        with (
            patch("src.mcp_handlers.shared.get_mcp_server", return_value=server),
            patch(f"{LLM_MOD}.mcp_server", server),
            patch(f"{RES_MOD}.mcp_server", server),
            patch(
                "src.mcp_handlers.dialectic.reviewer.is_agent_in_active_session",
                new=AsyncMock(return_value=False),
            ),
            patch("src.agent_storage.read_authoritative_pause_binding", new=AsyncMock(return_value=_pause_binding(paused=True, token="tok-1"))),
            patch(f"{LLM_DEL}.local_endpoint_refusal", return_value=None),
            patch(f"{LLM_DEL}.is_llm_available", new=AsyncMock(return_value=True)),
            patch(f"{LLM_DEL}.run_full_dialectic", new=AsyncMock(return_value=_full_llm_result("RESUME"))),
            patch(f"{LLM_MOD}.beam_create_session", new=AsyncMock(return_value=None)),
            patch(f"{LLM_MOD}.pg_create_session", new=AsyncMock(return_value={"session_id": "s", "created": False})),
            patch(f"{RES_MOD}.pg_add_message", pg_add),
            patch(f"{LLM_MOD}._emit_dialectic_event", emit),
        ):
            res = parse_result(await handle_llm_assisted_dialectic({
                "agent_id": PAUSED_UUID,
                "root_cause": "loop",
                "proposed_conditions": ["slow down"],
                "trigger_source": AutomatedTrigger("circuit_breaker"),
                "_expected_pause_token": "tok-1",
            }))

        assert res["success"] is False
        assert res["error_code"] == "SESSION_EXISTS"
        pg_add.assert_not_awaited()
        emit.assert_not_awaited()
        assert len(ACTIVE_SESSIONS) == 0

    @pytest.mark.asyncio
    async def test_manual_llm_happy_path_attributes_to_agent_without_auto_metadata(self, monkeypatch):
        from src.mcp_handlers.dialectic.actionability import (
            _ResolutionCommitResult,
            _ResolutionEffectResult,
        )

        monkeypatch.setenv("UNITARES_DIALECTIC_BEAM_RESOLUTION", "0")
        monkeypatch.setenv("UNITARES_LEASE_IDENTITY_BINDING", "off")
        monkeypatch.delenv("UNITARES_DIALECTIC_REVIEWER_HOSTS", raising=False)
        monkeypatch.delenv("UNITARES_DIALECTIC_REVIEWER_HOST", raising=False)

        paused_meta = _reloaded_meta(PAUSED_UUID, status="paused", paused_at="tok-1")
        server = _mock_server({PAUSED_UUID: paused_meta})
        pg_create = AsyncMock(return_value={"session_id": "s", "created": True})
        pg_add = AsyncMock(side_effect=successful_dialectic_message_append)
        graph = MagicMock()
        graph.add_discovery = AsyncMock()

        with contextlib.ExitStack() as stack:
            for cm in (
                patch("src.mcp_handlers.shared.get_mcp_server", return_value=server),
                patch(f"{PHASE_SUB}.mcp_server", server),
                patch(f"{LLM_MOD}.mcp_server", server),
                patch(f"{RES_MOD}.mcp_server", server),
                patch("src.mcp_handlers.context.get_context_agent_id", return_value=PAUSED_UUID),
                patch(f"{PHASE_SUB}.is_agent_in_active_session", new=AsyncMock(return_value=False)),
                patch("src.agent_storage.read_authoritative_pause_binding", new=AsyncMock(return_value=_pause_binding(paused=True, token="tok-1"))),
                patch(f"{LLM_DEL}.local_endpoint_refusal", return_value=None),
                patch(f"{LLM_DEL}.is_llm_available", new=AsyncMock(return_value=True)),
                patch(f"{LLM_DEL}.run_full_dialectic", new=AsyncMock(return_value=_full_llm_result("RESUME"))),
                patch(f"{LLM_MOD}.pg_create_session", pg_create),
                patch(f"{RES_MOD}.pg_add_message", pg_add),
                patch(
                    f"{LLM_MOD}._commit_converged_resolution",
                    new=AsyncMock(return_value=_ResolutionCommitResult(True, False, "python_write")),
                ),
                patch(
                    f"{LLM_MOD}._apply_durable_resolution_effect",
                    new=AsyncMock(return_value=_ResolutionEffectResult("applied", True, {"success": True})),
                ),
                patch(f"{LLM_MOD}._emit_dialectic_event", new=AsyncMock()),
                patch("src.knowledge_graph.get_knowledge_graph", new=AsyncMock(return_value=graph)),
            ):
                stack.enter_context(cm)
            res = parse_result(await handle_request_dialectic_review({
                "agent_id": PAUSED_UUID,
                "reason": "Manual reflection",
                "reviewer_mode": "llm",
                "root_cause": "Over-scoped edit",
                "proposed_conditions": ["Break work into small diffs"],
                "reasoning": "I checked my own logs.",
            }))

        assert res["success"] is True
        assert "initiated_by" not in res
        assert res["thesis"]["agent_id"] == PAUSED_UUID
        assert AUTO_RECOVERY_INITIATION_STATE_KEY not in pg_create.await_args.kwargs["paused_agent_state"]
        thesis_call = pg_add.await_args_list[0].kwargs
        assert thesis_call["agent_id"] == PAUSED_UUID
        assert "observed_metrics" not in thesis_call
        assert graph.add_discovery.await_args.args[0].agent_id == PAUSED_UUID

    @pytest.mark.asyncio
    async def test_beam_identity_enforced_matrix_and_log_wire_no_proof_and_synthetic_actor(
        self, monkeypatch
    ):
        import base64
        from src.mcp_handlers import context as mcp_context
        from src.mcp_handlers.dialectic import beam_resolve_client as brc

        # 1. Fail-closed matrix when UNITARES_DIALECTIC_BEAM_RESOLUTION=1:
        monkeypatch.setenv("UNITARES_DIALECTIC_BEAM_RESOLUTION", "1")
        monkeypatch.delenv("UNITARES_LEASE_IDENTITY_BOUND_SURFACE_KINDS", raising=False)
        for binding_val, expected in (
            (None, True),
            ("", True),
            ("enforced", True),
            ("enforce", True),
            ("log", False),
            ("off", False),
        ):
            if binding_val is None:
                monkeypatch.delenv("UNITARES_LEASE_IDENTITY_BINDING", raising=False)
            else:
                monkeypatch.setenv("UNITARES_LEASE_IDENTITY_BINDING", binding_val)
            assert brc.dialectic_identity_enforced() is expected

        # Explicit enforce + dialectic_beam still fails closed even if BEAM route is disabled.
        monkeypatch.delenv("UNITARES_DIALECTIC_BEAM_RESOLUTION", raising=False)
        monkeypatch.setenv("UNITARES_LEASE_IDENTITY_BINDING", "enforce")
        monkeypatch.setenv("UNITARES_LEASE_IDENTITY_BOUND_SURFACE_KINDS", "dialectic_beam")
        assert brc.dialectic_identity_enforced() is True
        monkeypatch.setenv("UNITARES_DIALECTIC_BEAM_RESOLUTION", "1")
        monkeypatch.delenv("UNITARES_LEASE_IDENTITY_BOUND_SURFACE_KINDS", raising=False)

        # 2. Under BINDING=log, isolated automated recovery sends NO X-Unitares-Identity-Proof
        #    even when caller held caller_asserted + signing key, and beam_resolve uses
        #    "llm-synthetic-reviewer" as actor_agent_id (NOT PAUSED_UUID).
        monkeypatch.setenv("UNITARES_LEASE_IDENTITY_BINDING", "log")
        monkeypatch.setenv("LEASE_PLANE_BEARER_TOKEN", "test-bearer")
        monkeypatch.setenv(
            "UNITARES_LEASE_ATTESTATION_SIGNING_KEY",
            base64.urlsafe_b64encode(b"2" * 32).rstrip(b"=").decode(),
        )
        monkeypatch.setenv("UNITARES_LEASE_ATTESTATION_ISSUER", "test-issuer")
        monkeypatch.setenv("UNITARES_LEASE_ATTESTATION_AUDIENCE", "test-plane")

        sent_requests: list[tuple[str, dict, dict]] = []

        def _fake_post(url, headers=None, content=None):
            sent_requests.append((url, dict(headers or {}), json.loads(content.decode())))
            resp = MagicMock()
            resp.status_code = 200
            resp.content = b'{"ok":true}'
            if url.endswith("/v1/dialectic/session"):
                resp.json.return_value = {"ok": True, "created": True, "session_id": "s1"}
            else:
                resp.json.return_value = {
                    "ok": True,
                    "origin": "new",
                    "status": "resolved",
                    "saga_id": "saga-1",
                }
            return resp

        fake_client = MagicMock()
        fake_client.__enter__.return_value.post.side_effect = _fake_post
        fake_client.__exit__.return_value = False
        fake_httpx = MagicMock()
        fake_httpx.Client.return_value = fake_client

        # Run inside an isolated ContextVar context matching automated recovery.
        ctx_tok = mcp_context.set_session_context(client_session_id="s", agent_id=PAUSED_UUID)
        mcp_context.update_context_agent_id(PAUSED_UUID)
        proof_tok = mcp_context.set_session_proof_origin("caller_asserted")
        cred_tok = mcp_context.set_credential_proof_uuid(PAUSED_UUID)
        try:
            with patch.dict("sys.modules", {"httpx": fake_httpx}):
                async def _wire_calls():
                    await brc.beam_create_session("s1", PAUSED_UUID, {"trigger_source": "circuit_breaker"})
                    await brc.beam_resolve(
                        "s1",
                        PAUSED_UUID,
                        "llm-synthetic-reviewer",
                        {"action": "resume"},
                        status="resolved",
                        expected_phase="synthesis",
                        expected_transcript_revision=3,
                        expected_awaiting_facilitation=False,
                    )

                import contextvars
                coro = _wire_calls()
                task = contextvars.Context().run(asyncio.get_running_loop().create_task, coro)
                await task
        finally:
            mcp_context.reset_credential_proof_uuid(cred_tok)
            mcp_context.reset_session_proof_origin(proof_tok)
            mcp_context.reset_session_context(ctx_tok)

        assert len(sent_requests) == 2
        create_url, create_headers, create_body = sent_requests[0]
        resolve_url, resolve_headers, resolve_body = sent_requests[1]
        assert create_url.endswith("/v1/dialectic/session")
        assert "X-Unitares-Identity-Proof" not in create_headers
        assert resolve_url.endswith("/v2/dialectic/resolve-with-effect")
        assert "X-Unitares-Identity-Proof" not in resolve_headers
        assert resolve_body["actor_agent_id"] == "llm-synthetic-reviewer"
        assert resolve_body["actor_agent_id"] != PAUSED_UUID

    @pytest.mark.asyncio
    async def test_beam_rollout_skew_refusal_in_llm_assisted_fails_closed_cleanly(self, monkeypatch):
        from src.mcp_handlers.dialectic.beam_resolve_client import BeamDialecticPolicyRefusal

        monkeypatch.setenv("UNITARES_DIALECTIC_BEAM_RESOLUTION", "1")
        monkeypatch.setenv("UNITARES_LEASE_IDENTITY_BINDING", "log")

        paused_meta = _reloaded_meta(PAUSED_UUID, status="paused", paused_at="tok-1")
        server = _mock_server({PAUSED_UUID: paused_meta})
        pg_create = AsyncMock()

        with (
            patch("src.mcp_handlers.shared.get_mcp_server", return_value=server),
            patch(f"{LLM_MOD}.mcp_server", server),
            patch(f"{RES_MOD}.mcp_server", server),
            patch(
                "src.mcp_handlers.dialectic.reviewer.is_agent_in_active_session",
                new=AsyncMock(return_value=False),
            ),
            patch("src.agent_storage.read_authoritative_pause_binding", new=AsyncMock(return_value=_pause_binding(paused=True, token="tok-1"))),
            patch(f"{LLM_DEL}.local_endpoint_refusal", return_value=None),
            patch(f"{LLM_DEL}.is_llm_available", new=AsyncMock(return_value=True)),
            patch(f"{LLM_DEL}.run_full_dialectic", new=AsyncMock(return_value=_full_llm_result("RESUME"))),
            patch(
                f"{LLM_MOD}.beam_create_session",
                new=AsyncMock(
                    side_effect=BeamDialecticPolicyRefusal("identity_proof_invalid", operation="create_session")
                ),
            ),
            patch(f"{LLM_MOD}.pg_create_session", pg_create),
        ):
            res = parse_result(await handle_llm_assisted_dialectic({
                "agent_id": PAUSED_UUID,
                "root_cause": "loop",
                "proposed_conditions": ["slow down"],
                "trigger_source": AutomatedTrigger("circuit_breaker"),
                "_expected_pause_token": "tok-1",
            }))

        assert res["success"] is False
        assert res["error_code"] == "DIALECTIC_IDENTITY_PROOF_INVALID"
        pg_create.assert_not_awaited()
        assert len(ACTIVE_SESSIONS) == 0

    @pytest.mark.asyncio
    async def test_automated_llm_recovery_runs_real_resolution_effect_and_resumes_paused_agent(
        self, monkeypatch
    ):
        from src import agent_storage

        monkeypatch.setenv("UNITARES_DIALECTIC_BEAM_RESOLUTION", "0")
        monkeypatch.setenv("UNITARES_LEASE_IDENTITY_BINDING", "off")
        monkeypatch.delenv("UNITARES_DIALECTIC_REVIEWER_HOSTS", raising=False)
        monkeypatch.delenv("UNITARES_DIALECTIC_REVIEWER_HOST", raising=False)

        pause_token = "tok-real-resume-1"
        paused_meta = _reloaded_meta(PAUSED_UUID, status="paused", api_key="", paused_at=pause_token)
        server = _mock_server({PAUSED_UUID: paused_meta})
        resume_cas = AsyncMock(return_value={"applied": True, "dialectic_conditions": []})
        graph = MagicMock()
        graph.add_discovery = AsyncMock()
        emit = AsyncMock()

        async def _claim_effect(session_id, owner_token, **kwargs):
            return {
                "session_id": session_id,
                "owner_token": owner_token,
                "claimed": True,
                "state": "applying",
                "paused_agent_id": kwargs["paused_agent_id"],
                "reviewer_agent_id": kwargs["reviewer_agent_id"],
                "effect_required": kwargs["effect_required"],
                "pause_token": kwargs["pause_token"],
                "resolution_payload_json": kwargs["resolution"],
            }

        with contextlib.ExitStack() as stack:
            for cm in (
                patch("src.mcp_handlers.shared.get_mcp_server", return_value=server),
                patch(f"{LLM_MOD}.mcp_server", server),
                patch(f"{RES_MOD}.mcp_server", server),
                patch("src.mcp_handlers.dialectic.resolution.mcp_server", server),
                patch(
                    "src.mcp_handlers.dialectic.reviewer.is_agent_in_active_session",
                    new=AsyncMock(return_value=False),
                ),
                patch(
                    "src.agent_storage.read_authoritative_pause_binding",
                    new=AsyncMock(return_value=_pause_binding(paused=True, token=pause_token)),
                ),
                patch(f"{LLM_DEL}.local_endpoint_refusal", return_value=None),
                patch(f"{LLM_DEL}.is_llm_available", new=AsyncMock(return_value=True)),
                patch(f"{LLM_DEL}.run_full_dialectic", new=AsyncMock(return_value=_full_llm_result("RESUME"))),
                patch(f"{LLM_MOD}.pg_create_session", new=AsyncMock(return_value={"created": True})),
                patch(f"{RES_MOD}.pg_add_message", new=AsyncMock(side_effect=successful_dialectic_message_append)),
                patch(f"{RES_MOD}.pg_resolve_session", new=AsyncMock(return_value=True)),
                patch(f"{RES_MOD}.pg_claim_resolution_effect", side_effect=_claim_effect),
                patch(f"{RES_MOD}.pg_complete_resolution_effect", new=AsyncMock(return_value=True)),
                patch(f"{LLM_MOD}._emit_dialectic_event", emit),
                patch("src.mcp_handlers.dialectic.resolution.record_resolution_outcome", new=AsyncMock()),
                patch(f"{RES_MOD}.record_resolution_outcome", new=AsyncMock()),
                patch.object(agent_storage, "resume_agent_if_pause_token", resume_cas),
                patch("src.knowledge_graph.get_knowledge_graph", new=AsyncMock(return_value=graph)),
            ):
                stack.enter_context(cm)
            res = parse_result(await handle_llm_assisted_dialectic({
                "agent_id": PAUSED_UUID,
                "root_cause": "High risk loop",
                "proposed_conditions": ["Reduce scope"],
                "reasoning": "Server auto-recovery",
                "trigger_source": AutomatedTrigger("circuit_breaker"),
                "_expected_pause_token": pause_token,
            }))

        assert res["success"] is True
        assert res["resolved"] is True
        assert res["resolution_effect_state"] == "applied"
        assert paused_meta.status == "active"
        assert paused_meta.paused_at is None
        resume_cas.assert_awaited_once()
        assert resume_cas.await_args.kwargs["expected_pause_token"] == pause_token

        resolved_events = [c for c in emit.await_args_list if c.args[0] == "dialectic_resolved"]
        assert len(resolved_events) == 1
        assert resolved_events[0].kwargs["initiated_by"] == SYSTEM_RECOVERY_ACTOR_ID
        assert resolved_events[0].kwargs["trigger_source"] == "circuit_breaker"
        assert resolved_events[0].kwargs["agent_credential_used"] is False

    @pytest.mark.asyncio
    async def test_safety_net_resume_refuses_stale_pause_generation(self):
        from src import agent_loop_detection as ald
        from src import agent_storage

        meta = _reloaded_meta(PAUSED_UUID, status="paused", paused_at="tok-2")
        monitor = MagicMock()
        monitor.state = SimpleNamespace(coherence=0.8, void_active=False)
        monitor.get_metrics.return_value = {"risk_score": 0.1, "risk_source": "behavioral"}
        resume_cas = AsyncMock(return_value={"applied": True})

        with (
            patch.object(ald, "agent_metadata", {PAUSED_UUID: meta}),
            patch.object(ald, "monitors", {PAUSED_UUID: monitor}),
            patch.object(agent_storage, "resume_agent_if_pause_token", resume_cas),
        ):
            await ald._safety_net_resume(
                PAUSED_UUID, "boom", expected_pause_token="tok-1"
            )

        assert meta.status == "paused"
        assert meta.paused_at == "tok-2"
        resume_cas.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_rest_and_validate_params_strip_forged_trigger_source(self):
        from src.mcp_handlers.middleware.params_step import (
            strip_untrusted_dispatch_metadata,
            validate_params,
        )

        ctx = SimpleNamespace(
            original_name="dialectic",
            identity_result=None,
            session_key=None,
            normalized_parameters={},
            alias_response_mode=None,
        )
        raw = {
            "action": "request",
            "agent_id": PAUSED_UUID,
            "reason": "forged over transport",
            "trigger_source": "circuit_breaker",
            "_expected_pause_token": "tok-1",
            "kwargs": json.dumps({
                "trigger_source": "circuit_breaker",
                "_expected_pause_token": "tok-2",
            }),
        }
        name, stripped, ctx = await strip_untrusted_dispatch_metadata("dialectic", raw, ctx)
        _, validated, _ = await validate_params(name, stripped, ctx)
        assert "trigger_source" not in validated
        assert "_expected_pause_token" not in validated

    @pytest.mark.asyncio
    async def test_llm_delegation_prompts_disclose_system_authorship(self):
        from src.mcp_handlers.support import llm_delegation

        captured_messages: list[list[dict]] = []

        async def _fake_structured(messages, schema, **kwargs):
            captured_messages.append(messages)
            if "concerns" in schema["properties"]:
                return {
                    "concerns": ["c1", "c2"],
                    "counter_reasoning": "cr",
                    "grounding_cited": "risk_score",
                    "position": "refine",
                    "suggested_conditions": ["cond"],
                }
            return {
                "agreed_root_cause": "rc",
                "reasoning": "r",
                "merged_conditions": ["cond"],
                "recommendation": "COOLDOWN",
            }

        thesis = {
            "root_cause": "High risk",
            "proposed_conditions": ["Reduce scope"],
            "reasoning": None,  # also verify None reasoning doesn't crash [:200]
            "agent_id": SYSTEM_RECOVERY_ACTOR_ID,
            "authored_by": "system_auto_recovery",
            "trigger_source": "circuit_breaker",
        }
        with patch.object(llm_delegation, "call_local_llm_structured", side_effect=_fake_structured):
            anti = await llm_delegation.generate_antithesis(thesis, None)
            synth = await llm_delegation.generate_synthesis(thesis, anti)

        assert anti is not None and synth is not None
        anti_sys, anti_user = captured_messages[0][0]["content"], captured_messages[0][1]["content"]
        synth_sys, synth_user = captured_messages[1][0]["content"], captured_messages[1][1]["content"]
        assert "The paused agent wrote the thesis" not in anti_sys
        assert "automatic circuit-breaker recovery" in anti_sys
        assert "not authored by paused agent" in anti_user
        assert "THESIS (server-generated automatic recovery)" in synth_user
        assert "not authored by the paused agent" in synth_sys

    def test_actionability_and_orchestrated_reviewer_handle_system_recovery_sessions(self):
        from agents.dialectic_reviewer.reviewer import (
            SessionNotReviewable,
            build_review_prompt,
            thesis_from_session,
        )
        from src.mcp_handlers.dialectic.actionability import (
            _build_dialectic_actionability,
            build_auto_recovery_initiation,
            build_automated_thesis_provenance,
        )

        # 1. Automated peer session in THESIS phase -> paused agent owes thesis.
        peer_session = {
            "session_id": "sess-peer",
            "phase": "thesis",
            "status": "active",
            "session_type": "recovery",
            "paused_agent": PAUSED_UUID,
            "reviewer": PEER_UUID,
            "trigger_source": "circuit_breaker",
            "transcript": [],
        }
        with patch("src.mcp_handlers.context.get_context_agent_id", return_value=PAUSED_UUID):
            act_paused = _build_dialectic_actionability(peer_session)
        assert act_paused["required_role"] == "paused_agent"
        assert act_paused["allowed_agent_ids"] == [PAUSED_UUID]
        assert act_paused["whose_move"].startswith("YOURS")

        # 2. Orchestrated reviewer thesis_from_session accepts verified system recovery thesis...
        evidence = {
            "schema": "dialectic.pause_evidence.v1",
            "evidence_status": "available",
            AUTO_RECOVERY_INITIATION_STATE_KEY: build_auto_recovery_initiation(
                "circuit_breaker", PAUSED_UUID, pause_token="tok-1"
            ),
        }
        valid_record = {
            "session_id": "sess-auto-1",
            "phase": "antithesis",
            "paused_agent": PAUSED_UUID,
            "trigger_source": "circuit_breaker",
            "topic": "Auto-recovery",
            "reason": "Circuit breaker",
            "paused_agent_state": evidence,
            "transcript": [
                {
                    "phase": "thesis",
                    "agent_id": "system",
                    "root_cause": "Loop detected",
                    "proposed_conditions": ["Reduce scope"],
                    "reasoning": "Server auto-recovery",
                    "observed_metrics": {
                        "thesis_provenance": build_automated_thesis_provenance(
                            "circuit_breaker", PAUSED_UUID, pause_token="tok-1"
                        )
                    },
                }
            ],
        }
        thesis, paused = thesis_from_session("sess-auto-1", valid_record)
        assert paused == PAUSED_UUID
        assert thesis.authored_by == "system"
        prompt = build_review_prompt(thesis)
        assert "not authored by paused agent" in prompt.lower() or "did not author this thesis" in prompt.lower()

        # ...and rejects unverified "system" thesis on a manual session or missing/mismatched pause_token!
        forged_record = {**valid_record, "trigger_source": "manual"}
        with pytest.raises(SessionNotReviewable):
            thesis_from_session("sess-auto-1", forged_record)

        missing_tok_evidence = {
            **evidence,
            AUTO_RECOVERY_INITIATION_STATE_KEY: build_auto_recovery_initiation(
                "circuit_breaker", PAUSED_UUID, pause_token=None
            ),
        }
        missing_tok_record = {**valid_record, "paused_agent_state": missing_tok_evidence}
        with pytest.raises(SessionNotReviewable):
            thesis_from_session("sess-auto-1", missing_tok_record)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("transport", ["mcp", "rest"])
    async def test_external_mcp_and_rest_dispatch_cannot_forge_automated_trigger(
        self, monkeypatch, transport
    ):
        """End-to-end MCP tool.run and REST _execute_http_tool_in_context strip
        forged trigger_source/_expected_pause_token and refuse cross-agent request."""
        import inspect
        from starlette.requests import Request
        import src.mcp_server as mcp_server
        from src.http_routes.tools import _execute_http_tool_in_context

        paused_meta = _reloaded_meta(PAUSED_UUID, status="paused", paused_at="tok-1")
        other_meta = _reloaded_meta(OTHER_UUID, status="active")
        server = _mock_server({PAUSED_UUID: paused_meta, OTHER_UUID: other_meta})
        pg_create = AsyncMock(side_effect=AssertionError("DB must not be touched"))

        monkeypatch.setenv("STRICT_IDENTITY_REQUIRED", "false")
        monkeypatch.setenv("UNITARES_IDENTITY_STRICT", "strict")
        monkeypatch.setattr("src.mcp_handlers.dialectic.auth.mcp_server", server)
        monkeypatch.setattr(f"{PHASE_SUB}.mcp_server", server)
        monkeypatch.setattr(f"{LLM_MOD}.mcp_server", server)
        monkeypatch.setattr("src.mcp_handlers.shared.get_mcp_server", lambda: server)
        monkeypatch.setattr(f"{PHASE_SUB}.pg_create_session", pg_create)
        monkeypatch.setattr(f"{LLM_MOD}.pg_create_session", pg_create)
        monkeypatch.setattr(
            "src.mcp_handlers.identity.handlers.derive_session_key",
            AsyncMock(return_value="resolved-other-session"),
        )
        monkeypatch.setattr(
            "src.mcp_handlers.identity.handlers.resolve_session_identity",
            AsyncMock(
                return_value={
                    "agent_uuid": OTHER_UUID,
                    "created": False,
                    "persisted": False,
                    "source": "client_session_id",
                    "core_agent_row_status": "active",
                }
            ),
        )
        monkeypatch.setattr(
            "src.mcp_handlers.identity.operator.resolve_operator_identity",
            AsyncMock(return_value=None),
        )
        monkeypatch.setattr(
            "src.http_routes.access._touch_http_session_activity",
            AsyncMock(),
        )
        monkeypatch.setattr("src.tool_registration._wave3a_get_route", lambda _name: None)
        monkeypatch.setattr("src.tool_registration.record_tool_usage", lambda **_kwargs: None)
        monkeypatch.setattr(
            "src.services.http_tool_service.wave3a_get_route", lambda _name: None
        )
        monkeypatch.setattr(
            "src.services.http_tool_service.record_tool_usage", lambda **_kwargs: None
        )
        limiter = MagicMock()
        limiter.check_rate_limit.return_value = (True, None)
        limiter.get_stats.return_value = {}
        monkeypatch.setattr(
            "src.mcp_handlers.middleware.rate_limit_step.get_rate_limiter",
            lambda: limiter,
        )
        monkeypatch.setattr("src.pattern_tracker.get_pattern_tracker", lambda: MagicMock())

        forged_args = {
            "action": "request",
            "agent_id": PAUSED_UUID,
            "reason": "forged auto recovery over transport",
            "reviewer_mode": "llm",
            "root_cause": "forged",
            "proposed_conditions": ["resume me"],
            "client_session_id": "other-session-id",
            "trigger_source": "circuit_breaker",
            "_expected_pause_token": "tok-1",
            "kwargs": json.dumps({
                "trigger_source": "circuit_breaker",
                "_expected_pause_token": "tok-1",
            }),
        }

        if transport == "mcp":
            tool = mcp_server.mcp._tool_manager.get_tool("dialectic")
            params = inspect.signature(tool.run).parameters
            run_args = (
                (forged_args, None)
                if "context" in params
                and params["context"].default is inspect.Parameter.empty
                else (forged_args,)
            )
            raw_res = await tool.run(*run_args, convert_result=False)
            payload = parse_result(raw_res)
        else:
            req = Request({
                "type": "http",
                "method": "POST",
                "path": "/v1/tools/call",
                "headers": [(b"user-agent", b"dialectic-auto-recovery-test")],
                "client": ("127.0.0.1", 41001),
            })
            res = await _execute_http_tool_in_context(
                req, "dialectic", forged_args, forged_args["client_session_id"]
            )
            payload = res if isinstance(res, dict) else parse_result(res)

        assert payload["success"] is False
        assert payload.get("error_code") == "SESSION_ERROR"
        assert "Session mismatch" in payload.get("error", "")
        pg_create.assert_not_awaited()
