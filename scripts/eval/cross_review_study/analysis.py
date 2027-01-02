"""Outcomes, estimates, bounds, intervals, retention and validity (Sections 8, 10).

Inputs are plain records reconstructed by ``report`` from immutable files:

* ``Cohort``: enrolled artifacts with frozen author, severity, size bucket,
  detector family and sizes; the represented author families.
* ``ReviewRecord``: one per scheduled review with its terminal status, schema
  validity, recognition answer and occupied slots (with both judges' votes and
  the combined state).
* ``judge_valid``: (artifact, judge family) -> structurally valid judge reply.
"""

from __future__ import annotations

import random
import statistics
from dataclasses import dataclass, field
from itertools import combinations
from typing import Any, Callable, Iterable, Mapping, Sequence

from scripts.eval.cross_review_study.core import (
    BOOTSTRAP_DRAWS,
    BOOTSTRAP_HIGH_INDEX,
    BOOTSTRAP_LOW_INDEX,
    FAMILIES,
    JUDGE_FAMILIES,
    SIZE_BUCKETS,
    H,
)

NOT_RELIABLE = "bootstrap interval not reliable"


@dataclass
class Slot:
    slot_id: str
    rank: int
    withheld: bool
    google: dict[str, Any] | None
    openai: dict[str, Any] | None
    combined: str

    def vote(self, family: str) -> dict[str, Any] | None:
        return self.google if family == "google" else self.openai


@dataclass
class ReviewRecord:
    review_id: str
    artifact_id: str
    family: str
    repeat: int
    status: str
    klass: str
    valid: bool
    recognized: str | None
    slots: list[Slot] = field(default_factory=list)


@dataclass
class Artifact:
    artifact_id: str
    author: str
    severity: int
    size_bucket: str
    detector_family: str
    sizes: dict[str, Any]


@dataclass
class Cohort:
    artifacts: list[Artifact]
    authors: list[str]  # represented author families
    m: int

    @property
    def two_author(self) -> bool:
        return len(self.authors) == 2

    def foreign_families(self, author: str) -> list[str]:
        """Primary foreign reviewers: the two other families, or the other represented author."""
        if self.two_author:
            return [f for f in self.authors if f != author]
        return [f for f in FAMILIES if f != author]


@dataclass
class Data:
    cohort: Cohort
    reviews: dict[tuple[str, str, int], ReviewRecord]
    judge_valid: dict[tuple[str, str], bool]

    def review(self, artifact: str, family: str, repeat: int) -> ReviewRecord:
        return self.reviews[(artifact, family, repeat)]

    def all_reviews(self) -> list[ReviewRecord]:
        return [self.reviews[k] for k in sorted(self.reviews)]


# ---------------------------------------------------------------------------
# Summary statistics
# ---------------------------------------------------------------------------


def summary(values: Sequence[float]) -> dict[str, Any]:
    if not values:
        return {"n": 0, "mean": None, "median": None}
    return {"n": len(values), "mean": sum(values) / len(values), "median": statistics.median(values)}


# ---------------------------------------------------------------------------
# Indicators
# ---------------------------------------------------------------------------


def y_primary(review: ReviewRecord) -> float:
    return 1.0 if any(s.combined == "key" for s in review.slots) else 0.0


def y_rank_one(review: ReviewRecord) -> float:
    return 1.0 if any(s.combined == "key" and s.rank == 1 for s in review.slots) else 0.0


def y_judge(family: str) -> Callable[[ReviewRecord], float]:
    def value(review: ReviewRecord) -> float:
        for slot in review.slots:
            vote = slot.vote(family)
            if vote is not None and vote["supported"] and vote["label"] == "key":
                return 1.0
        return 0.0
    return value


def y_foreign_judge(review: ReviewRecord) -> float:
    if review.family == "openai":
        return y_judge("google")(review)
    if review.family == "google":
        return y_judge("openai")(review)
    return (y_judge("google")(review) + y_judge("openai")(review)) / 2


NONKEY = ("new", "false_positive")


