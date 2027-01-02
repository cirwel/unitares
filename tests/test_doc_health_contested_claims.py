"""Regression tests for evaluator-facing contested-claim lint."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest


_SCRIPT_PATH = (
    Path(__file__).resolve().parent.parent
    / "scripts"
    / "diagnostics"
    / "check_doc_health.py"
)


@pytest.fixture(scope="module")
def doc_health():
    spec = importlib.util.spec_from_file_location(
        "check_doc_health_contested", _SCRIPT_PATH
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _warnings(tmp_path: Path, monkeypatch, doc_health, content: str) -> list[str]:
    doc = tmp_path / "docs" / "reader.md"
    doc.parent.mkdir(parents=True)
    doc.write_text(content)
    monkeypatch.setattr(doc_health, "REPO_ROOT", tmp_path)
    return doc_health.check_contested_claims([doc])


@pytest.mark.parametrize("path", ["AGENTS.md", "CLAUDE.md", "docs/reader.md"])
def test_flags_the_superseded_eisv_direction(tmp_path, monkeypatch, doc_health, path):
    doc = tmp_path / path
    doc.parent.mkdir(parents=True, exist_ok=True)
    doc.write_text("Whether EISV moves out of the core is an open proposal, not settled.\n")
    monkeypatch.setattr(doc_health, "REPO_ROOT", tmp_path)
    warnings = doc_health.check_contested_claims([doc])
    assert any("direction was adopted on 2026-10-10" in warning for warning in warnings)


def test_allows_adopted_direction_with_implementation_gates(tmp_path, monkeypatch, doc_health):
    warnings = _warnings(
        tmp_path, monkeypatch, doc_health,
        "The operator adopted moving EISV out of the core to an optional module "
        "on 2026-10-10. The direction is settled; staged authorization and "
        "standing governed-review conditions still govern implementation.",
    )
    assert warnings == []


def test_flags_cold_start_claim_applied_to_all_warmup(
    tmp_path, monkeypatch, doc_health
):
    warnings = _warnings(
        tmp_path,
        monkeypatch,
        doc_health,
        "During baseline warmup, the live verdict falls back to the cold-start prior.",
    )
    assert any(
        "cold-start prior owns check-ins 1–5" in warning for warning in warnings
    )


def test_allows_precise_three_stage_warmup(tmp_path, monkeypatch, doc_health):
    warnings = _warnings(
        tmp_path,
        monkeypatch,
        doc_health,
        "Check-ins 1–5 use the cold-start prior under default HU1; read check-ins 6–27 use behavioral "
        "fixed thresholds; self-relative scoring starts at check-in 28 (1–2 / 3–24 / 25 when hold is off).",
    )
    assert warnings == []


def test_flags_stale_redis_primary_wording(tmp_path, monkeypatch, doc_health):
    warnings = _warnings(
        tmp_path,
        monkeypatch,
        doc_health,
        "Redis is the de-facto primary session store.",
    )
    assert any("PostgreSQL is the primary durable store" in warning for warning in warnings)


@pytest.mark.parametrize(
    "claim",
    [
        "Redis — de-facto primary session/identity store, not optional.",
        "The server can boot only in degraded local-only mode without Redis.",
        "Redis is not optional in production.",
        # Wrapped multi-line paragraph (as in the old PLAYBOOK.md wording).
        "The server can start without Redis only\nin degraded local-only mode; demo only.",
        "Redis remains the\nde-facto primary session store.",
    ],
)
def test_flags_other_stale_redis_postures(
    tmp_path, monkeypatch, doc_health, claim
):
    warnings = _warnings(tmp_path, monkeypatch, doc_health, claim)
    assert any("PostgreSQL is the primary durable store" in warning for warning in warnings)


def test_allows_optional_redis_wording(tmp_path, monkeypatch, doc_health):
    warnings = _warnings(
        tmp_path,
        monkeypatch,
        doc_health,
        "Redis is an optional opt-in cache; PostgreSQL holds durable sessions.",
    )
    assert warnings == []


def test_flags_schema_auto_create_recovery(tmp_path, monkeypatch, doc_health):
    warnings = _warnings(
        tmp_path,
        monkeypatch,
        doc_health,
        "Restart the server after reset; the schema auto-creates.",
    )
    assert any("refuses an uninitialized database" in warning for warning in warnings)


def test_flags_pre_pypi_sdk_claim(tmp_path, monkeypatch, doc_health):
    warnings = _warnings(
        tmp_path,
        monkeypatch,
        doc_health,
        "Until its first PyPI release, install the SDK from Git.",
    )
    assert any("unitares-sdk 0.1.0 is published" in warning for warning in warnings)


def test_flags_stale_rest_tool_key(tmp_path, monkeypatch, doc_health):
    warnings = _warnings(
        tmp_path,
        monkeypatch,
        doc_health,
        "curl -d '{\"tool\":\"health_check\",\"arguments\":{}}'",
    )
    assert any("accepts `name` plus `arguments`" in warning for warning in warnings)


def test_flags_unqualified_unforgeable_outcome_claim(tmp_path, monkeypatch, doc_health):
    warnings = _warnings(
        tmp_path,
        monkeypatch,
        doc_health,
        "The signal is anchored to outcomes an agent can't fake.",
    )
    assert any("producer and provenance" in warning for warning in warnings)


def test_allows_provenance_bounded_outcome_claim(tmp_path, monkeypatch, doc_health):
    warnings = _warnings(
        tmp_path,
        monkeypatch,
        doc_health,
        "CI-authored evidence is stronger than an unverified agent-authored outcome.",
    )
    assert warnings == []


def test_flags_superseded_weak_signal_headline(tmp_path, monkeypatch, doc_health):
    warnings = _warnings(
        tmp_path,
        monkeypatch,
        doc_health,
        "The current honest read is a weak early signal at short lead.",
    )
    assert any("frozen 2026-08-09" in warning for warning in warnings)


def test_flags_a_ceiling_claim_built_on_the_non_detection(
    tmp_path, monkeypatch, doc_health
):
    """The negative direction is a contested claim too, not a safe default."""
    warnings = _warnings(
        tmp_path,
        monkeypatch,
        doc_health,
        "The permutation null found no predictive lift, and that bounds the EISV "
        "score's forecasting power.",
    )
    assert any("unsupported in the negative direction" in w for w in warnings)


def test_flags_calling_the_frozen_read_a_negative_result(
    tmp_path, monkeypatch, doc_health
):
    warnings = _warnings(
        tmp_path,
        monkeypatch,
        doc_health,
        "The frozen 2026-08-09 outcome-lift evaluation is a negative result.",
    )
    assert any("non-detection and a dated" in w for w in warnings)


def test_weak_signal_rule_no_longer_claims_the_frozen_read_superseded_it(
    tmp_path, monkeypatch, doc_health
):
    """The rule stands; its justification was wrong and must stay corrected.

    A non-detection whose read-specific power is unknown cannot supersede a
    weak-signal read — it is simply silent about it. See
    docs/operations/falsifiability-power-audit-2026-08-23.md.
    """
    warnings = _warnings(
        tmp_path,
        monkeypatch,
        doc_health,
        "The current honest read is a weak early signal.",
    )
    assert warnings, "the optimistic overclaim must still be flagged"
    assert any("unresolved pending" in w for w in warnings)
    assert not any("superseded" in w for w in warnings)


def test_allows_the_corrected_non_detection_wording(tmp_path, monkeypatch, doc_health):
    """The accurate framing must pass, or the lint just moves the ratchet."""
    warnings = _warnings(
        tmp_path,
        monkeypatch,
        doc_health,
        "The frozen 2026-08-09 evaluation detected no predictive lift. Predictive "
        "lift is unresolved pending the pre-registered 2026-12-01 read.",
    )
    assert warnings == []


def test_flags_the_working_circuit_breaker_claim(tmp_path, monkeypatch, doc_health):
    """The positive-direction overclaim, on the claim that actually sells.

    The contract ledger refutes "the enforcement path working live" (row 28) and
    records fleet protection as untested (row 27). Only actuation is earned.
    """
    warnings = _warnings(
        tmp_path,
        monkeypatch,
        doc_health,
        "The defensible claim today is an accountability instrument with one "
        "working circuit breaker, not incident prevention.",
    )
    assert any("demonstrably" in w.lower() for w in warnings)


def test_allows_the_actuation_claim_the_ledger_supports(
    tmp_path, monkeypatch, doc_health
):
    warnings = _warnings(
        tmp_path,
        monkeypatch,
        doc_health,
        "An accountability instrument whose circuit breaker demonstrably "
        "actuates; that it protects is untested.",
    )
    assert warnings == []


def test_flags_the_boundary_contract_keys_no_handler_reads(
    tmp_path, monkeypatch, doc_health
):
    """The stale guide example, line by line as it was published: both keys in
    the assignment form a reader copies into a call."""
    warnings = _warnings(
        tmp_path,
        monkeypatch,
        doc_health,
        'cirs_protocol(protocol="boundary_contract", action="set",\n'
        '  trust_level="full|partial|observe|none",\n'
        "  void_policy='notify|assist|isolate|coordinate')\n",
    )
    flagged = [w for w in warnings if "trust_default" in w]
    assert len(flagged) == 2, warnings


def test_allows_the_corrected_boundary_contract_prose(
    tmp_path, monkeypatch, doc_health
):
    """The corrected guide names both stale keys in order to say they were
    wrong. A bare-name pattern would fire on that sentence and redden the
    strict doc workflow on the correction itself."""
    warnings = _warnings(
        tmp_path,
        monkeypatch,
        doc_health,
        'cirs_protocol(protocol="boundary_contract", action="set",\n'
        '  trust_default="full|partial|observe|none",\n'
        '  void_response_policy="notify|assist|isolate|coordinate")\n'
        "Earlier revisions of this guide named `trust_level` and `void_policy`, "
        "which the handler never read.\n",
    )
    assert warnings == []


def test_flags_retired_public_tagline(tmp_path, monkeypatch, doc_health):
    warnings = _warnings(
        tmp_path,
        monkeypatch,
        doc_health,
        "UNITARES is runtime governance for heterogeneous AI-agent fleets.",
    )
    assert any("retired public tagline" in warning for warning in warnings)


def test_flags_retired_long_lived_taglines(tmp_path, monkeypatch, doc_health):
    for retired in (
        "Infrastructure for long-lived AI agents",
        "Runtime governance for long-lived AI agents",
        "It provides runtime state telemetry for long-lived AI agents.",
    ):
        warnings = _warnings(
            tmp_path / retired[:12].replace(" ", "_"),
            monkeypatch,
            doc_health,
            retired,
        )
        assert any(
            "retired public tagline" in warning for warning in warnings
        ), retired


def test_flags_hyphenated_fleet_variants(tmp_path, monkeypatch, doc_health):
    """The retired framings also shipped as "AI-agent fleets".

    docs/REVIEWER_GUIDE.md carried this variant while the un-hyphenated
    pattern reported the repository clean.
    """
    for retired in (
        "UNITARES is runtime state telemetry for long-lived AI-agent fleets.",
        "Runtime governance for heterogeneous AI-agent fleets",
        "Infrastructure for long-lived AI-agent fleets",
    ):
        warnings = _warnings(
            tmp_path / str(abs(hash(retired))),
            monkeypatch,
            doc_health,
            retired,
        )
        assert any(
            "retired public tagline" in warning for warning in warnings
        ), retired


def test_allows_the_canonical_sentence_and_the_paper_title(
    tmp_path, monkeypatch, doc_health
):
    warnings = _warnings(
        tmp_path,
        monkeypatch,
        doc_health,
        "Accountability infrastructure for long-running AI agents. The paper is "
        "titled Information-Theoretic Governance of Heterogeneous Agent Fleets, "
        "and long-lived AI agents are the population it studies.",
    )
    assert warnings == []


@pytest.mark.parametrize("claim", [
    "Plugin that stops two agents editing the same file",
    "Their UNITARES plugin asks before each edit.",
    "Semantic search needs embeddings, which only `uvx unitares` sets up by itself.",
    "Claude Code loads edit hooks with the plugin.",
    "The optional plugin can block simultaneous edits with short leases.",
    "[Connect the governance plugin](../integration/MCP_CLIENTS.md#layers-that-add-the-lifecycle),\n"
    "to add automatic edit leases for supported tools.",
])
def test_package_readme_reports_each_stale_hook_claim_once(tmp_path, monkeypatch, doc_health, claim):
    monkeypatch.setattr(doc_health, "REPO_ROOT", tmp_path)
    doc = tmp_path / "unitares" / "README.md"
    doc.parent.mkdir()
    doc.write_text(claim)

    warnings = doc_health.check_contested_claims(doc_health.collect_md_files())

    assert len(warnings) == 1
    assert "unitares/README.md:1:" in warnings[0]


def test_non_markdown_surfaces_are_scanned(tmp_path, monkeypatch, doc_health):
    """CITATION.cff is not .md, so collect_md_files() never reaches it.

    The retired software title survived several positioning passes for exactly
    this reason: every check walked markdown only.
    """
    citation = tmp_path / "CITATION.cff"
    citation.write_text(
        'title: "UNITARES: runtime governance for heterogeneous AI-agent fleets"\n'
    )
    monkeypatch.setattr(doc_health, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(doc_health, "_CONTESTED_EXTRA_SURFACES", ("CITATION.cff",))

    warnings = doc_health.check_contested_claims([])

    assert any("CITATION.cff:1" in warning for warning in warnings)


def test_missing_extra_surface_is_skipped_not_an_error(
    tmp_path, monkeypatch, doc_health
):
    monkeypatch.setattr(doc_health, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(
        doc_health, "_CONTESTED_EXTRA_SURFACES", ("does/not/exist.toml",)
    )

    assert doc_health.check_contested_claims([]) == []


def test_shipped_extra_surfaces_still_cover_the_known_drifters(doc_health):
    """Assert the real tuple, not a monkeypatched stand-in.

    The tests above patch _CONTESTED_EXTRA_SURFACES to exercise the code path.
    That means a refactor could quietly drop a path from the shipped tuple and
    every one of them would still pass -- reintroducing the CITATION.cff blind
    spot this list exists to close.
    """
    assert set(doc_health._CONTESTED_EXTRA_SURFACES) >= {
        "CITATION.cff",
        "pyproject.toml",
        "src/tool_modes.py",
        "scripts/dev/brand/render_social_preview.py",
    }


@pytest.mark.parametrize("claim", [
    "**Secondary system: ODE (diagnostic only)** runs in parallel.",
    "The parallel ODE model is diagnostic by default.",
    "Each score is self-relative after warmup.",
])
def test_flags_stale_eisv_architecture_claims(tmp_path, monkeypatch, doc_health, claim):
    assert any("corrected EISV semantics" in warning
               for warning in _warnings(tmp_path, monkeypatch, doc_health, claim))


def test_allows_coupled_eisv_authority_and_relative_assessment(tmp_path, monkeypatch, doc_health):
    assert _warnings(tmp_path, monkeypatch, doc_health,
        "Raw coordinates are weighted indices. Risk assessment becomes "
        "self-relative after warmup. ODE state supplies structural policy checks.") == []


@pytest.mark.parametrize(
    "claim",
    [
        "AGE is required for all deployments.",
        "The AGE extension is required.",
        "Postgres + AGE (required) + pgvector",
        "Redis is not optional for production continuity.",
    ],
)
def test_flags_required_age_and_stale_redis_claims(
    tmp_path, monkeypatch, doc_health, claim
):
    warnings = _warnings(tmp_path, monkeypatch, doc_health, claim)
    assert warnings, claim


@pytest.mark.parametrize(
    "line",
    [
        "Apache AGE is no longer required.",
        "AGE is optional for legacy deployments.",
        "The stage is required for this step.",
    ],
)
def test_age_pattern_allows_retired_optional_and_lowercase_age(
    tmp_path, monkeypatch, doc_health, line
):
    assert _warnings(tmp_path, monkeypatch, doc_health, line) == []


# Unconditional pause claims (docs/STOP_PATHS.md). Under the default observe
# posture a recommended pause holds nothing, so these must name the posture.
@pytest.mark.parametrize(
    "claim",
    [
        "A pause holds governed writes until dialectic, recovery or expiry.",
        "A policy pause refuses check-ins and new shared-memory entries.",
        "A reading this high can still pause a later check-in.",
        "An unmet condition only guides, and the underlying state can pause you again.",
        "Check the action: `pause` means stop.",
        "| `critical` | 0.1 or more past `nearest_edge` | Halt current approach |",
    ],
)
def test_flags_unconditional_pause_claims(tmp_path, monkeypatch, doc_health, claim):
    warnings = _warnings(tmp_path, monkeypatch, doc_health, claim)
    assert any("unconditional pause claim" in w for w in warnings), claim


@pytest.mark.parametrize(
    "line",
    [
        # Each line is a pause claim the rule would flag, carrying exactly one
        # _PAUSE_QUALIFIER branch, so removing that branch fails its case.
        "Only an **applied** pause holds governed writes until self-recovery.",
        "Under enforce, a policy pause refuses check-ins and new entries.",
        "A reading can still pause you under the observe default.",
        "In either posture a reading this high can pause a later check-in.",
        "An existing durable pause holds governed writes until it is lifted.",
        "Whether a reading can pause a later check-in depends on UNITARES_POLICY_ACTUATION.",
    ],
)
def test_allows_posture_qualified_pause_claims(tmp_path, monkeypatch, doc_health, line):
    assert _warnings(tmp_path, monkeypatch, doc_health, line) == []


def test_ignores_lines_that_make_no_pause_claim(tmp_path, monkeypatch, doc_health):
    line = "Lifts a pause or other hold on your own agent."
    assert _warnings(tmp_path, monkeypatch, doc_health, line) == []


@pytest.mark.parametrize(
    "claim",
    [
        "existing durable pauses, and bounded loop cooldowns are outside this policy",
        "existing durable pauses, and short loop cooldowns remain independent of this",
        # The stale UNIFIED_ARCHITECTURE.md sentence, wrapped as it was.
        "say what authority, if any, crossed the runtime boundary. Authentication,\n"
        "authorization, archive state, existing durable pauses, and bounded loop\n"
        "cooldowns are independent controls and remain enforced in both postures.\n",
        "Loop cooldowns, like archive state, remain enforced in both postures.",
        # Singular forms.
        "A loop cooldown is outside this policy.",
        "A loop cooldown remains independent of this posture.",
        "A loop cooldown is an independent control.",
    ],
)
def test_flags_loop_cooldown_as_posture_independent(
    tmp_path, monkeypatch, doc_health, claim
):
    warnings = _warnings(tmp_path, monkeypatch, doc_health, claim)
    assert any("#3436" in w for w in warnings), claim


def test_wrapped_loop_cooldown_claim_reports_the_line_it_starts_on(
    tmp_path, monkeypatch, doc_health
):
    warnings = _warnings(
        tmp_path, monkeypatch, doc_health,
        "Intro paragraph.\n\nAuthentication, archive state, and bounded loop\n"
        "cooldowns are independent controls and remain enforced in both postures.\n",
    )
    assert len(warnings) == 1, warnings
    assert "reader.md:3:" in warnings[0] and "#3436" in warnings[0]


@pytest.mark.parametrize(
    "line",
    [
        "Bounded loop cooldowns refuse check-ins only under `enforce`; under\n"
        "`observe` a detected loop is advice and sets no cooldown.",
        "Archive state and existing durable pauses remain enforced in both postures.\n"
        "Loop cooldowns refuse only under enforce.",
        # Negated corrections of the stale claim.
        "Loop cooldowns are not enforced in both postures.",
        "A loop cooldown is no longer active across both postures.",
        "Loop cooldowns aren't applied in either posture.",
        "Loop cooldowns refuse only under enforce, while durable pauses remain "
        "enforced in both postures.",
    ],
)
def test_allows_posture_dependent_loop_cooldown_wording(
    tmp_path, monkeypatch, doc_health, line
):
    assert [w for w in _warnings(tmp_path, monkeypatch, doc_health, line)
            if "#3436" in w] == []


def test_tool_descriptions_are_a_contested_surface(doc_health):
    assert "src/tool_descriptions.json" in doc_health._CONTESTED_EXTRA_SURFACES


def _json_warnings(tmp_path, monkeypatch, doc_health, descriptions: dict) -> list[str]:
    import json

    surface = tmp_path / "src" / "tool_descriptions.json"
    surface.parent.mkdir(parents=True)
    surface.write_text(json.dumps(descriptions, indent=2) + "\n")
    monkeypatch.setattr(doc_health, "REPO_ROOT", tmp_path)
    return doc_health.check_contested_claims([])


def test_json_qualifier_exempts_only_its_own_sentence(tmp_path, monkeypatch, doc_health):
    """A tool description is one physical line; a qualifier in one sentence
    must not exempt an unqualified pause claim in another."""
    warnings = _json_warnings(tmp_path, monkeypatch, doc_health, {
        "other_tool": "Reads things.",
        "sync_state": "Record a durable checkpoint from observed state.\n\n"
                      "A pause holds governed writes.",
    })
    assert len(warnings) == 1, warnings
    assert "src/tool_descriptions.json:3:" in warnings[0]
    assert "unconditional pause claim" in warnings[0]


def test_json_qualified_sentence_is_allowed(tmp_path, monkeypatch, doc_health):
    assert _json_warnings(tmp_path, monkeypatch, doc_health, {
        "sync_state": "Records a check-in. Under enforce, a pause holds governed writes.",
    }) == []


def test_json_loop_cooldown_claim_is_flagged(tmp_path, monkeypatch, doc_health):
    warnings = _json_warnings(tmp_path, monkeypatch, doc_health, {
        "operator_resume_agent": "Clears a pause. Loop cooldowns are independent "
                                 "controls and remain enforced in both postures.",
    })
    assert any("#3436" in w for w in warnings), warnings


@pytest.mark.parametrize(
    "claim",
    [
        "`supersede` links require the AGE backend.",
        "prefer a linked correction or `supersede` (which needs the AGE backend)",
    ],
)
def test_flags_plural_and_needs_age_backend_claims(
    tmp_path, monkeypatch, doc_health, claim
):
    warnings = _warnings(tmp_path, monkeypatch, doc_health, claim)
    assert any("Apache AGE is retired" in w for w in warnings), warnings


@pytest.mark.parametrize(
    "claim",
    [
        "The live check-in handler uses lifetime fleet strategic bins.",
        "The handler's calibration input is lifetime fleet strategic error.",
        "the agent-scoped candidate is measurement-only.",
        "Its deployed calibration input is a lifetime fleet strategic aggregate.",
    ],
)
def test_flags_retired_fleet_strategic_i_calibration_claims(
    tmp_path, monkeypatch, doc_health, claim
):
    warnings = _warnings(tmp_path, monkeypatch, doc_health, claim)
    assert any("UNITARES_PER_AGENT_I_CALIBRATION=1" in w for w in warnings), warnings


def test_governance_glossary_is_a_contested_surface(doc_health):
    assert "src/governance_glossary.py" in doc_health._CONTESTED_EXTRA_SURFACES
