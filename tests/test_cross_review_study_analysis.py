"""Sections 8 and 10: indicators, contrasts, bounds, intervals, retention and validity."""

from __future__ import annotations

import pytest

from scripts.eval.cross_review_study import analysis as an
from scripts.eval.cross_review_study.core import FAMILIES

KEY = {"label": "key", "evidence": "", "supported": True}
NEW = {"label": "new", "evidence": "", "supported": True}
FP = {"label": "false_positive", "evidence": "", "supported": True}
UNCLEAR = {"label": "unclear", "evidence": "x", "supported": True}
UNSUP = {"label": "key", "evidence": "", "supported": False}


def slot(g=KEY, o=KEY, withheld=False, rank=1):
    from scripts.eval.cross_review_study.scoring import combined_state

    return an.Slot(f"s{rank}", rank, withheld, g, o, combined_state(withheld, g, o))


def build(authors_of, hits=None, slots_of=None, status_of=None, severities=None, buckets=None,
          detectors=None, authors=None, judge_valid=None, recognized=None):
    """authors_of: artifact -> author; hits[(a, f, r)] -> True gives an agreed key slot."""
    hits = hits or {}
    arts = []
    reviews = {}
    for aid, author in authors_of.items():
        arts.append(an.Artifact(aid, author, (severities or {}).get(aid, 2), (buckets or {}).get(aid, "1-40"),
                                (detectors or {}).get(aid, "unknown"), {}))
        for f in FAMILIES:
            for r in (1, 2):
                status = (status_of or {}).get((aid, f, r), "valid")
                rec = an.ReviewRecord(f"{aid}-{f}-{r}", aid, f, r, status,
                                      "observed" if status == "valid" else "itt", status == "valid",
                                      (recognized or {}).get((aid, f, r), "no"))
                if (aid, f, r) in (slots_of or {}):
                    rec.slots = slots_of[(aid, f, r)]
                elif hits.get((aid, f, r)):
                    rec.slots = [slot()]
                reviews[(aid, f, r)] = rec
    jv = {(a, j): True for a in authors_of for j in ("google", "openai")}
    jv.update(judge_valid or {})
    cohort = an.Cohort(arts, authors or sorted(set(authors_of.values())), len(arts))
    return an.Data(cohort, reviews, jv)


def test_primary_contrast_three_author_weights():
    data = build({"a1": "anthropic", "a2": "anthropic", "g1": "google", "o1": "openai"},
                 hits={("a1", "openai", 1): True, ("a1", "openai", 2): True, ("a1", "google", 1): True,
                       ("g1", "google", 1): True, ("o1", "anthropic", 2): True})
    est = an.contrast(data, "all", "x", data.cohort.artifacts, an.y_primary, with_interval=False)
    # a1: foreign (1 + 0.5)/2 = 0.75, same 0 -> 0.75; a2: 0; anthropic stratum 0.375
    # g1: foreign 0, same 0.5 -> -0.5; o1: foreign (0.5 + 0)/2 = 0.25, same 0 -> 0.25
    assert est.artifact_values == {"a1": 0.75, "a2": 0.0, "g1": -0.5, "o1": 0.25}
    assert est.estimate == pytest.approx((0.375 - 0.5 + 0.25) / 3)
    assert est.strata["anthropic"]["n"] == 2 and est.strata["anthropic"]["median"] == 0.375
    assert est.direction == "heterogeneous"


def test_reciprocal_two_author_contrast_ignores_third_reviewer():
    data = build({"a1": "anthropic", "o1": "openai"}, authors=["anthropic", "openai"],
                 hits={("a1", "openai", 1): True, ("a1", "google", 1): True, ("a1", "google", 2): True,
                       ("o1", "anthropic", 1): True, ("o1", "anthropic", 2): True})
    est = an.contrast(data, "all", "x", data.cohort.artifacts, an.y_primary, with_interval=False)
    assert est.artifact_values == {"a1": 0.5, "o1": 1.0}
    assert est.estimate == 0.75 and est.direction == "common_positive"


def test_empty_required_cell_makes_contrast_unavailable():
    data = build({"a1": "anthropic", "g1": "google", "o1": "openai"})
    est = an.contrast(data, "x", "y", [a for a in data.cohort.artifacts if a.author != "google"], an.y_primary)
    assert est.estimate is None and est.interval_kind == "unavailable"