def bound_state(review: ReviewRecord) -> tuple[float, float]:
    """Section 8 missingness bounds: the first applicable state."""
    if any(s.combined == "key" for s in review.slots):
        return 1.0, 1.0
    if review.valid:
        if not review.slots:
            return 0.0, 0.0

        def settled(slot: Slot) -> bool:
            if slot.combined in NONKEY:
                return True
            return (slot.combined == "split" and slot.google is not None and slot.openai is not None
                    and slot.google["label"] in NONKEY and slot.openai["label"] in NONKEY)
        if all(settled(s) for s in review.slots):
            return 0.0, 0.0
    return 0.0, 1.0


# ---------------------------------------------------------------------------
# Contrasts (Section 2 weights)
# ---------------------------------------------------------------------------


def p_value(data: Data, artifact: str, family: str, value: Callable[[ReviewRecord], float]) -> float:
    return (value(data.review(artifact, family, 1)) + value(data.review(artifact, family, 2))) / 2


def artifact_difference(data: Data, art: Artifact, value: Callable[[ReviewRecord], float],
                        foreign: Sequence[str] | None = None, same: str | None = None) -> float:
    foreign = data.cohort.foreign_families(art.author) if foreign is None else foreign
    same = art.author if same is None else same
    foreign_value = sum(p_value(data, art.artifact_id, f, value) for f in foreign) / len(foreign)
    return foreign_value - p_value(data, art.artifact_id, same, value)


def weighted(values: Sequence[tuple[float, float]]) -> float:
    total = sum(w for _, w in values)
    return sum(v * w for v, w in values) / total


def pooled_contrast(data: Data, sample: Mapping[str, Sequence[Artifact]],
                    diff: Callable[[Artifact], float], weight: Callable[[Artifact], float]) -> float | None:
    strata = []
    for author in sorted(sample):
        arts = sample[author]
        if not arts:
            return None
        strata.append(weighted([(diff(a), weight(a)) for a in arts]))
    return sum(strata) / len(strata) if strata else None


def equal_weight(_: Artifact) -> float:
    return 1.0


def severity_weight(art: Artifact) -> float:
    return float(art.severity)


@dataclass
class Estimate:
    slice: str
    measure: str
    unit: str
    n: int
    median: float | None
    estimate: float | None
    lower: float | None
    upper: float | None
    interval_kind: str
    reason: str | None = None
    artifact_values: dict[str, float] = field(default_factory=dict)
    strata: dict[str, dict[str, Any]] = field(default_factory=dict)
    direction: str | None = None

    def row(self) -> dict[str, Any]:
        return {"slice": self.slice, "measure": self.measure, "unit": self.unit, "n": self.n,
                "median": self.median, "estimate": self.estimate, "lower": self.lower,
                "upper": self.upper, "interval_kind": self.interval_kind, "reason": self.reason,
                "artifact_values": self.artifact_values, "strata": self.strata,
                "direction": self.direction}


def direction(strata: Mapping[str, Mapping[str, Any]]) -> str | None:
    signs = [s["estimate"] for s in strata.values() if s["estimate"] is not None]
    if not signs:
        return None
    if all(v > 0 for v in signs):
        return "common_positive"
    if all(v < 0 for v in signs):
        return "common_negative"
    if any(v > 0 for v in signs) and any(v < 0 for v in signs):
        return "heterogeneous"
    return "no_common_direction"


def bootstrap(sample: Mapping[str, Sequence[Artifact]],
              statistic: Callable[[Mapping[str, Sequence[Artifact]]], float | None]) -> tuple[float, float] | None:
    """Section 8: fresh Random(int(H('bootstrap'),16)), 10,000 draws, indices 249 and 9749."""
    if any(len(arts) < 4 for arts in sample.values()):
        return None
    rng = random.Random(int(H("bootstrap"), 16))
    values = []
    for _ in range(BOOTSTRAP_DRAWS):
        draw = {}
        for author in sorted(sample):
            ids = sorted(sample[author], key=lambda a: a.artifact_id)
            draw[author] = [ids[rng.randrange(len(ids))] for _ in range(len(ids))]
        result = statistic(draw)
        if result is None:
            raise ValueError("undefined statistic inside a bootstrap draw")
        values.append(result)
    values.sort()
    return values[BOOTSTRAP_LOW_INDEX], values[BOOTSTRAP_HIGH_INDEX]


