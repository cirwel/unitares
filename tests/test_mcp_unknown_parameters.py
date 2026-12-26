"""A /mcp/ call names the arguments its tool's schema does not have.

FastMCP builds each tool's argument model from the typed wrapper's signature,
and Pydantic ignores a key the model does not name. So a misspelled or stray
argument (``discovery_ld`` for ``discovery_id``, ``proposed_conditions`` on a
tool that has none) was dropped before dispatch, and the call answered as if it
had never been sent: a success, or a refusal for the parameter the caller
thought it had supplied. Found 2026-11-26 while fixing the dialectic schema
(#3402): "a field you thought you filed can vanish without an error".

The registrars now give every tool without a passthrough of its own an argument
model that still drops those keys but hands their names to the wrapper, which
adds ``unknown_parameters`` to the response. Nothing that reached dispatch
before reaches it now, and nothing more does.
"""

from __future__ import annotations

import asyncio
import inspect
import json
from unittest.mock import AsyncMock, Mock, patch

import pytest

from tests.no_live_redis import no_live_redis  # noqa: F401
from mcp.types import TextContent

from src.mcp_compat import InternalTool as Tool
from src.mcp_handlers.support.wrapper_generator import (
    DROPPED_ARGUMENTS_KEY,
    attach_unknown_parameters,
    create_typed_wrapper,
    enable_extra_argument_passthrough,
    unknown_parameters_notice,
)


def _run(tool, arguments):
    params = inspect.signature(tool.run).parameters
    if "context" in params and params["context"].default is inspect.Parameter.empty:
        return asyncio.run(tool.run(arguments, None))
    return asyncio.run(tool.run(arguments))


def _payload(result) -> dict:
    if isinstance(result, dict):
        return result
    if isinstance(result, (list, tuple)):
        result = result[0]
    return json.loads(result.text)


SCHEMA = {
    "properties": {
        "discovery_id": {"type": "string"},
        "status": {"type": "string"},
    },
    "required": [],
}


def _tool(*, inject_session=False, allowed=frozenset(), reply=None, calls=None):
    calls = calls if calls is not None else []

    def get_handler(name):
        async def handler(**kwargs):
            calls.append(dict(kwargs))
            return dict(reply) if reply is not None else {"success": True}

        return handler

    wrapper = create_typed_wrapper(
        "probe",
        SCHEMA,
        get_handler,
        inject_session=inject_session,
        session_extractor=(lambda ctx: None) if inject_session else None,
    )
    tool = Tool.from_function(wrapper, structured_output=False)
    enable_extra_argument_passthrough(tool, allowed)
    return tool, calls


# ---------------------------------------------------------------------------
# The wrapper
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("inject_session", [False, True])
def test_an_unknown_argument_is_dropped_and_named(inject_session):
    tool, calls = _tool(inject_session=inject_session)
    answered = _payload(_run(tool, {"discovery_ld": "x", "status": "open"}))

    assert calls == [{"status": "open"}]
    notice = answered["unknown_parameters"]
    assert notice["names"] == ["discovery_ld"]
    assert notice["did_you_mean"] == {"discovery_ld": "discovery_id"}
    assert "describe_tool(tool_name='probe')" in notice["note"]


def test_a_call_with_only_declared_arguments_carries_no_notice():
    tool, calls = _tool()
    answered = _payload(_run(tool, {"discovery_id": "x"}))
    assert calls == [{"discovery_id": "x"}]
    assert "unknown_parameters" not in answered


def test_a_refusal_carries_the_notice_too():
    """The misspelling is usually why the call was refused."""
    tool, _ = _tool(reply={"success": False, "error": "discovery_id is required"})
    answered = _payload(_run(tool, {"discovery_ld": "x"}))
    assert answered["success"] is False
    assert answered["unknown_parameters"]["names"] == ["discovery_ld"]


def test_an_allowed_extra_passes_through_and_is_not_named():
    tool, calls = _tool(allowed=frozenset({"runtime_provenance"}))
    answered = _payload(
        _run(tool, {"runtime_provenance": {"h": 1}, "stray": 1, "status": "open"})
    )
    assert calls == [{"runtime_provenance": {"h": 1}, "status": "open"}]
    assert answered["unknown_parameters"]["names"] == ["stray"]


