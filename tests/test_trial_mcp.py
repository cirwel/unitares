"""Tests for zero-dependency single-process SQLite trial MCP mode (src/trial_mcp.py)."""

import asyncio
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import stat
import subprocess
import sys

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
    trial_tool_definitions,
)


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
    assert "posture='observe'" in TRIAL_INSTRUCTIONS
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
assert st["posture"] == "observe" and st["prediction_id"]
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
            assert chk["posture"] == "observe" and chk["action"] == "proceed"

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
    store = TrialStore(":memory:")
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
