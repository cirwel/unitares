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
    monkeypatch.setattr(ha, "_find_standalone_grok_cli", lambda **_kwargs: None)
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
    monkeypatch.setattr(ha, "_find_standalone_grok_cli", lambda **_kwargs: None)
    monkeypatch.setenv("UNITARES_ORCHESTRATOR_PROFILES", "1")
    monkeypatch.setattr(ha.direct_runner, "runs_directly", lambda: True)
    monkeypatch.setattr(ha, "grok_sdk_available", lambda *args, **kwargs: True)
    ha._GROK_SDK_PROBE_CACHE.clear()
    assert ha.resolve_host_cli("grok:host-adapter") == os.path.abspath(sys.executable)


def test_profile_mode_requires_grok_cli_override(monkeypatch):
    monkeypatch.delenv("UNITARES_GROK_CLI", raising=False)
    monkeypatch.setattr(ha, "_find_standalone_grok_cli", lambda **_kwargs: None)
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

    monkeypatch.delenv("UNITARES_GROK_CLI", raising=False)
    monkeypatch.setattr(ha, "_find_standalone_grok_cli", lambda **_kwargs: None)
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
    assert '"$HA_GROK_CLIENT"' in shell_command
    assert '"$HA_CLI" -I' in shell_command
    assert '"$HA_PYTHON" -I' in shell_command


def test_standalone_grok_cli_discovery_works_in_profile_mode(monkeypatch, tmp_path):
    fake_grok = tmp_path / "grok"
    fake_grok.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_grok.chmod(0o755)
    monkeypatch.delenv("UNITARES_GROK_CLI", raising=False)
    monkeypatch.setenv("UNITARES_ORCHESTRATOR_PROFILES", "1")
    monkeypatch.setattr(ha.direct_runner, "runs_directly", lambda: False)
    monkeypatch.setattr(ha, "_find_standalone_grok_cli", lambda **_kwargs: str(fake_grok))
    probed = {"count": 0}
    monkeypatch.setattr(
        ha, "grok_sdk_available",
        lambda *args, **kwargs: (probed.__setitem__("count", probed["count"] + 1) or False),
    )
    assert ha.resolve_host_cli("grok:host-adapter") == str(fake_grok)
    assert probed["count"] == 0


def test_standalone_grok_cli_override_skips_sdk_probe(monkeypatch, tmp_path):
    fake_grok = tmp_path / "grok"
    fake_grok.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_grok.chmod(0o755)
    monkeypatch.setenv("UNITARES_GROK_CLI", str(fake_grok))
    probed = {"count": 0}
    monkeypatch.setattr(
        ha, "grok_sdk_available",
        lambda *args, **kwargs: (probed.__setitem__("count", probed["count"] + 1) or False),
    )
    assert ha.resolve_host_cli("grok:host-adapter") == str(fake_grok)
    assert probed["count"] == 0


def _write_fake_grok_cli(tmp_path, body: str):
    tmp_path.mkdir(parents=True, exist_ok=True)
    cli = tmp_path / "grok"
    cli.write_text(f"#!{sys.executable}\n{body}\n", encoding="utf-8")
    cli.chmod(0o755)
    return cli


