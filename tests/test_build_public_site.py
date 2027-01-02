"""Regression tests for the generated public GitHub Pages site."""

from pathlib import Path

from scripts.dev.build_public_site import build


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def test_build_separates_product_landing_from_glossary(tmp_path):
    build(tmp_path, None)

    landing = (tmp_path / "index.html").read_text(encoding="utf-8")
    glossary = (tmp_path / "glossary.html").read_text(encoding="utf-8")
    server_version = (PROJECT_ROOT / "PUBLISHED_VERSION").read_text(encoding="utf-8").strip()
    landing_text = " ".join(landing.split())

    # The landing copies the README's tagline and the product page's definition
    # verbatim; cirwel.org pins the same strings (its claims register), so one
    # sentence stays one sentence across every surface.
    assert "Accountability infrastructure for long-running AI agents" in landing_text
    product_text = " ".join(
        (PROJECT_ROOT / "docs" / "PRODUCT_DEFINITION.md").read_text(encoding="utf-8").split()
    )
    definition = (
        "Its single-operator federation kernel connects independent runtimes to one "
        "operator-controlled server over MCP or HTTP"
    )
    assert definition in product_text
    assert definition in landing_text
    # Above the fold uses plain MCP-server framing owned by index.md; the
    # precise definition sits below the fold under "In precise terms".
    above_the_fold, below_the_fold = landing_text.split('class="actions"', 1)
    assert "open-source, self-hosted MCP server" in above_the_fold
    assert "federation kernel" not in above_the_fold
    assert definition in below_the_fold
    # The landing states what runs and links the ledger; the scope wording
    # lives in the ledger, where a reviewer reads it beside the data.
    assert "docs/EVIDENCE_AND_LIMITS.md" in landing
    ledger_text = " ".join(
        (PROJECT_ROOT / "docs" / "EVIDENCE_AND_LIMITS.md").read_text(encoding="utf-8").split()
    )
    assert "single-operator deployment" in ledger_text
    assert "did not establish predictive lift" in ledger_text
    assert "read-specific power" in ledger_text
    assert "inconclusive, not a demonstrated negative" in ledger_text
    # The overview pairs UNITARES with its category in <title> and hands off:
    # installing lives in the README, architecture on cirwel.org.
    assert (
        "<title>UNITARES — open-source MCP server for shared agent memory &amp; "
        "cross-model review</title>"
    ) in landing
    assert 'href="index.html" class="active">Overview</a>' in landing
    assert 'href="https://cirwel.org">cirwel.org</a>' in landing
    assert 'href="https://github.com/cirwel/unitares#install"' in landing
    assert 'href="demo.html"' in landing
    assert 'href="glossary.html"' in landing
    assert 'href="glossary-viewer.html"' in landing
    assert 'href="drift-audit.html"' in landing
    assert "brew install" not in landing_text
    assert "docker compose up" not in landing_text
    assert "Do not install UNITARES" not in landing_text
    assert "github.com/cirwel/unitares/discussions" in landing
    assert "https://pypi.org/project/unitares-sdk/" in landing
    assert f"releases/tag/v{server_version}" in landing
    assert f"ghcr.io/cirwel/unitares:v{server_version}" in landing
    assert "field is inventing terms" not in landing

    assert "UNITARES Glossary" in glossary
    assert "field is inventing terms" in glossary
    assert 'href="index.html">Overview</a>' in glossary

    assert (tmp_path / "drift-audit.html").is_file()
    assert (tmp_path / "favicon.svg").is_file()
    assert 'rel="icon" href="favicon.svg"' in landing
    assert '<link rel="canonical" href="https://cirwel.github.io/unitares/">' in landing
    assert '<meta property="og:url" content="https://cirwel.github.io/unitares/">' in landing
    assert '<link rel="canonical" href="https://cirwel.github.io/unitares/glossary.html">' in glossary
    assert '<meta property="og:url" content="https://cirwel.github.io/unitares/glossary.html">' in glossary
    assert "docs/public-site/index.md" in landing


