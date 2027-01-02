"""
Tests for src/tool_modes.py - Tool mode filtering and classification.

Tests mode sets, get_tools_for_mode(), should_include_tool(), and constants.
Pure data + function tests, no external dependencies.
"""

import pytest
import sys
from pathlib import Path
from unittest.mock import patch

# Add project root to path
project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

from src.tool_modes import (
    TOOL_MODE,
    PROGRESSIVE_MODE_TOOLS,
    MINIMAL_MODE_TOOLS,
    STANDARD_MODE_TOOLS,
    LITE_MODE_TOOLS,
    OPERATOR_READONLY_MODE_TOOLS,
    OPERATOR_RECOVERY_MODE_TOOLS,
    TOOL_TIERS,
    TOOL_OPERATIONS,
    TOOL_CATEGORIES,
    CLAUDE_DESKTOP_EXCLUDED_TOOLS,
    get_tools_for_mode,
    should_include_tool,
    is_claude_desktop_client,
    build_server_instructions,
)


# --- Mode Sets Tests ---


class TestUnifiedCatalog:
    @pytest.mark.parametrize(
        "mode",
        [
            "minimal",
            "standard",
            "lite",
            "full",
            "operator_readonly",
            "operator_recovery",
            "core",
            "unknown",
        ],
    )
    def test_legacy_modes_cannot_hide_capabilities(self, mode):
        from src.tool_modes import advertised_tool_names_full

        assert get_tools_for_mode(mode) == advertised_tool_names_full()
        for name in (
            "agent",
            "observe",
            "admin",
            "config",
            "list_tools",
            "dialectic",
            "self_recovery",
        ):
            assert should_include_tool(name, mode=mode)

    @pytest.mark.parametrize(
        "setting", [None, "minimal", "standard", "lite", "operator_readonly", "unknown"]
    )
    def test_environment_cannot_fragment_the_catalog(self, monkeypatch, setting):
        import importlib
        import src.tool_modes as module

        monkeypatch.delenv("UNITARES_TOOL_ADVERTISEMENT", raising=False)
        if setting is None:
            monkeypatch.delenv("GOVERNANCE_TOOL_MODE", raising=False)
        else:
            monkeypatch.setenv("GOVERNANCE_TOOL_MODE", setting)
        importlib.reload(module)
        assert module.TOOL_MODE == "progressive"
        assert module.get_tools_for_mode(module.TOOL_MODE) == (
            module.PROGRESSIVE_MODE_TOOLS & module.advertised_tool_names_full()
        )

    def test_new_environment_switches_between_progressive_and_full(self, monkeypatch):
        import importlib
        import src.tool_modes as module

        monkeypatch.setenv("UNITARES_TOOL_ADVERTISEMENT", "full")
        importlib.reload(module)
        assert module.TOOL_MODE == "full"
        assert module.get_tools_for_mode(module.TOOL_MODE) == module.advertised_tool_names_full()

        monkeypatch.setenv("UNITARES_TOOL_ADVERTISEMENT", "progressive")
        importlib.reload(module)
        assert module.TOOL_MODE == "progressive"

    def test_invalid_new_environment_fails_open_to_full(self, monkeypatch):
        import importlib
        import src.tool_modes as module

        monkeypatch.setenv("UNITARES_TOOL_ADVERTISEMENT", "typo")
        importlib.reload(module)
        assert module.TOOL_MODE == "full"
        monkeypatch.setenv("UNITARES_TOOL_ADVERTISEMENT", "progressive")
        importlib.reload(module)

    def test_progressive_surface_has_gateway_and_core_workflow(self):
        assert get_tools_for_mode("progressive") == PROGRESSIVE_MODE_TOOLS
        assert {
            "start_session",
            "sync_state",
            "check_working_state",
            "list_tools",
            "describe_tool",
            "use_tool",
        } <= PROGRESSIVE_MODE_TOOLS
        assert "admin" not in PROGRESSIVE_MODE_TOOLS

    def test_returns_independent_sets(self):
        first = get_tools_for_mode("minimal")
        first.add("fake_tool")
        assert "fake_tool" not in get_tools_for_mode("minimal")
        assert not should_include_tool("fake_tool")

    def test_legacy_constants_share_one_first_party_catalog(self):
        from src.tool_meta import TOOL_META_BY_NAME

        for names in (
            MINIMAL_MODE_TOOLS,
            STANDARD_MODE_TOOLS,
            LITE_MODE_TOOLS,
            OPERATOR_READONLY_MODE_TOOLS,
            OPERATOR_RECOVERY_MODE_TOOLS,
        ):
            assert names == set(TOOL_META_BY_NAME)


