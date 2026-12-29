"""Run a host-adapter command in this server, without the agent orchestrator.

``host_adapter.py`` builds one spec for each subscription CLI: a command, its
environment and a deadline. Normally the orchestrator service runs it. The
``unitares`` command (src/local_install.py) has no second service, so it sets
``UNITARES_HOST_ADAPTER_DIRECT=1`` and the spec runs here instead, under the
same terms: no stdin, a hard deadline, bounded output. A command that is stopped
takes everything it started with it. One that ends by itself takes what is left
in its process group; a helper that moved to a session of its own, as a CLI's
updater does, can no longer be traced to it and is left alone.
"""

from __future__ import annotations

import asyncio
from collections import deque
import contextlib
import os
import selectors
import signal
import subprocess
import threading
import time
from typing import Any, Mapping

ROUTE = "direct_runner"  # How consult names this route in an answer's record.
MAX_OUTPUT_LINES = 1000  # The orchestrator's default.
MAX_LINE_BYTES = 8 * 1024 * 1024
MAX_AT_ONCE = 3  # One council.
_REAP_GRACE_S = 5.0
_TICK_S = 0.05

# What a signed-in CLI needs. The rest of the server's environment (its
# database, tokens and settings) is none of the CLI's business.
_PASSED = frozenset({
    "HOME", "PATH", "USER", "LOGNAME", "SHELL", "TMPDIR", "LANG", "TERM",
    "CODEX_HOME", "CLAUDE_CONFIG_DIR", "HERMES_HOME", "SSL_CERT_FILE", "SSL_CERT_DIR",
    "NODE_EXTRA_CA_CERTS",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY",
    "http_proxy", "https_proxy", "no_proxy", "all_proxy",
})
_PASSED_PREFIXES = ("LC_", "XDG_")

_slots: asyncio.Semaphore | None = None
_slots_loop: asyncio.AbstractEventLoop | None = None


def runs_directly() -> bool:
    # os.waitid is in every Python the server supports; on another one, nothing
    # here runs, rather than a command that could not be stopped safely.
    return os.environ.get("UNITARES_HOST_ADAPTER_DIRECT", "").strip() == "1" and hasattr(os, "waitid")


def child_environment(extra: Mapping[str, str]) -> dict[str, str]:
    passed = {
        name: value for name, value in os.environ.items()
        if name in _PASSED or name.startswith(_PASSED_PREFIXES)
    }
    return passed | dict(extra)


def _slot() -> asyncio.Semaphore:
    global _slots, _slots_loop
    loop = asyncio.get_running_loop()
    if _slots is None or _slots_loop is not loop:
        _slots, _slots_loop = asyncio.Semaphore(MAX_AT_ONCE), loop
    return _slots


def _descendants(pid: int) -> list[Any]:
    """Processes under ``pid`` now, including any that left its group."""
    try:
        import psutil

        return psutil.Process(pid).children(recursive=True)
    except Exception:  # noqa: BLE001 - gone already, or psutil is unavailable
        return []


def _signal_all(pid: int, others: list[Any], number: int) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, number)
    for process in others:
        # psutil refuses to signal a pid that has since been reused.
        with contextlib.suppress(Exception):
            process.send_signal(number)


def _has_ended(pid: int) -> bool:
    """Whether the command has ended. It is not reaped here, so its number stays
    its own and signalling its group cannot reach anything else."""
    try:
        return os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
    except ChildProcessError:  # Reaped already, which only process.wait() does.
        return True


def _stop(process: subprocess.Popen[bytes]) -> None:
    """Leave nothing running that can be traced to the command (see the top)."""
    others: list[Any] = []
    if not _has_ended(process.pid):
        others = _descendants(process.pid)
        _signal_all(process.pid, others, signal.SIGTERM)
        patience = time.monotonic() + _REAP_GRACE_S
        while not _has_ended(process.pid) and time.monotonic() < patience:
            time.sleep(_TICK_S)
        others += _descendants(process.pid)
    _signal_all(process.pid, others, signal.SIGKILL)
    with contextlib.suppress(OSError):
        process.stdout.close()
    # Killed, so this is short; bounded for one stuck in the kernel.
    with contextlib.suppress(subprocess.TimeoutExpired):
        process.wait(timeout=_REAP_GRACE_S)


