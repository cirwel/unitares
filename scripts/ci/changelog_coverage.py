#!/usr/bin/env python3
"""Fail a release PR whose changelog entry does not cover the merge range.

`docs/releases/2.18.0-errata.md` exists because the 2.18.0 entry "omitted two
merged changes and conflated several citations", and that was only discoverable
after the tag was public and immutable. The 2.19.0 entry repeated it at larger
scale: 88 of 133 merged pull requests cited on the first pass.

Neither was carelessness. The entry is hand-curated from a range the author did
not personally live through -- 155 commits over nine days for 2.19.0 -- so
under-coverage is the expected output of the method, not an accident of it.
Nothing compared the entry against the range, so nothing reported it. This is
that comparison.

It runs only on a release: a tree whose VERSION has no corresponding tag yet.
Once `v<VERSION>` exists the same tree is a normal post-release state and the
check stands down, so ordinary PRs never pay for it.

Entries now arrive as fragments under `docs/changelog.d/` and are folded into
the changelog by `scripts/dev/changelog_assemble.py` as the first step of the
release cut. A release tree that still holds a fragment forgot that step: the
fragment's entry is not in the release entry this script reads, so the tree
fails here whatever the citation count says.

Escape hatch, because a real release will have deliberate omissions (the
release PR itself, internal workflow notes): an HTML comment inside the entry,

    <!-- changelog-coverage-exempt: 1788, 1789 -->

Exemptions are listed in the diff, in the file the release ships, next to the
entry they justify -- which is the point. A silent allowance would reproduce
the failure one layer up.

Some shapes are excluded without a declaration, and each is counted and
printed so the exclusion is visible: the release's own `chore(release)`
bookkeeping, which cannot cite itself, and a dependabot `build(deps)` /
`build(deps-dev)` bump that the merge itself proves inert (see
DEPENDENCY_BUMP below: nothing but manifests, lockfiles, digests and action
pins in the diff, and no major move of a runtime pin). A bump that fails that
proof, and any other `build:` subject, is an ordinary change and must be
cited or declared. A third shape is excluded the same way: a change whose
diff touches only internal paths (INTERNAL_PREFIXES: tests, CI, contributor
tooling, design and study documents), which no release user can observe.
Every other path counts as shipped, so an unlisted path is held to a citation.

The denominator comes from `git log --first-parent`, matching either a squash
subject's trailing `(#N)` or a merge commit's `Merge pull request #N`. The first
version of this script used `git log --no-merges` and the trailing form only.
That silently dropped every pull request merged as a merge commit: thirteen of
them in v2.19.0, and *all twenty-one* in v2.18.0, where the method was 100%
merge commits. The gate reported "covers 131/131" on an entry missing thirteen
merges, and that ratio was copied onto the immutable release page as
"cites 133 of the 134 merged pull requests". See docs/releases/2.19.0-errata.md.

This still cannot see a rebase merge or a direct push, whose commits carry no
reference at all. So it does not assume: it counts first-parent commits, counts
the ones it could attribute, and **fails when any are unattributed** rather than
quietly measuring a smaller set. A denominator a merge-method choice can shrink
is not a denominator.

For the same reason it prints provenance, not a ratio. A bare "133/134" is a
claim, and a claim from a method that cannot vouch for its own denominator will
be quoted somewhere immutable. It was.

Usage:
    python scripts/ci/changelog_coverage.py            # check, exit 1 on gaps
    python scripts/ci/changelog_coverage.py --list     # report, always exit 0
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
CHANGELOG = REPO_ROOT / "docs" / "CHANGELOG.md"
VERSION_FILE = REPO_ROOT / "VERSION"
FRAGMENT_DIR = REPO_ROOT / "docs" / "changelog.d"
# The fragment directory's own documentation, never folded in.
FRAGMENT_DIR_DOCS = {"README.md"}

# A merge whose own subject is the release bookkeeping. It cannot appear in the
# entry it creates, so requiring it would make every release permanently red.
RELEASE_CHORE = re.compile(r"^(chore|docs)\(release\)")

# A dependency bump lands under dependabot's subject convention. It is
# excluded from the citation requirement only when the merge itself proves it
# inert, on two tests read from the merge and never from the subject alone:
#
# 1. Files. The first-parent diff touches nothing but dependency manifests,
#    lockfiles, image digests and workflow action pins. A bump that also
#    touches first-party source, generated docs or anything else is an
#    ordinary change, whatever its subject says.
# 2. Version. A `build(deps)` bump that moves a runtime manifest
#    (constraints.txt, requirements*.txt, pyproject.toml, package.json) must
#    show a same-major move in its subject, `bump X from A.B.C to A.D.E`. A
#    major move, or a group subject that names no versions, is held to a
#    citation: `build(deps): bump mcp from 1.29.0 to 2.1.1 (#2050)` renamed
#    Tool.inputSchema and changed transport yield arity, and it arrived under
#    exactly this subject shape. `build(deps-dev)` moves development tooling
#    and passes on the file test alone.
#
# Lockfiles, Dockerfile digests and action SHAs move nothing an operator or
# agent can observe. Three such bumps merged onto the 2.22.0 release tree
# between the release PR and the tag and turned this gate red on master twice,
# each needing a hand-written exemption that said nothing a reader did not
# already know. Every bump is counted and printed either way, held or not.
DEPENDENCY_BUMP = re.compile(r"^(?:build|chore)\(deps(-dev)?\):")
DEV_BUMP = re.compile(r"^(?:build|chore)\(deps-dev\):")
BUMP_VERSIONS = re.compile(r"\bbump (\S+) from `?([^`\s]+)`? to `?([^`\s]+)`?")
REQUIREMENT_MOVE = re.compile(r"\bupdate (\S+) requirement from (\S+) to (\S+)")

# Paths a bump may touch and still be inert. Manifests carry the version test
# above; the rest carry none.
RUNTIME_MANIFEST = re.compile(
    r"(^|/)(constraints\.txt|requirements[^/]*\.txt|requirements/[^/]+\.txt|pyproject\.toml|package\.json|mix\.exs)$"
)
INERT_PIN = re.compile(
    r"(^|/)(Dockerfile[^/]*|package-lock\.json|yarn\.lock|pnpm-lock\.yaml|uv\.lock|poetry\.lock|mix\.lock)$"
    r"|^\.github/workflows/[^/]+\.ya?ml$"
    r"|^skills/\.attestations/[^/]+/[^/]+\.json$"
)

TRAILING_PR = re.compile(r"\(#(\d+)\)$")
MERGE_PR = re.compile(r"^Merge pull request #(\d+)\b")

# A reason must come from a closed set. Free prose is unreviewable at write time
# and unsearchable afterwards, and an over-used category is only visible as a
# pattern if the categories are finite.
EXEMPT_REASONS = {
    "release-chore",      # this release's own bookkeeping
    "superseded",         # the change was reverted or replaced before shipping
    "no-user-effect",     # internal only, nothing an operator or agent can observe
    "covered-elsewhere",  # described under another entry's bullet
}
PR_REF = re.compile(r"#(\d+)")
HTML_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
# The sentence the assembler folds in below an exemption: `<!-- #N, #M: why -->`.
EXEMPT_WHY = re.compile(r"<!--\s*((?:#\d+\s*,\s*)*#\d+):\s*(.*?)\s*-->", re.DOTALL)
EXEMPT_LINE = re.compile(
    r"<!--\s*changelog-coverage-exempt:\s*#?(\d+)\s+([a-z-]+)\s*-->"
)

# Paths whose changes need no changelog entry: tests, CI, contributor check
# tooling, design and study documents, and the rule files for agents
# working on this repository. None of them changes what an operator, an MCP,
# REST or SDK client, a plugin or skill user, or a site reader relies on. A
# pull request that changes nothing else needs no entry, so the release cut
# excludes it (listed and counted, like an inert dependency bump) and
# `changelog_entry.py` asks it for nothing.
#
# The list is narrow on purpose. Every path it does not name counts as
# shipped, a file added later included, so a mistake asks for an entry rather
# than hiding a change. scripts/dev/ and docs/operations/ are shipped: they
# hold the migration runner, `unitares_doctor`, the site builder, the review
# gate and the operator runbooks beside contributor tools, so only those
# tools are named here. SHIPPED_OVERRIDES wins over every rule below it, for what a shipped
# workflow or the site build reads from an otherwise internal place, and
# tests/test_changelog_entry.py checks it against those workflows.
INTERNAL_PREFIXES = (
    ".github/",
    "tests/",
    "scripts/ci/",
    "scripts/dev/check",
    "scripts/eval/",
    "scripts/git-hooks/",
    "docs/proposals/",
    "docs/evaluations/",
    "docs/analysis/",
    "docs/plans/",
    "docs/dev/",
    "docs/changelog.d/",
    "formal/",
    "data/v7-fhat/",
    # A restamp changes no skill, though the server reports the dates.
    "skills/.attestations/",
)
INTERNAL_FILES = {
    "AGENTS.md",
    "CLAUDE.md",
    "GEMINI.md",
    ".gitignore",
    "docs/CHANGELOG.md",
    "docs/EVALUATION_INDEX.md",
    "docs/operations/RELEASE_PROCESS.md",
    "docs/operations/github-workflow-conventions.md",
    "docs/operations/local-pr-review.md",
    "scripts/dev/test-cache.sh",
    "scripts/dev/changelog_assemble.py",
}
# A test directory anywhere: agents/sdk/tests/, elixir/<app>/test/.
INTERNAL_DIRS = {"tests", "test"}
SHIPPED_OVERRIDES = (
    # Workflows that build, publish or promote what users install or read.
    ".github/workflows/publish-",
    ".github/workflows/promote-release.",
    ".github/workflows/homebrew-",
    ".github/workflows/public-pages.",
    ".github/workflows/plugin-skill-sync.",
    # The CI half of the review gate, whose records agents rely on.
    ".github/workflows/review-gate.",
    # Scripts promote-release.yml runs to rewrite published rows and pins,
    # and the module one of them imports to write the install table.
    "scripts/ci/compat_published_row.py",
    "scripts/ci/compat_component_rows.py",
    "scripts/ci/install_docs.py",
    "scripts/ci/release_promotion_freshness.sh",
    # Site input: the demo page is built from this incident.
    "tests/accountability_journey/",
)


def is_internal(path: str) -> bool:
    """True when a change to `path` needs no changelog entry (see above)."""
    if path.startswith(SHIPPED_OVERRIDES):
        return False
    if path in INTERNAL_FILES or path.startswith(INTERNAL_PREFIXES):
        return True
    parts = path.split("/")
    return parts[-1] == "conftest.py" or any(part in INTERNAL_DIRS for part in parts[:-1])


def shipped_paths(paths: list[str]) -> list[str]:
    """The paths a release user could observe a change to, in input order."""
    return [path for path in paths if not is_internal(path)]


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(REPO_ROOT), *args],
        capture_output=True, text=True, check=True,
    ).stdout.strip()


def _major(version: str) -> int | None:
    """Leading major of a version token; None for a digest, a SHA, or prose."""
    match = re.match(r"v?(\d+)(?:[.\-+]|$)", version)
    return int(match.group(1)) if match else None


def _spec_major(spec: str) -> int | None:
    """Largest major named in a requirement spec such as `>=1.26,<3`."""
    majors = [int(m) for m in re.findall(r"(?:^|[^\w.])v?(\d+)(?:\.\d+)*", spec)]
    return max(majors) if majors else None


def same_major_move(subject: str) -> bool | None:
    """True/False when the subject proves the move's major; None when it cannot."""
    match = BUMP_VERSIONS.search(subject)
    if match:
        before, after = _major(match.group(2)), _major(match.group(3))
        return None if before is None or after is None else before == after
    match = REQUIREMENT_MOVE.search(subject)
    if match:
        before, after = _spec_major(match.group(2)), _spec_major(match.group(3))
        return None if before is None or after is None else before == after
    return None


