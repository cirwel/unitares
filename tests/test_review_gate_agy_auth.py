"""Headless agy browser-block, keyring-auth flock, and silent-auth fast-abort tests for review_gate.py."""
from __future__ import annotations

import importlib.util
import json
import os
import stat
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "dev" / "review_gate.py"

_spec = importlib.util.spec_from_file_location("review_gate_agy_auth", SCRIPT)
assert _spec is not None and _spec.loader is not None
rg = importlib.util.module_from_spec(_spec)
sys.modules["review_gate_agy_auth"] = rg
_spec.loader.exec_module(rg)


def test_agy_no_browser_shims_and_ssh_connection_block_browser_launch(tmp_path, monkeypatch):
    real_home = tmp_path / "real-home"
    (real_home / "Library" / "Keychains").mkdir(parents=True)
    (real_home / ".gemini").mkdir()
    tool_dir = tmp_path / "real-tools"
    tool_dir.mkdir()
    real_tool = tool_dir / "probe-real-tool"
    real_tool.write_text("#!/bin/sh\necho REAL_TOOL_OK\n")
    real_tool.chmod(0o755)

    monkeypatch.setenv("HOME", str(real_home))
    monkeypatch.setenv("PATH", f"{tool_dir}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}")

    isolated_root = tmp_path / "isolated-root"
    isolated_root.mkdir()
    agy_home = rg.agy_isolated_home(str(isolated_root))
    assert sorted(p.name for p in Path(agy_home).iterdir()) == ["Library"]

    gh_cfg = tmp_path / "gh-cfg"
    gh_cfg.mkdir()
    agy_env = rg.reviewer_environment(str(gh_cfg), agy_home)
    assert agy_env["SSH_CONNECTION"] == "127.0.0.1 0 127.0.0.1 22"
    path_parts = agy_env["PATH"].split(os.pathsep)
    assert path_parts[0] == str(isolated_root / "no-browser-bin")
    assert str(tool_dir) in path_parts[1:]

    # Non-agy reviewers keep unaltered PATH and do not inject SSH_CONNECTION.
    monkeypatch.delenv("SSH_CONNECTION", raising=False)
    other_env = rg.reviewer_environment(str(gh_cfg), None)
    assert "SSH_CONNECTION" not in other_env
    assert other_env["PATH"] == os.environ["PATH"]

    for browser_cmd in ("open", "xdg-open"):
        proc = subprocess.run(
            [browser_cmd, "https://accounts.google.com/o/oauth2/auth"],
            env=agy_env,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 1
        assert "AGY_HEADLESS_BROWSER_BLOCKED" in proc.stderr

    real_proc = subprocess.run(["probe-real-tool"], env=agy_env, capture_output=True, text=True)
    assert real_proc.returncode == 0 and real_proc.stdout.strip() == "REAL_TOOL_OK"


def test_agy_silent_auth_failed_kills_process_group_under_1s_without_fallbacks_or_resumes(
    tmp_path, monkeypatch
):
    lock_file = tmp_path / "agy-auth.lock"
    monkeypatch.setattr(rg, "_agy_auth_lock_path", lambda: str(lock_file))
    monkeypatch.setattr(rg, "provider_state_path", lambda r: tmp_path / f"{r}-state.json")
    monkeypatch.delenv("REVIEW_AGY_MODEL", raising=False)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls_log = tmp_path / "calls.jsonl"
    child_pid_file = tmp_path / "child.pid"
    fake_agy = bin_dir / "agy"
    fake_agy.write_text(textwrap.dedent(f"""\
        #!{sys.executable}
        import json, os, pathlib, subprocess, sys, time
        with open({str(calls_log)!r}, "a") as fh:
            fh.write(json.dumps({{"argv": sys.argv[1:]}}) + "\\n")
        log_dir = pathlib.Path(os.environ["HOME"]) / ".gemini" / "antigravity-cli" / "log"
        log_dir.mkdir(parents=True, exist_ok=True)
        (log_dir / "cli-test.log").write_text(
            "2026-12-06 INFO Print mode: not authenticated, trying silent auth\\n"
            "2026-12-06 WARN Print mode: silent auth failed\\n"
        )
        # Emit both an invalid-model error and a denied-action envelope to prove
        # neither Google default-model fallback nor stall-resume runs on auth failure.
        sys.stderr.write('error: invalid model selection (--model "gemini-4-neon-high")\\n')
        sys.stderr.flush()
        sys.stdout.write(json.dumps({{
            "conversation_id": "conv-auth-fail",
            "status": "SUCCESS",
            "response": "",
            "denied_actions": ["run_command"],
        }}) + "\\n")
        sys.stdout.flush()
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        pathlib.Path({str(child_pid_file)!r}).write_text(str(child.pid))
        time.sleep(60)
    """))
    fake_agy.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}")

    out_dir = tmp_path / "out"
    out_dir.mkdir()
    started = time.monotonic()
    text, note = rg.run_reviewer("antigravity", "PROMPT", out_dir, 60)
    elapsed = time.monotonic() - started

    assert elapsed < 1.0, f"expected <1s abort on silent auth failure, took {elapsed:.3f}s"
    assert note == "antigravity CLI is not signed in (silent keyring auth failed)"
    assert "antigravity CLI is not signed in (silent keyring auth failed)" in text
    calls = [json.loads(line) for line in calls_log.read_text().splitlines()]
    assert len(calls) == 1  # zero model-fallback or stall-resume retries
    assert not (out_dir / "agy-model.txt").exists()

    if child_pid_file.exists():
        child_pid = int(child_pid_file.read_text().strip())
        # On Linux, os.kill(pid, 0) succeeds briefly while init reaps a killed
        # orphaned grandchild under multi-core load; poll briefly before failing.
        deadline = time.monotonic() + 1.0
        while True:
            try:
                os.kill(child_pid, 0)
            except ProcessLookupError:
                break
            if time.monotonic() >= deadline:
                pytest.fail(f"grandchild pid {child_pid} still alive after silent-auth kill")
            time.sleep(0.025)

    rg.remember_unavailable("antigravity", text, note)
    assert rg.provider_cooldown("antigravity") == "authentication"
    with rg._agy_model("claude-opus-5-5-high"):
        assert rg.provider_cooldown("antigravity") == "authentication"


