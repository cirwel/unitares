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


@pytest.mark.asyncio
async def test_live_redis_same_model_oauth_chats_rotate_pin_and_never_share_threads(
    monkeypatch,
):
    """Regression test for Claude Round-2 [P1]: with live Redis, repeated
    same-model start_session(force_new=true) calls on one OAuth connector must
    rotate the onboard pin to each newer chat AND assign distinct thread_ids
    (even when derive_session_key hits the prior chat's pin)."""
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

    class FakeRawRedis:
        def __init__(self):
            self.store: dict[str, str] = {}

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
            seen_threads: list[str] = []
            onboarded_chats: list[tuple[str, str]] = []
            for idx in range(3):
                r = await handlers.handle_onboard_v2(
                    {"force_new": True, "model_type": "grok-4"}
                )
                p = json.loads(r[0].text)
                uid = p["uuid"]
                onboarded_chats.append((uid, p["client_session_id"]))
                seen_threads.append(agents_by_uuid[uid]["thread_id"])

                # Clear sticky cache so follow-up stateless call must resolve via live Redis pin!
                identity_step._transport_identity_cache.clear()
                _, _, ctx = await identity_step.resolve_identity(
                    "process_agent_update",
                    {"response_text": f"chat {idx}"},
                    DispatchContext(),
                )
                assert ctx.bound_agent_id == uid, f"chat {idx} pin failed to rotate to {uid}"

            assert len(set(seen_threads)) == 3, f"threads collided across same-model chats: {seen_threads}"

            # Chat 1 calling bind_session(client_session_id=csid_1) while Chat 2 holds the live
            # OAuth pin must succeed via TTL-bounded pin refresh WITHOUT overwriting the durable
            # oauth:<client> session row!
            uid_0, _ = onboarded_chats[0]
            uid_1, csid_1 = onboarded_chats[1]
            bind_res = await handlers.handle_bind_session(
                {"client_session_id": csid_1, "resume": True}
            )
            bind_payload = json.loads(bind_res[0].text)
            assert bind_payload["bound"] is True, bind_payload
            assert bind_payload.get("rebind_refused") is None
            assert sessions_by_key["oauth:grok-live-pin-test"].agent_id == uid_0

            identity_step._transport_identity_cache.clear()
            _, _, rebound_ctx = await identity_step.resolve_identity(
                "process_agent_update",
                {"response_text": "chat 1 after bind_session"},
                DispatchContext(),
            )
            assert rebound_ctx.bound_agent_id == uid_1

            # Scoped follow-up carrying model_type="grok-4" must ALSO resolve to uid_1
            # rather than stale Chat 2 scoped pin (Codex [P1] #1)!
            identity_step._transport_identity_cache.clear()
            _, _, rebound_scoped_ctx = await identity_step.resolve_identity(
                "process_agent_update",
                {"response_text": "chat 1 scoped after bind_session", "model_type": "grok-4"},
                DispatchContext(),
            )
            assert rebound_scoped_ctx.bound_agent_id == uid_1

            # Even if Redis evicted recent_onboard_scopes, binding Chat 0 restores
            # its scoped pin via core.identities metadata fallback!
            uid_0, csid_0 = onboarded_chats[0]
            for k in list(fake_redis.store):
                if k.startswith("recent_onboard_scopes:"):
                    del fake_redis.store[k]
            bind_0 = await handlers.handle_bind_session(
                {"client_session_id": csid_0, "resume": True}
            )
            assert json.loads(bind_0[0].text)["bound"] is True
            identity_step._transport_identity_cache.clear()
            _, _, rebound_0_scoped = await identity_step.resolve_identity(
                "process_agent_update",
                {"response_text": "chat 0 scoped after db fallback bind", "model_type": "grok-4"},
                DispatchContext(),
            )
            assert rebound_0_scoped.bound_agent_id == uid_0
    finally:
        reset_csid_transport_injected(csid_tok)
        reset_session_signals(sig_tok)


