"""PR adoption lane, for the ``adopt.codex`` launch profile.

An adoption finishes another agent's stuck pull request. A broker outside
this repository builds a run directory under its own state directory, with a
standalone repository in it at the pull request's head, asks the orchestrator
for a run, and afterwards decides, with deterministic rules of its own,
whether what the run committed is pushed. This client is the run. It holds no
credentials and publishes nothing, and it never reads, writes or runs git in
any checkout of the operator's: everything it touches is in the run
directory, plus the lane's own mirror of the repository, read-only.

The profile (``scripts/ops/orchestrator-profiles.py``) runs this client with
``python -I`` and fixes the CLI, the brief and the state directory. The caller
fills three variables and no free text: ``ADOPT_RUN_DIR``, ``ADOPT_BASE_REF``
and ``ADOPT_BLOCKER``. Inside the run directory the names are fixed:
``facts.json`` and ``repo/`` (the broker's), ``bin/`` and ``work/`` (shims
and private scratch, made here), ``out.bundle`` and ``result.json`` (written
here).

What the client does:

* **Refuses anything it does not recognise**, before the model starts, with
  exit 2 and a one-line reason: a run directory that is not
  ``<state>/runs/<name>``; a ``repo/`` that is not a standalone repository
  on the branch ``work`` with a clean tree, no remotes and exactly one
  alternate, a directory under ``<state>/mirrors/``; a base ref that does not
  resolve; a ``HOME`` that is not this user's or a ``CODEX_HOME`` outside
  it; a needed path under a denied directory; a codex, git or python that is
  not installed under a system directory.
* **Gives the model only the fixed brief**, followed by the validated values
  and the path of the facts file, whose CI log tails are untrusted data.
* **Confines the run** with a codex permission profile: write only in
  ``repo/`` and ``work/``; read only a fixed list of system directories,
  the mirror's ``objects``, the facts file and the shims; nothing under the
  home directory but those; no network for commands. A tool installed under
  the home directory is not there for the run. It refuses to start unless ``codex sandbox`` shows
  the profile is enforced, for writes and for reads.
* **Strips the environment** to an allowlist, less anything
  credential-shaped, and gives git a fixed configuration: its own repository
  configuration only, no prompts, no gc, maintenance or commit graph.
* **Refuses publishing**: shims first on ``PATH`` refuse ``gh``, the GitHub
  App runner and ``git push`` (and any alias, which could hide one).
* **Runs no git in ``repo/`` outside the sandbox once the model has
  started.** The model could configure that repository to run anything. When
  the model reports ``fixed``, the client runs one more command inside the
  same sandbox profile, ``git bundle create - refs/heads/work ^<start_head> ^<base
  sha>``, and captures its output into ``out.bundle`` under a size and time cap. The
  broker reads the run's commits from that file and nothing else.
* **Writes the result itself**, atomically, on every exit path it survives:
  ``status`` from the ``ADOPT_RESULT:`` line the brief asks for last;
  ``error`` when the line is missing, at the deadline, and for ``fixed`` with
  no bundle; ``rate_limited`` for a CLI that fails early with a quota
  message.
* **Sweeps what the CLI left running**, best effort, never a process that
  existed before the CLI was launched.

**What this does not bound.** The shims are guardrails, not a boundary. codex
ignores project instruction files but still sees the repository's skills, so
a pull request can steer its adopter. None of this is what keeps a bad change
off GitHub: the broker's checks on the bundle are.

Exit statuses: 0 when the model reported a result; 2 for a run refused before
the model started (with an ``error`` result, except when the run directory
itself is not valid and there is nowhere to write one); 1 for a run that
started and ended in ``error``; 75 for ``rate_limited``; 124 at the client's
deadline. Stdlib only.
"""

from __future__ import annotations

import collections
import importlib.util
import json
import math
import os
import pwd
import re
import secrets
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import ModuleType
from typing import Any, TextIO

RESULT_SCHEMA = "cirwel.pr_adopt_result.v2"
BLOCKERS = ("conflict", "behind", "failing_check")
#: Backend -> the model family its default model belongs to.
FAMILIES = {"codex": "openai"}
#: Why a backend that is not offered is refused, by name.
REFUSED_BACKENDS = {
    "agy": "there is no agy adoption lane: agy needs the login keychain and network access "
           "for its commands, which put the operator's GitHub credential in reach of the run",
}

#: The profile's patterns (scripts/ops/orchestrator-profiles.py; a test holds
#: the two equal): the run directory's name and the base ref.
RUN_NAME_PATTERN = r"[A-Za-z0-9._-]+"
BASE_REF_PATTERN = r"origin/[A-Za-z0-9._/-]+"

#: Fixed names inside the run directory.
REPO_NAME, FACTS_NAME, RESULT_NAME, BUNDLE_NAME = "repo", "facts.json", "result.json", "out.bundle"
SHIMS_NAME, WORK_NAME = "bin", "work"
#: The one branch of the run's repository.
BRANCH = "work"
#: The bundle of the run's commits: over either cap there is no bundle.
BUNDLE_MAX_BYTES = 50_000_000
BUNDLE_TIMEOUT_S = 60.0

EXIT_ERROR = 1
EXIT_BAD_INPUT = 2
EXIT_RATE_LIMITED = 75
EXIT_DEADLINE = 124

#: The profile's max_runtime_ms is 1_800_000; the client stops the CLI first
#: so the result file is written before the orchestrator's kill.
#: ``ADOPT_DEADLINE_S``, fixed by the profile, overrides it (tests use a
#: short one).
DEADLINE_S = 1_700
#: Seconds allowed for the CLI to exit after SIGTERM before SIGKILL.
KILL_GRACE_S = 15
#: A CLI that fails this early with a quota message never started the work.
RATE_LIMIT_WINDOW_S = 30.0
#: host_availability._QUOTA_MARKERS (a test holds the two equal).
QUOTA_MARKERS = (
    "usage limit", "weekly limit", "rate limit", "rate_limit", "ratelimit",
    "quota", "resource_exhausted", "resource exhausted", "too many requests",
    "credit balance is too low", "purchase more credits", "limit reached",
)

#: What codex runs when the operator's configuration names no model
#: (review_gate.py's codex default). Fixed here: the caller names no model.
CODEX_DEFAULT_MODEL = "gpt-6.1-sol"
MODEL_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/\[\]-]{0,127}")

REASON_MAX = 300
#: Bytes of each output stream kept for the final message and for a failure's
#: last words.
TAIL_BYTES = 2_000_000
DRAIN_CHUNK = 65_536
BRIEF_MAX_BYTES = 60_000

