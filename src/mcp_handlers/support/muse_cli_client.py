"""One-shot Muse Code (`muse`) client for the host adapter.

The host adapter executes this file inside the orchestrator child (or direct
runner), the same way it runs ``hermes_cli_client.py``. It runs Muse Code in
strict read-only advisory mode against the operator's Meta login:

* **Prompt via ``--prompt-file``.** The prompt (plus a short text-only guard) is
  written to a ``0600`` file inside a fresh temporary workspace and passed with
  ``--prompt-file``.
* **Fixed read-only flags.** ``exec --json --preset empty --disable-shell
  --disable-write --disable-web-tools --disable-request-user-input
  --no-foreign-personal-context --max-model-steps 1 --approval-mode never
  --no-session-log`` keeps the run off the operator's workspace, tools, MCP
  servers and session history. The workspace is left untrusted so project MCP
  servers stay unloaded. Any tool event in the JSONL stream is an error.
* **An empty working directory.** A fresh temporary directory, refused if any
  parent holds ``.git``, ``.agents``, or ``AGENTS.md``.
* **An allowlisted environment.** Passes only what Muse needs to locate its
  login (``HOME``, ``PATH``, ``USER``, locale, proxy, CA bundle). Metered
  ``META_API_KEY`` is not forwarded.

Prints exactly one JSON line with schema ``unitares.muse_cli_result.v1`` and
exits 0 only when Muse exited 0, attempted no tools, reported no error, and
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

RESULT_SCHEMA = "unitares.muse_cli_result.v1"

DEFAULT_MODEL = "muse-wonder-1.0"

MODEL_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/\[\]-]{0,127}")

DEFAULT_TIMEOUT_S = 225
MAX_TIMEOUT_S = 3600
KILL_GRACE_S = 3

TEXT_ONLY = (
    "\n\nDo not run commands, read files, or use any tools. Everything you need "
    "is above. Answer directly with the JSON object as your final text reply."
)

ENV_ALLOWLIST = (
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "TMPDIR", "TERM",
    "LANG", "LC_ALL", "LC_CTYPE", "XDG_RUNTIME_DIR",
    "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "https_proxy", "http_proxy", "no_proxy",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS",
)

PROJECT_MARKERS = (".git", ".agents", "AGENTS.md")

_TOOL_PAYLOAD_MARKERS = (
    "tool_batch.",
    "tool.",
    "runtime.mcp",
)


class Refusal(Exception):
    def __init__(self, message: str, code: int = 2) -> None:
        super().__init__(message)
        self.code = code


def muse_env(environ: dict[str, str]) -> dict[str, str]:
    """The allowlisted child environment, with ``USER`` always present."""
    env = {key: environ[key] for key in ENV_ALLOWLIST if environ.get(key)}
    if "USER" not in env:
        try:
            env["USER"] = getpass.getuser()
        except Exception:  # noqa: BLE001 - leave unset rather than guess
            pass
    return env


def resolve_model(environ: dict[str, str]) -> str:
    raw = (environ.get("HA_MODEL") or "").strip() or (
        environ.get("HA_DEFAULT_MODEL") or ""
    ).strip()
    model = raw or DEFAULT_MODEL
    if not MODEL_PATTERN.fullmatch(model):
        raise Refusal("HA_MODEL is not a valid model name")
    return model


def command(environ: dict[str, str], prompt_file: str, workspace: str) -> tuple[list[str], str]:
    cli = (environ.get("HA_CLI") or "").strip()
    if not cli or not os.path.isabs(cli):
        raise Refusal("HA_CLI must be an absolute path")
    if not (os.path.isfile(cli) and os.access(cli, os.X_OK)):
        raise Refusal(f"Muse CLI {cli} is not an executable file", 127)
    model = resolve_model(environ)
    cmd = [
        cli,
        "exec",
        "--json",
        "--preset", "empty",
        "--workspace", workspace,
        "--disable-shell",
        "--disable-write",
        "--disable-web-tools",
        "--disable-request-user-input",
        "--no-foreign-personal-context",
        "--max-model-steps", "1",
        "--approval-mode", "never",
        "--no-session-log",
        "--model", model,
        "--prompt-file", prompt_file,
    ]
    return cmd, model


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


def parse_exec_jsonl(stdout: str) -> dict[str, Any]:
    """Parse Muse ``exec --json`` JSONL output."""
    deltas: list[str] = []
    terminal_text = ""
    model: str | None = None
    session_id: str | None = None
    tokens: dict[str, Any] = {}
    tools: list[str] = []
    terminal: str | None = None
    error: str | None = None

    for line in stdout.splitlines():
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            frame = json.loads(stripped)
        except ValueError:
            continue
        if not isinstance(frame, dict):
            continue
        stream = frame.get("stream")
        if isinstance(stream, dict) and isinstance(stream.get("id"), str) and stream["id"]:
            session_id = stream["id"]
        payload_type = str(frame.get("payload_type") or "")
        if any(marker in payload_type for marker in _TOOL_PAYLOAD_MARKERS):
            tools.append(payload_type)
        payload = frame.get("payload")
        if not isinstance(payload, dict):
            continue
        kind = payload.get("kind")
        if payload_type == "run.output.delta" or kind == "run_output_delta":
            text = payload.get("text")
            if isinstance(text, str) and text:
                deltas.append(text)
        elif payload_type == "run.usage" or kind == "run_usage":
            models = payload.get("models")
            if isinstance(models, list):
                for item in models:
                    if isinstance(item, dict) and isinstance(item.get("model"), str) and item["model"]:
                        model = item["model"]
                        tokens = {
                            "input": item.get("input_tokens") or 0,
                            "output": item.get("output_tokens") or 0,
                            "cache_read": item.get("cached_tokens") or 0,
                            "reasoning": item.get("reasoning_tokens") or 0,
                        }
                        total = 0
                        for key in ("input", "output", "cache_read", "reasoning"):
                            value = tokens[key]
                            if isinstance(value, int):
                                total += value
                        tokens["total"] = total
                        break
        elif payload_type == "run.terminal.completed" or kind == "run_terminal":
            terminal = str(payload.get("terminal") or "")
            text = payload.get("text")
            if isinstance(text, str):
                terminal_text = text
            reason = payload.get("reason")
            if terminal != "completed":
                error = str(reason or f"Muse run ended as {terminal or 'unknown'}")

    response = terminal_text or "".join(deltas)
    return {
        "response": response,
        "model": model,
        "session_id": session_id,
        "tokens": tokens,
        "tools": tools,
        "terminal": terminal,
        "error": error,
        "has_terminal": terminal is not None,
    }


def _emit(out: TextIO, payload: dict[str, Any]) -> None:
    out.write(json.dumps(payload, separators=(",", ":")) + "\n")
    out.flush()


def _error_headline(stderr: str) -> str | None:
    for line in stderr.splitlines():
        cleaned = line.strip()
        if cleaned and not cleaned.startswith("muse:"):
            return cleaned[:300]
    for line in stderr.splitlines():
        cleaned = line.strip()
        if cleaned:
            return cleaned[:300]
    return None


def run(environ: dict[str, str], out: TextIO = sys.stdout, err: TextIO = sys.stderr) -> int:
    try:
        prompt = environ.get("HA_PROMPT", "")
        if not prompt.strip():
            raise Refusal("HA_PROMPT is empty")
        budget = timeout_s(environ)
        resolve_model(environ)
        cli = (environ.get("HA_CLI") or "").strip()
        if not cli or not os.path.isabs(cli):
            raise Refusal("HA_CLI must be an absolute path")
        if not (os.path.isfile(cli) and os.access(cli, os.X_OK)):
            raise Refusal(f"Muse CLI {cli} is not an executable file", 127)
    except Refusal as refusal:
        _emit(out, {
            "schema": RESULT_SCHEMA,
            "status": "ERROR",
            "response": "",
            "model": None,
            "provider": "meta",
            "session_id": None,
            "tokens": {},
            "duration_ms": None,
            "exit_code": refusal.code,
            "error": str(refusal),
        })
        err.write(f"muse_cli_client: {refusal}\n")
        return refusal.code

    with tempfile.TemporaryDirectory(prefix="unitares-muse-lane-") as root:
        if not _isolated(root):
            msg = "the temporary directory is inside a project (a parent holds .git, .agents, or AGENTS.md)"
            _emit(out, {
                "schema": RESULT_SCHEMA,
                "status": "ERROR",
                "response": "",
                "model": None,
                "provider": "meta",
                "session_id": None,
                "tokens": {},
                "duration_ms": None,
                "exit_code": 2,
                "error": msg,
            })
            err.write(f"muse_cli_client: {msg}\n")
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

        cmd, model = command(environ, prompt_file, workspace)
        child_env = muse_env(environ)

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
            msg = f"could not start Muse CLI: {exc}"
            _emit(out, {
                "schema": RESULT_SCHEMA,
                "status": "ERROR",
                "response": "",
                "model": None,
                "provider": "meta",
                "session_id": None,
                "tokens": {},
                "duration_ms": None,
                "exit_code": 127,
                "error": msg,
            })
            err.write(f"muse_cli_client: {msg}\n")
            return 127

        try:
            stdout, stderr = proc.communicate(timeout=budget)
        except subprocess.TimeoutExpired:
            _stop(proc)
            try:
                proc.communicate(timeout=KILL_GRACE_S)
            except Exception:  # noqa: BLE001
                pass
            msg = f"Muse CLI timed out after {budget}s"
            _emit(out, {
                "schema": RESULT_SCHEMA,
                "status": "ERROR",
                "response": "",
                "model": None,
                "provider": "meta",
                "session_id": None,
                "tokens": {},
                "duration_ms": None,
                "exit_code": 124,
                "error": msg,
            })
            err.write(f"muse_cli_client: {msg}\n")
            return 124

        parsed = parse_exec_jsonl(stdout or "")
        raw_proc_exit = proc.returncode if proc.returncode is not None else 1
        effective_exit = raw_proc_exit if raw_proc_exit >= 0 else 128 - raw_proc_exit

        error = parsed["error"]
        if parsed["tools"]:
            names = ", ".join(dict.fromkeys(parsed["tools"]))
            error = f"Muse attempted disallowed tool events in read-only lane: {names}"
        elif not error and effective_exit != 0:
            error = _error_headline(stderr or "") or f"Muse CLI exited with status {effective_exit}"
        elif not error and not parsed["has_terminal"]:
            error = "Muse CLI stream ended without a terminal completion"
        elif not error and parsed["has_terminal"] and parsed["terminal"] != "completed":
            error = f"Muse run ended as {parsed['terminal'] or 'unknown'}"
        elif not error and not str(parsed["response"]).strip():
            error = "Muse CLI returned an empty response"

        ok = (
            effective_exit == 0
            and parsed["has_terminal"]
            and parsed["terminal"] == "completed"
            and error is None
            and bool(str(parsed["response"]).strip())
        )
        exit_code = 0 if ok else (effective_exit if effective_exit > 0 else 1)
        _emit(out, {
            "schema": RESULT_SCHEMA,
            "status": "SUCCESS" if ok else "ERROR",
            "response": parsed["response"] if ok else "",
            "model": parsed["model"] or None,
            "provider": "meta",
            "session_id": parsed["session_id"],
            "tokens": parsed["tokens"],
            "duration_ms": None,
            "exit_code": exit_code,
            **({"error": error} if error else {}),
        })
        return exit_code


def main() -> int:
    return run(dict(os.environ))


if __name__ == "__main__":
    raise SystemExit(main())
