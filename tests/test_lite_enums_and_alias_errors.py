"""Two discovery fixes from the 2026-11-28 Grok connector dogfood.

1. describe_tool(lite=true) showed ``task_type: string (default: mixed)``, so
   the caller guessed ``investigation`` and learned the allowed set only from
   the PARAMETER_ERROR. A Literal field's lite line now carries its values.
2. That PARAMETER_ERROR, raised on a ``sync_state`` call, named
   ``process_agent_update``. Validation errors now name the tool the caller
   invoked.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from src.mcp_handlers.introspection.tool_introspection import (
    _format_lite_parameter,
    handle_describe_tool,
)
from src.mcp_handlers.middleware.params_step import validate_params


def test_lite_line_lists_a_literal_fields_values():
    line = _format_lite_parameter(
        "mode", {"type": "string", "enum": ["a", "b"], "default": "a"}
    )
    assert line == "mode: a|b (default: a)"


def test_lite_line_lists_an_optional_literal_fields_values():
    line = _format_lite_parameter(
        "mode",
        {"anyOf": [{"type": "string", "enum": ["a", "b"]}, {"type": "null"}]},
    )
    assert line == "mode: a|b"


def test_lite_line_keeps_the_type_for_a_plain_field():
    assert _format_lite_parameter("n", {"type": "integer", "default": 3}) == (
        "n: integer (default: 3)"
    )


def test_sync_state_lite_view_names_the_task_type_values():
    result = asyncio.run(
        handle_describe_tool({"tool_name": "sync_state", "lite": True})
    )
    parameters = json.loads(result[0].text)["parameters"]
    (task_type,) = [p for p in parameters if p.startswith("task_type:")]
    assert "exploration" in task_type and "debugging" in task_type
    assert "string" not in task_type


def _enum_error_for(original_name: str | None) -> dict:
    ctx = SimpleNamespace(
        original_name=original_name,
        identity_result=None,
        session_key=None,
        normalized_parameters=None,
    )
    result = asyncio.run(
        validate_params(
            "process_agent_update",
            {"response_text": "x", "task_type": "investigation"},
            ctx,
        )
    )
    assert isinstance(result, list), "an invalid task_type must be refused"
    return json.loads(result[0].text)


def test_a_validation_error_names_the_alias_the_caller_used():
    payload = _enum_error_for("sync_state")
    text = json.dumps(payload)
    assert "process_agent_update" not in text, text
    assert payload["tool_name"] == "sync_state"
    assert "exploration" in payload["valid_values"]


def test_a_direct_call_still_names_the_canonical_tool():
    payload = _enum_error_for(None)
    assert payload["tool_name"] == "process_agent_update"
