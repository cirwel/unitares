"""Tests for #3460 step 3: live-session check-in wording variant with fixed receipt.

Covers:
  1. Step 3 default config, explicit ``@wording`` parsing, 50/50 balance, and
     stage isolation from Step 2.
  2. Description hygiene on ``record_not_grade_wording``: zero private estimator
     vocabulary on ``sync_state``, routing-verb/no-dated-policy compliance,
     ``simulate_update`` teaching, EISV contract preservation on
     ``process_agent_update``, and progressive tools/list byte-ratchet bounds.
  3. Live Streamable HTTP (``/mcp/`` and ``/mcp/full/``) discovery:
     - Stateless ``tools/list`` (no ``Mcp-Session-Id`` or ``X-Session-ID``)
       serves ``baseline`` deterministically without mutating shared FastMCP
       ``Tool`` instances, and subsequent ``start_session`` / ``sync_state``
       without attributed wording discovery honestly records
       ``wording_delivered=False, wording_variant='baseline'`` and is excluded
       symmetrically via ``unexposed_wording_sessions_excluded``.
     - Header-scoped ``tools/list`` (``Mcp-Session-Id`` and ``X-Session-ID``)
       serves ``baseline`` vs ``record_not_grade_wording`` with byte-identical
       ``inputSchema``, records ``wording_delivered=True`` in ``audit.events``
       and the durable JSONL ledger, and preserves the exact variant through
       ``start_session``, ``describe_tool``, ``list_tools(lite=false)``, and
       ``sync_state``.
     - Post-onboard ``X-Session-ID: <minted_client_session_id>`` discovery
       inherits the minted ``csid`` arm rather than splitting onto a new
       ``transport:xsid:...`` arm.
  4. REST ``GET /v1/tools`` (including ``stdio:<pid>`` proxy header) and
     ``describe_tool`` / ``list_tools(lite=false|true)`` introspection, plus
     DB-commit retry safety on ``wording_delivered`` upgrades.
  5. Strict Step 3 invariance: ``sync_state`` receipt/envelope replies and
     ``SH1`` ``E/I/S/V``, ``verdict``, ``risk_score``, ``action``, and
     ``GOLDEN_PATH`` remain 100% identical across ``control`` and
     ``record_not_grade_wording``.
"""

from __future__ import annotations

import asyncio
import contextlib
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import uuid

from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.types import ListToolsResult, TextContent
import pytest
from starlette.applications import Starlette
from starlette.routing import Mount

from scripts.dev.check_tool_descriptions import check_description
from scripts.dev.checkin_experiment_metrics import (
    compute_checkin_experiment_report,
    format_human_report,
)
from scripts.diagnostics import tool_surface_cost as surface_cost
from src import checkin_experiment as ce
from src import mcp_server, tool_modes
from src.checkpoints import CheckpointReceipt
from src.http_routes.tools import http_list_tools
from src.mcp_compat import get_tool_input_schema, lowlevel_server, mcp_httpx
from src.mcp_handlers.context import (
    SessionSignals,
    reset_session_context,
    reset_session_signals,
    set_session_context,
    set_session_signals,
)
from src.mcp_handlers.introspection.tool_introspection import (
    handle_describe_tool,
    handle_list_tools,
)
from src.mcp_handlers.middleware import POST_EXECUTION_STEPS
from src.mcp_handlers.middleware.params_step import resolve_alias, validate_params
from src.mcp_handlers.response_formatter import format_response
from src.mcp_listen_config import build_streamable_session_manager
from src.services.mcp_transport_service import McpAuthConfig, make_streamable_mcp_asgi
from src.services.tool_dispatch_service import run_tool_dispatch_pipeline
from tests.test_default_surface_zero_private_vocabulary import _find_private_vocab
from tests.test_tool_surface_cost import (
    PROGRESSIVE_SURFACE_CEILING_BYTES,
    PROGRESSIVE_SURFACE_SLACK_BYTES,
)

UTC = timezone.utc
BASE_URL = "http://localhost:8767"


@pytest.fixture(autouse=True)
def _isolated_step3_env(monkeypatch):
    monkeypatch.setenv("UNITARES_CHECKIN_EXPERIMENT_ID", ce.DEFAULT_EXPERIMENT_ID)
    monkeypatch.delenv("UNITARES_CHECKIN_EXPERIMENT_VARIANTS", raising=False)
    monkeypatch.delenv("UNITARES_MCP_BEARER_TOKENS", raising=False)
    monkeypatch.setattr(tool_modes, "TOOL_MODE", "progressive")
    monkeypatch.setattr(
        "src.audit_db.append_tool_usage_async",
        AsyncMock(return_value=True),
    )
    monkeypatch.setattr(
        "src.tool_usage_tracker.get_tool_usage_tracker",
        lambda: MagicMock(),
    )
    ce.reset_experiment_state_for_tests()
    yield
    ce.reset_experiment_state_for_tests()


@contextlib.asynccontextmanager
async def _mounted_mcp_app():
    session_manager = build_streamable_session_manager(lowlevel_server(mcp_server.mcp))
    app = Starlette(
        routes=[
            Mount(
                "/mcp",
                app=make_streamable_mcp_asgi(
                    session_manager,
                    auth_config=McpAuthConfig(),
                ),
            )
        ]
    )
    async with session_manager.run():
        yield app


@contextlib.asynccontextmanager
async def _open_mcp_session(
    app: Starlette,
    path: str,
    *,
    headers: dict[str, str] | None = None,
):
    httpx = mcp_httpx()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url=BASE_URL,
        headers=headers,
        timeout=15,
    ) as http_client:
        async with streamable_http_client(
            f"{BASE_URL}{path}",
            http_client=http_client,
        ) as streams:
            async with ClientSession(streams[0], streams[1]) as session:
                yield session


def _find_mcp_session_ids_by_arm(experiment_id: str | None = None) -> dict[str, str]:
    cfg = ce.resolve_experiment_config()
    exp_id = experiment_id or cfg.experiment_id
    found: dict[str, str] = {}
    for idx in range(500):
        raw_sid = f"mcp-step3-sess-{idx}"
        tref = ce.transport_session_digest(SessionSignals(mcp_session_id=raw_sid))
        assert tref is not None
        spec = ce.assign_checkin_variant(exp_id, f"transport:{tref}", cfg.variants)
        if spec.name not in found:
            found[spec.name] = raw_sid
        if len(found) == len(cfg.variants):
            return found
    raise AssertionError("Failed to find MCP session IDs for every arm")


