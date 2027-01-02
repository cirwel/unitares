#!/usr/bin/env python3
"""Write the agent orchestrator's launch profiles file.

Design: ``docs/proposals/active/inference-hosts-config-v0.md`` §2.5 and step
4b. The orchestrator (``elixir/agent_orchestrator/lib/agent_orchestrator/profiles.ex``)
reads ``AGENT_ORCHESTRATOR_PROFILES_FILE``; this script writes it, and the
orchestrator's ``scripts/start.sh`` runs it before boot when that variable is
set together with ``AGENT_ORCHESTRATOR_PROFILES_GENERATE=1``. The generator
owns the whole file, so that switch is how an operator hands it over. The
orchestrator re-reads the file when its digest changes, so running this again
needs no restart.

It reads files only, never its own process environment, because start.sh has
sourced the secrets file into that environment and a profile must not pick a
value up by accident:

* the repository root (``--repo-root``, default: the checkout holding this
  script), which should be the deployment tree, never a worktree agents edit;
* the interpreter the clients run under (``--python``, default: this one);
* the server's environment files (``--env-file``, repeatable, later files
  win), for the CLI overrides (``UNITARES_CLAUDE_CLI``, ``UNITARES_CODEX_CLI``,
  ``UNITARES_ANTIGRAVITY_CLI``) and ``UNITARES_CODEX_APP_SERVER_INSTRUMENTATION``;
* the CLI on disk. Each CLI is pinned by the path of its symlink, never its
  target: ``claude``'s auto-update replaces the target.

Profiles written, one per host adapter lane, each omitted with a note on
standard error when its CLI is not found:

* ``host.claude``: ``claude_cli_client.py``.
* ``host.codex``: ``codex_app_server_client.py``, which falls back to
  ``codex exec`` itself (``HA_CODEX_EXEC_FALLBACK``) where the raw adapter
  used a shell template, and runs its own administrator-configuration and
  sandbox-probe checks before either.
* ``host.antigravity``: ``antigravity_cli_client.py``.
* ``host.hermes``: ``hermes_cli_client.py``.
* ``host.muse``: ``muse_cli_client.py``.
* ``host.grok``: ``grok_cli_client.py``.
* ``host.opencode``: ``opencode_cli_client.py``.
* ``dialectic.reviewer``: the orchestrated dialectic reviewer
  (``python -s -m agents.dialectic_reviewer``). It takes only the session id
  and reads its thesis and evidence from the session
  (``DIALECTIC_REVIEWER_FROM_SESSION``), and runs with the server's reviewer
  settings fixed (``src/dialectic_reviewer_config.reviewer_profile_env``):
  its host list as the server resolves it, the inference hosts file
  included, so regenerate after editing that file; the CLIs found here; and
  its lifetime cap sized from those settings.
* ``council.claude``, ``council.codex``, ``council.agy``: read-only council
  advisor lanes (``council_lane_client.py``). The claude and codex lanes read
  a caller-named directory, accepted only at or under a ``--council-root``
  (repeatable; the orchestrator's ``AGENT_ORCHESTRATOR_PROFILES_COUNCIL_ROOTS``
  in start.sh), and are omitted without one. A root may not be ``/``, the
  home directory or one of its parents. The agy lane reads no directory.

* ``build.claude``: a write-capable build lane (``build_lane_client.py``).
  It runs Claude Code unattended in a caller-named directory, accepted only
  at or under a ``--build-root`` (repeatable; the orchestrator's
  ``AGENT_ORCHESTRATOR_PROFILES_BUILD_ROOTS``), with a brief the operator
  fixes (``--build-brief``, read when the build starts) and, optionally,
  directories the file tools may also read (``--build-read-root``) and an
  MCP configuration file (``--build-mcp-config``). The caller fills the
  directory and, optionally, the model. It takes lineage from the caller
  (``lineage: caller``), runs one build at a time for up to two hours, and
  is omitted without a root or a brief. A root or brief that is named but
  missing is an error, never a silent omission: the doctor's replay would
  otherwise read a lane's absence as current.

* ``adopt.codex``: the PR adoption lane
  (``adopt_lane_client.py``), which finishes another agent's stuck pull
  request in a run directory a broker outside this repository built. The
  caller fills three variables and no free text: the run directory, accepted
  only as a directory directly under ``--adopt-state-dir``'s ``runs``
  (``AGENT_ORCHESTRATOR_PROFILES_ADOPT_STATE_DIR``); the base ref; and the
  blocker. Everything else is at fixed names inside the run directory. The
  brief is this checkout's
  ``docs/operations/adopt-lane-brief.md``. The profile admits one run at a
  time and four an hour, for up to thirty minutes. There is no agy lane: agy
  needs the login keychain and network access, which put the operator's
  GitHub credential in reach of a run. The lane is omitted without the
  setting.

A lane whose agent may change files in a working directory (build, adopt)
carries ``"write_capable": true`` in its profile, set where the profile is
defined below. The orchestrator reads that field, never the profile's name:
with ``AGENT_ORCHESTRATOR_WRITE_BEARER_TOKEN`` set it starts such a profile
only for a request presenting that token. A profile without the field is not
write-capable.

The host, council, build and adopt lanes are subscription lanes: none binds a secret, and no API key
is inherited. The reviewer binds, by name only, the MCP bearer when the
server has one and the external reviewer host's key variable when one is
configured; the orchestrator resolves them from its own environment.

Each write also records its inputs beside the file, in ``<file>.inputs.json``
(``INPUTS_SCHEMA``). ``--replay <file>.inputs.json`` runs again with exactly
those inputs; with ``--check`` it reports, without writing, whether the
profiles file still matches a fresh generation. That is the doctor's
``orchestrator_profiles`` check: the file names no inputs of its own (the
orchestrator accepts only ``schema`` and ``profiles``), and recovering them
from the profiles would let a stale file vouch for itself.

The server's settings come from ``--env-file`` and ``--launchd-plist`` (the
server's LaunchAgent, whose ``EnvironmentVariables`` it reads). Only the
names this script uses are taken from either, and a credential only as
present or absent: a secrets file named by mistake contributes nothing else.

The output is deterministic (sorted keys), written atomically with mode 0600
into a directory this user owns and nobody else can write, and left untouched
when unchanged. ``--check`` exits 1 when the file on disk differs from a fresh
generation, without writing.
"""

