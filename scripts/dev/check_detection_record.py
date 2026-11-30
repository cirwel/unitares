#!/usr/bin/env python3
"""Check that a fix PR records who noticed the defect it fixes.

The 2026-11-17 census of EISV instrument changes found that the record says
what changed and why, but not who noticed that an earlier change was wrong:
no commit in the history named a detection. Silence there reads both as
"no defect" and as "not written down". A PR whose body classifies it as a fix
(the same rule as `scripts/ops/pr-babysitter.sh`: it states a classification,
and every one it states is `fix`) therefore carries a detection block, placed
directly above its provenance signature:

    Defect-in: <the change that introduced it: #N, a commit, an era id> | unknown
    Detected-by: operator | agent:<uuid> | check:<name> | external:<who> | unknown
    Detection-trigger: unprompted | prompted | automated | unknown
    Detected-at: <YYYY-MM-DD or ISO time> | unknown
    Detection-record: <shared-memory discovery id> | none
    Prompted-by: operator | agent:<uuid> | unknown     (required when prompted)

Values hold no backticks or angle brackets, which the merge queue's squash
copy leaves out, so every accepted value lands in the merged commit.
`unknown` is always accepted: the check asks for an honest record, not for
knowledge the author lacks. Lines inside fenced code blocks and block quotes
do not count, so a quoted example cannot satisfy it. The values are
self-reported, like the `Model:` line; the merge queue copies the block into
the squash commit beside the signature.

Any PR, of any classification, may also name the shared-memory findings it
acts on, one line each:

    Resolves-finding: <discovery id>     this PR fully fixes the finding
    Addresses-finding: <discovery id>    this PR fixes part of it

The id is the finding's ISO-time discovery id. The same id may not appear
under both. Deployment tooling reads the lines from the merged PR body (a body
edited after its merge is ignored) and links each finding to its fix once the
merge commit is in the live build. A line never closes a finding: closing it
as fix_verified still needs an observed effect.

Usage: check_detection_record.py [--body-file FILE]   (default: $PR_BODY, else stdin)
Exit 0 when the PR is not a fix or its block is complete and every finding
line is well formed; 1 otherwise.
"""

from __future__ import annotations

import argparse
import datetime
import os
import re
import sys

REQUIRED = ("Defect-in", "Detected-by", "Detection-trigger", "Detected-at", "Detection-record")
OPTIONAL = ("Prompted-by",)
FIELDS = REQUIRED + OPTIONAL

# Same pattern as the babysitter's readiness route.
_CLASSIFICATION = re.compile(r"\b(?:classification|class)\s*:\s*[*` ]*(fix|capability)\b", re.IGNORECASE)
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_FIELD = re.compile(r"^(" + "|".join(re.escape(f) for f in FIELDS) + r"):[ \t]*(.*?)[ \t]*$", re.IGNORECASE)
_FINDING = re.compile(r"^(Resolves|Addresses)-finding:[ \t]*(.*?)[ \t]*$", re.IGNORECASE)
# A discovery id is the ISO time it was stored: 2026-11-28T14:29:38.517716+00:00.
# Older rows carry no offset.
_DISCOVERY_ID = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.\d{1,6})?(?:Z|[+-](\d{2}):(\d{2}))?$")
_UUID = r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}"
_TOKEN = r"[A-Za-z0-9][A-Za-z0-9._/+:@#-]{0,99}"

_VALID = {
    "defect-in": re.compile(r"^(?!\s)[^\r\n`<>]{1,200}$"),
    "detected-by": re.compile(
        rf"^(?:operator|unknown|agent:{_UUID}|check:{_TOKEN}|external:(?!\s)[^\r\n`<>]{{1,100}})$", re.IGNORECASE),
    "detection-trigger": re.compile(r"^(?:unprompted|prompted|automated|unknown)$", re.IGNORECASE),
    "detected-at": re.compile(
        r"^(?:unknown|(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::(\d{2})(?:\.\d+)?)?"
        r"(?:Z|[+-](\d{2}):?(\d{2}))?)?)$",
        re.IGNORECASE),
    "detection-record": re.compile(rf"^(?:none|unknown|{_TOKEN})$", re.IGNORECASE),
    "prompted-by": re.compile(rf"^(?:operator|unknown|agent:{_UUID})$", re.IGNORECASE),
}

_HINT = {
    "defect-in": "a PR (#N), commit, era id, or `unknown` (no backticks or angle brackets)",
    "detected-by": "`operator`, `agent:<uuid>`, `check:<name>`, `external:<who>` (no backticks or angle brackets), or `unknown`",
    "detection-trigger": "`unprompted`, `prompted`, `automated`, or `unknown`",
    "detected-at": "a date (YYYY-MM-DD), an ISO time, or `unknown`",
    "detection-record": "a shared-memory discovery id, `none`, or `unknown`",
    "prompted-by": "`operator`, `agent:<uuid>`, or `unknown`",
}


def is_fix(body: str) -> bool:
    """True when the body states a classification and every one it states is `fix`."""
    found = [m.group(1).lower() for m in _CLASSIFICATION.finditer(body or "")]
    return bool(found) and all(c == "fix" for c in found)


