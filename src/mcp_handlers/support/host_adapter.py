"""Strong-heterogeneous inference host adapter — subscription-CLI models via the orchestrator.

This wires the `codex:host-adapter` / `claude:host-adapter` /
`antigravity:host-adapter` / `hermes:host-adapter` / `muse:host-adapter` /
`grok:host-adapter` / `opencode:host-adapter` registry entries (see ``inference_registry.py``) into a
*working* path. It does NOT add a metered model-API dependency (CLAUDE.md
execution-cost policy): it drives the operator's **subscription-auth CLIs** —
Codex app-server with a ``codex exec`` compatibility fallback (ChatGPT
subscription, ``~/.codex/auth.json``), ``claude -p`` (Claude subscription),
Antigravity ``agy -p`` (Google subscription, via ``antigravity_cli_client.py``),
Hermes, Muse Code, Grok Build (via ``grok_cli_client.py``), and OpenCode
(via ``opencode_cli_client.py``). Provider-reported usage and cost metadata are preserved when the
CLI exposes them; subscription-backed does not mean zero-cost.

Architecture (the load-bearing decision): strong models run for *minutes*, so they
are dispatched **asynchronously via the agent-orchestrator** (`POST /v1/agents` →
`POST /v1/executions/:id/await`), NOT through the synchronous 30s ``call_model`` tool.
This is the §5.6 lesson — strong-heterogeneous reasoners route via BEAM coordination,
never a blocking compute endpoint. The orchestrator owns lifecycle (kill_tree,
max_runtime); this module only builds the spec and relays the result.

Gated by ``UNITARES_HOST_ADAPTER_ENABLED`` (default OFF — deferred, opt-in).
``UNITARES_HOST_ADAPTER_DISABLED_HOSTS`` switches individual hosts off while the
rest stay on (a suspended provider account still has a working CLI binary, so
nothing local can detect it). Every failure mode degrades to a structured
error; it never raises into a handler.

With ``UNITARES_ORCHESTRATOR_PROFILES=1`` each call sends only the closed
request ``{"profile": "host.<name>", "vars": {...}}`` for the orchestrator's
launch profile (inference-hosts-config-v0.md §2.5), never a command or an
environment. A refused profile spawn is the result: nothing is retried as a
raw spawn.
"""

from __future__ import annotations

import asyncio
import getpass
import re
import json
import math
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import logging

from . import direct_runner, host_availability
from .codex_app_server_client import (
    LANE_CONFIG_OVERRIDE_COUNT as CODEX_LANE_OVERRIDE_COUNT,
    admin_config_conflict as codex_admin_config_conflict,
    confinement_verified as codex_confinement_verified,
    lane_config_overrides as codex_lane_config_overrides,
    lane_workdir as codex_lane_workdir,  # noqa: F401 - for the dialectic reviewer
    mcp_disable_overrides as codex_mcp_disable_overrides,  # noqa: F401 - for the dialectic reviewer
)

logger = logging.getLogger(__name__)


# No ``--sandbox``: it selects codex's legacy read-only sandbox, which reads the
# whole disk. The ``-c`` overrides select a deny-read permission profile and
# switch off tools a read-only lane has no use for
# (codex_app_server_client.lane_config_overrides). The run happens in a fresh
# empty directory outside any repository, so no project configuration or
# instructions load, and codex runs as a child so the directory can be removed.
_CODEX_PERMISSION_ARGS = "".join(
    f'-c "$HA_CODEX_C{index}" ' for index in range(1, CODEX_LANE_OVERRIDE_COUNT + 1)
)


def _codex_exec_in_empty_dir(model_args: str) -> str:
    return (
        'ha_dir=$(mktemp -d "${TMPDIR:-/tmp}/unitares-codex-lane-XXXXXX") || exit 1; '
        'cd "$ha_dir" || exit 1; '
        '"$HA_CLI" exec --ignore-user-config --ephemeral --json '
        f"{_CODEX_PERMISSION_ARGS}--skip-git-repo-check "
        f'{model_args}"$HA_PROMPT" </dev/null; '
        'ha_status=$?; cd /; rmdir "$ha_dir"; exit "$ha_status"'
    )


def claude_shell_command(prefix: str) -> str:
    """The shell command for a claude lane that runs without a client process.

    Reads ``<prefix>_CLI``, ``<prefix>_PROMPT`` and ``<prefix>_MODEL``. The CLI
    runs in a fresh empty directory with ``--restricted``, which confines its
    file access to that directory; ``--tools ""`` alone does not. Shared with
    the dialectic reviewer's claude backend so the two cannot differ.
    """
    run = (f'"${prefix}_CLI" --safe-mode --restricted -p "${prefix}_PROMPT" --tools "" '
           "--no-session-persistence --output-format json")
    return (
        'dir=$(mktemp -d "${TMPDIR:-/tmp}/unitares-claude-XXXXXX") && cd "$dir" || exit 1; '
        f'if [ -n "${prefix}_MODEL" ]; then {run} --model "${prefix}_MODEL" </dev/null; '
        f'else {run} </dev/null; fi; '
        'status=$?; cd / && rmdir "$dir" 2>/dev/null; exit "$status"'
    )


_CODEX_EXEC_COMMAND = (
    'if [ -n "$HA_MODEL" ]; then '
    + _codex_exec_in_empty_dir('-m "$HA_MODEL" ')
    + "; else "
    + _codex_exec_in_empty_dir("")
    + "; fi"
)

_CODEX_INSTRUMENTED_COMMAND = (
    'if [ "$HA_CODEX_APP_SERVER" = "1" ]; then '
    '"$HA_PYTHON" "$HA_CODEX_APP_SERVER_CLIENT"; app_server_status=$?; '
    'if [ "$app_server_status" -ne 75 ]; then exit "$app_server_status"; fi; '
    'fi; '
    f"{_CODEX_EXEC_COMMAND}"
)

# host_id -> (CLI binary, sh -c template, model family). Subscription-auth CLIs only.
#
# Run via ``sh -c ... </dev/null``: the orchestrator keeps the child's stdin open
# as a pipe, and ``codex exec`` / ``claude -p`` block on "Reading additional input
# from stdin..." (then get max_runtime-killed) unless stdin is closed. The prompt
# is passed via the ``HA_PROMPT`` env var (quoted, never argv-interpolated) so it
# is injection-safe. ``exec`` replaces the shell so the orchestrator's kill_tree
# signals the CLI directly. Verified live 2026-06-30 (codex exit 0, real answer).
_HOST_COMMANDS = {
    "codex:host-adapter": (
        "codex",
        # App-server reports the selected model and explicit service reroutes.
        # The one-shot client exits 75 only before a turn request is sent, which
        # is the sole point where retrying through exec JSONL cannot duplicate
        # inference. The fallback keeps older Codex CLIs usable and retains the
        # typed agent_message boundary from the original adapter.
        _CODEX_INSTRUMENTED_COMMAND,
        "openai_codex",
    ),
    "claude:host-adapter": (
        "claude",
        claude_shell_command("HA"),
        "anthropic_claude",
    ),
    "antigravity:host-adapter": (
        "agy",
        # The client owns the empty workspace, the allowlisted environment and
        # resume-on-stall; see antigravity_cli_client.py.
        'exec "$HA_PYTHON" "$HA_ANTIGRAVITY_CLIENT" </dev/null',
        "google_antigravity",
    ),
    "hermes:host-adapter": (
        "hermes",
        # The client owns the empty workspace, --query-file, allowlisted
        # environment, and --safe-mode --toolsets "" confinement; see
        # hermes_cli_client.py.
        'exec "$HA_PYTHON" "$HA_HERMES_CLIENT" </dev/null',
        "zhipu_hermes",
    ),
    "muse:host-adapter": (
        "muse",
        # The client owns the empty workspace, --prompt-file, allowlisted
        # environment, and read-only muse exec flags; see muse_cli_client.py.
        'exec "$HA_PYTHON" "$HA_MUSE_CLIENT" </dev/null',
        "meta_muse",
    ),
    "grok:host-adapter": (
        "grok",
        # The client runs the standalone `grok` CLI in an isolated HOME with
        # explicit --deny rules (preferred), or falls back to `cursor_sdk` when
        # HA_GROK_TRANSPORT=sdk; see grok_cli_client.py.
        'if [ "$HA_GROK_TRANSPORT" = "sdk" ]; then '
        'exec "$HA_CLI" -I "$HA_GROK_CLIENT" </dev/null; '
        'else exec "$HA_PYTHON" -I "$HA_GROK_CLIENT" </dev/null; fi',
        "xai_grok",
    ),
    "opencode:host-adapter": (
        "opencode",
        # The client owns the empty workspace, isolated deny-all config,
        # --file prompt, and standalone OpenCode run; see opencode_cli_client.py.
        'exec "$HA_PYTHON" "$HA_OPENCODE_CLIENT" </dev/null',
        "deepseek_opencode",
    ),
}

#: host_id -> the launch profile scripts/ops/orchestrator-profiles.py writes.
_HOST_PROFILES = {
    "codex:host-adapter": "host.codex",
    "claude:host-adapter": "host.claude",
    "antigravity:host-adapter": "host.antigravity",
    "hermes:host-adapter": "host.hermes",
    "muse:host-adapter": "host.muse",
    "grok:host-adapter": "host.grok",
    "opencode:host-adapter": "host.opencode",
}

#: Hosts that can read a project (``project_dir``). agy has no file access that
#: can be confined to one directory, so it answers from the brief.
PROJECT_READING_HOSTS = frozenset({"claude:host-adapter", "codex:host-adapter"})

#: Profiles whose client takes the caller's deadline (HA_TIMEOUT_S). The
#: codex profile has none: its max_runtime_ms is the backstop.
_PROFILES_WITH_TIMEOUT = frozenset({
    "host.claude", "host.antigravity", "host.hermes", "host.muse", "host.grok",
    "host.opencode",
})

