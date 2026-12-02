"""Regression tests for Grok MCP interoperability and OAuth principal isolation.

Covers:
1. ``use_tool`` top-level ``continuity_token`` and self-scoped ``agent_id``
   forwarding, outer/inner conflict rejection, browse/target exclusions, and
   transport-injected session non-laundering.
2. ``describe_tool(lite=true)`` inline enum rendering (top-level, nullable
   ``anyOf``, ``$defs`` refs, overflow cap) and <20 KB payload bound across all
   registered tools.
3. ``grok-cli`` / ``grok`` / ``xai`` User-Agent detection and harness version /
   coarse family provenance without substring false positives or ``review_gate``
   family promotion.
4. Shared ``oauth:<client_id>`` application-principal isolation: un-keyed writes
   refuse under ``STRICT_IDENTITY_REQUIRED=true`` instead of cross-writing into
   another chat's identity, stateful ``Mcp-Session-Id`` still wins at step 3,
   and concurrent ``start_session(force_new=true)`` calls under one OAuth
   client receive distinct ``thread_id``s without binding ``oauth:<client_id>``.
"""

from __future__ import annotations

import contextlib
import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.mcp_handlers.context import (
    SessionSignals,
    detect_client_from_user_agent,
    get_session_proof_origin,
    get_session_resolution_source,
    reset_csid_transport_injected,
    reset_session_signals,
    set_csid_transport_injected,
    set_session_signals,
)
from src.mcp_handlers.identity.session import create_continuity_token
from src.mcp_handlers.introspection import tool_introspection
from src.model_harness_provenance import _infer_model_family, infer_harness_version
from tests.no_live_redis import no_live_redis  # noqa: F401
from tests.test_use_tool_session_parity import AGENT_UUID, FINGERPRINT, _call

pytestmark = pytest.mark.usefixtures("no_live_redis")

OTHER_UUID = "99999999-d559-5672-b12d-f432057387a5"


def _oauth_signals(**overrides) -> SessionSignals:
    fields = {
        "x_session_id": None,
        "oauth_client_id": "oauth:grok-web-connector",
        "ip_ua_fingerprint": FINGERPRINT,
        "user_agent": "xai-mcp-connector/1.0",
        "transport": "mcp",
    }
    fields.update(overrides)
    return SessionSignals(**fields)


@pytest.mark.asyncio
async def test_use_tool_forwards_outer_continuity_token_like_direct_call(monkeypatch):
    import src.continuity_secret as continuity_secret

    monkeypatch.setattr(continuity_secret, "_held", None)
    monkeypatch.setenv(
        "UNITARES_CONTINUITY_TOKEN_SECRET", "grok-test-continuity-secret-32b!!"
    )
    token = create_continuity_token(AGENT_UUID, "csid:grok-test-token")
    assert token is not None
    signals = _oauth_signals()

    direct = await _call(
        monkeypatch,
        "direct",
        "sync_state",
        signals,
        target_arguments={"continuity_token": token},
        strict=True,
    )
    nested = await _call(
        monkeypatch,
        "use_tool",
        "sync_state",
        signals,
        outer_arguments={"continuity_token": token},
        strict=True,
    )

    for seen in (direct, nested):
        assert seen["source"] == "continuity_token"
        assert seen["proof_origin"] == "caller_asserted"
        assert seen["caller_proven"] is True
        assert seen["strict_gate"] == "AGENT_PAUSED"


@pytest.mark.asyncio
async def test_use_tool_outer_agent_id_reads_unbound_metrics_and_trips_mismatch_when_bound(
    monkeypatch,
):
    # 1) Unbound check_working_state with outer agent_id reads that agent's state
    #    just like nested arguments={"agent_id": AGENT_UUID}.
    unbound_outer = await _call(
        monkeypatch,
        "use_tool",
        "check_working_state",
        _oauth_signals(),
        outer_arguments={"agent_id": AGENT_UUID},
    )
    assert unbound_outer["metrics_served"] is True

    # 2) When bound as AGENT_UUID via X-Session-ID, passing outer agent_id=OTHER_UUID
    #    must still trip inject_identity's identity_mismatch guard!
    mismatch = await _call(
        monkeypatch,
        "use_tool",
        "check_working_state",
        _oauth_signals(x_session_id="proc-grok-1"),
        outer_arguments={"agent_id": OTHER_UUID},
    )
    assert mismatch["metrics_served"] is False
    assert mismatch["result"]["success"] is False
    assert (
        mismatch["result"].get("error_type") == "identity_mismatch"
        or mismatch["result"].get("details", {}).get("error_type") == "identity_mismatch"
    ), mismatch["result"]


