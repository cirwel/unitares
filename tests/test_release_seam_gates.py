"""The seam gates: changelog coverage and per-series version drift.

Both scripts read the repository through `git`, so they are exercised the way
CI runs them — as subprocesses against a real (throwaway) repository — rather
than by importing internals and stubbing the parts under test.
"""

from __future__ import annotations

import importlib.util
import os
import re

import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
COVERAGE = REPO_ROOT / "scripts/ci/changelog_coverage.py"
DRIFT = REPO_ROOT / "scripts/ci/release_series_drift.py"

CHANGELOG_HEAD = "# Changelog\n\n---\n\n## [Unreleased]\n\n_Nothing yet._\n\n---\n\n"


SKILLS_MANIFEST = REPO_ROOT / "scripts/dev/skills_manifest.py"


def _run(repo: Path, script: Path, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    target = repo / "scripts" / "ci" / script.name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(script.read_text(encoding="utf-8"), encoding="utf-8")
    if script.name == "published_claims.py":
        helper = script.with_name("install_docs.py")
        (target.parent / helper.name).write_bytes(helper.read_bytes())
    # The drift script compares plugin bundles with the one fingerprint definition.
    manifest_tool = repo / "scripts" / "dev" / SKILLS_MANIFEST.name
    manifest_tool.parent.mkdir(parents=True, exist_ok=True)
    manifest_tool.write_text(SKILLS_MANIFEST.read_text(encoding="utf-8"), encoding="utf-8")
    return subprocess.run(
        [sys.executable, str(target), *args],
        capture_output=True, text=True, cwd=repo, env={**os.environ, **(env or {})},
    )


def _published_plugin(tmp_path: Path, repo: "Repo", **tags: str) -> dict[str, str]:
    """Serve plugin skills fingerprints from files: `same` mirrors the repo, else the given text."""
    spec = importlib.util.spec_from_file_location("skills_manifest_for_tests", SKILLS_MANIFEST)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    served = tmp_path / "plugin-manifests"
    served.mkdir(exist_ok=True)
    for tag, content in tags.items():
        text = module.build_manifest(repo.path / "skills") if content == "same" else content
        (served / f"{tag}.sha256").write_text(text, encoding="utf-8")
    return {"UNITARES_PLUGIN_MANIFEST_URL": f"file://{served}/{{tag}}.sha256"}


class Repo:
    """A throwaway git repository built commit by commit."""

    def __init__(self, path: Path):
        self.path = path
        self._git("init", "-q", "-b", "master")
        self._git("config", "user.email", "test@example.invalid")
        self._git("config", "user.name", "Test")

    def _git(self, *args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(self.path), *args],
            capture_output=True, text=True, check=True,
        ).stdout.strip()

    def write(self, relative: str, content: str) -> None:
        target = self.path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    def commit(self, subject: str, files: dict[str, str] | None = None) -> None:
        for relative, content in (files or {}).items():
            self.write(relative, content)
        if not files:
            # Every commit needs content; a marker file keeps subjects distinct
            # without touching any path a series watches.
            self.write("log.txt", subject)
        self._git("add", "-A")
        self._git("commit", "-q", "-m", subject)

    def tag(self, name: str) -> None:
        self._git("tag", "-a", name, "-m", name)

    def merge_pr(self, number: int, subject: str, files: dict[str, str]) -> None:
        """Land a change the way GitHub's "Create a merge commit" button does.

        The suite could not express this before, which is why it passed while
        the gate was blind to thirteen real merges: every fixture was a linear
        chain of squash-shaped subjects, so the tests validated the script
        against the one merge method the script assumed.
        """
        base = self._git("rev-parse", "HEAD")
        self._git("checkout", "-q", "-b", f"pr-{number}")
        self.commit(subject, files)
        self._git("checkout", "-q", "master")
        self._git("merge", "--no-ff", "-q", f"pr-{number}",
                  "-m", f"Merge pull request #{number} from cirwel/pr-{number}")
        assert self._git("rev-parse", "HEAD") != base


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    r = Repo(tmp_path)
    r.write("VERSION", "1.0.0\n")
    r.commit("chore: seed", {"VERSION": "1.0.0\n", "docs/CHANGELOG.md": CHANGELOG_HEAD})
    r.tag("v1.0.0")
    return r


def _entry(version: str, body: str) -> str:
    return f"{CHANGELOG_HEAD}## [{version}] - 2026-01-01\n\n{body}\n\n---\n\n## [1.0.0] - 2025-12-01\n\n_seed_\n"


# --- changelog coverage -----------------------------------------------------


def test_skips_when_the_version_is_already_tagged(repo: Repo):
    result = _run(repo.path, COVERAGE)
    assert result.returncode == 0
    assert "already tagged" in result.stdout


def test_fails_and_names_every_uncited_merge(repo: Repo):
    repo.commit("feat: alpha (#10)")
    repo.commit("fix: beta (#11)")
    repo.commit("fix: gamma (#12)")
    repo.commit("chore(release): 1.1.0 (#99)", {
        "VERSION": "1.1.0\n",
        "docs/CHANGELOG.md": _entry("1.1.0", "- **things:** alpha only (#10)"),
    })
    result = _run(repo.path, COVERAGE)
    assert result.returncode == 1
    assert "1 of 3 cited" in result.stdout
    assert "#11" in result.stdout and "#12" in result.stdout


def test_passes_when_every_merge_is_cited(repo: Repo):
    repo.commit("feat: alpha (#10)")
    repo.commit("fix: beta (#11)")
    repo.commit("chore(release): 1.1.0 (#99)", {
        "VERSION": "1.1.0\n",
        "docs/CHANGELOG.md": _entry("1.1.0", "- **things:** alpha and beta (#10, #11)"),
    })
    result = _run(repo.path, COVERAGE)
    assert result.returncode == 0
    assert "2 of 2 cited" in result.stdout


def test_a_declared_exemption_with_a_valid_reason_is_honored(repo: Repo):
    repo.commit("feat: alpha (#10)")
    repo.commit("chore(deps): internal churn (#11)")
    repo.commit("chore(release): 1.1.0 (#99)", {
        "VERSION": "1.1.0\n",
        "docs/CHANGELOG.md": _entry(
            "1.1.0",
            "<!-- changelog-coverage-exempt: #11 no-user-effect -->\n\n- **things:** alpha (#10)",
        ),
    })
    result = _run(repo.path, COVERAGE)
    assert result.returncode == 0
    assert "1 declared exempt" in result.stdout


def test_an_exemption_without_a_recognized_reason_is_rejected(repo: Repo):
    repo.commit("feat: alpha (#10)")
    repo.commit("chore(release): 1.1.0 (#99)", {
        "VERSION": "1.1.0\n",
        "docs/CHANGELOG.md": _entry(
            "1.1.0", "<!-- changelog-coverage-exempt: #10 because-i-said-so -->"),
    })
    result = _run(repo.path, COVERAGE)
    assert result.returncode == 1
    assert "not one of" in result.stdout


def test_the_script_never_prints_a_paste_ready_exemption(repo: Repo):
    """Printing the waiver made declaring one feel like satisfying the tool."""
    repo.commit("feat: alpha (#10)")
    repo.commit("fix: beta (#11)")
    repo.commit("chore(release): 1.1.0 (#99)", {
        "VERSION": "1.1.0\n",
        "docs/CHANGELOG.md": _entry("1.1.0", "_nothing_"),
    })
    result = _run(repo.path, COVERAGE)
    assert result.returncode == 1
    assert "changelog-coverage-exempt: 10, 11" not in result.stdout
    assert "#NNNN reason" in result.stdout