def test_full_passthrough_names_nothing():
    """process_agent_update keeps every extra, so nothing is dropped."""
    tool, calls = _tool(allowed=None)
    answered = _payload(_run(tool, {"harness_type": "r6", "status": "open"}))
    assert calls == [{"harness_type": "r6", "status": "open"}]
    assert "unknown_parameters" not in answered


def test_a_caller_cannot_forge_the_dropped_list():
    """The reserved key is itself an unknown argument and never reaches dispatch."""
    tool, calls = _tool()
    answered = _payload(
        _run(tool, {DROPPED_ARGUMENTS_KEY: ["status"], "status": "open"})
    )
    assert calls == [{"status": "open"}]
    assert answered["unknown_parameters"]["names"] == [DROPPED_ARGUMENTS_KEY]

    forged_inside_kwargs = _payload(
        _run(tool, {"kwargs": {DROPPED_ARGUMENTS_KEY: ["x"], "status": "open"}})
    )
    assert all(DROPPED_ARGUMENTS_KEY not in call for call in calls)
    assert forged_inside_kwargs["unknown_parameters"]["names"] == ["kwargs"]


def test_a_full_passthrough_cannot_be_made_to_name_what_it_read():
    """process_agent_update passes every extra on, but never the reserved key.

    Found in review of #3507: a forged list reached the wrapper through the
    full passthrough and was reported as dropped, naming agent_id, which the
    handler reads.
    """
    tool, calls = _tool(allowed=None)
    answered = _payload(
        _run(tool, {DROPPED_ARGUMENTS_KEY: ["agent_id"], "agent_id": "a", "status": "open"})
    )
    assert calls == [{"agent_id": "a", "status": "open"}]
    assert answered["unknown_parameters"]["names"] == [DROPPED_ARGUMENTS_KEY]


def test_truncation_counts_names_not_other_values():
    notice = unknown_parameters_notice("probe", ["a", 1, {"b": 2}], ["status"])
    assert notice["names"] == ["a"]
    assert "truncated_from" not in notice


def test_the_wrapper_without_the_model_upgrade_behaves_as_before():
    """A tool registered without the upgrade drops silently, exactly as the SDK does."""

    def get_handler(name):
        async def handler(**kwargs):
            return {"success": True, "got": sorted(kwargs)}

        return handler

    wrapper = create_typed_wrapper("probe", SCHEMA, get_handler)
    tool = Tool.from_function(wrapper, structured_output=False)
    answered = _payload(_run(tool, {"discovery_ld": "x", "status": "open"}))
    assert answered == {"success": True, "got": ["status"]}


# ---------------------------------------------------------------------------
# The notice
# ---------------------------------------------------------------------------


def test_the_notice_is_bounded():
    names = [f"stray_{i:03d}_" + "x" * 200 for i in range(50)]
    notice = unknown_parameters_notice("probe", names, ["status"])
    assert len(notice["names"]) == 20
    assert all(len(n) <= 64 for n in notice["names"])
    assert notice["truncated_from"] == 50


def test_no_suggestion_for_a_name_unlike_any_parameter():
    notice = unknown_parameters_notice("probe", ["zebra"], ["discovery_id", "status"])
    assert "did_you_mean" not in notice


def test_attach_renders_a_text_block_with_the_same_serializer():
    block = TextContent(type="text", text='{"success":true,"a":1}')
    attached = attach_unknown_parameters(block, {"names": ["x"], "note": "n"})
    assert isinstance(attached, TextContent)
    assert json.loads(attached.text) == {
        "success": True,
        "a": 1,
        "unknown_parameters": {"names": ["x"], "note": "n"},
    }
    # Compact, as _mcp_wire_result renders it.
    assert "\n" not in attached.text