def changed_paths(sha: str) -> list[str]:
    """Paths the first-parent merge `sha` changed, renames as delete plus add."""
    return _git("diff", "--name-only", "--no-renames", f"{sha}^1", sha).splitlines()


def bump_hold_reason(sha: str, subject: str) -> str | None:
    """Why a dependabot bump must still be cited, or None when it is inert."""
    return bump_hold_reason_for(_git("diff", "--name-only", f"{sha}^1", sha).splitlines(),
                                subject)


def bump_hold_reason_for(files: list[str], subject: str) -> str | None:
    """`bump_hold_reason` for a change given as its paths and its subject."""
    for path in files:
        if not (RUNTIME_MANIFEST.search(path) or INERT_PIN.search(path)):
            return f"touches {path}, which is not a dependency pin"
    if DEV_BUMP.match(subject):
        return None
    manifests = [path for path in files if RUNTIME_MANIFEST.search(path)]
    if not manifests:
        return None
    proven = same_major_move(subject)
    if proven is True:
        return None
    if proven is False:
        return f"major move of a runtime pin ({manifests[0]})"
    return f"moves a runtime pin ({manifests[0]}) and the subject does not show the versions"


def current_version() -> str:
    return VERSION_FILE.read_text(encoding="utf-8").strip()


def release_tags() -> list[str]:
    """Server release tags, newest first. SDK tags use their own series."""
    out = _git("for-each-ref", "--sort=-creatordate",
               "--format=%(refname:short)", "refs/tags/v*")
    return [t for t in out.splitlines() if re.fullmatch(r"v\d+\.\d+\.\d+", t)]


