"""Unit tests for Stage 2 pre-DB-wait check-in hand-off, 5 s deadline, and security boundaries."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace

from mcp.types import TextContent
import pytest

from src.mcp_handlers.context import SessionSignals
from src.services.checkin_delivery_grant import (
    GRANT_SECRET_ENV,
    mint_delivery_grant,
)
from src.services import checkin_intake_handoff as handoff
from src.services.checkin_intake_handoff import (
    DEADLINE_MS_ENV,
    HANDOFF_ENABLED_ENV,
    INTERNAL_INTAKE_BEARER_HEADER,
    INTERNAL_INTAKE_HEADER,
    IntakeDeliveryContext,
    enrich_receipt_only_reply,
    finalize_intake_delivery_reply,
    get_delivery_registry,
    has_intake_delivery_markers,
    is_authenticated_internal_intake,
    is_terminal_delivery_reply,
    maybe_handoff_checkin,
    prepare_authenticated_intake_delivery,
    resolve_caller_without_pg,
)
from src.substrate import verification as substrate_verification


def _ok_reply(checkpoint_id: str = "cp-1", extra: dict | None = None) -> list[TextContent]:
    body = {
        "success": True,
        "status": "healthy",
        "checkpoint": {
            "schema": "checkpoint.acceptance.v1",
            "status": "accepted",
            "checkpoint_id": checkpoint_id,
            "assessment": {"assessor": "eisv-sync-v1", "status": "completed"},
        },
        **(extra or {}),
    }
    return [TextContent(type="text", text=json.dumps(body))]


def _base_env(deadline_ms: int = 5000) -> dict[str, str]:
    return {
        HANDOFF_ENABLED_ENV: "1",
        DEADLINE_MS_ENV: str(deadline_ms),
        GRANT_SECRET_ENV: "handoff-test-secret-0123456789abcdef",
        "LEASE_PLANE_BEARER_TOKEN": "beam-bearer-test-token",
        "LEASE_PLANE_BASE_URL": "http://127.0.0.1:18788",
    }


@pytest.fixture(autouse=True)
def _clean_registry_and_substrate(monkeypatch):
    get_delivery_registry().clear()
    monkeypatch.setattr(substrate_verification, "_claims_loaded", True)
    monkeypatch.setattr(substrate_verification, "_known_claimed", set())
    yield
    get_delivery_registry().clear()


@pytest.mark.asyncio
async def test_default_off_makes_zero_outbound_calls():
    submitted = []
    direct_called = 0

    def _submit(**kwargs):
        submitted.append(kwargs)
        return 202, {"stored": True, "intake_id": "k-1"}, None

    async def _direct():
        nonlocal direct_called
        direct_called += 1
        return _ok_reply("cp-direct")

    res = await maybe_handoff_checkin(
        tool_name="process_agent_update",
        arguments={"response_text": "hello", "client_session_id": "s1"},
        direct_execute=_direct,
        submit_fn=_submit,
        environ={},  # unset -> OFF
    )
    assert direct_called == 1
    assert submitted == []
    assert json.loads(res[0].text)["checkpoint"]["checkpoint_id"] == "cp-direct"

    # Explicit "0" is also OFF.
    res2 = await maybe_handoff_checkin(
        tool_name="process_agent_update",
        arguments={"response_text": "hello", "client_session_id": "s1"},
        direct_execute=_direct,
        submit_fn=_submit,
        environ={HANDOFF_ENABLED_ENV: "0"},
    )
    assert direct_called == 2
    assert submitted == []
    assert json.loads(res2[0].text)["checkpoint"]["checkpoint_id"] == "cp-direct"


@pytest.mark.asyncio
async def test_uds_and_substrate_claimed_residents_excluded_in_v0(monkeypatch):
    async def _fake_cache_lookup(csid: str):
        return "uuid-resident-1"

    monkeypatch.setattr(handoff, "_lookup_session_cache_without_pg", _fake_cache_lookup)

    # 1. UDS transport signal excluded even if not yet in _known_claimed.
    uds_signals = SessionSignals(transport="uds", peer_pid=4242)
    assert (
        await resolve_caller_without_pg(
            {"client_session_id": "s1"}, signals=uds_signals
        )
        is None
    )

    # 2. HTTP call for a known substrate-claimed UUID is excluded too.
    monkeypatch.setattr(substrate_verification, "_known_claimed", {"uuid-resident-1"})
    http_signals = SessionSignals(transport="rest")
    assert (
        await resolve_caller_without_pg(
            {"client_session_id": "s1"}, signals=http_signals
        )
        is None
    )

    # Verify maybe_handoff_checkin routes straight to direct path with zero BEAM calls.
    submitted = []
    res = await maybe_handoff_checkin(
        tool_name="process_agent_update",
        arguments={"response_text": "resident ping", "client_session_id": "s1"},
        direct_execute=lambda: asyncio.sleep(0, result=_ok_reply("cp-uds-direct")),
        signals=http_signals,
        submit_fn=lambda **kw: (submitted.append(kw) or (202, {"stored": True, "intake_id": "x"}, None)),
        environ=_base_env(),
    )
    assert submitted == []
    assert json.loads(res[0].text)["checkpoint"]["checkpoint_id"] == "cp-uds-direct"


@pytest.mark.asyncio
async def test_cold_unverified_caller_falls_back_to_direct_never_mints_grant(monkeypatch):
    async def _miss(_csid: str):
        return None

    monkeypatch.setattr(handoff, "_lookup_session_cache_without_pg", _miss)

    submitted = []
    direct_called = False

    async def _direct():
        nonlocal direct_called
        direct_called = True
        return _ok_reply("cp-cold-direct")

    res = await maybe_handoff_checkin(
        tool_name="process_agent_update",
        arguments={"response_text": "cold caller", "client_session_id": "unknown-csid"},
        direct_execute=_direct,
        submit_fn=lambda **kw: (submitted.append(kw) or (202, {"stored": True, "intake_id": "x"}, None)),
        environ=_base_env(),
    )
    assert direct_called is True
    assert submitted == []
    assert json.loads(res[0].text)["checkpoint"]["checkpoint_id"] == "cp-cold-direct"


@pytest.mark.asyncio
async def test_fast_path_completes_within_deadline_and_annotates_not_late(monkeypatch):
    env = _base_env(deadline_ms=2000)

    async def _hit(_csid: str):
        return "uuid-fast-1"

    monkeypatch.setattr(handoff, "_lookup_session_cache_without_pg", _hit)
    loop = asyncio.get_running_loop()
    submitted = []

    def _submit(**kwargs):
        submitted.append(kwargs)
        # Simulate BEAM immediately delivering back to Python on another task.
        grant = kwargs["delivery_grant"]
        args = dict(kwargs["arguments"])
        args["delivery_grant"] = grant

        def _deliver_callback():
            delivery_ctx, err = prepare_authenticated_intake_delivery(
                tool_name="process_agent_update", arguments=args, environ=env
            )
            assert err is None and delivery_ctx is not None
            finalize_intake_delivery_reply(
                _ok_reply("cp-fast-1"),
                delivery_ctx=delivery_ctx,
                resolved_agent_id="uuid-fast-1",
                idempotency_key=args["idempotency_key"],
                environ=env,
            )

        loop.call_soon_threadsafe(_deliver_callback)
        return (
            202,
            {
                "ok": True,
                "stored": True,
                "intake_id": "k-fast-1",
                "idempotency_key": kwargs["arguments"]["idempotency_key"],
                "received_at": kwargs["received_at"],
                "duplicate": False,
                "already_settled": False,
            },
            None,
        )

    direct_called = False

    async def _direct():
        nonlocal direct_called
        direct_called = True
        return _ok_reply("should-not-run")

    res = await maybe_handoff_checkin(
        tool_name="process_agent_update",
        arguments={
            "response_text": "fast check-in",
            "complexity": 0.3,
            "client_session_id": "sess-fast-1",
            "idempotency_key": "idem-fast-1",
        },
        direct_execute=_direct,
        submit_fn=_submit,
        environ=env,
    )
    assert direct_called is False
    assert len(submitted) == 1
    body = json.loads(res[0].text)
    assert body["checkpoint"]["checkpoint_id"] == "cp-fast-1"
    assert body["late"] is False
    assert isinstance(body["intake_delay_ms"], int)
    assert body["received_at"] == submitted[0]["received_at"]


@pytest.mark.asyncio
async def test_deadline_elapsed_returns_section_4_5_receipt_and_late_delivery_enriches_lookup(
    monkeypatch,
):
    env = _base_env(deadline_ms=120)

    async def _hit(_csid: str):
        return "uuid-stall-1"

    monkeypatch.setattr(handoff, "_lookup_session_cache_without_pg", _hit)
    loop = asyncio.get_running_loop()
    captured = {}

    def _submit(**kwargs):
        captured.update(kwargs)
        # Simulate a retryable DATABASE_ERROR arriving BEFORE deadline: must NOT
        # wake the caller early with DATABASE_ERROR!
        args = dict(kwargs["arguments"])
        args["delivery_grant"] = kwargs["delivery_grant"]

        def _retryable_attempt():
            delivery_ctx, err = prepare_authenticated_intake_delivery(
                tool_name="process_agent_update", arguments=dict(args), environ=env
            )
            assert err is None and delivery_ctx is not None
            retryable = [
                TextContent(
                    type="text",
                    text=json.dumps(
                        {
                            "success": False,
                            "error_code": "DATABASE_ERROR",
                            "error_category": "system_error",
                        }
                    ),
                )
            ]
            finalize_intake_delivery_reply(
                retryable, delivery_ctx=delivery_ctx, environ=env
            )

        loop.call_soon_threadsafe(_retryable_attempt)
        return (
            202,
            {
                "ok": True,
                "stored": True,
                "intake_id": "k-stall-1",
                "idempotency_key": kwargs["arguments"]["idempotency_key"],
                "received_at": kwargs["received_at"],
                "duplicate": False,
                "already_settled": False,
            },
            None,
        )

    res = await maybe_handoff_checkin(
        tool_name="process_agent_update",
        arguments={
            "response_text": "stalled check-in",
            "complexity": 0.4,
            "client_session_id": "sess-stall-1",
            "idempotency_key": "idem-stall-1",
        },
        direct_execute=lambda: asyncio.sleep(0, result=_ok_reply("should-not-run")),
        submit_fn=_submit,
        environ=env,
    )

    pending = json.loads(res[0].text)
    assert pending["success"] is True
    assert pending["status"] == "accepted_pending"
    assert pending["intake_id"] == "k-stall-1"
    assert pending["idempotency_key"] == "idem-stall-1"
    assert pending["received_at"] == captured["received_at"]
    assert pending["stored"] is True
    assert pending["accepted_by_server"] == "not_yet_known"
    assert pending["verdict"] is None
    assert pending["risk_score"] is None
    assert pending["prediction_id"] is None
    assert len(pending["receipt_notices"]) == 3
    assert pending["next_action"]["arguments"] == {
        "receipt_only": True,
        "idempotency_key": "idem-stall-1",
    }

    # Now simulate BEAM delivering 2 seconds later (past 120 ms deadline) after PG recovers.
    delivery_args = dict(captured["arguments"])
    delivery_args["delivery_grant"] = captured["delivery_grant"]
    delivery_ctx, err = prepare_authenticated_intake_delivery(
        tool_name="process_agent_update", arguments=delivery_args, environ=env
    )
    assert err is None and delivery_ctx is not None
    received_dt = datetime.fromisoformat(captured["received_at"])
    late_reply = finalize_intake_delivery_reply(
        _ok_reply("cp-late-1"),
        delivery_ctx=delivery_ctx,
        delivered_at=received_dt + timedelta(seconds=2),
        resolved_agent_id="uuid-stall-1",
        idempotency_key="idem-stall-1",
        environ=env,
    )
    late_body = json.loads(late_reply[0].text)
    assert late_body["late"] is True
    assert late_body["intake_delay_ms"] >= 2000
    assert late_body["received_at"] == captured["received_at"]

    # Subsequent caller receipt_only lookup is enriched with the late timing metadata.
    lookup_enriched = enrich_receipt_only_reply(
        _ok_reply("cp-late-1", extra={"receipt_only": True}),
        agent_uuid="uuid-stall-1",
        idempotency_key="idem-stall-1",
    )
    lookup_body = json.loads(lookup_enriched[0].text)
    assert lookup_body["late"] is True
    assert lookup_body["intake_delay_ms"] >= 2000
    assert lookup_body["received_at"] == captured["received_at"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "beam_response",
    [
        (None, None, "ConnectionRefusedError"),
        (503, {"ok": False, "error": "intake_draining", "queue_has_pending": False}, None),
        (503, {"ok": False, "error": "intake_full", "queue_has_pending": False}, None),
        (503, {"ok": False, "error": "intake_fenced", "queue_has_pending": False}, None),
        (413, {"ok": False, "error": "arguments_too_large", "queue_has_pending": False}, None),
        (404, {"ok": False, "error": "not_found"}, None),
        # Astra invariant: 202 without stored=true is NOT durable ack!
        (202, {"ok": True, "stored": False, "intake_id": "k-bad"}, None),
    ],
)
async def test_fails_open_to_direct_without_durable_beam_ack(monkeypatch, beam_response):
    async def _hit(_csid: str):
        return "uuid-fallback-1"

    monkeypatch.setattr(handoff, "_lookup_session_cache_without_pg", _hit)
    direct_called = False

    async def _direct():
        nonlocal direct_called
        direct_called = True
        return _ok_reply("cp-fallback")

    res = await maybe_handoff_checkin(
        tool_name="process_agent_update",
        arguments={"response_text": "fallback", "client_session_id": "s1"},
        direct_execute=_direct,
        submit_fn=lambda **_kw: beam_response,
        environ=_base_env(deadline_ms=100),
    )
    assert direct_called is True
    body = json.loads(res[0].text)
    assert body["checkpoint"]["checkpoint_id"] == "cp-fallback"
    assert body.get("status") != "accepted_pending"


@pytest.mark.asyncio
async def test_duplicate_already_settled_skips_wait_and_runs_direct_replay(monkeypatch):
    async def _hit(_csid: str):
        return "uuid-dup-1"

    monkeypatch.setattr(handoff, "_lookup_session_cache_without_pg", _hit)
    direct_called = False

    async def _direct():
        nonlocal direct_called
        direct_called = True
        return _ok_reply("cp-replayed")

    res = await maybe_handoff_checkin(
        tool_name="process_agent_update",
        arguments={
            "response_text": "already done",
            "client_session_id": "s1",
            "idempotency_key": "k-done",
        },
        direct_execute=_direct,
        submit_fn=lambda **_kw: (
            202,
            {
                "ok": True,
                "stored": True,
                "intake_id": "k-done-id",
                "duplicate": True,
                "already_settled": True,
            },
            None,
        ),
        environ=_base_env(deadline_ms=5000),
    )
    assert direct_called is True
    assert json.loads(res[0].text)["checkpoint"]["checkpoint_id"] == "cp-replayed"


def test_internal_intake_auth_is_fail_closed():
    env = _base_env()
    good_headers = {
        INTERNAL_INTAKE_HEADER: "1",
        INTERNAL_INTAKE_BEARER_HEADER: "beam-bearer-test-token",
    }
    assert is_authenticated_internal_intake(good_headers, environ=env) is True
    # Wrong bearer fails closed.
    assert (
        is_authenticated_internal_intake(
            {INTERNAL_INTAKE_BEARER_HEADER: "wrong"}, environ=env
        )
        is False
    )
    # Missing bearer fails closed even with intake header.
    assert (
        is_authenticated_internal_intake({INTERNAL_INTAKE_HEADER: "1"}, environ=env)
        is False
    )
    # Per-agent token NEVER satisfies internal intake auth.
    assert (
        is_authenticated_internal_intake(
            good_headers, agent_grant=SimpleNamespace(agent_uuid="u1"), environ=env
        )
        is False
    )
    # Unconfigured server secret fails closed.
    assert is_authenticated_internal_intake(good_headers, environ={}) is False
    # Marker detection catches headers or arguments.
    assert has_intake_delivery_markers({INTERNAL_INTAKE_HEADER: "1"}, {}) is True
    assert has_intake_delivery_markers({}, {"delivery_grant": "cdg.v1.a.b"}) is True
    assert has_intake_delivery_markers({}, {"response_text": "normal"}) is False


def test_prepare_authenticated_intake_delivery_expired_vs_receipt_only():
    env = _base_env()
    args = {
        "response_text": "check",
        "complexity": 0.3,
        "idempotency_key": "k-exp-1",
        "client_session_id": "s1",
    }
    grant, claims = mint_delivery_grant(
        agent_uuid="uuid-1",
        queue_key="uuid-1",
        idempotency_key="k-exp-1",
        arguments=args,
        proof_origin="session_cache",
        csid_transport_injected=False,
        ttl_seconds=5,
        now=1_800_000_000.0,
        environ=env,
    )

    # Normal delivery after expiry -> DELIVERY_GRANT_EXPIRED (parks in BEAM!).
    deliver_args = {**args, "delivery_grant": grant}
    ctx, err = prepare_authenticated_intake_delivery(
        tool_name="process_agent_update",
        arguments=deliver_args,
        now=1_800_000_010.0,
        environ=env,
    )
    assert ctx is None
    assert err is not None
    err_body = json.loads(err[0].text)
    assert err_body["error_code"] == "DELIVERY_GRANT_EXPIRED"
    assert err_body["error_category"] == "authorization_error"
    assert "delivery_grant" not in deliver_args

    # receipt_only lookup after expiry (valid signature + digest) -> allowed to check PG!
    lookup_args = {**args, "receipt_only": True, "delivery_grant": grant}
    lookup_ctx, lookup_err = prepare_authenticated_intake_delivery(
        tool_name="process_agent_update",
        arguments=lookup_args,
        now=1_800_000_010.0,
        environ=env,
    )
    assert lookup_err is None
    assert lookup_ctx is not None
    assert lookup_ctx.receipt_only is True
    assert lookup_ctx.grant_expired_on_lookup is True
    assert lookup_ctx.claims == claims


def test_prepare_delivery_rejects_substrate_claimed_resident_defense_in_depth(monkeypatch):
    env = _base_env()
    args = {"response_text": "x", "idempotency_key": "k-sub", "client_session_id": "s1"}
    grant, _ = mint_delivery_grant(
        agent_uuid="uuid-sub-1",
        queue_key="uuid-sub-1",
        idempotency_key="k-sub",
        arguments=args,
        proof_origin="session_cache",
        csid_transport_injected=False,
        now=1_800_000_000.0,
        environ=env,
    )
    monkeypatch.setattr(substrate_verification, "_known_claimed", {"uuid-sub-1"})
    ctx, err = prepare_authenticated_intake_delivery(
        tool_name="process_agent_update",
        arguments={**args, "delivery_grant": grant},
        now=1_800_000_001.0,
        environ=env,
    )
    assert ctx is None
    assert err is not None
    assert json.loads(err[0].text)["error_code"] == "DELIVERY_GRANT_SUBSTRATE_EXCLUDED"


@pytest.mark.asyncio
async def test_mcp_dispatch_and_direct_handler_reject_untrusted_delivery_grant():
    from src.mcp_handlers import dispatch_tool
    from src.mcp_handlers.core import handle_process_agent_update

    mcp_res = await dispatch_tool(
        "process_agent_update",
        {"response_text": "spoof", "delivery_grant": "cdg.v1.forged.sig"},
    )
    assert mcp_res is not None
    assert json.loads(mcp_res[0].text)["error_code"] == "DELIVERY_GRANT_FORBIDDEN"

    direct_res = await handle_process_agent_update(
        {"response_text": "spoof", "delivery_grant": "cdg.v1.forged.sig"}
    )
    assert json.loads(direct_res[0].text)["error_code"] == "DELIVERY_GRANT_FORBIDDEN"


def test_is_terminal_delivery_reply_classification():
    assert is_terminal_delivery_reply(_ok_reply("cp-1")) is True
    assert (
        is_terminal_delivery_reply(
            {"success": False, "error_code": "AGENT_PAUSED"}
        )
        is True
    )
    assert (
        is_terminal_delivery_reply(
            {"success": False, "error_code": "DELIVERY_GRANT_EXPIRED"}
        )
        is True
    )
    for retryable in (
        "DATABASE_ERROR",
        "CONNECTION_ERROR",
        "TIMEOUT",
        "CHECKPOINT_UNCONFIRMED",
        "REGISTRY_UNAVAILABLE",
    ):
        assert (
            is_terminal_delivery_reply({"success": False, "error_code": retryable})
            is False
        )
    assert (
        is_terminal_delivery_reply(
            {
                "status": "identity_required",
                "surface_context": {"identity_resolution_failure": "pg_lookup_exception"},
            }
        )
        is False
    )
    assert (
        is_terminal_delivery_reply(
            {
                "status": "identity_required",
                "surface_context": {"resume_rejected_reason": "token_mismatch"},
            }
        )
        is True
    )
    # Ambiguous session-store refusals retry in Forwarder, so must not wake waiters early.
    assert (
        is_terminal_delivery_reply(
            {
                "status": "identity_required",
                "surface_context": {"resume_rejected_reason": "resume_failed"},
            }
        )
        is False
    )


@pytest.mark.asyncio
async def test_mcp_waiter_receives_text_content_when_rest_delivery_completes_with_dict(
    monkeypatch,
):
    """Regression for Blocker #1: REST execute_http_tool returns a plain dict,
    while MCP dispatch_tool requires Sequence[TextContent]."""
    env = _base_env(deadline_ms=2000)

    async def _hit(_csid: str):
        return "uuid-mcp-1"

    monkeypatch.setattr(handoff, "_lookup_session_cache_without_pg", _hit)
    loop = asyncio.get_running_loop()

    def _submit(**kwargs):
        args = dict(kwargs["arguments"])
        args["delivery_grant"] = kwargs["delivery_grant"]

        def _deliver_dict():
            delivery_ctx, err = prepare_authenticated_intake_delivery(
                tool_name="process_agent_update", arguments=args, environ=env
            )
            assert err is None and delivery_ctx is not None
            # Simulate REST execute_http_tool returning a plain normalized dict!
            finalize_intake_delivery_reply(
                {
                    "success": True,
                    "status": "healthy",
                    "checkpoint": {
                        "status": "accepted",
                        "checkpoint_id": "cp-mcp-dict-1",
                        "assessment": {"status": "completed"},
                    },
                },
                delivery_ctx=delivery_ctx,
                resolved_agent_id="uuid-mcp-1",
                idempotency_key=args["idempotency_key"],
                environ=env,
            )

        loop.call_soon_threadsafe(_deliver_dict)
        return (
            202,
            {
                "ok": True,
                "stored": True,
                "intake_id": "k-mcp-1",
                "idempotency_key": kwargs["arguments"]["idempotency_key"],
                "received_at": kwargs["received_at"],
                "duplicate": False,
                "already_settled": False,
            },
            None,
        )

    res = await maybe_handoff_checkin(
        tool_name="process_agent_update",
        arguments={
            "response_text": "mcp fast path",
            "complexity": 0.3,
            "client_session_id": "agent-mcp-1",
            "idempotency_key": "idem-mcp-1",
        },
        direct_execute=lambda: asyncio.sleep(0, result=_ok_reply("should-not-run")),
        submit_fn=_submit,
        environ=env,
    )
    assert isinstance(res, list) and len(res) == 1 and isinstance(res[0], TextContent)
    body = json.loads(res[0].text)
    assert body["checkpoint"]["checkpoint_id"] == "cp-mcp-dict-1"
    assert body["late"] is False


@pytest.mark.asyncio
async def test_kwargs_wrapped_inferred_csid_transport_injected_and_x_client_id_skip_handoff(
    monkeypatch,
):
    env = _base_env(deadline_ms=2000)

    async def _hit(_csid: str):
        return "uuid-victim-1"

    monkeypatch.setattr(handoff, "_lookup_session_cache_without_pg", _hit)
    submitted = []

    def _submit(**kwargs):
        submitted.append(kwargs)
        return 202, {"stored": True, "intake_id": "k-x"}, None

    async def _direct():
        return _ok_reply("cp-direct-only")

    # 1. kwargs-wrapped check-in (e.g. REST sync_state with kwargs.receipt_only=True) skips handoff.
    res_kw = await maybe_handoff_checkin(
        tool_name="sync_state",
        arguments={
            "client_session_id": "agent-1",
            "kwargs": {"response_text": "hi", "receipt_only": True},
        },
        direct_execute=_direct,
        submit_fn=_submit,
        environ=env,
    )
    assert json.loads(res_kw[0].text)["checkpoint"]["checkpoint_id"] == "cp-direct-only"

    # 2. Inferred session key (127.0.0.1:abcdef / oauth:foo) skips handoff.
    for bad_csid in ("127.0.0.1:abcdef", "oauth:client-1"):
        assert (
            await resolve_caller_without_pg({"client_session_id": bad_csid}) is None
        )

    # 3. Transport-injected IP:UA pin without continuity_token skips handoff.
    assert (
        await resolve_caller_without_pg(
            {"client_session_id": "agent-1"}, csid_transport_injected=True
        )
        is None
    )

    # 4. Medium-tier X-Client-Id without continuity_token skips handoff (prevents tier laundering).
    assert (
        await resolve_caller_without_pg(
            {"client_session_id": "agent-1"}, csid_injected_source="x_client_id"
        )
        is None
    )
    assert submitted == []


@pytest.mark.asyncio
async def test_sync_state_normalizes_named_complexity_before_grant_and_wraps_envelope(
    monkeypatch,
):
    env = _base_env(deadline_ms=2000)

    async def _hit(_csid: str):
        return "uuid-sync-1"

    monkeypatch.setattr(handoff, "_lookup_session_cache_without_pg", _hit)
    loop = asyncio.get_running_loop()
    captured = {}

    def _submit(**kwargs):
        captured.update(kwargs)
        args = dict(kwargs["arguments"])
        args["delivery_grant"] = kwargs["delivery_grant"]

        def _deliver():
            delivery_ctx, err = prepare_authenticated_intake_delivery(
                tool_name="process_agent_update", arguments=args, environ=env
            )
            assert err is None and delivery_ctx is not None
            finalize_intake_delivery_reply(
                {
                    "success": True,
                    "status": "healthy",
                    "decision": {"action": "proceed"},
                    "metrics": {"E": 0.7, "I": 0.8, "S": 0.2, "V": 0.0, "coherence": 0.5},
                    "checkpoint": {
                        "status": "accepted",
                        "checkpoint_id": "cp-sync-1",
                        "assessment": {"status": "completed"},
                    },
                },
                delivery_ctx=delivery_ctx,
                resolved_agent_id="uuid-sync-1",
                idempotency_key=args["idempotency_key"],
                environ=env,
            )

        loop.call_soon_threadsafe(_deliver)
        return (
            202,
            {
                "ok": True,
                "stored": True,
                "intake_id": "k-sync-1",
                "idempotency_key": kwargs["arguments"]["idempotency_key"],
                "received_at": kwargs["received_at"],
                "duplicate": False,
                "already_settled": False,
            },
            None,
        )

    res = await maybe_handoff_checkin(
        tool_name="sync_state",
        arguments={
            "response_text": "sync state named complexity",
            "complexity": "high",
            "client_session_id": "agent-sync-1",
            "idempotency_key": "idem-sync-1",
        },
        direct_execute=lambda: asyncio.sleep(0, result=_ok_reply("should-not-run")),
        submit_fn=_submit,
        environ=env,
    )
    # Named complexity "high" was normalized to float before minting grant & submitting!
    assert isinstance(captured["arguments"]["complexity"], float)
    assert captured["arguments"]["complexity"] > 0.5
    # Default sync_state alias mode ("receipt") is carried in the signed delivery grant,
    # NOT written as caller arguments["response_mode"] (so agent verbosity prefs & env win).
    from src.mcp_handlers.support.param_normalization import caller_response_mode

    assert captured["arguments"].get("response_mode") in (None, "auto")
    assert caller_response_mode(captured["arguments"]) is None
    from src.services.checkin_delivery_grant import verify_delivery_grant

    verified_sync = verify_delivery_grant(
        captured["delivery_grant"], arguments=captured["arguments"], environ=env
    )
    assert verified_sync.ok and verified_sync.claims is not None
    assert verified_sync.claims.alias_response_mode == "receipt"
    assert isinstance(res, list) and isinstance(res[0], TextContent)
    body = json.loads(res[0].text)
    assert body["late"] is False
    assert "received_at" in body


@pytest.mark.asyncio
async def test_recent_tool_results_nested_defaults_match_mcp_validate_and_receipt_only_false_stripped(
    monkeypatch,
):
    """Regressions for Codex P1/P2: nested recent_tool_results submodels include full
    Pydantic defaults (matching validate_params on MCP receipt_only polls), and explicit
    receipt_only=False is stripped before BEAM submit."""
    from src.mcp_handlers.schemas.core import ProcessAgentUpdateParams
    from src.services.checkin_delivery_grant import canonical_checkin_content_digest

    env = _base_env(deadline_ms=2000)

    async def _hit(_csid: str):
        return "uuid-evidence-1"

    monkeypatch.setattr(handoff, "_lookup_session_cache_without_pg", _hit)
    loop = asyncio.get_running_loop()
    captured = {}

    def _submit(**kwargs):
        captured.update(kwargs)
        args = dict(kwargs["arguments"])
        args["delivery_grant"] = kwargs["delivery_grant"]

        def _deliver():
            delivery_ctx, err = prepare_authenticated_intake_delivery(
                tool_name="process_agent_update", arguments=args, environ=env
            )
            assert err is None and delivery_ctx is not None
            finalize_intake_delivery_reply(
                _ok_reply("cp-evidence-1"),
                delivery_ctx=delivery_ctx,
                resolved_agent_id="uuid-evidence-1",
                idempotency_key=args["idempotency_key"],
                environ=env,
            )

        loop.call_soon_threadsafe(_deliver)
        return (
            202,
            {
                "ok": True,
                "stored": True,
                "intake_id": "k-ev-1",
                "idempotency_key": kwargs["arguments"]["idempotency_key"],
                "received_at": kwargs["received_at"],
                "duplicate": False,
                "already_settled": False,
            },
            None,
        )

    raw_args = {
        "response_text": "ran tests",
        "complexity": 0.3,
        "client_session_id": "agent-ev-1",
        "idempotency_key": "idem-ev-1",
        "receipt_only": False,
        "recent_tool_results": [
            {"tool": "pytest", "summary": "tests passed", "is_bad": False}
        ],
    }
    res = await maybe_handoff_checkin(
        tool_name="process_agent_update",
        arguments=dict(raw_args),
        direct_execute=lambda: asyncio.sleep(0, result=_ok_reply("should-not-run")),
        submit_fn=_submit,
        environ=env,
    )
    assert json.loads(res[0].text)["checkpoint"]["checkpoint_id"] == "cp-evidence-1"
    # Explicit receipt_only=False was stripped before sending to BEAM.
    assert "receipt_only" not in captured["arguments"]
    # Canonical content digest of handed-off args matches MCP validate_params full model_dump()!
    mcp_validated = ProcessAgentUpdateParams.model_validate(raw_args).model_dump()
    assert canonical_checkin_content_digest(
        captured["arguments"]
    ) == canonical_checkin_content_digest(mcp_validated)


def test_prepare_delivery_defers_substrate_check_before_startup_warmup_and_rejects_null_grant(
    monkeypatch,
):
    env = _base_env()
    args = {"response_text": "x", "idempotency_key": "k-warm", "client_session_id": "s1"}
    grant, _ = mint_delivery_grant(
        agent_uuid="uuid-normal-1",
        queue_key="uuid-normal-1",
        idempotency_key="k-warm",
        arguments=args,
        proof_origin="session_cache",
        csid_transport_injected=False,
        now=1_800_000_000.0,
        environ=env,
    )
    # Before startup warmup finishes (_claims_loaded=False), prepare must NOT falsely
    # reject non-substrate check-ins as DELIVERY_GRANT_SUBSTRATE_EXCLUDED.
    monkeypatch.setattr(substrate_verification, "_claims_loaded", False)
    ctx, err = prepare_authenticated_intake_delivery(
        tool_name="process_agent_update",
        arguments={**args, "delivery_grant": grant},
        now=1_800_000_001.0,
        environ=env,
    )
    assert err is None and ctx is not None

    # Explicit delivery_grant: None must fail closed as INVALID_DELIVERY_GRANT (not Stage 0 compat).
    ctx_null, err_null = prepare_authenticated_intake_delivery(
        tool_name="process_agent_update",
        arguments={**args, "delivery_grant": None},
        now=1_800_000_001.0,
        environ=env,
    )
    assert ctx_null is None and err_null is not None
    assert json.loads(err_null[0].text)["error_code"] == "INVALID_DELIVERY_GRANT"


@pytest.mark.asyncio
async def test_verify_live_pg_agent_lifecycle_enforces_pause_archive_substrate_and_retry(
    monkeypatch,
):
    from src.services.checkin_intake_handoff import verify_live_pg_agent_lifecycle
    import src.db as db_mod

    class _FakeDB:
        def __init__(
            self,
            *,
            identity=None,
            agent_row=None,
            session_rec=None,
            exc=None,
        ):
            self._identity = identity
            self._agent_row = agent_row
            self._session_rec = session_rec
            self._exc = exc

        async def get_identity(self, _agent_uuid):
            if self._exc is not None:
                raise self._exc
            return self._identity

        async def get_agent(self, _agent_uuid):
            return self._agent_row

        async def get_session(self, _sid):
            if self._exc is not None:
                raise self._exc
            return self._session_rec

    claim_state = {"claim": None, "exc": None}

    async def _fake_fetch_claim(_agent_uuid):
        if claim_state["exc"] is not None:
            raise claim_state["exc"]
        return claim_state["claim"]

    monkeypatch.setattr(substrate_verification, "fetch_substrate_claim", _fake_fetch_claim)

    # Active non-substrate -> passes (None)
    monkeypatch.setattr(
        db_mod,
        "get_db",
        lambda: _FakeDB(
            identity=SimpleNamespace(status="active"),
            agent_row={"status": "active"},
        ),
    )
    assert await verify_live_pg_agent_lifecycle("uuid-1") is None

    # Paused -> AGENT_PAUSED
    monkeypatch.setattr(
        db_mod,
        "get_db",
        lambda: _FakeDB(
            identity=SimpleNamespace(status="active"),
            agent_row={"status": "paused"},
        ),
    )
    res = await verify_live_pg_agent_lifecycle("uuid-1")
    assert res is not None and json.loads(res[0].text)["error_code"] == "AGENT_PAUSED"

    # Archived -> AGENT_ARCHIVED
    monkeypatch.setattr(
        db_mod,
        "get_db",
        lambda: _FakeDB(
            identity=SimpleNamespace(status="archived"),
            agent_row={"status": "archived"},
        ),
    )
    res = await verify_live_pg_agent_lifecycle("uuid-1")
    assert res is not None and json.loads(res[0].text)["error_code"] == "AGENT_ARCHIVED"

    # Deleted / missing row -> AGENT_DELETED
    monkeypatch.setattr(db_mod, "get_db", lambda: _FakeDB(identity=None, agent_row=None))
    res = await verify_live_pg_agent_lifecycle("uuid-1")
    assert res is not None and json.loads(res[0].text)["error_code"] == "AGENT_DELETED"

    # Substrate claimed -> DELIVERY_GRANT_SUBSTRATE_EXCLUDED
    claim_state["claim"] = SimpleNamespace(agent_id="uuid-1")
    monkeypatch.setattr(
        db_mod,
        "get_db",
        lambda: _FakeDB(
            identity=SimpleNamespace(status="active"),
            agent_row={"status": "active"},
        ),
    )
    res = await verify_live_pg_agent_lifecycle("uuid-1")
    assert res is not None and json.loads(res[0].text)["error_code"] == "DELIVERY_GRANT_SUBSTRATE_EXCLUDED"
    claim_state["claim"] = None

    # PG unreachable -> retryable REGISTRY_UNAVAILABLE (NEVER accepts on grant alone!)
    claim_state["exc"] = ConnectionError("pg down")
    res = await verify_live_pg_agent_lifecycle("uuid-1")
    assert res is not None
    err = json.loads(res[0].text)
    assert err["error_code"] == "REGISTRY_UNAVAILABLE"
    assert is_terminal_delivery_reply(err) is False
    claim_state["exc"] = None

    # Live PG core.sessions revocation for non-keyed session -> AUTHENTICATION_FAILED!
    monkeypatch.setattr(
        db_mod,
        "get_db",
        lambda: _FakeDB(
            identity=SimpleNamespace(status="active"),
            agent_row={"status": "active"},
            session_rec=SimpleNamespace(agent_id="uuid-1", is_active=False, expires_at=None),
        ),
    )
    res_revoked = await verify_live_pg_agent_lifecycle(
        "uuid-1", arguments={"client_session_id": "mcp-non-keyed-session-1"}
    )
    assert res_revoked is not None
    assert json.loads(res_revoked[0].text)["error_code"] == "AUTHENTICATION_FAILED"


def test_rest_http_call_tool_rejects_untrusted_delivery_grant_and_validates_authenticated_delivery(
    monkeypatch,
):
    from starlette.applications import Starlette
    from starlette.routing import Route
    from starlette.testclient import TestClient

    from src.http_routes import access, tools
    from src.mcp_handlers.context import (
        get_csid_transport_injected,
        update_context_agent_id,
    )

    monkeypatch.setenv("LEASE_PLANE_BEARER_TOKEN", "beam-internal-secret")
    monkeypatch.setenv(GRANT_SECRET_ENV, "grant-signing-secret-0123456789")
    monkeypatch.setenv(HANDOFF_ENABLED_ENV, "0")
    monkeypatch.setattr(access, "_check_http_auth", lambda *a, **kw: True)

    async def _fake_inject(request, arguments, tool_name=None):
        return arguments.get("client_session_id") or "sess-1"

    monkeypatch.setattr(tools, "_inject_http_client_session", _fake_inject)

    resolved_target = {"uuid": "uuid-real-1"}

    async def _fake_resolve(tool_name, arguments, signals):
        update_context_agent_id(resolved_target["uuid"])

    monkeypatch.setattr(access, "_resolve_http_bound_agent", _fake_resolve)

    observed_injected: list[bool] = []

    async def _fake_execute(tool_name, arguments):
        observed_injected.append(get_csid_transport_injected())
        assert "delivery_grant" not in arguments
        return _ok_reply("cp-rest-1")

    monkeypatch.setattr(tools, "execute_http_tool", _fake_execute)

    async def _fake_live_pg_ok(_uuid: str, **_kwargs):
        return None

    monkeypatch.setattr(handoff, "verify_live_pg_agent_lifecycle", _fake_live_pg_ok)

    async def _endpoint(request):
        request.state._http_api_mcp_server_name = "governance"
        return await tools.http_call_tool(request)

    app = Starlette(routes=[Route("/v1/tools/call", _endpoint, methods=["POST"])])
    client = TestClient(app)

    args = {
        "response_text": "rest delivery",
        "complexity": 0.3,
        "client_session_id": "sess-1",
        "idempotency_key": "k-rest-1",
    }
    grant, _ = mint_delivery_grant(
        agent_uuid="uuid-real-1",
        queue_key="uuid-real-1",
        idempotency_key="k-rest-1",
        arguments=args,
        proof_origin="session_cache",
        csid_transport_injected=True,
    )

    # 1. Untrusted caller supplying delivery_grant (no internal intake bearer) -> 403 fail-closed.
    r_untrusted = client.post(
        "/v1/tools/call",
        json={"name": "process_agent_update", "arguments": {**args, "delivery_grant": grant}},
    )
    assert r_untrusted.status_code == 403
    assert r_untrusted.json()["error_code"] == "DELIVERY_GRANT_FORBIDDEN"

    # 2. Untrusted caller supplying internal header with wrong bearer -> 403 fail-closed.
    r_wrong_bearer = client.post(
        "/v1/tools/call",
        headers={
            INTERNAL_INTAKE_HEADER: "1",
            INTERNAL_INTAKE_BEARER_HEADER: "wrong-token",
        },
        json={"name": "process_agent_update", "arguments": args},
    )
    assert r_wrong_bearer.status_code == 403
    assert r_wrong_bearer.json()["error_code"] == "DELIVERY_GRANT_FORBIDDEN"

    # 3. Authenticated internal intake with valid grant -> succeeds, strips grant,
    #    restores csid_transport_injected=True, and annotates §7.1 fields.
    r_ok = client.post(
        "/v1/tools/call",
        headers={
            INTERNAL_INTAKE_HEADER: "1",
            INTERNAL_INTAKE_BEARER_HEADER: "beam-internal-secret",
        },
        json={"name": "process_agent_update", "arguments": {**args, "delivery_grant": grant}},
    )
    assert r_ok.status_code == 200
    body = r_ok.json()["result"]
    assert body["checkpoint"]["checkpoint_id"] == "cp-rest-1"
    assert body["late"] is False
    assert "received_at" in body and isinstance(body["intake_delay_ms"], int)
    assert observed_injected == [True]

    # 4. Authenticated internal intake where live PG identity disagrees with grant -> refused!
    resolved_target["uuid"] = "uuid-DIFFERENT"
    r_mismatch = client.post(
        "/v1/tools/call",
        headers={
            INTERNAL_INTAKE_HEADER: "1",
            INTERNAL_INTAKE_BEARER_HEADER: "beam-internal-secret",
        },
        json={"name": "process_agent_update", "arguments": {**args, "delivery_grant": grant}},
    )
    assert r_mismatch.status_code == 200
    assert r_mismatch.json()["result"]["error_code"] == "DELIVERY_GRANT_IDENTITY_MISMATCH"

    # 5. Authenticated internal intake with expired grant -> HTTP 200 with DELIVERY_GRANT_EXPIRED!
    expired_grant, _ = mint_delivery_grant(
        agent_uuid="uuid-real-1",
        queue_key="uuid-real-1",
        idempotency_key="k-rest-1",
        arguments=args,
        proof_origin="session_cache",
        csid_transport_injected=False,
        ttl_seconds=1,
        now=1_000_000_000.0,
    )
    resolved_target["uuid"] = "uuid-real-1"
    r_expired = client.post(
        "/v1/tools/call",
        headers={
            INTERNAL_INTAKE_HEADER: "1",
            INTERNAL_INTAKE_BEARER_HEADER: "beam-internal-secret",
        },
        json={
            "name": "process_agent_update",
            "arguments": {**args, "delivery_grant": expired_grant},
        },
    )
    assert r_expired.status_code == 200
    exp_res = r_expired.json()["result"]
    assert exp_res["error_code"] == "DELIVERY_GRANT_EXPIRED"
    assert exp_res["error_category"] == "authorization_error"

    # 6. Signed client_fingerprint in grant is restored on SessionSignals before
    #    _resolve_http_bound_agent (supports UNITARES_SESSION_FINGERPRINT_CHECK=strict).
    seen_fingerprints: list[str | None] = []

    async def _capturing_resolve(tool_name, arguments, signals):
        seen_fingerprints.append(signals.ip_ua_fingerprint)
        update_context_agent_id("uuid-real-1")

    monkeypatch.setattr(access, "_resolve_http_bound_agent", _capturing_resolve)
    fp_grant, _ = mint_delivery_grant(
        agent_uuid="uuid-real-1",
        queue_key="uuid-real-1",
        idempotency_key="k-rest-1",
        arguments=args,
        proof_origin="session_cache",
        csid_transport_injected=False,
        client_fingerprint="192.168.1.42:9a8b7c",
    )
    r_fp = client.post(
        "/v1/tools/call",
        headers={
            INTERNAL_INTAKE_HEADER: "1",
            INTERNAL_INTAKE_BEARER_HEADER: "beam-internal-secret",
        },
        json={"name": "process_agent_update", "arguments": {**args, "delivery_grant": fp_grant}},
    )
    assert r_fp.status_code == 200
    assert seen_fingerprints == ["192.168.1.42:9a8b7c"]

    # 7. Transient pg_lookup_exception when resolving identity during delivery returns
    #    retryable REGISTRY_UNAVAILABLE instead of terminal AUTHENTICATION_FAILED.
    from src.mcp_handlers.context import set_unbound_resolution

    async def _transient_unbound_resolve(tool_name, arguments, signals):
        set_unbound_resolution(
            {
                "error": "session_resolve_miss",
                "reason": "pg_lookup_exception",
                "caller_sent_session_id": True,
            }
        )

    monkeypatch.setattr(access, "_resolve_http_bound_agent", _transient_unbound_resolve)
    r_transient = client.post(
        "/v1/tools/call",
        headers={
            INTERNAL_INTAKE_HEADER: "1",
            INTERNAL_INTAKE_BEARER_HEADER: "beam-internal-secret",
        },
        json={"name": "process_agent_update", "arguments": {**args, "delivery_grant": fp_grant}},
    )
    assert r_transient.status_code == 200
    transient_res = r_transient.json()["result"]
    assert transient_res["error_code"] == "REGISTRY_UNAVAILABLE"
    assert is_terminal_delivery_reply(transient_res) is False


@pytest.mark.asyncio
async def test_concurrent_same_key_conflicting_content_never_cross_resolves_and_409_wins(
    monkeypatch,
):
    """Regression for Codex P1: waiters key on (agent_uuid, idempotency_key, content_digest)
    and HTTP 409 key_conflict takes precedence over any waiter state."""
    env = _base_env(deadline_ms=2000)

    async def _hit(_csid: str):
        return "uuid-conflict-1"

    monkeypatch.setattr(handoff, "_lookup_session_cache_without_pg", _hit)
    loop = asyncio.get_running_loop()

    first_args = {
        "response_text": "content A",
        "complexity": 0.3,
        "client_session_id": "agent-c1",
        "idempotency_key": "shared-k",
    }
    first_grant, first_claims = mint_delivery_grant(
        agent_uuid="uuid-conflict-1",
        queue_key="uuid-conflict-1",
        idempotency_key="shared-k",
        arguments=first_args,
        proof_origin="session_cache",
        csid_transport_injected=False,
        environ=env,
    )

    def _submit_conflict(**kwargs):
        # While conflicting content B is submitting, content A finishes delivery!
        delivery_ctx = IntakeDeliveryContext(claims=first_claims, receipt_only=False)
        loop.call_soon_threadsafe(
            lambda: finalize_intake_delivery_reply(
                _ok_reply("cp-content-A"),
                delivery_ctx=delivery_ctx,
                resolved_agent_id="uuid-conflict-1",
                idempotency_key="shared-k",
                environ=env,
            )
        )
        return 409, {"ok": False, "error": "key_conflict"}, None

    res_b = await maybe_handoff_checkin(
        tool_name="process_agent_update",
        arguments={
            "response_text": "content B DIFFERENT",
            "complexity": 0.9,
            "client_session_id": "agent-c1",
            "idempotency_key": "shared-k",
        },
        direct_execute=lambda: asyncio.sleep(0, result=_ok_reply("should-not-run")),
        submit_fn=_submit_conflict,
        environ=env,
    )
    body_b = json.loads(res_b[0].text)
    assert body_b["error_code"] == "CHECKPOINT_KEY_CONFLICT"
    assert body_b.get("checkpoint") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_receipt_only", [True, "true", 1, 0, "false"])
async def test_non_false_receipt_only_always_bypasses_handoff_without_stripping(
    monkeypatch, bad_receipt_only
):
    """Regression for Codex P1: truthy/non-bool receipt_only ('true', 1, 0, 'false')
    must never be stripped into a normal check-in write."""
    env = _base_env(deadline_ms=2000)

    async def _hit(_csid: str):
        return "uuid-ro-1"

    monkeypatch.setattr(handoff, "_lookup_session_cache_without_pg", _hit)
    submit_called = False

    def _submit(**_kwargs):
        nonlocal submit_called
        submit_called = True
        raise AssertionError("submit_fn must not be called for non-False receipt_only")

    seen_direct_args: dict = {}

    async def _direct():
        seen_direct_args.update(args)
        return _ok_reply("direct-ro")

    args = {
        "response_text": "lookup probe",
        "client_session_id": "agent-ro-1",
        "idempotency_key": "k-ro-1",
        "receipt_only": bad_receipt_only,
    }
    res = await maybe_handoff_checkin(
        tool_name="process_agent_update",
        arguments=args,
        direct_execute=_direct,
        submit_fn=_submit,
        environ=env,
    )
    assert submit_called is False
    assert seen_direct_args["receipt_only"] == bad_receipt_only
    assert json.loads(res[0].text)["checkpoint"]["checkpoint_id"] == "direct-ro"


@pytest.mark.asyncio
async def test_rest_direct_process_agent_update_preserves_unexpanded_recent_tool_results_and_strict_bools(
    monkeypatch,
):
    """Regression for Codex P1: direct REST process_agent_update skips validate_params,
    so hand-off keeps unexpanded recent_tool_results matching REST receipt_only=True
    and REST direct fallback, and routes non-bool include_assessment_result direct."""
    from src.services.checkin_delivery_grant import canonical_checkin_content_digest

    env = _base_env(deadline_ms=2000)

    async def _hit(_csid: str):
        return "uuid-rest-ev-1"

    monkeypatch.setattr(handoff, "_lookup_session_cache_without_pg", _hit)
    loop = asyncio.get_running_loop()
    captured = {}

    def _submit(**kwargs):
        captured.update(kwargs)
        args = dict(kwargs["arguments"])
        args["delivery_grant"] = kwargs["delivery_grant"]

        def _deliver():
            delivery_ctx, err = prepare_authenticated_intake_delivery(
                tool_name="process_agent_update", arguments=args, environ=env
            )
            assert err is None and delivery_ctx is not None
            finalize_intake_delivery_reply(
                _ok_reply("cp-rest-ev-1"),
                delivery_ctx=delivery_ctx,
                resolved_agent_id="uuid-rest-ev-1",
                idempotency_key=args["idempotency_key"],
                environ=env,
            )

        loop.call_soon_threadsafe(_deliver)
        return (
            202,
            {
                "ok": True,
                "stored": True,
                "intake_id": "k-rest-ev-1",
                "idempotency_key": kwargs["arguments"]["idempotency_key"],
                "received_at": kwargs["received_at"],
                "duplicate": False,
                "already_settled": False,
            },
            None,
        )

    raw_rest_args = {
        "response_text": "ran tests on REST",
        "complexity": 0.3,
        "client_session_id": "agent-rest-ev-1",
        "idempotency_key": "idem-rest-ev-1",
        "recent_tool_results": [
            {"tool": "pytest", "summary": "tests passed", "is_bad": False}
        ],
    }
    res = await maybe_handoff_checkin(
        tool_name="process_agent_update",
        arguments=dict(raw_rest_args),
        direct_execute=lambda: asyncio.sleep(0, result=_ok_reply("should-not-run")),
        uses_pydantic_validation=False,
        submit_fn=_submit,
        environ=env,
    )
    assert json.loads(res[0].text)["checkpoint"]["checkpoint_id"] == "cp-rest-ev-1"
    # Raw unexpanded dict shape preserved so direct REST receipt_only=True matches!
    assert captured["arguments"]["recent_tool_results"] == raw_rest_args["recent_tool_results"]
    assert canonical_checkin_content_digest(
        captured["arguments"]
    ) == canonical_checkin_content_digest(raw_rest_args)

    # Non-bool include_assessment_result on direct REST routes straight to phases.py INVALID_PARAM.
    submit_called = False

    def _fail_submit(**_kwargs):
        nonlocal submit_called
        submit_called = True
        raise AssertionError("must not submit invalid REST include_assessment_result")

    res_bad = await maybe_handoff_checkin(
        tool_name="process_agent_update",
        arguments={**raw_rest_args, "include_assessment_result": "true"},
        direct_execute=lambda: asyncio.sleep(0, result=_ok_reply("direct-invalid-param")),
        uses_pydantic_validation=False,
        submit_fn=_fail_submit,
        environ=env,
    )
    assert submit_called is False
    assert json.loads(res_bad[0].text)["checkpoint"]["checkpoint_id"] == "direct-invalid-param"


def test_http_call_tool_wires_uses_pydantic_validation_per_tool(monkeypatch):
    """REST process_agent_update sets uses_pydantic_validation=False (direct handler),
    whereas REST sync_state sets uses_pydantic_validation=True (dispatch_tool fallback)."""
    from starlette.applications import Starlette
    from starlette.routing import Route
    from starlette.testclient import TestClient

    from src.http_routes import access, tools

    monkeypatch.setenv(HANDOFF_ENABLED_ENV, "1")
    monkeypatch.setattr(access, "_check_http_auth", lambda *a, **kw: True)

    async def _fake_inject(request, arguments, tool_name=None):
        return arguments.get("client_session_id") or "sess-wire-1"

    monkeypatch.setattr(tools, "_inject_http_client_session", _fake_inject)

    seen_flags: list[tuple[str, bool]] = []

    async def _spy_handoff(*, tool_name, uses_pydantic_validation, direct_execute, **_kwargs):
        seen_flags.append((tool_name, uses_pydantic_validation))
        return _ok_reply(f"spy-{tool_name}")

    monkeypatch.setattr(handoff, "maybe_handoff_checkin", _spy_handoff)

    async def _endpoint(request):
        request.state._http_api_mcp_server_name = "governance"
        return await tools.http_call_tool(request)

    app = Starlette(routes=[Route("/v1/tools/call", _endpoint, methods=["POST"])])
    client = TestClient(app)

    r1 = client.post(
        "/v1/tools/call",
        json={
            "name": "process_agent_update",
            "arguments": {"response_text": "a", "client_session_id": "sess-wire-1"},
        },
    )
    r2 = client.post(
        "/v1/tools/call",
        json={
            "name": "sync_state",
            "arguments": {"response_text": "b", "client_session_id": "sess-wire-1"},
        },
    )
    assert r1.status_code == 200 and r2.status_code == 200
    assert seen_flags == [("process_agent_update", False), ("sync_state", True)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "backpressure_body",
    [
        {"ok": False, "error": "intake_draining", "queue_has_pending": True},
        {"ok": False, "error": "intake_full", "queue_has_pending": True},
        # Missing queue_has_pending fails closed to protect §4.4 FIFO order.
        {"ok": False, "error": "intake_draining"},
        {"ok": False, "error": "intake_full"},
    ],
)
async def test_draining_or_full_with_pending_items_refuses_out_of_order_direct_bypass(
    monkeypatch, backpressure_body
):
    """Regression for Codex P1 (§4.4): never bypass directly to PG ahead of queued items."""
    async def _hit(_csid: str):
        return "uuid-order-1"

    monkeypatch.setattr(handoff, "_lookup_session_cache_without_pg", _hit)
    direct_called = False

    async def _direct():
        nonlocal direct_called
        direct_called = True
        return _ok_reply("should-not-bypass")

    res = await maybe_handoff_checkin(
        tool_name="process_agent_update",
        arguments={"response_text": "report B", "client_session_id": "agent-order-1"},
        direct_execute=_direct,
        submit_fn=lambda **_kw: (503, backpressure_body, None),
        environ=_base_env(deadline_ms=100),
    )
    assert direct_called is False
    body = json.loads(res[0].text)
    assert body["error_code"] == "CHECKIN_INTAKE_BACKPRESSURE"
    assert body["error_category"] == "dependency_error"


@pytest.mark.asyncio
async def test_mcp_handoff_enforces_rate_limit_and_releases_on_direct_fallback(monkeypatch):
    """Regression for Codex P1: MCP/dispatch_tool hand-off enforces per-identity rate limits
    before BEAM submit and refunds the charge on fallback so _run_pipeline does not double-charge."""
    from src.rate_limiter import RateLimiter

    limiter = RateLimiter(max_requests_per_minute=2, max_requests_per_hour=100)
    monkeypatch.setattr("src.rate_limiter.get_rate_limiter", lambda: limiter)

    async def _hit(_csid: str):
        return "uuid-rl-1"

    monkeypatch.setattr(handoff, "_lookup_session_cache_without_pg", _hit)
    env = _base_env(deadline_ms=100)
    loop = asyncio.get_running_loop()
    submit_count = 0

    def _submit_ok(**kwargs):
        nonlocal submit_count
        submit_count += 1
        args = dict(kwargs["arguments"])
        args["delivery_grant"] = kwargs["delivery_grant"]

        def _deliver():
            delivery_ctx, err = prepare_authenticated_intake_delivery(
                tool_name="process_agent_update", arguments=args, environ=env
            )
            assert err is None and delivery_ctx is not None
            finalize_intake_delivery_reply(
                _ok_reply(f"cp-rl-{submit_count}"),
                delivery_ctx=delivery_ctx,
                resolved_agent_id="uuid-rl-1",
                idempotency_key=args["idempotency_key"],
                environ=env,
            )

        loop.call_soon_threadsafe(_deliver)
        return (
            202,
            {
                "ok": True,
                "stored": True,
                "intake_id": f"k-rl-{submit_count}",
                "idempotency_key": args["idempotency_key"],
                "received_at": kwargs["received_at"],
                "duplicate": False,
                "already_settled": False,
            },
            None,
        )

    # First 2 calls succeed (consuming the 2/min budget); 3rd is rate-limited before BEAM submit!
    for i in range(2):
        r = await maybe_handoff_checkin(
            tool_name="process_agent_update",
            arguments={"response_text": f"rl {i}", "client_session_id": "agent-rl-1"},
            direct_execute=lambda: asyncio.sleep(0, result=_ok_reply("direct")),
            enforce_rate_limit=True,
            submit_fn=_submit_ok,
            environ=env,
        )
        assert json.loads(r[0].text)["checkpoint"]["checkpoint_id"].startswith("cp-rl-")

    r3 = await maybe_handoff_checkin(
        tool_name="process_agent_update",
        arguments={"response_text": "rl 3", "client_session_id": "agent-rl-1"},
        direct_execute=lambda: asyncio.sleep(0, result=_ok_reply("direct")),
        enforce_rate_limit=True,
        submit_fn=_submit_ok,
        environ=env,
    )
    assert submit_count == 2
    assert json.loads(r3[0].text)["error_code"] == "RATE_LIMIT_EXCEEDED"

    # Fallback on BEAM connection error refunds the pre-charge so direct_execute isn't double-charged.
    limiter.reset("uuid-rl-1")
    r_fb = await maybe_handoff_checkin(
        tool_name="process_agent_update",
        arguments={"response_text": "rl fb", "client_session_id": "agent-rl-1"},
        direct_execute=lambda: asyncio.sleep(0, result=_ok_reply("direct-fb")),
        enforce_rate_limit=True,
        submit_fn=lambda **_kw: (None, None, "ConnectionRefusedError"),
        environ=env,
    )
    assert json.loads(r_fb[0].text)["checkpoint"]["checkpoint_id"] == "direct-fb"
    assert limiter.get_stats("uuid-rl-1")["requests_last_minute"] == 0


@pytest.mark.asyncio
async def test_non_agent_explicit_csid_with_model_user_agent_falls_back_to_prevent_bleed(
    monkeypatch,
):
    """Regression for Grok 4.7 P1: non-agent- explicit CSID with a model-family User-Agent
    or model_type must NOT bind to the unscoped Redis key (prevents cross-model bleed)."""
    from src.mcp_handlers.context import SessionSignals

    looked_up: list[str] = []

    async def _hit(csid: str):
        looked_up.append(csid)
        return "uuid-unscoped-agent-A"

    monkeypatch.setattr(handoff, "_lookup_session_cache_without_pg", _hit)

    # 1. Non-agent CSID + Claude User-Agent (no model_type arg) -> must return None!
    res_ua = await resolve_caller_without_pg(
        {"client_session_id": "team-bot-1"},
        signals=SessionSignals(transport="mcp", user_agent="Claude-Desktop/1.0"),
    )
    assert res_ua is None
    assert looked_up == []

    # 2. Non-agent CSID + model_type="claude-sonnet-4" (normalizes to "claude") -> must return None!
    res_mt = await resolve_caller_without_pg(
        {"client_session_id": "team-bot-1", "model_type": "claude-sonnet-4"},
        signals=SessionSignals(transport="mcp"),
    )
    assert res_mt is None
    assert looked_up == []

    # 3. Already-scoped non-agent CSID ("team-bot-1:claude") + Claude UA -> safe!
    res_scoped = await resolve_caller_without_pg(
        {"client_session_id": "team-bot-1:claude"},
        signals=SessionSignals(transport="mcp", user_agent="Claude-Desktop/1.0"),
    )
    assert res_scoped == ("uuid-unscoped-agent-A", "session_cache", "team-bot-1:claude")

    # 4. Standard agent-* CSID + Claude UA -> never scoped, always eligible!
    looked_up.clear()
    res_agent = await resolve_caller_without_pg(
        {"client_session_id": "agent-12345-xyz"},
        signals=SessionSignals(transport="mcp", user_agent="Claude-Desktop/1.0"),
    )
    assert res_agent == ("uuid-unscoped-agent-A", "session_cache", "agent-12345-xyz")


def test_sync_state_alias_response_mode_preserves_agent_pref_and_env_precedence(monkeypatch):
    """Regression for Codex P2: signed alias_response_mode='receipt' populates
    ALIAS_RESPONSE_MODE_KEY rather than response_mode so agent verbosity prefs and
    UNITARES_PROCESS_UPDATE_RESPONSE_MODE still take precedence."""
    from types import SimpleNamespace
    from src.mcp_handlers.response_formatter import resolve_checkin_response_mode
    from src.mcp_handlers.support.param_normalization import ALIAS_RESPONSE_MODE_KEY

    env = _base_env()
    args = {
        "response_text": "sync state check",
        "client_session_id": "agent-pref-1",
        "idempotency_key": "k-pref-1",
    }
    grant, _ = mint_delivery_grant(
        agent_uuid="uuid-pref-1",
        queue_key="uuid-pref-1",
        idempotency_key="k-pref-1",
        arguments=args,
        proof_origin="session_cache",
        csid_transport_injected=False,
        alias_response_mode="receipt",
        environ=env,
    )
    ctx, err = prepare_authenticated_intake_delivery(
        tool_name="process_agent_update",
        arguments={**args, "delivery_grant": grant},
        environ=env,
    )
    assert err is None and ctx is not None and ctx.claims is not None
    assert ctx.claims.alias_response_mode == "receipt"

    delivered_args = dict(args)
    delivered_args["response_mode"] = "auto"
    delivered_args[ALIAS_RESPONSE_MODE_KEY] = ctx.claims.alias_response_mode
    sample_payload = {"status": "healthy", "decision": {"action": "proceed"}}

    # Default (no agent pref, no env var) -> falls back to sync_state alias default "receipt".
    monkeypatch.delenv("UNITARES_PROCESS_UPDATE_RESPONSE_MODE", raising=False)
    assert resolve_checkin_response_mode(delivered_args, sample_payload) == "receipt"

    # Agent verbosity preference ("full") beats alias default!
    meta_full = SimpleNamespace(preferences={"verbosity": "full"})
    assert resolve_checkin_response_mode(delivered_args, sample_payload, meta=meta_full) == "full"

    # Server env override ("full") beats alias default!
    monkeypatch.setenv("UNITARES_PROCESS_UPDATE_RESPONSE_MODE", "full")
    assert resolve_checkin_response_mode(delivered_args, sample_payload) == "full"


@pytest.mark.asyncio
async def test_pre_db_session_lookup_never_calls_pg_primary_session_cache_get(monkeypatch):
    """Regression for cross-PR #3760 blocker: _lookup_session_cache_without_pg must NEVER
    call SessionCache.get() (which #3760 routes to PostgreSQL first with 0.75s timeout).
    Verifies L1 get_session_identities(), #3760 L1 helpers, Redis-only peek, and tombstone filtering."""
    from src.cache import session_cache as session_cache_mod
    from src.mcp_handlers.identity import shared as identity_shared

    pg_get_called = False

    class _PgPrimaryCache:
        async def get(self, _session_id: str, **_kwargs):
            nonlocal pg_get_called
            pg_get_called = True
            raise AssertionError("SessionCache.get() must NEVER be called during pre-DB hand-off")

        async def get_redis_only(self, session_id: str, *, timeout: float = 0.5):
            if session_id == "agent-redis-only-1":
                return {"agent_id": "uuid-from-redis-only"}
            if session_id == "agent-tombstone-1":
                return {
                    "agent_id": "00000000-0000-0000-0000-000000000000",
                    "tombstone": True,
                }
            return None

    monkeypatch.setattr("src.cache.get_session_cache", lambda: _PgPrimaryCache())

    l1_identities: dict = {
        "agent-l1-1": {"agent_uuid": "uuid-from-l1", "bound_agent_id": "uuid-from-l1"},
    }
    monkeypatch.setattr(identity_shared, "get_session_identities", lambda: l1_identities)
    monkeypatch.setattr(
        session_cache_mod,
        "get_in_memory_fallback",
        lambda sid: {"agent_id": "uuid-from-fallback"} if sid == "agent-fb-1" else None,
        raising=False,
    )
    monkeypatch.setattr(
        session_cache_mod,
        "get_observed_pg_binding",
        lambda sid: ("uuid-from-observed", None) if sid == "agent-obs-1" else None,
        raising=False,
    )

    assert await handoff._lookup_session_cache_without_pg("agent-l1-1") == "uuid-from-l1"
    assert await handoff._lookup_session_cache_without_pg("agent-fb-1") == "uuid-from-fallback"
    assert await handoff._lookup_session_cache_without_pg("agent-obs-1") == "uuid-from-observed"
    assert await handoff._lookup_session_cache_without_pg("agent-redis-only-1") == "uuid-from-redis-only"
    assert await handoff._lookup_session_cache_without_pg("agent-tombstone-1") is None
    assert await handoff._lookup_session_cache_without_pg("agent-cold-miss") is None
    assert pg_get_called is False


def test_delivery_restores_original_caller_transport_provenance_for_s22_without_beam_leakage(
    monkeypatch,
):
    """Regression for cross-PR finding (phases.py:1079): delivery restores the Python-signed
    original caller transport provenance before phases.py builds S22 runtime_provenance,
    clears BEAM's localhost HTTP transport/UA/headers, and keeps caller UA off identity resolution."""
    from starlette.applications import Starlette
    from starlette.routing import Route
    from starlette.testclient import TestClient

    from src.http_routes import access, tools
    from src.mcp_handlers.context import (
        SessionSignals,
        get_session_signals,
        update_context_agent_id,
    )
    from src.provenance_context import build_s22_write_context
    from src.services.checkin_delivery_grant import (
        extract_transport_provenance,
        verify_delivery_grant,
    )

    monkeypatch.setenv("LEASE_PLANE_BEARER_TOKEN", "beam-internal-secret")
    monkeypatch.setenv(GRANT_SECRET_ENV, "grant-signing-secret-0123456789")
    monkeypatch.setenv(HANDOFF_ENABLED_ENV, "0")
    monkeypatch.setattr(access, "_check_http_auth", lambda *a, **kw: True)

    async def _fake_inject(request, arguments, tool_name=None):
        return arguments.get("client_session_id") or "mcp:sess-prov-1"

    monkeypatch.setattr(tools, "_inject_http_client_session", _fake_inject)

    identity_seen_signals: list[SessionSignals] = []

    async def _capturing_resolve(tool_name, arguments, signals):
        identity_seen_signals.append(signals)
        update_context_agent_id("uuid-prov-1")

    monkeypatch.setattr(access, "_resolve_http_bound_agent", _capturing_resolve)

    async def _fake_live_pg_ok(_uuid: str, **_kwargs):
        return None

    monkeypatch.setattr(handoff, "verify_live_pg_agent_lifecycle", _fake_live_pg_ok)

    built_s22: list[dict] = []

    async def _capturing_execute(tool_name, arguments):
        # Simulate phases.py:1079 calling build_s22_write_context with runtime provenance!
        assert "client_hint" not in arguments  # BEAM's UA must not mutate delivered args!
        s22 = build_s22_write_context(
            arguments,
            context_source="process_agent_update",
            default_governance_mode="explicit",
            include_runtime_provenance=True,
        )
        built_s22.append(s22)
        assert get_session_signals().transport == "mcp"
        return _ok_reply("cp-prov-1")

    monkeypatch.setattr(tools, "execute_http_tool", _capturing_execute)

    async def _endpoint(request):
        request.state._http_api_mcp_server_name = "governance"
        return await tools.http_call_tool(request)

    app = Starlette(routes=[Route("/v1/tools/call", _endpoint, methods=["POST"])])
    client = TestClient(app)

    orig_signals = SessionSignals(
        transport="mcp",
        ip_ua_fingerprint="10.0.0.5:abc123",
        user_agent="claude-code/2.1.0",
        client_hint="claude_code",
        reported_model="claude-sonnet-4",
        model_provider="anthropic",
        model_provenance_source="harness_reported",
        reported_harness_type="claude_code",
        harness_version="2.1.0",
        harness_provenance_source="harness_reported",
        adapter_type="mcp",
        adapter_version="1.4.0",
        # Privilege/secret fields MUST NEVER enter the delivery grant:
        unitares_operator_token="super-secret-operator-token",
        diagnostic_reader=True,
        same_machine=True,
    )
    tp = extract_transport_provenance(orig_signals)
    assert tp is not None
    assert "unitares_operator_token" not in tp
    assert "diagnostic_reader" not in tp
    assert "same_machine" not in tp

    args = {
        "response_text": "mcp check-in delivered via beam",
        "complexity": 0.4,
        "client_session_id": "mcp:sess-prov-1",
        "idempotency_key": "k-prov-1",
    }
    grant, _ = mint_delivery_grant(
        agent_uuid="uuid-prov-1",
        queue_key="uuid-prov-1",
        idempotency_key="k-prov-1",
        arguments=args,
        proof_origin="session_cache",
        csid_transport_injected=False,
        client_fingerprint=orig_signals.ip_ua_fingerprint,
        transport_provenance=tp,
    )
    assert "super-secret-operator-token" not in grant

    # BEAM delivers over localhost HTTP with BEAM's own User-Agent and spoofed headers.
    r = client.post(
        "/v1/tools/call",
        headers={
            INTERNAL_INTAKE_HEADER: "1",
            INTERNAL_INTAKE_BEARER_HEADER: "beam-internal-secret",
            "User-Agent": "Elixir-Mint/1.0 cursor/9.9.9",
            "X-Unitares-Model": "beam-leaked-model",
            "X-Unitares-Harness-Type": "beam-leaked-harness",
        },
        json={"name": "process_agent_update", "arguments": {**args, "delivery_grant": grant}},
    )
    assert r.status_code == 200
    assert r.json()["result"]["checkpoint"]["checkpoint_id"] == "cp-prov-1"

    # Identity resolution saw original fingerprint and scrubbed UA (no double-scoping of mcp:*!).
    assert len(identity_seen_signals) == 1
    assert identity_seen_signals[0].ip_ua_fingerprint == "10.0.0.5:abc123"
    assert identity_seen_signals[0].user_agent is None

    # phases.py:1079 built S22 provenance from the original MCP caller, NOT BEAM's REST transport!
    assert len(built_s22) == 1
    s22 = built_s22[0]
    assert s22["transport"] == "mcp"
    assert s22["model"] == "claude-sonnet-4"
    assert s22["model_provider"] == "anthropic"
    assert s22["harness_type"] == "claude_code"
    assert s22["harness_version"] == "2.1.0"
    rp = s22["runtime_provenance"]
    assert rp["model"]["identifier"] == "claude-sonnet-4"
    assert rp["model"]["exact"] is True
    assert rp["harness"]["type"] == "claude_code"
    assert rp["adapter"]["type"] == "mcp"
    assert rp["adapter"]["version"] == "1.4.0"

    # Defense-in-depth: grant carrying transport="uds" is refused at delivery.
    uds_grant, _ = mint_delivery_grant(
        agent_uuid="uuid-prov-1",
        queue_key="uuid-prov-1",
        idempotency_key="k-prov-1",
        arguments=args,
        proof_origin="session_cache",
        csid_transport_injected=False,
        transport_provenance={"transport": "uds"},
    )
    r_uds = client.post(
        "/v1/tools/call",
        headers={
            INTERNAL_INTAKE_HEADER: "1",
            INTERNAL_INTAKE_BEARER_HEADER: "beam-internal-secret",
        },
        json={"name": "process_agent_update", "arguments": {**args, "delivery_grant": uds_grant}},
    )
    assert r_uds.status_code == 200
    assert r_uds.json()["result"]["error_code"] == "DELIVERY_GRANT_SUBSTRATE_EXCLUDED"

    # Grant verification rejects unknown/privileged keys in transport_provenance.
    with pytest.raises(ValueError):
        mint_delivery_grant(
            agent_uuid="uuid-prov-1",
            queue_key="uuid-prov-1",
            idempotency_key="k-prov-1",
            arguments=args,
            proof_origin="session_cache",
            csid_transport_injected=False,
            transport_provenance={"diagnostic_reader": "true"},
        )
    assert verify_delivery_grant(grant, arguments=args).ok is True


@pytest.mark.asyncio
async def test_header_derived_mcp_and_x_session_with_model_type_falls_back_to_prevent_delivery_rescoping(
    monkeypatch,
):
    """Regression for Codex P1: header-derived non-agent session keys (Mcp-Session-Id,
    X-Session-ID) must not be converted into explicit client_session_id when model_type
    would cause derive_session_key (session.py:1261) to append ':{model}' on delivery."""
    async def _hit(_csid: str):
        return "uuid-hdr-1"

    monkeypatch.setattr(handoff, "_lookup_session_cache_without_pg", _hit)

    # 1. Header-only Mcp-Session-Id ALWAYS routes directly (returns None) so
    #    subagent Mcp-Session-Id is never promoted from server_inferred to caller_asserted.
    res_mcp_only = await resolve_caller_without_pg(
        {},
        signals=SessionSignals(
            transport="mcp", mcp_session_id="session1", user_agent="Claude-Desktop/1.0"
        ),
    )
    assert res_mcp_only is None

    res_mcp_mt = await resolve_caller_without_pg(
        {"model_type": "claude-sonnet-4"},
        signals=SessionSignals(transport="mcp", mcp_session_id="session1"),
    )
    assert res_mcp_mt is None

    # 2. X-Session-ID (non-agent) + model_type="claude-sonnet-4" -> falls back honestly.
    res_x_mt = await resolve_caller_without_pg(
        {"model_type": "claude-sonnet-4"},
        signals=SessionSignals(transport="rest", x_session_id="custom-sess-1"),
    )
    assert res_x_mt is None

    # 3. X-Session-ID (non-agent) WITHOUT model_type -> eligible!
    res_x_ok = await resolve_caller_without_pg(
        {},
        signals=SessionSignals(
            transport="rest", x_session_id="custom-sess-1", user_agent="Claude-Desktop/1.0"
        ),
    )
    assert res_x_ok == ("uuid-hdr-1", "session_cache", "custom-sess-1")

    # 4. X-Session-ID starting with "agent-" + model_type -> never scoped by session.py -> eligible!
    res_x_agent = await resolve_caller_without_pg(
        {"model_type": "claude-sonnet-4"},
        signals=SessionSignals(transport="rest", x_session_id="agent-hdr-1234"),
    )
    assert res_x_agent == ("uuid-hdr-1", "session_cache", "agent-hdr-1234")


@pytest.mark.asyncio
async def test_ambiguous_fenced_and_pending_queue_failures_never_overtake_queued_report(
    monkeypatch,
):
    """Regression for Codex P1 (§4.4): transport timeout, intake_unavailable, intake_fenced
    with queue_has_pending!=False, and any failure while report A is pending must refuse
    direct bypass (CHECKIN_INTAKE_BACKPRESSURE) instead of overtaking report A."""
    env = _base_env(deadline_ms=60)

    async def _hit(_csid: str):
        return "uuid-fifo-1"

    monkeypatch.setattr(handoff, "_lookup_session_cache_without_pg", _hit)

    # 1. Queue report A -> 202 stored=True, times out to accepted_pending (stays pending).
    res_a = await maybe_handoff_checkin(
        tool_name="process_agent_update",
        arguments={
            "response_text": "report A",
            "client_session_id": "agent-fifo-1",
            "idempotency_key": "k-fifo-A",
        },
        direct_execute=lambda: asyncio.sleep(0, result=_ok_reply("should-not-bypass")),
        submit_fn=lambda **kw: (
            202,
            {
                "ok": True,
                "stored": True,
                "intake_id": "k-fifo-A-id",
                "idempotency_key": "k-fifo-A",
                "received_at": kw["received_at"],
                "duplicate": False,
                "already_settled": False,
            },
            None,
        ),
        environ=env,
    )
    assert json.loads(res_a[0].text)["status"] == "accepted_pending"

    # 2. While report A is pending, report B hitting ConnectionRefused, timeout,
    #    intake_unavailable, intake_fenced(queue_has_pending=True), or 202 stored=False
    #    MUST NOT bypass directly to PG!
    direct_called = False

    async def _direct():
        nonlocal direct_called
        direct_called = True
        return _ok_reply("cp-direct-after-clear")

    for bad_resp in [
        (None, None, "ConnectionRefusedError"),
        (None, None, "TimeoutError"),
        (503, {"ok": False, "error": "intake_unavailable"}, None),
        (503, {"ok": False, "error": "intake_not_running"}, None),
        (503, {"ok": False, "error": "intake_fenced", "queue_has_pending": True}, None),
        (503, {"ok": False, "error": "intake_fenced"}, None),
        (413, {"ok": False, "error": "arguments_too_large", "queue_has_pending": True}, None),
        (202, {"ok": True, "stored": False, "intake_id": "k-bad"}, None),
    ]:
        res_b = await maybe_handoff_checkin(
            tool_name="process_agent_update",
            arguments={
                "response_text": "report B",
                "client_session_id": "agent-fifo-1",
                "idempotency_key": "k-fifo-B",
            },
            direct_execute=_direct,
            submit_fn=lambda **_kw: bad_resp,
            environ=env,
        )
        body_b = json.loads(res_b[0].text)
        assert body_b["error_code"] == "CHECKIN_INTAKE_BACKPRESSURE", bad_resp
        assert body_b["error_category"] == "dependency_error"
    assert direct_called is False

    # 3. Even with an empty local registry, ambiguous TimeoutError or intake_unavailable
    #    refuses direct bypass (BEAM may still hold a pre-restart report!).
    get_delivery_registry().clear()
    for ambiguous_resp in [
        (None, None, "TimeoutError"),
        (503, {"ok": False, "error": "intake_unavailable"}, None),
        (503, {"ok": False, "error": "intake_not_running"}, None),
        (503, {"ok": False, "error": "intake_fenced"}, None),
    ]:
        res_c = await maybe_handoff_checkin(
            tool_name="process_agent_update",
            arguments={
                "response_text": "report C",
                "client_session_id": "agent-fifo-1",
                "idempotency_key": "k-fifo-C",
            },
            direct_execute=_direct,
            submit_fn=lambda **_kw: ambiguous_resp,
            environ=env,
        )
        assert json.loads(res_c[0].text)["error_code"] == "CHECKIN_INTAKE_BACKPRESSURE"
    assert direct_called is False

    # 4. Once BEAM affirmatively confirms queue_has_pending=False on intake_fenced,
    #    direct fallback succeeds cleanly!
    res_d = await maybe_handoff_checkin(
        tool_name="process_agent_update",
        arguments={
            "response_text": "report D",
            "client_session_id": "agent-fifo-1",
            "idempotency_key": "k-fifo-D",
        },
        direct_execute=_direct,
        submit_fn=lambda **_kw: (
            503,
            {"ok": False, "error": "intake_fenced", "queue_has_pending": False},
            None,
        ),
        environ=env,
    )
    assert direct_called is True
    assert json.loads(res_d[0].text)["checkpoint"]["checkpoint_id"] == "cp-direct-after-clear"


@pytest.mark.asyncio
async def test_pre_submit_fallbacks_and_kwargs_block_when_identity_has_pending_item(monkeypatch):
    """Regressions for Codex P1 & Grok-5 P2: kwargs-wrapped writes, label agent_id,
    and mangled S22 provenance fallbacks must not overtake a queued report for the same identity."""
    env = _base_env(deadline_ms=60)

    async def _hit(_csid: str):
        return "uuid-pre-1"

    monkeypatch.setattr(handoff, "_lookup_session_cache_without_pg", _hit)
    get_delivery_registry().mark_pending("uuid-pre-1", "k-pending-A")

    direct_called = False

    async def _direct():
        nonlocal direct_called
        direct_called = True
        return _ok_reply("cp-direct")

    # 1. kwargs-wrapped write blocked while report A is pending.
    r_kw = await maybe_handoff_checkin(
        tool_name="process_agent_update",
        arguments={"kwargs": {"response_text": "wrapped B", "client_session_id": "agent-pre-1"}},
        direct_execute=_direct,
        environ=env,
    )
    assert json.loads(r_kw[0].text)["error_code"] == "CHECKIN_INTAKE_BACKPRESSURE"

    # 2. Explicit label agent_id blocked while report A is pending.
    r_lbl = await maybe_handoff_checkin(
        tool_name="process_agent_update",
        arguments={
            "response_text": "label B",
            "agent_id": "my-human-label",
            "client_session_id": "agent-pre-1",
        },
        direct_execute=_direct,
        environ=env,
    )
    assert json.loads(r_lbl[0].text)["error_code"] == "CHECKIN_INTAKE_BACKPRESSURE"

    # 3. Mangled S22 provenance fallback blocked while report A is pending.
    r_s22 = await maybe_handoff_checkin(
        tool_name="process_agent_update",
        arguments={
            "response_text": "s22 B",
            "client_session_id": "agent-pre-1",
            "recent_tool_results": [{"tool": "pytest", "summary": "ok", "harness_type": "codex"}],
        },
        direct_execute=_direct,
        environ=env,
    )
    assert json.loads(r_s22[0].text)["error_code"] == "CHECKIN_INTAKE_BACKPRESSURE"
    assert direct_called is False

    # 4. kwargs-wrapped receipt_only=True lookup IS still allowed directly!
    r_ro = await maybe_handoff_checkin(
        tool_name="process_agent_update",
        arguments={
            "kwargs": {
                "response_text": "lookup",
                "receipt_only": True,
                "client_session_id": "agent-pre-1",
            }
        },
        direct_execute=_direct,
        environ=env,
    )
    assert direct_called is True
    assert json.loads(r_ro[0].text)["checkpoint"]["checkpoint_id"] == "cp-direct"


@pytest.mark.asyncio
async def test_resubmitted_parked_item_ignores_stale_cached_refusal_and_waits_for_fresh_delivery(
    monkeypatch,
):
    """Regression for Grok-5 P2 #3: resubmitted=True with duplicate=True must not
    return a cached refusal from the prior parked attempt."""
    env = _base_env(deadline_ms=1000)

    async def _hit(_csid: str):
        return "uuid-resub-1"

    monkeypatch.setattr(handoff, "_lookup_session_cache_without_pg", _hit)
    loop = asyncio.get_running_loop()

    args = {
        "response_text": "retry after unpause",
        "complexity": 0.4,
        "client_session_id": "agent-resub-1",
        "idempotency_key": "k-resub-1",
    }
    _, stale_claims = mint_delivery_grant(
        agent_uuid="uuid-resub-1",
        queue_key="uuid-resub-1",
        idempotency_key="k-resub-1",
        arguments=args,
        proof_origin="session_cache",
        csid_transport_injected=False,
        environ=env,
    )
    # Seed a stale cached refusal from <30 s ago.
    get_delivery_registry().complete(
        "uuid-resub-1",
        "k-resub-1",
        stale_claims.content_digest,
        handoff.make_grant_error_reply("paused", error_code="AGENT_PAUSED"),
    )

    def _submit_resub(**kwargs):
        d_args = dict(kwargs["arguments"])
        d_args["delivery_grant"] = kwargs["delivery_grant"]

        def _deliver_fresh():
            ctx, err = prepare_authenticated_intake_delivery(
                tool_name="process_agent_update", arguments=d_args, environ=env
            )
            assert err is None and ctx is not None
            finalize_intake_delivery_reply(
                _ok_reply("cp-resub-fresh"),
                delivery_ctx=ctx,
                resolved_agent_id="uuid-resub-1",
                idempotency_key="k-resub-1",
                environ=env,
            )

        loop.call_soon_threadsafe(_deliver_fresh)
        return (
            202,
            {
                "ok": True,
                "stored": True,
                "intake_id": "k-resub-1-id",
                "idempotency_key": "k-resub-1",
                "received_at": kwargs["received_at"],
                "duplicate": True,
                "resubmitted": True,
                "already_settled": False,
            },
            None,
        )

    res = await maybe_handoff_checkin(
        tool_name="process_agent_update",
        arguments=dict(args),
        direct_execute=lambda: asyncio.sleep(0, result=_ok_reply("direct")),
        submit_fn=_submit_resub,
        environ=env,
    )
    body = json.loads(res[0].text)
    assert body["checkpoint"]["checkpoint_id"] == "cp-resub-fresh"


@pytest.mark.asyncio
async def test_refusal_waits_for_beam_lookup_and_sync_state_receipt_advertises_sync_state(
    monkeypatch,
):
    """Regressions for Grok-5 P2 #6, #7, #9, #11:
    - Refusals defer waiter resolution until BEAM's §4.4 receipt_only lookup settles.
    - If lookup finds an accepted checkpoint, caller gets the checkpoint (not the refusal).
    - sync_state pending receipt advertises sync_state; lite='false' keeps receipt default.
    - 422 schema_invalid returns non-retryable INVALID_PARAM (not BACKPRESSURE)."""
    env = _base_env(deadline_ms=100)

    async def _hit(_csid: str):
        return "uuid-ref-1"

    monkeypatch.setattr(handoff, "_lookup_session_cache_without_pg", _hit)

    args = {
        "response_text": "check refusal lookup",
        "complexity": 0.4,
        "client_session_id": "agent-ref-1",
        "idempotency_key": "k-ref-1",
    }
    grant, claims = mint_delivery_grant(
        agent_uuid="uuid-ref-1",
        queue_key="uuid-ref-1",
        idempotency_key="k-ref-1",
        arguments=args,
        proof_origin="session_cache",
        csid_transport_injected=False,
        environ=env,
    )
    reg = get_delivery_registry()
    reg.mark_pending("uuid-ref-1", "k-ref-1")
    waiter = reg.register("uuid-ref-1", "k-ref-1", claims.content_digest)

    # Delivery returns AGENT_PAUSED -> must NOT wake waiter or clear pending before lookup!
    finalize_intake_delivery_reply(
        handoff.make_grant_error_reply("paused", error_code="AGENT_PAUSED"),
        delivery_ctx=IntakeDeliveryContext(claims=claims, receipt_only=False),
        resolved_agent_id="uuid-ref-1",
        idempotency_key="k-ref-1",
        environ=env,
    )
    assert waiter.done() is False
    assert reg.has_other_pending("uuid-ref-1") is True

    # Follow-up BEAM lookup finds the checkpoint actually landed earlier -> waiter wakes with checkpoint!
    finalize_intake_delivery_reply(
        _ok_reply("cp-landed-earlier", extra={"receipt_only": True}),
        delivery_ctx=IntakeDeliveryContext(claims=claims, receipt_only=True),
        resolved_agent_id="uuid-ref-1",
        idempotency_key="k-ref-1",
        environ=env,
    )
    assert waiter.done() is True
    assert json.loads(waiter.result()[0].text)["checkpoint"]["checkpoint_id"] == "cp-landed-earlier"
    assert reg.has_other_pending("uuid-ref-1") is False

    # sync_state pending receipt advertises tool='sync_state' and lite='false' keeps receipt default.
    captured_sync = {}

    def _submit_sync_timeout(**kw):
        captured_sync.update(kw)
        return (
            202,
            {
                "ok": True,
                "stored": True,
                "intake_id": "k-sync-pend",
                "idempotency_key": kw["arguments"]["idempotency_key"],
                "received_at": kw["received_at"],
                "duplicate": False,
                "already_settled": False,
            },
            None,
        )

    res_pend = await maybe_handoff_checkin(
        tool_name="sync_state",
        arguments={
            "response_text": "sync pending",
            "complexity": "medium",
            "lite": "false",
            "client_session_id": "agent-ref-1",
            "idempotency_key": "k-sync-pend-1",
        },
        direct_execute=lambda: asyncio.sleep(0, result=_ok_reply("direct")),
        submit_fn=_submit_sync_timeout,
        environ=_base_env(deadline_ms=50),
    )
    pend_body = json.loads(res_pend[0].text)
    assert pend_body["status"] == "accepted_pending"
    assert pend_body["next_action"]["tool"] == "sync_state"
    assert "sync_state(receipt_only=True" in pend_body["message"]
    from src.services.checkin_delivery_grant import verify_delivery_grant

    v_sync = verify_delivery_grant(
        captured_sync["delivery_grant"], arguments=captured_sync["arguments"], environ=env
    )
    assert v_sync.ok and v_sync.claims is not None
    assert v_sync.claims.sync_state_alias is True
    assert v_sync.claims.alias_response_mode == "receipt"

    # 422 schema_invalid returns non-retryable INVALID_PARAM (not CHECKIN_INTAKE_BACKPRESSURE).
    reg.clear()
    res_422 = await maybe_handoff_checkin(
        tool_name="process_agent_update",
        arguments={
            "response_text": "bad schema",
            "client_session_id": "agent-ref-1",
            "idempotency_key": "k-422",
        },
        direct_execute=lambda: asyncio.sleep(0, result=_ok_reply("direct")),
        submit_fn=lambda **_kw: (422, {"ok": False, "error": "schema_invalid", "detail": "bad"}, None),
        environ=env,
    )
    body_422 = json.loads(res_422[0].text)
    assert body_422["error_code"] == "INVALID_PARAM"
    assert body_422["error_category"] == "validation_error"






