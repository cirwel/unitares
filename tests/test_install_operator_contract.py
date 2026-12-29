"""Cross-file guardrails for the supported install and operator contract."""

from __future__ import annotations

import os
import re
import subprocess
import tomllib
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parent.parent


def _read(relative: str) -> str:
    return (REPO_ROOT / relative).read_text()


def _current_version() -> str:
    return _read("VERSION").strip()


def test_shared_contract_http_setup_has_runnable_dependency_contract() -> None:
    install = (
        '3. Install dependencies: '
        '`pip install -e ".[full]" -c constraints.txt`'
    )
    start = 'Start: `python src/mcp_server.py --port 8767`'

    for relative in ("AGENTS.md", "CLAUDE.md"):
        setup = _read(relative).split("## Setup\n", 1)[1].split("\n## ", 1)[0]
        assert install in setup
        assert start in setup

    project = tomllib.loads(_read("pyproject.toml"))["project"]
    # The `.[full]` command above must keep working; what it named is installed
    # by default now, because the `unitares` command runs the whole server.
    assert "full" in project["optional-dependencies"]
    full = project["dependencies"]
    assert "uvicorn>=0.35.0,<1.0.0" in full
    assert any(requirement.startswith("starlette") for requirement in full)
    assert "webauthn>=2.8.0,<4.0.0" in full
    for requirements_file in ("requirements/full.txt", "requirements/docker.txt"):
        assert "uvicorn>=0.35.0,<1.0.0" in _read(requirements_file)
        assert "cryptography>=41.0.0,<52.0.0" in _read(requirements_file)
        assert "webauthn>=2.8.0,<4.0.0" in _read(requirements_file)


def _requirement_name(requirement: str) -> str:
    """'sentence-transformers>=2.2.0,<7.0.0' -> 'sentence-transformers'."""
    return re.split(r"[<>=!~\[;]", requirement, maxsplit=1)[0].strip().lower()


def _installed_names(relative: str) -> set[str]:
    """Package names a pip requirements file actually installs.

    Commented lines are deliberately excluded: both requirements/docker.txt and
    requirements/full.txt park an opt-in dependency as a commented re-enable
    line, and a commented line installs nothing.
    """
    names = set()
    for line in _read(relative).splitlines():
        line = line.strip()
        if not line or line.startswith(("#", "-r ", "-c ", "--")):
            continue
        names.add(_requirement_name(line))
    return names


def test_full_extra_and_requirements_full_agree_on_what_is_installed() -> None:
    """What a plain install (and `.[full]`) carries and requirements/full.txt are
    hand-maintained separately, and nothing compared them as sets.

    That is how sentence-transformers came to sit in both while the container
    excluded it, and it is how a later edit to one file could silently miss the
    other: CI installs requirements/full.txt, the documented dev setup installs
    `.[full]`, so a divergence gives the two paths different dependency trees
    with no failing check anywhere.

    Directional on purpose. requirements/full.txt is a superset — it also
    carries the `dev` extra plus fakeredis, which is in no extra at all — so
    this asserts only that nothing in `full` is missing from it.
    """
    project = tomllib.loads(_read("pyproject.toml"))["project"]
    declared = project["dependencies"] + project["optional-dependencies"]["full"]
    full = {_requirement_name(requirement) for requirement in declared}
    assert "uvicorn" in full  # The server's requirements are really in the set.
    # full.txt starts with `-r core.txt`.
    assert "\n-r core.txt\n" in _read("requirements/full.txt")
    installed = _installed_names("requirements/full.txt") | _installed_names("requirements/core.txt")

    missing = sorted(full - installed)
    assert not missing, (
        f"installed by pyproject but not by "
        f"requirements/full.txt: {missing}"
    )


def test_optional_extras_are_not_installed_by_default() -> None:
    """A package in an opt-in extra must not arrive by default anyway.

    `embeddings` exists because sentence-transformers pulls torch and, on
    Linux, the whole CUDA wheel set with no GPU check (5.9 GB installed versus
    162 MB without). The extra only means something if the default install
    paths leave it out, so assert that rather than trusting the comment.
    """
    project = tomllib.loads(_read("pyproject.toml"))["project"]
    extras = project["optional-dependencies"]
    optional = {_requirement_name(r) for r in extras["embeddings"]}

    for requirements_file in ("requirements/full.txt", "requirements/docker.txt"):
        leaked = sorted(optional & _installed_names(requirements_file))
        assert not leaked, (
            f"{requirements_file} installs {leaked}, which the `embeddings` "
            f"extra exists to keep off the default path"
        )

    default = {_requirement_name(r) for r in project["dependencies"] + extras["full"]}
    assert not (optional & default), (
        "the `embeddings` extra duplicates a package every install already "
        "gets, so leaving it out would change nothing"
    )


