"""Section 12 CLI execution, capture and failure classification, against stub CLIs only."""

from __future__ import annotations

import json
import os
import re
import subprocess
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
def recovery(tmp_path):
    return {"store": CallStore(tmp_path / "private" / "score"), "clock": FakeClock(utc("2026-12-11T12:00Z"))}


@pytest.fixture
def env(tmp_path, monkeypatch, recovery):
    stub, plan = write_stub(tmp_path / "stub", monkeypatch=monkeypatch)
    configs = lane_configs(stub, tmp_path / "sandbox", tmp_path / "realhome")
    monkeypatch.setenv("HOME", str(tmp_path / "runnerhome"))
    monkeypatch.setattr(lanes.adapter("codex"), "admin_config_conflict", lambda paths=None: None)
    monkeypatch.setattr(lanes.adapter("antigravity"), "_auth_lock_path",
                        lambda: str(tmp_path / "agy-auth.lock"))
    return {"stub": stub, "plan": plan, "configs": configs, "tmp": tmp_path, **recovery}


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


@pytest.mark.parametrize("family", ["anthropic", "openai"])
@pytest.mark.parametrize("fault", ["write", "close", "short"])
def test_incomplete_stdin_rejects_valid_looking_reply(env, monkeypatch, family, fault):
    popen = subprocess.Popen

    def damaged_pipe(argv, **kwargs):
        proc = popen(argv, **kwargs)
        if kwargs.get("stdin") != subprocess.PIPE or argv[0] != str(env["stub"]):
            return proc
        pipe = proc.stdin

        class FaultyInput:
            def write(self, data):
                count = pipe.write(data[:-1])
                if fault == "write":
                    raise BrokenPipeError("write failed")
                return count if fault == "short" else len(data)

            def close(self):
                pipe.close()
                if fault == "close":
                    raise BrokenPipeError("close failed")

        proc.stdin = FaultyInput()
        return proc

    monkeypatch.setattr(subprocess, "Popen", damaged_pipe)
    outcome = call(env, family)
    assert validate_reviewer(outcome.extracted.final).valid
    assert (outcome.receipt["status"], outcome.receipt["class"]) == ("runner_error", "infrastructure")
    assert "stdin" in outcome.raw.runner_error
    assert outcome.receipt["started"] and outcome.value is None
    assert not (env["store"].call_dir(f"{family}-call") / "final.bin").exists()


@pytest.mark.parametrize("status, klass", [
    ("isolated_timeout", "itt"), ("deadline", "infrastructure"),
    ("aborted_after_invalid", "administrative"), ("execution_unknown", "uncertain"),
    ("model_refusal", "itt"), ("auth_failure", "infrastructure"),
    ("quota_exhausted", "infrastructure"), ("provider_outage", "infrastructure"),
])
def test_child_stops_before_reading_stdin(env, monkeypatch, status, klass):
    # A payload larger than the pipe makes termination break the writer even on a fast spawn.
    control = lanes.CallControl(deadline_utc=env["clock"].now() + timedelta(seconds=1))
    if status in lanes.DIAGNOSTIC_CODES:
        event = json.dumps({"type": "result", "subtype": status})
        script = f"print({event!r})"
    elif status == "execution_unknown":
        script = "raise SystemExit(3)"
    else:
        script = "import time; time.sleep(30)"
        if status == "deadline":
            monkeypatch.setattr(env["clock"], "sleep", lambda _: setattr(env["clock"], "current", control.deadline_utc))
        elif status == "aborted_after_invalid":
            monkeypatch.setattr(env["clock"], "sleep", lambda _: control.abort.set())
    stub = env["stub"]
    stub.write_text(stub.read_text().splitlines()[0] + "\n" + script + "\n")
    rules = [{"code": code, "source": "event", "match": [[["type"], "result"]],
              "path": ["subtype"], "equals": code} for code in lanes.DIAGNOSTIC_CODES]
    timeout = 1 if status == "isolated_timeout" else 15
    outcome = call(env, "anthropic", "x" * (2**20), control=control, timeout=timeout, diagnostic_map=rules)
    assert outcome.receipt["started"] and outcome.raw.stdin_error and outcome.raw.runner_error is None
    assert (outcome.receipt["status"], outcome.receipt["class"]) == (status, klass)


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