def _find_csids_by_arm(experiment_id: str | None = None) -> dict[str, str]:
    cfg = ce.resolve_experiment_config()
    exp_id = experiment_id or cfg.experiment_id
    found: dict[str, str] = {}
    for idx in range(500):
        raw_csid = f"caller-step3-csid-{idx}"
        cref = ce._session_audit_ref(raw_csid, trusted_minted=True)
        assert cref is not None
        ak = ce._assignment_key_for_session_ref("csid", cref)
        spec = ce.assign_checkin_variant(exp_id, ak, cfg.variants)
        if spec.name not in found:
            found[spec.name] = raw_csid
        if len(found) == len(cfg.variants):
            return found
    raise AssertionError("Failed to find caller session IDs for every arm")


# ---------------------------------------------------------------------------
# 1. Step 3 config, variant spec parsing, and description contracts
# ---------------------------------------------------------------------------


def test_variant_spec_supports_explicit_wording_and_rejects_unknown_wording(monkeypatch):
    specs = ce.parse_variant_specs(
        "ctrl_arm:30@baseline,treat_a:35@record_not_grade_wording,treat_b@record_not_grade_wording:35"
    )
    assert [(s.name, s.weight, s.wording, s.reply) for s in specs] == [
        ("ctrl_arm", 30, "baseline", "receipt_v1"),
        ("treat_a", 35, "record_not_grade_wording", "receipt_v1"),
        ("treat_b", 35, "record_not_grade_wording", "receipt_v1"),
    ]

    for bad in (
        "arm:50@nonexistent_wording",
        "arm@@baseline:50",
        "@record_not_grade_wording:50",
        "arm@",
    ):
        with pytest.raises(ValueError):
            ce.parse_variant_specs(bad)

    monkeypatch.setenv("UNITARES_CHECKIN_EXPERIMENT_VARIANTS", "arm:50@unknown_wording")
    recovered = ce.resolve_experiment_config()
    assert recovered.enabled is True
    assert [v.name for v in recovered.variants] == ["control", "record_not_grade_wording"]


def test_step3_balance_and_stage_independence_from_step2():
    cfg = ce.resolve_experiment_config()
    counts = {"control": 0, "record_not_grade_wording": 0}
    step2_variants = ce.parse_variant_specs(ce.STEP2_VARIANT_SPEC)
    changed_bucket = 0
    for idx in range(2_000):
        key = f"transport:mcpsid:{idx:024x}"
        arm3 = ce.assign_checkin_variant(ce.STEP3_EXPERIMENT_ID, key, cfg.variants)
        counts[arm3.name] += 1
        arm2 = ce.assign_checkin_variant(ce.STEP2_EXPERIMENT_ID, key, step2_variants)
        if (arm3.name == "control") != (arm2.name == "control"):
            changed_bucket += 1
    assert 900 <= counts["control"] <= 1_100
    assert 900 <= counts["record_not_grade_wording"] <= 1_100
    assert 800 <= changed_bucket <= 1_200


def test_record_not_grade_wording_meets_legibility_vocab_and_byte_contracts():
    from src.governance_glossary import EISV_INLINE_SUMMARY

    sync_ctrl = ce.checkin_tool_description("sync_state", wording_variant="baseline")
    sync_rNg = ce.checkin_tool_description(
        "sync_state", wording_variant="record_not_grade_wording"
    )
    assert sync_ctrl != sync_rNg
    assert "not a grade" in sync_rNg
    assert "observational state estimate" in sync_rNg
    assert "to grade that check-in" not in sync_rNg
    assert "call the separate simulate_update tool" in sync_rNg
    assert not _find_private_vocab(sync_rNg, "sync_state.record_not_grade_wording")
    # Conforms fully to the routing-line contract (<= 140 char Line 1, verb opener, no dated policy IDs)
    assert check_description("sync_state", sync_rNg) == []

    pau_short = ce.checkin_tool_description(
        "process_agent_update",
        wording_variant="record_not_grade_wording",
        verbosity="short",
    )
    pau_full = ce.checkin_tool_description(
        "process_agent_update",
        wording_variant="record_not_grade_wording",
        verbosity="full",
    )
    assert check_description("process_agent_update", pau_short) == []
    assert EISV_INLINE_SUMMARY in pau_short
    assert pau_short.count(EISV_INLINE_SUMMARY) == 1
    assert pau_full.count(EISV_INLINE_SUMMARY) == 1
    assert "observational state estimate rather than a grade" in pau_short
    assert "nothing to grade this check-in against" not in pau_short
    assert "nothing to grade this check-in against" not in pau_full
    assert "Record a work check-in. After admission" not in pau_full
    assert "the separate simulate_update tool" in pau_short
    assert "S22 PROVENANCE FIELDS" in pau_full

    # Verify progressive surface byte ratchet also holds when sync_state carries
    # record_not_grade_wording.
    listed = asyncio.run(mcp_server.mcp.list_tools())
    rewritten = []
    for tool in listed:
        if tool.name == "sync_state":
            cloned = tool.model_copy(update={"description": sync_rNg})
            rewritten.append(cloned)
        else:
            rewritten.append(tool)
    wire_bytes = len(
        ListToolsResult(tools=rewritten)
        .model_dump_json(by_alias=True, exclude_none=True)
        .encode("utf-8")
    )
    assert (
        PROGRESSIVE_SURFACE_CEILING_BYTES - PROGRESSIVE_SURFACE_SLACK_BYTES
        <= wire_bytes
        <= PROGRESSIVE_SURFACE_CEILING_BYTES
    )
    # Static catalog measurement remains untouched
    assert surface_cost.measure_profile("progressive", "catalog").available