# --- TOOL_TIERS Tests ---


class TestToolTiers:
    """Tests for TOOL_TIERS constant."""

    def test_has_three_tiers(self):
        assert "essential" in TOOL_TIERS
        assert "common" in TOOL_TIERS
        assert "advanced" in TOOL_TIERS

    def test_essential_has_core_tools(self):
        assert "start_session" in TOOL_TIERS["essential"]
        assert "sync_state" in TOOL_TIERS["essential"]
        assert "check_working_state" in TOOL_TIERS["essential"]
        assert "onboard" not in TOOL_TIERS["essential"]
        assert "process_agent_update" not in TOOL_TIERS["essential"]
        assert "health_check" in TOOL_TIERS["essential"]

    def test_tiers_are_sets(self):
        for tier_name, tier_tools in TOOL_TIERS.items():
            assert isinstance(tier_tools, set), f"Tier '{tier_name}' should be a set"


# --- TOOL_OPERATIONS Tests ---


class TestToolOperations:
    """Tests for TOOL_OPERATIONS classification."""

    def test_read_operations(self):
        assert TOOL_OPERATIONS["get_governance_metrics"] == "read"
        assert TOOL_OPERATIONS["health_check"] == "read"
        assert TOOL_OPERATIONS["observe"] == "read"

    def test_write_operations(self):
        assert TOOL_OPERATIONS["process_agent_update"] == "write"
        assert TOOL_OPERATIONS["knowledge"] == "write"
        assert TOOL_OPERATIONS["agent"] == "write"

    def test_admin_operations(self):
        assert TOOL_OPERATIONS["admin"] == "admin"
        assert TOOL_OPERATIONS["operator_resume_agent"] == "admin"

    def test_legacy_alias_narrower_than_its_router_declares_its_own_class(self):
        """TOOL_OPERATIONS is keyed by the roster only (2026-09-07); a read
        action of a write router declares its own class. That was the legacy
        alias's entry (list_agents) until the aliases went on 2026-09-28; it is
        tool_meta.ACTION_OPERATIONS now."""
        from src.tool_meta import ACTION_OPERATIONS

        assert "list_agents" not in TOOL_OPERATIONS
        assert ACTION_OPERATIONS[("agent", "list")] == "read"
        assert TOOL_OPERATIONS["agent"] == "write"
        assert ("admin", "cleanup_locks") not in ACTION_OPERATIONS  # same class as admin

    def test_all_ops_are_valid(self):
        valid_ops = {"read", "write", "admin"}
        for tool, op in TOOL_OPERATIONS.items():
            assert op in valid_ops, f"Tool '{tool}' has invalid operation '{op}'"


# --- TOOL_CATEGORIES Tests ---


class TestToolCategories:
    """Tests for TOOL_CATEGORIES groupings."""

    def test_has_expected_categories(self):
        expected = [
            "core",
            "identity",
            "admin",
            "export",
            "config",
            "lifecycle",
            "observability",
            "knowledge",
            "dialectic",
        ]
        for cat in expected:
            assert cat in TOOL_CATEGORIES, f"Category '{cat}' should exist"

    def test_categories_are_sets(self):
        for cat_name, cat_tools in TOOL_CATEGORIES.items():
            assert isinstance(cat_tools, set), f"Category '{cat_name}' should be a set"

    def test_categories_non_empty(self):
        for cat_name, cat_tools in TOOL_CATEGORIES.items():
            assert len(cat_tools) > 0, f"Category '{cat_name}' should not be empty"


# --- is_claude_desktop_client Tests ---


