"""Tests for `scripts/ops/prepare_release.py` and release sync remediation hints."""

from __future__ import annotations

import os
from pathlib import Path
import stat
import subprocess
import sys

import pytest

from scripts.ci import sdk_release_sync, server_release_sync
from scripts.ops import prepare_release


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def test_resolve_projects_root_handles_main_checkout_and_worktree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("UNITARES_PROJECTS_ROOT", raising=False)
    projects = tmp_path / "projects"
    main_repo = projects / "unitares"
    main_repo.mkdir(parents=True)
    _git(main_repo, "init", "-q", "-b", "master")
    _git(main_repo, "config", "user.email", "test@example.com")
    _git(main_repo, "config", "user.name", "Test")
    (main_repo / "VERSION").write_text("1.0.0\n", encoding="utf-8")
    _git(main_repo, "add", "VERSION")
    _git(main_repo, "commit", "-q", "-m", "initial")

    wt_repo = projects / "wt" / "unitares-release"
    _git(main_repo, "worktree", "add", "-q", "-b", "release-test", str(wt_repo))

    assert prepare_release.resolve_projects_root(main_repo) == projects.resolve()
    assert prepare_release.resolve_projects_root(wt_repo) == projects.resolve()

    override = tmp_path / "custom-projects"
    monkeypatch.setenv("UNITARES_PROJECTS_ROOT", str(override))
    assert prepare_release.resolve_projects_root(wt_repo) == override.resolve()


def test_stamp_changelog_and_update_citation():
    changelog = (
        "# Changelog\n\n---\n\n## [Unreleased]\n\n### Added\n- **x:** new (#10).\n\n"
        "---\n\n## [1.0.0] - 2026-01-01\n\n### Fixed\n- **y:** old (#1).\n"
    )
    stamped = prepare_release.stamp_changelog_release(changelog, "1.0.1", "2026-10-25")
    assert "## [Unreleased]\n\n---\n\n## [1.0.1] - 2026-10-25\n\n### Added\n- **x:** new (#10)." in stamped
    section = prepare_release.extract_changelog_section(stamped, "1.0.1")
    assert "### Added\n- **x:** new (#10)." in section

    citation = 'cff-version: 1.2.0\nversion: "1.0.1"\ndate-released: "2026-01-01"\n'
    updated = prepare_release.update_citation_date(citation, "2026-10-25")
    assert 'date-released: "2026-10-25"' in updated


def test_run_skill_freshness_fails_closed_on_absent_cited_source(tmp_path: Path):
    script = tmp_path / "scripts" / "client" / "check-skill-freshness.sh"
    script.parent.mkdir(parents=True)
    # Exits 0 but prints the absent-source warning that happens when UNITARES_PROJECTS_ROOT is wrong.
    script.write_text(
        "#!/usr/bin/env bash\n"
        'echo "FRESH governance-lifecycle (1 cited source(s) absent from this checkout, not covered)"\n'
        "exit 0\n",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)

    with pytest.raises(RuntimeError, match=r"cited source\(s\) absent"):
        prepare_release.run_skill_freshness(tmp_path, tmp_path.parent, prune_keep=None)

    script.unlink()
    with pytest.raises(FileNotFoundError, match="Required skill freshness script is missing"):
        prepare_release.run_skill_freshness(tmp_path, tmp_path.parent, prune_keep=None)


def test_check_ghcr_visibility_distinguishes_public_private_and_missing():
    responses = {
        ("unitares", "v3.5.0"): 200,
        ("unitares-lease-plane", "v3.5.0"): 403,
        ("unitares-postgres", "v3.5.0"): 404,
    }
    ok, results = prepare_release.check_ghcr_visibility(
        "3.5.0",
        status_fetcher=lambda pkg, tag: responses[(pkg, tag)],
    )
    assert not ok
    by_pkg = {r["package"]: r for r in results}
    assert by_pkg["unitares"]["state"] == "public"
    assert by_pkg["unitares-lease-plane"]["state"] == "private"
    assert "packages/container/unitares-lease-plane/settings" in by_pkg["unitares-lease-plane"]["detail"]
    assert by_pkg["unitares-postgres"]["state"] == "missing"

    ok_all, _ = prepare_release.check_ghcr_visibility(
        "v3.5.0",
        status_fetcher=lambda _pkg, _tag: 200,
    )
    assert ok_all


