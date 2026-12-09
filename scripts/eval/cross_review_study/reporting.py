"""Result computation and the raw report (Sections 8, 9, 10 and 11).

The raw report opens with status flags, UNREVIEWED, the registered confounds
and attrition tables before any performance estimate.
"""

from __future__ import annotations

from itertools import combinations
from pathlib import Path
from typing import Any, Mapping, Sequence

from scripts.eval.cross_review_study import analysis as an
from scripts.eval.cross_review_study.core import (
    FAMILIES,
    PROTOCOL_RELPATH,
    SIZE_BUCKETS,
    SpecGap,
    StudyError,
)

ROUTING_HOSTS = ("claude:host-adapter", "codex:host-adapter", "antigravity:host-adapter")
_CONFOUNDS_START = "A reviewer who submits more findings"
_CONFOUNDS_END = "Attrition is the first numerical result."


def registered_confounds(repo_root: Path) -> str:
    """Section 1's confound paragraph, read from the registered file."""
    text = (repo_root / PROTOCOL_RELPATH).read_text(encoding="utf-8")
    start = text.index(_CONFOUNDS_START)
    end = text.index(_CONFOUNDS_END, start) + len(_CONFOUNDS_END)
    return text[start:end]


# ---------------------------------------------------------------------------
# Secondary readings
# ---------------------------------------------------------------------------


def matrices(data: an.Data) -> list[dict[str, Any]]:
    out = []
    variants = {"primary": an.y_primary, "google_judge": an.y_judge("google"),
                "openai_judge": an.y_judge("openai")}
    for name, value in variants.items():
        cells = []
        for author in FAMILIES:
            arts = [a for a in data.cohort.artifacts if a.author == author]
            for reviewer in FAMILIES:
                values = [an.p_value(data, a.artifact_id, reviewer, value) for a in arts]
                cell = an.summary(values)
                cells.append({"author": author, "reviewer": reviewer, **cell,
                              "available": bool(values)})
        out.append({"matrix": name, "unit": "artifact", "cells": cells})
    perf = []
    for reviewer in FAMILIES:
        for status in ("same", "foreign"):
            arts = [a for a in data.cohort.artifacts
                    if (a.author == reviewer) == (status == "same")]
            values = [an.p_value(data, a.artifact_id, reviewer, an.y_primary) for a in arts]
            perf.append({"reviewer": reviewer, "authorship": status, **an.summary(values),
                         "available": bool(values)})
    out.append({"matrix": "reviewer_same_vs_foreign", "unit": "artifact", "cells": perf})
    return out


def opportunity_counts(data: an.Data) -> list[dict[str, Any]]:
    rows = []
    for family in FAMILIES:
        reviews = [r for r in data.all_reviews() if r.family == family]
        valid = [r for r in reviews if r.valid]
        slots = sum(len(r.slots) for r in valid)
        rows.append({"reviewer": family, "scheduled": len(reviews), "valid": len(valid),
                     "occupied_slots": slots,
                     "findings_per_scheduled": slots / len(reviews) if reviews else None,
                     "findings_per_valid": slots / len(valid) if valid else None})
    return rows


def severity_hits(data: an.Data) -> list[dict[str, Any]]:
    arts = {a.artifact_id: a for a in data.cohort.artifacts}
    rows = []
    for severity in (1, 2, 4):
        for family in FAMILIES:
            reviews = [r for r in data.all_reviews()
                       if r.family == family and arts[r.artifact_id].severity == severity]
            hits = sum(an.y_primary(r) for r in reviews)
            rows.append({"severity": severity, "reviewer": family, "scheduled": len(reviews),
                         "hits": int(hits)})
    return rows


RESOLVED = ("key", "new", "false_positive")


def false_claims(data: an.Data) -> list[dict[str, Any]]:
    arts = {a.artifact_id: a for a in data.cohort.artifacts}
    rows = []
    for family in FAMILIES:
        for status in ("same", "foreign"):
            reviews = [r for r in data.all_reviews() if r.family == family
                       and (arts[r.artifact_id].author == family) == (status == "same")]
            slots = [s for r in reviews if r.valid for s in r.slots]
            confirmed = sum(1 for s in slots if s.combined == "false_positive")
            resolved = sum(1 for s in slots if s.combined in RESOLVED)
            unresolved = len(slots) - resolved
            new = sum(1 for s in slots if s.combined == "new")
            submitted = len(slots)
            rows.append({
                "reviewer": family, "authorship": status, "assignments": len(reviews),
                "submitted_slots": submitted, "resolved_slots": resolved,
                "unresolved_slots": unresolved, "confirmed_false": confirmed,
                "supported_new": new,
                "per_assignment": confirmed / len(reviews) if reviews else None,
                "per_submitted_slot": confirmed / submitted if submitted else None,
                "per_resolved_slot": confirmed / resolved if resolved else None,
                "submitted_bound_low": confirmed / submitted if submitted else None,
                "submitted_bound_high": (confirmed + unresolved) / submitted if submitted else None,
            })
    return rows


