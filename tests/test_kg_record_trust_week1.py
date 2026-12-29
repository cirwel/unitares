"""Week-1 record trustworthiness tests: stale corrections, conflicting/chained
replacements, explicit incompleteness, post-verification claim mutation,
trial_mcp parity, and pre-merge tested revision corroboration.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from agents.github_observer import events as gh_events
from agents.github_observer import observer as gh_observer
from agents.github_observer import outcomes as gh_outcomes
from src.knowledge_graph import (
    DiscoveryNode,
    compute_claim_content_sha256,
    is_verification_stale,
    primary_claim_details,
)
from src.mcp_handlers.introspection import export as export_mod
from src.mcp_handlers.knowledge import handlers as kg_handlers
from src.mcp_handlers.knowledge import synthesis as kg_synthesis
from src.mcp_handlers.knowledge.search_helpers import (
    _annotate_corrections,
    _annotate_supersession,
)
from src.mcp_handlers.middleware.envelope_step import (
    _append_more_results,
    _memory_suggestions,
)
from src.outcome_corroboration import assess_outcome_corroboration
from src.storage.knowledge_graph_postgres import KnowledgeGraphPostgres
from src.trial_mcp import TrialSessionState, TrialStore
from tests.helpers import parse_result
from tests.test_kg_sql_supersedes import _FakeSQLDB


@pytest.mark.asyncio
async def test_supersession_resolves_transitive_chains_diamonds_conflicts_and_dead_ends():
    db = _FakeSQLDB(
        {
            "a-chain": {"agent_id": "a1", "status": "superseded", "created_at": "2026-12-01"},
            "b-mid": {"agent_id": "a1", "status": "superseded", "created_at": "2026-12-02"},
            "c-live": {"agent_id": "a1", "status": "open", "created_at": "2026-12-03"},
            "a-diamond": {"agent_id": "a1", "status": "superseded", "created_at": "2026-12-01"},
            "d-left": {"agent_id": "a1", "status": "superseded", "created_at": "2026-12-02"},
            "d-right": {"agent_id": "a1", "status": "superseded", "created_at": "2026-12-02"},
            "d-join": {"agent_id": "a1", "status": "open", "created_at": "2026-12-04"},
            "a-fork": {"agent_id": "a1", "status": "superseded", "created_at": "2026-12-01"},
            "f-older": {"agent_id": "a1", "status": "open", "created_at": "2026-12-02"},
            "f-newer": {"agent_id": "a2", "status": "open", "created_at": "2026-12-05"},
            "f-obsolete": {
                "agent_id": "a3",
                "status": "closed",
                "closure_class": "obsolete",
                "created_at": "2026-12-06",
            },
            "a-dead": {"agent_id": "a1", "status": "superseded", "created_at": "2026-12-01"},
            "dead-leaf": {"agent_id": "a2", "status": "wont_fix", "created_at": "2026-12-02"},
            "a-contested": {"agent_id": "a1", "status": "superseded", "created_at": "2026-12-01"},
            "disp-leaf": {"agent_id": "a2", "status": "disputed", "created_at": "2026-12-02"},
        }
    )
    pg = KnowledgeGraphPostgres()
    pg._get_db = AsyncMock(return_value=db)

    await pg.supersede_discovery("b-mid", "a-chain")
    await pg.supersede_discovery("c-live", "b-mid")

    await pg.supersede_discovery("d-left", "a-diamond")
    await pg.supersede_discovery("d-right", "a-diamond")
    await pg.supersede_discovery("d-join", "d-left")
    await pg.supersede_discovery("d-join", "d-right")

    await pg.supersede_discovery("f-older", "a-fork")
    await pg.supersede_discovery("f-newer", "a-fork")
    await pg.supersede_discovery("f-obsolete", "a-fork")

    await pg.supersede_discovery("dead-leaf", "a-dead")
    await pg.supersede_discovery("disp-leaf", "a-contested")

    rows = [
        {"id": "a-chain", "status": "superseded"},
        {"id": "a-diamond", "status": "superseded"},
        {"id": "a-fork", "status": "superseded"},
        {"id": "a-dead", "status": "superseded"},
        {"id": "a-contested", "status": "superseded"},
    ]
    incomplete = await _annotate_supersession(rows, pg)
    assert incomplete is False

    by_id = {r["id"]: r for r in rows}
    # Transitive chain skips superseded intermediate b-mid and preserves direct_replacements
    assert by_id["a-chain"]["superseded_by"] == ["c-live"]
    assert by_id["a-chain"]["replacement_state"] == "single"
    assert by_id["a-chain"]["direct_replacements"] == ["b-mid"]

    # Converging diamond deduplicates to single leaf d-join (not false conflict)
    assert by_id["a-diamond"]["superseded_by"] == ["d-join"]
    assert by_id["a-diamond"]["replacement_state"] == "single"

    # Competing open replacements exclude obsolete f-obsolete, order newest-first, and mark multiple
    assert by_id["a-fork"]["superseded_by"] == ["f-newer", "f-older"]
    assert by_id["a-fork"]["replacement_state"] == "multiple"
    assert by_id["a-fork"]["active_replacements"] == ["f-newer", "f-older"]
    assert "multiple active replacements" in by_id["a-fork"]["superseded_warning"]

    # Dead-end chain never reverts a-dead to looking current
    assert "superseded_by" not in by_id["a-dead"]
    assert by_id["a-dead"]["replacement_state"] == "no_active_successor"

    # Disputed replacement is surfaced as contested rather than hidden or endorsed
    assert "superseded_by" not in by_id["a-contested"]
    assert by_id["a-contested"]["replacement_state"] == "contested"
    assert by_id["a-contested"]["contested_replacements"] == ["disp-leaf"]


@pytest.mark.asyncio
async def test_corrections_exclude_invalid_closures_follow_supersession_and_track_parent_claim_hash():
    orig_summary = "Original claim summary"
    orig_details = "Original primary claim details"
    orig_sha = compute_claim_content_sha256(orig_summary, orig_details)

    db = _FakeSQLDB(
        {
            "parent-unchanged": {
                "agent_id": "a1",
                "status": "open",
                "summary": orig_summary,
                "details": orig_details + "\n\nResolution notes (2026-12-10T00:00:00+00:00):\nnote",
            },
            "parent-edited": {
                "agent_id": "a1",
                "status": "open",
                "summary": "Edited summary after correction",
                "details": orig_details,
            },
            # Invalidated corrections (obsolete / duplicate / not_reproducible)
            "c-obsolete": {
                "agent_id": "a2",
                "status": "closed",
                "closure_class": "obsolete",
                "response_to_id": "parent-unchanged",
                "response_type": "correction",
                "created_at": "2026-12-12",
            },
            "c-not-repro": {
                "agent_id": "a2",
                "status": "resolved",
                "closure_class": "not_reproducible",
                "response_to_id": "parent-unchanged",
                "response_type": "correction",
                "created_at": "2026-12-11",
            },
            # Correction C1 superseded by C1_v2 (where C1_v2 did not repeat response_to_id=parent)
            "c1-old": {
                "agent_id": "a2",
                "status": "superseded",
                "response_to_id": "parent-unchanged",
                "response_type": "correction",
                "created_at": "2026-12-05",
                "provenance": {"target_claim_sha256": orig_sha},
            },
            "c1-v2": {
                "agent_id": "a2",
                "status": "open",
                "created_at": "2026-12-09",
            },
            # Nested correction C_nested -> C_direct must NOT collapse C_direct into C_nested on parent
            "c-direct": {
                "agent_id": "a3",
                "status": "open",
                "response_to_id": "parent-unchanged",
                "response_type": "correction",
                "created_at": "2026-12-08",
                "provenance": {"target_claim_sha256": orig_sha},
            },
            "c-retraction-of-direct": {
                "agent_id": "a4",
                "status": "open",
                "response_to_id": "c-direct",
                "response_type": "correction",
                "created_at": "2026-12-13",
            },
            # Disputed correction surfaced separately
            "c-disputed": {
                "agent_id": "a5",
                "status": "disputed",
                "response_to_id": "parent-unchanged",
                "response_type": "correction",
                "created_at": "2026-12-07",
            },
            # Correction against parent-edited whose primary claim changed later
            "c-on-edited": {
                "agent_id": "a2",
                "status": "open",
                "response_to_id": "parent-edited",
                "response_type": "correction",
                "created_at": "2026-12-04",
                "provenance": {"target_claim_sha256": orig_sha},
            },
        }
    )
    pg = KnowledgeGraphPostgres()
    pg._get_db = AsyncMock(return_value=db)
    await pg.supersede_discovery("c1-v2", "c1-old")

    rows = [
        {"id": "parent-unchanged", "status": "open"},
        {"id": "parent-edited", "status": "open"},
    ]
    incomplete = await _annotate_corrections(rows, pg)
    assert incomplete is False

    by_id = {r["id"]: r for r in rows}
    # Appending resolution notes does NOT alter primary claim hash; c-obsolete & c-not-repro excluded;
    # c1-old resolved through supersedes edge to c1-v2 (2026-12-09), which sorts ahead of c-direct (2026-12-08);
    # c-retraction-of-direct NOT collapsed onto parent.
    assert by_id["parent-unchanged"]["corrected_by"] == ["c1-v2", "c-direct"]
    assert by_id["parent-unchanged"]["active_corrections"] == ["c1-v2", "c-direct"]
    assert by_id["parent-unchanged"]["contested_corrections"] == ["c-disputed"]
    assert "correction_target_state" not in by_id["parent-unchanged"]

    # Mutating parent summary triggers modified_since_correction
    assert by_id["parent-edited"]["corrected_by"] == ["c-on-edited"]
    assert by_id["parent-edited"]["correction_target_state"] == "modified_since_correction"


@pytest.mark.asyncio
async def test_db_failure_surfaces_annotations_incomplete_instead_of_clean_empty_state():
    pg = KnowledgeGraphPostgres()
    pg._get_db = AsyncMock(side_effect=RuntimeError("postgres unreachable"))

    # Direct backend get_corrected_by / get_superseded_by stay fail-soft {} for legacy direct callers
    assert await pg.get_corrected_by(["d-1"]) == {}
    assert await pg.get_superseded_by(["d-2"]) == {}

    # Search/details annotation resolvers surface explicit annotations_incomplete
    rows = [
        {"id": "d-open", "status": "open"},
        {"id": "d-sup", "status": "superseded"},
    ]
    sup_inc = await _annotate_supersession(rows, pg)
    corr_inc = await _annotate_corrections(rows, pg)
    assert sup_inc is True
    assert corr_inc is True
    assert rows[0]["annotations_incomplete"] is True
    assert rows[1]["annotations_incomplete"] is True
    assert rows[1]["replacement_state"] == "incomplete"


def test_lean_digest_keeps_scalar_types_while_lifting_conflict_and_more_results_fields():
    payload = {
        "discoveries": [
            {
                "id": "d-1",
                "summary": "s1",
                "status": "superseded",
                "superseded_by": ["rep-2", "rep-1"],
                "replacement_state": "multiple",
                "active_replacements": ["rep-2", "rep-1"],
                "closure_standard": "undeclared",
            },
            {
                "id": "d-2",
                "summary": "s2",
                "status": "open",
                "corrected_by": ["corr-2", "corr-1"],
                "active_corrections": ["corr-2", "corr-1"],
                "correction_target_state": "modified_since_correction",
            },
            {
                "id": "d-3",
                "summary": "s3",
                "status": "resolved",
                "closure_class": "fix_verified",
                "verification_stale": True,
                "verification_state": "claim_modified_after_verification",
            },
            {
                "id": "d-4",
                "summary": "s4",
                "status": "superseded",
                "superseded_by": ["rep-4b", "rep-4a"],
                "replacement_state": "multiple",
                "active_replacements": ["rep-4b", "rep-4a"],
                "closure_standard": "undeclared",
            },
        ]
    }
    suggestions = _memory_suggestions(payload)
    assert suggestions is not None and len(suggestions) == 3
    # Scalar backward compatibility preserved alongside plural conflict lists
    assert suggestions[0]["superseded_by"] == "rep-2"
    assert suggestions[0]["replacement_state"] == "multiple"
    assert suggestions[0]["active_replacements"] == ["rep-2", "rep-1"]
    assert suggestions[1]["corrected_by"] == "corr-2"
    assert suggestions[1]["active_corrections"] == ["corr-2", "corr-1"]
    assert suggestions[1]["correction_target_state"] == "modified_since_correction"
    assert suggestions[2]["verification_stale"] is True

    envelope = {"memory_suggestions": suggestions, "state_summary": {}}
    _append_more_results(envelope, payload, {"limit": 10})
    [more] = envelope["more_results"]
    assert more["discovery_id"] == "d-4"
    assert more["superseded_by"] == "rep-4b"
    assert more["replacement_state"] == "multiple"
    assert more["active_replacements"] == ["rep-4b", "rep-4a"]
    assert more["closure_standard"] == "undeclared"


def test_fix_verified_post_verification_edit_marks_verification_stale_while_notes_do_not():
    node = DiscoveryNode(
        id="d-ver",
        agent_id="a-1",
        type="bug_found",
        summary="Original verified summary",
        details="Original verified body",
        status="resolved",
        resolved_at="2026-12-20T00:00:00+00:00",
        closure_class="fix_verified",
        closure_evidence={"deployed": "build abc123", "observed": "verified live"},
    )
    assert primary_claim_details("Body\n\nResolution notes (2026-12-21T00:00:00+00:00):\nextra") == "Body"
    assert primary_claim_details("Body\n\nResolution notes (x):\nextra") != "Body"
    assert is_verification_stale(node.summary, node.details, node.closure_class, node.closure_evidence) is False

    # Appending resolution notes alone does not alter primary claim text
    note_req = kg_handlers._KnowledgeUpdateRequest(
        arguments={"discovery_id": "d-ver"},
        discovery_id="d-ver",
        status=None,
        details=None,
        resolution_note="Follow-up operational note",
        summary=None,
        severity=None,
        discovery_type=None,
        tags=None,
        superseded_by=None,
    )
    note_updates, _ = kg_handlers._build_discovery_updates(note_req, node)
    assert "closure_evidence" not in note_updates

    # Editing primary summary without re-verifying stamps prior claim hash and marks stale
    edit_req = kg_handlers._KnowledgeUpdateRequest(
        arguments={"discovery_id": "d-ver"},
        discovery_id="d-ver",
        status=None,
        details=None,
        resolution_note=None,
        summary="Mutated summary claiming broader scope",
        severity=None,
        discovery_type=None,
        tags=None,
        superseded_by=None,
    )
    edit_updates, _ = kg_handlers._build_discovery_updates(edit_req, node)
    assert edit_updates["closure_evidence"]["verified_claim_sha256"] == compute_claim_content_sha256(
        "Original verified summary",
        "Original verified body",
    )
    mutated_node = DiscoveryNode(
        id="d-ver",
        agent_id="a-1",
        type="bug_found",
        summary=edit_updates["summary"],
        details=node.details,
        status="resolved",
        closure_class="fix_verified",
        closure_evidence=edit_updates["closure_evidence"],
    )
    as_dict = mutated_node.to_dict(include_details=False)
    assert as_dict["verification_stale"] is True
    assert as_dict["verification_state"] == "claim_modified_after_verification"


@pytest.mark.asyncio
async def test_reopening_superseded_row_soft_retires_incoming_supersedes_edges_preserving_provenance():
    db = _FakeSQLDB(
        {
            "old-1": {"agent_id": "a1", "status": "superseded"},
            "new-1": {"agent_id": "a2", "status": "open"},
        }
    )
    pg = KnowledgeGraphPostgres()
    pg._get_db = AsyncMock(return_value=db)
    await pg.supersede_discovery("new-1", "old-1")
    assert await pg.get_superseded_by(["old-1"]) == {"old-1": ["new-1"]}

    ok = await pg.update_discovery("old-1", {"status": "open", "updated_at": "2026-12-28T00:00:00+00:00"})
    assert ok is True
    assert await pg.get_superseded_by(["old-1"]) == {}
    # Provenance edge remains stored with inactive_on_reopen metadata rather than deleted
    assert len(db.conn.edges) == 1
    assert db.conn.edge_metadata[("new-1", "old-1", "supersedes")]["inactive_on_reopen"] is True
    # Re-superseding clears inactive_on_reopen while keeping reopen history
    await pg.supersede_discovery("new-1", "old-1")
    assert await pg.get_superseded_by(["old-1"]) == {"old-1": ["new-1"]}
    assert "inactive_on_reopen" not in db.conn.edge_metadata[("new-1", "old-1", "supersedes")]
    assert "reopened_at" in db.conn.edge_metadata[("new-1", "old-1", "supersedes")]


@pytest.mark.asyncio
async def test_synthesis_excludes_invalid_rows_and_export_includes_corrected_by_and_aged_undeclared():
    members = [
        DiscoveryNode(id="m-1", agent_id="a1", type="insight", summary="open 1", tags=["caching"], status="open"),
        DiscoveryNode(
            id="m-2",
            agent_id="a1",
            type="bug_found",
            summary="open 2",
            details="Edited claim",
            tags=["caching"],
            status="resolved",
            closure_class="fix_verified",
            closure_evidence={"deployed": "d", "observed": "o", "verified_claim_sha256": "stale-hash"},
        ),
        DiscoveryNode(id="m-3", agent_id="a1", type="insight", summary="open 3", tags=["caching"], status="open"),
        DiscoveryNode(id="m-sup", agent_id="a1", type="insight", summary="stale", tags=["caching"], status="superseded"),
        DiscoveryNode(
            id="m-obs",
            agent_id="a1",
            type="bug_found",
            summary="false alarm",
            tags=["caching"],
            status="closed",
            closure_class="obsolete",
        ),
    ]
    graph = MagicMock()
    graph.query = AsyncMock(return_value=members)
    graph.add_discovery = AsyncMock()
    graph.resolve_corrected_by = AsyncMock(
        return_value={
            "m-1": {"active": ["corr-m1"], "contested": ["disp-m1"], "target_state": "modified_since_correction"},
            "f-open": {"active": ["corr-fopen"], "contested": []},
        }
    )

    preview = await kg_synthesis.synthesize_topic(graph, "caching", use_llm=False, dry_run=False, min_members=3)
    assert preview is not None
    assert preview["member_count"] == 3
    rollup_node = graph.add_discovery.await_args.args[0]
    assert "[corrected by corr-m1]" in rollup_node.details
    assert "[contested corrections: disp-m1]" in rollup_node.details
    assert "[claim modified since correction]" in rollup_node.details
    assert "[verification stale: claim modified after verification]" in rollup_node.details

    # Incomplete correction annotations refuse rollup persistence so degraded summaries never overwrite rollups
    graph.resolve_corrected_by = AsyncMock(side_effect=RuntimeError("db timeout"))
    with pytest.raises(RuntimeError, match="annotations incomplete"):
        await kg_synthesis.synthesize_topic(graph, "caching", use_llm=False, dry_run=False, min_members=3)

    graph.resolve_corrected_by = AsyncMock(return_value={"f-open": {"active": ["corr-fopen"], "contested": []}})
    graph.resolve_superseded_by = AsyncMock(return_value={})
    findings = [
        {"id": "f-open", "status": "open", "summary": "s"},
        {"id": "f-aged", "status": "archived", "resolved_at": "2026-10-01T00:00:00+00:00", "closure_class": None, "summary": "s"},
        {"id": "f-unlinked", "status": "superseded", "summary": "s"},
    ]
    await export_mod._attach_replacements(findings, graph)
    assert findings[0]["corrected_by"] == ["corr-fopen"]
    assert findings[1]["closure_standard"] == "undeclared"
    assert findings[2]["replacement_state"] == "unlinked"

    # _read_agent_record preserves provenance through _attach_replacements (detecting server_notes_tail="") then strips provenance from exported items
    orig_hash = compute_claim_content_sha256("orig", "orig body")
    fake_export_db = MagicMock()
    fake_export_db.get_identity = AsyncMock(return_value=None)
    fake_export_db.kg_query = AsyncMock(
        return_value=[
            {
                "id": "f-spoof-iso",
                "type": "bug_found",
                "summary": "orig",
                "details": "orig body\n\nResolution notes (2026-12-28T00:00:00+00:00):\ninjected claim",
                "status": "resolved",
                "closure_class": "fix_verified",
                "closure_evidence": {"deployed": "d", "observed": "o", "verified_claim_sha256": orig_hash},
                "provenance": '{"server_notes_tail": ""}',
            }
        ]
    )
    fake_export_db.list_agent_outcomes = AsyncMock(return_value=[])
    record_pkg = await export_mod._read_agent_record(fake_export_db, "a1", limit=10, graph=graph)
    exported_item = record_pkg["findings"]["items"][0]
    assert exported_item["verification_stale"] is True
    assert "provenance" not in exported_item


def test_trial_mcp_resolves_transitive_supersession_and_preserves_lossless_bundles(tmp_path: Path):
    store = TrialStore(tmp_path / "trial.sqlite")
    sess = TrialSessionState()
    try:
        r1 = store.store_finding(sess, {"summary": "v1 initial decision", "tags": ["arch"]})
        r2 = store.store_finding(
            sess,
            {"summary": "v2 replaces v1", "tags": ["arch"], "supersedes": r1["discovery_id"]},
        )
        r3 = store.store_finding(
            sess,
            {"summary": "v3 replaces v2", "tags": ["arch"], "supersedes": r2["discovery_id"]},
        )
        read_v1 = store.search_shared_memory({"discovery_id": r1["discovery_id"]})["discovery"]
        assert read_v1["superseded_by"] == [r3["discovery_id"]]
        assert read_v1["replacement_state"] == "single"

        # Bundle export/import preserves raw 1-hop edges A->B and B->C without flattening to A->C
        bundle_dir = tmp_path / "bundle_out"
        store.export_bundle(bundle_dir)
        restored = TrialStore(tmp_path / "restored.sqlite")
        try:
            imp = restored.import_bundle(bundle_dir)
            assert imp["imported"] == 3
            assert restored._superseded_by_map_in_lock([r1["discovery_id"], r2["discovery_id"]]) == {
                r1["discovery_id"]: [r2["discovery_id"]],
                r2["discovery_id"]: [r3["discovery_id"]],
            }
            assert restored.search_shared_memory({"discovery_id": r1["discovery_id"]})["discovery"][
                "superseded_by"
            ] == [r3["discovery_id"]]
        finally:
            restored.close()

        # Invalidating v3 turns v1's chain into no_active_successor
        store.update_finding(
            sess,
            {"discovery_id": r3["discovery_id"], "status": "wont_fix", "closure_class": "obsolete"},
        )
        read_dead = store.search_shared_memory({"discovery_id": r1["discovery_id"]})["discovery"]
        assert "superseded_by" not in read_dead
        assert read_dead["replacement_state"] == "no_active_successor"

        # Mixed active + disputed replacements (imported from PG bundle) surface contested_replacements alongside superseded_by
        m_root = store.store_finding(sess, {"summary": "mixed root", "tags": ["mixed"]})["discovery_id"]
        m_act = store.store_finding(
            sess, {"summary": "active rep", "tags": ["mixed"], "supersedes": m_root}
        )["discovery_id"]
        m_disp = store.store_finding(sess, {"summary": "disputed rep", "tags": ["mixed"]})["discovery_id"]
        with store._lock:
            store._conn.execute("UPDATE trial_discoveries SET status = 'disputed' WHERE id = ?", (m_disp,))
            store._conn.execute(
                "INSERT INTO trial_supersedes (target_id, replacement_id, created_at) VALUES (?, ?, ?)",
                (m_root, m_disp, "2026-12-29T01:00:00+00:00"),
            )
            store._conn.commit()
        read_mixed = store.search_shared_memory({"discovery_id": m_root})["discovery"]
        assert read_mixed["superseded_by"] == [m_act]
        assert read_mixed["contested_replacements"] == [m_disp]
        assert read_mixed["replacement_state"] == "multiple"
        list_mixed = next(
            r
            for r in store.search_shared_memory({"tags": ["mixed"]})["results"]
            if r["discovery_id"] == m_root
        )
        assert list_mixed["superseded_by"] == [m_act]
        assert list_mixed["contested_replacements"] == [m_disp]
        assert list_mixed["replacement_state"] == "multiple"
    finally:
        store.close()


def test_github_observer_keeps_pre_merge_tested_head_distinct_from_post_merge_push_and_corroborates_commit():
    agent = "11111111-2222-3333-4444-555555555555"
    tested_sha = "aaaa1111aaaa1111aaaa1111aaaa1111aaaa1111"
    orphan_post_merge_sha = "bbbb2222bbbb2222bbbb2222bbbb2222bbbb2222"
    squash_sha = "cccc3333cccc3333cccc3333cccc3333cccc3333"

    class _PostMergePushReader:
        def pull_request(self, repo, number):
            return self._pr

        _pr = {
            "number": 42,
            "base": {"repo": {"id": 99}},
            "head": {"ref": "claude/topic", "sha": orphan_post_merge_sha},
            "created_at": "2026-12-28T01:00:00Z",
            "merged_at": "2026-12-28T02:00:00Z",
            "author_association": "OWNER",
            "user": {"id": 1, "type": "User"},
        }

        def commit_shas(self, repo, number):
            return [tested_sha]

        def workflow_runs(self, repo, branch):
            return [
                {
                    "id": 501,
                    "name": "Tests",
                    "status": "completed",
                    "conclusion": "success",
                    "head_sha": tested_sha,
                    "run_attempt": 1,
                    "updated_at": "2026-12-28T01:45:00Z",
                    "pull_requests": [{"number": 42}],
                },
                {
                    "id": 502,
                    "name": "Orphan Push Guard",
                    "status": "completed",
                    "conclusion": "failure",
                    "head_sha": orphan_post_merge_sha,
                    "run_attempt": 1,
                    "updated_at": "2026-12-28T02:30:00Z",
                    "pull_requests": [],
                },
            ]

        def run_attempt(self, repo, run_id, attempt):
            raise AssertionError("single attempt only")

        def failed_jobs(self, repo, run_id, attempt):
            return ["guard"]

        def check_runs(self, repo, sha):
            return []

        def comments(self, repo, number):
            return []

        def timeline(self, repo, number):
            return [
                {
                    "id": 9001,
                    "event": "merged",
                    "commit_id": squash_sha,
                    "created_at": "2026-12-28T02:00:00Z",
                }
            ]

    reader = _PostMergePushReader()
    events, _, _ = gh_observer.collect_pr_events(
        reader, "cirwel/unitares", reader._pr, agent, trusted_apps={}
    )
    merged_ev = next(e for e in events if e["type"] == "github.pr_merged")
    assert merged_ev["head_sha"] == tested_sha
    assert merged_ev["head_sha_at_observation"] == orphan_post_merge_sha
    assert merged_ev["merge_commit_sha"] == squash_sha

    outcome = gh_outcomes.outcome_payload(merged_ev)
    assert outcome is not None
    assert outcome["detail"]["head_sha"] == tested_sha
    assert outcome["detail"]["head_sha_at_observation"] == orphan_post_merge_sha
    assert outcome["detail"]["merge_commit_sha"] == squash_sha

    # When no pre-merge CI or review ran, tested_merge_head_sha returns None (never guesses from branch tip)
    assert gh_events.tested_merge_head_sha(reader._pr, [], [], pr_commit_shas=[tested_sha]) is None

    # Outcome corroboration recognizes tested head_sha / merge_commit_sha under "commit",
    # but does NOT credit an outcome carrying only poll-time head_sha_at_observation.
    corroborated = assess_outcome_corroboration(
        outcome_type="task_completed",
        detail={**outcome["detail"], "_trusted_ingestion": True},
        verification_source="external_signal",
    )
    assert "commit" in corroborated.claimed_fields
    assert "commit" in corroborated.verified_fields

    branch_tip_only = assess_outcome_corroboration(
        outcome_type="task_completed",
        detail={"repo": "cirwel/unitares", "pr": 42, "head_sha_at_observation": orphan_post_merge_sha, "_trusted_ingestion": True},
        verification_source="external_signal",
    )
    assert "commit" not in branch_tip_only.claimed_fields
    assert "commit" not in branch_tip_only.verified_fields

    # Late CI re-run finishing on an older superseded PR commit does not override the merged tip
    older_pr_sha = "0000111100001111000011110000111100001111"
    late_older_ci = [
        {"head_sha": tested_sha, "conclusion": "success", "observed_at": "2026-12-28T01:40:00Z"},
        {"head_sha": older_pr_sha, "conclusion": "success", "observed_at": "2026-12-28T01:55:00Z"},
    ]
    assert (
        gh_events.tested_merge_head_sha(
            reader._pr,
            late_older_ci,
            [],
            pr_commit_shas=[older_pr_sha, tested_sha],
            merged_at="2026-12-28T02:00:00Z",
        )
        == tested_sha
    )
    # If the final merged tip itself had no pre-merge passing CI/review, returns None rather than older_pr_sha
    assert (
        gh_events.tested_merge_head_sha(
            reader._pr,
            [{"head_sha": older_pr_sha, "conclusion": "success", "observed_at": "2026-12-28T01:55:00Z"}],
            [],
            pr_commit_shas=[older_pr_sha, tested_sha],
            merged_at="2026-12-28T02:00:00Z",
        )
        is None
    )
    # Empty PR commit list returns None rather than disabling membership checks
    assert (
        gh_events.tested_merge_head_sha(
            reader._pr,
            late_older_ci,
            [],
            pr_commit_shas=[],
            merged_at="2026-12-28T02:00:00Z",
        )
        is None
    )
    # Failing check on merged tip vetoes another green check on the same SHA (e.g. admin-merge over red Tests)
    assert (
        gh_events.tested_merge_head_sha(
            reader._pr,
            [
                {"head_sha": tested_sha, "source": "actions", "workflow": "Lint", "attempt": 1, "conclusion": "success", "observed_at": "2026-12-28T01:40:00Z"},
                {"head_sha": tested_sha, "source": "actions", "workflow": "Tests", "attempt": 1, "conclusion": "failure", "observed_at": "2026-12-28T01:45:00Z"},
            ],
            [{"head_sha": tested_sha, "reviewer": "claude", "comment_id": 1, "verdict": "CLEAN", "observed_at": "2026-12-28T01:50:00Z"}],
            pr_commit_shas=[tested_sha],
            merged_at="2026-12-28T02:00:00Z",
        )
        is None
    )
    # Subsequent pre-merge passing re-run of the same workflow clears its earlier failure
    assert (
        gh_events.tested_merge_head_sha(
            reader._pr,
            [
                {"head_sha": tested_sha, "source": "actions", "workflow": "Tests", "attempt": 1, "conclusion": "failure", "observed_at": "2026-12-28T01:30:00Z"},
                {"head_sha": tested_sha, "source": "actions", "workflow": "Tests", "attempt": 2, "conclusion": "success", "observed_at": "2026-12-28T01:45:00Z"},
            ],
            [],
            pr_commit_shas=[tested_sha],
            merged_at="2026-12-28T02:00:00Z",
        )
        == tested_sha
    )
    # Truncated PR commit listing (pr["commits"] > len(pr_commit_shas)) refuses to guess from commit #250
    assert (
        gh_events.tested_merge_head_sha(
            {**reader._pr, "commits": 260},
            [{"head_sha": tested_sha, "source": "actions", "workflow": "Tests", "attempt": 1, "conclusion": "success", "observed_at": "2026-12-28T01:45:00Z"}],
            [],
            pr_commit_shas=[tested_sha],
            merged_at="2026-12-28T02:00:00Z",
        )
        is None
    )
    # Two distinct external check apps publishing "Tests" do not overwrite each other's failures
    assert (
        gh_events.tested_merge_head_sha(
            reader._pr,
            [
                {"head_sha": tested_sha, "source": "check", "app": "app-a", "workflow": "Tests", "check_run_id": 10, "conclusion": "failure", "observed_at": "2026-12-28T01:40:00Z"},
                {"head_sha": tested_sha, "source": "check", "app": "app-b", "workflow": "Tests", "check_run_id": 11, "conclusion": "success", "observed_at": "2026-12-28T01:45:00Z"},
            ],
            [],
            pr_commit_shas=[tested_sha],
            merged_at="2026-12-28T02:00:00Z",
        )
        is None
    )

    # Post-merge branch push does not hide an external check failure on the merged PR tip
    class _PostMergeExternalCheckFailReader(_PostMergePushReader):
        def check_runs(self, repo, sha):
            if sha == tested_sha:
                return [
                    {
                        "id": 777,
                        "name": "External Security Gate",
                        "status": "completed",
                        "conclusion": "failure",
                        "head_sha": tested_sha,
                        "completed_at": "2026-12-28T01:50:00Z",
                        "app": {"slug": "sec-gate"},
                    }
                ]
            return []

    ext_fail_reader = _PostMergeExternalCheckFailReader()
    ext_events, _, _ = gh_observer.collect_pr_events(
        ext_fail_reader, "cirwel/unitares", ext_fail_reader._pr, agent, trusted_apps={}
    )
    ext_merged = next(e for e in ext_events if e["type"] == "github.pr_merged")
    assert "head_sha" not in ext_merged
    assert ext_merged["head_sha_at_observation"] == orphan_post_merge_sha

    # Review-only accreditation requires a genuine CLEAN record with zero FINDINGS on target_sha;
    # neither a CLEAN retry nor a raw disposed=True marker (whose body prose is absent from review_record) clears FINDINGS.
    assert (
        gh_events.tested_merge_head_sha(
            reader._pr,
            [],
            [
                {"head_sha": tested_sha, "key": "k1", "reviewer": "codex", "comment_id": 1, "verdict": "FINDINGS", "findings": 2, "disposed": False, "observed_at": "2026-12-28T01:30:00Z"},
                {"head_sha": tested_sha, "key": "k1", "reviewer": "codex", "comment_id": 2, "verdict": "CLEAN", "findings": 0, "disposed": False, "observed_at": "2026-12-28T01:40:00Z"},
            ],
            pr_commit_shas=[tested_sha],
            merged_at="2026-12-28T02:00:00Z",
        )
        is None
    )
    assert (
        gh_events.tested_merge_head_sha(
            reader._pr,
            [],
            [
                {"head_sha": tested_sha, "key": "k1", "reviewer": "codex", "comment_id": 1, "verdict": "FINDINGS", "findings": 2, "disposed": False, "observed_at": "2026-12-28T01:30:00Z"},
                {"head_sha": tested_sha, "key": "k1", "reviewer": "codex", "comment_id": 3, "verdict": "FINDINGS", "findings": 2, "disposed": True, "observed_at": "2026-12-28T01:45:00Z"},
            ],
            pr_commit_shas=[tested_sha],
            merged_at="2026-12-28T02:00:00Z",
        )
        is None
    )
    assert (
        gh_events.tested_merge_head_sha(
            reader._pr,
            [],
            [
                {"head_sha": tested_sha, "key": "k1", "reviewer": "codex", "comment_id": 4, "verdict": "CLEAN", "findings": 0, "disposed": False, "observed_at": "2026-12-28T01:45:00Z"},
            ],
            pr_commit_shas=[tested_sha],
            merged_at="2026-12-28T02:00:00Z",
        )
        == tested_sha
    )


@pytest.mark.asyncio
async def test_mixed_active_and_disputed_replacements_and_verification_bounds():
    db = _FakeSQLDB(
        {
            "a-mixed": {"agent_id": "a1", "status": "superseded", "created_at": "2026-12-01"},
            "b-active": {"agent_id": "a1", "status": "open", "created_at": "2026-12-03"},
            "b-disp": {"agent_id": "a2", "status": "disputed", "created_at": "2026-12-04"},
        }
    )
    pg = KnowledgeGraphPostgres()
    pg._get_db = AsyncMock(return_value=db)
    await pg.supersede_discovery("b-active", "a-mixed")
    await pg.supersede_discovery("b-disp", "a-mixed")

    rows = [{"id": "a-mixed", "status": "superseded"}]
    await _annotate_supersession(rows, pg)
    assert rows[0]["superseded_by"] == ["b-active"]
    assert rows[0]["contested_replacements"] == ["b-disp"]
    assert rows[0]["replacement_state"] == "multiple"
    assert "Current version:" not in rows[0]["superseded_warning"]
    assert "disputed replacement(s)" in rows[0]["superseded_warning"]

    # Caller-supplied verified_claim_sha256 is rejected
    spoof_req = kg_handlers._KnowledgeUpdateRequest(
        arguments={"discovery_id": "d-1"},
        discovery_id="d-1",
        status="resolved",
        details=None,
        resolution_note=None,
        summary=None,
        severity=None,
        discovery_type=None,
        tags=None,
        superseded_by=None,
        closure_class="fix_verified",
        closure_evidence={"deployed": "x", "observed": "y", "verified_claim_sha256": "abc"},
    )
    with pytest.raises(kg_handlers._UpdateResponseError):
        kg_handlers._validate_closure_class(spoof_req, "resolved")

    # Oversized closure_evidence on post-verification claim edit refuses the edit instead of skipping hash
    near_full_node = DiscoveryNode(
        id="d-full",
        agent_id="a-1",
        type="bug_found",
        summary="orig",
        details="orig body",
        status="resolved",
        closure_class="fix_verified",
        closure_evidence={"deployed": "x" * 4000, "observed": "y" * 4150},
    )
    mutate_req = kg_handlers._KnowledgeUpdateRequest(
        arguments={"discovery_id": "d-full"},
        discovery_id="d-full",
        status=None,
        details=None,
        resolution_note=None,
        summary="mutated summary",
        severity=None,
        discovery_type=None,
        tags=None,
        superseded_by=None,
    )
    with pytest.raises(kg_handlers._UpdateResponseError):
        kg_handlers._build_discovery_updates(mutate_req, near_full_node)

    # Caller injecting text behind a 'Resolution notes (...)' marker via direct details=... still marks verification stale
    verified_node = DiscoveryNode(
        id="d-notes-spoof",
        agent_id="a-1",
        type="bug_found",
        summary="orig",
        details="orig body",
        status="resolved",
        closure_class="fix_verified",
        closure_evidence={"deployed": "d", "observed": "o"},
    )
    for spoof_details in (
        "orig body\n\nResolution notes (x):\ncontradictory claim",
        "orig body\n\nResolution notes (2026-12-28T00:00:00+00:00):\ncontradictory claim",
    ):
        spoof_notes_req = kg_handlers._KnowledgeUpdateRequest(
            arguments={"discovery_id": "d-notes-spoof"},
            discovery_id="d-notes-spoof",
            status=None,
            details=spoof_details,
            resolution_note=None,
            summary=None,
            severity=None,
            discovery_type=None,
            tags=None,
            superseded_by=None,
        )
        upd, _ = kg_handlers._build_discovery_updates(spoof_notes_req, verified_node)
        assert is_verification_stale(
            verified_node.summary,
            upd["details"],
            verified_node.closure_class,
            upd.get("closure_evidence"),
            upd.get("provenance"),
        ) is True

    # Two-step edit (change summary + inject behind ISO notes marker, then restore summary) keeps verification_stale=True
    step1_req = kg_handlers._KnowledgeUpdateRequest(
        arguments={"discovery_id": "d-notes-spoof"},
        discovery_id="d-notes-spoof",
        status=None,
        details="orig body\n\nResolution notes (2026-12-28T00:00:00+00:00):\ncontradictory claim",
        resolution_note=None,
        summary="temporarily changed summary",
        severity=None,
        discovery_type=None,
        tags=None,
        superseded_by=None,
    )
    upd1, _ = kg_handlers._build_discovery_updates(step1_req, verified_node)
    after_step1 = DiscoveryNode(
        id="d-notes-spoof",
        agent_id="a-1",
        type="bug_found",
        summary=upd1["summary"],
        details=upd1["details"],
        status="resolved",
        closure_class="fix_verified",
        closure_evidence=upd1["closure_evidence"],
        provenance=upd1.get("provenance"),
    )
    step2_req = kg_handlers._KnowledgeUpdateRequest(
        arguments={"discovery_id": "d-notes-spoof"},
        discovery_id="d-notes-spoof",
        status=None,
        details=None,
        resolution_note=None,
        summary="orig",
        severity=None,
        discovery_type=None,
        tags=None,
        superseded_by=None,
    )
    upd2, _ = kg_handlers._build_discovery_updates(step2_req, after_step1)
    after_step2 = DiscoveryNode(
        id="d-notes-spoof",
        agent_id="a-1",
        type="bug_found",
        summary=upd2["summary"],
        details=after_step1.details,
        status="resolved",
        closure_class="fix_verified",
        closure_evidence=upd2.get("closure_evidence", after_step1.closure_evidence),
        provenance=upd2.get("provenance", after_step1.provenance),
    )
    assert after_step2.to_dict(include_details=False)["verification_stale"] is True

    # Historical notes edit BEFORE a new correction does not falsely mark the subsequent correction as modified_since_correction,
    # and batch/note correction stamping captures target_claim_sha256 including server_notes_tail provenance.
    from src.knowledge_graph import ResponseTo
    from src.mcp_handlers.knowledge.mutation_helpers import _stamp_target_claim_sha256_on_provenance

    hist_parent = DiscoveryNode(
        id="p-hist",
        agent_id="a-1",
        type="note",
        summary="Parent summary",
        details="Parent body\n\nResolution notes (2026-12-28T00:00:00+00:00):\nedited earlier",
        provenance={"server_notes_tail": ""},
    )
    fake_graph = MagicMock()
    fake_graph.get_discovery = AsyncMock(return_value=hist_parent)
    stamped_prov = await _stamp_target_claim_sha256_on_provenance(
        fake_graph,
        ResponseTo(discovery_id="p-hist", response_type="correction"),
        {"source": "batch"},
    )
    assert stamped_prov is not None and "target_claim_sha256" in stamped_prov

    hist_db = _FakeSQLDB(
        {
            "p-hist": {
                "agent_id": "a-1",
                "status": "open",
                "summary": hist_parent.summary,
                "details": hist_parent.details,
                "provenance": hist_parent.provenance,
            },
            "c-after-hist": {
                "agent_id": "a-2",
                "status": "open",
                "response_to_id": "p-hist",
                "response_type": "correction",
                "created_at": "2026-12-29T00:00:00+00:00",
                "provenance": stamped_prov,
            },
        }
    )
    resolved_hist = await hist_db.kg_resolve_corrections(["p-hist"])
    assert resolved_hist["p-hist"]["target_state"] == "unchanged"
    hist_db.conn.discoveries["p-hist"]["details"] += " — altered again later"
    resolved_after_later_edit = await hist_db.kg_resolve_corrections(["p-hist"])
    assert resolved_after_later_edit["p-hist"]["target_state"] == "modified_since_correction"

    # Superseding a stale correction C1 (hash H1) with C2 stamped against the updated parent claim (hash H2)
    # clears modified_since_correction back to unchanged instead of staying poisoned by C1's H1.
    h1 = compute_claim_content_sha256("Timeout is 5s", "body")
    h2 = compute_claim_content_sha256("Timeout is 30s", "body")
    sup_corr_db = _FakeSQLDB(
        {
            "p-edit": {"agent_id": "a-1", "status": "open", "summary": "Timeout is 30s", "details": "body"},
            "c1-stale": {
                "agent_id": "a-2",
                "status": "superseded",
                "response_to_id": "p-edit",
                "response_type": "correction",
                "created_at": "2026-12-28T01:00:00+00:00",
                "provenance": {"target_claim_sha256": h1},
            },
            "c2-fresh": {
                "agent_id": "a-2",
                "status": "open",
                "response_to_id": "p-edit",
                "response_type": "correction",
                "created_at": "2026-12-28T02:00:00+00:00",
                "provenance": {"target_claim_sha256": h2},
            },
        }
    )
    await sup_corr_db.kg_add_supersedes_edge("c2-fresh", "c1-stale")
    sup_corr_res = await sup_corr_db.kg_resolve_corrections(["p-edit"])
    assert sup_corr_res["p-edit"]["active"] == ["c2-fresh"]
    assert sup_corr_res["p-edit"]["target_state"] == "unchanged"

    # When replacement C2 threads response_to=C1 (so C2's target_claim_sha256 hashes C1 rather than parent P),
    # resolver ignores C2's C1-scoped digest and preserves C1's P-scoped digest so unchanged P stays "unchanged".
    h_parent = compute_claim_content_sha256("Unchanged parent", "body")
    h_c1 = compute_claim_content_sha256("Correction v1", "c1 body")
    threaded_corr_db = _FakeSQLDB(
        {
            "p-unch": {"agent_id": "a-1", "status": "open", "summary": "Unchanged parent", "details": "body"},
            "c1": {
                "agent_id": "a-2",
                "status": "superseded",
                "response_to_id": "p-unch",
                "response_type": "correction",
                "created_at": "2026-12-28T01:00:00+00:00",
                "summary": "Correction v1",
                "details": "c1 body",
                "provenance": {"target_claim_sha256": h_parent},
            },
            "c2-on-c1": {
                "agent_id": "a-2",
                "status": "open",
                "response_to_id": "c1",
                "response_type": "supersedes",
                "created_at": "2026-12-28T02:00:00+00:00",
                "summary": "Correction v2",
                "details": "c2 body",
                "provenance": {"target_claim_sha256": h_c1},
            },
        }
    )
    await threaded_corr_db.kg_add_supersedes_edge("c2-on-c1", "c1")
    threaded_res = await threaded_corr_db.kg_resolve_corrections(["p-unch"])
    assert threaded_res["p-unch"]["active"] == ["c2-on-c1"]
    assert threaded_res["p-unch"]["target_state"] == "unchanged"

    # Supersede resolution_notes append preserves/updates server_notes_tail in provenance so primary_claim_details stays unchanged
    from src.mcp_handlers.knowledge.mutation_helpers import (
        _locked_row_to_discovery_node,
        _supersede_flip_updates_from_node,
    )

    locked_node = _locked_row_to_discovery_node(
        "p-hist",
        {
            "id": "p-hist",
            "agent_id": "a-1",
            "type": "note",
            "summary": "Parent summary",
            "details": "Parent body\n\nResolution notes (2026-12-28T00:00:00+00:00):\nedited earlier",
            "status": "open",
            "provenance": {"server_notes_tail": ""},
        },
    )
    sup_note_req = kg_handlers._KnowledgeUpdateRequest(
        arguments={"discovery_id": "p-hist"},
        discovery_id="p-hist",
        status="superseded",
        details=None,
        resolution_note="Superseded by newer finding",
        summary=None,
        severity=None,
        discovery_type=None,
        tags=None,
        superseded_by="new-id",
    )
    flip_upd, flip_prob = _supersede_flip_updates_from_node(
        sup_note_req, locked_node, "p-hist", inferred_exempt=True
    )
    assert flip_prob is None and flip_upd is not None
    assert "provenance" in flip_upd and flip_upd["provenance"]["server_notes_tail"].startswith("\n\nResolution notes (")
    assert compute_claim_content_sha256(
        "Parent summary",
        flip_upd["details"],
        flip_upd["provenance"],
    ) == compute_claim_content_sha256(
        "Parent summary",
        "Parent body\n\nResolution notes (2026-12-28T00:00:00+00:00):\nedited earlier",
        {"server_notes_tail": ""},
    )

    # Multi-poll observer race: pre-merge attempt 1 failed (already seen on Poll 1), attempt 2 still in_progress at unseen merge
    tip_sha = "dddd4444dddd4444dddd4444dddd4444dddd4444"

    class _MultiPollAdminMergeReader:
        _pr = {
            "number": 99,
            "base": {"repo": {"id": 99}},
            "head": {"ref": "claude/topic", "sha": tip_sha},
            "created_at": "2026-12-28T01:00:00Z",
            "merged_at": "2026-12-28T02:00:00Z",
            "author_association": "OWNER",
            "user": {"id": 1, "type": "User"},
        }

        def commit_shas(self, repo, number):
            return [tip_sha]

        def workflow_runs(self, repo, branch):
            return [
                {
                    "id": 500,
                    "name": "Lint",
                    "status": "completed",
                    "conclusion": "success",
                    "head_sha": tip_sha,
                    "run_attempt": 1,
                    "updated_at": "2026-12-28T01:20:00Z",
                    "pull_requests": [{"number": 99}],
                },
                {
                    "id": 501,
                    "name": "Tests",
                    "status": "in_progress",
                    "conclusion": None,
                    "head_sha": tip_sha,
                    "run_attempt": 2,
                    "updated_at": "2026-12-28T02:05:00Z",
                    "pull_requests": [{"number": 99}],
                },
            ]

        def run_attempt(self, repo, run_id, attempt):
            assert (run_id, attempt) == (501, 1)
            return {
                "id": 501,
                "name": "Tests",
                "status": "completed",
                "conclusion": "failure",
                "head_sha": tip_sha,
                "run_attempt": 1,
                "updated_at": "2026-12-28T01:25:00Z",
                "pull_requests": [{"number": 99}],
            }

        def failed_jobs(self, repo, run_id, attempt):
            return ["pytest"]

        def check_runs(self, repo, sha):
            return []

        def comments(self, repo, number):
            return []

        def timeline(self, repo, number):
            return [{"id": 9901, "event": "merged", "commit_id": "eeee5555" * 5, "created_at": "2026-12-28T02:00:00Z"}]

    mp_reader = _MultiPollAdminMergeReader()
    already_seen = {gh_events.ci_fingerprint(mp_reader._pr, 500, 1), gh_events.ci_fingerprint(mp_reader._pr, 501, 1)}
    mp_events, _, _ = gh_observer.collect_pr_events(
        mp_reader,
        "cirwel/unitares",
        mp_reader._pr,
        "11111111-2222-3333-4444-555555555555",
        trusted_apps={},
        seen=lambda fp: fp in already_seen,
    )
    mp_merged = next(e for e in mp_events if e["type"] == "github.pr_merged")
    assert "head_sha" not in mp_merged


@pytest.mark.asyncio
async def test_live_postgres_supersession_and_correction_resolution(live_postgres_backend):
    backend = live_postgres_backend
    prefix = "wk1_pg_tx_test_"
    parent_sha = compute_claim_content_sha256("PG parent", "Original PG claim")
    seed_rows = [
        (f"{prefix}root", "superseded", None, "2026-12-01T00:00:00Z", "root", "d", None, None, None),
        (f"{prefix}b1", "superseded", None, "2026-12-02T00:00:00Z", "b1", "d", None, None, None),
        (f"{prefix}b2", "superseded", None, "2026-12-02T01:00:00Z", "b2", "d", None, None, None),
        (f"{prefix}join", "open", None, "2026-12-03T00:00:00Z", "join", "d", None, None, None),
        (f"{prefix}cyc_root", "superseded", None, "2026-12-01T00:00:00Z", "cr", "d", None, None, None),
        (f"{prefix}cyc1", "superseded", None, "2026-12-02T00:00:00Z", "c1", "d", None, None, None),
        (f"{prefix}cyc2", "superseded", None, "2026-12-03T00:00:00Z", "c2", "d", None, None, None),
        (f"{prefix}parent", "open", None, "2026-12-01T00:00:00Z", "PG parent", "Edited PG claim", None, None, None),
        (
            f"{prefix}c_old",
            "superseded",
            None,
            "2026-12-02T00:00:00Z",
            "corr old",
            "d",
            f"{prefix}parent",
            "correction",
            f'{{"target_claim_sha256": "{parent_sha}"}}',
        ),
        (f"{prefix}c_v2", "open", None, "2026-12-05T00:00:00Z", "corr v2", "d", None, None, None),
        (
            f"{prefix}c_obs",
            "closed",
            "obsolete",
            "2026-12-06T00:00:00Z",
            "corr obs",
            "d",
            f"{prefix}parent",
            "correction",
            None,
        ),
        (
            f"{prefix}c_disp",
            "disputed",
            None,
            "2026-12-04T00:00:00Z",
            "corr disp",
            "d",
            f"{prefix}parent",
            "correction",
            None,
        ),
    ]
    async with backend.acquire() as conn:
        for did, st, cc, ts, summ, det, r_to, r_type, prov in seed_rows:
            await conn.execute(
                """
                INSERT INTO knowledge.discoveries
                    (id, agent_id, type, summary, details, status, closure_class, created_at, updated_at, response_to_id, response_type, provenance)
                VALUES ($1, 'pg-test-agent', 'note', $2, $3, $4, $5, $6::text::timestamptz, $6::text::timestamptz, $7, $8, $9::text::jsonb)
                """,
                did,
                summ,
                det,
                st,
                cc,
                ts,
                r_to,
                r_type,
                prov,
            )
        for src, dst in [
            (f"{prefix}b1", f"{prefix}root"),
            (f"{prefix}b2", f"{prefix}root"),
            (f"{prefix}join", f"{prefix}b1"),
            (f"{prefix}join", f"{prefix}b2"),
            (f"{prefix}cyc1", f"{prefix}cyc_root"),
            (f"{prefix}cyc2", f"{prefix}cyc1"),
            (f"{prefix}cyc1", f"{prefix}cyc2"),
            (f"{prefix}c_v2", f"{prefix}c_old"),
        ]:
            await conn.execute(
                """
                INSERT INTO knowledge.discovery_edges (src_id, dst_id, edge_type, response_type)
                VALUES ($1, $2, 'supersedes', 'supersedes')
                """,
                src,
                dst,
            )

    sup = await backend.kg_resolve_supersession([f"{prefix}root", f"{prefix}cyc_root"])
    assert sup[f"{prefix}root"]["active"] == [f"{prefix}join"]
    assert sup[f"{prefix}root"]["truncated"] is False
    assert sup[f"{prefix}cyc_root"]["active"] == []
    assert sup[f"{prefix}cyc_root"]["truncated"] is True

    corr = await backend.kg_resolve_corrections([f"{prefix}parent"])
    assert corr[f"{prefix}parent"]["active"] == [f"{prefix}c_v2"]
    assert corr[f"{prefix}parent"]["contested"] == [f"{prefix}c_disp"]
    assert corr[f"{prefix}parent"]["target_state"] == "modified_since_correction"

    # Long linear chain of 40 hops returns strictly 40 edge rows from the reach CTE (O(V + E), not quadratic)
    chain_len = 40
    async with backend.acquire() as conn:
        for i in range(chain_len + 1):
            st = "open" if i == chain_len else "superseded"
            await conn.execute(
                """
                INSERT INTO knowledge.discoveries (id, agent_id, type, summary, details, status)
                VALUES ($1, 'pg-test-agent', 'note', $2, 'd', $3)
                """,
                f"{prefix}ch_{i}",
                f"chain {i}",
                st,
            )
        for i in range(chain_len):
            await conn.execute(
                """
                INSERT INTO knowledge.discovery_edges (src_id, dst_id, edge_type, response_type)
                VALUES ($1, $2, 'supersedes', 'supersedes')
                """,
                f"{prefix}ch_{i + 1}",
                f"{prefix}ch_{i}",
            )
        reach_rows = await conn.fetch(
            """
            WITH RECURSIVE reach(node_id) AS (
                SELECT unnest($1::text[])
                UNION
                SELECT e.src_id
                FROM reach r
                JOIN knowledge.discovery_edges e
                  ON e.dst_id = r.node_id
                 AND e.edge_type = 'supersedes'
                 AND NOT COALESCE((e.metadata->>'inactive_on_reopen')::boolean, false)
            )
            SELECT e.dst_id AS u, e.src_id AS v
            FROM reach r
            JOIN knowledge.discovery_edges e
              ON e.dst_id = r.node_id
             AND e.edge_type = 'supersedes'
             AND NOT COALESCE((e.metadata->>'inactive_on_reopen')::boolean, false)
            """,
            [f"{prefix}ch_0"],
        )
    assert len(reach_rows) == chain_len
    chain_sup = await backend.kg_resolve_supersession([f"{prefix}ch_0"])
    assert chain_sup[f"{prefix}ch_0"]["active"] == [f"{prefix}ch_{chain_len}"]
    assert chain_sup[f"{prefix}ch_0"]["truncated"] is False

