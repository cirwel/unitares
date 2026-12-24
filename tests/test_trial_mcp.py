"""Tests for zero-dependency single-process SQLite trial MCP mode (src/trial_mcp.py)."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import threading

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from scripts.dev.portable_knowledge_bundle import restore_sqlite, search_sqlite, validate_bundle
from src.mcp_handlers.knowledge import validation_helpers
from src.portable_bundle import BundleValidationError, create_bundle
from src.trial_mcp import (
    CLOSURE_CLASSES,
    SCHEMA_VERSION,
    TRIAL_INSTRUCTIONS,
    TrialSessionState,
    TrialStore,
    VALID_DISCOVERY_TYPES,
    VALID_SEVERITIES,
    build_trial_server,
    cli_main,
    trial_instructions,
    trial_tool_definitions,
)


@pytest.fixture(autouse=True)
def _no_ambient_assessor(monkeypatch):
    """A developer's own opt-in must not change what these tests call the default."""
    monkeypatch.delenv("UNITARES_CHECKIN_ASSESSOR", raising=False)


def test_enum_parity_with_full_stack():
    assert VALID_DISCOVERY_TYPES == validation_helpers.VALID_DISCOVERY_TYPES
    assert VALID_SEVERITIES == validation_helpers.VALID_SEVERITIES
    assert CLOSURE_CLASSES == validation_helpers.CLOSURE_CLASSES


def test_tools_list_schema_budget_and_instructions():
    tools = trial_tool_definitions()
    assert len(tools) == 6
    names = {t.name for t in tools}
    assert names == {
        "start_session",
        "search_shared_memory",
        "store_finding",
        "update_finding",
        "sync_state",
        "record_result",
    }
    serialized = json.dumps(
        [t.model_dump(by_alias=True, exclude_none=True) for t in tools],
        ensure_ascii=False,
    ).encode("utf-8")
    assert len(serialized) < 5000, f"trial tools/list schema too large: {len(serialized)} B"
    assert TRIAL_INSTRUCTIONS.startswith("UNITARES (trial mode):")
    assert "SQLite" in TRIAL_INSTRUCTIONS
    assert "nothing is scored" in TRIAL_INSTRUCTIONS
    assert "EISV" not in TRIAL_INSTRUCTIONS
    assert "posture='observe'" in trial_instructions("eisv")
    assert "export-bundle" in TRIAL_INSTRUCTIONS


def test_blocked_db_redis_imports_in_fresh_subprocess():
    repo_root = str(Path(__file__).resolve().parents[1])
    probe = r"""
import sys
for blocked in ("asyncpg", "redis", "src.db", "src.cache", "src.mcp_handlers", "src.agent_state"):
    sys.modules[blocked] = None  # force ModuleNotFoundError if imported

from src.trial_mcp import TrialSessionState, TrialStore, cli_main
store = TrialStore(":memory:")
sess = TrialSessionState()
s = store.start_session(sess, {"force_new": True})
assert s["success"] is True
f1 = store.store_finding(sess, {"summary": "Subprocess check", "discovery_type": "bug_found"})
assert f1["success"] is True
u1 = store.update_finding(sess, {"discovery_id": f1["discovery_id"], "status": "resolved", "closure_class": "fix_verified"})
assert u1["success"] is True
q = store.search_shared_memory({"query": "Subprocess"})
assert q["count"] == 1
st = store.sync_state(sess, {"complexity": 0.4, "confidence": 0.9})
assert st["assessor"] == "none" and st["prediction_id"]
res = store.record_result(sess, {"outcome_type": "test_passed", "prediction_id": st["prediction_id"]})
assert res["prediction_bound"] is True
store.close()
print("BLOCKED_IMPORT_OK")
"""
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert "BLOCKED_IMPORT_OK" in proc.stdout


@pytest.mark.asyncio
async def test_mcp_server_std_trial_flag_and_env_stdio_roundtrip(tmp_path):
    repo_root = str(Path(__file__).resolve().parents[1])
    db_flag = tmp_path / "flag.sqlite3"
    params = StdioServerParameters(
        command=sys.executable,
        args=["src/mcp_server_std.py", "--trial", "--db", str(db_flag)],
        cwd=repo_root,
    )
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            init = await s.initialize()
            assert "UNITARES (trial mode)" in (init.instructions or "")
            tools = (await s.list_tools()).tools
            assert len(tools) == 6
            start_txt = (await s.call_tool("start_session", {"force_new": True})).content[0].text
            assert len(start_txt.encode("utf-8")) < 220
            start_data = json.loads(start_txt)
            assert start_data["success"] is True

            store_txt = (
                await s.call_tool("store_finding", {"summary": "Stdio finding", "tags": ["stdio"]})
            ).content[0].text
            assert len(store_txt.encode("utf-8")) < 220
            did = json.loads(store_txt)["discovery_id"]

            chk_txt = (
                await s.call_tool("sync_state", {"complexity": 0.3, "confidence": 0.7})
            ).content[0].text
            assert len(chk_txt.encode("utf-8")) < 320
            chk = json.loads(chk_txt)
            assert chk["assessor"] == "none"
            assert not {"risk_score", "advisory_verdict", "action", "posture"} & chk.keys()

            rec_txt = (
                await s.call_tool(
                    "record_result",
                    {"outcome_type": "test_passed", "prediction_id": chk["prediction_id"]},
                )
            ).content[0].text
            assert len(rec_txt.encode("utf-8")) < 280
            assert json.loads(rec_txt)["prediction_bound"] is True

            search_txt = (await s.call_tool("search_shared_memory", {"discovery_id": did})).content[0].text
            assert json.loads(search_txt)["discovery"]["summary"] == "Stdio finding"

    # Also test UNITARES_TRIAL_MODE=1 env var without --trial CLI flag.
    db_env = tmp_path / "env.sqlite3"
    env = dict(os.environ)
    env["UNITARES_TRIAL_MODE"] = "1"
    env["UNITARES_TRIAL_DB"] = str(db_env)
    env_params = StdioServerParameters(
        command=sys.executable,
        args=["src/mcp_server_std.py"],
        cwd=repo_root,
        env=env,
    )
    async with stdio_client(env_params) as (r, w):
        async with ClientSession(r, w) as s:
            init = await s.initialize()
            assert "UNITARES (trial mode)" in (init.instructions or "")


