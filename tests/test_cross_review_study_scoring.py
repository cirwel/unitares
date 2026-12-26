"""Section 7 and Section 12 schedule, blinding, collapse, ordering, support and combined state."""

from __future__ import annotations

import json

from scripts.eval.cross_review_study import scoring
from scripts.eval.cross_review_study.core import (
    FAMILIES, H, J, artifact_id, h_sort_key, judge_id, review_id, slot_id,
)
from scripts.eval.cross_review_study.matcher import Matcher, expand_matcher

MATCHER = Matcher(expand_matcher(author_emails=[], author_logins=["octo-dev"], host_ids=[], sha_inventory=[]))


def test_schedule_shape_and_order():
    arts = [artifact_id(101, 201), artifact_id(102, 202), artifact_id(103, 203)]
    sched = scoring.build_schedule(arts)
    assert len(sched["review"]) == 6 and len(sched["judge"]) == 3
    for wave in sched["review"]:
        assert [e["family"] for e in wave] == ["anthropic", "google", "openai"]
    for wave in sched["judge"]:
        assert [e["family"] for e in wave] == ["google", "openai"]
    for family in FAMILIES:
        calls = [w[i]["call_id"] for w in sched["review"] for i in range(3) if w[i]["family"] == family]
        assert calls == sorted(calls, key=lambda c: h_sort_key("schedule", "review", c))
        assert len(calls) == 6
    entry = sched["review"][0][0]
    assert entry["slot_ids"] == [slot_id(entry["call_id"], 1), slot_id(entry["call_id"], 2)]
    for jid, priority in sched["judge_priorities"].items():
        assert len(priority) == 12
    gj = judge_id(arts[0], "google")
    assert sched["judge_priorities"][gj] == sorted(
        scoring.artifact_slots(arts[0]), key=lambda s: h_sort_key("judge-order", "google", arts[0], s))
    assert len(scoring.schedule_ids(sched)) == 3 * 8


def finding(at="N5", trigger="a list with two items reaches the branch", failure="it drops the last item"):
    return {"at": at, "trigger": trigger, "failure": failure}


def test_blinding_redaction_withholding_and_residual():
    rid = review_id("a" * 16, "openai", 1)
    slots = scoring.blind_review_slots(rid, [
        finding(trigger="  when claude reads a long list of items  "),
        finding(trigger="claude x"),
    ], MATCHER)
    assert slots[0].trigger == "when ~ reads a long list of items" and not slots[0].withheld
    assert slots[0].redaction_count == 1 and slots[0].spans[0]["pattern"] == "literal:claude"
    assert slots[1].withheld and slots[1].withheld_reason == "short_after_redaction"
    short_untouched = scoring.blind_review_slots(rid, [finding(trigger="x", failure="y")], MATCHER)
    assert not short_untouched[0].withheld


def test_duplicate_slots_collapse_to_smallest_slot_id():
    aid = "a" * 16
    r1, r2 = review_id(aid, "openai", 1), review_id(aid, "google", 1)
    slots = (scoring.blind_review_slots(r1, [finding(), finding(at="O2")], MATCHER)
             + scoring.blind_review_slots(r2, [finding(trigger="  a list with two items reaches the branch ")],
                                          MATCHER))
    presented = scoring.present(aid, slots)
    dup = sorted([slot_id(r1, 1), slot_id(r2, 1)])
    assert dup[0] in presented["items"] and presented["members"][dup[0]] == dup
    assert len(presented["items"]) == 2
    for family in ("google", "openai"):
        order = presented["order"][family]
        assert order == sorted(order, key=lambda p: h_sort_key("judge-order", family, aid, p))
        assert json.loads(presented["blinded_findings"][family]) == [presented["items"][p] for p in order]
        assert set(json.loads(presented["blinded_findings"][family])[0]) == {"id", "at", "trigger", "failure"}


def test_empty_batch_presents_empty_array():
    presented = scoring.present("a" * 16, [])
    assert presented["blinded_findings"] == {"google": "[]", "openai": "[]"}


CARD = {"target": {"primary": ["N5"], "equivalent": ["N6"]}, "evidence": [{"id": "E1"}, {"id": "E2"}]}
ANCHORS = {"O1", "N5", "N6", "N7"}


def test_vote_support_rules():
    support = scoring.vote_support
    assert support("key", "N5 matches E1", "N5", ANCHORS, {"E1", "E2"}, {"N5", "N6"})
    assert not support("key", "N5 matches", "N5", ANCHORS, {"E1"}, {"N5"})  # no E token
    assert not support("key", "N7 and E1", "N7", ANCHORS, {"E1"}, {"N5", "N6"})  # at not keyed
    assert not support("key", "N5 and E9", "N5", ANCHORS, {"E1"}, {"N5"})  # E does not exist
    assert not support("new", "N99 shows", "N5", ANCHORS, set(), set())  # anchor does not exist
    assert not support("new", "N5 shows", "N42", ANCHORS, set(), set())  # absent submitted anchor
    assert support("false_positive", "(O1) contradicts", "N7", ANCHORS, set(), set())
    assert support("unclear", "missing caller", "N42", ANCHORS, set(), set())


def test_combined_state_precedence():
    key = {"label": "key", "evidence": "", "supported": True}
    new = {"label": "new", "evidence": "", "supported": True}
    bad = {"label": "key", "evidence": "", "supported": False}
    assert scoring.combined_state(True, key, key) == "unclear_blinding"
    assert scoring.combined_state(False, None, key) == "missing"
    assert scoring.combined_state(False, bad, key) == "unsupported"
    assert scoring.combined_state(False, key, new) == "split"
    assert scoring.combined_state(False, key, key) == "key"


def test_judge_votes_expand_and_mark_support():
    items = {"p1": {"id": "p1", "at": "N5", "trigger": "t", "failure": "f"},
             "p2": {"id": "p2", "at": "N42", "trigger": "t", "failure": "f"}}
    reply = {"rows": [{"id": "p1", "label": "key", "evidence": "N5 E1"},
                      {"id": "p2", "label": "key", "evidence": "N5 E1"}]}
    votes = scoring.judge_votes(reply, items, ANCHORS, CARD)
    assert votes["p1"]["supported"] and not votes["p2"]["supported"]
    assert scoring.judge_votes(None, items, ANCHORS, CARD) is None
