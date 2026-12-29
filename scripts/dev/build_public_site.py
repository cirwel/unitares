#!/usr/bin/env python3
"""Build the public UNITARES site from canonical repository markdown.

Single-source by construction: this renders ``docs/public-site/index.md``,
``docs/public-site/decision-retrieval.md``,
``docs/public-site/demo.md`` (filled from the accountability-journey test
fixture), ``docs/ontology/glossary.md``, and the latest
``glossary-drift-audit-*.md`` directly to HTML, and generates the interactive glossary viewer from a
structured parse of the same ``glossary.md`` (``scripts/dev/glossary_data.py``).
It never holds its own copy of the page content, so the published site cannot
drift from the repository markdown.

Usage:
    python3 scripts/dev/build_public_site.py [--out build/public-site] [--cname unitares.cirwel.org]

Dependencies: the pure-Python ``markdown`` package (free; no model API).
Deployed to GitHub Pages by .github/workflows/public-pages.yml.
"""

from __future__ import annotations

import argparse
import html
import json
import re
import shutil
import sys
from collections import Counter
from pathlib import Path

try:
    import markdown
except ImportError:  # pragma: no cover - surfaced clearly in CI
    print("error: the 'markdown' package is required (pip install markdown).", file=sys.stderr)
    raise SystemExit(1)

sys.path.insert(0, str(Path(__file__).resolve().parent))
from glossary_data import parse_glossary  # noqa: E402

PROJECT_ROOT = Path(__file__).resolve().parents[2]
ONTOLOGY = PROJECT_ROOT / "docs" / "ontology"
SITE = PROJECT_ROOT / "docs" / "public-site"
FAVICON = SITE / "favicon.svg"
REPO_URL = "https://github.com/cirwel/unitares"
# The demo page tells one incident. Its quoted facts, record ids and link names
# come from the fixture the accountability-journey test runs against, the build
# fails on any it cannot fill, and public-pages.yml redeploys when the fixture
# changes. The narration between them is hand-written.
JOURNEY_FIXTURE = PROJECT_ROOT / "tests" / "accountability_journey" / "incident-v0.json"
DEMO_LINKS = {
    "fixture_blob": f"{REPO_URL}/blob/master/tests/accountability_journey/incident-v0.json",
    "result_blob": f"{REPO_URL}/blob/master/docs/evaluations/accountability-journey/result-v0.md",
    "evidence_blob": f"{REPO_URL}/blob/master/docs/EVIDENCE_AND_LIMITS.md",
    "walkthrough_blob": f"{REPO_URL}/blob/master/docs/guides/AGENT_SESSION_WALKTHROUGH.md",
}

SITE_URL = "https://cirwel.github.io/unitares/"
PAGE_TEMPLATE = SITE / "page.template.html"
ASSETS = PROJECT_ROOT / "docs" / "assets"
SITE_ASSETS = ("dashboard-preview-light.png", "dashboard-preview-dark.png", "social-preview.png")

# One sentence of framing under the glossary's title, so a cold visitor is not
# dropped straight into internal vocabulary.
GLOSSARY_INTRO = (
    '<p class="lead">What each UNITARES term means, defined by the question it answers. '
    'To look one up, <a href="glossary-viewer.html">search the glossary</a>.</p>'
)


_REL_MD_LINK_RE = re.compile(r"\]\((?!https?://|mailto:|#)([^)\s#]+\.md)(#[^)\s]*)?\)")
_FENCE_LINE_RE = re.compile(r"^(\s*)(`{3,}|~{3,})")


def rewrite_repo_relative_links(md_text: str, source_dir: Path) -> str:
    """Rewrite relative .md links outside code fences to GitHub blob URLs."""
    root = PROJECT_ROOT.resolve()

    def _replace(match: re.Match[str]) -> str:
        rel_path, fragment = match.group(1), match.group(2) or ""
        target = (source_dir / rel_path).resolve()
        try:
            repo_rel = target.relative_to(root).as_posix()
        except ValueError:
            return match.group(0)
        return f"]({REPO_URL}/blob/master/{repo_rel}{fragment})"

    out_lines: list[str] = []
    in_fence = False
    fence_char = ""
    fence_len = 0
    for line in md_text.splitlines(keepends=True):
        fence_match = _FENCE_LINE_RE.match(line)
        if fence_match:
            marker = fence_match.group(2)
            if not in_fence:
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
            elif marker[0] == fence_char and len(marker) >= fence_len:
                in_fence = False
            out_lines.append(line)
            continue
        out_lines.append(line if in_fence else _REL_MD_LINK_RE.sub(_replace, line))
    return "".join(out_lines)