def test_three_agent_walkthrough_update_supersede_and_search_edge_cases(tmp_path):
    db_path = tmp_path / "walkthrough.sqlite3"
    store = TrialStore(db_path)
    try:
        a1 = TrialSessionState()
        a2 = TrialSessionState()
        a3 = TrialSessionState()
        store.start_session(a1, {"force_new": True, "client_hint": "codex"})
        store.start_session(a2, {"force_new": True, "client_hint": "claude"})
        store.start_session(a3, {"force_new": True, "client_hint": "hermes"})

        f1 = store.store_finding(
            a1,
            {
                "summary": "Upload retry test is flaky near midnight: AND/OR edge?",
                "details": "Failed with foo:bar token a-b.",
                "discovery_type": "bug",
                "tags": ["PostgreSQL", "Retry"],
            },
        )
        assert f1["success"] is True

        f2 = store.store_finding(
            a2,
            {
                "summary": "Clock-skew bug in upload retry window",
                "details": "Fixed monotonic deadline calculation.",
                "discovery_type": "bug_fix",
                "supersedes": f1["discovery_id"],
                "tags": ["postgres", "clock-skew"],
            },
        )
        assert f2["success"] is True
        assert f2["superseded"] == f1["discovery_id"]

        # Racing / second agent attempting to supersede the same target fails atomically.
        race = store.store_finding(
            a3,
            {
                "summary": "Duplicate superseder",
                "supersedes": f1["discovery_id"],
            },
        )
        assert race["success"] is False
        assert race["superseded_by"] == [f2["discovery_id"]]

        # FTS5 punctuation and boolean keywords in raw query must not raise syntax errors.
        q_punct = store.search_shared_memory({"query": 'AND "retry" foo:bar a-b NEAR OR'})
        assert q_punct["success"] is True
        assert q_punct["count"] >= 1

        # 3rd agent finds both and sees superseded_by forward link.
        q = store.search_shared_memory({"query": "retry"})
        by_id = {row["discovery_id"]: row for row in q["results"]}
        assert f1["discovery_id"] in by_id
        assert by_id[f1["discovery_id"]]["status"] == "superseded"
        assert by_id[f1["discovery_id"]]["superseded_by"] == [f2["discovery_id"]]
        assert f2["discovery_id"] in by_id

        # 1-hop full open via discovery_id.
        opened = store.search_shared_memory({"discovery_id": f2["discovery_id"]})
        assert opened["discovery"]["details"] == "Fixed monotonic deadline calculation."

        # update_finding rejects status='superseded', enforces closure rules, and updates status cleanly.
        bad_sup = store.update_finding(a2, {"discovery_id": f2["discovery_id"], "status": "superseded"})
        assert bad_sup["success"] is False
        bad_cc = store.update_finding(a2, {"discovery_id": f2["discovery_id"], "closure_class": "fix_verified"})
        assert bad_cc["success"] is False  # cannot attach closure_class while open

        res = store.update_finding(
            a2,
            {
                "discovery_id": f2["discovery_id"],
                "status": "resolved",
                "closure_class": "fix_verified",
                "resolution_notes": "Verified with unit test.",
            },
        )
        assert res["success"] is True and res["closure_class"] == "fix_verified"

        opened2 = store.search_shared_memory({"discovery_id": f2["discovery_id"]})
        assert opened2["discovery"]["status"] == "resolved"
        assert "Resolution notes (" in opened2["discovery"]["details"]

        reopen = store.update_finding(a2, {"discovery_id": f2["discovery_id"], "status": "open"})
        assert reopen["success"] is True and "closure_class" not in reopen

        # Superseded findings cannot be reopened or superseded a second time.
        reopen_sup = store.update_finding(a2, {"discovery_id": f1["discovery_id"], "status": "open"})
        assert reopen_sup["success"] is False
        assert store.search_shared_memory({"discovery_id": f1["discovery_id"]})["discovery"]["status"] == "superseded"
        second_sup = store.store_finding(
            a3,
            {"summary": "Attempted second superseder", "supersedes": f1["discovery_id"]},
        )
        assert second_sup["success"] is False
        assert second_sup["superseded_by"] == [f2["discovery_id"]]

        # Non-FTS5 fallback matches the same query behavior cleanly.
        store.fts5_enabled = False
        q_fallback = store.search_shared_memory({"query": "clock skew"})
        assert q_fallback["count"] >= 1
        assert q_fallback["results"][0]["discovery_id"] == f2["discovery_id"]
    finally:
        store.close()


def test_file_permissions_symlink_refusal_and_version_guard(tmp_path):
    db_dir = tmp_path / "secure_dir"
    db_path = db_dir / "trial.sqlite3"
    store = TrialStore(db_path)
    sess = TrialSessionState()
    store.store_finding(sess, {"summary": "Perm check"})
    assert (db_dir.stat().st_mode & 0o777) == 0o700
    assert (db_path.stat().st_mode & 0o777) == 0o600
    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{db_path}{suffix}")
        if sidecar.exists():
            assert (sidecar.stat().st_mode & 0o777) == 0o600
    # Bump user_version above SCHEMA_VERSION and verify fail-closed refusal.
    store._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    store.close()

    with pytest.raises(RuntimeError, match="Unsupported trial database schema version"):
        TrialStore(db_path)

    # Symlinked DB path is refused.
    link_db = tmp_path / "link.sqlite3"
    link_db.symlink_to(db_path)
    with pytest.raises(RuntimeError, match="symlink"):
        TrialStore(link_db)


