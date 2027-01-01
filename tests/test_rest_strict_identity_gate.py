"""#425 REST strict-identity gate — transport parity for the typed refusal.

Stage-1 burn-in (2026-06-11): under STRICT_IDENTITY_REQUIRED the MCP
dispatch middleware returned the designed typed refusal while the REST
surface (/v1/tools/call) skipped identity_step entirely — unbound reads
succeeded, unbound writes failed with an off-contract SESSION_ERROR.
The gate in http_tool_service.execute_http_tool mirrors the middleware
decision and shares its payload (identity_bootstrap.
strict_identity_refusal_payload) so the transports cannot drift.

Inert by default: the flag is off in every deployment until the #425
rollout advances.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.mcp_handlers.identity_bootstrap import strict_identity_refusal_payload
from src.services.http_tool_service import (
    _strict_identity_refusal_or_none,
    execute_http_tool,
)


@pytest.fixture
def strict_on(monkeypatch):
    monkeypatch.setenv("STRICT_IDENTITY_REQUIRED", "true")


@pytest.fixture
def strict_off(monkeypatch):
    # Strict identity is the default, so off must be stated.
    monkeypatch.setenv("STRICT_IDENTITY_REQUIRED", "false")


@pytest.fixture
def unbound_context():
    with patch(
        "src.mcp_handlers.context.get_context_resolved_agent_id", return_value=None
    ):
        yield


# ---------------------------------------------------------------------------
# Payload (single source for both transports)
# ---------------------------------------------------------------------------


def test_refusal_payload_carries_the_425_contract_shape():
    p = strict_identity_refusal_payload("knowledge")
    assert p["status"] == "identity_required"
    assert p["tool"] == "knowledge"
    assert p["rollout_flag"] == "STRICT_IDENTITY_REQUIRED"
    for key in ("hint", "ontology_ref", "tool_class", "next_step", "safe_options", "do_not"):
        assert p[key]
    # Pinned to the public ontology doc: this payload reaches external
    # operators (REST/CLI), so the ref must never regress to an internal
    # agent-contract file like CLAUDE.md (dogfood finding e113cfb5cb53f553).
    assert p["ontology_ref"] == "docs/ontology/identity.md#operational-contract"
    assert any("force_new=true" in option["call"] for option in p["safe_options"])
    assert any("bare identity" in warning for warning in p["do_not"])


def test_refusal_payload_accepts_surface_context():
    p = strict_identity_refusal_payload(
        "knowledge",
        surface_context={
            "transport_surface": "rest_tool_call",
            "lifecycle_automation": "not_confirmed",
        },
    )
    assert p["surface_context"] == {
        "transport_surface": "rest_tool_call",
        "lifecycle_automation": "not_confirmed",
    }


# ---------------------------------------------------------------------------
# Gate decision logic
# ---------------------------------------------------------------------------


def test_gate_inert_when_flag_off(strict_off, unbound_context):
    assert _strict_identity_refusal_or_none("knowledge", {}) is None


def test_gate_exempts_pre_onboard_tools(strict_on, unbound_context):
    # get_governance_metrics serves its own unbound shape (read purity);
    # onboard/identity ARE the identity-establishing tools.
    for tool in ("get_governance_metrics", "start_session", "identity", "health_check"):
        assert _strict_identity_refusal_or_none(tool, {}) is None


def test_gate_refuses_unbound_required_tool(strict_on, unbound_context):
    refusal = _strict_identity_refusal_or_none("knowledge", {"action": "store"})
    assert refusal is not None
    assert refusal["status"] == "identity_required"
    assert refusal["surface_context"]["transport_surface"] == "rest_tool_call"
    assert refusal["surface_context"]["lifecycle_automation"] == "not_confirmed"


def test_gate_fail_closed_for_unknown_tools(strict_on, unbound_context):
    """get_tool_identity_requirement defaults unknown names to 'required'
    — an unregistered/aliased name refuses rather than slipping through."""
    refusal = _strict_identity_refusal_or_none("no_such_tool_xyz", {})
    assert refusal is not None
    assert refusal["status"] == "identity_required"


def test_gate_passes_explicit_agent_id(strict_on, unbound_context):
    """An explicit NON-UUID agent_id is a cross-agent/legacy-name reference —
    require_agent_id and downstream ownership checks own it."""
    assert _strict_identity_refusal_or_none(
        "knowledge", {"agent_id": "some-agent"}
    ) is None


def test_gate_refuses_unbound_uuid_shaped_agent_id(strict_on, unbound_context):
    """A UUID-shaped agent_id with no context binding must now refuse.

    Before 2026-08-24, `_bind_explicit_http_agent` bound EVERY UUID-shaped
    claim unconditionally, so this branch was unreachable for that shape —
    `get_context_resolved_agent_id()` above would already have returned
    non-None. Since that path can now refuse an uncorroborated claim
    (explicit-bind corroboration gate), a UUID-shaped agent_id reaching here
    unbound means exactly what the function's own docstring always said an
    unbound credential means: treated as what it is, refused. Exempting it
    via bare presence would silently undo the refusal one layer up — the
    finding a code-reviewer pass caught in this same PR.
    """
    refusal = _strict_identity_refusal_or_none(
        "knowledge", {"agent_id": "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee", "action": "store"}
    )
    assert refusal is not None
    assert refusal["status"] == "identity_required"


@pytest.mark.parametrize(
    "args",
    [
        # The transport-injected synthetic — http_call_tool stamps this
        # shape into EVERY request before the gate runs. Council live
        # battery (PR #610): a presence-based bypass passed all real
        # traffic; the gate must key on the RESOLVED binding instead.
        {"client_session_id": "http:127.0.0.1:abc123def456"},
        # A garbage caller-supplied credential that resolved to nothing.
        {"client_session_id": "x"},
        # An unresolved continuity token — a VALID token would have
        # produced a context binding via _resolve_http_bound_agent
        # (PATH 2.8) before the gate runs.
        {"continuity_token": "v1.garbage"},
    ],
)
def test_gate_refuses_unresolved_credentials(strict_on, unbound_context, args):
    """Credential presence is NOT identity: a credential that resolved
    has a context binding by gate time; one that didn't is unbound."""
    refusal = _strict_identity_refusal_or_none("knowledge", {**args, "action": "store"})
    assert refusal is not None
    assert refusal["status"] == "identity_required"


