"""Section 3 capacity spans, allowances, the cohort ladder and the key-pair reservation."""

from __future__ import annotations

import pytest

from scripts.eval.cross_review_study import capacity as cap
from scripts.eval.cross_review_study.core import SpecGap, parse_utc


def reading(value, minute, *, usage="study_only", calls=1, reset="r1", meter="m", family="google",
            unit="percent", binding=True, exhausted=False, resolution=1):
    return {"meter": meter, "family": family, "unit": unit, "display_resolution": resolution,
            "time": f"2026-12-10T10:{minute:02d}:00Z", "reset_id": reset, "value": value, "binding": binding,
            "exhausted": exhausted, "interval_usage": usage, "study_calls_since_previous": calls,
            "_time": parse_utc(f"2026-12-10T10:{minute:02d}:00Z")}


def test_protocol_example_adjacent_one_call_readings_form_one_span():
    rows = [reading(32, 0, usage=None, calls=None), reading(31, 1), reading(31, 2)]
    m = cap.meter_capacity(rows)
    assert len(m.spans) == 1 and m.spans[0].calls == 2 and m.spans[0].rate == 1
    assert (m.status, m.usable_calls) == ("measured", 31)


def test_reset_breaks_span_and_leaves_no_eligible_rate():
    rows = [reading(32, 0, usage=None, calls=None), reading(31, 1), reading(90, 2, reset="r2"), reading(89, 3, reset="r2")]
    m = cap.meter_capacity(rows)
    assert [s.calls for s in m.spans] == [1, 1]
    assert m.status == "capacity_unknown" and m.usable_calls is None
    assert m.excluded == [{"from": rows[1]["time"], "to": rows[2]["time"], "reason": "reset"}]


def test_unrelated_use_breaks_span_and_largest_rate_wins():
    rows = [reading(50, 0, usage=None, calls=None), reading(48, 1), reading(46, 2),
            reading(40, 3, usage="non_study"), reading(40, 4), reading(39, 5)]
    m = cap.meter_capacity(rows)
    assert [s.rate for s in m.spans] == [pytest.approx(5 / 2), pytest.approx(1)]
    assert m.usable_calls == int(39 / 2.5)


def test_calls_meter_and_exhaustion():
    calls = cap.meter_capacity([reading(17, 0, unit="calls", usage=None, calls=None)])
    assert (calls.status, calls.usable_calls) == ("measured", 17)
    gone = cap.meter_capacity([reading(0, 0, exhausted=True, usage=None, calls=None)])
    assert (gone.status, gone.usable_calls) == ("exhausted", 0)


def caps_for(google=None, openai=None, anthropic=None, google_unknown=False):
    return {"anthropic": cap.FamilyCapacity("anthropic", anthropic, False, False),
            "openai": cap.FamilyCapacity("openai", openai, False, False),
            "google": cap.FamilyCapacity("google", google, google_unknown, False)}


FULL = cap.remaining_allowances(cap.attempts_by_role([]))


def accepted(a, g, o):
    return {"anthropic": [f"a{i}" for i in range(a)], "google": [f"g{i}" for i in range(g)],
            "openai": [f"o{i}" for i in range(o)]}


def test_cohort_ladder():
    assert cap.choose_cohort(accepted(4, 4, 4), caps_for(), FULL, True)["m"] == 12
    assert cap.choose_cohort(accepted(4, 4, 4), caps_for(google_unknown=True), FULL, True)["m"] == 6
    assert cap.choose_cohort(accepted(4, 4, 4), caps_for(google=27), FULL, True)["m"] == 9
    assert cap.choose_cohort(accepted(4, 2, 4), caps_for(), FULL, True)["m"] == 6
    two = cap.choose_cohort(accepted(4, 0, 3), caps_for(), FULL, True)
    assert two["m"] == 6 and two["two_author"] and two["artifacts"] == ["a0", "a1", "a2", "o0", "o1", "o2"]
    assert cap.choose_cohort(accepted(4, 0, 0), caps_for(), FULL, True) is None
    assert cap.choose_cohort(accepted(4, 4, 4), caps_for(), FULL, False) is None
    assert cap.choose_cohort(accepted(1, 1, 1), caps_for(google=8), FULL, True) is None


