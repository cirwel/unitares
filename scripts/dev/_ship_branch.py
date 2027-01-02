"""Resolve a branch namespace for ship.sh. This never assigns an agent or model."""

import os
import subprocess
import sys
from pathlib import Path


PREFIXES = Path(__file__).with_name("agent_branch_prefixes.txt").read_text().splitlines()


def visible_client(pid: int, processes: dict[int, tuple[int, str]]) -> str | None:
    """Walk through shells only. An unknown launcher may itself be the writer."""
    seen = set()
    while pid > 1 and pid in processes and pid not in seen:
        seen.add(pid)
        pid, name = processes[pid]
        if name.startswith("muse-bin-"):
            name = "muse"
        if name in PREFIXES:
            return name
        if name not in {"bash", "sh", "zsh", "dash", "fish", "env"}:
            break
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
            table[int(fields[0])] = int(fields[1]), Path(fields[2]).name
    return table


def branch_prefix(client: str | None, override: str | None) -> str:
    prefix = client if override is None else override
    if prefix not in PREFIXES:
        raise ValueError("Cannot select a client for the new branch. Set UNITARES_SHIP_AGENT "
                         "to the writing client's prefix (" + ", ".join(PREFIXES) + ").")
    # Some launchers support more than one branch convention.
    aliases = {"agy": {"antigravity", "gemini"}, "antigravity": {"agy", "gemini"}, "cursor": {"grok"}}
    if client and prefix != client and prefix not in aliases.get(client, ()):
        raise ValueError(f"UNITARES_SHIP_AGENT conflicts with the visible client {client}. "
                         "Unset it or correct the prefix before shipping.")
    return prefix


if __name__ == "__main__":
    try:
        print(branch_prefix(visible_client(os.getppid(), processes()), os.environ.get("UNITARES_SHIP_AGENT")))
    except ValueError as exc:
        print(f"[ship] {exc}", file=sys.stderr)
        sys.exit(2)
