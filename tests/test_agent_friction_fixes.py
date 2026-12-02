"""Regression tests for agent-side UX and refusal ergonomics fixes."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.mcp_compat import FastMCP
from src.mcp_handlers.consolidated import _observe_operator_refusal
from src.mcp_handlers.introspection.tool_catalog import (
    COMMON_PATTERNS,
    getting_started_path,
)
from src.tool_registration import _register_common_aliases


def test_store_finding_fastmcp_arg_model_preserves_supersedes():
    """FastMCP argument validation must keep `supersedes` on direct store_finding calls."""
    server = FastMCP(name="store-finding-supersedes")
    _register_common_aliases(server)
    tool = server._tool_manager.get_tool("store_finding")
    assert tool is not None
    assert "supersedes" in tool.parameters["properties"]

    validated = tool.fn_metadata.arg_model.model_validate({
        "summary": "Root cause: clock skew",
        "supersedes": "2026-11-28T00:00:00+00:00",
    })
    dumped = validated.model_dump_one_level()
    assert dumped["supersedes"] == "2026-11-28T00:00:00+00:00"


@pytest.mark.asyncio
async def test_path_c_strict_identity_refusal_prescribes_force_new():
    """Path C refusal must suggest start_session(force_new=true), not bare start_session()."""
    from src.mcp_handlers.updates.phases import execute_locked_update

    ctx = SimpleNamespace(
        mcp_server=MagicMock(),
        is_new_agent=True,
        agent_id="deadbeef-0000-0000-0000-000000000000",
        arguments={},
    )
    with patch(
        "src.mcp_handlers.identity_bootstrap.is_strict_identity_required",
        return_value=True,
    ):
        resp = await execute_locked_update(ctx)
    assert resp is not None
    payload = json.loads(resp[0].text)
    assert payload["refused"] is True
    assert "start_session(force_new=true)" in payload["hint"]
    assert "Call start_session() first" not in payload["hint"]


def test_observe_operator_refusal_offers_existing_session_and_advertised_calls():
    """_observe_operator_refusal must lead with client_session_id retry and valid progressive calls."""
    resp = _observe_operator_refusal("agent", {})
    payload = json.loads(resp[0].text)
    assert payload["refused"] is True
    assert "client_session_id" in payload["next_step"]
    options = payload["safe_options"]
    assert options[0]["action"] == "retry_with_client_session_id"
    assert "use_tool(tool_name='observe'" in options[0]["call"]
    calls = [opt["call"] for opt in options]
    assert not any(call.startswith("onboard(") for call in calls)
    assert not any(call.startswith("observe(") for call in calls)
    assert "start_session(force_new=true)" in calls


def test_tool_catalog_patterns_avoid_synthetic_confidence_and_bare_unbound_reads():
    """Basic examples must not teach synthetic confidence or bare unbound reads."""
    assert "confidence=" not in COMMON_PATTERNS["sync_state"]["basic"]
    assert "client_session_id" in COMMON_PATTERNS["sync_state"]["basic"]
    assert "client_session_id" in COMMON_PATTERNS["check_working_state"]["basic"]
    assert "supersedes" in COMMON_PATTERNS["store_finding"]["supersede"]

    steps = {s["tool"]: s for s in getting_started_path()}
    assert "client_session_id" in steps["sync_state"]["call"]
    assert "client_session_id" in steps["check_working_state"]["call"]
