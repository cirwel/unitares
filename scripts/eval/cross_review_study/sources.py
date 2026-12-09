"""Text rules over historical sources: citations, declarations, detectors, descriptions.

Section 4.5 (citations), 4.6 (author stratum), the historical detector of
Section 4, and the dossier cleaning rules of Section 5. Each function returns
data; none reads Git or the network.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterable, Sequence

from scripts.dev.check_detection_record import _plain_lines as _pinned_plain_lines
from scripts.dev.check_detection_record import detection_fields
from scripts.eval.cross_review_study.core import FAMILIES, REPO_SLUG, SpecGap, ascii_blank, ascii_strip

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


def plain_lines(text: str | None) -> list[str]:
    """The pinned detection parser's plain-line filter (``_plain_lines`` of
    ``scripts/dev/check_detection_record.py``): lines outside fenced code and block quotes."""
    return list(_pinned_plain_lines(text or ""))


def _ascii_fold(text: str) -> str:
    return "".join(ch.lower() if "A" <= ch <= "Z" else ch for ch in text)


def field_value(line: str, name: str) -> str | None:
    """Sections 4.5 and 4.6: a field begins in column zero with its name immediately
    followed by a colon, the name matched with ASCII case folding. Returns the raw text
    after the colon on that line, or None when ``line`` is not that field."""
    head, colon, rest = line.partition(":")
    return rest if colon and _ascii_fold(head) == name else None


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
_HEX_RUN = re.compile(r"[0-9A-Fa-f]+")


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
    """Section 4.5: "take every column-zero Defect-in: line outside fenced code and block
    quotes, using the pinned detection parser's plain-line filter and ASCII
    case-insensitive field name." Returns each such line's value."""
    return [value for line in plain_lines(text) for value in [field_value(line, "defect-in")]
            if value is not None]


def sha_runs(value: str) -> list[str]:
    """Section 4.5: "enumerate maximal runs of [0-9A-Fa-f]+, keep whole runs of length 7
    through 40, and lowercase them." A longer run is dropped whole: "Never test a subrange
    of a run." """
    return [run.lower() for run in _HEX_RUN.findall(value) if 7 <= len(run) <= 40]


# ---------------------------------------------------------------------------
# Section 4.6: author stratum
# ---------------------------------------------------------------------------

MODEL_PREFIXES = {"claude-": "anthropic", "gpt-": "openai", "gemini-": "google"}
BRANCH_PREFIXES = (("claude/", "anthropic"), ("codex/", "openai"), ("codex-security/", "openai"),
                   ("gemini/", "google"), ("agy/", "google"))
_SUBJECT_TAG = re.compile(r"\[model:([^\]]*)\]")
#: Section 4.6: "In a Co-authored-by: value, count each model identifier matched by
#: (?<![a-z0-9])(claude|gpt|gemini)-[a-z0-9][a-z0-9.-]* with ASCII case folding."
COAUTHOR_MODEL_ID = re.compile(r"(?<![a-z0-9])(claude|gpt|gemini)-[a-z0-9][a-z0-9.-]*",
                               re.ASCII | re.IGNORECASE)


def model_family(value: str) -> str | None:
    """Case-insensitive model prefixes claude-, gpt- and gemini- (ASCII case folding)."""
    folded = _ascii_fold(value)
    for prefix, family in MODEL_PREFIXES.items():
        if folded.startswith(prefix):
            return family
    return None


def subject_tags(subject: str) -> list[str]:
    """The landing subject's ``[model:...]`` declarations, as written. Section 4.6 trims
    outer ASCII whitespace from field values; a subject tag is not a field, and the text
    does not say whether its value is trimmed, so the runner refuses a tag value with outer
    whitespace instead of choosing."""
    tags = [m.group(1) for m in _SUBJECT_TAG.finditer(subject)]
    for tag in tags:
        if tag != tag.strip():
            raise SpecGap("Section 4.6, Author stratum: [model:...] tag whitespace",
                          f"the subject tag value {tag!r} has outer whitespace; the text trims field "
                          "values but does not say whether a [model:...] value is trimmed")
    return tags


def _fields(lines: Sequence[str], name: str) -> list[str]:
    """Each line that is the named field, with outer ASCII whitespace trimmed from its value."""
    return [ascii_strip(value, "Section 4.6, Author stratum: ASCII whitespace") for line in lines
            for value in [field_value(line, name)] if value is not None]


