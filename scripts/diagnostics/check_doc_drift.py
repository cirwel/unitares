"""
Fail fast on a small set of stale phrases in active docs.

This is intentionally narrow: it guards against high-impact contradictions
that have already caused agents to surface outdated architecture claims.
"""

from __future__ import annotations

import re
import json
from datetime import date, datetime
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[2]

# Freshness ceiling: a doc that carries a "Last Updated" / "Last reviewed"
# stamp is claiming its content was verified on that date. Beyond this age
# the claim is stale — re-verify the content and restamp, or archive the doc
# (docs/proposals/archive/). Docs without a stamp are not checked here;
# REQUIRED_STATUS_PREFIX governs which docs must carry markers at all.
MAX_STAMP_AGE_DAYS = 120

# Preserved-as-written records keep their original stamps by design.
FRESHNESS_EXEMPT_DIRS = ("docs/proposals/archive/",)
FRESHNESS_EXEMPT_NAME = re.compile(r"20\d{2}-\d{2}")

# Known-stale docs with a rewrite tracked in an issue. An entry suppresses the
# failure (a warning still prints); the rewrite PR removes the entry. An entry
# whose doc is no longer stale fails the check so the list cannot rot.
STALE_STAMP_BURNDOWN: dict[str, str] = {}

_STAMP_RE = re.compile(
    r"^\**Last (?:Updated|reviewed)[:*]+\s*(?P<stamp>[A-Za-z0-9, -]+)",
    re.IGNORECASE | re.MULTILINE,
)


def parse_stamp_date(raw: str) -> date | None:
    """Parse the leading date out of a freshness stamp, ISO or 'Month D, YYYY'."""
    head = raw.strip()
    iso = re.match(r"\d{4}-\d{2}-\d{2}", head)
    if iso:
        return datetime.strptime(iso.group(0), "%Y-%m-%d").date()
    prose = re.match(r"[A-Z][a-z]+ \d{1,2}, \d{4}", head)
    if prose:
        return datetime.strptime(prose.group(0), "%B %d, %Y").date()
    return None


def freshness_failures(root: Path, today: date) -> list[str]:
    failures: list[str] = []
    candidates = sorted(root.glob("docs/**/*.md"))
    for path in candidates:
        if not path.exists():
            continue
        rel = path.relative_to(root).as_posix()
        if rel.startswith(FRESHNESS_EXEMPT_DIRS):
            continue
        if FRESHNESS_EXEMPT_NAME.search(path.name):
            continue
        match = _STAMP_RE.search(path.read_text(encoding="utf-8"))
        if not match:
            continue
        stamp = parse_stamp_date(match.group("stamp"))
        if stamp is None:
            continue
        age = (today - stamp).days
        stale = age > MAX_STAMP_AGE_DAYS
        if rel in STALE_STAMP_BURNDOWN:
            if stale:
                print(
                    f" ! {rel}: stale stamp {stamp.isoformat()} tolerated, "
                    f"rewrite tracked in {STALE_STAMP_BURNDOWN[rel]}"
                )
            else:
                failures.append(
                    f"{rel}: no longer stale; remove its STALE_STAMP_BURNDOWN entry"
                )
        elif stale:
            failures.append(
                f"{rel}: freshness stamp {stamp.isoformat()} is {age} days old "
                f"(> {MAX_STAMP_AGE_DAYS}); re-verify and restamp, or archive"
            )
    return failures


ACTIVE_DOC_CHECKS = {
    "docs/guides/START_HERE.md": [
        "System operates on agent-reported inputs.",
    ],
    "docs/UNIFIED_ARCHITECTURE.md": [
        "- `complexity` — self-reported cognitive load [0, 1]",
    ],
    # The always-loaded agent bootstraps introduced UNITARES as an EISV framework
    # until 2026-10-10, so every session started from the retired framing.
    "CLAUDE.md": ["A behavioral governance framework for AI agents"],
    "AGENTS.md": ["A behavioral governance framework for AI agents"],
}

