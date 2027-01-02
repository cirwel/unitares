"""Prevent release publication/backfill from moving the default install image."""
import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = yaml.safe_load((ROOT / ".github/workflows/publish-container.yml").read_text())
PUBLISH = WORKFLOW["jobs"]["publish"]


def _step(step_id: str) -> dict:
    return next(step for step in PUBLISH["steps"] if step.get("id") == step_id)


def test_publication_only_tags_the_versioned_artifact():
    # PyYAML's YAML 1.1 parser reads the GitHub Actions `on` key as True.
    events = WORKFLOW.get("on", WORKFLOW.get(True))
    assert events["release"]["types"] == ["published"]
    assert set(events["workflow_dispatch"]["inputs"]) == {"ref"}
    metadata = _step("meta")
    assert metadata["with"]["flavor"] == "latest=false"
    assert metadata["with"]["tags"].splitlines() == [
        "type=raw,value=${{ steps.release.outputs.tag }}"
    ]
    push = _step("push")
    assert push["with"]["tags"] == "${{ steps.meta.outputs.tags }}"
    assert push["with"]["platforms"] == "linux/amd64,linux/arm64"
    assert push["with"]["sbom"] is True
    assert push["with"]["provenance"] == "mode=max"


def test_one_release_publishes_every_image_compose_pulls():
    """docker-compose.yml pins the server, lease-plane and database images to the release tag."""
    strategy = PUBLISH["strategy"]
    # One image's failure must not cancel another's build.
    assert strategy["fail-fast"] is False
    artifacts = {entry["artifact"]: entry for entry in strategy["matrix"]["include"]}
    assert set(artifacts) == {"server", "lease-plane", "postgres"}
    assert artifacts["server"]["image_suffix"] == ""
    assert artifacts["server"]["context"] == "."
    assert artifacts["server"]["dockerfile"] == "Dockerfile"
    assert artifacts["lease-plane"]["image_suffix"] == "-lease-plane"
    assert artifacts["lease-plane"]["context"] == "."
    assert artifacts["lease-plane"]["dockerfile"] == "elixir/lease_plane/Dockerfile"
    # The database image builds from db/postgres, matching docker-compose.yml.
    assert artifacts["postgres"]["image_suffix"] == "-postgres"
    assert artifacts["postgres"]["context"] == "db/postgres"
    assert artifacts["postgres"]["dockerfile"] == "db/postgres/Dockerfile.age-vector"
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())["services"]
    assert compose["postgres-age"]["build"]["context"] == "db/postgres"
    assert compose["postgres-age"]["build"]["dockerfile"] == "Dockerfile.age-vector"

    image = "${{ env.REGISTRY }}/${{ env.IMAGE_NAME }}${{ matrix.image_suffix }}"
    assert _step("meta")["with"]["images"] == image
    push = _step("push")
    assert push["with"]["context"] == "${{ matrix.context }}"
    assert push["with"]["file"] == "${{ matrix.dockerfile }}"
    # Each image keeps its own build cache instead of evicting the other's.
    assert "scope=${{ matrix.artifact }}" in push["with"]["cache-from"]
    assert "scope=${{ matrix.artifact }}" in push["with"]["cache-to"]
    # Neither the server nor the lease plane carries .git; their /health
    # build_sha comes from here. The database image takes no such argument.
    assert "UNITARES_BUILD_SHA=" in push["with"]["build-args"]
    assert "matrix.artifact != 'postgres'" in push["with"]["build-args"]
    server_dockerfile = (ROOT / "Dockerfile").read_text()
    assert "ARG UNITARES_BUILD_SHA=" in server_dockerfile
    assert "ENV UNITARES_IMAGE_BUILD_SHA=${UNITARES_BUILD_SHA}" in server_dockerfile
    attest = next(
        step
        for step in PUBLISH["steps"]
        if "attest-build-provenance" in step.get("uses", "")
    )
    assert attest["with"]["subject-name"] == image
    assert attest["with"]["subject-digest"] == "${{ steps.push.outputs.digest }}"
    assert attest["with"]["push-to-registry"] is True


def test_a_published_release_tag_is_never_replaced():
    """Compose pulls every image by tag; a re-dispatch must not rebuild
    over the digest Promote Release verified."""
    guard = _step("existing")
    # Every artifact, not only the lease plane: Compose now pulls all three.
    assert "if" not in guard
    assert "docker buildx imagetools inspect" in guard["run"]
    assert 'skip=true' in guard["run"]
    steps = PUBLISH["steps"]
    login = next(i for i, st in enumerate(steps) if "login-action" in st.get("uses", ""))
    assert login < steps.index(guard) < steps.index(_step("push"))
    assert _step("push")["if"] == "steps.existing.outputs.skip != 'true'"