def test_severity_weights_within_stratum():
    data = build({"a1": "anthropic", "a2": "anthropic"}, authors=["anthropic"], severities={"a1": 4, "a2": 1},
                 hits={("a1", "openai", 1): True, ("a1", "openai", 2): True,
                       ("a1", "google", 1): True, ("a1", "google", 2): True})
    est = an.contrast(data, "s", "w", data.cohort.artifacts, an.y_primary, weight=an.severity_weight,
                      with_interval=False)
    assert est.estimate == pytest.approx(4 / 5)


@pytest.mark.parametrize("slots, valid, expected", [
    ([slot()], True, (1.0, 1.0)),
    ([slot(UNSUP, None), slot(rank=2)], True, (1.0, 1.0)),
    ([], True, (0.0, 0.0)),
    ([slot(NEW, NEW), slot(FP, FP, rank=2)], True, (0.0, 0.0)),
    ([slot(NEW, FP)], True, (0.0, 0.0)),
    ([slot(KEY, NEW)], True, (0.0, 1.0)),
    ([slot(UNCLEAR, NEW)], True, (0.0, 1.0)),
    ([slot(UNCLEAR, UNCLEAR)], True, (0.0, 1.0)),
    ([slot(None, NEW)], True, (0.0, 1.0)),
    ([slot(UNSUP, NEW)], True, (0.0, 1.0)),
    ([slot(withheld=True)], True, (0.0, 1.0)),
    ([], False, (0.0, 1.0)),
])
def test_every_review_bound_state(slots, valid, expected):
    review = an.ReviewRecord("r", "a", "openai", 1, "valid" if valid else "schema_invalid", "", valid, "no", slots)
    assert an.bound_state(review) == expected


def test_lower_and_upper_contrasts():
    data = build({"a1": "anthropic"}, authors=["anthropic"],
                 status_of={("a1", "openai", 1): "provider_outage", ("a1", "anthropic", 1): "provider_outage"})
    lower, upper = an.bound_contrasts(data, data.cohort.artifacts)
    # Unknown foreign low and same high for the lower contrast, reversed for the upper.
    assert lower.estimate == pytest.approx(0 - 0.5)
    assert upper.estimate == pytest.approx(0.25 - 0)


def test_bootstrap_interval_and_unreliable_case():
    authors = {f"a{i}": "anthropic" for i in range(4)} | {f"g{i}": "google" for i in range(4)} | \
        {f"o{i}": "openai" for i in range(4)}
    hits = {(f"a{i}", "openai", 1): True for i in range(2)}
    data = build(authors, hits=hits)
    first = an.contrast(data, "all", "x", data.cohort.artifacts, an.y_primary)
    again = an.contrast(data, "all", "x", data.cohort.artifacts, an.y_primary)
    assert first.interval_kind == "artifact_cluster_percentile_95"
    assert (first.lower, first.upper) == (again.lower, again.upper)
    assert first.lower <= first.estimate <= first.upper
    small = build({"a1": "anthropic", "g1": "google", "o1": "openai"})
    est = an.contrast(small, "all", "x", small.cohort.artifacts, an.y_primary)
    assert est.reason == an.NOT_RELIABLE and (est.lower, est.upper) == (-1.0, 1.0)


def row(rows, name, level):
    return next(r for r in rows if r["slice"] == name and r["level"] == level)


def test_retention_required_judge_variants():
    data = build({"a1": "anthropic", "g1": "google", "o1": "openai"},
                 slots_of={("o1", "openai", 1): [slot(KEY, None)], ("g1", "google", 1): [slot(None, KEY)]},
                 hits={("a1", "anthropic", 1): True})
    rows = an.retention_slices(data)
    assert row(rows, "judge_dependence", "google_only")["retained"] == 17
    assert row(rows, "judge_dependence", "openai_only")["retained"] == 17
    # Foreign-judge-only: Google judges OpenAI reviews, OpenAI judges Google reviews.
    assert row(rows, "judge_dependence", "foreign_judge_only")["retained"] == 18
    assert row(rows, "all_reviews", "all")["retained"] == 16
    assert row(rows, "all_reviews", "all")["loss_reasons"] == {"missing_vote_google": 1, "missing_vote_openai": 1}