def test_google_fast_exit_inspects_silent_auth_log(env, monkeypatch):
    # Force the stub to finish before the first poll, without a stderr auth marker.
    popen = lanes.subprocess.Popen

    def exited(argv, **kwargs):
        proc = popen(argv, **kwargs)
        if argv[0] == str(env["stub"]):
            proc.wait(timeout=10)
            logs = Path(kwargs["env"]["HOME"]) / ".gemini/antigravity-cli/log"
            logs.mkdir(parents=True, exist_ok=True)
            (logs / "cli-fast.log").write_text("Print mode: silent auth failed\n")
        return proc

    set_plan(env["plan"], {"google": {"review": "crash"}})
    monkeypatch.setattr(lanes.subprocess, "Popen", exited)
    outcome = call(env, "google")
    assert outcome.raw.auth_abort and outcome.receipt["status"] == "auth_failure"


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


# ---------------------------------------------------------------------------
# Codex lane guards in the scored environment; runner errors
# ---------------------------------------------------------------------------


def test_codex_probes_run_in_the_scored_environment(env, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "secret")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy")
    outcome = call(env, "openai")
    assert outcome.receipt["status"] == "valid"
    probes = [json.loads(line) for line in (env["tmp"] / "stub" / "probes.json").read_text().splitlines()]
    assert {tuple(p["argv"][:1]) for p in probes} >= {("sandbox",), ("mcp",)}
    allowed = {"PATH", "HOME", "USER", "LANG", "TMPDIR", "LOGNAME", "SHELL", "TERM", "LC_ALL", "LC_CTYPE",
               "SSL_CERT_FILE", "SSL_CERT_DIR", "__CF_USER_TEXT_ENCODING"}
    for probe in probes:
        assert set(probe["env"]) <= allowed, probe["env"]
        assert probe["home"].startswith(str(env["tmp"] / "sandbox")) and probe["home"].endswith("/home")
    assert not (env["tmp"] / "runnerhome" / ".local").exists()
    recorded = json.loads((env["store"].call_dir("openai-call") / "codex-probe.json").read_text())
    assert recorded["verified"] is True and "HOME" in recorded["env_names"]


def test_codex_mcp_listing_failure_and_agy_lock_timeout_are_runner_errors(env, monkeypatch):
    set_plan(env["plan"], {"mcp_list": "invalid"})
    receipt = call(env, "openai", call_id="m").receipt
    assert (receipt["status"], receipt["class"], receipt["started"]) == ("runner_error", "infrastructure", False)
    agy = lanes.adapter("antigravity")

    def timeout(*args, **kwargs):
        raise agy._AuthLockTimeoutError("lock busy")

    monkeypatch.setattr(agy, "_open_auth_lock", timeout)
    receipt = call(env, "google", call_id="g").receipt
    assert (receipt["status"], receipt["class"]) == ("runner_error", "infrastructure")
    assert receipt["incident"] is not None


@pytest.mark.parametrize("models, mismatch", [
    # Amendment 1, Section 3: byte-for-byte UTF-8 equality with the pin; a case variant,
    # alias, prefix or suffixed version is a contradiction (pin_mismatch).
    (["claude-opus-5-5"], False),
    (["claude-opus-5-5", "claude-opus-5-5"], False),
    ([], False),
    (["claude-opus-5-5-20261201"], True),
    (["Claude-Opus-5-5"], True),
    (["claude-opus-5"], True),
    (["opus"], True),
    (["claude-opus-5-5 "], True),
    (["claude-opus-5-5", "claude-sonnet-9"], True),
    (["claude-sonnet-9"], True),
    (["claude-opus-5-5\ud800"], True),
])
def test_served_model_must_equal_the_pin_byte_for_byte(env, models, mismatch):
    base = lane(env, "anthropic")
    raw = lanes.RawResult(started=True, exit_code=0)
    extracted = lanes.Extracted(b"{}", list(models), [], {}, None, 0, 0, 0, [], 0)
    obs = lanes.observe(base, raw, extracted, None)
    assert obs.integrity == (["pin_mismatch"] if mismatch else [])
    if mismatch:
        assert lanes.classify(obs) == ("pin_mismatch", "integrity_breach")