#: The profiles' HA_TIMEOUT_S pattern allows three digits.
_PROFILE_TIMEOUT_MAX_S = 999

_CLI_ENV_OVERRIDES = {
    "codex:host-adapter": "UNITARES_CODEX_CLI",
    "claude:host-adapter": "UNITARES_CLAUDE_CLI",
    # Shared with the dialectic reviewer's Antigravity backend.
    "antigravity:host-adapter": "UNITARES_ANTIGRAVITY_CLI",
    "hermes:host-adapter": "UNITARES_HERMES_CLI",
    "muse:host-adapter": "UNITARES_MUSE_CLI",
    "grok:host-adapter": "UNITARES_GROK_CLI",
    "opencode:host-adapter": "UNITARES_OPENCODE_CLI",
}

_ANTIGRAVITY_RESULT_SCHEMA = "unitares.antigravity_cli_result.v1"
_HERMES_RESULT_SCHEMA = "unitares.hermes_cli_result.v1"
_MUSE_RESULT_SCHEMA = "unitares.muse_cli_result.v1"
_GROK_RESULT_SCHEMA = "unitares.grok_cli_result.v1"
_OPENCODE_RESULT_SCHEMA = "unitares.opencode_cli_result.v1"

#: Unknown disabled-host names already warned about, so a typo logs once per
#: process rather than on every availability probe.
_WARNED_UNKNOWN_DISABLED: set[str] = set()

#: Short names accepted by UNITARES_HOST_ADAPTER_DISABLED_HOSTS.
_HOST_ALIASES = {
    "claude": "claude:host-adapter",
    "anthropic": "claude:host-adapter",
    "codex": "codex:host-adapter",
    "openai": "codex:host-adapter",
    "antigravity": "antigravity:host-adapter",
    "agy": "antigravity:host-adapter",
    "hermes": "hermes:host-adapter",
    "nous": "hermes:host-adapter",
    "glm": "hermes:host-adapter",
    "zhipu": "hermes:host-adapter",
    "muse": "muse:host-adapter",
    "meta": "muse:host-adapter",
    "grok": "grok:host-adapter",
    "xai": "grok:host-adapter",
    "opencode": "opencode:host-adapter",
    "deepseek": "opencode:host-adapter",
    # Not "gemini": UNITARES_DIALECTIC_REVIEWER_HOST=gemini means the external
    # OpenAI-compatible reviewer, and the two must not share a name.
}
# Seconds the agy client's own deadline stays ahead of the orchestrator await:
# covers child start-up, the kill-and-reap after a timeout, and the envelope.
# Scaled down for shorter budgets, but not below the client's own 5 s
# post-kill reap plus start-up, or a hung agy outlives the await window. Below
# timeout_s=9 the client gets 1 s and the margin cannot hold: such a budget is
# too small for this lane, and a hung agy there surfaces as still_running.
_CLIENT_DEADLINE_MARGIN_S = 15
_CLIENT_DEADLINE_MIN_MARGIN_S = 8