class TestIsClaudeDesktopClient:
    """Tests for is_claude_desktop_client()."""

    def test_returns_bool(self):
        result = is_claude_desktop_client()
        assert isinstance(result, bool)

    @patch.dict("os.environ", {"CLAUDE_DESKTOP": "1"})
    def test_env_var_detection(self):
        assert is_claude_desktop_client() is True

    @patch.dict("os.environ", {"ANTHROPIC_CLAUDE": "1"})
    def test_anthropic_env_var_detection(self):
        assert is_claude_desktop_client() is True

    def test_degrades_when_psutil_is_absent(self, monkeypatch):
        """psutil is an OPTIONAL dependency; a core install must still list tools.

        Until 2026-09-08 the process walk lived in a try whose except clause
        named ``psutil.NoSuchProcess`` while ``import psutil`` inside that same
        try bound the name as a function local. On ImportError the except tuple
        itself raised UnboundLocalError, which propagated out of
        should_include_tool and get_public_tool_definitions -- tools/list
        crashed outright instead of degrading to "not Claude Desktop".
        """
        import builtins

        real_import = builtins.__import__

        def _no_psutil(name, *args, **kwargs):
            if name == "psutil":
                raise ImportError("psutil is not installed")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", _no_psutil)
        monkeypatch.delitem(sys.modules, "psutil", raising=False)

        assert is_claude_desktop_client() is False
        # and the listing predicate above it stays usable
        assert should_include_tool("sync_state", mode="standard") is True

    def test_env_detection_survives_missing_psutil(self, monkeypatch):
        """The env-var check is not best-effort and must be reached regardless."""
        import builtins

        real_import = builtins.__import__

        def _no_psutil(name, *args, **kwargs):
            if name == "psutil":
                raise ImportError("psutil is not installed")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", _no_psutil)
        monkeypatch.delitem(sys.modules, "psutil", raising=False)
        monkeypatch.setenv("CLAUDE_DESKTOP", "1")

        assert is_claude_desktop_client() is True

    def test_empty_exclusion_set_skips_the_process_walk(self, monkeypatch):
        """should_include_tool runs once per included tool; the walk is uncached.

        While CLAUDE_DESKTOP_EXCLUDED_TOOLS is empty the detection decides
        nothing, so it must not run at all.
        """
        import src.tool_modes as tool_modes

        calls = []
        monkeypatch.setattr(
            tool_modes,
            "is_claude_desktop_client",
            lambda: calls.append(1) or True,
        )
        assert tool_modes.CLAUDE_DESKTOP_EXCLUDED_TOOLS == set()
        tool_modes.should_include_tool("sync_state", mode="standard")
        assert calls == []

    def test_exclusion_still_applies_when_the_set_is_populated(self, monkeypatch):
        """The mechanism stays wired: the guard is a fast path, not a removal."""
        import src.tool_modes as tool_modes

        monkeypatch.setattr(tool_modes, "CLAUDE_DESKTOP_EXCLUDED_TOOLS", {"sync_state"})
        monkeypatch.setattr(tool_modes, "is_claude_desktop_client", lambda: True)
        assert tool_modes.should_include_tool("sync_state", mode="standard") is False
        assert (
            tool_modes.should_include_tool(
                "sync_state", mode="standard", client_type="other"
            )
            is True
        )


# --- Server instructions Tests ---


class TestServerInstructions:
    """The MCP `instructions` string is the one in-band surface description.

    Legacy mode names all produce the same mounted public catalog.
    `instructions` reaches every client in the initialize response, before any
    tool call, and states the product and dependency boundaries around it.
    """

    def test_names_the_workflow_on_every_profile(self):
        for mode in ("progressive", "minimal", "standard", "lite", "full"):
            text = build_server_instructions(mode)
            for name in (
                "start_session",
                "sync_state",
                "record_result",
                "check_working_state",
            ):
                assert name in text, f"{name} missing from {mode} instructions"

    def test_instructions_explain_progressive_discovery(self):
        text = build_server_instructions("progressive")
        assert "initial progressive tools/list" in text
        assert "use_tool" in text
        assert "authorization" in text
        assert "stakes" not in text
        assert "Not listed here" not in text

    def test_operator_configuration_lives_in_the_operator_docs(self):
        """Advertisement settings are operator configuration an agent cannot act on.

        Until 2026-09-28 the instructions named UNITARES_TOOL_ADVERTISEMENT=full
        and the ignored GOVERNANCE_TOOL_MODE, and these pins asserted both were
        present. They sat in the tail that Claude Code never delivered, so the
        notes moved to the interface contract's advertisement section and the
        pins moved with them.
        """
        for mode in ("progressive", "full"):
            text = build_server_instructions(mode)
            assert "UNITARES_TOOL_ADVERTISEMENT" not in text, mode
            assert "GOVERNANCE_TOOL_MODE" not in text, mode
        doc = " ".join(
            (project_root / "docs" / "INTERFACE_CONTRACT.md")
            .read_text(encoding="utf-8")
            .split()
        )
        section = doc[doc.index("## Complete catalog, progressive advertisement"):]
        section = section.split(" ## ", 1)[0]
        assert "`UNITARES_TOOL_ADVERTISEMENT=full` advertises every schema up front" in section
        assert "Legacy `GOVERNANCE_TOOL_MODE` values are ignored" in section
        assert "MCP `instructions` string" in section

    def test_instructions_offer_reading_before_binding(self):
        """A first-contact agent learns it can read before what it must do.

        search_shared_memory serves unbound callers, so the instructions lead
        with it; inferred pauses are explained where first named.
        """
        text = build_server_instructions("progressive")
        assert text.index("search_shared_memory") < text.index("start_session")
        assert "works before start_session" in text
        pause = text.index("pause")
        assert text.index("observational by default") > pause
        assert text.index("operator-enabled actuator") > pause
        assert "never inferred from a shared thread" in text

    def test_full_instructions_match_full_advertisement(self):
        text = build_server_instructions("full")
        assert "complete tools/list schema catalog up front" in text
        assert "initial progressive tools/list" not in text
        assert "use_tool remains available" in text

    def test_legacy_instruction_modes_follow_process_default(self):
        for mode in ("minimal", "standard", "lite", "operator_readonly"):
            assert build_server_instructions(mode) == build_server_instructions()

    def test_no_empty_clause_on_any_known_mode(self):
        """A profile with nothing to disclose must not emit a dangling list."""
        for mode in (
            "minimal",
            "standard",
            "lite",
            "full",
            "operator_readonly",
            "operator_recovery",
        ):
            text = build_server_instructions(mode)
            assert ": ." not in text, f"empty disclosure clause in {mode}"
            for line in text.splitlines():
                assert "  " not in line, f"double space in {mode}: {line!r}"
                assert not line.endswith(" ")

    def test_defaults_to_the_servers_own_mode(self):
        assert build_server_instructions() == build_server_instructions(TOOL_MODE)

    def test_is_registry_free(self, monkeypatch):
        """It runs while the server object is built, before handlers import.

        Touching the tool registry there would be a circular import, so the
        string must come from the static mode sets alone.
        """
        import src.tool_modes as tool_modes

        def _explode():  # pragma: no cover - only runs on regression
            raise AssertionError("build_server_instructions touched the registry")

        monkeypatch.setattr(tool_modes, "advertised_tool_names_full", _explode)
        assert tool_modes.build_server_instructions("standard")


