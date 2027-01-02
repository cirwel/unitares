"""Conformance fixtures for the registered protocol's screening, key and freeze rules."""

from __future__ import annotations

import json
import subprocess
from fractions import Fraction
from pathlib import Path

import pytest

from scripts.eval.cross_review_study import capacity as cap
from scripts.eval.cross_review_study import commands, gitsrc, material as mat, screening, sources
from scripts.eval.cross_review_study.core import (
    CARD_CAP, KEY_MESSAGE_CAP, PINS, J, StudyError, artifact_id, check_id_collisions,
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


def test_setext_heading_with_a_term_starts_a_skip_and_multi_line_content_ends_skip():
    assert sources.clean_description("Intro\n\nreview notes\n------\nhidden\n\n# Next\nvisible") == [
        "Intro", "", "# Next", "visible"]
    assert sources.clean_description("Intro\n\n## review\nhidden\nmore\nNext section\n=====\nbody") == [
        "Intro", "", "hidden", "more", "Next section", "=====", "body"]


def test_fenced_trailer_line_stripped_and_indexed_lines_keep_source_numbers():
    assert sources.clean_description("a\n```\nModel: x\n```\nb") == ["a", "```", "```", "b"]
    assert sources.clean_description_indexed("t\n\n## provenance\nx\n## Other\ny\nModel: z") == [
        (1, "t"), (2, ""), (5, "## Other"), (6, "y")]


# ---------------------------------------------------------------------------
# Section 4.2 primary metadata: empty archived body; absent fields recorded
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("title, body, has_row, source", [
    # Amendment 1, Section 4.2: both archived fields need a character outside ASCII whitespace.
    ("T", "Body line.", True, "archived_pr"),
    ("T", "", True, "landed_description"),
    ("T", None, True, "landed_description"),
    ("T", " \t\n", True, "landed_description"),
    (" ", "Body line.", True, "landed_description"),
    (None, "Body line.", True, "landed_description"),
    ("T", "Body line.", False, "landed_description"),
])
def test_description_fallback_tests_both_archived_fields(title, body, has_row, source):
    landed = "fix: x (#2)\n\nThe landed body explains the repair.\n"
    desc = sources.fix_description(archive_title=title, archive_body=body, has_row=has_row,
                                   landed_message=landed)
    assert desc.source == source and desc.has_primary_evidence
    if source == "archived_pr":
        assert desc.locators == [("archived_title", 1), ("archived_body", 1)]
    else:
        assert desc.lines == ["fix: x (#2)", "The landed body explains the repair."]
        assert desc.locators == [("landed_subject", 1), ("landed_body", 1)]


def test_description_availability_is_tested_before_cleaning():
    # The archived body is nonblank before cleaning, so the archived pair is used; cleaning
    # then leaves no description and the case lacks primary repair evidence.
    desc = sources.fix_description(archive_title="T", archive_body="Model: gpt-6.2-sol\n", has_row=True,
                                   landed_message="fix: x (#2)\n\nThe landed body explains the repair.\n")
    assert desc.source == "archived_pr" and not desc.has_primary_evidence


def test_description_fallback_through_screen(tmp_path):
    repo = make_repo(tmp_path)
    intro, fix = simple_pair(repo, fix_body="Restores the widget totals.")
    arch = archive_with(tmp_path / "arch", [archive_row(11, fix, title="fix: remove", body="   \n")])
    private, _, rows = screen(tmp_path, repo, arch)
    meta = load_jsonl_file(private / "inputs" / "source-metadata-v0.jsonl")
    assert next(m for m in meta if m["intro_pr"] == 10)["description_source"] == "landed_description"
    dossier = (private / "candidates" / artifact_id(10, 11) / "dossier.txt").read_text()
    assert "D2 | Restores the widget totals." in dossier
    assert row_for(rows, 10, 11)["stage"] == "screened"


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


def test_generated_marker_on_one_side_excludes(tmp_path):
    repo = make_repo(tmp_path)
    old = repo.commit({"src/g.py": "x = 1\n"}, "chore: g (#2)", when="2026-09-02T00:00:00+00:00")
    new = repo.commit({"src/g.py": "# do not edit\nx = 2\n"}, "feat: g (#3)", when="2026-09-03T00:00:00+00:00")
    assert screening.code_filter(str(repo.path), _change(repo, old, new, "src/g.py"),
                                 packet=False)[1] == "generated_marker"


# ---------------------------------------------------------------------------
# Section 4.1 frame: duplicates, excluded PRs, readings of "duplicate PR numbers"
# ---------------------------------------------------------------------------


def test_sha_prefix_inventory_is_source_units_and_their_first_parents(tmp_path):
    # Amendment 1, Section 12: the distinct full SHAs of the Section 4.1 source units and the
    # immediate first parent of each, regardless of the parent's date, parent count or PR.
    repo = make_repo(tmp_path)
    base = repo.head()  # pre-window, the parent of #10
    unit10 = repo.commit({"src/a.py": "a = 1\n"}, "feat: a (#10)", when="2026-10-02T00:00:00+00:00")
    merge = merge_landing(repo, "Merge (#20)", "2026-10-03T00:00:00+00:00", {"src/m.py": "m = 1\n"})
    unit30 = repo.commit({"src/b.py": "b = 1\n"}, "feat: b (#30)", when="2026-10-04T00:00:00+00:00")
    dup_a = repo.commit({"src/c.py": "c = 1\n"}, "feat: c (#40)", when="2026-10-05T00:00:00+00:00")
    dup_b = repo.commit({"src/c.py": "c = 2\n"}, "feat: c again (#40)", when="2026-10-06T00:00:00+00:00")
    unit50 = repo.commit({"src/d.py": "d = 1\n"}, "feat: d (#50)", when="2026-10-07T00:00:00+00:00")
    excluded = repo.commit({"src/e.py": "e = 1\n"}, "feat: e (#2721)", when="2026-10-08T00:00:00+00:00")
    private, _, _ = screen(tmp_path, repo)
    inventory = load_json_file(private / "inputs" / "matcher-v0.json")["sha_prefix_inventory"]
    assert inventory == sorted({unit10, base, unit30, merge, unit50, dup_b})
    assert dup_a not in inventory and excluded not in inventory


def test_frame_duplicates_and_excluded_prs(tmp_path):
    repo = make_repo(tmp_path)
    repo.commit({"src/a.py": "a = 1\n"}, "feat: a (#2720)", when="2026-10-02T00:00:00+00:00")
    repo.commit({"src/b.py": "b = 1\n"}, "feat: b (#30)", when="2026-10-03T00:00:00+00:00")
    repo.commit({"src/c.py": "c = 1\n"}, "feat: c again (#30)", when="2026-10-04T00:00:00+00:00")
    frame = screening.enumerate_frame(str(repo.path), repo.head())
    assert frame.excluded == {2720: "excluded_pr", 30: "duplicate_pr_number"}
    assert set(frame.units) == set()


def merge_landing(repo, message: str, when: str, files: dict[str, str]) -> str:
    """A first-parent merge landing: a side branch merged with --no-ff."""
    env = {"GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when, "GIT_AUTHOR_NAME": "Dev",
           "GIT_AUTHOR_EMAIL": "dev@example.invalid", "GIT_COMMITTER_NAME": "Dev",
           "GIT_COMMITTER_EMAIL": "dev@example.invalid"}
    repo.git("checkout", "-q", "-b", "side")
    repo.commit(files, "side work", when=when)
    repo.git("checkout", "-q", "main")
    repo.git("merge", "-q", "--no-ff", "side", "-m", message, env=env)
    repo.git("branch", "-q", "-D", "side")
    return repo.head()


def test_pr_numbers_on_pre_window_landings_and_merges_are_outside_the_count(tmp_path):
    # Amendment 1, Section 4.1: count terminal PR numbers among in-window single-parent
    # landings only; a pre-window landing or an in-window merge with the same number does
    # not make the number a duplicate.
    repo = make_repo(tmp_path)
    repo.commit({"src/old.py": "x = 1\n"}, "feat: early (#10)", when="2026-09-05T00:00:00+00:00")
    intro, fix = simple_pair(repo, intro_pr=10, fix_pr=11)
    merge = merge_landing(repo, "Merge pull request (#11)", "2026-10-03T00:00:00+00:00", {"src/m.py": "m = 1\n"})
    frame = screening.enumerate_frame(str(repo.path), repo.head())
    assert frame.units[10].sha == intro and frame.units[11].sha == fix
    assert merge in frame.by_sha and merge not in {l.sha for l in frame.numbered}
    assert frame.excluded == {}
    _, _, rows = screen(tmp_path, repo)
    assert row_for(rows, 10, 11)["stage"] == "screened"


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


def test_repeated_bytes_in_the_introducing_file_do_not_affect_the_blame_lookup(tmp_path):
    # Amendment 1, Section 4.4: the lookup is by fix-parent path and old line number; equal
    # bytes at any other line number have no bearing on it.
    repo = make_repo(tmp_path)
    repo.commit({"src/core.py": lines_with(lines_with(BASE, 5, ["    return None"]), 20, ["    return None"])},
                "feat: twice [model:gpt-6.2-sol] (#10)\n\nbody\n", when="2026-10-02T00:00:00+00:00")
    after = (repo.path / "src/core.py").read_text()
    repo.commit({"src/core.py": after.replace("line_5 = 5\n    return None\n", "line_5 = 5\n", 1)},
                "fix: one (#11)\n\nDrops one.\n\nDefect-in: #10\n", when="2026-10-02T01:00:00+00:00")
    frame = screening.enumerate_frame(str(repo.path), repo.head())
    mapping = screening.map_fix(str(repo.path), frame, frame.units[11], {})
    assert mapping.denominator == 1 and mapping.mapped == {(10, "src/core.py"): [6]}
    _, _, rows = screen(tmp_path, repo)
    row = row_for(rows, 10, 11)
    assert (row["mapped"], row["denominator"], row["tier"], row["stage"]) == (1, 1, 1, "screened")


def test_blame_lookup_counts_a_deletion_only_for_exactly_one_qualifying_origin_tuple(tmp_path):
    repo = make_repo(tmp_path)
    repo.commit({"src/core.py": lines_with(BASE, 5, ["dup = 1", "dup = 1"])},
                "feat: dup [model:gpt-6.2-sol] (#10)\n\nbody\n", when="2026-10-02T00:00:00+00:00")
    repo.commit({"src/core.py": BASE}, "fix: drop (#11)\n\nDrops.\n", when="2026-10-02T01:00:00+00:00")
    frame = screening.enumerate_frame(str(repo.path), repo.head())
    fix, intro = frame.units[11], frame.units[10]
    path = "src/core.py"
    line = gitsrc.DiffLine("-", b"dup = 1", True, 6, None)

    def blamed(origin_line, content=b"dup = 1"):
        return gitsrc.BlameLine(6, intro.sha, origin_line, path, content, False)

    one = screening._lookup_deletion(str(repo.path), frame, fix, path, line, [blamed(6)], {})
    assert one[0] == (10, path) and one[1].origin_line == 6
    # The same qualifying tuple twice is still one distinct tuple.
    assert screening._lookup_deletion(str(repo.path), frame, fix, path, line, [blamed(6), blamed(6)],
                                      {})[0] == (10, path)
    # Two distinct qualifying tuples (lines 6 and 7 both hold the added bytes): denominator only.
    assert screening._lookup_deletion(str(repo.path), frame, fix, path, line, [blamed(6), blamed(7)],
                                      {}) == ("multiple_qualifying_origins", None)
    # Zero qualifying tuples: the first test that failed.
    assert screening._lookup_deletion(str(repo.path), frame, fix, path, line, [blamed(2)], {}) == (
        "no_matching_added_line", None)
    assert screening._lookup_deletion(str(repo.path), frame, fix, path, line, [], {}) == (
        "blame_unavailable", None)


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
        sha7=intro[:7], upper=intro.upper(), full=intro, sha6=intro[:6]), when="2026-10-04T00:00:00+00:00")
    return repo