def test_merge_use_tool_outer_identity_skips_browsable_and_target_tools_and_rejects_conflicts():
    # Browsable search: outer agent_id MUST NOT become an author filter!
    merged_search, err = tool_introspection.merge_use_tool_outer_identity(
        "search_shared_memory",
        {"query": "grok"},
        {"agent_id": AGENT_UUID, "client_session_id": "csid:abc"},
    )
    assert err is None
    assert "agent_id" not in merged_search
    assert merged_search["client_session_id"] == "csid:abc"

    # Browsable search with BOTH outer caller agent_id and inner author-filter agent_id:
    # must NOT reject with IDENTITY_CONFLICT, and inner filter must survive unchanged!
    merged_filtered, err = tool_introspection.merge_use_tool_outer_identity(
        "search_shared_memory",
        {"query": "grok", "agent_id": OTHER_UUID},
        {"agent_id": AGENT_UUID, "client_session_id": "csid:abc"},
    )
    assert err is None
    assert merged_filtered["agent_id"] == OTHER_UUID
    assert merged_filtered["client_session_id"] == "csid:abc"

    # Destructive / operator target tool: outer agent_id MUST NOT become deletion target,
    # and passing BOTH outer caller agent_id=A and inner target agent_id=B must NOT trip IDENTITY_CONFLICT!
    merged_del, err = tool_introspection.merge_use_tool_outer_identity(
        "agent",
        {"action": "delete", "confirm": True},
        {"agent_id": AGENT_UUID},
    )
    assert err is None
    assert "agent_id" not in merged_del

    merged_arch_other, err = tool_introspection.merge_use_tool_outer_identity(
        "agent",
        {"action": "archive", "agent_id": OTHER_UUID},
        {"agent_id": AGENT_UUID},
    )
    assert err is None
    assert merged_arch_other["agent_id"] == OTHER_UUID

    # Transport-injected outer client_session_id MUST NOT be copied into nested as explicit!
    merged_inj, err = tool_introspection.merge_use_tool_outer_identity(
        "sync_state",
        {"response_text": "hi"},
        {"client_session_id": "injected-from-rest"},
        csid_transport_injected=True,
    )
    assert err is None
    assert "client_session_id" not in merged_inj

    # Conflicting outer vs inner continuity_token is rejected without echoing secret token!
    secret_outer = "v1.secret-outer-token-value"
    secret_inner = "v1.secret-inner-token-value"
    _, conflict = tool_introspection.merge_use_tool_outer_identity(
        "sync_state",
        {"continuity_token": secret_inner},
        {"continuity_token": secret_outer},
    )
    assert conflict is not None
    payload = json.loads(conflict[0].text)
    assert payload["error_code"] == "IDENTITY_CONFLICT"
    raw_text = conflict[0].text
    assert secret_outer not in raw_text
    assert secret_inner not in raw_text


@pytest.mark.asyncio
async def test_describe_tool_lite_surfaces_enums_and_stays_under_20kb_cap():
    from src.mcp_handlers.decorators import get_tool_registry
    from src.mcp_handlers.tool_stability import AGENT_WORKFLOW_ALIASES

    res = await tool_introspection.handle_describe_tool(
        {"tool_name": "sync_state", "lite": True}
    )
    payload = json.loads(res[0].text)
    assert payload["success"] is True
    params = payload["parameters"]
    task_type_entries = [p for p in params if p.startswith("task_type:")]
    assert len(task_type_entries) == 1
    assert "exploration" in task_type_entries[0]
    assert "convergent" in task_type_entries[0]

    # Required enum (outcome_type on record_result) renders both valid literals and (required).
    rr_res = await tool_introspection.handle_describe_tool(
        {"tool_name": "record_result", "lite": True}
    )
    rr_params = json.loads(rr_res[0].text)["parameters"]
    ot_entries = [p for p in rr_params if p.startswith("outcome_type:")]
    assert len(ot_entries) == 1
    assert "task_completed" in ot_entries[0]
    assert ot_entries[0].endswith("(required)")

    # Nullable anyOf enum and $defs $ref enum both render valid literals.
    nullable_type = tool_introspection._resolve_json_schema_type(
        {"anyOf": [{"type": "string", "enum": ["lite", "full"]}, {"type": "null"}]}
    )
    assert nullable_type == "string (lite | full)"
    ref_type = tool_introspection._resolve_json_schema_type(
        {"anyOf": [{"$ref": "#/$defs/ClosureClass"}, {"type": "null"}]},
        defs={"ClosureClass": {"type": "string", "enum": ["verified", "superseded"]}},
    )
    assert ref_type == "string (verified | superseded)"

    # Oversized enum (>20 values) falls back to count notice without blowing up output size.
    big_type = tool_introspection._resolve_json_schema_type(
        {"type": "string", "enum": [f"opt_{i}" for i in range(25)]}
    )
    assert big_type == "string (25 enum values; use lite=false)"

    # Every registered tool and workflow alias stays well below Grok Web's 20,000-byte cap.
    all_names = sorted(set(get_tool_registry().keys()) | set(AGENT_WORKFLOW_ALIASES))
    for name in all_names:
        out = await tool_introspection.handle_describe_tool({"tool_name": name, "lite": True})
        assert len(out[0].text.encode("utf-8")) < 20_000, name


def test_grok_user_agent_and_provenance_without_false_positives_or_review_gate_promotion():
    assert detect_client_from_user_agent("grok-cli/0.4.2") == "grok_cli"
    assert detect_client_from_user_agent("Mozilla/5.0 xai-connector/1.2") == "grok"
    assert detect_client_from_user_agent("grokking-python/1.0") is None
    assert detect_client_from_user_agent("my-xaiserver/1.0") is None

    assert infer_harness_version("grok-cli/0.4.2", "grok_cli") == "0.4.2"
    assert infer_harness_version("grok-cli/0.4.2", "grok-cli") == "0.4.2"
    assert infer_harness_version("Mozilla/5.0 (Macintosh) AppleWebKit/537.36", "grok") is None
    assert _infer_model_family("grok-cli/0.4.2") == "grok-family"
    assert _infer_model_family("grokking-python/1.0") is None

    # review_gate keeps _FAMILY_TOKENS strictly at anthropic/openai/google.
    rg_path = Path(__file__).resolve().parents[1] / "scripts" / "dev" / "review_gate.py"
    spec = importlib.util.spec_from_file_location("rg_grok_check", rg_path)
    rg = importlib.util.module_from_spec(spec)
    sys.modules["rg_grok_check"] = rg
    try:
        spec.loader.exec_module(rg)
    finally:
        sys.modules.pop("rg_grok_check", None)
    assert rg.reviewer_family("grok-4") is None
    assert rg.branch_author_family("grok/fix-1") is None


