"""A bounded excerpt of a check-in's report text, for the persisted state row.

The full `sync_state` report text is not kept. Each check-in row keeps this
excerpt instead: what the agent said beside the state it was given. It is the
agent's own report, not a verified claim: durable claims still belong in a
finding.

The excerpt is cut at a word boundary. A hard cut at a fixed width used to
split identifiers mid-token ("each waits on #21" for a PR number with more
digits), which made the retained text misleading rather than merely short.

Credentials and accidental ciphertext/key armor blocks are scrubbed by shape
before storage. This is best effort: it catches common token formats, `age`
secret keys, armored private-key / `age` / `PGP MESSAGE` blocks, `name=value`
pairs whose name ends in a secret-looking word, and standalone high-entropy
base64/base64url blobs, not every secret or covert encoding a caller might
construct. The row sits behind the same auth as every other check-in record.

`response_text` has no length cap, and this runs on the check-in path, so every
pass in `scrub_credentials` is linear in its input and `make_report_excerpt`
bounds the scanned slice: a crafted report cannot make scrubbing slow. Nothing
here raises.
"""

from __future__ import annotations

import math
import os
import re
from collections import Counter
from typing import Optional

DEFAULT_EXCERPT_CHARS = 500
MAX_EXCERPT_CHARS = 2000
REDACTED = "[REDACTED]"
REDACTION_CATEGORIES = (
    "armor_private_key",
    "armor_ciphertext",
    "age_secret_key",
    "secret_token",
    "auth_header",
    "secret_assignment",
    "wrapped_base64",
    "opaque_blob",
)

# Text scanned beyond the kept length, counted after whitespace is collapsed
# and again after redaction (which shortens the text, so the window widens
# until the margin holds): a secret that starts inside the excerpt is seen
# for at least this many characters, more than any pattern's minimum match,
# and a token longer than the margin is still redacted from its start. Where
# the margin cannot be had, only text a margin before the window's end is kept.
_SCAN_MARGIN = 512
_WIDEN_STEPS = 4
# Raw characters read before collapsing whitespace (a multiple of the window):
# both passes over it are linear, and they bound the work on an uncapped input.
_RAW_FACTOR = 16

_ARMOR_HEADER_RE = re.compile(r"-----(BEGIN|END) ([A-Z0-9 ]{1,48})-----")
_PGP_CRC24_RE = re.compile(r"^=[A-Za-z0-9+/]{4}$")
_ARMOR_BODY_TOKEN_RE = re.compile(r"^[A-Za-z0-9+/]{12,76}={0,2}$")
_NON_WS_SPAN_RE = re.compile(r"\S+")