def previous_release_tag(version: str, tags: list[str], anchor: str = "HEAD") -> str | None:
    """Nearest ancestor release tag of `anchor`, falling back to `tags` for error reporting."""
    proc = subprocess.run(
        [
            "git",
            "-C",
            str(REPO_ROOT),
            "describe",
            "--tags",
            "--abbrev=0",
            "--match",
            "v[0-9]*.[0-9]*.[0-9]*",
            "--exclude",
            f"v{version}",
            anchor,
        ],
        capture_output=True,
        text=True,
    )
    if proc.returncode == 0:
        candidate = proc.stdout.strip()
        if re.fullmatch(r"v\d+\.\d+\.\d+", candidate) and candidate != f"v{version}":
            return candidate
    return next((t for t in tags if t != f"v{version}"), None)


def _version_at(ref: str) -> str | None:
    proc = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "show", f"{ref}:VERSION"],
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip() if proc.returncode == 0 else None


def release_anchor(version: str) -> str:
    """Commit on the first-parent chain that cut `version`.

    Walking `--first-parent` preserves GitHub Actions `pull_request` merge
    commits (where `HEAD` merges the release branch into `master`, so
    `HEAD:VERSION == version` while `HEAD^1:VERSION != version`, keeping the
    anchor at `HEAD` and walking `master` history). When an upstream base branch
    exists and still carries an older `VERSION`, the current checkout is an
    unmerged release branch and anchors at `HEAD`. Once the release commit has
    landed on `master`, later non-release commits (including errata edits to
    older changelog entries) have `<sha>^1:VERSION == version` and a non-release
    subject, so the anchor stays at the release commit.
    """
    dirty = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "diff", "--quiet", "HEAD", "--", "VERSION", "docs/CHANGELOG.md"],
        capture_output=True,
    )
    if dirty.returncode != 0:
        return "HEAD"

    base = _base_branch(version)
    if base and _version_at(base) != version:
        return "HEAD"

    proc = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "log", "--first-parent", "--format=%H\t%s", "HEAD"],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return "HEAD"

    for line in proc.stdout.splitlines():
        sha, _, subject = line.partition("\t")
        if _version_at(sha) != version:
            break
        if RELEASE_CHORE.match(subject) or _version_at(f"{sha}^1") != version:
            return sha
    return "HEAD"