_HASH_NOT_HEADING_RE = re.compile(r"^(#{1,6})(?=[^#\s])")


def escape_non_heading_hashes(md_text: str) -> str:
    """Escape line-leading ``#3463``, which GitHub reads as text.

    Python-Markdown accepts a heading with no space after the hash, so a
    wrapped line that starts with a PR number was published as a page title.
    """
    out_lines: list[str] = []
    fence = ""
    for line in md_text.splitlines(keepends=True):
        marker = _FENCE_LINE_RE.match(line)
        if marker:
            run = marker.group(2)
            if not fence:
                fence = run
            elif run[0] == fence[0] and len(run) >= len(fence):
                fence = ""
        elif not fence:
            line = _HASH_NOT_HEADING_RE.sub(r"\\\1", line)
        out_lines.append(line)
    return "".join(out_lines)


def github_slug(value: str, separator: str) -> str:
    """Heading ids as GitHub makes them, so one ``#anchor`` works in both places."""
    return re.sub(r"[^\w\- ]", "", value.strip().lower()).replace(" ", separator)


def render_with_toc(md_text: str, source_dir: Path | None = None) -> tuple[str, list[dict]]:
    """Render markdown to HTML and return it with its heading tree."""
    if source_dir is not None:
        md_text = rewrite_repo_relative_links(md_text, source_dir)
    md = markdown.Markdown(
        extensions=["tables", "fenced_code", "toc", "attr_list", "sane_lists", "md_in_html"],
        extension_configs={"toc": {"slugify": github_slug}},
        output_format="html5",
    )
    body = md.convert(escape_non_heading_hashes(md_text))
    body = body.replace("<table>", '<div class="tablewrap"><table>').replace("</table>", "</table></div>")
    return body, md.toc_tokens


def render(md_text: str, source_dir: Path | None = None) -> str:
    return render_with_toc(md_text, source_dir)[0]


def style_front_matter(body: str) -> str:
    """Set the ``**Label:** value`` lines under a document's title one per row."""

    def _rows(match: re.Match[str]) -> str:
        rows = re.split(r"\n(?=<strong>[^<]+:</strong>)", match.group(2))
        return match.group(1) + '<div class="meta">' + "".join(f"<div>{row}</div>" for row in rows) + "</div>"

    return re.sub(
        r"(</h1>\s*)<p>(<strong>[^<]+:</strong>.*?)</p>", _rows, body, count=1, flags=re.S
    )


def short_heading(name: str) -> str:
    """``substrate — three distinct questions`` is listed as ``substrate``."""
    return re.split(r" — |: | \(", name, maxsplit=1)[0]


def render_toc(tokens: list[dict]) -> str:
    """Contents list for a long document, from its h2 and h3 headings."""

    def _list(items: list[dict], shorten: bool) -> str:
        rows = []
        for item in items:
            name = short_heading(item["name"]) if shorten else item["name"]
            children = _list(item["children"], True) if item["children"] and item["level"] == 2 else ""
            rows.append(f'<li><a href="#{item["id"]}">{name}</a>{children}</li>')
        return "<ul>" + "".join(rows) + "</ul>"

    sections = tokens[0]["children"] if len(tokens) == 1 else tokens
    # Open without JavaScript; folded on narrow screens, where it would push
    # the document off the first screen.
    return (
        '<details class="toc" open><summary>Contents</summary><nav aria-label="Contents">'
        + _list(sections, False)
        + "</nav></details><script>if(matchMedia('(max-width:900px)').matches)"
        "document.querySelector('.toc').open=false;</script>"
    )


def glossary_subnav(current: str) -> str:
    pages = (("glossary.html", "Full text"), ("glossary-viewer.html", "Search"), ("drift-audit.html", "Drift audit"))
    links = "".join(
        f'<a href="{href}"{" aria-current=\"page\"" if href == current else ""}>{label}</a>'
        for href, label in pages
    )
    return f'<nav class="subnav" aria-label="Glossary">{links}</nav>'


