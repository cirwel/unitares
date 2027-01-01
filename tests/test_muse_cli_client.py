"""Tests for muse_cli_client.py and muse:host-adapter wiring."""

from __future__ import annotations

import io
import json
from pathlib import Path

from src import inference_config as ic
from src.mcp_handlers.schemas.core import ConsultParams
from src.mcp_handlers.support import consultation as co
from src.mcp_handlers.support import host_adapter as ha
from src.mcp_handlers.support import inference_registry as reg
from src.mcp_handlers.support import muse_cli_client as mc


def _make_fake_muse(tmp_path: Path, body: str) -> Path:
    script = tmp_path / "fake-muse"
    script.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    script.chmod(0o755)
    return script


def test_parse_exec_jsonl_reads_terminal_text_and_model():
    stdout = "\n".join([
        json.dumps({
            "payload_type": "run.output.delta",
            "stream": {"id": "sess-1"},
            "payload": {"kind": "run_output_delta", "text": "hello "},
        }),
        json.dumps({
            "payload_type": "run.usage",
            "payload": {"kind": "run_usage", "models": [
                {"model": "muse-wonder-1.0", "input_tokens": 10, "output_tokens": 2,
                 "cached_tokens": 0, "reasoning_tokens": 1},
            ]},
        }),
        json.dumps({
            "payload_type": "run.terminal.completed",
            "payload": {"kind": "run_terminal", "terminal": "completed", "text": "hello world"},
        }),
    ])
    parsed = mc.parse_exec_jsonl(stdout)
    assert parsed["response"] == "hello world"
    assert parsed["model"] == "muse-wonder-1.0"
    assert parsed["session_id"] == "sess-1"
    assert parsed["tokens"]["total"] == 13
    assert parsed["tools"] == []
    assert parsed["has_terminal"] is True


def test_muse_client_runs_read_only_exec(tmp_path):
    captured = tmp_path / "captured.json"
    fake = _make_fake_muse(
        tmp_path,
        f"""
python3 - "$0" "$@" <<'PY'
import json, os, sys
args = sys.argv[2:]
qpath = args[args.index("--prompt-file") + 1]
with open(qpath, encoding="utf-8") as fh:
    prompt_text = fh.read()
with open({str(captured)!r}, "w", encoding="utf-8") as fh:
    json.dump({{"argv": args, "prompt": prompt_text, "cwd": os.getcwd()}}, fh)
print(json.dumps({{
    "payload_type": "run.terminal.completed",
    "stream": {{"id": "sess-muse"}},
    "payload": {{"kind": "run_terminal", "terminal": "completed",
                "text": json.dumps({{"schema": "unitares.terminal_answer.v1",
                                    "status": "complete", "answer": "7"}})}},
}}))
print(json.dumps({{
    "payload_type": "run.usage",
    "payload": {{"kind": "run_usage", "models": [{{"model": "muse-wonder-1.0",
        "input_tokens": 4, "output_tokens": 1, "cached_tokens": 0, "reasoning_tokens": 0}}]}},
}}))
PY
""",
    )
    out, err = io.StringIO(), io.StringIO()
    rc = mc.run({"HA_CLI": str(fake), "HA_PROMPT": "1+6?", "HOME": str(tmp_path)}, out=out, err=err)
    assert rc == 0, err.getvalue()
    envelope = json.loads(out.getvalue())
    assert envelope["status"] == "SUCCESS"
    captured_data = json.loads(captured.read_text())
    assert "--preset" in captured_data["argv"]
    assert "empty" in captured_data["argv"]
    assert "--disable-shell" in captured_data["argv"]
    assert "--disable-write" in captured_data["argv"]
    assert "Do not run commands" in captured_data["prompt"]


def test_muse_empty_terminal_is_an_error_with_a_reason():
    parsed = mc.parse_exec_jsonl("\n".join([
        json.dumps({
            "payload_type": "run.terminal.completed",
            "payload": {"kind": "run_terminal", "terminal": "", "text": "hello"},
        }),
    ]))
    assert parsed["has_terminal"] is True
    assert parsed["terminal"] == ""
    assert parsed["error"]


def test_whitespace_ha_model_falls_back_to_default_model():
    assert mc.resolve_model({
        "HA_MODEL": "   ",
        "HA_DEFAULT_MODEL": "muse-custom",
    }) == "muse-custom"


def test_muse_host_family_schema_and_profile():
    assert ic.BUILTIN_DEFAULT_FAMILY["muse:host-adapter"] == "meta"
    assert co._family_of("muse-wonder-1.0") == "meta"
    assert co._family_of("amuse") is None
    assert co._family_of("museum") is None
    assert co._family_of("amuse-code") is None
    assert co._family_of("llama-4-maverick") == "meta"
    assert co._family_of("llama3.3:70b") == "meta"
    params = ConsultParams(brief="Review this", host_id="muse:host-adapter", privacy="cloud_allowed")
    assert params.effort == "thorough"
    hosts = {h["host_id"]: h for h in reg.list_inference_hosts(include_unconfigured=True)}
    assert hosts["muse:host-adapter"]["family"] == "meta"
    req = ha._profile_request("muse:host-adapter", "check this", timeout_s=90, model="muse-wonder-1.0")
    assert req["profile"] == "host.muse"
    assert req["vars"]["HA_MODEL"] == "muse-wonder-1.0"