def test_tier_one_through_a_defect_in_sha_prefix(tmp_path):
    repo = _defect_repo(tmp_path, "Defect-in: {sha7}\n")
    _, _, rows = screen(tmp_path, repo)
    assert row_for(rows, 10, 12)["tier"] == 1 and row_for(rows, 11, 12)["tier"] == 2


@pytest.mark.parametrize("lines, cited", [
    # Amendment 1, Section 4.5: every column-zero Defect-in line outside fenced code and
    # block quotes, field name ASCII case-insensitive; whole hex runs of 7-40, lowercased.
    ("Defect-in: {sha7}\nDefect-in: none\n", True),
    ("Defect-in: none\nDefect-in: {sha7}\n", True),
    ("Defect-in: {upper}\n", True),
    ("DEFECT-IN: {sha7}\n", True),
    ("defect-in: see ({sha7}), introduced there\n", True),
    ("Defect-in:{sha7}\n", True),
    ("> Defect-in: {sha7}\n", False),
    (" Defect-in: {sha7}\n", False),
    ("Defect-in {sha7}\n", False),
    ("Defect in: {sha7}\n", False),
    ("Defect-in: {full}0\n", False),  # a 41-digit run is never tested in pieces
    ("Defect-in: {sha6}\n", False),  # too short
    ("Defect-in: {sha7}abcz\n", False),  # the maximal run is longer than the SHA prefix
    ("Fixes {sha7}.\n", False),
])
def test_defect_in_sha_citations(tmp_path, lines, cited):
    repo = _defect_repo(tmp_path, lines)
    _, _, rows = screen(tmp_path, repo)
    row = row_for(rows, 10, 12)
    assert (row["tier"] == 1) == cited, row
    if not cited:
        assert (row["tier"], row["stage"], row["reason"]) == (None, "priority", "no_tier")


