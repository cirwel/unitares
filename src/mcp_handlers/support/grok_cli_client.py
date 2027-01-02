"""One-shot Grok Build client for the host adapter.

Supports two transports under one strict read-only, tool-free contract:

1. **Standalone ``grok`` CLI** (preferred when ``HA_CLI`` points to a ``grok``
   binary): runs ``grok --prompt-file ... --output-format json --max-turns 1``
   inside an empty temporary workspace and an isolated temporary ``HOME``
   (holding only a symlink to ``.grok/auth.json`` so no credential copy is
   written to temp storage, a minimal ``config.toml`` with Cursor/Claude/Codex
   compat disabled, and a macOS ``Library/Keychains`` link when present).
   Built-in file/shell/web tools and hosted MCP tools are denied via explicit
   ``--deny`` rules, ``--disable-web-search``, ``--no-memory``,
   ``--no-subagents``, ``--permission-mode dontAsk``, ``--sandbox enabled``,
   and a per-run ``--leader-socket``.
2. **Optional ``cursor_sdk`` Python fallback** (when ``HA_CLI`` is unset or
   points to a Python interpreter): runs ``sdk.Agent.prompt`` with ``tools=[]``
   and ``setting_sources=[]`` in an empty temporary workspace. ``cursor_sdk``
   is imported only inside this client, never by the server.

Both paths blank ``XAI_API_KEY`` / ``CURSOR_API_KEY`` (allowlisted environment
only) and print exactly one JSON line with schema ``unitares.grok_cli_result.v1``.
Stdlib only.
"""

from __future__ import annotations

import concurrent.futures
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

RESULT_SCHEMA = "unitares.grok_cli_result.v1"
DEFAULT_MODEL = "grok-4.7"
MODEL_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/\[\]-]{0,127}")
DEFAULT_TIMEOUT_S = 225
MAX_TIMEOUT_S = 3600
KILL_GRACE_S = 3

TEXT_ONLY = (
    "\n\nDo not run commands, read files, or use any tools. Everything you need "
    "is above. Answer directly with the JSON object as your final text reply."
)

PROJECT_MARKERS = (".git", ".agents", "AGENTS.md")
ENV_ALLOWLIST = frozenset({
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "TMPDIR", "TERM",
    "LANG", "LC_ALL", "LC_CTYPE", "XDG_RUNTIME_DIR",
    "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "https_proxy", "http_proxy", "no_proxy",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS",
})

#: Explicit deny rules validated by `grok` at startup: blocks built-in file,
#: shell, search, edit, web, and hosted/local MCP tools.
CLI_DENY_RULES = (
    "Read(*)",
    "Shell(*)",
    "Grep(*)",
    "Glob(*)",
    "Write(*)",
    "Edit(*)",
    "WebFetch(*)",
    "WebSearch(*)",
    "mcp__*",
)

_ISOLATED_CONFIG_TOML = """\
[compat.cursor]
skills = false
rules = false
agents = false
mcps = false
hooks = false
sessions = false

[compat.claude]
skills = false
rules = false
agents = false
mcps = false
hooks = false
sessions = false

[compat.codex]
sessions = false
"""

_SDK_THREAD_HUNG = False


class Refusal(Exception):
    def __init__(self, message: str, code: int = 2) -> None:
        super().__init__(message)
        self.code = code


def is_python_executable(path: str) -> bool:
    """Whether ``path`` names a Python interpreter rather than a standalone CLI."""
    base = os.path.basename(path).lower()
    if base in ("python", "pypy"):
        return True
    for prefix in ("python", "pypy"):
        if base.startswith(prefix) and len(base) > len(prefix) and base[len(prefix)] in "0123456789.-_":
            return True
    return False


def resolve_model(environ: dict[str, str]) -> str:
    raw = (environ.get("HA_MODEL") or "").strip() or (
        environ.get("HA_DEFAULT_MODEL") or ""
    ).strip()
    model = raw or DEFAULT_MODEL
    if not MODEL_PATTERN.fullmatch(model):
        raise Refusal("HA_MODEL is not a valid model name")
    return model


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


