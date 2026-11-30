"""Regression guard keeping private UNITARES vocabulary off front-door docs.

Root README front-door sections (everything above `## How it fits together`),
the standalone PyPI package page (`agents/sdk/README.md`), and `docs/public-site/`
must not require readers to know internal UNITARES instrument terminology
before understanding what the project or package does.
"""

from __future__ import annotations

import re
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parent.parent

PRIVATE_VOCAB_RE = re.compile(
    r"\b("
    r"eisv|basins?|coherence|propriocept\w*|dialectic|cirs|ode_fallback|void"
    r")\b",
    re.IGNORECASE,
)


def _find_private_vocab_hits(text: str) -> list[tuple[int, str, str]]:
    hits: list[tuple[int, str, str]] = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        match = PRIVATE_VOCAB_RE.search(line)
        if match:
            hits.append((line_no, match.group(0), line.strip()))
    return hits


def test_root_readme_front_door_has_zero_private_vocabulary() -> None:
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    marker = "## How it fits together"
    assert marker in readme, f"Expected section {marker!r} in README.md"
    front_door, _ = readme.split(marker, 1)
    hits = _find_private_vocab_hits(front_door)
    assert hits == [], (
        "Root README front door (above '## How it fits together') leaked "
        f"private vocabulary: {hits}"
    )


def test_sdk_pypi_readme_has_zero_private_vocabulary() -> None:
    sdk_readme = (REPO_ROOT / "agents" / "sdk" / "README.md").read_text(
        encoding="utf-8"
    )
    hits = _find_private_vocab_hits(sdk_readme)
    assert hits == [], (
        f"PyPI README (agents/sdk/README.md) leaked private vocabulary: {hits}"
    )


def test_public_site_templates_have_zero_private_vocabulary() -> None:
    public_site = REPO_ROOT / "docs" / "public-site"
    files = sorted(p for p in public_site.iterdir() if p.is_file())
    assert files, "Expected docs/public-site files to exist"
    leaks: dict[str, list[tuple[int, str, str]]] = {}
    for path in files:
        hits = _find_private_vocab_hits(path.read_text(encoding="utf-8"))
        if hits:
            leaks[str(path.relative_to(REPO_ROOT))] = hits
    assert leaks == {}, f"docs/public-site leaked private vocabulary: {leaks}"
