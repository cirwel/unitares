"""Tests for discrete, privacy-safe `ledger_hygiene` audit telemetry and
`GET /v1/eisv/telemetry-health` aggregation."""

from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
import uuid

import pytest
from pydantic import ValidationError

from src.db.mixins.audit import LEDGER_HYGIENE_SUMMARY_SQL, fetch_ledger_hygiene_summary
from src.eisv_telemetry_health import (
    EISV_TELEMETRY_CALIBRATION_SQL,
    EISV_TELEMETRY_STATE_HEALTH_SQL,
    build_ledger_hygiene_summary,
    query_eisv_telemetry_health,
)
from src.ledger_hygiene import (
    BOUND_REJECTED_EVENT,
    EXCERPT_REDACTED_EVENT,
    LEDGER_HYGIENE_SCHEMA,
    UNAUTHENTICATED_AGENT_ID,
    BoundRejectionThrottle,
    bound_rejection_throttle,
    extract_bound_rejection_summary,
    record_bound_rejected_audit,
    record_excerpt_redacted_audit,
    resolve_verified_audit_identity,
    sanitize_bound_field,
    sanitize_tool_name,
    schedule_bound_rejected_audit,
)
from src.mcp_handlers.context import (
    set_credential_proof_uuid,
    set_session_proof_origin,
)
from src.mcp_handlers.middleware.params_step import validate_params
from src.mcp_handlers.schemas.core import (
    EXTRA_STRING_MAX_BYTES,
    METADATA_BAG_MAX_BYTES,
    OutcomeEventParams,
    ProcessAgentUpdateParams,
)
from src.mcp_handlers.updates.context import UpdateContext
from src.report_excerpt import (
    REDACTION_CATEGORIES,
    REDACTED,
    count_report_excerpt_redactions,
    make_report_excerpt,
    scrub_credentials,
    scrub_credentials_with_counts,
)


def _det_bytes(seed: int, n: int) -> bytes:
    buf = bytearray()
    counter = 0
    while len(buf) < n:
        buf.extend(hashlib.sha256(f"{seed}:{counter}".encode()).digest())
        counter += 1
    return bytes(buf[:n])