REQUIRED_STATUS_PREFIX = {
    "docs/dev/CIRCUIT_BREAKER_DIALECTIC.md": "Status:",
    "docs/UNIFIED_ARCHITECTURE.md": "Status:",
    "docs/guides/TROUBLESHOOTING.md": "Status:",
    "docs/guides/START_HERE.md": "Status:",
    "docs/operations/OPERATOR_RUNBOOK.md": "Status:",
    "docs/dev/CANONICAL_SOURCES.md": "Status:",
    "docs/operations/database_architecture.md": "Status:",
    "docs/operations/DEFINITIVE_PORTS.md": "Status:",
    "docs/guides/CIRS_PROTOCOL.md": "Status:",
    "docs/dev/TOOL_REGISTRATION.md": "Status:",
}

MAX_LINES = {
    "docs/guides/START_HERE.md": 80,
    "docs/operations/database_architecture.md": 80,
    "docs/operations/DEFINITIVE_PORTS.md": 60,
    "README.md": 160,
}

# The root README is static; releases and the maintainer deployment are not.
# It links to the surfaces that carry those facts (release notes, the install
# manual, the production snapshot) instead of restating values a release or a
# day of traffic would make wrong. Badge image URLs are exempt.
README_VOLATILE_PATTERNS: tuple[tuple[str, str], ...] = (
    ("release version", r"\bv?\d+\.\d+\.\d+\b"),
    (
        "count of changing things",
        r"\b\d[\d,.]*\+?(?:\s*(?:k|million|thousand))?(?:\s+[\w/-]+){0,3}?\s+"
        r"(?:tools|tests|agents|identities|events|rows|windows|check-ins|sessions|discoveries)\b",
    ),
    ("running-since claim", r"\b(?:running|run|operated|operating)\b[^.\n]{0,40}\bsince\b"),
)


# One product category for every public surface, so a wording pass on one of
# them cannot quietly rename the product. Changing the category is an edit here.
PRODUCT_CATEGORY: tuple[str, tuple[str, ...]] = ("product category", ("federation kernel",))

# Since 2026-09-25 the headline sentence also carries the noun's scope (docs/dev/
# CANONICAL_SOURCES.md, "Public product sentence" row): without this pin, a later
# edit could drop "single-operator" from any one of the five surfaces below and
# every other check would still pass.
SINGLE_OPERATOR_SCOPE: tuple[str, tuple[str, ...]] = ("single-operator scope", ("single-operator",))

# The public tagline, settled 2026-09-16 and owned by README.md.
# Surfaces that introduce the product carry it verbatim; the registry row in
# docs/dev/CANONICAL_SOURCES.md is the prose record. Declared once here so a
# surface cannot be aligned to a near-miss of it.
CANONICAL_TAGLINE: tuple[str, tuple[str, ...]] = (
    "canonical tagline",
    ("Accountability infrastructure for long-running AI agents",),
)

