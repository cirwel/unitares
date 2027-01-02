"""Centralized strict caller-proof gate for server-inferred bindings (#425 parity).

Pins:
1. Fail-closed policy partition covering every ``requires_identity="required"``
   tool/action: ``handler_owned`` (bespoke check-in/KG), narrow
   ``_INFERRED_BINDING_RESIDENT_EXEMPT_TOOLS`` allowlist (``reject``), and
   default ``reject_no_exempt`` for operator, admin, observe, calibration,
   config, lifecycle, dialectic, export, dashboard, process-binding,
   external-egress, ``knowledge(notices)``, and future required tools.
2. Symmetric MCP (``enforce_caller_proven_identity``) and REST
   (``_inferred_binding_refusal_or_none``) enforcement with identical refusal
   shape, neutral audit attribution (including handler-owned refusals),
   identity-neutral ``agent_signature == {"uuid": None}``, and no pre-refusal
   session-TTL/anchor/sticky-cache reinforcement.
3. ``kwargs``-wrapped action smuggling and REST unbound non-UUID ``agent_id``
   cannot bypass or downgrade policy.
4. ``/mcp/`` ``X-Unitares-Operator`` parity for required tools (without
   affecting ``pre_onboard`` reads or polluting sticky/anchor caches) and
   shared ``Mcp-Session-Id`` sticky-hit refusal for proofless subagents after
   parent ``start_session``.
5. Prerequisite stale-``proof_origin`` and contextvar fixes: REST explicit-bind
   corroboration (token + CSID), REST request & nested-tool context cleanup
   (including ``_continuity_token_invalid`` & ``_unbound_resolution``),
   PATH 2.8 ``token_rebind``, PATH 2.75 ``X-Agent-Id`` recovery (token + UDS
   substrate attestation), and full Starlette ``http_call_tool`` end-to-end
   parity.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from starlette.applications import Starlette
from starlette.routing import Route

# Settle handler imports so every registered tool and router is populated.
import src.mcp_handlers  # noqa: F401
import src.mcp_handlers.consolidated  # noqa: F401
import src.mcp_handlers.core  # noqa: F401
from src.mcp_handlers.context import (
    SessionSignals,
    get_context_resolved_agent_id,
    get_continuity_token_invalid,
    get_credential_proof_uuid,
    get_session_proof_origin,
    get_session_resolution_source,
    get_unbound_resolution,
    mark_continuity_token_invalid,
    reset_continuity_token_invalid,
    reset_credential_proof_uuid,
    reset_csid_injected_source,
    reset_csid_transport_injected,
    reset_session_context,
    reset_session_proof_origin,
    reset_session_resolution_source,
    reset_session_signals,
    reset_unbound_resolution,
    set_credential_proof_uuid,
    set_csid_injected_source,
    set_csid_transport_injected,
    set_session_context,
    set_session_proof_origin,
    set_session_resolution_source,
    set_session_signals,
    set_unbound_resolution,
    update_context_agent_id,
)
from src.mcp_handlers.decorators import (
    get_registered_tool_definitions,
    get_router_action_handlers,
)
from src.mcp_handlers.identity_bootstrap import (
    _INFERRED_BINDING_RESIDENT_EXEMPT_TOOLS,
    inferred_binding_gate_refusal,
    inferred_binding_policy_class,
    is_exempt_from_caller_proof,
)


SIBLING_UUID = "11111111-1111-4111-8111-111111111111"
OTHER_UUID = "22222222-2222-4222-8222-222222222222"
OPERATOR_UUID = "33333333-3333-4333-8333-333333333333"


@pytest.fixture
def clean_proof_context():
    """Isolate proof/session contextvars per test."""
    from src.mcp_handlers.context import (
        clear_continuity_token_invalid,
        reset_caller_proof_exemption,
        reset_deferred_pin_refresh_candidate,
        reset_verified_token_proof_uuid,
        set_caller_proof_exemption,
        set_deferred_pin_refresh_candidate,
        set_verified_token_proof_uuid,
    )

    t_proof = set_session_proof_origin(None)
    t_src = set_session_resolution_source(None)
    t_cred = set_credential_proof_uuid(None)
    t_vtok = set_verified_token_proof_uuid(None)
    t_pin = set_deferred_pin_refresh_candidate(None)
    t_ex = set_caller_proof_exemption(None)
    t_inv = clear_continuity_token_invalid()
    t_unb = set_unbound_resolution(None)
    t_inj = set_csid_transport_injected(False)
    t_isrc = set_csid_injected_source(None)
    t_sig = set_session_signals(None)
    try:
        yield
    finally:
        reset_session_signals(t_sig)
        reset_csid_injected_source(t_isrc)
        reset_csid_transport_injected(t_inj)
        reset_unbound_resolution(t_unb)
        reset_continuity_token_invalid(t_inv)
        reset_caller_proof_exemption(t_ex)
        reset_deferred_pin_refresh_candidate(t_pin)
        reset_verified_token_proof_uuid(t_vtok)
        reset_credential_proof_uuid(t_cred)
        reset_session_resolution_source(t_src)
        reset_session_proof_origin(t_proof)


# ---------------------------------------------------------------------------
# 1. Fail-closed policy classification invariants & registry exhaustiveness
# ---------------------------------------------------------------------------


def test_policy_class_partitions_required_tools_and_fails_closed_no_exempt():
    # handler_owned: process_agent_update, leave_note, and non-notices knowledge actions
    assert inferred_binding_policy_class("process_agent_update", None) == "handler_owned"
    assert inferred_binding_policy_class("leave_note", None) == "handler_owned"
    for kg_action in (
        "store",
        "update",
        "note",
        "cleanup",
        "synthesize",
        "supersede",
        "promote",
        "audit",
    ):
        assert inferred_binding_policy_class("knowledge", kg_action) == "handler_owned"

    # Narrow resident-exempt allowlist ("reject")
    for tool in sorted(_INFERRED_BINDING_RESIDENT_EXEMPT_TOOLS):
        assert inferred_binding_policy_class(tool, None) == "reject"

    # Default fail-closed ("reject_no_exempt"): operator, admin, observe,
    # calibration, config, lifecycle, dialectic, export, external-egress,
    # dashboard, process-bindings, knowledge(notices), and future unknown tools
    for tool, action in [
        ("admin", "cleanup_locks"),
        ("admin", "tool_usage"),
        ("observe", "telemetry"),
        ("observe", "audit_events"),
        ("knowledge", "notices"),
        ("calibration", "rebuild"),
        ("config", "set"),
        ("set_thresholds", None),
        ("operator_resume_agent", None),
        ("archive_old_test_agents", None),
        ("archive_orphan_agents", None),
        ("get_workspace_health", None),
        ("dashboard", None),
        ("list_process_bindings", None),
        ("agent", "archive"),
        ("agent", "delete"),
        ("agent", "resume"),
        ("agent", "update"),
        ("agent", "release_presence"),
        ("dialectic", "request"),
        ("dialectic", "reassign"),
        ("dialectic", "reconcile_effect"),
        ("export", "file"),
        ("export", "history"),
        ("consult", None),
        ("delegate_inference", None),
        ("call_model", None),
        ("self_recovery", "quick"),
        ("cirs_protocol", None),
        ("future_unknown_write_tool", None),
    ]:
        assert inferred_binding_policy_class(tool, action) == "reject_no_exempt", (
            f"Expected reject_no_exempt for {(tool, action)}"
        )


def test_every_registered_required_tool_has_explicit_safe_policy():
    """Exhaustive exact-set guard over every registered requires_identity='required'
    tool and router action: any new resident-exempt or handler-owned entry
    breaks exact equality, and every other required call MUST fail closed to
    'reject_no_exempt'."""
    defs = get_registered_tool_definitions()
    routers = get_router_action_handlers()

    expected_handler_owned = {
        ("process_agent_update", None),
        ("leave_note", None),
        ("knowledge", "store"),
        ("knowledge", "update"),
        ("knowledge", "note"),
        ("knowledge", "cleanup"),
        ("knowledge", "synthesize"),
        ("knowledge", "supersede"),
        ("knowledge", "promote"),
        ("knowledge", "audit"),
    }
    expected_resident_exempt = {
        ("outcome_event", None),
        ("record_progress_pulse", None),
        ("mark_response_complete", None),
        ("get_trajectory_status", None),
        ("verify_trajectory_identity", None),
        ("outcome_correlation", None),
        ("simulate_update", None),
    }

    observed_handler_owned = set()
    observed_resident_exempt = set()
    observed_no_exempt = set()

    for tool_name, td in defs.items():
        if td.requires_identity == "pre_onboard":
            continue
        actions = routers.get(tool_name)
        entries = (
            [
                (tool_name, action)
                for action in actions
                if not (td.pre_onboard_actions and action in td.pre_onboard_actions)
            ]
            if actions
            else [(tool_name, None)]
        )
        for entry in entries:
            policy = inferred_binding_policy_class(entry[0], entry[1])
            if policy == "handler_owned":
                observed_handler_owned.add(entry)
            elif policy == "reject":
                observed_resident_exempt.add(entry)
            else:
                assert policy == "reject_no_exempt", f"Unexpected policy {policy!r} for {entry}"
                observed_no_exempt.add(entry)

    assert observed_handler_owned == expected_handler_owned
    assert observed_resident_exempt == expected_resident_exempt
    assert ("knowledge", "notices") in observed_no_exempt
    assert ("observe", "telemetry") in observed_no_exempt
    assert ("admin", "cleanup_locks") in observed_no_exempt
    assert ("dashboard", None) in observed_no_exempt
    assert ("delegate_inference", None) in observed_no_exempt
    assert ("dialectic", "reassign") in observed_no_exempt
    assert ("export", "file") in observed_no_exempt


# ---------------------------------------------------------------------------
# 2. Core gate behavior: handler_owned, pre_onboard, strict toggle, exemptions
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool_name,args",
    [
        ("process_agent_update", {"response_text": "hi"}),
        ("sync_state", {"response_text": "hi"}),
        ("knowledge", {"action": "store", "summary": "x"}),
        ("store_finding", {"summary": "x"}),
        ("leave_note", {"summary": "x"}),
    ],
)
async def test_handler_owned_tools_pass_centralized_gate(
    monkeypatch, clean_proof_context, tool_name, args
):
    monkeypatch.setenv("STRICT_IDENTITY_REQUIRED", "true")
    set_session_proof_origin("server_inferred")
    set_session_resolution_source("ip_ua_fingerprint")

    refusal = await inferred_binding_gate_refusal(
        tool_name, args, bound_agent_id=SIBLING_UUID, transport_surface="mcp_dispatch"
    )
    assert refusal is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool_name,args",
    [
        ("agent", {"action": "list"}),
        ("agent", {"action": "get"}),
        ("config", {"action": "get"}),
        ("config", {}),  # default_action="get"
        ("calibration", {"action": "check"}),
        ("calibration", {}),  # default_action="check"
        ("dialectic", {"action": "list"}),
        ("dialectic", {}),  # default_action="list"
        ("admin", {"action": "server_info"}),
        ("knowledge", {"action": "search"}),
        ("observe", {"action": "anomalies"}),
    ],
)
async def test_pre_onboard_calls_pass_centralized_gate(
    monkeypatch, clean_proof_context, tool_name, args
):
    monkeypatch.setenv("STRICT_IDENTITY_REQUIRED", "true")
    set_session_proof_origin("server_inferred")
    set_session_resolution_source("ip_ua_fingerprint")

    refusal = await inferred_binding_gate_refusal(
        tool_name, args, bound_agent_id=SIBLING_UUID, transport_surface="rest_tool_call"
    )
    assert refusal is None


@pytest.mark.asyncio
async def test_non_strict_or_non_inferred_origins_pass(monkeypatch, clean_proof_context):
    monkeypatch.setenv("STRICT_IDENTITY_REQUIRED", "0")
    set_session_proof_origin("server_inferred")
    assert (
        await inferred_binding_gate_refusal(
            "outcome_event",
            {"outcome_type": "task_completed"},
            bound_agent_id=SIBLING_UUID,
            transport_surface="mcp_dispatch",
        )
        is None
    )

    monkeypatch.setenv("STRICT_IDENTITY_REQUIRED", "true")
    set_session_proof_origin(None)
    assert (
        await inferred_binding_gate_refusal(
            "config",
            {"action": "set"},
            bound_agent_id=SIBLING_UUID,
            transport_surface="rest_tool_call",
        )
        is None
    )

    set_session_proof_origin("caller_asserted")
    assert (
        await inferred_binding_gate_refusal(
            "agent",
            {"action": "archive", "agent_id": OTHER_UUID},
            bound_agent_id=SIBLING_UUID,
            transport_surface="mcp_dispatch",
        )
        is None
    )


@pytest.mark.asyncio
async def test_substrate_exemption_applies_only_to_resident_allowlist(
    monkeypatch, clean_proof_context
):
    monkeypatch.setenv("STRICT_IDENTITY_REQUIRED", "true")
    set_session_proof_origin("server_inferred")
    set_session_resolution_source("ip_ua_fingerprint")

    exempt_mock = AsyncMock(return_value=True)
    with patch(
        "src.mcp_handlers.identity_bootstrap.is_exempt_from_caller_proof",
        exempt_mock,
    ):
        # Resident allowlist tools honor substrate exemption
        from src.mcp_handlers.context import set_caller_proof_exemption

        for tool_name, args in [
            ("outcome_event", {"outcome_type": "task_completed"}),
            ("record_result", {"outcome_type": "task_completed"}),
            ("record_progress_pulse", {}),
            ("mark_response_complete", {}),
        ]:
            set_caller_proof_exemption(None)
            assert (
                await inferred_binding_gate_refusal(
                    tool_name,
                    args,
                    bound_agent_id=SIBLING_UUID,
                    transport_surface="mcp_dispatch",
                )
                is None
            )
        assert exempt_mock.await_count == 4

        # Operator, privileged, cross-agent, external-egress, observe, and
        # knowledge(notices) tools NEVER exempt residents
        exempt_mock.reset_mock()
        for tool_name, args in [
            ("config", {"action": "set", "thresholds": {}}),
            ("set_thresholds", {"thresholds": {}}),
            ("calibration", {"action": "rebuild"}),
            ("admin", {"action": "cleanup_locks"}),
            ("observe", {"action": "telemetry"}),
            ("knowledge", {"action": "notices"}),
            ("dashboard", {}),
            ("list_process_bindings", {}),
            ("delegate_inference", {"prompt": "hi"}),
            ("consult", {"brief": "hi"}),
            ("export", {"action": "file"}),
            ("dialectic", {"action": "reassign"}),
            ("dialectic", {"action": "reconcile_effect"}),
            ("agent", {"action": "archive", "agent_id": OTHER_UUID}),
            ("agent", {"action": "delete", "agent_id": OTHER_UUID}),
            ("agent", {"action": "update", "tags": ["x"]}),
            ("operator_resume_agent", {"target_agent_id": OTHER_UUID}),
            ("archive_old_test_agents", {}),
            ("archive_orphan_agents", {}),
            ("get_workspace_health", {}),
        ]:
            refusal = await inferred_binding_gate_refusal(
                tool_name,
                args,
                bound_agent_id=SIBLING_UUID,
                transport_surface="rest_tool_call",
            )
            assert refusal is not None, f"Expected refusal for {(tool_name, args)}"
            assert refusal["status"] == "identity_required"
            assert refusal["refused"] is True
            assert refusal["rollout_flag"] == "STRICT_IDENTITY_REQUIRED"
            assert refusal["surface_context"]["policy_class"] == "reject_no_exempt"
        assert exempt_mock.await_count == 0


@pytest.mark.asyncio
async def test_resolve_caller_proof_exemption_fails_closed_and_logs_on_timeout(
    monkeypatch, clean_proof_context, caplog
):
    """The 0.5s lookup budget and failure logging apply inside
    resolve_caller_proof_exemption (centralized gate only), failing closed on
    both timeouts and DB exceptions without changing is_exempt_from_caller_proof's
    existing behavior for handler-owned paths."""
    import logging
    from src.mcp_handlers.context import set_caller_proof_exemption
    from src.mcp_handlers.identity_bootstrap import resolve_caller_proof_exemption

    async def _slow_true(_agent_uuid):
        await asyncio.sleep(0.05)
        return True

    fake_db = MagicMock()
    fake_db.is_substrate_earned = AsyncMock(side_effect=_slow_true)
    monkeypatch.setattr(
        "src.mcp_handlers.identity_bootstrap._EXEMPTION_LOOKUP_TIMEOUT_SECONDS",
        0.01,
    )
    with (
        caplog.at_level(logging.WARNING, logger="src.mcp_handlers.identity_bootstrap"),
        patch("src.db.get_db", return_value=fake_db),
    ):
        assert await resolve_caller_proof_exemption(SIBLING_UUID) is False
        # Handler-owned direct predicate is NOT capped by the centralized-gate timeout
        assert await is_exempt_from_caller_proof(SIBLING_UUID) is True

    assert any("timed out" in rec.message for rec in caplog.records)

    # DB/predicate exceptions also log a warning before failing closed
    caplog.clear()
    set_caller_proof_exemption(None)
    broken_db = MagicMock()
    broken_db.is_substrate_earned = AsyncMock(side_effect=RuntimeError("pg down"))
    with (
        caplog.at_level(logging.WARNING, logger="src.mcp_handlers.identity_bootstrap"),
        patch("src.db.get_db", return_value=broken_db),
    ):
        assert await resolve_caller_proof_exemption(SIBLING_UUID) is False
        assert await is_exempt_from_caller_proof(SIBLING_UUID) is False

    assert any("pg down" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_kwargs_wrapped_smuggling_cannot_bypass_or_downgrade_policy(
    monkeypatch, clean_proof_context
):
    monkeypatch.setenv("STRICT_IDENTITY_REQUIRED", "true")
    set_session_proof_origin("server_inferred")
    set_session_resolution_source("pinned_onboard_session")

    exempt_mock = AsyncMock(return_value=True)
    with patch(
        "src.mcp_handlers.identity_bootstrap.is_exempt_from_caller_proof",
        exempt_mock,
    ):
        for tool_name, args in [
            ("agent", {"action": "list", "kwargs": {"action": "archive"}}),
            ("agent", {"action": "archive", "kwargs": {"action": "list"}}),
            ("agent", {"action": "list", "kwargs": {"action": "", "op": "delete"}}),
            ("config", {"action": "get", "kwargs": {"action": "set"}}),
            ("knowledge", {"action": "search", "kwargs": {"action": "notices"}}),
        ]:
            refusal = await inferred_binding_gate_refusal(
                tool_name,
                args,
                bound_agent_id=SIBLING_UUID,
                transport_surface="rest_tool_call",
            )
            assert refusal is not None, f"Smuggled call bypassed gate: {(tool_name, args)}"
            assert refusal["surface_context"]["policy_class"] == "reject_no_exempt"
        assert exempt_mock.await_count == 0


@pytest.mark.asyncio
async def test_refusal_wording_adapts_for_routers_aliases_overrides_reads_and_injected_source(
    monkeypatch, clean_proof_context
):
    monkeypatch.setenv("STRICT_IDENTITY_REQUIRED", "true")
    set_session_proof_origin("server_inferred")
    set_session_resolution_source("explicit_client_session_id")
    set_csid_injected_source("pinned_onboard_session")

    with patch(
        "src.mcp_handlers.identity_bootstrap.is_exempt_from_caller_proof",
        AsyncMock(return_value=False),
    ):
        # Router write + REST injected pin source accurately reported
        router_refusal = await inferred_binding_gate_refusal(
            "agent",
            {"action": "archive", "agent_id": OTHER_UUID},
            bound_agent_id=SIBLING_UUID,
            transport_surface="rest_tool_call",
        )
        assert router_refusal is not None
        assert "agent(action='archive'" in router_refusal["safe_options"][0]["call"]
        assert router_refusal["surface_context"]["action"] == "archive"
        assert router_refusal["surface_context"]["session_resolution_source"] == "pinned_onboard_session"
        assert "This write resolved" in router_refusal["hint"]

        # Workflow alias without override: retry uses alias name directly
        alias_refusal = await inferred_binding_gate_refusal(
            "request_review",
            {"issue_description": "check"},
            bound_agent_id=SIBLING_UUID,
            transport_surface="mcp_dispatch",
        )
        assert alias_refusal is not None
        assert alias_refusal["tool"] == "request_review"
        assert alias_refusal["safe_options"][0]["call"].startswith("request_review(...,")
        assert "request_review / dialectic(action='request')" in alias_refusal["next_step"]

        # Workflow alias WITH explicit overriding action: retry names canonical + action
        override_refusal = await inferred_binding_gate_refusal(
            "request_review",
            {"action": "reassign", "session_id": "s1"},
            bound_agent_id=SIBLING_UUID,
            transport_surface="mcp_dispatch",
        )
        assert override_refusal is not None
        assert override_refusal["safe_options"][0]["call"].startswith(
            "dialectic(action='reassign',"
        )
        assert "dialectic(action='reassign')" in override_refusal["next_step"]

        # Read-classified required tool: uses "call" wording and matching stay_read_only
        read_refusal = await inferred_binding_gate_refusal(
            "admin",
            {"action": "tool_usage"},
            bound_agent_id=SIBLING_UUID,
            transport_surface="rest_tool_call",
        )
        assert read_refusal is not None
        assert "This call resolved" in read_refusal["hint"]
        assert "Retry this call (admin(action='tool_usage'))" in read_refusal["next_step"]
        stay_ro = next(
            o for o in read_refusal["safe_options"] if o["action"] == "stay_read_only"
        )
        assert "without writing" not in stay_ro["when"]


# ---------------------------------------------------------------------------
# 3. MCP & REST end-to-end transport parity + audit neutrality + non-UUID REST guard
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool_name,args,expected_policy",
    [
        ("outcome_event", {"outcome_type": "task_completed"}, "reject"),
        ("record_result", {"outcome_type": "task_completed"}, "reject"),
        ("agent", {"action": "archive", "agent_id": OTHER_UUID}, "reject_no_exempt"),
        ("dialectic", {"action": "request", "issue_description": "x"}, "reject_no_exempt"),
        ("request_review", {"issue_description": "x"}, "reject_no_exempt"),
        ("config", {"action": "set", "thresholds": {}}, "reject_no_exempt"),
        ("calibration", {"action": "rebuild"}, "reject_no_exempt"),
        ("admin", {"action": "cleanup_locks"}, "reject_no_exempt"),
        ("observe", {"action": "telemetry"}, "reject_no_exempt"),
        ("knowledge", {"action": "notices"}, "reject_no_exempt"),
        ("cirs_protocol", {"protocol": "void_alert"}, "reject_no_exempt"),
        ("self_recovery", {"action": "check"}, "reject_no_exempt"),
    ],
)
async def test_mcp_and_rest_parity_refuse_server_inferred_with_neutral_audit(
    monkeypatch, clean_proof_context, tool_name, args, expected_policy
):
    from src.mcp_handlers import TOOL_HANDLERS
    from src.mcp_handlers.tool_stability import resolve_tool_alias
    from src.services.http_tool_service import execute_http_tool
    from src.tool_registration import get_tool_wrapper

    monkeypatch.setenv("STRICT_IDENTITY_REQUIRED", "true")
    canonical, _ = resolve_tool_alias(tool_name)
    spy_handler = AsyncMock(return_value=[])
    monkeypatch.setitem(TOOL_HANDLERS, canonical, spy_handler)

    # --- MCP path ---
    mcp_recorded = []

    async def _fake_resolve_identity(name, arguments, ctx):
        set_session_proof_origin("server_inferred")
        set_session_resolution_source("pinned_onboard_session")
        ctx.context_token = set_session_context(
            session_key="pin-session",
            client_session_id=None,
            agent_id=SIBLING_UUID,
        )
        update_context_agent_id(SIBLING_UUID)
        ctx.bound_agent_id = SIBLING_UUID
        ctx.identity_result = {"agent_uuid": SIBLING_UUID, "source": "pinned_onboard_session"}
        arguments["_middleware_identity_session_key"] = "pin-session"
        arguments["_middleware_identity_result"] = dict(ctx.identity_result)
        return name, arguments, ctx

    from src.mcp_handlers import middleware as mw

    patched_pre_steps = [
        _fake_resolve_identity if step is mw.resolve_identity else step
        for step in mw.PRE_DISPATCH_STEPS
    ]
    with (
        patch.object(mw, "PRE_DISPATCH_STEPS", patched_pre_steps),
        patch(
            "src.mcp_handlers.identity_bootstrap.is_exempt_from_caller_proof",
            AsyncMock(return_value=False),
        ),
        patch(
            "src.tool_registration.record_tool_usage",
            side_effect=lambda **kw: mcp_recorded.append(kw),
        ),
    ):
        mcp_resp = await get_tool_wrapper(tool_name)(**dict(args))

    assert spy_handler.await_count == 0
    assert mcp_resp["status"] == "identity_required"
    assert mcp_resp["refused"] is True
    assert mcp_resp["rollout_flag"] == "STRICT_IDENTITY_REQUIRED"
    assert mcp_resp["surface_context"]["transport_surface"] == "mcp_dispatch"
    assert mcp_resp["surface_context"]["policy_class"] == expected_policy
    assert mcp_resp["identity_assurance"]["proof_origin"] == "server_inferred"
    assert mcp_resp["identity_assurance"]["caller_proven"] is False
    assert mcp_resp["agent_signature"] == {"uuid": None}
    assert len(mcp_recorded) == 1
    assert mcp_recorded[0]["agent_id"] is None
    assert mcp_recorded[0]["actor_verified"] is False
    assert mcp_recorded[0]["success"] is False
    assert mcp_recorded[0]["error_type"] == "identity_required"

    # --- REST path ---
    rest_recorded = []
    ctx_token = set_session_context(session_key="pin-session", client_session_id="inj-csid")
    try:
        update_context_agent_id(SIBLING_UUID)
        set_session_proof_origin("server_inferred")
        set_session_resolution_source("pinned_onboard_session")
        with (
            patch(
                "src.mcp_handlers.identity_bootstrap.is_exempt_from_caller_proof",
                AsyncMock(return_value=False),
            ),
            patch(
                "src.services.http_tool_service.record_tool_usage",
                side_effect=lambda **kw: rest_recorded.append(kw),
            ),
        ):
            rest_resp = await execute_http_tool(tool_name, dict(args))
            assert get_context_resolved_agent_id() is None
    finally:
        reset_session_context(ctx_token)

    assert spy_handler.await_count == 0
    assert rest_resp["status"] == "identity_required"
    assert rest_resp["refused"] is True
    assert rest_resp["rollout_flag"] == "STRICT_IDENTITY_REQUIRED"
    assert rest_resp["surface_context"]["transport_surface"] == "rest_tool_call"
    assert rest_resp["surface_context"]["policy_class"] == expected_policy
    assert rest_resp["identity_assurance"]["proof_origin"] == "server_inferred"
    assert rest_resp["identity_assurance"]["caller_proven"] is False
    assert len(rest_recorded) == 1
    assert rest_recorded[0]["agent_id"] is None
    assert rest_recorded[0]["audit_agent_id"] is None
    assert rest_recorded[0]["actor_verified"] is False
    assert rest_recorded[0]["success"] is False
    assert rest_recorded[0]["error_type"] == "identity_required"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool_name,args",
    [
        ("calibration", {"action": "rebuild", "agent_id": "foo"}),
        ("admin", {"action": "cleanup_locks", "agent_id": "foo"}),
        ("dashboard", {"agent_id": "foo"}),
        ("get_workspace_health", {"agent_id": "foo"}),
        ("delegate_inference", {"prompt": "hi", "agent_id": "foo"}),
        ("agent", {"action": "archive", "agent_id": "foo"}),
        ("list_process_bindings", {"agent_id": "foo"}),
    ],
)
async def test_rest_unbound_non_uuid_agent_id_cannot_bypass_strict_gate(
    monkeypatch, clean_proof_context, tool_name, args
):
    """Regression: sending an arbitrary non-UUID agent_id with no resolved
    binding must NOT bypass _strict_identity_refusal_or_none on non-legacy tools."""
    from src.services.http_tool_service import execute_http_tool

    monkeypatch.setenv("STRICT_IDENTITY_REQUIRED", "true")
    fallback = AsyncMock()
    recorded = []
    with (
        patch("src.mcp_handlers.context.get_context_resolved_agent_id", return_value=None),
        patch("src.services.http_tool_service.execute_http_dispatch_fallback", fallback),
        patch(
            "src.services.http_tool_service.record_tool_usage",
            side_effect=lambda **kw: recorded.append(kw),
        ),
    ):
        resp = await execute_http_tool(tool_name, dict(args))

    assert resp["status"] == "identity_required"
    assert resp["refused"] is True
    fallback.assert_not_awaited()
    assert len(recorded) == 1
    assert recorded[0]["agent_id"] is None
    assert recorded[0]["actor_verified"] is False


@pytest.mark.asyncio
async def test_handler_owned_server_inferred_refusal_records_neutral_audit(
    monkeypatch, clean_proof_context
):
    """Even handler-owned strict refusals (process_agent_update) must not log
    the inferred sibling's UUID as actor_verified=True in audit.tool_usage."""
    from src.mcp_handlers.identity_bootstrap import inferred_binding_refusal_payload
    from src.mcp_handlers.response_base import success_response
    from src.services.http_tool_service import execute_http_tool

    monkeypatch.setenv("STRICT_IDENTITY_REQUIRED", "true")
    refusal_text = success_response(
        inferred_binding_refusal_payload(
            "process_agent_update",
            retry_call="sync_state",
            retry_label="sync_state / process_agent_update",
            identity_assurance={"proof_origin": "server_inferred", "caller_proven": False},
            surface_context={"transport_surface": "process_agent_update"},
        )
    )
    recorded = []
    ctx_token = set_session_context(session_key="pin-session", client_session_id="inj")
    try:
        update_context_agent_id(SIBLING_UUID)
        set_session_proof_origin("server_inferred")
        with (
            patch(
                "src.services.http_tool_service.get_direct_http_tool_handler",
                return_value=AsyncMock(return_value=refusal_text),
            ),
            patch(
                "src.services.http_tool_service.record_tool_usage",
                side_effect=lambda **kw: recorded.append(kw),
            ),
        ):
            resp = await execute_http_tool("process_agent_update", {"response_text": "hi"})
    finally:
        reset_session_context(ctx_token)

    assert resp["status"] == "identity_required"
    assert len(recorded) == 1
    assert recorded[0]["agent_id"] is None
    assert recorded[0]["audit_agent_id"] is None
    assert recorded[0]["actor_verified"] is False
    assert recorded[0]["success"] is False
    assert recorded[0]["error_type"] == "identity_required"


