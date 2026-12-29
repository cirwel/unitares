"""Measure final MCP definitions, and fail visibly when measurement is unknown."""

import asyncio
import json

import pytest

from scripts.diagnostics import tool_surface_cost as cost

pytestmark = pytest.mark.usefixtures("first_party_tool_surface")


def test_byte_count_is_utf8_and_includes_result_framing():
    assert cost._wire_bytes({"text": "é"}) == len(b'{"text":"\xc3\xa9"}')
    assert cost._wire_bytes({"tools": []}) == 12


def test_default_measurement_matches_the_sdk_list_result(monkeypatch):
    from mcp.types import ListToolsResult
    from src import mcp_server, tool_modes

    monkeypatch.setattr(tool_modes, "TOOL_MODE", "standard")
    listed = asyncio.run(mcp_server.mcp.list_tools())
    serialized = ListToolsResult(tools=listed).model_dump_json(
        by_alias=True, exclude_none=True,
    ).encode("utf-8")
    measured = cost.measure_profile("standard")
    assert measured.available
    assert measured.total_bytes == len(serialized)
    assert {tool.name for tool in measured.tools} == {tool.name for tool in listed}
    assert measured.total_bytes > sum(tool.total_bytes for tool in measured.tools)


def test_progressive_profile_is_measurable_and_smaller_than_full():
    progressive = cost.measure_profile("progressive")
    full = cost.measure_profile("full")

    assert progressive.available and full.available
    assert progressive.tool_count == 14
    assert progressive.total_bytes < full.total_bytes


def test_source_catalog_and_final_listing_measure_the_same_bytes():
    """The /mcp/ registrar advertises the catalog schema verbatim (F12).

    Until 2026-09-11 this asserted ``!=``: FastMCP's regenerated schemas dropped
    bounds, defaults and ``$defs``, and the ~5 KB gap was measured here without
    saying what was in it. A difference now means a registration route bypassed
    ``_advertise_catalog_schema`` in src/tool_registration.py.
    """
    mounted = cost.measure_profile("standard")
    catalog = cost.measure_profile("standard", "catalog")
    assert mounted.tool_count == catalog.tool_count
    assert mounted.total_bytes == catalog.total_bytes


def test_missing_dependencies_are_unknown_and_cannot_pass_the_ladder(monkeypatch):
    def unavailable(*args):
        raise ModuleNotFoundError("missing MCP runtime")

    monkeypatch.setattr(cost, "_definitions", unavailable)
    measured = cost.measure_profiles()
    assert all(not row.available and row.total_bytes is None for row in measured.values())
    assert all(row.estimated_tokens() is None for row in measured.values())
    assert cost.check_ladder(measured) == [
        "ladder unchecked: unavailable profiles ['minimal', 'standard', 'lite', 'full']"
    ]


def test_ladder_requires_all_rungs_and_checks_measured_names():
    tool = cost.ToolCost("only_minimal", 10, 1, 1, 0)
    rows = {name: cost.ProfileCost(name, True, (i + 1) * 100, [])
            for i, name in enumerate(cost.LADDER)}
    rows["minimal"] = cost.ProfileCost("minimal", True, 100, [tool])
    assert any("only_minimal" in violation for violation in cost.check_ladder(rows))
    assert "unchecked" in cost.check_ladder({"standard": rows["standard"]})[0]


@pytest.mark.parametrize("argv", [
    ["--mode", "standrad"], ["--mode", "standard", "--check-ladder"],
    ["--bytes-per-token", "0"],
])
def test_cli_rejects_misleading_measurement_requests(monkeypatch, argv):
    monkeypatch.setattr("sys.argv", ["tool_surface_cost", *argv])
    with pytest.raises(SystemExit) as exc:
        cost.main()
    assert exc.value.code == 2