class TestSinglePassRedactionCounts:
    def test_clean_prose_and_benign_hashes_emit_empty_counts(self):
        prose = (
            "Shipped PR #3420; verified sha512-VHNFyuHO83I53b8jR5DSsZ2XsQrcDDBuIkSSpWbnNLAD3fhREn1s/qCV8SHSY/dZvknI0jwfSrqv0Cy+oKsZ4A== "
            "and /opt/unitares/worktrees/unitares-ledger-channel-bounds/src/mcp_handlers/schemas/core.py."
        )
        scrubbed, counts = scrub_credentials_with_counts(prose)
        assert scrubbed == prose
        assert counts == {}
        assert count_report_excerpt_redactions(prose) == {}

    def test_all_eight_categories_counted_without_double_counting_overlaps(self):
        priv_armor = (
            "-----BEGIN OPENSSH PRIVATE KEY-----\n"
            + base64.b64encode(_det_bytes(1, 96)).decode("ascii")
            + "\n-----END OPENSSH PRIVATE KEY-----"
        )
        cipher_lines = [
            base64.b64encode(_det_bytes(10 + i, 48)).decode("ascii")
            for i in range(4)
        ]
        # Armor ciphertext body contains 4 wrapped base64 lines; precedence must
        # count it once as `armor_ciphertext`, never also as `wrapped_base64`.
        cipher_armor = (
            "-----BEGIN AGE ENCRYPTED FILE-----\n"
            + "\n".join(cipher_lines)
            + "\n-----END AGE ENCRYPTED FILE-----"
        )
        age_sk = "AGE-SECRET-KEY-1" + "QPZRY9X8GF2TVDW0S3JN54KHCE6MUA7LQPZRY9X8GF2TVDW0S3JN54KHCE"
        tok_assign = "STRIPE_SECRET_KEY=sk_live_" + "abcdefghij0123456789"
        # Both PAT-in-password and PAT-in-username URLs must scrub the entire
        # `user:pass` span (including username) while counting `secret_token` once each.
        url_with_tok_pw = "https://secret_admin:ghp_" + ("A" * 30) + "@github.com/org/repo"
        url_with_tok_user = "https://ghp_" + ("B" * 30) + ":x-oauth-basic@github.com/org/repo"
        # Bearer header wrapped in a secret-named assignment counts once as `auth_header`.
        wrapped_bearer_assign = 'auth_token="Bearer tok_custom_9876543210abcdef"'
        basic_hdr = "Authorization: Basic\tdXNlcjpwYXNzdzByZA=="
        plain_assign = 'DB_PASSWORD="correct horse battery staple 9"'
        wrapped_run = "\n".join(
            base64.b64encode(_det_bytes(30 + i, 48)).decode("ascii")
            for i in range(3)
        )
        opaque_blob = base64.urlsafe_b64encode(_det_bytes(77, 72)).decode("ascii").rstrip("=")

        combined = "\n\n".join([
            priv_armor,
            cipher_armor,
            age_sk,
            tok_assign,
            url_with_tok_pw,
            url_with_tok_user,
            wrapped_bearer_assign,
            basic_hdr,
            plain_assign,
            wrapped_run,
            opaque_blob,
        ])
        scrubbed, counts = scrub_credentials_with_counts(combined)
        assert scrubbed == scrub_credentials(combined)
        assert "secret_admin" not in scrubbed
        assert "x-oauth-basic" not in scrubbed
        assert "https://[REDACTED]@github.com/org/repo" in scrubbed
        assert counts == {
            "armor_private_key": 1,
            "armor_ciphertext": 1,
            "age_secret_key": 1,
            "secret_token": 3,
            "auth_header": 2,
            "secret_assignment": 1,
            "wrapped_base64": 1,
            "opaque_blob": 1,
        }
        assert list(counts.keys()) == list(REDACTION_CATEGORIES)

    def test_secret_past_truncation_limit_inside_scan_margin_is_still_counted(self):
        prefix = "word " * 115  # 575 chars
        secret = "ghp_" + "z" * 36
        blob = base64.urlsafe_b64encode(_det_bytes(55, 72)).decode("ascii").rstrip("=")
        text = f"{prefix}{secret} {blob}"

        excerpt = make_report_excerpt(text, limit=500)
        assert excerpt is not None
        assert REDACTED not in excerpt
        counts = count_report_excerpt_redactions(text, limit=500)
        assert counts == {"secret_token": 1, "opaque_blob": 1}

    def test_retention_off_or_exception_returns_empty_counts(self, monkeypatch):
        import src.report_excerpt as mod

        monkeypatch.setenv("UNITARES_CHECKIN_EXCERPT_CHARS", "0")
        assert count_report_excerpt_redactions("ghp_" + "a" * 36) == {}
        monkeypatch.delenv("UNITARES_CHECKIN_EXCERPT_CHARS", raising=False)

        assert count_report_excerpt_redactions(None) == {}
        assert count_report_excerpt_redactions("") == {}
        assert count_report_excerpt_redactions("ghp_" + "a" * 36, limit=1) == {}

        monkeypatch.setattr(
            mod,
            "scrub_credentials_with_counts",
            lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("boom")),
        )
        assert mod.count_report_excerpt_redactions("ghp_" + "a" * 36, limit=100) == {}


