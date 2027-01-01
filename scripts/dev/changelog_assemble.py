#!/usr/bin/env python3
"""Fold `docs/changelog.d/` fragments into the `## [Unreleased]` section.

Every pull request used to add its entry at the top of the same `[Unreleased]`
subsection of `docs/CHANGELOG.md`, so each merge put every other open PR that
carried an entry into CONFLICTING. Resolving that conflict changed the blob of
a file in the PR's diff, which re-keyed its review (`scripts/dev/review_gate.py`)
and forced a fresh one, during which the next merge landed another entry.

A fragment is one new file per PR, `docs/changelog.d/<section>-<slug>.md`,
whose body is the entry exactly as it would appear in the changelog. Unique
names cannot conflict and a base merge never touches them, so review keys stay
stable. The release cut folds them in with this script, as its first step and
before the version header is written, so `scripts/ci/changelog_coverage.py`
keeps checking the assembled entry unchanged.

An exemption fragment, `docs/changelog.d/exempt-<slug>.md`, is a pull request's
claim that it changed nothing a release user can observe although it touched a
shipped path (`scripts/ci/changelog_entry.py`). Its body is one reason and one
sentence, `no-user-effect: <why>` or `superseded #N: <why>` for a revert of an
unreleased change. The fold writes it into the release entry as the
`<!-- changelog-coverage-exempt: #N reason -->` line the coverage gate reads,
with the sentence on a comment line below it, taking N from the commit that
added the file. It refuses to fold one whose pull request it cannot name.

Usage:
    python3 scripts/dev/changelog_assemble.py --check     # validate, exit 1 on a bad fragment
    python3 scripts/dev/changelog_assemble.py --preview   # print what would be folded in
    python3 scripts/dev/changelog_assemble.py             # fold in, then delete the fragments

`--root DIR` points every mode at another checkout (the tests use it).
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
FRAGMENT_DIR = Path("docs") / "changelog.d"
CHANGELOG = Path("docs") / "CHANGELOG.md"

# The fragment's `<section>` prefix -> the `### ` heading it lands under.
# The set is the Keep a Changelog headings plus the ones this changelog's
# release entries really use (Breaking, Documentation, Tests, Validation).
# The order is the one a new subsection is created in; it follows the recent
# entries, which put Fixed before Removed.
SECTIONS: dict[str, str] = {
    "breaking": "Breaking",
    "added": "Added",
    "changed": "Changed",
    "deprecated": "Deprecated",
    "fixed": "Fixed",
    "removed": "Removed",
    "security": "Security",
    "documentation": "Documentation",
    "tests": "Tests",
    "validation": "Validation",
}
SECTION_RANK = {heading: rank for rank, heading in enumerate(SECTIONS.values())}

# Files in the fragment directory that are not fragments.
NOT_FRAGMENTS = {"README.md"}

# `exempt-<slug>.md`: a declaration, not an entry. Reasons come from the
# coverage gate's closed set, less the two a pull request cannot declare for
# itself: release-chore (release bookkeeping, which the cut excludes by title
# and changelog_entry.py by its VERSION or PUBLISHED_VERSION change) and
# covered-elsewhere (a follow-up cites its number in the existing entry).
EXEMPT_SECTION = "exempt"
EXEMPTION = re.compile(r"^(no-user-effect|superseded #([1-9][0-9]*)):[ \t]+(\S.*)$", re.DOTALL)
MIN_REASON_CHARS = 20

FRAGMENT_NAME = re.compile(
    r"^(?P<section>[a-z]+)-(?P<slug>[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)\.md$"
)
HEADING_LINE = re.compile(r"^#{1,6}\s")
UNRELEASED = re.compile(r"^## \[Unreleased\][ \t]*$", re.MULTILINE)
NEXT_RELEASE = re.compile(r"^## \[", re.MULTILINE)
SUBSECTION = re.compile(r"^### (.+?)[ \t]*$")
TRAILING_PR = re.compile(r"\(#(\d+)\)$")
MERGE_PR = re.compile(r"^Merge pull request #(\d+)\b")
PR_REF = re.compile(r"#(\d+)")
HTML_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
# Only an exact rename (`git mv`) carries a fragment's PR to its new name.
RENAME_SIMILARITY = "100%"
NON_PROSE_CONTINUATION = re.compile(r"^\s*(?:```|~~~|[-*+]\s|\d+\.\s|<!--)")


@dataclass(frozen=True)
class Fragment:
    path: Path
    section: str  # the heading, e.g. "Added"
    body: str     # stripped of surrounding blank lines


@dataclass(frozen=True)
class Exemption:
    path: Path
    pr: int | None      # the pull request that added the file
    reason: str         # no-user-effect or superseded
    supersedes: int | None
    why: str            # one paragraph

    def lines(self) -> list[str]:
        """The release-entry lines; call only with `pr` known."""
        numbers = [self.supersedes, self.pr] if self.supersedes else [self.pr]
        refs = ", ".join(f"#{n}" for n in numbers)
        return [*(f"<!-- changelog-coverage-exempt: #{n} {self.reason} -->" for n in numbers),
                f"<!-- {refs}: {self.why} -->"]


def fragment_origins(root: Path, paths: list[str], ref: str = "HEAD") -> dict[str, int | None]:
    """For each fragment path, the PR that first added it (None when no commit
    that added it names a PR).

    Walks the first-parent history of the fragment directory newest first,
    with each merge shown against its first parent, and follows a file back
    only through an exact rename (`git mv`): 100% similarity, a delete and an
    add in one commit. A new file, even with text like an existing or deleted
    one, stays its own, and so does an entry rewritten under a new name.
    (`git log --follow` pairs a new file with an older one of similar text
    and names the older file's PR.) `changelog_entry.py` reads renames the
    same way. A file deleted before any add is found was written after the
    history walked (an uncommitted file reusing an old name), so it has none.
    """
    origins: dict[str, int | None] = {path: None for path in paths}
    if not paths or not (root / ".git").exists():
        return origins
    proc = subprocess.run(
        ["git", "-C", str(root), "log", "--first-parent", "--diff-merges=first-parent",
         f"--find-renames={RENAME_SIMILARITY}", "--name-status", "--format=%x00%s",
         ref, "--", FRAGMENT_DIR.as_posix()],
        capture_output=True, text=True,
    )
    if proc.returncode != 0:
        return origins
    tracked = {path: path for path in paths}  # current path -> name in older history
    for block in proc.stdout.split("\0")[1:]:
        if not tracked:
            break
        subject, _, changes = block.partition("\n")
        added: set[str] = set()
        deleted: set[str] = set()
        renamed: dict[str, str] = {}  # new name -> old name, within this commit
        for line in changes.splitlines():
            fields = line.split("\t")
            if fields[0].startswith("A") and len(fields) == 2:
                added.add(fields[1])
            elif fields[0].startswith("D") and len(fields) == 2:
                deleted.add(fields[1])
            elif fields[0].startswith("R") and len(fields) == 3:
                renamed[fields[2]] = fields[1]
                deleted.add(fields[1])
        # Decide each file from the commit's state as a whole: a rename into a
        # name wins over an add of the name it left.
        for current, name in list(tracked.items()):
            if name in renamed:
                tracked[current] = renamed[name]
            elif name in added:
                match = MERGE_PR.match(subject) or TRAILING_PR.search(subject)
                origins[current] = int(match.group(1)) if match else None
                del tracked[current]
            elif name in deleted:
                del tracked[current]
    return origins


def _origin_pr(root: Path, rel: str) -> int | None:
    return fragment_origins(root, [rel])[rel]


def _attach_pr(body: str, pr: int | None) -> str:
    """Append the introducing PR number to the first bullet's prose paragraph."""
    if pr is None:
        return body
    # Only prose cites: the coverage gate ignores numbers inside comments.
    cited = {int(n) for n in PR_REF.findall(HTML_COMMENT.sub("", body))}
    if pr in cited:
        return body
    lines = body.splitlines()
    idx = 0
    while idx + 1 < len(lines):
        nxt = lines[idx + 1]
        if not nxt.strip() or nxt.startswith("- ") or NON_PROSE_CONTINUATION.match(nxt):
            break
        idx += 1
    target = lines[idx]
    suffix = f" (#{pr})"
    if target.endswith((".", ":")):
        lines[idx] = f"{target[:-1]}{suffix}{target[-1]}"
    else:
        lines[idx] = f"{target}{suffix}"
    return "\n".join(lines)


def fragment_paths(root: Path) -> list[Path]:
    """Every file under the fragment directory except its README, sorted.

    Recursive on purpose: a file in a subdirectory (a nested
    `<section>/<slug>.md` layout, say) is not a valid fragment, and a shallow
    scan would report it as nothing at all, so it would never ship.
    """
    directory = root / FRAGMENT_DIR
    if not directory.is_dir():
        return []
    return sorted(p for p in directory.rglob("*")
                  if p.is_file() and p.relative_to(directory).as_posix() not in NOT_FRAGMENTS)


def parse_exemption(text: str) -> tuple[str, int | None, str] | str:
    """(reason, superseded PR or None, sentence) from an exemption body, or
    the complaint. `changelog_entry.py` applies the same rules on the PR."""
    text = " ".join(text.split())
    match = EXEMPTION.match(text)
    if not match:
        return ("an exemption's body is `no-user-effect: <why>` or "
                "`superseded #N: <why>`, one reason and one sentence")
    reason, supersedes, why = match.group(1), match.group(2), match.group(3)
    if len(why) < MIN_REASON_CHARS:
        return "say in a sentence what changed and why no release user can observe it"
    if "--" in why:
        return ("the sentence may not contain `--`, which would end the HTML "
                "comment it is folded into")
    return reason.split(" ")[0], int(supersedes) if supersedes else None, why


def _exemption(root: Path, path: Path, rel: str, problems: list[str]) -> Exemption | None:
    parsed = parse_exemption(path.read_text(encoding="utf-8"))
    if isinstance(parsed, str):
        problems.append(f"{rel}: {parsed}")
        return None
    reason, supersedes, why = parsed
    return Exemption(path, _origin_pr(root, rel), reason, supersedes, why)


def load_all(root: Path) -> tuple[list[Fragment], list[Exemption], list[str]]:
    """(entries, exemptions, problems). Any problem means nothing may be folded in."""
    fragments: list[Fragment] = []
    exemptions: list[Exemption] = []
    problems: list[str] = []
    for path in fragment_paths(root):
        rel = path.relative_to(root).as_posix()
        if path.parent != root / FRAGMENT_DIR:
            problems.append(
                f"{rel}: fragments live directly in {FRAGMENT_DIR.as_posix()}/, "
                "not in a subdirectory")
            continue
        match = FRAGMENT_NAME.match(path.name)
        if not match:
            problems.append(
                f"{rel}: name must be <section>-<slug>.md, lowercase letters, "
                "digits and hyphens")
            continue
        section = match.group("section")
        if section == EXEMPT_SECTION:
            exemption = _exemption(root, path, rel, problems)
            if exemption:
                exemptions.append(exemption)
            continue
        if section not in SECTIONS:
            problems.append(
                f"{rel}: unknown section {section!r}; use one of: "
                + ", ".join([*SECTIONS, EXEMPT_SECTION]))
            continue
        body = path.read_text(encoding="utf-8").strip("\n").rstrip()
        if not body.strip():
            problems.append(f"{rel}: empty fragment")
            continue
        if not body.startswith("- "):
            problems.append(
                f"{rel}: the body must be the changelog entry itself, a "
                "markdown bullet starting with '- '")
            continue
        headings = [line for line in body.splitlines() if HEADING_LINE.match(line)]
        if headings:
            problems.append(
                f"{rel}: a fragment may not contain a heading ({headings[0]!r}); "
                "the file name chooses the section")
            continue
        body = _attach_pr(body, _origin_pr(root, rel))
        fragments.append(Fragment(path, SECTIONS[section], body))
    return fragments, exemptions, problems


def load(root: Path) -> tuple[list[Fragment], list[str]]:
    """(valid entry fragments, problems); exemptions are validated, not returned."""
    fragments, _exemptions, problems = load_all(root)
    return fragments, problems


def grouped(fragments: list[Fragment]) -> dict[str, list[Fragment]]:
    """Section heading -> fragments, sections in SECTIONS order, fragments by name."""
    groups: dict[str, list[Fragment]] = {}
    for heading in SECTIONS.values():
        members = sorted((f for f in fragments if f.section == heading),
                         key=lambda f: f.path.name)
        if members:
            groups[heading] = members
    return groups


def _unreleased_bounds(lines: list[str]) -> tuple[int, int]:
    """(index of the `## [Unreleased]` line, index one past its last content line).

    The section runs to the next `## [` heading; trailing blank lines and `---`
    rules before that heading belong to the separator, not to the section.
    """
    start = next((i for i, line in enumerate(lines)
                  if UNRELEASED.match(line.rstrip("\n"))), None)
    if start is None:
        raise ValueError("docs/CHANGELOG.md has no `## [Unreleased]` section")
    end = next((i for i in range(start + 1, len(lines))
                if NEXT_RELEASE.match(lines[i])), len(lines))
    while end > start + 1 and lines[end - 1].strip() in ("", "---"):
        end -= 1
    return start, end


def assemble_text(text: str, fragments: list[Fragment],
                  exemptions: list[Exemption] | None = None) -> str:
    """The changelog with every fragment folded into `## [Unreleased]`.

    A fragment joins the top of its existing subsection, matching the newest-
    first convention of the hand-written entries; fragments folded together
    are ordered by file name so the result does not depend on directory order.
    An absent subsection is created in SECTIONS order relative to the ones the
    section already has.
    """
    lines = text.splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"

    for heading, members in grouped(fragments).items():
        start, end = _unreleased_bounds(lines)
        block = [line + "\n" for member in members for line in member.body.splitlines()]

        existing = None
        for i in range(start + 1, end):
            match = SUBSECTION.match(lines[i].rstrip("\n"))
            if match and match.group(1) == heading:
                existing = i
                break

        if existing is not None:
            insert_at = existing + 1
            if insert_at < end and lines[insert_at].strip() == "":
                insert_at += 1  # keep the blank line a heading already has
            lines[insert_at:insert_at] = block
            continue

        # Create the subsection before the first existing one that ranks after
        # it, or at the end of the section when none does.
        rank = SECTION_RANK[heading]
        insert_at = end
        for i in range(start + 1, end):
            match = SUBSECTION.match(lines[i].rstrip("\n"))
            if match and SECTION_RANK.get(match.group(1), -1) > rank:
                insert_at = i
                break
        if insert_at == end:
            new = ["\n", f"### {heading}\n", *block]
        else:
            new = [f"### {heading}\n", *block, "\n"]
        lines[insert_at:insert_at] = new

    if exemptions:
        start, end = _unreleased_bounds(lines)
        block = [line + "\n"
                 for exemption in sorted(exemptions, key=lambda e: e.path.name)
                 for line in exemption.lines()]
        if lines[end - 1].strip():
            block.insert(0, "\n")
        lines[end:end] = block

    return "".join(lines)


def _print_problems(problems: list[str]) -> None:
    print(f"[changelog-assemble] {len(problems)} invalid fragment(s):", file=sys.stderr)
    for problem in problems:
        print(f"  {problem}", file=sys.stderr)
    print("See docs/changelog.d/README.md for the format.", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true",
                      help="validate fragment names, sections and bodies")
    mode.add_argument("--preview", action="store_true",
                      help="print what would be folded in; change nothing")
    parser.add_argument("--root", type=Path, default=REPO_ROOT,
                        help="checkout to operate on (default: this one)")
    args = parser.parse_args(argv)
    root = args.root.resolve()

    fragments, exemptions, problems = load_all(root)
    if problems:
        _print_problems(problems)
        return 1

    if args.check:
        also = f" and {len(exemptions)} exemption(s)" if exemptions else ""
        print(f"[changelog-assemble] {len(fragments)} fragment(s){also}, all valid")
        return 0

    if not fragments and not exemptions:
        print("[changelog-assemble] no fragments to fold in")
        return 0

    if args.preview:
        for heading, members in grouped(fragments).items():
            print(f"### {heading}")
            for member in members:
                print(f"<!-- {member.path.relative_to(root).as_posix()} -->")
                print(member.body)
            print()
        for exemption in sorted(exemptions, key=lambda e: e.path.name):
            print(f"<!-- {exemption.path.relative_to(root).as_posix()} -->")
            if exemption.pr is None:
                print(f"(pull request unknown until merged) {exemption.reason}: {exemption.why}")
            else:
                print("\n".join(exemption.lines()))
        return 0

    unnamed = [e for e in exemptions if e.pr is None]
    if unnamed:
        _print_problems([
            f"{e.path.relative_to(root).as_posix()}: no first-parent commit that "
            "added it names a pull request, so its exemption line cannot be "
            "written; fold in a checkout where it is merged" for e in unnamed])
        return 1

    changelog = root / CHANGELOG
    try:
        updated = assemble_text(changelog.read_text(encoding="utf-8"), fragments, exemptions)
    except ValueError as error:
        print(f"[changelog-assemble] {error}", file=sys.stderr)
        return 1
    changelog.write_text(updated, encoding="utf-8")
    for member in [*fragments, *exemptions]:
        member.path.unlink()
    print(f"[changelog-assemble] folded {len(fragments)} fragment(s) and "
          f"{len(exemptions)} exemption(s) into `## [Unreleased]` and deleted "
          f"them; stage the changelog and the deletions together")
    return 0


if __name__ == "__main__":
    sys.exit(main())