# ---------------------------------------------------------------------------
# 4. /mcp/ X-Unitares-Operator parity & Mcp-Session-Id call #1/#2+ parity
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mcp_operator_token_earns_caller_asserted_without_sticky_pollution(
    monkeypatch, clean_proof_context
):
    from src.mcp_handlers import TOOL_HANDLERS
    from src.mcp_handlers.middleware import identity_step
    from src.mcp_handlers.response_base import success_response
    from src.tool_registration import get_tool_wrapper

    monkeypatch.setenv("STRICT_IDENTITY_REQUIRED", "true")
    monkeypatch.setenv("UNITARES_OPERATOR_TOKENS", "mcp-op-secret")
    identity_step._transport_identity_cache.clear()

    spy_handler = AsyncMock(return_value=success_response({"ok": True}))
    monkeypatch.setitem(TOOL_HANDLERS, "config", spy_handler)

    signals = SessionSignals(
        transport="mcp",
        ip_ua_fingerprint="127.0.0.1:op1234",
        mcp_session_id="conn-op-1",
        unitares_operator_token="mcp-op-secret",
    )
    sig_tok = set_session_signals(signals)
    try:
        with (
            patch(
                "src.mcp_handlers.identity.operator.resolve_operator_identity",
                AsyncMock(
                    return_value={
                        "agent_uuid": OPERATOR_UUID,
                        "session_key": "operator:abc123",
                        "source": "operator_token",
                    }
                ),
            ),
            patch("src.tool_registration.record_tool_usage"),
        ):
            resp = await get_tool_wrapper("config")(action="set", thresholds={})
    finally:
        reset_session_signals(sig_tok)

    assert resp["ok"] is True
    assert spy_handler.await_count == 1
    # Operator identity must NEVER leak into the shared connection sticky cache
    assert identity_step._transport_identity_cache == {}

    # Pre-onboard reads naming another agent must stay unbound when
    # X-Unitares-Operator is present (never triggering inject_identity's
    # identity_mismatch on target reads outside _OPERATOR_TARGET_CALLS).
    read_spy = AsyncMock(return_value=success_response({"ok": True, "target": OTHER_UUID}))
    monkeypatch.setitem(TOOL_HANDLERS, "knowledge", read_spy)
    sig_tok2 = set_session_signals(signals)
    try:
        with (
            patch(
                "src.mcp_handlers.identity.operator.resolve_operator_identity",
                AsyncMock(
                    return_value={
                        "agent_uuid": OPERATOR_UUID,
                        "session_key": "operator:abc123",
                        "source": "operator_token",
                    }
                ),
            ),
            patch("src.tool_registration.record_tool_usage"),
        ):
            read_resp = await get_tool_wrapper("knowledge")(
                action="get", agent_id=OTHER_UUID
            )
    finally:
        reset_session_signals(sig_tok2)

    assert read_resp["ok"] is True
    assert read_resp["target"] == OTHER_UUID
    assert read_spy.await_count == 1

    # Handler-owned calls (leave_note, sync_state) must NOT be silently
    # reattributed to the operator UUID just because X-Unitares-Operator is set.
    note_seen = {}

    async def _capture_note(arguments):
        note_seen["bound"] = get_context_resolved_agent_id()
        return success_response({"ok": True})

    monkeypatch.setitem(TOOL_HANDLERS, "leave_note", _capture_note)
    sig_tok3 = set_session_signals(signals)
    try:
        with (
            patch(
                "src.mcp_handlers.identity.operator.resolve_operator_identity",
                AsyncMock(
                    return_value={
                        "agent_uuid": OPERATOR_UUID,
                        "session_key": "operator:abc123",
                        "source": "operator_token",
                    }
                ),
            ),
            patch(
                "src.mcp_handlers.identity.handlers.resolve_session_identity",
                AsyncMock(
                    return_value={
                        "agent_uuid": SIBLING_UUID,
                        "persisted": False,
                        "source": "redis",
                    }
                ),
            ),
            patch("src.tool_registration.record_tool_usage"),
        ):
            note_resp = await get_tool_wrapper("leave_note")(summary="hello")
    finally:
        reset_session_signals(sig_tok3)

    assert note_resp["ok"] is True
    assert note_seen["bound"] == SIBLING_UUID
    assert note_seen["bound"] != OPERATOR_UUID

    # Operator presenting BOTH X-Session-ID AND Mcp-Session-Id on a
    # reject_no_exempt call (config(set)): Mcp-Session-Id outranks X-Session-ID
    # in derive_session_key, so the operator branch MUST NOT skip it.
    both_headers_signals = SessionSignals(
        transport="mcp",
        ip_ua_fingerprint="127.0.0.1:op1234",
        mcp_session_id="conn-op-2",
        x_session_id="x-sess-op-2",
        unitares_operator_token="mcp-op-secret",
    )
    sig_tok4 = set_session_signals(both_headers_signals)
    try:
        with (
            patch(
                "src.mcp_handlers.identity.operator.resolve_operator_identity",
                AsyncMock(
                    return_value={
                        "agent_uuid": OPERATOR_UUID,
                        "session_key": "operator:abc123",
                        "source": "operator_token",
                    }
                ),
            ),
            patch("src.tool_registration.record_tool_usage"),
        ):
            both_resp = await get_tool_wrapper("config")(action="set", thresholds={})
    finally:
        reset_session_signals(sig_tok4)

    assert both_resp["ok"] is True
    assert spy_handler.await_count == 2

    # use_tool gateway & agent-authored tools with X-Unitares-Operator:
    # 1) outer use_tool stays unbound so a caller with outer agent_id + nested
    #    client_session_id resolves the inner target as that agent without
    #    triggering params_step's identity_mismatch against OPERATOR_UUID.
    # 2) an agent-authored call (outcome_event) WITHOUT client_session_id MUST
    #    NOT be silently reattributed to OPERATOR_UUID — it falls through to
    #    normal resolution and refuses proofless callers as identity_required,
    #    while an exempt resident with a warm sticky binding keeps its own UUID.
    # 3) an operator/admin call (config(action='set')) via use_tool without
    #    nested proof STILL binds the inner call to OPERATOR_UUID.
    outcome_seen = []

    async def _capture_outcome(arguments):
        outcome_seen.append(get_context_resolved_agent_id())
        return success_response({"ok": True})

    monkeypatch.setitem(TOOL_HANDLERS, "outcome_event", _capture_outcome)
    sig_tok5 = set_session_signals(signals)
    try:
        with (
            patch(
                "src.mcp_handlers.identity.operator.resolve_operator_identity",
                AsyncMock(
                    return_value={
                        "agent_uuid": OPERATOR_UUID,
                        "session_key": "operator:abc123",
                        "source": "operator_token",
                    }
                ),
            ),
            patch(
                "src.mcp_handlers.identity.handlers.resolve_session_identity",
                AsyncMock(
                    return_value={
                        "agent_uuid": SIBLING_UUID,
                        "persisted": False,
                        "source": "redis",
                    }
                ),
            ),
            patch(
                "src.mcp_handlers.identity_bootstrap.is_exempt_from_caller_proof",
                AsyncMock(return_value=False),
            ),
            patch("src.tool_registration.record_tool_usage"),
        ):
            # 1) Nested explicit proof on agent-authored tool -> resolves as SIBLING_UUID
            nested_agent_resp = await get_tool_wrapper("use_tool")(
                tool_name="outcome_event",
                agent_id=SIBLING_UUID,
                arguments={
                    "outcome_type": "task_completed",
                    "client_session_id": "sibling-nested-csid",
                },
            )
            # 2a) Proofless agent-authored call on operator connection -> refused, NEVER reattributed
            proofless_outcome_resp = await get_tool_wrapper("outcome_event")(
                outcome_type="task_completed",
            )
            proofless_nested_outcome_resp = await get_tool_wrapper("use_tool")(
                tool_name="outcome_event",
                arguments={"outcome_type": "task_completed"},
            )
            # 3) Operator/admin call via use_tool without nested proof -> binds to OPERATOR_UUID
            nested_op_config_resp = await get_tool_wrapper("use_tool")(
                tool_name="config",
                arguments={"action": "set", "thresholds": {}},
            )
    finally:
        reset_session_signals(sig_tok5)

    assert nested_agent_resp["ok"] is True
    assert proofless_outcome_resp["status"] == "identity_required"
    assert proofless_nested_outcome_resp["status"] == "identity_required"
    assert nested_op_config_resp["ok"] is True
    assert spy_handler.await_count == 3
    assert outcome_seen == [SIBLING_UUID]

    # 2b) Exempt resident with warm sticky binding on an operator-header
    # connection keeps its own resident UUID (never overridden by OPERATOR_UUID).
    identity_step.update_transport_binding(
        identity_step.transport_cache_key(signals),
        SIBLING_UUID,
        "mcp:conn-op-1",
        "redis",
        original_session_source="mcp_session_id",
    )
    sig_tok6 = set_session_signals(signals)
    try:
        with (
            patch(
                "src.mcp_handlers.identity.operator.resolve_operator_identity",
                AsyncMock(
                    return_value={
                        "agent_uuid": OPERATOR_UUID,
                        "session_key": "operator:abc123",
                        "source": "operator_token",
                    }
                ),
            ),
            patch(
                "src.mcp_handlers.identity_bootstrap.is_exempt_from_caller_proof",
                AsyncMock(return_value=True),
            ),
            patch("src.tool_registration.record_tool_usage"),
        ):
            resident_resp = await get_tool_wrapper("outcome_event")(
                outcome_type="task_completed",
            )
    finally:
        reset_session_signals(sig_tok6)
        identity_step._transport_identity_cache.clear()

    assert resident_resp["ok"] is True
    assert outcome_seen == [SIBLING_UUID, SIBLING_UUID]

    # 4) Self-service `agent` actions (update, release_presence) and `export`
    # MUST NOT bind to OPERATOR_UUID on an operator-header connection, while
    # targeted operator `agent` actions (archive, resume, delete) DO bind.
    agent_seen = []

    async def _capture_agent(arguments):
        agent_seen.append((arguments.get("action"), get_context_resolved_agent_id()))
        return success_response({"ok": True})

    export_spy = AsyncMock(return_value=success_response({"ok": True}))
    monkeypatch.setitem(TOOL_HANDLERS, "agent", _capture_agent)
    monkeypatch.setitem(TOOL_HANDLERS, "export", export_spy)
    sig_tok7 = set_session_signals(signals)
    try:
        with (
            patch(
                "src.mcp_handlers.identity.operator.resolve_operator_identity",
                AsyncMock(
                    return_value={
                        "agent_uuid": OPERATOR_UUID,
                        "session_key": "operator:abc123",
                        "source": "operator_token",
                    }
                ),
            ),
            patch(
                "src.mcp_handlers.identity.handlers.resolve_session_identity",
                AsyncMock(
                    return_value={
                        "agent_uuid": SIBLING_UUID,
                        "persisted": False,
                        "source": "redis",
                    }
                ),
            ),
            patch("src.tool_registration.record_tool_usage"),
        ):
            update_resp = await get_tool_wrapper("agent")(
                action="update", tags=["self"]
            )
            release_resp = await get_tool_wrapper("agent")(
                action="release_presence"
            )
            export_resp = await get_tool_wrapper("export")(action="file")
            archive_resp = await get_tool_wrapper("agent")(
                action="archive", agent_id=OTHER_UUID
            )
            resume_resp = await get_tool_wrapper("agent")(
                action="resume", agent_id=OTHER_UUID
            )
    finally:
        reset_session_signals(sig_tok7)

    assert update_resp["status"] == "identity_required"
    assert release_resp["status"] == "identity_required"
    assert export_resp["status"] == "identity_required"
    assert export_spy.await_count == 0
    assert archive_resp["ok"] is True
    assert resume_resp["ok"] is True
    assert agent_seen == [("archive", OPERATOR_UUID), ("resume", OPERATOR_UUID)]


