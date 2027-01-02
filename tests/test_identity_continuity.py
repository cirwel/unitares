from unittest.mock import patch
import pytest


def test_identity_continuity_status_defaults_to_postgres_without_redis(monkeypatch):
    from src.services.identity_continuity import get_identity_continuity_status

    monkeypatch.delenv("UNITARES_SESSION_MIRROR_APPLY", raising=False)
    with patch("src.cache.is_redis_available", return_value=False):
        status = get_identity_continuity_status()

    assert status["mode"] == "postgres"
    assert status["redis_present"] is False
    assert status["status"] == "healthy"
    assert status["session_binding_source_of_truth"] == "postgres"
    assert status["degraded_capabilities"] == []


def test_identity_continuity_status_defaults_to_postgres_with_optional_redis(monkeypatch):
    from src.services.identity_continuity import get_identity_continuity_status

    monkeypatch.delenv("UNITARES_SESSION_MIRROR_APPLY", raising=False)
    with patch("src.cache.is_redis_available", return_value=True):
        status = get_identity_continuity_status()

    assert status["mode"] == "postgres"
    assert status["redis_present"] is True
    assert status["status"] == "healthy"
    assert "optional redis cache" in status["session_binding_backend"]


def test_identity_continuity_status_reports_redis_mode_on_rollback(monkeypatch):
    from src.services.identity_continuity import get_identity_continuity_status

    monkeypatch.setenv("UNITARES_SESSION_MIRROR_APPLY", "0")
    with patch("src.cache.is_redis_available", return_value=True):
        status = get_identity_continuity_status()

    assert status["mode"] == "redis"
    assert status["redis_present"] is True
    assert status["status"] == "healthy"


def test_identity_continuity_status_reports_degraded_local_mode_on_rollback(monkeypatch):
    from src.services.identity_continuity import get_identity_continuity_status

    monkeypatch.setenv("UNITARES_SESSION_MIRROR_APPLY", "0")
    with patch("src.cache.is_redis_available", return_value=False):
        status = get_identity_continuity_status()

    assert status["mode"] == "degraded-local"
    assert status["redis_present"] is False
    assert status["status"] == "healthy"


def test_identity_continuity_startup_message_mentions_mode_and_redis_presence():
    from src.services.identity_continuity import format_identity_continuity_startup_message

    message = format_identity_continuity_startup_message(
        {
            "mode": "postgres",
            "redis_present": False,
            "session_binding_source_of_truth": "postgres",
        }
    )

    assert "postgres" in message
    assert "Redis absent" in message


@pytest.mark.asyncio
async def test_probe_identity_continuity_status_stays_postgres_when_optional_redis_unreachable(monkeypatch):
    from src.services.identity_continuity import probe_identity_continuity_status

    monkeypatch.delenv("UNITARES_SESSION_MIRROR_APPLY", raising=False)
    with patch("src.cache.is_redis_enabled", return_value=True), \
         patch("src.cache.is_redis_available", return_value=False), \
         patch("src.cache.get_redis", return_value=None) as mock_get:
        status = await probe_identity_continuity_status()

    mock_get.assert_awaited_once()
    assert status["mode"] == "postgres"
    assert status["status"] == "warning"
    assert status["redis_present"] is False
    assert status["configured_but_unavailable"] is True
    assert "degraded-local" not in status["note"]
    assert "not configured" not in status["note"].lower()
    assert "not configured" not in status["capabilities"]["metadata_cache"].lower()


@pytest.mark.asyncio
async def test_probe_identity_continuity_detects_recovery_even_when_cached_available_false(monkeypatch):
    """Round-14 Codex #3: when is_redis_enabled() is True and cached
    is_redis_available() is False from a prior outage, probe_identity_continuity_status
    must still call get_redis() + ping() and detect recovery."""
    from unittest.mock import AsyncMock
    from src.services.identity_continuity import probe_identity_continuity_status

    class _RecoveredRedis:
        def __init__(self):
            self.ping = AsyncMock(return_value=True)

    recovered = _RecoveredRedis()
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_APPLY", raising=False)
    with patch("src.cache.is_redis_enabled", return_value=True), \
         patch("src.cache.is_redis_available", return_value=False), \
         patch("src.cache.get_redis", return_value=recovered) as mock_get:
        status = await probe_identity_continuity_status()

    mock_get.assert_awaited_once()
    recovered.ping.assert_awaited_once()
    assert status["mode"] == "postgres"
    assert status["status"] == "healthy"
    assert status["redis_present"] is True
    assert "configured_but_unavailable" not in status