def _client_deadline_s(timeout_s: int) -> int:
    margin = min(_CLIENT_DEADLINE_MARGIN_S,
                 max(_CLIENT_DEADLINE_MIN_MARGIN_S, timeout_s // 4))
    return max(1, timeout_s - margin)

_TERMINAL_ANSWER_SCHEMA = "unitares.terminal_answer.v1"
_CODEX_APP_SERVER_RESULT_SCHEMA = "unitares.codex_app_server_result.v1"
_TERMINAL_ANSWER_STATUSES = frozenset({"complete", "needs_input", "declined"})
_TERMINAL_ANSWER_CONTRACT = f"""
Return exactly one JSON object and no Markdown fence or surrounding text:
{{"schema":"{_TERMINAL_ANSWER_SCHEMA}","status":"complete","answer":"your final answer"}}
Use status "complete" only when answer is the final answer to the request. Use
"needs_input" when required information is missing, and "declined" when you
cannot answer. A plan, progress report, promise of future work, or description
of what you would do is not a complete answer. The object must contain exactly
the keys schema, status, and answer; answer must be a string.
""".strip()


def host_cli_env_var(host_id: str) -> Optional[str]:
    """The operator variable that pins this host's CLI, for recovery text.

    Exists so callers can name the right knob without reaching into this
    module's tables: a recovery action that says UNITARES_CLAUDE_CLI to
    somebody whose Codex call failed sends them to configure the wrong thing.
    """
    return _CLI_ENV_OVERRIDES.get(host_id)


def _is_executable(path: str) -> bool:
    return os.path.isfile(path) and os.access(path, os.X_OK)


def _configured_cli_override(host_id: str) -> str:
    """Return the operator-pinned CLI path for a known adapter, if any.

    Literal reads, not a lookup through _CLI_ENV_OVERRIDES: the flag catalog
    (docs/FLAGS.md) finds readers by scanning for literal variable names.
    """
    if host_id == "claude:host-adapter":
        return os.environ.get("UNITARES_CLAUDE_CLI", "").strip()
    if host_id == "codex:host-adapter":
        return os.environ.get("UNITARES_CODEX_CLI", "").strip()
    if host_id == "antigravity:host-adapter":
        return os.environ.get("UNITARES_ANTIGRAVITY_CLI", "").strip()
    if host_id == "hermes:host-adapter":
        return os.environ.get("UNITARES_HERMES_CLI", "").strip()
    if host_id == "muse:host-adapter":
        return os.environ.get("UNITARES_MUSE_CLI", "").strip()
    if host_id == "grok:host-adapter":
        return os.environ.get("UNITARES_GROK_CLI", "").strip()
    if host_id == "opencode:host-adapter":
        return os.environ.get("UNITARES_OPENCODE_CLI", "").strip()
    return ""


def _configured_hermes_provider() -> str:
    """Default provider for hermes:host-adapter (empty -> client default 'nous')."""
    return os.environ.get("UNITARES_HERMES_PROVIDER", "").strip()


def _configured_hermes_model() -> str:
    """Default model for hermes:host-adapter (empty -> client default 'z-ai/glm-5.3')."""
    return os.environ.get("UNITARES_HERMES_MODEL", "").strip()


def _configured_muse_model() -> str:
    """Default model for muse:host-adapter (empty -> client default 'muse-wonder-1.0')."""
    return os.environ.get("UNITARES_MUSE_MODEL", "").strip()


def _configured_grok_model() -> str:
    """Default model for grok:host-adapter (empty -> client default 'grok-4.7')."""
    return os.environ.get("UNITARES_GROK_MODEL", "").strip()


def _configured_opencode_model() -> str:
    """Default model for opencode:host-adapter (empty -> client default DeepSeek)."""
    return os.environ.get("UNITARES_OPENCODE_MODEL", "").strip()


_GROK_SDK_PROBE_CACHE: dict[str, tuple[float, bool, float, bool]] = {}
_GROK_SDK_PROBE_TTL_S = 300.0
_GROK_SDK_TIMEOUT_TTL_S = 30.0
# Discovery tools time out at 5s; keep the SDK import probe inside that budget.
# The profile generator uses the same limit so a slow import cannot make one
# side advertise Grok while the other caches it unavailable.
_GROK_SDK_PROBE_TIMEOUT_S = 4.0


def _grok_probe_interpreter(python: Optional[str] = None) -> str:
    return os.path.abspath(python or sys.executable)


def grok_sdk_probe_timed_out(python: Optional[str] = None) -> bool:
    """Whether the cached Grok SDK probe for ``python`` ended in a timeout."""
    cached = _GROK_SDK_PROBE_CACHE.get(_grok_probe_interpreter(python))
    if cached is None:
        return False
    now = time.monotonic()
    return cached[3] and now - cached[0] < cached[2]


def grok_sdk_available(python: Optional[str] = None, *, force: bool = False) -> bool:
    """Whether ``python`` can import the optional Grok Build SDK under ``-I``.

    Launch profiles run the Grok client as ``python -I``, so a user-site
    install that ``find_spec`` can see must not count as available. The
    result is cached briefly so registry reads do not fork a Python process
    on every call. A call path passes ``force=True`` after a cached timeout
    so a slow import is retried instead of reported as a missing SDK.
    """
    interpreter = _grok_probe_interpreter(python)
    now = time.monotonic()
    cached = _GROK_SDK_PROBE_CACHE.get(interpreter)
    if (
        not force
        and cached is not None
        and now - cached[0] < cached[2]
    ):
        return cached[1]
    ttl = _GROK_SDK_PROBE_TTL_S
    timed_out = False
    try:
        import subprocess
        completed = subprocess.run(
            [interpreter, "-I", "-c", "import cursor_sdk"],
            check=False,
            capture_output=True,
            timeout=_GROK_SDK_PROBE_TIMEOUT_S,
        )
        available = completed.returncode == 0
    except Exception as exc:  # noqa: BLE001
        import subprocess
        available = False
        if isinstance(exc, subprocess.TimeoutExpired):
            # A slow import is not a missing SDK. Cache the miss only briefly
            # so registry reads do not pay the full probe on every call.
            ttl = _GROK_SDK_TIMEOUT_TTL_S
            timed_out = True
    _GROK_SDK_PROBE_CACHE[interpreter] = (now, available, ttl, timed_out)
    return available


def _is_python_executable(path: str) -> bool:
    """Whether ``path`` names a Python interpreter rather than a standalone CLI."""
    base = os.path.basename(path).lower()
    if base in ("python", "pypy"):
        return True
    for prefix in ("python", "pypy"):
        if base.startswith(prefix) and len(base) > len(prefix) and base[len(prefix)] in "0123456789.-_":
            return True
    return False


def _grok_uses_sdk(path: str, *, retry_timeout: bool = False) -> bool:
    """Whether ``path`` should run grok_cli_client via the Python cursor_sdk path.

    Recognizes Python/PyPy interpreter basenames directly, treats a basename of
    ``grok`` as the standalone CLI without probing, and probes custom-named
    override executables (for example a venv wrapper script) with ``-I -c
    'import cursor_sdk'`` so existing SDK overrides keep working.
    """
    if _is_python_executable(path):
        return True
    if os.path.basename(path).lower() == "grok":
        return False
    return grok_sdk_available(
        path,
        force=retry_timeout and grok_sdk_probe_timed_out(path),
    )


def _find_standalone_grok_cli(*, allow_path: bool = True) -> Optional[str]:
    """Locate an installed standalone ``grok`` CLI executable, if present.

    When ``allow_path`` is False (launch-profile mode), searches the exact same
    deterministic directories in the same order as
    ``scripts/ops/orchestrator-profiles.py:find_cli("grok", ...)`` so server
    readiness matches generated profiles instead of drifting on ``PATH``.
    """
    if allow_path:
        discovered = shutil.which("grok")
        if discovered and _is_executable(discovered):
            return os.path.abspath(discovered)
    candidates = [
        Path.home() / ".grok" / "bin" / "grok",
        Path.home() / ".local" / "bin" / "grok",
        Path("/opt/homebrew/bin/grok"),
        Path("/usr/local/bin/grok"),
        Path("/usr/bin/grok"),
    ]
    for candidate in candidates:
        candidate_text = str(candidate)
        if _is_executable(candidate_text):
            return os.path.abspath(candidate_text)
    return None


def _resolve_grok_python(*, retry_timeout: bool = False) -> Optional[str]:
    """Resolve the standalone ``grok`` CLI first, else a ``cursor_sdk`` Python."""
    override = _configured_cli_override("grok:host-adapter")
    if override:
        expanded = os.path.expanduser(override)
        if not os.path.isabs(expanded):
            return None
        expanded = os.path.abspath(expanded)
        if not _is_executable(expanded):
            return None
        if _is_python_executable(expanded):
            if grok_sdk_available(
                expanded,
                force=retry_timeout and grok_sdk_probe_timed_out(expanded),
            ):
                return expanded
            return None
        # Either standalone `grok` CLI or a custom-named SDK wrapper script;
        # _grok_uses_sdk distinguishes the two at dispatch time.
        return expanded
    profile_mode = orchestrator_profiles_enabled() and not direct_runner.runs_directly()
    standalone = _find_standalone_grok_cli(allow_path=not profile_mode)
    if standalone is not None:
        return standalone
    if profile_mode:
        # Profile mode with SDK fallback runs the interpreter baked into
        # host.grok. Without a standalone grok CLI or an override, the server
        # cannot see that interpreter, so it must be named.
        return None
    if grok_sdk_available(force=retry_timeout and grok_sdk_probe_timed_out()):
        return os.path.abspath(sys.executable)
    return None


def resolve_host_cli(host_id: str, *, retry_timeout: bool = False) -> Optional[str]:
    """Resolve a host CLI even when a launchd service has a sparse ``PATH``.

    Operator overrides win, then the inherited PATH, then conservative
    per-user/Homebrew locations. Only executable files are returned. The
    resolved absolute path is passed to the orchestrator child explicitly, so
    availability probing and execution cannot disagree because their PATHs do.
    """
    spec = _HOST_COMMANDS.get(host_id)
    if spec is None:
        return None

    override = _configured_cli_override(host_id)
    if override and host_id != "grok:host-adapter":
        expanded = os.path.abspath(os.path.expanduser(override))
        return expanded if _is_executable(expanded) else None

    cli = spec[0]
    if cli == "hermes":
        # Prefer the Hermes venv binary over ~/.local/bin/hermes when present
        # so the CLI runs on its matching Python without wrapper stderr noise.
        hermes_home = Path(os.path.expanduser(os.environ.get("HERMES_HOME") or "~/.hermes"))
        for venv_bin in (
            hermes_home / "hermes-agent" / ".hermes" / "bin" / "hermes",
            Path.home() / ".hermes" / "hermes-agent" / ".hermes" / "bin" / "hermes",
        ):
            venv_text = str(venv_bin)
            if _is_executable(venv_text):
                return os.path.abspath(venv_text)

    if host_id == "grok:host-adapter":
        return _resolve_grok_python(retry_timeout=retry_timeout)

    discovered = shutil.which(cli)
    if discovered:
        return os.path.abspath(discovered)

    candidates = [
        Path.home() / ".local" / "bin" / cli,
        Path("/opt/homebrew/bin") / cli,
        Path("/usr/local/bin") / cli,
    ]
    for candidate in candidates:
        candidate_text = str(candidate)
        if _is_executable(candidate_text):
            return candidate_text
    return None


def _current_username() -> str:
    """The username to hand a subscription CLI, never empty if it can be helped.

    `getpass.getuser()` reads the environment first and falls back to a uid
    lookup in the password database, which is what makes this useful under a
    service manager that strips USER. Its failure mode is an exception, not a
    wrong answer, so an empty string is the honest last resort.
    """
    try:
        return getpass.getuser()
    except Exception:  # pragma: no cover - no uid entry is pathological
        return os.environ.get("USER", "")


def host_adapter_enabled() -> bool:
    """Opt-in flag. Default OFF — the strong-het path is deferred/opt-in per the cost policy."""
    return os.environ.get("UNITARES_HOST_ADAPTER_ENABLED", "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def project_reading_available() -> bool:
    """Whether hosts start from launch profiles, which fix the projects they may read."""
    return orchestrator_profiles_enabled() and not direct_runner.runs_directly()


def orchestrator_profiles_enabled() -> bool:
    """Whether spawns go out as the orchestrator's launch profiles. Default
    OFF until the orchestrator serves the generated profiles file."""
    return os.environ.get("UNITARES_ORCHESTRATOR_PROFILES", "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


#: The Codex, Claude, Antigravity, Hermes, Muse, Grok and OpenCode adapters are an operator
#: extension, not part of the default install: they run through the agent
#: orchestrator (elixir/agent_orchestrator, launchd only), which no Compose
#: service starts.
HOST_ADAPTER_EXTENSION = "agent_orchestrator"
HOST_ADAPTER_EXTENSION_NOTE = (
    "Operator extension, off on a default install: the Codex, Claude, "
    "Antigravity, Hermes, Muse, Grok and OpenCode adapters run through the agent "
    "orchestrator, which the default install does not start. It serves "
    "delegate_inference and consult(effort='thorough'). An operator turns it "
    "on by running the orchestrator, setting UNITARES_HOST_ADAPTER_ENABLED=1 "
    "and AGENT_ORCHESTRATOR_BEARER_TOKEN, putting an authenticated CLI on PATH "
    "(for Grok, the standalone grok CLI or cursor_sdk importable under -I)."
)


_DIRECT_NOTE = (
    "This server runs the Codex, Claude, Antigravity, Hermes, Muse, Grok and OpenCode "
    "adapters itself, through the command-line tools signed in on its machine. "
    "They serve delegate_inference and consult(effort='thorough'). "
    "other_models in its settings.toml turns them on or off; "
    "UNITARES_HOST_ADAPTER_ENABLED (1 or 0) wins over the file."
)


def host_adapter_note() -> str:
    """What the strong hosts are and how to turn them on, for this server."""
    return _DIRECT_NOTE if direct_runner.runs_directly() else HOST_ADAPTER_EXTENSION_NOTE


def host_adapter_ids() -> tuple[str, ...]:
    """The host ids the orchestrator extension, or this server directly, serves."""
    return tuple(_HOST_COMMANDS)


def host_adapter_lane_configured() -> bool:
    """Whether this server is set up to run host adapters at all: the opt-in flag
    AND either the orchestrator bearer or the direct route. Per-host readiness (CLI on
    PATH, cooldown, operator switch-off) is ``host_adapter_available``."""
    return host_adapter_enabled() and _can_run_commands()


def host_adapter_disabled_hosts() -> frozenset[str]:
    """Hosts the operator switched off individually.

    Comma-separated host ids, or a short name for one (``codex``, ``openai``;
    ``claude``, ``anthropic``; ``antigravity``, ``agy``). It covers the
    host-adapter lanes (``delegate_inference`` and thorough ``consult``) only;
    the dialectic reviewer's backend is chosen by
    ``UNITARES_DIALECTIC_REVIEWER_HOST``. Exists because availability probing only sees the local side:
    a CLI whose provider account is suspended still resolves and still looks
    available. A name that matches no host is logged, not silently accepted,
    since a typo here leaves the lane it meant to switch off running.
    """
    raw = os.environ.get("UNITARES_HOST_ADAPTER_DISABLED_HOSTS", "")
    disabled = set()
    for item in raw.split(","):
        name = item.strip().lower()
        if not name:
            continue
        host_id = name if name in _HOST_COMMANDS else _HOST_ALIASES.get(name)
        if host_id is None:
            if name not in _WARNED_UNKNOWN_DISABLED:
                _WARNED_UNKNOWN_DISABLED.add(name)
                logger.warning(
                    "[host_adapter] UNITARES_HOST_ADAPTER_DISABLED_HOSTS names "
                    "unknown host %r; known: %s",
                    name, ", ".join(sorted(_HOST_COMMANDS)),
                )
            continue
        disabled.add(host_id)
    return frozenset(disabled)


def codex_app_server_instrumentation_enabled() -> bool:
    """Whether Codex consults use model-aware app-server before exec fallback."""
    return os.environ.get(
        "UNITARES_CODEX_APP_SERVER_INSTRUMENTATION", "1"
    ).strip().lower() not in ("0", "false", "no", "off")


def _can_run_commands() -> bool:
    """A configured orchestrator, or this server's own runner (direct_runner)."""
    return direct_runner.runs_directly() or bool(os.environ.get("AGENT_ORCHESTRATOR_BEARER_TOKEN"))


def _orchestrator_url() -> str:
    return os.environ.get("AGENT_ORCHESTRATOR_URL", "http://127.0.0.1:8789").rstrip("/")


def host_adapter_available(host_id: str) -> bool:
    """A host adapter is available only when: opt-in flag on, its CLI resolves,
    there is a way to run it (a bearer token for the orchestrator, or the direct
    route), and the provider is not
    in a cooldown after a quota or auth failure (host_availability). Orchestrator
    reachability is checked at call time (fail-safe), not here, to keep this
    cheap for the registry."""
    if not host_adapter_enabled():
        return False
    spec = _HOST_COMMANDS.get(host_id)
    if spec is None:
        return False
    if host_id in host_adapter_disabled_hosts():
        return False
    if host_availability.cooldown(host_id) is not None:
        return False
    # Cheap checks first: a Grok SDK import probe must not run when nothing
    # can launch the adapter.
    if not _can_run_commands():
        return False
    return resolve_host_cli(host_id) is not None


# The bare marker line ``codex exec`` prints immediately before the assistant
# turn. Everything above the LAST one is banner, echoed prompt, and exec traces.
_CODEX_ANSWER_MARKER = "codex"


def codex_answer_region_located(raw: str) -> bool:
    """True when Codex output carries a typed or legacy answer region.

    Current adapters consume the JSONL ``agent_message`` event. The legacy bare
    marker remains recognized so failures from older deployed CLIs stay
    diagnosable during rollout.
    """
    lines = raw.splitlines()
    app_server_answer = any(
        payload.get("schema") == _CODEX_APP_SERVER_RESULT_SCHEMA
        and isinstance(payload.get("text"), str)
        and bool(payload["text"].strip())
        for payload in _codex_jsonl_payloads(lines)
    )
    return app_server_answer or bool(_codex_agent_messages(lines)) or any(
        line.strip() == _CODEX_ANSWER_MARKER for line in lines
    )


def _codex_jsonl_payloads(output_lines: List[str]) -> List[Dict[str, Any]]:
    """Parse only complete JSONL event lines, ignoring stderr diagnostics."""
    payloads: List[Dict[str, Any]] = []
    for line in output_lines:
        try:
            value = json.loads(line.strip())
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(value, dict):
            payloads.append(value)
    return payloads


def _codex_agent_messages(output_lines: List[str]) -> List[str]:
    messages: List[str] = []
    for payload in _codex_jsonl_payloads(output_lines):
        if payload.get("type") != "item.completed":
            continue
        item = payload.get("item")
        if not isinstance(item, dict) or item.get("type") != "agent_message":
            continue
        text = item.get("text")
        if isinstance(text, str) and text.strip():
            messages.append(text)
    return messages


def _extract_codex_app_server_result(
    payload: Dict[str, Any],
) -> tuple[str, Dict[str, Any]]:
    """Normalize the one-shot app-server client's richer result envelope."""
    text = payload.get("text")
    if not isinstance(text, str):
        text = ""
    warnings = payload.get("warnings")
    if not isinstance(warnings, list):
        warnings = []
    warnings = [value for value in warnings if isinstance(value, str)]
    models_used = payload.get("models_used")
    if not isinstance(models_used, list):
        models_used = []
    models_used = [value for value in models_used if isinstance(value, str)]
    usage = payload.get("provider_usage")
    if not isinstance(usage, dict):
        usage = {}
    reroutes = payload.get("model_reroutes")
    if not isinstance(reroutes, list):
        reroutes = []
    errors = payload.get("errors")
    if not isinstance(errors, list):
        errors = []

    return text, {
        "model_used": payload.get("model_used"),
        "models_used": models_used,
        "model_selected": payload.get("model_selected"),
        "model_effective": payload.get("model_effective"),
        "model_provider": payload.get("model_provider"),
        "service_tier": payload.get("service_tier"),
        "model_reroutes": reroutes,
        "model_reporting_status": payload.get("model_reporting_status"),
        "provider_usage": usage,
        "tokens_used": payload.get("tokens_used", 0),
        "finish_reason": payload.get("finish_reason"),
        "provider_thread_id": payload.get("thread_id"),
        "provider_turn_id": payload.get("turn_id"),
        "provider_user_agent": payload.get("provider_user_agent"),
        "codex_cli_version": payload.get("codex_cli_version"),
        "provider_errors": [value for value in errors if isinstance(value, str)],
        "codex_transport": "app_server",
        "warnings": warnings,
    }


def _extract_codex_jsonl(output_lines: List[str]) -> tuple[str, Dict[str, Any]]:
    """Extract the final Codex answer and usage from documented JSONL events."""
    payloads = _codex_jsonl_payloads(output_lines)
    for payload in reversed(payloads):
        if payload.get("schema") == _CODEX_APP_SERVER_RESULT_SCHEMA:
            return _extract_codex_app_server_result(payload)

    messages = _codex_agent_messages(output_lines)
    usage: Dict[str, Any] = {}
    completed = False
    for payload in payloads:
        if payload.get("type") == "turn.completed":
            completed = True
            candidate = payload.get("usage")
            if isinstance(candidate, dict):
                usage = candidate

    if messages:
        input_tokens = usage.get("input_tokens")
        output_tokens = usage.get("output_tokens")
        tokens_used = sum(
            value for value in (input_tokens, output_tokens) if isinstance(value, int)
        )
        return messages[-1], {
            "model_used": None,
            "models_used": [],
            "model_reporting_status": "unavailable_from_exec_jsonl",
            "provider_usage": usage,
            "tokens_used": tokens_used,
            "finish_reason": "completed" if completed else None,
            "codex_transport": "exec_jsonl",
            "warnings": ["CLI did not report an exact model identifier"],
        }

    # Compatibility for a pre-JSONL transcript during a rolling deployment.
    return _extract_text(output_lines, family="openai_codex"), {
        "model_used": None,
        "models_used": [],
        "model_reporting_status": "unavailable_from_legacy_transcript",
        "codex_transport": "legacy_transcript",
        "warnings": [
            "Codex CLI returned no typed agent_message event; used legacy transcript parsing",
            "CLI did not report an exact model identifier",
        ],
    }


def _extract_text(output_lines: List[str], *, family: str) -> str:
    """Best-effort: pull the model's answer out of the captured CLI stdout.

    ``codex exec`` prints warnings + a bare ``codex`` marker line, then the answer,
    then a ``tokens used`` footer. We return everything after the LAST ``codex``
    marker, trimming the token footer. ``claude -p`` prints the answer directly.
    The raw output is always preserved separately by the caller.
    """
    lines = [ln.rstrip("\n") for ln in output_lines]
    if family == "openai_codex":
        marker_idx = None
        for i, ln in enumerate(lines):
            if ln.strip() == _CODEX_ANSWER_MARKER:
                marker_idx = i
        if marker_idx is not None:
            tail = lines[marker_idx + 1 :]
            # drop the trailing "tokens used / <n>" footer if present
            for j, ln in enumerate(tail):
                if ln.strip().lower() == "tokens used":
                    tail = tail[:j]
                    break
            return "\n".join(tail).strip()
    return "\n".join(lines).strip()


def _parse_json_output(raw: str) -> Optional[Dict[str, Any]]:
    """Parse a CLI JSON envelope, tolerating warning lines around it."""
    candidates = [raw.strip(), *(line.strip() for line in reversed(raw.splitlines()))]
    for candidate in candidates:
        if not candidate or not candidate.startswith("{"):
            continue
        try:
            value = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            return value
    return None


def _terminal_answer_prompt(prompt: str) -> str:
    """Add the response contract without interpolating the prompt into a shell."""
    return f"{prompt.rstrip()}\n\n--- UNITARES response contract ---\n{_TERMINAL_ANSWER_CONTRACT}"


def _validate_terminal_answer(text: str) -> tuple[str, Dict[str, str], Optional[str]]:
    """Validate and unwrap the model-authored terminal-answer envelope.

    Process exit and provider completion only establish that the CLI stopped.
    They do not establish that the model supplied a final answer. This parser is
    deliberately stricter than the provider-envelope parser above: warning text,
    Markdown fences, extra keys, and guessed defaults all fail closed.
    """
    try:
        payload = json.loads(text.strip())
    except (json.JSONDecodeError, TypeError):
        return "", {
            "schema": _TERMINAL_ANSWER_SCHEMA,
            "status": "malformed",
        }, "Host CLI returned a malformed terminal answer envelope"

    if not isinstance(payload, dict) or set(payload) != {"schema", "status", "answer"}:
        return "", {
            "schema": _TERMINAL_ANSWER_SCHEMA,
            "status": "malformed",
        }, "Host CLI returned an invalid terminal answer envelope"

    schema = payload.get("schema")
    status = payload.get("status")
    answer = payload.get("answer")
    if (
        schema != _TERMINAL_ANSWER_SCHEMA
        or status not in _TERMINAL_ANSWER_STATUSES
        or not isinstance(answer, str)
    ):
        return "", {
            "schema": _TERMINAL_ANSWER_SCHEMA,
            "status": "malformed",
        }, "Host CLI returned an invalid terminal answer envelope"

    terminal_answer = {"schema": schema, "status": status}
    if status != "complete":
        return "", terminal_answer, f"Host CLI returned nonterminal answer status '{status}'"
    if not answer.strip():
        return "", terminal_answer, "Host CLI returned an empty complete answer"
    return answer.strip(), terminal_answer, None


def _extract_antigravity_result(output_lines: List[str]) -> tuple[str, Dict[str, Any]]:
    """Unwrap the one-shot agy client's envelope; see antigravity_cli_client.py."""
    payload: Dict[str, Any] = {}
    for candidate in reversed(_codex_jsonl_payloads(output_lines)):
        if candidate.get("schema") == _ANTIGRAVITY_RESULT_SCHEMA:
            payload = candidate
            break
    if not payload:
        return "", {
            "models_used": [],
            "provider_errors": ["Antigravity client printed no result envelope"],
            "warnings": [],
        }
    response = payload.get("response")
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        usage = {}
    tokens_used = usage.get("total_tokens")
    resumes = payload.get("resumes")
    error = payload.get("error")
    pinned = payload.get("model_pinned")
    pinned = pinned.strip() if isinstance(pinned, str) and pinned.strip() else None
    # agy never reports the model that served the answer. A run that kept its
    # --model pin and completed is credited to that pin; a fallback to agy's
    # unnamed default, or a failed run, is credited to no model.
    accepted = bool(pinned) and payload.get("status") == "SUCCESS" and not error
    pin_fields: Dict[str, Any] = {"model_requested": pinned} if pinned else {}
    return (response if isinstance(response, str) else ""), {
        "model_used": None,
        "models_used": [],
        **pin_fields,
        "model_reporting_status": (
            "pinned_model_accepted" if accepted else "unavailable_from_antigravity_json"
        ),
        "provider_usage": usage,
        "tokens_used": tokens_used if isinstance(tokens_used, int) else 0,
        "finish_reason": payload.get("status"),
        "provider_thread_id": payload.get("conversation_id"),
        "antigravity_resumes": resumes if isinstance(resumes, dict) else {},
        "provider_errors": [error] if isinstance(error, str) and error else [],
        "warnings": ["Antigravity CLI does not report an exact model identifier"],
    }


def _extract_hermes_result(output_lines: List[str]) -> tuple[str, Dict[str, Any]]:
    """Unwrap the one-shot hermes client's envelope; see hermes_cli_client.py.

    ``agent_runner.ex`` flushes oversized stdout lines at 65,536-byte chunks
    without inserting separators. When a single large envelope is split across
    consecutive entries in ``output_lines``, reassemble contiguous fragments
    starting at ``{`` so large answers do not fail to parse.
    """
    payload: Dict[str, Any] = {}
    for candidate in reversed(_codex_jsonl_payloads(output_lines)):
        if candidate.get("schema") == _HERMES_RESULT_SCHEMA:
            payload = candidate
            break
    if not payload and output_lines:
        for start in range(len(output_lines) - 1, -1, -1):
            if not output_lines[start].lstrip().startswith("{"):
                continue
            for end in range(len(output_lines), start, -1):
                joined = "".join(output_lines[start:end]).strip()
                if not joined.endswith("}"):
                    continue
                try:
                    value = json.loads(joined)
                except (json.JSONDecodeError, TypeError):
                    continue
                if isinstance(value, dict) and value.get("schema") == _HERMES_RESULT_SCHEMA:
                    payload = value
                    break
            if payload:
                break
    if not payload:
        return "", {
            "models_used": [],
            "provider_errors": ["Hermes client printed no result envelope"],
            "warnings": [],
        }
    response = payload.get("response")
    tokens = payload.get("tokens")
    if not isinstance(tokens, dict):
        tokens = {}
    total_tokens = tokens.get("total")
    if not isinstance(total_tokens, int):
        total_tokens = sum(
            v for k, v in tokens.items()
            if k in ("input", "output") and isinstance(v, int)
        )
    model = payload.get("model")
    model_used = model.strip() if isinstance(model, str) and model.strip() else None
    models_used = [model_used] if model_used else []
    error = payload.get("error")
    warnings: List[str] = []
    if not model_used:
        warnings.append("Hermes CLI did not report an exact model identifier")
    return (response if isinstance(response, str) else ""), {
        "model_used": model_used,
        "models_used": models_used,
        "model_provider": payload.get("provider"),
        "model_reporting_status": (
            "reported_by_hermes_json" if model_used else "unavailable_from_hermes_json"
        ),
        "provider_usage": tokens,
        "tokens_used": total_tokens if isinstance(total_tokens, int) else 0,
        "duration_api_ms": payload.get("duration_ms"),
        "finish_reason": payload.get("status"),
        "provider_thread_id": payload.get("session_id"),
        "provider_errors": [error] if isinstance(error, str) and error else [],
        "warnings": warnings,
    }


def _extract_envelope_result(
    output_lines: List[str],
    *,
    schema: str,
    source: str,
    reporting: str,
    unavailable: str,
) -> tuple[str, Dict[str, Any]]:
    """Unwrap a one-shot client's JSON envelope (Muse, Grok, OpenCode)."""
    payload: Dict[str, Any] = {}
    for candidate in reversed(_codex_jsonl_payloads(output_lines)):
        if candidate.get("schema") == schema:
            payload = candidate
            break
    if not payload and output_lines:
        for start in range(len(output_lines) - 1, -1, -1):
            if not output_lines[start].lstrip().startswith("{"):
                continue
            for end in range(len(output_lines), start, -1):
                joined = "".join(output_lines[start:end]).strip()
                if not joined.endswith("}"):
                    continue
                try:
                    value = json.loads(joined)
                except (json.JSONDecodeError, TypeError):
                    continue
                if isinstance(value, dict) and value.get("schema") == schema:
                    payload = value
                    break
            if payload:
                break
    if not payload:
        return "", {
            "models_used": [],
            "provider_errors": [f"{source} client printed no result envelope"],
            "warnings": [],
        }
    response = payload.get("response")
    tokens = payload.get("tokens")
    if not isinstance(tokens, dict):
        tokens = {}
    total_tokens = tokens.get("total")
    if not isinstance(total_tokens, int):
        total_tokens = sum(
            v for k, v in tokens.items()
            if k in ("input", "output") and isinstance(v, int)
        )
    model = payload.get("model")
    model_used = model.strip() if isinstance(model, str) and model.strip() else None
    models_used = [model_used] if model_used else []
    error = payload.get("error")
    warnings: List[str] = []
    if not model_used:
        warnings.append(f"{source} did not report an exact model identifier")
    return (response if isinstance(response, str) else ""), {
        "model_used": model_used,
        "models_used": models_used,
        "model_provider": payload.get("provider"),
        "model_reporting_status": reporting if model_used else unavailable,
        "provider_usage": tokens,
        "tokens_used": total_tokens if isinstance(total_tokens, int) else 0,
        "duration_api_ms": payload.get("duration_ms"),
        "finish_reason": payload.get("status"),
        "provider_thread_id": payload.get("session_id"),
        "provider_errors": [error] if isinstance(error, str) and error else [],
        "warnings": warnings,
    }


def extract_cli_result(
    output_lines: List[str],
    *,
    family: str,
) -> tuple[str, Dict[str, Any]]:
    """Return answer text plus exact provider metadata when available."""
    raw = "\n".join(line.rstrip("\n") for line in output_lines)
    if family == "openai_codex":
        return _extract_codex_jsonl(output_lines)
    if family == "google_antigravity":
        return _extract_antigravity_result(output_lines)
    if family == "zhipu_hermes":
        return _extract_hermes_result(output_lines)
    if family == "meta_muse":
        return _extract_envelope_result(
            output_lines, schema=_MUSE_RESULT_SCHEMA, source="Muse CLI",
            reporting="reported_by_muse_json", unavailable="unavailable_from_muse_json",
        )
    if family == "xai_grok":
        return _extract_envelope_result(
            output_lines, schema=_GROK_RESULT_SCHEMA, source="Grok Build",
            reporting="reported_by_grok_json", unavailable="unavailable_from_grok_json",
        )
    if family == "deepseek_opencode":
        return _extract_envelope_result(
            output_lines, schema=_OPENCODE_RESULT_SCHEMA, source="OpenCode",
            reporting="reported_by_opencode_json", unavailable="unavailable_from_opencode_json",
        )
    if family != "anthropic_claude":
        return _extract_text(output_lines, family=family), {"warnings": []}

    payload = _parse_json_output(raw)
    if payload is None:
        return _extract_text(output_lines, family=family), {
            "model_used": None,
            "models_used": [],
            "model_reporting_status": "unavailable_from_unparseable_claude_output",
            "warnings": ["Claude CLI output was not a parseable JSON envelope"],
        }

    result = payload.get("result")
    text = result if isinstance(result, str) else ""
    model_usage = payload.get("modelUsage")
    if not isinstance(model_usage, dict):
        model_usage = {}
    models_used = sorted(str(model_id) for model_id in model_usage)
    warnings: List[str] = []
    if not models_used:
        warnings.append("Claude CLI did not report an exact model identifier")
    elif len(models_used) > 1:
        warnings.append(
            "Claude CLI reported multiple models; model_used is intentionally unset"
        )

    usage = payload.get("usage")
    if not isinstance(usage, dict):
        usage = {}
    token_fields = (
        "input_tokens",
        "output_tokens",
        "cache_creation_input_tokens",
        "cache_read_input_tokens",
    )
    token_values = [usage.get(field) for field in token_fields]
    tokens_used = sum(value for value in token_values if isinstance(value, int))

    return text, {
        "model_used": models_used[0] if len(models_used) == 1 else None,
        "models_used": models_used,
        "model_reporting_status": (
            "reported_by_claude_json"
            if models_used
            else "unavailable_from_claude_json"
        ),
        "provider_usage": usage,
        "provider_model_usage": model_usage,
        "tokens_used": tokens_used,
        "cost_usd": payload.get("total_cost_usd"),
        "finish_reason": payload.get("subtype"),
        "duration_api_ms": payload.get("duration_api_ms"),
        "provider_is_error": payload.get("is_error") is True,
        "warnings": warnings,
    }


# Backwards-compatible private spelling retained for tests/internal callers that
# predate the dialectic backend sharing this parser.
_extract_cli_result = extract_cli_result


# The orchestrator's ceiling on one await (agent_orchestrator http_router.ex,
# await_timeout/1). A call longer than this re-awaits; see invoke_host_adapter.
_AWAIT_WINDOW_S = 120

#: Seconds past the caller's timeout_s at which the orchestrator itself stops
#: the child (the spawn spec's max_runtime_ms). A caller that stopped waiting
#: can rely on the child being gone by timeout_s plus this.
ORCHESTRATOR_BACKSTOP_GRACE_S = 30
#: Ceiling on the spawn request (POST /v1/agents).
_SPAWN_REQUEST_TIMEOUT_S = 15.0
#: Seconds an await request may run past the window it asked the orchestrator
#: for, so an answer sent at the window's end is not cut off in transit.
_AWAIT_REQUEST_GRACE_S = 15.0


def _profile_request(
    host_id: str, prompt: str, *, timeout_s: int, model: Optional[str],
    project_dir: Optional[str] = None,
) -> Dict[str, Any]:
    """The closed launch-profile request: the profile's name and the variables
    it declares (scripts/ops/orchestrator-profiles.py host_profile). The
    profile fixes the client, the CLI, the environment and the runtime."""
    profile = _HOST_PROFILES[host_id]
    variables = {"HA_PROMPT": _terminal_answer_prompt(prompt)}
    if model:
        variables["HA_MODEL"] = model
    if project_dir:
        variables["HA_PROJECT_DIR"] = project_dir
    if profile in _PROFILES_WITH_TIMEOUT:
        variables["HA_TIMEOUT_S"] = str(
            min(_client_deadline_s(timeout_s), _PROFILE_TIMEOUT_MAX_S)
        )
    return {"profile": profile, "vars": variables}


def _raw_spawn_spec(
    host_id: str,
    shell_cmd: str,
    cli_path: str,
    prompt: str,
    *,
    timeout_s: int,
    sandbox: str,
    cd: Optional[str],
    model: Optional[str],
) -> Dict[str, Any]:
    """The raw POST /v1/agents spec: a shell command and its environment."""
    spec: Dict[str, Any] = {
        "cmd": "/bin/sh",
        "args": ["-c", shell_cmd],
        # Prompt via env (not argv) = injection-safe; orchestrator merges with inherited
        # env so the CLI keeps PATH/HOME and its subscription auth (~/.codex, ~/.claude).
        #
        # USER is passed explicitly because inheriting it cannot be relied on. A
        # service manager may hand the orchestrator a minimal environment — this
        # deployment's launchd job gets HOME, LANG, PATH, SSH_AUTH_SOCK and
        # nothing else — and a CLI whose credential lookup keys on the username
        # then finds nothing. `claude -p` fails that way, reporting the flatly
        # misleading "Not logged in · Please run /login" while HOME is correct and
        # the credentials are present; `codex exec` is unaffected because it
        # resolves ~/.codex/auth.json from HOME alone. Reproduce the failure with
        # `env -i HOME=$HOME PATH=/usr/bin:/bin <cli> ...` and watch adding USER
        # alone fix it. getpass falls back to a uid lookup, so this stays correct
        # when the variable is absent from our own environment too.
        "env": {
            "HA_CLI": cli_path,
            "HA_PROMPT": _terminal_answer_prompt(prompt),
            "HA_SANDBOX": sandbox,
            "HA_MODEL": model or "",
            "HA_CODEX_APP_SERVER": (
                "1"
                if host_id == "codex:host-adapter"
                and codex_app_server_instrumentation_enabled()
                else "0"
            ),
            "HA_CODEX_APP_SERVER_CLIENT": str(
                Path(__file__).with_name("codex_app_server_client.py")
            ),
            "HA_ANTIGRAVITY_CLIENT": str(
                Path(__file__).with_name("antigravity_cli_client.py")
            ),
            "HA_HERMES_CLIENT": str(
                Path(__file__).with_name("hermes_cli_client.py")
            ),
            "HA_MUSE_CLIENT": str(
                Path(__file__).with_name("muse_cli_client.py")
            ),
            "HA_GROK_CLIENT": str(
                Path(__file__).with_name("grok_cli_client.py")
            ),
            "HA_OPENCODE_CLIENT": str(
                Path(__file__).with_name("opencode_cli_client.py")
            ),
            # Ahead of invoke_host_adapter's await window, so a hung or over-budget agy/hermes
            # is reported by the client's own envelope rather than surfacing
            # as an await timeout on a child that is still running.
            "HA_TIMEOUT_S": str(_client_deadline_s(timeout_s)),
            "HA_PYTHON": sys.executable,
            "USER": _current_username(),
            # Neutralise console-API credentials so this stays a SUBSCRIPTION
            # lane by construction. The orchestrator merges this map over its
            # own inherited environment, and that environment is whatever the
            # shell that bootstrapped the launchd job happened to export --
            # `.zshrc` exports ANTHROPIC_API_KEY here, so the job inherited it
            # at bootstrap even though the plist never mentions it. That makes
            # the leak invisible to `launchctl print`, whose `environment`
            # block shows only plist-declared vars.
            #
            # The consequence was not a crash but a silent billing switch: the
            # CLI preferred the key, spent metered API credit instead of the
            # operator subscription, and once that balance ran out the lane
            # started returning HTTP 400 "Credit balance is too low" as a bare
            # exit 1. That reads exactly like the USER/"not logged in" bug this
            # env map already fixes, which is how it stayed hidden behind it.
            #
            # Empty string rather than a true unset: the orchestrator's
            # /v1/agents contract validates env as string => string, so `false`
            # (the Erlang "remove this variable" form) is rejected before it
            # reaches Port.open. Verified live -- blanking these two turns the
            # lane's exit 1 into exit 0 with a subscription-billed result.
            "ANTHROPIC_API_KEY": "",
            "ANTHROPIC_AUTH_TOKEN": "",
            "OPENAI_API_KEY": "",
            "META_API_KEY": "",
            "XAI_API_KEY": "",
            "CURSOR_API_KEY": "",
        },
        "lease": False,  # read-only advisor lane, no presence/lineage
        # Orchestrator backstop.
        "max_runtime_ms": int((timeout_s + ORCHESTRATOR_BACKSTOP_GRACE_S) * 1000),
    }
    if host_id == "codex:host-adapter":
        # The exec fallback's -c overrides; the app-server client computes the
        # same list itself from HA_CLI.
        for index, override in enumerate(codex_lane_config_overrides(cli_path), start=1):
            spec["env"][f"HA_CODEX_C{index}"] = override
    elif host_id == "hermes:host-adapter":
        provider = _configured_hermes_provider()
        if provider:
            spec["env"]["HA_DEFAULT_PROVIDER"] = provider
        default_model = _configured_hermes_model()
        if default_model:
            spec["env"]["HA_DEFAULT_MODEL"] = default_model
    elif host_id == "muse:host-adapter":
        default_model = _configured_muse_model()
        if default_model:
            spec["env"]["HA_DEFAULT_MODEL"] = default_model
    elif host_id == "grok:host-adapter":
        spec["env"]["HA_GROK_TRANSPORT"] = "sdk" if _grok_uses_sdk(cli_path) else "cli"
        default_model = _configured_grok_model()
        if default_model:
            spec["env"]["HA_DEFAULT_MODEL"] = default_model
    elif host_id == "opencode:host-adapter":
        default_model = _configured_opencode_model()
        if default_model:
            spec["env"]["HA_DEFAULT_MODEL"] = default_model
    if cd:
        spec["cd"] = cd
    return spec


_COARSE_FAMILY_ALIASES = frozenset({"opus", "sonnet", "haiku", "fable", "default"})
_DATED_MODEL_SUFFIX_RE = re.compile(r"^(?P<stem>.+)-\d{8}$")
_BRACKET_SUFFIX_RE = re.compile(r"\[[^\]]+\]$")


def _strip_model_context_bracket(token: str) -> str:
    """Strip optional CLI context-window suffixes such as ``[1m]``."""
    return _BRACKET_SUFFIX_RE.sub("", token.strip().lower())


def _compare_requested_and_served_model(requested: str, served: str) -> str:
    """Classify relationship between a requested model token and one served ID.

    Returns ``"exact"`` (including context-window bracket suffixes like ``[1m]``
    and a dated snapshot serving an undated stem or vice versa; two *different*
    explicit 8-digit snapshots remain ``"mismatch"``), ``"alias_resolved"``
    (when a coarse CLI alias such as ``"opus"``, ``"sonnet"``, ``"haiku"``, or
    ``"fable"`` resolved to a matching family model, without claiming exact
    version parity), or ``"mismatch"``.
    """
    req_low = _strip_model_context_bracket(requested)
    srv_low = _strip_model_context_bracket(served)
    if req_low == srv_low:
        return "exact"
    req_dated = _DATED_MODEL_SUFFIX_RE.match(req_low)
    srv_dated = _DATED_MODEL_SUFFIX_RE.match(srv_low)
    if bool(req_dated) != bool(srv_dated):
        req_stem = req_dated.group("stem") if req_dated else req_low
        srv_stem = srv_dated.group("stem") if srv_dated else srv_low
        if req_stem == srv_stem:
            return "exact"
    if req_low in _COARSE_FAMILY_ALIASES:
        if (
            req_low == "default"
            or f"-{req_low}-" in srv_low
            or srv_low.endswith(f"-{req_low}")
            or srv_low.startswith(f"{req_low}-")
        ):
            return "alias_resolved"
    return "mismatch"


def classify_model_substitution(
    *,
    model_requested: Optional[str],
    model_used: Optional[str] = None,
    models_used: Optional[List[str]] = None,
    model_reroutes: Optional[List[Any]] = None,
    model_selected: Optional[str] = None,
    model_effective: Optional[str] = None,
) -> tuple[str, Optional[str]]:
    """Classify whether the provider served a different model than requested.

    Returns ``(status, warning)`` where ``status`` is one of:
    - ``"observed_reroute"``: explicit provider reroute event(s) captured.
    - ``"observed_mismatch"``: provider-reported model(s) exclude requested/selected model.
    - ``"alias_resolved"``: coarse CLI alias (e.g. ``opus``) resolved to a family model.
    - ``"multi_model_with_requested"``: requested model ran alongside auxiliary model(s).
    - ``"multi_model_observed"``: multiple models ran when no single model was pinned.
    - ``"none_observed"``: single provider-reported model matched ``model_requested``.
    - ``"none_reported"``: single provider-reported model with no caller pin or reroute.
    - ``"unobservable"``: CLI did not report an exact served model identifier.

    Does not infer silent training-time capability restrictions, which produce
    no runtime substitution signal.
    """
    requested = (
        model_requested.strip()
        if isinstance(model_requested, str) and model_requested.strip()
        else None
    )
    selected = (
        model_selected.strip()
        if isinstance(model_selected, str) and model_selected.strip()
        else None
    )
    effective = (
        model_effective.strip()
        if isinstance(model_effective, str) and model_effective.strip()
        else None
    )
    raw_observed: List[str] = []
    if isinstance(models_used, list):
        raw_observed = [
            item.strip()
            for item in models_used
            if isinstance(item, str) and item.strip()
        ]
    if not raw_observed and isinstance(model_used, str) and model_used.strip():
        raw_observed = [model_used.strip()]
    observed = list(dict.fromkeys(raw_observed))

    if isinstance(model_reroutes, list) and len(model_reroutes) > 0:
        return (
            "observed_reroute",
            "Provider reported model reroute away from selected model",
        )
    if selected and effective and _compare_requested_and_served_model(selected, effective) == "mismatch":
        return (
            "observed_mismatch",
            f"Selected model '{selected}' differed from effective model '{effective}'",
        )
    if not observed:
        return "unobservable", None
    if requested is not None:
        relations = [
            _compare_requested_and_served_model(requested, item)
            for item in observed
        ]
        if len(observed) == 1:
            if relations[0] == "exact":
                return "none_observed", None
            if relations[0] == "alias_resolved":
                return "alias_resolved", None
            return (
                "observed_mismatch",
                f"Requested model '{requested}' differed from provider-reported model(s): {', '.join(observed)}",
            )
        if all(rel == "mismatch" for rel in relations):
            return (
                "observed_mismatch",
                f"Requested model '{requested}' differed from provider-reported model(s): {', '.join(observed)}",
            )
        # Auxiliary CLI model(s) (e.g. Haiku sub-routing alongside Opus) ran with requested model;
        # record the multi-model status without raising a substitution mismatch alarm.
        return "multi_model_with_requested", None
    if len(observed) > 1:
        return "multi_model_observed", None
    return "none_reported", None


def _terminal_result(
    host_id: str,
    family: str,
    output: Any,
    exit_status: Optional[int],
    *,
    provenance: Dict[str, Any],
    started: float,
    execution_id: Optional[str],
) -> Dict[str, Any]:
    """Judge a finished command's output, however it was run."""
    if isinstance(output, str):
        output = output.splitlines()
    provider_text, provider_metadata = extract_cli_result(output, family=family)
    text, terminal_answer, terminal_answer_error = _validate_terminal_answer(
        provider_text
    )
    provenance.update(provider_metadata)
    sub_status, sub_warning = classify_model_substitution(
        model_requested=provenance.get("model_requested"),
        model_used=provenance.get("model_used"),
        models_used=provenance.get("models_used"),
        model_reroutes=provenance.get("model_reroutes"),
        model_selected=provenance.get("model_selected"),
        model_effective=provenance.get("model_effective"),
    )
    provenance["model_substitution_status"] = sub_status
    if sub_warning:
        existing_warnings = list(provenance.get("warnings") or [])
        if sub_warning not in existing_warnings:
            provenance["warnings"] = [*existing_warnings, sub_warning]
    provenance["terminal_answer"] = terminal_answer
    provenance["latency_ms"] = int((time.monotonic() - started) * 1000)
    adapter_ok = exit_status == 0
    adapter_error = None
    if family == "anthropic_claude":
        if provider_metadata.get("provider_is_error"):
            adapter_ok = False
            # Carry the provider's own words (a usage limit and its reset
            # time, a logged-out CLI) so the failure can be classified.
            detail = provider_text.strip().replace("\n", " ")[:300]
            adapter_error = "Claude CLI reported an error result" + (
                f": {detail}" if detail else ""
            )
    elif family in ("openai_codex", "google_antigravity", "zhipu_hermes", "meta_muse", "xai_grok",
                    "deepseek_opencode"):
        provider_errors = provider_metadata.get("provider_errors")
        if isinstance(provider_errors, list) and provider_errors:
            adapter_ok = False
            source = {
                "openai_codex": "Codex app-server",
                "google_antigravity": "Antigravity CLI",
                "zhipu_hermes": "Hermes CLI",
                "meta_muse": "Muse CLI",
                "xai_grok": "Grok Build",
                "deepseek_opencode": "OpenCode",
            }[family]
            adapter_error = f"{source} reported: {provider_errors[-1]}"
    if adapter_ok and terminal_answer_error:
        adapter_ok = False
        adapter_error = terminal_answer_error
    if not adapter_ok and provenance.get("model_reporting_status") == "pinned_model_accepted":
        # Only a run that delivered a complete answer can be credited to its pin.
        provenance["model_reporting_status"] = "unavailable_from_antigravity_json"
    return {
        "ok": adapter_ok,
        "host_id": host_id,
        "dispatch_phase": "terminal",
        "status": terminal_answer["status"],
        "text": text,
        "raw": "\n".join(output),
        "exit_status": exit_status,
        "execution_id": execution_id,
        "agent_id": execution_id,
        "provenance": provenance,
        **({"error": adapter_error} if adapter_error else {}),
    }


async def _run_direct(
    host_id: str,
    family: str,
    spec: Dict[str, Any],
    *,
    timeout_s: int,
    deadline: Optional[float],
    provenance: Dict[str, Any],
) -> Dict[str, Any]:
    """Run the command in this server. Same result shape as the orchestrator route.

    The command is always over when this returns, so no result here is
    ``still_running`` and nothing is left to poll.
    """
    started = time.monotonic()
    budget_s = float(timeout_s)
    if deadline is not None:
        budget_s = min(budget_s, deadline - started)
    ended = await direct_runner.run(spec, timeout_s=budget_s)
    if not ended["started"]:
        return {
            "ok": False,
            "host_id": host_id,
            "dispatch_phase": "preflight",
            "error": (
                "call deadline reached before the CLI could be started"
                if ended["timed_out"] else f"could not start the CLI: {ended.get('error')}"
            ),
            "provenance": provenance,
        }
    if ended["timed_out"] or ended.get("error"):
        return {
            "ok": False,
            "host_id": host_id,
            "dispatch_phase": "terminal",
            "error": ended.get("error") or f"no answer within {budget_s:.0f}s; the CLI was stopped",
            "raw": "\n".join(ended["output"]),
            "exit_status": ended["exit_status"],
            "provenance": provenance,
        }
    return _terminal_result(
        host_id, family, ended["output"], ended["exit_status"],
        provenance=provenance, started=started, execution_id=None,
    )


async def invoke_host_adapter(
    host_id: str,
    prompt: str,
    *,
    timeout_s: int = 240,
    sandbox: str = "read-only",
    cd: Optional[str] = None,
    model: Optional[str] = None,
    deadline: Optional[float] = None,
    project_dir: Optional[str] = None,
) -> Dict[str, Any]:
    """Invoke a strong-heterogeneous model host via the orchestrator. Async, fail-safe.

    Returns a dict:
      {ok: bool, host_id, text, raw, exit_status, execution_id, agent_id, provenance, [error|status]}
    ``status="still_running"`` (with ``execution_id``) is returned on await-timeout so a
    caller can poll the orchestrator rather than block — strong models can exceed any
    single budget. Never raises.

    ``deadline`` is an optional ``time.monotonic()`` instant by which this call
    returns whatever the orchestrator has done. Each HTTP request is clipped
    to the time left before it, so a stalled spawn or await cannot push the
    reply past it; an await cut off there reports ``still_running`` with the
    execution id, like an orchestrator 504.
    """
    # ``dispatch_phase`` is a safety signal consumed by delegated inference.
    # Only ``preflight`` and an explicit HTTP ``spawn_rejected`` response prove
    # that no child can be running. Once the spawn POST begins, a lost response
    # is the classic distributed-systems lost-ack case: the orchestrator may
    # have accepted the child even when this client never receives its id.
    dispatch_phase = "preflight"
    if sandbox != "read-only":
        # Every host lane runs read-only; codex's permission profile implements
        # nothing else, so refuse rather than widen.
        return {
            "ok": False,
            "host_id": host_id,
            "dispatch_phase": dispatch_phase,
            "error": f"host adapters run read-only only, not sandbox={sandbox!r}",
        }
    if project_dir and (host_id not in PROJECT_READING_HOSTS or not project_reading_available()):
        return {
            "ok": False,
            "host_id": host_id,
            "dispatch_phase": dispatch_phase,
            "error": "reading a project needs the claude or codex host and its launch profile",
        }
    if host_id == "codex:host-adapter":
        conflict = codex_admin_config_conflict()
        if conflict:
            return {
                "ok": False,
                "host_id": host_id,
                "dispatch_phase": dispatch_phase,
                "error": (
                    f"{conflict} is administrator codex configuration that can override "
                    "the lane's permission profile; the codex lane refuses to run"
                ),
            }
    spec_def = _HOST_COMMANDS.get(host_id)
    if spec_def is None:
        return {
            "ok": False,
            "host_id": host_id,
            "dispatch_phase": dispatch_phase,
            "error": f"unknown host adapter '{host_id}'",
        }
    if not host_adapter_enabled():
        return {
            "ok": False,
            "host_id": host_id,
            "dispatch_phase": dispatch_phase,
            "error": "host adapter disabled (UNITARES_HOST_ADAPTER_ENABLED unset)",
        }
    if host_id in host_adapter_disabled_hosts():
        return {
            "ok": False,
            "host_id": host_id,
            "dispatch_phase": dispatch_phase,
            "error": f"{host_id} disabled by UNITARES_HOST_ADAPTER_DISABLED_HOSTS",
        }

    cli, shell_cmd, family = spec_def
    if host_id == "grok:host-adapter":
        cli_path = await asyncio.to_thread(
            resolve_host_cli, host_id, retry_timeout=True
        )
    else:
        cli_path = resolve_host_cli(host_id)
    if cli_path is None:
        override = _CLI_ENV_OVERRIDES[host_id]
        if host_id == "grok:host-adapter":
            pinned = _configured_cli_override(host_id)
            probed = (
                os.path.abspath(os.path.expanduser(pinned))
                if pinned
                else None
            )
            if pinned and not os.path.isabs(os.path.expanduser(pinned)):
                error = (
                    f"UNITARES_GROK_CLI must be an absolute path: {pinned}"
                )
            elif pinned and not _is_executable(os.path.abspath(os.path.expanduser(pinned))):
                error = (
                    f"UNITARES_GROK_CLI is not an executable file: {pinned}"
                )
            elif grok_sdk_probe_timed_out(probed):
                error = (
                    "Grok SDK probe timed out; retry the call"
                    if not pinned
                    else (
                        f"Grok SDK probe timed out for UNITARES_GROK_CLI ({pinned}); "
                        "retry the call"
                    )
                )
            elif pinned:
                error = (
                    f"cursor_sdk is not importable under -I by UNITARES_GROK_CLI ({pinned}); "
                    "point it at an interpreter that can import cursor_sdk"
                )
            elif orchestrator_profiles_enabled() and not direct_runner.runs_directly():
                error = (
                    "grok CLI not found and UNITARES_GROK_CLI must name the "
                    "interpreter that runs host.grok when launch profiles are enabled"
                )
            else:
                error = (
                    "grok CLI not found and cursor_sdk is not importable under -I by the "
                    "server Python; install grok or cursor-sdk, or set UNITARES_GROK_CLI"
                )
        else:
            error = f"CLI '{cli}' not found or not executable; set {override}"
        return {
            "ok": False,
            "host_id": host_id,
            "dispatch_phase": dispatch_phase,
            "error": error,
        }
    if host_id == "codex:host-adapter":
        # A cold probe runs codex subprocesses with their own 20s timeouts, so
        # it is clipped to the call's deadline like every later step. The
        # thread cannot be cancelled; it finishes in the background and
        # caches its verdict for the next call.
        probe = asyncio.to_thread(codex_confinement_verified, cli_path)
        try:
            if deadline is None:
                confined = await probe
            else:
                confined = await asyncio.wait_for(
                    probe, timeout=max(0.0, deadline - time.monotonic())
                )
        except asyncio.TimeoutError:
            return {
                "ok": False,
                "host_id": host_id,
                "dispatch_phase": dispatch_phase,
                "error": "call deadline reached during the codex sandbox probe",
            }
    if host_id == "codex:host-adapter" and not confined:
        return {
            "ok": False,
            "host_id": host_id,
            "dispatch_phase": dispatch_phase,
            "error": (
                "this codex does not enforce the lane's permission profile "
                "(codex sandbox probe); the codex lane refuses to run"
            ),
        }
    if direct_runner.runs_directly():
        provenance = {
            "transport": "host_adapter",
            "host_id": host_id,
            "model_family": family,
            "cost_class": "subscription_backed",
            "via": direct_runner.ROUTE,
            "launch_profile": None,
            "model_requested": model,
            "model_selection_source": "caller" if model else "cli_default",
        }
        try:
            spec = _raw_spawn_spec(
                host_id, shell_cmd, cli_path, prompt,
                timeout_s=timeout_s, sandbox=sandbox, cd=cd, model=model,
            )
        except Exception as exc:  # noqa: BLE001 - "never raises"; nothing was started
            return {"ok": False, "host_id": host_id, "dispatch_phase": "preflight",
                    "error": f"could not prepare the CLI: {type(exc).__name__}", "provenance": provenance}
        try:
            return await _run_direct(
                host_id, family, spec, timeout_s=timeout_s, deadline=deadline, provenance=provenance,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the runner has stopped the command by now
            return {"ok": False, "host_id": host_id, "dispatch_phase": "terminal",
                    "error": f"the CLI run failed: {type(exc).__name__}", "provenance": provenance}

    bearer = os.environ.get("AGENT_ORCHESTRATOR_BEARER_TOKEN")
    if not bearer:
        return {
            "ok": False,
            "host_id": host_id,
            "dispatch_phase": dispatch_phase,
            "error": "AGENT_ORCHESTRATOR_BEARER_TOKEN unset",
        }

    profiles = orchestrator_profiles_enabled()
    if profiles and cd:
        return {
            "ok": False,
            "host_id": host_id,
            "dispatch_phase": dispatch_phase,
            "error": "a launch profile fixes its working directory; cd is not accepted",
        }
    if profiles:
        spec = _profile_request(
            host_id, prompt, timeout_s=timeout_s, model=model, project_dir=project_dir,
        )
    else:
        spec = _raw_spawn_spec(
            host_id, shell_cmd, cli_path, prompt,
            timeout_s=timeout_s, sandbox=sandbox, cd=cd, model=model,
        )

    base = _orchestrator_url()
    headers = {"Authorization": f"Bearer {bearer}"}
    provenance = {
        "transport": "host_adapter",
        "host_id": host_id,
        "model_family": family,
        "cost_class": "subscription_backed",
        "via": "agent_orchestrator",
        "launch_profile": spec.get("profile"),
        "model_requested": model,
        "model_selection_source": "caller" if model else "cli_default",
    }
    execution_id: Optional[str] = None
    try:
        import httpx

        started = time.monotonic()

        def _bounded(budget_s: float) -> float:
            """``budget_s`` clipped to the time left before ``deadline``."""
            if deadline is None:
                return budget_s
            return max(0.0, min(budget_s, deadline - time.monotonic()))

        if deadline is not None and deadline - time.monotonic() <= 0:
            # Nothing has been sent, so no child can exist.
            return {
                "ok": False,
                "host_id": host_id,
                "dispatch_phase": dispatch_phase,
                "error": "call deadline reached before the spawn request",
                "provenance": provenance,
            }
        dispatch_phase = "spawn_request_started"
        spawn_budget_s = _bounded(_SPAWN_REQUEST_TIMEOUT_S)
        async with httpx.AsyncClient(timeout=spawn_budget_s) as client:
            # wait_for as well as the client timeout: httpx times each phase
            # (connect, each read) separately, not the request as a whole.
            sp = await asyncio.wait_for(
                client.post(f"{base}/v1/agents", json=spec, headers=headers),
                timeout=spawn_budget_s,
            )
        if sp.status_code not in (200, 201, 202):
            return {
                "ok": False,
                "host_id": host_id,
                "dispatch_phase": "spawn_rejected",
                "error": f"spawn {sp.status_code}: {sp.text[:200]}",
                "provenance": provenance,
            }
        dispatch_phase = "spawn_acknowledged"
        spawn_payload = sp.json() or {}
        execution_id = spawn_payload.get("execution_id") or spawn_payload.get("agent_id")
        if not execution_id:
            return {
                "ok": False,
                "host_id": host_id,
                "dispatch_phase": dispatch_phase,
                "error": "spawn returned no execution_id or legacy agent_id",
                "provenance": provenance,
            }

        dispatch_phase = "spawned"
        # The orchestrator clamps one await to _AWAIT_WINDOW_S (it holds a
        # connection open for the duration), so a single await ended every
        # call longer than that as still_running, whatever timeout_s said.
        # Re-await in windows until this call's own deadline. The window count
        # is bounded too, so an orchestrator that answers 504 at once cannot
        # make this spin.
        await_deadline = started + timeout_s
        windows_left = max(1, math.ceil(timeout_s / _AWAIT_WINDOW_S))
        await_cut_off = False
        async with httpx.AsyncClient() as client:
            while True:
                window_s = min(
                    max(await_deadline - time.monotonic(), 1.0), _AWAIT_WINDOW_S
                )
                # Per window, so a short call to an orchestrator that never
                # answers still gives up shortly after its window, and never
                # past the caller's overall deadline.
                request_budget_s = _bounded(window_s + _AWAIT_REQUEST_GRACE_S)
                try:
                    aw = await asyncio.wait_for(
                        client.post(
                            f"{base}/v1/executions/{execution_id}/await",
                            json={"timeout_ms": int(window_s * 1000)},
                            headers=headers,
                            timeout=request_budget_s,
                        ),
                        timeout=request_budget_s,
                    )
                except (TimeoutError, httpx.TimeoutException):
                    # The child was accepted and has not reported back: the
                    # same state as a 504, reported the same way, id included.
                    await_cut_off = True
                    break
                windows_left -= 1
                if (
                    aw.status_code != 504
                    or windows_left <= 0
                    or time.monotonic() >= await_deadline
                ):
                    break
        if await_cut_off or aw.status_code == 504:
            return {
                "ok": False,
                "host_id": host_id,
                "dispatch_phase": "await_timeout",
                "status": "still_running",
                "execution_id": execution_id,
                "agent_id": execution_id,
                "hint": f"poll {base}/v1/executions/{execution_id}/await",
                "provenance": provenance,
            }
        if aw.status_code != 200:
            return {
                "ok": False,
                "host_id": host_id,
                "dispatch_phase": "await_failed",
                "error": f"await {aw.status_code}: {aw.text[:200]}",
                "execution_id": execution_id,
                "agent_id": execution_id,
                "provenance": provenance,
            }

        result = (aw.json() or {}).get("result") or {}
        return _terminal_result(
            host_id, family, result.get("output") or [], result.get("exit_status"),
            provenance=provenance, started=started, execution_id=execution_id,
        )
    except Exception as exc:  # noqa: BLE001 — any failure degrades to a structured error
        logger.warning("[host_adapter] %s invocation failed: %r", host_id, exc)
        return {
            "ok": False,
            "host_id": host_id,
            "dispatch_phase": dispatch_phase,
            "error": f"orchestrator dispatch failed: {exc!r}",
            "provenance": provenance,
            **(
                {"execution_id": execution_id, "agent_id": execution_id}
                if execution_id
                else {}
            ),
        }