def test_implicit_write_session_adoption_and_resume(tmp_path):
    db_path = tmp_path / "sessions.sqlite3"
    store = TrialStore(db_path)
    try:
        conn1 = TrialSessionState()
        # First call is a write with no start_session -> implicit bind & returned token once.
        first = store.store_finding(conn1, {"summary": "First implicit finding"})
        assert first["implicit_session"] is True
        csid = first["client_session_id"]
        uuid1 = first["agent_uuid"]

        second = store.store_finding(conn1, {"summary": "Second implicit finding"})
        assert "implicit_session" not in second
        assert second["agent_uuid"] == uuid1

        # Calling start_session(force_new=False) adopts the implicit session without orphaning rows.
        adopted = store.start_session(conn1, {})
        assert adopted["agent_uuid"] == uuid1
        assert adopted["adopted_implicit"] is True

        # New process resumes via client_session_id token.
        conn2 = TrialSessionState()
        resumed = store.start_session(conn2, {"client_session_id": csid})
        assert resumed["resumed"] is True
        assert resumed["agent_uuid"] == uuid1

        unknown = store.start_session(conn2, {"client_session_id": "trial-nonexistent"})
        assert unknown["success"] is False
    finally:
        store.close()


@pytest.mark.asyncio
async def test_concurrent_real_file_writes_serialize_without_busy(tmp_path):
    db_path = tmp_path / "concurrent.sqlite3"
    s1 = TrialStore(db_path)
    s2 = TrialStore(db_path)
    try:
        sess1 = TrialSessionState()
        sess2 = TrialSessionState()
        u1 = s1.start_session(sess1, {"force_new": True})["agent_uuid"]
        u2 = s2.start_session(sess2, {"force_new": True})["agent_uuid"]

        async def _worker(store, sess, prefix):
            out = []
            for i in range(10):
                out.append(await asyncio.to_thread(store.store_finding, sess, {"summary": f"{prefix}-{i}"}))
                out.append(await asyncio.to_thread(store.sync_state, sess, {"complexity": 0.4}))
            return out

        r1, r2 = await asyncio.gather(_worker(s1, sess1, "a"), _worker(s2, sess2, "b"))
        assert all(item["success"] is True for item in r1 + r2)
        seqs1 = [item["seq"] for item in r1 if "seq" in item]
        seqs2 = [item["seq"] for item in r2 if "seq" in item]
        assert seqs1 == list(range(1, 11))
        assert seqs2 == list(range(1, 11))
        assert u1 != u2
    finally:
        s1.close()
        s2.close()


def test_ode_inputs_dt_clamp_core_reset_and_prediction_pairing():
    store = TrialStore(":memory:", assessor="eisv")
    try:
        s1 = TrialSessionState()
        s2 = TrialSessionState()
        store.start_session(s1, {"force_new": True})
        store.start_session(s2, {"force_new": True})

        # Reject bool, NaN, out-of-range complexity/confidence.
        assert store.sync_state(s1, {"complexity": True})["success"] is False
        assert store.sync_state(s1, {"complexity": float("nan")})["success"] is False
        assert store.sync_state(s1, {"complexity": 1.2})["success"] is False
        assert store.sync_state(s1, {"complexity": 0.5, "confidence": -0.1})["success"] is False

        # confidence=0.0 is distinct from None and mints a prediction_id.
        c0 = store.sync_state(s1, {"complexity": 0.2, "confidence": 0.0})
        assert c0["prediction_id"]
        c1 = store.sync_state(s1, {"complexity": 0.8, "confidence": 0.9, "response_mode": "full"})
        assert c1["seq"] == 2
        assert "eisv" in c1 and c1["estimator"] == "ode_trial_advisory"

        # Simulate a 5-hour restart gap on checkpoint 2 -> dt gets clamped to 1.0 (DT_MAX).
        old_iso = (datetime.now(timezone.utc) - timedelta(hours=5)).isoformat()
        with store._lock:
            store._begin_immediate()
            store._conn.execute(
                "UPDATE trial_states SET created_at = ? WHERE checkpoint_id = ?",
                (old_iso, c1["checkpoint_id"]),
            )
            store._conn.execute("COMMIT")
        c2 = store.sync_state(s1, {"complexity": 0.5, "response_mode": "full"})
        assert c2["success"] is True and c2["seq"] == 3

        import governance_core as gc

        expected_state = gc.step_state(
            gc.State(**c1["eisv"]),
            gc.DEFAULT_THETA,
            [0.0, 0.0, 0.05],
            dt=1.0,
            params=gc.DEFAULT_PARAMS,
            complexity=0.5,
        )
        assert c2["eisv"]["E"] == pytest.approx(expected_state.E, abs=1e-6)
        assert c2["eisv"]["I"] == pytest.approx(expected_state.I, abs=1e-6)
        assert c2["eisv"]["S"] == pytest.approx(expected_state.S, abs=1e-6)
        assert c2["eisv"]["V"] == pytest.approx(expected_state.V, abs=1e-6)

        # Foreign agent cannot consume s1's prediction_id.
        foreign = store.record_result(s2, {"outcome_type": "test_passed", "prediction_id": c0["prediction_id"]})
        assert foreign["success"] is False

        # Pairing binds to originating checkpoint c0, NOT latest checkpoint c2.
        bound = store.record_result(s1, {"outcome_type": "test_failed", "prediction_id": c0["prediction_id"], "response_mode": "full"})
        assert bound["success"] is True
        assert bound["prediction_bound"] is True
        assert bound["paired_checkpoint_id"] == c0["checkpoint_id"]
        assert bound["is_bad"] is True

        # Single-use: second consume fails.
        replay = store.record_result(s1, {"outcome_type": "test_passed", "prediction_id": c0["prediction_id"]})
        assert replay["success"] is False

        # Expired prediction fails cleanly.
        exp_ts = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        with store._lock:
            store._begin_immediate()
            store._conn.execute(
                "UPDATE trial_predictions SET created_at = ? WHERE prediction_id = ?",
                (exp_ts, c1["prediction_id"]),
            )
            store._conn.execute("COMMIT")
        expired = store.record_result(s1, {"outcome_type": "task_completed", "prediction_id": c1["prediction_id"]})
        assert expired["success"] is False

        # Changing core_version reinitializes cleanly without crashing.
        with store._lock:
            store._begin_immediate()
            store._conn.execute("UPDATE trial_states SET core_version = '0.0.0-old' WHERE checkpoint_id = ?", (c2["checkpoint_id"],))
            store._conn.execute("COMMIT")
        c3 = store.sync_state(s1, {"complexity": 0.5})
        assert c3["success"] is True and c3["seq"] == 4
    finally:
        store.close()