def test_format_after_merge_renders_copy_paste_sequence():
    card = prepare_release.format_after_merge("3.5.1", "deadbeef1234", Path("/tmp/notes.md"))
    assert (
        "GIT_COMMITTER_NAME='unitares-agents[bot]' "
        "GIT_COMMITTER_EMAIL='342195540+unitares-agents[bot]@users.noreply.github.com' "
        'git tag -a v3.5.1 deadbeef1234 -m "UNITARES v3.5.1"'
    ) in card
    assert "unitares-github -- git push origin v3.5.1" in card
    assert "unitares-github -- gh release create v3.5.1" in card
    assert "python3 scripts/ops/prepare_release.py --check-ghcr --version 3.5.1" in card
    assert "unitares-github -- gh workflow run promote-release.yml -f tag=v3.5.1" in card
    assert "--head publish/v3.5.1" in card
    assert "UNITARES agent:" in card


def test_prepare_release_dry_run_in_temp_repo(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "master")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")

    # Copy required scripts and version_manager target files into temp repo
    root = Path(__file__).resolve().parents[1]
    for rel in (
        "scripts/dev/changelog_assemble.py",
        "scripts/ci/changelog_coverage.py",
        "scripts/ci/release_series_drift.py",
        "scripts/ops/version_manager.py",
        "pyproject.toml",
        "docker-compose.yml",
        "src/version.py",
        "src/interface_contract.py",
        "agents/sdk/pyproject.toml",
        "agents/sdk/README.md",
        "docs/COMPATIBILITY.md",
        "docs/operations/OPERATOR_RUNBOOK.md",
        "docs/public-site/index.md",
    ):
        src = root / rel
        if src.exists():
            dst = repo / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")

    current_ver = (root / "VERSION").read_text(encoding="utf-8").strip()
    freshness_stub = repo / "scripts" / "client" / "check-skill-freshness.sh"
    freshness_stub.parent.mkdir(parents=True, exist_ok=True)
    freshness_stub.write_text("#!/usr/bin/env bash\necho '[FRESH] all skills'\nexit 0\n", encoding="utf-8")
    freshness_stub.chmod(freshness_stub.stat().st_mode | stat.S_IEXEC)
    (repo / "VERSION").write_text(f"{current_ver}\n", encoding="utf-8")
    (repo / "PUBLISHED_VERSION").write_text(f"{current_ver}\n", encoding="utf-8")
    (repo / "CITATION.cff").write_text(
        f'cff-version: 1.2.0\nversion: "{current_ver}"\ndate-released: "2026-01-01"\n',
        encoding="utf-8",
    )
    (repo / "docs" / "CHANGELOG.md").write_text(
        f"# Changelog\n\n---\n\n## [Unreleased]\n\n---\n\n## [{current_ver}] - 2026-01-01\n\n### Added\n- Initial (#1).\n",
        encoding="utf-8",
    )
    dangling_link = repo / "scripts" / "ops" / "dangling_link.sh"
    if dangling_link.is_symlink() or dangling_link.exists():
        dangling_link.unlink()
    dangling_link.symlink_to("missing_target")
    linked_target = repo / "docs" / "linked_fragment_source.md"
    linked_target.write_text("- **linked:** via symlink (#1).\n", encoding="utf-8")
    linked_frag = repo / "docs" / "changelog.d" / "added-linked-frag.md"
    linked_frag.parent.mkdir(parents=True, exist_ok=True)
    if linked_frag.is_symlink() or linked_frag.exists():
        linked_frag.unlink()
    linked_frag.symlink_to("../linked_fragment_source.md")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "chore: seed (#1)")
    _git(repo, "tag", f"v{current_ver}")
    sdk_ver = prepare_release.read_component_versions(repo)["sdk"]
    assert sdk_ver != "unknown"
    _git(repo, "tag", f"sdk-v{sdk_ver}")

    # Add an uncited commit and a Dockerfile touch so both uncited list and quickstart gate trigger
    (repo / "Dockerfile").write_text("FROM python:3.14-slim\n", encoding="utf-8")
    _git(repo, "add", "Dockerfile")
    _git(repo, "commit", "-q", "-m", "feat: update container (#10)")

    out_dir = tmp_path / "out"
    summary = prepare_release.prepare_release(
        repo_root=repo,
        part="patch",
        release_date="2026-10-25",
        output_dir=out_dir,
        dry_run=True,
    )
    assert summary["from_version"] == current_ver
    assert summary["quickstart_gate"] == "NEEDS-QUICKSTART"
    assert not summary["coverage_ok"]
    assert any("#10" in line for line in summary["uncited_prs"])
    assert summary["uncited_prs_file"] is not None
    assert Path(summary["uncited_prs_file"]).exists()
    assert Path(summary["release_notes_file"]).exists()
    notes_text = Path(summary["release_notes_file"]).read_text(encoding="utf-8")
    assert f"`unitares-sdk`: `{sdk_ver}`" in notes_text
    assert Path(summary["pr_body_file"]).exists()
    pr_body = Path(summary["pr_body_file"]).read_text(encoding="utf-8")
    assert "NEEDS-QUICKSTART" in pr_body
    assert "1 uncited PR(s)" in pr_body
    # Dry-run restores the working tree without unlinking tracked symlinks
    assert (repo / "VERSION").read_text(encoding="utf-8").strip() == current_ver
    assert dangling_link.is_symlink()
    assert linked_frag.is_symlink()

    # Non-dry-run rolls back the working tree if skill freshness fails
    freshness_stub.write_text(
        "#!/usr/bin/env bash\n"
        'echo "FRESH skill (1 cited source(s) absent from this checkout, not covered)"\n'
        "exit 0\n",
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match=r"cited source\(s\) absent"):
        prepare_release.prepare_release(
            repo_root=repo,
            part="patch",
            release_date="2026-10-25",
            output_dir=out_dir,
            dry_run=False,
        )
    assert (repo / "VERSION").read_text(encoding="utf-8").strip() == current_ver