@pytest.mark.asyncio
async def test_stateless_oauth_principal_refuses_unkeyed_strict_writes_while_mcp_session_wins(
    monkeypatch,
):
    # 1) Stateless OAuth request with no client_session_id / continuity_token / Mcp-Session-Id:
    #    both direct and use_tool sync_state MUST refuse under STRICT_IDENTITY_REQUIRED=true
    #    rather than cross-writing into another chat's identity!
    direct = await _call(monkeypatch, "direct", "sync_state", _oauth_signals(), strict=True)
    nested = await _call(monkeypatch, "use_tool", "sync_state", _oauth_signals(), strict=True)
    for seen in (direct, nested):
        assert seen["source"] == "oauth_client_id"
        assert seen["proof_origin"] == "server_inferred"
        assert seen["caller_proven"] is False
        assert seen["strict_gate"] == "refused_strict"

    # 2) Stateful MCP client on the same OAuth connector that echoes Mcp-Session-Id
    #    still resolves at step 3 (mcp_session_id) as caller_asserted / strong!
    stateful = await _call(
        monkeypatch,
        "direct",
        "sync_state",
        _oauth_signals(mcp_session_id="mcp-conn-42"),
        strict=True,
    )
    assert stateful["source"] == "mcp_session_id"
    assert stateful["proof_origin"] == "caller_asserted"
    assert stateful["caller_proven"] is True
    assert stateful["strict_gate"] == "AGENT_PAUSED"


@pytest.mark.asyncio
async def test_two_fresh_oauth_onboards_get_distinct_threads_preserve_labels_and_protect_first_binding(
    monkeypatch,
):
    import src.continuity_secret as continuity_secret
    from src.mcp_handlers.identity import handlers
    from src.mcp_handlers.identity import persistence as id_persistence
    from src.mcp_handlers.identity import resolution as id_resolution
    from src.mcp_handlers.identity import shared as id_shared

    monkeypatch.setattr(continuity_secret, "_held", None)
    monkeypatch.setenv(
        "UNITARES_CONTINUITY_TOKEN_SECRET", "grok-test-continuity-secret-32b!!"
    )

    identities_by_uuid: dict[str, SimpleNamespace] = {}
    agents_by_uuid: dict[str, dict] = {}
    sessions_by_key: dict[str, SimpleNamespace] = {}
    pin_calls: list[tuple[str | None, str, str]] = []

    async def fake_upsert_identity(*, agent_id, metadata=None, **kw):
        row = SimpleNamespace(
            identity_id=len(identities_by_uuid) + 1,
            agent_id=agent_id,
            status="active",
            metadata=dict(metadata or {}),
        )
        identities_by_uuid[agent_id] = row
        return row.identity_id

    async def fake_upsert_agent(*, agent_id, **kw):
        agents_by_uuid[agent_id] = {"agent_id": agent_id, **kw}
        return True

    async def fake_create_session(*, session_id, client_info=None, **kw):
        info = dict(client_info or {})
        if session_id in sessions_by_key:
            return False
        sessions_by_key[session_id] = SimpleNamespace(
            session_id=session_id,
            agent_id=info.get("agent_uuid") or info.get("agent_id"),
            client_info=info,
        )
        return True

    async def fake_set_pin(base_fp, agent_uuid, stable_sid, **kw):
        pin_calls.append((base_fp, agent_uuid, stable_sid))

    db = MagicMock()
    db.create_or_get_thread = AsyncMock(side_effect=lambda tid, *a, **k: {"thread_id": tid, "created": True, "next_node_seq": 1})
    db.claim_thread_position = AsyncMock(return_value=1)
    db.get_thread_nodes = AsyncMock(return_value=[])
    db.get_agent_thread_info = AsyncMock(return_value=None)
    db.get_identity = AsyncMock(side_effect=lambda uid: identities_by_uuid.get(uid))
    db.get_agent = AsyncMock(side_effect=lambda uid: agents_by_uuid.get(uid))
    db.get_session = AsyncMock(side_effect=lambda sk: sessions_by_key.get(sk))
    db.upsert_identity = AsyncMock(side_effect=fake_upsert_identity)
    db.upsert_agent = AsyncMock(side_effect=fake_upsert_agent)
    db.create_session = AsyncMock(side_effect=fake_create_session)

    srv = SimpleNamespace(agent_metadata={}, load_metadata_async=AsyncMock())
    monkeypatch.setattr(id_shared, "_session_identities", {})

    sig_tok = set_session_signals(_oauth_signals())
    csid_tok = set_csid_transport_injected(False)
    try:
        with patch.object(handlers, "get_db", return_value=db), \
             patch.object(id_persistence, "get_db", return_value=db), \
             patch.object(id_resolution, "get_db", return_value=db), \
             patch("src.mcp_handlers.shared.get_mcp_server", return_value=srv), \
             patch.object(id_persistence, "mcp_server", srv), \
             patch.object(handlers, "set_onboard_pin", fake_set_pin), \
             patch.object(handlers, "_perform_session_bind", AsyncMock(return_value=True)), \
             patch.object(handlers, "_finalize_onboard_lineage", AsyncMock(return_value=(None, "no_lineage_declared"))), \
             patch.object(handlers, "_stamp_default_tags_on_onboard", AsyncMock(return_value=["ephemeral"])), \
             patch.object(handlers, "_get_recorded_onboard_provenance", AsyncMock(return_value=(None, None))):
            r1 = await handlers.handle_onboard_v2({"force_new": True, "model_type": "claude-opus-5-5"})
            r2 = await handlers.handle_onboard_v2({"force_new": True, "model_type": "grok-4"})
            r_bare = await handlers.handle_onboard_v2({"resume": False, "model_type": "grok-4"})
            lazy = await id_resolution.resolve_session_identity(
                "oauth:grok-web-connector",
                persist=False,
                force_new=True,
                model_type="grok-4",
            )
            lazy_csid = id_shared.make_client_session_id(lazy["agent_uuid"])
            await id_persistence.ensure_agent_persisted(
                lazy["agent_uuid"], lazy_csid, thread_id="t-lazy-oauth", thread_position=1
            )
    finally:
        reset_csid_transport_injected(csid_tok)
        reset_session_signals(sig_tok)

    p1 = json.loads(r1[0].text)
    p2 = json.loads(r2[0].text)
    p_bare = json.loads(r_bare[0].text)
    assert p_bare["status"] == "lineage_declaration_required"
    for p in (p1, p2):
        assert p["success"] is True
        assert p["client_session_id"]
        assert p["continuity_token"]
    assert p1["client_session_id"] != p2["client_session_id"]

    tids = [agents_by_uuid[p["uuid"]]["thread_id"] for p in (p1, p2)]
    assert all(tids) and len(set(tids)) == 2, "OAuth chats must not share one thread_id"

    # Chat 1 records oauth:grok-web-connector -> p1["uuid"] (non-strict fallback),
    # Chat 2 does NOT overwrite Chat 1's row and instead creates its own CSID session row,
    # and set_onboard_pin pins under "oauth:grok-web-connector"!
    assert sessions_by_key["oauth:grok-web-connector"].agent_id == p1["uuid"]
    assert sessions_by_key[p2["client_session_id"]].agent_id == p2["uuid"]
    assert id_shared._session_identities["oauth:grok-web-connector"]["agent_uuid"] == p1["uuid"]
    assert [fp for fp, _, _ in pin_calls] == [
        "oauth:grok-web-connector",
        "oauth:grok-web-connector",
    ]

    # Durable core.agents.label AND core.identities.metadata preserve generated public_agent_id and label
    # on BOTH resolve_session_identity(persist=True) and resolve_session_identity(persist=False)+ensure_agent_persisted!
    checked = [
        (p1["uuid"], p1["agent_id"], sessions_by_key["oauth:grok-web-connector"].client_info),
        (p2["uuid"], p2["agent_id"], sessions_by_key[p2["client_session_id"]].client_info),
        (lazy["agent_uuid"], lazy["agent_id"], sessions_by_key[lazy_csid].client_info),
    ]
    for uid, expected_agent_id, info in checked:
        meta = identities_by_uuid[uid].metadata
        assert meta.get("public_agent_id") == expected_agent_id
        assert meta.get("public_agent_id") != uid
        assert meta.get("label"), meta
        assert agents_by_uuid[uid].get("label") == meta.get("label")
        assert (info.get("public_agent_id") or info.get("agent_id")) == expected_agent_id


