"""N2: schema validation must never turn an explicit UUID into a mint request."""
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.mcp_handlers.identity import handlers
from src.mcp_handlers.identity.session import create_continuity_token
from src.mcp_handlers.middleware import DispatchContext, resolve_identity, validate_params

pytestmark = pytest.mark.asyncio
UUID = "11111111-2222-4333-8444-555555555555"


@pytest.fixture(autouse=True)
def isolated_identity(monkeypatch):
    monkeypatch.setenv("UNITARES_IDENTITY_STRICT", "strict")
    monkeypatch.setenv("UNITARES_CONTINUITY_TOKEN_SECRET", "n2-test")
    server = MagicMock(monitors={UUID: object()}, agent_metadata={})
    with patch("src.mcp_handlers.shared.get_mcp_server", return_value=server), \
         patch.object(handlers, "derive_session_key", AsyncMock(return_value="n2-session")), \
         patch.object(handlers, "_emit_identity_hijack_event", AsyncMock()):
        yield server


async def direct(**kwargs):
    _, args, _ = await validate_params("identity", {"agent_uuid": UUID, **kwargs}, DispatchContext())
    with patch.object(handlers, "_try_resume_by_session_key", AsyncMock()) as fallback:
        response = await handlers.handle_identity_adapter(args)
    fallback.assert_not_awaited()
    return json.loads(response[0].text)


async def test_bare_uuid_refused_after_validation():
    data = await direct()
    assert data["success"] is False
    assert data["recovery"]["reason"] == "bare_uuid_resume_denied"
    assert "force_new=true" in data["error"]


@pytest.mark.parametrize("options", [{}, {"resume": False}])
async def test_matching_token_rebinds_uuid(options):
    data = await direct(continuity_token=create_continuity_token(UUID, "n2-session"), **options)
    assert data["uuid"] == UUID
    assert data["resumed_by_uuid"] is True


@pytest.mark.parametrize("status", [None, "archived"])
async def test_unavailable_uuid_does_not_mint(isolated_identity, status):
    isolated_identity.monitors.clear()
    with patch.object(handlers, "_agent_exists_in_postgres", AsyncMock(return_value=status is not None)), \
         patch.object(handlers, "_get_agent_status", AsyncMock(return_value=status)):
        data = await direct(continuity_token=create_continuity_token(UUID, "n2-session"))
    assert data["success"] is False
    assert data["recovery"]["reason"] == "uuid_not_found"
    assert data["recovery"].get("status") == status


async def test_log_mode_warns_and_resumes(monkeypatch, caplog):
    monkeypatch.setenv("UNITARES_IDENTITY_STRICT", "log")
    data = await direct()
    assert data["uuid"] == UUID
    assert data["resumed_by_uuid"] is True
    assert "Would reject PATH 0" in caplog.text


@pytest.mark.parametrize("options", [
    {"force_new": True},
    {"force_new": "true", "resume": True},
    {"force_new": " on ", "resume": False},
])
async def test_force_new_skips_uuid(options):
    args = {"agent_uuid": UUID, **options}
    _, args, ctx = await resolve_identity("identity", args, DispatchContext())
    assert not getattr(ctx, "strict_reject", False)
    assert ctx.bound_agent_id is None
    _, args, _ = await validate_params("identity", args, ctx)
    fresh = "22222222-3333-4444-8555-666666666666"
    created = {"agent_uuid": fresh, "created": True, "persisted": True}
    with patch.object(handlers, "handle_identity_v2", AsyncMock(return_value=created)) as mint, \
         patch.object(handlers, "_perform_session_bind", AsyncMock()) as bind, \
         patch.object(handlers, "get_db", return_value=AsyncMock()):
        result = await handlers.handle_identity_adapter(args)
    assert json.loads(result[0].text)["uuid"] == fresh
    assert bind.await_args.kwargs["agent_uuid"] == fresh
    mint.assert_awaited_once()
    assert mint.await_args.args[0]["force_new"] is True


@pytest.mark.parametrize("status", ["bare", "active", "archived", None])
async def test_dispatch_only_remembers_an_accepted_uuid(isolated_identity, status):
    from src.mcp_handlers.context import SessionSignals
    from src.mcp_handlers.middleware import identity_step
    from src.services.tool_dispatch_service import run_tool_dispatch_pipeline

    signals = SessionSignals(transport="rest", ip_ua_fingerprint="127.0.0.1:n2")
    args = {"agent_uuid": UUID}
    if status != "bare":
        args["continuity_token"] = create_continuity_token(UUID, "n2-session")
    if status is None:
        isolated_identity.monitors.clear()
    # An archived row can still have an in-process monitor.
    with patch("src.mcp_handlers.context.get_session_signals", return_value=signals), \
         patch.object(handlers, "get_broadcaster", return_value=None), \
         patch.object(handlers, "_get_agent_status", AsyncMock(return_value=status)), \
         patch.object(handlers, "_agent_exists_in_postgres", AsyncMock(return_value=False)), \
         patch.object(handlers, "handle_identity_v2", AsyncMock()) as mint, \
         patch.object(identity_step, "update_transport_binding") as remember, \
         patch("src.mcp_handlers.TOOL_HANDLERS", {"identity": handlers.handle_identity_adapter}):
        result = await run_tool_dispatch_pipeline(
            name="identity", arguments=args,
            pre_steps=[resolve_identity, validate_params], post_steps=[],
        )
    data = json.loads(result[0].text)
    mint.assert_not_awaited()
    if status == "active":
        assert data["uuid"] == UUID
        assert data["resumed_by_uuid"] is True
        remember.assert_called_once()
        assert remember.call_args.args[1] == UUID
    else:
        reason = "bare_uuid_resume_denied" if status == "bare" else "uuid_not_found"
        assert data["recovery"]["reason"] == reason
        remember.assert_not_called()
