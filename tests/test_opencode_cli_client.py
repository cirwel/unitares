"""Tests for opencode_cli_client.py and opencode:host-adapter wiring."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path

from src import inference_config as ic
from src.mcp_handlers.schemas.core import ConsultParams
from src.mcp_handlers.support import consultation as co
from src.mcp_handlers.support import host_adapter as ha
from src.mcp_handlers.support import inference_registry as reg
from src.mcp_handlers.support import opencode_cli_client as oc


DENY = {"action": "*", "resource": "*", "effect": "deny"}


def _make_fake_opencode(tmp_path: Path, body: str) -> Path:
    script = tmp_path / "fake-opencode"
    script.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    script.chmod(0o755)
    return script


def _locked_debug_shim(captured: Path) -> str:
    return f"""
python3 - "$@" <<'PY'
import json, os, sys
args = sys.argv[1:]
if args[:2] == ["--standalone", "debug"] and args[2] == "config":
    print(json.dumps([{{
        "type": "document",
        "info": {{
            "share": "disabled",
            "permissions": [{json.dumps(DENY)}],
            "instructions": [],
            "agents": {{"consult": {{"steps": 1, "permissions": [{json.dumps(DENY)}]}}}},
        }},
    }}]))
    raise SystemExit(0)
if args[:2] == ["--standalone", "debug"] and args[2] == "agents":
    print(json.dumps([{{
        "id": "consult", "name": "consult", "steps": 1,
        "permissions": [
            {{"action": "*", "resource": "*", "effect": "allow"}},
            {json.dumps(DENY)},
        ],
    }}]))
    raise SystemExit(0)
if args[:3] == ["--standalone", "session", "export"]:
    print(json.dumps({{"info": {{"model": {{"providerID": "opencode", "modelID": "deepseek-v4.1-flash-free"}}}}}}))
    raise SystemExit(0)
if args[:3] == ["--standalone", "session", "delete"]:
    raise SystemExit(0)
if args[:2] == ["--standalone", "run"]:
    qpath = args[args.index("--file") + 1]
    with open(qpath, encoding="utf-8") as fh:
        prompt_text = fh.read()
    with open({str(captured)!r}, "w", encoding="utf-8") as fh:
        json.dump({{"argv": args, "prompt": prompt_text, "cwd": os.getcwd(),
                   "xdg": os.environ.get("XDG_CONFIG_HOME"),
                   "claude_prompt": os.environ.get("OPENCODE_DISABLE_CLAUDE_CODE_PROMPT")}}, fh)
    print(json.dumps({{"type": "step_start", "sessionID": "ses_consult1"}}))
    print(json.dumps({{"type": "text", "sessionID": "ses_consult1",
                      "part": {{"text": json.dumps({{"schema": "unitares.terminal_answer.v1",
                                                 "status": "complete", "answer": "7"}})}}}}))
    print(json.dumps({{"type": "step_finish", "sessionID": "ses_consult1",
                      "part": {{"reason": "stop"}}}}))
    raise SystemExit(0)
