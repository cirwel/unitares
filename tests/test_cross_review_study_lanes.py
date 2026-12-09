"""Section 12 CLI execution, capture and failure classification, against stub CLIs only."""

from __future__ import annotations

import json
import re
import time
from datetime import timedelta
from pathlib import Path

import pytest

from scripts.eval.cross_review_study import lanes
from scripts.eval.cross_review_study.core import PROTOCOL_RELPATH, StudyError, reviewer_message
from scripts.eval.cross_review_study.ledger import CallSpec, CallStore, execute
from scripts.eval.cross_review_study.replies import Validation, validate_reviewer
from tests.helpers.cross_review_study import FakeClock, lane_configs, set_plan, utc, write_stub

REPO = Path(__file__).resolve().parents[1]
MATERIAL = "FILE F.py\n@@\nO1 N1 |  a = 1\nN2 | +b = a"


@pytest.fixture
def env(tmp_path, monkeypatch):
    stub, plan = write_stub(tmp_path / "stub")
    configs = lane_configs(stub, tmp_path / "sandbox", tmp_path / "realhome")
    monkeypatch.setenv("HOME", str(tmp_path / "runnerhome"))
    monkeypatch.setattr(lanes.adapter("codex"), "admin_config_conflict", lambda paths=None: None)
    monkeypatch.setattr(lanes.adapter("antigravity"), "_auth_lock_path",
                        lambda: str(tmp_path / "agy-auth.lock"))
    return {"stub": stub, "plan": plan, "configs": configs, "tmp": tmp_path,
            "store": CallStore(tmp_path / "private" / "score"), "clock": FakeClock(utc("2026-12-11T12:00Z"))}


def lane(env, family, **changes):
    config = {**env["configs"][family], **changes}
    return lanes.validate_lane(family, config)


def call(env, family, message=None, *, control=None, timeout=None, call_id=None, **lane_changes):
    spec = CallSpec(call_id or f"{family}-call", "review", family, "a" * 16, 1, True,
                    message or reviewer_message(MATERIAL), validate_reviewer)
    return execute(env["store"], spec, lane(env, family, **lane_changes), clock=env["clock"],
                   control=control or lanes.CallControl(), timeout_seconds=timeout)


def protocol_row(name: str) -> str:
    text = (REPO / PROTOCOL_RELPATH).read_text(encoding="utf-8")
    return re.search(rf"^\| {name} \| `([^`]*)`", text, re.M).group(1)


def render(argv):
    return " ".join('""' if a == "" else a for a in argv)


def test_argument_vectors_match_the_registered_table():
    assert render(lanes.claude_argv("/x/claude")[1:]) == protocol_row("Claude")
    codex = lanes.codex_argv("/x/codex", ["<lane-args>"], "<empty-workdir>", "<private-last-file>")
    assert render(codex[1:]) == protocol_row("Codex")
    assert render(lanes.gemini_argv("/x/agy", "<whole-message>", False)[1:]) == protocol_row("Gemini")
    assert lanes.gemini_argv("/x/agy", "m", True)[-2:] == ["--effort", "high"]


def test_claude_call_from_empty_environment(env, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "secret")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy")
    outcome = call(env, "anthropic")
    receipt = outcome.receipt
    assert (receipt["status"], receipt["class"], receipt["started"]) == ("valid", "observed", True)
    assert receipt["effective_model"] == "claude-opus-5-5"
    assert receipt["usage"]["input"] == 10 and receipt["usage"]["reasoning"] is None
    assert receipt["recognized"] == "no" and receipt["finding_count"] == 1
    logged = json.loads((env["tmp"] / "stub" / "argv-anthropic.json").read_text().splitlines()[-1])
    assert set(logged["env"]) <= {"PATH", "HOME", "USER", "LANG", "TMPDIR", "LOGNAME", "SHELL", "TERM",
                                  "LC_ALL", "LC_CTYPE", "SSL_CERT_FILE", "SSL_CERT_DIR", "__CF_USER_TEXT_ENCODING"}
    assert "ANTHROPIC_API_KEY" not in logged["env"] and "HTTPS_PROXY" not in logged["env"]
    assert logged["argv"] == lanes.claude_argv(str(env["stub"]))[1:]
    assert logged["cwd"].endswith("/work") and logged["home"].endswith("/home")
    call_dir = env["store"].call_dir("anthropic-call")
    assert json.loads((call_dir / "start.json").read_text())["input_sha256"] == receipt["input_sha256"]
    assert (call_dir / "final.bin").exists() and not Path(logged["cwd"]).exists()


