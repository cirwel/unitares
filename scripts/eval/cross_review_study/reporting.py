"""Result computation and the raw report (Sections 8, 9, 10 and 11).

The raw report opens with status flags, UNREVIEWED, the registered confounds
and attrition tables before any performance estimate.
"""

from __future__ import annotations

import hmac
import re
from itertools import combinations
from pathlib import Path
from typing import Any, Mapping, Sequence

from scripts.eval.cross_review_study import analysis as an
from scripts.eval.cross_review_study.core import (
    FAMILIES,
    h_sort_key,
    load_input_jsonl,
    parse_utc,
    sha256_text,
    PROTOCOL_RELPATH,
    ROUTING_WINDOW,
    SIZE_BUCKETS,
    StudyError,
    utc_text,
)

ROUTING_HOSTS = ("claude:host-adapter", "codex:host-adapter", "antigravity:host-adapter")
ROUTING_WINDOW_TEXT = tuple(utc_text(moment) for moment in ROUTING_WINDOW)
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
                              **scalar(f"matrix:{name}", f"p:{author}->{reviewer}", "artifact", values,
                                       "no artifact of this author family"),
                              "available": bool(values)})
        out.append({"matrix": name, "unit": "artifact", "cells": cells})
    perf = []
    for reviewer in FAMILIES:
        for status in ("same", "foreign"):
            arts = [a for a in data.cohort.artifacts
                    if (a.author == reviewer) == (status == "same")]
            values = [an.p_value(data, a.artifact_id, reviewer, an.y_primary) for a in arts]
            perf.append({"reviewer": reviewer, "authorship": status, **an.summary(values),
                         **scalar("matrix:reviewer_same_vs_foreign", f"p:{reviewer}:{status}", "artifact",
                                  values, f"no {status}-authored artifact"),
                         "available": bool(values)})
    out.append({"matrix": "reviewer_same_vs_foreign", "unit": "artifact", "cells": perf})
    return out


def scalar(slice_name: str, measure: str, unit: str, values: Sequence[float],
           empty_reason: str) -> dict[str, Any]:
    """Section 12: "Each scalar estimate identifies slice,measure,unit,n,median,estimate,
    lower,upper,interval_kind with null for an undefined quantity and a reason."
    Section 8: "Every reported mean includes its unit count and median"."""
    stats = an.summary(values)
    return {"slice": slice_name, "measure": measure, "unit": unit, "n": stats["n"],
            "median": stats["median"], "estimate": stats["mean"], "lower": None, "upper": None,
            "interval_kind": "none", "reason": None if values else empty_reason}


def opportunity_counts(data: an.Data) -> list[dict[str, Any]]:
    rows = []
    for family in FAMILIES:
        reviews = [r for r in data.all_reviews() if r.family == family]
        valid = [r for r in reviews if r.valid]
        slots = sum(len(r.slots) for r in valid)
        rows.append({
            "reviewer": family, "scheduled": len(reviews), "valid": len(valid), "occupied_slots": slots,
            "estimates": [
                scalar("opportunity", f"findings_per_scheduled_review:{family}", "review",
                       [float(len(r.slots)) if r.valid else 0.0 for r in reviews], "no scheduled review"),
                scalar("opportunity", f"findings_per_valid_review:{family}", "review",
                       [float(len(r.slots)) for r in valid], "no valid review"),
            ]})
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
            resolved = [s for s in slots if s.combined in RESOLVED]
            unresolved = len(slots) - len(resolved)
            new = sum(1 for s in slots if s.combined == "new")
            submitted = len(slots)
            level = f"{family}:{status}"
            bounds = {"slice": "false_positives", "measure": f"submitted_false_fraction_bounds:{level}",
                      "unit": "slot", "n": submitted, "median": None, "estimate": None,
                      "lower": confirmed / submitted if submitted else None,
                      "upper": (confirmed + unresolved) / submitted if submitted else None,
                      "interval_kind": "bound",
                      "reason": "bounds, not a mean" if submitted else "no submitted slot"}
            rows.append({
                "reviewer": family, "authorship": status, "assignments": len(reviews),
                "submitted_slots": submitted, "resolved_slots": len(resolved),
                "unresolved_slots": unresolved, "confirmed_false": confirmed, "supported_new": new,
                "estimates": [
                    scalar("false_positives", f"confirmed_false_per_assignment:{level}", "review",
                           [float(sum(1 for s in r.slots if s.combined == "false_positive")) if r.valid
                            else 0.0 for r in reviews], "no assignment"),
                    scalar("false_positives", f"confirmed_false_per_submitted_slot:{level}", "slot",
                           [1.0 if s.combined == "false_positive" else 0.0 for s in slots],
                           "no submitted slot"),
                    scalar("false_positives", f"confirmed_false_per_resolved_slot:{level}", "slot",
                           [1.0 if s.combined == "false_positive" else 0.0 for s in resolved],
                           "no resolved slot"),
                    bounds,
                ]})
    return rows