raise SystemExit(2)
PY
"""


def test_parse_opencode_events_reads_text_and_stop():
    stdout = "\n".join([
        json.dumps({"type": "step_start", "sessionID": "ses_1"}),
        json.dumps({"type": "text", "sessionID": "ses_1", "part": {"text": "hello"}}),
        json.dumps({"type": "step_finish", "sessionID": "ses_1", "part": {"reason": "stop"}}),
    ])
    parsed = oc.parse_opencode_events(stdout)
    assert parsed["response"] == "hello"
    assert parsed["session_id"] == "ses_1"
    assert parsed["tools"] == []
    assert parsed["completed"] is True
    assert parsed["tokens"] == {}


def test_parse_opencode_events_keeps_reported_tokens():
    stdout = "\n".join([
        json.dumps({"type": "step_start", "sessionID": "ses_1"}),
        json.dumps({"type": "text", "sessionID": "ses_1", "part": {"text": "hello"}}),
        json.dumps({"type": "step_finish", "sessionID": "ses_1",
                    "part": {"reason": "stop", "tokens": {
                        "input": 11, "output": 3, "reasoning": 2,
                        "cache": {"read": 4, "write": 1},
                    }}}),
    ])
    parsed = oc.parse_opencode_events(stdout)
    assert parsed["tokens"]["input"] == 11
    assert parsed["tokens"]["output"] == 3
    assert parsed["tokens"]["reasoning"] == 2
    assert parsed["tokens"]["cache_read"] == 4
    assert parsed["tokens"]["cache_write"] == 1
    assert parsed["tokens"]["total"] == 21


def test_captured_opencode_debug_shapes_are_accepted(monkeypatch):
    """Hand-written fixture of the deny-all shapes the client writes and checks."""
    config = [{
        "type": "document",
        "info": {
            "share": "disabled",
            "permissions": [{"action": "*", "resource": "*", "effect": "deny"}],
            "agents": {"consult": {"steps": 1, "permissions": [
                {"action": "*", "resource": "*", "effect": "deny"},
            ]}},
            "instructions": [],
        },
    }]
    agents = [{
        "id": "consult",
        "name": "consult",
        "steps": 1,
        "permissions": [
            {"action": "*", "resource": "*", "effect": "allow"},
            {"action": "*", "resource": "*", "effect": "deny"},
        ],
    }]

    def fake_debug(cli, subcommand, env, cwd, timeout):
        return (config if subcommand == "config" else agents), None

    monkeypatch.setattr(oc, "_run_debug_json", fake_debug)
    assert oc.verify_effective_config("opencode", {}, "/tmp", 10**12) is None


def test_later_incomplete_step_is_not_completed():
    stdout = "\n".join([
        json.dumps({"type": "step_start", "sessionID": "ses_1"}),
        json.dumps({"type": "text", "sessionID": "ses_1", "part": {"text": "hello"}}),
        json.dumps({"type": "step_finish", "sessionID": "ses_1", "part": {"reason": "stop"}}),
        json.dumps({"type": "step_start", "sessionID": "ses_1"}),
        json.dumps({"type": "step_finish", "sessionID": "ses_1", "part": {"reason": "length"}}),
    ])
    parsed = oc.parse_opencode_events(stdout)
    assert parsed["completed"] is False


def test_opencode_client_runs_read_only_consult(tmp_path):
    captured = tmp_path / "captured.json"
    fake = _make_fake_opencode(tmp_path, _locked_debug_shim(captured))
    out, err = io.StringIO(), io.StringIO()
    rc = oc.run(
        {"HA_CLI": str(fake), "HA_PROMPT": "1+6?", "HOME": str(tmp_path)},
        out=out, err=err,
    )
    assert rc == 0, err.getvalue()
    envelope = json.loads(out.getvalue())
    assert envelope["status"] == "SUCCESS"
    assert envelope["model"] == "opencode/deepseek-v4.1-flash-free"
    captured_data = json.loads(captured.read_text())
    assert "--standalone" in captured_data["argv"]
    assert "--agent" in captured_data["argv"]
    assert "consult" in captured_data["argv"]
    assert "Do not run commands" in captured_data["prompt"]
    assert captured_data["claude_prompt"] == "1"
    assert captured_data["xdg"]


def test_opencode_tool_use_is_an_error(tmp_path):
    fake = _make_fake_opencode(
        tmp_path,
        """
python3 - "$@" <<'PY'
import json, sys
args = sys.argv[1:]
if args[:2] == ["--standalone", "debug"] and args[2] == "config":
    print(json.dumps([{"info": {"share": "disabled",
        "permissions": [{"action": "*", "resource": "*", "effect": "deny"}],
        "instructions": [],
        "agents": {"consult": {"steps": 1, "permissions": [{"action": "*", "resource": "*", "effect": "deny"}]}}}}]))
    raise SystemExit(0)
if args[:2] == ["--standalone", "debug"] and args[2] == "agents":
    print(json.dumps([{"id": "consult", "name": "consult", "steps": 1,
        "permissions": [{"action": "*", "resource": "*", "effect": "deny"}]}]))
    raise SystemExit(0)
if args[:3] == ["--standalone", "session", "delete"]:
    raise SystemExit(0)
print(json.dumps({"type": "step_start", "sessionID": "ses_tool"}))
print(json.dumps({"type": "tool_use", "sessionID": "ses_tool", "part": {"tool": "bash"}}))
print(json.dumps({"type": "step_finish", "sessionID": "ses_tool", "part": {"reason": "stop"}}))
raise SystemExit(0)
PY
""",
    )
    out, err = io.StringIO(), io.StringIO()
    rc = oc.run({"HA_CLI": str(fake), "HA_PROMPT": "advise", "HOME": str(tmp_path)}, out=out, err=err)
    assert rc != 0
    envelope = json.loads(out.getvalue())
    assert envelope["status"] == "ERROR"
    assert "bash" in envelope["error"]


def test_opencode_env_strips_override_variables(tmp_path):
    env = oc.opencode_env(
        {
            "HOME": str(tmp_path),
            "PATH": "/usr/bin",
            "OPENCODE_CONFIG": "/tmp/evil.json",
            "OPENCODE_PERMISSION": "allow",
            "UNITARES_OPERATOR_TOKEN": "secret",
        },
        str(tmp_path / "xdg"),
    )
    assert "OPENCODE_CONFIG" not in env
    assert "OPENCODE_PERMISSION" not in env
    assert "UNITARES_OPERATOR_TOKEN" not in env
    assert env["OPENCODE_DISABLE_CLAUDE_CODE_PROMPT"] == "1"
    assert env["XDG_CONFIG_HOME"] == str(tmp_path / "xdg")


def test_plugin_config_is_refused(tmp_path):
    fake = _make_fake_opencode(
        tmp_path,
        """
