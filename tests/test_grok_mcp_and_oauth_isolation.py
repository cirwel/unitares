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

    # review_gate classifies Grok under `xai` without false positives, while
    # keeping `grok/` unpromoted in branch_author_family.
    rg_path = Path(__file__).resolve().parents[1] / "scripts" / "dev" / "review_gate.py"
    spec = importlib.util.spec_from_file_location("rg_grok_check", rg_path)
    rg = importlib.util.module_from_spec(spec)
    sys.modules["rg_grok_check"] = rg
    try:
        spec.loader.exec_module(rg)
    finally:
        sys.modules.pop("rg_grok_check", None)
    assert rg.reviewer_family("grok-4") == "xai"
    assert rg.reviewer_family("grok-cli/0.4.2") is None
    assert rg.reviewer_family("grok-family") is None
    assert rg.reviewer_family("grok-build") is None
    assert rg.reviewer_family("xai-reviewer") is None
    assert rg.reviewer_family("grokking-python") is None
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

    bindings_by_key: dict[str, dict] = {}

    async def fake_upsert_binding(session_key, agent_uuid, **kw):
        if kw.get("mint_guard") and session_key in bindings_by_key and bindings_by_key[session_key]["agent_uuid"] != agent_uuid:
            return "blocked"
        bindings_by_key[session_key] = {
            "session_key": session_key,
            "agent_uuid": agent_uuid,
            "public_agent_id": kw.get("public_agent_id"),
            "display_agent_id": kw.get("display_agent_id"),
            "bind_ip_ua": kw.get("bind_ip_ua"),
        }
        return "inserted"

    db = MagicMock()
    db.create_or_get_thread = AsyncMock(side_effect=lambda tid, *a, **k: {"thread_id": tid, "created": True, "next_node_seq": 1})
    db.claim_thread_position = AsyncMock(return_value=1)
    db.get_thread_nodes = AsyncMock(return_value=[])
    db.get_agent_thread_info = AsyncMock(return_value=None)
    db.get_identity = AsyncMock(side_effect=lambda uid: identities_by_uuid.get(uid))
    db.get_agent = AsyncMock(side_effect=lambda uid: agents_by_uuid.get(uid))
    db.get_session = AsyncMock(side_effect=lambda sk: sessions_by_key.get(sk))
    db.get_session_binding = AsyncMock(side_effect=lambda sk: bindings_by_key.get(sk))
    db.upsert_session_binding = AsyncMock(side_effect=fake_upsert_binding)
    db.refresh_session_binding_ttl = AsyncMock(return_value=True)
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

    # Under STRICT_IDENTITY_REQUIRED=true (default), neither chat binds the
    # shared oauth:<client_id> application principal in core.sessions or
    # _session_identities; each persists under its own client_session_id,
    # while set_onboard_pin still pins under "oauth:grok-web-connector".
    assert "oauth:grok-web-connector" not in sessions_by_key
    assert "oauth:grok-web-connector" not in id_shared._session_identities
    assert sessions_by_key[p1["client_session_id"]].agent_id == p1["uuid"]
    assert sessions_by_key[p2["client_session_id"]].agent_id == p2["uuid"]
    assert [fp for fp, _, _ in pin_calls] == [
        "oauth:grok-web-connector",
        "oauth:grok-web-connector",
    ]

    # Durable core.agents.label AND core.identities.metadata preserve generated public_agent_id and label
    # on BOTH resolve_session_identity(persist=True) and resolve_session_identity(persist=False)+ensure_agent_persisted!
    checked = [
        (p1["uuid"], p1["agent_id"], sessions_by_key[p1["client_session_id"]].client_info),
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

    bindings_by_key: dict[str, dict] = {}

    async def fake_upsert_binding(session_key, agent_uuid, **kw):
        if kw.get("mint_guard") and session_key in bindings_by_key and bindings_by_key[session_key]["agent_uuid"] != agent_uuid:
            return "blocked"
        bindings_by_key[session_key] = {
            "session_key": session_key,
            "agent_uuid": agent_uuid,
            "public_agent_id": kw.get("public_agent_id"),
            "display_agent_id": kw.get("display_agent_id"),
            "bind_ip_ua": kw.get("bind_ip_ua"),
        }
        return "inserted"

    db = MagicMock()
    db.create_or_get_thread = AsyncMock(side_effect=lambda tid, *a, **k: {"thread_id": tid, "created": True, "next_node_seq": 1})
    db.claim_thread_position = AsyncMock(return_value=1)
    db.get_thread_nodes = AsyncMock(return_value=[])
    db.get_agent_thread_info = AsyncMock(return_value=None)
    db.get_identity = AsyncMock(side_effect=lambda uid: identities_by_uuid.get(uid))
    db.get_agent = AsyncMock(side_effect=lambda uid: agents_by_uuid.get(uid))
    db.get_session = AsyncMock(side_effect=lambda sk: sessions_by_key.get(sk))
    db.get_session_binding = AsyncMock(side_effect=lambda sk: bindings_by_key.get(sk))
    db.upsert_session_binding = AsyncMock(side_effect=fake_upsert_binding)
    db.refresh_session_binding_ttl = AsyncMock(return_value=True)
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

    bindings_by_key: dict[str, dict] = {}

    async def fake_upsert_binding(session_key, agent_uuid, **kw):
        if kw.get("mint_guard") and session_key in bindings_by_key and bindings_by_key[session_key]["agent_uuid"] != agent_uuid:
            return "blocked"
        bindings_by_key[session_key] = {
            "session_key": session_key,
            "agent_uuid": agent_uuid,
            "public_agent_id": kw.get("public_agent_id"),
            "display_agent_id": kw.get("display_agent_id"),
            "bind_ip_ua": kw.get("bind_ip_ua"),
        }
        return "inserted"

    db = MagicMock()
    db.create_or_get_thread = AsyncMock(side_effect=lambda tid, *a, **k: {"thread_id": tid, "created": True, "next_node_seq": 1})
    db.claim_thread_position = AsyncMock(return_value=1)
    db.get_thread_nodes = AsyncMock(return_value=[])
    db.get_agent_thread_info = AsyncMock(return_value=None)
    db.get_identity = AsyncMock(side_effect=lambda uid: identities_by_uuid.get(uid))
    db.get_agent = AsyncMock(side_effect=lambda uid: agents_by_uuid.get(uid))
    db.get_session = AsyncMock(side_effect=lambda sk: sessions_by_key.get(sk))
    db.get_session_binding = AsyncMock(side_effect=lambda sk: bindings_by_key.get(sk))
    db.upsert_session_binding = AsyncMock(side_effect=fake_upsert_binding)
    db.refresh_session_binding_ttl = AsyncMock(return_value=True)
    db.upsert_identity = AsyncMock(side_effect=fake_upsert_identity)
    db.upsert_agent = AsyncMock(side_effect=fake_upsert_agent)
    db.create_session = AsyncMock(side_effect=fake_create_session)
    db.update_session_activity = AsyncMock(return_value=True)
    db.is_substrate_earned = AsyncMock(return_value=False)

    monkeypatch.setenv("REDIS_ENABLED", "1")
    srv = SimpleNamespace(agent_metadata={}, load_metadata_async=AsyncMock())
    sig_tok = set_session_signals(
        _oauth_signals(
            oauth_client_id=oauth_client_id,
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


@pytest.mark.asyncio
async def test_strict_mode_refuses_legacy_bare_oauth_session_without_sliding_ttl(
    monkeypatch,
):
    """Regression for 2026-12-25 Grok/Claude incident: even if a legacy
    core.sessions or Redis row exists for bare oauth:<client_id>, strict mode
    must refuse resuming it and must never refresh its TTL."""
    from src.mcp_handlers.identity import resolution as id_resolution

    monkeypatch.setenv("STRICT_IDENTITY_REQUIRED", "true")
    fake_redis = MagicMock()
    fake_redis.get = AsyncMock(
        return_value={"agent_id": OTHER_UUID, "bind_ip_ua": "160.79.106.117:d20c2f"}
    )
    fake_db = MagicMock()
    fake_db.init = AsyncMock()
    fake_db.get_session = AsyncMock(
        return_value=SimpleNamespace(
            session_id="oauth:legacy-shared",
            agent_id=OTHER_UUID,
            is_active=True,
            expires_at=None,
        )
    )
    fake_db.update_session_activity = AsyncMock(return_value=True)
    refresh_mock = AsyncMock()

    with patch.object(id_resolution, "_get_redis", return_value=fake_redis), \
         patch.object(id_resolution, "get_db", return_value=fake_db), \
         patch.object(id_resolution, "_refresh_session_ttl", refresh_mock):
        res = await id_resolution.resolve_session_identity(
            "oauth:legacy-shared", resume=True
        )

    assert res["resume_failed"] is True
    assert res["error"] == "session_resolve_miss"
    assert res["reason"] == "oauth_shared_principal_non_resumable"
    fake_redis.get.assert_not_awaited()
    fake_db.get_session.assert_not_awaited()
    fake_db.update_session_activity.assert_not_awaited()
    refresh_mock.assert_not_awaited()

    # Even with token_agent_uuid set (e.g., expired token in log mode), PATH 1/2
    # must NOT be entered for bare oauth:<client_id>; fall straight to PATH 2.8.
    with patch.object(id_resolution, "_get_redis", return_value=fake_redis), \
         patch.object(id_resolution, "get_db", return_value=fake_db), \
         patch.object(id_resolution, "_agent_exists_in_postgres", AsyncMock(return_value=True)), \
         patch.object(id_resolution, "_get_agent_status", AsyncMock(return_value="active")), \
         patch.object(id_resolution, "_get_agent_id_from_metadata", AsyncMock(return_value="Agent_B")), \
         patch.object(id_resolution, "_get_agent_label", AsyncMock(return_value="agent-b")), \
         patch.object(id_resolution, "_cache_session", AsyncMock()) as cache_mock:
        rebind = await id_resolution.resolve_session_identity(
            "oauth:legacy-shared", resume=True, token_agent_uuid=AGENT_UUID
        )
    assert rebind["source"] == "token_rebind"
    assert rebind["agent_uuid"] == AGENT_UUID
    fake_redis.get.assert_not_awaited()
    fake_db.get_session.assert_not_awaited()
    cache_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_nonstrict_oauth_session_rejects_cross_ua_family_even_in_log_mode(
    monkeypatch,
):
    """Even in non-strict + log fingerprint mode, a different User-Agent hash on
    a shared oauth:<client_id> (e.g. Grok hitting Claude's row) must fail
    closed, while same-UA cloud IP rotation remains allowed."""
    from src.mcp_handlers.identity import resolution as id_resolution

    monkeypatch.setenv("STRICT_IDENTITY_REQUIRED", "false")
    monkeypatch.setenv("UNITARES_SESSION_FINGERPRINT_CHECK", "log")

    # Cross-UA mismatch (Claude d20c2f vs Grok 2607b6) -> fail closed!
    grok_tok = set_session_signals(
        _oauth_signals(
            oauth_client_id="oauth:shared-static",
            ip_ua_fingerprint="34.86.22.146:2607b6",
            user_agent="grok-connectors-manager/0.1.0",
        )
    )
    try:
        rejected = await id_resolution._fingerprint_hijack_check(
            "oauth:shared-static", "160.79.106.117:d20c2f", OTHER_UUID
        )
        assert rejected is True
    finally:
        reset_session_signals(grok_tok)

    # Same-UA egress IP rotation (Claude 160.79.106.117 -> 160.79.106.81) -> allowed in log mode
    claude_tok = set_session_signals(
        _oauth_signals(
            oauth_client_id="oauth:shared-static",
            ip_ua_fingerprint="160.79.106.81:d20c2f",
            user_agent="claude-web/1.0",
        )
    )
    try:
        rejected = await id_resolution._fingerprint_hijack_check(
            "oauth:shared-static", "160.79.106.117:d20c2f", OTHER_UUID
        )
        assert rejected is False
    finally:
        reset_session_signals(claude_tok)


@pytest.mark.asyncio
async def test_pg_path2_refuses_inactive_and_expired_sessions(monkeypatch):
    """PATH 2 must never resurrect an inactive or expired core.sessions row,
    while active unexpired rows still resume."""
    from datetime import datetime, timedelta, timezone
    from src.mcp_handlers.identity import resolution as id_resolution

    now = datetime.now(timezone.utc)
    for label, record in (
        (
            "inactive",
            SimpleNamespace(
                session_id="csid:ended-1",
                agent_id=OTHER_UUID,
                is_active=False,
                expires_at=now + timedelta(hours=12),
            ),
        ),
        (
            "expired",
            SimpleNamespace(
                session_id="csid:expired-1",
                agent_id=OTHER_UUID,
                is_active=True,
                expires_at=now - timedelta(minutes=5),
            ),
        ),
    ):
        fake_db = MagicMock()
        fake_db.init = AsyncMock()
        fake_db.get_session = AsyncMock(return_value=record)
        fake_db.update_session_activity = AsyncMock(return_value=True)
        cache_mock = AsyncMock()
        with patch.object(id_resolution, "_get_redis", return_value=None), \
             patch.object(id_resolution, "get_db", return_value=fake_db), \
             patch.object(id_resolution, "_cache_session", cache_mock):
            res = await id_resolution.resolve_session_identity(
                record.session_id, resume=True
            )
        fake_db.get_session.assert_awaited_once_with(record.session_id)
        assert res["resume_failed"] is True, label
        assert res["error"] == "session_resolve_miss", label
        assert res.get("reason") != "pg_lookup_exception", label
        cache_mock.assert_not_awaited()
        fake_db.update_session_activity.assert_not_awaited()

    # Positive control: active unexpired row resumes via PATH 2 postgres.
    active_rec = SimpleNamespace(
        session_id="csid:active-1",
        agent_id=OTHER_UUID,
        is_active=True,
        expires_at=now + timedelta(hours=12),
    )
    active_db = MagicMock()
    active_db.init = AsyncMock()
    active_db.get_session = AsyncMock(return_value=active_rec)
    active_db.update_session_activity = AsyncMock(return_value=True)
    with patch.object(id_resolution, "_get_redis", return_value=None), \
         patch.object(id_resolution, "get_db", return_value=active_db), \
         patch.object(id_resolution, "_substrate_http_reject", AsyncMock(return_value=None)), \
         patch.object(id_resolution, "_get_agent_id_from_metadata", AsyncMock(return_value="Active_1")), \
         patch.object(id_resolution, "_get_agent_label", AsyncMock(return_value="active-1")), \
         patch.object(id_resolution, "_get_agent_status", AsyncMock(return_value="active")), \
         patch.object(id_resolution, "_soft_verify_trajectory", AsyncMock(return_value={})), \
         patch.object(id_resolution, "_cache_session", AsyncMock()) as warm_mock:
        ok = await id_resolution.resolve_session_identity(active_rec.session_id, resume=True)
    active_db.get_session.assert_awaited_once_with(active_rec.session_id)
    assert ok.get("resume_failed") is None
    assert ok["source"] == "postgres"
    assert ok["agent_uuid"] == OTHER_UUID
    warm_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_caller_supplied_inferred_key_in_client_session_id_is_not_caller_asserted():
    """Passing oauth:<client> or IP:ua6 as client_session_id or X-Session-ID
    must never launder a shared principal into caller_asserted proof or bypass
    the #945 pre_onboard read short-circuit."""
    from src.http_routes.access import _explicit_bind_corroboration
    import uuid
    from src.mcp_handlers.context import reset_session_context
    from src.mcp_handlers.identity.session import (
        bind_destination_refusal,
        derive_session_key_with_source,
    )
    from src.mcp_handlers.middleware import DispatchContext, identity_step

    sig_tok = set_session_signals(_oauth_signals(oauth_client_id="oauth:shared-static"))
    csid_tok = set_csid_transport_injected(False)
    try:
        for spoofed in ("oauth:shared-static", "160.79.106.117:d20c2f", "ua:d20c2f", "stdio:1234"):
            args = {"client_session_id": spoofed}
            key, source = await derive_session_key_with_source(
                _oauth_signals(oauth_client_id="oauth:shared-static"),
                args,
            )
            assert source != "explicit_client_session_id", (spoofed, source)
            assert source != "explicit_client_session_id_scoped", (spoofed, source)
            assert get_session_proof_origin() == "server_inferred", spoofed
            assert key == "oauth:shared-static"
            # Spoofed value popped so #945 / S13 cannot treat it as caller proof.
            assert "client_session_id" not in args

        # X-Session-ID and X-Client-Id headers carrying inferred shapes are also ignored.
        hdr_sig = _oauth_signals(
            oauth_client_id="oauth:shared-static",
            x_session_id="oauth:shared-static",
            x_client_id="160.79.106.117:d20c2f",
        )
        hdr_key, hdr_src = await derive_session_key_with_source(hdr_sig, {})
        assert hdr_src == "oauth_client_id"
        assert hdr_key == "oauth:shared-static"
        assert get_session_proof_origin() == "server_inferred"

        # #945 pre_onboard read carrying spoofed client_session_id='oauth:...'
        # must still short-circuit unbound (never resolve a sibling pin!).
        mock_resolve = AsyncMock()
        with patch("src.mcp_handlers.identity.handlers.resolve_session_identity", mock_resolve):
            _, _, ctx = await identity_step.resolve_identity(
                "check_working_state",
                {"client_session_id": "oauth:shared-static"},
                DispatchContext(),
            )
        try:
            assert ctx.bound_agent_id is None
            mock_resolve.assert_not_awaited()
        finally:
            reset_session_context(ctx.context_token)

        # REST _explicit_bind_corroboration must refuse inferred shapes too.
        assert await _explicit_bind_corroboration(
            {"agent_id": OTHER_UUID, "client_session_id": "160.79.106.117:d20c2f"}
        ) == "none"

        # bind_destination_refusal must refuse oauth:* whether arriving via
        # X-Session-ID or bare oauth_client_id while isolation is enabled.
        assert bind_destination_refusal(
            AGENT_UUID, "oauth:shared-static", key_source="x_session_id"
        ) == "oauth_shared_principal"
        assert bind_destination_refusal(
            AGENT_UUID, "oauth:shared-static", key_source="oauth_client_id"
        ) == "oauth_shared_principal"
    finally:
        reset_csid_transport_injected(csid_tok)
        reset_session_signals(sig_tok)


@pytest.mark.asyncio
async def test_start_session_force_new_skips_middleware_resume_and_initializes_context():
    """start_session(force_new=true), onboard(parent_agent_id=...), and
    identity(force_new=true) without an explicit credential must skip both sticky
    cache and middleware resolve_session_identity(resume=True)."""
    from src.mcp_handlers.context import (
        get_context_agent_id,
        reset_session_context,
        update_context_agent_id,
    )
    from src.mcp_handlers.middleware import DispatchContext, identity_step

    sig_tok = set_session_signals(
        SessionSignals(
            transport="mcp",
            mcp_session_id="mcp-sticky-1",
            ip_ua_fingerprint="127.0.0.1:abcdef",
            user_agent="claude-code/1.0",
        )
    )
    try:
        for tool, args in (
            ("start_session", {"force_new": True}),
            ("onboard", {"parent_agent_id": OTHER_UUID}),
            ("identity", {"force_new": True}),
        ):
            identity_step.update_transport_binding(
                "sticky:127.0.0.1:abcdef:mcp-sticky-1", OTHER_UUID, "mcp:mcp-sticky-1", "redis"
            )
            mock_resolve = AsyncMock()
            with patch("src.mcp_handlers.identity.handlers.resolve_session_identity", mock_resolve):
                _, _, ctx = await identity_step.resolve_identity(tool, dict(args), DispatchContext())
            try:
                assert ctx.bound_agent_id is None, (tool, args)
                assert ctx.session_key == "mcp:mcp-sticky-1", (tool, args)
                assert "sticky:127.0.0.1:abcdef:mcp-sticky-1" not in identity_step._transport_identity_cache
                mock_resolve.assert_not_awaited()
                # Context must be initialized so handler update_context_agent_id works.
                update_context_agent_id(AGENT_UUID)
                assert get_context_agent_id() == AGENT_UUID
            finally:
                reset_session_context(ctx.context_token)

        # Follow-up parity on a reused Mcp-Session-Id connection already bound
        # to OTHER_UUID: after start_session(force_new=True) mints AGENT_UUID,
        # post-handler sticky rebind stores session_key="mcp:mcp-sticky-1" (not
        # make_client_session_id(AGENT_UUID)), so a follow-up bare identity()
        # matches _middleware_identity_for_session and returns AGENT_UUID, not OTHER_UUID.
        from src.mcp_handlers.identity.handlers import _middleware_identity_for_session

        mock_resolve = AsyncMock()
        with patch("src.mcp_handlers.identity.handlers.resolve_session_identity", mock_resolve):
            _, _, ctx = await identity_step.resolve_identity(
                "start_session", {"force_new": True}, DispatchContext()
            )
            try:
                update_context_agent_id(AGENT_UUID)
                identity_step.update_transport_binding(
                    ctx._transport_key,
                    AGENT_UUID,
                    ctx.session_key,
                    "post_handler:start_session",
                    original_session_source="mcp_session_id",
                )
            finally:
                reset_session_context(ctx.context_token)

            _, id_args, id_ctx = await identity_step.resolve_identity(
                "identity", {}, DispatchContext()
            )
            try:
                assert id_ctx.bound_agent_id == AGENT_UUID
                mw = _middleware_identity_for_session(id_args, "mcp:mcp-sticky-1")
                assert mw is not None
                assert mw["agent_uuid"] == AGENT_UUID
            finally:
                reset_session_context(id_ctx.context_token)
    finally:
        identity_step._transport_identity_cache.clear()
        reset_session_signals(sig_tok)


@pytest.mark.asyncio
async def test_identity_with_client_session_id_still_resumes_through_validate_params(
    monkeypatch,
):
    """Regression for council P1 #1: IdentityParams.resume defaults to False, so
    validate_params injects resume=False on identity(client_session_id=...).
    _try_resume_by_session_key must still honor the binding instead of minting."""
    from src.mcp_handlers.identity import handlers
    from src.mcp_handlers.middleware import DispatchContext
    from src.mcp_handlers.middleware.params_step import validate_params

    args = {"client_session_id": "agent-123456789012-valid"}
    _, validated, _ = await validate_params("identity", args, DispatchContext())
    assert validated["resume"] is False

    resolved_existing = {
        "agent_uuid": AGENT_UUID,
        "agent_id": "Claude_20261225",
        "label": "existing-agent",
        "created": False,
        "persisted": True,
        "archived": False,
    }
    resp, existing = await handlers._try_resume_by_session_key(
        validated,
        base_session_key="agent-123456789012-valid",
        force_new=False,
        resume=validated["resume"],
        token_agent_uuid=None,
        model_type=None,
        resolved_identity=resolved_existing,
    )
    assert resp is not None
    assert existing is resolved_existing
    payload = json.loads(resp[0].text)
    assert payload["uuid"] == AGENT_UUID
    assert payload["resumed"] is True


@pytest.mark.asyncio
async def test_middleware_and_rest_injected_agent_id_do_not_leak_uuid_in_server_inferred_signature():
    """params_step.inject_identity, REST _preserve_explicit_target,
    require_agent_id FALLBACK 1, and _agent_uuid must not defeat
    compute_agent_signature's server_inferred UUID suppression."""
    from src.http_routes.access import _preserve_explicit_target
    from src.mcp_handlers.context import (
        is_agent_id_middleware_injected,
        reset_session_context,
        set_session_context,
        set_session_proof_origin,
        update_context_agent_id,
    )
    from src.mcp_handlers.middleware import DispatchContext
    from src.mcp_handlers.middleware.params_step import (
        inject_identity,
        remove_reserved_dispatch_keys,
    )
    from src.mcp_handlers.support.agent_auth import compute_agent_signature

    # 1) MCP inject_identity + _agent_uuid stripping
    ctx_tok = set_session_context(session_key="oauth:shared", agent_id=OTHER_UUID)
    update_context_agent_id(OTHER_UUID)
    set_session_proof_origin("server_inferred")
    try:
        args = {"action": "workspace_health", "_agent_uuid": OTHER_UUID}
        remove_reserved_dispatch_keys(args)
        assert "_agent_uuid" not in args

        dctx = DispatchContext(bound_agent_id=OTHER_UUID)
        await inject_identity("admin", args, dctx)
        assert args["agent_id"] == OTHER_UUID
        assert is_agent_id_middleware_injected() is True
        assert compute_agent_signature(arguments=args) == {"uuid": None}
        # Even if a handler wrote _agent_uuid back, server_inferred still suppresses.
        args["_agent_uuid"] = OTHER_UUID
        assert compute_agent_signature(arguments=args) == {"uuid": None}
    finally:
        set_session_proof_origin(None)
        reset_session_context(ctx_tok)

    # 2) REST _preserve_explicit_target
    rest_tok = set_session_context(session_key="oauth:shared", agent_id=OTHER_UUID)
    update_context_agent_id(OTHER_UUID)
    set_session_proof_origin("server_inferred")
    try:
        rest_args = {"action": "telemetry"}
        _preserve_explicit_target(rest_args, OTHER_UUID)
        assert rest_args["agent_id"] == OTHER_UUID
        assert is_agent_id_middleware_injected() is True
        assert compute_agent_signature(arguments=rest_args) == {"uuid": None}
    finally:
        set_session_proof_origin(None)
        reset_session_context(rest_tok)

    # 3) Different target agent_id on server_inferred must not leak context_bound_id
    tgt_tok = set_session_context(session_key="oauth:shared", agent_id=OTHER_UUID)
    update_context_agent_id(OTHER_UUID)
    set_session_proof_origin("server_inferred")
    try:
        assert compute_agent_signature(arguments={"agent_id": AGENT_UUID}) == {"uuid": None}
    finally:
        set_session_proof_origin(None)
        reset_session_context(tgt_tok)


@pytest.mark.asyncio
async def test_admin_connections_pre_onboard_and_admin_operator_actions_reject_server_inferred():
    """Unbound OAuth callers checking admin(action='connections') must stay
    unbound with no envelope UUID; admin telemetry/debug_context/reset_monitor
    must refuse server_inferred bindings and debug_context must redact keys."""
    from src.mcp_handlers.admin.handlers import (
        handle_debug_request_context,
        handle_get_connection_status,
    )
    from src.mcp_handlers.consolidated import handle_admin
    from src.mcp_handlers.context import (
        reset_session_context,
        set_session_context,
        set_session_proof_origin,
        update_context_agent_id,
    )
    from src.mcp_handlers.middleware import DispatchContext, identity_step

    sig_tok = set_session_signals(_oauth_signals(oauth_client_id="oauth:shared-static"))
    try:
        mock_resolve = AsyncMock()
        with patch("src.mcp_handlers.identity.handlers.resolve_session_identity", mock_resolve):
            _, _, ctx = await identity_step.resolve_identity(
                "admin", {"action": "connections"}, DispatchContext()
            )
        try:
            assert ctx.bound_agent_id is None
            mock_resolve.assert_not_awaited()
            res = await handle_get_connection_status({})
            payload = json.loads(res[0].text)
            assert payload["session_bound"] is False
            assert payload["resolved_agent_id"] is None
            assert payload["resolved_uuid"] is None
            assert payload["agent_signature"]["uuid"] is None
        finally:
            reset_session_context(ctx.context_token)

        # Defense-in-depth inside handle_get_connection_status and admin
        # operator actions even if context holds a server_inferred binding.
        ctx_tok = set_session_context(session_key="oauth:shared-static", agent_id=OTHER_UUID)
        update_context_agent_id(OTHER_UUID)
        set_session_proof_origin("server_inferred")
        try:
            conn_payload = json.loads((await handle_get_connection_status({}))[0].text)
            assert conn_payload["session_bound"] is False
            assert conn_payload["resolved_uuid"] is None

            for action in ("telemetry", "debug_context", "reset_monitor"):
                refused = json.loads((await handle_admin({"action": action}))[0].text)
                assert refused["status"] == "identity_required", action
                assert refused["surface_context"]["tool"] == "admin", action
                assert refused["surface_context"]["action"] == action, action
                assert refused["agent_signature"]["uuid"] is None, action
        finally:
            set_session_proof_origin(None)
            reset_session_context(ctx_tok)

        # Positive control: caller_asserted bound caller sees session_bound=True
        # on connections, and debug_context redacts raw bearer session keys.
        proven_tok = set_session_context(
            session_key="agent-123456789012-secretkey", agent_id=AGENT_UUID
        )
        update_context_agent_id(AGENT_UUID)
        set_session_proof_origin("caller_asserted")
        try:
            proven_conn = json.loads((await handle_get_connection_status({}))[0].text)
            assert proven_conn["session_bound"] is True
            assert proven_conn["resolved_uuid"] == f"{AGENT_UUID[:8]}..."

            with patch(
                "src.mcp_handlers.identity.handlers.derive_session_key",
                AsyncMock(return_value="agent-123456789012-secretkey"),
            ):
                dbg = json.loads((await handle_debug_request_context({}))[0].text)
            assert "secretkey" not in json.dumps(dbg["session"])
        finally:
            set_session_proof_origin(None)
            reset_session_context(proven_tok)
    finally:
        reset_session_signals(sig_tok)


@pytest.mark.asyncio
async def test_header_bound_onboard_and_x_client_id_identity_resume(monkeypatch):
    """Adding onboard and identity to _SELF_RESOLVING_IDENTITY_CALLS must keep
    existing caller-asserted header sessions (X-Session-ID, Mcp-Session-Id,
    X-Client-Id) resuming cleanly on bare onboard()/start_session() and
    identity(), while still refusing unbound or server_inferred callers."""
    monkeypatch.setenv("STRICT_IDENTITY_REQUIRED", "true")

    from src.mcp_handlers.context import (
        reset_session_context,
        set_session_context,
        set_session_proof_origin,
    )
    from src.mcp_handlers.identity.handlers import (
        _s13_freshness_gate,
        handle_identity_adapter,
    )
    from src.mcp_handlers.middleware import DispatchContext, params_step

    existing_mw = {
        "agent_uuid": AGENT_UUID,
        "agent_id": "Bound_Agent",
        "label": "Bound_Agent",
        "created": False,
        "persisted": True,
        "source": "postgres",
    }

    # 1. Existing X-Session-ID, Mcp-Session-Id, and X-Client-Id bindings pass
    #    _s13_freshness_gate even when inject_identity skips onboard.
    for sig_kwargs in (
        {"x_session_id": "sess-header-1"},
        {"mcp_session_id": "mcp-header-1"},
        {"x_client_id": "client-header-1"},
    ):
        sig_tok = set_session_signals(SessionSignals(transport="mcp", **sig_kwargs))
        ctx_tok = set_session_context(session_key="hdr-key", agent_id=AGENT_UUID)
        set_session_proof_origin("caller_asserted")
        try:
            ctx = DispatchContext(
                bound_agent_id=AGENT_UUID,
                identity_result=dict(existing_mw),
            )
            _, args, _ = await params_step.inject_identity(
                "onboard", {"resume": True, "_middleware_identity_result": dict(existing_mw)}, ctx
            )
            assert "agent_id" not in args
            assert _s13_freshness_gate(args) is None
            assert args.get("force_new") is not True

            # Archived existing binding must also pass so onboard() can reactivate it.
            archived_args = {
                "_middleware_identity_result": {**existing_mw, "archived": True}
            }
            assert _s13_freshness_gate(archived_args) is None
        finally:
            set_session_proof_origin(None)
            reset_session_context(ctx_tok)
            reset_session_signals(sig_tok)

    # 2. Unbound header (resume_failed=True) or server_inferred binding without
    #    a header session still gets lineage_declaration_required on bare onboard.
    sig_tok = set_session_signals(
        SessionSignals(transport="mcp", x_session_id="sess-unbound-1")
    )
    ctx_tok = set_session_context(session_key="sess-unbound-1")
    set_session_proof_origin("caller_asserted")
    try:
        refusal = _s13_freshness_gate(
            {"_middleware_identity_result": {"resume_failed": True, "error": "session_resolve_miss"}}
        )
        assert refusal is not None
        assert json.loads(refusal[0].text)["status"] == "lineage_declaration_required"
    finally:
        set_session_proof_origin(None)
        reset_session_context(ctx_tok)
        reset_session_signals(sig_tok)

    sig_tok = set_session_signals(_oauth_signals(oauth_client_id="oauth:shared-static"))
    ctx_tok = set_session_context(session_key="oauth:shared-static", agent_id=OTHER_UUID)
    set_session_proof_origin("server_inferred")
    try:
        refusal = _s13_freshness_gate({"_middleware_identity_result": dict(existing_mw)})
        assert refusal is not None
        assert json.loads(refusal[0].text)["status"] == "lineage_declaration_required"
    finally:
        set_session_proof_origin(None)
        reset_session_context(ctx_tok)
        reset_session_signals(sig_tok)

    # 3. Existing X-Client-Id binding calling identity() / identity(name="X")
    #    resumes instead of defaulting force_new=True and minting fresh.
    sig_tok = set_session_signals(
        SessionSignals(transport="mcp", x_client_id="client-header-1")
    )
    ctx_tok = set_session_context(session_key="client-header-1", agent_id=AGENT_UUID)
    set_session_proof_origin("caller_asserted")
    try:
        captured: list[dict] = []

        async def _fake_resolve(session_key, **kwargs):
            captured.append({"session_key": session_key, **kwargs})
            return dict(existing_mw)

        with (
            patch(
                "src.mcp_handlers.identity.handlers.resolve_session_identity",
                side_effect=_fake_resolve,
            ),
            patch(
                "src.mcp_handlers.identity.handlers.set_agent_label",
                AsyncMock(return_value=True),
            ) as mock_rename,
            patch(
                "src.mcp_handlers.identity.handlers._label_write_allowed",
                return_value=True,
            ),
            patch(
                "src.mcp_handlers.identity.handlers._build_identity_diag_payload_for_request",
                side_effect=lambda arguments, model_type, **kw: {
                    "success": True,
                    "agent_id": kw.get("agent_id"),
                    "label": kw.get("label"),
                    "uuid": kw.get("agent_uuid"),
                },
            ),
        ):
            res = await handle_identity_adapter(
                {
                    "name": "Renamed_XClient",
                    "_middleware_identity_result": dict(existing_mw),
                    "_middleware_identity_session_key": "client-header-1",
                }
            )
            payload = json.loads(res[0].text)
            assert payload["uuid"] == AGENT_UUID
            assert payload["label"] == "Renamed_XClient"
            assert not captured, "middleware-bound X-Client-Id should reuse existing identity without minting"
            mock_rename.assert_awaited_once_with(
                AGENT_UUID, "Renamed_XClient", session_key="client-header-1"
            )
    finally:
        set_session_proof_origin(None)
        reset_session_context(ctx_tok)
        reset_session_signals(sig_tok)


@pytest.mark.asyncio
async def test_ensure_agent_persisted_collision_check_reads_substituted_key(monkeypatch):
    """When ensure_agent_persisted substitutes bare oauth:* with the agent's own
    stable session key, the post-create_session collision check must query that
    substituted key — not the bare oauth:* key."""
    monkeypatch.setenv("STRICT_IDENTITY_REQUIRED", "true")

    from src.mcp_handlers.identity import persistence
    from src.mcp_handlers.identity.shared import make_client_session_id

    own_key = make_client_session_id(AGENT_UUID)

    def _make_db(get_session_mock):
        db = AsyncMock()
        db.init = AsyncMock()
        db.get_identity = AsyncMock(
            side_effect=[None, SimpleNamespace(identity_id=77, metadata={})]
        )
        db.get_agent = AsyncMock(return_value=None)
        db.upsert_agent = AsyncMock()
        db.upsert_identity = AsyncMock()
        db.create_session = AsyncMock(return_value=False)
        db.get_session = get_session_mock
        return db

    # Legacy bare oauth:* row belongs to OTHER_UUID, while own_key belongs to AGENT_UUID:
    # querying own_key must NOT fire a false pg_session_collision.
    async def _get_session_no_collision(sid):
        if sid == "oauth:shared-static":
            return SimpleNamespace(agent_id=OTHER_UUID)
        if sid == own_key:
            return SimpleNamespace(agent_id=AGENT_UUID)
        return None

    fake_db = _make_db(AsyncMock(side_effect=_get_session_no_collision))
    fake_broadcaster = MagicMock()
    fake_broadcaster.broadcast_event = AsyncMock()

    with (
        patch.object(persistence, "_redis_cache", False),
        patch.object(persistence, "get_db", return_value=fake_db),
        patch.object(persistence, "_broadcaster", return_value=fake_broadcaster),
    ):
        ok = await persistence.ensure_agent_persisted(AGENT_UUID, "oauth:shared-static")
        assert ok is True
        fake_db.create_session.assert_awaited_once()
        assert fake_db.create_session.await_args.kwargs["session_id"] == own_key
        fake_db.get_session.assert_awaited_once_with(own_key)
        fake_broadcaster.broadcast_event.assert_not_awaited()

    # Positive control: a real divergent row on the substituted key DOES broadcast.
    fake_db2 = _make_db(AsyncMock(return_value=SimpleNamespace(agent_id=OTHER_UUID)))
    fake_broadcaster2 = MagicMock()
    fake_broadcaster2.broadcast_event = AsyncMock()

    with (
        patch.object(persistence, "_redis_cache", False),
        patch.object(persistence, "get_db", return_value=fake_db2),
        patch.object(persistence, "_broadcaster", return_value=fake_broadcaster2),
    ):
        ok2 = await persistence.ensure_agent_persisted(AGENT_UUID, "oauth:shared-static")
        assert ok2 is True
        fake_db2.get_session.assert_awaited_once_with(own_key)
        fake_broadcaster2.broadcast_event.assert_awaited_once()
        assert (
            fake_broadcaster2.broadcast_event.await_args.kwargs["event_type"]
            == "pg_session_collision"
        )


@pytest.mark.asyncio
async def test_rejected_inferred_x_session_id_does_not_count_as_header_proof(monkeypatch):
    """A spoofed X-Session-ID carrying an inferred shape (oauth:*, IP:ua6) is
    ignored by derive_session_key and must NOT satisfy _has_valid_header_session
    in identity() or _s13_freshness_gate (otherwise a live sibling onboard pin
    would resume under server_inferred proof)."""
    monkeypatch.setenv("STRICT_IDENTITY_REQUIRED", "true")

    from src.mcp_handlers.context import (
        reset_session_context,
        set_session_context,
        set_session_proof_origin,
    )
    from src.mcp_handlers.identity.handlers import (
        _has_valid_header_session,
        _s13_freshness_gate,
        handle_identity_adapter,
    )

    sibling_mw = {
        "agent_uuid": OTHER_UUID,
        "agent_id": "Sibling_Agent",
        "label": "Sibling_Agent",
        "created": False,
        "persisted": True,
        "source": "redis",
    }

    for spoofed_hdr in ("oauth:shared-static", "160.79.106.117:d20c2f"):
        sig = _oauth_signals(
            oauth_client_id="oauth:shared-static",
            x_session_id=spoofed_hdr,
        )
        assert _has_valid_header_session(sig) is False

        sig_tok = set_session_signals(sig)
        ctx_tok = set_session_context(session_key="agent-sibling-pin", agent_id=OTHER_UUID)
        set_session_proof_origin("server_inferred")
        try:
            # onboard() freshness gate must refuse rather than accept sibling pin.
            refusal = _s13_freshness_gate({"_middleware_identity_result": dict(sibling_mw)})
            assert refusal is not None
            assert json.loads(refusal[0].text)["status"] == "lineage_declaration_required"

            # identity() must default force_new=True instead of resuming sibling pin.
            # Let the real _try_resume_by_session_key run — it must skip resume
            # because force_new=True and fall through to handle_identity_v2.
            captured_force_new: list[bool] = []

            async def _fake_identity_v2(arguments, base_session_key, **kwargs):
                captured_force_new.append(bool(arguments.get("force_new")))
                return {
                    "agent_uuid": AGENT_UUID,
                    "agent_id": "Fresh_Agent",
                    "created": True,
                    "persisted": True,
                    "source": "created",
                }

            with (
                patch(
                    "src.mcp_handlers.identity.handlers.derive_session_key",
                    AsyncMock(return_value="agent-sibling-pin"),
                ),
                patch(
                    "src.mcp_handlers.identity.handlers.handle_identity_v2",
                    side_effect=_fake_identity_v2,
                ),
                patch(
                    "src.mcp_handlers.identity.handlers._build_identity_diag_payload_for_request",
                    side_effect=lambda arguments, model_type, **kw: {
                        "success": True,
                        "uuid": kw.get("agent_uuid"),
                        "agent_id": kw.get("agent_id"),
                    },
                ),
            ):
                res = await handle_identity_adapter(
                    {
                        "_middleware_identity_result": dict(sibling_mw),
                        "_middleware_identity_session_key": "agent-sibling-pin",
                    }
                )
            assert captured_force_new == [True]
            assert json.loads(res[0].text)["uuid"] == AGENT_UUID
        finally:
            set_session_proof_origin(None)
            reset_session_context(ctx_tok)
            reset_session_signals(sig_tok)


@pytest.mark.asyncio
async def test_header_bound_onboard_resume_false_mints_fresh_end_to_end(monkeypatch):
    """End-to-end middleware + handle_onboard_v2: a caller already bound via
    X-Session-ID calling onboard(resume=False) under strict mode passes the S13
    gate and mints a fresh identity (instead of returning
    lineage_declaration_required or silently resuming the old agent)."""
    monkeypatch.setenv("STRICT_IDENTITY_REQUIRED", "true")

    import uuid
    from src.mcp_handlers.context import reset_session_context
    from src.mcp_handlers.identity.handlers import handle_onboard_v2
    from src.mcp_handlers.middleware import DispatchContext, identity_step, params_step

    fresh_uuid = str(uuid.uuid4())
    existing_mw = {
        "agent_uuid": OTHER_UUID,
        "agent_id": "Prior_Agent",
        "label": "Prior_Agent",
        "created": False,
        "persisted": True,
        "source": "postgres",
    }
    fresh_mint = {
        "agent_uuid": fresh_uuid,
        "agent_id": "Fresh_Agent",
        "label": None,
        "created": True,
        "persisted": False,
        "source": "created",
    }

    async def _fake_resolve(session_key, **kwargs):
        if kwargs.get("resume") is False:
            return dict(fresh_mint)
        return dict(existing_mw)

    sig_tok = set_session_signals(
        SessionSignals(transport="mcp", x_session_id="sess-resume-false-1")
    )
    identity_step._transport_identity_cache.clear()
    ctx = None
    try:
        with (
            patch(
                "src.mcp_handlers.identity.handlers.resolve_session_identity",
                side_effect=_fake_resolve,
            ),
            patch(
                "src.mcp_handlers.identity.handlers.ensure_agent_persisted",
                AsyncMock(return_value=True),
            ),
            patch(
                "src.mcp_handlers.identity.handlers._assign_onboard_thread",
                AsyncMock(return_value=("thread-fresh", 1, "explicit")),
            ),
            patch(
                "src.mcp_handlers.identity.handlers._choose_fresh_persist_session_key",
                AsyncMock(return_value=f"agent-{fresh_uuid[:12]}"),
            ),
            patch(
                "src.mcp_handlers.identity.handlers._finalize_onboard_lineage",
                AsyncMock(return_value=(None, "no_lineage_declared")),
            ),
            patch(
                "src.mcp_handlers.identity.handlers.create_continuity_token",
                return_value="v1.fake.tok",
            ),
            patch(
                "src.mcp_handlers.identity.session.set_onboard_pin",
                AsyncMock(return_value=True),
            ),
            patch(
                "src.mcp_handlers.identity.session.set_identity_anchor",
                AsyncMock(return_value=True),
            ),
            patch(
                "src.mcp_handlers.context.update_context_agent_id",
            ),
            patch(
                "src.db.get_db",
                return_value=SimpleNamespace(
                    update_session_activity=AsyncMock(),
                    get_identity=AsyncMock(return_value=None),
                ),
            ),
        ):
            name, args, ctx = await identity_step.resolve_identity(
                "onboard", {"resume": False}, DispatchContext()
            )
            name, args, ctx = await params_step.inject_identity(name, args, ctx)
            assert "agent_id" not in args
            res = await handle_onboard_v2(args)

        payload = json.loads(res[0].text)
        assert payload.get("status") != "lineage_declaration_required"
        assert payload["uuid"] == fresh_uuid
        assert payload["uuid"] != OTHER_UUID
        assert payload["is_new"] is True
    finally:
        if ctx is not None and ctx.context_token is not None:
            reset_session_context(ctx.context_token)
        identity_step._transport_identity_cache.clear()
        reset_session_signals(sig_tok)


@pytest.mark.asyncio
async def test_admin_connections_reports_unchecked_for_shared_headers_and_bound_with_proof(
    monkeypatch,
):
    """Through #945 middleware short-circuit, admin(action='connections') must
    NEVER probe shared Mcp-Session-Id/X-Client-Id headers (which would leak a
    parent binding to an unbound subagent and refresh TTLs) — instead it reports
    session_bound=None + binding_status='unchecked_without_session_proof' when a
    shared header is present without per-process proof, session_bound=False for
    bare OAuth/anonymous callers, and session_bound=True when X-Session-ID or
    client_session_id proves the session."""
    monkeypatch.setenv("STRICT_IDENTITY_REQUIRED", "true")

    from src.mcp_handlers.admin.handlers import handle_get_connection_status
    from src.mcp_handlers.context import reset_session_context
    from src.mcp_handlers.middleware import DispatchContext, identity_step

    # 1. Shared connection/client headers without session proof: no resolver call,
    #    reports session_bound=None and binding_status='unchecked_without_session_proof'.
    for sig_kwargs in (
        {"mcp_session_id": "mcp-conn-1"},
        {"x_client_id": "client-conn-1"},
    ):
        sig_tok = set_session_signals(SessionSignals(transport="mcp", **sig_kwargs))
        ctx = None
        try:
            mock_resolve = AsyncMock(
                side_effect=AssertionError("must not probe shared header on pre_onboard read")
            )
            with (
                patch("src.mcp_handlers.identity.resolve_session_identity", mock_resolve),
                patch("src.mcp_handlers.identity.handlers.resolve_session_identity", mock_resolve),
            ):
                _, args, ctx = await identity_step.resolve_identity(
                    "admin", {"action": "connections"}, DispatchContext()
                )
                assert ctx.bound_agent_id is None
                res = await handle_get_connection_status(args)
            payload = json.loads(res[0].text)
            assert payload["session_bound"] is None, sig_kwargs
            assert payload["binding_status"] == "unchecked_without_session_proof", sig_kwargs
            assert payload["resolved_uuid"] is None
            assert "client_session_id" in payload["binding_note"]
            assert "X-Session-ID" not in payload["binding_note"]
            mock_resolve.assert_not_awaited()
        finally:
            if ctx is not None and ctx.context_token is not None:
                reset_session_context(ctx.context_token)
            reset_session_signals(sig_tok)

    # 1b. Caller with Mcp-Session-Id who DID pass a client_session_id whose
    #     lookup missed: binding WAS checked and failed -> session_bound=False,
    #     binding_status='unbound' (never 'unchecked_without_session_proof').
    sig_tok = set_session_signals(
        SessionSignals(transport="mcp", mcp_session_id="mcp-conn-miss-1")
    )
    ctx = None
    try:
        miss_record = {"resume_failed": True, "error": "session_resolve_miss"}
        with patch(
            "src.mcp_handlers.identity.handlers.resolve_session_identity",
            AsyncMock(return_value=miss_record),
        ):
            _, args, ctx = await identity_step.resolve_identity(
                "admin",
                {"action": "connections", "client_session_id": "custom-missing-sid"},
                DispatchContext(),
            )
            assert ctx.bound_agent_id is None
            res = await handle_get_connection_status(args)
        payload = json.loads(res[0].text)
        assert payload["session_bound"] is False
        assert payload["binding_status"] == "unbound"
        assert "binding_note" not in payload
    finally:
        if ctx is not None and ctx.context_token is not None:
            reset_session_context(ctx.context_token)
        reset_session_signals(sig_tok)

    # 1c. Over REST, _inject_http_client_session copies X-Client-Id into
    #     arguments["client_session_id"] and sets csid_injected_source="x_client_id".
    #     Because REST prebind skips resolution for X-Client-Id on pre_onboard
    #     reads, connections must still report unchecked_without_session_proof.
    from src.mcp_handlers.context import (
        reset_csid_injected_source,
        set_csid_injected_source,
        set_unbound_resolution,
    )

    set_unbound_resolution(None)
    sig_tok = set_session_signals(
        SessionSignals(transport="rest", x_client_id="client-rest-1")
    )
    src_tok = set_csid_injected_source("x_client_id")
    try:
        res_rest = await handle_get_connection_status(
            {"client_session_id": "client-rest-1"}
        )
        payload_rest = json.loads(res_rest[0].text)
        assert payload_rest["session_bound"] is None
        assert payload_rest["binding_status"] == "unchecked_without_session_proof"
        assert "client_session_id" in payload_rest["binding_note"]
    finally:
        reset_csid_injected_source(src_tok)
        reset_session_signals(sig_tok)

    # 2. Per-process X-Session-ID proof resolves cleanly and reports session_bound=True.
    sig_tok = set_session_signals(
        SessionSignals(transport="mcp", x_session_id="sess-conn-proven-1")
    )
    ctx = None
    try:
        bound_record = {
            "agent_uuid": AGENT_UUID,
            "agent_id": "Claude_20261225",
            "label": "BoundConn",
            "created": False,
            "persisted": True,
            "source": "postgres",
        }
        with (
            patch(
                "src.mcp_handlers.identity.handlers.resolve_session_identity",
                AsyncMock(return_value=dict(bound_record)),
            ),
            patch(
                "src.db.get_db",
                return_value=SimpleNamespace(update_session_activity=AsyncMock()),
            ),
        ):
            _, args, ctx = await identity_step.resolve_identity(
                "admin", {"action": "connections"}, DispatchContext()
            )
            assert ctx.bound_agent_id == AGENT_UUID
            res = await handle_get_connection_status(args)
        payload = json.loads(res[0].text)
        assert payload["session_bound"] is True
        assert payload["binding_status"] == "bound"
        assert payload["resolved_uuid"] == f"{AGENT_UUID[:8]}..."
    finally:
        if ctx is not None and ctx.context_token is not None:
            reset_session_context(ctx.context_token)
        reset_session_signals(sig_tok)


@pytest.mark.asyncio
async def test_path2_nonstrict_oauth_pg_resume_blocks_cross_ua_and_retry_preserves_owner(
    monkeypatch,
):
    """End-to-end non-strict OAuth PATH 2 fingerprint lifecycle (mirror OFF,
    UNITARES_SESSION_FINGERPRINT_CHECK=log):
    1. Minting a bare oauth:* session via resolve_session_identity(persist=True)
       records bind_ip_ua in core.sessions.client_info via attach_oauth_bind_ip_ua.
    2. After Redis eviction, a cross-UA Grok request fails closed on PATH 2 with
       resume_rejected_hijack_guard without warming Redis.
    3. Grok's lazy retry (dispatch_auto_mint) caches under its own stable key
       both when PG returns Claude's active row AND when PG lookup raises.
    4. When Claude upgrades UA (v1 -> v2) and proves ownership via PATH 2.8
       continuity_token rebind, refresh_session_bind_fingerprint updates
       client_info.bind_ip_ua so a subsequent PATH 2 resume after Redis eviction
       succeeds instead of rejecting the owner."""
    monkeypatch.setenv("STRICT_IDENTITY_REQUIRED", "false")
    monkeypatch.setenv("UNITARES_SESSION_FINGERPRINT_CHECK", "log")

    from datetime import datetime, timedelta, timezone
    from src.mcp_handlers.identity import resolution
    from src.mcp_handlers.identity.shared import _session_identities

    sessions: dict[str, SimpleNamespace] = {}
    identities: dict[str, SimpleNamespace] = {}
    agents: dict[str, SimpleNamespace] = {}

    async def _upsert_agent(agent_id, **kw):
        agents[agent_id] = SimpleNamespace(
            id=agent_id, status="active", label=kw.get("label")
        )

    async def _upsert_identity(agent_id, **kw):
        identities[agent_id] = SimpleNamespace(
            identity_id=len(identities) + 1,
            agent_id=agent_id,
            metadata=kw.get("metadata") or {},
        )

    async def _get_identity(agent_id):
        return identities.get(agent_id)

    async def _get_agent(agent_id):
        return agents.get(agent_id)

    async def _create_session(session_id, identity_id, expires_at, client_type=None, client_info=None):
        existing = sessions.get(session_id)
        if existing and existing.is_active and existing.expires_at > datetime.now(timezone.utc):
            return False
        agent_uuid = next(
            (aid for aid, rec in identities.items() if rec.identity_id == identity_id),
            None,
        )
        sessions[session_id] = SimpleNamespace(
            session_id=session_id,
            identity_id=identity_id,
            agent_id=agent_uuid,
            is_active=True,
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
            client_info=dict(client_info or {}),
        )
        return True

    async def _refresh_fp(session_id, identity_id, bind_ip_ua):
        row = sessions.get(session_id)
        if row and row.identity_id == identity_id and row.is_active:
            row.client_info["bind_ip_ua"] = bind_ip_ua
            row.client_info["bind_ip_ua_at"] = (
                datetime.now(timezone.utc) + timedelta(seconds=5)
            ).isoformat()
            return True
        return False

    async def _get_session(session_id):
        return sessions.get(session_id)

    fake_db = MagicMock()
    fake_db.init = AsyncMock()
    fake_db.upsert_agent = AsyncMock(side_effect=_upsert_agent)
    fake_db.upsert_identity = AsyncMock(side_effect=_upsert_identity)
    fake_db.get_identity = AsyncMock(side_effect=_get_identity)
    fake_db.get_agent = AsyncMock(side_effect=_get_agent)
    fake_db.create_session = AsyncMock(side_effect=_create_session)
    fake_db.refresh_session_bind_fingerprint = AsyncMock(side_effect=_refresh_fp)
    fake_db.get_session = AsyncMock(side_effect=_get_session)
    fake_db.get_session_binding = AsyncMock(return_value=None)  # mirror OFF
    fake_db.update_session_activity = AsyncMock(return_value=True)

    mock_cache_session = AsyncMock()
    _session_identities.pop("oauth:shared-static", None)

    # 1. Mint Claude v1 under bare oauth:shared-static -> writes bind_ip_ua into client_info.
    sig_claude_v1 = set_session_signals(
        _oauth_signals(
            oauth_client_id="oauth:shared-static",
            ip_ua_fingerprint="160.79.106.117:aaaaaa",
            user_agent="claude-web/1.0",
        )
    )
    try:
        with (
            patch.object(resolution, "_get_redis", return_value=None),
            patch.object(resolution, "get_db", return_value=fake_db),
            patch.object(resolution, "_cache_session", mock_cache_session),
            patch.object(resolution, "_substrate_http_reject", AsyncMock(return_value=None)),
        ):
            minted = await resolution.resolve_session_identity(
                "oauth:shared-static", force_new=True, persist=True
            )
        claude_uuid = minted["agent_uuid"]
        assert "oauth:shared-static" in sessions
        assert sessions["oauth:shared-static"].client_info["bind_ip_ua"] == "160.79.106.117:aaaaaa"
    finally:
        reset_session_signals(sig_claude_v1)

    mock_cache_session.reset_mock()
    _session_identities.pop("oauth:shared-static", None)

    # 2. Redis evicted, mirror OFF: Grok UA hits PATH 2 -> rejected without warming Redis.
    sig_grok = set_session_signals(
        _oauth_signals(
            oauth_client_id="oauth:shared-static",
            ip_ua_fingerprint="34.86.22.146:bbbbbb",
            user_agent="grok-connectors-manager/0.1.0",
        )
    )
    try:
        with (
            patch.object(resolution, "_get_redis", return_value=None),
            patch.object(resolution, "get_db", return_value=fake_db),
            patch.object(resolution, "_cache_session", mock_cache_session),
            patch.object(resolution, "_substrate_http_reject", AsyncMock(return_value=None)),
        ):
            res = await resolution.resolve_session_identity(
                "oauth:shared-static", resume=True, persist=False
            )
            assert res["resume_failed"] is True
            assert res["error"] == "resume_rejected_hijack_guard"
            assert res["reason"] == "fingerprint_mismatch"
            mock_cache_session.assert_not_awaited()

            # 3a. Non-strict lazy retry with PG active owner -> caches ONLY under
            #     agent-*, never oauth:shared-static (check every call, not just last).
            retry_res = await resolution.resolve_session_identity(
                "oauth:shared-static",
                force_new=True,
                persist=False,
                spawn_reason="dispatch_auto_mint",
            )
            assert retry_res["created"] is True
            mock_cache_session.assert_awaited_once()
            assert all(
                call.args[0] != "oauth:shared-static" and call.args[0].startswith("agent-")
                for call in mock_cache_session.await_args_list
            )
            assert "oauth:shared-static" not in _session_identities

            # 3b. Non-strict lazy retry when PG get_session raises -> fails closed
            #     to agent-* with ZERO cache writes under oauth:shared-static.
            mock_cache_session.reset_mock()
            fake_db.get_session = AsyncMock(side_effect=RuntimeError("pg down"))
            retry_err = await resolution.resolve_session_identity(
                "oauth:shared-static",
                force_new=True,
                persist=False,
                spawn_reason="dispatch_auto_mint",
            )
            assert retry_err["created"] is True
            mock_cache_session.assert_awaited_once()
            assert all(
                call.args[0] != "oauth:shared-static" and call.args[0].startswith("agent-")
                for call in mock_cache_session.await_args_list
            )
            assert "oauth:shared-static" not in _session_identities

            # 3c. Non-strict persisted force_new mint when PG get_session raises ->
            #     also fails closed to agent-*, never caching under oauth:shared-static.
            mock_cache_session.reset_mock()
            persist_err = await resolution.resolve_session_identity(
                "oauth:shared-static",
                force_new=True,
                persist=True,
            )
            assert persist_err["created"] is True
            mock_cache_session.assert_awaited_once()
            assert all(
                call.args[0] != "oauth:shared-static" and call.args[0].startswith("agent-")
                for call in mock_cache_session.await_args_list
            )
    finally:
        fake_db.get_session = AsyncMock(side_effect=_get_session)
        reset_session_signals(sig_grok)

    # 4. Claude upgrades to UA v2, proves ownership via PATH 2.8 token rebind ->
    #    refresh_session_bind_fingerprint updates client_info.bind_ip_ua so later
    #    PATH 2 resume after Redis eviction succeeds.
    mock_cache_session.reset_mock()
    sig_claude_v2 = set_session_signals(
        _oauth_signals(
            oauth_client_id="oauth:shared-static",
            ip_ua_fingerprint="160.79.106.117:cccccc",
            user_agent="claude-web/2.0",
        )
    )
    try:
        with (
            patch.object(resolution, "_get_redis", return_value=None),
            patch.object(resolution, "get_db", return_value=fake_db),
            patch("src.mcp_handlers.identity.persistence.get_db", return_value=fake_db),
            patch.object(resolution, "_cache_session", mock_cache_session),
            patch.object(resolution, "_substrate_http_reject", AsyncMock(return_value=None)),
            patch.object(resolution, "_get_agent_label", AsyncMock(return_value="ClaudeV2")),
            patch.object(resolution, "_get_agent_status", AsyncMock(return_value="active")),
            patch.object(
                resolution,
                "_soft_verify_trajectory",
                AsyncMock(return_value={"checked": False}),
            ),
        ):
            rebound = await resolution.resolve_session_identity(
                "oauth:shared-static",
                resume=True,
                persist=False,
                token_agent_uuid=claude_uuid,
            )
            assert rebound.get("resume_failed") is not True
            assert rebound["agent_uuid"] == claude_uuid
            assert sessions["oauth:shared-static"].client_info["bind_ip_ua"] == "160.79.106.117:cccccc"

            # Subsequent PATH 2 resume (no token, Redis empty) under UA v2 succeeds
            # EVEN IF a stale v1 mirror row still exists (mirror write failed or
            # shadow mirroring was later disabled), because client_info.bind_ip_ua_at
            # is fresher than mirror.bound_at.
            fake_db.get_session_binding = AsyncMock(
                return_value={
                    "agent_uuid": claude_uuid,
                    "bind_ip_ua": "160.79.106.117:aaaaaa",
                    "bound_at": datetime.now(timezone.utc) - timedelta(minutes=5),
                }
            )
            resumed_v2 = await resolution.resolve_session_identity(
                "oauth:shared-static", resume=True, persist=False
            )
            assert resumed_v2.get("resume_failed") is not True
            assert resumed_v2["agent_uuid"] == claude_uuid

            # Conversely, when a mirror row is strictly newer than client_info
            # (e.g. a later mirror write succeeded after a failed client_info
            # refresh), PATH 2 selects the fresher mirror fingerprint.
            assert (
                resolution._select_freshest_oauth_bind_fp(
                    "160.79.106.117:aaaaaa",
                    datetime.now(timezone.utc) - timedelta(minutes=5),
                    "160.79.106.117:cccccc",
                    datetime.now(timezone.utc),
                )
                == "160.79.106.117:cccccc"
            )

            # 5. PATH 0 direct identity(agent_uuid, continuity_token) rebind on
            #    bare oauth:* in non-strict mode also refreshes client_info.bind_ip_ua
            #    so a later PATH 2 resume under UA v3 succeeds even with mirror OFF.
            from contextlib import ExitStack
            from src.mcp_handlers.identity import handlers as id_handlers

            sig_v3 = set_session_signals(
                _oauth_signals(
                    oauth_client_id="oauth:shared-static",
                    ip_ua_fingerprint="160.79.106.117:eeeeee",
                    user_agent="claude-web/3.0",
                )
            )
            try:
                fake_db.get_session_binding = AsyncMock(return_value=None)
                with ExitStack() as stack:
                    for ctx_mgr in (
                        patch.object(id_handlers, "get_db", return_value=fake_db),
                        patch.object(id_handlers, "_cache_session", mock_cache_session),
                        patch.object(id_handlers, "_agent_exists_in_postgres", AsyncMock(return_value=True)),
                        patch.object(id_handlers, "_get_agent_status", AsyncMock(return_value="active")),
                        patch.object(id_handlers, "_get_agent_id_from_metadata", AsyncMock(return_value="ClaudeV3")),
                        patch.object(id_handlers, "_get_agent_label", AsyncMock(return_value="ClaudeV3")),
                        patch("src.mcp_handlers.shared.get_mcp_server", return_value=SimpleNamespace(monitors={})),
                        patch.object(id_handlers, "extract_token_agent_uuid", return_value=claude_uuid),
                        patch.object(id_handlers, "proven_token_agent_uuid", return_value=claude_uuid),
                        patch("src.mcp_handlers.identity.session.token_expired_for_agent", return_value=False),
                        patch.object(id_handlers, "_observe_path0_token_accept", return_value=None),
                        patch.object(
                            id_handlers,
                            "_build_identity_diag_payload_for_request",
                            side_effect=lambda arguments, model_type, **kw: {
                                "success": True,
                                "uuid": kw.get("agent_uuid"),
                            },
                        ),
                    ):
                        stack.enter_context(ctx_mgr)
                    path0_res = await id_handlers._try_resume_by_agent_uuid_direct(
                        {
                            "agent_uuid": claude_uuid,
                            "continuity_token": "v1.fake.tok",
                            "resume": True,
                        },
                        resume=True,
                        base_session_key="oauth:shared-static",
                        model_type=None,
                    )
                assert path0_res is not None
                assert json.loads(path0_res[0].text)["success"] is True
                assert sessions["oauth:shared-static"].client_info["bind_ip_ua"] == "160.79.106.117:eeeeee"

                resumed_v3 = await resolution.resolve_session_identity(
                    "oauth:shared-static", resume=True, persist=False
                )
                assert resumed_v3.get("resume_failed") is not True
                assert resumed_v3["agent_uuid"] == claude_uuid

                # 5b. Unproven tokenless PATH 0 claim under STRICT_IDENTITY_REQUIRED=false
                #     + UNITARES_IDENTITY_STRICT=log must NOT cache or overwrite client_info.bind_ip_ua.
                monkeypatch.setenv("UNITARES_IDENTITY_STRICT", "log")
                mock_cache_session.reset_mock()
                sig_grok_claim = set_session_signals(
                    _oauth_signals(
                        oauth_client_id="oauth:shared-static",
                        ip_ua_fingerprint="34.86.22.146:999999",
                        user_agent="grok-connectors-manager/0.1.0",
                    )
                )
                try:
                    with ExitStack() as stack:
                        for ctx_mgr in (
                            patch.object(id_handlers, "get_db", return_value=fake_db),
                            patch.object(id_handlers, "_cache_session", mock_cache_session),
                            patch.object(id_handlers, "_agent_exists_in_postgres", AsyncMock(return_value=True)),
                            patch.object(id_handlers, "_get_agent_status", AsyncMock(return_value="active")),
                            patch.object(id_handlers, "_get_agent_id_from_metadata", AsyncMock(return_value="ClaudeV3")),
                            patch.object(id_handlers, "_get_agent_label", AsyncMock(return_value="ClaudeV3")),
                            patch.object(id_handlers, "_emit_identity_hijack_event", AsyncMock()),
                            patch("src.mcp_handlers.shared.get_mcp_server", return_value=SimpleNamespace(monitors={})),
                            patch.object(
                                id_handlers,
                                "_build_identity_diag_payload_for_request",
                                side_effect=lambda arguments, model_type, **kw: {
                                    "success": True,
                                    "uuid": kw.get("agent_uuid"),
                                },
                            ),
                        ):
                            stack.enter_context(ctx_mgr)
                        await id_handlers._try_resume_by_agent_uuid_direct(
                            {"agent_uuid": claude_uuid, "resume": True},
                            resume=True,
                            base_session_key="oauth:shared-static",
                            model_type=None,
                        )
                    mock_cache_session.assert_not_awaited()
                    assert sessions["oauth:shared-static"].client_info["bind_ip_ua"] == "160.79.106.117:eeeeee"
                finally:
                    reset_session_signals(sig_grok_claim)

                # 5c. Proven PATH 0 monitor-cache fast-path resume schedules the
                #     non-blocking bind-fingerprint refresh, and running its store
                #     helper updates core.sessions.client_info.bind_ip_ua to UA v4.
                from src.mcp_handlers.identity import persistence as id_persistence

                sig_v4 = set_session_signals(
                    _oauth_signals(
                        oauth_client_id="oauth:shared-static",
                        ip_ua_fingerprint="160.79.106.117:ffffff",
                        user_agent="claude-web/4.0",
                    )
                )
                try:
                    with ExitStack() as stack:
                        sched_mock = stack.enter_context(
                            patch.object(id_persistence, "schedule_attested_bind_fingerprint_refresh")
                        )
                        for ctx_mgr in (
                            patch("src.mcp_handlers.shared.get_mcp_server", return_value=SimpleNamespace(monitors={claude_uuid: MagicMock()})),
                            patch.object(id_handlers, "extract_token_agent_uuid", return_value=claude_uuid),
                            patch.object(id_handlers, "proven_token_agent_uuid", return_value=claude_uuid),
                            patch("src.mcp_handlers.identity.session.token_expired_for_agent", return_value=False),
                            patch.object(id_handlers, "_observe_path0_token_accept", return_value=None),
                            patch.object(
                                id_handlers,
                                "_build_identity_diag_payload_for_request",
                                side_effect=lambda arguments, model_type, **kw: {
                                    "success": True,
                                    "uuid": kw.get("agent_uuid"),
                                },
                            ),
                        ):
                            stack.enter_context(ctx_mgr)
                        fast_res = await id_handlers._try_resume_by_agent_uuid_direct(
                            {
                                "agent_uuid": claude_uuid,
                                "continuity_token": "v1.fake.tok",
                                "resume": True,
                            },
                            resume=True,
                            base_session_key="oauth:shared-static",
                            model_type=None,
                        )
                    assert fast_res is not None
                    assert json.loads(fast_res[0].text)["source"] == "monitor_cache"
                    sched_mock.assert_called_once_with("oauth:shared-static", claude_uuid)

                    fake_db.refresh_session_binding_fingerprint = AsyncMock(return_value=True)
                    with (
                        patch.object(id_persistence, "_refresh_redis_bind_fingerprint", AsyncMock()),
                        patch.object(id_persistence, "get_db", return_value=fake_db),
                    ):
                        await id_persistence._refresh_bind_fingerprint_stores(
                            "oauth:shared-static", claude_uuid, "160.79.106.117:ffffff"
                        )
                    assert sessions["oauth:shared-static"].client_info["bind_ip_ua"] == "160.79.106.117:ffffff"
                finally:
                    reset_session_signals(sig_v4)
            finally:
                reset_session_signals(sig_v3)
    finally:
        _session_identities.pop("oauth:shared-static", None)
        reset_session_signals(sig_claude_v2)


@pytest.mark.asyncio
async def test_rest_direct_identity_and_onboard_ignore_inferred_client_session_id(
    monkeypatch,
):
    """Over REST (no middleware prebind), passing an inferred client_session_id
    ('oauth:x' or '1.2.3.4:abcdef') must NOT count as proof in identity() or
    onboard()'s S13 gate before derive_session_key pops it."""
    monkeypatch.setenv("STRICT_IDENTITY_REQUIRED", "true")

    from src.mcp_handlers.identity.handlers import (
        _s13_freshness_gate,
        handle_identity_adapter,
    )

    for spoofed in ("oauth:shared-static", "1.2.3.4:abcdef"):
        # onboard S13 gate must refuse without force_new.
        refusal = _s13_freshness_gate({"client_session_id": spoofed})
        assert refusal is not None
        assert json.loads(refusal[0].text)["status"] == "lineage_declaration_required"

        # identity() must default force_new=True instead of resuming a sibling pin.
        captured_force_new: list[bool] = []

        async def _fake_identity_v2(arguments, base_session_key, **kwargs):
            captured_force_new.append(bool(arguments.get("force_new")))
            return {
                "agent_uuid": AGENT_UUID,
                "agent_id": "Fresh_Agent",
                "created": True,
                "persisted": True,
                "source": "created",
            }

        with (
            patch(
                "src.mcp_handlers.identity.handlers.derive_session_key",
                AsyncMock(return_value="agent-sibling-pin"),
            ),
            patch(
                "src.mcp_handlers.identity.handlers.handle_identity_v2",
                side_effect=_fake_identity_v2,
            ),
            patch(
                "src.mcp_handlers.identity.handlers._build_identity_diag_payload_for_request",
                side_effect=lambda arguments, model_type, **kw: {
                    "success": True,
                    "uuid": kw.get("agent_uuid"),
                    "agent_id": kw.get("agent_id"),
                },
            ),
        ):
            await handle_identity_adapter({"client_session_id": spoofed})
        assert captured_force_new == [True]