def test_defect_in_sha_citation_in_an_archived_title_and_body(tmp_path):
    repo = _defect_repo(tmp_path, "No citation here.\n")
    intro = repo.git("rev-list", "--max-count=1", "--grep", "#10", "HEAD").strip()
    fix = repo.head()
    for kw in ({"title": f"Defect-in: {intro[:9].upper()}", "body": "Restores."},
               {"title": "fix: undo", "body": f"Restores.\n\nDefect-in: {intro[:12]}\n"}):
        arch = archive_with(tmp_path / f"arch-{len(kw['title'])}", [archive_row(12, fix, **kw)])
        _, _, rows = screen(tmp_path, repo, arch, sub=f"p-{len(kw['title'])}")
        assert row_for(rows, 10, 12)["tier"] == 1


def test_defect_in_run_must_resolve_to_exactly_one_earlier_landing(tmp_path, monkeypatch):
    repo = _defect_repo(tmp_path, "Defect-in: {sha7}\n")
    frame = screening.enumerate_frame(str(repo.path), repo.head())
    archive = screening.load_archive(empty_archive(tmp_path / "arch"), frame)
    fix, intro = frame.units[12], frame.units[10]
    assert screening.fix_citations(str(repo.path), frame, archive, fix) == {10}
    monkeypatch.setattr(gitsrc, "disambiguate", lambda repo_, run: [intro.sha, "f" * 40])
    assert screening.fix_citations(str(repo.path), frame, archive, fix) == set()
    monkeypatch.setattr(gitsrc, "disambiguate", lambda repo_, run: [fix.sha])
    assert screening.fix_citations(str(repo.path), frame, archive, fix) == set()  # not earlier
    monkeypatch.setattr(gitsrc, "disambiguate", lambda repo_, run: [fix.parents[0][:39] + "x"])
    assert screening.fix_citations(str(repo.path), frame, archive, fix) == set()


def test_defect_in_values_and_whole_hex_runs():
    assert sources.defect_in_values("x\nDefect-in: abc1234 and deadbeefcafe\nDefect-in: #7\n") == [
        " abc1234 and deadbeefcafe", " #7"]
    # The pinned plain-line filter skips fenced code and block quotes. (A fenced Defect-in
    # line in a fix description also meets the separate dossier-cleaning refusal.)
    assert sources.defect_in_values("```\nDefect-in: abc1234\n```\n> Defect-in: abc1234\n") == []
    assert sources.defect_in_values("~~~\nDefect-in: abc1234\n~~~\nDefect-In: def5678\n") == [" def5678"]
    assert sources.sha_runs("abc1234 and DEADBEEFcafe f00 " + "a" * 41) == ["abc1234", "deadbeefcafe"]
    assert sources.sha_runs("x" + "0" * 40 + "y") == ["0" * 40]


# ---------------------------------------------------------------------------
# Section 4.6 author stratum: readings of "standalone Model: line" and trailers
# ---------------------------------------------------------------------------


def stratum(**kw):
    args = {"archived_body": None, "subject": "feat: x (#1)", "landing_message": "feat: x (#1)\n",
            "archive_trailers": [], "head_branch": None}
    args.update(kw)
    return sources.author_stratum(**args)


@pytest.mark.parametrize("body, family", [
    # Amendment 1, Section 4.6: the pinned plain-line filter skips fenced code and block
    # quotes; a field is a column-zero name immediately followed by a colon, matched with
    # ASCII case folding; its value loses outer ASCII whitespace; the last eligible field wins.
    ("Body.\n\n```\nModel: gpt-6.2-sol\n```\n", None),
    ("Body.\n\n> Model: gpt-6.2-sol\n", None),
    ("Body.\n\n Model: gpt-6.2-sol\n", None),
    ("Body.\n\nModel : gpt-6.2-sol\n", None),
    ("Body.\n\nmodel: gpt-6.2-sol\n", "openai"),
    ("Body.\n\nMODEL:\t gpt-6.2-sol \t\n", "openai"),
    ("Model: claude-opus-5-5\n\nBody.\n\nModel: gpt-6.2-sol\n", "openai"),
    ("Model: gpt-6.2-sol\n```\nModel: claude-opus-5-5\n```\n", "openai"),
])
def test_pr_body_model_field(body, family):
    got = stratum(archived_body=body)
    assert got.family == family
    if family is None:
        assert got.reason == "no_model_declaration"