def test_release_sync_issues_include_next_commands():
    server_report = server_release_sync.assess(
        source="3.5.0",
        published="3.4.0",
        tagged={"3.4.0", "3.5.0"},
        on_head={"3.4.0", "3.5.0"},
        released={"3.4.0", "3.5.0"},
        digests={"latest": "sha256:aaa", "v3.4.0": "sha256:aaa", "v3.5.0": "sha256:bbb"},
    )
    issue = server_report["issues"][0]
    assert issue["code"] == "release_awaiting_publication"
    assert "promote-release.yml -f tag=v3.5.0" in issue["next_command"]
    assert "promote-release.yml -f tag=v3.5.0" in issue["detail"]

    sdk_report = sdk_release_sync.assess(
        declared="0.6.1",
        published="0.6.0",
        tagged={"0.6.0"},
        advertised={"docs/COMPATIBILITY.md": "0.6.0"},
    )
    by_code = {i["code"]: i for i in sdk_report["issues"]}
    assert "sdk-v0.6.1" in by_code["declared_tag_missing"]["next_command"]
    assert "sdk-v0.6.1" in by_code["declared_registry_mismatch"]["detail"]


def test_release_notes_drop_gate_comments_and_do_not_claim_startup_migrations():
    section = (
        "<!-- plugin-bundle-recut: v0.4.70 -->\n\n### Fixed\n- **y:** fix (#2).\n\n"
        "<!-- changelog-coverage-exempt: #3 no-user-effect -->\n"
    )
    notes = prepare_release.build_release_notes(
        "1.0.1", "v1.0.0", section, {"interface_contract": "3.1.0", "sdk": "0.7.0"},
        ["db/postgres/migrations/084_x.sql"],
    )
    assert "<!--" not in notes
    assert "# v1.0.1\n\n### Fixed\n- **y:** fix (#2).\n\n## Compatibility" in notes
    assert "automatically" not in notes
    assert "does not apply these when it starts" in notes
    assert "- `db/postgres/migrations/084_x.sql`\n" in notes


