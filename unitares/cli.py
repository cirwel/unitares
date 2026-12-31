"""The installed commands.

The server's own packages have general names (``src``, ``config``), so the wheel
keeps them in ``unitares/_server`` where they cannot meet anyone else's
(``setup.py`` moves them there). Only these commands put that folder on the path.
In a checkout there is no such folder, and the repository root takes its place.
"""

from __future__ import annotations

from pathlib import Path
import sys


def server_root() -> Path:
    here = Path(__file__).resolve().parent
    inside = here / "_server"
    return inside if inside.is_dir() else here.parent


def _run_remote(args: list[str]) -> int:
    from unitares.remote import remote_main

    return remote_main(args)


def main() -> int:
    # Remote setup and diagnosis must never launch the local server, use
    # its credentials or inspect installed agents.
    args = sys.argv[1:]
    doctor = args[:1] == ["doctor"]
    remote = any(arg == "--remote" or arg.startswith("--remote=") for arg in args)
    if remote or "--caddy" in args or (doctor and "--with-token" in args):
        return _run_remote(args)

    sys.path.insert(0, str(server_root()))
    from src import local_install

    # Builds without a local doctor should show the remote parser's
    # missing-target error and the same usage as 'doctor --help'.
    if doctor and not callable(getattr(local_install, "doctor", None)):
        return _run_remote(args)

    help_requested = "-h" in args or "--help" in args
    if help_requested and (len(args) == 1 or args[0] in ("connect", "doctor")):
        print("Remote setup and diagnostics")
        print("  unitares connect --remote HOST [--caddy] [--apply]")
        print("  unitares doctor --remote HTTPS_MCP_URL [--with-token] [--json]\n")

    return local_install.cli_main()


def trial() -> int:
    sys.path.insert(0, str(server_root()))
    from src.trial_mcp import cli_main

    return cli_main()