# ---------------------------------------------------------------------------
# 2. Live Streamable HTTP (/mcp/ and /mcp/full/) wording & attribution
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_streamable_http_stateless_vs_session_scoped_tools_list_honesty(
    monkeypatch, tmp_path
):
    ledger_path = tmp_path / "step3_mcp_state.jsonl"
    monkeypatch.setenv("UNITARES_CHECKIN_EXPERIMENT_STATE_FILE", str(ledger_path))

    persisted: list[dict] = []

    async def _append(audit_ev):
        persisted.append(
            {
                "ts": audit_ev.ts,
                "event_id": audit_ev.event_id,
                "event_type": audit_ev.event_type,
                "agent_id": audit_ev.agent_id,
                "session_id": audit_ev.session_id,
                "payload": audit_ev.payload,
            }
        )
        return True

    live_db = SimpleNamespace(_pool=object(), append_audit_event=_append)
    monkeypatch.setattr("src.db.get_db", lambda: live_db)

    arm_sids = _find_mcp_session_ids_by_arm()
    baseline_sync_desc = ce.checkin_tool_description(
        "sync_state", wording_variant="baseline"
    )
    rNg_sync_desc = ce.checkin_tool_description(
        "sync_state", wording_variant="record_not_grade_wording"
    )
    baseline_pau_desc = ce.checkin_tool_description(
        "process_agent_update", wording_variant="baseline", verbosity="short"
    )
    rNg_pau_desc = ce.checkin_tool_description(
        "process_agent_update",
        wording_variant="record_not_grade_wording",
        verbosity="short",
    )

    async with _mounted_mcp_app() as app:
        # A. Stateless /mcp/ tools/list (no Mcp-Session-Id or X-Session-ID):
        #    MUST serve baseline wording and emit zero session exposure rows.
        async with _open_mcp_session(app, "/mcp/") as stateless_session:
            await stateless_session.initialize()
            res_stateless = await stateless_session.list_tools()
        by_name_stateless = {t.name: t for t in res_stateless.tools}
        assert by_name_stateless["sync_state"].description == baseline_sync_desc
        assert "process_agent_update" not in by_name_stateless
        await asyncio.sleep(0)
        assert persisted == []
        assert ce.unattributed_surface_counts().get("mcp_tools_list", 0) >= 1

        # B. Treatment session on /mcp/full/ WITH Mcp-Session-Id:
        #    receives record_not_grade_wording on BOTH sync_state and process_agent_update,
        #    with byte-identical inputSchema and non-mutated shared FastMCP Tool objects.
        async with _open_mcp_session(
            app,
            "/mcp/full/",
            headers={"Mcp-Session-Id": arm_sids["record_not_grade_wording"]},
        ) as treat_session:
            await treat_session.initialize()
            res_treat = await treat_session.list_tools()
        by_name_treat = {t.name: t for t in res_treat.tools}
        assert by_name_treat["sync_state"].description == rNg_sync_desc
        assert by_name_treat["process_agent_update"].description == rNg_pau_desc
        assert get_tool_input_schema(by_name_treat["sync_state"]) == get_tool_input_schema(
            by_name_stateless["sync_state"]
        )

        # C. Control session on /mcp/full/ WITH Mcp-Session-Id AFTER treatment ran:
        #    proves shared mounted FastMCP Tool objects were NEVER mutated in place!
        async with _open_mcp_session(
            app,
            "/mcp/full/",
            headers={"Mcp-Session-Id": arm_sids["control"]},
        ) as ctrl_session:
            await ctrl_session.initialize()
            res_ctrl = await ctrl_session.list_tools()
        by_name_ctrl = {t.name: t for t in res_ctrl.tools}
        assert by_name_ctrl["sync_state"].description == baseline_sync_desc
        assert by_name_ctrl["process_agent_update"].description == baseline_pau_desc
        assert get_tool_input_schema(by_name_ctrl["sync_state"]) == get_tool_input_schema(
            by_name_treat["sync_state"]
        )
        await asyncio.sleep(0)

    assert len(persisted) == 2
    by_variant = {r["payload"]["variant"]: r["payload"] for r in persisted}
    assert by_variant["control"]["wording_variant"] == "baseline"
    assert by_variant["control"]["wording_delivered"] is True
    assert by_variant["record_not_grade_wording"]["wording_variant"] == "record_not_grade_wording"
    assert by_variant["record_not_grade_wording"]["wording_delivered"] is True

    # Durable JSONL ledger survives restart and retains delivered wording per arm
    ce.reset_experiment_state_for_tests()
    treat_onboard = ce.note_onboard_exposure(
        agent_id=str(uuid.uuid4()),
        minted_session_id="agent-treat-minted-1",
        signals=SessionSignals(mcp_session_id=arm_sids["record_not_grade_wording"]),
    )
    assert treat_onboard is not None
    assert treat_onboard["payload"]["variant"] == "record_not_grade_wording"
    assert treat_onboard["payload"]["wording_variant"] == "record_not_grade_wording"
    assert treat_onboard["payload"]["wording_delivered"] is True


