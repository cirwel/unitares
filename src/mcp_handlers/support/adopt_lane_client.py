"""PR adoption lane, for the ``adopt.codex`` launch profile.

An adoption finishes another agent's stuck pull request: a dispatcher outside
this repository prepares a worktree on a local branch ``adopt/<pr>`` at the
pull request's head, asks the orchestrator for a run, and afterwards decides,
with deterministic rules of its own, whether what the run committed is pushed.
This client is the run. It holds no credentials and publishes nothing; the
dispatcher's broker is the control that decides what reaches GitHub, and
everything here is defence in depth in front of it.

Each lane is a launch profile (``scripts/ops/orchestrator-profiles.py``) that
runs this client with the interpreter in isolated mode (``python -I``). The
profile fixes the backend, the CLI, the brief, the directory adoption
worktrees sit under and the dispatcher's state directory. The caller fills
five variables and no free text: ``ADOPT_DIR``, ``ADOPT_BASE_REF``,
``ADOPT_BLOCKER``, ``ADOPT_FACTS_FILE`` and ``ADOPT_RESULT_FILE``. The
orchestrator checks them against the profile's patterns; the client checks
them again and then against the disk.

What the client does:

* **Refuses anything but a prepared worktree.** ``ADOPT_DIR`` must be the
  top level of a *linked* git worktree (never a primary checkout or a clone,
  whose configuration, hooks and branches would sit inside it) directly under
  the profile's root, named ``<repo>-adopt-<pr>``, on the branch
  ``adopt/<pr>``, with a clean tree, and ``ADOPT_BASE_REF`` must name an
  existing remote-tracking commit.
* **Gives the model only the fixed brief.** The brief
  (``docs/operations/adopt-lane-brief.md`` in the deployment tree) is followed
  by the validated variable values and the path of the facts file. No caller
  text reaches the model as instructions; the facts file's CI log tails are
  untrusted data the brief says to read as such.
* **Confines writes.** codex runs under a permission profile of its own
  (reads only where granted by name: the system's programs, the toolchain
  ``PATH`` resolves, the repository's git directory, the facts file and the
  brief, and never the home directory apart from those; writes only in
  the worktree, its own git directory, the run's own object store, the one
  branch's ref, lock and reflog files, and a private scratch directory, no
  network for the
  commands it runs), and the client refuses to start unless ``codex sandbox``
  shows the profile is enforced. There is no agy lane: agy needs the login
  keychain and network access for its own commands, which together put the
  operator's GitHub credential in reach of a steered run, so the client
  refuses that backend (see the operator doc).
* **Keeps the repository's objects read-only.** New objects go to a store
  of the run's own, ``objects`` beside the result file
  (``GIT_OBJECT_DIRECTORY``), with the repository's as a read-only alternate
  (``GIT_ALTERNATE_OBJECT_DIRECTORIES``). The result names it
  (``objects_dir``) and the client leaves it for the broker, which reads the
  run's commits the same way and then deletes it.
* **Strips the environment.** The child gets an allowlist
  (``claude_cli_client.ENV_ALLOWLIST``), and a deny pass over it removes the
  orchestrator's bearer, GitHub and GitHub App variables and anything named
  like a token, key or secret. Git reads only the repository's own
  configuration, never prompts, and commits as the identity the operator's
  git configuration names.
* **Refuses publishing.** A shim directory first on ``PATH`` refuses ``gh``
  and the GitHub App runner outright, and a ``git`` shim refuses ``push``
  (with ``send-pack`` and ``http-push``, and any alias, defined on the
  command line or configured, which could hide one)
  before handing every other subcommand to the real ``git``.
* **Writes the result itself.** ``ADOPT_RESULT_FILE`` is written atomically
  on every exit path the client survives (refusals, exceptions, the client's
  own deadline, SIGTERM). ``start_head`` and ``end_head`` come from
  ``git rev-parse``; ``status`` comes from the ``ADOPT_RESULT:`` line the
  brief asks the model to print last, and is ``error`` when the line is
  missing, when the model said ``fixed`` but the branch did not move, and at
  the deadline. A CLI that fails within
  ``RATE_LIMIT_WINDOW_S`` seconds with a quota message is ``rate_limited``.
  An orchestrator stop is a SIGKILL of the whole tree and leaves no result;
  the broker reads a missing file as ``error``.

* **Trusts nothing in the worktree afterwards.** The worktree's ``.git``
  file and its git directory's ``commondir``, ``gitdir`` and ``HEAD`` are
  read-only inside the sandbox and recorded at preflight; if any differs
  after the run the status is ``error`` (``repository pointers changed``).
  After the run no git command runs in the worktree at all: ``end_head`` is
  read from the repository recorded at preflight, by its git directory, with
  a query that runs no filter or hook. Whether the run left uncommitted
  changes is therefore not checked (``git status`` would run the clean
  filters a run could have configured); only commits can be pushed.

* **Sweeps what the CLI left running.** After the CLI's process group is
  killed, processes still in its session, processes whose command line names
  the run's private directory, and processes that run from the worktree are
  killed too, before the branch head is read; never one that existed before
  the CLI was launched. This is best effort. What makes a later move of the branch harmless is the broker:
  it validates and pushes the one commit the result names, not the branch.

**What this does not bound.** The shims are guardrails against a model going
off-script, not a boundary: a command can call the real ``git`` by its path.
codex ignores project instruction files (``project_doc_max_bytes=0``) but
still sees the repository's skills, so a pull request can steer its adopter.
Reads
are confined to the named set (``readable_paths``), which still includes
all of the system's and Homebrew's installed files.
None of this is what keeps a bad change off GitHub: the broker's rules are.

Exit statuses: 0 when the model reported a result, 1 for a run that ended in
``error``, 2 for a refused request, 75 for ``rate_limited``, 124 at the
client's deadline, 127 for a missing CLI. Stdlib only.
"""