def test_landing_body_fields_anywhere_outside_code_and_quotes():
    message = "feat: x (#1)\n\nBody.\n\nModel: gpt-6.2-sol\nUNITARES agent: u\n\nCo-authored-by: A <a@x>\n"
    got = stratum(landing_message=message)
    assert got.family == "openai" and "landing_model:gpt-6.2-sol" in got.basis
    fenced = "feat: x (#1)\n\n```\nModel: gpt-6.2-sol\n```\n> Model: claude-opus-5-5\n"
    assert stratum(landing_message=fenced).reason == "no_model_declaration"
    # The subject is not part of the body.
    assert stratum(landing_message="Model: gpt-6.2-sol\n").reason == "no_model_declaration"


def test_archived_commit_trailers_use_the_same_field_rules():
    assert stratum(archive_trailers=["MODEL:  gpt-6.2-sol "]).family == "openai"
    assert stratum(archive_trailers=[" Model: gpt-6.2-sol"]).reason == "no_model_declaration"
    got = stratum(subject="feat: x [model:gpt-6.2-sol] (#1)",
                  archive_trailers=["co-authored-by: helper <gemini-4-neon-high@x.invalid>"])
    assert got.family is None and "coauthor:google" in got.basis


@pytest.mark.parametrize("entry", [
    "Model: gpt-6.2-sol\nModel: claude-opus-5-5",
    "Model: gpt-6.2-sol\n continued",
    "\nModel: gpt-6.2-sol",
    "Model: x\rModel: y",
])
def test_multi_line_commit_trailers_entry_refuses(entry):
    with pytest.raises(StudyError, match="multi-line commit_trailers entry"):
        stratum(archive_trailers=[entry])


def test_trailer_entries_have_no_line_endings():
    with pytest.raises(StudyError, match="multi-line"):
        stratum(archive_trailers=["Model: gpt-6.2-sol\n"])


@pytest.mark.parametrize("coauthor, family", [
    # A Co-authored-by value names a model only through the registered identifier pattern.
    ("Claude Opus 5.5 <noreply@anthropic.com>", "openai"),
    ("Dev Person <dev@example.invalid>", "openai"),
    ("GPT-6.2-SOL <x@y>", "openai"),
    ("bot <x@y> via gpt-6.2-sol", "openai"),
    ("xgemini-4 <x@y>", "openai"),  # no identifier: a letter precedes the prefix
    ("gemini-4-neon-high <x@y>", None),
    ("Gemini-4 <x@y>", None),
])
def test_co_authored_by_model_identifiers(coauthor, family):
    got = stratum(subject="feat: x [model:gpt-6.2-sol] (#1)",
                  landing_message=f"feat\n\nBody.\n\nCo-authored-by: {coauthor}\n")
    assert got.family == family
    if family is None:
        assert got.reason == "coauthor_contradiction"


def test_coauthor_only_does_not_declare():
    assert stratum(landing_message="feat\n\nBody.\n\nCo-authored-by: gpt-6.2-sol <x@y>\n").family is None
    both = stratum(landing_message="feat\n\nCo-authored-by: gpt-6.2-sol <x@y>\n"
                                   "Co-authored-by: claude-opus-5-5 <z@y>\n")
    assert both.family is None
    assert both.reason == "no_model_declaration"


def test_unmappable_excludes_even_with_mappable():
    assert stratum(subject="feat: x [model:claude-opus-5-5] (#1)",
                   landing_message="f\n\nModel: unavailable\n").family is None
    assert stratum(landing_message="f\n\nModel: unavailable\n").reason == "unmappable_declaration"


def test_empty_model_excludes():
    assert stratum(landing_message="f\n\nModel:  \n").reason == "empty_model_declaration"
    assert stratum(archived_body="Model: gpt-6.2-sol\n\nModel:\n").reason == "empty_model_declaration"
    assert stratum(subject="feat: x [model:] (#1)").reason == "empty_model_declaration"
    assert stratum(subject="feat: x [model:gpt-6.2-sol] (#1)", landing_message="f\n\nModel:\n").family is None


@pytest.mark.parametrize("subject", ["feat: x [model: gpt-6.2-sol] (#1)", "feat: x [model:gpt-6.2-sol ] (#1)",
                                     "feat: x [model:\tgpt-6.2-sol] (#1)"])
def test_subject_tag_trim(subject):
    assert stratum(subject=subject).family == "openai"


def test_vt_and_ff_are_ascii_whitespace(tmp_path):
    landed = "fix: x (#2)\n\nThe landed body explains the repair.\n"
    for title, body in (("T", "\x0b"), ("\x0c ", "Body.")):
        assert sources.fix_description(archive_title=title, archive_body=body, has_row=True,
                                       landed_message=landed).source == "landed_description"
    for ws in ("\x0b", "\x0c"):
        assert stratum(archive_trailers=[f"Model: {ws}gpt-6.2-sol{ws}"]).family == "openai"
        assert sources._first_line("Model: a" + ws) == "Model: a" + ws
    assert sources.fix_description(archive_title="T\x0c", archive_body="Body.\x0b", has_row=True,
                                   landed_message=landed).source == "archived_pr"
    repo = make_repo(tmp_path)
    old = repo.commit({"src/ff.py": "a = 1\n", "src/vt.py": "a = 1\n", "src/plain.py": "a = 1\n"},
                      "chore: olds (#2)", when="2026-09-02T00:00:00+00:00")
    new = repo.commit({"src/ff.py": "a = 1\n\x0c\n", "src/vt.py": "a = 1\x0b\n", "src/plain.py": "a = 1\n\n"},
                      "feat: news (#3)", when="2026-09-03T00:00:00+00:00")
    for path in ("src/ff.py", "src/vt.py"):
        assert screening.code_filter(str(repo.path), _change(repo, old, new, path),
                                     packet=False)[1] == "whitespace_only_delta"
    assert screening.code_filter(str(repo.path), _change(repo, old, new, "src/plain.py"),
                                 packet=False)[1] == "whitespace_only_delta"
    assert not screening._blank(b"  x") and screening._blank(b" \t")
    assert screening._blank(b"\x0c")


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