def _collect(process: subprocess.Popen[bytes], lines: deque[str], deadline: float, cancelled: threading.Event) -> str:
    """Read until the command is done. Returns "done", "timed_out" or what went wrong."""
    pending = bytearray()

    def keep(line: bytes) -> None:
        lines.append(line.decode("utf-8", errors="replace").rstrip("\r"))

    output_open = True
    with selectors.DefaultSelector() as waiting:
        waiting.register(process.stdout, selectors.EVENT_READ)
        while True:
            if cancelled.is_set() or time.monotonic() >= deadline:
                return "timed_out"
            ended = _has_ended(process.pid)  # Before the read, so its last words are read.
            if output_open and waiting.select(0 if ended else _TICK_S):
                chunk = os.read(process.stdout.fileno(), 65536)
                if chunk:
                    first, *rest = chunk.split(b"\n")
                    pending += first
                    for piece in rest:
                        if len(pending) > MAX_LINE_BYTES:
                            break
                        keep(bytes(pending))
                        pending[:] = piece
                    if len(pending) > MAX_LINE_BYTES:
                        return f"the CLI printed a line over {MAX_LINE_BYTES} bytes"
                    continue
                output_open = False
                waiting.unregister(process.stdout)
            if ended:  # Nothing more to read, even if a helper still holds the output open.
                if pending:
                    keep(bytes(pending))
                return "done"
            if not output_open:
                time.sleep(_TICK_S)


def _run_here(spec: Mapping[str, Any], deadline: float, cancelled: threading.Event) -> dict[str, Any]:
    result = {"started": False, "timed_out": False, "exit_status": None, "output": []}
    if cancelled.is_set() or time.monotonic() >= deadline:
        return result | {"timed_out": True}
    try:
        process = subprocess.Popen(
            [spec["cmd"], *spec["args"]],
            cwd=spec.get("cd"), env=child_environment(spec["env"]),
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            bufsize=0, start_new_session=True,
        )
    except (OSError, ValueError) as exc:  # ValueError: a NUL in the prompt or a path.
        return result | {"error": str(exc)}
    lines: deque[str] = deque(maxlen=MAX_OUTPUT_LINES)
    try:
        how = _collect(process, lines, deadline, cancelled)
    except OSError as exc:
        how = f"could not read the CLI's output: {exc}"
    finally:
        _stop(process)
    return result | {
        "started": True, "timed_out": how == "timed_out",
        "exit_status": process.returncode if how == "done" else None,
        "output": list(lines), **({} if how in ("done", "timed_out") else {"error": how}),
    }


async def run(spec: Mapping[str, Any], *, timeout_s: float) -> dict[str, Any]:
    """Run one spec. Returns ``started``, ``timed_out``, ``exit_status`` and ``output`` lines.

    ``started`` is False only when no process was created, so a caller may
    safely try another host. No time left counts as not started. Raises only
    what cancels the caller, and only once the command is over.
    """
    deadline = time.monotonic() + timeout_s
    try:
        await asyncio.wait_for(_slot().acquire(), timeout=max(0.0, timeout_s))
    except asyncio.TimeoutError:
        return {"started": False, "timed_out": True, "exit_status": None, "output": []}
    cancelled = threading.Event()
    try:
        work = asyncio.ensure_future(asyncio.to_thread(_run_here, spec, deadline, cancelled))
        try:
            return await asyncio.shield(work)
        except asyncio.CancelledError:
            cancelled.set()
            while not work.done():  # However often this is cancelled meanwhile.
                with contextlib.suppress(asyncio.CancelledError):
                    await asyncio.wait({work})
            raise
    finally:
        _slot().release()
