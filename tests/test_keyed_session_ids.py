"""Keyed stable session ids (identity/stable_session.py).

The stable client_session_id was ``agent-{uuid[:12]}``: anyone who knew an
agent's UUID could compute it and act as the agent. It is now
``agent-{uuid[:12]}-{tag}``, keyed with the server's continuity key, so knowing
the UUID is not enough. These tests pin the format, that a UUID alone cannot
produce an accepted id, how the resolver treats keyed, forged and legacy ids,
and the migration paths (old tokens, runtime observations).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.mcp_handlers.identity import stable_session as ss
from src.mcp_handlers.identity.shared import make_client_session_id

VICTIM = "5e728ecb-1234-4abc-8def-0123456789ab"
OTHER = "11111111-2222-4333-8444-555555555555"


@pytest.fixture
def keyed(tmp_path, monkeypatch):
    """A server with a continuity key, so it issues keyed ids."""
    monkeypatch.setenv("UNITARES_CONTINUITY_TOKEN_SECRET", "keyed-session-test-secret")
    ss.forget_verified()
    yield
    ss.forget_verified()


def _candidates(*rows):
    return patch.object(ss, "_candidates", AsyncMock(return_value=list(rows)))


# --- format -----------------------------------------------------------------

def test_without_a_key_the_legacy_form_is_issued(monkeypatch):
    monkeypatch.delenv("UNITARES_CONTINUITY_TOKEN_SECRET", raising=False)
    assert make_client_session_id(VICTIM) == f"agent-{VICTIM[:12]}"


def test_the_keyed_form(keyed):
    csid = make_client_session_id(VICTIM)

    assert ss.classify(csid) == "keyed" and len(csid) == 39
    assert csid.startswith(f"agent-{VICTIM[:12]}-") and csid[6:18] == VICTIM[:12]
    assert csid == make_client_session_id(VICTIM)          # deterministic per agent
    assert csid != make_client_session_id(OTHER)
    assert set(csid[19:]) <= set("abcdefghijklmnopqrstuvwxyz234567")


def test_rotating_the_key_changes_every_id(keyed, monkeypatch):
    before = make_client_session_id(VICTIM)
    monkeypatch.setenv("UNITARES_CONTINUITY_TOKEN_SECRET", "rotated")
    assert make_client_session_id(VICTIM) != before


# --- the advisory: a UUID alone yields no accepted id ------------------------

def test_knowing_the_uuid_does_not_produce_an_accepted_id(keyed):
    real = make_client_session_id(VICTIM)
    guesses = [
        f"agent-{VICTIM[:12]}",                                             # legacy
        f"agent-{VICTIM[:12]}-" + base64.b32encode(                         # unkeyed HMAC
            hashlib.sha256(b"unitares.csid.v2|" + VICTIM.encode()).digest()).decode().lower()[:20],
        f"agent-{VICTIM[:12]}-" + base64.b32encode(                         # wrong key
            hmac.new(b"guess", b"unitares.csid.v2|" + VICTIM.encode(), hashlib.sha256).digest()
        ).decode().lower()[:20],
        real[:-1] + ("a" if real[-1] != "a" else "b"),                      # one char off
    ]
    for guess in guesses:
        assert not ss.verifies_for(guess, VICTIM), guess
    assert ss.verifies_for(real, VICTIM)
    assert not ss.verifies_for(real, OTHER)


# --- resolution ---------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_keyed_id_resolves_with_no_stored_binding_and_writes_nothing(keyed):
    from src.mcp_handlers.identity import resolution

    csid = make_client_session_id(VICTIM)
    cache = AsyncMock()
    with _candidates({"agent_id": VICTIM, "status": "active", "disabled_at": None}), \
         patch.object(resolution, "_get_redis", side_effect=AssertionError("no PATH 1")), \
         patch.object(resolution, "_get_agent_status", AsyncMock(return_value="active")), \
         patch.object(resolution, "_get_agent_label", AsyncMock(return_value="victim")), \
         patch.object(resolution, "_get_agent_id_from_metadata", AsyncMock(return_value=VICTIM)), \
         patch.object(resolution, "_substrate_http_reject", AsyncMock(return_value=None)), \
         patch.object(resolution, "_cache_session", cache):
        result = await resolution.resolve_session_identity(csid, resume=True)

    assert result["agent_uuid"] == VICTIM and result["source"] == "keyed_session"
    assert not result.get("created")
    cache.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("rows, csid_for, reason", [
    ([{"agent_id": VICTIM, "status": "active", "disabled_at": None}], OTHER, "tag_mismatch"),
    ([], VICTIM, "no_such_agent"),
    ([{"agent_id": VICTIM, "status": "active", "disabled_at": None},
      {"agent_id": VICTIM[:12] + "x", "status": "active", "disabled_at": None}],
     VICTIM, "ambiguous_prefix"),
])
@pytest.mark.parametrize("resume", [True, False])
async def test_a_bad_keyed_id_is_a_terminal_refusal(keyed, rows, csid_for, reason, resume):
    """Forged, unknown, ambiguous or deleted: refused before PATH 1/2, never a
    fall through to another lookup or, without resume, to a fresh mint."""
    from src.mcp_handlers.identity import resolution

    csid = make_client_session_id(csid_for)
    if csid_for == OTHER:  # same prefix as VICTIM, tag made for another agent
        csid = f"agent-{VICTIM[:12]}-{csid.rsplit('-', 1)[1]}"
    with _candidates(*rows), \
         patch.object(resolution, "_get_redis", side_effect=AssertionError("no PATH 1")):
        result = await resolution.resolve_session_identity(csid, resume=resume)

    assert result["resume_failed"] is True
    assert result["error"] == "stable_session_id_rejected" and result["reason"] == reason


@pytest.mark.asyncio
@pytest.mark.parametrize("mode, refused", [("refuse", True), ("log", False), ("accept", False)])
async def test_the_legacy_policy(keyed, monkeypatch, caplog, mode, refused):
    from src.mcp_handlers.identity import resolution

    monkeypatch.setenv("UNITARES_LEGACY_SESSION_IDS", mode)
    with patch.object(resolution, "_get_redis", return_value=None), \
         patch.object(resolution, "get_db", side_effect=RuntimeError("stop after the policy")):
        try:
            result = await resolution.resolve_session_identity(f"agent-{VICTIM[:12]}", resume=True)
        except RuntimeError:
            result = None

    if refused:
        assert result["error"] == "stable_session_id_rejected" and result["reason"] == "legacy_session_id"
    else:
        assert not (result or {}).get("error") == "stable_session_id_rejected"
    assert ("[LEGACY_SESSION_ID]" in caplog.text) is (mode != "accept")


def test_without_a_key_legacy_ids_are_never_refused(monkeypatch):
    monkeypatch.delenv("UNITARES_CONTINUITY_TOKEN_SECRET", raising=False)
    monkeypatch.setenv("UNITARES_LEGACY_SESSION_IDS", "refuse")
    assert ss.legacy_refused(f"agent-{VICTIM[:12]}") is False


def test_the_product_default_refuses(monkeypatch):
    monkeypatch.delenv("UNITARES_LEGACY_SESSION_IDS", raising=False)
    assert ss.legacy_mode() == "refuse"


# --- migration ----------------------------------------------------------------

@pytest.mark.asyncio
async def test_an_old_token_converts_to_the_keyed_id(keyed):
    """A token issued before keyed ids embeds agent-{uuid12}. It is verified
    and names its agent, so derivation presents that agent's keyed id."""
    from src.mcp_handlers.identity.session import create_continuity_token, derive_session_key

    token = create_continuity_token(VICTIM, f"agent-{VICTIM[:12]}")
    key = await derive_session_key(None, {"continuity_token": token})

    assert key == make_client_session_id(VICTIM) and ss.classify(key) == "keyed"


