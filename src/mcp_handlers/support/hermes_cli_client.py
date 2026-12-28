"""One-shot Hermes Agent (`hermes`) client for the host adapter.

The host adapter executes this file inside the orchestrator child (or direct
runner), the same way it runs ``claude_cli_client.py`` and
``antigravity_cli_client.py``. It runs Hermes in strict read-only advisory
mode against the configured provider/model (default: Nous Portal
``z-ai/glm-5.3``, the ``zhipu`` model family):

* **Prompt via ``--query-file``.** The prompt (plus a short text-only guard) is
  written to a ``0600`` file inside a fresh temporary workspace and passed with
  ``--query-file``, avoiding ``ARG_MAX`` limits, ``ps`` argv exposure, and
  leading-``-`` option parsing.
* **Fixed read-only flags.** ``--oneshot --format stream-json --safe-mode
  --max-turns 1 --toolsets "" --source tool`` disables user config,
  ``AGENTS.md``/``SOUL.md``/memory injection, plugins, MCP servers, and all
  toolsets, and keeps ephemeral consult runs out of user session lists.
  Any unexpected ``tool_use`` frame in the stream is flagged as an error.
* **An empty working directory.** A fresh temporary directory, refused if any
  parent holds ``.git``, ``.agents``, or ``AGENTS.md``, so no repository or
  project instructions are in reach.
* **An allowlisted environment.** Passes only what Hermes needs to locate its
  runtime and OAuth credentials (``HOME``, ``HERMES_HOME``, ``PATH``, ``USER``,
  locale, proxy, CA bundle). No daemon/orchestrator tokens, ``UNITARES_*``, or
  console API keys are forwarded.

Prints exactly one JSON line with schema ``unitares.hermes_cli_result.v1`` and
exits 0 only when Hermes exited 0, attempted no tools, reported no error, and
returned a non-empty response. Stdlib only.
"""

from __future__ import annotations

import getpass
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, TextIO

RESULT_SCHEMA = "unitares.hermes_cli_result.v1"

#: Default provider and model: GLM-5.3 served through Nous Portal (zhipu family).
DEFAULT_PROVIDER = "nous"
DEFAULT_MODEL = "z-ai/glm-5.3"

#: Matches scripts/ops/orchestrator-profiles.py MODEL_PATTERN: no leading ``-``.
MODEL_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/\[\]-]{0,127}")
PROVIDER_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")

DEFAULT_TIMEOUT_S = 225
MAX_TIMEOUT_S = 3600
# Bounded so SIGTERM wait + post-SIGKILL reap stay well inside the host
# adapter's 8-second outer grace window.
KILL_GRACE_S = 3

TEXT_ONLY = (
    "\n\nDo not run commands, read files, or use any tools. Everything you need "
    "is above. Answer directly with the JSON object as your final text reply."
)

ENV_ALLOWLIST = (
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "TMPDIR", "TERM",
    "LANG", "LC_ALL", "LC_CTYPE", "XDG_RUNTIME_DIR", "HERMES_HOME",
    "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "https_proxy", "http_proxy", "no_proxy",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS",
)

PROJECT_MARKERS = (".git", ".agents", "AGENTS.md")


class Refusal(Exception):
    def __init__(self, message: str, code: int = 2) -> None:
        super().__init__(message)
        self.code = code


def hermes_env(environ: dict[str, str]) -> dict[str, str]:
    """The allowlisted child environment, with ``USER`` always present."""
    env = {key: environ[key] for key in ENV_ALLOWLIST if environ.get(key)}
    if "USER" not in env:
        try:
            env["USER"] = getpass.getuser()
        except Exception:  # noqa: BLE001 - leave unset rather than guess
            pass
    return env


def resolve_provider(environ: dict[str, str]) -> str:
    raw = (environ.get("HA_PROVIDER") or environ.get("HA_DEFAULT_PROVIDER") or "").strip()
    provider = raw or DEFAULT_PROVIDER
    if not PROVIDER_PATTERN.fullmatch(provider):
        raise Refusal("HA_PROVIDER is not a valid provider name")
    return provider


def resolve_model(environ: dict[str, str]) -> str:
    raw = (environ.get("HA_MODEL") or environ.get("HA_DEFAULT_MODEL") or "").strip()
    model = raw or DEFAULT_MODEL
    if not MODEL_PATTERN.fullmatch(model):
        raise Refusal("HA_MODEL is not a valid model name")
    return model


def command(environ: dict[str, str], query_file: str) -> tuple[list[str], str, str]:
    cli = (environ.get("HA_CLI") or "").strip()
    if not cli or not os.path.isabs(cli):
        raise Refusal("HA_CLI must be an absolute path")
    if not (os.path.isfile(cli) and os.access(cli, os.X_OK)):
        raise Refusal(f"Hermes CLI {cli} is not an executable file", 127)
    provider = resolve_provider(environ)
    model = resolve_model(environ)
    cmd = [
        cli,
        "chat",
        "--query-file", query_file,
        "--oneshot",
        "--format", "stream-json",
        "--safe-mode",
        "--max-turns", "1",
        "--toolsets", "",
        "--source", "tool",
        "--provider", provider,
        "-m", model,
    ]
    return cmd, provider, model