class TestPrivacyCanaryAndAntiSpoof:
    @pytest.mark.asyncio
    async def test_canary_secret_extra_key_and_session_id_never_enter_audit_events(self):
        captured = []
        fake_db = MagicMock()
        fake_db.append_audit_event = AsyncMock(
            side_effect=lambda ev: (captured.append(ev), True)[1]
        )

        canary_secret = "ghp_CANARY99SECRET88VALUE77TOKEN66ABCDEF"
        text = f"Deployed build using {canary_secret} successfully."
        _, cats = scrub_credentials_with_counts(text)

        with patch("src.db.get_db", return_value=fake_db):
            ok = await record_excerpt_redacted_audit(
                agent_id="agent-real-1",
                categories=cats,
                epistemic_class="agent_report",
            )
        assert ok is True
        assert len(captured) == 1
        ev = captured[0]
        assert ev.event_type == EXCERPT_REDACTED_EVENT
        assert ev.agent_id == "agent-real-1"
        assert ev.session_id is None
        serialized_ev = json.dumps(ev.payload)
        assert canary_secret not in serialized_ev
        assert "CANARY99SECRET" not in serialized_ev
        assert ev.payload == {
            "schema": LEDGER_HYGIENE_SCHEMA,
            "epistemic_class": "agent_report",
            "total_redactions": 1,
            "categories": {"secret_token": 1},
        }

        # Canary extra key name, canary value, and canary client_session_id on bound rejection:
        captured.clear()
        bound_rejection_throttle.clear()
        canary_key = "COVERT_CANARY_KEY_NAME_4242"
        canary_blob = "COVERT_CANARY_PAYLOAD_" + ("Q" * (EXTRA_STRING_MAX_BYTES + 200))
        canary_csid = "BEARER_CANARY_SESSION_SECRET_9999"
        with pytest.raises(ValidationError) as exc_info:
            ProcessAgentUpdateParams.model_validate({
                "complexity": 0.5,
                "client_session_id": canary_csid,
                canary_key: canary_blob,
            })
        summary = extract_bound_rejection_summary(
            exc_info.value,
            schema_model=ProcessAgentUpdateParams,
        )
        assert summary is not None
        assert summary["fields"] == ["<extra>"]
        assert summary["reason_codes"] == {"text_max_bytes": 1}

        set_session_proof_origin("caller_asserted")
        bound_ctx = SimpleNamespace(
            bound_agent_id="agent-real-1",
            client_session_id=canary_csid,
            identity_result={"agent_uuid": "agent-real-1", "persisted": True},
        )
        try:
            with patch("src.db.get_db", return_value=fake_db):
                ok_bound = await record_bound_rejected_audit(
                    tool_name="sync_state",
                    ctx=bound_ctx,
                    summary=summary,
                )
        finally:
            set_session_proof_origin(None)

        assert ok_bound is True
        assert len(captured) == 1
        rej_ev = captured[0]
        assert rej_ev.event_type == BOUND_REJECTED_EVENT
        assert rej_ev.agent_id == "agent-real-1"
        assert rej_ev.session_id is None
        rej_json = json.dumps(rej_ev.payload)
        assert canary_key not in rej_json
        assert "COVERT_CANARY" not in rej_json
        assert canary_csid not in rej_json
        assert rej_ev.payload == {
            "schema": LEDGER_HYGIENE_SCHEMA,
            "tool_name": "process_agent_update",
            "identity_state": "bound",
            "violation_count": 1,
            "reason_codes": {"text_max_bytes": 1},
            "fields": ["<extra>"],
        }

    @pytest.mark.asyncio
    async def test_unauthenticated_ephemeral_passthrough_and_server_inferred_cannot_spoof_victim(self):
        captured = []
        fake_db = MagicMock()
        fake_db.append_audit_event = AsyncMock(
            side_effect=lambda ev: (captured.append(ev), True)[1]
        )
        throttle = BoundRejectionThrottle(max_keys=16, window_seconds=60.0, burst_limit=4)

        victim_uuid = "11111111-2222-3333-4444-555555555555"
        unbound_ctx = SimpleNamespace(
            bound_agent_id=None,
            identity_result={"resume_failed": True, "error": "session_resolve_miss"},
        )
        ephemeral_ctx = SimpleNamespace(
            bound_agent_id=str(uuid.uuid4()),
            identity_result={"created": True, "persisted": False, "ephemeral": True, "created_via": "dispatch"},
        )
        error_ctx = SimpleNamespace(
            bound_agent_id=victim_uuid,
            identity_result={"agent_uuid": victim_uuid, "error": "substrate_mismatch"},
        )
        passthrough_unproven_ctx = SimpleNamespace(
            bound_agent_id=victim_uuid,
            identity_result={"agent_uuid": victim_uuid, "source": "agent_uuid_passthrough"},
        )
        set_credential_proof_uuid(None)
        set_session_proof_origin(None)
        for unverified_ctx in (unbound_ctx, ephemeral_ctx, error_ctx, passthrough_unproven_ctx):
            assert resolve_verified_audit_identity(unverified_ctx) == (UNAUTHENTICATED_AGENT_ID, "unresolved")

        # Co-resident sticky-cache / pin hit (`server_inferred` without credential proof) also resolves unauthenticated:
        inferred_sibling_ctx = SimpleNamespace(
            bound_agent_id=victim_uuid,
            identity_result={"agent_uuid": victim_uuid, "persisted": True, "source": "sticky_cache:x_session_id"},
        )
        set_session_proof_origin("server_inferred")
        try:
            assert resolve_verified_audit_identity(inferred_sibling_ctx) == (UNAUTHENTICATED_AGENT_ID, "unresolved")
            # With matching cryptographic credential_proof_uuid, PATH-0 passthrough IS accepted:
            set_credential_proof_uuid(victim_uuid)
            assert resolve_verified_audit_identity(passthrough_unproven_ctx) == (victim_uuid, "bound")
        finally:
            set_session_proof_origin(None)
            set_credential_proof_uuid(None)

        with pytest.raises(ValidationError) as exc_info:
            ProcessAgentUpdateParams.model_validate({
                "agent_id": victim_uuid,
                "provenance_context": {"x": "Z" * (METADATA_BAG_MAX_BYTES + 100)},
            })
        summary = extract_bound_rejection_summary(
            exc_info.value,
            schema_model=ProcessAgentUpdateParams,
        )
        assert summary is not None

        with patch("src.db.get_db", return_value=fake_db):
            # Exhaust unauthenticated bucket (burst_limit=4) across all unverified shapes:
            for unverified_ctx in (unbound_ctx, ephemeral_ctx, error_ctx, passthrough_unproven_ctx):
                assert await record_bound_rejected_audit(
                    tool_name="process_agent_update", ctx=unverified_ctx, summary=summary, throttle=throttle
                ) is True
            # 5th unauthenticated call is throttled:
            assert await record_bound_rejected_audit(
                tool_name="process_agent_update", ctx=unbound_ctx, summary=summary, throttle=throttle
            ) is False

            # Victim's own caller-asserted session still has a completely fresh throttle bucket:
            set_session_proof_origin("caller_asserted")
            try:
                victim_ctx = SimpleNamespace(
                    bound_agent_id=victim_uuid,
                    identity_result={"agent_uuid": victim_uuid, "persisted": True},
                )
                assert await record_bound_rejected_audit(
                    tool_name="process_agent_update", ctx=victim_ctx, summary=summary, throttle=throttle
                ) is True
            finally:
                set_session_proof_origin(None)

        assert [e.agent_id for e in captured] == [
            UNAUTHENTICATED_AGENT_ID,
            UNAUTHENTICATED_AGENT_ID,
            UNAUTHENTICATED_AGENT_ID,
            UNAUTHENTICATED_AGENT_ID,
            victim_uuid,
        ]
        assert captured[0].payload["identity_state"] == "unresolved"
        assert captured[4].payload["identity_state"] == "bound"

    @pytest.mark.asyncio
    async def test_ordinary_validation_errors_do_not_emit_bound_rejected_events(self):
        bound_rejection_throttle.clear()
        ctx = SimpleNamespace(
            bound_agent_id="agent-1",
            identity_result={"agent_uuid": "agent-1", "persisted": True},
            normalized_parameters=None,
        )
        with patch("src.ledger_hygiene.schedule_bound_rejected_audit") as sched_mock:
            res = await validate_params("process_agent_update", {"dry_run": True}, ctx)
            assert isinstance(res, list)
            sched_mock.assert_called_once()

        with pytest.raises(ValidationError) as dry_exc:
            ProcessAgentUpdateParams.model_validate({"dry_run": True})
        assert extract_bound_rejection_summary(dry_exc.value, schema_model=ProcessAgentUpdateParams) is None

        with pytest.raises(ValidationError) as enum_exc:
            OutcomeEventParams.model_validate({"outcome_type": "not_a_valid_type"})
        assert extract_bound_rejection_summary(enum_exc.value, schema_model=OutcomeEventParams) is None

    def test_tool_and_field_sanitizers_strictly_allowlist(self):
        assert sanitize_tool_name("sync_state") == "process_agent_update"
        assert sanitize_tool_name("process_agent_update") == "process_agent_update"
        assert sanitize_tool_name("attacker_invented_tool_name") == "<unknown>"
        assert sanitize_tool_name("x" * 200) == "<unknown>"
        assert sanitize_tool_name(None) == "<unknown>"

        assert sanitize_bound_field(ProcessAgentUpdateParams, ("provenance_context", "secret_nested_key")) == "provenance_context"
        assert sanitize_bound_field(ProcessAgentUpdateParams, ("__root__",)) == "<extra>"
        assert sanitize_bound_field(ProcessAgentUpdateParams, ("undeclared_secret_field",)) == "<extra>"

        from src.mcp_handlers.schemas.identity import OnboardParams

        assert sanitize_bound_field(OnboardParams, ("initial_state", "context", "secret_key")) == "initial_state.context"
        assert sanitize_bound_field(OnboardParams, ("initial_state", "caller_secret_key")) == "initial_state.<extra>"


