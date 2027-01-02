"""Tests for the strong-heterogeneous inference host adapter (orchestrator-backed)."""

import asyncio
import json
import re

import pytest

from src.mcp_handlers.support import host_adapter as ha


def _run(coro):
    return asyncio.run(coro)


def test_enabled_flag(monkeypatch):
    monkeypatch.delenv("UNITARES_HOST_ADAPTER_ENABLED", raising=False)
    assert ha.host_adapter_enabled() is False
    monkeypatch.setenv("UNITARES_HOST_ADAPTER_ENABLED", "1")
    assert ha.host_adapter_enabled() is True


def test_codex_app_server_instrumentation_defaults_on_with_opt_out(monkeypatch):
    monkeypatch.delenv("UNITARES_CODEX_APP_SERVER_INSTRUMENTATION", raising=False)
    assert ha.codex_app_server_instrumentation_enabled() is True
    monkeypatch.setenv("UNITARES_CODEX_APP_SERVER_INSTRUMENTATION", "0")
    assert ha.codex_app_server_instrumentation_enabled() is False


def test_available_requires_flag_cli_and_bearer(monkeypatch):
    monkeypatch.setenv("UNITARES_HOST_ADAPTER_ENABLED", "1")
    monkeypatch.setenv("AGENT_ORCHESTRATOR_BEARER_TOKEN", "tok")
    monkeypatch.setattr(ha.shutil, "which", lambda c: "/usr/bin/" + c)
    assert ha.host_adapter_available("codex:host-adapter") is True

    # flag off -> unavailable
    monkeypatch.delenv("UNITARES_HOST_ADAPTER_ENABLED", raising=False)
    assert ha.host_adapter_available("codex:host-adapter") is False

    # cli absent -> unavailable
    monkeypatch.setenv("UNITARES_HOST_ADAPTER_ENABLED", "1")
    monkeypatch.setattr(ha.shutil, "which", lambda c: None)
    monkeypatch.setattr(ha, "_is_executable", lambda _path: False)
    assert ha.host_adapter_available("codex:host-adapter") is False

    # bearer absent -> unavailable
    monkeypatch.setattr(ha.shutil, "which", lambda c: "/usr/bin/" + c)
    monkeypatch.delenv("AGENT_ORCHESTRATOR_BEARER_TOKEN", raising=False)
    assert ha.host_adapter_available("codex:host-adapter") is False

    # unknown host -> unavailable
    monkeypatch.setenv("AGENT_ORCHESTRATOR_BEARER_TOKEN", "tok")
    assert ha.host_adapter_available("nope:host-adapter") is False


def test_resolve_claude_cli_from_operator_override(monkeypatch):
    monkeypatch.setenv("UNITARES_CLAUDE_CLI", "/opt/operator/bin/claude")
    monkeypatch.setattr(
        ha,
        "_is_executable",
        lambda path: path == "/opt/operator/bin/claude",
    )
    monkeypatch.setattr(ha.shutil, "which", lambda _cli: None)
    assert ha.resolve_host_cli("claude:host-adapter") == "/opt/operator/bin/claude"


def test_resolve_claude_cli_from_user_local_bin(monkeypatch):
    monkeypatch.delenv("UNITARES_CLAUDE_CLI", raising=False)
    monkeypatch.setattr(ha.shutil, "which", lambda _cli: None)
    expected = str(ha.Path.home() / ".local" / "bin" / "claude")
    monkeypatch.setattr(ha, "_is_executable", lambda path: path == expected)
    assert ha.resolve_host_cli("claude:host-adapter") == expected


def test_extract_text_codex_strips_marker_and_footer():
    out = ["warning: noise", "codex", "answer line 1", "answer line 2", "tokens used", "1234"]
    assert ha._extract_text(out, family="openai_codex") == "answer line 1\nanswer line 2"


def test_extract_text_non_codex_passthrough():
    out = ["the claude answer", "second line"]
    assert ha._extract_text(out, family="anthropic_claude") == "the claude answer\nsecond line"


def test_extract_codex_jsonl_uses_final_agent_message_and_exact_usage():
    first = {"schema": "unitares.terminal_answer.v1", "status": "complete", "answer": "old"}
    final = {"schema": "unitares.terminal_answer.v1", "status": "complete", "answer": "final"}
    output = [
        "Reading additional input from stdin...",
        json.dumps({"type": "thread.started", "thread_id": "thread-1"}),
        json.dumps({
            "type": "item.completed",
            "item": {"type": "agent_message", "text": json.dumps(first)},
        }),
        json.dumps({
            "type": "item.completed",
            "item": {"type": "agent_message", "text": json.dumps(final)},
        }),
        json.dumps({
            "type": "turn.completed",
            "usage": {"input_tokens": 4, "output_tokens": 5},
        }),
    ]

    text, metadata = ha.extract_cli_result(output, family="openai_codex")

    assert json.loads(text) == final
    assert metadata["provider_usage"] == {"input_tokens": 4, "output_tokens": 5}
    assert metadata["tokens_used"] == 9
    assert metadata["finish_reason"] == "completed"
    assert metadata["model_reporting_status"] == "unavailable_from_exec_jsonl"
    assert metadata["codex_transport"] == "exec_jsonl"
    assert ha.codex_answer_region_located("\n".join(output)) is True


def test_extract_codex_app_server_result_preserves_model_provenance():
    answer = {
        "schema": "unitares.terminal_answer.v1",
        "status": "complete",
        "answer": "reported",
    }
    payload = {
        "schema": "unitares.codex_app_server_result.v1",
        "text": json.dumps(answer),
        "thread_id": "thread-1",
        "turn_id": "turn-1",
        "model_selected": "gpt-5.6-sol",
        "model_effective": "gpt-5.6-terra",
        "model_used": "gpt-5.6-terra",
        "models_used": ["gpt-5.6-terra"],
        "model_provider": "openai",
        "service_tier": "priority",
        "model_reroutes": [{
            "fromModel": "gpt-5.6-sol",
            "toModel": "gpt-5.6-terra",
        }],
        "model_reporting_status": "reported_by_app_server",
        "provider_usage": {"input_tokens": 4, "output_tokens": 5},
        "tokens_used": 9,
        "finish_reason": "completed",
        "provider_user_agent": "unitares_host_adapter/0.151.0",
        "codex_cli_version": "0.151.0",
        "warnings": [],
        "errors": [],
    }

    text, metadata = ha.extract_cli_result(
        [json.dumps(payload)],
        family="openai_codex",
    )

    assert json.loads(text) == answer
    assert metadata["model_used"] == "gpt-5.6-terra"
    assert metadata["models_used"] == ["gpt-5.6-terra"]
    assert metadata["model_selected"] == "gpt-5.6-sol"
    assert metadata["model_effective"] == "gpt-5.6-terra"
    assert metadata["model_reroutes"] == payload["model_reroutes"]
    assert metadata["provider_thread_id"] == "thread-1"
    assert metadata["provider_turn_id"] == "turn-1"
    assert metadata["codex_transport"] == "app_server"
    assert ha.codex_answer_region_located(json.dumps(payload)) is True


