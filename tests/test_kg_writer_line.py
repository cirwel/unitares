"""The KG writer line: harness · model · purpose, composed at read time."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from src.mcp_handlers.knowledge.writer_line import (
    WRITER_LINE_MAX,
    compose_writer_line,
    load_writer_facts,
    writer_facts_from_identity,
)
from src.mcp_handlers.middleware.envelope_helpers import (
    _MEMORY_WRITER_LINE_CHARS,
    _SEARCH_MORE_BY_CHARS,
)
from src.mcp_handlers.middleware.envelope_step import build_experience_envelope


def _prov(harness=None):
    context = {"schema": "s22.write_context.v1"}
    if harness is not None:
        context["harness_type"] = harness
    return {"writer_label_at_write": "claude-cirwel#621308ab", "s22_context": context}


def test_envelope_bound_matches_the_composed_maximum():
    assert _MEMORY_WRITER_LINE_CHARS == WRITER_LINE_MAX


def test_full_line_reads_harness_model_purpose():
    facts = writer_facts_from_identity(
        {"model_type": "claude-opus-5-5", "purpose": "review",
         "host_session": {"harness": "claude-code"}})
    assert compose_writer_line(_prov("claude_code"), facts) == (
        "claude-code · claude-opus-5-5 · review")


def test_write_time_harness_wins_over_identity_host_session():
    facts = {"harness": "codex", "model": "gpt-6-terra"}
    assert compose_writer_line(_prov("antigravity"), facts) == "antigravity · gpt-6-terra"


def test_identity_harness_fills_in_when_the_row_has_none():
    facts = writer_facts_from_identity(
        {"model_type": "gemini-4-carbon", "host_session": {"harness": "antigravity"}})
    assert compose_writer_line(_prov(), facts) == "antigravity · gemini-4-carbon"


@pytest.mark.parametrize("model_type", ["claude-code", "claude_code", "CLAUDE-CODE"])
def test_model_that_only_repeats_the_harness_is_dropped(model_type):
    facts = writer_facts_from_identity({"model_type": model_type, "purpose": "debugging"})
    assert compose_writer_line(_prov("claude_code"), facts) == "claude-code · debugging"


@pytest.mark.parametrize("value", ["unavailable", "unknown", "", "has spaces in it", "x" * 49])
def test_placeholder_or_free_text_model_is_left_out(value):
    assert "model" not in writer_facts_from_identity({"model_type": value})


def test_free_text_purpose_is_left_out():
    facts = writer_facts_from_identity(
        {"purpose": "Analytical resident agent. Runs continuously via launchd."})
    assert "purpose" not in facts


def test_nothing_known_gives_no_line():
    assert compose_writer_line(None, None) is None
    assert compose_writer_line({"s22_context": {}}, {}) is None
    assert writer_facts_from_identity(None) == {}


def test_longest_line_fits_the_bound():
    facts = {"harness": "h" * 48, "model": "m" * 48, "purpose": "p" * 24}
    line = compose_writer_line(None, facts)
    assert line is not None and len(line) <= WRITER_LINE_MAX
    subagent = {"s22_context": {"harness_type": "h" * 48, "model": "m" * 48,
                                "execution_scope": "subagent", "subagent_type": "t" * 48}}
    line = compose_writer_line(subagent, facts)
    assert line is not None and len(line) == WRITER_LINE_MAX


def test_row_model_at_write_wins_over_the_identity():
    row = {"s22_context": {"harness_type": "claude_code", "model": "claude-fable-5-2"}}
    facts = {"model": "claude-code", "purpose": "review"}
    assert compose_writer_line(row, facts) == "claude-code · claude-fable-5-2 · review"
    # A row recorded before the model was stamped falls back to the identity.
    assert compose_writer_line(_prov("claude_code"), {"model": "gpt-6-terra"}) == (
        "claude-code · gpt-6-terra")


def test_subagent_row_names_the_subagent_not_the_driver():
    row = {"s22_context": {"harness_type": "claude_code", "model": "claude-haiku-5-5",
                           "execution_scope": "subagent", "subagent_type": "scout"}}
    driver = {"model": "claude-opus-5-5", "purpose": "review"}
    assert compose_writer_line(row, driver) == (
        "claude-code · subagent:scout · claude-haiku-5-5")


def test_subagent_row_without_a_model_never_borrows_the_drivers():
    row = {"s22_context": {"harness_type": "claude_code", "execution_scope": "subagent"}}
    assert compose_writer_line(row, {"model": "claude-opus-5-5", "purpose": "review"}) == (
        "claude-code · subagent")


@pytest.mark.parametrize("context_source,builder", [
    ("knowledge.store", "store"), ("knowledge.note", "note"),
])
def test_creation_paths_record_the_reported_model(context_source, builder):
    """Both KG creation paths persist the call's runtime model and subagent scope."""
    from src.provenance_context import build_s22_write_context

    arguments = {
        "summary": "x",
        "runtime_provenance": {"model": {
            "identifier": "claude-haiku-5-5", "source": "harness_reported",
            "exact": True, "reporting_channel": "host_hook_payload"}},
        "execution_scope": "subagent",
        "subagent_type": "scout",
    }
    context = build_s22_write_context(
        arguments, context_source=context_source, include_runtime_provenance=True)
    assert context["model"] == "claude-haiku-5-5"
    assert context["model_source"] == "harness_reported"
    assert context["runtime_provenance"]["model"]["reporting_channel"] == "host_hook_payload"
    assert context["execution_scope"] == "subagent"
    assert context["subagent_type"] == "scout"