@pytest.mark.asyncio
async def test_nonstrict_stateless_oauth_followup_writes_do_not_fragment_identities(
    monkeypatch,
):
    """Regression test for Claude [P1]: under STRICT_IDENTITY_REQUIRED=false,
    a stateless OAuth caller that omits client_session_id on follow-up writes
    must reuse its onboarded/pinned/initial identity rather than auto-minting a
    fresh ephemeral identity on every call."""
    import src.continuity_secret as continuity_secret
    from src.mcp_handlers.identity import handlers
    from src.mcp_handlers.identity import persistence as id_persistence
    from src.mcp_handlers.identity import resolution as id_resolution
    from src.mcp_handlers.identity import shared as id_shared
    from src.mcp_handlers.identity import stable_session as id_stable_session
    from src.mcp_handlers.middleware import DispatchContext, identity_step

    monkeypatch.setattr(continuity_secret, "_held", None)
    monkeypatch.setenv(
        "UNITARES_CONTINUITY_TOKEN_SECRET", "grok-test-continuity-secret-32b!!"
    )
    monkeypatch.setenv("STRICT_IDENTITY_REQUIRED", "false")
    monkeypatch.setattr(id_shared, "_session_identities", {})
    monkeypatch.setattr(identity_step, "_transport_identity_cache", {})

    identities_by_uuid: dict[str, SimpleNamespace] = {}
    agents_by_uuid: dict[str, dict] = {}
    sessions_by_key: dict[str, SimpleNamespace] = {}

    async def fake_upsert_identity(*, agent_id, metadata=None, **kw):
        row = SimpleNamespace(
            identity_id=len(identities_by_uuid) + 1,
            agent_id=agent_id,
            status="active",
            metadata=dict(metadata or {}),
        )
        identities_by_uuid[agent_id] = row
        return row.identity_id

    async def fake_upsert_agent(*, agent_id, **kw):
        agents_by_uuid[agent_id] = {"agent_id": agent_id, "status": "active", **kw}
        return True

    async def fake_create_session(*, session_id, client_info=None, **kw):
        info = dict(client_info or {})
        if session_id in sessions_by_key:
            return False
        sessions_by_key[session_id] = SimpleNamespace(
            session_id=session_id,
            agent_id=info.get("agent_uuid") or info.get("agent_id"),
            client_info=info,
        )
        return True

    db = MagicMock()
    db.create_or_get_thread = AsyncMock(side_effect=lambda tid, *a, **k: {"thread_id": tid, "created": True, "next_node_seq": 1})
    db.claim_thread_position = AsyncMock(return_value=1)
    db.get_thread_nodes = AsyncMock(return_value=[])
    db.get_agent_thread_info = AsyncMock(return_value=None)
    db.get_identity = AsyncMock(side_effect=lambda uid: identities_by_uuid.get(uid))
    db.get_agent = AsyncMock(side_effect=lambda uid: agents_by_uuid.get(uid))
    db.get_session = AsyncMock(side_effect=lambda sk: sessions_by_key.get(sk))
    db.upsert_identity = AsyncMock(side_effect=fake_upsert_identity)
    db.upsert_agent = AsyncMock(side_effect=fake_upsert_agent)
    db.create_session = AsyncMock(side_effect=fake_create_session)
    db.update_session_activity = AsyncMock(return_value=True)
    db.is_substrate_earned = AsyncMock(return_value=False)

    srv = SimpleNamespace(agent_metadata={}, load_metadata_async=AsyncMock())
    sig_tok = set_session_signals(_oauth_signals(oauth_client_id="oauth:grok-nonstrict-test"))
    csid_tok = set_csid_transport_injected(False)
    try:
        with patch.object(handlers, "get_db", return_value=db), \
             patch.object(id_persistence, "get_db", return_value=db), \
             patch.object(id_resolution, "get_db", return_value=db), \
             patch("src.db.get_db", return_value=db), \
             patch("src.mcp_handlers.shared.get_mcp_server", return_value=srv), \
             patch.object(id_persistence, "mcp_server", srv), \
             patch("src.substrate.verification.fetch_substrate_claim", AsyncMock(return_value=None)), \
             patch.object(identity_step, "_load_binding_from_redis", AsyncMock(return_value=None)), \
             patch.object(identity_step, "_anchor_resolved_identity"), \
             patch.object(handlers, "_perform_session_bind", AsyncMock(return_value=True)), \
             patch.object(handlers, "_finalize_onboard_lineage", AsyncMock(return_value=(None, "no_lineage_declared"))), \
             patch.object(handlers, "_stamp_default_tags_on_onboard", AsyncMock(return_value=["ephemeral"])), \
             patch.object(handlers, "_get_recorded_onboard_provenance", AsyncMock(return_value=(None, None))):
            # 1) start_session(force_new=true) under OAuth (even with no Redis pin!)
            r1 = await handlers.handle_onboard_v2({"force_new": True, "model_type": "grok-4"})
            onboarded_uuid = json.loads(r1[0].text)["uuid"]

            # 2) Two follow-up sync_state calls omitting client_session_id must BOTH
            #    resolve to onboarded_uuid without minting dispatch_auto_mint phantoms!
            _, _, ctx1 = await identity_step.resolve_identity(
                "process_agent_update", {"response_text": "step 1"}, DispatchContext()
            )
            _, _, ctx2 = await identity_step.resolve_identity(
                "process_agent_update", {"response_text": "step 2"}, DispatchContext()
            )
            assert ctx1.bound_agent_id == onboarded_uuid
            assert ctx2.bound_agent_id == onboarded_uuid
            assert set(agents_by_uuid.keys()) == {onboarded_uuid}

            # 3) Cold non-strict OAuth client (never called start_session): first write
            #    auto-mints once and second write reuses that same identity!
            cold_tok = set_session_signals(
                _oauth_signals(oauth_client_id="oauth:grok-cold-nonstrict-test")
            )
            try:
                identity_step._transport_identity_cache.clear()
                _, _, cold1 = await identity_step.resolve_identity(
                    "process_agent_update", {"response_text": "cold 1"}, DispatchContext()
                )
                _, _, cold2 = await identity_step.resolve_identity(
                    "process_agent_update", {"response_text": "cold 2"}, DispatchContext()
                )
                assert cold1.bound_agent_id is not None
                assert cold1.bound_agent_id != onboarded_uuid
                assert cold2.bound_agent_id == cold1.bound_agent_id
            finally:
                reset_session_signals(cold_tok)
    finally:
        reset_csid_transport_injected(csid_tok)
        reset_session_signals(sig_tok)

    # 4) And when a live onboard pin exists for oauth:<client_id>, derive_session_key
    #    resolves to the pinned session (server_inferred: allowed in non-strict, refused in strict).
    pinned_nonstrict = await _call(
        monkeypatch,
        "direct",
        "sync_state",
        _oauth_signals(),
        pinned="agent-pinned-oauth-2",
        strict=False,
    )
    assert pinned_nonstrict["source"] == "pinned_onboard_session"
    assert pinned_nonstrict["proof_origin"] == "server_inferred"
    assert pinned_nonstrict["session_key"] == "agent-pinned-oauth-2"

    pinned_strict = await _call(
        monkeypatch,
        "direct",
        "sync_state",
        _oauth_signals(),
        pinned="agent-pinned-oauth-2",
        strict=True,
    )
    assert pinned_strict["source"] == "pinned_onboard_session"
    assert pinned_strict["strict_gate"] == "refused_strict"


