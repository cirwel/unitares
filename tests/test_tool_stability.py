"""
Tests for src/mcp_handlers/tool_stability.py - Tool stability and alias system.

All functions are pure. Tests data classes, alias resolution, stability tiers.
"""

import pytest
import sys
from pathlib import Path
from datetime import datetime

project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

from src.mcp_handlers.tool_stability import (
    ToolStability,
    ToolAlias,
    ToolLifecycle,
    _TOOL_ALIASES,
    _TOOL_STABILITY,
    resolve_tool_alias,
    get_tool_stability,
    list_all_aliases,
)


# ============================================================================
# ToolStability Enum
# ============================================================================

class TestToolStabilityEnum:

    def test_values(self):
        assert ToolStability.STABLE.value == "stable"
        assert ToolStability.BETA.value == "beta"
        assert ToolStability.EXPERIMENTAL.value == "experimental"


# ============================================================================
# ToolAlias Dataclass
# ============================================================================

class TestToolAlias:

    def test_creation(self):
        alias = ToolAlias(old_name="old", new_name="new", reason="renamed")
        assert alias.old_name == "old"
        assert alias.new_name == "new"
        assert alias.reason == "renamed"

    def test_optional_fields(self):
        alias = ToolAlias(old_name="old", new_name="new", reason="deprecated",
                          deprecated_since=datetime(2026, 1, 1),
                          migration_note="Use new_tool",
                          inject_action="get")
        assert alias.deprecated_since == datetime(2026, 1, 1)
        assert alias.migration_note == "Use new_tool"
        assert alias.inject_action == "get"


# ============================================================================
# ToolLifecycle Dataclass
# ============================================================================

class TestToolLifecycle:

    def test_creation(self):
        lc = ToolLifecycle(name="test_tool", stability=ToolStability.STABLE, created_at=datetime.now())
        assert lc.name == "test_tool"
        assert lc.aliases == []  # post_init sets empty list

    def test_with_aliases(self):
        lc = ToolLifecycle(name="test", stability=ToolStability.BETA,
                           created_at=datetime.now(), aliases=["old1", "old2"])
        assert lc.aliases == ["old1", "old2"]


# ============================================================================
# resolve_tool_alias
# ============================================================================

class TestResolveToolAlias:

    def test_known_alias(self):
        name, alias = resolve_tool_alias("check_working_state")
        assert name == "get_governance_metrics"
        assert alias is not None
        assert alias.old_name == "check_working_state"

    def test_removed_guess_aliases_no_longer_resolve(self):
        """The 2026-09-28 cut: guessed names are unknown tools, not redirects."""
        for removed in ("status", "start", "login", "checkin", "log", "update",
                        "hello", "bind_identity", "get_agent_api_key",
                        "reply_to_question"):
            name, alias = resolve_tool_alias(removed)
            assert (name, alias) == (removed, None), removed

    def test_not_an_alias(self):
        name, alias = resolve_tool_alias("process_agent_update")
        assert name == "process_agent_update"
        assert alias is None

    def test_start_session_alias(self):
        # Promoted: start_session is the canonical registration, not an alias.
        name, alias = resolve_tool_alias("start_session")
        assert name == "start_session"
        assert alias is None

    def test_sync_state_alias(self):
        name, alias = resolve_tool_alias("sync_state")
        assert name == "process_agent_update"
        assert alias.reason == "intuitive_alias"

    def test_checkin_alias_carries_complexity_normalizer(self):
        """The check-in alias normalizes complexity; the canonical tool stays strict."""
        _, alias = resolve_tool_alias("sync_state")
        assert alias.param_normalizer is not None

    def test_normalizers_are_limited_to_declared_friendly_aliases(self):
        """Canonical tools stay strict; only declared workflow aliases shape."""
        normalized_aliases = {
            name
            for name, alias in _TOOL_ALIASES.items()
            if alias.param_normalizer is not None
        }
        assert normalized_aliases == {
            "sync_state",
            "search_shared_memory",
        }

    def test_the_legacy_router_aliases_are_gone(self):
        """37 of the 38 pre-consolidation names went on 2026-09-28; call the router."""
        for removed in ("list_agents", "archive_agent", "store_knowledge_graph",
                        "submit_thesis", "get_connection_status", "check_calibration"):
            assert resolve_tool_alias(removed) == (removed, None), removed

    def test_get_server_info_is_kept_for_the_wave3a_route(self):
        """The Wave 3a BEAM route is keyed on this name; see tool_stability."""
        name, alias = resolve_tool_alias("get_server_info")
        assert (name, alias.inject_action, alias.operation) == ("admin", "server_info", "read")