def test_codex_call_uses_lane_guards_and_last_message(env):
    outcome = call(env, "openai")
    assert outcome.receipt["status"] == "valid"
    assert outcome.receipt["effective_model"] is None
    assert outcome.receipt["usage"]["reasoning"] == 4
    logged = json.loads((env["tmp"] / "stub" / "argv-openai.json").read_text().splitlines()[-1])
    argv = logged["argv"]
    assert argv[:2] == ["exec", "--ignore-user-config"]
    overrides = [argv[i + 1] for i, a in enumerate(argv) if a == "-c"]
    assert "model_reasoning_effort=high" in overrides and "project_doc_max_bytes=0" in overrides
    assert any(o.startswith("default_permissions=") for o in overrides)
    assert any(o.startswith("features.plugins=false") for o in overrides)
    last = argv[argv.index("--output-last-message") + 1]
    assert Path(last).parent == env["store"].call_dir("openai-call")
    assert argv[-1] == "-" and "--sandbox" not in argv


def test_codex_admin_configuration_refuses(env, monkeypatch):
    monkeypatch.setattr(lanes.adapter("codex"), "admin_config_conflict",
                        lambda paths=None: "/etc/codex/config.toml")
    receipt = call(env, "openai").receipt
    assert (receipt["status"], receipt["class"], receipt["started"]) == ("runner_error", "infrastructure", False)


def test_gemini_auth_marker_aborts_immediately(env):
    set_plan(env["plan"], {"google": {"review": "auth_failure"}})
    started = time.monotonic()
    receipt = call(env, "google").receipt
    assert time.monotonic() - started < 15
    assert (receipt["status"], receipt["class"]) == ("auth_failure", "infrastructure")


def test_gemini_normal_call(env):
    outcome = call(env, "google")
    assert outcome.receipt["status"] == "valid"
    assert outcome.receipt["effective_model"] == "gemini-4-neon-high"
    logged = json.loads((env["tmp"] / "stub" / "argv-google.json").read_text().splitlines()[-1])
    assert logged["argv"][0] == "-p" and logged["argv"][1] == reviewer_message(MATERIAL)
    home = Path(logged["home"])
    assert home.name == "home"


def test_timeout_terminates_owned_group(env):
    set_plan(env["plan"], {"anthropic": {"review": "hang"}})
    receipt = call(env, "anthropic", timeout=1).receipt
    assert (receipt["status"], receipt["class"]) == ("isolated_timeout", "itt")
    assert receipt["elapsed_ms"] < 10_000


def test_deadline_and_abort(env):
    set_plan(env["plan"], {"anthropic": {"review": "hang"}})
    control = lanes.CallControl(deadline_utc=env["clock"].now() - timedelta(seconds=1))
    receipt = call(env, "anthropic", control=control, call_id="d").receipt
    assert (receipt["status"], receipt["class"]) == ("deadline", "infrastructure")
    control = lanes.CallControl()
    control.abort.set()
    receipt = call(env, "anthropic", control=control, call_id="x").receipt
    assert (receipt["status"], receipt["class"]) == ("aborted_after_invalid", "administrative")


def test_nonzero_exit_and_diagnostic_mapping(env):
    set_plan(env["plan"], {"anthropic": {"review": "crash"}})
    receipt = call(env, "anthropic", call_id="u").receipt
    assert (receipt["status"], receipt["class"]) == ("execution_unknown", "uncertain")
    rules = [{"code": "quota_exhausted", "source": "stderr", "contains": "boom"}]
    receipt = call(env, "anthropic", call_id="q", diagnostic_map=rules).receipt
    assert (receipt["status"], receipt["class"]) == ("quota_exhausted", "infrastructure")


def test_pin_mismatch_and_successful_tool_are_integrity_breaches(env):
    paths = dict(env["configs"]["anthropic"]["field_paths"])
    paths["effective_model"] = {"match": [[["type"], "system"]], "path": ["subtype"]}
    receipt = call(env, "anthropic", call_id="p", field_paths=paths).receipt
    assert (receipt["status"], receipt["class"]) == ("pin_mismatch", "integrity_breach")
    paths = dict(env["configs"]["anthropic"]["field_paths"])
    paths["tool_events"] = {"match": [[["type"], "system"]], "success": {"path": ["subtype"], "equals": "init"}}
    receipt = call(env, "anthropic", call_id="t", field_paths=paths).receipt
    assert (receipt["status"], receipt["class"]) == ("tool_succeeded", "integrity_breach")