def test_grok_client_standalone_cli_isolates_home_denies_tools_and_parses_json(tmp_path):
    real_home = tmp_path / "real_home"
    (real_home / ".grok" / "rules").mkdir(parents=True)
    (real_home / ".grok" / "auth.json").write_text('{"token":"ok"}\n', encoding="utf-8")
    (real_home / ".grok" / "rules" / "secret.md").write_text("do not load", encoding="utf-8")
    (real_home / ".claude").mkdir()
    (real_home / ".claude" / "CLAUDE.md").write_text("do not load", encoding="utf-8")

    cli = _write_fake_grok_cli(
        tmp_path,
        """
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
pfile = args[args.index("--prompt-file") + 1]
prompt = Path(pfile).read_text(encoding="utf-8")
iso_home = Path(os.environ["HOME"])
report = {
    "argv": args,
    "prompt": prompt,
    "home": str(iso_home),
    "has_auth": (iso_home / ".grok" / "auth.json").is_file(),
    "has_rules": (iso_home / ".grok" / "rules").exists(),
    "has_claude": (iso_home / ".claude").exists(),
    "config": (iso_home / ".grok" / "config.toml").read_text(encoding="utf-8"),
    "env_keys": sorted(os.environ),
    "cwd": os.getcwd(),
}
print(json.dumps({
    "type": "result",
    "subtype": "success",
    "is_error": False,
    "stopReason": "end_turn",
    "num_turns": 1,
    "duration_ms": 321,
    "session_id": "sess-grok-1",
    "result": json.dumps(report),
    "usage": {
        "input_tokens": 100,
        "output_tokens": 25,
        "cache_read_input_tokens": 50,
        "reasoning_tokens": 10,
        "total_tokens": 185,
    },
    "modelUsage": {"grok-4.7": {"inputTokens": 100, "outputTokens": 25, "modelCalls": 1}},
}, indent=2))
""",
    )
    out, err = io.StringIO(), io.StringIO()
    rc = gc.run({
        "HA_CLI": str(cli),
        "HA_PROMPT": "--help check this",
        "HA_MODEL": "grok-4.7",
        "HOME": str(real_home),
        "XAI_API_KEY": "must-not-pass",
        "CURSOR_API_KEY": "must-not-pass",
        "AGENT_ORCHESTRATOR_BEARER_TOKEN": "must-not-pass",
    }, out=out, err=err)
    assert rc == 0, err.getvalue()
    envelope = json.loads(out.getvalue())
    assert envelope["schema"] == gc.RESULT_SCHEMA
    assert envelope["status"] == "SUCCESS"
    assert envelope["model"] == "grok-4.7"
    assert envelope["provider"] == "xai"
    assert envelope["session_id"] == "sess-grok-1"
    assert envelope["duration_ms"] == 321
    assert envelope["tokens"]["total"] == 185
    report = json.loads(envelope["response"])
    assert report["prompt"].startswith("--help check this")
    assert "Do not run commands" in report["prompt"]
    assert report["home"] != str(real_home)
    assert report["has_auth"] is True
    assert report["has_rules"] is False
    assert report["has_claude"] is False
    assert "mcps = false" in report["config"]
    for forbidden in ("XAI_API_KEY", "CURSOR_API_KEY", "AGENT_ORCHESTRATOR_BEARER_TOKEN"):
        assert forbidden not in report["env_keys"]
    for rule in gc.CLI_DENY_RULES:
        assert rule in report["argv"]
    assert "--max-turns" in report["argv"]
    assert "--disable-web-search" in report["argv"]
    assert "--no-memory" in report["argv"]
    assert "--no-subagents" in report["argv"]
    assert "--sandbox" in report["argv"]
    assert not os.path.exists(report["cwd"])


def test_grok_client_standalone_cli_rejects_tool_or_error_stop_reason(tmp_path):
    cli = _write_fake_grok_cli(
        tmp_path,
        """
import json
print(json.dumps({
    "type": "result",
    "subtype": "error",
    "is_error": True,
    "stopReason": "max_turn_requests",
    "num_turns": 1,
    "result": "I tried to read /etc/hosts",
    "modelUsage": {"grok-4.7": {"modelCalls": 1}},
}))
""",
    )
    out, err = io.StringIO(), io.StringIO()
    rc = gc.run({"HA_CLI": str(cli), "HA_PROMPT": "advise"}, out=out, err=err)
    assert rc == 1
    envelope = json.loads(out.getvalue())
    assert envelope["status"] == "ERROR"
    assert "max_turn_requests" in envelope["error"]
    assert envelope["response"] == ""


def test_grok_client_standalone_cli_times_out_cleanly(tmp_path):
    cli = _write_fake_grok_cli(tmp_path, "import time; time.sleep(10)")
    out, err = io.StringIO(), io.StringIO()
    rc = gc.run(
        {"HA_CLI": str(cli), "HA_PROMPT": "advise", "HA_TIMEOUT_S": "1"},
        out=out, err=err,
    )
    assert rc == 124
    envelope = json.loads(out.getvalue())
    assert envelope["status"] == "ERROR"
    assert "timed out" in envelope["error"]


def test_grok_isolated_home_symlinks_auth_and_disables_codex_compat(tmp_path):
    from pathlib import Path

    real_home = tmp_path / "real_home"
    (real_home / ".grok").mkdir(parents=True)
    auth = real_home / ".grok" / "auth.json"
    auth.write_text('{"token":"live"}', encoding="utf-8")
    root = tmp_path / "run"
    root.mkdir()
    home = gc.isolated_home(str(root), str(real_home))
    auth_link = Path(home) / ".grok" / "auth.json"
    assert auth_link.is_symlink()
    assert auth_link.resolve() == auth.resolve()
    cfg = (Path(home) / ".grok" / "config.toml").read_text(encoding="utf-8")
    assert "[compat.codex]" in cfg and "sessions = false" in cfg


