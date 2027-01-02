"""``screen`` on synthetic Git history (Sections 4 and 5, Section 12 screening contract)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from scripts.eval import run_cross_review_study as cli
from scripts.eval.cross_review_study import gitsrc, screening
from scripts.eval.cross_review_study.core import PINS, artifact_id, h_sort_key, load_json_file, load_jsonl_file
from tests.helpers.cross_review_study import SyntheticRepo, empty_archive, three_author_repo

CONFIG = {"pins": dict(PINS), "host_ids": []}
BASE = "".join(f"line_{i} = {i}\n" for i in range(1, 41))


def screen(tmp_path, repo, archive=None, config=CONFIG):
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    archive = archive or empty_archive(tmp_path / "archive")
    manifest = screening.screen(repo=str(repo.path), archive_dir=str(archive), config=config,
                                private=private, snapshot=repo.head())
    rows = load_jsonl_file(private / "inputs" / "frame-v0.jsonl")
    return private, manifest, rows


def row_for(rows, intro, fix):
    return next(r for r in rows if r["intro_pr"] == intro and r["fix_pr"] == fix)


def lines_with(base: str, after: int, added: list[str]) -> str:
    lines = base.splitlines(keepends=True)
    return "".join(lines[:after] + [a + "\n" for a in added] + lines[after:])


def make_repo(tmp_path) -> SyntheticRepo:
    repo = SyntheticRepo(tmp_path / "repo")
    repo.commit({"src/core.py": BASE, "src/aux.py": BASE}, "chore: base (#1)", when="2026-09-01T00:00:00+00:00")
    return repo


def test_explicit_link_and_dominant_blame_and_file_tie(tmp_path):
    repo = make_repo(tmp_path)
    repo.commit({"src/core.py": lines_with(BASE, 5, ["linked_a = 1"])},
                "feat: linked change [model:gpt-6.2-sol] (#10)\n\nbody\n", when="2026-10-02T00:00:00+00:00")
    after_linked = (repo.path / "src/core.py").read_text()
    repo.commit({"src/core.py": lines_with(after_linked, 20, ["blamed_a = 1", "blamed_b = 2"])},
                "feat: dominant change [model:gpt-6.2-sol] (#11)\n\nbody\n", when="2026-10-03T00:00:00+00:00")
    repo.commit({"src/core.py": BASE},
                "fix: undo both (#12)\n\nRestores the plain values.\n\nDefect-in: #10\n",
                when="2026-10-04T00:00:00+00:00")
    # A tie between two files for one pair: the ascending path wins.
    repo.commit({"src/aux.py": lines_with(BASE, 3, ["aux_one = 1"]),
                 "src/zeta.py": "zeta_one = 1\n"},
                "feat: two files [model:gemini-4-neon-high] (#13)\n\nbody\n", when="2026-10-05T00:00:00+00:00")
    repo.commit({"src/aux.py": BASE, "src/zeta.py": "\n"},
                "fix: undo two files (#14)\n\nRestores both files.\n", when="2026-10-06T00:00:00+00:00")
    private, manifest, rows = screen(tmp_path, repo)
    linked, dominant = row_for(rows, 10, 12), row_for(rows, 11, 12)
    assert (linked["tier"], linked["mapped"], linked["denominator"]) == (1, 1, 3)
    assert (dominant["tier"], dominant["mapped"], dominant["denominator"]) == (2, 2, 3)
    selection = load_json_file(private / "inputs" / "selection-v0.json")["lists"]
    assert selection["openai"] == [artifact_id(10, 12), artifact_id(11, 12)]
    tie = row_for(rows, 13, 14)
    assert tie["file"] == "src/aux.py" and tie["tier"] == 2 and tie["author"] == "google"


def test_binary_origin_is_unmapped_but_stays_in_denominator(tmp_path):
    repo = make_repo(tmp_path)
    repo.commit({"src/core.py": "old\x00blob"}, "chore: binary (#9)", when="2026-10-01T00:00:00+00:00")
    repo.commit({"src/core.py": "bad = 1\n"}, "feat: replace binary (#10)", when="2026-10-02T00:00:00+00:00")
    repo.commit({"src/aux.py": lines_with(BASE, 3, ["a = 1", "b = 2"])},
                "feat: text [model:gpt-6.2-sol] (#11)", when="2026-10-03T00:00:00+00:00")
    repo.commit({"src/core.py": "ok = 1\n", "src/aux.py": BASE},
                "fix: undo both (#12)\n\nRestores both files.\n", when="2026-10-04T00:00:00+00:00")
    _, _, rows = screen(tmp_path, repo)
    row = row_for(rows, 11, 12)
    assert (row["mapped"], row["denominator"]) == (2, 3)


def test_multiple_hunks_render_exactly(tmp_path):
    repo = make_repo(tmp_path)
    long = "".join(f"line_{i} = {i}\n" for i in range(1, 101))
    repo.commit({"src/long.py": long}, "chore: long (#19)", when="2026-09-02T00:00:00+00:00")
    changed = long.replace("line_3 = 3\n", "line_3 = 33\n").replace("line_88 = 88\n", "line_88 = 88\nextra = 1\n")
    repo.commit({"src/long.py": changed}, "feat: two edits [model:claude-opus-5-5] (#20)\n\nbody\n",
                when="2026-10-02T00:00:00+00:00")
    repo.commit({"src/long.py": long}, "fix: revert edits (#21)\n\nThe edits broke totals.\n",
                when="2026-10-03T00:00:00+00:00")
    private, _, rows = screen(tmp_path, repo)
    aid = artifact_id(20, 21)
    material = (private / "candidates" / aid / "material.txt").read_text()
    lines = material.split("\n")
    assert lines[0] == "FILE F.py" and lines[1] == "@@"
    assert "O3 | -line_3 = 3" in lines and "N3 | +line_3 = 33" in lines
    assert "O1 N1 |  line_1 = 1" in lines and "N89 | +extra = 1" in lines
    assert lines.count("@@") == 2
    second = lines.index("@@", 2)
    assert lines[second - 1] == "O28 N28 |  line_28 = 28" and lines[second + 1] == "O64 N64 |  line_64 = 64"
    assert lines[-1] == "O100 N101 |  line_100 = 100" and not material.endswith("\n")
    dossier = (private / "candidates" / aid / "dossier.txt").read_text()
    assert dossier.split("\n")[0] == "MATERIAL" and "\nMAPPED\n[\"N3\",\"N89\"]\nREPAIR\nFILE F.py\n" in dossier
    assert "\nDESCRIPTION\nD1 | fix: revert edits (#21)\nD2 | The edits broke totals.\nTESTS" in dossier
    assert row_for(rows, 20, 21)["size_bucket"] == "1-40"


def test_insertion_only_repair_and_new_file_base_witness(tmp_path):
    repo = make_repo(tmp_path)
    repo.commit({"src/new.py": "def fresh():\n    return 1\n"}, "feat: new [model:gpt-6.2-sol] (#30)\n\nbody\n",
                when="2026-10-02T00:00:00+00:00")
    repo.commit({"src/core.py": BASE + "more = 1\n"}, "fix: add only (#31)\n\nAdds a line.\n",
                when="2026-10-03T00:00:00+00:00")
    repo.commit({"src/new.py": "def fresh():\n    return 2\n"}, "fix: correct fresh (#32)\n\nReturn two.\n\n"
                "Defect-in: #30\n", when="2026-10-04T00:00:00+00:00")
    private, _, rows = screen(tmp_path, repo)
    insertion = next(r for r in rows if r["fix_pr"] == 31)
    assert insertion["intro_pr"] is None and insertion["reason"] == "insertion_only_repair"
    dossier = (private / "candidates" / artifact_id(30, 32) / "dossier.txt").read_text()
    assert "\nMAPPED\n[\"N2\"]\nO0 | file absent in base\nREPAIR\n" in dossier
    material = (private / "candidates" / artifact_id(30, 32) / "material.txt").read_text()
    assert "O0" not in material


def archive_with(tmp_path, rows, patches) -> Path:
    root = tmp_path / "archive"
    (root / "patches").mkdir(parents=True)
    inventory = {}
    for name, data in patches.items():
        (root / "patches" / name).write_bytes(data)
        import hashlib
        inventory[name] = {"path": f"patches/{name}", "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    (root / "rows.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    (root / "inventory.json").write_text(json.dumps(inventory))
    return root


def archive_row(pr, landing, **kw):
    row = {"repo": "cirwel/unitares", "pr": pr, "landing": landing, "title": None, "body": None,
           "head_branch": None, "head_oid": None, "base_oid": None, "commit_trailers": [],
           "author_logins": [], "author_emails": [], "patch_locator": None}
    row.update(kw)
    return row


def test_blame_and_quoted_patch_headers_preserve_utf8_paths(tmp_path):
    repo = make_repo(tmp_path)
    path = "src/café.py"
    intro = repo.commit({path: "return_value = 1\n"}, "introduce UTF-8 path")
    [line] = gitsrc.blame(str(repo.path), intro, path)
    assert line.origin_path == path
    patch = repo.git("diff", f"{intro}^", intro).encode()
    assert screening._patch_sections(patch, path)[path][0].lines[0].content == b"return_value = 1"


def test_archive_check_states(tmp_path):
    repo = make_repo(tmp_path)
    base = repo.head()
    intro = repo.commit({"src/core.py": lines_with(BASE, 5, ["added = 1"])},
                        "feat: add [model:gpt-6.2-sol] (#40)\n\nbody\n", when="2026-10-02T00:00:00+00:00")
    fix = repo.commit({"src/core.py": BASE}, "fix: remove (#41)\n\nRemoves it.\n\nDefect-in: #40\n",
                      when="2026-10-03T00:00:00+00:00")
    landed = repo.git("diff", base, intro).encode()
    # A side-branch head whose blob differs from the landing while the edit lines agree.
    repo.git("checkout", "-q", "-b", "side", base)
    side = repo.commit({"src/core.py": lines_with(BASE, 5, ["added = 1"]) + "# side\n"}, "side",
                       when="2026-10-02T01:00:00+00:00")
    repo.git("checkout", "-q", "main")
    typechange = (b"diff --git a/link b/link\ndeleted file mode 120000\n--- a/link\n+++ /dev/null\n"
                  b"@@ -1 +0,0 @@\n-target\ndiff --git a/link b/link\nnew file mode 100644\n"
                  b"--- /dev/null\n+++ b/link\n@@ -0,0 +1 @@\n+text\n")
    quoted = (b'diff --git "a/caf\\303\\251" "b/caf\\303\\251"\nold mode 100644\nnew mode 100755\n'
              b'diff --git a/old "b/new\\tname"\nnew file mode 100644\n'
              b'diff --git "a/\\377" "b/\\377"\nBinary files differ\n')
    cases = {
        "unrelated_quoted": (archive_row(40, intro, patch_locator="40.diff"), landed + quoted,
                             "changed_lines_only"),
        "unrelated_typechange": (archive_row(40, intro, patch_locator="40.diff"), landed + typechange,
                                 "changed_lines_only"),
        "selected_twice": (archive_row(40, intro, patch_locator="40.diff"), landed + landed, "patch_conflict"),
        "agree_no_objects": (archive_row(40, intro, patch_locator="40.diff"), landed, "changed_lines_only"),
        "agree_with_objects": (archive_row(40, intro, patch_locator="40.diff", base_oid=base, head_oid=intro),
                               landed, "changed_lines_and_blobs"),
        "mismatched_edit": (archive_row(40, intro, patch_locator="40.diff"),
                            landed.replace(b"+added = 1", b"+added = 2"), "patch_conflict"),
        "blob_disagreement": (archive_row(40, intro, patch_locator="40.diff", base_oid=base, head_oid=side),
                              landed, "patch_conflict"),
        "absent": (archive_row(40, intro), None, "absent"),
    }
    for name, (row, patch, state) in cases.items():
        case_dir = tmp_path / name
        case_dir.mkdir()
        arch = archive_with(case_dir, [row], {"40.diff": patch} if patch is not None else {})
        private = case_dir / "private"
        private.mkdir(mode=0o700)
        screening.screen(repo=str(repo.path), archive_dir=str(arch), config=CONFIG, private=private, snapshot=fix)
        result = row_for(load_jsonl_file(private / "inputs" / "frame-v0.jsonl"), 40, 41)
        assert result["patch_checks"]["intro"]["state"] == state, name
        assert result["patch_checks"]["fix"]["state"] == "absent"
        assert (result["stage"] == "archive_check") == (state == "patch_conflict"), name


def test_archive_rejects_mismatched_landing_identity(tmp_path):
    repo = make_repo(tmp_path)
    repo.commit({"src/core.py": lines_with(BASE, 5, ["x_1 = 1"])}, "feat: a (#50)", when="2026-10-02T00:00:00+00:00")
    arch = archive_with(tmp_path, [archive_row(50, "0" * 40)], {})
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    with pytest.raises(Exception, match="does not match the frame landing"):
        screening.screen(repo=str(repo.path), archive_dir=str(arch), config=CONFIG, private=private,
                         snapshot=repo.head())


IDENTITY_CASES = {
    60: ('url = "http://localhost:8767/x"', True),
    62: ('url = "https://localhost.example/x"', False),
    64: ("@dataclass", True),
    66: ("# thanks @octo-dev", False),
    68: ("# thanks @someone", True),
}


def test_identity_screen_through_screen(tmp_path):
    repo = make_repo(tmp_path)
    day = 2
    for pr, (line, _) in IDENTITY_CASES.items():
        target = f"src/m{pr}.py"
        repo.commit({target: BASE.replace("line_5 = 5\n", f"line_5 = 5\n{line}\n")},
                    f"feat: m{pr} [model:claude-opus-5-5] (#{pr})\n\nbody\n", when=f"2026-10-{day:02d}T00:00:00+00:00")
        repo.commit({target: BASE}, f"fix: undo m{pr} (#{pr + 1})\n\nUndo.\n\nDefect-in: #{pr}\n",
                    when=f"2026-10-{day:02d}T01:00:00+00:00")
        day += 1
    known = repo.git("log", "--format=%H", "-1").strip()[:7]
    repo.commit({"src/sha.py": BASE.replace("line_5 = 5\n", f"line_5 = 5\n# see {known}\n")},
                "feat: sha [model:claude-opus-5-5] (#80)\n\nbody\n", when="2026-10-20T00:00:00+00:00")
    repo.commit({"src/sha.py": BASE}, "fix: undo sha (#81)\n\nUndo.\n\nDefect-in: #80\n",
                when="2026-10-21T00:00:00+00:00")
    landing = repo.git("log", "--format=%H", "--grep=(#66)", "-1").strip()
    arch = archive_with(tmp_path, [archive_row(66, landing, author_logins=["octo-dev"])], {})
    _, _, rows = screen(tmp_path, repo, archive=arch)
    for pr, (_, passes) in IDENTITY_CASES.items():
        r = row_for(rows, pr, pr + 1)
        assert (r["stage"] == "screened") == passes, (pr, r["stage"], r["reason"])
        if not passes:
            assert r["reason"] == "identity_match"
    assert row_for(rows, 80, 81)["reason"] == "identity_match"


def test_reviewer_cap_rejects_mandatory_packet_as_unit(tmp_path):
    repo = make_repo(tmp_path)
    big = "".join(f"value_number_{i:04d} = {i}\n" for i in range(600))
    repo.commit({"src/big.py": big}, "chore: big base (#90)", when="2026-09-02T00:00:00+00:00")
    repo.commit({"src/big.py": big + "tail = 1\n"}, "feat: tail [model:gpt-6.2-sol] (#91)\n\nbody\n",
                when="2026-10-02T00:00:00+00:00")
    repo.commit({"src/big.py": big}, "fix: drop tail (#92)\n\nUndo.\n\nDefect-in: #91\n",
                when="2026-10-03T00:00:00+00:00")
    huge = "".join(f"z{i:04d} = {i}\n" for i in range(1200))
    repo.commit({"src/huge.py": huge}, "feat: huge [model:gpt-6.2-sol] (#93)\n\nbody\n",
                when="2026-10-04T00:00:00+00:00")
    repo.commit({"src/huge.py": huge.replace("z0001 = 1\n", "")}, "fix: trim huge (#94)\n\nUndo.\n\nDefect-in: #93\n",
                when="2026-10-05T00:00:00+00:00")
    _, _, rows = screen(tmp_path, repo)
    assert row_for(rows, 91, 92)["stage"] == "screened"
    assert row_for(rows, 93, 94)["reason"] == "reviewer_message_over_cap"


def test_detector_through_screen_and_landed_description(tmp_path):
    repo, info = three_author_repo(tmp_path / "three")
    private, manifest, rows = screen(tmp_path, repo)
    assert manifest["counts"]["candidates"] == 3
    for family in ("anthropic", "google", "openai"):
        r = row_for(rows, info[family]["intro_pr"], info[family]["fix_pr"])
        assert (r["author"], r["tier"], r["detector_family"]) == (family, 1, "openai")
        assert r["rank"] == 1 and r["packet_sha256"]
        cand = load_json_file(private / "candidates" / r["artifact_id"] / "candidate.json")
        assert cand["description_source"] == "landed_description"
    matcher = load_json_file(private / "inputs" / "matcher-v0.json")
    assert len(matcher["sha_prefix_inventory"]) == 7  # six landings and the pre-window base parent


def test_selection_lists_alternate_small_then_large():
    cands = []
    for i in range(5):
        cands.append({"artifact_id": f"s{i}", "author": "google", "tier": 1, "size_bucket": "1-40",
                      "intro_pr": i, "fix_pr": 100 + i})
    cands.append({"artifact_id": "L0", "author": "google", "tier": 1, "size_bucket": "41+", "intro_pr": 50,
                  "fix_pr": 150})
    cands.append({"artifact_id": "T2", "author": "google", "tier": 2, "size_bucket": "41+", "intro_pr": 60,
                  "fix_pr": 160})
    lists = screening.selection_lists(cands)["google"]
    small = sorted([c for c in cands if c["size_bucket"] == "1-40"],
                   key=lambda c: h_sort_key("candidate", c["intro_pr"], c["fix_pr"]))
    assert lists[0] == small[0]["artifact_id"] and lists[1] == "L0"
    assert lists[2:6] == [c["artifact_id"] for c in small[1:]] and lists[-1] == "T2"


def test_cli_screen_entry_point(tmp_path, monkeypatch, capsys):
    repo, info = three_author_repo(tmp_path / "three")
    archive = empty_archive(tmp_path / "archive")
    config = tmp_path / "config.json"
    config.write_text(json.dumps(CONFIG))
    args = ["screen", "--repo", str(repo.path), "--pr-archive", str(archive), "--config", str(config)]
    assert cli.main([*args, "--private", str(tmp_path / "p1")]) == 1  # registered snapshot absent here
    assert "is not a local commit" in capsys.readouterr().err
    monkeypatch.setattr(screening, "SNAPSHOT", info["tip"])
    assert cli.main([*args, "--private", str(tmp_path / "p2")]) == 0
    assert json.loads(capsys.readouterr().out)["candidates"] == 3
    script = Path(__file__).resolve().parents[1] / "scripts" / "eval" / "run_cross_review_study.py"
    proc = subprocess.run(["python3", str(script), "--help"], capture_output=True, text=True, check=False)
    assert proc.returncode == 0 and "screen" in proc.stdout and "report" in proc.stdout


def test_empty_base_has_an_o0_witness_and_blob(tmp_path):
    from scripts.eval.cross_review_study.commands import load_candidate

    repo = make_repo(tmp_path)
    repo.commit({"src/empty.py": ""}, "chore: empty (#29)", when="2026-09-30T12:00:00+00:00")
    repo.commit({"src/empty.py": "value = 1\n"}, "feat: fill [model:gpt-x] (#30)\n\nbody",
                when="2026-10-02T12:00:00+00:00")
    repo.commit({"src/empty.py": "value = 2\n", "vendor/tests/x.py": "value = 3\n",
                 "tests/foo.generated.py": "value = 4\n", "tests/bar.py": "value = 5\r\n"},
                "fix: value (#31)\n\nUse two.\n\nDefect-in: #30", when="2026-10-03T12:00:00+00:00")
    private, _, rows = screen(tmp_path, repo)
    candidate = load_candidate(private, artifact_id(30, 31))
    assert candidate.dossier.section_refs()["O"] == {"O0": "file empty in base"}
    assert candidate.joins["refs"]["O0"]["blob"] and not candidate.joins["refs"]["O0"]["absent"]
    assert not candidate.dossier.tests and "O0" not in candidate.material
