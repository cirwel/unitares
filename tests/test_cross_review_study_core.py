"""Core rules of the cross-vendor review study runner (registered protocol Section 12)."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest

from scripts.eval.cross_review_study import core, templates
from scripts.eval.cross_review_study.core import J, H, ID, ReplyError, StudyError

REPO = Path(__file__).resolve().parents[1]
PROTOCOL = REPO / core.PROTOCOL_RELPATH


def protocol_text() -> str:
    return PROTOCOL.read_text(encoding="utf-8")


def test_writers_finish_short_writes_and_reject_zero_progress(tmp_path, monkeypatch):
    write = core.os.write
    data = {"message": "partial writes"}
    with monkeypatch.context() as patch:
        patch.setattr(core.os, "write", lambda fd, buf: write(fd, buf[:3]))
        core.atomic_write_bytes(tmp_path / "blob", b"original")
        core.exclusive_write_json(tmp_path / "start", data)
        core.append_jsonl(tmp_path / "events", data)
    assert (tmp_path / "blob").read_bytes() == b"original"
    assert core.load_json_file(tmp_path / "start") == data
    assert core.load_jsonl_file(tmp_path / "events") == [data]
    with monkeypatch.context() as patch:
        patch.setattr(core.os, "write", lambda fd, buf: 0)
        with pytest.raises(OSError):
            core.atomic_write_bytes(tmp_path / "blob", b"replacement")
    assert (tmp_path / "blob").read_bytes() == b"original"


def test_protocol_file_is_the_registered_text_as_amended():
    # Section 1: the registration stays at its commit and file digest; the checkout holds the
    # text in force, which the last recorded amendment commit left.
    assert hashlib.sha256(PROTOCOL.read_bytes()).hexdigest() == core.PROTOCOL_IN_FORCE_SHA256
    assert core.REGISTRATION_COMMIT == "663a1c5a553ccd9f0da1f667b934d052b918e816"
    history = PROTOCOL.parent / "cross-review-history"
    assert hashlib.sha256((history / "registration.txt").read_bytes()).hexdigest() == core.REGISTRATION_PROTOCOL_SHA256
    assert hashlib.sha256((history / "amendment-1.txt").read_bytes()).hexdigest() == core.AMENDMENTS[0]["protocol_sha256"]
    assert hashlib.sha256((history / "amendment-2.txt").read_bytes()).hexdigest() == core.AMENDMENTS[1]["protocol_sha256"]
    assert core.PROTOCOL_IN_FORCE_SHA256 == core.AMENDMENTS[-1]["protocol_sha256"]
    index = (REPO / "docs/proposals/registered/README.md").read_text(encoding="utf-8")
    assert core.REGISTRATION_COMMIT[:8] in index and core.REGISTRATION_PROTOCOL_SHA256 in index
    for amendment in core.AMENDMENTS:
        assert amendment["commit"][:8] in index and amendment["protocol_sha256"] in index


def test_amendment_records_are_verbatim_from_the_amendment_log():
    log = protocol_text().split("## 13. Amendment log\n", 1)[1]
    entries = re.findall(r"^Amendment (\d+), ", log, re.M)
    assert [int(n) for n in entries] == [a["amendment"] for a in core.AMENDMENTS]
    sections = re.split(r"(?m)(?=^Amendment \d+, )", log)[1:]
    for amendment, section in zip(core.AMENDMENTS, sections, strict=True):
        assert section.startswith(f"Amendment {amendment['amendment']}, {amendment['utc'][:10]}, "
                                  f"author {amendment['author']}.")
        for field in ("reason", "approval", "changed"):
            assert amendment[field] in section


def test_templates_are_byte_equal_to_the_registered_fences():
    fences = re.findall(r"```text\n(.*?)\n```", protocol_text(), re.S)
    assert len(fences) == 4
    expected = [f + "\n" for f in fences]
    assert expected == [templates.KEY_DRAFTER_TEMPLATE, templates.KEY_CHECKER_TEMPLATE,
                        templates.REVIEWER_TEMPLATE, templates.JUDGE_TEMPLATE]
    # The headings that introduce each fence, in order.
    text = protocol_text()
    positions = [text.index(h) for h in ("**Verbatim key-drafter prompt**", "**Verbatim key-checker prompt**",
                                         "## 6. Verbatim reviewer prompt", "**Verbatim judge prompt**")]
    assert positions == sorted(positions)


def test_registered_constants_match_protocol_text():
    text = protocol_text()
    assert f"Use seed `{core.SEED}`" in text
    assert core.SNAPSHOT in text
    for family, pin in core.PINS.items():
        assert f"`{pin}`" in text
    assert "| Scored reviews | 24 | 24 | 24 | 72 |" in text
    assert "| Scored judges | 0 | 12 | 12 | 24 |" in text
    assert "| Candidate key drafts or checks | 0 | 30 | 30 | 60 |" in text
    assert "| Confinement and capture canaries | 2 | 2 | 2 | 6 |" in text
    assert "| **Hard runner-attempt ceiling** | **26** | **68** | **68** | **162** |" in text
    assert sum(core.HARD_CEILING.values()) == core.TOTAL_CEILING == 162
    for role in core.CEILINGS:
        assert sum(core.CEILINGS[role].values()) == {"review": 72, "judge": 24, "key": 60, "canary": 6}[role]
    for f in core.FAMILIES:
        assert sum(core.CEILINGS[r][f] for r in core.CEILINGS) == core.HARD_CEILING[f]
    for boundary in (core.KEY_STOP, core.FREEZE_TARGET, core.SCORING_START_LATEST, core.SCORED_DEADLINE):
        assert f"**{boundary:%Y-%m-%dT%H:%MZ}**" in text
    assert "**2026-10-01T00:00Z**" in text


def test_registered_regex_literals_are_byte_equal_to_the_protocol():
    # Sections 4, 4.5, 4.6, 5 and 12 give these patterns as literals; each runner pattern
    # must appear byte for byte, in backticks, in the text in force.
    from scripts.eval.cross_review_study import matcher, screening, sources

    text = protocol_text()
    literals = {
        "4.3 basename": screening.EXCLUDED_BASENAME.pattern,
        "4.4 fixing subject": sources.FIX_SUBJECT.pattern,
        "4.5 Defect-in hex runs": sources._HEX_RUN.pattern,
        "4.6 Co-authored-by model identifier": sources.COAUTHOR_MODEL_ID.pattern,
        "4 detector model": sources._DETECTOR_MODEL.pattern,
        "5 test tokens": sources.TEST_TOKEN.pattern.decode("ascii"),
        "12 bounded before": matcher.BOUND_BEFORE,
        "12 bounded after": matcher.BOUND_AFTER,
        "12 URL": matcher.URL_PATTERN,
        "12 local authority": matcher.LOCAL_AUTHORITY,
        "12 git@github": matcher.GIT_SSH_PATTERNS[0],
        "12 git/ssh": matcher.GIT_SSH_PATTERNS[1],
        "12 email": matcher.EMAIL,
    }
    for name, literal in literals.items():
        assert f"`{literal}`" in text, name
    # "with ASCII case folding" for the Co-authored-by identifier.
    assert sources.COAUTHOR_MODEL_ID.flags & re.ASCII and sources.COAUTHOR_MODEL_ID.flags & re.IGNORECASE
    assert "`(?<![a-z0-9])(claude|gpt|gemini)-[a-z0-9][a-z0-9.-]*` with ASCII case folding" in text
    assert "enumerate maximal runs of `[0-9A-Fa-f]+`" in text


def test_ascii_whitespace_includes_vt_and_ff():
    assert core.ascii_blank(" \t\r\n") and not core.ascii_blank("x")
    assert core.ascii_strip("a\x0bb") == "a\x0bb"  # inner VT changes nothing
    for value in ("\x0bgpt-6.2-sol", "gpt-6.2-sol\x0c"):
        assert core.ascii_strip(value) == "gpt-6.2-sol"
    for value in ("\x0b", " \x0c\n"):
        assert core.ascii_blank(value)
    assert core.ascii_blank("") and not core.ascii_blank("x\x0b")


def test_scored_demand_is_2m_3m_3m():
    for m in (3, 6, 9, 12):
        demand = core.scored_demand(m)
        assert sum(demand["anthropic"].values()) == 2 * m
        assert sum(demand["openai"].values()) == 3 * m
        assert sum(demand["google"].values()) == 3 * m


def test_J_is_canonical():
    assert J({"b": 1, "a": "é"}) == '{"a":"é","b":1}'
    assert not J([1]).endswith("\n")
    with pytest.raises(StudyError):
        J({"x": float("nan")})
    with pytest.raises(StudyError):
        J({"x": "\ud800"})


def test_H_and_ID_derivations():
    expected = hashlib.sha256(json.dumps([core.SEED, "artifact", 101, 201], separators=(",", ":"),
                                         ensure_ascii=False).encode()).hexdigest()
    assert H("artifact", 101, 201) == expected
    assert ID("artifact", 101, 201) == expected[:16]
    assert core.artifact_id(101, 201) == expected[:16]
    aid = core.artifact_id(101, 201)
    rid = core.review_id(aid, "openai", 2)
    assert rid == ID("review", aid, "openai", 2)
    assert core.slot_id(rid, 1) == ID("slot", rid, 1)
    assert core.judge_id(aid, "google") == ID("judge", aid, "google")
    assert core.key_call_id(aid, "check") == ID("key", aid, "check")
    assert core.canary_id("google", "capture") == ID("canary", "google", "capture")
    with pytest.raises(StudyError):
        core.judge_id(aid, "anthropic")
    with pytest.raises(StudyError):
        core.review_id(aid, "openai", 3)


def test_id_collision_rejected():
    core.check_id_collisions([("a", ("x",)), ("a", ("x",))])
    with pytest.raises(StudyError):
        core.check_id_collisions([("a", ("x",)), ("a", ("y",))])


def test_h_sort_key_breaks_ties_by_serialized_arguments():
    key = core.h_sort_key("candidate", 1, 2)
    assert key[0] == H("candidate", 1, 2)
    assert key[1] == J(["candidate", 1, 2]).encode()


@pytest.mark.parametrize("raw, ok", [
    (b'{"a":1}', True),
    (b' \n\t{"a":1}\r\n ', True),
    (b'```json\n{"a":1}\n```', False),
    (b'Here: {"a":1}', False),
    (b'{"a":1} thanks', False),
    (b'{"a":1,"a":2}', False),
    (b'{"a":{"b":1,"b":2}}', False),
    (b'{"a":NaN}', False),
    (b'{"a":Infinity}', False),
    (b'{"a":1e400}', False),
    (b'{"a":"\\ud800"}', False),
    (b'\xff{"a":1}', False),
    (b'\xef\xbb\xbf{"a":1}', False),
    (b'[1]', False),
    (b'\x0b{"a":1}', False),
])
def test_strict_reply_parser(raw, ok):
    if ok:
        assert core.parse_json_object_bytes(raw) == {"a": 1}
    else:
        with pytest.raises(ReplyError):
            core.parse_json_object_bytes(raw)


def test_fill_template_is_single_pass_without_recursion():
    message = core.reviewer_message("x {{MATERIAL}} y")
    assert message.count("{{MATERIAL}}") == 1
    assert message.endswith("BEGIN MATERIAL\nx {{MATERIAL}} y\nEND MATERIAL\n")
    with pytest.raises(StudyError):
        core.reviewer_message("ends with LF\n")
    judge = core.judge_message("M {{CARD}}", "C", "[]")
    assert "M {{CARD}}\nEND CODE" in judge and "\nC\nEND HISTORICAL EVIDENCE" in judge


def test_message_bytes_with_reserve_matches_actual_fill():
    dossier = "MATERIAL\nFILE F.py"
    reserved = core.message_bytes_with_reserve(templates.KEY_CHECKER_TEMPLATE, {"DOSSIER": dossier},
                                               {"PROPOSAL": 3000, "CARD": 3000})
    actual = len(core.checker_message(dossier, "p" * 3000, "c" * 3000).encode())
    assert reserved == actual


def test_generated_files_are_J_plus_LF(tmp_path):
    path = tmp_path / "x.json"
    core.write_json_file(path, {"b": [1], "a": None})
    assert path.read_bytes() == b'{"a":null,"b":[1]}\n'
    assert core.load_json_file(path) == {"a": None, "b": [1]}
    path.write_bytes(b'{"b":[1],"a":null}\n')
    with pytest.raises(StudyError):
        core.load_json_file(path)


def test_exclusive_receipt_cannot_be_overwritten(tmp_path):
    core.exclusive_write_json(tmp_path / "start.json", {"a": 1})
    with pytest.raises(FileExistsError):
        core.exclusive_write_json(tmp_path / "start.json", {"a": 2})


def test_private_directory_must_be_new_and_0700(tmp_path):
    target = tmp_path / "p"
    created = core.ensure_private_dir(target, create=True)
    assert (created.stat().st_mode & 0o777) == 0o700
    (target / "x").write_text("x")
    with pytest.raises(StudyError):
        core.ensure_private_dir(target, create=True)
    target.chmod(0o755)
    with pytest.raises(StudyError):
        core.ensure_private_dir(target, create=False)
    target.chmod(0o700)


def test_receipt_codes_cover_the_failure_table_and_limitations_are_registered_text():
    from scripts.eval.cross_review_study import commands, lanes
    from scripts.eval.cross_review_study.core import PROTOCOL_RELPATH, RECEIPT_CODES

    assert set(RECEIPT_CODES) == set(lanes.CLASS_OF)
    text = (REPO / PROTOCOL_RELPATH).read_text(encoding="utf-8")
    for item in commands.REGISTERED_LIMITATIONS:
        assert item.split(": ", 1)[1] in text


@pytest.mark.parametrize("bad", ["2026-02-30T10:00:00Z", "2026-13-45T99:99:99Z", "2026-01-01T00:00:00+01:75"])
def test_invalid_calendar_date_is_a_study_error(bad):
    with pytest.raises(StudyError, match="approval.utc"):
        core.parse_utc(bad, where="approval.utc")