def test_extract_claude_json_preserves_exact_models_usage_and_cost():
    payload = {
        "subtype": "success",
        "result": "CLAUDE ANSWER",
        "total_cost_usd": 0.0318,
        "duration_api_ms": 923,
        "usage": {
            "input_tokens": 4,
            "output_tokens": 7,
            "cache_read_input_tokens": 11,
        },
        "modelUsage": {
            "claude-opus-5": {"inputTokens": 4, "outputTokens": 7},
            "claude-haiku-4-5-20251001": {"inputTokens": 1, "outputTokens": 2},
        },
    }
    text, metadata = ha._extract_cli_result(
        [json.dumps(payload)],
        family="anthropic_claude",
    )
    assert text == "CLAUDE ANSWER"
    assert metadata["models_used"] == [
        "claude-haiku-4-5-20251001",
        "claude-opus-5",
    ]
    assert metadata["model_used"] is None
    assert metadata["tokens_used"] == 22
    assert metadata["cost_usd"] == 0.0318
    assert "multiple models" in metadata["warnings"][0]


def test_invoke_disabled(monkeypatch):
    monkeypatch.delenv("UNITARES_HOST_ADAPTER_ENABLED", raising=False)
    r = _run(ha.invoke_host_adapter("codex:host-adapter", "hi"))
    assert r["ok"] is False and "disabled" in r["error"]
    assert r["dispatch_phase"] == "preflight"


def test_invoke_unknown_host(monkeypatch):
    monkeypatch.setenv("UNITARES_HOST_ADAPTER_ENABLED", "1")
    r = _run(ha.invoke_host_adapter("nope", "hi"))
    assert r["ok"] is False and "unknown host adapter" in r["error"]


def test_invoke_bearer_missing(monkeypatch):
    monkeypatch.setenv("UNITARES_HOST_ADAPTER_ENABLED", "1")
    monkeypatch.setattr(ha.shutil, "which", lambda c: "/usr/bin/" + c)
    monkeypatch.delenv("AGENT_ORCHESTRATOR_BEARER_TOKEN", raising=False)
    r = _run(ha.invoke_host_adapter("codex:host-adapter", "hi"))
    assert r["ok"] is False and "BEARER" in r["error"].upper()


class _FakeResp:
    def __init__(self, status, payload):
        self.status_code = status
        self._payload = payload
        self.text = json.dumps(payload)

    def json(self):
        return self._payload


@pytest.fixture(autouse=True)
def _codex_confinement_verified(monkeypatch):
    """The real probe runs `codex sandbox`; tests use fake CLI paths. An
    operator shell with launch profiles on must not change the raw-path
    tests; the profile tests set the switch themselves."""
    monkeypatch.setattr(ha, "codex_confinement_verified", lambda cli: True)
    monkeypatch.delenv("UNITARES_ORCHESTRATOR_PROFILES", raising=False)


def _patch_httpx(monkeypatch, responses):
    """Patch httpx.AsyncClient so successive .post() calls (spawn, then await)
    return `responses` in order, across the two AsyncClient instantiations."""
    state = {"i": 0, "calls": []}

    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, **kw):
            state["calls"].append((url, kw))
            resp = responses[state["i"]]
            state["i"] += 1
            return resp

    import httpx

    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **k: _Client())
    return state


def _enable(monkeypatch):
    monkeypatch.setenv("UNITARES_HOST_ADAPTER_ENABLED", "1")
    monkeypatch.setenv("AGENT_ORCHESTRATOR_BEARER_TOKEN", "tok")
    monkeypatch.setattr(ha.shutil, "which", lambda c: "/usr/bin/" + c)


def test_invoke_happy_path(monkeypatch):
    _enable(monkeypatch)
    answer = {
        "schema": "unitares.terminal_answer.v1",
        "status": "complete",
        "answer": "ANSWER",
    }
    state = _patch_httpx(monkeypatch, [
        _FakeResp(201, {"ok": True, "execution_id": "ex-1", "agent_id": "ex-1"}),
        _FakeResp(200, {"result": {"exit_status": 0, "output": [
            json.dumps({
                "type": "item.completed",
                "item": {"type": "agent_message", "text": json.dumps(answer)},
            }),
            json.dumps({
                "type": "turn.completed",
                "usage": {"input_tokens": 4, "output_tokens": 5},
            }),
        ]}}),
    ])
    r = _run(ha.invoke_host_adapter("codex:host-adapter", "hi", timeout_s=5))
    assert r["ok"] is True
    assert r["text"] == "ANSWER"
    assert r["execution_id"] == "ex-1"
    assert r["agent_id"] == "ex-1"
    assert state["calls"][1][0].endswith("/v1/executions/ex-1/await")
    assert r["exit_status"] == 0
    assert r["provenance"]["model_family"] == "openai_codex"
    assert r["provenance"]["transport"] == "host_adapter"
    assert r["provenance"]["tokens_used"] == 9


def test_invoke_claude_is_safe_and_model_is_env_quoted(monkeypatch):
    _enable(monkeypatch)
    claude_payload = {
        "subtype": "success",
        "result": json.dumps({
            "schema": "unitares.terminal_answer.v1",
            "status": "complete",
            "answer": "ANSWER",
        }),
        "usage": {"input_tokens": 2, "output_tokens": 3},
        "modelUsage": {"claude-sonnet-4-5": {}},
    }
    state = _patch_httpx(monkeypatch, [
        _FakeResp(201, {"ok": True, "agent_id": "ag-claude"}),
        _FakeResp(200, {
            "result": {"exit_status": 0, "output": [json.dumps(claude_payload)]},
        }),
    ])

    r = _run(ha.invoke_host_adapter(
        "claude:host-adapter",
        "review this",
        timeout_s=5,
        model="claude-sonnet-4-5",
    ))

    spawn_spec = state["calls"][0][1]["json"]
    assert spawn_spec["env"]["HA_PROMPT"].startswith("review this\n\n")
    assert "unitares.terminal_answer.v1" in spawn_spec["env"]["HA_PROMPT"]
    assert "A plan, progress report" in spawn_spec["env"]["HA_PROMPT"]
    assert spawn_spec["env"]["HA_MODEL"] == "claude-sonnet-4-5"
    assert spawn_spec["env"]["HA_CLI"] == "/usr/bin/claude"
    shell_command = spawn_spec["args"][1]
    assert "--safe-mode" in shell_command
    assert "--restricted" in shell_command
    assert '--tools ""' in shell_command
    assert "--no-session-persistence" in shell_command
    assert "--output-format json" in shell_command
    assert '"$HA_MODEL"' in shell_command
    assert r["text"] == "ANSWER"
    assert r["status"] == "complete"
    assert r["provenance"]["terminal_answer"] == {
        "schema": "unitares.terminal_answer.v1",
        "status": "complete",
    }
    assert r["provenance"]["model_used"] == "claude-sonnet-4-5"
    assert r["provenance"]["models_used"] == ["claude-sonnet-4-5"]


def test_invoke_claude_provider_error_is_not_reported_as_success(monkeypatch):
    _enable(monkeypatch)
    claude_payload = {
        "subtype": "error_during_execution",
        "is_error": True,
        "result": "provider failed",
        "usage": {},
        "modelUsage": {},
    }
    _patch_httpx(monkeypatch, [
        _FakeResp(201, {"ok": True, "agent_id": "ag-claude-error"}),
        _FakeResp(200, {
            "result": {"exit_status": 0, "output": [json.dumps(claude_payload)]},
        }),
    ])

    r = _run(ha.invoke_host_adapter(
        "claude:host-adapter",
        "review this",
        timeout_s=5,
    ))

    assert r["ok"] is False
    assert r["error"] == "Claude CLI reported an error result: provider failed"
    assert r["provenance"]["provider_is_error"] is True