def test_gate_passes_context_bound_callers(strict_on):
    """The resolved binding is THE pass condition — valid session ids,
    valid tokens, and explicit UUIDs all land here via
    _resolve_http_bound_agent before the gate runs."""
    with patch(
        "src.mcp_handlers.context.get_context_resolved_agent_id",
        return_value="bound-agent",
    ):
        assert _strict_identity_refusal_or_none(
            "knowledge", {"action": "store", "client_session_id": "agent-bound-123"}
        ) is None


# ---------------------------------------------------------------------------
# execute_http_tool integration
# ---------------------------------------------------------------------------


def test_refusal_payload_overrides_for_path_b_and_c():
    """Path B (bare onboard) and Path C (unregistered check-in) consume
    the same helper with overrides — drift in ontology_ref/tool_class
    across emission points was a council finding."""
    path_b = strict_identity_refusal_payload(
        "onboard", status="lineage_declaration_required", hint="custom"
    )
    assert path_b["status"] == "lineage_declaration_required"
    assert path_b["hint"] == "custom"
    assert path_b["ontology_ref"]  # no longer the empty string
    assert path_b["tool_class"] == "required"
    path_c = strict_identity_refusal_payload("process_agent_update", hint="h")
    assert path_c["status"] == "identity_required"
    assert path_c["ontology_ref"]


@pytest.mark.asyncio
async def test_execute_refuses_with_transport_injected_session(strict_on, unbound_context):
    """THE council-refuted case, now pinned: http_call_tool injects a
    synthetic client_session_id into every REST request before
    execute_http_tool runs. The gate must still refuse when that
    synthetic credential resolved to no binding."""
    fallback = AsyncMock()
    with patch(
        "src.services.http_tool_service.execute_http_dispatch_fallback", fallback
    ), patch("src.services.http_tool_service.record_tool_usage"):
        result = await execute_http_tool(
            "knowledge",
            {
                # 'store' (a WRITE) — knowledge.search became action-level
                # pre_onboard in the action-classification PR and now
                # legitimately passes; the transport-injection pin lives on
                # the identity-gated action class.
                "action": "store",
                "summary": "x",
                "client_session_id": "http:127.0.0.1:9aaaaac6dead",
            },
        )

    assert result["status"] == "identity_required"
    assert result["next_step"]
    assert result["surface_context"]["transport_surface"] == "rest_tool_call"
    assert result["surface_context"]["lifecycle_automation"] == "not_confirmed"
    fallback.assert_not_awaited()