def add_glossary_anchors(data: dict, tokens: list[dict]) -> dict:
    """Point every search entry at its place in the rendered glossary."""
    sections = {t["name"]: t for t in (tokens[0]["children"] if len(tokens) == 1 else tokens)}

    def _section(prefix: str) -> dict:
        for name, token in sections.items():
            if name.startswith(prefix):
                return token
        raise ValueError(f"glossary: no {prefix!r} section to link search entries to")

    by_term = {
        short_heading(html.unescape(t["name"])): t["id"]
        for t in _section("High-risk homonyms")["children"]
    }
    for entry in data["homonyms"]:
        anchor = by_term.get(entry["term"]) or by_term.get(short_heading(entry["term"]))
        if anchor is None:
            raise ValueError(f"glossary: no heading for the homonym {entry['term']!r}")
        entry["anchor"] = anchor
    for key, prefix in (("single_sense", "Single-sense"), ("open_gaps", "Open gaps")):
        for entry in data[key]:
            entry["anchor"] = _section(prefix)["id"]
    return data


def page(
    *,
    title: str,
    description: str,
    nav: str,
    source_path: str,
    body: str,
    canonical_url: str,
) -> str:
    """Fill the shared shell. ``nav`` names the section to mark as current."""
    text = PAGE_TEMPLATE.read_text(encoding="utf-8")
    values = {
        "TITLE": html.escape(title),
        "DESCRIPTION": html.escape(description),
        "CANONICAL_URL": html.escape(canonical_url, quote=True),
        "SITE_URL": SITE_URL,
        "REPO_URL": REPO_URL,
        "SOURCE_PATH": source_path,
        "SOURCE_URL": f"{REPO_URL}/blob/master/{source_path}",
    }
    for section in ("home", "demo", "study", "glossary"):
        values[f"NAV_{section.upper()}"] = ' class="active"' if section == nav else ""
    for key, value in values.items():
        text = text.replace(f"__{key}__", value)
    # Last, so nothing inside the page body is taken for a token.
    return text.replace("__BODY__", body)


def render_demo_md(demo_md: str, fixture: dict) -> str:
    """Fill demo.md's placeholders from the journey fixture.

    ``{{facts.<key>}}`` takes the oracle fact; ``{{relation.<name>}}`` takes a
    link name from the oracle's edges; ``{{questions_table}}`` lists each
    question with the answer and the UNITARES-arm record that holds it. Any
    placeholder left unfilled, a question no record answers, or an edge relation
    the page never names fails the build rather than publishing a gap.
    """
    facts = fixture["oracle"]["facts"]
    text = demo_md
    for key, value in facts.items():
        text = text.replace("{{facts.%s}}" % key, str(value))

    relations = {edge["relation"] for edge in fixture["oracle"].get("edges", [])}
    unnamed = sorted(r for r in relations if "{{relation.%s}}" % r not in text)
    if unnamed:
        raise ValueError(f"demo: docs/public-site/demo.md never names the fixture's {unnamed} links")
    for relation in relations:
        text = text.replace("{{relation.%s}}" % relation, relation)

    # The answer shown is the record's own value; one that disagrees with the
    # oracle fails the build rather than printing the oracle beside it.
    holders: dict[str, dict] = {}
    for record in fixture["arms"]["unitares"]["records"]:
        for key in record.get("facts", {}):
            holders.setdefault(key, record)
    rows = ["| Question | Answer from the record | Record |", "|---|---|---|"]
    for question in fixture["questions"]:
        key = question["fact_key"]
        if key not in holders:
            raise ValueError(f"demo: no record answers {question['question_id']!r}")
        record = holders[key]
        answer = record["facts"][key]
        if str(answer) != str(facts[key]):
            raise ValueError(
                f"demo: record {record['record_id']!r} answers {question['question_id']!r} "
                "differently from the oracle"
            )
        label = question["question_id"].replace("_", " ").capitalize() + "?"
        rows.append(f"| {label} | {answer} | `{record['record_id']}` |")
    text = text.replace("{{questions_table}}", "\n".join(rows))

    for name, url in DEMO_LINKS.items():
        text = text.replace("{%s}" % name, url)
    # Any {name} left over is a placeholder nobody filled, a typo included.
    if "{{" in text or re.search(r"\{[A-Za-z_][\w.]*\}", text):
        raise ValueError("demo: unfilled placeholder in docs/public-site/demo.md")
    return text


