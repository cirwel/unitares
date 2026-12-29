"""REST pre_onboard reads resolve when the caller transmitted proof.

The MCP middleware short-circuits a pre_onboard read only when the call
carries no proof (#945 section 1). The REST prebind short-circuited every
pre_onboard read without a continuity token, so an agent passing its own
client_session_id could write its state over REST but read back 'unbound'
from check_working_state / get_governance_metrics. Found dogfooding
2026-09-24.

A server-inferred derivation (fingerprint, pin, transport-injected session
id) must still stay unbound: a read never mints and never shows a sibling.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from tests.no_live_redis import no_live_redis  # noqa: F401

from src.http_api import _resolve_http_bound_agent

AGENT_UUID = "e88b050b-73c5-58c5-9e93-0d6afda38186"
SESSION_KEY = "agent-e88b050b-625"


def _no_consult():
    return SimpleNamespace(binding=None, cacheable=False, transport_key=None)


def _derive_with(proof_origin: str):
    async def _derive(signals, arguments, *args, **kwargs):
        from src.mcp_handlers.context import set_session_proof_origin

        set_session_proof_origin(proof_origin)
        return SESSION_KEY

    return _derive


def _patches(proof_origin: str, resolve):
    db = MagicMock()
    db.update_session_activity = AsyncMock(return_value=True)
    return [
        patch(
            "src.mcp_handlers.identity.operator.resolve_operator_identity",
            AsyncMock(return_value=None),
        ),
        patch(
            "src.mcp_handlers.middleware.identity_step.consult_sticky_binding",
            AsyncMock(return_value=_no_consult()),
        ),
        patch(
            "src.mcp_handlers.identity.handlers.derive_session_key",
            _derive_with(proof_origin),
        ),
        patch("src.mcp_handlers.identity.handlers.resolve_session_identity", resolve),
        patch("src.db.get_db", MagicMock(return_value=db)),
    ]


async def _bind(tool_name: str, proof_origin: str, arguments=None):
    resolve = AsyncMock(
        return_value={"agent_uuid": AGENT_UUID, "created": False, "source": "session_binding"}
    )
    args = dict(arguments or {"client_session_id": SESSION_KEY})
    for p in _patches(proof_origin, resolve):
        p.start()
    try:
        bound = await _resolve_http_bound_agent(tool_name, args, None)
    finally:
        patch.stopall()
    _bind.last_arguments = args
    return bound, resolve


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["check_working_state", "get_governance_metrics"])
async def test_caller_asserted_read_resolves_its_own_identity(tool_name):
    bound, resolve = await _bind(tool_name, "caller_asserted")

    assert bound == AGENT_UUID
    assert resolve.await_count == 1
    # Read-only resolution: never persists or mints.
    assert resolve.await_args.kwargs["persist"] is False
    assert resolve.await_args.kwargs["resume"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["check_working_state", "get_governance_metrics"])
async def test_server_inferred_read_stays_unbound(tool_name):
    bound, resolve = await _bind(tool_name, "server_inferred")

    assert bound is None
    assert resolve.await_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool_name, arguments",
    [
        ("search_knowledge_graph", {"client_session_id": SESSION_KEY, "query": "backup"}),
        ("knowledge", {"client_session_id": SESSION_KEY, "action": "search", "query": "backup"}),
        ("check_working_state", {"client_session_id": SESSION_KEY}),
    ],
)
async def test_proof_read_stamps_no_target_and_leaves_no_cache(tool_name, arguments):
    """The caller is known from context; the arguments are left as sent, so a
    knowledge search is not narrowed to the caller's own findings."""
    cache = MagicMock()
    with patch("src.http_routes.access._cache_http_resolution", cache), \
         patch("src.http_routes.access._touch_http_session_activity", AsyncMock()) as touch:
        bound, _resolve = await _bind(tool_name, "caller_asserted", arguments)

    assert bound == AGENT_UUID
    assert "agent_id" not in _bind.last_arguments
    cache.assert_not_called()
    touch.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("wrapped", [{"action": "server_info"}, '{"action":"server_info"}'])
async def test_wrapped_admin_read_skips_sticky_and_inferred_resolution(monkeypatch, wrapped):
    from src.http_routes import access

    consult = AsyncMock()
    monkeypatch.setattr(access, "_consult_http_sticky_binding", consult)
    bound, resolve = await _bind("admin", "server_inferred", {"client_session_id": "", "kwargs": wrapped})
    assert bound is None
    consult.assert_not_awaited()
    resolve.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_live_redis")
@pytest.mark.parametrize("wrapped", [
    {"action": "server_info"},
    {"kwargs": {"action": "server_info"}},
    {"kwargs": '{"action":"server_info"}'},
    '{"kwargs":{"action":"server_info"}}',
    '{"kwargs":"{\\"action\\":\\"server_info\\"}"}',
])
@pytest.mark.parametrize("session", ["", None])
async def test_wrapped_admin_returns_only_public_fields_with_sticky_session(monkeypatch, wrapped, session):
    from tests.helpers import read_transport as rt

    sticky = {f"sticky:{rt.REST_FINGERPRINT}": rt.sticky_binding()}
    with patch("src.mcp_handlers.admin.handlers.build_server_info_payload",
               return_value={"version": "1", "current_pid": 123}):
        result, _, resolve = await rt.rest_call(
            monkeypatch, "admin", {"client_session_id": session, "kwargs": wrapped},
            sticky=sticky, strict=True,
        )
    resolve.assert_not_awaited()
    assert result["version"] == "1"
    assert "current_pid" not in result