def test_a_merge_commit_pull_request_is_counted(repo: Repo):
    """The v2.19.0 bug: thirteen merge-commit PRs invisible to the denominator."""
    repo.merge_pr(10, "feat: alpha", {"a.txt": "a\n"})
    repo.commit("chore(release): 1.1.0 (#99)", {
        "VERSION": "1.1.0\n",
        "docs/CHANGELOG.md": _entry("1.1.0", "_nothing cited_"),
    })
    result = _run(repo.path, COVERAGE)
    assert result.returncode == 1
    assert "1 merge-commit" in result.stdout
    assert "#10" in result.stdout


def test_a_merge_commit_pull_request_can_be_cited(repo: Repo):
    repo.merge_pr(10, "feat: alpha", {"a.txt": "a\n"})
    repo.commit("chore(release): 1.1.0 (#99)", {
        "VERSION": "1.1.0\n",
        "docs/CHANGELOG.md": _entry("1.1.0", "- **things:** alpha (#10)"),
    })
    result = _run(repo.path, COVERAGE)
    assert result.returncode == 0
    assert "1 of 1 cited" in result.stdout


def test_an_unattributable_change_fails_rather_than_shrinking_the_denominator(repo: Repo):
    """A direct push carries no reference. Measuring a smaller set is the bug."""
    repo.commit("hotfix pushed straight to master")
    repo.commit("chore(release): 1.1.0 (#99)", {
        "VERSION": "1.1.0\n",
        "docs/CHANGELOG.md": _entry("1.1.0", "_nothing to cite_"),
    })
    result = _run(repo.path, COVERAGE)
    assert result.returncode == 1
    assert "carry no pull request reference" in result.stdout


def test_a_release_tree_with_no_entry_fails_instead_of_skipping(repo: Repo):
    """Previously asserted as a skip — the suite blessed its own false pass."""
    repo.commit("feat: alpha (#10)")
    repo.commit("chore(release): bump (#99)", {"VERSION": "1.1.0\n"})
    result = _run(repo.path, COVERAGE)
    assert result.returncode == 1
    assert "must carry its entry" in result.stderr


def test_a_stray_tag_on_an_unreachable_commit_does_not_stand_the_gate_down(repo: Repo):
    repo.commit("feat: alpha (#10)")
    repo._git("checkout", "-q", "-b", "scratch")
    repo.commit("wip")
    repo.tag("v1.1.0")
    repo._git("checkout", "-q", "master")
    repo.commit("chore(release): 1.1.0 (#99)", {
        "VERSION": "1.1.0\n",
        "docs/CHANGELOG.md": _entry("1.1.0", "_nothing_"),
    })
    result = _run(repo.path, COVERAGE)
    assert result.returncode == 1
    assert "not an ancestor of HEAD" in result.stderr


def test_release_bookkeeping_never_has_to_cite_itself(repo: Repo):
    """A `chore(release)` merge cannot appear in the entry it creates."""
    repo.commit("feat: alpha (#10)")
    repo.commit("chore(release): 1.1.0 version bump and changelog (#11)", {
        "VERSION": "1.1.0\n",
        "docs/CHANGELOG.md": _entry("1.1.0", "- **things:** alpha (#10)"),
    })
    result = _run(repo.path, COVERAGE)
    assert result.returncode == 0
    assert "1 of 1 cited" in result.stdout


def _release(repo: Repo, cited: str = "- **things:** alpha (#10)") -> None:
    repo.commit("chore(release): 1.1.0 (#99)", {
        "VERSION": "1.1.0\n",
        "docs/CHANGELOG.md": _entry("1.1.0", cited),
    })


def test_a_change_to_internal_paths_only_is_excluded_but_counted(repo: Repo):
    """Tests, CI and design documents move nothing a release user can observe."""
    repo.commit("feat: alpha (#10)")
    repo.commit("test: cover alpha (#12)", {"tests/test_alpha.py": "def test(): pass\n"})
    repo.commit("ci: lint (#13)", {".github/workflows/lint.yml": "on: push\n",
                                    "docs/proposals/active/idea.md": "# idea\n"})
    _release(repo)
    result = _run(repo.path, COVERAGE)
    assert result.returncode == 0, result.stdout
    assert "1 of 1 cited" in result.stdout
    assert "2 internal-only change(s) excluded" in result.stdout


def test_a_release_workflow_is_a_shipped_path(repo: Repo):
    repo.commit("feat: alpha (#10)")
    repo.commit("ci: publish differently (#12)",
                {".github/workflows/publish-sdk.yml": "on: push\n"})
    _release(repo)
    result = _run(repo.path, COVERAGE)
    assert result.returncode == 1
    assert "#12" in result.stdout


def test_claims_on_shipped_paths_are_listed_for_the_release_review(repo: Repo):
    repo.commit("feat: alpha (#10)")
    repo.commit("refactor: beta (#12)", {"src/beta.py": "beta\n"})
    repo.commit("revert: gamma (#13)", {"src/gamma.py": "gamma\n"})
    _release(repo, cited=("- **things:** alpha (#10)\n\n"
                          "<!-- changelog-coverage-exempt: #12 no-user-effect -->\n"
                          "<!-- #12: beta only renames a private helper inside the module. -->\n"
                          "<!-- changelog-coverage-exempt: #13 superseded -->"))
    result = _run(repo.path, COVERAGE)
    assert result.returncode == 0, result.stdout
    assert "exemptions by reason: no-user-effect 1, superseded 1" in result.stdout
    assert "2 exemption(s) on shipped paths for the release review" in result.stdout
    assert ("claimed: #12 no-user-effect  refactor: beta (#12)  "
            "[1 shipped path(s), first src/beta.py]") in result.stdout
    assert "why: beta only renames a private helper inside the module." in result.stdout
    assert "claimed: #13 superseded" in result.stdout
    # prepare_release.py reads any line starting `#N` as an uncited PR.
    assert not [line for line in result.stdout.splitlines()
                if re.match(r"^#\d+\s+", line.strip())]


def test_internal_only_changes_are_listed_by_number(repo: Repo):
    repo.commit("feat: alpha (#10)")
    repo.commit("test: cover alpha (#12)", {"tests/test_alpha.py": "def test(): pass\n"})
    _release(repo)
    result = _run(repo.path, COVERAGE)
    assert result.returncode == 0, result.stdout
    assert "internal: #12  test: cover alpha (#12)" in result.stdout
    assert not [line for line in result.stdout.splitlines()
                if re.match(r"^#\d+\s+", line.strip())]


def test_a_number_inside_an_html_comment_is_not_a_citation(repo: Repo):
    """An exemption's sentence may mention another PR without citing it."""
    repo.commit("feat: alpha (#10)")
    repo.commit("feat: beta (#11)", {"src/beta.py": "beta\n"})
    repo.commit("refactor: gamma (#12)", {"src/gamma.py": "gamma\n"})
    _release(repo, cited=("- **things:** alpha (#10)\n\n"
                          "<!-- changelog-coverage-exempt: #12 no-user-effect -->\n"
                          "<!-- #12: gamma renames the helper that #11 added. -->"))
    result = _run(repo.path, COVERAGE)
    assert result.returncode == 1
    assert "#11  feat: beta (#11)" in result.stdout