def test_a_published_image_without_provenance_fails_instead_of_being_attested():
    """A digest under the tag that this workflow cannot vouch for stops the run.

    An interrupted publication and an out-of-band push look the same here.
    Attesting the existing digest would sign build provenance for an image
    this run never built, and Promote Release would then accept it. The run
    fails closed instead, and never attests anything it did not push.
    """
    guard = _step("existing")
    run = guard["run"]
    # The guard checks the binding Promote Release verifies before skipping.
    for flag in ("--signer-workflow", "publish-container.yml",
                 '--source-ref "refs/tags/$RELEASE_TAG"', "--source-digest"):
        assert flag in run
    verify = run.index("gh attestation verify")
    # Unverifiable: fail before reporting the tag as safely published.
    assert run.index("exit 1", verify) < run.index("skip=true")
    assert "attested=" not in run
    steps = PUBLISH["steps"]
    attest = next(st for st in steps if "attest-build-provenance" in st.get("uses", ""))
    assert attest["if"] == "steps.existing.outputs.skip != 'true'"
    assert attest["with"]["subject-digest"] == "${{ steps.push.outputs.digest }}"
    assert "existing" not in attest["with"]["subject-digest"]
    # Never a rebuild: the push stays gated on skip alone.
    assert _step("push")["if"] == "steps.existing.outputs.skip != 'true'"


_DIGEST = "sha256:" + "a" * 64
_FAKE_DOCKER = f"""#!/bin/sh
case "$FAKE_IMAGE" in
  present) echo '{{"digest":"{_DIGEST}"}}'; exit 0 ;;
  absent) echo "ERROR: ghcr.io/cirwel/unitares:v9.9.9: manifest unknown" >&2; exit 1 ;;
  absent_code) echo "ERROR: MANIFEST_UNKNOWN: manifest unknown to registry" >&2; exit 1 ;;
  absent_head_404) echo "ERROR: unexpected status from HEAD request to https://ghcr.io/v2/cirwel/unitares/manifests/v9.9.9: 404 Not Found" >&2; exit 1 ;;
  registry_error) echo "ERROR: unexpected status from HEAD request: 502 Bad Gateway" >&2; exit 1 ;;
  auth_404) echo "ERROR: failed to fetch token from https://ghcr.io/token: 404 Not Found" >&2; exit 1 ;;
  *) echo "unknown FAKE_IMAGE=$FAKE_IMAGE" >&2; exit 2 ;;
esac
"""
_FAKE_GH = """#!/bin/sh
case "$1" in
  attestation)
    [ "$FAKE_VERIFY" = ok ] && exit 0
    echo "verification failed: $FAKE_VERIFY" >&2; exit 1 ;;
  api)
    case "$FAKE_API" in
      404) echo "gh: Not Found (HTTP 404)" >&2; exit 1 ;;
      down) echo "gh: Bad Gateway (HTTP 502)" >&2; exit 1 ;;
      *) echo "$FAKE_API"; exit 0 ;;
    esac ;;
esac
exit 2
"""