def test_portable_bundle_roundtrip_idempotency_conflict_and_dangling_links(tmp_path):
    db1 = tmp_path / "src.sqlite3"
    bundle_dir = tmp_path / "bundle"
    db2 = tmp_path / "dst.sqlite3"
    substitute_db = tmp_path / "substitute.sqlite3"

    s1 = TrialStore(db1)
    sess = TrialSessionState()
    s1.start_session(sess, {"force_new": True})
    f1 = s1.store_finding(sess, {"summary": "Older bug", "discovery_type": "bug_found", "tags": ["net"]})
    f2 = s1.store_finding(
        sess,
        {
            "summary": "Fixed net bug",
            "details": "Patched timeout.",
            "discovery_type": "bug_fix",
            "supersedes": f1["discovery_id"],
            "tags": ["net"],
        },
    )
    s1.update_finding(sess, {"discovery_id": f2["discovery_id"], "status": "resolved", "closure_class": "fix_verified"})
    s1.close()

    assert cli_main(["export-bundle", str(bundle_dir), "--db", str(db1)]) == 0
    manifest, records = validate_bundle(bundle_dir)
    assert manifest["schema_version"] == 1
    assert len(records) == 2
    assert "client_session_id" not in json.dumps(records)
    assert restore_sqlite(bundle_dir, substitute_db)["store_records"] == 2
    assert len(search_sqlite(substitute_db, "Patched timeout")) == 1

    # Import into fresh DB preserves statuses and supersession link, and is idempotent on repeat.
    assert cli_main(["import-bundle", str(bundle_dir), "--db", str(db2)]) == 0
    assert cli_main(["import-bundle", str(bundle_dir), "--db", str(db2)]) == 0

    s2 = TrialStore(db2)
    try:
        opened_old = s2.search_shared_memory({"discovery_id": f1["discovery_id"]})["discovery"]
        assert opened_old["status"] == "superseded"
        assert opened_old["superseded_by"] == [f2["discovery_id"]]
        opened_new = s2.search_shared_memory({"discovery_id": f2["discovery_id"]})["discovery"]
        assert opened_new["status"] == "resolved"
        assert opened_new["closure_class"] == "fix_verified"
    finally:
        s2.close()

    # Conflicting summary on an existing ID aborts atomically.
    conflict_bundle = tmp_path / "conflict_bundle"
    create_bundle(
        [
            {
                "id": f2["discovery_id"],
                "agent_id": "other-agent",
                "type": "bug_fix",
                "summary": "Divergent summary",
            }
        ],
        conflict_bundle,
    )
    s2b = TrialStore(db2)
    with pytest.raises(ValueError, match="Conflicting content"):
        s2b.import_bundle(conflict_bundle)
    s2b.close()

    # Dangling superseded_by IDs are preserved and promoted without duplication when target arrives later.
    bundle_a = tmp_path / "bundle_a"
    create_bundle(
        [
            {
                "id": "ext-1",
                "agent_id": "ext-agent",
                "type": "note",
                "summary": "External old claim",
                "status": "superseded",
                "superseded_by": ["ext-missing-successor"],
            }
        ],
        bundle_a,
    )
    bundle_b = tmp_path / "bundle_b"
    create_bundle(
        [
            {
                "id": "ext-1",
                "agent_id": "ext-agent",
                "type": "note",
                "summary": "External old claim",
                "status": "superseded",
                "superseded_by": ["ext-missing-successor"],
            },
            {
                "id": "ext-missing-successor",
                "agent_id": "ext-agent",
                "type": "note",
                "summary": "Successor arrived later",
            },
        ],
        bundle_b,
    )
    db3 = tmp_path / "dangling.sqlite3"
    s3 = TrialStore(db3)
    s3.import_bundle(bundle_a)
    assert s3.search_shared_memory({"discovery_id": "ext-1"})["discovery"]["superseded_by"] == ["ext-missing-successor"]
    re_export = tmp_path / "re_export"
    s3.export_bundle(re_export)
    _, re_records = validate_bundle(re_export)
    assert re_records[0]["superseded_by"] == ["ext-missing-successor"]

    # Importing bundle_b promotes the edge cleanly without ["Y", "Y"] duplication and stays idempotent on repeat.
    res_b1 = s3.import_bundle(bundle_b)
    assert res_b1 == {"imported": 1, "skipped_identical": 1, "bundle_records": 2}
    assert s3.search_shared_memory({"discovery_id": "ext-1"})["discovery"]["superseded_by"] == ["ext-missing-successor"]
    res_b2 = s3.import_bundle(bundle_b)
    assert res_b2 == {"imported": 0, "skipped_identical": 2, "bundle_records": 2}
    s3.close()

    # Mixed resolved + unresolved superseded_by lists in non-sorted bundle order remain idempotent.
    bundle_mixed = tmp_path / "bundle_mixed"
    create_bundle(
        [
            {
                "id": "ext-mix",
                "agent_id": "ext-agent",
                "type": "note",
                "summary": "Mixed replacements",
                "status": "superseded",
                "superseded_by": ["ext-missing-b", "ext-present-a"],
            },
            {
                "id": "ext-present-a",
                "agent_id": "ext-agent",
                "type": "note",
                "summary": "Present replacement",
            },
        ],
        bundle_mixed,
    )
    db4 = tmp_path / "mixed_order.sqlite3"
    s4 = TrialStore(db4)
    assert s4.import_bundle(bundle_mixed) == {"imported": 2, "skipped_identical": 0, "bundle_records": 2}
    assert s4.import_bundle(bundle_mixed) == {"imported": 0, "skipped_identical": 2, "bundle_records": 2}
    assert s4.search_shared_memory({"discovery_id": "ext-mix"})["discovery"]["superseded_by"] == [
        "ext-present-a",
        "ext-missing-b",
    ]
    s4.close()


