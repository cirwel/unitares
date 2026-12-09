"""Text rules over historical sources: citations, declarations, detectors, descriptions.

Section 4.5 (citations), 4.6 (author stratum), the historical detector of
Section 4, and the dossier cleaning rules of Section 5. Each function returns
data; none reads Git or the network.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterable, Sequence

from scripts.dev.check_detection_record import detection_fields
from scripts.eval.cross_review_study.core import FAMILIES, REPO_SLUG, SpecGap

# ---------------------------------------------------------------------------
# Lines
# ---------------------------------------------------------------------------


def text_lines(text: str) -> list[str]:
    """LF-separated lines; a terminal LF ends the last line rather than adding one."""
    if text == "":
        return []
    parts = text.split("\n")
    if parts[-1] == "":
        parts.pop()
    return parts


def message_body(message: str) -> str:
    """The commit body: everything after the subject line and its blank separator."""
    lines = message.split("\n", 1)
    if len(lines) == 1:
        return ""
    rest = lines[1]
    if rest.startswith("\n"):
        rest = rest[1:]
    return rest


# ---------------------------------------------------------------------------
# Section 4.4 / 4.5: fix subjects and mechanical citations
# ---------------------------------------------------------------------------

FIX_SUBJECT = re.compile(r"^fix(?:\([^)]+\))?!?:")
TERMINAL_PR = re.compile(r"\(#([0-9]+)\)$")
_BOUNDED_LOCAL = re.compile(r"(?<![A-Za-z0-9_])#([0-9]+)(?![A-Za-z0-9_])")
_ANY_HASH_NUMBER = re.compile(r"#([0-9]+)")
_QUALIFIED = re.compile(r"([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#([0-9]+)")
_PR_URL = re.compile(r"https?://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/pull/([0-9]+)(?![0-9])",
                     re.IGNORECASE)
_HEX_RUN = re.compile(r"[0-9a-f]+")


def is_fix_subject(subject: str) -> bool:
    return FIX_SUBJECT.match(subject) is not None


def terminal_pr(subject: str) -> int | None:
    match = TERMINAL_PR.search(subject)
    return int(match.group(1)) if match else None


@dataclass
class Citations:
    prs: set[int] = field(default_factory=set)
    defect_in_prefixes: list[str] = field(default_factory=list)
    basis: list[str] = field(default_factory=list)


def local_citations(text: str, *, fix_pr: int, candidate_prs: set[int]) -> set[int]:
    """Local ``#N`` tokens and repository PR URLs, ignoring other repositories."""
    found: set[int] = set()
    qualified_spans: list[tuple[int, int]] = []
    for match in _QUALIFIED.finditer(text):
        qualified_spans.append(match.span())
        repo = match.group(1)
        number = int(match.group(2))
        if repo == REPO_SLUG:
            found.add(number)
        elif repo.lower() == REPO_SLUG and number in candidate_prs:
            raise SpecGap("Section 4.5, Priority: qualified reference case",
                          f"reference {match.group(0)!r} names this repository only under case "
                          "folding; the text does not say whether owner and name compare "
                          "case-insensitively")
    for match in _PR_URL.finditer(text):
        owner, name, number = match.group(1), match.group(2), int(match.group(3))
        exact = f"{owner}/{name}" == REPO_SLUG and match.group(0).startswith(
            ("https://github.com/", "http://github.com/"))
        if exact:
            found.add(number)
        elif f"{owner}/{name}".lower() == REPO_SLUG and number in candidate_prs:
            raise SpecGap("Section 4.5, Priority: repository PR URL case",
                          f"URL {match.group(0)!r} names this repository only under case folding")
    bounded = {m.start() for m in _BOUNDED_LOCAL.finditer(text)}
    for match in _ANY_HASH_NUMBER.finditer(text):
        if any(start <= match.start() < end for start, end in qualified_spans):
            continue
        number = int(match.group(1))
        if match.start() in bounded and _BOUNDED_LOCAL.match(text, match.start()):
            found.add(number)
        elif number in candidate_prs and number != fix_pr:
            raise SpecGap("Section 4.5, Priority: local #N token boundary",
                          f"#{number} is adjacent to an identifier character in {text[max(0, match.start() - 12):match.end() + 12]!r}; "
                          "the text does not define the boundary of a local #N token")
    found.discard(fix_pr)
    return found