def timeout_s(environ: dict[str, str]) -> int:
    raw = (environ.get("HA_TIMEOUT_S") or "").strip()
    if not raw:
        return DEFAULT_TIMEOUT_S
    if not raw.isdigit() or not 1 <= int(raw) <= MAX_TIMEOUT_S:
        raise Refusal(f"HA_TIMEOUT_S must be a whole number of seconds, 1 to {MAX_TIMEOUT_S}")
    return int(raw)


def _isolated(root: str) -> bool:
    return not any(
        (parent / marker).exists()
        for parent in Path(root).resolve().parents
        for marker in PROJECT_MARKERS
    )


def _signal_group(pgid: int, sig: int) -> None:
    try:
        os.killpg(pgid, sig)
    except OSError:
        pass


def _stop(proc: subprocess.Popen) -> None:
    _signal_group(proc.pid, signal.SIGTERM)
    try:
        proc.wait(timeout=KILL_GRACE_S)
    except subprocess.TimeoutExpired:
        pass
    _signal_group(proc.pid, signal.SIGKILL)


def parse_stream_json(stdout: str) -> dict[str, Any]:
    """Parse Hermes ``--format stream-json`` JSONL output."""
    init_model: str | None = None
    session_id: str | None = None
    disallowed_tools: list[str] = []
    result_frame: dict[str, Any] | None = None
    result_frame_count = 0
    first_error: str | None = None
    stream_error: str | None = None
    text_deltas: list[str] = []

    for line in stdout.splitlines():
        stripped = line.strip()
        if not stripped or not stripped.startswith("{"):
            continue
        try:
            frame = json.loads(stripped)
        except ValueError:
            continue
        if not isinstance(frame, dict):
            continue

        ftype = frame.get("type")
        if ftype == "system" and frame.get("subtype") == "init":
            m = frame.get("model")
            if isinstance(m, str) and m.strip():
                init_model = m.strip()
            sid = frame.get("session_id")
            if isinstance(sid, str) and sid.strip():
                session_id = sid.strip()
        elif ftype == "text":
            chunk = frame.get("text")
            if isinstance(chunk, str) and chunk:
                text_deltas.append(chunk)
        elif ftype == "tool_use":
            name = str(frame.get("name") or "unknown").strip() or "unknown"
            disallowed_tools.append(name)
        elif ftype == "result":
            result_frame_count += 1
            raw_err = frame.get("error")
            if isinstance(raw_err, str) and raw_err.strip() and first_error is None:
                first_error = raw_err.strip()
            if "exit_code" in frame and type(frame.get("exit_code")) is not int:
                stream_error = "Hermes CLI result frame has non-integer exit_code"
            result_frame = frame
            if init_model is None:
                m = frame.get("model")
                if isinstance(m, str) and m.strip():
                    init_model = m.strip()
            sid = frame.get("session_id")
            if isinstance(sid, str) and sid.strip():
                session_id = sid.strip()

    if result_frame_count > 1 and stream_error is None:
        stream_error = (
            f"Hermes CLI emitted {result_frame_count} terminal result frames (expected 1)"
        )

    response = ""
    tokens: dict[str, int] = {}
    duration_ms: int | None = None
    result_exit: int | None = None
    error: str | None = first_error

    if result_frame is not None:
        raw_text = result_frame.get("text")
        if isinstance(raw_text, str) and raw_text:
            response = raw_text
        elif text_deltas:
            response = "".join(text_deltas)
        raw_tokens = result_frame.get("tokens")
        if isinstance(raw_tokens, dict):
            tokens = {
                k: v for k, v in raw_tokens.items()
                if isinstance(k, str) and type(v) is int and v >= 0
            }
        raw_dur = result_frame.get("duration_ms")
        if type(raw_dur) is int and raw_dur >= 0:
            duration_ms = raw_dur
        raw_exit = result_frame.get("exit_code")
        if type(raw_exit) is int:
            result_exit = raw_exit

    return {
        "model": init_model,
        "session_id": session_id,
        "response": response,
        "tokens": tokens,
        "duration_ms": duration_ms,
        "result_exit_code": result_exit,
        "error": error,
        "stream_error": stream_error,
        "disallowed_tools": disallowed_tools,
        "has_result_frame": result_frame_count == 1,
        "result_frame_count": result_frame_count,
    }


def _emit(out: TextIO, payload: dict[str, Any]) -> None:
    out.write(json.dumps(payload, separators=(",", ":")) + "\n")
    out.flush()


def _error_headline(stderr: str) -> str | None:
    for line in stderr.splitlines():
        cleaned = line.strip()
        if cleaned and not cleaned.startswith(("Session:", "session_id:")):
            return cleaned[:300]
    return None