def repeat_pairs(data: an.Data) -> list[dict[str, Any]]:
    rows = []
    for art in data.cohort.artifacts:
        for family in FAMILIES:
            r1, r2 = data.review(art.artifact_id, family, 1), data.review(art.artifact_id, family, 2)
            rows.append({"artifact_id": art.artifact_id, "reviewer": family,
                         "y1": an.y_primary(r1), "y2": an.y_primary(r2),
                         "findings1": len(r1.slots) if r1.valid else None,
                         "findings2": len(r2.slots) if r2.valid else None,
                         "fully_observed": an.retained(data, r1) and an.retained(data, r2)})
    summary = []
    for family in FAMILIES:
        for scope in ("all", "fully_observed"):
            pairs = [r for r in rows if r["reviewer"] == family
                     and (scope == "all" or r["fully_observed"])]
            discordant = [1.0 if p["y1"] != p["y2"] else 0.0 for p in pairs]
            variance = [(p["y1"] - p["y2"]) ** 2 / 2 for p in pairs]
            summary.append({"reviewer": family, "scope": scope, "pairs": len(pairs),
                            "discordant_fraction": an.summary(discordant),
                            "within_pair_variance": an.summary(variance)})
    return rows + [{"summary": s} for s in summary]


def judge_agreement(data: an.Data) -> list[dict[str, Any]]:
    table: dict[tuple[str, str], int] = {}

    def label(vote: Mapping[str, Any] | None) -> str:
        if vote is None:
            return "missing"
        return vote["label"] if vote["supported"] else f"unsupported:{vote['label']}"

    by_family: dict[tuple[str, str, str], int] = {}
    for review in data.all_reviews():
        for slot in review.slots:
            if slot.withheld:
                key = ("withheld", "withheld")
            else:
                key = (label(slot.google), label(slot.openai))
            table[key] = table.get(key, 0) + 1
            if slot.combined == "split":
                direction = f"{slot.google['label']}|{slot.openai['label']}"
                k = (review.family, "split", direction)
                by_family[k] = by_family.get(k, 0) + 1
    rows = [{"google": g, "openai": o, "count": c} for (g, o), c in sorted(table.items())]
    rows += [{"reviewer": f, "disagreement": d, "count": c}
             for (f, _, d), c in sorted(by_family.items())]
    return rows


def recall_rows(data: an.Data) -> tuple[list[an.Estimate], list[dict[str, Any]]]:
    clean = an.recall_clean_artifacts(data)
    estimates = [an.contrast(data, "recall_clean", "foreign_minus_same", clean, an.y_primary)]
    absent = sum(1 for r in data.all_reviews() if r.recognized is None)
    notes = [{"recognition_absent": absent,
              "recognition_flagged_artifacts": len(data.cohort.artifacts) - len(clean)}]
    for x, y in combinations(FAMILIES, 2):
        arts = [a for a in data.cohort.artifacts
                if a.detector_family not in ("unknown", x, y) and a.author in (x, y)]
        shown = [{"artifact_id": a.artifact_id, "author": a.author,
                  x: an.p_value(data, a.artifact_id, x, an.y_primary),
                  y: an.p_value(data, a.artifact_id, y, an.y_primary)} for a in arts]
        missing = [f for f in (x, y) if not any(a.author == f for a in arts)]

        def diff(art: an.Artifact, x=x, y=y) -> float:
            other = y if art.author == x else x
            return an.artifact_difference(data, art, an.y_primary, foreign=[other], same=art.author)

        est = an.contrast(data, "third_party_detector", f"reciprocal:{x}+{y}", arts, an.y_primary,
                          required=[x, y], diff=diff)
        estimates.append(est)
        notes.append({"pair": f"{x}+{y}", "artifacts": shown, "missing_directions": missing})
    return estimates, notes


