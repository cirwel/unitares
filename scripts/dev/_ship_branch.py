"""Resolve a branch namespace for ship.sh. This never assigns an agent or model."""

import os
import subprocess
import sys
from pathlib import Path


PREFIXES = Path(__file__).with_name("agent_branch_prefixes.txt").read_text().splitlines()
CLIENT_NAMES = {
    "Cursor": "cursor", "cursor-agent": "cursor", "Antigravity": "antigravity",
    "T3 Code": "t3", "T3 Code (Nightly)": "t3",
}


def executable_name(comm: str) -> str:
    path = Path(comm)
    # Grok uses a bundled Node runtime. An arbitrary Node process may itself
    # be a different client and must still stop the ancestor walk.
    if path.match(".grok/runtime/*/node/bin/node"):
        return "grok"
    return CLIENT_NAMES.get(path.name, path.name)


def visible_client(pid: int, processes: dict[int, tuple[int, str]], wrapper_pid: str = "") -> str | None:
    """Skip shells and the calling closeout wrapper. Other launchers may be the writer."""
    seen = set()
    while pid > 1 and pid in processes and pid not in seen:
        seen.add(pid)
        parent, name = processes[pid]
        if name.startswith("muse-bin-"):
            name = "muse"
        if name in PREFIXES:
            return name
        if str(pid) == wrapper_pid and name.lower().startswith("python"):
            wrapper_pid = ""
        # Login shells can appear in ps as "-zsh". Keep unknown launchers opaque.
        elif name != "env" and name.removeprefix("-") not in {"bash", "sh", "zsh", "dash", "fish"}:
            break
        pid = parent
    return None


def processes() -> dict[int, tuple[int, str]]:
    # Executable names only. A nested agent can inherit the outer session's
    # CLAUDECODE or CODEX_SESSION_ID even when only one of those is set.
    try:
        rows = subprocess.run(
            ["ps", "-A", "-o", "pid=,ppid=,comm="],
            capture_output=True, text=True, check=True, timeout=3,
        ).stdout.splitlines()
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return {}
    table = {}
    for row in rows:
        fields = row.split(None, 2)
        if len(fields) == 3 and fields[0].isdigit() and fields[1].isdigit():
            table[int(fields[0])] = int(fields[1]), executable_name(fields[2])
    return table


def branch_prefix(client: str | None, override: str | None) -> str:
    prefix = override or client
    if prefix not in PREFIXES:
        raise ValueError("Cannot select a client for the new branch. Set UNITARES_SHIP_AGENT "
                         "to the writing client's prefix (" + ", ".join(PREFIXES) + ").")
    # Some launchers support more than one branch convention.
    aliases = {"agy": {"antigravity", "gemini"}, "antigravity": {"agy", "gemini"}, "cursor": {"grok"}}
    # T3 can launch any registered writer. Prefer a nearer client when seen.
    if client and client != "t3" and prefix != client and prefix not in aliases.get(client, ()):
        raise ValueError(f"UNITARES_SHIP_AGENT conflicts with the visible client {client}. "
                         "Unset it or correct the prefix before shipping.")
    return prefix


if __name__ == "__main__":
    try:
        client = visible_client(os.getppid(), processes(), os.environ.get("_UNITARES_SHIP_WRAPPER_PID", ""))
        print(branch_prefix(client, os.environ.get("UNITARES_SHIP_AGENT")))
    except ValueError as exc:
        print(f"[ship] {exc}", file=sys.stderr)
        sys.exit(2)