def entry_section(version: str) -> str | None:
    """The `## [version]` block of the changelog, or None if absent."""
    text = CHANGELOG.read_text(encoding="utf-8")
    start = text.find(f"## [{version}]")
    if start == -1:
        return None
    nxt = text.find("\n## [", start + 1)
    return text[start:] if nxt == -1 else text[start:nxt]


def merged_prs(
    since_tag: str,
    until_ref: str = "HEAD",
    version: str | None = None,
) -> tuple[dict[int, tuple[str, str]], list[str]]:
    """(PR number -> (subject, sha), unattributed subjects) over the first-parent walk.

    First-parent is the list of changes that landed on this branch, one entry per
    merge, whatever method was used. Two subject shapes carry a reference:
    a squash's trailing `(#N)` and a merge commit's `Merge pull request #N`.
    A subject with two refs (`(#1607) (#1785)`) names an issue and then its PR;
    the trailing one is the merge.

    Anything else -- a rebase merge, a direct push -- is returned as
    unattributed rather than dropped. The caller fails on a non-empty list.
    Silently narrowing the denominator to what the parser happens to recognise
    is the defect this function was rewritten to remove.
    """
    out = _git("log", "--first-parent", "--format=%H\t%s", f"{since_tag}..{until_ref}")
    # Commits on the release branch itself have not been merged yet, so they
    # carry no reference and never will until this PR lands. Only a commit that
    # is ALREADY on the base branch without a reference indicates a real gap.
    base = _base_branch(version)
    found: dict[int, tuple[str, str]] = {}
    unattributed: list[str] = []
    for line in out.splitlines():
        sha, _, subject = line.partition("\t")
        match = MERGE_PR.match(subject) or TRAILING_PR.search(subject)
        if match:
            found[int(match.group(1))] = (subject, sha)
        elif RELEASE_CHORE.match(subject):
            continue
        elif base and not is_ancestor(sha, base):
            continue
        else:
            unattributed.append(subject)
    return found, unattributed


