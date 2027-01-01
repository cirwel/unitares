"""One-shot OpenCode (`opencode`) client for the host adapter.

The host adapter executes this file inside the orchestrator child (or direct
runner), the same way it runs ``muse_cli_client.py``. It runs OpenCode in
strict read-only advisory mode against a hosted DeepSeek model (default:
``opencode/deepseek-v4.1-flash-free``, the ``deepseek`` family):

* **Prompt via ``--file``.** The prompt (plus a short text-only guard) is
  written to a ``0600`` file inside a fresh temporary workspace and attached
  with ``--file``, avoiding ``ARG_MAX`` limits and ``ps`` argv exposure.
* **Fixed read-only flags.** ``--standalone run --archived --format json
  --agent consult`` uses a private server, keeps the run out of session
  lists, and selects a single-step consult agent. An isolated
  ``XDG_CONFIG_HOME`` writes deny-all permissions, empty MCP servers, and
  empty instructions. ``OPENCODE_DISABLE_CLAUDE_CODE_PROMPT=1`` stops
  OpenCode from loading the operator's ``CLAUDE.md``. Effective config and
  the consult agent are checked with ``debug config`` / ``debug agents``
  before the run. Any ``tool_use`` event is an error.
* **An empty working directory.** A fresh temporary directory, refused if any
  parent holds ``.git``, ``.agents``, ``AGENTS.md``, ``opencode.json``,
  ``opencode.jsonc``, or ``.opencode``.
* **An allowlisted environment.** Passes only what OpenCode needs to locate
  its runtime and login (``HOME``, ``PATH``, ``USER``, locale, proxy, CA
  bundle). No daemon/orchestrator tokens, ``UNITARES_*``, or console API
  keys are forwarded.

Prints exactly one JSON line with schema ``unitares.opencode_cli_result.v1``
and exits 0 only when OpenCode exited 0, attempted no tools, reported no
error, and returned a non-empty response. Stdlib only.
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
import time
from pathlib import Path
from typing import Any, TextIO

RESULT_SCHEMA = "unitares.opencode_cli_result.v1"

DEFAULT_MODEL = "opencode/deepseek-v4.1-flash-free"
CONSULT_AGENT = "consult"
DENY_ALL_RULE = {"action": "*", "resource": "*", "effect": "deny"}

MODEL_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/\[\]-]{0,127}")
SESSION_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")

DEFAULT_TIMEOUT_S = 225
MAX_TIMEOUT_S = 3600
KILL_GRACE_S = 3
CONFIG_CHECK_TIMEOUT_S = 20

TEXT_ONLY = (
    "\n\nDo not run commands, read files, or use any tools. Everything you need "
    "is above. Answer directly with the JSON object as your final text reply."
)

ENV_ALLOWLIST = (
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "TMPDIR", "TERM",
    "LANG", "LC_ALL", "LC_CTYPE", "XDG_RUNTIME_DIR", "XDG_DATA_HOME",
    "XDG_STATE_HOME", "XDG_CACHE_HOME",
    "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "https_proxy", "http_proxy", "no_proxy",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS",
)

PROJECT_MARKERS = (
    ".git", ".agents", "AGENTS.md", "opencode.json", "opencode.jsonc", ".opencode",
)

LOCAL_PREFIXES = frozenset({
    "ollama", "local", "localhost", "lmstudio", "lm-studio",
    "llamacpp", "llama.cpp", "llama-cpp", "vllm", "mlx",
})

_ACTIVE_PROC: subprocess.Popen | None = None
_SIGNAL_CLEANUP: dict[str, Any] = {}


class Refusal(Exception):
    def __init__(self, message: str, code: int = 2) -> None:
        super().__init__(message)
        self.code = code


def opencode_env(environ: dict[str, str], xdg_config_home: str) -> dict[str, str]:
    """The allowlisted child environment, with isolated OpenCode config."""
    env = {key: environ[key] for key in ENV_ALLOWLIST if environ.get(key)}
    for name in list(env):
        if name.startswith(("GH_", "GITHUB_", "UNITARES_", "OPENCODE_")):
            env.pop(name, None)
    if "USER" not in env:
        try:
            env["USER"] = getpass.getuser()
        except Exception:  # noqa: BLE001 - leave unset rather than guess
            pass
    env["XDG_CONFIG_HOME"] = xdg_config_home
    env["OPENCODE_DISABLE_CLAUDE_CODE_PROMPT"] = "1"
    return env


def resolve_model(environ: dict[str, str]) -> str:
    raw = (environ.get("HA_MODEL") or "").strip() or (
        environ.get("HA_DEFAULT_MODEL") or ""
    ).strip()
    allowed = (environ.get("HA_DEFAULT_MODEL") or "").strip() or DEFAULT_MODEL
    model = raw or allowed
    if not MODEL_PATTERN.fullmatch(model) or not MODEL_PATTERN.fullmatch(allowed):
        raise Refusal("HA_MODEL is not a valid model name")
    prefix = model.split("/", 1)[0].lower()
    if prefix in LOCAL_PREFIXES or model.lower().startswith("local-"):
        raise Refusal("HA_MODEL names a local or disallowed OpenCode model")
    tokens = {tok for tok in re.split(r"[^a-z0-9]+", model.lower()) if tok}
    if "deepseek" not in tokens:
        raise Refusal("HA_MODEL must name a hosted DeepSeek model")
    if model != allowed:
        raise Refusal("HA_MODEL must match the operator OpenCode model")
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


def _stop(proc: subprocess.Popen) -> None:
    _signal_group(proc.pid, signal.SIGTERM)
    try:
        proc.wait(timeout=KILL_GRACE_S)
    except subprocess.TimeoutExpired:
        pass
    _signal_group(proc.pid, signal.SIGKILL)


def _remaining_s(deadline: float) -> int:
    return max(0, int(deadline - time.monotonic()))


def _on_signal(signum: int, _frame: object) -> None:
    proc = _ACTIVE_PROC
    captured = ""
    if proc is not None:
        if proc.poll() is None:
            _stop(proc)
        try:
            captured, _ = proc.communicate(timeout=KILL_GRACE_S)
        except Exception:  # noqa: BLE001
            captured = ""
    cleanup = _SIGNAL_CLEANUP
    session_ids = list(cleanup.get("session_ids") or [])
    if not session_ids:
        session_ids = parse_opencode_events(captured or "").get("session_ids") or []
    if cleanup.get("cli") and session_ids:
        delete_sessions(
            cleanup["cli"], session_ids, cleanup.get("env") or {},
            cleanup.get("cwd") or ".", timeout=5,
        )
    out = cleanup.get("out")
    if out is not None:
        _emit(out, _error_envelope("OpenCode CLI was stopped", 128 + signum))
    raise SystemExit(128 + signum)


def _write_locked_config(xdg_root: Path) -> None:
    cfg_dir = xdg_root / "opencode"
    cfg_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    cfg_path = cfg_dir / "opencode.json"
    config = {
        "share": "disabled",
        "mcp": {"servers": {}},
        "instructions": [],
        "permissions": [dict(DENY_ALL_RULE)],
        "agents": {
            CONSULT_AGENT: {
                "mode": "primary",
                "description": "Strict single-turn tool-free consult",
                "steps": 1,
                "permissions": [dict(DENY_ALL_RULE)],
            }
        },
    }
    fd = os.open(str(cfg_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        fh = os.fdopen(fd, "w", encoding="utf-8")
    except Exception:
        os.close(fd)
        raise
    with fh:
        json.dump(config, fh, indent=2)


def _valid_permission_rule(rule: object) -> bool:
    if not isinstance(rule, dict):
        return False
    if set(rule.keys()) != {"action", "resource", "effect"}:
        return False
    return all(isinstance(rule[k], str) and bool(rule[k].strip()) for k in ("action", "resource", "effect"))


def _validate_permission_rules(raw: object) -> list[dict[str, str]] | None:
    if not isinstance(raw, list):
        return None
    rules: list[dict[str, str]] = []
    for item in raw:
        if not _valid_permission_rule(item):
            return None
        rules.append(item)
    return rules


def _is_final_deny_all(rules: list[dict[str, str]]) -> bool:
    last_deny_all = -1
    for idx, rule in enumerate(rules):
        if rule == DENY_ALL_RULE:
            last_deny_all = idx
    if last_deny_all < 0:
        return False
    return all(rule["effect"] == "deny" for rule in rules[last_deny_all + 1:])


def _has_enabled_mcp(mcp: object) -> bool:
    if mcp is None:
        return False
    if not isinstance(mcp, dict):
        return True
    servers = mcp.get("servers")
    if servers is not None:
        if not isinstance(servers, dict):
            return True
        for entry in servers.values():
            if not isinstance(entry, dict):
                return True
            if entry.get("disabled") is not True and entry.get("enabled") is not False:
                return True
    for name, entry in mcp.items():
        if name == "servers":
            continue
        if not isinstance(entry, dict):
            return True
        if entry.get("disabled") is not True and entry.get("enabled") is not False:
            return True
    return False


def _run_debug_json(
    cli: str, subcommand: str, env: dict[str, str], cwd: str, timeout: int,
) -> tuple[Any, str | None]:
    try:
        proc = subprocess.run(
            [cli, "--standalone", "debug", subcommand],
            cwd=cwd, env=env, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, check=False,
        )
    except subprocess.TimeoutExpired:
        return None, f"opencode debug {subcommand} timed out"
    except OSError as exc:
        return None, f"could not run opencode debug {subcommand}: {exc}"
    if proc.returncode != 0:
        return None, f"opencode debug {subcommand} failed (exit {proc.returncode})"
    if not (proc.stdout or "").strip():
        return None, f"opencode debug {subcommand} returned empty output"
    try:
        return json.loads(proc.stdout), None
    except ValueError:
        return None, f"opencode debug {subcommand} returned invalid JSON"


def verify_effective_config(
    cli: str, env: dict[str, str], cwd: str, deadline: float,
) -> str | None:
    """Refuse the run unless OpenCode's merged config keeps tools denied."""
    timeout = min(CONFIG_CHECK_TIMEOUT_S, _remaining_s(deadline))
    if timeout < 1:
        return "OpenCode CLI timed out before config verification"
    docs, err = _run_debug_json(cli, "config", env, cwd, timeout)
    if err:
        return err
    if not isinstance(docs, list) or not docs:
        return "opencode debug config returned unexpected shape"

    top_perms: list[dict[str, str]] = []
    consult_perms: list[dict[str, str]] = []
    consult_defined = False
    consult_steps: object = None
    effective_share: str | None = None
    saw_info = False

    for doc in docs:
        if not isinstance(doc, dict):
            return "opencode debug config returned unexpected entry shape"
        info = doc.get("info")
        if info is None:
            continue
        if not isinstance(info, dict):
            return "opencode debug config returned unexpected info shape"
        saw_info = True
        if "share" in info and info["share"] is not None:
            if not isinstance(info["share"], str) or not info["share"].strip():
                return "opencode debug config contains ambiguous sharing configuration"
            effective_share = info["share"].strip().lower()
        if info.get("permission") is not None:
            return "opencode debug config contains unnormalized permission override"
        if "permissions" in info and info["permissions"] is not None:
            parsed = _validate_permission_rules(info["permissions"])
            if parsed is None:
                return "opencode debug config contains ambiguous permission rules"
            top_perms.extend(parsed)
        if _has_enabled_mcp(info.get("mcp")):
            return "opencode debug config contains enabled or ambiguous MCP server(s)"
        instructions = info.get("instructions")
        if instructions is not None:
            if not isinstance(instructions, list) or len(instructions) > 0:
                return "opencode debug config contains unexpected instructions"
        for plugin_key in ("plugin", "plugins"):
            plugins = info.get(plugin_key)
            if plugins is not None:
                if not isinstance(plugins, (list, dict)) or len(plugins) > 0:
                    return "opencode debug config contains custom or ambiguous plugin configuration"
        for prov_key in ("provider", "providers"):
            providers = info.get(prov_key)
            if providers is not None:
                if not isinstance(providers, dict) or len(providers) > 0:
                    return "opencode debug config contains custom or ambiguous provider configuration"
        agents = info.get("agents")
        if agents is None:
            continue
        if not isinstance(agents, dict):
            return "opencode debug config contains ambiguous agent configuration"
        consult_cfg = agents.get(CONSULT_AGENT)
        if consult_cfg is None:
            continue
        if not isinstance(consult_cfg, dict):
            return "opencode debug config contains ambiguous consult agent configuration"
        consult_defined = True
        consult_steps = consult_cfg.get("steps")
        if consult_cfg.get("permission") is not None:
            return "opencode debug config contains unnormalized consult agent permission override"
        if "permissions" in consult_cfg and consult_cfg["permissions"] is not None:
            parsed = _validate_permission_rules(consult_cfg["permissions"])
            if parsed is None:
                return "opencode debug config contains ambiguous consult agent permission rules"
            consult_perms.extend(parsed)

    if not saw_info:
        return "opencode debug config returned no info documents"
    if effective_share != "disabled":
        return "opencode debug config does not disable sharing"
    if not _is_final_deny_all(top_perms):
        return "opencode debug config effective permissions do not end with deny-all"
    if not consult_defined:
        return "opencode debug config is missing the consult agent"
    if consult_steps != 1:
        return "opencode debug config consult agent does not enforce steps=1"
    if not _is_final_deny_all(consult_perms):
        return "opencode debug config consult agent permissions do not end with deny-all"

    agents_timeout = min(CONFIG_CHECK_TIMEOUT_S, _remaining_s(deadline))
    if agents_timeout < 1:
        return "OpenCode CLI timed out before agent verification"
    agents, agents_err = _run_debug_json(cli, "agents", env, cwd, agents_timeout)
    if agents_err:
        return agents_err
    if not isinstance(agents, list) or not all(isinstance(item, dict) for item in agents):
        return "opencode debug agents returned unexpected shape"
    matches = [
        item for item in agents
        if item.get("name") == CONSULT_AGENT or item.get("id") == CONSULT_AGENT
    ]
    if len(matches) != 1:
        return "opencode debug agents missing or ambiguous consult agent"
    consult_agent = matches[0]
    if consult_agent.get("steps") != 1:
        return "opencode debug agents consult agent does not enforce steps=1"
    resolved = _validate_permission_rules(consult_agent.get("permissions"))
    if resolved is None or not _is_final_deny_all(resolved):
        return "opencode debug agents consult agent effective permissions do not end with deny-all"
    return None