@pytest.mark.asyncio
async def test_rest_injected_oauth_pins_preserve_fresh_thread_isolation_and_pin_rotation(
    monkeypatch,
):
    """Regression test for Codex [P1] #2: when REST _inject_http_client_session
    injects a pinned OAuth session ID into arguments, repeated force_new=true
    onboards must still mint distinct threads AND rotate the OAuth onboard pin."""
    import src.continuity_secret as continuity_secret
    from src.http_routes import access as http_access
    from src.http_routes.tools import _inject_http_client_session
    from src.mcp_handlers.context import (
        reset_csid_injected_source,
        set_csid_injected_source,
    )
    from src.mcp_handlers.identity import handlers
    from src.mcp_handlers.identity import persistence as id_persistence
    from src.mcp_handlers.identity import resolution as id_resolution
    from src.mcp_handlers.identity import shared as id_shared
    from src.mcp_handlers.identity import stable_session as id_stable_session

    monkeypatch.setattr(continuity_secret, "_held", None)
    monkeypatch.setenv(
        "UNITARES_CONTINUITY_TOKEN_SECRET", "grok-test-continuity-secret-32b!!"
    )
    monkeypatch.setenv("STRICT_IDENTITY_REQUIRED", "false")
    monkeypatch.setattr(id_shared, "_session_identities", {})

    class FakeRawRedis:
        def __init__(self):
            self.store: dict[str, str] = {}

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
    db.create_or_get_thread = AsyncMock(
        side_effect=lambda tid, *a, **k: {"thread_id": tid, "created": True, "next_node_seq": 1}
    )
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

    rest_signals = _oauth_signals(
        oauth_client_id="oauth:rest-connector-pin",
        user_agent="generic-rest-gateway/1.0",
        transport="rest",
    )
    fake_request = SimpleNamespace(
        headers={"user-agent": "generic-rest-gateway/1.0"},
        client=SimpleNamespace(host="198.51.100.77"),
        scope={},
        state=SimpleNamespace(),
    )
    monkeypatch.setattr(
        http_access, "_build_http_session_signals", lambda _req: rest_signals
    )

    srv = SimpleNamespace(agent_metadata={}, load_metadata_async=AsyncMock())
    sig_tok = set_session_signals(rest_signals)
    csid_tok = set_csid_transport_injected(False)
    inj_tok = set_csid_injected_source(None)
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
             patch.object(handlers, "_perform_session_bind", fake_perform_bind), \
             patch.object(handlers, "_finalize_onboard_lineage", AsyncMock(return_value=(None, "no_lineage_declared"))), \
             patch.object(handlers, "_stamp_default_tags_on_onboard", AsyncMock(return_value=["ephemeral"])), \
             patch.object(handlers, "_get_recorded_onboard_provenance", AsyncMock(return_value=(None, None))):
            seen_threads: list[str] = []
            seen_csids: list[str] = []

            for call_args in (
                {"force_new": True},
                {"force_new": True},
                {"force_new": True, "model_type": "grok-4"},
            ):
                args = dict(call_args)
                await _inject_http_client_session(fake_request, args)
                res = await handlers.handle_onboard_v2(args)
                payload = json.loads(res[0].text)
                uid = payload["uuid"]
                csid = payload["client_session_id"]
                seen_csids.append(csid)
                seen_threads.append(agents_by_uuid[uid]["thread_id"])

                # Argument-less REST follow-up call must resolve to the newly onboarded chat!
                followup_args: dict = {"response_text": "rest follow-up"}
                injected_followup = await _inject_http_client_session(
                    fake_request, followup_args
                )
                assert injected_followup == csid, (
                    f"REST pin did not rotate to {csid}; got {injected_followup}"
                )

            assert len(set(seen_threads)) == 3, (
                f"REST-injected OAuth onboards shared threads: {seen_threads}"
            )
            assert len(set(seen_csids)) == 3
    finally:
        reset_csid_injected_source(inj_tok)
        reset_csid_transport_injected(csid_tok)
        reset_session_signals(sig_tok)
