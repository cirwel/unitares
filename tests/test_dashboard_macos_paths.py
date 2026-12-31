"""Lightweight macOS/APFS path-classification tests for /dashboard/redesign.

Exercises the exact inode-comparison rules in src.http_routes.dashboard_paths
without pulling in src.http_routes.access, src.dashboard_auth, or database
modules so the tests run directly inside the PR macos-platform allowlist.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from src.http_routes.dashboard_paths import classify_redesign_file

REDESIGN_BASE = Path(__file__).resolve().parents[1] / "dashboard" / "redesign"


@pytest.mark.parametrize("alias", [
    "auth/hub-authorize.html",
    "Auth/hub-authorize.html",
    "auth/Hub-Authorize.html",
    "auth/signin.html",
    "Auth/SignIn.html",
])
def test_auth_handler_page_case_aliases_are_refused(alias):
    if not (REDESIGN_BASE / alias).exists():
        pytest.skip("case-sensitive filesystem: the alias names no file")
    kind, _ = classify_redesign_file(alias, REDESIGN_BASE)
    assert kind == "auth_handler"


@pytest.mark.parametrize("rel,expected", [
    ("./snapshot.js", "authenticated_only"),
    ("auth//../snapshot.js", "invalid"),
    ("Snapshot.js", "authenticated_only"),
])
def test_snapshot_case_and_path_aliases_are_never_public(rel, expected):
    if not (REDESIGN_BASE / rel).exists():
        pytest.skip("case-sensitive filesystem: the alias names no file")
    kind, _ = classify_redesign_file(rel, REDESIGN_BASE)
    assert kind == expected
    assert kind != "public"


def test_uppercase_suffix_aliases_are_forbidden_not_public():
    for alias in ("auth/HUB-AUTHORIZE.HTML", "SNAPSHOT.JS"):
        if not (REDESIGN_BASE / alias).exists():
            pytest.skip("case-sensitive filesystem: the alias names no file")
        kind, _ = classify_redesign_file(alias, REDESIGN_BASE)
        assert kind == "forbidden_type"


def test_public_redesign_shell_classifies_as_public():
    kind, target = classify_redesign_file("app.html", REDESIGN_BASE)
    assert kind == "public"
    assert target == (REDESIGN_BASE / "app.html").resolve()