@pytest.mark.parametrize("text", ["plain text", "[1, 2]", ""])
def test_attach_leaves_a_non_object_result_alone(text):
    block = TextContent(type="text", text=text)
    assert attach_unknown_parameters(block, {"names": ["x"], "note": "n"}) is block


# ---------------------------------------------------------------------------
# The registered /mcp/ surface
# ---------------------------------------------------------------------------


def _registered(name):
    from src import mcp_server

    return mcp_server.mcp._tool_manager.get_tool(name)


# One valid value per required argument, so validation reaches the extras.
_REQUIRED = {
    "knowledge": {"action": "search"},
    "agent": {"action": "list"},
    "update_finding": {"discovery_id": "2026-01-01T00:00:00+00:00"},
}


@pytest.mark.parametrize(
    "name", ["knowledge", "dialectic", "agent", "search_shared_memory", "update_finding"]
)
def test_registered_tools_report_what_they_drop(name):
    model = _registered(name).fn_metadata.arg_model
    dumped = model.model_validate(
        {**_REQUIRED.get(name, {}), "definitely_not_a_parameter": 1}
    ).model_dump_one_level()
    assert dumped[DROPPED_ARGUMENTS_KEY] == ["definitely_not_a_parameter"]
    assert "definitely_not_a_parameter" not in dumped


def test_every_registered_tool_either_passes_extras_or_reports_them():
    """No tool is left silently dropping a name.

    Read off the argument model rather than by calling each one: a tool's
    required arguments differ, and what matters is that its model keeps the
    extras it is given, either to pass them or to name them.
    """
    from src import mcp_server

    silent = sorted(
        name
        for name, tool in mcp_server.mcp._tool_manager._tools.items()
        if tool.fn_metadata.arg_model.model_config.get("extra") != "allow"
    )
    assert silent == []


def test_kg_provenance_still_passes_and_a_typo_is_named_end_to_end():
    """Through the real typed wrapper, tool wrapper and /mcp/ rendering."""
    reply = [TextContent(type="text", text='{"success": false, "error": "discovery_id is required"}')]
    dispatch = AsyncMock(return_value=reply)
    with patch("src.tool_registration.dispatch_tool", dispatch):
        result = _run(
            _registered("knowledge"),
            {
                "action": "update",
                "discovery_ld": "2026-01-01T00:00:00+00:00",
                "runtime_provenance": {"harness": "probe"},
            },
        )

    sent = dispatch.await_args.args[1]
    assert "discovery_ld" not in sent
    assert DROPPED_ARGUMENTS_KEY not in sent
    assert sent["runtime_provenance"] == {"harness": "probe"}

    answered = _payload(result)
    assert answered["success"] is False
    assert answered["unknown_parameters"]["names"] == ["discovery_ld"]
    assert answered["unknown_parameters"]["did_you_mean"] == {"discovery_ld": "discovery_id"}


def test_a_tool_with_no_passthrough_names_a_typo_end_to_end():
    """dialectic gets the plain upgrade (no allowed keys) from the registrar."""
    reply = [TextContent(type="text", text='{"success": true, "sessions": []}')]
    dispatch = AsyncMock(return_value=reply)
    with patch("src.tool_registration.dispatch_tool", dispatch):
        result = _run(_registered("dialectic"), {"action": "list", "sesion_id": "abc"})

    sent = dispatch.await_args.args[1]
    assert "sesion_id" not in sent and DROPPED_ARGUMENTS_KEY not in sent
    notice = _payload(result)["unknown_parameters"]
    assert notice["names"] == ["sesion_id"]
    assert notice["did_you_mean"] == {"sesion_id": "session_id"}


def test_sync_state_cannot_be_made_to_name_what_it_read_end_to_end():
    reply = [TextContent(type="text", text='{"success": true}')]
    dispatch = AsyncMock(return_value=reply)
    with patch("src.tool_registration.dispatch_tool", dispatch):
        result = _run(
            _registered("sync_state"),
            {"response_text": "x", DROPPED_ARGUMENTS_KEY: ["response_text"]},
        )

    assert DROPPED_ARGUMENTS_KEY not in dispatch.await_args.args[1]
    assert _payload(result)["unknown_parameters"]["names"] == [DROPPED_ARGUMENTS_KEY]