def _tests_section(tmp_path, tests: dict[str, str], intro_extra: dict[str, str] | None = None,
                   fix_extra: dict[str, str] | None = None) -> str:
    repo = make_repo(tmp_path)
    repo.commit({"src/core.py": lines_with(BASE, 5, ["widget_total = 1"]), **(intro_extra or {})},
                "feat: widget [model:gpt-6.2-sol] (#10)\n\nbody\n", when="2026-10-02T00:00:00+00:00")
    repo.commit({"src/core.py": BASE, **tests, **(fix_extra or {})},
                "fix: widget (#11)\n\nRestores totals.\n\nDefect-in: #10\n", when="2026-10-02T01:00:00+00:00")
    private, _, _ = screen(tmp_path, repo)
    dossier = (private / "candidates" / artifact_id(10, 11) / "dossier.txt").read_text()
    return dossier.split("\nTESTS", 1)[1]


@pytest.mark.parametrize("test_line, included", [
    # Amendment 1, Section 5: whole tokens (?<![A-Za-z_0-9])[A-Za-z_][A-Za-z_0-9]{2,}(?![A-Za-z_0-9])
    # on line content without the diff sign, intersected by case-sensitive byte equality.
    ("widget_total_extra = 1", False),
    ("my_widget_total = 1", False),
    ("Widget_Total = 1", False),
    ("assert(widget_total)", True),
    ("x = {'k': widget_total}", True),
    ("x = 1  # widget_total", True),
])
def test_test_hunk_tokens_are_whole_and_case_sensitive(tmp_path, test_line, included):
    tests = _tests_section(tmp_path, {"tests/test_x.py": test_line + "\n"})
    assert (tests == f"\n@@\nT1 | +{test_line}") == included and (tests == "") != included


def test_test_hunk_tokens_come_only_from_the_selected_introducing_file(tmp_path):
    # ``helper_only`` is added by the introducing PR in another file; it does not count.
    tests = _tests_section(tmp_path, {"tests/test_x.py": "helper_only = 1\n"},
                           intro_extra={"src/other.py": "helper_only = 2\n"})
    assert tests == ""


def test_removed_test_lines_supply_tokens(tmp_path):
    tests = _tests_section(tmp_path, {"tests/test_x.py": "keep = 1\n"},
                           intro_extra={"tests/test_x.py": "keep = 1\nold = widget_total\n"})
    assert tests == "\n@@\nT1 |  keep = 1\nT2 | -old = widget_total"


def test_test_excerpt_truncation(tmp_path):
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


def test_reverify_key_distinguishes_boolean_and_integer_values(tmp_path, new_file_candidate):
    cand, matcher = new_file_candidate
    aid = artifact_id(30, 32)
    private = tmp_path / "private"
    keys = private / "keys"
    proposal = draft(severity=1)
    for role, value in (("draft", proposal), ("check", check())):
        directory = keys / key_call_id(aid, role)
        directory.mkdir(parents=True)
        (directory / "final.bin").write_text(J(value))
    _, card = commands.draft_problems(cand, proposal, matcher)
    stored = J({"accepted": True, "card": card, "draft": proposal, "check": check()})
    path = keys / f"{aid}.json"
    path.write_text(stored + "\n")
    commands._reverify_key(private, aid, matcher)
    for field in ("card", "draft", "accepted"):
        changed = json.loads(stored)
        if field == "accepted":
            changed[field] = 1
        else:
            changed[field]["target"]["severity"] = True
        path.write_text(J(changed) + "\n")
        with pytest.raises(StudyError, match="differs from its receipts"):
            commands._reverify_key(private, aid, matcher)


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


@pytest.mark.parametrize("trigger, rejected", [
    # Amendment 1, Section 12: the matcher runs on every decoded string value of the card,
    # separately; object keys, JSON syntax and serialization escapes are outside the screen.
    ("calls\tagy at start", True),       # J escapes the TAB as \t, hiding the boundary
    ("calls\x01agy at start", True),     # J writes \u0001, so "1agy" has no boundary there
    ("x\x08ee1234 y", False),            # J writes \b, so "bee1234" would match only in J bytes
    ("plain trigger", False),
])
def test_card_screen_reads_decoded_string_values(new_file_candidate, trigger, rejected):
    cand, matcher = new_file_candidate
    card = mat.build_card(draft(trigger=trigger)["target"], cand.dossier)
    assert commands.card_identity_match(card, matcher) == rejected
    problems = commands.draft_problems(cand, draft(trigger=trigger), matcher)[0]
    assert ("identity match in card text" in problems) == rejected


def test_card_screen_scans_each_value_separately_and_recursively(new_file_candidate):
    _, matcher = new_file_candidate
    # Two values that only match when joined, and a key that would match, do not reject.
    assert not commands.card_identity_match({"target": {"trigger": "cla", "mechanism": "ude"},
                                             "evidence": [{"claude": "x"}]}, matcher)
    assert commands.card_identity_match({"target": {"primary": ["N1"]},
                                         "evidence": [{"id": "E1", "excerpt": "see #12"}]}, matcher)
    assert commands.card_identity_match({"a": [["deep", ["codex here"]]]}, matcher)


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
# Section 1 registration and amendment identity
# ---------------------------------------------------------------------------