def contrast(data: Data, slice_name: str, measure: str, artifacts: Iterable[Artifact],
             value: Callable[[ReviewRecord], float], weight: Callable[[Artifact], float] = equal_weight,
             required: Sequence[str] | None = None,
             diff: Callable[[Artifact], float] | None = None, with_interval: bool = True) -> Estimate:
    required = list(data.cohort.authors if required is None else required)
    sample = {author: [a for a in artifacts if a.author == author] for author in required}
    if diff is None:
        def diff(art: Artifact) -> float:
            return artifact_difference(data, art, value)
    empty = [a for a, arts in sample.items() if not arts]
    values = {a.artifact_id: diff(a) for arts in sample.values() for a in arts}
    strata = {}
    for author in sorted(sample):
        arts = sample[author]
        diffs = [values[a.artifact_id] for a in arts]
        strata[author] = {**summary(diffs), "estimate": weighted([(values[a.artifact_id], weight(a))
                                                                   for a in arts]) if arts else None}
    all_values = list(values.values())
    stats = summary(all_values)
    if empty:
        return Estimate(slice_name, measure, "artifact", stats["n"], stats["median"], None, None, None,
                        "unavailable", f"empty required author stratum: {','.join(sorted(empty))}",
                        values, strata, None)
    estimate = pooled_contrast(data, sample, lambda a: values[a.artifact_id], weight)
    est = Estimate(slice_name, measure, "artifact", stats["n"], stats["median"], estimate, None, None,
                   "none", None, values, strata, direction(strata))
    if with_interval:
        interval = bootstrap(sample, lambda s: pooled_contrast(data, s, diff, weight))
        if interval is None:
            est.interval_kind = "not_reliable"
            est.reason = NOT_RELIABLE
            est.lower, est.upper = -1.0, 1.0
        else:
            est.interval_kind = "artifact_cluster_percentile_95"
            est.lower, est.upper = interval
    return est


def bound_contrasts(data: Data, artifacts: Sequence[Artifact]) -> tuple[Estimate, Estimate]:
    def make(lower: bool) -> Callable[[Artifact], float]:
        def diff(art: Artifact) -> float:
            foreign = data.cohort.foreign_families(art.author)

            def p(family: str, is_foreign: bool) -> float:
                total = 0.0
                for repeat in (1, 2):
                    lo, hi = bound_state(data.review(art.artifact_id, family, repeat))
                    if lo == hi:
                        total += lo
                    elif is_foreign:
                        total += lo if lower else hi
                    else:
                        total += hi if lower else lo
                return total / 2
            return sum(p(f, True) for f in foreign) / len(foreign) - p(art.author, False)
        return diff
    lower = contrast(data, "missingness", "lower_bound", artifacts, y_primary, diff=make(True),
                     with_interval=False)
    upper = contrast(data, "missingness", "upper_bound", artifacts, y_primary, diff=make(False),
                     with_interval=False)
    lower.interval_kind = upper.interval_kind = "bound"
    return lower, upper


# ---------------------------------------------------------------------------
# Retention (Section 10)
# ---------------------------------------------------------------------------


def judges_valid(data: Data, artifact: str, families: Sequence[str]) -> bool:
    return all(data.judge_valid.get((artifact, f), False) for f in families)


def loss_reason(data: Data, review: ReviewRecord, required: Sequence[str]) -> str | None:
    if not review.valid:
        return f"review_{review.status}"
    for family in required:
        if not data.judge_valid.get((review.artifact_id, family), False):
            return f"judge_{family}_invalid"
    for slot in review.slots:
        if slot.withheld:
            return "withheld_slot"
    for slot in review.slots:
        for family in required:
            if slot.vote(family) is None:
                return f"missing_vote_{family}"
    for slot in review.slots:
        for family in required:
            if not slot.vote(family)["supported"]:
                return f"unsupported_vote_{family}"
    return None