def test_decision_case_study_is_linked_and_renders_the_comparison(tmp_path):
    from xml.etree import ElementTree

    build(tmp_path, None)
    landing = (tmp_path / "index.html").read_text(encoding="utf-8")
    study = (tmp_path / "decision-retrieval.html").read_text(encoding="utf-8")
    assert 'href="decision-retrieval.html"' in landing.split("<main", 1)[1]
    assert 'href="decision-retrieval.html" class="active">Case study</a>' in study
    assert "docs/public-site/decision-retrieval.md" in study

    # Each block corresponds to a question in the expandable list, in order.
    def figure(name):
        start = study.index(f'<figure class="{name}">')
        end = study.index("</figure>", start) + len("</figure>")
        return ElementTree.fromstring(study[start:end])

    chart = figure("retrieval")
    handoffs, shared = chart.findall("div/section")
    for section in (handoffs, shared):
        assert len(section.findall("details/ol/li")) == 5
    for row, (label, supported) in zip(
        chart.findall("div/section/div"),
        [
            ("Handoff alone", [3]),
            ("Handoff + UNITARES", [1, 2, 3, 4, 5]),
            ("T3 conversation search", [1, 2, 3, 4]),
            ("UNITARES search", [1, 2, 3, 4, 5]),
        ],
        strict=True,
    ):
        assert row.text.strip() == label
        assert "".join(row.find("strong").itertext()) == f"{len(supported)}/5"
        blocks = row.findall("span[@aria-hidden='true']/i")
        assert len(blocks) == 5
        assert [
            i for i, block in enumerate(blocks, 1) if block.get("class") == "hit"
        ] == supported
    assert "Reviewer model" in handoffs.findall("details/ol/li")[2].findtext("strong")
    assert "unknown" in shared.findall("details/ol/li")[4].findtext("strong")
    trace = figure("retrieval-trace").findall("ol/li/b")
    assert [point.text for point in trace] == ["122", "126", "128"]
    assert "last available read" in trace[0].tail
    assert "proposes a feature freeze" in trace[1].tail
    assert "keep Discord as a fallback" in trace[2].tail

    assert 'href="#searching-across-sessions"' in study
    assert 'id="searching-across-sessions"' in study
    live = figure("retrieval retrieval-live")
    assert "Claude on the left and Gemini on the right" in live.findtext("figcaption/span")
    split, available = live.findall("div/section")
    totals = {"T3 alone": 0, "T3 + optional UNITARES": 0}
    # Two models per topic, always Claude then Gemini. Check the specific
    # misses as well as the totals so a swapped topic cannot silently pass.
    for panel, topics, scores in (
        (split, ["Accounts", "Portal", "Timeouts"], ["000000", "111011"]),
        (available, ["Remote", "Migration", "Fallback"], ["111011", "111011"]),
    ):
        assert [s.text for s in panel.findall("div[@class='retrieval-topics']/span")] == topics
        assert [s.text.rstrip(".") for s in panel.findall("details/p/strong")] == topics
        for row, label, expected in zip(panel.findall("div[strong]"), totals, scores, strict=True):
            assert row.text.strip() == label
            pairs = row.findall("span[@aria-hidden='true']/span")
            assert [len(pair.findall("i")) for pair in pairs] == [2, 2, 2]
            blocks = "".join("1" if block.get("class") == "hit" else "0" for pair in pairs for block in pair)
            assert blocks == expected
            assert "".join(row.find("strong").itertext()) == f"{expected.count('1')}/6"
            totals[label] += blocks.count("1")

    prose = " ".join(study.split())
    assert f"<strong>{totals['T3 + optional UNITARES']} complete answers out of 12</strong>" in prose
    assert f"compared with <strong>{totals['T3 alone']} out of 12</strong>" in prose

    assert 'href="#using-the-latest-reply"' in study
    assert 'id="using-the-latest-reply"' in study
    followup = figure("retrieval retrieval-followup")
    replies, tasks = followup.findall("div/section")
    assert "fallback" in replies.findtext("h3")
    assert "one incident" in replies.findtext("p")
    assert "settled task" in tasks.findtext("h3")
    assert "recognized settled work in 8 of 8" in tasks.findtext("p")
    assert "kept open work in 4 of 4" in tasks.findtext("p")
    labels = ["Search alone", "With reminder", "With excerpts"]
    for panel, size, counts in ((replies, 4, [3, 4, 4]), (tasks, 8, [8, 7, 7])):
        for row, label, count in zip(panel.findall("div[strong]"), labels, counts, strict=True):
            assert row.text.strip() == label
            assert "".join(row.find("strong").itertext()) == f"{count}/{size}"
            blocks = row.findall("span[@aria-hidden='true']/i")
            assert len(blocks) == size
            assert sum(block.get("class") == "hit" for block in blocks) == count
    # Readers should see the stricter evidence check without expanding the method.
    visible = prose.split('id="using-the-latest-reply"', 1)[1].split("<details", 1)[0]
    assert "evidence visible in the logs or supplied excerpts" in visible
    assert "<strong>all three groups scored 7 out of 8</strong>" in visible
    assert "saved log cut off before the passage" in visible

    assert 'id="study-limits"' in study
    assert "t3-thread://" not in study
    assert "/Users/" not in study