@pytest.mark.asyncio
async def test_stateless_onboard_without_wording_surface_is_honest_until_describe_tool_upgrades(
    monkeypatch, tmp_path
):
    ledger_path = tmp_path / "step3_upgrade_state.jsonl"
    monkeypatch.setenv("UNITARES_CHECKIN_EXPERIMENT_STATE_FILE", str(ledger_path))

    persisted: list[dict] = []
    fail_next_db_write = False

    async def _append(audit_ev):
        nonlocal fail_next_db_write
        if fail_next_db_write:
            fail_next_db_write = False
            return False
        persisted.append(
            {
                "ts": audit_ev.ts,
                "event_id": audit_ev.event_id,
                "event_type": audit_ev.event_type,
                "agent_id": audit_ev.agent_id,
                "session_id": audit_ev.session_id,
                "payload": audit_ev.payload,
            }
        )
        return True

    live_db = SimpleNamespace(_pool=object(), append_audit_event=_append)
    monkeypatch.setattr("src.db.get_db", lambda: live_db)

    csids = _find_csids_by_arm()
    treat_csid = csids["record_not_grade_wording"]
    ctrl_csid = csids["control"]
    treat_agent = str(uuid.uuid4())
    ctrl_agent = str(uuid.uuid4())
    t0 = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)

    # 1. Both stateless sessions onboard WITHOUT prior attributed tools/list:
    #    neither has seen record_not_grade_wording yet!
    ev_treat_onb = ce.note_onboard_exposure(
        agent_id=treat_agent,
        minted_session_id=treat_csid,
    )
    ev_ctrl_onb = ce.note_onboard_exposure(
        agent_id=ctrl_agent,
        minted_session_id=ctrl_csid,
    )
    assert ev_treat_onb is not None and ev_ctrl_onb is not None
    ev_treat_onb["ts"] = t0 + timedelta(seconds=5)
    ev_ctrl_onb["ts"] = t0 + timedelta(seconds=5)
    await asyncio.sleep(0)

    assert ev_treat_onb["payload"]["variant"] == "record_not_grade_wording"
    # Honest attribution: session has NOT seen record_not_grade_wording yet!
    assert ev_treat_onb["payload"]["wording_variant"] == "baseline"
    assert ev_treat_onb["payload"]["assigned_wording_variant"] == "record_not_grade_wording"
    assert ev_treat_onb["payload"]["wording_delivered"] is False

    # Before any wording surface runs, BOTH stateless sessions are excluded
    # symmetrically via unexposed_wording_sessions_excluded (zero dilution or bias).
    pre_report = compute_checkin_experiment_report(
        experiment_id=ce.STEP3_EXPERIMENT_ID,
        window_start=t0,
        window_end=t0 + timedelta(hours=1),
        as_of=t0 + timedelta(hours=1),
        exposures=list(persisted),
    )
    assert pre_report["attrition"]["eligible_exposed_sessions"] == 0
    assert pre_report["attrition"]["unexposed_wording_sessions_excluded"] == 2
    assert pre_report["attrition"]["wording_exclusions"]["no_delivery_row_no_checkin"] == 2
    assert "2 without an agent check-in" in format_human_report(pre_report)
    assert pre_report["variants"] == {}

    # 2. Treatment session calls describe_tool(sync_state), but first DB write FAILS:
    #    caller still gets record_not_grade_wording, and retry on next call succeeds!
    fail_next_db_write = True
    ctx_tok = set_session_context(
        session_key="127.0.0.1:abc123",
        client_session_id=treat_csid,
        agent_id=treat_agent,
        identity_result={"agent_uuid": treat_agent},
    )
    try:
        desc_lite = json.loads(
            (
                await handle_describe_tool(
                    {
                        "tool_name": "sync_state",
                        "lite": True,
                        "client_session_id": treat_csid,
                    }
                )
            )[0].text
        )
        assert "not a grade" in desc_lite["description"]
        assert not _find_private_vocab(desc_lite, "describe_tool(sync_state, lite=True)")
        await asyncio.sleep(0)
        # First DB write failed -> _RECORDED_WORDING_EXPOSURES has NOT committed yet!
        assert len(persisted) == 2

        # Next call (describe_tool lite=False) retries and commits wording_delivered=True!
        desc_full = json.loads(
            (
                await handle_describe_tool(
                    {
                        "tool_name": "sync_state",
                        "lite": False,
                        "client_session_id": treat_csid,
                    }
                )
            )[0].text
        )
        assert "observational state estimate, not a grade" in desc_full["tool"]["description"]
        await asyncio.sleep(0)
    finally:
        reset_session_context(ctx_tok)

    # Control session calls list_tools(lite=True) -> names only, NOT wording delivery!
    ctx_ctrl = set_session_context(
        session_key="127.0.0.1:def456",
        client_session_id=ctrl_csid,
        agent_id=ctrl_agent,
        identity_result={"agent_uuid": ctrl_agent},
    )
    try:
        await handle_list_tools({"lite": True, "client_session_id": ctrl_csid})
        await asyncio.sleep(0)
        assert len(persisted) == 3  # Only treat's upgrade row was added so far!

        # Control session now calls list_tools(lite=False) -> delivers baseline wording!
        list_full = json.loads(
            (await handle_list_tools({"lite": False, "client_session_id": ctrl_csid}))[0].text
        )
        by_name = {t["name"]: t["description"] for t in list_full["tools"]}
        expected_ctrl_first_line = ce.checkin_tool_description(
            "sync_state", wording_variant="baseline"
        ).splitlines()[0]
        assert by_name["sync_state"] == expected_ctrl_first_line
        assert "\n" not in by_name["sync_state"]
        assert "not a grade" not in by_name["sync_state"]
        await asyncio.sleep(0)
    finally:
        reset_session_context(ctx_ctrl)

    # Treatment session calling list_tools(lite=False) gets the matching single
    # first-line routing shape (no multi-line summary/length confound vs control).
    ctx_treat_list = set_session_context(
        session_key="127.0.0.1:abc123",
        client_session_id=treat_csid,
        agent_id=treat_agent,
        identity_result={"agent_uuid": treat_agent},
    )
    try:
        treat_list_full = json.loads(
            (await handle_list_tools({"lite": False, "client_session_id": treat_csid}))[0].text
        )
        treat_by_name = {t["name"]: t["description"] for t in treat_list_full["tools"]}
        expected_treat_first_line = ce.checkin_tool_description(
            "sync_state", wording_variant="record_not_grade_wording"
        ).splitlines()[0]
        assert treat_by_name["sync_state"] == expected_treat_first_line
        assert "\n" not in treat_by_name["sync_state"]
        assert "not a grade" in treat_by_name["sync_state"]
        assert "\n" not in treat_by_name["process_agent_update"]
        await asyncio.sleep(0)
    finally:
        reset_session_context(ctx_treat_list)

    assert len(persisted) == 4
    for row in persisted:
        row["ts"] = t0 + timedelta(seconds=10)

    post_report = compute_checkin_experiment_report(
        experiment_id=ce.STEP3_EXPERIMENT_ID,
        window_start=t0,
        window_end=t0 + timedelta(hours=1),
        as_of=t0 + timedelta(hours=1),
        exposures=list(persisted),
    )
    assert post_report["attrition"]["eligible_exposed_sessions"] == 2
    assert post_report["attrition"]["unexposed_wording_sessions_excluded"] == 0
    assert post_report["variants"]["control"]["wording_variants_served"] == ["baseline"]
    assert post_report["variants"]["record_not_grade_wording"]["wording_variants_served"] == [
        "record_not_grade_wording"
    ]
    human = format_human_report(post_report)
    assert "unexposed_wording=0" in human