@pytest.mark.asyncio
async def test_build_trial_server_error_handling():
    import anyio
    from mcp.shared.message import SessionMessage

    store = TrialStore(":memory:")
    try:
        srv, _ = build_trial_server(store)
        c2s_send, c2s_recv = anyio.create_memory_object_stream[SessionMessage | Exception](16)
        s2c_send, s2c_recv = anyio.create_memory_object_stream[SessionMessage](16)

        async def _run_server():
            await srv.run(c2s_recv, s2c_send, srv.create_initialization_options())

        async with anyio.create_task_group() as tg:
            tg.start_soon(_run_server)
            async with ClientSession(s2c_recv, c2s_send) as client:
                await client.initialize()
                bad_tool = json.loads((await client.call_tool("nonexistent_trial_tool", {})).content[0].text)
                assert bad_tool["success"] is False
                assert "Unknown trial tool" in bad_tool["error"]

                resources = (await client.list_resources()).resources
                assert any(str(r.uri) == "unitares://trial" for r in resources)
                doc = await client.read_resource("unitares://trial")
                assert "UNITARES Trial Mode" in doc.contents[0].text
                with pytest.raises(Exception):
                    await client.read_resource("unitares://unknown")
            await c2s_send.aclose()
            await s2c_recv.aclose()
    finally:
        store.close()


def test_bundle_preserves_extra_metadata_and_detects_metadata_conflicts(tmp_path):
    records = [
        {
            "id": "meta-1",
            "agent_id": "agent-a",
            "type": "pattern",
            "summary": "Shared memory pattern",
            "details": "Evidence body.",
            "tags": ["kg"],
            "status": "resolved",
            "related_to": ["meta-2"],
            "provenance_chain": [{"agent_id": "agent-a"}],
            "timestamp": "2026-08-27T01:02:03+00:00",
            "created_at": "2026-08-27T01:02:00+00:00",
            "updated_at": "2026-08-27T01:02:00+00:00",
        },
        {
            "id": "meta-2",
            "agent_id": "agent-b",
            "type": "insight",
            "summary": "Follow-up extension",
            "details": "Extension body.",
            "tags": ["kg"],
            "status": "open",
            "response_to": {"discovery_id": "meta-1", "response_type": "extend"},
            "provenance": {"source": "review"},
        },
    ]
    src_bundle = tmp_path / "src_bundle"
    create_bundle(records, src_bundle)

    db = tmp_path / "meta.sqlite3"
    store = TrialStore(db)
    try:
        assert store.import_bundle(src_bundle) == {"imported": 2, "skipped_identical": 0, "bundle_records": 2}
        assert store.import_bundle(src_bundle) == {"imported": 0, "skipped_identical": 2, "bundle_records": 2}

        opened_1 = store.search_shared_memory({"discovery_id": "meta-1"})["discovery"]
        assert opened_1["related_to"] == ["meta-2"]
        assert opened_1["provenance_chain"] == [{"agent_id": "agent-a"}]

        opened_2 = store.search_shared_memory({"discovery_id": "meta-2"})["discovery"]
        assert opened_2["response_to"] == {"discovery_id": "meta-1", "response_type": "extend"}
        assert opened_2["provenance"] == {"source": "review"}

        out_bundle = tmp_path / "out_bundle"
        store.export_bundle(out_bundle)
        _, exported = validate_bundle(out_bundle)
        by_id = {rec["id"]: rec for rec in exported}
        assert by_id["meta-1"]["related_to"] == ["meta-2"]
        assert by_id["meta-1"]["provenance_chain"] == [{"agent_id": "agent-a"}]
        assert by_id["meta-1"]["timestamp"] == "2026-08-27T01:02:03+00:00"
        assert by_id["meta-2"]["response_to"] == {"discovery_id": "meta-1", "response_type": "extend"}
        assert by_id["meta-2"]["provenance"] == {"source": "review"}

        mutated_bundle = tmp_path / "mutated_bundle"
        mutated = [dict(records[1], provenance={"source": "mutated"})]
        create_bundle(mutated, mutated_bundle)
        with pytest.raises(ValueError, match="Conflicting content"):
            store.import_bundle(mutated_bundle)
    finally:
        store.close()


def test_concurrent_first_writes_bind_single_implicit_identity(tmp_path):
    store = TrialStore(tmp_path / "concurrent.sqlite3")
    try:
        session = TrialSessionState()
        barrier = threading.Barrier(8)

        def _worker(idx: int) -> dict:
            barrier.wait(timeout=5)
            if idx % 2 == 0:
                return store.store_finding(session, {"summary": f"Concurrent finding {idx}"})
            return store.sync_state(
                session,
                {"complexity": 0.4, "confidence": 0.8, "response_text": f"Check-in {idx}"},
            )

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(_worker, range(8)))

        assert all(r["success"] is True for r in results)
        uuids = {r["agent_uuid"] for r in results}
        assert len(uuids) == 1
        assert sum(1 for r in results if r.get("implicit_session")) == 1
        ident_count = store._conn.execute("SELECT COUNT(*) FROM trial_identities").fetchone()[0]
        assert ident_count == 1

        # Every prediction minted during concurrent first writes must be usable without explicit csid.
        for r in results:
            if "prediction_id" in r:
                out = store.record_result(
                    session,
                    {"outcome_type": "test_passed", "prediction_id": r["prediction_id"]},
                )
                assert out["success"] is True
    finally:
        store.close()