from __future__ import annotations

import argparse
import json
import os
import pwd
import re
import stat
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

SCHEMA = "unitares.orchestrator_profiles.v1"
INPUTS_SCHEMA = "unitares.orchestrator_profiles_inputs.v1"
INPUTS_SUFFIX = ".inputs.json"

#: The proposal's model pattern; the orchestrator anchors it.
MODEL_PATTERN = r"[A-Za-z0-9][A-Za-z0-9._:/\[\]-]{0,127}"

#: The prompt travels to the client in its environment. Linux caps one
#: environment string at MAX_ARG_STRLEN, 131072 bytes including the name,
#: the "=" and the terminator, so a larger prompt would pass the profile and
#: then fail process creation with E2BIG. Under the orchestrator's own
#: per-variable ceiling (profiles.ex @max_var_bytes, 262144).
PROMPT_MAX_BYTES = 131_072 - len("HA_PROMPT=") - 1

#: delegate_inference accepts timeout_s up to 420, and the host adapter adds
#: a 30 s backstop (host_adapter.ORCHESTRATOR_BACKSTOP_GRACE_S).
HOST_MAX_RUNTIME_MS = 450_000

#: agy takes the prompt as one argument, which its client caps at 120000
#: bytes after adding a 38-byte guard line and a 145-byte text-only note
#: (antigravity_cli_client.PROMPT_BYTES_LIMIT, guard_prompt, TEXT_ONLY).
AGY_PROMPT_MAX_BYTES = 120_000 - 38 - 145

CLAUDE_CLIENT = "src/mcp_handlers/support/claude_cli_client.py"
CODEX_CLIENT = "src/mcp_handlers/support/codex_app_server_client.py"
AGY_CLIENT = "src/mcp_handlers/support/antigravity_cli_client.py"
HERMES_CLIENT = "src/mcp_handlers/support/hermes_cli_client.py"
MUSE_CLIENT = "src/mcp_handlers/support/muse_cli_client.py"
GROK_CLIENT = "src/mcp_handlers/support/grok_cli_client.py"
OPENCODE_CLIENT = "src/mcp_handlers/support/opencode_cli_client.py"
COUNCIL_CLIENT = "src/mcp_handlers/support/council_lane_client.py"
BUILD_CLIENT = "src/mcp_handlers/support/build_lane_client.py"
ADOPT_CLIENT = "src/mcp_handlers/support/adopt_lane_client.py"
#: The adoption lane's fixed brief, read from the deployment tree.
ADOPT_BRIEF = "docs/operations/adopt-lane-brief.md"
CLIENTS = (CLAUDE_CLIENT, CODEX_CLIENT, AGY_CLIENT, HERMES_CLIENT, MUSE_CLIENT, GROK_CLIENT, OPENCODE_CLIENT, COUNCIL_CLIENT, BUILD_CLIENT, ADOPT_CLIENT)

#: An adoption runs for up to thirty minutes; the client stops the CLI at its
#: own deadline (adopt_lane_client.DEADLINE_S, 1700 s) so its result file is
#: written before the orchestrator's kill.
ADOPT_MAX_RUNTIME_MS = 1_800_000
#: The adoption lane's variables, as the client checks them again
#: (adopt_lane_client; a test holds the two equal): the run directory's name
#: under the state directory's runs/, and the base ref.
ADOPT_RUN_NAME_PATTERN = r"[A-Za-z0-9._-]+"
ADOPT_BASE_REF_PATTERN = r"origin/[A-Za-z0-9._/-]+"
ADOPT_BLOCKERS = ("conflict", "behind", "failing_check")
#: Backend -> (host id in CLIS, extra inherited variables). codex only: see
#: docs/operations/agent-orchestrator-adopt-lane.md for why there is no agy.
ADOPT_BACKENDS = {"codex": ("codex", ("CODEX_HOME",))}

#: A build runs for up to two hours; the client stops the CLI at its own
#: deadline (build_lane_client.DEADLINE_S, 7000 s) so its result file is
#: written before the orchestrator's kill.
BUILD_MAX_RUNTIME_MS = 7_200_000
#: An absolute path with no line breaks; the client resolves it and checks
#: it against the roots.
BUILD_DIR_PATTERN = "/[^\\n\\r]{0,4095}"

#: A council lane's prompt also travels in the environment.
COUNCIL_PROMPT_MAX_BYTES = 131_072 - len("COUNCIL_PROMPT=") - 1
#: agy's one argument (council_lane_client.AGY_ARG_LIMIT) holds the prompt
#: behind a 38-byte guard line and before a 194-byte text-only note.
COUNCIL_AGY_PROMPT_MAX_BYTES = 120_000 - 38 - 194
#: A council lane's own deadline is the caller's (dispatch_beam's default is
#: 600 s, and it stops a lane that overruns); this is the backstop, with room
#: for the caller's own reap.
COUNCIL_MAX_RUNTIME_MS = 630_000
#: An absolute path with no line breaks; the client resolves it and checks
#: it against the roots.
COUNCIL_DIR_PATTERN = "/[^\\n\\r]{0,4095}"

REVIEWER_MODULE = "agents/dialectic_reviewer/reviewer.py"
REVIEWER_SDK = "agents/sdk/src"
#: What the reviewer's host CLIs may see, as the reviewer allowlists it
#: (agents/dialectic_reviewer/host_backends._CLI_ENV_ALLOWLIST, which a test
#: holds this equal to): the home and login locations, locale, proxies and CA
#: bundles. USER is not inherited but fixed, since a service manager may not
#: pass it.
REVIEWER_INHERIT = (
    "PATH", "HOME", "LOGNAME", "SHELL", "TMPDIR", "TERM",
    "LANG", "LC_ALL", "LC_CTYPE", "XDG_RUNTIME_DIR",
    "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "https_proxy", "http_proxy", "no_proxy",
    "SSL_CERT_FILE", "SSL_CERT_DIR",
    "CODEX_HOME", "CLAUDE_CONFIG_DIR", "NODE_EXTRA_CA_CERTS",
)

#: Dialectic session ids are 16 hex characters (DialecticSession); the
#: pattern leaves room without admitting anything but an id, and never a
#: leading "-".
SESSION_ID_PATTERN = "[A-Za-z0-9][A-Za-z0-9_-]{0,63}"