def test_sync_state_still_passes_every_extra_end_to_end():
    reply = [TextContent(type="text", text='{"success": true}')]
    dispatch = AsyncMock(return_value=reply)
    with patch("src.tool_registration.dispatch_tool", dispatch):
        result = _run(_registered("sync_state"), {"response_text": "x", "harness_type": "r6"})

    assert dispatch.await_args.args[1]["harness_type"] == "r6"
    assert "unknown_parameters" not in _payload(result)


@pytest.mark.parametrize("selectors", [
    {"op": None}, {"op": "thesis"}, {"action": "typo"}, {"action": "request", "op": "get"},
    {"kwargs": None}, {"kwargs": '{"op":"thesis"}'}, {"kwargs": {"op": "thesis"}},
])
def test_review_action_cannot_fall_through_to_a_write(selectors):
    with patch("src.tool_registration.dispatch_tool", AsyncMock()) as dispatch, \
         patch("src.tool_registration.record_tool_usage") as record:
        result = _run(_registered("request_review"), {
            **selectors, "issue_description": "do not file", "session_id": "example",
        })
    dispatch.assert_not_awaited()
    record.assert_called_once()
    assert _payload(result)["error_code"] == "USE_DIALECTIC"


@pytest.mark.parametrize("query", [
    {"action": "get", "session_id": "abc", "check_timeout": False},
    {"action": "list", "op": "list", "limit": 3},
    {"action": "get", "op": "get", "session_id": "abc"},
    {"action": "request", "op": "request", "issue_description": "example"},
    {"op": "request", "issue_description": "example"},
    {"action": "list", "status": "resolved", "limit": 3, "include_transcript": False},
])
def test_review_keeps_agreeing_selectors_through_the_registered_wrapper(query):
    from src.mcp_handlers.schemas.dialectic import DialecticParams
    from src.tool_registration import SELECTED_ARGUMENT_PASSTHROUGH_TOOLS

    for action in ("list", "get"):
        assert set(DialecticParams.ACTION_FIELDS[action]) <= SELECTED_ARGUMENT_PASSTHROUGH_TOOLS["request_review"]
    reply = [TextContent(type="text", text='{"success":true,"sessions":[]}')]
    with patch("src.tool_registration.dispatch_tool", AsyncMock(return_value=reply)) as dispatch:
        result = _run(_registered("request_review"), query)
    assert dispatch.await_args.args == ("request_review", query)
    assert _payload(result) == {"success": True, "sessions": []}


@pytest.mark.parametrize("action", ["get", "list"])
def test_registered_review_read_runs_the_read_handler_and_returns_its_payload(action):
    from src.mcp_handlers.dialectic import handlers

    reply = [TextContent(type="text", text='{"success":true,"sessions":["example"]}')]
    target = "_handle_list_dialectic_sessions" if action == "list" else "_handle_get_dialectic_session"
    with patch.object(handlers, target, AsyncMock(return_value=reply)) as read, \
         patch("src.tool_registration.record_tool_usage"):
        result = _run(_registered("request_review"), {
            "action": action, **({"session_id": "example"} if action == "get" else {"limit": 2}),
        })
    read.assert_awaited_once()
    payload = _payload(result)
    assert payload["sessions"] == ["example"]
    assert "use_brief_as_thesis" not in payload.get("normalized_parameters", {})
    assert read.await_args.args[0].get("use_brief_as_thesis") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("action", [None, "thesis", "quick"])
