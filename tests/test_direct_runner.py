"""Host-adapter CLIs run in this server when it has no orchestrator (direct_runner.py)."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys
import time
import types

import pytest

from src import local_install
from src.mcp_handlers.support import consultation, direct_runner, host_adapter
from src.mcp_handlers.support.inference_outcome import InferenceOutcome

ANSWER = json.dumps({"schema": "unitares.terminal_answer.v1", "status": "complete", "answer": "Use an idempotency key."})


def _shell(command: str, **env: str) -> dict:
    return {"cmd": "/bin/sh", "args": ["-c", command], "env": env}


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


async def _gone(pid: int) -> bool:
    for _ in range(50):
        if not _alive(pid):
            return True
        await asyncio.sleep(0.05)
    return False


@pytest.mark.asyncio
async def test_output_and_exit_status_come_back_and_stdin_is_closed():
    ended = await direct_runner.run(_shell("cat; echo out; echo err >&2; exit 3"), timeout_s=10)
    assert ended == {"started": True, "timed_out": False, "exit_status": 3, "output": ["out", "err"]}


@pytest.mark.asyncio
async def test_the_cli_is_not_given_the_servers_secrets(monkeypatch):
    monkeypatch.setenv("DB_POSTGRES_URL", "postgresql://secret")
    monkeypatch.setenv("UNITARES_HTTP_API_TOKEN", "secret")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "secret")
    monkeypatch.setenv("SOME_OTHER_TOKEN", "secret")
    monkeypatch.setenv("LC_ALL", "C")
    ended = await direct_runner.run(_shell("env", HA_PROMPT="hello", ANTHROPIC_API_KEY=""), timeout_s=10)
    seen = dict(line.split("=", 1) for line in ended["output"] if "=" in line)
    assert "secret" not in "\n".join(ended["output"])
    assert seen["HA_PROMPT"] == "hello" and seen["ANTHROPIC_API_KEY"] == ""
    assert {"HOME", "PATH", "LC_ALL"} <= seen.keys()  # What a signed-in CLI needs.


@pytest.mark.asyncio
@pytest.mark.parametrize("command", [
    "echo $$; trap '' TERM; sleep 60 & echo $!; wait",  # Ignores a polite stop.
    "echo $$; (trap '' HUP; exec sleep 60) & echo $!; wait",
])
async def test_a_stuck_cli_is_stopped_with_everything_it_started(monkeypatch, command):
    monkeypatch.setattr(direct_runner, "_REAP_GRACE_S", 0.3)
    begin = time.monotonic()
    ended = await direct_runner.run(_shell(command), timeout_s=0.7)
    assert ended["timed_out"] is True and ended["exit_status"] is None
    assert time.monotonic() - begin < 5
    assert len(ended["output"]) == 2
    for pid in ended["output"]:
        assert await _gone(int(pid)), f"{pid} was left running"


@pytest.mark.asyncio
async def test_a_helper_left_behind_by_a_finished_cli_is_stopped():
    ended = await direct_runner.run(_shell("sleep 60 >/dev/null 2>&1 & echo $!"), timeout_s=10)
    assert ended["exit_status"] == 0
    assert await _gone(int(ended["output"][0]))


@pytest.mark.asyncio
async def test_a_stopped_cli_takes_a_helper_that_left_its_group(monkeypatch):
    monkeypatch.setattr(direct_runner, "_REAP_GRACE_S", 0.3)
    detach = "import os,time; os.setsid(); print(os.getpid(), flush=True); time.sleep(60)"
    ended = await direct_runner.run(_shell(f"'{sys.executable}' -c '{detach}' & wait"), timeout_s=2)
    assert ended["timed_out"] is True
    assert await _gone(int(ended["output"][0]))


@pytest.mark.asyncio
async def test_a_number_that_the_system_gave_to_someone_else_is_not_signalled(monkeypatch):
    signalled = []
    monkeypatch.setattr(direct_runner.os, "killpg", lambda pid, number: signalled.append(pid))
    ended = types.SimpleNamespace(pid=os.getpid(), returncode=0)  # In use, though the command is over.
    await direct_runner._end(ended)
    assert signalled == []


@pytest.mark.asyncio
@pytest.mark.parametrize("budget", [0, -1])
async def test_with_no_time_left_nothing_is_started(tmp_path, budget):
    note = tmp_path / "ran"
    ended = await direct_runner.run(_shell(f"touch '{note}'"), timeout_s=budget)
    assert ended == {"started": False, "timed_out": True, "exit_status": None, "output": []}
    await asyncio.sleep(0.2)
    assert not note.exists()


@pytest.mark.asyncio
async def test_a_cancelled_call_stops_its_cli(tmp_path):
    note = tmp_path / "pid"
    call = asyncio.create_task(direct_runner.run(_shell(f"echo $$ > '{note}'; exec sleep 60"), timeout_s=30))
    while not (note.exists() and note.read_text().strip()):
        await asyncio.sleep(0.02)
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    assert await _gone(int(note.read_text()))


@pytest.mark.asyncio
async def test_output_is_bounded(monkeypatch):
    monkeypatch.setattr(direct_runner, "MAX_OUTPUT_LINES", 5)
    ended = await direct_runner.run(_shell("seq 1 50"), timeout_s=10)
    assert ended["output"] == ["46", "47", "48", "49", "50"]
    monkeypatch.setattr(direct_runner, "MAX_LINE_BYTES", 1000)
    ended = await direct_runner.run(_shell("head -c 5000 /dev/zero | tr '\\0' x; sleep 60"), timeout_s=10)
    assert "over 1000 bytes" in ended["error"]


@pytest.mark.asyncio
async def test_a_command_that_cannot_start_and_a_full_queue_are_safe_to_retry_elsewhere(monkeypatch):
    ended = await direct_runner.run({"cmd": "/no/such/cli", "args": [], "env": {}}, timeout_s=5)
    assert ended["started"] is False and "error" in ended

    monkeypatch.setattr(direct_runner, "MAX_AT_ONCE", 1)
    monkeypatch.setattr(direct_runner, "_slots", None)
    first = asyncio.create_task(direct_runner.run(_shell("sleep 1"), timeout_s=5))
    await asyncio.sleep(0.2)
    ended = await direct_runner.run(_shell("echo never"), timeout_s=0.2)
    assert ended == {"started": False, "timed_out": True, "exit_status": None, "output": []}
    assert (await first)["exit_status"] == 0
    monkeypatch.setattr(direct_runner, "_slots", None)


# --- through the host adapter -------------------------------------------------


@pytest.fixture
def direct(monkeypatch, tmp_path):
    """A server with no orchestrator and a stand-in `claude`."""
    monkeypatch.setenv("UNITARES_HOST_ADAPTER_ENABLED", "1")
    monkeypatch.setenv("UNITARES_HOST_ADAPTER_DIRECT", "1")
    monkeypatch.delenv("AGENT_ORCHESTRATOR_BEARER_TOKEN", raising=False)
    monkeypatch.delenv("UNITARES_HOST_ADAPTER_DISABLED_HOSTS", raising=False)

    def cli(script: str) -> Path:
        path = tmp_path / "claude"
        path.write_text(f"#!/bin/sh\n{script}\n")
        path.chmod(0o755)
        monkeypatch.setenv("UNITARES_CLAUDE_CLI", str(path))
        return path

    return cli


@pytest.mark.asyncio
async def test_an_answer_needs_no_orchestrator_and_says_how_it_came(direct):
    reply = json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": ANSWER})
    direct(f"cat <<'JSON'\n{reply}\nJSON")
    result = await host_adapter.invoke_host_adapter("claude:host-adapter", "Is this safe?", timeout_s=20)
    assert result["ok"] is True, result
    assert result["text"] == "Use an idempotency key."
    assert result["provenance"]["via"] == direct_runner.ROUTE
    assert result["execution_id"] is None


@pytest.mark.asyncio
async def test_a_failing_and_a_silent_cli_are_reported_as_over_not_as_running(direct, monkeypatch):
    direct("echo 'Not logged in' >&2; exit 1")
    result = await host_adapter.invoke_host_adapter("claude:host-adapter", "?", timeout_s=20)
    assert result["ok"] is False and result["dispatch_phase"] == "terminal"

    monkeypatch.setattr(direct_runner, "_REAP_GRACE_S", 0.2)
    direct("exec sleep 60")
    result = await host_adapter.invoke_host_adapter("claude:host-adapter", "?", timeout_s=1)
    assert result["ok"] is False and result["dispatch_phase"] == "terminal"
    assert "no answer within 1s" in result["error"]


@pytest.mark.asyncio
async def test_a_deadline_that_has_passed_lets_another_host_be_tried(direct):
    direct("echo never")
    result = await host_adapter.invoke_host_adapter(
        "claude:host-adapter", "?", timeout_s=20, deadline=time.monotonic() - 1,
    )
    assert result["ok"] is False and result["dispatch_phase"] == "preflight"


def test_a_cli_is_available_only_with_some_way_to_run_it(direct, monkeypatch):
    direct("exit 0")
    assert host_adapter.host_adapter_available("claude:host-adapter")
    assert host_adapter.host_adapter_lane_configured()
    monkeypatch.delenv("UNITARES_HOST_ADAPTER_DIRECT")
    assert not host_adapter.host_adapter_available("claude:host-adapter")
    assert not host_adapter.host_adapter_lane_configured()


def _outcome(route: str) -> InferenceOutcome:
    return InferenceOutcome(
        response="x", routed_via=route, task_type="review", model_used="m",
        inference={
            "host_id": "codex:host-adapter", "provider_kind": "codex_host_adapter",
            "privacy_class": "operator_authorized_external",
        },
    )


@pytest.mark.parametrize(("setting", "right", "wrong"), [
    ("1", "direct_runner", "agent_orchestrator"),
    ("", "agent_orchestrator", "direct_runner"),
])
def test_consult_refuses_an_answer_by_the_route_this_server_does_not_use(monkeypatch, setting, right, wrong):
    monkeypatch.setenv("UNITARES_HOST_ADAPTER_DIRECT", setting)

    def check(route: str, **selected):
        return consultation._delivery_postcondition_error(
            _outcome(route), "thorough_external", thorough_host_id="codex:host-adapter", **selected
        )

    for selected in ({}, {"selected_host_id": "codex:host-adapter"}):
        assert check(right, **selected) is None
        assert check(wrong, **selected)[0] == "CONSULT_ROUTE_POSTCONDITION_FAILED"


def test_the_unitares_command_turns_it_on_and_a_person_can_turn_it_off(monkeypatch):
    monkeypatch.delenv("UNITARES_HOST_ADAPTER_ENABLED", raising=False)
    env = local_install.server_environment("db")
    assert env["UNITARES_HOST_ADAPTER_DIRECT"] == "1" and env["UNITARES_HOST_ADAPTER_ENABLED"] == "1"
    monkeypatch.setenv("UNITARES_HOST_ADAPTER_ENABLED", "0")
    assert local_install.server_environment("db")["UNITARES_HOST_ADAPTER_ENABLED"] == "0"