def _run_guard(tmp_path, *, image="present", verify="ok", api="0"):
    """Run the guard's own script, under the shell GitHub uses, with gh and docker faked."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("docker", _FAKE_DOCKER), ("gh", _FAKE_GH)):
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    output = tmp_path / "github_output"
    output.write_text("")
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "GITHUB_OUTPUT": str(output),
        "GITHUB_REPOSITORY": "cirwel/unitares",
        "RELEASE_TAG": "v9.9.9",
        "REPOSITORY": "ghcr.io/cirwel/unitares",
        "FAKE_IMAGE": image,
        "FAKE_VERIFY": verify,
        "FAKE_API": api,
    }
    proc = subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", _step("existing")["run"]],
        cwd=ROOT, env=env, capture_output=True, text=True, check=False,
    )
    return proc.returncode, proc.stdout + proc.stderr, output.read_text()


DELETE_ADVICE = "Delete that package version in GHCR"


@pytest.mark.parametrize("case, kwargs, code, says, skip", [
    ("new release", {"image": "absent"}, 0, None, "skip=false"),
    ("new release (OCI code)", {"image": "absent_code"}, 0, None, "skip=false"),
    ("new release (manifest HEAD 404)", {"image": "absent_head_404"}, 0, None, "skip=false"),
    ("registry inspection outage fails closed", {"image": "registry_error"}, 1, "failing closed", None),
    ("auth endpoint 404 fails closed", {"image": "auth_404"}, 1, "failing closed", None),
    ("attested release", {"verify": "ok"}, 0, "already published", "skip=true"),
    ("no attestation (empty list)", {"verify": "none", "api": "0"}, 1, DELETE_ADVICE, None),
    ("no attestation (404)", {"verify": "none", "api": "404"}, 1, DELETE_ADVICE, None),
    ("foreign attestation", {"verify": "mismatch", "api": "2"}, 1, "Investigate before deleting", None),
    ("check could not run", {"verify": "timeout", "api": "down"}, 1, "do not delete the image", None),
])
def test_the_guard_names_its_remedy_only_for_the_case_it_found(
        tmp_path, case, kwargs, code, says, skip):
    """Deleting a release image is the remedy only when this repository holds
    no attestation for it. A verify that failed for another reason, including
    a check that could not run, must never print that advice, and the
    verifier's own output stays visible."""
    rc, out, github_output = _run_guard(tmp_path, **kwargs)
    assert rc == code, (case, out)
    if says:
        assert says in out, (case, out)
    if says != DELETE_ADVICE:
        assert DELETE_ADVICE not in out, (case, out)
    if skip:
        assert skip in github_output, (case, github_output)
    else:
        assert "skip=" not in github_output, (case, github_output)
    if kwargs.get("verify", "ok") != "ok" and kwargs.get("image") not in ("absent", "absent_code", "absent_head_404", "registry_error", "auth_404"):
        assert "verification failed" in out, (case, out)


def test_database_image_check_rebuilds_on_every_build_input():
    check = yaml.safe_load((ROOT / ".github/workflows/postgres-image.yml").read_text())
    events = check.get("on", check.get(True))
    for event in ("push", "pull_request"):
        paths = set(events[event]["paths"])
        assert {
            "db/postgres/Dockerfile.age-vector",
            "db/postgres/init-extensions.sql",
            ".github/workflows/publish-container.yml",
        } <= paths
    build = next(
        step for step in check["jobs"]["build"]["steps"]
        if "build-push-action" in step.get("uses", "")
    )
    assert build["with"]["context"] == "db/postgres"
    assert build["with"]["file"] == "db/postgres/Dockerfile.age-vector"
    assert build["with"]["platforms"] == "linux/amd64,linux/arm64"
    assert build["with"]["push"] is False


def test_lease_plane_image_check_rebuilds_on_every_build_input():
    check = yaml.safe_load((ROOT / ".github/workflows/lease-plane-image.yml").read_text())
    events = check.get("on", check.get(True))
    for event in ("push", "pull_request"):
        paths = set(events[event]["paths"])
        assert {
            "elixir/lease_plane/**",
            "elixir/unitares_sdk/**",
            ".dockerignore",
            ".github/workflows/publish-container.yml",
        } <= paths


_PUBLISHED_DOCKERFILES = [
    entry["dockerfile"] for entry in PUBLISH["strategy"]["matrix"]["include"]
]
_INDEX_PIN = re.compile(r"^[^@\s]+:[^@\s:/]+@sha256:[0-9a-f]{64}$")


def _external_from_refs(dockerfile: str) -> list[str]:
    """The base-image references of every `FROM` that is not a local stage."""
    stages: set[str] = set()
    refs: list[str] = []
    for raw in (ROOT / dockerfile).read_text().splitlines():
        parts = raw.strip().split()
        if not parts or parts[0].upper() != "FROM":
            continue
        args = [p for p in parts[1:] if not p.startswith("--")]
        if args[0] not in stages:
            refs.append(args[0])
        if len(args) >= 3 and args[1].upper() == "AS":
            stages.add(args[2])
    return refs


@pytest.mark.parametrize("dockerfile", _PUBLISHED_DOCKERFILES)
def test_published_images_build_on_digest_pinned_bases(dockerfile):
    """A release image is attested; its base must not be whatever a mutable tag
    names on release day. Each external base carries its tag (for review and
    Dependabot) and the multi-arch index digest it must resolve to."""
    refs = _external_from_refs(dockerfile)
    assert refs, dockerfile
    for ref in refs:
        assert _INDEX_PIN.match(ref), f"{dockerfile}: FROM {ref} is not tag@sha256-pinned"