# ============================================================================
# Agent-experience aliases (Jun 2026)
# ============================================================================

class TestAgentExperienceAliases:
    """Task-verb aliases for the core agent workflow. Pins the full
    six-alias map so a rename or removal fails here, not in an agent
    session."""

    @pytest.mark.parametrize("friendly,canonical,inject_action", [
        ("sync_state", "process_agent_update", None),
        ("check_working_state", "get_governance_metrics", None),
        ("search_shared_memory", "knowledge", "search"),
        ("record_result", "outcome_event", None),
        ("request_review", "dialectic", "request"),
    ])
    def test_resolution(self, friendly, canonical, inject_action):
        name, alias = resolve_tool_alias(friendly)
        assert name == canonical
        assert alias is not None
        assert alias.reason == "intuitive_alias"
        assert alias.inject_action == inject_action

    def test_experience_alias_map_is_the_flagged_set(self):
        """experience_alias_map() is the single source the discoverability
        surfaces key off — it must be exactly the experience-flagged
        aliases, mapped to their canonical tool."""
        from src.mcp_handlers.tool_stability import experience_alias_map

        mapping = experience_alias_map()
        assert mapping == {
            "start_session": "start_session",
            "sync_state": "process_agent_update",
            "check_working_state": "get_governance_metrics",
            "search_shared_memory": "knowledge",
            # The knowledge write actions got their own names 2026-08-11: the
            # router is not reachable for a caller that matches on the domain
            # noun, because search_shared_memory absorbs the intent first.
            "store_finding": "knowledge",
            "update_finding": "knowledge",
            "record_result": "outcome_event",
            "request_review": "dialectic",
        }
        from src.tool_meta import TOOL_META

        assert set(mapping) == (
            {n for n, a in _TOOL_ALIASES.items() if a.experience}
            | {m.name for m in TOOL_META if m.experience}
        )


# ============================================================================
# get_tool_stability
# ============================================================================

class TestGetToolStability:

    def test_stable_tool(self):
        assert get_tool_stability("identity") == ToolStability.STABLE

    def test_beta_tool(self):
        assert get_tool_stability("dialectic") == ToolStability.BETA

    def test_experimental_tool(self):
        assert get_tool_stability("simulate_update") == ToolStability.EXPERIMENTAL

    def test_unknown_tool_default(self):
        assert get_tool_stability("totally_unknown") == ToolStability.BETA


# ============================================================================
# list_all_aliases
# ============================================================================

class TestListAllAliases:

    def test_returns_dict(self):
        result = list_all_aliases()
        assert isinstance(result, dict)
        assert len(result) > 0

    def test_returns_copy(self):
        result = list_all_aliases()
        result["test_inject"] = "bad"
        assert "test_inject" not in _TOOL_ALIASES


# ============================================================================
# Alias registry sanity
# ============================================================================

class TestAliasRegistrySanity:

    def test_all_aliases_have_required_fields(self):
        for name, alias in _TOOL_ALIASES.items():
            assert alias.old_name == name
            assert alias.new_name
            assert alias.reason in ("renamed", "consolidated", "deprecated", "intuitive_alias")

    def test_inject_action_set_for_consolidated(self):
        """Every consolidated alias injects the router action it stands for."""
        # The exemptions (identity and knowledge-variant aliases with no
        # action) went with those aliases on 2026-09-28.
        for name, alias in _TOOL_ALIASES.items():
            if alias.reason == "consolidated":
                assert alias.inject_action is not None, f"Consolidated alias '{name}' missing inject_action"