def test_build_renders_readonly_demo_from_journey_fixture(tmp_path):
    import html
    import json
    import re

    build(tmp_path, None)

    demo = (tmp_path / "demo.html").read_text(encoding="utf-8")
    landing = (tmp_path / "index.html").read_text(encoding="utf-8")
    # Strip the embedded interactive widget (and its JSON payload) before
    # verifying that demo.md itself renders every oracle fact and link.
    demo_static = re.sub(r'<section class="demo-stage".*?</script>', "", demo, flags=re.S)
    demo_text = " ".join(demo_static.split())
    fixture = json.loads(
        (PROJECT_ROOT / "tests" / "accountability_journey" / "incident-v0.json").read_text(
            encoding="utf-8"
        )
    )

    # Every fact on the page comes from the fixture the journey test runs on.
    for value in fixture["oracle"]["facts"].values():
        assert str(value) in demo_text
    # Each question's own row carries its answer and the record that holds it.
    facts = fixture["oracle"]["facts"]
    holders = {}
    for record in fixture["arms"]["unitares"]["records"]:
        for key in record.get("facts", {}):
            holders.setdefault(key, record["record_id"])
    cells = {}
    for row in re.findall(r"<tr>(.*?)</tr>", demo, re.S):
        tds = re.findall(r"<td>(.*?)</td>", row, re.S)
        if len(tds) == 3:
            cells[tds[0]] = tds[1:]
    for question in fixture["questions"]:
        label = question["question_id"].replace("_", " ").capitalize() + "?"
        assert cells.get(label) == [
            html.escape(str(facts[question["fact_key"]]), quote=False),
            f"<code>{holders[question['fact_key']]}</code>",
        ], label
    # The link names come from the fixture's edges.
    for edge in fixture["oracle"]["edges"]:
        assert f"<code>{edge['relation']}</code>" in demo
    assert "{{" not in demo and "{fixture_blob}" not in demo
    # The page shows how the record fits alongside Git, GitHub, and handoffs, and links the evidence.
    assert "works alongside repository history, pull requests, and session handoff notes" in demo_text
    assert "uvx unitares" in demo_text
    assert "one-command trial" not in demo_text
    assert "docs/evaluations/accountability-journey/result-v0.md" in demo
    assert "docs/EVIDENCE_AND_LIMITS.md" in demo
    assert "docs/guides/AGENT_SESSION_WALKTHROUGH.md" in demo
    assert "Probably not if one repository" not in demo_text
    # Reachable from the artifact directory and the nav.
    assert 'href="demo.html"' in landing
    viewer_html = (tmp_path / "glossary-viewer.html").read_text(encoding="utf-8")
    assert 'href="demo.html"' in viewer_html
    assert 'href="index.html">Overview</a>' in viewer_html
    assert 'href="demo.html" class="active"' in demo
    # Interactive explorer is embedded single-source from demo.md and incident-v0.json,
    # starts hidden for clean no-JS degradation, and keeps <noscript> outside it.
    assert '<section class="demo-stage" id="demo-stage" aria-label="Interactive incident walkthrough" hidden>' in demo
    assert "</section>\n<noscript>" in demo
    assert "__DEMO_DATA_JSON__" not in demo
    assert '"incident_id": "reload-claim-contradiction-v0"' in demo
    assert 'id="demo-records"' in demo


def test_demo_build_fails_on_unfilled_placeholder():
    import pytest

    from scripts.dev.build_public_site import render_demo_md

    fixture = {
        "oracle": {"facts": {"a": "x"}},
        "questions": [],
        "arms": {"unitares": {"records": []}},
    }
    with pytest.raises(ValueError):
        render_demo_md("{{facts.missing}}", fixture)
    fixture["questions"] = [{"question_id": "who", "fact_key": "a"}]
    with pytest.raises(ValueError):
        render_demo_md("{{questions_table}}", fixture)
    # A record whose value disagrees with the oracle fails, not the oracle shown.
    fixture["questions"] = [{"question_id": "who", "fact_key": "a"}]
    fixture["arms"]["unitares"]["records"] = [{"record_id": "r1", "facts": {"a": "y"}}]
    with pytest.raises(ValueError):
        render_demo_md("{{questions_table}}", fixture)
    fixture["arms"]["unitares"]["records"] = []
    # A mistyped link name would publish a broken relative link.
    fixture["questions"] = []
    with pytest.raises(ValueError):
        render_demo_md("[the result]({result_blobb})", fixture)