@pytest.mark.asyncio
async def test_shared_mcp_session_refuses_proofless_subagent_on_both_cold_and_warm_cache(
    monkeypatch, clean_proof_context
):
    """Regression: a proofless subagent sharing Mcp-Session-Id must be refused
    consistently whether the sticky cache is COLD (fresh / expired after 2h) or
    WARM (populated after parent's start_session), without writing a sticky
    entry on refusal; presenting an explicit client_session_id passes."""
    from src.mcp_handlers import TOOL_HANDLERS
    from src.mcp_handlers.middleware import identity_step
    from src.mcp_handlers.response_base import success_response
    from src.tool_registration import get_tool_wrapper

    monkeypatch.setenv("STRICT_IDENTITY_REQUIRED", "true")
    identity_step._transport_identity_cache.clear()

    outcome_spy = AsyncMock(return_value=success_response({"ok": True}))
    config_spy = AsyncMock(return_value=success_response({"ok": True}))
    monkeypatch.setitem(TOOL_HANDLERS, "outcome_event", outcome_spy)
    monkeypatch.setitem(TOOL_HANDLERS, "config", config_spy)

    shared_signals = SessionSignals(
        transport="mcp",
        ip_ua_fingerprint="127.0.0.1:mcp111",
        mcp_session_id="shared-conn",
    )
    sig_tok = set_session_signals(shared_signals)
    try:
        with (
            patch(
                "src.mcp_handlers.identity.handlers._get_agent_status",
                AsyncMock(return_value="active"),
            ),
            patch(
                "src.mcp_handlers.identity_bootstrap.is_exempt_from_caller_proof",
                AsyncMock(return_value=False),
            ),
            patch(
                "src.mcp_handlers.identity.handlers.resolve_session_identity",
                AsyncMock(
                    return_value={
                        "agent_uuid": SIBLING_UUID,
                        "persisted": False,
                        "source": "redis",
                    }
                ),
            ),
            patch("src.tool_registration.record_tool_usage"),
        ):
            # 1) COLD sticky cache (empty): both reject_no_exempt config(set)
            #    and non-exempt outcome_event MUST refuse AND not populate cache!
            cold_cfg = await get_tool_wrapper("config")(action="set", thresholds={})
            assert cold_cfg["status"] == "identity_required"
            assert cold_cfg["refused"] is True
            assert cold_cfg["agent_signature"] == {"uuid": None}
            assert config_spy.await_count == 0
            assert identity_step._transport_identity_cache == {}

            cold_out = await get_tool_wrapper("outcome_event")(
                outcome_type="task_completed"
            )
            assert cold_out["status"] == "identity_required"
            assert cold_out["refused"] is True
            assert outcome_spy.await_count == 0
            assert identity_step._transport_identity_cache == {}

            # 2) WARM sticky cache (as left by parent start_session): still REFUSED
            identity_step.update_transport_binding(
                "sticky:127.0.0.1:mcp111:shared-conn",
                SIBLING_UUID,
                "mcp:shared-conn",
                "post_handler:onboard",
                original_session_source="mcp_session_id",
            )
            warm_out = await get_tool_wrapper("outcome_event")(
                outcome_type="task_completed"
            )
            assert warm_out["status"] == "identity_required"
            assert warm_out["refused"] is True
            assert outcome_spy.await_count == 0

            # 3) Caller presenting its own explicit client_session_id -> PASSES
            proven_resp = await get_tool_wrapper("outcome_event")(
                outcome_type="task_completed",
                client_session_id="subagent-own-csid",
            )
            assert proven_resp["ok"] is True
            assert outcome_spy.await_count == 1
    finally:
        reset_session_signals(sig_tok)