@pytest.mark.asyncio
async def test_probe_identity_continuity_skips_probe_when_redis_disabled(monkeypatch):
    from src.services.identity_continuity import probe_identity_continuity_status

    monkeypatch.delenv("UNITARES_SESSION_MIRROR_APPLY", raising=False)
    with patch("src.cache.is_redis_enabled", return_value=False), \
         patch("src.cache.get_redis", return_value=None) as mock_get:
        status = await probe_identity_continuity_status()

    mock_get.assert_not_awaited()
    assert status["mode"] == "postgres"
    assert status["status"] == "healthy"
    assert status["redis_present"] is False
    assert "not configured" in status["note"].lower()


@pytest.mark.asyncio
async def test_probe_identity_continuity_status_degrades_on_rollback_when_redis_probe_fails(monkeypatch):
    from contextlib import asynccontextmanager
    from src.services.identity_continuity import probe_identity_continuity_status

    class _Conn:
        async def execute(self, _sql):
            return None

    class _DB:
        @asynccontextmanager
        async def acquire(self):
            yield _Conn()

    monkeypatch.setenv("UNITARES_SESSION_MIRROR_APPLY", "0")
    with patch("src.cache.is_redis_enabled", return_value=True), \
         patch("src.cache.is_redis_available", return_value=False), \
         patch("src.cache.get_redis", return_value=None) as mock_get, \
         patch("src.db.get_db", return_value=_DB()):
        status = await probe_identity_continuity_status()

    mock_get.assert_awaited_once()
    assert status["mode"] == "degraded-local"
    assert status["redis_present"] is False
    assert status["configured_but_unavailable"] is True


def test_identity_continuity_warns_when_apply_enabled_without_shadow(monkeypatch):
    from src.services.identity_continuity import get_identity_continuity_status

    monkeypatch.setenv("UNITARES_SESSION_MIRROR_APPLY", "1")
    monkeypatch.setenv("UNITARES_SESSION_MIRROR_SHADOW", "0")
    with patch("src.cache.is_redis_available", return_value=False):
        status = get_identity_continuity_status()

    assert status["mode"] == "degraded-postgres"
    assert status["status"] == "warning"
    assert status["session_binding_source_of_truth"] == "in-memory"
    assert status["degraded_capabilities"]
    assert "UNITARES_SESSION_MIRROR_SHADOW" in status["warning"]


@pytest.mark.asyncio
async def test_probe_identity_continuity_bounds_stalled_redis_ping_with_timeout(monkeypatch):
    import asyncio
    import src.services.identity_continuity as ic

    class _StalledRedis:
        async def ping(self):
            await asyncio.Future()

    monkeypatch.delenv("UNITARES_SESSION_MIRROR_APPLY", raising=False)
    monkeypatch.setattr(ic, "_REDIS_PROBE_TIMEOUT_SECONDS", 0.05)
    with patch("src.cache.is_redis_enabled", return_value=True), \
         patch("src.cache.get_redis", return_value=_StalledRedis()):
        status = await asyncio.wait_for(ic.probe_identity_continuity_status(), timeout=1.0)

    assert status["mode"] == "postgres"
    assert status["status"] == "warning"
    assert status["redis_present"] is False
    assert status["configured_but_unavailable"] is True
    assert "unreachable" in status["warning"].lower()
    assert "configured but unavailable" in status["capabilities"]["metadata_cache"].lower()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_payload", "expect_info"),
    [
        ({"mode": "postgres", "status": "healthy", "redis_present": False, "session_binding_source_of_truth": "postgres"}, True),
        ({"mode": "postgres", "status": "healthy", "redis_present": True, "session_binding_source_of_truth": "postgres"}, True),
        ({"mode": "redis", "status": "healthy", "redis_present": True, "session_binding_source_of_truth": "redis"}, True),
        ({"mode": "postgres", "status": "warning", "redis_present": False, "configured_but_unavailable": True, "session_binding_source_of_truth": "postgres"}, False),
        ({"mode": "degraded-postgres", "status": "warning", "redis_present": False, "session_binding_source_of_truth": "in-memory"}, False),
        ({"mode": "degraded-local", "status": "healthy", "redis_present": False, "session_binding_source_of_truth": "in-memory"}, False),
    ],
)
async def test_report_identity_continuity_logs_healthy_postgres_and_redis_at_info(
    status_payload, expect_info
):
    """Claude #3: healthy postgres/redis startup continuity logs at INFO;
    degraded modes or warning status (e.g. configured_but_unavailable) log at WARNING."""
    from unittest.mock import AsyncMock
    import src.services.mcp_server_bootstrap as bootstrap

    with patch.object(bootstrap, "probe_identity_continuity_status", AsyncMock(return_value=status_payload)), \
         patch.object(bootstrap.logger, "info") as mock_info, \
         patch.object(bootstrap.logger, "warning") as mock_warn:
        await bootstrap._report_identity_continuity()

    if expect_info:
        mock_info.assert_called_once()
        mock_warn.assert_not_called()
    else:
        mock_warn.assert_called_once()
        mock_info.assert_not_called()


