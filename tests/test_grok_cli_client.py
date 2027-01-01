"""Tests for grok_cli_client.py and grok:host-adapter wiring."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import types

from src import inference_config as ic
from src.mcp_handlers.schemas.core import ConsultParams
from src.mcp_handlers.support import consultation as co
from src.mcp_handlers.support import grok_cli_client as gc
from src.mcp_handlers.support import host_adapter as ha
from src.mcp_handlers.support import inference_registry as reg


class _Result:
    status = "finished"
    result = json.dumps({
        "schema": "unitares.terminal_answer.v1",
        "status": "complete",
        "answer": "ok",
    })
    model = "grok-4.7"
    agent_id = "agent-1"


class _Agent:
    @staticmethod
    def prompt(prompt, options):
        assert options.tools == []
        assert "Do not run commands" in prompt
        return _Result()


class _Options:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


class _Local:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


def test_grok_client_uses_sdk_with_no_tools(monkeypatch):
    fake = types.ModuleType("cursor_sdk")
    fake.Agent = _Agent
    fake.AgentOptions = _Options
    fake.LocalAgentOptions = _Local
    monkeypatch.setitem(sys.modules, "cursor_sdk", fake)
    out, err = io.StringIO(), io.StringIO()
    rc = gc.run({"HA_PROMPT": "advise", "HA_MODEL": "grok-4.7"}, out=out, err=err)
    assert rc == 0, err.getvalue()
    envelope = json.loads(out.getvalue())
    assert envelope["status"] == "SUCCESS"
    assert envelope["model"] == "grok-4.7"
    assert "ok" in envelope["response"]


def test_grok_client_does_not_invent_a_served_model(monkeypatch):
    class _NoModel(_Result):
        model = None

    class _AgentNoModel:
        @staticmethod
        def prompt(prompt, options):
            return _NoModel()

    fake = types.ModuleType("cursor_sdk")
    fake.Agent = _AgentNoModel
    fake.AgentOptions = _Options
    fake.LocalAgentOptions = _Local
    monkeypatch.setitem(sys.modules, "cursor_sdk", fake)
    out, err = io.StringIO(), io.StringIO()
    rc = gc.run({"HA_PROMPT": "advise", "HA_MODEL": "grok-4.7"}, out=out, err=err)
    assert rc == 0, err.getvalue()
    envelope = json.loads(out.getvalue())
    assert envelope["status"] == "SUCCESS"
    assert envelope["model"] is None


def test_grok_client_ignores_cursor_api_key(monkeypatch):
    seen = {}

    class _AgentKey:
        @staticmethod
        def prompt(prompt, options):
            seen["api_key"] = "api_key" in options.__dict__
            seen["environ"] = os.environ.get("CURSOR_API_KEY")
            return _Result()

    fake = types.ModuleType("cursor_sdk")
    fake.Agent = _AgentKey
    fake.AgentOptions = _Options
    fake.LocalAgentOptions = _Local
    monkeypatch.setitem(sys.modules, "cursor_sdk", fake)
    out, err = io.StringIO(), io.StringIO()
    monkeypatch.setenv("CURSOR_API_KEY", "cursor_should_not_be_used")
    rc = gc.run({
        "HA_PROMPT": "advise",
        "HA_MODEL": "grok-4.7",
        "CURSOR_API_KEY": "cursor_should_not_be_used",
    }, out=out, err=err)
    assert rc == 0, err.getvalue()
    assert seen["api_key"] is False
    assert seen["environ"] is None
    assert os.environ.get("CURSOR_API_KEY") == "cursor_should_not_be_used"


def test_grok_client_times_out(monkeypatch):
    class _Slow:
        @staticmethod
        def prompt(prompt, options):
            import time
            time.sleep(2)
            return _Result()

    fake = types.ModuleType("cursor_sdk")
    fake.Agent = _Slow
    fake.AgentOptions = _Options
    fake.LocalAgentOptions = _Local
    monkeypatch.setitem(sys.modules, "cursor_sdk", fake)
    monkeypatch.setenv("CURSOR_API_KEY", "cursor_should_stay_stripped_on_timeout")
    saved = dict(os.environ)
    out, err = io.StringIO(), io.StringIO()
    try:
        rc = gc.run({"HA_PROMPT": "advise", "HA_TIMEOUT_S": "1"}, out=out, err=err)
        assert rc == 124
        envelope = json.loads(out.getvalue())
        assert envelope["status"] == "ERROR"
        assert envelope["model"] is None
        assert "timed out" in envelope["error"]
        assert os.environ.get("CURSOR_API_KEY") is None
    finally:
        os.environ.clear()
        os.environ.update(saved)


def test_grok_client_keeps_a_result_that_finishes_as_the_budget_expires(monkeypatch):
    class _FinishesOnTimeout:
        @staticmethod
        def prompt(prompt, options):
            return _Result()

    fake = types.ModuleType("cursor_sdk")
    fake.Agent = _FinishesOnTimeout
    fake.AgentOptions = _Options
    fake.LocalAgentOptions = _Local
    monkeypatch.setitem(sys.modules, "cursor_sdk", fake)

    class _DoneFuture:
        def result(self, timeout=None):
            if timeout is not None:
                raise gc.concurrent.futures.TimeoutError()
            return _Result()

        def done(self):
            return True

        def exception(self):
            return None

    class _Pool:
        def submit(self, *_args, **_kwargs):
            return _DoneFuture()

        def shutdown(self, wait=True, cancel_futures=False):
            return None

    monkeypatch.setattr(gc.concurrent.futures, "ThreadPoolExecutor", lambda max_workers=1: _Pool())
    out, err = io.StringIO(), io.StringIO()
    rc = gc.run({"HA_PROMPT": "advise", "HA_TIMEOUT_S": "1"}, out=out, err=err)
    assert rc == 0, err.getvalue()
    envelope = json.loads(out.getvalue())
    assert envelope["status"] == "SUCCESS"


def test_timed_out_grok_probe_is_retried_on_resolve(monkeypatch):
    calls = {"count": 0}

    def _probe(*_args, **_kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            raise subprocess.TimeoutExpired(cmd="python", timeout=4)
        return types.SimpleNamespace(returncode=0)

    monkeypatch.delenv("UNITARES_GROK_CLI", raising=False)
    monkeypatch.setattr(subprocess, "run", _probe)
    ha._GROK_SDK_PROBE_CACHE.clear()
    assert ha.grok_sdk_available() is False
    assert ha.grok_sdk_probe_timed_out() is True
    assert ha.grok_sdk_available() is False
    assert calls["count"] == 1
    assert ha.resolve_host_cli("grok:host-adapter") is None
    assert calls["count"] == 1
    assert ha.resolve_host_cli("grok:host-adapter", retry_timeout=True) == os.path.abspath(
        sys.executable
    )
    assert calls["count"] == 2
    assert ha.grok_sdk_probe_timed_out() is False


def test_grok_client_refuses_a_result_that_used_tools(monkeypatch):
    class _ToolResult(_Result):
        tool_calls = [{"name": "Shell"}]

    class _AgentTools:
        @staticmethod
        def prompt(prompt, options):
            return _ToolResult()

    fake = types.ModuleType("cursor_sdk")
    fake.Agent = _AgentTools
    fake.AgentOptions = _Options
    fake.LocalAgentOptions = _Local
    monkeypatch.setitem(sys.modules, "cursor_sdk", fake)
    out, err = io.StringIO(), io.StringIO()
    rc = gc.run({"HA_PROMPT": "advise", "HA_MODEL": "grok-4.7"}, out=out, err=err)
    assert rc == 1
    envelope = json.loads(out.getvalue())
    assert envelope["status"] == "ERROR"
    assert "tool" in envelope["error"]


def test_direct_mode_does_not_require_grok_cli_when_profiles_flag_is_set(monkeypatch):
    monkeypatch.delenv("UNITARES_GROK_CLI", raising=False)
    monkeypatch.setenv("UNITARES_ORCHESTRATOR_PROFILES", "1")
    monkeypatch.setattr(ha.direct_runner, "runs_directly", lambda: True)
    monkeypatch.setattr(ha, "grok_sdk_available", lambda *args, **kwargs: True)
    ha._GROK_SDK_PROBE_CACHE.clear()
    assert ha.resolve_host_cli("grok:host-adapter") == os.path.abspath(sys.executable)


def test_profile_mode_requires_grok_cli_override(monkeypatch):
    monkeypatch.delenv("UNITARES_GROK_CLI", raising=False)
    monkeypatch.setenv("UNITARES_ORCHESTRATOR_PROFILES", "1")
    monkeypatch.setattr(ha.direct_runner, "runs_directly", lambda: False)
    monkeypatch.setenv("UNITARES_HOST_ADAPTER_ENABLED", "1")
    ha._GROK_SDK_PROBE_CACHE.clear()
    assert ha.resolve_host_cli("grok:host-adapter") is None

    async def _invoke():
        return await ha.invoke_host_adapter("grok:host-adapter", "advise", timeout_s=5)

    import asyncio
    result = asyncio.run(_invoke())
    assert result["ok"] is False
    assert "UNITARES_GROK_CLI" in result["error"]
    assert "host.grok" in result["error"]


def test_grok_override_must_be_absolute(monkeypatch):
    monkeypatch.setenv("UNITARES_GROK_CLI", "relative/python")
    monkeypatch.setenv("UNITARES_HOST_ADAPTER_ENABLED", "1")
    ha._GROK_SDK_PROBE_CACHE.clear()
    assert ha.resolve_host_cli("grok:host-adapter") is None

    async def _invoke():
        return await ha.invoke_host_adapter("grok:host-adapter", "advise", timeout_s=5)

    import asyncio
    result = asyncio.run(_invoke())
    assert result["ok"] is False
    assert "absolute path" in result["error"]
    assert "relative/python" in result["error"]


def test_grok_missing_override_path_is_named(monkeypatch, tmp_path):
    missing = tmp_path / "no-such-python"
    monkeypatch.setenv("UNITARES_GROK_CLI", str(missing))
    monkeypatch.setenv("UNITARES_HOST_ADAPTER_ENABLED", "1")
    ha._GROK_SDK_PROBE_CACHE.clear()

    async def _invoke():
        return await ha.invoke_host_adapter("grok:host-adapter", "advise", timeout_s=5)

    import asyncio
    result = asyncio.run(_invoke())
    assert result["ok"] is False
    assert "not an executable file" in result["error"]
    assert str(missing) in result["error"]


def test_grok_override_requires_an_sdk_interpreter(monkeypatch, tmp_path):
    fake = tmp_path / "python-no-sdk"
    fake.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("UNITARES_GROK_CLI", str(fake))
    ha._GROK_SDK_PROBE_CACHE.clear()
    assert ha.resolve_host_cli("grok:host-adapter") is None


def test_raw_spawn_forwards_grok_default_model(monkeypatch):
    monkeypatch.setenv("UNITARES_GROK_MODEL", "grok-4.7")
    spec = ha._raw_spawn_spec(
        "grok:host-adapter",
        'exec "$HA_CLI" -I "$HA_GROK_CLIENT" </dev/null',
        "/usr/bin/python3",
        "advise",
        timeout_s=30,
        sandbox="read-only",
        cd=None,
        model=None,
    )
    assert spec["env"]["HA_DEFAULT_MODEL"] == "grok-4.7"
    assert spec["env"]["CURSOR_API_KEY"] == ""


def test_whitespace_ha_model_falls_back_to_default_model():
    assert gc.resolve_model({
        "HA_MODEL": "   ",
        "HA_DEFAULT_MODEL": "grok-custom",
    }) == "grok-custom"


def test_grok_client_refuses_missing_sdk(monkeypatch):
    monkeypatch.delitem(sys.modules, "cursor_sdk", raising=False)
    monkeypatch.setattr(gc, "_load_sdk", lambda: (_ for _ in ()).throw(
        gc.Refusal("cursor_sdk is not installed; Grok consult needs the Grok Build SDK", 127)
    ))
    out, err = io.StringIO(), io.StringIO()
    rc = gc.run({"HA_PROMPT": "advise"}, out=out, err=err)
    assert rc == 127
    assert json.loads(out.getvalue())["status"] == "ERROR"


def test_ollama_lookup_does_not_probe_the_grok_sdk(monkeypatch):
    probed = {"count": 0}
    real = ha.grok_sdk_available

    def _count(*args, **kwargs):
        probed["count"] += 1
        return real(*args, **kwargs)

    monkeypatch.setenv("UNITARES_HOST_ADAPTER_ENABLED", "1")
    monkeypatch.setenv("AGENT_ORCHESTRATOR_BEARER_TOKEN", "tok")
    monkeypatch.setattr(ha, "grok_sdk_available", _count)
    ha._GROK_SDK_PROBE_CACHE.clear()
    host = reg.get_inference_host("ollama:local")
    assert host is not None and host["host_id"] == "ollama:local"
    listed = reg.list_inference_hosts(provider_kind="ollama", include_unconfigured=True)
    assert [item["host_id"] for item in listed] == ["ollama:local"]
    routed = reg.host_for_routed_provider("ollama")
    assert routed["host_id"] == "ollama:local"
    assert probed["count"] == 0
    grok = reg.get_inference_host("grok:host-adapter")
    assert grok is not None and grok["host_id"] == "grok:host-adapter"
    assert probed["count"] >= 1
    unfiltered = reg.list_inference_hosts(provider_kind="", include_unconfigured=True)
    assert {item["host_id"] for item in unfiltered} >= {"ollama:local", "grok:host-adapter"}


def test_grok_missing_sdk_error_names_the_override(monkeypatch, tmp_path):
    fake = tmp_path / "python-no-sdk"
    fake.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("UNITARES_HOST_ADAPTER_ENABLED", "1")
    monkeypatch.setenv("UNITARES_GROK_CLI", str(fake))
    ha._GROK_SDK_PROBE_CACHE.clear()

    async def _invoke():
        return await ha.invoke_host_adapter("grok:host-adapter", "advise", timeout_s=5)

    import asyncio
    result = asyncio.run(_invoke())
    assert result["ok"] is False
    assert "UNITARES_GROK_CLI" in result["error"]
    assert str(fake) in result["error"]
    assert "server Python" not in result["error"]


def test_grok_host_family_schema_and_profile():
    assert ic.BUILTIN_DEFAULT_FAMILY["grok:host-adapter"] == "xai"
    assert co._family_of("grok-4.7") == "xai"
    assert co._family_of("vertexai") is None
    assert co._family_of("vertex_ai") is None
    assert co._family_of("vertex-ai/mistral-large") is None
    assert co._family_of("xai") == "xai"
    assert co._family_of("x-ai") == "xai"
    assert co._family_of("grok4") == "xai"
    assert co._family_of("x_ai/beta") == "xai"
    params = ConsultParams(brief="Review this", host_id="grok:host-adapter", privacy="cloud_allowed")
    assert params.effort == "thorough"
    hosts = {h["host_id"]: h for h in reg.list_inference_hosts(include_unconfigured=True)}
    assert hosts["grok:host-adapter"]["family"] == "xai"
    req = ha._profile_request("grok:host-adapter", "check this", timeout_s=90, model="grok-4.7")
    assert req["profile"] == "host.grok"
    _cli, shell_command, family = ha._HOST_COMMANDS["grok:host-adapter"]
    assert family == "xai_grok"
    assert shell_command == 'exec "$HA_CLI" -I "$HA_GROK_CLIENT" </dev/null'
