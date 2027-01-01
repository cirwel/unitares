"""The per-PR changelog entry check (scripts/ci/changelog_entry.py).

Run the way CI runs it: as a subprocess against a throwaway repository with a
`pr` branch checked out and `master` as the base.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = {
    "scripts/ci/changelog_entry.py": REPO_ROOT / "scripts/ci/changelog_entry.py",
    "scripts/ci/changelog_coverage.py": REPO_ROOT / "scripts/ci/changelog_coverage.py",
    "scripts/dev/changelog_assemble.py": REPO_ROOT / "scripts/dev/changelog_assemble.py",
}
CI_ENV = ("GITHUB_EVENT_NAME", "PR_AUTHOR", "PR_TITLE", "PR_NUMBER", "PR_CREATED_AT",
          "GITHUB_HEAD_REF", "GITHUB_STEP_SUMMARY")
ENTRY = "docs/changelog.d/added-mine.md"
EXEMPT = "docs/changelog.d/exempt-mine.md"
WHY = "the helper is imported only by the test suite and ships in no package."


class Repo:
    def __init__(self, path: Path):
        self.path = path
        self.git("init", "-q", "-b", "master")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "user.name", "Test")

    def git(self, *args: str, env: dict[str, str] | None = None) -> str:
        return subprocess.run(["git", "-C", str(self.path), *args], capture_output=True,
                              text=True, check=True, env={**os.environ, **(env or {})}
                              ).stdout.strip()

    def commit(self, subject: str, files: dict[str, str | None], date: str | None = None) -> None:
        for relative, content in files.items():
            target = self.path / relative
            if content is None:
                target.unlink()
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        self.git("add", "-A")
        env = {"GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date} if date else None
        self.git("commit", "-q", "-m", subject, env=env)


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    """master: a release tag, one merged PR (#20) with its entry, then `pr` checked out."""
    r = Repo(tmp_path)
    r.commit("chore: seed", {"VERSION": "1.0.0\n", "src/app.py": "v1\n",
                              "docs/changelog.d/README.md": "# fragments\n"})
    r.git("tag", "-a", "v1.0.0", "-m", "v1.0.0")
    r.commit("feat: alpha (#20)", {"src/alpha.py": "alpha\n",
                                   "docs/changelog.d/added-alpha.md": "- **alpha:** new.\n"})
    r.git("checkout", "-q", "-b", "pr")
    return r


def run(repo: Repo, **env: str) -> subprocess.CompletedProcess:
    for relative, source in SCRIPTS.items():
        target = repo.path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
    environment = {k: v for k, v in os.environ.items() if k not in CI_ENV}
    environment.update({"GITHUB_EVENT_NAME": "pull_request", "PR_NUMBER": "30", **env})
    return subprocess.run(
        [sys.executable, str(repo.path / "scripts/ci/changelog_entry.py"), "--base", "master"],
        capture_output=True, text=True, cwd=repo.path, env=environment)


def test_a_shipped_change_without_an_entry_fails_and_says_how_to_fix_it(repo: Repo):
    repo.commit("feat: mine", {"src/app.py": "v2\n"})
    result = run(repo)
    assert result.returncode == 1
    assert "src/app.py" in result.stderr
    assert "docs/changelog.d/<section>-<slug>.md" in result.stderr
    assert "exempt-<slug>.md" in result.stderr
    assert "#30" in result.stderr


def test_an_added_entry_passes(repo: Repo):
    repo.commit("feat: mine", {"src/app.py": "v2\n", ENTRY: "- **mine:** new.\n"})
    result = run(repo)
    assert result.returncode == 0, result.stderr
    assert f"entry: {ENTRY}" in result.stdout


@pytest.mark.parametrize("path", [
    "tests/test_app.py",
    "agents/sdk/tests/test_client.py",
    "elixir/lease_plane/test/lease_test.exs",
    ".github/workflows/ci.yml",
    "scripts/dev/check_fleet_identity_leak.py",
    "docs/proposals/active/idea.md",
    "AGENTS.md",
])
def test_internal_paths_need_no_entry(repo: Repo, path: str):
    repo.commit("test: mine", {path: "x\n"})
    result = run(repo)
    assert result.returncode == 0, result.stderr
    assert "only internal paths" in result.stdout


@pytest.mark.parametrize("path", [
    ".github/workflows/publish-sdk.yml",
    ".github/workflows/promote-release.yml",
    ".github/workflows/public-pages.yml",
    ".github/workflows/review-gate.yml",
    "scripts/dev/apply_migrations.py",
    "scripts/dev/review_gate.py",
    "scripts/ci/compat_published_row.py",
    "tests/accountability_journey/incident-v0.json",
    "docs/operations/OPERATOR_RUNBOOK.md",
    "docs/public-site/index.md",
    "skills/knowledge-graph/SKILL.md",
    "brand-new-top-level/file.txt",
])
def test_shipped_paths_include_release_workflows_and_anything_unlisted(repo: Repo, path: str):
    repo.commit("chore: mine", {path: "x\n"})
    assert run(repo).returncode == 1


def test_an_exemption_claim_passes_and_is_printed_beside_the_paths_it_covers(repo: Repo):
    repo.commit("refactor: mine", {"src/app.py": "v2\n", EXEMPT: f"no-user-effect: {WHY}\n"})
    result = run(repo)
    assert result.returncode == 0, result.stderr
    assert f"exemption: no-user-effect: {WHY}" in result.stdout
    assert "covers shipped path: src/app.py" in result.stdout


@pytest.mark.parametrize("body", [
    "no-user-effect\n",
    "no-user-effect: tidy\n",
    "covered-elsewhere: described under the alpha entry already.\n",
    "release-chore: this is the release bookkeeping for one point oh.\n",
])
def test_an_exemption_without_a_reason_and_sentence_does_not_count(repo: Repo, body: str):
    repo.commit("refactor: mine", {"src/app.py": "v2\n", EXEMPT: body})
    result = run(repo)
    assert result.returncode == 1
    assert "not a valid exemption" in result.stderr


def test_a_follow_up_may_cite_its_number_in_an_existing_entry(repo: Repo):
    repo.commit("fix: alpha follow-up", {
        "src/alpha.py": "alpha2\n",
        "docs/changelog.d/added-alpha.md": "- **alpha:** new, and its edge case (#30).\n"})
    result = run(repo, PR_NUMBER="30")
    assert result.returncode == 0, result.stderr
    assert "cites #30" in result.stdout


def test_editing_an_existing_entry_without_citing_this_pr_does_not_count(repo: Repo):
    repo.commit("fix: alpha follow-up", {
        "src/alpha.py": "alpha2\n",
        "docs/changelog.d/added-alpha.md": "- **alpha:** new, and its edge case.\n"})
    assert run(repo, PR_NUMBER="30").returncode == 1


def test_citing_a_longer_number_is_not_citing_this_one(repo: Repo):
    repo.commit("fix: alpha follow-up", {
        "src/alpha.py": "alpha2\n",
        "docs/changelog.d/added-alpha.md": "- **alpha:** new (#300).\n"})
    assert run(repo, PR_NUMBER="30").returncode == 1


def test_a_revert_of_an_unreleased_change_may_declare_it_superseded(repo: Repo):
    repo.commit("revert: alpha", {
        "src/alpha.py": None,
        "docs/changelog.d/added-alpha.md": None,
        EXEMPT: "superseded #20: alpha is reverted before any release shipped it.\n"})
    result = run(repo)
    assert result.returncode == 0, result.stderr
    assert "exemption: superseded #20" in result.stdout


def test_a_revert_of_a_released_change_needs_an_entry(repo: Repo):
    """#20 shipped in a release cut on master after this branch forked."""
    repo.git("checkout", "-q", "master")
    repo.commit("chore(release): prepare 1.1.0 (#21)", {
        "VERSION": "1.1.0\n", "docs/changelog.d/added-alpha.md": None})
    repo.git("tag", "-a", "v1.1.0", "-m", "v1.1.0")
    repo.git("checkout", "-q", "pr")
    repo.commit("revert: alpha", {
        "src/alpha.py": None, "docs/changelog.d/added-alpha.md": None,
        EXEMPT: "superseded #20: alpha is reverted, it shipped in one point one.\n"})
    result = run(repo)
    assert result.returncode == 1
    assert "did not merge after the last release" in result.stderr


def test_a_cut_but_untagged_release_counts_as_released(repo: Repo):
    repo.git("checkout", "-q", "master")
    repo.commit("chore(release): prepare 1.1.0 (#21)", {
        "VERSION": "1.1.0\n", "docs/changelog.d/added-alpha.md": None})
    repo.git("checkout", "-q", "pr")
    repo.git("merge", "-q", "--no-edit", "master")
    repo.commit("revert: alpha", {
        "src/alpha.py": None,
        EXEMPT: "superseded #20: alpha is reverted before the tag was pushed.\n"})
    assert run(repo).returncode == 1


def test_a_revert_must_delete_the_reverted_entry(repo: Repo):
    repo.commit("revert: alpha", {
        "src/alpha.py": None,
        EXEMPT: "superseded #20: alpha is reverted before any release shipped it.\n"})
    result = run(repo)
    assert result.returncode == 1
    assert "its fragment docs/changelog.d/added-alpha.md is still here" in result.stderr


def test_an_exemption_with_a_double_hyphen_does_not_count(repo: Repo):
    repo.commit("refactor: mine", {
        "src/app.py": "v2\n",
        EXEMPT: "no-user-effect: renames a helper -- nothing else changes at all.\n"})
    result = run(repo)
    assert result.returncode == 1
    assert "may not contain `--`" in result.stderr


def test_a_dependabot_branch_name_alone_is_not_an_exemption(repo: Repo):
    repo.commit("build(deps-dev): bump tool from 1 to 2", {"pyproject.toml": "[project]\n"})
    result = run(repo, GITHUB_HEAD_REF="dependabot/pip/tool-2", PR_AUTHOR="unitares-agents[bot]",
                 PR_TITLE="build(deps-dev): bump tool from 1 to 2")
    assert result.returncode == 1


def test_a_retitled_dependabot_pr_is_not_an_exemption(repo: Repo):
    repo.commit("fix: change the container command", {"Dockerfile": "CMD [\"serve\"]\n"})
    result = run(repo, PR_AUTHOR="dependabot[bot]", PR_TITLE="fix: change the container command")
    assert result.returncode == 1


def test_an_entry_and_a_no_user_effect_claim_contradict(repo: Repo):
    repo.commit("feat: mine", {"src/app.py": "v2\n", ENTRY: "- **mine:** new.\n",
                               EXEMPT: f"no-user-effect: {WHY}\n"})
    result = run(repo)
    assert result.returncode == 1
    assert "keep the one that is true" in result.stderr


def test_the_release_pull_request_is_exempt(repo: Repo):
    repo.commit("chore(release): prepare 1.1.0", {
        "VERSION": "1.1.0\n", "docs/changelog.d/added-alpha.md": None, "src/app.py": "v2\n"})
    result = run(repo)
    assert result.returncode == 0, result.stderr
    assert "changes VERSION or PUBLISHED_VERSION" in result.stdout


def test_a_release_title_alone_is_not_an_exemption(repo: Repo):
    repo.commit("chore(release): publish 1.0.0", {"src/app.py": "v2\n"})
    assert run(repo, PR_TITLE="chore(release): publish 1.0.0").returncode == 1


def test_an_inert_dependabot_bump_is_exempt(repo: Repo):
    repo.commit("build(deps): bump actions/checkout from 4 to 5",
                {".github/workflows/ci.yml": "uses: actions/checkout@v5\n",
                 "Dockerfile": "FROM python@sha256:abc\n"})
    result = run(repo, PR_AUTHOR="dependabot[bot]",
                 PR_TITLE="build(deps): bump actions/checkout from 4 to 5")
    assert result.returncode == 0, result.stderr
    assert "inert" in result.stdout


def test_a_dependabot_major_runtime_bump_is_held_to_an_entry(repo: Repo):
    repo.commit("build(deps): bump mcp from 1.29.0 to 2.1.1",
                {"requirements.txt": "mcp==2.1.1\n"})
    result = run(repo, PR_AUTHOR="dependabot[bot]",
                 PR_TITLE="build(deps): bump mcp from 1.29.0 to 2.1.1")
    assert result.returncode == 1
    assert "major move" in result.stderr


def test_a_pr_opened_before_the_check_landed_is_exempt(repo: Repo):
    repo.git("checkout", "-q", "master")
    repo.commit("ci: changelog entry check (#25)",
                {"scripts/ci/changelog_entry.py": "# landed\n"}, date="2027-01-02T00:00:00+00:00")
    repo.git("checkout", "-q", "pr")
    repo.git("merge", "-q", "--no-edit", "master")
    repo.commit("feat: mine", {"src/app.py": "v2\n"})
    result = run(repo, PR_CREATED_AT="2027-01-01T12:00:00Z")
    assert result.returncode == 0, result.stderr
    assert "before this check landed" in result.stdout
    assert run(repo, PR_CREATED_AT="2027-01-03T12:00:00Z").returncode == 1


def test_other_events_are_a_quiet_pass(repo: Repo):
    repo.commit("feat: mine", {"src/app.py": "v2\n"})
    result = run(repo, GITHUB_EVENT_NAME="push")
    assert result.returncode == 0
    assert "skipping" in result.stdout


def test_the_step_summary_names_the_missing_entry(repo: Repo, tmp_path: Path):
    repo.commit("feat: mine", {"src/app.py": "v2\n"})
    summary = tmp_path / "summary.md"
    run(repo, GITHUB_STEP_SUMMARY=str(summary))
    text = summary.read_text(encoding="utf-8")
    assert "### Changelog entry" in text and "src/app.py" in text


def test_the_workflow_runs_the_check_on_pull_requests_with_the_title_in_the_environment():
    workflow = (REPO_ROOT / ".github/workflows/release-seams.yml").read_text(encoding="utf-8")
    step = workflow.split("- name: PRs that change shipped paths add a changelog entry", 1)[1]
    step = step.split("- name:", 1)[0]
    assert "if: github.event_name == 'pull_request'" in step
    assert "PR_TITLE: ${{ github.event.pull_request.title }}" in step
    assert "python scripts/ci/changelog_entry.py" in step
    run_line = next(line for line in step.splitlines() if "run:" in line)
    assert "${{" not in run_line


# --- the internal-path list against what users run ---------------------------

sys.path.insert(0, str(REPO_ROOT / "scripts" / "ci"))
import changelog_coverage  # noqa: E402

TRACKED = set(subprocess.run(["git", "-C", str(REPO_ROOT), "ls-files"], capture_output=True,
                             text=True, check=True).stdout.splitlines())
# `./scripts/x` and `scripts/x` alike; a nested `elixir/app/scripts/x` yields
# a `scripts/x` that is not a tracked file and so is ignored.
SCRIPT_REF = re.compile(r"(?<![\w.-])(scripts/[\w.-]+(?:/[\w.-]+)*)")
SIBLING_IMPORT = re.compile(r"^\s*(?:from \.?\s*import|import|from)\s+\.?(\w+)", re.MULTILINE)


def _user_facing_sources() -> list[str]:
    """Files whose `scripts/...` references an operator, a site build or a publish runs."""
    workflows = [f for f in TRACKED if f.startswith(".github/workflows/")
                 and not changelog_coverage.is_internal(f)]
    return sorted(workflows + [f for f in TRACKED if f == "scripts/unitares" or f.startswith(
        ("scripts/install/", "docs/install/", "docs/manual/", "docs/guides/"))])


def test_the_sources_cover_the_publishing_workflows():
    sources = _user_facing_sources()
    for workflow in ("publish-sdk.yml", "promote-release.yml", "public-pages.yml",
                     "plugin-skill-sync.yml"):
        assert f".github/workflows/{workflow}" in sources
    assert "scripts/unitares" in sources


def test_every_script_users_run_is_shipped():
    """A script a shipped workflow, the CLI, the installer or the install, manual
    and guide docs run must not be internal: a change to it would skip both gates."""
    internal = {}
    run = set()
    for source in _user_facing_sources():
        text = (REPO_ROOT / source).read_text(encoding="utf-8", errors="replace")
        for ref in SCRIPT_REF.findall(text):
            ref = ref.rstrip(".")
            if ref in TRACKED:
                run.add(ref)
                if changelog_coverage.is_internal(ref):
                    internal.setdefault(ref, source)
    # A module a shipped script imports from its own directory runs with it.
    for script in sorted(path for path in run if path.endswith(".py")):
        text = (REPO_ROOT / script).read_text(encoding="utf-8", errors="replace")
        folder = script.rsplit("/", 1)[0]
        for name in SIBLING_IMPORT.findall(text):
            sibling = f"{folder}/{name}.py"
            if sibling in TRACKED and changelog_coverage.is_internal(sibling):
                internal.setdefault(sibling, script)
    assert internal == {}, f"internal but run by users (path <- source): {internal}"


def test_every_public_site_input_is_shipped():
    workflow = (REPO_ROOT / ".github/workflows/public-pages.yml").read_text(encoding="utf-8")
    block = workflow.split("paths:", 1)[1].split("workflow_dispatch", 1)[0]
    inputs = [line.strip().strip("-").strip().strip('"').strip("'")
              for line in block.splitlines() if line.strip().startswith("- ")]
    assert inputs, "public-pages.yml lost its paths filter"
    for entry in inputs:
        literal = entry.split("*", 1)[0]
        matches = [f for f in TRACKED if f == entry or (f.startswith(literal) and "*" in entry)]
        for path in matches:
            assert not changelog_coverage.is_internal(path), (entry, path)


def test_renaming_an_existing_entry_is_not_a_new_entry(repo: Repo):
    """The assembler credits a renamed fragment to the PR that first added it."""
    repo.commit("fix: alpha edge case", {
        "src/alpha.py": "alpha2\n",
        "docs/changelog.d/added-alpha.md": None,
        "docs/changelog.d/fixed-alpha.md": "- **alpha:** new.\n"})
    assert run(repo, PR_NUMBER="30").returncode == 1


def test_an_entry_rewritten_under_a_new_name_is_a_new_entry(repo: Repo):
    """Only `git mv` keeps a fragment's PR; rewritten text is this PR's entry,
    as the assembler also reads it."""
    repo.commit("fix: alpha edge case", {
        "src/alpha.py": "alpha2\n",
        "docs/changelog.d/added-alpha.md": None,
        "docs/changelog.d/fixed-alpha.md": "- **alpha:** new, and its edge case.\n"})
    result = run(repo, PR_NUMBER="30")
    assert result.returncode == 0, result.stderr
    assert "entry: docs/changelog.d/fixed-alpha.md" in result.stdout


def test_a_revert_whose_claim_resembles_the_deleted_one_is_still_its_own(repo: Repo):
    long = ("no-user-effect: moves the internal helper into src/beta.py so only\n"
            "the test suite imports it and nothing ships to users at all.\n")
    repo.git("checkout", "-q", "master")
    repo.commit("refactor: beta (#22)", {"src/beta.py": "beta\n",
                                         "docs/changelog.d/exempt-beta.md": long})
    repo.git("checkout", "-q", "pr")
    repo.git("merge", "-q", "--no-edit", "master")
    repo.commit("revert: beta", {
        "src/beta.py": None,
        "docs/changelog.d/exempt-beta.md": None,
        "docs/changelog.d/exempt-revert-beta.md": (
            "superseded #22: moves the internal helper into src/beta.py so only\n"
            "the test suite imports it and nothing ships to users at all.\n")})
    result = run(repo)
    assert result.returncode == 0, result.stderr
    assert "exemption: superseded #22" in result.stdout


def test_a_citation_inside_an_html_comment_does_not_count(repo: Repo):
    """The release gate reads citations from prose only."""
    repo.commit("fix: alpha follow-up", {
        "src/alpha.py": "alpha2\n",
        "docs/changelog.d/added-alpha.md": "- **alpha:** new.\n<!-- #30 -->\n"})
    assert run(repo, PR_NUMBER="30").returncode == 1


def test_the_pin_pull_request_after_promotion_is_exempt(repo: Repo):
    repo.commit("chore(release): publish v1.0.0", {
        "PUBLISHED_VERSION": "1.0.0\n", "docs/COMPATIBILITY.md": "pins\n",
        "docs/manual/02-install.md": "pip install x==1.0.0\n"})
    result = run(repo, PR_TITLE="chore(release): publish v1.0.0")
    assert result.returncode == 0, result.stderr


def test_a_revert_must_delete_the_reverted_exemption_too(repo: Repo):
    repo.git("checkout", "-q", "master")
    repo.commit("refactor: beta (#22)", {
        "src/beta.py": "beta\n", "docs/changelog.d/exempt-beta.md": f"no-user-effect: {WHY}\n"})
    repo.git("checkout", "-q", "pr")
    repo.git("merge", "-q", "--no-edit", "master")
    repo.commit("revert: beta", {
        "src/beta.py": None,
        "docs/changelog.d/exempt-revert-beta.md": "superseded #22: beta is reverted before any release shipped it.\n"})
    result = run(repo)
    assert result.returncode == 1
    assert "docs/changelog.d/exempt-beta.md is still here" in result.stderr


def test_an_internal_only_pr_still_has_its_exemptions_checked(repo: Repo):
    """A released change declared superseded on a tests-only PR still fails."""
    repo.git("checkout", "-q", "master")
    repo.commit("chore(release): prepare 1.1.0 (#21)", {
        "VERSION": "1.1.0\n", "docs/changelog.d/added-alpha.md": None})
    repo.git("checkout", "-q", "pr")
    repo.git("merge", "-q", "--no-edit", "master")
    repo.commit("test: drop alpha's test", {
        "tests/test_alpha.py": "x\n",
        EXEMPT: "superseded #20: alpha is reverted, it shipped in one point one.\n"})
    result = run(repo)
    assert result.returncode == 1
    assert "did not merge after the last release" in result.stderr


def test_editing_an_existing_exemption_is_checked_too(repo: Repo):
    repo.git("checkout", "-q", "master")
    repo.commit("refactor: beta (#22)", {
        "src/beta.py": "beta\n", "docs/changelog.d/exempt-beta.md": f"no-user-effect: {WHY}\n"})
    repo.git("checkout", "-q", "pr")
    repo.git("merge", "-q", "--no-edit", "master")
    repo.commit("docs: reword beta's claim", {"docs/changelog.d/exempt-beta.md": "no-user-effect\n"})
    result = run(repo)
    assert result.returncode == 1
    assert "not a valid exemption" in result.stderr


def test_the_script_reference_pattern_reads_both_spellings():
    assert SCRIPT_REF.findall("run ./scripts/ci/x.py, then scripts/dev/y.sh") == [
        "scripts/ci/x.py", "scripts/dev/y.sh"]


def test_a_revert_must_delete_the_reverted_entry_even_after_a_rename(repo: Repo):
    repo.git("checkout", "-q", "master")
    repo.git("mv", "docs/changelog.d/added-alpha.md", "docs/changelog.d/fixed-alpha.md")
    repo.git("commit", "-q", "-m", "docs: file alpha under fixed (#23)")
    repo.git("checkout", "-q", "pr")
    repo.git("merge", "-q", "--no-edit", "master")
    repo.commit("revert: alpha", {
        "src/alpha.py": None,
        EXEMPT: "superseded #20: alpha is reverted before any release shipped it.\n"})
    result = run(repo)
    assert result.returncode == 1
    assert "docs/changelog.d/fixed-alpha.md is still here" in result.stderr


def test_the_workflow_reruns_the_check_when_a_pr_is_edited():
    workflow = (REPO_ROOT / ".github/workflows/release-seams.yml").read_text(encoding="utf-8")
    trigger = workflow.split("pull_request:", 1)[1].split("permissions:", 1)[0]
    assert "types: [ opened, synchronize, reopened, edited ]" in trigger


def test_a_revert_on_a_branch_head_that_merged_the_base_still_finds_the_entry(repo: Repo):
    """Run on the PR branch itself (not GitHub's merge ref) after merging the
    base into a branch with its own commits: #24's entry is still found."""
    repo.commit("wip: unrelated", {"src/app.py": "v2\n", ENTRY: "- **mine:** new.\n"})
    repo.git("checkout", "-q", "master")
    repo.commit("feat: gamma (#24)", {"src/gamma.py": "gamma\n",
                                      "docs/changelog.d/added-gamma.md": "- **gamma:** new.\n"})
    repo.git("checkout", "-q", "pr")
    repo.git("merge", "-q", "--no-ff", "--no-edit", "master")
    repo.commit("revert: gamma", {
        "src/gamma.py": None,
        EXEMPT: "superseded #24: gamma is reverted before any release shipped it.\n"})
    result = run(repo)
    assert result.returncode == 1
    assert "docs/changelog.d/added-gamma.md is still here" in result.stderr