def test_empty_membership_does_not_starve_and_half_retained_is_not_starved():
    status = {("a1", "anthropic", 1): "schema_invalid", ("g1", "anthropic", 1): "schema_invalid",
              ("o1", "anthropic", 1): "schema_invalid"}
    data = build({"a1": "anthropic", "g1": "google", "o1": "openai"}, status_of=status)
    rows = an.retention_slices(data)
    sev4 = row(rows, "severity", "4")
    assert sev4["admitted"] == 0 and not sev4["starved"] and not sev4["estimable"]
    anth = row(rows, "reviewer_family", "anthropic")
    assert (anth["admitted"], anth["retained"], anth["starved"]) == (6, 3, False)
    # Every artifact lost one review, so the full-observation slice (row 4) starves.
    full = row(rows, "full_observation", "all")
    assert (full["admitted"], full["retained"], full["starved"]) == (3, 0, True)
    clean = an.retention_slices(build({"a1": "anthropic", "g1": "google", "o1": "openai"}))
    assert not an.evidence_starved(clean)


def test_one_below_half_in_nonempty_secondary_slice_starves():
    status = {(a, "anthropic", r): "schema_invalid" for a in ("a1", "g1", "o1") for r in (1, 2)}
    status[("a1", "google", 1)] = "schema_invalid"
    data = build({"a1": "anthropic", "g1": "google", "o1": "openai"}, status_of=status,
                 buckets={"a1": "41+"})
    rows = an.retention_slices(data)
    anth = row(rows, "reviewer_family", "anthropic")
    assert anth["retained"] == 0 and anth["starved"]
    big = row(rows, "size_bucket", "41+")
    assert (big["admitted"], big["retained"], big["starved"]) == (6, 3, False)
    assert an.evidence_starved(rows)


def test_validity_equality_at_stop_boundary_and_judge_closure():
    def receipts(review_infra, judge_infra, m):
        out = []
        for i in range(6 * m):
            out.append({"call_id": f"r{i}", "role": "review", "family": "openai", "scheduled": True,
                        "artifact_id": f"a{i % m}", "class": "infrastructure" if i < review_infra else "observed"})
        for i in range(2 * m):
            out.append({"call_id": f"j{i}", "role": "judge", "family": "google", "scheduled": True,
                        "artifact_id": f"a{i % m}", "class": "infrastructure" if i < judge_infra else "observed"})
        return out
    assert not an.validity(receipts(3, 0, 5), 5)["invalid"]  # 10*3 == 6*5
    assert an.validity(receipts(4, 0, 5), 5)["invalid"]
    assert not an.validity(receipts(0, 1, 5), 5)["invalid"]  # 10*1 == 2*5
    closure = an.validity(receipts(0, 3, 3), 3)
    assert closure["invalid"] and closure["primary"]["judge_artifacts_affected"] == 3
    uncertain = receipts(3, 0, 5)
    uncertain[3]["class"] = "uncertain"
    assert an.validity(uncertain, 5)["uncertain_would_invalidate"]


def test_clustered_timeouts():
    rs = [{"call_id": c, "family": f, "status": s, "class": "itt" if "timeout" in s else "observed"}
          for c, f, s in [("1", "openai", "isolated_timeout"), ("2", "google", "valid"),
                          ("3", "openai", "isolated_timeout"), ("4", "openai", "valid"),
                          ("5", "openai", "isolated_timeout")]]
    out = an.reclassify_timeouts(rs, ["1", "2", "3", "4", "5"])
    by = {r["call_id"]: (r["status"], r["class"]) for r in out}
    assert by["1"] == by["3"] == ("clustered_timeout", "uncertain")
    assert by["5"] == ("isolated_timeout", "itt")


def test_report_exit_code_precedence():
    from scripts.eval.cross_review_study.reporting import exit_code

    assert exit_code({"evidence_starved": True, "invalid": True}) == 3
    assert exit_code({"evidence_starved": False, "invalid": True}) == 2
    assert exit_code({"evidence_starved": False, "invalid": False}) == 0


def test_unclear_zeroes_remain_unresolved():
    from scripts.eval.cross_review_study.reporting import zero_causes

    data = build({"a": "google"}, slots_of={
        ("a", "google", 1): [slot(UNCLEAR, UNCLEAR)],
        ("a", "google", 2): [slot(UNCLEAR, FP)],
    })
    causes = next(row["causes"] for row in zero_causes(data) if row["reviewer"] == "google")
    assert causes["unresolved"] == 2
    assert causes["agreed_non_key"] == causes["split_non_key"] == 0