@pytest.mark.parametrize("error", ["capture_error", "runner_error"])
@pytest.mark.parametrize("status", ["pin_mismatch", "tool_succeeded", "auth_failure", "quota_exhausted",
                                    "provider_outage", None])
def test_partial_stream_precedence_without_final(env, monkeypatch, error, status):
    stdout = b'{"type":"result","result":"unusable answer"}\n'
    if status == "pin_mismatch":
        stdout += b'{"type":"system","model":"wrong"}\n'
    if status == "tool_succeeded":
        stdout += b'{"type":"tool_use","ok":true}\n'
    diagnostics = [{"source": "stderr", "contains": name, "code": name}
                   for name in ("auth_failure", "quota_exhausted", "provider_outage")]
    raw = lanes.RawResult(started=True, stdout=stdout + b'{"partial":', stderr=(status or "").encode(),
                          **{error: "local failure"})
    monkeypatch.setattr(lanes, "run_process", lambda *a, **kw: raw)
    outcome = call(env, "anthropic", diagnostic_map=diagnostics)
    assert outcome.receipt["status"] == (status or error)
    directory = env["store"].call_dir(outcome.receipt["call_id"])
    assert outcome.final is None and not (directory / "final.bin").exists()
    capture = json.loads((directory / "capture.json").read_text())
    assert capture["validation"] is None


def test_unreadable_stdout_does_not_hide_stderr_or_lose_receipt(env, monkeypatch):
    directory = env["store"].call_dir("anthropic-call")
    read = Path.read_bytes

    def deny_stdout(path):
        if path == directory / "stdout.bin":
            raise OSError("stdout unavailable")
        return read(path)

    monkeypatch.setattr(Path, "read_bytes", deny_stdout)
    set_plan(env["plan"], {"anthropic": {"review": "crash"}})
    rules = [{"code": "quota_exhausted", "source": "stderr", "contains": "boom"}]
    receipt = call(env, "anthropic", diagnostic_map=rules).receipt
    assert receipt["status"] == "quota_exhausted"
    assert "stderr.bin" in receipt["raw_inventory"] and "stdout.bin" not in receipt["raw_inventory"]
    assert "stdout unavailable" in json.loads((directory / "capture.json").read_text())["capture_error"]


def test_preserved_sandbox_capture_evidence_and_incident(env):
    outcome = call(env, "google", call_id="keep")
    call_dir = env["store"].call_dir("keep")
    log = call_dir / "sandbox" / "home" / ".gemini" / "antigravity-cli" / "log" / "cli-1.log"
    assert "silent auth succeeded" in log.read_text()
    link = call_dir / "sandbox" / "home" / "Library" / "Keychains.symlink"
    assert link.read_text().endswith("Library/Keychains")
    capture = json.loads((call_dir / "capture.json").read_text())
    assert set(capture["monotonic"]) == {"start", "spawned", "ended"}
    assert capture["classification"] == {"status": "valid", "class": "observed"}
    assert outcome.receipt["incident"] is not None
    set_plan(env["plan"], {"anthropic": {"review": "crash"}})
    rules = [{"code": "quota_exhausted", "source": "stderr", "contains": "boom"}]
    call(env, "anthropic", call_id="q2", diagnostic_map=rules)
    capture = json.loads((env["store"].call_dir("q2") / "capture.json").read_text())
    assert capture["diagnostic_evidence"] == [{"code": "quota_exhausted", "source": "stderr", "rule": 0,
                                               "line": "boom"}]