@contextlib.asynccontextmanager
async def _live_oauth_pin_env(monkeypatch, oauth_client_id: str):
    """One OAuth connector behind a generic gateway UA, with an in-memory
    Redis and identity store, so onboard pins, bind_session and follow-up
    resolution run through the real setters, derivation and lookups."""
    import src.continuity_secret as continuity_secret
    from src.mcp_handlers.identity import handlers
    from src.mcp_handlers.identity import persistence as id_persistence
    from src.mcp_handlers.identity import resolution as id_resolution
    from src.mcp_handlers.identity import shared as id_shared
    from src.mcp_handlers.identity import stable_session as id_stable_session
    from src.mcp_handlers.middleware import DispatchContext, identity_step

    monkeypatch.setattr(continuity_secret, "_held", None)
    monkeypatch.setenv(
        "UNITARES_CONTINUITY_TOKEN_SECRET", "grok-test-continuity-secret-32b!!"
    )
    monkeypatch.setenv("STRICT_IDENTITY_REQUIRED", "false")
    monkeypatch.setattr(id_shared, "_session_identities", {})
    monkeypatch.setattr(identity_step, "_transport_identity_cache", {})

    class FakePipeline:
        def __init__(self, parent: "FakeRawRedis", *, transaction: bool = True):
            self._parent = parent
            self._transaction = transaction
            self._ops: list[tuple[str, int, str]] = []

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            self._ops.clear()
            return False

        def setex(self, key: str, ttl: int, value: str):
            self._ops.append((key, ttl, value))
            return self

        async def execute(self):
            if self._parent.fail_on_pipeline_op is not None:
                staged: dict[str, str] = {}
                for idx, (key, _ttl, value) in enumerate(self._ops, start=1):
                    if idx == self._parent.fail_on_pipeline_op:
                        raise ConnectionError("simulated Redis disconnect mid-batch")
                    staged[key] = value
                self._parent.store.update(staged)
                return [True] * len(self._ops)
            for key, _ttl, value in self._ops:
                self._parent.store[key] = value
            return [True] * len(self._ops)

    class FakeRawRedis:
        def __init__(self):
            self.store: dict[str, str] = {}
            self.fail_on_pipeline_op: int | None = None

        async def get(self, key: str):
            return self.store.get(key)

        async def set(self, key: str, value: str, ex: int | None = None, nx: bool = False):
            if nx and key in self.store:
                return False
            self.store[key] = value
            return True

        async def setex(self, key: str, ttl: int, value: str):
            self.store[key] = value
            return True

        async def expire(self, key: str, ttl: int):
            return key in self.store

        def pipeline(self, transaction: bool = True):
            return FakePipeline(self, transaction=transaction)

    fake_redis = FakeRawRedis()
    identities_by_uuid: dict[str, SimpleNamespace] = {}
    agents_by_uuid: dict[str, dict] = {}
    sessions_by_key: dict[str, SimpleNamespace] = {}

    async def fake_upsert_identity(*, agent_id, metadata=None, **kw):
        row = SimpleNamespace(
            identity_id=len(identities_by_uuid) + 1,
            agent_id=agent_id,
            status="active",
            metadata=dict(metadata or {}),
        )
        identities_by_uuid[agent_id] = row
        return row.identity_id

    async def fake_upsert_agent(*, agent_id, **kw):
        agents_by_uuid[agent_id] = {"agent_id": agent_id, "status": "active", **kw}
        return True

    async def fake_create_session(*, session_id, client_info=None, **kw):
        info = dict(client_info or {})
        if session_id in sessions_by_key:
            return False
        sessions_by_key[session_id] = SimpleNamespace(
            session_id=session_id,
            agent_id=info.get("agent_uuid") or info.get("agent_id"),
            client_info=info,
        )
        return True

    async def fake_perform_bind(agent_uuid, session_key, display_agent_id=None, **kw):
        sessions_by_key[session_key] = SimpleNamespace(
            session_id=session_key,
            agent_id=agent_uuid,
            client_info={"agent_uuid": agent_uuid, "public_agent_id": display_agent_id},
        )
        return {"bound": True}

    db = MagicMock()
    db.create_or_get_thread = AsyncMock(side_effect=lambda tid, *a, **k: {"thread_id": tid, "created": True, "next_node_seq": 1})
    db.claim_thread_position = AsyncMock(return_value=1)
    db.get_thread_nodes = AsyncMock(return_value=[])
    db.get_agent_thread_info = AsyncMock(return_value=None)
    db.get_identity = AsyncMock(side_effect=lambda uid: identities_by_uuid.get(uid))
    db.get_agent = AsyncMock(side_effect=lambda uid: agents_by_uuid.get(uid))
    db.get_session = AsyncMock(side_effect=lambda sk: sessions_by_key.get(sk))
    db.upsert_identity = AsyncMock(side_effect=fake_upsert_identity)
    db.upsert_agent = AsyncMock(side_effect=fake_upsert_agent)
    db.create_session = AsyncMock(side_effect=fake_create_session)
    db.update_session_activity = AsyncMock(return_value=True)
    db.is_substrate_earned = AsyncMock(return_value=False)

    srv = SimpleNamespace(agent_metadata={}, load_metadata_async=AsyncMock())
    sig_tok = set_session_signals(
        _oauth_signals(
            oauth_client_id="oauth:grok-live-pin-test",
            user_agent="mcp-gateway/1.0",
        )
    )
    csid_tok = set_csid_transport_injected(False)
    try:
        with patch("src.cache.redis_client.get_redis", AsyncMock(return_value=fake_redis)), \
             patch.object(handlers, "get_db", return_value=db), \
             patch.object(id_persistence, "get_db", return_value=db), \
             patch.object(id_resolution, "get_db", return_value=db), \
             patch("src.db.get_db", return_value=db), \
             patch.object(
                 id_stable_session,
                 "_candidates",
                 AsyncMock(
                     side_effect=lambda prefix: [
                         {"agent_id": uid, "status": "active", "disabled_at": None}
                         for uid in identities_by_uuid
                         if uid.startswith(prefix)
                     ]
                 ),
             ), \
             patch.object(
                 id_stable_session,
                 "_status",
                 AsyncMock(side_effect=lambda uid: "active" if uid in identities_by_uuid else None),
             ), \
             patch("src.mcp_handlers.shared.get_mcp_server", return_value=srv), \
             patch.object(id_persistence, "mcp_server", srv), \
             patch("src.substrate.verification.fetch_substrate_claim", AsyncMock(return_value=None)), \
             patch.object(identity_step, "_load_binding_from_redis", AsyncMock(return_value=None)), \
             patch.object(identity_step, "_anchor_resolved_identity"), \
             patch.object(handlers, "_perform_session_bind", fake_perform_bind), \
             patch.object(handlers, "_finalize_onboard_lineage", AsyncMock(return_value=(None, "no_lineage_declared"))), \
             patch.object(handlers, "_stamp_default_tags_on_onboard", AsyncMock(return_value=["ephemeral"])), \
             patch.object(handlers, "_get_recorded_onboard_provenance", AsyncMock(return_value=(None, None))):
            yield SimpleNamespace(
                handlers=handlers,
                identity_step=identity_step,
                DispatchContext=DispatchContext,
                redis=fake_redis,
                agents_by_uuid=agents_by_uuid,
                identities_by_uuid=identities_by_uuid,
                sessions_by_key=sessions_by_key,
            )
    finally:
        reset_csid_transport_injected(csid_tok)
        reset_session_signals(sig_tok)


