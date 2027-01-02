"""Pure-stdlib path classification for /dashboard/redesign static files.

Split out of src/http_routes/dashboard.py so the macOS/APFS inode-alias gate
tests can import and exercise the real path rules without pulling in
src/http_routes/access.py, src/dashboard_auth.py, or database modules.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Iterable

# Files under dashboard/redesign/ that carry governance data rather than
# presentation, and are therefore served only to an authenticated caller.
#
# The test is the DATA CLASS, not the file extension. snapshot.js was gated
# first because a .js file under a public shell is what a "static assets are
# public" reading waves through; it was a real capture of the operator's fleet.
# Since 2026-09-27 it is a synthetic fixture, and it stays gated anyway: the
# gate costs nothing (app.html's same-origin <script src> carries the session
# cookie) and it keeps the rule simple if a capture is ever bundled again.
AUTHENTICATED_ONLY_FILES = frozenset({"snapshot.js"})
AUTH_HANDLER_PAGES = frozenset({"auth/signin.html", "auth/enroll.html", "auth/hub-authorize.html"})
ALLOWED_REDESIGN_SUFFIXES = (".html", ".css", ".js", ".md")


def same_file_as_any(target: Path, base: Path, names: Iterable[str]) -> bool:
    """Whether ``target`` is one of the named files under ``base``, by inode."""
    for name in names:
        try:
            if os.path.samefile(target, base / name):
                return True
        except OSError:
            continue
    return False


def classify_redesign_file(rel: str, base: Path) -> tuple[str, Path | None]:
    """Classify a requested /dashboard/redesign/ path under ``base``.

    Compares resolved inodes (os.path.samefile) so normalized paths and
    case-insensitive APFS aliases (e.g. ``Snapshot.js``, ``Auth/hub-authorize.html``)
    cannot bypass the auth-handler or authenticated-only gates.

    Returns one of:
      ("invalid", None)            — path traversal or leading slash (400)
      ("forbidden_type", None)     — disallowed file extension (403)
      ("not_found", None)          — escapes base or missing file (404)
      ("auth_handler", target)     — auth HTML served only via /auth handlers (404)
      ("authenticated_only", target) — gated data asset requiring auth (401 if anon)
      ("public", target)           — public dashboard shell/asset
    """
    rel = rel or "app.html"
    if ".." in rel or rel.startswith("/"):
        return ("invalid", None)
    if not rel.endswith(ALLOWED_REDESIGN_SUFFIXES):
        return ("forbidden_type", None)

    resolved_base = base.resolve()
    target = (resolved_base / rel).resolve()
    if not str(target).startswith(str(resolved_base) + os.sep) or not target.is_file():
        return ("not_found", None)
    if same_file_as_any(target, resolved_base, AUTH_HANDLER_PAGES):
        return ("auth_handler", target)
    if same_file_as_any(target, resolved_base, AUTHENTICATED_ONLY_FILES):
        return ("authenticated_only", target)
    return ("public", target)
