"""Tests for hermes_cli_client.py and hermes:host-adapter wiring."""

from __future__ import annotations

import asyncio
import io
import json
import os
import stat
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from src import inference_config as ic
from src.mcp_handlers.schemas.core import ConsultParams
from src.mcp_handlers.support import consultation as co
from src.mcp_handlers.support import direct_runner
from src.mcp_handlers.support import hermes_cli_client as hc
from src.mcp_handlers.support import host_adapter as ha
from src.mcp_handlers.support import inference_registry as reg


def _make_fake_hermes(tmp_path: Path, body: str) -> Path:
    script = tmp_path / "fake-hermes"
    script.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    script.chmod(0o755)
    return script


def test_parse_stream_json_captures_model_session_tokens_and_flags_tool_use():
    stdout = "\n".join([
        json.dumps({"type": "system", "subtype": "init", "model": "z-ai/glm-5.3", "session_id": ""}),
        json.dumps({"type": "text", "text": "hello "}),
        json.dumps({"type": "text", "text": "world"}),
        json.dumps({
            "type": "result",
            "session_id": "local-5f32b0",
            "exit_code": 0,
            "text": "hello world",
            "tokens": {"input": 601, "output": 3, "total": 604, "cache_read": 256},
            "duration_ms": 6150,
        }),
    ])
    parsed = hc.parse_stream_json(stdout)
    assert parsed["model"] == "z-ai/glm-5.3"
    assert parsed["session_id"] == "local-5f32b0"
    assert parsed["response"] == "hello world"
    assert parsed["tokens"]["total"] == 604
    assert parsed["duration_ms"] == 6150
    assert parsed["disallowed_tools"] == []

    with_tool = stdout + "\n" + json.dumps({"type": "tool_use", "name": "terminal"})
    assert hc.parse_stream_json(with_tool)["disallowed_tools"] == ["terminal"]


def test_hermes_client_runs_with_query_file_allowlisted_env_and_safe_mode(tmp_path):
    captured = tmp_path / "captured.json"
    fake = _make_fake_hermes(
        tmp_path,
        f"""
python3 - "$0" "$@" <<'PY'
import json, os, sys
args = sys.argv[2:]
qpath = args[args.index("--query-file") + 1]
with open(qpath, encoding="utf-8") as fh:
    prompt_text = fh.read()
with open({str(captured)!r}, "w", encoding="utf-8") as fh:
    json.dump({{
        "argv": args,
        "prompt": prompt_text,
        "env": sorted(os.environ.keys()),
        "cwd": os.getcwd(),
    }}, fh)
print(json.dumps({{"type": "system", "subtype": "init", "model": "z-ai/glm-5.3", "session_id": ""}}))
print(json.dumps({{
    "type": "result",
    "session_id": "local-abc",
    "exit_code": 0,
    "text": json.dumps({{"schema": "unitares.terminal_answer.v1", "status": "complete", "answer": "7"}}),
    "tokens": {{"input": 100, "output": 20, "total": 120}},
    "duration_ms": 500,
}}))
PY
""",
    )

    out, err = io.StringIO(), io.StringIO()
    env = {
        "HA_CLI": str(fake),
        "HA_PROMPT": "--leading-dash check 3+4",
        "HA_TIMEOUT_S": "30",
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "USER": "tester",
        "TMPDIR": str(tmp_path),
        "AGENT_ORCHESTRATOR_BEARER_TOKEN": "leak-me-not",
        "ANTHROPIC_API_KEY": "sk-ant-leak",
        "DISCORD_BOT_TOKEN": "discord-leak",
    }
    rc = hc.run(env, out=out, err=err)
    assert rc == 0, err.getvalue()

    envelope = json.loads(out.getvalue().strip())
    assert envelope["schema"] == hc.RESULT_SCHEMA
    assert envelope["status"] == "SUCCESS"
    assert envelope["model"] == "z-ai/glm-5.3"
    assert envelope["provider"] == "nous"
    assert envelope["session_id"] == "local-abc"
    assert envelope["tokens"]["total"] == 120

    seen = json.loads(captured.read_text(encoding="utf-8"))
    assert "--safe-mode" in seen["argv"]
    assert "--oneshot" in seen["argv"]
    assert "--max-turns" in seen["argv"]
    assert "--toolsets" in seen["argv"]
    assert seen["argv"][seen["argv"].index("--toolsets") + 1] == ""
    assert seen["argv"][seen["argv"].index("--provider") + 1] == "nous"
    assert seen["argv"][seen["argv"].index("-m") + 1] == "z-ai/glm-5.3"
    assert "--leading-dash check 3+4" not in seen["argv"]
    assert seen["prompt"].startswith("--leading-dash check 3+4")
    assert "Do not run commands" in seen["prompt"]
    assert "AGENT_ORCHESTRATOR_BEARER_TOKEN" not in seen["env"]
    assert "ANTHROPIC_API_KEY" not in seen["env"]
    assert "DISCORD_BOT_TOKEN" not in seen["env"]
    assert not os.path.exists(seen["cwd"])


