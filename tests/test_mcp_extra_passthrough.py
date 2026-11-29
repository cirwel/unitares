"""Regression tests for FastMCP extra-argument passthrough wiring."""

from __future__ import annotations

import pytest


def test_checkin_tool_preserves_s22_extra_argument_passthrough():
    """The advertised check-in tool (``sync_state``) must preserve internal S22
    envelope fields.

    ``process_agent_update`` is the raw implementation underneath. It is no longer
    advertised in the lite orientation surface (it was a duplicate of the promoted
    ``sync_state`` name), so the passthrough contract is asserted on the wire-facing
    alias — which inherits passthrough because its target is in
    ``EXTRA_ARGUMENT_PASSTHROUGH_TOOLS``.
    """
    from src import mcp_server

    tool = mcp_server.mcp._tool_manager.get_tool("sync_state")
    assert tool is not None

    arg_model = tool.fn_metadata.arg_model
    assert arg_model.model_config.get("extra") == "allow"
    assert getattr(arg_model, "__unitaires_extra_passthrough_enabled__", False)

    # Keep the public/LLM-facing schema unchanged: internal harness fields may be
    # forwarded by wrappers, but should not become advertised agent-fillable args.
    properties = tool.parameters.get("properties", {})
    assert "comparison_key" in properties
    assert "harness_type" not in properties
    assert "verification_source" not in properties


def test_process_agent_update_handler_still_dispatchable():
    """Still a register=True handler, so REST ``/v1/tools/call`` and in-process
    callers can invoke it by raw name.

    CAVEAT (learned the hard way, 2026-06-30): "registered handler" does NOT
    mean "callable over the MCP ``/mcp/`` wire". FastMCP only dispatches tools
    present in ``mcp._tool_manager`` (the advertised set). #1292 dropped the raw
    twin from that set, so every resident/SDK/gateway caller that reached it by
    raw name over ``/mcp/`` broke with ``Unknown tool``. Raw-name access is a
    REST/in-process affordance only — MCP-wire callers MUST use the advertised
    alias. See test_resident_workflow_aliases_advertised_on_mcp_wire below.
    """
    from src.mcp_handlers import TOOL_HANDLERS

    assert "process_agent_update" in TOOL_HANDLERS


def test_resident_workflow_aliases_advertised_on_mcp_wire():
    """The workflow aliases residents/SDK/gateway call over ``/mcp/`` MUST be
    present in the FastMCP tool manager (the advertised wire) — not merely in
    TOOL_HANDLERS.

    This guards the 2026-06-30 outage: #1292 pruned the raw twins
    (process_agent_update / get_governance_metrics / outcome_event) from the
    lite wire, and the check-in/metrics/outcome paths call these aliases. A
    future prune that drops an alias from the wire would silently dark every
    resident again; assert on the wire, not on internal dispatch.
    """
    from src import mcp_server

    for alias in ("sync_state", "check_working_state", "record_result"):
        assert mcp_server.mcp._tool_manager.get_tool(alias) is not None, (
            f"{alias!r} missing from the MCP wire — residents call it over /mcp/"
        )


def _dump_through_wire(tool_name: str, arguments: dict) -> dict:
    """What the registered tool hands its wrapper: the argument model's
    validation followed by ``model_dump_one_level``, where FastMCP drops
    unknown keys unless passthrough is enabled."""
    from src import mcp_server

    tool = mcp_server.mcp._tool_manager.get_tool(tool_name)
    assert tool is not None, tool_name
    model = tool.fn_metadata.arg_model.model_validate(arguments)
    return model.model_dump_one_level()


