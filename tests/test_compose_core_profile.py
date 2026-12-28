"""docker-compose.core.yml stays a valid overlay of docker-compose.yml.

The core profile names services from the default stack. The Minimal Core Matrix
runs it with Docker, but only when its own files change, so a rename in
docker-compose.yml would break the profile without that workflow noticing.
These checks run on every change and need no Docker.
"""

from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


class _ComposeLoader(yaml.SafeLoader):
    """SafeLoader that reads Compose's `!override` / `!reset` merge tags."""


def _tagged(loader, _suffix, node):
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node, deep=True)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node, deep=True)
    return loader.construct_scalar(node)


_ComposeLoader.add_multi_constructor("!", _tagged)


def _services(name: str) -> dict:
    return yaml.load((ROOT / name).read_text(), Loader=_ComposeLoader)["services"]


def test_core_profile_names_only_default_stack_services():
    default = _services("docker-compose.yml")
    core = _services("docker-compose.core.yml")
    assert set(core) <= set(default), set(core) - set(default)


def test_core_profile_turns_off_redis_and_the_lease_plane():
    core = _services("docker-compose.core.yml")
    for service in ("redis", "lease-plane"):
        assert core[service]["profiles"] == ["off"], service
    env = core["governance-mcp"]["environment"]
    assert env["REDIS_ENABLED"] == "0"
    assert env["LEASE_PLANE_BEARER_TOKEN"] == ""


def test_core_server_waits_only_on_a_database_the_default_stack_starts():
    default = _services("docker-compose.yml")
    core = _services("docker-compose.core.yml")
    depends = core["governance-mcp"]["depends_on"]
    assert set(depends) == {"postgres-age"}
    assert "postgres-age" in default
    # The default server depends on the services the core profile removes;
    # the override must replace that list, or Compose would still start them.
    assert set(default["governance-mcp"]["depends_on"]) - {"postgres-age"}
    assert "!override" in (ROOT / "docker-compose.core.yml").read_text()


def test_the_matrix_measures_the_shipped_file():
    workflow = (ROOT / ".github/workflows/minimal-core-matrix.yml").read_text()
    assert "'docker-compose.core.yml'" in workflow  # path filter
    assert '"-f docker-compose.core.yml"' in workflow  # the minimal-core leg


def _core_environment() -> dict:
    """The governance-mcp environment with the core overlay applied."""
    default = _services("docker-compose.yml")["governance-mcp"]["environment"]
    overlay = _services("docker-compose.core.yml")["governance-mcp"]["environment"]
    return {**default, **overlay}


def test_core_profile_runs_no_check_in_assessor():
    env = _core_environment()
    assert env["UNITARES_CHECKIN_ASSESSOR"] == "none"
    # The default stack keeps the EISV assessor: it never names the setting,
    # so the server's default (eisv) applies.
    default = _services("docker-compose.yml")["governance-mcp"]["environment"]
    assert "UNITARES_CHECKIN_ASSESSOR" not in default
    # No assessor needs the observe posture. The overlay does not force it
    # (an enforce value in .env makes the server refuse to start, loudly);
    # the default it inherits is observe.
    assert "UNITARES_POLICY_ACTUATION" not in _services("docker-compose.core.yml")["governance-mcp"]["environment"]
    assert env["UNITARES_POLICY_ACTUATION"] == "${UNITARES_POLICY_ACTUATION:-observe}"


def test_core_profile_dialectic_uses_the_postgres_writer(monkeypatch):
    """#3059 made the default stack resolve dialectic writes on BEAM and
    enforce the lease plane's identity binding on them. The core profile has
    no lease plane, so with those defaults every dialectic request refused
    (identity_verification_unavailable). The overlay turns both off."""
    from src.mcp_handlers.dialectic import beam_resolve_client as client

    env = _core_environment()
    assert env["UNITARES_DIALECTIC_BEAM_RESOLUTION"] == "0"
    assert env["UNITARES_LEASE_IDENTITY_BINDING"] == "off"
    assert env["LEASE_PLANE_BEARER_TOKEN"] == ""

    # The values the server reads on the core profile: no BEAM attempt, and
    # the PostgreSQL fallback is allowed (the default stack's enforce would
    # raise here when the bearer is empty).
    monkeypatch.setenv("UNITARES_DIALECTIC_BEAM_RESOLUTION", env["UNITARES_DIALECTIC_BEAM_RESOLUTION"])
    monkeypatch.setenv("UNITARES_LEASE_IDENTITY_BINDING", env["UNITARES_LEASE_IDENTITY_BINDING"])
    monkeypatch.setenv("UNITARES_LEASE_IDENTITY_BOUND_SURFACE_KINDS", "maintenance,dialectic_beam")
    monkeypatch.setenv("LEASE_PLANE_BEARER_TOKEN", "")
    assert client.beam_resolution_enabled() is False
    assert client.dialectic_identity_enforced() is False
    assert client._fallback_or_refuse("create_session") is None

    # What the overlay corrects: the default stack's values with the lease
    # plane's bearer blanked refuse instead of falling back.
    monkeypatch.setenv("UNITARES_DIALECTIC_BEAM_RESOLUTION", "1")
    monkeypatch.setenv("UNITARES_LEASE_IDENTITY_BINDING", "enforce")
    with pytest.raises(client.BeamDialecticPolicyRefusal):
        client._fallback_or_refuse("create_session")


