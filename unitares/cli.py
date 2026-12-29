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


def main() -> int:
    # Remote setup and diagnosis must never launch the local server, use
    # its credentials or inspect installed agents.
    args = sys.argv[1:]
    help_requested = "-h" in args or "--help" in args
    if (any(arg == "--remote" or arg.startswith("--remote=") for arg in args)
            or (help_requested and args[0] == "doctor")):
        from unitares.remote import remote_main

        return remote_main(args)

    if help_requested and (len(args) == 1 or args[0] == "connect"):
        print("Remote setup and diagnostics")
        print("  unitares connect --remote HOST [--apply]")
        print("  unitares doctor --remote HTTPS_MCP_URL [--with-token] [--json]\n")

    sys.path.insert(0, str(server_root()))
    from src.local_install import cli_main

    return cli_main()


def trial() -> int:
    sys.path.insert(0, str(server_root()))
    from src.trial_mcp import cli_main

    return cli_main()
