"""Neutral material, dossier and card rendering (Section 12, "Bytes, identifiers, and material").

``MATERIAL`` starts with ``FILE F`` followed immediately by the selected
suffix, emits ``@@`` on a line before each hunk, and renders deletions as
``O<old> | -<code>``, additions as ``N<new> | +<code>`` and context as
``O<old> N<new> |  <code>``. The anchor set comes from generated prefixes only.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from scripts.eval.cross_review_study.core import (
    CARD_CAP,
    CARD_RESERVE,
    JUDGE_FINDINGS_RESERVE_COUNT,
    J,
    KEY_MESSAGE_CAP,
    PROPOSAL_RESERVE,
    SMALL_BUCKET_MAX,
    StudyError,
    TRIGGER_FAILURE_CAP,
    message_bytes_with_reserve,
)
from scripts.eval.cross_review_study.gitsrc import Hunk
from scripts.eval.cross_review_study import templates

O0_LINE = "O0 | file absent in base"
O0_TEXT = "file absent in base"


@dataclass
class Rendered:
    text: str
    #: anchor -> code text (without generated prefix)
    anchors: dict[str, str] = field(default_factory=dict)
    additions: int = 0
    deletions: int = 0

    @property
    def displayed_changes(self) -> int:
        return self.additions + self.deletions


def _decode(content: bytes) -> str:
    try:
        return content.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise StudyError(f"diff line is not valid UTF-8: {exc}") from exc


def render_hunks(suffix: str, hunks: Sequence[Hunk], old_letter: str = "O",
                 new_letter: str = "N") -> Rendered:
    lines = [f"FILE F{suffix}"]
    anchors: dict[str, str] = {}
    additions = deletions = 0
    for hunk in hunks:
        lines.append("@@")
        for line in hunk.lines:
            if not line.terminated:
                raise StudyError("a rendered blob lacks a final LF")
            code = _decode(line.content)
            if "\r" in code or "\0" in code:
                raise StudyError("a rendered line contains CR or NUL")
            if line.sign == "-":
                anchor = f"{old_letter}{line.old_no}"
                lines.append(f"{anchor} | -{code}")
                anchors[anchor] = code
                deletions += 1
            elif line.sign == "+":
                anchor = f"{new_letter}{line.new_no}"
                lines.append(f"{anchor} | +{code}")
                anchors[anchor] = code
                additions += 1
            else:
                old_anchor = f"{old_letter}{line.old_no}"
                new_anchor = f"{new_letter}{line.new_no}"
                lines.append(f"{old_anchor} {new_anchor} |  {code}")
                anchors[old_anchor] = code
                anchors[new_anchor] = code
    return Rendered("\n".join(lines), anchors, additions, deletions)


def size_bucket(displayed_changes: int) -> str:
    if displayed_changes < 1:
        raise StudyError("a packet must display at least one changed line")
    return "1-40" if displayed_changes <= SMALL_BUCKET_MAX else "41+"


# ---------------------------------------------------------------------------
# Dossier
# ---------------------------------------------------------------------------


@dataclass
class TestHunk:
    path: str
    old_start: int
    new_start: int
    lines: list[str]  # original diff lines, sign included
    #: Per line: (old line number or None, new line number or None). Private join.
    positions: list[tuple[int | None, int | None]] = field(default_factory=list)
    old_blob: str | None = None
    new_blob: str | None = None


@dataclass
class Dossier:
    text: str
    material: Rendered
    mapped: list[str]
    new_file: bool
    repair: Rendered
    description: list[str]
    tests: list[str]  # T line texts in order (diff lines)
    test_excerpt_truncated: bool
    #: Per T row: the test path, side, line numbers and blobs (private join).
    test_locators: list[dict[str, Any]] = field(default_factory=list)
    empty_base: bool = False

    def section_refs(self) -> dict[str, dict[str, str]]:
        """Resolvable references per section, each mapped to its excerpt text."""
        material = dict(self.material.anchors)
        o_refs = {k: v for k, v in material.items() if k.startswith("O")}
        if self.new_file:
            o_refs["O0"] = O0_TEXT
        elif self.empty_base:
            o_refs["O0"] = "file empty in base"
        return {
            "O": o_refs,
            "N": {k: v for k, v in material.items() if k.startswith("N")},
            "P": {k: v for k, v in self.repair.anchors.items() if k.startswith("P")},
            "Q": {k: v for k, v in self.repair.anchors.items() if k.startswith("Q")},
            "D": {f"D{i}": text for i, text in enumerate(self.description, start=1)},
            "T": {f"T{i}": text for i, text in enumerate(self.tests, start=1)},
        }


def mapped_section(mapped_new_lines: Sequence[int], new_file: bool, empty_base: bool = False) -> tuple[list[str], str]:
    anchors = [f"N{n}" for n in sorted(set(mapped_new_lines))]
    text = J(anchors)
    if new_file:
        text += "\n" + O0_LINE
    elif empty_base:
        text += "\nO0 | file empty in base"
    return anchors, text


def render_tests(hunks: Sequence[TestHunk]) -> tuple[list[str], str]:
    rows: list[str] = []
    out: list[str] = []
    for hunk in hunks:
        out.append("@@")
        for line in hunk.lines:
            rows.append(line)
            out.append(f"T{len(rows)} | {line}")
    return rows, "\n".join(out)


def test_locators(hunks: Sequence[TestHunk]) -> list[dict[str, Any]]:
    """One private locator per T row, in the same global order as ``render_tests``."""
    out: list[dict[str, Any]] = []
    for hunk in hunks:
        positions = hunk.positions or [(None, None)] * len(hunk.lines)
        for line, (old_no, new_no) in zip(hunk.lines, positions):
            side = "old" if line.startswith("-") else "new" if line.startswith("+") else "both"
            out.append({"path": hunk.path, "side": side, "old_line": old_no, "new_line": new_no,
                        "old_blob": hunk.old_blob, "new_blob": hunk.new_blob})
    return out


def assemble_dossier(material: str, mapped_text: str, repair: str, description_lines: Sequence[str],
                     tests_text: str) -> str:
    """LF-joined sections, each headed by its literal word; empty bodies add no line.

    Only ``TESTS`` can be empty (``MATERIAL`` and ``REPAIR`` carry a ``FILE`` line,
    ``MAPPED`` a JSON array, and an admitted case has a nonblank description line).
    An empty ``TESTS`` is its header line alone: a header followed by an empty body
    line would end ``DOSSIER`` with an LF, and Section 12 says "A block value has
    no terminal LF".
    """
    description = "\n".join(f"D{i} | {text}" for i, text in enumerate(description_lines, start=1))
    parts: list[str] = []
    for word, body in (("MATERIAL", material), ("MAPPED", mapped_text), ("REPAIR", repair),
                       ("DESCRIPTION", description), ("TESTS", tests_text)):
        parts.append(word)
        if body:
            parts.append(body)
    return "\n".join(parts)


def checker_reserved_bytes(dossier: str) -> int:
    return message_bytes_with_reserve(templates.KEY_CHECKER_TEMPLATE, {"DOSSIER": dossier},
                                      {"PROPOSAL": PROPOSAL_RESERVE, "CARD": CARD_RESERVE})


def drafter_bytes(dossier: str) -> int:
    return message_bytes_with_reserve(templates.KEY_DRAFTER_TEMPLATE, {"DOSSIER": dossier}, {})


def build_dossier(material: Rendered, mapped_new_lines: Sequence[int], new_file: bool,
                  repair: Rendered, description_lines: Sequence[str],
                  test_hunks: Sequence[TestHunk], *, empty_base: bool = False) -> Dossier | None:
    """Append whole test hunks until the next would exceed the checker input cap.

    Returns None when the mandatory dossier (no tests) alone fails a key cap.
    """
    mapped, mapped_text = mapped_section(mapped_new_lines, new_file, empty_base)
    mandatory = assemble_dossier(material.text, mapped_text, repair.text, description_lines, "")
    if checker_reserved_bytes(mandatory) > KEY_MESSAGE_CAP or drafter_bytes(mandatory) > KEY_MESSAGE_CAP:
        return None
    chosen: list[TestHunk] = []
    truncated = False
    for hunk in test_hunks:
        rows, text = render_tests([*chosen, hunk])
        candidate = assemble_dossier(material.text, mapped_text, repair.text, description_lines, text)
        if checker_reserved_bytes(candidate) > KEY_MESSAGE_CAP:
            truncated = True
            break
        chosen.append(hunk)
    rows, text = render_tests(chosen)
    dossier = assemble_dossier(material.text, mapped_text, repair.text, description_lines, text)
    return Dossier(dossier, material, mapped, new_file, repair, list(description_lines), rows,
                   truncated, test_locators(chosen), empty_base)


# ---------------------------------------------------------------------------
# Judge cap bound (Section 12)
# ---------------------------------------------------------------------------


def judge_findings_bound() -> str:
    """``J`` of 12 maximal finding objects: 16-character ID, at N999999999,
    a 400-character ASCII trigger and an empty failure."""
    item = {"id": "f" * 16, "at": "N999999999", "trigger": "a" * TRIGGER_FAILURE_CAP, "failure": ""}
    return J([item] * JUDGE_FINDINGS_RESERVE_COUNT)


def judge_message_bound_bytes(material: str, card: str) -> int:
    return message_bytes_with_reserve(
        templates.JUDGE_TEMPLATE,
        {"MATERIAL": material, "CARD": card, "BLINDED_FINDINGS": judge_findings_bound()}, {})


# ---------------------------------------------------------------------------
# Card (Section 5 and Section 12)
# ---------------------------------------------------------------------------

REF_ROLES = ("base", "head", "fix", "expect")
ROLE_LETTERS = {"base": ("O",), "head": ("N",), "fix": ("P", "Q"), "expect": ("D", "T", "Q")}
_REF = re.compile(r"^([ONPQDT])([0-9]+)$")


def resolve_ref(dossier: Dossier, role: str, ref: Any) -> str | None:
    """The excerpt for ``ref`` if it resolves in its own section for ``role``."""
    if not isinstance(ref, str):
        return None
    match = _REF.match(ref)
    if not match or match.group(1) not in ROLE_LETTERS[role]:
        return None
    if match.group(2) != str(int(match.group(2))):
        return None
    return dossier.section_refs()[match.group(1)].get(ref)


def build_card(target: Mapping[str, Any], dossier: Dossier) -> dict[str, Any]:
    rows = []
    for role in REF_ROLES:
        for ref in target["refs"][role]:
            excerpt = resolve_ref(dossier, role, ref)
            if excerpt is None:
                raise StudyError(f"reference {ref!r} does not resolve for role {role}")
            rows.append({"id": f"E{len(rows) + 1}", "role": role, "ref": ref, "excerpt": excerpt})
    target_without_refs = {k: v for k, v in target.items() if k != "refs"}
    return {"target": target_without_refs, "evidence": rows}


def card_text(card: Mapping[str, Any]) -> str:
    return J(card)


def card_fits(card: Mapping[str, Any]) -> bool:
    return len(card_text(card).encode("utf-8")) <= CARD_CAP
