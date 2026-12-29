"""Unit tests for the Redis-retirement Phase 1A shadow dual-write.

When UNITARES_SESSION_MIRROR_SHADOW is off (default), the mirror helpers must be
no-ops. When on, they must dual-write to the PG mirror (best-effort: a DB failure
is swallowed and never propagates to the live identity path).

See docs/proposals/archive/redis-retirement-phase-1-plan.md.
"""

import sys
from pathlib import Path
from unittest.mock import patch, AsyncMock

import pytest

project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

from src.mcp_handlers.identity import persistence, session as session_mod

_SK = "agent-abc123def456"
_AU = "11111111-1111-4111-8111-111111111111"


# ---------------------------------------------------------------------------
# config flags default ON (PG-primary sessions); opt-out via 0/false/off/no
# ---------------------------------------------------------------------------

def test_flags_default_on_with_explicit_opt_out(monkeypatch):
    from config import governance_config as gc
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_SHADOW", raising=False)
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_APPLY", raising=False)
    assert gc.session_mirror_shadow_enabled() is True
    assert gc.session_mirror_apply_enabled() is True
    for falsy in ("0", "false", "off", "no", "FALSE"):
        monkeypatch.setenv("UNITARES_SESSION_MIRROR_SHADOW", falsy)
        monkeypatch.setenv("UNITARES_SESSION_MIRROR_APPLY", falsy)
        assert gc.session_mirror_shadow_enabled() is False
        assert gc.session_mirror_apply_enabled() is False
    monkeypatch.setenv("UNITARES_SESSION_MIRROR_SHADOW", "1")
    monkeypatch.setenv("UNITARES_SESSION_MIRROR_APPLY", "1")
    assert gc.session_mirror_shadow_enabled() is True
    assert gc.session_mirror_apply_enabled() is True


# ---------------------------------------------------------------------------
# session-binding mirror
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_binding_mirror_noop_when_flag_off():
    db = AsyncMock()
    with patch("config.governance_config.session_mirror_shadow_enabled", return_value=False), \
         patch("src.mcp_handlers.identity.persistence.get_db", return_value=db):
        await persistence._shadow_mirror_session_binding(_SK, _AU, bind_ip_ua="1.2.3.4:ab")
    db.upsert_session_binding.assert_not_called()


@pytest.mark.asyncio
async def test_binding_mirror_writes_when_flag_on():
    db = AsyncMock()
    db.upsert_session_binding = AsyncMock(return_value="inserted")
    with patch("config.governance_config.session_mirror_shadow_enabled", return_value=True), \
         patch("src.mcp_handlers.identity.persistence.get_db", return_value=db):
        await persistence._shadow_mirror_session_binding(
            _SK, _AU, display_agent_id="Claude_Code", spawn_reason="new_session",
            bind_ip_ua="1.2.3.4:ab", trajectory_required=True, mint_guard=True,
        )
    db.upsert_session_binding.assert_awaited_once()
    args, kwargs = db.upsert_session_binding.call_args
    assert args[0] == _SK and args[1] == _AU
    assert kwargs["public_agent_id"] == "Claude_Code"
    assert kwargs["bind_ip_ua"] == "1.2.3.4:ab"
    assert kwargs["trajectory_required"] is True
    assert kwargs["mint_guard"] is True


@pytest.mark.asyncio
async def test_binding_mirror_swallows_db_failure():
    db = AsyncMock()
    db.upsert_session_binding = AsyncMock(side_effect=Exception("pg down"))
    with patch("config.governance_config.session_mirror_shadow_enabled", return_value=True), \
         patch("src.mcp_handlers.identity.persistence.get_db", return_value=db):
        # must not raise
        await persistence._shadow_mirror_session_binding(_SK, _AU)


@pytest.mark.asyncio
async def test_binding_mirror_logs_on_blocked(caplog):
    db = AsyncMock()
    db.upsert_session_binding = AsyncMock(return_value="blocked")
    with patch("config.governance_config.session_mirror_shadow_enabled", return_value=True), \
         patch("src.mcp_handlers.identity.persistence.get_db", return_value=db), \
         caplog.at_level("WARNING"):
        await persistence._shadow_mirror_session_binding(_SK, _AU)
    assert any("S21A_PG_BINDING_BLOCKED" in r.message for r in caplog.records)


# ---------------------------------------------------------------------------
# onboard-pin PG write path (set_onboard_pin -> _set_onboard_pins_pg)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_pin_write_noop_when_shadow_flag_off(monkeypatch):
    monkeypatch.setenv("REDIS_ENABLED", "0")
    monkeypatch.setenv("UNITARES_SESSION_MIRROR_SHADOW", "0")
    db = AsyncMock()
    db.set_onboard_pins_pg = AsyncMock(return_value=(True, set()))
    with patch("src.db.get_db", return_value=db):
        ok = await session_mod.set_onboard_pin("ua:aa", _AU, "agent-csid")
    assert ok is False
    db.set_onboard_pins_pg.assert_not_called()
    db.set_onboard_pin_pg.assert_not_called()


@pytest.mark.asyncio
async def test_pin_write_uses_atomic_pg_batch_with_ordered_dedup_candidates(monkeypatch):
    monkeypatch.setenv("REDIS_ENABLED", "0")
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_SHADOW", raising=False)
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_APPLY", raising=False)
    db = AsyncMock()
    db.set_onboard_pins_pg = AsyncMock(return_value=(True, set()))
    with patch("src.db.get_db", return_value=db):
        ok = await session_mod.set_onboard_pin(
            "ua:aa",
            _AU,
            "agent-csid",
            client_hint="claude",
            extra_candidates=["ua:aa|claude", "ua:aa|extra", "unrelated:ignored"],
            if_absent=True,
        )
    assert ok is True
    db.set_onboard_pins_pg.assert_awaited_once()
    args, kwargs = db.set_onboard_pins_pg.call_args
    assert args[0] == ["ua:aa|claude", "ua:aa|extra"]
    assert args[1] == _AU
    assert args[2] == "agent-csid"
    assert kwargs["if_absent"] is True


@pytest.mark.asyncio
async def test_pin_write_error_resilience(monkeypatch):
    # 1. PG-primary (APPLY=1, Redis off): DB error is caught cleanly (never propagates).
    monkeypatch.setenv("REDIS_ENABLED", "0")
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_SHADOW", raising=False)
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_APPLY", raising=False)
    db = AsyncMock()
    db.set_onboard_pins_pg = AsyncMock(side_effect=RuntimeError("pg down"))
    with patch("src.db.get_db", return_value=db):
        assert await session_mod.set_onboard_pin("ua:aa", _AU, "agent-csid") is False

    # 2. Rollback mode (APPLY=0, SHADOW=1, Redis on): PG error swallowed and Redis still writes.
    fakeredis = pytest.importorskip("fakeredis.aioredis")
    fake_redis = fakeredis.FakeRedis(decode_responses=True)
    monkeypatch.setenv("REDIS_ENABLED", "1")
    monkeypatch.setenv("UNITARES_SESSION_MIRROR_APPLY", "0")
    monkeypatch.setenv("UNITARES_SESSION_MIRROR_SHADOW", "1")
    with patch("src.db.get_db", return_value=db), \
         patch("src.cache.redis_client.get_redis", AsyncMock(return_value=fake_redis)):
        assert await session_mod.set_onboard_pin("ua:aa", _AU, "agent-csid") is True
    raw = await fake_redis.get("recent_onboard:ua:aa")
    assert raw is not None and _AU in raw
    await fake_redis.aclose()