_DEMO_STEP_PROGRESSION: tuple[dict, ...] = (
    {
        "number": 1,
        "short_label": "Claim",
        "relations": ("authored",),
        "visible_records": ("identity-writer", "finding-original"),
        "show_reconstruction": False,
    },
    {
        "number": 2,
        "short_label": "Evidence",
        "relations": ("contradicts", "grades"),
        "visible_records": ("identity-writer", "finding-original", "outcome-evidence"),
        "show_reconstruction": False,
    },
    {
        "number": 3,
        "short_label": "Challenge",
        "relations": ("challenged",),
        "visible_records": ("identity-writer", "finding-original", "outcome-evidence", "review-challenge"),
        "show_reconstruction": False,
    },
    {
        "number": 4,
        "short_label": "Supersede",
        "relations": ("supersedes",),
        "visible_records": (
            "identity-writer",
            "finding-original",
            "outcome-evidence",
            "review-challenge",
            "finding-correction",
        ),
        "show_reconstruction": False,
    },
    {
        "number": 5,
        "short_label": "Reconstruct",
        "relations": ("authored", "contradicts", "grades", "challenged", "supersedes"),
        "visible_records": (
            "identity-writer",
            "finding-original",
            "outcome-evidence",
            "review-challenge",
            "finding-correction",
        ),
        "show_reconstruction": True,
    },
)

_NUMBERED_SECTION_RE = re.compile(r"^##\s+(\d+)\.\s+(.+?)\s*$", re.MULTILINE)
_UNSUPPORTED_BLOCK_MD_RE = re.compile(r"^\s*(?:[-*+]\s+|\d+\.\s+|#{1,6}\s+)")
_UNSUPPORTED_INLINE_MD_RE = re.compile(
    r"\[[^\]]+\]\([^)]+\)|\*\*|__|<[A-Za-z/!][^>]*>|(?<!\w)[*_](?=\S).+?(?<=\S)[*_](?!\w)"
)


def _strip_inline_code(text: str) -> str:
    return re.sub(r"`([^`]+)`", r"\1", text)


def _reject_unsupported_markdown(num: int, text: str) -> None:
    stripped = re.sub(r"`[^`]+`", "", text)
    if _UNSUPPORTED_INLINE_MD_RE.search(stripped):
        raise ValueError(
            f"demo-interactive: section {num} contains markdown syntax "
            f"unsupported by textContent: {text!r}"
        )


def _parse_demo_sections(demo_md: str) -> dict[int, tuple[str, str, str, str]]:
    """Extract numbered step sections (## 1. .. ## 5.) from filled demo.md.

    Returns ``{number: (title, lead_in, quote, detail)}`` where ``lead_in`` is
    the prose before any blockquote, ``quote`` is its plain-text content
    (empty when a section has none, such as step 5), and ``detail`` is the prose
    after the blockquote. Fails closed on duplicate section numbers or markdown
    constructs (links, emphasis, lists, sub-headings, inline HTML) that
    ``textContent`` would render literally.
    """
    matches = list(_NUMBERED_SECTION_RE.finditer(demo_md))
    sections: dict[int, tuple[str, str, str, str]] = {}
    for idx, match in enumerate(matches):
        num = int(match.group(1))
        if num in sections:
            raise ValueError(f"demo-interactive: duplicate section '## {num}.' in demo.md")
        raw_title = match.group(2).strip()
        _reject_unsupported_markdown(num, raw_title)
        title = _strip_inline_code(raw_title)
        start = match.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(demo_md)
        body = demo_md[start:end]
        # Stop at the next unnumbered heading (e.g. "## Working with Git...").
        next_h2 = re.search(r"^##\s+", body, re.MULTILINE)
        if next_h2 is not None:
            body = body[: next_h2.start()]
        lead_lines: list[str] = []
        quote_lines: list[str] = []
        detail_lines: list[str] = []
        seen_quote = False
        for raw in body.splitlines():
            line = raw.strip()
            if not line or line.startswith("|"):
                continue
            is_quote = line.startswith(">")
            if is_quote:
                line = line[1:].lstrip()
            if line.startswith(">") or _UNSUPPORTED_BLOCK_MD_RE.match(line):
                raise ValueError(
                    f"demo-interactive: section {num} contains markdown syntax "
                    f"unsupported by textContent: {line!r}"
                )
            if is_quote:
                seen_quote = True
                quote_lines.append(line)
            elif seen_quote:
                detail_lines.append(line)
            else:
                lead_lines.append(line)
        lead_joined = " ".join(lead_lines).strip()
        quote_joined = " ".join(quote_lines).strip()
        detail_joined = " ".join(detail_lines).strip()
        for prose in (lead_joined, quote_joined, detail_joined):
            _reject_unsupported_markdown(num, prose)
        lead_in = _strip_inline_code(lead_joined)
        quote = _strip_inline_code(quote_joined)
        detail = _strip_inline_code(detail_joined)
        sections[num] = (title, lead_in, quote, detail)
    return sections