@pytest.mark.asyncio
async def test_probe_identity_continuity_warns_when_migration_091_missing(monkeypatch):
    """Claude [P2] #3: when PG is primary and migration 091 columns/tables are
    absent, probe_identity_continuity_status() reports status='warning' naming
    091_identity_anchors.sql instead of 'healthy'."""
    from contextlib import asynccontextmanager
    from src.services.identity_continuity import probe_identity_continuity_status

    class _SchemaConn:
        def __init__(self, row):
            self._row = row

        async def fetchrow(self, _sql):
            return self._row

    class _SchemaDB:
        def __init__(self, row):
            self._row = row

        @asynccontextmanager
        async def acquire(self):
            yield _SchemaConn(self._row)

    monkeypatch.delenv("UNITARES_SESSION_MIRROR_APPLY", raising=False)
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_SHADOW", raising=False)

    # Pre-091 DB: missing agent_label & core.identity_anchors -> status='warning'!
    pre_091_db = _SchemaDB({
        "has_session_bindings": True,
        "has_agent_label": False,
        "has_identity_anchors": False,
    })
    with patch("src.cache.is_redis_enabled", return_value=False), \
         patch("src.db.get_db", return_value=pre_091_db):
        status = await probe_identity_continuity_status()

    assert status["mode"] == "postgres"
    assert status["status"] == "warning"
    assert status["migration_091_missing"] == [
        "core.session_bindings.agent_label",
        "core.identity_anchors",
    ]
    assert "091_identity_anchors.sql" in status["warning"]

    # Post-091 DB: all present -> status='healthy'!
    post_091_db = _SchemaDB({
        "has_session_bindings": True,
        "has_agent_label": True,
        "has_identity_anchors": True,
    })
    with patch("src.cache.is_redis_enabled", return_value=False), \
         patch("src.db.get_db", return_value=post_091_db):
        ok_status = await probe_identity_continuity_status()

    assert ok_status["mode"] == "postgres"
    assert ok_status["status"] == "healthy"
    assert "migration_091_missing" not in ok_status


@pytest.mark.asyncio
async def test_probe_identity_continuity_status_clears_reconciled_marker_on_apply0_rollback(monkeypatch):
    """Round-37 Claude [P2]: startup probe_identity_continuity_status() clears
    core.runtime_state session_primary_mode when UNITARES_SESSION_MIRROR_APPLY=0
    (even when rolled back via direct `docker compose up`), and does NOT clear
    it when APPLY=1."""
    from contextlib import asynccontextmanager
    from src.services.identity_continuity import probe_identity_continuity_status

    executed: list[str] = []

    class _Conn:
        async def execute(self, sql):
            executed.append(sql)

        async def fetchrow(self, _sql):
            return {
                "has_session_bindings": True,
                "has_agent_label": True,
                "has_identity_anchors": True,
            }

    class _DB:
        @asynccontextmanager
        async def acquire(self):
            yield _Conn()

    # 1. APPLY=0 rollback -> clears session_primary_mode marker!
    monkeypatch.setenv("UNITARES_SESSION_MIRROR_APPLY", "0")
    with patch("src.cache.is_redis_enabled", return_value=False), \
         patch("src.db.get_db", return_value=_DB()):
        await probe_identity_continuity_status()
    assert any("DELETE FROM core.runtime_state" in sql for sql in executed)

    # 2. APPLY=1 PG-primary -> does NOT clear marker!
    executed.clear()
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_APPLY", raising=False)
    with patch("src.cache.is_redis_enabled", return_value=False), \
         patch("src.db.get_db", return_value=_DB()):
        await probe_identity_continuity_status()
    assert executed == []

    # 3. Codex [P1] (1a2e6661c): APPLY=0 rollback MUST fail closed (raise RuntimeError)
    #    on DB timeout, DB error, or missing DB so rollback writers never start while a
    #    stale postgres_reconciled marker survives!
    import asyncio
    import src.services.identity_continuity as ic

    monkeypatch.setenv("UNITARES_SESSION_MIRROR_APPLY", "0")
    monkeypatch.setattr(ic, "_REDIS_PROBE_TIMEOUT_SECONDS", 0.05)

    class _ErrConn:
        async def execute(self, _sql):
            raise ConnectionError("pg down during rollback clear")

    class _ErrDB:
        @asynccontextmanager
        async def acquire(self):
            yield _ErrConn()

    class _SlowConn:
        async def execute(self, _sql):
            await asyncio.sleep(5.0)

    class _SlowDB:
        @asynccontextmanager
        async def acquire(self):
            yield _SlowConn()

    for bad_db in (None, _ErrDB(), _SlowDB()):
        with patch("src.cache.is_redis_enabled", return_value=False), \
             patch("src.db.get_db", return_value=bad_db):
            with pytest.raises(RuntimeError, match="session_primary_mode"):
                await probe_identity_continuity_status()