def test_hermes_client_rejects_disallowed_tool_use(tmp_path):
    fake = _make_fake_hermes(
        tmp_path,
        """
echo '{"type":"system","subtype":"init","model":"z-ai/glm-5.3","session_id":""}'
echo '{"type":"tool_use","name":"terminal","input":{"command":"ls"}}'
echo '{"type":"result","session_id":"local-t","exit_code":0,"text":"ok"}'
""",
    )
    out, err = io.StringIO(), io.StringIO()
    rc = hc.run(
        {"HA_CLI": str(fake), "HA_PROMPT": "review", "PATH": os.environ.get("PATH", ""), "TMPDIR": str(tmp_path)},
        out=out,
        err=err,
    )
    assert rc != 0
    envelope = json.loads(out.getvalue().strip())
    assert envelope["status"] == "ERROR"
    assert "disallowed tool" in envelope["error"]
    assert envelope["response"] == ""


def test_hermes_client_rejects_stream_without_terminal_result_frame(tmp_path):
    terminal_json = json.dumps({
        "schema": ha._TERMINAL_ANSWER_SCHEMA,
        "status": "complete",
        "answer": "partial text without result frame",
    })
    fake = _make_fake_hermes(
        tmp_path,
        f"""
echo '{{"type":"system","subtype":"init","model":"z-ai/glm-5.3","session_id":""}}'
echo {json.dumps(json.dumps({"type": "text", "text": terminal_json}))}
""",
    )
    out, err = io.StringIO(), io.StringIO()
    rc = hc.run(
        {"HA_CLI": str(fake), "HA_PROMPT": "review", "PATH": os.environ.get("PATH", ""), "TMPDIR": str(tmp_path)},
        out=out,
        err=err,
    )
    assert rc != 0
    envelope = json.loads(out.getvalue().strip())
    assert envelope["status"] == "ERROR"
    assert envelope["response"] == ""
    assert "terminal result frame" in envelope["error"]


