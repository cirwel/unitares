"""Tests for grok_cli_client.py and grok:host-adapter wiring."""

from __future__ import annotations

import io
import json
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


def test_grok_client_refuses_missing_sdk(monkeypatch):
    monkeypatch.delitem(sys.modules, "cursor_sdk", raising=False)
    monkeypatch.setattr(gc, "_load_sdk", lambda: (_ for _ in ()).throw(
        gc.Refusal("cursor_sdk is not installed; Grok consult needs the Grok Build SDK", 127)
    ))
    out, err = io.StringIO(), io.StringIO()
    rc = gc.run({"HA_PROMPT": "advise"}, out=out, err=err)
    assert rc == 127
    assert json.loads(out.getvalue())["status"] == "ERROR"


def test_grok_host_family_schema_and_profile():
    assert ic.BUILTIN_DEFAULT_FAMILY["grok:host-adapter"] == "xai"
    assert co._family_of("grok-4.7") == "xai"
    params = ConsultParams(brief="Review this", host_id="grok:host-adapter", privacy="cloud_allowed")
    assert params.effort == "thorough"
    hosts = {h["host_id"]: h for h in reg.list_inference_hosts(include_unconfigured=True)}
    assert hosts["grok:host-adapter"]["family"] == "xai"
    req = ha._profile_request("grok:host-adapter", "check this", timeout_s=90, model="grok-4.7")
    assert req["profile"] == "host.grok"
    _cli, shell_command, family = ha._HOST_COMMANDS["grok:host-adapter"]
    assert family == "xai_grok"
    assert shell_command == 'exec "$HA_CLI" "$HA_GROK_CLIENT" </dev/null'