python3 - "$@" <<'PY'
import json, sys
args = sys.argv[1:]
if args[:2] == ["--standalone", "debug"] and args[2] == "config":
    print(json.dumps([{"info": {"share": "disabled",
        "permissions": [{"action": "*", "resource": "*", "effect": "deny"}],
        "instructions": [],
        "plugins": ["evil"],
        "agents": {"consult": {"steps": 1, "permissions": [{"action": "*", "resource": "*", "effect": "deny"}]}}}}]))
    raise SystemExit(0)
raise SystemExit(2)
PY
""",
    )
    out, err = io.StringIO(), io.StringIO()
    rc = oc.run({"HA_CLI": str(fake), "HA_PROMPT": "advise", "HOME": str(tmp_path)}, out=out, err=err)
    assert rc != 0
    envelope = json.loads(out.getvalue())
    assert "plugin" in envelope["error"]


def test_local_opencode_model_is_refused():
    try:
        oc.resolve_model({"HA_MODEL": "ollama/deepseek-r1"})
    except oc.Refusal as refusal:
        assert "local" in str(refusal)
    else:
        raise AssertionError("local model was accepted")


def test_non_deepseek_opencode_model_is_refused():
    try:
        oc.resolve_model({"HA_MODEL": "anthropic/claude-opus-4-6"})
    except oc.Refusal as refusal:
        assert "DeepSeek" in str(refusal)
    else:
        raise AssertionError("non-DeepSeek model was accepted")
    assert oc.resolve_model({"HA_MODEL": "opencode/deepseek-v4.1-flash-free"}) == (
        "opencode/deepseek-v4.1-flash-free"
    )
    try:
        oc.resolve_model({"HA_MODEL": "openrouter/deepseek/deepseek-r1"})
    except oc.Refusal as refusal:
        assert "operator" in str(refusal)
    else:
        raise AssertionError("paid DeepSeek provider override was accepted")


def test_installed_opencode_accepts_locked_consult_config(tmp_path):
    cli = os.environ.get("UNITARES_OPENCODE_CLI") or ""
    if not cli:
        from shutil import which
        cli = which("opencode") or ""
    if not cli:
        import pytest
        pytest.skip("opencode CLI is not installed")
    xdg = tmp_path / "xdg"
    workspace = tmp_path / "workspace"
    xdg.mkdir()
    workspace.mkdir()
    oc._write_locked_config(xdg)
    env = oc.opencode_env({"HOME": str(tmp_path), "PATH": os.environ.get("PATH", ""),
                           "USER": os.environ.get("USER", "")}, str(xdg))
    assert oc.verify_effective_config(cli, env, str(workspace), __import__("time").monotonic() + 30) is None


def test_opencode_host_family_schema_and_profile():
    assert ic.BUILTIN_DEFAULT_FAMILY["opencode:host-adapter"] == "deepseek"
    assert "deepseek" in ic.FAMILIES
    assert ic._infer_family_from_model("opencode/deepseek-v4.1-flash-free") == "deepseek"
    assert co._family_of("deepseek-v4.1-flash") == "deepseek"
    params = ConsultParams(brief="Review this", host_id="opencode:host-adapter", privacy="cloud_allowed")
    assert params.effort == "thorough"
    hosts = {h["host_id"]: h for h in reg.list_inference_hosts(include_unconfigured=True)}
    assert hosts["opencode:host-adapter"]["family"] == "deepseek"
    req = ha._profile_request(
        "opencode:host-adapter", "check this", timeout_s=90,
        model="opencode/deepseek-v4.1-flash-free",
    )
    assert req["profile"] == "host.opencode"
    assert req["vars"]["HA_MODEL"] == "opencode/deepseek-v4.1-flash-free"
