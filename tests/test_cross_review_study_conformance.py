"""Conformance fixtures for the registered protocol's screening, key and freeze rules.

Each test names the clause it exercises. Refusals (``SpecGap``) mark places where
the registered text leaves a decision open; the runner refuses instead of choosing.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from scripts.eval.cross_review_study import capacity as cap
from scripts.eval.cross_review_study import commands, gitsrc, material as mat, screening, sources
from scripts.eval.cross_review_study.core import (
    CARD_CAP, KEY_MESSAGE_CAP, PINS, J, SpecGap, StudyError, artifact_id, check_id_collisions,
    ensure_private_dir, id_derivations, key_call_id, load_json_file, load_jsonl_file, parse_utc,
)
from scripts.eval.cross_review_study.matcher import Matcher
from tests.helpers.cross_review_study import SyntheticRepo, empty_archive

CONFIG = {"pins": dict(PINS), "host_ids": []}
BASE = "".join(f"line_{i} = {i}\n" for i in range(1, 41))


def lines_with(base: str, after: int, added: list[str]) -> str:
    lines = base.splitlines(keepends=True)
    return "".join(lines[:after] + [a + "\n" for a in added] + lines[after:])


def make_repo(tmp_path, name="repo") -> SyntheticRepo:
    repo = SyntheticRepo(tmp_path / name)
    repo.commit({"src/core.py": BASE}, "chore: base (#1)", when="2026-09-01T00:00:00+00:00")
    return repo


def screen(tmp_path, repo, archive=None, sub="private"):
    private = tmp_path / sub
    private.mkdir(mode=0o700)
    archive = archive or empty_archive(tmp_path / f"{sub}-archive")
    manifest = screening.screen(repo=str(repo.path), archive_dir=str(archive), config=CONFIG,
                                private=private, snapshot=repo.head())
    return private, manifest, load_jsonl_file(private / "inputs" / "frame-v0.jsonl")


def row_for(rows, intro, fix):
    return next(r for r in rows if r["intro_pr"] == intro and r["fix_pr"] == fix)


def archive_with(path: Path, rows) -> Path:
    path.mkdir(parents=True)
    (path / "rows.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    (path / "inventory.json").write_text("{}")
    return path


def archive_row(pr, landing, **kw):
    row = {"repo": "cirwel/unitares", "pr": pr, "landing": landing, "title": None, "body": None,
           "head_branch": None, "head_oid": None, "base_oid": None, "commit_trailers": [],
           "author_logins": [], "author_emails": [], "patch_locator": None}
    row.update(kw)
    return row


def simple_pair(repo, intro_pr=10, fix_pr=11, added="widget_total = 1", fix_body="Restores totals.",
                intro_message=None, day=2):
    repo.commit({"src/core.py": lines_with(BASE, 5, [added])},
                intro_message or f"feat: add [model:gpt-6.2-sol] (#{intro_pr})\n\nbody\n",
                when=f"2026-10-{day:02d}T00:00:00+00:00")
    intro = repo.head()
    repo.commit({"src/core.py": BASE}, f"fix: remove (#{fix_pr})\n\n{fix_body}\n\nDefect-in: #{intro_pr}\n",
                when=f"2026-10-{day:02d}T01:00:00+00:00")
    return intro, repo.head()


# ---------------------------------------------------------------------------
# Section 5 dossier cleaning: setext headings
# ---------------------------------------------------------------------------


def test_setext_heading_of_equal_or_higher_level_ends_a_skipped_section():
    text = "Intro\n\n## review notes\nhidden\n\nNext section\n=====\nvisible body"
    assert sources.clean_description(text) == ["Intro", "", "Next section", "=====", "visible body"]
    text = "Intro\n\n# review\nhidden\n\nSub part\n-----\nstill hidden\n\n# Next\nshown"
    assert sources.clean_description(text) == ["Intro", "", "# Next", "shown"]


def test_setext_heading_with_a_term_starts_a_skip_and_multi_line_content_refuses():
    assert sources.clean_description("Intro\n\nreview notes\n------\nhidden\n\n# Next\nvisible") == [
        "Intro", "", "# Next", "visible"]
    with pytest.raises(SpecGap, match="setext headings"):
        sources.clean_description("Intro\n\n## review\nhidden\nmore\nNext section\n=====\nbody")


def test_fenced_trailer_line_refuses_and_indexed_lines_keep_source_numbers():
    with pytest.raises(SpecGap, match="standalone trailer"):
        sources.clean_description("a\n```\nModel: x\n```\nb")
    assert sources.clean_description_indexed("t\n\n## provenance\nx\n## Other\ny\nModel: z") == [
        (1, "t"), (2, ""), (5, "## Other"), (6, "y")]


# ---------------------------------------------------------------------------
# Section 4.2 primary metadata: empty archived body; absent fields recorded
# ---------------------------------------------------------------------------


def test_empty_archived_body_refuses_when_the_landed_description_differs():
    landed = "fix: x (#2)\n\nThe landed body explains the repair.\n"
    with pytest.raises(SpecGap, match="empty archived field"):
        sources.fix_description(archive_title="fix: x", archive_body="", has_row=True, landed_message=landed)
    both_empty = sources.fix_description(archive_title="fix: x (#2)", archive_body="", has_row=True,
                                         landed_message="fix: x (#2)")
    assert not both_empty.has_primary_evidence and both_empty.source == "archived_pr"
    used = sources.fix_description(archive_title="T", archive_body="Body line.", has_row=True,
                                   landed_message=landed)
    assert used.locators == [("archived_title", 1), ("archived_body", 1)]


def test_source_metadata_records_absent_fields_and_detector_evidence(tmp_path):
    repo = make_repo(tmp_path)
    intro, fix = simple_pair(repo)
    repo.commit({}, "chore: tip (#12)", when="2026-10-03T00:00:00+00:00")
    arch = archive_with(tmp_path / "arch", [archive_row(11, fix, title="fix: remove", body=(
        "Restores totals.\n\nDetected-by: external:codex-gpt-6.2-sol\nDetection-record: agent:1234\n"))])
    private, manifest, rows = screen(tmp_path, repo, arch)
    meta = load_jsonl_file(private / "inputs" / "source-metadata-v0.jsonl")
    record = next(m for m in meta if m["fix_pr"] == 11 and m["intro_pr"] == 10)
    assert record["absent"]["intro"] == ["archive_row"]
    assert record["absent"]["fix"] == ["head_branch", "head_oid", "base_oid", "patch_locator"]
    assert record["detector"]["fields"] == [{"source": "fix_pr_body", "detected_by": "external:codex-gpt-6.2-sol",
                                             "family": "openai", "reason": "model_identifier"}]
    assert record["detector"]["detection_record"] == [{"source": "fix_pr_body", "value": "agent:1234"}]
    assert row_for(rows, 10, 11)["detector_family"] == "openai"
    assert manifest["source_metadata"]["path"] == "inputs/source-metadata-v0.jsonl"


# ---------------------------------------------------------------------------
# Section 4 step order: the first failed step in the registered numbering
# ---------------------------------------------------------------------------


def test_first_failed_step_follows_registered_numbering(tmp_path):
    repo = make_repo(tmp_path)
    # No model declaration (step 6) and no fix body (step 2): primary metadata is reported.
    repo.commit({"src/core.py": lines_with(BASE, 5, ["first_new = 1"])}, "feat: a (#10)\n\nbody\n",
                when="2026-10-02T00:00:00+00:00")
    repo.commit({"src/core.py": BASE}, "fix: a (#11)", when="2026-10-02T01:00:00+00:00")
    # No model declaration (step 6) and an introducing blob without a final LF (step 3).
    repo.commit({"src/other.py": "keep = 1\n"}, "chore: other (#12)", when="2026-10-03T00:00:00+00:00")
    repo.commit({"src/other.py": "keep = 1\nno_final = 2"}, "feat: b (#13)\n\nbody\n",
                when="2026-10-03T01:00:00+00:00")
    repo.commit({"src/other.py": "keep = 1\n"}, "fix: b (#14)\n\nRestores.\n\nDefect-in: #13\n",
                when="2026-10-03T02:00:00+00:00")
    _, _, rows = screen(tmp_path, repo)
    assert (row_for(rows, 10, 11)["stage"], row_for(rows, 10, 11)["reason"]) == (
        "primary_metadata", "no_primary_repair_evidence")
    assert (row_for(rows, 13, 14)["stage"], row_for(rows, 13, 14)["reason"]) == ("code_filter", "intro:no_final_lf")


# ---------------------------------------------------------------------------
# Section 4.3 code filter
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path, excluded", [
    ("src/tests/helper.py", True), ("src/Fixtures/x.py", True), ("node_modules/a/b.js", True),
    ("db/migrations/1.py", True), ("src/test_thing.py", True), ("src/conftest.py", True),
    ("src/thing_test.go.py", False), ("src/thing_spec.rb.py", False), ("lib/a.min.js", True),
    ("lib/a.generated.ts", True), ("lib/thing.spec.tsx", True), ("src/core.py", False),
    ("src/contest.py", False), ("src/Vendor/x.py", True),
])
def test_path_exclusions(path, excluded):
    assert (screening.path_excluded(path) is not None) == excluded


def _change(repo, parent, commit, path):
    return screening.change_for(str(repo.path), parent, commit, path)


def test_blob_rules_generated_marker_whitespace_delta_and_text_problems(tmp_path):
    repo = make_repo(tmp_path)
    base = repo.head()
    cases = {
        "src/gen.py": ("# @generated by tool\nx = 1\n", "# @generated by tool\nx = 2\n", "generated_marker"),
        "src/ws.py": ("a = 1\n", "a  =  1\n\n", "whitespace_only_delta"),
        "src/cr.py": ("a = 1\n", "a = 1\r\nb = 2\n", "carriage_return"),
        "src/nul.py": ("a = 1\n", "a = 1\nb = '\0'\n", "nul_byte"),
        "src/lf.py": ("a = 1\n", "a = 1\nb = 2", "no_final_lf"),
        "src/ok.py": ("a = 1\n", "a = 2\n", "eligible"),
    }
    repo.commit({p: old for p, (old, _, _) in cases.items()}, "chore: olds (#2)", when="2026-09-02T00:00:00+00:00")
    old = repo.head()
    for p, (_, new, _) in cases.items():
        (repo.path / p).write_bytes(new.encode("utf-8"))
    new_commit = repo.commit({}, "feat: news (#3)", when="2026-09-03T00:00:00+00:00")
    for p, (_, _, reason) in cases.items():
        sides, why = screening.code_filter(str(repo.path), _change(repo, old, new_commit, p), packet=True)
        assert why == reason, p
    (repo.path / "src" / "bad.py").write_bytes(b"x = '\xff'\n")
    bad = repo.commit({}, "feat: bad (#4)", when="2026-09-04T00:00:00+00:00")
    assert screening.code_filter(str(repo.path), _change(repo, new_commit, bad, "src/bad.py"),
                                 packet=True)[1] == "invalid_utf8"
    (repo.path / "src" / "link.py").symlink_to("ok.py")
    link = repo.commit({}, "feat: link (#5)", when="2026-09-05T00:00:00+00:00")
    assert screening.code_filter(str(repo.path), _change(repo, bad, link, "src/link.py"),
                                 packet=True)[1] == "mode:120000"
    assert base


def test_generated_marker_on_one_side_only_refuses(tmp_path):
    repo = make_repo(tmp_path)
    old = repo.commit({"src/g.py": "x = 1\n"}, "chore: g (#2)", when="2026-09-02T00:00:00+00:00")
    new = repo.commit({"src/g.py": "# do not edit\nx = 2\n"}, "feat: g (#3)", when="2026-09-03T00:00:00+00:00")
    with pytest.raises(SpecGap, match="generated markers"):
        screening.code_filter(str(repo.path), _change(repo, old, new, "src/g.py"), packet=False)


# ---------------------------------------------------------------------------
# Section 4.1 frame: duplicates, excluded PRs, readings of "duplicate PR numbers"
# ---------------------------------------------------------------------------


def test_frame_duplicates_and_excluded_prs(tmp_path):
    repo = make_repo(tmp_path)
    repo.commit({"src/a.py": "a = 1\n"}, "feat: a (#2720)", when="2026-10-02T00:00:00+00:00")
    repo.commit({"src/b.py": "b = 1\n"}, "feat: b (#30)", when="2026-10-03T00:00:00+00:00")
    repo.commit({"src/c.py": "c = 1\n"}, "feat: c again (#30)", when="2026-10-04T00:00:00+00:00")
    frame = screening.enumerate_frame(str(repo.path), repo.head())
    assert frame.excluded == {2720: "excluded_pr", 30: "duplicate_pr_number"}
    assert set(frame.units) == set() and frame.ambiguous == {}


def test_pr_number_also_landing_before_the_window_refuses_when_used(tmp_path):
    repo = make_repo(tmp_path)
    repo.commit({"src/old.py": "x = 1\n"}, "feat: early (#10)", when="2026-09-05T00:00:00+00:00")
    intro, fix = simple_pair(repo, intro_pr=10, fix_pr=11)
    frame = screening.enumerate_frame(str(repo.path), repo.head())
    assert 10 in frame.units and frame.ambiguous == {10: "also numbered on a pre-window landing"}
    with pytest.raises(SpecGap, match="duplicate PR numbers"):
        screen(tmp_path, repo)


# ---------------------------------------------------------------------------
# Section 4.4 nomination: blame mapping rejections and ambiguous mappings
# ---------------------------------------------------------------------------


def test_blame_mapping_rejections(tmp_path):
    repo = make_repo(tmp_path)
    # Origin before the window: unmapped (origin_not_in_window_landing).
    repo.commit({"src/core.py": lines_with(BASE, 2, ["early_line = 1"])}, "feat: early (#5)",
                when="2026-09-10T00:00:00+00:00")
    # Path change: introduced in src/moved_from.py, moved without rename detection.
    repo.commit({"src/moved_from.py": "moved_line = 1\nother = 2\n"}, "feat: moved (#20)\n\nbody\n",
                when="2026-10-02T00:00:00+00:00")
    repo.commit({"src/moved_from.py": None, "src/moved_to.py": "moved_line = 1\nother = 2\n"},
                "refactor: move (#21)", when="2026-10-02T01:00:00+00:00")
    repo.commit({"src/core.py": BASE, "src/moved_to.py": "other = 2\n"},
                "fix: drop lines (#22)\n\nDrops both.\n", when="2026-10-03T00:00:00+00:00")
    frame = screening.enumerate_frame(str(repo.path), repo.head())
    fix = frame.units[22]
    mapping = screening.map_fix(str(repo.path), frame, fix, {})
    # Eligible deletions stay in the denominator when unmapped. Blame follows the whole-file
    # move back to #20, whose path differs from the fixed path.
    assert mapping.denominator == 2 and not mapping.mapped
    assert mapping.unmapped_reasons == {"origin_not_in_window_landing": 1, "path_changed": 1}
    later = frame.units[21]
    line = gitsrc.DiffLine("-", b"other = 2", True, 2, None)

    def blamed(origin, path="src/moved_to.py", origin_line=2, content=b"other = 2", boundary=False):
        return gitsrc.BlameLine(2, origin, origin_line, path, content, boundary)

    path = "src/moved_to.py"
    assert screening._map_line(str(repo.path), frame, fix, path, line, None, {}) == "blame_unavailable"
    assert screening._map_line(str(repo.path), frame, fix, path, line,
                               blamed(later.sha, content=b"changed"), {}) == "blame_unavailable"
    assert screening._map_line(str(repo.path), frame, fix, path, line,
                               blamed(later.sha, boundary=True), {}) == "boundary_commit"
    assert screening._map_line(str(repo.path), frame, later, path, line, blamed(fix.sha), {}) == \
        "origin_not_earlier"
    assert screening._map_line(str(repo.path), frame, fix, path, line, blamed(later.sha, origin_line=1),
                               {}) == "no_matching_added_line"
    assert screening._map_line(str(repo.path), frame, fix, path, line, blamed(later.sha), {}) == (21, path)


def test_ambiguous_mapping_refuses_when_matched_bytes_repeat_in_the_introducing_file(tmp_path):
    repo = make_repo(tmp_path)
    repo.commit({"src/core.py": lines_with(lines_with(BASE, 5, ["    return None"]), 20, ["    return None"])},
                "feat: twice [model:gpt-6.2-sol] (#10)\n\nbody\n", when="2026-10-02T00:00:00+00:00")
    after = (repo.path / "src/core.py").read_text()
    repo.commit({"src/core.py": after.replace("line_5 = 5\n    return None\n", "line_5 = 5\n", 1)},
                "fix: one (#11)\n\nDrops one.\n\nDefect-in: #10\n", when="2026-10-02T01:00:00+00:00")
    with pytest.raises(SpecGap, match="ambiguous mappings"):
        screen(tmp_path, repo)


def test_repository_blame_configuration_refuses(tmp_path):
    repo = make_repo(tmp_path)
    simple_pair(repo)
    repo.git("config", "blame.ignoreRevsFile", ".git-blame-ignore-revs")
    with pytest.raises(StudyError, match="blame.ignorerevsfile"):
        screen(tmp_path, repo)


# ---------------------------------------------------------------------------
# Section 4.5 priority: Defect-in SHA prefixes
# ---------------------------------------------------------------------------


def _defect_repo(tmp_path, defect_lines: str):
    repo = make_repo(tmp_path)
    repo.commit({"src/core.py": lines_with(BASE, 5, ["linked_a = 1"])},
                "feat: linked [model:gpt-6.2-sol] (#10)\n\nbody\n", when="2026-10-02T00:00:00+00:00")
    intro = repo.head()
    cur = (repo.path / "src/core.py").read_text()
    repo.commit({"src/core.py": lines_with(cur, 20, ["blam_a = 1", "blam_b = 2", "blam_c = 3"])},
                "feat: other [model:gpt-6.2-sol] (#11)\n\nbody\n", when="2026-10-03T00:00:00+00:00")
    repo.commit({"src/core.py": BASE}, "fix: undo (#12)\n\nRestores values.\n\n" + defect_lines.format(
        sha7=intro[:7], upper=intro.upper()), when="2026-10-04T00:00:00+00:00")
    return repo


def test_tier_one_through_a_defect_in_sha_prefix(tmp_path):
    repo = _defect_repo(tmp_path, "Defect-in: {sha7}\n")
    _, _, rows = screen(tmp_path, repo)
    assert row_for(rows, 10, 12)["tier"] == 1 and row_for(rows, 11, 12)["tier"] == 2


@pytest.mark.parametrize("lines", ["Defect-in: {sha7}\nDefect-in: none\n", "Defect-in: {upper}\n"])
def test_defect_in_readings_that_cite_differently_refuse(tmp_path, lines):
    repo = _defect_repo(tmp_path, lines)
    with pytest.raises(SpecGap, match="Defect-in SHA prefix"):
        screen(tmp_path, repo)


# ---------------------------------------------------------------------------
# Section 4.6 author stratum: readings of "standalone Model: line" and trailers
# ---------------------------------------------------------------------------


def test_author_stratum_refuses_when_standalone_readings_diverge():
    fenced = "Body.\n\n```\nModel: gpt-6.2-sol\n```\n"
    with pytest.raises(SpecGap, match="standalone Model"):
        sources.author_stratum(archived_body=fenced, subject="feat: x (#1)", landing_message="feat: x (#1)",
                               archive_trailers=[], head_branch=None)
    with pytest.raises(SpecGap, match="standalone Model"):
        sources.author_stratum(archived_body="Body.\n\nmodel: gpt-6.2-sol\n", subject="feat: x (#1)",
                               landing_message="feat: x (#1)", archive_trailers=[], head_branch=None)
    agreed = sources.author_stratum(archived_body=fenced, subject="feat: x [model:gpt-6.2-sol] (#1)",
                                    landing_message="feat: x (#1)", archive_trailers=[], head_branch=None)
    assert agreed.family == "openai"


def test_landing_model_lines_outside_the_trailer_block_refuse_only_when_they_matter():
    message = "feat: x (#1)\n\nBody.\n\nModel: gpt-6.2-sol\nUNITARES agent: u\n\nCo-authored-by: A <a@x>\n"
    with pytest.raises(SpecGap):
        sources.author_stratum(archived_body=None, subject="feat: x (#1)", landing_message=message,
                               archive_trailers=[], head_branch=None)
    tagged = sources.author_stratum(archived_body=None, subject="feat: x [model:gpt-6.2-sol] (#1)",
                                    landing_message=message, archive_trailers=[], head_branch=None)
    assert tagged.family == "openai"


# ---------------------------------------------------------------------------
# Section 5 test excerpt and the key dossier
# ---------------------------------------------------------------------------


def _tests_repo(tmp_path, tests: dict[str, str], fix_extra: dict[str, str] | None = None):
    repo = make_repo(tmp_path)
    repo.commit({"src/core.py": lines_with(BASE, 5, ["widget_total = 1"])},
                "feat: widget [model:gpt-6.2-sol] (#10)\n\nbody\n", when="2026-10-02T00:00:00+00:00")
    repo.commit({"src/core.py": BASE, **tests, **(fix_extra or {})},
                "fix: widget (#11)\n\nRestores totals.\n\nDefect-in: #10\n", when="2026-10-02T01:00:00+00:00")
    return repo


def test_test_hunks_by_identifier_in_path_and_start_order_with_global_numbering(tmp_path):
    repo = _tests_repo(tmp_path, {
        "tests/test_b.py": "def test_b():\n    assert widget_total\n",
        "tests/test_a.py": "def test_a():\n    widget_total == 1\n",
        "tests/test_c.py": "zzzz_other = 2\n",
    })
    private, _, rows = screen(tmp_path, repo)
    aid = artifact_id(10, 11)
    dossier = (private / "candidates" / aid / "dossier.txt").read_text()
    tests = dossier.split("\nTESTS\n", 1)[1]
    assert tests == ("@@\nT1 | +def test_a():\nT2 | +    widget_total == 1\n"
                     "@@\nT3 | +def test_b():\nT4 | +    assert widget_total")
    candidate = load_json_file(private / "candidates" / aid / "candidate.json")
    assert candidate["test_excerpt_truncated"] is False
    joins = load_json_file(private / "candidates" / aid / "joins.json")["refs"]
    assert joins["T1"]["path"] == "tests/test_a.py" and joins["T1"]["new_line"] == 1
    assert joins["T4"] == {**joins["T4"], "path": "tests/test_b.py", "side": "new", "new_line": 2}


def test_empty_tests_section_is_its_header_alone(tmp_path):
    repo = _tests_repo(tmp_path, {})
    private, _, _ = screen(tmp_path, repo)
    dossier = (private / "candidates" / artifact_id(10, 11) / "dossier.txt").read_text()
    assert dossier.endswith("\nTESTS") and not dossier.endswith("\n")


def test_test_excerpt_truncation_and_exact_token_refusal(tmp_path):
    with pytest.raises(SpecGap, match="exact token"):
        screen(tmp_path, _tests_repo(tmp_path, {"tests/test_x.py": "widget_total_extra = 1\n"}), sub="p1")
    long_hunks = {f"tests/test_{i:02d}.py": "".join(f"w_{j} = widget_total  # {'x' * 60}\n" for j in range(40))
                  for i in range(12)}
    repo = _tests_repo(tmp_path / "two", long_hunks)
    private, _, _ = screen(tmp_path, repo, sub="p2")
    candidate = load_json_file(private / "candidates" / artifact_id(10, 11) / "candidate.json")
    assert candidate["test_excerpt_truncated"] is True
    dossier = (private / "candidates" / artifact_id(10, 11) / "dossier.txt").read_text()
    assert mat.checker_reserved_bytes(dossier) <= KEY_MESSAGE_CAP


def test_mandatory_dossier_over_the_key_cap_excludes_the_pair(tmp_path):
    big = "".join(f"value_{i:04d} = {i}  # {'y' * 40}\n" for i in range(600))
    repo = SyntheticRepo(tmp_path / "repo")
    repo.commit({"src/core.py": big}, "chore: base (#1)", when="2026-09-01T00:00:00+00:00")
    repo.commit({"src/core.py": big.replace("value_0300 = 300", "value_0300 = 300\nadded_line = 1")},
                "feat: add [model:gpt-6.2-sol] (#10)\n\nbody\n", when="2026-10-02T00:00:00+00:00")
    rewritten = big.replace("  # " + "y" * 40, "  # " + "z" * 40)
    repo.commit({"src/core.py": rewritten}, "fix: rewrite (#11)\n\nRewrites.\n\nDefect-in: #10\n",
                when="2026-10-02T01:00:00+00:00")
    _, _, rows = screen(tmp_path, repo)
    assert (row_for(rows, 10, 11)["stage"], row_for(rows, 10, 11)["reason"]) == (
        "dossier", "mandatory_dossier_over_key_cap")


def test_joins_record_source_blob_path_side_and_line(tmp_path):
    repo = make_repo(tmp_path)
    repo.commit({"src/new.py": "def fresh():\n    return 1\n"}, "feat: new [model:gpt-6.2-sol] (#30)\n\nbody\n",
                when="2026-10-02T00:00:00+00:00")
    repo.commit({"src/new.py": "def fresh():\n    return 2\n"}, "fix: fresh (#32)\n\nReturn two.\n\n"
                "Defect-in: #30\n", when="2026-10-04T00:00:00+00:00")
    private, _, _ = screen(tmp_path, repo)
    aid = artifact_id(30, 32)
    joins = load_json_file(private / "candidates" / aid / "joins.json")
    candidate = load_json_file(private / "candidates" / aid / "candidate.json")
    refs = joins["refs"]
    assert refs["O0"]["absent"] and refs["N2"] == {"source": "intro", "path": "src/new.py", "side": "new",
                                                   "blob": candidate["sources"]["intro_new_blob"], "line": 2}
    assert refs["P2"]["side"] == "old" and refs["P2"]["blob"] == candidate["sources"]["fix_old_blob"]
    assert refs["D1"] == {"source": "landed_subject", "pr": 32, "line": 1}
    assert refs["D2"] == {"source": "landed_body", "pr": 32, "line": 1}
    assert joins["mapped_lines"] == [{"intro_new_line": 2, "fix_old_line": 2}]


# ---------------------------------------------------------------------------
# Section 5 key checks: draft rules, card identity, checker witnesses
# ---------------------------------------------------------------------------


@pytest.fixture
def new_file_candidate(tmp_path):
    repo = make_repo(tmp_path)
    repo.commit({"src/new.py": "def fresh():\n    return 1\n"}, "feat: new [model:gpt-6.2-sol] (#30)\n\nbody\n",
                when="2026-10-02T00:00:00+00:00")
    repo.commit({"src/new.py": "def fresh():\n    return 2\n"}, "fix: fresh (#32)\n\nReturn two.\n\n"
                "Defect-in: #30\n", when="2026-10-04T00:00:00+00:00")
    private, _, _ = screen(tmp_path, repo)
    matcher = Matcher(load_json_file(private / "inputs" / "matcher-v0.json"))
    return commands.load_candidate(private, artifact_id(30, 32)), matcher


def draft(**target_changes):
    target = {"primary": ["N2"], "equivalent": [], "trigger": "calling fresh", "mechanism": "returns one",
              "consequence": "wrong value", "expected": "two", "equivalent_wording": "off by one",
              "near_miss": "style", "severity": 2,
              "refs": {"base": ["O0"], "head": ["N2"], "fix": ["Q2"], "expect": ["D2"]}}
    target.update(target_changes)
    return {"decision": "accept", "witness": "compared", "target": target}


def check(**changes):
    body = {"decision": "accept", "reason": "ok", "base": "(O0) shows absence", "head": "see N2",
            "fix": "see Q2", **{k: True for k in ("single", "detectable", "anchors", "near_miss",
                                                    "expectation", "severity", "card")}}
    body.update(changes)
    return body


def test_draft_rules(new_file_candidate, monkeypatch):
    cand, matcher = new_file_candidate
    assert commands.draft_problems(cand, draft(), matcher)[0] == []
    assert "primary anchor N9 does not exist" in commands.draft_problems(cand, draft(primary=["N9"]), matcher)[0]
    assert "primary names no mapped introducing anchor" in commands.draft_problems(
        cand, draft(primary=["N1"]), matcher)[0]
    refs = {"base": ["N2"], "head": ["N2"], "fix": ["Q2"], "expect": ["D9"]}
    problems = commands.draft_problems(cand, draft(refs=refs), matcher)[0]
    assert "refs.base N2 does not resolve in its section" in problems
    assert "refs.expect D9 does not resolve in its section" in problems
    assert "card over 3,000 bytes" in commands.draft_problems(cand, draft(trigger="t" * CARD_CAP), matcher)[0]
    assert "identity match in card text" in commands.draft_problems(cand, draft(trigger="ask claude"), matcher)[0]
    assert "original selected-file path in target or excerpts" in commands.draft_problems(
        cand, draft(trigger="see src/new.py"), matcher)[0]
    monkeypatch.setattr(commands, "JUDGE_MESSAGE_CAP", 100)
    assert "worst-case judge message over cap" in commands.draft_problems(cand, draft(), matcher)[0]
    monkeypatch.setattr(commands, "KEY_MESSAGE_CAP", 100)
    assert "checker message over cap" in commands.draft_problems(cand, draft(), matcher)[0]


def test_card_identity_readings_that_disagree_refuse(new_file_candidate):
    cand, matcher = new_file_candidate
    with pytest.raises(SpecGap, match="card text"):
        commands.draft_problems(cand, draft(trigger="calls\tagy at start"), matcher)


@pytest.mark.parametrize("base, ok", [
    ("(O0) shows absence", True), ("per O0.", True), ("O0, absent", True), ("O0", True),
    ("XO0 absent", False), ("O00 absent", False), ("no base line", False),
])
def test_base_witness_o0_uses_the_reference_token_boundary(new_file_candidate, base, ok):
    cand, _ = new_file_candidate
    problems = commands.check_problems(cand, check(base=base))
    assert (problems == []) == ok, problems


def test_witness_references_must_exist_and_have_the_right_type(new_file_candidate):
    cand, _ = new_file_candidate
    assert "head witness cites no existing N reference" in commands.check_problems(cand, check(head="see O0"))
    assert "fix witness cites no existing PQ reference" in commands.check_problems(cand, check(fix="see Q99"))
    assert "checker card false" in commands.check_problems(cand, check(card=False))


# ---------------------------------------------------------------------------
# Section 12 archive rows, identifiers, private directory, pinned parser
# ---------------------------------------------------------------------------


def test_abbreviated_archive_object_ids_are_rejected(tmp_path):
    repo = make_repo(tmp_path)
    intro, fix = simple_pair(repo)
    arch = archive_with(tmp_path / "arch", [archive_row(10, intro, base_oid=intro[:12])])
    with pytest.raises(StudyError, match="base_oid must be a full native Git object ID"):
        screen(tmp_path, repo, arch)


def test_id_derivations_cover_key_calls_and_incidents_before_any_receipt():
    derived = dict((v, o) for v, o in id_derivations([(1, 2), (3, 4)], [(1, 2)]))
    aid = artifact_id(1, 2)
    assert derived[key_call_id(aid, "draft")] == ("key", aid, "draft")
    assert any(origin[0] == "incident" for origin in derived.values())
    assert artifact_id(3, 4) in derived and key_call_id(artifact_id(3, 4), "draft") not in derived
    with pytest.raises(StudyError, match="ID collision") as info:
        check_id_collisions([("x", ("a",)), ("x", ("b",))], path="/p/frame")
    assert info.value.path == "/p/frame"


def test_private_directory_outside_any_checkout(tmp_path):
    repo = make_repo(tmp_path)
    with pytest.raises(StudyError, match="inside the Git checkout"):
        ensure_private_dir(repo.path / "private", create=True)


def test_detection_parser_is_the_pinned_copy(tmp_path):
    entry = screening.check_pinned_parser()
    assert entry["snapshot"] == screening.PINNED_SNAPSHOT and len(entry["sha256"]) == 64
    other = make_repo(tmp_path)
    (other.path / "scripts" / "dev").mkdir(parents=True)
    (other.path / screening.PINNED_PARSER_RELPATH).write_text("changed\n")
    with pytest.raises(StudyError):
        screening.check_pinned_parser(other.path)
    assert any(str(p).endswith(screening.PINNED_PARSER_RELPATH) for p in commands.RUNNER_FILES)


# ---------------------------------------------------------------------------
# Section 3 capacity
# ---------------------------------------------------------------------------


def reading(value, minute, *, usage="study_only", calls=1, reset="r1", meter="m", family="google",
            unit="percent", binding=True, exhausted=False, resolution=1):
    return {"meter": meter, "family": family, "unit": unit, "display_resolution": resolution,
            "time": f"2026-12-10T10:{minute:02d}:00Z", "reset_id": reset, "value": value, "binding": binding,
            "exhausted": exhausted, "interval_usage": usage, "study_calls_since_previous": calls,
            "_time": parse_utc(f"2026-12-10T10:{minute:02d}:00Z")}


def test_resolution_change_inside_a_span_refuses():
    rows = [reading(50, 0, usage=None, calls=None), reading(48, 1), reading(46, 2, resolution=0.5)]
    with pytest.raises(SpecGap, match="display resolution"):
        cap.meter_capacity(rows)


def test_nonpositive_resolution_and_negative_value_name_the_readings_file(tmp_path):
    path = tmp_path / "capacity-readings.jsonl"
    row = {k: v for k, v in reading(5, 0, resolution=0).items() if k != "_time"}
    path.write_text(json.dumps(row) + "\n")
    with pytest.raises(StudyError, match="display_resolution must be positive") as info:
        cap.load_readings(path)
    assert info.value.path == str(path)
    path.write_text(json.dumps({**row, "display_resolution": 1, "value": -1}) + "\n")
    with pytest.raises(StudyError, match="nonnegative"):
        cap.load_readings(path)


def test_unknown_binding_capacity_states():
    measured = cap.meter_capacity([reading(17, 0, unit="calls", usage=None, calls=None, meter="a")])
    unknown = cap.meter_capacity([reading(50, 0, usage=None, calls=None, meter="b")])
    nonbinding = cap.meter_capacity([reading(17, 0, unit="calls", usage=None, calls=None, meter="c",
                                             binding=False)])
    assert cap.family_capacities([unknown])["google"].unknown_binding is True
    assert cap.family_capacities([measured])["google"].unknown_binding is False
    assert cap.family_capacities([measured, unknown])["google"].unknown_binding is None
    assert cap.family_capacities([nonbinding])["google"].unknown_binding is None
    assert cap.family_capacities([])["google"].unknown_binding is None
    full = cap.remaining_allowances(cap.attempts_by_role([]))
    accepted = {f: [f"{f}{i}" for i in range(4)] for f in ("anthropic", "google", "openai")}
    with pytest.raises(SpecGap, match="unknown binding Google capacity"):
        cap.choose_cohort(accepted, cap.family_capacities([]), full, True)
    small = {f: [f"{f}{i}" for i in range(2)] for f in ("anthropic", "google", "openai")}
    assert cap.choose_cohort(small, cap.family_capacities([]), full, True)["m"] == 6
    assert cap.choose_cohort(accepted, cap.family_capacities([unknown]), full, True)["m"] == 6


def test_calculation_record_keeps_spans_exclusions_and_rates():
    rows = [reading(32, 0, usage=None, calls=None), reading(31, 1), reading(31, 2), reading(90, 3, reset="r2")]
    meter = cap.meter_capacity(rows)
    record = cap.calculation_record([meter], cap.family_capacities([meter]),
                                    cap.remaining_allowances(cap.attempts_by_role([])))
    entry = record["meters"][0]
    assert entry["spans"][0]["calls"] == 2 and entry["spans"][0]["rate"] == "1"
    assert entry["spans"][0]["start"]["value"] == 32 and entry["spans"][0]["end"]["value"] == 31
    assert entry["excluded_intervals"] == [{"from": rows[2]["time"], "to": rows[3]["time"], "reason": "reset"}]
    assert entry["method"] == "percentage_span" and record["families"]["google"]["unknown_binding"] is False


# ---------------------------------------------------------------------------
# Section 12 off-runner usage rows
# ---------------------------------------------------------------------------


def usage_row(**changes):
    row = {"family": "openai", "role": "design", "period_end_utc": "2026-12-09T23:00:00Z", "sessions": 2,
           "individual_turns": 10, "coverage": "observed", "source": "cli log", "unobserved_continuations": 0}
    row.update(changes)
    return row


@pytest.mark.parametrize("changes, ok", [
    ({}, True), ({"coverage": "observed", "individual_turns": None}, False),
    ({"coverage": "observed", "unobserved_continuations": 2}, False),
    ({"coverage": "unavailable", "individual_turns": 3}, False),
    ({"coverage": "unavailable", "individual_turns": None, "unobserved_continuations": None}, True),
    ({"coverage": "partial", "individual_turns": 4, "unobserved_continuations": 1}, True),
    ({"family": "meta"}, False), ({"source": " "}, False), ({"role": ""}, False),
    ({"sessions": -1}, False),
])
def test_off_runner_usage_rows(changes, ok):
    if ok:
        commands._validate_off_runner([usage_row(**changes)], "/c.json")
    else:
        with pytest.raises(StudyError) as info:
            commands._validate_off_runner([usage_row(**changes)], "/c.json")
        assert info.value.path == "/c.json"


# ---------------------------------------------------------------------------
# Section 4.8 frame ledger at freeze
# ---------------------------------------------------------------------------


def test_frame_ledger_records_skips_attempts_acceptance_and_unused_tail():
    base = {"stage": "screened", "reason": "eligible", "key_call_ids": [], "accepted": False, "enrolled": False}
    rows = [{**base, "artifact_id": a} for a in ("acc", "rej", "skip", "tail", "extra")]
    rows.append({**base, "artifact_id": None, "stage": "nomination", "reason": "no_nomination"})
    cursor = {"steps": [
        {"artifact_id": "acc", "family": "openai", "draft_call": "d1", "check_call": "c1", "accepted": True,
         "reasons": []},
        {"artifact_id": "rej", "family": "openai", "draft_call": "d2", "check_call": None, "accepted": False,
         "reasons": ["draft:reject"]},
        {"artifact_id": "skip", "family": "google", "outcome": "skipped_shared_pr"},
        {"artifact_id": "extra", "family": "google", "draft_call": "d3", "check_call": "c3", "accepted": True,
         "reasons": []}],
        "unused_tail": {"anthropic": [], "google": [], "openai": ["tail"]}}
    accepted = {"anthropic": [], "google": ["extra"], "openai": ["acc"]}
    out = {r["artifact_id"]: r for r in commands.frame_ledger_rows(rows, cursor, accepted, ["acc"])}
    assert (out["acc"]["stage"], out["acc"]["reason"], out["acc"]["enrolled"]) == ("cohort", "enrolled", True)
    assert out["acc"]["key_call_ids"] == ["d1", "c1"]
    assert (out["rej"]["stage"], out["rej"]["reason"]) == ("key", "rejected:draft:reject")
    assert (out["skip"]["stage"], out["skip"]["reason"]) == ("selection", "skipped_shared_pr")
    assert (out["tail"]["stage"], out["tail"]["reason"]) == ("selection", "unused_tail")
    assert (out["extra"]["reason"], out["extra"]["accepted"], out["extra"]["enrolled"]) == (
        "accepted_not_enrolled", True, False)
    assert out[None]["stage"] == "nomination"


# ---------------------------------------------------------------------------
# Section 12 report: stopping replay, released receipts and votes
# ---------------------------------------------------------------------------


def _receipt(call_id, family="google", role="review", status="valid", klass="observed", started=True,
             end="2026-12-11T10:00:00.000000Z"):
    return {"call_id": call_id, "family": family, "role": role, "status": status, "class": klass,
            "started": started, "scheduled": True, "artifact_id": "a", "end_utc": end, "incident": "i"}


def _entries(*events):
    return [{"seq": i, "event": e, "call_id": c, "sha256": s, "utc": u}
            for i, (e, c, s, u) in enumerate(events)]


T = "2026-12-11T10:00:00.000000Z"


def test_stop_replay_accepts_justified_stops_and_rejects_unjustified_ones(tmp_path):
    from scripts.eval.cross_review_study.core import sha256_text

    receipts = {"a": _receipt("a", status="auth_failure", klass="infrastructure"),
                "b": _receipt("b", status="auth_failure", klass="infrastructure", started=False),
                "c": _receipt("c", family="openai", status="aborted_after_invalid", klass="administrative",
                              started=False)}
    closure = sha256_text(J(["google", "auth_failure"]))
    good = _entries(("open", None, None, T), ("start", "a", None, T), ("terminal", "a", "x", T),
                    ("closure", "a", closure, T), ("terminal", "b", "x", T), ("invalid", None, None, T),
                    ("terminal", "c", "x", T))
    summary = commands.replay_stops(good, receipts, 1, [], tmp_path)
    assert summary["closures"] == [{"family": "google", "code": "auth_failure", "first_call": "a"}]
    assert summary["aborted"] == 1 and summary["starts"] == 1
    early_abort = _entries(("start", "a", None, T), ("terminal", "a", "x", T), ("terminal", "c", "x", T))
    with pytest.raises(StudyError, match="before any invalidation"):
        commands.replay_stops(early_abort, receipts, 1, [], tmp_path)
    unjustified = _entries(("invalid", None, None, T))
    with pytest.raises(StudyError, match="justify"):
        commands.replay_stops(unjustified, receipts, 1, [], tmp_path)
    late_start = _entries(("start", "a", None, T), ("terminal", "a", "x", T), ("closure", "a", closure, T),
                          ("terminal", "b", "x", T), ("start", "c", None, T))
    receipts["c"] = _receipt("c", family="openai")
    with pytest.raises(StudyError, match="after the cohort was invalid"):
        commands.replay_stops(late_start, receipts, 1, [], tmp_path)


def test_released_receipts_reclassify_timeout_streaks_and_breaches():
    receipts = [_receipt("r1", family="anthropic", status="isolated_timeout", klass="itt"),
                _receipt("r2", family="anthropic", status="isolated_timeout", klass="itt"),
                _receipt("r3", family="google", status="isolated_timeout", klass="itt"),
                _receipt("r4", family="openai")]
    breach = [{"call_id": "r4", "code": "leakage", "evidence": "e", "analyst": "a", "utc": T}]
    out = {r["call_id"]: r for r in commands.released_receipts(receipts, ["r1", "r2", "r3", "r4"], breach)}
    assert (out["r1"]["status"], out["r1"]["class"], out["r1"]["reclassified_from"]) == (
        "clustered_timeout", "uncertain", "isolated_timeout")
    assert out["r3"]["status"] == "isolated_timeout" and "reclassified_from" not in out["r3"]
    assert (out["r4"]["status"], out["r4"]["class"]) == ("leakage", "integrity_breach")
    assert receipts[0]["status"] == "isolated_timeout"  # private receipts are untouched


def test_vote_evidence_with_an_identity_match_refuses_release():
    from scripts.eval.cross_review_study.matcher import expand_matcher

    matcher = Matcher(expand_matcher(author_emails=[], author_logins=[], host_ids=[], sha_inventory=[]))
    clean = {"slot_id": "s", "google": {"label": "key", "evidence": "N3 E1", "supported": True}, "openai": None}
    commands._check_released_votes([clean], matcher)
    leaky = {**clean, "openai": {"label": "new", "evidence": "as gemini noted at N3", "supported": True}}
    with pytest.raises(SpecGap, match="sanitized votes"):
        commands._check_released_votes([leaky], matcher)


def test_judge_findings_bound_is_twelve_maximal_objects():
    bound = json.loads(mat.judge_findings_bound())
    assert len(bound) == 12 and all(
        item == {"id": "f" * 16, "at": "N999999999", "trigger": "a" * 400, "failure": ""} for item in bound)
    assert mat.judge_message_bound_bytes("FILE F.py", "{}") > len(mat.judge_findings_bound())


# ---------------------------------------------------------------------------
# Section 8 reporting: zero causes, scalar rows, recall display set
# ---------------------------------------------------------------------------


def test_zero_causes_scalar_rows_and_recall_display_set():
    from scripts.eval.cross_review_study import reporting
    from tests.test_cross_review_study_analysis import FP, KEY, NEW, build, slot

    data = build({"a1": "anthropic", "g1": "google", "o1": "openai"},
                 slots_of={("a1", "google", 1): [slot(KEY, NEW)], ("a1", "google", 2): [slot(FP, FP)],
                           ("g1", "openai", 1): [slot(KEY, None)]},
                 status_of={("o1", "anthropic", 1): "schema_invalid"},
                 detectors={"a1": "openai", "g1": "openai", "o1": "anthropic"})
    causes = {r["reviewer"]: r["causes"] for r in reporting.zero_causes(data)}
    assert causes["google"]["disputed_match"] == 1 and causes["google"]["agreed_non_key"] == 1
    assert causes["openai"]["missing_judge"] == 1 and causes["anthropic"]["missing_review"] == 1
    assert causes["anthropic"]["valid_empty"] == 5
    rows = {(r["reviewer"], r["authorship"]): r for r in reporting.false_claims(data)}
    est = {e["measure"].split(":")[0]: e for e in rows[("google", "foreign")]["estimates"]}
    assert est["confirmed_false_per_submitted_slot"]["n"] == 2
    assert est["confirmed_false_per_submitted_slot"]["median"] == 0.5
    assert est["confirmed_false_per_resolved_slot"]["reason"] is None
    assert est["submitted_false_fraction_bounds"]["interval_kind"] == "bound"
    assert est["submitted_false_fraction_bounds"]["upper"] == 1.0
    empty = {e["measure"].split(":")[0]: e for e in rows[("anthropic", "same")]["estimates"]}
    assert empty["confirmed_false_per_submitted_slot"]["estimate"] is None
    assert empty["confirmed_false_per_submitted_slot"]["reason"] == "no submitted slot"
    third = build({"a1": "anthropic", "g1": "google", "o1": "openai", "o2": "openai"},
                  detectors={"a1": "openai", "g1": "openai", "o1": "anthropic", "o2": "openai"})
    estimates, notes = reporting.recall_rows(third)
    pair = next(n for n in notes if n.get("pair") == "anthropic+google")
    # Every artifact with an OpenAI detector is shown, including the OpenAI-authored one;
    # the reciprocal comparison uses only the anthropic and google author strata.
    assert {a["artifact_id"] for a in pair["artifacts"]} == {"a1", "g1", "o2"}
    reciprocal = next(e for e in estimates if e.measure == "reciprocal:anthropic+google")
    assert set(reciprocal.artifact_values) == {"a1", "g1"}


# ---------------------------------------------------------------------------
# Section 9 routing inventory
# ---------------------------------------------------------------------------


def test_routing_inventory_validation_and_unavailable_marking(tmp_path):
    import hashlib

    from scripts.eval.cross_review_study import reporting

    assert reporting.validate_routing_inventory(None, tmp_path)["unavailable"] == list(reporting.ROUTING_FILES)
    data = b'{"consultation_id":"c1"}\n'
    (tmp_path / "requests.jsonl").write_bytes(data)
    doc = {"export_utc": "2026-12-09T20:00:00Z", "coverage": {"from": "2026-11-19T00:00:00Z",
                                                              "to": "2026-12-08T00:00:00Z"},
           "sources": {"requests.jsonl": "postgres:consultations (read-only)"},
           "files": {"requests.jsonl": {"path": "requests.jsonl", "bytes": len(data),
                                        "sha256": hashlib.sha256(data).hexdigest()}},
           "unavailable": ["receipts.jsonl", "durable.jsonl", "decisions.jsonl"]}
    frozen = reporting.validate_routing_inventory(doc, tmp_path, where="/c.json")
    assert frozen["status"] == "available" and frozen["window"][0].startswith("2026-11-19")
    with pytest.raises(StudyError, match="partition"):
        reporting.validate_routing_inventory({**doc, "unavailable": ["receipts.jsonl"]}, tmp_path)
    with pytest.raises(SpecGap, match="routing properties"):
        reporting.routing_from_export(tmp_path, frozen)
    (tmp_path / "requests.jsonl").write_bytes(b"changed\n")
    with pytest.raises(StudyError, match="does not match"):
        reporting.routing_from_export(tmp_path, frozen)
    rows = reporting.routing_missing(frozen, "not supplied")
    assert len(rows) == 3 and rows[0]["frozen_inputs"] == ["requests.jsonl"]
