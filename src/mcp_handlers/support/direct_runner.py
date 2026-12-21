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
import signal
from typing import Any, Mapping

ROUTE = "direct_runner"  # How consult names this route in an answer's record.
MAX_OUTPUT_LINES = 1000  # The orchestrator's default.
MAX_LINE_BYTES = 8 * 1024 * 1024
MAX_AT_ONCE = 3  # One council.
_REAP_GRACE_S = 5.0

# What a signed-in CLI needs. The rest of the server's environment (its
# database, tokens and settings) is none of the CLI's business.
_PASSED = frozenset({
    "HOME", "PATH", "USER", "LOGNAME", "SHELL", "TMPDIR", "LANG", "TERM",
    "CODEX_HOME", "CLAUDE_CONFIG_DIR", "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY",
    "http_proxy", "https_proxy", "no_proxy", "all_proxy",
})
_PASSED_PREFIXES = ("LC_", "XDG_")

_slots: asyncio.Semaphore | None = None
_slots_loop: asyncio.AbstractEventLoop | None = None


def runs_directly() -> bool:
    return os.environ.get("UNITARES_HOST_ADAPTER_DIRECT", "").strip() == "1"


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


def _belongs_to_another(pid: int) -> bool:
    """Whether the number of a command that has ended is in use again. The system
    does not reuse it while anything is left in the command's process group."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def _signal_all(pid: int, others: list[Any], number: int) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, number)
    for process in others:
        # psutil refuses to signal a pid that has since been reused.
        with contextlib.suppress(Exception):
            process.send_signal(number)


async def _end(process: asyncio.subprocess.Process) -> None:
    """Leave nothing running that can be traced to the command (see the top)."""
    if process.returncode is not None:
        if not _belongs_to_another(process.pid):
            _signal_all(process.pid, [], signal.SIGKILL)
        return
    others = _descendants(process.pid)
    _signal_all(process.pid, others, signal.SIGTERM)
    with contextlib.suppress(asyncio.TimeoutError):
        await asyncio.wait_for(process.wait(), timeout=_REAP_GRACE_S)
    _signal_all(process.pid, others + _descendants(process.pid), signal.SIGKILL)
    await process.wait()


async def run(spec: Mapping[str, Any], *, timeout_s: float) -> dict[str, Any]:
    """Run one spec. Returns ``started``, ``timed_out``, ``exit_status`` and ``output`` lines.

    ``started`` is False only when no process was created, so a caller may
    safely try another host. No time left counts as not started. Raises only what cancels the caller, after the
    command has been stopped.
    """
    deadline = asyncio.get_running_loop().time() + timeout_s
    try:
        await asyncio.wait_for(_slot().acquire(), timeout=max(0.0, timeout_s))
    except asyncio.TimeoutError:
        return {"started": False, "timed_out": True, "exit_status": None, "output": []}
    try:
        # A free slot is taken without waiting, even when no time is left.
        if asyncio.get_running_loop().time() >= deadline:
            return {"started": False, "timed_out": True, "exit_status": None, "output": []}
        try:
            process = await asyncio.create_subprocess_exec(
                spec["cmd"], *spec["args"],
                cwd=spec.get("cd"), env=child_environment(spec["env"]),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                start_new_session=True, limit=MAX_LINE_BYTES,
            )
        except OSError as exc:
            return {"started": False, "timed_out": False, "exit_status": None, "output": [], "error": str(exc)}

        lines: deque[str] = deque(maxlen=MAX_OUTPUT_LINES)

        async def finish() -> int:
            while True:
                try:
                    line = await process.stdout.readline()
                except ValueError:
                    raise RuntimeError(f"the CLI printed a line over {MAX_LINE_BYTES} bytes") from None
                if not line:
                    return await process.wait()
                lines.append(line.decode("utf-8", errors="replace").rstrip("\r\n"))

        timed_out = False
        error = None
        try:
            await asyncio.wait_for(finish(), timeout=max(0.0, deadline - asyncio.get_running_loop().time()))
        except asyncio.TimeoutError:
            timed_out = True
        except RuntimeError as exc:
            error = str(exc)
        finally:
            # Also on success and cancellation: a command may leave helpers in its group.
            await asyncio.shield(_end(process))
        return {
            "started": True, "timed_out": timed_out,
            "exit_status": None if timed_out else process.returncode,
            "output": list(lines), **({"error": error} if error else {}),
        }
    finally:
        _slot().release()
