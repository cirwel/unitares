"""Unit tests for scripts/dev/check_tool_descriptions.py (pure functions, no DB)."""
import importlib.util
from pathlib import Path

_SPEC = importlib.util.spec_from_file_location(
    "check_tool_descriptions",
    Path(__file__).parent.parent / "scripts" / "dev" / "check_tool_descriptions.py",
)
checker = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(checker)


def test_conforming_routing_line_passes():
    desc = "Ask a model for advisory help; for on-record judgment use request_review.\n\nDetail."
    assert checker.check_description("consult", desc) == []


def test_long_first_line_flagged():
    desc = "Run " + "x" * checker.ROUTING_LINE_MAX
    assert any("chars" in p for p in checker.check_description("t", desc))


def test_non_verb_opener_flagged():
    problems = checker.check_description("t", "The thing that does stuff.")
    assert any("verb" in p for p in problems)


def test_unknown_opener_is_not_waved_through():
    # Not on any denylist, but not a verb either: the check is positive.
    for line in ("Bananas route calls.", "Fleet-wide sweep of agents."):
        assert any("recognised verb" in p for p in checker.check_description("t", line))


def test_alias_descriptions_are_scanned():
    descriptions = checker.advertised_descriptions()
    for alias in ("start_session", "sync_state", "request_review", "store_finding"):
        assert alias in descriptions


def test_dated_policy_id_flagged_anywhere_in_text():
    desc = "Mint an identity.\n\nPosture (S1-c, 2026-05-23): fresh by default."
    problems = checker.check_description("onboard", desc)
    assert any("dated policy id" in p for p in problems)


def test_only_first_line_counts_for_length():
    desc = "List hosts.\n" + "y" * 500
    assert checker.check_description("t", desc) == []


def test_advertised_catalog_passes_strict_contract(first_party_tool_surface):
    """Pin check_tool_descriptions.py --strict at 0 violations across all advertised tools."""
    descriptions = checker.advertised_descriptions()
    assert descriptions, "advertised catalog must not be empty"
    findings = {
        name: problems
        for name, desc in sorted(descriptions.items())
        if (problems := checker.check_description(name, desc))
    }
    assert findings == {}, f"advertised tool description violations: {findings}"
    assert checker.main(["--strict"]) == 0


def test_summary_detail_split_preserves_policy_history_in_describe_tool(
    first_party_tool_surface,
):
    """Dated policy IDs stay out of wire summaries and remain in describe_tool detail."""
    import asyncio
    import json

    from src.mcp_handlers.introspection.tool_introspection import handle_describe_tool
    from src.tool_descriptions import TOOL_DESCRIPTIONS, TOOL_DETAILS, TOOL_SUMMARIES

    for name, expected_detail_marker in (
        ("onboard", "2026-05-23"),
        ("identity", "2026-04-18"),
        ("call_model", "2026-10-16"),
    ):
        assert checker.check_description(name, TOOL_SUMMARIES[name]) == []
        assert expected_detail_marker in TOOL_DETAILS[name]
        assert expected_detail_marker in TOOL_DESCRIPTIONS[name]

        payload = json.loads(
            asyncio.run(handle_describe_tool({"tool_name": name, "lite": False}))[0].text
        )
        assert expected_detail_marker in payload["tool"]["description"]
        assert payload["tool"]["description"].startswith(TOOL_SUMMARIES[name])


