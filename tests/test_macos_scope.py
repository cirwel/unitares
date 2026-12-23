"""The macOS platform job may be skipped only for a docs-only pull request."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = yaml.safe_load((ROOT / ".github/workflows/tests.yml").read_text())
JOBS = WORKFLOW["jobs"]


def _scope_script() -> str:
    return next(s["run"] for s in JOBS["macos-scope"]["steps"] if s.get("id") == "scope")


def _run(tmp_path: Path, *, event: str = "pull_request", files: list[tuple[str, str]] | None = None,
         reported: int | None = None, gh_fails: bool = False) -> str:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    listing = tmp_path / "listing.tsv"
    rows = files or []
    listing.write_text("".join(f"{name}\t{previous}\n" for name, previous in rows))
    (bin_dir / "gh").write_text(
        "#!/bin/bash\n"
        'if [ "$GH_FAILS" = true ]; then exit 1; fi\n'
        'cat "$LISTING"\n'
    )
    (bin_dir / "gh").chmod(0o755)
    out = tmp_path / "out"
    summary = tmp_path / "summary"
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "RUNNER_TEMP": str(tmp_path),
        "GITHUB_OUTPUT": str(out),
        "GITHUB_STEP_SUMMARY": str(summary),
        "GITHUB_REPOSITORY": "cirwel/unitares",
        "EVENT_NAME": event,
        "PR_NUMBER": "1",
        "REPORTED_FILES": str(len(rows) if reported is None else reported),
        "LISTING": str(listing),
        "GH_FAILS": "true" if gh_fails else "false",
    }
    result = subprocess.run(["bash", "-e", "-o", "pipefail", "-c", _scope_script()],
                            env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    return dict(line.split("=", 1) for line in out.read_text().splitlines())["required"]


@pytest.mark.parametrize(
    ("files", "required"),
    [
        ([("README.md", ""), ("docs/guides/CONSULT.md", "")], "false"),
        ([("docs/changelog.d/documentation-x.md", ""), ("skills/governance-lifecycle/SKILL.md", "")], "false"),
        ([("docs/public-site/page.template.html", "")], "false"),
        ([("README.md", ""), ("src/substrate/peer_attestation.py", "")], "true"),
        ([("tests/test_uds_listener.py", "")], "true"),
        ([("scripts/unitares", "")], "true"),
        ([("requirements/full.txt", "")], "true"),
        ([(".github/workflows/tests.yml", "")], "true"),
        # A rename counts under both names: moving code into docs/ still changes code.
        ([("docs/notes.md", "src/lease_plane/canonicalize.py")], "true"),
    ],
)
def test_only_a_docs_only_pull_request_skips_the_macos_job(tmp_path, files, required):
    assert _run(tmp_path, files=files) == required


def test_pushes_and_merge_groups_always_run_it(tmp_path):
    for event in ("push", "merge_group"):
        case = tmp_path / event
        case.mkdir()
        assert _run(case, event=event, files=[("README.md", "")]) == "true"


def test_an_incomplete_or_unreadable_file_list_counts_as_code(tmp_path):
    (tmp_path / "short").mkdir()
    (tmp_path / "failed").mkdir()
    (tmp_path / "empty").mkdir()
    # GitHub lists at most 3,000 files; fewer rows than the reported count is not "docs only".
    assert _run(tmp_path / "short", files=[("README.md", "")], reported=3500) == "true"
    assert _run(tmp_path / "failed", files=[("README.md", "")], gh_fails=True) == "true"
    assert _run(tmp_path / "empty", files=[], reported=0) == "true"


def test_the_gate_accepts_a_skip_only_on_the_scope_decision():
    gate = JOBS["test"]
    assert "macos-scope" in gate["needs"] and "macos-platform" in gate["needs"]
    steps = {s["name"]: s for s in gate["steps"]}
    assert steps["Require the macOS scope decision"]["if"] == "${{ needs.macos-scope.result != 'success' }}"
    condition = steps["Require the macOS platform tests to pass"]["if"]
    assert "needs.macos-scope.outputs.required == 'false'" in condition
    assert "needs.macos-platform.result == 'skipped'" in condition
    platform = JOBS["macos-platform"]
    assert platform["needs"] == "macos-scope"
    assert platform["if"] == "${{ needs.macos-scope.outputs.required == 'true' }}"
    assert platform["runs-on"] == "macos-latest"
    scope = JOBS["macos-scope"]
    assert scope["permissions"] == {"contents": "read", "pull-requests": "read"}
    # Event fields reach the shell only through env.
    assert "github.event" not in _scope_script()