def defect_in_values(text: str | None) -> list[str]:
    """The pinned parser's reading: the last standalone ``Defect-in:`` value."""
    if not text:
        return []
    value = detection_fields(text).get("defect-in")
    return [value] if value else []


_DEFECT_IN_EXACT = re.compile(r"^Defect-in:[ \t]*(.*?)[ \t]*$")
_DEFECT_IN_FOLDED = re.compile(r"^Defect-in:[ \t]*(.*?)[ \t]*$", re.IGNORECASE)


def defect_in_readings(text: str | None) -> dict[str, list[str]]:
    """Section 4.5 accepts "a ``Defect-in:`` value" without saying which lines carry one.

    The literal readings are the pinned parser's last standalone field (outside
    fenced code and block quotes, key case folded), every column-zero
    ``Defect-in:`` line, and every such line with the key case folded. The
    caller refuses when they cite different introductions.
    """
    if not text:
        return {"last_standalone": [], "every_line": [], "every_line_folded": []}
    lines = text_lines(text)
    return {
        "last_standalone": defect_in_values(text),
        "every_line": [m.group(1) for m in map(_DEFECT_IN_EXACT.match, lines) if m and m.group(1)],
        "every_line_folded": [m.group(1) for m in map(_DEFECT_IN_FOLDED.match, lines)
                              if m and m.group(1)],
    }


_HEX_RUN_FOLDED = re.compile(r"[0-9A-Fa-f]+")


def hex_prefixes(value: str) -> list[str]:
    """Lowercase hex runs of 7 to 40 digits inside a Defect-in value."""
    return [run for run in _HEX_RUN.findall(value) if 7 <= len(run) <= 40]


def hex_prefixes_folded(value: str) -> list[str]:
    """Hex runs of 7 to 40 digits with ASCII case folded (the "hex digits" reading
    that admits ``A-F``). The caller refuses when this reading cites differently."""
    return [run.lower() for run in _HEX_RUN_FOLDED.findall(value) if 7 <= len(run) <= 40]


# ---------------------------------------------------------------------------
# Section 4.6: author stratum
# ---------------------------------------------------------------------------

MODEL_PREFIXES = {"claude-": "anthropic", "gpt-": "openai", "gemini-": "google"}
BRANCH_PREFIXES = (("claude/", "anthropic"), ("codex/", "openai"), ("codex-security/", "openai"),
                   ("gemini/", "google"), ("agy/", "google"))
_SUBJECT_TAG = re.compile(r"\[model:([^\]]*)\]")
_MODEL_LINE = re.compile(r"^model:(.*)$", re.IGNORECASE)
_COAUTHOR_LINE = re.compile(r"^co-authored-by:(.*)$", re.IGNORECASE)
_MODEL_ID = re.compile(r"(?<![a-z0-9])(claude|gpt|gemini)-[a-z0-9][a-z0-9.-]*", re.IGNORECASE)
_VENDOR_WORDS = {
    "claude": "anthropic", "anthropic": "anthropic",
    "gpt": "openai", "openai": "openai", "codex": "openai", "chatgpt": "openai",
    "gemini": "google", "google": "google", "antigravity": "google", "agy": "google",
}
_VENDOR_RE = re.compile(r"(?<![A-Za-z0-9])(" + "|".join(sorted(_VENDOR_WORDS, key=len, reverse=True))
                        + r")(?![A-Za-z0-9])", re.IGNORECASE)


def model_family(value: str) -> str | None:
    lowered = value.strip().lower()
    for prefix, family in MODEL_PREFIXES.items():
        if lowered.startswith(prefix):
            return family
    return None


_MODEL_LINE_EXACT = re.compile(r"^Model:(.*)$")
_COAUTHOR_LINE_EXACT = re.compile(r"^Co-authored-by:(.*)$")
_FENCE_LINE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_TRAILER_LINE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*:")