def run(environ: dict[str, str], out: TextIO = sys.stdout, err: TextIO = sys.stderr) -> int:
    try:
        prompt = environ.get("HA_PROMPT", "")
        if not prompt.strip():
            raise Refusal("HA_PROMPT is empty")
        budget = timeout_s(environ)
        # Validate CLI, provider, and model before creating temp files.
        _, provider, model = command(environ, "/dev/null")
    except Refusal as refusal:
        _emit(out, {
            "schema": RESULT_SCHEMA,
            "status": "ERROR",
            "response": "",
            "model": None,
            "provider": None,
            "session_id": None,
            "tokens": {},
            "duration_ms": None,
            "exit_code": refusal.code,
            "error": str(refusal),
        })
        err.write(f"hermes_cli_client: {refusal}\n")
        return refusal.code

    with tempfile.TemporaryDirectory(prefix="unitares-hermes-lane-") as root:
        if not _isolated(root):
            msg = "the temporary directory is inside a project (a parent holds .git, .agents, or AGENTS.md)"
            _emit(out, {
                "schema": RESULT_SCHEMA,
                "status": "ERROR",
                "response": "",
                "model": None,
                "provider": provider,
                "session_id": None,
                "tokens": {},
                "duration_ms": None,
                "exit_code": 2,
                "error": msg,
            })
            err.write(f"hermes_cli_client: {msg}\n")
            return 2

        workspace = os.path.join(root, "workspace")
        os.mkdir(workspace, 0o700)
        prompt_file = os.path.join(root, "prompt.txt")
        fd = os.open(prompt_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            fh = os.fdopen(fd, "w", encoding="utf-8")
        except Exception:
            os.close(fd)
            raise
        with fh:
            fh.write(prompt + TEXT_ONLY)

        cmd, provider, model = command(environ, prompt_file)
        child_env = hermes_env(environ)

        try:
            proc = subprocess.Popen(
                cmd,
                cwd=workspace,
                env=child_env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                start_new_session=True,
            )
        except OSError as exc:
            msg = f"could not start Hermes CLI: {exc}"
            _emit(out, {
                "schema": RESULT_SCHEMA,
                "status": "ERROR",
                "response": "",
                "model": None,
                "provider": provider,
                "session_id": None,
                "tokens": {},
                "duration_ms": None,
                "exit_code": 127,
                "error": msg,
            })
            err.write(f"hermes_cli_client: {msg}\n")
            return 127

        try:
            stdout, stderr = proc.communicate(timeout=budget)
        except subprocess.TimeoutExpired:
            _stop(proc)
            try:
                proc.communicate(timeout=KILL_GRACE_S)
            except Exception:  # noqa: BLE001 - best-effort reap after a kill
                pass
            msg = f"Hermes CLI timed out after {budget}s"
            _emit(out, {
                "schema": RESULT_SCHEMA,
                "status": "ERROR",
                "response": "",
                "model": None,
                "provider": provider,
                "session_id": None,
                "tokens": {},
                "duration_ms": None,
                "exit_code": 124,
                "error": msg,
            })
            err.write(f"hermes_cli_client: {msg}\n")
            return 124

        parsed = parse_stream_json(stdout or "")
        raw_proc_exit = proc.returncode if proc.returncode is not None else 1
        norm_proc_exit = raw_proc_exit if raw_proc_exit >= 0 else 128 - raw_proc_exit
        raw_result_exit = parsed["result_exit_code"]
        norm_result_exit = (
            0
            if raw_result_exit is None
            else (raw_result_exit if raw_result_exit >= 0 else 128 - raw_result_exit)
        )
        # Process failure always wins over a zero frame exit_code so a crashing
        # CLI cannot report exit status 0 or mask its real exit code.
        effective_exit = norm_proc_exit if norm_proc_exit != 0 else norm_result_exit

        error = parsed["error"]
        if parsed["disallowed_tools"]:
            names = ", ".join(dict.fromkeys(parsed["disallowed_tools"]))
            error = f"Hermes attempted disallowed tool(s) in read-only lane: {names}"
        elif not error and parsed["stream_error"]:
            error = parsed["stream_error"]
        elif not error and (norm_proc_exit != 0 or norm_result_exit != 0):
            error = _error_headline(stderr or "") or f"Hermes CLI exited with status {effective_exit}"
        elif not error and not parsed["has_result_frame"]:
            error = "Hermes CLI stream ended without a terminal result frame"
        elif not error and not parsed["response"].strip():
            error = "Hermes CLI returned an empty response"

        ok = (
            norm_proc_exit == 0
            and norm_result_exit == 0
            and parsed["has_result_frame"]
            and parsed["stream_error"] is None
            and error is None
            and bool(parsed["response"].strip())
        )
        exit_code = 0 if ok else (effective_exit if effective_exit > 0 else 1)
        _emit(out, {
            "schema": RESULT_SCHEMA,
            "status": "SUCCESS" if ok else "ERROR",
            "response": parsed["response"] if ok else "",
            "model": parsed["model"],
            "provider": provider,
            "session_id": parsed["session_id"],
            "tokens": parsed["tokens"],
            "duration_ms": parsed["duration_ms"],
            "exit_code": exit_code,
            **({"error": error} if error else {}),
        })
        return exit_code


def main() -> int:
    return run(dict(os.environ))


if __name__ == "__main__":
    raise SystemExit(main())
