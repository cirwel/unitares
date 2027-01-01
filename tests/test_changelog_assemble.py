"""docs/changelog.d/ fragments and the release-cut assembler.

The assembler is run as the release author runs it, as a subprocess against a
throwaway checkout (`--root`), so the tests see exactly what it writes and
deletes on disk.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
ASSEMBLE = REPO_ROOT / "scripts/dev/changelog_assemble.py"

CHANGELOG = """# Changelog

Intro.

---

## [Unreleased]

### Added
- **old-added:** already on master (#1).

### Changed
- **old-changed:** already on master (#2).

### Fixed
- **old-fixed:** already on master (#3).

### Removed
- **old-removed:** already on master (#4).

### Documentation
- **old-docs:** already on master (#5).

## [1.0.0] - 2026-01-01

### Fixed

- **released:** never touched (#0).
"""

README = "# Changelog fragments\n\n- this bullet is documentation, not an entry\n"


def _checkout(tmp_path: Path, fragments: dict[str, str], changelog: str = CHANGELOG) -> Path:
    (tmp_path / "docs" / "changelog.d").mkdir(parents=True)
    (tmp_path / "docs" / "CHANGELOG.md").write_text(changelog, encoding="utf-8")
    (tmp_path / "docs" / "changelog.d" / "README.md").write_text(README, encoding="utf-8")
    for name, body in fragments.items():
        (tmp_path / "docs" / "changelog.d" / name).write_text(body, encoding="utf-8")
    return tmp_path


def _run(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(ASSEMBLE), "--root", str(root), *args],
        capture_output=True, text=True,
    )


def _changelog(root: Path) -> str:
    return (root / "docs" / "CHANGELOG.md").read_text(encoding="utf-8")


def _unreleased(text: str) -> str:
    start = text.index("## [Unreleased]")
    return text[start:text.index("## [1.0.0]")]


def _remaining(root: Path) -> list[str]:
    return sorted(p.name for p in (root / "docs" / "changelog.d").iterdir())


# --- validation ------------------------------------------------------------


def test_check_accepts_well_formed_fragments(tmp_path: Path):
    root = _checkout(tmp_path, {
        "added-new-thing.md": "- **new:** a thing (#10).\n",
        "fixed-2410-race.md": "- **race:** fixed (#11).\n  continued line\n",
    })
    result = _run(root, "--check")
    assert result.returncode == 0, result.stderr
    assert "2 fragment(s), all valid" in result.stdout


@pytest.mark.parametrize("name, body, complaint", [
    ("misc-thing.md", "- **x:** y\n", "unknown section 'misc'"),
    ("Added-thing.md", "- **x:** y\n", "name must be"),
    ("added_thing.md", "- **x:** y\n", "name must be"),
    ("added-.md", "- **x:** y\n", "name must be"),
    ("added-thing.txt", "- **x:** y\n", "name must be"),
    ("added-thing.md", "\n\n", "empty fragment"),
    ("added-thing.md", "**x:** not a bullet\n", "markdown bullet"),
    ("added-thing.md", "- **x:** y\n\n### Fixed\n- **z:** w\n", "may not contain a heading"),
])
def test_check_rejects_a_malformed_fragment(tmp_path: Path, name: str, body: str, complaint: str):
    root = _checkout(tmp_path, {name: body})
    result = _run(root, "--check")
    assert result.returncode == 1
    assert complaint in result.stderr


@pytest.mark.parametrize("nested", ["added/new-thing.md", "added/README.md"])
def test_a_fragment_in_a_subdirectory_is_rejected_not_ignored(tmp_path: Path, nested: str):
    """A shallow scan would report zero fragments, and the entry would never ship."""
    root = _checkout(tmp_path, {})
    target = root / "docs" / "changelog.d" / nested
    target.parent.mkdir()
    target.write_text("- **nested:** entry (#10).\n", encoding="utf-8")
    result = _run(root, "--check")
    assert result.returncode == 1
    assert "not in a subdirectory" in result.stderr
    assert _run(root).returncode == 1
    assert target.exists()


def test_an_invalid_fragment_blocks_assembly_and_changes_nothing(tmp_path: Path):
    root = _checkout(tmp_path, {
        "added-good.md": "- **good:** fine (#10).\n",
        "other-bad.md": "- **bad:** wrong section (#11).\n",
    })
    result = _run(root)
    assert result.returncode == 1
    assert _changelog(root) == CHANGELOG
    assert _remaining(root) == ["README.md", "added-good.md", "other-bad.md"]


def test_the_readme_is_not_a_fragment(tmp_path: Path):
    root = _checkout(tmp_path, {})
    assert _run(root, "--check").returncode == 0
    result = _run(root)
    assert result.returncode == 0
    assert "no fragments" in result.stdout
    assert _changelog(root) == CHANGELOG
    assert _remaining(root) == ["README.md"]


# --- assembly --------------------------------------------------------------


def test_fragments_join_the_top_of_their_existing_subsections(tmp_path: Path):
    root = _checkout(tmp_path, {
        "added-zeta.md": "- **zeta:** z (#12).\n",
        "added-alpha.md": "- **alpha:** a (#11).\n",
        "fixed-bug.md": "- **bug:** squashed (#13).\n",
    })
    assert _run(root).returncode == 0
    section = _unreleased(_changelog(root))
    assert ("### Added\n- **alpha:** a (#11).\n- **zeta:** z (#12).\n"
            "- **old-added:**") in section
    assert "### Fixed\n- **bug:** squashed (#13).\n- **old-fixed:**" in section
    # Released entries are not touched.
    assert _changelog(root).endswith("## [1.0.0] - 2026-01-01\n\n### Fixed\n\n"
                                     "- **released:** never touched (#0).\n")


def test_an_absent_subsection_is_created_in_section_order(tmp_path: Path):
    root = _checkout(tmp_path, {
        "security-hole.md": "- **hole:** closed (#20).\n",
        "breaking-api.md": "- **api:** renamed (#21).\n",
        "validation-run.md": "- **run:** exercised (#22).\n",
        "deprecated-old.md": "- **old:** on its way out (#23).\n",
    })
    assert _run(root).returncode == 0
    section = _unreleased(_changelog(root))
    headings = [line for line in section.splitlines() if line.startswith("### ")]
    assert headings == [
        "### Breaking", "### Added", "### Changed", "### Deprecated", "### Fixed",
        "### Removed", "### Security", "### Documentation", "### Validation",
    ]
    assert "### Security\n- **hole:** closed (#20).\n\n### Documentation" in section
    # The last subsection keeps the section's separation from the release below.
    assert section.endswith("### Validation\n- **run:** exercised (#22).\n\n")


def test_assembly_is_deterministic_whatever_the_creation_order(tmp_path: Path):
    fragments = {
        "changed-b.md": "- **b:** two (#2).\n",
        "changed-a.md": "- **a:** one (#1).\n",
        "tests-c.md": "- **c:** three (#3).\n",
    }
    first = _checkout(tmp_path / "one", fragments)
    second = _checkout(tmp_path / "two", dict(reversed(list(fragments.items()))))
    assert _run(first).returncode == 0
    assert _run(second).returncode == 0
    assert _changelog(first) == _changelog(second)
    assert "### Changed\n- **a:** one (#1).\n- **b:** two (#2).\n- **old-changed:**" \
        in _changelog(first)


def test_assembly_deletes_the_fragments_and_leaves_the_readme(tmp_path: Path):
    root = _checkout(tmp_path, {
        "added-one.md": "- **one:** (#1).\n",
        "fixed-two.md": "- **two:** (#2).\n",
    })
    result = _run(root)
    assert result.returncode == 0
    assert "folded 2 fragment(s)" in result.stdout
    assert _remaining(root) == ["README.md"]
    assert (root / "docs" / "changelog.d" / "README.md").read_text(encoding="utf-8") == README
    assert "documentation, not an entry" not in _changelog(root)


def test_a_multi_line_fragment_is_folded_verbatim(tmp_path: Path):
    body = "- **one:** first line\n  continuation (#1).\n- **two:** second bullet (#2).\n"
    root = _checkout(tmp_path, {"removed-things.md": body})
    assert _run(root).returncode == 0
    assert f"### Removed\n{body}- **old-removed:**" in _changelog(root)


def test_preview_prints_the_fold_and_changes_nothing(tmp_path: Path):
    root = _checkout(tmp_path, {"added-one.md": "- **one:** (#1).\n"})
    result = _run(root, "--preview")
    assert result.returncode == 0
    assert "### Added\n<!-- docs/changelog.d/added-one.md -->\n- **one:** (#1).\n" in result.stdout
    assert _changelog(root) == CHANGELOG
    assert _remaining(root) == ["README.md", "added-one.md"]


def test_no_unreleased_section_fails_and_keeps_the_fragments(tmp_path: Path):
    root = _checkout(tmp_path, {"added-one.md": "- **one:** (#1).\n"},
                     changelog="# Changelog\n\n## [1.0.0] - 2026-01-01\n")
    result = _run(root)
    assert result.returncode == 1
    assert "no `## [Unreleased]` section" in result.stderr
    assert _remaining(root) == ["README.md", "added-one.md"]


def test_an_empty_unreleased_section_gains_its_subsections(tmp_path: Path):
    changelog = "# Changelog\n\n## [Unreleased]\n\n---\n\n## [1.0.0] - 2026-01-01\n"
    root = _checkout(tmp_path, {"fixed-one.md": "- **one:** (#1).\n",
                                "added-two.md": "- **two:** (#2).\n"},
                     changelog=changelog)
    assert _run(root).returncode == 0
    assert _changelog(root) == (
        "# Changelog\n\n## [Unreleased]\n\n### Added\n- **two:** (#2).\n\n"
        "### Fixed\n- **one:** (#1).\n\n---\n\n## [1.0.0] - 2026-01-01\n"
    )


def test_the_repository_fragments_are_valid():
    """The live directory must pass the check the Release Seams job runs."""
    result = subprocess.run([sys.executable, str(ASSEMBLE), "--check"],
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_output_order_does_not_depend_on_the_order_fragments_are_given():
    """Directory order is filesystem-dependent; the fold must not inherit it."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("changelog_assemble", ASSEMBLE)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve their module by name
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(spec.name, None)
    fragments = [
        module.Fragment(Path(f"added-{name}.md"), "Added", f"- **{name}:** (#1).")
        for name in ("alpha", "beta", "gamma")
    ]
    forward = module.assemble_text(CHANGELOG, fragments)
    backward = module.assemble_text(CHANGELOG, list(reversed(fragments)))
    assert forward == backward
    assert "### Added\n- **alpha:** (#1).\n- **beta:** (#1).\n- **gamma:** (#1).\n" in forward


def test_git_history_attaches_uncited_pr_numbers_on_fold(tmp_path: Path):
    """Fragments written before a PR number exists gain (#NNNN) from first-parent git history."""
    root = _checkout(tmp_path, {})

    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)

    git("init", "-q", "-b", "master")
    git("config", "user.email", "test@example.invalid")
    git("config", "user.name", "Test")
    git("add", "-A")
    git("commit", "-q", "-m", "chore: seed")

    # 1. Reused filename from an older release must not leak the older PR number (#9):
    reused = root / "docs" / "changelog.d" / "added-reused.md"
    reused.write_text("- **old:** earlier release.\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-q", "-m", "feat: old release (#9)")
    reused.unlink()
    git("add", "-A")
    git("commit", "-q", "-m", "chore(release): fold old (#10)")

    # 2. Squash commit adding a fragment without (#NNNN):
    reused.write_text("- **squash:** added without PR ref.\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-q", "-m", "feat: squash change (#42)")

    # 3. Merge commit adding a fragment without trailing period:
    git("checkout", "-q", "-b", "pr-43")
    (root / "docs" / "changelog.d" / "fixed-merge.md").write_text(
        "- **merge:** fixed without trailing period\n",
        encoding="utf-8",
    )
    git("add", "-A")
    git("commit", "-q", "-m", "fix: inner branch commit without PR ref")
    git("checkout", "-q", "master")
    git("merge", "--no-ff", "-q", "pr-43", "-m", "Merge pull request #43 from cirwel/pr-43")

    # 4. Fragment added in #44 and typo-fixed in #45 credits only the introducing PR (#44)
    # so #45 cannot bypass changelog coverage without its own entry:
    multi = root / "docs" / "changelog.d" / "changed-multi.md"
    multi.write_text("- **multi:** initial text.\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-q", "-m", "feat: initial (#44)")
    multi.write_text("- **multi:** updated text.\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-q", "-m", "fix: follow-up (#45)")

    # 5. Fragment that already cites its own PR (#46) is not duplicated:
    (root / "docs" / "changelog.d" / "removed-already.md").write_text(
        "- **already:** cites its own PR (#46).\n",
        encoding="utf-8",
    )
    git("add", "-A")
    git("commit", "-q", "-m", "chore: remove (#46)")

    # 6. Fragment that cites an issue (#100) still gains its introducing PR (#47):
    (root / "docs" / "changelog.d" / "security-issue-ref.md").write_text(
        "- **sec:** closes issue (#100).\n",
        encoding="utf-8",
    )
    git("add", "-A")
    git("commit", "-q", "-m", "fix: security fix (#47)")

    # 7. Fragment ending in a code fence or sub-bullet attaches (#NNNN) to the opening prose line:
    (root / "docs" / "changelog.d" / "documentation-fence.md").write_text(
        "- **cli:** run the new command:\n  ```bash\n  unitares setup\n  ```\n",
        encoding="utf-8",
    )
    git("add", "-A")
    git("commit", "-q", "-m", "docs: add cli example (#48)")

    # 8. Renamed fragment credits the PR that introduced it (#49), not the rename (#50):
    (root / "docs" / "changelog.d" / "added-rename.md").write_text(
        "- **renamed:** moved section prefix.\n",
        encoding="utf-8",
    )
    git("add", "-A")
    git("commit", "-q", "-m", "feat: original addition (#49)")
    git("mv", "docs/changelog.d/added-rename.md", "docs/changelog.d/fixed-rename.md")
    git("commit", "-q", "-m", "chore: rename section (#50)")

    result = _run(root)
    assert result.returncode == 0, result.stderr
    section = _unreleased(_changelog(root))
    assert "- **squash:** added without PR ref (#42).\n" in section
    assert "#9" not in section
    assert "- **merge:** fixed without trailing period (#43)\n" in section
    assert "- **multi:** updated text (#44).\n" in section
    assert "#45" not in section
    assert "- **already:** cites its own PR (#46).\n" in section
    assert "(#46) (#46)" not in section
    assert "- **sec:** closes issue (#100) (#47).\n" in section
    assert "- **cli:** run the new command (#48):\n  ```bash\n  unitares setup\n  ```\n" in section
    assert "- **renamed:** moved section prefix (#49).\n" in section
    assert "#50" not in section



# --- exemption fragments ---------------------------------------------------

WHY = "the helper is imported only by the test suite and ships in no package."


def test_check_accepts_an_exemption_and_counts_it(tmp_path: Path):
    root = _checkout(tmp_path, {
        "added-new-thing.md": "- **new:** a thing (#10).\n",
        "exempt-test-helper.md": f"no-user-effect: {WHY}\n",
        "exempt-revert-alpha.md": "superseded #9: alpha is reverted before\nany release shipped it.\n",
    })
    result = _run(root, "--check")
    assert result.returncode == 0, result.stderr
    assert "1 fragment(s) and 2 exemption(s), all valid" in result.stdout


@pytest.mark.parametrize("body, complaint", [
    ("no-user-effect\n", "one reason and one sentence"),
    ("- **x:** a bullet is not a claim (#1).\n", "one reason and one sentence"),
    ("covered-elsewhere: described under the alpha entry already.\n", "one reason and one sentence"),
    ("release-chore: this is the release bookkeeping for one point oh.\n", "one reason and one sentence"),
    ("superseded: alpha is reverted before any release shipped it.\n", "one reason and one sentence"),
    ("no-user-effect: tidy\n", "say in a sentence"),
    ("no-user-effect: renames a helper -- nothing else changes at all.\n", "may not contain `--`"),
])
def test_check_rejects_a_malformed_exemption(tmp_path: Path, body: str, complaint: str):
    root = _checkout(tmp_path, {"exempt-thing.md": body})
    result = _run(root, "--check")
    assert result.returncode == 1
    assert complaint in result.stderr


def test_an_exemption_is_not_folded_without_its_pull_request(tmp_path: Path):
    """Outside git, or before it merges, the number the gate needs is unknown."""
    root = _checkout(tmp_path, {"exempt-thing.md": f"no-user-effect: {WHY}\n"})
    preview = _run(root, "--preview")
    assert preview.returncode == 0, preview.stderr
    assert "pull request unknown until merged" in preview.stdout
    before = _changelog(root)
    result = _run(root)
    assert result.returncode == 1
    assert "cannot be written" in result.stderr
    assert _changelog(root) == before
    assert "exempt-thing.md" in _remaining(root)


def test_exemptions_fold_into_lines_the_coverage_gate_reads(tmp_path: Path):
    """Identical claims from three PRs keep their own numbers (git --follow would
    credit all three to the first), and a revert exempts both changes."""
    root = _checkout(tmp_path, {})

    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)

    git("init", "-q", "-b", "master")
    git("config", "user.email", "test@example.invalid")
    git("config", "user.name", "Test")
    git("add", "-A")
    git("commit", "-q", "-m", "chore: seed")
    for number, slug in ((61, "one"), (62, "two"), (63, "three")):
        (root / "docs" / "changelog.d" / f"exempt-{slug}.md").write_text(
            f"no-user-effect: {WHY}\n", encoding="utf-8")
        git("add", "-A")
        git("commit", "-q", "-m", f"refactor: {slug} (#{number})")
    (root / "docs" / "changelog.d" / "exempt-revert.md").write_text(
        "superseded #61: one is reverted before any release shipped it.\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-q", "-m", "revert: one (#64)")

    result = _run(root)
    assert result.returncode == 0, result.stderr
    assert "4 exemption(s)" in result.stdout
    section = _unreleased(_changelog(root))
    for number in (61, 62, 63):
        assert f"<!-- changelog-coverage-exempt: #{number} no-user-effect -->\n<!-- #{number}: {WHY} -->" in section
    assert ("<!-- changelog-coverage-exempt: #61 superseded -->\n"
            "<!-- changelog-coverage-exempt: #64 superseded -->\n"
            "<!-- #61, #64: one is reverted before any release shipped it. -->") in section
    assert _remaining(root) == ["README.md"]

    sys.path.insert(0, str(REPO_ROOT / "scripts" / "ci"))
    import changelog_coverage

    exempt, complaints = changelog_coverage.exempt_prs(section)
    assert complaints == []
    assert exempt == {61: "superseded", 62: "no-user-effect", 63: "no-user-effect",
                      64: "superseded"}
    # The lines close the section in file-name order (exempt-two is last),
    # after its last entry and before the separator.
    assert section.rstrip().endswith(f"<!-- #62: {WHY} -->")
    assert section.index("old-docs") < section.index("changelog-coverage-exempt")


def test_a_renamed_exemption_keeps_the_pr_that_wrote_it(tmp_path: Path):
    root = _checkout(tmp_path, {})

    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)

    git("init", "-q", "-b", "master")
    git("config", "user.email", "test@example.invalid")
    git("config", "user.name", "Test")
    git("add", "docs")
    git("commit", "-q", "-m", "chore: seed")
    (root / "docs" / "changelog.d" / "exempt-old-name.md").write_text(
        f"no-user-effect: {WHY}\n", encoding="utf-8")
    git("add", "docs")
    git("commit", "-q", "-m", "refactor: helper (#70)")
    git("mv", "docs/changelog.d/exempt-old-name.md", "docs/changelog.d/exempt-new-name.md")
    git("commit", "-q", "-m", "chore: rename the claim (#71)")

    result = _run(root)
    assert result.returncode == 0, result.stderr
    section = _unreleased(_changelog(root))
    assert "<!-- changelog-coverage-exempt: #70 no-user-effect -->" in section
    assert "#71" not in section


def test_a_number_in_a_comment_does_not_stop_the_pr_number_being_attached(tmp_path: Path):
    root = _checkout(tmp_path, {})

    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)

    git("init", "-q", "-b", "master")
    git("config", "user.email", "test@example.invalid")
    git("config", "user.name", "Test")
    git("add", "docs")
    git("commit", "-q", "-m", "chore: seed")
    (root / "docs" / "changelog.d" / "added-feature.md").write_text(
        "- **feature:** adds the feature.\n<!-- tracking #30 -->\n", encoding="utf-8")
    git("add", "docs")
    git("commit", "-q", "-m", "feat: the feature (#30)")
    result = _run(root)
    assert result.returncode == 0, result.stderr
    assert "- **feature:** adds the feature (#30).\n" in _unreleased(_changelog(root))


def _git_checkout(tmp_path: Path):
    root = _checkout(tmp_path, {})

    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)

    git("init", "-q", "-b", "master")
    git("config", "user.email", "test@example.invalid")
    git("config", "user.name", "Test")
    git("add", "docs")
    git("commit", "-q", "-m", "chore: seed")
    return root, git


def test_an_exemption_merged_by_a_merge_commit_names_its_pr(tmp_path: Path):
    root, git = _git_checkout(tmp_path)
    git("checkout", "-q", "-b", "pr-80")
    (root / "docs" / "changelog.d" / "exempt-merged.md").write_text(
        f"no-user-effect: {WHY}\n", encoding="utf-8")
    git("add", "docs")
    git("commit", "-q", "-m", "refactor: inner commit without a reference")
    git("checkout", "-q", "master")
    git("merge", "--no-ff", "-q", "pr-80", "-m", "Merge pull request #80 from cirwel/pr-80")
    result = _run(root)
    assert result.returncode == 0, result.stderr
    assert "<!-- changelog-coverage-exempt: #80 no-user-effect -->" in _unreleased(_changelog(root))


def test_a_move_plus_a_new_file_at_the_old_name_is_read_by_path(tmp_path: Path):
    """Git reports this commit as the old name modified and the new name added
    (no rename: nothing was deleted), so each path keeps its own history: the
    old name stays #70's and the new name is #71's. Both stay exempt."""
    root, git = _git_checkout(tmp_path)
    (root / "docs" / "changelog.d" / "exempt-zeta.md").write_text(
        f"no-user-effect: {WHY}\n", encoding="utf-8")
    git("add", "docs")
    git("commit", "-q", "-m", "refactor: zeta (#70)")
    git("mv", "docs/changelog.d/exempt-zeta.md", "docs/changelog.d/exempt-alpha.md")
    (root / "docs" / "changelog.d" / "exempt-zeta.md").write_text(
        "no-user-effect: a different helper moves and nothing ships to users.\n", encoding="utf-8")
    git("add", "docs")
    git("commit", "-q", "-m", "refactor: alpha (#71)")
    result = _run(root)
    assert result.returncode == 0, result.stderr
    section = _unreleased(_changelog(root))
    assert "<!-- changelog-coverage-exempt: #70 no-user-effect -->" in section
    assert "<!-- changelog-coverage-exempt: #71 no-user-effect -->" in section
    assert "<!-- #70: a different helper moves and nothing ships to users. -->" in section
    assert f"<!-- #71: {WHY} -->" in section


def test_an_uncommitted_fragment_reusing_a_released_name_names_no_pr(tmp_path: Path):
    root, git = _git_checkout(tmp_path)
    (root / "docs" / "changelog.d" / "exempt-helper.md").write_text(
        f"no-user-effect: {WHY}\n", encoding="utf-8")
    git("add", "docs")
    git("commit", "-q", "-m", "refactor: helper (#9)")
    git("rm", "-q", "docs/changelog.d/exempt-helper.md")
    git("commit", "-q", "-m", "chore(release): fold 1.1.0 (#10)")
    (root / "docs" / "changelog.d" / "exempt-helper.md").write_text(
        "no-user-effect: a new helper nobody has committed yet moves nothing.\n", encoding="utf-8")
    result = _run(root)
    assert result.returncode == 1
    assert "cannot be written" in result.stderr
