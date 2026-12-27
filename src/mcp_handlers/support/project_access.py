"""Which project directory a consult host may read, and what it may not.

``consult(project_dir=...)`` lets the claude and codex hosts read one project
instead of only the brief. The operator lists the projects in the inference
hosts file (``projects:``, see ``src/inference_config.py``). A caller's path is
accepted when, after ``realpath``, it is exactly a listed project or a git
working copy of one (it and the project's git name each other), so a branch
under review can be read where it is checked out. A parent, a subdirectory or
any other path is refused.

The server checks this before it sends anything, and the client the
orchestrator starts checks it again against the list its launch profile fixes.
Stdlib only: the clients load it by path under ``python -I``.
"""

from __future__ import annotations

import os
from collections.abc import Sequence

#: Not readable inside the project: git's own directory (its configuration can
#: hold a token, its objects hold other branches), environment files, and the
#: local governance cache (it holds session proof).
DENIED_NAMES = (".git", ".unitares")
_POINTER_BYTES = 4096
#: What every git store holds, whatever its directory is called.
_STORE_ENTRIES = {"HEAD", "objects", "refs"}


class ProjectRefusal(ValueError):
    """``reason`` is a closed code; the message never repeats the path."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


def _protected(part: str) -> bool:
    return part in DENIED_NAMES or part.startswith(".env") or part.endswith(".env")


def _pointer(path: str, prefix: str = "") -> str | None:
    """The path a one-line git pointer file names, resolved, or None."""
    try:
        if os.path.islink(path) or not os.path.isfile(path):
            return None
        with open(path, encoding="utf-8") as handle:
            text = handle.read(_POINTER_BYTES + 1)
    except (OSError, ValueError):
        return None
    line = text.strip()
    target = line.removeprefix(prefix).strip()
    if (len(text) > _POINTER_BYTES or not line.startswith(prefix) or not target
            or len(line.splitlines()) != 1 or "\0" in line):
        return None
    return os.path.realpath(os.path.join(os.path.dirname(path), target))


def _git_store(checkout: str) -> tuple[str | None, bool]:
    """(the checkout's shared git directory, whether it is a linked working
    copy), read from its own ``.git``."""
    dot_git = os.path.join(checkout, ".git")
    if os.path.isdir(dot_git):
        return os.path.realpath(dot_git), False
    entry = _pointer(dot_git, "gitdir:")
    if entry is None or not os.path.isdir(entry):
        return None, False
    shared = _pointer(os.path.join(entry, "commondir"))
    return shared or entry, shared is not None


def _exposes_store(real: str) -> bool:
    """Whether any directory a host could read is a git store.

    The lanes block git data by the name ``.git``. A bare repository or a
    ``--separate-git-dir`` store, here or in a nested checkout, has another
    name, so it is recognised by what git keeps in it.
    """
    pending = [real]
    while pending:
        directory = pending.pop()
        names, inner = set(), []
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    names.add(entry.name)
                    if entry.is_dir(follow_symlinks=False) and not _protected(entry.name):
                        inner.append(entry.path)
        except OSError:
            continue  # a host runs as the same user and cannot read it either
        if _STORE_ENTRIES <= names:
            return True
        pending += inner
    return False


def _is_working_copy(real: str, project: str) -> bool:
    """Whether ``real`` and the project's git point at each other.

    ``git worktree list`` is not enough: it also lists entries whose directory
    was removed, so whatever later stood at that path would be accepted.
    """
    store, linked = _git_store(project)
    entry = _pointer(os.path.join(real, ".git"), "gitdir:")
    # Listing one linked working copy does not list its siblings.
    if store is None or linked or entry is None:
        return False
    return (os.path.dirname(entry) == os.path.join(store, "worktrees")
            and _pointer(os.path.join(entry, "gitdir")) == os.path.join(real, ".git")
            and _pointer(os.path.join(entry, "commondir")) == store)


def _holds_home(real: str) -> bool:
    return os.path.commonpath([real, os.path.realpath(os.path.expanduser("~"))]) == real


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
    if not _holds_home(real):
        found = real if real in roots and _git_store(real)[0] else next(
            (root for root in roots if _is_working_copy(real, root)), None)
        if found and _exposes_store(real):
            raise ProjectRefusal("project_dir_protected",
                                 "project_dir contains git data under another name than .git")
        if found:
            return real, found
    raise ProjectRefusal(
        "project_not_listed",
        "project_dir is not a project the operator listed, nor a git working copy of one",
    )