# The root README is the concise product surface. Detailed qualifications live
# in the linked product, capability, and evidence documents rather than being
# repeated beside every earned claim on the landing page.
PUBLIC_POSITIONING_CHECKS: dict[str, list[tuple[str, tuple[str, ...]]]] = {
    # The README says what the product does in plain words. The category noun, its
    # scope and the definition that carries them are on docs/PRODUCT_DEFINITION.md,
    # which the README links to; tests/test_readme_evidence_contract.py holds the
    # README's own capability list.
    "README.md": [CANONICAL_TAGLINE],
    "docs/PRODUCT_DEFINITION.md": [
        PRODUCT_CATEGORY,
        SINGLE_OPERATOR_SCOPE,
        (
            "what single-operator means",
            (
                # Whole and verbatim: cirwel.org prints it and checks it here.
                "The operator is whoever administers a deployment, one person or a team "
                "holding its operator credentials, so \"single-operator\" means one "
                "administrative root, not one user.",
            ),
        ),
        (
            "public definition",
            (
                "Its single-operator federation kernel connects independent runtimes to "
                "one operator-controlled server over MCP or HTTP",
            ),
        ),
        ("claims and evidence", ("claims and evidence",)),
        ("review", ("review",)),
        ("outcomes", ("outcomes",)),
        ("reconstruction", ("reconstruction",)),
        (
            "single authority boundary",
            ("one operator-controlled server and authority domain",),
        ),
        (
            "no cross-server replication",
            ("replicates state across independent servers",),
        ),
        (
            "check-in text retention limit",
            ("bounded excerpt of its report text",),
        ),
    ],
    "docs/CAPABILITIES_AND_DEPLOYMENT.md": [
        PRODUCT_CATEGORY,
        SINGLE_OPERATOR_SCOPE,
        ("claims and evidence", ("claims and evidence",)),
        ("review", ("review",)),
        ("outcomes", ("outcomes",)),
        ("reconstruction", ("reconstruction",)),
        (
            "single authority boundary",
            ("one operator-controlled server and authority domain",),
        ),
        (
            "check-in text retention limit",
            (
                "bounded excerpt of its report text",
            ),
        ),
        (
            "AGE replacement-link boundary",
            ("AGE enables graph-specific behavior, including replacement-link",),
        ),
        ("provider-hosted Glama boundary", ("private provider-hosted Glama bundle",)),
    ],
    "src/tool_modes.py": [
        PRODUCT_CATEGORY,
        SINGLE_OPERATOR_SCOPE,
        ("claims and evidence", ("claims and evidence",)),
        ("review", ("review",)),
        ("outcomes", ("outcomes",)),
        ("reconstruction", ("reconstruction",)),
        (
            "single authority boundary",
            ("one operator-controlled server and authority domain",),
        ),
        (
            "no cross-server replication",
            ("does not replicate state across independent servers",),
        ),
        (
            "check-in text retention limit",
            ("bounded excerpt of its report text",),
        ),
        (
            "AGE replacement-link boundary",
            ("replacement-link traversal requires the AGE backend",),
        ),
        (
            "discovery-readiness boundary",
            ("advertising a tool does not establish dependency readiness",),
        ),
    ],
    "pyproject.toml": [
        PRODUCT_CATEGORY,
        SINGLE_OPERATOR_SCOPE,
        ("claims and evidence", ("claims and evidence",)),
        ("review", ("review",)),
        ("outcomes", ("outcomes",)),
        ("reconstruction", ("reconstruction",)),
    ],
    "docs/deployment/glama.md": [
        ("self-hostable product", ("self-hostable, single-operator federation kernel",)),
        ("provider-hosted deployment", ("private provider-hosted deployment",)),
        ("fresh-process identity", ("fresh processes receive fresh identities",)),
        ("external-processing boundary", ("optional inference and integrations",)),
    ],
    # Citation metadata is a reader-facing surface: GitHub renders the software
    # title in "Cite this repository" and archives index it. It carried a
    # retired tagline until 2026-09-16 because the contested-claims scan walks
    # .md only and nothing else looked here.
    "CITATION.cff": [CANONICAL_TAGLINE],
    # The generated Pages landing is the evaluator's other front door.
    "docs/public-site/index.md": [CANONICAL_TAGLINE],
    # Agent-facing surfaces. Agents are the primary users, and these are what a
    # session reads before anything public: the bootstraps load on every turn and
    # the skills introduce the product. Unpinned until 2026-10-10, they still led
    # with a retired EISV-first framing while every public surface had moved on.
    "CLAUDE.md": [CANONICAL_TAGLINE, PRODUCT_CATEGORY, SINGLE_OPERATOR_SCOPE],
    "AGENTS.md": [CANONICAL_TAGLINE, PRODUCT_CATEGORY, SINGLE_OPERATOR_SCOPE],
    "skills/unitares-governance/SKILL.md": [CANONICAL_TAGLINE, PRODUCT_CATEGORY],
    "skills/governance-fundamentals/SKILL.md": [CANONICAL_TAGLINE, PRODUCT_CATEGORY],
}