def _merge_base(a: str, b: str) -> str | None:
    proc = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "merge-base", a, b],
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip() if proc.returncode == 0 and proc.stdout.strip() else None


def _base_branch(version: str | None = None) -> str | None:
    """The upstream target branch (`origin/release/X.Y` or `origin/master`), if visible."""
    branch_proc = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "symbolic-ref", "-q", "--short", "HEAD"],
        capture_output=True,
        text=True,
    )
    branch = branch_proc.stdout.strip() if branch_proc.returncode == 0 else ""
    if branch.startswith("release/"):
        ref = f"origin/{branch}"
        if subprocess.run(
            ["git", "-C", str(REPO_ROOT), "rev-parse", "--verify", "-q", ref],
            capture_output=True,
        ).returncode == 0:
            return ref

    for ref in ("origin/master", "origin/main"):
        if subprocess.run(
            ["git", "-C", str(REPO_ROOT), "rev-parse", "--verify", "-q", ref],
            capture_output=True,
        ).returncode == 0:
            if version and "." in version:
                series_ref = f"origin/release/{version.rsplit('.', 1)[0]}"
                if subprocess.run(
                    ["git", "-C", str(REPO_ROOT), "rev-parse", "--verify", "-q", series_ref],
                    capture_output=True,
                ).returncode == 0:
                    mb_series = _merge_base(series_ref, "HEAD")
                    if mb_series and not is_ancestor(mb_series, ref):
                        return series_ref
            return ref

    if version and "." in version:
        series_ref = f"origin/release/{version.rsplit('.', 1)[0]}"
        if subprocess.run(
            ["git", "-C", str(REPO_ROOT), "rev-parse", "--verify", "-q", series_ref],
            capture_output=True,
        ).returncode == 0:
            return series_ref
    return None


def is_shallow() -> bool:
    return _git("rev-parse", "--is-shallow-repository") == "true"


def tag_commit(tag: str) -> str:
    return _git("rev-list", "-n", "1", tag)


def is_ancestor(commit: str, of: str) -> bool:
    return subprocess.run(
        ["git", "-C", str(REPO_ROOT), "merge-base", "--is-ancestor", commit, of],
        capture_output=True,
    ).returncode == 0


def pending_fragments(anchor: str = "HEAD") -> list[str]:
    """Files still waiting in docs/changelog.d/, which a release must not carry.

    Every file except the directory's README counts, a malformed one included:
    the assembler refuses to fold an invalid fragment, so it is as unshipped as
    a valid one that was never assembled. The scan is recursive for the same
    reason: a file in a subdirectory is a malformed fragment, not nothing.
    """
    head_sha = _git("rev-parse", "HEAD")
    if anchor not in ("HEAD", head_sha):
        out = _git("ls-tree", "-r", "--name-only", anchor, "--", "docs/changelog.d")
        return sorted(
            line for line in out.splitlines()
            if line and Path(line).relative_to("docs/changelog.d").as_posix() not in FRAGMENT_DIR_DOCS
        )
    if not FRAGMENT_DIR.is_dir():
        return []
    return sorted(p.relative_to(REPO_ROOT).as_posix() for p in FRAGMENT_DIR.rglob("*")
                  if p.is_file()
                  and p.relative_to(FRAGMENT_DIR).as_posix() not in FRAGMENT_DIR_DOCS)


def cited_prs(section: str) -> set[int]:
    """PR numbers the entry's prose names. A number inside an HTML comment (an
    exemption line, or the sentence folded in below one) is not a citation."""
    return {int(n) for n in PR_REF.findall(HTML_COMMENT.sub("", section))}


def exemption_reasons(section: str) -> dict[int, str]:
    """PR number -> the sentence folded in below its exemption, where there is one.

    The last sentence for a number wins, as the last declaration does in
    `exempt_prs`, so a reason and its sentence always come from one file.
    """
    found: dict[int, str] = {}
    for refs, why in EXEMPT_WHY.findall(section):
        for number in PR_REF.findall(refs):
            found[int(number)] = " ".join(why.split())
    return found


