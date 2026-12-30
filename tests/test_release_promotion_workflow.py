"""Structural guards for the approval-gated release promotion workflow."""

from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_PATH = ROOT / ".github/workflows/promote-release.yml"
FRESHNESS_PATH = ROOT / "scripts/ci/release_promotion_freshness.sh"
RELEASE_DOC_PATH = ROOT / "docs/operations/RELEASE_PROCESS.md"
WORKFLOW = yaml.safe_load(WORKFLOW_PATH.read_text())
JOBS = WORKFLOW["jobs"]
DIGEST_A = "sha256:" + "a" * 64
DIGEST_B = "sha256:" + "b" * 64
DIGEST_C = "sha256:" + "c" * 64
DIGEST_L = "sha256:" + "d" * 64
DIGEST_P = "sha256:" + "e" * 64
TAGGED_COMPOSE_STEP = "Require the tagged Compose file to pull this release's images"


def _step(job: str, name: str) -> dict:
    return next(step for step in JOBS[job]["steps"] if step.get("name") == name)


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=True
    )
    return result.stdout.strip()


def _freshness_repo(tmp_path: Path) -> tuple[Path, str]:
    remote = tmp_path / "remote.git"
    repo = tmp_path / "repo"
    subprocess.run(
        ["git", "init", "--bare", str(remote)],
        capture_output=True,
        text=True,
        check=True,
    )
    subprocess.run(
        ["git", "init", "-b", "master", str(repo)],
        capture_output=True,
        text=True,
        check=True,
    )
    _git(repo, "config", "user.name", "Release Test")
    _git(repo, "config", "user.email", "release-test@example.com")
    (repo / "PUBLISHED_VERSION").write_text("2.22.0\n")
    (repo / "release.txt").write_text("candidate\n")
    _git(repo, "add", "PUBLISHED_VERSION", "release.txt")
    _git(repo, "commit", "-m", "release candidate")
    source_sha = _git(repo, "rev-parse", "HEAD")
    _git(repo, "tag", "v2.22.1")
    _git(repo, "remote", "add", "origin", str(remote))
    _git(repo, "push", "-u", "origin", "master")
    _git(repo, "push", "origin", "v2.22.1")
    return repo, source_sha