# A bounded regression check for contradictory summaries already found on
# current front doors. Historical studies, registered protocols and archives
# retain their wording; this is not a repository-wide terminology ban.
EISV_FRAMING_OWNER = "docs/EISV_COMPUTATION.md#role-runtime-and-evidence"
EISV_FRAMING_PUBLIC_OWNER = f"https://github.com/cirwel/unitares/blob/master/{EISV_FRAMING_OWNER}"
EISV_FRAMING_SURFACES = (
    "README.md",
    "docs/PRODUCT_DEFINITION.md",
    "docs/UNIFIED_ARCHITECTURE.md",
    "docs/SCOPE_AND_THREAT_MODEL.md",
    "docs/REVIEWER_GUIDE.md",
    "docs/ontology/glossary.md",
    "AGENTS.md",
    "CLAUDE.md",
    "skills/dialectic-reasoning/SKILL.md",
    "skills/governance-fundamentals/SKILL.md",
    "skills/unitares-governance/SKILL.md",
)
EISV_FRAMING_LINK_SURFACES = (
    "README.md",
    "AGENTS.md",
    "CLAUDE.md",
    "skills/dialectic-reasoning/SKILL.md",
    "skills/governance-fundamentals/SKILL.md",
    "skills/unitares-governance/SKILL.md",
)
EISV_FRAMING_PATTERNS = (
    ("roadmap optionality stated as current runtime", r"\btwo optional pieces sit around the record\b"),
    ("roadmap optionality stated as current runtime", r"\boptional behavioral-state instrument\b"),
    ("diagram implies optional execution", r"\brecommendation;\s*optional\b"),
    ("discourages contesting instrument interpretation", r"\bdenying it undermines your credibility\b"),
    ("metric target offered without an evidence rationale", r"\bentropy below x within y check-ins\b"),
    (
        "numerical reading used to dismiss a challenge",
        r"\bignoring the metrics\s*:\s*arguing against a pause while your entropy "
        r"is near 1\.0 and energy is at 0\.3\b",
    ),
)
EISV_DESCRIPTION_KEYS = ("process_agent_update", "simulate_update")
EISV_DESCRIPTION_PATTERNS = (
    ("behavioral V mislabeled Void", r"\bvoid\s*\(\s*v\s*\)"),
    ("behavioral V mislabeled Void", r"[\"']v[\"']\s*:\s*[\"']void[\"']"),
    ("research interpretation stated as a measured signal", r"\bprimary physics signal\b"),
)


def _eisv_framing_text(raw: str) -> str:
    rendered = re.sub(r"(?m)^\s*>\s?", "", raw)
    rendered = re.sub(r"[`*_]", "", rendered)
    return " ".join(rendered.split()).casefold()


def eisv_framing_failures(root: Path) -> list[str]:
    """Keep current summaries linked to their owner and catch known drift."""
    failures: list[str] = []
    owner_path, owner_anchor = EISV_FRAMING_OWNER.split("#", 1)
    owner = (root / owner_path).resolve()
    owner_text = owner.read_text(encoding="utf-8") if owner.exists() else ""
    headings = re.findall(r"(?m)^#{1,6}\s+(.+?)\s*#*\s*$", owner_text)
    anchors = {
        re.sub(r"[^\w\s-]", "", heading.casefold()).strip().replace(" ", "-")
        for heading in headings
    }
    if owner_anchor not in anchors:
        failures.append(f"{EISV_FRAMING_OWNER}: missing EISV framing owner heading")

    for rel_path in EISV_FRAMING_SURFACES:
        path = root / rel_path
        if not path.exists():
            failures.append(f"{rel_path}: missing current EISV framing surface")
            continue
        raw = path.read_text(encoding="utf-8")
        normalized = _eisv_framing_text(raw)
        for label, pattern in EISV_FRAMING_PATTERNS:
            if re.search(pattern, normalized):
                failures.append(
                    f"{rel_path}: EISV framing drift ({label}); use {EISV_FRAMING_OWNER}"
                )
        if rel_path in EISV_FRAMING_LINK_SURFACES:
            links = re.findall(r"\]\(([^\s)]+)(?:\s+\"[^\"]*\")?\)", raw)
            if rel_path.startswith("skills/"):
                # Skills are also mirrored and served as raw Markdown over MCP.
                linked = EISV_FRAMING_PUBLIC_OWNER in links
                expected_owner = EISV_FRAMING_PUBLIC_OWNER
            else:
                linked = any(
                    "#" in link
                    and not link.startswith("/")
                    and "://" not in link
                    and link.rsplit("#", 1)[1] == owner_anchor
                    and (path.parent / link.rsplit("#", 1)[0]).resolve() == owner
                    for link in links
                )
                expected_owner = EISV_FRAMING_OWNER
            if not linked:
                failures.append(f"{rel_path}: missing link to EISV framing owner {expected_owner}")

    for ref_path in sorted(root.glob("skills/*/references/*.md")):
        if not ref_path.is_file():
            continue
        rel_ref = ref_path.relative_to(root).as_posix()
        normalized_ref = _eisv_framing_text(ref_path.read_text(encoding="utf-8"))
        for label, pattern in EISV_FRAMING_PATTERNS:
            if re.search(pattern, normalized_ref):
                failures.append(
                    f"{rel_ref}: EISV framing drift ({label}); use {EISV_FRAMING_OWNER}"
                )

    descriptions_path = root / "src/tool_descriptions.json"
    if descriptions_path.exists():
        descriptions = json.loads(descriptions_path.read_text(encoding="utf-8"))
        for key in EISV_DESCRIPTION_KEYS:
            normalized = _eisv_framing_text(descriptions.get(key, ""))
            for label, pattern in EISV_DESCRIPTION_PATTERNS:
                if re.search(pattern, normalized):
                    failures.append(
                        f"src/tool_descriptions.json:{key}: EISV framing drift ({label}); "
                        f"use {EISV_FRAMING_OWNER}"
                    )
    return failures