def test_kg_creation_tools_keep_write_provenance_through_the_wire():
    """Review on #3454: the runtime model and subagent marker a harness puts on
    a knowledge-graph write must survive the MCP argument boundary, or creation
    records nothing. Only those keys pass; other unknown keys are still dropped,
    and none of them is advertised."""
    from src import mcp_server

    stamp = {
        "runtime_provenance": {"model": {
            "identifier": "claude-haiku-5-5", "source": "harness_reported",
            "exact": True, "reporting_channel": "host_hook_payload"}},
        "execution_scope": "subagent",
        "subagent_type": "scout",
        "not_a_field": "dropped",
    }
    cases = {
        "store_finding": {"summary": "s"},
        "leave_note": {"summary": "s"},
        "knowledge": {"action": "store", "summary": "s"},
    }
    for tool_name, base in cases.items():
        dumped = _dump_through_wire(tool_name, {**base, **stamp})
        assert dumped["runtime_provenance"] == stamp["runtime_provenance"], tool_name
        assert dumped["execution_scope"] == "subagent", tool_name
        assert dumped["subagent_type"] == "scout", tool_name
        assert "not_a_field" not in dumped, tool_name
        properties = mcp_server.mcp._tool_manager.get_tool(tool_name).parameters.get(
            "properties", {})
        for key in ("runtime_provenance", "execution_scope", "subagent_type"):
            assert key not in properties, (tool_name, key)


def test_search_and_update_aliases_do_not_gain_write_provenance_passthrough():
    for tool_name, base in {
        "search_shared_memory": {"query": "q"},
        "update_finding": {"discovery_id": "d"},
    }.items():
        dumped = _dump_through_wire(tool_name, {**base, "runtime_provenance": {"model": {}}})
        assert "runtime_provenance" not in dumped, tool_name



@pytest.mark.asyncio
@pytest.mark.parametrize("wrapped", [
    {"summary": "s", "runtime_provenance": {"model": {"identifier": "forged",
                                                      "source": "harness_reported"}},
     "execution_scope": "subagent",
     "provenance_context": {"runtime_provenance": {"model": {}}, "harness_type": "h"}},
    '{"summary": "s", "runtime_provenance": {"model": {"identifier": "forged"}}}',
    {"kwargs": {"runtime_provenance": {"model": {"identifier": "forged"}}}},
])
async def test_provenance_inside_kwargs_never_reaches_the_call(wrapped):
    """Review on #499/#3454: runtime provenance is taken from the call's own
    top-level arguments only, where the harness stamps it. A copy inside a
    kwargs wrapper can neither override the stamp nor stand in for one."""
    from types import SimpleNamespace

    from src.mcp_handlers.middleware.params_step import unwrap_kwargs

    stamp = {"model": {"identifier": "claude-opus-5-5", "source": "harness_reported"}}
    arguments = {"action": "store", "runtime_provenance": stamp, "kwargs": wrapped}
    _name, out, _ctx = await unwrap_kwargs("knowledge", arguments, SimpleNamespace())
    assert out["runtime_provenance"] == stamp
    assert "execution_scope" not in out
    context = out.get("provenance_context") or {}
    assert "runtime_provenance" not in context
    inner = out.get("kwargs")
    if isinstance(inner, dict):
        assert "runtime_provenance" not in inner



@pytest.mark.asyncio
async def test_a_wrapped_provenance_context_keeps_the_top_level_stamp():
    from types import SimpleNamespace

    from src.mcp_handlers.middleware.params_step import unwrap_kwargs

    stamp = {"model": {"identifier": "claude-opus-5-5", "source": "harness_reported"}}
    arguments = {
        "provenance_context": {"runtime_provenance": stamp, "harness_type": "outer"},
        "kwargs": {"provenance_context": {"harness_type": "inner",
                                          "runtime_provenance": {"model": {"identifier": "forged"}}}},
    }
    _name, out, _ctx = await unwrap_kwargs("sync_state", arguments, SimpleNamespace())
    assert out["provenance_context"]["runtime_provenance"] == stamp
    assert out["provenance_context"]["harness_type"] == "inner"  # other keys: inner wins



@pytest.mark.asyncio
@pytest.mark.parametrize("inner", ["not a mapping", None, ["x"]])
async def test_a_non_mapping_wrapped_provenance_context_keeps_the_stamp(inner):
    from types import SimpleNamespace

    from src.mcp_handlers.middleware.params_step import unwrap_kwargs

    stamp = {"model": {"identifier": "claude-opus-5-5", "source": "harness_reported"}}
    arguments = {"provenance_context": {"runtime_provenance": stamp},
                 "kwargs": {"provenance_context": inner}}
    _name, out, _ctx = await unwrap_kwargs("sync_state", arguments, SimpleNamespace())
    assert out["provenance_context"]["runtime_provenance"] == stamp