_AGE_SECRET_KEY_PATTERN = re.compile(
    # age secret keys (Bech32, case-insensitive).
    r"(?i)\bage-secret-key-1[qpzry9x8gf2tvdw0s3jn54khce6mua7l]{58}\b"
)
_SECRET_TOKEN_PATTERNS = (
    # Provider token shapes.
    re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,255}|github_pat_[A-Za-z0-9_]{20,255})"),
    re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_\-]{16,255}"),
    re.compile(r"\b[sr]k_(?:live|test)_[A-Za-z0-9]{10,255}"),
    re.compile(r"\bxox[abposr]-[A-Za-z0-9\-]{10,255}"),
    re.compile(r"\bxapp-[A-Za-z0-9\-]{10,255}"),
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(r"\bAIza[A-Za-z0-9_\-]{35}"),
    re.compile(r"\bglpat-[A-Za-z0-9_\-]{20,255}"),
    re.compile(r"\bhf_[A-Za-z0-9]{30,255}"),
    re.compile(r"\bnpm_[A-Za-z0-9]{36}"),
    # JWTs, and a JWT cut short by the scanned window's end (any `eyJ` base64url
    # run is redacted from its start, since its later segments may be unseen).
    re.compile(r"\beyJ[A-Za-z0-9_\-]{10,2000}(?:\.[A-Za-z0-9_\-]{0,2000}){0,2}"),
)
# Credentials inside a URL: scheme://user:pass@host (the password may hold '@').
# Scrubs the whole `user:pass` span even if a token pattern already redacted one
# half, while counting `secret_token` only when no prior redaction is inside it.
_URL_CREDENTIAL_PATTERN = re.compile(
    r"(?<=://)[^/\s:@]{1,128}:[^/\s]{1,256}(?=@[^/\s@]{1,256})"
)
_SECRET_PATTERNS = (*(_AGE_SECRET_KEY_PATTERN, *_SECRET_TOKEN_PATTERNS), _URL_CREDENTIAL_PATTERN)
# `Bearer <token>` in any case and `Basic <base64>` only capitalised, each
# needing a digit or token punctuation in the value, so "the Bearer
# authentication middleware" and "basic authentication" survive.
_BEARER = re.compile(
    r"(?i)\b(bearer\s+)(?=[A-Za-z0-9._~+/\-]{0,1023}[0-9=._~+/\-])[A-Za-z0-9._~+/\-]{12,1024}=*"
)
_BASIC = re.compile(r"\b(Basic\s+)(?=[A-Za-z0-9+/]{0,1023}(?:[0-9]|=))[A-Za-z0-9+/]{12,1024}=*")
# `name=value`, `name: value`, `"name": "value"` where the NAME ENDS in a
# secret-looking word, so `max_tokens=200000`, `test_token_refresh.py::x` and
# `password_reset.py:12` are left alone. Matching only the terminal secret word
# leaves any leading identifier prefix untouched in O(1) without backtracking.
_SECRET_NAME = (
    r"(?:token|secret|password|passwd|credentials?"
    r"|(?:api|private|access|secret|client|signing)[_-]?key)"
)
# Values are matched possessively to their end, so a long value is redacted
# whole rather than leaving its tail; the scanned window bounds the cost.
# Quoted values may hold backslash escapes, so `"ab\"cd"` is one value; a
# value that ends in a backslash (`"C:\secrets\"`) falls back to the plain
# quoted form.
_SECRET_ASSIGNMENT = re.compile(
    r"(?i)(" + _SECRET_NAME + r"[\"']?\s{0,4}[=:]\s{0,4})"
    r"(?:\"((?:[^\"\\\n]|\\.)++)\"|\"([^\"\n]++)\""
    r"|'((?:[^'\\\n]|\\.)++)'|'([^'\n]++)'|([^\s\"',;)}\]]++))"
)

# Wrapped multi-line standard-base64 runs (3+ lines of 60..76 chars, plus an
# optional `=`-padded short tail line), covering mid-window armor bodies.
_WRAPPED_B64_RUN_RE = re.compile(
    r"(?<![A-Za-z0-9+/=_\-.])"
    r"([A-Za-z0-9+/]{60,76})"
    r"(?:\s+[A-Za-z0-9+/]{60,76}){2,}"
    r"(?:\s+[A-Za-z0-9+/]{2,76}={1,2})?"
    r"(?![A-Za-z0-9+/=_\-])"
)
# Disjoint base64 alphabets: standard (+/ with optional = padding) vs URL-safe (-_).
# Never take the union: mixing '/' with '-' or '_' identifies file paths, not base64.
# Trailing sentence period `.` is permitted after a match (`(?![A-Za-z0-9+/_\-=])`).
_OPAQUE_CANDIDATE_RE = re.compile(
    r"(?<![A-Za-z0-9+/_\-.])"
    r"(?:[A-Za-z0-9+/]{80,}={0,2}(?![A-Za-z0-9+/_\-=])"
    r"|[A-Za-z0-9_\-]{80,}(?![A-Za-z0-9+/_\-]))"
)
_PUBLIC_DIGEST_OR_KEY_PREFIXES = (
    "sha256-",
    "sha384-",
    "sha512-",
    "sha256:",
    "sha384:",
    "sha512:",
    "ssh-rsa ",
    "ssh-ed25519 ",
    "ecdsa-sha2-nistp256 ",
    "ecdsa-sha2-nistp384 ",
    "ecdsa-sha2-nistp521 ",
)

_OPAQUE_BLOB_MIN_LEN = 80
_OPAQUE_TRANSITION_FLOOR = 0.42
_OPAQUE_ENTROPY_FLOOR = 4.75
_ENTROPY_SAMPLE_CAP = 256
_HEAD_ARMOR_LOOKBACK_CHARS = 1024

# Control characters (keeping tab/newline/CR for the whitespace collapse) and
# lone surrogates: Postgres jsonb rejects \u0000 and unpaired surrogates, and
# one bad character would otherwise lose the whole state row.
_UNSTORABLE = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ud800-\udfff]")
_WHITESPACE = re.compile(r"\s+")


