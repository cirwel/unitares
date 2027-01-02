"""Tests for ``scripts/dev/check_doc_word_budget.py``.

Each failure mode gets a fixture that breaks it, plus one test that the
committed tree passes. ``--lower`` is pinned to never raise an entry, because a
budget that can be regenerated upward is only a convention.
"""

from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "dev" / "check_doc_word_budget.py"

_SPEC = importlib.util.spec_from_file_location("check_doc_word_budget", SCRIPT)
mod = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(mod)


def _doc(root: Path, rel: str, words: int) -> str:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(" ".join(f"w{i}" for i in range(words)) + "\n", encoding="utf-8")
    return rel


def _budget(root: Path, entries: dict[str, int]) -> Path:
    path = root / mod.BUDGET_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("# header\n" + "".join(f"{n} {rel}\n" for rel, n in entries.items()), encoding="utf-8")
    return path


def test_committed_tree_is_within_budget() -> None:
    problems, _ = mod.check(REPO_ROOT)
    assert problems == []


def test_committed_budget_lists_the_front_door() -> None:
    _, budget = mod.read_budget(REPO_ROOT)
    for rel in ("README.md", "docs/PRODUCT_DEFINITION.md", "docs/public-site/index.md", "AGENTS.md"):
        assert rel in budget


def test_growth_past_budget_fails(tmp_path: Path) -> None:
    rel = _doc(tmp_path, "README.md", 11)
    _budget(tmp_path, {rel: 10})
    problems, _ = mod.check(tmp_path)
    assert len(problems) == 1 and "over its budget of 10 (+1)" in problems[0]


def test_shrinking_passes_with_a_lower_note(tmp_path: Path) -> None:
    rel = _doc(tmp_path, "README.md", 8)
    _budget(tmp_path, {rel: 10})
    problems, notes = mod.check(tmp_path)
    assert problems == [] and "--lower" in notes[0]


def test_stale_entry_fails(tmp_path: Path) -> None:
    _budget(tmp_path, {"gone.md": 10})
    problems, _ = mod.check(tmp_path)
    assert problems and "stale budget entry" in problems[0]


def test_missing_budget_file_fails(tmp_path: Path) -> None:
    problems, _ = mod.check(tmp_path)
    assert problems and "missing or empty" in problems[0]


def test_lower_never_raises(tmp_path: Path) -> None:
    small = _doc(tmp_path, "a.md", 5)
    big = _doc(tmp_path, "b.md", 50)
    path = _budget(tmp_path, {small: 10, big: 20})
    mod.lower(tmp_path)
    _, entries = mod.parse_budget(path.read_text(encoding="utf-8"))
    assert entries == {small: 5, big: 20}
    assert path.read_text(encoding="utf-8").startswith("# header\n")


def test_raised_entry_against_base_fails(tmp_path: Path) -> None:
    rel = _doc(tmp_path, "README.md", 10)
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    _budget(tmp_path, {rel: 10})
    git = ["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-qm", "base"], check=True)
    _budget(tmp_path, {rel: 12, _doc(tmp_path, "new.md", 3): 3})
    assert mod.main(["--root", str(tmp_path), "--base", "HEAD"]) == 1
    base = mod.read_base_budget(tmp_path, "HEAD")
    head = mod.read_budget(tmp_path)[1]
    assert mod.raised_entries(tmp_path, base, head) == [
        f"budget for {rel} raised from 10 to 12 words. Budgets only go down; cut the document instead."
    ]


def test_dropping_an_entry_for_an_existing_document_fails(tmp_path: Path) -> None:
    kept = _doc(tmp_path, "README.md", 10)
    dropped = _doc(tmp_path, "glossary.md", 10)
    gone = "moved.md"
    problems = mod.raised_entries(tmp_path, {kept: 10, dropped: 10, gone: 10}, {kept: 10})
    assert problems == [
        f"budget entry for {dropped} removed while the document still exists. "
        "Keep the entry; remove it only when the file is deleted or moved."
    ]


def _commit_base(root: Path, entries: dict[str, int]) -> None:
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    _budget(root, entries)
    git = ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-qm", "base"], check=True)


def test_new_entry_above_current_size_fails(tmp_path: Path) -> None:
    rel = _doc(tmp_path, "README.md", 10)
    _commit_base(tmp_path, {rel: 10})
    new = _doc(tmp_path, "docs/new.md", 50)
    _budget(tmp_path, {rel: 10, new: 5000})
    assert mod.main(["--root", str(tmp_path), "--base", "HEAD"]) == 1
    problems = mod.raised_entries(tmp_path, {rel: 10}, {rel: 10, new: 5000})
    assert problems == [
        f"new budget entry for {new} is 5000 words but the file has 50. List a new file at its current size."
    ]
    _budget(tmp_path, {rel: 10, new: 50})
    assert mod.main(["--root", str(tmp_path), "--base", "HEAD"]) == 0


def test_unresolvable_or_empty_base_fails(tmp_path: Path) -> None:
    rel = _doc(tmp_path, "README.md", 10)
    _commit_base(tmp_path, {rel: 10})
    _budget(tmp_path, {rel: 12})
    for ref in ("origin/does-not-exist", ""):
        assert mod.main(["--root", str(tmp_path), "--base", ref]) == 1


def test_base_without_a_budget_file_skips_the_comparison(tmp_path: Path) -> None:
    rel = _doc(tmp_path, "README.md", 10)
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    git = ["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-qm", "base"], check=True)
    _budget(tmp_path, {rel: 10})
    assert mod.read_base_budget(tmp_path, "HEAD") is None
    assert mod.main(["--root", str(tmp_path), "--base", "HEAD"]) == 0