# ---------------------------------------------------------------------------
# Interruption recovery: confirm the owned process group has exited
# ---------------------------------------------------------------------------


def _started(env, call_id, family="anthropic"):
    from scripts.eval.cross_review_study.core import exclusive_write_json

    exclusive_write_json(env["store"].start_path(call_id), {
        "call_id": call_id, "role": "review", "family": family, "artifact_id": "a" * 16, "repeat": 1,
        "start_utc": "2026-12-11T12:00:00.000000Z", "input_sha256": "0" * 64, "executable": "x"})
    return CallSpec(call_id, "review", family, "a" * 16, 1, True, "", validate_reviewer)


@pytest.mark.parametrize("failure", ["missing", "blocked", "timeout", "nonzero", "empty", "malformed"])
def test_recovery_requires_successful_process_inspection(recovery, monkeypatch, failure):
    from scripts.eval.cross_review_study.core import write_json_file
    from scripts.eval.cross_review_study.ledger import recover_interrupted

    def failed_ps(argv, **kwargs):
        if failure == "missing":
            raise FileNotFoundError("ps")
        if failure == "blocked":
            raise PermissionError("ps")
        if failure == "timeout":
            raise subprocess.TimeoutExpired(argv, 5)
        if failure == "nonzero":
            return subprocess.CompletedProcess(argv, 1, "1 1 S\n", "incomplete")
        return subprocess.CompletedProcess(argv, 0, "bad row" if failure == "malformed" else "", "")

    monkeypatch.setattr(subprocess, "run", failed_ps)
    spec = _started(recovery, "unknown")
    store = recovery["store"]
    write_json_file(store.call_dir("unknown") / "process.json", {"pgid": 123, "leader_start": "then"})
    with pytest.raises(StudyError, match="ps"):
        recover_interrupted(store, {"unknown": spec}, recovery["clock"])
    assert store.terminal("unknown") is None
    if failure != "malformed":
        with pytest.raises(StudyError, match="ps"):
            lanes.spawn_record(123, "stub")


def test_recovery_requires_leader_identity_before_signalling(recovery, monkeypatch):
    from scripts.eval.cross_review_study.core import write_json_file
    from scripts.eval.cross_review_study.ledger import recover_interrupted

    spec = _started(recovery, "unknown")
    store = recovery["store"]
    monkeypatch.setattr(lanes, "group_members", lambda pgid: [pgid])
    monkeypatch.setattr(lanes, "terminate_group", lambda pgid: pytest.fail("unconfirmed group"))
    write_json_file(store.call_dir("unknown") / "process.json", {"pgid": 123, "leader_start": None})
    with pytest.raises(StudyError, match="leader"):
        recover_interrupted(store, {"unknown": spec}, recovery["clock"])
    assert store.terminal("unknown") is None
    monkeypatch.setattr(lanes, "process_start_time", lambda pid: "later")
    assert not lanes.owned_group_alive({"pgid": 123, "leader_start": "then"})


def _observe_test_group(monkeypatch, proc, child=None):
    # Sandboxes can deny ps. In that case observe just the known test processes.
    try:
        subprocess.run(["ps", "-p", str(os.getpid())], capture_output=True, check=True)
    except PermissionError:
        def snapshot(*args):
            if args[0] != "-A":
                return "test-start"
            rows = ["1 1 S"]
            if proc.poll() is None:
                rows.append(f"{proc.pid} {proc.pid} S")
            if child is not None:
                try:
                    rows.append(f"{child} {os.getpgid(child)} S")
                except ProcessLookupError:
                    pass
            return "\n".join(rows)
        monkeypatch.setattr(lanes, "_ps", snapshot)


