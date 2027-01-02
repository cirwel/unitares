"""The continuity health surface must accurately reflect which store owns
live session bindings under both the default PostgreSQL-primary posture and the
explicit UNITARES_SESSION_MIRROR_APPLY=0 rollback posture.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.services.identity_continuity import (  # noqa: E402
    format_identity_continuity_startup_message,
    get_identity_continuity_status,
)


def test_postgres_primary_default_reports_postgres_truth_without_redis(monkeypatch):
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_APPLY", raising=False)
    status = get_identity_continuity_status(redis_present=False)
    assert status["mode"] == "postgres"
    assert status["status"] == "healthy"
    assert status["identity_source_of_truth"] == "postgres"
    assert status["session_binding_source_of_truth"] == "postgres"
    assert "core.session_bindings" in status["session_binding_backend"]
    assert status["degraded_capabilities"] == []
    assert "degraded-local" not in status["note"].lower()
    assert "lost on restart" not in status["note"].lower()


def test_postgres_primary_default_notes_optional_redis_when_present(monkeypatch):
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_APPLY", raising=False)
    status = get_identity_continuity_status(redis_present=True, redis_operational=True)
    assert status["mode"] == "postgres"
    assert status["session_binding_source_of_truth"] == "postgres"
    assert "optional redis cache" in status["session_binding_backend"]
    assert status["degraded_capabilities"] == []


def test_rollback_redis_mode_does_not_claim_postgres_owns_session_bindings(monkeypatch):
    monkeypatch.setenv("UNITARES_SESSION_MIRROR_APPLY", "0")
    status = get_identity_continuity_status(redis_present=True, redis_operational=True)
    assert status["mode"] == "redis"
    assert status["session_binding_source_of_truth"] == "redis"
    assert status["identity_source_of_truth"] == "postgres"
    assert status["source_of_truth"] != "postgres"
    assert "redis" in status["source_of_truth"].lower()


def test_rollback_redis_mode_note_states_the_loss_consequence(monkeypatch):
    monkeypatch.setenv("UNITARES_SESSION_MIRROR_APPLY", "0")
    note = get_identity_continuity_status(redis_present=True, redis_operational=True)["note"]
    lowered = note.lower()
    assert "authoritative" in lowered
    assert "only in redis" in lowered
    assert "postgresql as the durable source of truth" not in lowered


def test_rollback_degraded_local_names_the_volatile_binding_store(monkeypatch):
    monkeypatch.setenv("UNITARES_SESSION_MIRROR_APPLY", "0")
    status = get_identity_continuity_status(redis_present=False)
    assert status["mode"] == "degraded-local"
    assert status["session_binding_source_of_truth"] == "in-memory"
    assert status["identity_source_of_truth"] == "postgres"


def test_startup_message_separates_identity_from_binding(monkeypatch):
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_APPLY", raising=False)
    msg = format_identity_continuity_startup_message(
        get_identity_continuity_status(redis_present=False)
    )
    assert "identities durable in PostgreSQL" in msg
    assert "live session bindings authoritative in postgres" in msg

    monkeypatch.setenv("UNITARES_SESSION_MIRROR_APPLY", "0")
    rollback_msg = format_identity_continuity_startup_message(
        get_identity_continuity_status(redis_present=True, redis_operational=True)
    )
    assert "identities durable in PostgreSQL" in rollback_msg
    assert "redis" in rollback_msg.lower()


def test_lite_forwarded_keys_still_present(monkeypatch):
    """admin/handlers.py and runtime_queries.py copy this fixed key set into the
    lite payload; dropping one would silently empty a field the dashboard reads."""
    monkeypatch.delenv("UNITARES_SESSION_MIRROR_APPLY", raising=False)
    status = get_identity_continuity_status(redis_present=False)
    for key in ("mode", "redis_present", "source_of_truth", "session_binding_backend"):
        assert key in status, f"lite-forwarded key {key} disappeared"