# The instructions byte budget. Claude Code transcripts (14 days to 2026-09-28)
# carried only about the first 2,088 bytes of this string, so the 3,438-byte
# text it replaced lost its discovery route and its abridged note in every
# session. The budget keeps the whole string, not only its head, well inside
# that cutoff.
INSTRUCTIONS_MAX_BYTES = 1400

# Where every required phrase must end. Deliberately a separate constant from
# the total budget: while the two are equal the position check is implied by
# the size check, and it only names which phrase fell out. It becomes the
# binding check if the total budget is ever raised to fit new text, so that
# raise cannot move a required phrase past the first 1,400 bytes unnoticed.
REQUIRED_PHRASES_END_BY = 1400

# Phrases an agent must receive, in every advertisement mode.
_REQUIRED_IN_EVERY_MODE = (
    "UNITARES: a self-hosted, single-operator federation kernel for agent "
    "identity, claims and evidence, review, outcomes, and reconstruction.",
    "search_shared_memory works before start_session",
    "start_session(force_new=true)",
    "client_session_id",
    "never inferred from a shared thread",
    "Inferred pauses are observational by default and do not block writes; "
    "only an operator-enabled actuator applies one.",
    "sync_state",
    # When to check in: without it an instructions-only agent closed a handoff
    # with record_result alone (MCP-only lifecycle runs, 2026-12-30).
    "Call sync_state at milestones (a handoff, a revised belief)",
    "record_result",
    "check_working_state",
    "list_tools(lite=true)",
    "describe_tool(",
    "abridged",
)
_REQUIRED_BY_MODE = {
    "progressive": ("initial progressive tools/list", "use_tool("),
    # Full advertisement lists every schema, so use_tool is named as available
    # rather than given a call shape.
    "full": ("complete tools/list schema catalog up front", "use_tool remains available"),
}


def _byte_end(text: str, phrase: str) -> int:
    """UTF-8 byte offset at which the first occurrence of ``phrase`` ends."""
    index = text.index(phrase)
    return len(text[: index + len(phrase)].encode("utf-8"))