def build_demo_interactive_payload(demo_md: str, fixture: dict) -> dict:
    """Build and fail-closed-validate the interactive demo widget payload.

    Shows the UNITARES arm narrated by ``demo.md``: step titles, lead-ins,
    blockquotes, and follow-up prose are parsed directly from the filled
    ``demo.md``; compact step-strip labels and record/relation progressions are
    declared in ``_DEMO_STEP_PROGRESSION`` and validated against ``fixture`` so
    duplicate record ids, renames, or uncovered records/relations fail the build.
    """
    sections = _parse_demo_sections(demo_md)
    facts = fixture["oracle"]["facts"]
    oracle_edges = fixture["oracle"].get("edges", [])
    oracle_pairs: dict[str, Counter[tuple[str, str]]] = {}
    for edge in oracle_edges:
        oracle_pairs.setdefault(edge["relation"], Counter())[(edge["source"], edge["target"])] += 1
    arms = fixture.get("arms", {})

    if "unitares" not in arms:
        raise ValueError("demo-interactive: missing 'unitares' arm in fixture")
    records = arms["unitares"].get("records", [])
    raw_ids = [r["record_id"] for r in records]
    record_ids = set(raw_ids)
    if len(record_ids) != len(raw_ids):
        raise ValueError("demo-interactive: duplicate record_id in 'unitares' arm")

    holders: dict[str, dict] = {}
    for rec in records:
        for key in rec.get("facts", {}):
            holders.setdefault(key, rec)
    for question in fixture.get("questions", []):
        key = question["fact_key"]
        if key not in holders:
            raise ValueError(
                f"demo-interactive: no UNITARES record answers {question['question_id']!r}"
            )
        if str(holders[key]["facts"][key]) != str(facts[key]):
            raise ValueError(
                f"demo-interactive: UNITARES record disagrees with oracle on {key!r}"
            )

    expected_nums = {spec["number"] for spec in _DEMO_STEP_PROGRESSION}
    extra_sections = sorted(set(sections) - expected_nums)
    if extra_sections:
        raise ValueError(
            f"demo-interactive: docs/public-site/demo.md has unmapped numbered section(s) {extra_sections}"
        )

    records_by_id = {r["record_id"]: r for r in records}
    covered_relations: set[str] = set()
    covered_records: set[str] = set()
    steps: list[dict] = []
    for spec in _DEMO_STEP_PROGRESSION:
        num = spec["number"]
        if num not in sections:
            raise ValueError(f"demo-interactive: docs/public-site/demo.md is missing section '## {num}.'")
        title, lead_in, quote, detail = sections[num]
        if not title or not lead_in:
            raise ValueError(f"demo-interactive: section {num} in demo.md has empty title or lead-in")
        if not spec["show_reconstruction"] and not quote:
            raise ValueError(f"demo-interactive: section {num} in demo.md is missing a blockquote")

        step_ids = list(spec["visible_records"])
        unknown_ids = [rid for rid in step_ids if rid not in record_ids]
        if unknown_ids:
            raise ValueError(
                f"demo-interactive: step {num} references unknown record(s) {unknown_ids}"
            )
        covered_records.update(step_ids)

        visible_edges: dict[str, list[dict]] = {}
        for rid in step_ids:
            for edge in records_by_id[rid].get("edges", []):
                rel = edge["relation"]
                if rel not in oracle_pairs:
                    raise ValueError(f"demo-interactive: record {rid!r} has an unknown edge relation {rel!r}")
                visible_edges.setdefault(rel, []).append(edge)

        step_edges = []
        for rel in spec["relations"]:
            if rel not in oracle_pairs:
                raise ValueError(f"demo-interactive: step {num} references unknown relation {rel!r}")
            edges = visible_edges.get(rel, [])
            if Counter((edge["source"], edge["target"]) for edge in edges) != oracle_pairs[rel]:
                raise ValueError(
                    f"demo-interactive: step {num} visible record edges for {rel!r} disagree with the oracle"
                )
            step_edges.extend(edges)
            covered_relations.add(rel)

        steps.append(
            {
                "number": num,
                "short_label": spec["short_label"],
                "title": title,
                "lead_in": lead_in,
                "quote": quote,
                "detail": detail,
                "edges": step_edges,
                "visible_records": step_ids,
                "show_reconstruction": spec["show_reconstruction"],
            }
        )

    missing_records = sorted(record_ids - covered_records)
    if missing_records:
        raise ValueError(
            f"demo-interactive: fixture record(s) {missing_records} are never shown in any step"
        )

    uncovered = sorted(oracle_pairs.keys() - covered_relations)
    if uncovered:
        raise ValueError(f"demo-interactive: fixture relation(s) {uncovered} are never shown in any step")

    return {
        "incident_id": fixture["incident"]["incident_id"],
        "records": records,
        "questions": fixture["questions"],
        "steps": steps,
    }