def parse_opencode_events(stdout: str) -> dict[str, Any]:
    """Parse ``opencode run --format json`` JSONL."""
    session_ids: list[str] = []
    text_parts: list[str] = []
    tools: list[str] = []
    error: str | None = None
    stream_error: str | None = None
    step_count = 0
    last_finish_reason = ""
    open_step = False
    tokens: dict[str, Any] = {}

    for line in (stdout or "").splitlines():
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            event = json.loads(stripped)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        raw_sid = event.get("sessionID")
        if isinstance(raw_sid, str) and SESSION_ID_PATTERN.fullmatch(raw_sid):
            if raw_sid not in session_ids:
                session_ids.append(raw_sid)
        elif raw_sid is not None and stream_error is None:
            stream_error = "OpenCode emitted invalid sessionID"
        etype = event.get("type")
        part = event.get("part") if isinstance(event.get("part"), dict) else {}
        if etype == "step_start":
            open_step = True
        elif etype == "text":
            chunk = part.get("text")
            if isinstance(chunk, str) and chunk:
                text_parts.append(chunk)
        elif etype == "tool_use":
            tool_name = str(part.get("tool") or event.get("name") or "unknown").strip().lower() or "unknown"
            tools.append(tool_name)
        elif etype == "step_finish":
            step_count += 1
            open_step = False
            last_finish_reason = str(part.get("reason") or "").strip().lower()
            raw_tokens = part.get("tokens") if isinstance(part.get("tokens"), dict) else part.get("usage")
            if isinstance(raw_tokens, dict):
                cache = raw_tokens.get("cache") if isinstance(raw_tokens.get("cache"), dict) else {}
                parsed_tokens = {
                    "input": raw_tokens.get("input") or raw_tokens.get("input_tokens") or 0,
                    "output": raw_tokens.get("output") or raw_tokens.get("output_tokens") or 0,
                    "cache_read": (
                        raw_tokens.get("cache_read")
                        or raw_tokens.get("cached_tokens")
                        or cache.get("read")
                        or 0
                    ),
                    "cache_write": cache.get("write") or raw_tokens.get("cache_write") or 0,
                    "reasoning": raw_tokens.get("reasoning") or raw_tokens.get("reasoning_tokens") or 0,
                }
                total = 0
                for key in ("input", "output", "cache_read", "cache_write", "reasoning"):
                    value = parsed_tokens[key]
                    if isinstance(value, int):
                        total += value
                    else:
                        parsed_tokens[key] = 0
                parsed_tokens["total"] = total
                tokens = parsed_tokens
        elif etype == "error" and error is None:
            raw_error = event.get("error") or event.get("message") or event
            if isinstance(raw_error, dict):
                error = str(raw_error.get("message") or raw_error.get("type") or "OpenCode error")
            else:
                error = str(raw_error)

    if len(session_ids) > 1 and stream_error is None:
        stream_error = "OpenCode emitted multiple session IDs"
    return {
        "response": "".join(text_parts),
        "session_id": session_ids[0] if len(session_ids) == 1 else None,
        "session_ids": session_ids,
        "tools": tools,
        "error": error or stream_error,
        "completed": last_finish_reason == "stop" and not open_step and step_count == 1,
        "tokens": tokens,
    }