#: Section 4.6 says "the introducing PR body's last standalone ``Model:`` line" without
#: defining "standalone" or the key's case. The literal readings: a column-zero line
#: anywhere, or only outside fenced code and block quotes (the pinned detection
#: parser's sense of standalone); the key exactly ``Model:`` or with case folded.
BODY_MODEL_READINGS = ("anywhere_folded", "anywhere_exact", "outside_code_folded",
                       "outside_code_exact")
#: "corresponding declared model trailers in the landing ... commits": every
#: column-zero line of the landing body, or only the final trailer paragraph.
TRAILER_READINGS = ("body_lines", "trailer_block")


def standalone_lines(text: str) -> list[str]:
    """Lines outside fenced code and block quotes, as the pinned detection parser reads them."""
    out = []
    fence = ""
    for line in text_lines(text):
        run = _FENCE_LINE.match(line)
        if run:
            marker = run.group(1)
            if not fence:
                if not (marker[0] == "`" and "`" in run.group(2)):
                    fence = marker
                continue
            if marker[0] == fence[0] and len(marker) >= len(fence) and not run.group(2).strip():
                fence = ""
            continue
        if fence or line.lstrip().startswith(">"):
            continue
        out.append(line)
    return out


def trailer_block(message_body_text: str) -> list[str]:
    """The final paragraph when every line is a ``Token: value`` trailer or a continuation."""
    lines = text_lines(message_body_text)
    while lines and not lines[-1].strip():
        lines.pop()
    block: list[str] = []
    for line in reversed(lines):
        if not line.strip():
            break
        block.append(line)
    block.reverse()
    if not block or not all(_TRAILER_LINE.match(l) or l[:1] in (" ", "\t") for l in block):
        return []
    return block


def last_model_line(body: str | None, reading: str = "anywhere_folded") -> str | None:
    if not body:
        return None
    pattern = _MODEL_LINE if reading.endswith("_folded") else _MODEL_LINE_EXACT
    lines = standalone_lines(body) if reading.startswith("outside_code") else text_lines(body)
    last = None
    for line in lines:
        match = pattern.match(line)
        if match:
            last = match.group(1).strip()
    return last


def _trailer_source(message: str, reading: str) -> list[str]:
    body = message_body(message)
    return trailer_block(body) if reading == "trailer_block" else text_lines(body)


def model_lines(message: str, reading: str = "body_lines") -> list[str]:
    return [m.group(1).strip() for line in _trailer_source(message, reading)
            for m in [_MODEL_LINE.match(line)] if m]


def coauthor_lines(message: str, reading: str = "body_lines") -> list[str]:
    return [m.group(1).strip() for line in _trailer_source(message, reading)
            for m in [_COAUTHOR_LINE.match(line)] if m]


def subject_tags(subject: str) -> list[str]:
    return [m.group(1).strip() for m in _SUBJECT_TAG.finditer(subject)]


@dataclass
class Attribution:
    family: str | None
    reason: str
    basis: list[str]


def _declaration_family_set(values: Sequence[str]) -> tuple[set[str], list[str]]:
    families: set[str] = set()
    unmappable: list[str] = []
    for value in values:
        family = model_family(value)
        if family is None:
            unmappable.append(value)
        else:
            families.add(family)
    return families, unmappable


def coauthor_families(values: Sequence[str]) -> tuple[set[str], set[str]]:
    """(families named by model IDs, families named only by vendor words)."""
    by_id: set[str] = set()
    by_word: set[str] = set()
    for value in values:
        ids = {MODEL_PREFIXES[m.group(1).lower() + "-"] for m in _MODEL_ID.finditer(value)}
        if ids:
            by_id |= ids
        else:
            by_word |= {_VENDOR_WORDS[m.group(1).lower()] for m in _VENDOR_RE.finditer(value)}
    return by_id, by_word