@pytest.mark.asyncio
async def test_post_onboard_x_session_id_matching_minted_csid_inherits_arm_on_rest_tools_list(
    monkeypatch,
):
    persisted: list[dict] = []

    async def _append(audit_ev):
        persisted.append(
            {
                "ts": audit_ev.ts,
                "event_id": audit_ev.event_id,
                "event_type": audit_ev.event_type,
                "agent_id": audit_ev.agent_id,
                "session_id": audit_ev.session_id,
                "payload": audit_ev.payload,
            }
        )
        return True

    live_db = SimpleNamespace(_pool=object(), append_audit_event=_append)
    monkeypatch.setattr("src.db.get_db", lambda: live_db)
    monkeypatch.delenv("UNITARES_HTTP_API_TOKEN", raising=False)

    # Find a minted csid whose caller_session arm is record_not_grade_wording,
    # even if transport:xsid:<hash> would have hashed to control!
    cfg = ce.resolve_experiment_config()
    chosen_csid = None
    for idx in range(500):
        cand = f"agent-5e728ecb-{idx:04x}"
        cref = ce._session_audit_ref(cand, trusted_minted=True)
        assert cref is not None
        csid_arm = ce.assign_checkin_variant(
            cfg.experiment_id,
            ce._assignment_key_for_session_ref("csid", cref),
            cfg.variants,
        )
        xsid_tref = ce.transport_session_digest(SessionSignals(x_session_id=cand))
        assert xsid_tref is not None
        xsid_arm = ce.assign_checkin_variant(
            cfg.experiment_id, f"transport:{xsid_tref}", cfg.variants
        )
        if csid_arm.name == "record_not_grade_wording" and xsid_arm.name == "control":
            chosen_csid = cand
            break
    assert chosen_csid is not None

    agent_uuid = str(uuid.uuid4())
    ev_onb = ce.note_onboard_exposure(agent_id=agent_uuid, minted_session_id=chosen_csid)
    assert ev_onb is not None
    assert ev_onb["payload"]["variant"] == "record_not_grade_wording"
    assert ev_onb["payload"]["wording_delivered"] is False
    await asyncio.sleep(0)

    # Later GET /v1/tools?mode=full carrying X-Session-ID: <chosen_csid>
    req = SimpleNamespace(
        query_params={"mode": "full"},
        headers={"X-Session-ID": chosen_csid},
        client=SimpleNamespace(host="127.0.0.1"),
    )
    resp = await http_list_tools(req)
    body = json.loads(resp.body)
    fn_by_name = {
        entry["function"]["name"]: entry["function"]["description"]
        for entry in body["tools"]
    }
    assert "not a grade" in fn_by_name["sync_state"]
    assert "rather than a grade" in fn_by_name["process_agent_update"]
    await asyncio.sleep(0)

    t0 = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)
    for idx, row in enumerate(persisted):
        row["ts"] = t0 + timedelta(seconds=idx + 1)

    report = compute_checkin_experiment_report(
        experiment_id=cfg.experiment_id,
        window_start=t0,
        window_end=t0 + timedelta(hours=1),
        as_of=t0 + timedelta(hours=1),
        exposures=persisted,
    )
    assert report["attrition"]["total_linked_sessions_seen"] == 1
    assert report["attrition"]["eligible_exposed_sessions"] == 1
    assert report["attrition"]["mixed_variant_sessions_excluded"] == 0
    assert list(report["variants"].keys()) == ["record_not_grade_wording"]


def test_step3_cross_wording_reconnect_is_quarantined_in_mixed_variant_attrition():
    t0 = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)
    agent_uuid = str(uuid.uuid4())
    exposures = [
        {
            "ts": t0 + timedelta(seconds=5),
            "agent_id": None,
            "session_id": "mcpsid:conn_alpha_00000000000001",
            "payload": {
                "experiment_id": ce.STEP3_EXPERIMENT_ID,
                "variant": "control",
                "wording_variant": "baseline",
                "assigned_wording_variant": "baseline",
                "wording_delivered": True,
                "experiment_varies_wording": True,
                "transport_session_ref": "mcpsid:conn_alpha_00000000000001",
                "exposure_surface": "mcp_tools_list",
            },
        },
        {
            "ts": t0 + timedelta(seconds=10),
            "agent_id": agent_uuid,
            "session_id": "csid:sess_reconnect_step3",
            "payload": {
                "experiment_id": ce.STEP3_EXPERIMENT_ID,
                "variant": "control",
                "wording_variant": "baseline",
                "assigned_wording_variant": "baseline",
                "wording_delivered": True,
                "experiment_varies_wording": True,
                "transport_session_ref": "mcpsid:conn_alpha_00000000000001",
                "exposure_surface": "onboard",
            },
        },
        # Reconnect on a new transport that served record_not_grade_wording before csid resumed
        {
            "ts": t0 + timedelta(minutes=5),
            "agent_id": None,
            "session_id": "mcpsid:conn_beta_00000000000002",
            "payload": {
                "experiment_id": ce.STEP3_EXPERIMENT_ID,
                "variant": "record_not_grade_wording",
                "wording_variant": "record_not_grade_wording",
                "assigned_wording_variant": "record_not_grade_wording",
                "wording_delivered": True,
                "experiment_varies_wording": True,
                "transport_session_ref": "mcpsid:conn_beta_00000000000002",
                "exposure_surface": "mcp_tools_list",
            },
        },
        {
            "ts": t0 + timedelta(minutes=6),
            "agent_id": agent_uuid,
            "session_id": "csid:sess_reconnect_step3",
            "payload": {
                "experiment_id": ce.STEP3_EXPERIMENT_ID,
                "variant": "control",
                "wording_variant": "baseline",
                "assigned_wording_variant": "baseline",
                "wording_delivered": True,
                "experiment_varies_wording": True,
                "transport_session_ref": "mcpsid:conn_beta_00000000000002",
                "exposure_surface": "tool_call:sync_state",
            },
        },
    ]
    report = compute_checkin_experiment_report(
        experiment_id=ce.STEP3_EXPERIMENT_ID,
        window_start=t0,
        window_end=t0 + timedelta(hours=1),
        as_of=t0 + timedelta(hours=1),
        exposures=exposures,
    )
    assert report["attrition"]["total_linked_sessions_seen"] == 1
    assert report["attrition"]["mixed_variant_sessions_excluded"] == 1
    assert report["attrition"]["eligible_exposed_sessions"] == 0


def test_checkin_before_late_wording_delivery_is_excluded_symmetrically():
    t0 = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)
    aid = str(uuid.uuid4())
    exposures = [
        {
            "ts": t0 + timedelta(minutes=1),
            "agent_id": aid,
            "session_id": "csid:late-describe",
            "payload": {
                "experiment_id": ce.STEP3_EXPERIMENT_ID,
                "variant": "record_not_grade_wording",
                "wording_variant": "baseline",
                "assigned_wording_variant": "record_not_grade_wording",
                "wording_delivered": False,
                "experiment_varies_wording": True,
                "exposure_surface": "onboard",
            },
        },
        {
            "ts": t0 + timedelta(minutes=20),
            "agent_id": aid,
            "session_id": "csid:late-describe",
            "payload": {
                "experiment_id": ce.STEP3_EXPERIMENT_ID,
                "variant": "record_not_grade_wording",
                "wording_variant": "record_not_grade_wording",
                "assigned_wording_variant": "record_not_grade_wording",
                "wording_delivered": True,
                "experiment_varies_wording": True,
                "exposure_surface": "describe_tool:sync_state",
            },
        },
    ]
    checkins = [
        {
            "ts": t0 + timedelta(minutes=5),
            "agent_id": aid,
            "session_id": "csid:late-describe",
            "payload": {
                "experiment_id": ce.STEP3_EXPERIMENT_ID,
                "variant": "record_not_grade_wording",
                "wording_variant": "baseline",
                "assigned_wording_variant": "record_not_grade_wording",
                "wording_delivered": False,
                "experiment_varies_wording": True,
                "epistemic_class": "agent_report",
                "checkpoint_id": "cp-before-wording",
            },
        }
    ]
    report = compute_checkin_experiment_report(
        experiment_id=ce.STEP3_EXPERIMENT_ID,
        window_start=t0,
        window_end=t0 + timedelta(hours=1),
        as_of=t0 + timedelta(hours=1),
        exposures=exposures,
        checkins=checkins,
    )
    assert report["attrition"]["eligible_exposed_sessions"] == 0
    assert report["attrition"]["unexposed_wording_sessions_excluded"] == 1
    assert report["attrition"]["wording_exclusions"]["first_delivery_row_after_checkin"] == 1
    assert "First delivery row after an agent check-in: 1" in format_human_report(report)

    # The check-in can report delivery even if the exposure write failed.
    # Only the missing exposure row determines this exclusion.
    checkins[0]["payload"]["wording_delivered"] = True
    missing = compute_checkin_experiment_report(
        experiment_id=ce.STEP3_EXPERIMENT_ID,
        window_start=t0,
        window_end=t0 + timedelta(hours=1),
        as_of=t0 + timedelta(hours=1),
        exposures=exposures[:1],
        checkins=checkins,
    )
    assert missing["attrition"]["unexposed_wording_sessions_excluded"] == 1
    assert missing["attrition"]["wording_exclusions"]["no_delivery_row_with_checkin"] == 1
    assert "1 with one or more" in format_human_report(missing)