async def _onboard(env, arguments: dict) -> dict:
    result = await env.handlers.handle_onboard_v2(dict(arguments))
    return json.loads(result[0].text)


async def _next_call_agent(env, arguments: dict) -> str:
    """Who an argument-light follow-up resolves to, with the sticky cache
    cleared so the call has to go through the live pin."""
    env.identity_step._transport_identity_cache.clear()
    _, _, ctx = await env.identity_step.resolve_identity(
        "process_agent_update", dict(arguments), env.DispatchContext()
    )
    return ctx.bound_agent_id


@pytest.mark.asyncio
async def test_live_redis_same_model_oauth_chats_rotate_pin_and_never_share_threads(
    monkeypatch,
):
    """Regression test for Claude Round-2 [P1]: with live Redis, repeated
    same-model start_session(force_new=true) calls on one OAuth connector must
    rotate the onboard pin to each newer chat AND assign distinct thread_ids
    (even when derive_session_key hits the prior chat's pin)."""
    async with _live_oauth_pin_env(monkeypatch, "oauth:grok-live-pin-test") as env:
        seen_threads: list[str] = []
        onboarded_chats: list[tuple[str, str]] = []
        for idx in range(3):
            r = await env.handlers.handle_onboard_v2(
                {"force_new": True, "model_type": "grok-4"}
            )
            p = json.loads(r[0].text)
            uid = p["uuid"]
            onboarded_chats.append((uid, p["client_session_id"]))
            seen_threads.append(env.agents_by_uuid[uid]["thread_id"])

            # Clear sticky cache so follow-up stateless call must resolve via live Redis pin!
            env.identity_step._transport_identity_cache.clear()
            _, _, ctx = await env.identity_step.resolve_identity(
                "process_agent_update",
                {"response_text": f"chat {idx}"},
                env.DispatchContext(),
            )
            assert ctx.bound_agent_id == uid, f"chat {idx} pin failed to rotate to {uid}"

        assert len(set(seen_threads)) == 3, f"threads collided across same-model chats: {seen_threads}"

        # Chat 1 calling bind_session(client_session_id=csid_1) while Chat 2 holds the live
        # OAuth pin must succeed via TTL-bounded pin refresh WITHOUT overwriting the durable
        # oauth:<client> session row!
        uid_0, _ = onboarded_chats[0]
        uid_1, csid_1 = onboarded_chats[1]
        bind_res = await env.handlers.handle_bind_session(
            {"client_session_id": csid_1, "resume": True}
        )
        bind_payload = json.loads(bind_res[0].text)
        assert bind_payload["bound"] is True, bind_payload
        assert bind_payload.get("rebind_refused") is None
        assert env.sessions_by_key["oauth:grok-live-pin-test"].agent_id == uid_0

        env.identity_step._transport_identity_cache.clear()
        _, _, rebound_ctx = await env.identity_step.resolve_identity(
            "process_agent_update",
            {"response_text": "chat 1 after bind_session"},
            env.DispatchContext(),
        )
        assert rebound_ctx.bound_agent_id == uid_1