def _first_line(entry: str) -> str:
    """Section 4.6: "For archived commit trailers, apply the same field-name and value rules
    to each entry of commit_trailers." Those rules read a field and "the value on that line".
    Lines are split as the pinned parser splits bodies (``str.splitlines``). An entry of one
    line is that field. The text does not say how to read an entry that spans more than one
    line (one field, several fields, or a field with continuation lines), so the runner
    refuses one; the archive exporter writes one line per entry."""
    lines = entry.splitlines()
    if len(lines) > 1:
        raise SpecGap("Section 4.6, Author stratum: multi-line commit_trailers entry",
                      f"the archived commit_trailers entry {entry!r} spans {len(lines)} lines; the "
                      "text applies the field rules to each entry and reads the value on the field's "
                      "line, but does not say how to read an entry of more than one line")
    return lines[0] if lines else ""


def coauthor_model_ids(values: Sequence[str]) -> list[str]:
    return [m.group(0) for value in values for m in COAUTHOR_MODEL_ID.finditer(value)]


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


def _branch_family(head_branch: str | None) -> str | None:
    for prefix, family in BRANCH_PREFIXES:
        if head_branch is not None and head_branch.startswith(prefix):
            return family
    return None


def author_stratum(*, archived_body: str | None, subject: str, landing_message: str,
                   archive_trailers: Sequence[str], head_branch: str | None) -> Attribution:
    """Section 4.6 as amended.

    Fields: the pinned parser's plain-line filter skips fenced code and block quotes in the
    introducing PR body and the landing commit body; a field begins in column zero with its
    name immediately followed by a colon, names fold ASCII case, and values lose outer ASCII
    whitespace. Declarations are the last such ``Model:`` field of the PR body, the landing
    subject's ``[model:...]`` tags, every ``Model:`` field of the landing body and every
    ``Model:`` entry of the archived ``commit_trailers``. Every ``Co-authored-by:`` field of
    the landing body and of ``commit_trailers`` contributes each model identifier its value
    holds.

    The text takes ``Co-authored-by:`` fields beside the ``Model:`` fields ("For landing
    trailers, take every eligible Model: and Co-authored-by: field"), then requires "at
    least one model declaration" and checks "model-naming Co-authored-by: trailers for
    contradicting contributor families". Whether a Co-authored-by model identifier is itself
    a model declaration, or only a contributor family checked for contradiction, is not
    stated. Both readings are evaluated; the runner refuses when they give different strata.
    When both exclude for different reasons, the recorded reason names both.
    """
    body_models = _fields(plain_lines(archived_body), "model")
    landing_lines = plain_lines(message_body(landing_message))
    landing_models = _fields(landing_lines, "model")
    landing_coauthors = _fields(landing_lines, "co-authored-by")
    archive_lines = [_first_line(entry) for entry in archive_trailers]
    archive_models = _fields(archive_lines, "model")
    archive_coauthors = _fields(archive_lines, "co-authored-by")
    tags = subject_tags(subject)

    declared: list[str] = []
    basis: list[str] = []
    if body_models:
        declared.append(body_models[-1])
        basis.append(f"pr_body_model:{body_models[-1]}")
    for tag in tags:
        declared.append(tag)
        basis.append(f"subject_tag:{tag}")
    for value in archive_models:
        declared.append(value)
        basis.append(f"archive_trailer_model:{value}")
    for value in landing_models:
        declared.append(value)
        basis.append(f"landing_model:{value}")
    coauthor_ids = coauthor_model_ids(landing_coauthors + archive_coauthors)
    branch_family = _branch_family(head_branch)
    basis.append("branch:unavailable" if head_branch is None else
                 f"branch:{branch_family}" if branch_family else "branch:neutral")
    for family in sorted({model_family(i) for i in coauthor_ids}):
        basis.append(f"coauthor:{family}")

    def decide(coauthor_declares: bool) -> tuple[str | None, str]:
        families, unmappable = _declaration_family_set(declared + (coauthor_ids if coauthor_declares
                                                                   else []))
        if not families and not unmappable:
            return None, "no_model_declaration"
        if unmappable and families:
            raise SpecGap("Section 4.6, Author stratum: unmappable declarations",
                          f"unmappable declarations {list(unmappable)!r} accompany mappable ones; the "
                          "text does not say whether an unmappable declaration excludes the case or "
                          "is itself excluded from consideration")
        if not families:
            # An empty value (empty after trimming) is a field the text does not classify as
            # an unmappable declaration or as no declaration. Both exclude the case here, so
            # the label records the fact without choosing; beside a mappable declaration the
            # case refuses above.
            if all(value == "" for value in unmappable):
                return None, "empty_model_declaration"
            return None, "unmappable_declaration"
        if len(families) > 1:
            return None, "declared_family_disagreement"
        family = next(iter(families))
        if branch_family is not None and branch_family != family:
            return None, "branch_contradiction"
        if {model_family(i) for i in coauthor_ids} - {family}:
            return None, "coauthor_contradiction"
        return family, "declared"

    check_only = decide(False)
    as_declaration = decide(True)
    if check_only[0] != as_declaration[0]:
        raise SpecGap("Section 4.6, Author stratum: Co-authored-by model identifiers",
                      f"Co-authored-by model identifiers {coauthor_ids!r} decide the stratum: as "
                      f"contradiction checks only the case is "
                      f"{check_only[0] or 'excluded (' + check_only[1] + ')'}, as model declarations "
                      f"it is {as_declaration[0] or 'excluded (' + as_declaration[1] + ')'}; the text "
                      "does not say whether such an identifier is a model declaration")
    reason = check_only[1] if check_only[1] == as_declaration[1] else "|".join(
        sorted({check_only[1], as_declaration[1]}))
    return Attribution(check_only[0], reason, basis)


