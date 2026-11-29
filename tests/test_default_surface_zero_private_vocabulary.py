"""Regression gate: default MCP and lifecycle surfaces require zero private vocabulary.

Default progressive tool advertisements, abridged introspection, operational-only
envelopes, and the primary lifecycle guide must be legible without learning
UNITARES's internal estimator/controller vocabulary (EISV, basins, ODE priors,
legacy_tanh_v, void, CIRS). Full diagnostic coordinates remain available on
explicit opt-in tiers (`verbosity="standard"|"full"`, `response_mode="full"`,
`describe_tool(..., lite=False)`).
"""

from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import re

import pytest

from src.interface_contract import get_public_tool_definitions
from src.mcp_compat import get_tool_input_schema
from src.mcp_handlers.introspection.tool_introspection import handle_describe_tool
from src.mcp_handlers.middleware.envelope_step import build_experience_envelope
from src.mcp_handlers.response_formatter import format_response
from src.tool_modes import build_server_instructions
from tests.helpers.metrics_producer import real_metrics_payload


# Underscore counts as a token boundary here so compound identifiers such as
# `eisv_snapshot`, `primary_eisv_source`, `void_active`, or `cirs_resonance`
# cannot slip past `\b` while ordinary English words like `avoid` stay allowed.
PRIVATE_VOCAB_RE = re.compile(
    r"(?<![A-Za-z0-9])"
    r"(?:eisv|basins?|ode_fallback|phi_cold_start|non_discriminative_cold_start"
    r"|legacy_tanh_v|ode_control_feedback|ode|void_active|void|cirs)"
    r"(?![A-Za-z0-9])",
    re.IGNORECASE,
)

# Temporary documented exception: sync_state's legacy `auto`/`compact` envelopes
# remain byte-pinned in `tests/fixtures/sync_state_receipt/pre_receipt_digests.json`
# during #3435 step 1 (#3442). Step 3 flips default sync_state to `receipt`,
# which is already gated below.
LEGACY_SYNC_MODES_ALLOWLIST_REASON = (
    "sync_state auto/compact remain byte-frozen until #3435 flips default to receipt"
)


def _find_private_vocab(value: object, path: str = "$") -> list[str]:
    hits: list[str] = []
    if isinstance(value, str):
        for match in PRIVATE_VOCAB_RE.finditer(value):
            hits.append(f"{path}: matched {match.group(0)!r} in {value!r}")
    elif isinstance(value, dict):
        for key, item in value.items():
            key_str = str(key)
            for match in PRIVATE_VOCAB_RE.finditer(key_str):
                hits.append(f"{path}.{key_str} (key): matched {match.group(0)!r}")
            hits.extend(_find_private_vocab(item, f"{path}.{key_str}"))
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            hits.extend(_find_private_vocab(item, f"{path}[{idx}]"))
    return hits


def test_progressive_server_instructions_have_zero_private_vocabulary():
    instructions = build_server_instructions("progressive")
    assert not _find_private_vocab(instructions, "server_instructions")


@pytest.mark.asyncio
async def test_progressive_tools_list_schemas_and_descriptions_have_zero_private_vocabulary(
    monkeypatch,
):
    from src import mcp_server

    monkeypatch.setattr("src.tool_modes.TOOL_MODE", "progressive")
    catalog_tools = get_public_tool_definitions("progressive")
    mounted_tools = await mcp_server.mcp.list_tools()
    assert len(catalog_tools) == len(mounted_tools) == 13

    for label, tools in (("catalog", catalog_tools), ("mounted", mounted_tools)):
        for tool in tools:
            schema = get_tool_input_schema(tool, {}) or {}
            record = {
                "name": tool.name,
                "description": tool.description or "",
                "inputSchema": schema,
            }
            hits = _find_private_vocab(record, f"{label}.{tool.name}")
            assert not hits, "\n".join(hits)


def test_strict_schema_parameters_remain_declared_on_progressive_sync_state():
    """Keep sensor_data and logprobs valid for strict client-side validators."""
    tools = {t.name: t for t in get_public_tool_definitions("progressive")}
    props = (get_tool_input_schema(tools["sync_state"], {}) or {}).get("properties", {})
    assert "sensor_data" in props
    assert "logprobs" in props
    assert "ethical_drift" in props
    assert "auto_export_on_significance" in props


@pytest.mark.asyncio
async def test_lite_describe_tool_has_zero_private_vocabulary_for_progressive_surface():
    for tool in get_public_tool_definitions("progressive"):
        result = await handle_describe_tool({"tool_name": tool.name, "lite": True})
        payload = json.loads(result[0].text)
        hits = _find_private_vocab(payload, f"describe_tool({tool.name}, lite=True)")
        assert not hits, "\n".join(hits)