#: host id -> (CLI name, its override in the server's environment file).
CLIS = {
    "claude": ("claude", "UNITARES_CLAUDE_CLI"),
    "codex": ("codex", "UNITARES_CODEX_CLI"),
    "antigravity": ("agy", "UNITARES_ANTIGRAVITY_CLI"),
    "hermes": ("hermes", "UNITARES_HERMES_CLI"),
    "muse": ("muse", "UNITARES_MUSE_CLI"),
    "opencode": ("opencode", "UNITARES_OPENCODE_CLI"),
}
#: Hosts the dialectic reviewer understands (its profile carries only these CLIs).
REVIEWER_CLI_HOSTS = ("claude", "codex", "antigravity")


def read_env_files(paths: list[str]) -> dict[str, str]:
    """``KEY=VALUE`` lines (``export`` and matching quotes allowed)."""
    values: dict[str, str] = {}
    for path in paths:
        try:
            text = Path(path).read_text(encoding="utf-8")
        except OSError as exc:
            raise SystemExit(f"cannot read env file {path}: {exc.strerror}") from None
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[len("export "):].lstrip()
            key, sep, value = line.partition("=")
            if not sep:
                continue
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]
            values[key.strip()] = value
    return values


def read_plist_env(path: str) -> dict[str, str]:
    """A LaunchAgent's ``EnvironmentVariables``."""
    import plistlib

    try:
        with open(path, "rb") as handle:
            document = plistlib.load(handle)
    except (OSError, plistlib.InvalidFileException, ValueError) as exc:
        raise SystemExit(f"cannot read launchd plist {path}: {type(exc).__name__}") from None
    env = document.get("EnvironmentVariables") if isinstance(document, dict) else None
    return {str(k): str(v) for k, v in env.items()} if isinstance(env, dict) else {}


def server_settings(sources: list[dict[str, str]], names: tuple[str, ...],
                    presence_only: tuple[str, ...]) -> dict[str, str]:
    """The settings this script uses, later sources winning. A name in
    ``presence_only`` keeps only whether it is set ("1"), never its value;
    every other name is dropped."""
    settings: dict[str, str] = {}
    for source in sources:
        for name in names:
            if name in source:
                settings[name] = source[name]
        for name in presence_only:
            if name in source:
                settings[name] = "1" if source[name] else ""
    return settings