def test_demo_link_names_must_match_the_fixture_edges():
    import pytest

    from scripts.dev.build_public_site import render_demo_md

    fixture = {
        "oracle": {"facts": {}, "edges": [{"source": "p", "relation": "authored", "target": "c"}]},
        "questions": [],
        "arms": {"unitares": {"records": []}},
    }
    assert render_demo_md("an `{{relation.authored}}` link", fixture) == "an `authored` link"
    # A relation the fixture does not have stays unfilled and fails the build.
    with pytest.raises(ValueError):
        render_demo_md("{{relation.authored}} {{relation.grades}}", fixture)
    # A fixture relation the page never names fails it too.
    with pytest.raises(ValueError):
        render_demo_md("no links here", fixture)


def test_demo_interactive_escapes_script_close_and_requires_placeholder():
    import json
    import pytest

    from scripts.dev.build_public_site import (
        JOURNEY_FIXTURE,
        SITE,
        build_demo_interactive_payload,
        inject_demo_interactive,
        render_demo_interactive,
        render_demo_md,
    )

    rendered = render_demo_interactive(
        "<script>const X = __DEMO_DATA_JSON__;</script>",
        {"close": "</script><script>alert(1)</script>", "comment": "<!--<script>x"},
    )
    assert "</script><script>" not in rendered
    assert "<!--<script" not in rendered
    assert "\\u003c/script\\u003e" in rendered
    assert "\\u003c!--\\u003cscript" in rendered
    assert "__DEMO_DATA_JSON__" not in rendered

    with pytest.raises(ValueError):
        render_demo_interactive("<script>const X = {};</script>", {})

    # Fail-closed validation: renaming a record id, adding an unmapped relation,
    # dropping a numbered step section from demo.md, or missing <h2> placement
    # must fail the build.
    base_fixture = json.loads(JOURNEY_FIXTURE.read_text(encoding="utf-8"))
    filled_md = render_demo_md((SITE / "demo.md").read_text(encoding="utf-8"), base_fixture)
    payload = build_demo_interactive_payload(filled_md, base_fixture)
    # Steps 1-4 preserve lead_in/quote/detail separately (no colon splicing); step 5 has no fake quote.
    assert payload["steps"][0]["lead_in"].endswith(":")
    assert payload["steps"][0]["quote"] == base_fixture["oracle"]["facts"]["original_claim"]
    assert payload["steps"][0]["detail"].startswith("The record binds")
    assert payload["steps"][4]["quote"] == ""

    bad_record = json.loads(json.dumps(base_fixture))
    bad_record["arms"]["unitares"]["records"][0]["record_id"] = "renamed-record"
    with pytest.raises(ValueError, match="unknown record"):
        build_demo_interactive_payload(filled_md, bad_record)

    dup_record = json.loads(json.dumps(base_fixture))
    dup_record["arms"]["unitares"]["records"].append(dup_record["arms"]["unitares"]["records"][0])
    with pytest.raises(ValueError, match="duplicate record_id"):
        build_demo_interactive_payload(filled_md, dup_record)

    extra_record = json.loads(json.dumps(base_fixture))
    extra_record["arms"]["unitares"]["records"].append({"record_id": "extra-record", "kind": "note", "facts": {}})
    with pytest.raises(ValueError, match="never shown"):
        build_demo_interactive_payload(filled_md, extra_record)

    bad_relation = json.loads(json.dumps(base_fixture))
    bad_relation["oracle"]["edges"].append(
        {"source": "a", "relation": "extra_unmapped", "target": "b"}
    )
    with pytest.raises(ValueError, match="never shown"):
        build_demo_interactive_payload(filled_md, bad_relation)

    bad_md = filled_md.replace("## 3. A reviewer challenges it", "## Unnumbered")
    with pytest.raises(ValueError, match="missing section"):
        build_demo_interactive_payload(bad_md, base_fixture)

    subhead_md = filled_md.replace("## 3. A reviewer challenges it", "### Subheading")
    with pytest.raises(ValueError, match="unsupported by textContent"):
        build_demo_interactive_payload(subhead_md, base_fixture)

    bad_md_syntax = filled_md.replace("The record binds", "The **record** binds")
    with pytest.raises(ValueError, match="unsupported by textContent"):
        build_demo_interactive_payload(bad_md_syntax, base_fixture)

    # Hard-wrapped link across lines must still be caught after joining.
    wrapped_link_md = filled_md.replace(
        "The record binds the finding to the process that wrote it",
        "The [record\nbinds](https://example.org) the finding to the process that wrote it",
    )
    with pytest.raises(ValueError, match="unsupported by textContent"):
        build_demo_interactive_payload(wrapped_link_md, base_fixture)

    extra_section_md = filled_md.replace(
        "## Working with Git",
        "## 6. Extra step\n\nExtra text.\n\n## Working with Git",
    )
    with pytest.raises(ValueError, match="unmapped numbered section"):
        build_demo_interactive_payload(extra_section_md, base_fixture)

    dup_section_md = filled_md.replace(
        "## 4. A correction replaces it",
        "## 3. A correction replaces it",
    )
    with pytest.raises(ValueError, match="duplicate section"):
        build_demo_interactive_payload(dup_section_md, base_fixture)

    correction = payload["records"][4]["edges"][0]
    assert payload["steps"][3]["edges"] == [correction]

    for field in ("source", "target"):
        bad_record_edge = json.loads(json.dumps(base_fixture))
        bad_record_edge["arms"]["unitares"]["records"][4]["edges"][0][field] = "different-claim"
        with pytest.raises(ValueError, match="visible record edges for 'supersedes' disagree"):
            build_demo_interactive_payload(filled_md, bad_record_edge)

    bad_record_edge = json.loads(json.dumps(base_fixture))
    bad_record_edge["arms"]["unitares"]["records"][4]["edges"][0]["relation"] = "replaces"
    with pytest.raises(ValueError, match="unknown edge relation 'replaces'"):
        build_demo_interactive_payload(filled_md, bad_record_edge)

    original_claim = base_fixture["oracle"]["facts"]["original_claim"]
    for quote in (f"**{original_claim}**", f"> {original_claim}", f"- {original_claim}"):
        bad_quote_md = filled_md.replace(f"> {original_claim}", f"> {quote}")
        with pytest.raises(ValueError, match="unsupported by textContent"):
            build_demo_interactive_payload(bad_quote_md, base_fixture)

    with pytest.raises(ValueError, match="<h2>"):
        inject_demo_interactive("<h1>Title</h1><p>No section heading</p>", "<section/>")