from __future__ import annotations

import collections
import importlib.util
import json
import math
import os
import pwd
import re
import shutil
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

RESULT_SCHEMA = "cirwel.pr_adopt_result.v1"
STATUSES = ("fixed", "no_change_needed", "stopped", "error", "rate_limited")
BLOCKERS = ("conflict", "behind", "failing_check")
#: Backend -> the model family its default model belongs to.
FAMILIES = {"codex": "openai"}
#: Why a backend that is not offered is refused, by name.
REFUSED_BACKENDS = {
    "agy": "there is no agy adoption lane: agy needs the login keychain and network access "
           "for its commands, which put the operator's GitHub credential in reach of the run",
}

#: The profile's patterns (scripts/ops/orchestrator-profiles.py; a test holds
#: the two equal). The directory's basename, the base ref, and one path under
#: the dispatcher's ``runs`` directory: segments that never start with a dot,
#: so no ``..`` can lead out.
DIR_NAME_PATTERN = r"[a-z0-9._-]+-adopt-[0-9]+"
BASE_REF_PATTERN = r"origin/[A-Za-z0-9._/-]+"
RUN_PATH_PATTERN = r"(?:[A-Za-z0-9_@#+=:,-][A-Za-z0-9._@#+=:,-]*/)*[A-Za-z0-9_@#+=:,-][A-Za-z0-9._@#+=:,-]*"

EXIT_ERROR = 1
EXIT_BAD_INPUT = 2
EXIT_RATE_LIMITED = 75
EXIT_DEADLINE = 124
EXIT_NO_CLI = 127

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
MISSING_BRANCH = "adopt branch missing"
#: The run's own directories, beside the result file: its object store,
#: which outlives the client, and its shims and private scratch, which do not.
OBJECTS_NAME, SHIMS_NAME, WORK_NAME = "objects", "bin", "work"
RESERVED_NAMES = (OBJECTS_NAME, SHIMS_NAME, WORK_NAME)
#: Bytes of each output stream kept for the final message and for a failure's
#: last words.
TAIL_BYTES = 2_000_000
BRIEF_MAX_BYTES = 60_000
FACTS_MAX_BYTES = 4_000_000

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
DENIED_ENV_MARKS = ("TOKEN", "SECRET", "PASSWORD", "PASSWD", "CREDENTIAL", "API_KEY",
                    "PRIVATE_KEY", "BEARER")

#: What commands need to run at all, granted when it exists here: the
#: system's programs and libraries (``/usr``, ``/bin``, ``/sbin``, ``/lib``,
#: ``/lib64``, ``/System``), installed frameworks and developer tools
#: (``/Library``: the python.org interpreter and the command line tools live
#: there), the Homebrew tree (git, the Erlang and Elixir toolchain, node),
#: system configuration (``/etc``, ``/private/etc``: resolver, certificates,
#: time zone; its credential files are denied below) and devices (``/dev``).
#: Nothing under a home directory.
SYSTEM_READ_ROOTS = ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/System", "/Library",
                     "/opt/homebrew", "/etc", "/private/etc", "/dev")
#: Programs whose own installation is made readable when PATH resolves them
#: to somewhere outside the roots above (a version manager's tree, say).
TOOLCHAIN = ("python3", "python", "node", "npm", "mix", "elixir", "erl", "make")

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