def test_dev_install_provides_starlette_testclient_backend() -> None:
    project = tomllib.loads(_read("pyproject.toml"))["project"]
    dev = project["optional-dependencies"]["dev"]
    dev_httpx2 = [r for r in dev if _requirement_name(r) == "httpx2"]
    full_httpx2 = [
        line.strip()
        for line in _read("requirements/full.txt").splitlines()
        if line.strip()
        and not line.strip().startswith(("#", "-r ", "-c ", "--"))
        and _requirement_name(line.strip()) == "httpx2"
    ]

    assert dev_httpx2, "dev extra must declare httpx2 for Starlette TestClient"
    assert full_httpx2, "requirements/full.txt must declare httpx2 for Starlette TestClient"
    assert any(re.search(r">=2\.\d+", r) and "<3.0.0" in r for r in dev_httpx2)
    assert dev_httpx2 == full_httpx2


def test_the_readme_offers_one_install_and_the_manual_the_rest() -> None:
    readme = _read("README.md")
    manual = _read("docs/manual/02-install.md")

    # One way in, so a newcomer has nothing to choose. It names no version:
    # uvx fetches the published one.
    install = readme.split("## Install\n", 1)[1].split("\n## ", 1)[0]
    assert "docs/manual/02-install.md" in install
    for other in ("docker compose", "git clone", "brew install", "make demo", "make coordination-demo"):
        assert other not in readme
    assert re.search(r"--branch v\d", readme) is None

    # Source bumps must not advertise an unavailable release. The manual's pin
    # advances only after tag, release page, and container verification.
    published = _read("PUBLISHED_VERSION").strip()
    assert f"git clone --branch v{published} --depth 1" in manual
    assert "docker compose up -d --wait" in manual
    assert "`docker compose down` without `-v`" in manual
    assert "scripts/install/launch.sh" in manual


