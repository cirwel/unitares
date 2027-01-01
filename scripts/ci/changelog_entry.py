#!/usr/bin/env python3
"""Fail a pull request that changes a shipped path without a changelog entry.

Entries used to be optional per pull request, so the release cut wrote the
missing ones: in v6.0.0 the releasing agent drafted 38 bullets from other pull
requests' bodies and diffs, the release's headline changes among them, and
declared 44 more `no-user-effect`. The agent that made a change knows what it
does and what it does not claim, and its reviewers see the entry beside the
diff, so this check asks for the entry on the pull request.

A pull request passes when one of these holds:

- it changes only internal paths (`changelog_coverage.is_internal`: tests, CI,
  contributor tooling, design and study documents), which the release cut
  also excludes;
- it adds an entry fragment, `docs/changelog.d/<section>-<slug>.md`;
- it adds or edits a fragment whose text cites its own number, `#N`, the way
  a follow-up joins the entry of the change it continues;
- it adds an exemption, `docs/changelog.d/exempt-<slug>.md`, whose body is
  `no-user-effect: <why>`, or `superseded #A: <why>` for a revert of #A
  merged since the base branch last changed VERSION, that deletes every
  fragment #A added. The claim sits in the diff, this check prints it beside the shipped
  paths it covers, and the release cut lists each one on a shipped path for
  the release review to rule on;
- its diff changes VERSION or PUBLISHED_VERSION (the release pull request,
  or the pin pull request promotion opens after it);
- it is a dependabot pull request, titled as one, whose bump the coverage
  gate excludes as inert;
- it was opened before this check landed on its base branch.

It runs only for a `pull_request` event; any other event is a quiet pass.

Usage:
    python scripts/ci/changelog_entry.py [--base origin/master]

Environment: PR_NUMBER, PR_TITLE, PR_AUTHOR and PR_CREATED_AT, set by
.github/workflows/release-seams.yml, and GITHUB_EVENT_NAME and
GITHUB_STEP_SUMMARY, set by GitHub Actions.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "dev"))
import changelog_assemble as assemble  # noqa: E402  (scripts/dev)
import changelog_coverage as coverage  # noqa: E402  (same directory)

REPO_ROOT = coverage.REPO_ROOT
FRAGMENT_DIR = "docs/changelog.d/"
DEPENDABOT = "dependabot[bot]"
THIS_CHECK = "scripts/ci/changelog_entry.py"
SHOWN_PATHS = 15


def _git(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(REPO_ROOT), *args],
                          capture_output=True, text=True, check=check)


def changes(base: str) -> list[tuple[str, str]]:
    """(status letter, path) for every path the pull request changed."""
    out = _git("diff", "--name-status", "--no-renames", base, "HEAD").stdout
    rows = []
    for line in out.splitlines():
        status, _, path = line.partition("\t")
        if path:
            rows.append((status[:1], path))
    return rows


def pr_renames(base: str) -> list[tuple[str, str]]:
    """(old, new) for each fragment the pull request moved with `git mv`."""
    out = _git("diff", "--name-status", f"--find-renames={assemble.RENAME_SIMILARITY}",
               base, "HEAD", "--", FRAGMENT_DIR).stdout
    return [(fields[1], fields[2]) for fields in (line.split("\t") for line in out.splitlines())
            if fields[0].startswith("R") and len(fields) == 3]


def fragment_changes(base: str) -> list[tuple[str, str]]:
    """(status, path) under docs/changelog.d/, exact renames detected.

    A fragment moved by `git mv` is an existing entry, as the assembler reads
    it (it credits the PR that first added the file), so it reports as `M`.
    Anything else with a new name, similar text included, is a new file, as
    the assembler also reads it.
    """
    out = _git("diff", "--name-status", f"--find-renames={assemble.RENAME_SIMILARITY}",
               base, "HEAD", "--", FRAGMENT_DIR).stdout
    rows = []
    for line in out.splitlines():
        fields = line.split("\t")
        status = fields[0][:1]
        if status == "R" and len(fields) == 3:
            rows.append(("M", fields[2]))
        elif len(fields) == 2:
            rows.append((status, fields[1]))
    return rows


def landed_at(base_ref: str) -> datetime | None:
    """When this check first landed on the base branch, or None if it has not."""
    out = _git("log", "--first-parent", "--reverse", "--diff-filter=A",
               "--format=%cI", base_ref, "--", THIS_CHECK, check=False).stdout
    first = out.splitlines()[0] if out.strip() else ""
    return datetime.fromisoformat(first) if first else None


def opened_at() -> datetime | None:
    value = os.environ.get("PR_CREATED_AT", "").strip()
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def unreleased_merge(number: int, base_ref: str) -> str | None:
    """The commit that merged #number onto `base_ref` after the base last changed
    VERSION, or None.

    The release pull request changes VERSION and its tag lands on that commit,
    so the last VERSION change marks the newest release, cut or tagged. With no
    VERSION history to measure from (a shallow or tagless checkout), nothing
    counts as unreleased: the revert needs an entry rather than passing open.
    """
    cut = _git("log", "-1", "--first-parent", "--format=%H", base_ref, "--", "VERSION",
               check=False).stdout.strip()
    if not cut:
        return None
    out = _git("log", "--first-parent", "--format=%H%x09%s", f"{cut}..{base_ref}",
               check=False).stdout
    for line in out.splitlines():
        sha, _, subject = line.partition("\t")
        match = coverage.MERGE_PR.match(subject) or coverage.TRAILING_PR.search(subject)
        if match and int(match.group(1)) == number:
            return sha
    return None


def fragments_of(number: int, base: str, base_ref: str) -> list[str]:
    """Fragments at HEAD, entries and exemptions alike, that #number wrote.

    Origins come from the base branch's history, where #number merged, so
    the answer is the same on GitHub's merge ref and on a branch head that
    merged the base. A fragment this PR moved is looked up by its old name.
    """
    out = _git("ls-tree", "-r", "--name-only", "HEAD", "--", FRAGMENT_DIR,
               check=False).stdout
    at_head = [path for path in out.splitlines() if not path.endswith("/README.md")]
    moved = {new: old for old, new in pr_renames(base)}
    on_base = {path: moved.get(path, path) for path in at_head}
    origins = assemble.fragment_origins(REPO_ROOT, sorted(set(on_base.values())), ref=base_ref)
    return sorted(path for path, name in on_base.items() if origins.get(name) == number)


def _summary(lines: list[str]) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as handle:
        handle.write("\n".join(["### Changelog entry", "", *lines, ""]) + "\n")


def _show(path: str) -> str:
    result = _git("show", f"HEAD:{path}", check=False)
    return result.stdout if result.returncode == 0 else ""


def _pass(message: str, detail: list[str] | None = None) -> int:
    print(f"[changelog-entry] {message}")
    for line in detail or []:
        print(f"  {line}")
    _summary([message, *(f"- {line}" for line in detail or [])])
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--base", default="origin/master",
                        help="the branch the pull request targets")
    args = parser.parse_args(argv)

    event = os.environ.get("GITHUB_EVENT_NAME")
    if event and event != "pull_request":
        print(f"[changelog-entry] {event} event, not a pull request — skipping")
        return 0

    merge_base = _git("merge-base", args.base, "HEAD", check=False)
    if merge_base.returncode != 0:
        print(f"[changelog-entry] cannot find a merge base with {args.base}; "
              "check out with fetch-depth: 0", file=sys.stderr)
        return 1
    base = merge_base.stdout.strip()

    landed, opened = landed_at(args.base), opened_at()
    if landed and opened and opened < landed:
        return _pass(f"opened {opened.isoformat()}, before this check landed "
                     f"({landed.isoformat()}) — exempt")

    rows = changes(base)
    paths = [path for _status, path in rows]
    if "VERSION" in paths or "PUBLISHED_VERSION" in paths:
        return _pass("the diff changes VERSION or PUBLISHED_VERSION: release "
                     "bookkeeping, which the release entry describes — exempt")

    title = os.environ.get("PR_TITLE", "")
    author = os.environ.get("PR_AUTHOR", "")
    held = None
    # Both tests, as the cut applies them: the author, which nobody else can
    # set, and a bump title, which the cut requires before it excludes one.
    if author == DEPENDABOT and coverage.DEPENDENCY_BUMP.match(title):
        held = coverage.bump_hold_reason_for(paths, title)
        if held is None:
            return _pass("dependabot bump the coverage gate excludes as inert — exempt")

    shipped = coverage.shipped_paths(paths)
    number = os.environ.get("PR_NUMBER", "").strip()
    cite = re.compile(rf"#{re.escape(number)}\b") if number.isdigit() else None
    entries: list[str] = []
    citing: list[str] = []
    claims: list[tuple[str, str]] = []
    problems: list[str] = []
    for status, path in fragment_changes(base):
        if status not in ("A", "M"):
            continue
        name = path[len(FRAGMENT_DIR):]
        match = assemble.FRAGMENT_NAME.match(name)
        if "/" in name or not match:
            continue
        section = match.group("section")
        if section == assemble.EXEMPT_SECTION:
            # Every exemption the PR adds or edits is checked, on an
            # internal-only PR too: the fold turns each into a gate line.
            parsed = assemble.parse_exemption(_show(path))
            if isinstance(parsed, str):
                problems.append(f"{path} is not a valid exemption: {parsed}")
                continue
            reason, supersedes, why = parsed
            text = f"{reason}{f' #{supersedes}' if supersedes else ''}: {why}"
            if supersedes:
                if unreleased_merge(supersedes, args.base) is None:
                    problems.append(
                        f"{path} declares #{supersedes} superseded, but #{supersedes} did "
                        "not merge after the last release: a revert of a released "
                        "change is a change users see, so it needs an entry")
                    continue
                kept = fragments_of(supersedes, base, args.base)
                if kept:
                    problems.append(
                        f"{path} declares #{supersedes} superseded, but its fragment "
                        f"{kept[0]} is still here; delete it in this pull request")
                    continue
            if status == "A":
                claims.append((path, text))
        elif section in assemble.SECTIONS:
            if status == "A":
                entries.append(path)
            elif cite and cite.search(coverage.HTML_COMMENT.sub("", _show(path))):
                citing.append(path)

    no_effect = [c for c in claims if c[1].startswith("no-user-effect")]
    if no_effect and (entries or citing):
        problems.append("the pull request both adds an entry and declares "
                        "no-user-effect; keep the one that is true")

    if not shipped:
        if problems:
            for problem in problems:
                print(f"[changelog-entry] {problem}", file=sys.stderr)
            _summary([f"- {problem}" for problem in problems])
            return 1
        return _pass("only internal paths changed (tests, CI, contributor tooling, "
                     "design and study documents) — no entry needed")

    if not problems and (entries or citing or claims):
        detail = [f"entry: {p}" for p in entries]
        detail += [f"cites #{number}: {p}" for p in citing]
        detail += [f"exemption: {text} ({p})" for p, text in claims]
        if claims and not (entries or citing):
            detail += [f"covers shipped path: {p}" for p in shipped[:SHOWN_PATHS]]
            if len(shipped) > SHOWN_PATHS:
                detail.append(f"... and {len(shipped) - SHOWN_PATHS} more")
        return _pass("changelog entry present", detail)

    ref = f"#{number}" if cite else "#N"
    print(f"[changelog-entry] this pull request changes {len(shipped)} shipped "
          "path(s) and adds no changelog entry:", file=sys.stderr)
    for path in shipped[:SHOWN_PATHS]:
        print(f"  {path}", file=sys.stderr)
    if len(shipped) > SHOWN_PATHS:
        print(f"  ... and {len(shipped) - SHOWN_PATHS} more", file=sys.stderr)
    if held:
        print(f"This dependabot bump is held to an entry: it {held}.", file=sys.stderr)
    for problem in problems:
        print(f"[changelog-entry] {problem}", file=sys.stderr)
    print(f"""
Add one new file, docs/changelog.d/<section>-<slug>.md, whose body is the entry
exactly as it will read in the changelog (docs/changelog.d/README.md). A
follow-up may instead add {ref} to the existing entry it continues.

If nothing a release user can observe changed, add
docs/changelog.d/exempt-<slug>.md containing one line:
    no-user-effect: <what changed, and why no operator, client, skill user or site reader can see it>
A revert of a change merged since the last release may declare
`superseded #A: <why>` instead, and deletes that change's entry. The release
review rules on every such claim against the diff.""", file=sys.stderr)
    _summary([f"Changes {len(shipped)} shipped path(s) with no changelog entry.",
              *(f"- {p}" for p in shipped[:SHOWN_PATHS]),
              *(f"- {problem}" for problem in problems),
              "", "See docs/changelog.d/README.md."])
    return 1


if __name__ == "__main__":
    sys.exit(main())