@pytest.mark.asyncio
async def test_refused_server_inferred_call_skips_pin_resolver_ttl_anchor_and_sticky_writes(
    monkeypatch, clean_proof_context
):
    """End-to-end persistence suppression through REAL derive_session_key and
    REAL resolve_session_identity (both Redis-hit and PG-hit paths): refused
    server-inferred calls must not refresh pin TTL, Redis TTL, PG activity,
    Redis warm-back, identity anchors, or sticky bindings."""
    from src.mcp_handlers import TOOL_HANDLERS
    from src.mcp_handlers.identity import resolution, session as id_session
    from src.mcp_handlers.middleware import identity_step
    from src.tool_registration import get_tool_wrapper

    monkeypatch.setenv("STRICT_IDENTITY_REQUIRED", "true")
    identity_step._transport_identity_cache.clear()

    spy_handler = AsyncMock(return_value=[])
    monkeypatch.setitem(TOOL_HANDLERS, "config", spy_handler)

    pin_calls = []

    async def _spy_lookup_pin(candidate, *, refresh_ttl=True):
        pin_calls.append((candidate, refresh_ttl))
        return "pinned-sid"

    # Case A: PG hit inside real resolve_session_identity
    fake_redis_miss = MagicMock()
    fake_redis_miss.get = AsyncMock(return_value=None)
    fake_db = MagicMock()
    fake_db.init = AsyncMock()
    fake_db.get_session = AsyncMock(return_value=SimpleNamespace(agent_id=SIBLING_UUID))
    fake_db.update_session_activity = AsyncMock()
    cache_session_spy = AsyncMock()
    refresh_ttl_spy = AsyncMock()
    anchor_spy = MagicMock()
    sticky_spy = MagicMock()

    signals = SessionSignals(
        transport="rest",
        ip_ua_fingerprint="127.0.0.1:fp9999",
    )
    sig_tok = set_session_signals(signals)
    try:
        with (
            patch.object(id_session, "lookup_onboard_pin", side_effect=_spy_lookup_pin),
            patch.object(resolution, "_get_redis", return_value=fake_redis_miss),
            patch.object(resolution, "get_db", return_value=fake_db),
            patch.object(resolution, "_cache_session", cache_session_spy),
            patch.object(resolution, "_refresh_session_ttl", refresh_ttl_spy),
            patch.object(resolution, "_substrate_http_reject", AsyncMock(return_value=None)),
            patch.object(resolution, "_get_agent_label", AsyncMock(return_value="Sibling")),
            patch.object(resolution, "_get_agent_status", AsyncMock(return_value="active")),
            patch.object(
                resolution, "_soft_verify_trajectory", AsyncMock(return_value={"checked": False})
            ),
            patch("src.db.get_db", return_value=fake_db),
            patch.object(identity_step, "_anchor_resolved_identity", anchor_spy),
            patch.object(identity_step, "update_transport_binding", sticky_spy),
            patch("src.tool_registration.record_tool_usage"),
        ):
            resp_pg = await get_tool_wrapper("config")(action="set", thresholds={})

        assert resp_pg["status"] == "identity_required"
        assert spy_handler.await_count == 0
        assert pin_calls and all(refresh is False for _, refresh in pin_calls)
        cache_session_spy.assert_not_awaited()
        refresh_ttl_spy.assert_not_awaited()
        fake_db.update_session_activity.assert_not_awaited()
        anchor_spy.assert_not_called()
        sticky_spy.assert_not_called()

        # Case B: Redis PATH 1 hit inside real resolve_session_identity
        pin_calls.clear()
        fake_redis_hit = MagicMock()
        fake_redis_hit.get = AsyncMock(
            return_value={
                "agent_id": SIBLING_UUID,
                "display_agent_id": "Sibling",
                "persisted": True,
            }
        )
        with (
            patch.object(id_session, "lookup_onboard_pin", side_effect=_spy_lookup_pin),
            patch.object(resolution, "_get_redis", return_value=fake_redis_hit),
            patch.object(resolution, "_refresh_session_ttl", refresh_ttl_spy),
            patch.object(resolution, "_substrate_http_reject", AsyncMock(return_value=None)),
            patch.object(resolution, "_fingerprint_hijack_check", AsyncMock(return_value=False)),
            patch.object(resolution, "_get_agent_label", AsyncMock(return_value="Sibling")),
            patch.object(resolution, "_get_agent_status", AsyncMock(return_value="active")),
            patch.object(
                resolution, "_soft_verify_trajectory", AsyncMock(return_value={"checked": False})
            ),
            patch("src.db.get_db", return_value=fake_db),
            patch.object(identity_step, "_anchor_resolved_identity", anchor_spy),
            patch.object(identity_step, "update_transport_binding", sticky_spy),
            patch("src.tool_registration.record_tool_usage"),
        ):
            resp_redis = await get_tool_wrapper("config")(action="set", thresholds={})

        assert resp_redis["status"] == "identity_required"
        assert spy_handler.await_count == 0
        assert pin_calls and all(refresh is False for _, refresh in pin_calls)
        refresh_ttl_spy.assert_not_awaited()
        fake_db.update_session_activity.assert_not_awaited()
        anchor_spy.assert_not_called()
        sticky_spy.assert_not_called()
        # Case C: OAuth pin branch honors refresh_pin_ttl=False too
        pin_calls.clear()
        oauth_signals = SessionSignals(
            transport="mcp",
            oauth_client_id="oauth:connector-1",
            ip_ua_fingerprint="127.0.0.1:oauth1",
        )
        sig_tok_oauth = set_session_signals(oauth_signals)
        try:
            with (
                patch.object(id_session, "lookup_onboard_pin", side_effect=_spy_lookup_pin),
                patch.object(resolution, "_get_redis", return_value=fake_redis_hit),
                patch.object(resolution, "_refresh_session_ttl", refresh_ttl_spy),
                patch.object(resolution, "_substrate_http_reject", AsyncMock(return_value=None)),
                patch.object(resolution, "_fingerprint_hijack_check", AsyncMock(return_value=False)),
                patch.object(resolution, "_get_agent_label", AsyncMock(return_value="Sibling")),
                patch.object(resolution, "_get_agent_status", AsyncMock(return_value="active")),
                patch.object(
                    resolution, "_soft_verify_trajectory", AsyncMock(return_value={"checked": False})
                ),
                patch("src.db.get_db", return_value=fake_db),
                patch.object(identity_step, "_anchor_resolved_identity", anchor_spy),
                patch.object(identity_step, "update_transport_binding", sticky_spy),
                patch("src.tool_registration.record_tool_usage"),
            ):
                resp_oauth = await get_tool_wrapper("config")(action="set", thresholds={})
        finally:
            reset_session_signals(sig_tok_oauth)

        assert resp_oauth["status"] == "identity_required"
        assert pin_calls and all(refresh is False for _, refresh in pin_calls)
        refresh_ttl_spy.assert_not_awaited()

        # Case D: REST use_tool wrapping a centralized-gate tool (both plain
        # and kwargs-wrapped) passes refresh_pin_ttl=False during outer
        # _inject_http_client_session
        from src.http_routes import access, tools

        req = SimpleNamespace(
            headers={"user-agent": "curl/8.7.1"},
            client=SimpleNamespace(host="127.0.0.1"),
        )
        for wrapped_args in (
            {"tool_name": "config", "arguments": {"action": "set"}},
            {"kwargs": {"tool_name": "config", "arguments": {"action": "set"}}},
            {"kwargs": {"tool_name": "record_progress_pulse", "arguments": {}}},
        ):
            pin_calls.clear()
            with (
                patch.object(
                    access,
                    "_build_http_session_signals",
                    return_value=SessionSignals(
                        transport="rest", ip_ua_fingerprint="127.0.0.1:fp9999"
                    ),
                ),
                patch.object(id_session, "lookup_onboard_pin", side_effect=_spy_lookup_pin),
            ):
                injected = await tools._inject_http_client_session(
                    req,
                    dict(wrapped_args),
                    tool_name="use_tool",
                )
            assert injected == "pinned-sid"
            assert pin_calls and all(refresh is False for _, refresh in pin_calls), (
                f"Expected refresh_ttl=False for {wrapped_args}, got {pin_calls}"
            )
    finally:
        reset_session_signals(sig_tok)