async def test_shared_dispatch_rejects_wrapped_non_review_action(action):
    from src.services.http_dispatch_fallback import execute_http_dispatch_fallback

    with patch("src.mcp_handlers.TOOL_HANDLERS", {"dialectic": AsyncMock()}) as handlers:
        result = await execute_http_dispatch_fallback(
            "request_review", {"issue_description": "do not file", "kwargs": {"action": action}},
        )
    handlers["dialectic"].assert_not_awaited()
    assert _payload(result)["error_code"] == "USE_DIALECTIC"


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_live_redis")
@pytest.mark.parametrize("transport,bound", [
    ("typed", True),
    *[
        pytest.param(transport, bound, id=f"{transport}-{'bound' if bound else 'unbound'}")
        for transport in ("use_tool", "rest", "nested_rest", "stdio")
        for bound in (True, False)
    ],
])
@pytest.mark.parametrize("wrapped", [False, True], ids=["flat", "kwargs"])
@pytest.mark.parametrize("op", ["absent", "agreeing", "conflicting"])
@pytest.mark.parametrize("action,expected", [
    ("absent", "request"), ("request", "request"), ("list", "list"), ("get", "get"),
    ("thesis", "USE_DIALECTIC"), (None, "USE_DIALECTIC"),
])
async def test_review_shortcut_selectors_on_each_transport(
    monkeypatch, transport, bound, wrapped, op, action, expected,
):
    from src import mcp_handlers, mcp_server_std
    from tests.helpers import read_transport as rt

    review = AsyncMock(return_value=[TextContent(type="text", text='{"success":true}')])
    monkeypatch.setitem(mcp_handlers.TOOL_HANDLERS, "dialectic", review)
    record = Mock()
    args = {"issue_description": "example", "session_id": "example"}
    if action != "absent":
        args["action"] = action
    if op == "agreeing":
        args["op"] = "request" if action == "absent" else action
    elif op == "conflicting":
        args["op"] = "get" if action == "list" else "list"
        expected = "USE_DIALECTIC"
    if wrapped:
        args = {"kwargs": args}
    resolution = rt.hit() if bound else {}
    if not bound:
        # REST also checks the outer alias (default request) before unwrapping.
        # Explicit null suppresses alias injection and the router defaults to list.
        if action not in ("list", "get", None) or (wrapped and transport in ("rest", "nested_rest")):
            expected = "identity_required"
    elif wrapped and transport == "typed":
        args["kwargs"]["client_session_id"] = rt.AGENT_SESSION
        expected = "USE_DIALECTIC"
    else:
        args["client_session_id"] = rt.AGENT_SESSION
    name = "request_review"
    if transport in ("rest", "nested_rest"):
        if transport == "nested_rest":
            name, args = "use_tool", {"tool_name": name, "arguments": args}
        result, _, _ = await rt.rest_call(
            monkeypatch, name, args, strict=True, resolve_result=resolution, record_usage=record,
        )
    elif transport in ("typed", "use_tool"):
        seen = await rt.mcp_call(
            monkeypatch, "direct" if transport == "typed" else "use_tool", name, rt.signals(),
            target_arguments=args, strict=True, resolve_result=resolution, record_usage=record,
        )
        result = seen["result"]
    else:
        monkeypatch.setattr(mcp_server_std, "record_tool_usage", record)
        monkeypatch.setenv("STRICT_IDENTITY_REQUIRED", "true")
        with patch("src.mcp_handlers.identity.handlers.resolve_session_identity", AsyncMock(return_value=resolution)), \
             patch("src.mcp_handlers.middleware.identity_step._lookup_core_agent_row_status", AsyncMock(return_value="active")):
            result = await mcp_server_std._call_local_tool(name, args)
    if expected == "identity_required":
        review.assert_not_awaited()
        answer = _payload(result)
        assert answer["refused"] is True and answer["status"] == expected
    elif expected == "USE_DIALECTIC":
        review.assert_not_awaited()
        answer = _payload(result)
        assert answer["success"] is False and answer["error_code"] == expected
        if wrapped and transport == "typed":
            assert "pass the parameters directly" in answer["error"]
            assert answer["unknown_parameters"]["names"] == ["kwargs"]
        else:
            assert "use_tool(tool_name='dialectic'" in answer["error"]
        record.assert_called_once()
        assert record.call_args.kwargs["tool_name"] == "request_review"
        assert record.call_args.kwargs["success"] is False
    else:
        review.assert_awaited_once()
        assert review.await_args.args[0]["action"] == expected
        if not bound:
            assert expected in ("list", "get")