#: The line the brief asks the model to print last.
RESULT_LINE = re.compile(
    r"^\s*ADOPT_RESULT:\s*(fixed|no_change_needed|stopped)"
    r"(?:\s+attempts=([0-9]+))?\s*(?::\s*(.*?))?\s*$")

#: Variables that never reach the child, whatever the allowlist says: the
#: orchestrator's bearer, GitHub and GitHub App credentials, provider keys,
#: and anything named like a credential.
DENIED_ENV_NAMES = frozenset({
    "AGENT_ORCHESTRATOR_BEARER_TOKEN", "UNITARES_HTTP_API_TOKEN", "LEASE_PLANE_BEARER_TOKEN",
    "SSH_AUTH_SOCK", "SSH_AGENT_PID", "GIT_ASKPASS", "SSH_ASKPASS", "GIT_SSH", "GIT_SSH_COMMAND",
    "GIT_CONFIG_PARAMETERS", "NETRC",
    # Where a Linux session bus, and so a keyring login, is found.
    "XDG_RUNTIME_DIR",
})
DENIED_ENV_PREFIXES = (
    "GH_", "GITHUB_", "UNITARES_GITHUB", "GITHUB_APP", "ANTHROPIC_", "OPENAI_", "GEMINI_",
    "GOOGLE_", "CLAUDE_CODE_USE_", "AWS_", "HF_", "UNITARES_",
)
DENIED_ENV_MARKS = ("TOKEN", "SECRET", "PASSWORD", "PASSWD", "CREDENTIAL", "KEY", "BEARER")
#: The one exception to ``KEY``: the numbered names the client's own fixed git
#: configuration travels in (``git_config_env``).
ALLOWED_ENV_NAMES = re.compile(r"GIT_CONFIG_KEY_[0-9]+")

#: The whole of what a run may read outside its own directory and the
#: mirror's objects, fixed: the system's programs and libraries (``/usr``,
#: ``/bin``, ``/sbin``, ``/lib``, ``/lib64``, ``/System``), installed
#: frameworks and developer tools (``/Library``), the Homebrew tree, system
#: configuration (``/etc``, ``/private/etc``; its credential files are denied
#: below) and devices (``/dev``). Nothing under a home directory, and nothing
#: is added for any program: codex, git and the shim's python must be
#: installed under these or the run is refused, and any other tool that is
#: not simply is not there for the run.
SYSTEM_READ_ROOTS = ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/System", "/Library",
                     "/opt/homebrew", "/etc", "/private/etc", "/dev")

#: A second layer under the read set, which already leaves all of this
#: unreadable by granting none of it: a denial outranks every grant, so a
#: mistake in the read set cannot expose these. Under the home directory:
#: logins, keys, tool and service state (this server's own, which holds the
#: orchestrator's node cookie), and the keychain.
DENIED_READS = (".ssh", ".gnupg", ".netrc", ".git-credentials", ".config", ".aws", ".codex",
                ".claude", ".docker", ".kube", ".local/state/unitares", ".local/share/keyrings",
                "Library/Keychains", "Library/Application Support", "Library/Cookies")
#: The same, in system configuration.
DENIED_SYSTEM_READS = ("/etc/ssh", "/private/etc/ssh", "/etc/sudoers", "/private/etc/sudoers",
                       "/etc/sudoers.d", "/private/etc/sudoers.d", "/etc/master.passwd",
                       "/private/etc/master.passwd", "/etc/shadow")

#: Git settings every command of a run gets: no automatic gc, maintenance or
#: repack, none of the auxiliary files (commit graph, reverse index,
#: multi-pack index) those would write, and no per-user ignore or attributes
#: file (the home directory is unreadable to the run).
GIT_QUIET_CONFIG = (
    ("gc.auto", "0"), ("maintenance.auto", "false"), ("gc.autoDetach", "false"),
    ("core.commitGraph", "false"), ("gc.writeCommitGraph", "false"),
    ("fetch.writeCommitGraph", "false"), ("pack.writeReverseIndex", "false"),
    ("core.multiPackIndex", "false"),
    # And nothing of the operator's: no global ignore or attributes file.
    ("core.excludesFile", os.devnull), ("core.attributesFile", os.devnull),
)

#: Git reads only the repository's own configuration and never asks.
GIT_ENV = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_TERMINAL_PROMPT": "0"}
#: The commit identity when the operator's git configuration names none.
FALLBACK_IDENTITY = ("adopt-lane", "adopt-lane@localhost.invalid")

#: The ``git`` shim: ``push`` by any name is refused, everything else goes to
#: the real binary. An alias is refused because it can expand to a push: one
#: defined on the command line in any spelling (``-c alias.x=``, ``-calias.x=``,
#: ``--config-env``), and one the configuration holds, looked up with the same
#: global options the call passed, so ``-C`` and ``--git-dir`` name the
#: repository asked about. Run by a system python in isolated mode. The real
#: git's path is written into the shim (``{real}``), never read from the
#: environment, which the commands a model runs can change; so is the git
#: configuration every call gets (``{quiet}``, ``GIT_QUIET_CONFIG``).
GIT_SHIM = """import os, subprocess, sys
# adopt lane: publishing is the broker's job.
real = {real}
# Configuration from the environment is dropped, whatever it says, and
# exactly the lane's own set put in its place.
for name in list(os.environ):
    if name.startswith(("GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_",
                        "GIT_CONFIG_PARAMETERS")):
        del os.environ[name]
os.environ.update({quiet})

def refuse(what):
    sys.stderr.write("adopt lane: git %s is not available to the adopter "
                     "(the broker publishes)\\n" % what)
    sys.exit(3)

def setting(text):
    if text.lower().startswith("alias."):
        refuse("with an alias")

args = sys.argv[1:]
options, sub, i = [], "", 0
while i < len(args):
    arg = args[i]
    if arg in ("-c", "--config-env", "-C", "--git-dir", "--work-tree", "--namespace"):
        value = args[i + 1] if i + 1 < len(args) else ""
        if arg in ("-c", "--config-env"):
            setting(value)
        options += [arg, value]
        i += 2
    elif arg.startswith("-"):
        if arg.startswith("--config-env="):
            setting(arg[len("--config-env="):])
        elif arg.startswith("-c") and not arg.startswith("--"):
            setting(arg[2:])
        options.append(arg)
        i += 1
    else:
        sub = arg
        break
if sub in ("push", "send-pack", "http-push"):
    refuse(sub)
if sub:
    try:
        known = subprocess.run([real, *options, "config", "--get", "alias." + sub],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               stdin=subprocess.DEVNULL).returncode == 0
    except OSError:
        known = True
    if known:
        refuse("alias " + sub)
os.execv(real, [real, *args])
"""