def size_table(data: an.Data) -> list[dict[str, Any]]:
    return [{"artifact_id": a.artifact_id, "author": a.author, "size_bucket": a.size_bucket,
             **a.sizes} for a in data.cohort.artifacts]


# ---------------------------------------------------------------------------
# Routing (Section 9)
# ---------------------------------------------------------------------------


def routing_missing() -> list[dict[str, Any]]:
    return [{"requested_host": host, "status": "unavailable", "numerators": None,
             "denominators": None, "reason": "historical routing export unavailable"}
            for host in ROUTING_HOSTS]


def routing_from_export(directory: Path, frozen: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    from scripts.eval.cross_review_study.core import verify_inventory

    if not frozen:
        raise StudyError("no frozen routing inventory to verify the export against", path=directory)
    verify_inventory(directory, frozen)
    raise SpecGap("Section 9, routing properties",
                  "the export's fields object has no registered names for requested host, served "
                  "host, model declaration and report, requester binding, terminal state, decision "
                  "and rationale, and no rule names which input is the independently retained "
                  "source that makes a property verified")


# ---------------------------------------------------------------------------
# Result assembly
# ---------------------------------------------------------------------------


def attrition(receipts: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    table: dict[tuple[str, str, str, str], int] = {}
    for r in receipts:
        key = (r["role"], r["family"], r["status"], r["class"])
        table[key] = table.get(key, 0) + 1
    return [{"role": k[0], "family": k[1], "status": k[2], "class": k[3], "count": v}
            for k, v in sorted(table.items())]


def compute_result(data: an.Data, receipts: list[dict[str, Any]], frozen_order: Sequence[str],
                   *, routing: list[dict[str, Any]], usage: dict[str, Any],
                   deviations: list[str]) -> dict[str, Any]:
    receipts = an.reclassify_timeouts([dict(r) for r in receipts], frozen_order)
    validity = an.validity(receipts, data.cohort.m)
    retention = an.retention_slices(data)
    starved = an.evidence_starved(retention)
    arts = data.cohort.artifacts
    contrasts = [an.contrast(data, "all_reviews", "foreign_minus_same", arts, an.y_primary)]
    contrasts.append(an.contrast(data, "opportunity", "foreign_minus_same_rank_one", arts,
                                 an.y_rank_one))
    contrasts.append(an.contrast(data, "severity", "foreign_minus_same_severity_weighted", arts,
                                 an.y_primary, weight=an.severity_weight))
    for name, value in (("google_only", an.y_judge("google")), ("openai_only", an.y_judge("openai")),
                        ("foreign_judge_only", an.y_foreign_judge)):
        contrasts.append(an.contrast(data, "judge_dependence", f"foreign_minus_same:{name}", arts, value))
    full = an.full_artifacts(data)
    contrasts.append(an.contrast(data, "full_observation", "foreign_minus_same_complete_case", full,
                                 an.y_primary))
    lower, upper = an.bound_contrasts(data, arts)
    recall_est, recall_notes = recall_rows(data)
    contrasts += recall_est
    for bucket in SIZE_BUCKETS:
        contrasts.append(an.contrast(data, "size_bucket", f"foreign_minus_same:{bucket}",
                                     [a for a in arts if a.size_bucket == bucket], an.y_primary))
    primary = contrasts[0]
    status = "evidence_starved" if starved else "invalid" if validity["invalid"] else "completed"
    return {
        "version": 0, "status": status, "invalid": validity["invalid"], "evidence_starved": starved,
        "uncertain_would_invalidate": validity["uncertain_would_invalidate"],
        "attrition": attrition(receipts), "retention": retention,
        "artifact_values": [{"artifact_id": k, "difference": v}
                            for k, v in sorted(primary.artifact_values.items())],
        "matrices": matrices(data), "contrasts": [c.row() for c in contrasts],
        "false_claims": false_claims(data), "repeat_pairs": repeat_pairs(data),
        "judge_agreement": judge_agreement(data),
        "sensitivity": [lower.row(), upper.row(), {"opportunity": opportunity_counts(data)},
                        {"severity_hits": severity_hits(data)}, {"recall": recall_notes},
                        {"size": size_table(data)}, {"validity": validity}],
        "routing": routing, "usage": usage, "deviations": deviations,
    }


def exit_code(result: Mapping[str, Any]) -> int:
    if result["evidence_starved"]:
        return 3
    if result["invalid"]:
        return 2
    return 0


# ---------------------------------------------------------------------------
# Markdown
# ---------------------------------------------------------------------------


def _fmt(value: Any) -> str:
    if value is None:
        return "n/a"
    if isinstance(value, float):
        return f"{value:.4f}"
    return str(value)


def render_markdown(result: Mapping[str, Any], confounds: str) -> str:
    lines: list[str] = []
    if result["evidence_starved"]:
        lines.append("**EVIDENCE STARVED**")
        lines.append("")
    if result["invalid"]:
        lines.append("**INVALID**")
        lines.append("")
    lines += ["**UNREVIEWED**", "", "# Cross-vendor review study v0: raw report", "",
              "Mechanical output of `scripts/eval/run_cross_review_study.py report`. Times are UTC. "
              "No verdict is stated here; a verdict needs the operator's sign-off.", "",
              "## Confounds", "", confounds, "", "## Attrition", "",
              "| Role | Family | Status | Class | Count |", "|---|---|---|---|---:|"]
    for row in result["attrition"]:
        lines.append(f"| {row['role']} | {row['family']} | {row['status']} | {row['class']} | {row['count']} |")
    lines += ["", "## Retention", "",
              "| Slice | Level | Unit | Starting | Excluded | Admitted | Retained | Starved | Loss reasons |",
              "|---|---|---|---:|---:|---:|---:|---|---|"]
    for row in result["retention"]:
        reasons = ", ".join(f"{k}: {v}" for k, v in row["loss_reasons"].items()) or "none"
        lines.append(f"| {row['slice']} | {row['level']} | {row['unit']} | {row['starting_population']} | "
                     f"{row['membership_exclusions']} | {row['admitted']} | {row['retained']} | "
                     f"{'yes' if row['starved'] else 'no'} | {reasons} |")
    validity = next(s["validity"] for s in result["sensitivity"] if isinstance(s, dict) and "validity" in s)
    lines += ["", "## Validity", "",
              f"Denominators: all {validity['denominators']['all']}, review {validity['denominators']['review']}, "
              f"judge {validity['denominators']['judge']}.",
              f"Infrastructure slots: {validity['primary']['infrastructure_slots']} "
              f"(review {validity['primary']['infrastructure_review_slots']}, judge "
              f"{validity['primary']['infrastructure_judge_slots']} on "
              f"{validity['primary']['judge_artifacts_affected']} artifacts).",
              f"Integrity breaches: {len(validity['integrity_breaches'])}.",
              f"INVALID: {'yes' if result['invalid'] else 'no'}. With uncertain failures included: "
              f"{'invalid' if validity['with_uncertain']['rate_invalid'] else 'not invalid'}.", ""]
    lines += ["## Estimates", ""]
    if result["invalid"]:
        lines += ["The cohort is INVALID. The mechanical scores below are invalid.", ""]
    lines += ["| Slice | Measure | n | Median | Estimate | Lower | Upper | Interval | Direction | Note |",
              "|---|---|---:|---:|---:|---:|---:|---|---|---|"]
    for row in result["contrasts"] + [s for s in result["sensitivity"] if "measure" in s]:
        lines.append(f"| {row['slice']} | {row['measure']} | {row['n']} | {_fmt(row['median'])} | "
                     f"{_fmt(row['estimate'])} | {_fmt(row['lower'])} | {_fmt(row['upper'])} | "
                     f"{row['interval_kind']} | {row['direction'] or 'n/a'} | {row['reason'] or ''} |")
    lines += ["", "Per-artifact paired differences (primary):", ""]
    for row in result["artifact_values"]:
        lines.append(f"- {row['artifact_id']}: {_fmt(row['difference'])}")
    lines += ["", "## Author-by-reviewer matrices", ""]
    for matrix in result["matrices"]:
        lines.append(f"### {matrix['matrix']}")
        lines.append("")
        for cell in matrix["cells"]:
            label = " ".join(f"{k}={cell[k]}" for k in ("author", "reviewer", "authorship") if k in cell)
            lines.append(f"- {label}: mean {_fmt(cell['mean'])}, n {cell['n']}, median {_fmt(cell['median'])}"
                         + ("" if cell["available"] else " (unavailable)"))
        lines.append("")
    lines += ["## Routing", ""]
    for row in result["routing"]:
        lines.append(f"- {row['requested_host']}: {row['status']} ({row.get('reason', '')})")
    if result["deviations"]:
        lines += ["", "## Deviations", ""] + [f"- {d}" for d in result["deviations"]]
    return "\n".join(lines) + "\n"