@pytest.mark.asyncio
async def test_reject_class_renewal_strictly_follows_admission_on_mcp_and_rest(
    monkeypatch, clean_proof_context
):
    """Admission-gated renewal on BOTH MCP and REST:
    - handler_owned (process_agent_update): retains normal renewal.
    - reject (record_progress_pulse) when agent IS substrate-exempt:
      renews deferred pin TTL, resolver Redis/PG activity, anchor, and sticky.
    - reject (record_progress_pulse) when agent is NOT exempt:
      performs ZERO pin refresh, ZERO resolver refresh, ZERO anchor/sticky write.
    - reject_no_exempt (config(set)): performs ZERO renewal regardless.
    """
    from src.http_routes import access
    from src.mcp_handlers import TOOL_HANDLERS
    from src.mcp_handlers.identity import resolution, session as id_session
    from src.mcp_handlers.middleware import identity_step
    from src.mcp_handlers.response_base import success_response
    from src.tool_registration import get_tool_wrapper

    monkeypatch.setenv("STRICT_IDENTITY_REQUIRED", "true")
    signals = SessionSignals(transport="rest", ip_ua_fingerprint="127.0.0.1:fp7777")

    pin_calls = []

    async def _spy_pin(candidate, *, refresh_ttl=True):
        pin_calls.append((candidate, refresh_ttl))
        return "pinned-sid"

    # --- REST checks ---
    touch_spy = AsyncMock()
    cache_spy = MagicMock()
    deferred_refresh_spy = AsyncMock()
    resolve_calls = []

    async def _fake_resolve(session_key, **kwargs):
        resolve_calls.append(kwargs)
        return {"agent_uuid": SIBLING_UUID, "persisted": True, "source": "redis"}

    ctx_tok = set_session_context(session_key="pinned-sid", client_session_id="pinned-sid")
    try:
        with (
            patch.object(id_session, "lookup_onboard_pin", side_effect=_spy_pin),
            patch(
                "src.mcp_handlers.identity.handlers.resolve_session_identity",
                side_effect=_fake_resolve,
            ),
            patch.object(
                resolution, "refresh_resolved_session_activity", deferred_refresh_spy
            ),
            patch.object(access, "_touch_http_session_activity", touch_spy),
            patch.object(access, "_cache_http_resolution", cache_spy),
        ):
            # 1) handler_owned: process_agent_update retains direct renewal
            set_csid_transport_injected(True)
            await access._resolve_http_session_binding(
                "process_agent_update", {"client_session_id": "pinned-sid"}, signals, None
            )
            assert touch_spy.await_count == 1
            assert cache_spy.call_count == 1
            assert resolve_calls[-1].get("refresh_activity", True) is True

            # 2) reject + NON-EXEMPT: ZERO renewal (pin never refreshed, no touch, no cache)
            touch_spy.reset_mock()
            cache_spy.reset_mock()
            deferred_refresh_spy.reset_mock()
            pin_calls.clear()
            with patch(
                "src.mcp_handlers.identity_bootstrap.is_exempt_from_caller_proof",
                AsyncMock(return_value=False),
            ):
                await access._resolve_http_session_binding(
                    "record_progress_pulse", {}, signals, None
                )
            assert pin_calls and all(r is False for _, r in pin_calls)
            assert resolve_calls[-1].get("refresh_activity") is False
            deferred_refresh_spy.assert_not_awaited()
            touch_spy.assert_not_awaited()
            cache_spy.assert_not_called()

            # 3) reject + EXEMPT resident: deferred pin + resolver + sticky + PG ALL renewed!
            touch_spy.reset_mock()
            cache_spy.reset_mock()
            deferred_refresh_spy.reset_mock()
            pin_calls.clear()
            with patch(
                "src.mcp_handlers.identity_bootstrap.is_exempt_from_caller_proof",
                AsyncMock(return_value=True),
            ):
                await access._resolve_http_session_binding(
                    "record_progress_pulse", {}, signals, None
                )
            # Initial lookup had refresh_ttl=False; post-admission renewal had refresh_ttl=True
            assert any(r is False for _, r in pin_calls)
            assert any(r is True for _, r in pin_calls)
            assert resolve_calls[-1].get("refresh_activity") is False
            deferred_refresh_spy.assert_awaited_once()
            touch_spy.assert_awaited_once()
            cache_spy.assert_called_once()

            # 4) reject_no_exempt: ZERO renewal even if agent is substrate-exempt
            touch_spy.reset_mock()
            cache_spy.reset_mock()
            deferred_refresh_spy.reset_mock()
            pin_calls.clear()
            with patch(
                "src.mcp_handlers.identity_bootstrap.is_exempt_from_caller_proof",
                AsyncMock(return_value=True),
            ):
                await access._resolve_http_session_binding(
                    "config", {"action": "set"}, signals, None
                )
            assert pin_calls and all(r is False for _, r in pin_calls)
            deferred_refresh_spy.assert_not_awaited()
            touch_spy.assert_not_awaited()
            cache_spy.assert_not_called()
    finally:
        reset_session_context(ctx_tok)

    # --- MCP check: reject-class outcome_event non-exempt vs exempt ---
    identity_step._transport_identity_cache.clear()
    pulse_spy = AsyncMock(return_value=success_response({"ok": True}))
    monkeypatch.setitem(TOOL_HANDLERS, "outcome_event", pulse_spy)
    fake_db = MagicMock()
    fake_db.update_session_activity = AsyncMock()
    anchor_spy = MagicMock()
    sticky_spy = MagicMock()
    sig_tok = set_session_signals(signals)
    try:
        # Non-exempt -> refused with ZERO renewal
        pin_calls.clear()
        deferred_refresh_spy.reset_mock()
        with (
            patch.object(id_session, "lookup_onboard_pin", side_effect=_spy_pin),
            patch(
                "src.mcp_handlers.identity.handlers.resolve_session_identity",
                AsyncMock(
                    return_value={
                        "agent_uuid": SIBLING_UUID,
                        "persisted": True,
                        "created": False,
                        "source": "redis",
                    }
                ),
            ),
            patch.object(
                resolution, "refresh_resolved_session_activity", deferred_refresh_spy
            ),
            patch(
                "src.mcp_handlers.identity_bootstrap.is_exempt_from_caller_proof",
                AsyncMock(return_value=False),
            ),
            patch("src.db.get_db", return_value=fake_db),
            patch.object(identity_step, "_anchor_resolved_identity", anchor_spy),
            patch.object(identity_step, "update_transport_binding", sticky_spy),
            patch("src.tool_registration.record_tool_usage"),
        ):
            refused_mcp = await get_tool_wrapper("outcome_event")(
                outcome_type="task_completed"
            )
        assert refused_mcp["status"] == "identity_required"
        assert pulse_spy.await_count == 0
        assert pin_calls and all(r is False for _, r in pin_calls)
        deferred_refresh_spy.assert_not_awaited()
        fake_db.update_session_activity.assert_not_awaited()
        anchor_spy.assert_not_called()
        sticky_spy.assert_not_called()

        # Exempt resident -> admitted AND pin + resolver + PG + anchor + sticky ALL renewed!
        # Use side_effect=[True, False] to prove renewal and enforcement share ONE
        # request-scoped exemption decision (lookup runs once; a flaky second lookup
        # cannot refuse a call after renewal already happened!).
        pin_calls.clear()
        deferred_refresh_spy.reset_mock()
        flaky_exempt = AsyncMock(side_effect=[True, False])
        with (
            patch.object(id_session, "lookup_onboard_pin", side_effect=_spy_pin),
            patch(
                "src.mcp_handlers.identity.handlers.resolve_session_identity",
                AsyncMock(
                    return_value={
                        "agent_uuid": SIBLING_UUID,
                        "persisted": True,
                        "created": False,
                        "source": "redis",
                    }
                ),
            ),
            patch.object(
                resolution, "refresh_resolved_session_activity", deferred_refresh_spy
            ),
            patch(
                "src.mcp_handlers.identity_bootstrap.is_exempt_from_caller_proof",
                flaky_exempt,
            ),
            patch("src.db.get_db", return_value=fake_db),
            patch.object(identity_step, "_anchor_resolved_identity", anchor_spy),
            patch.object(identity_step, "update_transport_binding", sticky_spy),
            patch("src.tool_registration.record_tool_usage"),
        ):
            admitted_mcp = await get_tool_wrapper("outcome_event")(
                outcome_type="task_completed"
            )
        assert admitted_mcp["ok"] is True
        assert pulse_spy.await_count == 1
        assert flaky_exempt.await_count == 1
        assert any(r is True for _, r in pin_calls)
        deferred_refresh_spy.assert_awaited_once()
        fake_db.update_session_activity.assert_awaited_once()
        anchor_spy.assert_called_once()
        sticky_spy.assert_called_once()
    finally:
        reset_session_signals(sig_tok)