def excerpt_chars() -> int:
    """Characters kept per check-in (UNITARES_CHECKIN_EXCERPT_CHARS).

    Default 500, the length auto-recorded outcomes already keep; 0 turns
    retention off; values above 2000 are capped.
    """
    raw = os.getenv("UNITARES_CHECKIN_EXCERPT_CHARS", "").strip()
    if not raw:
        return DEFAULT_EXCERPT_CHARS
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_EXCERPT_CHARS
    return max(0, min(MAX_EXCERPT_CHARS, value))


def _is_sensitive_armor_label(label: str, *, include_ciphertext: bool = True) -> bool:
    """Match private-key and (when requested) encrypted-payload armor, excluding PGP SIGNED MESSAGE."""
    normalized = " ".join(label.split())
    if include_ciphertext and normalized in ("AGE ENCRYPTED FILE", "PGP MESSAGE"):
        return True
    return normalized.endswith("PRIVATE KEY") or normalized.endswith("PRIVATE KEY BLOCK")


def _shannon_entropy(sample: str) -> float:
    length = len(sample)
    if length <= 1:
        return 0.0
    counts = Counter(sample)
    inv_len = 1.0 / length
    return -sum((c * inv_len) * math.log2(c * inv_len) for c in counts.values())


def _has_ciphertext_statistics(raw: str) -> bool:
    """Distinguish random/encrypted base64 from camelCase, paths, hex, and repeats."""
    sample = raw[:_ENTROPY_SAMPLE_CAP]
    length = len(sample)
    if length < 2:
        return False

    has_lower = False
    has_upper = False
    has_digit = False
    transitions = 0
    prev_cls = -1

    for ch in sample:
        if "a" <= ch <= "z":
            cls = 0
            has_lower = True
        elif "A" <= ch <= "Z":
            cls = 1
            has_upper = True
        elif "0" <= ch <= "9":
            cls = 2
            has_digit = True
        else:
            cls = 3
        if prev_cls != -1 and cls != prev_cls:
            transitions += 1
        prev_cls = cls

    if not (has_lower and has_upper and has_digit):
        return False
    if (transitions / (length - 1)) < _OPAQUE_TRANSITION_FLOOR:
        return False
    return _shannon_entropy(sample) >= _OPAQUE_ENTROPY_FLOOR


def _find_head_truncated_body_start(text: str, floor: int, end_header_start: int) -> Optional[int]:
    """Bounded O(1) lookback before an unmatched END header for contiguous armor lines.

    Preserves any preceding prose (e.g. 'stderr:\\n<b64>\\n-----END ...-----'),
    supports RFC 4880 '=xxxx' CRC24 lines, and leaves prose mentions such as
    'Removed stray footer -----END PRIVATE KEY-----' untouched.
    """
    win_start = max(floor, end_header_start - _HEAD_ARMOR_LOOKBACK_CHARS)
    slice_text = text[win_start:end_header_start]
    spans = list(_NON_WS_SPAN_RE.finditer(slice_text))
    if not spans:
        return None

    # Allow an optional trailing OpenPGP CRC24 checksum token (`=xxxx`).
    idx = len(spans) - 1
    if _PGP_CRC24_RE.fullmatch(spans[idx].group(0)) is not None:
        idx -= 1

    body_tokens: list[str] = []
    first_start: Optional[int] = None
    while idx >= 0:
        tok = spans[idx].group(0)
        if _ARMOR_BODY_TOKEN_RE.fullmatch(tok) is None:
            break
        body_tokens.append(tok.rstrip("="))
        first_start = win_start + spans[idx].start()
        idx -= 1

    if first_start is None:
        return None
    joined = "".join(reversed(body_tokens))
    if len(joined) < 32 or not _has_ciphertext_statistics(joined):
        return None
    return first_start