def _executable(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def _python_imports_cursor_sdk(python: str) -> bool:
    """Whether this interpreter can import the optional Grok Build SDK."""
    if not _executable(Path(python)):
        return False
    try:
        import subprocess
        completed = subprocess.run(
            [python, "-I", "-c", "import cursor_sdk"],
            check=False, capture_output=True, timeout=4,
        )
        return completed.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _is_python_executable(path: str) -> bool:
    """Whether ``path`` names a Python interpreter rather than a standalone CLI."""
    base = os.path.basename(path).lower()
    if base in ("python", "pypy"):
        return True
    for prefix in ("python", "pypy"):
        if base.startswith(prefix) and len(base) > len(prefix) and base[len(prefix)] in "0123456789.-_":
            return True
    return False


def find_cli(name: str, override: str, home: str, *, hermes_home: str = "") -> str | None:
    """The CLI's own path (a symlink stays a symlink), or None."""
    if override:
        candidate = Path(os.path.expanduser(override))
        if not candidate.is_absolute():
            raise SystemExit(f"the {name} CLI override must be an absolute path: {override}")
        return os.path.abspath(candidate) if _executable(candidate) else None
    search_dirs: list[Path] = []
    if name == "hermes":
        if hermes_home:
            hh = Path(os.path.expanduser(hermes_home))
            if hh.is_absolute():
                search_dirs.append(hh / "hermes-agent" / ".hermes" / "bin")
        search_dirs.append(Path(home) / ".hermes" / "hermes-agent" / ".hermes" / "bin")
    elif name == "grok":
        search_dirs.append(Path(home) / ".grok" / "bin")
    search_dirs.extend((Path(home) / ".local" / "bin", Path("/opt/homebrew/bin"),
                        Path("/usr/local/bin"), Path("/usr/bin")))
    for directory in search_dirs:
        candidate = directory / name
        if _executable(candidate):
            return os.path.abspath(candidate)
    return None


def host_profile(*, repo_root: str, python: str, client: str, cli: str, user: str,
                 inherit: list[str], fixed: dict[str, str], prompt_max: int,
                 timeout_var: bool, projects: Sequence[str] = ()) -> dict[str, Any]:
    """A host adapter lane: the caller chooses the prompt and the model, and,
    where the hosts file lists ``projects``, which of those to read.

    ``USER`` is fixed because a subscription CLI finds its keychain login by
    username, and a service manager may not pass it."""
    variables: dict[str, Any] = {
        "HA_PROMPT": {"max_bytes": prompt_max, "required": True},
        "HA_MODEL": {"max_bytes": 128, "pattern": MODEL_PATTERN},
    }
    if projects:
        fixed = {**fixed, "HA_PROJECTS": os.pathsep.join(projects)}
        variables["HA_PROJECT_DIR"] = {"max_bytes": 4096, "pattern": COUNCIL_DIR_PATTERN}
    if timeout_var:
        variables["HA_TIMEOUT_S"] = {"max_bytes": 3, "pattern": "[1-9][0-9]{0,2}"}
    return {
        "cmd": python,
        "args": ["-I", os.path.join(repo_root, client)],
        "env": {"inherit": inherit, "set": {"HA_CLI": cli, "USER": user, **fixed}},
        "vars": variables,
        "lineage": "none",
        "lease": False,
        "max_runtime_ms": HOST_MAX_RUNTIME_MS,
        "max_output_lines": 1000,
        "max_concurrent": 3,
        "max_per_hour": 60,
    }


def claude_profile(*, repo_root: str, python: str, cli: str, user: str,
                   projects: Sequence[str] = ()) -> dict[str, Any]:
    return host_profile(repo_root=repo_root, python=python, client=CLAUDE_CLIENT, cli=cli,
                        user=user, inherit=["HOME", "PATH", "LANG", "TMPDIR"], fixed={},
                        prompt_max=PROMPT_MAX_BYTES, timeout_var=True, projects=projects)


def codex_profile(*, repo_root: str, python: str, cli: str, user: str,
                  app_server: bool, projects: Sequence[str] = ()) -> dict[str, Any]:
    # CODEX_HOME, where set, is where the subscription login lives. No
    # deadline variable: the orchestrator's max_runtime_ms is the backstop,
    # as on the raw path.
    return host_profile(
        repo_root=repo_root, python=python, client=CODEX_CLIENT, cli=cli, user=user,
        inherit=["HOME", "PATH", "LANG", "TMPDIR", "CODEX_HOME"],
        fixed={"HA_SANDBOX": "read-only", "HA_CODEX_EXEC_FALLBACK": "1",
               "HA_CODEX_APP_SERVER": "1" if app_server else "0"},
        prompt_max=PROMPT_MAX_BYTES, timeout_var=False, projects=projects)


def antigravity_profile(*, repo_root: str, python: str, cli: str, user: str) -> dict[str, Any]:
    # XDG_RUNTIME_DIR is where a Linux session bus, and so a keyring login,
    # is found; the client gives agy an isolated HOME of its own.
    return host_profile(
        repo_root=repo_root, python=python, client=AGY_CLIENT, cli=cli, user=user,
        inherit=["HOME", "PATH", "LANG", "TMPDIR", "XDG_RUNTIME_DIR"], fixed={},
        prompt_max=AGY_PROMPT_MAX_BYTES, timeout_var=True)


def muse_profile(*, repo_root: str, python: str, cli: str, user: str,
                 default_model: str | None = None) -> dict[str, Any]:
    # Muse reads its Meta login from the macOS keychain / ~/.config/muse.
    # Optional operator default travels as HA_DEFAULT_MODEL.
    fixed: dict[str, str] = {}
    if default_model:
        fixed["HA_DEFAULT_MODEL"] = default_model
    return host_profile(
        repo_root=repo_root, python=python, client=MUSE_CLIENT, cli=cli, user=user,
        inherit=["HOME", "PATH", "LANG", "TMPDIR", "XDG_RUNTIME_DIR"],
        fixed=fixed, prompt_max=PROMPT_MAX_BYTES, timeout_var=True)


def opencode_profile(*, repo_root: str, python: str, cli: str, user: str,
                     default_model: str | None = None) -> dict[str, Any]:
    # OpenCode reads its login from HOME / XDG data. The client isolates
    # XDG_CONFIG_HOME itself. Optional operator default travels as HA_DEFAULT_MODEL.
    fixed: dict[str, str] = {}
    if default_model:
        fixed["HA_DEFAULT_MODEL"] = default_model
    return host_profile(
        repo_root=repo_root, python=python, client=OPENCODE_CLIENT, cli=cli, user=user,
        inherit=["HOME", "PATH", "LANG", "TMPDIR", "XDG_RUNTIME_DIR",
                 "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME"],
        fixed=fixed, prompt_max=PROMPT_MAX_BYTES, timeout_var=True)


def grok_profile(*, repo_root: str, python: str, cli: str, user: str,
                 default_model: str | None = None,
                 use_sdk: bool | None = None) -> dict[str, Any]:
    # Grok consult runs the standalone `grok` CLI via the shared Python client
    # (preferred), or falls back to cursor_sdk when `cli` is a Python
    # interpreter or SDK wrapper (which may differ from the shared profile Python).
    # CURSOR_API_KEY / XAI_API_KEY are not inherited.
    sdk_mode = _is_python_executable(cli) if use_sdk is None else use_sdk
    fixed: dict[str, str] = {"HA_GROK_TRANSPORT": "sdk" if sdk_mode else "cli"}
    if default_model:
        fixed["HA_DEFAULT_MODEL"] = default_model
    runner_python = cli if sdk_mode else python
    return host_profile(
        repo_root=repo_root, python=runner_python, client=GROK_CLIENT, cli=cli, user=user,
        inherit=["HOME", "PATH", "LANG", "TMPDIR", "XDG_RUNTIME_DIR"],
        fixed=fixed, prompt_max=PROMPT_MAX_BYTES, timeout_var=True)


def hermes_profile(*, repo_root: str, python: str, cli: str, user: str,
                   provider: str | None = None, default_model: str | None = None,
                   hermes_home: str | None = None) -> dict[str, Any]:
    # Hermes reads its OAuth credentials from $HERMES_HOME/auth.json (default
    # ~/.hermes) and runs with --safe-mode --max-turns 1 --toolsets "" --source tool.
    # Optional operator defaults travel as HA_DEFAULT_* so they never collide
    # with the caller-supplied HA_MODEL variable. When HERMES_HOME is configured
    # in the server's env/plist, fix it in env.set (not env.inherit) so the
    # runtime profile uses the same Hermes home that CLI discovery selected.
    fixed: dict[str, str] = {}
    inherit = ["HOME", "PATH", "LANG", "TMPDIR", "XDG_RUNTIME_DIR"]
    if provider:
        fixed["HA_DEFAULT_PROVIDER"] = provider
    if default_model:
        fixed["HA_DEFAULT_MODEL"] = default_model
    if hermes_home:
        fixed["HERMES_HOME"] = hermes_home
    else:
        inherit.insert(4, "HERMES_HOME")
    return host_profile(
        repo_root=repo_root, python=python, client=HERMES_CLIENT, cli=cli, user=user,
        inherit=inherit,
        fixed=fixed, prompt_max=PROMPT_MAX_BYTES, timeout_var=True)


def reviewer_profile(*, repo_root: str, python: str, user: str, fixed: dict[str, str],
                     secrets: dict[str, str], max_runtime_ms: int,
                     clis: dict[str, str]) -> dict[str, Any]:
    """The dialectic reviewer: a session id in, everything else fixed.

    ``fixed`` and ``secrets`` come from reviewer_profile_env; ``clis`` pins the
    CLI each host backend runs, by its override variable."""
    env_set = {
        **fixed,
        **clis,
        "DIALECTIC_REVIEWER_FROM_SESSION": "1",
        "PYTHONPATH": os.pathsep.join([repo_root, os.path.join(repo_root, REVIEWER_SDK)]),
        "USER": user,
    }
    profile: dict[str, Any] = {
        # -s: no user site-packages (.pth files). Not -I: the reviewer imports
        # this checkout and its SDK through PYTHONPATH, which the profile fixes.
        "cmd": python,
        "args": ["-s", "-m", "agents.dialectic_reviewer"],
        "cd": repo_root,
        "env": {"inherit": list(REVIEWER_INHERIT), "set": env_set},
        "vars": {
            "DIALECTIC_SESSION_ID": {"max_bytes": 64, "pattern": SESSION_ID_PATTERN,
                                     "required": True},
        },
        # The reviewer onboards with the session's paused agent as its parent,
        # read from the session record, never from the caller.
        "lineage": "none",
        # The reviewer onboards via gov-mcp, which already manages its attested
        # lat.v1 agent:/<agent_uuid> presence lease via agent_presence_lease.py.
        # Omitting "lease" caused agent_orchestrator to attempt an
        # unauthenticated agent:/<execution_id> acquire with a random uuid4(),
        # rejected 403 identity_proof_invalid under
        # UNITARES_LEASE_IDENTITY_BINDING=enforce.
        "lease": False,
        "max_runtime_ms": max_runtime_ms,
        "max_output_lines": 2000,
        "max_concurrent": 3,
        "max_per_hour": 20,
    }
    if secrets:
        profile["env"]["secrets"] = secrets
    return profile


def council_profile(*, repo_root: str, python: str, cli: str, user: str, lane: str,
                    roots: list[str]) -> dict[str, Any]:
    """A read-only council advisor: the caller chooses the prompt, the
    directory under review (claude, codex) and the model (codex, agy)."""
    inherit = ["HOME", "PATH", "LANG", "TMPDIR"]
    env_set = {"COUNCIL_LANE": lane, "COUNCIL_CLI": cli, "USER": user}
    variables: dict[str, Any] = {
        "COUNCIL_PROMPT": {"max_bytes": COUNCIL_AGY_PROMPT_MAX_BYTES if lane == "agy"
                           else COUNCIL_PROMPT_MAX_BYTES, "required": True},
    }
    if lane in ("claude", "codex"):
        env_set["COUNCIL_ROOTS"] = os.pathsep.join(roots)
        variables["COUNCIL_DIR"] = {"max_bytes": 4096, "pattern": COUNCIL_DIR_PATTERN,
                                    "required": True}
    if lane in ("codex", "agy"):
        variables["COUNCIL_MODEL"] = {"max_bytes": 128, "pattern": MODEL_PATTERN}
    if lane == "codex":
        inherit.append("CODEX_HOME")
    if lane == "agy":
        inherit.append("XDG_RUNTIME_DIR")
    return {
        "cmd": python,
        "args": ["-I", os.path.join(repo_root, COUNCIL_CLIENT)],
        "env": {"inherit": inherit, "set": env_set},
        "vars": variables,
        "lineage": "none",
        "lease": False,
        "max_runtime_ms": COUNCIL_MAX_RUNTIME_MS,
        "max_output_lines": 20_000,
        "max_concurrent": 3,
        "max_per_hour": 30,
    }


def build_profile(*, repo_root: str, python: str, cli: str, user: str, roots: list[str],
                  brief: str, read_roots: list[str], mcp_config: str | None) -> dict[str, Any]:
    """A write-capable build lane: the caller chooses the directory and the
    model only; the brief, roots and read directories are fixed here."""
    env_set = {"BUILD_CLI": cli, "BUILD_ROOTS": os.pathsep.join(roots), "BUILD_BRIEF": brief,
               "USER": user}
    if read_roots:
        env_set["BUILD_READ_ROOTS"] = os.pathsep.join(read_roots)
    if mcp_config:
        env_set["BUILD_MCP_CONFIG"] = mcp_config
    return {
        "cmd": python,
        "args": ["-I", os.path.join(repo_root, BUILD_CLIENT)],
        "env": {"inherit": ["HOME", "PATH", "LANG", "TMPDIR"], "set": env_set},
        "vars": {
            "BUILD_DIR": {"max_bytes": 4096, "pattern": BUILD_DIR_PATTERN, "required": True},
            "BUILD_MODEL": {"max_bytes": 128, "pattern": MODEL_PATTERN},
        },
        "lineage": "caller",
        "lease": False,
        "write_capable": True,
        "max_runtime_ms": BUILD_MAX_RUNTIME_MS,
        "max_output_lines": 20_000,
        "max_concurrent": 1,
        "max_per_hour": 4,
    }


def adopt_profile(*, repo_root: str, python: str, cli: str, user: str, backend: str,
                  state_dir: str) -> dict[str, Any]:
    """The PR adoption lane: the caller names a run directory, the base ref
    and the blocker, each checked against a pattern; the backend, CLI, brief
    and state directory are fixed here."""
    return {
        "cmd": python,
        "args": ["-I", os.path.join(repo_root, ADOPT_CLIENT)],
        "env": {"inherit": ["HOME", "PATH", "LANG", "TMPDIR", *ADOPT_BACKENDS[backend][1]],
                "set": {"ADOPT_BACKEND": backend, "ADOPT_CLI": cli,
                        "ADOPT_STATE_DIR": state_dir,
                        "ADOPT_BRIEF": os.path.join(repo_root, ADOPT_BRIEF), "USER": user}},
        "vars": {
            "ADOPT_RUN_DIR": {"max_bytes": 4096, "required": True,
                              "pattern": re.escape(state_dir) + "/runs/"
                              + ADOPT_RUN_NAME_PATTERN},
            "ADOPT_BASE_REF": {"max_bytes": 256, "required": True,
                               "pattern": ADOPT_BASE_REF_PATTERN},
            "ADOPT_BLOCKER": {"max_bytes": 32, "required": True,
                              "pattern": "|".join(ADOPT_BLOCKERS)},
        },
        "lineage": "none",
        "lease": False,
        "write_capable": True,
        "max_runtime_ms": ADOPT_MAX_RUNTIME_MS,
        "max_output_lines": 20_000,
        "max_concurrent": 1,
        "max_per_hour": 4,
    }


def adopt_state_dir(raw: str, home: str) -> str:
    """The broker's state directory, as an absolute normal path. It need
    not exist yet (the broker creates it); it may not be ``/``, the home
    directory or one of its parents."""
    path = os.path.expanduser(raw)
    if not os.path.isabs(path):
        raise SystemExit(f"the adopt state directory must be an absolute path: {raw}")
    real = os.path.realpath(path)
    if os.path.commonpath([real, os.path.realpath(home)]) == real:
        raise SystemExit(f"adopt state directory {raw} is / or contains the home directory")
    if "\n" in real or "\r" in real:
        raise SystemExit("the adopt state directory's path holds a line break")
    return real


def council_roots(raw: list[str], home: str, what: str = "council root") -> list[str]:
    """The roots a council lane may read under, resolved. Refuses ``/``,
    the home directory and its parents, each of which would put the
    operator's credentials in reach. The build lane's roots and read
    directories go through the same check, named by ``what``."""
    resolved: list[str] = []
    real_home = os.path.realpath(home)
    for entry in raw:
        path = os.path.expanduser(entry)
        if not os.path.isabs(path):
            raise SystemExit(f"a {what} must be an absolute path: {entry}")
        real = os.path.realpath(path)
        if not os.path.isdir(real):
            raise SystemExit(f"{what} {entry} is not a directory")
        if os.path.commonpath([real, real_home]) == real:
            raise SystemExit(f"{what} {entry} is / or contains the home directory")
        if real not in resolved:
            resolved.append(real)
    return sorted(resolved)


def build_file(raw: str | None, what: str) -> str | None:
    """A file the build lane reads, resolved; None when unset. Named but
    missing is an error (see the module docstring)."""
    if not raw:
        return None
    path = os.path.expanduser(raw)
    if not os.path.isabs(path):
        raise SystemExit(f"the {what} must be an absolute path: {raw}")
    real = os.path.realpath(path)
    if not os.path.isfile(real):
        raise SystemExit(f"{what} {raw} is not a file")
    return real


def build_profiles(*, repo_root: str, python: str, user: str, claude_cli: str | None,
                   codex_cli: str | None = None, antigravity_cli: str | None = None,
                   hermes_cli: str | None = None,
                   hermes_provider: str | None = None,
                   hermes_model: str | None = None,
                   hermes_home: str | None = None,
                   muse_cli: str | None = None,
                   muse_model: str | None = None,
                   grok_cli: str | None = None,
                   grok_model: str | None = None,
                   grok_use_sdk: bool | None = None,
                   opencode_cli: str | None = None,
                   opencode_model: str | None = None,
                   codex_app_server: bool = True,
                   reviewer: dict[str, Any] | None = None,
                   council_roots: list[str] | None = None,
                   build: dict[str, Any] | None = None,
                   adopt: dict[str, Any] | None = None,
                   projects: Sequence[str] = ()) -> dict[str, Any]:
    """``projects``: the hosts file's list, readable by host.claude and
    host.codex. ``reviewer``: keyword arguments for reviewer_profile beyond the common
    ones, or None to omit it. ``council_roots``: resolved roots for the claude
    and codex council lanes, which are omitted without any. ``build``: keyword
    arguments for build_profile (roots, brief, read_roots, mcp_config), or None
    to omit the build lane. ``adopt``: keyword arguments for adopt_profile
    (state_dir), or None to omit the adoption lane."""
    common = {"repo_root": repo_root, "python": python, "user": user}
    roots = council_roots or []
    profiles: dict[str, Any] = {}
    if adopt is not None and codex_cli:
        profiles["adopt.codex"] = adopt_profile(cli=codex_cli, backend="codex", **common,
                                                **adopt)
    if build is not None and claude_cli:
        profiles["build.claude"] = build_profile(cli=claude_cli, **common, **build)
    for lane, path in (("claude", claude_cli), ("codex", codex_cli), ("agy", antigravity_cli)):
        if path and (roots or lane == "agy"):
            profiles[f"council.{lane}"] = council_profile(cli=path, lane=lane, roots=roots,
                                                          **common)
    if reviewer is not None:
        profiles["dialectic.reviewer"] = reviewer_profile(**common, **reviewer)
    if claude_cli:
        profiles["host.claude"] = claude_profile(cli=claude_cli, projects=projects,
                                                 **common)
    if codex_cli:
        profiles["host.codex"] = codex_profile(cli=codex_cli, app_server=codex_app_server,
                                               projects=projects,
                                               **common)
    if antigravity_cli:
        profiles["host.antigravity"] = antigravity_profile(cli=antigravity_cli, **common)
    if hermes_cli:
        profiles["host.hermes"] = hermes_profile(
            cli=hermes_cli, provider=hermes_provider, default_model=hermes_model,
            hermes_home=hermes_home, **common)
    if muse_cli:
        profiles["host.muse"] = muse_profile(
            cli=muse_cli, default_model=muse_model, **common)
    if grok_cli:
        profiles["host.grok"] = grok_profile(
            cli=grok_cli, default_model=grok_model, use_sdk=grok_use_sdk, **common)
    if opencode_cli:
        profiles["host.opencode"] = opencode_profile(
            cli=opencode_cli, default_model=opencode_model, **common)
    return {"schema": SCHEMA, "profiles": profiles}


def flag_on(value: str | None) -> bool:
    """host_adapter.codex_app_server_instrumentation_enabled's reading."""
    return (value or "1").strip().lower() not in ("0", "false", "no", "off")


def render(document: dict[str, Any]) -> str:
    return json.dumps(document, indent=2, sort_keys=True) + "\n"


def _private_dir(directory: Path) -> None:
    """Create it 0700 if missing; refuse one another user owns or can write."""
    if not directory.exists():
        directory.mkdir(mode=0o700, parents=True)
    info = directory.stat()
    if info.st_uid != os.getuid():
        raise SystemExit(f"{directory} is owned by another user")
    if info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise SystemExit(f"{directory} is writable by group or others")


def _private_file(path: Path) -> bool:
    """A regular file (not a link) this user owns that nobody else can write:
    what the orchestrator accepts (profiles.ex owned_and_private/3)."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return (stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
            and not info.st_mode & (stat.S_IWGRP | stat.S_IWOTH))


def write_atomically(path: Path, text: str) -> bool:
    """Write ``text`` to ``path`` (0600) unless it is already there, private.

    A file with the right text but the wrong owner or mode is rewritten:
    the orchestrator would refuse it.
    """
    _private_dir(path.parent)
    if _private_file(path) and path.read_text(encoding="utf-8") == text:
        return False
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return True


def recorded_inputs(*, out: str, repo_root: str, python: str, env_files: list[str],
                    launchd_plists: list[str], council_roots: list[str],
                    build_roots: list[str] = (), build_brief: str | None = None,
                    build_read_roots: list[str] = (),
                    build_mcp_config: str | None = None,
                    adopt_state_dir: str | None = None) -> dict[str, Any]:
    """What a write was generated from, with every path made absolute, so a
    replay from another working directory reads the same files. The build
    and adopt keys are written only when set, so a record from before either
    lane reads back unchanged."""
    def absolute(paths: list[str]) -> list[str]:
        return [os.path.abspath(os.path.expanduser(path)) for path in paths]

    document = {
        "schema": INPUTS_SCHEMA,
        "out": out,
        "repo_root": repo_root,
        "python": python,
        "env_file": absolute(env_files),
        "launchd_plist": absolute(launchd_plists),
        "council_root": absolute(council_roots),
    }
    if build_roots:
        document["build_root"] = absolute(list(build_roots))
    if build_brief:
        document["build_brief"] = absolute([build_brief])[0]
    if build_read_roots:
        document["build_read_root"] = absolute(list(build_read_roots))
    if build_mcp_config:
        document["build_mcp_config"] = absolute([build_mcp_config])[0]
    if adopt_state_dir:
        document["adopt_state_dir"] = absolute([adopt_state_dir])[0]
    return document


def read_inputs(path: str) -> dict[str, Any]:
    try:
        document = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SystemExit(f"cannot read recorded inputs {path}: {exc}") from None
    if not isinstance(document, dict) or document.get("schema") != INPUTS_SCHEMA:
        raise SystemExit(f"{path} is not {INPUTS_SCHEMA}")
    for key in ("out", "repo_root", "python"):
        if not isinstance(document.get(key), str) or not document[key]:
            raise SystemExit(f"{path}: {key} must be a non-empty string")
    for key in ("env_file", "launchd_plist", "council_root", "build_root", "build_read_root"):
        value = document.get(key, [])
        if not (isinstance(value, list) and all(isinstance(v, str) for v in value)):
            raise SystemExit(f"{path}: {key} must be a list of paths")
    for key in ("build_brief", "build_mcp_config", "adopt_state_dir"):
        value = document.get(key)
        if value is not None and not (isinstance(value, str) and value):
            raise SystemExit(f"{path}: {key} must be a non-empty string")
    return document


def replay_inputs(args: argparse.Namespace, inputs: dict[str, Any]) -> None:
    """Set ``args`` to the recorded inputs; any given alongside are ignored."""
    args.out = inputs["out"]
    args.repo_root = inputs["repo_root"]
    args.python = inputs["python"]
    args.env_file = list(inputs.get("env_file", []))
    args.launchd_plist = list(inputs.get("launchd_plist", []))
    args.council_root = list(inputs.get("council_root", []))
    args.build_root = list(inputs.get("build_root", []))
    args.build_brief = inputs.get("build_brief")
    args.build_read_root = list(inputs.get("build_read_root", []))
    args.build_mcp_config = inputs.get("build_mcp_config")
    args.adopt_state_dir = inputs.get("adopt_state_dir")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--out", help="the profiles file to write")
    parser.add_argument("--replay", metavar="INPUTS",
                        help=f"run with the inputs a write recorded (<file>{INPUTS_SUFFIX})")
    parser.add_argument("--repo-root", default=str(Path(__file__).resolve().parents[2]))
    parser.add_argument("--python", default=sys.executable)
    parser.add_argument("--env-file", action="append", default=[])
    parser.add_argument("--launchd-plist", action="append", default=[],
                        help="the server's LaunchAgent plist, for its EnvironmentVariables")
    parser.add_argument("--council-root", action="append", default=[],
                        help="a directory the claude and codex council lanes may read under")
    parser.add_argument("--build-root", action="append", default=[],
                        help="a directory the build lane's working directory may sit under")
    parser.add_argument("--build-brief",
                        help="the fixed brief the build lane gives its CLI (absolute path)")
    parser.add_argument("--build-read-root", action="append", default=[],
                        help="a directory the build lane's file tools may also read")
    parser.add_argument("--build-mcp-config",
                        help="the MCP configuration file the build lane loads (absolute path)")
    parser.add_argument("--adopt-state-dir",
                        help="the adoption broker's state directory (its runs/ holds each "
                             "run's directory)")
    parser.add_argument("--check", action="store_true",
                        help="exit 1 if the file differs from a fresh generation; write nothing")
    args = parser.parse_args(argv)
    if args.replay:
        replay_inputs(args, read_inputs(args.replay))
    elif not args.out:
        parser.error("--out is required unless --replay names recorded inputs")

    repo_root = os.path.abspath(args.repo_root)
    for client in (*CLIENTS, REVIEWER_MODULE, ADOPT_BRIEF):
        if not os.path.isfile(os.path.join(repo_root, client)):
            raise SystemExit(f"{repo_root} is not a UNITARES checkout (no {client})")
    # The deployment tree's own resolution, so the profile matches the server
    # that runs from it. Light: it imports only src.inference_config.
    sys.path.insert(0, repo_root)
    from src import dialectic_reviewer_config as reviewer_config
    python = os.path.abspath(args.python)
    if not _executable(Path(python)):
        raise SystemExit(f"{python} is not an executable interpreter")

    account = pwd.getpwuid(os.getuid())
    sources = [read_env_files([path]) for path in args.env_file]
    sources += [read_plist_env(path) for path in args.launchd_plist]
    names = (*(override for _, override in CLIS.values()),
             "HERMES_HOME", "UNITARES_HERMES_PROVIDER", "UNITARES_HERMES_MODEL",
             "UNITARES_MUSE_MODEL", "UNITARES_GROK_MODEL", "UNITARES_GROK_CLI",
             "UNITARES_OPENCODE_MODEL",
             "UNITARES_CODEX_APP_SERVER_INSTRUMENTATION", "UNITARES_GOVERNANCE_URL",
             "GOVERNANCE_URL", "UNITARES_INFERENCE_HOSTS_FILE",
             *reviewer_config.REVIEWER_PROFILE_SETTINGS)
    settings = server_settings(sources, names, (reviewer_config.MCP_BEARER_ENV,
                                                reviewer_config.DEFAULT_EXTERNAL_KEY_ENV))
    raw_hermes_home = settings.get("HERMES_HOME", "").strip()
    hermes_home = ""
    if raw_hermes_home:
        expanded_hh = os.path.expanduser(raw_hermes_home)
        if not os.path.isabs(expanded_hh):
            raise SystemExit(f"HERMES_HOME must be an absolute path: {raw_hermes_home}")
        hermes_home = os.path.abspath(expanded_hh)
    found: dict[str, str | None] = {}
    for host, (name, override) in CLIS.items():
        found[host] = find_cli(
            name, settings.get(override, "").strip(), account.pw_dir,
            hermes_home=hermes_home if host == "hermes" else "",
        )
        if found[host] is None:
            print(f"orchestrator-profiles: no {name} CLI found; host.{host} omitted",
                  file=sys.stderr)
    grok_override = settings.get("UNITARES_GROK_CLI", "").strip()
    grok_use_sdk: bool | None = None
    if grok_override:
        grok_candidate = Path(os.path.expanduser(grok_override))
        if not grok_candidate.is_absolute():
            raise SystemExit(f"the grok CLI override must be an absolute path: {grok_override}")
        grok_path = os.path.abspath(grok_candidate)
        if not _executable(Path(grok_path)):
            found["grok"] = None
        elif _is_python_executable(grok_path):
            found["grok"] = grok_path if _python_imports_cursor_sdk(grok_path) else None
            grok_use_sdk = True
        elif os.path.basename(grok_path).lower() != "grok" and _python_imports_cursor_sdk(grok_path):
            found["grok"] = grok_path
            grok_use_sdk = True
        else:
            found["grok"] = grok_path
            grok_use_sdk = False
    else:
        standalone_grok = find_cli("grok", "", account.pw_dir)
        if standalone_grok is not None:
            found["grok"] = standalone_grok
            grok_use_sdk = False
        elif _python_imports_cursor_sdk(python):
            found["grok"] = python
            grok_use_sdk = True
            print(
                "orchestrator-profiles: host.grok uses "
                f"{python}; set UNITARES_GROK_CLI to that interpreter "
                "before enabling launch profiles",
                file=sys.stderr,
            )
        else:
            found["grok"] = None
    if found["grok"] is None:
        print("orchestrator-profiles: no grok CLI found and cursor_sdk not importable; "
              "host.grok omitted", file=sys.stderr)

    roots = council_roots(args.council_root, account.pw_dir)
    if not roots:
        print("orchestrator-profiles: no --council-root; council.claude and council.codex "
              "omitted", file=sys.stderr)

    build_roots = council_roots(args.build_root, account.pw_dir, "build root")
    build_brief = build_file(args.build_brief, "build brief")
    build: dict[str, Any] | None = None
    if build_roots and build_brief:
        build = {
            "roots": build_roots,
            "brief": build_brief,
            "read_roots": council_roots(args.build_read_root, account.pw_dir, "build read root"),
            "mcp_config": build_file(args.build_mcp_config, "build MCP configuration"),
        }
    elif build_roots or build_brief:
        raise SystemExit("orchestrator-profiles: the build lane needs both --build-root and "
                         "--build-brief")
    else:
        print("orchestrator-profiles: no --build-root/--build-brief; build.claude omitted",
              file=sys.stderr)

    adopt: dict[str, Any] | None = None
    if args.adopt_state_dir:
        adopt = {"state_dir": adopt_state_dir(args.adopt_state_dir, account.pw_dir)}
    else:
        print("orchestrator-profiles: no --adopt-state-dir; adopt.codex omitted",
              file=sys.stderr)

    try:
        fixed, secrets = reviewer_config.reviewer_profile_env(settings)
    except ValueError as exc:
        raise SystemExit(f"orchestrator-profiles: {exc}") from None
    reviewer = {
        "fixed": fixed,
        "secrets": secrets,
        "max_runtime_ms": reviewer_config.reviewer_max_runtime_ms(settings),
        "clis": {
            CLIS[host][1]: found[host]
            for host in REVIEWER_CLI_HOSTS
            if found[host]
        },
    }

    from src import inference_config
    hosts_file = inference_config.load({
        inference_config.HOSTS_FILE_ENV: settings.get("UNITARES_INFERENCE_HOSTS_FILE", "")})
    if hosts_file.config is None:
        print(f"orchestrator-profiles: the inference hosts file does not load "
              f"({hosts_file.error}); no project is readable", file=sys.stderr)
    projects = hosts_file.config.projects if hosts_file.config else ()

    text = render(build_profiles(
        repo_root=repo_root, python=python, user=account.pw_name,
        claude_cli=found["claude"], codex_cli=found["codex"],
        antigravity_cli=found["antigravity"], hermes_cli=found["hermes"],
        hermes_provider=settings.get("UNITARES_HERMES_PROVIDER", "").strip() or None,
        hermes_model=settings.get("UNITARES_HERMES_MODEL", "").strip() or None,
        hermes_home=hermes_home or None,
        muse_cli=found.get("muse"),
        muse_model=settings.get("UNITARES_MUSE_MODEL", "").strip() or None,
        grok_cli=found.get("grok"),
        grok_model=settings.get("UNITARES_GROK_MODEL", "").strip() or None,
        grok_use_sdk=grok_use_sdk,
        opencode_cli=found.get("opencode"),
        opencode_model=settings.get("UNITARES_OPENCODE_MODEL", "").strip() or None,
        codex_app_server=flag_on(settings.get("UNITARES_CODEX_APP_SERVER_INSTRUMENTATION")),
        reviewer=reviewer, council_roots=roots, build=build, adopt=adopt,
        projects=projects))
    out = Path(os.path.abspath(args.out))
    if args.check:
        try:
            same = out.read_text(encoding="utf-8") == text
        except FileNotFoundError:
            same = False
        print(f"orchestrator-profiles: {out} is {'current' if same else 'stale'}")
        return 0 if same else 1
    changed = write_atomically(out, text)
    write_atomically(Path(f"{out}{INPUTS_SUFFIX}"), render(recorded_inputs(
        out=str(out), repo_root=repo_root, python=python, env_files=args.env_file,
        launchd_plists=args.launchd_plist, council_roots=args.council_root,
        build_roots=args.build_root, build_brief=args.build_brief,
        build_read_roots=args.build_read_root, build_mcp_config=args.build_mcp_config,
        adopt_state_dir=args.adopt_state_dir)))
    print(f"orchestrator-profiles: {out} {'written' if changed else 'unchanged'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