def test_json_discloses_surface_estimate_and_boilerplate(monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["tool_surface_cost", "--mode", "minimal", "--json", "--boilerplate"])
    assert cost.main() == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["surface"] == "mcp"
    assert payload["tokens_are_estimates"]
    assert "excludes JSON-RPC" in payload["serialization"]
    assert payload["boilerplate_savings"]["minimal"]["property_title"] == 0
    assert payload["boilerplate_savings"]["minimal"]["null_default"] > 0


def test_null_default_cut_preserves_validation_and_concrete_defaults():
    schema = {
        "type": "object",
        "properties": {
            "optional": {
                "anyOf": [{"type": "string"}, {"type": "null"}],
                "default": None,
            },
            "bounded": {"type": "integer", "minimum": 1, "default": 5},
            "payload": {"type": "object", "default": {"default": None}},
        },
        "required": ["bounded"],
    }
    transformed = cost._without_null_defaults(schema)

    assert "default" not in transformed["properties"]["optional"]
    assert transformed["properties"]["optional"]["anyOf"] == (
        schema["properties"]["optional"]["anyOf"]
    )
    assert transformed["properties"]["bounded"] == schema["properties"]["bounded"]
    assert transformed["properties"]["payload"]["default"] == {"default": None}
    assert transformed["required"] == schema["required"]


def test_hypothetical_null_cut_preserves_multi_type_unions():
    schema = {"properties": {"value": {"anyOf": [
        {"type": "string"}, {"type": "number"}, {"type": "null"},
    ]}}}
    assert cost._without_null_unions(schema) == schema


# A ratchet, not a target. Every session pays for the progressive tools/list
# before its first call, so this ceiling only moves down: lower it when a cut
# lands, and raise it only with the reason stated in the PR that raises it.
# Measured 2026-09-25 at 40,455 B on the default schema policy,
# with ~1.3% headroom so an ordinary parameter addition does not trip it.
# Raised 2026-10-17 to 41,200 B (#2862): store_finding's typed response_to
# link measured 41,139 B on top of master. That parameter replaces a
# describe_tool plus use_tool(tool_name='knowledge') round trip of ~10.6 KB
# per linked finding, so the per-session listing pays about 180 B to save it.
# Raised 2026-10-18 to 41,400 B: consult's host_ids (a council of 2-3 CLI
# hosts) measured 41,340 B, 201 B over master's 41,139 B. One council call
# replaces two or three consult calls and their separate result envelopes.
# Raised 2026-10-21 to 41,600 B: consult's model (the agent picks the local
# model, operator decision 2026-10-21) measured 41,535 B, 158 B over the
# 41,377 B base. Without it an agent cannot choose among the models the
# endpoint serves, short of the deprecated call_model.
# Raised 2026-10-26 to 41,800 B: onboard/start_session's adapter-only
# host_session (portal hub H0) measured 41,703 B with a short brief, about
# 170 B over master. It is how the record learns which vendor session an
# identity lives in, which a hub needs to offer resume; no other path carries
# the host's own session id to the server.
# Raised 2026-11-02 to 42,000 B: sync_state's optional idempotency_key
# measures 41,989 B, 198 B over the 41,791 B base. Most of the addition is
# validation schema; the advertised description is already only 38 bytes.
# The key lets a retry recover its original durable checkpoint without
# repeating assessment. Omitting it preserves a new occurrence per call.
# Raised 2026-11-21 to 42,200 B: onboard/start_session's adapter-only
# harness_request and spawned_under measure 42,147 B with the shortest briefs
# that still say who they are for. harness_request is how an adapter asks to
# be held to the operator's harness-onboarding policy; spawned_under records
# which conversation a nested process ran under. Neither can ride an existing
# field: onboard_origin must stay descriptive, and host_session names a
# vendor session, not a conversation.
# Raised 2026-11-28 to 42,400 B: store_finding's supersedes parameter measures
# 42,279 B with a concise alias-only description override (no router vocabulary).
# Like response_to (#2862), it replaces a describe_tool plus
# use_tool(tool_name='knowledge', action='store') round trip of ~10.6 KB per
# supersession.
# Raised 2026-12-02 to 42,500 B: sync_state's opt-in response_mode='receipt'
# (#3435) measures 42,415 B, adding the enum value and one cadence sentence
# in the sync_state description on top of store_finding.supersedes.
# Lowered 2026-12-25 to 37,600 B: tool-surface legibility v0 splits advertised
# wire summaries (routing line + compact Block 2) from full detail served by
# describe_tool(lite=False), cutting progressive tools/list to 37,118 B.
# Raised 2026-12-26 to 39,000 B: file_claim (interface 3.9.0) measures 38,992 B
# with short briefs. The operator chose to list it at startup: an agent does not
# look for a way to announce its files unless it has seen that one exists.
# Raised 2026-12-27 to 39,200 B: consult's optional project_dir (interface
# 3.10.0) measures 39,168 B with a one-line brief. Nearly all of it is the
# property itself; unlisted, an agent would go on pasting code by hand.
PROGRESSIVE_SURFACE_CEILING_BYTES = 39_200
# Two-sided: a cut this large that leaves the ceiling where it was would let
# the surface grow back unnoticed, so the test asks for the ceiling to follow.
PROGRESSIVE_SURFACE_SLACK_BYTES = 2_000

