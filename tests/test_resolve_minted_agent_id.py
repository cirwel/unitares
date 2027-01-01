"""Tests for resolve_minted_agent_id — audit attribution of identity-minting tools.

Onboard's audit.tool_usage rows carried agent_id=NULL because the UUID does
not exist until the handler returns (found 2026-06-12: onboard→first-checkin
conversion was unmeasurable from audit alone). The resolver back-fills the
audit attribution from the response payload for the minting tools only.
"""

import json

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.tool_usage_recorder import resolve_minted_agent_id


class _Text:
    def __init__(self, payload: dict):
        self.text = json.dumps(payload)


MINTED = "660ba42a-baca-501c-ab2a-110f348bab92"


def test_onboard_null_agent_falls_back_to_top_level_uuid():
    result = [_Text({"success": True, "uuid": MINTED})]
    assert resolve_minted_agent_id("start_session", None, result) == MINTED


def test_alias_envelope_falls_back_to_raw_governance_uuid():
    result = [_Text({"success": True, "raw_governance": {"uuid": MINTED}})]
    assert resolve_minted_agent_id("start_session", None, result) == MINTED


def test_agent_signature_uuid_is_last_resort():
    result = [_Text({"success": True, "agent_signature": {"uuid": MINTED}})]
    assert resolve_minted_agent_id("start_session", None, result) == MINTED


def test_request_side_identity_always_wins():
    result = [_Text({"success": True, "uuid": MINTED})]
    assert resolve_minted_agent_id("start_session", "explicit-caller", result) == "explicit-caller"


def test_non_minting_tool_is_never_back_filled():
    result = [_Text({"success": True, "uuid": MINTED, "agent_signature": {"uuid": MINTED}})]
    assert resolve_minted_agent_id("knowledge", None, result) is None


def test_unparseable_result_returns_input_unchanged():
    assert resolve_minted_agent_id("start_session", None, object()) is None
    assert resolve_minted_agent_id("start_session", None, [MagicMock(text="not json")]) is None


def test_payload_without_uuid_returns_none():
    result = [_Text({"success": True, "agent_id": "Structured_Handle_20260612"})]
    assert resolve_minted_agent_id("start_session", None, result) is None


def test_dict_result_is_supported():
    assert resolve_minted_agent_id("start_session", None, {"uuid": MINTED}) == MINTED


def _consume_coro(coro, name=None):
    if hasattr(coro, "close"):
        coro.close()
    return MagicMock()


@pytest.mark.asyncio
async def test_http_onboard_audit_row_carries_minted_uuid():
    """End-to-end through execute_http_tool: the JSONL tracker (same agent_id
    the DB write receives) gets the minted UUID, not None.

    start_session has no direct HTTP handler any more (it goes through
    dispatch so the experience envelope applies), so this exercises the
    production fallback branch with dispatch stubbed at its boundary.
    """
    from src.services import http_tool_service
    from src.services.http_tool_service import execute_http_tool

    mock_tracker = MagicMock()
    assert http_tool_service.get_direct_http_tool_handler("start_session") is None

    async def _dispatch(name, args):
        from mcp.types import TextContent

        return [TextContent(type="text", text='{"success": true, "agent_uuid": "' + MINTED + '"}')]

    with patch.object(http_tool_service, "execute_http_dispatch_fallback", side_effect=_dispatch), \
         patch("src.tool_usage_tracker.get_tool_usage_tracker", return_value=mock_tracker), \
         patch("src.background_tasks.create_tracked_task", side_effect=_consume_coro):
        await execute_http_tool("start_session", {"force_new": True})

    assert mock_tracker.log_tool_call.call_args.kwargs["agent_id"] == MINTED


def test_a_real_routine_start_session_envelope_is_attributed():
    """Built by the real envelope builder, not hand-shaped.

    A plain fresh mint omits raw_governance and carries agent_uuid, not uuid;
    the #1387 fallback must still find the minted identity (2026-09-25 review).
    """
    import json

    from src.mcp_handlers.middleware.envelope_step import build_experience_envelope
    from src.thread_identity import build_fork_context

    payload = {
        "success": True,
        "uuid": MINTED,
        "client_session_id": "agent-s-1",
        "is_new": True,
        "identity_resolution_outcome": "minted_force_new",
        "identity_assurance": {
            "tier": "weak",
            "caller_proven": False,
            "baseline": "fresh_identity",
        },
        # A root node, as handle_onboard_v2 builds it for a first mint.
        "thread_context": build_fork_context(
            thread_id="t-root", position=1, parent_uuid=None,
            spawn_reason="new_session", all_nodes=[], agent_uuid=MINTED,
            minted_fresh=True,
        ),
    }
    envelope = build_experience_envelope("start_session", "start_session", payload, {})
    assert "raw_governance" not in envelope
    result = [_Text(envelope)]
    assert resolve_minted_agent_id("start_session", None, result) == MINTED
    assert json.loads(result[0].text)["agent_uuid"] == MINTED