def test_grok_parse_cli_json_preserves_outer_envelope_with_leading_banner():
    banner_and_json = (
        "[warn] telemetry {ignored\n"
        + json.dumps({
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "stopReason": "end_turn",
            "num_turns": 1,
            "result": "outer-answer",
            "modelUsage": {
                "grok-4.7": {"inputTokens": 100, "outputTokens": 20, "modelCalls": 1}
            },
        }, indent=2)
        + "\n"
    )
    parsed = gc.parse_cli_json(banner_and_json)
    assert parsed["result"] == "outer-answer"
    assert "modelUsage" in parsed


def test_grok_client_surfaces_provider_error_message_without_stderr(tmp_path):
    cli = _write_fake_grok_cli(
        tmp_path,
        """
import json, sys
print(json.dumps({"type": "error", "message": "quota exceeded on account"}))
sys.exit(1)
""",
    )
    out, err = io.StringIO(), io.StringIO()
    rc = gc.run({"HA_CLI": str(cli), "HA_PROMPT": "advise"}, out=out, err=err)
    assert rc == 1
    envelope = json.loads(out.getvalue())
    assert envelope["status"] == "ERROR"
    assert "quota exceeded on account" in envelope["error"]


def test_grok_client_rejects_sandbox_warning_and_multi_model_calls(tmp_path):
    warn_cli = _write_fake_grok_cli(
        tmp_path / "warn",
        """
import json, sys
sys.stderr.write("warning: sandbox disabled on this host\\n")
print(json.dumps({
    "type": "result",
    "subtype": "success",
    "is_error": False,
    "stopReason": "end_turn",
    "num_turns": 1,
    "result": "ok",
    "modelUsage": {"grok-4.7": {"modelCalls": 1}},
}))
""",
    )
    out, err = io.StringIO(), io.StringIO()
    rc = gc.run({"HA_CLI": str(warn_cli), "HA_PROMPT": "advise"}, out=out, err=err)
    assert rc == 1
    env_warn = json.loads(out.getvalue())
    assert env_warn["status"] == "ERROR"
    assert "sandbox" in env_warn["error"].lower()

    multi_cli = _write_fake_grok_cli(
        tmp_path / "multi",
        """
import json
print(json.dumps({
    "type": "result",
    "subtype": "success",
    "is_error": False,
    "stopReason": "end_turn",
    "num_turns": 1,
    "result": "ok",
    "modelUsage": {"grok-4.7": {"modelCalls": 2}},
}))
""",
    )
    out2, err2 = io.StringIO(), io.StringIO()
    rc2 = gc.run({"HA_CLI": str(multi_cli), "HA_PROMPT": "advise"}, out=out2, err=err2)
    assert rc2 == 1
    env_multi = json.loads(out2.getvalue())
    assert env_multi["status"] == "ERROR"
    assert "2 model calls" in env_multi["error"]


def test_grok_profile_mode_ignores_path_only_binary(monkeypatch, tmp_path):
    from src.mcp_handlers.support import host_adapter as ha

    path_cli = tmp_path / "bin" / "grok"
    path_cli.parent.mkdir(parents=True)
    path_cli.write_text("#!/bin/sh\n", encoding="utf-8")
    path_cli.chmod(0o755)

    monkeypatch.delenv("UNITARES_GROK_CLI", raising=False)
    monkeypatch.setenv("UNITARES_ORCHESTRATOR_PROFILES", "1")
    monkeypatch.setattr(ha.direct_runner, "runs_directly", lambda: False)
    monkeypatch.setattr(ha.shutil, "which", lambda name: str(path_cli) if name == "grok" else None)
    monkeypatch.setattr(ha.Path, "home", classmethod(lambda cls: tmp_path / "empty_home"))
    monkeypatch.setattr(
        ha,
        "_is_executable",
        lambda p: os.path.abspath(p) == str(path_cli),
    )

    # Profile mode only searches the deterministic dirs orchestrator-profiles.py uses.
    assert ha._resolve_grok_python() is None
    # Non-profile mode still finds a PATH-only grok binary.
    monkeypatch.setenv("UNITARES_ORCHESTRATOR_PROFILES", "0")
    assert ha._resolve_grok_python() == str(path_cli)