def test_protocol_check_on_this_checkout_records_registration_and_amendments():
    registration_utc, amendments = commands._protocol_check(commands.REPO_ROOT)
    assert registration_utc == "2026-12-09T09:02:03.000000Z"
    assert len(amendments) == 3
    latest = amendments[-1]
    assert (latest["amendment"], latest["commit"], latest["utc"]) == (
        3, "7696ce4d50a73dcfb6a43f3658093075c3a17be1", "2027-01-02T10:38:28.000000Z")
    assert latest["protocol_sha256"] == "8984154e747b7967e09f7c966da32ec4eb77d8638cff2c887b962cb6110a833e"
    record = amendments[0]
    assert (record["amendment"], record["commit"], record["utc"]) == (
        1, "9b3322ce59c2bcb37f8a4f76a755c142c12ae2a1", "2026-12-09T21:41:13.000000Z")
    assert amendments[-1]["protocol_sha256"] == commands.PROTOCOL_IN_FORCE_SHA256
    assert {"author", "reason", "approval", "changed"} <= set(record)


@pytest.mark.parametrize("changed", ["registration.txt", "amendment-1.txt", "amendment-2.txt", "current"])
def test_protocol_check_after_squash_and_tamper(tmp_path, changed):
    import shutil

    rel = Path(commands.PROTOCOL_RELPATH)
    where = tmp_path / rel
    where.parent.mkdir(parents=True)
    shutil.copyfile(commands.REPO_ROOT / rel, where)
    history = where.parent / "cross-review-history"
    shutil.copytree((commands.REPO_ROOT / rel).parent / history.name, history)
    assert commands._protocol_check(tmp_path) == commands._protocol_check(commands.REPO_ROOT)
    bad = where if changed == "current" else history / changed
    bad.write_bytes(b"changed")
    with pytest.raises(StudyError, match="protocol file differs"):
        commands._protocol_check(tmp_path)


def test_approval_bound_to_amendment_and_time():
    config = {"approval": {"ref": "prior", "utc": "2026-12-09T09:07:05Z"}}
    with pytest.raises(StudyError, match="SHA-256"):
        commands.approval(config)
    approval = config["approval"]
    approval.update(utc="2027-01-02T10:38:28Z", protocol_sha256=commands.AMENDMENTS[1]["protocol_sha256"])
    with pytest.raises(StudyError, match="SHA-256"):
        commands.approval(config)
    approval["protocol_sha256"] = commands.PROTOCOL_IN_FORCE_SHA256
    assert commands.approval(config)[1] == commands.APPROVAL_FLOOR
    approval["utc"] = "2027-01-02T10:38:27Z"
    with pytest.raises(StudyError, match="predates"):
        commands.approval(config)
    approval["utc"] = "2027-01-09T17:30:00Z"
    with pytest.raises(StudyError, match="preparation window"):
        commands.approval(config)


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
    assert entry["snapshot"] == screening.PINNED_SNAPSHOT and entry["sha256"] == screening.PINNED_PARSER_SHA256
    # Shallow clones lack PINNED_SNAPSHOT in local Git history; digest verification still holds.
    shallow = make_repo(tmp_path / "shallow")
    (shallow.path / "scripts" / "dev").mkdir(parents=True)
    target = shallow.path / screening.PINNED_PARSER_RELPATH
    target.write_bytes((screening.REPO_ROOT / screening.PINNED_PARSER_RELPATH).read_bytes())
    assert screening.check_pinned_parser(shallow.path) == entry
    target.write_text("changed\n")
    with pytest.raises(StudyError, match="differs from the pinned copy"):
        screening.check_pinned_parser(shallow.path)
    target.unlink()
    with pytest.raises(StudyError, match="cannot read detection_fields parser"):
        screening.check_pinned_parser(shallow.path)
    assert any(str(p).endswith(screening.PINNED_PARSER_RELPATH) for p in commands.RUNNER_FILES)


# ---------------------------------------------------------------------------
# Section 3 capacity
# ---------------------------------------------------------------------------


def reading(value, minute, *, usage="study_only", calls=1, reset="r1", meter="m", family="google",
            unit="percent", binding=True, exhausted=False, resolution=1):
    return {"meter": meter, "family": family, "unit": unit, "display_resolution": resolution,
            "time": f"2027-01-09T10:{minute:02d}:00Z", "reset_id": reset, "value": value, "binding": binding,
            "exhausted": exhausted, "interval_usage": usage, "study_calls_since_previous": calls,
            "_time": parse_utc(f"2027-01-09T10:{minute:02d}:00Z")}


