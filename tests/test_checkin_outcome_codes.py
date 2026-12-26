"""Every error reply a check-in builds carries a fixed code.

The codes were inferred from the message text, which includes the agent's
name and the exception's own words, so the same refusal could come back
under different codes.
"""
import ast
import errno
import socket
from pathlib import Path
from types import SimpleNamespace

import asyncpg
import pytest

from src.agent_loop_detection import AgentArchivedError, LoopDetectedError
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
        (socket.gaierror(8, "database"), "CONNECTION_ERROR", "system_error"),
        (OSError(errno.EHOSTUNREACH, "invalid"), "CONNECTION_ERROR", "system_error"),
        (OSError("Multiple exceptions: [Errno 61]"), "CONNECTION_ERROR", "system_error"),
        (FileNotFoundError("state file missing"), "UNEXPECTED_ERROR", "system_error"),
        (OSError(errno.ENOSPC, "connection"), "UNEXPECTED_ERROR", "system_error"),
        (FileNotFoundError(errno.ENOENT, "connection"), "UNEXPECTED_ERROR", "system_error"),
        (asyncpg.ConnectionDoesNotExistError("not found"), "CONNECTION_ERROR", "system_error"),
        (asyncpg.CannotConnectNowError("invalid state"), "CONNECTION_ERROR", "system_error"),
        (asyncpg.TooManyConnectionsError("too large"), "DATABASE_ERROR", "system_error"),
        (asyncpg.InterfaceError("connection is closed, session"), "DATABASE_ERROR", "system_error"),
        (RuntimeError("invalid session timeout"), "UNEXPECTED_ERROR", "system_error"),
        (KeyError("database"), "UNEXPECTED_ERROR", "system_error"),
        (PermissionError("timeout"), "AUTHENTICATION_FAILED", "auth_error"),
        (ValueError("database session"), "INVALID_PARAM", "validation_error"),
        (
            LoopDetectedError("Self-monitoring loop detected: invalid"),
            "LOOP_DETECTED", "state_error",
        ),
        (
            ValueError("quotes 'Self-monitoring loop detected'"),
            "INVALID_PARAM", "validation_error",
        ),
        (
            AgentArchivedError("Agent 'Self-monitoring loop detected' is archived"),
            "AGENT_ARCHIVED", "state_error",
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
@pytest.mark.parametrize(
    "cause, code",
    [
        (TimeoutError("x"), "TIMEOUT"),
        (ConnectionRefusedError("x"), "CONNECTION_ERROR"),
        (asyncpg.TooManyConnectionsError("x"), "DATABASE_ERROR"),
        (RuntimeError("database"), "UNEXPECTED_ERROR"),
    ],
)
async def test_the_locked_updates_wrapper_does_not_hide_the_cause(monkeypatch, cause, code):
    """The real wrapper, around an update that fails in the runtime."""
    from src.mcp_handlers.updates import phases

    tree = ast.parse((ROOT / "src/mcp_handlers/updates/phases.py").read_text())
    wrapper = next(
        node for node in ast.walk(tree)
        if isinstance(node, ast.Try) and "process_update_authenticated_async" in ast.unparse(node.body)
        and len(node.body) == 1
    )
    code_object = compile(
        ast.fix_missing_locations(ast.Module(
            body=[ast.AsyncFunctionDef(
                name="wrapped", args=ast.arguments([], [], None, [], [], None, []),
                body=[wrapper], decorator_list=[], type_params=[],
            )], type_ignores=[],
        )), "phases.py", "exec",
    )

    async def fail(**_kwargs):
        raise cause

    ctx = SimpleNamespace(agent_id="a", api_key="k", agent_state={}, confidence=None)
    scope = vars(phases) | {
        "ctx": ctx, "_accept_checkpoint": None, "_ode_start": 0.0,
        "mcp_server": SimpleNamespace(process_update_authenticated_async=fail),
    }
    exec(code_object, scope)
    with pytest.raises(Exception) as raised:
        await scope["wrapped"]()
    assert raised.value is not cause
    assert (await _reply(monkeypatch, raised.value))["error_code"] == code


@pytest.mark.asyncio
async def test_a_bad_server_setting_is_not_the_callers_fault(monkeypatch):
    from src.agent_loop_detection import policy_actuation_posture

    monkeypatch.setenv("UNITARES_POLICY_ACTUATION", "strict")
    with pytest.raises(ValueError) as raised:
        policy_actuation_posture()
    data = await _reply(monkeypatch, raised.value)
    assert (data["error_code"], data["error_category"]) == ("SERVER_MISCONFIGURED", "system_error")


@pytest.mark.asyncio
async def test_an_archived_refusal_points_to_the_way_back(monkeypatch):
    data = await _reply(monkeypatch, AgentArchivedError("Agent 'x' is archived"))
    assert data["recovery"]["related_tools"] == ["start_session"]
    assert "Validation" not in data["error"]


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
