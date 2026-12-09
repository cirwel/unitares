"""The single identity matcher of Section 12, "Identity screening, validation, and blinding".

One frozen matcher screens reviewer material and card text and redacts
reviewer fields. All patterns compile with ``re.ASCII | re.IGNORECASE``. A
bounded token has ``(?<![A-Za-z0-9_])`` before it and ``(?![A-Za-z0-9_])``
after it; literal values are escaped with ``re.escape``.

Scanning chooses the leftmost match, then the longest at the same start, then
ascending UTF-8 pattern bytes, consumes through its end and continues.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Sequence

from scripts.eval.cross_review_study.core import (
    J,
    PINS,
    SpecGap,
    StudyError,
    sha256_text,
)

FLAGS = re.ASCII | re.IGNORECASE
BOUND_BEFORE = r"(?<![A-Za-z0-9_])"
BOUND_AFTER = r"(?![A-Za-z0-9_])"

LITERAL_SUBSTRINGS = (
    "anthropic", "claude", "openai", "open-ai", "open ai", "chatgpt", "codex", "gpt-",
    "google", "gemini", "antigravity", "unitares", "cirwel",
)
URL_PATTERN = r"https?://[^\s<>\"'\x60)]+"
LOCAL_AUTHORITY = r"(?:localhost|127\.0\.0\.1|0\.0\.0\.0|\[::1\])(?::[0-9]+)?"
GIT_SSH_PATTERNS = (r"git@github\.com:[^\s<>\"'\x60)]+", r"(?:git|ssh)://[^\s<>\"'\x60)]+")
PR_TOKEN = BOUND_BEFORE + r"#[0-9]+" + BOUND_AFTER
MIXED_HEX = (BOUND_BEFORE + r"(?=[0-9a-f]*[0-9])(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}"
             + BOUND_AFTER)
PURE_HEX = BOUND_BEFORE + r"(?:[0-9]{7,40}|[a-f]{7,40})" + BOUND_AFTER
UUID = (BOUND_BEFORE + r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
        + BOUND_AFTER)
EMAIL = r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"

#: The rule text frozen with the matcher (Section 12 asks to freeze it).
RULE_TEXT = (
    "Section 12 identity matcher v0: literal substrings anthropic, claude, openai, open-ai, "
    "open ai, chatgpt, codex, gpt-, google, gemini, antigravity, unitares, cirwel and the three "
    "requested pins; bounded agy; HTTP(S) URLs unless the whole authority is local; git@github.com "
    "and git/ssh URLs; bounded #N; bounded 7-40 hex tokens with a digit and a letter; bounded "
    "all-letter or all-digit 7-40 hex tokens that prefix an in-window numbered frame landing SHA or "
    "its first parent; bounded UUIDs; emails; archive author_emails as literals; archive "
    "author_logins and config host_ids as bounded literals, bare and with one leading @. Leftmost, "
    "then longest, then ascending UTF-8 pattern bytes; consume and continue."
)


@dataclass(frozen=True)
class Pattern:
    pid: str
    source: str
    filter: str | None  # None, "url_authority", or "sha_prefix"

    def compiled(self) -> re.Pattern[str]:
        return re.compile(self.source, FLAGS)


@dataclass(frozen=True)
class Match:
    start: int
    end: int
    pid: str
    source: str


def expand_matcher(*, author_emails: Iterable[str], author_logins: Iterable[str],
                   host_ids: Iterable[str], sha_inventory: Iterable[str],
                   sha_ambiguous: Iterable[str] = ()) -> dict[str, Any]:
    """Build the frozen, expanded matcher document.

    ``sha_inventory`` holds the SHAs that are in-window numbered frame landings (or
    their first parents) under every literal reading of that phrase;
    ``sha_ambiguous`` holds those that are so under some readings only (see
    ``sha_inventory_for_frame``). A pure hex token that prefixes only an
    ambiguous SHA makes the matcher refuse.
    """
    patterns: list[dict[str, Any]] = []

    def add(pid: str, source: str, filter_: str | None = None) -> None:
        patterns.append({"id": pid, "source": source, "filter": filter_})

    for literal in LITERAL_SUBSTRINGS:
        add(f"literal:{literal}", re.escape(literal))
    for family in sorted(PINS):
        add(f"pin:{family}", re.escape(PINS[family]))
    add("token:agy", BOUND_BEFORE + re.escape("agy") + BOUND_AFTER)
    add("url:http", URL_PATTERN, "url_authority")
    add("url:git_at_github", GIT_SSH_PATTERNS[0])
    add("url:git_ssh", GIT_SSH_PATTERNS[1])
    add("token:pr", PR_TOKEN)
    add("token:hex_mixed", MIXED_HEX)
    add("token:hex_sha_prefix", PURE_HEX, "sha_prefix")
    add("token:uuid", UUID)
    add("email", EMAIL)
    emails = sorted({e for e in author_emails if isinstance(e, str) and e})
    logins = sorted({x for x in author_logins if isinstance(x, str) and x})
    hosts = sorted({x for x in host_ids if isinstance(x, str) and x})
    for email in emails:
        add(f"archive_email:{email}", re.escape(email))
    for login in logins:
        add(f"archive_login:{login}", BOUND_BEFORE + re.escape(login) + BOUND_AFTER)
        add(f"archive_login_at:{login}", BOUND_BEFORE + re.escape("@" + login) + BOUND_AFTER)
    for host in hosts:
        add(f"host_id:{host}", BOUND_BEFORE + re.escape(host) + BOUND_AFTER)
        add(f"host_id_at:{host}", BOUND_BEFORE + re.escape("@" + host) + BOUND_AFTER)
    shas = sorted({s.lower() for s in sha_inventory})
    ambiguous = sorted({s.lower() for s in sha_ambiguous} - set(shas))
    for sha in shas + ambiguous:
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise StudyError(f"SHA inventory entry is not a full SHA-1 object ID: {sha!r}")
    ids = [p["id"] for p in patterns]
    if len(set(ids)) != len(ids):
        raise StudyError("duplicate matcher pattern IDs")
    document = {
        "version": 0,
        "rule_text": RULE_TEXT,
        "flags": "re.ASCII|re.IGNORECASE",
        "patterns": patterns,
        "metadata_sources": {"author_emails": emails, "author_logins": logins, "host_ids": hosts},
        "sha_prefix_inventory": shas,
        "sha_prefix_ambiguous": ambiguous,
    }
    document["digests"] = {
        "rule_text_sha256": sha256_text(RULE_TEXT),
        "patterns_sha256": sha256_text(J(patterns)),
        "metadata_sha256": sha256_text(J(document["metadata_sources"])),
        "sha_prefix_inventory_sha256": sha256_text(J(shas)),
        "sha_prefix_ambiguous_sha256": sha256_text(J(ambiguous)),
    }
    return document


def matcher_sha256(document: Mapping[str, Any]) -> str:
    return sha256_text(J(document))


class Matcher:
    """Compiled frozen matcher."""

    def __init__(self, document: Mapping[str, Any]) -> None:
        self.document = document
        self.patterns = [Pattern(p["id"], p["source"], p["filter"]) for p in document["patterns"]]
        self._compiled = [(p, p.compiled()) for p in self.patterns]
        self._local = re.compile(LOCAL_AUTHORITY, FLAGS)
        self._shas = tuple(document["sha_prefix_inventory"])
        self._ambiguous = tuple(document.get("sha_prefix_ambiguous", ()))
        self._url = re.compile(URL_PATTERN, FLAGS)

    # -- filters -----------------------------------------------------------

    def _url_exempt(self, url: str) -> bool:
        rest = url.split("://", 1)[1]
        authority = re.split(r"[/?#]", rest, maxsplit=1)[0]
        return self._local.fullmatch(authority) is not None

    def _is_sha_prefix(self, token: str) -> bool:
        lowered = token.lower()
        if any(sha.startswith(lowered) for sha in self._shas):
            return True
        if any(sha.startswith(lowered) for sha in self._ambiguous):
            raise SpecGap("Section 12, Identity screening: SHA-prefix inventory",
                          f"token {token!r} prefixes a SHA that is an 'in-window numbered frame "
                          "landing' (or its first parent) under some readings only: a landing "
                          "with a duplicate or excluded PR number, or a numbered merge")
        return False

    def _accept(self, pattern: Pattern, text: str, match: re.Match[str]) -> bool:
        if pattern.filter is None:
            return True
        if pattern.filter == "url_authority":
            if not self._url_exempt(match.group(0)):
                return True
            self._check_nested_url(text, match)
            return False
        if pattern.filter == "sha_prefix":
            return self._is_sha_prefix(match.group(0))
        raise StudyError(f"unknown matcher filter {pattern.filter!r}")

    def _check_nested_url(self, text: str, match: re.Match[str]) -> None:
        """An exempt URL token that contains a non-exempt inner HTTP(S) URL.

        Section 12 says to find ``https?://...`` and match it unless its whole
        authority is local, and that an exempt URL remains subject to the
        other identity rules. It does not say whether the URL rule itself is
        re-applied at later starts inside an exempt token, so a token such as
        ``http://localhost:1/?next=https://other.example/`` has two readings.
        """
        inner = self._url.search(text, match.start() + 1)
        while inner is not None and inner.start() < match.end():
            if not self._url_exempt(inner.group(0)):
                raise SpecGap(
                    "Section 12, Identity screening: URL rule",
                    "an exempt local URL token contains a non-exempt inner http(s) URL; the "
                    "text does not say whether the URL rule re-applies inside an exempt token: "
                    f"{match.group(0)!r}")
            inner = self._url.search(text, inner.start() + 1)

    # -- scanning ----------------------------------------------------------

    def _next(self, pattern: Pattern, regex: re.Pattern[str], text: str,
              pos: int) -> re.Match[str] | None:
        start = pos
        while start <= len(text):
            found = regex.search(text, start)
            if found is None:
                return None
            if self._accept(pattern, text, found):
                return found
            start = found.start() + 1
        return None

    def scan(self, text: str) -> list[Match]:
        matches: list[Match] = []
        pos = 0
        while pos <= len(text):
            best: tuple[int, int, bytes, Pattern, re.Match[str]] | None = None
            for pattern, regex in self._compiled:
                found = self._next(pattern, regex, text, pos)
                if found is None:
                    continue
                key = (found.start(), -(found.end() - found.start()),
                       pattern.source.encode("utf-8"))
                if best is None or key < best[:3]:
                    best = (*key, pattern, found)
            if best is None:
                break
            _, _, _, pattern, found = best
            matches.append(Match(found.start(), found.end(), pattern.pid, pattern.source))
            pos = found.end() if found.end() > found.start() else found.end() + 1
        return matches

    def has_match(self, text: str) -> bool:
        return bool(self.scan(text))

    def redact(self, text: str) -> tuple[str, list[Match]]:
        """Replace each identity match with a single ``~``."""
        found = self.scan(text)
        if not found:
            return text, []
        pieces = []
        cursor = 0
        for match in found:
            pieces.append(text[cursor:match.start])
            pieces.append("~")
            cursor = match.end
        pieces.append(text[cursor:])
        return "".join(pieces), found


def sha_inventory_for_frame(landings: Sequence[Any]) -> list[str]:
    """Landing SHAs and their first-parent SHAs."""
    shas: set[str] = set()
    for landing in landings:
        shas.add(landing.sha)
        if landing.parents:
            shas.add(landing.parents[0])
    return sorted(shas)


def sha_inventory_readings(certain: Sequence[Any], possible: Sequence[Any]) -> tuple[list[str], list[str]]:
    """Section 12: "a prefix of an in-window numbered frame landing SHA or that landing's
    first-parent SHA". The frame excludes duplicate PR numbers, merges and PRs 2720
    and 2721, and the text does not say whether those excluded but numbered in-window
    landings are "frame landings". ``certain`` are landings under every reading (the
    source units), ``possible`` every numbered in-window first-parent landing.
    Returns (inventory, ambiguous)."""
    inventory = sha_inventory_for_frame(certain)
    everything = sha_inventory_for_frame(possible)
    return inventory, sorted(set(everything) - set(inventory))