def test_undelivered_reconnect_transport_row_preserves_arm_symmetry():
    t0 = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)
    aid_treat = str(uuid.uuid4())
    aid_ctrl = str(uuid.uuid4())
    exposures = [
        # Treatment session exposed to wording on initial transport, then reconnects on a
        # control-hashing transport where an undelivered tool_call row logs before csid binds.
        {
            "ts": t0 + timedelta(minutes=1),
            "agent_id": aid_treat,
            "session_id": "csid:treat-sym",
            "payload": {
                "experiment_id": ce.STEP3_EXPERIMENT_ID,
                "variant": "record_not_grade_wording",
                "wording_variant": "record_not_grade_wording",
                "assigned_wording_variant": "record_not_grade_wording",
                "wording_delivered": True,
                "experiment_varies_wording": True,
                "exposure_surface": "describe_tool:sync_state",
                "transport_session_ref": "mcpsid:treat_init_0000000000001",
            },
        },
        {
            "ts": t0 + timedelta(minutes=10),
            "agent_id": None,
            "session_id": "mcpsid:treat_reconn_ctrl_0000001",
            "payload": {
                "experiment_id": ce.STEP3_EXPERIMENT_ID,
                "variant": "control",
                "wording_variant": "baseline",
                "assigned_wording_variant": "baseline",
                "wording_delivered": False,
                "experiment_varies_wording": True,
                "exposure_surface": "tool_call:health_check",
                "transport_session_ref": "mcpsid:treat_reconn_ctrl_0000001",
            },
        },
        {
            "ts": t0 + timedelta(minutes=11),
            "agent_id": aid_treat,
            "session_id": "csid:treat-sym",
            "payload": {
                "experiment_id": ce.STEP3_EXPERIMENT_ID,
                "variant": "record_not_grade_wording",
                "wording_variant": "record_not_grade_wording",
                "assigned_wording_variant": "record_not_grade_wording",
                "wording_delivered": True,
                "experiment_varies_wording": True,
                "exposure_surface": "tool_call:sync_state",
                "transport_session_ref": "mcpsid:treat_reconn_ctrl_0000001",
            },
        },
        # Mirror control session reconnecting on a treatment-hashing transport with an
        # undelivered row before csid binds.
        {
            "ts": t0 + timedelta(minutes=2),
            "agent_id": aid_ctrl,
            "session_id": "csid:ctrl-sym",
            "payload": {
                "experiment_id": ce.STEP3_EXPERIMENT_ID,
                "variant": "control",
                "wording_variant": "baseline",
                "assigned_wording_variant": "baseline",
                "wording_delivered": True,
                "experiment_varies_wording": True,
                "exposure_surface": "describe_tool:sync_state",
                "transport_session_ref": "mcpsid:ctrl_init_00000000000001",
            },
        },
        {
            "ts": t0 + timedelta(minutes=12),
            "agent_id": None,
            "session_id": "mcpsid:ctrl_reconn_treat_0000001",
            "payload": {
                "experiment_id": ce.STEP3_EXPERIMENT_ID,
                "variant": "record_not_grade_wording",
                "wording_variant": "baseline",
                "assigned_wording_variant": "record_not_grade_wording",
                "wording_delivered": False,
                "experiment_varies_wording": True,
                "exposure_surface": "tool_call:health_check",
                "transport_session_ref": "mcpsid:ctrl_reconn_treat_0000001",
            },
        },
        {
            "ts": t0 + timedelta(minutes=13),
            "agent_id": aid_ctrl,
            "session_id": "csid:ctrl-sym",
            "payload": {
                "experiment_id": ce.STEP3_EXPERIMENT_ID,
                "variant": "control",
                "wording_variant": "baseline",
                "assigned_wording_variant": "baseline",
                "wording_delivered": True,
                "experiment_varies_wording": True,
                "exposure_surface": "tool_call:sync_state",
                "transport_session_ref": "mcpsid:ctrl_reconn_treat_0000001",
            },
        },
    ]
    report = compute_checkin_experiment_report(
        experiment_id=ce.STEP3_EXPERIMENT_ID,
        window_start=t0,
        window_end=t0 + timedelta(hours=1),
        as_of=t0 + timedelta(hours=1),
        exposures=exposures,
    )
    assert report["attrition"]["mixed_variant_sessions_excluded"] == 0
    assert report["attrition"]["eligible_exposed_sessions"] == 2
    assert report["variants"]["control"]["exposed_sessions"] == 1
    assert report["variants"]["record_not_grade_wording"]["exposed_sessions"] == 1