def test_build_generates_viewer_from_glossary_markdown(tmp_path):
    build(tmp_path, None)

    viewer = (tmp_path / "glossary-viewer.html").read_text(encoding="utf-8")

    # Template tokens replaced with real data parsed from glossary.md.
    assert "__GLOSSARY_DATA_JSON__" not in viewer
    assert "__REPO_URL__" not in viewer
    assert "substrate (inference)" in viewer
    assert '"rosetta"' in viewer

    # The other pages link to the viewer.
    glossary = (tmp_path / "glossary.html").read_text(encoding="utf-8")
    assert 'href="glossary-viewer.html"' in glossary

    # Viewer and generated pages share the CIRWEL house register (light cream +
    # oxblood, dark bistre + verdigris) and the shared cirwel-impression toggle,
    # rather than the retired GitHub-dark blue palette.
    for page_name in ("index.html", "demo.html", "decision-retrieval.html", "glossary.html", "glossary-viewer.html"):
        html_doc = (tmp_path / page_name).read_text(encoding="utf-8")
        assert "245 241 232" in html_doc, page_name
        assert "122 31 31" in html_doc, page_name
        assert "21 17 13" in html_doc, page_name
        assert "127 175 162" in html_doc, page_name
        assert 'id="impression"' in html_doc, page_name
        assert "cirwel-impression" in html_doc, page_name
        # Print override must match :root:not([data-theme="light"]) specificity
        # so dark-OS Auto mode still prints light, and theme-color metas track the toggle.
        assert ':root:not([data-theme="light"]),:root[data-theme="dark"]' in html_doc, page_name
        assert 'meta[name="theme-color"]' in html_doc, page_name
    assert "#0e1116" not in viewer
    assert "#58a6ff" not in viewer


def test_build_writes_normalized_cname(tmp_path):
    build(tmp_path, " docs.example.org ")

    assert (tmp_path / "CNAME").read_text(encoding="utf-8") == (
        "docs.example.org\n"
    )
    for filename, url in (
        ("index.html", "https://docs.example.org/"),
        ("glossary.html", "https://docs.example.org/glossary.html"),
    ):
        content = (tmp_path / filename).read_text(encoding="utf-8")
        assert f'<link rel="canonical" href="{url}">' in content
        assert f'<meta property="og:url" content="{url}">' in content