def test_a_held_bump_to_internal_paths_only_is_not_also_counted_as_held(repo: Repo):
    repo.commit("feat: alpha (#10)")
    repo.commit("build(deps): bump pytest from 7.4.0 to 8.0.0 (#15)",
                {"tests/requirements.txt": "pytest==8.0.0\n"})
    _release(repo)
    result = _run(repo.path, COVERAGE)
    assert result.returncode == 0, result.stdout
    assert "1 internal-only change(s) excluded" in result.stdout
    assert "0 dependency bump(s) held" in result.stdout


def test_an_inert_dependency_bump_is_excluded_but_counted(repo: Repo):
    """An action pin, a digest and a dev-tooling manifest move nothing a reader
    of the entry can observe; the merge proves it and no line is required."""
    repo.commit("feat: alpha (#10)")
    repo.commit("build(deps): bump actions/checkout from 4 to 5 (#12)",
                {".github/workflows/ci.yml": "uses: actions/checkout@v5\n"})
    repo.commit("build(deps-dev): bump vitest from 4.1.11 to 5.0.0 in /dashboard (#13)",
                {"dashboard/package.json": '{"devDependencies": {"vitest": "5.0.0"}}\n',
                 "dashboard/package-lock.json": "{}\n"})
    repo.commit("build(deps): bump python from `cae66f2` to `cad9a2c` (#14)",
                {"Dockerfile": "FROM python@sha256:cad9a2c\n"})
    _release(repo)
    result = _run(repo.path, COVERAGE)
    assert result.returncode == 0, result.stdout
    assert "1 of 1 cited" in result.stdout
    assert "3 dependency bump(s) excluded" in result.stdout
    assert "0 dependency bump(s) held" in result.stdout


def test_a_major_move_of_a_runtime_pin_is_held_to_a_citation(repo: Repo):
    """`build(deps): bump mcp from 1.29.0 to 2.1.1 (#2050)` renamed
    Tool.inputSchema under exactly this subject shape. A major move of a
    runtime manifest is a change the entry must name."""
    repo.commit("feat: alpha (#10)")
    repo.commit("build(deps): bump mcp from 1.29.0 to 2.1.1 (#15)",
                {"constraints.txt": "mcp==2.1.1\n"})
    _release(repo)
    result = _run(repo.path, COVERAGE)
    assert result.returncode == 1
    assert "#15" in result.stdout
    assert "held: major move of a runtime pin (constraints.txt)" in result.stdout
    assert "1 dependency bump(s) held" in result.stdout
    # Citing it clears the gate like any other change.
    _release(repo, "- **things:** alpha (#10)\n- **deps:** mcp 2 (#15)")
    assert _run(repo.path, COVERAGE).returncode == 0


def test_a_same_major_move_of_a_runtime_pin_is_excluded(repo: Repo):
    repo.commit("feat: alpha (#10)")
    repo.commit("build(deps): bump mcp from 2.1.1 to 2.2.0 (#16)",
                {"constraints.txt": "mcp==2.2.0\n"})
    repo.commit("build(deps): update numpy requirement from <2,>=1.26 to >=1.26,<2.1 (#17)",
                {"pyproject.toml": "numpy>=1.26,<2.1\n"})
    _release(repo)
    result = _run(repo.path, COVERAGE)
    assert result.returncode == 0, result.stdout
    assert "2 dependency bump(s) excluded" in result.stdout


def test_a_group_bump_of_runtime_pins_cannot_prove_itself(repo: Repo):
    """A group subject names no versions, so a runtime manifest move under it
    is held: the subject is the only version evidence the gate reads."""
    repo.commit("feat: alpha (#10)")
    repo.commit("build(deps): bump the pip group across 1 directory with 2 updates (#18)",
                {"constraints.txt": "mcp==2.2.0\nnumpy==2.1.0\n"})
    _release(repo)
    result = _run(repo.path, COVERAGE)
    assert result.returncode == 1
    assert "held: moves a runtime pin (constraints.txt) and the subject does not show the versions" in result.stdout


def test_a_bump_that_touches_source_is_an_ordinary_change(repo: Repo):
    """The subject shape buys nothing when the diff reaches past the pins."""
    repo.commit("feat: alpha (#10)")
    repo.commit("build(deps): bump mcp from 2.1.1 to 2.2.0 (#19)",
                {"constraints.txt": "mcp==2.2.0\n", "src/tool_schemas.py": "# adapted\n"})
    _release(repo)
    result = _run(repo.path, COVERAGE)
    assert result.returncode == 1
    assert "held: touches src/tool_schemas.py, which is not a dependency pin" in result.stdout


def test_an_ordinary_build_change_still_needs_a_citation(repo: Repo):
    """Only the dependabot shape is excluded; `build:` alone is a real change."""
    repo.commit("feat: alpha (#10)")
    repo.commit("build: switch the package backend to hatchling (#14)")
    repo.commit("chore(release): 1.1.0 (#99)", {
        "VERSION": "1.1.0\n",
        "docs/CHANGELOG.md": _entry("1.1.0", "- **things:** alpha (#10)"),
    })
    result = _run(repo.path, COVERAGE)
    assert result.returncode == 1
    assert "#14" in result.stdout
    assert "0 dependency bump(s) excluded" in result.stdout


def test_chore_deps_and_mix_and_attestation_bumps_are_classified(repo: Repo):
    """Dependabot emits `chore(deps)` / `chore(deps-dev)` in this repository,
    touches Elixir `mix.exs` / `mix.lock`, and triggers skill attestation re-stamps."""
    repo.commit("feat: alpha (#10)")
    repo.commit(
        "chore(deps): bump actions/upload-artifact from 4 to 7 (#12)",
        {".github/workflows/ci.yml": "uses: actions/upload-artifact@v7\n"},
    )
    repo.commit(
        "chore(deps-dev): bump eslint from 10.12.0 to 10.13.0 in /dashboard (#13)",
        {
            "dashboard/package.json": '{"devDependencies": {"eslint": "10.13.0"}}\n',
            "dashboard/package-lock.json": "{}\n",
            "skills/.attestations/unitares-dashboard/20261023T072940064162Z-eac46ee5.json": "{}\n",
        },
    )
    repo.commit(
        "chore(deps-dev): bump stream_data from 0.6.0 to 1.4.0 in /elixir/sentinel (#14)",
        {
            "elixir/sentinel/mix.exs": "{:stream_data, \"~> 1.4\", only: :test}\n",
            "elixir/sentinel/mix.lock": "%{}\n",
        },
    )
    repo.commit(
        "chore(deps): bump phoenix from 1.7.0 to 1.8.0 in /elixir/dialectic_live (#15)",
        {
            "elixir/dialectic_live/mix.exs": "{:phoenix, \"~> 1.8\"}\n",
            "elixir/dialectic_live/mix.lock": "%{}\n",
        },
    )
    repo.commit(
        "chore(deps): bump req from 0.5.0 to 1.0.0 in /elixir/dialectic_live (#16)",
        {"elixir/dialectic_live/mix.exs": "{:req, \"~> 1.0\"}\n"},
    )
    _release(repo)
    held_result = _run(repo.path, COVERAGE)
    assert held_result.returncode == 1
    assert "4 dependency bump(s) excluded" in held_result.stdout
    assert "1 dependency bump(s) held" in held_result.stdout
    assert "held: major move of a runtime pin (elixir/dialectic_live/mix.exs)" in held_result.stdout

    # Citing the held major move clears the gate:
    _release(repo, "- **things:** alpha (#10)\n- **deps:** req 1.0 (#16)")
    result = _run(repo.path, COVERAGE)
    assert result.returncode == 0, result.stdout



