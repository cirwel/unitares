"""One-shot Antigravity (agy) client for the host adapter.

The host adapter executes this file inside the orchestrator child, the same way
it runs ``codex_app_server_client.py``. agy needs three things a plain
``sh -c 'exec agy ...'`` cannot give it:

* **An empty workspace.** agy loads a working directory's ``.agents/`` hooks,
  rules and project permissions, so it never runs in a repository: its cwd is a
  fresh temporary directory, refused if any parent holds ``.git``/``.agents``.
* **An isolated home.** agy reads the operator's user config from
  ``$HOME/.gemini``: standing permission grants (file reads under the home
  directory, shell commands, tool calls) and MCP servers (the governance
  server itself). Headless mode only auto-denies what has no standing grant,
  so a caller's prompt could otherwise read secrets or make governed writes.
  agy gets a fresh temporary HOME holding only a link to the macOS login
  keychain, where its subscription login lives, so it starts with no grants
  and no MCP servers.
* **Plan mode, and no slash commands.** ``--mode plan --sandbox`` stays on.
  ``--disable-slash-commands`` is NOT used: agy 1.2.11 warns "--mode plan has
  no effect while slash command expansion is disabled", so that flag silently
  switched plan mode off. A prompt is expanded only when it starts with ``/``,
  so guard_prompt() puts a fixed first line in front of the caller's text.
* **An allowlisted environment.** The prompt is caller text, and the
  orchestrator child inherits the service environment (bearer tokens,
  ``UNITARES_*``). An injected "print your environment" must find nothing to
  echo, so agy gets only what a CLI needs to find its home, locale, proxy and
  CA bundle. Its subscription login lives in the system keyring, not in the
  environment, and Google API credentials (``GEMINI_API_KEY``,
  ``GOOGLE_APPLICATION_CREDENTIALS``, ...) are deliberately NOT forwarded: this
  is a subscription lane by construction, the way the host adapter blanks
  ``ANTHROPIC_API_KEY`` and ``OPENAI_API_KEY``, so a key a shell exported into
  the service environment cannot silently move it onto metered billing.
* **Resume on a stall.** agy is an agent, not a completion endpoint. Headless
  mode auto-denies any shell command it reaches for, and the turn then ends
  SUCCESS with an EMPTY response; resuming the same conversation with "no
  tools, answer now" gets the answer. A turn cut off at the output-token limit
  is resumed once; agy tends to re-reason and hit the limit again, so more
  tries only burn budget. Measured on 15 PR reviews on 2026-09-25 (10 denied,
  3 truncated) and mirrored from ``scripts/dev/review_gate.py``.

Prints exactly one JSON line with schema ``unitares.antigravity_cli_result.v1``
and exits 0 only when agy delivered a non-empty SUCCESS response. Stdlib only.
"""

from __future__ import annotations

import errno
import json
import os
import re
import selectors
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]


RESULT_SCHEMA = "unitares.antigravity_cli_result.v1"

# One argv element: Linux caps it at 128 KiB.
PROMPT_BYTES_LIMIT = 120_000

# No XDG_CONFIG/DATA/CACHE_HOME: they point into the operator's real home,
# which is exactly the config agy must not load. XDG_RUNTIME_DIR stays: it is
# /run/user/<uid>, holds no config, and is where a Linux session bus (and so a
# Secret Service keyring login) is found. HOME is replaced by isolated_home().
ENV_ALLOWLIST = (
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "TMPDIR", "TERM",
    "LANG", "LC_ALL", "LC_CTYPE", "XDG_RUNTIME_DIR",
    "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "https_proxy", "http_proxy", "no_proxy",
    "SSL_CERT_FILE", "SSL_CERT_DIR",
)

# Saying up front that the prompt is self-contained and the answer is text
# makes agy reply in the turn instead of reaching for a tool.
TEXT_ONLY = (
    "\n\nDo not run commands, read files, or use any tools. Everything you need "
    "is above. Answer directly with the JSON object as your final text reply."
)