def test_invoke_plan_only_output_fails_closed(monkeypatch):
    _enable(monkeypatch)
    _patch_httpx(monkeypatch, [
        _FakeResp(201, {"ok": True, "agent_id": "ag-plan"}),
        _FakeResp(200, {"result": {
            "exit_status": 0,
            "output": [json.dumps({
                "type": "item.completed",
                "item": {
                    "type": "agent_message",
                    "text": "I will inspect the repository and report back.",
                },
            })],
        }}),
    ])

    result = _run(ha.invoke_host_adapter(
        "codex:host-adapter",
        "review this",
        timeout_s=5,
    ))

    assert result["ok"] is False
    assert result["dispatch_phase"] == "terminal"
    assert result["status"] == "malformed"
    assert result["text"] == ""
    assert result["error"] == "Host CLI returned a malformed terminal answer envelope"


def test_invoke_nonterminal_envelope_fails_closed(monkeypatch):
    _enable(monkeypatch)
    answer = {
        "schema": "unitares.terminal_answer.v1",
        "status": "needs_input",
        "answer": "Please provide the referenced patch.",
    }
    claude_payload = {
        "subtype": "success",
        "result": json.dumps(answer),
        "usage": {},
        "modelUsage": {},
    }
    _patch_httpx(monkeypatch, [
        _FakeResp(201, {"ok": True, "agent_id": "ag-needs-input"}),
        _FakeResp(200, {"result": {
            "exit_status": 0,
            "output": [json.dumps(claude_payload)],
        }}),
    ])

    result = _run(ha.invoke_host_adapter(
        "claude:host-adapter",
        "review this",
        timeout_s=5,
    ))

    assert result["ok"] is False
    assert result["dispatch_phase"] == "terminal"
    assert result["status"] == "needs_input"
    assert result["text"] == ""
    assert result["error"] == "Host CLI returned nonterminal answer status 'needs_input'"


def test_terminal_answer_envelope_rejects_extra_keys():
    text, terminal_answer, error = ha._validate_terminal_answer(json.dumps({
        "schema": "unitares.terminal_answer.v1",
        "status": "complete",
        "answer": "answer",
        "plan": "first I will inspect",
    }))

    assert text == ""
    assert terminal_answer["status"] == "malformed"
    assert error == "Host CLI returned an invalid terminal answer envelope"


def test_invoke_still_running_on_await_timeout(monkeypatch):
    _enable(monkeypatch)
    _patch_httpx(monkeypatch, [
        _FakeResp(201, {"ok": True, "agent_id": "ag-2"}),
        _FakeResp(504, {}),
    ])
    r = _run(ha.invoke_host_adapter("codex:host-adapter", "hi", timeout_s=1))
    assert r["ok"] is False
    assert r["status"] == "still_running"
    assert r["execution_id"] == "ag-2"
    assert r["agent_id"] == "ag-2"


def test_a_call_longer_than_one_await_window_re_awaits_until_it_finishes(monkeypatch):
    """The orchestrator clamps one await to 120s. A 240s call used to end at
    the first window as still_running; it now waits out its own deadline."""
    _enable(monkeypatch)
    now = {"t": 1000.0}
    monkeypatch.setattr(ha.time, "monotonic", lambda: now["t"])
    state = _patch_httpx(monkeypatch, [
        _FakeResp(201, {"ok": True, "agent_id": "ag-long"}),
        _FakeResp(504, {}),
        _FakeResp(200, {"result": {"exit_status": 1, "output": ["late but done"]}}),
    ])
    import httpx

    fake = httpx.AsyncClient

    def advancing(*a, **k):
        client = fake(*a, **k)
        post = client.post

        async def timed_post(url, **kw):
            resp = await post(url, **kw)
            if url.endswith("/await"):
                now["t"] += kw["json"]["timeout_ms"] / 1000  # the window elapses
            return resp

        client.post = timed_post
        return client

    monkeypatch.setattr(httpx, "AsyncClient", advancing)
    r = _run(ha.invoke_host_adapter("codex:host-adapter", "hi", timeout_s=240))
    awaits = [kw["json"]["timeout_ms"] for url, kw in state["calls"] if url.endswith("/await")]
    assert awaits == [120_000, 120_000]  # two clamped windows cover the 240s deadline
    assert r["dispatch_phase"] == "terminal" and r["exit_status"] == 1


def test_re_awaiting_stops_at_the_call_deadline(monkeypatch):
    _enable(monkeypatch)
    state = _patch_httpx(monkeypatch, [
        _FakeResp(201, {"ok": True, "agent_id": "ag-slow"}),
        _FakeResp(504, {}),
        _FakeResp(504, {}),
        _FakeResp(504, {}),
    ])
    r = _run(ha.invoke_host_adapter("codex:host-adapter", "hi", timeout_s=240))
    awaits = [url for url, _ in state["calls"] if url.endswith("/await")]
    # An orchestrator answering 504 at once cannot make it spin: two windows
    # cover 240s, then it reports still_running as before.
    assert len(awaits) == 2
    assert r["status"] == "still_running" and r["execution_id"] == "ag-slow"


def test_a_call_within_one_window_awaits_once(monkeypatch):
    _enable(monkeypatch)
    state = _patch_httpx(monkeypatch, [
        _FakeResp(201, {"ok": True, "agent_id": "ag-short"}),
        _FakeResp(504, {}),
    ])
    r = _run(ha.invoke_host_adapter("codex:host-adapter", "hi", timeout_s=60))
    awaits = [kw["json"]["timeout_ms"] for url, kw in state["calls"] if url.endswith("/await")]
    assert len(awaits) == 1 and 59_000 <= awaits[0] <= 60_000
    assert r["status"] == "still_running"
    # The HTTP timeout follows the window, not the longest possible window.
    await_kw = [kw for url, kw in state["calls"] if url.endswith("/await")][0]
    assert 74.0 <= await_kw["timeout"] <= 75.0


def test_invoke_nonzero_exit(monkeypatch):
    _enable(monkeypatch)
    _patch_httpx(monkeypatch, [
        _FakeResp(201, {"ok": True, "agent_id": "ag-3"}),
        _FakeResp(200, {"result": {"exit_status": 1, "output": ["boom"]}}),
    ])
    r = _run(ha.invoke_host_adapter("codex:host-adapter", "hi", timeout_s=5))
    assert r["ok"] is False
    assert r["exit_status"] == 1


def test_invoke_spawn_failure(monkeypatch):
    _enable(monkeypatch)
    _patch_httpx(monkeypatch, [_FakeResp(500, {"error": "boom"})])
    r = _run(ha.invoke_host_adapter("codex:host-adapter", "hi", timeout_s=5))
    assert r["ok"] is False
    assert "spawn 500" in r["error"]
    assert r["dispatch_phase"] == "spawn_rejected"


def test_invoke_acknowledged_spawn_without_id_is_ambiguous(monkeypatch):
    _enable(monkeypatch)
    _patch_httpx(monkeypatch, [_FakeResp(201, {"ok": True})])

    result = _run(ha.invoke_host_adapter(
        "claude:host-adapter",
        "review",
        timeout_s=5,
    ))

    assert result["ok"] is False
    assert result["dispatch_phase"] == "spawn_acknowledged"
    assert "no execution_id" in result["error"]


def test_invoke_spawn_transport_error_is_ambiguous(monkeypatch):
    _enable(monkeypatch)

    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, _url, **_kwargs):
            raise RuntimeError("lost spawn acknowledgement")

    import httpx

    monkeypatch.setattr(httpx, "AsyncClient", lambda *args, **kwargs: _Client())
    result = _run(ha.invoke_host_adapter(
        "claude:host-adapter",
        "review",
        timeout_s=5,
    ))

    assert result["ok"] is False
    assert result["dispatch_phase"] == "spawn_request_started"
    assert result.get("agent_id") is None