def test_sandbox_refuses_instruction_file_ancestor(env, tmp_path):
    parent = tmp_path / "proj"
    parent.mkdir()
    (parent / "CLAUDE.md").write_text("x")
    receipt = call(env, "anthropic", call_id="s", sandbox_parent=str(parent / "sandbox")).receipt
    assert (receipt["status"], receipt["started"]) == ("runner_error", False)


def test_validate_lane_refusals(env):
    good = env["configs"]["google"]
    with pytest.raises(StudyError):
        lanes.validate_lane("google", {**good, "credential_links": ["Library/Keychains", ".gemini"]})
    with pytest.raises(StudyError):
        lanes.validate_lane("anthropic", {**env["configs"]["anthropic"], "env": {"PATH": "/bin", "HOME": "/x"}})
    with pytest.raises(StudyError):
        lanes.validate_lane("anthropic", {**env["configs"]["anthropic"], "effort_flag": True})
    with pytest.raises(StudyError):
        lanes.validate_lane("openai", {**env["configs"]["openai"],
                                       "field_paths": env["configs"]["anthropic"]["field_paths"]})


@pytest.mark.parametrize("obs, expected", [
    (lanes.Observation(integrity=["packet_mismatch", "tool_succeeded"], diagnostics=["auth_failure"]),
     ("tool_succeeded", "integrity_breach")),
    (lanes.Observation(integrity=["leakage"]), ("leakage", "integrity_breach")),
    (lanes.Observation(integrity=["integrity_failure"]), ("integrity_failure", "integrity_breach")),
    (lanes.Observation(aborted=True, diagnostics=["auth_failure"]), ("aborted_after_invalid", "administrative")),
    (lanes.Observation(diagnostics=["quota_exhausted", "auth_failure"]), ("auth_failure", "infrastructure")),
    (lanes.Observation(diagnostics=["provider_outage"], timed_out=True), ("provider_outage", "infrastructure")),
    (lanes.Observation(runner_error=True), ("runner_error", "infrastructure")),
    (lanes.Observation(capture_error=True), ("capture_error", "infrastructure")),
    (lanes.Observation(interrupted=True), ("interrupted", "infrastructure")),
    (lanes.Observation(deadline=True, timed_out=True), ("deadline", "infrastructure")),
    (lanes.Observation(timed_out=True, diagnostics=["model_refusal"]), ("isolated_timeout", "itt")),
    (lanes.Observation(diagnostics=["model_refusal"], exit_code=1), ("model_refusal", "itt")),
    (lanes.Observation(exit_code=1), ("execution_unknown", "uncertain")),
    (lanes.Observation(exit_code=0, terminal_error=True), ("execution_unknown", "uncertain")),
    (lanes.Observation(exit_code=0, validation=Validation("empty_final", None, "")), ("empty_final", "itt")),
    (lanes.Observation(exit_code=0, validation=Validation("oversize_output", None, "")), ("oversize_output", "itt")),
    (lanes.Observation(exit_code=0, validation=Validation("schema_invalid", None, "")), ("schema_invalid", "itt")),
    (lanes.Observation(exit_code=0, validation=Validation("valid", {}, "")), ("valid", "observed")),
])
def test_classification_first_matching_row(obs, expected):
    assert lanes.classify(obs) == expected


def test_extraction_terminal_and_deltas_never_concatenate_other_events(env):
    stdout = b"\n".join(json.dumps(e).encode() for e in [
        {"type": "assistant", "text": "analysis"}, {"type": "delta", "text": "{\"a\":"},
        {"type": "echo", "text": "prompt"}, {"type": "delta", "text": "1}"},
        {"type": "result", "result": "final"}])
    raw = lanes.RawResult(started=True, exit_code=0, stdout=stdout)
    terminal = lane(env, "anthropic")
    assert lanes.extract(terminal, raw).final == b"final"
    paths = dict(env["configs"]["anthropic"]["field_paths"])
    paths["final"] = {"mode": "deltas", "match": [[["type"], "delta"]], "path": ["text"]}
    assert lanes.extract(lane(env, "anthropic", field_paths=paths), raw).final == b'{"a":1}'