def test_recovery_terminates_a_live_shebang_group_and_keeps_partial_bytes(recovery, tmp_path, monkeypatch):
    from scripts.eval.cross_review_study.core import write_json_file
    from scripts.eval.cross_review_study.ledger import recover_interrupted

    script = tmp_path / "slow.sh"
    script.write_text("#!/bin/sh\nsleep 30\n")
    script.chmod(0o755)
    proc = subprocess.Popen([str(script)], start_new_session=True)
    try:
        _observe_test_group(monkeypatch, proc)
        spec = _started(recovery, "live")
        call_dir = recovery["store"].call_dir("live")
        write_json_file(call_dir / "process.json", lanes.spawn_record(proc.pid, str(script)))
        (call_dir / "stdout.bin").write_bytes(b"partial")
        assert lanes.owned_group_alive(json.loads((call_dir / "process.json").read_text()))
        [receipt] = recover_interrupted(recovery["store"], {"live": spec}, recovery["clock"])
        assert proc.wait(timeout=15) is not None
        assert (receipt["status"], receipt["started"], receipt["end_utc"]) == ("interrupted", True, None)
        assert receipt["raw_inventory"]["stdout.bin"]["bytes"] == 7
    finally:
        if proc.poll() is None:
            proc.kill()


def test_recovery_terminates_an_orphaned_group_member(recovery, monkeypatch):
    from scripts.eval.cross_review_study.core import write_json_file
    from scripts.eval.cross_review_study.ledger import recover_interrupted

    proc = subprocess.Popen(["/bin/sh", "-c", "sleep 30 & echo $!; read done"], start_new_session=True,
                            stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE)
    child = int(proc.stdout.readline())
    _observe_test_group(monkeypatch, proc, child)
    record = lanes.spawn_record(proc.pid, "/bin/sh")
    proc.stdin.close()
    proc.wait(timeout=10)  # the leader exits; its child stays in the group
    assert lanes.group_members(proc.pid) and proc.pid not in lanes.group_members(proc.pid)
    spec = _started(recovery, "orphan")
    write_json_file(recovery["store"].call_dir("orphan") / "process.json", record)
    [receipt] = recover_interrupted(recovery["store"], {"orphan": spec}, recovery["clock"])
    assert receipt["status"] == "interrupted" and lanes.group_members(proc.pid) == []


def test_recovery_refuses_when_a_spawn_cannot_be_confirmed(env, tmp_path):
    from scripts.eval.cross_review_study.core import write_json_file
    from scripts.eval.cross_review_study.ledger import recover_interrupted

    spec = _started(env, "unknown")
    sandbox = tmp_path / "sandbox-left"
    sandbox.mkdir()
    write_json_file(env["store"].call_dir("unknown") / "spawn.json", {"sandbox": str(sandbox)})
    with pytest.raises(StudyError, match="cannot confirm"):
        recover_interrupted(env["store"], {"unknown": spec}, env["clock"])
    sandbox.rmdir()
    [receipt] = recover_interrupted(env["store"], {"unknown": spec}, env["clock"])
    assert receipt["status"] == "interrupted"


def test_abort_before_spawn_starts_no_process(env):
    control = lanes.CallControl()
    control.abort.set()
    receipt = call(env, "anthropic", control=control, call_id="pre").receipt
    assert (receipt["status"], receipt["started"]) == ("aborted_after_invalid", False)
    assert not (env["store"].call_dir("pre") / "process.json").exists()


@pytest.mark.parametrize("model,status", [("claude-opus-5-5", "schema_invalid"),
                                           ("claude-opus-5-5\ud800", "pin_mismatch"),
                                           (float("inf"), "pin_mismatch")])
def test_surrogate_stream_writes_terminal_after_classification(env, monkeypatch, model, status):
    events = [{"type": "system", "model": model},
              {"type": "result", "subtype": "success", "result": "\ud800", "usage": {"native": "\ud800"}}]
    raw = lanes.RawResult(started=True, exit_code=0,
                          stdout=b"\n".join(json.dumps(e).encode() for e in events))
    monkeypatch.setattr(lanes, "run_process", lambda *args, **kwargs: raw)
    result = call(env, "anthropic")
    assert result.receipt["status"] == status
    assert env["store"].terminal("anthropic-call") == result.receipt
    assert result.receipt["usage"]["native"]["native"] == r"\ud800"