def test_agy_oauth_browser_shim_stderr_aborts_under_1s(tmp_path, monkeypatch):
    monkeypatch.setattr(rg, "_agy_auth_lock_path", lambda: str(tmp_path / "agy-auth.lock"))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls_log = tmp_path / "calls.jsonl"
    fake_agy = bin_dir / "agy"
    fake_agy.write_text(textwrap.dedent(f"""\
        #!{sys.executable}
        import json, subprocess, sys, time
        with open({str(calls_log)!r}, "a") as fh:
            fh.write(json.dumps({{"argv": sys.argv[1:]}}) + "\\n")
        subprocess.run(["open", "https://accounts.google.com/o/oauth2/auth"])
        time.sleep(60)
    """))
    fake_agy.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}")

    out_dir = tmp_path / "out"
    out_dir.mkdir()
    started = time.monotonic()
    text, note = rg.run_reviewer("antigravity", "PROMPT", out_dir, 60)
    elapsed = time.monotonic() - started

    assert elapsed < 1.0, f"expected <1s abort when browser shim fires, took {elapsed:.3f}s"
    assert note == "antigravity CLI is not signed in (silent keyring auth failed)"
    assert "AGY_HEADLESS_BROWSER_BLOCKED" in text
    assert len(calls_log.read_text().splitlines()) == 1