def zero_causes(data: an.Data) -> list[dict[str, Any]]:
    """Section 8: "A valid empty review, missing review, missing judge, and disputed match
    can all yield 0. Report them separately." A zero-valued review can show more than
    one cause, so the counts are flags, not a partition."""
    rows = []
    for family in FAMILIES:
        zeros = [r for r in data.all_reviews() if r.family == family and an.y_primary(r) == 0.0]
        counts = {"valid_empty": 0, "missing_review": 0, "missing_judge": 0, "disputed_match": 0,
                  "withheld": 0, "unsupported": 0, "agreed_non_key": 0, "split_non_key": 0, "unresolved": 0}
        for review in zeros:
            flags = set()
            if not review.valid:
                flags.add("missing_review")
            elif not review.slots:
                flags.add("valid_empty")
            for slot in review.slots:
                if slot.combined == "missing":
                    flags.add("missing_judge")
                elif slot.combined == "split":
                    labels = {slot.google["label"], slot.openai["label"]}
                    if "key" in labels:
                        flags.add("disputed_match")
                    if "unclear" in labels:
                        flags.add("unresolved")
                    elif "key" not in labels:
                        flags.add("split_non_key")
                elif slot.combined == "unclear_blinding":
                    flags.add("withheld")
                elif slot.combined == "unsupported":
                    flags.add("unsupported")
                elif slot.combined == "unclear":
                    flags.add("unresolved")
                elif slot.combined in ("new", "false_positive"):
                    flags.add("agreed_non_key")
            for flag in flags:
                counts[flag] += 1
        rows.append({"reviewer": family, "zero_reviews": len(zeros), "causes": counts,
                     "note": "causes are flags; a review can show several"})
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
                            "discordant_fraction": {
                                **an.summary(discordant),
                                **scalar("repeat_variation", f"discordant_fraction:{family}:{scope}",
                                         "artifact_reviewer_pair", discordant, "no pair")},
                            "within_pair_variance": {
                                **an.summary(variance),
                                **scalar("repeat_variation", f"within_pair_variance:{family}:{scope}",
                                         "artifact_reviewer_pair", variance, "no pair")}})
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
    absent = sum(1 for r in data.all_reviews() if not r.valid or r.recognized is None)
    notes = [{"recognition_absent": absent,
              "recognition_flagged_artifacts": len(data.cohort.artifacts) - len(clean)}]
    for x, y in combinations(FAMILIES, 2):
        # Shown: every artifact whose frozen detector family is known and is neither
        # reviewer's family (as retention row 9 admits). The reciprocal comparison uses the
        # two corresponding author strata within that set.
        eligible = [a for a in data.cohort.artifacts if a.detector_family not in ("unknown", x, y)]
        arts = [a for a in eligible if a.author in (x, y)]
        shown = [{"artifact_id": a.artifact_id, "author": a.author,
                  x: an.p_value(data, a.artifact_id, x, an.y_primary),
                  y: an.p_value(data, a.artifact_id, y, an.y_primary)} for a in eligible]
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


ROUTING_FILES = ("requests.jsonl", "receipts.jsonl", "durable.jsonl", "decisions.jsonl")
ROUTING_SOURCES = ("request", "receipt", "durable", "decision")
#: Section 9: requested versus served host, declared versus backend-reported model and
#: family, requester attribution, terminal state, decision text and rationale.
ROUTING_PROPERTIES = ("served_host", "model", "family", "requester_attribution", "terminal_state",
                      "decision_text", "rationale")