def test_invoke_exception_after_spawn_preserves_orchestrator_execution_id(monkeypatch):
    _enable(monkeypatch)
    state = {"calls": 0}

    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, _url, **_kwargs):
            state["calls"] += 1
            if state["calls"] == 1:
                return _FakeResp(201, {"execution_id": "ex-preserved"})
            raise RuntimeError("await transport failed")

    import httpx

    monkeypatch.setattr(httpx, "AsyncClient", lambda *args, **kwargs: _Client())
    result = _run(ha.invoke_host_adapter(
        "claude:host-adapter",
        "review",
        timeout_s=5,
    ))

    assert result["ok"] is False
    assert result["execution_id"] == "ex-preserved"
    assert result["agent_id"] == "ex-preserved"
    assert result["dispatch_phase"] == "spawned"
    assert "await transport failed" in result["error"]


def test_cancellation_after_spawn_propagates_and_child_is_runtime_bounded(monkeypatch):
    _enable(monkeypatch)
    state = {"calls": 0, "spawn_spec": None}

    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, _url, **kwargs):
            state["calls"] += 1
            if state["calls"] == 1:
                state["spawn_spec"] = kwargs["json"]
                return _FakeResp(201, {"agent_id": "ag-cancelled-await"})
            raise asyncio.CancelledError

    import httpx

    monkeypatch.setattr(httpx, "AsyncClient", lambda *args, **kwargs: _Client())
    with pytest.raises(asyncio.CancelledError):
        _run(ha.invoke_host_adapter(
            "claude:host-adapter",
            "review",
            timeout_s=5,
        ))

    # Cancellation never starts a fallback here. The orchestrator owns the
    # accepted child and its max-runtime backstop bounds an unpolled orphan.
    assert state["spawn_spec"]["max_runtime_ms"] == 35_000


def test_registry_reflects_availability(monkeypatch):
    """The registry codex/claude records flip available with the flag/CLI/bearer."""
    from src.mcp_handlers.support import inference_registry as reg

    _enable(monkeypatch)
    hosts = {h["host_id"]: h for h in reg.list_inference_hosts()}
    assert hosts["codex:host-adapter"]["available"] is True

    monkeypatch.delenv("UNITARES_HOST_ADAPTER_ENABLED", raising=False)
    hosts2 = {h["host_id"]: h for h in reg.list_inference_hosts(include_unconfigured=True)}
    assert hosts2["codex:host-adapter"]["available"] is False


def test_every_host_adapter_is_agent_callable(monkeypatch):
    """Availability is not callability.

    Reachability describes a routing contract and therefore does not flap with
    runtime readiness: every subscription-CLI adapter accepts a host_id from
    delegate_inference whether or not this install has the flag, the CLI, or
    the bearer token. Readiness is what `available` answers.
    """
    from src.mcp_handlers.support import inference_registry as reg

    for enabled in (True, False):
        if enabled:
            _enable(monkeypatch)
        else:
            monkeypatch.delenv("UNITARES_HOST_ADAPTER_ENABLED", raising=False)
        hosts = {h["host_id"]: h for h in reg.list_inference_hosts(include_unconfigured=True)}
        for host_id in (
            "codex:host-adapter", "claude:host-adapter", "antigravity:host-adapter",
        ):
            assert hosts[host_id]["accepts_host_id_from"] == ["delegate_inference", "consult"]
            assert hosts[host_id]["implementation_status"] == "active"

    # The synchronous hosts are the ones call_model can actually serve.
    hosts = {h["host_id"]: h for h in reg.list_inference_hosts(include_unconfigured=True)}
    assert hosts["ollama:local"]["accepts_host_id_from"] == ["call_model", "consult"]
    assert hosts["hf:router"]["accepts_host_id_from"] == ["call_model", "consult"]


def test_codex_model_request_is_passed_to_the_cli(monkeypatch):
    """A requested model must reach the CLI, not just the provenance record.

    `model_requested` was recorded while the command dropped it, so a caller
    who asked for a specific Codex model got the CLI default and an evidence
    trail claiming otherwise.
    """
    from src.mcp_handlers.support import host_adapter as ha

    _cli, shell_command, family = ha._HOST_COMMANDS["codex:host-adapter"]
    assert family == "openai_codex"
    assert '-m "$HA_MODEL"' in shell_command
    assert shell_command.count("--ignore-user-config") == 2
    assert shell_command.count("--ephemeral") == 2
    assert shell_command.count("--json") == 2
    # The deny-read profile, not the legacy whole-disk-read sandbox.
    assert "--sandbox" not in shell_command
    for index in range(1, ha.CODEX_LANE_OVERRIDE_COUNT + 1):
        assert shell_command.count(f'-c "$HA_CODEX_C{index}"') == 2
    assert shell_command.count("--skip-git-repo-check") == 2
    assert '"$HA_PYTHON" "$HA_CODEX_APP_SERVER_CLIENT"' in shell_command
    assert 'app_server_status" -ne 75' in shell_command


def test_codex_cli_env_var_is_named_for_its_own_host():
    """Recovery text must name the knob for the host that actually failed."""
    from src.mcp_handlers.support import host_adapter as ha

    assert ha.host_cli_env_var("codex:host-adapter") == "UNITARES_CODEX_CLI"
    assert ha.host_cli_env_var("claude:host-adapter") == "UNITARES_CLAUDE_CLI"
    assert ha.host_cli_env_var("nope") is None


def test_spawn_spec_passes_user_even_when_absent_from_our_environment(monkeypatch):
    """USER is set explicitly, not inherited.

    A service manager may hand the orchestrator a minimal environment — the
    reference launchd job gets HOME, LANG, PATH, SSH_AUTH_SOCK and nothing else.
    A CLI whose credential lookup keys on the username then reports itself
    logged out while HOME is correct and the credentials are on disk. Passing it
    explicitly is what makes the strong lanes work off this one host.
    """
    _enable(monkeypatch)
    monkeypatch.delenv("USER", raising=False)
    monkeypatch.setattr(ha.getpass, "getuser", lambda: "svcuser")

    state = _patch_httpx(monkeypatch, [
        _FakeResp(201, {"ok": True, "agent_id": "ag-user"}),
        _FakeResp(200, {"result": {"exit_status": 0, "output": ["done"]}}),
    ])

    _run(ha.invoke_host_adapter("codex:host-adapter", "hi", timeout_s=5))

    spawn_spec = state["calls"][0][1]["json"]
    assert spawn_spec["env"]["USER"] == "svcuser"