def test_operator_manual_keeps_coordination_validation_detail() -> None:
    manual = _read("docs/manual/02-install.md")
    operating = _read("docs/manual/06-operating.md")
    compose = _read("docker-compose.yml")

    assert "make coordination-demo" in manual
    assert "one-command install/start" in manual
    assert "depends_on:" in compose
    assert "redis:" in compose
    assert "lease-plane:" in compose
    assert 'dockerfile: elixir/lease_plane/Dockerfile' in compose
    # A release checkout pulls the lease-plane image built from its own tag, so
    # the pin follows VERSION; the build block stays so a missing tag, or
    # `--build`, compiles the checked-out source.
    lease_plane = compose.split("\n  lease-plane:\n", 1)[1].split("\n  governance-mcp:\n", 1)[0]
    assert (
        f"    image: ghcr.io/cirwel/unitares-lease-plane:v{_current_version()}\n"
        in lease_plane
    )
    assert "    pull_policy: missing\n" in lease_plane
    assert "    build:\n" in lease_plane
    assert ":latest" not in lease_plane
    # The database and server follow the same pattern: pulled from the
    # release's own tag, built from source when the tag is missing or on --build.
    postgres = compose.split("\n  postgres-age:\n", 1)[1].split("\n  redis:\n", 1)[0]
    server = compose.split("\n  governance-mcp:\n", 1)[1]
    for block, image in (
        (postgres, "ghcr.io/cirwel/unitares-postgres"),
        (server, "ghcr.io/cirwel/unitares"),
    ):
        assert f"    image: {image}:v{_current_version()}\n" in block
        assert "    pull_policy: missing\n" in block
        assert "    build:\n" in block
    assert ":latest" not in postgres
    assert "unitares:latest" not in server
    assert '"127.0.0.1:${LEASE_PLANE_HOST_PORT:-8788}:8788"' in compose
    assert "LEASE_PLANE_BASE_URL: http://lease-plane:8788" in compose
    assert "UNITARES_LEASE_PLANE_URL: http://lease-plane:8788" in compose
    assert "UNITARES_LEASE_IDENTITY_BINDING:" in compose
    assert "UNITARES_LEASE_IDENTITY_BOUND_SURFACE_KINDS:" in compose
    assert "UNITARES_LEASE_IDENTITY_PROOF_FORMAT:" in compose
    assert "UNITARES_LEASE_TRUSTED_ISSUERS:" in compose
    assert (
        "UNITARES_LEASE_IDENTITY_BOUND_SURFACE_KINDS: "
        "${UNITARES_LEASE_IDENTITY_BOUND_SURFACE_KINDS:-maintenance,dialectic_beam}"
    ) in compose
    assert len(
        re.findall(r"^      UNITARES_LEASE_IDENTITY_BINDING:", server, re.MULTILINE)
    ) == 1
    assert len(
        re.findall(
            r"^      UNITARES_LEASE_IDENTITY_BOUND_SURFACE_KINDS:",
            server,
            re.MULTILINE,
        )
    ) == 1
    assert "UNITARES_DIALECTIC_BEAM_RESOLUTION: ${UNITARES_DIALECTIC_BEAM_RESOLUTION:-1}" in compose
    assert len(
        re.findall(r"^      UNITARES_LEASE_ATTESTATION_AUDIENCE:", compose, re.MULTILINE)
    ) == 2
    assert "UNITARES_LEASE_TRUST_INSECURE_HTTP_URLS:" in compose
    assert "UNITARES_LEASE_TRUST_ALLOW_INSECURE_HTTP:" not in compose
    assert "UNITARES_LEASE_ATTESTATION_SIGNING_KEY:" in compose
    assert "refusing replay" in operating
    assert "UNITARES_CONTINUITY_TOKEN_SECRET:" in compose
    assert "UNITARES_MCP_BEARER_TOKENS:" in compose
    assert (
        "UNITARES_MCP_ALLOWED_HOSTS: "
        "${UNITARES_MCP_ALLOWED_HOSTS:-localhost,127.0.0.1}"
    ) in compose
    assert (
        "UNITARES_MCP_ALLOWED_ORIGINS: "
        "${UNITARES_MCP_ALLOWED_ORIGINS:-http://localhost:8767,http://127.0.0.1:8767}"
    ) in compose
    assert (
        "UNITARES_HTTP_CORS_EXTRA_ORIGINS: "
        "${UNITARES_HTTP_CORS_EXTRA_ORIGINS:-}"
    ) in compose
    assert (
        "UNITARES_DASHBOARD_RP_ID: ${UNITARES_DASHBOARD_RP_ID:-}"
    ) in compose
    assert "UNITARES_DASHBOARD_ORIGIN: ${UNITARES_DASHBOARD_ORIGIN:-}" in compose
    assert (
        "UNITARES_MCP_BEARER_TOKEN: ${UNITARES_MCP_BEARER_TOKEN:-}"
    ) in compose
    assert (
        compose.count(
            "UNITARES_MCP_BEARER_TOKEN: ${UNITARES_MCP_BEARER_TOKEN:-}"
        )
        == 2
    )
    assert "UNITARES_REST_STRICT:" in compose
    assert "http://127.0.0.1:8767/health/ready" in compose
    assert "http://127.0.0.1:8767/v1/tools -o /dev/null" not in compose
    cloud_runbook = _read("docs/operations/cloud-session-plugin.md")
    assert "does **not** prove automatic hooks are active" in cloud_runbook
    assert "git show origin/master:scripts/dev/cloud-session-setup.sh \\\n  | bash -s -- --verify-runtime" not in cloud_runbook
    assert 'unitares_runtime_setup="$(' in cloud_runbook
    assert 'test -n "$unitares_runtime_setup" &&' in cloud_runbook
    assert 'bash -s -- --verify-runtime <<<"$unitares_runtime_setup"' in cloud_runbook
    assert "./scripts/dev/review.sh review" not in cloud_runbook
    assert "machine with the reviewer CLI can run `./scripts/dev/review.sh --reviewer PROVIDER`." in cloud_runbook
    assert "rejecting A's" in operating
    assert "condition: service_healthy" in compose

    makefile = _read("Makefile")
    workflow = _read(".github/workflows/docker-quickstart.yml")
    assert "coordination-demo:" in makefile
    assert "scripts/demo/coordination_demo.py" in makefile
    assert "run: make coordination-demo" in workflow
    assert "elixir/lease_plane/**" in workflow