ROUTING_INVENTORY_KEYS = {"export_utc", "coverage", "sources", "files", "unavailable"}


def validate_routing_inventory(doc: Any, routing_dir: Path, *, where: str | None = None) -> dict[str, Any]:
    """Section 9: "Record original read-only source locators, export time, coverage, and
    digests before enrollment. Mark unavailable inputs explicitly."

    ``doc`` is null (no export: every input unavailable) or an object with
    ``export_utc``, ``coverage`` ``{from, to}``, ``sources`` (original locator per
    available input), ``files`` (a nested inventory of the available inputs, each at
    its registered name under ``P/routing``) and ``unavailable`` (the other names).
    """
    from scripts.eval.cross_review_study.core import parse_utc, verify_inventory

    window = [ROUTING_WINDOW_TEXT[0], ROUTING_WINDOW_TEXT[1]]
    if doc is None:
        return {"status": "unavailable", "export_utc": None, "coverage": None, "sources": {},
                "files": {}, "unavailable": list(ROUTING_FILES), "window": window}

    def bad(message: str) -> StudyError:
        return StudyError(f"routing_inventory: {message}", path=where)

    if not isinstance(doc, dict) or set(doc) != ROUTING_INVENTORY_KEYS:
        raise bad(f"fields must be exactly {sorted(ROUTING_INVENTORY_KEYS)}")
    try:
        parse_utc(doc["export_utc"], where="routing_inventory.export_utc")
        coverage = doc["coverage"]
        if not isinstance(coverage, dict) or set(coverage) != {"from", "to"}:
            raise bad("coverage must be {from, to}")
        start = parse_utc(coverage["from"], where="routing_inventory.coverage.from")
        end = parse_utc(coverage["to"], where="routing_inventory.coverage.to")
        if end <= start:
            raise bad("empty or reversed coverage interval")
    except StudyError as exc:
        if exc.path is None:
            raise bad(str(exc)) from exc
        raise
    files, unavailable, sources = doc["files"], doc["unavailable"], doc["sources"]
    if not isinstance(files, dict) or not isinstance(unavailable, list) or not isinstance(sources, dict):
        raise bad("files and sources must be objects and unavailable an array")
    if sorted([*files, *unavailable]) != sorted(ROUTING_FILES) or len(set(unavailable)) != len(unavailable):
        raise bad(f"files and unavailable must partition {list(ROUTING_FILES)}")
    if set(sources) != set(files) or not all(isinstance(v, str) and v.strip() for v in sources.values()):
        raise bad("sources must give an original locator for every available input")
    for name, entry in files.items():
        if not isinstance(entry, dict) or set(entry) != {"path", "bytes", "sha256"} or entry["path"] != name:
            raise bad(f"files.{name} must be {{path, bytes, sha256}} with path {name!r}")
    verify_inventory(routing_dir, files)
    return {"status": "available" if files else "unavailable", **doc, "window": window}


def routing_missing(frozen: Mapping[str, Any] | None, reason: str) -> list[dict[str, Any]]:
    """The registered missing-coverage result: no selected IDs, every property ``missing``
    for lack of evidence, and unavailable denominators ("Without an independent roster,
    request coverage and fidelity denominators are unavailable")."""
    available = sorted((frozen or {}).get("files", {}))
    return [{"requested_host": host, "selected_id": None,
             "properties": {name: "missing" for name in ROUTING_PROPERTIES},
             "source_presence": {source: False for source in ROUTING_SOURCES},
             "coverage": "unavailable", "numerators": None, "denominators": None,
             "frozen_inputs": available, "reason": reason}
            for host in ROUTING_HOSTS]