def test_list_mode_reports_the_same_gaps_without_failing(repo: Repo):
    repo.commit("feat: alpha (#10)")
    repo.commit("fix: beta (#11)")
    repo.commit("chore(release): 1.1.0 (#99)", {
        "VERSION": "1.1.0\n",
        "docs/CHANGELOG.md": _entry("1.1.0", "- **things:** alpha (#10)"),
    })
    result = _run(repo.path, COVERAGE, "--list")
    assert result.returncode == 0
    assert "#11" in result.stdout


# --- changelog fragments on a release tree ----------------------------------

FRAGMENT = "docs/changelog.d/added-alpha.md"
FRAGMENT_README = "docs/changelog.d/README.md"


def test_a_release_tree_still_holding_a_fragment_fails(repo: Repo):
    """Assembly was skipped: the entry cites everything but ships without #11's."""
    repo.commit("feat: alpha (#10)")
    repo.commit("feat: beta (#11)", {FRAGMENT: "- **beta:** new (#11).\n", "src/beta.py": "beta\n"})
    _release(repo, cited="- **things:** alpha and beta (#10, #11)")
    result = _run(repo.path, COVERAGE)
    assert result.returncode == 1
    assert "2 of 2 cited" in result.stdout
    assert FRAGMENT in result.stderr
    assert "changelog_assemble.py" in result.stderr


def test_a_nested_leftover_fragment_also_fails_a_release_tree(repo: Repo):
    nested = "docs/changelog.d/added/alpha.md"
    repo.commit("feat: alpha (#10)", {nested: "- **alpha:** new (#10).\n"})
    _release(repo)
    result = _run(repo.path, COVERAGE)
    assert result.returncode == 1
    assert nested in result.stderr


def test_a_leftover_fragment_is_reported_even_when_the_entry_is_missing(repo: Repo):
    repo.commit("feat: alpha (#10)", {FRAGMENT: "- **alpha:** new (#10).\n"})
    repo.commit("chore(release): bump (#99)", {"VERSION": "1.1.0\n"})
    result = _run(repo.path, COVERAGE)
    assert result.returncode == 1
    assert FRAGMENT in result.stderr
    assert "must carry its entry" in result.stderr


def test_an_assembled_release_tree_passes_with_only_the_readme_left(repo: Repo):
    repo.commit("docs: fragment readme (#9)", {FRAGMENT_README: "# Fragments\n"})
    repo.commit("feat: alpha (#10)", {FRAGMENT: "- **alpha:** new (#10).\n"})
    repo._git("rm", "-q", FRAGMENT)
    _release(repo, cited="- **things:** readme and alpha (#9, #10)")
    result = _run(repo.path, COVERAGE)
    assert result.returncode == 0, result.stderr
    assert "fragment" not in result.stderr


def test_fragments_do_not_fail_a_tree_that_is_not_a_release(repo: Repo):
    repo.commit("feat: alpha (#10)", {FRAGMENT: "- **alpha:** new (#10).\n"})
    result = _run(repo.path, COVERAGE)
    assert result.returncode == 0
    assert "already tagged" in result.stdout


def test_list_mode_reports_a_leftover_fragment_without_failing(repo: Repo):
    repo.commit("feat: alpha (#10)", {FRAGMENT: "- **alpha:** new (#10).\n"})
    _release(repo)
    result = _run(repo.path, COVERAGE, "--list")
    assert result.returncode == 0
    assert FRAGMENT in result.stderr


def test_post_release_commits_before_tagging_stay_out_of_coverage_and_fragments(repo: Repo):
    """After the release commit lands on master, an ordinary PR that merges
    before the operator pushes v1.1.0 must not turn coverage or fragment gates red."""
    repo.commit("feat: alpha (#10)", {FRAGMENT: "- **alpha:** new (#10).\n", "src/alpha.py": "alpha\n"})
    repo._git("rm", "-q", FRAGMENT)
    _release(repo, cited="- **things:** alpha (#10)")
    # Post-release PR lands on master before v1.1.0 is tagged:
    repo.commit(
        "feat: post-release work (#100)",
        {"docs/changelog.d/added-post.md": "- **post:** next release (#100).\n"},
    )
    result = _run(repo.path, COVERAGE)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 of 1 cited" in result.stdout
    assert "added-post.md" not in result.stderr

    # Even if an errata edit to an older released entry lands before v1.1.0 is tagged,
    # the anchor stays on the 1.1.0 release commit:
    old_changelog = (repo.path / "docs/CHANGELOG.md").read_text(encoding="utf-8")
    repo.commit(
        "docs: errata for 1.0.0 (#101)",
        {"docs/CHANGELOG.md": old_changelog + "\n### Errata\n- Note (#1).\n"},
    )
    result_after_errata = _run(repo.path, COVERAGE)
    assert result_after_errata.returncode == 0, result_after_errata.stdout + result_after_errata.stderr

    # Even if an older maintenance tag (v1.0.5) is forward-merged onto master after the 1.1.0
    # release commit before v1.1.0 is tagged, previous_release_tag describes from the anchor:
    repo._git("checkout", "-q", "-b", "maint/1.0", "v1.0.0")
    repo.commit("fix: maint (#50)", {"maint.txt": "1\n"})
    repo.tag("v1.0.5")
    repo._git("checkout", "-q", "master")
    repo._git("merge", "--no-ff", "-q", "-m", "Merge v1.0.5 into master (#102)", "v1.0.5")
    result_after_maint = _run(repo.path, COVERAGE)
    assert result_after_maint.returncode == 0, result_after_maint.stdout + result_after_maint.stderr
    assert "1.1.0 since v1.0.0" in result_after_maint.stdout


def test_followup_fragment_deletion_commit_on_release_branch_advances_anchor(repo: Repo):
    """Deleting a leftover fragment in a follow-up commit on an unmerged release branch clears the gate."""
    repo._git("update-ref", "refs/remotes/origin/master", "v1.0.0")
    repo.commit("feat: alpha (#10)", {FRAGMENT: "- **alpha:** new (#10).\n"})
    _release(repo, cited="- **things:** alpha (#10)")
    assert _run(repo.path, COVERAGE).returncode == 1
    repo._git("rm", "-q", FRAGMENT)
    repo._git("commit", "-q", "-m", "fix: remove assembled fragment")
    result = _run(repo.path, COVERAGE)
    assert result.returncode == 0, result.stdout + result.stderr