def test_the_sync_cache_rejects_a_keyed_id_bound_to_another_agent(keyed):
    from src.mcp_handlers.identity.shared import _get_identity_record_sync, _session_identities

    csid = make_client_session_id(VICTIM)
    _session_identities[csid] = {"bound_agent_id": OTHER, "bind_count": 1}
    try:
        with patch("src.mcp_handlers.context.get_context_session_key", return_value=None):
            assert _get_identity_record_sync(session_id=csid)["bound_agent_id"] is None
        _session_identities[csid] = {"bound_agent_id": VICTIM, "bind_count": 1}
        with patch("src.mcp_handlers.context.get_context_session_key", return_value=None):
            assert _get_identity_record_sync(session_id=csid)["bound_agent_id"] == VICTIM
    finally:
        _session_identities.pop(csid, None)


def test_a_keyed_id_counts_as_a_session_the_caller_holds(keyed):
    from src.mcp_handlers.context import set_credential_proof_uuid, set_session_proof_origin, set_session_resolution_source
    from src.mcp_handlers.identity.credential_issuance import credentials_issuable, note_session_proof

    set_credential_proof_uuid(None)
    set_session_resolution_source("explicit_client_session_id")
    set_session_proof_origin("caller_asserted")
    note_session_proof(VICTIM, make_client_session_id(VICTIM))
    try:
        assert credentials_issuable(VICTIM)[0] is True
    finally:
        set_credential_proof_uuid(None)
        set_session_proof_origin(None)
        set_session_resolution_source(None)