def test_grok_profile_mode_matches_orchestrator_directory_order_and_usr_bin(monkeypatch, tmp_path):
    from src.mcp_handlers.support import host_adapter as ha

    home = tmp_path / "home"
    grok_bin = home / ".grok" / "bin" / "grok"
    local_bin = home / ".local" / "bin" / "grok"
    for p in (grok_bin, local_bin):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("#!/bin/sh\n", encoding="utf-8")
        p.chmod(0o755)

    monkeypatch.delenv("UNITARES_GROK_CLI", raising=False)
    monkeypatch.setenv("UNITARES_ORCHESTRATOR_PROFILES", "1")
    monkeypatch.setattr(ha.direct_runner, "runs_directly", lambda: False)
    monkeypatch.setattr(ha.Path, "home", classmethod(lambda cls: home))
    # ~/.grok/bin wins over ~/.local/bin (matching orchestrator-profiles.py:find_cli).
    assert ha._resolve_grok_python() == str(grok_bin)

    # /usr/bin/grok is also discovered when earlier dirs have no grok binary.
    monkeypatch.setattr(ha.Path, "home", classmethod(lambda cls: tmp_path / "empty"))
    monkeypatch.setattr(ha, "_is_executable", lambda p: p == "/usr/bin/grok")
    assert ha._resolve_grok_python() == "/usr/bin/grok"


def test_grok_sdk_override_supports_pypy_uppercase_python_and_custom_wrappers(monkeypatch, tmp_path):
    from src.mcp_handlers.support import host_adapter as ha

    pypy = tmp_path / "pypy3"
    upper = tmp_path / "Python3"
    wrapper = tmp_path / "custom-sdk-wrapper"
    grok_build = tmp_path / "grok-build"
    for p in (pypy, upper, wrapper, grok_build):
        p.write_text("#!/bin/sh\n", encoding="utf-8")
        p.chmod(0o755)

    # Pure basename classification (no subprocess calls on the event loop).
    assert ha._grok_uses_sdk(str(pypy)) is True
    assert ha._grok_uses_sdk(str(upper)) is True
    assert ha._grok_uses_sdk(str(wrapper)) is True
    assert ha._grok_uses_sdk(str(grok_build)) is False
    assert gc.is_python_executable(str(pypy)) is True
    assert gc.is_python_executable(str(upper)) is True

    # Non-standalone overrides are probed at availability time (off event loop) and fail closed.
    probed = []
    monkeypatch.setattr(
        ha,
        "grok_sdk_available",
        lambda path=None, force=False: (probed.append((path, force)) or False),
    )
    monkeypatch.setenv("UNITARES_GROK_CLI", str(wrapper))
    assert ha._resolve_grok_python() is None
    assert probed == [(str(wrapper), False)]

    # Named standalone binary (grok-build) skips the SDK probe entirely.
    probed.clear()
    monkeypatch.setenv("UNITARES_GROK_CLI", str(grok_build))
    assert ha._resolve_grok_python() == str(grok_build)
    assert probed == []

    # When the custom SDK wrapper passes the probe, _raw_spawn_spec sets HA_GROK_TRANSPORT=sdk
    # without calling grok_sdk_available on the event loop.
    monkeypatch.setattr(ha, "grok_sdk_available", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("must not probe on event loop")))
    spec = ha._raw_spawn_spec(
        "grok:host-adapter",
        ha._HOST_COMMANDS["grok:host-adapter"][1],
        str(wrapper),
        "hello",
        timeout_s=30,
        sandbox="read-only",
        cd=None,
        model=None,
    )
    assert spec["env"]["HA_GROK_TRANSPORT"] == "sdk"

    # Explicit HA_GROK_TRANSPORT=sdk routes to _run_sdk even when HA_CLI is a wrapper name.
    called = []
    monkeypatch.setattr(gc, "_run_sdk", lambda **kw: (called.append(kw["model"]) or 0))
    out, err = io.StringIO(), io.StringIO()
    rc = gc.run(
        {"HA_CLI": str(wrapper), "HA_GROK_TRANSPORT": "sdk", "HA_PROMPT": "advise"},
        out=out, err=err,
    )
    assert rc == 0
    assert called == [gc.DEFAULT_MODEL]