def _stop(proc: subprocess.Popen[Any]) -> None:
    _signal_group(proc.pid, signal.SIGTERM)
    try:
        proc.wait(timeout=KILL_GRACE_S)
    except subprocess.TimeoutExpired:
        pass
    _signal_group(proc.pid, signal.SIGKILL)


def _emit(out: TextIO, payload: dict[str, Any]) -> None:
    out.write(json.dumps(payload, separators=(",", ":")) + "\n")
    out.flush()


def _error_envelope(error: str, exit_code: int) -> dict[str, Any]:
    return {
        "schema": RESULT_SCHEMA,
        "status": "ERROR",
        "response": "",
        "model": None,
        "provider": "xai",
        "session_id": None,
        "tokens": {},
        "duration_ms": None,
        "exit_code": exit_code,
        "error": error,
    }


def isolated_home(root: str, real_home: str | None) -> str:
    """Create an isolated temporary HOME for standalone ``grok``.

    Symlinks only the single ``.grok/auth.json`` file (never writing a
    credential copy to temporary storage), writes a compat-disabled
    ``.grok/config.toml``, and links macOS ``Library/Keychains`` when present.
    Never links ``~/.grok``, ``~/.claude``, or ``~/.cursor`` directories so no
    user rules, hooks, plugins, or local MCP servers can load.
    """
    home = os.path.join(root, "home")
    os.mkdir(home, 0o700)
    grok_dir = os.path.join(home, ".grok")
    os.mkdir(grok_dir, 0o700)
    if real_home:
        auth_src = os.path.join(real_home, ".grok", "auth.json")
        if os.path.isfile(auth_src):
            os.symlink(auth_src, os.path.join(grok_dir, "auth.json"))
        keychains = Path(real_home, "Library", "Keychains")
        if keychains.is_dir():
            os.mkdir(os.path.join(home, "Library"), 0o700)
            os.symlink(keychains, os.path.join(home, "Library", "Keychains"))
    cfg_path = os.path.join(grok_dir, "config.toml")
    fd = os.open(cfg_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        fh = os.fdopen(fd, "w", encoding="utf-8")
    except Exception:
        os.close(fd)
        raise
    with fh:
        fh.write(_ISOLATED_CONFIG_TOML)
    return home


def cli_env(environ: dict[str, str], *, home: str) -> dict[str, str]:
    """Allowlisted child environment for standalone ``grok``."""
    env = {key: environ[key] for key in ENV_ALLOWLIST if environ.get(key)}
    if "USER" not in env:
        try:
            env["USER"] = getpass.getuser()
        except Exception:  # noqa: BLE001
            pass
    env["HOME"] = home
    env["XDG_CONFIG_HOME"] = os.path.join(home, ".config")
    env["XDG_DATA_HOME"] = os.path.join(home, ".local", "share")
    env["XDG_STATE_HOME"] = os.path.join(home, ".local", "state")
    env["XDG_CACHE_HOME"] = os.path.join(home, ".cache")
    return env


def cli_command(
    cli: str,
    *,
    prompt_file: str,
    model: str,
    workspace: str,
    leader_socket: str,
) -> list[str]:
    cmd = [
        cli,
        "--prompt-file", prompt_file,
        "--output-format", "json",
        "--model", model,
        "--max-turns", "1",
        "--leader-socket", leader_socket,
        "--disable-web-search",
        "--no-memory",
        "--no-subagents",
        "--permission-mode", "dontAsk",
        "--sandbox", "enabled",
        "--cwd", workspace,
    ]
    for rule in CLI_DENY_RULES:
        cmd.extend(["--deny", rule])
    return cmd


def parse_cli_json(stdout: str) -> dict[str, Any]:
    """Parse standalone ``grok --output-format json`` output.

    Scans forward for top-level JSON objects so leading banners or trailing
    noise do not cause nested objects (such as ``modelUsage`` entries) to be
    selected instead of the outer response envelope.
    """
    text = (stdout or "").strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except ValueError:
        pass
    decoder = json.JSONDecoder()
    pos = 0
    last_obj: dict[str, Any] | None = None
    while pos < len(text):
        brace = text.find("{", pos)
        if brace < 0:
            break
        try:
            obj, end = decoder.raw_decode(text, brace)
        except ValueError:
            pos = brace + 1
            continue
        if isinstance(obj, dict):
            last_obj = obj
        pos = end
    return last_obj if last_obj is not None else {}


_SANDBOX_FAILURE_RE = re.compile(
    r"\bsandbox\b.*\b(?:warn(?:ing)?|fail(?:ed|ure)?|error|disabled|unavailable|unsupported|ignor(?:e|ing)|not supported)\b"
    r"|\b(?:warn(?:ing)?|fail(?:ed|ure)?|error|disabled|unavailable|unsupported|ignor(?:e|ing)|not supported)\b.*\bsandbox\b",
    re.IGNORECASE,
)


def _sandbox_warning(stderr: str) -> str | None:
    for line in (stderr or "").splitlines():
        cleaned = line.strip()
        if cleaned and _SANDBOX_FAILURE_RE.search(cleaned):
            return cleaned[:300]
    return None


def _model_calls_count(payload: dict[str, Any]) -> int | None:
    model_usage = payload.get("modelUsage")
    if not isinstance(model_usage, dict):
        return None
    total = 0
    saw_count = False
    for entry in model_usage.values():
        if not isinstance(entry, dict):
            continue
        calls = entry.get("modelCalls")
        if calls is None:
            calls = entry.get("model_calls")
        if type(calls) is int and calls >= 0:
            total += calls
            saw_count = True
    return total if saw_count else None


def _payload_error_detail(payload: dict[str, Any]) -> str | None:
    for key in ("message", "error"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()[:300]
        if isinstance(val, dict):
            nested = val.get("message") or val.get("detail")
            if isinstance(nested, str) and nested.strip():
                return nested.strip()[:300]
    return None


def _extract_cli_tokens(usage: Any) -> dict[str, int]:
    if not isinstance(usage, dict):
        return {}

    def _int_of(*keys: str) -> int:
        for key in keys:
            val = usage.get(key)
            if type(val) is int and val >= 0:
                return val
        return 0

    inp = _int_of("input_tokens", "inputTokens")
    out = _int_of("output_tokens", "outputTokens")
    cache_read = _int_of("cache_read_input_tokens", "cacheReadInputTokens", "cacheReadTokens")
    cache_write = _int_of("cache_creation_input_tokens", "cacheCreationInputTokens", "cacheWriteTokens")
    reasoning = _int_of("reasoning_tokens", "reasoningTokens")
    total = _int_of("total_tokens", "totalTokens")
    if total == 0:
        total = inp + out + cache_read + cache_write + reasoning
    if total == 0 and not any(k in usage for k in ("input_tokens", "inputTokens", "output_tokens", "outputTokens")):
        return {}
    return {
        "input": inp,
        "output": out,
        "cache_read": cache_read,
        "cache_write": cache_write,
        "reasoning": reasoning,
        "total": total,
    }


def _extract_cli_served_model(payload: dict[str, Any]) -> str | None:
    model_usage = payload.get("modelUsage")
    if isinstance(model_usage, dict):
        keys = [str(k).strip() for k in model_usage if isinstance(k, str) and k.strip()]
        if len(keys) == 1:
            return keys[0]
        return None
    served = payload.get("model")
    if isinstance(served, str) and served.strip():
        return served.strip()
    return None


def _error_headline(stderr: str) -> str | None:
    for line in reversed((stderr or "").splitlines()):
        cleaned = line.strip()
        if cleaned:
            return cleaned[:300]
    return None


def _run_cli(
    cli: str,
    environ: dict[str, str],
    *,
    prompt: str,
    model: str,
    budget: int,
    out: TextIO,
    err: TextIO,
) -> int:
    if not os.path.isabs(cli):
        msg = "HA_CLI must be an absolute path"
        _emit(out, _error_envelope(msg, 2))
        err.write(f"grok_cli_client: {msg}\n")
        return 2
    if not (os.path.isfile(cli) and os.access(cli, os.X_OK)):
        msg = f"Grok CLI {cli} is not an executable file"
        _emit(out, _error_envelope(msg, 127))
        err.write(f"grok_cli_client: {msg}\n")
        return 127

    with tempfile.TemporaryDirectory(prefix="unitares-grok-lane-") as root:
        if not _isolated(root):
            msg = "the temporary directory is inside a project (a parent holds .git, .agents, or AGENTS.md)"
            _emit(out, _error_envelope(msg, 2))
            err.write(f"grok_cli_client: {msg}\n")
            return 2

        workspace = os.path.join(root, "workspace")
        os.mkdir(workspace, 0o700)
        home = isolated_home(root, environ.get("HOME"))
        prompt_file = os.path.join(root, "prompt.txt")
        fd = os.open(prompt_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            fh = os.fdopen(fd, "w", encoding="utf-8")
        except Exception:
            os.close(fd)
            raise
        with fh:
            fh.write(prompt + TEXT_ONLY)

        cmd = cli_command(
            cli,
            prompt_file=prompt_file,
            model=model,
            workspace=workspace,
            leader_socket=os.path.join(root, "leader.sock"),
        )
        child_env = cli_env(environ, home=home)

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
            msg = f"could not start Grok CLI: {exc}"
            _emit(out, _error_envelope(msg, 127))
            err.write(f"grok_cli_client: {msg}\n")
            return 127

        prev_handlers: dict[int, Any] = {}

        def _handle_terminate(signum: int, _frame: Any) -> None:
            _stop(proc)
            raise SystemExit(128 + signum)

        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                prev_handlers[sig] = signal.getsignal(sig)
                signal.signal(sig, _handle_terminate)
            except (OSError, ValueError):
                pass

        try:
            stdout, stderr = proc.communicate(timeout=budget)
        except subprocess.TimeoutExpired:
            _stop(proc)
            try:
                proc.communicate(timeout=KILL_GRACE_S)
            except Exception:  # noqa: BLE001
                pass
            msg = f"Grok CLI timed out after {budget}s"
            _emit(out, _error_envelope(msg, 124))
            err.write(f"grok_cli_client: {msg}\n")
            return 124
        finally:
            for sig, prev in prev_handlers.items():
                try:
                    signal.signal(sig, prev)
                except (OSError, ValueError):
                    pass

        raw_exit = proc.returncode if proc.returncode is not None else 1
        effective_exit = raw_exit if raw_exit >= 0 else 128 - raw_exit
        payload = parse_cli_json(stdout or "")
        tokens = _extract_cli_tokens(payload.get("usage"))
        served_model = _extract_cli_served_model(payload)
        session_id = payload.get("session_id") or payload.get("sessionId")
        if not isinstance(session_id, str) or not session_id.strip():
            session_id = None
        duration_ms = payload.get("duration_ms")
        if type(duration_ms) is not int or duration_ms < 0:
            duration_ms = payload.get("duration_api_ms")
            if type(duration_ms) is not int or duration_ms < 0:
                duration_ms = None

        raw_text = payload.get("result")
        if not isinstance(raw_text, str):
            raw_text = payload.get("text")
        response = raw_text if isinstance(raw_text, str) else ""

        stop_reason = str(payload.get("stopReason") or payload.get("stop_reason") or "").strip().lower()
        payload_type = str(payload.get("type") or "").strip().lower()
        subtype = str(payload.get("subtype") or "").strip().lower()
        is_error = (
            payload.get("is_error") is True
            or subtype == "error"
            or payload_type == "error"
        )
        num_turns = payload.get("num_turns")
        model_calls = _model_calls_count(payload)
        sandbox_warn = _sandbox_warning(stderr or "")
        payload_err = _payload_error_detail(payload)
        used_tools = any(
            payload.get(name)
            for name in ("tool_calls", "tools_used", "tool_events", "tools")
        )

        error: str | None = None
        if not payload:
            error = _error_headline(stderr or "") or (
                f"Grok CLI exited with status {effective_exit}"
                if effective_exit != 0
                else "Grok CLI produced no JSON result"
            )
        elif sandbox_warn is not None:
            error = f"Grok CLI sandbox confinement warning: {sandbox_warn}"
        elif used_tools:
            error = "Grok CLI attempted disallowed tool(s) in read-only lane"
        elif model_calls is not None and model_calls > 1:
            error = f"Grok CLI performed {model_calls} model calls (expected 1 tool-free call)"
        elif stop_reason and stop_reason not in ("end_turn", "stop"):
            detail = payload_err or _error_headline(stderr or "")
            error = f"Grok CLI ended with stopReason={stop_reason!r}" + (
                f": {detail}" if detail else ""
            )
        elif is_error:
            detail = payload_err or _error_headline(stderr or "") or response.strip()[:300]
            error = f"Grok CLI reported an error: {detail}" if detail else "Grok CLI reported an error"
        elif effective_exit != 0:
            detail = payload_err or _error_headline(stderr or "")
            error = detail or f"Grok CLI exited with status {effective_exit}"
        elif type(num_turns) is int and num_turns > 1:
            error = f"Grok CLI executed {num_turns} turns (expected 1)"
        elif not response.strip():
            error = "Grok CLI returned an empty response"

        ok = error is None
        exit_code = 0 if ok else (effective_exit if effective_exit > 0 else 1)
        _emit(out, {
            "schema": RESULT_SCHEMA,
            "status": "SUCCESS" if ok else "ERROR",
            "response": response if ok else "",
            "model": served_model,
            "provider": "xai",
            "session_id": session_id,
            "tokens": tokens,
            "duration_ms": duration_ms,
            "exit_code": exit_code,
            **({"error": error} if error else {}),
        })
        return exit_code


def _load_sdk() -> Any:
    try:
        import cursor_sdk  # type: ignore
    except ImportError as exc:
        raise Refusal(
            "cursor_sdk is not installed; Grok consult needs the grok CLI or cursor_sdk",
            127,
        ) from exc
    return cursor_sdk


def run(environ: dict[str, str], out: TextIO = sys.stdout, err: TextIO = sys.stderr) -> int:
    try:
        prompt = environ.get("HA_PROMPT", "")
        if not prompt.strip():
            raise Refusal("HA_PROMPT is empty")
        budget = timeout_s(environ)
        model = resolve_model(environ)
    except Refusal as refusal:
        _emit(out, _error_envelope(str(refusal), refusal.code))
        err.write(f"grok_cli_client: {refusal}\n")
        return refusal.code

    transport = (environ.get("HA_GROK_TRANSPORT") or "").strip().lower()
    cli = (environ.get("HA_CLI") or "").strip()
    use_cli = (
        transport == "cli"
        or (transport != "sdk" and bool(cli) and not is_python_executable(cli))
    )
    if use_cli:
        return _run_cli(
            cli,
            environ,
            prompt=prompt,
            model=model,
            budget=budget,
            out=out,
            err=err,
        )

    saved_environ = dict(os.environ)
    rc: int | None = None
    try:
        rc = _run_sdk(prompt=prompt, model=model, budget=budget, out=out, err=err)
        return rc
    finally:
        # A timeout leaves the SDK worker running in this process. Restoring
        # the stripped environment would put secrets back under that thread.
        if rc != 124:
            os.environ.clear()
            os.environ.update(saved_environ)


def _run_sdk(*, prompt: str, model: str, budget: int, out: TextIO, err: TextIO) -> int:
    global _SDK_THREAD_HUNG
    for key in list(os.environ):
        if key not in ENV_ALLOWLIST:
            os.environ.pop(key, None)
    try:
        sdk = _load_sdk()
    except Refusal as refusal:
        _emit(out, _error_envelope(str(refusal), refusal.code))
        err.write(f"grok_cli_client: {refusal}\n")
        return refusal.code

    tmp = tempfile.TemporaryDirectory(
        prefix="unitares-grok-lane-", ignore_cleanup_errors=True
    )
    root = tmp.name
    try:
        if not _isolated(root):
            msg = "the temporary directory is inside a project (a parent holds .git, .agents, or AGENTS.md)"
            _emit(out, _error_envelope(msg, 2))
            err.write(f"grok_cli_client: {msg}\n")
            return 2

        workspace = os.path.join(root, "workspace")
        os.mkdir(workspace, 0o700)
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        future = None
        try:
            options_kwargs: dict[str, Any] = {
                "model": model,
                "tools": [],
                "local": sdk.LocalAgentOptions(cwd=workspace, setting_sources=[]),
            }
            future = pool.submit(
                sdk.Agent.prompt, prompt + TEXT_ONLY, sdk.AgentOptions(**options_kwargs)
            )
            result = future.result(timeout=budget)
        except concurrent.futures.TimeoutError:
            if future is not None and future.done():
                pool.shutdown(wait=True)
                sdk_exc = future.exception()
                if sdk_exc is None:
                    result = future.result()
                else:
                    msg = str(sdk_exc).strip() or sdk_exc.__class__.__name__
                    _emit(out, _error_envelope(msg[:300], 1))
                    err.write(f"grok_cli_client: {msg}\n")
                    return 1
            else:
                _SDK_THREAD_HUNG = True
                pool.shutdown(wait=False, cancel_futures=True)
                msg = f"Grok Build timed out after {budget}s"
                _emit(out, _error_envelope(msg, 124))
                err.write(f"grok_cli_client: {msg}\n")
                out.flush()
                err.flush()
                return 124
        except Exception as exc:  # noqa: BLE001 - SDK errors become the envelope
            pool.shutdown(wait=False, cancel_futures=True)
            msg = str(exc).strip() or exc.__class__.__name__
            _emit(out, _error_envelope(msg[:300], 1))
            err.write(f"grok_cli_client: {msg}\n")
            return 1
        pool.shutdown(wait=True)

        status = str(getattr(result, "status", "") or "")
        text = getattr(result, "result", None)
        response = text if isinstance(text, str) else ""
        served = getattr(result, "model", None)
        served_model = served.strip() if isinstance(served, str) and served.strip() else None
        agent_id = getattr(result, "agent_id", None) or getattr(result, "id", None)
        used_tools = any(
            getattr(result, name, None)
            for name in ("tool_calls", "tools_used", "tool_events", "tools")
        )
        ok = (
            status in ("finished", "complete", "completed", "")
            and bool(response.strip())
            and not used_tools
        )
        if ok:
            error = None
        elif used_tools:
            error = "Grok Build used a tool"
        elif status not in ("finished", "complete", "completed", ""):
            error = f"Grok Build run ended as {status}"
        else:
            error = "Grok Build returned an empty response"
        _emit(out, {
            "schema": RESULT_SCHEMA,
            "status": "SUCCESS" if ok else "ERROR",
            "response": response if ok else "",
            "model": served_model,
            "provider": "xai",
            "session_id": agent_id if isinstance(agent_id, str) else None,
            "tokens": {},
            "duration_ms": None,
            "exit_code": 0 if ok else 1,
            **({"error": error} if error else {}),
        })
        return 0 if ok else 1
    finally:
        # ignore_cleanup_errors is set, so a hung worker racing rmtree cannot
        # block the timeout exit. os._exit skips TemporaryDirectory finalizers,
        # so cleanup has to happen here.
        tmp.cleanup()


def main() -> int:
    rc = run(dict(os.environ))
    if rc == 124 and _SDK_THREAD_HUNG:
        # A hung SDK call lives on a non-daemon worker thread. Returning would
        # keep this one-shot process alive until that call finished.
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(124)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