def author_stratum(*, archived_body: str | None, subject: str, landing_message: str,
                   archive_trailers: Sequence[str], head_branch: str | None) -> Attribution:
    """Section 4.6, refusing where the literal readings of the text diverge.

    The undefined terms ("standalone" ``Model:`` line, the ``Model:`` key's
    case, "declared model trailers" and "model-naming ``Co-authored-by:``
    trailers" of the landing) each have more than one literal reading (see
    ``BODY_MODEL_READINGS`` and ``TRAILER_READINGS``). Every combination is
    evaluated; when they give different strata or reasons the runner refuses.
    The recorded basis is that of the first reading.
    """
    results: list[tuple[tuple[str, str, str], Attribution]] = []
    for body_reading in BODY_MODEL_READINGS:
        for trailer_reading in TRAILER_READINGS:
            for coauthor_reading in TRAILER_READINGS:
                readings = (body_reading, trailer_reading, coauthor_reading)
                results.append((readings, _author_stratum(
                    archived_body=archived_body, subject=subject, landing_message=landing_message,
                    archive_trailers=archive_trailers, head_branch=head_branch,
                    body_reading=body_reading, trailer_reading=trailer_reading,
                    coauthor_reading=coauthor_reading)))
    outcomes = {(a.family, a.reason) for _, a in results}
    if len(outcomes) > 1:
        detail = "; ".join(f"{'/'.join(r)} -> {a.family or 'excluded'}:{a.reason}" for r, a in results)
        raise SpecGap("Section 4.6, Author stratum: standalone Model: line and declared trailers",
                      "the readings of 'last standalone Model: line' (anywhere or outside fenced "
                      "code and quotes; key exact or case folded) and of the landing's declared and "
                      "Co-authored-by trailers (any body line or the final trailer block) give "
                      f"different strata: {detail}")
    return results[0][1]


def _author_stratum(*, archived_body: str | None, subject: str, landing_message: str,
                    archive_trailers: Sequence[str], head_branch: str | None, body_reading: str,
                    trailer_reading: str, coauthor_reading: str) -> Attribution:
    basis: list[str] = []
    declared: list[str] = []
    pr_model = last_model_line(archived_body, body_reading)
    if pr_model is not None:
        declared.append(pr_model)
        basis.append(f"pr_body_model:{pr_model}")
    for tag in subject_tags(subject):
        declared.append(tag)
        basis.append(f"subject_tag:{tag}")
    archive_models = [t.split(":", 1)[1].strip() for t in archive_trailers
                      if t.lower().startswith("model:")]
    archive_coauthors = [t.split(":", 1)[1].strip() for t in archive_trailers
                         if t.lower().startswith("co-authored-by:")]
    for value in archive_models:
        basis.append(f"archive_trailer_model:{value}")
    landing_models = model_lines(landing_message, trailer_reading)
    for value in landing_models:
        basis.append(f"landing_model:{value}")
    families, unmappable = _declaration_family_set(declared + landing_models + archive_models)
    if not families and not unmappable:
        return Attribution(None, "no_model_declaration", basis)
    if unmappable and families:
        raise SpecGap("Section 4.6, Author stratum: unmappable declarations",
                      f"unmappable declarations {list(unmappable)!r} accompany mappable ones; the "
                      "text does not say whether an unmappable declaration excludes the case or is "
                      "itself excluded from consideration")
    if not families:
        return Attribution(None, "unmappable_declaration", basis)
    if len(families) > 1:
        return Attribution(None, "declared_family_disagreement", basis)
    family = next(iter(families))

    if head_branch is None:
        basis.append("branch:unavailable")
    else:
        branch_family = None
        for prefix, fam in BRANCH_PREFIXES:
            if head_branch.startswith(prefix):
                branch_family = fam
                break
        if branch_family is None:
            basis.append("branch:neutral")
        elif branch_family != family:
            return Attribution(None, "branch_contradiction", basis + [f"branch:{branch_family}"])
        else:
            basis.append(f"branch:{branch_family}")

    coauthors = coauthor_lines(landing_message, coauthor_reading) + archive_coauthors
    by_id, by_word = coauthor_families(coauthors)
    if by_word - {family} - by_id:
        raise SpecGap("Section 4.6, Author stratum: model-naming Co-authored-by trailers",
                      f"a Co-authored-by trailer names {sorted(by_word)} by vendor or product "
                      "word without a claude-/gpt-/gemini- model identifier, against declared "
                      f"family {family}; the text does not define 'model-naming' or map such "
                      "names to families")
    if by_id - {family}:
        return Attribution(None, "coauthor_contradiction", basis + [f"coauthor:{f}" for f in sorted(by_id)])
    for fam in sorted(by_id):
        basis.append(f"coauthor:{fam}")
    return Attribution(family, "declared", basis)