@pytest.mark.asyncio
async def test_runtime_observations_accept_a_keyed_id_without_a_session_row(keyed):
    from src import runtime_observations as ro

    db = MagicMock()
    db.get_session = AsyncMock(return_value=None)
    csid = make_client_session_id(VICTIM)
    with _candidates({"agent_id": VICTIM, "status": "active", "disabled_at": None}), \
         patch("src.db.get_db", return_value=db), \
         patch.object(ro, "_normalize", return_value=(VICTIM, csid, "e1", None, {"observation_kind": "test"})), \
         patch("src.audit_db.append_audit_event_async", AsyncMock(side_effect=RuntimeError("past the gate"))):
        with pytest.raises(RuntimeError, match="past the gate"):
            await ro.record_runtime_observation({"any": "payload"})

    with _candidates({"agent_id": VICTIM, "status": "active", "disabled_at": None}), \
         patch("src.db.get_db", return_value=db), \
         patch.object(ro, "_normalize", return_value=(OTHER, csid, "e1", None, {})):
        with pytest.raises(ro.RuntimeObservationError) as exc:
            await ro.record_runtime_observation({"any": "payload"})
    assert exc.value.code == "identity_session_mismatch"  # refused, never looked up as a row
    db.get_session.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_archived_agents_keyed_id_resolves_as_archived(keyed):
    """Archiving sets disabled_at but is reversible: onboard(resume=true)
    reactivates the same identity, so the keyed id must still reach it."""
    from src.mcp_handlers.identity import resolution

    csid = make_client_session_id(VICTIM)
    with _candidates({"agent_id": VICTIM, "status": "archived", "disabled_at": "2026-10-01"}), \
         patch.object(resolution, "_get_redis", side_effect=AssertionError("no PATH 1")), \
         patch.object(resolution, "_get_agent_status", AsyncMock(return_value="archived")), \
         patch.object(resolution, "_get_agent_label", AsyncMock(return_value="victim")), \
         patch.object(resolution, "_get_agent_id_from_metadata", AsyncMock(return_value=VICTIM)), \
         patch.object(resolution, "_substrate_http_reject", AsyncMock(return_value=None)):
        result = await resolution.resolve_session_identity(csid, resume=True)

    assert result["agent_uuid"] == VICTIM and result.get("archived") is True


def test_audit_rows_store_a_keyed_id_as_a_digest(keyed):
    csid = make_client_session_id(VICTIM)
    ref = ss.audit_reference(csid)

    assert ref.startswith("csid:") and csid not in ref and ref == ss.audit_reference(csid)
    assert ss.audit_reference(f"agent-{VICTIM[:12]}") == f"agent-{VICTIM[:12]}"
    assert ss.audit_reference("16f5506c-dialectic") == "16f5506c-dialectic"
    assert ss.audit_reference(None) is None


@pytest.mark.asyncio
async def test_the_audit_writer_stores_the_digest(keyed):
    from datetime import datetime, timezone

    from src.db.base import AuditEvent
    from src.db.mixins.audit import AuditMixin

    conn = MagicMock()
    conn.execute = AsyncMock()
    acquire = MagicMock()
    acquire.__aenter__ = AsyncMock(return_value=conn)
    acquire.__aexit__ = AsyncMock(return_value=False)
    db = MagicMock(spec=AuditMixin)
    db.acquire = MagicMock(return_value=acquire)
    csid = make_client_session_id(VICTIM)

    await AuditMixin.append_audit_event(db, AuditEvent(
        ts=datetime.now(timezone.utc), event_id="", event_type="t", agent_id=VICTIM,
        session_id=csid, confidence=0.0, payload={}, raw_hash=None,
    ))

    args = conn.execute.await_args.args
    assert csid not in args and ss.audit_reference(csid) in args


@pytest.mark.asyncio
async def test_a_keyed_observation_passes_despite_an_expired_row(keyed):
    from src import runtime_observations as ro

    expired = MagicMock(agent_id=VICTIM)
    db = MagicMock()
    db.get_session = AsyncMock(return_value=expired)
    csid = make_client_session_id(VICTIM)
    with _candidates({"agent_id": VICTIM, "status": "active", "disabled_at": None}), \
         patch("src.db.get_db", return_value=db), \
         patch.object(ro, "_session_is_live", return_value=False), \
         patch.object(ro, "_normalize", return_value=(VICTIM, csid, "e1", None, {"observation_kind": "t"})), \
         patch("src.audit_db.append_audit_event_async", AsyncMock(side_effect=RuntimeError("past the gate"))):
        with pytest.raises(RuntimeError, match="past the gate"):
            await ro.record_runtime_observation({"any": "payload"})