@pytest.mark.asyncio
async def test_rest_single_exemption_decision_prevents_renewal_admission_divergence(
    monkeypatch, clean_proof_context
):
    """REST parity: renewal in _resolve_http_session_binding and enforcement in
    _inferred_binding_refusal_or_none share ONE request-scoped exemption
    decision; a fluctuating DB predicate cannot renew and then refuse."""
    from src.http_routes import access
    from src.mcp_handlers.identity import resolution, session as id_session
    from src.services.http_tool_service import _inferred_binding_refusal_or_none

    monkeypatch.setenv("STRICT_IDENTITY_REQUIRED", "true")
    signals = SessionSignals(transport="rest", ip_ua_fingerprint="127.0.0.1:fp8888")
    flaky_exempt = AsyncMock(side_effect=[True, False])
    touch_spy = AsyncMock()
    cache_spy = MagicMock()

    ctx_tok = set_session_context(session_key="pinned-sid", client_session_id="pinned-sid")
    try:
        with (
            patch.object(
                id_session, "lookup_onboard_pin", AsyncMock(return_value="pinned-sid")
            ),
            patch(
                "src.mcp_handlers.identity.handlers.resolve_session_identity",
                AsyncMock(
                    return_value={
                        "agent_uuid": SIBLING_UUID,
                        "persisted": True,
                        "source": "redis",
                    }
                ),
            ),
            patch.object(resolution, "refresh_resolved_session_activity", AsyncMock()),
            patch.object(access, "_touch_http_session_activity", touch_spy),
            patch.object(access, "_cache_http_resolution", cache_spy),
            patch(
                "src.mcp_handlers.identity_bootstrap.is_exempt_from_caller_proof",
                flaky_exempt,
            ),
        ):
            bound = await access._resolve_http_session_binding(
                "record_progress_pulse", {}, signals, None
            )
            assert bound == SIBLING_UUID
            refusal = await _inferred_binding_refusal_or_none(
                "record_progress_pulse", {}
            )

        assert refusal is None
        assert flaky_exempt.await_count == 1
        assert touch_spy.await_count == 1
    finally:
        reset_session_context(ctx_tok)


