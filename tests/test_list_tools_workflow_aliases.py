"""Drift-guard: the list_tools catalog must keep advertising every
primary agent-experience workflow tool, and each must resolve to a real tool.

The primary task-verb names (start_session, sync_state, ...) are
surfaced for in-band discovery across the lite name index and full tool
list. This guard pins them to the registry (`experience_alias_map`) so a
future workflow rename or removal fails here instead of silently dropping a
name from discovery while the registry still routes it.
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

import pytest

import src.mcp_handlers.core  # noqa: F401  (settle handler registration)
import src.mcp_handlers.consolidated  # noqa: F401
import src.mcp_handlers.identity.handlers  # noqa: F401

from src.mcp_handlers.introspection.tool_introspection import handle_list_tools
from src.mcp_handlers.tool_stability import experience_alias_map, resolve_tool_alias


def _catalog(arguments: dict) -> dict:
    return json.loads(asyncio.run(handle_list_tools(arguments))[0].text)


def _tool_names(obj, acc: set) -> set:
    """Collect every advertised tool name in the (nested) full catalog."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == "name" and isinstance(v, str):
                acc.add(v)
            _tool_names(v, acc)
    elif isinstance(obj, list):
        for x in obj:
            _tool_names(x, acc)
    return acc


def test_lifecycle_skill_maps_each_workflow_to_its_handler():
    """The plugin reads this three-column table from the main skill during sync."""
    root = Path(__file__).resolve().parents[1]
    skill = (root / "skills/governance-lifecycle/SKILL.md").read_text(encoding="utf-8")
    _, heading, section = skill.partition("\n## Primary Workflow Names\n")
    assert heading, "The plugin looks for Primary Workflow Names in SKILL.md"
    pairs = []
    for line in section.split("\n## ", 1)[0].splitlines():
        cells = line.strip().strip("|").split("|")
        if len(cells) != 3:
            continue
        workflow = re.match(r"`([a-z][a-z0-9_]*)", cells[1].strip())
        handler = re.match(r"`([^`]+)`", cells[2].strip())
        if workflow and handler:
            pairs.append((workflow[1], handler[1]))

    expected = []
    for name, target in experience_alias_map().items():
        _, alias = resolve_tool_alias(name)
        if alias is not None and alias.inject_action:
            target += f'(action="{alias.inject_action}")'
        expected.append((name, target))
    assert sorted(pairs) == sorted(expected)


def test_experience_aliases_discoverable_in_lite_catalog():
    primary_tools = set(experience_alias_map())
    advertised = {tool["name"] for tool in _catalog({"lite": True})["tools"]}
    missing = primary_tools - advertised
    assert not missing, f"primary workflow tools absent from lite catalog: {sorted(missing)}"


def test_experience_aliases_discoverable_in_full_catalog():
    primary_tools = set(experience_alias_map())
    advertised = _tool_names(_catalog({"lite": False}), set())
    missing = primary_tools - advertised
    assert not missing, f"primary workflow tools absent from full catalog: {sorted(missing)}"


def test_every_advertised_alias_resolves_to_a_registered_tool():
    """No dead discovery entries: each friendly name the catalog advertises
    must resolve to a registered canonical handler."""
    from src.mcp_handlers import TOOL_HANDLERS

    for primary_tool, implementation_tool in experience_alias_map().items():
        resolved, alias = resolve_tool_alias(primary_tool)
        assert resolved == implementation_tool, f"{primary_tool} -> {resolved}, expected {implementation_tool}"
        assert implementation_tool in TOOL_HANDLERS, f"{primary_tool} -> {implementation_tool} not registered"


def test_default_index_prefers_workflow_names_to_their_handlers():
    names = [t["name"] for t in _catalog({})["tools"]]
    for primary, handler in experience_alias_map().items():
        if primary == handler:
            continue  # promoted: the workflow name is its own handler
        assert names.index(primary) < names.index(handler), (primary, handler)


def test_orientation_recommends_the_workflow_names():
    catalog = _catalog({"lite": False})
    started = catalog["getting_started"]
    groups = {g["category"]: g["tools"] for g in started["for_new_agents"]}
    path = started["essential_toolkit"]["default_path"]
    assert groups["identity"][0] == path[0] == "start_session"
    assert groups["core"] == path[1:3] == ["sync_state", "check_working_state"]
    assert catalog["workflows"]["onboarding"][:2] == path[:2]
    assert catalog["workflows"]["governance_cycle"] == groups["core"]
    assert "check_working_state" in catalog["workflows"]["monitoring"]


def test_handler_descriptions_point_to_their_workflow_names():
    catalog = _catalog({"lite": False})
    descriptions = {t["name"]: t["description"] for t in catalog["tools"]}
    guidance = catalog["getting_started"]["essential_toolkit"]["preferred_consolidated_tools"]
    for primary, handler in experience_alias_map().items():
        if primary == handler:
            continue  # promoted: no separate handler description to point back
        assert primary in re.findall(r"\w+", descriptions[handler]), handler
        if handler == "knowledge":
            assert primary in re.findall(r"\w+", guidance[handler]), primary


def test_workflow_alias_timeouts_resolve_to_canonical_handlers():
    from src.mcp_handlers.decorators import get_tool_timeout

    catalog = _catalog({"lite": False})
    by_name = {t["name"]: t for t in catalog["tools"]}
    for primary, handler in experience_alias_map().items():
        expected = get_tool_timeout(handler)
        assert get_tool_timeout(primary) == expected, (primary, handler)
        assert by_name[primary]["timeout"] == expected, (primary, handler)
    # Spot-check non-30s canonical timeouts so a 30s fallback cannot pass silently.
    assert by_name["request_review"]["timeout"] == by_name["dialectic"]["timeout"] > 30.0
    assert by_name["sync_state"]["timeout"] == by_name["process_agent_update"]["timeout"] == 60.0
    assert by_name["check_working_state"]["timeout"] == by_name["get_governance_metrics"]["timeout"] == 10.0
    assert by_name["search_shared_memory"]["timeout"] == by_name["knowledge"]["timeout"] == 120.0


def test_list_tools_separates_progressive_membership_and_surfaces_deprecations():
    from src.tool_modes import PROGRESSIVE_MODE_TOOLS

    catalog = _catalog({"lite": False})
    by_name = {t["name"]: t for t in catalog["tools"]}

    for name, entry in by_name.items():
        assert entry["advertised_in_progressive"] is (name in PROGRESSIVE_MODE_TOOLS), name

    # Tier and progressive membership are distinct concepts.
    assert by_name["health_check"]["tier"] == "essential"
    assert by_name["health_check"]["advertised_in_progressive"] is False
    assert by_name["self_recovery"]["tier"] == "common"
    assert by_name["self_recovery"]["advertised_in_progressive"] is True

    # Verified-equivalent wrappers and legacy inference tools advertise deprecation metadata.
    expected_deprecated = {
        "delegate_inference": "consult",
        "get_workspace_health": "admin",
        "get_thresholds": "config",
        "set_thresholds": "config",
    }
    for name, target in expected_deprecated.items():
        assert by_name[name].get("deprecated") is True, name
        assert by_name[name].get("superseded_by") == target, name

    # Explicitly kept undeprecated (different contract / operator decision #2006).
    assert not by_name["leave_note"].get("deprecated")
    assert not by_name["operator_resume_agent"].get("deprecated")