def test_base_branch_selection_with_maintenance_and_master_remotes(repo: Repo):
    """Ensure _base_branch picks origin/master for mainline patch releases (even when
    origin/release/1.0 exists and origin/master moved ahead) and picks origin/release/1.0
    only when HEAD carries maintenance commits not on origin/master."""
    # 1. Mainline patch 1.0.1 with origin/release/1.0 at v1.0.0 and origin/master ahead:
    repo._git("update-ref", "refs/remotes/origin/release/1.0", "v1.0.0")
    repo.commit("direct push on master without PR ref", {"m.txt": "1\n"})
    master_with_direct = repo._git("rev-parse", "HEAD")
    repo._git(" checkout", "-q", "-b", "pr-patch") if False else repo._git("checkout", "-q", "-b", "pr-patch")
    repo.commit("chore(release): 1.0.1 (#99)", {
        "VERSION": "1.0.1\n",
        "docs/CHANGELOG.md": _entry("1.0.1", "_nothing_"),
    })
    # Simulate origin/master moving one commit ahead of where pr-patch branched
    repo._git("checkout", "-q", "master")
    repo.commit("feat: later master commit (#50)", {"later.txt": "2\n"})
    repo._git("update-ref", "refs/remotes/origin/master", "HEAD")
    # Check out detached merge commit (simulating GitHub Actions pull_request ref)
    repo._git("checkout", "-q", "--detach", master_with_direct)
    repo._git("merge", "--no-ff", "-q", "-m", "Merge pr-patch into master", "pr-patch")
    res_mainline = _run(repo.path, COVERAGE)
    assert res_mainline.returncode == 1
    assert "direct push on master without PR ref" in res_mainline.stdout

    # 2. Maintenance branch release/1.0 diverged from origin/master:
    repo._git("checkout", "-q", "-b", "release/1.0", "v1.0.0")
    repo.commit("direct push on release/1.0 without PR ref", {"r.txt": "1\n"})
    repo._git("update-ref", "refs/remotes/origin/release/1.0", "HEAD")
    repo._git("checkout", "-q", "--detach", "HEAD")
    repo.commit("chore(release): 1.0.2 (#99)", {
        "VERSION": "1.0.2\n",
        "docs/CHANGELOG.md": _entry("1.0.2", "_nothing_"),
    })
    res_maint = _run(repo.path, COVERAGE)
    assert res_maint.returncode == 1
    assert "direct push on release/1.0 without PR ref" in res_maint.stdout


def test_pr_merge_commit_into_master_includes_master_prs_since_branch_point(repo: Repo):
    """In GitHub Actions pull_request runs, HEAD merges the PR branch into master.
    PRs that landed on master after the release branch forked must still be checked."""
    repo.commit("feat: alpha (#10)")
    repo._git("checkout", "-q", "-b", "release-prep")
    _release(repo, cited="- **things:** alpha (#10)")
    repo._git("checkout", "-q", "master")
    repo.commit("feat: landed on master after release branched (#20)", {"master_only.txt": "1\n"})
    # Simulate GitHub Actions pull_request synthetic merge commit (first parent = master, second = PR)
    repo._git("merge", "--no-ff", "-q", "-m", "Merge release-prep into master", "release-prep")
    result = _run(repo.path, COVERAGE)
    assert result.returncode == 1
    assert "#20" in result.stdout


def test_nearest_ancestor_previous_tag_ignores_higher_side_branch_tag(repo: Repo):
    """A higher tag on a maintenance branch must not replace the nearest ancestor tag."""
    repo._git("checkout", "-q", "-b", "release/1.0")
    repo.commit("fix: maintenance (#5)", {"maint.txt": "1\n"})
    repo.tag("v1.0.5")
    repo._git("checkout", "-q", "master")
    repo.commit("feat: alpha (#10)")
    _release(repo, cited="- **things:** alpha (#10)")
    result = _run(repo.path, COVERAGE)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "1.1.0 since v1.0.0" in result.stdout


# --- ordinary PRs add a fragment, not an Unreleased edit ----------------------

DIRECT_EDIT = REPO_ROOT / "scripts/ci/changelog_direct_edit.py"

BASE_CHANGELOG = (
    "# Changelog\n\n---\n\n## [Unreleased]\n\n### Added\n- **old:** on master (#5).\n\n"
    "---\n\n## [1.0.0] - 2025-12-01\n\n### Fixed\n\n- **seed:** released (#1).\n"
)
_CI_ENV = ("GITHUB_EVENT_NAME", "PR_AUTHOR", "GITHUB_HEAD_REF")


@pytest.fixture
def pr(tmp_path: Path) -> Repo:
    """A tagged master with Unreleased entries, and a `pr` branch checked out."""
    r = Repo(tmp_path)
    r.commit("chore: seed", {"VERSION": "1.0.0\n", "docs/CHANGELOG.md": BASE_CHANGELOG})
    r.tag("v1.0.0")
    r._git("checkout", "-q", "-b", "pr")
    return r


def _run_guard(repo: Repo, **env: str) -> subprocess.CompletedProcess:
    import os

    for script in (COVERAGE, DIRECT_EDIT):
        target = repo.path / "scripts" / "ci" / script.name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(script.read_text(encoding="utf-8"), encoding="utf-8")
    environment = {k: v for k, v in os.environ.items() if k not in _CI_ENV}
    environment["GITHUB_EVENT_NAME"] = "pull_request"
    environment.update(env)
    return subprocess.run(
        [sys.executable, str(repo.path / "scripts/ci/changelog_direct_edit.py"),
         "--base", "master"],
        capture_output=True, text=True, cwd=repo.path, env=environment,
    )


def _edited_unreleased() -> str:
    return BASE_CHANGELOG.replace("### Added\n", "### Added\n- **mine:** new (#7).\n")


def test_an_ordinary_pr_editing_unreleased_fails(pr: Repo):
    pr.commit("feat: mine", {"docs/CHANGELOG.md": _edited_unreleased()})
    result = _run_guard(pr)
    assert result.returncode == 1
    assert "docs/changelog.d/" in result.stderr


def test_rewording_an_existing_unreleased_entry_also_fails(pr: Repo):
    pr.commit("docs: reword", {"docs/CHANGELOG.md": BASE_CHANGELOG.replace(
        "on master (#5)", "reworded (#5)")})
    assert _run_guard(pr).returncode == 1


def test_an_ordinary_pr_adding_a_fragment_passes(pr: Repo):
    pr.commit("feat: mine", {FRAGMENT: "- **mine:** new (#7).\n"})
    result = _run_guard(pr)
    assert result.returncode == 0, result.stderr
    assert "untouched" in result.stdout


def test_an_errata_edit_to_a_released_entry_passes(pr: Repo):
    pr.commit("docs: errata", {"docs/CHANGELOG.md": BASE_CHANGELOG.replace(
        "released (#1).", "released (#1); corrected (#8).")})
    result = _run_guard(pr)
    assert result.returncode == 0, result.stderr
    assert "released entries only" in result.stdout


def test_a_forward_merged_release_entry_passes(pr: Repo):
    """A maintenance entry lands between Unreleased and the older release."""
    pr.commit("merge: forward-merge 1.0.1", {"docs/CHANGELOG.md": BASE_CHANGELOG.replace(
        "---\n\n## [1.0.0]",
        "---\n\n## [1.0.1] - 2025-12-15\n\n### Fixed\n\n- **patch:** (#3).\n\n---\n\n## [1.0.0]")})
    result = _run_guard(pr)
    assert result.returncode == 0, result.stderr


def test_a_separator_added_before_a_forward_merged_entry_is_not_an_unreleased_edit(
        tmp_path: Path):
    """The live changelog has no `---` between Unreleased and the release below.

    A forward-merge that adds one ahead of the new maintenance entry puts the
    rule inside the Unreleased span unless the span stops at its last content.
    """
    base = ("# Changelog\n\n## [Unreleased]\n\n### Added\n- **old:** on master (#5).\n\n"
            "## [1.0.0] - 2025-12-01\n\n- **seed:** released (#1).\n")
    r = Repo(tmp_path)
    r.commit("chore: seed", {"VERSION": "1.0.0\n", "docs/CHANGELOG.md": base})
    r.tag("v1.0.0")
    r._git("checkout", "-q", "-b", "pr")
    r.commit("merge: forward-merge 1.0.1", {"docs/CHANGELOG.md": base.replace(
        "\n## [1.0.0]", "\n---\n\n## [1.0.1] - 2025-12-15\n\n- **patch:** (#3).\n\n## [1.0.0]")})
    result = _run_guard(r)
    assert result.returncode == 0, result.stderr


