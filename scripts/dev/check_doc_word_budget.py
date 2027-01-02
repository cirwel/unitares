#!/usr/bin/env python3
"""Word-budget ratchet for the documents readers and agents open first.

Entry documents (the README, the product definition, the evidence ledger, the
manual's front page and similar) are read before anything else, and each one
had only ever grown: a qualification added beside every claim, never removed.
Pruning them took repeated effort because nothing stopped the next edit from
putting the words back.

The rule:

- Every file listed in the budget file may not grow past its recorded word
  count. Shrinking is allowed and expected.
- A listed file that no longer exists is a stale entry and fails.

With ``--base REF`` (CI passes the PR's diff base) the budget file itself is
checked against its version at REF: an entry may not be raised, or removed
while its document exists, so a PR cannot absorb its own growth by editing the
budget in the same change. A new entry must equal its file's current size. A
ref that does not resolve fails rather than skipping the comparison.

``--lower`` rewrites every entry down to its file's current count. It never
raises an entry.

Words are whitespace-separated tokens of the raw Markdown, so links, code and
tables count. This checks size only; what to cut stays with whoever edits.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
BUDGET_REL = Path("scripts") / "dev" / "doc_word_budget.txt"


def count_words(path: Path) -> int:
    return len(path.read_text(encoding="utf-8").split())


def parse_budget(text: str) -> tuple[list[str], dict[str, int]]:
    """Return (header comment lines, {repo-relative path: allowed words})."""
    header: list[str] = []
    entries: dict[str, int] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            if not entries:
                header.append(raw)
            continue
        count, _, rel = line.partition(" ")
        entries[rel.strip()] = int(count)
    return header, entries


def read_budget(root: Path) -> tuple[list[str], dict[str, int]]:
    path = root / BUDGET_REL
    if not path.is_file():
        return [], {}
    return parse_budget(path.read_text(encoding="utf-8"))


class BaseRefError(Exception):
    pass


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)


def read_base_budget(root: Path, ref: str) -> dict[str, int] | None:
    """The budget as of ``ref``, or None when the file did not exist there.

    Raises BaseRefError when ``ref`` is empty, does not resolve to a commit, or
    the file cannot be read, so a bad ref never passes as "nothing to compare".
    """
    if not ref.strip():
        raise BaseRefError("--base was given an empty ref")
    commit = _git(root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    if commit.returncode != 0:
        raise BaseRefError(f"--base {ref} does not resolve to a commit: {commit.stderr.strip() or 'unknown ref'}")
    sha = commit.stdout.strip()
    spec = f"{sha}:{BUDGET_REL.as_posix()}"
    if _git(root, "cat-file", "-e", spec).returncode != 0:
        return None
    shown = _git(root, "show", spec)
    if shown.returncode != 0:
        raise BaseRefError(f"could not read {BUDGET_REL.as_posix()} at {ref}: {shown.stderr.strip()}")
    return parse_budget(shown.stdout)[1]


def raised_entries(root: Path, base: dict[str, int], head: dict[str, int]) -> list[str]:
    """Entries raised, dropped while their document exists, or added above size."""
    problems = [
        f"budget for {rel} raised from {base[rel]} to {n} words. Budgets only go down; "
        "cut the document instead."
        for rel, n in sorted(head.items())
        if rel in base and n > base[rel]
    ]
    problems += [
        f"budget entry for {rel} removed while the document still exists. "
        "Keep the entry; remove it only when the file is deleted or moved."
        for rel in sorted(set(base) - set(head))
        if (root / rel).is_file()
    ]
    for rel in sorted(set(head) - set(base)):
        path = root / rel
        if path.is_file() and head[rel] > (n := count_words(path)):
            problems.append(
                f"new budget entry for {rel} is {head[rel]} words but the file has {n}. "
                "List a new file at its current size."
            )
    return problems


def check(root: Path) -> tuple[list[str], list[str]]:
    """Return (problems, notes)."""
    _, budget = read_budget(root)
    problems: list[str] = []
    notes: list[str] = []
    if not budget:
        problems.append(f"{BUDGET_REL.as_posix()} is missing or empty")
    for rel, allowed in sorted(budget.items()):
        path = root / rel
        if not path.is_file():
            problems.append(f"stale budget entry: {rel} does not exist. Remove it.")
            continue
        n = count_words(path)
        if n > allowed:
            problems.append(
                f"{rel} has {n} words, over its budget of {allowed} (+{n - allowed}). "
                "Cut as many words as you added: replace a restated qualification "
                "with a link to the document that owns it."
            )
        elif n < allowed:
            notes.append(
                f"{rel} shrank to {n} words (budget {allowed}); run "
                f"{Path(__file__).name} --lower to ratchet the budget down."
            )
    return problems, notes


def lower(root: Path) -> int:
    header, budget = read_budget(root)
    lowered = {
        rel: min(allowed, count_words(root / rel))
        for rel, allowed in budget.items()
        if (root / rel).is_file()
    }
    body = [f"{n} {rel}" for rel, n in sorted(lowered.items())]
    (root / BUDGET_REL).write_text("\n".join([*header, *body]) + "\n", encoding="utf-8")
    print(f"Budget rewritten: {len(lowered)} entr(ies); none raised.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=REPO_ROOT, help=argparse.SUPPRESS)
    parser.add_argument("--lower", action="store_true", help="lower every budget to current counts")
    parser.add_argument("--base", metavar="REF", help="also reject budgets raised relative to REF")
    args = parser.parse_args(argv)

    if args.lower:
        return lower(args.root)

    problems, notes = check(args.root)
    if args.base is not None:
        try:
            base = read_base_budget(args.root, args.base)
        except BaseRefError as exc:
            problems.append(str(exc))
        else:
            if base is None:
                notes.append(f"no budget file at {args.base}; skipping the raise comparison")
            else:
                problems.extend(raised_entries(args.root, base, read_budget(args.root)[1]))
    print("🔍 Entry-document word budgets...")
    for note in notes:
        print(f"⚠️  {note}")
    if problems:
        for problem in problems:
            print(f"  ❌ {problem}")
        print(f"\n❌ Word budgets: {len(problems)} problem(s)")
        return 1
    print("✅ Word budgets: every entry document is within its budget")
    return 0


if __name__ == "__main__":
    sys.exit(main())