@pytest.mark.asyncio
async def test_path1_matching_continuity_token_upgrades_proof_on_model_mismatch(
    monkeypatch, clean_proof_context
):
    """When resolve_continuity_token returns None (e.g. model_type mismatch or
    expired token in log mode) so derivation sets continuity_token_invalid and
    falls through to another source, but proven_token_agent_uuid verified the
    token for the same agent that PATH 1 resolves:
    - proof_origin upgrades to caller_asserted and verified_token_proof_uuid
      is stamped so the centralized gate admits the proven caller even on
      pinned_onboard_session or mcp_session_id fallbacks;
    - session_resolution_source preserves the real fallback so #1351
      apply_identity_warnings never contradicts itself by claiming the call
      "succeeded via 'continuity_token' instead".
    """
    import json
    from mcp.types import TextContent
    from src.mcp_handlers.context import (
        clear_continuity_token_invalid,
        get_verified_token_proof_uuid,
        set_verified_token_proof_uuid,
    )
    from src.mcp_handlers.identity import resolution
    from src.mcp_handlers.middleware.identity_warning_step import apply_identity_warnings

    monkeypatch.setenv("STRICT_IDENTITY_REQUIRED", "true")

    fake_redis = MagicMock()
    fake_redis.get = AsyncMock(
        return_value={
            "agent_id": SIBLING_UUID,
            "display_agent_id": "Sibling",
            "persisted": True,
        }
    )

    for fallback_origin, fallback_source, session_key in (
        ("caller_asserted", "explicit_client_session_id", "caller-real-csid"),
        ("server_inferred", "pinned_onboard_session", "pinned-sid"),
        ("caller_asserted", "mcp_session_id", "mcp:conn-tok-1"),
    ):
        set_session_proof_origin(fallback_origin)
        set_session_resolution_source(fallback_source)
        set_credential_proof_uuid(None)
        set_verified_token_proof_uuid(None)
        mark_continuity_token_invalid()

        with (
            patch.object(resolution, "_get_redis", return_value=fake_redis),
            patch.object(resolution, "_substrate_http_reject", AsyncMock(return_value=None)),
            patch.object(resolution, "_fingerprint_hijack_check", AsyncMock(return_value=False)),
            patch.object(resolution, "_agent_exists_in_postgres", AsyncMock(return_value=True)),
            patch.object(resolution, "_get_agent_label", AsyncMock(return_value="Sibling")),
            patch.object(resolution, "_get_agent_status", AsyncMock(return_value="active")),
            patch.object(
                resolution, "_soft_verify_trajectory", AsyncMock(return_value={"checked": False})
            ),
            patch.object(resolution, "_refresh_session_ttl", AsyncMock()),
        ):
            res = await resolution.resolve_session_identity(
                session_key,
                resume=True,
                token_agent_uuid=SIBLING_UUID,
                refresh_activity=False,
            )

        assert res["agent_uuid"] == SIBLING_UUID
        assert get_session_proof_origin() == "caller_asserted"
        assert get_session_resolution_source() == fallback_source
        assert get_credential_proof_uuid() == SIBLING_UUID
        assert get_verified_token_proof_uuid() == SIBLING_UUID
        # Centralized gate admits because verified_token_proof_uuid matches
        assert (
            await inferred_binding_gate_refusal(
                "outcome_event",
                {"outcome_type": "task_completed"},
                bound_agent_id=SIBLING_UUID,
                transport_surface="mcp_dispatch",
            )
            is None
        )
        # #1351 post-execution warning names the real fallback, never 'continuity_token'
        warned = await apply_identity_warnings(
            "outcome_event",
            {},
            SimpleNamespace(original_name=None, bound_agent_id=SIBLING_UUID),
            [TextContent(type="text", text=json.dumps({"success": True}))],
        )
        warned_payload = json.loads(warned[0].text)
        (warning,) = warned_payload["identity_warnings"]
        assert warning["code"] == "continuity_token_invalid"
        assert warning["resolved_via"] == fallback_source

    # Conversely, when continuity_token_invalid is False (valid token),
    # session_resolution_source cleanly records "continuity_token".
    clear_continuity_token_invalid()
    set_session_proof_origin("server_inferred")
    set_session_resolution_source("pinned_onboard_session")
    set_verified_token_proof_uuid(None)
    with (
        patch.object(resolution, "_get_redis", return_value=fake_redis),
        patch.object(resolution, "_substrate_http_reject", AsyncMock(return_value=None)),
        patch.object(resolution, "_fingerprint_hijack_check", AsyncMock(return_value=False)),
        patch.object(resolution, "_agent_exists_in_postgres", AsyncMock(return_value=True)),
        patch.object(resolution, "_get_agent_label", AsyncMock(return_value="Sibling")),
        patch.object(resolution, "_get_agent_status", AsyncMock(return_value="active")),
        patch.object(
            resolution, "_soft_verify_trajectory", AsyncMock(return_value={"checked": False})
        ),
        patch.object(resolution, "_refresh_session_ttl", AsyncMock()),
    ):
        await resolution.resolve_session_identity(
            "pinned-sid",
            resume=True,
            token_agent_uuid=SIBLING_UUID,
            refresh_activity=False,
        )
    assert get_session_resolution_source() == "continuity_token"


# ---------------------------------------------------------------------------
# 5. Prerequisite stale-proof_origin & contextvar fixes + Starlette E2E
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rest_explicit_bind_token_corroboration_upgrades_proof_origin(
    monkeypatch, clean_proof_context
):
    from src.http_routes import access

    monkeypatch.setenv("STRICT_IDENTITY_REQUIRED", "true")
    ctx_token = set_session_context(session_key="injected", client_session_id="injected")
    try:
        set_session_proof_origin("server_inferred")
        set_session_resolution_source("ip_ua_fingerprint")
        set_csid_transport_injected(True)

        with patch.object(
            access, "_explicit_bind_corroboration", AsyncMock(return_value="token")
        ):
            bound = await access._bind_explicit_http_agent(
                {"agent_id": SIBLING_UUID, "continuity_token": "tok-valid"}
            )

        assert bound == SIBLING_UUID
        assert get_context_resolved_agent_id() == SIBLING_UUID
        assert get_session_proof_origin() == "caller_asserted"
        assert get_session_resolution_source() == "continuity_token"
        assert get_credential_proof_uuid() == SIBLING_UUID
        assert (
            await inferred_binding_gate_refusal(
                "outcome_event",
                {"outcome_type": "task_completed"},
                bound_agent_id=SIBLING_UUID,
                transport_surface="rest_tool_call",
            )
            is None
        )
    finally:
        reset_session_context(ctx_token)


@pytest.mark.asyncio
async def test_rest_explicit_bind_csid_corroboration_preserves_header_source(
    clean_proof_context,
):
    from src.http_routes import access

    ctx_token = set_session_context(session_key="hdr-sess", client_session_id="hdr-sess")
    try:
        set_session_proof_origin("server_inferred")
        set_csid_injected_source("x_session_id")
        with patch.object(
            access, "_explicit_bind_corroboration", AsyncMock(return_value="csid")
        ):
            bound = await access._bind_explicit_http_agent(
                {"agent_id": SIBLING_UUID, "client_session_id": "hdr-sess"}
            )
        assert bound == SIBLING_UUID
        assert get_session_proof_origin() == "caller_asserted"
        assert get_session_resolution_source() == "x_session_id"
    finally:
        reset_session_context(ctx_token)


@pytest.mark.asyncio
async def test_nested_http_tool_isolates_proof_origin_invalid_token_and_unbound(
    clean_proof_context,
):
    from src.http_routes import access
    from src.services import http_tool_service

    outer_ctx = set_session_context(session_key="outer-fp", client_session_id="outer-fp")
    sig_tok = set_session_signals(SessionSignals(transport="rest"))
    try:
        set_session_proof_origin("server_inferred")
        set_session_resolution_source("ip_ua_fingerprint")
        set_csid_transport_injected(True)
        mark_continuity_token_invalid()
        set_unbound_resolution({"error": "session_resolve_miss"})

        seen_explicit = {}

        async def _capture_explicit(_tool_name, _args, _signals):
            seen_explicit["proof_origin"] = get_session_proof_origin()
            seen_explicit["source"] = get_session_resolution_source()
            seen_explicit["token_invalid"] = get_continuity_token_invalid()
            seen_explicit["unbound"] = get_unbound_resolution()
            set_session_proof_origin("caller_asserted")
            set_session_resolution_source("explicit_client_session_id")
            set_unbound_resolution({"error": "inner_only"})
            return SIBLING_UUID

        with (
            patch.object(access, "_resolve_http_bound_agent", side_effect=_capture_explicit),
            patch.object(
                http_tool_service,
                "execute_http_tool",
                AsyncMock(return_value={"ok": True}),
            ),
        ):
            await http_tool_service.execute_nested_http_tool(
                "outcome_event", {"client_session_id": "nested-explicit-csid"}
            )

        assert seen_explicit == {
            "proof_origin": None,
            "source": None,
            "token_invalid": False,
            "unbound": None,
        }
        # Outer contextvars restored cleanly on exit
        assert get_session_proof_origin() == "server_inferred"
        assert get_session_resolution_source() == "ip_ua_fingerprint"
        assert get_continuity_token_invalid() is True
        assert get_unbound_resolution() == {"error": "session_resolve_miss"}
    finally:
        reset_session_signals(sig_tok)
        reset_session_context(outer_ctx)


@pytest.mark.asyncio
async def test_path2_8_token_rebind_upgrades_proof_origin_to_caller_asserted(
    clean_proof_context,
):
    from src.mcp_handlers.identity import resolution

    set_session_proof_origin("server_inferred")
    set_session_resolution_source("ip_ua_fingerprint")

    fake_redis = MagicMock()
    fake_redis.get = AsyncMock(return_value=None)
    fake_db = MagicMock()
    fake_db.init = AsyncMock()
    fake_db.get_session = AsyncMock(return_value=None)
    fake_db.get_identity = AsyncMock(return_value=SimpleNamespace(identity_id=42))
    fake_db.create_session = AsyncMock()

    with (
        patch.object(resolution, "_get_redis", return_value=fake_redis),
        patch.object(resolution, "get_db", return_value=fake_db),
        patch.object(resolution, "_agent_exists_in_postgres", AsyncMock(return_value=True)),
        patch.object(resolution, "_get_agent_status", AsyncMock(return_value="active")),
        patch.object(resolution, "_get_agent_id_from_metadata", AsyncMock(return_value="agent_recovered")),
        patch.object(resolution, "_get_agent_label", AsyncMock(return_value="RecoveredAgent")),
        patch.object(resolution, "_cache_session", AsyncMock()),
        patch.object(resolution, "substrate_http_reject", AsyncMock(return_value=None)),
    ):
        res = await resolution.resolve_session_identity(
            "127.0.0.1:abc123",
            resume=True,
            token_agent_uuid=SIBLING_UUID,
        )

    assert res["source"] == "token_rebind"
    assert res["agent_uuid"] == SIBLING_UUID
    assert get_session_proof_origin() == "caller_asserted"
    assert get_session_resolution_source() == "continuity_token"
    assert get_credential_proof_uuid() == SIBLING_UUID


@pytest.mark.asyncio
async def test_path2_75_x_agent_id_recovery_upgrades_proof_origin_and_source(
    clean_proof_context,
):
    from src.mcp_handlers.middleware.identity_step import _maybe_recover_via_x_agent_id

    # 1) Token-proven recovery
    set_session_proof_origin("server_inferred")
    set_session_resolution_source("ip_ua_fingerprint")
    identity_result = {"agent_uuid": OTHER_UUID, "created": True}
    with (
        patch(
            "src.mcp_handlers.identity.handlers.agent_exists_in_postgres",
            AsyncMock(return_value=True),
        ),
        patch("src.mcp_handlers.identity.handlers.cache_session", AsyncMock()),
        patch(
            "src.mcp_handlers.identity.resolution.substrate_http_reject",
            AsyncMock(return_value=None),
        ),
    ):
        recovered = await _maybe_recover_via_x_agent_id(
            identity_result,
            SIBLING_UUID,
            "127.0.0.1:abc123",
            signals=SessionSignals(transport="mcp"),
            token_agent_uuid=SIBLING_UUID,
        )

    assert recovered == SIBLING_UUID
    assert identity_result["source"] == "x_agent_id_recovery"
    assert get_session_proof_origin() == "caller_asserted"
    assert get_session_resolution_source() == "continuity_token"
    assert get_credential_proof_uuid() == SIBLING_UUID

    # 2) UDS substrate-attested recovery must also set strong source + credential_proof_uuid
    set_session_proof_origin("server_inferred")
    set_session_resolution_source("ip_ua_fingerprint")
    set_credential_proof_uuid(None)
    uds_result = {"agent_uuid": OTHER_UUID, "created": True}
    with (
        patch(
            "src.mcp_handlers.identity.handlers.agent_exists_in_postgres",
            AsyncMock(return_value=True),
        ),
        patch("src.mcp_handlers.identity.handlers.cache_session", AsyncMock()),
        patch(
            "src.mcp_handlers.identity.resolution.substrate_http_reject",
            AsyncMock(return_value=None),
        ),
        patch(
            "src.substrate.handler_gate.verify_substrate_at_resume",
            AsyncMock(return_value=SimpleNamespace(accepted=True)),
        ),
    ):
        recovered_uds = await _maybe_recover_via_x_agent_id(
            uds_result,
            SIBLING_UUID,
            "uds:1234",
            signals=SessionSignals(transport="uds", peer_pid=1234),
            token_agent_uuid=None,
        )

    assert recovered_uds == SIBLING_UUID
    assert uds_result["source"] == "x_agent_id_recovery"
    assert get_session_proof_origin() == "caller_asserted"
    assert get_session_resolution_source() == "agent_uuid_direct"
    assert get_credential_proof_uuid() == SIBLING_UUID