def inject_demo_interactive(demo_body: str, widget_html: str) -> str:
    """Insert ``widget_html`` right before the first ``<h2>`` in ``demo_body``.

    Fails closed if no ``<h2>`` heading is present rather than silently
    prepending the widget above ``<h1>``.
    """
    split_marker = "\n<h2"
    if split_marker not in demo_body:
        raise ValueError("demo-interactive: rendered demo.html has no <h2> section heading")
    intro_part, rest_part = demo_body.split(split_marker, 1)
    return f"{intro_part}\n{widget_html}\n<h2{rest_part}"


def fold_demo_text(demo_body: str) -> str:
    """Fold the numbered steps, which the widget above already tells.

    The text stays in the page: open without JavaScript, when a link points
    into it, and in print; otherwise one click away.
    """
    match = re.search(r'<h2 id="1-.*?(?=<h2 id="(?!\d))', demo_body, re.S)
    if match is None:
        raise ValueError("demo: rendered demo.html has no numbered steps to fold")
    folded = (
        '<details class="demo-text" id="demo-text" open><summary>Read all five steps as text</summary>\n'
        + match.group(0)
        + "</details>\n<script>(function(){var d=document.getElementById('demo-text');"
        "function sync(){var t=location.hash&&document.getElementById(decodeURIComponent(location.hash.slice(1)));"
        "if(t&&d.contains(t)){d.open=true;t.scrollIntoView();}}"
        "d.open=false;sync();addEventListener('hashchange',sync);"
        "addEventListener('beforeprint',function(){d.open=true;});})();</script>\n"
    )
    return demo_body[: match.start()] + folded + demo_body[match.end() :]


def render_demo_interactive(template: str, payload: dict) -> str:
    """Embed ``payload`` into the interactive demo template for an inline script.

    Escapes ``<``, ``>``, ``&``, and Unicode line separators so no payload string
    can terminate ``<script>`` or enter HTML script-data-double-escaped state
    (e.g. ``<!--<script``), and fails the build if the placeholder is missing.
    """
    placeholder = "__DEMO_DATA_JSON__"
    if placeholder not in template:
        raise ValueError("demo: docs/public-site/demo-interactive.template.html is missing __DEMO_DATA_JSON__")
    demo_data_json = (
        json.dumps(payload, ensure_ascii=False)
        .replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )
    return template.replace(placeholder, demo_data_json)


def latest_drift_audit() -> Path | None:
    audits = sorted(ONTOLOGY.glob("glossary-drift-audit-*.md"))
    return audits[-1] if audits else None