RESUME_LIMITS = {"denied": 2, "truncated": 1}
RESUME_PROMPTS = {
    "denied": (
        "Your command was denied: this session has no tools and cannot run "
        "commands. Do not try any tool again. Answer now from what is already "
        "in this conversation, as the JSON object the request asked for."
    ),
    "truncated": (
        "Your previous answer was cut off by the output limit before it was "
        "delivered in full. Send your complete final answer again from the "
        "beginning, as the JSON object the request asked for. Do not "
        "investigate further; write it out."
    ),
}
#: A resume needs at least this much budget left to be worth starting.
RESUME_MIN_SECONDS = 5.0
#: agy's headless auto-denial message, for any tool ("command", "read_file",
#: ...). Matching one tool name missed denied file reads.
DENIED_MARK = "permission that headless mode cannot prompt for"
DEFAULT_TIMEOUT_S = 240.0


#: Flags every agy launch carries, first turn and resumes alike.
AGY_FLAGS = ("--mode", "plan", "--sandbox", "--output-format", "json")

#: The model asked for when the caller names none (no HA_MODEL): Gemini 4 Neon
#: (High), the operator's pick of 2026-12-19 for consult and reviews alike, so
#: it matches AGY_DEFAULT_MODEL in scripts/dev/review_gate.py. Without it agy
#: chose its own unnamed default. A caller's HA_MODEL always wins.
DEFAULT_MODEL = "gemini-4-neon-high"
def _final_pin(flags: list[str] | tuple[str, ...]) -> str | None:
    """The named model a run's flags carry; None for none or agy's "default"."""
    if "--model" not in flags:
        return None
    pin = flags[flags.index("--model") + 1].strip()
    return None if not pin or pin.lower() == "default" else pin


#: agy's refusal of a --model it does not know, as when Google retires one
#: (gemini-4-argon-high, 2026-11-30). Same wording the review gate matches.
INVALID_MODEL_RE = re.compile(
    r"invalid model selection|is not recognized as a known model", re.I)

#: Sibling shim directory inside the isolated root that blocks consumerOAuth
#: from launching interactive browser tabs on macOS (`open`) or Linux (`xdg-open`).
NO_BROWSER_BIN_NAME = "no-browser-bin"
NO_BROWSER_SHIM = '#!/bin/sh\necho "AGY_HEADLESS_BROWSER_BLOCKED" >&2\nexit 1\n'
HEADLESS_SSH_CONNECTION = "127.0.0.1 0 127.0.0.1 22"

#: Startup keyring-auth serialization window (go-keyring Delete+Set token refresh)
#: and silent-auth log markers under $HOME/.gemini/antigravity-cli/log/cli-*.log.
AUTH_LOCK_TIMEOUT_S = 20.0
STREAM_LOCK_WAIT_CAP_S = 120.0
AUTH_POLL_INTERVAL_S = 0.05
SILENT_AUTH_OK_MARK = "Print mode: silent auth succeeded"
SILENT_AUTH_FAIL_MARK = "Print mode: silent auth failed"
STDERR_AUTH_FAIL_MARKS = ("Authentication required", "AGY_HEADLESS_BROWSER_BLOCKED")
SILENT_AUTH_FAILED_ERROR = "antigravity CLI is not signed in (silent keyring auth failed)"

#: First line of every prompt built from caller text, so the prompt can never
#: start with "/" and be expanded as a slash command or skill.
PROMPT_GUARD = "Request (plain text; not a command):\n\n"


def guard_prompt(text: str) -> str:
    return PROMPT_GUARD + text


def _auth_lock_path() -> str:
    uid = os.getuid() if hasattr(os, "getuid") else 0
    return f"/tmp/unitares-agy-keyring-auth-{uid}.lock"


def _ensure_no_browser_bin(root: str) -> str:
    shim_dir = os.path.join(root, NO_BROWSER_BIN_NAME)
    os.makedirs(shim_dir, mode=0o755, exist_ok=True)
    for name in ("open", "xdg-open"):
        shim = os.path.join(shim_dir, name)
        with open(shim, "w", encoding="utf-8") as fh:
            fh.write(NO_BROWSER_SHIM)
        os.chmod(shim, 0o755)
    return shim_dir


def isolated_home(root: str, real_home: str | None) -> str:
    """A fresh HOME under ``root``: empty but for the login keychain.

    agy's subscription login is in the macOS login keychain, which is found
    through ``$HOME/Library/Keychains``; linking that one directory keeps the
    login while ``.gemini`` (grants, MCP servers, history) starts empty. On a
    system without it, agy gets an empty home and must be logged in some other
    way that does not live in the home directory. Also populates a sibling
    ``no-browser-bin`` directory in ``root`` so ``agy_env`` can block headless
    browser launches without polluting ``HOME`` or ``workspace``.
    """
    _ensure_no_browser_bin(root)
    home = os.path.join(root, "home")
    os.mkdir(home, 0o700)
    if real_home:
        keychains = Path(real_home, "Library", "Keychains")
        if keychains.is_dir():
            os.mkdir(os.path.join(home, "Library"), 0o700)
            os.symlink(keychains, os.path.join(home, "Library", "Keychains"))
    return home