#: Git settings every command of a run gets, so that the run's object store
#: holds loose objects and nothing else when the broker reads it: no
#: automatic gc, maintenance or repack, and none of the auxiliary files
#: (commit graph, reverse index, multi-pack index) those would write.
GIT_QUIET_CONFIG = (
    ("gc.auto", "0"), ("maintenance.auto", "false"), ("gc.autoDetach", "false"),
    ("core.commitGraph", "false"), ("gc.writeCommitGraph", "false"),
    ("fetch.writeCommitGraph", "false"), ("pack.writeReverseIndex", "false"),
    ("core.multiPackIndex", "false"),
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
#: repository asked about. Run by this interpreter in isolated mode. The real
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
    def __init__(self, message: str, code: int = EXIT_BAD_INPUT) -> None:
        super().__init__(message)
        self.code = code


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
        raise Refusal(f"cannot load {path}", EXIT_NO_CLI)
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
        raise Refusal(f"adopt CLI {path} is not an executable file", EXIT_NO_CLI)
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


def adopt_dir(environ: dict[str, str]) -> tuple[str, str]:
    """(the worktree, the pull request number). The value must be
    ``<root>/<repo>-adopt-<pr>`` as written, and must still be that path once
    symlinks are resolved."""
    root = _fixed_dir(environ, "ADOPT_ROOT")
    raw = environ.get("ADOPT_DIR", "")
    match = re.fullmatch(re.escape(root) + "/(" + DIR_NAME_PATTERN + ")", raw)
    if not match:
        raise Refusal("ADOPT_DIR must be <root>/<repo>-adopt-<pr> under the profile's root")
    name = match.group(1)
    real = os.path.realpath(raw)
    if real != os.path.join(os.path.realpath(root), name):
        raise Refusal("ADOPT_DIR resolves outside the profile's root")
    if not os.path.isdir(real):
        raise Refusal("ADOPT_DIR is not a directory")
    if any(ch in real for ch in '*?[]{}\\"\n\r'):
        raise Refusal("ADOPT_DIR contains glob or quoting characters")
    return real, name.rsplit("-", 1)[1]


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


def run_file(environ: dict[str, str], name: str) -> str:
    """A file under the dispatcher's ``<state>/runs`` directory, whose own
    directory exists there once symlinks are resolved."""
    runs = _fixed_dir(environ, "ADOPT_STATE_DIR") + "/runs"
    raw = environ.get(name, "")
    if not re.fullmatch(re.escape(runs) + "/" + RUN_PATH_PATTERN, raw):
        raise Refusal(f"{name} must be a path under the profile's state directory's runs/")
    parent = os.path.realpath(os.path.dirname(raw))
    real_runs = os.path.realpath(runs)
    if os.path.commonpath([parent, real_runs]) != real_runs:
        raise Refusal(f"{name} resolves outside the runs directory")
    if not os.path.isdir(parent):
        raise Refusal(f"{name}'s directory does not exist")
    if os.path.islink(raw) or os.path.isdir(raw):
        raise Refusal(f"{name} is a link or a directory")
    if os.path.basename(raw) in RESERVED_NAMES:
        # Beside the result file those names are the run's own directories.
        raise Refusal(f"{name} may not be named {os.path.basename(raw)}: that is one of the "
                      "run's own directories")
    return os.path.join(parent, os.path.basename(raw))


def facts_file(environ: dict[str, str]) -> str:
    path = run_file(environ, "ADOPT_FACTS_FILE")
    try:
        info = os.lstat(path)
    except OSError:
        raise Refusal("ADOPT_FACTS_FILE does not exist") from None
    if not stat.S_ISREG(info.st_mode) or info.st_size > FACTS_MAX_BYTES:
        raise Refusal("ADOPT_FACTS_FILE is not a regular file of a usable size")
    return path


# ---------- git ----------

def find_git(environ: dict[str, str]) -> str:
    for candidate in environ.get("PATH", "/usr/bin:/bin").split(os.pathsep):
        git = os.path.join(candidate, "git")
        if candidate and os.path.isfile(git) and os.access(git, os.X_OK):
            return git
    raise Refusal("no git on PATH", EXIT_NO_CLI)


def _git(git: str, directory: str, *args: str, environ: dict[str, str],
         operator_config: bool = False) -> str | None:
    """A git query in the worktree, or None when it fails. **Only for use
    before the model runs.** Git run in a worktree trusts that worktree's
    ``.git`` file and its git directory's ``commondir``, and a command such as
    ``status`` runs the clean and process filters the configuration names, so
    after a run that could write those files this would execute whatever the
    run configured, outside the sandbox. Before the run they are the
    dispatcher's. Afterwards only ``branch_head`` is used."""
    env = {"PATH": environ.get("PATH", "/usr/bin:/bin"), "LANG": "C"}
    if operator_config:
        if environ.get("HOME"):
            env["HOME"] = environ["HOME"]
    else:
        env.update(GIT_ENV)
    try:
        proc = subprocess.run(
            [git, "-c", "core.fsmonitor=false", "-c", "core.hooksPath=" + os.devnull,
             "-C", directory, *args],
            capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60, env=env)
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 else None


def branch_head(git: str, common_dir: str, pr: str, environ: dict[str, str]) -> str:
    """The commit ``refs/heads/adopt/<pr>`` names in the repository recorded
    at preflight, or "". It addresses that git directory explicitly and never
    the worktree, reads a ref and nothing else (not even the commit, which
    is in the run's own object store), and so runs no filter, hook or other
    configured program; the configuration it does read is the repository's
    own, which no run can write."""
    env = {"PATH": environ.get("PATH", "/usr/bin:/bin"), "LANG": "C", **GIT_ENV,
           "GIT_NO_REPLACE_OBJECTS": "1"}
    try:
        proc = subprocess.run(
            [git, "--git-dir", common_dir, "rev-parse", "--verify", "--quiet",
             f"refs/heads/adopt/{pr}"],
            cwd=common_dir, capture_output=True, text=True, stdin=subprocess.DEVNULL,
            timeout=60, env=env)
    except (OSError, subprocess.SubprocessError):
        return ""
    out = proc.stdout.strip()
    return out if proc.returncode == 0 and re.fullmatch(r"[0-9a-f]{40,64}", out) else ""


def tree_is_clean(git: str, directory: str, environ: dict[str, str]) -> bool:
    """Before the run only (see ``_git``)."""
    out = _git(git, directory, "status", "--porcelain", "--untracked-files=normal",
               environ=environ)
    return out is not None and not out.strip()


def on_branch(git: str, directory: str, pr: str, environ: dict[str, str]) -> bool:
    """Before the run only (see ``_git``)."""
    out = _git(git, directory, "symbolic-ref", "--quiet", "HEAD", environ=environ)
    return (out or "").strip() == f"refs/heads/adopt/{pr}"


def pointer_files(directory: str, git_dir: str) -> list[str]:
    """The files that say which repository and branch the worktree is: its
    ``.git`` file, and its git directory's ``commondir``, ``gitdir`` and
    ``HEAD``. A commit on the branch rewrites none of them."""
    return [os.path.join(directory, ".git"),
            *(os.path.join(git_dir, name) for name in ("commondir", "gitdir", "HEAD"))]


def read_pointers(paths: list[str]) -> dict[str, bytes | None]:
    """Each file's bytes, or None for anything but a small regular file (a
    link is not followed)."""
    found: dict[str, bytes | None] = {}
    for path in paths:
        found[path] = None
        try:
            # O_NONBLOCK: a FIFO put in a pointer's place would otherwise
            # hold this open until a writer came.
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            continue
        try:
            if stat.S_ISREG(os.fstat(fd).st_mode):
                data = os.read(fd, 8193)
                found[path] = data if len(data) <= 8192 else None
        except OSError:
            pass
        finally:
            os.close(fd)
    return found


def preflight(git: str, directory: str, pr: str, ref: str, environ: dict[str, str]
              ) -> dict[str, Any]:
    """Refuse anything but the linked worktree the dispatcher prepares;
    return the branch head, the git directories a commit on it writes and the
    worktree's pointer files as they are now."""
    top = _git(git, directory, "rev-parse", "--show-toplevel", environ=environ)
    if top is None or os.path.realpath(top.strip()) != directory:
        raise Refusal("ADOPT_DIR is not the top level of a git worktree")
    dirs = _git(git, directory, "rev-parse", "--path-format=absolute", "--absolute-git-dir",
                "--git-common-dir", environ=environ)
    lines = [line for line in (dirs or "").splitlines() if line.strip()]
    if len(lines) != 2:
        raise Refusal("cannot read the worktree's git directories")
    git_dir, common_dir = os.path.realpath(lines[0]), os.path.realpath(lines[1])
    # A primary checkout or a clone keeps its configuration, hooks and every
    # branch inside the directory the run may write.
    if git_dir == common_dir or os.path.dirname(git_dir) != os.path.join(common_dir, "worktrees"):
        raise Refusal("ADOPT_DIR is a primary checkout or a clone, not a linked worktree")
    if os.path.commonpath([common_dir, directory]) == directory:
        raise Refusal("ADOPT_DIR holds its own repository")
    if not on_branch(git, directory, pr, environ):
        raise Refusal(f"ADOPT_DIR is not on the branch adopt/{pr}")
    if not tree_is_clean(git, directory, environ):
        raise Refusal("ADOPT_DIR has uncommitted or untracked changes")
    if _git(git, directory, "rev-parse", "--verify", "--quiet",
            f"refs/remotes/{ref}^{{commit}}", environ=environ) is None:
        raise Refusal("ADOPT_BASE_REF is not a fetched remote-tracking branch")
    start = branch_head(git, common_dir, pr, environ)
    if not start:
        raise Refusal("cannot read the branch head")
    pointers = read_pointers(pointer_files(directory, git_dir))
    if any(value is None for value in pointers.values()):
        raise Refusal("the worktree's .git, commondir, gitdir or HEAD is not a plain file")
    # A packed branch may have no directory for its loose ref, lock file and
    # reflog, and the run may not create one: it is granted those three
    # files by name, not the directories.
    for part in (("refs", "heads", "adopt"), ("logs", "refs", "heads", "adopt")):
        try:
            os.makedirs(os.path.join(common_dir, *part), exist_ok=True)
        except OSError as exc:
            raise Refusal(f"cannot create {'/'.join(part)} in the repository: "
                          f"{type(exc).__name__}") from None
    return {"start_head": start, "git_dir": git_dir, "common_dir": common_dir,
            "pointers": pointers}


def identity(git: str, directory: str, environ: dict[str, str]) -> tuple[str, str]:
    """The commit identity, read with the operator's git configuration (the
    child's git reads none of it)."""
    found = []
    for key, fallback in zip(("user.name", "user.email"), FALLBACK_IDENTITY):
        out = _git(git, directory, "config", "--get", key, environ=environ, operator_config=True)
        value = (out or "").strip()
        found.append(value if value and "\n" not in value else fallback)
    return found[0], found[1]


def writable_paths(directory: str, git_dirs: dict[str, Any], private: str, pr: str,
                   objects: str) -> list[str]:
    """Where a run may write: the worktree, its own git directory, the run's
    own object store, a private directory, and exactly three files for the
    one branch ``adopt/<pr>``: its loose ref, that ref's lock file and its
    reflog (preflight made sure their directories exist). Not the
    repository's object store, configuration or hooks, not any other branch
    (another adoption's ``adopt/<n>`` included), and not the pointer files
    (``pointer_files``), which the sandbox makes read-only again."""
    common = git_dirs["common_dir"]
    ref = os.path.join(common, "refs", "heads", "adopt", pr)
    paths = [directory, git_dirs["git_dir"], objects, private,
             ref, ref + ".lock", os.path.join(common, "logs", "refs", "heads", "adopt", pr)]
    for path in paths:
        if any(ch in path for ch in '*?[]{}\\"\n\r'):
            raise Refusal("a git directory's path contains glob or quoting characters")
    return paths


def run_subdir(result_path: str, name: str) -> str:
    """One of the run's own directories, beside the result file, created
    here. The dispatcher may have made it at launch: an empty directory of
    this user's, and nothing else, is accepted."""
    path = os.path.join(os.path.dirname(result_path), name)
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        info = None
    except OSError as exc:
        raise Refusal(f"cannot read the run's {name} path: {type(exc).__name__}") from None
    try:
        if info is None:
            os.mkdir(path, 0o700)
        elif not stat.S_ISDIR(info.st_mode):
            raise Refusal(f"the run's {name} path exists and is not a plain directory")
        elif info.st_uid != os.getuid():
            raise Refusal(f"the run's {name} directory is owned by another user")
        elif os.listdir(path):
            raise Refusal(f"the run's {name} directory is not empty")
    except OSError as exc:
        raise Refusal(f"cannot create the run's {name} directory: {type(exc).__name__}") from None
    return path


def run_objects_dir(result_path: str) -> str:
    """The run's own object store, ``objects`` beside the result file. The
    model's git writes new objects there (``GIT_OBJECT_DIRECTORY``) and reads
    the repository's through ``GIT_ALTERNATE_OBJECT_DIRECTORIES``, so nothing
    a run does can delete or damage an object another worktree depends on. It
    outlives the client: the broker reads the run's commits from it the same
    way, then deletes it."""
    return run_subdir(result_path, OBJECTS_NAME)


def remove_partial_objects(objects: str) -> None:
    """Drop what an interrupted git left in the run's store (``tmp_obj_*``,
    ``tmp_pack_*``): the broker accepts loose objects and plain packs only."""
    for base, _dirs, files in os.walk(objects):
        for name in files:
            if name.startswith("tmp_"):
                try:
                    os.unlink(os.path.join(base, name))
                except OSError:
                    pass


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
    is set, which must then be absolute, else ``.codex`` under the checked
    home directory. The child is given this value and nothing relative."""
    raw = environ.get("CODEX_HOME", "")
    if not raw:
        return os.path.join(home, ".codex")
    if not os.path.isabs(raw):
        raise Refusal("CODEX_HOME must be an absolute path")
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


def readable_paths(*, home: str, path: str, programs: dict[str, str], common_dir: str,
                   facts: str, brief_path: str, shim_dir: str) -> list[str]:
    """What a run may read beyond what it may write. Nothing is readable
    unless it is here:

    * ``SYSTEM_READ_ROOTS`` that exist, for programs to start at all;
    * each ``PATH`` directory that exists outside the home directory;
    * the installation of each of ``programs`` (codex, the real git, the
      interpreter the git shim runs under) and of each ``TOOLCHAIN`` program
      ``PATH`` resolves: the directory it was found in, its real directory
      and, when that is a ``bin``, the tree above it;
    * the repository's git directory (the base branch's objects and refs), the
      facts file, the brief and the shim directory.

    The home directory is never readable, and nothing is left out quietly to
    keep it so: a program reached through a link under the home directory, or
    one whose installation is the home directory or holds it, is a refusal.
    A program really installed under the home directory (a version manager's
    tree) is granted by exactly that tree. ``PATH`` directories under the
    home directory that hold none of these are not granted; no package cache
    is."""
    real_home = os.path.realpath(home)
    found = [root for root in SYSTEM_READ_ROOTS if os.path.isdir(root)]

    def add(candidate: str) -> None:
        if candidate not in found:
            found.append(candidate)

    directories = [entry for entry in path.split(os.pathsep) if entry and os.path.isabs(entry)]
    for entry in directories:
        real = os.path.realpath(entry)
        if os.path.isdir(real) and not any(
                _within(a, real_home) or _within(real_home, a) for a in (entry, real)):
            add(entry)
            add(real)
    resolved = dict(programs)
    for name in TOOLCHAIN:
        for entry in directories:
            program = os.path.join(entry, name)
            if os.path.isfile(program) and os.access(program, os.X_OK):
                resolved.setdefault(name, program)
                break
    for label, program in resolved.items():
        found_in = os.path.dirname(os.path.abspath(program))
        real_dir = os.path.dirname(os.path.realpath(program))
        if real_dir != found_in and any(
                _within(spelling, real_home) for spelling in (found_in, os.path.realpath(found_in))):
            raise Refusal(f"{label} is reached through a link under the home directory "
                          f"({program})")
        grants = [found_in, real_dir]
        if os.path.basename(real_dir) == "bin":
            grants.append(os.path.dirname(real_dir))
        for grant in grants:
            if _within(real_home, os.path.realpath(grant)):
                raise Refusal(f"reading {label} ({program}) would make the home directory "
                              "readable")
            add(grant)
    for extra in (common_dir, facts, brief_path, shim_dir):
        add(extra)
    return found


# ---------- the child's environment and PATH ----------

def env_denied(name: str) -> bool:
    upper = name.upper()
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


def git_env(who: tuple[str, str], tmp: str, objects: str,
            common_objects: str) -> dict[str, str]:
    """What every command the model runs must see, on top of the allowlist:
    new objects go to the run's store, the repository's are read-only
    alternates, and git writes nothing there but loose objects."""
    return {**GIT_ENV, "TMPDIR": tmp,
            "GIT_OBJECT_DIRECTORY": objects,
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": common_objects,
            **git_config_env(),
            "GIT_AUTHOR_NAME": who[0], "GIT_AUTHOR_EMAIL": who[1],
            "GIT_COMMITTER_NAME": who[0], "GIT_COMMITTER_EMAIL": who[1]}


def child_env(environ: dict[str, str], *, shim_dir: str, codex: str,
              who: tuple[str, str], tmp: str, objects: str, common_objects: str
              ) -> dict[str, str]:
    env = scrub(_sibling("claude_cli_client").claude_env(environ))
    env["CODEX_HOME"] = codex
    env["PATH"] = os.pathsep.join([shim_dir, env.get("PATH", "/usr/bin:/bin")])
    env.update(git_env(who, tmp, objects, common_objects))
    return env


def write_shims(directory: str, real_git: str) -> None:
    for name in ("gh", "unitares-github"):
        shim = Path(directory, name)
        shim.write_text(REFUSE_SHIM.format(name=name), encoding="utf-8")
        shim.chmod(0o700)
    shim = Path(directory, "git")
    text = GIT_SHIM.replace("{real}", repr(real_git)).replace("{quiet}", repr(git_config_env()))
    shim.write_text(f"#!{sys.executable} -I\n{text}", encoding="utf-8")
    shim.chmod(0o700)


# ---------- the prompt ----------

def prompt(brief_text: str, *, directory: str, pr: str, ref: str, block: str, facts: str) -> str:
    """The fixed brief, then the validated values. Nothing else."""
    return (brief_text.rstrip("\n") + "\n\n## This run\n\n"
            f"- ADOPT_DIR: {directory}\n"
            f"- Branch: adopt/{pr}\n"
            f"- ADOPT_BASE_REF: {ref}\n"
            f"- ADOPT_BLOCKER: {block}\n"
            f"- ADOPT_FACTS_FILE: {facts}\n")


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
                    command_env: dict[str, str], protected: list[str] = (),
                    readable: list[str] = ()) -> list[str]:
    """The ``-c`` overrides the codex lane runs with: a fresh permission
    profile (nothing readable but the platform's minimal runtime paths,
    ``readable`` and ``writable``; write only in ``writable`` and not to the
    ``protected`` files inside it; ``denied`` unreadable whatever else is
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
    for path in protected:
        entries[path] = "read"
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


def codex_confined(path: str, overrides: list[str], *, cwd: str, inside: str,
                   outside: str, env: dict[str, str]) -> bool:
    """Whether this codex enforces the permission profile: under the run's own
    overrides and in the child's own scrubbed environment, ``codex sandbox``
    (no model call) must write a probe inside the private directory and fail
    to write one outside it."""
    base = [path, "sandbox"]
    for override in overrides:
        base += ["-c", override]
    try:
        for target in (inside, outside):
            subprocess.run([*base, "--", "/bin/sh", "-c", 'echo probe > "$1"', "sh", target],
                           cwd=cwd, env=env, capture_output=True, stdin=subprocess.DEVNULL,
                           timeout=30)
    except (OSError, subprocess.SubprocessError):
        return False
    return os.path.exists(inside) and not os.path.exists(outside)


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
    kept = 0
    for line in stream:
        try:
            sink.write(line)
            sink.flush()
        except (OSError, ValueError):
            pass
        tail.append(line)
        kept += len(line)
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
    or working directory is inside the worktree or the private directory.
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
    own group or session, say), so the branch stops moving before its head is
    read. Best effort: a process in a session of its own that also left both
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


