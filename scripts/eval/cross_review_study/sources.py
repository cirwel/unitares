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
    if not text:
        return []
    value = detection_fields(text).get("defect-in")
    return [value] if value else []


def hex_prefixes(value: str) -> list[str]:
    """Hex runs of 7 to 40 digits inside a Defect-in value."""
    return [run for run in _HEX_RUN.findall(value) if 7 <= len(run) <= 40]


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


def last_model_line(body: str | None) -> str | None:
    if not body:
        return None
    last = None
    for line in text_lines(body):
        match = _MODEL_LINE.match(line)
        if match:
            last = match.group(1).strip()
    return last


def model_lines(message: str) -> list[str]:
    return [m.group(1).strip() for line in text_lines(message_body(message))
            for m in [_MODEL_LINE.match(line)] if m]


def coauthor_lines(message: str) -> list[str]:
    return [m.group(1).strip() for line in text_lines(message_body(message))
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
    """Section 4.6, refusing where two literal readings diverge.

    Declarations are the archived PR body's last standalone ``Model:`` line,
    the landing subject's ``[model:...]`` tags, every column-zero ``Model:``
    line of the landing body (the repository's squash body carries the PR's
    ``Model:`` signature as a paragraph above the co-author trailers, see
    docs/operations/github-workflow-conventions.md), and archived PR commit
    ``Model:`` trailers.
    """
    basis: list[str] = []
    declared: list[str] = []
    pr_model = last_model_line(archived_body)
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
    landing_models = model_lines(landing_message)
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

    coauthors = coauthor_lines(landing_message) + archive_coauthors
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


def detector_family(*, fix_pr_body: str | None, landed_message: str) -> tuple[str, str]:
    present: list[tuple[str, str, str, str]] = []
    for source, text in (("fix_pr_body", fix_pr_body), ("landed_message", landed_message)):
        if text is None:
            continue
        value = detection_fields(text).get("detected-by")
        if value is None:
            continue
        family, reason = map_detector_value(value)
        present.append((source, value, family, reason))
    if not present:
        return "unknown", "no_detected_by_field"
    families = {item[2] for item in present}
    basis = ";".join(f"{s}:{r}" for s, _, _, r in present)
    if len(families) == 1 and "unknown" not in families:
        return families.pop(), basis
    return "unknown", basis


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


def clean_description(text: str) -> list[str]:
    if "\r" in text:
        raise SpecGap("Section 5 / Section 12 DESCRIPTION", "the fix description contains CR; "
                      "line splitting of CR text is unspecified")
    lines = text_lines(text)
    out: list[str] = []
    skip_level: int | None = None
    fence = ""
    for index, line in enumerate(lines):
        run = _FENCE.match(line)
        heading = None if fence else _ATX.match(line)
        if heading:
            level = len(heading.group(1))
            if skip_level is not None and level <= skip_level:
                skip_level = None
            if skip_level is None and _term_in(heading.group(2) or ""):
                skip_level = level
                continue
        elif not fence and index + 1 < len(lines) and line.strip() and _SETEXT.match(lines[index + 1]) \
                and not _FENCE.match(line):
            if _term_in(line):
                raise SpecGap("Section 5, Dossier: setext headings",
                              f"line {line!r} may be a setext heading containing a stripping term")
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
            continue
        out.append(line)
    return out


@dataclass
class Description:
    title: str
    body: str
    source: str  # "archived_pr" or "landed_description"
    lines: list[str]
    has_primary_evidence: bool


def fix_description(*, archive_title: str | None, archive_body: str | None, has_row: bool,
                    landed_message: str) -> Description:
    if has_row and (archive_title is None) != (archive_body is None):
        raise SpecGap("Section 4.2, Primary metadata",
                      "the archived PR row has exactly one of title and body; the text does not "
                      "say whether the fallback to the landed description applies per field")
    if has_row and archive_title is not None:
        title, body, source = archive_title, archive_body or "", "archived_pr"
    else:
        title = landed_message.split("\n", 1)[0]
        body = message_body(landed_message)
        source = "landed_description"
    title_lines = clean_description(title)
    body_lines = clean_description(body)
    return Description(title, body, source, title_lines + body_lines,
                       any(line.strip() for line in body_lines))


def identifiers(lines: Iterable[bytes]) -> set[bytes]:
    tokens: set[bytes] = set()
    for line in lines:
        tokens.update(re.findall(rb"[A-Za-z_][A-Za-z_0-9]{2,}", line))
    return tokens