def test_spawn_spec_neutralises_console_api_credentials(monkeypatch):
    """The strong lanes are subscription-backed by construction, not by luck.

    The orchestrator merges the spawn env over its own inherited environment,
    and that environment is whatever shell bootstrapped the launchd job. On the
    reference host `.zshrc` exports ANTHROPIC_API_KEY, so the job inherited it
    at bootstrap while the plist never mentioned it -- invisible to
    `launchctl print`, whose environment block lists only plist-declared vars.

    The failure that caused was not a crash. The CLI preferred the key, spent
    metered API credit instead of the operator subscription, and once that
    balance ran out returned HTTP 400 "Credit balance is too low" as a bare
    exit 1 -- indistinguishable from the USER/"not logged in" bug, which is how
    it hid behind it. Blanking these in the spec is what makes the lane's
    billing a property of the code rather than of the operator's dotfiles.
    """
    _enable(monkeypatch)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-should-not-reach-the-child")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "should-not-reach-the-child")

    state = _patch_httpx(monkeypatch, [
        _FakeResp(201, {"ok": True, "agent_id": "ag-billing"}),
        _FakeResp(200, {"result": {"exit_status": 0, "output": ["done"]}}),
    ])

    _run(ha.invoke_host_adapter("claude:host-adapter", "hi", timeout_s=5))

    env = state["calls"][0][1]["json"]["env"]
    # Empty string, not absent: the orchestrator's /v1/agents contract validates
    # env as string => string, so Erlang's `false` (remove-the-variable) form is
    # rejected before it reaches Port.open.
    assert env["ANTHROPIC_API_KEY"] == ""
    assert env["ANTHROPIC_AUTH_TOKEN"] == ""
    assert env["OPENAI_API_KEY"] == ""
    assert env["XAI_API_KEY"] == ""
    assert env["CURSOR_API_KEY"] == ""


def test_codex_spawn_spec_enables_instrumented_client_and_records_selection(monkeypatch):
    _enable(monkeypatch)
    answer = {
        "schema": "unitares.terminal_answer.v1",
        "status": "complete",
        "answer": "done",
    }
    state = _patch_httpx(monkeypatch, [
        _FakeResp(201, {"execution_id": "ex-instrumented"}),
        _FakeResp(200, {"result": {"exit_status": 0, "output": [json.dumps({
            "schema": "unitares.codex_app_server_result.v1",
            "text": json.dumps(answer),
            "model_selected": "gpt-5.6-sol",
            "model_effective": "gpt-5.6-sol",
            "model_used": "gpt-5.6-sol",
            "models_used": ["gpt-5.6-sol"],
            "model_provider": "openai",
            "model_reroutes": [],
            "model_reporting_status": "reported_by_app_server",
            "provider_usage": {},
            "tokens_used": 0,
            "finish_reason": "completed",
            "warnings": [],
            "errors": [],
        })]}}),
    ])

    result = _run(ha.invoke_host_adapter(
        "codex:host-adapter",
        "answer",
        timeout_s=5,
        model="gpt-5.6-sol",
    ))

    spawn_spec = state["calls"][0][1]["json"]
    assert spawn_spec["env"]["HA_CODEX_APP_SERVER"] == "1"
    assert spawn_spec["env"]["HA_PYTHON"] == ha.sys.executable
    assert spawn_spec["env"]["HA_CODEX_APP_SERVER_CLIENT"].endswith(
        "codex_app_server_client.py"
    )
    assert result["provenance"]["model_selection_source"] == "caller"
    assert result["provenance"]["model_used"] == "gpt-5.6-sol"
    assert result["provenance"]["codex_transport"] == "app_server"


def test_current_username_falls_back_to_env_when_lookup_raises(monkeypatch):
    """A uid with no password-database entry is pathological, not a crash."""
    monkeypatch.setattr(ha.getpass, "getuser", _raise_lookup_error)
    monkeypatch.setenv("USER", "fallback")
    assert ha._current_username() == "fallback"

    monkeypatch.delenv("USER", raising=False)
    assert ha._current_username() == ""


def _raise_lookup_error():
    raise KeyError("no such uid")


def _agy_envelope(**fields):
    return json.dumps({"schema": "unitares.antigravity_cli_result.v1", **fields})


def test_antigravity_runs_through_its_client_not_a_bare_shell(monkeypatch):
    """agy needs an empty workspace, an allowlisted env and resume-on-stall,
    none of which a bare `exec agy` can give it; the client owns all three."""
    cli, shell_command, family = ha._HOST_COMMANDS["antigravity:host-adapter"]
    assert (cli, family) == ("agy", "google_antigravity")
    assert shell_command == 'exec "$HA_PYTHON" "$HA_ANTIGRAVITY_CLIENT" </dev/null'
    assert ha.host_cli_env_var("antigravity:host-adapter") == "UNITARES_ANTIGRAVITY_CLI"


def test_resolve_antigravity_cli_from_operator_override(monkeypatch):
    monkeypatch.setenv("UNITARES_ANTIGRAVITY_CLI", "/opt/operator/bin/agy")
    monkeypatch.setattr(ha, "_is_executable", lambda path: path == "/opt/operator/bin/agy")
    assert ha.resolve_host_cli("antigravity:host-adapter") == "/opt/operator/bin/agy"


def test_invoke_antigravity_happy_path(monkeypatch):
    _enable(monkeypatch)
    answer = {"schema": "unitares.terminal_answer.v1", "status": "complete", "answer": "hi"}
    state = _patch_httpx(monkeypatch, [
        _FakeResp(201, {"execution_id": "ex-agy"}),
        _FakeResp(200, {"result": {"exit_status": 0, "output": [
            "some stderr noise",
            _agy_envelope(status="SUCCESS", response=json.dumps(answer) + "\n",
                          usage={"total_tokens": 42}, conversation_id="c-1",
                          exit_status=0, resumes={"denied": 1}),
        ]}}),
    ])
    r = _run(ha.invoke_host_adapter("antigravity:host-adapter", "q", timeout_s=77))

    env = state["calls"][0][1]["json"]["env"]
    assert env["HA_ANTIGRAVITY_CLIENT"].endswith("antigravity_cli_client.py")
    # The client's deadline lands before the await window closes.
    assert env["HA_TIMEOUT_S"] == str(77 - 15)
    assert env["HA_PROMPT"].startswith("q")
    assert r["ok"] is True and r["text"] == "hi"
    prov = r["provenance"]
    assert prov["model_family"] == "google_antigravity"
    assert prov["tokens_used"] == 42
    assert prov["model_used"] is None
    assert prov["antigravity_resumes"] == {"denied": 1}
    assert prov["provider_thread_id"] == "c-1"
    # No pin in the envelope (an older client): nothing to credit.
    assert prov["model_reporting_status"] == "unavailable_from_antigravity_json"


@pytest.mark.parametrize("fields, requested, status", [
    ({"status": "SUCCESS", "model_pinned": "gemini-4-neon-high"},
     "gemini-4-neon-high", "pinned_model_accepted"),
    # A fallback to agy's unnamed default carries no pin.
    ({"status": "SUCCESS", "model_pinned": None}, None, "unavailable_from_antigravity_json"),
    ({"status": "ERROR", "model_pinned": "gemini-4-neon-high", "error": "quota"},
     "gemini-4-neon-high", "unavailable_from_antigravity_json"),
])
def test_antigravity_credits_only_a_pin_a_completed_run_kept(fields, requested, status):
    answer = {"schema": "unitares.terminal_answer.v1", "status": "complete", "answer": "hi"}
    _, meta = ha._extract_antigravity_result(
        [_agy_envelope(response=json.dumps(answer), **fields)])
    assert meta.get("model_requested") == requested
    assert meta["model_reporting_status"] == status
    assert meta["model_used"] is None and meta["models_used"] == []


def test_invoke_antigravity_client_error_fails_even_on_a_valid_envelope(monkeypatch):
    """The client reports an unrecovered stall as an error; a stale answer in
    the response must not be delivered as if the turn had completed."""
    _enable(monkeypatch)
    answer = {"schema": "unitares.terminal_answer.v1", "status": "complete", "answer": "x"}
    _patch_httpx(monkeypatch, [
        _FakeResp(201, {"execution_id": "ex-agy"}),
        _FakeResp(200, {"result": {"exit_status": 0, "output": [
            _agy_envelope(status="ERROR", response=json.dumps(answer),
                          error="output limit not recovered after 1 resume(s)"),
        ]}}),
    ])
    r = _run(ha.invoke_host_adapter("antigravity:host-adapter", "q", timeout_s=5))
    assert r["ok"] is False
    assert r["error"] == "Antigravity CLI reported: output limit not recovered after 1 resume(s)"