# ---------------------------------------------------------------------------
# Historical detector (Section 4)
# ---------------------------------------------------------------------------

_DETECTOR_MODEL = re.compile(r"(claude|gpt|gemini)-[a-z0-9][a-z0-9.-]*")
_DETECTOR_REGEX = re.compile(r"(?:codex-|agy-|antigravity-|claude-code-)?(claude|gpt|gemini)-[a-z0-9][a-z0-9.-]*")
HOST_PREFIXES = ("codex-", "agy-", "antigravity-", "claude-code-")
HOST_ONLY = ("codex", "agy", "antigravity", "claude-code")
_PREFIX_FAMILY = {"claude": "anthropic", "gpt": "openai", "gemini": "google"}


def _second_family(model: str, first: str, *, hyphen: bool) -> bool:
    suffix = "-" if hyphen else ""
    pattern = re.compile(r"(?:^|(?<=[^a-z0-9]))(claude|gpt|gemini)" + re.escape(suffix))
    return any(_PREFIX_FAMILY[m.group(1)] != first for m in pattern.finditer(model))


def map_detector_value(value: str) -> tuple[str, str]:
    """(family or 'unknown', reason) for one ``Detected-by`` value."""
    text = _ascii_fold(ascii_strip(value, "Section 4, Historical detector: ASCII whitespace"))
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


def _available(value: str | None) -> bool:
    """Section 4.2: a field is usable when it contains at least one character outside ASCII
    whitespace; null, empty and all-whitespace fields are not."""
    return value is not None and not ascii_blank(value, "Section 4.2, Primary metadata: ASCII whitespace")


def fix_description(*, archive_title: str | None, archive_body: str | None, has_row: bool,
                    landed_message: str) -> Description:
    """Section 4.2: "Use the archived PR title and body together when both fields contain at
    least one character outside ASCII whitespace. If the row is absent or either field is
    null, empty, or entirely ASCII whitespace, use the landed subject and the substantive
    fixing author's description from its commit body together, tagged landed_description.
    Test availability before dossier cleaning." Cleaning then decides primary evidence."""
    if has_row and _available(archive_title) and _available(archive_body):
        return _describe(archive_title, archive_body, "archived_pr")
    return _describe(landed_message.split("\n", 1)[0], message_body(landed_message), "landed_description")


#: Section 5: whole tokens, matched on line content without the diff sign.
TEST_TOKEN = re.compile(rb"(?<![A-Za-z_0-9])[A-Za-z_][A-Za-z_0-9]{2,}(?![A-Za-z_0-9])")


def identifiers(lines: Iterable[bytes]) -> set[bytes]:
    """The Section 5 token set of some lines (bytes compared case-sensitively)."""
    tokens: set[bytes] = set()
    for line in lines:
        tokens.update(TEST_TOKEN.findall(line))
    return tokens