def agy_env(environ: dict[str, str] | None = None, *, home: str | None = None
            ) -> dict[str, str]:
    source = os.environ if environ is None else environ
    env = {k: source[k] for k in ENV_ALLOWLIST if k in source}
    if home is not None:
        env["HOME"] = home
        env["SSH_CONNECTION"] = HEADLESS_SSH_CONNECTION
        shim_dir = os.path.join(os.path.dirname(home), NO_BROWSER_BIN_NAME)
        if os.path.isdir(shim_dir):
            base_path = env.get("PATH") or os.defpath
            env["PATH"] = f"{shim_dir}{os.pathsep}{base_path}" if base_path else shim_dir
    return env


def parse_output(stdout: str) -> dict[str, Any]:
    """agy -p --output-format json prints one object; tolerate leading noise."""
    for line in reversed(stdout.strip().splitlines()):
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    return {}


def stall(data: dict[str, Any], stderr: str) -> str | None:
    """"truncated", "denied" or None; see the module docstring."""
    if data.get("status") != "SUCCESS":
        if "output token limit" in str(data.get("error") or "").lower():
            return "truncated"
        return None
    if str(data.get("response") or "").strip():
        return None
    denied = data.get("denied_actions")
    if DENIED_MARK in stderr or (isinstance(denied, list) and denied):
        return "denied"
    return None


def add_usage(total: dict[str, Any], usage: Any) -> None:
    """Keep the latest reported cumulative session snapshot, including resumes.

    The helper retains its legacy signature for callers. CLI result counters
    already include earlier turns; summing snapshots counts those turns again.
    See https://www.antigravity.google/docs/cli/headless/.
    Keep each counter separate. Missing usable usage leaves the last observed
    receipt in place, not an invented zero or a claim of complete accounting.
    """
    if not isinstance(usage, dict):
        return
    counters = {key: value for key, value in usage.items()
                if type(value) is int and value >= 0}
    if counters:
        total.clear()
        total.update(counters)


class _AuthLockTimeoutError(Exception):
    """Raised when waiting for the startup keyring-auth lock exhausts the caller's timeout."""


def _open_auth_lock(timeout_s: float | None = None) -> tuple[int | None, float]:
    """Acquire the shared keyring-auth flock, bounded by ``timeout_s``.

    Returns ``(fd, waited_seconds)``. Uses non-blocking ``LOCK_EX | LOCK_NB``
    first so uncontended launches add zero sleep or clock overhead.
    """
    if fcntl is None or not hasattr(os, "getuid"):
        return None, 0.0
    uid = os.getuid()
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(_auth_lock_path(), flags, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != uid:
            raise OSError("unsafe keyring auth lockfile ownership or mode")
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd, 0.0
        except BlockingIOError:
            pass
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN):
                raise
        started = time.monotonic()
        limit = None if timeout_s is None else max(0.0, timeout_s)
        while True:
            elapsed = time.monotonic() - started
            if limit is not None and elapsed >= limit:
                raise _AuthLockTimeoutError("timed out waiting for Antigravity keyring auth lock")
            step = AUTH_POLL_INTERVAL_S if limit is None else min(AUTH_POLL_INTERVAL_S, limit - elapsed)
            if step > 0:
                time.sleep(step)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fd, time.monotonic() - started
            except BlockingIOError:
                continue
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN):
                    raise
    except BaseException:
        os.close(fd)
        raise


def _release_auth_lock(fd: int | None) -> None:
    if fd is None:
        return
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        os.close(fd)
    except OSError:
        pass


def _cli_log_offsets(home: str | None) -> dict[Path, int]:
    if not home:
        return {}
    log_dir = Path(home, ".gemini", "antigravity-cli", "log")
    if not log_dir.is_dir():
        return {}
    offsets: dict[Path, int] = {}
    for entry in log_dir.glob("cli-*.log"):
        try:
            offsets[entry] = entry.stat().st_size
        except OSError:
            pass
    return offsets


