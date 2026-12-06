"""Server-side provenance validation for the ``operator-decision`` KG tag.

``operator-decision`` rows represent constraints, policies, or named option
selections stated in the operator's own words (KG ruling
``2026-11-29T03:50:59.081581+00:00``). Delegated execution go-aheads
(``"proceed"``, ``"proceed best"``, ``"lgtm"``) and unquoted agent summaries
belong under ``agent-advisory``.

Every knowledge write surface enforces this boundary:
- ``store_finding`` / ``knowledge(action="store")`` (single and batch)
- ``update_finding`` / ``knowledge(action="update")``
- ``leave_note`` / ``knowledge(action="note")``
- ``promote_memory_claim`` / ``knowledge(action="promote")``
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.knowledge_graph import DiscoveryNode
from src.mcp_handlers.consolidated import handle_knowledge
from src.mcp_handlers.knowledge import handlers as kg_handlers
from src.mcp_handlers.knowledge.limits import MAX_DETAILS_LEN
from src.mcp_handlers.knowledge.validation_helpers import (
    _invalid_operator_decision_tag,
)
from tests.helpers import parse_result


def _stored(**overrides) -> DiscoveryNode:
    fields = dict(
        id="disc-1",
        agent_id="agent-1",
        type="architectural_decision",
        summary="Prior finding",
        details="",
        tags=[],
        status="open",
        severity="low",
    )
    fields.update(overrides)
    return DiscoveryNode(**fields)


@pytest.fixture
def handler_env():
    server = MagicMock()
    server.agent_metadata = {}
    server.monitors = {}
    with (
        patch("src.mcp_handlers.context.get_context_agent_id", return_value=None),
        patch("src.mcp_handlers.shared.get_mcp_server", return_value=server),
        patch("src.mcp_handlers.knowledge.handlers.mcp_server", server),
        patch("src.mcp_handlers.knowledge.mutation_helpers.mcp_server", server),
        patch("src.mcp_handlers.knowledge.handlers.record_ms"),
        patch(
            "src.mcp_handlers.knowledge.mutation_helpers._broadcast_knowledge_write",
            AsyncMock(),
        ),
        patch(
            "src.mcp_handlers.knowledge.mutation_helpers._build_s7_provenance_chain_with_fallback",
            AsyncMock(return_value=None),
        ),
    ):
        yield server


class TestInvalidOperatorDecisionTagHelper:
    def test_ignores_other_tags_and_empty_tag_lists(self):
        assert _invalid_operator_decision_tag(None, "", "s", "x") is None
        assert _invalid_operator_decision_tag([], "", "s", "x") is None
        assert (
            _invalid_operator_decision_tag(
                ["agent-advisory", "needs-operator-decision", "decision"],
                "",
                "s",
                "x",
            )
            is None
        )
        assert _invalid_operator_decision_tag([object()], "", "s", "x") is None

    @pytest.mark.parametrize(
        "raw_tags",
        [
            ["operator-decision"],
            ["Operator Decision"],
            ["operator_decision"],
            "architecture, operator-decision",
        ],
    )
    def test_triggers_on_normalized_operator_decision_variants(self, raw_tags):
        result = _invalid_operator_decision_tag(
            raw_tags, "", "Summary", "Nothing was stored."
        )
        assert result is not None
        message, action = result
        assert "details is empty" in message
        assert message.endswith("Nothing was stored.")
        assert "agent-advisory" in action

    def test_rejects_missing_or_unquoted_details_including_contractions(self):
        prose_with_contractions = (
            "The agent's recommendation doesn't alter schemas and the "
            "reviewers' comments weren't blocking."
        )
        result = _invalid_operator_decision_tag(
            ["operator-decision"],
            prose_with_contractions,
            "Summary",
            "Nothing was stored.",
        )
        assert result is not None
        message, action = result
        assert "quoted span" in message
        assert "agent-advisory" in action

    @pytest.mark.parametrize(
        ("details", "summary"),
        [
            (
                'Operator replied "proceed best" to the recommendation '
                '"freeze SH1 parameters indefinitely".',
                "Freeze SH1 parameters",
            ),
            (
                'Operator replied "proceed best".\n'
                "> freeze SH1 parameters indefinitely",
                "Freeze SH1 parameters",
            ),
            (
                'Asked "extract or integrate EISV?", recommendation put to '
                'the operator. Operator reply: "proceed best".',
                "EISV freeze",
            ),
            (
                "Operator approved ('proceed all', 2026-11-28).\n"
                '1. Keep CANONICAL_TAGLINE ("Accountability infrastructure for '
                'long-running AI agents").',
                "Surface framing",
            ),
            (
                'The agent recommended "freeze SH1 parameters indefinitely" '
                "and the operator agreed.",
                "Freeze SH1 parameters",
            ),
            (
                "Recommendation:\n"
                "> freeze SH1 parameters indefinitely\n"
                "operator_go_ahead: proceed",
                "Freeze SH1 parameters",
            ),
            (
                'Plan: "freeze SH1 parameters indefinitely".',
                'Operator approved ("proceed best"): freeze SH1',
            ),
            (
                'Operator ratified "freeze SH1 parameters indefinitely" '
                '("proceed best").',
                "Freeze SH1 parameters",
            ),
            (
                "Operator approved:\n"
                "> freeze SH1 parameters indefinitely\n"
                "operator_go_ahead: proceed best",
                "Freeze SH1 parameters",
            ),
            (
                'The question put to the operator: "extract or integrate EISV '
                'into core". Operator reply: "proceed best".',
                "EISV freeze",
            ),
            (
                'Operator replied to "freeze SH1 parameters indefinitely" '
                'with "proceed best".',
                "Freeze SH1 parameters",
            ),
            (
                'Operator answered "should we freeze SH1 parameters now?" '
                'with "yes".',
                "Freeze SH1 parameters",
            ),
            (
                'The agent picked option "freeze SH1 parameters indefinitely"; '
                "operator_go_ahead: proceed",
                "Freeze SH1 parameters",
            ),
            (
                'Operator answered "should we freeze SH1 parameters now?" '
                'and said "yes".',
                "Freeze SH1 parameters",
            ),
            (
                'The dialog\'s pre-selected option: "freeze SH1 parameters '
                'indefinitely". operator_go_ahead: proceed',
                "Freeze SH1 parameters",
            ),
            (
                'Operator answered "should we freeze SH1 parameters now?". '
                "operator_go_ahead: proceed",
                "Freeze SH1 parameters",
            ),
            (
                'Operator answered "should we freeze SH1 parameters now?". '
                'Reply: "yes".',
                "Freeze SH1 parameters",
            ),
            (
                'Operator selected the named option "proceed".',
                "Selection",
            ),
        ],
    )
    def test_rejects_terse_go_ahead_paired_with_agent_recommendation_quote(
        self, details, summary
    ):
        result = _invalid_operator_decision_tag(
            ["operator-decision"], details, summary, "Nothing was stored."
        )
        assert result is not None
        message, action = result
        assert "agent-advisory" in message or "quoted span" in message
        assert "agent-advisory" in action

    def test_rejects_code_fences_single_token_quotes_and_under_length_quotes(self):
        fenced_only = (
            'Updated config:\n```python\nPOLICY = "agents can land governance PRs"\n```'
        )
        assert (
            _invalid_operator_decision_tag(
                ["operator-decision"], fenced_only, "s", "Nothing was stored."
            )
            is not None
        )
        single_token = 'Touched "src/mcp_handlers/knowledge/validation_helpers.py" only.'
        assert (
            _invalid_operator_decision_tag(
                ["operator-decision"], single_token, "s", "Nothing was stored."
            )
            is not None
        )
        too_short = 'Operator selected "Option A" for this task.'
        assert (
            _invalid_operator_decision_tag(
                ["operator-decision"], too_short, "s", "Nothing was stored."
            )
            is not None
        )

    @pytest.mark.parametrize(
        "quote_text",
        [
            '"proceed"',
            '"proceed best"',
            '"proceed all"',
            '"proceed best."',
            '"proceed best for the federation"',
            "\"proceed best for federation's future\"",
            '"yes"',
            '"ok"',
            '"okay"',
            '"approved"',
            '"go ahead"',
            '"lgtm"',
            '"do it"',
            '"sounds good"',
            '"sounds good."',
            '"ship it"',
            '"yes, proceed"',
            '"sounds good, go ahead!"',
            "'looks good to me'",
            "\n> proceed best",
        ],
    )
    def test_rejects_terse_go_ahead_and_delegation_quotes(self, quote_text):
        details = f"Recommendation ratified by operator reply: {quote_text}"
        result = _invalid_operator_decision_tag(
            ["operator-decision"], details, "Summary", "Nothing was stored."
        )
        assert result is not None
        message, action = result
        assert "terse go-ahead or delegation quote" in message
        assert "agent-advisory" in message
        assert "revisit triggers" in action

    @pytest.mark.parametrize(
        "details",
        [
            'Operator ruled: "agents can land governance-sensitive PRs after green CI and two-family review"',
            "Operator stated: 'don't merge second_family_paths diffs with one reviewer family'",
            "Retired under kill clause ('retire the bounty lane').",
            "Selected option: \u201cQuiet everywhere\u201d across hosts.",
            "Selected option: \u2018Auto bump lane (Recommended)\u2019.",
            'Selected named option "Best-effort, ship it (Recommended)".',
            'Selected named option "Yes, standing (Recommended)".',
            'Operator selected the named option "PostgreSQL".',
            'Operator selected the named option "Go".',
            'Operator selected the named option "S3".',
            'Operator selected the named option "C++".',
            'Operator selected "Go" with "S3" for object storage.',
            'Operator chose "PostgreSQL" over SQLite.',
            'Selected: "PostgreSQL"',
            '- **Selected option:** "PostgreSQL"',
            (
                'Operator answered: "keep session start context quiet everywhere". '
                'Reply: "proceed".'
            ),
            (
                'Operator replied "keep session start context quiet everywhere" '
                'and added "thanks".'
            ),
            (
                'Operator replied "keep SH1 frozen until the audit lands", '
                'then "thanks".'
            ),
            (
                'The agent asked, through a choice dialog: "a job checks the PR '
                'queue every 5 minutes". The operator selected the named option '
                '"Yes, standing (Recommended)".'
            ),
            (
                'Operator\'s words, after authorizing one cycle ("i authorize"): '
                '"also i shouldnt have to authorize, can you unrestrict?"'
            ),
            (
                "Operator guidance:\n"
                "> if subscriptions lapse and a second reviewer family is unavailable, "
                "second_family_paths diffs WAIT"
            ),
            (
                "Operator policy:\n"
                "> keep PostgreSQL FTS canonical\n"
                "> and gate optional graph projections behind config"
            ),
        ],
    )
    def test_accepts_substantive_operator_quotes_and_blockquotes(self, details):
        assert (
            _invalid_operator_decision_tag(
                ["operator-decision"], details, "Summary", "Nothing was stored."
            )
            is None
        )


class TestStoreOperatorDecisionGuard:
    @pytest.mark.asyncio
    async def test_store_refuses_empty_details_before_opening_graph(self, handler_env):
        opened = AsyncMock()
        with (
            patch("src.mcp_handlers.knowledge.handlers.get_knowledge_graph", opened),
            patch("src.mcp_handlers.knowledge.mutation_helpers.get_knowledge_graph", opened),
        ):
            data = parse_result(
                await kg_handlers.handle_store_knowledge_graph(
                    {
                        "summary": 'Operator decision: "agents can land governance PRs"',
                        "discovery_type": "architectural_decision",
                        "tags": ["operator-decision"],
                    }
                )
            )
        assert data["success"] is False
        assert data["error_code"] == "INVALID_PARAM"
        assert "details is empty" in data["error"]
        assert "agent-advisory" in data["recovery"]["action"]
        opened.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_store_refuses_terse_proceed_best_quote(self, handler_env):
        opened = AsyncMock()
        with (
            patch("src.mcp_handlers.knowledge.handlers.get_knowledge_graph", opened),
            patch("src.mcp_handlers.knowledge.mutation_helpers.get_knowledge_graph", opened),
        ):
            data = parse_result(
                await handle_knowledge(
                    {
                        "action": "store",
                        "summary": "Freeze SH1 parameters indefinitely",
                        "content": 'Operator reply: "proceed best" on the recommendation.',
                        "discovery_type": "architectural_decision",
                        "tags": ["operator-decision"],
                    }
                )
            )
        assert data["success"] is False
        assert data["error_code"] == "INVALID_PARAM"
        assert "proceed best" in data["error"]
        assert "agent-advisory" in data["error"]
        opened.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_store_refuses_quote_past_details_truncation_limit(self, handler_env):
        opened = AsyncMock()
        padded = (
            "x" * (MAX_DETAILS_LEN + 50)
            + ' "agents can land governance-sensitive PRs after green CI"'
        )
        with (
            patch("src.mcp_handlers.knowledge.handlers.get_knowledge_graph", opened),
            patch("src.mcp_handlers.knowledge.mutation_helpers.get_knowledge_graph", opened),
        ):
            data = parse_result(
                await kg_handlers.handle_store_knowledge_graph(
                    {
                        "summary": "Ruling",
                        "details": padded,
                        "discovery_type": "architectural_decision",
                        "tags": ["operator-decision"],
                    }
                )
            )
        assert data["success"] is False
        assert data["error_code"] == "INVALID_PARAM"
        opened.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_store_accepts_substantive_quote_via_content_alias(self, handler_env):
        graph = AsyncMock()
        graph.find_similar = AsyncMock(return_value=[])
        with (
            patch(
                "src.mcp_handlers.knowledge.handlers.get_knowledge_graph",
                AsyncMock(return_value=graph),
            ),
            patch(
                "src.mcp_handlers.knowledge.mutation_helpers.get_knowledge_graph",
                AsyncMock(return_value=graph),
            ),
        ):
            data = parse_result(
                await handle_knowledge(
                    {
                        "action": "store",
                        "summary": "Governance-sensitive PR landing policy",
                        "content": (
                            'Operator stated: "agents can land governance-sensitive '
                            'PRs after green CI and two-family review"'
                        ),
                        "discovery_type": "architectural_decision",
                        "tags": ["operator-decision", "governance"],
                    }
                )
            )
        assert data["success"] is True
        graph.add_discovery.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_batch_store_isolates_invalid_operator_decision_item(self, handler_env):
        graph = AsyncMock()
        graph.find_similar = AsyncMock(return_value=[])
        with (
            patch(
                "src.mcp_handlers.knowledge.handlers.get_knowledge_graph",
                AsyncMock(return_value=graph),
            ),
            patch(
                "src.mcp_handlers.knowledge.mutation_helpers.get_knowledge_graph",
                AsyncMock(return_value=graph),
            ),
        ):
            data = parse_result(
                await kg_handlers.handle_store_knowledge_graph(
                    {
                        "discoveries": [
                            {
                                "summary": "Delegated advisory",
                                "details": 'Operator replied "proceed best"; revisit in 30d.',
                                "discovery_type": "architectural_decision",
                                "tags": ["agent-advisory"],
                            },
                            {
                                "summary": "Misclassified go-ahead",
                                "details": 'Operator replied "proceed best".',
                                "discovery_type": "architectural_decision",
                                "tags": ["operator-decision"],
                            },
                            {
                                "summary": "Quoted operator policy",
                                "details": (
                                    "> if subscriptions lapse and a second reviewer family "
                                    "is unavailable, second_family_paths diffs WAIT"
                                ),
                                "discovery_type": "architectural_decision",
                                "tags": ["operator-decision"],
                            },
                        ]
                    }
                )
            )
        assert data["success_count"] == 2
        assert data["error_count"] == 1
        assert "Discovery 1:" in data["errors"][0]
        assert "It was not stored." in data["errors"][0]
        assert graph.add_discovery.await_count == 2


class TestNoteAndPromoteOperatorDecisionGuard:
    @pytest.mark.asyncio
    async def test_leave_note_refuses_short_operator_decision_note(self, handler_env):
        opened = AsyncMock()
        with (
            patch("src.mcp_handlers.knowledge.handlers.get_knowledge_graph", opened),
            patch("src.mcp_handlers.knowledge.mutation_helpers.get_knowledge_graph", opened),
        ):
            data = parse_result(
                await kg_handlers.handle_leave_note(
                    {
                        "content": 'Operator said "proceed"',
                        "tags": ["operator-decision"],
                    }
                )
            )
        assert data["success"] is False
        assert data["error_code"] == "INVALID_PARAM"
        assert "store_finding" in data["recovery"]["action"]
        opened.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_promote_memory_claim_enforces_operator_decision_quote(self):
        source = DiscoveryNode(
            id="memory-1",
            agent_id="agent-a",
            type="insight",
            summary="claim",
            tags=["source-external-memory"],
        )
        evidence = DiscoveryNode(
            id="evidence-1",
            agent_id="agent-a",
            type="insight",
            summary="check",
        )
        graph = AsyncMock()
        graph.get_discovery = AsyncMock(
            side_effect=lambda did: {"memory-1": source, "evidence-1": evidence}.get(did)
        )
        base_args = {
            "discovery_id": "memory-1",
            "evidence_ids": ["evidence-1"],
            "summary": "Promoted policy",
            "verification_basis": "Transcript verified.",
            "decision_standard": "Direct quote verified.",
            "tags": ["operator-decision"],
        }
        with (
            patch("src.mcp_handlers.context.get_context_resolved_agent_id", return_value="agent-a"),
            patch(
                "src.mcp_handlers.knowledge.mutation_helpers.require_registered_agent",
                return_value=("agent-a", None),
            ),
            patch("src.mcp_handlers.support.agent_auth.verify_agent_ownership", return_value=True),
            patch("src.mcp_handlers.utils.check_agent_can_operate", return_value=None),
            patch(
                "src.mcp_handlers.knowledge.mutation_helpers.get_knowledge_graph",
                AsyncMock(return_value=graph),
            ),
            patch(
                "src.mcp_handlers.knowledge.mutation_helpers._capture_store_provenance",
                AsyncMock(return_value=({"source": "explicit_store"}, None)),
            ),
            patch("src.mcp_handlers.knowledge.mutation_helpers._broadcast_knowledge_write", AsyncMock()),
        ):
            refused = parse_result(
                await kg_handlers.handle_promote_memory_claim(
                    {**base_args, "details": 'Operator replied "lgtm".'}
                )
            )
            accepted = parse_result(
                await kg_handlers.handle_promote_memory_claim(
                    {
                        **base_args,
                        "details": 'Operator stated: "keep session start context quiet everywhere"',
                    }
                )
            )

        assert refused["success"] is False
        assert refused["error_code"] == "INVALID_PARAM"
        assert accepted["success"] is True
        graph.add_discovery.assert_awaited_once()


class TestUpdateOperatorDecisionGuard:
    async def _run_update(self, arguments: dict, stored: DiscoveryNode):
        graph = AsyncMock()
        graph.get_discovery = AsyncMock(return_value=stored)
        graph.update_discovery = AsyncMock(return_value=True)
        with (
            patch(
                "src.mcp_handlers.knowledge.handlers.get_knowledge_graph",
                AsyncMock(return_value=graph),
            ),
            patch(
                "src.mcp_handlers.context.get_context_resolved_agent_id",
                return_value=stored.agent_id,
            ),
        ):
            data = parse_result(
                await handle_knowledge({"action": "update", **arguments})
            )
        return data, graph

    @pytest.mark.asyncio
    async def test_update_with_tags_and_unquoted_details_fails_before_opening_graph(
        self, handler_env
    ):
        opened = AsyncMock()
        with patch("src.mcp_handlers.knowledge.handlers.get_knowledge_graph", opened):
            data = parse_result(
                await kg_handlers.handle_update_discovery_status_graph(
                    {
                        "discovery_id": "disc-1",
                        "tags": ["operator-decision"],
                        "details": "Paraphrased summary with no operator quote.",
                    }
                )
            )
        assert data["success"] is False
        assert data["error_code"] == "INVALID_PARAM"
        assert "Nothing was changed." in data["error"]
        opened.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_tag_only_update_adding_operator_decision_to_unquoted_row_is_refused(
        self, handler_env
    ):
        stored = _stored(
            tags=["architecture"],
            details="Agent recommendation approved without verbatim operator quote.",
        )
        data, graph = await self._run_update(
            {
                "agent_id": "agent-1",
                "discovery_id": "disc-1",
                "tags": ["architecture", "operator-decision"],
            },
            stored,
        )
        assert data["success"] is False
        assert data["error_code"] == "INVALID_PARAM"
        graph.update_discovery.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_tag_only_update_adding_operator_decision_to_quoted_row_succeeds(
        self, handler_env
    ):
        stored = _stored(
            tags=["architecture"],
            details=(
                'Operator stated: "agents can land governance-sensitive PRs '
                'after green CI and two-family review"'
            ),
        )
        data, graph = await self._run_update(
            {
                "agent_id": "agent-1",
                "discovery_id": "disc-1",
                "tags": ["architecture", "operator-decision"],
            },
            stored,
        )
        assert data["success"] is True
        graph.update_discovery.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_replacing_details_without_quote_on_existing_operator_decision_is_refused(
        self, handler_env
    ):
        stored = _stored(
            tags=["operator-decision"],
            details='Operator stated: "keep session start context quiet everywhere"',
        )
        data, graph = await self._run_update(
            {
                "agent_id": "agent-1",
                "discovery_id": "disc-1",
                "details": "Rewritten without the operator quote.",
            },
            stored,
        )
        assert data["success"] is False
        assert data["error_code"] == "INVALID_PARAM"
        graph.update_discovery.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_status_closure_and_reclassification_on_legacy_unquoted_row_succeed(
        self, handler_env
    ):
        legacy = _stored(
            tags=["operator-decision", "decision"],
            details="Legacy unquoted row predating write-time guard.",
        )
        resolved_data, resolved_graph = await self._run_update(
            {
                "agent_id": "agent-1",
                "discovery_id": "disc-1",
                "status": "resolved",
                "closure_class": "obsolete",
                "resolution_notes": "Superseded by agent-advisory entry.",
            },
            legacy,
        )
        assert resolved_data["success"] is True
        resolved_graph.update_discovery.assert_awaited_once()

        housekeeping_data, housekeeping_graph = await self._run_update(
            {
                "agent_id": "agent-1",
                "discovery_id": "disc-1",
                "tags": ["operator-decision", "ephemeral"],
            },
            legacy,
        )
        assert housekeeping_data["success"] is True
        housekeeping_graph.update_discovery.assert_awaited_once()

        retagged_data, retagged_graph = await self._run_update(
            {
                "agent_id": "agent-1",
                "discovery_id": "disc-1",
                "tags": ["agent-advisory"],
            },
            legacy,
        )
        assert retagged_data["success"] is True
        retagged_graph.update_discovery.assert_awaited_once()