@pytest.mark.asyncio
async def test_bind_session_moves_the_model_scoped_oauth_pin_to_its_target(monkeypatch):
    """Codex [P1] on 05459500a: chats A and B onboard with model_type="grok-4"
    through one OAuth connector, so each onboard pins the model-scoped key as
    well as the unscoped one. Binding back to A must move the pin a call that
    names its model looks up first; refreshing only the unscoped pin left that
    call, and its non-strict writes, on B while bind_session reported bound."""
    async with _live_oauth_pin_env(monkeypatch, "oauth:grok-scoped-bind-test") as env:
        chat_a = await _onboard(env, {"force_new": True, "model_type": "grok-4"})
        chat_b = await _onboard(env, {"force_new": True, "model_type": "grok-4"})
        assert await _next_call_agent(env, {"model_type": "grok-4"}) == chat_b["uuid"]

        bound = json.loads((await env.handlers.handle_bind_session(
            {"client_session_id": chat_a["client_session_id"], "resume": True}
        ))[0].text)
        assert bound["bound"] is True, bound

        assert await _next_call_agent(
            env, {"response_text": "after bind", "model_type": "grok-4"}
        ) == chat_a["uuid"]
        assert await _next_call_agent(
            env, {"response_text": "after bind", "client_hint": "unknown"}
        ) == chat_a["uuid"]
        assert await _next_call_agent(
            env, {"response_text": "after bind", "client_hint": "unknown", "model_type": "grok-4"}
        ) == chat_a["uuid"]
        assert await _next_call_agent(env, {"response_text": "after bind"}) == chat_a["uuid"]

        # Fail closed if the durable identity metadata lookup fails during bind_session:
        # never report bound=True with only an unscoped pin updated!
        with patch.object(
            env.handlers,
            "get_db",
            return_value=SimpleNamespace(
                get_identity=AsyncMock(side_effect=RuntimeError("db transient failure"))
            ),
        ):
            refused = json.loads((await env.handlers.handle_bind_session(
                {"client_session_id": chat_b["client_session_id"], "resume": True}
            ))[0].text)
        assert refused["bound"] is False, refused
        assert refused["rebind_refused"] == "pin_scope_unavailable"
        assert await _next_call_agent(env, {"response_text": "unchanged"}) == chat_a["uuid"]

        # Partial-failure regression (Codex [P1] on 7b81f7262): if Redis disconnects
        # mid-update while rebinding from A to B, NO subset of scoped/unscoped pins
        # may move to B while others stay on A!
        env.redis.fail_on_pipeline_op = 2
        try:
            failed_bind = json.loads((await env.handlers.handle_bind_session(
                {"client_session_id": chat_b["client_session_id"], "resume": True}
            ))[0].text)
        finally:
            env.redis.fail_on_pipeline_op = None
        assert failed_bind["bound"] is False, failed_bind
        assert failed_bind["rebind_refused"] == "pin_store_unavailable"
        assert await _next_call_agent(
            env, {"response_text": "still a", "client_hint": "unknown", "model_type": "grok-4"}
        ) == chat_a["uuid"]
        assert await _next_call_agent(
            env, {"response_text": "still a", "model_type": "grok-4"}
        ) == chat_a["uuid"]
        assert await _next_call_agent(env, {"response_text": "still a"}) == chat_a["uuid"]

        # Current-caller transport hint regression (Codex [P1] on ce9c89b2f):
        # if chat C onboards with client_hint="grok", model_type="grok-4" and
        # chat A (originally client_hint="unknown") rebinds from a request whose
        # transport carries client_hint="grok", BOTH A's historical scope AND
        # the current caller's oauth:<client>|grok|grok scope move atomically!
        chat_c = await _onboard(
            env, {"force_new": True, "client_hint": "grok", "model_type": "grok-4"}
        )
        assert await _next_call_agent(
            env, {"client_hint": "grok", "model_type": "grok-4"}
        ) == chat_c["uuid"]

        grok_hint_tok = set_session_signals(
            _oauth_signals(
                oauth_client_id="oauth:grok-scoped-bind-test",
                user_agent="grok-cli/0.4.2",
                client_hint="grok_cli",
            )
        )
        try:
            rebound_from_grok_transport = json.loads((await env.handlers.handle_bind_session(
                {"client_session_id": chat_a["client_session_id"], "client_hint": "grok", "resume": True}
            ))[0].text)
            assert rebound_from_grok_transport["bound"] is True, rebound_from_grok_transport
            assert await _next_call_agent(
                env, {"client_hint": "grok", "model_type": "grok-4"}
            ) == chat_a["uuid"]
            assert await _next_call_agent(
                env, {"client_hint": "grok_cli", "model_type": "grok-4"}
            ) == chat_a["uuid"]
            assert await _next_call_agent(
                env, {"client_hint": "unknown", "model_type": "grok-4"}
            ) == chat_a["uuid"]
        finally:
            reset_session_signals(grok_hint_tok)