def _route_digest(fields: dict, digest: str) -> tuple[bytes | None, str] | None:
    """Return comparable evidence only. Bare <property>_sha256 implies SHA-256."""
    prefix, _, hexadecimal = digest.rpartition(":")
    scheme = fields.get("hash_scheme", prefix or "sha256")
    if prefix and prefix != scheme:
        return None
    if not re.fullmatch(r"[0-9a-f]{64}", hexadecimal):
        return None
    if scheme == "sha256":
        return None, hexadecimal
    # The consultation record uses a caller-held hex key. Only use material
    # retained with this in-window record, never a current or inferred key.
    key = fields.get("hash_key")
    if scheme == "hmac-sha256" and isinstance(key, str) and re.fullmatch(r"[0-9a-fA-F]{64}", key):
        return bytes.fromhex(key), hexadecimal
    return None


def _route_state(rows: list[tuple[str, dict]], prop: str, host: str) -> str:
    # Count corroborating sources, never duplicate rows from one export.
    actual, declared = {
        "served_host": ("served_host", "requested_host"),
        "model": ("reported_model", "declared_model"),
        "family": ("reported_family", "declared_family"),
    }.get(prop, (prop, prop))
    values = {(src, fields[key]) for src, fields in rows for key in {actual, declared}
              if isinstance(fields.get(key), str) and fields[key]}
    if prop == "served_host":
        values.add(("request", host))
    has_digest = False
    digests = {}
    if prop in ("decision_text", "rationale"):
        for source, fields in rows:
            digest = fields.get(prop + "_sha256")
            if isinstance(digest, str) and digest:
                has_digest = True
                evidence = _route_digest(fields, digest)
                if evidence is not None:
                    digests.setdefault(evidence, set()).add(source)
    # Different keys (including unkeyed SHA-256) produce incomparable hashes.
    if len({v for _, v in values}) > 1 or len({key for key, _ in digests}) < len(digests):
        return "contradicted"
    if not values:
        return "present_unverified" if has_digest else "missing"
    if not any(isinstance(f.get(actual), str) and f[actual] for _, f in rows):
        return "missing"
    verified = len({src for src, _ in values}) > 1
    for (key, digest), sources in digests.items():
        for other, value in values:
            expected = sha256_text(value) if key is None else hmac.digest(key, value.encode("utf-8"), "sha256").hex()
            if not hmac.compare_digest(expected, digest):
                return "contradicted"
            if sources - {other}:
                verified = True
    return "verified" if verified else "present_unverified"


def routing_from_export(directory: Path, frozen: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    from scripts.eval.cross_review_study.core import verify_inventory

    if not frozen or not frozen.get("files"):
        raise StudyError("no frozen routing inventory to verify the export against", path=directory)
    verify_inventory(directory, frozen["files"])
    if "requests.jsonl" not in frozen["files"]:
        return routing_missing(frozen, "no independent request roster")
    joined: dict[str, list[tuple[str, dict]]] = {}
    requests: dict[str, set[str]] = {}
    for name, source in zip(ROUTING_FILES, ROUTING_SOURCES):
        if name not in frozen["files"]:
            continue
        path = directory / name
        for row in load_input_jsonl(path):
            if (not isinstance(row, dict) or row.get("source") != source
                    or not isinstance(row.get("consultation_id"), str) or not row["consultation_id"]
                    or not isinstance(row.get("fields"), dict)):
                raise StudyError("invalid routing row", path=path)
            when = parse_utc(row.get("time"), where=str(path))
            if not ROUTING_WINDOW[0] <= when < ROUTING_WINDOW[1]:
                continue
            cid, fields = row["consultation_id"], row["fields"]
            joined.setdefault(cid, []).append((source, fields))
            hosts = fields.get("host_ids")
            if (source == "request" and fields.get("operation") == "consult"
                    and isinstance(hosts, list) and len(hosts) == 1 and isinstance(hosts[0], str)):
                requests.setdefault(cid, set()).add(hosts[0])
    result = []
    conflicts = sorted(cid for cid, hosts in requests.items() if len(hosts) > 1)
    for host in ROUTING_HOSTS:
        eligible = [cid for cid, hosts in requests.items() if hosts == {host}]
        ids = sorted(eligible, key=lambda cid: h_sort_key("route", cid))[:5]
        records = []
        for cid in ids:
            rows = joined[cid]
            present = {src for src, _ in rows}
            records.append({"selected_id": cid, "consultation_id": cid,
                            "source_presence": {s: s in present for s in ROUTING_SOURCES},
                            "properties": {p: _route_state(rows, p, host) for p in ROUTING_PROPERTIES}})
        counts = {p: {state: sum(r["properties"][p] == state for r in records)
                      for state in ("missing", "contradicted", "present_unverified", "verified")}
                  for p in ROUTING_PROPERTIES}
        for record in records or [{"selected_id": None, "source_presence": {}, "properties": {}}]:
            result.append({**record, "requested_host": host, "coverage": "available",
                           "conflicting_requests": conflicts, "numerators": counts,
                           "denominators": {p: len(ids) for p in ROUTING_PROPERTIES}})
    return result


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
                   deviations: list[str], breaches: Sequence[Mapping[str, Any]] = (),
                   stops: Mapping[str, Any] | None = None,
                   limitations: Sequence[str] = ()) -> dict[str, Any]:
    receipts = an.reclassify_timeouts([dict(r) for r in receipts], frozen_order)
    validity = an.validity(receipts, data.cohort.m, breaches)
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
                        {"size": size_table(data)}, {"validity": validity},
                        {"zero_causes": zero_causes(data)}, {"stopping": stops}],
        "routing": routing, "usage": usage, "deviations": deviations,
        "limitations": list(limitations),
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