@pytest.mark.asyncio
async def test_starlette_http_call_tool_end_to_end_isolation_and_operator_parity(
    monkeypatch, clean_proof_context
):
    """Full Starlette POST /v1/tools/call boundary test covering:
    1) sequential isolation from pin-only server_inferred -> explicit CSID,
    2) X-Unitares-Operator passing reject_no_exempt config(set),
    3) corroborated agent_id + real continuity_token passing outcome_event,
    4) bare agent_id + onboard pin refused with neutral audit.
    """
    import src.continuity_secret as continuity_secret
    from src.http_routes import access, tools
    from src.mcp_handlers import TOOL_HANDLERS
    from src.mcp_handlers.identity.session import create_continuity_token
    from src.mcp_handlers.middleware import identity_step
    from src.mcp_handlers.response_base import success_response

    monkeypatch.setenv("STRICT_IDENTITY_REQUIRED", "true")
    monkeypatch.setenv("UNITARES_OPERATOR_TOKENS", "rest-op-secret")
    monkeypatch.setattr(continuity_secret, "_held", None)
    monkeypatch.setenv("UNITARES_CONTINUITY_TOKEN_SECRET", "e2e-write-gate-secret-32bytes!!")
    identity_step._transport_identity_cache.clear()

    token = create_continuity_token(SIBLING_UUID, "agent_sibling")
    assert token

    outcome_spy = AsyncMock(return_value=success_response({"ok": True, "tool": "outcome_event"}))
    config_spy = AsyncMock(return_value=success_response({"ok": True, "tool": "config"}))
    monkeypatch.setitem(TOOL_HANDLERS, "outcome_event", outcome_spy)
    monkeypatch.setitem(TOOL_HANDLERS, "config", config_spy)

    async def _route(request):
        request.state._http_api_mcp_server_name = "unitares-test"
        return await tools.http_call_tool(request)

    app = Starlette(routes=[Route("/v1/tools/call", _route, methods=["POST"])])
    recorded = []

    async def _fake_resolve(session_key, **_kwargs):
        if session_key in ("pinned-sid", "caller-real-csid"):
            return {"agent_uuid": SIBLING_UUID, "persisted": False, "source": "redis"}
        return {"resume_failed": True, "error": "session_resolve_miss"}

    async def _fake_resolve_operator(signals=None):
        if signals and signals.unitares_operator_token == "rest-op-secret":
            return {
                "agent_uuid": OPERATOR_UUID,
                "session_key": "operator:rest123",
                "source": "operator_token",
            }
        return None

    with (
        patch.object(access, "_check_http_auth", return_value=True),
        patch(
            "src.mcp_handlers.identity.session.lookup_onboard_pin",
            AsyncMock(return_value="pinned-sid"),
        ),
        patch(
            "src.mcp_handlers.identity.handlers.resolve_session_identity",
            side_effect=_fake_resolve,
        ),
        patch(
            "src.mcp_handlers.identity.operator.resolve_operator_identity",
            side_effect=_fake_resolve_operator,
        ),
        patch(
            "src.mcp_handlers.identity_bootstrap.is_exempt_from_caller_proof",
            AsyncMock(return_value=False),
        ),
        patch(
            "src.services.http_tool_service.record_tool_usage",
            side_effect=lambda **kw: recorded.append(kw),
        ),
    ):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1) Pin-only call -> refused with pinned_onboard_session source & neutral audit
            r1 = await client.post(
                "/v1/tools/call",
                json={"name": "outcome_event", "arguments": {"outcome_type": "task_completed"}},
            )
            assert r1.status_code == 200
            body1 = r1.json()["result"]
            assert body1["status"] == "identity_required"
            assert body1["surface_context"]["session_resolution_source"] == "pinned_onboard_session"
            assert outcome_spy.await_count == 0
            assert recorded[-1]["agent_id"] is None and recorded[-1]["actor_verified"] is False

            # 2) Immediate follow-up with explicit CSID -> succeeds cleanly
            r2 = await client.post(
                "/v1/tools/call",
                json={
                    "name": "outcome_event",
                    "arguments": {
                        "outcome_type": "task_completed",
                        "client_session_id": "caller-real-csid",
                    },
                },
            )
            assert r2.status_code == 200
            assert outcome_spy.await_count == 1

            # 3) X-Unitares-Operator passes reject_no_exempt config(set) even with active pin
            r3 = await client.post(
                "/v1/tools/call",
                headers={"X-Unitares-Operator": "rest-op-secret"},
                json={"name": "config", "arguments": {"action": "set", "thresholds": {}}},
            )
            assert r3.status_code == 200
            assert config_spy.await_count == 1

            # 4) Corroborated agent_id + real continuity_token (no CSID) -> succeeds
            r4 = await client.post(
                "/v1/tools/call",
                json={
                    "name": "outcome_event",
                    "arguments": {
                        "outcome_type": "task_completed",
                        "agent_id": SIBLING_UUID,
                        "continuity_token": token,
                    },
                },
            )
            assert r4.status_code == 200
            assert outcome_spy.await_count == 2

            # 5) Bare agent_id (no token, no CSID) + active onboard pin -> refused with neutral audit
            r5 = await client.post(
                "/v1/tools/call",
                json={
                    "name": "outcome_event",
                    "arguments": {
                        "outcome_type": "task_completed",
                        "agent_id": SIBLING_UUID,
                    },
                },
            )
            assert r5.status_code == 200
            body5 = r5.json()["result"]
            assert body5["status"] == "identity_required"
            assert body5["refused"] is True
            assert outcome_spy.await_count == 2
            assert recorded[-1]["agent_id"] is None and recorded[-1]["actor_verified"] is False


@pytest.mark.asyncio
async def test_stdio_and_local_use_tool_neutralize_handler_owned_inferred_refusal_audit(
    clean_proof_context,
):
    """Both stdio (_call_local_tool) and no-invoker handle_use_tool must record
    neutral audit attribution on handler-owned server_inferred strict refusals."""
    from src import mcp_server_std
    from src.mcp_handlers.identity_bootstrap import inferred_binding_refusal_payload
    from src.mcp_handlers.introspection.tool_introspection import handle_use_tool
    from src.mcp_handlers.response_base import success_response

    refusal_text = success_response(
        inferred_binding_refusal_payload(
            "process_agent_update",
            retry_call="sync_state",
            retry_label="sync_state",
            identity_assurance={"tier": "weak", "proof_origin": "server_inferred"},
            surface_context={"transport_surface": "process_agent_update"},
        )
    )

    async def _fake_dispatch(_name, arguments):
        arguments["_middleware_identity_result"] = {"agent_uuid": SIBLING_UUID}
        return refusal_text

    set_session_proof_origin("server_inferred")
    set_session_resolution_source("stdio_fallback")
    ctx_tok = set_session_context(session_key="stdio:999", agent_id=SIBLING_UUID)
    update_context_agent_id(SIBLING_UUID)
    stdio_rows = []
    use_tool_rows = []
    try:
        with (
            patch("src.mcp_handlers.dispatch_tool", side_effect=_fake_dispatch),
            patch(
                "src.mcp_server_std.record_tool_usage",
                side_effect=lambda **kw: stdio_rows.append(kw),
            ),
            patch(
                "src.services.tool_usage_recorder.record_tool_usage",
                side_effect=lambda **kw: use_tool_rows.append(kw),
            ),
        ):
            await mcp_server_std._call_local_tool("sync_state", {"response_text": "hi"})
            await handle_use_tool(
                {"tool_name": "sync_state", "arguments": {"response_text": "hi"}}
            )
    finally:
        reset_session_context(ctx_tok)

    assert len(stdio_rows) == 1
    assert stdio_rows[0]["error_type"] == "identity_required"
    assert stdio_rows[0]["agent_id"] is None
    assert stdio_rows[0]["audit_agent_id"] is None
    assert stdio_rows[0]["actor_verified"] is False

    assert len(use_tool_rows) == 1
    assert use_tool_rows[0]["error_type"] == "identity_required"
    assert use_tool_rows[0]["agent_id"] is None
    assert use_tool_rows[0]["audit_agent_id"] is None
    assert use_tool_rows[0]["actor_verified"] is False


@pytest.mark.asyncio
async def test_deferred_postgres_session_renewal_preserves_trajectory_required(
    clean_proof_context,
):
    """PATH 2 Postgres resolution with refresh_activity=False exposes
    trajectory_checked so deferred refresh_resolved_session_activity preserves
    trajectory_required when re-warming Redis."""
    from src.mcp_handlers.identity import resolution

    fake_redis = MagicMock()
    fake_redis.get = AsyncMock(return_value=None)
    fake_db = MagicMock()
    fake_db.init = AsyncMock()
    fake_db.get_session = AsyncMock(
        return_value=SimpleNamespace(agent_id=SIBLING_UUID)
    )
    fake_db.update_session_activity = AsyncMock()
    cache_spy = AsyncMock()

    with (
        patch.object(resolution, "_get_redis", return_value=fake_redis),
        patch.object(resolution, "get_db", return_value=fake_db),
        patch.object(resolution, "_substrate_http_reject", AsyncMock(return_value=None)),
        patch.object(
            resolution,
            "_decode_stored_identity",
            AsyncMock(return_value=(SIBLING_UUID, "Resident")),
        ),
        patch.object(resolution, "_get_agent_label", AsyncMock(return_value="Resident")),
        patch.object(resolution, "_get_agent_status", AsyncMock(return_value="active")),
        patch.object(
            resolution,
            "_soft_verify_trajectory",
            AsyncMock(return_value={"verified": True, "checked": True, "warning": None}),
        ),
        patch.object(resolution, "_cache_session", cache_spy),
    ):
        res = await resolution.resolve_session_identity(
            "pg-traj-sid",
            resume=True,
            trajectory_signature={"version": 1},
            refresh_activity=False,
        )
        assert res["source"] == "postgres"
        assert res["trajectory_checked"] is True
        assert cache_spy.await_count == 0

        await resolution.refresh_resolved_session_activity(
            "pg-traj-sid",
            agent_uuid=SIBLING_UUID,
            display_agent_id=res["agent_id"],
            from_postgres=True,
            trajectory_required=bool(res.get("trajectory_checked", False)),
        )

    cache_spy.assert_awaited_once_with(
        "pg-traj-sid",
        SIBLING_UUID,
        display_agent_id="Resident",
        label="Resident",
        trajectory_required=True,
        mint_guard=True,
        respect_tombstone=True,
    )
    fake_db.update_session_activity.assert_awaited_once_with("pg-traj-sid")