def _model_from_export(payload: object) -> str | None:
    if not isinstance(payload, dict):
        return None
    info = payload.get("info") if isinstance(payload.get("info"), dict) else {}
    candidates: list[object] = []
    messages = payload.get("messages")
    if isinstance(messages, list):
        for message in messages:
            if not isinstance(message, dict):
                continue
            msg_info = message.get("info") if isinstance(message.get("info"), dict) else {}
            if message.get("type") == "assistant" or msg_info.get("role") == "assistant":
                candidates.extend((message.get("model"), msg_info.get("model")))
    candidates.extend((info.get("model"), payload.get("model")))
    for candidate in candidates:
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
        if isinstance(candidate, dict):
            provider = candidate.get("providerID") or candidate.get("provider")
            model_id = candidate.get("modelID") or candidate.get("id") or candidate.get("model")
            if isinstance(provider, str) and isinstance(model_id, str) and provider and model_id:
                return model_id if model_id.startswith(f"{provider}/") else f"{provider}/{model_id}"
            if isinstance(model_id, str) and model_id.strip():
                return model_id.strip()
    return None


def export_session_model(
    cli: str, session_id: str, env: dict[str, str], cwd: str, timeout: int = 15,
) -> str | None:
    if not SESSION_ID_PATTERN.fullmatch(session_id) or timeout < 1:
        return None
    try:
        proc = subprocess.run(
            [cli, "--standalone", "session", "export", session_id],
            cwd=cwd, env=env, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0 or not (proc.stdout or "").strip():
        return None
    try:
        payload = json.loads(proc.stdout)
    except ValueError:
        return None
    return _model_from_export(payload)


def delete_sessions(
    cli: str, session_ids: list[str], env: dict[str, str], cwd: str, timeout: int = 10,
) -> None:
    if timeout < 1:
        return
    for session_id in session_ids:
        if not SESSION_ID_PATTERN.fullmatch(session_id):
            continue
        try:
            subprocess.run(
                [cli, "--standalone", "session", "delete", session_id],
                cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                capture_output=True, text=True, timeout=timeout, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            pass


def _emit(out: TextIO, payload: dict[str, Any]) -> None:
    out.write(json.dumps(payload, separators=(",", ":")) + "\n")
    out.flush()


def _error_envelope(error: str, exit_code: int) -> dict[str, Any]:
    return {
        "schema": RESULT_SCHEMA,
        "status": "ERROR",
        "response": "",
        "model": None,
        "provider": "opencode",
        "session_id": None,
        "tokens": {},
        "duration_ms": None,
        "exit_code": exit_code,
        "error": error,
    }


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
            raise Refusal(f"OpenCode CLI {cli} is not an executable file", 127)
    except Refusal as refusal:
        _emit(out, _error_envelope(str(refusal), refusal.code))
        err.write(f"opencode_cli_client: {refusal}\n")
        return refusal.code

    try:
        workspace_root = tempfile.TemporaryDirectory(prefix="unitares-opencode-lane-")
    except OSError as exc:
        msg = f"could not create the OpenCode temporary directory: {exc}"
        _emit(out, _error_envelope(msg, 2))
        err.write(f"opencode_cli_client: {msg}\n")
        return 2

    with workspace_root as root:
        if not _isolated(root):
            msg = (
                "the temporary directory is inside a project (a parent holds "
                ".git, .agents, AGENTS.md, or OpenCode config)"
            )
            _emit(out, _error_envelope(msg, 2))
            err.write(f"opencode_cli_client: {msg}\n")
            return 2

        previous_term = None
        previous_int = None
        try:
            xdg = os.path.join(root, "xdg")
            workspace = os.path.join(root, "workspace")
            os.mkdir(xdg, 0o700)
            os.mkdir(workspace, 0o700)
            _write_locked_config(Path(xdg))
            child_env = opencode_env(environ, xdg)
            deadline = time.monotonic() + budget
            previous_term = signal.signal(signal.SIGTERM, _on_signal)
            previous_int = signal.signal(signal.SIGINT, _on_signal)
            _SIGNAL_CLEANUP.clear()
            _SIGNAL_CLEANUP.update({
                "cli": cli, "env": child_env, "cwd": workspace, "out": out,
            })
        except OSError as exc:
            msg = f"could not prepare the OpenCode workspace: {exc}"
            _emit(out, _error_envelope(msg, 2))
            err.write(f"opencode_cli_client: {msg}\n")
            return 2
        config_err = verify_effective_config(
            cli, child_env, workspace, deadline,
        )
        if config_err:
            signal.signal(signal.SIGTERM, previous_term)
            signal.signal(signal.SIGINT, previous_int)
            _emit(out, _error_envelope(config_err, 2))
            err.write(f"opencode_cli_client: {config_err}\n")
            return 2

        prompt_file = os.path.join(root, "prompt.txt")
        try:
            fd = os.open(prompt_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                fh = os.fdopen(fd, "w", encoding="utf-8")
            except Exception:
                os.close(fd)
                raise
            with fh:
                fh.write(prompt + TEXT_ONLY)
        except OSError as exc:
            if previous_term is not None:
                signal.signal(signal.SIGTERM, previous_term)
            if previous_int is not None:
                signal.signal(signal.SIGINT, previous_int)
            msg = f"could not write the OpenCode prompt file: {exc}"
            _emit(out, _error_envelope(msg, 2))
            err.write(f"opencode_cli_client: {msg}\n")
            return 2

        model = resolve_model(environ)
        cmd = [
            cli, "--standalone", "run", "--archived",
            "--format", "json", "--agent", CONSULT_AGENT,
            "-m", model, "--file", prompt_file,
            "Answer the attached consult brief. Do not use tools.",
        ]

        run_timeout = _remaining_s(deadline)
        if run_timeout < 1:
            signal.signal(signal.SIGTERM, previous_term)
            signal.signal(signal.SIGINT, previous_int)
            msg = f"OpenCode CLI timed out after {budget}s"
            _emit(out, _error_envelope(msg, 124))
            err.write(f"opencode_cli_client: {msg}\n")
            return 124

        global _ACTIVE_PROC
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
            signal.signal(signal.SIGTERM, previous_term)
            signal.signal(signal.SIGINT, previous_int)
            msg = f"could not start OpenCode CLI: {exc}"
            _emit(out, _error_envelope(msg, 127))
            err.write(f"opencode_cli_client: {msg}\n")
            return 127
        _ACTIVE_PROC = proc

        try:
            stdout, stderr = proc.communicate(timeout=run_timeout)
        except subprocess.TimeoutExpired:
            _stop(proc)
            captured = ""
            try:
                captured, _ = proc.communicate(timeout=KILL_GRACE_S)
            except Exception:  # noqa: BLE001
                pass
            parsed_abort = parse_opencode_events(captured or "")
            _SIGNAL_CLEANUP["session_ids"] = list(parsed_abort["session_ids"])
            delete_sessions(
                cli, parsed_abort["session_ids"], child_env, workspace,
                timeout=max(1, min(10, _remaining_s(deadline) or 1)),
            )
            _ACTIVE_PROC = None
            signal.signal(signal.SIGTERM, previous_term)
            signal.signal(signal.SIGINT, previous_int)
            msg = f"OpenCode CLI timed out after {budget}s"
            _emit(out, _error_envelope(msg, 124))
            err.write(f"opencode_cli_client: {msg}\n")
            return 124

        parsed = parse_opencode_events(stdout or "")
        _SIGNAL_CLEANUP["session_ids"] = list(parsed["session_ids"])
        served = None
        if parsed["session_id"]:
            served = export_session_model(
                cli, parsed["session_id"], child_env, workspace,
                timeout=min(15, max(1, _remaining_s(deadline))),
            )
        delete_sessions(
            cli, parsed["session_ids"], child_env, workspace,
            timeout=min(10, max(1, _remaining_s(deadline))),
        )
        _ACTIVE_PROC = None
        signal.signal(signal.SIGTERM, previous_term)
        signal.signal(signal.SIGINT, previous_int)

        raw_proc_exit = proc.returncode if proc.returncode is not None else 1
        effective_exit = raw_proc_exit if raw_proc_exit >= 0 else 128 - raw_proc_exit

        error = parsed["error"]
        if parsed["tools"]:
            names = ", ".join(dict.fromkeys(parsed["tools"]))
            error = f"OpenCode attempted disallowed tool events in read-only lane: {names}"
        elif not error and effective_exit != 0:
            headline = next((line.strip() for line in (stderr or "").splitlines() if line.strip()), None)
            error = headline[:300] if headline else f"OpenCode CLI exited with status {effective_exit}"
        elif not error and not parsed["completed"]:
            error = "OpenCode CLI stream ended without a completed stop"
        elif not error and not str(parsed["response"]).strip():
            error = "OpenCode CLI returned an empty response"
        elif not error and served:
            prefix = served.split("/", 1)[0].lower()
            tokens = {tok for tok in re.split(r"[^a-z0-9]+", served.lower()) if tok}
            if prefix in LOCAL_PREFIXES or served.lower().startswith("local-"):
                error = f"OpenCode executed a local or disallowed model {served!r}"
            elif "deepseek" not in tokens:
                error = f"OpenCode executed a non-DeepSeek model {served!r}"

        ok = (
            effective_exit == 0
            and parsed["completed"]
            and error is None
            and bool(str(parsed["response"]).strip())
        )
        exit_code = 0 if ok else (effective_exit if effective_exit > 0 else 1)
        _emit(out, {
            "schema": RESULT_SCHEMA,
            "status": "SUCCESS" if ok else "ERROR",
            "response": parsed["response"] if ok else "",
            "model": served,
            "provider": "opencode",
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
