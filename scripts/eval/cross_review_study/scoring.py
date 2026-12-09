"""Schedule, blinding, duplicate collapse, judge ordering, vote support and combined states.

Section 7 and Section 12 ("Schedule, receipts, and failures"; "Identity
screening, validation, and blinding"). Pure functions over frozen inputs, so
``report`` can reproduce every step from immutable files.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from scripts.eval.cross_review_study.core import (
    FAMILIES,
    JUDGE_FAMILIES,
    WAVE_START_ORDER,
    J,
    StudyError,
    ascii_strip,
    h_sort_key,
    judge_id,
    review_id,
    slot_id,
)
from scripts.eval.cross_review_study.matcher import Matcher
from scripts.eval.cross_review_study.replies import SUBSTANTIVE, positive_tokens

# ---------------------------------------------------------------------------
# Schedule
# ---------------------------------------------------------------------------


def artifact_slots(artifact: str) -> list[str]:
    return [slot_id(review_id(artifact, f, r), k) for f in FAMILIES for r in (1, 2) for k in (1, 2)]


def judge_priority(artifact: str, family: str) -> list[str]:
    return sorted(artifact_slots(artifact),
                  key=lambda sid: h_sort_key("judge-order", family, artifact, sid))


def build_schedule(artifacts: Sequence[str]) -> dict[str, Any]:
    reviews: dict[str, list[dict[str, Any]]] = {f: [] for f in FAMILIES}
    for artifact in artifacts:
        for family in FAMILIES:
            for repeat in (1, 2):
                rid = review_id(artifact, family, repeat)
                reviews[family].append({"call_id": rid, "artifact_id": artifact, "family": family,
                                        "repeat": repeat, "slot_ids": [slot_id(rid, 1), slot_id(rid, 2)]})
    for family in FAMILIES:
        reviews[family].sort(key=lambda e: h_sort_key("schedule", "review", e["call_id"]))
    judges: dict[str, list[dict[str, Any]]] = {f: [] for f in JUDGE_FAMILIES}
    priorities: dict[str, list[str]] = {}
    for artifact in artifacts:
        for family in JUDGE_FAMILIES:
            jid = judge_id(artifact, family)
            priorities[jid] = judge_priority(artifact, family)
            judges[family].append({"call_id": jid, "artifact_id": artifact, "family": family,
                                   "repeat": None, "slot_ids": priorities[jid]})
    for family in JUDGE_FAMILIES:
        judges[family].sort(key=lambda e: h_sort_key("schedule", "judge", e["call_id"]))

    def zip_waves(lists: Mapping[str, list[dict[str, Any]]]) -> list[list[dict[str, Any]]]:
        lengths = {len(v) for v in lists.values()}
        if len(lengths) != 1:
            raise StudyError("family call lists differ in length")
        order = [f for f in WAVE_START_ORDER if f in lists]
        return [[lists[f][i] for f in order] for i in range(lengths.pop())]

    return {"review": zip_waves(reviews), "judge": zip_waves(judges), "judge_priorities": priorities}


def schedule_ids(schedule: Mapping[str, Any]) -> list[str]:
    return [e["call_id"] for phase in ("review", "judge") for wave in schedule[phase] for e in wave]


def schedule_entries(schedule: Mapping[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    return [(phase, e) for phase in ("review", "judge") for wave in schedule[phase] for e in wave]


# ---------------------------------------------------------------------------
# Blinding
# ---------------------------------------------------------------------------

_ALNUM = re.compile(r"[A-Za-z0-9]")


@dataclass
class BlindSlot:
    slot_id: str
    review_id: str
    rank: int
    at: str
    trigger: str
    failure: str
    redaction_count: int
    withheld: bool
    withheld_reason: str | None
    spans: list[dict[str, Any]] = field(default_factory=list)
    presented_id: str | None = None


def blind_review_slots(rid: str, findings: Sequence[Mapping[str, str]], matcher: Matcher) -> list[BlindSlot]:
    slots: list[BlindSlot] = []
    for rank, finding in enumerate(findings, start=1):
        spans: list[dict[str, Any]] = []
        fields: dict[str, str] = {}
        withheld_reason = None
        count = 0
        for name in ("trigger", "failure"):
            # Schema-valid trigger and failure hold no ASCII controls, so VT and FF cannot occur.
            text = ascii_strip(finding[name], "Section 12, Blinding: ASCII whitespace")
            redacted, found = matcher.redact(text)
            fields[name] = redacted
            count += len(found)
            spans += [{"field": name, "start": m.start, "end": m.end, "pattern": m.pid} for m in found]
            if found and len(_ALNUM.findall(redacted)) < 10:
                withheld_reason = "short_after_redaction"
        if withheld_reason is None and any(
                matcher.has_match(v) for v in (finding["at"], fields["trigger"], fields["failure"])):
            withheld_reason = "residual_identity_match"
        slots.append(BlindSlot(slot_id(rid, rank), rid, rank, finding["at"], fields["trigger"],
                               fields["failure"], count, withheld_reason is not None, withheld_reason,
                               spans))
    return slots


def present(artifact: str, slots: Sequence[BlindSlot]) -> dict[str, Any]:
    """Collapse byte-identical triples; order presented items per judge."""
    groups: dict[str, list[BlindSlot]] = {}
    for slot in slots:
        if slot.withheld:
            continue
        groups.setdefault(J([slot.at, slot.trigger, slot.failure]), []).append(slot)
    items: dict[str, dict[str, str]] = {}
    members: dict[str, list[str]] = {}
    for triple, group in groups.items():
        pid = min(s.slot_id for s in group)
        for slot in group:
            slot.presented_id = pid
        first = group[0]
        items[pid] = {"id": pid, "at": first.at, "trigger": first.trigger, "failure": first.failure}
        members[pid] = sorted(s.slot_id for s in group)
    ordered = {}
    findings_text = {}
    for family in JUDGE_FAMILIES:
        order = sorted(items, key=lambda pid: h_sort_key("judge-order", family, artifact, pid))
        ordered[family] = order
        findings_text[family] = J([items[pid] for pid in order])
    return {"items": items, "members": members, "order": ordered, "blinded_findings": findings_text}


# ---------------------------------------------------------------------------
# Votes and combined state (Section 7, Section 12)
# ---------------------------------------------------------------------------


def vote_support(label: str, evidence: str, at: str, anchors: set[str], card_ids: set[str],
                 key_anchors: set[str]) -> bool:
    if label not in SUBSTANTIVE:
        return bool(evidence.strip())
    if at not in anchors:
        return False
    if not any(tok in anchors for tok in positive_tokens(evidence, "ON")):
        return False
    if label == "key":
        if not any(tok in card_ids for tok in positive_tokens(evidence, "E")):
            return False
        if at not in key_anchors:
            return False
    return True


def judge_votes(reply: Mapping[str, Any] | None, items: Mapping[str, Mapping[str, str]],
                anchors: set[str], card: Mapping[str, Any]) -> dict[str, dict[str, Any]] | None:
    """Presented ID -> vote, or None for an invalid or missing judge reply."""
    if reply is None:
        return None
    card_ids = {row["id"] for row in card["evidence"]}
    target = card["target"]
    key_anchors = set(target["primary"]) | set(target["equivalent"])
    votes = {}
    for row in reply["rows"]:
        item = items[row["id"]]
        votes[row["id"]] = {"label": row["label"], "evidence": row["evidence"],
                            "supported": vote_support(row["label"], row["evidence"], item["at"],
                                                      anchors, card_ids, key_anchors)}
    return votes


def usable(vote: Mapping[str, Any] | None) -> bool:
    return vote is not None and bool(vote["supported"])


def combined_state(withheld: bool, google: Mapping[str, Any] | None,
                   openai: Mapping[str, Any] | None) -> str:
    if withheld:
        return "unclear_blinding"
    if google is None or openai is None:
        return "missing"
    if not google["supported"] or not openai["supported"]:
        return "unsupported"
    if google["label"] != openai["label"]:
        return "split"
    return google["label"]