def classify(*, ran: dict[str, Any], final: str, cli_ok: bool, said: str, limit_s: float,
             moved: bool, intact: bool, end: str = "") -> tuple[str, str, int]:
    """(status, reason, attempts) for a run that started."""
    if not intact:
        # Whatever the run reports, the worktree no longer says what it said.
        return "error", "repository pointers changed", 0
    if not end:
        # Deleted, or made to name nothing: no report makes that a result.
        return "error", MISSING_BRANCH, 0
    if ran["exit"] is None:
        return "error", f"stopped at the client's deadline ({limit_s:g} s)", 0
    parsed = parse_result_line(final) if cli_ok else None
    if not cli_ok:
        # Only the CLI's own failure counts, never the model's words: a final
        # message that mentions a limit must not read as one.
        words = one_line(said or _last_words(ran["stderr"]) or _last_words(ran["stdout"]), 200)
        if (ran["elapsed"] < RATE_LIMIT_WINDOW_S
                and quota_message(said, ran["stderr"], ran["stdout"])):
            return "rate_limited", one_line(f"the CLI reported a usage limit: {words}"), 0
        return "error", one_line(f"the CLI exited {ran['exit']} without a result: {words}"), 0
    if parsed is None:
        return "error", "the model's final message has no ADOPT_RESULT line", 0
    status, attempts, reason = parsed
    if status == "fixed" and not moved:
        return "error", "the model reported fixed but the branch head did not move", attempts
    return status, reason or status.replace("_", " "), attempts