@pytest.mark.parametrize("answer, exit_status", [
    # agy said SUCCESS, but the model's answer was not complete.
    ({"schema": "unitares.terminal_answer.v1", "status": "incomplete", "answer": "x"}, 0),
    # A complete answer from a command that still exited nonzero.
    ({"schema": "unitares.terminal_answer.v1", "status": "complete", "answer": "x"}, 1),
])
def test_invoke_antigravity_failed_delivery_never_credits_its_pin(monkeypatch, answer, exit_status):
    _enable(monkeypatch)
    _patch_httpx(monkeypatch, [
        _FakeResp(201, {"execution_id": "ex-agy"}),
        _FakeResp(200, {"result": {"exit_status": exit_status, "output": [
            _agy_envelope(status="SUCCESS", response=json.dumps(answer),
                          model_pinned="gemini-4-neon-high"),
        ]}}),
    ])
    r = _run(ha.invoke_host_adapter("antigravity:host-adapter", "q", timeout_s=5))
    assert r["ok"] is False
    assert r["provenance"]["model_reporting_status"] == "unavailable_from_antigravity_json"


def test_invoke_antigravity_complete_answer_credits_its_pin(monkeypatch):
    _enable(monkeypatch)
    answer = {"schema": "unitares.terminal_answer.v1", "status": "complete", "answer": "hi"}
    _patch_httpx(monkeypatch, [
        _FakeResp(201, {"execution_id": "ex-agy"}),
        _FakeResp(200, {"result": {"exit_status": 0, "output": [
            _agy_envelope(status="SUCCESS", response=json.dumps(answer),
                          model_pinned="gemini-4-neon-high"),
        ]}}),
    ])
    r = _run(ha.invoke_host_adapter("antigravity:host-adapter", "q", timeout_s=5))
    assert r["ok"] is True
    assert r["provenance"]["model_requested"] == "gemini-4-neon-high"
    assert r["provenance"]["model_reporting_status"] == "pinned_model_accepted"
    assert r["provenance"]["model_substitution_status"] == "unobservable"


def test_invoke_antigravity_without_an_envelope_fails_closed(monkeypatch):
    _enable(monkeypatch)
    _patch_httpx(monkeypatch, [
        _FakeResp(201, {"execution_id": "ex-agy"}),
        _FakeResp(200, {"result": {"exit_status": 0, "output": ["Traceback ..."]}}),
    ])
    r = _run(ha.invoke_host_adapter("antigravity:host-adapter", "q", timeout_s=5))
    assert r["ok"] is False
    assert r["status"] == "malformed"


def test_disabled_hosts_switch_off_one_host_and_keep_the_rest(monkeypatch):
    """A suspended provider account still has a working CLI, so availability
    probing cannot see it; the operator names it instead."""
    _enable(monkeypatch)
    monkeypatch.setenv("UNITARES_HOST_ADAPTER_DISABLED_HOSTS", " Codex ")
    assert ha.host_adapter_disabled_hosts() == frozenset({"codex:host-adapter"})
    assert ha.host_adapter_available("codex:host-adapter") is False
    assert ha.host_adapter_available("claude:host-adapter") is True
    assert ha.host_adapter_available("antigravity:host-adapter") is True

    state = _patch_httpx(monkeypatch, [])
    r = _run(ha.invoke_host_adapter("codex:host-adapter", "q", timeout_s=5))
    assert r["ok"] is False
    assert r["dispatch_phase"] == "preflight"
    assert "UNITARES_HOST_ADAPTER_DISABLED_HOSTS" in r["error"]
    assert state["calls"] == []


def test_disabled_hosts_accept_family_aliases_and_log_unknown_names(monkeypatch, caplog):
    """A typo must not silently leave the lane it meant to switch off running."""
    monkeypatch.setenv("UNITARES_HOST_ADAPTER_DISABLED_HOSTS", "agy, OpenAI, nope, gemini")
    monkeypatch.setattr(ha, "_WARNED_UNKNOWN_DISABLED", set())
    with caplog.at_level("WARNING"):
        assert ha.host_adapter_disabled_hosts() == frozenset(
            {"antigravity:host-adapter", "codex:host-adapter"}
        )
        ha.host_adapter_disabled_hosts()
    assert caplog.text.count("unknown host 'nope'") == 1  # once, not per probe
    # "gemini" names the external dialectic reviewer elsewhere, never this host.
    assert "unknown host 'gemini'" in caplog.text


@pytest.mark.parametrize(
    ("timeout_s", "client_s"), [(5, 1), (20, 12), (40, 30), (60, 45), (420, 405)]
)
def test_the_agy_client_deadline_leaves_a_short_budget_usable(timeout_s, client_s):
    assert ha._client_deadline_s(timeout_s) == client_s


def test_a_provider_cooldown_makes_the_host_unavailable_and_is_listed(monkeypatch):
    """A usage-limited account still has a working CLI; the cooldown is what
    takes it out of rotation, and the registry says why and until when."""
    from src.mcp_handlers.support import host_availability, inference_registry as reg

    _enable(monkeypatch)
    assert ha.host_adapter_available("codex:host-adapter") is True
    host_availability.record_unavailable(
        "codex:host-adapter", {"reason": "quota", "stated_reset": None})
    assert ha.host_adapter_available("codex:host-adapter") is False
    assert ha.host_adapter_available("claude:host-adapter") is True
    hosts = {h["host_id"]: h for h in reg.list_inference_hosts()}
    assert hosts["codex:host-adapter"]["available"] is False
    assert hosts["codex:host-adapter"]["cooldown"]["reason"] == "quota"
    assert hosts["claude:host-adapter"]["cooldown"] is None


def test_codex_spawn_env_carries_the_lane_overrides(monkeypatch):
    """The exec fallback's -c slots are filled from the same list the
    app-server client uses, so both paths run under the deny-read profile."""
    from src.mcp_handlers.support.codex_app_server_client import lane_config_overrides

    _enable(monkeypatch)
    state = _patch_httpx(monkeypatch, [
        _FakeResp(201, {"ok": True, "agent_id": "ag-codex-profile"}),
        _FakeResp(200, {"result": {"exit_status": 0, "output": ["done"]}}),
    ])

    _run(ha.invoke_host_adapter("codex:host-adapter", "hi", timeout_s=5))

    env = state["calls"][0][1]["json"]["env"]
    profile = env["HA_CODEX_C1"].split('"')[1]
    expected = lane_config_overrides(env["HA_CLI"], profile)
    assert [env[f"HA_CODEX_C{i}"] for i in range(1, len(expected) + 1)] == expected


def test_a_sandbox_other_than_read_only_is_refused_before_spawn(monkeypatch):
    _enable(monkeypatch)
    state = _patch_httpx(monkeypatch, [])
    result = _run(ha.invoke_host_adapter("codex:host-adapter", "hi", timeout_s=5, sandbox="workspace-write"))
    assert result["ok"] is False
    assert result["dispatch_phase"] == "preflight"
    assert "read-only" in result["error"]
    assert state["calls"] == []