def _tail_looks_like_unclosed_armor(label: str, text: str, header_end: int) -> bool:
    """Decide whether an unclosed BEGIN header starts a truncated armor block vs inline prose."""
    if label.endswith("PRIVATE KEY") or label.endswith("PRIVATE KEY BLOCK"):
        return True
    tail = text[header_end:header_end + 256]
    stripped = tail.strip()
    if not stripped:
        return True
    first_spans = [m.group(0) for _, m in zip(range(3), _NON_WS_SPAN_RE.finditer(stripped))]
    if not first_spans:
        return True
    first = first_spans[0]
    if first in ("Version:", "Comment:", "Hash:", "Charset:") or first.startswith("YWdlLWVuY3J5cHRpb24"):
        return True
    if _ARMOR_BODY_TOKEN_RE.fullmatch(first) is not None and (
        first.endswith("=") or len(first) >= 40 or _has_ciphertext_statistics(first)
    ):
        return True
    # Repeated BEGIN headers or short test placeholders without prose punctuation.
    if first.startswith("-----BEGIN") or (
        len(first_spans) >= 2 and first_spans[1].startswith("-----BEGIN")
    ):
        return True
    return False


def _armor_category(label: str) -> str:
    if label in ("AGE ENCRYPTED FILE", "PGP MESSAGE"):
        return "armor_ciphertext"
    return "armor_private_key"


def _bump(counts: Optional[dict[str, int]], category: str, delta: int = 1) -> None:
    if counts is not None and delta > 0:
        counts[category] = counts.get(category, 0) + delta


def _scrub_armor_blocks(
    text: str,
    *,
    include_ciphertext: bool = True,
    counts: Optional[dict[str, int]] = None,
) -> str:
    """Linear-time redaction of PEM/PGP private keys and age/PGP ciphertext blocks."""
    if "-----" not in text:
        return text

    headers = [
        (m.start(), m.end(), m.group(1), " ".join(m.group(2).split()))
        for m in _ARMOR_HEADER_RE.finditer(text)
        if _is_sensitive_armor_label(m.group(2), include_ciphertext=include_ciphertext)
    ]
    if not headers:
        return text

    end_indices: dict[str, list[int]] = {}
    for h_idx, (_, _, h_kind, h_label) in enumerate(headers):
        if h_kind == "END":
            end_indices.setdefault(h_label, []).append(h_idx)
    end_cursor: dict[str, int] = {lbl: 0 for lbl in end_indices}

    out: list[str] = []
    cursor = 0
    idx = 0
    total = len(headers)
    while idx < total:
        start, end, kind, label = headers[idx]
        if start < cursor:
            idx += 1
            continue
        if kind == "END":
            lookback_floor = max(cursor, headers[idx - 1][1] if idx > 0 else 0)
            body_start = _find_head_truncated_body_start(text, lookback_floor, start)
            if body_start is not None:
                out.append(text[cursor:body_start])
                out.append(REDACTED)
                _bump(counts, _armor_category(label))
                cursor = end
            idx += 1
            continue

        # kind == "BEGIN": find next matching END for the same normalized label in O(1) amortized time.
        match_scan: Optional[int] = None
        label_ends = end_indices.get(label)
        if label_ends is not None:
            c = end_cursor[label]
            while c < len(label_ends) and label_ends[c] <= idx:
                c += 1
            end_cursor[label] = c
            if c < len(label_ends):
                match_scan = label_ends[c]

        if match_scan is not None:
            match_end = headers[match_scan][1]
            out.append(text[cursor:start])
            out.append(REDACTED)
            _bump(counts, _armor_category(label))
            cursor = match_end
            idx = match_scan + 1
        elif _tail_looks_like_unclosed_armor(label, text, end):
            out.append(text[cursor:start])
            out.append(REDACTED)
            _bump(counts, _armor_category(label))
            cursor = len(text)
            break
        else:
            # Inline prose mention of an unclosed BEGIN marker (e.g. documentation).
            idx += 1

    if cursor < len(text):
        out.append(text[cursor:])
    return "".join(out)


def _replace_wrapped_b64_run(match: re.Match) -> str:
    full = match.group(0)
    lines = full.split()
    if len(lines) < 3:
        return full
    line_len = len(lines[0])
    # Every non-final line must match the wrap width; final line must either
    # match the wrap width or carry explicit '=' base64 padding.
    if any(len(line) != line_len for line in lines[:-1]):
        return full
    last = lines[-1]
    if len(last) != line_len and not last.endswith("="):
        return full
    joined = "".join(lines).rstrip("=")
    if _has_ciphertext_statistics(joined):
        return REDACTED
    return full


