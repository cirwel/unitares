"""Which project directory a consult host may read, and what it may not.

``consult(project_dir=...)`` lets the claude and codex hosts read one project
instead of only the brief. The operator lists the projects in the inference
hosts file (``projects:``, see ``src/inference_config.py``). A caller's path is
accepted when, after ``realpath``, it is exactly a listed project or one of the
working copies that project's own git lists (``git worktree list``), so a
branch under review can be read where it is checked out. A parent, a
subdirectory or any other path is refused.

The server checks this before it sends anything, and the client the
orchestrator starts checks it again against the list its launch profile fixes.
Stdlib only: the clients load it by path under ``python -I``.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Sequence

#: Not readable inside the project: git's own directory (its configuration can
#: hold a token, its objects hold other branches), environment files, and the
#: local governance cache (it holds session proof).
DENIED_NAMES = (".git", ".unitares")
_GIT_TIMEOUT_S = 10


class ProjectRefusal(ValueError):
    """``reason`` is a closed code; the message never repeats the path."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


def _protected(part: str) -> bool:
    return part in DENIED_NAMES or part.startswith(".env") or part.endswith(".env")


def _working_copies(project: str) -> list[str]:
    """The project's checkouts, as its own git lists them; [] if git cannot say."""
    try:
        proc = subprocess.run(
            ["git", "-c", "core.fsmonitor=false", "-C", project,
             "worktree", "list", "--porcelain", "-z"],
            capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=_GIT_TIMEOUT_S,
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                 "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull},
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0:
        return []
    return [os.path.realpath(entry.removeprefix("worktree "))
            for entry in proc.stdout.split("\0") if entry.startswith("worktree ")]


def resolve_project_dir(raw: str, projects: Sequence[str]) -> tuple[str, str]:
    """(directory to read, the listed project it belongs to), both resolved."""
    if not projects:
        raise ProjectRefusal("project_reading_off",
                             "this server's operator has listed no project a host may read")
    if not isinstance(raw, str) or not os.path.isabs(raw) or "\0" in raw:
        raise ProjectRefusal("project_dir_not_absolute", "project_dir must be an absolute path")
    real = os.path.realpath(raw)
    if not os.path.isdir(real):
        raise ProjectRefusal("project_dir_missing", "project_dir is not a directory")
    # Both lanes deny paths by glob, so a directory name holding glob syntax
    # could make a deny rule miss.
    if any(ch in real for ch in "*?[]{}\\") or not real.isprintable():
        raise ProjectRefusal("project_dir_unsafe_name", "project_dir has a name the lanes cannot confine")
    if any(_protected(part) for part in real.split(os.sep)):
        raise ProjectRefusal("project_dir_protected", "project_dir is inside a protected directory")
    roots = [os.path.realpath(project) for project in projects]
    if real in roots:
        return real, real
    for root in roots:
        if real in _working_copies(root):
            return real, root
    raise ProjectRefusal(
        "project_not_listed",
        "project_dir is not a project the operator listed, nor a git working copy of one",
    )