def test_the_release_cut_may_edit_unreleased(pr: Repo):
    pr.commit("chore(release): 1.1.0", {
        "VERSION": "1.1.0\n",
        "docs/CHANGELOG.md": _edited_unreleased().replace(
            "## [Unreleased]\n", "## [Unreleased]\n\n---\n\n## [1.1.0] - 2026-01-01\n"),
    })
    result = _run_guard(pr)
    assert result.returncode == 0, result.stderr
    assert "release tree" in result.stdout


@pytest.mark.parametrize("env", [
    {"PR_AUTHOR": "dependabot[bot]"},
    {"GITHUB_HEAD_REF": "dependabot/pip/mcp-2.2.0"},
    {"GITHUB_EVENT_NAME": "push"},
    {"GITHUB_EVENT_NAME": "merge_group"},
])
def test_dependabot_and_non_pr_events_are_exempt(pr: Repo, env: dict[str, str]):
    pr.commit("build(deps): bump", {"docs/CHANGELOG.md": _edited_unreleased()})
    result = _run_guard(pr, **env)
    assert result.returncode == 0, result.stderr


# --- series drift -----------------------------------------------------------


SDK_PYPROJECT = '[project]\nname = "unitares-sdk"\nversion = "{version}"\n'


def _with_sdk(repo: Repo, version: str) -> None:
    repo.commit("chore: seed sdk", {"agents/sdk/pyproject.toml": SDK_PYPROJECT.format(version=version)})
    repo.tag(f"sdk-v{version}")


def test_clean_when_no_series_has_moved(repo: Repo):
    _with_sdk(repo, "0.1.0")
    repo.commit("docs: unrelated")
    result = _run(repo.path, DRIFT)
    assert result.returncode == 0
    assert "level with its tag" in result.stdout


def test_blocks_a_release_when_the_sdk_moved_without_a_bump(repo: Repo):
    _with_sdk(repo, "0.1.0")
    repo.commit("feat(sdk): new method (#10)", {
        "agents/sdk/pyproject.toml": SDK_PYPROJECT.format(version="0.1.0"),
        "agents/sdk/src/client.py": "def delegate(): ...\n",
    })
    repo.commit("chore(release): 1.1.0 (#99)", {"VERSION": "1.1.0\n"})
    result = _run(repo.path, DRIFT)
    assert result.returncode == 1
    assert "unitares-sdk" in result.stdout
    assert "cannot reach these changes" in result.stdout


def test_a_readme_only_touch_does_not_block_the_sdk_series(repo: Repo):
    """agents/sdk/README.md is the PyPI project page, but the server-tag
    cross-reference line it carries updates on every server release
    regardless of SDK code movement. That alone must not read as an
    unbumped SDK change."""
    _with_sdk(repo, "0.1.0")
    repo.commit("chore(release): 1.1.0 (#99)", {
        "agents/sdk/README.md": "pin: v1.1.0\n",
        "VERSION": "1.1.0\n",
    })
    result = _run(repo.path, DRIFT)
    assert result.returncode == 0
    assert "level with its tag" in result.stdout


def test_a_real_sdk_change_alongside_a_readme_touch_still_blocks(repo: Repo):
    """The README exclusion must not shadow a genuine, concurrent SDK change."""
    _with_sdk(repo, "0.1.0")
    repo.commit("feat(sdk): new method (#10)", {
        "agents/sdk/pyproject.toml": SDK_PYPROJECT.format(version="0.1.0"),
        "agents/sdk/src/client.py": "def delegate(): ...\n",
        "agents/sdk/README.md": "pin: v1.1.0\n",
    })
    repo.commit("chore(release): 1.1.0 (#99)", {"VERSION": "1.1.0\n"})
    result = _run(repo.path, DRIFT)
    assert result.returncode == 1
    assert "unitares-sdk" in result.stdout


def test_only_a_provably_forward_bump_clears_the_series(repo: Repo):
    """Equal, older, malformed, and unreadable all used to read as "bumped"."""
    for declared, why in [("0.1.0", "equal"), ("0.1", "equal under semver"),
                          ("0.0.9", "a downgrade"), ("banana", "not a version")]:
        target = repo.path.parent / f"drift-{declared.replace('.', '_')}"
        target.mkdir(parents=True, exist_ok=True)
        r = Repo(target)
        r.write("VERSION", "1.0.0\n")
        r.commit("chore: seed", {"VERSION": "1.0.0\n"})
        r.tag("v1.0.0")
        _with_sdk(r, "0.1.0")
        r.commit("feat(sdk): new method (#10)", {
            "agents/sdk/pyproject.toml": SDK_PYPROJECT.format(version=declared),
            "agents/sdk/src/client.py": "def delegate(): ...\n",
        })
        r.commit("chore(release): 1.1.0 (#99)", {"VERSION": "1.1.0\n"})
        result = _run(r.path, DRIFT)
        assert result.returncode == 1, f"{declared} ({why}) should block"


def test_a_deleted_version_file_blocks_rather_than_clears(repo: Repo):
    _with_sdk(repo, "0.1.0")
    repo.commit("feat(sdk): new method (#10)", {"agents/sdk/src/client.py": "x\n"})
    (repo.path / "agents/sdk/pyproject.toml").unlink()
    repo._git("add", "-u")
    repo._git("commit", "-q", "-m", "chore: drop the version file (#11)")
    repo.commit("chore(release): 1.1.0 (#99)", {"VERSION": "1.1.0\n"})
    result = _run(repo.path, DRIFT)
    assert result.returncode == 1


def _skills_release(repo: Repo, recut: str = "v0.4.14") -> None:
    repo.commit("docs(skills): seed", {"skills/x/SKILL.md": "seed\n"})
    repo.commit("docs(skills): correct margin guidance (#10)", {
        "skills/x/SKILL.md": "corrected\n"})
    repo.commit("chore(release): 1.1.0 (#99)", {
        "VERSION": "1.1.0\n",
        "docs/CHANGELOG.md": _entry(
            "1.1.0", f"<!-- plugin-bundle-recut: {recut} -->\n\n- **skills:** corrected (#10)"),
    })


def test_a_declared_plugin_recut_clears_the_skills_series(repo: Repo, tmp_path: Path):
    """Without this the gate was unsatisfiable: correct mirroring stayed red."""
    _skills_release(repo)
    result = _run(repo.path, DRIFT, env=_published_plugin(tmp_path, repo, **{"v0.4.14": "same"}))
    assert result.returncode == 0, result.stdout
    assert "carried by plugin v0.4.14" in result.stdout
    assert "fingerprint verified" in result.stdout


def test_a_declared_plugin_that_ships_another_bundle_blocks_the_release(repo: Repo, tmp_path: Path):
    """v5.1.1 first named plugin v0.4.75, which lacked a later skills change, and passed."""
    _skills_release(repo)
    result = _run(repo.path, DRIFT, env=_published_plugin(
        tmp_path, repo, **{"v0.4.14": "# aggregate: stale\nabc  x/SKILL.md\n"}))
    assert result.returncode == 1
    assert "plugin v0.4.14 ships a different skills bundle than this tree" in result.stdout