def test_late_wording_delivery_uses_delivery_time_for_enrollment_and_excludes_prior_activity():
    t0 = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)
    aid = str(uuid.uuid4())
    exposures = [
        {
            "ts": t0 + timedelta(minutes=1),
            "agent_id": aid,
            "session_id": "csid:late-win",
            "payload": {
                "experiment_id": ce.STEP3_EXPERIMENT_ID,
                "variant": "record_not_grade_wording",
                "wording_variant": "baseline",
                "assigned_wording_variant": "record_not_grade_wording",
                "wording_delivered": False,
                "experiment_varies_wording": True,
                "exposure_surface": "onboard",
            },
        },
        {
            "ts": t0 + timedelta(hours=2),
            "agent_id": aid,
            "session_id": "csid:late-win",
            "payload": {
                "experiment_id": ce.STEP3_EXPERIMENT_ID,
                "variant": "record_not_grade_wording",
                "wording_variant": "record_not_grade_wording",
                "assigned_wording_variant": "record_not_grade_wording",
                "wording_delivered": True,
                "experiment_varies_wording": True,
                "exposure_surface": "describe_tool:sync_state",
            },
        },
    ]
    outcomes = [
        {
            "ts": t0 + timedelta(minutes=5),
            "agent_id": aid,
            "session_id": "csid:late-win",
            "is_bad": True,
            "detail": {"source": "ci", "corroboration_grade": "externally_verified"},
        }
    ]
    # 10:00-11:00 window evaluated at 13:00: wording was delivered at 12:00, outside [10:00, 11:00).
    early_report = compute_checkin_experiment_report(
        experiment_id=ce.STEP3_EXPERIMENT_ID,
        window_start=t0,
        window_end=t0 + timedelta(hours=1),
        as_of=t0 + timedelta(hours=3),
        exposures=exposures,
        outcomes=outcomes,
    )
    assert early_report["attrition"]["eligible_exposed_sessions"] == 0
    assert early_report["attrition"]["outside_enrollment_window_sessions"] == 1

    # 11:00-13:00 window evaluated at 13:00: session enrolls at 12:00, and the 10:05
    # pre-wording bad outcome is NOT credited to the wording arm.
    later_report = compute_checkin_experiment_report(
        experiment_id=ce.STEP3_EXPERIMENT_ID,
        window_start=t0 + timedelta(hours=1),
        window_end=t0 + timedelta(hours=3),
        as_of=t0 + timedelta(hours=3),
        exposures=exposures,
        outcomes=outcomes,
    )
    assert later_report["attrition"]["eligible_exposed_sessions"] == 1
    arm = later_report["variants"]["record_not_grade_wording"]
    assert arm["missed_actionable_advice"]["unwarned_adverse_sessions"] == 0
    assert arm["grounded_records"]["grounded_outcome_records"] == 0


def test_in_window_late_wording_delivery_excludes_preceding_outcomes_tools_and_hooks():
    t0 = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)
    aid = str(uuid.uuid4())
    exposures = [
        {
            "ts": t0 + timedelta(minutes=1),
            "agent_id": aid,
            "session_id": "csid:in-win-late",
            "payload": {
                "experiment_id": ce.STEP3_EXPERIMENT_ID,
                "variant": "record_not_grade_wording",
                "wording_variant": "baseline",
                "assigned_wording_variant": "record_not_grade_wording",
                "wording_delivered": False,
                "experiment_varies_wording": True,
                "exposure_surface": "onboard",
            },
        },
        {
            "ts": t0 + timedelta(minutes=30),
            "agent_id": aid,
            "session_id": "csid:in-win-late",
            "payload": {
                "experiment_id": ce.STEP3_EXPERIMENT_ID,
                "variant": "record_not_grade_wording",
                "wording_variant": "record_not_grade_wording",
                "assigned_wording_variant": "record_not_grade_wording",
                "wording_delivered": True,
                "experiment_varies_wording": True,
                "exposure_surface": "describe_tool:sync_state",
            },
        },
    ]
    checkins = [
        {
            "ts": t0 + timedelta(minutes=5),
            "agent_id": aid,
            "session_id": "csid:in-win-late",
            "payload": {
                "experiment_id": ce.STEP3_EXPERIMENT_ID,
                "variant": "record_not_grade_wording",
                "epistemic_class": "substrate_interpretation",
                "checkpoint_id": "cp-hook-pre",
            },
        },
        {
            "ts": t0 + timedelta(minutes=45),
            "agent_id": aid,
            "session_id": "csid:in-win-late",
            "payload": {
                "experiment_id": ce.STEP3_EXPERIMENT_ID,
                "variant": "record_not_grade_wording",
                "wording_variant": "record_not_grade_wording",
                "wording_delivered": True,
                "epistemic_class": "agent_report",
                "checkpoint_id": "cp-agent-post",
            },
        },
    ]
    outcomes = [
        {
            "ts": t0 + timedelta(minutes=5),
            "agent_id": aid,
            "session_id": "csid:in-win-late",
            "is_bad": True,
            "detail": {"source": "ci", "corroboration_grade": "externally_verified"},
        },
        {
            "ts": t0 + timedelta(minutes=50),
            "agent_id": aid,
            "session_id": "csid:in-win-late",
            "is_bad": False,
            "detail": {"source": "ci", "corroboration_grade": "externally_verified"},
        },
    ]
    tool_calls = [
        {
            "ts": t0 + timedelta(minutes=6),
            "agent_id": aid,
            "session_id": "csid:in-win-late",
            "tool_name": "store_finding",
            "success": True,
            "payload": {"canonical_tool": "knowledge", "action": "store"},
        }
    ]
    report = compute_checkin_experiment_report(
        experiment_id=ce.STEP3_EXPERIMENT_ID,
        window_start=t0,
        window_end=t0 + timedelta(hours=1),
        as_of=t0 + timedelta(hours=1),
        exposures=exposures,
        checkins=checkins,
        outcomes=outcomes,
        tool_calls=tool_calls,
    )
    assert report["attrition"]["eligible_exposed_sessions"] == 1
    arm = report["variants"]["record_not_grade_wording"]
    assert arm["agent_checkins_total"] == 1
    assert arm["hook_checkins_excluded"] == 0
    assert arm["missed_actionable_advice"]["unwarned_adverse_sessions"] == 0
    assert arm["grounded_records"]["grounded_outcome_records"] == 1
    assert arm["grounded_records"]["sessions_with_kg_write"] == 0