def test_build_rewrites_relative_markdown_links_to_github_blobs(tmp_path):
    import re

    from scripts.dev.build_public_site import ONTOLOGY, rewrite_repo_relative_links

    build(tmp_path, None)

    glossary = (tmp_path / "glossary.html").read_text(encoding="utf-8")
    assert (
        'href="https://github.com/cirwel/unitares/blob/master/'
        'docs/ontology/eisv-proprioception-contract.md#canonical-operational-doctrine"'
    ) in glossary

    for html_page in sorted(tmp_path.glob("*.html")):
        content = html_page.read_text(encoding="utf-8")
        relative_md_hrefs = re.findall(
            r'href="(?!https?://|mailto:|#)([^"#]+\.md(?:#[^"]*)?)"',
            content,
        )
        assert relative_md_hrefs == [], f"{html_page.name} has unresolved .md hrefs: {relative_md_hrefs}"

    sample = "Prose [link](glossary.md)\n```markdown\n[code](glossary.md)\n```\n"
    rewritten = rewrite_repo_relative_links(sample, ONTOLOGY)
    assert "https://github.com/cirwel/unitares/blob/master/docs/ontology/glossary.md" in rewritten
    assert "[code](glossary.md)" in rewritten



def test_every_internal_link_and_image_resolves(tmp_path):
    import re
    from html.parser import HTMLParser

    class Page(HTMLParser):
        """Collects ids, references and headings; script text is not markup."""

        def __init__(self):
            super().__init__()
            self.ids, self.refs, self.h1, self.brand = set(), [], 0, None

        def handle_starttag(self, tag, attrs):
            attributes = dict(attrs)
            self.ids.add(attributes.get("id"))
            self.refs += [attributes[k] for k in ("href", "src") if attributes.get(k)]
            self.h1 += tag == "h1"
            if attributes.get("class") == "brand":
                self.brand = attributes["href"]

    build(tmp_path, None)
    pages = {}
    for path in tmp_path.glob("*.html"):
        text = path.read_text(encoding="utf-8")
        assert re.findall(r"__[A-Z][A-Z_]+__", text) == [], path.name
        pages[path.name] = Page()
        pages[path.name].feed(text)
    assert set(pages) == {
        "index.html", "demo.html", "decision-retrieval.html",
        "glossary.html", "glossary-viewer.html", "drift-audit.html",
    }
    for name, page in pages.items():
        # The brand goes to this site's own front page, not off-site.
        assert page.brand == "index.html", name
        assert page.h1 == 1, name
        for ref in page.refs:
            if re.match(r"https?://|mailto:", ref):
                continue
            target, _, anchor = ref.partition("#")
            assert (tmp_path / (target or name)).is_file(), f"{name}: {ref}"
            if anchor:
                assert anchor in pages[target or name].ids, f"{name}: {ref}"


def test_deploy_watches_every_image_the_build_publishes():
    from scripts.dev.build_public_site import SITE_ASSETS

    workflow = (PROJECT_ROOT / ".github" / "workflows" / "public-pages.yml").read_text(encoding="utf-8")
    for name in SITE_ASSETS:
        assert f'"docs/assets/{name}"' in workflow, name


def test_search_entries_link_to_their_place_in_the_glossary(tmp_path):
    import json
    import re

    build(tmp_path, None)
    glossary = (tmp_path / "glossary.html").read_text(encoding="utf-8")
    viewer = (tmp_path / "glossary-viewer.html").read_text(encoding="utf-8")
    data = json.loads(re.search(r"const DATA=(.*);\n", viewer).group(1))
    entries = data["homonyms"] + data["single_sense"] + data["open_gaps"]
    assert entries
    for entry in entries:
        assert f'id="{entry["anchor"]}"' in glossary, entry


def test_pr_number_at_line_start_is_text_not_a_heading():
    from scripts.dev.build_public_site import render

    assert "<h1" not in render("Intro\n\n#3463 changed it.\n")
    assert "#3463 changed it." in render("Intro\n\n#3463 changed it.\n")
    assert "<h2" in render("## Real heading\n")
    # Code keeps its own hashes, with no stray backslash.
    assert "#!/bin/sh" in render("```\n#!/bin/sh\n```\n")
    assert "\\#" not in render("```\n#!/bin/sh\n```\n")