def test_codex_exec_fallback_runs_in_an_empty_directory_it_removes():
    """No project .codex/config.toml or instructions can load from an empty
    directory outside any repository."""
    shell_command = ha._HOST_COMMANDS["codex:host-adapter"][1]
    assert shell_command.count('mktemp -d "${TMPDIR:-/tmp}/unitares-codex-lane-XXXXXX"') == 2
    assert shell_command.count('cd "$ha_dir" || exit 1') == 2
    assert shell_command.count('rmdir "$ha_dir"') == 2


def test_codex_refuses_when_administrator_config_exists(monkeypatch):
    _enable(monkeypatch)
    monkeypatch.setattr(ha, "codex_admin_config_conflict", lambda: "/etc/codex/managed_config.toml")
    state = _patch_httpx(monkeypatch, [])
    result = _run(ha.invoke_host_adapter("codex:host-adapter", "hi", timeout_s=5))
    assert result["ok"] is False and result["dispatch_phase"] == "preflight"
    assert "/etc/codex/managed_config.toml" in result["error"]
    assert state["calls"] == []


def test_codex_refuses_when_the_cli_does_not_enforce_the_profile(monkeypatch):
    _enable(monkeypatch)
    monkeypatch.setattr(ha, "codex_confinement_verified", lambda cli: False)
    state = _patch_httpx(monkeypatch, [])
    result = _run(ha.invoke_host_adapter("codex:host-adapter", "hi", timeout_s=5))
    assert result["ok"] is False and result["dispatch_phase"] == "preflight"
    assert "does not enforce" in result["error"]
    assert state["calls"] == []


def test_stalled_codex_probe_is_clipped_to_the_call_deadline(monkeypatch):
    """A cold sandbox probe cannot hold the call past its deadline (#2943)."""
    import threading
    import time

    _enable(monkeypatch)
    release = threading.Event()

    def stalled_probe(_cli):
        release.wait(5)
        return True

    monkeypatch.setattr(ha, "codex_confinement_verified", stalled_probe)
    state = _patch_httpx(monkeypatch, [])
    elapsed = {}

    async def call():
        started = time.monotonic()
        try:
            return await ha.invoke_host_adapter(
                "codex:host-adapter", "hi", timeout_s=5, deadline=started + 0.2)
        finally:
            # Timed inside the loop: the loop's shutdown still joins the
            # uncancellable probe thread, which the release below ends.
            elapsed["s"] = time.monotonic() - started
            release.set()

    result = _run(call())
    assert elapsed["s"] < 2
    assert result["ok"] is False and result["dispatch_phase"] == "preflight"
    assert "sandbox probe" in result["error"]
    assert state["calls"] == []


def _claude_answer_output():
    return [json.dumps({
        "subtype": "success",
        "result": json.dumps({
            "schema": "unitares.terminal_answer.v1",
            "status": "complete",
            "answer": "ANSWER",
        }),
    })]


def test_profiles_send_only_the_profile_and_its_variables(monkeypatch):
    _enable(monkeypatch)
    monkeypatch.setenv("UNITARES_ORCHESTRATOR_PROFILES", "1")
    state = _patch_httpx(monkeypatch, [
        _FakeResp(201, {"execution_id": "ex-p"}),
        _FakeResp(200, {"result": {"exit_status": 0, "output": _claude_answer_output()}}),
    ])

    r = _run(ha.invoke_host_adapter(
        "claude:host-adapter", "review this", timeout_s=240, model="claude-sonnet-4-5"))

    body = state["calls"][0][1]["json"]
    assert set(body) == {"profile", "vars"}
    assert body["profile"] == "host.claude"
    assert set(body["vars"]) == {"HA_PROMPT", "HA_MODEL", "HA_TIMEOUT_S"}
    assert body["vars"]["HA_PROMPT"].startswith("review this\n\n")
    assert "unitares.terminal_answer.v1" in body["vars"]["HA_PROMPT"]
    assert body["vars"]["HA_MODEL"] == "claude-sonnet-4-5"
    assert body["vars"]["HA_TIMEOUT_S"] == str(ha._client_deadline_s(240))
    assert r["ok"] is True and r["text"] == "ANSWER"
    assert r["provenance"]["launch_profile"] == "host.claude"


@pytest.mark.parametrize("host_id, profile, timed", [
    ("codex:host-adapter", "host.codex", False),
    ("antigravity:host-adapter", "host.antigravity", True),
])
def test_each_host_names_its_profile(monkeypatch, host_id, profile, timed):
    _enable(monkeypatch)
    monkeypatch.setenv("UNITARES_ORCHESTRATOR_PROFILES", "1")
    state = _patch_httpx(monkeypatch, [_FakeResp(409, {"error": "stop here"})])

    _run(ha.invoke_host_adapter(host_id, "hi", timeout_s=60))

    body = state["calls"][0][1]["json"]
    assert body["profile"] == profile
    # No model chosen: the variable is left out rather than sent empty, which
    # the profile's pattern would refuse.
    assert "HA_MODEL" not in body["vars"]
    assert ("HA_TIMEOUT_S" in body["vars"]) is timed


def test_a_profile_timeout_stays_within_its_pattern(monkeypatch):
    request = ha._profile_request("claude:host-adapter", "hi", timeout_s=5000, model=None)
    assert request["vars"]["HA_TIMEOUT_S"] == "999"


def test_a_refused_profile_spawn_is_the_result(monkeypatch):
    _enable(monkeypatch)
    monkeypatch.setenv("UNITARES_ORCHESTRATOR_PROFILES", "1")
    state = _patch_httpx(monkeypatch, [
        _FakeResp(422, {"error": "profile host.claude is unconfigured"}),
    ])

    r = _run(ha.invoke_host_adapter("claude:host-adapter", "hi", timeout_s=60))

    assert r["ok"] is False
    assert r["dispatch_phase"] == "spawn_rejected"
    assert "unconfigured" in r["error"]
    # One request: nothing is retried as a raw spawn.
    assert len(state["calls"]) == 1
    assert r["provenance"]["launch_profile"] == "host.claude"


def test_profiles_refuse_a_working_directory(monkeypatch):
    _enable(monkeypatch)
    monkeypatch.setenv("UNITARES_ORCHESTRATOR_PROFILES", "1")
    state = _patch_httpx(monkeypatch, [])

    r = _run(ha.invoke_host_adapter("claude:host-adapter", "hi", timeout_s=60, cd="/srv"))

    assert r["ok"] is False and r["dispatch_phase"] == "preflight"
    assert "working directory" in r["error"]
    assert state["calls"] == []


def test_without_the_switch_the_raw_spec_is_sent(monkeypatch):
    _enable(monkeypatch)
    state = _patch_httpx(monkeypatch, [
        _FakeResp(201, {"execution_id": "ex-r"}),
        _FakeResp(200, {"result": {"exit_status": 0, "output": _claude_answer_output()}}),
    ])

    r = _run(ha.invoke_host_adapter("claude:host-adapter", "hi", timeout_s=60))

    body = state["calls"][0][1]["json"]
    assert body["cmd"] == "/bin/sh" and "profile" not in body
    assert r["provenance"]["launch_profile"] is None