@pytest.mark.parametrize("resolutions, expected_rate", [
    # Amendment 1, Section 3: the span stays intact across resolution changes and uses the
    # larger of its two endpoint resolutions; intermediate resolutions are ignored.
    ((1, 0.5, 0.5), Fraction(5, 2)),    # (50 - 46 + 1) / 2
    ((0.5, 0.5, 2), Fraction(6, 2)),    # (50 - 46 + 2) / 2
    ((1, 5, 1), Fraction(5, 2)),        # the intermediate 5 is ignored
    ((0.25, 1, 0.5), Fraction(9, 4)),   # (50 - 46 + 0.5) / 2
])
def test_resolution_change_keeps_the_span_and_uses_the_larger_endpoint(resolutions, expected_rate):
    rows = [reading(50, 0, usage=None, calls=None, resolution=resolutions[0]),
            reading(48, 1, resolution=resolutions[1]), reading(46, 2, resolution=resolutions[2])]
    meter = cap.meter_capacity(rows)
    assert len(meter.spans) == 1 and meter.spans[0].calls == 2 and meter.spans[0].rate == expected_rate
    assert meter.usable_calls == int(Fraction(46) // expected_rate)
    record = cap.calculation_record([meter], cap.family_capacities([meter]),
                                    cap.remaining_allowances(cap.attempts_by_role([])))
    assert Fraction(record["meters"][0]["spans"][0]["display_resolution"]) == max(
        Fraction(str(resolutions[0])), Fraction(str(resolutions[2])))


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
    # Amendment 1, Section 3: binding capacity is unknown with no readings, readings only for
    # nonbinding meters, or any unknown binding meter, mixed with measured ones or not.
    measured = cap.meter_capacity([reading(17, 0, unit="calls", usage=None, calls=None, meter="a")])
    unknown = cap.meter_capacity([reading(50, 0, usage=None, calls=None, meter="b")])
    nonbinding = cap.meter_capacity([reading(17, 0, unit="calls", usage=None, calls=None, meter="c",
                                             binding=False)])
    states = {
        "unknown only": [unknown], "measured only": [measured], "mixed": [measured, unknown],
        "nonbinding only": [nonbinding], "no readings": [], "measured and nonbinding": [measured, nonbinding],
    }
    got = {name: cap.family_capacities(meters)["google"].unknown_binding for name, meters in states.items()}
    assert got == {"unknown only": True, "measured only": False, "mixed": True, "nonbinding only": True,
                   "no readings": True, "measured and nonbinding": False}
    # The latest reading decides whether a meter is binding.
    later_nonbinding = cap.meter_capacity([reading(17, 0, unit="calls", usage=None, calls=None, meter="d"),
                                           reading(16, 1, unit="calls", meter="d", binding=False)])
    assert cap.family_capacities([later_nonbinding])["google"].unknown_binding is True
    full = cap.remaining_allowances(cap.attempts_by_role([]))
    accepted = {f: [f"{f}{i}" for i in range(4)] for f in ("anthropic", "google", "openai")}
    # The six-artifact cap applies exactly when Google's binding capacity is unknown.
    assert cap.choose_cohort(accepted, cap.family_capacities([]), full, True)["m"] == 6
    assert cap.choose_cohort(accepted, cap.family_capacities([unknown]), full, True)["m"] == 6
    assert cap.choose_cohort(accepted, cap.family_capacities([nonbinding]), full, True)["m"] == 6
    assert cap.choose_cohort(accepted, cap.family_capacities([measured, nonbinding]), full, True)["m"] == 3
    assert cap.choose_cohort(accepted, cap.family_capacities([]), full, True)["m"] == 6
    roomy = cap.meter_capacity([reading(60, 0, unit="calls", usage=None, calls=None, meter="e")])
    assert cap.choose_cohort(accepted, cap.family_capacities([roomy]), full, True)["m"] == 12
    # A measured binding limit still applies beside an unknown binding meter: 17 Google
    # calls cover 3m = 9 at m = 3 but not 3m = 18 at m = 6.
    assert cap.choose_cohort(accepted, cap.family_capacities([measured, unknown]), full, True)["m"] == 3
    # Unknown capacity elsewhere does not invoke the Google cap.
    openai_unknown = cap.meter_capacity([reading(50, 0, usage=None, calls=None, meter="f", family="openai")])
    assert cap.choose_cohort(accepted, cap.family_capacities([roomy, openai_unknown]), full, True)["m"] == 12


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
    row = {"family": "openai", "role": "design", "period_end_utc": "2027-01-08T23:00:00Z", "sessions": 2,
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
             end="2027-01-10T10:00:00.000000Z"):
    return {"call_id": call_id, "family": family, "role": role, "status": status, "class": klass,
            "started": started, "scheduled": True, "artifact_id": "a", "end_utc": end, "incident": "i"}


def _entries(*events):
    return [{"seq": i, "event": e, "call_id": c, "sha256": s, "utc": u}
            for i, (e, c, s, u) in enumerate(events)]


T = "2027-01-10T10:00:00.000000Z"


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


def test_missing_inventoried_capture_names_the_file(tmp_path):
    store = commands.CallStore(tmp_path)
    receipt = {"call_id": "lost", "status": "interrupted", "raw_inventory": {"capture.json": {}}}
    with pytest.raises(StudyError, match="capture.json") as exc:
        commands._captured_stop(store, receipt, None)
    assert str(exc.value.path) == str(store.call_dir("lost") / "capture.json")


def test_recognition_absent_includes_stale_invalid_answers():
    from scripts.eval.cross_review_study import reporting
    from tests.test_cross_review_study_analysis import build

    data = build({"a": "google", "b": "openai"}, status_of={("a", "google", 1): "leakage"},
                 recognized={("a", "google", 1): "yes", ("b", "openai", 2): None})
    _, notes = reporting.recall_rows(data)
    assert notes[0] == {"recognition_absent": 2, "recognition_flagged_artifacts": 0}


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


def test_vote_release_redacts_evidence_and_keeps_locked_decisions():
    # Amendment 1, Section 11: the public copy replaces each matcher span in the decoded
    # evidence with one ~; a residual match after a second scan publishes the empty string;
    # label, supported, combined state and null votes are preserved; originals stay private.
    from scripts.eval.cross_review_study.matcher import expand_matcher

    matcher = Matcher(expand_matcher(author_emails=[], author_logins=[], host_ids=[], sha_inventory=[]))
    rows = [
        {"slot_id": "s1", "combined": "key", "google": {"label": "key", "evidence": "N3 E1", "supported": True},
         "openai": None},
        {"slot_id": "s2", "combined": "split",
         "google": {"label": "new", "evidence": "as gemini noted at N3", "supported": True},
         "openai": {"label": "unclear", "evidence": "claude#12 says so", "supported": True}},
        {"slot_id": "s3", "combined": "unsupported",
         "google": {"label": "key", "evidence": "N3 per codex and claude", "supported": False},
         "openai": {"label": "key", "evidence": "N3 E1 claudeabc1234", "supported": True}},
    ]
    public, private_rows = commands.release_votes(rows, matcher)
    assert public[0] == rows[0]
    assert public[1]["google"] == {"label": "new", "evidence": "as ~ noted at N3", "supported": True}
    # "claude" is consumed first, so "#12" was not bounded in the first scan; after the ~ it
    # is, so the second scan still matches and the evidence is published empty.
    assert public[1]["openai"] == {"label": "unclear", "evidence": "", "supported": True}
    assert public[1]["combined"] == "split"
    assert public[2]["google"] == {"label": "key", "evidence": "N3 per ~ and ~", "supported": False}
    assert public[2]["openai"]["evidence"] == "" and public[2]["openai"]["supported"] is True
    assert public[0]["openai"] is None and rows[1]["google"]["evidence"] == "as gemini noted at N3"
    by_key = {(r["slot_id"], r["judge"]): r for r in private_rows}
    assert by_key[("s2", "google")]["original"] == "as gemini noted at N3"
    assert by_key[("s2", "google")]["spans"] == [{"start": 3, "end": 9, "pattern": "literal:gemini"}]
    assert by_key[("s2", "openai")]["second_scan_match"] is True
    assert ("s1", "openai") not in by_key  # a null vote has nothing to redact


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
    with pytest.raises(StudyError, match="invalid routing row"):
        reporting.routing_from_export(tmp_path, frozen)
    (tmp_path / "requests.jsonl").write_bytes(b"changed\n")
    with pytest.raises(StudyError, match="does not match"):
        reporting.routing_from_export(tmp_path, frozen)
    rows = reporting.routing_missing(frozen, "not supplied")
    assert len(rows) == 3 and rows[0]["frozen_inputs"] == ["requests.jsonl"]


@pytest.mark.parametrize("prop", ["decision_text", "rationale"])
def test_routing_same_source_digest_can_contradict_but_not_verify(prop):
    from scripts.eval.cross_review_study import reporting
    from scripts.eval.cross_review_study.core import sha256_text

    value = {prop: "observed"}
    digest = {prop + "_sha256": sha256_text("observed")}
    wrong = {prop + "_sha256": sha256_text("different")}
    state = reporting._route_state
    assert state([("decision", {**value, **wrong})], prop, "host") == "contradicted"
    assert state([("decision", value), ("decision", wrong)], prop, "host") == "contradicted"
    assert state([("decision", {**value, **digest})], prop, "host") == "present_unverified"
    assert state([("decision", value), ("durable", digest)], prop, "host") == "verified"


@pytest.mark.parametrize("prop", ["decision_text", "rationale"])
def test_routing_only_compares_reconstructable_digests(prop):
    import hmac

    from scripts.eval.cross_review_study import reporting
    from scripts.eval.cross_review_study.core import sha256_text

    text = "retained π\n"
    key = "ab" * 32
    mac = hmac.digest(bytes.fromhex(key), text.encode(), "sha256").hex()
    name = prop + "_sha256"
    keyed = {name: "hmac-sha256:" + mac}
    plain = {name: sha256_text(text)}

    def state(*rows):
        return reporting._route_state(list(rows), prop, "host")

    decision = ("decision", {prop: text})
    for fields in (keyed, {**keyed, "hash_scheme": "hmac-sha256"}, {**keyed, "hash_key": "bad"},
                   {name: mac, "hash_scheme": "hmac-sha256"}, {**plain, "hash_scheme": "unknown"},
                   {name: "unknown:" + mac}, {**keyed, "hash_scheme": "sha256"}):
        assert state(("durable", fields)) == "present_unverified"
        assert state(decision, ("durable", fields)) == "present_unverified"
        assert state(("decision", {prop: text, **fields})) == "present_unverified"
        assert state(decision, ("durable", fields), ("receipt", plain)) == "verified"
    retained = {**keyed, "hash_scheme": "hmac-sha256", "hash_key": key}
    assert state(decision, ("durable", retained)) == "verified"
    assert state(("decision", {prop: text, **retained})) == "present_unverified"
    assert state(("decision", {prop: text.strip()}), ("durable", retained)) == "contradicted"
    assert state(decision, ("durable", retained), ("receipt", plain)) == "verified"


def test_routing_join_uses_independent_sources_and_limits_disclosure(tmp_path):
    from scripts.eval.cross_review_study import reporting
    from scripts.eval.cross_review_study.core import inventory_entry, sha256_text

    host = reporting.ROUTING_HOSTS[0]
    inventory = {}
    for source, fields in [
        ("request", {"operation": "consult", "host_ids": [host], "declared_model": "x"}),
        ("receipt", {"served_host": host, "reported_model": "y", "terminal_state": "failed"}),
        ("decision", {"rationale": "retained bytes"}),
        ("durable", {"rationale_sha256": sha256_text("retained bytes")}),
    ]:
        name = reporting.ROUTING_FILES[reporting.ROUTING_SOURCES.index(source)]
        rows = [{"source": source, "fields": fields, "time": "2026-11-20T00:00:00Z",
                 "consultation_id": str(i)} for i in range(6)]
        (tmp_path / name).write_text("".join(json.dumps(row) + "\n" for row in rows + rows))
        inventory[name] = inventory_entry(tmp_path / name, name)
    result = reporting.routing_from_export(tmp_path, {"files": inventory})
    assert "retained bytes" not in J(result)
    chosen = [r for r in result if r["requested_host"] == host]
    assert len(chosen) == 5
    assert chosen[0]["properties"] == {
        "served_host": "verified", "model": "contradicted", "family": "missing",
        "requester_attribution": "missing", "terminal_state": "present_unverified",
        "decision_text": "missing", "rationale": "verified"}
    assert chosen[0]["numerators"]["served_host"]["verified"] == 5


def test_preparation_window_cannot_be_reopened_by_approval(tmp_path):
    from tests.helpers.cross_review_study import FakeClock, utc

    with pytest.raises(StudyError, match="expired"):
        commands.preflight(config={}, private=tmp_path, clock=FakeClock(utc("2027-01-09T17:31Z")))
    assert not (tmp_path / "preflight").exists()


def test_closed_cohort_cannot_enroll_again(tmp_path):
    from tests.helpers.cross_review_study import FakeClock, utc

    path = tmp_path / "inputs" / "closure.json"
    path.parent.mkdir()
    path.write_text("{}")
    with pytest.raises(StudyError, match="already closed"):
        commands.enroll(private=tmp_path, config={}, out=tmp_path, clock=FakeClock(utc("2027-01-09T18:00Z")))
    assert path.read_text() == "{}"