def test_allowances_count_every_started_attempt():
    starts = [{"role": "key", "family": "openai"}] * 30 + [{"role": "canary", "family": "google"}]
    remaining = cap.remaining_allowances(cap.attempts_by_role(starts))
    assert remaining["roles"]["key"]["openai"] == 0 and remaining["hard"]["openai"] == 38
    assert remaining["roles"]["canary"]["google"] == 1


def test_key_reservation_without_and_with_divergence():
    ok, m = cap.key_reservation_ok(accepted(0, 0, 0), caps_for(), FULL)
    assert ok and m == 3
    ok, m = cap.key_reservation_ok(accepted(1, 1, 1), caps_for(google=9), FULL)
    assert not ok  # three-artifact demand 9 plus one key call exceeds 9
    with pytest.raises(SpecGap):
        # Supply supports m=12, capacity only m=9 plus a key call.
        cap.key_reservation_ok(accepted(4, 4, 4), caps_for(google=28, openai=28), FULL)


def test_exhaustion_on_a_nonbinding_latest_reading_refuses():
    # Section 3 decides binding from the latest reading and gives zero capacity for explicit
    # exhaustion; one reading recording both exhaustion and binding=false is not decided.
    with pytest.raises(SpecGap, match="exhaustion on a nonbinding meter"):
        cap.meter_capacity([reading(0, 0, exhausted=True, binding=False, usage=None, calls=None)])
    # An older contradictory reading superseded by a later one is not the latest reading.
    later = cap.meter_capacity([reading(0, 0, exhausted=True, binding=False, usage=None, calls=None),
                                reading(40, 1, usage="non_study", binding=False)])
    assert later.binding is False and later.status == "capacity_unknown"


def test_two_readings_of_one_meter_at_one_time_are_rejected(tmp_path):
    import json

    from scripts.eval.cross_review_study.core import StudyError

    path = tmp_path / "capacity-readings.jsonl"
    rows = [reading(32, 0, usage=None, calls=None), reading(31, 0, binding=False)]
    other = reading(30, 0, meter="other", usage=None, calls=None)
    path.write_text("".join(json.dumps({k: v for k, v in r.items() if k != "_time"}) + "\n"
                            for r in rows + [other]))
    with pytest.raises(StudyError, match="same time"):
        cap.load_readings(path)
    path.write_text("".join(json.dumps({k: v for k, v in r.items() if k != "_time"}) + "\n"
                            for r in rows[:1] + [other]))
    assert len(cap.load_readings(path)) == 2


def test_latest_by_meter_ignores_the_binding_flag():
    rows = [reading(32, 0, usage=None, calls=None), reading(31, 10, binding=False),
            reading(50, 5, meter="n", usage=None, calls=None)]
    latest = cap.latest_by_meter(rows)
    assert latest["m"]["time"].endswith("10:10:00Z") and latest["m"]["binding"] is False
    assert latest["n"]["value"] == 50
    assert cap.meter_capacity(rows[:2]).binding is False


def test_published_usable_calls_apply_each_allowance():
    # Section 3: "Use the minimum across binding measured meters and remaining authorized
    # runner allowances ... Use the remaining authorized allowance as its upper bound."
    from scripts.eval.cross_review_study import commands

    starts = [{"role": "key", "family": "google"}] * 20 + [{"role": "canary", "family": "google"}] * 2
    remaining = cap.remaining_allowances(cap.attempts_by_role(starts))
    measured = commands.usable_calls(cap.FamilyCapacity("google", 15, False, False), remaining, "google")
    assert measured == {"by_allowance": {"review": 15, "judge": 12, "key": 10, "canary": 0, "hard": 15},
                        "upper_bound": False}
    unknown = commands.usable_calls(cap.FamilyCapacity("google", None, True, False), remaining, "google")
    assert unknown == {"by_allowance": {"review": 24, "judge": 12, "key": 10, "canary": 0, "hard": 46},
                       "upper_bound": True}
    meters = cap.meters([reading(17, 0, unit="calls", usage=None, calls=None)])
    caps = cap.family_capacities(meters)
    doc = commands.public_capacity(meters, caps, remaining, 3)
    assert doc["google"]["measured_binding_calls"] == 17
    assert doc["google"]["usable_calls"]["by_allowance"]["hard"] == 17
    assert doc["openai"]["measured_binding_calls"] is None
    assert doc["openai"]["usable_calls"] == {
        "by_allowance": {"review": 24, "judge": 12, "key": 30, "canary": 2, "hard": 68}, "upper_bound": True}