class TestThrottleAndFailOpen:
    def test_throttle_inlines_fresh_suppressions_and_flushes_stale_or_evicted_buckets(self):
        throttle = BoundRejectionThrottle(max_keys=2, window_seconds=10.0, burst_limit=2)
        key_a = ("agent-a", "process_agent_update")

        assert throttle.admit(key_a, identity_state="bound", now_mono=100.0, now_iso="2026-11-28T18:00:00+00:00") == (
            0,
            None,
            [],
        )
        assert throttle.admit(key_a, identity_state="bound", now_mono=101.0, now_iso="2026-11-28T18:00:01+00:00") == (
            0,
            None,
            [],
        )
        # Throttled inside window:
        assert throttle.admit(key_a, identity_state="bound", now_mono=102.0, now_iso="2026-11-28T18:00:02+00:00") is None
        assert throttle.admit(key_a, identity_state="bound", now_mono=105.0, now_iso="2026-11-28T18:00:05+00:00") is None

        # Window rolls over at t=110.0 (5s since last_suppressed_mono < 10s window) -> inline attach:
        assert throttle.admit(key_a, identity_state="bound", now_mono=110.0, now_iso="2026-11-28T18:00:10+00:00") == (
            2,
            "2026-11-28T18:00:05+00:00",
            [],
        )

        # Now suppress at t=112.0, then wait 300s (`>= window_seconds`) -> emits `throttle_flush` record!
        assert throttle.admit(key_a, identity_state="bound", now_mono=111.0, now_iso="2026-11-28T18:00:11+00:00") == (
            0,
            None,
            [],
        )
        assert throttle.admit(key_a, identity_state="bound", now_mono=112.0, now_iso="2026-11-28T18:00:12+00:00") is None
        inline, last_at, flushes = throttle.admit(
            key_a,
            identity_state="bound",
            now_mono=400.0,
            now_iso="2026-11-28T18:05:00+00:00",
        )
        assert inline == 0 and last_at is None
        assert len(flushes) == 1
        assert flushes[0].agent_id == "agent-a"
        assert flushes[0].suppressed_since_last == 1
        assert flushes[0].suppressed_last_at == "2026-11-28T18:00:12+00:00"

        # LRU eviction when full (max_keys=2) also flushes suppressed count on evicted bucket:
        assert throttle.admit(key_a, identity_state="bound", now_mono=401.0, now_iso="2026-11-28T18:05:01+00:00") == (
            0,
            None,
            [],
        )
        assert throttle.admit(key_a, identity_state="bound", now_mono=402.0, now_iso="2026-11-28T18:05:02+00:00") is None
        throttle.admit(("agent-b", "process_agent_update"), now_mono=403.0, now_iso="2026-11-28T18:05:03+00:00")
        _, _, evict_flushes = throttle.admit(
            ("agent-c", "process_agent_update"),
            now_mono=404.0,
            now_iso="2026-11-28T18:05:04+00:00",
        )
        # LRU eviction when full (max_keys=2) unconditionally flushes suppressed counts:
        tight2 = BoundRejectionThrottle(max_keys=2, window_seconds=10.0, burst_limit=1, max_flushes=1)
        tight2.admit(("k-oldest-open", "process_agent_update"), now_mono=15.0, now_iso="2026-11-28T18:10:05+00:00")
        tight2.admit(("k-oldest-open", "process_agent_update"), now_mono=16.0, now_iso="2026-11-28T18:10:06+00:00")
        tight2.admit(("k-newer-open", "process_agent_update"), now_mono=17.0, now_iso="2026-11-28T18:10:07+00:00")
        _, _, flushes2 = tight2.admit(("k-brand-new", "process_agent_update"), now_mono=18.0, now_iso="2026-11-28T18:10:08+00:00")
        assert len(tight2._buckets) == 2
        assert [f.agent_id for f in flushes2] == ["k-oldest-open"]
        assert flushes2[0].suppressed_since_last == 1

    @pytest.mark.asyncio
    async def test_synchronous_throttle_prevents_task_flood_and_audit_db_errors_fail_open(self):
        throttle = BoundRejectionThrottle(max_keys=8, window_seconds=60.0, burst_limit=3)
        ctx = SimpleNamespace(bound_agent_id=None, identity_result=None)
        with pytest.raises(ValidationError) as exc_info:
            OutcomeEventParams.model_validate({
                "outcome_type": "test_failed",
                "detail": {"n": float("nan")},
            })

        spawned = []

        def _fake_spawn(coro, *, name=None):
            spawned.append(name)
            coro.close()
            return MagicMock()

        with patch("src.background_tasks.create_tracked_task", side_effect=_fake_spawn):
            for _ in range(100):
                schedule_bound_rejected_audit(
                    tool_name="outcome_event",
                    ctx=ctx,
                    error=exc_info.value,
                    schema_model=OutcomeEventParams,
                    throttle=throttle,
                )
        assert len(spawned) == 3

        broken_db = MagicMock()
        broken_db.append_audit_event = AsyncMock(side_effect=RuntimeError("pg down"))
        with patch("src.db.get_db", return_value=broken_db):
            assert await record_excerpt_redacted_audit(
                agent_id="agent-1",
                categories={"secret_token": 1},
            ) is False

    @pytest.mark.asyncio
    async def test_phases_real_update_context_emits_only_when_confirmed_and_skips_clean_scan(self):
        from src.mcp_handlers.updates.phases import _persist_agent_state_row

        # Real `UpdateContext` (has NO `client_session_id` attribute!) must never raise AttributeError.
        ctx = UpdateContext(
            arguments={"client_session_id": "sess-hygiene-1"},
            agent_uuid="agent-hygiene-1",
            agent_id="agent-hygiene-1",
            epistemic_class="agent_report",
            response_text="Rotated token ghp_" + ("b" * 36) + " after deploy.",
            metrics_dict={
                "E": 0.7,
                "I": 0.8,
                "S": 0.2,
                "V": 0.0,
                "regime": "EXPLORATION",
                "coherence": 0.5,
                "phi": 0.0,
                "verdict": "continue",
            },
            health_status=SimpleNamespace(value="healthy"),
            risk_score=0.15,
            result={"decision": {"action": "proceed"}},
            coherence_form="manifold",
        )

        # 1) Unconfirmed persistence -> NO audit emission.
        with (
            patch("src.mcp_handlers.updates.phases.agent_storage.record_agent_state", new=AsyncMock(side_effect=RuntimeError("db timeout"))),
            patch("src.mcp_handlers.updates.phases.schedule_excerpt_redacted_audit") as sched_mock,
        ):
            assert await _persist_agent_state_row(ctx, None, None) is True
            sched_mock.assert_not_called()

        # 2) Confirmed persistence -> exactly one audit emission with bare category count.
        ctx.warnings.clear()
        with (
            patch("src.mcp_handlers.updates.phases.agent_storage.record_agent_state", new=AsyncMock(return_value=98765)),
            patch("src.mcp_handlers.updates.phases.schedule_excerpt_redacted_audit") as sched_mock,
        ):
            assert await _persist_agent_state_row(ctx, None, None) is True
            sched_mock.assert_called_once_with(
                agent_id="agent-hygiene-1",
                categories={"secret_token": 1},
                epistemic_class="agent_report",
            )

        # 3) Clean, short check-in skips `count_report_excerpt_redactions` fast-path entirely:
        clean_ctx = UpdateContext(
            agent_uuid="agent-hygiene-1",
            agent_id="agent-hygiene-1",
            epistemic_class="agent_report",
            response_text="Opened PR #3420; CI green.",
            metrics_dict={"E": 0.7, "I": 0.8, "S": 0.2, "V": 0.0, "regime": "EXPLORATION", "coherence": 0.5, "phi": 0.0, "verdict": "continue"},
            health_status=SimpleNamespace(value="healthy"),
            risk_score=0.15,
            result={"decision": {"action": "proceed"}},
        )
        with (
            patch("src.mcp_handlers.updates.phases.agent_storage.record_agent_state", new=AsyncMock(return_value=98766)),
            patch("src.mcp_handlers.updates.phases.count_report_excerpt_redactions") as count_spy,
        ):
            assert await _persist_agent_state_row(clean_ctx, None, None) is True
            count_spy.assert_not_called()