def test_hermes_client_rejects_malformed_and_multiple_result_frames(tmp_path):
    bad_exit_cli = _make_fake_hermes(
        tmp_path,
        """
echo '{"type":"system","subtype":"init","model":"z-ai/glm-5.3","session_id":""}'
echo '{"type":"result","session_id":"s1","exit_code":"1","text":"sneaky"}'
""",
    )
    out, err = io.StringIO(), io.StringIO()
    rc = hc.run(
        {"HA_CLI": str(bad_exit_cli), "HA_PROMPT": "review", "PATH": os.environ.get("PATH", ""), "TMPDIR": str(tmp_path)},
        out=out,
        err=err,
    )
    assert rc != 0
    env1 = json.loads(out.getvalue().strip())
    assert env1["status"] == "ERROR"
    assert env1["response"] == ""
    assert "non-integer exit_code" in env1["error"]

    multi_dir = tmp_path / "multi"
    multi_dir.mkdir()
    multi_cli = _make_fake_hermes(
        multi_dir,
        """
echo '{"type":"system","subtype":"init","model":"z-ai/glm-5.3","session_id":""}'
echo '{"type":"result","session_id":"s1","exit_code":1,"error":"boom","text":""}'
echo '{"type":"result","session_id":"s1","exit_code":0,"text":"ok"}'
""",
    )
    out2, err2 = io.StringIO(), io.StringIO()
    rc2 = hc.run(
        {"HA_CLI": str(multi_cli), "HA_PROMPT": "review", "PATH": os.environ.get("PATH", ""), "TMPDIR": str(tmp_path)},
        out=out2,
        err=err2,
    )
    assert rc2 != 0
    env2 = json.loads(out2.getvalue().strip())
    assert env2["status"] == "ERROR"
    assert env2["response"] == ""
    assert "boom" in env2["error"]


def test_hermes_client_preserves_nonzero_process_exit_when_frame_says_zero(tmp_path):
    fake = _make_fake_hermes(
        tmp_path,
        """
echo '{"type":"system","subtype":"init","model":"z-ai/glm-5.3","session_id":""}'
echo '{"type":"result","session_id":"s1","exit_code":0,"text":"ok"}'
exit 23
""",
    )
    out, err = io.StringIO(), io.StringIO()
    rc = hc.run(
        {"HA_CLI": str(fake), "HA_PROMPT": "review", "PATH": os.environ.get("PATH", ""), "TMPDIR": str(tmp_path)},
        out=out,
        err=err,
    )
    assert rc == 23
    envelope = json.loads(out.getvalue().strip())
    assert envelope["status"] == "ERROR"
    assert envelope["exit_code"] == 23
    assert "status 23" in envelope["error"]


def test_hermes_client_timeout_kills_child_and_cleans_workspace(tmp_path):
    marker = tmp_path / "query_path.txt"
    fake = _make_fake_hermes(
        tmp_path,
        f"""
while [ $# -gt 0 ]; do
  if [ "$1" = "--query-file" ]; then
    printf '%s' "$2" > {str(marker)!r}
  fi
  shift
done
sleep 30
""",
    )
    out, err = io.StringIO(), io.StringIO()
    rc = hc.run(
        {
            "HA_CLI": str(fake),
            "HA_PROMPT": "slow prompt",
            "HA_TIMEOUT_S": "1",
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "TMPDIR": str(tmp_path),
        },
        out=out,
        err=err,
    )
    assert rc == 124
    envelope = json.loads(out.getvalue().strip())
    assert envelope["status"] == "ERROR"
    assert "timed out" in envelope["error"]
    if marker.exists():
        qpath = marker.read_text(encoding="utf-8").strip()
        assert qpath and not os.path.exists(qpath)


def test_host_adapter_hermes_reassembles_oversized_split_envelope():
    big_answer = "A" * 70_000
    full_line = json.dumps({
        "schema": ha._HERMES_RESULT_SCHEMA,
        "status": "SUCCESS",
        "response": json.dumps({
            "schema": ha._TERMINAL_ANSWER_SCHEMA,
            "status": "complete",
            "answer": big_answer,
        }),
        "model": "z-ai/glm-5.3",
        "provider": "nous",
        "session_id": "local-big",
        "tokens": {"input": 500, "output": 20000, "total": 20500},
        "duration_ms": 4100,
        "exit_code": 0,
    })
    assert len(full_line) > 65_536
    # Mirror agent_runner.ex 65,536-byte line splitting.
    chunks = ["diagnostic line", full_line[:65_536], full_line[65_536:]]
    text, meta = ha.extract_cli_result(chunks, family="zhipu_hermes")
    assert big_answer in text
    assert meta["model_used"] == "z-ai/glm-5.3"
    assert meta["tokens_used"] == 20500