@pytest.mark.asyncio
async def test_probe_and_deep_health_surface_unreconciled_runtime_state(monkeypatch):
    """Round-40 Claude [P2] #2 + Round-42 Claude [P1]:
    1. When Redis is NOT configured (e.g. default no-Redis stack, local_install.py
       REDIS_ENABLED=0, or upgraded Redis-less native install), an unseeded
       core.runtime_state MUST stay status='healthy' with zero false warnings on
       both startup probe and /health/deep.
    2. When optional Redis IS configured and core.runtime_state lacks
       session_primary_mode='postgres_reconciled', BOTH startup probe and
       /health/deep surface status='warning', pg_primary_reconciled=False,
       reason='pg_primary_unreconciled', and tailored first_action.
    3. Reconciled DB reports healthy + pg_primary_reconciled=True; missing-091
       takes priority over pg_primary_unreconciled for `reason`."""
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock, MagicMock
    from src.services.identity_continuity import (
        apply_migration_091_probe,
        get_identity_continuity_status,
        probe_identity_continuity_status,
    )

    class _Conn:
        def __init__(self, schema_row, mode_row):
            self._schema_row = schema_row
            self._mode_row = mode_row

        async def fetchrow(self, sql):
            if "FROM core.runtime_state" in sql:
                return self._mode_row
            return self._schema_row

    class _DB:
        def __init__(self, schema_row, mode_row):
            self._schema_row = schema_row
            self._mode_row = mode_row

        @asynccontextmanager
        async def acquire(self):
            yield _Conn(self._schema_row, self._mode_row)

    class _HealthyRedis:
        async def ping(self):
            return True

    monkeypatch.delenv("UNITARES_SESSION_MIRROR_APPLY", raising=False)
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_SHADOW", raising=False)

    full_091 = {
        "has_session_bindings": True,
        "has_agent_label": True,
        "has_identity_anchors": True,
        "has_runtime_state": True,
    }

    # 1. Upgraded no-Redis install (redis_configured=False) with unseeded
    #    core.runtime_state -> stays healthy, NO false pg_primary_unreconciled warning!
    unreconciled_db = _DB(full_091, None)
    with patch("src.cache.is_redis_enabled", return_value=False), \
         patch("src.db.get_db", return_value=unreconciled_db):
        no_redis_ok = await probe_identity_continuity_status()
    assert no_redis_ok["status"] == "healthy"
    assert no_redis_ok["redis_configured"] is False
    assert "reason" not in no_redis_ok
    assert "pg_primary_reconciled" not in no_redis_ok

    # 2. Reconciled DB with Redis configured -> healthy + pg_primary_reconciled=True!
    reconciled_db = _DB(full_091, {"session_primary_mode": "postgres_reconciled"})
    with patch("src.cache.is_redis_enabled", return_value=True), \
         patch("src.cache.get_redis", AsyncMock(return_value=_HealthyRedis())), \
         patch("src.db.get_db", return_value=reconciled_db):
        ok = await probe_identity_continuity_status()
    assert ok["status"] == "healthy"
    assert ok["redis_configured"] is True
    assert ok["pg_primary_reconciled"] is True
    assert "reason" not in ok

    # 3. Unreconciled DB with Redis configured -> warning + pg_primary_unreconciled!
    with patch("src.cache.is_redis_enabled", return_value=True), \
         patch("src.cache.get_redis", AsyncMock(return_value=_HealthyRedis())), \
         patch("src.db.get_db", return_value=unreconciled_db):
        warn = await probe_identity_continuity_status()
    assert warn["status"] == "warning"
    assert warn["redis_configured"] is True
    assert warn["pg_primary_reconciled"] is False
    assert warn["reason"] == "pg_primary_unreconciled"
    assert "migrate_redis_to_postgres.py" in warn["warning"]

    # 4. Missing-091 takes priority over unreconciled for `reason`!
    partial_091 = {
        "has_session_bindings": True,
        "has_agent_label": False,
        "has_identity_anchors": True,
        "has_runtime_state": True,
    }
    partial_db = _DB(partial_091, None)
    st = get_identity_continuity_status(
        redis_present=True, redis_operational=True, redis_configured=True,
    )
    with patch("src.db.get_db", return_value=partial_db):
        await apply_migration_091_probe(st)
    assert st["status"] == "warning"
    assert st["reason"] == "migration_091_missing"
    assert st["pg_primary_reconciled"] is False

    # 5. /health/deep (`get_health_check_data`):
    #    - Redis disabled + unseeded core.runtime_state -> healthy, no false warning!
    #    - Redis enabled + unseeded core.runtime_state -> warning + tailored first_action!
    from src.services.runtime_queries import get_health_check_data

    mock_server = MagicMock()
    mock_server.SERVER_VERSION = "test"
    mock_server.monitors = {}
    mock_server.agent_metadata = {}
    mock_server.get_telemetry = MagicMock(return_value={})
    mock_server.get_health_status = MagicMock(return_value={"status": "healthy"})

    fake_primary_db = _DB(full_091, None)
    fake_primary_db.init = AsyncMock(return_value=None)
    fake_primary_db.health_check = AsyncMock(return_value={"status": "healthy", "backend": "postgres"})

    mock_cal = MagicMock()
    mock_cal.get_pending_updates.return_value = 0

    with patch("src.services.runtime_queries.mcp_server", mock_server), \
         patch("src.calibration.calibration_checker", mock_cal), \
         patch("src.calibration_db.calibration_health_check_async", AsyncMock(return_value={"status": "healthy", "backend": "postgres"})), \
         patch("src.audit_db.audit_health_check_async", AsyncMock(return_value={"status": "healthy", "backend": "postgres"})), \
         patch("src.db.get_db", return_value=fake_primary_db), \
         patch("src.cache.is_redis_available", return_value=False), \
         patch("src.cache.is_redis_enabled", return_value=False), \
         patch("src.services.runtime_queries._probe_lease_plane_boundary", AsyncMock(return_value={"status": "not_configured"})):
        no_redis_health = await get_health_check_data({})
        assert no_redis_health["checks"]["identity_continuity"]["status"] == "healthy"
        assert "reason" not in no_redis_health["checks"]["identity_continuity"]

    session_cache = AsyncMock()
    session_cache.health_check = AsyncMock(return_value={"status": "healthy", "backend": "redis"})
    dist_lock = AsyncMock()
    dist_lock.health_check = AsyncMock(return_value={"status": "healthy", "backend": "redis"})

    with patch("src.services.runtime_queries.mcp_server", mock_server), \
         patch("src.calibration.calibration_checker", mock_cal), \
         patch("src.calibration_db.calibration_health_check_async", AsyncMock(return_value={"status": "healthy", "backend": "postgres"})), \
         patch("src.audit_db.audit_health_check_async", AsyncMock(return_value={"status": "healthy", "backend": "postgres"})), \
         patch("src.db.get_db", return_value=fake_primary_db), \
         patch("src.cache.is_redis_available", return_value=True), \
         patch("src.cache.is_redis_enabled", return_value=True), \
         patch("src.cache.get_session_cache", return_value=session_cache), \
         patch("src.cache.get_distributed_lock", return_value=dist_lock), \
         patch("src.cache.get_redis", AsyncMock(return_value=None)), \
         patch("src.services.runtime_queries._probe_lease_plane_boundary", AsyncMock(return_value={"status": "not_configured"})):
        for args in ({}, {"lite": False}):
            health = await get_health_check_data(args)
            ic_check = health["checks"]["identity_continuity"]
            assert ic_check["status"] == "warning"
            assert ic_check["pg_primary_reconciled"] is False
            assert ic_check["reason"] == "pg_primary_unreconciled"
            assert "migrate_redis_to_postgres.py" in health["operator_summary"]["first_action"]