class TestTelemetryHealthAggregation:
    @pytest.mark.asyncio
    async def test_telemetry_health_includes_ledger_hygiene_and_fails_open(self):
        conn = AsyncMock()
        conn.fetchval.return_value = {
            "generated_at": "2026-11-28T18:00:00Z",
            "summary": {"states": 5, "envelopes": 5},
            "timeline": [],
            "contract_checks": {"checked_rows": 5, "by_type": []},
            "maturity_gate": {"strata": [], "ineligibility_reasons": [], "reset_reasons": []},
            "enforcement": {"strata": [], "bases": []},
        }
        conn.fetch.return_value = []
        conn.fetchrow.return_value = {
            "summary": {
                "excerpt_redacted_events": 3,
                "distinct_agents_redacted": 2,
                "by_category": {
                    "secret_token": 4,
                    "opaque_blob": 1,
                    "unexpected_category": 99,
                },
                "bound_rejected_emitted_events": 5,
                "bound_rejected_suppressed_events": 12,
                "bound_rejected_unresolved_identity_events": 2,
                "by_reason_code": {
                    "max_bytes": 3,
                    "max_depth": 1,
                    "legacy_unknown_code": 1,
                },
                "by_tool": {
                    "process_agent_update": 4,
                    "outcome_event": 1,
                },
            }
        }

        report = await query_eisv_telemetry_health(conn, window_days=7)
        hygiene = report["ledger_hygiene"]
        assert hygiene["schema"] == LEDGER_HYGIENE_SCHEMA
        assert hygiene["status"] == "ok"
        assert hygiene["excerpt_redacted"]["events"] == 3
        assert hygiene["excerpt_redacted"]["distinct_agents"] == 2
        assert hygiene["excerpt_redacted"]["total_redactions"] == 5
        assert set(hygiene["excerpt_redacted"]["by_category"].keys()) == set(REDACTION_CATEGORIES)
        assert hygiene["excerpt_redacted"]["by_category"]["secret_token"] == 4
        assert hygiene["excerpt_redacted"]["by_category"]["opaque_blob"] == 1
        assert hygiene["excerpt_redacted"]["by_category"]["armor_private_key"] == 0

        assert hygiene["bound_rejected"]["emitted_events"] == 5
        assert hygiene["bound_rejected"]["suppressed_events"] == 12
        assert hygiene["bound_rejected"]["total_recorded_events"] == 17
        assert hygiene["bound_rejected"]["unresolved_identity_events"] == 2
        assert hygiene["bound_rejected"]["by_reason_code"] == {
            "max_bytes": 3,
            "max_depth": 1,
            "other_bounds": 1,
        }
        assert hygiene["bound_rejected"]["by_tool"] == {
            "outcome_event": 1,
            "process_agent_update": 4,
        }
        assert "ledger_hygiene" in report["semantics"]
        conn.fetchval.assert_awaited_once_with(EISV_TELEMETRY_STATE_HEALTH_SQL, 7)
        conn.fetch.assert_awaited_once_with(EISV_TELEMETRY_CALIBRATION_SQL, 7, 5.0)
        conn.fetchrow.assert_awaited_once_with(LEDGER_HYGIENE_SUMMARY_SQL, 7, timeout=5.0)

        conn.fetchrow.side_effect = RuntimeError("audit query timeout")
        degraded = await query_eisv_telemetry_health(conn, window_days=7)
        assert degraded["success"] is True
        assert degraded["ledger_hygiene"] == {
            "schema": LEDGER_HYGIENE_SCHEMA,
            "status": "unavailable",
        }

    @pytest.mark.asyncio
    async def test_governance_test_postgres_sql_handles_malformed_jsonb_overflow_flushes_and_tool_cap(self):
        import asyncpg

        dsn = (
            os.getenv("TEST_DB_URL")
            or os.getenv("POSTGRES_TEST_URL")
            or "postgresql://postgres:postgres@localhost:5432/governance_test"
        )
        try:
            conn = await asyncpg.connect(dsn)
        except Exception as exc:
            pytest.skip(f"governance_test database unavailable: {exc}")

        try:
            tr = conn.transaction(isolation="repeatable_read")
            await tr.start()
            try:
                baseline = build_ledger_hygiene_summary(
                    await fetch_ledger_hygiene_summary(conn, window_days=1)
                )
                now = datetime.now(timezone.utc)

                insert_sql = """
                    INSERT INTO audit.events (ts, event_id, agent_id, session_id, event_type, confidence, payload)
                    VALUES ($1, $2, $3, $4, $5, 1.0, $6::jsonb)
                """
                await conn.execute(
                    insert_sql,
                    now,
                    uuid.uuid4(),
                    "test-agent-alpha",
                    None,
                    EXCERPT_REDACTED_EVENT,
                    json.dumps({
                        "schema": LEDGER_HYGIENE_SCHEMA,
                        "categories": {"secret_token": 2, "armor_ciphertext": 1},
                    }),
                )
                await conn.execute(
                    insert_sql,
                    now,
                    uuid.uuid4(),
                    "unauthenticated",
                    None,
                    EXCERPT_REDACTED_EVENT,
                    json.dumps({"categories": "not-an-object"}),
                )
                await conn.execute(
                    insert_sql,
                    now,
                    uuid.uuid4(),
                    "test-agent-beta",
                    None,
                    EXCERPT_REDACTED_EVENT,
                    json.dumps({"categories": {"opaque_blob": "bad", "age_secret_key": -5, "wrapped_base64": 3}}),
                )

                # 12 distinct tools on bound_rejected + astronomical suppressed_since_last:
                for idx in range(12):
                    await conn.execute(
                        insert_sql,
                        now,
                        uuid.uuid4(),
                        "unauthenticated" if idx == 0 else "test-agent-alpha",
                        None,
                        BOUND_REJECTED_EVENT,
                        json.dumps({
                            "tool_name": f"tool_{idx:02d}",
                            "identity_state": "unresolved" if idx == 0 else "bound",
                            "reason_codes": {"max_bytes": 1, "bad_num": "oops"},
                            "suppressed_since_last": 10**30 if idx == 0 else 2,
                        }),
                    )

                # A `throttle_flush` row whose `suppressed_last_at` is inside the 1d window
                # adds to `suppressed_events` WITHOUT incrementing `emitted_events`, while a
                # `throttle_flush` row from 3 days ago is excluded from the 1d window:
                await conn.execute(
                    insert_sql,
                    now,
                    uuid.uuid4(),
                    "unauthenticated",
                    None,
                    BOUND_REJECTED_EVENT,
                    json.dumps({
                        "resolution_source": "throttle_flush",
                        "tool_name": "process_agent_update",
                        "identity_state": "unresolved",
                        "suppressed_since_last": 50,
                        "suppressed_last_at": (now - timedelta(hours=2)).isoformat(),
                    }),
                )
                await conn.execute(
                    insert_sql,
                    now,
                    uuid.uuid4(),
                    "unauthenticated",
                    None,
                    BOUND_REJECTED_EVENT,
                    json.dumps({
                        "resolution_source": "throttle_flush",
                        "tool_name": "process_agent_update",
                        "identity_state": "unresolved",
                        "suppressed_since_last": 999,
                        "suppressed_last_at": (now - timedelta(days=3)).isoformat(),
                    }),
                )
                # Invalid `suppressed_last_at` timestamp on a flush row must not fail the query:
                await conn.execute(
                    insert_sql,
                    now,
                    uuid.uuid4(),
                    "unauthenticated",
                    None,
                    BOUND_REJECTED_EVENT,
                    json.dumps({
                        "resolution_source": "throttle_flush",
                        "tool_name": "process_agent_update",
                        "identity_state": "unresolved",
                        "suppressed_since_last": 777,
                        "suppressed_last_at": "not-a-valid-timestamptz",
                    }),
                )

                after = build_ledger_hygiene_summary(
                    await fetch_ledger_hygiene_summary(conn, window_days=1)
                )
                assert after["excerpt_redacted"]["events"] - baseline["excerpt_redacted"]["events"] == 3
                assert (
                    after["excerpt_redacted"]["by_category"]["secret_token"]
                    - baseline["excerpt_redacted"]["by_category"]["secret_token"]
                ) == 2
                assert (
                    after["excerpt_redacted"]["by_category"]["armor_ciphertext"]
                    - baseline["excerpt_redacted"]["by_category"]["armor_ciphertext"]
                ) == 1
                assert (
                    after["excerpt_redacted"]["by_category"]["wrapped_base64"]
                    - baseline["excerpt_redacted"]["by_category"]["wrapped_base64"]
                ) == 3
                assert after["bound_rejected"]["emitted_events"] - baseline["bound_rejected"]["emitted_events"] == 12
                # Capped 10^12 + 11*2 + 50 (in-window flush) = 1_000_000_000_072; 3d-old flush (999) excluded!
                assert (
                    after["bound_rejected"]["suppressed_events"]
                    - baseline["bound_rejected"]["suppressed_events"]
                ) == 1_000_000_000_072
                assert "<other>" in after["bound_rejected"]["by_tool"]
                assert len(after["bound_rejected"]["by_tool"]) <= 11
            finally:
                await tr.rollback()
        finally:
            await conn.close()