def test_store_and_note_handlers_ask_for_runtime_provenance():
    import inspect

    from src.mcp_handlers.knowledge import mutation_helpers

    for fn in (mutation_helpers._capture_store_provenance,
               mutation_helpers._capture_note_provenance):
        assert "include_runtime_provenance=True" in inspect.getsource(fn), fn.__name__


def test_load_writer_facts_batches_and_fails_soft(monkeypatch):
    calls = []

    class _DB:
        async def get_identities_batch(self, ids):
            calls.append(list(ids))
            return {
                "a": SimpleNamespace(metadata={"model_type": "codex", "purpose": "review"}),
                "b": None,
                "c": SimpleNamespace(metadata={}),
            }

    import src.db as db_module

    monkeypatch.setattr(db_module, "get_db", lambda: _DB())
    facts = asyncio.run(load_writer_facts(["b", "a", "a", None, "c"]))
    assert calls == [["a", "b", "c"]]
    assert facts == {"a": {"model": "codex", "purpose": "review"}}

    class _Broken:
        async def get_identities_batch(self, ids):
            raise RuntimeError("pool exhausted")

    monkeypatch.setattr(db_module, "get_db", lambda: _Broken())
    assert asyncio.run(load_writer_facts(["a"])) == {}
    assert asyncio.run(load_writer_facts([])) == {}


def test_bounded_lookup_returns_nothing_once_the_budget_is_spent(monkeypatch):
    import time

    from src.mcp_handlers.knowledge import search_helpers

    async def _never(ids):  # pragma: no cover - must not be awaited
        raise AssertionError("lookup ran with no budget left")

    monkeypatch.setattr(search_helpers, "load_writer_facts", _never)
    assert asyncio.run(search_helpers._bounded_writer_facts(["a"], time.monotonic())) == {}


def test_serialized_result_carries_the_writer_line():
    from unittest.mock import AsyncMock

    from src.knowledge_graph import DiscoveryNode
    from src.mcp_handlers.knowledge.handlers import (
        _KnowledgeSearchState,
        _parse_knowledge_search_request,
        _serialize_search_discoveries,
    )

    state = _KnowledgeSearchState(
        request=_parse_knowledge_search_request({"query": "finding"}), graph=AsyncMock())
    state.results = [
        DiscoveryNode(id="d1", agent_id="a", type="insight", summary="a finding",
                      provenance=_prov("claude_code")),
        DiscoveryNode(id="d2", agent_id="z", type="insight", summary="no facts",
                      provenance={"writer_label_at_write": "plain"}),
    ]
    first, second = _serialize_search_discoveries(
        state, include_details=False,
        writer_facts={"a": {"model": "claude-opus-5-5", "purpose": "review"}})
    assert first["by"] == "claude-cirwel#621308ab"
    assert first["writer"] == "claude-code · claude-opus-5-5 · review"
    assert list(first)[:2] == ["by", "writer"]
    assert second["by"] == "plain" and "writer" not in second


def test_lean_digest_shows_label_writer_and_identity():
    payload = {
        "success": True,
        "results": [{
            "id": "d1", "summary": "what was found", "type": "insight", "status": "open",
            "by": "claude-cirwel#621308ab",
            "writer": "claude-code · claude-opus-5-5 · review",
            "_agent_id": "621308ab-0000-4000-8000-000000000000",
        }],
        "total_count": 1,
    }
    env = build_experience_envelope("search_shared_memory", "knowledge", payload)
    first = env["memory_suggestions"][0]
    assert first["by"] == "claude-cirwel#621308ab"
    assert first["writer"] == "claude-code · claude-opus-5-5 · review"
    assert first["agent_id"] == "621308ab-0000-4000-8000-000000000000"
    assert "digest_attribution_omitted" not in env


def test_overlong_writer_value_is_not_shown_as_a_writer_line():
    payload = {
        "success": True,
        "results": [{"id": "d1", "summary": "s", "by": "x", "writer": "w" * 200}],
        "total_count": 1,
    }
    env = build_experience_envelope("search_shared_memory", "knowledge", payload)
    assert "writer" not in env["memory_suggestions"][0]
    json.dumps(env)