@pytest.mark.asyncio
async def test_execute_refuses_before_fallback(strict_on, unbound_context):
    fallback = AsyncMock()
    with patch(
        "src.services.http_tool_service.execute_http_dispatch_fallback", fallback
    ), patch("src.services.http_tool_service.record_tool_usage"):
        result = await execute_http_tool("knowledge", {"action": "store", "summary": "x"})

    assert result["status"] == "identity_required"
    assert result["rollout_flag"] == "STRICT_IDENTITY_REQUIRED"
    fallback.assert_not_awaited()


@pytest.mark.asyncio
async def test_execute_refuses_unbound_legacy_identity_before_consult_inference(
    strict_on,
    unbound_context,
):
    """A legacy-looking name is not proof for inference attribution."""
    from src.mcp_handlers.support import consultation as co

    standard = AsyncMock()
    thorough = AsyncMock()
    with patch.object(co, "run_model_inference", standard), patch.object(
        co,
        "run_delegated_inference",
        thorough,
    ), patch("src.services.http_tool_service.record_tool_usage"):
        result = await execute_http_tool(
            "consult",
            {
                "brief": "Review this proposal",
                "agent_id": "caller-controlled-legacy-name",
            },
        )

    # The REST gate refuses before fallback dispatch, so the result is the
    # transport-native typed identity payload rather than MCP TextContent.
    assert result["status"] == "identity_required"
    assert result["tool"] == "consult"
    assert "caller-controlled-legacy-name" not in json.dumps(result)
    standard.assert_not_awaited()
    thorough.assert_not_awaited()


@pytest.mark.asyncio
async def test_execute_refuses_before_beam_routing(strict_on, unbound_context):
    """The gate sits ahead of Wave-3a routing: a BEAM-routed handler never
    runs the Python identity middleware, so refusal must come first."""
    proxy = AsyncMock()
    with patch(
        "src.services.http_tool_service.wave3a_get_route",
        return_value="http://127.0.0.1:8770/fake",
    ), patch(
        "src.services.http_tool_service.proxy_to_beam", proxy
    ), patch("src.services.http_tool_service.record_tool_usage"):
        result = await execute_http_tool("knowledge", {"action": "store"})

    assert result["status"] == "identity_required"
    proxy.assert_not_awaited()


@pytest.mark.legacy_identity_defaults
@pytest.mark.asyncio
async def test_execute_flag_off_falls_through(strict_off, unbound_context):
    fallback = AsyncMock(return_value={"ok": True})
    with patch(
        "src.services.http_tool_service.execute_http_dispatch_fallback", fallback
    ), patch(
        "src.services.http_tool_service.wave3a_get_route", return_value=None
    ), patch("src.services.http_tool_service.record_tool_usage"):
        result = await execute_http_tool("knowledge", {"action": "store", "summary": "x"})

    assert result == {"ok": True}
    fallback.assert_awaited_once()


@pytest.mark.asyncio
async def test_refusal_audit_row_is_failure_not_success(strict_on, unbound_context):
    """A typed refusal must land in audit.tool_usage as a FAILURE with
    error_type='identity_required'. Recording success=True made every
    strict-gate refusal indistinguishable from a succeeding anonymous
    call — poisoning the burn-in question 'did any unbound write get
    through?' (found day 1 of the 2026-06-12 stage 2-4 burn-in; #543
    audit-honesty class)."""
    recorder = MagicMock()
    fallback = AsyncMock()
    with patch(
        "src.services.http_tool_service.execute_http_dispatch_fallback", fallback
    ), patch("src.services.http_tool_service.record_tool_usage", recorder):
        result = await execute_http_tool(
            "knowledge",
            {"action": "store", "summary": "x"},
        )

    assert result["status"] == "identity_required"
    recorder.assert_called_once()
    kwargs = recorder.call_args.kwargs
    assert kwargs["success"] is False
    assert kwargs["error_type"] == "identity_required"
    assert kwargs["agent_id"] is None