def readme_volatility_failures(root: Path) -> list[str]:
    """Return README paragraphs that state a release version, live count, or uptime."""
    failures: list[str] = []
    path = root / "README.md"
    if not path.exists():
        return failures
    lines = path.read_text(encoding="utf-8").splitlines()
    # Scan whole paragraphs so a number wrapped onto the next line still matches.
    start = 0
    for end in range(len(lines) + 1):
        if end < len(lines) and lines[end].strip():
            continue
        paragraph = " ".join(lines[start:end])
        prose = " ".join(re.sub(r"https?://\S+", "", paragraph).split())
        for label, pattern in README_VOLATILE_PATTERNS:
            match = re.search(pattern, prose, flags=re.IGNORECASE)
            if match:
                failures.append(
                    f"README.md:{start + 1}: {label} {match.group(0)!r}; link the surface that owns it"
                )
        start = end + 1
    return failures


def public_positioning_failures(root: Path) -> list[str]:
    """Return missing public concepts/caveats after whitespace normalization."""
    failures: list[str] = []
    for rel_path, requirements in PUBLIC_POSITIONING_CHECKS.items():
        path = root / rel_path
        if not path.exists():
            failures.append(f"{rel_path}: missing public positioning surface")
            continue
        raw = path.read_text(encoding="utf-8")
        # Blockquote markers recur on each wrapped source line but are not part
        # of the rendered sentence the positioning contract is checking.
        rendered_text = re.sub(r"(?m)^\s*>\s?", "", raw)
        normalized = " ".join(rendered_text.split()).casefold()
        for label, alternatives in requirements:
            if not any(
                " ".join(term.split()).casefold() in normalized for term in alternatives
            ):
                failures.append(
                    f"{rel_path}: missing public positioning requirement {label!r}"
                )
    return failures


def main() -> int:
    failures: list[str] = []

    for rel_path, banned_phrases in ACTIVE_DOC_CHECKS.items():
        path = REPO_ROOT / rel_path
        text = path.read_text(encoding="utf-8")
        for phrase in banned_phrases:
            if phrase in text:
                failures.append(f"{rel_path}: stale phrase present -> {phrase!r}")

    for rel_path, prefix in REQUIRED_STATUS_PREFIX.items():
        path = REPO_ROOT / rel_path
        text = path.read_text(encoding="utf-8")
        if prefix not in text:
            failures.append(f"{rel_path}: missing required status marker {prefix!r}")

    for rel_path, max_lines in MAX_LINES.items():
        path = REPO_ROOT / rel_path
        line_count = len(path.read_text(encoding="utf-8").splitlines())
        if line_count > max_lines:
            failures.append(
                f"{rel_path}: too long ({line_count} lines > {max_lines}); keep it as a thin entrypoint"
            )

    canonical_doc = REPO_ROOT / "docs" / "dev" / "CANONICAL_SOURCES.md"
    if not canonical_doc.exists():
        failures.append("docs/dev/CANONICAL_SOURCES.md: missing canonical source map")

    failures.extend(freshness_failures(REPO_ROOT, date.today()))
    failures.extend(public_positioning_failures(REPO_ROOT))
    failures.extend(readme_volatility_failures(REPO_ROOT))
    failures.extend(eisv_framing_failures(REPO_ROOT))

    if failures:
        print("Doc drift check failed:")
        for failure in failures:
            print(f" - {failure}")
        return 1

    print("Doc drift check passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