def test_codex_study_overrides_and_extra_config(env):
    env["configs"]["openai"]["extra_config"] = ["features.sleep_tool=false"]
    outcome = call(env, "openai", call_id="codex-overrides")
    assert outcome.receipt["status"] == "valid"
    call_dir = env["store"].call_dir("codex-overrides")
    probe = json.loads((call_dir / "codex-probe.json").read_text())
    argv = json.loads((call_dir / "argv.json").read_text())
    assert probe["verified"] is True and probe["mcp_verified"] is True
    assert "ChatGPT" in (probe["auth_status"] or "")
    for override in (*lanes.CODEX_STUDY_OVERRIDES, "features.sleep_tool=false"):
        assert override in probe["overrides"]
        assert override in argv
    assert "agents.enabled=false" in lanes.CODEX_STUDY_OVERRIDES
    # extra_config must come before CODEX_STUDY_OVERRIDES so study denials stay last.
    assert probe["overrides"].index("features.sleep_tool=false") < probe["overrides"].index("agents.enabled=false")
    # Non-OpenAI, malformed, or confinement-weakening extra_config is refused by validate_lane.
    bad_claude = {**env["configs"]["anthropic"], "extra_config": ["a=b"]}
    with pytest.raises(StudyError, match="extra_config"):
        lanes.validate_lane("anthropic", bad_claude)
    for bad_item in (
        "no_equals",
        "features.shell_tool=true",
        'web_search="live"',
        "agents.enabled=true",
        "agents={enabled=true}",
        "features={shell_tool=true}",
        'default_permissions="open"',
        'permissions.open.filesystem={":root"="read"}',
        "mcp_servers.foo.enabled=true",
        "features.apps=true",
        '"features".shell_tool=true',
    ):
        bad_codex = {**env["configs"]["openai"], "extra_config": [bad_item]}
        with pytest.raises(StudyError, match="extra_config"):
            lanes.validate_lane("openai", bad_codex)


@pytest.mark.parametrize("item", [
    {"type": "command_execution", "exit_code": 0},
    {"type": "web_search", "status": "completed"},
    {"type": "mcp_tool_call", "status": "completed"},
    {"type": "file_change", "status": "completed"},
    {"type": "collab_tool_call", "status": "completed"},
])
def test_tool_events_list_catches_all_codex_tool_types(env, item):
    lane_obj = lanes.validate_lane("openai", env["configs"]["openai"])
    stdout = (json.dumps({"type": "item.completed", "item": item}) + "\n").encode()
    raw = lanes.RawResult(started=True, exit_code=0, stdout=stdout,
                          last_message=b'{"recognized":"no","findings":[]}')
    extracted = lanes.extract(lane_obj, raw)
    assert (extracted.tool_attempts, extracted.tool_successes) == (1, 1)
    obs = lanes.observe(lane_obj, raw, extracted, validate_reviewer(raw.last_message))
    assert lanes.classify(obs) == ("tool_succeeded", "integrity_breach")

    # A denied/failed attempt records the attempt without tripping tool_succeeded.
    failed = {**item, **({"exit_code": 1} if "exit_code" in item else {"status": "failed"})}
    raw_denied = lanes.RawResult(started=True, exit_code=0,
                                 stdout=(json.dumps({"type": "item.completed", "item": failed}) + "\n").encode(),
                                 last_message=b'{"recognized":"no","findings":[]}')
    ext_denied = lanes.extract(lane_obj, raw_denied)
    assert (ext_denied.tool_attempts, ext_denied.tool_successes) == (1, 0)
    assert lanes.classify(lanes.observe(lane_obj, raw_denied, ext_denied, validate_reviewer(raw_denied.last_message))) == (
        "valid", "observed")


def test_agy_silent_auth_ok_is_captured_on_raw_result(env):
    outcome = call(env, "google", call_id="agy-auth")
    assert outcome.receipt["status"] == "valid"
    assert outcome.raw.silent_auth == "ok"