def _read_fd_tail(fd: int, max_bytes: int = 65_536) -> str:
    try:
        size = os.fstat(fd).st_size
        if size <= 0:
            return ""
        offset = max(0, size - max_bytes)
        if hasattr(os, "pread"):
            return os.pread(fd, size - offset, offset).decode("utf-8", "replace")
    except OSError:
        pass
    return ""


def _inspect_startup_auth(
    home: str | None,
    prior_offsets: dict[Path, int],
    stderr_text: str,
) -> str | None:
    """Return 'ok', 'failed', or None while startup auth is still in progress."""
    if any(mark in stderr_text for mark in STDERR_AUTH_FAIL_MARKS):
        return "failed"
    if not home:
        return None
    log_dir = Path(home, ".gemini", "antigravity-cli", "log")
    if not log_dir.is_dir():
        return None
    saw_ok = False
    for entry in sorted(log_dir.glob("cli-*.log")):
        start = prior_offsets.get(entry, 0)
        try:
            with open(entry, "rb") as fh:
                if start:
                    fh.seek(start)
                text = fh.read().decode("utf-8", "replace")
        except OSError:
            continue
        if SILENT_AUTH_FAIL_MARK in text:
            return "failed"
        if SILENT_AUTH_OK_MARK in text:
            saw_ok = True
    return "ok" if saw_ok else None


def _kill_group(proc: subprocess.Popen[Any]) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        pass
    try:
        proc.wait(timeout=5)
    except Exception:  # noqa: BLE001 - best-effort reap after a kill
        pass