@pytest.mark.asyncio
async def test_rest_injected_pin_does_not_carry_a_fresh_onboard_onto_the_pinned_thread(
    monkeypatch,
):
    """Codex [P1] on 05459500a: for a stateless REST caller the route copies
    the live onboard pin into client_session_id, flagged transport-injected
    with the pin's source. A fresh onboard must still get its own thread and
    take the pin, so argument-less follow-ups reach the new agent rather than
    the one onboarded before it."""
    from src.mcp_handlers.context import (
        reset_csid_injected_source,
        set_csid_injected_source,
    )

    async with _live_oauth_pin_env(monkeypatch, "oauth:grok-rest-pin-test") as env:
        first = await _onboard(env, {"force_new": True})
        first_thread = env.agents_by_uuid[first["uuid"]]["thread_id"]

        # What http_routes/tools._inject_http_client_session leaves behind
        # when the request carried no session of its own and the pin answered.
        injected = set_csid_transport_injected(True)
        source = set_csid_injected_source("pinned_onboard_session")
        try:
            second = await _onboard(
                env,
                {"force_new": True, "client_session_id": first["client_session_id"]},
            )
        finally:
            reset_csid_injected_source(source)
            reset_csid_transport_injected(injected)

        assert second["uuid"] != first["uuid"]
        assert env.agents_by_uuid[second["uuid"]]["thread_id"] != first_thread
        assert await _next_call_agent(env, {"response_text": "follow-up"}) == second["uuid"]


@pytest.mark.asyncio
async def test_rest_prebind_does_not_stamp_agent_id_onto_unnamed_use_tool(monkeypatch):
    """Codex [P2] on 71aa0d5bc: over REST, _resolve_http_bound_agent resolves the
    caller into context but must NOT leave agent_id=caller stamped onto an
    outer use_tool call that omitted agent_id — otherwise nested
    get_governance_metrics(agent_id=B) falsely triggers IDENTITY_CONFLICT."""
    from src.http_routes import access as http_access
    from src.mcp_handlers.introspection.tool_introspection import (
        merge_use_tool_outer_identity,
    )

    caller_uuid = "11111111-2222-3333-4444-555555555555"
    target_uuid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"

    async def fake_resolve_caller(arguments, signals, tool_name):
        arguments.setdefault("agent_id", caller_uuid)
        return caller_uuid

    monkeypatch.setattr(http_access, "_resolve_http_bound_caller", fake_resolve_caller)
    outer_args = {
        "tool_name": "get_governance_metrics",
        "continuity_token": "tok-for-caller",
        "arguments": {"agent_id": target_uuid},
    }
    resolved = await http_access._resolve_http_bound_agent(
        "use_tool", outer_args, _oauth_signals(transport="rest")
    )
    assert resolved == caller_uuid
    assert "agent_id" not in outer_args

    merged, conflict_err = merge_use_tool_outer_identity(
        "get_governance_metrics",
        dict(outer_args["arguments"]),
        outer_args,
        csid_transport_injected=False,
        forward_client_session_id=False,
    )
    assert conflict_err is None
    assert merged["agent_id"] == target_uuid


@pytest.mark.asyncio
async def test_caller_supplied_oauth_client_session_id_cannot_write_oauth_onboard_pin(
    monkeypatch,
):
    """Claude [P2] on ffba6edd1: an explicit client_session_id='oauth:<victim>'
    on a non-OAuth request must not pass through _extract_base_fingerprint and
    plant an onboard pin under the OAuth client's principal key."""
    from src.mcp_handlers.identity import session as id_session

    assert id_session._extract_base_fingerprint("oauth:victim") is None
    assert id_session.extract_base_fingerprint("oauth:victim") is None
    assert (
        id_session._extract_base_fingerprint("oauth:victim", allow_oauth=True)
        == "oauth:victim"
    )
    assert (
        id_session.extract_base_fingerprint("oauth:victim", allow_oauth=True)
        == "oauth:victim"
    )

    async with _live_oauth_pin_env(monkeypatch, "oauth:grok-live-pin-test") as env:
        non_oauth_tok = set_session_signals(
            SessionSignals(
                transport="http",
                ip_ua_fingerprint="203.0.113.5:deadbe",
                user_agent="curl/8.0",
            )
        )
        try:
            onboard_payload = await _onboard(
                env,
                {"force_new": True, "client_session_id": "oauth:victim-connector"},
            )
        finally:
            reset_session_signals(non_oauth_tok)

        assert onboard_payload.get("success") is True, onboard_payload
        assert onboard_payload.get("uuid") in env.agents_by_uuid, onboard_payload
        assert not any(
            k.startswith("recent_onboard:oauth:") for k in env.redis.store
        ), env.redis.store