def test_cloud_runtime_verifier_fails_when_payload_extraction_fails(
    tmp_path: Path,
) -> None:
    runbook = _read("docs/operations/cloud-session-plugin.md")
    command_match = re.search(
        r"run the canonical payload in runtime\nverification mode:\n\n"
        r"```bash\n(?P<command>.*?)\n```",
        runbook,
        re.DOTALL,
    )
    assert command_match is not None

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_git = fake_bin / "git"
    fake_git.write_text("#!/bin/sh\nexit 23\n")
    fake_git.chmod(0o755)
    environment = os.environ.copy()
    environment["PATH"] = f"{fake_bin}{os.pathsep}{environment['PATH']}"

    completed = subprocess.run(
        ["bash", "-c", command_match.group("command")],
        cwd=REPO_ROOT,
        env=environment,
        check=False,
    )

    assert completed.returncode == 23


def test_cloud_deploy_runbook_bootstraps_the_first_passkey() -> None:
    runbook = _read("docs/operations/cloud-deploy-runbook.md")

    assert "`UNITARES_OPERATOR_TOKENS` — configure at least one" in runbook
    assert "to bootstrap the first dashboard passkey" in runbook
    assert "X-Unitares-Operator: ${UNITARES_BOOTSTRAP_OPERATOR_TOKEN}" in runbook
    assert "https://governance.example.com/auth/enroll" in runbook
    assert "https://governance.example.com/auth/signin?enroll=1" in runbook
    assert "10-minute, single-use enrollment code" in runbook


def test_advanced_bare_metal_path_uses_one_schema_bootstrap() -> None:
    playbook = _read("docs/install/PLAYBOOK.md")
    setup = _read("scripts/install/setup.py")

    command = "./scripts/install/bootstrap_postgres.sh --apply"
    assert command in playbook
    assert "./scripts/install/bootstrap_postgres.sh --dry-run" in setup
    assert "Missing schema does not prove database" in setup
    assert "psql -U postgres" not in setup
    assert "pip install unitares-core" not in playbook


def test_reader_recovery_never_claims_schema_auto_creation() -> None:
    troubleshooting = _read("docs/guides/TROUBLESHOOTING.md")
    assert "schema auto-creates" not in troubleshooting
    assert "not auto-create one" in troubleshooting
    assert "bootstrap_postgres.sh --apply" in troubleshooting
    assert "pg_restore --list" in troubleshooting
    assert troubleshooting.index("pg_restore --list") < troubleshooting.index(
        "DROP DATABASE IF EXISTS governance"
    )


def test_operator_surfaces_reflect_postgres_primary_optional_redis() -> None:
    """After PR #3760 (PG-primary sessions & optional Redis), operator surfaces
    must not claim Redis is required or the de-facto primary session store."""
    surfaces = [
        "docs/manual/06-operating.md",
        "docs/dev/DRIFT_LEDGER.md",
        "docs/operations/database_architecture.md",
        "requirements/full.txt",
        "src/services/runtime_queries.py",
    ]
    stale = (
        "de-facto primary session store",
        "Redis runtime continuity support (required in production",
        "Redis is not optional",
    )
    for relative in surfaces:
        content = _read(relative)
        for phrase in stale:
            assert phrase not in content, f"{relative} contains stale phrase {phrase!r}"
    for doc in (
        "docs/manual/06-operating.md",
        "docs/dev/DRIFT_LEDGER.md",
        "docs/operations/database_architecture.md",
    ):
        assert "optional" in _read(doc).lower(), f"{doc} must describe Redis as optional"


def _advertised_sdk_versions() -> dict[str, str]:
    """Every SDK version this repository advertises to the public, by surface."""
    surfaces = {
        "docs/COMPATIBILITY.md": r"pip install unitares-sdk==([\d.]+)",
        "docs/public-site/index.md": r"pip install unitares-sdk==([\d.]+)",
    }
    found = {}
    for relative, pattern in surfaces.items():
        match = re.search(pattern, _read(relative))
        assert match, f"{relative} advertises no unitares-sdk install command"
        found[relative] = match.group(1)
    return found


