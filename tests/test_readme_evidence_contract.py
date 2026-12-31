"""Regression guards for the root README's product/evidence boundary."""

from __future__ import annotations

import json
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
README = (ROOT / "README.md").read_text()
PYPI_README = (ROOT / "unitares" / "README.md").read_text()
PRODUCT_DEFINITION = (ROOT / "docs" / "PRODUCT_DEFINITION.md").read_text()
EVIDENCE = (ROOT / "docs" / "EVIDENCE_AND_LIMITS.md").read_text()
NORMALIZED_EVIDENCE = " ".join(EVIDENCE.split())


def test_readme_leads_with_the_product_and_earned_capabilities() -> None:
    assert "Accountability infrastructure for long-running AI agents" in README
    does = README.split("## What UNITARES does\n", 1)[1].split("\n## ", 1)[0]
    for capability in (
        "Shared findings",
        "File claims",
        "Reviews that last",
        "Second opinions",
        "Results on record",
    ):
        assert f"**{capability}.**" in does
    # The names say what an agent can do; the product page keeps the terms.
    for term in ("claims and evidence", "outcomes", "reconstruction"):
        assert term in PRODUCT_DEFINITION


def test_readme_commands_are_copyable_and_offer_one_install() -> None:
    install = README.split("## Install\n", 1)[1].split("\n## ", 1)[0]
    blocks = [part.split("```", 1)[0].strip() for part in install.split("```bash\n")[1:]]
    assert blocks == [
        "uvx unitares",
        "agy mcp add unitares uvx unitares",
        "claude mcp add unitares --scope user -- uvx unitares",
        "codex mcp add unitares -- uvx unitares",
        "hermes mcp add unitares --command uvx --args unitares",
        "opencode mcp add --global unitares -- uvx unitares",
    ]
    pypi_blocks = [part.split("```", 1)[0].strip() for part in PYPI_README.split("```bash\n")[1:]]
    assert pypi_blocks == blocks
    assert "## Try it" not in README
    # Warn plugin users before interactive uvx registration and manual claude/codex mcp add.
    for surface in (install, PYPI_README):
        lower = surface.lower()
        assert "without hooks" in lower and "http://localhost:8767/mcp/" in lower
        assert "clients by number" in lower and "`1,3`" in lower
        assert "type `all`, or press enter to skip" in lower
        assert "enter accepts every client named" in lower and "answer `n` to skip" in lower
        assert "hermes plugins install" not in lower
        assert "install_agy_hooks" not in lower and "install_codex_hooks" not in lower
        assert lower.index("leave that client unselected") < lower.index("```bash\nuvx unitares")
        assert lower.index("skip `claude mcp add`") < lower.index("claude mcp add unitares --scope user -- uvx unitares")
    assert "Try it in two sessions:" in install


def test_install_pages_explain_which_file_checks_are_automatic() -> None:
    for page in (README, PYPI_README):
        assert "02-install.md#what-your-version-supports" in page
        assert "offers edit leases by default" in page or "offers leases by default" in page
        assert "optional client hooks" in page or "[Edit hooks]" in page
        assert "On a server that lists `file_claim`" in page or "On [servers with `file_claim`]" in page


def test_definition_and_instrument_live_on_the_product_page() -> None:
    assert "docs/PRODUCT_DEFINITION.md#how-it-fits-together" in README
    assert "## How it fits together" in PRODUCT_DEFINITION
    assert "Digital proprioception" in PRODUCT_DEFINITION


def test_readme_says_what_asking_another_model_needs() -> None:
    """Say which install can ask the signed-in Claude, Codex and Antigravity tools."""
    section = README.split("## Ask another model\n", 1)[1].split("\n## ", 1)[0]
    assert "docs/guides/CONSULT.md" in section
    assert "one-command install" in section and "With Docker, it asks a local model" in section


def test_readme_links_to_evidence_instead_of_repeating_the_ledger() -> None:
    assert "[Evidence and limits](docs/EVIDENCE_AND_LIMITS.md)" in README
    assert "[Reviewer Guide](docs/REVIEWER_GUIDE.md)" in README
    assert "## Evidence and limits" not in README
    assert "### Current claim status" not in README
    assert "Predictive lift |" not in README
    assert "Incident prevention or benefit from pausing |" not in README


def test_detailed_qualifications_remain_on_the_evidence_surface() -> None:
    """Keep deployment and trust limits, not a particular section structure."""
    for phrase in (
        "single-operator deployment",
        "agents also help build the system",
        "trust boundary is one operator and its explicitly trusted issuer",
        "Multi-issuer trust requires lease principals to retain both issuer and subject",
    ):
        assert phrase in NORMALIZED_EVIDENCE
    for reference in (
        "operations/DEPLOYMENT_DATA_CAVEAT.md",
        "proposals/archive/federation-trust-decisions-2026-09-25.md",
        "UNIFIED_ARCHITECTURE.md",
    ):
        assert reference in EVIDENCE


def test_readme_stays_a_landing_page() -> None:
    assert "make demo" not in README
    assert "make coordination-demo" not in README
    assert "dialectic-mediated review" not in README
    assert "cannot be described as clean single-read blinding" not in README


def test_readme_offers_a_no_install_path_and_complements_git_and_handoffs() -> None:
    demo = "https://cirwel.github.io/unitares/demo.html"
    assert README.count(demo) >= 2
    assert README.index(demo) < README.index("## Install")
    assert "Do not install UNITARES" not in README
    assert "works alongside Git, issue trackers, handoff notes" in README


def test_pypi_readme_carries_mcp_registry_ownership_marker() -> None:
    """Keep the PyPI ownership marker pinned to server.json's name for registry package validation."""
    server_name = json.loads((ROOT / "server.json").read_text(encoding="utf-8"))["name"]
    assert f"<!-- mcp-name: {server_name} -->" in PYPI_README