def test_core_profile_turns_on_no_dev_fleet_machinery():
    """Residents, orchestrated review, governed spawn, route packs, dashboard
    extensions and operator-gated writers stay at the default stack's off
    values; the overlay sets none of them."""
    env = _core_environment()
    for name in (
        "UNITARES_RESIDENTS", "UNITARES_ROUTE_PACKS", "UNITARES_ROUTE_PACKS_FILE",
        "UNITARES_DASHBOARD_EXT_DIR", "UNITARES_OPERATOR_TOKENS",
    ):
        assert env[name] == "${%s:-}" % name, name
    for name in (
        "UNITARES_DIALECTIC_ORCHESTRATED_REVIEW", "UNITARES_DIALECTIC_GOVERNED_SPAWN",
        "UNITARES_HOST_ADAPTER_ENABLED",
    ):
        assert name not in env, name
    overlay = set(_services("docker-compose.core.yml")["governance-mcp"]["environment"])
    assert overlay == {
        "REDIS_ENABLED", "LEASE_PLANE_BEARER_TOKEN", "UNITARES_DIALECTIC_BEAM_RESOLUTION",
        "UNITARES_LEASE_IDENTITY_BINDING", "UNITARES_CHECKIN_ASSESSOR",
    }


def test_default_compose_makes_redis_opt_in(monkeypatch):
    from config.governance_config import (
        session_mirror_apply_enabled,
        session_mirror_shadow_enabled,
    )
    from src.cache.redis_client import RedisConfig, is_redis_enabled

    default = _services("docker-compose.yml")
    assert default["redis"]["profiles"] == ["redis"]
    assert "redis" not in default["governance-mcp"]["depends_on"]
    env = default["governance-mcp"]["environment"]
    assert env["REDIS_URL"] == "${REDIS_URL:-}"
    # Empty default keeps Redis off when REDIS_URL is unset while letting
    # REDIS_URL-only opt-in (--profile redis) enable Redis automatically.
    assert env["REDIS_ENABLED"] == "${REDIS_ENABLED:-}"
    # Sentinel configuration in .env must also reach governance-mcp cleanly.
    assert env["REDIS_SENTINEL_HOSTS"] == "${REDIS_SENTINEL_HOSTS:-}"
    assert env["REDIS_SENTINEL_MASTER"] == "${REDIS_SENTINEL_MASTER:-mymaster}"
    # Session-mirror rollback flags are wired through with empty defaults so
    # unset/.env-empty preserves default-ON while setting 0 reaches the container.
    assert env["UNITARES_SESSION_MIRROR_APPLY"] == "${UNITARES_SESSION_MIRROR_APPLY:-}"
    assert env["UNITARES_SESSION_MIRROR_SHADOW"] == "${UNITARES_SESSION_MIRROR_SHADOW:-}"

    # Verify empty forwarded Sentinel vars stay disabled & preserve default master.
    monkeypatch.setenv("REDIS_URL", "")
    monkeypatch.setenv("REDIS_ENABLED", "")
    monkeypatch.setenv("REDIS_SENTINEL_HOSTS", "")
    monkeypatch.setenv("REDIS_SENTINEL_MASTER", "")
    assert is_redis_enabled() is False
    cfg_empty = RedisConfig()
    assert cfg_empty.sentinel_hosts is None
    assert cfg_empty.sentinel_master == "mymaster"

    # Setting REDIS_SENTINEL_HOSTS alone enables Redis and forwards custom master.
    monkeypatch.setenv("REDIS_SENTINEL_HOSTS", "sentinel1:26379,sentinel2:26379")
    monkeypatch.setenv("REDIS_SENTINEL_MASTER", "unitares-prod")
    assert is_redis_enabled() is True
    cfg_sent = RedisConfig()
    assert cfg_sent.sentinel_hosts == "sentinel1:26379,sentinel2:26379"
    assert cfg_sent.sentinel_master == "unitares-prod"

    monkeypatch.setenv("UNITARES_SESSION_MIRROR_APPLY", "")
    monkeypatch.setenv("UNITARES_SESSION_MIRROR_SHADOW", "")
    assert session_mirror_apply_enabled() is True
    assert session_mirror_shadow_enabled() is True

    monkeypatch.setenv("UNITARES_SESSION_MIRROR_APPLY", "0")
    monkeypatch.setenv("UNITARES_SESSION_MIRROR_SHADOW", "0")
    assert session_mirror_apply_enabled() is False
    assert session_mirror_shadow_enabled() is False


def test_no_lease_plane_overlay_does_not_depend_on_profiled_redis():
    overlay = _services(".github/minimal-core/no-lease-plane.yml")
    depends = overlay["governance-mcp"]["depends_on"]
    assert set(depends) == {"postgres-age"}


def test_the_matrix_probe_measures_the_core_record():
    probe = (ROOT / "scripts/ci/minimal_core_probe.py").read_text()
    assert '"core_record"' in probe
    assert "core.checkpoints" in probe and "core.agent_state" in probe