# Every flag the measurement reads. The field-description mode is applied
# when schemas are registered and the title/null-default policy per listing,
# so the test pins all of them to their defaults (unset) rather than
# measuring whatever the developer's shell exports.
_SURFACE_POLICY_ENV = (
    "UNITARES_TOOL_SCHEMA_FIELD_DESCRIPTIONS",
    "UNITARES_TOOL_SCHEMA_STRIP_FIELD_DESCRIPTIONS",
    "UNITARES_TOOL_SCHEMA_PROPERTY_TITLES",
    "UNITARES_TOOL_SCHEMA_NULL_DEFAULTS",
    "UNITARES_TOOL_SCHEMA_BRIEF_BUDGET",
    "UNITARES_TOOL_SCHEMA_VERBOSITY",
    "UNITARES_TOOL_ADVERTISEMENT",
    "CLAUDE_DESKTOP",
    "ANTHROPIC_CLAUDE",
)


def test_progressive_surface_stays_under_its_ratchet(monkeypatch):
    for name in _SURFACE_POLICY_ENV:
        monkeypatch.delenv(name, raising=False)

    # The catalog is rebuilt per call under the pinned policy. The mounted
    # /mcp/ listing was registered at import, so equality also proves this
    # process registered its schemas under the default policy.
    catalog = cost.measure_profile("progressive", "catalog")
    mounted = cost.measure_profile("progressive")
    assert catalog.available and mounted.available
    assert mounted.total_bytes == catalog.total_bytes, (
        "the mounted listing was registered under a non-default schema policy; "
        "unset the UNITARES_TOOL_SCHEMA_* flags and re-run"
    )

    measured = catalog.total_bytes
    assert measured <= PROGRESSIVE_SURFACE_CEILING_BYTES, (
        f"progressive tools/list is {measured:,} B, over the "
        f"{PROGRESSIVE_SURFACE_CEILING_BYTES:,} B ratchet. Trim the growth, or "
        "raise the ceiling and say why in the PR."
    )
    assert measured >= PROGRESSIVE_SURFACE_CEILING_BYTES - PROGRESSIVE_SURFACE_SLACK_BYTES, (
        f"progressive tools/list is {measured:,} B, more than "
        f"{PROGRESSIVE_SURFACE_SLACK_BYTES:,} B under the "
        f"{PROGRESSIVE_SURFACE_CEILING_BYTES:,} B ratchet. Lower "
        "PROGRESSIVE_SURFACE_CEILING_BYTES to lock in the cut."
    )