# ---------------------------------------------------------------------------
# Historical detector (Section 4)
# ---------------------------------------------------------------------------

_DETECTOR_MODEL = re.compile(r"(claude|gpt|gemini)-[a-z0-9][a-z0-9.-]*")
_DETECTOR_REGEX = re.compile(r"(?:codex-|agy-|antigravity-|claude-code-)?(claude|gpt|gemini)-[a-z0-9][a-z0-9.-]*")
HOST_PREFIXES = ("codex-", "agy-", "antigravity-", "claude-code-")
HOST_ONLY = ("codex", "agy", "antigravity", "claude-code")
_PREFIX_FAMILY = {"claude": "anthropic", "gpt": "openai", "gemini": "google"}


def _ascii_fold(text: str) -> str:
    return "".join(ch.lower() if "A" <= ch <= "Z" else ch for ch in text)


def _second_family(model: str, first: str, *, hyphen: bool) -> bool:
    suffix = "-" if hyphen else ""
    pattern = re.compile(r"(?:^|(?<=[^a-z0-9]))(claude|gpt|gemini)" + re.escape(suffix))
    return any(_PREFIX_FAMILY[m.group(1)] != first for m in pattern.finditer(model))


def map_detector_value(value: str) -> tuple[str, str]:
    """(family or 'unknown', reason) for one ``Detected-by`` value."""
    text = _ascii_fold(value.strip(" \t\n\x0b\x0c\r"))
    if text.startswith("external:"):
        text = text[len("external:"):]
    if text in FAMILIES:
        return text, "family_declaration"
    if text in HOST_ONLY:
        return "unknown", "host_only"
    stripped = text
    for prefix in HOST_PREFIXES:
        if text.startswith(prefix):
            stripped = text[len(prefix):]
            break
    strip_reading = _DETECTOR_MODEL.fullmatch(stripped)
    regex_reading = _DETECTOR_REGEX.fullmatch(text)
    strip_family = _PREFIX_FAMILY[strip_reading.group(1)] if strip_reading else None
    regex_family = _PREFIX_FAMILY[regex_reading.group(1)] if regex_reading else None
    if strip_family != regex_family:
        raise SpecGap("Section 4, Historical detector: host prefix",
                      f"value {value!r} maps differently when the host prefix is stripped first "
                      "than when the optional-prefix pattern is matched whole")
    if strip_family is None:
        return "unknown", "no_model_identifier"
    checks = {_second_family(stripped, strip_family, hyphen=h) for h in (True, False)}
    if len(checks) > 1:
        raise SpecGap("Section 4, Historical detector: second family prefix",
                      f"value {value!r}: whether a second model-family prefix must be followed by "
                      "a hyphen is unspecified and changes the outcome")
    if checks.pop():
        return "unknown", "second_family_prefix"
    return strip_family, "model_identifier"


def detector_record(*, fix_pr_body: str | None, landed_message: str) -> dict:
    """The historical detector with its private evidence (Section 4, "Historical detector").

    Returns ``family``, the public ``basis`` and the private ``fields`` (source,
    extracted ``Detected-by`` value, mapped family and reason) and
    ``detection_record`` (each source's ``Detection-record`` value, preserved as
    source metadata only and never mapped to a family).
    """
    fields: list[dict] = []
    records: list[dict] = []
    for source, text in (("fix_pr_body", fix_pr_body), ("landed_message", landed_message)):
        if text is None:
            continue
        parsed = detection_fields(text)
        if parsed.get("detection-record") is not None:
            records.append({"source": source, "value": parsed["detection-record"]})
        value = parsed.get("detected-by")
        if value is None:
            continue
        family, reason = map_detector_value(value)
        fields.append({"source": source, "detected_by": value, "family": family, "reason": reason})
    if not fields:
        return {"family": "unknown", "basis": "no_detected_by_field", "fields": [],
                "detection_record": records}
    families = {item["family"] for item in fields}
    basis = ";".join(f"{f['source']}:{f['reason']}" for f in fields)
    family = families.pop() if len(families) == 1 and "unknown" not in families else "unknown"
    return {"family": family, "basis": basis, "fields": fields, "detection_record": records}


