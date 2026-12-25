"""Every error reply a check-in builds carries a fixed code.

The codes were inferred from the message text, which includes the agent's
name and the exception's own words, so the same refusal could come back
under different codes.
"""
import ast
from pathlib import Path
from types import SimpleNamespace

import asyncpg
import pytest

from src.agent_loop_detection import AgentArchivedError
from tests.helpers import parse_result

ROOT = Path(__file__).resolve().parents[1]


async def _reply(monkeypatch, exc):
    import src.mcp_handlers.core as core

    async def _raise(*_args, **_kwargs):
        raise exc

    monkeypatch.setattr(core, "run_process_update_workflow", _raise)
    return parse_result(await core.handle_process_agent_update({"response_text": "work"}))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exc, code, category",
    [
        # The text of each names a different cause than its type does.
        (TimeoutError("invalid session"), "TIMEOUT", "system_error"),
        (ConnectionRefusedError("must be running"), "CONNECTION_ERROR", "system_error"),
        (asyncpg.ConnectionDoesNotExistError("not found"), "CONNECTION_ERROR", "system_error"),
        (asyncpg.CannotConnectNowError("invalid state"), "CONNECTION_ERROR", "system_error"),
        (asyncpg.TooManyConnectionsError("too large"), "DATABASE_ERROR", "system_error"),
        (asyncpg.InterfaceError("connection is closed, session"), "DATABASE_ERROR", "system_error"),
        (RuntimeError("invalid session timeout"), "UNEXPECTED_ERROR", "system_error"),
        (KeyError("database"), "UNEXPECTED_ERROR", "system_error"),
        (PermissionError("timeout"), "AUTHENTICATION_FAILED", "auth_error"),
        (ValueError("database session"), "INVALID_PARAM", "validation_error"),
        (
            ValueError("Self-monitoring loop detected: invalid"),
            "LOOP_DETECTED", "state_error",
        ),
        (
            AgentArchivedError("Agent 'x' is archived. Use start_session(resume=true)."),
            "AGENT_ARCHIVED", "state_error",
        ),
    ],
)
async def test_a_failure_is_coded_by_its_type_not_its_text(monkeypatch, exc, code, category):
    data = await _reply(monkeypatch, exc)
    assert data["success"] is False
    assert (data["error_code"], data["error_category"]) == (code, category)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["archived", "paused", "deleted"])
async def test_a_lifecycle_refusal_ignores_the_agents_name(status):
    from src.mcp_handlers.updates import phases

    # Each word of this name matches an inference pattern.
    name = "invalid-session-timeout-database"
    meta = SimpleNamespace(
        status=status, archived_at=None, paused_at=None, lifecycle_events=[],
        pause_reason=None, notes="", tags=[],
    )
    ctx = SimpleNamespace(
        agent_id=name, agent_uuid="u-1", meta=meta, arguments={}, is_new_agent=False,
        mcp_server=SimpleNamespace(agent_metadata={name: meta, "u-1": meta}),
        warnings=[], label=None, declared_agent_id=name,
    )
    result = await phases.handle_onboarding_and_resume(ctx)
    data = parse_result(result)
    assert data["error_code"] == f"AGENT_{status.upper()}"
    assert data["error_category"] == "state_error"


@pytest.mark.parametrize(
    "path, function",
    [
        ("src/mcp_handlers/updates/phases.py", None),
        ("src/services/update_workflow_service.py", None),
        ("src/mcp_handlers/core.py", "handle_process_agent_update"),
    ],
)
def test_no_check_in_error_leaves_its_code_to_be_guessed(path, function):
    tree = ast.parse((ROOT / path).read_text())
    if function:
        tree = next(
            node for node in ast.walk(tree)
            if isinstance(node, ast.AsyncFunctionDef) and node.name == function
        )
    calls = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "error_response"
    ]
    assert calls
    for call in calls:
        given = {keyword.arg for keyword in call.keywords}
        assert {"error_code", "error_category"} <= given, f"{path}:{call.lineno}"