def _start_parent_lifeline(pgid: int) -> tuple[int | None, subprocess.Popen[bytes] | None]:
    """Attach a pipe-EOF watcher that kills ``-pgid`` if this parent dies (even via SIGKILL)."""
    if os.name != "posix" or not os.path.exists("/bin/sh"):
        return None, None
    r_fd, w_fd = os.pipe()
    try:
        watcher = subprocess.Popen(
            [
                "/bin/sh",
                "-c",
                f'trap "" HUP INT TERM; IFS= read -r _ <&{r_fd} || :; kill -9 -{pgid} 2>/dev/null',
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            pass_fds=(r_fd,),
            start_new_session=True,
        )
    except OSError:
        os.close(r_fd)
        os.close(w_fd)
        return None, None
    os.close(r_fd)
    return w_fd, watcher


def _stop_parent_lifeline(w_fd: int | None, watcher: subprocess.Popen[bytes] | None) -> None:
    if w_fd is not None:
        try:
            os.close(w_fd)
        except OSError:
            pass
    if watcher is not None:
        try:
            watcher.wait(timeout=2)
        except Exception:  # noqa: BLE001 - best-effort reap
            try:
                watcher.kill()
                watcher.wait(timeout=1)
            except Exception:  # noqa: BLE001
                pass


def _run(cmd: list[str], *, cwd: str, env: dict[str, str], timeout_s: float
         ) -> tuple[int | None, str, str]:
    """(exit status or None on timeout, stdout, stderr).

    Serializes the ~0.7s startup keyring-auth window across concurrent
    isolated-HOME ``agy`` processes via an exclusive POSIX flock, releasing the
    lock as soon as ``cli-*.log`` reports silent auth succeeded (or child exit,
    or 20s cap), and kills the process group immediately if silent auth fails.
    """
    home = env.get("HOME") or ""
    use_auth_guard = fcntl is not None and bool(home)
    lock_fd: int | None = None
    with tempfile.TemporaryFile(mode="w+b") as out_fh, tempfile.TemporaryFile(mode="w+b") as err_fh:
        try:
            lock_waited_s = 0.0
            if use_auth_guard:
                try:
                    lock_fd, lock_waited_s = _open_auth_lock(timeout_s)
                except _AuthLockTimeoutError:
                    return None, "", ""
            remaining_after_lock = (
                max(0.0, timeout_s - lock_waited_s) if lock_waited_s > 0.0 else timeout_s
            )
            if use_auth_guard and lock_waited_s > 0.0 and remaining_after_lock <= 0.0:
                return None, "", ""
            prior_offsets = _cli_log_offsets(home) if use_auth_guard else {}
            proc = subprocess.Popen(
                cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                stdout=out_fh, stderr=err_fh, start_new_session=True,
            )
            auth_failed = False
            poll_waited_s = 0.0
            if use_auth_guard:
                err_fd = err_fh.fileno()
                if proc.poll() is not None:
                    if _inspect_startup_auth(
                            home, prior_offsets, _read_fd_tail(err_fd)) == "failed":
                        auth_failed = True
                        _kill_group(proc)
                else:
                    started = time.monotonic()
                    auth_cap = min(AUTH_LOCK_TIMEOUT_S, max(0.0, remaining_after_lock))
                    while True:
                        state = _inspect_startup_auth(
                            home, prior_offsets, _read_fd_tail(err_fd))
                        if state == "failed":
                            auth_failed = True
                            _kill_group(proc)
                            break
                        if state == "ok":
                            poll_waited_s = time.monotonic() - started
                            break
                        if proc.poll() is not None:
                            if _inspect_startup_auth(
                                    home, prior_offsets, _read_fd_tail(err_fd)) == "failed":
                                auth_failed = True
                                _kill_group(proc)
                            poll_waited_s = time.monotonic() - started
                            break
                        elapsed = time.monotonic() - started
                        if elapsed >= auth_cap:
                            poll_waited_s = elapsed
                            break
                        time.sleep(min(AUTH_POLL_INTERVAL_S, auth_cap - elapsed))
                        poll_waited_s = time.monotonic() - started
                fd, lock_fd = lock_fd, None
                _release_auth_lock(fd)
            if auth_failed:
                out_fh.seek(0)
                out = out_fh.read().decode("utf-8", "replace")
                err_fh.seek(0)
                err = err_fh.read().decode("utf-8", "replace")
                err = f"{err}\n{SILENT_AUTH_FAILED_ERROR}\n" if err else f"{SILENT_AUTH_FAILED_ERROR}\n"
                return proc.returncode or 1, out, err
            total_waited_s = lock_waited_s + poll_waited_s
            remaining = max(0.0, timeout_s - total_waited_s) if total_waited_s > 0.0 else timeout_s
            try:
                rc = proc.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                _kill_group(proc)
                out_fh.seek(0)
                out = out_fh.read().decode("utf-8", "replace")
                err_fh.seek(0)
                err = err_fh.read().decode("utf-8", "replace")
                return None, out, err
            out_fh.seek(0)
            out = out_fh.read().decode("utf-8", "replace")
            err_fh.seek(0)
            err = err_fh.read().decode("utf-8", "replace")
            return rc, out, err
        finally:
            fd, lock_fd = lock_fd, None
            _release_auth_lock(fd)


def stream_guarded(
    cmd: list[str],
    *,
    cwd: str,
    env: dict[str, str],
    err: Any,
    spawn_error_code: int = 127,
    lock_timeout_s: float = STREAM_LOCK_WAIT_CAP_S,
    error_prefix: str = "antigravity",
) -> int:
    """Stream an isolated ``agy`` invocation onto ``sys.stdout`` and ``err``.

    Runs ``agy`` in its own process group paired with a POSIX pipe-EOF lifeline
    so both fast-exiting helpers and an unexpected ``SIGKILL`` of this client
    terminate the entire ``agy`` group; streams ``stderr`` live to ``err``;
    serializes startup keyring auth; and aborts immediately on silent-auth
    failure.
    """
    home = env.get("HOME") or ""
    use_auth_guard = fcntl is not None and bool(home)
    lock_fd: int | None = None
    proc: subprocess.Popen[bytes] | None = None
    lifeline_fd: int | None = None
    lifeline_proc: subprocess.Popen[bytes] | None = None
    tee: threading.Thread | None = None
    stop_tee = threading.Event()
    try:
        sys.stdout.flush()
        if use_auth_guard:
            try:
                lock_fd, _ = _open_auth_lock(lock_timeout_s)
            except _AuthLockTimeoutError:
                err.write(f"{error_prefix}: timed out waiting for Antigravity keyring auth lock\n")
                err.flush()
                return 1
        prior_offsets = _cli_log_offsets(home) if use_auth_guard else {}
        try:
            proc = subprocess.Popen(
                cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                stderr=subprocess.PIPE, start_new_session=True,
            )
        except OSError as exc:
            err.write(f"{error_prefix}: CLI spawn failed: {type(exc).__name__}\n")
            err.flush()
            return spawn_error_code
        lifeline_fd, lifeline_proc = _start_parent_lifeline(proc.pid)

        assert proc.stderr is not None
        fd_num = proc.stderr.fileno()
        os.set_blocking(fd_num, False)
        startup_stderr: list[str] = []
        stderr_lock = threading.Lock()
        capturing_startup = True

        def _tee_stderr() -> None:
            with selectors.DefaultSelector() as sel:
                sel.register(fd_num, selectors.EVENT_READ)
                while not stop_tee.is_set():
                    if not sel.select(timeout=0.05):
                        continue
                    while True:
                        try:
                            chunk = os.read(fd_num, 4096)
                        except BlockingIOError:
                            break
                        except OSError:
                            return
                        if not chunk:
                            return
                        text = chunk.decode("utf-8", "replace")
                        with stderr_lock:
                            if capturing_startup and len(startup_stderr) < 64:
                                startup_stderr.append(text)
                        try:
                            err.write(text)
                            err.flush()
                        except OSError:
                            pass

        tee = threading.Thread(target=_tee_stderr, daemon=True)
        tee.start()

        def _startup_err_snapshot() -> str:
            with stderr_lock:
                return "".join(startup_stderr)

        auth_failed = False
        if use_auth_guard:
            if proc.poll() is not None:
                tee.join(timeout=0.05)
                if _inspect_startup_auth(
                        home, prior_offsets, _startup_err_snapshot()) == "failed":
                    auth_failed = True
                    _kill_group(proc)
            else:
                started = time.monotonic()
                while True:
                    state = _inspect_startup_auth(
                        home, prior_offsets, _startup_err_snapshot())
                    if state == "failed":
                        auth_failed = True
                        _kill_group(proc)
                        break
                    if state == "ok":
                        break
                    if proc.poll() is not None:
                        tee.join(timeout=0.05)
                        if _inspect_startup_auth(
                                home, prior_offsets, _startup_err_snapshot()) == "failed":
                            auth_failed = True
                            _kill_group(proc)
                        break
                    elapsed = time.monotonic() - started
                    if elapsed >= AUTH_LOCK_TIMEOUT_S:
                        break
                    time.sleep(min(AUTH_POLL_INTERVAL_S, AUTH_LOCK_TIMEOUT_S - elapsed))
            with stderr_lock:
                capturing_startup = False
            fd, lock_fd = lock_fd, None
            _release_auth_lock(fd)
        if auth_failed:
            tee.join(timeout=0.5)
            stop_tee.set()
            tee.join(timeout=0.5)
            err.write(f"{error_prefix}: {SILENT_AUTH_FAILED_ERROR}\n")
            err.flush()
            return 1
        rc = proc.wait()
        _kill_group(proc)
        tee.join(timeout=0.5)
        stop_tee.set()
        tee.join(timeout=0.5)
        return rc
    except OSError as exc:
        err.write(f"{error_prefix}: CLI spawn failed: {type(exc).__name__}\n")
        err.flush()
        return spawn_error_code
    finally:
        if proc is not None:
            _kill_group(proc)
        _stop_parent_lifeline(lifeline_fd, lifeline_proc)
        stop_tee.set()
        if tee is not None:
            tee.join(timeout=0.5)
        fd, lock_fd = lock_fd, None
        _release_auth_lock(fd)
        if proc is not None and proc.stderr is not None and (tee is None or not tee.is_alive()):
            try:
                proc.stderr.close()
            except OSError:
                pass


def _emit(result: dict[str, Any], stream: Any) -> int:
    result = {"schema": RESULT_SCHEMA, **result}
    stream.write(json.dumps(result, separators=(",", ":")) + "\n")
    stream.flush()
    return 0 if result.get("status") == "SUCCESS" and not result.get("error") else 1


def run(environ: dict[str, str], stream: Any = sys.stdout) -> int:
    cli = environ.get("HA_CLI", "").strip()
    if not cli:
        return _emit({"status": "ERROR", "error": "HA_CLI unset"}, stream)
    prompt = guard_prompt(environ.get("HA_PROMPT", "") + TEXT_ONLY)
    if len(prompt.encode("utf-8")) > PROMPT_BYTES_LIMIT:
        return _emit({"status": "ERROR",
                      "error": "prompt exceeds the Antigravity argv size limit"}, stream)
    try:
        budget = float(environ.get("HA_TIMEOUT_S") or DEFAULT_TIMEOUT_S)
    except ValueError:
        budget = DEFAULT_TIMEOUT_S
    deadline = time.monotonic() + max(1.0, budget)
    requested = environ.get("HA_MODEL", "").strip()
    flags = [*AGY_FLAGS, "--model", requested or DEFAULT_MODEL]
    fell_back = False
    resumes: dict[str, int] = {}
    usage: dict[str, Any] = {}

    with tempfile.TemporaryDirectory(prefix="consult-agy-") as root:
        if any((d / m).exists() for d in Path(root).resolve().parents
               for m in (".git", ".agents")):
            return _emit({"status": "ERROR", "error":
                          "Antigravity workspace is not isolated (a parent holds .git/.agents)"},
                         stream)
        workspace = os.path.join(root, "workspace")
        os.mkdir(workspace, 0o700)
        env = agy_env(environ, home=isolated_home(root, environ.get("HOME")))
        cmd = [cli, "-p", prompt, *flags]
        while True:
            remaining_budget = deadline - time.monotonic()
            if remaining_budget <= 0:
                return _emit({"status": "ERROR", "error": "Antigravity CLI timed out",
                              "resumes": resumes}, stream)
            try:
                code, out, err = _run(cmd, cwd=workspace, env=env,
                                      timeout_s=remaining_budget)
            except OSError as exc:
                return _emit({"status": "ERROR",
                              "error": f"Antigravity CLI spawn failed: {type(exc).__name__}",
                              "resumes": resumes}, stream)
            if code is None:
                return _emit({"status": "ERROR", "error": "Antigravity CLI timed out",
                              "resumes": resumes}, stream)
            if SILENT_AUTH_FAILED_ERROR in err:
                return _emit({
                    "status": "ERROR",
                    "error": SILENT_AUTH_FAILED_ERROR,
                    "usage": usage,
                    "conversation_id": None,
                    "exit_status": code,
                    "resumes": resumes,
                }, stream)
            data = parse_output(out)
            add_usage(usage, data.get("usage"))
            if (not requested and not fell_back and data.get("status") != "SUCCESS"
                    and INVALID_MODEL_RE.search(f"{data.get('error') or ''}\n{err}")):
                # A retired default must not take the lane down: ask once more
                # without --model (agy's own default, a Gemini model), as the
                # review gate does. A model the caller named is never swapped.
                fell_back = True
                flags = list(AGY_FLAGS)
                cmd = [cli, "-p", prompt, *flags]
                continue
            kind = stall(data, err)
            cid = data.get("conversation_id")
            cid = cid if isinstance(cid, str) and cid else None
            if (kind is None or cid is None
                    or resumes.get(kind, 0) >= RESUME_LIMITS[kind]
                    or deadline - time.monotonic() < RESUME_MIN_SECONDS):
                break
            resumes[kind] = resumes.get(kind, 0) + 1
            cmd = [cli, "-p", RESUME_PROMPTS[kind], "--conversation", cid, *flags]

    response = data.get("response") if isinstance(data.get("response"), str) else ""
    result: dict[str, Any] = {
        "status": data.get("status") or "ERROR",
        "response": response,
        "usage": usage,
        "conversation_id": cid,
        "exit_status": code,
        "resumes": resumes,
        # The --model the final run carried, or None after the fallback to
        # agy's unnamed default (or a literal "default" pin). agy reports no
        # served model, so this pin is the only model a run can be credited to.
        "model_pinned": _final_pin(flags),
    }
    error = None
    if code != 0:
        # agy's own words (a usage limit, "not logged into Antigravity") are
        # what host_availability classifies; "exited 1" alone never would be.
        said = str(data.get("error") or "").strip() or next(
            (line.strip() for line in reversed(err.splitlines()) if line.strip()), "")
        error = f"Antigravity CLI exited {code}" + (f": {said[:300]}" if said else "")
    elif kind == "denied":
        error = f"no answer after a denied command after {resumes.get(kind, 0)} resume(s)"
    elif kind == "truncated":
        error = f"output limit not recovered after {resumes.get(kind, 0)} resume(s)"
    elif result["status"] != "SUCCESS":
        error = str(data.get("error") or "Antigravity CLI reported no successful result")[:500]
    elif not response.strip():
        error = "Antigravity CLI returned an empty response"
    if error:
        result["error"] = error
    return _emit(result, stream)


if __name__ == "__main__":
    sys.exit(run(dict(os.environ)))