def retained(data: Data, review: ReviewRecord, required: Sequence[str] = JUDGE_FAMILIES) -> bool:
    return loss_reason(data, review, required) is None


def foreign_required(review: ReviewRecord) -> tuple[str, ...]:
    return {"openai": ("google",), "google": ("openai",)}.get(review.family, ("google", "openai"))


def opportunity_retained(data: Data, review: ReviewRecord) -> str | None:
    if not review.valid:
        return f"review_{review.status}"
    if not judges_valid(data, review.artifact_id, JUDGE_FAMILIES):
        return "judge_reply_invalid"
    if not review.slots:
        return None
    rank_one = next((s for s in review.slots if s.rank == 1), None)
    if rank_one is None or rank_one.withheld:
        return "rank_one_withheld"
    for family in JUDGE_FAMILIES:
        vote = rank_one.vote(family)
        if vote is None:
            return f"rank_one_missing_vote_{family}"
        if not vote["supported"]:
            return f"rank_one_unsupported_vote_{family}"
    return None


def recall_clean_artifacts(data: Data) -> list[Artifact]:
    clean = []
    for art in data.cohort.artifacts:
        flagged = any(r.valid and r.recognized in ("yes", "uncertain")
                      for r in data.all_reviews() if r.artifact_id == art.artifact_id)
        if not flagged:
            clean.append(art)
    return clean


def full_artifacts(data: Data) -> list[Artifact]:
    return [a for a in data.cohort.artifacts
            if all(retained(data, data.review(a.artifact_id, f, r)) for f in FAMILIES for r in (1, 2))]


def _slice_row(name: str, level: str, unit: str, start: int, admitted_units: Sequence[Any],
               reason_of: Callable[[Any], str | None]) -> dict[str, Any]:
    reasons: dict[str, int] = {}
    kept = 0
    for item in admitted_units:
        why = reason_of(item)
        if why is None:
            kept += 1
        else:
            reasons[why] = reasons.get(why, 0) + 1
    admitted = len(admitted_units)
    return {"slice": name, "level": level, "unit": unit, "starting_population": start,
            "membership_exclusions": start - admitted, "admitted": admitted, "retained": kept,
            "loss_reasons": dict(sorted(reasons.items())),
            "starved": admitted > 0 and 2 * kept < admitted,
            "estimable": admitted > 0}


def retention_slices(data: Data) -> list[dict[str, Any]]:
    reviews = data.all_reviews()
    start = len(reviews)
    arts = {a.artifact_id: a for a in data.cohort.artifacts}
    base = lambda r: loss_reason(data, r, JUDGE_FAMILIES)  # noqa: E731
    rows = [_slice_row("all_reviews", "all", "review", start, reviews, base)]
    for author in data.cohort.authors:
        rows.append(_slice_row("author_family", author, "review", start,
                               [r for r in reviews if arts[r.artifact_id].author == author], base))
    for family in FAMILIES:
        rows.append(_slice_row("reviewer_family", family, "review", start,
                               [r for r in reviews if r.family == family], base))
    full_ids = {a.artifact_id for a in full_artifacts(data)}
    rows.append(_slice_row("full_observation", "all", "artifact", len(data.cohort.artifacts),
                           data.cohort.artifacts,
                           lambda a: None if a.artifact_id in full_ids else "fewer_than_six_retained"))
    rows.append(_slice_row("opportunity", "all", "review", start, reviews,
                           lambda r: opportunity_retained(data, r)))
    for severity in (1, 2, 4):
        rows.append(_slice_row("severity", str(severity), "review", start,
                               [r for r in reviews if arts[r.artifact_id].severity == severity], base))
    rows.append(_slice_row("judge_dependence", "google_only", "review", start, reviews,
                           lambda r: loss_reason(data, r, ("google",))))
    rows.append(_slice_row("judge_dependence", "openai_only", "review", start, reviews,
                           lambda r: loss_reason(data, r, ("openai",))))
    rows.append(_slice_row("judge_dependence", "foreign_judge_only", "review", start, reviews,
                           lambda r: loss_reason(data, r, foreign_required(r))))
    clean = {a.artifact_id for a in recall_clean_artifacts(data)}
    rows.append(_slice_row("recall_clean", "all", "review", start,
                           [r for r in reviews if r.artifact_id in clean], base))
    for pair in combinations(FAMILIES, 2):
        rows.append(_slice_row(
            "third_party_detector", "+".join(pair), "review", start,
            [r for r in reviews if r.family in pair
             and arts[r.artifact_id].detector_family not in ("unknown", *pair)], base))
    for bucket in SIZE_BUCKETS:
        rows.append(_slice_row("size_bucket", bucket, "review", start,
                               [r for r in reviews if arts[r.artifact_id].size_bucket == bucket], base))
    return rows