@pytest.mark.asyncio
async def test_a_fresh_mint_does_not_bind_a_keyed_id_it_was_given(keyed):
    """force_new while presenting an existing keyed id: the new agent must not
    be recorded under the other agent's keyed id."""
    from src.mcp_handlers.identity import resolution

    old_csid = make_client_session_id(VICTIM)
    db = MagicMock()
    db.get_identity = AsyncMock(return_value=MagicMock(identity_id="i-new"))
    db.create_session = AsyncMock()
    db.upsert_agent = AsyncMock()
    db.upsert_identity = AsyncMock()
    cache = AsyncMock()
    with patch.object(resolution, "get_db", return_value=db), \
         patch.object(resolution, "_cache_session", cache):
        result = await resolution.resolve_session_identity(old_csid, persist=True, force_new=True)

    # The mint itself succeeded, for a different agent...
    assert result.get("created") is True
    new_uuid = result["agent_uuid"]
    assert new_uuid != VICTIM and db.upsert_identity.await_count == 1
    # ...and the keyed id it was given, which names VICTIM, was never bound to it.
    db.create_session.assert_not_awaited()
    cache.assert_not_awaited()


def test_the_verified_cache_stays_bounded(keyed, monkeypatch):
    import time as _time

    monkeypatch.setattr(ss, "_VERIFIED_MAX", 3)
    later = _time.monotonic() + 600
    for i in range(3):
        ss._verified[f"k{i}"] = (VICTIM, later)
    assert len(ss._verified) == 3
    # A fourth live entry with the cache full of live entries starts over.
    import asyncio
    with _candidates({"agent_id": VICTIM, "status": "active", "disabled_at": None}):
        asyncio.run(ss.resolve_keyed(make_client_session_id(VICTIM)))
    assert len(ss._verified) == 1


@pytest.mark.asyncio
async def test_runtime_observations_apply_the_legacy_policy(keyed, monkeypatch):
    from src import runtime_observations as ro

    monkeypatch.setenv("UNITARES_LEGACY_SESSION_IDS", "refuse")
    db = MagicMock()
    db.get_session = AsyncMock(return_value=MagicMock(agent_id=VICTIM))
    with patch("src.db.get_db", return_value=db), \
         patch.object(ro, "_normalize", return_value=(VICTIM, f"agent-{VICTIM[:12]}", "e1", None, {"observation_kind": "t"})):
        with pytest.raises(ro.RuntimeObservationError) as exc:
            await ro.record_runtime_observation({"any": "payload"})
    assert exc.value.code == "legacy_session_id"
    db.get_session.assert_not_awaited()


@pytest.mark.asyncio
async def test_rotating_the_key_revokes_a_cached_verification(keyed, monkeypatch):
    csid = make_client_session_id(VICTIM)
    with _candidates({"agent_id": VICTIM, "status": "active", "disabled_at": None}):
        assert (await ss.resolve_keyed(csid))[0] == VICTIM
        monkeypatch.setenv("UNITARES_CONTINUITY_TOKEN_SECRET", "rotated")
        uuid, refusal = await ss.resolve_keyed(csid)
    assert uuid is None and refusal["reason"] == "tag_mismatch"


@pytest.mark.asyncio
async def test_the_presence_lease_names_its_session_by_reference(keyed, monkeypatch):
    """Lease status shows audit_session to any caller, so the keyed id is not sent."""
    from tests.test_agent_presence_lease import _FakeClient, _patch_models
    from src.mcp_handlers.identity import agent_presence_lease as apl

    csid = make_client_session_id(VICTIM)
    client = _FakeClient()
    _patch_models(monkeypatch, client)
    try:
        await apl.heartbeat_agent_presence(VICTIM, csid)
        assert client.acquired[0].audit_session == ss.audit_reference(csid)

        # After a restart the holder comes back from the lease row, in reference
        # form, and must still count as the releasing session's own.
        apl._lease_ids.clear()
        apl._lease_sessions.clear()
        monkeypatch.setattr(
            apl, "_lookup_live_lease",
            AsyncMock(return_value=("lease-123", ss.audit_reference(csid))),
        )
        result = await apl.release_agent_presence(VICTIM, (csid,))
        assert result == {"released": True, "reason": "released"}
    finally:
        for cache in (apl._lease_ids, apl._released_at, apl._released_sessions,
                      apl._locks, apl._lease_sessions, apl._touched):
            cache.clear()