def test_sync_state_persists_context_and_v1_schema_migrates_to_current(tmp_path):
    db_path = tmp_path / "v1_upgrade.sqlite3"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE trial_identities (
            agent_uuid TEXT PRIMARY KEY,
            parent_agent_id TEXT,
            spawn_reason TEXT,
            client_hint TEXT,
            implicit INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        );
        CREATE TABLE trial_sessions (
            client_session_id TEXT PRIMARY KEY,
            agent_uuid TEXT NOT NULL REFERENCES trial_identities(agent_uuid),
            implicit INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            last_active TEXT NOT NULL
        );
        CREATE TABLE trial_discoveries (
            id TEXT PRIMARY KEY,
            agent_uuid TEXT NOT NULL,
            type TEXT NOT NULL,
            summary TEXT NOT NULL,
            details TEXT NOT NULL DEFAULT '',
            tags_json TEXT NOT NULL DEFAULT '[]',
            tags_text TEXT NOT NULL DEFAULT '',
            severity TEXT NOT NULL DEFAULT 'low',
            status TEXT NOT NULL DEFAULT 'open',
            closure_class TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            resolved_at TEXT,
            unresolved_supersedes_json TEXT NOT NULL DEFAULT '[]'
        );
        CREATE TABLE trial_states (
            checkpoint_id TEXT PRIMARY KEY,
            agent_uuid TEXT NOT NULL REFERENCES trial_identities(agent_uuid),
            seq INTEGER NOT NULL,
            E REAL NOT NULL,
            I REAL NOT NULL,
            S REAL NOT NULL,
            V REAL NOT NULL,
            coherence REAL NOT NULL,
            phi REAL NOT NULL,
            risk_score REAL NOT NULL,
            advisory_verdict TEXT NOT NULL,
            complexity REAL NOT NULL,
            core_version TEXT NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE (agent_uuid, seq)
        );
        PRAGMA user_version = 1;
        """
    )
    conn.commit()
    conn.close()

    store = TrialStore(db_path)
    try:
        assert SCHEMA_VERSION == 3
        assert store._conn.execute("PRAGMA user_version").fetchone()[0] == 3
        session = TrialSessionState()
        bad_rt = store.sync_state(session, {"response_text": 123})
        assert bad_rt["success"] is False
        bad_tt = store.sync_state(session, {"task_type": ["bad"]})
        assert bad_tt["success"] is False

        res = store.sync_state(
            session,
            {
                "response_text": "Milestone judgment persisted",
                "task_type": "debugging",
                "complexity": 0.6,
                "response_mode": "full",
            },
        )
        assert res["success"] is True
        assert res["task_type"] == "debugging"

        row = store._conn.execute(
            "SELECT task_type, response_text FROM trial_states WHERE checkpoint_id = ?",
            (res["checkpoint_id"],),
        ).fetchone()
        assert row["task_type"] == "debugging"
        assert row["response_text"] == "Milestone judgment persisted"
    finally:
        store.close()


def test_unicode_search_update_response_mode_and_bundle_closure_guard(tmp_path, capsys):
    store = TrialStore(tmp_path / "unicode.sqlite3")
    try:
        sess = TrialSessionState()
        for title in ("Café retry backoff", "Straße timeout", "Ошибка сети", "Σφάλμα σύνδεσης", "テスト成功"):
            assert store.store_finding(sess, {"summary": title})["success"] is True

        for fts_mode in (True, False):
            store.fts5_enabled = fts_mode
            for q in ("café", "cafe", "straße", "strasse", "ошибка", "σφάλμα", "テスト"):
                res = store.search_shared_memory({"query": q})
                assert res["success"] is True and res["count"] == 1, f"failed for {q!r} (fts={fts_mode})"

        # Competing accented, timeout, and Strasse rows must give identical FTS5 vs non-FTS5 results.
        assert store.store_finding(sess, {"summary": "cafe closed"})["success"] is True
        assert store.store_finding(sess, {"summary": "network timeout"})["success"] is True
        assert store.store_finding(sess, {"summary": "Strasse closed"})["success"] is True
        for fts_mode in (True, False):
            store.fts5_enabled = fts_mode
            for q in ("café", "cafe"):
                accent_both = store.search_shared_memory({"query": q})
                assert {r["summary"] for r in accent_both["results"]} == {"Café retry backoff", "cafe closed"}
            multi = store.search_shared_memory({"query": "straße timeout"})
            assert [r["summary"] for r in multi["results"]] == ["Straße timeout"]
            both = store.search_shared_memory({"query": "straße"})
            assert {r["summary"] for r in both["results"]} == {"Straße timeout", "Strasse closed"}
            both_ss = store.search_shared_memory({"query": "strasse"})
            assert {r["summary"] for r in both_ss["results"]} == {"Straße timeout", "Strasse closed"}

        # Common English 'ss' words still use FTS5 whole-token matching when DB has no sharp s.
        clean_store = TrialStore(tmp_path / "english_ss.sqlite3")
        try:
            assert clean_store.store_finding(sess, {"summary": "password check"})["success"] is True
            assert clean_store.store_finding(sess, {"summary": "pass gate"})["success"] is True
            res_pass = clean_store.search_shared_memory({"query": "pass"})
            assert [r["summary"] for r in res_pass["results"]] == ["pass gate"]
        finally:
            clean_store.close()

        with pytest.raises(SystemExit) as exc_info:
            cli_main(["--help"])
        assert exc_info.value.code == 0
        help_out = capsys.readouterr().out
        assert "export-bundle" in help_out and "import-bundle" in help_out

        # Pure-stdlib .env fallback sets UNITARES_TRIAL_MODE when enabled, and honors PYTHON_DOTENV_DISABLED=1.
        from src.mcp_server_std import _load_env_file_fallback

        dotenv_file = tmp_path / ".env"
        dotenv_file.write_text("UNITARES_TRIAL_MODE='1' # inline comment\n", encoding="utf-8")
        old_val = os.environ.pop("UNITARES_TRIAL_MODE", None)
        old_disabled = os.environ.pop("PYTHON_DOTENV_DISABLED", None)
        try:
            _load_env_file_fallback(dotenv_file)
            assert os.environ.get("UNITARES_TRIAL_MODE") == "1"
            os.environ.pop("UNITARES_TRIAL_MODE", None)
            os.environ["PYTHON_DOTENV_DISABLED"] = "1"
            _load_env_file_fallback(dotenv_file)
            assert os.environ.get("UNITARES_TRIAL_MODE") is None
        finally:
            os.environ.pop("UNITARES_TRIAL_MODE", None)
            if old_val is not None:
                os.environ["UNITARES_TRIAL_MODE"] = old_val
            os.environ.pop("PYTHON_DOTENV_DISABLED", None)
            if old_disabled is not None:
                os.environ["PYTHON_DOTENV_DISABLED"] = old_disabled

        f = store.store_finding(sess, {"summary": "Response mode test"})
        upd = store.update_finding(
            sess,
            {
                "discovery_id": f["discovery_id"],
                "status": "resolved",
                "closure_class": "fix_verified",
                "resolution_notes": "Checked.",
                "response_mode": "full",
            },
        )
        assert upd["success"] is True
        assert "updated_at" in upd
        assert upd["resolved_at"]
        assert upd["note_appended"] is True

        # update_finding schema also accepts response_mode.
        tool_props = {t.name: t for t in trial_tool_definitions()}["update_finding"].input_schema["properties"]
        assert "response_mode" in tool_props

        bad_bundle = tmp_path / "bad_closure_bundle"
        create_bundle(
            [
                {
                    "id": "open-with-cc",
                    "agent_id": "ext",
                    "type": "note",
                    "summary": "Open item with invalid closure_class",
                    "status": "open",
                    "closure_class": "fix_verified",
                }
            ],
            bad_bundle,
        )
        with pytest.raises(ValueError, match="closure_class"):
            store.import_bundle(bad_bundle)

        # Supersession cycles (self or multi-node) are rejected atomically during bundle import.
        self_cycle_bundle = tmp_path / "self_cycle_bundle"
        create_bundle(
            [
                {
                    "id": "self",
                    "agent_id": "ext",
                    "type": "note",
                    "summary": "Self cycle",
                    "status": "superseded",
                    "superseded_by": ["self"],
                }
            ],
            self_cycle_bundle,
        )
        with pytest.raises(ValueError, match="Supersession cycle"):
            store.import_bundle(self_cycle_bundle)
        assert store.search_shared_memory({"discovery_id": "self"})["success"] is False

        two_cycle_bundle = tmp_path / "two_cycle_bundle"
        create_bundle(
            [
                {
                    "id": "cyc-a",
                    "agent_id": "ext",
                    "type": "note",
                    "summary": "Cycle node A",
                    "status": "superseded",
                    "superseded_by": ["cyc-b"],
                },
                {
                    "id": "cyc-b",
                    "agent_id": "ext",
                    "type": "note",
                    "summary": "Cycle node B",
                    "status": "superseded",
                    "superseded_by": ["cyc-a"],
                },
            ],
            two_cycle_bundle,
        )
        with pytest.raises(ValueError, match="Supersession cycle"):
            store.import_bundle(two_cycle_bundle)
        assert store.search_shared_memory({"discovery_id": "cyc-a"})["success"] is False

        # Reopening a non-FTS database rebuilds FTS5 so pre-existing findings stay searchable.
        no_fts_db = tmp_path / "no_fts_reopen.sqlite3"
        raw_conn = sqlite3.connect(no_fts_db)
        raw_conn.executescript(
            """
            CREATE TABLE trial_discoveries (
                id TEXT PRIMARY KEY,
                agent_uuid TEXT NOT NULL,
                type TEXT NOT NULL,
                summary TEXT NOT NULL,
                details TEXT NOT NULL DEFAULT '',
                tags_json TEXT NOT NULL DEFAULT '[]',
                tags_text TEXT NOT NULL DEFAULT '',
                severity TEXT NOT NULL DEFAULT 'low',
                status TEXT NOT NULL DEFAULT 'open',
                closure_class TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                resolved_at TEXT,
                unresolved_supersedes_json TEXT NOT NULL DEFAULT '[]',
                extra_json TEXT NOT NULL DEFAULT '{}'
            );
            INSERT INTO trial_discoveries (id, agent_uuid, type, summary, details, tags_json, tags_text, created_at, updated_at)
            VALUES ('old-1', 'ext', 'note', 'Old timeout entry', '', '[]', '', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00');
            PRAGMA user_version = 2;
            """
        )
        raw_conn.commit()
        raw_conn.close()
        reopened = TrialStore(no_fts_db)
        try:
            assert reopened.store_finding(TrialSessionState(), {"summary": "New timeout entry"})["success"] is True
            hits = reopened.search_shared_memory({"query": "timeout"})
            assert {r["discovery_id"] for r in hits["results"]} >= {"old-1"}
            assert hits["count"] == 2
        finally:
            reopened.close()
    finally:
        store.close()


_ESTIMATE_KEYS = {
    "posture", "action", "advisory_verdict", "risk_score", "eisv", "ode_control_feedback", "estimator",
}


def _state_row(store, checkpoint_id):
    return store._conn.execute(
        "SELECT * FROM trial_states WHERE checkpoint_id = ?", (checkpoint_id,)
    ).fetchone()


def test_default_check_in_is_a_record_with_no_estimate(monkeypatch):
    store = TrialStore(":memory:")
    try:
        import src.trial_mcp as trial

        def _fail(*args, **kwargs):
            raise AssertionError("the default trial must not run the estimator")

        monkeypatch.setattr(trial.gc, "step_state", _fail)
        session = TrialSessionState()
        res = store.sync_state(
            session, {"response_text": "Parser fixed", "confidence": 0.8, "response_mode": "full"}
        )
        assert res["success"] is True and res["assessor"] == "none" and res["seq"] == 1
        assert not _ESTIMATE_KEYS & res.keys()

        row = _state_row(store, res["checkpoint_id"])
        assert row["response_text"] == "Parser fixed"
        for column in ("E", "I", "S", "V", "coherence", "phi", "risk_score", "advisory_verdict", "core_version"):
            assert row[column] is None, column

        # The record still pairs a forecast with what happened.
        outcome = store.record_result(
            session, {"outcome_type": "test_passed", "prediction_id": res["prediction_id"]}
        )
        assert outcome["prediction_bound"] is True
        assert outcome["paired_checkpoint_id"] == res["checkpoint_id"]
    finally:
        store.close()


def test_eisv_opt_in_passes_over_unassessed_check_ins(tmp_path, monkeypatch):
    db_path = tmp_path / "mixed.sqlite3"
    session = TrialSessionState()

    monkeypatch.setenv("UNITARES_CHECKIN_ASSESSOR", " EISV ")
    store = TrialStore(db_path)
    first = store.sync_state(session, {"complexity": 0.8, "response_mode": "full"})
    store.close()
    assert "assessor" not in first
    assert _ESTIMATE_KEYS <= first.keys()

    monkeypatch.setenv("UNITARES_CHECKIN_ASSESSOR", "none")
    store = TrialStore(db_path)
    second = store.sync_state(session, {"complexity": 0.8})
    store.close()
    assert second["assessor"] == "none" and second["seq"] == 2

    monkeypatch.setenv("UNITARES_CHECKIN_ASSESSOR", "eisv")
    store = TrialStore(db_path)
    try:
        old_iso = (datetime.now(timezone.utc) - timedelta(hours=5)).isoformat()
        store._conn.execute(
            "UPDATE trial_states SET created_at = ? WHERE checkpoint_id = ?", (old_iso, first["checkpoint_id"])
        )
        third = store.sync_state(session, {"complexity": 0.5, "response_mode": "full"})
        assert third["seq"] == 3

        import governance_core as gc

        expected = gc.step_state(
            gc.State(**first["eisv"]), gc.DEFAULT_THETA, [0.0, 0.0, 0.05],
            dt=1.0, params=gc.DEFAULT_PARAMS, complexity=0.5,
        )
        assert third["eisv"]["E"] == pytest.approx(expected.E, abs=1e-6)
        assert third["eisv"]["V"] == pytest.approx(expected.V, abs=1e-6)
    finally:
        store.close()


def test_v2_database_upgrades_in_place_and_keeps_scored_rows_and_links(tmp_path):
    db_path = tmp_path / "v2.sqlite3"
    session = TrialSessionState()
    store = TrialStore(db_path, assessor="eisv")
    scored = store.sync_state(session, {"complexity": 0.4, "confidence": 0.7, "response_text": "before"})
    outcome = store.record_result(
        session, {"outcome_type": "test_passed", "prediction_id": scored["prediction_id"]}
    )
    before = dict(_state_row(store, scored["checkpoint_id"]))
    store.close()

    # Put the table back the way v2 declared it.
    conn = sqlite3.connect(db_path)
    ddl = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'trial_states'").fetchone()[0]
    v2 = ddl.replace('"trial_states"', "trial_states")
    for column in ("E REAL", "I REAL", "S REAL", "V REAL", "coherence REAL", "phi REAL",
                   "risk_score REAL", "advisory_verdict TEXT", "core_version TEXT"):
        assert f" {column}," in v2
        v2 = v2.replace(f" {column},", f" {column} NOT NULL,")
    conn.executescript(
        "PRAGMA foreign_keys=OFF; CREATE TABLE keep AS SELECT * FROM trial_states; DROP TABLE trial_states;"
        + v2 + "; INSERT INTO trial_states SELECT * FROM keep; DROP TABLE keep; PRAGMA user_version = 2;"
    )
    conn.commit()
    conn.close()

    for _ in range(2):  # The second open finds nothing left to upgrade.
        store = TrialStore(db_path, assessor="none")
        try:
            assert store._conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
            assert store._conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
            assert store._conn.execute("PRAGMA foreign_key_check").fetchall() == []
            assert dict(_state_row(store, scored["checkpoint_id"])) == before
            paired = store._conn.execute(
                "SELECT paired_checkpoint_id FROM trial_outcomes WHERE outcome_id = ?", (outcome["outcome_id"],)
            ).fetchone()[0]
            assert paired == scored["checkpoint_id"]
            assert store.sync_state(session, {})["assessor"] == "none"
            with pytest.raises(sqlite3.IntegrityError):
                store._conn.execute(
                    "INSERT INTO trial_predictions VALUES ('p', 'no-such-checkpoint', ?, 0.5, 'now', NULL)",
                    (scored["agent_uuid"],),
                )
        finally:
            store.close()


def test_unknown_assessor_value_refuses_to_start(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("UNITARES_CHECKIN_ASSESSOR", "off")
    db_path = tmp_path / "never.sqlite3"
    assert cli_main(["serve", "--db", str(db_path)]) == 2
    assert "must be 'eisv' or 'none'" in capsys.readouterr().err
    for value in ("off", "EISV"):
        with pytest.raises(ValueError, match="must be 'eisv' or 'none'"):
            TrialStore(db_path, assessor=value)
    assert not db_path.exists()


@pytest.mark.parametrize(("argv", "trial_file", "platform", "whole"), [
    ([], "", "darwin", True), ([], "", "linux", True),
    ([], "/x/mine.sqlite3", "linux", False), ([], "", "win32", False), (["--db", "/x/mine.sqlite3"], "", "linux", False),
])
def test_the_bare_command_now_starts_the_whole_server(monkeypatch, argv, trial_file, platform, whole):
    ran = []

    async def trial(db):
        ran.append("trial")

    monkeypatch.setattr("src.local_install.cli_main", lambda argv: ran.append("whole") or 0)
    monkeypatch.setattr("src.trial_mcp.serve_stdio", trial)
    monkeypatch.setattr("src.trial_mcp.sys.platform", platform)
    monkeypatch.setenv("UNITARES_TRIAL_DB", trial_file)
    assert cli_main(argv) == 0
    assert ran == ["whole" if whole else "trial"]