def test_agy_startup_lock_releases_as_soon_as_silent_auth_succeeds(tmp_path, monkeypatch):
    assert rg._agy_auth_lock_path() == f"/tmp/unitares-agy-keyring-auth-{os.getuid()}.lock"

    lock_file = tmp_path / "agy-keyring.lock"
    monkeypatch.setattr(rg, "_agy_auth_lock_path", lambda: str(lock_file))
    events_file = tmp_path / "events.jsonl"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()

    fake_agy = bin_dir / "agy"
    fake_agy.write_text(textwrap.dedent(f"""\
        #!{sys.executable}
        import json, os, pathlib, sys, time
        prompt = sys.argv[sys.argv.index("-p") + 1]
        worker = "w1" if "WORKER_1" in prompt else "w2"
        pre_s = 0.20 if worker == "w1" else 0.02
        post_s = 0.60 if worker == "w1" else 0.02

        def rec(ev):
            with open({str(events_file)!r}, "a") as fh:
                fh.write(json.dumps({{"worker": worker, "event": ev, "t": time.monotonic()}}) + "\\n")

        rec("spawned")
        time.sleep(pre_s)
        log_dir = pathlib.Path(os.environ["HOME"]) / ".gemini" / "antigravity-cli" / "log"
        log_dir.mkdir(parents=True, exist_ok=True)
        (log_dir / "cli-turn.log").write_text("2026-12-06 INFO Print mode: silent auth succeeded\\n")
        rec("auth_logged")
        time.sleep(post_s)
        rec("turn_done")
        print(json.dumps({{
            "conversation_id": f"conv-{{worker}}",
            "status": "SUCCESS",
            "response": (
                "Examined diff.patch, files/src/mcp_handlers/support/antigravity_cli_client.py, "
                "and files/scripts/dev/review_gate.py across startup lock and browser shim paths; "
                "verified no regressions or unhandled error conditions.\\nVERDICT: CLEAN\\n"
            ),
        }}))
    """))
    fake_agy.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}")

    out1 = tmp_path / "out1"
    out2 = tmp_path / "out2"
    out1.mkdir()
    out2.mkdir()
    results: dict[str, tuple[str, str]] = {}

    def run_one(name: str, prompt: str, out: Path) -> None:
        results[name] = rg.run_reviewer("antigravity", prompt, out, 30)

    t1 = threading.Thread(target=run_one, args=("w1", "WORKER_1", out1))
    t2 = threading.Thread(target=run_one, args=("w2", "WORKER_2", out2))
    t1.start()
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if events_file.exists() and '"w1"' in events_file.read_text():
            break
        time.sleep(0.01)
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    assert results["w1"][1] == "exit 0" and results["w2"][1] == "exit 0"
    assert stat.S_IMODE(lock_file.stat().st_mode) == 0o600

    events = [json.loads(line) for line in events_file.read_text().splitlines()]
    by_key = {(e["worker"], e["event"]): e["t"] for e in events}
    assert by_key[("w2", "spawned")] >= by_key[("w1", "auth_logged")]
    assert by_key[("w2", "turn_done")] < by_key[("w1", "turn_done")]


def test_agy_contended_auth_lock_bounds_wait_and_deducts_from_budget(tmp_path, monkeypatch):
    import fcntl

    lock_file = tmp_path / "agy-contended.lock"
    monkeypatch.setattr(rg, "_agy_auth_lock_path", lambda: str(lock_file))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls_log = tmp_path / "calls.jsonl"
    fake_agy = bin_dir / "agy"
    fake_agy.write_text(textwrap.dedent(f"""\
        #!{sys.executable}
        import pathlib, time
        with open({str(calls_log)!r}, "a") as fh:
            fh.write("spawned\\n")
        time.sleep(10)
    """))
    fake_agy.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}")

    # Case 1: Lock held past the 1s budget -> times out at ~1s without spawning agy.
    out1 = tmp_path / "out1"
    out1.mkdir()
    holder_fd = os.open(str(lock_file), os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(holder_fd, fcntl.LOCK_EX)
    try:
        started = time.monotonic()
        _, note1 = rg.run_reviewer("antigravity", "PROMPT", out1, 1)
        elapsed1 = time.monotonic() - started
    finally:
        fcntl.flock(holder_fd, fcntl.LOCK_UN)
        os.close(holder_fd)

    assert note1 == "killed at the 1s budget"
    assert 0.9 <= elapsed1 < 1.6, f"expected ~1s bounded lock timeout, got {elapsed1:.3f}s"
    assert not calls_log.exists()

    # Case 2: Lock held for 0.4s of a 1s budget -> remaining wait is ~0.6s (total ~1.0s).
    out2 = tmp_path / "out2"
    out2.mkdir()
    holder_fd2 = os.open(str(lock_file), os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(holder_fd2, fcntl.LOCK_EX)

    def release_soon() -> None:
        time.sleep(0.4)
        fcntl.flock(holder_fd2, fcntl.LOCK_UN)
        os.close(holder_fd2)

    releaser = threading.Thread(target=release_soon)
    releaser.start()
    started2 = time.monotonic()
    _, note2 = rg.run_reviewer("antigravity", "PROMPT", out2, 1)
    elapsed2 = time.monotonic() - started2
    releaser.join(timeout=5)

    assert note2 == "killed at the 1s budget"
    assert elapsed2 < 1.35, f"lock wait was not deducted from budget (took {elapsed2:.3f}s)"