def test_refresh_release_notes_reads_the_merged_commit(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "master")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "docs").mkdir()
    (repo / "docs" / "CHANGELOG.md").write_text("# Changelog\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "tag", "-a", "v1.0.0", "-m", "v1.0.0")
    (repo / "docs" / "CHANGELOG.md").write_text(
        "# Changelog\n\n## [1.0.1] - 2026-12-19\n\n### Fixed\n- **late:** folded during review (#9).\n",
        encoding="utf-8",
    )
    (repo / "src").mkdir()
    (repo / "src" / "interface_contract.py").write_text(
        'INTERFACE_CONTRACT_VERSION = "3.1.0"\n', encoding="utf-8"
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "release")
    sha = _git(repo, "rev-parse", "HEAD")
    # The working tree moves on after the merge; the notes must still come from `sha`.
    (repo / "docs" / "CHANGELOG.md").write_text("# Changelog\n", encoding="utf-8")

    notes_file = tmp_path / "out" / "release-notes-1.0.1.md"
    assert prepare_release.refresh_release_notes(repo, "1.0.1", sha, notes_file)
    notes = notes_file.read_text(encoding="utf-8")
    assert "- **late:** folded during review (#9)." in notes
    assert "`INTERFACE_CONTRACT_VERSION`: `3.1.0`" in notes
    assert "Return to `v1.0.0`" in notes
    assert not prepare_release.refresh_release_notes(repo, "9.9.9", sha, notes_file)


def test_ghcr_check_does_not_report_a_local_failure_as_an_http_status():
    ok, results = prepare_release.check_ghcr_visibility("5.0.0", status_fetcher=lambda pkg, tag: 0)
    assert not ok
    assert {r["state"] for r in results} == {"unreachable"}
    assert all("HTTP 0" not in r["detail"] and "no HTTP response" in r["detail"] for r in results)


def test_after_merge_takes_the_version_from_the_merged_commit_and_refuses_unknown_shas(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    repo = tmp_path / "repo"
    (repo / "docs").mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "master")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "VERSION").write_text("1.0.0\n", encoding="utf-8")
    (repo / "docs" / "CHANGELOG.md").write_text(
        "# Changelog\n\n## [1.0.0] - 2026-01-01\n\n### Fixed\n- **old:** first (#1).\n", encoding="utf-8"
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "tag", "-a", "v1.0.0", "-m", "v1.0.0")
    (repo / "VERSION").write_text("1.0.1\n", encoding="utf-8")
    (repo / "docs" / "CHANGELOG.md").write_text(
        "# Changelog\n\n## [1.0.1] - 2026-12-19\n\n### Fixed\n- **new:** second (#2).\n\n"
        "## [1.0.0] - 2026-01-01\n\n### Fixed\n- **old:** first (#1).\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "release")
    sha = _git(repo, "rev-parse", "HEAD")
    # A checkout still on the pre-release VERSION must not produce 1.0.0 notes for sha.
    (repo / "VERSION").write_text("1.0.0\n", encoding="utf-8")
    out = tmp_path / "out"

    rc = prepare_release.main(["--root", str(repo), "--after-merge", "--sha", sha, "--output-dir", str(out)])
    assert rc == 0
    assert "git tag -a v1.0.1" in capsys.readouterr().out
    assert "- **new:** second (#2)." in (out / "release-notes-1.0.1.md").read_text(encoding="utf-8")
    assert not (out / "release-notes-1.0.0.md").exists()

    missing = "0" * 40
    rc = prepare_release.main(["--root", str(repo), "--after-merge", "--sha", missing, "--output-dir", str(out)])
    assert rc == 1
    assert "unitares-github -- git fetch origin master" in capsys.readouterr().err


def test_quickstart_and_migration_checks_fail_closed_on_git_error(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "master")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "VERSION").write_text("1.0.0\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "init")

    with pytest.raises(RuntimeError, match="git log failed"):
        prepare_release.check_quickstart_gate(repo, "v9.9.9-missing")
    with pytest.raises(RuntimeError, match="git diff failed"):
        prepare_release.detect_migrations_since(repo, "v9.9.9-missing")


def test_prepare_release_refuses_dirty_tree_and_double_bump(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "master")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "VERSION").write_text("1.0.0\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "v1.0.0")
    _git(repo, "tag", "-a", "v1.0.0", "-m", "v1.0.0")

    # Dirty tree guard when --require-clean is set
    (repo / "VERSION").write_text("1.0.1\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="uncommitted tracked changes"):
        prepare_release.prepare_release(
            repo_root=repo, part="patch", release_date="2026-12-29", require_clean=True
        )

    # Committed untagged VERSION bump guard prevents blind retry double-bump
    _git(repo, "add", "VERSION")
    _git(repo, "commit", "-q", "-m", "prep v1.0.1")
    with pytest.raises(RuntimeError, match="refusing to double-bump"):
        prepare_release.prepare_release(
            repo_root=repo, part="patch", release_date="2026-12-29"
        )


def test_release_status_reports_cadence_breaking_and_prune_split(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    import json

    repo = tmp_path / "repo"
    (repo / "docs" / "changelog.d").mkdir(parents=True)
    (repo / "skills" / ".attestations" / "demo").mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "master")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "VERSION").write_text("1.0.0\n", encoding="utf-8")
    (repo / "PUBLISHED_VERSION").write_text("1.0.0\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "v1.0.0")
    _git(repo, "tag", "-a", "v1.0.0", "-m", "v1.0.0")

    (repo / "docs" / "changelog.d" / "breaking-foo.md").write_text("- breaking (#2)\n", encoding="utf-8")
    for idx in range(10):
        (repo / "skills" / ".attestations" / "demo" / f"20261201T00000{idx}Z.json").write_text(
            "{}\n", encoding="utf-8"
        )
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "feat!: breaking change (#2)")

    report = prepare_release.release_status(
        repo, cadence_commits=50, prune_keep=3, prune_split_threshold=5, today="2026-12-29"
    )
    assert report["version"] == "1.0.0"
    assert report["published_version"] == "1.0.0"
    assert report["latest_tag"] == "v1.0.0"
    assert report["in_flight_release"] is False
    assert report["commits_since_tag"] == 1
    assert report["changelog_fragments"] == 1
    assert report["has_breaking_fragment"] is True
    assert report["suggested_part"] == "major"
    assert report["ready_for_cadence"] is True
    assert report["attestation_prune_count"] == 7
    assert report["needs_split_prune_pr"] is True

    rc = prepare_release.main(["--root", str(repo), "--status", "--date", "2026-12-29"])
    assert rc == 0
    cli_report = json.loads(capsys.readouterr().out)
    assert cli_report["suggested_part"] == "major"
    assert cli_report["attestation_prune_count"] == 7


def test_estimate_attestation_prune_respects_protected_vouchers(tmp_path: Path):
    import json
    from scripts.client._check_freshness import skill_text_digest

    repo = tmp_path / "repo"
    skill_dir = repo / "skills" / "demo"
    att_dir = repo / "skills" / ".attestations" / "demo"
    skill_dir.mkdir(parents=True)
    att_dir.mkdir(parents=True)
    skill_md = skill_dir / "SKILL.md"
    skill_md.write_text("---\nname: demo\n---\n# Demo\n", encoding="utf-8")
    current_digest = skill_text_digest(skill_md)

    # 6 records all certifying the current SKILL.md with distinct (source, digest) pairs:
    # every record is protected and none may be pruned.
    for idx in range(6):
        (att_dir / f"20261201T00000{idx}Z.json").write_text(
            json.dumps({
                "skill_digest": current_digest,
                "source_digests": {f"unitares/src/mod_{idx}.py": f"sha256:d{idx}"},
            }),
            encoding="utf-8",
        )
    assert prepare_release.estimate_attestation_prune_count(repo, keep=3, projects_root=tmp_path) == 0


def test_prepare_release_git_range_failure_leaves_working_tree_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "master")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "VERSION").write_text("1.0.0\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "v1.0.0")
    _git(repo, "tag", "-a", "v1.0.0", "-m", "v1.0.0")

    monkeypatch.setattr(
        prepare_release,
        "check_quickstart_gate",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("git log failed")),
    )
    with pytest.raises(RuntimeError, match="git log failed"):
        prepare_release.prepare_release(
            repo_root=repo, part="patch", release_date="2026-12-29", dry_run=False
        )
    assert (repo / "VERSION").read_text(encoding="utf-8").strip() == "1.0.0"