def remove_tree(path: str) -> None:
    """Remove the run's private directory, whatever a test or build tool left
    in it: read-only directories are opened up first, links are not followed,
    and a failure is not an error (the run's outcome is already recorded)."""
    def unlock(directory: str) -> None:
        try:
            os.chmod(directory, 0o700)
            entries = list(os.scandir(directory))
        except OSError:
            return
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                unlock(entry.path)

    try:
        unlock(path)
    except RecursionError:
        pass
    shutil.rmtree(path, ignore_errors=True)


def execute(environ: dict[str, str], result: dict[str, Any], out: TextIO, err: TextIO) -> int:
    """Validate, run and classify; ``result`` is filled in as facts are known,
    so whatever stops this leaves an honest record. Everything about the
    environment that this does not recognise is a refusal, before anything
    is created."""
    kind = backend(environ)
    result["family"] = FAMILIES[kind]
    home = home_dir(environ)
    codex = codex_home(environ, home)
    directory, pr = adopt_dir(environ)
    ref, block = base_ref(environ), blocker(environ)
    facts = facts_file(environ)
    path = cli(environ)
    text = prompt(brief(environ), directory=directory, pr=pr, ref=ref, block=block, facts=facts)
    limit_s = deadline_s(environ)
    git = find_git(environ)
    git_dirs = preflight(git, directory, pr, ref, environ)
    result["start_head"] = result["end_head"] = git_dirs["start_head"]
    result_path = run_file(environ, "ADOPT_RESULT_FILE")
    denied = denied_reads(environ["HOME"])
    require_reachable({
        "the worktree": directory, "the worktree's git directory": git_dirs["git_dir"],
        "the repository": git_dirs["common_dir"], "the facts file": facts,
        "the brief": environ.get("ADOPT_BRIEF", ""),
        "the run directory": os.path.dirname(result_path)}, denied)
    objects = run_objects_dir(result_path)
    result["objects_dir"] = objects
    who = identity(git, directory, environ)
    made: list[str] = []
    try:
        # Beside the result file, never under a temporary directory: those
        # are shared, and denied to the run without exception.
        for name in (SHIMS_NAME, WORK_NAME):
            made.append(run_subdir(result_path, name))
        return _run_model(environ, result, out, err, directory=directory, pr=pr,
                          path=path, text=text, limit_s=limit_s, git=git, git_dirs=git_dirs,
                          who=who, shim_dir=made[0], private=made[1], objects=objects,
                          home=home, codex=codex, facts=facts, denied=denied)
    finally:
        # Every way out of the run, a signal or an exception included, has
        # stopped the CLI by now (run_cli), so the branch is where it will
        # stay: record that, not the head the run started from.
        try:
            result["end_head"] = branch_head(git, git_dirs["common_dir"], pr, environ)
            if not result["end_head"] and result["status"] != "error":
                result.update({"status": "error", "reason": MISSING_BRANCH})
        finally:
            remove_partial_objects(objects)
            for path_made in made:
                remove_tree(path_made)