def test_host_profiles_match_the_generator():
    """Each adapter names a profile the generator writes, and sends only the
    variables that profile declares."""
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "scripts" / "ops" / "orchestrator-profiles.py"
    spec = importlib.util.spec_from_file_location("orchestrator_profiles", path)
    generator = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(generator)
    document = generator.build_profiles(
        repo_root="/opt/unitares", python="/usr/bin/python3", user="op",
        claude_cli="/usr/bin/claude", codex_cli="/usr/bin/codex",
        antigravity_cli="/usr/bin/agy", hermes_cli="/usr/bin/hermes",
        muse_cli="/usr/bin/muse", grok_cli="/usr/bin/python3",
        opencode_cli="/usr/bin/opencode")

    for host_id, name in ha._HOST_PROFILES.items():
        declared = document["profiles"][name]["vars"]
        request = ha._profile_request(host_id, "hi", timeout_s=60, model="some-model")
        assert set(request["vars"]) <= set(declared), host_id
        for variable, value in request["vars"].items():
            rule = declared[variable]
            assert len(value.encode()) <= rule["max_bytes"], variable
            if "pattern" in rule:
                assert re.fullmatch(rule["pattern"], value), variable
        assert {v for v, rule in declared.items() if rule.get("required")} <= set(request["vars"])


def test_claude_reporting_status_and_model_substitution_classification():
    ans = json.dumps({
        "schema": "unitares.terminal_answer.v1",
        "status": "complete",
        "answer": "ok",
    })
    single_claude = [json.dumps({
        "subtype": "success",
        "result": ans,
        "usage": {"input_tokens": 3, "output_tokens": 4},
        "modelUsage": {"claude-opus-5-5": {"inputTokens": 3, "outputTokens": 4}},
    })]
    _, meta = ha.extract_cli_result(single_claude, family="anthropic_claude")
    assert meta["model_reporting_status"] == "reported_by_claude_json"

    _, empty_meta = ha.extract_cli_result(
        [json.dumps({"subtype": "success", "result": ans, "modelUsage": {}})],
        family="anthropic_claude",
    )
    assert empty_meta["model_reporting_status"] == "unavailable_from_claude_json"

    _, bad_meta = ha.extract_cli_result(["not json"], family="anthropic_claude")
    assert bad_meta["model_reporting_status"] == "unavailable_from_unparseable_claude_output"

    # Requested Opus 5.6, provider served Opus 5.5 -> observed_mismatch + warning
    mismatch = ha._terminal_result(
        "claude:host-adapter",
        "anthropic_claude",
        single_claude,
        0,
        provenance={"model_requested": "claude-opus-5-6"},
        started=0.0,
        execution_id="ex-sub",
    )
    assert mismatch["ok"] is True
    assert mismatch["provenance"]["model_substitution_status"] == "observed_mismatch"
    assert any(
        "Requested model 'claude-opus-5-6' differed" in w
        for w in mismatch["provenance"]["warnings"]
    )

    # Exact match -> none_observed, no extra warning
    matched = ha._terminal_result(
        "claude:host-adapter",
        "anthropic_claude",
        single_claude,
        0,
        provenance={"model_requested": "claude-opus-5-5"},
        started=0.0,
        execution_id="ex-match",
    )
    assert matched["provenance"]["model_substitution_status"] == "none_observed"
    assert matched["provenance"]["warnings"] == []

    # Multi-model alongside requested -> multi_model_with_requested
    multi_claude = [json.dumps({
        "subtype": "success",
        "result": ans,
        "modelUsage": {
            "claude-opus-5-6": {"inputTokens": 10, "outputTokens": 20},
            "claude-haiku-5-5": {"inputTokens": 2, "outputTokens": 3},
        },
    })]
    multi = ha._terminal_result(
        "claude:host-adapter",
        "anthropic_claude",
        multi_claude,
        0,
        provenance={"model_requested": "claude-opus-5-6"},
        started=0.0,
        execution_id="ex-multi",
    )
    assert multi["provenance"]["model_substitution_status"] == "multi_model_with_requested"

    # Dated suffix variant, context bracket '[1m]', & coarse CLI aliases ('opus', 'fable')
    assert ha.classify_model_substitution(
        model_requested="claude-opus-5-5",
        model_used="claude-opus-5-5-20261001",
        models_used=["claude-opus-5-5-20261001"],
    ) == ("none_observed", None)
    # Two *different* explicit dated snapshots must report observed_mismatch
    assert ha.classify_model_substitution(
        model_requested="claude-opus-5-5-20261001",
        model_used="claude-opus-5-5-20261101",
        models_used=["claude-opus-5-5-20261101"],
    )[0] == "observed_mismatch"
    assert ha.classify_model_substitution(
        model_requested="claude-opus-5-6[1m]",
        model_used="claude-opus-5-6",
        models_used=["claude-opus-5-6"],
    ) == ("none_observed", None)
    assert ha.classify_model_substitution(
        model_requested="opus[1m]",
        model_used="claude-opus-5-6-20261101",
        models_used=["claude-opus-5-6-20261101"],
    ) == ("alias_resolved", None)
    assert ha.classify_model_substitution(
        model_requested="fable",
        model_used="claude-fable-5-2",
        models_used=["claude-fable-5-2"],
    ) == ("alias_resolved", None)
    assert ha.classify_model_substitution(
        model_requested="opus",
        model_used="claude-opus-5-5-20261001",
        models_used=["claude-opus-5-5-20261001"],
    ) == ("alias_resolved", None)
    assert ha.classify_model_substitution(
        model_requested="opus",
        model_used="claude-sonnet-4-5-20250929",
        models_used=["claude-sonnet-4-5-20250929"],
    )[0] == "observed_mismatch"

    # Duplicate reported IDs deduplicate cleanly; selected vs effective mismatch catches empty models_used
    assert ha.classify_model_substitution(
        model_requested="gpt-5.6-sol",
        models_used=["gpt-5.6-sol", "gpt-5.6-sol"],
    ) == ("none_observed", None)
    assert ha.classify_model_substitution(
        model_requested=None,
        models_used=[],
        model_selected="gpt-5.6-sol",
        model_effective="gpt-5.6-terra",
    )[0] == "observed_mismatch"

    # Explicit reroute + unobservable checks
    assert ha.classify_model_substitution(
        model_requested="gpt-5.6-sol",
        model_used="gpt-5.6-terra",
        models_used=["gpt-5.6-terra"],
        model_reroutes=[{"fromModel": "gpt-5.6-sol", "toModel": "gpt-5.6-terra"}],
    )[0] == "observed_reroute"
    assert ha.classify_model_substitution(
        model_requested="gemini-4-neon-high",
        model_used=None,
        models_used=[],
    ) == ("unobservable", None)


@pytest.mark.parametrize("model", ["", "claude-opus-5-5"])
def test_claude_shell_command_runs_confined_in_a_fresh_empty_directory(tmp_path, model):
    import os
    import subprocess

    from src.mcp_handlers.support.host_adapter import claude_shell_command

    cli = tmp_path / "claude"
    cli.write_text('#!/bin/sh\npwd\nls -A | wc -l\nprintf "%s\\n" "$@"\nexit 7\n')
    cli.chmod(0o755)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    proc = subprocess.run(
        ["/bin/sh", "-c", claude_shell_command("XX")], cwd=tmp_path, capture_output=True, text=True,
        env={"PATH": os.environ["PATH"], "TMPDIR": str(scratch), "XX_CLI": str(cli),
             "XX_PROMPT": 'a "$HOME" b', "XX_MODEL": model},
    )
    where, entries, *argv = proc.stdout.splitlines()
    assert proc.returncode == 7
    assert os.path.realpath(where).startswith(os.path.realpath(scratch) + os.sep)
    assert int(entries) == 0 and list(scratch.iterdir()) == []
    assert argv[:4] == ["--safe-mode", "--restricted", "-p", 'a "$HOME" b']
    assert argv[4:6] == ["--tools", ""]
    assert argv[-2:] == (["--model", model] if model else ["--output-format", "json"])