def _replace_opaque_candidate(match: re.Match) -> str:
    tok = match.group(0)
    src = match.string
    start = match.start()

    # Preserve URL scheme://host/path spans (`https://...` leaves `:` before `//`).
    if tok.startswith("//") and start > 0 and src[start - 1] == ":":
        return tok

    # Preserve public integrity digests (SRI / OCI `sha512-...`, `sha256:...`) and SSH pubkeys.
    # When an SRI base64 body has neither '+' nor '/', `sha512-` is absorbed into `tok` itself.
    prefix_slice = src[max(0, start - 24):start].lower()
    if prefix_slice.endswith(_PUBLIC_DIGEST_OR_KEY_PREFIXES) or tok.lower().startswith(
        ("sha256-", "sha384-", "sha512-")
    ):
        return tok

    stripped = tok.rstrip("=")
    if len(stripped) < _OPAQUE_BLOB_MIN_LEN:
        return tok

    # Without '+' or '=' padding, dense '/' separators indicate an extensionless
    # path or git ref rather than 1-in-64 random base64 symbols.
    if "/" in stripped and "+" not in stripped and "=" not in tok:
        if stripped.count("/") > max(2, len(stripped) // 24):
            return tok

    if _has_ciphertext_statistics(stripped):
        return REDACTED
    return tok


def _scrub_opaque_blobs(
    text: str,
    *,
    counts: Optional[dict[str, int]] = None,
) -> str:
    """C-regex candidate scan for wrapped base64 runs and standalone opaque blobs."""
    if len(text) < _OPAQUE_BLOB_MIN_LEN:
        return text

    def _on_wrapped(match: re.Match) -> str:
        replaced = _replace_wrapped_b64_run(match)
        if replaced == REDACTED:
            _bump(counts, "wrapped_base64")
        return replaced

    def _on_opaque(match: re.Match) -> str:
        replaced = _replace_opaque_candidate(match)
        if replaced == REDACTED:
            _bump(counts, "opaque_blob")
        return replaced

    text = _WRAPPED_B64_RUN_RE.sub(_on_wrapped, text)
    return _OPAQUE_CANDIDATE_RE.sub(_on_opaque, text)


def _looks_secret(value: str, *, assignment: bool) -> bool:
    # `name=value` and quoted values are deliberate assignments, redacted at
    # any length (`password=hunter2`). After a bare colon the value may be
    # prose ("The token: refreshed correctly"), so it must be at least 8
    # characters and also carry a digit or be long.
    if assignment:
        return True
    if len(value) < 8:
        return False
    return any(c.isdigit() for c in value) or len(value) >= 20


def _redact_assignment(
    match: re.Match,
    counts: Optional[dict[str, int]] = None,
) -> str:
    double = match.group(2) if match.group(2) is not None else match.group(3)
    single = match.group(4) if match.group(4) is not None else match.group(5)
    value = double or single or match.group(6) or ""
    if value in (REDACTED, "[REDACTED"):
        return match.group(0)
    quoted = match.group(6) is None
    if not _looks_secret(value, assignment=quoted or "=" in match.group(1)):
        return match.group(0)
    if REDACTED not in value:
        _bump(counts, "secret_assignment")
    if double is not None:
        return f'{match.group(1)}"{REDACTED}"'
    if single is not None:
        return f"{match.group(1)}'{REDACTED}'"
    return match.group(1) + REDACTED


def scrub_credentials_with_counts(
    text: str,
    *,
    scrub_opaque_blobs: bool = True,
) -> tuple[str, dict[str, int]]:
    """Scrub sensitive spans in fixed precedence order and return non-zero category counts."""
    raw_counts: dict[str, int] = {}
    text = _scrub_armor_blocks(
        text,
        include_ciphertext=scrub_opaque_blobs,
        counts=raw_counts,
    )
    text, n_age = _AGE_SECRET_KEY_PATTERN.subn(REDACTED, text)
    _bump(raw_counts, "age_secret_key", n_age)
    for pattern in _SECRET_TOKEN_PATTERNS:
        text, n_tok = pattern.subn(REDACTED, text)
        _bump(raw_counts, "secret_token", n_tok)
    if "://" in text and "@" in text:
        def _redact_url_cred(m: re.Match) -> str:
            if REDACTED not in m.group(0):
                _bump(raw_counts, "secret_token")
            return REDACTED

        text = _URL_CREDENTIAL_PATTERN.sub(_redact_url_cred, text)
    if "bearer" in text.lower():
        text, n_bearer = _BEARER.subn(lambda m: m.group(1) + REDACTED, text)
        _bump(raw_counts, "auth_header", n_bearer)
    if "Basic" in text:
        text, n_basic = _BASIC.subn(lambda m: m.group(1) + REDACTED, text)
        _bump(raw_counts, "auth_header", n_basic)
    if "=" in text or ":" in text:
        text = _SECRET_ASSIGNMENT.sub(
            lambda m: _redact_assignment(m, raw_counts),
            text,
        )
    if scrub_opaque_blobs:
        text = _scrub_opaque_blobs(text, counts=raw_counts)
    ordered = {
        cat: raw_counts[cat]
        for cat in REDACTION_CATEGORIES
        if raw_counts.get(cat, 0) > 0
    }
    return text, ordered


def scrub_credentials(text: str, *, scrub_opaque_blobs: bool = True) -> str:
    scrubbed, _ = scrub_credentials_with_counts(
        text,
        scrub_opaque_blobs=scrub_opaque_blobs,
    )
    return scrubbed


def count_report_excerpt_redactions(
    text: Optional[str],
    limit: Optional[int] = None,
) -> dict[str, int]:
    """Count redacted spans across the scanned excerpt window. Never raises.

    Uses the exact widening window of `make_report_excerpt` so secrets or opaque
    blobs past the truncation point (within `_SCAN_MARGIN`) are still counted,
    and returns `{}` when retention is disabled (`limit < 2`) or input is clean.
    """
    try:
        if not text or not isinstance(text, str):
            return {}
        limit = excerpt_chars() if limit is None else limit
        if limit < 2:
            return {}
        window_end = limit + _SCAN_MARGIN
        raw_end = window_end * _RAW_FACTOR
        flat = _WHITESPACE.sub(" ", _UNSTORABLE.sub("", text[:raw_end])).strip()
        if not flat:
            return {}
        end = window_end
        counts: dict[str, int] = {}
        for step in range(_WIDEN_STEPS + 1):
            collapsed, counts = scrub_credentials_with_counts(flat[:end])
            if len(collapsed.strip()) >= window_end or end >= len(flat) or step == _WIDEN_STEPS:
                break
            end *= 2
        return counts
    except Exception:
        return {}


def make_report_excerpt(text: Optional[str], limit: Optional[int] = None) -> Optional[str]:
    """Scrubbed, whitespace-collapsed excerpt of at most `limit` characters.

    None when there is no text, retention is off, or anything goes wrong. A
    longer text is cut at the last whitespace that fits and ends with "…"; a
    single word longer than the limit is cut at the limit.
    """
    try:
        if not text or not isinstance(text, str):
            return None
        limit = excerpt_chars() if limit is None else limit
        if limit < 2:
            return None
        window_end = limit + _SCAN_MARGIN
        raw_end = window_end * _RAW_FACTOR
        flat = _WHITESPACE.sub(" ", _UNSTORABLE.sub("", text[:raw_end])).strip()
        # Widen by doubling, up to the whole raw read (16 windows); `end` is
        # always the extent actually scrubbed.
        end = window_end
        for step in range(_WIDEN_STEPS + 1):
            collapsed = scrub_credentials(flat[:end]).strip()
            if len(collapsed) >= window_end or end >= len(flat) or step == _WIDEN_STEPS:
                break
            end *= 2
        if not collapsed:
            return None
        more = len(flat) > end or len(text) > raw_end
        if not more and len(collapsed) <= limit:
            return collapsed
        room = limit - 1  # leave space for the ellipsis
        # Unseen text follows the window unless the raw read ended on
        # whitespace with nothing collapsed left over.
        open_tail = len(flat) > end or (
            len(text) > raw_end and not text[raw_end - 1:raw_end].isspace()
        )
        if open_tail and len(collapsed) < window_end:
            room = min(room, len(collapsed) - _SCAN_MARGIN)
            if room < 1:
                return None
        cut = collapsed.rfind(" ", 0, room + 1)
        head = collapsed[:cut] if cut > 0 else collapsed[:room]
        return head.rstrip() + "…"
    except Exception:
        return None