# ---------------------------------------------------------------------------
# 3. Fixed receipt reply & untouched SH1 / GOLDEN_PATH across Step 3 arms
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("response_mode", [None, "compact", "full"])
@pytest.mark.parametrize("sub_action", ["approve", "guide"])
async def test_sync_state_reply_and_sh1_metrics_are_byte_identical_across_control_and_wording_arm(
    monkeypatch, response_mode, sub_action
):
    arm_sids = _find_mcp_session_ids_by_arm()
    agent_uuid = "88d266a0-c058-4053-bc38-13f6bcfb7551"
    pred_id = "64c5d92a-fe16-46a5-93f0-4e7c2848aa06"
    mint_epoch = datetime(2026, 12, 5, 12, 0, tzinfo=UTC).timestamp()

    base_sh1_result = {
        "success": True,
        "agent_id": agent_uuid,
        "status": "healthy",
        "prediction_id": pred_id,
        "decision": {
            "action": "proceed",
            "sub_action": sub_action,
            "reason": "Drift rising - narrow scope." if sub_action != "approve" else "Healthy",
            "margin": "comfortable",
            "unmeasurable_edges": ["coherence"],
        },
        "policy_evaluation": {"action": "proceed", "reason": "Healthy"},
        "enforcement": {"applied": False},
        "metrics": {
            "E": 0.72,
            "I": 0.79,
            "S": 0.21,
            "V": -0.02,
            "coherence": 0.48,
            "risk_score": 0.44 if sub_action != "approve" else 0.24,
            "verdict": "safe",
            "primary_eisv_source": "behavioral",
            "golden_path": "GOLDEN_PATH",
        },
        "checkpoint": CheckpointReceipt(
            checkpoint_id="bd7fd3ae-10d7-4124-9b55-d2f5d44ed6f7",
            identity_id=41,
            seq=7,
            prev_checkpoint_id=None,
            recorded_at=datetime(2026, 12, 5, 12, 0, tzinfo=UTC),
            accepted_attempt_id="c9d2be90-f0ca-42b6-b8b6-8c00a42ff151",
            replayed=False,
            retry_safe=True,
        ).to_dict(),
    }

    monkeypatch.setattr(
        "src.services.model_observations.attach_model_observation",
        AsyncMock(side_effect=lambda r, **_: r),
    )
    monkeypatch.setattr(
        "src.knowledge_notices.attach_notices",
        AsyncMock(side_effect=lambda name, arguments, ctx, r: r),
    )

    emitted_by_arm: dict[str, list[dict]] = {"control": [], "record_not_grade_wording": []}
    replies_by_arm: dict[str, str] = {}
    persisted_sh1_by_arm: dict[str, dict] = {}

    for arm_name, mcp_sid in arm_sids.items():
        ce.reset_experiment_state_for_tests()
        monkeypatch.setattr(
            ce,
            "_schedule_audit_events",
            lambda rows, *, task_name, _arm=arm_name: emitted_by_arm[_arm].extend(rows),
        )
        signals = SessionSignals(mcp_session_id=mcp_sid, transport="mcp")
        sig_tok = set_session_signals(signals)
        try:
            # Expose session to its assigned wording on tools/list first
            listed = ce.apply_listed_tools_wording(
                [SimpleNamespace(name="sync_state", description="baseline")],
                surface="mcp_tools_list",
                signals=signals,
            )
            if arm_name == "record_not_grade_wording":
                assert "not a grade" in listed[0].description
            else:
                assert listed[0].description == "baseline"

            fake_monitor = SimpleNamespace(
                _last_prediction_id=pred_id,
                _prediction_ttl_seconds=3600.0,
                _open_predictions={pred_id: {"created_at_epoch": mint_epoch, "confidence": 0.8}},
            )
            arm_result_copy = deepcopy(base_sh1_result)
            fake_ctx = SimpleNamespace(
                agent_uuid=agent_uuid,
                agent_id=agent_uuid,
                arguments={"response_text": "verified step 3", "complexity": 0.4, "confidence": 0.8},
                epistemic_class="agent_report",
                checkpoint_receipt=SimpleNamespace(
                    checkpoint_id="bd7fd3ae-10d7-4124-9b55-d2f5d44ed6f7",
                    replayed=False,
                ),
                checkpoint_attempt_id="c9d2be90-f0ca-42b6-b8b6-8c00a42ff151",
                result=arm_result_copy,
                response_data=deepcopy(arm_result_copy),
                monitor=fake_monitor,
            )

            async def _fake_handler(arguments, _ctx=fake_ctx):
                formatted = format_response(deepcopy(_ctx.result), dict(arguments))
                formatted["checkpoint"] = deepcopy(_ctx.result["checkpoint"])
                raw = [TextContent(type="text", text=json.dumps(formatted, ensure_ascii=False))]
                ce.record_workflow_checkin_observation(_ctx, raw)
                return raw

            monkeypatch.setitem(
                mcp_server.dispatch_tool.__globals__["TOOL_HANDLERS"]
                if hasattr(mcp_server, "dispatch_tool")
                else __import__("src.mcp_handlers", fromlist=["TOOL_HANDLERS"]).TOOL_HANDLERS,
                "process_agent_update",
                _fake_handler,
            )

            async def _bind_pre(name, arguments, ctx):
                ctx.bound_agent_id = agent_uuid
                return name, arguments, ctx

            call_args: dict = {"response_text": "verified step 3", "complexity": 0.4, "confidence": 0.8}
            if response_mode is not None:
                call_args["response_mode"] = response_mode

            res = await run_tool_dispatch_pipeline(
                name="sync_state",
                arguments=call_args,
                pre_steps=[_bind_pre, resolve_alias, validate_params],
                post_steps=[],
                post_execution_steps=POST_EXECUTION_STEPS,
            )
            assert res and len(res) == 1
            parsed_reply = json.loads(res[0].text)
            parsed_reply.pop("server_time", None)
            replies_by_arm[arm_name] = json.dumps(parsed_reply, sort_keys=True)
            persisted_sh1_by_arm[arm_name] = deepcopy(fake_ctx.result["metrics"])
        finally:
            reset_session_signals(sig_tok)

    # 100% identical reply payload AND untouched SH1 metrics across control and record_not_grade_wording!
    assert replies_by_arm["control"] == replies_by_arm["record_not_grade_wording"]
    if response_mode is None:
        assert json.loads(replies_by_arm["control"])["schema"] == "sync_state.receipt.v1"
    assert persisted_sh1_by_arm["control"] == persisted_sh1_by_arm["record_not_grade_wording"] == base_sh1_result["metrics"]

    # Meanwhile audit.events accurately records the distinct wording arms!
    ctrl_chk = next(
        r["payload"] for r in emitted_by_arm["control"] if r["event_type"] == ce.CHECKIN_EVENT_TYPE
    )
    treat_chk = next(
        r["payload"]
        for r in emitted_by_arm["record_not_grade_wording"]
        if r["event_type"] == ce.CHECKIN_EVENT_TYPE
    )
    assert ctrl_chk["variant"] == "control"
    assert ctrl_chk["wording_variant"] == "baseline"
    assert ctrl_chk["wording_delivered"] is True
    assert ctrl_chk["reply_variant"] == "receipt_v1"

    assert treat_chk["variant"] == "record_not_grade_wording"
    assert treat_chk["wording_variant"] == "record_not_grade_wording"
    assert treat_chk["wording_delivered"] is True
    assert treat_chk["reply_variant"] == "receipt_v1"