def _run_freshness(
    tmp_path: Path,
    repo: Path,
    source_sha: str,
    *,
    mode: str,
    tag_digest: str = DIGEST_A,
    latest_digest: str = DIGEST_B,
    prior_latest: str = DIGEST_B,
    lease_plane_digest: str = DIGEST_L,
    verified_postgres: str = "",
    postgres_digest: str = DIGEST_P,
) -> subprocess.CompletedProcess[str]:
    bin_dir = tmp_path / "freshness-bin"
    bin_dir.mkdir(exist_ok=True)
    docker = bin_dir / "docker"
    docker.write_text(
        """#!/usr/bin/env bash
set -euo pipefail
case "$*" in
  *"-lease-plane:latest"*) echo "the lease plane has no latest tag" >&2; exit 2 ;;
  *"-lease-plane:$RELEASE_TAG"*) digest="$FAKE_LEASE_PLANE_DIGEST" ;;
  *"-postgres:latest"*) echo "the database has no latest tag" >&2; exit 2 ;;
  *"-postgres:$RELEASE_TAG"*) digest="$FAKE_POSTGRES_DIGEST" ;;
  *":latest"*) digest="$FAKE_LATEST_DIGEST" ;;
  *":$RELEASE_TAG"*) digest="$FAKE_TAG_DIGEST" ;;
  *) echo "unexpected docker invocation: $*" >&2; exit 2 ;;
esac
printf '{"digest":"%s"}\n' "$digest"
"""
    )
    docker.chmod(docker.stat().st_mode | stat.S_IEXEC)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "RELEASE_TAG": "v2.22.1",
        "VERSION": "2.22.1",
        "SOURCE_SHA": source_sha,
        "DIGEST": DIGEST_A,
        "PRIOR_LATEST": prior_latest,
        "REGISTRY": "ghcr.io",
        "IMAGE_NAME": "cirwel/unitares",
        "LEASE_PLANE_IMAGE_NAME": "cirwel/unitares-lease-plane",
        "LEASE_PLANE_DIGEST": DIGEST_L,
        "POSTGRES_IMAGE_NAME": "cirwel/unitares-postgres",
        "POSTGRES_DIGEST": verified_postgres,
        "FAKE_POSTGRES_DIGEST": postgres_digest,
        "FAKE_TAG_DIGEST": tag_digest,
        "FAKE_LATEST_DIGEST": latest_digest,
        "FAKE_LEASE_PLANE_DIGEST": lease_plane_digest,
    }
    return subprocess.run(
        [str(FRESHNESS_PATH), mode],
        cwd=repo,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def test_promotion_is_dispatched_by_hand_for_one_tag():
    events = WORKFLOW.get("on", WORKFLOW.get(True))
    assert set(events) == {"workflow_dispatch"}
    assert set(events["workflow_dispatch"]["inputs"]) == {"tag"}
    assert WORKFLOW["permissions"] == {"contents": "read"}


def test_latest_moves_only_behind_the_approval_environment():
    assert JOBS["promote"]["environment"] == "release-promotion"
    assert set(JOBS["promote"]["needs"]) == {"verify", "native-bootstrap"}
    assert JOBS["native-bootstrap"]["needs"] == "verify"
    assert JOBS["native-bootstrap"]["uses"] == "./.github/workflows/native-bootstrap.yml"
    assert JOBS["native-bootstrap"]["with"]["source-ref"] == "${{ needs.verify.outputs.source_sha }}"
    assert JOBS["native-bootstrap"]["with"]["postgres-image"] == (
        "${{ needs.verify.outputs.native_bootstrap_postgres_image }}"
    )
    assert set(JOBS["pin"]["needs"]) == {"verify", "promote"}
    assert "environment" not in JOBS["verify"]
    for job in ("verify", "pin"):
        assert JOBS[job]["permissions"].get("packages") != "write"


def test_native_bootstrap_image_prefers_verified_digest_with_published_fallback(tmp_path):
    step = _step("verify", "Select the native-bootstrap PostgreSQL image")
    assert JOBS["verify"]["outputs"]["native_bootstrap_postgres_image"] == (
        "${{ steps.native_bootstrap_image.outputs.image }}"
    )
    (tmp_path / "PUBLISHED_VERSION").write_text("2.22.0\n", encoding="utf-8")

    cases = (
        (DIGEST_P, f"ghcr.io/cirwel/unitares-postgres@{DIGEST_P}"),
        ("", "ghcr.io/cirwel/unitares-postgres:v2.22.0"),
    )
    for index, (digest, expected) in enumerate(cases):
        output = tmp_path / f"output-{index}"
        env = {
            **os.environ,
            "POSTGRES_DIGEST": digest,
            "REGISTRY": "ghcr.io",
            "POSTGRES_IMAGE_NAME": "cirwel/unitares-postgres",
            "GITHUB_OUTPUT": str(output),
        }
        subprocess.run(
            ["bash", "-e", "-o", "pipefail", "-c", step["run"]],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        assert output.read_text(encoding="utf-8") == f"image={expected}\n"


def test_native_bootstrap_uses_the_tagged_production_interpreter():
    step = _step(
        "verify", "Select the native-bootstrap Python interpreter from the release tag"
    )
    assert step["env"]["RELEASE_TAG"] == "${{ steps.tag.outputs.tag }}"
    assert JOBS["verify"]["outputs"]["native_bootstrap_python_version"] == (
        "${{ steps.native_bootstrap_python.outputs.python-version }}"
    )
    assert JOBS["native-bootstrap"]["with"]["python-version"] == (
        "${{ needs.verify.outputs.native_bootstrap_python_version }}"
    )


def _run_tagged_python_check(
    tmp_path: Path, tagged_constraints: str | None
) -> tuple[subprocess.CompletedProcess[str], str]:
    repo = tmp_path / "python-repo"
    subprocess.run(
        ["git", "init", "-b", "master", str(repo)],
        capture_output=True,
        text=True,
        check=True,
    )
    _git(repo, "config", "user.name", "Release Test")
    _git(repo, "config", "user.email", "release-test@example.com")
    (repo / "release.txt").write_text("candidate\n")
    if tagged_constraints is not None:
        (repo / "constraints.txt").write_text(tagged_constraints)
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "tagged runtime")
    _git(repo, "tag", "v2.23.0")
    # A newer master and the working tree both carry a valid but different
    # runtime. Neither may supply or repair the candidate tag's declaration.
    current = "3.15" if tagged_constraints and "3.14" in tagged_constraints else "3.14"
    (repo / "constraints.txt").write_text(f"# production-python: {current}\n")
    _git(repo, "add", "constraints.txt")
    _git(repo, "commit", "-m", "newer master runtime")
    output = tmp_path / "python-output"
    output.write_text("")
    env = {
        **os.environ,
        "RELEASE_TAG": "v2.23.0",
        "GITHUB_OUTPUT": str(output),
    }
    step = _step(
        "verify", "Select the native-bootstrap Python interpreter from the release tag"
    )
    result = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", step["run"]],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    return result, output.read_text()


@pytest.mark.parametrize("version", ["3.14", "3.15"])
def test_native_python_selector_reads_the_release_tag_instead_of_master(
    tmp_path, version
):
    result, output = _run_tagged_python_check(
        tmp_path, f"# production-python: {version}  # declared at release\n"
    )
    assert result.returncode == 0, result.stderr
    assert output == f"python-version={version}\n"


@pytest.mark.parametrize(
    "constraints",
    [
        "# no production interpreter declared\n",
        "# production-python: 3.14\n# production-python: 3.15\n",
        "# production-python: 3.15\n# production-python: 3.15\n",
        "# production-python: 3.15.0\n",
    ],
)
def test_native_python_selector_refuses_missing_ambiguous_or_invalid_markers(
    tmp_path, constraints
):
    result, output = _run_tagged_python_check(tmp_path, constraints)
    assert result.returncode != 0
    assert "exactly one valid" in result.stderr
    assert output == ""


def test_native_python_selector_refuses_a_tag_without_constraints(tmp_path):
    result, output = _run_tagged_python_check(tmp_path, None)
    assert result.returncode != 0
    assert "constraints.txt" in result.stderr
    assert output == ""


def test_promotion_copies_the_verified_digest_and_never_rebuilds():
    text = WORKFLOW_PATH.read_text()
    assert "build-push-action" not in text
    script = _step("promote", "Point latest at the verified digest without rebuilding")
    assert script["env"]["DIGEST"] == "${{ needs.verify.outputs.digest }}"
    assert "imagetools create --prefer-index=false" in script["run"]
    assert '@$DIGEST"' in script["run"]
    assert '"$served" != "$DIGEST"' in script["run"]


def test_verification_binds_provenance_to_the_release_tag():
    script = _step("verify", "Verify build provenance from the release tag")["run"]
    assert "gh attestation verify" in script
    assert "--signer-workflow" in script and "publish-container.yml" in script
    assert '--source-ref "refs/tags/$RELEASE_TAG"' in script
    assert '--source-digest "$SOURCE_SHA"' in script
    image = _step("verify", "Resolve the index digest, platforms, and SBOMs")["run"]
    assert '"linux/amd64,linux/arm64"' in image
    assert ".SBOM" in image


def test_manual_publication_keeps_the_workflow_ref_bound_to_the_tag():
    release_doc = RELEASE_DOC_PATH.read_text()
    assert "--ref vX.Y.Z -f ref=vX.Y.Z" in release_doc
    assert "historical tag that predates the workflow cannot satisfy" in release_doc


def test_mutation_jobs_revalidate_before_writing():
    assert JOBS["verify"]["permissions"] == {
        "contents": "read",
        "actions": "read",
        "attestations": "read",
        "packages": "read",
    }
    assert JOBS["promote"]["permissions"] == {
        "actions": "read",
        "contents": "read",
        "attestations": "read",
        "packages": "write",
    }
    assert JOBS["promote"]["environment"] == WORKFLOW["env"]["PROMOTION_ENVIRONMENT"] == "release-promotion"
    promote_names = [step.get("name") for step in JOBS["promote"]["steps"]]
    assert promote_names.index("Revalidate release evidence after approval") < (
        promote_names.index("Log in to GHCR")
    )
    assert promote_names.index("Revalidate release evidence after approval") < (
        promote_names.index("Point latest at the verified digest without rebuilding")
    )
    pin_names = [step.get("name") for step in JOBS["pin"]["steps"]]
    assert pin_names.index("Refuse a stale pin re-run") < pin_names.index(
        "Push a branch that advances PUBLISHED_VERSION"
    )

    promote = _step("promote", "Revalidate release evidence after approval")["run"]
    assert "release_promotion_freshness.sh promote" in promote
    assert '.reviewers[]?' in promote and ".reviewer.id" in promote
    assert '.type == "User"' in promote and '.type == "Team"' in promote
    assert '--source-digest "$SOURCE_SHA"' in promote
    pin = _step("pin", "Refuse a stale pin re-run")["run"]
    assert "release_promotion_freshness.sh pin" in pin
    assert "gh release view" in pin
    assert "gh attestation verify" in pin
    assert '--source-digest "$SOURCE_SHA"' in pin
    assert JOBS["pin"]["permissions"]["attestations"] == "read"


def test_freshness_guard_accepts_unchanged_forward_release(tmp_path: Path):
    repo, source_sha = _freshness_repo(tmp_path)
    promote = _run_freshness(tmp_path, repo, source_sha, mode="promote")
    assert promote.returncode == 0, promote.stderr
    pin = _run_freshness(
        tmp_path, repo, source_sha, mode="pin", latest_digest=DIGEST_A
    )
    assert pin.returncode == 0, pin.stderr


def test_freshness_guard_refuses_an_older_release_rerun(tmp_path: Path):
    repo, source_sha = _freshness_repo(tmp_path)
    (repo / "release.txt").write_text("newer\n")
    _git(repo, "add", "release.txt")
    _git(repo, "commit", "-m", "newer release")
    _git(repo, "tag", "v2.23.0")
    result = _run_freshness(tmp_path, repo, source_sha, mode="promote")
    assert result.returncode != 0
    assert "no longer the newest server tag" in result.stderr


def test_freshness_guard_refuses_a_completed_version_rerun(tmp_path: Path):
    repo, source_sha = _freshness_repo(tmp_path)
    (repo / "PUBLISHED_VERSION").write_text("2.22.1\n")
    result = _run_freshness(tmp_path, repo, source_sha, mode="pin")
    assert result.returncode != 0
    assert "not a fresh forward pin" in result.stderr


def test_freshness_guard_refuses_a_moved_source_tag(tmp_path: Path):
    repo, source_sha = _freshness_repo(tmp_path)
    (repo / "release.txt").write_text("moved\n")
    _git(repo, "add", "release.txt")
    _git(repo, "commit", "-m", "move tag target")
    _git(repo, "tag", "-f", "v2.22.1")
    result = _run_freshness(tmp_path, repo, source_sha, mode="promote")
    assert result.returncode != 0
    assert "moved from verified source" in result.stderr


def test_freshness_guard_refuses_a_changed_release_image(tmp_path: Path):
    repo, source_sha = _freshness_repo(tmp_path)
    result = _run_freshness(
        tmp_path, repo, source_sha, mode="promote", tag_digest=DIGEST_C
    )
    assert result.returncode != 0
    assert "not verified digest" in result.stderr


def test_freshness_guard_refuses_a_changed_lease_plane_image(tmp_path: Path):
    """The pin moves Compose onto this tag, so it must still name the verified image."""
    repo, source_sha = _freshness_repo(tmp_path)
    for mode, latest in (("promote", DIGEST_B), ("pin", DIGEST_A)):
        result = _run_freshness(
            tmp_path,
            repo,
            source_sha,
            mode=mode,
            latest_digest=latest,
            lease_plane_digest=DIGEST_C,
        )
        assert result.returncode != 0, mode
        assert "lease plane's v2.22.1 now resolves to" in result.stderr


def test_freshness_guard_requires_lease_plane_evidence(tmp_path: Path):
    repo, source_sha = _freshness_repo(tmp_path)
    env = {
        **os.environ,
        "RELEASE_TAG": "v2.22.1",
        "VERSION": "2.22.1",
        "SOURCE_SHA": source_sha,
        "DIGEST": DIGEST_A,
        "REGISTRY": "ghcr.io",
        "IMAGE_NAME": "cirwel/unitares",
        "LEASE_PLANE_IMAGE_NAME": "cirwel/unitares-lease-plane",
    }
    result = subprocess.run(
        [str(FRESHNESS_PATH), "pin"],
        cwd=repo,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert result.returncode != 0
    assert "LEASE_PLANE_DIGEST is required" in result.stderr


def test_freshness_guard_checks_the_database_image_when_the_release_has_one(tmp_path: Path):
    """A release whose Compose file pulls the database must still name the verified image."""
    repo, source_sha = _freshness_repo(tmp_path)
    for mode, latest in (("promote", DIGEST_B), ("pin", DIGEST_A)):
        ok = _run_freshness(
            tmp_path, repo, source_sha, mode=mode, latest_digest=latest,
            verified_postgres=DIGEST_P,
        )
        assert ok.returncode == 0, (mode, ok.stderr)
        moved = _run_freshness(
            tmp_path, repo, source_sha, mode=mode, latest_digest=latest,
            verified_postgres=DIGEST_P, postgres_digest=DIGEST_C,
        )
        assert moved.returncode != 0, mode
        assert "database's v2.22.1 now resolves to" in moved.stderr


def test_freshness_guard_skips_the_database_for_a_release_without_one(tmp_path: Path):
    """Releases that build the database locally publish no image to re-read."""
    repo, source_sha = _freshness_repo(tmp_path)
    result = _run_freshness(
        tmp_path, repo, source_sha, mode="promote", postgres_digest="unresolvable"
    )
    assert result.returncode == 0, result.stderr


def test_freshness_guard_requires_database_evidence_to_be_passed(tmp_path: Path):
    repo, source_sha = _freshness_repo(tmp_path)
    env = {
        **os.environ,
        "RELEASE_TAG": "v2.22.1",
        "VERSION": "2.22.1",
        "SOURCE_SHA": source_sha,
        "DIGEST": DIGEST_A,
        "REGISTRY": "ghcr.io",
        "IMAGE_NAME": "cirwel/unitares",
        "LEASE_PLANE_IMAGE_NAME": "cirwel/unitares-lease-plane",
        "LEASE_PLANE_DIGEST": DIGEST_L,
        "POSTGRES_IMAGE_NAME": "cirwel/unitares-postgres",
    }
    env.pop("POSTGRES_DIGEST", None)
    result = subprocess.run(
        [str(FRESHNESS_PATH), "pin"],
        cwd=repo,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert result.returncode != 0
    assert "POSTGRES_DIGEST must be set" in result.stderr


def test_freshness_guard_refuses_latest_drift_during_approval(tmp_path: Path):
    repo, source_sha = _freshness_repo(tmp_path)
    result = _run_freshness(
        tmp_path,
        repo,
        source_sha,
        mode="promote",
        prior_latest=DIGEST_C,
        latest_digest=DIGEST_B,
    )
    assert result.returncode != 0
    assert "latest changed during approval" in result.stderr


def test_freshness_guard_refuses_pin_when_latest_moved(tmp_path: Path):
    repo, source_sha = _freshness_repo(tmp_path)
    result = _run_freshness(tmp_path, repo, source_sha, mode="pin")
    assert result.returncode != 0
    assert "refusing a stale pin" in result.stderr


def test_lease_plane_is_verified_like_the_server_image():
    assert WORKFLOW["env"]["LEASE_PLANE_IMAGE_NAME"] == "${{ github.repository }}-lease-plane"
    assert JOBS["verify"]["outputs"]["lease_plane_digest"] == (
        "${{ steps.lease_plane.outputs.digest }}"
    )
    image = _step("verify", "Resolve the lease-plane digest, platforms, and SBOMs")
    assert image["id"] == "lease_plane"
    assert '"$REGISTRY/$LEASE_PLANE_IMAGE_NAME:$RELEASE_TAG"' in image["run"]
    assert '"linux/amd64,linux/arm64"' in image["run"]
    assert ".SBOM" in image["run"]
    provenance = _step("verify", "Verify lease-plane provenance from the release tag")["run"]
    assert '"oci://$REGISTRY/$LEASE_PLANE_IMAGE_NAME@$LEASE_PLANE_DIGEST"' in provenance
    assert "publish-container.yml" in provenance
    assert '--source-ref "refs/tags/$RELEASE_TAG"' in provenance
    assert '--source-digest "$SOURCE_SHA"' in provenance

    names = [step.get("name") for step in JOBS["verify"]["steps"]]
    assert names.index("Verify lease-plane provenance from the release tag") < (
        names.index("Record release evidence")
    )

    # Both mutation jobs re-verify the lease plane before writing anything.
    for job, name in (
        ("promote", "Revalidate release evidence after approval"),
        ("pin", "Refuse a stale pin re-run"),
    ):
        step = _step(job, name)
        assert step["env"]["LEASE_PLANE_DIGEST"] == (
            "${{ needs.verify.outputs.lease_plane_digest }}"
        )
        assert '"oci://$REGISTRY/$LEASE_PLANE_IMAGE_NAME@$LEASE_PLANE_DIGEST"' in step["run"]


def test_lease_plane_is_pinned_by_version_never_tagged_latest():
    text = WORKFLOW_PATH.read_text()
    assert "LEASE_PLANE_IMAGE_NAME:latest" not in text
    assert "LEASE_PLANE_IMAGE_NAME}:latest" not in text
    freshness = FRESHNESS_PATH.read_text()
    assert "LEASE_PLANE_IMAGE_NAME:latest" not in freshness
    names = [step.get("name") for step in JOBS["verify"]["steps"]]
    assert names.index(TAGGED_COMPOSE_STEP) < names.index("Record release evidence")


def test_database_is_verified_wherever_the_tagged_compose_pulls_it():
    assert WORKFLOW["env"]["POSTGRES_IMAGE_NAME"] == "${{ github.repository }}-postgres"
    assert JOBS["verify"]["outputs"]["postgres_digest"] == "${{ steps.postgres.outputs.digest }}"
    names = [step.get("name") for step in JOBS["verify"]["steps"]]
    # The tagged-Compose check decides what to verify, so it runs first.
    for later in (
        "Resolve the database digest, platforms, and SBOMs",
        "Verify database provenance from the release tag",
    ):
        assert names.index(TAGGED_COMPOSE_STEP) < names.index(later)
        assert _step("verify", later)["if"] == "steps.compose.outputs.postgres == 'true'"
    image = _step("verify", "Resolve the database digest, platforms, and SBOMs")
    assert image["id"] == "postgres"
    assert '"$REGISTRY/$POSTGRES_IMAGE_NAME:$RELEASE_TAG"' in image["run"]
    assert '"linux/amd64,linux/arm64"' in image["run"]
    assert ".SBOM" in image["run"]
    provenance = _step("verify", "Verify database provenance from the release tag")["run"]
    assert '"oci://$REGISTRY/$POSTGRES_IMAGE_NAME@$POSTGRES_DIGEST"' in provenance
    assert '--source-ref "refs/tags/$RELEASE_TAG"' in provenance
    assert '--source-digest "$SOURCE_SHA"' in provenance
    for job, name in (
        ("promote", "Revalidate release evidence after approval"),
        ("pin", "Refuse a stale pin re-run"),
    ):
        step = _step(job, name)
        assert step["env"]["POSTGRES_DIGEST"] == "${{ needs.verify.outputs.postgres_digest }}"
        assert '"oci://$REGISTRY/$POSTGRES_IMAGE_NAME@$POSTGRES_DIGEST"' in step["run"]
    text = WORKFLOW_PATH.read_text()
    assert "POSTGRES_IMAGE_NAME:latest" not in text


def _run_tagged_compose_check(
    tmp_path: Path, compose_tag: str, *, legacy: bool = False
) -> tuple[subprocess.CompletedProcess[str], str]:
    repo = tmp_path / "compose-repo"
    subprocess.run(
        ["git", "init", "-b", "master", str(repo)], capture_output=True, text=True, check=True
    )
    _git(repo, "config", "user.name", "Release Test")
    _git(repo, "config", "user.email", "release-test@example.com")
    compose = (ROOT / "docker-compose.yml").read_text()
    current = (ROOT / "VERSION").read_text().strip()
    if legacy:
        # A release cut before Compose pulled the server and database images.
        for image in ("ghcr.io/cirwel/unitares-postgres", "ghcr.io/cirwel/unitares"):
            compose = compose.replace(f"    image: {image}:v{current}\n", "")
    (repo / "docker-compose.yml").write_text(compose.replace(f":v{current}", f":{compose_tag}"))
    _git(repo, "add", "docker-compose.yml")
    _git(repo, "commit", "-m", "release")
    _git(repo, "tag", "v2.23.0")
    # A later master edit must not satisfy a check about the tagged tree.
    (repo / "docker-compose.yml").write_text(compose.replace(f":v{current}", ":v2.23.0"))
    script = _step("verify", TAGGED_COMPOSE_STEP)["run"]
    output = tmp_path / "github-output"
    output.write_text("")
    env = {
        **os.environ,
        "RELEASE_TAG": "v2.23.0",
        "REGISTRY": "ghcr.io",
        "IMAGE_NAME": "cirwel/unitares",
        "LEASE_PLANE_IMAGE_NAME": "cirwel/unitares-lease-plane",
        "POSTGRES_IMAGE_NAME": "cirwel/unitares-postgres",
        "GITHUB_OUTPUT": str(output),
    }
    result = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", script],
        cwd=repo,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    return result, output.read_text()


def test_tagged_compose_must_pull_the_verified_images(tmp_path: Path):
    ok, output = _run_tagged_compose_check(tmp_path / "ok", "v2.23.0")
    assert ok.returncode == 0, ok.stderr
    assert "postgres=true" in output
    stale, _ = _run_tagged_compose_check(tmp_path / "stale", "v2.22.1")
    assert stale.returncode != 0
    assert "does not pin ghcr.io/cirwel/unitares-lease-plane:v2.23.0" in stale.stderr


def test_tagged_compose_from_before_pulled_images_verifies_the_lease_plane_only(tmp_path: Path):
    """v3.2.0 and earlier build the server and database locally; promotion must still work."""
    ok, output = _run_tagged_compose_check(tmp_path / "legacy", "v2.23.0", legacy=True)
    assert ok.returncode == 0, ok.stderr
    assert "postgres=false" in output


def test_tagged_compose_refuses_a_database_or_server_pin_from_another_release(tmp_path: Path):
    for image in ("ghcr.io/cirwel/unitares-postgres", "ghcr.io/cirwel/unitares"):
        repo_dir = tmp_path / image.rsplit("/", 1)[1]
        result, _ = _run_tagged_compose_check(repo_dir, "v2.23.0")
        assert result.returncode == 0, result.stderr
        compose = (repo_dir / "compose-repo" / "docker-compose.yml")
        tagged = _git(repo_dir / "compose-repo", "show", "v2.23.0:docker-compose.yml")
        compose.write_text(tagged.replace(f"image: {image}:v2.23.0", f"image: {image}:v2.22.1") + "\n")
        _git(repo_dir / "compose-repo", "commit", "-qam", "stale pin")
        _git(repo_dir / "compose-repo", "tag", "-f", "v2.23.0")
        script = _step("verify", TAGGED_COMPOSE_STEP)["run"]
        env = {
            **os.environ,
            "RELEASE_TAG": "v2.23.0",
            "REGISTRY": "ghcr.io",
            "IMAGE_NAME": "cirwel/unitares",
            "LEASE_PLANE_IMAGE_NAME": "cirwel/unitares-lease-plane",
            "POSTGRES_IMAGE_NAME": "cirwel/unitares-postgres",
            "GITHUB_OUTPUT": str(repo_dir / "out"),
        }
        stale = subprocess.run(
            ["bash", "-e", "-o", "pipefail", "-c", script],
            cwd=repo_dir / "compose-repo",
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        assert stale.returncode != 0, image
        assert f"does not pin {image}:v2.23.0" in stale.stderr


def test_an_existing_pin_branch_stops_the_run_before_approval():
    """A re-dispatch must not re-run the approval only to fail at git push."""
    verify = _step("verify", "Require the newest release, ahead of PUBLISHED_VERSION")["run"]
    assert 'ls-remote --exit-code --heads origin "publish/$RELEASE_TAG"' in verify
    pin = _step("pin", "Push a branch that advances PUBLISHED_VERSION")["run"]
    assert pin.index("ls-remote --exit-code --heads") < pin.index("git push")


def test_workflow_inputs_never_reach_a_shell_unquoted():
    for job in JOBS.values():
        for step in job.get("steps", []):
            assert "${{" not in step.get("run", ""), step.get("name")


def _run_pin_evidence_check(
    tmp_path: Path,
    *,
    draft: str = "false",
    prerelease: str = "false",
    attestation: str = '[{"verificationResult":{"verified":true}}]',
    attestation_exit_code: int = 0,
) -> subprocess.CompletedProcess[str]:
    bin_dir = tmp_path / "pin-bin"
    bin_dir.mkdir(exist_ok=True)
    gh = bin_dir / "gh"
    gh.write_text(
        """#!/usr/bin/env bash
set -euo pipefail
case "${1:-} ${2:-}" in
  "release view")
    printf '{"isDraft":%s,"isPrerelease":%s}\n' "$FAKE_RELEASE_DRAFT" "$FAKE_RELEASE_PRERELEASE"
    ;;
  "attestation verify")
    printf '%s\n' "$FAKE_ATTESTATION"
    exit "$FAKE_ATTESTATION_EXIT_CODE"
    ;;
  *)
    echo "unexpected gh invocation: $*" >&2
    exit 2
    ;;
esac
"""
    )
    gh.chmod(gh.stat().st_mode | stat.S_IEXEC)
    script = _step("pin", "Refuse a stale pin re-run")["run"].replace(
        "scripts/ci/release_promotion_freshness.sh pin", "true", 1
    )
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "RELEASE_TAG": "v2.22.1",
        "SOURCE_SHA": "a" * 40,
        "DIGEST": DIGEST_A,
        "REGISTRY": "ghcr.io",
        "IMAGE_NAME": "cirwel/unitares",
        "LEASE_PLANE_IMAGE_NAME": "cirwel/unitares-lease-plane",
        "LEASE_PLANE_DIGEST": DIGEST_L,
        "GITHUB_REPOSITORY": "cirwel/unitares",
        "FAKE_RELEASE_DRAFT": draft,
        "FAKE_RELEASE_PRERELEASE": prerelease,
        "FAKE_ATTESTATION": attestation,
        "FAKE_ATTESTATION_EXIT_CODE": str(attestation_exit_code),
    }
    return subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", script],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def test_pin_evidence_recheck_accepts_a_published_attested_release(tmp_path: Path):
    result = _run_pin_evidence_check(tmp_path)
    assert result.returncode == 0, result.stderr


def test_pin_evidence_recheck_refuses_a_draft_release(tmp_path: Path):
    result = _run_pin_evidence_check(tmp_path, draft="true")
    assert result.returncode != 0
    assert "no longer has a published non-prerelease GitHub release" in result.stderr


def test_pin_evidence_recheck_refuses_a_prerelease(tmp_path: Path):
    result = _run_pin_evidence_check(tmp_path, prerelease="true")
    assert result.returncode != 0
    assert "no longer has a published non-prerelease GitHub release" in result.stderr


def test_pin_evidence_recheck_refuses_missing_or_invalid_attestation(tmp_path: Path):
    unavailable = _run_pin_evidence_check(tmp_path, attestation_exit_code=1)
    assert unavailable.returncode != 0

    empty = _run_pin_evidence_check(tmp_path, attestation="[]")
    assert empty.returncode != 0


def _run_gate(
    tmp_path: Path,
    environment_response: str,
    *,
    gh_exit_code: int = 0,
) -> subprocess.CompletedProcess[str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    gh = bin_dir / "gh"
    gh.write_text(
        """#!/usr/bin/env bash
set -euo pipefail
if [ "$FAKE_GH_EXIT_CODE" -ne 0 ]; then
  printf '%s\n' "$FAKE_GH_RESPONSE"
  exit "$FAKE_GH_EXIT_CODE"
fi
jq_filter=
while [ "$#" -gt 0 ]; do
  case "$1" in
    --jq)
      jq_filter=$2
      shift 2
      ;;
    *)
      shift
      ;;
  esac
done
if [ -z "$jq_filter" ]; then
  echo "fake gh expected --jq" >&2
  exit 2
fi
printf '%s\n' "$FAKE_GH_RESPONSE" | jq -r "$jq_filter"
"""
    )
    gh.chmod(gh.stat().st_mode | stat.S_IEXEC)
    script = _step("verify", "Refuse an ungated promotion environment")["run"]
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "GITHUB_REPOSITORY": "cirwel/unitares",
        "PROMOTION_ENVIRONMENT": WORKFLOW["env"]["PROMOTION_ENVIRONMENT"],
        "FAKE_GH_RESPONSE": environment_response,
        "FAKE_GH_EXIT_CODE": str(gh_exit_code),
    }
    # GitHub runs `run:` scripts with bash -e -o pipefail.
    return subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", script],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def _run_promote_gate(
    tmp_path: Path,
    environment_response: str,
    *,
    gh_exit_code: int = 0,
) -> tuple[subprocess.CompletedProcess[str], Path]:
    """Execute promote's post-approval reviewer check directly from the workflow."""
    bin_dir = tmp_path / "promote_bin"
    bin_dir.mkdir(exist_ok=True)
    gh = bin_dir / "gh"
    gh.write_text(
        """#!/usr/bin/env bash
set -euo pipefail
if [ "$FAKE_GH_EXIT_CODE" != "0" ]; then
  printf '%s\n' "$FAKE_GH_RESPONSE"
  exit "$FAKE_GH_EXIT_CODE"
fi
jq_filter=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    --jq) jq_filter="$2"; shift 2 ;;
    *) shift ;;
  esac
done
if [ -z "$jq_filter" ]; then
  echo "fake gh expected --jq" >&2
  exit 2
fi
printf '%s\n' "$FAKE_GH_RESPONSE" | jq -r "$jq_filter"
"""
    )
    gh.chmod(gh.stat().st_mode | stat.S_IEXEC)

    work_dir = tmp_path / "promote_work"
    ci_dir = work_dir / "scripts" / "ci"
    ci_dir.mkdir(parents=True, exist_ok=True)
    sentinel = work_dir / "freshness_reached"
    if sentinel.exists():
        sentinel.unlink()
    freshness = ci_dir / "release_promotion_freshness.sh"
    freshness.write_text(
        f"""#!/usr/bin/env bash
set -euo pipefail
printf 'reached\\n' > "{sentinel}"
exit 42
"""
    )
    freshness.chmod(freshness.stat().st_mode | stat.S_IEXEC)

    script = _step("promote", "Revalidate release evidence after approval")["run"]
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "GITHUB_REPOSITORY": "cirwel/unitares",
        "PROMOTION_ENVIRONMENT": WORKFLOW["env"]["PROMOTION_ENVIRONMENT"],
        "FAKE_GH_RESPONSE": environment_response,
        "FAKE_GH_EXIT_CODE": str(gh_exit_code),
    }
    proc = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", script],
        cwd=work_dir,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    return proc, sentinel


def test_missing_environment_fails_closed(tmp_path: Path):
    """gh prints the 404 body on stdout; that must not read as a reviewer count."""
    result = _run_gate(
        tmp_path,
        '{"message":"Not Found","status":"404"}',
        gh_exit_code=1,
    )
    assert result.returncode != 0
    assert "must exist with a required reviewer" in result.stderr

    promote_result, sentinel = _run_promote_gate(
        tmp_path,
        '{"message":"Not Found","status":"404"}',
        gh_exit_code=1,
    )
    assert promote_result.returncode == 1
    assert "no longer has a required reviewer" in promote_result.stderr
    assert not sentinel.exists()


def test_environment_without_reviewers_fails_closed(tmp_path: Path):
    response = '{"protection_rules": []}'
    assert _run_gate(tmp_path, response).returncode != 0
    promote_result, sentinel = _run_promote_gate(tmp_path, response)
    assert promote_result.returncode == 1
    assert "no longer has a required reviewer" in promote_result.stderr
    assert not sentinel.exists()


def test_required_reviewer_rule_without_people_fails_closed(tmp_path: Path):
    for reviewers in ("[]", "null"):
        response = (
            '{"protection_rules": [{"type":"required_reviewers",'
            f'"reviewers":{reviewers}'
            "}]}"
        )
        json.loads(response)
        result = _run_gate(tmp_path, response)
        assert result.returncode != 0
        assert "must exist with a required reviewer" in result.stderr
        promote_result, sentinel = _run_promote_gate(tmp_path, response)
        assert promote_result.returncode == 1
        assert "no longer has a required reviewer" in promote_result.stderr
        assert not sentinel.exists()

    missing_reviewers = '{"protection_rules":[{"type":"required_reviewers"}]}'
    json.loads(missing_reviewers)
    result = _run_gate(tmp_path, missing_reviewers)
    assert result.returncode != 0
    assert "must exist with a required reviewer" in result.stderr
    promote_result, sentinel = _run_promote_gate(tmp_path, missing_reviewers)
    assert promote_result.returncode == 1
    assert "no longer has a required reviewer" in promote_result.stderr
    assert not sentinel.exists()


def test_malformed_reviewer_entries_fail_closed(tmp_path: Path):
    invalid_reviewers = [
        "null",
        "{}",
        '{"type":"Robot","reviewer":{"id":7}}',
        '{"type":"User","reviewer":null}',
        '{"type":"User","reviewer":{}}',
        '{"type":"Team","reviewer":{"id":0}}',
        '{"type":"Team","reviewer":{"id":"7"}}',
    ]
    for reviewer in invalid_reviewers:
        response = (
            '{"protection_rules":[{"type":"required_reviewers","reviewers":['
            f"{reviewer}"
            "]}]}"
        )
        json.loads(response)
        assert _run_gate(tmp_path, response).returncode != 0, reviewer
        promote_result, sentinel = _run_promote_gate(tmp_path, response)
        assert promote_result.returncode == 1, reviewer
        assert not sentinel.exists(), reviewer


def test_environment_with_a_reviewer_passes(tmp_path: Path):
    response = (
        '{"protection_rules": [{"type":"required_reviewers",'
        '"reviewers":[{"type":"User","reviewer":{"id":7,"login":"operator"}}]}]}'
    )
    assert _run_gate(tmp_path, response).returncode == 0
    promote_result, sentinel = _run_promote_gate(tmp_path, response)
    assert promote_result.returncode == 42
    assert sentinel.exists()


def test_pin_regenerates_the_published_row_after_the_version_update():
    """version_manager moves only the version cell of the published-server row.

    The v3.0.0 pin carried v2.22.1's "maintenance release" prose onto a major
    release, so the pin step must regenerate the whole row after it.
    """
    run = _step("pin", "Push a branch that advances PUBLISHED_VERSION")["run"]
    update = run.index("scripts/ops/version_manager.py --update")
    row = run.index("scripts/ci/compat_published_row.py")
    assert update < row < run.index("git add -u")
    assert "actions/runs/$GITHUB_RUN_ID" in run[row:]
    assert "releases/tag/$RELEASE_TAG" in run[row:]


def test_promotion_verifies_master_first_parent_ancestry_version_and_non_prerelease(tmp_path: Path):
    step = _step("verify", "Require the newest release, ahead of PUBLISHED_VERSION")
    release_page_step = _step("verify", "Require a published release page")
    promote_recheck_step = _step("promote", "Revalidate release evidence after approval")
    pin_recheck_step = _step("pin", "Refuse a stale pin re-run")
    for s in (release_page_step, promote_recheck_step, pin_recheck_step):
        assert "isPrerelease" in s["run"]

    # Behavioral check on Require a published release page with fake gh
    gh_bin = tmp_path / "gh-bin"
    gh_bin.mkdir()
    fake_gh = gh_bin / "gh"
    fake_gh.write_text('#!/bin/sh\nprintf "%s\\n" "$FAKE_RELEASE_JSON"\n')
    fake_gh.chmod(0o755)
    for payload, want_rc in (
        ('{"isDraft":false,"isPrerelease":false}', 0),
        ('{"isDraft":false,"isPrerelease":true}', 1),
        ('{"isDraft":true,"isPrerelease":false}', 1),
    ):
        res = subprocess.run(
            ["bash", "-eo", "pipefail", "-c", release_page_step["run"]],
            env={
                **os.environ,
                "PATH": f"{gh_bin}:{os.environ['PATH']}",
                "GH_TOKEN": "tok",
                "GITHUB_REPOSITORY": "cirwel/unitares",
                "RELEASE_TAG": "v2.22.3",
                "FAKE_RELEASE_JSON": payload,
            },
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == want_rc, (payload, res.stderr)

    remote = tmp_path / "remote.git"
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
    subprocess.run(["git", "init", "-b", "master", str(repo)], check=True, capture_output=True)
    _git(repo, "config", "user.name", "Release Test")
    _git(repo, "config", "user.email", "release-test@example.com")
    (repo / "VERSION").write_text("2.22.0\n")
    (repo / "PUBLISHED_VERSION").write_text("2.22.0\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "v2.22.0")
    _git(repo, "tag", "v2.22.0")
    _git(repo, "remote", "add", "origin", str(remote))
    _git(repo, "push", "-u", "origin", "master")

    def run_step(tag: str, version: str) -> subprocess.CompletedProcess[str]:
        out = tmp_path / f"out-{tag}"
        out.write_text("")
        env = {
            **os.environ,
            "RELEASE_TAG": tag,
            "VERSION": version,
            "GITHUB_OUTPUT": str(out),
        }
        return subprocess.run(
            ["bash", "-eo", "pipefail", "-c", step["run"]],
            cwd=repo,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    # Off-master side branch tag must be rejected
    _git(repo, "checkout", "-b", "side")
    (repo / "VERSION").write_text("2.22.1\n")
    _git(repo, "add", "VERSION")
    _git(repo, "commit", "-m", "side branch")
    _git(repo, "tag", "v2.22.1")
    _git(repo, "checkout", "master")
    off_master = run_step("v2.22.1", "2.22.1")
    assert off_master.returncode != 0
    assert "not on master's first-parent history" in off_master.stderr

    # Mismatched VERSION on master must be rejected
    (repo / "VERSION").write_text("2.22.0\n")
    (repo / "note.txt").write_text("master commit\n")
    _git(repo, "add", "note.txt")
    _git(repo, "commit", "-m", "forgot VERSION bump")
    _git(repo, "tag", "v2.22.2")
    bad_ver = run_step("v2.22.2", "2.22.2")
    assert bad_ver.returncode != 0
    assert "declares VERSION=2.22.0, expected 2.22.2" in bad_ver.stderr

    # Proper release commit on master first-parent history with matching VERSION passes
    (repo / "VERSION").write_text("2.22.3\n")
    _git(repo, "add", "VERSION")
    _git(repo, "commit", "-m", "release v2.22.3")
    _git(repo, "tag", "v2.22.3")
    good = run_step("v2.22.3", "2.22.3")
    assert good.returncode == 0, good.stderr


def test_pypi_publisher_verifies_master_first_parent_ancestry_and_version():
    pypi_wf = yaml.safe_load((ROOT / ".github/workflows/publish-server-pypi.yml").read_text())
    steps = pypi_wf["jobs"]["build"]["steps"]
    checkout = next(s for s in steps if s.get("name") == "Check out master for the published version")
    assert checkout["with"]["fetch-depth"] == 0
    decide = next(s for s in steps if s.get("id") == "release")
    assert "first_parents=$(git rev-list --first-parent HEAD)" in decide["run"]
    assert 'grep -qxF -- "$tag_sha" <<< "$first_parents"' in decide["run"]
    assert 'git show "refs/tags/$tag:VERSION"' in decide["run"]