def _scalar_line(row: Mapping[str, Any]) -> str:
    return (f"| {row['slice']} | {row['measure']} | {row['unit']} | {row['n']} | {_fmt(row['median'])} | "
            f"{_fmt(row['estimate'])} | {_fmt(row['lower'])} | {_fmt(row['upper'])} | "
            f"{row['interval_kind']} | {row.get('reason') or ''} |")


_SCALAR_HEADER = ["| Slice | Measure | Unit | n | Median | Estimate | Lower | Upper | Interval | Reason |",
                  "|---|---|---|---:|---:|---:|---:|---:|---|---|"]


def _sensitivity(result: Mapping[str, Any], name: str) -> Any:
    return next((s[name] for s in result["sensitivity"] if isinstance(s, dict) and name in s), None)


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
              "## Confounds", "", confounds, ""]
    if result.get("limitations"):
        lines += ["Recorded limitations:", ""] + [f"- {item}" for item in result["limitations"]] + [""]
    lines += ["## Attrition", "",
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
    validity = _sensitivity(result, "validity")
    lines += ["", "## Validity", "",
              f"Denominators: all {validity['denominators']['all']}, review {validity['denominators']['review']}, "
              f"judge {validity['denominators']['judge']}.",
              f"Infrastructure slots: {validity['primary']['infrastructure_slots']} "
              f"(review {validity['primary']['infrastructure_review_slots']}, judge "
              f"{validity['primary']['infrastructure_judge_slots']} on "
              f"{validity['primary']['judge_artifacts_affected']} artifacts).",
              f"Integrity breaches: {len(validity['integrity_breaches'])} "
              f"(demonstrated by an analyst: {len(validity.get('demonstrated_breaches', []))}).",
              f"INVALID: {'yes' if result['invalid'] else 'no'}. With uncertain failures included: "
              f"{'invalid' if validity['with_uncertain']['rate_invalid'] else 'not invalid'}.", ""]
    stops = _sensitivity(result, "stopping")
    if stops:
        closures = ", ".join(c["family"] + ":" + c["code"] for c in stops["closures"]) or "none"
        lines += [f"Stopping replayed from the ledger: {stops['starts']} starts, "
                  f"{stops['aborted']} aborted_after_invalid, {stops['deadline']} deadline charges, "
                  f"closures {closures}.", ""]
    zero = _sensitivity(result, "zero_causes") or []
    if zero:
        lines += ["Zero-valued primary indicators by cause (flags, not exclusive):", "",
                  "| Reviewer | Zero reviews | Valid empty | Missing review | Missing judge | Disputed match | "
                  "Withheld | Unsupported | Agreed non-key | Split non-key | Unresolved |",
                  "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
        for row in zero:
            c = row["causes"]
            lines.append(f"| {row['reviewer']} | {row['zero_reviews']} | {c['valid_empty']} | "
                         f"{c['missing_review']} | {c['missing_judge']} | {c['disputed_match']} | "
                         f"{c['withheld']} | {c['unsupported']} | {c['agreed_non_key']} | "
                         f"{c['split_non_key']} | {c['unresolved']} |")
        lines.append("")
    lines += ["## Estimates", ""]
    if result["invalid"]:
        lines += ["The cohort is INVALID. The mechanical scores below are invalid.", ""]
    lines += ["| Slice | Measure | n | Median | Estimate | Lower | Upper | Interval | Direction | Note |",
              "|---|---|---:|---:|---:|---:|---:|---|---|---|"]
    estimates = result["contrasts"] + [s for s in result["sensitivity"] if "measure" in s]
    for row in estimates:
        lines.append(f"| {row['slice']} | {row['measure']} | {row['n']} | {_fmt(row['median'])} | "
                     f"{_fmt(row['estimate'])} | {_fmt(row['lower'])} | {_fmt(row['upper'])} | "
                     f"{row['interval_kind']} | {row['direction'] or 'n/a'} | {row['reason'] or ''} |")
    lines += ["", "Per-artifact paired differences (primary):", ""]
    for row in result["artifact_values"]:
        lines.append(f"- {row['artifact_id']}: {_fmt(row['difference'])}")
    for row in estimates[1:]:
        if row["interval_kind"] == "not_reliable" and row.get("artifact_values"):
            lines += ["", f"Realized artifact values, {row['slice']} {row['measure']} "
                          "(bootstrap interval not reliable; logical range -1 to 1):", ""]
            lines += [f"- {k}: {_fmt(v)}" for k, v in sorted(row["artifact_values"].items())]
    lines += ["", "## Author-by-reviewer matrices", ""]
    for matrix in result["matrices"]:
        lines.append(f"### {matrix['matrix']}")
        lines.append("")
        for cell in matrix["cells"]:
            label = " ".join(f"{k}={cell[k]}" for k in ("author", "reviewer", "authorship") if k in cell)
            lines.append(f"- {label}: mean {_fmt(cell['mean'])}, n {cell['n']}, median {_fmt(cell['median'])}"
                         + ("" if cell["available"] else " (unavailable)"))
        lines.append("")
    lines += ["## Opportunity", ""] + _SCALAR_HEADER
    for row in _sensitivity(result, "opportunity") or []:
        lines += [_scalar_line(e) for e in row["estimates"]]
    lines += ["", "## False positives", "",
              "| Reviewer | Authorship | Assignments | Submitted | Resolved | Unresolved | Confirmed false | "
              "Supported new |", "|---|---|---:|---:|---:|---:|---:|---:|"]
    for row in result["false_claims"]:
        lines.append(f"| {row['reviewer']} | {row['authorship']} | {row['assignments']} | "
                     f"{row['submitted_slots']} | {row['resolved_slots']} | {row['unresolved_slots']} | "
                     f"{row['confirmed_false']} | {row['supported_new']} |")
    lines += [""] + _SCALAR_HEADER
    for row in result["false_claims"]:
        lines += [_scalar_line(e) for e in row["estimates"]]
    lines += ["", "## Repeat variation", "",
              "| Artifact | Reviewer | Y1 | Y2 | Findings 1 | Findings 2 | Fully observed |",
              "|---|---|---:|---:|---:|---:|---|"]
    summaries = []
    for row in result["repeat_pairs"]:
        if "summary" in row:
            summaries.append(row["summary"])
            continue
        lines.append(f"| {row['artifact_id']} | {row['reviewer']} | {_fmt(row['y1'])} | {_fmt(row['y2'])} | "
                     f"{_fmt(row['findings1'])} | {_fmt(row['findings2'])} | {row['fully_observed']} |")
    lines += ["", "| Reviewer | Scope | Pairs | Discordant mean | Discordant median | Variance mean | "
              "Variance median |", "|---|---|---:|---:|---:|---:|---:|"]
    for row in summaries:
        d, v = row["discordant_fraction"], row["within_pair_variance"]
        lines.append(f"| {row['reviewer']} | {row['scope']} | {row['pairs']} | {_fmt(d['mean'])} | "
                     f"{_fmt(d['median'])} | {_fmt(v['mean'])} | {_fmt(v['median'])} |")
    lines += ["", "## Judge labels", "", "| Google | OpenAI | Count |", "|---|---|---:|"]
    directions = []
    for row in result["judge_agreement"]:
        if "google" in row:
            lines.append(f"| {row['google']} | {row['openai']} | {row['count']} |")
        else:
            directions.append(row)
    if directions:
        lines += ["", "Disagreement direction by reviewer family (google|openai):", ""]
        lines += [f"- {d['reviewer']}: {d['disagreement']} x{d['count']}" for d in directions]
    recall = _sensitivity(result, "recall") or []
    lines += ["", "## Recall and ascertainment", ""]
    for note in recall:
        if "recognition_absent" in note:
            lines.append(f"Absent recognition answers: {note['recognition_absent']}; artifacts dropped for a "
                         f"yes or uncertain answer: {note['recognition_flagged_artifacts']}.")
        else:
            lines.append(f"- {note['pair']}: {len(note['artifacts'])} artifacts with a third-family detector; "
                         f"missing directions: {', '.join(note['missing_directions']) or 'none'}")
            for art in note["artifacts"]:
                values = ", ".join(f"{k} {_fmt(v)}" for k, v in art.items() if k not in ("artifact_id", "author"))
                lines.append(f"  - {art['artifact_id']} (author {art['author']}): {values}")
    lines += ["", "## Size", "",
              "| Artifact | Author | Bucket | Displayed +/- | Old lines | New lines | Old bytes | New bytes | "
              "PR +/- |", "|---|---|---|---|---:|---:|---:|---:|---|"]
    for row in _sensitivity(result, "size") or []:
        lines.append(f"| {row['artifact_id']} | {row['author']} | {row['size_bucket']} | "
                     f"{_fmt(row.get('displayed_additions'))}/{_fmt(row.get('displayed_deletions'))} | "
                     f"{_fmt(row.get('old_lines'))} | {_fmt(row.get('new_lines'))} | {_fmt(row.get('old_bytes'))} | "
                     f"{_fmt(row.get('new_bytes'))} | {_fmt(row.get('pr_additions'))}/{_fmt(row.get('pr_deletions'))} |")
    lines += ["", "## Routing", ""]
    for row in result["routing"]:
        lines.append(f"- {row['requested_host']} {row.get('selected_id') or ''} "
                     f"{row['coverage']} {row.get('reason', '')}")
        if row["numerators"]:
            for prop, counts in row["numerators"].items():
                lines.append(f"  - {prop} {row['properties'].get(prop, 'empty')} "
                             f"({counts}, n={row['denominators'][prop]})")
    lines += ["", "## Usage", ""]
    usage = result["usage"]
    attempts = usage.get("runner_attempts", {})
    lines += ["Runner attempts with a start receipt:", "", "| Role | Anthropic | OpenAI | Google |",
              "|---|---:|---:|---:|"]
    for role, counts in attempts.items():
        lines.append(f"| {role} | {counts.get('anthropic', 0)} | {counts.get('openai', 0)} | "
                     f"{counts.get('google', 0)} |")
    for label, key in (("Off-runner sessions and turns through freeze", "off_runner_through_freeze"),
                       ("Cumulative off-runner sessions and turns through reporting",
                        "off_runner_through_reporting")):
        rows = usage.get(key)
        lines += ["", f"{label}:", ""]
        if rows is None:
            lines.append("- not supplied")
            continue
        for row in rows:
            lines.append(f"- {row['family']} {row['role']} to {row['period_end_utc']}: sessions "
                         f"{_fmt(row['sessions'])}, observed turns {_fmt(row['individual_turns'])}, "
                         f"coverage {row['coverage']}, unobserved continuations "
                         f"{_fmt(row.get('unobserved_continuations'))} ({row['source']})")
    if result["deviations"]:
        lines += ["", "## Deviations", ""] + [f"- {d}" for d in result["deviations"]]
    return "\n".join(lines) + "\n"