def test_database_image_builds_pgvector_from_a_verified_commit():
    """A git tag can be moved. The build compares the commit the cloned tag
    resolved to with the pinned commit, and builds that same tree.

    Checking out the pinned commit first and then comparing HEAD would always
    pass: it never looks at what the tag named."""
    dockerfile = (ROOT / "db/postgres/Dockerfile.age-vector").read_text()
    pin = re.search(r"^ARG PGVECTOR_COMMIT=([0-9a-f]{40})$", dockerfile, re.M)
    assert pin, "pgvector must be pinned to a full 40-hex commit"
    start = dockerfile.index("git clone")
    run = dockerfile[start : dockerfile.index("make install", start)]
    assert '--branch "$PGVECTOR_VERSION"' in run
    check = 'test "$(git rev-parse HEAD)" = "$PGVECTOR_COMMIT"'
    assert check in run
    between = run[: run.index(check)]
    # Nothing between the clone and the check may move HEAD off the tag.
    for mover in ("checkout", "switch", "reset", "fetch", "pull"):
        assert f"git {mover}" not in between and f" {mover} " not in between, mover
    # Nor may anything after it, up to the build.
    after = run[run.index(check) : run.index("make OPTFLAGS")]
    for mover in ("checkout", "switch", "reset", "fetch", "pull"):
        assert mover not in after, mover


@pytest.mark.parametrize(
    "var_prefix, repo_url, subdir",
    [
        ("PGVECTOR", "https://github.com/pgvector/pgvector.git", "vector"),
    ],
)
def test_glama_install_builds_extensions_from_verified_commits(var_prefix, repo_url, subdir):
    """docker/glama/install.sh verifies each cloned extension tag against a
    full 40-hex commit pin before running make, with no HEAD-moving git
    commands in between, and no longer builds retired Apache AGE."""
    script = (ROOT / "docker/glama/install.sh").read_text()
    assert "apache/age" not in script
    version_pin = re.search(rf'^{var_prefix}_VERSION="([^"]+)"$', script, re.M)
    commit_pin = re.search(rf'^{var_prefix}_COMMIT="([0-9a-f]{{40}})"$', script, re.M)
    assert version_pin, f"{var_prefix}_VERSION must be defined in docker/glama/install.sh"
    assert commit_pin, f"{var_prefix}_COMMIT must be pinned to a full 40-hex commit"

    clone_line = f'git clone --depth 1 --branch "${var_prefix}_VERSION" {repo_url} "$build_dir/{subdir}"'
    check_line = f'test "$(git -C "$build_dir/{subdir}" rev-parse HEAD)" = "${var_prefix}_COMMIT"'
    make_prefix = f'make -C "$build_dir/{subdir}" '
    install_line = f'make -C "$build_dir/{subdir}" install'

    assert clone_line in script
    start = script.index(clone_line)
    end = script.index(install_line, start)
    block = script[start:end]

    assert check_line in block
    check_pos = block.index(check_line)
    make_pos = block.index(make_prefix, check_pos)

    between = block[:check_pos]
    for mover in ("checkout", "switch", "reset", "fetch", "pull"):
        assert f"git {mover}" not in between and f" {mover} " not in between, mover

    after = block[check_pos:make_pos]
    for mover in ("checkout", "switch", "reset", "fetch", "pull"):
        assert mover not in after, mover


def test_glama_pgvector_pin_matches_database_dockerfile():
    """Keep the Glama and Postgres pgvector commit pins aligned when on the same tag."""
    dockerfile = (ROOT / "db/postgres/Dockerfile.age-vector").read_text()
    script = (ROOT / "docker/glama/install.sh").read_text()
    df_ver = re.search(r"^ARG PGVECTOR_VERSION=(\S+)$", dockerfile, re.M)
    df_sha = re.search(r"^ARG PGVECTOR_COMMIT=([0-9a-f]{40})$", dockerfile, re.M)
    gl_ver = re.search(r'^PGVECTOR_VERSION="([^"]+)"$', script, re.M)
    gl_sha = re.search(r'^PGVECTOR_COMMIT="([0-9a-f]{40})"$', script, re.M)
    assert df_ver and df_sha and gl_ver and gl_sha
    if df_ver.group(1) == gl_ver.group(1):
        assert gl_sha.group(1) == df_sha.group(1)


def test_dependabot_bumps_every_published_base_image():
    """Digest pins only stay current if Dependabot proposes their bumps."""
    config = yaml.safe_load((ROOT / ".github/dependabot.yml").read_text())
    docker = next(u for u in config["updates"] if u["package-ecosystem"] == "docker")
    covered = set(docker.get("directories", [docker.get("directory")]))
    for dockerfile in _PUBLISHED_DOCKERFILES:
        directory = "/" + str(Path(dockerfile).parent).lstrip(".").strip("/")
        assert directory in covered, f"{dockerfile} has no Dependabot docker coverage"