def test_more_results_rows_name_their_writer_with_a_bounded_label():
    rows = [
        {"id": f"d{i}", "summary": f"finding {i}", "type": "note", "status": "open",
         "by": ("very-long-claimed-label-" * 4) if i == 4 else f"writer-{i}",
         "_agent_id": f"{i:08d}-0000-4000-8000-000000000000"}
        for i in range(8)
    ]
    env = build_experience_envelope(
        "search_shared_memory", "knowledge", {"success": True, "results": rows, "total_count": 8})
    more = env["more_results"]
    assert more[0]["by"] == "writer-3"
    long_row = more[1]
    assert len(long_row["by"]) == _SEARCH_MORE_BY_CHARS and long_row["by"].endswith("…")
    assert all("agent_id" not in row and "writer" not in row for row in more)


def test_batch_rows_carry_the_calls_write_provenance():
    """Review on #3454: a batch store captured no write context at all, so its
    rows lost the creation model and the subagent marker. Each row now gets the
    call's own capture, which wins over provenance an item supplies."""
    from src.mcp_handlers.knowledge import mutation_helpers as mh

    call = {
        "writer_label_at_write": "claude-cirwel#621308ab",
        "s22_context": {"harness_type": "claude_code", "model": "claude-haiku-5-5",
                        "execution_scope": "subagent", "subagent_type": "scout"},
    }
    item = {"discovery_type": "note", "summary": "s",
            "provenance": {"s22_context": {"model": "forged", "comparison_key": "k1",
                                           "task_label": "t1"}, "note": "kept"}}
    prepared = mh._prepare_batch_discovery(item, 0, "agent-a", mh._BatchStoreResult(), call)
    provenance = prepared.discovery.provenance
    assert provenance["s22_context"]["model"] == "claude-haiku-5-5"
    assert provenance["s22_context"]["execution_scope"] == "subagent"
    assert provenance["writer_label_at_write"] == "claude-cirwel#621308ab"
    assert provenance["note"] == "kept"
    # Item S22 fields the call does not name survive the merge.
    assert provenance["s22_context"]["comparison_key"] == "k1"
    assert provenance["s22_context"]["task_label"] == "t1"
    assert provenance["source"] == "explicit_store"
    assert compose_writer_line(provenance, {"model": "claude-opus-5-5"}) == (
        "claude-code · subagent:scout · claude-haiku-5-5")
    # Without a capture, an item keeps what it supplied.
    bare = mh._prepare_batch_discovery(
        {"discovery_type": "note", "summary": "s"}, 1, "agent-a", mh._BatchStoreResult())
    assert bare.discovery.provenance["source"] == "explicit_store"


def test_batch_handler_captures_provenance_once_for_the_call():
    import inspect

    from src.mcp_handlers.knowledge import mutation_helpers as mh

    source = inspect.getsource(mh._handle_store_knowledge_graph_batch)
    assert "_capture_store_provenance(arguments, agent_id)" in source


def test_a_recorded_model_too_long_to_show_is_omitted_not_replaced():
    """Review on #3454: a valid long write-time model must not display as the
    identity's model."""
    long_model = "provider/" + "m" * 48
    row = {"s22_context": {"harness_type": "codex", "model": long_model}}
    assert compose_writer_line(row, {"model": "gpt-6-terra"}) == "codex"


def test_a_batch_item_cannot_supply_attribution_the_call_left_empty():
    """Review on #3454: with no runtime model on the call, an item's own
    s22_context.model (or writer label, scope) must not become the row's."""
    from src.mcp_handlers.knowledge import mutation_helpers as mh

    call = {"writer_label_at_write": "claude-cirwel#621308ab",
            "s22_context": {"harness_type": "claude_code"}}
    item = {"discovery_type": "note", "summary": "s", "provenance": {
        "writer_label_at_write": "someone-else",
        "s22_context": {"model": "forged", "execution_scope": "subagent",
                        "harness_type": "codex", "comparison_key": "k1"}}}
    provenance = mh._prepare_batch_discovery(
        item, 0, "agent-a", mh._BatchStoreResult(), call).discovery.provenance
    context = provenance["s22_context"]
    assert "model" not in context and "execution_scope" not in context
    assert context["harness_type"] == "claude_code"
    assert context["comparison_key"] == "k1"
    assert provenance["writer_label_at_write"] == "claude-cirwel#621308ab"
    # With no capture at all, an item still cannot claim attribution.
    bare = mh._prepare_batch_discovery(item, 1, "agent-a", mh._BatchStoreResult())
    assert "model" not in bare.discovery.provenance["s22_context"]
    assert "writer_label_at_write" not in bare.discovery.provenance


@pytest.mark.parametrize("placeholder", ["unknown", "unavailable", "None", "null"])
def test_a_placeholder_row_model_falls_back_to_the_identity(placeholder):
    row = {"s22_context": {"harness_type": "codex", "model": placeholder}}
    assert compose_writer_line(row, {"model": "gpt-6-terra"}) == "codex · gpt-6-terra"


@pytest.mark.parametrize("placeholder", ["unknown", "unavailable", "none", "null"])
def test_placeholder_purpose_is_left_out(placeholder):
    assert "purpose" not in writer_facts_from_identity({"purpose": placeholder})