@pytest.mark.asyncio
async def test_tool_usage_rows_store_the_digest(keyed):
    """Usage and outcome rows are read back by other callers' queries."""
    from src.db.mixins.tool_usage import ToolUsageMixin

    conn = MagicMock()
    conn.execute = AsyncMock()
    acquire = MagicMock()
    acquire.__aenter__ = AsyncMock(return_value=conn)
    acquire.__aexit__ = AsyncMock(return_value=False)
    db = MagicMock(spec=ToolUsageMixin)
    db.acquire = MagicMock(return_value=acquire)
    csid = make_client_session_id(VICTIM)

    await ToolUsageMixin.append_tool_usage(db, VICTIM, csid, "t", 1, True)

    args = conn.execute.await_args.args
    assert csid not in args and ss.audit_reference(csid) in args


def _keyed_resume_patches(resolution, bind_fp, current_fp, mode="strict"):
    from types import SimpleNamespace

    db = MagicMock()
    db.get_session_binding = AsyncMock(return_value=(
        {"agent_uuid": VICTIM, "bind_ip_ua": bind_fp} if bind_fp else None
    ))
    db.get_session = AsyncMock(return_value=None)
    return [
        _candidates({"agent_id": VICTIM, "status": "active", "disabled_at": None}),
        patch.object(resolution, "_get_redis", return_value=None),
        patch.object(resolution, "get_db", return_value=db),
        patch.object(resolution, "_get_agent_status", AsyncMock(return_value="active")),
        patch.object(resolution, "_get_agent_label", AsyncMock(return_value="victim")),
        patch.object(resolution, "_get_agent_id_from_metadata", AsyncMock(return_value=VICTIM)),
        patch.object(resolution, "_substrate_http_reject", AsyncMock(return_value=None)),
        patch("config.governance_config.session_fingerprint_check_mode", return_value=mode),
        patch("src.mcp_handlers.context.get_session_signals",
              return_value=SimpleNamespace(ip_ua_fingerprint=current_fp, peer_pid=None)),
        # Not substrate-anchored: the HTTP-reject gates look it up and pass.
        patch("src.substrate.verification.fetch_substrate_claim", AsyncMock(return_value=None)),
        patch("src.mcp_handlers.identity.handlers._broadcaster", return_value=None),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("current_fp, resumed", [("fp-a", True), ("fp-b", False)])
async def test_a_keyed_resume_meets_the_strict_fingerprint_guard(keyed, current_fp, resumed):
    """A copied keyed id presented from another fingerprint is refused under
    strict mode, as PATH 1 refuses any other session key."""
    from contextlib import ExitStack

    from src.mcp_handlers.identity import resolution

    csid = make_client_session_id(VICTIM)
    with ExitStack() as stack:
        for p in _keyed_resume_patches(resolution, "fp-a", current_fp):
            stack.enter_context(p)
        result = await resolution.resolve_session_identity(csid, resume=True)

    if resumed:
        assert result["agent_uuid"] == VICTIM and not result.get("resume_failed")
    else:
        assert result.get("error") == "resume_rejected_hijack_guard"
        assert result.get("reason") == "fingerprint_mismatch"
        assert result.get("agent_uuid") != VICTIM


@pytest.mark.asyncio
async def test_a_keyed_resume_without_a_recorded_fingerprint_proceeds(keyed):
    """The global check never penalizes a missing fingerprint, and a keyed id
    needs no stored binding at all."""
    from contextlib import ExitStack

    from src.mcp_handlers.identity import resolution

    csid = make_client_session_id(VICTIM)
    with ExitStack() as stack:
        for p in _keyed_resume_patches(resolution, None, "fp-b"):
            stack.enter_context(p)
        result = await resolution.resolve_session_identity(csid, resume=True)

    assert result["agent_uuid"] == VICTIM and not result.get("resume_failed")


@pytest.mark.asyncio
async def test_a_keyed_resume_suppresses_loopback_ua_shift_alert_in_log_mode_only(keyed):
    """A keyed id shared between a local MCP client (e.g. codex-mcp-client) and
    its governance plugin hook helper (Python-urllib) on loopback suppresses
    identity_hijack_suspected in log mode, while strict mode still enforces the
    full fingerprint match."""
    from contextlib import ExitStack
    from types import SimpleNamespace

    from src.mcp_handlers.identity import resolution, shared

    csid = make_client_session_id(VICTIM)
    bcast = MagicMock()
    bcast.broadcast_event = AsyncMock()
    refresh = MagicMock()
    with ExitStack() as stack:
        for p in _keyed_resume_patches(
            resolution, "127.0.0.1:f6f44a", "127.0.0.1:020f1c", mode="log",
        ):
            stack.enter_context(p)
        stack.enter_context(
            patch("src.mcp_handlers.identity.handlers._broadcaster", return_value=bcast),
        )
        stack.enter_context(
            patch("src.mcp_handlers.identity.persistence.schedule_attested_bind_fingerprint_refresh", refresh),
        )
        result = await resolution.resolve_session_identity(csid, resume=True)
        shared._bind_fingerprints[csid] = "127.0.0.1:f6f44a"
        try:
            with patch.object(
                shared, "session_fingerprint_check_mode", return_value="log",
            ), patch.object(
                shared,
                "get_session_signals",
                return_value=SimpleNamespace(ip_ua_fingerprint="127.0.0.1:020f1c"),
            ):
                assert shared._check_path1_fingerprint_sync(csid, VICTIM) is True
            with patch.object(
                shared, "session_fingerprint_check_mode", return_value="strict",
            ), patch.object(
                shared,
                "get_session_signals",
                return_value=SimpleNamespace(ip_ua_fingerprint="127.0.0.1:020f1c"),
            ):
                assert shared._check_path1_fingerprint_sync(csid, VICTIM) is False
        finally:
            shared._bind_fingerprints.pop(csid, None)

    assert result["agent_uuid"] == VICTIM and not result.get("resume_failed")
    bcast.broadcast_event.assert_not_awaited()
    refresh.assert_not_called()

    ss.forget_verified()
    with ExitStack() as stack:
        for p in _keyed_resume_patches(
            resolution, "127.0.0.1:f6f44a", "127.0.0.1:020f1c", mode="strict",
        ):
            stack.enter_context(p)
        strict_result = await resolution.resolve_session_identity(csid, resume=True)
    assert strict_result.get("error") == "resume_rejected_hijack_guard"
    assert strict_result.get("reason") == "fingerprint_mismatch"


@pytest.mark.asyncio
async def test_a_keyed_resume_refreshes_bind_fp_once_on_log_mode_ip_shift(keyed):
    """When a verified keyed session moves to a new IP (e.g. loopback -> Tailscale)
    in log mode, it emits identity_hijack_suspected once and refreshes the stored
    bind fingerprint so subsequent heartbeats do not repeat the alert."""
    from contextlib import ExitStack

    from src.mcp_handlers.identity import resolution

    csid = make_client_session_id(VICTIM)
    bcast = MagicMock()
    bcast.broadcast_event = AsyncMock()
    refresh = MagicMock()
    with ExitStack() as stack:
        for p in _keyed_resume_patches(
            resolution, "127.0.0.1:000000", "97.171.0.192:000000", mode="log",
        ):
            stack.enter_context(p)
        stack.enter_context(
            patch("src.mcp_handlers.identity.handlers._broadcaster", return_value=bcast),
        )
        stack.enter_context(
            patch("src.mcp_handlers.identity.persistence.schedule_attested_bind_fingerprint_refresh", refresh),
        )
        result = await resolution.resolve_session_identity(csid, resume=True)

    assert result["agent_uuid"] == VICTIM and not result.get("resume_failed")
    bcast.broadcast_event.assert_awaited_once()
    refresh.assert_called_once_with(csid, VICTIM)


@pytest.mark.asyncio
async def test_a_keyed_resume_does_not_refresh_bind_fp_when_ua_hash_differs_across_ip_shift(keyed):
    """When both the IP and User-Agent hash change on a keyed session in log
    mode, identity_hijack_suspected is emitted and the stored bind fingerprint
    is NOT overwritten by the foreign client."""
    from contextlib import ExitStack

    from src.mcp_handlers.identity import resolution

    csid = make_client_session_id(VICTIM)
    bcast = MagicMock()
    bcast.broadcast_event = AsyncMock()
    refresh = MagicMock()
    with ExitStack() as stack:
        for p in _keyed_resume_patches(
            resolution, "127.0.0.1:f6f44a", "97.171.0.192:020f1c", mode="log",
        ):
            stack.enter_context(p)
        stack.enter_context(
            patch("src.mcp_handlers.identity.handlers._broadcaster", return_value=bcast),
        )
        stack.enter_context(
            patch("src.mcp_handlers.identity.persistence.schedule_attested_bind_fingerprint_refresh", refresh),
        )
        result = await resolution.resolve_session_identity(csid, resume=True)

    assert result["agent_uuid"] == VICTIM and not result.get("resume_failed")
    bcast.broadcast_event.assert_awaited_once()
    refresh.assert_not_called()


@pytest.mark.asyncio
async def test_a_keyed_resume_does_not_refresh_bind_fp_when_check_is_off(keyed):
    """When UNITARES_SESSION_FINGERPRINT_CHECK=off, neither an alert nor a
    stored-fingerprint refresh runs on a keyed resume from a different IP."""
    from contextlib import ExitStack

    from src.mcp_handlers.identity import resolution

    csid = make_client_session_id(VICTIM)
    bcast = MagicMock()
    bcast.broadcast_event = AsyncMock()
    refresh = MagicMock()
    with ExitStack() as stack:
        for p in _keyed_resume_patches(
            resolution, "127.0.0.1:000000", "97.171.0.192:000000", mode="off",
        ):
            stack.enter_context(p)
        stack.enter_context(
            patch("src.mcp_handlers.identity.handlers._broadcaster", return_value=bcast),
        )
        stack.enter_context(
            patch("src.mcp_handlers.identity.persistence.schedule_attested_bind_fingerprint_refresh", refresh),
        )
        result = await resolution.resolve_session_identity(csid, resume=True)

    assert result["agent_uuid"] == VICTIM and not result.get("resume_failed")
    bcast.broadcast_event.assert_not_awaited()
    refresh.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("status, reason", [("deleted", "agent_deleted"), (None, "no_such_agent")])
async def test_a_cached_keyed_id_is_refused_once_its_agent_is_deleted(keyed, status, reason):
    """The 60 s verification cache must not outlive a deletion, which another
    server process may have made: a hit re-reads the status by primary key."""
    csid = make_client_session_id(VICTIM)
    with _candidates({"agent_id": VICTIM, "status": "active", "disabled_at": None}), \
         patch.object(ss, "_status", AsyncMock(return_value="active")):
        assert await ss.resolve_keyed(csid) == (VICTIM, None)
    assert csid in ss._verified

    with patch.object(ss, "_candidates", AsyncMock(side_effect=AssertionError("cache hit"))), \
         patch.object(ss, "_status", AsyncMock(return_value=status)):
        uuid, refused = await ss.resolve_keyed(csid)

    assert uuid is None and refused["reason"] == reason
    assert csid not in ss._verified


@pytest.mark.asyncio
async def test_a_token_for_another_agent_wins_over_a_keyed_id(keyed):
    """A keyed id for VICTIM with a continuity token naming OTHER: the token is
    proof of a different owner, so VICTIM is not resumed from its PG session row,
    and OTHER's token rebind does not take VICTIM's keyed id as its binding."""
    from contextlib import ExitStack
    from types import SimpleNamespace

    from src.mcp_handlers.identity import resolution

    csid = make_client_session_id(VICTIM)
    cache = AsyncMock()
    with ExitStack() as stack:
        for p in _keyed_resume_patches(resolution, None, "fp-a"):
            stack.enter_context(p)
        db = resolution.get_db()
        db.init = AsyncMock()
        db.get_session = AsyncMock(return_value=SimpleNamespace(agent_id=VICTIM, identity_id=1))
        db.get_identity = AsyncMock(return_value=MagicMock(identity_id="i-other"))
        db.create_session = AsyncMock()
        stack.enter_context(patch.object(resolution, "_cache_session", cache))
        stack.enter_context(patch.object(
            resolution, "_agent_exists_in_postgres", AsyncMock(return_value=True),
        ))
        stack.enter_context(patch.object(
            resolution, "_get_agent_id_from_metadata", AsyncMock(return_value=OTHER),
        ))
        result = await resolution.resolve_session_identity(
            csid, resume=True, token_agent_uuid=OTHER,
        )

    assert result.get("agent_uuid") == OTHER and result.get("source") == "token_rebind"
    cache.assert_not_awaited()
    db.create_session.assert_not_awaited()


def test_the_audit_jsonl_stores_the_digest(keyed, tmp_path, monkeypatch):
    """The JSONL audit file is readable on the host; it gets the digest too."""
    from datetime import datetime, timezone

    from src import audit_log

    monkeypatch.setenv("UNITARES_AUDIT_WRITE_JSONL", "1")
    logger = audit_log.AuditLogger(log_file=tmp_path / "audit.jsonl")
    monkeypatch.setattr(logger, "_schedule_postgres_write", lambda entry: None)
    csid = make_client_session_id(VICTIM)

    logger._write_entry(audit_log.AuditEntry(
        timestamp=datetime.now(timezone.utc).isoformat(), agent_id=VICTIM,
        event_type="t", confidence=0.0, details={}, session_id=csid,
    ))

    written = (tmp_path / "audit.jsonl").read_text()
    assert csid not in written and ss.audit_reference(csid) in written


def _keyed_shortcut_patches(resolution):
    return [
        patch.object(resolution, "_get_agent_status", AsyncMock(return_value="active")),
        patch.object(resolution, "_get_agent_label", AsyncMock(return_value="victim")),
        patch.object(resolution, "_get_agent_id_from_metadata", AsyncMock(return_value=VICTIM)),
        patch.object(resolution, "_substrate_http_reject", AsyncMock(return_value=None)),
        patch.object(resolution, "_keyed_bind_fingerprint", AsyncMock(return_value=None)),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("bound, resumed", [(VICTIM, True), (OTHER, False), (None, False)])
async def test_a_keyed_id_degrades_to_its_verified_redis_binding(keyed, monkeypatch, bound, resumed):
    """With the identity store down, a keyed id resumes from a Redis binding
    only when its tag verifies for the bound agent; otherwise it is refused
    as retryable, never resumed as whoever the binding names."""
    from contextlib import ExitStack

    from src.mcp_handlers.identity import resolution

    monkeypatch.setenv("REDIS_ENABLED", "1")

    csid = make_client_session_id(VICTIM)
    with ExitStack() as stack:
        for p in _keyed_shortcut_patches(resolution):
            stack.enter_context(p)
        stack.enter_context(patch.object(ss, "resolve_keyed", AsyncMock(side_effect=ConnectionError("pg down"))))
        stack.enter_context(patch.object(
            resolution, "_keyed_redis_binding", AsyncMock(return_value=(bound, None)),
        ))
        result = await resolution.resolve_session_identity(csid, resume=True)

    if resumed:
        assert result["agent_uuid"] == VICTIM and result["source"] == "keyed_session"
    else:
        assert result.get("reason") == "lookup_unavailable" and result["resume_failed"] is True


@pytest.mark.asyncio
async def test_a_keyed_resume_slides_its_binding_ttl(keyed):
    from contextlib import ExitStack

    from src.mcp_handlers.identity import resolution

    csid = make_client_session_id(VICTIM)
    refresh = AsyncMock()
    with ExitStack() as stack:
        for p in _keyed_shortcut_patches(resolution):
            stack.enter_context(p)
        stack.enter_context(_candidates({"agent_id": VICTIM, "status": "active", "disabled_at": None}))
        stack.enter_context(patch.object(resolution, "_refresh_session_ttl", refresh))
        result = await resolution.resolve_session_identity(csid, resume=True)

    assert result["agent_uuid"] == VICTIM
    refresh.assert_awaited_once_with(csid, expected_agent_uuid=VICTIM)


@pytest.mark.asyncio
async def test_a_cache_hit_survives_a_failed_status_recheck(keyed):
    csid = make_client_session_id(VICTIM)
    with _candidates({"agent_id": VICTIM, "status": "active", "disabled_at": None}), \
         patch.object(ss, "_status", AsyncMock(return_value="active")):
        assert await ss.resolve_keyed(csid) == (VICTIM, None)
    with patch.object(ss, "_status", AsyncMock(side_effect=ConnectionError("pg down"))):
        assert await ss.resolve_keyed(csid) == (VICTIM, None)


@pytest.mark.asyncio
async def test_the_redis_binding_reader_parses_a_session_cache_entry(keyed, monkeypatch):
    """_get_redis() is the SessionCache, whose get() returns the decoded dict
    PATH 1 also reads; the keyed reader takes its agent and fingerprint."""
    from types import SimpleNamespace

    from src.mcp_handlers.identity import resolution

    monkeypatch.setenv("REDIS_ENABLED", "1")

    cache = SimpleNamespace(get=AsyncMock(return_value={"agent_id": VICTIM, "bind_ip_ua": "fp-a"}))
    csid = make_client_session_id(VICTIM)
    with patch.object(resolution, "_get_redis", return_value=cache):
        assert await resolution._keyed_redis_binding(csid) == (VICTIM, "fp-a")
    cache.get.assert_awaited_once_with(csid)
    with patch.object(resolution, "_get_redis", return_value=None):
        assert await resolution._keyed_redis_binding(csid) == (None, None)