def detector_family(*, fix_pr_body: str | None, landed_message: str) -> tuple[str, str]:
    record = detector_record(fix_pr_body=fix_pr_body, landed_message=landed_message)
    return record["family"], record["basis"]


# ---------------------------------------------------------------------------
# Section 5: description cleaning
# ---------------------------------------------------------------------------

TRAILER_PREFIXES = ("model:", "unitares agent:", "co-authored-by:", "signed-off-by:", "review:",
                    "detected-", "detection-", "defect-in:", "prompted-by:")
HEADING_TERMS = ("review", "attribution", "provenance", "detection record")
_ATX = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*?))?[ \t]*$")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_SETEXT = re.compile(r"^ {0,3}(=+|-+)[ \t]*$")


def _term_in(text: str) -> bool:
    exact = any(term in text for term in HEADING_TERMS)
    folded = any(term in text.lower() for term in HEADING_TERMS)
    if exact != folded:
        raise SpecGap("Section 5, Dossier: heading terms",
                      f"heading {text!r} contains a stripping term only under case folding; the "
                      "text does not say whether heading terms match case-insensitively")
    return exact


_LIST_ITEM = re.compile(r"^ {0,3}(?:[-+*]|[0-9]{1,9}[.)])(?:[ \t]|$)")
_THEMATIC_BREAK = re.compile(r"^ {0,3}([-*_])(?:[ \t]*\1){2,}[ \t]*$")


def _setext_content(line: str) -> bool:
    """A line that can be the content of a setext heading: nonblank paragraph text."""
    return (bool(line.strip()) and not _ATX.match(line) and not _FENCE.match(line)
            and not re.match(r"^ {0,3}>", line) and not _LIST_ITEM.match(line)
            and not _THEMATIC_BREAK.match(line)
            and not line.startswith("    ") and not line.startswith("\t"))


def _headings(lines: Sequence[str]) -> dict[int, tuple[int, str, int, bool]]:
    """Heading start index -> (level, text, last line index, multi-line content).

    ATX headings and setext headings (Markdown headings both), outside fenced
    code. A setext heading's content is the paragraph above its ``=`` (level 1)
    or ``-`` (level 2) underline; ``multi`` marks content of more than one line.
    """
    found: dict[int, tuple[int, str, int, bool]] = {}
    fence = ""
    in_fence = []
    for line in lines:
        run = _FENCE.match(line)
        in_fence.append(bool(fence) or bool(run))
        if run:
            marker = run.group(1)
            if not fence:
                if not (marker[0] == "`" and "`" in run.group(2)):
                    fence = marker
            elif marker[0] == fence[0] and len(marker) >= len(fence) and not run.group(2).strip():
                fence = ""
    consumed: set[int] = set()
    for index, line in enumerate(lines):
        if in_fence[index] or index in consumed:
            continue
        atx = _ATX.match(line)
        if atx:
            found[index] = (len(atx.group(1)), atx.group(2) or "", index, False)
            continue
        underline = index + 1
        if (_setext_content(line) and underline < len(lines) and not in_fence[underline]
                and _SETEXT.match(lines[underline])):
            start = index
            while (start > 0 and not in_fence[start - 1] and start - 1 not in consumed
                   and _setext_content(lines[start - 1]) and (start - 1) not in found):
                start -= 1
            level = 1 if lines[underline].strip().startswith("=") else 2
            text = " ".join(l.strip() for l in lines[start:underline])
            for k in list(found):
                if start <= k < underline:
                    del found[k]
            found[start] = (level, text, underline, start != index)
            consumed.add(underline)
    return found


def clean_description(text: str) -> list[str]:
    return [line for _, line in clean_description_indexed(text)]