def test_a_declared_plugin_that_is_not_tagged_yet_blocks_the_release(repo: Repo, tmp_path: Path):
    _skills_release(repo, recut="v0.4.15")
    result = _run(repo.path, DRIFT, env=_published_plugin(tmp_path, repo, **{"v0.4.14": "same"}))
    assert result.returncode == 1
    assert "could not read plugin v0.4.15's skills fingerprint" in result.stdout
    assert "tag the plugin release before naming it" in result.stdout


def test_a_mismatched_plugin_is_advisory_off_a_release_tree(repo: Repo, tmp_path: Path):
    _skills_release(repo)
    repo.tag("v1.1.0")
    repo.commit("docs(skills): later guidance (#11)", {"skills/x/SKILL.md": "later\n"})
    result = _run(repo.path, DRIFT, env=_published_plugin(tmp_path, repo, **{"v0.4.14": "# other\n"}))
    assert result.returncode == 0
    assert "advisory" in result.stdout


def test_an_already_bumped_series_is_not_blocking(repo: Repo):
    _with_sdk(repo, "0.1.0")
    repo.commit("feat(sdk): new method (#10)", {
        "agents/sdk/pyproject.toml": SDK_PYPROJECT.format(version="0.2.0"),
    })
    repo.commit("chore(release): 1.1.0 (#99)", {"VERSION": "1.1.0\n"})
    result = _run(repo.path, DRIFT)
    assert result.returncode == 0
    assert "newer than the published 0.1.0" in result.stdout


def test_drift_is_advisory_off_a_release_tree(repo: Repo):
    """VERSION already tagged means this is ordinary work, not a release."""
    _with_sdk(repo, "0.1.0")
    repo.commit("feat(sdk): new method (#10)", {
        "agents/sdk/pyproject.toml": SDK_PYPROJECT.format(version="0.1.0"),
        "agents/sdk/src/client.py": "def delegate(): ...\n",
    })
    result = _run(repo.path, DRIFT)
    assert result.returncode == 0
    assert "advisory" in result.stdout


def test_a_changed_skills_bundle_asks_for_a_plugin_re_cut(repo: Repo):
    repo.commit("docs(skills): correct margin guidance (#10)", {
        "skills/governance-fundamentals/SKILL.md": "margin is a threshold distance\n",
    })
    repo.commit("chore(release): 1.1.0 (#99)", {"VERSION": "1.1.0\n"})
    result = _run(repo.path, DRIFT)
    assert result.returncode == 1
    assert "plugin skills bundle" in result.stdout
    assert "plugin-bundle-recut" in result.stdout


def test_an_attestation_only_touch_does_not_block_the_skills_series(repo: Repo):
    """skills/.attestations/*.json are omitted from the skills_manifest.py bundle
    fingerprint so attestation-only re-stamps do not force a plugin recut."""
    repo.commit("docs(skills): seed", {"skills/x/SKILL.md": "seed\n"})
    repo.tag("v1.0.1")
    repo.commit(
        "chore(skills): re-stamp attestation after server file move (#10)",
        {"skills/.attestations/x/20261025T000000Z-deadbeef.json": "{}\n"},
    )
    repo.commit("chore(release): 1.1.0 (#99)", {"VERSION": "1.1.0\n"})
    result = _run(repo.path, DRIFT)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "level with its tag" in result.stdout

    # A real SKILL.md edit alongside an attestation re-stamp still blocks:
    repo._git("reset", "--hard", "HEAD~1")
    repo.commit(
        "docs(skills): update guidance (#11)",
        {
            "skills/x/SKILL.md": "updated guidance\n",
            "skills/.attestations/x/20261025T000001Z-cafebabe.json": "{}\n",
        },
    )
    repo.commit("chore(release): 1.1.0 (#99)", {"VERSION": "1.1.0\n"})
    blocked = _run(repo.path, DRIFT)
    assert blocked.returncode == 1
    assert "plugin skills bundle" in blocked.stdout



def test_post_release_sdk_or_skills_commit_before_tagging_does_not_block_drift(repo: Repo):
    """Commits landing after the release commit belong to the next release."""
    _with_sdk(repo, "0.1.0")
    repo.commit("docs(skills): seed", {"skills/x/SKILL.md": "seed\n"})
    repo.tag("v1.0.1")
    repo.commit("chore(release): 1.1.0 (#99)", {
        "VERSION": "1.1.0\n",
        "docs/CHANGELOG.md": _entry("1.1.0", "- **things:** release (#99)"),
    })
    # Post-release commit touches both SDK and skills before v1.1.0 is tagged:
    repo.commit("feat(sdk): post-release (#100)", {
        "agents/sdk/src/client.py": "def next_release(): ...\n",
        "skills/x/SKILL.md": "post-release edit\n",
    })
    result = _run(repo.path, DRIFT)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "level with its tag" in result.stdout


# --- published claims -------------------------------------------------------


CLAIMS = REPO_ROOT / "scripts/ci/published_claims.py"

COMPAT = "| `unitares-sdk` | `{v}` | Install with `pip install unitares-sdk=={v}`. |\n"
SITE = "Python SDK {v}\n\n```bash\npython -m pip install unitares-sdk=={v}\n```\n"


def _install_release(repo: Repo) -> None:
    from scripts.ci import install_docs

    repo.commit("promote", {
        "VERSION": "2.0.0\n",
        "PUBLISHED_VERSION": "2.0.0\n",
        "src/local_install.py": (
            '_SWITCHES = {"file_claims": _Switch(True)}\n'
            'parser.add_argument("command", choices=("stop", "status"))\n'
        ),
        "src/tool_modes.py": 'PROGRESSIVE_MODE_TOOLS: set[str] = {"start_session"}\n',
        "docker-compose.yml": '  UNITARES_KNOWLEDGE_BACKEND: ${UNITARES_KNOWLEDGE_BACKEND:-age}\n',
        "README.md": "`uvx unitares status`\n",
        "unitares/README.md": "`uvx unitares stop`\n",
        "docs/install/CHOOSING_INSTALLATION.md": "`uvx unitares`\n",
        "docs/guides/CONSULT.md": "uvx unitares starts a server. Try `force_new=true`.\n",
        "docs/integration/MCP_CLIENTS.md": "`start_session(force_new=true)`\n",
        install_docs.MANUAL: f"keep this\n{install_docs.BEGIN}\n{install_docs.END}\nand this\n",
    })
    repo.tag("v2.0.0")
    repo.write("src/local_install.py", (
        '_SWITCHES = {"file_claims": _Switch(True), "search_by_meaning": _Switch(True)}\n'
        'parser.add_argument("command", choices=("stop", "status", "connect"))\n'
    ))
    repo.write("src/tool_modes.py", 'PROGRESSIVE_MODE_TOOLS = {"start_session", "file_claim"}\n')
    repo.write("docker-compose.yml", (
        '  UNITARES_KNOWLEDGE_BACKEND: ${UNITARES_KNOWLEDGE_BACKEND:-postgres}\n'
        '  UNITARES_EMBEDDING_RUNTIME: ${UNITARES_EMBEDDING_RUNTIME:-numpy}\n'
    ))
    install_docs.sync(repo.path, write=True)