def exempt_prs(section: str) -> tuple[dict[int, str], list[str]]:
    """(PR number -> reason, complaints) from one-per-line exemption comments.

    One declaration per pull request, each carrying a reason from a closed set.
    The earlier form accepted a comma-separated list of bare numbers and the
    script printed a ready-to-paste line containing every missing one, which
    made declaring an exemption feel like satisfying the tool rather than making
    a claim. It no longer prints one.
    """
    declared: dict[int, str] = {}
    complaints: list[str] = []
    for number, reason in EXEMPT_LINE.findall(section):
        if reason not in EXEMPT_REASONS:
            complaints.append(
                f"#{number} declares reason {reason!r}, which is not one of: "
                f"{', '.join(sorted(EXEMPT_REASONS))}"
            )
            continue
        declared[int(number)] = reason
    return declared, complaints


def main() -> int:
    list_only = "--list" in sys.argv
    version = current_version()
    tags = release_tags()

    # --- stand-down, and the two conditions that must not be confused with it
    if f"v{version}" in tags:
        tagged = tag_commit(f"v{version}")
        if is_ancestor(tagged, "HEAD"):
            print(f"[changelog-coverage] v{version} is already tagged — not a "
                  "release tree, skipping")
            return 0
        # A tag with the right name on a commit this tree never saw is an
        # abandoned or mistaken tagging attempt, not evidence of a release.
        # Standing down on the name alone would let it switch the gate off.
        print(f"[changelog-coverage] v{version} exists but is not an ancestor of "
              f"HEAD ({tagged[:8]}) — treating this as an unreleased tree",
              file=sys.stderr)

    # A leftover fragment is an entry this release would not ship. Reported
    # before anything else so an early return below cannot hide it.
    anchor = release_anchor(version)
    leftovers = pending_fragments(anchor)
    if leftovers:
        print(f"[changelog-coverage] {len(leftovers)} changelog fragment(s) are "
              "still in docs/changelog.d/, so their entries are missing from the "
              "release entry:", file=sys.stderr)
        for path in leftovers:
            print(f"  {path}", file=sys.stderr)
        print("Run `python3 scripts/dev/changelog_assemble.py` before writing the "
              "version header (docs/operations/RELEASE_PROCESS.md, step 2).",
              file=sys.stderr)

    section = entry_section(version)
    if section is None:
        print(f"[changelog-coverage] VERSION is {version}, it has no tag, and "
              f"docs/CHANGELOG.md has no `## [{version}]` entry. A release tree "
              "must carry its entry.", file=sys.stderr)
        return 0 if list_only else 1

    # --- preconditions. "I could not measure" must not exit like "it is fine".
    if is_shallow():
        print("[changelog-coverage] shallow repository — the merge range cannot "
              "be measured. Check out with fetch-depth: 0.", file=sys.stderr)
        return 0 if list_only else 1

    previous = previous_release_tag(version, tags, anchor=anchor)
    if previous is None:
        print("[changelog-coverage] no prior release tag — cannot establish a "
              "baseline. This is a genuine first release only if the tag list is "
              "genuinely empty; verify tags were fetched.", file=sys.stderr)
        return 0 if list_only else 1

    if not is_ancestor(tag_commit(previous), anchor):
        print(f"[changelog-coverage] {previous} is not an ancestor of HEAD — the "
              "range would be meaningless.", file=sys.stderr)
        return 0 if list_only else 1

    merged_with_sha, unattributed = merged_prs(previous, anchor, version=version)
    merged = {n: subj for n, (subj, _sha) in merged_with_sha.items()}

    # A dependabot bump is excluded only when its own merge proves it inert;
    # one that does not is held to a citation like any other change, and the
    # reason it is held is printed beside it.
    held: dict[int, str] = {}
    excluded_bumps = 0
    for n, (subj, sha) in merged_with_sha.items():
        if RELEASE_CHORE.match(subj) or not DEPENDENCY_BUMP.match(subj):
            continue
        reason = bump_hold_reason(sha, subj)
        if reason is None:
            excluded_bumps += 1
        else:
            held[n] = reason
    considered = {n: subj for n, subj in merged.items()
                  if not RELEASE_CHORE.match(subj)
                  and (not DEPENDENCY_BUMP.match(subj) or n in held)}
    # A change to internal paths only (INTERNAL_PREFIXES) is excluded like an
    # inert bump: counted, printed, and decided by the paths, not by a claim.
    shipped: dict[int, list[str]] = {}
    internal: list[int] = []
    for n in list(considered):
        paths = shipped_paths(changed_paths(merged_with_sha[n][1]))
        if paths:
            shipped[n] = paths
        else:
            internal.append(n)
            held.pop(n, None)
            del considered[n]
    internal_only = len(internal)
    chores = sum(1 for s in merged.values() if RELEASE_CHORE.match(s))
    bumps = excluded_bumps
    cited = cited_prs(section)
    exempt, complaints = exempt_prs(section)
    missing = {n: subj for n, subj in considered.items()
               if n not in cited and n not in exempt}

    # Provenance, not a ratio. A bare "133/134" is a claim, and the release body
    # copied the last one verbatim onto an immutable page.
    by_merge = sum(1 for s in merged.values() if MERGE_PR.match(s))
    print(f"[changelog-coverage] {version} since {previous}: "
          f"{len(merged) + len(unattributed)} first-parent changes, "
          f"{len(merged)} attributed ({by_merge} merge-commit, "
          f"{len(merged) - by_merge} squash), {len(unattributed)} unattributed")
    print(f"[changelog-coverage] {len(considered) - len(missing)} of "
          f"{len(considered)} cited in the entry "
          f"({chores} release-chore excluded, {bumps} dependency bump(s) excluded, "
          f"{internal_only} internal-only change(s) excluded, "
          f"{len(held)} dependency bump(s) held to a citation, "
          f"{len(exempt)} declared exempt)")
    if exempt:
        by_reason: dict[str, int] = {}
        for reason in exempt.values():
            by_reason[reason] = by_reason.get(reason, 0) + 1
        print("[changelog-coverage] exemptions by reason: "
              + ", ".join(f"{reason} {count}" for reason, count in sorted(by_reason.items())))
    # Listed with a word before each number: prepare_release.py reads a line
    # that starts with `#N` as an uncited PR.
    if internal:
        print(f"[changelog-coverage] {internal_only} internal-only change(s) excluded:")
        for num in sorted(internal):
            print(f"  internal: #{num}  {merged[num]}")
    # A claim that a change to a shipped path has no user effect, or that a
    # change was reverted, is what the paths cannot decide, so the release
    # review rules on each one against its diff (RELEASE_PROCESS.md, step 4).
    claims = sorted(n for n, reason in exempt.items()
                    if reason in ("no-user-effect", "superseded") and n in shipped)
    if claims:
        why = exemption_reasons(section)
        print(f"[changelog-coverage] {len(claims)} exemption(s) on shipped paths "
              "for the release review to rule on:")
        for num in claims:
            paths = shipped[num]
            print(f"  claimed: #{num} {exempt[num]}  {merged[num]}  "
                  f"[{len(paths)} shipped path(s), first {paths[0]}]")
            if num in why:
                print(f"    why: {why[num]}")

    failed = bool(leftovers)

    if unattributed:
        failed = True
        print()
        print(f"[changelog-coverage] {len(unattributed)} change(s) carry no pull "
              "request reference, so the denominator is incomplete:")
        for subject in unattributed[:20]:
            print(f"  {subject}")
        print("A rebase merge or a direct push lands this way. Until each is "
              "attributable, coverage cannot be established.")

    if complaints:
        failed = True
        print()
        for complaint in complaints:
            print(f"[changelog-coverage] {complaint}")

    if missing:
        failed = True
        print()
        print(f"[changelog-coverage] {len(missing)} merged change(s) are not "
              "named in the entry:")
        for num in sorted(missing):
            hold = f"  [held: {held[num]}]" if num in held else ""
            print(f"  #{num}  {missing[num]}{hold}")
        print()
        print("Fold each into the entry. If one genuinely does not belong there,")
        print(f"declare it inside the `## [{version}]` section, one per line,")
        print("with a reason from: " + ", ".join(sorted(EXEMPT_REASONS)) + ".")
        print("The declaration form is:")
        print("    <!-- changelog-coverage-exempt: #NNNN reason -->")
        print()
        print("The omissions that matter most are the ones that qualify a claim")
        print("the entry already makes: citing a capability without the change")
        print("that bounds it reads as a stronger claim than the code supports.")

    if not failed:
        return 0
    return 0 if list_only else 1


if __name__ == "__main__":
    sys.exit(main())