def clean_description_indexed(text: str) -> list[tuple[int, str]]:
    """Section 5 cleaning; each kept line with its 1-based line number in ``text``."""
    if "\r" in text:
        raise SpecGap("Section 5 / Section 12 DESCRIPTION", "the fix description contains CR; "
                      "line splitting of CR text is unspecified")
    lines = text_lines(text)
    headings = _headings(lines)
    out: list[tuple[int, str]] = []
    skip_level: int | None = None
    fence = ""
    for index, line in enumerate(lines):
        heading = headings.get(index)
        if heading is not None:
            level, heading_text, last, multi = heading
            ends_skip = skip_level is not None and level <= skip_level
            starts_skip = (skip_level is None or ends_skip) and _term_in(heading_text)
            if multi and (ends_skip or starts_skip):
                raise SpecGap("Section 5, Dossier: setext headings",
                              f"lines {index + 1}-{last + 1} form a setext heading whose content "
                              "spans several lines; which lines a multi-line heading covers "
                              "under 'Markdown headings' is not registered")
            if ends_skip:
                skip_level = None
            if starts_skip:
                skip_level = level
        run = _FENCE.match(line)
        in_fence = bool(fence) or bool(run)
        if run:
            marker = run.group(1)
            if not fence:
                if not (marker[0] == "`" and "`" in run.group(2)):
                    fence = marker
            elif marker[0] == fence[0] and len(marker) >= len(fence) and not run.group(2).strip():
                fence = ""
        if skip_level is not None:
            continue
        if line.startswith(">"):
            continue
        if re.match(r"^ {1,3}>", line):
            raise SpecGap("Section 5, Dossier: quoted lines",
                          f"line {line!r} is an indented block quote; the text strips lines "
                          "beginning '>' and does not cover indentation")
        if line.lower().startswith(TRAILER_PREFIXES):
            if in_fence:
                raise SpecGap("Section 5, Dossier: standalone trailer lines",
                              f"line {line!r} begins with an omitted trailer key inside fenced "
                              "code; the text does not say whether a fenced line is 'standalone'")
            continue
        out.append((index + 1, line))
    return out


@dataclass
class Description:
    title: str
    body: str
    source: str  # "archived_pr" or "landed_description"
    lines: list[str]
    has_primary_evidence: bool
    #: Per D line: (source field, 1-based line number in that field). Private join.
    locators: list[tuple[str, int]] = field(default_factory=list)


def _describe(title: str, body: str, source: str) -> Description:
    names = (("archived_title", "archived_body") if source == "archived_pr"
             else ("landed_subject", "landed_body"))
    title_lines = clean_description_indexed(title)
    body_lines = clean_description_indexed(body)
    return Description(title, body, source, [l for _, l in title_lines + body_lines],
                       any(line.strip() for _, line in body_lines),
                       [(names[0], n) for n, _ in title_lines] + [(names[1], n) for n, _ in body_lines])


def _blank(value: str) -> bool:
    return value.strip(" \t\n\x0b\x0c\r") == ""


def fix_description(*, archive_title: str | None, archive_body: str | None, has_row: bool,
                    landed_message: str) -> Description:
    if has_row and (archive_title is None) != (archive_body is None):
        raise SpecGap("Section 4.2, Primary metadata",
                      "the archived PR row has exactly one of title and body; the text does not "
                      "say whether the fallback to the landed description applies per field")

    def landed_description() -> Description:
        return _describe(landed_message.split("\n", 1)[0], message_body(landed_message),
                         "landed_description")

    if not (has_row and archive_title is not None):
        return landed_description()
    archived = _describe(archive_title, archive_body or "", "archived_pr")
    if not (_blank(archive_title) or _blank(archive_body or "")):
        return archived
    landed = landed_description()
    if (archived.has_primary_evidence, archived.lines) != (landed.has_primary_evidence, landed.lines):
        raise SpecGap("Section 4.2, Primary metadata: empty archived field",
                      "the archived PR title or body is an empty or blank string; the text says "
                      "to use them 'when present' without saying whether an empty string is "
                      "present, and the archived and landed descriptions differ here")
    return archived


def identifiers(lines: Iterable[bytes]) -> set[bytes]:
    tokens: set[bytes] = set()
    for line in lines:
        tokens.update(re.findall(rb"[A-Za-z_][A-Za-z_0-9]{2,}", line))
    return tokens