def build(out_dir: Path, cname: str | None) -> None:
    cname = cname.strip() if cname else None
    canonical_base = f"https://{cname}/" if cname else SITE_URL
    out_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(FAVICON, out_dir / "favicon.svg")
    for name in SITE_ASSETS:
        shutil.copyfile(ASSETS / name, out_dir / name)

    def _write(name: str, **fields: str) -> None:
        path = "" if name == "index.html" else name
        canonical_url = f"{canonical_base}{path}"
        out_dir.joinpath(name).write_text(
            page(canonical_url=canonical_url, **fields), encoding="utf-8"
        )

    _write(
        "index.html",
        title="UNITARES — open-source MCP server for shared agent memory & cross-model review",
        description=(
            "Accountability infrastructure for long-running AI agents. "
            "One shared record for your AI coding agents: what each one found, "
            "what is still open, and which files are taken."
        ),
        nav="home",
        source_path="docs/public-site/index.md",
        body=render((SITE / "index.md").read_text(encoding="utf-8"), source_dir=SITE),
    )

    _write(
        "decision-retrieval.html",
        title="UNITARES shared memory — Can a new agent tell what you decided?",
        description=(
            "We left a decision out of four of five handoffs. An internal case study of what "
            "fresh agents recovered with UNITARES and with T3 Code conversation search."
        ),
        nav="study",
        source_path="docs/public-site/decision-retrieval.md",
        body=render(
            (SITE / "decision-retrieval.md").read_text(encoding="utf-8"),
            source_dir=SITE,
        ),
    )

    # Read-only demo: one incident from the tested fixture, nothing to install.
    journey_fixture = json.loads(JOURNEY_FIXTURE.read_text(encoding="utf-8"))
    demo_md = render_demo_md((SITE / "demo.md").read_text(encoding="utf-8"), journey_fixture)
    demo_interactive = render_demo_interactive(
        (SITE / "demo-interactive.template.html").read_text(encoding="utf-8"),
        build_demo_interactive_payload(demo_md, journey_fixture),
    )
    _write(
        "demo.html",
        title="UNITARES demo: one incident, as the record holds it",
        description="Follow one incident from claim to correction, with nothing to install.",
        nav="demo",
        source_path="docs/public-site/demo.md",
        body=fold_demo_text(inject_demo_interactive(render(demo_md, source_dir=SITE), demo_interactive)),
    )

    # The glossary's three views share a row of links under the site nav.
    glossary_body, glossary_toc = render_with_toc(
        (ONTOLOGY / "glossary.md").read_text(encoding="utf-8"), source_dir=ONTOLOGY
    )
    glossary_body = style_front_matter(glossary_body).replace("</h1>", "</h1>\n" + GLOSSARY_INTRO, 1)
    _write(
        "glossary.html",
        title="UNITARES Glossary",
        description="What each UNITARES term means, defined by the question it answers.",
        nav="glossary",
        source_path="docs/ontology/glossary.md",
        body=(
            f'{glossary_subnav("glossary.html")}<div class="with-toc">{render_toc(glossary_toc)}'
            f"<article>{glossary_body}</article></div>"
        ),
    )

    # Search is generated from a structured parse of the same glossary.md, so it
    # holds no hand-maintained data copy (the retired
    # docs/ontology/glossary-viewer.html prototype did, and drifted).
    # "</" escaped so no glossary text can terminate the inline <script> block.
    data = add_glossary_anchors(parse_glossary(), glossary_toc)
    data_json = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    viewer = (SITE / "glossary-viewer.template.html").read_text(encoding="utf-8")
    # The comment names the token too; only the assignment takes the data.
    viewer = viewer.replace("const DATA=__GLOSSARY_DATA_JSON__;", f"const DATA={data_json};")
    viewer = viewer.replace("__GLOSSARY_DATA_JSON__", "the data token")
    _write(
        "glossary-viewer.html",
        title="Search the UNITARES Glossary",
        description="Search every UNITARES term by name, question, or source.",
        nav="glossary",
        source_path="docs/ontology/glossary.md",
        body=glossary_subnav("glossary-viewer.html") + viewer,
    )

    audit = latest_drift_audit()
    if audit is not None:
        audit_body, audit_toc = render_with_toc(audit.read_text(encoding="utf-8"), source_dir=ONTOLOGY)
        _write(
            "drift-audit.html",
            title="UNITARES Glossary: latest drift audit",
            description="The latest check of the UNITARES glossary against the code.",
            nav="glossary",
            source_path=audit.relative_to(PROJECT_ROOT).as_posix(),
            body=(
                f'{glossary_subnav("drift-audit.html")}<div class="with-toc">{render_toc(audit_toc)}'
                f"<article>{style_front_matter(audit_body)}</article></div>"
            ),
        )

    # Optional custom domain for GitHub Pages.
    if cname:
        out_dir.joinpath("CNAME").write_text(cname + "\n", encoding="utf-8")

    print(f"Built public site -> {out_dir} ({'with' if cname else 'no'} CNAME)")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out", default="build/public-site", help="Output directory")
    p.add_argument(
        "--cname",
        default=None,
        help="Custom domain to serve from (writes a CNAME file, e.g. unitares.cirwel.org)",
    )
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    build(Path(args.out), args.cname)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