def _plain_lines(body: str):
    """Lines outside fenced code and block quotes, where a quoted example lives."""
    fence = ""
    for line in (body or "").splitlines():
        run = _FENCE.match(line)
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
        yield line


def detection_fields(body: str) -> dict[str, str]:
    """The last value of each detection field, outside fenced code and block quotes."""
    fields: dict[str, str] = {}
    for line in _plain_lines(body):
        match = _FIELD.match(line)
        if match:
            fields[match.group(1).lower()] = match.group(2)
    return fields


def finding_lines(body: str) -> list[tuple[str, str]]:
    """(kind, value) for each Resolves-/Addresses-finding line, in order; kind is lower case."""
    return [(m.group(1).lower(), m.group(2)) for m in map(_FINDING.match, _plain_lines(body)) if m]


def is_discovery_id(value: str) -> bool:
    """True when the value has a discovery id's shape and names a real instant.

    The shape alone lets 2026-02-30 or hour 25 through, which no stored row can
    carry, so the date, time and offset are checked against the calendar too.
    """
    match = _DISCOVERY_ID.match(value)
    if not match:
        return False
    year, month, day, hour, minute, second, off_h, off_m = match.groups()
    try:
        datetime.datetime(int(year), int(month), int(day), int(hour), int(minute), int(second))
    except ValueError:
        return False
    return off_h is None or (int(off_h) <= 23 and int(off_m) <= 59)


def _real_instant(value: str) -> bool:
    """For a `Detected-at:` value that has the right shape: `unknown`, or a date and time on the calendar."""
    match = _VALID["detected-at"].match(value)
    if not match or match.group(1) is None:
        return True
    year, month, day, hour, minute, second, off_h, off_m = match.groups()
    try:
        datetime.datetime(int(year), int(month), int(day), int(hour or 0), int(minute or 0), int(second or 0))
    except ValueError:
        return False
    return off_h is None or (int(off_h) <= 23 and int(off_m) <= 59)


def finding_problems(body: str) -> list[str]:
    """What is wrong with the PR's finding lines; empty when they pass or there are none."""
    out: list[str] = []
    kinds: dict[str, set[str]] = {}
    for kind, value in finding_lines(body):
        if not is_discovery_id(value):
            out.append(f"`{kind.capitalize()}-finding: {value}` is not a discovery id "
                       "(the ISO time it was stored, e.g. 2026-11-28T14:29:38.517716+00:00)")
            continue
        kinds.setdefault(value, set()).add(kind)
    for value, seen in kinds.items():
        if len(seen) > 1:
            out.append(f"`{value}` is named by both `Resolves-finding:` and `Addresses-finding:`; "
                       "a PR fixes a finding fully or in part, not both")
    return out


def problems(body: str) -> list[str]:
    """What the PR body gets wrong: finding lines on any PR, the detection block on a fix."""
    return finding_problems(body) + detection_problems(body)


def detection_problems(body: str) -> list[str]:
    """What a fix PR's detection block is missing or gets wrong; empty when it passes."""
    if not is_fix(body):
        return []
    fields = detection_fields(body)
    out: list[str] = []
    for name in REQUIRED:
        key = name.lower()
        if key not in fields:
            out.append(f"missing `{name}:` ({_HINT[key]})")
        elif not _VALID[key].match(fields[key]) or (key == "detected-at" and not _real_instant(fields[key])):
            out.append(f"`{name}: {fields[key]}` is not {_HINT[key]}")
    if fields.get("detection-trigger", "").lower() == "prompted" and "prompted-by" not in fields:
        out.append(f"missing `Prompted-by:` ({_HINT['prompted-by']}), required when `Detection-trigger: prompted`")
    if "prompted-by" in fields:
        if not _VALID["prompted-by"].match(fields["prompted-by"]):
            out.append(f"`Prompted-by: {fields['prompted-by']}` is not {_HINT['prompted-by']}")
        elif fields.get("detection-trigger", "").lower() not in ("prompted", "unknown"):
            out.append("`Prompted-by:` is given but `Detection-trigger:` is not `prompted`")
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--body-file", help="read the PR body from this file")
    args = parser.parse_args(argv)
    if args.body_file:
        with open(args.body_file, encoding="utf-8") as fh:
            body = fh.read()
    elif "PR_BODY" in os.environ:
        body = os.environ["PR_BODY"]
    else:
        body = sys.stdin.read()
    findings, detection = finding_problems(body), detection_problems(body)
    if not findings and not detection:
        print("detection record: ok" if is_fix(body) else "detection record: not a fix PR; nothing required")
        if finding_lines(body):
            print(f"finding lines: ok ({len(finding_lines(body))})")
        return 0
    if detection:
        print("::error::A `Classification: fix` PR records who noticed the defect it fixes "
              "(docs/operations/github-workflow-conventions.md, Detection record). `unknown` is accepted in every field.")
    if findings:
        print("::error::Finding lines name a shared-memory discovery id each "
              "(docs/operations/github-workflow-conventions.md, Finding lines).")
    for p in findings + detection:
        print(f"::error::{p}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