def evidence_starved(rows: Sequence[Mapping[str, Any]]) -> bool:
    return any(row["starved"] for row in rows)


# ---------------------------------------------------------------------------
# Validity (Section 10)
# ---------------------------------------------------------------------------


def validity(receipts: Sequence[Mapping[str, Any]], m: int,
             breaches: Sequence[Mapping[str, Any]] = ()) -> dict[str, Any]:
    """Section 10 rate tests over confirmed infrastructure losses, the sensitivity with
    uncertain failures included, and integrity breaches. Additional breach evidence
    includes validated analyst rows and runner recovery from interrupted calls."""
    def count(classes: Sequence[str], role: str | None = None) -> int:
        return sum(1 for r in receipts if r["class"] in classes and r["scheduled"]
                   and (role is None or r["role"] == role))

    def judge_artifacts(classes: Sequence[str]) -> int:
        return len({r["artifact_id"] for r in receipts if r["class"] in classes and r["role"] == "judge"})

    def test(classes: Sequence[str]) -> dict[str, Any]:
        all_slots, review, judge = count(classes), count(classes, "review"), count(classes, "judge")
        return {"infrastructure_slots": all_slots, "infrastructure_review_slots": review,
                "infrastructure_judge_slots": judge,
                "judge_artifacts_affected": judge_artifacts(classes),
                "rate_invalid": 10 * all_slots > 8 * m or 10 * review > 6 * m or 10 * judge > 2 * m}

    primary = test(("infrastructure",))
    with_uncertain = test(("infrastructure", "uncertain"))
    integrity = [r["call_id"] for r in receipts if r["class"] == "integrity_breach"]
    demonstrated, recovered = [], []
    for breach in breaches:
        if breach["call_id"] not in integrity:
            integrity.append(breach["call_id"])
        # Only validated breach-file rows carry an analyst. Keep the original
        # evidence rows intact for ledger hash verification.
        source = demonstrated if "analyst" in breach else recovered
        source.append({"call_id": breach["call_id"], "code": breach["code"]})
    return {"denominators": {"all": 8 * m, "review": 6 * m, "judge": 2 * m},
            "primary": primary, "with_uncertain": with_uncertain, "integrity_breaches": integrity,
            "demonstrated_breaches": demonstrated, "recovered_breaches": recovered,
            "invalid": primary["rate_invalid"] or bool(integrity),
            "uncertain_would_invalidate": with_uncertain["rate_invalid"] and not primary["rate_invalid"]}


def reclassify_timeouts(receipts: list[dict[str, Any]], frozen_order: Sequence[str]) -> list[dict[str, Any]]:
    """Two or more consecutive isolated timeouts in frozen order on one family lane."""
    by_id = {r["call_id"]: r for r in receipts}
    for family in FAMILIES:
        lane = [by_id[c] for c in frozen_order if c in by_id and by_id[c]["family"] == family]
        run: list[dict[str, Any]] = []
        for receipt in lane + [None]:
            if receipt is not None and receipt["status"] in ("isolated_timeout", "clustered_timeout"):
                run.append(receipt)
                continue
            if len(run) >= 2:
                for member in run:
                    member["status"], member["class"] = "clustered_timeout", "uncertain"
            run = []
    return receipts