@pytest.mark.asyncio
@pytest.mark.parametrize("check_ins", [0, 2, 30])
async def test_default_check_working_state_envelope_has_zero_private_vocabulary(
    check_ins,
):
    payload, validated = await real_metrics_payload({}, check_ins=check_ins)
    env = build_experience_envelope(
        "check_working_state", "get_governance_metrics", payload, validated
    )
    hits = _find_private_vocab(env, f"check_working_state(check_ins={check_ins})")
    assert not hits, "\n".join(hits)
    encoded = json.dumps(env)
    assert "coherence" not in encoded.lower()


@pytest.mark.asyncio
async def test_paused_high_risk_check_working_state_envelope_has_zero_private_vocabulary():
    """Paused minimal check_working_state at 0.65<=risk<=0.80 translates recovery_hint."""
    payload, validated = await real_metrics_payload(
        {}, check_ins=5, status="paused", recent_decisions=["pause"]
    )
    payload["risk_score"] = 0.72
    env = build_experience_envelope(
        "check_working_state", "get_governance_metrics", payload, validated
    )
    assert env.get("recovery_hint")
    hits = _find_private_vocab(env, "check_working_state(paused, risk=0.72)")
    assert not hits, "\n".join(hits)


def test_cold_start_ode_fallback_check_working_state_envelope_has_zero_private_vocabulary():
    """explain_verdict(evidence_source='ode_fallback') wording is translated on minimal read."""
    from src.governance_glossary import explain_verdict

    payload = {
        "success": True,
        "status": "ok",
        "verdict": explain_verdict("safe", evidence_source="ode_fallback"),
        "risk_score": 0.18,
        "primary_eisv_source": "ode_fallback",
        "E": 0.72,
        "I": 0.80,
        "S": 0.18,
        "V": 0.0,
    }
    env = build_experience_envelope(
        "check_working_state", "get_governance_metrics", payload, {}
    )
    hits = _find_private_vocab(env, "check_working_state(ode_fallback)")
    assert not hits, "\n".join(hits)
    assert "initial cold-start estimate" in env["state_summary"]["meaning"]


@pytest.mark.parametrize("bound", [True, False])
def test_default_record_result_envelope_has_zero_private_vocabulary(bound):
    payload = {
        "success": True,
        "outcome_id": "out-1",
        "outcome_type": "task_completed",
        "is_bad": False,
        "prediction_bound": bound,
        "eisv_snapshot": {
            "primary_eisv": {"E": 0.72, "I": 0.80, "S": 0.14, "V": -0.02},
            "primary_eisv_source": "ode_fallback",
            "state_semantics": {"basin": "high"},
        },
    }
    args = {"prediction_id": "pred-1"} if bound else {}
    env = build_experience_envelope("record_result", "outcome_event", payload, args)
    hits = _find_private_vocab(env, f"record_result(bound={bound})")
    assert not hits, "\n".join(hits)
    assert "working_state" not in env.get("state_summary", {})


def test_default_session_and_knowledge_envelopes_have_zero_private_vocabulary():
    session_env = build_experience_envelope(
        "start_session",
        "onboard",
        {"success": True, "uuid": "u-1", "client_session_id": "s-1"},
        {"force_new": True},
    )
    search_env = build_experience_envelope(
        "search_shared_memory",
        "knowledge",
        {"success": True, "results": [], "count": 0},
        {"query": "test"},
    )
    store_env = build_experience_envelope(
        "store_finding",
        "knowledge",
        {"success": True, "discovery_id": "d-1", "status": "open"},
        {"summary": "verified fact"},
    )
    for name, env in (
        ("start_session", session_env),
        ("search_shared_memory", search_env),
        ("store_finding", store_env),
    ):
        hits = _find_private_vocab(env, name)
        assert not hits, "\n".join(hits)


