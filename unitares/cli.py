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
    sys.path.insert(0, str(server_root()))
    from src.local_install import cli_main

    return cli_main()


def trial() -> int:
    sys.path.insert(0, str(server_root()))
    from src.trial_mcp import cli_main

    return cli_main()
