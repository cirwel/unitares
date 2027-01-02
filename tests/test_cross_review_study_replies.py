"""Section 12 reply validation for reviewer, draft, check and judge replies."""

from __future__ import annotations

import json

import pytest

from scripts.eval.cross_review_study import replies
from scripts.eval.cross_review_study.core import J


def enc(value) -> bytes:
    return json.dumps(value).encode()


def review(findings, recognized="no") -> bytes:
    return enc({"recognized": recognized, "findings": findings})


def test_reviewer_valid_and_empty():
    assert replies.validate_reviewer(review([])).valid
    ok = replies.validate_reviewer(review([{"at": "N17", "trigger": "t", "failure": "f"},
                                           {"at": "O1", "trigger": "t2", "failure": "f2"}]))
    assert ok.valid and ok.value["findings"][1]["at"] == "O1"


@pytest.mark.parametrize("payload, status", [
    (b"", "empty_final"),
    (b"x" * 1601, "oversize_output"),
    (b"  " + review([]) + b" " * 2000, "oversize_output"),
    (b"```\n{}\n```", "schema_invalid"),
    (enc({"recognized": "maybe", "findings": []}), "schema_invalid"),
    (enc({"recognized": "no", "findings": [], "extra": 1}), "schema_invalid"),
    (review([{"at": "N0", "trigger": "t", "failure": "f"}]), "schema_invalid"),
    (review([{"at": "P1", "trigger": "t", "failure": "f"}]), "schema_invalid"),
    (review([{"at": "N1234567890", "trigger": "t", "failure": "f"}]), "schema_invalid"),
    (review([{"at": "N1", "trigger": " ", "failure": "f"}]), "schema_invalid"),
    (review([{"at": "N1", "trigger": "a\nb", "failure": "f"}]), "schema_invalid"),
    (review([{"at": "N1", "trigger": "a\x7fb", "failure": "f"}]), "schema_invalid"),
    (review([{"at": "N1", "trigger": "t", "failure": "f", "x": 1}]), "schema_invalid"),
    (review([{"at": "N1", "trigger": "t", "failure": "f"}] * 3), "schema_invalid"),
    (b'{"recognized":"no","findings":[{"at":"N1","trigger":"t","trigger":"u","failure":"f"}]}',
     "schema_invalid"),
])
def test_reviewer_rejections(payload, status):
    assert replies.validate_reviewer(payload).status == status


def test_trigger_failure_cap_boundary_with_escaped_quotes():
    # 100 quote characters escape to 200 bytes of string content.
    trigger = '"' * 100
    ok = "f" * 200
    assert replies.string_content_bytes(trigger) == 200
    assert replies.validate_reviewer(review([{"at": "N1", "trigger": trigger, "failure": ok}])).valid
    over = review([{"at": "N1", "trigger": trigger, "failure": ok + "g"}])
    assert replies.validate_reviewer(over).status == "schema_invalid"


def test_reviewer_whole_answer_cap_counts_surrounding_whitespace():
    body = review([])
    padded = body + b" " * (1600 - len(body))
    assert replies.validate_reviewer(padded).valid
    assert replies.validate_reviewer(padded + b" ").status == "oversize_output"


TARGET = {"primary": ["N5"], "equivalent": ["N6"], "trigger": "t", "mechanism": "m", "consequence": "c",
          "expected": "e", "equivalent_wording": "w", "near_miss": "n", "severity": 2,
          "refs": {"base": ["O1"], "head": ["N5"], "fix": ["P5"], "expect": ["D2"]}}


def test_draft_variants():
    assert replies.validate_draft(enc({"decision": "reject", "reason": "no"})).valid
    assert replies.validate_draft(enc({"decision": "accept", "witness": "w", "target": TARGET})).valid
    for change in ({"severity": 3}, {"severity": True}, {"severity": 2.0}, {"primary": []},
                   {"equivalent": ["N5"]}, {"primary": ["N5", "N5"]},
                   {"refs": {**TARGET["refs"], "base": []}},
                   {"refs": {**TARGET["refs"], "base": ["O1", "O2", "O3", "O4"]}},
                   {"refs": {**TARGET["refs"], "extra": ["x"]}}, {"near_miss": ""}):
        bad = {**TARGET, **change}
        assert replies.validate_draft(enc({"decision": "accept", "witness": "w", "target": bad})).status == \
            "schema_invalid", change
    assert replies.validate_draft(enc({"decision": "reject", "reason": "x", "witness": "w"})).status == \
        "schema_invalid"
    assert replies.validate_draft(b"x" * 3001).status == "oversize_output"


def check(**overrides):
    body = {"decision": "accept", "reason": "r", "base": "O1", "head": "N5", "fix": "P5"}
    body.update({k: True for k in replies.CHECK_BOOLEANS})
    body.update(overrides)
    return enc(body)


def test_check_variants():
    assert replies.validate_check(check()).valid
    assert replies.validate_check(check(decision="reject", single=False)).valid
    assert replies.validate_check(check(card=1)).status == "schema_invalid"
    assert replies.validate_check(check(base=" ")).status == "schema_invalid"


def judge(rows) -> bytes:
    return enc({"rows": rows})


def test_judge_validation():
    ids = ["a" * 16, "b" * 16]
    rows = [{"id": i, "label": "key", "evidence": "N1 E1"} for i in ids]
    assert replies.validate_judge(judge(rows), ids).valid
    assert replies.validate_judge(judge(list(reversed(rows))), ids).valid
    assert replies.validate_judge(b'{"rows":[]}', []).valid
    assert replies.validate_judge(judge(rows[:1]), ids).status == "schema_invalid"
    assert replies.validate_judge(judge(rows + rows[:1]), ids).status == "schema_invalid"
    assert replies.validate_judge(judge([{**rows[0], "label": "maybe"}, rows[1]]), ids).status == "schema_invalid"
    assert replies.validate_judge(judge([{**rows[0], "extra": 1}, rows[1]]), ids).status == "schema_invalid"
    assert replies.validate_judge(judge([{**rows[0], "evidence": "é" * 161}, rows[1]]), ids).status == \
        "schema_invalid"
    assert replies.validate_judge(judge([{**rows[0], "evidence": "é" * 160}, rows[1]]), ids).valid
    assert replies.validate_judge(b" " * 1025 + b'{"rows":[]}', []).status == "oversize_output"


def test_standalone_tokens():
    assert replies.positive_tokens("see N5, (O12) and E1; xN3 N03 N0 N7_", "ON") == ["N5", "O12"]
    assert replies.positive_tokens("E1 and E10.", "E") == ["E1", "E10"]