def test_sync_state_receipt_envelopes_have_zero_private_vocabulary():
    assert LEGACY_SYNC_MODES_ALLOWLIST_REASON
    base = {
        "success": True,
        "status": "ok",
        "decision": {
            "action": "proceed",
            "sub_action": "approve",
            "reason": "Healthy operating margin",
            "margin": "comfortable",
            "nearest_edge": "pause",
            "unmeasurable_edges": ["coherence", "void"],
        },
        "metrics": {
            "E": 0.76,
            "I": 0.81,
            "S": 0.16,
            "V": -0.02,
            "coherence": 0.50,
            "risk_score": 0.24,
            "verdict": "safe",
            "primary_eisv_source": "ode_fallback",
            "verdict_assurance": {
                "confidence": "provisional",
                "basis": "ode_fallback",
            },
        },
        "risk_attribution": {
            "primary_driver": "cold_start",
            "discriminability": {
                "non_discriminative": True,
                "updates_until_baseline": 4,
            },
        },
        "cirs": {"void_active": False, "state": "normal"},
        "continuity": {"derived_complexity": 0.3, "complexity_divergence": 0.05},
        "checkpoint": {"checkpoint_id": "cp-1", "seq": 1, "status": "accepted"},
        "state_persistence": {"status": "recorded", "agent_state_id": 1},
    }

    guided = deepcopy(base)
    guided["decision"]["sub_action"] = "guide"
    guided["decision"]["reason"] = "Boundary basin — narrow scope."

    pause_cases = [
        ("cirs_floor", "cirs_block", "CIRS legacy control-feedback floor crossed (value=0.35 < 0.40)"),
        ("cirs_resonance", "cirs_block", "CIRS resonance detected (OI=0.72, flips=4) — decision oscillating"),
        ("cirs_ceiling", "cirs_block", "CIRS risk ceiling breached (risk=0.88 > 0.80)"),
        ("cirs_unclassified", "cirs_block", "CIRS hard_block (cause unclassified; OI=0.10, flips=0, risk=0.50, coherence=0.45)"),
        ("void_pause", "void_pause", "Energy-integrity imbalance detected — time to recalibrate"),
        ("coherence_pause", "coherence_pause", "Configured legacy control-feedback floor crossed (0.35 < 0.40)"),
        ("basin_pause", "basin_pause", "Low policy basin (I=0.32, legacy_control_feedback=0.41, risk=0.62)"),
    ]

    phi_cold = deepcopy(base)
    phi_cold["metrics"]["verdict_assurance"] = {"confidence": "provisional"}
    phi_cold["risk_attribution"]["primary_driver"] = "phi_cold_start"

    cases = [("provisional", base), ("phi_cold_start", phi_cold), ("guided", guided)]
    for label, sub_action, reason in pause_cases:
        paused = deepcopy(base)
        paused["decision"]["action"] = "pause"
        paused["decision"]["sub_action"] = sub_action
        paused["decision"]["reason"] = reason
        paused["metrics"]["risk_score"] = 0.78
        cases.append((label, paused))

    for label, source in cases:
        formatted = format_response(deepcopy(source), {"response_mode": "receipt"})
        env = build_experience_envelope(
            "sync_state",
            "process_agent_update",
            formatted,
            {"response_mode": "receipt"},
        )
        hits = _find_private_vocab(env, f"sync_state.receipt.{label}")
        assert not hits, "\n".join(hits)
        assert "coherence" not in json.dumps(env).lower()
        if label == "guided":
            assert "threshold" not in env.get("reason", "").lower()


def test_governance_lifecycle_skill_body_has_zero_private_vocabulary():
    skill_text = Path("skills/governance-lifecycle/SKILL.md").read_text()
    # Strip YAML frontmatter (`source_files:` cites internal module paths).
    parts = skill_text.split("---", 2)
    body = parts[2] if len(parts) == 3 else skill_text
    hits = _find_private_vocab(body, "skills/governance-lifecycle/SKILL.md")
    assert not hits, "\n".join(hits)


@pytest.mark.asyncio
async def test_opt_in_diagnostic_tiers_preserve_eisv_and_provenance():
    payload, validated = await real_metrics_payload(
        {"verbosity": "standard"}, check_ins=2
    )
    std_env = build_experience_envelope(
        "check_working_state", "get_governance_metrics", payload, validated
    )
    for key in ("E", "I", "S", "V", "coherence"):
        assert key in std_env["state_summary"]
    assert "raw_governance" in std_env

    outcome_env = build_experience_envelope(
        "record_result",
        "outcome_event",
        {
            "success": True,
            "outcome_id": "out-2",
            "eisv_snapshot": {
                "primary_eisv": {"E": 0.7, "I": 0.8, "S": 0.1, "V": 0.0},
                "primary_eisv_source": "behavioral",
            },
        },
        {"response_mode": "full"},
    )
    assert outcome_env["state_summary"]["working_state"]["E"] == 0.7
    assert "eisv_snapshot" in outcome_env["raw_governance"]

    desc_res = await handle_describe_tool(
        {"tool_name": "check_working_state", "lite": False}
    )
    assert "EISV" in desc_res[0].text