def test_session_start_orientation_map_matches_live_progressive_surface(
    first_party_tool_surface,
):
    """Orientation map is <= 10 lines, names only live progressive tools, and has no private vocab."""
    import re

    from src.interface_contract import get_public_tool_definitions
    from src.tool_descriptions import (
        SESSION_START_ORIENTATION_MAP,
        render_session_start_orientation_map,
    )
    from src.tool_modes import PROGRESSIVE_MODE_TOOLS

    text = render_session_start_orientation_map()
    assert text == SESSION_START_ORIENTATION_MAP
    lines = [line for line in text.splitlines() if line.strip()]
    assert len(lines) <= 10

    live_progressive = {t.name for t in get_public_tool_definitions("progressive")}
    live_full = {t.name for t in get_public_tool_definitions("full")}
    assert live_progressive == PROGRESSIVE_MODE_TOOLS

    # Extract every snake_case or single-word tool token from bullet prefixes.
    mentioned: set[str] = set()
    for line in lines[1:]:
        head = line.lstrip("- ").split("—", 1)[0]
        for part in head.split("/"):
            name = part.strip().split("(", 1)[0].strip()
            if name:
                mentioned.add(name)

    assert mentioned, "orientation map must name progressive tools"
    unknown = mentioned - live_full
    assert not unknown, f"orientation map names non-existent tools: {sorted(unknown)}"
    non_progressive = mentioned - live_progressive
    assert not non_progressive, (
        f"orientation map names tools outside the progressive surface: {sorted(non_progressive)}"
    )
    assert mentioned == live_progressive

    # Zero private vocabulary and PR #3677 consult terminology.
    from tests.test_default_surface_zero_private_vocabulary import PRIVATE_VOCAB_RE

    assert PRIVATE_VOCAB_RE.search(text) is None
    assert "council" not in text.lower()
    assert "sees only" not in text.lower()


def test_full_verbosity_includes_alias_detail_and_deprecated_plugin_preserves_prefix(
    first_party_tool_surface, monkeypatch
):
    """UNITARES_TOOL_SCHEMA_VERBOSITY=full returns alias detail; deprecated plugins keep prefix."""
    import asyncio
    import json

    from mcp.types import TextContent

    from src.interface_contract import build_alias_tool_definition
    from src.mcp_handlers.decorators import _TOOL_DEFINITIONS, mcp_tool
    from src.mcp_handlers.introspection.tool_introspection import handle_describe_tool
    from src.mcp_handlers.tool_stability import alias_full_description, resolve_tool_alias
    from src.tool_descriptions import (
        TOOL_DESCRIPTIONS,
        TOOL_DETAILS,
        TOOL_SUMMARIES,
        register_extra_descriptions,
    )
    from src.tool_schemas import get_tool_definitions

    # 1. Alias full verbosity returns summary + detail (matching treatment arm)
    _, alias_info = resolve_tool_alias("sync_state")
    assert alias_info is not None and alias_info.detail
    monkeypatch.setenv("UNITARES_TOOL_SCHEMA_VERBOSITY", "full")
    full_alias_tool = build_alias_tool_definition("sync_state")
    assert full_alias_tool.description == alias_full_description(alias_info)
    assert alias_info.detail in full_alias_tool.description

    monkeypatch.delenv("UNITARES_TOOL_SCHEMA_VERBOSITY", raising=False)
    short_alias_tool = build_alias_tool_definition("sync_state")
    assert short_alias_tool.description == alias_info.migration_note

    # 2. Deprecated plugin tool registered with {summary, detail} keeps [DEPRECATED] on wire
    #    and serves full detail via describe_tool(lite=False).
    probe_name = "deprecated_plugin_summary_probe"
    try:
        @mcp_tool(
            probe_name,
            requires_identity="pre_onboard",
            deprecated=True,
            superseded_by="health_check",
            description="Decorator fallback text.",
        )
        async def _probe_handler(arguments):
            return [TextContent(type="text", text="{}")]

        register_extra_descriptions(
            {
                probe_name: {
                    "summary": "Check legacy plugin status.",
                    "detail": "Extended plugin migration detail.",
                }
            }
        )
        short_defs = {t.name: t for t in get_tool_definitions(verbosity="short")}
        assert short_defs[probe_name].description == (
            "[DEPRECATED - use health_check] Check legacy plugin status."
        )
        described = json.loads(
            asyncio.run(handle_describe_tool({"tool_name": probe_name, "lite": False}))[0].text
        )
        assert "Extended plugin migration detail." in described["tool"]["description"]
    finally:
        _TOOL_DEFINITIONS.pop(probe_name, None)
        TOOL_DESCRIPTIONS.pop(probe_name, None)
        TOOL_SUMMARIES.pop(probe_name, None)
        TOOL_DETAILS.pop(probe_name, None)