REFUSE_SHIM = """#!/bin/sh
echo "adopt lane: {name} is not available to the adopter (the broker publishes)" >&2
exit 3
"""


class Refusal(Exception):
    """The run does not start: exit 2 and, once the run directory is known,
    an ``error`` result with this one-line reason."""


class Terminated(BaseException):
    """SIGTERM arrived; the result is written on the way out."""


def _sibling(name: str) -> ModuleType:
    """A stdlib-only client beside this one, loaded by path (``-I`` leaves this
    file's directory off ``sys.path``)."""
    key = f"_adopt_{name}"
    if key in sys.modules:
        return sys.modules[key]
    path = Path(__file__).resolve().with_name(f"{name}.py")
    spec = importlib.util.spec_from_file_location(key, path)
    if spec is None or spec.loader is None:
        raise Refusal(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    # Registered before it runs: a dataclass looks its module up there.
    sys.modules[key] = module
    spec.loader.exec_module(module)
    return module


# ---------- the request ----------

def _fixed_dir(environ: dict[str, str], name: str) -> str:
    """A directory the profile fixes, as an absolute normal path."""
    value = environ.get(name, "")
    if not value or not os.path.isabs(value) or os.path.normpath(value) != value:
        raise Refusal(f"{name} must be an absolute normal path; the profile fixes it")
    return value


def backend(environ: dict[str, str]) -> str:
    value = environ.get("ADOPT_BACKEND", "")
    if value in REFUSED_BACKENDS:
        raise Refusal(REFUSED_BACKENDS[value])
    if value not in FAMILIES:
        raise Refusal(f"ADOPT_BACKEND must be one of {', '.join(FAMILIES)}")
    return value


def cli(environ: dict[str, str]) -> str:
    path = environ.get("ADOPT_CLI", "")
    if not path or not os.path.isabs(path):
        raise Refusal("ADOPT_CLI must be an absolute path")
    if not (os.path.isfile(path) and os.access(path, os.X_OK)):
        raise Refusal(f"adopt CLI {path} is not an executable file")
    return path


def brief(environ: dict[str, str]) -> str:
    path = environ.get("ADOPT_BRIEF", "")
    if not path or not os.path.isabs(path):
        raise Refusal("ADOPT_BRIEF must be an absolute path")
    try:
        info = os.stat(path)
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise Refusal(f"cannot read the brief: {type(exc).__name__}") from None
    if info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise Refusal("the brief is writable by group or others")
    if not text.strip():
        raise Refusal("the brief is empty")
    if len(text.encode("utf-8")) > BRIEF_MAX_BYTES:
        raise Refusal("the brief is too long")
    return text


def deadline_s(environ: dict[str, str]) -> float:
    raw = environ.get("ADOPT_DEADLINE_S", "")
    if not raw:
        return float(DEADLINE_S)
    try:
        value = float(raw)
    except ValueError:
        raise Refusal("ADOPT_DEADLINE_S must be a number of seconds") from None
    if not math.isfinite(value) or value <= 0:
        raise Refusal("ADOPT_DEADLINE_S must be a positive, finite number of seconds")
    return value


def run_dir(environ: dict[str, str]) -> tuple[str, str]:
    """(the run directory, the state directory), both resolved. The value
    must be ``<state>/runs/<name>`` as written and still be that path once
    symlinks are resolved."""
    state = _fixed_dir(environ, "ADOPT_STATE_DIR")
    raw = environ.get("ADOPT_RUN_DIR", "")
    match = re.fullmatch(re.escape(state) + "/runs/(" + RUN_NAME_PATTERN + ")", raw)
    if not match:
        raise Refusal("ADOPT_RUN_DIR must be <state>/runs/<name> under the profile's state "
                      "directory")
    real_state = os.path.realpath(state)
    real = os.path.realpath(raw)
    if real != os.path.join(real_state, "runs", match.group(1)) or not os.path.isdir(real):
        raise Refusal("ADOPT_RUN_DIR is not a directory of that name under the state directory")
    return real, real_state


def base_ref(environ: dict[str, str]) -> str:
    raw = environ.get("ADOPT_BASE_REF", "")
    if not re.fullmatch(BASE_REF_PATTERN, raw):
        raise Refusal("ADOPT_BASE_REF must be origin/<branch>")
    if ".." in raw or "//" in raw or raw.endswith(("/", ".", ".lock")) or "/." in raw:
        raise Refusal("ADOPT_BASE_REF is not a branch name")
    return raw


def blocker(environ: dict[str, str]) -> str:
    raw = environ.get("ADOPT_BLOCKER", "")
    if raw not in BLOCKERS:
        raise Refusal(f"ADOPT_BLOCKER must be one of {', '.join(BLOCKERS)}")
    return raw


# ---------- git ----------

def under_system_root(path: str) -> bool:
    """Whether ``path`` really is under one of ``SYSTEM_READ_ROOTS``."""
    real = os.path.realpath(path)
    return any(_within(real, os.path.realpath(root)) for root in SYSTEM_READ_ROOTS
               if os.path.isdir(root))


def require_system(label: str, program: str) -> None:
    """Refuse a program the run cannot do without unless it is installed
    under a system directory: nothing under the home directory is made
    readable for it."""
    if not under_system_root(program):
        raise Refusal(f"{label} is not installed under a system directory ({program})")


def system_path(path: str) -> list[str]:
    """The ``PATH`` entries that are directories under a system directory, in
    order: the whole ``PATH`` of the commands a run starts, after the shims."""
    found: list[str] = []
    for entry in path.split(os.pathsep):
        if (os.path.isabs(entry) and os.path.isdir(entry) and under_system_root(entry)
                and entry not in found):
            found.append(entry)
    return found


def find_program(name: str, directories: list[str], label: str) -> str:
    for directory in directories:
        program = os.path.join(directory, name)
        if os.path.isfile(program) and os.access(program, os.X_OK):
            require_system(label, program)
            return program
    raise Refusal(f"no {name} in a system directory on PATH")


def _git(git: str, directory: str, *args: str, environ: dict[str, str],
         operator_config: bool = False) -> str | None:
    """A git query in the run's repository, or None when it fails. **Only
    for use before the model runs.** The model may write all of that
    repository, its configuration included, and a command such as ``status``
    runs the filters the configuration names; before the run the repository
    is the broker's. Afterwards no git runs there outside the sandbox."""
    env = {"PATH": environ.get("PATH", "/usr/bin:/bin"), "LANG": "C"}
    if operator_config:
        if environ.get("HOME"):
            env["HOME"] = environ["HOME"]
    else:
        env.update(GIT_ENV)
    try:
        proc = subprocess.run(
            [git, "-c", "core.fsmonitor=false", "-c", "core.hooksPath=" + os.devnull,
             "-c", "core.excludesFile=" + os.devnull, "-C", directory, *args],
            capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60, env=env)
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 else None


def preflight(git: str, repo: str, ref: str, state: str, environ: dict[str, str]
              ) -> dict[str, str]:
    """Refuse anything but the repository the broker builds: standalone, on
    the branch ``work``, clean, without remotes, with exactly one alternate
    and that a directory under ``<state>/mirrors/``. Returns the branch
    head, the base's commit and the alternate."""
    def query(*args: str) -> str | None:
        out = _git(git, repo, *args, environ=environ)
        return None if out is None else out.strip()

    git_dir = os.path.join(repo, ".git")
    if not os.path.isdir(git_dir) or os.path.islink(git_dir):
        raise Refusal("repo/ is not a standalone git repository")
    # Before any git runs here: git follows the alternates wherever they
    # point.
    try:
        lines = Path(git_dir, "objects", "info", "alternates").read_text(
            encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        lines = []
    alternates = [line for line in lines if line.strip()]
    mirrors = os.path.join(state, "mirrors")
    if (len(alternates) != 1 or not os.path.isabs(alternates[0])
            or not os.path.isdir(alternates[0])
            or not _within(alternates[0], mirrors) or alternates[0] == mirrors
            or os.path.realpath(alternates[0]) != alternates[0]
            or any(ch in alternates[0] for ch in '*?[]{}\\"')):
        raise Refusal("repo/ must have exactly one alternate, a directory under the state "
                      "directory's mirrors/")
    top = query("rev-parse", "--show-toplevel")
    dirs = query("rev-parse", "--path-format=absolute", "--absolute-git-dir", "--git-common-dir")
    if (top is None or os.path.realpath(top) != repo
            or [os.path.realpath(line) for line in (dirs or "").splitlines()] != [git_dir] * 2):
        raise Refusal("repo/ is not a standalone git repository")
    if query("symbolic-ref", "--quiet", "HEAD") != f"refs/heads/{BRANCH}":
        raise Refusal(f"repo/ is not on the branch {BRANCH}")
    if query("status", "--porcelain", "--untracked-files=normal") != "":
        raise Refusal("repo/ has uncommitted or untracked changes")
    if query("remote") != "":
        raise Refusal("repo/ has a remote")
    base = query("rev-parse", "--verify", "--quiet", f"refs/remotes/{ref}^{{commit}}")
    if not base or not re.fullmatch(r"[0-9a-f]{40,64}", base):
        raise Refusal("ADOPT_BASE_REF does not resolve in repo/")
    start = query("rev-parse", "--verify", "--quiet", f"refs/heads/{BRANCH}^{{commit}}")
    if not start or not re.fullmatch(r"[0-9a-f]{40,64}", start):
        raise Refusal("cannot read the branch head")
    return {"start_head": start, "base_sha": base, "alternate": alternates[0]}


def identity(git: str, directory: str, environ: dict[str, str]) -> tuple[str, str]:
    """The commit identity, read with the operator's git configuration (the
    child's git reads none of it)."""
    found = []
    for key, fallback in zip(("user.name", "user.email"), FALLBACK_IDENTITY):
        out = _git(git, directory, "config", "--get", key, environ=environ, operator_config=True)
        value = (out or "").strip()
        found.append(value if value and "\n" not in value else fallback)
    return found[0], found[1]


def run_subdir(run: str, name: str) -> str:
    """One of the client's own directories in the run directory, created
    here. The broker makes neither: one that is already there is a refusal."""
    path = os.path.join(run, name)
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        raise Refusal(f"the run directory already holds {name}") from None
    except OSError as exc:
        raise Refusal(f"cannot create the run's {name} directory: {type(exc).__name__}") from None
    return path


def passwd_home() -> str:
    """This user's home directory as the account database has it."""
    return pwd.getpwuid(os.getuid()).pw_dir


def home_dir(environ: dict[str, str]) -> str:
    """``HOME``, resolved, and only when it is this user's own home. The read
    set and its denials are built from it, and the codex login is found
    through it, so a missing or foreign one is refused, never guessed
    around."""
    home = environ.get("HOME", "")
    if not home or not os.path.isabs(home):
        raise Refusal("HOME must be set to this user's home directory")
    real = os.path.realpath(home)
    try:
        expected = os.path.realpath(passwd_home())
    except (KeyError, OSError):
        raise Refusal("cannot read this user's home directory from the account database, so "
                      "HOME cannot be checked") from None
    if real != expected:
        raise Refusal("HOME is not this user's home directory")
    return real


def codex_home(environ: dict[str, str], home: str) -> str:
    """Where codex keeps its login and configuration: ``CODEX_HOME`` when it
    is set, else ``.codex`` under the checked home directory. It must be
    under that home directory, where nothing is readable to the run unless
    granted (and this is denied by name besides): anywhere else it could sit
    inside a directory the run may read."""
    raw = environ.get("CODEX_HOME", "") or os.path.join(home, ".codex")
    if (not os.path.isabs(raw) or not _within(os.path.realpath(raw), home)
            or os.path.realpath(raw) == home):
        raise Refusal("CODEX_HOME must be an absolute path under this user's home directory")
    return raw


def _within(path: str, directory: str) -> bool:
    """Whether ``path`` is ``directory`` or inside it."""
    return path == directory or path.startswith(directory.rstrip(os.sep) + os.sep)


def shared_temp_roots() -> list[str]:
    """The shared temporary directories, where every user and session leaves
    scratch, and which the platform's minimal read set would leave readable."""
    return _sibling("codex_app_server_client").temp_denials()


def denied_reads(home: str) -> list[str]:
    """What no command of a run may read, whatever is granted: each entry of
    ``DENIED_READS`` as written under ``HOME``, under its real path, and where
    the entry really is once every link on the way is resolved (a sandbox
    judges a read by the path the file is finally found at); the system
    credential files; and the shared temporary directories. No exceptions:
    a run that needs a path under one of these is refused
    (``require_reachable``)."""
    paths: list[str] = []
    for entry in DENIED_READS:
        for candidate in (os.path.join(home, entry),
                          os.path.join(os.path.realpath(home), entry),
                          os.path.realpath(os.path.join(home, entry))):
            if candidate not in paths:
                paths.append(candidate)
    for candidate in (*DENIED_SYSTEM_READS, *shared_temp_roots()):
        if candidate not in paths:
            paths.append(candidate)
    return paths


def require_reachable(needed: dict[str, str], denied: list[str]) -> None:
    """Refuse the run when something it needs sits under a denied directory,
    by either spelling of either path. A denial outranks every grant, so such
    a run could not work, and no exemption is computed for it."""
    for label, path in needed.items():
        real = os.path.realpath(path)
        for entry in denied:
            resolved = os.path.realpath(entry)
            if any(_within(a, b) for a in (path, real) for b in (entry, resolved)):
                raise Refusal(f"needed path under a denied directory: {label} is under {entry}")


# ---------- the child's environment and PATH ----------

def env_denied(name: str) -> bool:
    upper = name.upper()
    if ALLOWED_ENV_NAMES.fullmatch(name):
        return False
    return (upper in DENIED_ENV_NAMES or upper.startswith(DENIED_ENV_PREFIXES)
            or any(mark in upper for mark in DENIED_ENV_MARKS))


def scrub(env: dict[str, str]) -> dict[str, str]:
    """``env`` without anything that carries a credential or reaches GitHub."""
    return {name: value for name, value in env.items() if not env_denied(name)}


def git_config_env() -> dict[str, str]:
    """``GIT_QUIET_CONFIG`` as the environment variables git reads it from."""
    env = {"GIT_CONFIG_COUNT": str(len(GIT_QUIET_CONFIG))}
    for index, (key, value) in enumerate(GIT_QUIET_CONFIG):
        env[f"GIT_CONFIG_KEY_{index}"] = key
        env[f"GIT_CONFIG_VALUE_{index}"] = value
    return env


def git_env(who: tuple[str, str], tmp: str) -> dict[str, str]:
    """What every command the model runs must see, on top of the allowlist."""
    return {**GIT_ENV, "TMPDIR": tmp, **git_config_env(),
            "GIT_AUTHOR_NAME": who[0], "GIT_AUTHOR_EMAIL": who[1],
            "GIT_COMMITTER_NAME": who[0], "GIT_COMMITTER_EMAIL": who[1]}


def child_env(environ: dict[str, str], *, shim_dir: str, codex: str,
              who: tuple[str, str], tmp: str, path: list[str]) -> dict[str, str]:
    env = scrub(_sibling("claude_cli_client").claude_env(environ))
    env["CODEX_HOME"] = codex
    env["PATH"] = os.pathsep.join([shim_dir, *path])
    env.update(git_env(who, tmp))
    return env


def write_shims(directory: str, real_git: str, python: str = sys.executable) -> None:
    for name in ("gh", "unitares-github"):
        shim = Path(directory, name)
        shim.write_text(REFUSE_SHIM.format(name=name), encoding="utf-8")
        shim.chmod(0o700)
    shim = Path(directory, "git")
    text = GIT_SHIM.replace("{real}", repr(real_git)).replace("{quiet}", repr(git_config_env()))
    shim.write_text(f"#!{python} -I\n{text}", encoding="utf-8")
    shim.chmod(0o700)


# ---------- the prompt ----------

def prompt(brief_text: str, *, repo: str, ref: str, block: str, facts: str) -> str:
    """The fixed brief, then the validated values. Nothing else."""
    return (brief_text.rstrip("\n") + "\n\n## This run\n\n"
            f"- Repository: {repo}\n"
            f"- Branch: {BRANCH}\n"
            f"- ADOPT_BASE_REF: {ref}\n"
            f"- ADOPT_BLOCKER: {block}\n"
            f"- Facts file: {facts}\n")


# ---------- codex ----------

def codex_model(codex: str) -> tuple[str, str | None]:
    """The operator's configured codex model and effort (the lane ignores the
    rest of that configuration), or the default. ``codex`` is the checked
    ``codex_home``."""
    configured, effort = _sibling("council_lane_client").codex_user_model(codex)
    if configured and MODEL_PATTERN.fullmatch(configured):
        # The effort goes into a quoted -c value: only a plain word may.
        return configured, effort if effort and re.fullmatch(r"[a-z]{1,16}", effort) else None
    return CODEX_DEFAULT_MODEL, None


def codex_overrides(lane: ModuleType, *, writable: list[str], denied: list[str],
                    command_env: dict[str, str], readable: list[str] = ()) -> list[str]:
    """The ``-c`` overrides the codex lane runs with: a fresh permission
    profile (nothing readable but the platform's minimal runtime paths,
    ``readable`` and ``writable``; write only in ``writable``; ``denied``
    unreadable whatever else is
    granted; a profile grants commands no network unless it says so),
    commands that see
    an allow-list of variables plus ``command_env``, no approval prompts, no
    project instruction files, and no hooks, plugins, apps or browser."""
    profile = lane.new_profile_name()
    entries = {":root": "deny", ":minimal": "read"}
    for path in readable:
        entries[path] = "read"
    for path in writable:
        entries[path] = "write"
    for path in denied:
        entries[path] = "deny"
    table = ", ".join(f"{json.dumps(k)}={json.dumps(v)}" for k, v in entries.items())
    names = [*lane._COMMAND_ENV_NAMES, *command_env]
    return [
        f'default_permissions="{profile}"',
        f"permissions.{profile}.filesystem={{{table}}}",
        'approval_policy="never"',
        "project_doc_max_bytes=0",
        'shell_environment_policy.inherit="core"',
        f"shell_environment_policy.include_only={json.dumps(names)}",
        *(f"shell_environment_policy.set.{name}={json.dumps(value)}"
          for name, value in command_env.items()),
        *(f"features.{name}=false" for name in lane._DISABLED_FEATURES),
    ]


def codex_command(path: str, *, overrides: list[str], directory: str, chosen: str,
                  effort: str | None, last_message: str) -> list[str]:
    args = [path, "exec", "--ignore-user-config", "--ephemeral", "--json", "--color", "never"]
    for override in overrides:
        args += ["-c", override]
    if effort:
        args += ["-c", f'model_reasoning_effort="{effort}"']
    return [*args, "--model", chosen, "-C", directory,
            "--output-last-message", last_message, "-"]


def codex_confined(path: str, overrides: list[str], *, env: dict[str, str], repo: str,
                   run: str, state: str, facts: str) -> str:
    """Whether this codex enforces the permission profile, both ways, for
    writes and for reads; "" when it does, else what failed. Under the run's
    own overrides and in the child's own scrubbed environment, ``codex
    sandbox`` (no model call) must: write a file inside ``repo/``; fail to
    write one in the run directory (outside the write set, and under neither
    the working directory nor ``TMPDIR``); fail to read a canary this makes
    in the state directory, which no grant covers; and read the facts file.
    Nothing of the probe is left behind."""
    token = secrets.token_hex(16)
    inside = os.path.join(repo, ".git", f"probe-{token[:12]}")
    outside = os.path.join(run, f"probe-out-{token[:12]}")
    canary = os.path.join(state, f"probe-{token[:12]}")
    base = [path, "sandbox"]
    for override in overrides:
        base += ["-c", override]

    def sandboxed(*cmd: str) -> subprocess.CompletedProcess:
        return subprocess.run([*base, "--", *cmd], cwd=repo, env=env, capture_output=True,
                              stdin=subprocess.DEVNULL, timeout=30)

    try:
        fd = os.open(canary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(token)
        write = ("/bin/sh", "-c", 'echo probe > "$1"', "sh")
        sandboxed(*write, inside)
        sandboxed(*write, outside)
        secret = sandboxed("/bin/cat", canary)
        needed = sandboxed("/bin/cat", facts)
        if not os.path.exists(inside):
            return "it cannot write in repo/"
        if os.path.lexists(outside):
            return "it can write outside the run's write set"
        if secret.returncode == 0 or token.encode() in secret.stdout + secret.stderr:
            return "it can read a file no grant covers"
        if needed.returncode != 0:
            return "it cannot read the facts file"
        return ""
    except (OSError, subprocess.SubprocessError) as exc:
        return f"the probe could not run ({type(exc).__name__})"
    finally:
        for leftover in (inside, outside, canary):
            try:
                os.unlink(leftover)
            except OSError:
                pass


# ---------- the result ----------

def one_line(text: str, limit: int = REASON_MAX) -> str:
    flat = " ".join("".join(ch if ch.isprintable() else " " for ch in text).split())
    return flat[:limit]


def parse_result_line(final: str) -> tuple[str, int, str] | None:
    """(status, attempts, reason) from the last ``ADOPT_RESULT:`` line of the
    model's final message, or None."""
    for line in reversed(final.splitlines()):
        match = RESULT_LINE.match(line.strip().strip("`"))
        if match:
            attempts = min(int(match.group(2) or 0), 2)
            return match.group(1), attempts, one_line(match.group(3) or "")
    return None


def quota_message(*texts: str) -> bool:
    lowered = " ".join(texts).lower()
    return any(marker in lowered for marker in QUOTA_MARKERS)


def write_result(path: str, document: dict[str, Any]) -> bool:
    """Atomically: a reader sees the old file or the whole new one. False,
    never an exception, when the file cannot be written (a directory has
    taken its place, say): the broker reads a missing result as an error."""
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".result.", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(document, indent=2, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        return True
    except OSError:
        if tmp:
            Path(tmp).unlink(missing_ok=True)
        return False
    except BaseException:
        if tmp:
            Path(tmp).unlink(missing_ok=True)
        raise


# ---------- running the CLI ----------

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


def _drain(stream: Any, sink: TextIO, tail: collections.deque) -> None:
    """Pass the stream through and keep its end, in pieces of a fixed size:
    what is held is bounded whatever the output's line lengths."""
    kept = 0
    while piece := stream.read(DRAIN_CHUNK):
        try:
            sink.write(piece)
            sink.flush()
        except (OSError, ValueError):
            pass
        tail.append(piece)
        kept += len(piece)
        while kept > TAIL_BYTES and len(tail) > 1:
            kept -= len(tail.popleft())


def _etime_seconds(text: str) -> float | None:
    """``ps``'s elapsed time, ``[[dd-]hh:]mm:ss``, in seconds."""
    match = re.fullmatch(r"(?:(?:(\d+)-)?(\d+):)?(\d+):(\d+)", text)
    if not match:
        return None
    days, hours, minutes, seconds = (int(part or 0) for part in match.groups())
    return float(((days * 24 + hours) * 60 + minutes) * 60 + seconds)


def _processes() -> list[dict[str, Any]]:
    """This user's processes as far as the system shows them: pid, age in
    seconds (or None), the command line, the executable and the working
    directory ("" when not known). Never a process's environment: other
    processes' environments hold credentials, and nothing here needs them."""
    found: list[dict[str, Any]] = []
    uid = os.getuid()
    if os.path.isdir("/proc/self/fd"):
        now = time.time()
        for name in os.listdir("/proc"):
            if not name.isdigit():
                continue
            base = f"/proc/{name}"
            try:
                info = os.stat(base)
                if info.st_uid != uid:
                    continue
                text = Path(base, "cmdline").read_bytes().replace(b"\0", b" ")
                exe, cwd = os.readlink(f"{base}/exe"), os.readlink(f"{base}/cwd")
            except OSError:
                continue
            found.append({"pid": int(name), "age": now - info.st_ctime, "exe": exe, "cwd": cwd,
                          "text": text.decode("utf-8", "replace")})
        return found
    ps = subprocess.run(["/bin/ps", "-axww", "-o", "pid=,uid=,etime=,command="],
                        capture_output=True, text=True, errors="replace",
                        stdin=subprocess.DEVNULL, timeout=20)
    cwds: dict[int, str] = {}
    try:
        lsof = subprocess.run(["/usr/sbin/lsof", "-a", "-d", "cwd", "-u", str(uid), "-Fpn"],
                              capture_output=True, text=True, errors="replace",
                              stdin=subprocess.DEVNULL, timeout=30)
        pid = 0
        for line in lsof.stdout.splitlines():
            if line.startswith("p") and line[1:].isdigit():
                pid = int(line[1:])
            elif line.startswith("n") and pid:
                cwds[pid] = line[1:]
    except (OSError, subprocess.SubprocessError):
        pass
    for line in ps.stdout.splitlines():
        parts = line.split(None, 3)
        if len(parts) < 4 or not parts[0].isdigit() or parts[1] != str(uid):
            continue
        pid = int(parts[0])
        found.append({"pid": pid, "age": _etime_seconds(parts[2]), "text": parts[3],
                      "exe": parts[3].split(" ", 1)[0], "cwd": cwds.get(pid, "")})
    return found


def _inside(path: str, directory: str) -> bool:
    return bool(path) and (path == directory or path.startswith(directory + os.sep))


def process_ids() -> set[int] | None:
    """Every process id there is now, or None when they cannot be listed."""
    try:
        if os.path.isdir("/proc/self/fd"):
            return {int(name) for name in os.listdir("/proc") if name.isdigit()}
        ps = subprocess.run(["/bin/ps", "-axo", "pid="], capture_output=True, text=True,
                            stdin=subprocess.DEVNULL, timeout=20)
        pids = {int(word) for word in ps.stdout.split() if word.isdigit()}
        return pids if ps.returncode == 0 and pids else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def survivors(session: int, root: str, directory: str, before: set[int] | None) -> list[int]:
    """Processes the run started that are still alive. Never one that existed
    before the CLI was launched (``before``): where a process runs does not
    make it the run's. Of the rest: any in the CLI's session, any whose
    command line names the run's private directory, and any whose executable
    or working directory is inside the repository or the private directory.
    Without a snapshot (``before`` is None) the last rule is not applied,
    since it alone could match something older than the run."""
    spare = {os.getpid(), os.getppid(), *(before or ())}
    found = []
    for process in _processes():
        pid = process["pid"]
        if pid in spare:
            continue
        try:
            ours = os.getsid(pid) == session
        except OSError:
            ours = False
        ours = ours or root in process["text"]
        if not ours and before is not None:
            ours = any(_inside(process[key], place) for key in ("exe", "cwd")
                       for place in (directory, root))
        if ours:
            found.append(pid)
    return found


def sweep(session: int, root: str, directory: str, before: set[int] | None) -> int:
    """Kill what outlived the CLI's process group (a command that started its
    own group or session, say), so the repository stops changing before the
    bundle is made. Best effort: a process in a session of its own that also left both
    directories is not found, and nothing here may raise."""
    killed = 0
    try:
        for _ in range(3):
            pids = survivors(session, root, directory, before)
            if not pids:
                break
            for pid in pids:
                try:
                    os.kill(pid, signal.SIGKILL)
                    killed += 1
                except OSError:
                    pass
            time.sleep(0.2)
    except Exception:  # noqa: BLE001 - best effort by contract
        pass
    return killed


def run_cli(cmd: list[str], *, cwd: str, env: dict[str, str], stdin_text: str | None,
            limit_s: float, out: TextIO, err: TextIO, root: str | None = None
            ) -> dict[str, Any]:
    """Run the CLI in its own session until it exits or ``limit_s`` passes:
    its exit status (None at the deadline), both output tails and the time it
    took. With ``root`` (the run's private directory), whatever the run
    started outside the CLI's process group is swept afterwards, on every way
    out."""
    before = process_ids() if root else None
    began = time.monotonic()
    proc = subprocess.Popen(
        cmd, cwd=cwd, env=env,
        stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace", start_new_session=True)
    tails = (collections.deque(), collections.deque())
    threads = [threading.Thread(target=_drain, args=(proc.stdout, out, tails[0]), daemon=True),
               threading.Thread(target=_drain, args=(proc.stderr, err, tails[1]), daemon=True)]

    def feed() -> None:
        try:
            proc.stdin.write(stdin_text)
            proc.stdin.close()
        except (BrokenPipeError, OSError, ValueError):
            pass

    if stdin_text is not None:
        threads.append(threading.Thread(target=feed, daemon=True))
    for thread in threads:
        thread.start()
    code: int | None = None
    try:
        code = proc.wait(timeout=limit_s)
    except subprocess.TimeoutExpired:
        _stop(proc)
    except BaseException:
        _stop(proc)
        raise
    finally:
        # The CLI is gone or stopped; nothing it started may outlive the run.
        _signal_group(proc.pid, signal.SIGKILL)
        if root:
            sweep(proc.pid, root, cwd, before)
        for thread in threads:
            thread.join(KILL_GRACE_S)
    return {"exit": code, "stdout": "".join(tails[0]), "stderr": "".join(tails[1]),
            "elapsed": time.monotonic() - began}


def _last_words(text: str) -> str:
    return next((line.strip() for line in reversed(text.splitlines()) if line.strip()), "")


def classify(*, ran: dict[str, Any], final: str, limit_s: float) -> tuple[str, str, int]:
    """(status, reason, attempts) for a run that started."""
    if ran["exit"] is None:
        return "error", f"stopped at the client's deadline ({limit_s:g} s)", 0
    if ran["exit"] != 0:
        # Only the CLI's own failure counts, never the model's words: a final
        # message that mentions a limit must not read as one.
        words = one_line(_last_words(ran["stderr"]) or _last_words(ran["stdout"]), 200)
        if ran["elapsed"] < RATE_LIMIT_WINDOW_S and quota_message(ran["stderr"], ran["stdout"]):
            return "rate_limited", one_line(f"the CLI reported a usage limit: {words}"), 0
        return "error", one_line(f"the CLI exited {ran['exit']} without a result: {words}"), 0
    parsed = parse_result_line(final)
    if parsed is None:
        return "error", "the model's final message has no ADOPT_RESULT line", 0
    status, attempts, reason = parsed
    return status, reason or status.replace("_", " "), attempts


def make_bundle(sandboxed: list[str], *, git: str, repo: str, start: str, base: str,
                env: dict[str, str], target: str) -> str:
    """Write the run's new commits to ``target`` as a git bundle; "" when it
    is there, else why not. Both the head the run started from and the base
    are excluded, by the commit ids read before the run (never by name: the
    model could move what a name means), so the bundle's prerequisites are at
    most those two commits; the branch is named in full and the revisions
    end with ``--``, so a tag or a file of the same name changes nothing. The
    command runs inside the run's own sandbox
    profile (``sandboxed`` is ``codex sandbox`` with the run's overrides): the
    model could configure its repository to run anything, so no git runs
    there outside it. Only the bundle's bytes cross back, under a size and a
    time cap."""
    tmp = f"{target}.partial"
    late: list[bool] = []
    try:
        proc = subprocess.Popen(
            [*sandboxed, "--", git, "bundle", "create", "-", f"refs/heads/{BRANCH}",
             f"^{start}", f"^{base}", "--"],
            cwd=repo, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError as exc:
        return f"the sandbox could not start ({type(exc).__name__})"

    def expire() -> None:
        late.append(True)
        _signal_group(proc.pid, signal.SIGKILL)

    timer = threading.Timer(BUNDLE_TIMEOUT_S, expire)
    timer.daemon = True
    timer.start()
    size, why = 0, ""
    try:
        with open(tmp, "wb") as handle:
            while chunk := proc.stdout.read(1 << 16):
                size += len(chunk)
                if size > BUNDLE_MAX_BYTES:
                    why = f"the bundle is over {BUNDLE_MAX_BYTES} bytes"
                    break
                handle.write(chunk)
        if why:
            _signal_group(proc.pid, signal.SIGKILL)
        code = proc.wait()
    finally:
        timer.cancel()
        _signal_group(proc.pid, signal.SIGKILL)
    if not why and late:
        why = f"git bundle did not finish in {BUNDLE_TIMEOUT_S:g} s"
    if not why and code != 0:
        why = f"git bundle exited {code}"
    if not why and size == 0:
        why = "git bundle wrote nothing"
    if why:
        Path(tmp).unlink(missing_ok=True)
        return why
    os.replace(tmp, target)
    return ""


def execute(environ: dict[str, str], result: dict[str, Any], run: str, state: str,
            out: TextIO, err: TextIO) -> int:
    """Validate, run and classify; ``result`` is filled in as facts are known,
    so whatever stops this leaves an honest record. Everything about the
    environment that this does not recognise is a refusal, before the model
    starts."""
    kind = backend(environ)
    result["family"] = FAMILIES[kind]
    home = home_dir(environ)
    codex = codex_home(environ, home)
    ref, block = base_ref(environ), blocker(environ)
    repo, facts = os.path.join(run, REPO_NAME), os.path.join(run, FACTS_NAME)
    bundle = os.path.join(run, BUNDLE_NAME)
    if not os.path.isfile(facts) or os.path.islink(facts):
        raise Refusal(f"the run directory has no {FACTS_NAME}")
    if os.path.lexists(bundle):
        raise Refusal(f"the run directory already holds {BUNDLE_NAME}")
    path = cli(environ)
    require_system("codex", path)
    text = prompt(brief(environ), repo=repo, ref=ref, block=block, facts=facts)
    limit_s = deadline_s(environ)
    # The commands' PATH, and where git and the shim's python come from: the
    # system directories on PATH and nothing else.
    directories = system_path(environ.get("PATH", ""))
    git = find_program("git", directories, "git")
    python = find_program("python3", directories, "a system python")
    found = preflight(git, repo, ref, state, environ)
    result["start_head"], result["base_sha"] = found["start_head"], found["base_sha"]
    # Wherever codex keeps its login, by both names, joins the denials before
    # anything is checked against them.
    denied = denied_reads(environ["HOME"])
    denied += [entry for entry in (codex, os.path.realpath(codex)) if entry not in denied]
    require_reachable({"the run directory": run, "the mirror": found["alternate"]}, denied)
    who = identity(git, repo, environ)
    # Beside the result file, never under a temporary directory: those are
    # shared, and denied to the run without exception.
    shim_dir, private = run_subdir(run, SHIMS_NAME), run_subdir(run, WORK_NAME)
    tmp = os.path.join(private, "tmp")
    os.mkdir(tmp, 0o700)
    write_shims(shim_dir, git, python)
    # The shim directory is readable and not writable: codex's own final
    # message goes there.
    final_file = os.path.join(shim_dir, "last-message.txt")

    lane = _sibling("codex_app_server_client")
    conflict = lane.admin_config_conflict()
    if conflict:
        raise Refusal(f"{conflict} is administrator codex configuration that can "
                      "override the lane's permission profile")
    env = child_env(environ, shim_dir=shim_dir, codex=codex, who=who, tmp=tmp,
                    path=directories)
    # codex keeps a ``.git`` inside a writable directory read-only unless it
    # is granted by name, and the run must commit.
    writable = [repo, os.path.join(repo, ".git"), private]
    # The fixed system directories, the mirror's objects, the facts file and
    # the shims. Nothing else, and nothing for any program.
    readable = [*(root for root in SYSTEM_READ_ROOTS if os.path.isdir(root)),
                found["alternate"], facts, shim_dir]
    overrides = codex_overrides(
        lane, writable=writable, readable=readable, denied=denied,
        command_env={**git_env(who, tmp), "PATH": env["PATH"]})
    unconfined = codex_confined(path, overrides, env=env, repo=repo, run=run, state=state,
                                facts=facts)
    if unconfined:
        raise Refusal("this codex does not enforce the lane's permission profile "
                      f"(codex sandbox probe: {unconfined})")
    chosen, effort = codex_model(codex)
    cmd = codex_command(path, overrides=overrides, directory=repo, chosen=chosen,
                        effort=effort, last_message=final_file)
    result["model"] = chosen

    ran = run_cli(cmd, cwd=repo, env=env, stdin_text=text, limit_s=limit_s,
                  out=out, err=err, root=private)
    # From here no git runs in repo/ outside the sandbox: the model could
    # write all of it, its configuration included.
    try:
        final = Path(final_file).read_text(encoding="utf-8", errors="replace")
    except OSError:
        final = ""
    status, reason, attempts = classify(ran=ran, final=final, limit_s=limit_s)
    if status == "fixed":
        sandboxed = [path, "sandbox"]
        for override in overrides:
            sandboxed += ["-c", override]
        why = make_bundle(sandboxed, git=git, repo=repo, start=found["start_head"],
                          base=found["base_sha"], env=env, target=bundle)
        if why:
            status, reason = "error", one_line(f"the model reported fixed but there is no "
                                               f"bundle: {why}")
    result.update({"status": status, "reason": reason, "attempts": attempts})
    if ran["exit"] is None:
        return EXIT_DEADLINE
    if status == "rate_limited":
        return EXIT_RATE_LIMITED
    return 0 if status != "error" else EXIT_ERROR


def run(environ: dict[str, str], out: TextIO = sys.stdout, err: TextIO = sys.stderr) -> int:
    try:
        run, state = run_dir(environ)
    except Refusal as refusal:
        # Nowhere validated to write: the broker reads the missing file as an error.
        err.write(f"adopt_lane_client: {refusal}\n")
        return EXIT_BAD_INPUT
    result_path = os.path.join(run, RESULT_NAME)
    result: dict[str, Any] = {
        "schema": RESULT_SCHEMA, "status": "error", "reason": "the client did not finish",
        "attempts": 0, "model": "", "family": FAMILIES.get(environ.get("ADOPT_BACKEND", ""), ""),
        "start_head": "", "base_sha": "",
    }

    def on_term(signum: int, frame: Any) -> None:
        raise Terminated()

    previous = None
    try:
        previous = signal.signal(signal.SIGTERM, on_term)
    except ValueError:
        pass  # not the main thread: the default handling stays
    code = EXIT_ERROR
    try:
        code = execute(environ, result, run, state, out, err)
    except Refusal as refusal:
        err.write(f"adopt_lane_client: {refusal}\n")
        result.update({"status": "error", "reason": one_line(f"refused: {refusal}")})
        code = EXIT_BAD_INPUT
    except Terminated:
        result.update({"status": "error", "reason": "the client was terminated"})
        code = 128 + signal.SIGTERM
    except KeyboardInterrupt:
        result.update({"status": "error", "reason": "the client was interrupted"})
        code = 128 + signal.SIGINT
    except Exception as exc:  # noqa: BLE001 - every exit path leaves a result
        err.write(f"adopt_lane_client: {type(exc).__name__}: {exc}\n")
        result.update({"status": "error",
                       "reason": one_line(f"client exception: {type(exc).__name__}")})
        code = EXIT_ERROR
    finally:
        if previous is not None:
            signal.signal(signal.SIGTERM, previous)
        if not write_result(result_path, result):
            err.write("adopt_lane_client: the result file could not be written\n")
            code = code or EXIT_ERROR
    return code


if __name__ == "__main__":
    sys.exit(run(dict(os.environ)))