def _load_doc_drift():
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "check_doc_drift",
        project_root / "scripts" / "diagnostics" / "check_doc_drift.py",
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestServerInstructionsBudget:
    """The whole string fits the budget, and nothing required falls outside it."""

    @pytest.mark.parametrize("mode", ["progressive", "full"])
    def test_fits_the_byte_budget(self, mode):
        size = len(build_server_instructions(mode).encode("utf-8"))
        assert size <= INSTRUCTIONS_MAX_BYTES, f"{mode}: {size} bytes"

    @pytest.mark.parametrize("mode", ["progressive", "full"])
    def test_every_required_phrase_ends_inside_the_budget(self, mode):
        text = build_server_instructions(mode)
        for phrase in _REQUIRED_IN_EVERY_MODE + _REQUIRED_BY_MODE[mode]:
            assert phrase in text, f"{phrase!r} missing from {mode}"
            assert _byte_end(text, phrase) <= REQUIRED_PHRASES_END_BY, (mode, phrase)

    @pytest.mark.parametrize("mode", ["progressive", "full"])
    def test_positioning_pins_are_met_by_the_string_itself(self, mode):
        """check_doc_drift reads the whole source file, docstrings included.

        The pins exist for the text an agent receives, so the string alone
        must satisfy every one of them, inside the budget.
        """
        requirements = _load_doc_drift().PUBLIC_POSITIONING_CHECKS["src/tool_modes.py"]
        text = build_server_instructions(mode)
        folded = text.casefold()
        for label, alternatives in requirements:
            hits = [term.casefold() for term in alternatives if term.casefold() in folded]
            assert hits, f"{mode}: positioning requirement {label!r} missing"
            assert _byte_end(folded, hits[0]) <= REQUIRED_PHRASES_END_BY, (mode, label)

    @pytest.mark.parametrize("mode", ["progressive", "full"])
    @pytest.mark.parametrize("assessor", ["eisv", "none"])
    def test_milestone_cue_precedes_grading_on_every_assessor(self, monkeypatch, mode, assessor):
        """Both check-in sentences say when to call sync_state, inside the budget.

        The cue comes before record_result, so a reader meets the check-in as
        its own step before the tool that grades one.
        """
        monkeypatch.setenv("UNITARES_CHECKIN_ASSESSOR", assessor)
        text = build_server_instructions(mode)
        cue = "Call sync_state at milestones (a handoff, a revised belief)"
        assert cue in text
        assert text.index(cue) < text.index("record_result")
        assert len(text.encode("utf-8")) <= INSTRUCTIONS_MAX_BYTES
        assert _byte_end(text, cue) <= REQUIRED_PHRASES_END_BY

    def test_progressive_route_is_stated_in_call_order(self):
        text = build_server_instructions("progressive")
        assert (
            text.index("list_tools(lite=true)")
            < text.index("describe_tool(")
            < text.index("use_tool(")
        )

    @pytest.mark.parametrize("mode", ["progressive", "full"])
    def test_outward_wording_rules(self, mode):
        text = build_server_instructions(mode)
        assert "agent(action='resume')" not in text
        assert "thermodynamic" not in text.casefold()
        assert "—" not in text, "no em dashes in the instructions"


class TestInstructionsStateActuationPosture:
    """The instructions say whether a check-in can pause an agent on this server."""

    @pytest.mark.parametrize(
        "posture, note",
        [("observe", "Here it is off."), ("enforce", "Here it is on."), ("  ENFORCE ", "Here it is on.")],
    )
    @pytest.mark.parametrize("mode", ["progressive", "full"])
    def test_posture_follows_the_pause_sentence_inside_the_budget(
        self, monkeypatch, mode, posture, note
    ):
        monkeypatch.setenv("UNITARES_POLICY_ACTUATION", posture)
        text = build_server_instructions(mode)
        assert note in text
        assert text.index("only an operator-enabled actuator applies one.") < text.index(note)
        assert len(text.encode("utf-8")) <= INSTRUCTIONS_MAX_BYTES
        for phrase in _REQUIRED_IN_EVERY_MODE + _REQUIRED_BY_MODE[mode]:
            assert _byte_end(text, phrase) <= REQUIRED_PHRASES_END_BY, (mode, phrase)

    def test_default_posture_is_observe(self, monkeypatch):
        monkeypatch.delenv("UNITARES_POLICY_ACTUATION", raising=False)
        assert "Here it is off." in build_server_instructions("progressive")

    @pytest.mark.parametrize("value", ["", "bogus"])
    def test_invalid_posture_states_nothing(self, monkeypatch, value):
        """Check-ins refuse an invalid posture, so the instructions do not guess."""
        monkeypatch.setenv("UNITARES_POLICY_ACTUATION", value)
        assert "Here it is" not in build_server_instructions("progressive")

    def test_posture_set_matches_the_actuator(self):
        from src.agent_loop_detection import _POLICY_ACTUATION_MODES
        from src.tool_modes import _ACTUATION_POSTURE_NOTES

        assert set(_ACTUATION_POSTURE_NOTES) == set(_POLICY_ACTUATION_MODES)