def test_public_sdk_install_commands_agree() -> None:
    """Every public surface must name the same SDK version.

    This deliberately does NOT read agents/sdk/pyproject.toml. An earlier
    version of this test did, with the comment "the compatibility table
    advertises the version the repo *would* publish" — and would is not does.
    When #1800 bumped the declared version to 0.2.1, this test then *required*
    COMPATIBILITY.md to advertise `pip install unitares-sdk==0.2.1` while PyPI
    served 0.2.0, so a required test was holding a broken install command in
    place on a public page and reporting green.

    A public claim must be checked against the published artifact, never
    against repo intent. That check needs git tags, which this job's shallow
    checkout does not have, so it lives in scripts/ci/published_claims.py under
    the Release Seams workflow. What belongs here is the part that needs no
    network and no tags: the surfaces must not disagree with each other.
    """
    advertised = _advertised_sdk_versions()
    assert len(set(advertised.values())) == 1, (
        f"public surfaces advertise different SDK versions: {advertised}"
    )


def test_published_sdk_and_rest_envelope_are_current() -> None:
    compatibility = _read("docs/COMPATIBILITY.md")
    manual = _read("docs/manual/03-running-the-server.md")
    assert "pip install unitares-sdk==" in compatibility
    assert "Until its first PyPI release" not in compatibility
    assert "-d '{\"name\":\"<tool_name>\"" in manual
    assert "-d '{\"tool\":\"<tool_name>\"" not in manual


def _compose_service_block(compose: str, name: str, next_name: str) -> str:
    return compose.split(f"\n  {name}:\n", 1)[1].split(f"\n  {next_name}:\n", 1)[0]


def test_compose_hardening_stays_applied() -> None:
    """Regression guard for docker-compose.yml's container hardening.

    Pins the properties that don't fail loudly if they regress: a re-added
    `ports:` on postgres-age/redis silently republishes a default-credential
    database, and a dropped `cap_drop`/`security_opt` silently loosens
    container privileges. Neither breaks `docker compose up`, so nothing
    else would catch either regression.
    """
    compose = _read("docker-compose.yml")
    postgres = _compose_service_block(compose, "postgres-age", "redis")
    redis = _compose_service_block(compose, "redis", "lease-plane")
    lease_plane = compose.split("\n  lease-plane:\n", 1)[1].split(
        "\n  governance-mcp:\n", 1
    )[0]
    governance_mcp = compose.split("\n  governance-mcp:\n", 1)[1].split(
        "\nvolumes:\n", 1
    )[0]

    for name, block in (
        ("postgres-age", postgres),
        ("redis", redis),
        ("lease-plane", lease_plane),
        ("governance-mcp", governance_mcp),
    ):
        assert "security_opt:" in block, f"{name} lost security_opt"
        assert "no-new-privileges:true" in block, f"{name} lost no-new-privileges"
        assert "cap_drop:" in block, f"{name} lost cap_drop"
        assert "- ALL" in block, f"{name} lost cap_drop: ALL"

    # postgres-age and redis must not publish a host port from the base file —
    # that's the whole point of the admin overlay.
    assert "ports:" not in postgres, "postgres-age republishes a host port"
    assert "ports:" not in redis, "redis republishes a host port"
    # lease-plane and governance-mcp are meant to keep publishing.
    assert '"127.0.0.1:${LEASE_PLANE_HOST_PORT:-8788}:8788"' in lease_plane
    assert '"127.0.0.1:${GOVERNANCE_HOST_PORT:-8767}:8767"' in governance_mcp

    # redis needs these specific capabilities back to drop its own privileges
    # correctly (see the comment above cap_add in docker-compose.yml); losing
    # any of them regresses to running redis-server as root.
    for cap in ("SETUID", "SETGID", "CHOWN", "FOWNER"):
        assert f"- {cap}" in redis, f"redis lost cap_add: {cap}"

    admin_overlay = _read("docker-compose.admin.yml")
    assert '"127.0.0.1:${POSTGRES_HOST_PORT:-5432}:5432"' in admin_overlay
    assert '"127.0.0.1:${REDIS_HOST_PORT:-6379}:6379"' in admin_overlay


def test_compose_passes_the_identity_opt_outs_to_the_server() -> None:
    # The v3.3.0 upgrade notes tell a Compose operator to set these in .env;
    # .env alone does not reach the container, so each needs a passthrough on
    # the governance-mcp service, with an empty default that keeps strict on.
    compose = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    server = compose.split("\n  governance-mcp:\n", 1)[1]
    for name in (
        "STRICT_IDENTITY_REQUIRED",
        "UNITARES_IDENTITY_STRICT",
        "UNITARES_CREDENTIAL_ISSUANCE",
        "UNITARES_LEGACY_SESSION_IDS",
    ):
        assert f"      {name}: ${{{name}:-}}\n" in server, name