def _run_model(environ: dict[str, str], result: dict[str, Any], out: TextIO, err: TextIO, *,
               directory: str, pr: str, path: str, text: str, limit_s: float,
               git: str, git_dirs: dict[str, Any], who: tuple[str, str], shim_dir: str,
               private: str, objects: str, home: str, codex: str, facts: str,
               denied: list[str]) -> int:
    tmp = os.path.join(private, "tmp")
    os.mkdir(tmp, 0o700)
    write_shims(shim_dir, git)
    writable = writable_paths(directory, git_dirs, private, pr, objects)
    protected = list(git_dirs["pointers"])
    common_objects = os.path.join(git_dirs["common_dir"], "objects")
    # The shim directory is readable and not writable: the probe that must
    # fail and codex's own final message go there.
    inside, outside = os.path.join(tmp, "probe-in"), os.path.join(shim_dir, "probe-out")
    final_file = os.path.join(shim_dir, "last-message.txt")

    lane = _sibling("codex_app_server_client")
    conflict = lane.admin_config_conflict()
    if conflict:
        raise Refusal(f"{conflict} is administrator codex configuration that can "
                      "override the lane's permission profile", EXIT_ERROR)
    env = child_env(environ, shim_dir=shim_dir, codex=codex, who=who, tmp=tmp, objects=objects,
                    common_objects=common_objects)
    readable = readable_paths(
        home=home, path=env["PATH"], common_dir=git_dirs["common_dir"], facts=facts,
        brief_path=environ.get("ADOPT_BRIEF", ""), shim_dir=shim_dir,
        programs={"codex": path, "git": git, "the shim's interpreter": sys.executable})
    for root in lane.codex_readable_roots(path):
        if root not in readable:
            readable.append(root)
    require_reachable({entry: entry for entry in [*readable, *writable]
                       if entry not in SYSTEM_READ_ROOTS}, denied)
    overrides = codex_overrides(
        lane, writable=writable, readable=readable, protected=protected, denied=denied,
        command_env={**git_env(who, tmp, objects, common_objects), "PATH": env["PATH"]})
    if not codex_confined(path, overrides, cwd=directory, inside=inside, outside=outside,
                          env=env):
        raise Refusal("this codex does not enforce the lane's permission profile "
                      "(codex sandbox probe)", EXIT_ERROR)
    chosen, effort = codex_model(codex)
    cmd = codex_command(path, overrides=overrides, directory=directory, chosen=chosen,
                        effort=effort, last_message=final_file)
    Path(inside).unlink(missing_ok=True)
    result["model"] = chosen

    ran = run_cli(cmd, cwd=directory, env=env, stdin_text=text, limit_s=limit_s,
                  out=out, err=err, root=private)
    # From here nothing runs git in the worktree: the run could write there,
    # so its .git file and configuration are no longer the dispatcher's.
    intact = read_pointers(protected) == git_dirs["pointers"]
    end = branch_head(git, git_dirs["common_dir"], pr, environ)
    result["end_head"] = end
    try:
        final = Path(final_file).read_text(encoding="utf-8", errors="replace")
    except OSError:
        final = ""
    status, reason, attempts = classify(
        ran=ran, final=final, cli_ok=ran["exit"] == 0, said="", limit_s=limit_s,
        moved=bool(end) and end != git_dirs["start_head"], intact=intact, end=end)
    result.update({"status": status, "reason": reason, "attempts": attempts})
    if not intact:
        err.write("adopt_lane_client: repository pointers changed\n")
    if ran["exit"] is None:
        return EXIT_DEADLINE
    if status == "rate_limited":
        return EXIT_RATE_LIMITED
    return 0 if status != "error" else EXIT_ERROR


def run(environ: dict[str, str], out: TextIO = sys.stdout, err: TextIO = sys.stderr) -> int:
    try:
        result_path = run_file(environ, "ADOPT_RESULT_FILE")
    except Refusal as refusal:
        # Nowhere validated to write: the broker reads the missing file as an error.
        err.write(f"adopt_lane_client: {refusal}\n")
        return refusal.code
    result: dict[str, Any] = {
        "schema": RESULT_SCHEMA, "status": "error", "reason": "the client did not finish",
        "attempts": 0, "model": "", "family": FAMILIES.get(environ.get("ADOPT_BACKEND", ""), ""),
        "start_head": "", "end_head": "", "objects_dir": "",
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
        code = execute(environ, result, out, err)
        if result["status"] == "error" and code == 0:
            code = EXIT_ERROR
    except Refusal as refusal:
        err.write(f"adopt_lane_client: {refusal}\n")
        result.update({"status": "error", "reason": one_line(f"refused: {refusal}")})
        code = refusal.code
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