def test_install_table_advances_only_on_promotion(repo: Repo, monkeypatch):
    from scripts.ci import compat_component_rows, install_docs

    _claims_repo(repo, "0.2.0", ["sdk-v0.2.0"])
    manual = repo.path / install_docs.MANUAL
    old = manual.read_text()
    assert "| No | Yes |" in old and "| `unset` | `numpy` |" in old
    assert "| Use manual commands | `uvx --from . unitares connect` |" in old
    assert "| Unavailable | On by default." in old
    repo.commit("prepare", {"VERSION": "3.0.0\n"})
    repo.tag("v3.0.0")
    install_docs.sync(repo.path)
    assert manual.read_text() == old
    repo.write("PUBLISHED_VERSION", "3.0.0\n")
    failed = _run(repo.path, CLAIMS)
    assert failed.returncode == 1 and "stale install table" in failed.stderr

    # Exercise promotion without the independent SDK and plugin network requests.
    monkeypatch.setattr(compat_component_rows, "regenerate", lambda *args: [])
    assert compat_component_rows.main(["--root", str(repo.path), "--version", "3.0.0",
                                       "--release-tag", "v3.0.0"]) == 0
    updated = manual.read_text()
    assert "| Yes | Yes |" in updated and "| `numpy` | `numpy` |" in updated
    assert updated.startswith("keep this\n") and updated.endswith("\nand this\n")
    install_docs.sync(repo.path, write=True)
    assert manual.read_text() == updated
    assert _run(repo.path, CLAIMS).returncode == 0


@pytest.mark.parametrize(("path", "example", "error"), [
    ("README.md", "`uvx  unitares connect`", "unsupported uvx unitares command"),
    ("docs/install/CHOOSING_INSTALLATION.md", "`search_by_meaning = false`", "unsupported local setting"),
    ("docs/integration/MCP_CLIENTS.md", "```bash\nuvx unitares future\n```", "unsupported uvx"),
    ("docs/guides/CONSULT.md", "`other_models = false`", "unsupported local setting"),
    ("unitares/README.md", "`file_claim = true`", "unsupported local setting"),
    ("PUBLISHED_VERSION", "3.0.0", "Fetch the release tags"),
    ("docs/manual/02-install.md", "gone", "expected one marked"),
    ("src/local_install.py", "_SWITCHES = load_settings()", "expected a literal"),
])
def test_install_claims_fail_closed(repo: Repo, path: str, example: str, error: str):
    _claims_repo(repo, "0.2.0", ["sdk-v0.2.0"])
    repo.write(path, example)
    result = _run(repo.path, CLAIMS)
    assert result.returncode == 1 and error in result.stderr, result.stderr


@pytest.mark.parametrize("example", [
    "`uvx unitares stop && uvx unitares connect`\n",
    "```bash\nuvx unitares status; uvx unitares future\n```\n",
])
def test_chained_command_error_names_real_line_below_table(repo: Repo, example: str):
    from scripts.ci import install_docs

    _claims_repo(repo, "0.2.0", ["sdk-v0.2.0"])
    manual = repo.path / install_docs.MANUAL
    previous = manual.read_text()
    manual.write_text(previous + example)
    line = len(previous.splitlines()) + (2 if example.startswith("```") else 1)
    result = _run(repo.path, CLAIMS)
    assert result.returncode == 1
    assert f"{install_docs.MANUAL}:{line}: unsupported uvx" in result.stderr


@pytest.mark.parametrize("pin", ["1.0.0", "3.0.0"])
def test_invalid_pin_stops_before_registry_queries_or_edits(repo: Repo, monkeypatch, pin: str):
    from scripts.ci import compat_component_rows

    _install_release(repo)
    repo.write("PUBLISHED_VERSION", pin + "\n")
    monkeypatch.setattr(compat_component_rows, "regenerate",
                        lambda *args: pytest.fail("started updating pins before validation"))
    assert compat_component_rows.main(["--root", str(repo.path), "--version", "3.0.0",
                                       "--release-tag", "v3.0.0"]) == 1


def _claims_repo(repo: Repo, advertised: str, tags: list[str], site: str | None = None) -> None:
    _install_release(repo)
    repo.write("docs/COMPATIBILITY.md", COMPAT.format(v=advertised))
    repo.write("docs/public-site/index.md", SITE.format(v=site or advertised))
    repo.commit("docs: advertise the SDK", {})
    for tag in tags:
        repo._git("tag", "-a", tag, "-m", tag)


def test_an_advertised_version_with_a_tag_passes(repo: Repo):
    _claims_repo(repo, "0.2.0", ["sdk-v0.1.0", "sdk-v0.2.0"])
    result = _run(repo.path, CLAIMS)
    assert result.returncode == 0
    assert "0.2.0 is published" in result.stdout


def test_an_advertised_version_with_no_tag_fails(repo: Repo):
    """The live 2026-08-21 bug: pyproject bumped, docs followed, PyPI did not."""
    _claims_repo(repo, "0.2.1", ["sdk-v0.1.0", "sdk-v0.2.0"])
    result = _run(repo.path, CLAIMS)
    assert result.returncode == 1
    assert "no sdk-v0.2.1 tag" in result.stdout


def test_surfaces_advertising_different_versions_fail(repo: Repo):
    _claims_repo(repo, "0.2.0", ["sdk-v0.1.0", "sdk-v0.2.0"], site="0.1.0")
    result = _run(repo.path, CLAIMS)
    assert result.returncode == 1
    assert "advertise different" in result.stdout


def test_missing_tags_fail_rather_than_skip(repo: Repo):
    """"I could not check" must not share an exit code with "the claim is fine"."""
    _claims_repo(repo, "0.2.0", [])
    result = _run(repo.path, CLAIMS)
    assert result.returncode == 1
    assert "cannot verify" in result.stderr


def test_the_plugin_is_compared_with_the_release_commits_skills_not_a_later_change(repo: Repo, tmp_path: Path):
    """A skills change merged after the release commit belongs to the next release."""
    _skills_release(repo)
    served = _published_plugin(tmp_path, repo, **{"v0.4.14": "same"})  # mirrors the release commit
    repo.commit("docs(skills): later guidance (#12)", {"skills/x/SKILL.md": "later\n"})
    result = _run(repo.path, DRIFT, env=served)
    assert result.returncode == 0, result.stdout
    assert "fingerprint verified" in result.stdout


def test_a_plugin_mirroring_a_later_change_does_not_clear_the_release(repo: Repo, tmp_path: Path):
    _skills_release(repo)
    repo.commit("docs(skills): later guidance (#12)", {"skills/x/SKILL.md": "later\n"})
    served = _published_plugin(tmp_path, repo, **{"v0.4.14": "same"})  # mirrors HEAD, not the release
    result = _run(repo.path, DRIFT, env=served)
    assert result.returncode == 1
    assert "ships a different skills bundle" in result.stdout


def test_a_reason_and_its_sentence_come_from_the_same_declaration(repo: Repo):
    """Two declarations for one PR: the last reason and the last sentence win together."""
    repo.commit("feat: alpha (#10)")
    repo.commit("refactor: beta (#12)", {"src/beta.py": "beta\n"})
    _release(repo, cited=("- **things:** alpha (#10)\n\n"
                          "<!-- changelog-coverage-exempt: #12 no-user-effect -->\n"
                          "<!-- #12: beta only renames a private helper inside the module. -->\n"
                          "<!-- changelog-coverage-exempt: #12 superseded -->\n"
                          "<!-- #12: beta is reverted before any release shipped it. -->"))
    result = _run(repo.path, COVERAGE)
    assert result.returncode == 0, result.stdout
    assert "claimed: #12 superseded" in result.stdout
    assert "why: beta is reverted before any release shipped it." in result.stdout