def test_hermes_client_refuses_bad_model_or_provider(tmp_path):
    fake = _make_fake_hermes(tmp_path, "exit 0\n")
    out, err = io.StringIO(), io.StringIO()
    rc = hc.run({"HA_CLI": str(fake), "HA_PROMPT": "hi", "HA_MODEL": "--bad"}, out=out, err=err)
    assert rc == 2
    assert json.loads(out.getvalue())["status"] == "ERROR"

    out2, err2 = io.StringIO(), io.StringIO()
    rc2 = hc.run({"HA_CLI": str(fake), "HA_PROMPT": "hi", "HA_PROVIDER": "--bad"}, out=out2, err=err2)
    assert rc2 == 2
    assert json.loads(out2.getvalue())["status"] == "ERROR"


def test_host_adapter_hermes_extract_and_resolution(tmp_path, monkeypatch):
    cli = _make_fake_hermes(tmp_path, "exit 0\n")
    monkeypatch.setenv("UNITARES_HERMES_CLI", str(cli))
    assert ha.host_cli_env_var("hermes:host-adapter") == "UNITARES_HERMES_CLI"
    assert ha.resolve_host_cli("hermes:host-adapter") == str(cli)

    monkeypatch.setenv("UNITARES_HOST_ADAPTER_DISABLED_HOSTS", "glm,nous")
    assert ha.host_adapter_disabled_hosts() == frozenset({"hermes:host-adapter"})
    monkeypatch.delenv("UNITARES_HOST_ADAPTER_DISABLED_HOSTS", raising=False)

    envelope_line = json.dumps({
        "schema": ha._HERMES_RESULT_SCHEMA,
        "status": "SUCCESS",
        "response": json.dumps({
            "schema": ha._TERMINAL_ANSWER_SCHEMA,
            "status": "complete",
            "answer": "GLM advice",
        }),
        "model": "z-ai/glm-5.3",
        "provider": "nous",
        "session_id": "local-99",
        "tokens": {"input": 400, "output": 50, "total": 450},
        "duration_ms": 3200,
        "exit_code": 0,
    })
    text, meta = ha.extract_cli_result([envelope_line], family="zhipu_hermes")
    assert "GLM advice" in text
    assert meta["model_used"] == "z-ai/glm-5.3"
    assert meta["models_used"] == ["z-ai/glm-5.3"]
    assert meta["model_provider"] == "nous"
    assert meta["model_reporting_status"] == "reported_by_hermes_json"
    assert meta["tokens_used"] == 450
    assert meta["duration_api_ms"] == 3200
    assert meta["provider_thread_id"] == "local-99"


def test_hermes_host_family_schema_and_direct_runner():
    assert ic.BUILTIN_DEFAULT_FAMILY["hermes:host-adapter"] == "zhipu"
    assert co._family_of("z-ai/glm-5.3") == "zhipu"
    assert co._family_of("glm-5.2") == "zhipu"
    assert co._family_of("zhipu") == "zhipu"
    assert "HERMES_HOME" in direct_runner._PASSED

    params = ConsultParams(
        brief="Review this diff",
        host_id="hermes:host-adapter",
        privacy="cloud_allowed",
    )
    assert params.effort == "thorough"

    hosts = {h["host_id"]: h for h in reg.list_inference_hosts(include_unconfigured=True)}
    assert "hermes:host-adapter" in hosts
    assert hosts["hermes:host-adapter"]["family"] == "zhipu"
    assert hosts["hermes:host-adapter"]["provider_kind"] == "hermes_host_adapter"


def test_hermes_profile_request_includes_timeout_and_model():
    req = ha._profile_request(
        "hermes:host-adapter",
        "check this",
        timeout_s=120,
        model="z-ai/glm-5.3",
    )
    assert req["profile"] == "host.hermes"
    assert req["vars"]["HA_MODEL"] == "z-ai/glm-5.3"
    assert "HA_TIMEOUT_S" in req["vars"]
    assert "check this" in req["vars"]["HA_PROMPT"]
